# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Apply-mode matrix for ``fluid apply --mode``.

Six modes express every realistic deploy decision a team makes, and two
more, ``reconcile`` and ``maintain``, deploy nothing (below the table). Per
the plan (Part 1):

    ┌──────────────────────┬───────────────────────┬────────────┬───────────────────┐
    │ Mode                 │ DDL                   │ DML        │ Existing data     │
    ├──────────────────────┼───────────────────────┼────────────┼───────────────────┤
    │ dry-run              │ render only           │ —          │ untouched         │
    │ create-only          │ CREATE IF NOT EXISTS  │ —          │ untouched         │
    │                      │ + fail-if-exists      │            │                   │
    │ amend (default)      │ ALTER ADD COLUMN IF   │ —          │ preserved         │
    │                      │ NOT EXISTS; views     │            │ new cols NULL     │
    │                      │ CREATE OR REPLACE     │            │                   │
    │ amend-and-build      │ same as amend         │ dbt run    │ preserved         │
    │                      │                       │ + dbt test │ transforms fresh  │
    │ replace              │ auto-snapshot →       │ —          │ **dropped**       │
    │                      │ CREATE OR REPLACE     │            │ backup retained   │
    │ replace-and-build    │ same as replace       │ dbt run    │ **dropped**       │
    │                      │                       │ --full     │ rebuilt           │
    └──────────────────────┴───────────────────────┴────────────┴───────────────────┘

``reconcile`` runs no DDL, no ``tofu`` and no build, and takes no plan: it
keeps the contract's always-on Spark streams running with the config the
last apply deployed, starting a stream that died again on its checkpoint
within its restart budget (``build_runners/spark/_reconcile.py``). A
keepalive, a scheduler task every few minutes, runs it with
``--build-id <stream>``.

``maintain`` likewise runs no DDL, no ``tofu`` and no build, and takes no
plan: it runs an Iceberg table's maintenance (``exposes[].iceberg.maintenance``,
backend spark) once, on the runtime of the build that writes the table, with
the job config the last apply deployed. The table's maintenance DAG runs it
with ``--expose-id <expose>``.

Destructive modes (``replace*``) require ``--allow-data-loss`` when the
environment is not dev OR the target has rows. ``create-only`` hard-fails
when the target already exists. ``dry-run`` renders DDL but makes zero
calls against the warehouse.

This module is pure — no provider imports — so mode-dispatch tests run
without any warehouse connection.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class ApplyMode(str, Enum):
    """The canonical apply modes. Order matches ``--mode`` flag's choice list
    (least-destructive → most-destructive, then build-augmented variants),
    then ``reconcile`` and ``maintain``, which deploy nothing.
    """

    DRY_RUN = "dry-run"
    CREATE_ONLY = "create-only"
    AMEND = "amend"
    AMEND_AND_BUILD = "amend-and-build"
    REPLACE = "replace"
    REPLACE_AND_BUILD = "replace-and-build"
    RECONCILE = "reconcile"
    MAINTAIN = "maintain"

    @classmethod
    def default(cls) -> "ApplyMode":
        """Default mode: additive schema evolution, data preserved. Matches
        Terraform's default apply semantics in spirit: safe forward motion."""
        return cls.AMEND


# ``canonical_choices`` — the list in argparse's ``choices=`` arg. Separated
# from the enum so the CLI module doesn't need to know about the Enum class
# directly; keeps the test surface narrow.
CANONICAL_CHOICES = [m.value for m in ApplyMode]

# ``fluid plan --mode`` names the mode a plan is made FOR. ``reconcile`` and
# ``maintain`` take no plan, so a plan for either could never be applied.
PLAN_CHOICES = [m.value for m in ApplyMode if m not in (ApplyMode.RECONCILE, ApplyMode.MAINTAIN)]


DESTRUCTIVE_MODES = {ApplyMode.REPLACE, ApplyMode.REPLACE_AND_BUILD}
BUILD_MODES = {ApplyMode.AMEND_AND_BUILD, ApplyMode.REPLACE_AND_BUILD}


def is_destructive(mode: ApplyMode) -> bool:
    """True for modes that DROP + recreate the target (``replace*``)."""
    return mode in DESTRUCTIVE_MODES


def needs_build(mode: ApplyMode) -> bool:
    """True for modes that invoke dbt / the build engine after DDL
    (``amend-and-build`` and ``replace-and-build``)."""
    return mode in BUILD_MODES


def is_dry_run(mode: ApplyMode) -> bool:
    """Dry-run mode renders DDL but never executes it. Separate from the
    generic ``--dry-run`` flag so ``--mode dry-run`` is unambiguous about
    what's being previewed (DDL only, no DML/build)."""
    return mode is ApplyMode.DRY_RUN


def is_reconcile(mode: ApplyMode) -> bool:
    """``reconcile`` deploys nothing: it restarts the contract's Spark streams that died,
    with the config the last apply deployed."""
    return mode is ApplyMode.RECONCILE


def is_maintain(mode: ApplyMode) -> bool:
    """``maintain`` deploys nothing: it runs an Iceberg table's maintenance once, with the
    job config the last apply deployed."""
    return mode is ApplyMode.MAINTAIN


