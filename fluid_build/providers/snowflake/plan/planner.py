# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/snowflake/plan/planner.py
"""
Snowflake Planning Engine - Generates execution plan from FLUID contract.

5-Phase Architecture:
1. Infrastructure: Databases, schemas, warehouses
2. IAM: Roles, grants, row-level security
3. Build: Stored procedures, UDFs, tasks
4. Expose: Tables, views, streams
5. Schedule: Task orchestration, pipes

Enhanced with governance:
- Tag extraction from contract (mirrors GCP labels)
- Policy tag support for column-level classification
- Metadata propagation to Snowflake objects
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Mapping
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.providers._planner_base import BasePlanner
from fluid_build.providers._sql_safety import (
    quote_identifier_for,
    validate_ident,
)
from fluid_build.util.contract import is_externally_run_build

from ..util.config import resolve_env_templates as _resolve_env_templates
from ..util.metadata import extract_snowflake_tags
from ..util.types import has_an_open_length, map_fluid_type_to_snowflake


def _first_contract_value(contract: Mapping[str, Any], key: str) -> Optional[str]:
    binding = contract.get("binding", {})
    if isinstance(binding, Mapping) and binding.get("platform") == "snowflake":
        location = binding.get("location", {})
        properties = binding.get("properties", {})
        for source in (location, properties):
            if isinstance(source, Mapping) and source.get(key):
                return _resolve_env_templates(source.get(key))

    for expose in contract.get("exposes", []) or []:
        if not isinstance(expose, Mapping):
            continue
        binding = expose.get("binding", {})
        if not isinstance(binding, Mapping) or binding.get("platform") != "snowflake":
            continue
        location = binding.get("location", {})
        properties = binding.get("properties", {})
        for source in (location, properties):
            if isinstance(source, Mapping) and source.get(key):
                return _resolve_env_templates(source.get(key))

    for build in contract.get("builds", []) or []:
        if not isinstance(build, Mapping):
            continue
        execution = build.get("execution", {})
        runtime = execution.get("runtime", {}) if isinstance(execution, Mapping) else {}
        resources = runtime.get("resources", {}) if isinstance(runtime, Mapping) else {}
        if runtime.get("platform") == "snowflake" and isinstance(resources, Mapping):
            if resources.get(key):
                return _resolve_env_templates(resources.get(key))

    return None


class SnowflakePlanner(BasePlanner):
    """Snowflake-specific planner — wires the 6-phase scaffold to the
    Snowflake phase functions in this module.

    The phase functions remain module-level (they're closures over a
    lot of helper utilities and are referenced from tests) but the
    public entry point is now this class. ``plan_actions`` below is
    kept as a back-compat shim so existing callers
    (``provider.plan()`` in ``provider.py``) don't have to
    change at the same time.
    """

    _logger_name = "fluid.providers.snowflake.planner"

    def __init__(
        self,
        *,
        account: str,
        warehouse: str,
        database: Optional[str],
        schema: str,
        logger=None,
    ) -> None:
        super().__init__(logger=logger)
        self.account = account
        self.warehouse = warehouse
        self.database = database
        self.schema = schema

    def plan_infrastructure(self, contract):
        return _plan_infrastructure(
            contract,
            self.account,
            self.warehouse,
            self.database,
            self.schema,
            self.logger,
        )

    def plan_replace_snapshots(self, contract):
        return _plan_replace_snapshots(
            contract, self.account, self.database, self.schema, self.logger
        )

    def plan_expose(self, contract, *, is_destructive):
        return _plan_expose(
            contract,
            self.account,
            self.database,
            self.schema,
            self.logger,
            is_destructive=is_destructive,
        )

    def plan_build(self, contract, *, is_destructive):
        return _plan_build(
            contract,
            self.account,
            self.database,
            self.schema,
            self.logger,
            is_destructive=is_destructive,
        )

    def plan_schedule(self, contract):
        return _plan_schedule(contract, self.account, self.database, self.schema, self.logger)


def plan_actions(
    contract: Mapping[str, Any],
    account: str,
    warehouse: str,
    database: Optional[str],
    schema: str,
    logger=None,
    *,
    mode: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Generate ordered action list from FLUID contract.

    Back-compat shim — constructs a :class:`SnowflakePlanner` and calls
    :meth:`SnowflakePlanner.plan`. The 6-phase ordering, destructive-
    mode handling, and rollback snapshot emission live in
    :class:`fluid_build.providers._planner_base.BasePlanner` so all
    providers stay in lockstep.

    Phase order (set by ``BasePlanner.plan``):
    1. Infrastructure — databases, schemas, warehouses.
    2. IAM — none here: the OpenTofu module writes the grants and policies.
    3. Replace snapshots — pre-flight CLONE per snowflake_table
       (destructive modes only).
    4. Expose — tables. Suppresses ensure_table when
       Phase 5 will emit CREATE OR REPLACE.
    5. Build — INSERT/CTAS SQL.
    6. Schedule — task orchestration, pipes.

    The optional ``mode`` argument carries the apply-time mode
    (``amend`` / ``amend-and-build`` / ``replace`` / ``replace-and-build``
    / ``dry-run`` / ``create-only``). Destructive modes flip the
    build emitter from ``INSERT INTO`` to ``CREATE OR REPLACE TABLE …
    AS SELECT`` and emit pre-flight CLONE snapshots.
    """
    planner = SnowflakePlanner(
        account=account,
        warehouse=warehouse,
        database=database,
        schema=schema,
        logger=logger,
    )
    return planner.plan(contract, mode=mode)


