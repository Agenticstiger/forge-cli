# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/aws/util/logging.py
"""
AWS-specific logging utilities.
"""

from typing import Any, Dict

from fluid_build.observability.secret_redactor import (
    _redact_secret_text,
    is_password_entry,
    is_sensitive_key_name,
    redact_through_terminal_readings,
)

_PLACEHOLDER = "***REDACTED***"


def redact_string(text: str) -> str:
    """
    Redact every secret the shared redactor knows in a string: the one core every redaction
    layer runs (``secret_redactor._redact_secret_text``), so a secret shape added there is
    masked here too. The placeholder is the global one.

    A secret next to or inside a terminal control sequence is masked too
    (``redact_through_terminal_readings``).

    Args:
        text: Input string that may contain a secret

    Returns:
        String with each secret replaced with ***REDACTED***
    """
    if not isinstance(text, str):
        return text
    return redact_through_terminal_readings(text, _redact_part, _PLACEHOLDER)


def _redact_part(part: str) -> str:
    """:func:`redact_string` on one reading of the text."""
    return _redact_secret_text(part, extra_secrets=(), placeholder=_PLACEHOLDER)


def format_event(event: str, **kwargs: Any) -> str:
    """
    Format a structured log event.

    Args:
        event: Event name
        **kwargs: Event attributes

    Returns:
        Formatted event string
    """
    parts = [f"{event}"]
    for key, value in kwargs.items():
        parts.append(f"{key}={redact_string(str(value))}")
    return " | ".join(parts)


def redact_dict(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Redact sensitive information from dictionary.

    Args:
        data: Dictionary potentially containing secrets

    Returns:
        Dictionary with sensitive values redacted
    """
    sensitive_keys = {
        "password",
        "secret",
        "key",
        "token",
        "credential",
        "api_key",
        "access_key",
        "secret_key",
        "private_key",
        "sharedaccesssignature",
        "shared_access_signature",
    }

    redacted = {}
    for key, value in data.items():
        key_lower = str(key).lower()
        # this logger's own key list, and the shared predicate every layer reads
        if (
            any(sensitive in key_lower for sensitive in sensitive_keys)
            or is_sensitive_key_name(str(key))
            or is_password_entry(key, value)
        ):
            redacted[key] = _PLACEHOLDER
        else:
            redacted[key] = _redact_value(value)

    return redacted


def _redact_value(value: Any) -> Any:
    """``value`` with the password of every URL in it masked, through any dict, list or string."""
    if isinstance(value, dict):
        return redact_dict(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_string(value)
    return value


def duration_ms(start_time: float) -> int:
    """
    Calculate duration in milliseconds from start time.

    Args:
        start_time: Start timestamp from time.time()

    Returns:
        Duration in milliseconds
    """
    import time

    return int((time.time() - start_time) * 1000)
