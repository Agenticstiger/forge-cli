# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The names FLUID 0.8 leaves open, and which of them this data-product-forge knows.

From 0.8.0 the schema takes any name for a platform, a format, an engine and more, exactly as
written. A name that is not here belongs to nobody: a command that acts stops at it rather than
fall back to a cloud, a runner or a format the contract never named. A place that names nothing
keeps its default, and a contract before 0.8.0 is never asked.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any, FrozenSet, Iterator, List, Mapping, Optional, Tuple

from fluid_build._schema_versions import from_08_on


def _names(text: str) -> FrozenSet[str]:
    return frozenset(text.split())


#: ``binding.platform``, beside the clouds of ``iac.provider_match.PROVIDER_ALIASES``.
PLATFORMS = _names(
    "aws azure confluent databricks gcp kafka kubernetes local other pgvector postgres snowflake"
)
#: ``execution.runtime.platform``, beside the same clouds: where a build runs, and the other
#: names the dbt runner gives an adapter.
RUNTIME_PLATFORMS = _names(
    "athena aws aws-athena aws-glue azure composer databricks gcp glue kubernetes local mwaa "
    "postgres postgresql redshift snowflake spark"
)
FORMATS = _names(
    "athena_table avro bigquery_table bigquery_view csv delta delta_table duckdb_table "
    "gcs_bucket gcs_file glue_table grpc_api http_api iceberg json kafka_topic ndjson orc other "
    "parquet pgvector_table postgres_table pubsub_topic redshift_external_schema "
    "redshift_serverless redshift_table s3_file snowflake_table snowflake_view"
)
#: The adapters a ``dbt-<adapter>`` engine may name (``dbt-core`` names dbt itself).
DBT_ADAPTERS = _names(
    "athena athena-community bigquery core databricks duckdb glue postgres redshift snowflake "
    "spark"
)
ENGINES = _names(
    "airbyte custom dataflow dataform dbt debezium dlt duckdb flink glue kafka-connect lakeflow "
    "meltano python spark sql"
) | frozenset(f"dbt-{adapter}" for adapter in DBT_ADAPTERS)
ORCHESTRATORS = _names(
    "airflow composer custom dagster eventbridge kubeflow mwaa none prefect snowflake_tasks "
    "step-functions"
)
LANGUAGES = _names("duckdb duckdb-sql duckdb_sql flink_sql pyspark python r scala sql")
ENCODINGS = _names("avro avro-confluent json json-confluent protobuf raw xml")
READER_FORMATS = _names("avro csv json ndjson orc parquet")
SINK_FORMATS = _names(
    "bigquery_table csv delta delta_table duckdb_table iceberg json ndjson parquet "
    "redshift_table snowflake_table"
)
TABLE_CATALOGS = _names(
    "bigquery glue hadoop hive jdbc lakekeeper nessie polaris rest snowflake-managed unity"
)
#: Only newline-delimited JSON is written, whatever the field says (``build_runners/_dlq.py``).
DEAD_LETTER_FORMATS = _names("json ndjson")
DATA_CATALOGS = _names("datahub datamesh_manager glue openmetadata snowflake_horizon unity")
#: What the writers of a file on this machine write: inline SQL, and a DuckDB acquisition. A
#: format beside these is replaced with one of their own.
LOCAL_SQL_FORMATS = _names("csv iceberg parquet")
LOCAL_LOAD_FORMATS = LOCAL_SQL_FORMATS | _names("json ndjson")
#: The engines of ``pattern: acquisition`` that take no script: those with an acquisition runner,
#: and ``sql`` and ``lakeflow``, which run what the contract holds.
_NO_SCRIPT_ENGINES = _names("airbyte debezium dlt duckdb kafka-connect lakeflow meltano sql")
_HERE = (None, "local", "duckdb")
#: Engines whose own tool runs a build, wherever it says it runs.
_OWN_TOOL_ENGINES = _names("dataflow dataform")

#: How many places one refusal names before it counts the rest.
_SHOWN = 4