def _plan_infrastructure(
    contract: Mapping[str, Any],
    account: str,
    warehouse: str,
    database: Optional[str],
    schema: str,
    logger=None,
) -> List[Dict[str, Any]]:
    """Phase 1: Create databases and schemas."""
    actions: List[Dict[str, Any]] = []

    # Resolve database from multiple sources
    db_name = (
        _first_contract_value(contract, "database")
        or database
        or contract.get("metadata", {}).get("name", "").upper().replace("-", "_")
    )

    schema_name = _first_contract_value(contract, "schema") or schema

    # Ensure database exists
    if db_name:
        actions.append(
            {
                "id": f"database_{db_name}",
                "op": "sf.database.ensure",
                "phase": "infrastructure",
                "account": account,
                "database": db_name,
                "transient": False,
                "comment": f"Database for {contract.get('metadata', {}).get('name', 'FLUID contract')}",
            }
        )

    # Ensure schema exists
    if db_name and schema_name:
        actions.append(
            {
                "id": f"schema_{db_name}_{schema_name}",
                "op": "sf.schema.ensure",
                "phase": "infrastructure",
                "account": account,
                "database": db_name,
                "schema": schema_name,
                "transient": False,
                "comment": f"Schema for {contract.get('metadata', {}).get('name', 'FLUID contract')}",
            }
        )

    return actions


