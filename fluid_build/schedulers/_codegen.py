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
from typing import Any, Dict, Iterable, List, Optional

from fluid_build.providers.common.codegen_utils import (
    task_identifier,
    task_upstream_ids,
    unique_task_identifiers,
)

logger = logging.getLogger(__name__)


def task_id(task: Dict[str, Any]) -> str:
    """The task's id as text."""
    return str(task.get("taskId") or "")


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


def setting(config: Dict[str, Any], key: str, default: str) -> str:
    """A provider setting as text; absent, null and empty take the default."""
    return str(config.get(key) or default)


def gcp_project(config: Dict[str, Any]) -> str:
    """The project the generated file runs in, or a refusal: none is made up."""
    if not config.get("project"):
        raise ValueError(
            "the GCP project is not set, and the contract's exposes do not agree on one. Set "
            "GOOGLE_CLOUD_PROJECT to the project that the generated file runs in; the renderer "
            "does not invent one."
        )
    return str(config["project"])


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


def name_of(raw: str, names: Optional[Dict[str, str]]) -> str:
    """The name for a task id: from the map when there is one, else cleaned on its own."""
    return (names or {}).get(raw) or task_identifier(raw)