@dataclass(frozen=True)
class UnknownName:
    """A name a contract writes at ``place`` that is none of ``known``, the names known there
    or, with ``writer``, the formats that writer writes."""

    place: str
    name: str
    known: FrozenSet[str]
    writer: str = ""
    #: What the contract holds where :attr:`name` came out of a ``{{ env.* }}``. The message
    #: quotes this and never the value, which can be a secret of whoever runs the command.
    written: str = ""

    @property
    def pointer(self) -> str:
        return _pointer(self.place)

    @property
    def likely(self) -> Optional[str]:
        """The known name it was probably meant to be: another spelling, or a typing error."""
        folded = {_fold(known): known for known in sorted(self.known)}
        close = difflib.get_close_matches(_fold(self.name), list(folded), n=1, cutoff=0.65)
        return folded.get(_fold(self.name)) or (folded[close[0]] if close else None)

    def __str__(self) -> str:
        if self.writer:
            return (
                f"{self.place} says {self.name!r}, a format {self.writer} does not write. It "
                f"writes {', '.join(sorted(self.known))}."
            )
        likely = self.likely
        said = f"{self.written[:64]!r}, whose value is" if self.written else f"{self.name[:64]!r},"
        return (
            f"{self.place} says {said} a name this data-product-forge does not "
            f"know{f' (did you mean {likely!r}?)' if likely else ''}. It knows "
            f"{', '.join(sorted(self.known))}."
        )


@dataclass(frozen=True)
class NoScript:
    """A build at ``place`` that names nothing to run. It is valid: forge-cli runs nothing for
    it, a script the contract does not name least of all. ``str`` says why a run of it fails,
    :attr:`note` what ``fluid validate`` says of it."""

    place: str
    pattern: str
    engine: str

    @property
    def pointer(self) -> str:
        return _pointer(self.place)

    @property
    def note(self) -> str:
        if self.engine == "sql":
            fix = "write properties.sql"
        elif self.pattern == "acquisition":
            fix = "name your script in properties.model"
        else:
            fix = "write properties.sql, or name your script in properties.model"
        return (
            f"{self.place} (pattern {self.pattern}, engine {self.engine[:64]!r}) names nothing "
            f"to run, so forge-cli runs nothing for it. If it should, {fix}."
        )

    def __str__(self) -> str:
        return (
            f"{self.place} (pattern {self.pattern}, engine {self.engine[:64]!r}) names nothing "
            "to run: no properties.sql and no properties.model. A script the contract does not "
            "name is not run."
        )


def _pointer(place: str) -> str:
    """``builds[0].engine`` as a JSON pointer."""
    return "/" + place.replace("[", ".").replace("]", "").replace(".", "/")


def _fold(name: str) -> str:
    return re.sub(r"[-_.\s]", "", name.lower())


def reads_open_names(contract: object) -> bool:
    """Whether ``contract`` names FLUID 0.8.0 or later, a preview of it included."""
    return isinstance(contract, Mapping) and from_08_on(contract.get("fluidVersion"))


def findings(contract: object) -> List[UnknownName]:
    """Every place of ``contract`` a command that acts on it would have to guess about."""
    if not reads_open_names(contract):
        return []
    assert isinstance(contract, Mapping)
    return [*unknown_names(contract), *_unwritten_formats(_as_the_engines_read(contract))]


def _as_the_engines_read(contract: Mapping[str, Any]) -> Mapping[str, Any]:
    """``contract`` in the form for the engines: that an output is a data profile, or that
    somebody outside writes it, may stand in an extension of Forge. One that
    cannot be read is judged as it is written, and refused for that."""
    from fluid_build._forge_extensions import ExtensionNotRead, at_old_places_only, for_findings

    try:
        return for_findings(contract)  # type: ignore[no-any-return]
    except ExtensionNotRead:
        return at_old_places_only(contract)  # type: ignore[no-any-return]


def builds_that_run_nothing(contract: object) -> List[NoScript]:
    """The builds of ``contract`` that name nothing to run and that no other tool runs: a
    note of ``fluid validate``, ``fluid plan`` and ``fluid generate schedule``, and no reason to
    stop a command."""
    if not reads_open_names(contract):
        return []
    assert isinstance(contract, Mapping)
    return list(_unnamed_scripts(contract))


def unknown_names(contract: object) -> List[UnknownName]:
    """Every name of ``contract`` that nobody here knows."""
    if not reads_open_names(contract):
        return []
    assert isinstance(contract, Mapping)
    found = []
    for place, value, known in _written(contract):
        if not isinstance(value, str) or not value:
            continue
        name = _rendered(value)
        plugin = place.endswith(".platform") and _a_plugins_platform(name)
        if "{{" not in name and name not in known and not plugin:
            found.append(UnknownName(place, name, known, written="" if name == value else value))
    return found


