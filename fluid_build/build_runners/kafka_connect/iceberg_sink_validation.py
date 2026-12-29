# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Plan/validate-time checks for the Iceberg streaming sink (RFC §6.8).

These catch the connector's silent-fail-at-first-record traps BEFORE any apply:
a sink with no matching Iceberg expose (the deriver would no-op or mis-target),
an upsert mode the Kafka Connect sink would append through, a ``sink.changes``
choice nothing reads or a primary key with none declared (``_sink_changes``),
dynamic routing without a route field, and the
catalog traps below. It is a pure function returning (errors, warnings) — the
validate stage routes errors to its collector and surfaces warnings, mirroring
product_types.py. The Kafka-Connect and Debezium-Server runners run the SAME
checks through :func:`iceberg_sink_preflight` for every build that has a plan
(one that declares ``sink.format: iceberg``, or an embedded Debezium build that
derives its sink), derived or hand-written, so such a contract ``fluid validate``
rejects fails its run before any Connect REST call or ``application.properties``
write. Which builds those are is ONE answer, :func:`iceberg_sink_plan`, read off the build the runner
executes (:func:`executing_build`): the validator, the preflight and both
runners consume it, so none of them re-implements another's gate.

The catalog checks are TABLE-DRIVEN: each one reads the kind's row from
``providers/_iceberg_catalog.py`` (the classification the sink deriver, dbt
``catalogs.yml`` and the IaC emitters share) instead of matching literals.
This validator used to check only ``catalog == "rest"``, so ``catalog:
lakekeeper`` passed with no ``uri``, streamed over REST, and dbt wrote a
Snowflake-managed table for the same expose. Per sink build:

* the kind must be in the table: an unknown value gets each emitter's historic
  fallback, and those fallbacks disagree with one another;
* on GCP the catalog must be named: absent, the sink writes whatever catalog
  reaches the worker (REST by default, Glue by ``catalog-impl``...) while
  dbt-bigquery and the GCP IaC create a BigLake table;
* ``sink.catalog`` must agree with the expose's catalog, because dbt and the
  IaC read only the expose, and so must the catalog an override or a
  hand-written config selects (its ``type`` or ``catalog-impl``);
* every ``binding.location`` key in the row's ``sink_requires`` must be set,
  a warehouse counting when the deriver resolves one (DynamoDB and JDBC derive
  it from an explicit bucket); Glue keeps its advisory region warning: the
  warehouse falls back;
* a bucket ``{{ env.* }}`` template the DynamoDB, JDBC or BigQuery warehouse
  derives from, naming a variable that is unset or empty, is a warning here
  and an error in the runner's preflight;
* a catalog that addresses its warehouse by NAME (Lakekeeper, Polaris, Unity)
  must not be given an object-store URI, and one that mounts its REST API
  under a path (Lakekeeper's ``/catalog``) should have it in ``uri``;
* the runtime must ship the catalog's client (the stock Apache Iceberg Kafka
  Connect runtime has no Nessie client, and the published sink predates the
  ``bigquery`` catalog type);
* an operator override must not move the warehouse away from the binding, nor
  leave the connector carrying both ``type`` and ``catalog-impl``;
* ``sink.catalogAuth`` must be well formed, on a catalog reached over REST, in
  a sink config forge-cli derives, with no override map setting the auth
  properties it emits; an embedded Debezium run also needs its variable set
  (the Kafka Connect variable lives on the worker, which forge-cli cannot
  see); and an override map that inlines a ``credential`` or ``token`` value
  is a warning;
* every host a ``sink.catalogAuth`` credential reaches (the catalog, and an
  OAuth2 token endpoint) must be https and must not be link-local or a cloud
  metadata endpoint, an error
  here and in the run's preflight; and the operator must allow it: the variable
  paired with the host (``NAME@host``), and a hostname listed, because the
  worker or the server resolves it itself. Those lists are the operator's, so
  a missing entry is a warning here and an error in the preflight, which
  checks it before the variable is read;
* a storage host an override map names (``gcs.service.host``,
  ``adls.connection-string.*``, a setting of Hadoop), or an ``abfss://`` location, receives the
  storage credential of the worker or the server, with and without
  ``sink.catalogAuth``, so the operator lists it unless it is Google's or Azure's: a
  missing entry is a warning here and an error in the preflight;
* a broker or a token endpoint that a Kafka setting of the sink or the source names
  (``iceberg.kafka.*``, ``consumer.override.*`` and its siblings) receives the
  worker's Kafka login, so the operator lists it in the same way; a setting that
  weakens that login is refused;
