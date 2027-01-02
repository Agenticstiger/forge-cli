# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/local/planner.py
"""Planning engine for the FLUID local provider.

Converts FLUID contracts into executable local actions in dependency
order:

1. ``load_data`` — import upstreams into DuckDB.
2. ``execute_sql`` — run build transformations.
3. ``materialize`` — write ``exposes[]`` outputs.
4. ``validate_schema`` — confirm schemas match contract expectations.

Local does NOT use the cloud 6-phase scaffold (no IAM, no
infrastructure provisioning, no replace-snapshots) so it doesn't
subclass :class:`BasePlanner` — the local flow is file-based and
runs in-memory.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build._errors import spell
from fluid_build.providers._sql_safety import validate_ident

# SDK contract helper (optional)
try:
    from fluid_provider_sdk import ContractHelper as _ContractHelper

    _HAS_SDK_CONTRACT = True
except ImportError:
    _HAS_SDK_CONTRACT = False

from fluid_build._errors import FluidUserError, doc_url
from fluid_build.data_profile import is_profile
from fluid_build.observability.secret_redactor import redact_secret_text
from fluid_build.providers.local.iceberg_publish import (
    PUBLISH_OP,
    IcebergPublishError,
    Problem,
    landing_file,
    landing_path_problem,
    local_refusals,
    publish_target,
    publish_variables,
    run_identity,
)
from fluid_build.util.binding_paths import (
    asks_local_provider_for_iceberg,
    local_iceberg_why_and_fix,
)
from fluid_build.util.build_dependencies import BuildGraph, build_graph
from fluid_build.util.contract import (
    BuildOutputsError,
    build_output_exposes,
    builds_writing_expose,
    code_language_refusal,
    declares_external_producer,
    get_build_engine,
    get_builds,
    get_consumes,
    get_expose_id,
    get_expose_location,
    get_exposes,
    get_primary_build,
    is_databricks_job_build,
    is_externally_run_build,
    is_multi_stage_build,
    is_spark_job_build,
    runtime_platform,
)
from fluid_build.util.contract import declares_sql as _declares_sql
from fluid_build.util.location_scheme import has_scheme, url_scheme


@dataclass
class LocalPlanError(FluidUserError):
    """The local engine will not run a plan it cannot back with data.

    ``code`` is the named event: ``local_plan_invalid`` (``validate_plan`` found
    problems) or ``build_has_no_sql`` (a build the local engine must run has no
    SQL). Both used to end in a placeholder file (``id,value / 1,materialized``,
    ``SELECT 1 AS demo_col``) and "Data product deployed successfully".
    ``local_iceberg_unsupported`` is an expose bound to platform local with an
    Iceberg format that cannot be published: the engine would write a plain file
    and no table. ``local_object_store_unsupported`` is a file this provider would
    write to a location that is a URL (:func:`url_file_writes`), and
    ``local_target_exists`` a file that ``--mode create-only`` would overwrite.
    ``build_language_unsupported`` is a build whose ``properties.language`` says that its
    ``properties.sql`` is code (:func:`code_language_refusal`).

    The stages of a ``pattern: multi-stage`` build add ``build_stage_cycle``,
    ``build_stage_unknown_dependency``, ``build_stage_has_no_sql``,
    ``build_stage_unsupported`` and ``build_stage_unsafe_name``
    (:func:`ordered_stages`).
    """

    code: str = "local_plan_invalid"


# ───────────────────── multi-stage builds ─────────────────────
#
# A ``pattern: multi-stage`` build keeps its SQL in ``properties.stages[]``, each
# stage ``{name, outputs, dependsOn, properties: {sql}}``: the same fields the dbt
# and sql engines read (``engines/_stages.py``). The local engine runs the stages
# in ``dependsOn`` order in one session and keeps each as a DuckDB table under
# its ``outputs`` names, because a stage's SQL refers to an earlier stage by its
# OUTPUT name (``FROM customer_base``), never by the stage's own name. A stage
# that names no output is kept under its stage name, with every character that is
# no letter, digit or ``_`` mapped to ``_`` (and a ``_`` in front when that would
# start with a digit).

#: The keys a stage may carry (schema ``multiStagePattern.stages[]``).
_STAGE_KEYS = frozenset({"name", "pattern", "properties", "dependsOn", "outputs", "tags", "labels"})
#: ``properties.language`` values that are DuckDB SQL.
_SQL_LANGUAGES = frozenset({"sql", "duckdb", "duckdb_sql", "duckdb-sql"})


@dataclass(frozen=True)
class Stage:
    """One stage the local engine runs: ``sql`` creates ``tables[0]``; every other
    table is a copy of it."""

    name: str
    sql: str
    tables: Tuple[str, ...]
    depends_on: Tuple[str, ...]


def _stage_error(code: str, build_id: str, what: str, why: str, fix: str, **extras: Any):
    return LocalPlanError(
        code=code,
        what=what,
        why=why,
        fix=fix,
        doc=doc_url(),
        extras={"buildId": build_id, **extras},
    )


def _default_stage_table(name: str) -> str:
    table = re.sub(r"[^0-9A-Za-z_]", "_", name)
    return table if re.match(r"[A-Za-z_]", table) else f"_{table}"


def _parse_stage(build_id: str, idx: int, raw: Any) -> Stage:
    """One stage, or the named refusal for a shape the local engine cannot run."""

    def unsupported(what: str, why: str, fix: str) -> LocalPlanError:
        return _stage_error("build_stage_unsupported", build_id, what, why, fix, stage=idx)

    if not isinstance(raw, Mapping):
        raise unsupported(
            f"build {build_id!r} stage {idx} is not a mapping",
            "A stage is {name, outputs, dependsOn, properties: {sql}}.",
            "Write each stage as a mapping.",
        )
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise unsupported(
            f"build {build_id!r} stage {idx} has no name",
            "dependsOn and the stage's table name refer to a stage by its name.",
            "Give the stage a name.",
        )
    where = f"build {build_id!r} stage {name!r}"
    unknown = sorted(str(k) for k in raw if k not in _STAGE_KEYS)
    if unknown:
        raise unsupported(
            f"{where} carries {', '.join(unknown)}",
            "The local engine runs a stage's properties.sql; it does not know these keys.",
            "Remove them, or run the build with the engine that owns them.",
        )
    props = raw.get("properties")
    if props is None:
        props = {}
    if not isinstance(props, Mapping):
        raise unsupported(
            f"{where} has properties that are not a mapping", "properties holds sql.", "Fix it."
        )
    language = props.get("language")
    if language is not None and str(language).strip().lower() not in _SQL_LANGUAGES:
        raise unsupported(
            f"{where} has properties.language {language!r}",
            "The local engine runs SQL on DuckDB only.",
            "Run this build with the engine for that language.",
        )
    if props.get("parameters"):
        raise unsupported(
            f"{where} declares properties.parameters",
            "A stage's inputs are not bound by the local engine: it binds the build's own "
            "properties.parameters.inputs.",
            "Move the inputs to the build's properties.parameters.inputs, or read the files "
            "in the stage's SQL.",
        )
    sql = props.get("sql")
    if sql is not None and not isinstance(sql, str):
        raise unsupported(
            f"{where} has a properties.sql that is not text",
            "The local engine runs the SQL string as written.",
            "Write the SQL inline.",
        )
    if not (sql or "").strip():
        other = sorted(
            str(k) for k, v in props.items() if k != "sql" and v not in (None, "", [], {})
        )
        if other:
            raise unsupported(
                f"{where} has no properties.sql, only {', '.join(other)}",
                "The local engine runs inline SQL; it does not read these.",
                "Write the stage's SQL in properties.sql.",
            )
        raise _stage_error(
            "build_stage_has_no_sql",
            build_id,
            f"{where} has no SQL",
            "A stage with no SQL has nothing to run, and a placeholder table would let the "
            "stages after it run against a dummy relation.",
            "Give the stage a properties.sql, or remove it.",
            stage=name,
        )
    outputs = raw.get("outputs")
    if outputs is None:
        outputs = []
    if not isinstance(outputs, list) or not all(isinstance(o, str) and o for o in outputs):
        raise unsupported(
            f"{where} has outputs that are not a list of names",
            "outputs lists the names the stage's result is kept under.",
            "Write outputs as a list of names.",
        )
    tables = tuple(dict.fromkeys(outputs)) or (_default_stage_table(name),)
    for table in tables:
        try:
            validate_ident(table)
        except ValueError:
            raise _stage_error(
                "build_stage_unsafe_name",
                build_id,
                f"{where} names the output {table!r}, which is no safe SQL identifier",
                "Later stages refer to an output by this name, so it is used as written: "
                "letters, digits and '_', not starting with a digit.",
                "Rename the output.",
                stage=name,
                output=table,
            ) from None
    depends = raw.get("dependsOn")
    if depends is None:
        depends = []
    if not isinstance(depends, list) or not all(isinstance(d, str) for d in depends):
        raise unsupported(
            f"{where} has dependsOn that is not a list of stage names",
            "dependsOn orders the stages.",
            "Write dependsOn as a list of stage names.",
        )
    return Stage(name=name, sql=sql, tables=tables, depends_on=tuple(dict.fromkeys(depends)))


def ordered_stages(build: Mapping[str, Any]) -> List[Stage]:
    """The stages of a multi-stage build in ``dependsOn`` order.

    ``graphlib.TopologicalSorter`` orders them; of the stages ready at one point
    the one listed first goes first, so stages that are independent keep the
    order they are listed in. Raises :class:`LocalPlanError`: ``build_stage_cycle``,
    ``build_stage_unknown_dependency``, ``build_stage_has_no_sql``,
    ``build_stage_unsupported`` or ``build_stage_unsafe_name``. Nothing is
    written before this returns.
    """
    import graphlib  # stdlib; kept off the ``fluid --help`` import path

    build_id = str(build.get("id") or "?")
    props = build.get("properties") or {}
    raw = props.get("stages")
    if str(props.get("sql") or "").strip():
        raise _stage_error(
            "build_stage_unsupported",
            build_id,
            f"build {build_id!r} has both properties.sql and properties.stages",
            "Which of the two the local engine should run is a guess.",
            "Keep the stages, or the SQL.",
        )
    if not isinstance(raw, list):
        raise _stage_error(
            "build_stage_unsupported",
            build_id,
            f"build {build_id!r} has properties.stages that is not a list",
            "stages is a list of {name, outputs, dependsOn, properties}.",
            "Write stages as a list.",
        )
    parsed = [_parse_stage(build_id, i, item) for i, item in enumerate(raw)]
    by_name: Dict[str, Stage] = {}
    for stage in parsed:
        if stage.name in by_name:
            raise _stage_error(
                "build_stage_unsupported",
                build_id,
                f"build {build_id!r} has two stages named {stage.name!r}",
                "dependsOn refers to a stage by its name.",
                "Rename one of them.",
                stage=stage.name,
            )
        by_name[stage.name] = stage
    writer: Dict[str, str] = {}
    for stage in parsed:
        for table in stage.tables:
            other = writer.setdefault(table.lower(), stage.name)
            if other != stage.name:  # DuckDB identifiers are case-insensitive
                raise _stage_error(
                    "build_stage_unsupported",
                    build_id,
                    f"stages {other!r} and {stage.name!r} both write the table {table!r}",
                    "The second would replace the first's rows.",
                    "Give one of them another output name.",
                    table=table,
                )
        for dep in stage.depends_on:
            if dep not in by_name:
                raise _stage_error(
                    "build_stage_unknown_dependency",
                    build_id,
                    f"stage {stage.name!r} of build {build_id!r} depends on {dep!r}, "
                    "which is no stage",
                    "dependsOn names stages, not their outputs. The stages are "
                    f"{', '.join(repr(n) for n in by_name)}.",
                    "Name an existing stage in dependsOn, or add the stage.",
                    stage=stage.name,
                    dependsOn=dep,
                )
    position = {stage.name: i for i, stage in enumerate(parsed)}
    sorter = graphlib.TopologicalSorter({s.name: list(s.depends_on) for s in parsed})
    try:
        sorter.prepare()
    except graphlib.CycleError as exc:
        cycle = [str(n) for n in exc.args[1]]
        raise _stage_error(
            "build_stage_cycle",
            build_id,
            f"the stages of build {build_id!r} depend on each other in a cycle: "
            f"{' -> '.join(cycle)}",
            "No stage of a cycle can run first.",
            "Remove one dependsOn edge of the cycle.",
            cycle=cycle,
        ) from None
    ordered: List[Stage] = []
    ready: List[str] = []
    while sorter.is_active():
        ready.extend(sorter.get_ready())
        ready.sort(key=position.__getitem__)
        name = ready.pop(0)
        ordered.append(by_name[name])
        sorter.done(name)
    return ordered


def _result_table(build_id: Any) -> str:
    """The DuckDB table a build's result is kept in: ``result_<build id>``.

    A build id is a contract identifier (``hello-transformation`` is one), and
    ``-`` is not a SQL identifier character: the table could not be created
    (``validate_ident``), the failure was swallowed, and the expose was written
    as a placeholder. Every other character is mapped to ``_`` too.
    """
    return "result_" + re.sub(r"[^0-9A-Za-z_]", "_", str(build_id))


def plan_actions(
    contract: Dict[str, Any],
    project: Optional[str] = None,
    region: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
    *,
    mode: Optional[str] = None,
    identity_contract: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Generate local execution plan from FLUID contract.

    Returns list of actions in dependency order:
    1. load_data - Import consumes[] files into DuckDB
    2. execute_sql - Run build transformations
    3. materialize - Write exposes[] outputs
    4. validate_schema - Check schemas match expectations

    Then one iceberg_publish per Iceberg expose, which replaces the rows of its
    table with the Parquet file the materialize action wrote.

    The optional ``mode`` argument carries the apply-time mode
    (``replace`` / ``replace-and-build``). When destructive, SQL build
    actions are stamped with ``mode="replace"`` so the executor can
    pre-truncate the target before running the transform. The default
    additive behavior (incremental append) is preserved when mode is
    None or ``amend``.

    Args:
        contract: FLUID contract (0.7.x format)
        project: Project ID (for consistency with cloud providers)
        region: Region (for consistency with cloud providers)
        logger: Optional logger instance
        mode: apply-time mode for destructive-vs-additive routing
        identity_contract: the contract as written, hashed into a publish's
            identity (``contract`` may carry anchored paths); default ``contract``

    Returns:
        List of action dictionaries ready for apply()
    """
    log = logger or logging.getLogger(__name__)
    is_destructive = (mode or "").lower() in ("replace", "replace-and-build")
    is_create_only = (mode or "").lower() == "create-only"

    actions = []
    dependencies: Dict[str, Set[str]] = {}  # resource_id -> {dependency_ids}

    # ── Use ContractHelper when SDK is available ──────────────────
    if _HAS_SDK_CONTRACT:
        ch = _ContractHelper(contract)
        contract_id = ch.id or "unknown"
    else:
        ch = None
        contract_id = contract.get("id", "unknown")
    log.info(f"Planning local actions for contract: {contract_id}")

    # An Iceberg table lives in a catalog. One the writer cannot publish is refused before
    # planning: the materialize below would put a plain file where the contract names a table.
    refused = local_iceberg_refused(contract)
    if refused:
        raise local_iceberg_plan_error(refused)
    publishable = {str(get_expose_id(e)): (e, b) for _, e, b in _local_iceberg_writes(contract)}
    # A masking rule no check of the written file can show is refused before planning.
    masking_refused = local_masking_refused(contract)
    if masking_refused:
        raise local_masking_plan_error(masking_refused)

    # ==================== 1. Load Data Actions ====================
    # Import all consumes[] files into DuckDB tables

    if ch is not None:
        consume_specs = ch.consumes()
    else:
        consume_specs = None
    consumes = get_consumes(contract) if consume_specs is None else None
    loaded_tables: Set[str] = set()

    # Iterate over typed specs when available, else raw dicts
    _consume_iter: list = []
    if consume_specs is not None:
        for cs in consume_specs:
            _consume_iter.append(
                {
                    "_id": cs.id or f"consume_{len(actions)}",
                    "_path": cs.path,
                    "_format": cs.format,
                    "_schema": cs.schema_raw,
                    "_options": cs.raw.get("options", {}),
                }
            )
    else:
        for consume in consumes or []:
            cid = consume.get("id") or consume.get("name") or f"consume_{len(actions)}"
            path = (
                consume.get("path") or consume.get("location", {}).get("path")
                if isinstance(consume.get("location"), dict)
                else consume.get("path")
            )
            _consume_iter.append(
                {
                    "_id": cid,
                    "_path": path,
                    "_format": consume.get("format"),
                    "_schema": consume.get("schema"),
                    "_options": consume.get("options", {}),
                }
            )

    for _ci in _consume_iter:
        consume_id = _ci["_id"]

        path = _ci["_path"]

        if not path:
            log.warning(f"Consume {consume_id} missing path, skipping")
            continue

        # Infer format from path extension or explicit format field
        fmt = _infer_format(path, _ci["_format"])

        # Get optional schema
        schema = _ci["_schema"]

        actions.append(
            {
                "op": "load_data",
                "resource_type": "table",
                "resource_id": consume_id,
                "table_name": consume_id,
                "depends_on": [],
                "payload": {
                    "path": path,
                    "table_name": consume_id,
                    "format": fmt,
                    "schema": schema,
                    "options": _ci["_options"],
                },
            }
        )

        loaded_tables.add(consume_id)
        dependencies[consume_id] = set()  # No dependencies for data loads

    # ==================== 2. Execute SQL Actions ====================
    # Run all build transformations

    builds = get_builds(contract)
    # Actions are keyed by resource_id, and a build's action shares the keyspace with
    # the exposes' (materialize) and the loaded inputs' (load_data): a build with the
    # same id as the expose it writes would overwrite that action and depend on itself.
    expose_ids = {str(get_expose_id(e)) for e in get_exposes(contract) if isinstance(e, dict)}
    written_by: Dict[str, str] = {}  # exposeId -> the table of the last build that names it
    table_owner: Dict[str, str] = {}  # result table -> the build id that keeps it
    explicit_ids: Set[str] = set()  # exposes a build names in its own builds[].outputs
    stage_tables: Set[str] = set()  # tables of stages: never an expose's table by name alone

    # A build runs after the builds it waits for (``builds[].dependencies``); beside that
    # the order of the contract stays.
    graph = build_graph(builds)
    planned_from: Dict[int, int] = {}  # position of a build -> where its actions begin
    for build_idx in graph.order:
        build = builds[build_idx]
        if not build:
            continue

        build_id = build.get("id") or f"build_{build_idx}"
        planned_from[build_idx] = len(actions)

        # Acquisition builds (``pattern: acquisition`` + an engine like
        # duckdb / dlt / airbyte / meltano / kafka-connect / debezium)
        # are materialised by the engine-specific runners under
        # ``build_runners/<engine>/`` — they don't go through the local
        # provider's SQL planner. Skip them silently here so the local
        # planner doesn't emit ``has no SQL, skipping`` noise on every
        # SDP apply. The legacy warn-and-skip was both confusing
        # (suggesting a bug in the contract) and misleading (the
        # build runner had already handled it upstream).
        engine = (build.get("engine") or "").strip().lower()
        if _is_acquisition_build(build):
            log.debug(
                "local planner: skipping acquisition build '%s' (engine=%s) "
                "— handled by build_runners/<engine>/, not the SQL planner",
                build_id,
                engine,
            )
            continue

        if is_externally_run_build(build):  # Flink SQL runs outside forge-cli
            log.debug(
                "local planner: build '%s' (engine=%s) runs outside forge-cli", build_id, engine
            )
            continue

        if is_spark_job_build(build):  # its SQL is Spark's, run by forge's Spark runner
            log.debug("local planner: build '%s' runs on forge's Spark runner", build_id)
            continue

        refused = _code_language_error(build)
        if refused is not None:
            raise refused

        # A multi-stage build keeps its SQL in its stages (ordered, or refused, here:
        # before any action of this build is planned).
        stages = validate_stage_build(contract, build) if is_multi_stage_build(build) else None

        # Extract SQL from various formats
        sql_text = None if stages else _extract_sql(build, contract, log)

        if not stages and not sql_text:
            log.warning(f"Build {build_id} has no SQL, skipping")
            continue

        # Determine input tables (from consumes or explicit inputs)
        input_tables = _extract_input_tables(build, contract, loaded_tables)

        # Generate load_data actions for build inputs that have file paths
        # and aren't already loaded (e.g. from properties.parameters.inputs)
        props = build.get("properties") or {}
        params = props.get("parameters") or {}
        param_inputs = params.get("inputs") or []

        input_specs = []  # Full specs with path/format for the executor
        for inp in param_inputs:
            if isinstance(inp, dict):
                name = inp.get("name") or inp.get("id")
                path = inp.get("path")
                if name and path and name not in loaded_tables:
                    fmt = _infer_format(path, inp.get("format"))
                    actions.append(
                        {
                            "op": "load_data",
                            "resource_type": "table",
                            "resource_id": name,
                            "table_name": name,
                            "depends_on": [],
                            "payload": {
                                "path": path,
                                "table_name": name,
                                "format": fmt,
                                "schema": inp.get("schema"),
                                "options": inp.get("options", {}),
                            },
                        }
                    )
                    loaded_tables.add(name)
                    dependencies[name] = set()
                # Build input spec for executor
                if name and path:
                    input_specs.append(
                        {"table": name, "path": path, "format": inp.get("format", "csv")}
                    )
                elif name:
                    input_specs.append(name)

        # The exposes this build lands (builds[].outputs). Resolved before anything
        # runs, so an unknown output id, or a build that names none beside several
        # exposes, refuses the plan instead of landing one build's rows in
        # another's file.
        landed = build_output_exposes(contract, build)
        explicit_outputs = isinstance(build.get("outputs"), list) and bool(build["outputs"])

        if stages:
            stage_actions = _plan_stage_actions(
                stages,
                build_id=build_id,
                is_destructive=is_destructive,
                input_tables=input_tables,
                input_specs=input_specs if input_specs else sorted(_explicit_input_names(build)),
                taken={*expose_ids, *loaded_tables, *(a.get("resource_id") for a in actions)},
                loaded_tables=loaded_tables,
                table_owner=table_owner,
                actions=actions,
                dependencies=dependencies,
            )
            stage_tables.update(t for stage in stages for t in stage.tables)
            produced = {t for stage in stages for t in stage.tables}
            for expose in landed:  # an expose lands from the stage output it is named by
                eid = str(get_expose_id(expose))
                if eid not in produced:
                    continue
                # An explicit builds[].outputs mapping beats a stage-derived one, whatever
                # the build order; a later explicit one still overrides an earlier one.
                if explicit_outputs:
                    explicit_ids.add(eid)
                elif eid in explicit_ids:
                    continue
                written_by[eid] = eid
            log.debug(
                "local planner: build '%s' planned %d stage action(s)", build_id, stage_actions
            )
            continue

        # Determine output table name (temp table for intermediate results)
        output_table = build.get("output_table") or _result_table(build_id)
        # DuckDB identifiers are case-insensitive: ``result_Load`` and ``result_load`` are
        # one table.
        if table_owner.setdefault(output_table.lower(), build_id) != build_id:
            raise BuildOutputsError(
                code="build_ids_collide",
                what=(
                    f"builds {table_owner[output_table.lower()]!r} and {build_id!r} both keep their "
                    f"result in the table {output_table!r}"
                ),
                why=(
                    "A build id is written into a table name with every character that is "
                    "not a letter, digit or underscore mapped to '_', so two ids that differ "
                    "only in those characters share one table, and the second would replace "
                    "the first's rows."
                ),
                fix="Rename one build id, or set output_table on one of the builds.",
                doc=doc_url(),
                extras={"table": output_table},
            )

        build_rid = (
            f"{build_id}__build"
            if (build_id in expose_ids or build_id in loaded_tables)
            else build_id
        )
        actions.append(
            {
                "op": "execute_sql",
                "resource_type": "transformation",
                "resource_id": build_rid,
                "table_name": output_table,
                "depends_on": list(input_tables),
                # ``mode`` is read by the executor — when "replace",
                # the transform pre-truncates ``output_table`` before
                # running the SQL so additive INSERTs from prior runs
                # don't bleed through. None / "amend" keeps the legacy
                # additive behavior.
                "mode": "replace" if is_destructive else "amend",
                "payload": {
                    "sql": sql_text,
                    # What the build declares, as files to register. The implicit
                    # "after every loaded table" dependency orders the actions
                    # (depends_on) and is no input: it used to be listed here, and
                    # a second build then failed on "Input file not found:
                    # result_<first build>".
                    "inputs": input_specs if input_specs else sorted(_explicit_input_names(build)),
                    "output_table": output_table,
                },
            }
        )

        # This transformation's output can be consumed by others
        loaded_tables.add(output_table)
        dependencies[build_rid] = input_tables
        for expose in landed:  # the last build to name an expose lands it
            written_by[str(get_expose_id(expose))] = output_table
            if explicit_outputs:
                explicit_ids.add(str(get_expose_id(expose)))

    # ==================== 3. Materialize Actions ====================
    # Write results to exposes[] paths
    first_file = len(actions)

    if ch is not None:
        expose_specs = ch.exposes()
    else:
        expose_specs = None
    raw_exposes = get_exposes(contract) if expose_specs is None else None

    # Build a unified iteration list
    _expose_iter: list = []
    if expose_specs is not None:
        for es in expose_specs:
            _expose_iter.append(
                {
                    "_id": es.id,
                    "_path": es.path,
                    "_format": es.format,
                    "_schema": [c.raw for c in es.columns] if es.columns else None,
                    "_raw": es.raw,
                }
            )
    else:
        for expose in raw_exposes or []:
            eid = get_expose_id(expose)
            location = get_expose_location(expose)
            out_p = None
            if isinstance(location, dict):
                out_p = location.get("path")
            elif isinstance(location, str):
                out_p = location
            # Also check binding.location.path (common 0.7.1 pattern)
            if not out_p:
                out_p = expose.get("binding", {}).get("location", {}).get("path")
            _expose_iter.append(
                {
                    "_id": eid,
                    "_path": out_p,
                    "_format": expose.get("format"),
                    "_schema": expose.get("schema"),
                    "_raw": expose,
                }
            )

    for _ei in _expose_iter:
        expose_id = _ei["_id"]
        out_path = _ei["_path"]
        # Read from the contract too: an SDK-built ``_raw`` is not always the expose's own dict.
        if declares_external_producer(_ei["_raw"]) or any(
            declares_external_producer(e) and get_expose_id(e) == expose_id
            for e in get_exposes(contract)
        ):
            # Something outside forge-cli writes its records: no file, no placeholder path.
            log.info(
                "local planner: expose '%s' declares an external producer; nothing to land",
                expose_id,
            )
            continue
        if _produced_outside_forge(expose_id, builds, log):
            continue
        if is_profile(_ei["_raw"]):
            # Its states are JSON documents a profile run writes; a build lands no rows here.
            log.info(
                "local planner: expose '%s' is a data_profile, written by a profile run; "
                "nothing to land",
                expose_id,
            )
            continue

        # Determine source table (from last build or explicit)
        source_table = _determine_source_table(
            _ei["_raw"] if isinstance(_ei.get("_raw"), dict) else {},
            builds,
            loaded_tables - stage_tables,
            log,
            written_by=written_by,
            expose_id=expose_id,
        )
        landed_by = [] if source_table else _landed_by_runner(expose_id, builds)
        if not source_table and not landed_by and not any(isinstance(b, dict) for b in builds):
            # A contract with no builds writes nothing: apply has nothing to land for this
            # expose (removing the builds is how a Spark stream is stopped). It used to get
            # a placeholder file; with builds present, an expose none of them writes is
            # refused by validate_plan instead.
            log.warning(f"Expose {expose_id} has no build to write it; nothing to land")
            continue

        if not out_path:
            # Generate default path
            out_path = f"runtime/out/{expose_id}.csv"
            log.warning(f"Expose output missing path, using default: {out_path}")

        # Infer format
        fmt = _infer_format(out_path, _ei["_format"])
        if str(expose_id) in publishable:  # the file the writer publishes
            out_path = landing_file(publishable[str(expose_id)][0])
            fmt = "parquet"

        declared_masking = _declared_masking(_ei["_raw"]) if source_table else None
        # An expose named like an input table (or a consumed port) is a copy of that table:
        # its action gets its own resource id, or it would replace the table's load in the
        # plan and wait for itself.
        action_id = _expose_action_id(expose_id, actions)
        actions.append(
            {
                "op": "materialize",
                "resource_type": "file",
                "resource_id": action_id,
                "depends_on": [source_table] if source_table else [],
                "payload": {
                    "path": out_path,
                    **_expose_id_payload(expose_id, action_id),
                    "format": fmt,
                    "source_table": source_table,
                    "schema": _ei["_schema"],
                    # What the apply checks of the file this action writes, carried so the
                    # check needs neither the contract nor a path derived from the binding.
                    **({"masking": declared_masking} if declared_masking else {}),
                    # No table backs it, as its builds' runners land it: validate_plan
                    # asks for none. Never set beside a source_table.
                    **({"landed_by": landed_by} if landed_by else {}),
                    # Refused before the first action when the file exists. The file an
                    # Iceberg expose passes through is no target: its publish asks the table.
                    **(
                        {"create_only": True}
                        if is_create_only and str(expose_id) not in publishable
                        else {}
                    ),
                },
            }
        )

        # Track dependency
        if source_table:
            dependencies[action_id] = {source_table}
        else:
            dependencies[action_id] = set()

    # ==================== 4. Topological Sort ====================
    # Order actions by dependencies
    # Build a mapping from output table names to resource_ids so that
    # dependencies like "result_clean_customers" resolve to the resource_id
    # "clean_customers" that produces that table.
    table_to_resource: Dict[str, str] = {}
    # A resource_id maps to itself (some actions depend on resource_ids directly), but a
    # table name maps to the action that PRODUCES it, and wins: a stage's table can be
    # named like the expose it lands (``customer_360_master``), and the expose's own
    # action must not become its own dependency.
    for action in actions:
        if action.get("resource_id"):
            table_to_resource[action["resource_id"]] = action["resource_id"]
    for action in actions:
        if action.get("resource_id") and action.get("table_name"):
            table_to_resource[action["table_name"]] = action["resource_id"]

    # Normalize dependencies to use resource_ids
    normalized_deps: Dict[str, Set[str]] = {}
    for res_id, deps in dependencies.items():
        normalized_deps[res_id] = {table_to_resource.get(d, d) for d in deps}

    if graph.waits:
        _keep_waiting_builds_apart(
            graph, builds, planned_from, first_file, actions, normalized_deps, log
        )

    sorted_actions = _topological_sort(actions, normalized_deps, log)

    # After everything that writes a file: each publish reads one of them.
    landed_files = {
        str(a["payload"].get("expose_id") or a["resource_id"]): a["payload"]["path"]
        for a in sorted_actions
        if a.get("op") == "materialize"
    }
    landed_by_action = {
        str(a["payload"].get("expose_id") or a["resource_id"]): a["resource_id"]
        for a in sorted_actions
        if a.get("op") == "materialize"
    }
    for expose_id, (expose, build) in publishable.items():
        if expose_id in landed_files:
            sorted_actions.append(
                publish_action(
                    expose,
                    landed_files[expose_id],
                    contract=identity_contract if identity_contract is not None else contract,
                    build=build,
                    create_only=is_create_only,
                    after=landed_by_action[expose_id],
                )
            )

    log.info(f"Generated {len(sorted_actions)} actions for contract {contract_id}")

    return sorted_actions


