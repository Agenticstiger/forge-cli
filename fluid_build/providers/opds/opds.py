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
from typing import Any, Dict, List, Optional, Union
from urllib.parse import unquote

from fluid_build.providers.base import ApplyResult, BaseProvider, ProviderError

# The FLUID rule type -> ODPS data-quality dimension table lives with the ODCS
# quality mapper: both standards name the same dimensions, so one table serves.
from fluid_build.providers.odcs.mappers.quality import _DQ_LIBRARY_METRICS
from fluid_build.util.contract import (
    consumes_to_canonical_ports,
    get_contract_version,
    get_expose_binding,
    get_expose_contract,
    get_expose_id,
    get_expose_kind,
    get_expose_location,
)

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


def _now_date() -> str:
    """Generate date string (YYYY-MM-DD) in UTC for ODPS v4.1 compliance."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _to_date(value: Any) -> str:
    """Truncate an ISO datetime or date string to date-only (YYYY-MM-DD). A YAML
    date or datetime (``created_at: 2024-01-01`` loads as one) is read as it is."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and len(value) >= 10:
        return value[:10]
    return value if isinstance(value, str) and value else _now_date()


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

# FLUID status vocabulary → LF status enum. Anything unmapped lands on
# ``_LF_DEFAULT_STATUS`` (``production`` — the LF v4.1 default for shipped
# products) rather than carrying an out-of-enum value through to the
# emitted doc.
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
_LF_DEFAULT_STATUS = "production"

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
# Parquet, Avro, ORC, Delta, Iceberg and SQL have no ODPS ``format`` value, so
# the data access item leaves ``format`` out for them. Writing JSON for a
# Parquet file would be false.


def _map_lf_status(value: Optional[str]) -> str:
    """Map a free-form FLUID status to the LF v4.1 status enum."""
    if not value:
        return _LF_DEFAULT_STATUS
    return _LF_STATUS_MAP.get(str(value).strip().lower(), _LF_DEFAULT_STATUS)


def _map_lf_format(value: Optional[str]) -> Optional[str]:
    """Map a FLUID/binding format to the ODPS v4.1 ``format`` enum, or ``None``
    when the enum has no value for it."""
    if not value:
        return None
    key = str(value).strip().lower()
    # Honour values already inside the enum (case-insensitive).
    for canonical in _LF_FORMAT_ENUM:
        if canonical.lower() == key:
            return canonical
    return _LF_FORMAT_MAP.get(key)


# ODPS v4.1 data-quality dimensions (``$defs.DQDimension.dimension``).
_ODPS_DQ_DIMENSIONS = (
    "accuracy",
    "completeness",
    "conformity",
    "consistency",
    "coverage",
    "timeliness",
    "validity",
    "uniqueness",
)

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

#: A key names a secret when one of its words is one of these, a word holds one of
#: ``_SECRET_IN_WORD``, or two or three of its words are a sequence below. ``key`` alone (a
#: stream's message key, an object key), ``author`` and ``authentication`` do not.
_SECRET_IN_WORD = ("password", "passwd", "passphrase", "secret", "credential")
_SECRET_WORDS = frozenset(
    {
        "pwd", "pw", "pass", "token", "apikey", "accesskey", "privatekey", "sas", "auth",
        "authorization", "bearer", "cookie", "jwt", "sig", "signature", "dsn", "keyfile",
        "sharedaccesssignature", "connectionstring", "connstr",
    }
)  # fmt: skip
_SECRET_SEQUENCES = frozenset(
    {
        ("api", "key"), ("access", "key"), ("private", "key"), ("account", "key"),
        ("master", "key"), ("storage", "key"), ("ssh", "key"), ("signing", "key"),
        ("hmac", "key"), ("encryption", "key"), ("routing", "key"), ("integration", "key"),
        ("shared", "access", "key"), ("shared", "access", "signature"),
        ("connection", "string"), ("conn", "str"), ("service", "account", "json"),
        ("service", "account", "key"), ("key", "file"),
    }
)  # fmt: skip
#: A key whose last word is one of these names where a secret lives (``secretRefs``,
#: ``password_env``, ``secretArn``), not the secret itself: it stays when its value is
#: a reference, and goes when its value is a literal.
_REFERENCE_WORDS = frozenset({"ref", "refs", "name", "names", "env", "arn", "id", "ids", "manager"})
#: A value that only points at an environment variable is not a secret either.
_ENV_PLACEHOLDER = re.compile(
    r"\s*(?:\{\{\s*env\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})\s*"
)
_ENV_VAR_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_K8S_NAME = re.compile(r"[a-z0-9][-a-z0-9.]*[a-z0-9]")
_URI_REFERENCE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s@]*")
_FIELD_SELECTOR = re.compile(r"[A-Za-z0-9_.\-]+")
_FILE_REFERENCE = re.compile(r"file://[^\s?#;@]*")