* the ``binding.location`` text a derived sink config carries must not start
  with ``env:`` or hold ``${`` or a control character, and ``client.region``
  must be one host label.

Debezium builds in ``bring-your-own`` / ``managed`` mode create only the SOURCE
connector (no sink is derived), so none of this applies to them; an embedded
Debezium Server build is checked whenever it writes an Iceberg sink, derived
or from its hand-written ``server.sink.config``.

Why imperative Python and not JSON-Schema if/then: these are CROSS-OBJECT checks
(a build's sink ↔ a different expose's binding; a computed warehouse vs an
override). JSON Schema's conditionals (if/then/else, dependentRequired) only
express dependencies WITHIN one object and can't reference across array elements
or compute derived values — so they cannot express the build→expose join or the
warehouse cross-check. This is the same conclusion Apache Kafka Connect reached:
``ConfigDef.Validator`` can't see other fields, so cross-field validation must be
done imperatively by overriding the connector's ``validate()``. We keep ALL the
sink's cross-field checks in this one validator (single source of truth, richer
messages) rather than splitting the same-object ones into the schema.
"""

from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import logging
import os
import re
from dataclasses import dataclass
from typing import (
    AbstractSet,
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)
from urllib.parse import urlsplit

from ..._net import _is_metadata_address
from ...providers._iceberg_catalog import (
    BIGQUERY_LOCATION,
    BIGQUERY_PROJECT_ID,
    BUCKET_WAREHOUSE_KINDS,
    DYNAMODB_CATALOG_IMPL,
    FAMILY_GLUE,
    FAMILY_REST,
    FAMILY_UNKNOWN,
    GLUE_CATALOG_IMPL,
    CatalogKind,
    ResolvedIcebergCatalog,
    binding_catalog_kind,
    canonical_catalog_kind,
    catalog_kind_info,
    iceberg_catalog_kind,
    iceberg_sink_exposes,
    is_object_store_uri,
    known_catalog_kinds,
    resolve_iceberg_catalog,
    resolve_iceberg_sink_exposes,
)
from ...providers._iceberg_catalog_auth import (
    AUTH_OWNED_PROPERTIES,
    AUTHORIZATION_HEADER_PROPERTY,
    CATALOG_AUTH_FIELD,
    CONTROL_RE,
    EXPRESSION_RE,
    FORBIDDEN_TEXT_PATTERN,
    INLINE_CHECKED_KEYS,
    CatalogAuth,
    chooses_credential_receiver,
    is_literal_secret,
    parse_catalog_auth,
    raw_catalog_auth,
)
from ...secrets.policy import ALLOWLIST_ENV as SECRET_REF_ALLOWLIST_ENV
from ...secrets.policy import allowlist as secret_ref_allowlist
from ...secrets.policy import is_loopback, variable_allowed
from ...util.binding_paths import ENV_PLACEHOLDER_RE
from .._deployment_host_policy import ALLOWLIST_ENV as HOST_ALLOWLIST_ENV
from .._deployment_host_policy import _on_allowlist
from .._deployment_host_policy import allowlist as host_allowlist

LOG = logging.getLogger("fluid.acquire.iceberg_sink")

_Issues = Tuple[List[str], List[str]]

#: The published Apache Iceberg Kafka Connect sink (Confluent Hub). Its
#: ``CatalogUtil`` knows no ``bigquery`` type; Iceberg 1.10 adds it.
PUBLISHED_KAFKA_CONNECT_SINK_VERSION = "1.9.2"

#: The catalog each ``catalog-impl`` class is: Apache Iceberg's
#: ``CatalogUtil.ICEBERG_CATALOG_*`` classes (what each ``type`` loads) plus the
#: impl-only DynamoDB catalog. A ``catalog-impl`` that reaches the worker is
#: therefore compared as the catalog it is, not skipped as "no type". A class
#: not listed is a custom catalog: it matches no kind, BigLake included.
_IMPL_CATALOGS: Mapping[str, str] = {
    GLUE_CATALOG_IMPL: "glue",
    DYNAMODB_CATALOG_IMPL: "dynamodb",
    "org.apache.iceberg.rest.RESTCatalog": "rest",
    "org.apache.iceberg.nessie.NessieCatalog": "nessie",
    "org.apache.iceberg.hive.HiveCatalog": "hive",
    "org.apache.iceberg.jdbc.JdbcCatalog": "jdbc",
    "org.apache.iceberg.hadoop.HadoopCatalog": "hadoop",
    "org.apache.iceberg.gcp.bigquery.BigQueryMetastoreCatalog": "bigquery",
}


def builds_run_as(
    contract: Mapping[str, Any], build_id: Any, engine: Optional[str]
) -> List[Mapping[str, Any]]:
    """The builds of ``engine`` (of any engine for ``None``) that run under ``build_id``.

    An engine names more than one kind of build: DuckDB loads a source and runs SQL. Where an
    acquisition build is among them it is the one meant, since only those have a run context.
    """
    from .._acquisition_common import is_acquisition_build

    found = [
        build
        for build in contract.get("builds") or []
        if isinstance(build, Mapping)
        and build.get("id", "unknown") == build_id
        and (engine is None or str(build.get("engine") or "").strip().lower() == engine)
    ]
    return [build for build in found if is_acquisition_build(build)] or found


def executing_build(
    contract: Mapping[str, Any], build_id: Any, engine: Optional[str] = None
) -> Optional[Mapping[str, Any]]:
    """The build a runner whose run context carries ``build_id`` executes.

    ``build_acquisition_run_context`` ids a build ``build.get("id", "unknown")``
    (an explicit ``id: null`` runs as ``None``), so the same spelling selects it
    here. Both streaming runners read their properties from this build and the
    preflight checks this build, so the two can never look at different ones;
    they used to read ``builds[0]`` while the preflight checked ``build_id``.
    A build needs no id, so several may run as ``unknown``: a runner names its ``engine``, and two
    of that engine cannot be told apart. ``None`` then, and when no build carries the id.
    """
    found = builds_run_as(contract, build_id, engine)
    return found[0] if len(found) == 1 else None


@dataclass(frozen=True)
class IcebergSinkPlan:
    """How one build's runner assembles the Iceberg sink config it pushes.

    The two runtimes spell the catalog selector differently (Kafka Connect
    prefixes ``iceberg.catalog.``; Debezium Server takes bare keys) and merge
    different operator maps over the derived block, so the override checks read
    these instead of assuming the Kafka-Connect shape.
    """

    engine: str
    #: Does the runner derive a catalog block from the expose for this build?
    #: ``False`` means it pushes only the hand-written config, if there is one.
    derives: bool
    type_key: str
    impl_key: str
    #: ``(label, map)`` merged over the derived config, in merge order.
    overrides: Tuple[Tuple[str, Mapping[str, Any]], ...]
    #: ``(label, value)`` of the warehouse override the zero-drift check reads.
    warehouse_override: Tuple[str, Any]
    #: The key that names the tables the sink writes (``iceberg.tables`` for
    #: Kafka Connect, ``table-namespace`` for Debezium Server). An override map
    #: that sets it names the tables itself instead of the derived config.
    table_key: str = ""


def iceberg_sink_plan(build: Mapping[str, Any]) -> Optional[IcebergSinkPlan]:
    """How ``build``'s runner writes its Iceberg sink, or ``None`` if it has none.

    A plan exists for every build that declares an Iceberg sink or derives
    one, whether the config is derived or hand-written. It is the ONE gate:
    ``fluid validate`` checks a build exactly when this returns a plan, both
    runners run :func:`iceberg_sink_preflight` exactly then, and they derive
    exactly when ``plan.derives``. The Debezium runner derives from
    ``server.sink.type`` (default ``iceberg``) in embedded mode and never reads
    ``sink.format``, so selecting its builds by ``sink.format`` alone would let
    a deriving build skip every check while one that never derives (a
    bring-your-own build creates only the source connector) drew errors about
    a catalog nothing writes to.
    """
    props = build.get("properties") or {}
    sink = props.get("sink") or {}
    declares_iceberg = str(sink.get("format") or "").lower() == "iceberg"
    engine = str(build.get("engine") or "").strip().lower()

    if engine == "debezium":
        dbz = props.get("debezium") or {}
        if (dbz.get("deployment") or {}).get("mode", "bring-your-own") != "embedded":
            return None
        server_sink = (dbz.get("server") or {}).get("sink") or {}
        if server_sink.get("type", "iceberg") != "iceberg":
            return None
        derives = bool(server_sink.get("iceberg_sink_enabled", "config" not in server_sink))
        if not (declares_iceberg or derives):
            return None
        config = server_sink.get("config") or {}
        label = "debezium.server.sink.config"
        return IcebergSinkPlan(
            engine=engine,
            derives=derives,
            type_key="type",
            impl_key="catalog-impl",
            overrides=((label, config),),
            warehouse_override=(label, config.get("warehouse")),
            table_key="table-namespace",
        )

    if not declares_iceberg:
        return None
    kc = props.get("kafka-connect") or {}
    handwritten = kc.get("sink_connector_config")
    derives = bool(kc.get("iceberg_sink_enabled", handwritten is None))
    catalog_overrides = kc.get("iceberg_catalog_overrides") or {}
    # ``iceberg_catalog_overrides`` is applied inside the deriver, so it only
    # reaches the connector when the runner derives; a hand-written
    # ``sink_connector_config`` is merged over the result either way.
    overrides: Tuple[Tuple[str, Mapping[str, Any]], ...] = ()
    if derives:
        overrides += (("iceberg_catalog_overrides", catalog_overrides),)
    if isinstance(handwritten, Mapping):
        overrides += (("sink_connector_config", handwritten),)
    return IcebergSinkPlan(
        engine=engine,
        derives=derives,
        type_key="iceberg.catalog.type",
        impl_key="iceberg.catalog.catalog-impl",
        overrides=overrides,
        warehouse_override=(
            "iceberg_catalog_overrides",
            catalog_overrides.get("iceberg.catalog.warehouse"),
        ),
        table_key="iceberg.tables",
    )


def derives_table_identity(plan: IcebergSinkPlan) -> bool:
    """Does forge-cli derive the tables ``plan``'s sink config writes?

    ``True`` when the runner derives the config and no override map sets
    :attr:`IcebergSinkPlan.table_key`. Such a config writes the exposes the
    build's outputs pick (:func:`iceberg_sink_target`).
    """
    return plan.derives and not any(plan.table_key in m for _label, m in plan.overrides)


def iceberg_sink_target(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    plan: Optional[IcebergSinkPlan] = None,
) -> Tuple[Tuple[Mapping[str, Any], ...], Optional[str]]:
    """The Iceberg sink exposes ``build``'s sink writes, or why there are none.

    THE build->expose join: ``fluid validate``, the runner preflight, both
    streaming runners and the Kafka-Connect late-arrival target read it, so
    they name the same tables. A config forge-cli derives
    (:func:`derives_table_identity`) writes the exposes
    :func:`resolve_iceberg_sink_exposes` joins from the build's outputs, by
    the runtime's rule (one table for Kafka Connect, one namespace for
    Debezium Server). Any other config names its own tables and is checked
    against the first Iceberg sink expose. ``plan`` defaults to
    :func:`iceberg_sink_plan` of ``build``.
    """
    plan = plan if plan is not None else iceberg_sink_plan(build)
    if plan is not None and derives_table_identity(plan):
        return resolve_iceberg_sink_exposes(contract, build, namespace=plan.engine == "debezium")
    return iceberg_sink_exposes(contract)[:1], None


def validate_iceberg_sink(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """Return (errors, warnings) for every Iceberg streaming-sink build."""
    return _validate(contract)


def iceberg_sink_preflight(
    contract: Mapping[str, Any],
    build_id: Any,
    *,
    engine: Optional[str] = None,
    log: Optional[logging.Logger] = None,
) -> Optional[str]:
    """Run-time twin of ``fluid validate``: ONE build's sink errors, or ``None``.

    A runner calls this whenever :func:`iceberg_sink_plan` says it will push an
    Iceberg sink config, derived or hand-written, so a contract the validator
    rejects fails the run before any Connect REST call or file write instead of
    shipping a connector that never starts (both selector keys) or writes into
    a different catalog than dbt reads. ``build_id`` is the run context's id;
    the build is :func:`executing_build`, the one the runner reads its
    properties from, not one matched by message text. Warnings are logged and
    never fatal, the same split as ``fluid validate`` without ``--strict``, with
    one difference: a ``location.bucket`` template that ``fluid validate``
    only warns about (it may resolve where the sink runs) is an error here,
    because the runner derives the sink config in this process next. The
    template is read from the contract as written when the runner runs inside
    :func:`contract_as_written`, as the acquisition dispatcher runs it.
    """
    found = builds_run_as(contract, build_id, engine)
    if len(found) > 1:
        return (
            f"iceberg sink preflight failed: {len(found)} builds run as {build_id!r}, so the one "
            "to check cannot be told. Give each build an id of its own"
        )
    if not found:
        return None
    build = found[0]
    run_only: List[str] = []
    token = _AT_RUN.set(run_only)
    try:
        errors, warnings = _validate(contract, builds=(build,))
    finally:
        _AT_RUN.reset(token)
    for msg in warnings:
        (log or LOG).warning("iceberg_sink.preflight.warning build=%s %s", build_id, msg)
    if not errors:
        return None
    # ``fluid validate`` reports every error but the run-only ones.
    run_only_seen = {_redacted(e) for e in run_only}
    see = " (see `fluid validate`)" if any(e not in run_only_seen for e in errors) else ""
    return f"iceberg sink preflight failed{see}: " + "; ".join(errors)


def _validate(contract: Mapping[str, Any], *, builds: Optional[Iterable[Any]] = None) -> _Issues:
    errors: List[str] = []
    warnings: List[str] = []

    iceberg_exposes = iceberg_sink_exposes(contract)
    expose_ids = {e.get("exposeId") or e.get("id") for e in iceberg_exposes}

    candidates = (contract.get("builds") or []) if builds is None else builds
    for engine in ("kafka-connect", "debezium") if builds is None else ():
        nameless = len(builds_run_as(contract, "unknown", engine))
        if nameless > 1:
            errors.append(
                f"{nameless} {engine} builds run as 'unknown', so the run cannot tell them apart. "
                "Give each build an id of its own"
            )
    for build in candidates:
        if not isinstance(build, Mapping):
            continue
        # sink.changes, on every build: an ``apply`` that nothing reads would append.
        from fluid_build.build_runners._sink_changes import build_change_errors

        errors.extend(build_change_errors(contract, build))
        errors.extend(source_connector_errors(build, warnings))
        errors.extend(sink_map_errors(build))
        runtime = iceberg_sink_plan(build)
        if runtime is None:
            # Not a build that writes an Iceberg sink forge-cli knows of, so
            # nothing reads its catalogAuth. A hand-written sink config it
            # pushes anyway is still read for a variable reference.
            _check_unread_catalog_auth(build, errors)
            errors.extend(unplanned_sink_reference_errors(build, warnings))
            continue
        _check_build(contract, build, runtime, iceberg_exposes, expose_ids, errors, warnings)

    return [_redacted(e) for e in errors], [_redacted(w) for w in warnings]


def _redacted(message: str) -> str:
    """``message`` through the shared secret redactor, the one funnel every check uses.

    The checks quote contract values (a catalog ``uri``, an override's
    warehouse), and those reach ``fluid validate``'s output, the run
    preflight's log and the run error. A ``user:password@`` URL, a
    ``key=value`` secret or a value registered with
    :func:`~fluid_build.observability.secret_redactor.register_secret` is
    masked here whichever check wrote the message.
    """
    from fluid_build.observability.secret_redactor import redact_secret_text

    return redact_secret_text(message)


def _check_build(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    runtime: IcebergSinkPlan,
    iceberg_exposes: Sequence[Mapping[str, Any]],
    expose_ids: AbstractSet[Any],
    errors: List[str],
    warnings: List[str],
) -> None:
    props = build.get("properties") or {}
    sink = props.get("sink") or {}
    bid = build.get("id", "?")
    kc = props.get("kafka-connect") or {}
    streaming = kc.get("streamingSink") or kc.get("streaming_sink") or {}

    # 1. build -> expose join: an Iceberg sink needs a matching Iceberg
    #    expose (the deriver resolves the catalog identity from it). HARD.
    if not iceberg_exposes:
        errors.append(
            f"iceberg sink (build {bid!r}) has no expose with binding.format=iceberg; "
            "the connector has no table identity to write to"
        )
        return
    # The exposes the runner writes, by the resolver the runners call. A
    # derived config writes the exposes the build's outputs pick, and outputs
    # that pick none it can write are an error; a config that names its own
    # tables is checked against the first Iceberg expose. HARD.
    targets, join_error = iceberg_sink_target(contract, build, runtime)
    if join_error:
        errors.append(join_error)
    outputs = build.get("outputs") or []
    if not derives_table_identity(runtime) and outputs and not (set(outputs) & expose_ids):
        warnings.append(
            f"iceberg sink (build {bid!r}) outputs {list(outputs)} don't reference the "
            f"Iceberg expose(s) {sorted(x for x in expose_ids if x)}; the join is implicit"
        )

    # 2. Apache Iceberg's Kafka Connect sink appends every record (through 1.12.0),
    #    so an upsert mode would silently append. HARD. Change events are applied
    #    by the embedded Debezium Server sink (``sink.changes: apply``).
    if streaming.get("upsertMode") is True:
        errors.append(
            f"iceberg sink (build {bid!r}): streamingSink.upsertMode is not supported: "
            "Apache Iceberg's Kafka Connect sink appends every record. Remove it, or apply "
            "change events with the embedded Debezium Server sink (engine: debezium, "
            "sink.changes: apply)"
        )

    # 3. dynamic routing needs a route field, else records with no target are
    #    silently dropped. HARD.
    if streaming.get("dynamicEnabled") is True and not streaming.get("routeField"):
        errors.append(
            f"iceberg sink (build {bid!r}): streamingSink.dynamicEnabled requires "
            "streamingSink.routeField"
        )

    _check_catalog_auth(bid, sink, runtime, targets, errors, warnings)
    _check_unpaired_references(bid, sink, runtime, errors)
    _check_inlined_secrets(bid, sink, runtime, warnings)
    pushed = targets if runtime.derives else ()  # a hand-written config holds none of the binding
    _check_pushed_settings(
        f"iceberg sink (build {bid!r})",
        runtime,
        pushed,
        errors,
        warnings,
        sink,
    )

    # The catalog checks read each expose the sink writes. A Debezium Server
    # sink writes several only when they resolve to one catalog, so a message
    # an earlier expose produced is not repeated.
    auto_creates = _auto_creates(streaming, runtime)
    for index, target in enumerate(targets):
        binding = target.get("binding") or {}
        if index == 0:
            _check_catalog(bid, binding, sink, runtime, errors, warnings, auto_creates=auto_creates)
            continue
        more_errors: List[str] = []
        more_warnings: List[str] = []
        _check_catalog(
            bid, binding, sink, runtime, more_errors, more_warnings, auto_creates=auto_creates
        )
        errors.extend(m for m in more_errors if m not in errors)
        warnings.extend(m for m in more_warnings if m not in warnings)


def _check_catalog(
    bid: Any,
    binding: Mapping[str, Any],
    sink: Mapping[str, Any],
    runtime: IcebergSinkPlan,
    errors: List[str],
    warnings: List[str],
    *,
    auto_creates: bool = False,
) -> None:
    """The catalog checks (4-6), every one read off the kind's table row."""
    # The table the derived config names: ``<namespace>.<table>`` for Kafka
    # Connect's iceberg.tables, the namespace alone for Debezium Server's
    # table-namespace. Without one the derived config named the table
    # ``None.<table>`` (or Debezium Server's default namespace). HARD.
    if derives_table_identity(runtime):
        from ...providers._iceberg_catalog import iceberg_namespace

        location = binding.get("location") or {}
        if not iceberg_namespace(binding):
            errors.append(
                f"iceberg sink (build {bid!r}): the expose's binding names no table namespace, "
                "so the derived sink config has no namespace to write under. Set "
                "binding.location.database (on GCP, binding.location.dataset)"
            )
        elif runtime.engine == "kafka-connect" and not (
            location.get("table") or binding.get("table")
        ):
            errors.append(
                f"iceberg sink (build {bid!r}): the expose's binding names no table, so the "
                "derived iceberg.tables has none. Set binding.location.table"
            )
    loc = binding.get("location") or {}
    kind = iceberg_catalog_kind(binding, sink)
    info = catalog_kind_info(kind)
    sink_kind = canonical_catalog_kind(sink.get("catalog"))

    # An unknown kind gets each emitter's historic fallback (REST for the sink,
    # Snowflake-managed for dbt), so the per-kind checks below would be guesses
    # about a row that does not exist. Refuse the value instead. HARD.
    if info.family == FAMILY_UNKNOWN:
        from_sink = bool(sink_kind)
        raw = sink.get("catalog") if from_sink else loc.get("catalog")
        where = "sink.catalog" if from_sink else "binding.location.catalog"
        errors.append(
            f"iceberg sink (build {bid!r}): unknown Iceberg catalog {raw!r} in {where}; "
            f"use one of: {', '.join(known_catalog_kinds())}"
        )
        return
    if runtime.derives and runtime.engine in _CATALOG_AUTH_ENGINES:
        _check_location_text(bid, binding, sink, runtime, errors)

    # The sink must write through the catalog dbt and the IaC read. Both read
    # only the expose, so a ``sink.catalog``, an override or a hand-written
    # config that writes another catalog streams into one catalog while the
    # static table and the models live in another. Compared as the catalog the
    # worker builds: ``iceberg-rest``, ``lakekeeper`` and ``type=rest`` are all
    # the REST catalog. ONE error per cause, the most specific first. HARD.
    expose_kind = binding_catalog_kind(binding)
    reaching, origin = _reaching_catalog(info, runtime)
    if _gcp_catalog_unnamed(binding):
        if reaching is not None and reaching != "bigquery":
            _gcp_split(bid, sink, sink_kind, reaching, origin, runtime, errors)
    elif sink_kind and sink_kind != expose_kind:
        errors.append(
            f"iceberg sink (build {bid!r}): sink.catalog {sink.get('catalog')!r} disagrees "
            f"with the expose's catalog {expose_kind!r} ({_expose_source(binding)}); the sink "
            f"would write through {sink_kind} while dbt and the IaC read {expose_kind}. Set "
            f"binding.location.catalog: {sink_kind} and drop sink.catalog"
        )
    elif (
        origin is not None
        and reaching is not None
        and reaching != _wire_catalog(catalog_kind_info(expose_kind))
        and not _carries_both_selectors(kind, info, runtime)
    ):
        label, key, value = origin
        errors.append(
            f"iceberg sink (build {bid!r}): {label} sets {key}={value!r}, so the sink would "
            f"write through {_catalog_noun(reaching)} catalog while dbt and the IaC read the "
            f"expose's catalog {expose_kind!r} ({_expose_source(binding)}). Declare the "
            "catalog the sink writes to in binding.location.catalog; a REST endpoint that "
            "fronts Glue (Glue's Iceberg REST endpoint) is catalog: rest"
        )

    # 4. catalog tagged-union completeness, from the row's ``sink_requires``.
    #    HARD: forge can't derive a REST uri or a catalog name. A warehouse is
    #    present when the deriver resolves one (DynamoDB and JDBC derive it
    #    from an explicit bucket). A key the catalog needs only to start (the
    #    DynamoDB / JDBC warehouse, the BigQuery project) is also present when
    #    an override map sets its catalog property: the runner merges that map
    #    into the config it pushes. A bucket whose ``{{ env.* }}`` template
    #    does not resolve here is explicit, so ``fluid validate`` only warns:
    #    the runner's preflight, in the environment the sink config is
    #    derived in, refuses it when the sink would use that warehouse: a
    #    DynamoDB / JDBC catalog needs one to start, Debezium Server needs one
    #    to boot, and a Kafka Connect BigQuery sink reads it only to
    #    auto-create tables (see the BigQuery warning below). Otherwise the run
    #    warns too. Glue requires nothing (the warehouse falls back), so its
    #    region stays advisory.
    from ...providers._iceberg_catalog import unset_bucket_env_vars

    derived_warehouse = resolve_iceberg_catalog(binding, sink=sink, account_ref="").warehouse
    # Only a deriving build reads the bucket; one that does not pushes the
    # operator's map as written.
    as_written = _binding_as_written(binding)
    waits_on: Tuple[str, ...] = ()
    if runtime.derives and not _overrides_warehouse(runtime):
        waits_on = unset_bucket_env_vars(as_written, kind)
    if waits_on:
        required = "warehouse" in info.sink_requires
        refused = required or runtime.engine == "debezium" or auto_creates
        issue = _unresolved_bucket_issue(
            bid, kind, as_written, waits_on, required=required, refused=refused
        )
        run_only = _AT_RUN.get()
        if run_only is None or not refused:
            warnings.append(issue)
        else:
            errors.append(issue)
            run_only.append(issue)
    for key in info.sink_requires:
        if key == "warehouse" and waits_on:
            continue  # reported above, naming the variables
        present = derived_warehouse if key == "warehouse" else str(loc.get(key) or "").strip()
        start_prop = _start_only_property(key, kind)
        if not present and start_prop is not None:
            present = _overrides_catalog_property(runtime, start_prop)
        if not present:
            errors.append(
                f"iceberg sink (build {bid!r}): {kind} catalog requires "
                f"binding.location.{key}{_requires_hint(key, kind, info)}"
            )
    if info.family == FAMILY_GLUE and not loc.get("region"):
        warnings.append(
            f"iceberg sink (build {bid!r}): glue catalog without binding.location.region; "
            "the connector needs iceberg.catalog.client.region"
        )

    # A name-addressed catalog owns the storage location: handed an s3:// URI
    # as ``warehouse`` it looks up a warehouse literally called that and the
    # REST client's /v1/config fails before the first commit. HARD. Read off
    # the warehouse that reaches the sink: the binding's, else the last
    # override map that sets one (the runner merges them in that order).
    if info.warehouse_is_name:
        key = runtime.type_key[: -len("type")] + "warehouse"
        source, warehouse = "binding.location.warehouse", loc.get("warehouse")
        for label, mapping in runtime.overrides:
            if mapping.get(key):
                source, warehouse = f"{label} {key}", mapping.get(key)
        if is_object_store_uri(warehouse):
            example = (
                '"analytics" or "<project-id>/<name>"' if kind == "lakekeeper" else '"analytics"'
            )
            errors.append(
                f"iceberg sink (build {bid!r}): {kind} addresses a warehouse by NAME "
                f"(e.g. {example}), not an object-store URI; {source} is {warehouse!r}"
            )

    # Lakekeeper mounts the Iceberg REST API under ``/catalog``; a bare host
    # sends the client's GET /v1/config to a path that does not serve it.
    # Advisory: a reverse proxy may legitimately rewrite the path.
    uri = str(loc.get("uri") or "")
    if info.uri_suffix and uri and not uri.rstrip("/").endswith(info.uri_suffix):
        warnings.append(
            f"iceberg sink (build {bid!r}): binding.location.uri {uri!r} does not end in "
            f"{info.uri_suffix!r}; {kind} serves the Iceberg REST API under "
            f"<host>{info.uri_suffix}"
        )

    # The stock Apache Iceberg Kafka Connect runtime bundles the AWS, GCP and
    # Azure modules (Hive only in its -hive- distribution) but no iceberg-nessie
    # (apache/iceberg kafka-connect/build.gradle), so ``type=nessie`` fails to
    # load NessieCatalog on a stock worker. Advisory: a custom image may add it.
    if reaching == "nessie" and runtime.engine == "kafka-connect":
        warnings.append(
            f"iceberg sink (build {bid!r}): the stock Apache Iceberg Kafka Connect runtime "
            "does not bundle iceberg-nessie (apache/iceberg kafka-connect/build.gradle); "
            "add the iceberg-nessie jar to the worker's connector plugin directory, or "
            "the sink cannot load NessieCatalog"
        )
    # ``type=bigquery`` (BigQueryMetastoreCatalog) is in Iceberg's CatalogUtil
    # only from 1.10 (apache-iceberg-1.10.0 CatalogUtil.java:78, :321-322; absent
    # at apache-iceberg-1.9.2); the sink published on Confluent Hub is older,
    # so a stock worker fails to load the catalog at connector start.
    # Advisory: a runtime built from Iceberg >= 1.10 has it.
    if reaching == "bigquery" and runtime.engine == "kafka-connect":
        warnings.append(
            f"iceberg sink (build {bid!r}): the sink config sets "
            "iceberg.catalog.type=bigquery, which the published Apache Iceberg Kafka Connect "
            f"sink ({PUBLISHED_KAFKA_CONNECT_SINK_VERSION} on Confluent Hub) cannot load: "
            "Iceberg's CatalogUtil gains the bigquery type in 1.10, so on that sink the "
            "connector fails at start. Run a sink built from Iceberg >= 1.10"
        )
    # BigQueryMetastoreCatalog reads the warehouse to place a dataset it
    # creates, and a table it creates in a dataset with no default storage
    # location URI; without one, both throw IllegalArgumentException
    # (apache-iceberg-1.10.0 BigQueryMetastoreCatalog.java:146-161, :197-208,
    # :298-303). The Kafka Connect sink's auto-create calls createNamespace
    # before every createTable and catches only AlreadyExists / Forbidden
    # (IcebergWriterFactory.java:89, :122-137), so every table auto-create
    # throws, even in a dataset that exists. Debezium Server needs one to boot:
    # IcebergConfig declares ``debezium.sink.iceberg.warehouse`` as a String
    # with no default (memiiso/debezium-server-iceberg 1.2.0.Final
    # IcebergConfig.java:44-45), in the config mapping GlobalConfig nests
    # (GlobalConfig.java:14-15) and IcebergChangeConsumer injects
    # (IcebergChangeConsumer.java:79), and SmallRye Config refuses to start
    # with a required mapping property missing. Advisory; a bucket that waits
    # on a variable is reported above.
    if (
        reaching == "bigquery"
        and kind == "bigquery"
        and runtime.derives
        and not derived_warehouse
        and not waits_on
        and not _overrides_warehouse(runtime)
    ):
        warnings.append(
            f"iceberg sink (build {bid!r}): no gs:// warehouse can be derived from "
            "binding.location (a gs:// warehouse, or a bucket), so the derived bigquery "
            "catalog config sets none. "
            + (
                "Debezium Server declares debezium.sink.iceberg.warehouse with no default "
                "(debezium-server-iceberg 1.2.0.Final IcebergConfig), so the server refuses "
                "to boot without it, whether or not the tables exist. Set "
                "binding.location.warehouse or binding.location.bucket, or warehouse in "
                "debezium.server.sink.config"
                if runtime.engine == "debezium"
                else "With iceberg.tables.auto-create-enabled the sink calls createNamespace "
                "for every table it creates, and BigQueryMetastoreCatalog.createNamespace "
                "refuses without a warehouse, so table auto-creation fails even in a dataset "
                "that exists; without auto-create, tables that exist need none"
            )
        )

    _check_warehouse_override(bid, binding, sink, kind, info, runtime, warnings)
    _check_selector_overrides(bid, kind, info, runtime, errors)


