# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Pre-land hook chain: hooks over the records of a build.

Built-ins: dlp_scan, tokenize_pii, quality_gate, emit_lineage_input. The DuckDB runner runs
dlp_scan and tokenize_pii over a sample of what has landed, to name the columns that look like
PII; neither changes a landed value (``policy.privacy.masking`` does). quality_gate is read
per row as the rows land, and emit_lineage_input does nothing.
Third parties may register additional hooks via the entry-point group
``fluid_build.preland_hooks``.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol


class HookStartError(ValueError):
    """A hook cannot start. Its text is the hook's own, written without any value from the data
    or the environment, and a build shows it as it is. A hook that fails any other way is shown
    by the class of the error only."""


@dataclass
class HookResult:
    """Outcome of one hook over one batch."""

    records: List[Dict[str, Any]]
    classifications: Dict[str, List[str]] = field(default_factory=dict)  # column -> labels
    dropped: List[Dict[str, Any]] = field(default_factory=list)
    dlq: List[Dict[str, Any]] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)


class PreLandHook(Protocol):
    """Pre-land hook contract. Hooks are pure functions of (records, ctx).

    A hook that finds columns by itself says so with a class attribute ``recognises = True``. A
    run whose hooks have none, and that named no column, is not recorded as a scan.
    """

    name: str

    def apply(self, records: List[Dict[str, Any]], ctx: Dict[str, Any]) -> HookResult: ...


@dataclass
class HookChain:
    """Ordered chain of pre-land hooks. Runner invokes ``run(records)`` per batch."""

    hooks: List[PreLandHook]

    def run(
        self, records: List[Dict[str, Any]], ctx: Optional[Dict[str, Any]] = None
    ) -> HookResult:
        ctx = ctx or {}
        result = HookResult(records=records)
        for hook in self.hooks:
            try:
                step = hook.apply(result.records, ctx)
            except Exception as exc:
                # The error leaves as it is, and carries the name of the hook that raised it in
                # ``fluid_hook``, so a caller that logs or records it can say which one failed.
                with contextlib.suppress(Exception):  # a name that cannot be read hides nothing
                    exc.fluid_hook = str(getattr(hook, "name", type(hook).__name__))  # type: ignore[attr-defined]
                raise
            result.records = step.records
            for col, labels in step.classifications.items():
                existing = result.classifications.setdefault(col, [])
                for lbl in labels:
                    if lbl not in existing:
                        existing.append(lbl)
            result.dropped.extend(step.dropped)
            result.dlq.extend(step.dlq)
            result.metadata.update(step.metadata)
        return result
