# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The way on when an apply fails because a Snowflake object it would create already exists.

``fluid apply`` adopts the objects that exist already for some types. For the others an apply
that lost its state, or met an object made by hand, fails at ``tofu apply`` with the
provider's ``002002 (42710): ... already exists``.
:func:`failure_hints` answers that failure for the types forge does not adopt: it names the
object, says in one sentence why forge leaves the type alone, and gives the way on. Forge
changes nothing itself.

It also answers ``003531`` on a policy: the provider cannot replace a policy that is attached to
a table or a view. Each answer is an entry (:data:`_ENTRIES`) that matches one error and
returns ``[]`` for any other.
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

from ..._errors import spell

_EXISTS = re.compile(r"002002|already exists", re.IGNORECASE)
#: The other "already exists" error: the object is there, but the role that applies cannot see it
#: (a build or another role made it and the applying role neither owns it nor inherits its
#: owner). The code (003041) or the sentence is enough. Adopting it fails too, so the advice here
#: does not fit; that error is not this one's.
_NOT_VISIBLE = re.compile(
    r"003041|already\s+exists,?\s+but\s+current\s+role\s+has\s+no\s+privileges", re.IGNORECASE
)
_OBJECT = re.compile(r"Object '([^']+)' already exists", re.IGNORECASE)
#: The provider cannot drop or replace a policy that a table still uses (003531).
_ATTACHED = re.compile(
    r"003531|cannot\s+be\s+dropped/replaced\s+as\s+it\s+is\s+associated", re.IGNORECASE
)
_ATTACHED_POLICY = re.compile(r'\bPolicy\s+("[^"]+"|\S+)\s+cannot\s+be\s+dropped', re.IGNORECASE)
_POLICY_TYPE = "snowflake_row_access_policy"

_DROP = "drop or rename the object in Snowflake, then run 'fluid apply' again"
_REFERENCE = "or, where the contract can declare it as referenced, leave it to whoever owns it"
_UNSET = "ALTER TABLE ... MODIFY COLUMN ... UNSET MASKING POLICY"
_NOT_CHECKED = (
    "it is an account level object, and what the plan does after an import of one has not been "
    "checked"
)
_SIGNATURE = (
    "the provider imports it by an id that carries its argument signature, and Snowflake does "
    "not return every attribute, so most of its settings would force a re-create after an import"
)

#: Resource type to ``(what it is called, why forge does not adopt it, the way on)``.
_TYPES: Dict[str, Tuple[str, str, str]] = {
    "snowflake_stream_on_table": (
        "stream",
        "the provider re-creates a stream after an import, which drops the changes it has not "
        "delivered yet",
        f"once its changes are consumed, {_DROP}; {_REFERENCE}",
    ),
    "snowflake_masking_policy": (
        "masking policy",
        "the provider replaces a masking policy after an import",
        f"unset it from the columns that use it ({_UNSET}), then {_DROP}; those columns are "
        f"unmasked until that apply; {_REFERENCE}",
    ),
    "snowflake_procedure_sql": ("procedure", _SIGNATURE, _DROP),
    "snowflake_function_sql": ("function", _SIGNATURE, _DROP),
    "snowflake_external_volume": (
        "external volume",
        _NOT_CHECKED,
        f"{_DROP}; {_REFERENCE}",
    ),
    "snowflake_catalog_integration_aws_glue": (
        "catalog integration",
        _NOT_CHECKED,
        f"{_DROP}; {_REFERENCE}",
    ),
    "snowflake_warehouse": (
        "warehouse",
        "adopting a warehouse is not supported yet",
        f"once nothing uses it, {_DROP}; {_REFERENCE}",
    ),
    "snowflake_view": (
        "view",
        "the provider re-creates a view after an import, which drops a tag, a row access policy "
        "or a grant set on it outside forge",
        "make sure it is not another product's (if it is, give this view another name in the "
        "contract), check it for those, then drop or rename it in Snowflake and run 'fluid "
        "apply' again; a view holds no data of its own, and the apply creates it, but a view "
        "that selects from it fails until then",
    ),
    "snowflake_table_column_masking_policy_application": (
        "column masking policy application",
        "the provider has no import for it",
        f"unset the masking policy from the column ({_UNSET}), then run 'fluid apply' again",
    ),
}


def _resource_type(address: str) -> str:
    parts = (address or "").split("[")[0].split(".")
    return parts[-2] if len(parts) >= 2 else ""


def _exists_hint(address: str, detail: str) -> List[str]:
    """The hint for ``002002`` (already exists) on a type forge does not adopt, else ``[]`` (an
    adopted type, an object the applying role cannot see, or any other error)."""
    entry = _TYPES.get(_resource_type(address))
    if entry is None or not _EXISTS.search(detail or "") or _NOT_VISIBLE.search(detail or ""):
        return []
    kind, why, way_on = entry
    match = _OBJECT.search(detail or "")
    # The name is the provider's text, and it carries the contract's: a format character or a
    # line break in it is spelled, as the other messages that quote a name show it.
    name = spell(match.group(1) if match else address, indent="    ")
    return [
        f"The {kind} {name} already exists, and forge does not adopt a {kind}: {why}. "
        f"To go on, {way_on}. Forge changes nothing itself."
    ]


def _attached_policy_hint(address: str, detail: str) -> List[str]:
    """The hint for ``003531`` on a policy, else ``[]``: the plan replaces a policy when the
    contract declares it with another signature than the one that exists, and the provider
    refuses while a table or a view uses it. Nothing is dropped; the way on changes the contract,
    never the policy.

    The refusal comes with the drop that starts a replace, and a delete's diagnostic carries no
    address: the kind of policy is then not known, and the hint says "policy". An address of
    any other type gets no hint."""
    kind = _resource_type(address)
    if kind not in ("", _POLICY_TYPE) or not _ATTACHED.search(detail or ""):
        return []
    match = _ATTACHED_POLICY.search(detail or "")
    if match is None and not address:
        return []  # nothing to name
    name = spell(match.group(1) if match else address, indent="    ")
    word = "row access policy" if kind else "policy"
    return [
        f"The {word} {name} cannot be dropped or replaced: a table or a view uses it, "
        "and forge changes nothing itself. If the contract declares it with another signature "
        "than the one that exists, declare the existing signature in the contract. An apply "
        "makes each table match the contract, so check first that the contract declares what "
        "uses the policy."
    ]


#: The answers, each for one error. They match different errors, so at most one applies.
_ENTRIES = (_exists_hint, _attached_policy_hint)


def failure_hints(address: str, detail: str = "") -> List[str]:
    """The hints for a failed apply on ``address`` whose error text is ``detail``: the answer of
    each entry that matches, else ``[]``."""
    return [hint for entry in _ENTRIES for hint in entry(address, detail)]