#: The run-only errors of the :func:`iceberg_sink_preflight` that is running,
#: ``None`` under ``fluid validate``. The runner derives the sink config in
#: the same process right after the preflight, so a ``location.bucket``
#: template this environment cannot resolve leaves the sink with no
#: warehouse, or one in a bucket the contract does not name.
_AT_RUN: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar(
    "iceberg_sink_preflight", default=None
)

#: The contract as written, before the acquisition dispatcher resolved its
#: ``{{ env.* }}`` templates (see :func:`contract_as_written`).
_AS_WRITTEN: contextvars.ContextVar[Optional[Mapping[str, Any]]] = contextvars.ContextVar(
    "iceberg_sink_contract_as_written", default=None
)


@contextlib.contextmanager
def contract_as_written(contract: Mapping[str, Any]) -> Iterator[None]:
    """Let :func:`iceberg_sink_preflight` read ``contract`` as written.

    ``base._execute_acquisition_build`` resolves every ``{{ env.X }}`` before
    the runner sees the contract, and a missing or empty ``X`` becomes ``""``:
    ``acme-{{ env.LAKE_ENV }}-lake`` reaches the runner as ``acme--lake``.
    Inside this block the preflight reads the bucket template from
    ``contract``, so it names the variable and refuses the build instead of
    passing a warehouse in a bucket the contract does not name.
    """
    token = _AS_WRITTEN.set(contract)
    try:
        yield
    finally:
        _AS_WRITTEN.reset(token)


def _binding_as_written(binding: Mapping[str, Any]) -> Mapping[str, Any]:
    """``binding`` as the contract wrote it, while a runner runs; else ``binding``.

    The expose binding in the contract :func:`contract_as_written` holds whose
    resolution by the dispatcher's own resolver is ``binding``. Compared with
    strings stripped: a plan-embedded contract is first resolved by
    ``_contract_loader.resolve_contract_env_templates``, which strips every
    string it renders.
    """
    contract = _AS_WRITTEN.get()
    if contract is None or _AT_RUN.get() is None:
        return binding
    return _match_as_written(contract, binding)


def unresolved_bucket_vars_at_run(
    binding: Mapping[str, Any], kind: str, runtime: IcebergSinkPlan
) -> Tuple[str, ...]:
    """The unset or empty variables the derived warehouse waits on, as check 4 reads them.

    For a runner deriving inside :func:`contract_as_written`, where ``binding``
    is already resolved: the variables in its bucket as the contract wrote it.
    ``()`` outside that scope, for a build that does not derive, and when an
    override map sets the warehouse (the override is what reaches the sink).
    """
    contract = _AS_WRITTEN.get()
    if contract is None or not runtime.derives or _overrides_warehouse(runtime):
        return ()
    from ...providers._iceberg_catalog import unset_bucket_env_vars

    return unset_bucket_env_vars(_match_as_written(contract, binding), kind)


def _match_as_written(contract: Mapping[str, Any], binding: Mapping[str, Any]) -> Mapping[str, Any]:
    """The expose binding in ``contract`` that resolves to ``binding``, else ``binding``."""
    from ..base import _resolve_env_placeholders

    target = _stripped(binding)
    for expose in contract.get("exposes") or []:
        raw = expose.get("binding") if isinstance(expose, Mapping) else None
        if isinstance(raw, Mapping) and _stripped(_resolve_env_placeholders(dict(raw))) == target:
            return raw
    return binding


