# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""High-level async facade over the 11-stage CLI pipeline.

Phase 1 of the engine-as-library refactor (FLUID master roadmap
"Move 10"). In-process consumers — the FLUID Command Center backend,
hosted runners, CI tooling — call these async functions instead of
shelling out to ``python -m fluid_build.cli``. The CLI itself remains
the canonical consumer; this module is a thin wrapper around the same
``cli/<stage>.run()`` functions the CLI binary already calls.

Phase 1 scope
-------------

* Async surface: every public callable is ``async``. The underlying
  stage code is synchronous + uses argparse internally; this wrapper
  runs each stage in a worker thread (no behavior change). One
  stage (``publish``) already had an ``async def run_async`` upstream
  — we wire to that directly without the thread hop.

* Eleven commands covered. Phase 1 shipped ``validate``, ``plan``,
  ``apply``, ``diff``, ``publish``; Phase 1.1 added the remaining
  six 11-stage pipeline commands (``bundle``, ``verify``,
  ``policy_apply``, ``generate_artifacts``, ``validate_artifacts``,
  ``schedule_sync``). ``fluid generate`` itself is a subcommand
  router; consumers call ``generate_artifacts`` directly today;
  ``generate_iac`` / ``generate_ci`` are sequenced for follow-ups.

* No new logic. No new validation. No new error semantics. Each
  wrapper builds an ``argparse.Namespace`` mimicking the CLI's
  expected shape, runs the stage, and returns a typed result
  carrying exit code + captured stdout/stderr + any artifacts the
  stage left on disk.

* Single package: ``fluid_forge_engine`` ships inside ``fluid-forge``
  (no separate distribution). Importable as ``from fluid_build.engine
  import validate, plan, apply, ...``. Matches Pulumi's
  ``pulumi.automation`` model.

Phase 2 (separate work) will refactor each stage's ``run()`` into a
typed pure function + a thin CLI shim, eliminating the
argparse.Namespace round-trip and producing structured outputs
directly from the stage logic. Phase 1 is deliberately faithful to
the existing CLI semantics so the cutover can be incremental.

Provider plugin contract is intentionally out of scope (master-
roadmap Domain 12).

Phase 1 limits — READ BEFORE INTEGRATING
----------------------------------------

The wrapper is a true thin pass-through. That means it inherits some
behaviour from the CLI that is sharp-edged when invoked in-process.
Each of these is documented per-stage too; this section is the
all-in-one summary.

1. **Concurrency**: stage calls **serialize through a process-wide
   lock** (``_STAGE_LOCK``). ``contextlib.redirect_stdout`` is process-
   global and not safe for concurrent threaded use — the lock is the
   pragmatic Phase 1 fix. Two ``await engine.validate(...)`` calls in
   the same process will not run in parallel even when wrapped in
   ``asyncio.gather``. They run in the order they came, and a call that
   waits blocks neither the event loop nor a worker of its default
   thread pool, ``publish`` included. The queue has no limit: a host that
   serves several callers limits how many calls one of them may have
   waiting. Phase 2 (pure-function stages, structured
   output) removes the need for stdout capture and this lock.

2. **Cancellation is best-effort**: every wrapper except ``publish``
   dispatches to a worker thread, and Python threads cannot be
   cancelled. A call that is cancelled or times out while it waits for its
   turn never runs, as long as its event loop is free to notice in time.
   Once it runs, it goes on: when the awaiting task is
   cancelled, the stage thread keeps running — possibly for hours against
   a real cloud. Callers must assume side-effects continue after
   ``CancelledError``.

3. **A call leaves ``os.environ`` as it found it**: a stage may load
   the process-CWD dotenv files into the process environment, or add,
   change or remove a name while it runs. Every wrapper, ``publish``
   included, runs with python-dotenv's ``load_dotenv`` switched off, as
   the command line does, takes a snapshot of ``os.environ`` before the
   call and puts it back when the call ends, also when the call raises.
   The lock serialises engine calls only, so a change a host thread or
   task makes to ``os.environ`` while a call runs can be undone, and
   python-dotenv's ``load_dotenv`` does nothing in the whole process
   while a call runs, unless the operator exported the switch with a
   value that leaves loading on (``publish`` awaits with both in place). A stage that
   has started and stops being awaited because of a timeout or a cancelled task keeps running
   in its thread and restores when it ends; ``publish`` restores when it
   is cancelled. A host changes ``os.environ`` between engine calls and,
   after a timeout, once that stage has ended (taking ``_STAGE_LOCK``
   waits for it).

4. **Kwarg names are stable from this PR forward**: the engine surface
   is now a public API. Adding new optional kwargs is fine; renaming or
   removing existing ones is a breaking change. Phase 2's pure-function
   refactor preserves these names where possible and marks any
   rename as a deliberate API break.

5. **Captured stderr includes log records**: the wrapper attaches a
   handler to ``fluid_build.cli.<stage>`` for the call duration so
   ``result.stderr`` carries the stage's ``logger.info / .warning /
   .error`` output alongside raw ``print()``. Captured stdout is
   ``print()``-only.

6. **Lazy stage imports**: each stage module is imported on first call.
   First ``apply`` pays the Rich + dbt-runner import cost (hundreds of
   ms); subsequent calls are fast.

7. **Timeouts are soft**: every public callable accepts
   ``timeout: float | None = None``. When the timeout fires, the
   awaiter receives ``TimeoutError`` but the underlying thread keeps
   running (per (2) above). Use as a soft signal that something's
   stuck, not a hard kill.

8. **Result types are named ``<Stage>StageResult``**:
   :class:`ValidateStageResult`, :class:`PlanStageResult`, …,
   :class:`PublishStageResult`. The ``StageResult`` suffix
   disambiguates from same-named types elsewhere in the codebase
   (notably ``providers.catalogs.base.PublishResult`` which lives
   at ``PublishStageResult.artifacts["publish"]``).

9. **Artifacts are read-only**: ``result.artifacts`` returns a
   :class:`types.MappingProxyType` view. Reads (``[k]``, ``get``, ``in``,
   iteration) work normally; mutation raises ``TypeError``. Use
   ``dict(result.artifacts)`` for a mutable copy.

Example
-------

::

    from pathlib import Path
    from fluid_build.engine import validate, ValidateStageResult

    async def check(contract_path: Path) -> bool:
        result: ValidateStageResult = await validate(contract_path)
        if not result.success:
            print(result.stderr)
            return False
        return True

See also
--------

* ``fluid_build/api/`` — the governed *extension* contract that third-
  party Provider/Runner implementations target. This module is the
  *consumer* contract, layered on top.
* ``cli/<stage>.py`` — the canonical implementation of each stage.
* docs/architecture/ENGINE-AS-LIBRARY.md in the Command Center repo
  for the broader rationale and migration plan.
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import io
import json
import logging
import os
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_for_futures
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, ClassVar, Iterator, Mapping, Optional

__all__ = [
    # Exceptions
    "EngineError",
    "EngineUsageError",
    "ValidateFailed",
    "PlanFailed",
    "ApplyFailed",
    "DiffFailed",
    "PublishFailed",
    "BundleFailed",
    "VerifyFailed",
    "PolicyApplyFailed",
    "GenerateArtifactsFailed",
    "ValidateArtifactsFailed",
    "ScheduleSyncFailed",
    # Result types — every engine stage returns one of these. The
    # ``StageResult`` suffix disambiguates them from same-named types
    # elsewhere in the codebase (e.g. ``providers.catalogs.base.PublishResult``).
    "StageResult",
    "ValidateStageResult",
    "PlanStageResult",
    "ApplyStageResult",
    "DiffStageResult",
    "PublishStageResult",
    "BundleStageResult",
    "VerifyStageResult",
    "PolicyApplyStageResult",
    "GenerateArtifactsStageResult",
    "ValidateArtifactsStageResult",
    "ScheduleSyncStageResult",
    # Public callables
    "validate",
    "plan",
    "apply",
    "diff",
    "publish",
    "bundle",
    "verify",
    "policy_apply",
    "generate_artifacts",
    "validate_artifacts",
    "schedule_sync",
]


# ── Helpers shared across the module ──────────────────────────────────


# Strip ANSI escape sequences from text. Used by ``EngineError`` so a
# truncated error message never includes a half-cut escape sequence
# (Rich emits these in apply's output and ``stderr[:200]`` could
# straddle one). Compile once, share across calls.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def _strip_ansi(text: str) -> str:
    """Remove ANSI color escape sequences from ``text``."""
    return _ANSI_RE.sub("", text)


