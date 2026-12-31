# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/opds/opds.py
"""
OPDS v4.1 (Open Data Product Specification) Provider — Linux Foundation / ODPI.

**OPDS** is fluid's name for the LF/ODPI **Open Data Product Specification**
v4.1. Upstream abbreviates the spec *ODPS*; fluid uses **OPDS** so it stays
unambiguous against Bitol's Open Data Product *Standard* (which also abbreviates
to ODPS). It is hosted by the Open Data Product **Initiative** (ODPI), which is
the *organisation*, not the spec. Identifiers / URLs that retain the upstream
``ODPS`` / ``ODPI`` spelling (class name, ``.name``, ``ODPS_*`` env vars) are
kept as-is; they name the upstream spec, not Bitol's.

**Distinct from Bitol ODPS-Bitol v1.0.0.** Despite both abbreviating to "ODPS",
the Bitol Open Data Product Standard (v1.0.0, ``providers/odps_standard/``,
class :class:`BitolOdpsProvider`) is a separate specification with its own
schema, JSON format, and ``contractId``-based linkage to ODCS. This module
implements the LF/ODPI OPDS v4.1 spec — single-JSON-document export, no
import support.

The three data-product standards this repo supports, kept unambiguous:
  - **OPDS** — LF/ODPI Open Data Product Specification v4.1 (this module)
  - **ODPS-Bitol** — Bitol Open Data Product Standard v1.0.0 (``odps_standard/``)
  - **ODCS** — Bitol Open Data Contract Standard v3.1.0 (``odcs/``)

Selected via ``fluid odps export --spec odps-4.1`` (legacy ``--spec odpi-4.1``
remains accepted with a deprecation warning); the Bitol ODPS v1.0.0 path is
the default (``--spec bitol-1.0.0``).

Official Specification: https://github.com/Open-Data-Product-Initiative/v4.1
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union
from urllib.parse import quote, unquote, unquote_plus

if TYPE_CHECKING:
    from .draft import DraftOptions

from fluid_build.observability.secret_key_names import (  # noqa: F401  (re-exported)
    describes_a_flag,
    describes_a_secret,
    is_secret_key,
    is_secret_reference_key,
    plain_key,
)
from fluid_build.providers._export_safety import (
    is_custom_property,
    is_plain_value,
    name_forms,
    pair_parts,
)
from fluid_build.providers.base import ApplyResult, BaseProvider, ProviderError
from fluid_build.util.contract import (
    expose_contract_id,
    get_contract_version,
    get_expose_binding,
    get_expose_contract,
    get_expose_location,
    get_expose_versions,
)

from .statements import (
    SCHEDULE_IS_NO_SERVICE_LEVEL,
    Output,
    leave_out,
    product_service_level,
    quality_targets,
    service_levels,
)
from .versions import (
    DRAFT_VERSION,
    OpdsVersionError,
    at_least,
    declared_version,
    normalize_version,
    schema_url,
)

#: Where the ODPS v4.1 specification publishes its JSON Schema. It serves the vendored
#: ``opds-schema-v4.1.0.json`` byte for byte (``tests/test_odps_vendored_schema.py`` pins its
#: hash); the GitHub page of a moving branch it replaces was an HTML page, not the schema.
ODPS_4_1_SCHEMA_URL = "https://opendataproducts.org/v4.1/schema/odps.json"

# Import optional validator module
try:
    from .validator import conforms, is_uri, validate_opds_structure

    VALIDATOR_AVAILABLE = True
except ImportError:
    VALIDATOR_AVAILABLE = False

    def is_uri(value: object) -> bool:  # type: ignore[misc]
        return isinstance(value, str) and "://" in value

    def conforms(value: object, fmt: str) -> bool:  # type: ignore[misc]
        return isinstance(value, str) and (fmt != "email" or "@" in value)


def _now_iso() -> str:
    """Generate ISO 8601 timestamp in UTC."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_date(value: Any) -> Optional[str]:
    """Truncate an ISO datetime or date string to date-only (YYYY-MM-DD). A YAML
    date or datetime (``created_at: 2024-01-01`` loads as one) is read as it is. ``None``
    for anything else: no date is made up."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value[:10]
    return None


def _safe_get(obj: Any, *keys: str, default: Any = None) -> Any:
    """Safely navigate nested dictionary keys."""
    current = obj
    for key in keys:
        if isinstance(current, dict) and key in current:
            current = current[key]
        else:
            return default
    return current


# LF/ODPI ODPS v4.1 enum vocabularies. The schema rejects values outside
# these closed sets; the helpers below map common FLUID values to the
# closest LF enum equivalent so emitted docs validate against the vendored
# odps-schema-v4.1.json. Unknown values fall back to ``_DEFAULT_*`` rather
# than failing emission — the validator will surface any mismatch.
_LF_STATUS_ENUM = (
    "announcement",
    "draft",
    "development",
    "testing",
    "acceptance",
    "production",
    "sunset",
    "retired",
)
_LF_FORMAT_ENUM = ("TOON", "JSON", "XML", "CSV", "Excel", "zip", "plain text", "GraphQL", "MCP")
#: ODPS 4.2 adds JSONL and Parquet.
_LF_FORMAT_ENUM_4_2 = (
    "TOON", "JSON", "JSONL", "XML", "CSV", "Excel", "Parquet", "zip", "plain text", "GraphQL", "MCP",
)  # fmt: skip
#: The compression values ODPS 4.2 names for a data access item.
_LF_COMPRESSIONS = ("none", "gzip", "zstd")

# ``metadata.status`` words → LF status enum. A word that is not here is not carried
# through to the document, which takes the enum only (:func:`_stated_status`).
_LF_STATUS_MAP = {
    "draft": "draft",
    "active": "production",
    "live": "production",
    "production": "production",
    "released": "production",
    "shipped": "production",
    "announcement": "announcement",
    "announced": "announcement",
    "planned": "announcement",
    "dev": "development",
    "development": "development",
    "developing": "development",
    "wip": "development",
    "test": "testing",
    "testing": "testing",
    "qa": "testing",
    "uat": "acceptance",
    "stage": "acceptance",
    "staged": "acceptance",
    "staging": "acceptance",
    "acceptance": "acceptance",
    "preprod": "acceptance",
    "deprecated": "sunset",
    "deprecating": "sunset",
    "sunset": "sunset",
    "retiring": "sunset",
    "archived": "retired",
    "retired": "retired",
    "dead": "retired",
}

# ``lifecycle.state``, FLUID's field for the status → LF status. ``preview`` has no counterpart.
_LIFECYCLE_STATUS = {"active": "production", "deprecated": "sunset", "retired": "retired"}

#: Written for a required status the contract does not state.
_DEFAULT_STATUS = "draft"
_DEFAULT_VISIBILITY = "private"
_UNSTATED = "The specification requires it and the contract does not state it."
_NO_STATUS_WORD = "The specification requires it and has no word for what the contract's {} says."

# ``kind`` → LF product type, for a kind that says what the product is. ``DataProduct`` and
# ``MLPipeline``, the kinds of the FLUID schema, do not: they get the default.
_TYPE_BY_KIND = {
    "dataset": "dataset",
    "table": "dataset",
    "view": "analytic view",
    "analytics": "analytic view",
    "dashboard": "reports",
    "report": "reports",
    "ml": "algorithm",
    "model": "algorithm",
    "pipeline": "derived data",
    "etl": "derived data",
    "raw": "raw data",
    "api": "data-driven service",
    "service": "data-driven service",
}
_DEFAULT_TYPE = "dataset"

# A ``binding.format`` that says how the output is read, whatever its location says.
_PORT_TYPE_BY_FORMAT = {
    "http_api": "API",
    "grpc_api": "gRPC",
    "redshift_serverless": "SQL",
    "redshift_external_schema": "SQL",
}

_NO_BINDING = "It states no binding, so it has no data access profile."
_NO_PORT_TYPE = "Its binding says none of file, SQL or API, so it has no data access profile."

# FLUID binding.format (and platform-derived formats) → LF format enum.
# SQL is mapped to JSON since LF's format enum is about *data representation*
# at the data-access boundary; SQL query results are most commonly conveyed
# as JSON-shaped tuples and the LF enum has no `SQL` entry.
_LF_FORMAT_MAP = {
    "json": "JSON",
    "xml": "XML",
    "csv": "CSV",
    "tsv": "CSV",
    "excel": "Excel",
    "xlsx": "Excel",
    "xls": "Excel",
    "zip": "zip",
    "text": "plain text",
    "plain": "plain text",
    "txt": "plain text",
    "graphql": "GraphQL",
    "mcp": "MCP",
    "toon": "TOON",
}
# Parquet (before ODPS 4.2), Avro, ORC, Delta, Iceberg and SQL have no ODPS ``format`` value,
# so the data access item leaves ``format`` out for them. Writing JSON for a Parquet file
# would be false.
_LF_FORMAT_MAP_4_2 = {**_LF_FORMAT_MAP, "jsonl": "JSONL", "ndjson": "JSONL", "parquet": "Parquet"}


def _stated_status(
    contract: Mapping[str, Any], metadata: Mapping[str, Any]
) -> Tuple[Optional[str], str, str]:
    """The LF status the contract states, or ``None``; the field it is read from; and, when it
    is ``None``, why. ``lifecycle.state`` decides when it is there, and ``metadata.status`` is
    read only without it: a contract in ``preview`` is not ``production``."""
    lifecycle = contract.get("lifecycle")
    state = lifecycle.get("state") if isinstance(lifecycle, Mapping) else None
    if state:
        status = _LIFECYCLE_STATUS.get(str(state).strip().lower())
        why = "" if status else _NO_STATUS_WORD.format("lifecycle.state")
        return status, "/lifecycle/state", why
    word = str(metadata.get("status") or "").strip().lower()
    status = _LF_STATUS_MAP.get(word)
    why = "" if status else _NO_STATUS_WORD.format("metadata.status") if word else _UNSTATED
    return status, "/metadata/status", why


def _required_fields(
    contract: Mapping[str, Any], metadata: Mapping[str, Any]
) -> Tuple[Tuple[str, Optional[str], str, str, str], ...]:
    """``visibility``, ``status`` and ``type``, which the specification requires: each with
    the value the contract states (or ``None``), the field that states it, the default, and why
    the default is written."""
    status, source, why = _stated_status(contract, metadata)
    kind = _TYPE_BY_KIND.get(str(contract.get("kind") or "").lower())
    visibility = metadata.get("visibility")
    return (
        ("visibility", visibility, "/metadata/visibility", _DEFAULT_VISIBILITY, _UNSTATED),
        ("status", status, source, _DEFAULT_STATUS, why),
        ("type", kind, "/kind", _DEFAULT_TYPE, _UNSTATED),
    )


def _required_details(
    contract: Mapping[str, Any],
    metadata: Mapping[str, Any],
    defaulted: List[Dict[str, str]],
) -> Dict[str, str]:
    """The required details of :func:`_required_fields`. Each one the contract does not state
    takes its default, and ``defaulted`` takes it too."""
    details = {}
    for field, stated, _source, default, why in _required_fields(contract, metadata):
        if not stated:
            defaulted.append({"field": field, "value": default, "why": why})
        details[field] = stated or default
    return details


def _leave_out_outputs(
    exposes: List[Any],
    profiles: List[Tuple[str, Mapping[str, Any], Dict[str, Any]]],
    left_out: List[Dict[str, str]],
) -> None:
    """Name each output that has no data access profile."""
    accessed = {id(expose) for _key, expose, _item in profiles}
    for index, expose in enumerate(exposes):
        if isinstance(expose, Mapping) and id(expose) not in accessed:
            why = _NO_PORT_TYPE if get_expose_binding(expose) else _NO_BINDING
            leave_out(left_out, f"/exposes/{index}", why)


def _map_lf_format(value: Optional[str], v4_2: bool = False) -> Optional[str]:
    """Map a FLUID/binding format to the ODPS ``format`` enum (4.2's with ``v4_2``), or
    ``None`` when the enum has no value for it."""
    if not value:
        return None
    key = str(value).strip().lower()
    # Honour values already inside the enum (case-insensitive).
    for canonical in _LF_FORMAT_ENUM_4_2 if v4_2 else _LF_FORMAT_ENUM:
        if canonical.lower() == key:
            return canonical
    return (_LF_FORMAT_MAP_4_2 if v4_2 else _LF_FORMAT_MAP).get(key)


def _compression_of(binding: Mapping[str, Any]) -> Optional[str]:
    """The compression of the data a binding states (``compression`` on the binding or in its
    ``properties``), when it is one ODPS 4.2 names (none, gzip, zstd); ``None`` otherwise."""
    properties = binding.get("properties")
    candidates = (
        binding.get("compression"),
        properties.get("compression") if isinstance(properties, Mapping) else None,
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip().lower() in _LF_COMPRESSIONS:
            return candidate.strip().lower()
    return None


def _unique_key(key: str, taken: set) -> str:
    """``key``, or ``key-2``, ``key-3`` ... when ``taken`` holds it; the result is added to ``taken``."""
    unique, n = key, 2
    while unique in taken:
        unique, n = f"{key}-{n}", n + 1
    taken.add(unique)
    return unique


def _json_pointer_part(key: str) -> str:
    """``key`` as one part of a JSON pointer inside a URI reference."""
    return quote(key.replace("~", "~0").replace("/", "~1"), safe="-._~")


# ``outputPortType`` guidance from the location kind.
_SQL_PLATFORMS = frozenset(
    {
        "bigquery",
        "snowflake",
        "databricks",
        "redshift",
        "duckdb",
        "postgres",
        "postgresql",
        "pgvector",
        "mysql",
        "athena",
        "glue",
    }
)
_FILE_PLATFORMS = frozenset({"local", "gcs", "s3", "adls", "azure_blob", "sftp"})
_API_PLATFORMS = frozenset({"rest", "http", "https", "api"})
_FILE_FORMATS = frozenset(
    {"csv", "tsv", "parquet", "avro", "orc", "json", "jsonl", "xml", "excel", "xlsx", "zip"}
)


_URL_START = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*)://(.*)", re.DOTALL)
_URL_IN_TEXT = re.compile(r"(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]{0,63}://\S+")
_TRAILING_PUNCTUATION = ".,;:!)]}>'\""

#: A value that only points at an environment variable is not a secret either.
_ENV_PLACEHOLDER = re.compile(
    r"\s*(?:\{\{\s*env\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})\s*"
)
_ENV_VAR_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_K8S_NAME = re.compile(r"[a-z0-9][-a-z0-9.]*[a-z0-9]")
_URI_REFERENCE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s@]*")
_FIELD_SELECTOR = re.compile(r"[A-Za-z0-9_.\-]+")
_FILE_REFERENCE = re.compile(r"file://[^\s?#;@]*")


def _is_uri_reference(text: str) -> bool:
    """Whether ``text`` is a ``scheme://`` pointer that carries no secret: a URI that
    :func:`safe_url` would write unchanged (no userinfo, query or ``;params``), or a
    ``file://`` path. A fragment stays only as a bare field name (``vault://kv/path#field``),
    so a secret written as a field name (``#S3CR3T``) is kept as the selector it looks like;
    a fragment with ``=``, ``&``, ``/``, ``?`` or ``@`` is not a reference."""
    base, hash_mark, fragment = text.partition("#")
    if hash_mark and not _FIELD_SELECTOR.fullmatch(fragment):
        return False
    if _FILE_REFERENCE.fullmatch(base):
        return _redacted(base) == base
    return safe_url(base) == base


def _looks_like_reference(value: Any) -> bool:
    """Whether every value is a pointer to a secret, not a secret: an env
    placeholder, a ``scheme://`` reference without userinfo, an ARN, an environment
    variable name, or a Kubernetes-style name (it holds a ``-`` or ``.``)."""
    if isinstance(value, (list, tuple)):
        return bool(value) and all(_looks_like_reference(v) for v in value)
    if not isinstance(value, str):
        return False
    text = value.strip()
    if _ENV_PLACEHOLDER.fullmatch(text) or _ENV_VAR_NAME.fullmatch(text):
        return True
    if _URI_REFERENCE.fullmatch(text):
        return _is_uri_reference(text)
    if re.fullmatch(r"arn:[a-z0-9-]+:[a-z0-9-]+:[a-z0-9-]*:[0-9]*:\S+", text):
        return True
    return bool(_K8S_NAME.fullmatch(text)) and ("-" in text or "." in text)


def _redacted(text: str) -> str:
    from fluid_build.observability.secret_redactor import redact_secret_text

    # Patterns only: the export must not depend on the credentials the environment that
    # runs it holds (a ``POSTGRES_PASSWORD=postgres`` would hide every ``postgres``).
    return redact_secret_text(text, known_values=False)


_HOST = r"[A-Za-z0-9._~\-]+|\[[0-9A-Fa-f:.]+(?:%25[A-Za-z0-9._~\-]+)?\]"
_AUTHORITY = re.compile(rf"(?:{_HOST})(?::[0-9]{{1,5}})?")
#: A BigQuery authority is a project id, which may be ``domain:project``.
_BIGQUERY_AUTHORITY = re.compile(r"[A-Za-z0-9._:~\-]+")


def _decoded(text: str) -> str:
    """``text`` percent-decoded until it stops changing (at most three rounds), so
    ``%253F`` is read as the ``?`` it hides."""
    for _ in range(3):
        again = unquote(text)
        if again == text:
            break
        text = again
    return text


def safe_url(text: str) -> Optional[str]:
    """``text`` as scheme, host, port and path only, or ``None``.

    An allowlist: userinfo, query, ``;params`` and fragment are dropped, so a
    password, signature or token cannot ride along, and so is a path that holds a
    token the secret redactor knows. It fails closed: ``None`` for text with
    whitespace, a control character or a backslash, for an ``@`` that follows a
    ``/``, ``?``, ``#`` or ``;`` (a password or query that bends the host), for a port
    that is not digits, for a host with anything but host characters, for no
    ``scheme://`` (a relative path, ``urn:``, ``mailto:``), for ``file:``, an empty
    host, and anything that is not a URI. The authority starts after the LAST ``@``.
    """
    match = _URL_START.fullmatch(text.strip())
    if not match:
        return None
    scheme, rest = match.group(1).lower(), match.group(2)
    if scheme == "file" or len(scheme) < 2 or re.search(r"[\s\\\x00-\x1f\x7f]", rest):
        return None
    if "@" in rest:
        before, _, rest = rest.rpartition("@")
        if any(c in before for c in "/?#;"):
            return None
    for mark in "?#;":
        rest = rest.split(mark, 1)[0]
    authority, slash, path = rest.partition("/")
    pattern = _BIGQUERY_AUTHORITY if scheme == "bigquery" else _AUTHORITY
    if not pattern.fullmatch(authority):
        return None
    # An encoded ``?`` or ``#`` in the path (``x%3Fpassword=``, ``x%23token``) is a
    # query or fragment in disguise, so the URL fails closed.
    decoded_path = _decoded(path)
    # After the three rounds nothing may still decode: a fourth layer hides a ``?`` as well.
    if (
        any(mark in decoded_path for mark in "?#@;")
        or "%25" in decoded_path
        or unquote(decoded_path) != decoded_path
    ):
        return None
    result = f"{scheme}://{authority}{slash}{path}"
    # The path is read as written and as decoded: a token the redactor knows fails.
    decoded = _decoded(result)
    if not is_uri(result) or _redacted(result) != result or _redacted(decoded) != decoded:
        return None
    return result


_DROP = object()

#: ``name:password@host`` in text, in any dress (``redis:pw@h``, ``http:/u:pw@h``, ``:/u:pw@h``,
#: ``a//u:pw@h``, ``(//u:pw@h)``): a credential with no authority to cut it from. The match
#: starts at the start of a word, and not right after ``://``, where :func:`safe_url` cuts the
#: userinfo of a real URL.
_NAME_PASSWORD_AT = re.compile(r"(?<![^\s/@:])([^\s/@:]{1,256}):([^\s/@]{1,256})@\S")
#: ``image:tag@sha256:<hex>`` (a pinned image) and ``06:00@UTC`` (a clock time) are not credentials.
_IMAGE_DIGEST = re.compile(r"sha\d+:[0-9a-fA-F]*[a-fA-F]")
_CLOCK_TIME = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
#: ``//user@host`` with no scheme and no password.
_SCHEME_RELATIVE_USERINFO = re.compile(r"(?<![A-Za-z0-9+.\-:/])//[^\s/@]{1,256}@")


def _holds_opaque_userinfo(text: str) -> bool:
    """Whether ``text`` holds a ``name:password@host`` credential. A plain
    ``mailto:name@host`` address is not one; ``mailto:name:password@host`` is, and so is
    ``Contact:name@host``, which no space separates."""
    if _SCHEME_RELATIVE_USERINFO.search(text):
        return True
    for found in _NAME_PASSWORD_AT.finditer(text):
        if text[max(0, found.start() - 3) : found.start()] == "://":
            continue
        scheme = re.search(r"[A-Za-z][A-Za-z0-9+.\-]*$", found.group(1))
        if scheme and scheme.group(0).lower() == "mailto" and ":" not in found.group(2):
            continue
        if _IMAGE_DIGEST.match(text, found.end() - 1) or _CLOCK_TIME.fullmatch(
            f"{found.group(1)}:{found.group(2)}"
        ):
            continue
        return True
    return False


def _scrub_text(text: str) -> Any:
    """A string that is a URL, as :func:`safe_url` (or ``_DROP``). In longer text every
    URL that :func:`safe_url` accepts is replaced by its cut form (scheme, host, port,
    path), which keeps the text; a URL it refuses, or a result that still holds a
    ``scheme:userinfo@host`` credential or a ``://`` with an ``@`` after it, drops the
    whole string."""
    if _holds_opaque_userinfo(text):
        return _DROP
    if "://" not in text:
        return text
    if _URL_START.fullmatch(text.strip()):
        return safe_url(text) or _DROP

    failed = False

    def replace(found: "re.Match[str]") -> str:
        nonlocal failed
        url = found.group(0)
        bare = url.rstrip(_TRAILING_PUNCTUATION)
        safe = safe_url(bare)
        failed = failed or safe is None
        return (safe or "") + url[len(bare) :]

    cut = _URL_IN_TEXT.sub(replace, text)
    if failed or _holds_opaque_userinfo(cut) or _at_after_a_scheme(cut):
        return _DROP
    return cut


def _at_after_a_scheme(text: str) -> bool:
    """Whether an ``@`` comes anywhere after the first ``://`` in ``text``. This is what
    ``re.search(r"://.*@", text, re.DOTALL)`` answers, in linear time: that regex retries
    ``.*`` from every ``://`` and is quadratic on text with many of them and no ``@``."""
    start = text.find("://")
    return start != -1 and text.find("@", start + 3) != -1


_QUERY_PAIR = re.compile(r"(?:^|[?&])([A-Za-z0-9_.\-]{1,64})=")


def _query_names_a_secret(text: str) -> bool:
    """Whether ``text`` is query-string shaped and one of its parameters names a
    secret (``sv=1&sig=...``): the redactor knows only a long ``sig=`` value. A parameter that
    only describes a secret (``token_type=Bearer``) holds a plain value, or it carries one. Its
    value runs up to the next parameter, so a credential that holds a ``&`` is read whole."""
    if " " in text:
        return False
    found = list(_QUERY_PAIR.finditer(text))
    for index, parameter in enumerate(found):
        name = parameter.group(1)
        if is_secret_key(name):
            return True
        if describes_a_secret(name):
            stop = found[index + 1].start() if index + 1 < len(found) else len(text)
            if not is_plain_value(
                unquote_plus(text[parameter.end() : stop].rstrip(_TRAILING_PUNCTUATION))
            ):
                return True
    return False


_ODBC_PASSWORD = re.compile(r"(?i)(?:^|[;\s])(?:pwd|pw|pass)\s*=")
_LOOKS_LIKE_A_COMMAND = re.compile(r"(?<![A-Za-z0-9])[-/][A-Za-z]|--[A-Za-z]")
#: Words end at whitespace, and before a flag: ``--x`` or ``---x`` anywhere, ``-x`` after a
#: character that is not a letter, a digit or a dash, and ``/x`` after such a character
#: unless it is the second slash of ``://`` (``x&--password``, ``x_--password``, ``x)-p``,
#: ``x//p:...``; ``<b>--password</b>`` splits off ``/b>``; ``https://auth.example.com`` stays).
_WORD_BREAK = re.compile(
    r"\s+|(?<!-)(?=-{2,}[A-Za-z])|(?<=[^A-Za-z0-9\s\-])(?=-[A-Za-z])"
    r"|(?<=[^A-Za-z0-9\s\-])(?<!:/)(?=/[A-Za-z])"
)


def _is_ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _clean_word(word: str) -> str:
    """``word`` without what wraps it: every character that is not an ASCII letter or digit
    at the end, and at the start all but a leading run of ``-`` or a single leading ``/``
    (``**--x**``, ``\u00ab--x\u00bb``, ``_--x_``). One pass from each end, so a long run of
    punctuation costs a linear scan."""
    start = 0
    while start < len(word) and not _is_ascii_alnum(word[start]):
        start += 1
    prefix, rest = word[:start], word[start:]
    keep = ""
    if prefix:
        dashes = len(prefix) - len(prefix.rstrip("-"))
        if dashes:
            keep = "-" * dashes
        elif prefix.endswith("/"):
            keep = "/"
    out = keep + rest
    end = len(out)
    while end and not _is_ascii_alnum(out[end - 1]):
        end -= 1
    return out[:end]


#: shlex is quadratic on quote-dense text; above this the word split alone is read.
_SHLEX_LIMIT = 64 * 1024

log = logging.getLogger(__name__)


def _is_secret_flag(arg: Any) -> bool:
    """Whether ``arg`` is a command-line flag (``-x``, ``--x``, ``/x``) that carries a
    secret: by the flag rules ``fluid auth`` uses to clean a command line, or because its
    name is a secret key name (``--client_secret``, ``--pwd``, ``/p:x``)."""
    if not (isinstance(arg, str) and len(arg) > 1 and arg[0] in "-/"):
        return False
    from fluid_build.observability.secret_redactor import (
        SENSITIVE_FLAG_SUFFIXES as _SENSITIVE_FLAG_SUFFIXES,
    )
    from fluid_build.observability.secret_redactor import SENSITIVE_FLAGS as _SENSITIVE_FLAGS

    bare = arg.lstrip("-/").split("=")[0].split(":")[0]
    if not bare or (arg[0] == "/" and "/" in bare):
        return False  # a path, not a flag
    dashed = f"--{bare}".lower()
    return (
        f"-{bare}".lower() in _SENSITIVE_FLAGS
        or dashed in _SENSITIVE_FLAGS
        or any(dashed.endswith(suffix) for suffix in _SENSITIVE_FLAG_SUFFIXES)
        or is_secret_key(bare)
    )


def _opens_a_flag(item: Any) -> bool:
    """Whether ``item`` is a flag (``-v``, ``--dry-run``, ``--mode=fast``) and not a value that
    starts with a dash: what follows the dashes up to an ``=`` reads as a plain label."""
    if not (isinstance(item, str) and item[:1] == "-"):
        return False
    name = item.lstrip("-").split("=", 1)[0]
    return bool(name) and is_plain_value(name)


def _describing_flag_span(items: List[Any], i: int) -> int:
    """How many items from ``i`` go with a flag that only describes a secret (``--auth-type``,
    ``--secrets-policy``) and is given a value that is no plain value: its own text when the value
    is inline (``--secret-source=x``, ``/secret-source:x``), the flag and the item after it
    otherwise. ``0`` for any other item, and for a flag that holds a plain value or none."""
    arg = items[i]
    if not (isinstance(arg, str) and len(arg) > 1 and arg[0] in "-/"):
        return 0
    body = arg.lstrip("-/")
    bare = body.split("=")[0].split(":")[0]
    if not bare or (arg[0] == "/" and "/" in bare) or not describes_a_secret(bare):
        return 0
    if "=" in arg or ":" in arg[1:]:
        value = body[len(bare) + 1 :]
        return 0 if is_plain_value(value) else 1
    following = items[i + 1] if i + 1 < len(items) else None
    if following is None or describes_a_flag(bare):  # a switch takes no value of its own
        return 0
    if is_plain_value(following) or _opens_a_flag(following):
        return 0
    return 2


def _carries_a_credential_inline(arg: Any) -> bool:
    """``-pSECRET`` (mysql's attached password) and ``-uuser:secret`` / ``--user=u:secret``
    (curl's credential), which have no separate value token."""
    if not isinstance(arg, str):
        return False
    if arg.startswith("-p") and not arg.startswith("--") and len(arg) > 2:
        return True
    if arg.startswith("-u") and not arg.startswith("--") and ":" in arg[2:]:
        return True
    return arg.lower().startswith("--user=") and ":" in arg


def _argv_without_secrets(items: List[Any]) -> List[Any]:
    """``items`` without a secret flag and its value (``--password X`` and ``--token=X``
    go whole). Only an item that starts with ``-`` or ``/`` is read as a flag; every other
    item stays, whatever its type. A ``-u`` or ``--user`` value holding ``:`` is a
    credential (``curl -u user:secret``). A flag that only describes a secret
    (``--auth-type oauth``) keeps a plain value and goes with any other."""
    out: List[Any] = []
    i = 0
    while i < len(items):
        item = items[i]
        if _carries_a_credential_inline(item):
            i += 1
            continue
        if item in ("-u", "--user"):
            following = items[i + 1] if i + 1 < len(items) else None
            if isinstance(following, str) and ":" in following:
                i += 2
                continue
        if _is_secret_flag(item):
            inline = "=" in item or ":" in item[1:]
            i += 1 if inline else 2
            continue
        span = _describing_flag_span(items, i)
        if span:
            i += span
            continue
        out.append(item)
        i += 1
    return out


def _command_string_holds_a_secret(text: str) -> bool:
    """Whether ``text`` is a command line that has a secret flag. It is read as a shell
    line (when short enough and when it parses) and word by word, with the quotes taken
    off every word, so a quoted flag (``'--password' x``) or an apostrophe that pairs
    with a later quote cannot hide one. Text that does not parse is never dropped for
    that alone."""
    import shlex

    if not _LOOKS_LIKE_A_COMMAND.search(text):
        return False
    readings: List[List[str]] = [[_clean_word(word) for word in _WORD_BREAK.split(text) if word]]
    if len(text) <= _SHLEX_LIMIT:
        try:
            readings.append([_clean_word(word) for word in shlex.split(text)])
        except ValueError:
            # Unbalanced quotes (an apostrophe in prose): the text is not a shell line,
            # and the word-by-word reading above already covers it.
            pass
    return any(_argv_without_secrets(tokens) != tokens for tokens in readings)


def _text_is_a_secret(text: str) -> bool:
    return (
        _redacted(text) != text
        or _query_names_a_secret(text)
        or bool(_ODBC_PASSWORD.search(text))
        or _command_string_holds_a_secret(text)
    )


#: The sections of an ODPS v4.1 document a warning may name. A path is built from
#: the contract's own keys, and a key that is left out can be the secret itself, so a
#: warning names only one of these literals and never the path.
_LOG_SECTIONS = {
    "details": "details",
    "dataAccess": "dataAccess",
    "dataHolder": "dataHolder",
    "dataQuality": "dataQuality",
    "SLA": "SLA",
    "_legacy": "_legacy",
    "x-fluid": "x-fluid",
}


def _left_out(path: str, what: str) -> Any:
    """Say that a value was left out, naming only its document section (never the
    value, and never a key, which can be the secret itself), and return ``_DROP``."""
    first = path.split(".", 1)[0].split("[", 1)[0]
    log.warning(
        "ODPS v4.1 export left out %s in %s", what, _LOG_SECTIONS.get(first, "the document")
    )
    return _DROP


def _pair_values_to_drop(mapping: Mapping[Any, Any]) -> List[Any]:
    """The keys that hold the values of ``mapping`` when it is a ``{name, value}`` pair that names a
    secret, or describes one and holds a value that is no plain value, and its values are not
    environment placeholders alone. Empty when it is no such pair."""
    names, value_keys = pair_parts(mapping)
    values = [mapping[key] for key in value_keys]
    if not (names and values):
        return []
    forms = [form for name in names for form in name_forms(name)]
    holds_a_secret = any(is_secret_key(form) for form in forms) or (
        any(describes_a_secret(form) for form in forms)
        and not all(is_plain_value(v) for v in values)
    )
    only_placeholders = all(isinstance(v, str) and _ENV_PLACEHOLDER.fullmatch(v) for v in values)
    return value_keys if holds_a_secret and not only_placeholders else []


def _key_is_a_secret(forms: Iterable[str], item: Any) -> bool:
    """Whether a dict key, read in each of its ``forms``, names a secret, or describes one and holds
    a value that is no plain value (``auth_type: oauth`` is kept, ``token_provider: <token>`` is
    not): the shared rule of ``_export_safety``."""
    return any(is_secret_key(form) for form in forms) or (
        any(describes_a_secret(form) for form in forms) and not is_plain_value(item)
    )


def sanitize(value: Any, path: str = "") -> Any:
    """``value`` as the export may write it, or ``_DROP``.

    Every string is reduced by :func:`safe_url` where it is a URL (or holds one) and
    dropped where the secret redactor would change it, where it is a connection string
    with ``Pwd=``, or where it is a command line with a secret flag. A dict key is held
    to the same checks. A dict key that names a secret goes with its value, unless the
    value is an environment placeholder; a key that names where a secret lives
    (``secretRef``) stays only for a reference. An item ``{name: DB_PASSWORD, value: x}``
    (``Name``/``Value``, ``ParameterKey``/``ParameterValue``, ``name``/``default``) goes
    when its name names a secret, and a secret flag with its value goes from an argument
    list. A dropped string is logged with its path and never its value.
    """
    if isinstance(value, str):
        text = _scrub_text(value)
        if text is _DROP or _text_is_a_secret(text):
            return _left_out(path, "a string")
        return text
    if isinstance(value, Mapping):
        secret_values = _pair_values_to_drop(value)
        if secret_values:
            _left_out(path, "a name and value pair")
            if is_custom_property(value):
                return _DROP  # a name without its value is no pair
            # A definition that holds a pair beside other keys keeps them and loses the values.
            value = {k: v for k, v in value.items() if k not in secret_values}
        out: Dict[Any, Any] = {}
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if isinstance(key, str):
                # A key is a string too: one the checks would change is left out.
                if _scrub_text(key) != key or _text_is_a_secret(key):
                    _left_out(here, "a key")
                    continue
                # A key that describes a secret (``auth_type``) holds a plain value (a flag, a number,
                # a date or a label): anything else is left out, as the shared rule leaves it
                # (``_export_safety``). The key is read in every form the shared rule reads it in
                # (percent-escapes decoded, compatibility forms folded).
                forms = name_forms(key)
                if _key_is_a_secret(forms, item):
                    if not (isinstance(item, str) and _ENV_PLACEHOLDER.fullmatch(item)):
                        _left_out(here, "a secret key")
                        continue
                elif any(is_secret_reference_key(form) for form in forms):
                    if _looks_like_reference(item):
                        out[key] = item
                    else:
                        _left_out(here, "a reference key")
                    continue
            cleaned = sanitize(item, here)
            if cleaned is not _DROP:
                out[key] = cleaned
        # A container that dropping emptied goes with its parent key, so a schema that
        # wants it non-empty (``description: {"en": ...}``) stays valid.
        return out if out or not value else _DROP
    if isinstance(value, (list, tuple)):
        items = list(value)
        if any(isinstance(i, str) and i[:1] in ("-", "/") for i in items):
            items = _argv_without_secrets(items)
        cleaned_items = [sanitize(i, f"{path}[{n}]") for n, i in enumerate(items)]
        kept = [i for i in cleaned_items if i is not _DROP]
        return kept if kept or not value else _DROP
    return value


def _is_written(text: str) -> bool:
    """Whether :func:`sanitize` writes ``text``, whole or with a URL reduced, and does not drop it."""
    scrubbed = _scrub_text(text)
    return scrubbed is not _DROP and not _text_is_a_secret(scrubbed)


def _names_a_profile(key: str) -> bool:
    """Whether :func:`sanitize` keeps a profile under ``key``. An output can be named like a
    secret (``user_credentials``), and such a key goes with everything below it."""
    forms = name_forms(key)
    return (
        _scrub_text(key) == key
        and not _text_is_a_secret(key)
        and not _key_is_a_secret(forms, {"description": key})
        and not any(is_secret_reference_key(form) for form in forms)
    )


def _date_or_none(value: Any) -> Optional[str]:
    """``value`` when it is a date the schema's ``format: date`` accepts, else
    ``None``: a value taken from a contract that fails its format is left out."""
    return value if isinstance(value, str) and conforms(value, "date") else None


def _present(value: Any) -> bool:
    """False for the values that must not be written: None, "", [] and {}."""
    return value is not None and value != "" and value != [] and value != {}


def _expose_key(expose: Mapping[str, Any]) -> Optional[str]:
    """The id an expose is named by: ``exposeId``, or ``id``."""
    for name in ("exposeId", "id"):
        value = expose.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


#: Root keys of a FLUID contract that ODPS v4.1 has a field for, or that ``x-fluid`` carries
#: by name; every other root key rides in ``x-fluid.customFields``.
_OPDS_STANDARD_FIELDS = frozenset(
    {
        "id",
        "name",
        "description",
        "domain",
        "kind",
        "metadata",
        "consumes",
        "exposes",
        "build",
        "builds",
        "accessPolicy",
        "validation",
    }
)


def _x_fluid_builds(contract: Mapping[str, Any], dropped: List[int]) -> Dict[str, Any]:
    """``builds`` (else the legacy ``build``) as ``x-fluid`` carries them: allow-listed."""
    from fluid_build.providers._export_safety import carried_builds

    if "builds" in contract:
        builds = carried_builds(contract["builds"], dropped)
        return {"builds": builds} if builds else {}
    if "build" in contract:
        builds = carried_builds(contract["build"], dropped)
        return {"build": builds[0]} if builds else {}
    return {}


def _cron_of_trigger(trigger: Any) -> Optional[str]:
    """The cron a schedule trigger runs on: ``cron``, or ``schedule`` as FLUID writes it."""
    if not isinstance(trigger, Mapping) or trigger.get("type") not in (
        "schedule",
        "schedule_and_dataset",
    ):
        return None
    for key in ("cron", "schedule"):
        value = trigger.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


#: What an ISO 8601 duration looks like (upper case): ``P`` and a number or ``T`` and a number.
_ISO_DURATION_SHAPE = re.compile(r"P(?=\d|T\d)[0-9YMWDTHS.,]*")

_NO_OUTPUT_NAMED = (
    "It limits the time since the last write. The contract has several outputs, and "
    "SLA.freshness names none; updateFrequency states a rhythm, which it does not."
)


def _declared_freshness(qos: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``freshness`` block of the ``freshnessSLO`` a ``qos`` declares, as written, or
    ``None`` without one."""
    if "freshnessSLO" not in qos:
        return None
    from fluid_build.build_runners._late_arrival import parse_iso_duration

    slo = qos["freshnessSLO"]
    freshness: Dict[str, Any] = {"slo": slo}
    age = parse_iso_duration(slo) if isinstance(slo, str) else None
    if isinstance(slo, str) and _ISO_DURATION_SHAPE.fullmatch(slo.upper()):
        # Only what is written as an ISO 8601 duration is said to be one.
        freshness["format"] = "ISO8601"
    if age is not None and age.total_seconds() % 3600 == 0:
        freshness["maxAgeHours"] = int(age.total_seconds() // 3600)
    return freshness


def _levels_of_the_only_output(output: Output, left_out: List[Dict[str, str]]) -> Dict[str, Any]:
    """``SLA.availability`` and ``SLA.freshness`` name no output, so they are written only for
    a contract with one: then they say what that output's ``qos`` says."""
    qos = output.expose.get("qos")
    qos = qos if isinstance(qos, Mapping) else {}
    sla: Dict[str, Any] = {}
    if "availability" in qos:
        sla["availability"] = {"target": qos["availability"]}
    freshness = _declared_freshness(qos)
    if freshness:
        sla["freshness"] = freshness
    # What is written here is not left out.
    source = f"/exposes/{output.index}/qos"
    written = {f"{source}/availability", f"{source}/freshnessSLO"}
    left_out[:] = [entry for entry in left_out if entry["from"] not in written]
    return sla


def _leave_out_builds(contract: Mapping[str, Any], left_out: List[Dict[str, str]]) -> None:
    """What a build says about its runs is no service level of the product."""
    builds = contract.get("builds")
    if isinstance(builds, list):
        found = [(f"/builds/{n}", build) for n, build in enumerate(builds)]
    else:
        found = [("/build", contract.get("build"))]
    for where, build in found:
        execution = build.get("execution") if isinstance(build, Mapping) else None
        if not isinstance(execution, Mapping):
            continue
        if _cron_of_trigger(execution.get("trigger")):
            leave_out(left_out, f"{where}/execution/trigger", SCHEDULE_IS_NO_SERVICE_LEVEL)
        if "sla" in execution:
            leave_out(
                left_out,
                f"{where}/execution/sla",
                "It is not a field of the contract, and it names no output.",
            )


def _named_after(
    entries: List[Dict[str, str]], contract: Mapping[str, Any], contracts: int
) -> List[Dict[str, str]]:
    """``entries``, each naming its contract when the export holds more than one."""
    if contracts < 2:
        return entries
    return [{**entry, "contract": str(contract.get("id"))} for entry in entries]


def _add_declared_definitions(
    declared: Mapping[str, Any],
    declarative: Dict[str, Any],
    left_out: List[Dict[str, str]],
) -> None:
    """Add what ``metadata.sla`` states to the definitions of the outputs. A definition of it
    named like an output's keeps its content under another name."""
    theirs = declared.get("declarative")
    if isinstance(theirs, Mapping):
        taken = set(declarative)
        for name, definition in theirs.items():
            declarative[_unique_key(str(name), taken)] = definition
    elif theirs is not None:
        leave_out(left_out, "/metadata/sla/declarative", "It is not a map of named definitions.")
    product_service_level(declared, declarative)


def _description_text(description: Any) -> str:
    """The ODPS ``description`` string for a FLUID ``description``.

    A string stays as it is. Since FLUID 0.7.6 a description may be the object
    ``{purpose, usage, limitations}``; the ODPS field is a string, so the object
    becomes its ``purpose``. The official ODPS SDK (``open-data-products``,
    ``contracts/product.py``) maps an ODCS description object the same way
    (``_text(description) or _text(description_mapping.get("purpose"))``), and
    FLUID's own schema says a plain-string description is the purpose.
    """
    if isinstance(description, str):
        return description
    if isinstance(description, Mapping):
        purpose = description.get("purpose")
        if isinstance(purpose, str):
            return purpose
    return ""


def _env_legacy_opds(canonical_var: str, legacy_var: str, default: str) -> str:
    """Read an env var that has both a canonical ``ODPS_*`` and a legacy
    ``OPDS_*`` form. Prefer the canonical; warn once if only the legacy
    form is set."""
    val = os.getenv(canonical_var)
    if val is not None:
        return val
    val = os.getenv(legacy_var)
    if val is not None:
        logging.getLogger(__name__).warning(
            "%s is deprecated; rename to %s "
            "(OPDS is a letter-swap of ODPS — the canonical spec acronym)",
            legacy_var,
            canonical_var,
        )
        return val
    return default


class OdpsProvider(BaseProvider):
    """
    ODPS (Open Data Product Specification) exporter, v4.1 or v4.2 (LF / ODPI).

    This provider converts FLUID contracts into ODPS (LF/ODPI) JSON
    format, enabling integration with data catalogs, governance platforms,
    and ecosystem tools that support the ODPS standard.

    NOTE: Despite the class name, ``self.name`` returns ``"opds"`` for
    historical reasons — the provider registry (entry-point ``odps`` in
    pyproject.toml) accepts both spellings via the heuristic at
    ``bootstrap.py``. Renaming the ``.name`` property would shift catalog
    metadata keys, so the legacy string is preserved.

    Features:
    - Full ODPS v4.1 and v4.2 compliance
    - Rich metadata extraction from FLUID contracts
    - Support for batch processing of multiple contracts
    - Comprehensive governance and lineage information
    - SLA and quality metrics extraction
    - Extensible metadata preservation under x-fluid namespace
    """

    def __init__(
        self,
        version: Optional[str] = None,
        odcs_version: Optional[str] = None,
        draft: Optional["DraftOptions"] = None,
    ):
        """``version`` is the ODPS version to write (``4.1`` or ``4.2``): the one asked for,
        else ``ODPS_VERSION`` from the environment, else ``4.1``. A version asked for that the
        exporter does not write is an :class:`~.versions.OpdsVersionError`; one the
        environment names is logged and ``4.1`` is written. ``odcs_version`` is the ODCS version
        a 4.2 document names for the contract of each data access profile (the default of the
        ODCS exporter when none is given). ``draft`` is what the caller says that the
        contract does not, for a document of the 4.3 development draft (``4.3-draft``).
        """
        super().__init__()
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

        # Configuration from environment. Each setting accepts both the
        # canonical ``ODPS_*`` form and the legacy ``OPDS_*`` form (with
        # a one-time deprecation warning) so existing operator scripts
        # keep working through the rename.
        self.include_build_info = (
            _env_legacy_opds("ODPS_INCLUDE_BUILD_INFO", "OPDS_INCLUDE_BUILD_INFO", "true").lower()
            == "true"
        )
        self.include_execution_details = (
            _env_legacy_opds(
                "ODPS_INCLUDE_EXECUTION_DETAILS", "OPDS_INCLUDE_EXECUTION_DETAILS", "false"
            ).lower()
            == "true"
        )
        self.target_platform = _env_legacy_opds(
            "ODPS_TARGET_PLATFORM", "OPDS_TARGET_PLATFORM", "generic"
        )
        self.validate_output = (
            _env_legacy_opds("ODPS_VALIDATE_OUTPUT", "OPDS_VALIDATE_OUTPUT", "true").lower()
            == "true"
        )

        # ODPS version support (can be overridden by CLI). The attribute is
        # named ``opds_version`` for back-compat with external callers /
        # tests / providers that pin it; ``odps_version`` is exposed as an
        # alias property below.
        if version is None:
            from_env = _env_legacy_opds("ODPS_VERSION", "OPDS_VERSION", "")
            try:
                version = normalize_version(from_env) if from_env else None
            except OpdsVersionError as exc:
                self.logger.warning("ODPS_VERSION ignored: %s", exc)
        self.opds_version = normalize_version(version)
        self.draft = draft
        self.opds_spec_url = f"https://github.com/Open-Data-Product-Initiative/v{self.opds_version}"
        # The URL the specification publishes its schema at, which serves the vendored
        # ``opds-schema-v<version>.0.json`` byte for byte; not a GitHub page on a moving branch.
        self.opds_schema_url = schema_url(self.opds_version)
        from fluid_build.providers.odcs.versions import normalize_version as odcs_normalize

        # ``3.2.0``, not ``v3.2.0``: ODPS names the version of the standard, not an apiVersion.
        self.odcs_contract_version = odcs_normalize(odcs_version).lstrip("v")
        self.odcs_version_given = odcs_version not in (None, "")

    @property
    def odps_version(self) -> str:
        """Canonical accessor for the ODPS spec version (aliases ``opds_version``)."""
        return self.opds_version

    @odps_version.setter
    def odps_version(self, value: str) -> None:
        self.opds_version = value

    @property
    def name(self) -> str:
        """Canonical provider name.

        Returns ``"odps"`` — the canonical spec acronym. The pre-2026-05
        value was the letter-swap ``"opds"``; downstream consumers that
        keyed on ``provider.name == "opds"`` should switch to ``"odps"``.
        The registry registers both spellings (see
        ``providers/opds/__init__.py``) so ``--provider opds`` and
        ``--provider odps`` both resolve to this class.
        """
        return "odps"

    def capabilities(self) -> Mapping[str, bool]:
        """Signal exporter capabilities with enhanced feature set."""
        caps = super().capabilities()
        caps = dict(caps)
        caps.update(
            {
                "planning": True,  # Minimal planning for compatibility
                "apply": True,  # Apply returns summary but prefers render()
                "render": True,  # Primary path for export functionality
                "auth": False,  # No authentication required for export
                "graph": True,  # Can generate dependency graphs
                "validation": True,  # Can validate OPDS output
                "batch": True,  # Supports batch processing
            }
        )
        return caps

    # ---------------- Planning / Apply ----------------

    def plan(self, contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """
        Generate minimal export plan.

        Args:
            contract: FLUID contract to export

        Returns:
            List containing single export action
        """
        return [
            {
                "op": "export",
                "format": "opds",
                "source": "contract",
                "target": self.target_platform,
                "id": contract.get("id", "unknown"),
                "validation": self.validate_output,
            }
        ]

    def apply(self, actions: Iterable[Mapping[str, Any]]) -> ApplyResult:
        """
        Process export actions.

        Note: CLI should prefer render() for exporters. This method
        provides compatibility but doesn't know the output path.

        Args:
            actions: Iterable of export actions

        Returns:
            ApplyResult with summary of processed actions
        """
        results: List[Dict[str, Any]] = []
        count = 0

        for i, action in enumerate(actions):
            try:
                result = {
                    "index": i,
                    "status": "acknowledged",
                    "operation": action.get("op", "export"),
                    "format": action.get("format", "opds"),
                    "target": action.get("target", self.target_platform),
                    "message": "Export action acknowledged. Use render() for actual export.",
                }

                # Validate action structure
                if action.get("op") != "export":
                    result["warning"] = f"Unexpected operation: {action.get('op')}"

                results.append(result)
                count += 1

            except Exception as e:
                results.append(
                    {
                        "index": i,
                        "status": "error",
                        "error": str(e),
                        "operation": action.get("op", "unknown"),
                    }
                )

        return ApplyResult(
            provider=self.name,
            applied=count,
            failed=len(results) - count,
            duration_sec=0.0,  # Minimal operation
            timestamp=_now_iso(),
            results=results,
        )

    # ---------------- Render (Primary Export Method) ----------------

    def render(
        self,
        src: Union[Mapping[str, Any], Sequence[Mapping[str, Any]]],
        *,
        out: Optional[Union[Path, str]] = None,
        fmt: Optional[str] = "opds",
    ) -> Dict[str, Any]:
        """
        Convert FLUID contract(s) to OPDS JSON format.

        Args:
            src: Single contract or sequence of contracts to export
            out: Output path ('-' for stdout, None for return only)
            fmt: Export format (only 'opds' supported)

        Returns:
            OPDS-compliant JSON structure or file operation result

        Raises:
            ProviderError: If format unsupported or validation fails
        """
        # Validate input parameters
        if fmt not in (None, "opds"):
            raise ProviderError(f"Unsupported export format: {fmt!r}. Only 'opds' is supported.")

        self.logger.debug(
            "Starting OPDS export",
            extra={
                "format": fmt,
                "target_platform": self.target_platform,
                "include_build_info": self.include_build_info,
                "output_path": str(out) if out else "return",
            },
        )

        # Normalize input to list of contracts
        contracts: List[Mapping[str, Any]]
        if isinstance(src, Mapping):
            contracts = [src]
        else:
            contracts = list(src)

        # Process each contract
        opds_artifacts: List[Dict[str, Any]] = []
        processing_errors: List[Dict[str, Any]] = []
        left_out: List[Dict[str, str]] = []
        defaulted: List[Dict[str, str]] = []
        values: List[Dict[str, str]] = []
        validation_errors: List[str] = []
        validated = False

        for i, contract in enumerate(contracts):
            try:
                noted: List[Dict[str, str]] = []
                assumed: List[Dict[str, str]] = []
                marked: List[Dict[str, str]] = []
                opds_artifact = self._contract_to_opds(contract, noted, assumed, marked)
                left_out.extend(_named_after(noted, contract, len(contracts)))
                defaulted.extend(_named_after(assumed, contract, len(contracts)))
                values.extend(_named_after(marked, contract, len(contracts)))

                # Validate if enabled
                if self.validate_output:
                    validated = True
                    validation_result = self._validate_opds_artifact(opds_artifact)
                    if not validation_result["valid"]:
                        # No contract text in the log: the errors are in the payload.
                        self.logger.warning("ODPS v%s validation failed", self.opds_version)
                        prefix = (
                            f"{contract.get('id', f'contract_{i}')}: " if len(contracts) > 1 else ""
                        )
                        validation_errors.extend(
                            f"{prefix}{message}" for message in validation_result["errors"] or []
                        )

                opds_artifacts.append(opds_artifact)

            except ProviderError:
                raise  # Don't swallow validation/provider errors
            except Exception as e:
                error_info = {
                    "contract_index": i,
                    "contract_id": contract.get("id", f"contract_{i}"),
                    "error": str(e),
                    "error_type": type(e).__name__,
                }
                processing_errors.append(error_info)
                self.logger.error(
                    "Failed to process contract",
                    extra={"contract_index": i, "error_type": error_info["error_type"]},
                )

        # Fail loudly when NOTHING could be mapped. The pre-2026-06 behaviour
        # collected the swallowed exceptions, built a payload whose
        # ``artifacts`` was an empty list, and let the CLI write the literal
        # string ``[]`` to disk while exiting 0 — a silent corruption that
        # looked like success. A render that produced zero artifacts is a hard
        # failure: re-raise the real reason(s) so the caller gets a non-zero
        # exit and an actionable message instead of garbage output.
        if not opds_artifacts:
            detail = "; ".join(
                f"{e['contract_id']}: {e['error_type']}: {e['error']}" for e in processing_errors
            )
            raise ProviderError(
                f"ODPS v{self.opds_version} export produced no document: "
                f"all {len(contracts)} contract(s) failed to map. {detail}".strip()
            )

        # Build final payload
        payload = self._build_opds_payload(
            opds_artifacts,
            processing_errors,
            validation=(
                {"valid": not validation_errors, "errors": validation_errors} if validated else None
            ),
        )

        if left_out:
            payload["left_out"] = left_out
        if defaulted:
            payload["defaulted"] = defaulted
        if values:
            payload["values"] = values  # the draft's mapping report

        # Handle output
        if out and out != "-":
            return self._write_opds_file(payload, Path(out))
        else:
            return payload

    # ---------------- FLUID → OPDS Conversion ----------------

    def _contract_to_opds(
        self,
        contract: Mapping[str, Any],
        left_out: Optional[List[Dict[str, str]]] = None,
        defaulted: Optional[List[Dict[str, str]]] = None,
        values: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """Convert a single FLUID contract to OPDS format.

        Generates OPDS v4.1-compliant structure with nested
        ``product.details`` AND mirrors the same fields at the top
        level — the dual shape is part of the OPDS v4.1 spec for
        round-trip compatibility with v4.0 readers, not a legacy
        back-compat artefact of fluid.

        Args:
            contract: FLUID contract dictionary

        Returns:
            OPDS-compliant artifact dictionary
        """
        left_out = [] if left_out is None else left_out
        defaulted = [] if defaulted is None else defaulted
        if self.opds_version == DRAFT_VERSION:
            # The draft has its own document: it states less and links the FLUID contract.
            from .draft import DraftOptions, build_draft

            options = self.draft or DraftOptions()
            marks = [] if values is None else values
            return build_draft(self, contract, options, left_out, defaulted, marks)
        contract_id = contract.get("id")
        if not contract_id:
            raise ProviderError("Contract missing required 'id' field")

        # Extract metadata helper
        metadata = contract.get("metadata", {})

        # Determine language code (default to 'en')
        lang_code = metadata.get("language", "en")
        if len(lang_code) != 2:
            lang_code = "en"

        # Build OPDS v4.1 compliant structure
        opds_artifact = {
            # OPDS v4.1 required fields
            "schema": self.opds_schema_url,  # 'schema' not '$schema' per v4.1
            "version": declared_version(self.opds_version),  # OPDS version
            # Product section with language-specific details (OPDS v4.1 structure)
            "product": {
                "details": {
                    lang_code: {
                        "name": contract.get("name", contract_id),
                        "productID": contract_id,
                        **_required_details(contract, metadata, defaulted),
                        "created": _date_or_none(_to_date(_safe_get(metadata, "created_at"))),
                        "updated": _date_or_none(_to_date(_safe_get(metadata, "updated_at"))),
                        "description": _description_text(contract.get("description", "")),
                        "valueProposition": metadata.get("value_proposition", ""),
                        "productVersion": self._extract_version_info(contract),
                        "categories": self._categories(contract),
                        "tags": metadata.get("tags", []),
                    }
                },
            },
        }

        # A date left out for failing its format is not written as null, and neither is a
        # version or a category the contract does not state.
        for details in opds_artifact["product"]["details"].values():
            for field in ("created", "updated", "productVersion", "categories"):
                if details.get(field) in (None, []):
                    details.pop(field, None)

        self._add_data_access(contract, opds_artifact["product"], left_out)

        # Add optional OPDS sections
        sla_info = self._extract_sla_info(contract, left_out)
        if sla_info:
            opds_artifact["product"]["SLA"] = sla_info

        dq_info = self._extract_data_quality_info(contract, left_out)
        if dq_info:
            opds_artifact["product"]["dataQuality"] = dq_info

        # ``dataHolder`` is the legal entity that holds the data, which a FLUID contract
        # does not name: the owner team is not one. It is written only for an owner that
        # names its organisation; the owner itself is FLUID's own, in ``x-fluid``.
        owner_info = metadata.get("owner", {})
        if owner_info:
            data_holder = self._extract_data_holder_info(owner_info, lang_code)
            if data_holder:
                opds_artifact["product"]["dataHolder"] = data_holder

        # FLUID extensions live under product to avoid a root-level
        # additionalProperties violation (ODPS v4.1 allows only schema, version
        # and product at the root).
        opds_artifact["product"]["x-fluid"] = self._extract_fluid_extensions(contract)
        # The ODPS description is a string, so a FLUID description object
        # ({purpose, usage, limitations}) is written as its purpose above; the
        # whole object stays here so usage and limitations are not lost.
        if isinstance(contract.get("description"), Mapping):
            from fluid_build.providers._export_safety import carried_bucket

            described = carried_bucket(
                contract["description"], where="ODPS v4.1 export (description)"
            )
            if described:
                opds_artifact["product"]["x-fluid"]["description"] = dict(described)

        # Every string of the product is written as a URL reduced to scheme, host, port
        # and path, and is left out where it is a secret (see :func:`sanitize`). A
        # required field it takes out makes the document fail validation, which the
        # export reports.
        opds_artifact["product"] = sanitize(opds_artifact["product"])

        # Remove None values for cleaner output
        return {k: v for k, v in opds_artifact.items() if v is not None}

    @staticmethod
    def _categories(contract: Mapping[str, Any]) -> List[str]:
        """``details.categories``: the contract's domain, the one category it names."""
        metadata = contract.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        declared = metadata.get("categories")
        if isinstance(declared, list) and declared and all(isinstance(c, str) for c in declared):
            return list(declared)
        domain = contract.get("domain")
        context = metadata.get("businessContext")
        if not (isinstance(domain, str) and domain.strip()) and isinstance(context, Mapping):
            domain = context.get("domain")
        return [domain.strip()] if isinstance(domain, str) and domain.strip() else []

    @staticmethod
    def _coerce_owner(owner: Any) -> Dict[str, Any]:
        """Normalise a contract ``metadata.owner`` to a dict.

        FLUID contracts in the wild declare ``owner`` either as a structured
        mapping (``{team, email, ...}``) or as a bare string (the team / person
        name). The extractors below index it with ``.get()``; a bare-string
        owner therefore used to raise ``AttributeError`` deep inside
        ``_contract_to_opds`` — which the render loop swallowed into an empty
        ``[]`` document. Coercing here keeps both shapes working.
        """
        if isinstance(owner, Mapping):
            return dict(owner)
        if isinstance(owner, str) and owner.strip():
            return {"team": owner.strip()}
        return {}

    def _extract_governance_info(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract governance and compliance information."""
        governance = {}

        # Access policies
        if "accessPolicy" in contract:
            governance["accessPolicy"] = self._extract_access_policy(contract["accessPolicy"])

        # Data classification
        metadata = contract.get("metadata", {})
        if "classification" in metadata:
            governance["classification"] = metadata["classification"]

        # Compliance information
        if "compliance" in metadata:
            governance["compliance"] = metadata["compliance"]

        # Privacy information
        if "privacy" in metadata:
            governance["privacy"] = metadata["privacy"]

        # Retention policies
        if "retention" in metadata:
            governance["retention"] = metadata["retention"]

        return governance

    def _extract_access_policy(self, access_policy: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract and format access policy information."""
        policy = {}

        if "grants" in access_policy:
            grants = []
            for grant in access_policy["grants"]:
                grant_info = {
                    "principal": grant.get("principal"),
                    "permissions": grant.get("permissions", []),
                    "conditions": grant.get("conditions", {}),
                }
                grants.append(grant_info)
            policy["grants"] = grants

        if "restrictions" in access_policy:
            policy["restrictions"] = access_policy["restrictions"]

        return policy

    def _outputs(self, contract: Mapping[str, Any]) -> List[Output]:
        """Each output with the name of its profiles: the name of its data access profile,
        else its own, made unique."""
        exposes = contract.get("exposes") or []
        keys = {id(expose): key for key, expose, _item in self._data_access_profiles(exposes)}
        taken = set(keys.values())
        outputs: List[Output] = []
        for index, expose in enumerate(exposes):
            if not isinstance(expose, Mapping):
                continue
            name = _expose_key(expose) or f"port{index + 1}"
            named = name if _names_a_profile(name) else f"port{index + 1}"
            key = keys.get(id(expose)) or _unique_key(named if taken else "default", taken)
            outputs.append(Output(index, key, name, expose, contract.get("fluidVersion")))
        return outputs

    def _extract_sla_info(
        self, contract: Mapping[str, Any], left_out: List[Dict[str, str]]
    ) -> Dict[str, Any]:
        """The service levels the contract declares, and nothing it does not: for each output
        the ``uptime`` of its ``qos.availability`` (:func:`~.statements.service_levels`); for a
        contract with one output also ``availability`` and ``freshness``
        (:func:`_levels_of_the_only_output`); and what ``metadata.sla`` holds, as written.

        No ``updateFrequency``: neither a build schedule nor ``qos.freshnessSLO`` states how
        often the data is updated. A schedule is reported in ``left_out``.
        """
        outputs = self._outputs(contract)
        declarative: Dict[str, Any] = service_levels(outputs, left_out, _is_written)
        _leave_out_builds(contract, left_out)

        sla: Dict[str, Any] = {}
        if len(outputs) == 1:
            sla = _levels_of_the_only_output(outputs[0], left_out)
        else:
            for entry in left_out:
                if entry["from"].endswith("/qos/freshnessSLO"):
                    entry["why"] = _NO_OUTPUT_NAMED
        metadata = contract.get("metadata")
        declared = metadata.get("sla") if isinstance(metadata, Mapping) else None
        if declared is not None and not isinstance(declared, Mapping):
            leave_out(left_out, "/metadata/sla", "It is not a map of service levels.")
        elif declared is not None:
            sla.update((k, v) for k, v in declared.items() if k != "declarative")
            _add_declared_definitions(declared, declarative, left_out)
        if declarative:
            sla["declarative"] = declarative
        return sla

    def _extract_lineage_info(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract data lineage information."""
        lineage = {
            "upstream": [],
            "transformation": None,
        }

        # Extract upstream dependencies - v0.7.x productId only
        consumes = contract.get("consumes", [])
        for consume in consumes:
            ref = consume.get("productId") or consume.get("ref")
            if ref:
                lineage["upstream"].append(ref)

        # Extract transformation information from builds array (v0.7.x) or build object (legacy, dropped)
        builds = contract.get("builds", [])
        if builds and len(builds) > 0:
            build = builds[0]
        else:
            build = contract.get("build", {})

        if build:
            transformation = build.get("transformation", {})
            lineage["transformation"] = {
                "pattern": transformation.get("pattern"),
                "engine": transformation.get("engine"),
                "language": transformation.get("language", "sql"),
            }

        return lineage

    def _extract_version_info(self, contract: Mapping[str, Any]) -> Optional[str]:
        """``productVersion``: the version the product states, or ``None`` for none.

        The contract's own ``version``, else the one version all its exposes state (each
        states one, and they agree). Not the major an id suffix names (``_v1`` is ``1``),
        and not a default: neither is a version the contract states.
        """
        version = get_contract_version(contract)
        if version:
            return version
        exposes = [e for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
        versions = get_expose_versions(contract)
        stated = set(versions.values())
        return (
            stated.pop() if exposes and len(versions) == len(exposes) and len(stated) == 1 else None
        )

    def _extract_build_info(self, build: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract build configuration information."""
        build_info = {}

        if "transformation" in build:
            build_info["transformation"] = build["transformation"]

        if "validation" in build:
            build_info["validation"] = build["validation"]

        if "testing" in build:
            build_info["testing"] = build["testing"]

        return build_info

    def _extract_execution_info(self, execution: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract execution configuration information."""
        execution_info = {}

        if "trigger" in execution:
            execution_info["trigger"] = execution["trigger"]

        if "runtime" in execution:
            execution_info["runtime"] = execution["runtime"]

        if "retries" in execution:
            execution_info["retries"] = execution["retries"]

        return execution_info

    def _extract_fluid_extensions(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """FLUID's own blocks under ``x-fluid``, as a published document may carry them.

        Each build keeps only the keys ``providers/_export_safety.py`` allow-lists (no
        connection, SQL or credentials), and every other block loses a key or a string that
        can hold a credential, as in ODCS's ``fluidExtras``. The owner and ``consumes`` are
        here because ODPS v4.1 has no field for either: the owner team is not the legal
        entity ``dataHolder`` names, and v4.1 has no input ports.
        """
        from fluid_build.providers._export_safety import (
            DROP,
            carried_extensions,
            report_left_out,
            strip_internal,
        )

        # What an import parked in ``extensions`` travels in ``customFields`` below: the same
        # reduction the ODCS export applies to it, with the places of a server read as a location.
        contract = carried_extensions(contract, where="ODPS v4.1 export (imported fields)")
        dropped = [0]
        extensions: Dict[str, Any] = {
            "fluidVersion": contract.get("fluidVersion"),
            "originalId": contract.get("id"),
        }
        extensions.update(_x_fluid_builds(contract, dropped))

        blocks: Dict[str, Any] = {}
        metadata = contract.get("metadata")
        owner = metadata.get("owner") if isinstance(metadata, Mapping) else None
        if owner:
            blocks["owner"] = self._coerce_owner(owner)
        blocks.update({k: contract[k] for k in ("consumes", "validation") if k in contract})
        # Root keys ODPS v4.1 has no field for.
        custom = {k: v for k, v in contract.items() if k not in _OPDS_STANDARD_FIELDS}
        if custom:
            blocks["customFields"] = custom

        kept = strip_internal(blocks, dropped)
        if kept is not DROP:
            extensions.update(kept)
        report_left_out("ODPS v4.1 export (x-fluid)", dropped[0])
        return {k: v for k, v in extensions.items() if v is not None}

    def _map_fluid_kind_to_opds_type(self, kind: str) -> str:
        """
        Map FLUID contract kind to OPDS product type.

        OPDS v4.1 types: raw data, derived data, dataset, reports, analytic view,
        3D visualisation, algorithm, decision support, automated decision-making,
        data-enhanced product, data-driven service, data-enabled performance, bi-directional
        """
        return _TYPE_BY_KIND.get(kind.lower(), _DEFAULT_TYPE)

    def _writes(self, minimum: str) -> bool:
        """Whether this exporter writes ODPS ``minimum`` or a newer version."""
        try:
            return at_least(normalize_version(self.opds_version), minimum)
        except OpdsVersionError:
            return False

    def _add_data_access(
        self,
        contract: Mapping[str, Any],
        product: Dict[str, Any],
        left_out: List[Dict[str, str]],
    ) -> None:
        """Write ``dataAccess`` (an object keyed by profile name, ``default`` first) and, from
        ODPS 4.2, ``contract``, which names the data contract of each profile."""
        exposes = contract.get("exposes") or []
        profiles = self._data_access_profiles(exposes)
        _leave_out_outputs(exposes, profiles, left_out)
        data_access = {key: item for key, _expose, item in profiles}
        if data_access:
            product["dataAccess"] = data_access
        if self._writes("4.2"):
            contracts = self._contract_profiles(contract, profiles)
            if contracts:
                product["contract"] = contracts

    def _data_access_profiles(
        self, exposes: List[Mapping[str, Any]]
    ) -> List[Tuple[str, Mapping[str, Any], Dict[str, Any]]]:
        """The data access profiles of ``exposes``: each profile's name, the expose it comes
        from and its ``DataAccessItem``.

        The first expose is ``default`` (ODPS 4.2 requires that key, 4.1 takes any); each
        further expose is keyed by its id, made unique. A key whose value is empty is left out,
        and so is an ``accessURL`` that is not a URI (a local path). ODPS 4.2 requires an
        ``outputPortType`` on every item, so an expose whose location says none of file, SQL or
        API has no profile there: the contract does not say what to write.
        """
        v4_2 = self._writes("4.2")
        profiles: List[Tuple[str, Mapping[str, Any], Dict[str, Any]]] = []
        taken: set = set()
        for index, expose in enumerate(exposes or []):
            built = self._data_access_item(expose, v4_2)
            if built is None:
                continue
            expose_id, item = built
            named = expose_id if expose_id and _names_a_profile(expose_id) else None
            key = "default" if not profiles else (named or f"port{index + 1}")
            profiles.append((_unique_key(key, taken), expose, item))
        return profiles

    def _data_access_item(
        self, expose: Any, v4_2: bool
    ) -> Optional[Tuple[Optional[str], Dict[str, Any]]]:
        """The ``DataAccessItem`` of one expose and the id it is named by, or ``None`` when the
        expose has no profile: it is not a mapping, states no binding, or (ODPS 4.2) says none of
        file, SQL or API."""
        if not isinstance(expose, dict):
            return None
        binding = get_expose_binding(expose)
        if not binding:
            return None
        location = get_expose_location(expose)
        expose_id = _expose_key(expose)
        if expose_id is not None and sanitize(expose_id) != expose_id:
            expose_id = None  # an id the checks would change is named by position

        port_type = self._output_port_type(binding, location)
        if v4_2 and port_type is None:
            return None
        # ODPS requires neither a name nor a description, so none is made up.
        described = _description_text(expose.get("description"))
        item: Dict[str, Any] = {
            "name": {"en": expose_id} if expose_id else None,
            "description": {"en": described} if described else None,
            "outputPortType": port_type,
            "format": _map_lf_format(binding.get("format") or expose.get("format"), v4_2),
            "accessURL": self._access_url(binding, location),
        }
        if v4_2:
            item["compression"] = _compression_of(binding)
        written = {k: v for k, v in item.items() if _present(v)}
        return (expose_id, written) if written else None

    def _contract_profiles(
        self,
        contract: Mapping[str, Any],
        profiles: List[Tuple[str, Mapping[str, Any], Dict[str, Any]]],
    ) -> Dict[str, Dict[str, Any]]:
        """``product.contract`` of an ODPS 4.2 document: for each data access profile the ODCS
        data contract of its expose, named by the id the ODCS export gives it. Each item points
        at its profile by ``contract.$ref``.

        ODPS 4.2 requires the ``default`` profile, so an expose with no contract id (the
        contract names none to derive it from) leaves the whole block out.
        """
        ids: Dict[str, str] = {}
        for key, expose, _item in profiles:
            contract_id = expose_contract_id(contract, expose)
            if contract_id:
                ids[key] = contract_id
        if "default" not in ids:
            return {}
        by_key = {key: item for key, _expose, item in profiles}
        for key in ids:
            by_key[key]["contract"] = {"$ref": f"#/product/contract/{_json_pointer_part(key)}"}
        return {
            key: {"id": value, "type": "ODCS", "contractVersion": self.odcs_contract_version}
            for key, value in ids.items()
        }

    @staticmethod
    def _location_fields(location: Any) -> Dict[str, Any]:
        return dict(location) if isinstance(location, Mapping) else {}

    def _output_port_type(self, binding: Mapping[str, Any], location: Any) -> Optional[str]:
        """``outputPortType``: what the format says (:data:`_PORT_TYPE_BY_FORMAT`), else the
        kind of location: file, SQL or API.

        ``None`` when neither says one.
        """
        platform = str(binding.get("platform") or "").lower()
        fmt = str(binding.get("format") or "").lower()
        if fmt in _PORT_TYPE_BY_FORMAT:
            return _PORT_TYPE_BY_FORMAT[fmt]
        fields = self._location_fields(location)
        text = location.strip().lower() if isinstance(location, str) else ""
        text = text or str(fields.get("url") or "").lower()

        has_file = bool(fields.get("bucket") or fields.get("path") or fields.get("prefix"))
        if platform in _API_PLATFORMS or fmt in _API_PLATFORMS:
            return "API"
        if text.startswith(("http://", "https://")):
            return "file" if fmt in _FILE_FORMATS else "API"
        if platform in _SQL_PLATFORMS or fmt.endswith("_table"):
            return "SQL"
        if fields.get("table") and not has_file:
            return "SQL"
        if has_file or platform in _FILE_PLATFORMS or text:
            return "file"
        if any(fields.get(k) for k in ("stream", "topic", "queue", "endpoint")):
            # A stream or topic is read through its service's API.
            return "API"
        return None

    def _access_url(self, binding: Mapping[str, Any], location: Any) -> Optional[str]:
        """The location as a URI, or ``None``.

        Only a location that is an absolute ``scheme://`` URI (``s3://``,
        ``gs://``, ``bigquery://``, ``https://`` ...) is written, and only as
        scheme, host, port and path (:func:`safe_url`). A relative or local
        path, or ``file:``, is not an access URL.
        """
        platform = str(binding.get("platform") or "").lower()
        candidates: List[str] = []
        if isinstance(location, str):
            candidates.append(location.strip())
        else:
            fields = self._location_fields(location)
            for name in ("baseUrl", "url", "path"):
                if isinstance(fields.get(name), str):
                    candidates.append(fields[name].strip())
            bucket = fields.get("bucket")
            if isinstance(bucket, str) and bucket:
                scheme = {"aws": "s3", "s3": "s3", "gcp": "gs", "gcs": "gs"}.get(platform)
                if scheme:
                    path = str(fields.get("path") or fields.get("prefix") or "").lstrip("/")
                    candidates.append(
                        f"{scheme}://{bucket}/{path}" if path else f"{scheme}://{bucket}"
                    )
            if all(
                isinstance(fields.get(k), str) and fields[k]
                for k in ("project", "dataset", "table")
            ):
                if platform in ("bigquery", "gcp"):
                    candidates.append(
                        f"bigquery://{fields['project']}.{fields['dataset']}.{fields['table']}"
                    )

        for candidate in candidates:
            safe = safe_url(candidate)
            if safe:
                return safe
        return None

    def _extract_data_holder_info(
        self, owner: Mapping[str, Any], lang: str = "en"
    ) -> Dict[str, Dict[str, Any]]:
        """DataHolder as ODPS v4.1 writes it: per language, ``legalName`` required.

        ``legalName`` is "the official name of the organization", which only an owner that
        names its ``organization`` (or ``org``) gives; FLUID's owner names a team, which is
        not one. Only non-empty fields are written, and the whole block is left out
        (``{}``) when there is no legal name to give.
        """
        owner = self._coerce_owner(owner)

        def text(*names: str) -> Optional[str]:
            for name in names:
                value = owner.get(name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return None

        legal_name = text("organization", "org")
        if not legal_name:
            return {}
        holder = {
            "legalName": legal_name,
            "contactName": text("name"),
            "email": text("email"),
            "description": text("description"),
        }
        # A value that fails its schema format is left out, not written.
        if holder["email"] and not conforms(holder["email"], "email"):
            holder["email"] = None
        return {lang: {k: v for k, v in holder.items() if _present(v)}}

    def _extract_data_quality_info(
        self, contract: Mapping[str, Any], left_out: List[Dict[str, str]]
    ) -> Optional[Dict[str, Any]]:
        """Data quality: ``declarative`` is an object of named ``DQDefinition``, one for each
        output with a rule that states a target (:func:`~.statements.quality_targets`)."""
        declarative = quality_targets(self._outputs(contract), left_out, _is_written)
        return {"declarative": declarative} if declarative else None

    # ---------------- Utility Methods ----------------

    def _validate_opds_artifact(self, artifact: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate OPDS artifact against requirements.

        Uses full JSON schema validation if available, falls back to basic validation.
        """
        if VALIDATOR_AVAILABLE and self.validate_output:
            try:
                # Use comprehensive validator with full JSON schema
                result = validate_opds_structure(
                    artifact,
                    version=self.opds_version,
                    use_full_schema=True,
                )
                return result
            except Exception as e:
                self.logger.warning("full_validation_failed_using_basic", extra={"error": str(e)})
                # Fall through to basic validation

        # Basic validation (fallback or when validator not available)
        errors = []
        warnings = []

        # Required fields
        required_fields = ["dataProductId", "dataProductName", "dataProductOwner"]
        for field in required_fields:
            if not artifact.get(field):
                errors.append(f"Missing required field: {field}")

        # Validate owner structure
        owner = artifact.get("dataProductOwner", {})
        if owner and not (owner.get("name") or owner.get("email")):
            warnings.append("Owner should have either name or email")

        # Validate output ports
        output_ports = artifact.get("outputPorts", [])
        for i, port in enumerate(output_ports):
            if not port.get("id"):
                errors.append(f"Output port {i} missing id")

        # Check for schema reference
        if "$schema" not in artifact and "schema" not in artifact:
            warnings.append("Schema reference ($schema) recommended for validation")

        return {
            "valid": len(errors) == 0,
            "errors": errors if errors else None,
            "warnings": warnings if warnings else None,
            "validation_type": "basic",
        }

    def _build_opds_payload(
        self,
        artifacts: List[Dict[str, Any]],
        errors: List[Dict[str, Any]],
        validation: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build final OPDS payload with metadata.

        ``validation`` is ``{"valid": bool, "errors": [...]}`` from checking each
        document against the vendored ODPS v4.1 schema; it is left out when
        validation is turned off, so a caller can tell "not checked" from "valid".
        """
        payload = {
            "opds_version": "1.0",
            # ``generator`` identifies the emitter on the wire. Canonical
            # spelling is ``fluid-forge-odps-provider`` (ODPS, matching the
            # spec acronym). Pre-2026-05 emitted the letter-swap
            # ``fluid-forge-opds-provider``; downstream consumers that key
            # on this string should accept both spellings.
            "generator": "fluid-forge-odps-provider",
            "generated_at": _now_iso(),
            "target_platform": self.target_platform,
            "count": len(artifacts),
        }

        # Add artifacts
        if len(artifacts) == 1:
            payload["artifacts"] = artifacts[0]
        else:
            payload["artifacts"] = artifacts

        # Add processing errors if any
        if errors:
            payload["processing_errors"] = errors
            payload["status"] = "partial_success"
        else:
            payload["status"] = "success"

        if validation is not None:
            payload["validation"] = validation

        # Add configuration metadata
        payload["export_config"] = {
            "include_build_info": self.include_build_info,
            "include_execution_details": self.include_execution_details,
            "validation_enabled": self.validate_output,
        }

        return payload

    def _write_opds_file(self, payload: Dict[str, Any], output_path: Path) -> Dict[str, Any]:
        """Write OPDS payload to file."""
        try:
            from fluid_build.util.own_files import write_text

            # Where it is named, its folders made, never through a link (``util/own_files``).
            write_text(output_path, json.dumps(payload, indent=2, ensure_ascii=False))

            file_size = output_path.stat().st_size

            self.logger.debug(
                "OPDS export completed",
                extra={
                    "output_path": str(output_path),
                    "file_size_bytes": file_size,
                    "artifact_count": payload.get("count", 0),
                    "status": payload.get("status", "unknown"),
                },
            )

            return {
                "status": "success",
                "path": str(output_path),
                "bytes": file_size,
                "artifacts_exported": payload.get("count", 0),
                "export_timestamp": payload.get("generated_at"),
            }

        except Exception as e:
            error_msg = f"Failed to write OPDS file to {output_path}: {e}"
            self.logger.error(error_msg)
            raise ProviderError(error_msg) from e