def _stripped(node: Any) -> Any:
    """``node`` with every string leaf stripped of surrounding whitespace."""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, Mapping):
        return {k: _stripped(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_stripped(v) for v in node]
    return node


def _unresolved_bucket_issue(
    bid: Any,
    kind: str,
    binding: Mapping[str, Any],
    names: Tuple[str, ...],
    *,
    required: bool,
    refused: bool,
) -> str:
    """Check 4's message for a warehouse that waits on unset or empty bucket variables."""
    raw = (binding.get("location") or {}).get("bucket")
    one = len(names) == 1
    unset = f"{', '.join(names)} {'is' if one else 'are'} unset or empty"
    refuses = f"the {kind} catalog refuses to start without a warehouse"
    if _AT_RUN.get() is not None:
        return (
            f"iceberg sink (build {bid!r}): the {kind} catalog's warehouse derives from "
            f"binding.location.bucket {raw!r}, and {unset} in the runner's environment, so "
            "the bucket does not resolve: the sink would get a warehouse in a bucket the "
            f"contract does not name, or none{f', and {refuses}' if required else ''}. "
            f"Set {'it' if one else 'them'} here, or set binding.location.warehouse"
        )
    return (
        f"iceberg sink (build {bid!r}): the {kind} catalog's warehouse derives from "
        f"binding.location.bucket {raw!r}, and {unset} here, so it cannot be derived at "
        f"validate time. Set {'it' if one else 'them'} where the sink runs"
        + (
            ": the runner refuses the build when the bucket does not resolve there"
            + (f", because {refuses}" if required else "")
            if refused
            else ""
        )
    )


def _auto_creates(streaming: Mapping[str, Any], runtime: IcebergSinkPlan) -> bool:
    """Does this Kafka Connect sink auto-create tables? Its default is off.

    ``streamingSink.autoCreate`` sets ``iceberg.tables.auto-create-enabled``,
    and an override map merged after it wins (apache-iceberg-1.10.0
    IcebergSinkConfig.java:154-159 defaults the key to false).
    """
    value: Any = streaming.get("autoCreate")
    for _label, cfg in runtime.overrides:
        if "iceberg.tables.auto-create-enabled" in cfg:
            value = cfg["iceberg.tables.auto-create-enabled"]
    return str(value).strip().lower() == "true"


def _requires_hint(key: str, kind: str, info: CatalogKind) -> str:
    """What a missing ``sink_requires`` key is to the sink, for check 4's error."""
    if key == "warehouse" and (info.warehouse_is_name or info.family == FAMILY_REST):
        return " (the catalog name)"
    if key == "warehouse" and kind in BUCKET_WAREHOUSE_KINDS:
        return (
            " (an object-store location), or a binding.location.bucket on platform aws or "
            "gcp to derive it from, or the sink's warehouse property in an override; the "
            f"{kind} catalog refuses to start without a warehouse"
        )
    if key == "project" and kind == "bigquery":
        return (
            f" (the sink's {BIGQUERY_PROJECT_ID}), or that property in an override; the "
            "bigquery catalog refuses to start without it"
        )
    return ""


def _start_only_property(key: str, kind: str) -> Optional[str]:
    """The catalog property behind a ``sink_requires`` key only the sink needs.

    DynamoDbCatalog and JdbcCatalog refuse to start without ``warehouse``, and
    BigQueryMetastoreCatalog without ``gcp.bigquery.project-id`` (the rows in
    ``_iceberg_catalog`` cite the upstream lines), so an override map that sets
    the property supplies what the sink needs. ``None`` for any other key.
    """
    if key == "warehouse" and kind in BUCKET_WAREHOUSE_KINDS:
        return "warehouse"
    if key == "project" and kind == "bigquery":
        return BIGQUERY_PROJECT_ID
    return None


def _overrides_catalog_property(runtime: IcebergSinkPlan, prop: str) -> bool:
    """Does an override map merged over the derived config set catalog property ``prop``?"""
    # A catalog property carries the same runtime prefix as the type key:
    # ``iceberg.catalog.warehouse`` on Kafka Connect, bare ``warehouse`` on
    # Debezium Server.
    key = runtime.type_key[: -len("type")] + prop
    return any(mapping.get(key) for _label, mapping in runtime.overrides)


def _overrides_warehouse(runtime: IcebergSinkPlan) -> bool:
    """Does an override map merged over the derived config set the warehouse?"""
    return _overrides_catalog_property(runtime, "warehouse")


def _wire_catalog(info: CatalogKind) -> str:
    """The catalog the worker builds from ``info``'s derived selector.

    ``rest`` for every REST-family kind (lakekeeper, polaris, unity,
    snowflake-managed), the kind itself for a native ``type``, and the kind a
    ``catalog-impl`` class is (glue, dynamodb).
    """
    if info.catalog_impl:
        return _IMPL_CATALOGS.get(info.catalog_impl, info.catalog_impl)
    return info.runtime_type or ""


def _reaching_catalog(
    info: CatalogKind, runtime: IcebergSinkPlan
) -> Tuple[Optional[str], Optional[Tuple[str, str, str]]]:
    """The catalog the worker builds, and the override that chose it.

    Starts from the derived kind (``info`` is :func:`iceberg_catalog_kind`'s
    row, so ``sink.catalog`` counts) when the runner derives, then reads every
    override map in merge order, the last one winning: a ``type`` names its
    catalog, and a ``catalog-impl`` is the catalog its class is (a class
    :data:`_IMPL_CATALOGS` does not know stays its own name, which matches no
    kind). ``origin`` is ``(map label, key, value)`` of the override that
    decided, ``None`` when the derived config did; the catalog is ``None``
    when nothing selects one.
    """
    reaching: Optional[str] = _wire_catalog(info) if runtime.derives else None
    origin: Optional[Tuple[str, str, str]] = None
    for label, mapping in runtime.overrides:
        if runtime.impl_key in mapping:
            impl = str(mapping[runtime.impl_key] or "").strip()
            reaching = _IMPL_CATALOGS.get(impl, impl) or None
            origin = (label, runtime.impl_key, impl)
        if runtime.type_key in mapping:
            wire = str(mapping[runtime.type_key] or "").strip().lower()
            reaching = wire or None
            origin = (label, runtime.type_key, wire)
    return reaching, origin


def _catalog_noun(catalog: str) -> str:
    """``a REST`` / ``a glue`` / ``a com.acme.Custom``, for the messages."""
    return f"a {'REST' if catalog == 'rest' else catalog}"


def _expose_source(binding: Mapping[str, Any]) -> str:
    """Where the expose's catalog comes from, for the disagreement messages."""
    loc = binding.get("location") or {}
    if canonical_catalog_kind(loc.get("catalog")):
        return "binding.location.catalog"
    return f"the {binding.get('platform')!r} platform default"


def _gcp_split(
    bid: Any,
    sink: Mapping[str, Any],
    sink_kind: str,
    reaching: str,
    origin: Optional[Tuple[str, str, str]],
    runtime: IcebergSinkPlan,
    errors: List[str],
) -> None:
    """GCP is the one platform where an absent catalog means two things.

    dbt-bigquery and the GCP IaC read only an EXPLICIT ``location.catalog`` and
    create a BigLake metastore table, while the sink writes through whatever
    catalog type reaches the worker (the ``rest`` platform default, a
    ``sink.catalog``, or a hand-written config). Unless that is BigLake too,
    one table is written to two catalogs. Naming the expose's catalog is the only
    way they agree. A catalog reached by ``catalog-impl`` (``sink.catalog:
    glue``, a hand-written ``GlueCatalog``) counts like any other. HARD.
    """
    if not runtime.derives:
        source = "the hand-written sink config"
    elif origin is not None:
        source = origin[0]
    elif sink_kind:
        source = f"sink.catalog {sink.get('catalog')!r}"
    else:
        source = "the 'gcp' platform default"
    errors.append(
        f"iceberg sink (build {bid!r}): the GCP Iceberg expose sets no "
        "binding.location.catalog, so it is read two ways: the sink would write through a "
        f"{'REST' if reaching == 'rest' else reaching} catalog ({source}) while dbt-bigquery and "
        "the GCP IaC, which read only "
        "binding.location.catalog, create a BigLake metastore table. Set "
        "binding.location.catalog: bigquery, or the REST kind your catalog is "
        "(e.g. rest, lakekeeper)"
    )


def _gcp_catalog_unnamed(binding: Mapping[str, Any]) -> bool:
    """Is ``binding`` a GCP Iceberg expose with no ``location.catalog``?"""
    from ...iac.provider_match import canonical_cloud

    loc = binding.get("location") or {}
    return canonical_cloud(binding.get("platform")) == "gcp" and not canonical_catalog_kind(
        loc.get("catalog")
    )


def _check_warehouse_override(
    bid: Any,
    binding: Mapping[str, Any],
    sink: Mapping[str, Any],
    kind: str,
    info: CatalogKind,
    runtime: IcebergSinkPlan,
    warnings: List[str],
) -> None:
    """5. zero-drift cross-check (consumes PR1's same_warehouse).

    If the operator overrides the warehouse it must still match the binding,
    else the streaming write and what dbt / the IaC address diverge. Operator
    wins (warn, not fail), per the locked decision. The comparison is against
    the warehouse the deriver itself resolves: for Glue that is PR1's canonical
    ``s3://`` writer (unchanged), for every other catalog it is
    ``location.warehouse``. Comparing a REST catalog's override against the
    Glue writer used to report a matching override as diverging.
    """
    label, override_wh = runtime.warehouse_override
    if not override_wh:
        return
    from fluid_build.providers.aws.util.warehouse import same_warehouse

    derived_wh = resolve_iceberg_catalog(binding, sink=sink, account_ref="").warehouse
    if not derived_wh and "warehouse" in info.sink_requires:
        # The binding has no warehouse to diverge from: check 4 refused it, or
        # (DynamoDB / JDBC) accepted the override as the sink's warehouse.
        return
    if same_warehouse(override_wh, derived_wh):
        return
    if info.family == FAMILY_GLUE:
        warnings.append(
            f"iceberg sink (build {bid!r}): {label} warehouse "
            f"{override_wh!r} diverges from the binding warehouse {derived_wh!r}; "
            "the connector will use the override but the static Glue table may differ"
        )
    else:
        warnings.append(
            f"iceberg sink (build {bid!r}): {label} warehouse "
            f"{override_wh!r} diverges from the binding warehouse {derived_wh!r} of the "
            f"{kind} catalog; the sink will write there while dbt and the IaC address "
            "the binding's warehouse"
        )


def _check_selector_overrides(
    bid: Any,
    kind: str,
    info: CatalogKind,
    runtime: IcebergSinkPlan,
    errors: List[str],
) -> None:
    """6. the merged config must carry ``type`` XOR ``catalog-impl``.

    Iceberg's ``CatalogUtil.buildIcebergCatalog`` throws "both type and
    catalog-impl are set" when it gets both, so the sink never starts. The
    deriver emits exactly one; an override of the OTHER key (``type`` over a
    derived Glue ``catalog-impl``, say) silently re-creates the crash, because
    override maps are merged last. Presence is what counts: CatalogUtil checks
    the key for null, so even an empty value trips it. HARD.
    """
    setters = _selector_setters(kind, info, runtime)
    if runtime.type_key in setters and runtime.impl_key in setters:
        errors.append(
            f"iceberg sink (build {bid!r}): the sink config would carry both "
            f"{runtime.type_key} (from {setters[runtime.type_key]}) and {runtime.impl_key} "
            f"(from {setters[runtime.impl_key]}); Iceberg's CatalogUtil refuses a catalog "
            "with both type and catalog-impl set, so the sink never starts. Keep one, and "
            "change catalogs with binding.location.catalog rather than an override"
        )


def _carries_both_selectors(kind: str, info: CatalogKind, runtime: IcebergSinkPlan) -> bool:
    """Check 6's condition: the sink never starts, so no catalog reaches it."""
    setters = _selector_setters(kind, info, runtime)
    return runtime.type_key in setters and runtime.impl_key in setters


def _selector_setters(kind: str, info: CatalogKind, runtime: IcebergSinkPlan) -> Dict[str, str]:
    """``{selector key: who set it}`` in the merged config, the last setter winning."""
    setters: Dict[str, str] = {}
    if runtime.derives:
        derived = runtime.impl_key if info.catalog_impl else runtime.type_key
        setters[derived] = f"the derived {kind} catalog config"
    for label, mapping in runtime.overrides:
        for key in (runtime.type_key, runtime.impl_key):
            if key in mapping:
                setters[key] = label
    return setters


# ---------------------------------------------------------------------------
# sink.catalogAuth
# ---------------------------------------------------------------------------

#: The engines whose runner derives an Iceberg sink config and reads
#: ``sink.catalogAuth`` into it.
_CATALOG_AUTH_ENGINES = ("kafka-connect", "debezium")


def _property_prefix(runtime: IcebergSinkPlan) -> str:
    """``iceberg.catalog.`` on Kafka Connect, ``""`` on Debezium Server."""
    return runtime.type_key[: -len("type")]


def _handwritten_label(engine: str) -> str:
    if engine == "debezium":
        return "properties.debezium.server.sink.config"
    return "properties.kafka-connect.sink_connector_config"


def _check_unread_catalog_auth(build: Mapping[str, Any], errors: List[str]) -> None:
    """A ``sink.catalogAuth`` on a build that writes no Iceberg sink. HARD.

    Nothing reads it there (a Kafka Connect build with another ``sink.format``,
    a Debezium build in bring-your-own or managed mode), so the auth the author
    declared would silently not apply.
    """
    sink = (build.get("properties") or {}).get("sink") or {}
    if raw_catalog_auth(sink) is None:
        return
    errors.append(
        f"build {build.get('id', '?')!r}: sink.{CATALOG_AUTH_FIELD} has no effect: it "
        "configures the Iceberg sink config forge-cli derives for a kafka-connect build "
        "with sink.format: iceberg or an embedded debezium build, and this build writes "
        "no such sink. Remove it"
    )


def _check_catalog_auth(
    bid: Any,
    sink: Mapping[str, Any],
    runtime: IcebergSinkPlan,
    targets: Sequence[Mapping[str, Any]],
    errors: List[str],
    warnings: List[str],
) -> None:
    """``sink.catalogAuth``: shape, catalog, derivation, overrides, the hosts it
    reaches, and the embedded Debezium variable at run time. HARD."""
    raw = raw_catalog_auth(sink)
    if raw is None:
        return
    head = f"iceberg sink (build {bid!r})"
    if runtime.engine not in _CATALOG_AUTH_ENGINES:
        errors.append(
            f"{head}: sink.{CATALOG_AUTH_FIELD} has no effect on engine {runtime.engine!r}: "
            f"only the {' and '.join(_CATALOG_AUTH_ENGINES)} runners derive an Iceberg sink "
            "config. Remove it"
        )
        return
    auth, problems = parse_catalog_auth(raw)
    errors.extend(f"{head}: {p}" for p in problems)
    prefix = _property_prefix(runtime)

    # The auth goes into the config forge-cli derives; a hand-written config is
    # pushed as written, so catalogAuth would silently not apply.
    if not runtime.derives:
        example = (
            # "<key> to <value>", not "<key>=<value>": the shared redactor masks
            # a value after a credential-shaped key, and these are not secrets.
            ", ".join(f"{prefix}{k} to {v}" for k, v in auth.example_properties().items())
            if auth is not None
            else f"{prefix}rest.auth.type to oauth2 and {prefix}credential to env:<VARIABLE>"
        )
        handwritten = any(
            m for label, m in runtime.overrides if label != "iceberg_catalog_overrides"
        )
        why = (
            f"this build's sink config is hand-written ({_handwritten_label(runtime.engine)})"
            if handwritten
            else "this build does not derive its sink config (derivation is turned off)"
        )
        errors.append(
            f"{head}: sink.{CATALOG_AUTH_FIELD} applies to a sink config forge-cli derives, "
            f"and {why}, so nothing reads it. Set the catalog's auth properties in the sink "
            f"config yourself (set {example}), or remove sink.{CATALOG_AUTH_FIELD}"
        )
        return

    # Only an Iceberg RESTCatalog reads these properties: the table's rows
    # whose runtime type is ``rest``. An unknown kind is refused by check 4.
    refused: List[str] = []
    for target in targets:
        kind = iceberg_catalog_kind(target.get("binding") or {}, sink)
        info = catalog_kind_info(kind)
        if info.family == FAMILY_UNKNOWN or info.speaks_rest or kind in refused:
            continue
        refused.append(kind)
        errors.append(
            f"{head}: sink.{CATALOG_AUTH_FIELD} configures an Iceberg REST catalog's auth, "
            f"and the {kind} catalog is not reached over REST (the sink builds Iceberg's "
            f"{_wire_catalog(info)} catalog), so nothing would read it. Remove "
            f"sink.{CATALOG_AUTH_FIELD}, or use a REST catalog kind"
        )

    # An override map merged over the derived config that also sets an auth
    # property makes the result depend on merge order, and Iceberg uses a
    # ``token`` over a ``credential`` when it gets both
    # (apache-iceberg-1.10.0 OAuth2Manager.java:118-119).
    for label, mapping in runtime.overrides:
        clashing = [f"{prefix}{k}" for k in AUTH_OWNED_PROPERTIES if f"{prefix}{k}" in mapping]
        clashing += [
            key
            for key in mapping
            if str(key).lower() == f"{prefix}{AUTHORIZATION_HEADER_PROPERTY}".lower()
        ]
        if clashing:
            errors.append(
                f"{head}: sink.{CATALOG_AUTH_FIELD} and {label} both set the catalog's auth "
                f"({', '.join(clashing)}), so which one reaches the catalog is ambiguous "
                "(Iceberg uses a token over a credential when it gets both). Remove those "
                f"keys from {label}, or remove sink.{CATALOG_AUTH_FIELD}"
            )
        # The operator pairs the credential with the catalog and the token
        # endpoint only, so nothing else may choose a receiver.
        receivers = [
            key
            for key in mapping
            if str(key).lower().startswith(prefix)
            and chooses_credential_receiver(str(key)[len(prefix) :])
        ]
        if receivers:
            errors.append(
                f"{head}: {label} sets {', '.join(map(str, receivers))}. With "
                f"sink.{CATALOG_AUTH_FIELD} the sink signs requests where the catalog tells it and "
                "gets storage credentials from the catalog or from "
                f"{_CREDENTIAL_CHAIN[runtime.engine]} own credential chain, so that the catalog's "
                "credential goes only to the hosts the operator paired with it. "
                f"Remove those keys from {label}, or remove sink.{CATALOG_AUTH_FIELD}"
            )
        # Debezium Server reads its sink settings as one map, and SmallRye Config
        # drops the quotes around a map's key, so ``"uri"`` would be ``uri`` there
        # and another key in every check here.
        quoted = [
            key for key in mapping if runtime.engine == "debezium" and re.search(r'["\\]', str(key))
        ]
        if quoted:
            errors.append(
                f"{head}: {label} has the key {', '.join(map(str, quoted))}. Debezium Server drops "
                "the quotes around a key, so it could read another setting than the one written, "
                "and no setting's name holds a quote or a backslash. Write the setting's name "
                "without a quote or a backslash"
            )
        _check_override_references(
            head, auth, runtime, label, mapping, [*clashing, *receivers, *quoted], errors
        )

    _check_catalog_auth_reach(head, auth, refused, runtime, targets, errors, warnings)


def _read_by_iceberg(runtime: IcebergSinkPlan, key: Any) -> bool:
    """Does the sink hand ``key`` of an override map to Iceberg?

    Every Debezium Server sink key is an Iceberg consumer or catalog property.
    On Kafka Connect those are the ``iceberg.*`` keys except ``iceberg.kafka.*``,
    which configure the control topic's Kafka clients; the rest (such as
    ``consumer.override.*``) configure the connector's Kafka side too.
    """
    if runtime.engine == "debezium":
        return True
    text = str(key)
    return text.startswith("iceberg.") and not text.startswith("iceberg.kafka.")


#: Where a storage credential comes from when the contract may not name it.
_CREDENTIAL_CHAIN: Mapping[str, str] = {
    "kafka-connect": "the Kafka Connect worker's",
    "debezium": "the embedded Debezium Server's",
}


def _check_override_references(
    head: str,
    auth: Optional[CatalogAuth],
    runtime: IcebergSinkPlan,
    label: str,
    mapping: Mapping[str, Any],
    clashing: Sequence[str],
    errors: List[str],
) -> None:
    """With ``sink.catalogAuth``, no other value Iceberg reads may name a variable. HARD.

    The operator pairs the one variable ``catalogAuth`` names with the hosts it
    reaches (:func:`_check_catalog_auth_destinations`). An override value that
    references another (``env:``, or a ``${...}`` the worker's config providers
    or SmallRye Config resolve) would carry that variable to the same hosts, in
    a header, a property or a path, resolved where the sink runs, after these
    checks. ``binding.location`` text is held to the same rule
    (:func:`_check_location_text`), and so is a control character, which could
    end the value early and start another header or property. A key that
    already clashes with ``catalogAuth`` has its own error, and so does the
    catalog uri, a destination :func:`_destination_host` refuses with its own
    reason.
    """
    from fluid_build.observability.secret_redactor import is_sensitive_key_name

    variable = auth.env_var if auth is not None else f"the sink.{CATALOG_AUTH_FIELD} variable"
    uri_key = f"{_property_prefix(runtime)}uri"
    for key, value in mapping.items():
        if key in clashing or key == uri_key or value is None or not _read_by_iceberg(runtime, key):
            continue
        text = str(value)
        if CONTROL_RE.search(text):
            errors.append(
                f"{head}: {label} {key} holds a control character (the value is not shown), "
                "which could end it early and start another header or property. Remove it"
            )
        elif re.search(FORBIDDEN_TEXT_PATTERN, text):
            advice = (
                f"A credential reaches the catalog only through sink.{CATALOG_AUTH_FIELD}, and "
                f"a storage credential comes from {_CREDENTIAL_CHAIN[runtime.engine]} own "
                "credential chain (for S3, its AWS environment or instance profile). Remove the "
                f"key, or remove sink.{CATALOG_AUTH_FIELD}"
                if is_sensitive_key_name(str(key))
                else f"Write the value itself, or remove sink.{CATALOG_AUTH_FIELD}"
            )
            errors.append(
                f"{head}: {label} {key} starts with env:, or holds ${{ (the value is not "
                f"shown). The sink config hands it to {_REFERENCES_RESOLVED_BY[runtime.engine]}, "
                "after these checks, so it could carry another variable to the hosts the "
                f"operator paired with {variable}. {advice}"
            )


#: A value Iceberg resolves from the environment (``env:``) or a config
#: provider / SmallRye expression (``${``): a reference to a variable.
_REFERENCE_PATTERN = f"{EXPRESSION_RE.pattern}|^\\s*env:"


def _check_unpaired_references(
    bid: Any,
    sink: Mapping[str, Any],
    runtime: IcebergSinkPlan,
    errors: List[str],
) -> None:
    """Without ``sink.catalogAuth``, no value Iceberg reads may name a variable. HARD.

    Iceberg's REST catalog replaces any property value that starts with
    ``env:`` by that variable of the process that runs the sink
    (``RESTSessionCatalog.initialize`` calls ``EnvironmentUtil.resolveAll``),
    and the catalog ``uri`` is another property of the same map. A contract
    that writes ``token: env:NAME`` and picks the ``uri`` would send the
    operator's variable to a host the contract chose. ``sink.catalogAuth`` is
    the one place a variable is named: the operator pairs it with the hosts it
    reaches (:func:`_check_catalog_auth_destinations`). Every override map the
    plan carries (``iceberg_catalog_overrides``, ``sink_connector_config``, a
    Debezium ``server.sink.config``) is read here, derived or hand-written;
    with ``sink.catalogAuth`` set :func:`_check_override_references` reads
    them instead, so the two never report the same key. A ``${`` that the
    worker's config providers or SmallRye Config would expand is refused in the
    same keys: only what Iceberg reads (:func:`_read_by_iceberg`), as there.
    """
    if raw_catalog_auth(sink) is not None or runtime.engine not in _CATALOG_AUTH_ENGINES:
        return
    head = f"iceberg sink (build {bid!r})"
    for label, mapping in runtime.overrides:
        for key, value in mapping.items():
            if value is None:
                continue
            text = str(value)
            if not _read_by_iceberg(runtime, key) or not re.search(_REFERENCE_PATTERN, text):
                continue
            errors.append(
                f"{head}: {label} {key} starts with env:, or holds ${{ (the value is not "
                f"shown). The sink config hands it to {_REFERENCES_RESOLVED_BY[runtime.engine]}, "
                "after these checks, so it could send any variable of that environment to the "
                "catalog host this contract names. Name a variable only through "
                f"sink.{CATALOG_AUTH_FIELD}, which the operator pairs with the hosts it "
                f"reaches, and remove the value from {label}"
            )


def unplanned_sink_reference_errors(
    build: Mapping[str, Any], warnings: Optional[List[str]] = None
) -> List[str]:
    """The ``env:``, storage host and Kafka login errors of a sink config a build pushes without
    an :class:`IcebergSinkPlan`. A host the operator has yet to list goes to ``warnings``
    when ``fluid validate`` gives that list; a runner gives none, and it is an error.

    :func:`iceberg_sink_plan` is ``None`` for a build that neither declares
    ``sink.format: iceberg`` nor derives, yet an embedded Debezium Server
    whose sink type is the default ``iceberg`` still writes the hand-written
    ``server.sink.config``, and a Kafka Connect build pushes its hand-written
    ``sink_connector_config``. Iceberg resolves ``env:`` in either, so the
    rule of :func:`_check_unpaired_references` holds without the plan. Empty when the build has a plan (:func:`_validate` and
    :func:`iceberg_sink_preflight` read that case) or no such config.
    """
    if iceberg_sink_plan(build) is not None:
        return []
    props = build.get("properties") or {}
    engine = str(build.get("engine") or "").strip().lower()
    if engine == "debezium":
        dbz = props.get("debezium") or {}
        if (dbz.get("deployment") or {}).get("mode", "bring-your-own") != "embedded":
            return []
        server_sink = (dbz.get("server") or {}).get("sink") or {}
        config = server_sink.get("config")
        sink_type = str(server_sink.get("type") or "iceberg").strip().lower()
        if sink_type != "iceberg" or not isinstance(config, Mapping):
            return []
        label, key_type, impl = "debezium.server.sink.config", "type", "catalog-impl"
    elif engine == "kafka-connect":
        config = (props.get("kafka-connect") or {}).get("sink_connector_config")
        if not isinstance(config, Mapping):
            return []
        label, key_type, impl = (
            "kafka-connect.sink_connector_config",
            "iceberg.catalog.type",
            "iceberg.catalog.catalog-impl",
        )
    else:
        return []
    plan = IcebergSinkPlan(
        engine=engine,
        derives=False,
        type_key=key_type,
        impl_key=impl,
        overrides=((label, config),),
        warehouse_override=(label, None),
    )
    errors: List[str] = []
    # A build without a plan never reads sink.catalogAuth (``fluid validate``
    # refuses one there, _check_unread_catalog_auth), and no other check reads
    # its config at run time: the scan runs whatever the sink block holds.
    _check_unpaired_references(build.get("id", "?"), {}, plan, errors)
    # A runner gives no list for warnings: this is the run, where a missing entry is an error.
    unlisted = [] if warnings is None else warnings
    token = _AT_RUN.set([]) if warnings is None else None
    try:
        head = f"sink connector (build {build.get('id', '?')!r})"
        _check_pushed_settings(head, plan, (), errors, unlisted, {})
    finally:
        if token is not None:
            _AT_RUN.reset(token)
    return [_redacted(e) for e in errors]


def _check_catalog_auth_env_at_run(
    head: str, auth: Optional[CatalogAuth], runtime: IcebergSinkPlan, errors: List[str]
) -> None:
    """The embedded Debezium preflight: the named variable must be set. HARD, run only.

    The runner starts Debezium Server with this process's environment, and
    Iceberg drops a catalog property whose ``env:`` variable is unset
    (apache-iceberg-1.10.0 EnvironmentUtil.java:39-43), so the sink would reach
    the catalog without credentials. Only presence is tested; the value is
    never logged or returned. A Kafka Connect sink resolves the variable on the
    Connect worker, whose environment forge-cli cannot see, so it gets no such
    check.
    """
    run_only = _AT_RUN.get()
    if auth is None or run_only is None or runtime.engine != "debezium":
        return
    value = os.environ.get(auth.env_var)
    if value:
        # The secret the embedded server will read: register it so the shared
        # redactor masks it in any message or log line from this process.
        from fluid_build.observability.secret_redactor import register_secret

        register_secret(value)
        return
    issue = (
        f"{head}: sink.{CATALOG_AUTH_FIELD}.{auth.env_field} names {auth.env_var}, which is "
        "unset or empty in the runner's environment. The embedded Debezium Server inherits "
        "that environment, and Iceberg drops a catalog property whose env: variable is "
        f"unset, so the sink would reach the catalog without credentials. Set {auth.env_var} "
        "before the run"
    )
    errors.append(issue)
    run_only.append(issue)


#: The environment each engine resolves ``sink.catalogAuth``'s ``env:<NAME>`` from.
_RESOLVED_FROM: Mapping[str, str] = {
    "kafka-connect": "the Kafka Connect worker's environment",
    "debezium": "this runner's environment, which the embedded Debezium Server inherits,",
}

_OPERATOR_ONLY = (
    "in the OPERATOR environment (a shell or CI variable, not a project .env, which is "
    "ignored for these settings)"
)


#: A URL's scheme and authority: what decides where a request goes.
_URL_HEAD_RE = re.compile(r"[^/]*(?://[^/?#]*)?")


def _rendered_at_run(value: str) -> bool:
    """Under ``fluid validate``, does ``value`` wait on a ``{{ env.* }}`` template?

    The acquisition dispatcher renders every such template before a runner
    and its preflight see the contract (``build_runners/base.py``), so the
    preflight checks the value the sink receives. ``fluid validate`` sees the
    template itself and leaves the check to the run, but only when the
    template is where it changes the answer: in a URL's scheme or authority,
    not in its path.
    """
    if _AT_RUN.get() is not None:
        return False
    head = _URL_HEAD_RE.match(value)
    return bool(ENV_PLACEHOLDER_RE.search(head.group(0) if head else value))


def _catalog_uri_reaching(binding: Mapping[str, Any], runtime: IcebergSinkPlan) -> Tuple[str, str]:
    """The catalog uri the sink's REST client calls, and the setting that names it.

    ``binding.location.uri``, unless an override map merged over the derived
    config sets the uri property: the last one wins, as the runner merges them.
    The credential goes wherever this points.
    """
    key = f"{_property_prefix(runtime)}uri"
    uri = str((binding.get("location") or {}).get("uri") or "")
    source = "binding.location.uri"
    for label, mapping in runtime.overrides:
        if key in mapping:
            uri, source = str(mapping[key] or ""), f"{label} {key}"
    return uri, source


def _ip_literal(host: str) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
    """``host`` as an address, an IPv4-mapped IPv6 one as its IPv4; ``None`` for a name.

    Parsed as written: ``10.0.0.1%25.example`` is a name, not 10.0.0.1.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _check_catalog_auth_reach(
    head: str,
    auth: Optional[CatalogAuth],
    refused: Sequence[str],
    runtime: IcebergSinkPlan,
    targets: Sequence[Mapping[str, Any]],
    errors: List[str],
    warnings: List[str],
) -> None:
    """The hosts the credential reaches, then the embedded Debezium variable.

    In that order, so a refused destination never reads the variable.
    ``refused`` names the catalog kinds not reached over REST: that is already
    an error, and nothing there reads the credential, so nothing reads the
    variable either.
    """
    if auth is None or refused:
        return
    if not _check_catalog_auth_destinations(head, auth, runtime, targets, errors, warnings):
        _check_catalog_auth_env_at_run(head, auth, runtime, errors)


def _credential_destinations(
    auth: CatalogAuth, runtime: IcebergSinkPlan, targets: Sequence[Mapping[str, Any]]
) -> List[Tuple[str, str, str]]:
    """``(role, setting, url)`` for each host the credential reaches.

    The catalog the sink calls (:func:`_catalog_uri_reaching`), once per uri,
    and for ``oauth2`` the token endpoint, which receives the credential itself
    while the catalog receives a token minted from it.
    """
    destinations: List[Tuple[str, str, str]] = []
    for target in targets:
        uri, source = _catalog_uri_reaching(target.get("binding") or {}, runtime)
        if uri.strip() and all(uri != url for _role, _source, url in destinations):
            destinations.append(("Iceberg catalog", source, uri))
    if auth.type == "oauth2":
        source = f"sink.{CATALOG_AUTH_FIELD}.oauth2ServerUri"
        destinations.append(("OAuth2 token endpoint", source, auth.oauth2_server_uri))
    return destinations


def _received(auth: CatalogAuth, role: str) -> str:
    """What the ``role`` host receives of the credential, for the messages."""
    if role == "OAuth2 token endpoint":
        return f"the credential in {auth.env_var} (the client id and secret)"
    if auth.type == "oauth2":
        return f"a token minted from the credential in {auth.env_var}"
    return f"the token in {auth.env_var}"


#: A host the operator can list: a DNS name (``urlsplit`` has lowercased it) or
#: an IP address, in plain characters. The refusal's ``export`` line repeats
#: the host, so a quote, ``$(`` or comma there would turn the operator's paste
#: into a command, or into a bare entry that lets some other variable go to any
#: host. A ``%`` zone id names an interface, never a remote catalog.
_PLAIN_HOST_RE = re.compile(r"[a-z0-9._-]+|[0-9a-f:.]+")


def _not_https(source: str, role: str, receives: str) -> str:
    return (
        f"{source} must be an https:// URL: the {role} receives {receives} on every "
        "request, and http would carry it in clear text, so a loopback host needs https too"
    )


def _destination_host(url: str, source: str, role: str, receives: str) -> Tuple[str, str]:
    """``(host, "")`` for a destination the operator may allow, else ``("", why not)``.

    "Why not" is a refusal no operator entry changes: the URL holds text the
    sink expands after this check (``FORBIDDEN_TEXT_PATTERN``: a ``${...}``
    config-provider or SmallRye expression, a leading ``env:``, a control
    character), so the host it ends up calling is not the one read here; the
    URL is not https (a loopback one included), carries a ``user:password@``
    part, names no plain host (:data:`_PLAIN_HOST_RE`), or names a link-local,
    unspecified or cloud metadata address
    (:data:`fluid_build._net.CLOUD_METADATA_ADDRESSES`), also inside an
    IPv4-mapped or NAT64 address: the deployment host policy's rule, through
    the same :func:`fluid_build._net._is_metadata_address`. Python and the JVM
    split a URL's authority alike only when it holds no such part, so the host
    checked here is the one the sink connects to.
    """
    if re.search(FORBIDDEN_TEXT_PATTERN, url):
        # SmallRye expands ``https://10.0.0.5:${p}/x`` with ``p=443@evil.example``
        # to a URL whose host is evil.example: the host is decided after this check.
        return "", (
            f"{source} starts with env:, or holds ${{ or a control character (the value is "
            "not shown): the sink expands or reads such text after this check, so the "
            f"{role} host that receives {receives} cannot be checked. Write the URL itself"
        )
    no_host = f"{source} names no host, so where the {role} sends {receives} cannot be checked"
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:  # an unbalanced "[" in the netloc: no host can be read
        return "", no_host
    if parts.scheme != "https":
        return "", _not_https(source, role, receives)
    if "@" in parts.netloc:
        return "", (
            f"{source} carries a user:password@ part (not shown). Remove it: the {role} "
            f"receives {receives}, and a credential belongs in that variable, not in the URL"
        )
    if not host:
        return "", no_host
    if not _PLAIN_HOST_RE.fullmatch(host):
        return "", (
            f"{source} names a host that is not a plain DNS name or IP address (letters, "
            "digits, '.', '-' and '_'; a non-ASCII name in its xn-- form; no zone id). It "
            f"is not shown, and the {role} would receive {receives}"
        )
    address = _ip_literal(host)
    if address is not None and _is_metadata_address(address):
        return "", (
            f"the {role} host {host!r} ({source}) is link-local, unspecified or a known cloud "
            f"metadata endpoint; no {role} is ever there, and this is refused even with an "
            "allowlist entry"
        )
    return host, ""


#: Loopback and private networks, named one by one: "not public" would take in the ranges that wrap
#: a public IPv4 address (NAT64, 6to4, Teredo).
_NEAR_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "::1/128",
        "fc00::/7",
    )
)


def _is_near(host: str) -> bool:
    """Is ``host`` ``localhost``, or an address on this machine or in a private network?"""
    address = _ip_literal(host.strip("[]"))
    if address is None:
        return is_loopback(host)
    return any(address.version == net.version and address in net for net in _NEAR_NETWORKS)


def _unlisted_host(host: str) -> Optional[str]:
    """Why ``host`` needs a host-list entry the operator has not given, or ``None``.

    The rule the founder chose for these sinks on 2026-11-04. The Kafka Connect
    worker or the Debezium Server
    resolves a hostname itself, after this check, so no DNS answer seen here
    shows where it will connect: a name passes only when the operator lists it
    in ``FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST``, or when it is
    ``localhost``. An IP literal keeps the deployment host policy's rules
    (``_deployment_host_policy.py``): a private or loopback address needs no
    entry, a public one is listed (link-local and metadata addresses are
    refused before this, by :func:`_destination_host`). Nothing is resolved.
    A listed host is matched by that policy's own suffix rule, so the two
    lists cannot read differently.
    """
    if _on_allowlist(host, host_allowlist()):
        return None
    if _is_near(host):
        return None
    kind = "name" if _ip_literal(host) is None else "public address"
    return f"is a {kind} not in {HOST_ALLOWLIST_ENV}"


def _check_catalog_auth_destinations(
    head: str,
    auth: CatalogAuth,
    runtime: IcebergSinkPlan,
    targets: Sequence[Mapping[str, Any]],
    errors: List[str],
    warnings: List[str],
) -> bool:
    """Every host the credential reaches must be https and allowed by the operator.

    The contract names the variable (``tokenEnv`` / ``credentialEnv``) and the
    hosts (:func:`_credential_destinations`). Iceberg resolves ``env:<NAME>``
    where the sink runs (on embedded Debezium, from this runner's whole
    environment) and sends the value there, so without an operator boundary any
    variable there could go to a host the contract chose. Each host needs:

    * https, and an address no entry has to rule out (:func:`_destination_host`).
      HARD;
    * the variable paired with it in ``FLUID_ACQUISITION_SECRET_REF_ALLOWLIST``
      (``NAME@host``), unless it is loopback (``fluid_build.secrets.policy.variable_allowed``);
    * a hostname listed in ``FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST``
      (:func:`_unlisted_host`).

    Both lists are operator-only (``credentials/protected_env.py`` ignores a
    project dotenv file's value) and are read where the sink config is
    derived: the run's preflight refuses, and ``fluid validate``, which may run
    without them, warns with the entries the run needs. Returns ``True`` when
    the run must stop.
    """
    hard: List[str] = []
    reasons: List[str] = []
    pairs: List[str] = []
    hosts: List[str] = []
    for role, source, url in _credential_destinations(auth, runtime, targets):
        if _rendered_at_run(url):
            # A template decides the host, which the run checks once rendered;
            # a scheme written out is decided now.
            scheme, written, _rest = url.partition("://")
            if written and not ENV_PLACEHOLDER_RE.search(scheme):
                if scheme.strip().lower() != "https":
                    hard.append(f"{head}: {_not_https(source, role, _received(auth, role))}")
            continue
        host, problem = _destination_host(url, source, role, _received(auth, role))
        if problem:
            hard.append(f"{head}: {problem}")
            continue
        unlisted = _unlisted_host(host)
        if unlisted is not None:
            reasons.append(f"the {role} host {host!r} {unlisted}")
            hosts.append(host)
        if not variable_allowed(auth.env_var, host):
            reasons.append(
                f"{auth.env_var} is not paired with the {role} host {host!r} in "
                f"{SECRET_REF_ALLOWLIST_ENV}"
            )
            pairs.append(f"{auth.env_var}@{host}")
    errors.extend(hard)
    if reasons:
        issue = _unallowed_destinations(head, auth, runtime, reasons, pairs, hosts)
        run_only = _AT_RUN.get()
        if run_only is None:
            warnings.append(issue)
        else:
            errors.append(issue)
            run_only.append(issue)
    return bool(hard or reasons)


def _unallowed_destinations(
    head: str,
    auth: CatalogAuth,
    runtime: IcebergSinkPlan,
    reasons: Sequence[str],
    pairs: Sequence[str],
    hosts: Sequence[str],
) -> str:
    """The refusal of the destinations the operator has yet to allow, with one export."""
    settings: List[str] = []
    if pairs:
        # Rebuilt from the parsed list, so an entry the parser ignores is not echoed back.
        current = [f"{n}@{h}" if h else n for n, h in secret_ref_allowlist()]
        entries = ",".join(dict.fromkeys([*current, *pairs]))
        settings.append(f'{SECRET_REF_ALLOWLIST_ENV}="{entries}"')
    if hosts:
        entries = ",".join(dict.fromkeys([*host_allowlist(), *hosts]))
        settings.append(f'{HOST_ALLOWLIST_ENV}="{entries}"')
    return (
        f"{head}: sink.{CATALOG_AUTH_FIELD}.{auth.env_field} names {auth.env_var}. Iceberg "
        f"resolves it from {_RESOLVED_FROM[runtime.engine]} and sends it to hosts this "
        "contract names, and the run refuses until the operator allows each: "
        f"{'; '.join(dict.fromkeys(reasons))}. A contract names both the variable and the "
        "hosts, so without the operator's lists any variable there could go to a host the "
        "contract chose; a hostname needs an entry because the sink resolves it itself, "
        "later, where no lookup made here applies. If this is intended, add the entries "
        f"{_OPERATOR_ONLY}; this keeps the ones set here: export {' '.join(settings)}. Leave "
        "the port off: a host written "
        "with a port never matches. A loopback host needs no entry, and a private IP address "
        "needs only the pairing"
    )


#: Iceberg's ``GCPProperties.GCS_SERVICE_HOST``: ``PrefixedStorage`` gives it to the Google
#: client's ``setHost``, and that client signs in on every request it sends there
#: (apache-iceberg-1.10.0 gcp/.../gcs/PrefixedStorage.java:65-78; google-cloud-java
#: ``HttpTransportOptions.getHttpRequestInitializer``).
_GCS_HOST = "gcs.service.host"
#: ``AzureProperties.ADLS_CONNECTION_STRING_PREFIX``, then the account: the client's endpoint, set
#: after its SAS token, key, token or default credential (azure/.../AzureProperties.java,
#: ``applyClientConfiguration``).
_ADLS_ENDPOINT_PREFIX = "adls.connection-string."


#: Google's and Microsoft's own hosts for storage, tokens and OneLake: a credential sent there
#: stays with the service it is for.
_THEIR_HOSTS = (
    ".googleapis.com",
    ".core.windows.net",
    ".core.usgovcloudapi.net",
    ".core.chinacloudapi.cn",
    ".storage.azure.net",
    ".fabric.microsoft.com",
    "login.microsoftonline.com",
    "login.microsoftonline.us",
    "login.chinacloudapi.cn",
    "login.partner.microsoftonline.cn",
)
#: An Azure location names its account's host (``ADLSLocation``), and the client signs in there.
#: The host is what follows the first ``@``. A second one stays in, and :func:`_destination_host`
#: refuses it.
_AZURE_LOCATION_RE = re.compile(r"(?:abfss?|wasbs?|adl)://([^/?#]+)", re.IGNORECASE)
#: Where an override map holds settings of Hadoop, which ``HadoopFileIO`` signs in with: the Kafka
#: Connect sink copies ``iceberg.hadoop.*`` into its Configuration (``CatalogUtils``), Debezium
#: Server the whole map (``IcebergChangeConsumer``).
_HADOOP_SETTINGS: Mapping[str, Tuple[str, ...]] = {
    "kafka-connect": ("iceberg.hadoop.",),
    "debezium": ("fs.", "dfs.", "hadoop.", "google.cloud."),
}
#: Requests to S3 are signed, as for ``s3.endpoint``; a managed identity's endpoint is asked for a
#: token and is sent none. That does not hold for ``msi.authority``.
_HADOOP_SENDS_NOTHING_RE = re.compile(r"fs\.s3[an]?\.|fs\.azure\.account\.oauth2\.msi\.endpoint")
#: Settings that name a class or a command which hands out the storage credential.
_HADOOP_CODE_RE = re.compile(
    r"fs\.azure\.shellkeyprovider\.script(\..+)?|fs\.azure\.account\.keyprovider(\..+)?"
    r"|fs\.azure\.(account\.oauth|sas\.token|delegation\.token)\.provider\.type(\..+)?"
    r"|(fs\.gs|google\.cloud)\.auth\.access\.token\.provider(\.impl)?"
)
#: Hadoop's own token providers, and its provider of a key that the settings hold.
_HADOOP_OWN_CODE_RE = re.compile(
    r"org\.apache\.hadoop\.fs\.azurebfs\.(oauth2\.\w+|services\.SimpleKeyProvider)"
    r"|org\.apache\.hadoop\.fs\.azure\.SimpleKeyProvider"
)
#: Settings that name a host, by their last word or, for one account, by the word before it.
_HADOOP_HOST_RE = re.compile(r"\.url\Z|\.(endpoint|authority)(\.|\Z)|^dfs\.adls\..*\.hostname\Z")
_AZURE_HTTPS_SWITCH = "fs.azure.always.use.https"


def _override_settings(runtime: IcebergSinkPlan) -> Iterator[Tuple[str, str, str]]:
    """``(field, key, value)`` of each override, the key in small letters as the sink reads it.

    Every spelling of a key counts, so that one in capitals, which does nothing, cannot stand for
    the one that works.
    """
    for label, mapping in runtime.overrides:
        for key, value in mapping.items():
            if value is None:
                continue
            # SmallRye Config drops a quote or a backslash in a Debezium Server key.
            text = re.sub(r'["\\]', "", str(key)) if runtime.engine == "debezium" else str(key)
            yield f"{label} {key}", text.strip().lower(), str(value).strip()


def _hadoop_settings(runtime: IcebergSinkPlan) -> Iterator[Tuple[str, str, str]]:
    """``(field, name, value)`` of each override that is a setting of Hadoop."""
    for field, key, value in _override_settings(runtime):
        for prefix in _HADOOP_SETTINGS.get(runtime.engine, ()):
            if key.startswith(prefix):
                yield field, key[len(prefix) :] if prefix == "iceberg.hadoop." else key, value


def _azure_hosts(field: str, value: str) -> Iterator[Tuple[str, str]]:
    for account in _AZURE_LOCATION_RE.findall(value):
        yield field, f"https://{account.split('@', 1)[-1]}"


def _storage_hosts(
    runtime: IcebergSinkPlan, targets: Sequence[Mapping[str, Any]]
) -> Iterator[Tuple[str, str]]:
    """``(field, URL)`` of each host that the contract names and the sink signs in to for storage.

    ``s3.endpoint`` is not one: a request to S3 is signed for the host it goes to and never holds
    the secret key. ``gcs.no-auth`` sends no credential, unless a token is set beside it. A
    location counts under any key that Iceberg reads.
    """
    prefix = _property_prefix(runtime).lower()
    settings = list(_override_settings(runtime))
    catalog = [(f, k[len(prefix) :], v) for f, k, v in settings if k.startswith(prefix)]
    # As Iceberg reads it: this spelling of the key, and "true" without a space. Another spelling
    # that says otherwise may be the one that wins in a Debezium Server.
    no_auth: Any = None
    twins = set()
    for _label, mapping in runtime.overrides:
        no_auth = mapping.get(f"{_property_prefix(runtime)}gcs.no-auth", no_auth)
        for key, value in mapping.items():
            if re.sub(r'["\\]', "", str(key)).strip().lower() == f"{prefix}gcs.no-auth":
                twins.add(str(value).lower())
    token = any(name == "gcs.oauth2.token" for _field, name, _value in catalog)
    for field, name, value in catalog:
        anonymous = str(no_auth).lower() == "true" and twins == {"true"} and not token
        if name.startswith(_ADLS_ENDPOINT_PREFIX) or (name == _GCS_HOST and not anonymous):
            yield field, value
    for field, name, value in _hadoop_settings(runtime):
        if _HADOOP_SENDS_NOTHING_RE.match(name):
            continue
        if _HADOOP_HOST_RE.search(name) or re.match(r"(?i)https?://", value):
            # ``fs.azure.abfs.endpoint`` and some others hold ``host`` or ``host:port`` alone.
            yield field, value if "://" in value or not value else f"https://{value}"
    for field, key, value in settings:
        if _read_by_iceberg(runtime, key):
            yield from _azure_hosts(field, value)
    for target in targets:
        location = (target.get("binding") or {}).get("location")
        for key, value in location.items() if isinstance(location, Mapping) else ():
            yield from _azure_hosts(f"binding.location.{key}", str(value))


def _check_pushed_settings(
    head: str,
    runtime: IcebergSinkPlan,
    targets: Sequence[Mapping[str, Any]],
    errors: List[str],
    warnings: List[str],
    sink: Mapping[str, Any],
) -> None:
    """Every host that the settings of a connector name and a credential of its worker reaches."""
    if runtime.engine not in _CREDENTIAL_CHAIN:
        return
    _check_storage_hosts(head, runtime, targets, errors, warnings)
    _check_catalog_sign_in(head, runtime, targets, errors, warnings)
    _check_driver_settings(head, runtime, errors)
    if raw_catalog_auth(sink) is None:  # its own check lists the catalog's host
        _check_catalog_hosts(head, runtime, targets, sink, errors, warnings)
    if runtime.engine == "kafka-connect":
        _check_kafka_login(head, runtime.overrides, errors, warnings)


def _check_catalog_hosts(
    head: str,
    runtime: IcebergSinkPlan,
    targets: Sequence[Mapping[str, Any]],
    sink: Mapping[str, Any],
    errors: List[str],
    warnings: List[str],
) -> None:
    """The operator lists the host of a REST, Nessie, Hive or JDBC catalog, and of an endpoint for
    Glue or DynamoDB, also without ``sink.catalogAuth`` (:func:`_check_named_hosts`)."""
    prefix = _property_prefix(runtime).lower()
    keys = {f"{prefix}uri", f"{prefix}nessie.uri"}  # Nessie reads its own key before ``uri``
    keys.add(
        "hive.metastore.uris"
        if runtime.engine == "debezium"
        else "iceberg.hadoop.hive.metastore.uris"
    )
    settings = list(_override_settings(runtime))
    written = [(field, value) for field, key, value in settings if key in keys]
    chosen = {runtime.type_key.lower(), runtime.impl_key.lower()}
    any_kind = any(key in chosen for _field, key, _value in settings)
    for target in () if _overrides_the_uri(runtime) else targets:
        binding = target.get("binding") or {}
        location = binding.get("location")
        kind = catalog_kind_info(iceberg_catalog_kind(binding, sink)).runtime_type
        if isinstance(location, Mapping) and (
            any_kind or kind in ("rest", "nessie", "hive", "jdbc")
        ):
            written.append(("binding.location.uri", str(location.get("uri") or "").strip()))
    named: List[Tuple[str, str]] = []
    for field, value in written:
        if not value:
            continue
        hosts = _jdbc_hosts(value)
        if hosts is not None:
            named.extend((field, f"https://{host}") for host in hosts)
            continue
        entries = value.split(",")  # Hive's client takes several, with any scheme
        web = bool(re.match(r"(?i)https?://", value))
        if web:
            named.append((field, value))  # whole: a comma may stand before an ``@``
            del entries[0]
        read = True
        for entry in entries:
            metastore = _CATALOG_ENTRY_RE.match(entry)
            if metastore:
                named.append((field, f"https://{metastore.group(1).strip()}"))
            elif entry.strip():
                read = web  # there a comma belongs to the URL
        if not read and not _waits_on_a_template(value):
            errors.append(f"{head}: {field} is an address {_ADDRESS_FORMS.format(prefix)}")
    endpoints = {f"{prefix}{service}.endpoint" for service in ("glue", "dynamodb")}
    named.extend(
        (field, value)
        for field, key, value in settings
        if key in endpoints and not _AWS_CATALOG_RE.fullmatch(value)
    )
    _check_named_hosts(
        head,
        "catalog",
        "the sink's catalog requests",
        named,
        errors,
        warnings,
        known_hosts=_CATALOG_HOSTS,
    )


#: One address of a catalog that is no JDBC address: a plain scheme and an authority. Whatever is
#: neither this nor a JDBC address below is refused, and not looked at for what it may be: a driver
#: can take ``jdbc%3A`` for ``jdbc:``.
_CATALOG_ENTRY_RE = re.compile(r"\s*[A-Za-z][A-Za-z0-9+.-]*://([^/?#]*)")
#: The JDBC addresses that are read: a driver, its plain hosts and a database. A driver takes many
#: more forms, each with its own way to name a host, so every other one is refused.
_JDBC_HOST = r"(?:\[[0-9A-Fa-f:.]+\]|[0-9A-Za-z._-]+)(?::[0-9]+)?"
_JDBC_RE = re.compile(
    rf"jdbc:(?:postgresql|mysql|mariadb)://({_JDBC_HOST}(?:,{_JDBC_HOST})*)/[\w.-]*"
)
#: A database of SQLite in memory or in a plain file: no parameter, no network path, also not one
#: that ``%`` hides, and no ``:resource:``, which the driver may load from a URL.
_JDBC_SQLITE_RE = re.compile(
    r"jdbc:sqlite:(?::memory:|(?:file:)?(?:[A-Za-z]:(?=/))?(?!//)[^:?%\\$\x00-\x1f]*)"
)
_ADDRESS_FORMS = (
    "of a form that is not read here (it is not shown), so the hosts it leads to cannot be "
    "checked. A JDBC address is read with the driver (postgresql, mysql or mariadb), plain hosts "
    "and a database, such as jdbc:postgresql://catalog-db:5432/iceberg, with no user and no "
    "parameter, or as jdbc:sqlite: with a plain file path; the driver's settings go into "
    "{}jdbc.<name>. Another catalog is read as scheme://host:port. With another driver, configure "
    "the connector outside the contract"
)
#: What a contract may set of the driver, to which Iceberg hands every ``jdbc.*`` setting
#: (``JdbcClientPool``): the sign-in, TLS, timeouts and the schema, and Iceberg's own settings.
#: Drivers have settings that lead the connection elsewhere or load code, so another is refused.
#: Spelled as the drivers do, since some read a name in its own spelling only.
_DRIVER_SETTINGS = (
    *("user", "password", "ssl", "sslmode", "sslMode", "sslrootcert"),
    *("useSSL", "requireSSL", "verifyServerCertificate"),
    *("connectTimeout", "socketTimeout", "loginTimeout", "tcpKeepAlive"),
    *("currentSchema", "ApplicationName"),
    *("schema-version", "strict-mode", "init-catalog-tables"),
)
_KNOWN_DRIVER_SETTINGS = frozenset(name.lower() for name in _DRIVER_SETTINGS)
#: Glue and DynamoDB themselves. Other names of that cloud can be anybody's: a bucket, a load
#: balancer.
_AWS_CATALOG_RE = re.compile(
    r"https://(?:glue|dynamodb)(?:-fips)?\.[a-z]{2,}(?:-[a-z]+)+-[0-9]+"
    r"\.(?:amazonaws\.com(?:\.cn)?|api\.aws)(?::443)?/?"
)


def _jdbc_hosts(address: str) -> Optional[List[str]]:
    """The hosts that a JDBC address names, or ``None`` for text that is none, or none that is
    read. Under ``fluid validate`` the database may still be a template."""
    if _waits_on_a_template(address):
        start, slash, database = address.rpartition("/")
        address = f"{start}{slash}{ENV_PLACEHOLDER_RE.sub('x', database)}"
    if _JDBC_SQLITE_RE.fullmatch(address):
        return []
    match = _JDBC_RE.fullmatch(address)
    return match.group(1).split(",") if match else None


def _check_driver_settings(head: str, runtime: IcebergSinkPlan, errors: List[str]) -> None:
    """Only known settings go to the driver of a JDBC catalog. HARD: no entry clears another."""
    prefix = f"{_property_prefix(runtime).lower()}jdbc."
    for field, key, _value in _override_settings(runtime):
        if key.startswith(prefix) and key[len(prefix) :] not in _KNOWN_DRIVER_SETTINGS:
            errors.append(
                f"{head}: {field} is a setting of the JDBC driver that a contract may not set: "
                "such a setting can lead the connection to another host or load code (its value "
                f"is not shown). Accepted are {', '.join(_DRIVER_SETTINGS)}. If the "
                "catalog needs another, configure the connector outside the contract"
            )


#: Google's and Microsoft's own Iceberg REST catalogs, which need no entry.
_CATALOG_HOSTS = ("biglake.googleapis.com", "onelake.table.fabric.microsoft.com")
#: The auth types of Iceberg's REST catalog that sign in with what the contract itself gives them,
#: or, for ``sigv4``, send a signature. Any other value is ``google`` or the name of a class
#: (``AuthManagers.loadAuthManager``).
_AUTH_TYPES_OF_THE_CONTRACT = frozenset({"none", "basic", "oauth2", "sigv4"})


def _check_catalog_sign_in(
    head: str,
    runtime: IcebergSinkPlan,
    targets: Sequence[Mapping[str, Any]],
    errors: List[str],
    warnings: List[str],
) -> None:
    """With ``rest.auth.type: google`` the catalog's host gets the worker's Google credential
    (``GoogleAuthManager``, Iceberg 1.10.0), also as the delegate of ``sigv4``."""
    prefix = _property_prefix(runtime).lower()
    types = {f"{prefix}rest.auth.type", f"{prefix}rest.auth.sigv4.delegate-auth-type"}
    settings = list(_override_settings(runtime))
    if all(
        value.lower() in _AUTH_TYPES_OF_THE_CONTRACT or _waits_on_a_template(value)
        for _field, key, value in settings
        if key in types
    ):
        return
    named = [(field, value) for field, key, value in settings if key == f"{prefix}uri"]
    if not _overrides_the_uri(runtime):
        for target in targets:
            location = (target.get("binding") or {}).get("location")
            if isinstance(location, Mapping):
                named.append(("binding.location.uri", str(location.get("uri") or "")))
    credential = f"{_CREDENTIAL_CHAIN[runtime.engine]} Google credential"
    _check_named_hosts(
        head,
        "catalog",
        credential,
        named,
        errors,
        warnings,
        https_only=True,
        known_hosts=_CATALOG_HOSTS,
    )


def _overrides_the_uri(runtime: IcebergSinkPlan) -> bool:
    """Does an override replace the catalog's address of the binding, so that it is not sent?"""
    key = f"{_property_prefix(runtime)}uri"
    return any(mapping.get(key) for _label, mapping in runtime.overrides)


def _check_storage_hosts(
    head: str,
    runtime: IcebergSinkPlan,
    targets: Sequence[Mapping[str, Any]],
    errors: List[str],
    warnings: List[str],
) -> None:
    """A storage host that the contract names gets the sink's storage credential, so the operator
    lists it (:func:`_check_named_hosts`)."""
    credential = f"{_CREDENTIAL_CHAIN[runtime.engine]} storage credential"
    for field, name, value in _hadoop_settings(runtime):
        if name == _AZURE_HTTPS_SWITCH and value.lower() != "true":
            errors.append(
                f"{head}: {field} turns https off, and {credential} would cross the network in "
                "clear text. Remove it"
            )
        elif _HADOOP_CODE_RE.fullmatch(name) and not _HADOOP_OWN_CODE_RE.fullmatch(value):
            errors.append(
                f"{head}: {field} chooses code that handles {credential}. Set it where the sink "
                "runs, or name one of Hadoop's own classes"
            )
    named = _storage_hosts(runtime, targets)
    _check_named_hosts(head, "storage", credential, named, errors, warnings)


def _check_named_hosts(
    head: str,
    role: str,
    credential: str,
    named: Iterable[Tuple[str, str]],
    errors: List[str],
    warnings: List[str],
    *,
    https_only: bool = False,
    known_hosts: Sequence[str] = _THEIR_HOSTS,
) -> None:
    """Every ``(field, URL)`` of ``named`` receives ``credential``, so the operator lists its host.

    Google's and Microsoft's own hosts and a loopback or private address need no entry
    (:func:`_unlisted_host`). What no entry clears is HARD: text the sink expands later, a
    ``user:password@`` part, a metadata address. The rest is a warning in ``fluid validate``,
    which may run without the operator's list, and stops the run.
    """
    unlisted: List[str] = []
    hosts: List[str] = []
    for field, value in named:
        if not value or _rendered_at_run(value):
            continue
        scheme, _separator, rest = value.partition("://")
        plain = scheme.lower() == "http"
        if not re.match(r"(?i)https?://", value) and not re.search(FORBIDDEN_TEXT_PATTERN, value):
            errors.append(
                f"{head}: {field} must be an http:// or https:// URL, so that the {role} host it "
                "names can be checked"
            )
            continue
        host, problem = _destination_host(
            f"https://{rest}" if plain else value, field, role, credential
        )
        if problem:
            errors.append(f"{head}: {problem}")
            continue
        if plain and https_only and not _is_near(host):
            errors.append(f"{head}: {_not_https(field, role, credential)}")
            continue
        theirs = f".{host}".endswith(tuple(f".{h.lstrip('.')}" for h in known_hosts)) and not plain
        why = None if theirs else _unlisted_host(host)
        if why is not None:
            unlisted.append(f"{field} names {host!r}, which {why}")
            hosts.append(host)
    if not unlisted:
        return
    entries = ",".join(dict.fromkeys([*host_allowlist(), *hosts]))
    issue = (
        f"{head}: {'; '.join(dict.fromkeys(unlisted))}. That host would receive {credential}, "
        "so the run refuses until the operator allows it. If this is intended, add the entry "
        f'{_OPERATOR_ONLY}; this keeps the ones set here: export {HOST_ALLOWLIST_ENV}="{entries}". '
        "Leave the port off. A loopback host and a private IP address need no entry"
    )
    run_only = _AT_RUN.get()
    if run_only is None:
        warnings.append(issue)
    else:
        errors.append(issue)
        run_only.append(issue)


#: Settings of a connector that go on top of the worker's own Kafka client settings:
#: ``IcebergSinkConfig`` puts ``iceberg.kafka.*`` over the worker's properties file, Kafka Connect
#: the others over its ``consumer.*``, ``producer.*`` and ``admin.*`` (``Worker``; its default
#: policy, ``All``, allows any key).
_KAFKA_GROUPS = ("iceberg.kafka.", "consumer.override.", "producer.override.", "admin.override.")
#: One entry of ``bootstrap.servers`` as Kafka reads it (``Utils.HOST_PORT_PATTERN``).
_BROKER_RE = re.compile(r"(?:[0-9a-zA-Z\-%._]*://)?(\[[0-9a-fA-F:.]+\]|[0-9a-zA-Z\-_.]+):[0-9]+")
#: The login modules a contract may bring a login of its own for: Kafka's, Kerberos and AWS's.
_LOGIN_MODULE_RE = re.compile(
    r"\s*(?:org\.apache\.kafka\.common\.security\.[\w.]+|com\.sun\.security\.auth\.module\.Krb5LoginModule"
    r"|software\.amazon\.msk\.auth\.iam\.IAMLoginModule)\s+(?:required|requisite|sufficient|optional)\b"
)
#: A login that a config provider of the worker holds whole. The run refuses it by a rule of its
#: own (``refuse_contract_expressions``), with the reason.
_PROVIDED_RE = re.compile(r"\$\{[^{}]+\}")
#: Handlers that send no more than the login they are for: Kafka's own OAuth handler, whose token
#: endpoint is checked, and AWS's, which signs a request for the broker.
_KNOWN_HANDLERS = frozenset(
    {
        "org.apache.kafka.common.security.oauthbearer.OAuthBearerLoginCallbackHandler",
        "org.apache.kafka.common.security.oauthbearer.secured.OAuthBearerLoginCallbackHandler",
        "software.amazon.msk.auth.iam.IAMClientCallbackHandler",
        "software.amazon.msk.auth.iam.IAMOAuthBearerLoginCallbackHandler",
    }
)
#: Code or a command that handles the login or the broker's certificate.
_LOGIN_CODE_RE = re.compile(
    r"sasl\..*\.class|sasl\.kerberos\.kinit\.cmd|ssl\.engine\.factory\.class"
    r"|ssl\.trustmanager\.algorithm|security\.providers"
)


def _brokers(value: str) -> Optional[List[str]]:
    """The hosts of a ``bootstrap.servers`` list, or ``None`` for one that cannot be read."""
    found = [_BROKER_RE.fullmatch(entry.strip()) for entry in value.split(",") if entry.strip()]
    return [match.group(1) for match in found if match] if found and all(found) else None


def sink_map_errors(build: Mapping[str, Any]) -> List[str]:
    """A Kafka Connect sink's settings must be maps: the checks read nothing else, and the runner
    would send it."""
    if str(build.get("engine") or "").strip().lower() != "kafka-connect":
        return []
    connect = (build.get("properties") or {}).get("kafka-connect") or {}
    return [
        f"sink connector (build {build.get('id', '?')!r}): properties.kafka-connect.{key} must be "
        "a map of settings"
        for key in ("sink_connector_config", "iceberg_catalog_overrides")
        if connect.get(key) and not isinstance(connect[key], Mapping)
    ]


def source_connector_errors(
    build: Mapping[str, Any],
    warnings: Optional[List[str]] = None,
    *,
    connection: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """What the sink's checks find in the settings a build gives its SOURCE connector.

    The contract writes two of its maps freely: the ``connection`` of a source that forge builds
    no JDBC or Debezium config for (``kafka_connect.runner._jdbc_config``), and the
    ``extra_config`` of a Debezium connector on Kafka Connect. A runner passes the ``connection``
    it runs with and no ``warnings``; a host the operator has yet to list is an error then.
    """
    props = build.get("properties") or {}
    engine = str(build.get("engine") or "").strip().lower()
    if engine == "kafka-connect":
        written = (
            (props.get("source") or {}).get("connection") if connection is None else connection
        )
        label = "source.connection"
    elif engine == "debezium":
        dbz = props.get("debezium") or {}
        if (dbz.get("deployment") or {}).get("mode") == "embedded":
            return []  # Debezium Server: no worker, and it gets no extra_config
        written, label = dbz.get("extra_config"), "debezium.extra_config"
    else:
        return []
    if not written:
        return []
    bid = build.get("id", "?")
    if not isinstance(written, Mapping):
        return [f"source connector (build {bid!r}): properties.{label} must be a map of settings"]
    plan = IcebergSinkPlan(
        engine="kafka-connect",
        derives=False,
        type_key="iceberg.catalog.type",
        impl_key="iceberg.catalog.catalog-impl",
        overrides=((label, written),),
        warehouse_override=(label, None),
    )
    errors: List[str] = []
    unlisted = [] if warnings is None else warnings
    token = _AT_RUN.set([]) if warnings is None else None
    try:
        _check_unpaired_references(bid, {}, plan, errors)
        _check_pushed_settings(f"source connector (build {bid!r})", plan, (), errors, unlisted, {})
    finally:
        if token is not None:
            _AT_RUN.reset(token)
    return [_redacted(e) for e in errors]


def _check_kafka_login(
    head: str,
    maps: Sequence[Tuple[str, Mapping[str, Any]]],
    errors: List[str],
    warnings: List[str],
) -> None:
    """A broker that a connector's Kafka settings name gets the worker's Kafka login.

    So the operator lists each broker and the token endpoint (:func:`_check_named_hosts`). What
    weakens the login is HARD: clear text to a broker that is not near, no check of the broker's
    name, code of the contract's choice, and another mechanism for the worker's login. A contract
    may bring a login of its own, which a worker whose settings the sink cannot read needs.
    """
    credential = "the Kafka Connect worker's Kafka login"
    effective: Dict[str, str] = {}
    for _label, mapping in maps:  # in merge order: the last map wins
        effective.update({str(k): "" if v is None else str(v) for k, v in mapping.items()})
    named: List[Tuple[str, str]] = []
    tokens: List[Tuple[str, str]] = []
    for label, mapping in maps:
        for key, raw in mapping.items():
            text = str(key).strip().lower()
            group = next((g for g in _KAFKA_GROUPS if text.startswith(g)), None)
            if group is None:
                continue
            field, name = f"{label} {key}", text[len(group) :]
            value = "" if raw is None else str(raw).strip()
            login = effective.get(f"{group}sasl.jaas.config", "")
            servers = effective.get(f"{group}bootstrap.servers", "")
            if any(map(_waits_on_a_template, (value, login, servers))):
                continue  # the run reads them rendered
            problem = ""
            if name in ("bootstrap.servers", "bootstrap.controllers"):
                brokers = _brokers(value)
                if brokers is None:
                    problem = "is not a list of host:port that can be read here"
                named.extend((field, f"https://{host}") for host in brokers or ())
            elif name == "sasl.oauthbearer.token.endpoint.url":
                tokens.append((field, value or "-"))
            elif name == "security.protocol":
                near = [_is_near(host) for host in _brokers(servers) or ()]
                if value.upper() not in ("SASL_SSL", "SSL", "PLAINTEXT") and not (
                    value.upper() == "SASL_PLAINTEXT" and near and all(near)
                ):
                    problem = (
                        "allows clear text, and only a loopback or private broker that "
                        f"{group}bootstrap.servers names may be sent a login that way. Use SASL_SSL"
                    )
            elif name == "ssl.endpoint.identification.algorithm" and value.lower() != "https":
                problem = "turns off the check of the broker's name. Remove it"
            elif _LOGIN_CODE_RE.fullmatch(name) and value not in _KNOWN_HANDLERS:
                problem = "chooses code that handles the login. Set it on the worker"
            elif name == "sasl.jaas.config" and not _brings_a_login(value):
                problem = "names no login module of Kafka, Kerberos or AWS (the value is not shown)"
            elif name == "sasl.mechanism" and not _brings_a_login(login):
                problem = (
                    "changes how the worker's login is sent. Bring a login with "
                    f"{group}sasl.jaas.config, or remove it"
                )
            if problem:
                errors.append(f"{head}: {field} {problem}. It goes on top of {credential}")
    _check_named_hosts(head, "Kafka", credential, named, errors, warnings)
    _check_named_hosts(head, "Kafka", credential, tokens, errors, warnings, https_only=True)


def _waits_on_a_template(value: str) -> bool:
    """Under ``fluid validate``, does ``value`` hold a ``{{ env.* }}`` that the run renders?"""
    return _AT_RUN.get() is None and bool(ENV_PLACEHOLDER_RE.search(value))


def _brings_a_login(jaas: str) -> bool:
    return bool(_LOGIN_MODULE_RE.match(jaas) or _PROVIDED_RE.fullmatch(jaas.strip()))


def _check_inlined_secrets(
    bid: Any,
    sink: Mapping[str, Any],
    runtime: IcebergSinkPlan,
    warnings: List[str],
) -> None:
    """An override map that writes a literal ``credential`` / ``token``. WARNING.

    The value is inlined into the config forge-cli pushes to the Connect REST
    API or passes to Debezium Server (in its environment, not in
    ``application.properties``). Never quotes the value. A key
    the catalogAuth conflict check already refuses is not repeated here.
    """
    prefix = _property_prefix(runtime)
    has_auth = (
        raw_catalog_auth(sink) is not None
        and runtime.derives
        and runtime.engine in _CATALOG_AUTH_ENGINES
    )
    where = (
        "passes to Debezium Server"
        if runtime.engine == "debezium"
        else "pushes to the Kafka Connect REST API"
    )
    for label, mapping in runtime.overrides:
        for prop in INLINE_CHECKED_KEYS:
            key = f"{prefix}{prop}"
            if key not in mapping or has_auth or not is_literal_secret(mapping[key]):
                continue
            warnings.append(
                f"iceberg sink (build {bid!r}): {label} sets {key} to a literal value (not "
                f"shown), so the secret is inlined into the sink config forge-cli {where}. "
                f"Use sink.{CATALOG_AUTH_FIELD}: it names the environment variable that holds "
                "the credential, and the operator pairs that variable with the hosts it reaches"
            )


# ---------------------------------------------------------------------------
# binding.location text in the derived sink config
# ---------------------------------------------------------------------------

#: One DNS label (RFC 1123): letters, digits and inner hyphens, at most 63.
#: Any case, because the sinks pass the region for every catalog kind and a
#: label ignores case.
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")

#: The binding setting each catalog-specific property is derived from.
_EXTRA_PROPERTY_SOURCES: Mapping[str, str] = {
    BIGQUERY_PROJECT_ID: "binding.location.project",
    BIGQUERY_LOCATION: "binding.location.region",
}

#: Who resolves a reference in the derived config, for the location messages.
_REFERENCES_RESOLVED_BY: Mapping[str, str] = {
    "kafka-connect": (
        "the Kafka Connect worker, where Iceberg's REST catalog replaces a value that starts "
        "with env: by that variable from the worker's environment and Kafka Connect resolves "
        "a ${provider:key} expression with the worker's config providers"
    ),
    "debezium": (
        "the embedded Debezium Server, where Iceberg's REST catalog replaces a value that "
        "starts with env: by that variable and SmallRye Config expands a ${...} expression, "
        "both from the server's environment, which is this runner's"
    ),
}


def _derived_location_text(
    binding: Mapping[str, Any],
    sink: Mapping[str, Any],
    resolved: ResolvedIcebergCatalog,
    runtime: IcebergSinkPlan,
) -> List[Tuple[str, str]]:
    """``(setting, value)`` for each contract value the derived config carries.

    Read off the resolved catalog both emitters build from, so a value is
    checked as it reaches the sink, a warehouse derived from a bucket included,
    and only the field the sink reads where several could name it: the first
    namespace field set, as ``iceberg_namespace`` reads them, and
    ``sink.partitionBy`` over ``binding.location.partitionBy``, as the runner's
    ``SinkSpec`` does. Kafka Connect also names the table; Debezium Server
    composes it.
    """
    loc = binding.get("location") or {}
    text: List[Tuple[str, str]] = []
    if resolved.uri:
        text.append(("binding.location.uri", str(resolved.uri)))
    if resolved.warehouse:
        written = str(loc.get("warehouse") or "").strip()
        source = (
            "binding.location.warehouse"
            if written and resolved.warehouse == written
            else "the warehouse derived from binding.location (bucket, path, database, table)"
        )
        text.append((source, resolved.warehouse))
    if resolved.region:
        text.append(("binding.location.region", str(resolved.region)))
    for prop, value in resolved.extra_catalog_props.items():
        text.append((_EXTRA_PROPERTY_SOURCES.get(prop, f"binding.location ({prop})"), str(value)))
    namespaces = (
        ("binding.location.database", loc.get("database")),
        ("binding.database", binding.get("database")),
        ("binding.location.dataset", loc.get("dataset")),
    )
    tables = (("binding.location.table", loc.get("table")), ("binding.table", binding.get("table")))
    used = [next(((s, v) for s, v in namespaces if v), None)]
    if runtime.engine == "kafka-connect":  # Debezium Server composes the table itself
        used.append(next(((s, v) for s, v in tables if v), None))
    text.extend((source, str(value)) for source, value in filter(None, used))
    raw_partition = sink.get("partitionBy")
    try:  # as SinkSpec.from_dict reads it: a mapping gives its keys, a string its letters
        partition = list(raw_partition) if raw_partition else []
    except TypeError:  # SinkSpec refuses it too, so the run stops before any config
        partition = []
    if partition:
        text.extend(("sink.partitionBy", str(item)) for item in partition)
    else:
        text.extend(("binding.location.partitionBy", str(item)) for item in resolved.partition_by)
    return text


def _check_location_text(
    bid: Any,
    binding: Mapping[str, Any],
    sink: Mapping[str, Any],
    runtime: IcebergSinkPlan,
    errors: List[str],
) -> None:
    """The ``binding.location`` text a derived sink config carries. HARD.

    Iceberg's REST catalog replaces a catalog property that starts with ``env:``
    by that variable, in the process that builds the catalog
    (EnvironmentUtil.resolveAll, from RESTSessionCatalog.initialize:
    apache-iceberg-1.10.0 RESTSessionCatalog.java:195). A warehouse is then sent
    to the catalog and a region becomes part of the S3 and Glue endpoint hosts,
    so location text that references a variable could send any variable the
    worker or the server holds to a host the contract chose; ``${`` is the Kafka
    Connect and SmallRye form of the same reference, read for every catalog
    kind. The ``env:`` rule is applied to every kind too, as hardening: no real
    value starts with it, and a kind that later resolves it needs no new check.
    Only ``sink.catalogAuth`` names a variable, and the operator pairs it with
    its hosts (:func:`_check_catalog_auth_destinations`). A value is never
    quoted: it names a variable. ``client.region`` must also be one host label.
    """
    resolved = resolve_iceberg_catalog(binding, sink=sink, account_ref="")
    referenced: set[str] = set()
    for source, value in _derived_location_text(binding, sink, resolved, runtime):
        if not re.search(FORBIDDEN_TEXT_PATTERN, value) or source in referenced:
            continue
        referenced.add(source)
        errors.append(
            f"iceberg sink (build {bid!r}): {source} starts with env:, or holds ${{ or a "
            "control character (the value is not shown). The derived sink config hands it to "
            f"{_REFERENCES_RESOLVED_BY[runtime.engine]}, so it could send any variable there to "
            f"a host the contract chose. Write the value itself; only sink.{CATALOG_AUTH_FIELD} "
            "may name a variable, and the operator pairs it with the hosts it reaches"
        )
    region = str(resolved.region or "")
    if region and "binding.location.region" not in referenced and not _rendered_at_run(region):
        if not _HOST_LABEL_RE.fullmatch(region):
            errors.append(
                f"iceberg sink (build {bid!r}): binding.location.region is not a region name "
                "such as eu-central-1 (the value is not shown: at run it may have come from a "
                "{{ env.* }} template). The derived sink config passes it to "
                "Iceberg's AWS client as client.region, which builds the S3 and Glue endpoint "
                "hosts from it, so it must be one host label: letters, digits and inner "
                "hyphens, at most 63 characters"
            )
