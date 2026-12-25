# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A live table the plan replaces for its layout, in the OpenTofu engine.

:func:`replaced` reads which ones from the saved plan (the plugin's ``replaced_layouts``), and
the data-loss gate names each with what the replacement takes away and how to keep the table
(:func:`explain`). ``--allow-data-loss`` comes last: it deletes the table.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Sequence, Tuple

from fluid_build.iac.table_layout import ReplacedLayout

_FLAG = "--allow-data-loss"


def may_find(plugin: Any, removals: Sequence[Any]) -> bool:
    """Can the plan replace a table for its layout? Only one that removes something, with a
    plugin that says which tables."""
    return bool(removals) and callable(getattr(plugin, "replaced_layouts", None))


def replaced(plugin: Any, shown: Any) -> List[ReplacedLayout]:
    """The live tables the plan replaces for their layout. ``shown`` is the saved plan as
    ``tofu show -json`` prints it; one that was not read names none."""
    find = getattr(plugin, "replaced_layouts", None)
    if not callable(find) or not isinstance(shown, Mapping):
        return []
    return [entry for entry in find(shown) if isinstance(entry, ReplacedLayout)]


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
                "record the keys in the state, which changes nothing in the cloud "
                f"({tofu} apply -target={entry.record}), then run this command again, "
                "or fluid plan --tofu for a saved plan"
            )
    tables = ", ".join(entry.table for entry in entries)
    again = "it" if len(entries) == 1 else "them"
    ways.append(
        f"To accept every loss the error names, re-run with {_FLAG}: it deletes {tables} and "
        f"makes {again} again"
    )
    return "; ".join(entry.why for entry in entries), ways