def _keep_waiting_builds_apart(
    graph: BuildGraph,
    builds: List[Dict[str, Any]],
    planned_from: Mapping[int, int],
    first_file: int,
    actions: List[Dict[str, Any]],
    after: Dict[str, Set[str]],
    log: logging.Logger,
) -> None:
    """In a contract whose builds wait for others: a build runs after the files of the builds it
    waits for are written, because it may read one of them, and each action says which build it
    is of and which builds have to succeed before it.

    ``planned_from`` is where the actions of each build begin in ``actions``, ``first_file`` where
    those that write a file do; ``after`` is what :func:`_topological_sort` orders by."""
    names = {p: str(b.get("id") or f"build_{p}") for p, b in enumerate(builds) if b}
    of_build: Dict[int, List[Dict[str, Any]]] = {p: [] for p in names}
    starts = sorted(planned_from.items(), key=lambda item: item[1])
    ends = [start for _p, start in starts[1:]] + [first_file]
    makes: Dict[str, int] = {}  # table -> position of the build that makes it
    for (position, start), end in zip(starts, ends, strict=True):
        for action in actions[start:end]:
            of_build[position].append(action)
            if action["op"] == "execute_sql":
                makes[str(action["payload"].get("output_table")).lower()] = position
    for action in actions[first_file:]:
        made_by = makes.get(str(action["payload"].get("source_table")).lower())
        if made_by is not None:
            of_build[made_by].append(action)
    for position, upstream in graph.waits.items():
        not_here = [names[p] for p in upstream if not of_build[p]]
        if of_build[position] and not_here:
            log.warning(
                "Build %s waits for %s, which this apply does not run: it reads what is there from "
                "an earlier run. --mode amend-and-build runs both.",
                names[position],
                ", ".join(not_here),
            )
        earlier = {str(action["resource_id"]) for p in upstream for action in of_build[p]}
        for action in of_build[position]:
            if action["op"] != "materialize":
                after.setdefault(str(action["resource_id"]), set()).update(earlier)
    for position, own in of_build.items():
        for action in own:
            action["payload"]["of_build"] = names[position]
            if graph.needs.get(position):
                action["payload"]["waits_for"] = list(graph.needs[position])


