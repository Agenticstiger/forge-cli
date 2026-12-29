# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The contract's own words a module publishes: descriptions, labels and tags.

Everyone who may read a catalog reads a table's description, its columns' comments and its
labels. A connection string pasted into one of them would be read there too. So:

* a credential inside a description is masked, with a warning that names the field
  (:func:`published_texts`);
* a label or a tag that holds one is refused (:func:`label_refusals`): policies and cost reports
  match on the value, so a masked one would be wrong without anyone noticing.

A value that came from a variable is kept: ``cost_center: "{{ env.COST_CENTER }}"`` is there to be
seen. One function serves plan, apply, diff and verify, since verify compares a live comment with
the text it works out itself; and it reads a label as written, before a cloud's alphabet turns
``https://ann:<password>@host`` into ``https---ann--password--host``, which nothing recognises.
"""

from __future__ import annotations

import functools
import logging
import re
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..util.credential_shapes import mask_shapes
from ..util.prose_masking import is_credential_label, mask_prose, own_secrets, text_secrets
from .base import UnsupportedBindingError
from .provider_match import is_cloud

LOG = logging.getLogger("fluid.cli")

#: The refusals' stable tags. No variable that is set later clears one.
CREDENTIAL_IN_LABEL = "credential-in-label"
UNFILLED_LABEL = "credential-variable-in-a-label"
LABEL_REFUSALS = frozenset({CREDENTIAL_IN_LABEL, UNFILLED_LABEL})
#: The clouds whose module publishes the contract's words.
CLOUDS = ("aws", "gcp", "snowflake", "databricks")
#: The fields that hold a text for people, wherever they stand; a mapping under one holds more.
TEXT_FIELDS = frozenset(
    {"businessDefinition", "businessName", "comment", "description", "doc", "docMd"}
    | {"instructions", "message", "purpose", "purposeLimitation", "title"}
)
#: The fields that hold labels or tags: a mapping of them, a list, or one.
LABEL_FIELDS = frozenset({"labels", "sensitivity", "tags"})
#: The single fields that become a label or a tag, by the part of the contract they are in.
_CONTRACT_LABELS = (
    ("name",),
    ("domain",),
    ("version",),
    ("fluidVersion",),
    ("metadata", "domain"),
    ("metadata", "layer"),
    ("metadata", "productType"),
    ("metadata", "product_type"),
    ("metadata", "classification"),
    ("metadata", "owner"),
    ("sovereignty", "jurisdiction"),
    ("sovereignty", "regulatoryFramework"),
    ("sovereignty", "regulations"),
    ("packaging", "pool"),
)
_EXPOSE_LABELS = (("version",), ("policy", "classification"))
#: What nothing fills into a label: a secret, and a variable held back for its name.
_HELD_BACK = re.compile(r"\{\{\s*(env|secrets?)\.([^\s{}]+)\s*\}\}")
#: The parts of a contract that hold no words of a table: what a build runs with, and who runs it.
_NOT_PUBLISHED = frozenset({"builds", "build", "orchestration", "consumes", "environments"})


def published_texts(contract: Mapping[str, Any]) -> Any:
    """``contract`` with the credentials in its descriptions masked; itself when there are none.
    A warning names each field that holds one, but not a text that is masked only for what this
    process knows: that may be from another caller's run."""
    source = _without_labels(contract)
    masked = _masked(contract, text_secrets(source))
    if masked is contract:
        return contract
    for where in masked_fields(contract):
        _warn_once(str(contract.get("id")), where)
    return masked


def _masked(contract: Mapping[str, Any], secrets: Tuple[str, ...]) -> Any:
    changed = False

    def walk(node: Any, where: str, text: bool) -> Any:
        nonlocal changed
        if isinstance(node, dict):
            out: Dict[Any, Any] = {}
            for key, item in node.items():
                path = _field(where, key)
                if key in LABEL_FIELDS or _runs_with(where, key):
                    out[key] = item  # a label is refused, never masked
                else:
                    out[key] = walk(item, path, text or key in TEXT_FIELDS)
            return out
        if isinstance(node, list):
            return [walk(item, f"{where}[{index}]", text) for index, item in enumerate(node)]
        if not text or not isinstance(node, str):
            return node
        # The second look a table's record gets too, at each text by itself: put together with
        # other words, a link in one would have the rest read as its parameters.
        shown = mask_shapes(mask_prose(node, secrets))
        changed = changed or shown != node
        return shown

    masked = walk(contract, "", False)
    return masked if changed else contract