def _plan_replace_snapshots(
    contract: Mapping[str, Any],
    account: str,
    database: Optional[str],
    schema: str,
    logger=None,
) -> List[Dict[str, Any]]:
    """Pre-flight CLONE backups for ``--mode replace``.

    For each snowflake_table expose, emit a ``sf.sql.execute`` action
    that runs ``CREATE OR REPLACE TABLE <db>.<schema>.<backup> CLONE
    <db>.<schema>.<table>`` BEFORE the destructive replace fires. The
    CLONE is metadata-only (zero-copy) so the cost is negligible.

    The backup name is ``BACKUP_<table>_<unix_ts>``. Apply records the
    backup metadata in ``.fluid/rollback-state.json`` after a
    successful run (via ``cli/_rollback_writer``) so ``fluid rollback``
    can find it.

    Skips:
    * Exposes that aren't ``snowflake_table`` (CLONE only works for
      tables / databases, not generic resources).
    * Targets that don't exist yet (the planner can't know — Snowflake's
      ``CREATE OR REPLACE TABLE … CLONE`` errors if the source is
      missing). The action is wrapped in ``IF EXISTS`` semantics via
      a guarded SQL preamble.
    """
    actions: List[Dict[str, Any]] = []
    resolved_database = _first_contract_value(contract, "database") or database
    resolved_schema = _first_contract_value(contract, "schema") or schema
    backup_ts = int(time.time())

    for expose in contract.get("exposes", []) or []:
        if not isinstance(expose, Mapping):
            continue
        binding = expose.get("binding") or {}
        if (binding.get("format") or "").lower() not in (
            "snowflake_table",
            "snowflake-table",
        ):
            continue
        location = binding.get("location") or {}
        db = _resolve_env_templates(location.get("database")) or resolved_database
        sch = _resolve_env_templates(location.get("schema")) or resolved_schema
        tbl = _resolve_env_templates(location.get("table")) or expose.get("exposeId")
        if not (db and sch and tbl):
            continue
        try:
            db_safe = validate_ident(str(db))
            sch_safe = validate_ident(str(sch))
            tbl_safe = validate_ident(str(tbl))
        except ValueError:
            continue
        backup_name = f"BACKUP_{tbl_safe}_{backup_ts}"
        # Bare zero-copy CLONE — atomic, metadata-only, microseconds.
        # First-run replace (source doesn't exist yet) returns a
        # Snowflake error; the action carries ``allow_failure=True``
        # so the dispatcher records a soft-failure and continues
        # rather than aborting the plan. The connector splits on
        # ``;``, so an EXECUTE IMMEDIATE $$ … $$ block won't survive
        # the round-trip.
        sql = (
            f"CREATE OR REPLACE TABLE {db_safe}.{sch_safe}.{backup_name} "
            f"CLONE {db_safe}.{sch_safe}.{tbl_safe}"
        )
        actions.append(
            {
                "id": f"snapshot_{expose.get('exposeId')}",
                "op": "sf.sql.execute",
                "phase": "snapshot",
                "account": account,
                "database": db,
                "schema": sch,
                "sql": sql,
                "comment": f"pre-flight backup of {db}.{sch}.{tbl}",
                # When ``allow_failure`` is set the provider must treat
                # this action's failure as a warning rather than aborting
                # the whole plan. First-run replace is legitimate
                # (nothing to back up).
                "allow_failure": True,
                # Metadata fields the rollback writer uses to record
                # the snapshot in .fluid/rollback-state.json.
                "rollback_snapshot": {
                    "backup_name": backup_name,
                    "product_id": contract.get("id"),
                    "expose_id": expose.get("exposeId"),
                    "location": {
                        "database": db,
                        "schema": sch,
                        "table": tbl,
                        "backup_table": backup_name,
                    },
                },
            }
        )
    return actions


def _plan_build(
    contract: Mapping[str, Any],
    account: str,
    database: Optional[str],
    schema: str,
    logger=None,
    *,
    is_destructive: bool = False,
) -> List[Dict[str, Any]]:
    """Phase 5: Run the SQL of each build.

    When ``is_destructive`` is True (apply mode replace / replace-and-build),
    SQL builds with ``outputs[]`` pointing at a snowflake_table expose
    are wrapped as ``CREATE OR REPLACE TABLE <target> AS <sql>`` so the
    target is atomically replaced. Otherwise the wrap is the additive
    ``INSERT INTO <target> <sql>``.
    """
    actions: List[Dict[str, Any]] = []
    resolved_database = _first_contract_value(contract, "database") or database
    resolved_schema = _first_contract_value(contract, "schema") or schema

    for index, build_entry in enumerate(contract.get("builds", []) or []):
        # Flink SQL is not Snowflake SQL: that job runs outside forge-cli.
        if not isinstance(build_entry, Mapping) or is_externally_run_build(build_entry):
            continue

        properties = build_entry.get("properties", {})
        if not isinstance(properties, Mapping):
            properties = {}

        execution = build_entry.get("execution", {})
        runtime = execution.get("runtime", {}) if isinstance(execution, Mapping) else {}
        resources = runtime.get("resources", {}) if isinstance(runtime, Mapping) else {}

        build_database = (
            resources.get("database") if isinstance(resources, Mapping) else None
        ) or resolved_database
        build_schema = (
            resources.get("schema") if isinstance(resources, Mapping) else None
        ) or resolved_schema

        sql_text = properties.get("sql")
        if not sql_text:
            continue

        build_id = build_entry.get("id", f"build_{index}")
        # Per-output materialisation: a build with ``outputs: [a, b, c]``
        # emits one ``sf.sql.execute`` action per output, each wrapping
        # the user SQL with the appropriate target binding. Single-
        # output builds (the common case) get one action; multi-output
        # builds get N. Without this loop, only ``outputs[0]`` was
        # materialised and outputs 1+ were silently dropped.
        outputs = list(build_entry.get("outputs") or [])
        if not outputs:
            outputs = [None]  # fall through with no target — author writes their own sink
        for output_idx, output_id in enumerate(outputs):
            wrapped_sql = _wrap_sql_for_target(
                sql_text=_resolve_env_templates(sql_text),
                build_entry=build_entry,
                contract=contract,
                default_database=build_database,
                default_schema=build_schema,
                is_destructive=is_destructive,
                target_output_id=output_id,
            )
            # Suffix the action id when the build has multiple outputs
            # so each gets a stable, unique id (used by status / replay).
            action_id = build_id if len(outputs) == 1 else f"{build_id}__{output_id}"
            actions.append(
                {
                    **_quoted_names(build_entry, contract, build_database, build_schema, output_id),
                    "id": action_id,
                    "op": "sf.sql.execute",
                    "phase": "build",
                    "account": account,
                    "database": _resolve_env_templates(build_database),
                    "schema": _resolve_env_templates(build_schema),
                    "sql": wrapped_sql,
                    "comment": build_entry.get("description") or build_entry.get("name"),
                }
            )

    return actions


