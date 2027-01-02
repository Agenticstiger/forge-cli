# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Pure compiler for the opt-in Flink Operator / Iceberg lane.

The runtime remains external. Compilation never contacts Kubernetes, a catalog,
or a registry, and unsupported capabilities fail before deployment.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit

import jsonschema

from fluid_build._forge_extensions import STREAMS
from fluid_build._schema_versions import from_08_on
from fluid_build.providers._iceberg_catalog import (
    catalog_kind_info,
    resolve_iceberg_catalog,
)
from fluid_build.providers._iceberg_catalog_auth import FORBIDDEN_TEXT_PATTERN, parse_catalog_auth
from fluid_build.providers._sql_safety import quote_ansi_string_literal, validate_ident
from fluid_build.schema_manager import describe_schema_errors, schema_validator
from fluid_build.streaming.mapping import (
    SOURCE_ALIAS,
    SOURCE_TABLE,
    bind_by_name,
    compile_select,
    parse_stream,
)
from fluid_build.streaming.rules import (
    SQL_BUILD_REASON,
    CompiledRule,
    declared_by,
    parse_dead_letter,
    plan_rules,
    refuse_policies,
    refuse_unenforced,
    refuse_ungranted_access,
    sensitive_columns,
    without_rules,
)
from fluid_build.streaming.types import LogicalType, columns_sql, parse_fields
from fluid_build.util.contract import is_externally_run_build, is_lakeflow_build

#: The schema the managed lane arrived in. On an older contract
#: ``parameters.flink`` stays what it was: free-form settings of a job that
#: runs elsewhere, which forge-cli does not read.
_MANAGED_SINCE = "0.7.7"
#: What the rendered FlinkDeployment fixes or defaults, whatever the contract says.
#: The digest covers the rendered spec, so changing one names a new ConfigMap.
_FLINK_VERSION = "v1_20"
_JAR_URI = "local:///opt/flink/usrlib/forge-sql-runner.jar"
_ENTRY_CLASS = "io.fluid.forge.ForgeSqlRunner"
_DEFAULT_PARALLELISM = 1
_DEFAULT_TASK_SLOTS = 2
_DEFAULT_IDLE_TIMEOUT_MS = 60000
_DEFAULT_CHECKPOINT_INTERVAL_MS = 10000
_DEFAULT_CHECKPOINT_TIMEOUT_MS = 120000
_DEFAULT_JOB_MANAGER_MEMORY = "1024m"
_DEFAULT_TASK_MANAGER_MEMORY = "2048m"
#: Stands for the ConfigMap's name inside the spec the digest is taken of: the name
#: is made from the digest, so it cannot be in what the digest covers.
_CONFIGMAP_PLACEHOLDER = "<configmap>"
#: Products whose own properties.sql the operator lets apply deploy
#: (streaming.policy.refuse_unless_contract_sql_allowed). Defined here, not in
#: streaming.policy, because validate reaches this module and must not import
#: build_runners.
CONTRACT_SQL_ALLOWLIST_ENV = "FLUID_FLINK_CONTRACT_SQL_ALLOWLIST"
#: The computed millisecond copy of an event-time column finer than milliseconds.
_ROWTIME_COLUMN = "__rowtime"
#: What a build that checks column rules adds. The source table also reads the topic,
#: partition and offset of each record, a view over it adds them to the output's columns,
#: and the rows that fail a rule go to a Kafka table beside the Iceberg one, in the same
#: statement set, so the source is read once.
_ROWS_VIEW = "forge_rows"
_DEAD_LETTER_TABLE = "forge_dead_letter"
_ROW_METADATA = (
    ("__topic", "STRING", "topic"),
    ("__partition", "INT", "partition"),
    ("__offset", "BIGINT", "offset"),
)
_RESERVED_NAMES = frozenset(name for name, _, _ in _ROW_METADATA)
_NAME = r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
_TEXT = {"type": "string", "minLength": 1}
_POSITIVE = {"type": "integer", "minimum": 1}
_BASE_CONFIG: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["management", "source"],
    "properties": {
        "management": {"const": "operator"},  # config_schema() names the registered targets
        "source": {
            "type": "object",
            "additionalProperties": False,
            "required": ["bootstrapServers", "groupId"],
            "properties": {
                "bootstrapServers": _TEXT,
                "groupId": _TEXT,
                "schemaRegistryUrl": _TEXT,
                "startupMode": {"enum": ["earliest-offset", "group-offsets"]},
                "eventTime": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["column", "delaySeconds"],
                    "properties": {
                        "column": _TEXT,
                        "delaySeconds": {"type": "integer", "minimum": 0},
                    },
                },
            },
        },
        "catalogAuth": {"type": "object"},
        "catalogProperties": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "s3.endpoint": _TEXT,
                "s3.path-style-access": {"enum": ["true", "false"]},
                "client.region": _TEXT,
            },
        },
        "maxSnapshotAgeSeconds": _POSITIVE,
    },
}


_OPERATOR_PROPERTIES: dict[str, Any] = {
    "deployment": {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "name",
            "namespace",
            "context",
            "image",
            "serviceAccount",
            "checkpointUri",
            "savepointUri",
            "haUri",
        ],
        "properties": {
            "name": {"type": "string", "pattern": _NAME},
            "namespace": {"type": "string", "pattern": _NAME},
            "serviceAccount": {"type": "string", "pattern": _NAME},
            "context": _TEXT,
            "image": {"type": "string", "pattern": r"^[^\s]+@sha256:[0-9a-f]{64}$"},
            "checkpointUri": _TEXT,
            "savepointUri": _TEXT,
            "haUri": _TEXT,
            "parallelism": _POSITIVE,
            "checkpointIntervalMs": {"type": "integer", "minimum": 1000},
            "checkpointTimeoutMs": {"type": "integer", "minimum": 1000},
            "idleTimeoutMs": _POSITIVE,
            "state": {"enum": ["running", "suspended"]},
            "secretRefs": {
                "type": "array",
                "uniqueItems": True,
                "items": {"type": "string", "pattern": _NAME},
            },
            "jobManagerMemory": {"type": "string", "pattern": r"^[1-9][0-9]*[mg]$"},
            "taskManagerMemory": {"type": "string", "pattern": r"^[1-9][0-9]*[mg]$"},
            "taskSlots": _POSITIVE,
        },
    },
}


@dataclass(frozen=True)
class FlinkArtifacts:
    build_id: str
    expose_id: str
    digest: str
    statements: tuple[str, ...]
    resources: tuple[dict[str, Any], ...]
    target_fields: tuple[tuple[str, LogicalType], ...]
    #: Which target rendered it, and the plan action that deploys it.
    target: str = "operator"
    provider: str = "flink-operator"
    op: str = "flink.reconcile"
    state_impact: str = "savepoint upgrade; no automatic reset or table replacement"
    #: Session settings a target applies before the statements (``SET key = value``), and
    #: what else it binds into the plan action (the gateway and the job name). The operator
    #: has neither, so its plan action keeps the bytes it always had.
    settings: tuple[tuple[str, str], ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)
    #: The topic that takes the rows failing a column rule, when the build checks any: the
    #: operator's policy is asked for it at apply, verify and diff.
    dead_letter_topic: str | None = None

    @property
    def sql(self) -> str:
        return ";\n\n".join(self.statements) + ";\n"

    def plan_action(self, step: int) -> dict[str, Any]:
        return {
            "step": step,
            "action_id": self.build_id,
            "provider": self.provider,
            "depends_on": [],
            "op": self.op,
            "action_type": self.op,
            "id": self.build_id,
            "payload": {
                "artifactDigest": self.digest,
                "resources": list(self.resources),
                "stateImpact": self.state_impact,
                **self.extra,
            },
        }


