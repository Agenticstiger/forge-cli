# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live table parameters the contract does not write, kept by every command that plans.

A partitioned Glue table ignores its parameters by key, so that a change of its Athena
projection reaches the live table (``iac/providers/aws_table_parameters.py``). A parameter
that a person or an engine set, and that the module names nowhere, would then be removed.
Only the plan shows which those are, so the plan is made again with them in the table's
``ignore_changes``, for this run only: the pattern of :mod:`._apply_table_hold`, whose
:func:`~._apply_table_hold.hold_still` writes them. The table can still be updated, which is
where this differs from a hold: the plan made again must only remove none of them.

``fluid apply`` (its dry run and the apply after a build too) and ``fluid plan --tofu`` run
it in the engine's ``_plan_holding_tables``; ``fluid diff`` and ``fluid verify
--state-drift`` in ``_diff_state``.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping

from fluid_build._contract_loader import CLIError
from fluid_build.cli.console import cprint_literal
from fluid_build.iac.table_hold import TableHold
from fluid_build.util.excerpt import excerpt

from ._apply_table_hold import Held
from ._logging import info

#: Parameter names printed per table before the rest is counted.
_NAMES_SHOWN = 10


def kept(plugin: Any, shown: Any) -> Dict[str, Held]:
    """``{address: held}`` of every table whose in-place update in the saved plan removes
    live parameters the module does not write (the plugin's ``unwritten_parameters``).
    ``shown`` is the plan as ``tofu show -json`` prints it."""
    find = getattr(plugin, "unwritten_parameters", None)
    if not callable(find) or not isinstance(shown, Mapping):
        return {}
    return {
        address: Held(address, hold)
        for address, hold in find(shown).items()
        if isinstance(hold, TableHold) and hold.attributes
    }


def check_kept(plugin: Any, shown: Any) -> None:
    """The plan made again must remove none of them, and must be readable to say so."""
    if not isinstance(shown, Mapping):
        raise _not_kept("the plan made again could not be read back", [])
    left = kept(plugin, shown)
    if left:
        raise _not_kept(
            "the plan made again still removes " + "; ".join(map(_line, left.values())),
            sorted(left),
        )


def say_kept(logger: logging.Logger, found: Mapping[str, Held]) -> None:
    """Name the parameters the run keeps, and log them."""
    for entry in found.values():
        # soft_wrap: a piped run (a CI log) keeps each line whole; Rich would cut it at 80.
        cprint_literal(
            f"  parameters:  kept as they are, not written by the contract: {_line(entry)}",
            soft_wrap=True,
        )
    if found:
        info(logger, "table_parameters_kept", tables=[entry.as_event() for entry in found.values()])


def _line(entry: Held) -> str:
    names = entry.hold.drift
    more = len(names) - _NAMES_SHOWN
    shown = ", ".join(excerpt(name) for name in names[:_NAMES_SHOWN])
    return f"{shown}{f' and {more} more' if more > 0 else ''} on {excerpt(entry.table)}"


def _not_kept(error: str, addresses: List[str]) -> CLIError:
    return CLIError(
        1,
        "table_parameters_not_kept",
        {
            "error": f"{error}; nothing was applied",
            "addresses": addresses,
            "remediation": [
                "Re-run the command: its plan is made again from the table as it is then",
                "If it fails again, remove the parameters it names from the live table, or "
                "report it as a bug",
            ],
        },
    )
