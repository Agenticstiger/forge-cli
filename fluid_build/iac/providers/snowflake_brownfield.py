# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The way on when an apply fails because a Snowflake object it would create already exists.

``fluid apply`` adopts the objects that exist already for some types. For the others an apply
that lost its state, or met an object made by hand, fails at ``tofu apply`` with the
provider's ``002002 (42710): ... already exists``.
:func:`failure_hints` answers that failure for the types forge does not adopt: it names the
object, says in one sentence why forge leaves the type alone, and gives the way on. Forge
changes nothing itself.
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
    "snowflake_table_column_masking_policy_application": (
        "column masking policy application",
        "the provider has no import for it",
        f"unset the masking policy from the column ({_UNSET}), then run 'fluid apply' again",
    ),
}


def _resource_type(address: str) -> str:
    parts = (address or "").split("[")[0].split(".")
    return parts[-2] if len(parts) >= 2 else ""


def failure_hints(address: str, detail: str = "") -> List[str]:
    """One hint for a failed apply on ``address`` when ``detail`` says the object exists and
    forge does not adopt its type, else ``[]`` (an adopted type, an object the applying role
    cannot see, or any other error)."""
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
