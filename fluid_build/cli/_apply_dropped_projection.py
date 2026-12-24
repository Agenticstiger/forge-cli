# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table whose partition keys the contract drops loses the projection forge wrote for them.

The unpartitioned module ignores the table's whole ``parameters`` map, so the live
``projection.*`` would stay. Only the plan shows that the keys are dropped, so the plan is
made again with every other parameter of that table ignored by key, for this run only: the
pattern of :mod:`._apply_kept_parameters`. The plan made again must remove the projection's
parameters and nothing else of the map. A projection that the plan's state does not show forge
wrote stays, and is named.

``fluid apply`` and ``fluid plan --tofu`` run it in the engine's ``_plan_holding_tables``;
``fluid diff`` and ``fluid verify --state-drift`` in ``_diff_state``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Tuple

from fluid_build._contract_loader import CLIError
from fluid_build.cli.console import cprint_literal
from fluid_build.iac.adoption import declared_resources
from fluid_build.iac.module import write_module
from fluid_build.iac.table_hold import TableHold
from fluid_build.util.excerpt import excerpt

from ._apply_table_hold import Held
from ._logging import info


def found(plugin: Any, module_path: Path, shown: Any) -> Dict[str, Held]:
    """``{address: held}`` of every table whose dropped partition keys leave a live
    projection (the plugin's ``dropped_projections``). ``shown`` is the plan as ``tofu show
    -json`` prints it. A held entry with no attributes is one that stays."""
    find = getattr(plugin, "dropped_projections", None)
    if not callable(find) or not isinstance(shown, Mapping):
        return {}
    declared = declared_resources(module_path.read_text(encoding="utf-8"))
    return {
        address: Held(address, hold)
        for address, hold in find(shown, declared).items()
        if isinstance(hold, TableHold)
    }


def may_find(plugin: Any, removals: Iterable[Tuple[str, str]]) -> List[str]:
    """The layout triggers the plan destroys: it may drop a table's partition keys, so it has
    to be read back to know what becomes of the projection."""
    if not callable(getattr(plugin, "dropped_projections", None)):
        return []
    return [
        address
        for address, kind in removals
        if kind == "terraform_data" and address.endswith("_partitioning")
    ]


def readable(plugin: Any, removals: Iterable[Tuple[str, str]], shown: Any) -> None:
    """Stop where :func:`may_find` found one and ``shown``, the plan read back, is none."""
    triggers = [] if isinstance(shown, Mapping) else may_find(plugin, removals)
    if triggers:
        raise CLIError(
            1,
            "table_projection_not_removed",
            {
                "error": "the plan may drop a table's partition keys and could not be read "
                "back; nothing was applied",
                "addresses": triggers,
                "remediation": ["Re-run the command: its plan is made again"],
            },
        )


def follow(module_path: Path, entries: Mapping[str, Held]) -> bool:
    """Ignore by key, in place of the whole map, the parameters of each table whose
    projection is to go. Returns whether there was anything to change."""
    removing = {a: e for a, e in entries.items() if e.hold.attributes}
    if not removing:
        return False
    document = json.loads(module_path.read_text(encoding="utf-8"))
    for address, entry in sorted(removing.items()):
        kind, _, name = address.partition(".")
        lifecycle = document["resource"][kind][name].setdefault("lifecycle", {})
        ignored = [a for a in lifecycle.get("ignore_changes") or [] if a != "parameters"]
        lifecycle["ignore_changes"] = ignored + list(entry.hold.attributes)
    write_module(module_path, json.dumps(document, indent=2))
    return True


def check(shown: Any, entries: Mapping[str, Held]) -> None:
    """The plan made again must remove exactly the projection's parameters of each such
    table and leave every other one as it is."""
    removing = {a: e for a, e in entries.items() if e.hold.attributes}
    if not removing:
        return
    changes = {
        str(change.get("address") or ""): change.get("change") or {}
        for change in (shown if isinstance(shown, Mapping) else {}).get("resource_changes") or []
        if isinstance(change, Mapping)
    }
    for address, entry in sorted(removing.items()):
        change = changes.get(address) or {}
        before = (change.get("before") or {}).get("parameters") or {}
        after = (change.get("after") or {}).get("parameters")
        wanted = {key: value for key, value in before.items() if key not in entry.hold.drift}
        if list(change.get("actions") or []) != ["update"] or (after or {}) != wanted:
            raise CLIError(
                1,
                "table_projection_not_removed",
                {
                    "error": "the plan made again does not remove exactly the partition "
                    f"projection of {excerpt(entry.table)}; nothing was applied",
                    "addresses": [address],
                    "remediation": [
                        "Re-run the command: its plan is made again from the table as it is then",
                        (
                            "If it fails again, remove the projection.* parameters from the live "
                            "table, or report it as a bug"
                        ),
                    ],
                },
            )


def say(logger: logging.Logger, entries: Mapping[str, Held]) -> None:
    """Name what the run removes and what it leaves, and log it."""
    removing = {a: e for a, e in entries.items() if e.hold.attributes}
    for entry in removing.values():
        cprint_literal(
            "  parameters:  removed with the partition keys, the projection forge wrote: "
            f"{', '.join(map(excerpt, entry.hold.drift))} on {excerpt(entry.table)}",
            soft_wrap=True,
        )
    if removing:
        info(
            logger,
            "table_projection_removed",
            tables=[entry.as_event() for entry in removing.values()],
        )
    staying = [e for a, e in entries.items() if a not in removing]
    for entry in staying:
        cprint_literal(
            "  parameters:  kept: forge cannot tell who wrote it; to remove it, delete these "
            f"parameters from the table: {', '.join(map(excerpt, entry.hold.drift))} on "
            f"{excerpt(entry.table)}",
            soft_wrap=True,
        )
    if staying:
        info(logger, "table_projection_kept", tables=[entry.as_event() for entry in staying])
