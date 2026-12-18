# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What PyYAML 6.0.3, 6.0.4 and 6.0.5 do with merge keys, and 6.0.3's base60 ints, as code a
test can swap into whichever PyYAML is installed.

forge's loaders (``fluid_build.util.safe_yaml.SafeLoader`` and its subclasses) copy merge keys
and cap base60 ints themselves, so a document must load the same with any of these in place.
Each function below is PyYAML's own, line for line, apart from what the comment on it names:
lib/yaml/constructor.py of the release it is named after. PyYAML is MIT licensed: Copyright
(c) 2017-2021 Ingy döt Net, (c) 2006-2016 Kirill Simonov; the permission notice is in
``fluid_build/util/safe_yaml.py``.
"""

from __future__ import annotations

from typing import Any, Callable, Dict

import pytest
import yaml
from yaml.constructor import ConstructorError

_MERGE_TAG = "tag:yaml.org,2002:merge"
_VALUE_TAG = "tag:yaml.org,2002:value"
_INT_TAG = "tag:yaml.org,2002:int"


def flatten_mapping_6_0_3(self: Any, node: Any) -> None:
    """PyYAML 6.0.3's ``SafeConstructor.flatten_mapping``: every ``<<`` of a mapping merges, a
    later one winning a key two of them bring, and a list is copied last to first, so its
    first mapping wins."""
    merge = []
    index = 0
    while index < len(node.value):
        key_node, value_node = node.value[index]
        if key_node.tag == _MERGE_TAG:
            del node.value[index]
            if isinstance(value_node, yaml.MappingNode):
                self.flatten_mapping(value_node)
                merge.extend(value_node.value)
            elif isinstance(value_node, yaml.SequenceNode):
                submerge = []
                for subnode in value_node.value:
                    if not isinstance(subnode, yaml.MappingNode):
                        raise ConstructorError(
                            "while constructing a mapping",
                            node.start_mark,
                            "expected a mapping for merging, but found %s" % subnode.id,
                            subnode.start_mark,
                        )
                    self.flatten_mapping(subnode)
                    submerge.append(subnode.value)
                submerge.reverse()
                for value in submerge:
                    merge.extend(value)
            else:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "expected a mapping or list of mappings for merging, but found %s"
                    % value_node.id,
                    value_node.start_mark,
                )
        elif key_node.tag == _VALUE_TAG:
            key_node.tag = "tag:yaml.org,2002:str"
            index += 1
        else:
            index += 1
    if merge:
        node.value = merge + node.value


def flatten_mapping_6_0_4(self: Any, node: Any) -> None:
    """PyYAML 6.0.4's ``SafeConstructor.flatten_mapping``: a pair whose key text is the same
    string object as one already copied is skipped, and a list is copied first to last, so for
    keys longer than one character the last mapping of a list wins (yaml/pyyaml#953)."""
    merge = []
    merge_key_ids = set()
    index = 0
    while index < len(node.value):
        key_node, value_node = node.value[index]
        if key_node.tag == _MERGE_TAG:
            del node.value[index]
            if isinstance(value_node, yaml.MappingNode):
                self.flatten_mapping(value_node)
                for pair in value_node.value:
                    if (key_id := id(pair[0].value)) not in merge_key_ids:
                        merge_key_ids.add(key_id)
                        merge.append(pair)
            elif isinstance(value_node, yaml.SequenceNode):
                for subnode in value_node.value:
                    if not isinstance(subnode, yaml.MappingNode):
                        raise ConstructorError(
                            "while constructing a mapping",
                            node.start_mark,
                            "expected a mapping for merging, but found %s" % subnode.id,
                            subnode.start_mark,
                        )
                    self.flatten_mapping(subnode)
                    for pair in subnode.value:
                        if (key_id := id(pair[0].value)) not in merge_key_ids:
                            merge_key_ids.add(key_id)
                            merge.append(pair)
            else:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "expected a mapping or list of mappings for merging, but found %s"
                    % value_node.id,
                    value_node.start_mark,
                )
        elif key_node.tag == _VALUE_TAG:
            key_node.tag = "tag:yaml.org,2002:str"
            index += 1
        else:
            index += 1
    if merge:
        node.value = merge + node.value


