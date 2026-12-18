# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Access-control policy for the consumer-side MCP output-port server.

The output-port server is distinct from the authoring-side ``fluid mcp
serve`` (whose policy lives in :mod:`fluid_build.cli.mcp`). Authoring
mutates filesystem paths and store namespaces; the consumer-side
server queries production data, so its threat model and policy
surface differ:

* No writable filesystem roots — the server is read-only against the
  underlying engine and never writes consumer-supplied paths.
* No store namespaces — there is no logical/sidecar to mutate.
* New surface: ``allow_free_form_sql`` (default OFF) gates the
  free-form ``query_sql`` tool; without it, callers must use the
  predeclared semantic ``query`` tool.
* New surface: ``max_sample_rows`` (default 100) caps the row count
  any single ``sample`` call can return.
* Reused: ``allowed_tools`` / ``denied_tools`` / ``readable_paths``
  carry the same semantics as the authoring server so operators can
  apply consistent policies across both surfaces.

Column-level masking comes from ``expose.policy.authz.columnRestrictions``
inside the contract — it is not a server-side policy field, because the
restrictions belong to the data product, not the runtime.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from fluid_build.policy.decision import Decision, EffectivePolicy
from fluid_build.policy.decision import as_tuple as _as_tuple
from fluid_build.policy.decision import decide as _decide
from fluid_build.policy.decision import policy_digest as _policy_digest
from fluid_build.policy.sovereignty import derive_caller_jurisdictions