def managed_config(build: Mapping[str, Any]) -> Mapping[str, Any] | None:
    props = build.get("properties")
    parameters = props.get("parameters") if isinstance(props, Mapping) else None
    if not isinstance(parameters, Mapping) or "flink" not in parameters:
        return None
    cfg = parameters["flink"]
    if not isinstance(cfg, Mapping):
        raise ValueError("parameters.flink must be an object")
    if not is_externally_run_build(build):
        raise ValueError("parameters.flink requires engine: flink or language: flink_sql")
    return cfg


def client_region(cfg: Mapping[str, Any], binding_region: Any = None) -> Any:
    """The region a managed job gives its S3 and catalog clients: its own
    ``catalogProperties.client.region``, before the region of the binding it writes.

    The sovereignty checks read it here too (``policy.sovereignty.client_regions``)."""
    given = cfg.get("catalogProperties")
    own = given.get("client.region") if isinstance(given, Mapping) else None
    return own or binding_region


def lane_settings(cfg: Any) -> list[str]:
    """The members of ``parameters.flink`` that only a target of the managed lane reads."""
    if not isinstance(cfg, Mapping):
        return []
    known = {key for target in _TARGETS.values() for key in config_schema(target)["properties"]}
    return sorted((set(cfg) & known) - {"management"})


def _runs_on_flink(build: Mapping[str, Any]) -> bool:
    """Whether the build is a Flink job: ``engine: flink`` or ``language: flink_sql``."""
    return is_externally_run_build(build) and not is_lakeflow_build(build)


#: What ``fluid validate`` and every command that compiles the job say where Forge would run it.
_ONLY_WITH = f"flinkManagement in extensions.{STREAMS} (operator or session)"


def _without_management(build: Mapping[str, Any], settings: list[str]) -> str:
    """Why a 0.8.0 build that sets the managed lane up, and names no way to run it, is refused."""
    name, these = build.get("id"), ", ".join(settings)
    return (
        f"Build {name}: parameters.flink has {these}, which only Forge's managed Flink lane "
        f"reads, and Forge runs the job only with {_ONLY_WITH}. Add it at "
        f"builds[{name}].extensions.{STREAMS} and list the extension in requiredExtensions. For "
        f"a job that somebody else runs, take {these} out of "
        f"builds[{name}].properties.parameters.flink, or move them where that runner reads them."
    )


def why_sql_is_missing(contract: Any, build: Any) -> str | None:
    """What to say of the ``sql`` that ``build``, of a written 0.8.0 ``contract``, lacks, when it
    is a Flink job that may do without it: it reads a stream or sets the managed lane up, and no
    ``flinkManagement`` says that Forge runs it. ``None`` for any other build."""
    if not isinstance(contract, Mapping) or not from_08_on(contract.get("fluidVersion")):
        return None
    if not isinstance(build, Mapping) or not _runs_on_flink(build):
        return None
    extensions, props = build.get("extensions"), build.get("properties")
    held = extensions.get(STREAMS) if isinstance(extensions, Mapping) else None
    held = held if isinstance(held, Mapping) else {}
    parameters = props.get("parameters") if isinstance(props, Mapping) else None
    flink = parameters.get("flink") if isinstance(parameters, Mapping) else None
    if "flinkManagement" in held or (isinstance(flink, Mapping) and "management" in flink):
        return None
    if "stream" not in held and not lane_settings(flink):
        return None
    return (
        "sql is missing and nothing stands in for it. A Flink job may do without sql only where "
        f"Forge runs it, which takes {_ONLY_WITH}. Add it, or, for a job that somebody else "
        "runs, write properties.sql."
    )


def lane_config(contract: Mapping[str, Any], build: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """``parameters.flink`` of a build that opts in to the managed lane of ``contract``, which has
    the form for the engines; ``None`` for any other build.

    Before 0.8.0 the block itself opts in (:func:`managed_config`). From 0.8.0 ``parameters`` takes
    any setting of any tool, and only ``flinkManagement`` of Forge's streams extension does:
    :func:`fluid_build._forge_extensions.for_engines` puts it at ``parameters.flink.management``,
    which the contract itself may not write. A Flink build that has settings of the lane
    (:func:`lane_settings`) and no ``flinkManagement`` is in the lane all the same, as in 0.7.7,
    so that :func:`compile_build` refuses it: a job that nothing runs is never passed over."""
    if not managed_lane_enabled(contract):
        return None
    if from_08_on(contract.get("fluidVersion")):
        props = build.get("properties")
        parameters = props.get("parameters") if isinstance(props, Mapping) else None
        flink = parameters.get("flink") if isinstance(parameters, Mapping) else None
        if not isinstance(flink, Mapping):
            return None
        if "management" not in flink and not (_runs_on_flink(build) and lane_settings(flink)):
            return None
    return managed_config(build)


def managed_lane_enabled(contract: Mapping[str, Any]) -> bool:
    """Whether the contract declares a bundled schema that has the managed lane.

    Only an exact bundled version counts. An unknown, prerelease or padded
    ``fluidVersion`` was never checked against a schema that has the lane,
    and ``fluid verify`` would otherwise reach the cluster for it.
    """
    # Local import: schema_manager imports this module lazily, so a module-level
    # import here would make the cycle real the day either side stops deferring.
    from fluid_build.schema_manager import FluidSchemaManager, SchemaVersion

    version = contract.get("fluidVersion")
    if not isinstance(version, str) or version not in FluidSchemaManager.BUNDLED_VERSIONS:
        return False
    # From 0.8.0 the parts of the lane reach it through Forge's streams extension.
    return SchemaVersion.parse(_MANAGED_SINCE) <= SchemaVersion.parse(version)


def managed_builds(contract: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if not managed_lane_enabled(contract):
        return []
    return [
        build
        for build in contract.get("builds") or []
        if isinstance(build, Mapping) and lane_config(contract, build) is not None
    ]


def _url(value: str, label: str, schemes: tuple[str, ...] = ("http", "https")) -> None:
    if "\\" in value:  # Python and Java split such a URL into different hosts
        raise ValueError(f"{label}: a backslash is not allowed in a URL")
    parsed = urlsplit(value)
    if parsed.scheme not in schemes or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"{label}: expected a {schemes} URI without inline credentials")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label}: query/fragment is not supported")


def _options(options: Mapping[str, str]) -> str:
    return ",\n  ".join(
        f"{quote_ansi_string_literal(k)} = {quote_ansi_string_literal(v)}"
        for k, v in sorted(options.items())
    )


