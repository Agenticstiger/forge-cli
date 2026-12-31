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
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    ClassVar,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from urllib.parse import unquote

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

    def restart(self, name: str, task: Optional[int] = None) -> int:
        """Restart a connector, or one task of it; every release of Kafka Connect has these two
        requests. The status code: 409 while the workers rebalance."""
        part = "" if task is None else f"/tasks/{task}"
        return int(self._client.post(f"/connectors/{name}{part}/restart").status_code)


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


class _Health(NamedTuple):
    """What :func:`_poll_connector_health` found. The traces are as Connect gave them: they may
    quote a password, and only :func:`_judge` shows one."""

    state: str
    ok: bool
    #: Of the failed tasks.
    traces: List[str]
    #: What had failed before forge restarted it; ``None`` when it restarted nothing.
    before: Optional[List[str]] = None
    #: Why forge could not restart it.
    refused: str = ""


class _Answer(NamedTuple):
    """One answer of ``/status``, read."""

    state: str
    #: It names a task, and each one it names is RUNNING or FAILED.
    settled: bool
    #: RUNNING, and no task of it has failed.
    healthy: bool
    #: Of the failed tasks.
    traces: List[str]
    #: Of the connector itself, when that has failed.
    own_trace: List[str]
    #: What a restart can name: ``None`` for the connector itself, and the ids of the failed
    #: tasks. Empty for a connector that a person paused or stopped.
    failed_parts: List[Optional[int]]

    @property
    def terminal(self) -> bool:
        return self.state in ("FAILED", "PAUSED") or (self.state == "RUNNING" and self.settled)


def _read_answer(status: Mapping[str, Any]) -> _Answer:
    connector = status.get("connector") or {}
    state = connector.get("state", "UNKNOWN")
    tasks = status.get("tasks") or []
    down = [task for task in tasks if task.get("state") == "FAILED"]
    parts: List[Optional[int]] = [None] if state == "FAILED" else []
    if state in ("RUNNING", "FAILED"):
        parts += [task["id"] for task in down if task.get("id") is not None]
    return _Answer(
        state=state,
        settled=bool(tasks) and all(task.get("state") in ("RUNNING", "FAILED") for task in tasks),
        healthy=state == "RUNNING" and not down,
        traces=[task["trace"] for task in down if task.get("trace")],
        own_trace=[connector["trace"]] if state == "FAILED" and connector.get("trace") else [],
        failed_parts=parts,
    )


def _restart_failed(
    client: "KafkaConnectRestClient",
    name: str,
    parts: Sequence[Optional[int]],
    asked: Set[Optional[int]],
) -> Tuple[bool, str]:
    """Restart each of ``parts`` (a task id, or ``None`` for the connector) that is not in
    ``asked`` yet, and add it there. Returns whether Connect is rebalancing, so the rest is for
    later, and why it refused, without the body of its answer."""
    for part in parts:
        if part in asked:
            continue
        try:
            code = client.restart(name, part)
        except DeploymentHostError:
            raise
        except Exception as exc:  # noqa: BLE001 - no answer at all
            return False, type(exc).__name__
        if code == 409:
            return True, ""
        if not 200 <= code < 300:
            return False, f"HTTP {code}"
        asked.add(part)
    return False, ""