@dataclass(frozen=True)
class OutputPortPolicy:
    """Consumer-side MCP server policy.

    ``allowed_tools = None`` means "all tools allowed"; an empty tuple
    means "no tools allowed" — useful when an operator wants the
    server to advertise itself but reject every call (e.g. during a
    change freeze).

    Defaults are conservative: every option that could widen the
    server's surface is OFF until explicitly enabled.
    """

    read_only: bool = True
    """Reject any tool that mutates the underlying engine.

    All Phase-1 tools are read-only by design; this flag is reserved
    for forward-compat with future write tools and for symmetry with
    the authoring server. Default ``True`` so that any future write
    tool stays disabled until the operator opts in.
    """

    allowed_tools: Optional[Tuple[str, ...]] = None
    """Allowlist of tool names; ``None`` allows every advertised tool.

    Tools not in the allowlist are also hidden from ``tools/list`` so
    upstream agents (Claude Code, Cursor) do not advertise calls
    doomed to fail.
    """

    denied_tools: Tuple[str, ...] = ()
    """Blocklist of tool names. Evaluated before ``allowed_tools`` so
    denial wins."""

    readable_paths: Tuple[Path, ...] = field(default_factory=lambda: (Path.cwd().resolve(),))
    """Filesystem roots the server may read from.

    Today the only path-based read is the contract YAML itself; the
    consumer-side server never opens caller-supplied paths. The field
    exists to keep the policy shape symmetric with authoring and to
    leave room for future tools (e.g. an OpenAPI doc resolver).
    """

    allow_free_form_sql: bool = False
    """Permit the optional ``query_sql`` tool to execute caller-
    supplied SQL.

    Default OFF because free-form SQL bypasses the semantic-layer
    safety net (predeclared measures + dimensions). When ON, the
    query compiler still calls
    :func:`fluid_build.providers._sql_safety.validate_sql_expression_allowlist`
    on every untrusted string, so the surface is bounded but wider.

    Operators should leave this OFF for LLM-driven agents and only
    enable it for trusted internal copilots that have to handle
    ad-hoc analyst questions.
    """

    max_sample_rows: int = 100
    """Hard cap for the ``sample`` tool's row count.

    A consumer can request fewer rows but never more. Defends against
    a curious agent that asks for ``limit: 100_000_000`` against a
    petabyte-scale lake. Default ``100`` is enough for "show me what
    this looks like" without exposing meaningful data volumes.
    """

    expose_id: Optional[str] = None
    """The exposeId this server is bound to.

    Phase-1 servers are single-expose. Phase-2 will widen this to
    ``Optional[Tuple[str, ...]]`` so one server can multiplex many
    exposes; the field is named in singular form today and migrates
    cleanly.
    """

    contract_path: Optional[Path] = None
    """Absolute path to the FLUID contract this server was started
    against.

    Used for audit logging and for the ``describe`` tool's
    ``contract_path`` reference. The path is resolved at startup, so
    a working-directory change later does not invalidate it.
    """

    # ------------------------------------------------------------------
    # NEW in v0.7.4 — agentPolicy runtime enforcement (model + use-case
    # gates). These fields make the previously dead-code helpers in
    # :mod:`fluid_build.policy.agent_policy` load-bearing: the gateway
    # populates them from ``expose.policy.agentPolicy`` (with optional
    # CLI overrides) and ``check_tool_call`` evaluates every request.
    # ------------------------------------------------------------------

    allowed_models: Optional[Tuple[str, ...]] = None
    """Allowlist of caller model ids; ``None`` means no allowlist."""

    denied_models: Tuple[str, ...] = ()
    """Denylist of caller model ids. Evaluated before allowed_models so
    denial wins even when a model also appears in the allowlist."""

    allowed_use_cases: Optional[Tuple[str, ...]] = None
    """Allowlist of declared use cases; ``None`` means no allowlist."""

    denied_use_cases: Tuple[str, ...] = ()
    """Denylist of declared use cases. Evaluated before
    allowed_use_cases so denial wins."""

    allowed_caller_jurisdictions: Optional[Tuple[str, ...]] = None
    """Jurisdictions a caller may be in, from the contract's root ``sovereignty``.

    ``None`` means no constraint, and the gate is inert — which is every
    contract that has not pinned a jurisdiction.

    LIVE. ``_build_policy`` passes the root contract, so a contract that pins
    ``sovereignty.jurisdiction`` without permitting cross-border transfer
    constrains who may call the gateway, not merely where it provisions.

    The claim is supplied by
    ``OutputPortMcpServer._resolve_verified_jurisdiction``, which reads the
    cryptographically verified channel (``request.scope["fluid_auth_attrs"]``)
    and never the caller's self-attested ``clientInfo``. That asymmetry is
    deliberate and is the control: everywhere else in this server
    self-attestation still binds when no auth is configured, and a jurisdiction
    that a client could type would be no gate at all.

    The HTTP auth gate (``fluid_build._mcp_http``) writes that map after it
    authenticates a request, and a jurisdiction lands in it only from a
    validated JWT claim mapped to ``jurisdiction``. No other deployment can
    satisfy such a rule, so ``_jurisdiction_gate_unsatisfiable`` refuses each
    at startup rather than denying every call one at a time: stdio, which
    carries no headers; HTTP with auth off, where the middleware short-circuits
    before stamping anything; HTTP with a shared token, which carries no
    claims; and JWT auth whose claim mapping sends nothing to ``jurisdiction``.

    A correction worth leaving visible, because it changed what got built: an
    earlier version of this note claimed the blocker was that no HTTP transport
    was wired to the CLI. That was false — ``serve --transport http`` has
    existed all along, and ``_transport.run`` dispatches to
    :func:`run_http_async`. The real gap was the missing identity producer,
    which is what this now supplies.
    """

    policy_source: str = "default"
    """Where the policy came from — ``contract``, ``cli``, or
    ``default``. Surfaced on audit events so operators can tell
    whether the runtime gate reflected the contract author's intent
    or an operational override."""

    def is_tool_allowed(self, tool: str) -> bool:
        """True iff ``tool`` is currently dispatchable by this policy."""
        if tool in self.denied_tools:
            return False
        if self.allowed_tools is None:
            return True
        return tool in self.allowed_tools

    def is_model_allowed(self, model_id: Optional[str]) -> Tuple[bool, Optional[str]]:
        """Evaluate the model gate. Returns ``(allowed, deny_reason)``.

        Fail-closed when ``model_id`` is missing AND the contract (or an
        operator flag) declared something to enforce — without identity
        the gate cannot make a decision and silently allowing would
        defeat the agentPolicy contract.

        When NEITHER an allowlist nor a denylist exists the gate is inert
        and a missing identity passes, mirroring
        :meth:`is_use_case_allowed`. Model identity is not part of the MCP
        spec: the ``initialize`` request's ``Implementation`` object
        carries ``{name, version}`` only, and the gateway reads the model
        from a NON-STANDARD ``model`` field the gateway itself invented.
        Denying unconditionally therefore refused every call — ``describe``
        included — from every spec-compliant client (Claude Code, Cursor,
        the MCP Inspector the docs tell you to use), on contracts with no
        ``agentPolicy`` block at all, while ``doctor`` and ``tools/list``
        still reported the server healthy. A contract that declares a
        model allowlist or denylist still hard-denies an unidentified
        caller: the denylist is included in that test because otherwise a
        denied model would slip the gate simply by omitting the field.
        """
        if not model_id:
            if self.allowed_models is None and not self.denied_models:
                return True, None
            return False, "missing-model-identity"
        if model_id in self.denied_models:
            return False, "in-deniedModels"
        if self.allowed_models is not None and model_id not in self.allowed_models:
            return False, "not-in-allowedModels"
        return True, None

    def is_use_case_allowed(self, use_case: Optional[str]) -> Tuple[bool, Optional[str]]:
        """Evaluate the use-case gate. Returns ``(allowed, deny_reason)``.

        Use-case is optional in the protocol; when absent we let the
        request through (model gate is the harder constraint).
        Operators who want a strict use-case check should set
        ``allowed_use_cases`` to a non-empty tuple AND configure
        clients to declare a use case at ``initialize``.
        """
        if not use_case:
            # No declared use-case + no allowlist = pass; but if an
            # allowlist exists, missing use-case is a hard deny so
            # the operator can't accidentally bypass the gate.
            if self.allowed_use_cases is not None:
                return False, "missing-use-case-with-allowlist"
            return True, None
        if use_case in self.denied_use_cases:
            return False, "in-deniedUseCases"
        if self.allowed_use_cases is not None and use_case not in self.allowed_use_cases:
            return False, "not-in-allowedUseCases"
        return True, None

    def check_tool_call(
        self,
        *,
        tool: str,
        model_id: Optional[str],
        use_case: Optional[str],
        caller_jurisdiction: Optional[str] = None,
        caller_jurisdiction_verified: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """Composite gate evaluated on every ``tools/call`` request.

        Delegates to :func:`fluid_build.policy.decision.decide`, which owns the
        normative check order and the closed reason vocabulary. This method keeps
        the ``(allowed, reason_or_None)`` shape for existing callers; use
        :meth:`decision` when you need the policy digest too.

        The precedence documented here — tool > model denylist > use-case
        denylist > model allowlist > use-case allowlist — is now enforced rather
        than described. It previously was not: the body evaluated the whole model
        stage before the use-case stage, so a request whose model was merely
        absent from an allowlist AND whose use case was explicitly denied
        reported ``not-in-allowedModels``. The verdict was right; the reason
        contradicted this docstring. See ``CHECK_ORDER``.

        ``caller_jurisdiction`` must come from a cryptographically verified
        channel, and ``caller_jurisdiction_verified`` must say so. Both default
        to "absent and unverified", which is the safe reading for any caller
        that has not been taught to supply them: :func:`decide` discards an
        unverified claim before any rule runs, so passing a self-attested value
        cannot widen access — it is simply ignored.
        """
        return _as_tuple(
            self.decision(
                tool=tool,
                model_id=model_id,
                use_case=use_case,
                caller_jurisdiction=caller_jurisdiction,
                caller_jurisdiction_verified=caller_jurisdiction_verified,
            )
        )

    def to_effective_policy(self) -> EffectivePolicy:
        """The six rule lists this policy enforces, normalised for the decider."""
        return EffectivePolicy.of(
            allowed_tools=self.allowed_tools,
            denied_tools=self.denied_tools,
            allowed_models=self.allowed_models,
            denied_models=self.denied_models,
            allowed_use_cases=self.allowed_use_cases,
            denied_use_cases=self.denied_use_cases,
            allowed_caller_jurisdictions=self.allowed_caller_jurisdictions,
        )

    def policy_digest(self) -> str:
        """Stable identifier for the rules in force, for the audit record."""
        return _policy_digest(self.to_effective_policy())

    def decision(
        self,
        *,
        tool: Optional[str],
        model_id: Optional[str],
        use_case: Optional[str],
        caller_jurisdiction: Optional[str] = None,
        caller_jurisdiction_verified: bool = False,
    ) -> Decision:
        """Full decision — verdict, reason code and policy digest.

        Prefer this over :meth:`check_tool_call` when you intend to record why a
        call was refused: the tuple form throws the digest away, and a reason
        without the policy that produced it cannot be audited later.
        """
        return _decide(
            policy=self.to_effective_policy(),
            tool=tool,
            model_id=model_id,
            use_case=use_case,
            caller_jurisdiction=caller_jurisdiction,
            caller_jurisdiction_verified=caller_jurisdiction_verified,
        )

    @classmethod
    def from_contract_and_flags(
        cls,
        *,
        expose: Mapping[str, Any],
        contract: Optional[Mapping[str, Any]] = None,
        contract_path: Optional[Path] = None,
        # Existing tool-level overrides (preserved verbatim from the
        # cherry-picked CLI surface)
        read_only: bool = True,
        allowed_tools: Optional[Tuple[str, ...]] = None,
        denied_tools: Tuple[str, ...] = (),
        readable_paths: Optional[Tuple[Path, ...]] = None,
        allow_free_form_sql: bool = False,
        max_sample_rows: int = 100,
        # NEW in v0.7.4 — model + use-case overrides. CLI values
        # win over contract values when both are set; the policy_source
        # field records which won.
        cli_allowed_models: Optional[Tuple[str, ...]] = None,
        cli_denied_models: Optional[Tuple[str, ...]] = None,
        cli_allowed_use_cases: Optional[Tuple[str, ...]] = None,
        cli_denied_use_cases: Optional[Tuple[str, ...]] = None,
    ) -> "OutputPortPolicy":
        """Build a policy from an expose's ``agentPolicy`` block,
        optionally overridden by CLI flags.

        Reads ``expose.policy.agentPolicy`` for the four model/
        use-case fields. CLI flags, if provided, replace the contract
        values entirely (not merged) — the operator's override is
        meant to be intentional.
        """
        agent_policy = (expose.get("policy") or {}).get("agentPolicy") or {}

        # Caller-jurisdiction rules come from the contract ROOT, not the expose:
        # `sovereignty` is declared once per data product. Passing the root
        # contract is optional so every existing caller keeps compiling and
        # keeps getting an inert gate.
        allowed_caller_jurisdictions = (
            derive_caller_jurisdictions(contract) if contract is not None else None
        )

        contract_allowed_models = _maybe_tuple(agent_policy.get("allowedModels"))
        contract_denied_models = _coerce_tuple(agent_policy.get("deniedModels"))
        contract_allowed_use_cases = _maybe_tuple(agent_policy.get("allowedUseCases"))
        contract_denied_use_cases = _coerce_tuple(agent_policy.get("deniedUseCases"))

        used_cli = any(
            v is not None
            for v in (
                cli_allowed_models,
                cli_denied_models,
                cli_allowed_use_cases,
                cli_denied_use_cases,
            )
        )
        used_contract = bool(agent_policy)
        if used_cli:
            policy_source = "cli"
        elif used_contract:
            policy_source = "contract"
        else:
            policy_source = "default"

        if readable_paths is None:
            readable_paths = (Path.cwd().resolve(),)

        expose_id = expose.get("exposeId")
        return cls(
            read_only=read_only,
            allowed_tools=allowed_tools,
            denied_tools=denied_tools,
            readable_paths=readable_paths,
            allow_free_form_sql=allow_free_form_sql,
            max_sample_rows=max_sample_rows,
            expose_id=expose_id if isinstance(expose_id, str) else None,
            contract_path=contract_path,
            allowed_models=(
                cli_allowed_models if cli_allowed_models is not None else contract_allowed_models
            ),
            denied_models=(
                cli_denied_models if cli_denied_models is not None else contract_denied_models
            ),
            allowed_use_cases=(
                cli_allowed_use_cases
                if cli_allowed_use_cases is not None
                else contract_allowed_use_cases
            ),
            denied_use_cases=(
                cli_denied_use_cases
                if cli_denied_use_cases is not None
                else contract_denied_use_cases
            ),
            allowed_caller_jurisdictions=allowed_caller_jurisdictions,
            policy_source=policy_source,
        )


def audit_required(expose: Mapping[str, Any]) -> bool:
    """Whether the expose requires an audit record for every call it allows.

    The schema declares ``agentPolicy.auditRequired`` with ``"default": true``, so a block
    that is present and leaves the key out (or sets it to ``null``) requires the audit.
    Only an explicit ``false`` turns it off. An expose with no ``agentPolicy`` block has
    nothing to default and does not require it. Anything else counts as true, so a
    malformed block or setting fails closed: a block that is not a mapping, and any value
    of the key other than ``false``.
    """
    policy = expose.get("policy")
    agent_policy = policy.get("agentPolicy") if isinstance(policy, Mapping) else None
    if agent_policy is None:
        return False
    if not isinstance(agent_policy, Mapping):
        return True
    return agent_policy.get("auditRequired") is not False


def _maybe_tuple(value: Any) -> Optional[Tuple[str, ...]]:
    """Convert a list-or-None to a tuple-or-None, preserving the
    None vs empty distinction (None = no allowlist; () = empty
    allowlist that denies all)."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    return None


def _coerce_tuple(value: Any) -> Tuple[str, ...]:
    """Convert a list to a tuple; treat None and non-lists as empty."""
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    return ()


# The linkage to shared policy logic is now real rather than declared: the
# composite gate delegates to fluid_build.policy.decision.decide, which owns
# the check order and the reason vocabulary.
#
# What stood here was an import of agent_policy's is_model_allowed /
# is_use_case_allowed kept alive by `assert ... is not None`, under a comment
# claiming "any future change to the helpers' precedence ripples here
# automatically". It did not: the helpers were never called, this class
# reimplemented their logic, and the two could diverge silently — which is
# how the composite precedence came to contradict its own docstring. Those
# helpers remain the contract-VALIDATION path (fluid validate) and are
# deliberately not the runtime gate.
