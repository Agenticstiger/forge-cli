# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether a dbt model's own SQL names the table it builds.

dbt takes ``alias``, ``schema`` and ``database`` (``dataset`` and ``project`` on BigQuery) of a
``config()`` in the SQL before those of ``schema.yml`` and ``dbt_project.yml``, where forge writes
the names of a declared table."""

from __future__ import annotations

from typing import Any, Iterator, List, Mapping, Tuple

from ._model_sql import config_of

PLACE_KEYS = ("alias", "schema", "database", "dataset", "project")


def place_keys(sql: str) -> Tuple[str, ...]:
    """The keys of :data:`PLACE_KEYS` that a ``config()`` in ``sql`` sets. The text is read, not
    run: a ``config()`` that a macro of the project calls, or that has another name, is not seen."""
    return tuple(key for key in config_of(sql) if key in PLACE_KEYS)


def governed_bigquery_refusal(expose: Mapping[str, Any], expose_id: str, sql: str) -> str:
    """Why a model with ``sql`` may not fill the governed BigQuery table of ``expose``, or ``""``.
    The declared name and project may stand in the SQL too. A dataset may not: dbt puts the
    profile's before it."""
    from fluid_build.iac.providers.gcp import bigquery_table_name

    location = (expose.get("binding") or {}).get("location") or {}
    project = location.get("project")
    same = {"alias": bigquery_table_name(expose), "project": project, "database": project}
    settings = config_of(sql)
    keys = [key for key in place_keys(sql) if not same.get(key) or settings[key] != same[key]]
    if not keys:
        return ""
    named = " and ".join(keys)
    return (
        f"exposes[{expose_id}] is the BigQuery table {bigquery_table_name(expose)!r}, which has row "
        f"access policies or policy tags, and the SQL of its dbt model sets {named} in config(). "
        "dbt takes that before the names that forge writes, and would build another table, without "
        "them. Take it out of the SQL: the contract names the table (binding.location)."
    )


def governed_bigquery_models(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """``(expose id, expose)`` for each governed BigQuery table that ``build`` writes. The model
    that fills it is named after the expose (``schema_yml._refuse_unbuilt_governed``)."""
    from fluid_build.iac.providers.gcp import governs_bigquery_table
    from fluid_build.util.contract import build_models_expose, get_expose_id, get_exposes

    for index, expose in enumerate(get_exposes(contract)):
        expose_id = get_expose_id(expose) if isinstance(expose, Mapping) else None
        if (
            isinstance(expose_id, str)
            and governs_bigquery_table(expose, index)
            and build_models_expose(contract, build, expose_id)
        ):
            yield expose_id, expose


def sql_refusals(contract: Mapping[str, Any], build: Mapping[str, Any]) -> List[str]:
    """:func:`governed_bigquery_refusal` for the SQL that stands in the contract: that of an
    embedded build, and that of each stage, whose model is named after its first output."""
    from .models import _model_name, _stage_model_names

    properties = build.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    texts = {str(build.get("id")): str(properties.get("sql") or "")}
    stages = properties.get("stages")
    stages = [s for s in stages if isinstance(s, Mapping)] if isinstance(stages, list) else []
    try:
        names = _stage_model_names(stages)
        for stage in stages:
            own = stage.get("properties")
            sql = own.get("sql") if isinstance(own, Mapping) else None
            texts[_model_name(str(stage.get("name", "unnamed")), names)] = str(sql or "")
    except (TypeError, ValueError):  # names that generate refuses, with words of its own
        return []
    found = (
        governed_bigquery_refusal(expose, expose_id, texts.get(expose_id, ""))
        for expose_id, expose in governed_bigquery_models(contract, build)
    )
    return [message for message in found if message]