def _properties(statements: tuple[str, ...], inserts: int = 1) -> str:
    def escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")

    # `inserts` names how many of the last statements are INSERTs run as one statement set;
    # a build with one INSERT writes no such line, so its file is what it always was.
    head = f"count={len(statements)}\n" + (f"inserts={inserts}\n" if inserts > 1 else "")
    return head + "".join(
        f"statement.{i}={escape(statement)}\n" for i, statement in enumerate(statements)
    )


def compile_build(contract: Mapping[str, Any], build: Mapping[str, Any]) -> FlinkArtifacts:
    cfg = managed_config(build)
    if cfg is None:
        raise ValueError("This Flink build is externally managed; opt in with parameters.flink")
    if "management" not in cfg and from_08_on(contract.get("fluidVersion")):
        raise ValueError(_without_management(build, lane_settings(cfg)))
    source = cfg.get("source")
    moved = (
        sorted({"topic", "format", "schema"} & set(source)) if isinstance(source, Mapping) else []
    )
    if moved:
        raise ValueError(
            f"parameters.flink.source.{moved[0]}: the topic, format and schema of the records "
            "are declared in properties.stream; parameters.flink.source keeps the connection"
        )
    # schema_validator, so that a pattern ends at the end of the value, not
    # before a trailing newline as jsonschema's own re.search lets it.
    if cfg.get("management") not in _TARGETS:
        # Names the accepted values, never the one given: it might be a pasted credential.
        raise ValueError(f"parameters.flink.management: must be one of {sorted(_TARGETS)}")
    target = target_for(cfg)
    validator = schema_validator(config_schema(target), default=jsonschema.Draft202012Validator)
    errors = list(validator.iter_errors(cfg))
    if errors:
        # Names the keys and the allowed values, never a value from the contract:
        # an invalid value might be a pasted credential.
        raise ValueError("; ".join(describe_schema_errors(errors, prefix="parameters.flink")))
    neutral = _build_neutral(contract, build, cfg, target)
    return target.render(contract, build, cfg, neutral)


