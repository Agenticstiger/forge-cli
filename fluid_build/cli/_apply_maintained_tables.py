# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tables forge only maintains, in the OpenTofu engine (``cli/_apply_opentofu_engine.py``).

Governing one that is not this product's writes on somebody else's table, so it takes the flag
that taking a table over does: ``--adopt-tables``. The plugin reads which from the saved plan
(``unowned_table_writes``). ``fluid apply``, its dry run and ``fluid plan --tofu`` stop the
same way; a saved plan governs the tables its record names (``governedTables``, under
``planDigest``).
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Collection, List, Mapping, Optional

from fluid_build._contract_loader import CLIError
from fluid_build.cli.console import cprint_literal
from fluid_build.iac.adoption import ADOPT_TABLES_FLAG
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import plugin_removed
from fluid_build.util.excerpt import excerpt

from ._logging import warn

_EVENT = "maintained_table_not_owned"

#: Addresses printed before the rest is counted.
_SHOWN = 10


def say_forgotten(
    plugin: Any, contract: Mapping[str, Any], actions: Any, forgotten: Collection[str]
) -> None:
    """Name what the plan takes out of the state for the module's ``removed`` blocks, which the
    plan's counts leave out. For a plugin that sets ``says_forgotten``; one that words its own
    does not. ``forgotten`` are the addresses the plan forgets. A plugin's ``forgotten_notices``
    words what it says of them either way."""
    notices = getattr(plugin, "forgotten_notices", None)
    for line in notices(sorted(forgotten)) if callable(notices) and forgotten else []:
        cprint_literal(line, soft_wrap=True)
    if not getattr(plugin, "says_forgotten", False) or not forgotten:
        return
    mine = sorted(set(forgotten).intersection(plugin_removed(plugin, contract, actions)))
    if not mine:
        return
    more = len(mine) - _SHOWN
    cprint_literal(
        f"  state:       forgets {len(mine)} resource(s), nothing is destroyed: "
        + ", ".join(mine[:_SHOWN])
        + (f" and {more} more" if more > 0 else ""),
        soft_wrap=True,
    )


def check_owner(
    plugin: Any,
    contract: Mapping[str, Any],
    read_plan: Callable[[], Any],
    asked: bool,
    logger: logging.Logger,
    recorded: Optional[Collection[str]] = None,
) -> List[str]:
    """Refuse the plan that would govern a table of another owner. ``asked``: the run has
    ``--adopt-tables``; ``recorded``: the tables a saved plan's record names, which then decide.
    Returns the tables the run goes on to govern."""
    find = getattr(plugin, "unowned_table_writes", None)
    if not callable(find):
        return []
    try:
        found = find(contract, read_plan)
    except UnsupportedBindingError as exc:
        raise CLIError(
            1,
            _EVENT,
            {"kind": exc.kind, "error": str(exc), "remediation": list(exc.remediation)},
        ) from None
    allowed = [
        entry for entry in found if (asked if recorded is None else entry.table in set(recorded))
    ]
    refused = [entry for entry in found if entry not in allowed]
    if refused:
        lines = [
            f"{excerpt(entry.table)} ("
            + (
                f"made for {excerpt(entry.owner)}"
                if entry.owner
                else "no marker that names a product"
            )
            + f"): would write {', '.join(entry.writes)}"
            for entry in refused
        ]
        raise CLIError(
            1,
            _EVENT,
            {
                "error": f"{len(refused)} table(s) the contract only maintains are not this "
                "product's: " + "; ".join(lines) + ". forge governs a table it does not own "
                "only when asked; nothing was applied",
                "tables": [entry.table for entry in refused],
                "remediation": [
                    f"To govern them, re-run with {ADOPT_TABLES_FLAG}, or make the plan with "
                    f"'fluid plan --tofu {ADOPT_TABLES_FLAG}' and apply it",
                    "To leave their access to their owner, remove governance.lakeFormation "
                    "from the expose",
                ],
            },
        )
    for entry in allowed:
        cprint_literal(
            f"  adoption:    governs {excerpt(entry.table)}, which is not this product's: "
            f"{', '.join(entry.writes)}",
            soft_wrap=True,
        )
    if allowed:
        warn(
            logger,
            "maintained_table_governance_accepted",
            tables=[entry.table for entry in allowed],
        )
    return [entry.table for entry in allowed]