def _stage_input_names(build: Mapping[str, Any]) -> Set[str]:
    """The relations ``properties.parameters.inputs`` binds as views before a stage runs."""
    names = set(_explicit_input_names(build))
    props = build.get("properties")
    params = props.get("parameters") if isinstance(props, Mapping) else None
    inputs = params.get("inputs") if isinstance(params, Mapping) else None
    for inp in inputs if isinstance(inputs, list) else []:
        if isinstance(inp, dict) and inp.get("path") and not (inp.get("name") or inp.get("id")):
            names.add(re.sub(r"[^A-Za-z0-9_]+", "_", Path(str(inp["path"])).stem) or "t")
    return names


def validate_stage_build(
    contract: Mapping[str, Any], build: Mapping[str, Any], *, whole_contract: bool = True
) -> List[Stage]:
    """The stages of a multi-stage build, ordered, after every check that needs no data.

    One place for the contract-file route, the amend-and-build route and the
    pre-run gate, so all refuse the same builds before anything is written:
    :func:`ordered_stages`'s refusals; a stage output equal to a declared input's name
    (the inputs are re-registered as views before each stage, so the stage after it
    would fail once the first had landed); a named expose no stage produces
    (``local_plan_invalid``); and a build that lands no expose while the contract
    declares some (``build_stage_lands_nothing``).
    """
    stages = ordered_stages(build)
    build_id = str(build.get("id") or "?")
    inputs = {n.lower() for n in _stage_input_names(build)}
    for stage in stages:
        for table in stage.tables:
            if table.lower() in inputs:
                raise _stage_error(
                    "build_stage_unsupported",
                    build_id,
                    f"stage {stage.name!r} of build {build_id!r} writes the table {table!r}, "
                    "which is also a declared input",
                    "The input is bound as a view before every stage, so the stage would "
                    "replace it and a later stage would fail.",
                    "Give the stage another output name.",
                    stage=stage.name,
                    table=table,
                )
    exposes = build_output_exposes(contract, build)  # type: ignore[arg-type]
    produced = {t for stage in stages for t in stage.tables}
    missing = [str(get_expose_id(e)) for e in exposes if str(get_expose_id(e)) not in produced]
    if missing:
        raise _stage_error(
            "local_plan_invalid",
            build_id,
            f"build {build_id!r} names the expose(s) {', '.join(map(repr, missing))} in "
            "outputs, and no stage produces them; nothing was written",
            "An expose lands from the stage output of its own name, and a stage output of "
            "that name does not exist.",
            f"List {', '.join(missing)} in the outputs of the stage that produces it.",
            exposeIds=missing,
        )
    declared = [
        str(get_expose_id(e))
        for e in contract.get("exposes") or []
        if isinstance(e, dict) and not declares_external_producer(e)  # written elsewhere
    ]
    # A helper build that lands nothing is fine while the contract's other builds land every
    # expose: refuse only when an expose is left that no build of the contract writes.
    landed_elsewhere: Set[str] = set()
    for other in contract.get("builds") or []:
        if isinstance(other, dict) and other is not build:
            try:
                landed_elsewhere.update(
                    str(get_expose_id(e)) for e in build_output_exposes(contract, other)
                )
            except BuildOutputsError:
                continue  # that build is refused on its own account; it lands nothing
    unwritten = [e for e in declared if e not in landed_elsewhere]
    if whole_contract and unwritten and not exposes:
        raise _stage_error(
            "build_stage_lands_nothing",
            build_id,
            f"no stage output of build {build_id!r} is the id of an expose; nothing would land",
            "An expose lands from the stage output of its own name. The stage outputs are "
            f"{', '.join(sorted(map(repr, produced)))}; the contract's exposeIds are "
            f"{', '.join(map(repr, declared))}, and no other build writes "
            f"{', '.join(map(repr, unwritten))}.",
            "Name an exposeId in the outputs of the stage that produces it (check the spelling).",
            outputs=sorted(produced),
            exposeIds=declared,
        )
    return stages