def _is_plain_name(name: str) -> bool:
    try:
        validate_ident(name)
    except ValueError:
        return False
    return True


def _table_name_sql(name: str) -> str:
    """A database's, schema's or table's name as SQL text: a plain identifier as it is, any other
    name in double quotes, which is how the OpenTofu module creates it (``LOAN-EVENTS``)."""
    return name if _is_plain_name(name) else quote_identifier_for("snowflake", name)


def _sql_build_target(
    build_entry: Mapping[str, Any],
    contract: Mapping[str, Any],
    default_database: Optional[str],
    default_schema: Optional[str],
    target_output_id: Optional[str],
) -> Optional[Tuple[str, str, str]]:
    """``(database, schema, table)`` of the ``snowflake_table`` expose a SQL build writes for
    ``target_output_id`` (or its first output), ``None`` when it writes none."""
    if target_output_id is None:
        outputs = build_entry.get("outputs") or []
        if not outputs:
            return None
        target_output_id = outputs[0]

    target_expose = next(
        (
            ex
            for ex in (contract.get("exposes") or [])
            if isinstance(ex, Mapping)
            and (ex.get("exposeId") == target_output_id or ex.get("id") == target_output_id)
        ),
        None,
    )
    if target_expose is None:
        return None

    binding = target_expose.get("binding") or {}
    if (binding.get("format") or "").lower() not in ("snowflake_table", "snowflake-table"):
        return None

    location = binding.get("location") or {}
    db = _resolve_env_templates(location.get("database")) or default_database
    sch = _resolve_env_templates(location.get("schema")) or default_schema
    tbl = _resolve_env_templates(location.get("table")) or target_output_id
    return (str(db), str(sch), str(tbl)) if db and sch and tbl else None


def _quoted_names(*build_target: Any) -> Dict[str, List[str]]:
    """``{"quoted_names": [...]}`` for a SQL build's action: the names of the table it writes
    (:func:`_sql_build_target`'s arguments) that are no plain identifier; ``{}`` without one."""
    names = [name for name in _sql_build_target(*build_target) or () if not _is_plain_name(name)]
    return {"quoted_names": names} if names else {}


