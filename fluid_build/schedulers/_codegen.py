# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Reading and naming helpers shared by the Dagster and Prefect schedule engines.

Both engines write a contract's task ids, dependency ids and settings into a
generated Python file. These helpers read those values out of the contract and
turn ids into names that are valid, distinct and clear of the names the file
already binds. Text values are written by the engines with ``py_str_literal``
and ``escape_for_docstring`` from ``fluid_build.providers.common.codegen_utils``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple

from fluid_build.providers.common.codegen_utils import (
    detect_circular_dependencies,
    task_identifier,
    task_upstream_ids,
    unique_task_identifiers,
)

if TYPE_CHECKING:
    from fluid_build.schedulers.base import ProviderActionsOnly, ScheduleIntent

logger = logging.getLogger(__name__)


def task_id(task: Dict[str, Any]) -> str:
    """The task's id as text."""
    return str(task.get("taskId") or "")


def need(rule: ProviderActionsOnly, config: Dict[str, Any], key: str, where: str) -> str:
    """A provider setting, or a refusal that says where to set it: none is ever made up."""
    value = config.get(key)
    if not value:
        raise ValueError(
            f"The {rule.engine} {rule.artifact} needs the {key} its tasks run in: set {where}."
        )
    return str(value)


def written_schedule(section: Dict[str, Any]) -> Any:
    """``orchestration.schedule``, or the one of its ``dagConfig``."""
    config = section.get("dagConfig")
    nested = config.get("schedule") if isinstance(config, dict) else None
    return section.get("schedule") or nested


def intended_section(contract: Dict[str, Any], intent: Optional[ScheduleIntent]) -> Dict[str, Any]:
    """The orchestration section with what ``intent`` names put over it, and a schedule: null and
    empty are "not set", as the other engines read them."""
    section = dict(contract.get("orchestration") or {})
    if intent:
        section["schedule"] = intent.schedule or section.get("schedule")
        section["timezone"] = intent.timezone or section.get("timezone")
        section["tasks"] = intent.tasks or section.get("tasks")
    section["schedule"] = str(written_schedule(section) or "0 2 * * *")
    return section


def checked_contract(
    rule: ProviderActionsOnly, contract: Dict[str, Any], provider: Optional[str], *, allow: bool
) -> Tuple[str, Dict[str, Any]]:
    """The cloud of the tasks and the contract to render, after every refusal both engines share:
    a section with no tasks, a task of another type, two ids that are one as text, a task with no
    code (unless ``allow``), and tasks that wait for each other. Raises ``ValueError``."""
    cloud = str(provider or contract.get("provider") or "").lower()
    section = contract.get("orchestration") or {}
    if not section.get("schedule") and written_schedule(section):
        section = {**section, "schedule": written_schedule(section)}
        contract = {**contract, "orchestration": section}
    tasks = section.get("tasks") or []
    if not tasks:
        raise ValueError(
            rule.builds_left_out(contract)
            or f"The orchestration section names no tasks, so the {rule.artifact} would be empty."
        )
    rule.refuse(tasks)
    ids = [task_id(task) for task in tasks]  # as text: the names in the file are made from it
    twice = sorted({name for name in ids if ids.count(name) > 1})
    if twice:
        raise ValueError(
            f"Two tasks share an id: {', '.join(twice)}. One would replace the other in the "
            f"{rule.artifact}. Give each task its own."
        )
    rule.refuse_without_code(tasks, cloud, allow=allow)
    cycle = detect_circular_dependencies([{**task, "taskId": task_id(task)} for task in tasks])
    if cycle:
        raise ValueError(
            "These tasks wait for each other, so none of them could start: "
            f"{', '.join(sorted({str(name) for name in cycle}))}."
        )
    return cloud, contract


def dependencies(task: Dict[str, Any]) -> List[str]:
    """The ids of the tasks this one runs after, as text, each once, in contract order.

    Both spellings of the key are read (``dependsOn`` and ``dependencies``), through the
    one reader every renderer and check shares. The ids are compared and named as text.
    """
    return task_upstream_ids(task)


def params_of(task: Dict[str, Any], label: str) -> Dict[str, Any]:
    """The task's ``params`` mapping; anything else is ignored, with a warning."""
    params = task.get("params") or {}
    if isinstance(params, dict):
        return params
    logger.warning(
        "%s: task %r has params of type %s, not a mapping; ignoring them",
        label,
        task.get("taskId"),
        type(params).__name__,
    )
    return {}


def own_name(contract_id: str, reserved: Iterable[str], derived_suffix: str, label: str) -> str:
    """The name of the function a generated file defines for the contract itself.

    That is the Dagster job or the Prefect flow. The result is a valid name, kept
    apart from ``reserved`` and from ``<name><derived_suffix>``, the second name the
    file binds for it.
    """
    return unique_task_identifiers(
        [{"taskId": contract_id}],
        reserved,
        identifier=task_identifier,
        derived_suffixes=(derived_suffix,),
        label=label,
    )[contract_id]


def task_names(
    tasks: List[Dict[str, Any]],
    reserved: Iterable[str],
    label: str,
    extra_ids: Iterable[str] = (),
) -> Dict[str, str]:
    """One name per task id, and one per id in ``extra_ids`` that names no task.

    The ``def`` of a task, the keys and keywords that wire a dependency, and the
    ``<name>_result`` variable all read this one map, so they cannot drift apart.
    Ids that clean up to the same name get a suffix, and a name never meets
    ``reserved`` (what the file already binds) or the ``<name>_result`` of another task.
    """
    ids = [task_id(task) for task in tasks]
    known = set(ids)
    for extra in extra_ids:
        if extra not in known:
            known.add(extra)
            ids.append(extra)
    return unique_task_identifiers(
        [{"taskId": raw} for raw in ids],
        reserved,
        identifier=task_identifier,
        derived_suffixes=("_result",),
        label=label,
    )