def _plan_stage_actions(
    stages: List[Stage],
    *,
    build_id: str,
    is_destructive: bool,
    input_tables: Set[str],
    input_specs: List[Any],
    taken: Set[str],
    loaded_tables: Set[str],
    table_owner: Dict[str, str],
    actions: List[Dict[str, Any]],
    dependencies: Dict[str, Set[str]],
) -> int:
    """Append the actions of a multi-stage build's ``stages`` (already in order).

    Each stage is an ``execute_sql`` creating its first output table; every other
    output is a second ``execute_sql`` copying it. A stage depends on the build's
    input tables, on every table of the stages in its ``dependsOn``, and on the
    stage before it, so the plan's order is the stage order exactly. Resource ids
    (``<build>__stage__<name>``) are made unique against ``taken``: the exposes',
    the inputs' and the other actions'. Returns the number of actions appended.
    """
    taken_lower = {t.lower() for t in loaded_tables} | {t.lower() for t in table_owner}
    tables_of = {stage.name: stage.tables for stage in stages}

    def fresh(base: str) -> str:
        rid, n = base, 2
        while rid in taken:
            rid, n = f"{base}_{n}", n + 1
        taken.add(rid)
        return rid

    before = len(actions)
    previous: Set[str] = set()
    for stage in stages:
        for table in stage.tables:
            if table.lower() in taken_lower:
                owner = table_owner.get(table.lower())
                raise _stage_error(
                    "build_stage_unsupported",
                    build_id,
                    f"stage {stage.name!r} of build {build_id!r} writes the table {table!r}, "
                    "which an input or another build already uses"
                    + (f" ({owner!r})" if owner else ""),
                    "The stage would replace its rows.",
                    "Give the stage another output name.",
                    stage=stage.name,
                    table=table,
                )
            taken_lower.add(table.lower())
            table_owner[table.lower()] = build_id
        first = stage.tables[0]
        rid = fresh(f"{build_id}__stage__{stage.name}")
        upstream = {t for dep in stage.depends_on for t in tables_of[dep]}
        actions.append(
            {
                "op": "execute_sql",
                "resource_type": "transformation",
                "resource_id": rid,
                "table_name": first,
                "depends_on": sorted(input_tables | upstream | previous),
                "mode": "replace" if is_destructive else "amend",
                "payload": {
                    "sql": stage.sql,
                    "inputs": list(input_specs),
                    "output_table": first,
                    # An intermediate table: no preview file under runtime/out.
                    "preview": False,
                    "build": build_id,
                    "stage": stage.name,
                },
            }
        )
        dependencies[rid] = input_tables | upstream | previous
        for extra in stage.tables[1:]:  # the other outputs are copies of the first
            copy_rid = fresh(f"{rid}__copy__{extra}")
            actions.append(
                {
                    "op": "execute_sql",
                    "resource_type": "transformation",
                    "resource_id": copy_rid,
                    "table_name": extra,
                    "depends_on": [first],
                    "mode": "replace" if is_destructive else "amend",
                    "payload": {
                        "sql": f"SELECT * FROM {validate_ident(first)}",
                        "inputs": [],
                        "output_table": extra,
                        "preview": False,
                        "build": build_id,
                        "stage": stage.name,
                    },
                }
            )
            dependencies[copy_rid] = {first}
        previous = set(stage.tables)
        loaded_tables.update(stage.tables)
    return len(actions) - before


def _infer_format(path: str, explicit_format: Optional[str] = None) -> str:
    """Infer file format from path or explicit format field."""
    if explicit_format:
        return explicit_format.lower()

    path_lower = str(path).lower()

    if path_lower.endswith((".csv", ".tsv")):
        return "tsv" if path_lower.endswith(".tsv") else "csv"
    elif path_lower.endswith((".parquet", ".pq")):
        return "parquet"
    elif path_lower.endswith(".json"):
        return "json"
    elif path_lower.endswith(".jsonl"):
        return "jsonl"
    else:
        return "csv"  # Default to CSV


def _extract_sql(build: Dict[str, Any], contract: Dict[str, Any], logger) -> Optional[str]:
    """
    Extract SQL from build specification (v0.7.x).

    Tries multiple locations:
    1. build.properties.sql (v0.7.x inline)
    2. build.transformation.properties.model (legacy, removed)
    3. build.sql (simple format)
    """
    props = build.get("properties") or {}

    # Try inline SQL (v0.7.x)
    inline_sql = props.get("sql")
    if isinstance(inline_sql, str) and inline_sql.strip():
        return inline_sql.strip()

    # Try model file (legacy, dropped)
    transformation = build.get("transformation") or {}
    trans_props = transformation.get("properties") or {}
    model_path = trans_props.get("model")

    if isinstance(model_path, str) and model_path.strip():
        model_file = Path(model_path)
        if model_file.exists():
            logger.info(f"Loading SQL from model file: {model_path}")
            return model_file.read_text(encoding="utf-8").strip()
        else:
            logger.warning(f"Model file not found: {model_path}")

    # Try simple build.sql
    simple_sql = build.get("sql")
    if isinstance(simple_sql, str) and simple_sql.strip():
        return simple_sql.strip()

    return None


def _explicit_input_names(build: Dict[str, Any]) -> Set[str]:
    """The input names a build declares: ``properties.parameters.inputs`` (v0.7.x)
    and ``build.inputs``. Empty when it declares none."""
    inputs: Set[str] = set()

    # Check explicit inputs (v0.7.x format)
    props = build.get("properties") or {}
    params = props.get("parameters") or {}
    param_inputs = params.get("inputs") or []

    for inp in param_inputs:
        if isinstance(inp, dict):
            name = inp.get("name") or inp.get("id")
            if name:
                inputs.add(name)
        elif isinstance(inp, str):
            inputs.add(inp)

    # Check simple inputs list
    build_inputs = build.get("inputs") or []
    for inp in build_inputs:
        if isinstance(inp, str):
            inputs.add(inp)
        elif isinstance(inp, dict):
            name = inp.get("name") or inp.get("id")
            if name:
                inputs.add(name)

    return inputs


def _extract_input_tables(
    build: Dict[str, Any], contract: Dict[str, Any], loaded_tables: Set[str]
) -> Set[str]:
    """
    Determine which tables this build must run after.

    Checks:
    1. The inputs the build declares (:func:`_explicit_input_names`)
    2. All loaded tables (conservative default: this orders the actions only;
       a build that declares no inputs reads none, so the executor registers
       no file for them)
    """
    return _explicit_input_names(build) or loaded_tables.copy()


def _outside_producers(
    expose_id: Any, builds: List[Dict[str, Any]]
) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    """``(producers, outside)``: the builds that write ``expose_id``, and those of them that run
    outside this planner (a Flink job outside forge-cli, or forge's Spark runner)."""
    producers = builds_writing_expose(expose_id, builds)
    return producers, [b for b in producers if is_externally_run_build(b) or is_spark_job_build(b)]