def _build_neutral(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    cfg: Mapping[str, Any],
    flink_target: "FlinkTarget",
) -> NeutralBuild:
    """Everything every target shares: the checks on the contract and the statements.

    Nothing here reads a key that belongs to one target; ``target.check`` is where a
    target judges its own keys.
    """
    source = cfg["source"]
    if not managed_lane_enabled(contract):
        raise ValueError(f"Managed Flink needs schema {_MANAGED_SINCE} or later")
    bid = build.get("id")
    if not isinstance(bid, str) or not bid:
        raise ValueError("Managed Flink requires a build id")
    if (build.get("execution") or {}).get("trigger", {}).get("type") != "continuous":
        raise ValueError(f"Flink build {bid}: execution.trigger.type must be continuous")
    outputs = build.get("outputs")
    if not isinstance(outputs, list) or len(outputs) != 1:
        raise ValueError(f"Flink build {bid}: declare exactly one Iceberg output")
    targets = [
        (i, e)
        for i, e in enumerate(contract.get("exposes") or [])
        if e.get("exposeId") == outputs[0]
    ]
    if len(targets) != 1:
        raise ValueError(f"Flink build {bid}: output must identify one expose")
    index, target_expose = targets[0]
    props_early = build.get("properties")
    declared = declared_by(
        target_expose,
        index,
        props_early.get("stream") if isinstance(props_early, Mapping) else None,
        bid,
    )
    refuse_policies(declared)
    refuse_ungranted_access(contract, outputs[0], bid)
    binding = target_expose.get("binding") or {}
    if binding.get("format") != "iceberg":
        raise ValueError(f"Flink build {bid}: output format must be iceberg")
    resolved = resolve_iceberg_catalog(binding)
    kind = catalog_kind_info(resolved.kind)
    if not kind.speaks_rest:
        raise ValueError("Managed Flink currently supports Iceberg REST-family catalogs only")
    if not resolved.uri or not resolved.warehouse:
        raise ValueError("Iceberg REST binding requires uri and warehouse")
    _url(resolved.uri, "catalog.uri")
    if kind.warehouse_is_name and "://" in resolved.warehouse:
        raise ValueError("This REST catalog requires a warehouse name, not a storage URI")
    if kind.warehouse_is_name:
        raise ValueError("Managed Flink currently requires an explicit S3 warehouse URI")
    _url(resolved.warehouse, "Iceberg warehouse", ("s3",))
    table_parts = resolved.fq_table.split(".")
    if len(table_parts) != 2 or "None" in table_parts:
        raise ValueError("Iceberg target requires one namespace/database and table")
    namespace, table = (validate_ident(x) for x in table_parts)
    fields = parse_fields(
        (target_expose.get("contract") or {}).get("schema"),
        path=f"exposes[{index}].contract.schema",
    )
    props = build.get("properties") or {}
    if "stream" not in props:
        raise ValueError(
            f"Flink build {bid}: managed Flink reads the records properties.stream declares "
            "(kind, topic, format, schema)"
        )
    stream_spec = props["stream"]
    dead_letter = None
    if isinstance(stream_spec, Mapping) and "deadLetter" in stream_spec:
        # The Spark runner reads deadLetter itself; here it is only where failing rows go.
        dead_letter = parse_dead_letter(
            stream_spec["deadLetter"], f"Flink build {bid}: properties.stream.deadLetter"
        )
        stream_spec = {k: v for k, v in stream_spec.items() if k != "deadLetter"}
    stream = parse_stream(stream_spec, f"Flink build {bid}: properties.stream")
    plan = plan_rules(
        declared,
        fields,
        (target_expose.get("contract") or {}).get("schema"),
        unroutable=SQL_BUILD_REASON if props.get("sql") is not None else None,
        fluid_version=contract.get("fluidVersion"),
    )
    refuse_unenforced(declared, plan, dead_letter)
    rules = plan.compiled
    if rules:
        _check_dead_letter(bid, contract, target_expose, props, stream, fields, dead_letter)
    registry = source.get("schemaRegistryUrl")
    if stream.uses_registry:
        if not registry:
            raise ValueError("An avro-confluent value or key requires source.schemaRegistryUrl")
        _url(registry, "source.schemaRegistryUrl")
    elif registry:
        raise ValueError("schemaRegistryUrl applies only to avro-confluent")
    source_options = {
        "connector": "kafka",
        "topic": stream.topic,
        "properties.bootstrap.servers": source["bootstrapServers"],
        "properties.group.id": source["groupId"],
        "scan.startup.mode": source.get("startupMode", "group-offsets"),
        "properties.auto.offset.reset": "earliest",
        **stream.format_options(registry),
    }
    flink_target.check(cfg)
    meta_ddl = "".join(
        f",\n  `{name}` {kind} NOT NULL METADATA FROM {quote_ansi_string_literal(key)} VIRTUAL"
        for name, kind, key in _ROW_METADATA
        if rules
    )
    event_time = source.get("eventTime")
    watermark = ""
    computed = ""
    if event_time:
        name = validate_ident(event_time["column"])
        dtype = stream.columns.get(name)
        if dtype is None or dtype.kind not in {"timestamp", "timestamp_ltz"}:
            raise ValueError("eventTime.column must identify a top-level timestamp")
        # Flink accepts a rowtime of precision 0 to 3 only, and the stream's default is 6.
        # A finer column keeps its full precision in the table; the watermark reads a
        # computed copy cut to milliseconds (a floor, so the watermark is never early).
        watermark_column = name
        if (6 if dtype.precision is None else dtype.precision) > 3:
            if any(existing.lower() == _ROWTIME_COLUMN for existing in stream.columns):
                raise ValueError(
                    f"{_ROWTIME_COLUMN} is the name the compiler gives the millisecond copy of "
                    f"eventTime.column {name}, which is finer than milliseconds: rename the "
                    f"stream column {_ROWTIME_COLUMN}"
                )
            time_type = "TIMESTAMP_LTZ(3)" if dtype.kind == "timestamp_ltz" else "TIMESTAMP(3)"
            computed = f",\n  `{_ROWTIME_COLUMN}` AS CAST(`{name}` AS {time_type})"
            watermark_column = _ROWTIME_COLUMN
        watermark = (
            f"{computed},\n  WATERMARK FOR `{watermark_column}` AS `{watermark_column}`"
            f" - INTERVAL '{event_time['delaySeconds']}' SECOND"
        )
    sql = props.get("sql")
    if sql is not None and props.get("mapping") is not None:
        raise ValueError(
            f"Flink build {bid}: declare properties.mapping or properties.sql, not both"
        )
    if sql is None:
        query = compile_select(
            stream,
            props.get("mapping"),
            fields,
            where=f"Flink build {bid}: properties.mapping",
            target_where=f"exposes[{index}].contract.schema",
            extra_columns=(
                [f"`{SOURCE_ALIAS}`.`{name}` AS `{name}`" for name, _, _ in _ROW_METADATA]
                if rules
                else ()
            ),
        )
    else:
        # A contract's own SELECT, bound by name to the output columns.
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("Flink build properties.sql must be a SELECT query")
        # This gate is intentionally conservative. Flink's matching planner performs
        # authoritative semantic validation; Forge must not mistake DDL for a transform.
        if not re.match(r"(?is)^\s*SELECT\b", sql) or ";" in sql:
            raise ValueError(
                "Managed Flink properties.sql must be a single SELECT without semicolons"
            )
        # A /*+ OPTIONS(...) */ hint overrides the source's connector options at query
        # time (dynamic table options are on by default), so contract SQL could point
        # the Kafka source at another broker or wire a config provider that reads the
        # pod's secrets. Flink reads a hint only from the literal "/*+" token.
        if "/*+" in sql:
            raise ValueError("Managed Flink properties.sql must not contain SQL hints (/*+ ... */)")
        query = bind_by_name(sql, fields)
    iceberg = binding.get("icebergConfig") or {}
    if iceberg.get("writeVersion", 2) != 2:
        raise ValueError("Managed Flink requires Iceberg format version 2")
    if iceberg.get("sortOrder"):
        raise ValueError("Streaming sortOrder is not implemented; do not imply sorted files")
    table_properties = iceberg.get("properties") or {}
    allowed_table_properties = {"write.target-file-size-bytes", "write.parquet.compression-codec"}
    if set(table_properties) - allowed_table_properties:
        raise ValueError("Unsupported Iceberg table properties; this lane is append-only")
    partition = []
    for position, item in enumerate(iceberg.get("partitionSpec") or []):
        try:
            name = validate_ident(item["sourceColumn"])
        except ValueError as exc:
            raise ValueError(
                f"icebergConfig.partitionSpec[{position}].sourceColumn: {exc}"
            ) from exc
        if name not in dict(fields):
            raise ValueError(f"Partition source {name!r} is not a target column")
        transform = item["transform"]
        if transform == "identity":
            partition.append(f"`{name}`")
        elif transform in {"year", "month", "day", "hour", "bucket", "truncate"}:
            # Iceberg's transforms are hidden partitioning, which Flink SQL cannot declare:
            # Iceberg's Flink DDL partitions by plain columns only, and PARTITIONED BY
            # (days(col)) does not parse, so the job would fail after it deploys.
            raise ValueError(
                f"Partition transform {transform!r} on {name!r}: Flink's Iceberg DDL can "
                "partition only by a column (transform identity). Create the table with "
                "this partition spec before the job runs, and leave it out here"
            )
        else:
            raise ValueError(f"Unsupported partition transform {transform!r}")
    auth, auth_errors = parse_catalog_auth(cfg.get("catalogAuth"))
    if auth_errors:
        raise ValueError("; ".join(auth_errors))
    catalog_options = {
        "type": "iceberg",
        "catalog-type": "rest",
        "uri": resolved.uri,
        "warehouse": resolved.warehouse,
        **dict(resolved.extra_catalog_props),
        **dict(cfg.get("catalogProperties") or {}),
    }
    if resolved.io_impl:
        catalog_options["io-impl"] = resolved.io_impl
    region = client_region(cfg, resolved.region)
    if region:
        catalog_options["client.region"] = region
    # Iceberg's REST client replaces any catalog property that starts with env: by
    # that variable from the pod (RESTSessionCatalog.initialize ->
    # EnvironmentUtil.resolveAll), so contract text here could have the pod send any
    # of its variables: a region is signed into every S3 request. Only catalogAuth's
    # own reference, merged below and paired with its hosts by the operator, may.
    for key, value in catalog_options.items():
        if re.search(FORBIDDEN_TEXT_PATTERN, str(value)):
            raise ValueError(
                f"catalog property {key} must not start with env: or contain ${{ or a "
                "control character; only catalogAuth may reference a variable"
            )
    if "client.region" in catalog_options and not re.fullmatch(
        _NAME, str(catalog_options["client.region"])
    ):
        raise ValueError("client.region must be a region name such as eu-central-1")
    if auth:
        if urlsplit(resolved.uri).scheme != "https":
            raise ValueError("Authenticated Iceberg catalogs require HTTPS")
        if auth.type == "oauth2" and urlsplit(str(auth.oauth2_server_uri)).scheme != "https":
            raise ValueError("An OAuth2 token endpoint requires HTTPS: it receives the secret")
        catalog_options.update(auth.catalog_properties())
    if "s3.endpoint" in catalog_options:
        _url(catalog_options["s3.endpoint"], "s3.endpoint")
    target_name = f"`lake`.`{namespace}`.`{table}`"
    partition_sql = f"\nPARTITIONED BY ({', '.join(partition)})" if partition else ""
    setup: tuple[str, ...] = (
        f"CREATE CATALOG `lake` WITH (\n  {_options(catalog_options)}\n)",
        f"CREATE DATABASE IF NOT EXISTS `lake`.`{namespace}`",
        f"CREATE TABLE IF NOT EXISTS {target_name} (\n  {columns_sql(fields)}\n)"
        f"{partition_sql}\nWITH (\n  {_options({'format-version': '2', 'write.format.default': iceberg.get('fileFormat', 'parquet'), **table_properties})}\n)",
        f"CREATE TEMPORARY TABLE `{SOURCE_TABLE}` (\n  {stream.ddl()}{meta_ddl}{watermark}\n)"
        f" WITH (\n  {_options(source_options)}\n)",
    )
    inserts: tuple[str, ...] = (f"INSERT INTO {target_name}\n{query}",)
    if rules and dead_letter is not None:
        setup, inserts = _route_failing_rows(
            setup, query, target_name, fields, rules, dead_letter.topic, source["bootstrapServers"]
        )
    return NeutralBuild(
        build_id=bid,
        expose_id=outputs[0],
        setup=setup,
        inserts=inserts,
        fields=fields,
        target_name=target_name,
        target_schema=without_rules((target_expose.get("contract") or {}).get("schema")),
        catalog_options=catalog_options,
        dead_letter=DeadLetterSink(dead_letter.topic) if rules and dead_letter else None,
        rules=rules,
    )


