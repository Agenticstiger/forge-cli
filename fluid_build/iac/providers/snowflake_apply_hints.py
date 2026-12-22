# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The way on for a ``tofu apply`` that failed on Snowflake: one chain of hint entries.

Each entry reads one diagnostic of the failed apply, a mapping of its ``address``, ``summary``
and ``detail`` (strings, any of them possibly empty), and returns its hint for it, naming the
object, or ``None`` when the error is not one it knows. Each diagnostic gets at most one hint,
from the first entry that matches it; the hints follow the order of the diagnostics, and a hint
two diagnostics share is given once. A diagnostic no entry knows gets none and takes nothing
from the others. The hints are suggestions added to the failure, which shows what it showed
before: the first diagnostic in full and the others counted.

An entry matches its own resource types or addresses and its own error codes or text, so the
entries do not overlap and their order does not change what the chain says. A module that adds a
hint adds one entry to the plugin's chain (``snowflake._APPLY_FAILURE_HINTS``), never a second
method.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, List, Mapping, Optional, Sequence

#: One diagnostic of a failed apply: ``address``, ``summary`` and ``detail``.
Diagnostic = Mapping[str, str]
#: One entry of the chain: its hint for a diagnostic, or ``None`` when the error is not its own.
Entry = Callable[[Diagnostic], Optional[str]]


def address_of(diagnostic: Diagnostic) -> str:
    """The resource address ``diagnostic`` names; ``""`` when it names none (a delete's)."""
    return str(diagnostic.get("address") or "").strip()


def managed_type(address: str) -> str:
    """The resource type of ``address`` when it names a resource the module manages, in the
    root module or a child one (``module.<name>.<type>.<name>``); ``""`` for a data source or
    for no address."""
    parts = (address or "").split("[")[0].split(".")
    if len(parts) < 2 or (len(parts) >= 3 and parts[-3] == "data"):
        return ""
    return parts[-2]


def text_of(diagnostic: Diagnostic) -> str:
    """The provider's message in ``diagnostic``: its summary and its detail together, since the
    provider may put its message in either (Snowflake's "already exists" sits in the summary,
    with no detail)."""
    summary = str(diagnostic.get("summary") or "").strip()
    detail = str(diagnostic.get("detail") or "").strip()
    return f"{summary}\n{detail}".strip()


def diagnostics_of(
    address: str, detail: str = "", diagnostics: Optional[Iterable[Any]] = None
) -> List[Diagnostic]:
    """The diagnostics a plugin's ``apply_failure_hints`` was given: ``diagnostics`` when the
    engine passed them, else the one failure ``address`` and ``detail`` describe. Anything that
    is not a mapping is left out."""
    if diagnostics is None:
        return [{"address": address or "", "summary": "", "detail": detail or ""}]
    return [d for d in diagnostics if isinstance(d, Mapping)]


def chain_hints(entries: Sequence[Entry], diagnostics: Sequence[Diagnostic]) -> List[str]:
    """For each diagnostic, the hint of the first entry of ``entries`` that matches it, in the
    order of the diagnostics, each hint once; ``[]`` when no entry matches any."""
    hints: List[str] = []
    for diagnostic in diagnostics:
        hint = next((found for found in (entry(diagnostic) for entry in entries) if found), None)
        if hint is not None:
            hints.append(hint)
    return list(dict.fromkeys(hints))


def brownfield_hint(diagnostic: Diagnostic) -> Optional[str]:
    """The chain entry of ``snowflake_brownfield.failure_hints``, unchanged in what it says: its
    hint for an object of a type forge does not adopt that already exists, else ``None``."""
    from .snowflake_brownfield import failure_hints

    hints = failure_hints(address_of(diagnostic), text_of(diagnostic))
    return " ".join(hints) if hints else None


__all__ = [
    "Diagnostic",
    "Entry",
    "address_of",
    "brownfield_hint",
    "chain_hints",
    "diagnostics_of",
    "managed_type",
    "text_of",
]