def tasks_left_out_before(
    actions: Iterable[Mapping[str, Any]], *, another_platform_first: bool = False
) -> List[Tuple[str, str, bool]]:
    """``(task, why, starts by itself)`` for each task that an earlier release left out.

    A table's name that is no plain identifier (``LOAN-EVENTS``), or a column's type with ``max``
    or nothing in its brackets (``varchar(max)``), used to end the whole plan, and on a contract
    whose first expose is on another platform Snowflake did not plan at all: the module was built
    without the tasks of ``orchestration.tasks``. An apply creates them now, so ``fluid plan``
    names them. A name whose placeholder is not filled in here says nothing."""
    ops = [action for action in actions if isinstance(action, Mapping)]
    whys = ["the contract's first expose is on another platform"] if another_platform_first else []
    whys += [
        f"of the name {name}"
        for op in ops
        for name in op.get("quoted_names") or []
        if "{{" not in name
    ]
    whys += [f"of the column type {t}" for op in ops for t in op.get("open_length_types") or []]
    if not whys:
        return []
    started = {op.get("name") for op in ops if op.get("op") == "sf.task.resume"}
    tasks = [str(op.get("name")) for op in ops if op.get("op") == "sf.task.ensure"]
    return [(task, whys[0], task in started) for task in tasks]


def _wrap_sql_for_target(
    *,
    sql_text: str,
    build_entry: Mapping[str, Any],
    contract: Mapping[str, Any],
    default_database: Optional[str],
    default_schema: Optional[str],
    is_destructive: bool = False,
    target_output_id: Optional[str] = None,
) -> str:
    """Wrap the build's SQL so its result lands in the target table.

    Resolves ``target_output_id`` (or ``build.outputs[0]`` if not given)
    to the matching expose, reads ``binding.location.{database, schema,
    table}``, and rewrites the SQL into either:

    * ``INSERT INTO <db>.<schema>.<table> <user_sql>`` (additive,
      default for ``--mode amend`` and amend-and-build).
    * ``CREATE OR REPLACE TABLE <db>.<schema>.<table> AS <user_sql>``
      (destructive, atomic, used for ``--mode replace`` and
      replace-and-build). The CREATE OR REPLACE form atomically
      replaces both schema AND data — no separate ensure_table step
      is required.

    Multi-output builds (``outputs: [a, b, c]``) call this function
    once per output via the build-emission loop in ``_plan_build``.
    Each call wraps the same user SQL but writes to a different target.

    No-op (returns ``sql_text`` unchanged) when:

    * No target_output_id is resolvable — caller is responsible for
      the sink in the SQL itself.
    * The matched expose isn't a ``snowflake_table`` binding — likely
      a view / stream / different format that has its own emission
      path elsewhere in the planner.
    * The user SQL already contains an ``INSERT``, ``CREATE``, ``MERGE``,
      ``UPDATE``, ``DELETE``, ``COPY``, or ``TRUNCATE`` keyword at the
      top level — the author already declared a sink, don't double-wrap.
    """
    target = _sql_build_target(
        build_entry, contract, default_database, default_schema, target_output_id
    )
    if target is None:
        return sql_text
    db_safe, sch_safe, tbl_safe = (_table_name_sql(name) for name in target)

    upper_head = sql_text.lstrip().upper()[:32]
    for kw in ("INSERT", "CREATE", "MERGE", "UPDATE", "DELETE", "COPY", "TRUNCATE"):
        if upper_head.startswith(kw):
            return sql_text  # author declared their own sink

    # Strip a trailing semicolon to keep the wrapped statement clean.
    body = sql_text.rstrip().rstrip(";")
    fqn = f"{db_safe}.{sch_safe}.{tbl_safe}"
    if is_destructive:
        return f"CREATE OR REPLACE TABLE {fqn} AS\n{body}"
    return f"INSERT INTO {fqn}\n{body}"