def _poll_connector_health(
    client: "KafkaConnectRestClient",
    name: str,
    *,
    timeout: float,
    interval: float,
    changed: bool = False,
) -> _Health:
    """Poll a connector until terminal, and restart once what has failed.

    A RUNNING connector is terminal once ``/status`` names a task and each one it names is
    RUNNING or FAILED: a new connector names none for a moment. At the deadline the last answer
    counts, so one that never names a task is judged by its own state. With ``changed``
    (:func:`_changes`), no answer is terminal for the first :data:`_RESTART_SECONDS`.

    ``ok`` requires the connector RUNNING **and** no task FAILED — a connector
    can report ``state=RUNNING`` while a task is ``FAILED`` (observed in the
    spike, RFC §14B; Kafka Connect does not auto-restart failed tasks), so
    checking only ``connector.state`` reports a broken sink as healthy.

    Connect leaves the task of a connector whose settings did not change as it is, so a run
    after the cause was repaired would read the same failure. Where the terminal answer names a
    FAILED connector or task, each is restarted once; then no answer is terminal for the
    restart wait again, the deadline starts again, and only tasks that report count as healed.
    A PAUSED or STOPPED connector is left alone: a person did that.

    This per-task ``/status`` check mirrors the canonical OSS healthcheck
    (devshawn/kafka-connect-healthcheck, which flags unhealthy if ANY task is
    FAILED); done inline against the existing REST client rather than adding a
    healthcheck sidecar/dependency.
    """
    wait = min(_RESTART_SECONDS, timeout)
    deadline = time.time() + timeout
    fresh_from = time.time() + (wait if changed else 0.0)
    answer = _read_answer({})
    busy = restarted = False
    before: List[str] = []
    asked: Set[Optional[int]] = set()
    while time.time() < deadline:
        try:
            answer = _read_answer(client.get_status(name))
        except DeploymentHostError:
            # Not transient, and not something polling can resolve: the guard
            # refused the host this client dials. Retrying to the deadline
            # would swallow it and report UNKNOWN instead.
            raise
        except Exception as exc:  # noqa: BLE001 — eventual consistency
            LOG.debug("kafka_connect.status_poll.transient name=%s err=%s", name, exc)
            time.sleep(interval)
            continue  # the answer before this one is not judged again
        if answer.terminal and time.time() >= fresh_from:
            if restarted or not answer.failed_parts:
                was = before if asked else None
                return _Health(answer.state, answer.healthy, answer.traces, was)
            before = before or [*answer.own_trace, *answer.traces]
            busy, refused = _restart_failed(client, name, answer.failed_parts, asked)
            if refused:
                was = before if asked else None
                return _Health(answer.state, False, answer.traces, was, refused)
            if not busy:
                restarted = True
                fresh_from = time.time() + wait
                deadline = time.time() + timeout
        time.sleep(interval)
    ok = answer.healthy and (answer.settled or not restarted)
    refused = "HTTP 409, Kafka Connect is rebalancing" if busy and not (ok or restarted) else ""
    return _Health(answer.state, ok, answer.traces, before if asked else None, refused)


# ── What a run says about its connectors ───────────────────────────────


#: A line that ends the message of a "Caused by" block: a stack frame, the count of the frames
#: left out, or the next block.
_END_OF_MESSAGE_RE = re.compile(r"\tat |\s*\.\.\. \d+ |\s*Suppressed:|\s*Caused by:")
#: Java class names in front of a message. A class name alone is the message.
_CLASS_NAMES_RE = re.compile(r"^(?:(?:[a-z_]\w*\.)+[A-Z][\w$]*: +(?=\S))+")
_REASON_PART = 300


def _without_dumps(text: str) -> str:
    """``text`` with ``[...]`` for each long part in square brackets: Debezium prints its whole
    position there, before the words that say what to do."""
    kept, depth, start = "", 0, 0
    for at, sign in enumerate(text):
        if sign == "[":
            start = start if depth else at
            depth += 1
        elif sign == "]" and depth:
            depth -= 1
            if not depth:
                part = text[start : at + 1]
                kept += part if len(part) <= 60 else "[...]"
        elif not depth:
            kept += sign
    return kept + text[start:] if depth else kept


def _reason(trace: str) -> str:
    """Why, in one line: the top of ``trace`` and, in brackets, what its last "Caused by" says,
    with the lines that belong to it (a PostgreSQL error has a "Hint:" line). An indented
    "Caused by" belongs to a suppressed exception and is not the cause."""
    lines = trace.splitlines()
    top = next((line for line in lines if line.strip()), "")
    cause: List[str] = []
    for position in reversed(range(len(lines))):
        if lines[position].startswith("Caused by: "):
            cause = [lines[position][len("Caused by: ") :]]
            for line in lines[position + 1 :]:
                if _END_OF_MESSAGE_RE.match(line):
                    break
                cause.append(line)
            break
    said = [
        _without_dumps(_CLASS_NAMES_RE.sub("", " ".join(part.split())))[:_REASON_PART].rstrip(".")
        for part in (top, " ".join(cause))
    ]
    return f"{said[0]} ({said[1]})" if said[1] and said[1] != said[0] else said[0]


def _kept_trace(trace: str) -> str:
    """What the run record keeps of a trace: its start, and the last "Caused by" block when that
    one reaches past it."""
    start = trace.rfind("\nCaused by: ") + 1
    block = trace[start : start + 500] if start else ""
    return f"{trace[:1000]}\n{block}" if start + len(block) > 1000 and block else trace[:1000]


#: The end of a connector setting that holds an address: of it only the password is secret.
_ADDRESS_KEY_ENDS = ("url", "uri", "string", "dsn", "endpoint", "servers", "address")

#: The password inside an address: after the user name, or as a parameter.
_PASSWORD_IN_ADDRESS_RE = (
    re.compile(r"://[^/?#\s:@]*:([^/?#\s]+)@"),
    re.compile(r"(?i)[?&;](?:password|pwd|secret|token|sig)=([^&;\s]+)"),
)


