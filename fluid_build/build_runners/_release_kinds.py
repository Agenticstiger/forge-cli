# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds may run from a sealed release.

``fluid apply RELEASE_DIR`` applies from a folder somebody sealed, on a machine that has no
checkout. A build runs there only when everything it reads travels with the release:

* ``embedded-sql-local``: the SQL is inside the contract (``properties.sql``) and runs on the
  local engine;
* ``dbt``: the project is packed in the bundle under ``sources/dbt/<build id>/``.

Every other kind is refused before anything is unpacked or applied: a Python script (read from
the checkout), a Meltano, dlt, Airbyte or DuckDB acquisition, a Debezium or Kafka Connect
connector, a Spark job, a Databricks job or pipeline, a Flink job, SQL for a warehouse, and any
kind added later or that this module does not know. The list is an allow list, so a new kind
is refused until it is listed here.

:func:`build_kind` follows the order ``run_builds_from_args`` dispatches in, with the same
predicates, so a build is named by the runner that would take it.
"""

from __future__ import annotations

from typing import Any, FrozenSet, Iterable, List, Mapping, Optional, Set, Tuple

#: The kinds a release may run. An allow list: a kind that is not here is refused.
RELEASE_SAFE_KINDS: FrozenSet[str] = frozenset({"embedded-sql-local", "dbt"})

#: What a dbt build is named when the bundle packs no project for it.
UNPACKED_DBT = "dbt (the bundle packs no project for it)"


def build_kind(build: Any) -> str:
    """The kind of runner ``run_builds_from_args`` sends ``build`` to.

    ``unknown`` for anything that is not a mapping, and for a build whose ``engine`` is not text
    (the predicates below read it as text). The kinds: ``lakeflow``, ``databricks-job``,
    ``external``, ``continuous``, ``acquisition``, ``spark``, ``embedded-sql-local``,
    ``embedded-sql-<platform>``, ``dbt`` and ``python`` (the script runner, which also takes
    every build nothing else claims)."""
    if not isinstance(build, Mapping) or not isinstance(build.get("engine", ""), (str, type(None))):
        return "unknown"
    from fluid_build.build_runners import base
    from fluid_build.util.contract import (
        is_databricks_job_build,
        is_externally_run_build,
        is_lakeflow_build,
        is_spark_job_build,
    )

    plain = dict(build)
    if is_lakeflow_build(plain):
        return "lakeflow"
    if is_databricks_job_build(plain):
        return "databricks-job"
    if is_externally_run_build(plain):
        return "external"
    if base._runs_outside_forge_continuously(plain):
        return "continuous"
    if base.is_acquisition_build(plain):
        return "acquisition"
    if is_spark_job_build(plain):
        return "spark"
    if base.is_embedded_sql_build(plain):
        platform = base.embedded_sql_platform(plain)
        return (
            "embedded-sql-local"
            if platform in base.LOCAL_SQL_PLATFORMS
            else (f"embedded-sql-{platform}")
        )
    if base.is_dbt_build(plain):
        return "dbt"
    if base._spark_without_runner(plain):
        return "spark"
    return "python"


def refused_builds(
    contract: Mapping[str, Any], *, packed_dbt: Optional[Iterable[str]]
) -> List[Tuple[str, str]]:
    """``[(build id, kind)]`` of the builds of ``contract`` that may not run from a release.

    ``packed_dbt`` is the ids of the builds whose dbt project the bundle packs: a dbt build
    without one is refused too (``None``: the bundle has not been read yet, so that is not
    asked). A contract with no builds has nothing to refuse; a ``builds``
    field that is not a list is refused."""
    builds = contract.get("builds")
    if builds is None:
        return []
    if not isinstance(builds, list):
        return [("builds", "unknown")]
    packed: Optional[Set[str]] = None if packed_dbt is None else set(packed_dbt)
    refused: List[Tuple[str, str]] = []
    for index, build in enumerate(builds):
        kind = build_kind(build)
        if kind not in RELEASE_SAFE_KINDS:
            refused.append((_name(build, index), _shown_kind(build, kind)))
        elif kind == "dbt" and packed is not None and _name(build, index) not in packed:
            refused.append((_name(build, index), UNPACKED_DBT))
    return refused


#: Characters of a build's engine a refusal shows: a contract can name anything.
_SHOWN_ENGINE_CHARS = 80


def _shown_kind(build: Any, kind: str) -> str:
    """``kind`` as a refusal names it. ``python`` is also what a build no runner claims is
    sent to, so a build that names an engine of its own says which: the engine as written
    (cut at 80 characters, escaped)."""
    engine = build.get("engine") if isinstance(build, Mapping) else None
    if kind != "python" or not isinstance(engine, str) or engine.strip().lower() in ("", "python"):
        return kind
    return f"{kind} (engine {engine[:_SHOWN_ENGINE_CHARS]!r})"


def _name(build: Any, index: int) -> str:
    build_id = build.get("id") if isinstance(build, Mapping) else None
    return build_id if isinstance(build_id, str) and build_id else f"builds[{index}]"