def _produced_outside_forge(expose_id: Any, builds: List[Dict[str, Any]], log: Any) -> bool:
    """True when this planner must not land ``expose_id``: a job it does not run
    writes it, or may (a Flink job outside forge-cli, or forge's Spark runner).

    The builds that write it are the ones whose ``outputs`` name it; when none
    does, the ones that declare no ``outputs`` (a build that declares them has
    said what it writes). When all of those run outside forge-cli, the expose is
    theirs. When only some do, which build writes it is ambiguous, and landing
    a local table under its name could publish another build's rows, so it is
    not landed and the warning asks for ``outputs``.
    """
    producers, outside = _outside_producers(expose_id, builds)
    if not outside:
        return False
    if len(outside) == len(producers):
        log.info(
            "local planner: expose '%s' is written by a job this planner does not run; "
            "nothing to land",
            expose_id,
        )
    else:
        log.warning(
            "local planner: expose '%s' is not landed: build(s) %s run outside forge-cli "
            "and may write it, as may %s. Declare builds[].outputs to say which build "
            "writes which expose.",
            expose_id,
            ", ".join(repr(b.get("id")) for b in outside),
            ", ".join(repr(b.get("id")) for b in producers if b not in outside),
        )
    return True


#: The engines with an acquisition runner under ``build_runners/<engine>/``
#: (``build_runners.base.ACQUISITION_ENGINES``, which this module does not
#: import: that pulls in the dbt runner and the credential stores).
_ACQUISITION_ENGINES = frozenset(
    {"duckdb", "dlt", "airbyte", "meltano", "kafka-connect", "debezium"}
)


def _is_acquisition_build(build: Mapping[str, Any]) -> bool:
    """``pattern: acquisition`` with an engine that has a runner: the runner
    lands what the build writes, and this planner plans nothing for it."""
    pattern = str(build.get("pattern") or "").strip().lower()
    engine = str(build.get("engine") or "").strip().lower()
    return pattern == "acquisition" and engine in _ACQUISITION_ENGINES


def _landed_by_runner(expose_id: Any, builds: List[Dict[str, Any]]) -> List[str]:
    """The ids of the builds that write ``expose_id`` when each is an
    acquisition build (:func:`_is_acquisition_build`), else ``[]``.

    The builds that write it are :func:`builds_writing_expose`'s, as for
    :func:`_produced_outside_forge`. Their runners land the expose, so no
    table of this plan backs it. When another build may write it, or none
    does, the expose is planned as before.
    """
    producers = builds_writing_expose(expose_id, builds)
    if not producers or not all(_is_acquisition_build(p) for p in producers):
        return []
    return [
        str(b.get("id") or f"build_{i}")
        for i, b in enumerate(builds)
        if any(b is p for p in producers)
    ]


def local_iceberg_exposes(contract: Mapping[str, Any]) -> List[Tuple[int, Mapping[str, Any]]]:
    """``(position, expose)`` of each expose this provider writes that asks for Iceberg,
    in the contract's order: published by the writer, or refused
    (:func:`local_iceberg_refused`).

    An expose is this provider's when a build the local planner runs writes it
    (``builds[].outputs``, or the contract's one expose), or when the runner of a
    build lands the Parquet file it is published from (:func:`lands_local_file`: a
    DuckDB acquisition build, a dbt build, a script) or no file at all
    (:func:`_lands_no_single_file`, refused by :func:`runner_landing_refusals`). Not an
    acquisition build whose runner writes the Iceberg table itself (the Kafka Connect
    and Debezium sinks), not a job that runs outside forge-cli, not a Spark build
    (forge's Spark runner writes the table through its catalog, the supported way
    to land Iceberg on platform local), and one with SQL or stages to run. An
    expose no build writes is nothing this provider writes, so it is not listed.
    """
    writes = _local_iceberg_writes(contract) + _runner_landed_writes(contract)
    return [(position, expose) for position, expose, _build in sorted(writes, key=lambda w: w[0])]


def _code_language_error(build: Mapping[str, Any]) -> Optional[LocalPlanError]:
    """The refusal of a build whose ``properties.sql`` is code (:func:`code_language_refusal`)."""
    refusal = code_language_refusal(build)
    if refusal is None:
        return None
    what, why, fix = refusal
    return LocalPlanError(
        code="build_language_unsupported",
        what=what,
        why=why,
        fix=fix,
        doc=doc_url(),
        extras={"buildId": str(build.get("id", "unknown"))},
    )


def local_code_language_error(contract: Mapping[str, Any]) -> Optional[LocalPlanError]:
    """:func:`_code_language_error` of the first such build that writes a local expose, which
    every mode of the apply refuses. Another platform's expose is refused by the build modes."""
    builds = [b for b in get_builds(contract) if isinstance(b, Mapping)]
    for expose in get_exposes(contract):
        if isinstance(expose, Mapping) and _binding_is_local(expose):
            for build in builds_writing_expose(get_expose_id(expose), builds):
                refused = _code_language_error(build)
                if refused is not None:
                    return refused
    return None


def local_iceberg_refused(contract: Mapping[str, Any]) -> List[Tuple[int, Mapping[str, Any]]]:
    """Those of :func:`local_iceberg_exposes` the local writer refuses (``local_refusals``)."""
    writes = local_iceberg_exposes(contract)
    return [writes[index] for index, _problem in local_refusals([e for _, e in writes])]


def local_iceberg_written_elsewhere(contract: Mapping[str, Any], expose: Mapping[str, Any]) -> str:
    """Why this provider does not write ``expose``, a local binding of an Iceberg format, or ``""``
    for any other binding and for an expose it writes (:func:`local_iceberg_exposes`).

    A Spark build on ``runtime: local`` writes its table through a catalog, not to the file this
    provider lands, so the checks that read the landed file (``fluid test``, ``fluid verify``)
    have no file to read for it. The text names the engine of the builds outside the local writer
    that write the expose. An expose written only by builds the local writer runs, or by no build,
    is left to the binding: another engine may write its file.
    """
    from ...util.binding_paths import asks_local_provider_for_iceberg

    if not asks_local_provider_for_iceberg(expose.get("binding")):
        return ""
    expose_id = get_expose_id(expose)
    # A copy of an expose that carries only the ``id`` alias still names its original.
    named = expose_id or expose.get("id")
    try:
        for _position, written in local_iceberg_exposes(contract):
            if written is expose or (
                named is not None and (get_expose_id(written) or written.get("id")) == named
            ):
                return ""
        builds = contract.get("builds")
        producers = builds_writing_expose(expose_id, builds if isinstance(builds, list) else [])
        outside = [
            build
            for build in producers
            if isinstance(build, Mapping)
            and not (_writes_locally(build) or lands_local_file(build))
        ]
    except (TypeError, AttributeError, ValueError):
        # A contract the schema refuses is reported by the checks that own it.
        return ""
    engines = sorted({_engine(build) or "unnamed" for build in outside})
    if not engines:
        # No build outside the local writer names it: the binding decides.
        return ""
    if engines == ["spark"]:
        return "written by the Spark build through its catalog; forge reads no schema from it"
    plural = "builds" if len(engines) > 1 else "build"
    return f"written by the {' and '.join(engines)} {plural} outside the local writer; forge reads no schema from it"


def _engine(build: Mapping[str, Any]) -> str:
    return str(get_build_engine(build) or "").strip().lower()


#: Engines whose job runs on the platform it declares when that platform is not the local
#: one (``build_runners.base.PLATFORM_RUN_ENGINES``, which this module does not import).
_PLATFORM_RUN_ENGINES = ("spark", "glue", "custom")
#: The Iceberg sinks that write the table themselves.
_SINK_ENGINES = ("kafka-connect", "debezium")
_LOCAL_PLATFORMS = ("", "local", "duckdb")


def lands_local_file(build: Mapping[str, Any]) -> bool:
    """Whether the runner of ``build`` lands one Parquet file at the path of an expose it
    writes, and writes no Iceberg itself: a DuckDB acquisition build, a dbt build or a
    script build (``build_runners``). Such a file is published into the table after the
    build ran, as the file of a SQL build is (:func:`local_iceberg_exposes`).

    The script runner takes every build the others do not (``build_runners.base.
    _batch_runner_for``): python, no engine, glue or custom on the local platform, and an
    ingestion engine declared without ``pattern: acquisition``. Not a build this planner runs
    (its SQL is :func:`_writes_locally`'s), not one that runs outside forge-cli, as a
    Databricks job, on forge's Spark runner or on the platform it declares, and not a sink
    that writes the table itself. ``tests/providers/test_local_iceberg_runner_landed.py``
    holds this to the dispatcher.
    """
    if (
        _writes_locally(build)
        or is_externally_run_build(build)
        or is_spark_job_build(build)
        or is_databricks_job_build(build)
    ):
        return False
    engine = _engine(build)
    if _is_acquisition_build(build):
        return engine == "duckdb"
    if engine in ("spark", "sql") or engine in _SINK_ENGINES:
        return False
    return not (engine in _PLATFORM_RUN_ENGINES and runtime_platform(build) not in _LOCAL_PLATFORMS)


def _lands_no_single_file(build: Mapping[str, Any]) -> bool:
    """An acquisition build whose runner lands tables through its own destination (dlt,
    Airbyte, Meltano): there is no one file at the expose's path to publish."""
    return _is_acquisition_build(build) and _engine(build) in ("dlt", "airbyte", "meltano")


def _writes_elsewhere(build: Any) -> bool:
    """A build whose job writes its table without forge's own runners: a Spark job, a sink, a
    job that runs outside forge-cli or as a Databricks job."""
    return isinstance(build, Mapping) and (
        is_spark_job_build(build)
        or is_externally_run_build(build)
        or is_databricks_job_build(build)
        or (_is_acquisition_build(build) and _engine(build) in _SINK_ENGINES)
    )


