# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/local/util/logging.py
"""
Logging utilities for Local Provider.

Provides structured logging with secret redaction and
consistent event formatting. Adapted from GCP provider.
"""

import re
from typing import Any, Dict, List

from fluid_build.observability.secret_redactor import (
    _ORACLE_JDBC_RE,
    KNOWN_VALUE_SENTINEL,
    _redact_distortion_key,
    _redact_known_values,
    _redact_url_userinfo,
    is_sensitive_key_name,
    mask_assigned_tails,
    redact_through_terminal_readings,
)

# Patterns for sensitive data that should be redacted
SENSITIVE_PATTERNS = [
    # Service account keys and credentials
    re.compile(r'"private_key":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"private_key_id":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"client_secret":\s*"[^"]*"', re.IGNORECASE),
    # Authorization headers and tokens
    re.compile(r"Authorization:\s*Bearer\s+[^\s]+", re.IGNORECASE),
    re.compile(r'"access_token":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"refresh_token":\s*"[^"]*"', re.IGNORECASE),
    # API keys
    re.compile(r'"api_key":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r"key=AIza[A-Za-z0-9_-]+"),  # Google API keys
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),  # a Google key after a word character too
    # A Slack incoming webhook: the URL is the secret.
    re.compile(
        r"(?i)\bhttps?://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{8,256}"
    ),
    re.compile(r"key=AKIA[A-Za-z0-9]+"),  # AWS access keys
    # Database passwords and connection strings
    re.compile(r'"password":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r"password=[^\s;&]+", re.IGNORECASE),
    # Generic secrets
    re.compile(r'"secret":\s*"[^"]*"', re.IGNORECASE),
    re.compile(r'"token":\s*"[^"]*"', re.IGNORECASE),
    # File paths containing sensitive data
    re.compile(r"(\.pem|\.key|\.p12|\.pfx)\b", re.IGNORECASE),
]

# A postgresql:// or mysql:// URL (any case) read the way SQLAlchemy reads it: the password runs
# from the first ":" after the user to the first "@" and may hold a "/", a "?", a "#", a "[" or a
# space. The shared scan reads such a password as a port and a path when it can
# (digits first, or a "/" first), so this pattern, the password-only successor of the two
# whole-prefix patterns this logger used to carry, runs after it; a password that is already
# masked stays masked. The schemes are those of the patterns it replaces, and the quantifiers are
# bounded, so it stays linear on long lines.
_DB_URL_PASSWORD_RE = re.compile(r"(?i)((?:postgresql|mysql)://[^:@/\s]{0,256}:)[^@]{1,1024}(@)")

# Keys that should be redacted in dictionaries
SENSITIVE_KEYS = {
    "private_key",
    "private_key_id",
    "client_secret",
    "access_token",
    "refresh_token",
    "api_key",
    "password",
    "secret",
    "token",
    "credentials",
    "distortion_key",
    "distortionkey",
    "auth",
    "authorization",
    "aws_secret_access_key",
    "aws_session_token",
    "gcp_credentials",
    "service_account_key",
}


def redact_string(text: str) -> str:
    """
    Redact sensitive information from a string.

    Args:
        text: Input string that may contain sensitive data

    Returns:
        String with sensitive data replaced with [REDACTED]

    A secret next to or inside a terminal control sequence is masked too, as in
    the global layer and the Snowflake twin (``redact_through_terminal_readings``).
    """
    if not isinstance(text, str):
        return text
    return redact_through_terminal_readings(text, _redact_string, "[REDACTED]")


def _redact_string(text: str) -> str:
    """:func:`redact_string` on one reading of the text."""
    # The two layers the Snowflake twin runs first: the credentials this
    # process holds, masked whole (before a pattern below can cut one short),
    # then the password in the userinfo of any URL, by the one scan every
    # layer shares (the patterns below used to know ``postgresql://`` and
    # ``mysql://`` only, and hid the scheme and the user with it; their
    # password-only successor follows the scan). The
    # record's ``ctx`` goes out through here, and a JSON log formatter renders
    # it. An exception's text gets the full shared redactor where the provider
    # logs it (``local.py``).
    # A known value becomes a token with no delimiter in it (``KNOWN_VALUE_SENTINEL``), so
    # the patterns below see it as one word and mask a tail glued to it; the logger's own
    # placeholder is written last. The literal pass runs first, on the whole value.
    redacted = _redact_known_values(text, placeholder=KNOWN_VALUE_SENTINEL, extra=())
    redacted = _redact_distortion_key(redacted, placeholder="[REDACTED]")
    redacted = _redact_url_userinfo(redacted, placeholder="[REDACTED]")
    redacted = _DB_URL_PASSWORD_RE.sub(r"\1[REDACTED]\2", redacted)
    redacted = _ORACLE_JDBC_RE.sub(r"\1[REDACTED]\2", redacted)  # jdbc:oracle:thin:user/pw@host

    for pattern in SENSITIVE_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)

    redacted = mask_assigned_tails(redacted, KNOWN_VALUE_SENTINEL)
    return redacted.replace(KNOWN_VALUE_SENTINEL, "[REDACTED]")