def _runs_with(where: str, key: Any) -> bool:
    """Whether ``key`` holds what a build runs with, no text of a table whatever it is called.
    The description of the job a build makes (``builds[0].properties.description``) is one."""
    parts = where.split(".")
    if not parts[0].startswith("builds["):
        return False
    return parts[1:] == ["properties"] and key != "description"


@functools.lru_cache(maxsize=1024)
def _warn_once(product: str, where: str) -> None:
    """One command reads a contract several times."""
    LOG.warning("%s: %s", product, text_warning(where))


def forget_warnings() -> None:
    """Say each warning again, to the next caller of a process that serves several."""
    _warn_once.cache_clear()


def text_warning(where: str) -> str:
    return (
        f"{where} holds a credential. A description is published where the table is, so forge masks "
        "the credential in what it writes. A table that is there already can still show it, in the "
        "comment of a column for example. Remove it from the contract, and change it."
    )


def masked_fields(contract: Mapping[str, Any]) -> List[str]:
    """The descriptions of ``contract`` that hold a credential, for a warning."""
    own = own_secrets(_without_labels(contract))
    masked = _masked(contract, own)
    if masked is contract:
        return []
    found = _differences(contract, masked, "")
    return [mask_prose(where, own) for where, old, new in found if old != new]


def _differences(old: Any, new: Any, where: str) -> Iterator[Tuple[str, Any, Any]]:
    if isinstance(old, dict):
        for key, item in old.items():
            yield from _differences(item, new[key], _field(where, key))
    elif isinstance(old, list):
        for index, item in enumerate(old):
            yield from _differences(item, new[index], f"{where}[{index}]")
    elif isinstance(old, str):
        yield where, old, new


def label_refusals(
    contract: Mapping[str, Any], cloud: Optional[str] = None, *, bound: bool = False
) -> List[UnsupportedBindingError]:
    """A refusal for each label or tag that holds a credential and that the module of ``cloud``
    (any cloud without one) would publish. It names the field, never the value. ``bound``: the
    contract is that cloud's with no expose there."""
    # Not what the process knows: that may be from another caller's run.
    secrets = own_secrets(_without_labels(contract))
    found: Dict[str, bool] = {}
    for where, key, text in _label_texts(contract, cloud, bound):
        by_its_text = mask_prose(text, secrets) != text
        if by_its_text or is_credential_label(key, text):
            found.setdefault(mask_prose(where, secrets), not by_its_text)
    return [_refusal(where, by_its_name) for where, by_its_name in found.items()]


def unfilled_labels(
    contract: Mapping[str, Any], cloud: Optional[str] = None, *, bound: bool = False
) -> List[Tuple[str, str]]:
    """``(field, placeholder)`` for each label or tag whose value would be published with a
    placeholder in it: one of a variable that is not filled in because its name looks like a
    credential's, or of a secret. Judged by the name, so a contract that is not rendered yet
    gives the same answer. The packaging pool is a name (``iac/unfilled_names.py``)."""
    from ..observability.secret_redactor import is_credential_variable_name

    secrets = own_secrets(contract)
    found = [
        (mask_prose(where, secrets), "{{ %s.%s }}" % (kind, name))
        for where, _key, text in _label_texts(contract, cloud, bound)
        if where != "packaging.pool" and not where.startswith("a key of ")
        for kind, name in _HELD_BACK.findall(text)
        if kind != "env" or is_credential_variable_name(name)
    ]
    return list(dict.fromkeys(found))


def unfilled_label_warning(where: str, placeholder: str) -> str:
    """What ``fluid validate`` says of one, and why the emitters refuse it."""
    why = (
        "a variable whose name looks like a credential's is not filled in"
        if placeholder.startswith("{{ env.")
        else "a secret is not filled into a label"
    )
    return f"{where} needs {placeholder}: {why}, so the label or tag would show the placeholder."


def _unfilled(where: str, placeholder: str) -> UnsupportedBindingError:
    name = placeholder[2:-2].strip().split(".", 1)[1]
    return UnsupportedBindingError(
        UNFILLED_LABEL,
        unfilled_label_warning(where, placeholder)
        + " Policies and cost reports match on the value.",
        (
            f"If the value is not a secret, rename the variable ({name}) outside the "
            "password/secret/token/key family, in the contract and where it is set.",
            "Or write the value in the contract itself.",
        ),
    )