def _check_dead_letter(
    bid: str,
    contract: Mapping[str, Any],
    target_expose: Mapping[str, Any],
    props: Mapping[str, Any],
    stream: Any,
    fields: tuple[tuple[str, LogicalType], ...],
    dead_letter: Any,
) -> None:
    """What a dead letter may carry: nothing sensitive, and no name the job writes itself."""
    if dead_letter is not None and dead_letter.topic == stream.topic:
        raise ValueError(
            f"Flink build {bid}: the dead letter topic {stream.topic!r} is the topic the job "
            "reads, so a failing row would be read again as a new record; name another topic"
        )
    clash = sorted({name for name, _ in fields} | set(stream.columns), key=str.casefold)
    reserved = [name for name in clash if name.casefold() in _RESERVED_NAMES]
    if reserved:
        raise ValueError(
            f"Flink build {bid}: a build that checks column rules reads the topic, partition and "
            f"offset of each record as {sorted(_RESERVED_NAMES)}; rename the column {reserved[0]}"
        )
    metadata = contract.get("metadata")
    stated = metadata.get("classification") if isinstance(metadata, Mapping) else None
    if str(stated).strip().lower() in ("confidential", "restricted"):
        raise ValueError(
            f"Flink build {bid}: a dead letter holds the whole row that failed a rule, and the "
            f"contract is classified {str(stated).strip().lower()}, so the topic would hold "
            "every column in the clear. Declare the rule on an expose a batch build writes"
        )
    contract_schema = (target_expose.get("contract") or {}).get("schema")
    stream_spec = props.get("stream")
    marked = sensitive_columns(contract_schema, "the output") + sensitive_columns(
        stream_spec.get("schema") if isinstance(stream_spec, Mapping) else None, "the stream"
    )
    if marked:
        raise ValueError(
            f"Flink build {bid}: a dead letter holds the whole row that failed a rule, and "
            f"{marked[0]} is marked sensitive, so the topic would hold its value in the clear. "
            "Mask or drop the column, or declare the rule on an expose a batch build writes"
        )