def _connector_secrets(configs: Sequence[Mapping[str, Any]]) -> List[str]:
    """The credentials of the connector configs, for a trace that quotes one with nothing around
    it to say so. Of an address only its password is one, so that the host stays readable; an
    ``env:`` or ``${...}`` reference is none."""
    from fluid_build.observability.secret_redactor import collect_secret_values

    found: List[str] = []
    for config in configs:
        for key, value in config.items():
            if not isinstance(value, str) or value.startswith(("env:", "${")):
                continue
            # Connect's keys are dotted; the redactor reads words joined by "_".
            words = str(key).replace(".", "_").replace("-", "_").lower()
            if "://" in value:
                for pattern in _PASSWORD_IN_ADDRESS_RE:
                    for password in pattern.findall(value):
                        found.extend({password, unquote(password)})
                if words.endswith(_ADDRESS_KEY_ENDS):
                    continue
            found.extend(collect_secret_values({words: value}))
    return found


class _Verdict(NamedTuple):
    """What a run says about its connectors, with no password in any part."""

    ok: bool
    error: Optional[str]
    #: For the run record.
    failed_task_traces: List[str]
    restarted: List[Dict[str, str]]


def _judge(
    engine: str,
    outcomes: Sequence[Tuple[str, _Health]],
    configs: Sequence[Mapping[str, Any]],
) -> _Verdict:
    """The verdict over ``outcomes`` (connector name and its health), for both engines. A run
    that ends well after a restart warns, because what failed once can fail again."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    secrets = _connector_secrets(configs)

    def masked(traces: Sequence[str]) -> List[str]:
        return [redact_secret_text(str(t), extra_secrets=secrets) for t in traces]

    ok = all(health.ok for _, health in outcomes)
    kept: List[str] = []
    restarted: List[Dict[str, str]] = []
    wrong: List[str] = []
    advice = ""
    for name, health in outcomes:
        traces = masked(health.traces)
        kept.extend(_kept_trace(trace) for trace in traces)
        if health.before is not None:
            before = masked(health.before)
            why = _reason(before[0]) if before else "no trace from Kafka Connect"
            restarted.append({"connector": name, "reason": why})
            if ok:
                _say_restarted(f"{engine}: connector {name!r} had failed: {why.rstrip('.')}.")
        if health.ok:
            continue
        if traces:
            wrong.append(f"a task of connector {name!r} FAILED: {_reason(traces[0]).rstrip('.')}")
            advice = (
                advice or ". Repair the cause and run `fluid apply` again: it restarts the task."
            )
        else:
            wrong.append(
                f"connector {name!r} is not running (state {health.state}); "
                f"see GET /connectors/{name}/status"
            )
        if health.refused:
            wrong.append(f"forge could not restart it ({health.refused})")
            advice = ". Repair the cause, restart it in Kafka Connect and run `fluid apply` again."
    error = f"{engine}: {'. '.join(wrong)}{advice}" if wrong else None
    return _Verdict(ok, error, kept, restarted)


def _say_restarted(had: str) -> None:
    """Printed, not logged: a runner's log line is lost with ``--log-level ERROR``. On stderr,
    so that what the command writes to stdout stays as it is."""
    from fluid_build._console import shown_error

    sys.stderr.write(f"\n⚠️  {shown_error(had)} forge restarted it and it runs.\n")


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
        source = _poll_connector_health(
            client,
            connector_name,
            timeout=status_timeout,
            interval=poll_interval,
            changed=source_changed,
        )
        # The Iceberg SINK connector is where catalog/credential errors surface —
        # poll it too. A source RUNNING + sink task FAILED was reported as success
        # before this (spike §14B).
        outcomes = [(connector_name, source)]
        sink_state: Optional[str] = None
        if sink_name:
            sink = _poll_connector_health(
                client,
                sink_name,
                timeout=status_timeout,
                interval=poll_interval,
                changed=sink_changed,
            )
            outcomes.append((sink_name, sink))
            sink_state = sink.state
        verdict = _judge("kafka-connect", outcomes, [base_config, sink_config or {}])
        ok = verdict.ok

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
            error=verdict.error,
            facets={
                "engine": "kafka-connect",
                "duration_seconds": time.time() - t_start,
                "connector_name": connector_name,
                "connector_class": connector_class,
                "sink_connector_name": sink_name,
                "connector_state": source.state,
                "sink_connector_state": sink_state,
                "failed_task_traces": verdict.failed_task_traces,
                "restarted": verdict.restarted,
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