def redact_dict(data: Dict[str, Any], max_depth: int = 10) -> Dict[str, Any]:
    """
    Recursively redact sensitive information from a dictionary.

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
        # Check if key indicates sensitive data. Delegate the substring decision
        # to the global single-source-of-truth predicate so dotted/hyphenated
        # credential keys (e.g. s3.secret-access-key) are masked symmetrically
        # with every other redaction layer.
        if isinstance(key, str) and (key.lower() in SENSITIVE_KEYS or is_sensitive_key_name(key)):
            redacted[key] = "[REDACTED]"
        elif isinstance(value, dict):
            redacted[key] = redact_dict(value, max_depth - 1)
        elif isinstance(value, list):
            redacted[key] = redact_list(value, max_depth - 1)
        elif isinstance(value, str):
            redacted[key] = redact_string(value)
        else:
            redacted[key] = value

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
            redacted.append(item)

    return redacted


def format_event(event: str, level: str = "INFO", **kwargs: Any) -> Dict[str, Any]:
    """
    Format a structured log event.

    Args:
        event: Event name/type
        level: Log level (INFO, DEBUG, ERROR, etc.)
        **kwargs: Additional event data

    Returns:
        Structured log event dictionary
    """
    from datetime import datetime, timezone

    log_event = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "level": level.upper(),
        "event": event,
        "provider": "local",
    }

    # Add additional fields, redacting sensitive data
    if kwargs:
        log_event.update(redact_dict(kwargs))

    return log_event


def safe_json_dumps(data: Any, indent: int = None) -> str:
    """
    Safely serialize data to JSON with redaction.

    Args:
        data: Data to serialize
        indent: JSON indentation

    Returns:
        JSON string with sensitive data redacted
    """
    import json

    try:
        if isinstance(data, dict):
            redacted_data = redact_dict(data)
        elif isinstance(data, list):
            redacted_data = redact_list(data)
        else:
            redacted_data = data

        return json.dumps(redacted_data, indent=indent, default=str)

    except (TypeError, ValueError) as e:
        return json.dumps(
            {
                "error": "json_serialization_failed",
                "reason": str(e),
                "data_type": type(data).__name__,
            },
            indent=indent,
        )


def create_operation_logger(operation: str, **context: Any):
    """
    Create a logger for a specific operation with context.

    Args:
        operation: Operation name (e.g., "local.load_csv")
        **context: Additional context to include in all log messages

    Returns:
        Logger function that includes operation context
    """

    def log(event: str, level: str = "INFO", **kwargs: Any):
        """Log an event with operation context."""
        log_data = {"operation": operation, **context, **kwargs}
        return format_event(event, level, **log_data)

    return log


def duration_ms(start_time: float) -> int:
    """
    Calculate duration in milliseconds from start time.

    Args:
        start_time: Start time from time.time()

    Returns:
        Duration in milliseconds
    """
    import time

    return int((time.time() - start_time) * 1000)


def truncate_large_data(data: Any, max_size: int = 1000) -> Any:
    """
    Truncate large data structures for logging.

    Prevents log bloat when dealing with large datasets.

    Args:
        data: Data to potentially truncate
        max_size: Maximum size threshold

    Returns:
        Original data or truncated representation
    """
    if isinstance(data, (str, bytes)):
        if len(data) > max_size:
            return f"{data[:max_size]}... [truncated, original length: {len(data)}]"
    elif isinstance(data, (list, tuple)):
        if len(data) > max_size:
            return [*data[:max_size], f"... [truncated, original length: {len(data)}]"]
    elif isinstance(data, dict):
        if len(str(data)) > max_size * 10:  # Rough estimate for dict size
            # Return a summary instead
            return {
                "_truncated": True,
                "_original_key_count": len(data),
                "_sample_keys": list(data.keys())[:10],
            }

    return data


def redact_sql(sql: str) -> str:
    """
    Redact sensitive values from SQL statements.

    Useful for logging SQL without exposing credentials or PII.

    Args:
        sql: SQL statement that may contain sensitive data

    Returns:
        SQL with sensitive values redacted
    """
    # Redact string literals that might contain secrets
    # This is a simple heuristic - for production, use more sophisticated parsing
    redacted = re.sub(
        r"'[^']*(?:password|secret|token|key)[^']*'", "'[REDACTED]'", sql, flags=re.IGNORECASE
    )

    return redact_string(redacted)
