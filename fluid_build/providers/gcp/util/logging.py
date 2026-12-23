# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/gcp/util/logging.py
"""
Logging utilities for GCP provider.

Provides structured logging with secret redaction and
consistent event formatting.
"""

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

# This logger's own patterns, run after the shared core (``secret_redactor._redact_secret_text``),
# which masks every shape the other layers know: each of these masks a value only, never the
# key or the member around it, so a JSON line still parses.
SENSITIVE_PATTERNS = [
    # Service account keys and credentials, tokens and passwords as JSON members, the whole
    # string whatever its length (a key's PEM is ~1,700 characters)
    json_member_pattern(
        r"private_key|private_key_id|client_secret|access_token|refresh_token|api_key|"
        r"password|secret|token"
    ),
    # Authorization headers and tokens
    re.compile(r"(?i)(Authorization:\s*Bearer\s+)[^\s]+()"),
    # API keys
    re.compile(r"(key=)AIza[A-Za-z0-9_-]+()"),
    # Database passwords and connection strings: the value up to a space, ``;`` or ``&``
    re.compile(r"(?i)(password=)[^\s;&]+()"),
]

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
}


def redact_string(text: str) -> str:
    """
    Redact sensitive information from a string.

    Args:
        text: Input string that may contain sensitive data

    Returns:
        String with sensitive data replaced with [REDACTED]

    A secret next to or inside a terminal control sequence is masked too, as in the
    global layer and the other twins (``redact_through_terminal_readings``).
    """
    if not isinstance(text, str):
        return text
    return redact_through_terminal_readings(text, _redact_string, "[REDACTED]")


def _redact_string(text: str) -> str:
    """:func:`redact_string` on one reading of the text: the shared core with this logger's
    placeholder, then its own patterns."""
    return _redact_secret_text(
        text, extra_secrets=(), placeholder="[REDACTED]", extras=_redact_own_patterns
    )


def _redact_own_patterns(text: str, mark: str) -> str:
    """This logger's own :data:`SENSITIVE_PATTERNS`, each match masked as ``mark``."""
    return apply_layer_patterns(text, SENSITIVE_PATTERNS, mark)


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
        if isinstance(key, str) and (
            key.lower() in SENSITIVE_KEYS
            or is_sensitive_key_name(key)
            or is_password_entry(key, value)
        ):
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
        "provider": "gcp",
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
        operation: Operation name (e.g., "bq.ensure_dataset")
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
