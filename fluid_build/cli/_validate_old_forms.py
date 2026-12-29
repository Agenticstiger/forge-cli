# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Values FLUID 0.7.7 takes as 0.7.6 did, and that ``fluid validate`` warns about.

0.7.7 refuses nothing 0.7.6 took in these three places, and each has a limit some reader of
the value keeps: Airflow takes an id of at most 250 characters, tools built on the npm
semver package read a version of at most 256, and the levels of an ``enum`` column type are
read only in the form :func:`~fluid_build.util.column_type.read_type_enum_levels` reads.

A contract the schema refuses reaches this too, so every shape is checked before it is read.
No message holds a value, and a name is cut short: each may be as long as the file.
"""

from __future__ import annotations

import re
from typing import Any, Iterator, List, Mapping, Tuple

from fluid_build.util.column_type import read_type_enum_levels, split_type_params
from fluid_build.util.excerpt import excerpt

_MAX_AIRFLOW_ID = 250
_MAX_VERSION = 256

#: ``(message, JSON pointer, fix)``.
Finding = Tuple[str, str, str]


def old_forms(contract: Mapping[str, Any]) -> List[Finding]:
    """The warnings for *contract*, the Airflow ids first, then the versions and the enums."""
    return [*_airflow_ids(contract), *_versions(contract), *_enum_levels(contract)]


def _place(pointer: str) -> str:
    """*pointer* as the schema's messages write a place: ``exposes[0].version``."""
    return re.sub(r"\.([0-9]+)(?![^.])", r"[\1]", pointer[1:].replace("/", "."))


def _mappings(value: Any, pointer: str) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """Each mapping of the list *value*, with its pointer."""
    if isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, Mapping):
                yield f"{pointer}/{index}", item


def _member(value: Any, *names: str) -> Any:
    for name in names:
        value = value.get(name) if isinstance(value, Mapping) else None
    return value


def _builds(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    if isinstance(contract.get("build"), Mapping):
        yield "/build", contract["build"]
    yield from _mappings(contract.get("builds"), "/builds")


def _airflow_ids(contract: Mapping[str, Any]) -> Iterator[Finding]:
    blocks = [("/orchestration/airflow", _member(contract, "orchestration", "airflow"))]
    for pointer, build in _builds(contract):
        airflow = _member(build, "execution", "orchestration", "airflow")
        blocks.append((f"{pointer}/execution/orchestration/airflow", airflow))
    for pointer, airflow in blocks:
        if not isinstance(airflow, Mapping):
            continue
        ids = [(f"{pointer}/dagId", "dagId", airflow.get("dagId"))]
        task_lists = [(f"{pointer}/tasks", airflow.get("tasks"))]
        for group_pointer, group in _mappings(airflow.get("taskGroups"), f"{pointer}/taskGroups"):
            task_lists.append((f"{group_pointer}/tasks", group.get("tasks")))
        for tasks_pointer, tasks in task_lists:
            for task_pointer, task in _mappings(tasks, tasks_pointer):
                ids.append((f"{task_pointer}/taskId", "taskId", task.get("taskId")))
        for id_pointer, name, value in ids:
            if isinstance(value, str) and len(value) > _MAX_AIRFLOW_ID:
                yield (
                    f"{_place(id_pointer)}: this {name} has {len(value)} characters. "
                    f"Airflow takes at most {_MAX_AIRFLOW_ID}, so it refuses the DAG.",
                    id_pointer,
                    f"Write a {name} of at most {_MAX_AIRFLOW_ID} characters",
                )


def _versions(contract: Mapping[str, Any]) -> Iterator[Finding]:
    """The four places a contract holds a ``$defs/semver`` value."""
    found = [("/version", contract.get("version"))]
    for pointer, expose in _mappings(contract.get("exposes"), "/exposes"):
        found.append((f"{pointer}/version", expose.get("version")))
    for pointer, consume in _mappings(contract.get("consumes"), "/consumes"):
        found.append((f"{pointer}/contractVersion", consume.get("contractVersion")))
    models = _member(contract, "machineLearning", "models")
    for pointer, model in _mappings(models, "/machineLearning/models"):
        found.append((f"{pointer}/version", model.get("version")))
    for pointer, value in found:
        if isinstance(value, str) and len(value) > _MAX_VERSION:
            yield (
                f"{_place(pointer)}: this version has {len(value)} characters. "
                f"Tools built on the npm semver package read at most {_MAX_VERSION}.",
                pointer,
                f"Write a version of at most {_MAX_VERSION} characters",
            )


def _enum_levels(contract: Mapping[str, Any]) -> Iterator[Finding]:
    schemas: List[Tuple[str, str, Any]] = []
    for pointer, expose in _mappings(contract.get("exposes"), "/exposes"):
        where = f"expose '{excerpt(str(expose.get('exposeId') or pointer[1:]))}'"
        schemas.append((where, f"{pointer}/contract/schema", _member(expose, "contract", "schema")))
    for pointer, build in _builds(contract):
        where = f"the stream of build '{excerpt(str(build.get('id') or pointer[1:]))}'"
        stream = _member(build, "properties", "stream")
        for suffix, part in (("", stream), ("/key", _member(stream, "key"))):
            schemas.append(
                (where, f"{pointer}/properties/stream{suffix}/schema", _member(part, "schema"))
            )
    for where, pointer, columns in schemas:
        yield from _unread_enums(where, pointer, columns)


def _unread_enums(where: str, pointer: str, columns: Any) -> Iterator[Finding]:
    """The columns under *columns*, nested ones too, whose enum levels cannot be read."""
    # A stack, not recursion: the nesting of a contract has no limit.
    stack = [(node_pointer, node, "") for node_pointer, node in _mappings(columns, pointer)]
    stack.reverse()
    while stack:
        node_pointer, node, outer = stack.pop()
        name = str(node.get("name") or outer)
        if _levels_unread(node.get("type")):
            yield (
                f"{where}, column '{excerpt(name)}': the levels of its enum type cannot be read, so "
                "rules on them are not checked.",
                f"{node_pointer}/type",
                "Write each level as words, or as a quoted string with its own quote doubled, "
                "with a comma between two levels",
            )
        nested = [(p, n, name) for p, n in _mappings(node.get("fields"), f"{node_pointer}/fields")]
        for part in ("element", "key", "value"):
            if isinstance(node.get(part), Mapping):
                nested.append((f"{node_pointer}/{part}", node[part], name))
        stack.extend(reversed(nested))


def _levels_unread(fluid_type: Any) -> bool:
    """Whether *fluid_type* is an enum with a list of levels that no reader can take apart."""
    if not isinstance(fluid_type, str):
        return False
    base, params = split_type_params(fluid_type)
    return base.lower() == "enum" and bool(params) and not read_type_enum_levels(fluid_type)
