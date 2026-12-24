# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract forge agent: LogicalDraft -> Fluid contract."""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping

from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.forge_record import FORGE_RECORD, forge_record
from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
from fluid_build.forge_datamodel.emit.fluid_contract import build_contract_from_logical
from fluid_build.forge_datamodel.emit.labels import joined, shortened


def _stage(event: Mapping[str, str]) -> str:
    return event.get("stage", "")


def _reason(event: Mapping[str, str]) -> str:
    return ":".join(filter(None, (event.get("reason"), event.get("error_type"))))


def _detail(event: Mapping[str, str]) -> str:
    return " ".join(event.get("detail", "").split())


def _each(
    events: Iterable[Mapping[str, str]], read: Callable[[Mapping[str, str]], str]
) -> List[str]:
    """What ``read`` finds in ``events``, each once and in their order."""
    return list(dict.fromkeys(filter(None, map(read, events))))


class ContractForgeAgent:
    """Own the deterministic contract-forging boundary.

    The modeler/logical stage may be LLM-backed or heuristic, but the final
    Fluid contract is assembled here so the artifact carries explicit evidence
    about strictness, provider identity, and any fallback that occurred.
    """

    stage = "contract_forge"

    def forge_contract(
        self,
        session: StageSession,
        *,
        logical: LogicalDraft,
        engine: str = "dbt",
    ) -> Dict[str, Any]:
        # The scratchpad's annotations: the contract counts its claims in
        # ``labels.provenance`` and the model file has them all. Best-effort:
        # without a scratchpad there is neither.
        annotations = None
        try:
            annotations = session.get_scratchpad().get_annotations()
        except Exception:  # pragma: no cover — defensive
            pass
        contract = build_contract_from_logical(
            logical,
            build_engine=engine,
            annotations=annotations,
        )
        labels = contract.setdefault("labels", {})
        session.record_agent_event(
            stage="contract",
            agent=type(self).__name__,
            mode="deterministic",
        )
        # The labels say in a few words what the record holds in full, and take it from
        # there, masked as it is.
        record = forge_record(session, annotations)
        logical.source_summary[FORGE_RECORD] = record
        labels["contractForgedBy"] = type(self).__name__
        labels["agenticStageManifest"] = joined(_each(record["stages"], _stage))
        labels["agenticMode"] = self._agentic_mode(session)
        labels["agenticStrictLlmRequired"] = "true" if session.require_llm else "false"
        labels["agenticFallbackUsed"] = "true" if session.fallback_used else "false"
        labels["agenticRepairUsed"] = "true" if session.repair_used else "false"
        if record["fallbacks"]:
            labels["agenticFallbackStages"] = joined(sorted(_each(record["fallbacks"], _stage)))
            labels["agenticFallbackReasons"] = joined(sorted(_each(record["fallbacks"], _reason)))
        if record["repairs"]:
            labels["agenticRepairStages"] = joined(sorted(_each(record["repairs"], _stage)))
            labels["agenticRepairReasons"] = joined(sorted(_each(record["repairs"], _reason)))
            details = sorted(_each(record["repairs"], _detail))
            if details:
                labels["agenticRepairDetails"] = shortened(" | ".join(details))
        self._annotate_llm(labels, session)
        return contract

    def _agentic_mode(self, session: StageSession) -> str:
        if session.require_llm:
            return "strict_llm"
        if session.llm_config is not None:
            return "llm_with_fallback"
        return "heuristic"

    def _annotate_llm(self, labels: Dict[str, Any], session: StageSession) -> None:
        config = session.llm_config
        if config is None:
            return
        provider = session.active_provider or getattr(config, "provider", None)
        model = getattr(config, "model", None)
        model_source = getattr(config, "model_source", None)
        if provider:
            labels["llmProvider"] = str(provider)
        if model:
            labels["llmModel"] = str(model)
        if model_source:
            labels["llmModelSource"] = str(model_source)
