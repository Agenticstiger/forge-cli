# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/snowflake/util/logging.py
"""
Logging utilities for Snowflake provider.

Provides structured logging with comprehensive secret redaction and
consistent event formatting. Enhanced to match GCP provider standards.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

from fluid_build.observability.secret_redactor import (
    _redact_secret_text,
    apply_layer_patterns,
    is_password_entry,
    is_sensitive_key_name,
    json_member_pattern,
    redact_through_terminal_readings,
)

# The ``value`` group of the two bare-assignment patterns below: an optional quoted string up to
# its closing quote (escape-aware, at most 2,048 characters, as the JAAS pattern's), then the
# unquoted tail up to the first space, ``;``, ``&`` or ``,``. The tail alone is the long-shipped
# value class. The quoted prefix only ever ADDS to what a match masks, so a quoted value that
# holds a delimiter (a SAS token holds ``&``, and is ~300 characters long) is masked whole instead
# of being cut at the first one. ``apply_layer_patterns`` keeps a closed string's quotes and the
# closing brackets after it, so a masked JSON member stays one.
_ASSIGNED_VALUE = (
    r"(?P<value>(?:\"(?:[^\"\\]|\\.){,2048}\"|'(?:[^'\\]|\\.){,2048}')?[^\s;&,]{,256})"
)

# This logger's own patterns. They run after the shared core (``secret_redactor``'s
# ``_redact_secret_text``), which masks every shape every layer knows (PEM blocks, JWTs, provider
# tokens, webhook URLs, URL userinfo, Oracle logins, connection strings, ``key=value``): each of
# these masks a value only, never the key or the member around it.
SENSITIVE_PATTERNS = [
    # Snowflake, AWS and Azure stage credentials and the other credential keys as JSON members:
    # the whole string whatever its length (a SAS token is ~300 characters and holds ``&``)
    json_member_pattern(
        r"private_key|private_key_id|private_key_path|private_key_passphrase|oauth_token|"
        r"access_token|refresh_token|password|secret|token|credentials|api[_-]?key|"
        r"client_secret|passphrase|databricks_(?:token|client_secret|password)|aws_key_id|"
        r"aws_access_key_id|aws_secret_key|aws_secret_access_key|azure_sas_token"
    ),
    # SASL JAAS config — value embeds the login password/token. The key can be
    # prefixed (e.g. ``iceberg.kafka.sasl.jaas.config``), so match the suffix.
    # Escaped-quote-safe value class so an inner ``\"`` doesn't end the match and
    # show the tail. Both prefix and value are length-bounded.
    re.compile(r'("[^"]{,64}sasl\.jaas\.config":\s*")(?:[^"\\]|\\.){,2048}(")', re.IGNORECASE),
    # Authorization headers: the scheme word stays
    re.compile(r"(Authorization:\s*Bearer\s+)[^\s]+()", re.IGNORECASE),
    re.compile(r"(\bBearer\s+)[A-Za-z0-9._~+/=\-]{8,}()", re.IGNORECASE),
    re.compile(r"(\bAuthorization\s*[:=]\s*['\"]?Basic\s+)[A-Za-z0-9+/=_\-]{4,}()", re.IGNORECASE),
    # Bare key:value / key=value assignments — both separators.
    # Named groups so the key name and separator are kept and only the value is masked
    # (``password=hunter2`` -> ``password=[REDACTED]``). Quantifiers are upper-bounded to
    # prevent catastrophic backtracking.
    re.compile(
        r"(?i)\b(?P<key>(?:[A-Za-z0-9_]{,128}_)?(?:"
        r"api[_-]?key|authorization|secret[_.-]access[_.-]key|secret[_.-]key|client_secret|"
        r"oauth[_-]?token|password|session[_-]token|secret|token|passphrase|"
        r"routing[_-]?key|integration[_-]?key|genie[_-]?key|"
        r"passwd|signing[_-]?key|hmac[_-]?key|distortion[_-]?key|"
        r"account[_-]?key|shared[_-]?access[_-]?(?:key|signature)|"
        r"pgpassword|mysql_pwd|"
        # an Iceberg REST catalog's OAuth2 ``credential`` (``<client id>:<secret>``), as a
        # local Spark run's configuration sets it (build_runners/spark/_local.py)
        r"credentials?"
        r"))"
        # ``sep`` admits the quote that closes a key, as the global twin's does.
        r"(?P<sep>['\"]?\s{,8}[:=]\s{,8})"
        # The unquoted value's terminator set is deliberately UNCHANGED: no terminator set is
        # complete, so a secret whose literal value is known is masked by the known-value pass
        # the shared core runs first, not by widening this.
        + _ASSIGNED_VALUE
    ),
    # AWS and Azure keys for external stages: the key name stays
    re.compile(r"(AWS_SECRET_ACCESS_KEY=)[^\s;&]+()", re.IGNORECASE),
    re.compile(r"(AWS_ACCESS_KEY_ID=)[^\s;&]+()", re.IGNORECASE),
    re.compile(r"(AZURE_STORAGE_SAS_TOKEN=)[^\s;&]+()", re.IGNORECASE),
    # Bare ``private_key=<non-PEM>`` assignment, value as in the assignment pattern above. A PEM
    # block is masked by the shared core first, so this only ever re-reads its mark.
    re.compile(r"(?i)(?P<key>\bprivate[_-]?key)(?P<sep>['\"]?\s{,8}[:=]\s{,8})" + _ASSIGNED_VALUE),
]

# Keys that should be redacted in dictionaries.
#
# S-010: added ``api_key``/``apikey``/``client_secret``/``client_id``/
# ``passphrase``/``aws_access_key_id``/``connection_url``/``jwt``/``bearer``
# — lowercase variants that the prior set missed.
SENSITIVE_KEYS = {
    "private_key",
    "private_key_id",
    "private_key_path",
    "private_key_passphrase",
    "oauth_token",
    "access_token",
    "refresh_token",
    "password",
    "passphrase",
    "secret",
    "token",
    "credentials",
    "credential",
    "sasl.jaas.config",
    "auth",
    "authorization",
    "api_key",
    "apikey",
    "client_secret",
    "client_id",
    "aws_key_id",
    "aws_access_key",
    "aws_access_key_id",
    "aws_secret_key",
    "aws_secret_access_key",
    "azure_sas_token",
    "account_key",
    "accountkey",
    "shared_access_key",
    "sharedaccesskey",
    "shared_access_signature",
    "sharedaccesssignature",
    "connection_string",
    "connection_url",
    "conn_str",
    "bearer",
    "jwt",
    # Mirror the global SecretRedactingFilter key set (CLAUDE.md symmetry
    # invariant) — these were present globally but missing from this twin.
    "auth_token",
    "session_token",
    # PagerDuty's Events API key (mirrors the global layer)
    "routing_key",
    "integration_key",
    # The camelCase spellings of those, and Opsgenie's key (mirrors the global layer)
    "routingkey",
    "integrationkey",
    "genie_key",
    "geniekey",
    # The short and run-together spellings, and the whole-name keys of the global layer
    # (``secret_redactor._SENSITIVE_KEY_NAMES``): matched here as exact names.
    "passwd",
    "pwd",
    "key",
    "sig",
    # The whole words of the global layer (``secret_redactor._SENSITIVE_KEY_WORDS``), as exact
    # names here: a short password name, a personal access token and a salt.
    "pass",
    "pat",
    "pw",
    "salt",
    "signing_key",
    "signingkey",
    "hmac_key",
    "hmackey",
    "distortion_key",
    "distortionkey",
}


def _is_sensitive_dict_key(key: object) -> bool:
    """True when ``key`` names a credential-bearing field: an exact match against
    this layer's SENSITIVE_KEYS OR the global single-source-of-truth substring
    predicate ``is_sensitive_key_name``. Delegating to the canonical predicate
    keeps the dict-key path symmetric with the global redactor — the two can't
    drift — and masks dotted / hyphenated keys that arrive with an arbitrary
    prefix (e.g. ``s3.secret-access-key``, ``jdbc.password``, ``gcs.oauth2.token``
    forwarded through an Iceberg sink config) without enumerating every prefix."""
    if not isinstance(key, str):
        return False
    return key.lower() in SENSITIVE_KEYS or is_sensitive_key_name(key)


def format_event(event: str, **kwargs: Any) -> str:
    """Format log event with key-value pairs."""
    parts = [f"event={event}"]
    for key, value in kwargs.items():
        parts.append(f"{key}={value}")
    return " ".join(parts)


def redact_string(text: str) -> str:
    """
    Redact sensitive information from a string.

    Runs the SAME two layers as the global redactor, in the same order:
    exact-value masking of the credentials this process holds
    (``redact_known_values``, which shares one registry with the global layer so
    the two cannot drift), then the pattern list below as the secondary net for
    values we do not hold. Only the placeholder differs — this layer's
    long-standing wire format is ``[REDACTED]``.

    Args:
        text: Input string that may contain sensitive data

    Returns:
        String with sensitive data replaced with [REDACTED]

    A secret next to or inside a terminal control sequence is masked too: the
    global layer's ``redact_through_terminal_readings`` runs this pass on the
    text as a terminal and a viewer show it, as it does the global pass.
    """
    if not isinstance(text, str):
        return text
    return redact_through_terminal_readings(text, _redact_string, "[REDACTED]")


def _redact_string(text: str) -> str:
    """:func:`redact_string` on one reading of the text: the shared core with this logger's
    placeholder (the credentials this process holds first, masked whole, then every pattern),
    then its own :data:`SENSITIVE_PATTERNS`."""
    return _redact_secret_text(
        text, extra_secrets=(), placeholder="[REDACTED]", extras=_redact_own_patterns
    )


def _redact_own_patterns(text: str, mark: str) -> str:
    """This logger's own :data:`SENSITIVE_PATTERNS`, each match masked as ``mark``."""
    return apply_layer_patterns(text, SENSITIVE_PATTERNS, mark)