def _route_failing_rows(
    setup: tuple[str, ...],
    query: str,
    target_name: str,
    fields: tuple[tuple[str, LogicalType], ...],
    rules: tuple[CompiledRule, ...],
    topic: str,
    bootstrap_servers: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Setup and INSERTs that send each row to the table or, failing a rule, to the topic.

    A view over the mapped query adds where each record came from; two INSERTs read it in
    one statement set, so the source is scanned once (Flink's statement sets, an Apache-2.0
    documented feature, and its source reuse). Both read each rule as two-valued, so the
    ``WHERE`` of one is the exact complement of the other's and every row lands in one.
    """
    nullable = tuple((name, replace(dtype, required=False)) for name, dtype in fields)
    row_type = LogicalType("struct", False, fields=nullable).sql()
    names = ", ".join(f"`{name}`" for name, _ in fields)
    passes = " AND ".join(rule.sql for rule in rules)
    failed = ", ".join(
        f"CASE WHEN NOT ({rule.sql}) THEN {quote_ansi_string_literal(rule.id)} END"
        for rule in rules
    )
    options = {
        "connector": "kafka",
        "topic": topic,
        "properties.bootstrap.servers": bootstrap_servers,
        "format": "json",
        "json.timestamp-format.standard": "ISO-8601",
        "json.encode.decimal-as-plain-number": "true",
    }
    view = f"CREATE TEMPORARY VIEW `{_ROWS_VIEW}` AS\n{query}"
    dead = (
        f"CREATE TEMPORARY TABLE `{_DEAD_LETTER_TABLE}` (\n"
        "  `rule_ids` STRING,\n  `source_topic` STRING,\n  `source_partition` INT,\n"
        f"  `source_offset` BIGINT,\n  `record` {row_type}\n)"
        f" WITH (\n  {_options(options)}\n)"
    )
    good_insert = f"INSERT INTO {target_name}\nSELECT {names}\nFROM `{_ROWS_VIEW}`\nWHERE {passes}"
    dead_insert = (
        f"INSERT INTO `{_DEAD_LETTER_TABLE}`\nSELECT\n  CONCAT_WS(',', {failed}),\n"
        "  `__topic`, `__partition`, `__offset`,\n"
        f"  CAST(ROW({names}) AS {row_type})\n"
        f"FROM `{_ROWS_VIEW}`\nWHERE NOT ({passes})"
    )
    return (*setup, view, dead), (good_insert, dead_insert)


@dataclass(frozen=True)
class NeutralBuild:
    """What compiling a managed build yields before any target has rendered it."""

    build_id: str
    expose_id: str
    #: The DDL, in order, that every INSERT needs before it runs.
    setup: tuple[str, ...]
    #: One INSERT today. Several (a good and a rejected branch of one source) run as one
    #: statement set, so the source is read once; a target runs them together.
    inserts: tuple[str, ...]
    fields: tuple[tuple[str, LogicalType], ...]
    target_name: str
    target_schema: Any
    catalog_options: Mapping[str, str]
    #: Where rows that fail a column rule go, when the contract declares one.
    dead_letter: DeadLetterSink | None = None
    #: The column rules this build enforces on each row (none: the job is what it was).
    rules: tuple[CompiledRule, ...] = ()

    @property
    def statements(self) -> tuple[str, ...]:
        return (*self.setup, *self.inserts)

    def digest_rules(self) -> list[dict[str, str]]:
        """The enforced rules as the digest covers them: id, where declared, and the SQL."""
        return [{"id": r.id, "path": r.rule.path, "sql": r.sql} for r in self.rules]


@dataclass(frozen=True)
class DeadLetterSink:
    """A destination for rows a job rejects: a topic of the source's own brokers."""

    topic: str


class FlinkTarget(Protocol):
    """Where a managed build runs: the part of compiling that differs per target.

    ``management`` in ``parameters.flink`` picks it. The neutral half of the compiler
    builds the statements; a target owns the keys only it reads (``config_properties``),
    the checks on them, how it renders the statements and the digest it names the
    result by, and what makes two builds clash.
    """

    name: str
    #: JSON-schema properties this target adds to ``parameters.flink``, and which are required.
    config_properties: Mapping[str, Any]
    config_required: tuple[str, ...]

    def check(self, cfg: Mapping[str, Any]) -> None: ...

    def render(
        self,
        contract: Mapping[str, Any],
        build: Mapping[str, Any],
        cfg: Mapping[str, Any],
        neutral: NeutralBuild,
    ) -> FlinkArtifacts: ...

    def identity(self, artifact: FlinkArtifacts) -> tuple[str, ...]: ...

    def state_prefixes(self, cfg: Mapping[str, Any]) -> list[str]: ...


class OperatorTarget:
    """The Flink Kubernetes Operator: a FlinkDeployment and the ConfigMap it mounts."""

    name: str = "operator"
    config_properties: Mapping[str, Any] = _OPERATOR_PROPERTIES
    config_required: tuple[str, ...] = ("deployment",)

    def check(self, cfg: Mapping[str, Any]) -> None:
        deployment = cfg["deployment"]
        uris = [deployment[k].rstrip("/") for k in ("checkpointUri", "savepointUri", "haUri")]
        for uri in uris:
            _url(uri, "state storage", ("s3",))
            if not urlsplit(uri).path.strip("/"):
                raise ValueError("State storage requires a dedicated prefix, not a bucket root")
        if any(
            a == b or a.startswith(b + "/") or b.startswith(a + "/")
            for i, a in enumerate(uris)
            for b in uris[i + 1 :]
        ):
            raise ValueError("Checkpoint, savepoint and HA storage prefixes must not overlap")
        checkpoint_ms = deployment.get("checkpointIntervalMs", _DEFAULT_CHECKPOINT_INTERVAL_MS)
        if deployment.get("checkpointTimeoutMs", _DEFAULT_CHECKPOINT_TIMEOUT_MS) <= checkpoint_ms:
            raise ValueError("checkpointTimeoutMs must exceed checkpointIntervalMs")

    def render(
        self,
        contract: Mapping[str, Any],
        build: Mapping[str, Any],
        cfg: Mapping[str, Any],
        neutral: NeutralBuild,
    ) -> FlinkArtifacts:
        bid = neutral.build_id
        statements = neutral.statements
        fields = neutral.fields
        deployment = cfg["deployment"]
        checkpoint_ms = deployment.get("checkpointIntervalMs", _DEFAULT_CHECKPOINT_INTERVAL_MS)
        config = {
            "execution.checkpointing.interval": f"{checkpoint_ms} ms",
            "execution.checkpointing.timeout": f"{deployment.get('checkpointTimeoutMs', _DEFAULT_CHECKPOINT_TIMEOUT_MS)} ms",
            "execution.checkpointing.mode": "EXACTLY_ONCE",
            "execution.checkpointing.externalized-checkpoint-retention": "RETAIN_ON_CANCELLATION",
            "state.checkpoints.dir": deployment["checkpointUri"],
            "state.savepoints.dir": deployment["savepointUri"],
            "high-availability.type": "kubernetes",
            "high-availability.storageDir": deployment["haUri"],
            "taskmanager.numberOfTaskSlots": str(deployment.get("taskSlots", _DEFAULT_TASK_SLOTS)),
            "table.exec.source.idle-timeout": f"{deployment.get('idleTimeoutMs', _DEFAULT_IDLE_TIMEOUT_MS)} ms",
            "kubernetes.operator.job.upgrade.last-state-fallback.enabled": "false",
        }
        storage_options = neutral.catalog_options
        if storage_options.get("s3.endpoint"):
            config["s3.endpoint"] = storage_options["s3.endpoint"]
        if storage_options.get("s3.path-style-access"):
            config["s3.path.style.access"] = storage_options["s3.path-style-access"]
        if storage_options.get("client.region"):
            config["s3.endpoint.region"] = storage_options["client.region"]
        spec: dict[str, Any] = {
            "image": deployment["image"],
            "flinkVersion": _FLINK_VERSION,
            "serviceAccount": deployment["serviceAccount"],
            "flinkConfiguration": config,
            "jobManager": {
                "resource": {
                    "memory": deployment.get("jobManagerMemory", _DEFAULT_JOB_MANAGER_MEMORY),
                    "cpu": 1,
                }
            },
            "taskManager": {
                "resource": {
                    "memory": deployment.get("taskManagerMemory", _DEFAULT_TASK_MANAGER_MEMORY),
                    "cpu": 1,
                }
            },
            "podTemplate": {
                "spec": {
                    "containers": [
                        {
                            "name": "flink-main-container",
                            "envFrom": [
                                {"secretRef": {"name": s}} for s in deployment.get("secretRefs", [])
                            ],
                            "volumeMounts": [
                                {"name": "forge-sql", "mountPath": "/etc/forge", "readOnly": True}
                            ],
                        }
                    ],
                    "volumes": [
                        {"name": "forge-sql", "configMap": {"name": _CONFIGMAP_PLACEHOLDER}}
                    ],
                }
            },
            "job": {
                "jarURI": _JAR_URI,
                "entryClass": _ENTRY_CLASS,
                "args": ["/etc/forge/job.properties"],
                "parallelism": deployment.get("parallelism", _DEFAULT_PARALLELISM),
                "upgradeMode": "savepoint",
                "allowNonRestoredState": False,
                "state": deployment.get("state", "running"),
            },
        }
        payload: dict[str, Any] = {
            "artifactVersion": "flink-iceberg-v2",
            "product": contract.get("id"),
            "build": bid,
            "statements": statements,
            "deployment": deployment,
            # Everything the deployment renders, so a constant or a default that the
            # contract does not set still changes the digest and with it the ConfigMap's
            # name: the ConfigMap is immutable, and its deployment.json carries them.
            "spec": spec,
            "targetSchema": neutral.target_schema,
        }
        if neutral.rules:
            # A build that checks column rules runs a runner that reads `inserts`, so its
            # digest names that: an image from before it cannot be mistaken for this plan.
            payload["artifactVersion"] = "flink-iceberg-v3"
            payload["rules"] = neutral.digest_rules()
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        name = deployment["name"]
        cm_name = f"{name[:40]}-{digest[:16]}"
        labels = {"app.kubernetes.io/managed-by": "fluid-forge"}
        metadata = {
            "name": name,
            "namespace": deployment["namespace"],
            "labels": labels,
            "annotations": {
                "fluid.build/digest": digest,
                "fluid.build/product": str(contract.get("id")),
                "fluid.build/build": bid,
            },
        }
        spec["podTemplate"]["spec"]["volumes"][0]["configMap"]["name"] = cm_name
        config_map: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {**metadata, "name": cm_name},
            "immutable": True,
            "data": {
                "job.properties": _properties(statements, len(neutral.inserts))
                + f"expected.target={neutral.target_name}\n"
                + "expected.type=ROW<"
                + columns_sql(fields).replace("\n", " ")
                + ">\n"
            },
        }
        manifest = {
            "apiVersion": "flink.apache.org/v1beta1",
            "kind": "FlinkDeployment",
            "metadata": metadata,
            "spec": spec,
        }
        config_map["data"]["deployment.json"] = json.dumps(manifest["spec"], sort_keys=True)
        if sum(len(value.encode("utf-8")) for value in config_map["data"].values()) > 1024 * 1024:
            raise ValueError("Generated ConfigMap data exceeds Kubernetes' 1 MiB limit")
        return FlinkArtifacts(
            bid,
            neutral.expose_id,
            digest,
            statements,
            (config_map, manifest),
            fields,
            dead_letter_topic=neutral.dead_letter.topic if neutral.dead_letter else None,
        )

    def identity(self, artifact: FlinkArtifacts) -> tuple[str, ...]:
        metadata = artifact.resources[1]["metadata"]
        return (metadata["namespace"], metadata["name"])

    def state_prefixes(self, cfg: Mapping[str, Any]) -> list[str]:
        return [
            cfg["deployment"][key].rstrip("/") for key in ("checkpointUri", "savepointUri", "haUri")
        ]