def _key_words(name: str) -> List[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return [w for w in re.split(r"[^a-z0-9]+", spaced.lower()) if w]


def _words_name_a_secret(words: List[str]) -> bool:
    if any(part in w for w in words for part in _SECRET_IN_WORD):
        return True
    if any(w in _SECRET_WORDS for w in words):
        return True
    return any(
        tuple(words[i : i + n]) in _SECRET_SEQUENCES
        for n in (2, 3)
        for i in range(len(words) - n + 1)
    )


def is_secret_key(name: str) -> bool:
    """True when the dict key ``name`` names a secret value."""
    words = _key_words(name)
    return bool(words) and words[-1] not in _REFERENCE_WORDS and _words_name_a_secret(words)


def is_secret_reference_key(name: str) -> bool:
    """True when ``name`` names where a secret lives (``secretRef``, ``password_env``)."""
    words = _key_words(name)
    return len(words) > 1 and words[-1] in _REFERENCE_WORDS and _words_name_a_secret(words[:-1])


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
    secret (``sv=1&sig=...``): the redactor knows only a long ``sig=`` value."""
    return " " not in text and any(is_secret_key(n) for n in _QUERY_PAIR.findall(text))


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
_LABEL_KEYS = ("name", "key", "parametername", "parameterkey", "optionname", "variable", "label")
_VALUE_KEYS = ("value", "val", "default", "parametervalue")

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
    credential (``curl -u user:secret``)."""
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


def _lowered(mapping: Mapping[Any, Any]) -> Dict[str, Any]:
    return {k.lower(): v for k, v in mapping.items() if isinstance(k, str)}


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
        lowered = _lowered(value)
        label = next((lowered[k] for k in _LABEL_KEYS if isinstance(lowered.get(k), str)), None)
        paired = next((lowered[k] for k in _VALUE_KEYS if k in lowered), None)
        if label is not None and any(k in lowered for k in _VALUE_KEYS) and is_secret_key(label):
            if not (isinstance(paired, str) and _ENV_PLACEHOLDER.fullmatch(paired)):
                return _left_out(path, "a name and value pair")
        out: Dict[Any, Any] = {}
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if isinstance(key, str):
                # A key is a string too: one the checks would change is left out.
                if _scrub_text(key) != key or _text_is_a_secret(key):
                    _left_out(here, "a key")
                    continue
                if is_secret_key(key):
                    if not (isinstance(item, str) and _ENV_PLACEHOLDER.fullmatch(item)):
                        _left_out(here, "a secret key")
                        continue
                elif is_secret_reference_key(key):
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


def _is_whole(text: str) -> bool:
    """True when ``text`` reads as a whole number (``"100"``, ``"99.0"``)."""
    try:
        return float(text) == int(float(text))
    except (ValueError, OverflowError):
        return False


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
    ODPS v4.1 (Open Data Product Specification) exporter — LF / ODPI.

    This provider converts FLUID contracts into ODPS v4.1 (LF/ODPI) JSON
    format, enabling integration with data catalogs, governance platforms,
    and ecosystem tools that support the ODPS standard.

    NOTE: Despite the class name, ``self.name`` returns ``"opds"`` for
    historical reasons — the provider registry (entry-point ``odps`` in
    pyproject.toml) accepts both spellings via the heuristic at
    ``bootstrap.py``. Renaming the ``.name`` property would shift catalog
    metadata keys, so the legacy string is preserved.

    Features:
    - Full ODPS v4.1 compliance
    - Rich metadata extraction from FLUID contracts
    - Support for batch processing of multiple contracts
    - Comprehensive governance and lineage information
    - SLA and quality metrics extraction
    - Extensible metadata preservation under x-fluid namespace
    """

    def __init__(self):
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
        self.opds_version = _env_legacy_opds("ODPS_VERSION", "OPDS_VERSION", "4.1")
        self.opds_spec_url = "https://github.com/Open-Data-Product-Initiative/v4.1"
        self.opds_schema_url = (
            "https://github.com/Open-Data-Product-Initiative/v4.1/blob/main/source/schema/odps.json"
        )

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
        validation_errors: List[str] = []
        validated = False

        for i, contract in enumerate(contracts):
            try:
                opds_artifact = self._contract_to_opds(contract)

                # Validate if enabled
                if self.validate_output:
                    validated = True
                    validation_result = self._validate_opds_artifact(opds_artifact)
                    if not validation_result["valid"]:
                        # No contract text in the log: the errors are in the payload.
                        self.logger.warning("ODPS v4.1 validation failed")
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
                "ODPS v4.1 export produced no document — "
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

        # Handle output
        if out and out != "-":
            return self._write_opds_file(payload, Path(out))
        else:
            return payload

    # ---------------- FLUID → OPDS Conversion ----------------

    def _contract_to_opds(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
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
            "version": self.opds_version,  # OPDS version
            # Product section with language-specific details (OPDS v4.1 structure)
            "product": {
                "details": {
                    lang_code: {
                        "name": contract.get("name", contract_id),
                        "productID": contract_id,
                        "visibility": metadata.get("visibility", "private"),
                        # Map FLUID status to the LF v4.1 enum so the
                        # emitted doc validates against odps-schema-v4.1.json.
                        "status": _map_lf_status(metadata.get("status", "draft")),
                        "type": self._map_fluid_kind_to_opds_type(
                            contract.get("kind", "DataProduct")
                        ),
                        "created": _date_or_none(
                            _to_date(_safe_get(metadata, "created_at", default=_now_date()))
                        ),
                        "updated": _date_or_none(
                            _to_date(_safe_get(metadata, "updated_at", default=_now_date()))
                        ),
                        "description": _description_text(contract.get("description", "")),
                        "valueProposition": metadata.get("value_proposition", ""),
                        "productVersion": self._extract_version_info(contract),
                        "categories": metadata.get("categories", []),
                        "tags": metadata.get("tags", []),
                    }
                },
            },
        }

        # A date left out for failing its format is not written as null.
        for details in opds_artifact["product"]["details"].values():
            for field in ("created", "updated"):
                if details.get(field) is None:
                    details.pop(field, None)

        # Data access: an object keyed by profile name (``default`` first).
        data_access = self._extract_data_access_methods(contract.get("exposes", []))
        if data_access:
            opds_artifact["product"]["dataAccess"] = data_access

        # Add optional OPDS sections
        sla_info = self._extract_sla_info(contract)
        if sla_info:
            opds_artifact["product"]["SLA"] = sla_info

        dq_info = self._extract_data_quality_info(contract)
        if dq_info:
            opds_artifact["product"]["dataQuality"] = dq_info

        # Add DataHolder information if available
        owner_info = metadata.get("owner", {})
        if owner_info:
            data_holder = self._extract_data_holder_info(owner_info, lang_code)
            if data_holder:
                opds_artifact["product"]["dataHolder"] = data_holder

        # Legacy flat fields and FLUID extensions live under product
        # to avoid root-level additionalProperties violation (OPDS v4.1
        # only allows schema, version, product at root).
        opds_artifact["product"]["_legacy"] = {
            "dataProductId": contract_id,
            "dataProductName": contract.get("name", contract_id),
            "dataProductDescription": contract.get("description", ""),
            "dataProductOwner": self._extract_owner_info(metadata.get("owner", {})),
            "dataProductType": contract.get("kind", "DataProduct"),
            "domain": contract.get("domain"),
            "tags": metadata.get("tags", []),
            "layer": metadata.get("layer"),
            "status": metadata.get("status", "Draft"),
            "outputPorts": self._extract_output_ports(contract.get("exposes", [])),
            "inputPorts": self._extract_input_ports(contract),
        }

        # Preserve FLUID-specific metadata under product namespace
        opds_artifact["product"]["x-fluid"] = self._extract_fluid_extensions(contract)
        # The ODPS description is a string, so a FLUID description object
        # ({purpose, usage, limitations}) is written as its purpose above; the
        # whole object stays here so usage and limitations are not lost.
        if isinstance(contract.get("description"), Mapping):
            opds_artifact["product"]["x-fluid"]["description"] = dict(contract["description"])

        # Every string of the product is written as a URL reduced to scheme, host, port
        # and path, and is left out where it is a secret (see :func:`sanitize`). A
        # required field it takes out makes the document fail validation, which the
        # export reports.
        opds_artifact["product"] = sanitize(opds_artifact["product"])

        # Remove None values for cleaner output
        return {k: v for k, v in opds_artifact.items() if v is not None}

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

    def _extract_owner_info(self, owner: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract and format owner information."""
        owner = self._coerce_owner(owner)
        return {
            "name": owner.get("team", owner.get("name")),
            "email": owner.get("email"),
            "contact": owner.get("contact"),
            "organization": owner.get("organization", owner.get("org")),
        }

    def _extract_output_ports(self, exposes: List[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """Extract output port information from exposes section."""
        ports = []

        for expose in exposes:
            if not isinstance(expose, dict):
                continue
            # Use canonical 0.7.x field accessors
            expose_id = get_expose_id(expose)
            expose_kind = get_expose_kind(expose)
            binding = get_expose_binding(expose)
            location = get_expose_location(expose)

            # Get schema from contract section or direct schema field
            contract_section = get_expose_contract(expose)
            if contract_section and "schema" in contract_section:
                schema = contract_section["schema"]
            else:
                schema = expose.get("schema", [])

            # Handle v0.7.x format where schema is {"fields": [...]}
            if isinstance(schema, dict) and "fields" in schema:
                schema = schema["fields"]

            port = {
                "id": expose_id,
                "name": expose.get("name", expose_id),
                "description": expose.get("description", ""),
                "type": expose_kind,
                "format": binding.get("format") if binding else None,
                "location": location if location else {},
                "schema": self._extract_schema_info(schema),
            }

            # Add quality information if available from contract.dq
            if contract_section and "dq" in contract_section:
                port["quality"] = self._extract_quality_info(contract_section["dq"])
            elif "quality" in expose:
                port["quality"] = self._extract_quality_info(expose["quality"])

            ports.append(port)

        return ports

    def _extract_input_ports(self, contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """Extract input port information from the contract's ``consumes[]``.

        Delegates to the shared :func:`consumes_to_canonical_ports` helper so
        that the 0.7.x field adapters live in exactly one place. The
        output shape here is the OPDS v4.1 legacy ``inputPort`` dict, which
        differs from the ODPS-Bitol shape emitted by ``OdpsStandardProvider``.
        """
        canonical = consumes_to_canonical_ports(contract, logger=self.logger)

        ports: List[Dict[str, Any]] = []
        for entry in canonical:
            port: Dict[str, Any] = {
                "id": entry["id"],
                "name": entry["name"] or entry["id"],
                "description": entry["description"],
                "reference": entry["reference"],
                "kind": entry["kind"] or "data",
                "required": bool(entry["required"]) if entry["required"] is not None else True,
            }
            if entry["constraints"] is not None:
                port["constraints"] = entry["constraints"]
            ports.append(port)

        return ports

    def _extract_schema_info(self, schema: List[Mapping[str, Any]]) -> Dict[str, Any]:
        """Extract and format schema information."""
        if not schema:
            return {"fields": []}

        fields = []
        for field in schema:
            # Handle 0.7.x (required field)
            if "required" in field:
                nullable = not field["required"]
            elif "nullable" in field:
                nullable = field["nullable"]
            else:
                nullable = True

            field_info = {
                "name": field.get("name"),
                "type": field.get("type"),
                "nullable": nullable,
                "description": field.get("description", ""),
            }

            # Add constraints if available
            if "constraints" in field:
                field_info["constraints"] = field["constraints"]

            # Add format information if available
            if "format" in field:
                field_info["format"] = field["format"]

            fields.append(field_info)

        return {
            "fields": fields,
            "format": "json-schema",  # Default format
        }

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

    def _extract_sla_info(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract SLA and quality information."""
        sla = {}

        # Check v0.7.x qos at expose level (most specific)
        exposes = contract.get("exposes", [])
        if exposes and len(exposes) > 0:
            first_expose = exposes[0]
            if "qos" in first_expose:
                qos = first_expose["qos"]
                if "availability" in qos:
                    sla["availability"] = {
                        "target": qos["availability"],
                        "measurementWindow": "monthly",
                    }
                if "freshnessSLO" in qos:
                    sla["freshness"] = {"slo": qos["freshnessSLO"], "format": "ISO8601"}

        # Extract from builds array (v0.7.x) or build object (legacy, dropped)
        builds = contract.get("builds", [])
        if builds and len(builds) > 0:
            build = builds[0]
        else:
            build = contract.get("build", {})

        if build:
            execution = build.get("execution", {})
            if "trigger" in execution:
                trigger = execution["trigger"]
                if trigger.get("type") == "schedule":
                    sla["freshness"] = sla.get("freshness", {})
                    sla["freshness"]["schedule"] = trigger.get("cron")
                    sla["freshness"]["maxAgeHours"] = self._cron_to_max_age_hours(
                        trigger.get("cron")
                    )

            if "sla" in execution:
                sla.update(execution["sla"])

        # Extract from metadata
        metadata = contract.get("metadata", {})
        if "sla" in metadata:
            sla.update(metadata["sla"])

        # Only what the contract declares is written. No availability is
        # invented; with nothing declared the caller leaves ``SLA`` out.
        if not sla:
            return {}

        # ODPS v4.1: ``declarative`` is an object of named SlaDefinition, each
        # with a ``dimensions`` array.
        dimensions = self._sla_dimensions(sla)
        if dimensions:
            sla["declarative"] = {"default": {"dimensions": dimensions}}

        return sla

    @staticmethod
    def _sla_dimensions(sla: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """``SLADimension`` entries for the availability and the schedule."""
        dimensions: List[Dict[str, Any]] = []
        availability = sla.get("availability")
        target = availability.get("target") if isinstance(availability, Mapping) else None
        if isinstance(target, (int, float)) and not isinstance(target, bool):
            target = str(target)
        if isinstance(target, str) and target.strip():
            objective = target.strip().rstrip("%").strip()
            dimensions.append(
                {
                    "dimension": "uptime",
                    "objective": int(float(objective)) if _is_whole(objective) else objective,
                    "unit": "percent",
                }
            )
        freshness = sla.get("freshness")
        max_age = freshness.get("maxAgeHours") if isinstance(freshness, Mapping) else None
        if isinstance(max_age, int) and not isinstance(max_age, bool):
            dimensions.append(
                {"dimension": "updateFrequency", "objective": max_age, "unit": "hours"}
            )
        return dimensions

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

    def _extract_version_info(self, contract: Mapping[str, Any]) -> str:
        """Extract version information from contract."""
        # The contract's own version first, then the one its id carries.
        version = get_contract_version(contract) or self._extract_version_from_id(
            contract.get("id", "")
        )
        return version or "1.0.0"

    def _extract_version_from_id(self, contract_id: str) -> Optional[str]:
        """Extract version from contract ID if it follows versioning patterns."""
        import re

        # Look for patterns like _v1, _v2.1, etc.
        match = re.search(r"_v(\d+(?:\.\d+)*)", contract_id)
        return match.group(1) if match else None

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

    def _extract_quality_info(self, quality: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract data quality information."""
        return {
            "rules": quality.get("rules", []),
            "metrics": quality.get("metrics", {}),
            "monitoring": quality.get("monitoring", {}),
        }

    def _extract_fluid_extensions(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """Extract FLUID-specific extensions for preservation."""
        extensions = {
            "fluidVersion": contract.get("fluidVersion"),
            "originalId": contract.get("id"),
        }

        # Preserve builds[] section (v0.7.x canonical)
        if "builds" in contract:
            extensions["builds"] = contract["builds"]
        elif "build" in contract:
            extensions["build"] = contract["build"]

        # Preserve validation rules
        if "validation" in contract:
            extensions["validation"] = contract["validation"]

        # Preserve any custom fields not covered by OPDS
        custom_fields = {}
        opds_standard_fields = {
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

        for key, value in contract.items():
            if key not in opds_standard_fields:
                custom_fields[key] = value

        if custom_fields:
            extensions["customFields"] = custom_fields

        return {k: v for k, v in extensions.items() if v is not None}

    def _map_fluid_kind_to_opds_type(self, kind: str) -> str:
        """
        Map FLUID contract kind to OPDS product type.

        OPDS v4.1 types: raw data, derived data, dataset, reports, analytic view,
        3D visualisation, algorithm, decision support, automated decision-making,
        data-enhanced product, data-driven service, data-enabled performance, bi-directional
        """
        kind_lower = kind.lower()

        type_mapping = {
            "dataproduct": "dataset",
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

        return type_mapping.get(kind_lower, "dataset")

    def _extract_data_access_methods(
        self, exposes: List[Mapping[str, Any]]
    ) -> Dict[str, Dict[str, Any]]:
        """Data access items from exposes, as ODPS v4.1 writes them: an object
        keyed by profile name whose values are ``DataAccessItem``.

        The first expose is ``default`` (ODPS 4.2 requires that key, 4.1 takes
        any); each further expose is keyed by its id, made unique. A key whose
        value is empty is left out, and so is an ``accessURL`` that is not a
        URI: a local path stays in ``_legacy``.
        """
        access: Dict[str, Dict[str, Any]] = {}

        for index, expose in enumerate(exposes or []):
            if not isinstance(expose, dict):
                continue
            binding = get_expose_binding(expose)
            if not binding:
                continue
            location = get_expose_location(expose)
            expose_id = _expose_key(expose)
            if expose_id is not None and sanitize(expose_id) != expose_id:
                expose_id = None  # an id the checks would change is named by position

            item: Dict[str, Any] = {
                "name": {"en": expose_id or "data_access"},
                "description": {
                    "en": _description_text(expose.get("description")) or "Data access endpoint"
                },
                "outputPortType": self._output_port_type(binding, location),
                "format": _map_lf_format(binding.get("format") or expose.get("format")),
                "accessURL": self._access_url(binding, location),
            }
            item = {k: v for k, v in item.items() if _present(v)}

            key = "default" if not access else (expose_id or f"port{index + 1}")
            unique, n = key, 2
            while unique in access:
                unique, n = f"{key}-{n}", n + 1
            access[unique] = item

        return access

    @staticmethod
    def _location_fields(location: Any) -> Dict[str, Any]:
        return dict(location) if isinstance(location, Mapping) else {}

    def _output_port_type(self, binding: Mapping[str, Any], location: Any) -> Optional[str]:
        """``outputPortType`` from the kind of location: file, SQL or API.

        ``None`` when the location says none of the three.
        """
        platform = str(binding.get("platform") or "").lower()
        fmt = str(binding.get("format") or "").lower()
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
            for name in ("url", "path"):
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

        Only non-empty fields are written, and the whole block is left out
        (``{}``) when there is no legal name to give.
        """
        owner = self._coerce_owner(owner)

        def text(*names: str) -> Optional[str]:
            for name in names:
                value = owner.get(name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return None

        legal_name = text("organization", "org", "team", "name")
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

    def _extract_data_quality_info(self, contract: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Data quality for ODPS v4.1: ``declarative`` is an object of named
        ``DQDefinition``, each with a ``dimensions`` array.

        The dimension comes from the FLUID rule type through the table the ODCS
        mapper uses (completeness, uniqueness, valid_values -> conformity); a
        type that already is an ODPS dimension maps to itself. Any other type
        has no ODPS dimension and is left out: none is invented.
        """
        exposes = contract.get("exposes", [])
        if not exposes:
            return None

        dq_dimensions = []
        left_out = 0

        for expose in exposes:
            if not isinstance(expose, dict):
                continue
            contract_section = get_expose_contract(expose)
            if contract_section:
                dq_rules = _safe_get(contract_section, "dq", "rules", default=[])
                if not dq_rules:
                    dq_rules = _safe_get(contract_section, "quality", "rules", default=[])

                for rule in dq_rules:
                    if not isinstance(rule, Mapping):
                        continue
                    rule_type = str(rule.get("type", "validity")).lower()
                    if rule_type in _DQ_LIBRARY_METRICS:
                        dimension = _DQ_LIBRARY_METRICS[rule_type][1]
                    elif rule_type in _ODPS_DQ_DIMENSIONS:
                        dimension = rule_type
                    else:
                        left_out += 1
                        continue
                    dq_dimensions.append(
                        {
                            "dimension": dimension,
                            "objective": self._dq_objective(rule.get("threshold")),
                            "unit": "percentage",
                            "description": rule.get("description") or f"{rule_type} check",
                        }
                    )

        if left_out:
            self.logger.debug(
                "%d dq rule(s) have no ODPS v4.1 dimension and are left out", left_out
            )
        if dq_dimensions:
            return {"declarative": {"default": {"dimensions": dq_dimensions}}}

        return None

    @staticmethod
    def _dq_objective(threshold: Any) -> int:
        """``objective`` is an integer percentage; a share from 0 to 1 is scaled."""
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            return 100
        if 0 <= threshold <= 1:
            return round(threshold * 100)
        if 1 < threshold <= 100:
            return round(threshold)
        return 100

    # ---------------- Utility Methods ----------------

    def _cron_to_max_age_hours(self, cron_expr: Optional[str]) -> int:
        """Convert cron expression to maximum age hours estimate."""
        if not cron_expr:
            return 24

        # Simple heuristic: daily schedule = 24 hours, hourly = 1 hour, etc.
        parts = cron_expr.split()
        if len(parts) >= 5:
            minute, hour, day, month, weekday = parts[:5]

            # Daily at specific time
            if day == "*" and month == "*" and weekday == "*":
                return 24
            # Weekly
            elif weekday != "*":
                return 168  # 7 days
            # Monthly
            elif day != "*":
                return 744  # ~31 days

        return 24  # Default to daily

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
            # Ensure output directory exists
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # Write JSON with pretty formatting
            with output_path.open("w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)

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
