# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Kafka Connect acquisition runner.

REST-driven: creates / updates / deletes connectors against a Kafka Connect
cluster (bring-your-own or Strimzi-managed). For tests, the
``kafka_connect_mock`` respx fixture stands in for a real cluster.

The runner manages the connector lifecycle: it idempotently posts the
configuration, waits for the connector to reach RUNNING state, and reports
per-task status. Records flow continuously through Kafka — there is no
stream-of-records to consume here; the runner's job is connector
orchestration.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Dict, FrozenSet, List, Mapping, Optional

from fluid_build.api.runner import (
    RunContext,
    RunnerCapability,
    RunPlan,
    RunResult,
    RunState,
    StreamResult,
)
from fluid_build.api.schema import SchemaFingerprint
from fluid_build.build_runners._deployment_host_policy import (
    DeploymentHostError,
    refuse_unless_host_allowed,
)
from fluid_build.providers._sql_safety import reject_url_syntax

from .._acquisition_common import (
    extract_source_schemas,
    resolve_connection_secrets,
    utc_now_iso,
    write_run_record_and_finalize,
)

LOG = logging.getLogger("fluid.acquire.kafka_connect")


# ── Connector class resolution ─────────────────────────────────────────


SOURCE_CONNECTOR_CLASS: Dict[str, str] = {
    "jdbc": "io.confluent.connect.jdbc.JdbcSourceConnector",
    "postgres": "io.confluent.connect.jdbc.JdbcSourceConnector",
    "mysql": "io.confluent.connect.jdbc.JdbcSourceConnector",
    "sqlserver": "io.confluent.connect.jdbc.JdbcSourceConnector",
    "oracle": "io.confluent.connect.jdbc.JdbcSourceConnector",
    "s3": "io.confluent.connect.s3.S3SourceConnector",
    "salesforce": "io.confluent.salesforce.SalesforceCdcSourceConnector",
    "mongodb": "com.mongodb.kafka.connect.MongoSourceConnector",
}

SINK_CONNECTOR_CLASS: Dict[str, str] = {
    "jdbc": "io.confluent.connect.jdbc.JdbcSinkConnector",
    "s3": "io.confluent.connect.s3.S3SinkConnector",
    "snowflake": "com.snowflake.kafka.connector.SnowflakeSinkConnector",
    "iceberg": "org.apache.iceberg.connect.IcebergSinkConnector",
    "bigquery": "com.wepay.kafka.connect.bigquery.BigQuerySinkConnector",
}


def resolve_source_connector(kind: str, override: Optional[str] = None) -> str:
    if override:
        return override
    cls = SOURCE_CONNECTOR_CLASS.get(kind.lower())
    if not cls:
        raise ValueError(f"kafka-connect: no source connector class for kind '{kind}'")
    return cls


def resolve_sink_connector(format_or_platform: str, override: Optional[str] = None) -> str:
    if override:
        return override
    key = (format_or_platform or "").lower()
    for k, cls in SINK_CONNECTOR_CLASS.items():
        if k in key:
            return cls
    return SINK_CONNECTOR_CLASS["s3"]  # safe default