_SESSION_PROPERTIES: dict[str, Any] = {
    "session": {
        "type": "object",
        "additionalProperties": False,
        "required": ["gateway"],
        "properties": {
            "gateway": _TEXT,
            "auth": {
                "type": "object",
                "additionalProperties": False,
                "required": ["tokenEnv"],
                "properties": {"tokenEnv": {"type": "string", "pattern": r"^[A-Z_][A-Z0-9_]*$"}},
            },
            "parallelism": _POSITIVE,
            "checkpointIntervalMs": {"type": "integer", "minimum": 1000},
            "idleTimeoutMs": _POSITIVE,
        },
    },
}


def _statement_set(inserts: tuple[str, ...]) -> str:
    """``EXECUTE STATEMENT SET`` over the INSERTs (Flink's INSERT documentation): one job."""
    return "EXECUTE STATEMENT SET\nBEGIN\n" + "".join(f"{insert};\n" for insert in inserts) + "END"


#: What a product id and a build id may hold to be part of a job name and a file name.
_JOB_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class SessionTarget:
    """A Flink SQL Gateway: the statements run in one session of a cluster someone else runs.

    The job is named ``forge:<product>/<build>:<digest16>``, so a changed plan is told from
    a running job by name alone. Nothing here dials the gateway; ``fluid apply`` does, under
    the operator's gateway allowlist (``FLUID_FLINK_GATEWAY_ALLOWLIST``).
    """

    name: str = "session"
    config_properties: Mapping[str, Any] = _SESSION_PROPERTIES
    config_required: tuple[str, ...] = ("session",)

    def check(self, cfg: Mapping[str, Any]) -> None:
        session = cfg["session"]
        _url(session["gateway"], "parameters.flink.session.gateway")
        if session.get("auth") and urlsplit(session["gateway"]).scheme != "https":
            # A token over http can be read on the way, loopback included.
            raise ValueError(
                "parameters.flink.session.auth sends a bearer token, so "
                "parameters.flink.session.gateway must be an https URL"
            )

    def render(
        self,
        contract: Mapping[str, Any],
        build: Mapping[str, Any],
        cfg: Mapping[str, Any],
        neutral: NeutralBuild,
    ) -> FlinkArtifacts:
        session = cfg["session"]
        product = contract.get("id")
        bid = neutral.build_id
        for label, value in (("product id", product), ("build id", bid)):
            if not isinstance(value, str) or not _JOB_PART.match(value):
                raise ValueError(
                    f"A session job is named after the {label}, which may hold letters, digits, "
                    "'.', '_' and '-' only, and start with a letter or digit"
                )
        gateway = session["gateway"].rstrip("/")
        settings: list[tuple[str, str]] = []
        if "parallelism" in session:
            settings.append(("parallelism.default", str(session["parallelism"])))
        if "checkpointIntervalMs" in session:
            settings.append(
                ("execution.checkpointing.interval", f"{session['checkpointIntervalMs']} ms")
            )
        if "idleTimeoutMs" in session:
            settings.append(("table.exec.source.idle-timeout", f"{session['idleTimeoutMs']} ms"))
        statements = neutral.statements
        if len(neutral.inserts) > 1:
            # One statement, so the gateway returns one job id and the INSERTs share it.
            statements = (*neutral.setup, _statement_set(neutral.inserts))
        payload: dict[str, Any] = {
            "artifactVersion": "flink-session-v1",
            "product": product,
            "build": bid,
            "statements": statements,
            "settings": settings,
            "gateway": gateway,
        }
        if neutral.rules:
            payload["artifactVersion"] = "flink-session-v2"
            payload["rules"] = neutral.digest_rules()
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        prefix = f"forge:{product}/{bid}"
        extra: dict[str, Any] = {
            "gateway": gateway,
            "jobName": f"{prefix}:{digest[:16]}",
            "jobNamePrefix": prefix,
            "settings": [list(pair) for pair in settings],
            "targetTable": neutral.target_name,
        }
        if session.get("auth"):
            extra["tokenEnv"] = session["auth"]["tokenEnv"]
        return FlinkArtifacts(
            bid,
            neutral.expose_id,
            digest,
            statements,
            (),
            neutral.fields,
            target=self.name,
            provider="flink-session",
            op="flink.submit",
            state_impact="stop with a savepoint and restore from it; never a stateless restart",
            settings=tuple(settings),
            extra=extra,
            dead_letter_topic=neutral.dead_letter.topic if neutral.dead_letter else None,
        )

    def identity(self, artifact: FlinkArtifacts) -> tuple[str, ...]:
        return (urlsplit(artifact.extra["gateway"]).netloc, artifact.extra["jobNamePrefix"])

    def state_prefixes(self, cfg: Mapping[str, Any]) -> list[str]:
        return []  # the cluster holds the state; the contract names no storage for it


_TARGETS: dict[str, FlinkTarget] = {}


def register_target(target: FlinkTarget) -> None:
    """Add a target to the registry. A target must judge its own keys in ``check``: where
    its policy (an allowlist of the hosts or clusters it reaches) runs, so a target cannot
    be added without one."""
    if not callable(getattr(target, "check", None)):
        raise TypeError(f"Flink target {getattr(target, 'name', target)!r} has no check()")
    _TARGETS[target.name] = target


register_target(OperatorTarget())
register_target(SessionTarget())


def target_for(cfg: Mapping[str, Any]) -> FlinkTarget:
    """The target ``management`` names; the schema check reports an unknown one."""
    management = cfg.get("management")
    return (
        _TARGETS.get(management, _TARGETS["operator"])
        if isinstance(management, str)
        else _TARGETS["operator"]
    )


def config_schema(target: FlinkTarget) -> dict[str, Any]:
    """``parameters.flink``'s schema for one target: the shared keys plus its own."""
    schema = copy.deepcopy(_BASE_CONFIG)
    schema["required"] = ["management", "source", *target.config_required]
    schema["properties"]["management"] = {"enum": sorted(_TARGETS)}
    schema["properties"].update(copy.deepcopy(dict(target.config_properties)))
    return schema


def compile_contract(contract: Mapping[str, Any]) -> tuple[FlinkArtifacts, ...]:
    return tuple(artifact for _, artifact in compile_builds(contract))