def why_not_act(contract: object) -> Optional[str]:
    """Why no command may act on ``contract`` because of what it names, or ``None``."""
    found = findings(contract)
    if not found:
        return None
    said = [str(item) for item in found[:_SHOWN]]
    if len(found) > _SHOWN:
        said.append(f"And {len(found) - _SHOWN} more.")
    if any(isinstance(item, UnknownName) and not item.writer for item in found):
        said.append("Names are taken exactly as written.")
    return " ".join(said)


def names_unknown_platform(contract: object, binding: object) -> bool:
    """Whether ``binding``, one of ``contract``'s, is on a platform nobody here knows: no rule
    about its location can speak."""
    if not reads_open_names(contract) or not isinstance(binding, Mapping):
        return False
    platform = binding.get("platform")
    if not isinstance(platform, str) or not platform:
        return False
    name = _rendered(platform)
    return "{{" not in name and name not in _clouds(PLATFORMS) and not _a_plugins_platform(name)


def _rendered(value: str) -> str:
    """``value`` with its ``{{ env.* }}`` filled in; a variable that is not set stays written."""
    if "{{" not in value:
        return value
    from fluid_build._contract_loader import resolve_contract_env_templates

    return str(resolve_contract_env_templates(value))


def _clouds(beside: FrozenSet[str]) -> FrozenSet[str]:
    """``beside`` with every spelling of a cloud ``iac.provider_match`` reads."""
    from fluid_build.iac.provider_match import PROVIDER_ALIASES

    return beside | frozenset(PROVIDER_ALIASES)


def _a_plugins_platform(name: str) -> bool:
    """Whether an installed IaC plugin brings the platform ``name``, spelled as it brings it."""
    from fluid_build.iac.registry import is_iac_entrypoint_platform

    return name == name.strip().lower().replace("-", "_") and is_iac_entrypoint_platform(name)


def _at(node: Any, *keys: str) -> Any:
    for key in keys:
        node = node.get(key) if isinstance(node, Mapping) else None
    return node


def _items(node: Any, place: str) -> Iterator[Tuple[str, Any]]:
    for index, item in enumerate(node if isinstance(node, list) else []):
        yield f"{place}[{index}]", item


def _written(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Any, FrozenSet[str]]]:
    """``(place, what is written there, the names known there)`` of each name Forge acts on."""
    platforms, runtimes = _clouds(PLATFORMS), _clouds(RUNTIME_PLATFORMS)
    for at, expose in _items(contract.get("exposes"), "exposes"):
        yield f"{at}.binding.platform", _at(expose, "binding", "platform"), platforms
        yield f"{at}.binding.format", _at(expose, "binding", "format"), FORMATS
        for side in ("key", "value"):
            written = _at(expose, "binding", "serialization", side)
            yield f"{at}.binding.serialization.{side}", written, ENCODINGS
    builds = list(_items(contract.get("builds"), "builds")) or [("build", contract.get("build"))]
    for at, build in builds:
        yield f"{at}.engine", _at(build, "engine"), ENGINES
        runtime = _at(build, "execution", "runtime", "platform")
        yield f"{at}.execution.runtime.platform", runtime, runtimes
        scheduler = _at(build, "execution", "orchestration", "engine")
        yield f"{at}.execution.orchestration.engine", scheduler, ORCHESTRATORS
        yield from _of_properties(f"{at}.properties", _at(build, "properties"))
    yield "orchestration.engine", _at(contract, "orchestration", "engine"), ORCHESTRATORS


