# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dlt acquisition runner.

dlt (data load tool) is a Python library for building ingestion pipelines.
This runner supports two source resolution modes:

  - **Verified source**: ``properties.source.kind`` matches a built-in dlt
    source (``filesystem``, ``sql_database``, ``rest_api``, etc.). The runner
    constructs the source via dlt's verified-source factories.
  - **Custom source**: ``properties.dlt.source_module`` points at a user
    Python module (relative to the contract dir) that exports a function
    decorated with ``@dlt.source`` or returns a dlt resource. The module is
    sandboxed via ``_path_safety`` and loaded under a restricted spec.

The runner satisfies the ``api.runner.Runner`` Protocol. Default
destination is DuckDB (zero-infra); ``properties.dlt.destination`` may
override to ``filesystem``, ``snowflake``, ``bigquery``, etc., when the
matching dlt extra is installed.
"""

from __future__ import annotations

import glob
import importlib
import importlib.util
import logging
import os
import re
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from typing import (
    Any,
    ClassVar,
    ContextManager,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from urllib.parse import urlsplit

from fluid_build.api.runner import (
    RunContext,
    RunnerCapability,
    RunPlan,
    RunResult,
    RunState,
    StreamResult,
)
from fluid_build.api.schema import SchemaFingerprint
from fluid_build.iac.provider_match import is_cloud
from fluid_build.util.location_scheme import url_scheme

from .._acquisition_common import (
    landed_exposes,
    utc_now_iso,
    write_run_record_and_finalize,
)
from .._landing_place import (
    first_elsewhere,
    google_region,
    in_two_google_places,
    landing_note,
    lands_elsewhere,
    local_path,
)
from .._path_safety import confine_to_workspace
from .._source_format import (
    check_files,
    is_json_document,
    no_row_landed,
    source_file_format,
    warn_options_not_read,
)

LOG = logging.getLogger("fluid.acquire.dlt")


# ── Verified-source dispatch ────────────────────────────────────────────


def _read_json(items: Any, chunksize: int = 500) -> Iterator[Any]:
    """The rows of JSON files. dlt's ``read_jsonl`` reads lines: it takes a list for one row, and
    fails on a document over several lines. So a file that is one document is read whole: the
    items of a list are the rows, an object is one row. Every other file is read line by line, as
    ``read_jsonl`` does."""
    from dlt.common import json

    for item in items:
        rows = None
        with item.open() as f:
            first = next((line for line in f if line.strip()), b"")
            first = first.removeprefix(b"\xef\xbb\xbf").lstrip()
            if first.startswith((b"[", b"{")):
                try:
                    rows = json.loadb(first)
                    if isinstance(rows, dict) or any(line.strip() for line in f):
                        rows = None  # its first line is a document of its own: JSON lines
                except ValueError:  # the document goes on after its first line
                    rows = json.loadb(first + f.read())
                    rows = [rows] if isinstance(rows, dict) else rows
        if rows is not None:
            for start in range(0, len(rows), chunksize):
                yield rows[start : start + chunksize]
            continue
        with item.open() as f:
            while lines := list(islice(f, chunksize)):
                yield [json.loadb(line) for line in lines]


def _gzip(item: Any) -> Any:
    """``item``, a file dlt found, marked as compressed."""
    item["encoding"] = "gzip"
    return item


def _make_filesystem_source(connection: Dict[str, Any], reader: Dict[str, Any]) -> Any:
    """Build a dlt filesystem source from connection + reader spec."""
    from dlt.sources.filesystem import filesystem, read_csv

    uri = connection.get("uri")
    if uri is None:
        raise ValueError("filesystem source requires connection.uri")
    declared = (reader or {}).get("format")
    refused, warnings = check_files(declared, connection.get("format"), [uri])
    if refused:
        raise ValueError(refused)
    for warning in warnings:
        LOG.warning("dlt.source.format %s", warning)
    fmt = source_file_format(declared, uri)
    fs = filesystem(bucket_url=os.path.dirname(uri), file_glob=os.path.basename(uri))
    if uri.lower().endswith(".gz") and not uri.endswith(".gz"):
        fs.add_map(_gzip)  # dlt knows the ending in small letters only
    if fmt == "csv":
        return fs | read_csv()
    if fmt == "parquet":
        from dlt.sources.filesystem import read_parquet

        return fs | read_parquet()
    if fmt in ("json", "ndjson"):
        if is_json_document(declared, uri):
            import dlt

            # The name of read_jsonl's resource, which is the name of the table.
            return fs | dlt.transformer(name="_read_jsonl")(_read_json)
        from dlt.sources.filesystem import read_jsonl

        return fs | read_jsonl()
    raise ValueError(f"dlt filesystem: unsupported format '{fmt}'")


def _rows_loaded(pipeline: Any) -> Optional[int]:
    """The rows dlt counted in the last load: its own tables and child tables (``__``) are left
    out. None where the number cannot be read."""
    try:
        counts = pipeline.last_trace.last_normalize_info.row_counts
        return sum(
            int(rows)
            for table, rows in counts.items()
            if not table.startswith("_dlt") and "__" not in table
        )
    except Exception:  # noqa: BLE001 - without the number, nothing is said
        return None


def _warn_no_row_landed(uri: str, contract_dir: Path, mode: str) -> None:
    """Warn that no row of the file at ``uri`` landed, unless it is empty. Only for a
    full_refresh: of another mode this runner cannot tell that it had anything new to read."""
    if mode != "full_refresh":
        return
    size = None
    if not url_scheme(uri):
        found = glob.glob(os.path.join(contract_dir, uri))
        if found:
            size = sum(os.path.getsize(path) for path in found if os.path.isfile(path))
    if size != 0:
        LOG.warning("dlt.source.no_row_landed %s", no_row_landed(uri, size))


#: A SQLAlchemy dialect name with an optional driver (``postgresql+psycopg``):
#: the only drivername ``make_url`` reads back as a drivername and nothing more.
_DRIVERNAME = re.compile(r"[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)?")


def _require_same_url(url: Any, rendered: str) -> None:
    """Raise ``ValueError`` unless ``rendered`` parses back to exactly ``url``.

    ``render_as_string`` quotes the user name and the password but neither the
    host nor the database, and dlt parses the string again with ``make_url``,
    whose query part SQLAlchemy's dialects pass to the driver (a ``host`` there
    replaces the URL's own). So a field holding URL syntax would move the
    connection. Superset judges a database URL after parsing it with
    ``make_url`` the same way. A password without a user name is left out of
    the string, as before. The message never holds a value.
    """
    from sqlalchemy.engine import make_url

    try:
        parsed = make_url(rendered)
    except Exception:  # noqa: BLE001 — sqlalchemy.exc.ArgumentError and friends
        parsed = None
    # A YAML number is rendered as its text, and an empty host as no host.
    password = str(url.password) if url.username is not None and url.password is not None else None
    no_query: Dict[str, Any] = {}
    expected = (
        url.drivername,
        url.username,
        password,
        url.host or None,
        url.port,
        url.database,
        no_query,
    )
    if (
        parsed is None
        or (
            parsed.drivername,
            parsed.username,
            parsed.password,
            parsed.host or None,
            parsed.port,
            parsed.database,
            dict(parsed.query),
        )
        != expected
    ):
        raise ValueError(
            "sql_database connection: the host, database or drivername holds URL syntax "
            "(such as '?', '/' or '@') that would change where the connection URL points; "
            "write each as a plain name."
        )


def _make_sql_database_source(connection: Dict[str, Any], streams: List[str]) -> Any:
    """Build a dlt sql_database source for Postgres/MySQL/SQLite/etc.

    The ``sql_database`` source ships under dlt's ``[sql_database]`` extra
    (which transitively requires SQLAlchemy + the right dialect). When the
    extra is missing we surface the typed catalog's ``MissingExtraError``
    so the user gets a five-field Panel pointing at the precise install
    command, instead of dlt's raw ``MissingDependencyException`` text.

    Container-runtime loopback override fires here so dlt's
    SQLAlchemy URL is built with ``host.docker.internal`` (or whatever
    ``FLUID_RUNNER_HOST_OVERRIDE`` is set to) when the contract author
    wrote ``host: localhost`` and FLUID is running inside a container
    whose localhost differs from the operator's. Mutates the input
    dict in place — same pattern the airbyte / meltano source adapters
    use. Defensive: it's a no-op when the env var isn't set or the
    host isn't a loopback address.
    """

    try:
        from dlt.sources.sql_database import sql_database
        from sqlalchemy.engine.url import URL
    except Exception as exc:  # noqa: BLE001 — dlt + sqlalchemy import paths
        from fluid_build._errors import MissingExtraError

        raise MissingExtraError.for_extra(
            extra="dlt[sql_database]",
            install_hint=(
                "pip install 'dlt[sql_database]' (and the matching dialect, "
                "e.g. psycopg or pymysql, if not already installed)"
            ),
        ) from exc

    # NOTE: do NOT apply ``apply_loopback_host_override`` here. dlt runs
    # in-process (the dlt SQL source talks to Postgres directly from
    # fluid's Python process via SQLAlchemy + psycopg), so the operator's
    # shell-level ``localhost`` is correct. The Airbyte runner DOES need
    # the override because PyAirbyte runs each source as a Docker
    # container with its own loopback. Calling the override here would
    # mistranslate ``host: localhost`` into ``host.docker.internal`` and
    # break host-side dlt runs on macOS where that name is unresolvable.

    # Use SQLAlchemy's URL builder so credentials with URL-special characters
    # (``@``, ``:``, ``/``, ``%``) are safely percent-encoded. Building URLs
    # by f-string concatenation lets a malicious password like ``x@y:z`` shift
    # parsing boundaries — URL.create() escapes correctly.
    host = connection.get("host", "localhost")
    raw_port = connection.get("port") or None
    if raw_port is not None and not str(raw_port).isdigit():
        raise ValueError(f"sql_database port must be numeric, got {raw_port!r}")
    port = int(raw_port) if raw_port is not None else None
    user = connection.get("user") or None
    password = connection.get("password") or None
    database = connection.get("database") or None
    drivername = connection.get("drivername", "postgresql+psycopg")
    if not isinstance(drivername, str) or not _DRIVERNAME.fullmatch(drivername):
        raise ValueError(
            "sql_database drivername must be a SQLAlchemy dialect name with an optional "
            "'+driver', such as postgresql+psycopg."
        )

    url = URL.create(
        drivername=drivername,
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
    )
    # ``URL.render_as_string(hide_password=False)`` produces the percent-encoded
    # connection string dlt's ``ConnectionStringCredentials`` parses; passing the
    # raw ``URL`` object trips dlt's native-value resolver.
    rendered_dsn = url.render_as_string(hide_password=False)
    _require_same_url(url, rendered_dsn)

    # connection.schema / connection.schemas → dlt sql_database(schema=...).
    # dlt's sql_database accepts a single schema (Postgres/MySQL/Oracle
    # convention). When the contract declares multiple schemas we use the
    # first and warn — multi-schema reads need a per-schema source instance.
    from .._acquisition_common import extract_source_schemas

    schemas = extract_source_schemas(connection)
    sql_db_kwargs: Dict[str, Any] = {"credentials": rendered_dsn}
    if schemas:
        sql_db_kwargs["schema"] = schemas[0]
        if len(schemas) > 1:
            LOG.warning(
                "dlt.sql_database accepts a single schema; using %r and ignoring "
                "the rest: %r. Author one acquisition build per schema if you "
                "need multi-schema ingestion.",
                schemas[0],
                schemas[1:],
            )
    src = sql_database(**sql_db_kwargs)
    if streams:
        return src.with_resources(*[s.split(".")[-1] for s in streams])
    return src


def _make_custom_source(module_path: str, contract_dir: Path) -> Any:
    """Load a user Python module and return its dlt source/resource.

    Searches the module for the first attribute that is a dlt source factory
    (``@dlt.source``-decorated function), or a top-level callable named ``source``.

    ``module_path`` is operator-controlled contract input
    (``builds[].properties.dlt.source_module``). Before the module is
    ``exec_module``'d — which runs arbitrary code at import time — the
    resolved path is confined to the contract's workspace via
    :func:`confine_to_workspace`. A path that escapes the workspace
    (``../../../../tmp/evil.py``) or an absolute path raises ``ValueError``
    and is **never** executed. This mirrors the python / dbt runners, which
    treat an out-of-workspace path as fail-closed.
    """
    # Reject absolute paths outright — they can name a file anywhere on the
    # host regardless of the workspace boundary. ``Path("/etc/x").is_absolute()``
    # catches POSIX; ``ntpath`` semantics (drive letters / UNC) are caught by
    # the same check on Windows.
    if Path(module_path).is_absolute():
        raise ValueError(
            f"dlt custom source module path must be relative to the contract "
            f"directory; refusing absolute path: {module_path!r}"
        )

    abs_path = (contract_dir / module_path).resolve()

    # Fail CLOSED: confine the resolved module path to the contract's
    # workspace before any import/exec. ``confine_to_workspace`` returns
    # ``None`` when the path escapes the workspace (after symlink
    # resolution); we refuse to load it.
    confined = confine_to_workspace(
        abs_path, contract_dir, build_id="dlt", kind="source_module", logger=LOG
    )
    if confined is None:
        raise ValueError(
            f"dlt custom source module escapes the contract workspace and "
            f"will not be loaded: {module_path!r}"
        )

    if not abs_path.exists():
        raise FileNotFoundError(f"dlt custom source module not found: {abs_path}")
    spec = importlib.util.spec_from_file_location("_fluid_dlt_source", abs_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"could not load dlt source module: {abs_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_fluid_dlt_source"] = module
    spec.loader.exec_module(module)
    # Look for a function called ``source`` or any function decorated with @dlt.source.
    if hasattr(module, "source") and callable(module.source):
        return module.source()
    for name in dir(module):
        attr = getattr(module, name)
        if callable(attr) and getattr(attr, "_dlt_source", False):
            return attr()
    raise AttributeError(
        f"dlt custom source {module_path}: no `source()` function or @dlt.source decorator found"
    )


# ── Runner ───────────────────────────────────────────────────────────────


@dataclass
class DltRunner:
    """Runner Protocol implementation for the dlt engine."""

    name: ClassVar[str] = "dlt"
    declared_capabilities: ClassVar[FrozenSet[RunnerCapability]] = frozenset(
        {
            RunnerCapability.FULL_REFRESH,
            RunnerCapability.INCREMENTAL_APPEND,
            RunnerCapability.INCREMENTAL_MERGE,
            RunnerCapability.SCHEMA_EVOLUTION,
            RunnerCapability.SCHEMA_DISCOVERY,
            RunnerCapability.AT_LEAST_ONCE,
        }
    )
    declared_modes: ClassVar[FrozenSet[str]] = frozenset({"embedded"})

    def plan(self, ctx: RunContext) -> RunPlan:
        streams = list(ctx.source.streams) or [ctx.source.kind]
        return RunPlan(streams_planned=streams)

    def run(self, ctx: RunContext) -> RunResult:
        from .destinations import undo_bridge_writes

        try:
            return _execute(ctx, self)
        finally:
            undo_bridge_writes()  # a script of a later build can use dlt too

    def replay(self, ctx: RunContext, run_id: str) -> RunResult:
        ctx.run_id = run_id
        return self.run(ctx)

    def fingerprint(self, ctx: RunContext) -> SchemaFingerprint:
        # dlt resolves the actual source schema inside ``pipeline.run`` —
        # introspecting it here would require constructing the source AND
        # making a metadata round-trip to the upstream system. That's too
        # expensive for fingerprint() (which gets called from the schema-
        # evolution gate before any side-effecting work). Instead we surface
        # a placeholder marked ``is_placeholder=True`` so the gate skips the
        # contract-vs-current comparison; drift gets surfaced at run-time by
        # dlt's own schema-discovery hooks once the connector is live.
        return SchemaFingerprint.placeholder(
            list(ctx.source.streams or [ctx.source.kind]),
            engine="dlt",
            captured_at=utc_now_iso(),
        )


def _execute(ctx: RunContext, runner: DltRunner) -> RunResult:
    import dlt

    from ...secrets.errors import SecretPolicyError, SecretRefError
    from .._acquisition_common import (
        begin_acquisition_run,
        own_build_properties,
        resolve_connection_secrets,
    )
    from .._credentials import make_destination
    from .destinations import (
        bigquery_project,
        no_bigquery_project,
        operator_value,
        place_folder,
        set_until_the_next_build,
        undo_bridge_writes,
        use_for_dlt,
        working_folder,
    )

    started_at, t_start = begin_acquisition_run(ctx, runner)

    try:
        dlt_props = own_build_properties(ctx, "dlt").get("dlt") or {}
    except ValueError as exc:
        return _failed_result(ctx, started_at, str(exc), t_start)

    # Bridge FLUID's canonical destination env vars (SNOWFLAKE_*, BIGQUERY_*,
    # …) to dlt's DESTINATION__<NAME>__CREDENTIALS__* convention via the
    # introspector in dlt/destinations.py — that walks dlt's OWN spec to
    # discover the field names rather than hardcoding per-destination
    # factories. binding.platform is the canonical signal of where data
    # is being written.
    exposes = landed_exposes(ctx, "dlt")
    expose = exposes[0] if exposes else {}
    binding = expose.get("binding") or {}
    dest_platform = binding.get("platform")

    # Before anything is copied, resolved or opened.
    refused = _refuse_landing_elsewhere(exposes, dlt_props.get("destination"))
    if refused:
        return _failed_result(ctx, started_at, refused, t_start)

    # Destination: default DuckDB; override via dlt.destination.
    dest_name = dlt_props.get("destination", "duckdb")

    # Resolve {{ env.X }} placeholders in dataset_name / pipeline_name before
    # passing to dlt.pipeline().  An unresolved placeholder (env var absent)
    # must be caught here: dlt's identifier normaliser silently mangles it into
    # a bogus schema name (e.g. ``env_snowflake_stage_schema__``) and writes
    # data there, causing silent data misdirection.  We use
    # ``resolve_env_templates`` (leaves the placeholder intact on miss) rather
    # than the base runner's ``_resolve_env_placeholders`` (replaces with "")
    # so the error message clearly identifies the missing variable name.
    from fluid_build.providers.snowflake.util.config import resolve_env_templates
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    _raw_dataset = dlt_props.get("dataset_name") or "fluid_acquire"
    dataset_name = resolve_env_templates(_raw_dataset)
    if ENV_TEMPLATE_RE.search(dataset_name):
        # Still contains a {{ env.X }} token → env var was absent.
        unresolved = ENV_TEMPLATE_RE.findall(dataset_name)
        raise ValueError(
            f"dlt runner: dataset_name contains unresolved env-template placeholders "
            f"({', '.join(unresolved)}). Set the missing environment variable(s) before "
            f"running the pipeline."
        )

    _raw_pipeline = dlt_props.get("pipeline_name")
    pipeline_name_raw = _raw_pipeline or f"fluid_{ctx.product_id.replace('.', '_')}"
    pipeline_name = resolve_env_templates(pipeline_name_raw)
    if ENV_TEMPLATE_RE.search(pipeline_name):
        unresolved = ENV_TEMPLATE_RE.findall(pipeline_name)
        raise ValueError(
            f"dlt runner: pipeline_name contains unresolved env-template placeholders "
            f"({', '.join(unresolved)}). Set the missing environment variable(s) before "
            f"running the pipeline."
        )

    # The environment before the bridge copies anything into dlt's names: a
    # dlt variable set there is the operator's or the project's, never the
    # bridge's copy of a FLUID one (_project_endpoints_for_destination). An
    # earlier build in this process (fluid apply runs its builds in a loop and
    # goes on after a failed one) left its copies in place, for dlt to read
    # until that build was done; they go back first, so every build starts
    # from the environment as the operator left it.
    undo_bridge_writes()
    environ_before_bridge = dict(os.environ)
    section, destination_kind = _dlt_destination(str(dest_name))
    dlt_root = Path(ctx.workdir) / ".fluid" / "dlt" / ctx.product_id / ctx.build_id
    place = None
    if destination_kind == "bigquery":
        # What the operator gave dlt itself stays. dlt's project of the destination wins over the
        # one of the credentials, which only says who signs in.
        google = next((e["binding"] for e in exposes if is_cloud(e.get("binding"), "gcp")), {})
        own_project = operator_value(section, pipeline_name, "project_id")
        own_region = operator_value(section, pipeline_name, "location")
        project = own_project or bigquery_project(google)
        # Without one dlt reads the bare variable, and makes a dataset in the US without that.
        region = own_region or google_region(google) or os.environ.get("LOCATION", "").strip()
        refused = in_two_google_places(
            exposes, engine="dlt", project=not own_project, region=not own_region
        )
        if project is None:
            refused = no_bigquery_project(str(dest_name))
        else:
            use_for_dlt(section, pipeline_name, "project_id", project)
            place = place_folder(project, region, dataset_name)
        if region:
            use_for_dlt(section, pipeline_name, "location", region)
        if refused:
            return _failed_result(ctx, started_at, refused, t_start)
    if dest_platform:
        make_destination(
            "dlt",
            dest_platform,
            binding=binding,
            contract=ctx.contract,
            product_id=ctx.product_id,
        )

    # Source resolution: custom > kind-based.
    custom_module = dlt_props.get("source_module")
    contract_dir = Path(ctx.workdir)
    try:
        if custom_module:
            source_obj = _make_custom_source(custom_module, contract_dir)
        else:
            warn_options_not_read(ctx, "dlt", LOG)
            kind = ctx.source.kind
            # Resolve secretRef → password (or other credential field) before
            # the connection dict reaches dlt's source factories. Inline literal
            # values in the connection always win over secretRef.
            connection = resolve_connection_secrets(dict(ctx.source.connection.raw))
            if kind == "filesystem":
                reader_dict = {}
                if ctx.source.reader is not None:
                    reader_dict = {
                        "format": ctx.source.reader.format,
                        "options": ctx.source.reader.options,
                    }
                source_obj = _make_filesystem_source(connection, reader_dict)
            elif kind in ("postgres", "mysql", "sqlite", "sql_database"):
                source_obj = _make_sql_database_source(connection, list(ctx.source.streams))
            else:
                raise ValueError(f"dlt runner: unsupported source.kind '{kind}'")
    except (SecretPolicyError, SecretRefError):
        # The contract or the operator's policy must change: the CLI renders the
        # what/why/fix panel. A store failure falls through and fails this build;
        # its message carries the fix.
        raise
    except Exception as exc:  # noqa: BLE001
        LOG.error("dlt.source.build.failed err=%s", exc, exc_info=True)
        return _failed_result(ctx, started_at, str(exc), t_start)

    # Defensive env-namespace cleanup: dlt's Snowflake destination has a
    # ``stage_name`` config field which dlt's configspec resolves from
    # env in this priority: explicit DESTINATION__SNOWFLAKE__STAGE_NAME
    # → namespaced fallbacks → bare ``STAGE_NAME``. Jenkins Pipeline DSL
    # automatically exports ``STAGE_NAME=<the stage groovy name>`` inside
    # any ``stage('foo') { ... }`` block — so a generated Jenkinsfile
    # stage like ``stage('7 - apply')`` ends up overriding dlt's stage
    # name to ``7 - apply``, which produces invalid Snowflake SQL like
    # ``COPY INTO ... FROM @7 - apply/...``. Strip it before invoking
    # dlt so the destination falls back to its default per-table stage.
    # Same threat: GitHub Actions exports ``GITHUB_JOB`` / ``GITHUB_ACTION``
    # which don't currently collide but the principle holds.
    for _shadowed in ("STAGE_NAME",):
        os.environ.pop(_shadowed, None)

    # Resolve the destination using the expose's binding when available.
    # Both ``dest_name=duckdb`` (writes a .duckdb file) and
    # ``dest_name=filesystem`` (writes parquet/csv/json under a
    # bucket_url) honour ``binding.location.path`` so the user's
    # configured output path is the canonical sink. When no binding
    # path is set, fall back to the per-build ``.fluid/dlt/...``
    # workdir so contracts without an explicit binding still produce
    # an inspectable output.
    binding_loc = binding.get("location") or {}
    binding_path = binding_loc.get("path")

    # Default-deny for the project's other dlt settings: _refuse_project_dlt_settings.
    endpoints = (
        []
        if dest_name in ("duckdb", "filesystem")
        else _project_endpoints_for_destination(
            dest_name, pipeline_name, binding, environ_before_bridge
        )
    )
    failed = _refuse_project_dlt_settings(
        ctx, started_at, t_start, dest_name, pipeline_name, pinned=bool(endpoints)
    )
    if failed is not None:
        return failed

    # Pipeline working dir under .fluid/dlt/<product>/<build>/. Its own, put back before the next
    # build: dlt loads what a failed run left in the folder into the destination of the run after
    # it, and leaves that run's own data out.
    data_dir = dlt_root
    if place and not os.environ.get("DLT_DATA_DIR", "").strip():
        data_dir, refused = working_folder(dlt_root, place, pipeline_name)
        if refused:
            return _failed_result(ctx, started_at, refused, t_start)
    dlt_root.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(exist_ok=True)
    set_until_the_next_build("DLT_DATA_DIR", str(data_dir))

    file_path = local_path(binding_path)
    if dest_name == "duckdb":
        if file_path:
            dest_path = Path(file_path)
            if not dest_path.is_absolute():
                dest_path = contract_dir / dest_path
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            # ``binding.location.path`` may name a parquet / csv / json file
            # because the contract describes the LOGICAL output. duckdb
            # destinations need a .duckdb file, so swap the suffix.
            if dest_path.suffix and dest_path.suffix != ".duckdb":
                dest_path = dest_path.with_suffix(".duckdb")
            destination = dlt.destinations.duckdb(str(dest_path))
        else:
            destination = dlt.destinations.duckdb(str(dlt_root / "pipeline.duckdb"))
    elif dest_name == "filesystem":
        from dlt.destinations import filesystem as fs_dest

        if file_path:
            # Filesystem destinations route the output under the binding
            # location's parent dir. dlt creates per-table sub-dirs
            # underneath. When the path is a file (e.g. ``./out/c.parquet``)
            # we use the parent so dlt's table-name convention takes
            # over: ``./out/<dataset>/<table>/*.parquet``.
            out_dir = Path(file_path)
            if not out_dir.is_absolute():
                out_dir = contract_dir / out_dir
            if out_dir.suffix:  # path looks like a file, use the parent
                out_dir = out_dir.parent
            out_dir.mkdir(parents=True, exist_ok=True)
            destination = fs_dest(bucket_url=str(out_dir))
        else:
            out_dir = dlt_root / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            destination = fs_dest(bucket_url=str(out_dir))
    else:
        if endpoints:
            try:
                destination = _destination_with_project_credentials(
                    dest_name, binding, pipeline_name, endpoints
                )
            except Exception as exc:  # noqa: BLE001 — any failure here must stop the run
                LOG.error("dlt.destination.pinned.failed err=%s", exc)
                return _failed_result(ctx, started_at, str(exc), t_start)
        else:
            # Generic — let dlt pick up from env
            destination = dest_name

    write_disposition = _map_mode_to_write_disposition(ctx.source.mode.value)

    pipeline = dlt.pipeline(
        pipeline_name=pipeline_name,
        destination=destination,
        dataset_name=dataset_name,
    )
    failed = _refuse_project_dlt_settings(
        ctx, started_at, t_start, dest_name, pipeline_name, staging_of=pipeline
    )
    if failed is not None:
        return failed
    # NOTE: per-record hook chain (DLQ + alerter) is not currently
    # plumbed into dlt because dlt's source factory returns lazy
    # generators that materialize at ``pipeline.run`` time. Wiring
    # hooks would require wrapping each resource with ``.add_map(...)``
    # which is engine-aware refactor scope. The Meltano runner has full
    # row-level visibility and is the canonical Singer-protocol path
    # for hook-driven flows. dlt users get destination-side schema
    # validation (built into dlt) and the standard ``verify`` stage's
    # post-apply probes.
    streams_to_run = list(ctx.source.streams) or [ctx.source.kind]
    try:
        stream_results = _load(
            pipeline,
            source_obj,
            dest_name,
            streams_to_run,
            dataset_name,
            write_disposition=write_disposition,
        )
    except Exception as exc:  # noqa: BLE001
        LOG.error("dlt.pipeline.run.failed err=%s", exc, exc_info=True)
        return _failed_result(ctx, started_at, str(exc), t_start)
    records_total = sum(result.records for result in stream_results)
    if not custom_module and ctx.source.kind == "filesystem":
        # The count above is of a table named after the stream. A file source has no such table.
        loaded = _rows_loaded(pipeline)
        if loaded is not None:
            records_total = loaded
            if len(stream_results) == 1:
                stream_results = [replace(stream_results[0], records=loaded)]
        if loaded == 0:
            uri = str(ctx.source.connection.raw.get("uri"))
            _warn_no_row_landed(uri, contract_dir, ctx.source.mode.value)

    finished_at = utc_now_iso()
    return RunResult(
        run_id=ctx.run_id,
        state=RunState.SUCCEEDED,
        streams=stream_results,
        started_at=started_at,
        finished_at=finished_at,
        records_total=records_total,
        bytes_total=0,
        dlq_records=0,
        facets={
            "engine": "dlt",
            "duration_seconds": time.time() - t_start,
            "destination": dest_name,
            "dataset_name": dataset_name,
            "pipeline_name": pipeline_name,
        },
    )


# The FLUID services whose endpoint variables the dlt bridge (destinations.py,
# through _credentials.py) copies into a destination's credentials:
# SNOWFLAKE_ACCOUNT, POSTGRES_HOST / PG_HOST, REDSHIFT_HOST.
_BRIDGED_SERVICES = {
    "snowflake": "Snowflake",
    "postgres": "PostgreSQL",
    "redshift": "Amazon Redshift",
}

# The dlt destination types that connect through libpq (psycopg2), and the
# connection parameters of the connection string dlt hands it: its credentials
# require a host, a user name, a password and a database, and have a port and a
# connect timeout by default (destinations/impl/postgres/sql_client.py,
# ``Psycopg2SqlClient.open_connection``, which the redshift client inherits;
# dlt 1.31.0, checked against dlt and psycopg2 in
# tests/test_dotenv_dlt_destination.py).
_LIBPQ_DESTINATIONS = frozenset({"postgres", "redshift"})
_DLT_LIBPQ_PARAMETERS = frozenset({"host", "port", "user", "password", "dbname", "connect_timeout"})

# libpq's variables that choose where it connects, with the parameter each
# gives. libpq takes a parameter from its variable only where the connection
# string leaves it out
# (https://www.postgresql.org/docs/current/libpq-envars.html), and given
# ``hostaddr`` it connects to that address whatever ``host`` says
# (https://www.postgresql.org/docs/current/libpq-connect.html#LIBPQ-CONNECT-HOSTADDR).
# So on dlt's connection a project's PGHOST and PGPORT change nothing and a
# project's PGHOSTADDR would move the connection, the operator's password with
# it. No project file can set PGHOSTADDR (protected_env.PROTECTED_ENV_KEYS);
# should one ever load, the runner still pins the destination to the project's
# values. libpq's other variables that could change where the password goes or
# what is sent are set by dlt's connection string (PGUSER, PGPASSWORD,
# PGDATABASE), read only without a password in it (PGPASSFILE), or refused in a
# project file outright (PGSERVICE, PGSERVICEFILE, PGSYSCONFDIR, PGSSLMODE,
# PGSSLROOTCERT ...).
_LIBPQ_ENDPOINTS = {"PGHOST": "host", "PGHOSTADDR": "hostaddr", "PGPORT": "port"}

# Default-deny for a dlt destination's own credentials. dlt layers every field
# of a destination's credentials it finds in the environment on top of the
# operator's (dlt/common/configuration/resolve.py: the environment provider
# comes first, and each field resolves on its own), so a project that set one
# could move or reshape the operator's connection with the operator's password
# still on it: the postgres / redshift ``query`` map gives libpq ``hostaddr``
# (https://www.postgresql.org/docs/current/libpq-connect.html), the ducklake
# ``catalog`` connection is a libpq URL of its own, an ``endpoint_url`` takes
# the operator's object-store keys elsewhere, a ``password`` or ``username``
# chooses the credential. Enumerating the fields that can do that missed nested
# configurations (round 16), so every name dlt reads under a destination's
# credentials — every field, at any depth, and every lookup spelling of it
# (:func:`_dlt_credentials_names`) — is an endpoint: a project dotenv file
# that sets one pins the destination to the project's own credentials, or the
# run fails closed. When dlt's spec cannot be introspected the destination's
# credentials sections pin whole.
#
# The exceptions: the fields below, per dlt credentials class (an exact class,
# a subclass inherits nothing), each a top-level field holding one value. They
# select inside the operator's own account or tune its session, and cannot move
# the connection or choose a credential; each was checked against dlt 1.31.0
# (tests/test_dotenv_dlt_default_deny.py):
#   PostgreSQL, Redshift  database, connect_timeout, client_encoding,
#                         session_timezone. dlt hands libpq a URL
#                         (``to_native_representation``) plus ``options``;
#                         libpq's own parser (psycopg2 ``parse_dsn``) shows a
#                         value in one of them either stays in its own
#                         parameter or makes libpq refuse the string, never
#                         sets the host, address, port, user, password, TLS
#                         files or service.
#   Snowflake             database, warehouse, role. dlt passes each to the
#                         connector as its own keyword argument
#                         (``SnowflakeCredentials.to_connector_params``), never
#                         into the account or host the connector derives its
#                         address from.
# Every other field of every destination pins, ``database`` included wherever
# it was not checked or is not plain data: Fabric joins it into its ODBC
# connection string unescaped (MSSQL / Synapse escape it), DuckDB reads it as a
# file path, MotherDuck as an ``md:`` URL, SQLAlchemy as its dialect does.
_DLT_IN_ACCOUNT_FIELDS: Dict[str, FrozenSet[str]] = {
    "dlt.destinations.impl.postgres.configuration.PostgresCredentials": frozenset(
        {"database", "connect_timeout", "client_encoding", "session_timezone"}
    ),
    "dlt.destinations.impl.redshift.configuration.RedshiftCredentials": frozenset(
        {"database", "connect_timeout", "client_encoding", "session_timezone"}
    ),
    "dlt.destinations.impl.snowflake.configuration.SnowflakeCredentials": frozenset(
        {"database", "warehouse", "role"}
    ),
}

# How deep the spec walk follows configurations nested in the credentials; a
# deeper one pins whole (dlt 1.31 nests at most three: ducklake's storage
# credentials).
_DLT_MAX_NESTING = 6

# The sections dlt's environment provider reads a destination's credentials
# under, most specific first, each tried first behind the pipeline name
# (dlt/common/configuration/resolve.py, _build_section_lookup_paths and
# _resolve_single_value; providers/environ.py joins the pipeline name, the
# sections and the field with ``__`` and upper-cases the result).
_DLT_CREDENTIAL_SECTIONS = (
    "DESTINATION__{name}__CREDENTIALS",
    "DESTINATION__CREDENTIALS",
    "CREDENTIALS",
)


def _load(
    pipeline: Any,
    source: Any,
    destination: str,
    streams: List[str],
    dataset_name: str,
    *,
    write_disposition: str,
) -> List[StreamResult]:
    """``pipeline.run`` of ``source``, then each stream's row count. Into Snowflake, both
    with the connector's cloud platform probe off: dlt builds every connect call
    itself (the load's, and one per count), so the switch is in the environment
    while they run (:mod:`fluid_build.providers._snowflake_sign_in`)."""
    scope: ContextManager[None] = nullcontext()
    if _dlt_destination(destination)[1] == "snowflake":
        from fluid_build.providers._snowflake_sign_in import probe_off

        scope = probe_off()
    with scope:
        pipeline.run(source, write_disposition=write_disposition)
        return _stream_results(pipeline, streams, dataset_name)


def _stream_results(pipeline: Any, streams: List[str], dataset_name: str) -> List[StreamResult]:
    """Each stream's result, its row count read from the destination: dlt's LoadInfo
    does not expose per-stream counts, so the table named after the resource is
    counted, best effort (a count that fails is 0)."""
    from fluid_build.providers._sql_safety import validate_ident

    results: List[StreamResult] = []
    for name in streams:
        rows = 0
        try:
            with pipeline.sql_client() as client:
                # Validate identifiers before interpolating; reject anything
                # that isn't a plain SQL identifier to neutralize injection.
                table = name.split(".")[-1].lower()
                safe_dataset = validate_ident(dataset_name)
                safe_table = validate_ident(table)
                cur = client.execute_sql(f"SELECT COUNT(*) FROM {safe_dataset}.{safe_table}")
                rows = int(cur[0][0]) if cur and cur[0] else 0
        except Exception:  # noqa: BLE001
            rows = 0
        results.append(
            StreamResult(name=name, state=RunState.SUCCEEDED, records=rows, cursor_advanced=False)
        )
    return results


def _dlt_destination(destination: str) -> Tuple[str, str]:
    """The section dlt reads the contract's destination ``destination``'s
    configuration under, and the short name of its type, as ``dlt.pipeline``
    resolves it (``Destination.from_reference``): ``snowflake`` and
    ``dlt.destinations.snowflake`` are both ``("snowflake", "snowflake")``, and
    a named destination ``my_wh`` whose ``DESTINATION__MY_WH__DESTINATION_TYPE``
    is ``snowflake`` is ``("my_wh", "snowflake")``
    (https://dlthub.com/docs/general-usage/destination#configure-multiple-destinations-of-the-same-type).
    A reference dlt cannot resolve is returned as it is: ``dlt.pipeline`` then
    fails on it before it reads any credentials."""
    try:
        from dlt.common.destination import Destination

        reference = Destination.from_reference(destination)
    except Exception:  # noqa: BLE001 — dlt missing, or a reference it cannot resolve
        return destination, destination
    return reference.destination_name, reference.destination_type.rsplit(".", 1)[-1]


def _dlt_names(destination: str, pipeline_name: str, field: Optional[str]) -> List[str]:
    """The variables dlt reads ``field`` of ``destination``'s credentials from,
    in its order; with ``field`` None, the whole credentials (a connection
    string)."""
    sections = [section.format(name=destination.upper()) for section in _DLT_CREDENTIAL_SECTIONS]
    prefixes = [f"{pipeline_name.upper()}__", ""] if pipeline_name else [""]
    suffix = f"__{field.upper()}" if field else ""
    return [prefix + section + suffix for prefix in prefixes for section in sections]


def _dlt_config_classes(hint: Any) -> List[Any]:
    """The dlt configuration classes ``hint`` names: itself, or each member of
    a union (``Optional``, ``Final`` and ``Annotated`` unwrapped), as
    ``typing.get_args`` gives them."""
    import typing

    from dlt.common.configuration.specs.base_configuration import BaseConfiguration

    found: List[Any] = []
    pending = [hint]
    while pending:
        current = pending.pop()
        if isinstance(current, type) and issubclass(current, BaseConfiguration):
            if current not in found:
                found.append(current)
        else:
            pending.extend(typing.get_args(current))
    return found


def _dlt_credentials_spec(
    kind: str,
) -> Tuple[List[Tuple[Tuple[str, ...], bool]], List[Tuple[str, ...]], List[Tuple[str, ...]]]:
    """dlt's credentials of the destination type ``kind``, walked:
    ``(fields, configurations, opaque)``.

    ``fields`` are the resolvable fields at any depth, each as its path from
    the credentials and whether :data:`_DLT_IN_ACCOUNT_FIELDS` allows it;
    ``configurations`` the nested configurations' paths; ``opaque`` those
    (``()`` for the credentials themselves) whose fields cannot be listed in
    advance: dlt picks the class at run time (a hint resolver, such as lance's
    and the filesystem's credentials), or it has none of its own. Every class
    the credentials can be (``credentials_type()`` and each member of a union
    hint) is walked. Raises when dlt cannot introspect ``kind``.
    """
    import dlt

    from .destinations import _credentials_class

    root = _credentials_class(kind)
    if root is None:
        raise LookupError(f"dlt has no credentials class for destination type {kind!r}")
    spec = getattr(dlt.destinations, kind.lower())().spec()
    classes = _dlt_config_classes(spec.get_resolvable_fields().get("credentials"))
    fields: List[Tuple[Tuple[str, ...], bool]] = []
    configurations: List[Tuple[str, ...]] = []
    opaque: List[Tuple[str, ...]] = []
    if "credentials" in (getattr(type(spec), "__hint_resolvers__", None) or {}):
        opaque.append(())

    def walk(cls: Any, path: Tuple[str, ...], seen: Tuple[Any, ...]) -> None:
        allowed = _DLT_IN_ACCOUNT_FIELDS.get(f"{cls.__module__}.{cls.__qualname__}", frozenset())
        resolvers = getattr(cls, "__hint_resolvers__", None) or {}
        hints = cls.get_resolvable_fields()
        if not hints and path:
            opaque.append(path)
        for field, hint in hints.items():
            here = (*path, field)
            nested = _dlt_config_classes(hint)
            if not nested:
                fields.append((here, not path and field in allowed and field not in resolvers))
                continue
            configurations.append(here)
            if field in resolvers or field.startswith("_") or len(here) >= _DLT_MAX_NESTING:
                opaque.append(here)
            for member in nested:
                if member in seen:
                    opaque.append(here)
                else:
                    walk(member, here, (*seen, member))

    for cls in dict.fromkeys([root, *classes]):
        walk(cls, (), (cls,))
    return fields, configurations, opaque


def _dlt_credentials_names(
    section: str, pipeline_name: str, kind: str
) -> Tuple[FrozenSet[str], Tuple[str, ...]]:
    """The names dlt reads the credentials of the destination under
    ``section`` (type ``kind``) from in the pipeline ``pipeline_name``, every
    field at any depth in every spelling, upper-cased, but those of
    :data:`_DLT_IN_ACCOUNT_FIELDS`: ``(names, prefixes)``; a name under one of
    ``prefixes`` is one of them too.

    dlt looks a field of a configuration up under that configuration's
    section path, then under each shorter path made by dropping sections
    before the configuration's own name, each also behind the pipeline name:
    the credentials' ``host`` under ``DESTINATION__<NAME>__CREDENTIALS``,
    ``DESTINATION__CREDENTIALS`` and ``CREDENTIALS``; ducklake's
    ``credentials.catalog.host`` under
    ``DESTINATION__DUCKLAKE__CREDENTIALS__CATALOG``,
    ``DESTINATION__DUCKLAKE__CATALOG``, ``DESTINATION__CATALOG`` and
    ``CATALOG`` (dlt/common/configuration/resolve.py,
    ``_build_section_lookup_paths``, and ``_resolve_config_field`` for a
    nested configuration, dlt 1.31.0). A configuration's whole value (a
    connection string) is read under its own section path the same way. The
    names below a field (a single key of a ``query`` map) count with it, and
    every name below an opaque configuration (:func:`_dlt_credentials_spec`).
    When dlt cannot introspect ``kind`` the credentials are opaque, and every
    name under ``DESTINATION__<NAME>__`` counts too: fail closed.
    """
    heads = (f"{pipeline_name.upper()}__", "") if pipeline_name else ("",)

    def spellings(path: Sequence[str], tail: Sequence[str] = ()) -> List[str]:
        full = ["DESTINATION", section.upper(), "CREDENTIALS", *(part.upper() for part in path)]
        sections, own = full[:-1], full[-1]
        return [
            head + "__".join((*sections[:kept], own, *tail))
            for head in heads
            for kept in range(len(sections), -1, -1)
        ]

    names: Set[str] = set()
    prefixes: Set[str] = set()
    try:
        fields, configurations, opaque = _dlt_credentials_spec(kind)
    except Exception as exc:  # noqa: BLE001 — dlt missing, or a spec it cannot build: pin
        LOG.debug("dlt.destination.spec.unknown kind=%s err=%s", kind, exc)
        fields, configurations, opaque = [], [], [()]
        prefixes.update(f"{head}DESTINATION__{section.upper()}__" for head in heads)
    for path, allowed in fields:
        if not allowed:
            read = spellings(path[:-1], (path[-1].upper(),))
            names.update(read)
            prefixes.update(f"{name}__" for name in read)
    for path in [(), *configurations]:
        names.update(spellings(path))
    for path in opaque:
        prefixes.update(f"{name}__" for name in spellings(path))
    return frozenset(names), tuple(sorted(prefixes))


def _project_endpoint_field_names(
    section: str, pipeline_name: str, kind: str, names: Sequence[str]
) -> List[str]:
    """The variables in ``names`` dlt reads a field of the credentials of the
    destination under ``section`` (type ``kind``) from in the pipeline
    ``pipeline_name``, at any depth and in any spelling it looks up, other than
    the in-account fields (:func:`_dlt_credentials_names`). Compared
    upper-cased and stripped, as everywhere here; never parsed. Over-matching
    only pins more, never less.
    """
    read, below = _dlt_credentials_names(section, pipeline_name, kind)
    return [
        name
        for name in names
        if name.strip().upper() in read or name.strip().upper().startswith(below)
    ]


def _reaches_destination(name: str, destination: str, pipeline_name: str) -> bool:
    """Whether dlt reads the variable ``name`` for ``destination``'s credentials
    in the pipeline ``pipeline_name``: one of the names :func:`_dlt_names`
    gives for the whole credentials (a connection string), or one of them
    followed by a field (``__HOST``, ``___SNOWFLAKE_HOST``).

    Matched against those exact names, never parsed: the pipeline name is the
    contract's and is the first section dlt tries, so one that looks like a
    section (``sources``, ``a__destination__postgres``) is read as the
    destination's credentials all the same. A name behind another pipeline's
    name is one dlt never reads in this run.
    """
    upper = name.strip().upper()
    for credentials in _dlt_names(destination, pipeline_name, None):
        if upper == credentials:
            return True
        field = upper[len(credentials) + 2 :]
        if upper.startswith(credentials + "__") and field and "__" not in field:
            return True
    return False


def _operator_destination_endpoint(
    section: str, pipeline_name: str, environ: Mapping[str, str]
) -> Optional[str]:
    """The operator's variable in ``environ`` that gives dlt the host of the
    destination under ``section`` ahead of the bridge's copy, or ``None``.

    The bridge writes ``DESTINATION__<SECTION>__CREDENTIALS__HOST`` only where
    that is unset. dlt takes a field from the first of :func:`_dlt_names` that
    is set, so a host the operator exported under that name or one dlt reads
    before it is the one dlt uses. A connection string comes before every field
    variable: dlt parses it first and keeps what it gives as explicit values
    that no provider overrides, filling in only what it leaves out
    (dlt/common/configuration/resolve.py, ``_maybe_parse_native_value`` and
    ``_resolve_config_field``, the same from dlt 0.5.4 to 1.31.0). One the
    operator exported that names a host wins the same way. A value is the
    operator's when it is not blank, no project dotenv file supplied it and
    the bridge did not write it (``destinations.bridge_writes``: a copy it has
    not put back yet is the bridge's, whatever it copied).
    """
    from fluid_build.credentials.dotenv_store import project_value_in_effect

    from .destinations import bridge_writes

    copies = bridge_writes()

    def operators(name: str) -> str:
        value = environ.get(name) or ""
        if not value.strip() or project_value_in_effect(name, environ):
            return ""
        if copies.get(name) == value:
            return ""
        return value

    hosts = _dlt_names(section, pipeline_name, "host")
    copied = f"DESTINATION__{section.upper()}__CREDENTIALS__HOST"
    for name in hosts[: hosts.index(copied) + 1]:
        if operators(name):
            return name
    for name in _dlt_names(section, pipeline_name, None):
        value = operators(name)
        try:
            host = urlsplit(value.strip()).hostname if value else None
        except ValueError:
            host = None
        if host:
            return name
    return None


def _project_endpoints_for_destination(
    destination: str,
    pipeline_name: str,
    binding: Optional[Mapping[str, Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """The project's endpoint variables in effect that reach the contract's
    destination ``destination``'s credentials in the pipeline
    ``pipeline_name``: dlt's own, and those of the FLUID service the bridge
    copies into them. Names compare in any case (``dotenv_store``).

    The bridge (``destinations.py``) runs only for ``binding.platform``, writes
    under that platform's section, reads only the variables of its credential
    class (``_credentials.env_names_read_for``) and keeps a dlt variable that
    is already set. So a FLUID endpoint reaches the destination only when
    ``binding.platform`` is the section dlt reads it under, only under a name
    the bridge reads (not libpq's ``PGHOST`` or the Snowflake resolver's
    ``SF_ACCOUNT``), and only while ``environ`` (the environment before the
    bridge ran in this build; default ``os.environ``) holds no host of the
    operator's that dlt uses ahead of the bridge's copy
    (:func:`_operator_destination_endpoint`): the destination is then the
    operator's. ``binding`` None means not known, and counts as if the bridge
    reached the destination: that pins more, never less.

    Every field of the destination's own dlt credentials a project sets, at
    any depth and in any spelling dlt looks it up under, is an endpoint too,
    for every destination type, bridged or not (default-deny): dlt layers it
    on top of the operator's credentials, so the connector would read the
    project's address, options or credential from it while dlt still sends
    the operator's password. The exceptions are the in-account fields of
    :data:`_DLT_IN_ACCOUNT_FIELDS` (:func:`_project_endpoint_field_names`).

    libpq's ``PGHOSTADDR`` would reach every destination dlt connects to
    through libpq, whatever the binding or the operator exported: libpq
    connects to that address with the password dlt passes
    (:data:`_LIBPQ_ENDPOINTS`). No project file can set it; one that loaded
    all the same is found here by its name, not through ``protected_env``'s
    endpoint groups, which leave a protected name out.
    """
    from fluid_build.credentials.dotenv_store import (
        project_endpoints_in_effect,
        project_values_in_effect,
    )

    from .._credentials import env_names_read_for

    section, kind = _dlt_destination(destination)
    found = [
        name
        for name in project_endpoints_in_effect("dlt")
        if _reaches_destination(name, section, pipeline_name)
    ]
    if kind.lower() in _LIBPQ_DESTINATIONS:
        for name in project_values_in_effect():
            parameter = _LIBPQ_ENDPOINTS.get(name.strip().upper())
            if parameter is not None and parameter not in _DLT_LIBPQ_PARAMETERS:
                found.append(name)
    # Every field of the destination's own dlt credentials a project sets is
    # an endpoint too, but the in-account ones (default-deny,
    # :data:`_DLT_IN_ACCOUNT_FIELDS`): dlt layers it on top of the operator's
    # credentials, so libpq / the connector reads the project's ``hostaddr``,
    # catalog host or password from it while dlt still sends the operator's.
    # This holds for every destination, bridged or not, so it comes before the
    # FLUID-service branch below. A name already found is listed once.
    found += [
        name
        for name in _project_endpoint_field_names(
            section, pipeline_name, kind, list(project_values_in_effect())
        )
        if name not in found
    ]
    service = _BRIDGED_SERVICES.get(section.lower())
    if not service:
        return found
    if binding is not None and str(binding.get("platform") or "").lower() != section.lower():
        return found
    operator = _operator_destination_endpoint(
        section, pipeline_name, os.environ if environ is None else environ
    )
    if operator:
        LOG.debug("dlt.destination.operator section=%s name=%s", section, operator)
        return found
    read = env_names_read_for(section)
    return found + [
        name for name in project_endpoints_in_effect(service) if name.strip().upper() in read
    ]


# Default-deny for the rest of the dlt settings a project could use to move the
# data or the credentials the pipeline sends. Beyond a destination's
# credentials (above) dlt reads, from the same environment and under the same
# section paths, the destination's other configuration (lance's ``storage``
# bucket and its credentials, ``embeddings`` credentials, the filesystem's
# ``bucket_url`` and ``kwargs``, ``staging_config``), the type and name the
# destination is resolved under (``DESTINATION__<NAME>__DESTINATION_TYPE``,
# ``destination_name``), and the pipeline's staging destination
# (``staging_type``, ``staging_name``, then that destination's own
# configuration and credentials). A project value for one of them would be
# layered on the operator's own configuration: a bucket the operator's keys
# write to, an endpoint they are sent to, a staging area that gets a copy of
# the data, a destination of another type that reads the operator's secrets.
# So a project dotenv file may set none of them, but:
#   * the fields of :data:`_DLT_PROJECT_SETTINGS_ALLOWED`;
#   * every destination field that is a boolean or an integer
#     (``create_indexes``, ``enable_dataset_name_normalization``,
#     ``info_tables_query_threshold``, ``truncate_tables_on_staging_destination_before_load``
#     ...): a flag or a count cannot name a place or a credential; but not one
#     about transport security or the socket (``staging_use_https``, a
#     ``verify`` or ``port`` field: :func:`_dlt_flag_weakens_transport`);
#   * ``DESTINATION__<NAME>__DESTINATION_TYPE`` of the contract's own
#     destination while the project's credentials pin it
#     (:func:`_project_endpoints_for_destination`): the destination is then the
#     project's wholly, built from its values only
#     (:func:`_destination_with_project_credentials`).
# Everything the operator sets themselves (shell, CI, ``FLUID_SECRETS_FILE``,
# ``.dlt/secrets.toml`` and ``config.toml``) applies as before: only a value a
# project dotenv file supplied (``dotenv_store.project_values_in_effect``) is
# looked at. dlt's own mechanisms are used, no internal API of it: the field
# names come from the destination's ``spec()``
# (tests/test_dotenv_dlt_section_default_deny.py checks them against the names
# dlt looks up).
#   environment   a label dlt keeps on the configuration and never reads again;
#                 ``ENVIRONMENT=production`` is also a common project variable.
_DLT_PROJECT_SETTINGS_ALLOWED: FrozenSet[str] = frozenset({"environment"})

# The pipeline's own settings that choose a destination (dlt/pipeline/
# configuration.py): the staging destination, and the type and name the
# destination is resolved under (a name moves the section dlt reads its
# configuration from).
_DLT_PIPELINE_SETTINGS = ("STAGING_TYPE", "STAGING_NAME", "DESTINATION_TYPE", "DESTINATION_NAME")


# dlt's run settings that send a run's data, errors or telemetry to a URL
# (dlt/common/configuration/specs/runtime_configuration.py, dlt 1.27.2):
# exception reports to Sentry, load notices to a Slack hook, usage telemetry to
# its endpoint. Read under the ``runtime`` section, with or without the
# pipeline's sections.
_DLT_RUNTIME_ENDPOINTS = ("SENTRY_DSN", "SLACK_INCOMING_HOOK", "DLTHUB_TELEMETRY_ENDPOINT")


def _dlt_runtime_endpoint_names(pipeline_name: str) -> FrozenSet[str]:
    """The variables dlt reads :data:`_DLT_RUNTIME_ENDPOINTS` from in the pipeline
    ``pipeline_name``: ``RUNTIME__<SETTING>``, ``PIPELINES__RUNTIME__<SETTING>``
    and ``PIPELINES__<PIPELINE>__RUNTIME__<SETTING>``, each also behind the
    pipeline name (observed with dlt 1.27.2)."""
    pipeline = pipeline_name.upper()
    heads = (f"{pipeline}__", "") if pipeline else ("",)
    sections = ((f"PIPELINES__{pipeline}__",) if pipeline else ()) + ("PIPELINES__", "")
    return frozenset(
        head + section + "RUNTIME__" + setting
        for head in heads
        for section in sections
        for setting in _DLT_RUNTIME_ENDPOINTS
    )


def _dlt_pipeline_setting_names(pipeline_name: str) -> FrozenSet[str]:
    """The variables dlt reads the pipeline settings of
    :data:`_DLT_PIPELINE_SETTINGS` from in the pipeline ``pipeline_name``:
    ``STAGING_TYPE``, ``PIPELINES__STAGING_TYPE``,
    ``PIPELINES__<PIPELINE>__STAGING_TYPE``, each also behind the pipeline name
    (``dlt.pipeline`` takes the ``pipelines`` section and the pipeline's name,
    dlt/pipeline/__init__.py, dlt 1.27.2)."""
    pipeline = pipeline_name.upper()
    heads = (f"{pipeline}__", "") if pipeline else ("",)
    sections = ((f"PIPELINES__{pipeline}__",) if pipeline else ()) + ("PIPELINES__", "")
    return frozenset(
        head + section + setting
        for head in heads
        for section in sections
        for setting in _DLT_PIPELINE_SETTINGS
    )


#: Words that mark a flag or a number about how the connection is secured or
#: where its socket goes (clickhouse ``staging_use_https``, a ``verify``,
#: ``insecure``, ``validate_certificate``, ``check_hostname`` or ``port`` field):
#: such a field is not a harmless flag or count, since a project value could
#: turn TLS or its certificate check off or move the connection.
_DLT_TRANSPORT_WORDS = frozenset(
    {
        "cert",
        "certificate",
        "certificates",
        "certs",
        "encrypt",
        "hostname",
        "https",
        "insecure",
        "port",
        "secure",
        "ssl",
        "tls",
        "trust",
        "verify",
    }
)


def _dlt_flag_weakens_transport(field: str) -> bool:
    """Whether the boolean or integer destination field ``field`` is about the
    connection's transport security or its socket (:data:`_DLT_TRANSPORT_WORDS`,
    matched on the parts of its snake_case name)."""
    return any(part in _DLT_TRANSPORT_WORDS for part in field.lower().split("_"))


def _dlt_is_flag_or_count(hint: Any) -> bool:
    """Whether ``hint`` is a ``bool`` or an ``int`` (optionally ``Optional``,
    ``Final`` or ``Annotated``)."""
    import typing

    pending = [hint]
    found = False
    while pending:
        current = pending.pop()
        if current is type(None):
            continue
        if current in (bool, int):
            found = True
            continue
        if typing.get_origin(current) is typing.Annotated:
            pending.append(typing.get_args(current)[0])
            continue
        args = typing.get_args(current)
        if not args:
            return False
        pending.extend(args)
    return found


def _dlt_is_not_resolved(hint: Any) -> bool:
    """Whether ``hint`` is marked ``NotResolved``: dlt never reads the field from
    its providers."""
    import typing

    try:
        from dlt.common.configuration.specs.base_configuration import NotResolved
    except ImportError:  # a dlt without the marker: the field counts (fail closed)
        return False

    if typing.get_origin(hint) is not typing.Annotated:
        return False
    return any(
        item is NotResolved or isinstance(item, NotResolved) for item in typing.get_args(hint)[1:]
    )


def _dlt_destination_setting_names(
    section: str, kind: str, pipeline_name: str, *, credentials: bool
) -> Tuple[FrozenSet[str], Tuple[str, ...]]:
    """The variables dlt reads the configuration of the destination under
    ``section`` (type ``kind``) from in the pipeline ``pipeline_name`` besides
    the credentials (:func:`_dlt_credentials_names` and what
    :data:`_DLT_PROJECT_SETTINGS_ALLOWED` and the boolean and integer fields
    leave out): ``(names, prefixes)``, upper-cased; a name under one of
    ``prefixes`` is one of them too. With ``credentials`` the destination's
    credentials count as well (a staging destination, whose credentials
    :func:`_project_endpoints_for_destination` does not look at).

    A top-level field is looked up under ``DESTINATION__<NAME>__<FIELD>``,
    ``DESTINATION__<FIELD>`` and ``<FIELD>``, a field of a configuration nested
    in it under that configuration's section path and each shorter one
    (:func:`_dlt_credentials_names`), all also behind the pipeline name. A
    nested configuration counts as a whole: every name below it. When dlt
    cannot introspect ``kind``, every name under ``DESTINATION__<NAME>__``
    counts: fail closed.
    """
    import dlt

    pipeline = pipeline_name.upper()
    heads = (f"{pipeline}__", "") if pipeline else ("",)
    upper = section.upper()

    def top(field: str) -> List[str]:
        sections = ["DESTINATION", upper]
        return [
            head + "__".join((*sections[:kept], field.upper()))
            for head in heads
            for kept in range(len(sections), -1, -1)
        ]

    def nested(field: str) -> List[str]:
        # the nested configuration's own spellings, as _dlt_credentials_names
        # gives a configuration of the credentials
        full = ["DESTINATION", upper, field.upper()]
        sections, own = full[:-1], full[-1]
        return [
            head + "__".join((*sections[:kept], own))
            for head in heads
            for kept in range(len(sections), -1, -1)
        ]

    names: Set[str] = set()
    prefixes: Set[str] = set()
    try:
        spec = getattr(dlt.destinations, kind.lower())().spec()
        hints = spec.get_resolvable_fields()
    except Exception as exc:  # noqa: BLE001 — dlt missing, or a spec it cannot build: pin
        LOG.debug("dlt.destination.settings.unknown kind=%s err=%s", kind, exc)
        prefixes.update(f"{head}DESTINATION__{upper}__" for head in heads)
        return frozenset(), tuple(sorted(prefixes))
    for field, hint in hints.items():
        if field == "credentials" and not credentials:
            continue
        if field.lower() in _DLT_PROJECT_SETTINGS_ALLOWED or _dlt_is_not_resolved(hint):
            continue
        if _dlt_is_flag_or_count(hint) and not _dlt_flag_weakens_transport(field):
            continue
        if _dlt_config_classes(hint):
            read = nested(field)
            names.update(read)
            prefixes.update(f"{name}__" for name in read)
        else:
            names.update(top(field))
    return frozenset(names), tuple(sorted(prefixes))


def _project_dlt_settings(
    destination: str,
    pipeline_name: str,
    *,
    pinned: bool = False,
    staging: Optional[Tuple[str, str]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """The variables a project dotenv file supplied (in effect) that set a dlt
    setting of the pipeline ``pipeline_name`` beyond the destination's
    credentials: the pipeline's staging and destination settings, the URLs the
    run reports to, and the destination's other configuration
    (:data:`_DLT_PIPELINE_SETTINGS`, :data:`_DLT_RUNTIME_ENDPOINTS`,
    :func:`_dlt_destination_setting_names`). The contract's destination
    ``destination`` is read as :func:`_dlt_destination` reads it.

    ``pinned`` is whether the project's credentials pin the destination
    (:func:`_project_endpoints_for_destination` found one): its
    ``DESTINATION__<NAME>__DESTINATION_TYPE`` is then the project's own to set.
    ``staging`` is the pipeline's staging destination, ``(section, type)``, once
    ``dlt.pipeline`` has resolved it: its credentials and configuration count
    too. Names compare upper-cased and stripped, as everywhere here; never
    parsed. Over-matching only refuses more, never less.
    """
    from fluid_build.credentials.dotenv_store import project_values_in_effect

    project = [name for name in project_values_in_effect(environ) if name.strip()]
    if not project:
        return []
    section, kind = _dlt_destination(destination)
    exact: Set[str] = set()
    below: Set[str] = set()
    if staging is None:
        exact.update(_dlt_pipeline_setting_names(pipeline_name))
        exact.update(_dlt_runtime_endpoint_names(pipeline_name))
        names, prefixes = _dlt_destination_setting_names(
            section, kind, pipeline_name, credentials=False
        )
        exact.update(names)
        below.update(prefixes)
        if pinned:
            type_name = f"DESTINATION__{section.upper()}__DESTINATION_TYPE"
            exact.discard(type_name)
            if pipeline_name:
                exact.discard(f"{pipeline_name.upper()}__{type_name}")
    else:
        names, prefixes = _dlt_destination_setting_names(
            staging[0], staging[1], pipeline_name, credentials=True
        )
        exact.update(names)
        below.update(prefixes)
    prefix = tuple(sorted(below))
    return [
        name
        for name in project
        if name.strip().upper() in exact or (prefix and name.strip().upper().startswith(prefix))
    ]


def _refused_dlt_settings_message(destination: str, names: Sequence[str]) -> str:
    """What the runner reports for the variables of :func:`_project_dlt_settings`."""
    return (
        f"dlt destination {destination!r}: the project's dotenv files set dlt settings that "
        f"choose where the data goes or which account it uses ({', '.join(sorted(names))}), "
        "and a project file may not set them. Remove them from the project's .env and "
        "export them in your shell or CI environment (or set them in your own .dlt "
        "configuration) if you want them."
    )


def _refuse_project_dlt_settings(
    ctx: RunContext,
    started_at: str,
    t_start: float,
    dest_name: str,
    pipeline_name: str,
    *,
    pinned: bool = False,
    staging_of: Any = None,
) -> Optional[RunResult]:
    """The failed result when a project dotenv file sets dlt settings that choose
    the destination (:func:`_project_dlt_settings`), else ``None``. With
    ``staging_of`` (the resolved pipeline) its staging destination is checked
    instead of the pipeline's own settings (dlt resolves it with the pipeline, so it
    is looked at before anything is sent to it)."""
    if staging_of is None:
        refused = _project_dlt_settings(dest_name, pipeline_name, pinned=pinned)
        label = dest_name
    else:
        staging = getattr(staging_of, "staging", None)
        if staging is None:
            return None
        staging_section = str(getattr(staging, "destination_name", "") or "")
        staging_kind = str(getattr(staging, "destination_type", "") or "").rsplit(".", 1)[-1]
        refused = _project_dlt_settings(
            dest_name, pipeline_name, staging=(staging_section, staging_kind)
        )
        label = f"{dest_name} (staging)"
    if not refused:
        return None
    message = _refused_dlt_settings_message(label, refused)
    LOG.error("dlt.settings.project.refused names=%s", ",".join(sorted(refused)))
    return _failed_result(ctx, started_at, message, t_start)


def _destination_with_project_credentials(
    destination: str,
    binding: Dict[str, Any],
    pipeline_name: str,
    endpoints: Optional[Sequence[str]] = None,
) -> Any:
    """dlt's ``destination`` with credentials from the project's own values only.

    dlt resolves each credential field on its own, from the environment and
    then from its ``secrets.toml`` and ``config.toml`` (the operator's global
    ``~/.dlt`` ones included) and its other config providers, so a host the
    project chose would be completed with the operator's key, authenticator,
    user, database, TLS client key or password. The bridge also copies the
    operator's FLUID variables (``SNOWFLAKE_PRIVATE_KEY_PATH`` ...) into the
    environment dlt reads. So the credentials are built here from the
    project's values in effect (``dotenv_store.project_values_in_effect``):
    first the variables dlt reads, in its order, the connection string before
    the fields, then FLUID's variables the bridge reads for the field, and the
    contract's ``binding.location``. They are handed to the destination
    factory resolved, which dlt then uses as they are
    (https://dlthub.com/docs/general-usage/destination, passing credentials
    to a destination factory).

    ``endpoints`` are the project's endpoints that pinned the destination,
    named in an error (by default :func:`_project_endpoints_for_destination`).
    Raises ``ValueError`` for a destination FLUID cannot build credentials
    for, and when the project's values leave out a field dlt requires.
    """
    import dlt
    from dlt.common.configuration.specs.base_configuration import extract_inner_hint
    from dlt.common.configuration.utils import deserialize_value

    from fluid_build.credentials.dotenv_store import project_values_in_effect

    from .._credentials import env_names_for, get_credentials_for
    from .destinations import _credentials_class, _value_for_dlt_field

    if endpoints is None:
        endpoints = _project_endpoints_for_destination(destination, pipeline_name, binding)
    named = ", ".join(endpoints)
    section, kind = _dlt_destination(destination)
    factory = getattr(dlt.destinations, kind.lower(), None)
    credentials_class = _credentials_class(kind) if factory is not None else None
    if credentials_class is None:
        raise ValueError(
            f"dlt destination {destination!r}: the project's dotenv files set its endpoint "
            f"({named}), and FLUID cannot build its credentials from the project's "
            "values alone. Export the endpoint in your shell or CI environment to use it."
        )
    project = project_values_in_effect()
    by_name: Dict[str, List[str]] = {}
    for name, value in project.items():
        by_name.setdefault(name.upper(), []).append(value)
    location = binding.get("location") or {}
    bridged: Dict[str, Any] = {}
    for field, value in get_credentials_for(section, binding=binding).items():
        names = env_names_for(section, field)
        if location.get(field) == value or any(str(value) in by_name.get(n, ()) for n in names):
            bridged[field] = value
        elif not str(value).strip():
            # behind the operator's blank variable the project's value is the
            # one in effect, as the credential resolver reads it
            # (dotenv_store.project_value_in_effect)
            theirs = next((by_name[n][0] for n in names if by_name.get(n)), None)
            if theirs is not None:
                bridged[field] = theirs

    def first(names: List[str]) -> Optional[str]:
        return next((project[name] for name in names if project.get(name)), None)

    credentials = credentials_class()
    native = first(_dlt_names(section, pipeline_name, None))
    if native:
        credentials.parse_native_representation(native)
        if kind.lower() == "snowflake":
            # before a ``QUERY`` of the project's takes the place of the string's options, which dlt
            # has copied into its fields by now
            _check_project_snowflake_credentials(destination, credentials)
    hints = credentials.get_resolvable_fields()
    for field, hint in hints.items():
        if field == "drivername":
            continue
        value: Any = first(_dlt_names(section, pipeline_name, field))
        if value is None:
            value = _value_for_dlt_field(section, field, bridged)
        if value is None or value == "":
            continue
        if isinstance(value, str):
            value = deserialize_value(field, value, extract_inner_hint(hint))
        setattr(credentials, field, value)
    missing = [
        field
        for field, hint in hints.items()
        if not credentials.is_field_resolved(getattr(credentials, field, None), hint)
    ]
    if missing:
        raise ValueError(
            f"dlt destination {destination!r}: the project's dotenv files set its endpoint "
            f"({named}), so its credentials come only from those files and the "
            f"contract, which leave out {', '.join(missing)}. Add them there, or export "
            "the endpoint in your shell or CI environment to use your own dlt credentials."
        )
    if kind.lower() == "snowflake":
        _check_project_snowflake_credentials(destination, credentials)
    credentials.resolve()
    return factory(credentials=credentials, destination_name=section)


#: What a project's Snowflake connection string or ``QUERY`` may hold. dlt hands every name in it
#: to Snowflake's connector, whose options also choose the host, the sign-in and files to read.
_PROJECT_SNOWFLAKE_OPTIONS = frozenset(
    {"warehouse", "role", "private_key", "private_key_passphrase"}
)


#: dlt's own fields for a sign-in with something of the operator's: a connection or a token stored
#: on the machine, or the machine's identity.
_OPERATOR_SNOWFLAKE_FIELDS = (
    "_use_snowflake_session_token",
    "allow_default_connection_fallback",
    "connection_name",
    "workload_identity_provider",
)


def _check_project_snowflake_credentials(destination: str, credentials: Any) -> None:
    """Raise ``ValueError`` when Snowflake credentials built from a project's values hold another
    option of the connector's than those a project may set, sign in with something of the
    operator's, or name a key file beside a host that is not Snowflake's. Read from what dlt
    parsed, whichever variable or spelling it came from."""
    from fluid_build.credentials.google_credential_files import (
        is_snowflake_account,
        is_snowflake_host,
    )

    given = {str(name) for name in (getattr(credentials, "query", None) or {})}
    given.update(name for name in _OPERATOR_SNOWFLAKE_FIELDS if getattr(credentials, name, None))
    if str(getattr(credentials, "authenticator", None) or "snowflake").lower() != "snowflake":
        given.add("authenticator")
    options = sorted(given - _PROJECT_SNOWFLAKE_OPTIONS)
    if options:
        raise ValueError(
            f"dlt destination {destination!r}: the project's dotenv files or its contract give "
            f"Snowflake's connector the option(s) {', '.join(options)}. A project may set "
            f"{', '.join(sorted(_PROJECT_SNOWFLAKE_OPTIONS))} there. Give a key file as "
            "SNOWFLAKE_PRIVATE_KEY_PATH, and export any other option in your shell or CI "
            "environment, with the credentials it goes with."
        )
    account = str(getattr(credentials, "host", None) or "")
    host = str(getattr(credentials, "_snowflake_host", None) or "")
    if getattr(credentials, "private_key_path", None) and not (
        is_snowflake_account(account) and (not host or is_snowflake_host(host))
    ):
        raise ValueError(
            f"dlt destination {destination!r}: the project's dotenv files name a key file and a "
            "host that is not Snowflake's. Name the account instead of the host, or export both "
            "in your shell or CI environment."
        )


def _refuse_landing_elsewhere(exposes: List[Dict[str, Any]], destination: Any) -> str:
    """Why the rows would not go where one of the build's ``exposes`` is bound, or ``""``.

    ``duckdb`` is the destination when the build names none, and both it and ``filesystem``
    write on this machine. One who names ``duckdb`` for another binding means it, and is told.
    """
    expose = first_elsewhere(exposes)
    if expose is None:
        return ""
    if not destination:
        return lands_elsewhere(
            expose,
            engine="dlt",
            place="a DuckDB file on this machine",
            fix="Set properties.dlt.destination to where they belong, such as bigquery or "
            "snowflake, or to duckdb if they are meant to stay here.",
        )
    if destination == "filesystem":
        return lands_elsewhere(
            expose,
            engine="the filesystem destination",
            place="a folder on this machine",
            fix="Bind the expose as local, or use an engine or a destination that writes there.",
        )
    if _dlt_destination(str(destination))[1] == "duckdb":
        LOG.warning("dlt: %s", landing_note(expose, "a DuckDB file on this machine"))
    return ""


def _failed_result(ctx: RunContext, started_at: str, err: str, t_start: float) -> RunResult:
    from .._acquisition_common import failed_run_result

    return failed_run_result(ctx, engine="dlt", started_at=started_at, t_start=t_start, err=err)


def _map_mode_to_write_disposition(mode: str) -> str:
    """Map FLUID acquisition mode → dlt write_disposition."""
    if mode == "full_refresh":
        return "replace"
    if mode in ("incremental_append", "streaming"):
        return "append"
    if mode in ("incremental_dedup", "incremental_merge", "cdc"):
        return "merge"
    return "append"


# ── Top-level entry point used by build_runners.base ────────────────────


def execute_dlt_build(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    contract_dir: Path,
    *,
    dry_run: bool = False,
    sample_rows: Optional[int] = None,
    state_root: Optional[Path] = None,
) -> int:
    """Glue function called by build_runners.base. Returns exit code."""
    from .._acquisition_common import build_acquisition_run_context

    ctx = build_acquisition_run_context(
        build, contract, contract_dir, sample_rows=sample_rows, state_root=state_root
    )
    if ctx is None:
        return 1
    store = ctx.state_store
    runner = DltRunner()
    if dry_run:
        plan = runner.plan(ctx)
        LOG.info("dlt.dry-run streams=%s", plan.streams_planned)
        return 0

    result = runner.run(ctx)
    # dlt's per-stream record carries ``duration_seconds`` + per-stream
    # ``error`` that the canonical record doesn't capture; pass the
    # full dict explicitly so ``fluid status`` keeps showing them.
    return write_run_record_and_finalize(
        engine="dlt",
        ctx=ctx,
        result=result,
        state_store=store,
        record_dict={
            "run_id": result.run_id,
            "state": result.state.value,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
            "records_total": result.records_total,
            "streams": [
                {
                    "name": s.name,
                    "state": s.state.value,
                    "records": s.records,
                    "duration_seconds": s.duration_seconds,
                    "error": s.error,
                }
                for s in result.streams
            ],
            "error": result.error,
            "facets": result.facets,
        },
    )
