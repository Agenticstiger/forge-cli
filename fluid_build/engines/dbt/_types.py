# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the dbt engine decides from a contract's column types and bindings.

The type table itself, FLUID column type to SQL type per dbt adapter, is
:mod:`fluid_build.util.type_table`, which the Snowflake and Databricks IaC emitters read
too. This module holds what the dbt engine judges with it: the adapter a build's project
targets (:func:`adapter_for_build`, read from :mod:`fluid_build.util.dbt_engine`, which the
Snowflake IaC module's plan notices read too), the issues ``fluid validate``
and ``fluid generate transformation`` raise for a build (:func:`engine_issues`), the
arguments a model cannot type as declared (:func:`refuse_type_arguments`), and the
columns whose declared type truncates decimals (:func:`precision_warnings`).

Call sites reach these functions, and the table's, through module attribute access
(``from . import _types as _types; _types.engine_issues(...)``) so test patches flow
through, the repo's extraction convention.
"""

from __future__ import annotations

import contextlib
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from fluid_build.util import type_table
from fluid_build.util.contract import build_pattern
from fluid_build.util.dbt_engine import (
    PROFILE_TARGET_ADAPTERS,
    WAREHOUSE_PLATFORMS,
    adapter_for_build,
    binding_warehouse,
    dbt_engine_adapter,
    declared_platform,
    first_bound_expose,
    is_dbt_engine,
    is_on_this_machine,
    written_exposes,
    written_warehouses,
)
from fluid_build.util.excerpt import excerpt

#: The most characters of a contract value a message quotes.
_MOST_SHOWN = 80


def _shown(value: Any) -> str:
    """A contract value as a message quotes it: each character that is not printable spelled
    out, and the rest cut after :data:`_MOST_SHOWN` characters. A contract is input: an id can
    hold a line feed that forges a log line, and a name or a type can be as long as the file."""
    return excerpt(str(value), _MOST_SHOWN)


# Types whose *unparameterized* spelling silently defaults to scale 0 on an
# adapter, so a monetary value declared with them loses its cents. Keyed by
# adapter → {resolved SQL type: the default the warehouse applies}.
_SCALE_ZERO_DEFAULTS: Dict[str, Dict[str, str]] = {
    # Snowflake: "If a precision is not specified, ... the default is 38.
    # If a scale is not specified, the default is 0." (NUMBER data type docs)
    "snowflake": {
        "number": "NUMBER(38,0)",
        "decimal": "NUMBER(38,0)",
        "numeric": "NUMBER(38,0)",
    },
    # Databricks: DECIMAL with no precision and scale is DECIMAL(10,0) (the
    # Databricks SQL DECIMAL docs; the Terraform provider normalises the same way).
    "databricks": {"decimal": "DECIMAL(10,0)"},
}


def precision_warnings(contract: Mapping[str, Any], build: Mapping[str, Any]) -> list:
    """Report contract columns whose declared type silently truncates decimals.

    FLUID's ``number`` (and its ``decimal``/``numeric`` aliases) carries no
    precision or scale. On Snowflake that resolves to ``NUMBER(38,0)``, so a
    monetary column declared ``number`` stores ``528803.85`` as ``528804`` —
    dbt raises its own "unspecified precision/scale ... unintended rounding"
    warning at run time, but by then the artifact is already generated.

    Surfaced at generation time (the CLI prints these) because the fix is a
    contract edit: ``type: number(12,2)``, which :func:`~fluid_build.util.type_table.sql_type` now honours.
    Returns a list of human-readable strings, empty when nothing is at risk.
    """
    adapter = adapter_for_build(build, contract)
    at_risk = _SCALE_ZERO_DEFAULTS.get(adapter)
    if not at_risk:
        return []

    out: list = []
    for expose in contract.get("exposes", []) or []:
        if not isinstance(expose, Mapping):
            continue
        expose_id = expose.get("exposeId") or expose.get("id") or "?"
        contract_section = expose.get("contract")
        if not isinstance(contract_section, Mapping):
            continue
        for col in contract_section.get("schema", []) or []:
            if not isinstance(col, Mapping) or not col.get("name"):
                continue
            declared = str(col.get("type", "string"))
            base, args = type_table.split_parameterized(declared)
            if args is not None:
                continue  # author was explicit — nothing to warn about
            key = base.lower()
            # An integer type legitimately means scale 0; only the
            # decimal-capable spellings lose information.
            if key in type_table.INTEGER_SPELLINGS:
                continue
            default = at_risk.get(type_table.sql_type(declared, adapter))
            if default is None:
                continue
            out.append(
                f"{expose_id}.{col['name']}: type '{declared}' → {default} on {adapter} "
                f"(scale 0 — decimals are truncated). Declare a scale, "
                f"e.g. type: {base.lower()}(12,2)."
            )
    return out


def refuse_type_arguments(expose_id: Any, columns: Iterable[Any], adapter: Optional[str]) -> None:
    """Raise ``ValueError`` naming each of an expose's columns that declares arguments
    ``adapter``'s type cannot take (:func:`~fluid_build.util.type_table.argument_problem`):
    a decimal's on every adapter, a length or a time's fractional-second digits where the
    adapter's limits are known (Snowflake's), so a model types a column as the table the
    Snowflake emitter writes does. The dbt engine calls this where it writes the columns'
    types into the SQL (a skeleton model's casts, a model contract's ``data_type``), so a
    build that writes none is not held to it."""
    problems: List[str] = []
    for col in columns:
        if not isinstance(col, Mapping) or not col.get("name"):
            continue
        declared = str(col.get("type", "string"))
        problem = type_table.argument_problem(declared, adapter)
        if problem is not None:
            problems.append(
                f"column {col['name']!r} is declared {declared!r}, {problem[0]}. {problem[1]}"
            )
    if problems:
        count = f"{len(problems)} column{'' if len(problems) == 1 else 's'}"
        target = f" on {adapter}" if adapter else ""
        raise ValueError(
            f"dbt cannot type {count} of expose '{expose_id}'{target} as declared:\n  "
            + "\n  ".join(problems)
        )


def _binding_platforms(contract: Optional[Mapping[str, Any]]) -> List[str]:
    """The platform of every ``exposes[].binding`` that names one, lower-cased: where the
    build's outputs land. ``execution.runtime.platform`` is not one: it names where the
    build runs (``local`` for a dbt run against a cloud warehouse)."""
    platforms: List[str] = []
    for expose in (contract or {}).get("exposes", []) or []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        if isinstance(binding, Mapping) and binding.get("platform"):
            platforms.append(str(binding["platform"]).strip().lower())
    return platforms


def engine_platform_conflict(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> Optional[str]:
    """Why a build's ``dbt-<adapter>`` engine looks like it writes somewhere none of the
    contract's bindings land, or ``None``.

    Judged only for a warehouse adapter forge writes a profile for, against bindings on
    warehouse platforms, and only when none of them is the adapter's own: a contract
    with an output on another platform, or files on S3, GCS or disk, can be deliberate.
    """
    adapter = dbt_engine_adapter(build.get("engine") if isinstance(build, Mapping) else None)
    if adapter not in WAREHOUSE_PLATFORMS:
        return None
    warehouses = sorted({p for p in _binding_platforms(contract) if p in WAREHOUSE_PLATFORMS})
    if not warehouses or adapter in warehouses:
        return None
    return (
        f"Engine 'dbt-{adapter}' runs dbt on {adapter}, but the contract's outputs land on "
        f"{', '.join(warehouses)} (exposes[].binding.platform), and the generated "
        f"profiles.yml targets {adapter}. Check builds[].engine: 'dbt-{warehouses[0]}' "
        "writes where the binding says."
    )


def engine_issues(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> List[Tuple[bool, str]]:
    """What the dbt engine says about a ``dbt-<adapter>`` engine, as ``(is_error, message)``:
    an engine that seems to disagree with its bindings (:func:`engine_platform_conflict`),
    and an adapter ``fluid generate`` writes no profile target for. Both are warnings:
    the project still generates. For dbt-glue, each contract text it cannot send is an
    error (:mod:`._glue_text`). Each column the project would type with its adapter's
    catch-all is an error too (:func:`unmapped_column_types`)."""
    issues: List[Tuple[bool, str]] = []
    conflict = engine_platform_conflict(build, contract)
    if conflict:
        issues.append((False, conflict))
    engine = build.get("engine") if isinstance(build, Mapping) else None
    named = dbt_engine_adapter(engine)
    if named and named not in PROFILE_TARGET_ADAPTERS:
        target = adapter_for_build(build, contract)
        issues.append(
            (
                False,
                f"forge writes no profiles.yml target for '{engine}': the generated "
                f"profiles.yml targets {target}. Replace its outputs with a '{named}' target "
                "before dbt runs.",
            )
        )
    from ._glue_text import glue_text_refusals, targets_glue

    if targets_glue(build):
        issues.extend((True, message) for message in glue_text_refusals(build, contract))
    issues.extend((True, message) for message in unmapped_column_types(build, contract))
    from ._own_place import sql_refusals

    if adapter_for_build(build, contract) == "bigquery":
        issues.extend((True, message) for message in sql_refusals(contract or {}, build))
    unset = warehouse_refusal(build, contract) or runtime_platform_unset_for_databricks(
        build, contract
    )
    if unset:
        issues.append((True, unset))
    issues.extend((True, message) for message in _databricks_schemas(build, contract))
    return issues


def _databricks_schemas(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]
) -> List[str]:
    """The refusal of a dbt build on Databricks whose exposes lie in more than one catalog or
    schema, as ``fluid validate`` words it."""
    if contract is None or adapter_for_build(build, contract) != "databricks":
        return []
    from fluid_build.iac.providers.databricks_dbt_names import schemas_refusal
    from fluid_build.util.contract import is_databricks_job_build

    from ._databricks_names import declared_places

    refusal = schemas_refusal(
        f"builds[{_build_position(build, contract)}] ({_shown(build.get('id'))})",
        [(place.catalog, place.schema) for place in declared_places(contract, build)],
        validating=True,
        job=is_databricks_job_build(build),
    )
    return [f"{refusal} {' '.join(refusal.remediation)}"] if refusal else []


def writes_column_types(build: Mapping[str, Any], *, model_contracts: bool = False) -> bool:
    """Whether the dbt project ``fluid generate`` writes for ``build`` types its columns:
    the hybrid-reference skeleton casts each one (``cast(null as <type>)``), and
    ``--model-contracts`` writes each one's ``data_type``. An embedded-logic or
    multi-stage model is the build's own SQL (``models.generate_models``), except that a
    model building a governed BigQuery table gets a contract by default
    (:func:`_contracted_by_default`, judged per expose)."""
    pattern = build_pattern(build)
    return model_contracts or pattern not in ("embedded-logic", "multi-stage")


def unmapped_column_types(
    build: Mapping[str, Any],
    contract: Optional[Mapping[str, Any]] = None,
    *,
    model_contracts: bool = False,
) -> List[str]:
    """One message per column the build's generated dbt project would type with its
    adapter's catch-all (``varchar``, ``string``), because the adapter does not map the
    declared type.

    Judged only where the project types columns (:func:`writes_column_types`, and a governed
    BigQuery table's model, which a contract types by default), and only
    for the exposes the build writes (:func:`~fluid_build.util.dbt_engine.written_exposes`), less those bound to a
    warehouse other than the adapter's. Not judged: an engine naming an adapter forge writes
    no profile for (``dbt-postgres``, ``dbt-glue``): its project is typed with the platform's
    table, and :func:`engine_issues` warns about that instead. BigQuery's types come from its IaC emitter, so only a spelling that emitter
    refuses and its table lacks counts. The messages name the expose, the column, the
    declared type and the adapter, and nothing else of the contract.
    """
    named = dbt_engine_adapter(build.get("engine"))
    if named and named not in PROFILE_TARGET_ADAPTERS:
        return []
    adapter = adapter_for_build(build, contract)
    if adapter not in type_table.ADAPTERS:
        return []
    typed = writes_column_types(build, model_contracts=model_contracts)
    messages: List[str] = []
    for expose in written_exposes(build, contract):
        if not typed and not (adapter == "bigquery" and _contracted_by_default(expose, contract)):
            continue
        if binding_warehouse(expose) in (None, adapter):
            messages.extend(_unmapped_columns(expose, adapter))
    return messages


def _contracted_by_default(
    expose: Mapping[str, Any], contract: Optional[Mapping[str, Any]]
) -> bool:
    """Whether the generated project holds ``expose``'s model to a model contract without
    ``--model-contracts``: it builds a BigQuery table the contract governs, so the contract
    types its columns whatever the build's pattern (``schema_yml._contract_model``)."""
    from fluid_build.iac.providers.gcp import governs_bigquery_table

    exposes = (contract or {}).get("exposes") or []
    index = next((i for i, candidate in enumerate(exposes) if candidate is expose), 0)
    return governs_bigquery_table(expose, index)


def _unmapped_columns(expose: Mapping[str, Any], adapter: str) -> List[str]:
    """One message per column of ``expose`` whose declared type ``adapter`` does not map
    (:func:`unmapped_column_types`)."""
    from fluid_build.util.contract import get_expose_contract, get_expose_id

    section = get_expose_contract(expose) or {}
    schema = section.get("schema") if isinstance(section, Mapping) else None
    if not isinstance(schema, list):
        return []
    expose_id = get_expose_id(expose)
    messages: List[str] = []
    for col in schema:
        if not isinstance(col, Mapping) or not col.get("name"):
            continue
        declared = str(col.get("type", "string"))
        if type_table.known_type(declared, adapter):
            continue
        if adapter == "bigquery" and type_table.bigquery_type(declared) is not None:
            continue
        hint = type_table.unmapped_hint(declared, adapter)
        messages.append(
            f"exposes[{_shown(expose_id)}] column '{_shown(col['name'])}' has type "
            f"'{_shown(declared)}', which dbt on {adapter} does not map: it would become "
            f"{type_table.fallback_type(adapter)!r}. Declare a FLUID type with the same meaning "
            "(string, integer, float, decimal(p,s), boolean, date, timestamp) instead"
            + (f": {hint}." if hint else ".")
        )
    return messages


def _build_position(build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]) -> int:
    """The index of ``build`` in ``contract['builds']``: by identity, else by ``id``, else, for a
    build without one, by its content, else 0."""
    builds = (contract or {}).get("builds") if isinstance(contract, Mapping) else None
    if not isinstance(builds, list):
        return 0
    for i, candidate in enumerate(builds):
        if candidate is build:
            return i
    build_id = build.get("id")
    for i, candidate in enumerate(builds):
        if isinstance(candidate, Mapping) and (
            candidate == build if build_id is None else candidate.get("id") == build_id
        ):
            return i
    return 0