def _builds(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """The builds forge-cli runs itself, each with its place."""
    from fluid_build.util.contract import is_externally_run_build, is_spark_job_build

    listed = list(_items(contract.get("builds"), "builds")) or [("build", contract.get("build"))]
    for at, build in listed:
        if not isinstance(build, Mapping):
            continue
        if not is_externally_run_build(build) and not is_spark_job_build(build):
            yield at, build


def _unwritten_formats(contract: Mapping[str, Any]) -> Iterator[UnknownName]:
    """A file on this machine in a format its writer does not write."""
    from fluid_build.util.contract import (
        build_models_expose,
        build_pattern,
        declares_external_producer,
        get_expose_id,
    )

    writers = []
    for _at_build, build in _builds(contract):
        if _at(build, "execution", "runtime", "platform") not in _HERE:
            continue
        pattern, engine = build_pattern(build), build.get("engine")
        if pattern == "acquisition":
            if engine == "duckdb":
                writers.append((build, LOCAL_LOAD_FORMATS))
        elif _at(build, "properties", "sql") and (pattern == "embedded-logic" or engine == "sql"):
            writers.append((build, LOCAL_SQL_FORMATS))
    for at, expose in _items(contract.get("exposes"), "exposes"):
        platform, fmt = _at(expose, "binding", "platform"), _at(expose, "binding", "format")
        if platform not in ("local", "duckdb") or fmt not in FORMATS:
            continue
        if _at(expose, "kind") == "data_profile" or declares_external_producer(expose):
            continue  # a profile run writes it, or somebody outside does: never a build
        for build, writes in writers:
            if fmt not in writes and build_models_expose(contract, build, get_expose_id(expose)):
                writer = f"the local writer of build {str(build.get('id'))[:64]!r}"
                yield UnknownName(f"{at}.binding.format", fmt, writes, writer)
                break


def _unnamed_scripts(contract: Mapping[str, Any]) -> Iterator[NoScript]:
    """A build forge-cli would run that names nothing to run: inline SQL without SQL, or a build
    of the python runner, which runs ``ingest.py`` (``build_runners/base.py``)."""
    from fluid_build.util.contract import build_pattern

    for at, build in _builds(contract):
        pattern, engine = build_pattern(build), build.get("engine") or ""
        if not isinstance(engine, str) or engine not in ENGINES | {""}:
            continue  # an unknown one is reported as a name
        if _at(build, "properties", "model") or runs_on_its_own_tool(build):
            continue
        if pattern == "acquisition":
            unnamed = engine not in _NO_SCRIPT_ENGINES and not engine.startswith("dbt")
        else:
            # dbt names its own models, and forge's Spark runner says itself what it lacks.
            unnamed = not (engine.startswith(("dbt", "spark")) or names_work(build))
        if unnamed:
            yield NoScript(at, pattern, engine or "none")


def runs_on_its_own_tool(build: Mapping[str, Any]) -> bool:
    """Whether another tool runs ``build``, so it needs no script here: Dataflow, Dataform, or a
    Glue, Spark or custom job on the platform it names."""
    engine = build.get("engine")
    platform = _at(build, "execution", "runtime", "platform")
    return engine in _OWN_TOOL_ENGINES or (
        engine in ("custom", "glue", "spark") and platform not in _HERE
    )


def names_work(build: Mapping[str, Any]) -> bool:
    """Whether ``build`` holds what the local planner runs: SQL, or the stages of a
    ``multi-stage`` build."""
    from fluid_build.util.contract import declares_sql, is_multi_stage_build

    return declares_sql(build) or is_multi_stage_build(build)


def why_no_sql(contract: Mapping[str, Any], build: Mapping[str, Any]) -> str:
    """Why a build forge-cli runs as inline SQL cannot run: it has none. ``fluid apply`` says
    so for a contract of any version, when it is asked to build."""
    from fluid_build.util.contract import build_pattern

    ids = [b.get("id") for b in contract.get("builds") or [] if isinstance(b, Mapping)]
    at = f"builds[{ids.index(build.get('id'))}]" if build.get("id") in ids else "build"
    said = str(NoScript(at, build_pattern(build), str(build.get("engine") or "none")))
    if _at(build, "properties", "model"):
        said = said.replace(" and no properties.model", "; SQL builds do not read properties.model")
    return said


def _of_properties(at: str, props: Any) -> Iterator[Tuple[str, Any, FrozenSet[str]]]:
    yield f"{at}.language", _at(props, "language"), LANGUAGES
    yield f"{at}.source.reader.format", _at(props, "source", "reader", "format"), READER_FORMATS
    yield f"{at}.sink.format", _at(props, "sink", "format"), SINK_FORMATS
    yield f"{at}.sink.catalog", _at(props, "sink", "catalog"), TABLE_CATALOGS
    dead = _at(props, "delivery", "dlq", "sink", "format")
    yield f"{at}.delivery.dlq.sink.format", dead, DEAD_LETTER_FORMATS
    for place, catalog in _items(_at(props, "catalog", "register"), f"{at}.catalog.register"):
        yield place, catalog, DATA_CATALOGS
