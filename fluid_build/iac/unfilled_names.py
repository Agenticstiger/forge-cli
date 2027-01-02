# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No module is built with a placeholder where a name or a place belongs.

A contract's ``{{ env.NAME }}`` stays as written when ``NAME`` looks like a credential
(``util/env_templates.py``). In a description that is only ugly. In a table, a bucket or a
region it is another resource than the one the contract means, and a table that exists would
be planned anew under the placeholder's name. So :func:`refuse_unfilled_names` stops before the
module exists, and with it before any state is read. Every cloud's module passes here
(``cli/_apply_opentofu_engine.py::emit_module``, ``fluid generate iac``). The build runners
ask :func:`unfilled_names` too (``build_runners/base.py``).

Labels, tags and texts are left out: they name no resource.

SQL text is the other half (:func:`credential_variables_in_sql`). Filled in, the value would be
part of the SQL. Left as written, a
filter or a row policy that the cloud runs would compare with the placeholder. So it is refused
at the same places, and where the dbt engine writes a model.
"""

from __future__ import annotations

from typing import Any, Iterator, List, Mapping, Tuple

from fluid_build._read_once import read_once
from fluid_build.util.acquisition_credentials import (
    DBT_SECRET_PLACE,
    SIGN_IN_PLACES,
    credential_variables_elsewhere,
)

from .base import UnsupportedBindingError

#: The refusal's stable tag. No variable that is set later clears it, only another name.
UNFILLED_NAME = "credential-variable-in-a-name"
#: The same for SQL text.
CREDENTIAL_IN_SQL = "credential-variable-in-sql"
#: The same for a setting of an acquisition build, or of an alert, that is no sign-in.
CREDENTIAL_IN_A_SETTING = "credential-variable-in-a-setting"

#: The parts of a binding that name no resource and no place.
_TEXT_KEYS = frozenset({"labels", "tags", "description", "comment"})

#: ``(engine, setting)`` of each build setting that becomes a dataset's or a pipeline's name.
_NAME_SETTINGS = (
    ("dlt", "dataset_name"),
    ("dlt", "pipeline_name"),
    ("meltano", "dataset_name"),
)

#: How many fields the message names before it counts the rest.
_FIELDS_SHOWN = 6


def _strings(node: Any, where: str) -> Iterator[Tuple[str, str]]:
    """``(field, text)`` under ``node``, less :data:`_TEXT_KEYS` and what is itself a credential
    (``password: "{{ env.PGPASSWORD }}"``), which names nothing."""
    from fluid_build.observability.secret_redactor import is_sensitive_key_name

    if isinstance(node, str):
        yield where, node
    elif isinstance(node, Mapping):
        for key, item in node.items():
            if key not in _TEXT_KEYS and not is_sensitive_key_name(str(key)):
                yield from _strings(item, f"{where}.{key}")
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            yield from _strings(item, f"{where}[{index}]")


def _blocks(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Any]]:
    """``(field, value)`` of what names or places a resource in ``contract``."""
    yield "id", contract.get("id")
    yield "packaging", contract.get("packaging")
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        if isinstance(expose, Mapping):
            for key in ("exposeId", "id", "binding"):
                yield f"exposes[{index}].{key}", expose.get(key)
    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        execution = build.get("execution") if isinstance(build, Mapping) else None
        runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
        if isinstance(runtime, Mapping):
            where = f"builds[{index}].execution.runtime.resources"
            yield where, runtime.get("resources")
        properties = build.get("properties") if isinstance(build, Mapping) else None
        for engine, setting in _NAME_SETTINGS:
            block = properties.get(engine) if isinstance(properties, Mapping) else None
            if isinstance(block, Mapping):
                yield f"builds[{index}].properties.{engine}.{setting}", block.get(setting)


def _sql_of(build: Mapping[str, Any], where: str) -> Iterator[Tuple[str, Any]]:
    """``(field, value)`` of the SQL ``build`` or a stage of it carries, with its parameters. A
    build that carries none (an acquisition, whose connection may name a credential) has none."""
    yield f"{where}.sql", build.get("sql")
    properties = build.get("properties")
    if not isinstance(properties, Mapping):
        return
    stages = properties.get("stages")
    yield f"{where}.properties.sql", properties.get("sql")
    if properties.get("sql") or stages or build.get("sql"):
        yield f"{where}.properties.parameters", properties.get("parameters")
    for index, stage in enumerate(stages if isinstance(stages, list) else []):
        if isinstance(stage, Mapping):
            at = f"{where}.properties.stages[{index}]"
            # A stage's result is a table under one of these names, which a later stage can read.
            yield f"{at}.name", stage.get("name")
            yield f"{at}.outputs", stage.get("outputs")
            yield from _sql_of(stage, at)


#: ``(block of an expose, key)`` of what a warehouse or a check runs as SQL.
_EXPOSE_SQL = (
    ("policy.authz", "rowFilters"),
    ("policy.privacy", "rowLevelPolicy"),
    ("contract", "dq"),
    ("contract", "invariants"),
    ("contract", "quality"),
)


def _sql_blocks(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Any]]:
    """``(field, value)`` of the SQL text in ``contract``: its builds' and tasks', and its
    exposes' row filters, rules about the data and semantic model."""
    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        if isinstance(build, Mapping):
            yield from _sql_of(build, f"builds[{index}]")
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        if not isinstance(expose, Mapping):
            continue
        yield f"exposes[{index}].semantics", expose.get("semantics")
        for block, key in _EXPOSE_SQL:
            part: Any = expose
            for name in block.split("."):
                part = part.get(name) if isinstance(part, Mapping) else None
            if isinstance(part, Mapping):
                yield f"exposes[{index}].{block}.{key}", part.get(key)
    orchestration = contract.get("orchestration")
    tasks = orchestration.get("tasks") if isinstance(orchestration, Mapping) else None
    for index, task in enumerate(tasks if isinstance(tasks, list) else []):
        if isinstance(task, Mapping):
            yield f"orchestration.tasks[{index}].sql", task.get("sql")