def _printed(value: Any) -> str:
    """``value`` as text; ``""`` for an integer too long to print, which is no credential and which
    the emitters refuse as no label."""
    try:
        return str(value)
    except ValueError:
        return ""


def _field(where: str, key: Any) -> str:
    """The path of ``key`` under ``where``."""
    return f"{where}.{_printed(key)}" if where else _printed(key)


def _label_texts(
    contract: Mapping[str, Any], cloud: Optional[str], bound: bool
) -> Iterator[Tuple[str, Any, str]]:
    """``(field, the key it stands under, text)`` of all that becomes a label or a tag."""
    clouds = (cloud,) if cloud else CLOUDS
    exposes = [
        (index, expose)
        for index, expose in enumerate(contract.get("exposes") or [])
        if isinstance(expose, Mapping)
        and isinstance(expose.get("binding") or {}, Mapping)
        and any(is_cloud(expose.get("binding") or {}, name) for name in clouds)
    ]
    if not exposes and not bound:
        return

    def texts(node: Any, where: str, key: Any) -> Iterator[Tuple[str, Any, str]]:
        if isinstance(node, Mapping):
            for name, item in node.items():
                yield f"a key of {where}", None, _printed(name)
                yield from texts(item, _field(where, name), name)
        elif isinstance(node, (list, tuple)):
            for index, item in enumerate(node):
                yield from texts(item, f"{where}[{index}]", key)
        elif isinstance(node, (str, int)):
            yield where, key, _printed(node)

    def look(node: Any, where: str) -> Iterator[Tuple[str, Any, str]]:
        if isinstance(node, Mapping):
            for key, item in node.items():
                path = _field(where, key)
                if key in LABEL_FIELDS:
                    yield from texts(item, path, None)
                elif where or key not in _NOT_PUBLISHED | {"exposes"}:
                    yield from look(item, path)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                yield from look(item, f"{where}[{index}]")

    yield from look(contract, "")
    for fields in _CONTRACT_LABELS:
        yield from texts(_at(contract, fields), ".".join(fields), None)
    for index, expose in exposes:
        yield from look(expose, f"exposes[{index}]")
        for fields in _EXPOSE_LABELS:
            where = f"exposes[{index}]." + ".".join(fields)
            yield from texts(_at(expose, fields), where, None)


def _without_labels(node: Any) -> Any:
    """``node`` less its labels: one is judged by itself, and makes no other text a credential."""
    if isinstance(node, dict):
        return {k: _without_labels(item) for k, item in node.items() if k not in LABEL_FIELDS}
    return [_without_labels(item) for item in node] if isinstance(node, list) else node


def _at(node: Any, fields: Tuple[str, ...]) -> Any:
    for name in fields:
        node = node.get(name) if isinstance(node, Mapping) else None
    return node


def _refusal(where: str, by_its_name: bool) -> UnsupportedBindingError:
    if by_its_name:
        return UnsupportedBindingError(
            CREDENTIAL_IN_LABEL,
            f"{where} holds a credential: its own name reads like a credential's. It becomes a "
            "label or a tag, which everyone who can read the catalog reads.",
            (
                "If the value is no credential, give the label another name.",
                "If it is one, remove it from the contract, and change the credential: other "
                "copies of the contract may hold it.",
            ),
        )
    return UnsupportedBindingError(
        CREDENTIAL_IN_LABEL,
        f"{where} holds a credential. It becomes a label or a tag, which everyone who can read "
        "the catalog reads.",
        (
            "Remove it from the contract, and change the credential: other copies of the "
            "contract may hold it.",
            "It may be no credential by itself: the same value under a name such as password or "
            "secret elsewhere in the contract, or in an environment variable with such a name, "
            "makes it one.",
            "A variable is published as its value: where the value is a credential, use no "
            "placeholder there.",
        ),
    )


def refuse_labels(contract: Mapping[str, Any], cloud: str) -> None:
    """Raise the first of :func:`all_label_refusals`."""
    for refusal in all_label_refusals(contract, cloud):
        raise refusal


def all_label_refusals(
    contract: Mapping[str, Any], cloud: Optional[str] = None, *, bound: bool = False
) -> List[UnsupportedBindingError]:
    """Why an emitter writes no module for these labels: a credential, then a placeholder."""
    return [
        *label_refusals(contract, cloud, bound=bound),
        *(_unfilled(*found) for found in unfilled_labels(contract, cloud, bound=bound)),
    ]