def _redact_object(value: Any) -> Any:
    """``value`` itself, or its masked text when it is an object whose own text holds a secret
    (the global layer's rule for a log argument that is an object): numbers, booleans and
    ``None`` are returned as they are."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    try:
        rendered = str(value)
    except Exception:  # noqa: BLE001 - redaction must never fail on a value's own text
        return value
    masked = redact_string(rendered)
    return value if masked == rendered else masked


def redact_dict(data: Dict[str, Any], max_depth: int = 10) -> Dict[str, Any]:
    """
    Recursively redact sensitive information from a dictionary.

    Enhanced version with comprehensive pattern matching and
    protection against deeply nested structures.

    Args:
        data: Dictionary that may contain sensitive data
        max_depth: Maximum recursion depth to prevent infinite loops

    Returns:
        Dictionary with sensitive values redacted
    """
    if max_depth <= 0:
        return {"error": "max_redaction_depth_exceeded"}

    if not isinstance(data, dict):
        return data

    redacted = {}

    for key, value in data.items():
        # Check if key indicates sensitive data
        if _is_sensitive_dict_key(key) or is_password_entry(key, value):
            redacted[key] = "[REDACTED]"
        elif isinstance(value, dict):
            redacted[key] = redact_dict(value, max_depth - 1)
        elif isinstance(value, list):
            redacted[key] = redact_list(value, max_depth - 1)
        elif isinstance(value, str):
            redacted[key] = redact_string(value)
        else:
            redacted[key] = _redact_object(value)

    return redacted


def redact_list(data: List[Any], max_depth: int = 10) -> List[Any]:
    """
    Recursively redact sensitive information from a list.

    Args:
        data: List that may contain sensitive data
        max_depth: Maximum recursion depth

    Returns:
        List with sensitive values redacted
    """
    if max_depth <= 0:
        return ["max_redaction_depth_exceeded"]

    if not isinstance(data, list):
        return data

    redacted = []

    for item in data:
        if isinstance(item, dict):
            redacted.append(redact_dict(item, max_depth - 1))
        elif isinstance(item, list):
            redacted.append(redact_list(item, max_depth - 1))
        elif isinstance(item, str):
            redacted.append(redact_string(item))
        else:
            redacted.append(_redact_object(item))

    return redacted


def duration_ms(start_time: float, end_time: float) -> int:
    """Calculate duration in milliseconds."""
    return int((end_time - start_time) * 1000)
