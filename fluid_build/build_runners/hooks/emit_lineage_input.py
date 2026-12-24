# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Emit-lineage-input hook.

A no-op pass-through. It marks a batch for an OpenLineage ``inputs`` facet, and no runner
reads the mark: a build that names it gets a warning (``hooks/start.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

from fluid_build.api.hooks import HookResult


@dataclass
class EmitLineageInputHook:
    name: str = "emit_lineage_input"

    def apply(self, records: List[Dict[str, Any]], ctx: Dict[str, Any]) -> HookResult:
        return HookResult(records=records, metadata={"lineage_input_marker": True})