def flatten_mapping_6_0_5(self: Any, node: Any) -> None:
    """PyYAML 6.0.5's ``SafeConstructor.flatten_mapping`` (yaml/pyyaml#1018): the ``<<`` keys
    of a mapping are collected in a dict keyed by their text, so only the last one merges.
    6.0.5 declares ``MappingNode._flattened = False``; here it is read with ``getattr``, so the
    copy also runs on a release without it."""
    if getattr(node, "_flattened", False):
        return

    for key in (k for k, _v in node.value if k.tag == _VALUE_TAG):
        key.tag = "tag:yaml.org,2002:str"

    merge_nodes = {
        merge_node[0].value: merge_node
        for merge_node in node.value
        if merge_node[0].tag == _MERGE_TAG
    }

    if not merge_nodes:
        node._flattened = True
        return

    node.value = [merge_node for merge_node in node.value if merge_node[0].tag != _MERGE_TAG]

    merge: list = []
    seen_keys: set = set()

    def merge_items(merge_node: Any) -> None:
        self.flatten_mapping(merge_node)
        for kv in merge_node.value:  # PyYAML's generator expression, as a loop
            if kv[0] not in seen_keys:
                seen_keys.add(kv[0])
                merge.append(kv)

    for _key_node, value_node in merge_nodes.values():
        if isinstance(value_node, yaml.MappingNode):
            merge_items(value_node)
        elif isinstance(value_node, yaml.SequenceNode):
            for subnode in reversed(value_node.value):
                if not isinstance(subnode, yaml.MappingNode):
                    raise ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        "expected a mapping for merging, but found %s" % subnode.id,
                        subnode.start_mark,
                    )
                merge_items(subnode)
        else:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "expected a mapping or list of mappings for merging, but found %s" % value_node.id,
                value_node.start_mark,
            )

    if merge:
        node.value = merge + node.value

    node._flattened = True


def construct_yaml_int_6_0_3(self: Any, node: Any) -> Any:
    """PyYAML 6.0.3's ``SafeConstructor.construct_yaml_int``: a base60 int of any length is
    built, in time quadratic in its length."""
    value = self.construct_scalar(node)
    value = value.replace("_", "")
    sign = +1
    if value[0] == "-":
        sign = -1
    if value[0] in "+-":
        value = value[1:]
    if value == "0":
        return 0
    elif value.startswith("0b"):
        return sign * int(value[2:], 2)
    elif value.startswith("0x"):
        return sign * int(value[2:], 16)
    elif value[0] == "0":
        return sign * int(value, 8)
    elif ":" in value:
        digits = [int(part) for part in value.split(":")]
        digits.reverse()
        base = 1
        value = 0
        for digit in digits:
            value += digit * base
            base *= 60
        return sign * value
    else:
        return sign * int(value)


#: The PyYAML behaviours a test can run under: the installed release, and the installed one
#: with another release's merge copy, or 6.0.3's uncapped base60 ints, swapped in.
RELEASES: Dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "installed-pyyaml": lambda monkeypatch: None,
    "pyyaml-6.0.4-merge-copy": lambda monkeypatch: monkeypatch.setattr(
        yaml.constructor.SafeConstructor, "flatten_mapping", flatten_mapping_6_0_4
    ),
    "pyyaml-6.0.5-merge-copy": lambda monkeypatch: monkeypatch.setattr(
        yaml.constructor.SafeConstructor, "flatten_mapping", flatten_mapping_6_0_5
    ),
}


def with_uncapped_base60(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap 6.0.3's ``construct_yaml_int`` into the installed PyYAML: both where PyYAML looks
    it up for the int tag (``yaml.safe_load``) and as the method a loader may call by name."""
    monkeypatch.setattr(
        yaml.constructor.SafeConstructor, "construct_yaml_int", construct_yaml_int_6_0_3
    )
    monkeypatch.setitem(
        yaml.constructor.SafeConstructor.yaml_constructors, _INT_TAG, construct_yaml_int_6_0_3
    )
