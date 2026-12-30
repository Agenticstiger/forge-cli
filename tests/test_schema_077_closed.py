# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The rules of FLUID 0.7.7 are closed; its texts are not.

The pin is the SHA-256 of the schema without the ``description``, ``title`` and ``$comment``
keywords, so a changed field, name, default or example fails here and a changed text does
not. New fields go into 0.8, in the spec repository, or under a contract's ``extensions``
(``CONTRIBUTING.md``).
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Dict

import pytest

import fluid_build

pytestmark = pytest.mark.unit

_SCHEMA = Path(fluid_build.__file__).parent / "schemas" / "fluid-schema-0.7.7.json"
# pragma: allowlist nextline secret
_PINNED = "ce2bbc1a272f5f7f67803f6183e2039ac7cc7a23315bdceb605b7f2dc6f4227d"

_TEXTS = ("description", "title", "$comment")
#: Keywords whose value is data, hashed as written.
_DATA = ("default", "examples", "enum", "const")

_CLOSED = (
    "The rules of FLUID 0.7.7 are closed: no field, name, default or example changes in "
    "fluid-schema-0.7.7.json. Put a new field into 0.8, in the spec repository "
    "(https://github.com/open-data-protocol/fluid), or under the contract's existing "
    "`extensions` key. A change of description, title or $comment passes this test."
)


def _rules(node: Any) -> Any:
    """``node`` without its texts. A member of a contract that is called ``description`` has
    a schema, not a string, as its value and stays."""
    if isinstance(node, dict):
        return {
            key: value if key in _DATA else _rules(value)
            for key, value in node.items()
            if not (key in _TEXTS and isinstance(value, str))
        }
    return [_rules(value) for value in node] if isinstance(node, list) else node


def _rules_hash(schema: Dict[str, Any]) -> str:
    text = json.dumps(_rules(schema), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(scope="module")
def schema() -> Dict[str, Any]:
    loaded: Dict[str, Any] = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    return loaded


def test_the_rules_of_0_7_7_do_not_change(schema):
    assert _rules_hash(schema) == _PINNED, _CLOSED


def _reword(schema: Dict[str, Any]) -> None:
    schema["title"] = "another title"
    schema["$defs"]["semver"]["description"] = "another text"
    schema["$defs"]["semver"]["$comment"] = "a note"


def test_a_changed_text_passes(schema):
    changed = copy.deepcopy(schema)
    _reword(changed)
    assert changed != schema
    assert _rules_hash(changed) == _PINNED


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s["properties"].update({"added": {"type": "string"}}),
        lambda s: s["properties"].pop("description"),
        lambda s: s["$defs"]["semver"].update({"maxLength": 256}),
        lambda s: s["$defs"]["semver"].update({"default": "1.0.0"}),
        lambda s: s["$defs"]["semver"].update({"examples": ["1.0.0"]}),
    ],
    ids=["a new field", "a field called description removed", "a rule", "a default", "an example"],
)
def test_a_changed_rule_fails(schema, change: Callable[[Dict[str, Any]], None]):
    changed = copy.deepcopy(schema)
    change(changed)
    assert _rules_hash(changed) != _PINNED