def compile_builds(
    contract: Mapping[str, Any],
) -> tuple[tuple[Mapping[str, Any], FlinkArtifacts], ...]:
    """Each managed build with the artifacts compiled from it, paired by position.

    Whatever acts on an artifact checks the build it came from, never one found by
    id: two builds may share an id, and an operator's allowlists would then be
    judged on the wrong one.
    """
    builds = managed_builds(contract)
    artifacts = tuple(compile_build(contract, build) for build in builds)
    ids = [a.build_id for a in artifacts]
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        raise ValueError(f"Managed Flink build ids must be unique; {repeated[0]!r} is used twice")
    if builds:
        _check_other_builds(contract, builds, artifacts)
    identities = [_TARGETS[a.target].identity(a) for a in artifacts]
    if len(set(identities)) != len(identities):
        raise ValueError("Managed Flink deployments must have unique namespace/name identities")
    if len({a.expose_id for a in artifacts}) != len(artifacts):
        raise ValueError("Only one managed Flink writer is allowed per expose")
    prefixes: list[str] = []
    for build in builds:
        config = managed_config(build)
        if config is not None:
            prefixes.extend(target_for(config).state_prefixes(config))
    if any(
        a == b or a.startswith(b + "/") or b.startswith(a + "/")
        for i, a in enumerate(prefixes)
        for b in prefixes[i + 1 :]
    ):
        raise ValueError("State storage prefixes must not overlap between managed builds")
    return tuple(zip(builds, artifacts, strict=True))


def managed_outputs(contract: Mapping[str, Any]) -> frozenset[str]:
    """The exposes a managed Flink build writes."""
    return frozenset(
        output
        for build in managed_builds(contract)
        for output in build.get("outputs") or []
        if isinstance(output, str)
    )


def has_unmanaged_work(contract: Mapping[str, Any]) -> bool:
    """Whether the contract holds anything a managed build does not own.

    A build that is not managed, or an expose no managed build writes. Such a contract
    is mixed: ``plan``, ``apply``, ``verify`` and ``diff`` run the managed half here and
    hand the rest to the engines that already run it.
    """
    builds = managed_builds(contract)
    if not builds:
        return False
    if len(builds) != len(contract.get("builds") or []):
        return True
    outputs = managed_outputs(contract)
    return any(
        not isinstance(expose, Mapping) or expose.get("exposeId") not in outputs
        for expose in contract.get("exposes") or []
    )


def without_managed(contract: Mapping[str, Any]) -> dict[str, Any]:
    """The contract as the engines that do not run managed Flink see it.

    Managed builds are gone, and so are the exposes they write: the job creates and
    commits that table, so nothing else may plan, provision, diff or verify it.
    """
    managed = {id(build) for build in managed_builds(contract)}
    outputs = managed_outputs(contract)
    view = dict(contract)
    view["builds"] = [b for b in contract.get("builds") or [] if id(b) not in managed]
    view["exposes"] = [
        e
        for e in contract.get("exposes") or []
        if not (isinstance(e, Mapping) and e.get("exposeId") in outputs)
    ]
    from .._forge_extensions import without_unused

    return dict(without_unused(view))  # the list asked for what the managed builds had


def _check_other_builds(
    contract: Mapping[str, Any],
    managed: list[Mapping[str, Any]],
    artifacts: tuple[FlinkArtifacts, ...],
) -> None:
    """A build that is not managed must not write what a managed build writes.

    One writer per expose, for every build. A build that declares no ``outputs`` counts
    as writing every expose: the engines read it that way, so it would write this one.
    """
    managed_ids = {id(build) for build in managed}
    writers = {a.expose_id: a.build_id for a in artifacts}
    other_ids: list[str] = []
    for build in contract.get("builds") or []:
        if not isinstance(build, Mapping) or id(build) in managed_ids:
            continue
        bid = build.get("id")
        if isinstance(bid, str):
            other_ids.append(bid)
        outputs = build.get("outputs")
        written = [o for o in outputs if isinstance(o, str)] if isinstance(outputs, list) else []
        if not written:
            expose, writer = next(iter(sorted(writers.items())))
            raise ValueError(
                f"Build {bid} declares no outputs, so it counts as writing every expose, "
                f"{expose} included, which managed Flink build {writer} writes: "
                f"declare outputs on {bid}, naming the exposes it writes"
            )
        for output in written:
            if output in writers:
                raise ValueError(
                    f"Build {bid} writes expose {output}, which managed Flink build "
                    f"{writers[output]} writes: an expose has one writer. Point {bid} at "
                    "another expose, or remove it from outputs"
                )
    clash = sorted({i for i in other_ids if i in set(writers.values())})
    if clash:
        raise ValueError(
            f"Build id {clash[0]!r} is used by a managed Flink build and by another build; "
            "ids must be unique across the contract so --build-id names one"
        )


def validation_errors(contract: Mapping[str, Any]) -> list[str]:
    try:
        compile_contract(contract)
    except (ValueError, KeyError, TypeError) as exc:
        return [f"Managed Flink: {exc}"]
    return []


def validation_notes(contract: Mapping[str, Any]) -> list[str]:
    """What the managed lane leaves unenforced and the contract declares: shown, never counted
    by ``--strict`` (the author declared those rules non-blocking)."""
    from fluid_build.streaming.rules import not_enforced_notes

    if not managed_lane_enabled(contract):
        return []
    try:
        return not_enforced_notes(contract)
    except (ValueError, KeyError, TypeError):
        return []  # validation_errors reports it


def validation_warnings(contract: Mapping[str, Any]) -> list[str]:
    """An older contract that asks for the managed lane still validates, as before.

    Its build stays run outside forge-cli, so say why nothing will deploy it. On the
    preview, a managed build that brings its own SQL is told that apply needs the
    operator to allow it.
    """
    if managed_lane_enabled(contract):
        try:
            builds = managed_builds(contract)
        except (ValueError, KeyError, TypeError):
            return []  # validation_errors reports it
        from fluid_build.streaming.contract_sql import contract_sql_warning

        # Apply's rule under this environment: a build the operator lists is quiet.
        warnings = [
            warning
            for warning in (
                contract_sql_warning(CONTRACT_SQL_ALLOWLIST_ENV, contract, build)
                for build in builds
            )
            if warning
        ]
        for build in contract.get("builds") or []:
            props = build.get("properties") if isinstance(build, Mapping) else None
            parameters = props.get("parameters") if isinstance(props, Mapping) else None
            # A Spark build's mapping is the forge Spark runner's (fluid_build.spark).
            spark = (
                build.get("engine") == "spark"
                and isinstance(parameters, Mapping)
                and ("spark" in parameters)
            )
            if (
                isinstance(props, Mapping)
                and "mapping" in props
                and build not in builds
                and not spark
            ):
                warnings.append(
                    f"Build {build.get('id')}: properties.mapping is compiled only by the "
                    "managed Flink lane (parameters.flink.management); nothing reads it here"
                )
        return warnings
    warnings = []
    for build in contract.get("builds") or []:
        props = build.get("properties") if isinstance(build, Mapping) else None
        parameters = props.get("parameters") if isinstance(props, Mapping) else None
        flink = parameters.get("flink") if isinstance(parameters, Mapping) else None
        if isinstance(flink, Mapping) and "management" in flink:
            warnings.append(
                f"Build {build.get('id')}: parameters.flink.management needs fluidVersion "
                f"{_MANAGED_SINCE} or later; on {contract.get('fluidVersion')} the job still "
                "runs outside forge-cli and fluid apply does not deploy it"
            )
    return warnings
