# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds apply an expose's ``policy.privacy.masking``.

One source of truth for the question every cloud asks of a masked expose. Only forge-cli's
DuckDB acquisition runner masks, at landing, before the rows leave the machine
(``build_runners/_masking.py``); a dbt model, another engine, or no build at all writes rows
nothing masked. The Databricks and Snowflake emitters refuse an expose that declares masking nothing applies
(``iac/providers/databricks.py``, ``iac/providers/snowflake_governance.py``); Databricks reads its
reason from here, and Snowflake has no build that applies masking at all. On every other target an
acquisition build that surely treats no column, of a loader or a connector, is refused too
(:func:`masking_errors`). What may treat it (a dbt or SQL build, a setting of the connector,
code of the author's own) is accepted, and ``fluid validate`` and ``fluid plan`` print a note
(:func:`masking_notes`): ``fluid verify`` checks the landed values.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ..util.contract import (
    BuildOutputsError,
    build_output_exposes,
    builds_writing_expose,
    declares_external_producer,
    get_build_engine,
    get_expose_producer,
    is_duckdb_acquisition_build,
)
from ..util.excerpt import excerpt

#: The way on for a masking rule that a DuckDB acquisition build would drop.
MASKING_ERROR_FIX = "Give each masked output an acquisition build on DuckDB of its own."


def describe_writer(build: Mapping[str, Any]) -> str:
    engine = build.get("engine")
    parts = [f"engine {engine!r}" if engine else "no engine"]
    if build.get("pattern"):
        parts.append(f"pattern {build.get('pattern')!r}")
    return f"build {build.get('id')!r} ({', '.join(parts)})"


def _landed_by(build: Mapping[str, Any], contract: Any) -> List[Mapping[str, Any]]:
    """The exposes ``build`` lands, read as its runner reads them; none for a build that its
    runner refuses because the contract does not say which."""
    if not isinstance(contract, Mapping):
        return []
    try:
        if str(build.get("pattern") or "").strip().lower() == "acquisition":
            from ..build_runners._acquisition_common import landed_exposes

            engine = str(get_build_engine(build) or "").strip().lower().replace("_", "-")
            run = SimpleNamespace(contract=contract, build_id=build.get("id") or "unknown")
            return list(landed_exposes(run, engine))
        return list(build_output_exposes(contract, build))
    except BuildOutputsError:
        return []


def _rules_not_applied(build: Mapping[str, Any], contract: Any) -> str:
    """:func:`~fluid_build.build_runners._masking.rules_not_applied` of a DuckDB acquisition
    build, or why one of its rules cannot be read."""
    from ..build_runners._masking import MaskingPolicyError, rules_not_applied

    if not is_duckdb_acquisition_build(build):
        return ""
    try:
        return rules_not_applied(_landed_by(build, contract))
    except MaskingPolicyError as exc:
        return str(exc)


#: Whether an acquisition build that surely treats no column (:func:`_may_treat`) is refused
#: when an output of it declares masking. ``False`` makes it a note.
REFUSE_PLAIN_LOADERS = True

#: The targets whose emitter refuses a declared mask nothing applies, in its own words.
_REFUSING_CLOUDS = ("snowflake", "databricks")

#: A connector setting that changes or leaves out a value: single message transforms; Debezium's
#: column mask, truncate, include and exclude lists (``field.`` on MongoDB), custom converters,
#: post processors and snapshot selects; the field list of a JDBC sink; the query or pipeline of
#: a source; client interceptors and the field rules of a schema registry.
_TREATING_SETTING = re.compile(
    r"^(?:transforms|converters|post\.processors|snapshot\.select\.statement"
    r"|column\.(?:mask|truncate|include|exclude|blacklist|whitelist)"
    r"|field\.(?:exclude|renames|blacklist)|fields\.(?:whitelist|include)"
    r"|(?:query|(?:copy\.existing\.)?pipeline)\Z)"
    r"|interceptor\.classes|rule\.(?:executors|actions)"
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _treats(settings: Any) -> bool:
    """Whether a map of connector settings holds one that changes or leaves out a value."""
    return any(
        value not in (None, "") and _TREATING_SETTING.search(str(key))
        for key, value in _mapping(settings).items()
    )


def _own_connector(name: Any) -> bool:
    """Whether ``name`` is a connector class that forge-cli does not choose itself: what such a
    class does to a column cannot be known."""
    if not name:
        return False
    from ..build_runners.debezium.runner import SOURCE_CLASS_BY_KIND
    from ..build_runners.kafka_connect.iceberg_sink import ICEBERG_SINK_CLASS
    from ..build_runners.kafka_connect.runner import SINK_CONNECTOR_CLASS, SOURCE_CONNECTOR_CLASS

    known = (SOURCE_CLASS_BY_KIND, SOURCE_CONNECTOR_CLASS, SINK_CONNECTOR_CLASS)
    return str(name) not in {ICEBERG_SINK_CLASS, *(c for table in known for c in table.values())}


def _derives_sink(properties: Mapping[str, Any]) -> bool:
    """Whether the Kafka Connect runner derives an Iceberg sink for these ``properties``, which
    is what takes ``iceberg_catalog_overrides``."""
    from ..build_runners.kafka_connect.iceberg_sink_validation import iceberg_sink_plan

    read = {key: _mapping(properties.get(key)) for key in ("sink", "kafka-connect")}
    plan = iceberg_sink_plan({"engine": "kafka-connect", "properties": read})
    return plan is not None and plan.derives


def _dlt_treats(properties: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """A source module or a destination of the author's own."""
    settings = _mapping(properties.get("dlt"))
    destination = str(settings.get("destination") or "")
    own = "." in destination and not destination.startswith("dlt.destinations.")
    return bool(settings.get("source_module")) or own


def _meltano_treats(properties: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Stream maps of the tap, or of the Singer target that writes a platform."""
    from ..providers.local.planner import _binding_is_local

    connection = _mapping(_mapping(properties.get("source")).get("connection"))
    target = _mapping(_mapping(properties.get("meltano")).get("target_config"))
    return bool(connection.get("stream_maps")) or (
        bool(target.get("stream_maps")) and not _binding_is_local(exposure)
    )


def _airbyte_treats(properties: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Never: the runner gives an Airbyte connection no mappers."""
    return False


def _debezium_treats(properties: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """A treating setting or a connector of the author's own, on Kafka Connect. Debezium Server
    (``embedded``) gets neither ``extra_config`` nor ``connector_class``."""
    settings = _mapping(properties.get("debezium"))
    if _mapping(settings.get("deployment")).get("mode") == "embedded":
        return False
    return _treats(settings.get("extra_config")) or _own_connector(settings.get("connector_class"))


def _kafka_connect_treats(properties: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """A treating setting or a connector of the author's own, in what the runner sends: the sink
    connector's settings, and the whole ``connection`` of a source that forge-cli builds no JDBC
    or Debezium config for."""
    from ..build_runners.kafka_connect.runner import _JDBC_KINDS

    settings = _mapping(properties.get("kafka-connect"))
    source = _mapping(properties.get("source"))
    connector = settings.get("connector_class")
    sink = _mapping(settings.get("sink_connector_config"))
    sent: List[Any] = [sink]
    if _derives_sink(properties):
        sent.append(settings.get("iceberg_catalog_overrides"))
    if source.get("kind") not in _JDBC_KINDS and not str(connector or "").startswith(
        "io.debezium."
    ):
        sent.append(source.get("connection"))
    own = _own_connector(connector) or _own_connector(sink.get("connector.class"))
    return own or any(map(_treats, sent))


#: The loaders and connectors that land rows as the source has them, each with what tells that
#: a build of it may treat a column.
_TREATS = {
    "dlt": _dlt_treats,
    "meltano": _meltano_treats,
    "airbyte": _airbyte_treats,
    "debezium": _debezium_treats,
    "kafka-connect": _kafka_connect_treats,
}


def _may_treat(build: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Whether something in ``build`` can treat a column of ``exposure`` before it lands: any
    build but an acquisition build of :data:`_TREATS`, and one of those whose entry says so."""
    if str(build.get("pattern") or "").strip().lower() != "acquisition":
        return True
    treats = _TREATS.get(str(get_build_engine(build) or "").strip().lower())
    return treats is None or treats(_mapping(build.get("properties")), exposure)


def _loads_locally(build: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Whether ``exposure`` is a local output and ``build`` one that neither masks at landing nor
    is run by the local provider, which checks what it writes (``planner.local_masking``)."""
    from ..providers.local.planner import _binding_is_local, _writes_locally

    return (
        _binding_is_local(exposure)
        and not is_duckdb_acquisition_build(build)
        and not _writes_locally(build)
    )


def _guesses_outputs(build: Mapping[str, Any], contract: Any) -> bool:
    """Whether what ``build`` fills is a guess: a connector build that names no output, where
    the contract does not say otherwise which one it fills."""
    engine = str(get_build_engine(build) or "").strip().lower()
    if engine not in ("debezium", "kafka-connect") or build.get("outputs"):
        return False
    return not _landed_by(build, contract)


def _outputs_of(build: Mapping[str, Any], contract: Any) -> List[Mapping[str, Any]]:
    """The exposes ``build`` fills. The Debezium and Kafka Connect runners ask for no output, so
    such a build that names none beside several exposes runs too: it may fill each expose that
    no build names."""
    if not _guesses_outputs(build, contract):
        return _landed_by(build, contract)
    builds = _mapping(contract).get("builds")
    named = [
        output
        for other in (builds if isinstance(builds, list) else [])
        if isinstance(other, Mapping) and isinstance(other.get("outputs"), list)
        for output in other["outputs"]
    ]
    exposes = _mapping(contract).get("exposes")
    return [
        expose
        for expose in (exposes if isinstance(exposes, list) else [])
        if isinstance(expose, Mapping)
        and expose.get("exposeId") not in named
        and expose.get("kind") != "data_profile"
    ]


def _unmasked_outputs(
    build: Mapping[str, Any], contract: Any
) -> List[Tuple[Mapping[str, Any], List[str]]]:
    """Each output of ``build`` whose declared masking it surely does not apply, with the
    columns: on any target, for any ``fluidVersion``."""
    exposes = _mapping(contract).get("exposes")
    masked = isinstance(exposes, list) and any(
        declared_masking_columns(_mapping(expose)) is not None for expose in exposes
    )
    # Without masking there is nothing to refuse, and nothing more is read of the build.
    if not masked or not REFUSE_PLAIN_LOADERS or is_duckdb_acquisition_build(build):
        return []
    found = []
    for exposure in _outputs_of(build, contract):
        columns = declared_masking_columns(exposure)
        if columns is None or declares_external_producer(exposure) or _may_treat(build, exposure):
            continue
        found.append((exposure, columns))
    return found


def _duckdb_can(build: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Whether an acquisition build on DuckDB can read what ``build`` reads, the way it reads
    it, apply the rules of ``exposure`` and fill it."""
    from ..build_runners._acquisition_destination import refused_destination
    from ..build_runners._masking import MaskingPolicyError, masking_rules
    from ..build_runners.duckdb.runner import _EXT_BY_KIND
    from ..providers._iceberg_catalog import is_iceberg_format
    from ..providers.local.planner import _binding_is_local

    source = _mapping(_mapping(build.get("properties")).get("source"))
    binding = _mapping(exposure.get("binding"))
    if str(source.get("kind")) not in _EXT_BY_KIND or is_iceberg_format(binding.get("format")):
        return False
    # Appending is for a file on this machine and a BigQuery table: an object is replaced whole.
    mode = str(source.get("mode") or "full_refresh")
    appends = _binding_is_local(exposure) or binding.get("format") == "bigquery_table"
    if mode != "full_refresh" and not (mode == "incremental_append" and appends):
        return False
    try:
        masking_rules(exposure)
    except MaskingPolicyError:
        return False
    # A platform or a bucket that is still a variable is told when the build runs.
    named = f"{binding.get('platform')} {_mapping(binding.get('location')).get('bucket')}"
    return "{{" in named or not refused_destination([exposure], 1)


_DLT_SOURCE = "a source of your own (properties.dlt.source_module) that masks them"


def _way_out(build: Mapping[str, Any], exposures: Sequence[Mapping[str, Any]]) -> str:
    """What to change so that the columns of ``exposures`` are treated."""
    if all(_duckdb_can(build, exposure) for exposure in exposures):
        return (
            "Land each masked output with an acquisition build on DuckDB of its own, which "
            "masks at landing."
        )
    engine = str(get_build_engine(build) or "").strip().lower()
    properties = _mapping(build.get("properties"))
    how = f"land them with a dlt build with {_DLT_SOURCE}"
    if engine == "dlt":
        how = f"mask them in {_DLT_SOURCE}"
    elif engine == "meltano":
        how = (
            "mask them with stream_maps in properties.source.connection (a tap built on the "
            "Singer SDK reads them)"
        )
    elif engine == "debezium":
        how = (
            "mask them with column.mask... or column.truncate... in "
            "properties.debezium.extra_config, which goes to Kafka Connect (deployment.mode "
            "bring-your-own or managed; Debezium Server gets no extra_config)"
        )
    elif engine == "kafka-connect" and (
        _derives_sink(properties)
        or _mapping(properties.get("kafka-connect")).get("sink_connector_config")
    ):
        how = (
            "mask them with transforms in properties.kafka-connect.sink_connector_config (with "
            "iceberg_sink_enabled: true where forge-cli derives the sink)"
        )
    return (
        "An acquisition build on DuckDB cannot do that here. Keep policy.privacy.masking and "
        f"{how}."
    )


def _loader_problem(
    build: Mapping[str, Any], contract: Any, left_to: Sequence[str] = ()
) -> Optional[Tuple[str, str]]:
    """``(why, way out)`` when ``build`` may not write its outputs: one of them declares masking
    that nothing in it applies. Exposes on a cloud of ``left_to`` are not looked at."""
    from .provider_match import is_cloud

    found = [
        (exposure, columns)
        for exposure, columns in _unmasked_outputs(build, contract)
        if not any(is_cloud(exposure.get("binding"), cloud) for cloud in left_to)
    ]
    if not found:
        return None
    named = ", ".join(f"{e.get('exposeId')} ({', '.join(columns)})" for e, columns in found)
    why = (
        f"{describe_writer(build)} lands its rows as the source has them, and nothing would apply "
        f"policy.privacy.masking of {named}."
    )
    way = _way_out(build, [exposure for exposure, _columns in found])
    builds = _mapping(contract).get("builds")
    if isinstance(builds, list) and len(builds) == 2 and _guesses_outputs(build, contract):
        # What it may fill is all that is wrong: either build can say it.
        way += " Or name the `outputs` of one of the two builds."
    return why, way


def plain_loader_problem(build: Mapping[str, Any], contract: Any) -> Optional[str]:
    """Why ``build`` may not run, or ``None``: it is a loader or a connector that treats no
    column, and one of its outputs declares masking. The dispatcher of the acquisition runners
    asks here, for every target."""
    problem = _loader_problem(build, contract)
    return " ".join(problem) if problem else None


def _left_to_the_emitters(contract: Any, validating: bool) -> Tuple[str, ...]:
    """The clouds whose emitter refuses the expose itself, so this gate says nothing about it.
    ``fluid validate`` asks every emitter; plan and apply ask the one of the cloud they build
    for, so a contract on two clouds is refused here."""
    if validating:
        return _REFUSING_CLOUDS
    from .provider_match import canonical_cloud

    exposes = _mapping(contract).get("exposes")
    bound = {
        canonical_cloud(_mapping(_mapping(expose).get("binding")).get("platform"))
        for expose in (exposes if isinstance(exposes, list) else [])
    } - {"", "local"}
    return tuple(cloud for cloud in _REFUSING_CLOUDS if bound == {cloud})


def masking_error_findings(contract: Any, *, validating: bool = False) -> List[Tuple[str, str]]:
    """``(error, fix)`` for each build that would drop a masking rule of one of its outputs,
    which its runner refuses: ``fluid validate`` (``validating``) and every command that plans
    or applies say it before."""
    builds = contract.get("builds") if isinstance(contract, Mapping) else None
    left_to = _left_to_the_emitters(contract, validating)
    found: List[Tuple[str, str]] = []
    for position, build in enumerate(builds if isinstance(builds, list) else []):
        if not isinstance(build, Mapping):
            continue
        reason = _rules_not_applied(build, contract)
        if reason:
            error = f"builds[{position}]: build {str(build.get('id'))!r}: {reason}"
            found.append((error, MASKING_ERROR_FIX))
        problem = _loader_problem(build, contract, left_to)
        if problem:
            why, way = problem
            found.append((f"builds[{position}]: {why} {way}", way))
    return found


def masking_errors(contract: Any, *, validating: bool = False) -> List[str]:
    """The error text of each :func:`masking_error_findings` entry."""
    return [error for error, _fix in masking_error_findings(contract, validating=validating)]


def masking_unapplied_reason(
    exposure: Mapping[str, Any], builds: Any, contract: Any = None
) -> Optional[str]:
    """Why no mask would be applied to this expose's rows, or ``None`` when one is.

    ``policy.privacy.masking`` is applied by the DuckDB acquisition runner at landing, before
    the rows leave the machine (``build_runners/_masking.py``), so it holds on a table only
    when every build that writes the table is such a build (``is_duckdb_acquisition_build``).
    A dbt model, another engine, or no build at all writes rows nothing masked. Such a build
    treats the rows of all its outputs with the rules of the first: with the ``contract``
    given, one that would drop a rule is a reason too.
    """
    writers = builds_writing_expose(exposure.get("exposeId"), builds)
    if not writers:
        return "no build writes it, so nothing would apply the mask."
    unmasked = [build for build in writers if not is_duckdb_acquisition_build(build)]
    if not unmasked:
        dropped = [reason for build in writers if (reason := _rules_not_applied(build, contract))]
        return dropped[0] if dropped else None
    return (
        f"{', '.join(describe_writer(build) for build in unmasked)} "
        f"{'writes' if len(unmasked) == 1 else 'write'} it and applies no mask."
    )


#: Where a DuckDB acquisition build lands masked rows: S3 on AWS, a BigQuery load on GCP.
_ACQUISITION_HINT = " An acquisition build on DuckDB applies it at landing."


def declared_masking_columns(exposure: Mapping[str, Any]) -> Optional[List[str]]:
    """The columns ``policy.privacy.masking`` names, or ``None`` when it declares nothing.

    Names only, never values. A declaration that names no column (a malformed one) comes back
    as an empty list: it is declared, so it is not nothing.
    """
    from .._forge_extensions import refuse_unread

    refuse_unread(exposure)
    policy = exposure.get("policy")
    privacy = policy.get("privacy") if isinstance(policy, Mapping) else None
    masking = privacy.get("masking") if isinstance(privacy, Mapping) else None
    if not masking:
        return None
    columns: List[str] = []
    for rule in masking if isinstance(masking, list) else []:
        name = rule.get("column") if isinstance(rule, Mapping) else None
        if isinstance(name, str) and name and name not in columns:
            columns.append(name)
    return columns


def _noted_cloud(binding: Any) -> Optional[str]:
    """``aws`` or ``gcp`` for a binding one of those emitters writes, else ``None``.

    The tests the emitters filter ``exposes[]`` with: ``is_cloud`` for AWS and Snowflake, and
    the GCP ownership helper (platform gcp, or no cloud named) for GCP, which also needs a
    target the GCP emitter writes, so an expose naming no cloud at all (a local file, say) is
    not taken for a GCP one. Function-local imports keep the emitters off the cold path.
    """
    from .provider_match import is_cloud

    if not isinstance(binding, Mapping):
        return None
    if is_cloud(binding, "aws"):
        return "aws"
    from .providers import gcp as _gcp
    from .providers import gcp_governance as _gov

    if _gov.gcp_owned(binding) and (
        is_cloud(binding, "gcp") or _gcp.resolve_gcp_target(binding) is not None
    ):
        return "gcp"
    return None


def _is_applied(
    exposure: Mapping[str, Any], cloud: str, writers: Sequence[Any], builds: Any
) -> bool:
    """Whether a build that writes the expose applies its masking: some build writes it, and
    every writer is one that does."""
    return bool(writers) and masking_unapplied_reason(exposure, builds) is None


def _unapplied_text(
    index: int,
    exposure: Mapping[str, Any],
    cloud: str,
    columns: Sequence[str],
    writers: Sequence[Any],
) -> Tuple[str, str]:
    """``(note, fix)`` for one expose whose declared masking nothing applies."""
    named = f" ({', '.join(columns)})" if columns else ""
    who = (
        "The build that writes this expose must treat these columns"
        if writers
        else "No build in this contract writes this expose: whatever lands its rows must "
        "treat these columns"
    )
    where = "the build that writes this expose" if writers else "whatever lands its rows"
    fix = f"Treat these columns in {where}"
    fix += (
        ", or land it with an acquisition build on DuckDB where the platform has one; "
        "fluid verify checks the landed values."
    )
    note = (
        f"exposes[{exposure.get('exposeId') or index}]: {cloud} does not apply the declared "
        f"policy.privacy.masking{named}. {who}; fluid verify checks the landed values."
        + _ACQUISITION_HINT
    )
    return note, fix


def _local_finding(
    index: int, exposure: Mapping[str, Any], columns: Sequence[str], contract: Mapping[str, Any]
) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` for a local expose whose masking the build that writes it may apply, which
    forge-cli cannot know. One that certainly does not is refused (:func:`masking_errors`)."""
    builds = contract.get("builds")
    noted = [
        build
        for build in (builds if isinstance(builds, list) else [])
        if isinstance(build, Mapping)
        and (_may_treat(build, exposure) or not REFUSE_PLAIN_LOADERS)
        and _loads_locally(build, exposure)
        and any(landed is exposure for landed in _landed_by(build, contract))
    ]
    if not noted:
        return None
    return _unapplied_text(index, exposure, "the local target", columns, noted)


#: The ids of the hook that sounds as if it changed values; ``tokenize`` is its old name.
_TOKENIZE_HOOKS = ("tokenize_pii", "tokenize")


def _hook_finding(index: int, build: Any) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` for a build whose ``preLand`` names ``tokenize_pii``, which only looks."""
    properties = build.get("properties") if isinstance(build, Mapping) else None
    names = properties.get("preLand") if isinstance(properties, Mapping) else None
    named = [n for n in names if n in _TOKENIZE_HOOKS] if isinstance(names, list) else []
    if not named:
        return None
    fix = "Declare policy.privacy.masking with the strategy tokenize for each column to change."
    return (
        f"builds[{index}].properties.preLand: {named[0]} names the columns that look like personal "
        f"data, in a sample of the landed rows. It changes no value. {fix}",
        fix,
    )


def _outside_producer(exposure: Mapping[str, Any]) -> Optional[str]:
    """Who writes the records of an expose marked ``producer: {kind: external}``, for a message;
    ``None`` without the marker. No build writes such an expose, whatever its ``outputs`` leave
    open: the schema refuses the marker beside a build that names it."""
    if not declares_external_producer(exposure):
        return None
    system = (get_expose_producer(exposure) or {}).get("system")
    named = f" ({excerpt(system)})" if isinstance(system, str) and system else ""
    return f"the producer outside forge-cli that writes this expose{named}"


def _elsewhere_finding(
    index: int, exposure: Mapping[str, Any], columns: Sequence[str], builds: Any
) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` for an expose on a target that forge-cli never masks for: a topic, a
    pgvector or Postgres table, Azure, or ``other``, and one on any target whose records a
    producer outside forge-cli writes. A DuckDB acquisition build that names one lands its file
    only, and another stage delivers the port from it."""
    from .provider_match import is_cloud

    binding = exposure.get("binding")
    platform = binding.get("platform") if isinstance(binding, Mapping) else None
    if not isinstance(platform, str) or any(is_cloud(binding, c) for c in _REFUSING_CLOUDS):
        return None
    writers = [
        build
        for build in builds_writing_expose(exposure.get("exposeId"), builds)
        if not is_duckdb_acquisition_build(build)
    ]
    who = _outside_producer(exposure) or (
        "the build that writes this expose" if writers else "whatever delivers its rows"
    )
    named = f" ({', '.join(columns)})" if columns else ""
    fix = f"Treat these columns in {who}, and look at the delivered values."
    return (
        f"exposes[{exposure.get('exposeId') or index}]: nothing in forge-cli applies the declared "
        f"policy.privacy.masking{named} on {platform.strip().lower()}. {fix}",
        fix,
    )


def _expose_finding(
    index: int, exposure: Any, contract: Mapping[str, Any]
) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` when ``exposure`` declares masking that nothing applies: a cloud table, or
    a local output of a build that may treat the columns itself."""
    if not isinstance(exposure, Mapping):
        return None
    columns = declared_masking_columns(exposure)
    if columns is None:
        return None
    if declares_external_producer(exposure):
        return _elsewhere_finding(index, exposure, columns, contract.get("builds"))
    cloud = _noted_cloud(exposure.get("binding"))
    if cloud is None:
        from ..providers.local.planner import _binding_is_local

        if _binding_is_local(exposure):
            return _local_finding(index, exposure, columns, contract)
        return _elsewhere_finding(index, exposure, columns, contract.get("builds"))
    builds = contract.get("builds")
    writers = builds_writing_expose(exposure.get("exposeId"), builds)
    if _is_applied(exposure, cloud, writers, builds):
        return None
    return _unapplied_text(index, exposure, cloud, columns, writers)


def masking_findings(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(note, fix)`` for each AWS or GCP expose whose declared masking may go unapplied, and for
    each local one whose build may apply it itself. One on any other target gets a note too
    (:func:`_elsewhere_finding`). One that a build is refused for (:func:`masking_errors`) gets
    none off this machine: the refusal says it.

    ``policy.privacy.masking`` holds on a cloud table only when forge-cli's DuckDB acquisition
    runner lands it. So an expose is reported when no build in the contract writes it, or when
    any build writing it is not such a build (:func:`masking_unapplied_reason`). Databricks and
    Snowflake are not here: they refuse the declaration.

    A note, not a warning: the contract is accepted and the module is emitted as before, and
    ``fluid validate --strict`` (which ``fluid ship`` runs) does not fail on a note. A build
    whose ``preLand`` names ``tokenize_pii`` gets one too: the hook changes no value.
    """
    from ..providers.local.planner import _binding_is_local

    builds = contract.get("builds")
    refused = {
        id(exposure)
        for build in (builds if isinstance(builds, list) else [])
        if isinstance(build, Mapping)
        for exposure, _columns in _unmasked_outputs(build, contract)
        if not _binding_is_local(exposure)
    }
    found = [
        _expose_finding(index, exposure, contract)
        for index, exposure in enumerate(contract.get("exposes") or [])
        if id(exposure) not in refused
    ]
    found += [_hook_finding(index, build) for index, build in enumerate(builds or [])]
    return [finding for finding in found if finding is not None]


def masking_notes(contract: Mapping[str, Any]) -> List[str]:
    """The note text of each :func:`masking_findings` entry."""
    return [note for note, _fix in masking_findings(contract)]
