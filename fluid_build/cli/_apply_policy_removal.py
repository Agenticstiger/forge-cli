# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The plan review's stop for governance an apply would take off a table.

A row access policy or a column masking policy on a table decides what its readers see. When a
saved plan would take one off a table that stays, and the contract does not declare it, the
apply stops before ``tofu apply``, unless ``--allow-policy-removal`` is given: the readers
would see every row, or the column as stored, from that apply on. A policy someone attached
outside forge is the common case, and so is one the contract declared before and no longer
does.

The check is its own, beside the data-loss gate and not a part of it: removing a policy loses
no data, and a run that passes ``--allow-data-loss`` for a table it means to replace has not
said anything about who reads it. Which changes count is the plugin's call, through the
optional capability ``plan_policy_removals(plan, contract)``: one line for each policy the
saved plan (``tofu show -json``) takes off, each naming the object and the policy as printed
text, with its fix. A plugin without it plans as before. ``fluid plan --tofu`` says ahead that
the apply will stop, and the apply after a build that stops says the build ran
(:func:`after_build`).
"""

from __future__ import annotations

import logging
from typing import Any, List, Mapping, Optional

#: The flag that lets an apply take such a policy off.
FLAG = "--allow-policy-removal"

#: The event the stop is raised as.
EVENT = "opentofu_policy_removal_gate"


def policy_removals(eng: Any, changes: Mapping[str, int], shown: Any) -> List[str]:
    """What the saved plan in the run's workdir takes off that the contract does not declare,
    one line each, from the plugin's ``plan_policy_removals``; ``[]`` for a plugin without it
    or a plan that changes nothing. Fails closed: a plan that changes something and cannot be
    read back counts."""
    from fluid_build.cli import _apply_opentofu_engine as engine
    from fluid_build.iac import runner

    review = getattr(eng.plugin, "plan_policy_removals", None)
    if not callable(review) or not any(
        int(changes.get(kind, 0)) for kind in ("add", "change", "remove")
    ):
        return []
    if shown is engine._UNREAD:
        shown = runner.tofu_show_plan(eng.workdir, plan_file=engine._WORKDIR_PLAN, env=eng.env)
    if shown is None:
        return [
            "the saved plan could not be read back, so a row access or masking policy it "
            "takes off cannot be ruled out"
        ]
    # A plugin's line may carry more than its text (``without_fix``): keep it as it is.
    return [line if isinstance(line, str) else str(line) for line in review(shown, eng.contract)]


def _listed(lines: List[str]) -> str:
    return "".join(f"\n    - {line}" for line in lines)


def stop_for_policy_removal(
    args: Any, logger: logging.Logger, lines: List[str], *, enforce: bool = True
) -> Optional[Any]:
    """The stop to raise (a ``CLIError``), its lines said, unless ``--allow-policy-removal``
    was given; ``None`` when there is nothing to stop, or the flag lets the apply on (which
    :func:`announce` says once every gate has passed). With ``enforce=False`` (``fluid plan
    --tofu``) it only says that the apply will stop: the flag belongs to the apply."""
    from fluid_build.cli._common import CLIError
    from fluid_build.cli.console import cprint_literal

    if not lines:
        return None
    if not enforce:
        cprint_literal(
            "  this plan takes a row access or masking policy off a table: `fluid apply` will "
            f"stop unless given {FLAG}" + _listed(lines)
        )
        return None
    if getattr(args, "allow_policy_removal", False):
        return None
    cprint_literal(
        "\n  the plan takes a row access or masking policy off a table:" + _listed(lines)
    )
    stop = CLIError(
        1,
        EVENT,
        {"error": f"the apply stops before tofu apply, as {FLAG} is not given: " + _joined(lines)},
    )
    stop.policy_lines = list(lines)  # for :func:`after_build` and :func:`with_data_loss`
    return stop


def announce(args: Any, logger: logging.Logger, lines: List[str]) -> None:
    """Once every gate of the plan review has passed: the policies ``--allow-policy-removal``
    lets the apply take off, said and logged at WARNING. A dry run says what a run without
    ``--dry-run`` takes off, and logs nothing: it takes nothing off."""
    from fluid_build.cli.console import cprint_literal

    if not lines or not getattr(args, "allow_policy_removal", False):
        return
    if getattr(args, "dry_run", False):
        cprint_literal(
            f"\n  {FLAG}: a run without --dry-run takes these policies off:" + _listed(lines)
        )
        return
    cprint_literal(
        f"\n  {FLAG}: the apply takes these policies off, and the readers of each table see "
        "what they held back:" + _listed(lines)
    )
    logger.warning(
        "%s: the apply takes %d row access or masking policy attachment(s) off", FLAG, len(lines)
    )


def _joined(lines: List[str]) -> str:
    return "; ".join(lines)


def with_data_loss(refused: Any, stop: Any) -> Any:
    """The data-loss gate's refusal when the stop holds too: the same event, its error saying
    both, so a run that reads the error and not the screen sees both."""
    from fluid_build.cli._common import CLIError

    context = dict(refused.context or {})
    context["error"] = (
        f"{context.get('error', '')}. The apply also stops for the policies it takes off, as "
        f"{FLAG} is not given: " + _joined(stop.policy_lines)
    )
    both = CLIError(1, refused.event, context)
    both.policy_lines = list(stop.policy_lines)
    return both


#: What the apply after a build says after its lines: why its flag is off, and the way on.
_AFTER_BUILD = (
    f"This run's {FLAG} covers only the apply before the build. These policies are on the "
    "table after the build. To keep one, declare its rule in the contract. To drop one, take "
    f"it out of the build first, then run fluid apply with {FLAG}"
)


def _bare(lines: List[str]) -> str:
    """The lines without their own fixes (``without_fix``), for a message that names its own."""
    return _joined([getattr(line, "without_fix", line) for line in lines])


def after_build_also(refused: Any) -> str:
    """For the apply after a build that the data-loss gate refused: what the policy stop adds to
    its message, ``""`` when it did not hold."""
    lines = getattr(refused, "policy_lines", None)
    if not lines:
        return ""
    return (
        f". The apply after the build also stops for the policies it takes off: {_bare(lines)}. "
        + _AFTER_BUILD
    )


def after_build(stopped: Any) -> Any:
    """The stop raised by the apply that follows a build (``apply_again_after_build``), with
    the same event: the build ran, the apply after it stopped, this run's flag covered only the
    apply before the build, and the way on. Its lines go without their own fixes, which name
    the flag this apply was not given."""
    from fluid_build.cli._common import CLIError

    lines = getattr(stopped, "policy_lines", None)
    said = _bare(lines) if lines else str((stopped.context or {}).get("error", ""))
    return CLIError(
        1,
        EVENT,
        {
            "error": f"the build ran, and the apply after it stopped before tofu apply: {said}. "
            f"{_AFTER_BUILD}. Until an apply after the build runs, what the build took off the "
            "table (its grants, masks and tags) stays off."
        },
    )