def _written_by_runner(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> List[Mapping[str, Any]]:
    """The exposes that ask this provider for Iceberg and that ``build`` writes through a
    runner (:func:`lands_local_file`), or through one that lands no file
    (:func:`_lands_no_single_file`).

    A build names what it writes in ``outputs``. One that names none is taken to write the
    contract's one expose, unless another build that forge does not run itself (a Spark job,
    a sink, a job that runs elsewhere) may write it too: which of them does is a guess, and
    the expose is left to them. A DuckDB acquisition runner lands its first output only.
    """
    if not (lands_local_file(build) or _lands_no_single_file(build)):
        return []
    named = isinstance(build.get("outputs"), list) and bool(build["outputs"])
    if not named and any(
        _writes_elsewhere(other) for other in get_builds(contract) if other is not build
    ):
        return []
    try:
        landed = build_output_exposes(contract, build)
    except BuildOutputsError:
        return []  # reported by the checks that own it, not by this one
    if _is_acquisition_build(build) and _engine(build) == "duckdb":
        landed = landed[:1]
    if not named:
        # A build that names none (no ``outputs``, or an empty list) writes what no other
        # build names.
        claimed = {
            name
            for other in get_builds(contract)
            if isinstance(other, Mapping) and other is not build
            for name in (other.get("outputs") if isinstance(other.get("outputs"), list) else [])
        }
        landed = [e for e in landed if get_expose_id(e) not in claimed]
    return [e for e in landed if asks_local_provider_for_iceberg(e.get("binding"))]


def _runner_pairs(
    contract: Mapping[str, Any],
) -> List[Tuple[int, Mapping[str, Any], Mapping[str, Any]]]:
    """``(position, expose, build)`` for each expose a runner writes (:func:`_written_by_runner`)
    and each build that writes it, in the contract's order. An expose a SQL build writes as
    well is that build's (:func:`_local_iceberg_writes`): one publish for it, from the file
    the provider writes."""
    taken = {id(expose) for _position, expose, _build in _local_iceberg_writes(contract)}
    pairs = _written_pairs(contract, lambda build: _written_by_runner(contract, build))
    return [pair for pair in pairs if id(pair[1]) not in taken]


def _runner_landed_writes(
    contract: Mapping[str, Any],
) -> List[Tuple[int, Mapping[str, Any], Mapping[str, Any]]]:
    """:func:`_runner_pairs`, one for each expose (the first build that writes it)."""
    first: Dict[int, Tuple[int, Mapping[str, Any], Mapping[str, Any]]] = {}
    for pair in _runner_pairs(contract):
        first.setdefault(id(pair[1]), pair)
    return sorted(first.values(), key=lambda item: item[0])


def runner_landed_exposes(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> List[Mapping[str, Any]]:
    """The exposes ``build`` writes whose Parquet file its runner lands and the writer
    publishes (:func:`lands_local_file`), in the contract's order."""
    wanted = {
        id(expose)
        for _position, expose, written_by in _runner_pairs(contract)
        if written_by is build
    }
    return [e for e in _written_by_runner(contract, build) if id(e) in wanted]


def _duckdb_landing_problem(build: Mapping[str, Any]) -> Optional[Problem]:
    """Why the DuckDB runner of ``build`` would not write one Parquet file at the expose's
    path: a sink that is not Parquet, or several streams (a stream is then landed under
    its own name, the binding's path ignored)."""
    props = build.get("properties") if isinstance(build.get("properties"), Mapping) else {}
    source = props.get("source") if isinstance(props.get("source"), Mapping) else {}
    sink = props.get("sink") if isinstance(props.get("sink"), Mapping) else {}
    name = f"build {str(build.get('id'))!r}"
    fmt = str(sink.get("format") or "parquet").strip().lower()
    if fmt != "parquet":
        return (
            f"The sink of {name} writes {fmt}, and the Iceberg table is published from a "
            "Parquet file.",
            "Set properties.sink.format to parquet.",
        )
    streams = source.get("streams")
    if isinstance(streams, list) and len(streams) > 1:
        return (
            f"{name.capitalize()} reads {len(streams)} streams, and a DuckDB acquisition build "
            "lands binding.location.path for one stream only.",
            "Land one stream per build, each with its own expose.",
        )
    return None


def runner_landing_refusals(
    contract: Mapping[str, Any],
) -> List[Tuple[int, Mapping[str, Any], Mapping[str, Any], Problem]]:
    """``(position, expose, build, (why, fix))`` for each local Iceberg expose a runner
    cannot land the file for: the runner lands no single file at all, the build would not
    write the one Parquet file at the path (:func:`_duckdb_landing_problem`), or the binding
    does not name that file (:func:`landing_path_problem`)."""
    refused: List[Tuple[int, Mapping[str, Any], Mapping[str, Any], Problem]] = []
    for position, expose, build in _runner_pairs(contract):
        problem: Optional[Problem]
        if _lands_no_single_file(build):
            problem = (
                f"The runner of build {str(build.get('id'))!r} (engine {_engine(build)}) "
                "lands its tables through its own destination, so there is no single Parquet "
                "file at the expose's path for the local Iceberg publish to send.",
                "Land the table with a DuckDB acquisition build, a dbt build, a script or a "
                "SQL build, or set binding.format: parquet.",
            )
        else:
            problem = landing_path_problem(expose)
            if problem is None and _engine(build) == "duckdb":
                problem = _duckdb_landing_problem(build)
        if problem is not None:
            refused.append((position, expose, build, problem))
    return refused


def local_iceberg_landing_error(
    found: Sequence[Tuple[int, Mapping[str, Any], Mapping[str, Any], Problem]],
) -> LocalPlanError:
    """The refusal for what :func:`runner_landing_refusals` found, naming each expose and
    the build that would land it."""
    names = ", ".join(
        f"{str(get_expose_id(e))!r} (build {str(b.get('id'))!r})" for _p, e, b, _problem in found
    )
    why, fix = found[0][3]
    return LocalPlanError(
        code="local_iceberg_unsupported",
        what=(
            f"{'expose' if len(found) == 1 else 'exposes'} {names}: the build runner cannot "
            "land the file the Iceberg table is published from"
        ),
        why=why,
        fix=fix,
        doc=doc_url(),
        extras={"exposeIds": [str(get_expose_id(e)) for _p, e, _b, _problem in found]},
    )


def _writes_locally(build: Mapping[str, Any]) -> bool:
    """Whether this provider's planner runs ``build`` and writes what it lands.

    Not an acquisition build (its runner lands what it writes, as the Kafka Connect and
    Debezium Iceberg sinks do), not a job that runs outside forge-cli, not a Spark build
    (forge's Spark runner writes the table through its catalog), and one with SQL or
    stages to run.
    """
    if _is_acquisition_build(build) or is_externally_run_build(build) or is_spark_job_build(build):
        return False
    return is_multi_stage_build(build) or _declares_sql(build)


def _written_pairs(
    contract: Mapping[str, Any],
    exposes_of: Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]],
) -> List[Tuple[int, Mapping[str, Any], Mapping[str, Any]]]:
    """``(position, expose, build)`` for every build of ``contract`` and each expose
    ``exposes_of(build)`` names, in the contract's order of builds."""
    exposes = [e for e in contract.get("exposes") or []]
    pairs: List[Tuple[int, Mapping[str, Any], Mapping[str, Any]]] = []
    for build in get_builds(contract):
        if not isinstance(build, Mapping):
            continue
        for expose in exposes_of(build):
            position = next((i for i, e in enumerate(exposes) if e is expose), -1)
            pairs.append((position, expose, build))
    return pairs