def _truncate(text: str, limit: int = 200) -> str:
    """Truncate ``text`` with a count hint past the limit. Used by
    ``StageResult.__repr__`` to keep result reprs manageable when the
    stage emitted KB-sized Rich progress output."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... ({len(text) - limit} more chars)"


# ── Concurrency and capture safety ────────────────────────────────────
#
# IMPORTANT FOR CONSUMERS
# -----------------------
#
# Phase 1's capture mechanism (``contextlib.redirect_stdout`` +
# ``redirect_stderr``) patches process-global ``sys.stdout`` / ``sys.stderr``.
# Python's contextlib docs state this is unsafe for "library code and
# most threaded applications" — exactly our situation.
#
# To avoid silent cross-contamination of captured output between concurrent
# in-process calls, the engine acquires a **process-wide lock**
# (``_STAGE_LOCK``) for the duration of each ``_run_sync_stage`` call.
# Calls into the engine therefore **serialize** through this lock — even
# when wrapped in ``asyncio.gather(...)``.
#
# Why a lock and not per-thread fd dup (à la ``wurlitzer``)? The fd-dup
# approach handles C-extension output too, but it's a complexity bump
# (per-thread pipes, drain threads, OS-specific fd handling) and a new
# dependency. Phase 1 prioritises correctness over throughput. Phase 2
# replaces this with per-stage pure functions that emit structured
# output directly — at which point neither stdout capture nor this lock
# is needed.
#
# Cancellation
# ------------
#
# ``await engine.apply(...)`` (and every other ``_run_sync_stage`` call)
# dispatches to a worker thread. Python threads CANNOT be cancelled.
# When a consumer's task is cancelled (timeout, client disconnect, shutdown)
# the awaiter receives ``CancelledError`` but the underlying stage thread
# keeps running — possibly for hours against a real cloud. Provider
# connections stay open, side-effects keep happening.
#
# Cancellation is therefore **best-effort** in Phase 1. A future
# ``CancellationToken`` mechanism (Pulumi automation API style) is part of
# Phase 2's pure-function refactor.
#
# Multi-tenant env mutation by a stage
# ------------------------------------
#
# A stage such as ``fluid_build.cli.apply.run`` or ``fluid_build.cli.verify.run``
# calls ``hydrate_dotenv(<invocation dir>, ...)``, which writes the **process's**
# working-directory dotenv into ``os.environ``. In a server consumer running
# multiple tenants' calls, that would carry one tenant's values into the next
# call. Every engine call therefore runs inside :func:`_isolated_environment`,
# which switches python-dotenv's loading off, takes a snapshot of ``os.environ``
# first and puts it back at the end. The lock above serialises engine calls and
# nothing else, so the restore can undo a change that a host thread makes to
# ``os.environ`` while a stage runs.
#
# Several callers in one process
# ------------------------------
#
# The secrets a call registers for masking are not known to the next one, which may
# be another caller's. The lock keeps two calls from seeing each other's. What the
# host registers stays, also during a call. The host's own log lines are masked for
# the last 64 secrets of earlier calls too (or all of the last call, if it had
# more), so a line written soon after a call holds none of them.
#
# What the caller gets is masked inside the call: ``stderr``, the texts of an
# exception and of a publish report. ``stdout`` and the artifacts are returned
# as the stage wrote them. A text that an exception builds itself, in its own
# ``__str__`` from an object it holds, is not masked in the exception: log it,
# and give the caller its type and exit code. Do not use the redactor on a text
# for a caller: while another call runs, it knows that call's secrets.
#
# Let the host register its own secrets before the first call: what a thread
# registers is counted by when the thread started.
#
# Every call shares the secrets that the host registered. Give the host's process
# only credentials that all callers may use. A host that runs
# ``fluid_build.cli`` functions without this module has none of this: it is
# judged as a command line is, with the environment and every registered secret
# as its own.
_STAGE_LOCK = threading.Lock()

# Waiting for a turn
# ------------------
#
# Calls wait for the lock in one worker thread of the engine's own, in the order
# they came, and a stage runs there when its turn comes. Not in the loop's
# default pool: enough waiting calls would take every worker of it, and a running
# publish needs one. Not in the event loop either: a publish holds the lock
# while it awaits, so a second one that blocked the loop would wait for ever.
_turns = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fluid-engine")


def _start_anew_in_a_child() -> None:
    """A forked child has the worker's pool without its thread, and the lock as it was, perhaps
    held by a thread that does not exist there."""
    global _STAGE_LOCK, _turns
    _STAGE_LOCK = threading.Lock()
    _turns = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fluid-engine")


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_start_anew_in_a_child)


async def _take_turn() -> threading.Lock:
    """Wait for the stage lock without blocking the loop; the caller releases what this returns.
    A caller that is cancelled while it waits gives its turn back."""
    lock = _STAGE_LOCK
    loop = asyncio.get_running_loop()

    def wait() -> bool:
        lock.acquire()
        if loop.is_closed():  # nobody is left who would release it
            lock.release()
            return False
        return True

    def give_back(turn: Future[bool]) -> None:
        if turn.result():
            lock.release()

    turn = _turns.submit(wait)
    try:
        await asyncio.wrap_future(turn)
    except BaseException:
        if not turn.cancel():  # it has the lock already, or will get it
            turn.add_done_callback(give_back)
        raise
    return lock


@contextmanager
def _isolated_environment() -> Iterator[None]:
    """Run one engine call with python-dotenv's loading off, then undo what the call did.

    The call runs with the switch that stops ``load_dotenv`` on, as the command
    line does, from its first line: a library the stage runs (dbt, litellm) cannot
    read a project's ``.env`` without the protected-name filter. An operator's own
    value for the switch is kept.

    When the call ends, also when it raises, ``os.environ`` is exactly as it was when
    the call began: names the call added are removed, and names it changed or
    removed are put back. The restore works name by name, as ``pytest``'s
    ``monkeypatch`` does, and never empties the mapping (``unittest.mock.patch.dict``
    clears it and fills it again), so a reader in another thread never sees an
    environment with nothing in it. What ``dotenv_store`` recorded about the call is
    put back with it, and what it filled into contracts and the secrets it registered are
    forgotten (``secret_redactor.secrets_of_one_call``): the next call may be another caller's.
    So what leaves the call is masked inside it (:func:`_masked_at_the_end`). A name the call
    took out on purpose is not put back: the store token ``fluid ship`` hands a stage
    (``secrets._ship_token.TAKEN_NAMES``) is read once and its pipe closed, and neither the
    token nor the number of the closed pipe may return to an environment that later children
    inherit.

    Use it inside :data:`_STAGE_LOCK`: it is not safe against another thread that
    writes ``os.environ`` at the same time.
    """
    from fluid_build.credentials.dotenv_store import dotenv_loading_switched_off
    from fluid_build.iac.published_texts import forget_warnings
    from fluid_build.observability.secret_redactor import secrets_of_one_call
    from fluid_build.secrets._ship_token import TAKEN_NAMES, of_one_call
    from fluid_build.util.env_templates import forget_filled_after
    from fluid_build.util.prose_masking import hosted

    before = os.environ.copy()
    try:
        with dotenv_loading_switched_off(), forget_filled_after(), hosted(), secrets_of_one_call():
            with of_one_call():
                yield
    finally:
        forget_warnings()
        for name in set(os.environ) - set(before):
            os.environ.pop(name, None)
        for name, value in before.items():
            if name in TAKEN_NAMES and name not in os.environ:
                continue
            if os.environ.get(name) != value:
                os.environ[name] = value


# ── Result types ──────────────────────────────────────────────────────


@dataclass
class StageResult:
    """Generic result for an engine stage call.

    Attributes
    ----------
    exit_code
        Mirrors the CLI's return value: ``0`` = success, non-zero =
        failure. The :attr:`success` property is the canonical
        check; ``exit_code`` is also stored for callers who want to
        distinguish different failure modes (the CLI's exit codes
        are documented per-stage).
    artifacts
        Stage-specific structured outputs (e.g. parsed ``plan.json``,
        validation report). Exposed as a read-only ``MappingProxyType``
        view of the underlying dict so consumers can't mutate engine-
        owned data and pass corrupted versions around. The engine
        writes through the private ``_artifacts`` reference; consumers
        read through ``result.artifacts[...]`` (which still supports
        ``__getitem__``, ``get()``, iteration, ``in``, ``len()``, etc.).
    stdout, stderr
        Verbatim captured CLI output (raw ``print()`` output PLUS log
        records emitted by the stage's own logger during the call).
        Useful for surfacing in audit logs, UIs, or for diagnosing
        failures. ``__repr__`` truncates both at 200 chars so result
        reprs stay manageable even when the stage emitted hundreds of
        KB of Rich progress output; the attributes themselves carry
        the full text.

    Note on ``_stage_name``
    ----------------------

    Each subclass declares ``_stage_name: ClassVar[str] = "..."`` so the
    name is a class-level constant — it is NOT a constructor argument
    and does NOT appear in ``repr`` or equality. ``raise_for_status``
    reads it to pick the right :class:`EngineError` subtype.
    """

    exit_code: int
    # Private storage for the artifacts dict — consumers read through
    # the ``artifacts`` property which returns a read-only view. The
    # underlying dict stays mutable so the engine can populate it
    # during readback (inside the lock); after the engine returns the
    # ``StageResult``, the ``MappingProxyType`` view prevents callers
    # from mutating engine-owned data.
    _artifacts: dict[str, Any] = field(default_factory=dict, repr=False)
    stdout: str = ""
    stderr: str = ""

    # Subclasses override this; consulted by ``raise_for_status`` to
    # decide which typed exception to raise. ClassVar (not a dataclass
    # field) so it isn't a constructor arg and doesn't surface in
    # ``repr`` / equality / ``dataclasses.fields(...)``.
    _stage_name: ClassVar[str] = "unknown"

    @property
    def artifacts(self) -> Mapping[str, Any]:
        """Read-only view of the engine-populated artifacts dict.

        Returns a ``MappingProxyType`` — supports ``[k]`` lookup,
        ``get()``, ``in``, iteration, ``len()``, ``.keys()``, etc., but
        not item assignment. To get a mutable copy, use ``dict(result.artifacts)``.
        """
        return MappingProxyType(self._artifacts)

    @property
    def success(self) -> bool:
        return self.exit_code == 0

    def __repr__(self) -> str:  # pragma: no cover - cosmetic helper
        return (
            f"{type(self).__name__}("
            f"exit_code={self.exit_code}, "
            f"artifacts={dict(self._artifacts)!r}, "
            f"stdout={_truncate(self.stdout)!r}, "
            f"stderr={_truncate(self.stderr)!r})"
        )

    def raise_for_status(self) -> None:
        """Raise the stage-specific :class:`EngineError` subclass if the
        stage failed. Mirrors ``requests.Response.raise_for_status``.

        The raised exception type is one of :class:`ValidateFailed`,
        :class:`PlanFailed`, :class:`ApplyFailed`, etc. — all of which
        subclass :class:`EngineError`, so callers can catch broadly
        (``except EngineError``) or narrowly (``except PlanFailed``).
        """
        if not self.success:
            exc_cls = _ERROR_CLASSES.get(self._stage_name, EngineError)
            raise exc_cls(self._stage_name, self)


@dataclass(repr=False)
class ValidateStageResult(StageResult):
    """Result of :func:`validate`. ``artifacts["report"]`` is the
    validation report dict when output_format="json"."""

    _stage_name: ClassVar[str] = "validate"


@dataclass(repr=False)
class PlanStageResult(StageResult):
    """Result of :func:`plan`. ``artifacts["plan"]`` is the parsed
    ``plan.json`` body when one was written."""

    _stage_name: ClassVar[str] = "plan"


@dataclass(repr=False)
class ApplyStageResult(StageResult):
    """Result of :func:`apply`."""

    _stage_name: ClassVar[str] = "apply"


@dataclass(repr=False)
class DiffStageResult(StageResult):
    """Result of :func:`diff`."""

    _stage_name: ClassVar[str] = "diff"


@dataclass(repr=False)
class PublishStageResult(StageResult):
    """Result of :func:`publish`. Publish already has an upstream
    async surface; this wrapper does not add a thread hop.

    Renamed from the previous ``PublishResult`` to disambiguate from
    :class:`fluid_build.providers.catalogs.base.PublishResult` (the
    catalog-provider result type that lives at ``artifacts["publish"]``
    on this object). Two distinct classes; identical names caused
    consumer confusion + ``isinstance`` foot-guns.
    """

    _stage_name: ClassVar[str] = "publish"


@dataclass(repr=False)
class BundleStageResult(StageResult):
    """Result of :func:`bundle`."""

    _stage_name: ClassVar[str] = "bundle"


@dataclass(repr=False)
class VerifyStageResult(StageResult):
    """Result of :func:`verify`. ``artifacts['report']`` is the parsed
    drift report when ``out=`` was supplied."""

    _stage_name: ClassVar[str] = "verify"


@dataclass(repr=False)
class PolicyApplyStageResult(StageResult):
    """Result of :func:`policy_apply`."""

    _stage_name: ClassVar[str] = "policy_apply"


@dataclass(repr=False)
class GenerateArtifactsStageResult(StageResult):
    """Result of :func:`generate_artifacts`. ``artifacts['manifest']``
    is the parsed ``MANIFEST.json`` from the output dir."""

    _stage_name: ClassVar[str] = "generate_artifacts"


@dataclass(repr=False)
class ValidateArtifactsStageResult(StageResult):
    """Result of :func:`validate_artifacts`. ``artifacts['report']`` is
    the parsed JSON report when ``report=`` was supplied."""

    _stage_name: ClassVar[str] = "validate_artifacts"


@dataclass(repr=False)
class ScheduleSyncStageResult(StageResult):
    """Result of :func:`schedule_sync`. ``artifacts['report']`` is the
    parsed sync result when ``report=`` was supplied."""

    _stage_name: ClassVar[str] = "schedule_sync"


# ── Exception hierarchy ───────────────────────────────────────────────


class EngineError(RuntimeError):
    """A stage exited non-zero. Carries the :class:`StageResult`.

    This is the base for every stage-specific failure (:class:`PlanFailed`,
    :class:`ApplyFailed`, etc.). Catch broadly (``except EngineError``) when
    you want any stage failure; catch narrowly (``except PlanFailed``) when
    you want to handle a specific stage's failure differently.

    Use ``raise EngineError(stage, result) from underlying`` to preserve a
    causal exception when one is available (Python's standard ``__cause__``
    chain).

    Security note for stage authors
    -------------------------------

    ``EngineError.__init__`` echoes the first 200 chars of captured
    stderr into the exception message. Every wrapped stage already
    routes secrets through ``observability.secret_redactor`` for
    logging, but if a stage emits secrets via ``print(..., file=
    sys.stderr)`` (which bypasses the logging filter chain), that
    output ends up verbatim in this exception string. The engine is
    creating a new path — exception messages — that may be re-logged
    or surfaced in API responses where a stack trace isn't expected.

    If you're writing a new stage: always route user-relevant output
    through the redacted ``logger``, never raw stderr.
    """

    def __init__(self, stage: str, result: StageResult) -> None:
        # Strip ANSI escape sequences BEFORE slicing so a truncated
        # message never includes a half-cut escape (Rich emits these
        # in apply's output and ``stderr[:200]`` could straddle one,
        # producing garbage like ``\x1b[`` in log aggregators).
        # First 200 chars of (cleaned) stderr in the message — enough
        # for most failure modes; full text available via
        # ``self.result.stderr``.
        clean = _strip_ansi(result.stderr or "").strip()
        super().__init__(f"fluid_build.engine.{stage} exited {result.exit_code}: " f"{clean[:200]}")
        self.stage = stage
        self.result = result


class EngineUsageError(ValueError):
    """Raised when a consumer calls the engine with arguments the wrapper
    itself rejects (e.g. ``engine.apply(..., yes=False, dry_run=False)``
    has no way to surface an interactive prompt through the in-process
    surface).

    This is a wrapper-level usage error, NOT a stage failure — the stage
    was never called. Subclasses ``ValueError`` (not :class:`EngineError`)
    because the issue is in the caller's invocation, not in the stage's
    logic. Catching ``EngineError`` will NOT catch usage errors.
    """


class ValidateFailed(EngineError):
    """``fluid validate`` exited non-zero."""


class PlanFailed(EngineError):
    """``fluid plan`` exited non-zero."""


class ApplyFailed(EngineError):
    """``fluid apply`` exited non-zero."""


class DiffFailed(EngineError):
    """``fluid diff`` exited non-zero (incl. exit-on-drift signal)."""


class PublishFailed(EngineError):
    """``fluid publish`` failed (catalog handshake, signing, etc.)."""


class BundleFailed(EngineError):
    """``fluid bundle`` exited non-zero."""


class VerifyFailed(EngineError):
    """``fluid verify`` exited non-zero (drift detected, strict mode)."""


class PolicyApplyFailed(EngineError):
    """``fluid policy-apply`` exited non-zero."""


class GenerateArtifactsFailed(EngineError):
    """``fluid generate artifacts`` exited non-zero."""


class ValidateArtifactsFailed(EngineError):
    """``fluid validate-artifacts`` exited non-zero (tamper / format)."""


class ScheduleSyncFailed(EngineError):
    """``fluid schedule-sync`` exited non-zero."""


# Resolved by ``StageResult.raise_for_status`` to pick a typed subtype.
# Unknown stages fall through to the base ``EngineError``.
_ERROR_CLASSES: dict[str, type[EngineError]] = {
    "validate": ValidateFailed,
    "plan": PlanFailed,
    "apply": ApplyFailed,
    "diff": DiffFailed,
    "publish": PublishFailed,
    "bundle": BundleFailed,
    "verify": VerifyFailed,
    "policy_apply": PolicyApplyFailed,
    "generate_artifacts": GenerateArtifactsFailed,
    "validate_artifacts": ValidateArtifactsFailed,
    "schedule_sync": ScheduleSyncFailed,
}


# ── Internal: argparse.Namespace builder + stage runner ───────────────


def _logger(stage: str) -> logging.Logger:
    """Per-stage logger. Records go to the engine's own namespace so
    consumers can filter without affecting the CLI's own log topics.

    Note: this is the logger the engine PASSES to ``stage_module.run(ns,
    logger)``. Many stages ignore it and use their own
    ``logging.getLogger(__name__)`` instead — those records are captured
    separately by :func:`_run_sync_stage`'s in-flight handler.
    """
    return logging.getLogger(f"fluid.engine.{stage}")


def _mask_buffer(buffer: io.StringIO) -> None:
    """Mask what ``buffer`` holds, while the registry still knows the call's secrets."""
    masked = _masked_text(buffer.getvalue())
    buffer.seek(0)
    buffer.truncate()
    buffer.write(masked)


#: The texts an exception keeps outside its ``args`` and its own attributes.
_EXCEPTION_FIELDS = ("strerror", "filename", "filename2", "msg", "reason", "text", "code")
#: What a host tells errors and reports apart by, as long as it is a plain name.
_KEPT_FIELDS = frozenset({"event", "error_slug", "docs_url", "exit_code"})


def _mask_value(name: str, value: Any) -> Any:
    from fluid_build.observability.secret_redactor import redact_known_values
    from fluid_build.util.masked_values import _is_plain_name, mask_emitted

    if isinstance(value, bytes):
        text = value.decode("utf-8", "surrogateescape")
        return _masked_text(text).encode("utf-8", "surrogateescape")
    if isinstance(value, str) and _is_plain_name(value):
        # A name that a report is joined on, unless it is a secret this process knows.
        return redact_known_values(value, short_values=False)
    return mask_emitted({name: value})[name]


def _mask_object(thing: Any) -> None:
    """Mask the texts of ``thing``, an exception or a report, in place. Its type, its numbers, what
    a host tells it apart by and what cannot be set stay as they are."""
    from fluid_build.util.masked_values import _is_plain_name

    def kept(name: str, value: Any) -> bool:
        return name == "docs_url" or not isinstance(value, str) or _is_plain_name(value)

    failed = isinstance(thing, BaseException)
    own = getattr(thing, "__dict__", {})
    names = [name for name in own if name not in _KEPT_FIELDS or not kept(name, own[name])]
    event = own.get("event") if kept("event", own.get("event")) else None
    names += [name for name in _EXCEPTION_FIELDS if failed and name not in names]
    for name in ["args"] * failed + names:
        try:
            value = getattr(thing, name, None)
            if not isinstance(value, (str, bytes, dict, list, tuple)):
                continue
            if event is not None and value in (event, (event,)):
                continue  # ``message`` and ``args`` of a CLIError repeat its event
            masked = _mask_value(name, value)
            if masked != value:
                setattr(thing, name, masked)
        except Exception:  # noqa: BLE001 - masking never replaces the error it is for
            continue


def _mask_exception(exc: BaseException) -> None:
    """Mask ``exc`` and what led to it: the host may hand it on after the call. A text that an
    exception builds itself, from an object it holds, stays."""
    seen: set[int] = set()
    waiting: list[Any] = [exc]
    while waiting:
        one = waiting.pop()
        if not isinstance(one, BaseException) or id(one) in seen:
            continue
        seen.add(id(one))
        _mask_object(one)
        group = getattr(one, "exceptions", None)
        waiting += [one.__cause__, one.__context__]
        waiting += group if isinstance(group, (list, tuple)) else ()


def _masked_text(text: str) -> str:
    """``text`` as it leaves in a result: a registered value, a ``key=value`` secret and a URL
    password are masked. A JSON document is masked string by string and written again only when
    something changed, so it still parses.
    """
    from fluid_build.observability.secret_redactor import redact_secret_text
    from fluid_build.util.masked_values import mask_emitted

    if not text:
        return text
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            document = json.loads(text)
        except ValueError:
            pass
        else:
            masked = mask_emitted(document)
            if masked == document:
                return text
            tail = "\n" if text.endswith("\n") else ""
            return json.dumps(masked, indent=2, ensure_ascii=False, default=str) + tail
    return redact_secret_text(text, short_values=False)


class _BufferingHandler(logging.Handler):
    """Logging handler that appends formatted records to a StringIO buffer.

    Used by :func:`_run_sync_stage` to capture ``logger.info / .warning /
    .error`` calls from the wrapped stage into ``result.stderr``. Without
    this, ``result.stderr`` only contains raw ``print(..., file=stderr)``
    output and misses the bulk of stage diagnostics, which go through
    ``logging``.

    Defaults to ``DEBUG`` level so the handler captures anything the
    logger lets through. The owning ``_run_sync_stage`` also lowers the
    stage logger's own effective level to ``DEBUG`` for the duration of
    the call (restored afterwards) — without that, the logger's own
    level filter (often inherited as ``WARNING`` from root) drops INFO
    records before they ever reach a handler.
    """

    def __init__(self, buffer: io.StringIO) -> None:
        from fluid_build.observability.secret_redactor import SecretRedactingFilter

        super().__init__(level=logging.DEBUG)
        self._buffer = buffer
        # Format records inline so the buffer carries the level + message,
        # not the raw record object. Keep it minimal — consumers usually
        # surface this in a UI / API response.
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        # What the buffer holds becomes ``StageResult.stderr`` and the text of an
        # ``EngineError``: the records are masked at this handler. The shared filter
        # changes the record in place, so handlers that run after this one (root
        # handlers, test capture) see the masked record.
        masks = SecretRedactingFilter()
        masks.for_the_host = False
        self.addFilter(masks)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._buffer.write(self.format(record) + "\n")
        except Exception:  # pragma: no cover - never let logging crash the stage
            self.handleError(record)


@contextmanager
def _masked_at_the_end(stderr_buf: io.StringIO) -> Iterator[None]:
    """Mask what leaves a call while its secrets are known: the error output and an exception.
    Use it inside :func:`_isolated_environment`, which forgets them."""
    try:
        yield
    except BaseException as exc:
        _mask_exception(exc)
        raise
    finally:
        _mask_buffer(stderr_buf)


def _build_namespace(stage_module: Any, overrides: dict[str, Any]) -> argparse.Namespace:
    """Build an ``argparse.Namespace`` for ``stage_module.run()`` by
    asking the CLI's own argparse for the canonical default shape, then
    merging the engine caller's overrides on top.

    Why this matters: hand-rolling the namespace risks two failure modes
    that monkeypatched tests CANNOT catch:

    1. **Missing fields.** The CLI's ``run(args, logger)`` reads
       attributes directly (``args.clear_cache``, ``args.config_override``,
       …). If the engine doesn't set them, the real stage raises
       ``AttributeError`` the first time it consumes them.
    2. **Wrong field names.** The engine kwargs and the CLI's
       ``dest=`` don't always match (e.g. engine ``output=`` ↔ CLI
       ``dest="out"``, engine ``other=`` ↔ CLI ``dest="baseline"``).

    Letting the CLI's own ``register(subparsers)`` define the shape
    eliminates both classes of bug — the namespace is self-correcting
    and will pick up any new ``add_argument`` upstream without a wrapper
    change.

    The throwaway parser + ``parse_args([])`` is a known pattern; cost
    is negligible (one-time per call, no subprocess) and the wrapper
    stays a true thin pass-through.

    Unknown ``overrides`` keys (caller asked for something the CLI
    doesn't expose) are passed through onto the namespace anyway —
    they're harmless if the stage doesn't read them, surface naturally
    if the stage does. Future-proofs against the wrapper outpacing the
    CLI.
    """
    parser = argparse.ArgumentParser(add_help=False)
    subparsers = parser.add_subparsers()
    # Stages register either via ``register`` or ``register_subcommand``;
    # the former is the common case (top-level CLI command), the latter
    # is a router-subcommand entry (``generate_artifacts`` lives under
    # ``fluid generate``).
    if hasattr(stage_module, "register"):
        stage_module.register(subparsers)
    elif hasattr(stage_module, "register_subcommand"):
        stage_module.register_subcommand(subparsers)
    else:  # pragma: no cover - every stage exposes one of these
        raise RuntimeError(
            f"engine: stage {stage_module.__name__} has neither "
            "register() nor register_subcommand() — cannot derive args"
        )

    # parse_args([]) seeds every ``add_argument(default=...)`` plus
    # ``set_defaults(...)`` (which is how stages wire their ``func``
    # / ``cmd`` attributes). For stages with REQUIRED positional or
    # keyword args, argparse would exit(2); we suppress that by
    # constructing the namespace directly from the parser's actions.
    ns = argparse.Namespace()
    for action in parser._actions:  # noqa: SLF001 — argparse internals are stable
        if action.dest == "help":
            continue
        setattr(ns, action.dest, action.default)
    # Subparser ``set_defaults`` (func, cmd, generate_sub, …) live on
    # the chosen subparser's defaults, not the top-level parser's.
    # Find the registered subparser and merge its set_defaults values.
    for action in parser._actions:  # noqa: SLF001
        if not isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            continue
        for sub_name, sub_parser in action.choices.items():
            del sub_name  # only one is registered per stage
            for sub_action in sub_parser._actions:  # noqa: SLF001
                if sub_action.dest == "help":
                    continue
                setattr(ns, sub_action.dest, sub_action.default)
            for k, v in sub_parser._defaults.items():  # noqa: SLF001
                setattr(ns, k, v)
            break

    # Merge caller overrides last so they win.
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


async def _run_sync_stage(
    stage_name: str,
    stage_module: Any,
    ns: argparse.Namespace,
    result_cls: type[StageResult] = StageResult,
    *,
    read_artifacts: Optional[Callable[[int, argparse.Namespace], dict[str, Any]]] = None,
    read_stdout: Optional[Callable[[str], dict[str, Any]]] = None,
    timeout: Optional[float] = None,
) -> StageResult:
    """Run a sync ``cli/<stage>.run(args, logger) -> int`` in a worker
    thread, capturing stdout/stderr/exit-code + the stage's log records.

    Concurrency safety
    ------------------

    Acquires :data:`_STAGE_LOCK` for the duration of the stage call. This
    is a process-wide lock — concurrent calls into the engine serialize
    through it. See the module docstring for rationale.

    Log-record capture
    ------------------

    Attaches a :class:`_BufferingHandler` to ``fluid_build.cli.<stage>``
    (the logger the stage modules actually use via
    ``logging.getLogger(__name__)``) for the duration of the call. Without
    this, ``result.stderr`` would only contain raw ``print()`` output and
    miss everything the stage emits through ``logger.info / .warning /
    .error``. The handler is detached in a ``finally`` so it doesn't leak.

    Environment
    -----------

    Every stage runs inside :func:`_isolated_environment`: python-dotenv's
    ``load_dotenv`` is switched off from the first line, as it is on the
    command line, and ``os.environ`` is snapshotted before the call and put
    back after it, also when the stage raises. A stage may load the working
    directory's dotenv into ``os.environ`` (``verify`` and ``apply`` do, and so
    does a credential lookup that reads the project's ``.env``); without the
    restore, one call's values would be there for every later call. The lock
    serialises engine calls only, so a change that a host thread makes to
    ``os.environ`` while a stage runs can be undone. A call that stops
    waiting (``timeout``, a cancelled task) is still running, and restores
    when its stage ends.

    Artifact readback (race-free)
    -----------------------------

    The optional ``read_artifacts`` callable is invoked INSIDE the lock,
    immediately after the stage returns and before stdout/stderr are
    flushed. This prevents the race the third-pass review flagged: two
    concurrent ``plan(c1)`` and ``plan(c2)`` calls would otherwise have
    a window between ``stage.run()`` returning and the engine reading
    back artifacts during which another stage could overwrite the file.
    Running the readback under the same lock eliminates the window.

    The callable receives the stage's exit code + the namespace it ran
    with, and returns a dict that's merged into the result's artifacts.
    Errors raised by the callable are caught and surfaced as the
    ``__artifact_read_error__`` artifact key — readback failures should
    never crash the engine call.

    ``read_stdout`` does the same with the captured stdout. An error text it
    builds is masked there: the call's secrets are forgotten when it ends.

    Timeout
    -------

    When ``timeout`` is set, the stage call is bounded by
    ``asyncio.wait_for``. On timeout, the awaiter receives
    ``TimeoutError`` — but a stage that has started keeps running (Python
    threads aren't cancellable, see module docstring), so the stage's
    changes to ``os.environ`` stay in place until it ends and are undone
    then, together with any change the host made to ``os.environ`` in
    between. The time spent waiting for a turn counts, and a stage that has
    not started by then does not run. Use this as a soft signal that something's stuck, not a hard
    kill.
    """
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    artifacts_buf: dict[str, Any] = {}
    engine_log = _logger(stage_name)
    # The stage modules use ``logging.getLogger(__name__)`` — that's
    # ``fluid_build.cli.<stage>``, NOT the engine's per-stage logger.
    stage_logger_name = stage_module.__name__  # e.g. "fluid_build.cli.validate"
    stage_logger = logging.getLogger(stage_logger_name)
    capture_handler = _BufferingHandler(stderr_buf)

    def _invoke() -> int:
        stage_logger.addHandler(capture_handler)
        # Lower the stage logger's effective level so INFO/DEBUG records
        # reach the handler. Without this, a logger inheriting WARNING
        # from root would filter INFO before it ever hit the buffer.
        # Restored in the ``finally`` so we don't leave the logger noisy.
        previous_level = stage_logger.level
        stage_logger.setLevel(logging.DEBUG)
        try:
            with (
                _isolated_environment(),
                _masked_at_the_end(stderr_buf),
                redirect_stdout(stdout_buf),
                redirect_stderr(stderr_buf),
            ):
                exit_code = stage_module.run(ns, engine_log)
                if read_stdout is not None:
                    artifacts_buf.update(read_stdout(stdout_buf.getvalue()))
                # Run the readback INSIDE the lock+redirect so concurrent
                # calls can't race on shared artifact paths (the
                # third-pass review's P1 plan-readback race).
                if read_artifacts is not None:
                    try:
                        artifacts_buf.update(read_artifacts(exit_code, ns))
                    except Exception as exc:  # noqa: BLE001
                        # Readback never crashes the call — surface as a
                        # sentinel artifact so consumers can diagnose
                        # without dropping the underlying result.
                        artifacts_buf["__artifact_read_error__"] = _masked_text(
                            f"{type(exc).__name__}: {exc}"
                        )
                return exit_code
        finally:
            stage_logger.setLevel(previous_level)
            stage_logger.removeHandler(capture_handler)

    # Taken once: by the worker when the stage starts, or by a caller that gave up before.
    claimed = threading.Lock()

    def _locked_invoke() -> int:
        with _STAGE_LOCK:
            return _invoke() if claimed.acquire(blocking=False) else 0

    # As ``asyncio.to_thread``, in the engine's own worker (see ``_turns``).
    turn = _turns.submit(contextvars.copy_context().run, _locked_invoke)
    try:
        exit_code = await asyncio.wait_for(asyncio.wrap_future(turn), timeout=timeout)
    except BaseException:
        if not claimed.acquire(blocking=False) and not turn.done():
            # The stage goes on. ``asyncio.run`` waits for the loop's own workers before it
            # returns, so one of them waits for the stage: until it ends, the output and the
            # environment of the process are the stage's.
            with suppress(RuntimeError):  # the pool is closed already
                asyncio.get_running_loop().run_in_executor(None, wait_for_futures, [turn])
        raise

    return result_cls(
        exit_code=exit_code,
        _artifacts=artifacts_buf,
        stdout=stdout_buf.getvalue(),
        # Masked inside the call. Not again here: another call may run, with its own secrets.
        stderr=stderr_buf.getvalue(),
    )


# ── Public surface: one async function per stage ──────────────────────


async def validate(
    contract: Path | str,
    *,
    env: Optional[str] = None,
    schema_version: Optional[str] = None,
    min_version: Optional[str] = None,
    max_version: Optional[str] = None,
    strict: bool = False,
    cache_dir: Optional[Path] = None,
    output_format: str = "json",
    verbose: bool = False,
    show_schema: bool = False,
    list_versions: bool = False,
    timeout: Optional[float] = None,
) -> ValidateStageResult:
    """Run ``fluid validate`` in-process.

    Returns a :class:`ValidateStageResult`. When ``output_format="json"``,
    ``result.artifacts["report"]`` carries the parsed validation
    report; otherwise the result is text in ``result.stdout``.

    If the JSON parse fails (stage emitted non-JSON despite the format
    request), the result carries ``artifacts["report_parse_error"]``
    with the decoder's error message + a 200-char excerpt of the raw
    stdout under ``artifacts["report_raw_excerpt"]``. This makes a
    parse failure distinguishable from a silent no-output case.
    """
    from fluid_build.cli import validate as _validate

    def _read_report(stdout: str) -> dict[str, Any]:
        """Best-effort parse of the JSON report, read from the stdout as written: the report is a
        document for the caller and only the error texts around it are masked, inside the call."""
        if output_format != "json" or not stdout.strip():
            return {}
        try:
            return {"report": json.loads(stdout)}
        except json.JSONDecodeError as exc:
            # Stage emitted non-JSON despite format=json. Surface a
            # sentinel so consumers can distinguish "parse failed" from
            # "no output" (the prior silent-pass behaviour was opaque).
            return {
                "report_parse_error": _masked_text(f"{type(exc).__name__}: {exc}"),
                "report_raw_excerpt": _masked_text(stdout)[:200],
            }

    ns = _build_namespace(
        _validate,
        {
            "contract": str(contract),
            "env": env,
            "schema_version": schema_version,
            "min_version": min_version,
            "max_version": max_version,
            "strict": strict,
            "cache_dir": cache_dir,
            "format": output_format,
            "verbose": verbose,
            "show_schema": show_schema,
            "list_versions": list_versions,
        },
    )
    result = await _run_sync_stage(
        "validate",
        _validate,
        ns,
        ValidateStageResult,
        read_stdout=_read_report,
        timeout=timeout,
    )
    return result


async def plan(
    contract: Path | str,
    *,
    env: Optional[str] = None,
    provider: Optional[str] = None,
    project: Optional[str] = None,
    region: Optional[str] = None,
    output: Optional[Path] = None,
    estimate_cost: bool = False,
    timeout: Optional[float] = None,
) -> PlanStageResult:
    """Run ``fluid plan`` in-process.

    Returns a :class:`PlanStageResult`. The wrapper always passes an
    explicit ``--out`` path to the CLI (defaulting to
    ``Path(contract).parent / "plan.json"`` when the caller didn't
    supply one) so the engine knows exactly where the CLI wrote, and
    reads back from that exact path — eliminating the CWD-vs-contract-
    dir mismatch the third-pass review flagged.

    Readback happens INSIDE the stage lock (via the
    ``read_artifacts`` hook) so concurrent ``plan`` calls can't race
    on the artifact file. The result's ``artifacts["plan"]`` is the
    parsed body; ``artifacts["plan_path"]`` is the absolute path.

    ``estimate_cost`` maps to the CLI's ``--cost-estimate`` flag. The
    pre-namespace-fix engine had separate ``cost_estimate``,
    ``fluid_version``, and ``no_verify_digest`` kwargs that didn't
    match CLI dest names — removed for accuracy; let the CLI's
    argparse define what's available.
    """
    from fluid_build.cli import plan as _plan

    # ALWAYS pass an explicit --out so the readback path is unambiguous.
    # The CLI's default ``out="plan.json"`` is CWD-relative, which means
    # in a server consumer that doesn't ``cd`` into the contract dir,
    # the engine looking at ``Path(contract).parent`` would find the
    # wrong file (or a stale one). Always-explicit eliminates the bug.
    plan_path = Path(output) if output is not None else Path(contract).parent / "plan.json"

    overrides: dict[str, Any] = {
        "contract": str(contract),
        "env": env,
        "provider": provider,
        "project": project,
        "region": region,
        "out": str(plan_path),
        "estimate_cost": estimate_cost,
    }
    ns = _build_namespace(_plan, overrides)

    import time as _time

    started_at = _time.time()

    def _readback(exit_code: int, _ns: argparse.Namespace) -> dict[str, Any]:
        """Read back plan.json INSIDE the lock so it can't be raced."""
        if exit_code != 0:
            return {}
        if not plan_path.exists():
            return {}
        try:
            stat = plan_path.stat()
            # Allow 1s slack — filesystem timestamps can lag wall clock
            # by sub-second amounts depending on the filesystem.
            if stat.st_mtime + 1.0 < started_at:
                logging.getLogger("fluid.engine.plan").debug(
                    "skipping stale plan.json at %s (mtime older than call start)",
                    plan_path,
                )
                return {}
            content = plan_path.read_text(encoding="utf-8")
            return {
                "plan": json.loads(content),
                "plan_path": str(plan_path),
            }
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            logging.getLogger("fluid.engine.plan").debug(
                "could not parse plan_path=%s", plan_path, exc_info=True
            )
            return {}

    return await _run_sync_stage(
        "plan",
        _plan,
        ns,
        PlanStageResult,
        read_artifacts=_readback,
        timeout=timeout,
    )


async def apply(
    contract: Path | str,
    *,
    env: Optional[str] = None,
    dry_run: bool = True,
    yes: bool = False,
    rollback_strategy: Optional[str] = None,
    bundle: Optional[Path] = None,
    mode: Optional[str] = None,
    no_verify_plan_binding: bool = False,
    provider: Optional[str] = None,
    project: Optional[str] = None,
    region: Optional[str] = None,
    timeout: Optional[float] = None,
) -> ApplyStageResult:
    """Run ``fluid apply`` in-process.

    Defaults to ``dry_run=True`` so a bare ``await engine.apply(...)``
    call is safe — same conservative default the CC backend uses for
    its durable apply endpoint.

    Required combinations
    ---------------------

    A non-dry-run call MUST explicitly opt out of the interactive prompt
    via ``yes=True``. The wrapped CLI calls ``input("Proceed? [y/N]: ")``
    when ``yes=False`` and the apply isn't dry-run; from an in-process
    consumer (CC backend, notebook, etc.) the prompt either never
    surfaces (stdout is redirected into the result buffer) or blocks
    on stdin forever. The engine refuses the combination with an
    :class:`EngineUsageError`. Callers that want an interactive flow
    should wrap their own confirmation around the call.

    Env safety
    ----------

    The wrapped ``cli.apply.run`` calls ``hydrate_dotenv(<invocation dir>, ...)``
    which writes the process working directory's dotenv into ``os.environ``. In a
    multi-tenant server this would carry one tenant's values into the next
    call. Like every engine call, ``apply`` takes a snapshot of ``os.environ``
    before the stage and puts it back when the call ends; see the module
    docstring for the limit of that under concurrent host threads.

    Additional CLI flags (``--config-override``, ``--timeout``,
    ``--parallel-phases``, ``--notify``, ``--metrics-export``,
    ``--debug``, ``--workspace-dir``, ``--state-file``,
    ``--provider-config``, ``--report``, ``--build-id``, …) all default
    correctly via :func:`_build_namespace`. The engine surface
    intentionally narrows the typed kwargs to the ones the Command
    Center actually drives. Pass extras through a follow-up PR if a new
    use case needs them.
    """
    if not dry_run and not yes:
        raise EngineUsageError(
            "engine.apply(...) with dry_run=False requires yes=True. "
            "The in-process surface has no way to surface the CLI's "
            "interactive 'Proceed? [y/N]:' prompt. Pass yes=True when "
            "you're sure, or keep dry_run=True for a preview."
        )

    from fluid_build.cli import apply as _apply

    overrides: dict[str, Any] = {
        "contract": str(contract),
        "env": env,
        "dry_run": dry_run,
        "yes": yes,
        "rollback_strategy": rollback_strategy,
        "mode": mode,
        "no_verify_plan_binding": no_verify_plan_binding,
        "provider": provider,
        "project": project,
        "region": region,
    }
    if bundle is not None:
        overrides["bundle"] = str(bundle)
    ns = _build_namespace(_apply, overrides)
    return await _run_sync_stage(
        "apply",
        _apply,
        ns,
        ApplyStageResult,
        timeout=timeout,
    )


async def diff(
    contract: Path | str,
    baseline: Path | str,
    *,
    state: Optional[Path | str] = None,
    out: Optional[Path | str] = None,
    exit_on_drift: bool = False,
    timeout: Optional[float] = None,
) -> DiffStageResult:
    """Run ``fluid diff`` in-process.

    Per the CLI surface: ``contract`` is the candidate, ``baseline`` is
    what to compare against. Pre-namespace-fix engine called these
    ``contract_a`` / ``contract_b`` and passed them as ``other=`` —
    the CLI's argparse uses ``dest="baseline"`` so the previous shape
    failed with AttributeError.

    Drift mode reads ``--state`` against deployed resources; pass
    ``state=<path>`` to enable it.

    Artifact readback runs INSIDE the stage lock to avoid concurrent
    diff calls racing on the same ``--out`` path.
    """
    from fluid_build.cli import diff as _diff

    overrides: dict[str, Any] = {
        "contract": str(contract),
        "baseline": str(baseline),
        "exit_on_drift": exit_on_drift,
    }
    if state is not None:
        overrides["state"] = str(state)
    if out is not None:
        overrides["out"] = str(out)
    ns = _build_namespace(_diff, overrides)

    out_path_p = Path(out) if out is not None else None

    def _readback(_exit_code: int, _ns: argparse.Namespace) -> dict[str, Any]:
        # Inside the lock: stdout buf hasn't been flushed yet, so read
        # from the file (if --out was supplied) only — stdout readback
        # happens post-_run_sync_stage where the buf is exposed.
        del _exit_code, _ns
        if out_path_p is not None and out_path_p.exists():
            try:
                body = json.loads(out_path_p.read_text(encoding="utf-8"))
                return {"diff": body, "diff_path": str(out_path_p)}
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                logging.getLogger("fluid.engine.diff").debug(
                    "could not parse diff out=%s", out_path_p, exc_info=True
                )
        return {}

    result = await _run_sync_stage(
        "diff",
        _diff,
        ns,
        DiffStageResult,
        read_artifacts=_readback,
        timeout=timeout,
    )
    # If no --out was provided, the CLI prints JSON to stdout — try a
    # post-lock readback. Safe because stdout is per-call (no shared
    # path to race on).
    if out_path_p is None and result.stdout.strip():
        try:
            result._artifacts["diff"] = json.loads(result.stdout)
        except json.JSONDecodeError:
            logging.getLogger("fluid.engine.diff").debug(
                "diff stage stdout was not valid JSON", exc_info=True
            )
    return result


async def publish(
    contract: Path | str,
    *,
    catalog: Optional[str] = None,
    dry_run: bool = False,
    verify_only: bool = False,
    skip_health_check: bool = False,
    verbose: bool = False,
    endpoint_override: Optional[str] = None,
    config: Optional[Any] = None,
    timeout: Optional[float] = None,
) -> PublishStageResult:
    """Run ``fluid publish`` in-process.

    Unlike the other stages, ``publish`` already exposes an async
    ``publish_contract`` function in the CLI module — we call it
    directly instead of going through a worker thread.

    Config caching
    --------------

    When ``config`` is ``None`` the wrapper instantiates a fresh
    ``FluidConfig()`` per call. ``FluidConfig.__init__`` scans ``$HOME``,
    CWD, ``$FLUID_CONFIG``, and environment variables — non-trivial cost
    for tight publish loops. Callers that publish many contracts should
    construct one ``FluidConfig`` and pass it via this kwarg.

    Multi-tenant note
    -----------------

    ``FluidConfig`` resolves credentials from process-global ambient
    state (``$HOME`` / CWD / ``$FLUID_CONFIG`` / env). In a multi-tenant
    CC backend, the default behaviour publishes with the SERVER's
    identity, not a per-request operator identity. This is intended
    today (the CC's publish endpoint is admin-gated and the server
    credential is the canonical "publish on behalf of the org" identity),
    but it's worth surfacing here because the other stages have no such
    ambient state. If/when the CC introduces per-operator publish
    credentials, callers should pass an explicit ``config`` per request.

    Cancellation
    ------------

    Because ``publish_contract`` is natively async (no thread hop),
    ``CancelledError`` propagates cleanly through this wrapper IF
    ``publish_contract`` itself observes cancellation in its inner
    awaits. Other wrappers (which dispatch to a worker thread)
    cannot be cancelled cleanly (see the module docstring). A cancelled publish
    puts ``os.environ`` back at once; the module docstring has the rest.
    """
    from fluid_build.cli import publish as _publish

    log = _logger("publish")

    if config is None:
        from fluid_build.config_manager import FluidConfig

        config = FluidConfig()

    # Note: publish skips the worker thread because ``publish_contract``
    # is natively async. It takes its turn like every other call, so two of
    # them do not overlap, but other tasks of the loop run meanwhile and share
    # the process-global stdout/stderr that it captures.
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    stage_logger = logging.getLogger(_publish.__name__)
    capture_handler = _BufferingHandler(stderr_buf)

    async def _do_publish() -> tuple[int, dict[str, Any], str]:
        """``(exit code, artifacts, the error's text)``, all of it masked inside the call."""
        lock = await _take_turn()
        try:
            stage_logger.addHandler(capture_handler)
            previous_level = stage_logger.level
            stage_logger.setLevel(logging.DEBUG)
            try:
                with _isolated_environment(), _masked_at_the_end(stderr_buf):
                    try:
                        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                            report = await _publish.publish_contract(
                                contract_path=Path(contract),
                                catalog_name=catalog or "default",
                                config=config,
                                dry_run=dry_run,
                                verify_only=verify_only,
                                skip_health_check=skip_health_check,
                                verbose=verbose,
                                endpoint_override=endpoint_override,
                            )
                    except Exception as exc:  # noqa: BLE001 - upstream failure surfacing
                        # Logged while the registry knows the call's secrets, and not into the
                        # caller's ``stderr``: a host with no handler gets the traceback on its
                        # own. The error itself goes nowhere and stays as it is.
                        log.exception("publish failed")
                        return 2, {}, _masked_text(f"{type(exc).__name__}: {exc}")
                    _mask_object(report)
                    success = bool(getattr(report, "success", False))
                    return (0 if success else 1), {"publish": report}, ""
            finally:
                stage_logger.setLevel(previous_level)
                stage_logger.removeHandler(capture_handler)
        finally:
            lock.release()

    try:
        if timeout is not None:
            outcome = await asyncio.wait_for(_do_publish(), timeout=timeout)
        else:
            outcome = await _do_publish()
    except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
        # Let these propagate — they're not stage failures, they're
        # process-level signals or async cancellation.
        raise
    except Exception as exc:  # noqa: BLE001 - the timeout of ``wait_for``, or a stage set up wrong
        # Another call may run by now. Without a handler, logging would write into its ``stderr``.
        if log.hasHandlers():
            log.exception("publish failed")
        outcome = (2, {}, f"{type(exc).__name__}: {exc}")
    exit_code, artifacts, failure = outcome
    return PublishStageResult(
        exit_code=exit_code,
        _artifacts=artifacts,
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue() + (f"\n{failure}\n" if failure else ""),
    )


# ── Phase 1.1: remaining 11-stage commands ────────────────────────────


async def bundle(
    contract: Path | str | None = None,
    *,
    out: Optional[Path | str] = None,
    env: Optional[str] = None,
    output_format: Optional[str] = None,
    sign: bool = False,
    sign_key: Optional[str] = None,
    attest: bool = False,
    timeout: Optional[float] = None,
) -> BundleStageResult:
    """Run ``fluid bundle`` in-process.

    Resolves $ref pointers and emits a single bundled contract (yaml/
    json/tgz). The ``tgz`` format is the canonical input to every
    downstream stage of the 11-stage pipeline; choose it for any
    pipeline-driving use. Set ``contract=None`` to let the stage
    auto-find ``contract.fluid.yaml`` in the CWD.
    """
    from fluid_build.cli import bundle as _bundle

    overrides: dict[str, Any] = {
        "env": env,
        "format": output_format,
        "sign": sign,
        "sign_key": sign_key,
        "attest": attest,
    }
    if contract is not None:
        overrides["contract"] = str(contract)
    if out is not None:
        overrides["out"] = str(out)
    ns = _build_namespace(_bundle, overrides)

    def _readback(_exit_code: int, _ns: argparse.Namespace) -> dict[str, Any]:
        del _exit_code, _ns
        if out is not None and out != "-":
            return {"bundle_path": str(out)}
        return {}

    return await _run_sync_stage(
        "bundle",
        _bundle,
        ns,
        BundleStageResult,
        read_artifacts=_readback,
        timeout=timeout,
    )


async def verify(
    contract: Path | str,
    *,
    expose_id: Optional[str] = None,
    strict: bool = False,
    out: Optional[Path | str] = None,
    show_diffs: bool = False,
    env: Optional[str] = None,
    warn_only: bool = False,
    timeout: Optional[float] = None,
) -> VerifyStageResult:
    """Run ``fluid verify`` in-process.

    Stage-9 of the 11-stage pipeline. Re-reads the deployed resources
    and compares against the contract's declared shape; surfaces drift.
    When ``out`` is supplied, the JSON drift report is parsed into
    ``result.artifacts['report']``. ``strict`` also fails a run that
    verified nothing (every expose skipped); ``warn_only`` downgrades that
    failure to a warning, as ``--warn-only`` does.
    """
    from fluid_build.cli import verify as _verify

    overrides: dict[str, Any] = {
        "contract": str(contract),
        "expose_id": expose_id,
        "strict": strict,
        "show_diffs": show_diffs,
        "env": env,
        "warn_only": warn_only,
    }
    if out is not None:
        overrides["out"] = str(out)
    ns = _build_namespace(_verify, overrides)

    out_path_p = Path(out) if out is not None else None

    def _readback(_exit_code: int, _ns: argparse.Namespace) -> dict[str, Any]:
        del _exit_code, _ns
        if out_path_p is not None and out_path_p.exists():
            try:
                body = json.loads(out_path_p.read_text(encoding="utf-8"))
                return {"report": body, "report_path": str(out_path_p)}
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                logging.getLogger("fluid.engine.verify").debug(
                    "could not parse verify report=%s", out_path_p, exc_info=True
                )
        return {}

    return await _run_sync_stage(
        "verify",
        _verify,
        ns,
        VerifyStageResult,
        read_artifacts=_readback,
        timeout=timeout,
    )


async def policy_apply(
    bindings: Path | str,
    *,
    mode: str = "check",
    timeout: Optional[float] = None,
) -> PolicyApplyStageResult:
    """Run ``fluid policy-apply`` (alias of ``fluid policy apply``) in-process.

    Stage-8 of the 11-stage pipeline. Applies compiled IAM bindings
    (the output of ``fluid policy compile``). ``mode`` is ``"check"``
    (dry-run, the safe default) or ``"enforce"`` (write the bindings
    to the provider).
    """
    from fluid_build.cli import policy_apply as _policy_apply

    if mode not in ("check", "enforce"):
        raise ValueError(f"policy_apply mode must be 'check' or 'enforce', got {mode!r}")

    ns = _build_namespace(_policy_apply, {"bindings": str(bindings), "mode": mode})
    return await _run_sync_stage(
        "policy_apply",
        _policy_apply,
        ns,
        PolicyApplyStageResult,
        timeout=timeout,
    )


async def generate_artifacts(
    bundle: Path | str,
    *,
    out: Optional[Path | str] = None,
    emit: Optional[str] = None,
    manifest: Optional[Path | str] = None,
    timeout: Optional[float] = None,
) -> GenerateArtifactsStageResult:
    """Run ``fluid generate artifacts`` in-process.

    Stage-3 of the 11-stage pipeline. Reads a Phase-2 bundle (.tgz) or
    a raw resolved contract (.yaml) and emits ODCS per-port, ODPS-Bitol,
    Open Data Product Specification v4.1, schedule DAGs, and compiled policy bindings into
    the output directory with a unified ``MANIFEST.json``. (``opds`` is
    accepted as a deprecated letter-swap alias of ``odps``.)
    """
    from fluid_build.cli import generate_artifacts as _gen_artifacts

    out_dir = str(out) if out is not None else "dist/artifacts"
    manifest_path = str(manifest) if manifest is not None else str(Path(out_dir) / "MANIFEST.json")
    ns = _build_namespace(
        _gen_artifacts,
        {
            "bundle": str(bundle),
            "out": out_dir,
            "emit": emit,
            "manifest": manifest_path,
        },
    )

    manifest_path_p = Path(manifest_path)

    def _readback(_exit_code: int, _ns: argparse.Namespace) -> dict[str, Any]:
        del _exit_code, _ns
        if manifest_path_p.exists():
            try:
                body = json.loads(manifest_path_p.read_text(encoding="utf-8"))
                return {"manifest": body, "manifest_path": str(manifest_path_p)}
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                logging.getLogger("fluid.engine.generate_artifacts").debug(
                    "could not parse manifest=%s", manifest_path_p, exc_info=True
                )
        return {}

    return await _run_sync_stage(
        "generate_artifacts",
        _gen_artifacts,
        ns,
        GenerateArtifactsStageResult,
        read_artifacts=_readback,
        timeout=timeout,
    )


async def validate_artifacts(
    artifacts_dir: Path | str,
    *,
    manifest: Optional[Path | str] = None,
    opa_policy_dir: str = "tests/policies",
    report: Optional[Path | str] = None,
    strict: bool = False,
    fail_fast: bool = False,
    verbose: bool = False,
    quiet: bool = False,
    output_format: str = "text",
    timeout: Optional[float] = None,
) -> ValidateArtifactsStageResult:
    """Run ``fluid validate-artifacts`` in-process.

    Stage-4 of the 11-stage pipeline. Re-verifies every file's SHA-256
    against ``MANIFEST.json`` (tamper gate), then runs per-format
    validators. Optional OPA conftest + dbt parse when those tools
    are on PATH.
    """
    from fluid_build.cli import validate_artifacts as _validate_artifacts

    overrides: dict[str, Any] = {
        "artifacts_dir": str(artifacts_dir),
        "opa_policy_dir": opa_policy_dir,
        "strict": strict,
        "fail_fast": fail_fast,
        "verbose": verbose,
        "quiet": quiet,
        "format": output_format,
    }
    if manifest is not None:
        overrides["manifest"] = str(manifest)
    if report is not None:
        overrides["report"] = str(report)
    ns = _build_namespace(_validate_artifacts, overrides)

    report_path_p = Path(report) if report is not None else None

    def _readback(_exit_code: int, _ns: argparse.Namespace) -> dict[str, Any]:
        del _exit_code, _ns
        if report_path_p is not None and report_path_p.exists():
            try:
                body = json.loads(report_path_p.read_text(encoding="utf-8"))
                return {"report": body, "report_path": str(report_path_p)}
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                logging.getLogger("fluid.engine.validate_artifacts").debug(
                    "could not parse report=%s", report_path_p, exc_info=True
                )
        return {}

    return await _run_sync_stage(
        "validate_artifacts",
        _validate_artifacts,
        ns,
        ValidateArtifactsStageResult,
        read_artifacts=_readback,
        timeout=timeout,
    )


async def schedule_sync(
    *,
    scheduler: str,
    dags_dir: Path | str,
    destination: Optional[str] = None,
    environment_name: Optional[str] = None,
    location: Optional[str] = None,
    workspace: Optional[str] = None,
    env: str = "dev",
    dry_run: bool = True,
    stage_timeout: int = 600,
    report: Optional[Path | str] = None,
    bundle_path: Optional[Path | str] = None,
    verify_signature: bool = False,
    verify_key: Optional[str] = None,
    timeout: Optional[float] = None,
) -> ScheduleSyncStageResult:
    """Run ``fluid schedule-sync`` in-process.

    Stage-11 of the 11-stage pipeline. Pushes generated DAG files to a
    scheduler endpoint. ``dry_run`` defaults to ``True`` to match the
    safe-by-default ergonomics of the apply wrapper.

    Note on ``stage_timeout`` vs ``timeout``: ``stage_timeout`` (seconds,
    int, default 600) is the CLI's per-DAG sync timeout — passed through
    to the stage's argparse as ``--timeout``. The engine-level
    ``timeout`` kwarg (Optional[float], default None) bounds the entire
    engine call via ``asyncio.wait_for``. Different scopes; both
    accepted simultaneously.
    """
    from fluid_build.cli import schedule_sync as _schedule_sync

    overrides: dict[str, Any] = {
        "scheduler": scheduler,
        "dags_dir": str(dags_dir),
        "destination": destination,
        "environment_name": environment_name,
        "location": location,
        "workspace": workspace,
        "env": env,
        "dry_run": dry_run,
        "timeout": stage_timeout,
        "verify_signature": verify_signature,
        "verify_key": verify_key,
    }
    if report is not None:
        overrides["report"] = str(report)
    if bundle_path is not None:
        overrides["bundle"] = str(bundle_path)
    ns = _build_namespace(_schedule_sync, overrides)

    report_path_p = Path(report) if report is not None else None

    def _readback(_exit_code: int, _ns: argparse.Namespace) -> dict[str, Any]:
        del _exit_code, _ns
        if report_path_p is not None and report_path_p.exists():
            try:
                body = json.loads(report_path_p.read_text(encoding="utf-8"))
                return {"report": body, "report_path": str(report_path_p)}
            except (json.JSONDecodeError, OSError, UnicodeDecodeError):
                logging.getLogger("fluid.engine.schedule_sync").debug(
                    "could not parse report=%s", report_path_p, exc_info=True
                )
        return {}

    return await _run_sync_stage(
        "schedule_sync",
        _schedule_sync,
        ns,
        ScheduleSyncStageResult,
        read_artifacts=_readback,
        timeout=timeout,
    )
