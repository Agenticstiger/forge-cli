# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schedule engine base class and supporting types.

Every schedule engine (airflow, dagster, prefect, ...) subclasses
:class:`ScheduleEngine` and registers itself with the scheduler
registry.  The framework separates **what** schedule to generate
(engine) from **where** to run it (provider).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fluid_build.engines.base import Severity, ValidationIssue
from fluid_build.providers.common.codegen_utils import shown, task_edges
from fluid_build.providers.common.schedule_operations import Operations
from fluid_build.util.contract import (
    get_builds,
    is_unscheduled_build,
    unscheduled_trigger_type,
)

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


def _spellings(provider: Any) -> Tuple[str, ...]:
    """The first part of an action that runs on ``provider``: ``sf`` is Snowflake's short name."""
    cloud = str(provider or "").lower()
    return ("snowflake", "sf") if cloud == "snowflake" else (cloud,)


def named_action(action: Any) -> str:
    """``action 'x'`` for a message. An action that is not text is named as that: written as a
    mapping by mistake, it would print its values."""
    if not action:
        return "no action"
    return f"action {action!r}" if isinstance(action, str) else "an action that is not text"


def missing_upstreams(tasks: Sequence[Any]) -> List[ValidationIssue]:
    """An error for each task that waits for one the contract does not have, for
    :meth:`ScheduleEngine.validate`."""
    known = {task.get("taskId") for task in tasks}
    return [
        ValidationIssue(
            message=f"Task '{shown(task.get('taskId'))}' depends on non-existent task '{shown(dep)}'",
            severity=Severity.ERROR,
            field=f"orchestration.tasks[{shown(task.get('taskId'))}].{key}",
        )
        for task in tasks
        for dep, key in task_edges(task)
        if dep not in known
    ]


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

    operations: Optional[Operations] = None
    """What the engine writes code for (``providers/common/schedule_operations``); every other action
    is refused. ``None`` for an engine whose renderer refuses the actions it does not map itself
    (Airflow)."""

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

    def without_code(self, tasks: List[Any], provider: Any) -> List[Tuple[int, str, str]]:
        """``(index, task id, "action 'x' on aws")`` for every ``provider_action`` task the engine
        has no code for as it is written. Such a task was written as one that logs its action, or
        runs ``SELECT 1``, and returns True."""
        if self.operations is None:
            return []
        out: List[Tuple[int, str, str]] = []
        for index, task in enumerate(tasks):
            if not isinstance(task, dict) or task.get("type") != "provider_action":
                continue
            action, params = str(task.get("action") or ""), task.get("params")
            parts = action.split(".")
            needs = (
                self.operations.get((str(provider or "").lower(), parts[1], parts[2]))
                if len(parts) == 3  # a longer name is another operation, which no code is for
                and parts[0].lower() in _spellings(provider)  # another cloud's operation is too
                else None
            )
            if (
                needs is None
                or not isinstance(params, dict)
                or not all(any(params.get(name) for name in names) for names in needs)
            ):
                named = named_action(task.get("action"))
                where = f"on {provider}" if provider else "with no provider"
                out.append((index, str(task.get("taskId") or f"#{index + 1}"), f"{named} {where}"))
        return out

    def no_code_reason(self, subject: str, provider: Any = None) -> str:
        """Why the engine refuses ``subject`` (``Task 'x' has action 'y' on aws``) and what to do."""
        cloud = str(provider or "").lower()
        known = ", ".join(
            f"{'.'.join(name)} (with {' and '.join('params.' + names[0] for names in needs)})"
            for name, needs in (self.operations or {}).items()
            if name[0] == cloud
        )
        return (
            f"{subject}, and the {self.engine} scheduler has no code for that as it is written: "
            f"the {self.artifact} would do nothing of it and still run green. On "
            f"{cloud or 'no provider'} it has code for {known or 'nothing'}. If Airflow has an "
            "operator for it, generate for Airflow (--scheduler airflow); if not, have "
            f"{self.engine} run `fluid apply --mode amend-and-build --build-id <build>` for the "
            "build that does the work."
        )

    def builds_left_out(self, contract: Dict[str, Any]) -> str:
        """Why the engine refuses an ``orchestration`` section that names no tasks beside builds
        somebody has to schedule, naming each, or ``""``. It makes nothing of a build, so the file
        was empty, and the command succeeded. The Airflow renderer refuses that section itself."""
        section = contract.get("orchestration")
        if self.operations is None or not isinstance(section, dict) or section.get("tasks"):
            return ""
        builds = [
            str(build.get("id") or build.get("name") or f"#{index + 1}")
            for index, build in enumerate(get_builds(contract))
            if isinstance(build, dict)
            and not (is_unscheduled_build(build) or unscheduled_trigger_type(build))
        ]
        if not section or not builds:
            return ""
        return (
            f"The orchestration section names no tasks, and these builds would not run: "
            f"{', '.join(builds)}. The {self.engine} scheduler makes no {self.units} of builds, so "
            f"the {self.artifact} would be empty and still run green. Give each build a cron "
            "trigger (execution.trigger) and generate for Airflow (--scheduler airflow), or have "
            f"{self.engine} run `fluid apply --mode amend-and-build --build-id <build>` for each."
        )

    def section_issues(self, contract: Dict[str, Any]) -> List[ValidationIssue]:
        """:meth:`builds_left_out` as an error, for :meth:`ScheduleEngine.validate`."""
        reason = self.builds_left_out(contract)
        if not reason:
            return []
        return [
            ValidationIssue(message=reason, severity=Severity.ERROR, field="orchestration.tasks")
        ]

    def issues(self, tasks: List[Any], provider: Any = None) -> List[ValidationIssue]:
        """An error for each refused task, for :meth:`ScheduleEngine.validate`."""
        return [
            ValidationIssue(
                message=self.reason(task_id, kind),
                severity=Severity.ERROR,
                field=f"orchestration.tasks[{shown(task_id)}].type",
            )
            for _index, task_id, kind in self.unrendered(tasks)
        ] + [
            ValidationIssue(
                message=self.no_code_reason(f"Task {task_id!r} has {action}", provider),
                severity=Severity.ERROR,
                field=f"orchestration.tasks[{shown(task_id)}].action",
            )
            for _index, task_id, action in self.without_code(tasks, provider)
        ]

    def refusals(self, contract: Dict[str, Any]) -> List[str]:
        """A message for each refused task, for :meth:`ScheduleEngine.render_refusals`."""
        orchestration = contract.get("orchestration")
        tasks = orchestration.get("tasks") if isinstance(orchestration, dict) else None
        if not isinstance(tasks, list) or not tasks:
            reason = self.builds_left_out(contract)
            return [f"orchestration.tasks: {reason}"] if reason else []
        return [
            f"orchestration.tasks[{index}].type: {self.reason(task_id, kind)} "
            "Until then `fluid generate schedule` refuses this contract."
            for index, task_id, kind in self.unrendered(tasks)
        ] + [
            f"orchestration.tasks[{index}].action: "
            f"{self.no_code_reason(f'Task {task_id!r} has {action}', contract.get('provider'))} "
            "Until then `fluid generate schedule` refuses this contract."
            for index, task_id, action in self.without_code(tasks, contract.get("provider"))
        ]

    def refuse(self, tasks: List[Any]) -> None:
        """Raise ``ValueError`` naming each refused task, for :meth:`ScheduleEngine.generate`."""
        unrendered = self.unrendered(tasks)
        if not unrendered:
            return
        listing = ", ".join(f"{shown(task_id)} ({kind})" for _index, task_id, kind in unrendered)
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

    def refuse_without_code(self, tasks: List[Any], provider: Any, *, allow: bool) -> None:
        """Raise ``ValueError`` naming each task the engine has no code for, or, with ``allow``,
        log a WARNING that names them, as the Airflow renderer does."""
        idle = self.without_code(tasks, provider)
        if not idle:
            return
        listing = ", ".join(f"{task_id!r} ({action})" for _index, task_id, action in idle)
        if not allow:
            raise ValueError(self.no_code_reason(f"These tasks cannot run: {listing}", provider))
        logging.getLogger(__name__).warning(
            "%s %s: %d task(s) do not run their action: %s",
            self.engine,
            self.artifact,
            len(idle),
            listing,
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