def _plan_expose(
    contract: Mapping[str, Any],
    account: str,
    database: Optional[str],
    schema: str,
    logger=None,
    *,
    is_destructive: bool = False,
) -> List[Dict[str, Any]]:
    """Phase 4: Create tables with governance metadata.

    When ``is_destructive`` is True, snowflake_table exposes that are
    targets of a SQL build (i.e. listed in ``builds[].outputs``) are
    skipped at this phase — the build's ``CREATE OR REPLACE TABLE …
    AS SELECT`` materialises the table itself, so a separate
    ensure_table would be redundant (and would race the CREATE OR
    REPLACE if it ran first).
    """
    actions: List[Dict[str, Any]] = []
    resolved_database = _first_contract_value(contract, "database") or database
    resolved_schema = _first_contract_value(contract, "schema") or schema

    # Build the set of expose ids targeted by SQL builds; their
    # ensure_table is skipped under is_destructive.
    sql_build_targets: set = set()
    if is_destructive:
        for build_entry in contract.get("builds", []) or []:
            if not isinstance(build_entry, Mapping):
                continue
            outputs = build_entry.get("outputs") or []
            if (
                outputs
                and not is_externally_run_build(build_entry)
                and (build_entry.get("properties") or {}).get("sql")
            ):
                sql_build_targets.update(outputs)

    # Process exposes array (v0.7.x pattern)
    for expose in contract.get("exposes", []):
        expose_id = expose.get("exposeId")
        if is_destructive and expose_id in sql_build_targets:
            # CREATE OR REPLACE TABLE in the build phase handles
            # materialisation atomically; skip ensure_table here.
            continue

        # Extract tags from contract + expose (8 sources, mirrors GCP)
        table_tags = extract_snowflake_tags(contract, expose)

        # Get binding information
        binding = expose.get("binding", {})
        location = binding.get("location", {})
        properties = binding.get("properties", {})
        format_type = binding.get("format") or "snowflake_table"

        # Resolve names
        db_name = _resolve_env_templates(location.get("database")) or resolved_database
        schema_name = _resolve_env_templates(location.get("schema")) or resolved_schema
        table_name = _resolve_env_templates(location.get("table")) or expose_id

        # Tables from contract schema
        contract_schema = expose.get("contract", {})
        fields = contract_schema.get("schema") or []

        if table_name and fields and format_type == "snowflake_table":
            # Convert FLUID fields to Snowflake columns with tags
            columns = []
            for field in fields:
                col_name = field.get("name")
                col_type = map_fluid_type_to_snowflake(field.get("type", "string"))
                nullable = field.get("nullable", not field.get("required", False))
                description = field.get("description")

                col_def = {
                    "name": col_name,
                    "type": col_type,
                    "nullable": nullable,
                    "labels": field.get("labels", {}),  # Pass labels for tag extraction
                }
                if description:
                    col_def["comment"] = description

                columns.append(col_def)

            open_types = [f.get("type") for f in fields if has_an_open_length(f.get("type"))]
            # Create table action with tags
            actions.append(
                {
                    **({"open_length_types": open_types} if open_types else {}),
                    "id": f"table_{db_name}_{schema_name}_{table_name}",
                    "op": "sf.table.ensure",
                    "phase": "expose",
                    "account": account,
                    "database": db_name,
                    "schema": schema_name,
                    "table": table_name,
                    "columns": columns,
                    "cluster_by": contract_schema.get("cluster_by")
                    or properties.get("cluster_by")
                    or [],
                    "comment": expose.get("description")
                    or expose.get("title")
                    or properties.get("comment"),
                    "tags": table_tags,  # Table-level tags
                    "contract": contract,  # Full contract for metadata
                }
            )

    return actions


def _plan_schedule(
    contract: Mapping[str, Any],
    account: str,
    database: Optional[str],
    schema: str,
    logger=None,
) -> List[Dict[str, Any]]:
    """Phase 5: Configure task orchestration."""
    actions: List[Dict[str, Any]] = []

    # Extract orchestration configuration
    orchestration = contract.get("orchestration", {})

    # Tasks
    tasks = orchestration.get("tasks", [])
    for task in tasks:
        task_name = task.get("name")
        schedule = task.get("schedule")
        sql = task.get("sql")

        if task_name and sql:
            actions.append(
                {
                    "id": f"task_{task_name}",
                    "op": "sf.task.ensure",
                    "phase": "schedule",
                    "account": account,
                    "database": database,
                    "schema": schema,
                    "name": task_name,
                    "schedule": schedule,
                    "sql": sql,
                    "warehouse": task.get("warehouse"),
                    "after": task.get("after", []),  # Task dependencies
                }
            )

            # Auto-resume task if requested
            if task.get("enabled", True):
                actions.append(
                    {
                        "id": f"task_resume_{task_name}",
                        "op": "sf.task.resume",
                        "phase": "schedule",
                        "account": account,
                        "database": database,
                        "schema": schema,
                        "name": task_name,
                    }
                )

    return actions
