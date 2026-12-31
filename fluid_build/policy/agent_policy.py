# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
FLUID AgentPolicy Validator + runtime helpers.

Validates AI/LLM usage policies in data product contracts. Ensures
model access, use cases, and retention policies are internally
consistent.

The two helpers :func:`is_model_allowed` and :func:`is_use_case_allowed`
were dead code in earlier versions of forge-cli — the agentPolicy
schema declared a contract but no production caller enforced it. As
of v0.7.4 they are load-bearing: the Fluid MCP gateway
(:mod:`fluid_build.output_ports.mcp`) calls both on every
``tools/call`` request and refuses the read when either denies. See
:class:`fluid_build.output_ports.mcp.policy.OutputPortPolicy` for the
runtime call site.

Validator additions in v0.7.4:

* :meth:`AgentPolicyValidator._validate_agent_port` warns when an
  expose carries an ``mcp`` block (i.e. opts in to the MCP
  gateway) but its ``policy.agentPolicy`` declares neither
  ``allowedModels`` nor ``deniedModels`` — without one or the other
  the runtime gate is open, which silently defeats the user's
  intent to "gate which LLMs can read which fields".
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ._common import iter_exposes, mapping_at

# ── What a block leaves out ─────────────────────────────────────────────────
#
# The schema declares ``canStore`` and ``canReason`` with ``"default": false`` and
# ``retentionPolicy.requireDeletion`` with ``"default": true``. A block that leaves a word out,
# or writes no boolean for it, gets that careful answer. An expose with no block has nothing to
# default. Forge enforces none of the three.

#: The answer FLUID gives each word that nobody wrote.
_DEFAULTS = {"canStore": False, "canReason": False, "retentionPolicy.requireDeletion": True}


