# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The plan review's stop for a declared column its table does not have yet.

The module is applied before the build that writes a table's columns. When the contract gains a
column and, in the same change, something that reads it, the cloud refuses the reader in the
middle of ``tofu apply``, after what it replaces is dropped, and the build that would add the
column never runs. The apply stops before ``tofu apply`` instead, with everything as it was.

Which columns count is the plugin's call, through the optional capability
``plan_unbuilt_columns(plan, contract)``: one line for each, naming the table, the column and what
reads it. No flag lets the apply on, as none would make it work. ``fluid plan --tofu`` says ahead
that the apply will stop.

Two applies go on, and say what is missing: what they put on a table matters more than the reader
that fails. The apply after a build puts back what the build took off its tables. An apply whose
plan puts a mask or a row filter back on a table does the same for one that something else made
again, and stopping it would leave that table open until someone changed the contract.
"""

from __future__ import annotations

from typing import List

#: The event the stop is raised as.
EVENT = "opentofu_new_column_gate"

_WAY_ROUND = (
    (
        "Take out what reads the column, or write it as it was before, keep the column in "
        "contract.schema, and run fluid apply --mode amend-and-build, whose build makes it. Then "
        "make the rest of the change and run fluid apply again."
    ),
    (
        "If the build can run without fluid apply, run it first instead, and then fluid apply on "
        "the contract. A plan saved before the build still shows the table as it was."
    ),
)


def review(lines: List[str], protected: List[str], *, enforce: bool, after_build: bool) -> str:
    """Stop the apply for ``lines``, or return what to print when it goes on: ``after_build``,
    when the plan protects tables again (``protected``, their names), and with ``enforce=False``
    (``fluid plan --tofu``), which only says what the apply will do."""
    from fluid_build.cli._common import CLIError

    listed = "".join(f"\n    - {line}" for line in lines)
    ways = "".join(f"\n    {way}" for way in _WAY_ROUND)
    if after_build:
        return (
            "\n  the build did not add a column the contract declares, or not with its type:"
            f"{listed}\n  The apply goes "
            "on, to put back what the build took off its tables. What reads the column fails."
        )
    if protected:
        goes_on = "goes on" if enforce else "will go on where the other checks let it"
        return (
            "\n  something this plan creates reads a column its table does not have, or has with "
            f"another type:{listed}\n  "
            f"The apply {goes_on}, as it also puts a mask or a row filter back on "
            f"{', '.join(protected)}. What reads the column fails, and so does the run; what it "
            "replaces is gone (a view with its grants, or the expiry a table had) until that is "
            f"mended. To mend that:{ways}"
        )
    if not enforce:
        return (
            "  this plan creates something that reads a column its table does not have, or has "
            f"with another type: `fluid apply` will stop{listed}{ways}"
        )
    stop = CLIError(
        1,
        EVENT,
        {
            "error": "the apply stops before tofu apply, so every table, view, grant, quality "
            "rule and expiry stays as it is: "
            + "; ".join(lines)
            + ". Only the build adds a column or changes its type, and it runs after this apply"
        },
    )
    stop.suggestions = list(_WAY_ROUND)
    raise stop


__all__ = ["EVENT", "review"]
