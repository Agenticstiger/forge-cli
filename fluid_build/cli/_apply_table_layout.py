# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A live table the plan replaces for its layout, in the OpenTofu engine.

:func:`replaced` reads which ones from the saved plan (the plugin's ``replaced_layouts``), and
the data-loss gate names each with what the replacement takes away and how to keep the table
(:func:`explain`). ``--allow-data-loss`` comes last: it deletes the table.

A table that has the declared layout, at the declared place, is not replaced: after the state was lost, the trigger
that records the layout is new, and OpenTofu replaces a resource whose trigger is created.
:func:`known` finds it in the plan, :func:`follow` takes the reference to that trigger out of
the module, for this run only (the pattern of :mod:`._apply_dropped_projection`), and the plan
made again only creates the trigger. Nothing is written into the state before the apply, so a
run that stops has nothing to take out of it. :func:`check` holds the plan the run goes on with
to it. The next run finds the trigger in the state and its module names it again.

``fluid apply`` and ``fluid plan --tofu`` run it in the engine; ``fluid diff`` and ``fluid
verify --state-drift`` in ``_diff_state``; an apply of a saved plan checks what its record
names (:func:`check_bound`).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fluid_build._contract_loader import CLIError
from fluid_build.cli.console import cprint_literal
from fluid_build.iac.module import write_module
from fluid_build.iac.table_layout import KnownLayout, ReplacedLayout
from fluid_build.util.excerpt import excerpt

from ._logging import info

_LOG = logging.getLogger(__name__)

_FLAG = "--allow-data-loss"
#: What a trigger records unless its plugin says otherwise.
_KEYS = "partition keys"


def may_find(plugin: Any, removals: Sequence[Any]) -> bool:
    """Can the plan replace a table for its layout? Only one that removes something, with a
    plugin that says which tables."""
    return bool(removals) and callable(getattr(plugin, "replaced_layouts", None))


def replaced(
    plugin: Any, shown: Any, contract: Optional[Mapping[str, Any]] = None
) -> List[ReplacedLayout]:
    """The live tables the plan replaces for their layout. ``shown`` is the saved plan as
    ``tofu show -json`` prints it; one that was not read names none."""
    find = getattr(plugin, "replaced_layouts", None)
    if not callable(find) or not isinstance(shown, Mapping):
        return []
    return [entry for entry in find(shown, contract) if isinstance(entry, ReplacedLayout)]


def explain(entries: Sequence[ReplacedLayout], tofu: str) -> Tuple[str, List[str]]:
    """``(why, the ways on)`` for the gate's message. ``tofu`` is the command that runs OpenTofu
    by hand in the run's workdir (``data_dir.hand_command``)."""
    ways: List[str] = []
    for entry in entries:
        if entry.keep:
            ways.append(f"To keep {entry.table}, {entry.keep}")
        elif entry.record:
            ways.append(
                f"To keep {entry.table}, put back the OpenTofu state if you have a copy. If not, "
                "record the layout in the state, which changes nothing in the cloud "
                f"({tofu} apply {_targets(entry.record.split())}), then run this command again, "
                "or fluid plan --tofu for a saved plan"
            )
    by_hand = [entry for entry in entries if not entry.by_flag and entry.delete]
    if by_hand:
        them = "it" if len(by_hand) == 1 else "them"
        ways.append(
            f"To lose {', '.join(entry.table for entry in by_hand)} with every row instead, delete "
            f"{them} yourself ({'; '.join(entry.delete for entry in by_hand)}) and run this command "
            f"again, or fluid plan --tofu for a saved plan. {_FLAG} does not do it: the provider "
            "refuses to delete a table that was taken into a new state"
        )
    rest = [entry.table for entry in entries if entry.by_flag]
    if rest:
        again = f"{', '.join(rest)} and makes {'it' if len(rest) == 1 else 'them'} again"
        ways.append(
            f"To accept every loss the error names, re-run with {_FLAG}: it deletes {again}"
            if len(rest) == len(entries)
            else f"Once the others are settled, {_FLAG} deletes {again}"
        )
    return "; ".join(entry.why for entry in entries), ways


def _targets(triggers: Iterable[str]) -> str:
    return " ".join(f"-target={one}" for one in dict.fromkeys(triggers))


# ── a table that has the declared layout ─────────────────────────────────


def known(plugin: Any, contract: Mapping[str, Any], shown: Any) -> Dict[str, KnownLayout]:
    """``{address: known}`` of every table the plan replaces though it has the declared layout
    and is this product's (the plugin's ``known_layouts``). A plan that was not read, or a hook
    that raises, names none: the table stays replaced, and the gate stops the run."""
    find = getattr(plugin, "known_layouts", None)
    if not callable(find) or not isinstance(shown, Mapping):
        return {}
    try:
        return dict(find(shown, contract))
    except Exception:  # noqa: BLE001 - fail closed: what cannot be judged is not kept
        _LOG.debug("known_layouts of the plugin failed", exc_info=True)
        return {}


def follow(module_path: Path, entries: Mapping[str, KnownLayout]) -> bool:
    """Take the references to the tables' triggers out of the module at ``module_path``: the
    table's own, and those of what is recreated with it. A trigger that other tables share goes
    out of this table alone. Returns whether there was any."""
    if not entries:
        return False
    own = {entry.trigger for entry in entries.values()}
    document = json.loads(module_path.read_text(encoding="utf-8"))
    for kind, blocks in document["resource"].items():
        for name, body in blocks.items():
            entry = entries.get(f"{kind}.{name}")
            triggers = own | set(entry.shared if entry else ())
            lifecycle = body.get("lifecycle") or {}
            named = lifecycle.get("replace_triggered_by") or []
            left = [one for one in named if one not in triggers]
            if len(left) == len(named):
                continue
            lifecycle["replace_triggered_by"] = left
            if not left:
                del lifecycle["replace_triggered_by"]
            if not lifecycle:
                del body["lifecycle"]
    write_module(module_path, json.dumps(document, indent=2))
    return True


def check(plugin: Any, shown: Any, entries: Mapping[str, KnownLayout]) -> None:
    """The plan the run goes on with must hold or import every such table, with the partition
    keys it has, and only create its trigger; and it must be readable to say so."""
    if not entries:
        return
    why = (
        plugin.unkept_layouts(shown, entries)
        if isinstance(shown, Mapping)
        else ["the plan made again could not be read back"]
    )
    if why:
        raise CLIError(
            1,
            "table_layout_not_kept",
            {
                "error": "the plan made again does not keep a live table that has the declared "
                + ", ".join(sorted({one.what for one in entries.values()}))
                + " ("
                + "; ".join(why)
                + "); nothing was applied",
                "addresses": sorted(entries),
                "remediation": [
                    "Re-run the command: its plan is made again from the table as it is then. A "
                    "saved plan is not: run fluid plan --tofu again",
                    "If it fails again, put back the OpenTofu state if you have a copy, or record "
                    "the layout, which changes nothing in the cloud, and run it again: "
                    "tofu apply "
                    + _targets(one for entry in entries.values() for one in entry.triggers)
                    + " in the run's OpenTofu folder",
                ],
            },
        )


def say(logger: logging.Logger, entries: Mapping[str, KnownLayout]) -> None:
    """Name the tables the run takes back, and log them."""
    for entry in entries.values():
        cprint_literal(
            f"  partitions:  {excerpt(entry.table)} is kept, not replaced: its {entry.what} "
            f"{'is' if entry.what.endswith(('ing', 'ion')) and ' and ' not in entry.what else 'are'} "
            "the contract's, and the OpenTofu state gets the record of them it did not have",
            soft_wrap=True,
        )
    if entries:
        info(logger, "table_layout_recorded", tables=_as_record(entries))


def record_field(entries: Mapping[str, KnownLayout]) -> Dict[str, Any]:
    """``fluid plan --tofu``'s record of the tables its saved plan keeps, under ``planDigest``."""
    return {"keptLayouts": _as_record(entries)} if entries else {}


def check_bound(plugin: Any, shown: Any, record: Mapping[str, Any]) -> None:
    """``fluid apply plan.json``: the saved plan still keeps the tables its record names."""
    check(plugin, shown, _from_record(record.get("keptLayouts")))


def _as_record(entries: Mapping[str, KnownLayout]) -> List[Dict[str, Any]]:
    return [
        {
            "address": entry.address,
            "table": entry.table,
            "trigger": entry.trigger,
            "partitionKeys": [list(key) for key in entry.keys],
            **({"what": entry.what} if entry.what != _KEYS else {}),
            **({"shared": list(entry.shared)} if entry.shared else {}),
            **({"sizes": [list(size) for size in entry.sizes]} if entry.sizes else {}),
        }
        for _address, entry in sorted(entries.items())
    ]


def _pairs(listed: Any) -> Tuple[Tuple[str, str], ...]:
    return tuple(
        (str(pair[0]), str(pair[1]))
        for pair in (listed if isinstance(listed, list) else [])
        if isinstance(pair, list) and len(pair) == 2
    )


def _from_record(listed: Any) -> Dict[str, KnownLayout]:
    """The record's tables. One that cannot be read is kept with no keys, which no plan meets."""
    found: Dict[str, KnownLayout] = {}
    for one in listed if isinstance(listed, list) else []:
        one = one if isinstance(one, Mapping) else {}
        address = str(one.get("address") or "")
        found[address] = KnownLayout(
            address,
            str(one.get("table") or address),
            str(one.get("trigger") or ""),
            _pairs(one.get("partitionKeys")),
            shared=tuple(str(name) for name in one.get("shared") or ()),
            what=str(one.get("what") or _KEYS),
            sizes=_pairs(one.get("sizes")),
        )
    return found
