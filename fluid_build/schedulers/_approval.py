# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A task that asks for an approval (``accessControl.approvalRequired``), and what forge refuses
for it.

No scheduler file forge writes waits for an approval, and neither does any schedule that
``fluid apply`` creates. So each command that would write or start one refuses the contract
(:func:`refuse_unapproved`), rather than run the task without the approval it asks for.
``requiredRoles`` and ``approvers`` alone stop nothing: nothing checks them, and a note says so
(:func:`task_access_findings`).

Read from every place a contract holds a task: ``orchestration`` and each build's
``execution.orchestration``, their ``tasks``, ``airflow.tasks``, ``airflow.taskGroups[].tasks``
and ``airflow.taskDefaults``.
"""

from __future__ import annotations

import logging
from typing import Any, Iterator, List, Mapping, Tuple

from ..util.excerpt import excerpt

LOG = logging.getLogger(__name__)


class ApprovalNotWaitedError(ValueError):
    """The contract asks for an approval that nothing forge would write or start waits for."""


def _mappings(value: Any) -> List[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _listed(tasks: Any, where: str) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    for index, task in enumerate(_mappings(tasks)):
        name = task.get("taskId") or task.get("name") or index
        yield f"{where}[{excerpt(str(name))}]", task


def _tasks(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """``(place, task)`` for every task the contract declares."""
    blocks = [("orchestration", _mapping(contract.get("orchestration")))]
    builds = _mappings(contract.get("builds"))
    if isinstance(contract.get("build"), Mapping):
        builds.append(contract["build"])
    for index, build in enumerate(builds):
        own = _mapping(_mapping(build.get("execution")).get("orchestration"))
        name = excerpt(str(build.get("id") or index))
        blocks.append((f"builds[{name}].execution.orchestration", own))
    for place, block in blocks:
        yield from _listed(block.get("tasks"), f"{place}.tasks")
        airflow = _mapping(block.get("airflow"))
        yield from _listed(airflow.get("tasks"), f"{place}.airflow.tasks")
        for group_place, group in _listed(airflow.get("taskGroups"), f"{place}.airflow.taskGroups"):
            yield from _listed(group.get("tasks"), f"{group_place}.tasks")
        if isinstance(airflow.get("taskDefaults"), Mapping):
            yield f"{place}.airflow.taskDefaults", airflow["taskDefaults"]


def _asked(value: Any) -> bool:
    """``approvalRequired`` as written: anything but an absent or a false one asks."""
    return value not in (None, False, "") and str(value).strip().lower() != "false"


def approval_places(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(asks, unchecked)``: the tasks that ask for an approval, and those that only name
    roles or approvers."""
    asks: List[str] = []
    unchecked: List[str] = []
    for place, task in _tasks(contract):
        control = _mapping(task.get("accessControl"))
        if _asked(control.get("approvalRequired")):
            asks.append(f"{place}.accessControl.approvalRequired")
        else:
            named = [key for key in ("requiredRoles", "approvers") if control.get(key)]
            unchecked.extend(f"{place}.accessControl.{key}" for key in named)
    return asks, unchecked


def _unchecked_note(places: List[str]) -> str:
    return (
        f"{', '.join(places)}: forge checks neither the roles of who runs a task nor its "
        "approvers, so nothing is stopped by them."
    )


def refuse_unapproved(contract: Mapping[str, Any]) -> None:
    """Raise :class:`ApprovalNotWaitedError` when a task asks for an approval. Called where a
    scheduler file is written, before it is; roles and approvers alone get a warning in the log."""
    asks, unchecked = approval_places(contract)
    if asks:
        raise ApprovalNotWaitedError(
            f"{', '.join(asks)} asks for an approval before the task runs, and nothing forge "
            "writes or starts waits for one, so the task would run without it. Nothing was "
            "written. Run this work where the approval is given (a pipeline with a manual "
            "approval step, for example) and remove approvalRequired from the task. To keep it, "
            "declare the task in a build whose execution.trigger.type is manual, and start the "
            "work yourself."
        )
    if unchecked:
        LOG.warning("%s", _unchecked_note(unchecked))


def _runs_by_itself(contract: Mapping[str, Any]) -> bool:
    """Whether the contract declares work that something starts without a person."""
    orchestration = _mapping(contract.get("orchestration"))
    if orchestration.get("tasks") or orchestration.get("schedule"):
        return True
    builds = [*_mappings(contract.get("builds")), _mapping(contract.get("build"))]
    for build in builds:
        trigger = _mapping(_mapping(build.get("execution")).get("trigger"))
        if trigger and str(trigger.get("type") or "").lower() != "manual":
            return True
    return False


def refuse_unapproved_schedule(contract: Mapping[str, Any]) -> None:
    """:func:`refuse_unapproved` for ``fluid plan``, ``apply`` and ``generate iac``, which
    create a schedule only for a contract that declares work to start by itself."""
    if _runs_by_itself(contract):
        refuse_unapproved(contract)


def task_access_findings(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(note, fix)`` for what a task's ``accessControl`` declares, for ``validate``, ``plan``
    and ``apply``."""
    asks, unchecked = approval_places(contract)
    found: List[Tuple[str, str]] = []
    if asks:
        found.append(
            (
                f"{', '.join(asks)}: nothing forge writes or starts waits for an approval, so "
                "`fluid generate schedule` and `fluid export` refuse this contract, and so do "
                "plan and apply when it declares work to schedule.",
                "Give the approval where the work is started. fluid plan and fluid apply accept "
                "the field on a task of a build whose execution.trigger.type is manual.",
            )
        )
    if unchecked:
        found.append((_unchecked_note(unchecked), "Restrict who may run the task in Airflow."))
    return found


__all__ = [
    "ApprovalNotWaitedError",
    "approval_places",
    "refuse_unapproved",
    "refuse_unapproved_schedule",
    "task_access_findings",
]