def _written_platforms(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]
) -> List[str]:
    """The binding platforms of the exposes ``build`` writes
    (:func:`~fluid_build.util.dbt_engine.written_exposes`)."""
    return _binding_platforms({"exposes": written_exposes(build, contract)})


def runtime_platform_unset_for_databricks(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> Optional[str]:
    """The refusal for a dbt build with no ``execution.runtime.platform`` in a contract
    with a Databricks expose, or ``None``.

    Without the platform the build is not a Databricks job build
    (``util.contract.is_databricks_job_build``), so the local dbt runner runs it (on DuckDB
    unless the project's own ``profiles.yml`` names another target) while
    :func:`~fluid_build.util.dbt_engine.build_platform` types its models for Databricks.
    Names only the build's id.
    """
    if not isinstance(build, Mapping):
        return None
    engine = build.get("engine")
    if not isinstance(engine, str):
        return None
    name = engine.strip().lower()
    if name != "dbt" and not name.startswith("dbt-"):
        return None
    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
    if platform is not None and str(platform).strip():
        return None
    if "databricks" not in _written_platforms(build, contract):
        return None
    index = _build_position(build, contract)
    build_id = build.get("id")
    label = f"build '{_shown(build_id)}'" if build_id not in (None, "") else f"builds[{index}]"
    return (
        f"{label} is a dbt build for a Databricks expose with no execution.runtime.platform, "
        "so it runs on this machine: on DuckDB unless the dbt project's own profiles.yml "
        f"names another target. Set builds[{index}].execution.runtime.platform to databricks "
        "to run it as a Databricks job, or to local to keep running it on this machine."
    )


#: What ``execution.runtime.platform`` calls each warehouse in every schema version: none has
#: ``bigquery``, and ``redshift`` came with 0.7.3.
PLATFORM_OF_WAREHOUSE = {
    "bigquery": "gcp",
    "databricks": "databricks",
    "redshift": "aws",
    "snowflake": "snowflake",
    "duckdb": "local",
}
_DBT_PATTERNS = ("hybrid-reference", "embedded-logic", "multi-stage")


def warehouse_refusal(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> Optional[str]:
    """Why forge does not choose the warehouse of a dbt build that names none, or ``None``.

    It names none with ``engine: dbt`` and no ``execution.runtime.platform``. The exposes it
    writes say where it belongs (:func:`~fluid_build.util.dbt_engine.build_platform`). Refused is
    a build whose exposes are on two warehouses, and one whose exposes are on another warehouse
    than the contract's first expose: its project used to be written for that one, and rows do
    not change their warehouse unless somebody has written it down. Files and topics are on no
    warehouse, so one that stands first stops nothing. A build that writes only such ones, or
    tables of Glue, Athena or Postgres, is refused where the first expose is a warehouse's table:
    its rows would go there. One that writes only on this machine is built on DuckDB.
    ``fluid validate``, ``plan`` and ``apply`` say this of the builds that dbt runs, and ``generate
    transformation`` of each one it would write a dbt project for. Names ids and warehouses only.
    """
    from fluid_build.util.contract import get_build_engine, is_externally_run_build

    if not isinstance(build, Mapping) or is_externally_run_build(build):
        return None
    engine = get_build_engine(build) or "dbt"
    if not is_dbt_engine(engine) or build_pattern(build) not in _DBT_PATTERNS:
        return None
    if dbt_engine_adapter(engine) or declared_platform(build):
        return None
    written = written_warehouses(build, contract)
    index = _build_position(build, contract)
    build_id = build.get("id")
    label = f"build '{_shown(build_id)}'" if build_id not in (None, "") else f"builds[{index}]"
    field = f"builds[{index}].execution.runtime.platform"
    if len(written) > 1:
        return _two_warehouses(label, field, written)
    first = first_bound_expose(contract)
    used = binding_warehouse(first) if first else None
    if used is None or used in written:
        return None
    if not written:
        return _no_warehouse(label, index, build, contract or {}, used)
    ((warehouse, exposes),) = written.items()
    way = f"Set {field} to {PLATFORM_OF_WAREHOUSE[warehouse]} to build on {warehouse}"
    if warehouse == "databricks":
        way += " as a Databricks job, or to local to run dbt on this machine"
    return (
        f"{label} writes {_listed(exposes)} on {warehouse}, but the contract's first expose is "
        f"not there, and forge used to write the dbt project of such a build for the first one "
        f"({used}). {way}."
    )


def _no_warehouse(
    label: str, index: int, build: Mapping[str, Any], contract: Mapping[str, Any], used: str
) -> Optional[str]:
    """The refusal of a build that writes no table of a warehouse, where the first expose is one
    of ``used``. An Iceberg table that dbt on Snowflake writes through a catalog is where its
    binding says, so it is not refused. On BigQuery the model does not name the catalog that
    ``catalogs.yml`` lists, and Databricks gets none."""
    from fluid_build.util.contract import get_expose_id

    from .catalogs_yml import catalog_names

    exposes = written_exposes(build, contract)
    reached: Mapping[str, str] = {}
    if used == "snowflake":
        # Asked of the build's own exposes only. One whose names no catalog can hold is not
        # reached; the check of its binding says what is wrong with it.
        with contextlib.suppress(ValueError):
            reached = catalog_names(
                {**contract, "exposes": exposes}, {**build, "engine": "dbt-snowflake"}
            )
    lost = [
        e for e in exposes if str(get_expose_id(e)) not in reached and not is_on_this_machine(e)
    ]
    if not lost:
        return None
    where = sorted({_shown((e.get("binding") or {}).get("platform")) for e in lost})
    return (
        f"{label} writes {_listed(lost)} on {', '.join(where)}, but names no dbt adapter for it, "
        f"and forge writes the dbt project of such a build for the contract's first expose "
        f"({used}): its rows would land there. Name the adapter in builds[{index}].engine, such "
        f"as dbt-athena or dbt-postgres. Or set builds[{index}].execution.runtime.platform to "
        f"local to run dbt on DuckDB, or to {PLATFORM_OF_WAREHOUSE[used]} to build on {used} "
        "all the same."
    )


def _listed(exposes: Iterable[Mapping[str, Any]]) -> str:
    """``exposes[a], exposes[b] and 3 more``."""
    from fluid_build.util.contract import get_expose_id

    names = [f"exposes[{_shown(get_expose_id(e))}]" for e in exposes]
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(names[:3]) + more


def _two_warehouses(label: str, field: str, written: Mapping[str, List[Mapping[str, Any]]]) -> str:
    where = " and ".join(f"{_listed(exposes)} on {name}" for name, exposes in written.items())
    values = " or ".join(f"{PLATFORM_OF_WAREHOUSE[name]} for {name}" for name in written)
    return (
        f"{label} writes {where}, and a dbt build writes one warehouse. Give each warehouse a "
        "build of its own, with a repository of its own, that names its exposes in outputs. Or "
        f"set {field} ({values}): dbt then builds every model of this build there, so the rows "
        "of the other exposes do not reach their own tables."
    )