def _sql_written(contract: Mapping[str, Any], build: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The exposes ``build`` writes when this provider's planner runs it, else none."""
    if not _writes_locally(build):
        return []
    try:
        return build_output_exposes(contract, build)
    except BuildOutputsError:
        return []  # reported by the checks that own it, not by this one


def _local_writes(
    contract: Mapping[str, Any],
) -> List[Tuple[int, Mapping[str, Any], Mapping[str, Any]]]:
    """``(position, expose, build)`` for each expose a build this provider runs writes,
    on any platform, in the contract's order; ``build`` is the last that writes the
    expose, as for the table it is materialized from.

    The one answer to "which exposes does this provider write": the Iceberg checks
    (:func:`_local_iceberg_writes`) and the masking check (:func:`local_masking`) both
    start from it.
    """
    pairs = _written_pairs(contract, lambda build: _sql_written(contract, build))
    last = {id(expose): (position, expose, build) for position, expose, build in pairs}
    return sorted(last.values(), key=lambda item: item[0])


def _local_iceberg_writes(
    contract: Mapping[str, Any],
) -> List[Tuple[int, Mapping[str, Any], Mapping[str, Any]]]:
    """``(position, expose, build)`` for :func:`local_iceberg_exposes`: :func:`_local_writes`
    that ask this provider for Iceberg."""
    return [
        write
        for write in _local_writes(contract)
        if asks_local_provider_for_iceberg(write[1].get("binding"))
    ]


def local_iceberg_plan_error(found: Sequence[Tuple[int, Mapping[str, Any]]]) -> LocalPlanError:
    """The refusal for what :func:`local_iceberg_refused` found, naming each expose."""
    names = ", ".join(repr(str(get_expose_id(e))) for _, e in found)
    binding = found[0][1].get("binding") or {}
    refused = local_refusals([e for _, e in found])
    why, fix = refused[0][1] if refused else local_iceberg_why_and_fix(binding)
    fmt = str(binding.get("format") or "").strip()
    return LocalPlanError(
        code="local_iceberg_unsupported",
        what=f"{'expose' if len(found) == 1 else 'exposes'} {names}: the local provider cannot write format {fmt}",
        why=why,
        fix=fix,
        doc=doc_url(),
        extras={"exposeIds": [str(get_expose_id(e)) for _, e in found]},
    )


# ───────────────────── policy.privacy.masking of what this provider writes ─────────────────────
#
# This provider writes the exposes of the contract as the data it holds returns them: a SQL
# build's output as the SQL returns it, an input table copied to an expose as the file has it.
# No step of the default apply treats a column, so a ``policy.privacy.masking`` rule is met
# only when the data already has the shape the strategy produces. What the apply can do is
# check the outcome: each masked column of the file it is about to put in place against that
# shape (the shape ``fluid verify`` checks, ``MaskingRule.shape``). A strategy with no value
# shape (a distortion, ``k_anonymity``) cannot be checked, so it is refused outright.
# :func:`local_masking` is the one place that decides which of the two a rule falls under;
# validate, plan, the provider and apply all ask it. Which exposes it is asked about is
# :func:`local_masking_exposes`: every expose this provider writes, whatever backs it.

#: The first way forward, in the words every refusal of this kind uses.
_MASKING_FIX_LAND = (
    "land the expose with an acquisition build on DuckDB, which masks at landing "
    "(fluid apply --mode amend-and-build)"
)
#: The fix of the refusal of a rule the local apply cannot check, and of the same finding in
#: ``fluid validate``.
LOCAL_MASKING_ERROR_FIX = (
    f"{_MASKING_FIX_LAND[0].upper()}{_MASKING_FIX_LAND[1:]}, or remove the rule."
)
#: The fix of the note ``fluid validate`` gives for a rule the apply checks against the data.
LOCAL_MASKING_NOTE_FIX = f"Treat the column in the build's SQL, or {_MASKING_FIX_LAND}."


@dataclass(frozen=True)
class LocalMasking:
    """What ``policy.privacy.masking`` asks of the local apply of one expose it writes.

    ``checked`` are the rules whose shape the apply checks on the written file;
    ``refused`` those it cannot check (no value shape); ``problem`` is set when the rules
    cannot be read, which is refused too. ``build`` is the SQL build that writes the expose,
    empty for an expose copied from an input table.
    """

    position: int
    expose: Mapping[str, Any]
    build: Mapping[str, Any]
    checked: Tuple[Any, ...] = ()
    refused: Tuple[Any, ...] = ()
    problem: Optional[str] = None

    @property
    def expose_id(self) -> str:
        return str(get_expose_id(self.expose))

    @property
    def is_refused(self) -> bool:
        """Whether the apply refuses this expose whatever the data holds."""
        return bool(self.refused) or self.problem is not None


def _binding_is_local(expose: Mapping[str, Any]) -> bool:
    binding = expose.get("binding")
    platform = binding.get("platform") if isinstance(binding, Mapping) else None
    return str(platform or "").strip().lower() in {"", "local"}


def _declared_masking(expose: Any) -> Optional[List[Any]]:
    """A copy of the ``policy.privacy.masking`` of a local expose, or ``None``."""
    if not isinstance(expose, Mapping) or not _binding_is_local(expose):
        return None
    from fluid_build._forge_extensions import refuse_unread

    refuse_unread(expose)
    policy = expose.get("policy")
    privacy = policy.get("privacy") if isinstance(policy, Mapping) else None
    declared = privacy.get("masking") if isinstance(privacy, Mapping) else None
    return copy.deepcopy(declared) if declared and isinstance(declared, list) else None


def local_masking(
    expose: Mapping[str, Any], build: Optional[Mapping[str, Any]], position: int = -1
) -> Optional[LocalMasking]:
    """What the local apply does about ``expose``'s ``policy.privacy.masking``, or ``None``.

    The one decision every place asks (validate, plan, the provider, apply): ``None`` when
    nothing is asked of this provider, which is when the expose declares no masking, is bound
    to another platform, or ``build`` is one this planner does not run: an acquisition build on
    DuckDB masks at landing, and ``iac/masking_gate.py`` refuses or notes every other one that writes the
    expose. ``build`` is ``None`` for an expose this provider copies from an input table, which no
    build writes. Otherwise the rules, split by whether the written data can show them.
    """
    if not _binding_is_local(expose) or (build is not None and not _writes_locally(build)):
        return None
    from fluid_build._forge_extensions import refuse_unread

    refuse_unread(expose)
    declared = expose.get("policy")
    privacy = declared.get("privacy") if isinstance(declared, Mapping) else None
    if not (privacy.get("masking") if isinstance(privacy, Mapping) else None):
        return None
    from fluid_build.build_runners._masking import MaskingPolicyError, masking_rules

    written_by: Mapping[str, Any] = build if build is not None else {}
    try:
        rules = masking_rules(expose, allow_unsupported=True)
    except MaskingPolicyError as exc:
        return LocalMasking(position, expose, written_by, problem=str(exc))
    checked = tuple(r for r in rules if r.appliable)
    refused = tuple(r for r in rules if not r.appliable)
    if not (checked or refused):
        return None
    return LocalMasking(position, expose, written_by, checked, refused)


def _consumed_table_name(consume: Any) -> Optional[str]:
    """The name of a ``consumes[]`` entry that names a file to load, else ``None``."""
    if not isinstance(consume, Mapping):
        return None
    location = consume.get("location")
    path = consume.get("path") or (location.get("path") if isinstance(location, Mapping) else None)
    name = consume.get("id") or consume.get("name")
    return str(name) if name and path else None


def _input_item_name(item: Any) -> Optional[str]:
    """The name of one ``parameters.inputs`` entry that names a file to load, else ``None``."""
    if not isinstance(item, Mapping) or not item.get("path"):
        return None
    name = item.get("name") or item.get("id")
    return str(name) if name else None


def _build_input_names(build: Mapping[str, Any]) -> Set[str]:
    """The names of the ``parameters.inputs`` files of a build this planner runs."""
    params = (build.get("properties") or {}).get("parameters") or {}
    return {n for n in map(_input_item_name, params.get("inputs") or []) if n}


def _build_result_name(build: Mapping[str, Any]) -> Optional[str]:
    """The table a single-stage build keeps its result in; ``None`` for a multi-stage build."""
    if is_multi_stage_build(build):
        return None
    return str(build.get("output_table") or _result_table(build.get("id")))


def _input_table_names(contract: Mapping[str, Any]) -> Set[str]:
    """The tables :func:`plan_actions` loads from files, or keeps as a build's result, that an
    expose of the same name is copied from (``_determine_source_table``, step 3)."""
    names = {n for n in map(_consumed_table_name, get_consumes(contract) or []) if n}
    for build in get_builds(contract):
        if not isinstance(build, Mapping) or not _writes_locally(build):
            continue
        names |= _build_input_names(build)
        result = _build_result_name(build)
        if result is not None:
            names.add(result)
    return names


def _copied_from_a_table(
    contract: Mapping[str, Any], expose: Mapping[str, Any], inputs: Set[str]
) -> bool:
    """Whether :func:`plan_actions` materializes ``expose`` from a table no build of this planner
    names it for: its own ``source_table``, or an input table that has its name."""
    expose_id = get_expose_id(expose)
    builds = [b for b in get_builds(contract) if isinstance(b, dict)]
    if declares_external_producer(expose) or _outside_producers(expose_id, builds)[1]:
        return False  # something this planner does not run writes it
    if expose.get("source_table") or expose.get("source"):
        return True
    return str(expose_id) in inputs


def local_masking_exposes(contract: Mapping[str, Any]) -> List[LocalMasking]:
    """:func:`local_masking` of each expose this provider writes, in the contract's order.

    Every expose it writes, whatever backs it: one a SQL build names (:func:`_local_writes`),
    and one it copies from a table that no build writes for it (an explicit ``source_table``,
    or an input table with the expose's name). The provider checks a write it finds at apply
    time by the action that makes it (``LocalProvider._prepare_masking``), so this list is the
    early answer validate and plan give, and the provider's answer does not depend on it.
    """
    written = {position: (expose, build) for position, expose, build in _local_writes(contract)}
    inputs = _input_table_names(contract)
    found: List[Optional[LocalMasking]] = []
    for position, expose in enumerate(contract.get("exposes") or []):
        if not isinstance(expose, Mapping):
            continue
        if position in written:
            found.append(local_masking(written[position][0], written[position][1], position))
        elif _copied_from_a_table(contract, expose, inputs):
            found.append(local_masking(expose, None, position))
    return [item for item in found if item is not None]


def local_masking_refused(contract: Mapping[str, Any]) -> List[LocalMasking]:
    """Those of :func:`local_masking_exposes` the apply refuses whatever the data holds."""
    return [item for item in local_masking_exposes(contract) if item.is_refused]


def _rule_names(rules: Sequence[Any]) -> str:
    return ", ".join(f"{r.column} ({r.strategy})" for r in rules)


def local_masking_plan_error(found: Sequence[LocalMasking]) -> LocalPlanError:
    """The refusal for what :func:`local_masking_refused` found, naming each expose and column."""
    names = ", ".join(repr(item.expose_id) for item in found)
    detail = "; ".join(
        item.problem if item.problem is not None else _rule_names(item.refused) for item in found
    )
    unreadable = any(item.problem is not None for item in found)
    columns = sorted({r.column for item in found for r in item.refused})
    return LocalPlanError(
        code="local_masking_unapplied",
        what=(
            f"{'expose' if len(found) == 1 else 'exposes'} {names}: the local apply cannot check "
            f"policy.privacy.masking ({detail})"
        ),
        why=(
            "The masking rules cannot be read as written, so the apply cannot tell what each "
            "column should hold."
            if unreadable
            else "The local provider writes the expose as its data holds it, and the apply "
            "checks each masked column against the shape its strategy produces. A "
            "scale, shift, permute or k_anonymity rule leaves no value shape, so the default "
            "local apply does not apply that masking and cannot show it was applied."
        ),
        fix=LOCAL_MASKING_ERROR_FIX,
        doc=doc_url(),
        extras={"exposeIds": [item.expose_id for item in found], "columns": columns},
    )


def local_masking_notes(contract: Mapping[str, Any]) -> List[str]:
    """One line for each masked column the apply will check, for validate and plan.

    The shape check needs the data, so these can only say what the apply will do. They are
    notes: the contract is right as written when the SQL treats the column, and ``--strict``
    must not fail it.
    """
    out: List[str] = []
    for item in local_masking_exposes(contract):
        how = (
            "Treat the column in the build's SQL"
            if item.build
            else "Write the expose from a build whose SQL treats the column"
        )
        for rule in item.checked:
            out.append(
                f"exposes[{item.position}].policy.privacy.masking: expose {item.expose_id!r} "
                f"declares masking on {rule.column} ({rule.strategy}). The local apply checks "
                f"the values of {rule.column} it writes against the shape of "
                f"{rule.strategy} ({rule.shape_description}), which shows its shape and not how "
                f"it was made, and refuses before any masked file is put in place when a value "
                f"does not have it. {how}, or {_MASKING_FIX_LAND}."
            )
    return out


def local_masking_errors(contract: Mapping[str, Any]) -> List[str]:
    """One line for each expose :func:`local_masking_refused` finds, for validate."""
    out: List[str] = []
    for item in local_masking_refused(contract):
        error = local_masking_plan_error([item])
        out.append(
            f"exposes[{item.position}].policy.privacy.masking: "
            f"{spell(error.what)}. {spell(error.why)} {spell(error.fix)}"
        )
    return out


def local_masking_data_error(
    expose: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]
) -> LocalPlanError:
    """The refusal for a written file whose masked columns hold values without their strategy's
    shape (``entries``: the failed ones of ``fluid verify``'s masking dimension).

    It names the expose, the column, the strategy and a count, and never a value.
    """
    expose_id = str(get_expose_id(expose))
    parts: List[str] = []
    for entry in entries:
        offending, non_null = entry.get("offending"), entry.get("non_null")
        if offending is None:
            parts.append(f"column {entry['column']} ({entry['strategy']}) is not in the output")
        else:
            parts.append(
                f"{offending:,} of {non_null:,} non-null value(s) of column {entry['column']} "
                f"({entry['strategy']}) do not have its shape"
            )
    shapes = "; ".join(
        f"{entry['column']}: {entry['expected_shape']}"
        for entry in entries
        if entry.get("expected_shape")
    )
    return LocalPlanError(
        code="local_masking_unapplied",
        what=f"expose {expose_id!r}: {'; '.join(parts)}",
        why=(
            "The default local apply does not apply policy.privacy.masking to what it writes: "
            "it checks each masked column against the shape its strategy produces "
            f"({shapes}) before any masked file is put in place, and puts none of them in "
            "place when a value does not have it."
        ),
        fix=(
            "Treat the column in the build's SQL so that its values have that shape, or "
            f"{_MASKING_FIX_LAND}."
        ),
        doc=doc_url(),
        extras={
            "exposeIds": [expose_id],
            "columns": [str(entry["column"]) for entry in entries],
        },
    )


def local_masking_extra_columns_error(
    expose: Mapping[str, Any], columns: Sequence[str]
) -> LocalPlanError:
    """The refusal for a written file that holds columns its expose's schema does not declare.

    The masked columns are read by name, so a column of another name could hold the values the
    rule is meant to treat. It names the expose and the columns, and never a value.
    """
    expose_id = str(get_expose_id(expose))
    names = [str(name) for name in columns]
    return LocalPlanError(
        code="local_masking_unapplied",
        what=(
            f"expose {expose_id!r} writes column(s) {', '.join(names)} its schema does not "
            "declare; an expose with masking writes only its declared columns."
        ),
        why=(
            "The default local apply checks each masked column by its name, so a column the "
            "schema does not declare could hold the values the rule is meant to treat. It "
            "puts no masked file in place when one is written."
        ),
        fix="Select only the declared columns in the build's SQL, or declare the column.",
        doc=doc_url(),
        extras={"exposeIds": [expose_id], "columns": names},
    )


def publish_action(
    expose: Mapping[str, Any],
    source: str,
    *,
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    create_only: bool = False,
    after: Optional[str] = None,
) -> Dict[str, Any]:
    """The action that publishes ``source``, the file landed for ``expose``, into its table.

    It carries no run id, so a plan reads the same on every run: the id is added
    when the publish runs.

    Raises:
        LocalPlanError: ``local_iceberg_unsupported``, a ``{{ env.NAME }}`` of the
            binding has no value, or its value is no name the writer accepts.
    """
    expose_id = str(get_expose_id(expose))
    try:
        target = publish_target(expose)
    except IcebergPublishError as exc:
        raise LocalPlanError(
            code="local_iceberg_unsupported",
            what=f"expose {expose_id!r}: its Iceberg table cannot be named",
            why=exc.why,
            fix=exc.fix,
            doc=doc_url(),
            extras={"exposeIds": [expose_id]},
        ) from None
    return {
        "op": PUBLISH_OP,
        "resource_type": "iceberg_table",
        "resource_id": f"{expose_id}__iceberg",
        "depends_on": [after or expose_id],
        "payload": {
            "source": source,
            "target": target.to_fields(),
            "identity": run_identity(contract, build, with_run_id=False),
            "variables": publish_variables(expose, contract),
            "create_only": create_only,
            "product_id": contract.get("id"),
            "build_id": build.get("id"),
        },
    }


