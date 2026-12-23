# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schedule engine base class and supporting types.

Every schedule engine (airflow, dagster, prefect, ...) subclasses
:class:`ScheduleEngine` and registers itself with the scheduler
registry.  The framework separates **what** schedule to generate
(engine) from **where** to run it (provider).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fluid_build.engines.base import Severity, ValidationIssue

# ---------------------------------------------------------------------------
# Supporting types
# ---------------------------------------------------------------------------


@dataclass
class ScheduleIntent:
    """AI-generated scheduling plan passed to :meth:`ScheduleEngine.generate`.

    Produced by the copilot LLM during ``fluid forge``.  Engines use this
    to generate full scheduling logic rather than skeleton stubs.
    When ``None`` is passed, engines fall back to skeleton generation.
    """

    schedule: str = "0 2 * * *"
    """Cron expression or Airflow keyword (@daily, @hourly, etc.)."""

    timezone: str = "UTC"
    """IANA timezone for schedule evaluation."""

    tasks: List[Dict[str, Any]] = field(default_factory=list)
    """Orchestration tasks from the contract."""

    provider: Optional[str] = None
    """Cloud provider (gcp, aws, snowflake) — selects provider-specific operators."""

    provider_config: Dict[str, Any] = field(default_factory=dict)
    """Provider-specific config (project, region, account_id, etc.)."""


# ---------------------------------------------------------------------------
# ScheduleGenerationResult type alias
# ---------------------------------------------------------------------------

#: Return type of :meth:`ScheduleEngine.generate`.
#: Maps relative file paths to their string content.
#: Example: ``{"dags/my_dag.py": "..."}``
ScheduleGenerationResult = Dict[str, str]


# ---------------------------------------------------------------------------
# Tasks an engine cannot render
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderActionsOnly:
    """The rule of an engine that renders ``provider_action`` tasks and no other type.

    Every other task is refused by id and type, in the same words by ``fluid validate`` and by
    ``fluid generate schedule``. Leaving one out wrote a file with the other tasks (or none),
    succeeded, and never ran what the contract declared.
    """

    engine: str
    """The engine as a message names it (``Airflow``)."""

    units: str
    """What the engine makes of a task (``operators``)."""

    artifact: str
    """What holds them (``DAG``)."""

    def unrendered(self, tasks: List[Any]) -> List[Tuple[int, str, str]]:
        """``(index, task id, "type 'x'" or "no type")`` for every task that is not a
        ``provider_action``. A task that is not a mapping is named by its place in the list."""
        out: List[Tuple[int, str, str]] = []
        for index, task in enumerate(tasks):
            if isinstance(task, dict) and task.get("type") == "provider_action":
                continue
            if not isinstance(task, dict):
                out.append((index, f"#{index + 1}", f"no task mapping ({type(task).__name__})"))
                continue
            kind = task.get("type")
            out.append(
                (
                    index,
                    str(task.get("taskId") or f"#{index + 1}"),
                    f"type {str(kind)!r}" if kind is not None else "no type",
                )
            )
        return out

    def reason(self, task_id: str, kind: str) -> str:
        """Why the engine refuses one task."""
        return (
            f"Task {task_id!r} has {kind}, which the {self.engine} scheduler cannot render: it "
            f"makes {self.units} of provider_action tasks only, so no {self.artifact} can hold "
            "it, and one that left it out would still run green. Remove the task, or run it "
            f"outside the {self.artifact}."
        )

    def issues(self, tasks: List[Any]) -> List[ValidationIssue]:
        """An error for each refused task, for :meth:`ScheduleEngine.validate`."""
        return [
            ValidationIssue(
                message=self.reason(task_id, kind),
                severity=Severity.ERROR,
                field=f"orchestration.tasks[{task_id}].type",
            )
            for _index, task_id, kind in self.unrendered(tasks)
        ]

    def refusals(self, contract: Dict[str, Any]) -> List[str]:
        """A message for each refused task, for :meth:`ScheduleEngine.render_refusals`."""
        orchestration = contract.get("orchestration")
        tasks = orchestration.get("tasks") if isinstance(orchestration, dict) else None
        if not isinstance(tasks, list):
            return []
        return [
            f"orchestration.tasks[{index}].type: {self.reason(task_id, kind)} "
            "Until then `fluid generate schedule` refuses this contract."
            for index, task_id, kind in self.unrendered(tasks)
        ]

    def refuse(self, tasks: List[Any]) -> None:
        """Raise ``ValueError`` naming each refused task, for :meth:`ScheduleEngine.generate`."""
        unrendered = self.unrendered(tasks)
        if not unrendered:
            return
        listing = ", ".join(f"{task_id} ({kind})" for _index, task_id, kind in unrendered)
        if len(unrendered) == len(tasks):
            lead = (
                "The orchestration section has no provider_action task to render, so the "
                f"{self.artifact} would be empty and still run green."
            )
        else:
            lead = (
                f"The orchestration section has tasks the {self.engine} scheduler cannot render, "
                f"so the {self.artifact} would leave them out and still run green."
            )
        raise ValueError(
            f"{lead} Only provider_action tasks are rendered here; these are not: {listing}. "
            f"Remove them, or run them outside the {self.artifact}."
        )


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------


class ScheduleEngine(ABC):
    """Abstract base for all schedule engines.

    Subclasses **must** implement :meth:`generate` and :meth:`validate`.

    The engine always receives the *bundled* (``$ref``-resolved) contract
    dict — fragment resolution is the caller's responsibility.
    """

    #: Engine identifier (e.g. ``"airflow"``, ``"dagster"``).
    name: str = ""

    #: Platforms this engine works with.
    #: ``None`` or empty means platform-agnostic (works everywhere).
    supported_platforms: Optional[Sequence[str]] = None

    def render_refusals(self, contract: Dict[str, Any]) -> List[str]:
        """One message for each part of ``contract`` that :meth:`generate` refuses to render.

        Each message starts with the path it is about (``orchestration.tasks[1].type: ...``), as
        the checks of ``fluid validate`` write theirs, which shows them as warnings: the contract
        is valid, and ``fluid generate schedule`` stops on them later. An engine that renders
        everything it is given has none, which is what this returns."""
        return []

    @abstractmethod
    def generate(
        self,
        contract: Dict[str, Any],
        *,
        provider: Optional[str] = None,
        provider_config: Optional[Dict[str, Any]] = None,
        schedule_intent: Optional[ScheduleIntent] = None,
    ) -> ScheduleGenerationResult:
        """Generate schedule artifacts from contract + optional AI context.

        Parameters
        ----------
        contract:
            The full FLUID contract (bundled, ``$ref``-resolved).
        provider:
            Cloud provider name (gcp, aws, snowflake).  Used to select
            provider-specific operators in the generated code.
        provider_config:
            Provider-specific configuration (project ID, region, etc.).
        schedule_intent:
            AI-generated scheduling plan.  When ``None``, the engine
            should produce skeleton files with TODO placeholders.

        Returns
        -------
        Dict mapping relative file paths to their string content.
        """

    @abstractmethod
    def validate(
        self,
        contract: Dict[str, Any],
    ) -> List[ValidationIssue]:
        """Validate that *contract* is valid for this schedule engine.

        Returns an empty list when valid.
        """
