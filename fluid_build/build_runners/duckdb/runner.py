# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""DuckDB acquisition runner.

Builds a DuckDB SQL string of the form:

    COPY (FROM <reader>(<uri>, <opts>)) TO '<dest>' (FORMAT <fmt>);

Reader dispatch by ``source.kind``:

  - ``filesystem``  -> ``read_csv`` / ``read_parquet`` / ``read_json``
  - ``postgres``    -> ``ATTACH ... (TYPE postgres, READ_ONLY)``, then ``<alias>.<schema>.<table>``
  - ``mysql``       -> ``ATTACH ... (TYPE mysql, READ_ONLY)``, then ``<alias>.<database>.<table>``
  - ``sqlite``      -> ``ATTACH ... (TYPE sqlite, READ_ONLY)``, then ``<alias>.<table>``
  - ``http``        -> ``read_csv_auto('https://...')``

Loads required extensions on demand (``httpfs``, ``postgres``, ``mysql``,
``sqlite``, ``azure``).

The runner satisfies the ``api.runner.Runner`` Protocol and registers the
top-level ``execute_duckdb_build`` function used by ``build_runners.base``
when it detects an acquisition build with ``engine: duckdb``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import logging
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build._errors import FluidUserError, doc_url
from fluid_build._schema_versions import at_least, from_08_on
from fluid_build.api.runner import (
    RunContext,
    RunnerCapability,
    RunPlan,
    RunResult,
    RunState,
    StreamResult,
)
from fluid_build.api.schema import SchemaFingerprint
from fluid_build.api.source import AcquisitionMode
from fluid_build.credentials.host_db_env import ATTACH_HOST_ENV, host_credential_env_suppressed
from fluid_build.providers._duckdb_compat import first_row, json_read, pin_session_zone_to_utc
from fluid_build.providers._duckdb_sandbox import (
    DuckDBAllowlist,
    DuckDBSandboxError,
    confine_declared,
    copy_tmp_path,
    refuse_broad_root,
    secure_duckdb_connect,
    workspace_grant,
)
from fluid_build.providers._duckdb_types import quoted
from fluid_build.providers._object_store_policy import (
    ObjectStoreNotAllowedError,
    check_object_store_location,
)
from fluid_build.providers._sql_safety import (
    build_libpq_dsn,
    build_mysql_dsn,
    mask_dsn_password,
    quote_ansi_string_literal,
    validate_ident,
)
from fluid_build.secrets.errors import SecretPolicyError, SecretRefError
from fluid_build.util.location_scheme import lower_scheme, url_scheme

from .._acquisition_common import (
    begin_acquisition_run,
    emit_start_lineage_event,
    emit_terminal_lineage_event,
    finalize_run_result,
    refused_mode,
    resolve_connection_secrets,
    utc_now_iso,
    write_run_record,
)
from .._fingerprint import fingerprint_from_duckdb_describe
from .._landed_files import landed_files
from .._position import NoPosition, holds_rows_of_others_alone
from .._source_format import (
    check_files,
    no_row_landed,
    stream_address,
    stream_format,
    warn_options_not_read,
)
from . import (
    _declared_types,
    _glue_partitions,
    _late_read,
    _late_values,
    _rows_alone,
    _spellings,
    _whole_numbers,
)
from ._late_csv import CSV_QUOTE

if TYPE_CHECKING:
    from fluid_build.api.state import Cursor
    from fluid_build.iac.providers.aws_layout import GlueLayout

    from .._dlq import DLQWriter
    from .._masking import LandingMasker
    from .._position import Known, Place

LOG = logging.getLogger("fluid.acquire.duckdb")


# ── Object-store credentials (CREATE SECRET) ────────────────────────────


_S3_BOOL_KEYS = {"use_ssl"}
_S3_STR_KEYS = {"endpoint", "region", "url_style", "key_id", "secret", "session_token"}
_AZURE_STR_KEYS = {"account_name", "account_key", "tenant_id", "client_id", "client_secret"}
_GCS_STR_KEYS = {"key_id", "secret"}


def _build_create_secret(scheme: str, cfg: Dict[str, Any]) -> Optional[str]:
    """Render a DuckDB ``CREATE SECRET`` statement for the given scheme.

    Returns ``None`` when no credentials need to be configured. The values
    are passed through ``quote_ansi_string_literal`` so secrets containing
    single quotes (or any other SQL-meta character) cannot break out of
    the literal.
    """
    if not cfg:
        return None
    type_map = {"s3": "s3", "gcs": "gcs", "azure": "azure"}
    duck_type = type_map.get(scheme)
    if duck_type is None:
        return None

    allowed = {
        "s3": _S3_STR_KEYS | _S3_BOOL_KEYS,
        "gcs": _GCS_STR_KEYS,
        "azure": _AZURE_STR_KEYS,
    }[scheme]

    parts: List[str] = []
    endpoint = cfg.get("endpoint")
    if scheme == "s3" and isinstance(endpoint, str) and endpoint.strip():
        from fluid_build.providers._object_store_policy import _hostname

        if cfg.get("url_style") is None and not _is_aws_host(_hostname(endpoint.strip())):
            parts.append("URL_STYLE 'path'")  # a custom endpoint is addressed by path
    for key, value in cfg.items():
        validate_ident(key)
        if key not in allowed:
            continue
        if value is None:
            continue
        if key in _S3_BOOL_KEYS or isinstance(value, bool):
            parts.append(f"{key.upper()} {'true' if value else 'false'}")
        elif key == "url_style":
            # DuckDB reads the style case-sensitively; the check above reads it any case.
            parts.append(f"URL_STYLE {quote_ansi_string_literal(str(value).lower())}")
        else:
            parts.append(f"{key.upper()} {quote_ansi_string_literal(str(value))}")
    if not parts:
        return None
    return (
        f"CREATE OR REPLACE SECRET fluid_{scheme}_secret (TYPE {duck_type}, "
        + ", ".join(parts)
        + ")"
    )


#: An S3 endpoint as DuckDB takes it: a host name or address, with an optional port. DuckDB
#: pastes the text into ``http://<endpoint>/<bucket>/<key>`` unchecked (a scheme is not stripped),
#: and its HTTP client then reads userinfo, percent-encoding and a path out of it, so only these
#: characters are accepted.
_S3_ENDPOINT = re.compile(r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_][A-Za-z0-9._-]*)(?::[0-9]{1,5})?/?")

#: An AWS region name (``eu-north-1``, ``us-gov-west-1``). DuckDB builds ``s3.<region>.amazonaws.com``
#: from it when no endpoint is set, so anything beyond these characters can move the host.
_S3_REGION = re.compile(r"[A-Za-z0-9-]{1,64}")

#: An Azure storage account name. DuckDB builds ``<account>.blob.core.windows.net`` from it.
_AZURE_ACCOUNT = re.compile(r"[a-z0-9]{3,24}")


def refuse_unsafe_s3_region(region: Any) -> None:
    """Refuse a region that is not a plain region name, before it reaches a secret."""
    if region is None or region == "":
        return  # none given: the secret names no region
    if isinstance(region, str) and _S3_REGION.fullmatch(region):
        return
    raise ObjectStoreNotAllowedError(
        what="an S3 region is not a plain region name",
        why=(
            "DuckDB builds the S3 host from the region, so a / @ . or % in it could point the "
            "signed requests at another host."
        ),
        fix="Write the region as letters, digits and hyphens, such as eu-north-1.",
        doc=doc_url(),
    )


def _is_aws_host(host: str) -> bool:
    return host.lower().rstrip(".").endswith((".amazonaws.com", ".amazonaws.com.cn"))


def _unsafe_endpoint_error(what: str, why: str, fix: str) -> Exception:
    return ObjectStoreNotAllowedError(what=what, why=why, fix=fix, doc=doc_url())


def _unplain_endpoint() -> Exception:
    return _unsafe_endpoint_error(
        "the connection.s3.endpoint is not a plain host name or address",
        "DuckDB sends the signed requests to the text as written, and its HTTP client reads "
        "a scheme, userinfo, percent-encoding and a path out of it.",
        "Write the endpoint as text, host or host:port, such as minio:9000.",
    )


def _checked_s3_endpoint_host(endpoint: Any) -> Optional[str]:
    """The host of a ``connection.s3.endpoint``, after the checks; ``None`` when none is set.

    Raises when the endpoint is not text, is not a plain ``host[:port]``, or is a link-local or
    cloud-metadata host (:func:`_refuse_metadata_host`, the rule that guards
    ``AWS_ENDPOINT_URL[_S3]``). An unspecified address (0.0.0.0) is let through as before: it
    reaches loopback, which stays allowed.
    """
    if endpoint is None or (isinstance(endpoint, str) and not endpoint.strip()):
        return None
    import ipaddress

    from fluid_build.providers._object_store_policy import _hostname, _refuse_metadata_host

    # Not ``str(endpoint)``: YAML reads ``endpoint: 2852039166`` as an integer, which DuckDB then
    # reads as the address 169.254.169.254.
    text = endpoint.strip() if isinstance(endpoint, str) else None
    bare_v6 = False
    if text is not None:
        with contextlib.suppress(ValueError):
            bare_v6 = isinstance(ipaddress.ip_address(text), ipaddress.IPv6Address)
    if text is None or (not bare_v6 and _S3_ENDPOINT.fullmatch(text) is None):
        raise _unplain_endpoint()
    if text.startswith("["):
        # A bracketed literal must be a canonical IPv6 address. ``_hostname`` cannot read a
        # leading-zero one (``[::ffff:0169.254.169.254]``) and answers "", which the check below
        # takes for no host, while DuckDB's resolver reads the octet as decimal.
        inner = text[1 : text.find("]")] if "]" in text else ""
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            raise _unplain_endpoint() from None
        host = inner
    else:
        # ``169.254.169.254.`` is the same host to an HTTP client; the resolver check wants no dot.
        host = (text if bare_v6 else _hostname(text)).rstrip(".")
    if not host:
        raise _unplain_endpoint()  # no host read out of it: never a pass
    with contextlib.suppress(ValueError):
        if ipaddress.ip_address(host.strip("[]")).is_unspecified:
            return host
    _refuse_metadata_host(host, "the connection.s3.endpoint names the host")
    return host


def _refuse_unsafe_s3_block(cfg: Dict[str, Any]) -> None:
    """Refuse a ``connection.s3`` block whose endpoint, region or addressing could aim a request
    at another host.

    The endpoint is the contract author's, and every ``s3://bucket/key`` read on the connection is
    a GET to ``<endpoint>/<bucket>/<key>``, so it is held to the rule that holds the environment's
    endpoint (:func:`_checked_s3_endpoint_host`). Loopback, private and
    named hosts (MinIO, LocalStack, a compose service) stay allowed. With virtual-host addressing
    the host is ``<bucket>.<endpoint>``, so a bucket named ``169.254.169.254`` under a wildcard-DNS
    endpoint would reach metadata past the host check: a custom endpoint must use path style
    (:func:`_build_create_secret` sets it when none is given). The region is held to a region name
    (:func:`refuse_unsafe_s3_region`). Runs before the best-effort block of
    :func:`_apply_object_store_secret`, so a refusal is never swallowed.
    """
    refuse_unsafe_s3_region(cfg.get("region"))
    host = _checked_s3_endpoint_host(cfg.get("endpoint"))
    style = cfg.get("url_style")
    if style is not None and not (isinstance(style, str) and style.lower() in ("path", "vhost")):
        raise _unsafe_endpoint_error(
            "the connection.s3.url_style is not path or vhost",
            "DuckDB takes only those two addressing styles.",
            "Write url_style: path.",
        )
    if host is not None and not _is_aws_host(host) and str(style or "path").lower() != "path":
        raise _unsafe_endpoint_error(
            "the connection.s3.url_style is vhost on an endpoint that is not AWS's own",
            "With virtual-host addressing DuckDB connects to <bucket>.<endpoint>, a host this "
            "check does not see, and the bucket name is the contract's.",
            "Write url_style: path (the default for a custom endpoint).",
        )


def _refuse_unsafe_azure_block(cfg: Dict[str, Any]) -> None:
    """Refuse an Azure ``account_name`` that is not a storage account name: DuckDB builds the host from it."""
    name = cfg.get("account_name")
    if name is not None and not (isinstance(name, str) and _AZURE_ACCOUNT.fullmatch(name)):
        raise _unsafe_endpoint_error(
            "the connection.azure.account_name is not a storage account name",
            "DuckDB builds the Azure host from the account name.",
            "Write the account name as 3 to 24 lower-case letters and digits.",
        )


def _apply_object_store_secret(con: Any, ctx: RunContext) -> None:
    """Issue ``CREATE SECRET`` if the contract carries object-store credentials.

    Looks for ``connection.s3`` / ``connection.gcs`` / ``connection.azure``
    blocks. Best-effort: a missing/incompatible duckdb build logs a warning
    and continues so the run can still proceed via env-var fallback. The one
    exception is a metadata host as the S3 endpoint, which is refused.
    """
    raw = dict(ctx.source.connection.raw or {})
    for scheme in ("s3", "gcs", "azure"):
        cfg = raw.get(scheme)
        if not isinstance(cfg, dict):
            continue
        if scheme == "s3":
            _refuse_unsafe_s3_block(cfg)
        elif scheme == "azure":
            _refuse_unsafe_azure_block(cfg)
        try:
            stmt = _build_create_secret(scheme, cfg)
            if stmt is None:
                continue
            con.execute(stmt)
        except Exception as exc:  # noqa: BLE001
            # CodeQL py/clear-text-logging-sensitive-data: DuckDB error
            # messages typically echo the failing statement, which would
            # include the cleartext secret embedded in CREATE SECRET. Log
            # only the scheme + exception class so operators can debug
            # without the secret leaving the process.
            LOG.warning("DuckDB CREATE SECRET (%s) failed: %s", scheme, type(exc).__name__)


_URI_SCHEME_TO_SECRET_TYPE = {
    "s3": "s3",
    "gs": "gcs",
    "gcs": "gcs",
    "azure": "azure",
    "abfss": "azure",
}


def _apply_destination_secret(con: Any, ctx: RunContext, dest_uri: str) -> None:
    """Authenticate the WRITE with the credentials forge resolves from the ambient AWS chain.

    Only reached when the destination is an object store and the contract
    carried no explicit ``connection.<scheme>`` block for it. The chain is the
    same one the IaC planner already used to create the bucket, so this
    authenticates the data write as the same identity that provisioned the
    target rather than introducing a second notion of who we are.

    Best effort, and deliberately so: a secret that cannot be made logs and
    continues, leaving the previous env-var fallback in play.
    """
    check_object_store_location(dest_uri)  # the operator's allow list, before any credential
    scheme = dest_uri.split("://", 1)[0].lower()
    duckdb_type = _URI_SCHEME_TO_SECRET_TYPE.get(scheme)
    # Only S3. DuckDB's `gcs` secret is its S3-compatible one, so
    # an AWS key there is presented to
    # Google: accepted without complaint, then 403 with a misleading message.
    # GCS wants HMAC key_id/secret and Azure wants its own, neither of which
    # this path has, so they keep the previous env-var behaviour rather than
    # being given a credential that cannot work.
    # Compared on `scheme`, not on the duckdb type: detect-secrets reads a
    # `secret*` identifier beside a string literal as a credential assignment,
    # and annotating a non-secret with `allowlist secret` to quiet it teaches
    # the next reader that the pragma means nothing.
    if scheme != "s3":
        return
    # An explicit block in the contract wins; do not overwrite it.
    raw = dict(ctx.source.connection.raw or {})
    if isinstance(raw.get(duckdb_type), dict):
        return
    create_s3_secret(con, region=_destination_region(ctx))


def _bucket_of(location: Any) -> Optional[str]:
    text = lower_scheme(location) if isinstance(location, str) else ""
    if not text.startswith("s3://"):
        return None
    return text[len("s3://") :].split("/", 1)[0] or None


def _apply_source_secrets(con: Any, ctx: RunContext, dest_uri: Optional[str]) -> None:
    """Sign the reads of an ``s3://`` source with the credentials forge resolves.

    The reads of a source that names an S3 object and carries no ``connection.s3`` block used to
    be signed by the credential chain the DuckDB ``aws`` extension set up on load. That extension
    is never loaded now, so each source bucket gets a secret scoped to it. Not when the build
    writes to S3: the destination's secret then covers every ``s3://`` URL and carries the
    binding's region, and a scoped secret of its own would take the source's reads away from it
    with another region. The source is what the allow list checked: its URI, or its streams when
    there is no URI.
    """
    if _bucket_of(dest_uri) is not None:
        return
    raw = dict(ctx.source.connection.raw or {})
    if isinstance(raw.get("s3"), dict):
        return
    uri = ctx.source.connection.uri
    locations = [uri] if uri else list(ctx.source.streams or [])
    buckets: List[str] = []
    for location in locations:
        bucket = _bucket_of(location)
        if bucket and bucket not in buckets:
            buckets.append(bucket)
    for n, bucket in enumerate(buckets):
        # The trailing slash: a scope is a string prefix on DuckDB 1.5, and ``s3://garden`` would
        # also answer for ``s3://garden-evil``.
        create_s3_secret(con, scope=f"s3://{bucket}/", name=f"__fluid_src_{n}")


#: Where an S3 secret sends its requests when no override is in force.
_AWS_S3_ENDPOINT = "s3.amazonaws.com"

#: The AWS SDKs' endpoint-override variables, the service-specific one first
#: (AWS SDKs and Tools reference guide, "Service-specific endpoints").
_S3_ENDPOINT_ENV_VARS = ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL")


