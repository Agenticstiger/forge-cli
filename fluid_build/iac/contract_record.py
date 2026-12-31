# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The copy of the contract a module writes beside a table, for whoever reads the catalog.

A Glue table holds it in a parameter and a Snowflake table in its comment. Everyone who may
read the table's entry reads it, and so does everyone who may read ``main.tf.json`` or the state.
So it is the contract as its author wrote it: a ``{{ env.NAME }}`` placeholder stands where the
apply filled in a value, and a credential written into the contract itself is masked where forge
recognises one.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Tuple

import yaml

from fluid_build._extension_content import leave_out_extensions
from fluid_build.util.env_templates import as_written, placeholder_names
from fluid_build.util.masked_values import REDACTED, mask_published


def contract_record_yaml(contract: Mapping[str, Any], *, sort_keys: bool) -> str:
    """The YAML of ``contract`` for such a copy.

    The top-level ``id`` is written as the apply has it: the owner of a table is read from it. A
    contract with no variable filled in and nothing to mask gives the YAML of the contract itself.
    The content of extensions is not written (``_extension_content.py``).
    """
    kept = leave_out_extensions(contract, "The contract beside the table", once=True)
    given: Dict[Any, Any] = dict(kept)
    record = mask_published(as_written(given))
    if "id" in given:
        record = {**record, "id": given["id"]}
    # Equal: the contract itself, whose repeated parts YAML writes once.
    return str(yaml.safe_dump(given if record == given else record, sort_keys=sort_keys))


#: What the table's own entry shows of the place it is in.
_SHOWN_ANYWAY = frozenset({"bucket", "database", "format", "path", "platform", "region", "table"})


def record_holds_more(recorded: Any, contract: Mapping[str, Any]) -> bool:
    """Whether a table's ``recorded`` contract holds what a record written today leaves out: a
    credential, or a value where ``contract``, as its author wrote it, has a placeholder."""
    # The id is recorded as the apply has it.
    written = {key: item for key, item in contract.items() if key != "id"}
    try:
        held = yaml.safe_load(recorded) if isinstance(recorded, str) else None
        if not isinstance(held, dict):
            return False
        return mask_published(held) != held or _filled_in(written, held)
    except Exception:  # noqa: BLE001 - a record someone edited: nothing to say about it
        return False


def _filled_in(written: Any, held: Any, in_binding: bool = False) -> bool:
    if isinstance(written, Mapping) and isinstance(held, Mapping):
        return any(
            _filled_in(item, held[key], in_binding or key == "binding")
            for key, item in written.items()
            if key in held and not (in_binding and key in _SHOWN_ANYWAY)
        )
    if isinstance(written, list) and isinstance(held, list):
        return any(_filled_in(w, h, in_binding) for w, h in _pairs(written, held))
    return bool(
        isinstance(written, str)
        and isinstance(held, str)
        and placeholder_names(written)
        and not placeholder_names(held)
        and REDACTED not in held
    )


def _pairs(written: List[Any], held: List[Any]) -> List[Tuple[Any, Any]]:
    """The items of two lists that belong together: by their id, else by their place."""

    def name(item: Any) -> Any:
        return (item.get("exposeId") or item.get("id")) if isinstance(item, Mapping) else None

    by_name = {str(name(item)): item for item in held if name(item)}
    return [
        (item, by_name.get(str(name(item)), at_place))
        for item, at_place in zip(written, [*held, *[None] * len(written)], strict=False)
    ]