def unfilled_names(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(field, variable)`` for each name or place of ``contract`` that still holds a
    placeholder of a credential-shaped variable."""
    return _held_back(_blocks(read_once(contract)))


def credential_variables_in_sql(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(field, variable)`` for each SQL text of ``contract`` that names a credential-shaped
    variable, the parameters beside it included."""
    return _held_back(_sql_blocks(read_once(contract)))


def _held_back(blocks: Iterator[Tuple[str, Any]]) -> List[Tuple[str, str]]:
    from fluid_build.observability.secret_redactor import is_credential_variable_name
    from fluid_build.util.env_templates import placeholder_names

    return [
        (field, name)
        for where, block in blocks
        for field, text in _strings(block, where)
        for name in placeholder_names(text)
        if is_credential_variable_name(name)
    ]


def name_the_fields(found: List[Tuple[str, str]]) -> str:
    """``found`` as text: the first fields, each with its variable, and how many more."""
    shown = [f"{field} needs {name}" for field, name in found[:_FIELDS_SHOWN]]
    if len(found) > _FIELDS_SHOWN:
        shown.append(f"and {len(found) - _FIELDS_SHOWN} more")
    return "; ".join(shown)


def refuse_unfilled_names(contract: Mapping[str, Any], *, sql: bool = True) -> None:
    """Raise :class:`UnsupportedBindingError` for :func:`unfilled_names` and then, unless ``sql``
    is false (a mode that runs no build), for :func:`credential_variables_in_sql` and for an
    acquisition's settings (``util/acquisition_credentials.py``), naming each field and variable,
    never a value."""
    found = unfilled_names(contract)
    if not found:
        if sql:
            _refuse_credentials_in_sql(credential_variables_in_sql(contract))
            _refuse_credentials_in_settings(credential_variables_elsewhere(contract))
        return
    names = ", ".join(dict.fromkeys(name for _field, name in found))
    raise UnsupportedBindingError(
        UNFILLED_NAME,
        f"{name_the_fields(found)}: a variable whose name looks like a credential's is not filled in, "
        "so the resource would be named after the placeholder, and one that exists would be "
        "planned anew",
        remediation=(
            f"If the value is not a secret, rename the variable ({names}) outside the "
            "password/secret/token/key family, in the contract and where it is set.",
            "Or write the name or the location in the contract itself.",
        ),
    )


def _refuse_credentials_in_sql(found: List[Tuple[str, str]]) -> None:
    if not found:
        return
    names = ", ".join(dict.fromkeys(name for _field, name in found))
    raise UnsupportedBindingError(
        CREDENTIAL_IN_SQL,
        f"{name_the_fields(found)}: a variable whose name looks like a credential's is not filled in, "
        "so the SQL would run with the placeholder in it",
        remediation=(
            f"If the value is not a secret, rename the variable ({names}) outside the "
            "password/secret/token/key family, in the contract and where it is set.",
            "If it is a secret, keep it out of the SQL: let the engine sign in with it, or read "
            "it from the warehouse's own secret store.",
        ),
    )


def _refuse_credentials_in_settings(found: List[Tuple[str, str]]) -> None:
    if not found:
        return
    names = ", ".join(dict.fromkeys(name for _field, name in found))
    raise UnsupportedBindingError(
        CREDENTIAL_IN_A_SETTING,
        f"{name_the_fields(found)}: a variable whose name looks like a credential's is filled in "
        "only for a sign-in",
        remediation=(
            DBT_SECRET_PLACE if ".properties.vars" in found[0][0] else SIGN_IN_PLACES,
            f"If the value is not a secret, rename the variable ({names}) outside the "
            "password/secret/token/key family, in the contract and where it is set.",
        ),
    )