def _s3_endpoint_override() -> List[str]:
    """``CREATE SECRET`` parts for an ``AWS_ENDPOINT_URL[_S3]`` override, else ``[]``.

    boto3 and the OpenTofu ``hashicorp/aws`` provider both honour these
    variables, and they are how an S3-compatible store (MinIO, moto) stands in
    for S3. DuckDB's own credential chain did not read them (measured
    on duckdb 1.5.5: the secret kept ``endpoint=s3.amazonaws.com``), so with
    the variable set ``fluid apply`` provisioned the bucket in the emulator
    while the rows went to AWS. ODCS names the same knob ``endpointUrl`` on an
    ``s3`` server for the same reason.

    ``AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true`` turns the override off, as it
    does in the SDKs. Path-style addressing unless the host is AWS's own: an
    S3-compatible store rarely has the wildcard DNS virtual-hosted style needs.
    """
    from urllib.parse import urlparse

    if os.environ.get("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "").strip().lower() == "true":
        return []
    raw = next(
        (
            os.environ[var].strip()
            for var in _S3_ENDPOINT_ENV_VARS
            if os.environ.get(var, "").strip()
        ),
        "",
    )
    if not raw:
        return []
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or "@" in parsed.netloc:
        # Not echoed: a URL carrying userinfo would put a password in the log.
        LOG.warning("AWS_ENDPOINT_URL override ignored: not an http(s) URL naming a host")
        return []
    parts = [
        f"ENDPOINT {quote_ansi_string_literal(parsed.netloc)}",
        f"USE_SSL {'true' if parsed.scheme == 'https' else 'false'}",
    ]
    if not parsed.hostname.lower().endswith(".amazonaws.com"):
        parts.append("URL_STYLE 'path'")
    return parts


@dataclass
class ObjectStoreEndpointError(FluidUserError):
    """An ``AWS_ENDPOINT_URL`` override is set, but DuckDB could not be pointed at it."""

    code: str = "ObjectStoreEndpointError"


@dataclass
class UnreadableLocationError(FluidUserError):
    """A ``location.path`` names a URL scheme this runner neither reads nor writes."""

    code: str = "UnreadableLocationError"


def create_s3_secret(
    con: Any,
    *,
    region: Optional[str] = None,
    scope: Optional[str] = None,
    name: str = "__fluid_dest",
) -> bool:
    """Authenticate DuckDB's S3 access with the credentials forge resolves.

    The one place this runner, and every other DuckDB caller that reads or
    writes the S3 objects it lands (the embedded-SQL build path), creates the
    ``TYPE s3`` secret. forge reads the AWS chain itself
    (:func:`fluid_build.providers._s3_credentials.resolve_s3_credentials`) and writes the keys
    into the secret, so the connection loads ``httpfs`` and never the ``aws`` extension.
    ``region`` is the binding's ``location.region``, else the ambient one; ``scope`` limits the
    secret to one ``s3://bucket`` so a build reading two buckets in two regions signs each with
    its own region. Returns whether the secret was created; a failure is logged and swallowed,
    as it always was, leaving the env-var fallback in play.

    Except with an endpoint override (``AWS_ENDPOINT_URL[_S3]``): the secret is
    the only thing that points DuckDB at the S3-compatible store, so without it
    the reads and writes that follow go to AWS itself, with whatever
    credentials the environment holds. That raises
    :class:`ObjectStoreEndpointError` instead.
    """
    from fluid_build.providers._s3_credentials import resolve_s3_credentials

    refuse_unsafe_s3_region(region)  # outside the best-effort block below: never swallowed
    endpoint = _s3_endpoint_override()
    resolved = resolve_s3_credentials()
    parts = ["TYPE s3"]
    if resolved.signed:
        parts.append(f"KEY_ID {quote_ansi_string_literal(str(resolved.key_id))}")
        parts.append(f"SECRET {quote_ansi_string_literal(str(resolved.secret))}")
        if resolved.session_token:
            parts.append(f"SESSION_TOKEN {quote_ansi_string_literal(resolved.session_token)}")
    # The binding's region first. An ambient region is the operator's, not the contract's, and
    # is left out when it is not a region name.
    ambient = resolved.region if resolved.region and _S3_REGION.fullmatch(resolved.region) else None
    chosen = region or ambient
    if chosen:
        # quote_ansi_string_literal, not an f-string: `region` is contract input
        # and this is SQL. Interpolating it raw let a schema-valid contract run
        # stacked statements here — ATTACH, COPY out, LOAD an extension — and it
        # runs before any data moves. The neighbouring CREATE SECRET path was
        # already hardened against exactly this.
        parts.append(f"REGION {quote_ansi_string_literal(str(chosen))}")
    # The endpoint is always named: left out, DuckDB takes it from the DUCKDB_S3_ENDPOINT and
    # DUCKDB_S3_USE_SSL variables httpfs reads when it loads, and the keys would go wherever
    # they point. Only AWS_ENDPOINT_URL[_S3] (the operator's, as the SDKs read it) moves it.
    parts.extend(
        endpoint or [f"ENDPOINT {quote_ansi_string_literal(_AWS_S3_ENDPOINT)}", "USE_SSL true"]
    )
    if scope:
        parts.append(f"SCOPE {quote_ansi_string_literal(str(scope))}")
    failure = None
    try:
        con.execute(f"CREATE OR REPLACE SECRET {validate_ident(name)} (" + ", ".join(parts) + ")")
    except Exception as exc:  # noqa: BLE001
        # Never log `exc` itself: DuckDB echoes the failing statement, which
        # is a CREATE SECRET holding the keys. And log the literal scheme rather than any
        # `secret*` identifier: CodeQL's py/clear-text-logging-sensitive-data
        # treats one as sensitive BY NAME, so logging it is a high-severity
        # finding even when its value is the string "s3". The source-side
        # handler above logs `scheme` for exactly this reason.
        failure = type(exc).__name__
        LOG.warning("DuckDB destination CREATE SECRET (%s) failed: %s", "s3", failure)
    if failure is None:
        return True
    if endpoint:
        # Raised outside the handler: raised inside it, the DuckDB error (whose text can echo the
        # statement and its keys) would stay reachable as ``__context__``.
        raise ObjectStoreEndpointError(
            what=("AWS_ENDPOINT_URL is set, but DuckDB's S3 access could not be pointed at it"),
            why=(
                f"CREATE SECRET failed ({failure}), and that secret is what "
                "carries the endpoint: without it every read and write would go to AWS "
                "itself instead of the store the endpoint names."
            ),
            fix=(
                "Make the DuckDB httpfs extension loadable here (install it "
                "while online, or set a local extension_directory), or unset "
                "AWS_ENDPOINT_URL / AWS_ENDPOINT_URL_S3 to use AWS."
            ),
            doc=doc_url(),
        )
    return False


def attach_object_store(
    con: Any,
    uri: str,
    *,
    region: Optional[str] = None,
    scope: Optional[str] = None,
    name: str = "__fluid_dest",
) -> None:
    """Make ``uri`` readable and writable on ``con``: extensions, then credentials.

    The extensions are the ones this runner loads for the same URI
    (:func:`_required_extensions`); the credentials are
    :func:`create_s3_secret`, and only for ``s3://``, for the
    reason :func:`_apply_destination_secret` gives for GCS and Azure.
    """
    # The operator's allow list, before an extension is loaded or a credential is made.
    check_object_store_location(uri)
    for ext in _required_extensions("filesystem", uri):
        try:
            con.execute(f"INSTALL {ext}")
            con.execute(f"LOAD {ext}")
        except Exception as exc:  # noqa: BLE001
            LOG.warning("DuckDB extension load failed (%s): %s", ext, type(exc).__name__)
    if uri.lower().startswith("s3://"):
        create_s3_secret(con, region=region, scope=scope, name=name)


# ── Reader dispatch ──────────────────────────────────────────────────────


def _csv_options_clause(opts: Dict[str, Any]) -> str:
    """Render DuckDB ``read_csv_auto`` options.

    Option keys are validated as identifiers (no quoting, no spaces);
    string values are properly single-quote-escaped using
    ``quote_ansi_string_literal``. Booleans and numerics are rendered literal.
    """
    parts: List[str] = []
    for k, v in opts.items():
        validate_ident(k)  # option keys must be plain identifiers
        if isinstance(v, bool):
            parts.append(f"{k}={'true' if v else 'false'}")
        elif isinstance(v, (int, float)):
            parts.append(f"{k}={v}")
        elif isinstance(v, str):
            parts.append(f"{k}={quote_ansi_string_literal(v)}")
        else:
            # JSON-y nested values not supported in this pass.
            continue
    return ", " + ", ".join(parts) if parts else ""


def _build_select_for_filesystem(uri: str, fmt: str, opts: Dict[str, Any]) -> str:
    """Build a SELECT against a filesystem source.

    URIs go through ``quote_ansi_string_literal`` so a malicious URI containing
    a single quote can't break out of the string literal and inject SQL.
    """
    fmt = (fmt or "csv").lower()
    quoted_uri = quote_ansi_string_literal(uri)
    codec = _codec_of(uri)
    # DuckDB 1.5 knows the ending in small letters only, 2.0 in any.
    named = {"compression": codec} if codec and not uri.endswith(tuple(_CODEC_BY_EXTENSION)) else {}
    if fmt == "csv":
        return f"SELECT * FROM read_csv_auto({quoted_uri}{_csv_options_clause({**named, **opts})})"
    if fmt == "parquet":
        return f"SELECT * FROM read_parquet({quoted_uri})"
    if fmt in ("json", "ndjson"):
        return f"SELECT * FROM read_json_auto({quoted_uri}{_csv_options_clause(named)})"
    raise ValueError(f"unsupported reader.format for filesystem: {fmt}")


def _postgres_attach_sql(connection: Dict[str, Any], *, alias: str) -> str:
    """``ATTACH '<libpq dsn>' AS <alias> (TYPE postgres, SECRET <alias>, READ_ONLY)``.

    DuckDB 1.5's ``postgres_scan(dsn, schema, table)`` is gone from DuckDB 2.0's
    postgres extension; ``ATTACH`` works on both. ``READ_ONLY`` refuses a write
    through the attached catalog (``INSERT``, ``CREATE``) and runs the
    connection in a read-only transaction, but it is no write barrier:
    ``postgres_execute`` sends its SQL to the server, which can end that
    transaction (a ``COMMIT``) and then write. Only the engine's own SQL runs on
    this connection. The DSN is the shared :func:`build_libpq_dsn` one (control
    characters and a non-numeric port refused), one SQL literal at the boundary.
    ``SECRET <alias>`` names the empty secret :func:`_empty_secret_sql` makes.
    """
    alias = validate_ident(alias)
    dsn = build_libpq_dsn(connection, database_key="dbname")
    return (
        f"ATTACH {quote_ansi_string_literal(dsn)} AS {alias} "
        f"(TYPE postgres, SECRET {alias}, READ_ONLY)"
    )


def _empty_secret_sql(secret_type: str, *, alias: str) -> str:
    """``CREATE TEMPORARY SECRET <alias> (TYPE postgres|mysql)``: empty, the DSN carries the credentials.

    Without a secret named in the ``ATTACH``, the postgres and mysql extensions
    look for a default one in every secret storage, and the persistent storage
    the sandbox turns off answers ``Unknown secret storage found: 'local_file'``
    (DuckDB 1.5 and 2.0 alike), so no postgres or mysql source could attach. A
    temporary secret lives in memory, on this connection only.
    """
    if secret_type not in ("postgres", "mysql"):
        raise ValueError(f"no attach secret for a {secret_type!r} source")
    return f"CREATE TEMPORARY SECRET {validate_ident(alias)} (TYPE {secret_type})"


def _mysql_attach_sql(connection: Dict[str, Any], *, alias: str) -> str:
    """``ATTACH '<mysql dsn>' AS <alias> (TYPE mysql, SECRET <alias>, READ_ONLY)``.

    mysql_scanner's own DSN syntax, not libpq's: libpq quoting let a value with
    a space add ``socket=`` or ``ssl_key=``, and a ``?`` turn the rest into URI
    options. :func:`build_mysql_dsn` double-quotes each value and refuses a
    ``?``, a ``/`` in the host and a control character. The extension type is
    ``mysql`` for a MariaDB upstream too. ``SECRET <alias>`` names the empty
    secret :func:`_empty_secret_sql` makes; ``READ_ONLY``, as a postgres source
    is attached, since acquisition only reads.
    """
    alias = validate_ident(alias)
    dsn = build_mysql_dsn(connection, database_key="database")
    return (
        f"ATTACH {quote_ansi_string_literal(dsn)} AS {alias} "
        f"(TYPE mysql, SECRET {alias}, READ_ONLY)"
    )


def _build_select_for_postgres(stream: str, *, alias: str) -> str:
    """``SELECT * FROM <alias>.<schema>.<table>`` over the ``ATTACH``-ed postgres source.

    ``DuckdbRunner._attach_external_databases`` attaches it first
    (:func:`_postgres_attach_sql`). Schema and table are validated as
    identifiers, so ``stream='x; DROP TABLE y'`` is rejected at build time; a
    bare ``"table"`` is read from ``public``.
    """
    if "." in stream:
        schema, table = stream.split(".", 1)
    else:
        schema, table = "public", stream
    alias = validate_ident(alias)
    schema = validate_ident(schema)
    table = validate_ident(table)
    return f"SELECT * FROM {alias}.{schema}.{table}"


#: How an ``ATTACH``-ed Postgres catalog types an enum column, ``ENUM('a', 'b')``,
#: or an array of one, ``ENUM('a', 'b')[]``. Group 1 is the array suffix.
_ENUM_TYPE = re.compile(r"ENUM\(.*\)((?:\[\])*)", re.DOTALL)


def _postgres_enums_as_varchar(con: Any, select_sql: str) -> str:
    """``select_sql`` with each enum column read as ``VARCHAR`` (an enum array as ``VARCHAR[]``).

    ``postgres_scan``, which read a Postgres source until DuckDB 2.0 dropped
    it, typed an enum column ``VARCHAR``; the ``ATTACH``-ed catalog types it
    ``ENUM(...)``. Read as before, an enum column is no type change to the
    declared schema the gate compares, a ``range`` gate compares it as text
    rather than in declaration order, and it lands as the text it always did.
    The same ``SELECT * REPLACE`` the masking projection uses.
    """
    replaced = []
    for row in con.execute(f"DESCRIBE {select_sql}").fetchall():
        match = _ENUM_TYPE.fullmatch(str(row[1]))
        if match:
            ident = '"' + str(row[0]).replace('"', '""') + '"'
            replaced.append(f"CAST({ident} AS VARCHAR{match.group(1)}) AS {ident}")
    if not replaced:
        return select_sql
    return f"SELECT * REPLACE ({', '.join(replaced)}) FROM ({select_sql})"


def _build_select_for_mysql(connection: Dict[str, Any], stream: str, *, alias: str) -> str:
    """Read from MySQL via the duckdb ``mysql`` extension.

    Requires the ``ATTACH`` of :func:`_mysql_attach_sql` on the same
    connection (``DuckdbRunner._attach_external_databases`` makes it).

    The ``alias`` is per-build (derived from the build_id) so a contract
    with two mysql sources doesn't collide on a hardcoded ``mysql_db``
    name. Validated as a SQL identifier before composition.

    Stream parsing follows postgres: ``"db.table"`` splits into
    schema/table; a bare ``"table"`` falls back to the connection's
    ``database`` (mysql collapses schema/database into one namespace,
    so ``<alias>.<dbname>.<table>`` is the correct reference shape).
    """
    if "." in stream:
        schema, table = stream.split(".", 1)
    else:
        schema, table = connection.get("database") or "", stream
    if not schema:
        raise ValueError(
            "mysql stream must include schema (``<database>.<table>``) "
            "OR the contract must declare connection.database"
        )
    alias = validate_ident(alias)
    schema = validate_ident(schema)
    table = validate_ident(table)
    return f"SELECT * FROM {alias}.{schema}.{table}"


def _build_select_for_sqlite(connection: Dict[str, Any], stream: str, *, alias: str) -> str:
    """Read from SQLite via the duckdb ``sqlite`` extension.

    Mirrors the mysql attach-then-reference pattern.
    ``ATTACH '<path>' AS <alias> (TYPE sqlite, READ_ONLY)`` exposes the database;
    we then SELECT against ``<alias>.<table>``. SQLite has no schema
    layer, so the stream is just ``<table>`` (or ``main.<table>``).
    """
    if "." in stream:
        schema, table = stream.split(".", 1)
        if schema not in ("main", ""):
            # SQLite only has the ``main`` schema and ``temp``;
            # anything else suggests a misconfigured contract.
            raise ValueError(f"sqlite stream schema must be 'main' or omitted, got {schema!r}")
    else:
        table = stream
    alias = validate_ident(alias)
    table = validate_ident(table)
    return f"SELECT * FROM {alias}.{table}"


def _mysql_alias_for_build(build_id: str) -> str:
    """Derive a per-build ATTACH alias for the mysql extension.

    Two contracts (or two builds in one contract) targeting different
    mysql sources used to collide on a hardcoded ``mysql_db`` alias.
    Now each build gets ``mysql_<sanitized_build_id>``, validated as
    a SQL identifier so it composes safely into the ATTACH statement.
    """
    safe = re.sub(r"[^A-Za-z0-9_]", "_", build_id) or "default"
    candidate = f"mysql_{safe}"
    return validate_ident(candidate)


def _postgres_alias_for_build(build_id: str) -> str:
    """Per-build ATTACH alias for postgres — same pattern as mysql."""
    safe = re.sub(r"[^A-Za-z0-9_]", "_", build_id) or "default"
    candidate = f"postgres_{safe}"
    return validate_ident(candidate)


def _sqlite_alias_for_build(build_id: str) -> str:
    """Per-build ATTACH alias for sqlite — same pattern as mysql."""
    safe = re.sub(r"[^A-Za-z0-9_]", "_", build_id) or "default"
    candidate = f"sqlite_{safe}"
    return validate_ident(candidate)


def _build_select_for_http(uri: str, fmt: str, opts: Dict[str, Any]) -> str:
    return _build_select_for_filesystem(uri, fmt or "csv", opts)


# ── Destination dispatch ─────────────────────────────────────────────────


@dataclass(frozen=True)
class PartitionedWrite:
    """How a stream lands in a partitioned table: its keys, and whether it appends."""

    keys: Tuple[str, ...]
    append: bool = False
    file_stem: str = "data"


#: The codec DuckDB picks for a CSV or JSON write from the end of the path it writes, by
#: extension and ignoring case (probed with DuckDB 2.0: ``.gz`` and ``.zst``, and no other).
_CODEC_BY_EXTENSION = {".gz": "gzip", ".zst": "zstd"}


def _codec_of(path: str) -> Optional[str]:
    """The codec a landed file at ``path`` is written in, or None for plain text."""
    return _CODEC_BY_EXTENSION.get(os.path.splitext(os.fspath(path))[1].lower())


def _build_copy_destination(
    out_path: str,
    fmt: str,
    partitioned: Optional[PartitionedWrite] = None,
    compression_from: Optional[str] = None,
) -> str:
    """COPY ... TO '<path>' (FORMAT <fmt>).

    ``compression_from`` is the path the file will have once it is landed, for a write to a
    temp file renamed over it. DuckDB takes the codec of a CSV or JSON write from the extension
    of the path it writes, and a temp name ends in ``.fluid-append``, so without it a landed
    ``x.csv.gz`` would hold plain text. A ``.gz`` path writes gzip and a ``.zst`` path writes
    zstd (``COMPRESSION``); Parquet is unaffected, its codec is an option and not the extension.

    The output path is passed through ``quote_ansi_string_literal`` so a path
    containing a single quote can't escape the literal and inject SQL.

    With ``partitioned`` the path is a directory and DuckDB writes the Hive
    layout under it, ``<key>=<value>/`` per key, the partition columns kept out
    of the files (DuckDB's partitioned writes). A full refresh rewrites each
    partition it writes under one fixed name, ``<file_stem>_0``, so a second run
    replaces those files and leaves partitions it did not write alone, as forge's
    Spark runner overwrites the partitions it computes (``overwritePartitions``);
    ``append`` gives each file a new uuid name instead. Both work on S3, where
    DuckDB cannot delete a directory (measured with DuckDB 1.5.1 against moto).
    """
    fmt = (fmt or "parquet").lower()
    quoted_path = quote_ansi_string_literal(out_path)
    if fmt == "parquet":
        options = "FORMAT 'parquet'"
    elif fmt == "csv":
        options = "FORMAT 'csv', HEADER"
    elif fmt in ("json", "ndjson"):
        options = "FORMAT 'json'"
    else:
        raise ValueError(f"unsupported sink format: {fmt}")
    codec = _codec_of(compression_from) if compression_from is not None else None
    if codec is not None and fmt != "parquet":
        options += f", COMPRESSION '{codec}'"
    if partitioned is not None and partitioned.keys:
        # Quoted: a key may be a word DuckDB reserves (``order``, ``group``).
        keys = ", ".join(f'"{validate_ident(key)}"' for key in partitioned.keys)
        options += f", PARTITION_BY ({keys})"
        if partitioned.append:
            options += ", APPEND, RETURN_FILES"  # which rows are this run's: _cursor_after_run
        else:
            # The stem is letters, digits, ``_``, ``.`` and ``-``; ``{i}`` is DuckDB's.
            stem = re.sub(r"[^A-Za-z0-9_.-]", "_", partitioned.file_stem) or "data"
            options += f", OVERWRITE_OR_IGNORE, FILENAME_PATTERN '{stem}_{{i}}'"
    return f"COPY ({{select}}) TO {quoted_path} ({options})"


#: The reader that reads a sink format back, for the union rewrite of an appended file.
#: json is read with the expose's declared column types, never re-inferred.
_SINK_READERS = {
    "parquet": "read_parquet",
    "csv": "read_csv",
    "json": "read_json",
    "ndjson": "read_json",
}

_JSON_INT_TYPES = {
    "tinyint": "TINYINT",
    "smallint": "SMALLINT",
    "int2": "SMALLINT",
    "int": "INTEGER",
    "integer": "INTEGER",
    "int4": "INTEGER",
    "int32": "INTEGER",
    "bigint": "BIGINT",
    "long": "BIGINT",
    "longint": "BIGINT",
    "int8": "BIGINT",
    "int64": "BIGINT",
}
_JSON_SIMPLE_TYPES = {
    **dict.fromkeys(
        ("string", "text", "varchar", "nvarchar", "char", "nchar", "character", "clob"), "VARCHAR"
    ),
    **_JSON_INT_TYPES,
    # ``float`` is a 64-bit double here, as in the AWS planner; only the explicitly narrow
    # names are 32-bit.
    **dict.fromkeys(("float4", "float32", "real"), "FLOAT"),
    **dict.fromkeys(("float", "double", "float8", "float64", "double precision"), "DOUBLE"),
    **dict.fromkeys(("boolean", "bool"), "BOOLEAN"),
    "date": "DATE",
    "time": "TIME",
    "uuid": "UUID",
    **dict.fromkeys(("timestamp", "datetime", "timestamp_ntz", "timestampntz"), "TIMESTAMP"),
    **dict.fromkeys(("timestamptz", "timestamp_tz", "timestamp_ltz"), "TIMESTAMPTZ"),
}


@dataclass
class JsonAppendSchemaError(FluidUserError):
    """``incremental_append`` to a json sink needs the expose's declared column types."""

    code: str = "incremental_append_json_needs_schema"


def _json_column_type(column: str, declared: str) -> str:
    """The DuckDB type of a declared FLUID column type, or a refusal (never a guess)."""
    from fluid_build.util.column_type import split_type_params

    base, params = split_type_params(str(declared).lower())
    base = " ".join(base.split())
    if base in ("decimal", "dec", "numeric", "number"):
        match = re.fullmatch(r"\s*(\d{1,2})\s*(?:,\s*(\d{1,2})\s*)?", params or "")
        if match and int(match.group(1)) <= 38 and int(match.group(2) or 0) <= int(match.group(1)):
            return f"DECIMAL({int(match.group(1))},{int(match.group(2) or 0)})"
    elif params is None and base in _JSON_SIMPLE_TYPES:
        return _JSON_SIMPLE_TYPES[base]
    elif params is not None and base in ("varchar", "char", "nvarchar", "nchar", "string"):
        return "VARCHAR"
    elif base == "timestamp with time zone":
        return "TIMESTAMPTZ"
    elif base == "timestamp without time zone":
        return "TIMESTAMP"
    raise JsonAppendSchemaError(
        what=f"incremental_append to a json sink cannot read column '{column}' back as {declared}",
        why=(
            "DuckDB's COPY cannot append to one file, so the runner rewrites it, and it reads "
            "the old rows with the declared column types rather than re-inferring them. This "
            "type has no DuckDB type the runner is sure of."
        ),
        fix="Declare the column as string, a number, boolean, date, time, timestamp or "
        "decimal(p,s), or land to parquet or csv.",
        doc=doc_url(),
        code="incremental_append_json_unmapped_type",
    )


def _json_append_to_local_file(ctx: RunContext, streams: List[str], partition_by: Any) -> bool:
    """Whether this run appends to a local json/ndjson file, the one case that rewrites it
    (and so needs declared types). An object store, a staged BigQuery/Databricks file and a
    partitioned table do not go through the union rewrite."""
    fmt = (ctx.sink.format or "parquet").lower()
    if (
        ctx.source.mode is not AcquisitionMode.INCREMENTAL_APPEND
        or fmt not in ("json", "ndjson")
        or partition_by
        or _bigquery_target(ctx) is not None
        or _is_databricks_binding(ctx)
    ):
        return False
    out_dir = Path(ctx.workdir) / "out"
    try:
        return not any(
            _is_remote_uri(_resolve_destination_path(ctx, s, fmt, out_dir)) for s in streams
        )
    except OSError:
        # Resolving a destination creates its directory; if it cannot, the run's own
        # per-stream handling reports it, and this early check stays out of the way.
        return False


def _json_append_columns(ctx: RunContext) -> Dict[str, str]:
    """``{column: DuckDB type}`` for the expose a json ``incremental_append`` lands."""
    expose = _build_expose(ctx) or {}
    contract = expose.get("contract") if isinstance(expose.get("contract"), dict) else {}
    columns = {
        str(c["name"]): _json_column_type(str(c["name"]), c.get("type") or "")
        for c in (contract.get("schema") or [])
        if isinstance(c, dict) and c.get("name")
    }
    if not columns:
        raise JsonAppendSchemaError(
            what="incremental_append to a json sink needs the expose to declare contract.schema",
            why=(
                "DuckDB's COPY cannot append to one file, so each run rewrites it with the old "
                "rows read back. Without declared column types a timestamp, a decimal or a "
                "zero-padded id would be re-inferred and changed."
            ),
            fix="Declare the expose's contract.schema (name and type per column), or land to "
            "parquet or csv.",
            doc=doc_url(),
            where=str(expose.get("exposeId") or ""),
        )
    return columns


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        # Cleanup is best effort: a temp that is already gone, or cannot be removed, must
        # not replace the error (or the result) of the rewrite that is being cleaned up after.
        pass


def _fsync_path(path: str) -> None:
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: str) -> None:
    """Make the rename durable. Best effort: the file is already replaced when this runs,
    so no failure here (Windows cannot open a directory; a file system may not sync one)
    may fail the run, and a retry would append the same rows again."""
    if os.name == "nt":
        return
    try:
        fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        LOG.debug("duckdb.append.dir_fsync_failed errno=%s", exc.errno)
    finally:
        os.close(fd)


#: Stale run-named temps (a hard kill leaves one) are removed after this long.
_STALE_TEMP_SECONDS = 24 * 3600


def _remove_stale_temps(path: str) -> None:
    """Remove ``.<name>.<token>.fluid-append`` files of THIS target, older than a day.

    Only that exact name shape, only regular files (never a link or a directory), one
    ``os.unlink`` each."""
    head, name = os.path.split(os.fspath(path))
    shape = re.compile(r"\." + re.escape(name) + r"\.[A-Za-z0-9_.-]+\.fluid-append")
    cutoff = time.time() - _STALE_TEMP_SECONDS
    try:
        entries = os.listdir(head or ".")
    except OSError:
        return
    for entry in entries:
        if not shape.fullmatch(entry):
            continue
        candidate = os.path.join(head, entry)
        try:
            info = os.lstat(candidate)
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                os.unlink(candidate)
        except OSError:
            continue


def _append_tmp_path(path: str, run_id: Optional[str] = None) -> str:
    """The temp file of one union rewrite, beside ``path``: unique, so overlapping runs
    never share (and never unlink) each other's in-flight file. A run's name is derived from
    its run id, so the sandbox can grant exactly that path before the connection locks."""
    head, name = os.path.split(os.fspath(path))
    token = re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id)) if run_id else uuid.uuid4().hex
    return os.path.join(head, f".{name}.{token}.fluid-append")


@dataclass
class AppendLockError(FluidUserError):
    """The lock on a landed file could not be taken."""

    code: str = "incremental_append_lock_unavailable"


#: How long a Windows run waits for another run's rewrite of the same file.
_LOCK_TIMEOUT_SECONDS = 600.0


def _lock_dir_for(ctx: RunContext) -> str:
    """Where this project's rewrite locks live: ``<workdir>/.fluid/locks``."""
    return os.path.join(str(ctx.workdir), ".fluid", "locks")


