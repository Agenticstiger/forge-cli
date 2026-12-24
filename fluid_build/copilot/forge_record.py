# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How a forge came to its model: the full record, kept in the model file.

The contract's labels say it in a few words, since a label becomes a tag of at most 256
characters on Snowflake and Databricks. The whole of it is ``source_summary.forge_record`` in the
``.model.json`` that ``labels.modelSidecar`` names. It is for people and for audits: no prompt
and no tool's answer to a model carries it (:func:`without_record`).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fluid_build.util.masked_values import mask_stored, mask_stored_names

FORGE_RECORD = "forge_record"


def claims(annotations: Any) -> List[Dict[str, Any]]:
    """Each claim of the model with its confidence and its sources, by path, masked."""
    by_path = getattr(annotations, "by_path", None) or {}
    rows: List[Dict[str, Any]] = []
    for path in sorted(by_path):
        confidence = getattr(by_path[path], "confidence", None)
        rows.append(
            {
                "path": mask_stored_names(path),
                "confidence": float(confidence.score) if confidence else None,
                "rationale": mask_stored(getattr(confidence, "rationale", "")),
                "sources": [
                    {
                        "kind": getattr(source, "kind", ""),
                        "ref": mask_stored_names(getattr(source, "ref", "")),
                        "snippet": mask_stored(getattr(source, "snippet", "")),
                    }
                    for source in getattr(by_path[path], "provenance", None) or []
                ],
            }
        )
    return rows


def claims_in_words(annotations: Any) -> Optional[str]:
    """``12 claims, 3 of low confidence``, or ``None`` without a claim."""
    by_path = getattr(annotations, "by_path", None) or {}
    if not by_path:
        return None
    low = sum(
        1
        for claim in by_path.values()
        if getattr(claim, "confidence", None) and claim.confidence.level == "low"
    )
    return f"{len(by_path)} claim{'' if len(by_path) == 1 else 's'}, {low} of low confidence"


def forge_record(session: Any, annotations: Any) -> Dict[str, Any]:
    """The record of this run. It is masked here, before a file, a checkpoint or a label takes
    any of it: a repair's detail quotes what a provider answered."""
    events = {
        "stages": [dict(event) for event in session.agent_events],
        "fallbacks": [dict(event) for event in session.fallback_events],
        "repairs": [dict(event) for event in session.repair_events],
    }
    return {"provenance": claims(annotations), **mask_stored(events)}


def without_record(model: Dict[str, Any]) -> Dict[str, Any]:
    """``model``, a dumped logical model, as a prompt or a tool may give it to a model."""
    summary = {k: v for k, v in (model.get("source_summary") or {}).items() if k != FORGE_RECORD}
    return {**model, "source_summary": summary}