def agent_policy_block(expose: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The ``policy.agentPolicy`` block of ``expose``, or ``None`` where it has none. A block
    that is no mapping reads as one that says nothing."""
    policy = expose.get("policy")
    block = policy.get("agentPolicy") if isinstance(policy, Mapping) else None
    if block is None:
        return None
    return block if isinstance(block, Mapping) else {}


def may_store(block: Mapping[str, Any]) -> bool:
    """Whether AI systems may store or cache the data: only where the block says ``true``."""
    return block.get("canStore") is True


def may_reason(block: Mapping[str, Any]) -> bool:
    """Whether AI systems may reason over the data in several steps: only where it says ``true``."""
    return block.get("canReason") is True


def must_delete(block: Mapping[str, Any]) -> bool:
    """Whether the data has to be deleted: unless ``requireDeletion`` says ``false``."""
    return mapping_at(block, "retentionPolicy").get("requireDeletion") is not False


def default_said(block: Mapping[str, Any], word: str) -> Optional[str]:
    """What a person reads when FLUID's default counts for ``word``: ``canStore``, ``canReason``
    or ``retentionPolicy.requireDeletion``. ``None`` where the block writes ``true`` or
    ``false``."""
    *above, key = word.split(".")
    value = mapping_at(block, *above).get(key)
    if isinstance(value, bool):
        return None
    missing = (
        f"agentPolicy does not say {word}"
        if value is None
        else f"agentPolicy.{word} is not true or false"
    )
    return f"{missing}, so FLUID's default counts: {'yes' if _DEFAULTS[word] else 'no'}"


def agent_policy_hints(block: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The three answers for a block, each marked as the contract's or as FLUID's default."""
    answers = (
        ("canStore", "canStore", may_store(block)),
        ("canReason", "canReason", may_reason(block)),
        ("requireDeletion", "retentionPolicy.requireDeletion", must_delete(block)),
    )
    return {
        name: {
            "value": value,
            "source": "contract" if default_said(block, word) is None else "FLUID default",
        }
        for name, word, value in answers
    }


@dataclass
class AgentPolicyViolation:
    """Represents an agentPolicy validation issue."""

    severity: str  # "error", "warning", "info"
    message: str
    expose_id: Optional[str] = None
    policy_field: Optional[str] = None
    suggestion: Optional[str] = None


class AgentPolicyValidator:
    """Validates agentPolicy constraints in FLUID 0.7.1 contracts."""

    # Known AI/LLM models (extensible - this is for validation warnings)
    KNOWN_MODELS = {
        # OpenAI
        "gpt-4",
        "gpt-4-turbo",
        "gpt-4-32k",
        "gpt-3.5-turbo",
        "gpt-3.5-turbo-16k",
        # Anthropic Claude
        "claude-3-opus",
        "claude-3-sonnet",
        "claude-3-haiku",
        "claude-2.1",
        "claude-2",
        "claude-instant",
        # Google
        "gemini-pro",
        "gemini-ultra",
        "palm-2",
        # Meta Llama
        "llama-3-70b",
        "llama-3-8b",
        "llama-2-70b",
        "llama-2-13b",
        "llama-2-7b",
        # Mistral
        "mistral-large",
        "mistral-medium",
        "mistral-small",
        "mistral-tiny",
        # Other
        "cohere-command",
        "cohere-command-light",
    }

    # Valid use case types from FLUID 0.7.1 schema
    VALID_USE_CASES = {
        "inference",
        "reasoning",
        "analysis",
        "summarization",
        "classification",
        "embedding",
        "search",
        "qa",
        "code_generation",
        "fine_tuning",
        "training",
        "rag",
    }

    def validate(self, contract: Dict[str, Any]) -> Tuple[bool, List[AgentPolicyViolation]]:
        """
        Validate agentPolicy constraints.

        Returns:
            (is_valid, violations)
        """
        violations = []

        for expose in iter_exposes(contract):
            policy = expose.get("policy", {})
            agent_policy = policy.get("agentPolicy")

            if not agent_policy:
                continue  # No agentPolicy = no AI restrictions

            expose_id = expose.get("exposeId", "unknown")

            # Validate model lists
            self._validate_model_lists(agent_policy, expose_id, violations)

            # Validate use cases
            self._validate_use_cases(agent_policy, expose_id, violations)

            # Validate token limits
            self._validate_token_limits(agent_policy, expose_id, violations)

            # Validate retention policy
            self._validate_retention_policy(agent_policy, expose_id, violations)

            # Validate reasoning constraints
            self._validate_reasoning_constraints(agent_policy, expose_id, violations)

            # Validate mcp/agentPolicy coupling (NEW in v0.7.4) — warn when
            # the expose opts into the MCP gateway but agentPolicy
            # declares no model gate.
            self._validate_agent_port(expose, agent_policy, expose_id, violations)

        # All agentPolicy violations are errors or warnings, not blockers by default
        has_errors = any(v.severity == "error" for v in violations)
        is_valid = not has_errors

        return is_valid, violations

    def _validate_model_lists(
        self, agent_policy: Dict[str, Any], expose_id: str, violations: List[AgentPolicyViolation]
    ) -> None:
        """Validate allowedModels and deniedModels."""
        allowed_models = agent_policy.get("allowedModels", [])
        denied_models = agent_policy.get("deniedModels", [])

        # Check 1: Model conflicts (same model in both lists)
        conflicts = set(allowed_models) & set(denied_models)
        if conflicts:
            violations.append(
                AgentPolicyViolation(
                    severity="error",
                    message=f"Models appear in both allowedModels and deniedModels: {', '.join(conflicts)}",
                    expose_id=expose_id,
                    policy_field="allowedModels/deniedModels",
                    suggestion="Remove duplicates from one of the lists",
                )
            )

        # Check 2: Unknown models (warning only - allows custom/future models)
        all_specified_models = set(allowed_models + denied_models)
        unknown_models = all_specified_models - self.KNOWN_MODELS
        if unknown_models:
            violations.append(
                AgentPolicyViolation(
                    severity="info",
                    message=f"Unknown/custom AI models specified: {', '.join(unknown_models)}",
                    expose_id=expose_id,
                    policy_field="allowedModels/deniedModels",
                    suggestion="Verify model names are correct (custom models are allowed)",
                )
            )

    def _validate_use_cases(
        self, agent_policy: Dict[str, Any], expose_id: str, violations: List[AgentPolicyViolation]
    ) -> None:
        """Validate allowedUseCases and deniedUseCases."""
        allowed_cases = agent_policy.get("allowedUseCases", [])
        denied_cases = agent_policy.get("deniedUseCases", [])

        # Check 1: Use case conflicts
        case_conflicts = set(allowed_cases) & set(denied_cases)
        if case_conflicts:
            violations.append(
                AgentPolicyViolation(
                    severity="error",
                    message=f"Use cases in both allowed and denied lists: {', '.join(case_conflicts)}",
                    expose_id=expose_id,
                    policy_field="allowedUseCases/deniedUseCases",
                    suggestion="Remove duplicates from one of the lists",
                )
            )

        # Check 2: Invalid use case names
        all_cases = set(allowed_cases + denied_cases)
        invalid_cases = all_cases - self.VALID_USE_CASES
        if invalid_cases:
            violations.append(
                AgentPolicyViolation(
                    severity="error",
                    message=f"Invalid use case names: {', '.join(invalid_cases)}",
                    expose_id=expose_id,
                    policy_field="allowedUseCases/deniedUseCases",
                    suggestion=f"Valid use cases: {', '.join(sorted(self.VALID_USE_CASES))}",
                )
            )

    def _validate_token_limits(
        self, agent_policy: Dict[str, Any], expose_id: str, violations: List[AgentPolicyViolation]
    ) -> None:
        """Validate token limit constraints."""
        max_tokens_per_request = agent_policy.get("maxTokensPerRequest")
        max_tokens_per_day = agent_policy.get("maxTokensPerDay")

        # Check: Per-request limit must be <= daily limit
        if max_tokens_per_request and max_tokens_per_day:
            if max_tokens_per_request > max_tokens_per_day:
                violations.append(
                    AgentPolicyViolation(
                        severity="error",
                        message=f"maxTokensPerRequest ({max_tokens_per_request}) exceeds maxTokensPerDay ({max_tokens_per_day})",
                        expose_id=expose_id,
                        policy_field="maxTokensPerRequest",
                        suggestion="Daily limit must be >= per-request limit",
                    )
                )

        # Warn about very small limits
        if max_tokens_per_request and max_tokens_per_request < 100:
            violations.append(
                AgentPolicyViolation(
                    severity="warning",
                    message=f"Very low maxTokensPerRequest ({max_tokens_per_request}) may limit AI functionality",
                    expose_id=expose_id,
                    policy_field="maxTokensPerRequest",
                    suggestion="Consider if this limit is intentional",
                )
            )

    def _validate_retention_policy(
        self, agent_policy: Dict[str, Any], expose_id: str, violations: List[AgentPolicyViolation]
    ) -> None:
        """Validate retention policy constraints."""
        retention_policy = mapping_at(agent_policy, "retentionPolicy")
        max_retention_days = retention_policy.get("maxRetentionDays")

        # Check 1: Storage disabled but retention policy allows storage
        if not may_store(agent_policy) and max_retention_days and max_retention_days > 0:
            default = default_said(agent_policy, "canStore")
            violations.append(
                AgentPolicyViolation(
                    severity="warning",
                    message=(
                        f"retentionPolicy allows data storage, but {default}"
                        if default
                        else "canStore=false but retentionPolicy allows data storage"
                    ),
                    expose_id=expose_id,
                    policy_field="canStore/retentionPolicy",
                    suggestion=(
                        "Write canStore: true where storing is allowed, or take the days away "
                        "(maxRetentionDays)"
                        if default
                        else "Set maxRetentionDays=0 for ephemeral processing when canStore=false"
                    ),
                )
            )

        # Check 2: Deletion required but no retention limit. Only where somebody wrote the
        # word: said of the default, every block without days would get the line.
        written = retention_policy.get("requireDeletion") is True
        if written and (not max_retention_days or max_retention_days == 0):
            violations.append(
                AgentPolicyViolation(
                    severity="info",
                    message="requireDeletion=true with maxRetentionDays=0 enforces immediate deletion",
                    expose_id=expose_id,
                    policy_field="retentionPolicy",
                    suggestion="This is valid for zero-retention policies",
                )
            )

    def _validate_reasoning_constraints(
        self, agent_policy: Dict[str, Any], expose_id: str, violations: List[AgentPolicyViolation]
    ) -> None:
        """Validate reasoning-related constraints."""
        allowed_cases = agent_policy.get("allowedUseCases", [])

        # Check: canReason=false but reasoning in allowed use cases
        if not may_reason(agent_policy) and "reasoning" in allowed_cases:
            default = default_said(agent_policy, "canReason")
            violations.append(
                AgentPolicyViolation(
                    severity="warning",
                    message=(
                        f"'reasoning' is in allowedUseCases, but {default}"
                        if default
                        else "canReason=false but 'reasoning' is in allowedUseCases"
                    ),
                    expose_id=expose_id,
                    policy_field="canReason",
                    suggestion=(
                        "Write canReason: true, or remove 'reasoning' from allowedUseCases"
                        if default
                        else "Remove 'reasoning' from allowedUseCases or set canReason=true"
                    ),
                )
            )

    def _validate_agent_port(
        self,
        expose: Dict[str, Any],
        agent_policy: Dict[str, Any],
        expose_id: str,
        violations: List[AgentPolicyViolation],
    ) -> None:
        """Warn when an expose opts into the MCP gateway but
        agentPolicy declares no model-level gate.

        An ``expose.mcp`` block opts the expose into runtime enforcement
        at
        :class:`fluid_build.output_ports.mcp.policy.OutputPortPolicy`.
        Without ``allowedModels`` or ``deniedModels`` the gate is
        permissive — the operator's intent to govern who reads the
        data is silently defeated. Surface that as a warning so the
        contract author sees it before the data product ships.
        """
        opts_into_mcp = bool(expose.get("mcp"))
        if not opts_into_mcp:
            return
        has_model_gate = bool(agent_policy.get("allowedModels") or agent_policy.get("deniedModels"))
        if not has_model_gate:
            violations.append(
                AgentPolicyViolation(
                    severity="warning",
                    message=(
                        "Expose opts into the MCP gateway (`mcp` block) but "
                        "agentPolicy declares neither allowedModels nor "
                        "deniedModels. The runtime gate will accept any "
                        "model; the contract's intent to govern downstream "
                        "LLM access is silently lost."
                    ),
                    expose_id=expose_id,
                    policy_field="mcp/agentPolicy",
                    suggestion=(
                        "Add agentPolicy.allowedModels (e.g. "
                        "['claude-haiku', 'gpt-4o-mini']) or "
                        "agentPolicy.deniedModels to the expose."
                    ),
                )
            )


def validate_agent_policy(contract: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """
    Convenience function for CLI integration.

    Returns:
        (is_valid, messages)
    """
    validator = AgentPolicyValidator()
    is_valid, violations = validator.validate(contract)

    messages = []
    for v in violations:
        prefix = "❌" if v.severity == "error" else "⚠️" if v.severity == "warning" else "ℹ️"
        msg = f"{prefix} [{v.expose_id}] {v.message}"
        if v.suggestion:
            msg += f"\n   💡 {v.suggestion}"
        messages.append(msg)

    return is_valid, messages


def is_model_allowed(agent_policy: Dict[str, Any], model: str) -> bool:
    """
    Check if a specific AI model is allowed by the policy.

    Args:
        agent_policy: The agentPolicy dict
        model: Model identifier (e.g., "gpt-4")

    Returns:
        True if model is allowed, False otherwise
    """
    allowed_models = agent_policy.get("allowedModels", [])
    denied_models = agent_policy.get("deniedModels", [])

    # If denied explicitly, not allowed
    if model in denied_models:
        return False

    # If allowlist exists and model not in it, not allowed
    if allowed_models and model not in allowed_models:
        return False

    # Otherwise allowed
    return True


def is_use_case_allowed(agent_policy: Dict[str, Any], use_case: str) -> bool:
    """
    Check if a specific use case is allowed by the policy.

    Args:
        agent_policy: The agentPolicy dict
        use_case: Use case type (e.g., "inference", "training")

    Returns:
        True if use case is allowed, False otherwise
    """
    allowed_cases = agent_policy.get("allowedUseCases", [])
    denied_cases = agent_policy.get("deniedUseCases", [])

    # If denied explicitly, not allowed
    if use_case in denied_cases:
        return False

    # If allowlist exists and use case not in it, not allowed
    if allowed_cases and use_case not in allowed_cases:
        return False

    # Otherwise allowed
    return True