def _private_dir(path: str) -> str:
    """``path`` as a directory only this user can use: created 0o700, not a link, ours."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise AppendLockError(
            what=f"the lock directory {path} is a link or not a directory",
            why="A lock under a link could be placed where another user chooses.",
            fix="Remove it, so the runner can create its own.",
            doc=doc_url(),
        )
    if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise AppendLockError(
            what=f"the lock directory {path} is not private to this user",
            why="Another user could hold or replace the locks that order rewrites of a file.",
            fix="Remove it, so the runner can create its own.",
            doc=doc_url(),
        )
    return path


def _locks_dir(lock_dir: Optional[str]) -> str:
    if lock_dir:
        return _private_dir(lock_dir)
    who = str(os.getuid()) if hasattr(os, "getuid") else re.sub(r"\W", "_", os.getlogin())
    return _private_dir(os.path.join(tempfile.gettempdir(), f"fluid-locks-{who}"))


@contextlib.contextmanager
def _target_lock(path: str, lock_dir: Optional[str] = None) -> Any:
    """An exclusive lock on ``path`` for a whole read-modify-write of it.

    The lock file is named by the sha256 of the target's real path and lives outside the
    output directory. POSIX ``flock`` on a descriptor of its own, so two threads of one
    process exclude each other too; Windows ``msvcrt.locking`` on one byte, retried up
    to :data:`_LOCK_TIMEOUT_SECONDS`. The lock is on the open descriptor, so a leftover
    lock file blocks nobody. Take the main file's lock before the side file's, never
    the reverse.
    """
    key = hashlib.sha256(os.path.realpath(path).encode("utf-8")).hexdigest()
    lock_path = os.path.join(_locks_dir(lock_dir), key + ".lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if os.name == "nt":  # pragma: no cover - exercised on Windows only
            import msvcrt

            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise AppendLockError(
                            what=f"another run kept {path} locked for {_LOCK_TIMEOUT_SECONDS:.0f}s",
                            why="Rewrites of one file run one at a time.",
                            fix="Wait for the other run, or stop it, then run again.",
                            doc=doc_url(),
                        ) from None
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":  # pragma: no cover
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)  # closing releases a flock


def _appends_to_file(ctx: RunContext, out_path: str, fmt: str, partitioned: Any) -> bool:
    """Whether this stream appends to a local single file that already holds rows.

    Only ``incremental_append`` to one existing local file: a full refresh, a
    partitioned table (it appends by new file), an object store and a staged
    BigQuery/Databricks file keep writing as before.
    """
    return (
        ctx.source.mode is AcquisitionMode.INCREMENTAL_APPEND
        and partitioned is None
        and (fmt or "parquet").lower() in _SINK_READERS
        and not _is_remote_uri(out_path)
        and _bigquery_target(ctx) is None
        and not _is_databricks_binding(ctx)
        and Path(out_path).is_file()
    )


def _union_select(
    con: Any,
    out_path: str,
    fmt: str,
    new_relation: str,
    json_columns: Optional[Dict[str, str]] = None,
    declared_columns: Sequence[str] = (),
    stops: bool = True,
    newer: bool = True,
) -> str:
    """The SELECT of ``out_path``'s rows plus those of ``new_relation``. Every typed
    refusal a rewrite can raise (undeclared json columns, a parquet column of
    ``declared_columns`` that an earlier run wrote with another type, and with ``stops`` any
    value that would change, of ``declared_columns`` a new one only with ``newer``) is raised here,
    before anything is written."""
    fmt = (fmt or "parquet").lower()
    path = quote_ansi_string_literal(out_path)
    if fmt == "csv":
        # Text round-trips as text: ``007`` and ``01234`` must not come back as integers.
        old = f"SELECT * FROM read_csv({path}, all_varchar = true, {_CSV_AS_WRITTEN})"
        names = [d[0] for d in con.execute(f"SELECT * FROM {new_relation} LIMIT 0").description]
        cols = ", ".join(
            f'CAST("{n.replace(chr(34), chr(34) * 2)}" AS VARCHAR) AS "{n.replace(chr(34), chr(34) * 2)}"'
            for n in names
        )
        new = f"SELECT {cols} FROM {new_relation}"
    elif fmt in ("json", "ndjson"):
        declared = json_columns or {}
        names = [d[0] for d in con.execute(f"SELECT * FROM {new_relation} LIMIT 0").description]
        unknown = [n for n in names if n not in declared]
        if unknown:
            raise JsonAppendSchemaError(
                what=f"column '{unknown[0]}' is landed but not declared in contract.schema",
                why="The old rows are read back by the declared columns, so an undeclared "
                "column would be dropped from the file.",
                fix="Declare every landed column in the expose's contract.schema.",
                doc=doc_url(),
                code="incremental_append_json_undeclared_column",
            )
        # A column the old file holds and the schema no longer declares would be dropped by
        # the typed read below: refuse before the file is rewritten (names only; the types
        # always come from the declaration).
        try:
            old_file = f"read_json_auto({path})"
            described = con.execute(f"DESCRIBE SELECT * FROM {old_file}").fetchall()
            old_names = [] if _holds_no_row(con, old_file) else [row[0] for row in described]
        except Exception:  # noqa: BLE001 - an unreadable old file: the read below decides
            old_names = []
        dropped = [n for n in old_names if n not in declared]
        if dropped:
            raise JsonAppendSchemaError(
                what=f"the file already holds column '{dropped[0]}', which contract.schema does not declare",
                why="The old rows are read back by the declared columns, so the rewrite would "
                "silently drop that column from every earlier row.",
                fix="Declare the column in the expose's contract.schema, or move the file aside.",
                doc=doc_url(),
                code="incremental_append_json_undeclared_column",
            )
        # Each of these is written back as it is in the file, beside the new values as JSON.
        described = con.execute(f"DESCRIBE SELECT * FROM {new_relation}").fetchall()
        new_types = {str(row[0]): str(row[1]) for row in described}
        kept = _declared_types.kept_as_they_are(con, path, declared, new_types)
        read_as = {**declared, **dict.fromkeys(kept, "JSON")}
        spec = ", ".join(f"{quote_ansi_string_literal(n)}: '{t}'" for n, t in read_as.items())
        old = (
            f"SELECT * FROM read_json({path}, format = 'newline_delimited', "
            f"columns = {{{spec}}})"
        )
        columns = [quoted(n) for n in names if n in kept]
        as_json = ", ".join(f"to_json({column}) AS {column}" for column in columns)
        new = f"SELECT *{f' REPLACE ({as_json})' if as_json else ''} FROM {new_relation}"
    else:
        old = f"SELECT * FROM read_parquet({path})"
        new = f"SELECT * FROM {new_relation}"
        old, new = _declared_types.beside_json(con, old, new, declared_columns, newer)
        _declared_types.refuse_changing_append(con, old, new, declared_columns, stops, newer)
    return f"{old} UNION ALL BY NAME {new}"


def _commit_select(
    con: Any, out_path: str, fmt: str, select_sql: str, run_id: Optional[str] = None
) -> None:
    """Write ``select_sql`` over ``out_path``: a temp file in the same directory, fsynced,
    then ``os.replace`` (atomic), then the directory fsynced. A failure leaves the previous
    file as it was (or no file) and no temp file behind.
    Pattern: temp file + fsync + os.replace, as python-atomicwrites; DuckDB COPY
    cannot append to one file."""
    fmt = (fmt or "parquet").lower()
    tmp = _append_tmp_path(out_path, run_id)
    _remove_stale_temps(out_path)
    _remove_quietly(tmp)
    try:
        con.execute(
            _build_copy_destination(tmp, fmt, compression_from=out_path).replace(
                "{select}", select_sql, 1
            )
        )
        _fsync_path(tmp)
        os.replace(tmp, out_path)
    except BaseException:
        _remove_quietly(tmp)
        raise
    _fsync_dir(out_path)


def _copy_to_file_atomically(
    con: Any,
    out_path: str,
    fmt: str,
    select_sql: str,
    run_id: Optional[str] = None,
    before_publish: Optional[Callable[[], None]] = None,
) -> Any:
    """``COPY`` ``select_sql`` into one local file through a temp file beside it, renamed over
    ``out_path`` only once the write succeeded. A refusal or engine error part way through the
    rows leaves no file at ``out_path`` (a previous file stays as it was) and no temp behind.
    A run killed during the write leaves its temp, whose run id no later run reuses, so a
    temp of this target a day old is removed first, as :func:`_commit_select` does.
    ``before_publish`` is called once the source has been read into the temp file and before the
    rename: what it raises leaves ``out_path`` as it was. Returns the ``COPY`` answer (the rows
    written)."""
    tmp = _append_tmp_path(out_path, run_id)
    _remove_stale_temps(out_path)
    _remove_quietly(tmp)
    try:
        written = first_row(
            con.execute(
                _build_copy_destination(tmp, fmt, compression_from=out_path).replace(
                    "{select}", select_sql, 1
                )
            )
        )
        if before_publish is not None:
            before_publish()
        os.replace(tmp, out_path)
    except BaseException:
        _remove_quietly(tmp)
        raise
    return written


def _union_rewrite(
    con: Any,
    out_path: str,
    fmt: str,
    new_relation: str,
    json_columns: Optional[Dict[str, str]] = None,
    run_id: Optional[str] = None,
    lock_dir: Optional[str] = None,
    stops: bool = True,
    newer: bool = True,
) -> None:
    """Rewrite ``out_path`` as its rows plus those of ``new_relation`` (a table or view).

    DuckDB's ``COPY`` cannot append to one file, so the union is committed through
    :func:`_commit_select`, with the target locked from the first read of the old file
    to the rename: concurrent rewrites of one file run one at a time and lose no row."""
    with _target_lock(out_path, lock_dir):
        union = _union_select(
            con, out_path, fmt, new_relation, json_columns, stops=stops, newer=newer
        )
        _commit_select(con, out_path, fmt, union, run_id)


def _old_rows_sql(path: str, fmt: str, json_columns: Optional[Dict[str, str]]) -> str:
    """The rows an appended file holds, read back as the union rewrite reads them: csv as
    text, json by its declared types, parquet as stored."""
    lit = quote_ansi_string_literal(path)
    if fmt == "csv":
        return f"SELECT * FROM read_csv({lit}, all_varchar = true, {_CSV_AS_WRITTEN})"
    if fmt in ("json", "ndjson"):
        spec = ", ".join(
            f"{quote_ansi_string_literal(n)}: '{t}'" for n, t in (json_columns or {}).items()
        )
        return f"SELECT * FROM read_json({lit}, format = 'newline_delimited', columns = {{{spec}}})"
    return f"SELECT * FROM read_parquet({lit})"


def _late_file_path(out_path: str) -> str:
    main = Path(out_path)
    return str(main.with_name(main.stem + "__late_events" + main.suffix))


def _split_new_rows(
    con: Any,
    out_path: str,
    fmt: str,
    column: str,
    budget_seconds: float,
    json_columns: Optional[Dict[str, str]],
) -> Dict[str, int]:
    """Split this run's rows (``__fl_append_new``) into ``__fl_append_ontime`` and
    ``__fl_append_late``: a row is late when it is older than the newest event time known
    (the file's rows and the new rows) minus the allowed lateness. Earlier runs' rows are
    never reclassified: they were judged when they landed.

    Enforcement is never silently off: a column that is not landed, or is not a date or
    timestamp (the post-land splitter fails on those too, and warns), is logged.
    """
    ident = validate_ident(column)
    landed = {
        str(r[0]).lower(): (str(r[0]), str(r[1]))
        for r in con.execute("DESCRIBE SELECT * FROM __fl_append_new").fetchall()
    }
    seconds = int(budget_seconds)
    found = landed.get(ident.lower())
    skip_reason = ""
    if seconds <= 0:
        skip_reason = "no allowed lateness"
    elif found is None:
        skip_reason = "the column is not among the landed columns"
    elif not (found[1] == "DATE" or found[1].startswith("TIMESTAMP")):
        skip_reason = f"the column is {found[1]}, not a date or timestamp"
    if skip_reason:
        if seconds > 0:
            LOG.warning(
                "late_arrival_split_skipped: event-time column %s: %s; every row lands on time",
                ident,
                skip_reason,
            )
        con.execute(
            "CREATE OR REPLACE TEMP TABLE __fl_append_ontime AS SELECT * FROM __fl_append_new"
        )
        con.execute(
            "CREATE OR REPLACE TEMP TABLE __fl_append_late AS SELECT * FROM __fl_append_new LIMIT 0"
        )
    else:
        name, col_type = found  # type: ignore[misc]
        old = _old_rows_sql(out_path, fmt, json_columns)
        old_names = {str(r[0]).lower() for r in con.execute(f"DESCRIBE {old}").fetchall()}
        sources = f'SELECT "{name}" FROM __fl_append_new'
        if name.lower() in old_names:
            # A column the contract added later is missing from an older file: no old rows
            # to take the newest time from.
            sources += f' UNION ALL SELECT CAST("{name}" AS {col_type}) FROM ({old})'
        late = f'"{name}" < (SELECT max("{name}") FROM ({sources})) - INTERVAL \'{seconds}\' SECOND'
        con.execute(
            f"CREATE OR REPLACE TEMP TABLE __fl_append_late AS SELECT * FROM __fl_append_new WHERE {late}"
        )
        con.execute(
            "CREATE OR REPLACE TEMP TABLE __fl_append_ontime AS "
            f"SELECT * FROM __fl_append_new WHERE NOT COALESCE({late}, false)"
        )
    counts = {}
    for key, table in (("on_time", "__fl_append_ontime"), ("late", "__fl_append_late")):
        row = first_row(con.execute(f"SELECT COUNT(*) FROM {table}"))
        counts[key] = int(row[0]) if row else 0
    return counts


def _append_to_file(
    con: Any,
    out_path: str,
    fmt: str,
    landed_sel: str,
    json_columns: Optional[Dict[str, str]] = None,
    *,
    run_id: Optional[str] = None,
    late: Optional[Tuple[str, float]] = None,
    cursor_field: Optional[str] = None,
    info: Optional[Dict[str, Any]] = None,
    lock_dir: Optional[str] = None,
    before_publish: Optional[Callable[[], None]] = None,
    declared_columns: Sequence[str] = (),
    stops: bool = True,
    newer: bool = True,
) -> Tuple[int]:
    """Append the rows of ``landed_sel`` to the existing file; returns ``(rows appended,)``.

    The main file stays locked from the first read of its old rows (the lateness
    watermark) to the rename, and the side file is locked, inside it, around its own
    rewrite: the order is always main, then side.

    With ``late`` (the event-time column and the allowed lateness) only this run's rows are
    split: the on-time ones join the main file and the late ones the side file. Everything
    that can refuse (the typed json checks, the cursor) runs before the first write; then
    the side file is written, then the main file. A genuine I/O failure between the two
    writes leaves the late rows in the side file of a failed run whose cursor did not move,
    so a retry appends them again: at-least-once, never a loss. ``info`` receives the
    split's counts and the newest cursor value of this run's rows, on time or late.
    ``before_publish`` is called once this run's rows have been read from the source and before
    either file is written: what it raises leaves both as they were.
    ``declared_columns``, ``stops`` and ``newer`` are those of :func:`_union_select`.
    """
    con.execute(f"CREATE OR REPLACE TEMP TABLE __fl_append_new AS {landed_sel}")
    try:
        with _target_lock(out_path, lock_dir):
            count = first_row(con.execute("SELECT COUNT(*) FROM __fl_append_new"))
            if info is not None and cursor_field:
                field = _as_a_name(cursor_field)
                top = first_row(
                    con.execute(f"SELECT arg_max({field}, {field}) FROM __fl_append_new")
                )
                info["cursor_max"] = top[0] if top else None
            main_rows = "__fl_append_new"
            side: Optional[str] = None
            if late is not None:
                _remove_stale_temps(_late_file_path(out_path))
                counts = _split_new_rows(con, out_path, fmt, late[0], late[1], json_columns)
                if info is not None:
                    info["late_counts"] = counts
                if counts["late"]:
                    late_path = _late_file_path(out_path)
                    if Path(late_path).is_file():
                        # Only to refuse early; the select is built again under the lock.
                        _union_select(
                            con,
                            late_path,
                            fmt,
                            "__fl_append_late",
                            json_columns,
                            declared_columns,
                            stops,
                            newer,
                        )
                    side = late_path
                    main_rows = "__fl_append_ontime"
            main_select = _union_select(
                con, out_path, fmt, main_rows, json_columns, declared_columns, stops, newer
            )
            if before_publish is not None:
                before_publish()
            if side is not None:
                with _target_lock(side, lock_dir):
                    select = (
                        _union_select(
                            con,
                            side,
                            fmt,
                            "__fl_append_late",
                            json_columns,
                            declared_columns,
                            stops,
                            newer,
                        )
                        if Path(side).is_file()
                        else "SELECT * FROM __fl_append_late"
                    )
                    _commit_select(con, side, fmt, select, run_id)
            _commit_select(con, out_path, fmt, main_select, run_id)
            return (int(count[0]) if count else 0,)
    finally:
        for table in ("__fl_append_new", "__fl_append_ontime", "__fl_append_late"):
            con.execute(f"DROP TABLE IF EXISTS {table}")


#: The file extension DuckDB gives a partition's files, by reader.
_READER_EXT = {"read_parquet": "parquet", "read_csv_auto": "csv", "read_json_auto": "json"}
#: How ``COPY`` writes a CSV file, told to the reader of it: from the first rows alone, DuckDB
#: takes a file whose only text in quotes comes further down for one without quotes, and a file of
#: one column with ``a;b`` in it for one of two.
_CSV_AS_WRITTEN = f"header = true, delim = ',', {CSV_QUOTE}"


def _partition_glob(out_path: str, keys: Sequence[str], ext: str) -> str:
    """The files of the table's layout: ``<dir>/<k1>=*/.../*.<ext>``. A marker such as
    ``_SUCCESS``, a file left at the root, or another layout's directories are not in it."""
    segments = "/".join(f"{validate_ident(key)}=*" for key in keys)
    return f"{out_path.rstrip('/')}/{segments}/*.{ext}"


def _holds_no_row(con: Any, relation: str) -> bool:
    """Whether a landed file has no row. A JSON file is then empty, and has no columns either:
    DuckDB reads one from it, named ``json``."""
    return not con.execute(f"SELECT 1 FROM {relation} LIMIT 1").fetchall()


def _landed_relation(out_path: str, reader: str, partition_by: Sequence[str]) -> str:
    """``reader(...)`` over what a stream landed: the file, or the partition files of
    the table's layout, with the partition columns read back from their paths."""
    told = f", {_CSV_AS_WRITTEN}" if reader == "read_csv_auto" else ""
    if not partition_by:
        return f"{reader}({quote_ansi_string_literal(out_path)}{told})"
    files = _partition_glob(out_path, partition_by, _READER_EXT.get(reader, "parquet"))
    return f"{reader}({quote_ansi_string_literal(files)}, hive_partitioning = true{told})"


def _list_files(ctx: RunContext, con: Any, pattern: str) -> List[str]:
    """The files a forge-built ``pattern`` names, listed where the connection can list them.

    An ``s3://`` pattern is listed on a connection of its own (``providers/_s3_listing``): the
    connection that runs the stream reads ``*`` literally on DuckDB 1.5.x. A local pattern is
    listed on ``con``, as it always was.
    """
    if lower_scheme(pattern).startswith("s3://"):
        from fluid_build.providers._s3_listing import list_s3_pattern

        prefix = pattern.split("*", 1)[0]

        def authenticate(listing: Any) -> None:
            _apply_object_store_secret(listing, ctx)
            _apply_destination_secret(listing, ctx, prefix)

        return list_s3_pattern(pattern, region=_destination_region(ctx), authenticate=authenticate)
    rows = con.execute(f"SELECT file FROM glob({quote_ansi_string_literal(pattern)})").fetchall()
    return [str(row[0]) for row in rows]


#: What a reader of DuckDB can take for a pattern in the name of a file.
_LOOKS_LIKE_A_PATTERN = re.compile(r"[*?#\[\]{}\\]")


def _landed_relation_of(
    ctx: RunContext,
    con: Any,
    out_path: str,
    reader: str,
    partition_by: Sequence[str],
    only: Sequence[str] = (),
) -> str:
    """:func:`_landed_relation`, with an S3 table's partition files named one by one. ``only``
    are the files of the table to read, all of them when it is empty.

    The connection that reads them takes ``*`` literally on DuckDB 1.5.x, so the files are
    listed first (:func:`_list_files`). With none listed the glob stays, and the read fails as
    it does for any pattern that matches nothing. Elsewhere a folder can have a ``#`` or a ``{``
    in its name, which a reader that is given the file takes for a pattern: then ``only`` is
    compared with the names that the glob finds.
    """
    on_s3 = lower_scheme(out_path).startswith("s3://")
    if only and not on_s3 and any(map(_LOOKS_LIKE_A_PATTERN.search, only)):
        found = _partition_glob(out_path, partition_by, _READER_EXT.get(reader, "parquet"))
        names = ", ".join(quote_ansi_string_literal(name) for name in only)
        return (
            f"(SELECT * EXCLUDE (__fl_file) FROM {reader}({quote_ansi_string_literal(found)}, "
            f"hive_partitioning = true, filename = '__fl_file') WHERE __fl_file IN ({names}))"
        )
    if partition_by and (only or on_s3):
        ext = _READER_EXT.get(reader, "parquet")
        files = only or _list_files(ctx, con, _partition_glob(out_path, partition_by, ext))
        if files:
            from fluid_build.providers._s3_listing import refuse_unreadable_names

            if on_s3:
                refuse_unreadable_names(files)
            names = ", ".join(quote_ansi_string_literal(name) for name in files)
            told = f", {_CSV_AS_WRITTEN}" if reader == "read_csv_auto" else ""
            return f"{reader}([{names}], hive_partitioning = true{told})"
    return _landed_relation(out_path, reader, partition_by)


def _foreign_partition_files(
    con: Any, ctx: RunContext, out_path: str, partitioned: PartitionedWrite, fmt: str
) -> List[str]:
    """Partition files a full refresh would not overwrite: written under another name (an
    ``incremental_append`` run, another writer, another ``location.table``). Their rows
    would be read beside the new ones, so the stream is refused while any is there."""
    ext = "csv" if fmt == "csv" else "parquet"
    own = f"/{partitioned.file_stem}_0.{ext}"
    files = _list_files(ctx, con, _partition_glob(out_path, partitioned.keys, ext))
    return sorted(name for name in files if not name.endswith(own))


# ── Extension loading ────────────────────────────────────────────────────


_EXT_BY_KIND = {
    "postgres": ["postgres"],
    # mysql and mariadb both use the duckdb ``mysql`` extension —
    # the wire protocol is compatible enough that one extension
    # handles both upstream flavours.
    "mysql": ["mysql"],
    "mariadb": ["mysql"],
    "sqlite": ["sqlite"],
    "filesystem": [],  # may add httpfs (or azure) if the URI scheme requires it
    "http": ["httpfs"],
}


def _dedupe(items: List[str]) -> List[str]:
    seen: set = set()
    return [x for x in items if not (x in seen or seen.add(x))]


def _required_extensions(kind: str, uri: Optional[str]) -> List[str]:
    base = list(_EXT_BY_KIND.get(kind, []))
    uri = lower_scheme(uri)
    if uri:
        if uri.startswith("s3://"):
            base.append("httpfs")
        elif uri.startswith(("gs://", "gcs://")):
            base.append("httpfs")
        elif uri.startswith("azure://"):
            base.append("azure")
        elif uri.startswith(("http://", "https://")):
            base.append("httpfs")
    # Deduplicate while preserving order
    seen = set()
    out = []
    for ext in base:
        if ext not in seen:
            seen.add(ext)
            out.append(ext)
    return out


# ── Sandbox ──────────────────────────────────────────────────────────────
#
# Every connection this runner opens goes through ``secure_duckdb_connect``.
# The SQL it runs is assembled from the contract (reader options, quality-gate
# predicates, incremental filters, the masking projection), so each connection
# reaches the contract's directory and the locations the build declares, and
# nothing else on the host. Extensions, ATTACHes and secrets are set up in
# ``before_lock``: once the configuration is locked none can be added.


def _run_streams(ctx: RunContext) -> List[str]:
    return list(ctx.source.streams) or DuckdbRunner()._infer_streams(ctx)


def _declared_roots(ctx: RunContext) -> List[Any]:
    """Where a declared source or landing may be: the contract's directory and workspace.

    ``DuckDBAllowlist.with_declared`` adds the operator's
    ``FLUID_DUCKDB_ALLOWED_DIRS``; the contract itself cannot add a root. A
    workspace at ``$HOME``, above it, at a temp root or at ``/``, or above the
    contract's repository, is not one (``workspace_grant``).
    """
    grant = workspace_grant(_contract_dir(ctx))
    if grant.refused:
        _warn_workspace_not_granted(grant.not_granted_message())
    return [ctx.workdir, grant.granted]


def _contract_dir(ctx: RunContext) -> Any:
    """``ctx.workdir``, which every connection is granted whole: not ``$HOME``, ``/tmp`` or ``/``.

    Raises ``DuckDBSandboxError`` (``refuse_broad_root``) for a contract saved
    straight into such a directory, unless the operator allows it.
    """
    refuse_broad_root(ctx.workdir)
    return ctx.workdir


@functools.lru_cache(maxsize=64)
def _warn_workspace_not_granted(message: str) -> None:
    """Once per workspace per process: a run asks for its roots several times."""
    LOG.warning(message)


def _grant_source(allow: DuckDBAllowlist, ctx: RunContext, streams: List[str]) -> DuckDBAllowlist:
    """``allow`` plus where a filesystem / http source reads from.

    A database source needs no grant: postgres / mysql / sqlite are attached
    before the lock (``_attach_external_databases``), a sqlite file only inside
    :func:`_declared_roots` (``confine_declared``).
    A local source is granted only inside :func:`_declared_roots` (a glob as
    the directory above its first wildcard): the contract names it, so naming
    ``~/.ssh/*`` must not make it readable.
    """
    if ctx.source.kind not in {"filesystem", "http"}:
        return allow
    uri = dict(ctx.source.connection.raw).get("uri")
    # ``_select_for_stream`` reads ``uri or stream``: without a uri, the stream
    # names the file.
    return allow.with_declared(*([uri] if uri else streams), within=_declared_roots(ctx))


def _grant_destination(
    allow: DuckDBAllowlist, ctx: RunContext, streams: List[str], sink_format: str
) -> DuckDBAllowlist:
    """``allow`` plus each stream's landed file and its late-arrival sibling.

    Confined like the source: a landing path the contract declares outside
    :func:`_declared_roots` would let it write anywhere on the host. Each file
    comes with the ``tmp_`` sibling a COPY over it writes first
    (:func:`copy_tmp_path`), confined the same way. The contract's directory
    is granted whole, so there the sibling was always allowed; a landing
    anywhere else is granted file by file, and without the sibling every run
    after the first was refused, and the late-arrival split on every run.
    """
    out_dir = Path(ctx.workdir) / "out"
    within = _declared_roots(ctx)
    partitioned = bool(_partition_columns(ctx))
    for stream in streams:
        dest = _resolve_destination_path(ctx, stream, sink_format, out_dir)
        if partitioned:
            # The partition directory, not its parent: its contents, and the directory
            # path itself, which DuckDB opens before it writes a partition under it.
            if _is_remote_uri(dest):
                allow = allow.with_locations(dest.rstrip("/") + "/")
            else:
                allow = allow.with_declared(dest, within=within).with_paths(dest)
            continue
        if _is_remote_uri(dest):
            allow = allow.with_locations(dest)
            continue
        main = Path(dest)
        late = main.with_name(main.stem + "__late_events" + main.suffix)
        allow = allow.with_declared(
            str(main),
            str(late),
            copy_tmp_path(main),
            copy_tmp_path(late),
            _append_tmp_path(str(main), ctx.run_id),
            _append_tmp_path(str(late), ctx.run_id),
            within=within,
        )
    return allow


def _run_allowlist(
    ctx: RunContext, streams: List[str], sink_format: Optional[str] = None
) -> DuckDBAllowlist:
    """The contract's directory, the declared source, and the declared landing."""
    allow = _grant_source(DuckDBAllowlist.none().with_dirs(_contract_dir(ctx)), ctx, streams)
    if sink_format is None:
        return allow
    return _grant_destination(allow, ctx, streams, sink_format)


# ── Runner ───────────────────────────────────────────────────────────────


@dataclass
class DuckdbRunner:
    """Runner Protocol implementation for the DuckDB engine."""

    name: ClassVar[str] = "duckdb"
    declared_capabilities: ClassVar[FrozenSet[RunnerCapability]] = frozenset(
        {
            RunnerCapability.FULL_REFRESH,
            RunnerCapability.INCREMENTAL_APPEND,
            RunnerCapability.SCHEMA_DISCOVERY,
            RunnerCapability.AT_LEAST_ONCE,
        }
    )
    declared_modes: ClassVar[FrozenSet[str]] = frozenset({"embedded"})
    # PARTIAL is treated as a hard failure for duckdb because per-stream
    # failures are surfaced upstream as ``PartialFailureError``; by the
    # time ``finalize_run_result`` sees the result, only SUCCEEDED is
    # acceptable. Declared here as a class constant rather than passed
    # at the call site so the policy lives next to the runner that owns
    # it.
    succeeded_states: ClassVar[Tuple[RunState, ...]] = (RunState.SUCCEEDED,)

    def plan(self, ctx: RunContext) -> RunPlan:
        streams = list(ctx.source.streams) or self._infer_streams(ctx)
        return RunPlan(streams_planned=streams)

    def run(self, ctx: RunContext) -> RunResult:
        return _execute(ctx, self)

    def replay(self, ctx: RunContext, run_id: str) -> RunResult:
        # Replay is just rerun under the same run-id; idempotency on the data
        # path keeps the destination consistent.
        ctx.run_id = run_id
        return _execute(ctx, self)

    def fingerprint(self, ctx: RunContext) -> SchemaFingerprint:
        from .._masking import masked_column_types

        # Reads the source only: the destination is not granted.
        con = secure_duckdb_connect(
            ":memory:",
            allow=_run_allowlist(ctx, _run_streams(ctx)),
            before_lock=lambda c: self._load_extensions(c, ctx),
        )
        try:
            select_sql = _select_for_first_stream(con, ctx)
            rows = _declared_types.described(ctx, select_sql)
            if rows is None:
                con.execute(f"CREATE TEMP VIEW _fp AS {select_sql}")
                rows = con.execute("DESCRIBE _fp").fetchall()
            rows = _declared_types.declared_names(ctx, _first_stream(ctx), rows, _build_expose(ctx))
            # What lands, not what the source holds: a masked column lands as
            # the string its strategy makes of it (``_masking``), and the
            # declared schema the gate compares with describes the landed table.
            masked = masked_column_types(_build_expose(ctx))
            if masked:
                rows = [(row[0], masked.get(str(row[0]).lower(), row[1]), *row[2:]) for row in rows]
            return fingerprint_from_duckdb_describe(rows)
        finally:
            con.close()

    # ── helpers ──────────────────────────────────────────────────────────
    def _infer_streams(self, ctx: RunContext) -> List[str]:
        """Single-stream inference for kinds that don't carry a stream list."""
        kind = ctx.source.kind
        if kind in {"filesystem", "http"}:
            return [Path(ctx.source.connection.uri or "data").stem]
        return ["data"]

    def _load_extensions(self, con: Any, ctx: RunContext) -> None:
        # The source is as much the contract's choice as the destination, and the credential the
        # secret below creates signs any s3:// URL: the operator's allow list covers both.
        check_object_store_location(ctx.source.connection.uri)
        if not ctx.source.connection.uri:
            # ``_select_for_stream`` reads ``uri or stream``: a stream can name the object.
            for stream in ctx.source.streams or []:
                check_object_store_location(stream)
        dest_uri = _binding_destination_uri(ctx)
        if dest_uri:
            check_object_store_location(dest_uri)
        exts = _required_extensions(ctx.source.kind, ctx.source.connection.uri)
        if dest_uri:
            # Writing to an object store needs the same extensions reading from
            # one does. Derived from the destination because the source kind
            # says nothing about where the rows are going.
            exts = _dedupe(exts + _required_extensions("filesystem", dest_uri))
        for ext in exts:
            try:
                con.execute(f"INSTALL {ext}")
                con.execute(f"LOAD {ext}")
            except Exception as exc:  # noqa: BLE001
                # Don't include `exc` directly — DuckDB error messages can
                # echo statement text containing DSN-embedded credentials.
                LOG.warning("DuckDB extension load failed (%s): %s", ext, type(exc).__name__)
        try:
            _apply_object_store_secret(con, ctx)
            if dest_uri:
                _apply_destination_secret(con, ctx, dest_uri)
            _apply_source_secrets(con, ctx, dest_uri)
        except (ObjectStoreEndpointError, ObjectStoreNotAllowedError) as exc:
            # The operator's bucket list was asked above and stops the apply. What is left is
            # this build's own connection block, or an endpoint its secret cannot be made for.
            raise _ObjectStoreSetupError(_refusal_text(exc)) from exc
        self._attach_external_databases(con, ctx)

    def _attach_external_databases(self, con: Any, ctx: RunContext) -> None:
        """ATTACH the source database a postgres / mysql / sqlite build reads.

        These extensions read through ATTACH-then-reference: the attach runs
        here, at extension-load time (before the sandbox's lock, after which an
        ATTACH is refused), and ``_build_select_for_<kind>`` references
        ``<alias>.<schema>.<table>`` (or ``<alias>.<table>`` for sqlite).
        Postgres used ``postgres_scan(dsn, schema, table)`` until DuckDB 2.0
        dropped it; it is attached ``READ_ONLY``.

        The alias is per-build (``postgres_<build_id>`` / ``mysql_<build_id>``
        / ``sqlite_<build_id>``) so two sources in the same contract /
        interpreter don't collide on a hardcoded name.

        A connection block the DSN builder refuses, a ``secretRef`` the store
        cannot produce, or an upstream that cannot be reached raises a
        :class:`_SourceAttachError` (the password masked), which fails the run
        with that reason and a run record (``_execute``). A ``secretRef`` the
        grammar or the operator's policy refuses is raised as its typed error.

        A sqlite file is confined to :func:`_declared_roots` plus the
        operator's ``FLUID_DUCKDB_ALLOWED_DIRS`` first, and refused with a
        :class:`_SourceSetupError` outside them: nothing else bounds an ATTACH
        made before the lock. It is attached ``READ_ONLY``, as the servers are.
        """
        kind = ctx.source.kind
        if kind in ("postgres", "mysql", "mariadb"):
            import duckdb

            postgres = kind == "postgres"
            try:
                # Resolve secretRef → password before the DSN is built; an
                # inline literal still wins.
                conn = resolve_connection_secrets(dict(ctx.source.connection.raw))
            except (SecretPolicyError, SecretRefError):
                # The contract or the operator's policy must change: let the CLI
                # render the what/why/fix panel (stopping the apply) rather than
                # flatten it into one failed build.
                raise
            except Exception as exc:
                # The store could not produce the value (or the variable is
                # unset): this build fails with a run record, like an
                # unreachable source, and the apply goes on to the next build.
                # The message names the reference and the fix, never the secret.
                raise _SourceSetupError(str(exc)) from exc
            try:
                if postgres:
                    alias = _postgres_alias_for_build(ctx.build_id)
                    attach_sql = _postgres_attach_sql(conn, alias=alias)  # validates first
                else:
                    alias = _mysql_alias_for_build(ctx.build_id)
                    attach_sql = _mysql_attach_sql(conn, alias=alias)  # validates first
                con.execute(_empty_secret_sql("postgres" if postgres else "mysql", alias=alias))
            except ValueError as exc:
                # A DSN value the builder refuses: the message names the field
                # (and quotes a refused port), never a credential.
                raise _SourceSetupError(str(exc)) from exc
            except duckdb.Error as exc:  # the extension did not load
                raise _SourceAttachError(str(exc)) from exc
            # The contract chose this host, and libpq / mysql_scanner would
            # read this machine's credentials for it (see host_db_env). The
            # declared DSN still carries its own, so a real source is
            # unaffected. PGHOST and PGHOSTADDR go too: the DSN leaves out an
            # empty host, and libpq would take one from them that the secret
            # policy never judged (ATTACH_HOST_ENV).
            with host_credential_env_suppressed(also=ATTACH_HOST_ENV):
                _attach_with_password_masked(con, attach_sql, conn.get("password"))
        elif kind == "sqlite":
            conn = dict(ctx.source.connection.raw)
            # SQLite uses a path, not a libpq-style DSN. The path comes
            # from connection.uri / connection.path / connection.database
            # depending on contract author preference; we accept all three.
            path = conn.get("uri") or conn.get("path") or conn.get("database") or ""
            if not path:
                raise _SourceSetupError(
                    "sqlite source requires connection.uri, .path, or .database"
                )
            # The attach runs before the sandbox's lock, when nothing bounds the
            # open (and through DuckDB 1.5 the sqlite scanner's own client
            # library is never bounded): this confinement is the only check on
            # it. Without it a contract could land any SQLite file on the host
            # (a browser's cookie store, another app's data). The checked
            # realpath is what is attached.
            try:
                real = confine_declared(str(path), within=_declared_roots(ctx))
            except DuckDBSandboxError as exc:
                raise _SourceSetupError(_refusal_text(exc)) from exc
            alias = _sqlite_alias_for_build(ctx.build_id)
            # Read-write, SQLite would create a file that is not there, empty.
            _attach_with_password_masked(
                con,
                f"ATTACH {quote_ansi_string_literal(real)} AS {alias} (TYPE sqlite, READ_ONLY)",
                None,
            )


class _SourceAttachError(RuntimeError):
    """The source database could not be attached; the message holds no password."""


class _SourceSetupError(_SourceAttachError, ValueError):
    """The source's connection block was refused before any attach was tried."""


class _ObjectStoreSetupError(_SourceSetupError):
    """The secret of an object store the build reads or writes was refused or not made."""


def _refusal_text(exc: FluidUserError) -> str:
    """A typed refusal as the one line a run record holds; its ``str`` is the ``what`` alone."""
    return f"{exc.what.rstrip('.')}. {exc.why} Fix: {exc.fix}"


def _attach_with_password_masked(con: Any, statement: str, password: Any) -> None:
    """Run an ``ATTACH`` that carries a DSN; its connect error loses the password.

    The postgres and mysql scanners quote the whole DSN they were given in a
    connect error, and ``fluid apply`` prints the error: keep it, without the
    password (:func:`mask_dsn_password`), as a :class:`_SourceAttachError` the
    run reports as the build's failure.
    """
    masked: Optional[str] = None
    try:
        con.execute(statement)
    except Exception as exc:
        if not password:
            raise _SourceAttachError(str(exc)) from exc
        masked = mask_dsn_password(str(exc), str(password))
    if masked is not None:
        # Raised after the handler has ended, so the unmasked error is
        # neither the cause nor the context of this one (PEP 415).
        raise _SourceAttachError(masked)


def _first_stream(ctx: RunContext) -> str:
    """The stream the schema gate looks at, by the name the run gives it."""
    return (ctx.source.streams or DuckdbRunner()._infer_streams(ctx))[0]


def _select_for_first_stream(con: Any, ctx: RunContext) -> str:
    return _select_for_stream(con, ctx, _first_stream(ctx))


#: What a run keeps of the columns that it leaves out (:mod:`._spellings`).
_LEFT_OUT = "other_spellings_left_out"


def _select_for_stream(con: Any, ctx: RunContext, stream: str) -> str:
    """:func:`_read_of_stream` without another spelling of a column that the contract masks or
    restricts (:mod:`._spellings`), of which a run is given one warning."""
    select_sql = _read_of_stream(con, ctx, stream)
    of_source = _stream(con, ctx, stream, _declared_types.reader_of(ctx, stream) or ctx.source.kind)
    if not of_source.hidden or _declared_types.has_no_row(select_sql):
        return select_sql
    rows = _declared_types.describe(con, ctx, select_sql)
    sql = of_source.without_ruled_keys(select_sql, {str(row[0]): str(row[1]) for row in rows})
    others = of_source.others([str(row[0]) for row in rows])
    sql = _spellings.without(sql, others)
    if sql != select_sql:
        kept = [row for row in rows if str(row[0]) not in others]
        _declared_types.described_as(ctx, sql, kept, {})
    others += _late_read.other_spellings_later(ctx, stream)
    said = ctx.extras.setdefault(_LEFT_OUT, {})
    if others and (ctx.run_id, stream) not in said:
        said[(ctx.run_id, stream)] = others
        LOG.warning(
            "duckdb.columns.another_spelling stream=%s column %s: %s",
            stream,
            _late_values.named(others),
            _spellings.LEFT_OUT,
        )
    return sql


def _name_earlier_columns(
    con: Any, ctx: RunContext, stream: str, select_sql: str, path: str, fmt: str
) -> None:
    """Say which columns of the file ``path``, that ``select_sql`` does not have, can be another
    spelling of one that the contract masks or restricts. An earlier run wrote them, and an append
    keeps its rows as they are. Of a JSON file it keeps the declared columns."""
    rules = _stream(con, ctx, stream, "").hidden
    if not rules:
        return
    in_json = fmt in ("json", "ndjson")
    try:
        if in_json:
            names = _declared_types.names_declared(_build_expose(ctx))
        else:
            rows = con.execute(f"DESCRIBE {_old_rows_sql(path, fmt, None)}").fetchall()
            names = [str(row[0]) for row in rows]
        new = {str(row[0]).lower() for row in _declared_types.describe(con, ctx, select_sql)}
        there = _spellings.other_spellings(names, rules, lambda *_: {})
        there = [name for name in there if name.lower() not in new]
        if there and in_json:
            there = [name for name in there if name in _spellings.keys_of(con, path)]
    except Exception:  # noqa: BLE001 - the append itself says why the file cannot be read
        return
    if there:
        LOG.warning(
            "duckdb.columns.stay_in_the_file stream=%s column %s: the file has it from an earlier "
            "run and keeps it. It can be another spelling of a column that the contract masks or "
            "restricts. A run with mode full_refresh writes the file without it.",
            stream,
            _late_values.named(there),
        )


def _read_of_stream(con: Any, ctx: RunContext, stream: str) -> str:
    """The ``SELECT`` of ``stream`` on ``con``, the run's connection with the source attached,
    with the declared types where they apply (:mod:`._declared_types`)."""
    select_sql = _source_select(con, ctx, stream)
    reader = _declared_types.reader_of(ctx, stream)
    if reader is None or _declared_types.has_no_row(select_sql):
        return select_sql  # a source with its own types, or none: the contract is not asked
    expose = _build_expose(ctx)
    read_sql = _declared_types.select_as_declared(
        con,
        ctx,
        stream,
        select_sql,
        lambda: _source_select(con, ctx, _first_stream(ctx)),
        expose,
        _json_column_type,
    )
    if reader == "sqlite":
        return read_sql  # a table has one type for a column
    of_files = _stream(con, ctx, stream, reader)
    read_sql = _late_read.whole_read(of_files, select_sql, read_sql)
    return _whole_numbers.as_parquet_has_them(of_files, read_sql, _partition_columns(ctx))


def _stream(con: Any, ctx: RunContext, stream: str, reader: str) -> _late_read.Stream:
    from .._acquisition_common import landed_exposes
    from .._masking import secret_columns

    return _late_read.Stream(
        con=con,
        ctx=ctx,
        name=stream,
        reader=reader,
        expose=_build_expose(ctx),
        map_type=_json_column_type,
        cursor=(ctx.source.cursor_field or "").lower(),
        watched=_watched_columns(ctx),
        hidden=frozenset().union(*map(secret_columns, landed_exposes(ctx, "duckdb"))),
        plain=functools.partial(_plain_select, ctx, stream),
        table=functools.partial(_table_of, ctx, stream),
    )


def _watched_columns(ctx: RunContext) -> FrozenSet[str]:
    """The columns, lower-cased, that something stands on: the cursor, a mask, a partition, a check.
    A late value of them changes none of the others (:mod:`._late_values`)."""
    from .._acquisition_common import own_build_properties
    from .._masking import masked_column_types

    try:
        properties = own_build_properties(ctx, "duckdb")
    except ValueError:  # the run is refused for it, and a fingerprint alone needs no gate
        properties = {}
    gates = (properties.get("quality") or {}).get("gates") or []
    gates = [gate for gate in gates if _is_checked(gate)]
    names = [
        ctx.source.cursor_field or "",
        *masked_column_types(_build_expose(ctx)),
        *_partition_columns(ctx),
        *(str(gate.get("column") or "") for gate in gates),
        *(str(name) for gate in gates for name in gate.get("columns") or []),
    ]
    return frozenset(name.split(".")[0].lower() for name in names if name)


def _table_of(ctx: RunContext, stream: str) -> _late_values.Table:
    """What an incremental load of ``stream`` adds rows to, as far as it is known without asking a
    cloud: a Parquet file has types, and a CSV file or one that is not there yet has none. The rows
    of a CSV or JSON file stay as they are (:func:`_union_select`), and a JSON file takes declared
    columns only. The look has a connection of its own: the one of the schema gate cannot read the
    place."""
    fmt = (ctx.sink.format or "parquet").lower()
    if (
        ctx.source.mode is not AcquisitionMode.INCREMENTAL_APPEND
        or _partition_columns(ctx)
        or _bigquery_target(ctx) is not None
        or _is_databricks_binding(ctx)
    ):
        return _late_values.Table(None)
    path = _resolve_destination_path(ctx, stream, fmt, Path(ctx.workdir) / "out")
    if _is_remote_uri(path):
        return _late_values.Table(None)
    if fmt in ("json", "ndjson"):
        names = _declared_types.names_declared(_build_expose(ctx))
        return _late_values.Table({}, frozenset(name.lower() for name in names), "JSON")
    if fmt == "csv":
        return _late_values.Table({}, None, "VARCHAR")
    if not Path(path).is_file():
        return _late_values.Table({})
    read = f"SELECT * FROM read_parquet({quote_ansi_string_literal(path)})"
    con = _connect_for_destination(ctx)
    try:
        types = _declared_types.types_of_values(con, read)
        rows = con.execute(f"DESCRIBE {read}").fetchall()
    except Exception:  # noqa: BLE001 - the append itself says why the file cannot be read
        return _late_values.Table(None)
    finally:
        con.close()
    return _late_values.Table(types, written={str(r[0]).lower(): str(r[1]) for r in rows})


def _plain_select(ctx: RunContext, stream: str) -> str:
    """The ``SELECT`` of ``stream`` with the options of the contract and nothing else."""
    kind = ctx.source.kind
    conn = dict(ctx.source.connection.raw)
    if kind in ("filesystem", "http"):
        uri = conn.get("uri") or stream
        fmt = stream_format(ctx.source, stream)
        opts = dict(ctx.source.reader.options) if ctx.source.reader else {}
        build = _build_select_for_http if kind == "http" else _build_select_for_filesystem
        return build(uri, fmt, opts)
    if kind == "postgres":
        return _build_select_for_postgres(stream, alias=_postgres_alias_for_build(ctx.build_id))
    if kind in ("mysql", "mariadb"):
        # MariaDB uses the same duckdb mysql extension; the discoverer
        # already accepts both schemes (cli/discover/mysql.py), keep
        # the runner consistent.
        alias = _mysql_alias_for_build(ctx.build_id)
        return _build_select_for_mysql(conn, stream, alias=alias)
    if kind == "sqlite":
        alias = _sqlite_alias_for_build(ctx.build_id)
        return _build_select_for_sqlite(conn, stream, alias=alias)
    raise ValueError(f"DuckDB runner: unsupported source.kind '{kind}'")


def _source_select(con: Any, ctx: RunContext, stream: str) -> str:
    """The ``SELECT`` of ``stream`` as the source says its columns."""
    kind = ctx.source.kind
    select_sql = _plain_select(ctx, stream)
    if kind in ("filesystem", "http"):
        reader = _declared_types.reader_of(ctx, stream)
        if reader not in ("csv", "json"):
            return select_sql
        of_files = _stream(con, ctx, stream, reader)
        if reader == "csv":
            with_a_byte = _late_read.files_with_a_byte(of_files, select_sql)
            if with_a_byte is None:
                empty = _declared_types.without_a_row(of_files.expose, _json_column_type)
                return empty or select_sql
            return _late_read.first_read(of_files, with_a_byte)
        select_sql = _late_read.first_read(of_files, select_sql)
        empty = _declared_types.without_a_record(
            con, ctx, select_sql, of_files.expose, _json_column_type
        )
        return empty or select_sql
    return _postgres_enums_as_varchar(con, select_sql) if kind == "postgres" else select_sql


# Schema-policy enforcement is now shared across all 6 acquisition
# runners; see :func:`enforce_schema_policy_or_raise` in
# ``_acquisition_common``. The duckdb-local helper used to live here.


#: The source kinds that read files.
_FILE_KINDS = ("filesystem", "http")

_INCREMENTAL_MODES = {
    AcquisitionMode.INCREMENTAL_APPEND,
    AcquisitionMode.INCREMENTAL_DEDUP,
    AcquisitionMode.INCREMENTAL_MERGE,
}


# ── Quality gates → DLQ ───────────────────────────────────────────────────
#
# Translate ``properties.quality.gates[]`` into SQL predicates. A row that fails an
# ``info`` or ``warn`` gate is counted and lands. For the ``error`` gates the GOOD
# predicate (rows that pass every one) lands in the destination, and ``onError``
# says what happens to the BAD rows. ``route_to_dlq`` and ``best_effort`` write
# them to the DLQ via :class:`DLQWriter` and keep the run green; ``fail`` (also
# when a contract before 0.7.7 names no ``onError``: from 0.7.7 on that is
# ``route_to_dlq``) writes them and fails the run; ``abort_run`` fails
# the stream before anything is written. ``delivery.dlq.enabled: false`` fails it
# too, except with ``best_effort``, which then drops the rows and counts them.


def _run_post_land_hooks(
    ctx: RunContext,
    stream_results: List[StreamResult],
    sink_format: str,
    failures: Optional[Dict[str, Dict[str, Any]]] = None,
    scanned: Optional[List[str]] = None,
) -> Dict[str, List[str]]:
    """Sample each successfully-landed stream and run the HookChain.

    Returns a ``{stream_name: [pii_columns]}`` map of detected PII
    classifications. The hook chain itself doesn't mutate the data
    on disk — it inspects a sample (up to 1000 rows) to flag columns
    that match PII patterns. Findings are logged and appear in the
    RunResult facets.

    ``tokenize_pii`` brings the recognition of ``dlp_scan`` with it
    (:func:`~fluid_build.build_runners.hooks.start.start_pre_land_hooks`). The records a hook
    returns are dropped. A column lands masked through ``policy.privacy.masking``.

    A stream that is not scanned (its rows cannot be read back, or a hook raises over them) is
    a warning, and when ``failures`` is given the stream is added to it as
    ``{"hook": <hook id or None>, "error": <class of the error>}``, which the run record
    keeps, and a stream that is scanned is added to ``scanned``: the scan is a check after landing,
    so it does not fail the run, and its absence must not look like a scan that found nothing. So a
    stream counts as scanned only when a hook that recognises something looked at it, or a hook
    named a column of it. Only the class of an error is ever shown.
    """
    import duckdb

    findings: Dict[str, List[str]] = {}
    recognises = any(getattr(hook, "recognises", False) is True for hook in ctx.hook_chain.hooks)
    out_dir = Path(ctx.workdir) / "out"
    fmt = (sink_format or "parquet").lower()
    reader = {
        "parquet": "read_parquet",
        "csv": "read_csv_auto",
        "json": "read_json_auto",
        "ndjson": "read_json_auto",
    }.get(fmt)
    if reader is None:
        return findings

    con = _connect_for_destination(ctx)
    try:
        for stream_result in stream_results:
            if stream_result.state != RunState.SUCCEEDED:
                continue
            stream_name = stream_result.name
            out_path = _resolve_destination_path(ctx, stream_name, fmt, out_dir)
            try:
                relation = _landed_relation_of(
                    ctx, con, str(out_path), reader, _partition_columns(ctx)
                )
                rows = con.execute(f"SELECT * FROM {relation} LIMIT 1000").fetchall()
                cols = [d[0] for d in con.description]
            except Exception as exc:  # noqa: BLE001
                # A stream whose landed rows cannot be read is not scanned: say so where an
                # operator sees it, by the error's class only (its text can echo the SQL).
                LOG.warning(
                    "post_land_hook_read_failed stream=%s err=%s", stream_name, type(exc).__name__
                )
                if failures is not None:
                    failures[stream_name] = {"hook": None, "error": type(exc).__name__}
                continue
            if not rows:
                if scanned is not None and recognises:
                    scanned.append(stream_name)
                continue
            records = [dict(zip(cols, r, strict=False)) for r in rows]
            try:
                result = ctx.hook_chain.run(records, ctx={"classifications": {}})
            except Exception as exc:  # noqa: BLE001
                # Don't pass `exc` directly — userland hook errors can wrap
                # DuckDB exceptions whose messages may echo DSN-embedded creds.
                hook_id = getattr(exc, "fluid_hook", None)
                LOG.warning(
                    "hook_chain_run_failed stream=%s hook=%s err=%s",
                    stream_name,
                    hook_id,
                    type(exc).__name__,
                )
                if failures is not None:
                    failures[stream_name] = {"hook": hook_id, "error": type(exc).__name__}
                continue
            classifications = result.classifications if hasattr(result, "classifications") else {}
            pii_cols = sorted(col for col, tags in (classifications or {}).items() if tags)
            if scanned is not None and (recognises or pii_cols):
                scanned.append(stream_name)
            if pii_cols:
                findings[stream_name] = pii_cols
                LOG.info(
                    "pii_detected stream=%s columns=%s",
                    stream_name,
                    pii_cols,
                )
    finally:
        con.close()
    return findings


def _late_split_plan(ctx: RunContext) -> Optional[Tuple[str, float]]:
    """``(event-time column, allowed lateness in seconds)`` when the build declares a
    late-arrival policy and the contract names an event-time column, else ``None``."""
    from .._late_arrival import _detect_event_time_column, extract_late_arrival_policy

    policy = extract_late_arrival_policy(contract_or_source=ctx.source)
    if not policy.get("enabled"):
        return None
    expose_schemas: List[Dict[str, Any]] = []
    for expose in ctx.contract.get("exposes") or []:
        sch = (expose.get("contract") or {}).get("schema")
        if isinstance(sch, list):
            expose_schemas.extend(sch)
    column = _detect_event_time_column(expose_schemas)
    if not column:
        LOG.debug(
            "late_arrival_split_skipped: no event-time column found in "
            "contract.exposes[].contract.schema"
        )
        return None
    return column, float(policy["allowed_lateness_seconds"])


def _rows_to_split(con: Any, path: str, fmt: str, event_time_column: str) -> str:
    """The ``SELECT`` of the landed file at ``path`` (a SQL literal) for the split of its late rows.
    The file is written again from it, so a value of a CSV or JSON file is taken as it is there, and
    not as the type that DuckDB guesses: the text ``10.50`` would come back as ``10.5``. Only the
    event time is DuckDB's own, which knows more spellings of a date than a cast, and the offset of
    a time."""
    if fmt == "csv":
        guessed = f"SELECT * FROM read_csv_auto({path}, {_CSV_AS_WRITTEN})"
        as_written = f"SELECT * FROM read_csv({path}, all_varchar = true, {_CSV_AS_WRITTEN})"
    elif fmt in ("json", "ndjson"):
        guessed = json_read(con, f"SELECT * FROM read_json_auto({path})")
        described = con.execute(f"DESCRIBE {guessed}").fetchall()
        listed = ", ".join(f"{quote_ansi_string_literal(str(r[0]))}: 'JSON'" for r in described)
        as_written = (
            f"SELECT * FROM read_json({path}, format = 'newline_delimited', columns = {{{listed}}})"
        )
    else:
        return f"SELECT * FROM read_parquet({path})"
    names = [str(row[0]) for row in con.execute(f"DESCRIBE {guessed}").fetchall()]
    found = [name for name in names if name.lower() == event_time_column.lower()]
    if not found and _holds_no_row(con, f"({guessed})"):
        return f"SELECT CAST(NULL AS TIMESTAMP) AS {_as_a_name(event_time_column)} WHERE false"
    if not found:
        return guessed  # the splitter says so, and nothing is written again
    column = quoted(found[0])
    return (
        f"SELECT v.* REPLACE (w.{column} AS {column}) "
        f"FROM ({as_written}) AS v POSITIONAL JOIN ({guessed}) AS w"
    )


def _enforce_late_arrival_split(
    ctx: RunContext,
    stream_results: List[StreamResult],
    sink_format: str,
    skip: Sequence[str] = (),
) -> Dict[str, Dict[str, int]]:
    """Split landed rows into on-time vs late events per the contract's
    ``WatermarkSpec.allowed_lateness``.

    For each successful stream, register the landed file as a duckdb
    table, run the SQL splitter from
    :mod:`fluid_build.build_runners._late_arrival`, and overwrite the
    main file (now without the late rows) plus a sibling
    ``<basename>__late_events.<ext>`` file.

    Returns ``{stream: {"on_time": int, "late": int}}`` for facet
    surfacing. Empty dict when no policy is configured (early return)
    or no streams to process.
    """
    from .._late_arrival import split_late_events_in_duckdb

    plan = _late_split_plan(ctx)
    if plan is None:
        return {}
    event_time_column, budget_seconds = plan

    import duckdb

    fmt = (sink_format or "parquet").lower()
    out_dir = Path(ctx.workdir) / "out"
    reader_func = {
        "parquet": "read_parquet",
        "csv": "read_csv_auto",
        "json": "read_json_auto",
        "ndjson": "read_json_auto",
    }.get(fmt)
    writer_func = {
        "parquet": "FORMAT 'parquet'",
        "csv": "FORMAT 'csv', HEADER",
        "json": "FORMAT 'json'",
        "ndjson": "FORMAT 'json'",
    }.get(fmt)
    if reader_func is None or writer_func is None:
        LOG.debug(
            "late_arrival_split_skipped: format=%s not supported for split",
            fmt,
        )
        return {}

    results: Dict[str, Dict[str, int]] = {}
    lock_dir = _lock_dir_for(ctx)
    con = _connect_for_destination(ctx)
    try:
        for stream_result in stream_results:
            if stream_result.state != RunState.SUCCEEDED or stream_result.name in skip:
                continue
            stream_name = stream_result.name
            main_path = _resolve_destination_path(ctx, stream_name, fmt, out_dir)
            main_path_obj = Path(main_path)
            if not _artifact_exists(con, main_path, reader_func.split("(")[0]):
                continue
            late_path_obj = main_path_obj.with_name(
                main_path_obj.stem + "__late_events" + main_path_obj.suffix
            )

            with _target_lock(str(main_path_obj), lock_dir):
                # Stage data into temp tables, run the SQL split, then
                # overwrite the main file + write the late-events file.
                quoted_main = quote_ansi_string_literal(str(main_path_obj))
                quoted_late = quote_ansi_string_literal(str(late_path_obj))
                landed_rows = _rows_to_split(con, quoted_main, fmt, event_time_column)
                con.execute(f"CREATE OR REPLACE TABLE __la_main AS {landed_rows}")
                # The splitter appends to a side table that exists. The stream before this one
                # left its late rows there, and maybe other columns.
                con.execute("DROP TABLE IF EXISTS __la_side")

                try:
                    counts = split_late_events_in_duckdb(
                        con=con,
                        source_relation="__la_main",
                        side_output_relation="__la_side",
                        event_time_column=event_time_column,
                        allowed_lateness_seconds=budget_seconds,
                    )
                except Exception as exc:  # noqa: BLE001
                    LOG.warning(
                        "late_arrival_split_sql_failed: stream=%s err=%s",
                        stream_name,
                        exc,
                    )
                    continue

                if counts["late"] == 0:
                    # Nothing to do — leave the file alone. A full refresh replaced every
                    # row, so a side file an older run left no longer describes this file.
                    if ctx.source.mode is AcquisitionMode.FULL_REFRESH and not _is_remote_uri(
                        str(late_path_obj)
                    ):
                        _remove_quietly(str(late_path_obj))
                    results[stream_name] = counts
                    continue

                # Overwrite the main file (now without late rows) and emit
                # the side-output file. Use COPY ... TO ... so duckdb
                # handles the format details.
                # The side file goes first: if it fails, the late rows are still in the
                # main file, not only in memory.
                if (
                    ctx.source.mode is AcquisitionMode.INCREMENTAL_APPEND
                    and fmt in _SINK_READERS
                    and not _is_remote_uri(str(late_path_obj))
                    and late_path_obj.is_file()
                ):
                    # An earlier run's late rows stay: this run's join them.
                    _union_rewrite(
                        con,
                        str(late_path_obj),
                        fmt,
                        "__la_side",
                        # As the values of this run are read: each as it is in the file.
                        (
                            dict.fromkeys(_json_append_columns(ctx), "JSON")
                            if fmt in ("json", "ndjson")
                            else None
                        ),
                        ctx.run_id,
                        lock_dir,
                        stops=_declared_types.stops_at_a_changed_value(ctx),
                        newer=from_08_on(ctx.contract.get("fluidVersion")),
                    )
                elif fmt in _SINK_READERS and not _is_remote_uri(str(late_path_obj)):
                    # Temp file, fsync, rename: a crash never leaves a partial side file.
                    with _target_lock(str(late_path_obj), lock_dir):
                        _commit_select(
                            con, str(late_path_obj), fmt, "SELECT * FROM __la_side", ctx.run_id
                        )
                else:
                    con.execute(f"COPY __la_side TO {quoted_late} ({writer_func})")
                if fmt in _SINK_READERS and not _is_remote_uri(str(main_path_obj)):
                    # Same as the side file: a write that fails part way must not leave the
                    # landed file truncated. (The lock on the main file is already held.)
                    _commit_select(
                        con, str(main_path_obj), fmt, "SELECT * FROM __la_main", ctx.run_id
                    )
                else:
                    # A remote object is replaced whole by the store or not at all, so there
                    # is no partial file to leave.
                    con.execute(f"COPY __la_main TO {quoted_main} ({writer_func})")
                results[stream_name] = counts
                LOG.info(
                    "late_arrival_split: stream=%s on_time=%d late=%d side_output=%s",
                    stream_name,
                    counts["on_time"],
                    counts["late"],
                    late_path_obj,
                )
    finally:
        con.close()
    return results


def _dead_letter(
    writer: "DLQWriter",
    stream: str,
    rows: List[Any],
    columns: List[str],
    gate_reasons: Dict[str, str],
) -> None:
    """Write the rows the gates rejected to the stream's dead-letter file."""
    for row in rows:
        record = dict(zip(columns, row, strict=False))
        # Pick the most-specific reason: first gate whose column is non-conformant in this row.
        reason = "quality gate failed"
        for col_name, msg in gate_reasons.items():
            val = record.get(col_name)
            if val is None or val == "":
                reason = msg
                break
        writer.append(stream=stream, record=_jsonable(record), reason=reason)


def _jsonable(record: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce DuckDB row values into JSON-serialisable forms, also those inside a list or a
    struct: ``json.dumps`` raises on a date there as it does on its own.
    """
    # A fixed-size array comes as a tuple: as a column of its own it stays the text it was.
    return {k: str(v) if isinstance(v, tuple) else _json_value(v) for k, v in record.items()}


def _json_value(value: Any) -> Any:
    """``value`` as ``json.dumps`` takes it, what it holds included."""
    import datetime as _dt

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {_json_key(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(v) for v in value]
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    return str(value)  # a decimal, an interval, a UUID


def _json_key(key: Any) -> Any:
    """A MAP's key, which may be of any type, as a JSON object takes one."""
    if key is None or isinstance(key, (str, int, float)):
        return key
    return str(_json_value(key))


def _build_quality_predicates(
    gates: List[Dict[str, Any]],
) -> Tuple[str, str, Dict[str, str]]:
    """Convert quality gates into ``(good_where, bad_where, per_row_reason)``.

    Returns:

    * ``good_where`` — SQL fragment combined with AND; rows matching this
      pass every gate. Empty string when no gates are declared.
    * ``bad_where`` — every other row (``(good_where) IS NOT TRUE``), so that a row is
      in the table or in the dead-letter file, also when a comparison is unknown.
    * ``per_row_reason`` — column-name → human-readable reason map; the
      DLQ envelope's ``reason`` field is set per-record from this map
      based on which gate failed.

    Supported gates (covers the contracts shipped today):

    * ``rule: not_null`` — ``columns: [c1, c2, ...]`` — every listed
      column must be non-null.
    * ``rule: unique`` — single column; emits a window-count predicate.
    * ``rule: range`` — ``column: c, min: a, max: b``. A NULL passes.
    * ``rule: regex`` — ``column: c, pattern: '...'``. A NULL passes.

    A NULL passes ``range`` and ``regex`` as it does in ``hooks/quality_gate.py``,
    which the other engines read: ``not_null`` is the gate for a missing value.

    Other gate shapes give no predicate (:func:`unchecked_gates`).
    """
    good_clauses: List[str] = []
    reasons: Dict[str, str] = {}

    for gate in gates or []:
        rule = (gate.get("rule") or "").strip().lower()
        cols = gate.get("columns") or []
        col = gate.get("column")
        if rule == "not_null" and cols:
            for c in cols:
                c_safe = validate_ident(str(c))
                good_clauses.append(f"{_as_a_name(c_safe)} IS NOT NULL")
                reasons[c_safe] = f"not_null gate failed on column '{c_safe}'"
        elif rule == "range" and col is not None:
            c_safe = validate_ident(str(col))
            column = _as_a_name(c_safe)
            mn, mx = gate.get("min"), gate.get("max")
            parts = []
            if mn is not None:
                parts.append(f"{column} >= {quote_ansi_string_literal(str(mn))}")
            if mx is not None:
                parts.append(f"{column} <= {quote_ansi_string_literal(str(mx))}")
            if parts:
                good_clauses.append(f"({column} IS NULL OR ({' AND '.join(parts)}))")
                reasons.setdefault(
                    c_safe, f"range gate failed on column '{c_safe}' (min={mn} max={mx})"
                )
        elif rule == "regex" and col is not None and gate.get("pattern"):
            c_safe = validate_ident(str(col))
            column = _as_a_name(c_safe)
            pat = quote_ansi_string_literal(str(gate["pattern"]))
            good_clauses.append(f"({column} IS NULL OR regexp_matches({column}, {pat}))")
            reasons.setdefault(
                c_safe, f"regex gate failed on column '{c_safe}' (pattern={gate['pattern']!r})"
            )
        # Other rule shapes (unique, custom expression) need additional
        # treatment (window functions / arbitrary SQL) and are deferred.

    if not good_clauses:
        return "", "", {}
    good_where = " AND ".join(good_clauses)
    bad_where = f"({good_where}) IS NOT TRUE"
    return good_where, bad_where, reasons


#: The severities that report a failing record and store it. With ``error``, ``onError`` decides.
_REPORTED_SEVERITIES = ("info", "warn")


def _gate_entry(index: int, gate: Dict[str, Any]) -> Dict[str, Any]:
    """What a report says about a gate: the contract's own words, no value of a record."""
    rule = str(gate.get("rule") or "").strip().lower()
    single = [gate["column"]] if gate.get("column") else []
    several = gate.get("columns") or []
    columns = (several or single) if rule == "not_null" else (single or several)
    return {
        "gate": index,
        "rule": rule,
        "columns": [str(c) for c in columns],
        "severity": str(gate.get("severity") or "error"),
    }


def _gate_name(entry: Dict[str, Any]) -> str:
    on = f" on {', '.join(entry['columns'])}" if entry["columns"] else ""
    return f"gates[{entry['gate']}] {entry['rule']}{on}"


def unchecked_gates(gates: List[Dict[str, Any]]) -> List[str]:
    """The names of the gates that a DuckDB build does not check."""
    unchecked = []
    for index, gate in enumerate(gates):
        # A column name that cannot be used is not this: the run refuses it.
        with contextlib.suppress(ValueError):
            if not _build_quality_predicates([gate])[0]:
                unchecked.append(_gate_name(_gate_entry(index, gate)))
    return unchecked


def _is_checked(gate: Dict[str, Any]) -> bool:
    try:
        return bool(_build_quality_predicates([gate])[0])
    except ValueError:  # a name that cannot be used: the run refuses it
        return True


def _gate_failures(
    con: Any, sel: str, gates: List[Tuple[int, Dict[str, Any]]], stream: str
) -> Tuple[int, List[Dict[str, Any]]]:
    """How many rows of ``sel`` fail one of ``gates`` (``(index, gate)`` pairs), and an entry
    for each gate that a row fails. Only counts are read."""
    checked = [(i, gate, _build_quality_predicates([gate])[0]) for i, gate in gates]
    checked = [c for c in checked if c[2]]
    if not checked:
        return 0, []
    wheres = [where for _, _, where in checked]
    counts = ", ".join(
        f"COUNT(*) FILTER (WHERE ({where}) IS NOT TRUE)"
        for where in [" AND ".join(wheres), *wheres]
    )
    rows, _ = _rejected_rows(con, f"SELECT {counts} FROM ({sel})", stream)  # nosec B608
    total, *each = rows[0]
    entries = [
        {"stream": stream, **_gate_entry(i, gate), "records": n}
        for (i, gate, _), n in zip(checked, each, strict=True)
        if n
    ]
    return total, entries


def _log_gate_failures(entries: List[Dict[str, Any]]) -> None:
    for entry in entries:
        LOG.log(
            logging.INFO if entry["severity"] == "info" else logging.WARNING,
            "duckdb.quality stream=%s gate=%s severity=%s failed_records=%d",
            entry["stream"],
            _gate_name(entry),
            entry["severity"],
            entry["records"],
        )


class _GateStop(RuntimeError):
    """Rows failed an ``error`` gate and the contract lets none of them be left out."""


#: What a run leaves that fails after a write no rename could hold back.
_WRITTEN_ALL_THE_SAME = (
    "The records that passed are written, and the position did not move: in incremental_append "
    "the next run adds them a second time, so delete the files this run wrote first."
)


def _gate_stop_reason(
    stream: str,
    rejected: int,
    failed: List[Dict[str, Any]],
    on_error: str,
    written: bool = False,
) -> str:
    named = "; ".join(f"{_gate_name(e)}: {e['records']}" for e in failed)
    why = "onError is abort_run" if on_error == "abort_run" else "delivery.dlq.enabled is false"
    said = f"{rejected} record(s) of stream '{stream}' failed a quality gate of severity error"
    if written:
        return (
            f"{said} ({named}). {why}, and such a record arrived while the run wrote. This "
            f"destination is written without a temporary file. {_WRITTEN_ALL_THE_SAME}"
        )
    return f"{said} ({named}). {why}, so nothing of the stream was written and its position did not move."


@dataclass
class _StreamGates:
    """What the gates make of one stream's records. :meth:`look` reads the source, so it is
    asked after the records to write have been read: one that arrives in between is then
    counted or dead-lettered, and never only left out of the write."""

    con: Any
    stream: str
    sel: str
    #: The rows that a dead-letter file takes, ``""`` where none takes any.
    bad_sel: str
    #: The ``error`` gates where no file takes what they reject.
    left_out: List[Tuple[int, Dict[str, Any]]]
    reported_gates: List[Tuple[int, Dict[str, Any]]]
    reasons: Dict[str, str]
    dead_letters: Callable[[], "DLQWriter"]
    on_error: str
    stops: bool
    rows: List[Any] = dataclasses.field(default_factory=list)
    columns: List[str] = dataclasses.field(default_factory=list)
    dropped: int = 0
    failed: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    reported: List[Dict[str, Any]] = dataclasses.field(default_factory=list)

    def look(self, written: bool = False) -> None:
        """Count or read what the gates reject and open the dead-letter file for it. Raises
        when the run stops, or when the file cannot take the records. ``written`` says that
        the records that passed are in the destination already."""
        try:
            self._look(written)
        except _RejectedRowsUnread:
            if not written:
                raise
            raise _RejectedRowsUnread(
                f"the rows of stream '{self.stream}' that the quality gates rejected could not "
                f"be read again after the write. {_WRITTEN_ALL_THE_SAME}"
            ) from None

    def _look(self, written: bool) -> None:
        _, self.reported = _gate_failures(self.con, self.sel, self.reported_gates, self.stream)
        if self.left_out:
            self.dropped, self.failed = _gate_failures(
                self.con, self.sel, self.left_out, self.stream
            )
            if self.dropped and self.stops:
                raise _GateStop(
                    _gate_stop_reason(
                        self.stream, self.dropped, self.failed, self.on_error, written
                    )
                )
        elif self.bad_sel:
            self.rows, self.columns = _rejected_rows(self.con, self.bad_sel, self.stream)
            if self.rows:
                writer = self.dead_letters()
                writer.open(self.stream)
                if writer.overflows(len(self.rows)):
                    # Writes up to the limit and raises.
                    _dead_letter(writer, self.stream, self.rows, self.columns, self.reasons)


def _stopped_by_gates(
    con: Any,
    ctx: RunContext,
    streams: List[str],
    error_gates: List[Tuple[int, Dict[str, Any]]],
    reported_gates: List[Tuple[int, Dict[str, Any]]],
    on_error: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Why the gates stop one of ``streams``, else ``""``, and what the ``reported_gates`` count
    in all of them: asked before any stream is written."""
    reasons: List[str] = []
    reported: List[Dict[str, Any]] = []
    for stream in streams:
        try:
            sel, _ = _apply_incremental_filter(
                ctx, stream, _select_for_stream(con, ctx, stream), con
            )
            rejected, failed = _gate_failures(con, sel, error_gates, stream)
            reported += _gate_failures(con, sel, reported_gates, stream)[1]
        except Exception:  # noqa: BLE001 - the stream's own run reports it
            continue
        if rejected:
            reasons.append(_gate_stop_reason(stream, rejected, failed, on_error))
    return " ".join(reasons), reported


def _apply_incremental_filter(
    ctx: RunContext, stream: str, base_sel: str, con: Any = None
) -> Tuple[str, Optional[Any]]:
    """Wrap a base SELECT with an incremental cursor filter.

    Returns ``(filtered_sql, last_cursor_value)``. When the source mode
    is full_refresh / cdc / streaming OR the contract didn't declare
    ``cursor_field``, the SELECT passes through unchanged and
    ``last_cursor_value`` is ``None``.

    The cursor value is read from ``ctx.state_store.get_cursor(...)``
    and quoted via :func:`quote_ansi_string_literal` so a tampered state
    file can't inject SQL into the WHERE clause.
    """
    if ctx.source.mode not in _INCREMENTAL_MODES:
        return base_sel, None
    cursor_field = ctx.source.cursor_field
    if not cursor_field:
        # Mode declared incremental but no cursor column — the contract
        # author needs to add ``properties.source.cursor_field``. Don't
        # silently fall back to full refresh; that would be a confusing
        # data-correctness bug.
        raise ValueError(
            f"source.mode={ctx.source.mode.value} requires "
            "properties.source.cursor_field to be set."
        )
    cursor_field_safe = _as_a_name(cursor_field)
    last_cursor = ctx.state_store.get_cursor(ctx.product_id, ctx.build_id, stream)
    if last_cursor is None:
        # First run for this stream. Treat as full refresh; subsequent
        # runs will use the cursor that's persisted at end-of-run.
        return base_sel, None
    last_value = last_cursor.value
    # ``_cursor_comparison`` builds the predicate: an instant comparison for a
    # timestamp cursor, which no session time zone can shift, and a plain
    # literal for a scalar one. It quotes through ``quote_ansi_string_literal``,
    # so a tampered state file cannot inject SQL into the WHERE clause.
    column_type = _cursor_column_type(con, base_sel, cursor_field_safe) if con is not None else None
    if column_type == "VARCHAR":
        _warn_rows_left_out(con, base_sel, stream, cursor_field_safe, str(last_value))
    predicate = _cursor_comparison(cursor_field_safe, last_value, column_type)
    filtered = f"SELECT * FROM ({base_sel}) WHERE {predicate}"
    return filtered, last_value


def _warn_rows_left_out(
    con: Any, base_sel: str, stream: str, field_sql: str, position: str
) -> None:
    """Warn of the rows that the filter leaves out because the cursor is text: their number is
    greater than the position, and their text is not. Asked only where the position is a number."""
    if not re.fullmatch(r"\s*[+-]?\d+(\.\d+)?\s*", position):
        return
    literal = quote_ansi_string_literal(position)
    greater = f"TRY_CAST({field_sql} AS DECIMAL(38, 9)) > CAST({literal} AS DECIMAL(38, 9))"
    try:
        rows = con.execute(  # nosec B608
            f"SELECT count(*) FROM ({base_sel}) WHERE {greater} AND {field_sql} <= {literal}"
        ).fetchall()
    except Exception:  # noqa: BLE001 - the load itself says what is wrong with the source
        return
    if rows and rows[0][0]:
        LOG.warning(
            "duckdb.cursor.rows_left_out stream=%s rows=%s: the cursor_field %s is text, and as "
            "text 10 comes before 9, so these rows with a greater number are not loaded. Read it "
            "as a number, or use another cursor_field.",
            stream,
            rows[0][0],
            field_sql.strip('"'),
        )


#: A trailing UTC offset on a timestamp DuckDB rendered as text: ``Z``, or a
#: sign and 2-4 digits with an optional colon (``+00``, ``-0400``, ``-04:00``).
#: Matched explicitly rather than left to :meth:`datetime.fromisoformat`, so that
#: the split does not depend on which spellings it accepts.
_CURSOR_OFFSET_RE = re.compile(r"(?P<head>.*?)(?P<off>Z|[+-]\d{2}:?(?:\d{2})?)$")


def _canonical_cursor_text(value: Any) -> str:
    """``value`` as cursor text whose meaning does not depend on DuckDB's version.

    A cursor is stored as text and pasted into ``WHERE <field> > '<text>'`` as
    an UNTYPED literal, so that text has to denote one instant whatever the
    column resolved to. DuckDB 1.5 reads a JSON timestamp carrying ``Z`` as a
    naive TIMESTAMP and 2.0 reads it as TIMESTAMP WITH TIME ZONE, so the two
    disagree about what an offset-bearing literal means.

    An offset-bearing timestamp is therefore converted to UTC and rendered
    WITHOUT an offset. Naive-UTC text denotes the same instant against a naive
    TIMESTAMP column, and it is the text the instant comparison in
    :func:`_cursor_comparison` reads as UTC against a TIMESTAMPTZ one.

    This is also what repairs state already on disk, so no cursor file has to be
    rewritten. A shipped DuckDB 2.0 install on a host with a non-zero offset
    persisted cursors like ``2026-05-01 10:00:00-04:00``; DuckDB 1.5 drops that
    offset when it coerces to a naive TIMESTAMP, which moves the ``>`` boundary
    and re-emits rows (measured: a row duplicated even with the time zone
    pinned). Normalising on read closes that.

    Anything that is not an offset-bearing timestamp is returned as its own
    text, unchanged: an integer cursor, an opaque string, an already-naive
    timestamp. A value that looks like it carries an offset but does not parse
    is also returned unchanged -- a cursor whose text we do not understand is
    left exactly as the previous release compared it.
    """
    text = str(value)
    match = _CURSOR_OFFSET_RE.match(text)
    if match is None:
        return text
    head, off = match.group("head"), match.group("off")
    if off == "Z":
        normalised = head + "+00:00"
    else:
        digits = off.replace(":", "")
        if len(digits) == 3:  # '+04' -> '+04:00'
            normalised = head + digits + ":00"
        elif len(digits) == 5:
            normalised = head + digits[:3] + ":" + digits[3:]
        else:
            return text
    try:
        parsed = datetime.fromisoformat(normalised)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        return text
    try:
        shifted = parsed.astimezone(timezone.utc)
    except (OverflowError, OSError):
        # Converting year 1 or year 9999 across a non-zero offset leaves
        # datetime's range. Such a cursor is not a real high-water mark, and
        # returning it unchanged keeps the previous release's behaviour rather
        # than failing the run on it.
        return text
    return shifted.replace(tzinfo=None).isoformat(sep=" ")


#: The column types ``epoch_us`` accepts. Measured on duckdb 1.5.6 and 2.0.0,
#: identically: every other type -- VARCHAR, INTEGER, DECIMAL, the ``"NULL"``
#: of an all-null column -- raises BinderException, so the instant comparison
#: must never be emitted for one.
_EPOCH_US_TYPES = frozenset(
    {
        "TIMESTAMP",
        "TIMESTAMP WITH TIME ZONE",
        "TIMESTAMPTZ",
        "TIMESTAMP_S",
        "TIMESTAMP_MS",
        "TIMESTAMP_NS",
        "TIMESTAMPTZ_NS",
        "DATE",
        "TIME",
    }
)


def _as_a_name(column: str) -> str:
    """``column``, a valid name, in quotes: ``at``, ``order`` and ``end`` are words of SQL too."""
    return f'"{validate_ident(column)}"'


def _cursor_column_type(con: Any, base_sel: str, field_sql: str) -> Optional[str]:
    """The declared type of the cursor column in ``base_sel``, or ``None``.

    Asked of the source, not guessed from the cursor's text. The value's shape
    is not enough: a VARCHAR column holding ``'2026-05-01 10:00:00'`` yields a
    cursor that looks exactly like a timestamp, and ``epoch_us`` on VARCHAR is a
    BinderException that would fail every incremental run on such a column.

    ``LIMIT 0``, so this costs a bind and no scan. ``None`` when the probe
    cannot answer -- a source that will not bind here fails informatively on the
    real query a moment later, so this never raises on its own.
    """
    try:
        rows = con.execute(f"SELECT typeof({field_sql}) FROM ({base_sel}) LIMIT 1").fetchall()
    except Exception:
        return None
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0]).strip().upper()
    # An empty source binds but returns no row: ask DuckDB for the column's
    # type from the relation's own schema instead.
    try:
        described = con.execute(f"DESCRIBE SELECT {field_sql} FROM ({base_sel})").fetchall()
    except Exception:
        return None
    return str(described[0][1]).strip().upper() if described and len(described[0]) > 1 else None


def _cursor_comparison(
    field_sql: str, value: Any, column_type: Optional[str], operator: str = ">"
) -> str:
    """The incremental ``>`` predicate for one cursor, free of the session time zone.

    A plain ``<field> > '<text>'`` is not safe for a timestamp. The literal is
    untyped, so DuckDB coerces it to the column's type, and on DuckDB 2.0 a JSON
    timestamp column resolves to TIMESTAMP WITH TIME ZONE, where a naive literal
    is read in the session time zone -- the host's, unless something pins it.
    The boundary then moves by the host's UTC offset and rows are silently
    skipped or re-emitted.

    Comparing INSTANTS removes the ambiguity: ``epoch_us`` of a TIMESTAMP WITH
    TIME ZONE is its instant, and of a naive TIMESTAMP is that time read as UTC,
    which is exactly what :func:`_canonical_cursor_text` renders. The same
    predicate is therefore correct on 1.5 and 2.0 and under any host zone
    (measured: the plain literal returns 1 row where 2 are due, on 2.0 at
    UTC-4; this returns 2 on both versions under both zones).

    Only for a column type ``epoch_us`` accepts (:data:`_EPOCH_US_TYPES`).
    Every other type -- VARCHAR, INTEGER, DECIMAL -- keeps the plain
    comparison, because ``epoch_us`` raises BinderException on it. The decision
    is the COLUMN's type, never the cursor text's shape: a VARCHAR column of
    timestamp-looking strings produces a cursor indistinguishable from a real
    timestamp's.

    The comparison does not lean on the pin either: the connections that land rows
    set their session zone to UTC (``pin_session_zone_to_utc``, ``SET GLOBAL`` once
    connected, which a DuckDB without ICU lets go), but ``TimeZone`` is an ICU-backed
    setting, so where ICU is absent there is nothing to pin, and a connection that is
    not pinned keeps the host's zone. ``epoch_us`` needs no extension and no setting
    (verified with autoload disabled and an empty extension directory).

    The cost, accepted deliberately: wrapping the column in a function can stop
    the predicate being pushed into the Parquet or JSON reader, so a large
    source scans more than it would have. Correct rows beat a faster wrong
    answer, and only a temporal column takes this path.
    """
    text = _canonical_cursor_text(value)
    literal = quote_ansi_string_literal(text)
    if column_type and column_type.split("(", 1)[0].strip() in _EPOCH_US_TYPES:
        return f"epoch_us({field_sql}) {operator} epoch_us(TIMESTAMP {literal})"
    return f"{field_sql} {operator} {literal}"


def _cursor_after_run(
    ctx: RunContext,
    stream: str,
    out_path: str,
    sink_format: str,
    appended: Mapping[str, Any],
    before: Any = None,
) -> Optional["Cursor"]:
    """The position after an incremental run: the greatest cursor value of the rows it landed,
    or None when there is none to save. The caller saves it.

    ``appended`` is what an append knows of its own rows: their greatest value (``cursor_max``),
    or the files of a partitioned table that hold them (``files``). The other rows of the place
    can be another build's, whose values say nothing here: taken for this one's, its later rows
    with lower values never came. Any other run wrote the whole file, which is read back with
    duckdb, so that the upstream source is not asked again. None when mode != incremental.
    """
    if ctx.source.mode not in _INCREMENTAL_MODES:
        return None
    cursor_field = ctx.source.cursor_field
    if not cursor_field:
        return None
    cursor_field_safe = _as_a_name(cursor_field)

    import duckdb

    from fluid_build.api.state import Cursor

    fmt = sink_format.lower()
    if fmt == "parquet":
        reader = "read_parquet"
    elif fmt == "csv":
        reader = "read_csv_auto"
    elif fmt in ("json", "ndjson"):
        reader = "read_json_auto"
    else:
        return None  # unsupported sink for cursor read-back

    new_value = appended.get("cursor_max")
    files = appended.get("files") or ()
    no_new_row = bool(appended) and new_value is None and not files
    if no_new_row and before is not None and from_08_on(ctx.contract.get("fluidVersion")):
        new_value = before  # the position of this place, which no row has moved
    if new_value is None:
        con = _connect_for_destination(ctx)
        try:
            relation = _landed_relation_of(
                ctx, con, out_path, reader, _partition_columns(ctx), files
            )
            # Not MAX: DuckDB 1.5.0 answers it for a text column of a Parquet file from the
            # file's statistics, which hold eight characters of it.
            top = f"arg_max({cursor_field_safe}, {cursor_field_safe})"
            if reader == "read_json_auto" and _holds_no_row(con, relation):
                return None
            row = first_row(con.execute(f"SELECT {top} FROM {relation}"))
            new_value = row[0] if row is not None else None
            if new_value is None and files:  # named in another way: the whole table, as ever
                relation = _landed_relation_of(ctx, con, out_path, reader, _partition_columns(ctx))
                row = first_row(con.execute(f"SELECT {top} FROM {relation}"))
                new_value = row[0] if row is not None else None
            if no_new_row and new_value is not None:
                late = _late_file_path(out_path)
                if _late_split_plan(ctx) is not None and os.path.isfile(late):
                    # A late row is landed too: without it the position would fall back, and the
                    # row would come again and again.
                    relation = (
                        f"(SELECT {cursor_field_safe} FROM {relation} UNION ALL SELECT "
                        f"{cursor_field_safe} FROM {reader}({quote_ansi_string_literal(late)}))"
                    )
                new_value = _without_a_new_row(ctx, con, stream, relation, top, new_value, before)
        except duckdb.Error:
            if not no_new_row or before is None:
                raise
            new_value = before  # nothing was written, so the position can stay
        finally:
            con.close()
    if new_value is None:
        return None
    return Cursor(
        stream=stream,
        value=_canonical_cursor_text(new_value),
        updated_at=utc_now_iso(),
    )


def _without_a_new_row(
    ctx: RunContext, con: Any, stream: str, relation: str, top: str, greatest: Any, before: Any
) -> Any:
    """The position after an append that had no row, into a place whose ``greatest`` value
    ``top`` finds in ``relation``: ``before``, the one that the run started from. Before FLUID
    0.8 a build has one position for every place, and the last run can have been into another
    one: a place that is behind it takes the position back, so that its next run catches up."""
    if before is None:
        others = bool(_builds_beside(ctx, stream)) or holds_rows_of_others_alone(
            ctx, stream, _place_of_stream(ctx, stream)
        )
        return None if others else greatest
    try:
        kind = str(con.execute(f"DESCRIBE SELECT {top} AS top FROM {relation}").fetchall()[0][1])
        behind = _cursor_comparison("top", before, kind, "<")
        row = first_row(
            con.execute(f"SELECT {behind}, top FROM (SELECT {top} AS top FROM {relation})")
        )
    except Exception:  # noqa: BLE001 - two kinds of values: the place counts, as it always did
        return greatest
    return row[1] if row is not None and row[0] else before


def _save_cursor(ctx: RunContext, cursor: Optional["Cursor"]) -> bool:
    """Save the position a run reached; False when there is none."""
    if cursor is None:
        return False
    ctx.state_store.set_cursor(ctx.product_id, ctx.build_id, cursor)
    return True


def _loaded_into_bigquery(
    ctx: RunContext,
    result: StreamResult,
    staged: str,
    target: Dict[str, Any],
    sink_format: str,
    cursor: Optional["Cursor"],
) -> Tuple[StreamResult, Dict[str, Any]]:
    """Load the ``staged`` file of a stream into its table, then save ``cursor``, its position.
    Returns the stream's result, failed when either did not work, and the facts of the load."""
    from .._bigquery_load import load_file

    try:
        load = load_file(
            staged,
            target,
            mode=_mode_name(ctx),
            sink_format=sink_format,
            expected_rows=_count_file_rows(staged, sink_format),
            logger=LOG,
        )
    except Exception as exc:  # noqa: BLE001
        error = f"bigquery load: {type(exc).__name__}: {exc}"
        return dataclasses.replace(result, state=RunState.FAILED, error=error), {}
    try:
        return dataclasses.replace(result, cursor_advanced=_save_cursor(ctx, cursor)), load
    except Exception as exc:  # noqa: BLE001
        error = (
            "the rows are in the table, but the position of the build could not be saved, so the "
            f"next run would load them again: {type(exc).__name__}: {exc}"
        )
        return dataclasses.replace(result, state=RunState.FAILED, error=error), load


def _check_dlq_rows_distort(
    con: Any,
    masker: "LandingMasker",
    sel: str,
    stream: str,
    quality_gates: Any,
) -> None:
    """Treat the rows the gates would route to the dead-letter file before the first COPY, so
    a row that cannot be distorted fails the run while nothing is written. The rows are folded
    into one hash and dropped; the engine's own refusal reaches the caller."""
    good_where, bad_where, _reasons = _build_quality_predicates(quality_gates)
    if not good_where:
        return
    bad_sel = f"SELECT * FROM ({sel}) WHERE {bad_where}"
    columns = masker.landed_columns(con, sel, stream)
    # hash() of the whole row reads every projected column, so the engine evaluates each
    # distortion (and raises its refusal) without holding the rows or reading a result partway.
    first_row(
        con.execute(f"SELECT max(hash(t)) FROM ({masker.projection(bad_sel, columns, con)}) AS t")
    )


class _RejectedRowsUnread(RuntimeError):
    """The rows a stream's quality gates rejected could not be read."""


def _rejected_rows(con: Any, bad_sel: str, stream: str) -> Tuple[List[Any], List[str]]:
    """The rows of ``bad_sel``, those the gates reject, and their column names."""
    # The query first: what is wrong with it, such as a gate that does not fit its column, is
    # said in DuckDB's own words, as the write of the table says it. Only the fetch hides them.
    con.execute(f"DESCRIBE SELECT * FROM ({bad_sel})").fetchall()  # nosec B608
    try:
        rows = con.execute(bad_sel).fetchall()
        return rows, [d[0] for d in con.description]
    except Exception as exc:  # noqa: BLE001
        # Only the class: a DuckDB error message can echo SQL with credentials from a DSN.
        kind = type(exc).__name__
        LOG.warning("duckdb.dlq.fetch_failed stream=%s err=%s", stream, kind)
        raise _RejectedRowsUnread(
            f"the rows that the quality gates rejected could not be read ({kind}). Nothing of "
            f"stream '{stream}' was written and its position did not move."
        ) from None


def _landing_masker(ctx: RunContext) -> Optional["LandingMasker"]:
    """The build's ``policy.privacy.masking`` as a :class:`LandingMasker`, or None.

    Raises :class:`MaskingPolicyError` for a rule that cannot be applied as
    written (an unset salt, ``k_anonymity``, a non-string declared type), or
    when DuckDB cannot register the UDFs because numpy is missing: the caller
    refuses the run, since landing the column untreated is the one outcome a
    masking rule rules out. One masker treats every stream, so an output with a rule
    that the first one does not have is refused too (:func:`rules_not_applied`).
    """
    from .._acquisition_common import landed_exposes
    from .._masking import (
        LandingMasker,
        MaskingPolicyError,
        require_udf_dependencies,
        rules_not_applied,
    )

    not_applied = rules_not_applied(landed_exposes(ctx, "duckdb"))
    if not_applied:
        raise MaskingPolicyError(not_applied)
    cursor_field = ctx.source.cursor_field if ctx.source.mode in _INCREMENTAL_MODES else None
    masker = LandingMasker.for_expose(
        _build_expose(ctx), cursor_field=cursor_field, contract=ctx.contract
    )
    if masker is not None and masker.needs_udfs:
        # Here rather than only in ``masker.install``, so the refusal comes
        # before anything connects and names the extra to install.
        require_udf_dependencies()
    return masker


def _execute(ctx: RunContext, runner: DuckdbRunner) -> RunResult:
    import duckdb

    from .._acquisition_common import landed_exposes, own_build_properties
    from .._acquisition_destination import outputs_another_stage_delivers, refused_outputs
    from .._masking import MaskingPolicyError

    streams_to_run = list(ctx.source.streams) or runner._infer_streams(ctx)
    warn_options_not_read(ctx, "duckdb", LOG)
    # Two builds that run under one id cannot be told apart: neither may take the other's
    # expose or quality gates.
    try:
        build_props = own_build_properties(ctx, "duckdb")
    except ValueError as exc:
        started_at = emit_start_lineage_event(ctx)
        return _refused_run(ctx, streams_to_run, started_at, time.time(), str(exc))
    # An output that is no exposeId (or none beside several exposes) refuses here, typed,
    # before the gate, a write or a run-start event.
    _build_expose(ctx)
    # Before the schema gate, so a masked column declared with a type its
    # strategy cannot produce is refused with that reason rather than reported
    # as drift; and before anything connects, so a refused run touches nothing.
    # A refused run is still a run on the lineage stream: it gets the START
    # that ``begin_acquisition_run`` would have emitted, so the FAIL that
    # ``execute_duckdb_build`` emits for it is not an orphan.
    try:
        masker = _landing_masker(ctx)
    except MaskingPolicyError as exc:
        started_at = emit_start_lineage_event(ctx)
        return _refused_run(ctx, streams_to_run, started_at, time.time(), f"masking: {exc}")
    refused_layout = _refused_partitioned_destination(ctx, streams_to_run)
    if refused_layout:
        started_at = emit_start_lineage_event(ctx)
        return _refused_run(ctx, streams_to_run, started_at, time.time(), refused_layout)
    outputs = landed_exposes(ctx, "duckdb")
    refused = _refused_destination(ctx, streams_to_run) or refused_outputs(
        outputs,
        len(streams_to_run),
    )
    if refused:
        started_at = emit_start_lineage_event(ctx)
        return _refused_run(ctx, streams_to_run, started_at, time.time(), refused)
    for said in outputs_another_stage_delivers(outputs):
        LOG.warning(said)
    partition_by = _partition_columns(ctx)
    # A json append reads the old rows back by declared type: refuse before any write
    # (and before the run opens) when the expose declares none.
    json_columns: Optional[Dict[str, str]] = None
    if _json_append_to_local_file(ctx, streams_to_run, partition_by):
        json_columns = _json_append_columns(ctx)

    # A BigQuery binding lands the file locally and a load job moves it into
    # the table (see ``_bigquery_load``). Refuse the shapes that path cannot
    # load, and a table whose project nothing names, before the schema gate
    # below reads the source, rather than land somewhere else and succeed.
    sink_format = (ctx.sink.format or "parquet").lower()
    bq_target = _bigquery_target(ctx)
    if bq_target is not None:
        from .._bigquery_load import no_project_reason, unsupported_reason

        reason = unsupported_reason(
            _mode_name(ctx), sink_format, len(streams_to_run)
        ) or no_project_reason(bq_target)
        if reason:
            started_at = emit_start_lineage_event(ctx)
            return _refused_run(
                ctx, streams_to_run, started_at, time.time(), f"bigquery load: {reason}"
            )

    # Every stream's file is asked about before one lands.
    refused_file, file_warnings = _check_source_files(ctx, streams_to_run)
    if refused_file:
        started_at = emit_start_lineage_event(ctx)
        return _refused_run(ctx, streams_to_run, started_at, time.time(), refused_file)
    for warning in file_warnings:
        LOG.warning("duckdb.source.format %s", warning)

    # Refused for every destination before anything is read. A partitioned Glue table and a
    # BigQuery load have said so above, in their own words.
    refused_write = refused_mode("duckdb", ctx.source.mode.value)
    if refused_write:
        started_at = emit_start_lineage_event(ctx)
        return _refused_run(ctx, streams_to_run, started_at, time.time(), refused_write)
    try:
        known = _settle_positions(ctx, streams_to_run)
        refused_append = _refused_append(ctx, streams_to_run[0], known.get(streams_to_run[0]))
    except NoPosition as exc:
        refused_append = f"position: {exc}"
    if refused_append:
        started_at = emit_start_lineage_event(ctx)
        return _refused_run(ctx, streams_to_run, started_at, time.time(), refused_append)

    # Shared run-opening chokepoint: timestamp + schema-evolution gate +
    # duration clock + the OpenLineage START event. duckdb previously
    # inlined the first three and therefore emitted no lineage at all,
    # even though it is the default engine.
    started_at, t_start = begin_acquisition_run(ctx, runner)
    out_dir = Path(ctx.workdir) / "out"
    out_dir.mkdir(parents=True, exist_ok=True)

    # A Databricks binding lands the file locally, uploads it to a Unity Catalog volume and
    # loads the table fluid apply created (see ``_databricks_load``). Everything it needs is
    # checked before any work runs: it must never land somewhere else and succeed.
    dbx_landing = None
    if _is_databricks_binding(ctx):
        from .._databricks_load import (
            DatabricksLoadError,
            databricks_load_target,
            open_landing,
        )
        from .._databricks_load import (
            unsupported_reason as databricks_unsupported_reason,
        )

        try:
            expose = _build_expose(ctx) or {}
            dbx_target = databricks_load_target(expose.get("binding") or {}, expose)
            reason = databricks_unsupported_reason(
                _mode_name(ctx), sink_format, len(streams_to_run)
            )
            if reason:
                raise DatabricksLoadError(reason)
            if dbx_target is None:  # unreachable: _is_databricks_binding said it is
                raise DatabricksLoadError("the binding does not name a Databricks table")
            dbx_landing = open_landing(dbx_target)
        except DatabricksLoadError as exc:
            return _refused_run(ctx, streams_to_run, started_at, t_start, f"databricks load: {exc}")

    stream_results: List[StreamResult] = []
    failures = 0
    records_total = 0
    empty_files: Set[str] = set()  # warned of once, though several streams may read one
    # Where each stream's rows went, and whether every count is the write's
    # own; recorded as ``facets.landed`` (see ``_landed_facet``).
    destinations: Dict[str, str] = {}
    counted_at_write = True
    # A partitioned Glue table: what Athena reads of it, and ``facets.partition_registration``.
    layout = _glue_layout_of(ctx) if partition_by else None
    partition_facets: Dict[str, Any] = {}

    # DLQ writer — created lazily on first bad-row hit so contracts
    # without quality gates pay zero overhead. Quality config comes
    # from ``properties.quality`` on the build (read once via the
    # acquisition-common props extractor).
    from .._dlq import DLQConfig, DLQOverflowError, DLQWriter

    quality_config = build_props.get("quality") or {}
    quality_gates = quality_config.get("gates") or []
    # FLUID's own default holds from 0.7.7 on; an older contract keeps the result it had.
    default = "route_to_dlq" if at_least(ctx.contract.get("fluidVersion"), "0.7.7") else "fail"
    on_error = (quality_config.get("onError") or default).strip().lower()
    reported_gates: List[Tuple[int, Dict[str, Any]]] = []
    error_gates: List[Tuple[int, Dict[str, Any]]] = []
    for index, gate in enumerate(quality_gates):
        counted_only = gate.get("severity") in _REPORTED_SEVERITIES
        (reported_gates if counted_only else error_gates).append((index, gate))
    error_only = [gate for _, gate in error_gates]
    # Of delivery.dlq only ``enabled`` is read here.
    queue_on = ((build_props.get("delivery") or {}).get("dlq") or {}).get("enabled") is not False
    stops = on_error == "abort_run" or (not queue_on and on_error != "best_effort")
    drops = not queue_on and not stops
    gate_failures: List[Dict[str, Any]] = []
    dropped_total = 0
    dlq_writer: Optional[DLQWriter] = None
    dlq_total_records = 0
    # Set the moment a stream's masked COPY has written, whatever the stream's step after it
    # (cursor write, partition check) makes of its state.
    copy_written = False
    # An append splits its own rows at land time (earlier runs' rows are never
    # reclassified); the post-land split then skips those streams.
    append_late_plan = (
        _late_split_plan(ctx) if ctx.source.mode is AcquisitionMode.INCREMENTAL_APPEND else None
    )
    appended_late: Dict[str, Dict[str, int]] = {}
    # A position moves only when the rows are where the expose is: for BigQuery that is after the
    # load. It is read before it, while the late rows are still in the file.
    cursors_after_load: Dict[str, Optional["Cursor"]] = {}

    def dead_letter_writer() -> "DLQWriter":
        nonlocal dlq_writer
        if dlq_writer is None:
            # The schema gives a DuckDB build no place to raise the cap.
            dlq_writer = DLQWriter(
                config=dataclasses.replace(
                    DLQConfig.from_dict(quality_config.get("dlq")), cap_setting=""
                ),
                run_id=ctx.run_id,
                default_root=Path(ctx.workdir) / ".fluid",
                product_id=ctx.product_id,
                build_id=ctx.build_id,
            )
        return dlq_writer

    unnameable = _stream_files_refusal(ctx, streams_to_run, out_dir)
    if unnameable:
        return _refused_run(ctx, streams_to_run, started_at, t_start, unnameable)
    try:
        con = secure_duckdb_connect(
            ":memory:",
            allow=_run_allowlist(ctx, streams_to_run, sink_format),
            before_lock=lambda c: _prepare_landing(c, runner, ctx),
        )
    except DuckDBSandboxError as exc:
        # A location the build may not read or write, asked as the connection opens.
        return _refused_run(ctx, streams_to_run, started_at, t_start, _refusal_text(exc))
    except _SourceAttachError as exc:
        # The source database is attached as the connection opens. Its connect
        # error fails the run as a stream's error does, so the run record and
        # the build's summary carry it (without the password).
        where = "object store" if isinstance(exc, _ObjectStoreSetupError) else "source"
        return _refused_run(ctx, streams_to_run, started_at, t_start, f"{where}: {exc}")
    try:
        refused = _after_rows_alone(con, ctx, streams_to_run, known)
        if refused:
            return _refused_run(ctx, streams_to_run, started_at, t_start, refused)
        if masker is not None:
            masker.install(con)
            # Every stream's records are described before the first COPY, so a refusal
            # (a column a distortion cannot take) never follows a stream that landed.
            try:
                for stream in streams_to_run:
                    try:
                        described_sel = _select_for_stream(con, ctx, stream)
                        described_sel, _ = _apply_incremental_filter(
                            ctx, stream, described_sel, con
                        )
                    except Exception:  # noqa: BLE001 - the stream's own run reports it
                        continue
                    masker.check_before_landing(con, described_sel, stream)
                    if masker.has_distortion and not (stops or drops):
                        _check_dlq_rows_distort(con, masker, described_sel, stream, error_only)
            except MaskingPolicyError as exc:
                return _refused_run(ctx, streams_to_run, started_at, t_start, f"masking: {exc}")
            except Exception as exc:  # noqa: BLE001 - the engine's text can hold a value
                from fluid_build.distortion._apply import safe_message

                LOG.error("duckdb.masking.check_failed err=%s", type(exc).__name__)
                reason = _declared_types.said_without_values(
                    exc, ctx, stream, _build_expose(ctx), _json_column_type
                )
                return _refused_run(
                    ctx,
                    streams_to_run,
                    started_at,
                    t_start,
                    f"masking: {reason or safe_message(exc)}",
                )
        for name in unchecked_gates(quality_gates):
            LOG.warning("duckdb.quality.gate_not_checked gate=%s: no DuckDB build checks it", name)
        # A record that stops the run must not be found after another stream has landed.
        if stops and len(streams_to_run) > 1:
            stopped, reported = _stopped_by_gates(
                con, ctx, streams_to_run, error_gates, reported_gates, on_error
            )
            if stopped:
                _log_gate_failures(reported)
                refused = _refused_run(ctx, streams_to_run, started_at, t_start, stopped)
                if reported:
                    refused.facets["quality_gates"] = reported
                return refused
        for stream in streams_to_run:
            t_stream = time.time()
            found: Optional[_StreamGates] = None
            entries_before = len(gate_failures)
            try:
                base_sel = _select_for_stream(con, ctx, stream)
                # Apply incremental cursor filter if the contract asked for it.
                # ``last_cursor_value`` is the value we filtered on (None for
                # full refresh OR first incremental run); kept for the
                # ``cursor_advanced`` flag emitted on the StreamResult.
                sel, last_cursor_value = _apply_incremental_filter(ctx, stream, base_sel, con)
                # Build quality-gate predicates. When gates are declared,
                # we partition the SELECT into a GOOD set (lands in the
                # destination) and a BAD set (routed to DLQ). ``good_where``
                # is empty when no gates are declared; in that case the
                # original ``sel`` is used unchanged.
                good_where, bad_where, gate_reasons = _build_quality_predicates(error_only)
                if good_where:
                    landed_sel = f"SELECT * FROM ({sel}) WHERE {good_where}"
                else:
                    landed_sel = sel

                if ctx.sample_rows:
                    landed_sel = f"SELECT * FROM ({landed_sel}) LIMIT {int(ctx.sample_rows)}"

                # Masking last, around everything else: the gates judge the
                # source values, and every row that leaves (landed or DLQ) is
                # treated. A rule naming a column this stream lacks fails the
                # stream before its COPY runs.
                masked_columns: Dict[str, str] = {}
                if masker is not None:
                    masked_columns = masker.landed_columns(con, sel, stream)
                    landed_sel = masker.projection(landed_sel, masked_columns, con)

                # Athena reads <key>=<value>/ only in the contract's spelling of the key.
                landed_sel = _as_contract_spells(con, landed_sel, partition_by)

                # Resolve binding location if present, else write under workdir.
                out_path = _resolve_destination_path(ctx, stream, sink_format, out_dir)
                partitioned = _checked_partitioned_write(
                    con, ctx, stream, out_path, sink_format, partition_by
                )
                after_copy = _partition_checks(
                    con, ctx, out_path, partitioned, sink_format, layout, masker, landed_sel
                )
                copy_to = out_path
                if partitioned is not None and not _is_remote_uri(out_path):
                    copy_to = _named_for_duckdb(out_path)
                copy_template = _build_copy_destination(copy_to, sink_format, partitioned)
                # ``replace`` on the first ``{select}``, not ``str.format``: the quoted
                # path follows it and may hold braces (as ``LocalProvider`` fills it).
                copy_sql = copy_template.replace("{select}", landed_sel, 1)
                LOG.info("duckdb.run stream=%s sql_chars=%d", stream, len(copy_sql))
                # What the gates reject is read once the records to write have been, and
                # before they are published: when it cannot be, or the run stops, the table
                # and the position stay as they were.
                bad_sel = ""
                if good_where and not (stops or drops):
                    bad_sel = f"SELECT * FROM ({sel}) WHERE {bad_where}"
                    if masker is not None:
                        # The DLQ is on disk too: it gets treated rows, never
                        # the cleartext the landed file was spared.
                        bad_sel = masker.projection(bad_sel, masked_columns, con)
                found = _StreamGates(
                    con,
                    stream,
                    sel,
                    bad_sel,
                    error_gates if stops or drops else [],
                    reported_gates,
                    gate_reasons,
                    dead_letter_writer,
                    on_error,
                    stops,
                )
                # ``COPY ... TO`` answers with the rows it wrote (its ``Count``
                # column). That is what landed. A second ``COUNT(*)`` over the
                # select re-reads the source, which a live database may have
                # changed since, and a table holding exactly what the COPY
                # wrote then failed verify against the larger number.
                append_info: Dict[str, Any] = {}
                if _appends_to_file(ctx, out_path, sink_format, partitioned):
                    _name_earlier_columns(con, ctx, stream, base_sel, out_path, sink_format)
                    written = _append_to_file(
                        con,
                        out_path,
                        sink_format,
                        landed_sel,
                        json_columns,
                        run_id=ctx.run_id,
                        late=append_late_plan,
                        cursor_field=ctx.source.cursor_field,
                        info=append_info,
                        lock_dir=_lock_dir_for(ctx),
                        before_publish=found.look,
                        declared_columns=_declared_types.newly_declared(ctx, stream),
                        stops=_declared_types.stops_at_a_changed_value(ctx),
                        newer=from_08_on(ctx.contract.get("fluidVersion")),
                    )
                    if "late_counts" in append_info:
                        appended_late[stream] = append_info["late_counts"]
                elif partitioned is None and not _is_remote_uri(out_path):
                    written = _copy_to_file_atomically(
                        con,
                        out_path,
                        sink_format,
                        landed_sel,
                        run_id=ctx.run_id,
                        before_publish=found.look,
                    )
                else:
                    # Not through a temp file: a remote object is replaced whole by the store
                    # or not at all, and a partitioned write is a directory of files that no
                    # single rename can swap. DuckDB 2.0 removes what a failed COPY had begun
                    # to write (pinned for a partitioned distortion refusal in
                    # tests/build_runners/test_duckdb_partitioned_distortion_refusal.py).
                    # With nothing to rename, the gates are asked before the write and again
                    # after it, for a record that arrived in between.
                    found.look()
                    written = first_row(con.execute(copy_sql))
                    if partitioned is not None and partitioned.append and written is not None:
                        names = [str(name) for name in written[1] or ()]
                        if copy_to != out_path:
                            names = [name.replace("/./", "/") for name in names]
                        append_info["files"] = names
                    copy_written = True
                    found.look(written=True)
                copy_written = True
                partition_facets.update(after_copy())
                if written is not None and isinstance(written[0], int):
                    n = written[0]
                else:
                    counted_at_write = False
                    # Best-effort via COUNT on the same select.
                    try:
                        row = first_row(con.execute(f"SELECT COUNT(*) FROM ({landed_sel})"))
                        n = row[0] if row is not None else 0
                    except Exception:
                        n = 0
                records_total += int(n)
                # Not for a run that only had nothing new, nor one that says what it rejected.
                first_read = ctx.source.mode is AcquisitionMode.FULL_REFRESH or (
                    ctx.source.mode in _INCREMENTAL_MODES and last_cursor_value is None
                )
                rejected = found.rows or found.dropped
                if not n and first_read and not rejected and ctx.source.kind in _FILE_KINDS:
                    _warn_no_row_landed(con, stream_address(ctx.source, stream), empty_files)
                destinations[stream] = _recorded_destination(out_path, ctx.workdir)

                # Route bad rows to DLQ — only when gates declared AND
                # the run actually rejected something.
                bad_records_for_stream = 0
                if found.rows:
                    _dead_letter(
                        dead_letter_writer(), stream, found.rows, found.columns, gate_reasons
                    )
                    bad_records_for_stream = len(found.rows)
                    dlq_total_records += bad_records_for_stream
                if found.dropped:
                    _log_gate_failures(found.failed)
                    gate_failures += found.failed
                    dropped_total += found.dropped
                    LOG.warning(
                        "duckdb.quality.dropped stream=%s records=%d", stream, found.dropped
                    )

                # Persist cursor for next run (none for full refresh).
                cursor = _cursor_after_run(
                    ctx, stream, out_path, sink_format, append_info, last_cursor_value
                )
                cursors_after_load[stream] = cursor
                stream_results.append(
                    StreamResult(
                        name=stream,
                        state=RunState.SUCCEEDED,
                        records=int(n),
                        duration_seconds=time.time() - t_stream,
                        cursor_advanced=bq_target is None and _save_cursor(ctx, cursor),
                    )
                )
                if bad_records_for_stream:
                    LOG.info(
                        "duckdb.dlq stream=%s bad_records=%d on_error=%s",
                        stream,
                        bad_records_for_stream,
                        on_error,
                    )
            except Exception as exc:  # noqa: BLE001
                # DuckDB echoes the statement, and a source database's own
                # error, in its error messages. Don't pass
                # `exc` directly and don't dump the full traceback via
                # exc_info — both can carry password/key data.
                LOG.error(
                    "duckdb.run.failed stream=%s err=%s",
                    stream,
                    type(exc).__name__,
                )
                failures += 1
                read_said = _declared_types.said_without_values(
                    exc, ctx, stream, _build_expose(ctx), _json_column_type
                )
                if read_said is not None:
                    shown = read_said
                elif isinstance(exc, DLQOverflowError):
                    # Its own text is two words: the reason and the folder are in these.
                    shown = f"{exc.what}: {exc.why} {exc.fix}"
                elif masker is not None and masker.has_distortion:
                    # The engine repeats the operands of a failing statement, and with a
                    # distortion those are distorted values: keep the column and the reason.
                    from fluid_build.distortion._apply import safe_message

                    shown = safe_message(exc)
                else:
                    shown = str(exc)
                stream_results.append(
                    StreamResult(
                        name=stream,
                        state=RunState.FAILED,
                        records=0,
                        duration_seconds=time.time() - t_stream,
                        error=shown,
                    )
                )
            # Said for a stream that stopped too, ahead of what was left out of it.
            if found is not None:
                _log_gate_failures(found.reported)
                gate_failures[entries_before:entries_before] = found.reported
    finally:
        con.close()
        # Flush + close the DLQ writer so consumers (verify probes,
        # alerters) see the records on disk immediately. Defensive
        # against the writer being None (no bad rows fired).
        if dlq_writer is not None:
            dlq_writer.close()

    # Masked output is on disk when a stream's COPY wrote or a DLQ row was written, whatever
    # a later step (the cursor write, a load) or the onError mode makes of the stream or the run.
    # A stream's state is no guide: one whose COPY wrote and whose next step failed is FAILED.
    dead_letters = dlq_writer is not None and dlq_writer.count > 0  # also of a stopped stream
    masked_output_written = dead_letters or copy_written

    # Post-land PII scan — when the contract declares
    # ``preLand: [dlp_scan]`` AND we successfully landed rows, sample
    # the destination and run the HookChain to detect PII columns.
    # This is a lightweight monitoring pass (not row-by-row mutation):
    # findings are logged and bubbled into the RunResult facets so
    # ``fluid verify`` and the catalog can surface them. ``tokenize_pii``
    # brings the scan with it; a column lands masked through ``policy.privacy.masking``.
    pii_findings: Dict[str, List[str]] = {}
    pii_scan_failures: Dict[str, Dict[str, Any]] = {}
    pii_scanned: List[str] = []
    if ctx.hook_chain.hooks and failures == 0 and stream_results:
        try:
            pii_findings = _run_post_land_hooks(
                ctx, stream_results, sink_format, pii_scan_failures, pii_scanned
            )
        except Exception as exc:  # noqa: BLE001
            # Hook errors may wrap DuckDB exceptions whose messages can
            # echo DSN/secret content. Defensive: log only the class.
            LOG.warning("post_land_hook_failed: %s", type(exc).__name__)
            pii_scan_failures["*"] = {"hook": None, "error": type(exc).__name__}

    # Post-land late-arrival enforcement — when the contract declares
    # ``WatermarkSpec.allowed_lateness``, split rows older than
    # ``max(event_time) - allowed_lateness`` into a sibling
    # ``<target>__late_events`` table. Best-effort: failures here log
    # at WARNING but don't fail the run (the data already landed; the
    # split is monitor + governance, not load-blocking).
    late_arrival_split_results: Dict[str, Dict[str, int]] = {}
    if failures == 0 and stream_results:
        try:
            late_arrival_split_results = _enforce_late_arrival_split(
                ctx, stream_results, sink_format, skip=tuple(appended_late)
            )
        except Exception as exc:  # noqa: BLE001
            # Defensive: late-arrival split runs DuckDB SQL which may carry
            # DSN content; don't include exc body or full traceback.
            LOG.warning("late_arrival_split_failed: %s", type(exc).__name__)
    late_arrival_split_results.update(appended_late)

    # BigQuery: the file is on local disk now; load it into the table. After
    # the late-arrival split, so the rows loaded are the rows that stayed. A
    # failed or short load fails the stream, and so the run and the apply.
    bigquery_load: Dict[str, Any] = {}
    if bq_target is not None and failures == 0 and stream_results:
        for i, sr in enumerate(stream_results):
            if sr.state is not RunState.SUCCEEDED:
                continue
            staged = _resolve_destination_path(ctx, sr.name, sink_format, out_dir)
            stream_results[i], bigquery_load = _loaded_into_bigquery(
                ctx, sr, staged, bq_target, sink_format, cursors_after_load.get(sr.name)
            )
            failures += stream_results[i].state is RunState.FAILED

    # Databricks: the file is on local disk now; upload it and load the table. After the
    # late-arrival split, so the rows loaded are the rows that stayed. A failed or short load
    # fails the stream, and so the run and the apply. The staged files are deleted either way:
    # the volume's by the landing, the local copy here (masked, but still the product's data).
    databricks_load: Dict[str, Any] = {}
    if dbx_landing is not None and failures == 0 and stream_results:
        from ...iac.providers.databricks_enforce import scrub as _scrub_dbx

        for i, sr in enumerate(stream_results):
            if sr.state is not RunState.SUCCEEDED:
                continue
            staged = _resolve_destination_path(ctx, sr.name, sink_format, out_dir)
            error: Optional[str] = None
            try:
                databricks_load = dbx_landing.load(
                    staged,
                    product_id=ctx.product_id,
                    build_id=ctx.build_id,
                    run_id=ctx.run_id,
                    expected_rows=_count_file_rows(staged, sink_format),
                    logger=LOG,
                )
            except Exception as exc:  # noqa: BLE001
                error = f"databricks load: {type(exc).__name__}: {_scrub_dbx(exc)}"
            finally:
                # Ctrl-C included: the local copy goes before the interrupt propagates.
                left = _delete_local_staging(staged)
            if databricks_load:
                databricks_load["local_staging_deleted"] = left is None
            if left is not None:
                error = (f"{error}; " if error else "databricks load: ") + left
            elif error is not None:
                error += " (the local staged copy was deleted)"
            if error is not None:
                failures += 1
                stream_results[i] = dataclasses.replace(sr, state=RunState.FAILED, error=error)

    # ``onError: fail`` mode — when ANY bad rows landed in the DLQ,
    # promote the run to FAILED so the run record reflects the issue.
    # The DLQ records are still on disk (audit trail intact); the
    # caller's ``finalize_run_result`` surfaces the count.
    finished_at = utc_now_iso()
    failed_by_gates: Optional[str] = None
    if failures == 0:
        if dlq_total_records > 0 and on_error == "fail":
            run_state = RunState.FAILED
            failed_by_gates = (
                f"{dlq_total_records} record(s) failed a quality gate of severity error and are in "
                "the dead-letter file; the records that passed are written."
            )
            if not quality_config.get("onError"):
                failed_by_gates += (
                    " The contract names no quality.onError: route_to_dlq lets such a run go on."
                )
        else:
            run_state = RunState.SUCCEEDED
    elif failures < len(streams_to_run):
        run_state = RunState.PARTIAL
    else:
        run_state = RunState.FAILED

    # Aggregate per-stream errors into a run-level error string so
    # ``finalize_run_result`` (which reads ``result.error``) surfaces
    # something meaningful instead of "(no error message captured)".
    # First non-empty stream error wins; the per-stream record carries
    # the full picture for status / replay.
    run_error = None
    if run_state in (RunState.FAILED, RunState.PARTIAL):
        for s in stream_results:
            if s.error:
                run_error = f"stream {s.name!r}: {s.error}"
                break

    facets: Dict[str, Any] = {
        "engine": "duckdb",
        "duration_seconds": time.time() - t_start,
    }
    # Bubble PII findings into facets so ``fluid status`` and catalog
    # consumers see them without parsing logs.
    if pii_findings:
        facets["pii_findings"] = pii_findings
    # A stream whose scan did not run is named, so it is not read as a stream with nothing found
    # (``"*"``: the scan failed as a whole).
    if pii_scan_failures:
        facets["pii_scan_failures"] = pii_scan_failures
    # The scan runs only when every stream landed: without this, a run that scanned nothing
    # reads like one that found nothing.
    if pii_scanned:
        facets["pii_scanned_streams"] = pii_scanned
    if bigquery_load:
        facets["bigquery_load"] = bigquery_load
    if databricks_load:
        facets["databricks_load"] = databricks_load
    rows_from = "write" if counted_at_write else "source_count"
    if any(split.get("late") for split in late_arrival_split_results.values()):
        # The split moved rows out of the file the COPY wrote.
        rows_from = "write_before_late_arrival_split"
    facets["landed"] = _landed_facet(ctx, destinations, rows_from)
    facets.update(partition_facets)
    if gate_failures:
        facets["quality_gates"] = gate_failures
    if dropped_total:
        facets["quality_dropped_records"] = dropped_total
    if masker is not None and masked_output_written:
        if masker.has_distortion:
            # A distortion leaves no shape in the data, so ``fluid verify`` needs to know which
            # file this record describes (``_landed_files``). Taken last: after the late-arrival
            # split and every read-back, so it is the file a reader finds.
            facets["landed"]["files"] = landed_files(destinations, ctx.workdir)
        # Which columns were treated and how; variable names only, no secret. Written whenever
        # masked output was written (masked files or masked DLQ rows), also for a run that then
        # failed: a load failure or onError fail leaves that output on disk. A landing refused
        # before anything was written returns earlier and records no masking section.
        facets["masking"] = masker.facet()

    return RunResult(
        run_id=ctx.run_id,
        state=run_state,
        streams=stream_results,
        started_at=started_at,
        finished_at=finished_at,
        records_total=records_total,
        bytes_total=0,  # Not tracked at this layer; OTel observers can.
        dlq_records=int(dlq_total_records),
        error=run_error or failed_by_gates,
        facets=facets,
    )


_KEY_HOME_HINT = (
    "`fluid verify` does not use a record without this machine's check as evidence for a "
    "masking rule; set FLUID_USER_HOME to a folder this account can write (default ~/.fluid) "
    "and apply again."
)


def _signed_if_it_lists_landed_files(record: Dict[str, Any]) -> Dict[str, Any]:
    """``record`` with this machine's check when it lists the files the run landed.

    ``fluid verify`` takes a masking rule that the data cannot show (scale, shift, permute) as
    applied only from such a record (``facets.landed.files``), and only if this machine wrote it
    (``fluid_build.util.record_trust``). The check is made over the record as the store will
    keep it, so it is redacted here first (the store redacts again, which changes nothing). A
    record that lists no files is not read that way and stays as it was.
    """
    facets = record.get("facets")
    landed = facets.get("landed") if isinstance(facets, dict) else None
    if not isinstance(landed, dict) or not landed.get("files"):
        return record
    from fluid_build.observability.secret_redactor import redact_value
    from fluid_build.util import record_trust

    try:
        signed = record_trust.sign(redact_value(record))
    except record_trust.RecordTrustError as exc:
        LOG.warning("%s; this record is written without it. %s", exc, _KEY_HOME_HINT)
        return record
    if record_trust.FIELD not in signed:
        LOG.warning(
            "No key could be kept, so this record is written without it. %s", _KEY_HOME_HINT
        )
    return signed


_REMOTE_URI_SCHEMES = ("s3://", "gs://", "gcs://", "azure://", "abfs://", "http://", "https://")


def _is_remote_uri(p: str) -> bool:
    return lower_scheme(p).startswith(_REMOTE_URI_SCHEMES)


def _resolve_destination_path(
    ctx: RunContext, stream: str, sink_format: str, default_dir: Path
) -> str:
    """Pick the destination URI/path for ``stream``.

    Honors the contract's ``exposes[].binding.location.path`` when the
    expose has a single output. Returns a string so URI schemes
    (``s3://``, ``gs://``, ``azure://`` …) survive untouched — wrapping
    them in ``Path`` collapses ``s3://`` to ``s3:/`` which DuckDB can't
    read. When the binding names a ``location.bucket``, the path is
    BUCKET-RELATIVE and is composed into an object-store URI — see
    ``_object_store_uri``. For local paths, behavior is unchanged:
    relative paths are rooted under ``ctx.workdir`` and parent
    directories are created. A BigQuery binding is not a file destination:
    the file is staged locally for the load job, see ``_bigquery_target``. A
    Databricks binding is not one either: its file is staged locally, uploaded to
    a volume and loaded into the table, see ``_databricks_staging_path``.
    """
    bq = _bigquery_target(ctx)
    if bq is not None:
        return str(_bigquery_staging_path(ctx, bq, sink_format))
    if _is_databricks_binding(ctx):
        return str(_databricks_staging_path(ctx, stream, sink_format))
    binding, loc = _binding_and_location(ctx)
    if binding:
        path = loc.get("path")
        if path and len(ctx.source.streams) <= 1:
            return _binding_landing(ctx, binding, loc, stream, sink_format)
    ext = {"parquet": "parquet", "csv": "csv", "json": "ndjson"}.get(sink_format, sink_format)
    target = default_dir / f"{stream}.{ext}"
    # A stream that is a relative path keeps its folders, inside ``default_dir``. An absolute
    # one names its file by itself, and a '..' is refused before the run writes
    # (:func:`_stream_files_refusal`): neither gets a folder here.
    path = Path(stream)
    plain = not (path.anchor or ".." in path.parts or url_scheme(stream))
    if target.parent != default_dir and plain:
        target.parent.mkdir(parents=True, exist_ok=True)
    return str(target)


def _stream_files_refusal(ctx: RunContext, streams: List[str], out_dir: Path) -> Optional[str]:
    """Why the streams cannot each have a file of its own in ``out_dir``, else ``None``. Only
    for a run that names its files after its streams."""
    if _bigquery_target(ctx) is not None or _is_databricks_binding(ctx):
        return None
    binding, loc = _binding_and_location(ctx)
    if binding and loc.get("path") and len(ctx.source.streams) <= 1:
        return None
    for stream in streams:
        if ".." in Path(stream).parts and not url_scheme(stream):
            # Every stream of a build reads source.connection.uri, where there is one.
            way_out = (
                "or give it a build of its own, which names it in source.connection.uri"
                if len(streams) > 1
                else "or name it in source.connection.uri and give the stream a plain name"
            )
            return (
                f"stream {stream!r} cannot name a file in {out_dir.name}/: the rows of a stream "
                f"go to {out_dir.name}/<stream>, so it may not hold '..'. Name the file without "
                f"it, {way_out}."
            )
    # macOS and Windows take "People" and "people" for one file.
    one_case = (out_dir.parent / out_dir.name.upper()).exists()
    taken: Dict[str, str] = {}
    for stream in streams:
        name = os.path.abspath(os.path.join(out_dir, stream))
        if one_case:
            name = unicodedata.normalize("NFD", name).casefold()
        other = taken.setdefault(name, stream)
        if other != stream:
            return (
                f"streams {other!r} and {stream!r} would write one file in {out_dir.name}/, "
                "and one would replace the other. Give each stream a file of its own."
            )
    return None


def _binding_landing(
    ctx: RunContext, binding: Dict[str, Any], loc: Dict[str, Any], stream: str, sink_format: str
) -> str:
    """Where ``location.path`` lands the stream: a URI or a local path, and for a
    partitioned table the directory DuckDB writes the Hive layout under."""
    # One spelling of the scheme: ``S3://b/k`` lands as ``s3://b/k`` does, never as a folder.
    path = lower_scheme(loc["path"])
    scheme = url_scheme(path)
    if scheme is not None and not _is_remote_uri(path):
        # ``Path("ftp://h/x")`` is a folder named ``ftp:``: the run would report success.
        raise UnreadableLocationError(
            what=f"location.path {path!r} names the scheme {scheme}://, which a build cannot write",
            why=(
                "Only s3://, gs://, gcs://, azure://, abfs://, http:// and https:// locations are "
                "objects; anything else with a scheme would land in a folder named after it on "
                "this machine."
            ),
            fix="Name an object-store location (s3://bucket/key) or a path on this machine.",
            doc=doc_url(),
        )
    partitioned = bool(_partition_columns(ctx))
    uri = path if _is_remote_uri(path) else _object_store_uri(binding, loc, path)
    if uri is not None:
        return (
            uri.rstrip("/") if partitioned else _file_within_prefix(uri, loc, stream, sink_format)
        )
    p = Path(path)
    if not p.is_absolute():
        p = Path(ctx.workdir) / p
    (p if partitioned else p.parent).mkdir(parents=True, exist_ok=True)
    return str(p)


# Object-store schemes by binding platform. Only these compose a URI from a
# named bucket; every other platform keeps the previous local-path behaviour.
# azure:// rather than abfss://: only the former is in _REMOTE_URI_SCHEMES and
# only the former maps to the azure extension in _required_extensions, so
# emitting abfss:// would compose a URI this same module then fails to
# recognise or load an extension for. DuckDB's azure secret scope covers both.
_OBJECT_STORE_SCHEMES = {"aws": "s3", "gcp": "gs", "azure": "azure"}


def _object_store_uri(binding: Dict[str, Any], loc: Dict[str, Any], path: str) -> Optional[str]:
    """``<scheme>://<bucket>/<path>`` when the binding names a bucket, else None.

    WHY THIS EXISTS. ``providers/aws/util/warehouse.py`` calls itself "the sole
    writer" of the ``s3://{bucket}/{path}`` string, and says why: "Routing both
    paths through one function is what guarantees a binding can never resolve to
    two different warehouses." This runner was a third reader of the same
    binding and did not route through it. It took ``location.path`` alone and
    ignored ``location.bucket``, so for

        binding:
          platform: aws
          location: {bucket: acme-lake, path: bronze/orders/}

    the Glue table's ``storage_descriptor.location`` became
    ``s3://acme-lake/bronze/orders/`` while the data was written to
    ``./bronze/orders`` on the local disk. The build reported success either
    way, leaving a correct catalogue over an empty prefix: the exact
    two-warehouses outcome that module exists to prevent.

    Nor could a contract author work around it. Writing the full URI into
    ``path`` fixes the data and breaks the catalogue, because the planner
    prefixes the bucket unconditionally and yields
    ``s3://acme-lake/s3://acme-lake/bronze/orders/``. No value of ``path``
    satisfied both readers.

    A binding with no bucket is unchanged and stays local. The
    ``{account}-fluid-data`` fallback that ``normalize_location`` applies on the
    IaC path is deliberately NOT applied here: inventing a bucket for a build
    that never named one would move data off the machine on the strength of a
    default, which is not a decision a default should make.
    """
    from ...iac.provider_match import canonical_cloud

    # ``s3``, ``glue`` and ``gcs`` are spellings of a cloud: the IaC reads them as it.
    platform = str(binding.get("platform") or "").strip().lower()
    scheme = _OBJECT_STORE_SCHEMES.get(canonical_cloud(platform) or platform)
    if scheme is None:
        return None
    # Reuse the warehouse module's own ``{{ env.VAR }}`` resolution so a bucket
    # spelled the same way in a contract resolves the same way in both readers.
    from fluid_build.providers.aws.util.warehouse import resolve_env_templates

    bucket = resolve_env_templates(loc.get("bucket"))
    if not bucket or "{{" in str(bucket):
        return None
    # Always a prefix. `normalize_location` hands this same `path` to the
    # planner as the table's location, so that is what it IS — whether or not
    # the author happened to end it with a slash. Without this,
    # `path: bronze/orders` wrote one object AT the table location instead of
    # inside it, and the catalogue listed an empty prefix again: the original
    # defect, one character away, and still reported as a success.
    prefix = str(path).lstrip("/").rstrip("/")
    return (
        f"{scheme}://{str(bucket).strip('/')}/{prefix}/"
        if prefix
        else f"{scheme}://{str(bucket).strip('/')}/"
    )


_FILE_FORMAT_EXT = {"parquet": "parquet", "csv": "csv", "json": "ndjson"}


def _file_within_prefix(uri: str, loc: Dict[str, Any], stream: str, sink_format: str) -> str:
    """A URI ending in ``/`` names a PREFIX, so write a file inside it.

    DuckDB's ``COPY ... TO '<uri>'`` writes one object at exactly that URI. Given
    the prefix ``s3://bucket/bronze/orders/`` it therefore creates an object
    whose key ends in a slash — legal S3, and invisible to anything that lists
    the prefix looking for files. The Glue table generated from the SAME binding
    points at that prefix, so the catalogue resolved to a table with no files in
    it: ``read_parquet('.../orders/*.parquet')`` matches nothing while the rows
    sit in an object named after the directory.

    The file is named from ``location.table`` when the binding gives one, which
    is the name the catalogue already uses for it, and from the stream
    otherwise.
    """
    if not uri.endswith("/"):
        return uri
    # Only file formats get a file name. A table format (``bigquery_table``,
    # ``snowflake_table`` …) does not name an object in a prefix, and inventing
    # ``orders.bigquery_table`` would be worse than leaving the URI alone.
    ext = _FILE_FORMAT_EXT.get(sink_format)
    if ext is None:
        return uri
    base = str(loc.get("table") or stream)
    return f"{uri}{base}.{ext}"


def _recorded_destination(out_path: str, workdir: Any) -> str:
    """``out_path`` as the run record keeps it: a URI as is, a local file
    relative to the contract directory when it is under it.

    Relative, because the record's facets also travel in the OpenLineage event,
    and an absolute path would carry the machine's home directory with it.
    """
    if _is_remote_uri(out_path):
        return out_path
    try:
        return Path(out_path).resolve().relative_to(Path(workdir).resolve()).as_posix()
    except (OSError, ValueError):
        return out_path


def _landed_facet(ctx: RunContext, destinations: Dict[str, str], rows_from: str) -> Dict[str, Any]:
    """``facets.landed``: what this run put where, for ``fluid verify``.

    One contract directory holds the runs of every target its overlays select,
    so ``records_total`` alone does not say which table it describes. With
    this, verify compares a table only with runs that landed in it
    (``destinations``, stream to URI or contract-relative path), knows whether
    the run replaced the table or added to it (``mode``), and knows what
    ``records_total`` is (``rows_from``): what the writes reported writing
    (``write``), a second read of the source (``source_count``), or what the
    writes reported before the late-arrival split moved rows out of the file
    (``write_before_late_arrival_split``). Only ``write`` is a count of what
    the destination holds.
    """
    return {"mode": _mode_name(ctx), "rows_from": rows_from, "destinations": dict(destinations)}


def _prepare_landing(con: Any, runner: Any, ctx: RunContext) -> None:
    """Set up the connection that lands a run's rows, before the sandbox locks it.

    The session zone is UTC: a CSV file holds a ``TIMESTAMP WITH TIME ZONE`` as text in the
    session zone's offset, and a cast of one reads it too, so the bytes of a landed file
    followed the zone of the machine that ran the build, and any digest over them differed
    between two machines.
    """
    pin_session_zone_to_utc(con)
    runner._load_extensions(con, ctx)


def _connect_for_destination(ctx: RunContext, also: Sequence[str] = ()) -> Any:
    """A DuckDB connection that can READ back what this run wrote, and the files of ``also``.

    Three paths re-open the landed artifact on a connection of their own — the
    incremental cursor read-back, the late-arrival split, and the post-land scan
    — and each opened a bare ``duckdb.connect(":memory:")``. That is fine while
    the destination is a local file and cannot read it at all once the binding
    names a bucket: no httpfs, no secret.

    It mattered most in the cursor read-back, which is called BEFORE the stream
    is marked SUCCEEDED and inside its try: the COPY to S3 would succeed, the
    read-back would raise, and the stream would be reported FAILED with the
    cursor left unadvanced, so the next run re-read everything. The other two
    swallow their errors, so they would simply have stopped doing their job —
    no late-arrival split, and an empty PII scan that looks like a clean one.
    """
    dest = _binding_destination_uri(ctx)

    def _prepare(con: Any) -> None:
        # The late-arrival split rewrites what this run landed, so it lands bytes too.
        pin_session_zone_to_utc(con)
        if not dest:
            return
        for ext in _required_extensions("filesystem", dest):
            try:
                con.execute(f"INSTALL {ext}")
                con.execute(f"LOAD {ext}")
            except Exception as exc:  # noqa: BLE001
                LOG.warning("DuckDB extension load failed (%s): %s", ext, type(exc).__name__)
        # The store that the contract names: its endpoint and its keys, as for the write.
        _apply_object_store_secret(con, ctx)
        _apply_destination_secret(con, ctx, dest)

    # Reads back (and the late-arrival split rewrites) what this run landed,
    # and nothing else: the source is not granted here.
    sink_format = (ctx.sink.format or "parquet").lower()
    allow = _grant_destination(
        DuckDBAllowlist.none().with_dirs(_contract_dir(ctx)), ctx, _run_streams(ctx), sink_format
    ).with_declared(*also, within=_declared_roots(ctx))
    return secure_duckdb_connect(":memory:", allow=allow, before_lock=_prepare)


def _artifact_exists(con: Any, path: str, reader: str) -> bool:
    """Whether the landed artifact is readable, for local paths and URIs alike.

    ``Path("s3://b/k").exists()`` is always False — it collapses the scheme to
    ``s3:/`` and asks the local filesystem — so the late-arrival split silently
    skipped every stream once the destination became a URI.
    """
    if not _is_remote_uri(path):
        return Path(path).exists()
    try:
        first_row(con.execute(f"SELECT 1 FROM {reader}({quote_ansi_string_literal(path)}) LIMIT 1"))
        return True
    except Exception:  # noqa: BLE001
        return False


def _binding_destination_uri(ctx: RunContext) -> Optional[str]:
    """The object-store URI this run will WRITE to, or None for a local write.

    Extension loading and credentials were both derived from the SOURCE only
    (``_required_extensions(ctx.source.kind, ...)`` and
    ``_apply_object_store_secret`` reading ``ctx.source.connection``), which is
    correct for reading from an object store and silently insufficient for
    writing to one. Acquiring Postgres into S3 loaded no ``httpfs`` and created
    no secret, so the COPY reached S3 unauthenticated and came back 403.

    None for a BigQuery binding too: its file is staged locally and loaded by a
    job, so the ``gs://`` path it may carry is never written to; and for a
    Databricks binding, whose file is staged locally and uploaded to a volume.
    """
    if _bigquery_target(ctx) is not None or _is_databricks_binding(ctx):
        return None
    expose = _build_expose(ctx)
    if expose is None:
        return None
    binding = expose.get("binding", {}) or {}
    loc = binding.get("location", {}) or {}
    path = loc.get("path")
    if not path or len(ctx.source.streams) > 1:
        return None
    if _is_remote_uri(path):
        return path
    return _object_store_uri(binding, loc, path)


def _destination_region(ctx: RunContext) -> Optional[str]:
    expose = _build_expose(ctx)
    if expose is None:
        return None
    loc = (expose.get("binding", {}) or {}).get("location", {}) or {}
    region = loc.get("region")
    return str(region) if region else None


def _bigquery_target(ctx: RunContext) -> Optional[Dict[str, Any]]:
    """The BigQuery table this build loads into, or None.

    DuckDB cannot write to BigQuery, and cannot write to ``gs://`` with
    Application Default Credentials (its ``gcs`` secret is HMAC only), so a
    binding that resolves to a BigQuery table used to COPY to its ``gs://``
    path, fail without keys, and never reach the table either way.
    """
    expose = _build_expose(ctx)
    if expose is None:
        return None
    from .._bigquery_load import bigquery_load_target

    return bigquery_load_target(expose.get("binding") or {}, expose)


def _bigquery_staging_path(ctx: RunContext, target: Dict[str, Any], sink_format: str) -> Path:
    """Where a BigQuery-bound build lands its file before the load.

    Under ``.fluid/staging``, like the DLQ under ``.fluid``, and not ``out/``,
    which is the local target's own output and would be overwritten.
    """
    ext = _FILE_FORMAT_EXT.get((sink_format or "parquet").lower(), sink_format)
    build = _path_part(getattr(ctx, "build_id", None) or "build")
    path = Path(ctx.workdir) / ".fluid" / "staging" / build / f"{_path_part(target['table'])}.{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _is_databricks_binding(ctx: RunContext) -> bool:
    """True when the expose this build writes is bound to Databricks.

    Its ``location.path`` (and ``out/``) are never written: the rows land in the table.
    """
    from ...iac.provider_match import is_cloud

    expose = _build_expose(ctx)
    return expose is not None and is_cloud(expose.get("binding") or {}, "databricks")


def _databricks_staging_path(ctx: RunContext, stream: str, sink_format: str) -> Path:
    """Where a Databricks-bound build lands its file before the upload.

    Beside the BigQuery staging, under ``.fluid/staging``, and not ``out/``, which is the
    local target's own output. Named after the table, as the catalogue names it.
    """
    ext = _FILE_FORMAT_EXT.get((sink_format or "parquet").lower(), sink_format)
    expose = _build_expose(ctx) or {}
    loc = (expose.get("binding") or {}).get("location") or {}
    build = _path_part(getattr(ctx, "build_id", None) or "build")
    name = _path_part(loc.get("table") or stream)
    path = Path(ctx.workdir) / ".fluid" / "staging" / build / f"{name}.{ext}"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _delete_local_staging(path: str) -> Optional[str]:
    """Delete a Databricks load's local staged file, and its build directory once empty;
    ``None`` when the file is gone, else why it is not (naming the path first)."""
    staged = Path(path)
    try:
        staged.unlink(missing_ok=True)
    except OSError as exc:
        return (
            f"could not delete the local staged copy, which holds the landed data; delete it: "
            f"{staged} ({type(exc).__name__}: {exc})"
        )
    try:
        staged.parent.rmdir()  # only when empty: the BigQuery staging shares the directory
    except OSError:
        # Not empty (another file of the build is staged there) or already gone: an empty
        # directory holds no data, so leaving it is harmless.
        pass
    return None


def _path_part(value: Any) -> str:
    """One safe path component: contract-supplied ids must not climb out of staging."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value)) or "_"


def _count_file_rows(path: str, sink_format: str) -> int:
    """Rows in a landed file, read back rather than taken from the build count.

    The late-arrival split can rewrite the file after the build counted it.
    """
    reader = {"parquet": "read_parquet", "csv": "read_csv_auto", "json": "read_json_auto"}[
        sink_format
    ]
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_paths(path))
    try:
        row = first_row(con.execute(f"SELECT COUNT(*) FROM {_landed_relation(path, reader, ())}"))
    finally:
        con.close()
    return int(row[0]) if row else 0


def _mode_name(ctx: RunContext) -> str:
    mode = ctx.source.mode
    return str(getattr(mode, "value", mode))


def _check_source_files(ctx: RunContext, streams: List[str]) -> Tuple[Optional[str], List[str]]:
    """:func:`~fluid_build.build_runners._source_format.check_files` of a filesystem or http
    source."""
    if ctx.source.kind not in ("filesystem", "http"):
        return None, []
    return check_files(
        ctx.source.reader.format if ctx.source.reader else None,
        ctx.source.connection.raw.get("format"),
        [stream_address(ctx.source, stream) for stream in streams],
    )


def _warn_no_row_landed(con: Any, address: str, warned: Set[str]) -> None:
    """Warn that no row of the file at ``address`` landed, unless it is empty."""
    if address in warned:
        return
    warned.add(address)
    try:
        # The size alone is asked for: the content is not read.
        sizes = f"SELECT sum(size) FROM read_blob({quote_ansi_string_literal(address)})"
        size = con.execute(sizes).fetchall()[0][0]  # nosec B608
    except Exception:  # noqa: BLE001 - the warning is given without the size
        size = None
    if size != 0:
        LOG.warning("duckdb.source.no_row_landed %s", no_row_landed(address, size))


def _refused_run(
    ctx: RunContext, streams: List[str], started_at: Any, t_start: float, reason: str
) -> RunResult:
    """A FAILED result for a build refused before it ran, one stream record each."""
    LOG.error("duckdb.refused %s", reason)
    return RunResult(
        run_id=ctx.run_id,
        state=RunState.FAILED,
        streams=[StreamResult(name=s, state=RunState.FAILED, error=reason) for s in streams],
        started_at=started_at,
        finished_at=utc_now_iso(),
        records_total=0,
        bytes_total=0,
        dlq_records=0,
        error=reason,
        facets={"engine": "duckdb", "duration_seconds": time.time() - t_start},
    )


def _partition_columns(ctx: RunContext) -> Tuple[str, ...]:
    """The partition columns of the Glue Hive table this build writes, else ``()``.

    Only where the stream lands at the binding's location (one stream, a
    ``location.path``): that is the table's location, and Glue reads its rows
    only under ``<key>=<value>/`` there."""
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.providers.aws_layout import partitioned_hive_table

    if _bigquery_target(ctx) is not None or _is_databricks_binding(ctx):
        return ()
    binding, loc = _binding_and_location(ctx)
    if not loc.get("path") or len(ctx.source.streams) > 1:
        return ()
    try:
        return partitioned_hive_table(binding)
    except UnsupportedBindingError:
        return ()  # refused before the run (_refused_partitioned_destination)


def _binding_and_location(ctx: RunContext) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The build's expose binding and its location, ``{}`` for one that is not a mapping."""
    expose = _build_expose(ctx)
    binding = (expose or {}).get("binding") if isinstance(expose, dict) else None
    binding = binding if isinstance(binding, dict) else {}
    loc = binding.get("location")
    return binding, loc if isinstance(loc, dict) else {}


def _settle_positions(ctx: RunContext, streams: List[str]) -> Dict[str, "Known"]:
    """Choose the position each stream goes on from (:mod:`.._position`). Returns what is known
    of the place of each, where the contract has a position for each place. Asked once every
    refusal that needs no position is through: it may look into a bucket or a table."""
    from .._position import settle

    # Of the modes with a position, a DuckDB build runs this one, and never into Databricks.
    if ctx.source.mode is not AcquisitionMode.INCREMENTAL_APPEND or _is_databricks_binding(ctx):
        return {}
    known = {}
    for stream in streams:
        try:
            place = _place_of_stream(ctx, stream)
        except Exception:  # noqa: BLE001 - the stream's own run reports it
            continue
        known[stream] = settle(ctx, stream, place)
    return known if from_08_on(ctx.contract.get("fluidVersion")) else {}


def _after_rows_alone(
    con: Any, ctx: RunContext, streams: List[str], known: Mapping[str, "Known"]
) -> str:
    """Let each stream whose place holds rows without a position go on after them. Returns why the
    build is refused, else ``""``."""
    from .._position import Known

    alone = [s for s in streams if known.get(s) in (Known.ROWS_ALONE, Known.REFRESHED)]
    if not alone:
        return ""
    refreshed = [stream for stream in alone if known[stream] is Known.REFRESHED]
    # The object of this very date can be one that an earlier run wrote: with a position, this run
    # would leave only its new rows there.
    return _rows_alone.take_positions(con, ctx, alone, refreshed) or _refused_append(
        ctx, alone[0], Known.ANOTHER_DATE
    )


def _place_of_stream(ctx: RunContext, stream: str) -> "Place":
    """Where the rows of ``stream`` go, in one spelling."""
    from fluid_build.observability.secret_redactor import redact_value

    from .._position import Place, undated

    sink_format = (ctx.sink.format or "parquet").lower()
    beside = functools.partial(_builds_beside, ctx, stream)
    target = _bigquery_target(ctx)
    if target is not None:
        from .._bigquery_load import table_name, table_rows

        look = functools.partial(_place_has_rows, ctx, "", sink_format)
        count = functools.partial(table_rows, target)
        return Place(table_name(target), look, beside=beside, count=count)
    path = _resolve_destination_path(ctx, stream, sink_format, Path(ctx.workdir) / "out")
    holds = functools.partial(_rows_alone.holds_rows, ctx, path, sink_format)
    count = functools.partial(_rows_alone.count_rows, ctx, path, sink_format)
    name = str(redact_value(_place_name(path, ctx.workdir)))

    def spelled(other: str) -> str:
        with contextlib.suppress(OSError, RuntimeError, ValueError):  # a name that is no path
            if not (_is_remote_uri(path) or _is_remote_uri(other)):
                # A disk that reads names in any case gives one file to both.
                file = Path(ctx.workdir, other)
                if file.exists() and os.path.exists(path) and os.path.samefile(file, path):
                    return name
            return _place_name(other, ctx.workdir)
        return ""

    if _is_remote_uri(path):
        # An object of its own for each date is one place, and a partitioned table gets new files.
        adds = bool(_partition_columns(ctx)) or undated(name) != name
        return Place(name, holds, spelled, adds=adds, beside=beside)
    gone = functools.partial(_is_not_there, path)
    adds = sink_format in _SINK_READERS
    return Place(name, holds, spelled, gone, adds=adds, beside=beside, count=count)


def _builds_beside(ctx: RunContext, stream: str) -> List[str]:
    """The ids of the other builds that the contract lets write to the place of ``stream``: to
    the same output or to one that names the same file or table, and there to the same file,
    where each stream has a file of its own (:func:`_resolve_destination_path`)."""
    from fluid_build.util.contract import BuildOutputsError, build_output_exposes, get_builds

    from .._acquisition_destination import at_one_place

    own = _build_expose(ctx) or {}
    has_one = _bigquery_target(ctx) is not None or bool(_binding_and_location(ctx)[1].get("path"))

    def writes_there(build: Dict[str, Any]) -> bool:
        streams = ((build.get("properties") or {}).get("source") or {}).get("streams") or []
        if has_one and len(ctx.source.streams) <= 1:  # the one file or table of the output
            return len(streams) <= 1
        return stream in streams and not (has_one and len(streams) <= 1)

    found = []
    for build in get_builds(ctx.contract):
        if not isinstance(build, dict) or str(build.get("id")) == str(ctx.build_id):
            continue
        with contextlib.suppress(BuildOutputsError, AttributeError, TypeError):
            exposes = build_output_exposes(ctx.contract, build)  # what is wrong there its run says
            if any(at_one_place(expose, own) for expose in exposes) and writes_there(build):
                found.append(str(build.get("id")))
    return found


def _is_not_there(path: str) -> bool:
    return not os.path.lexists(path)


def _place_name(path: str, workdir: Any) -> str:
    """One spelling of a destination. A file below the contract is named from there, so that a
    project that was moved or copied still knows its places; links on the way are followed. Of a
    URL the query is left out, which can hold a signature."""
    if not _is_remote_uri(path):
        file = Path(workdir, path).resolve()
        root = Path(workdir).resolve()
        return (file.relative_to(root) if file.is_relative_to(root) else file).as_posix()
    scheme, _, rest = lower_scheme(path).split("?", 1)[0].partition("://")
    host, slash, key = rest.partition("/")
    return f"{'gs' if scheme == 'gcs' else scheme}://{host.lower()}{slash}{key.rstrip('/')}"


def _place_has_rows(ctx: RunContext, path: str, sink_format: str) -> Optional[bool]:
    """Whether the place this run writes to holds rows, ``None`` when it cannot be looked at. An
    object in a bucket counts as rows: only its name is asked for."""
    try:
        target = _bigquery_target(ctx)
        if target is not None:
            from .._bigquery_load import table_has_rows

            return table_has_rows(target)
        if _is_remote_uri(path):
            keys = _partition_columns(ctx)
            # A name without ``*`` is not looked up: DuckDB gives it back, there or not.
            pattern = _partition_glob(path, keys, sink_format) if keys else f"{path}*"
            con = _connect_for_destination(ctx)
            try:
                found = _list_files(ctx, con, pattern)
            finally:
                con.close()
            if pattern in found:
                return None  # a connection that takes ``*`` literally has looked for nothing
            return bool(found) if keys else path in found
        if not os.path.lexists(path):
            return False
        DuckDBAllowlist.none().with_declared(path, within=_declared_roots(ctx))
        if os.path.isdir(path):
            return any(name for _, _, files in os.walk(path) for name in files)
        return _count_file_rows(path, sink_format) > 0
    except Exception as exc:  # noqa: BLE001 - what cannot be looked at is not known to be empty
        # Only the class: the text can quote a location's credentials.
        LOG.info("duckdb.position.place_not_read err=%s", type(exc).__name__)
        return None


def _refused_destination(ctx: RunContext, streams: List[str]) -> str:
    """Why this build would leave its rows on this machine though its expose is bound to a
    cloud, or, with the one position of a contract before FLUID 0.8, would replace the object it
    appends to, else ``""``. BigQuery and Databricks have a load of their own, which refuses what
    it cannot take."""
    from .._acquisition_common import landed_exposes
    from .._acquisition_destination import new_place, refused_destination

    if _bigquery_target(ctx) is not None or _is_databricks_binding(ctx):
        return ""
    reason = refused_destination(landed_exposes(ctx, "duckdb"), len(streams))
    # From FLUID 0.8 on, a new place gets all rows.
    one_position = not from_08_on(ctx.contract.get("fluidVersion"))
    if reason and ctx.source.mode in _INCREMENTAL_MODES and one_position:
        return f"{reason} {new_place(ctx.product_id, ctx.build_id)}"
    return reason or (_refused_append(ctx, streams[0]) if one_position else "")


def _refused_append(ctx: RunContext, stream: str, known: Optional["Known"] = None) -> str:
    """Why this run would leave only its new rows in an object that an earlier run of the build
    wrote, else ``""``. Told from the position and the run records: the store is asked only where
    it is not ``known`` that the last run wrote this object. Without a position the run reads
    every row, and may replace the object."""
    if (
        ctx.source.mode is not AcquisitionMode.INCREMENTAL_APPEND
        or _binding_destination_uri(ctx) is None
        or _partition_columns(ctx)
        or ctx.state_store.get_cursor(ctx.product_id, ctx.build_id, stream) is None
    ):
        return ""
    from fluid_build.observability.secret_redactor import redact_value

    from .._acquisition_destination import refused_append, run_that_wrote
    from .._late_arrival import extract_late_arrival_policy
    from .._position import Known

    sink_format = (ctx.sink.format or "parquet").lower()
    path = _resolve_destination_path(ctx, stream, sink_format, Path(ctx.workdir))
    uri = str(redact_value(path))  # as the store keeps it in the records
    records = ctx.state_store.list_runs(ctx.product_id, ctx.build_id, limit=sys.maxsize)
    run_id = run_that_wrote(records, stream, uri)
    if not run_id:
        if known not in (Known.ANOTHER_DATE, Known.NOTHING):
            return ""
        holds = _place_has_rows(ctx, path, sink_format)
        # A role that cannot list the bucket may still write one object for each date.
        if holds is False or (holds is None and known is Known.ANOTHER_DATE):
            return ""
    # What _refused_partitioned_destination would refuse is no way on.
    late = (extract_late_arrival_policy(contract_or_source=ctx.source) or {}).get("enabled")
    can = not late and sink_format in ("parquet", "csv")
    folder = f".fluid/runs/{ctx.product_id}/{ctx.build_id}/" if can else ""
    return refused_append(_build_expose(ctx) or {}, uri, run_id, partitions=folder)


def _duckdb_cuts(folder: str) -> bool:
    """Whether DuckDB would write the partitions of ``folder`` into another one. Until 2.0 it
    takes the letters outside of ASCII off the end of the name: ``orders ü`` is written as
    ``orders ``, where nothing reads the rows. Elsewhere in the path such a letter is fine."""
    import duckdb

    from fluid_build.providers._duckdb_sandbox import duckdb_version

    last = folder.rstrip("/")[-1:]
    return not last.isascii() and duckdb_version(duckdb) < (2, 0, 0)


def _named_for_duckdb(folder: str) -> str:
    """``folder``, one of this machine, as DuckDB has to be told it: with ``/.`` behind a name
    that :func:`_duckdb_cuts`, which is the same folder and is not cut. It has to be there."""
    if not _duckdb_cuts(folder):
        return folder
    os.makedirs(folder, exist_ok=True)
    return f"{folder.rstrip('/')}/."


def _cut_by_duckdb(path: str) -> str:
    """Why the partitions of ``path``, in a bucket, would go into another folder, else ``""``. In a
    store ``/.`` would be a part of each name."""
    if not _duckdb_cuts(path):
        return ""
    import duckdb

    return (
        f"DuckDB {duckdb.__version__} writes the partitions of a folder whose name ends in a "
        "letter such as ü into another folder. Install DuckDB 2.0 or later, or end the path with "
        "one of the letters a to z or a digit."
    )


def _refused_partitioned_destination(ctx: RunContext, streams: List[str]) -> str:
    """Why this build cannot write its partitioned Glue table, else ``""``.

    The late-arrival split rewrites the landed file with its on-time rows, and a
    partitioned table has a directory of files instead, so the two are refused
    together rather than the split skipped. So is a table at a location no stream
    lands in: rows written elsewhere would be in no partition.
    """
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.providers.aws_layout import (
        SINGLE_FILE_FIX,
        partitioned_hive_table,
    )

    from .._late_arrival import extract_late_arrival_policy

    expose = _build_expose(ctx) or {}
    binding, loc = _binding_and_location(ctx)
    try:
        keys = partitioned_hive_table(binding)
    except UnsupportedBindingError as exc:
        return f"partitioned table: {exc} {' '.join(exc.remediation)}"
    if not keys:
        return ""
    where = (
        f"partitioned table: expose {expose.get('exposeId')!r} is a Glue table "
        f"partitioned by ({', '.join(keys)})"
    )
    sink_format = (ctx.sink.format or "parquet").lower()
    if sink_format not in ("parquet", "csv"):
        return (
            f"{where}, and the build's sink format is {sink_format}, which DuckDB does not "
            "write partitioned. Land it as parquet or csv."
        )
    path = loc.get("path")
    on_this_machine = bool(path) and not _is_remote_uri(str(path)) and not loc.get("bucket")
    cut = "" if on_this_machine else _cut_by_duckdb(str(path or ""))
    if cut:
        return f"{where}, and {cut}"
    if on_this_machine:
        local = Path(ctx.workdir, str(path))
        if local.exists() and not local.is_dir():
            return (
                f"{where}, and {local} is a file (an unpartitioned run's), where the "
                "partitions' directory goes. Move or remove it, then run again."
            )
    if not path or len(ctx.source.streams) > 1:
        return (
            f"{where}, and the build lands its {len(streams)} stream(s) outside its "
            "location (a single stream lands at location.path), so no partition would "
            f"hold them. {SINGLE_FILE_FIX}"
        )
    if ctx.source.mode in (AcquisitionMode.INCREMENTAL_DEDUP, AcquisitionMode.INCREMENTAL_MERGE):
        return (
            f"{where}, and the build's mode is {ctx.source.mode.value}, which a partitioned "
            "write cannot apply: it replaces or appends whole files, and merges no row into "
            "another file. Use full_refresh (each run replaces the partitions it writes) or "
            "incremental_append."
        )
    if (extract_late_arrival_policy(contract_or_source=ctx.source) or {}).get("enabled"):
        return (
            f"{where}, and the build declares a late-arrival split, which rewrites one "
            "landed file. Drop the watermark's allowedLateness, or write the table with "
            "another engine."
        )
    return ""


def _required_null_keys(
    ctx: RunContext, partitioned: Optional[PartitionedWrite]
) -> Tuple[str, ...]:
    """The partition keys the expose declares ``required``: Athena projects them, so a
    null one written under ``__HIVE_DEFAULT_PARTITION__`` would never be read."""
    if partitioned is None:
        return ()
    expose = _build_expose(ctx) or {}
    contract = expose.get("contract") if isinstance(expose.get("contract"), dict) else {}
    required = {
        c.get("name")
        for c in (contract.get("schema") or [])
        if isinstance(c, dict) and c.get("required") is True
    }
    return tuple(key for key in partitioned.keys if key in required)


def _checked_partitioned_write(
    con: Any, ctx: RunContext, stream: str, out_path: str, fmt: str, keys: Tuple[str, ...]
) -> Optional[PartitionedWrite]:
    """The stream's partitioned write (``None`` for one file), refused before the COPY
    when a full refresh would leave files another run wrote beside the new ones."""
    partitioned = _partitioned_write(ctx, stream, keys)
    if partitioned is None or partitioned.append:
        return partitioned
    foreign = _foreign_partition_files(con, ctx, out_path, partitioned, fmt)
    if foreign:
        raise RuntimeError(
            f"partitioned table: a full refresh would leave {len(foreign)} file(s) another "
            f"run wrote under {out_path} (first: {foreign[0]}), and their rows would be read "
            "with the new ones. Remove them, or run incremental_append."
        )
    return partitioned


def _expose_id(ctx: RunContext) -> str:
    return str((_build_expose(ctx) or {}).get("exposeId") or "")


def _glue_layout_of(ctx: RunContext) -> Optional["GlueLayout"]:
    """The layout of the Glue table the build writes, None where ``validate`` refuses it."""
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.providers.aws_layout import glue_layout

    expose = _build_expose(ctx) or {}
    exposes = ctx.contract.get("exposes") or []
    index = next((i for i, e in enumerate(exposes) if e is expose), 0)
    try:
        version = ctx.contract.get("fluidVersion")
        return glue_layout(expose, index, _binding_and_location(ctx)[0], version)
    except UnsupportedBindingError:
        return None
    except Exception as exc:  # noqa: BLE001 - a layout nothing can read never fails a build
        LOG.warning("duckdb.glue_layout_unreadable err=%s", type(exc).__name__)
        return None


def _as_contract_spells(con: Any, select_sql: str, keys: Sequence[str]) -> str:
    """``select_sql`` with each partition key column named as the contract spells it: DuckDB
    names the ``<key>=<value>/`` folders after the column."""
    if not keys:
        return select_sql
    names = [str(row[0]) for row in con.execute(f"DESCRIBE {select_sql}").fetchall()]
    spelled = {name: key for key in keys for name in names if name.lower() == key.lower()}
    if all(name == key for name, key in spelled.items()):
        return select_sql
    columns = ", ".join(_quoted(spelled.get(name, name)) for name in names)
    return f"SELECT * FROM ({select_sql}) AS landed({columns})"  # by position, not by name


def _quoted(name: str) -> str:
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def _partition_checks(
    con: Any,
    ctx: RunContext,
    out_path: str,
    partitioned: Optional[PartitionedWrite],
    fmt: str,
    layout: Optional["GlueLayout"],
    masker: Optional["LandingMasker"],
    landed_sel: str,
) -> Callable[[], Dict[str, Any]]:
    """A partitioned write's checks around its COPY. Refuses now the rows Athena's projection
    never reads, and returns the step for after the COPY: it checks what landed, registers
    the partitions and answers the facets to record."""
    if partitioned is None:
        return dict
    masked: Set[str] = set()
    if masker is not None:
        masked = {str(column).lower() for column in masker.facet()["columns"]}
    projection = dict(layout.projection) if layout is not None else {}
    if not projection:

        def unprojected() -> Dict[str, Any]:
            _refuse_null_partitions(con, ctx, out_path, partitioned, fmt)
            registration = _register_partitions(ctx, out_path, layout, masked)
            return {"partition_registration": registration}

        return unprojected
    _glue_partitions.check_rows(
        con,
        landed_sel,
        partitioned.keys,
        projection,
        expose_id=_expose_id(ctx),
        masked=masked,
    )
    before = _glue_partitions.outside_folders(
        _partition_files(ctx, con, out_path, partitioned, fmt), partitioned.keys, projection
    )

    def projected() -> Dict[str, Any]:
        files = _partition_files(ctx, con, out_path, partitioned, fmt)
        _refuse_null_partitions(con, ctx, out_path, partitioned, fmt, files=files)
        outside = _glue_partitions.outside_folders(files, partitioned.keys, projection)
        _glue_partitions.refuse_outside_folders(
            outside - before,
            out_path,
            projection,
            expose_id=_expose_id(ctx),
            masked=masked,
        )
        return {"partition_registration": _register_partitions(ctx, out_path, layout, masked)}

    return projected


def _partition_files(
    ctx: RunContext, con: Any, out_path: str, partitioned: PartitionedWrite, fmt: str
) -> List[str]:
    ext = "csv" if fmt == "csv" else "parquet"
    return _list_files(ctx, con, _partition_glob(out_path, partitioned.keys, ext))


def _register_partitions(
    ctx: RunContext, out_path: str, layout: Optional["GlueLayout"], masked: Set[str]
) -> Dict[str, Any]:
    """Register the landed partitions of a table Athena does not project."""
    if layout is not None and layout.projection:
        return _glue_partitions.outcome(_glue_partitions.NOT_NEEDED)
    binding, loc = _binding_and_location(ctx)
    # The binding's own region, one left templated passed over, as verify reads it.
    named = (str(raw).strip() for raw in (loc.get("region"), binding.get("region")) if raw)
    keys = None
    if layout is not None:
        keys = [(key.name, key.hive_type) for key in layout.keys]
    return _glue_partitions.after_landing(
        database=str(loc.get("database") or ""),
        table=str(loc.get("table") or ""),
        keys=keys,
        destination=out_path,
        region=next((value for value in named if "{{" not in value), None),
        connection=ctx.source.connection.raw or {},
        masked=frozenset(masked),
    )


def _refuse_null_partitions(
    con: Any,
    ctx: RunContext,
    out_path: str,
    partitioned: PartitionedWrite,
    fmt: str,
    *,
    files: Optional[List[str]] = None,
) -> None:
    """Fail the stream when it wrote a null value of a required key: the rows sit under
    ``<key>=__HIVE_DEFAULT_PARTITION__/``, which Athena's projection never names."""
    keys = _required_null_keys(ctx, partitioned)
    if not keys:
        return
    if files is None:
        files = _partition_files(ctx, con, out_path, partitioned, fmt)
    for key in keys:
        marker = f"/{key}=__HIVE_DEFAULT_PARTITION__/"
        hit = next((name for name in files if marker in name), None)
        if hit is not None:
            raise RuntimeError(
                f"partitioned table: rows with a null {key}, which the contract declares "
                f"required, landed under {hit}; Athena's partition projection never reads "
                f"that partition. Remove the files of this run before you run it again. Fix the "
                f"source rows, or declare {key} not required (the table is then not projected)."
            )


def _partitioned_write(
    ctx: RunContext, stream: str, keys: Tuple[str, ...]
) -> Optional[PartitionedWrite]:
    """The stream's partitioned write, ``None`` for one file. Each partition's file is
    named after the table (else the stream); ``incremental_append`` appends."""
    if not keys:
        return None
    expose = _build_expose(ctx)
    loc = ((expose or {}).get("binding") or {}).get("location") or {}
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", str(loc.get("table") or stream)) or "data"
    append = ctx.source.mode is AcquisitionMode.INCREMENTAL_APPEND
    return PartitionedWrite(keys=keys, append=append, file_stem=stem)


def _build_expose(ctx: RunContext) -> Optional[Dict[str, Any]]:
    """The expose this build writes: the first one its ``outputs`` resolves to.

    It was ``exposes[0]`` whatever the build, so in a contract with two builds the
    second wrote to the first one's destination (for a BigQuery binding, truncating
    another build's table). :func:`build_output_exposes` is the one place that maps a
    build to its exposes: an output that is no exposeId, or no outputs beside several
    exposes, raises its typed ``BuildOutputsError``. A contract with one expose, or a
    build the contract does not list, keeps ``exposes[0]``.
    """
    from .._acquisition_common import landed_expose

    return landed_expose(ctx, "duckdb") or None


# ── Top-level entry point used by build_runners.base ────────────────────


def execute_duckdb_build(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    contract_dir: Path,
    *,
    dry_run: bool = False,
    sample_rows: Optional[int] = None,
    state_root: Optional[Path] = None,
) -> int:
    """Glue function called by build_runners.base. Returns exit code."""
    from fluid_build.api.hooks import HookChain

    from .._acquisition_common import (
        build_acquisition_run_context,
        get_acquisition_build_props,
    )

    props = get_acquisition_build_props(build)

    # Build the per-build HookChain from ``properties.preLand``: hooks that look at a sample of
    # the landed rows. The supported ids are ``dlp_scan`` and ``tokenize_pii``: both name the
    # columns that look like PII, and neither changes a value.
    # An id nobody knows is skipped with a debug log, so a contract that names a later
    # release's hook still runs. A hook that is named and cannot start fails the build here,
    # before the run context is built and before anything lands (``PreLandHookError``).
    pre_land = props.get("preLand") or []
    hooks: List[Any] = []
    if pre_land:
        from fluid_build.build_runners.hooks.start import start_pre_land_hooks

        hooks = start_pre_land_hooks(pre_land, build_id=build.get("id"))

    ctx = build_acquisition_run_context(
        build,
        contract,
        contract_dir,
        sample_rows=sample_rows,
        state_root=state_root,
        hook_chain=HookChain(hooks=hooks),
    )
    if ctx is None:
        return 1
    store = ctx.state_store

    runner = DuckdbRunner()
    if dry_run:
        plan = runner.plan(ctx)
        LOG.info("duckdb.dry-run streams=%s", plan.streams_planned)
        return 0

    result = runner.run(ctx)
    # Persist the run record so status/replay can find it. The typed
    # PartialFailureError is raised AFTER persistence so the on-disk
    # audit trail is intact even when the CLI surfaces a Panel.
    landed = (result.facets.get("landed") or {}).get("destinations") or {}
    duckdb_record = {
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
                # Again beside the name: redaction masks a value whose key, here the stream's
                # name, looks like a credential's (``facets.landed.destinations``: ``authors``).
                "destination": landed.get(s.name),
            }
            for s in result.streams
        ],
        "facets": result.facets,
    }
    write_run_record(
        state_store=store,
        ctx=ctx,
        result=result,
        record_dict=_signed_if_it_lists_landed_files(duckdb_record),
    )
    # Terminal OpenLineage event (COMPLETE / FAIL / ABORT). duckdb cannot
    # use ``write_run_record_and_finalize`` because it has to persist the
    # record BEFORE raising ``PartialFailureError``, so it emits the same
    # chokepoint explicitly — write → emit → finalize, in that order.
    emit_terminal_lineage_event(ctx, result=result, succeeded_states=DuckdbRunner.succeeded_states)

    if result.state is RunState.PARTIAL:
        from fluid_build._errors import PartialFailureError

        from .._dlq import state_root_flag

        succeeded = [s.name for s in result.streams if s.state is RunState.SUCCEEDED]
        failed = [s.name for s in result.streams if s.state is not RunState.SUCCEEDED]
        status = ["fluid", "runs", "status", ctx.product_id, "--build", ctx.build_id]
        status += state_root_flag(store.root)
        raise PartialFailureError.for_streams(
            succeeded=succeeded, failed=failed, status_command=shlex.join(status)
        )

    # PARTIAL was already raised above as PartialFailureError, so
    # finalize only sees SUCCEEDED or hard failures. The success-set
    # policy lives on the runner class (``DuckdbRunner.succeeded_states``).
    return finalize_run_result(
        "duckdb",
        ctx.build_id,
        result,
        succeeded_states=DuckdbRunner.succeeded_states,
        logger=LOG,
    )