def _find_iceberg_expose_binding(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> Optional[Dict[str, Any]]:
    """The expose ``binding`` carrying the Iceberg-table identity for ``build``'s sink.

    Delegates to the shared resolver so the Kafka-Connect and Debezium-Server
    runners pick the SAME table (RFC zero-drift spine): the expose
    ``iceberg_sink_target`` resolves, the one ``fluid validate`` checks.
    ``None`` when it resolves none (the preflight refuses that build first).
    """
    from .iceberg_sink_validation import iceberg_sink_target

    exposes, _error = iceberg_sink_target(contract, build)
    return dict(exposes[0].get("binding") or {}) if exposes else None


# ── REST client ────────────────────────────────────────────────────────


class KafkaConnectRestClient:
    """Minimal REST client for the Kafka Connect API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: int = 30,
        engine: str = "kafka-connect",
        operator_supplied: bool = False,
    ):
        # Where the config may go. The connector config POSTed through this
        # client carries the resolved source password, and ``server_url`` is
        # named by contract.fluid.yaml, so a public host has to be one the
        # OPERATOR named. Checked here, at construction, because that is before
        # the runner resolves the secretRef: a refused deployment never reads
        # the credential. ``allow_private=True`` below is what left this open —
        # it is the right setting for a cluster-internal orchestrator and no
        # constraint at all on a public one.
        #
        # ``engine`` only names the caller in the message; debezium builds this
        # same client for its kafka-connect mode.
        from fluid_build.build_runners._deployment_host_policy import request_guard
        from fluid_build.util.safe_http import safe_httpx_client

        base_url = refuse_unless_host_allowed(
            base_url, engine=engine, operator_supplied=operator_supplied
        )
        self._client = safe_httpx_client(
            base_url=base_url,
            timeout=float(timeout_seconds),
            allow_private=True,
            event_hooks={
                "request": [
                    request_guard(base_url, engine=engine, operator_supplied=operator_supplied)
                ]
            },
        )

    def close(self) -> None:
        self._client.close()

    def list_connectors(self) -> List[str]:
        r = self._client.get("/connectors")
        r.raise_for_status()
        return r.json()

    def list_connector_configs(self) -> Dict[str, Mapping[str, Any]]:
        """The config of every connector, by name. It holds their passwords: never shown."""
        r = self._client.get("/connectors", params={"expand": "info"})
        r.raise_for_status()
        return {name: entry["info"]["config"] for name, entry in r.json().items()}

    def create_connector(self, name: str, config: Dict[str, Any]) -> Dict[str, Any]:
        r = self._client.post("/connectors", json={"name": name, "config": config})
        if r.status_code in (200, 201):
            return r.json()
        r.raise_for_status()
        return r.json()

    def update_config(self, name: str, config: Dict[str, Any]) -> Dict[str, Any]:
        r = self._client.put(f"/connectors/{name}/config", json=config)
        r.raise_for_status()
        return r.json()

    def get_connector(self, name: str) -> Optional[Dict[str, Any]]:
        r = self._client.get(f"/connectors/{name}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def delete_connector(self, name: str) -> bool:
        r = self._client.delete(f"/connectors/{name}")
        return r.status_code in (204, 404)

    def get_status(self, name: str) -> Dict[str, Any]:
        r = self._client.get(f"/connectors/{name}/status")
        r.raise_for_status()
        return r.json()


# ── The connector's place in the database ──────────────────────────────


def settle_database_reader(
    client: "KafkaConnectRestClient",
    ctx: RunContext,
    name: str,
    config: Dict[str, Any],
    *,
    existing: Optional[Mapping[str, Any]],
    server_url: str,
    engine: str,
    extra: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Set the slot, publication or server id of ``config`` before it is written
    (:func:`~fluid_build.util.connector_names.settle_reader`; ``existing`` is what Connect holds
    under ``name``), and return why it must not be written, else ``None``: another connector
    reads the same replication slot. That the list of connectors cannot be read stops nothing.
    """
    from fluid_build.util.connector_names import (
        other_reader_of_slot,
        reader_dialect,
        settle_reader,
    )

    connection = ctx.source.connection.raw
    extra = extra or {}
    settle_reader(
        config,
        connection=connection,
        extra=extra,
        existing=None if existing is None else existing.get("config") or {},
        product_id=ctx.product_id,
        build_id=ctx.build_id,
    )
    if reader_dialect(config.get("connector.class")) != "postgres":
        return None
    slot = config.get("slot.name") or "debezium"
    try:
        other = other_reader_of_slot(name, config, client.list_connector_configs())
    except DeploymentHostError:
        raise
    except Exception as exc:  # noqa: BLE001 - any answer but the list
        # The type only: the text of a client error may quote the URL or the body.
        LOG.warning(
            "%s: whether another connector reads replication slot %r could not be checked "
            "(GET /connectors?expand=info: %s)",
            engine,
            slot,
            type(exc).__name__,
        )
        return None
    if other is None:
        return None
    return _slot_in_use(
        ctx,
        name,
        other,
        config,
        extra,
        exists=existing is not None,
        server_url=server_url,
        engine=engine,
    )


def _slot_in_use(
    ctx: RunContext,
    name: str,
    other: str,
    config: Mapping[str, Any],
    extra: Mapping[str, Any],
    *,
    exists: bool,
    server_url: str,
    engine: str,
) -> str:
    """Why ``config`` is not written, and the way out. Of ``other``, only its name is said."""
    from fluid_build.util.connector_names import connect_address

    if "slot.name" in extra:
        setting = "properties.debezium.extra_config slot.name"
    else:
        setting = "properties.source.connection.slot_name"
    named = "slot.name" in extra or bool(ctx.source.connection.raw.get("slot_name"))
    refused = (
        f"{engine}: connector {other!r} on this Kafka Connect cluster reads replication slot "
        f"{config.get('slot.name') or 'debezium'!r} of database {config.get('database.dbname')!r} on "
        f"{config.get('database.hostname')}:{config.get('database.port')}, and connector "
        f"{name!r} would read it too. A slot serves one reader: one of the two gets its first "
        "copy and then no change, while both say RUNNING. Nothing was written. "
    )
    if not exists:
        return refused + (
            f"Set {setting} to a name no other connector reads"
            + (", or remove it so that forge picks one" if named else "")
            + ". The new connector then takes the first copy of its tables."
        )
    url = f"{connect_address(server_url)}/connectors"
    change = (
        f"give {setting} another name, or remove it so that forge picks one"
        if named
        else "the contract needs no change, forge picks a slot"
    )
    return refused + (
        "Move the one that gets no changes (Kafka Connect's log says its slot is active). "
        f"If that is {name!r}: {change}; remove the connector and its position (PUT "
        f"{url}/{name}/stop, DELETE {url}/{name}/offsets, DELETE {url}/{name}); then run "
        "fluid apply. It takes the first copy of its tables again: a new slot name alone "
        f"copies nothing again. If {name!r} is the one that gets changes, do the same for "
        f"{other!r} and apply its contract."
    )


# ── Runner ─────────────────────────────────────────────────────────────


@dataclass
class KafkaConnectRunner:
    name: ClassVar[str] = "kafka-connect"
    declared_capabilities: ClassVar[FrozenSet[RunnerCapability]] = frozenset(
        {
            RunnerCapability.STREAMING,
            RunnerCapability.AT_LEAST_ONCE,
            RunnerCapability.EXACTLY_ONCE,
            RunnerCapability.CDC,
            RunnerCapability.SCHEMA_DISCOVERY,
        }
    )
    declared_modes: ClassVar[FrozenSet[str]] = frozenset({"bring-your-own", "managed"})

    def plan(self, ctx: RunContext) -> RunPlan:
        return RunPlan(streams_planned=list(ctx.source.streams) or [ctx.source.kind])

    def run(self, ctx: RunContext) -> RunResult:
        return _execute(ctx, self)

    def replay(self, ctx: RunContext, run_id: str) -> RunResult:
        ctx.run_id = run_id
        return _execute(ctx, self)

    def fingerprint(self, ctx: RunContext) -> SchemaFingerprint:
        # Kafka Connect connectors emit schema info via the schema registry
        # (Avro/JSON-Schema) at run time; introspecting at fingerprint() time
        # would require deploying the connector + querying the registry.
        # Surface a placeholder marked ``is_placeholder=True`` so the schema-
        # evolution gate skips comparison — the Connect REST API + schema
        # registry handle real drift after deploy.
        return SchemaFingerprint.placeholder(
            list(ctx.source.streams or [ctx.source.kind]),
            engine="kafka-connect",
            captured_at=utc_now_iso(),
        )


#: After a PUT that changes a connector, ``/status`` shows the tasks from before until Connect has
#: restarted them, and Connect gives a task 5 s to stop (``task.shutdown.graceful.timeout.ms``).
_RESTART_SECONDS = 10.0


def _changes(existing: Optional[Mapping[str, Any]], config: Mapping[str, Any]) -> bool:
    """Whether writing ``config`` over the connector ``existing`` changes it, so that its tasks
    restart. Connect adds ``name`` to what it stores and holds every value as text."""

    def stored(values: Mapping[str, Any]) -> Dict[str, str]:
        return {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in values.items()
            if key != "name"
        }

    return existing is not None and stored(existing.get("config") or {}) != stored(config)


def _poll_connector_health(
    client: "KafkaConnectRestClient",
    name: str,
    *,
    timeout: float,
    interval: float,
    changed: bool = False,
) -> "tuple[str, bool, List[str]]":
    """Poll a connector until terminal; return (connector_state, ok, traces).

    A RUNNING connector is terminal once ``/status`` names a task and each one it names is
    RUNNING or FAILED: a new connector names none for a moment. At the deadline the last answer
    counts, so one that never names a task is judged by its own state. With ``changed``
    (:func:`_changes`), no answer is terminal for the first :data:`_RESTART_SECONDS`.

    ``ok`` requires the connector RUNNING **and** no task FAILED — a connector
    can report ``state=RUNNING`` while a task is ``FAILED`` (observed in the
    spike, RFC §14B; Kafka Connect does not auto-restart failed tasks), so
    checking only ``connector.state`` reports a broken sink as healthy.
    ``traces`` carries each failed task's trace for the run record.

    This per-task ``/status`` check mirrors the canonical OSS healthcheck
    (devshawn/kafka-connect-healthcheck, which flags unhealthy if ANY task is
    FAILED); done inline against the existing REST client rather than adding a
    healthcheck sidecar/dependency.
    """
    deadline = time.time() + timeout
    fresh_from = time.time() + (min(_RESTART_SECONDS, timeout) if changed else 0.0)
    state = "UNKNOWN"
    failed = False
    traces: List[str] = []
    while time.time() < deadline:
        try:
            status = client.get_status(name)
            state = (status.get("connector", {}) or {}).get("state", "UNKNOWN")
            tasks = status.get("tasks") or []
            traces = [
                t.get("trace") for t in tasks if t.get("state") == "FAILED" and t.get("trace")
            ]
            failed = any(t.get("state") == "FAILED" for t in tasks)
            settled = bool(tasks) and all(t.get("state") in ("RUNNING", "FAILED") for t in tasks)
            terminal = state in ("FAILED", "PAUSED") or (state == "RUNNING" and settled)
            if terminal and time.time() >= fresh_from:
                return state, state == "RUNNING" and not failed, traces
        except DeploymentHostError:
            # Not transient, and not something polling can resolve: the guard
            # refused the host this client dials. Retrying to the deadline
            # would swallow it and report UNKNOWN instead.
            raise
        except Exception as exc:  # noqa: BLE001 — eventual consistency
            LOG.debug("kafka_connect.status_poll.transient name=%s err=%s", name, exc)
        time.sleep(interval)
    return state, state == "RUNNING" and not failed, traces


def _execute(ctx: RunContext, runner: KafkaConnectRunner) -> RunResult:
    from .._acquisition_common import begin_acquisition_run

    started_at, t_start = begin_acquisition_run(ctx, runner)

    from .iceberg_sink_validation import (
        executing_build,
        iceberg_sink_plan,
        sink_map_errors,
        source_connector_errors,
    )

    # The build this run executes, the SAME one the Iceberg preflight checks.
    # Reading ``builds[0]`` here ran a later build with the first build's
    # connector settings while the preflight vetted the later build's.
    build = executing_build(ctx.contract, ctx.build_id, "kafka-connect")
    if build is None:
        return _failed(
            ctx,
            started_at,
            t_start,
            f"kafka-connect: the run context's build {ctx.build_id!r} is not in the "
            "contract's builds, or more than one kafka-connect build runs as it, so its "
            "properties cannot be read; give each build an id of its own",
        )
    props = build.get("properties") or {}
    kc_props = props.get("kafka-connect", {}) or {}
    deployment = kc_props.get("deployment", {}) or {}
    server_url = deployment.get("server_url")

    from .._acquisition_common import (
        refuse_config_expressions,
        refuse_contract_expressions,
        refuse_sent_config_expressions,
        secret_resolved,
    )

    try:
        # Before any secret is read or REST call made: the worker resolves
        # ${provider:path:key} in a connector config with its config providers.
        refuse_contract_expressions(ctx.source, kc_props, engine="kafka-connect")
    except ValueError as exc:
        return _failed(ctx, started_at, t_start, str(exc))
    source_errors = [
        *sink_map_errors(build),
        *source_connector_errors(build, connection=ctx.source.connection.raw),
    ]
    if source_errors:
        return _failed(ctx, started_at, t_start, "; ".join(source_errors))
    if not server_url:
        return _failed(ctx, started_at, t_start, "kafka-connect requires deployment.server_url")

    # Before the config is built, because building it resolves the contract's
    # secretRef: the client constructor is the chokepoint, but it runs AFTER
    # that, so a refused deployment would otherwise still have fetched the
    # password from Vault/KMS -- audit entries, API calls, plaintext in memory.
    # The constructor keeps its own check as the backstop for any other caller.
    refuse_unless_host_allowed(server_url, engine="kafka-connect")

    try:
        connector_class = resolve_source_connector(
            ctx.source.kind, override=kc_props.get("connector_class")
        )
    except ValueError as exc:
        return _failed(ctx, started_at, t_start, str(exc))

    # Build connector config from source connection. Debezium connectors
    # use a different config shape than the Confluent JDBC source — the
    # former needs ``database.hostname``/``database.port``/etc. plus a
    # ``topic.prefix`` while the latter needs ``connection.url`` and
    # ``mode``. Route by connector class.
    is_debezium = connector_class.startswith("io.debezium.")
    base_config: Dict[str, Any] = {
        "connector.class": connector_class,
        "tasks.max": str(kc_props.get("tasks_max", 1)),
    }
    from fluid_build.util.connector_names import kafka_connect_names

    connector_name = kafka_connect_names(kc_props, ctx.product_id, has_sink=False).source
    try:
        if is_debezium:
            source_config = _debezium_config(
                ctx.source.connection.raw,
                ctx.source.kind,
                topic_prefix=kc_props.get("topic_prefix") or connector_name,
                streams=list(ctx.source.streams or []),
            )
        else:
            source_config = _jdbc_config(ctx.source.connection.raw, ctx.source.kind)
    except ValueError as exc:  # reject_url_syntax: a field that would not stay in its part
        return _failed(ctx, started_at, t_start, str(exc))
    base_config.update(source_config)
    if not is_debezium:
        # Confluent JDBC source needs a topic prefix or it 400s. Default
        # to the connector name with dashes-as-underscores so the topic
        # is a valid Kafka name.
        base_config.setdefault(
            "topic.prefix",
            (kc_props.get("topic_prefix") or connector_name).replace("-", "_") + "_",
        )
        if ctx.source.streams:
            base_config["table.whitelist"] = ",".join(ctx.source.streams)
        # Stream / mode wiring.
        base_config["mode"] = _map_acquisition_mode_to_kc(ctx.source.mode.value)
        if ctx.source.cursor_field:
            base_config["incrementing.column.name"] = ctx.source.cursor_field

    # Avro / Schema-Registry wiring (optional). When the contract declares
    # ``properties.kafka-connect.schema_registry.url`` we emit the AvroConverter
    # properties so produced records are serialized as Avro under the
    # registered subjects. Without it we leave Connect's default JSON converter.
    sr_cfg = kc_props.get("schema_registry") or {}
    sr_url = sr_cfg.get("url")
    if sr_url:
        from .schema_registry import avro_converter_config

        base_config.update(avro_converter_config(sr_url))

    # Late-arrival policy (Phase-3 #15). Read the contract's
    # ``WatermarkSpec.allowed_lateness`` and surface as connector
    # config under ``fluid.late_arrival.*`` keys so a downstream SMT
    # (or sink-side enforcer) can route over-budget events to the
    # canonical ``<target>__late_events`` side-output table.
    from .._late_arrival import extract_late_arrival_policy

    # For an Iceberg sink, name the late-events side table after the canonical
    # fully-qualified table (``<db.table>__late_events``) so it sits beside the
    # target — GATED to the Iceberg path so non-Iceberg runners keep their
    # connector-named side table (back-compat). v1 emits these keys as advisory
    # only; nothing provisions the side table yet (RFC §6.7 / spike §14).
    late_arrival_target = connector_name
    if str(ctx.sink.format or "").lower() == "iceberg":
        _ib = _find_iceberg_expose_binding(ctx.contract, build) or {}
        from ...providers._iceberg_catalog import iceberg_namespace

        _loc = _ib.get("location") or {}
        _namespace = iceberg_namespace(_ib)
        if _namespace and _loc.get("table"):
            late_arrival_target = f"{_namespace}.{_loc['table']}"

    late_arrival_policy = extract_late_arrival_policy(
        contract_or_source=ctx.source,
        target_table=late_arrival_target,
    )
    if late_arrival_policy.get("enabled"):
        base_config.update(late_arrival_policy["connector_config"])

    # Optional sink-side connector (companion). When the build targets an
    # Iceberg sink, derive the iceberg.catalog.*/iceberg.tables.* config instead
    # of forcing the operator to hand-author it (RFC §6.2). Gated by
    # ``iceberg_sink_plan``, the one gate `fluid validate` reads too:
    # ``iceberg_sink_enabled`` defaults OFF when a hand-written
    # ``sink_connector_config`` is already present, so nothing is derived for
    # it; when both are set the merge lets operator keys win (derived first).
    sink_config = kc_props.get("sink_connector_config")
    sink_plan = iceberg_sink_plan(build)
    preflight_error = _iceberg_sink_preflight_error(ctx, build, sink_plan)
    if preflight_error:
        return _failed(ctx, started_at, t_start, preflight_error)
    if sink_plan is not None and sink_plan.derives:
        binding = _find_iceberg_expose_binding(ctx.contract, build)
        if binding is not None:
            from ...providers._iceberg_catalog import resolve_iceberg_catalog
            from ...providers._iceberg_catalog_auth import catalog_auth_of
            from .iceberg_sink import emit_iceberg_sink_config

            resolved = resolve_iceberg_catalog(
                binding,
                contract=ctx.contract,
                sink=ctx.sink,
                account_ref=ctx.env.get("AWS_ACCOUNT_ID", ""),
            )
            sink_topics = kc_props.get("sink_topics") or [
                str(s) for s in (ctx.source.streams or [ctx.source.kind])
            ]
            derived = emit_iceberg_sink_config(
                resolved,
                product_id=ctx.product_id,
                topics=sink_topics,
                kc_props=kc_props,
                schema_registry_url=sr_url,
                delivery_guarantee=(props.get("delivery") or {}).get("guarantee"),
                # ``env:<NAME>`` references only; the variable lives on the
                # Connect worker, out of this process's sight, so there is no
                # run check for it here (the embedded Debezium runner has one).
                # The preflight above refused it unless the operator pairs it
                # with every host it reaches.
                catalog_auth=catalog_auth_of(props.get("sink")),
            )
            # A bucket whose variable is unset or empty here resolved to one the
            # contract does not name. The preflight lets that through only for a
            # sink that never reads the warehouse (BigQuery without auto-create);
            # an override warehouse is the operator's and stays.
            from .iceberg_sink_validation import unresolved_bucket_vars_at_run

            if unresolved_bucket_vars_at_run(binding, resolved.kind, sink_plan):
                derived.pop("iceberg.catalog.warehouse", None)
            sink_config = {**derived, **(sink_config or {})}

    try:
        # The last check before the REST calls, over the configs as they are
        # sent: settings derived from the contract's binding included.
        store_secret = secret_resolved(ctx.source.connection.raw) and (
            is_debezium or ctx.source.kind in _JDBC_KINDS
        )
        refuse_sent_config_expressions(
            base_config,
            where="the source connector config",
            secret_keys=(
                ("database.password" if is_debezium else "connection.password",)
                if store_secret
                else ()
            ),
        )
        if sink_config:
            refuse_config_expressions(
                sink_config, where="properties.kafka-connect.sink_connector_config"
            )
    except ValueError as exc:
        return _failed(ctx, started_at, t_start, str(exc))

    names = kafka_connect_names(kc_props, ctx.product_id, has_sink=bool(sink_config))
    client = KafkaConnectRestClient(server_url)
    try:
        existing = client.get_connector(connector_name)
        refusal = settle_database_reader(
            client,
            ctx,
            connector_name,
            base_config,
            existing=existing,
            server_url=server_url,
            engine="kafka-connect",
        )
        if refusal:
            return _failed(ctx, started_at, t_start, refusal)
        source_changed = _changes(existing, base_config)
        if existing is None:
            client.create_connector(connector_name, base_config)
        else:
            client.update_config(connector_name, base_config)

        sink_name = None
        if sink_config:
            sink_name = str(names.sink)
            existing_sink = client.get_connector(sink_name)
            sink_changed = _changes(existing_sink, sink_config)
            if existing_sink is None:
                client.create_connector(sink_name, sink_config)
            else:
                client.update_config(sink_name, sink_config)

        # Connect's REST API is eventually consistent: a 201 from
        # /connectors doesn't mean /status is queryable yet. Poll until
        # the connector reports a terminal state or the timeout lapses.
        status_timeout = float(kc_props.get("status_timeout_seconds") or 15.0)
        poll_interval = float(kc_props.get("poll_interval_seconds") or 0.5)
        connector_state, ok, traces = _poll_connector_health(
            client,
            connector_name,
            timeout=status_timeout,
            interval=poll_interval,
            changed=source_changed,
        )
        # The Iceberg SINK connector is where catalog/credential errors surface —
        # poll it too. A source RUNNING + sink task FAILED was reported as success
        # before this (spike §14B).
        sink_state: Optional[str] = None
        if sink_name:
            sink_state, sink_ok, sink_traces = _poll_connector_health(
                client,
                sink_name,
                timeout=status_timeout,
                interval=poll_interval,
                changed=sink_changed,
            )
            ok = ok and sink_ok
            traces = traces + sink_traces
        # Truncate each captured failure trace so the run record stays bounded.
        failed_task_traces = [str(t)[:1000] for t in traces if t]

        stream_results = [
            StreamResult(
                name=s,
                state=RunState.SUCCEEDED if ok else RunState.FAILED,
                records=0,
                cursor_advanced=False,
            )
            for s in (ctx.source.streams or [ctx.source.kind])
        ]
        finished_at = utc_now_iso()
        return RunResult(
            run_id=ctx.run_id,
            state=RunState.SUCCEEDED if ok else RunState.FAILED,
            streams=stream_results,
            started_at=started_at,
            finished_at=finished_at,
            records_total=0,
            bytes_total=0,
            dlq_records=0,
            facets={
                "engine": "kafka-connect",
                "duration_seconds": time.time() - t_start,
                "connector_name": connector_name,
                "connector_class": connector_class,
                "sink_connector_name": sink_name,
                "connector_state": connector_state,
                "sink_connector_state": sink_state,
                "failed_task_traces": failed_task_traces,
                "late_arrival_enabled": bool(late_arrival_policy.get("enabled")),
                "late_arrival_budget_seconds": late_arrival_policy.get("allowed_lateness_seconds"),
                "late_arrival_side_output_table": late_arrival_policy.get("side_output_table"),
            },
        )
    except DeploymentHostError:
        # Let the typed refusal out whole: _failed(str(exc)) keeps only `what`
        # and drops the `why` and the `fix` naming the allowlist variable,
        # which is the whole value of the message.
        raise
    except Exception as exc:  # noqa: BLE001
        LOG.error("kafka_connect.failed err=%s", exc, exc_info=True)
        return _failed(ctx, started_at, t_start, str(exc))
    finally:
        client.close()


def _debezium_config(
    connection: Dict[str, Any],
    kind: str,
    *,
    topic_prefix: str,
    streams: List[str],
) -> Dict[str, Any]:
    """Translate a connection into Debezium connector config keys.

    The Debezium connectors expect ``database.hostname``/``database.port``/etc.
    plus a ``topic.prefix`` (was ``database.server.name`` pre-2.0). For
    Postgres we also default ``plugin.name=pgoutput``. Per-source-stream
    filtering uses ``table.include.list`` (Postgres / MySQL / SQL Server).
    """
    # Debezium builds its JDBC URL from the host, port and database: refused
    # before the secret is read when one would not stay in its part.
    reject_url_syntax(connection, where="the Debezium connector")
    # Resolve secretRef → password before any connection.get("password") read.
    connection = resolve_connection_secrets(dict(connection))
    host = connection.get("host", "localhost")
    port = connection.get("port") or {"postgres": 5432, "mysql": 3306}.get(kind, 5432)
    db = connection.get("database", "")
    user = connection.get("user", "")
    password = connection.get("password", "")
    cfg: Dict[str, Any] = {
        "database.hostname": host,
        "database.port": str(port),
        "database.user": user,
        "database.password": password,
        "database.dbname": db,
        # Debezium 2.x uses topic.prefix; pre-2.x used database.server.name.
        # The replacement table-include list keeps the same topic shape.
        "topic.prefix": topic_prefix.replace(".", "_").replace("-", "_"),
    }
    if kind == "postgres":
        cfg.setdefault("plugin.name", "pgoutput")
    if streams:
        cfg["table.include.list"] = ",".join(streams)
    return cfg


#: The source kinds :func:`_jdbc_config` builds a JDBC config for, resolving the
#: connection's secret; any other kind passes its connection through as written.
_JDBC_KINDS = ("jdbc", "postgres", "mysql", "sqlserver", "oracle")


def _jdbc_config(connection: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """Translate a connection dict into Kafka Connect JDBC config keys."""
    if kind in _JDBC_KINDS:
        # Resolve secretRef → password ONLY when we're about to consume it.
        # Non-JDBC kinds (s3, gcs, http, …) fall through to the passthrough
        # branch below and don't need credential resolution; eagerly resolving
        # there would force the secret backend to be available even when the
        # secret isn't used. The URL is built from host, port and database, so a
        # field that would not stay in its part is refused before the secret is read.
        reject_url_syntax(connection, where="the Kafka Connect JDBC source")
        connection = resolve_connection_secrets(dict(connection))
        host = connection.get("host", "localhost")
        port = connection.get("port", "")
        db = connection.get("database", "")
        user = connection.get("user", "")
        password = connection.get("password", "")
        protocol = {
            "postgres": "postgresql",
            "mysql": "mysql",
            "sqlserver": "sqlserver",
            "oracle": "oracle",
        }.get(kind, "postgresql")
        url = f"jdbc:{protocol}://{host}{':' + str(port) if port else ''}/{db}"
        cfg = {
            "connection.url": url,
            "connection.user": user,
            "connection.password": password,
        }
        # connection.schema / connection.schemas → Confluent JDBC source
        # ``schema.pattern`` (regex). Single-schema only; multi-schema needs
        # one connector per schema.
        schemas = extract_source_schemas(connection)
        if schemas:
            cfg["schema.pattern"] = schemas[0]
        return cfg
    # Passthrough for non-JDBC kinds: strip secretRef so a downstream client
    # never sees a stray field. The original strip preserved here intentionally.
    return {k: v for k, v in connection.items() if k != "secretRef"}


def _map_acquisition_mode_to_kc(mode: str) -> str:
    """FLUID acquisition mode → Confluent JDBC source `mode`."""
    return {
        "full_refresh": "bulk",
        "incremental_append": "incrementing",
        "incremental_dedup": "timestamp+incrementing",
        "cdc": "timestamp",
        "streaming": "incrementing",
    }.get(mode, "bulk")


def _iceberg_sink_preflight_error(
    ctx: RunContext, build: Mapping[str, Any], sink_plan: Any
) -> Optional[str]:
    """The error text of the Iceberg sink checks `fluid validate` runs, else ``None``."""
    if sink_plan is not None:
        # Fail closed BEFORE any Connect REST call, for a derived AND a
        # hand-written Iceberg sink: the same checks `fluid validate` runs, so
        # a sink it rejects (a Lakekeeper binding with no uri, both catalog
        # selectors set) never reaches the cluster.
        from .iceberg_sink_validation import iceberg_sink_preflight

        return (
            iceberg_sink_preflight(ctx.contract, ctx.build_id, engine="kafka-connect", log=LOG)
            or None
        )
    # No Iceberg plan, yet a hand-written sink_connector_config is pushed as
    # written, and the Iceberg sink resolves an env: value in it from the
    # worker's environment: refused before any Connect REST call, as
    # `fluid validate` refuses it.
    from .iceberg_sink_validation import unplanned_sink_reference_errors

    reference_errors = unplanned_sink_reference_errors(build)
    if reference_errors:
        return "iceberg sink preflight failed (see `fluid validate`): " + "; ".join(
            reference_errors
        )
    return None


def _failed(ctx: RunContext, started_at: str, t_start: float, err: str) -> RunResult:
    from .._acquisition_common import failed_run_result

    return failed_run_result(
        ctx, engine="kafka-connect", started_at=started_at, t_start=t_start, err=err
    )


# ── Top-level entry point ──────────────────────────────────────────────


def execute_kafka_connect_build(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    contract_dir: Path,
    *,
    dry_run: bool = False,
    sample_rows: Optional[int] = None,
    state_root: Optional[Path] = None,
) -> int:
    from .._acquisition_common import build_acquisition_run_context

    ctx = build_acquisition_run_context(
        build, contract, contract_dir, sample_rows=sample_rows, state_root=state_root
    )
    if ctx is None:
        return 1
    store = ctx.state_store
    runner = KafkaConnectRunner()
    if dry_run:
        plan = runner.plan(ctx)
        LOG.info("kafka_connect.dry-run streams=%s", plan.streams_planned)
        return 0

    result = runner.run(ctx)
    return write_run_record_and_finalize(
        engine="kafka-connect", ctx=ctx, result=result, state_store=store
    )