def full_refresh_required(mode: ApplyMode) -> bool:
    """``replace-and-build`` must pass ``--full-refresh`` to dbt so the
    rebuilt table starts fresh instead of incremental-merging into a
    table that just got dropped."""
    return mode is ApplyMode.REPLACE_AND_BUILD


# ---------------------------------------------------------------------------
# Safety gate: --allow-data-loss required when destruction risk is real
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DataLossGateResult:
    """Return shape for ``check_data_loss_gate``. ``blocked=True`` means the
    caller must hard-fail before any DDL runs; ``reason`` carries the
    operator-facing message with the row count + env context. ``blocked=False``
    means either the gate doesn't apply (non-destructive mode) or the
    operator has passed the explicit opt-in."""

    blocked: bool
    reason: Optional[str] = None


def check_data_loss_gate(
    mode: ApplyMode,
    *,
    env: Optional[str],
    target_row_count: Optional[int],
    allow_data_loss: bool,
    snapshot_available: bool = True,
) -> DataLossGateResult:
    """Decide whether a destructive mode may proceed.

    ``snapshot_available`` says whether the apply engine that will actually
    run takes the pre-flight zero-copy snapshot. Only the native path does:
    its planners emit ``rollback_snapshot`` markers and the apply writes
    ``.fluid/rollback-state.json``. The OpenTofu engine — the default for
    every cloud in ``iac.cutover.OPENTOFU_DEFAULT_PROVIDERS`` — has no
    CTAS/CLONE step, so there is no backup table and ``fluid rollback`` has
    nothing to restore. The gate's message MUST reflect that: an operator
    who reads "will be snapshotted", passes ``--allow-data-loss`` and drops
    a populated table has been told they have a restore point they do not
    have.

    Rules (in order of evaluation):

    1. Non-destructive modes (``dry-run``, ``create-only``, ``amend*``)
       always pass. The gate only applies to ``replace*``.

    2. ``allow_data_loss=True`` (operator opt-in) always passes. The gate's
       job is to force an explicit opt-in, not to veto destruction outright.

    3. ``env == "dev"`` AND target has 0 rows (or row count unknown-but-
       empirically-empty) passes — dev scratch products routinely recreate
       themselves, forcing ``--allow-data-loss`` in that workflow creates
       pointless friction.

    4. Any destructive case not covered above: **blocked**. Message includes
       row count + env so the operator knows what they'd be dropping.

    ``target_row_count=None`` means "unknown" (e.g., the provider couldn't
    cheaply count rows, or the table doesn't exist yet). Treated as non-empty
    to err on the side of safety — better a false-positive block than a
    silent drop.
    """
    if not is_destructive(mode):
        return DataLossGateResult(blocked=False)

    if allow_data_loss:
        return DataLossGateResult(blocked=False)

    env_normalized = (env or "").strip().lower()
    is_dev = env_normalized in ("dev", "development")

    if is_dev and target_row_count == 0:
        return DataLossGateResult(blocked=False)

    # Compose an operator-facing message. The message has to be specific
    # enough that a human looking at a CI log can immediately see what's at
    # risk AND know the exact incantation to proceed.
    env_part = f"env={env!r}" if env else "env not set"
    if target_row_count is None:
        row_part = "target row count unknown (treating as populated)"
    elif target_row_count == 0:
        row_part = "target is empty"
    else:
        row_part = f"target has {target_row_count:,} row(s)"

    if snapshot_available:
        recovery_part = (
            "The pre-replace table will be snapshotted to <target>__backup_<ts> "
            "so `fluid rollback` can restore it."
        )
    else:
        recovery_part = (
            "NO SNAPSHOT WILL BE TAKEN: this contract applies through the "
            "OpenTofu engine, which has no CTAS/CLONE step, so no "
            "<target>__backup_<ts> table is created and `fluid rollback` will "
            "have no restore point. Back the target up yourself before "
            "proceeding."
        )
    reason = (
        f"--mode {mode.value} is destructive ({env_part}; {row_part}). "
        f"Pass --allow-data-loss to confirm the drop. {recovery_part}"
    )
    return DataLossGateResult(blocked=True, reason=reason)


# ---------------------------------------------------------------------------
# Mode parsing
# ---------------------------------------------------------------------------


def parse_mode(mode_arg: Optional[str]) -> ApplyMode:
    """Parse a user-supplied ``--mode`` value into a canonical :class:`ApplyMode`.

    Returns the default mode (``amend``) when ``mode_arg`` is ``None``
    or not a string (defensive — argparse always sends strings, but
    test harnesses passing MagicMock should not fall through to
    ``ApplyMode("MagicMock")``).
    """
    if not isinstance(mode_arg, str):
        return ApplyMode.default()
    try:
        return ApplyMode(mode_arg)
    except ValueError:
        raise ValueError(
            f"unknown --mode value: {mode_arg!r}. Valid: {', '.join(CANONICAL_CHOICES)}"
        ) from None


__all__ = [
    "ApplyMode",
    "BUILD_MODES",
    "CANONICAL_CHOICES",
    "PLAN_CHOICES",
    "DESTRUCTIVE_MODES",
    "DataLossGateResult",
    "check_data_loss_gate",
    "full_refresh_required",
    "is_destructive",
    "is_dry_run",
    "is_maintain",
    "is_reconcile",
    "needs_build",
    "parse_mode",
]
