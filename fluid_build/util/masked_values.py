# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A whole report with every string masked, before it is printed, written or sent.

A report quotes the contract: a refused value, an id, a declared path. Masking at each
renderer left some of them out (``fluid test`` printed a URL password that ``fluid validate``
masked), so a command masks its report once, here, and every renderer, file and request
reads the masked copy. Numbers, booleans and dates are left as they are, and so is any value
with nothing to mask, which keeps a clean report byte for byte as it was.

:func:`mask_printed` masks as the console masks a printed line, :func:`mask_stored` as a log
record or a stored record is masked.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Callable, Dict, Optional, TypeVar

_T = TypeVar("_T")
Mask = Callable[[str], str]

#: Fields that name a thing and are joined on: a results row, a publish request and a docs
#: page match them against the contract. A plain identifier (no ``:``, ``/``, ``@``, ``=`` or
#: space) cannot hold a URL password, so one under these names stays as written: a token
#: pattern would otherwise rewrite a name such as ``BSA_suspicious_activity``.
_IDENTITY_NAMES = frozenset(
    {
        "contract_id",
        "contract_version",
        "exposeId",
        "expose",
        "expose_id",
        "id",
        "name",
        "product_id",
        "product_version",
        "resource",
        "resource_name",
        "rule_id",
        "rule_type",
        "table_name",
        "version",
    }
)
_PLAIN_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")


def mask_printed(value: _T) -> _T:
    """``value`` with every string masked as the console masks a printed line."""
    from fluid_build._console import _redact_error_str

    return _walk(value, _redact_error_str)  # type: ignore[no-any-return]


def mask_stored(value: _T) -> _T:
    """``value`` with every string masked as a log record is, for a record kept on disk or sent."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    return _walk(value, redact_secret_text)  # type: ignore[no-any-return]


def _walk(value: Any, mask: Mask, name: Optional[str] = None) -> Any:
    """``value`` masked; ``name`` is the field or key it sits under, when it has one."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        # The characters it holds: ``str()`` of a ``(str, Enum)`` member is its name.
        text = str.__str__(value)
        if name in _IDENTITY_NAMES and _PLAIN_IDENTIFIER.fullmatch(text):
            return value
        masked = mask(text)
        return value if masked == text else masked
    if isinstance(value, dict):
        return _walk_mapping(value, mask)
    if isinstance(value, (list, set, frozenset)):
        return type(value)(_walk(item, mask) for item in value)
    if isinstance(value, tuple):
        items = [_walk(item, mask) for item in value]
        return value._make(items) if hasattr(value, "_make") else tuple(items)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(
            value,
            **{
                field.name: _walk(getattr(value, field.name), mask, field.name)
                for field in dataclasses.fields(value)
                if field.init
            },
        )
    # Any other object (a date, an enum, a decimal) stays, unless its own text holds a secret.
    text = str(value)
    masked = mask(text)
    return value if masked == text else masked


def _walk_mapping(value: Dict[Any, Any], mask: Mask) -> Dict[Any, Any]:
    out: Dict[Any, Any] = {}
    # The next suffix to try for each masked key, so many keys that mask alike cost linear
    # time rather than a search from " (2)" each.
    next_suffix: Dict[Any, int] = {}
    for key, item in value.items():
        shown = _walk(key, mask)
        # Two keys that differ only in what is masked stay two entries.
        if shown in out:
            base, count = shown, next_suffix.get(shown, 2)
            while f"{base} ({count})" in out:
                count += 1
            shown, next_suffix[base] = f"{base} ({count})", count + 1
        out[shown] = _walk(item, mask, key if isinstance(key, str) else None)
    return out