def _determine_source_table(
    expose: Dict[str, Any],
    builds: List[Dict[str, Any]],
    loaded_tables: Set[str],
    logger,
    *,
    written_by: Optional[Mapping[str, str]] = None,
    expose_id: Optional[str] = None,
) -> Optional[str]:
    """
    Determine which table to materialize for this expose.

    Priority:
    1. expose.source_table (explicit)
    2. The table of the build that names this expose in ``outputs``
       (``written_by``, from :func:`build_output_exposes`; the last one wins)
    3. A table named like the expose
    4. None: an acquisition build's runner lands the expose (logged at
       debug), or nothing backs it (warned, and validate_plan reports it)

    There is no step that lands "the last build's table" or "the first loaded
    table" for an expose no build names: that wrote one build's rows (or an
    input, raw) into another expose's file.
    """
    # Check explicit source
    source = expose.get("source_table") or expose.get("source")
    if source:
        return source

    expose_id = expose_id if expose_id is not None else get_expose_id(expose)
    table = (written_by or {}).get(str(expose_id))
    if table:
        return table

    # Try to match by ID
    if expose_id in loaded_tables:
        return expose_id

    landed_by = _landed_by_runner(expose_id, builds)
    if landed_by:
        logger.debug(
            "local planner: expose '%s' is landed by build(s) %s; no local table to materialize",
            expose_id,
            ", ".join(repr(b) for b in landed_by),
        )
        return None
    logger.warning(f"Could not determine source table for expose {expose_id}")
    return None


def _expose_action_id(expose_id: Any, actions: Sequence[Mapping[str, Any]]) -> Any:
    """The ``resource_id`` of an expose's materialize action: the expose id, or ``<id>__expose``
    when an earlier action (an input table's load, a consumed port) already owns that id.

    The second name is refused, naming both, when something already owns it too: a silent merge
    of two actions is the failure this exists to end.
    """
    taken = {str(a.get("resource_id")): a for a in actions if a.get("resource_id")}
    if str(expose_id) not in taken:
        return expose_id
    action_id = f"{expose_id}__expose"
    if action_id in taken:
        raise LocalPlanError(
            what=(
                f"the expose {str(expose_id)!r} has the same name as an input table of a build, "
                f"and the name its copy would take, {action_id!r}, is in use as well"
            ),
            why="Two plan actions would share one id: one of them would never run.",
            fix=f"Rename the expose {str(expose_id)!r}, or whatever is named {action_id!r}.",
            doc=doc_url(),
            code="plan_resource_id_collides",
            extras={"name": str(expose_id), "other": action_id},
        )
    return action_id


def _expose_id_payload(expose_id: Any, action_id: Any) -> Dict[str, str]:
    """``{"expose_id": id}`` for an action whose id is not the expose's own."""
    return {"expose_id": str(expose_id)} if action_id != expose_id else {}


def _topological_sort(
    actions: List[Dict[str, Any]], dependencies: Dict[str, Set[str]], logger
) -> List[Dict[str, Any]]:
    """
    Sort actions by dependency order using topological sort.

    Ensures actions execute in correct order:
    - Load data before transformations
    - Transformations before materialization
    - Dependencies before dependents

    A cycle is refused with a typed error naming its members.
    """
    # Build reverse mapping: resource_id -> action
    resource_to_action = {
        action.get("resource_id"): action for action in actions if action.get("resource_id")
    }

    # Kahn's algorithm for topological sort
    in_degree = {}
    adj_list: Dict[str, List[str]] = {}

    # Initialize
    for action in actions:
        res_id = action.get("resource_id")
        if res_id:
            in_degree[res_id] = 0
            adj_list[res_id] = []

    # Build adjacency list and in-degrees
    for res_id, deps in dependencies.items():
        if res_id not in in_degree:
            continue
        for dep in deps:
            if dep in adj_list:
                adj_list[dep].append(res_id)
                in_degree[res_id] += 1

    # Find all sources (in-degree = 0)
    queue = [res_id for res_id, deg in in_degree.items() if deg == 0]
    sorted_ids = []

    while queue:
        # Process node with no dependencies
        current = queue.pop(0)
        sorted_ids.append(current)

        # Reduce in-degree of neighbors
        for neighbor in adj_list.get(current, []):
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    # A cycle has no order. Running its members "in some order" (the order of a set) is what
    # gave one contract a different outcome on every run, so it is refused.
    if len(sorted_ids) != len(in_degree):
        remaining = sorted(set(in_degree.keys()) - set(sorted_ids), key=str)
        raise LocalPlanError(
            what=f"the plan has a dependency cycle through: {', '.join(map(str, remaining))}",
            why=(
                "Each of these actions waits for another one of them, so none can run first. "
                "A build that reads the expose it writes is one way to get here."
            ),
            fix="Break the loop: a build must not read, directly or through its stages, what it writes.",
            doc=doc_url(),
            code="plan_dependency_cycle",
            extras={"actions": [str(r) for r in remaining]},
        )

    # Convert sorted IDs back to actions
    sorted_actions = []
    for res_id in sorted_ids:
        if res_id in resource_to_action:
            sorted_actions.append(resource_to_action[res_id])

    # Add any actions without resource_id at the end
    for action in actions:
        if action not in sorted_actions:
            sorted_actions.append(action)

    return sorted_actions


def _names_an_s3_object(location: str) -> bool:
    """Whether ``location`` is ``s3://<bucket>/<key>`` as the S3 writer reads it."""
    bucket, _, key = location.partition("://")[2].partition("/")
    return has_scheme(location, "s3") and bool(bucket and key) and not key.endswith(("/", " "))


def _written_locations(action: Mapping[str, Any]) -> Tuple[Any, List[str]]:
    """``(the action's own name, the locations it writes a file at)``, less what a SQL step sends
    to a bucket. A step with no source writes nothing: a build runner lands its expose, or the
    step is refused."""
    payload = action.get("payload")
    flat = {**(payload if isinstance(payload, Mapping) else {}), **action}
    op = str(flat.get("op") or flat.get("type") or "").strip().lower()
    is_sql = op in {"sql", "query", "execute_sql"}
    targets: List[Any] = []
    if is_sql:
        declared = flat.get("outputs") or flat.get("out") or []
        targets = declared if isinstance(declared, list) else [declared]
    elif op in {"copy", "materialize"} and (flat.get("source_table") or flat.get("src")):
        targets = [flat.get("dst") or flat.get("out") or flat.get("path")]
    paths = [target.get("path") if isinstance(target, Mapping) else target for target in targets]
    locations = [path for path in paths if isinstance(path, str)]
    if is_sql:
        locations = [location for location in locations if not _names_an_s3_object(location)]
    return flat.get("expose_id") or flat.get("resource_id"), locations


def url_file_writes(actions: Sequence[Any]) -> List[Tuple[str, str]]:
    """``(name, location)`` of each file ``actions`` would write at a URL no step can write.

    A ``copy`` or ``materialize`` step writes a local file, whatever its path says, so
    ``s3://bucket/out/x.csv`` became the folder ``./s3:/bucket/out`` and the apply reported
    success. A SQL step sends an output that names an S3 object to the bucket, and any other
    URL to such a folder.
    """
    found: List[Tuple[str, str]] = []
    for position, action in enumerate(actions):
        if isinstance(action, Mapping):
            name, locations = _written_locations(action)
            found.extend(
                (str(name or f"action_{position}"), location)
                for location in locations
                if url_scheme(location.strip()) is not None
            )
    return found


def shown_location(location: Any) -> str:
    """``location`` for a message. Of a URL only the scheme, the host and the path: the rest
    can hold a password or a signature."""
    text = str(location).strip()
    if url_scheme(text) is not None:
        text = re.split(r"[?;#]", re.sub(r"://[^/]*@", "://", text), maxsplit=1)[0]
    return redact_secret_text(text)


def _named_urls(found: Sequence[Tuple[str, str]]) -> str:
    return ", ".join(f"{name!r} ({shown_location(location)})" for name, location in found)


def _url_write_fix(found: Sequence[Tuple[str, str]]) -> str:
    fix = "Set binding.location.path to a local path, such as out/data.csv."
    if any(url_scheme(location.strip()) == "s3" for _name, location in found):
        fix += (
            " A build with properties.sql and one expose can write to an s3:// location: "
            "name the object, such as s3://bucket/out/data.csv, and run `fluid apply` with "
            "--mode amend-and-build."
        )
    return fix


def url_file_write_warning(found: Sequence[Tuple[str, str]]) -> str:
    """What a plan or a dry run says of what :func:`url_file_writes` found: that the apply will
    refuse it."""
    return (
        f"`fluid apply` will refuse {_named_urls(found)}: the local provider cannot write a file "
        f"at a URL. {_url_write_fix(found)}"
    )


def url_file_write_error(found: Sequence[Tuple[str, str]]) -> LocalPlanError:
    """The refusal for what :func:`url_file_writes` found, naming each location."""
    return LocalPlanError(
        code="local_object_store_unsupported",
        what=f"the local provider cannot write {_named_urls(found)}; nothing was written",
        why=(
            "This step writes a local file, and the location is a URL, so the file would land "
            "in a local folder named after the URL."
        ),
        fix=_url_write_fix(found),
        doc=doc_url(),
        extras={"exposeIds": sorted({name for name, _location in found})},
    )


def validate_plan(
    actions: List[Dict[str, Any]], logger=None, *, report: bool = True
) -> Tuple[bool, List[str]]:
    """
    Validate generated plan for common issues.

    Checks:
    - All load_data actions have valid paths
    - All execute_sql actions have SQL text
    - All materialize actions have source tables, except one whose expose a
      build runner lands (``payload.landed_by``)
    - No file is written at a URL (:func:`url_file_writes`)
    - No missing dependencies

    Returns:
        (is_valid, list_of_errors)
    """
    log = logger or logging.getLogger(__name__)
    errors = [
        f"{name}: the local provider cannot write {shown_location(location)}"
        for name, location in url_file_writes(actions)
    ]

    for i, action in enumerate(actions):
        op = action.get("op")
        res_id = action.get("resource_id", f"action_{i}")
        payload = action.get("payload", {})

        if op == "load_data":
            path = payload.get("path")
            if not path:
                errors.append(f"{res_id}: load_data missing path")

        elif op == "execute_sql":
            sql = payload.get("sql")
            if not sql or not sql.strip():
                errors.append(f"{res_id}: execute_sql missing SQL text")

        elif op == "materialize":
            path = payload.get("path")
            source = payload.get("source_table")
            if not path:
                errors.append(f"{res_id}: materialize missing output path")
            if not source and not payload.get("landed_by"):
                errors.append(f"{res_id}: materialize missing source_table")

        elif op == PUBLISH_OP:
            if not payload.get("source"):
                errors.append(f"{res_id}: iceberg_publish missing its source file")
            if not isinstance(payload.get("target"), Mapping):
                errors.append(f"{res_id}: iceberg_publish missing its target table")

    is_valid = len(errors) == 0

    if not report:
        return is_valid, errors
    if errors:
        log.error(f"Plan validation failed with {len(errors)} errors:")
        for err in errors:
            log.error(f"  - {err}")
    else:
        log.info(f"Plan validation passed ({len(actions)} actions)")

    return is_valid, errors
