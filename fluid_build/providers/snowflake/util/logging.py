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
    _ORACLE_JDBC_RE,
    _URL_TOKEN_USERINFO_RE,
    KNOWN_VALUE_SENTINEL,
    _redact_distortion_key,
    _redact_jose_tokens,
    _redact_known_values,
    _redact_url_userinfo,
    is_sensitive_key_name,
    mask_assigned_tails,
    redact_through_terminal_readings,
)

# The ``value`` group of the two bare-assignment patterns below: an optional quoted string up to
# its closing quote (escape-aware, at most 2,048 characters, as the JAAS pattern's), then the
# unquoted tail up to the first space, ``;``, ``&`` or ``,``. The tail alone is the long-shipped
# value class. The quoted prefix only ever ADDS to what a match masks, so a quoted value that
# holds a delimiter (a SAS token holds ``&``, and is ~300 characters long) is masked whole instead
# of being cut at the first one.
_ASSIGNED_VALUE = (
    r"(?P<value>(?:\"(?:[^\"\\]|\\.){,2048}\"|'(?:[^'\\]|\\.){,2048}')?[^\s;&,]{,256})"
)

# Patterns for sensitive data that should be redacted
#
# SECURITY_REVIEW S-010: extended to cover common token shapes that were
# previously missed (JWTs, Stripe, GitHub, bare ``key: value`` assignments)
# and key-name variants that slipped past the dict-key redactor
# (``api_key``, ``client_secret`` lowercase, ``aws_access_key_id`` as the
# actual AWS standard name).
SENSITIVE_PATTERNS = [
    # PEM private-key block (RSA / EC / OPENSSH / DSA / bare PKCS#8 ...), FIRST as in the
    # global layer: a ``key=value`` pattern below would take ``-----BEGIN`` for the value and
    # leave the key body behind. ``[^-]*`` so the algorithm word is optional; ``(?s)`` so
    # ``.`` spans newlines.
    re.compile(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----"),
    # A token as the only userinfo (``https://<token>@host``): shared object, two groups.
    _URL_TOKEN_USERINFO_RE,
    # An Oracle JDBC URL with the login in it (``jdbc:oracle:thin:user/password@host``): shared
    # object, two groups, rendered the same way.
    _ORACLE_JDBC_RE,
    # Private keys and credentials
    re.compile(r'"private_key":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"private_key_id":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"private_key_path":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"private_key_passphrase":\s*"[^"]*"', re.IGNORECASE),
    # OAuth tokens and access tokens
    re.compile(r'"oauth_token":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"access_token":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"refresh_token":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r"Authorization:\s*Bearer\s+[^\s]+", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}", re.IGNORECASE),
    # a plain-text ``Authorization: Basic <base64 user:password>`` header (mirrors the global layer)
    re.compile(r"\bAuthorization\s*[:=]\s*['\"]?Basic\s+[A-Za-z0-9+/=_\-]{4,}", re.IGNORECASE),
    # Opsgenie's API key as its Authorization header carries it, ahead of the assignment
    # pattern, which would take ``GenieKey`` for the value: mirrors the global layer.
    re.compile(r"(?i)\bGenieKey\s{1,8}[A-Za-z0-9-]{20,128}"),
    # An AWS Signature Version 4 ``Authorization`` value, ahead of the assignment pattern for the
    # same reason (it would take the scheme for the value and leave the signature), and the Teams
    # and Discord incoming webhooks, whose URL is the secret (the global layer's shapes).
    re.compile(
        r"(?i)\bAWS4-HMAC-SHA256\s{1,8}Credential=[^\s,'\"]{1,256}"
        r"(?:,\s{0,8}SignedHeaders=[^\s,'\"]{1,512})?(?:,\s{0,8}Signature=[0-9a-f]{16,128})?"
    ),
    re.compile(
        r"(?i)\bhttps?://[a-z0-9.\-]{1,100}\.webhook\.office(?:365)?\.com/[A-Za-z0-9/_@.\-]{8,512}"
    ),
    re.compile(r"(?i)\bhttps?://outlook\.office(?:365)?\.com/webhook/[A-Za-z0-9/_@.\-]{8,512}"),
    re.compile(
        r"(?i)\bhttps?://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api(?:/v\d{1,2})?/webhooks/"
        r"\d{5,25}/[A-Za-z0-9_\-]{20,128}"
    ),
    # A signed URL's signature, as in the global layer (``sig=``): it alone lets the holder post to a Teams Workflows
    # webhook (``*.logic.azure.com/workflows/...``, ``*.api.powerplatform.com/...``) or read an
    # Azure SAS URL. The URL around it is kept.
    re.compile(r"(?i)(?<=[?&]sig=)[A-Za-z0-9%_\-]{16,256}"),
    # Snowflake passwords and connection strings.
    # NOTE: the bare ``password=...`` shape is handled by the named-group
    # assignment pattern below (it keeps the ``password=`` key prefix); a
    # separate 0-group ``password=`` pattern here would run first, whole-
    # match-redact, and destroy the key name — so it is intentionally
    # absent.
    re.compile(r'"password":\s*"[^"]*"', re.IGNORECASE),
    # Generic secrets and credentials
    re.compile(r'"secret":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"token":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"credentials":\s*"[^"]*"', re.IGNORECASE),
    # SASL JAAS config — value embeds the login password/token. The key can be
    # prefixed (e.g. ``iceberg.kafka.sasl.jaas.config``), so match the suffix.
    # Escaped-quote-safe value class so an inner ``\"`` doesn't end the match and
    # leak the tail. Symmetric with the global filter's ``jaas`` handling (§6.8).
    # Both prefix and value are length-bounded ({,64}/{,2048}, matching the
    # global twin) so an adversarial line cannot backtrack super-linearly.
    re.compile(r'"[^"]{,64}sasl\.jaas\.config":\s*"(?:[^"\\]|\\.){,2048}"', re.IGNORECASE),
    # API keys (new in S-010)
    re.compile(r'"api[_-]?key":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"client_secret":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"passphrase":\s*"[^"]*"', re.IGNORECASE),
    # Databricks env-style keys as JSON text (the bare ``NAME=value`` / ``NAME: value``
    # forms are caught by the assignment pattern below; the global layer's
    # assignment regex also handles the quoted-key form).
    re.compile(r'"databricks_(?:token|client_secret|password)":\s*"[^"]*"', re.IGNORECASE),
    # AWS / Azure stage keys as JSON text, ABOVE the assignment pattern: its key list matches
    # these keys too, and its bounded value would leave the tail of a long SAS token (~300
    # characters, holds ``&``) in the clear. These match the whole quoted value.
    re.compile(r'"aws_key_id":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"aws_access_key_id":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"aws_secret_key":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"aws_secret_access_key":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"azure_sas_token":\s*"[^"]*"', re.IGNORECASE),
    # Bare key:value / key=value assignments — both separators.
    # Named groups so ``redact_string`` keeps the key name + separator and
    # redacts only the value (``password=hunter2`` -> ``password=[REDACTED]``)
    # instead of whole-match-redacting and destroying the key name. Mirrors
    # the global ``SecretRedactingFilter`` assignment regex, including its
    # value terminator set (stop at whitespace / ``;`` / ``&`` / ``,``).
    # Quantifiers are upper-bounded to prevent catastrophic backtracking.
    re.compile(
        # Key alternation + optional env-var prefix mirror the global
        # ``SecretRedactingFilter._ASSIGNMENT_RE`` so the two layers stay
        # symmetric (CLAUDE.md invariant): a bare ``client_secret=…`` /
        # ``oauth_token=…`` / ``MY_API_KEY=…`` is redacted here too, not only
        # by the always-on global filter.
        # Intentionally EXCLUDED from this alternation:
        #   * ``aws_secret_access_key`` — handled by the dedicated env-var
        #     pattern below;
        #   * ``private_key`` — covered by the ``"private_key":`` JSON pattern,
        #     the SENSITIVE_KEYS dict-key check, the PEM-block pattern, and (for
        #     a bare ``private_key=<non-PEM>`` value) the dedicated named-group
        #     pattern at the end of this list. A PEM block is masked first, at
        #     the head of this list, so no pattern here ever sees its header.
        r"(?i)\b(?P<key>(?:[A-Za-z0-9_]{,128}_)?(?:"
        r"api[_-]?key|authorization|secret[_.-]access[_.-]key|secret[_.-]key|client_secret|"
        r"oauth[_-]?token|password|session[_-]token|secret|token|passphrase|"
        # PagerDuty's Events API key, by its two names (mirrors the global layer)
        r"routing[_-]?key|integration[_-]?key|genie[_-]?key|"
        # the short and run-together spellings of a password, and the keys that sign (mirrors
        # the global layer)
        r"passwd|signing[_-]?key|hmac[_-]?key|distortion[_-]?key|"
        # the keys of an Azure connection string (mirrors the global layer)
        r"account[_-]?key|shared[_-]?access[_-]?(?:key|signature)|"
        r"pgpassword|mysql_pwd|"
        # an Iceberg REST catalog's OAuth2 ``credential`` (``<client id>:<secret>``), as a
        # local Spark run's configuration sets it (build_runners/spark/_local.py)
        r"credentials?"
        r"))"
        # ``sep`` admits the quote that closes a key, as the global twin's does.
        r"(?P<sep>['\"]?\s{,8}[:=]\s{,8})"
        # The unquoted value's terminator set (``_ASSIGNED_VALUE``) is kept in
        # lock-step with the global twin (observability/secret_redactor.py
        # ``_ASSIGNMENT_RE``) and deliberately UNCHANGED. No terminator set is
        # leak-free, so a secret whose literal value is known must be masked by
        # ``redact_known_values`` (run first, below), not by widening this. An
        # earlier attempt to widen it regressed quoted values followed by ``&``
        # or ``/``; the quoted prefix cannot, as it only ever masks MORE.
        + _ASSIGNED_VALUE
    ),
    # AWS keys (for external stages); their quoted-JSON forms are above the assignment pattern.
    re.compile(r"AWS_SECRET_ACCESS_KEY=[^\s;&]+", re.IGNORECASE),
    re.compile(r"AWS_ACCESS_KEY_ID=[^\s;&]+", re.IGNORECASE),
    # Azure keys (for external stages)
    re.compile(r"AZURE_STORAGE_SAS_TOKEN=[^\s;&]+", re.IGNORECASE),
    # Third-party / provider token shapes (S-010). JWTs are not in this list:
    # redact_string() masks them with the global layer's redact_jose_tokens, the one
    # implementation both layers share (CLAUDE.md symmetry).
    # Stripe restricted / live / test secret keys
    re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    # GitHub personal access tokens, OAuth tokens, app installation tokens
    re.compile(r"\bgh[oprsu]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    # Provider API-key shapes — standard detect-secrets / gitleaks rule
    # prefixes. Kept in lock-step with the global ``SecretRedactingFilter``
    # in observability/secret_redactor.py (the two layers MUST stay
    # symmetric per CLAUDE.md). Anthropic runs before OpenAI: ``sk-ant-``
    # is a strict prefix of the looser OpenAI ``sk-`` shape.
    re.compile(r"\bsk-ant-[A-Za-z0-9-]{30,}"),  # Anthropic
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),  # OpenAI (incl. sk-proj-/sk-svcacct-/sk-admin-)
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key id
    # GCP API key, with no ``\b`` before it (after ``_`` or ``%3D`` there is a word character).
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}"),  # Slack token
    # A Slack incoming webhook: the URL is the secret.
    re.compile(
        r"(?i)\bhttps?://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{8,256}"
    ),
    # Zenduty and PagerDuty integration URLs, the key in the path: mirrors the global layer.
    re.compile(
        r"(?i)\bhttps?://(?:events\.zenduty\.com/integration|(?:www\.)?zenduty\.com/api/events)"
        r"/[A-Za-z0-9/_-]{8,256}"
    ),
    re.compile(
        r"(?i)\bhttps?://events(?:\.eu)?\.pagerduty\.com/(?:x-ere|integration)/[A-Za-z0-9/_-]{8,256}"
    ),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),  # HuggingFace
    re.compile(r"\br8_[A-Za-z0-9]{30,}"),  # Replicate
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),  # GitLab PAT
    re.compile(r"\bvc_[A-Za-z0-9]{20,}"),  # Vercel
    re.compile(r"\btvly-[A-Za-z0-9_-]{16,}"),  # Tavily (incl. tvly-dev-…) search key
    re.compile(r"\bBSA[A-Za-z0-9_-]{20,}"),  # Brave Search subscription token
    # Databricks PAT: gitleaks' (MIT) ``databricks-api-token`` regex, without its
    # word boundaries and case: a token after ``_`` or URL-encoded after ``%3D``
    # would leak, and redacting a look-alike costs nothing. OAuth client secrets
    # have no public format: key-name coverage only.
    re.compile(r"dapi[a-fA-F0-9]{32}(?:-\d)?"),
    # Fernet token — URL-safe base64 with the fixed ``gAAAAA`` header.
    re.compile(r"\bgAAAAA[A-Za-z0-9_-]{20,}"),
    # Bare ``private_key=<non-PEM>`` assignment. Named groups so ``redact_string``
    # keeps the key + separator and redacts only the value (mirrors the global
    # ``secret_redactor._ASSIGNMENT_RE``, which covers ``private_key`` in its
    # alternation). MUST be positioned AFTER the PEM-block pattern at the head: a
    # ``private_key=<multiline PEM>`` header is scrubbed to ``private_key=[REDACTED]``
    # by the PEM pattern first, so this pattern only ever re-matches the already
    # redacted ``[REDACTED]`` token (idempotent) — it never bites into a PEM body.
    # Value (``_ASSIGNED_VALUE``) and ``sep`` (a closing quote on the key) as in the
    # bare-assignment pattern above; length-bounded (no catastrophic backtracking).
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
    # names here: a short password name and a salt.
    "pass",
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
    """:func:`redact_string` on one reading of the text."""
    # Layer 1 — literal match on known credentials. Delimiter-agnostic: a
    # password containing ``;`` ``,`` ``}`` ``]`` ``"`` ``&`` or a space is
    # masked whole, which no assignment pattern can guarantee.
    # A known value becomes a token with no delimiter in it (``KNOWN_VALUE_SENTINEL``), so
    # the patterns below see it as one word and mask a tail glued to it; the logger's own
    # placeholder is written last. The literal pass runs first, on the whole value.
    redacted = _redact_known_values(text, placeholder=KNOWN_VALUE_SENTINEL, extra=())
    redacted = _redact_distortion_key(redacted, placeholder="[REDACTED]")
    # JWTs, JWSs and JWEs: the global layer's rule, so a dotted table name survives
    # here exactly as it does there.
    redacted = _redact_jose_tokens(redacted, placeholder="[REDACTED]")
    # The password in the userinfo of a connection string: the global layer's scan, the one
    # function every layer calls, so a raw ``@`` or ``/`` in a password is read the same way
    # here and cannot drift (the "extend every layer" rule of AGENTS.md and CLAUDE.md).
    redacted = _redact_url_userinfo(redacted, placeholder="[REDACTED]")

    for pattern in SENSITIVE_PATTERNS:
        # Three substitution shapes, dispatched on the pattern's groups:
        #   * named ``key``/``sep``/``value`` groups -> keep the key name
        #     and separator, redact only the value (``password=hunter2``
        #     becomes ``password=[REDACTED]``). Mirrors the global
        #     ``SecretRedactingFilter`` behaviour.
        #   * 2 unnamed groups (prefix + suffix) -> ``\1[REDACTED]\2``.
        #   * everything else -> flat ``[REDACTED]`` (a 1-group pattern
        #     would raise ``invalid group reference 2`` on the 2-group
        #     template, so it must fall through here).
        if "key" in pattern.groupindex and "value" in pattern.groupindex:
            redacted = pattern.sub(r"\g<key>\g<sep>[REDACTED]", redacted)
        elif pattern.groups >= 2:
            redacted = pattern.sub(r"\1[REDACTED]\2", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)

    redacted = mask_assigned_tails(redacted, KNOWN_VALUE_SENTINEL)
    return redacted.replace(KNOWN_VALUE_SENTINEL, "[REDACTED]")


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
        if _is_sensitive_dict_key(key):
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
