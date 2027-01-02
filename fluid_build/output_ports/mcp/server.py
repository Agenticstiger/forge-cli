# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""SDK-bound consumer-side MCP output-port server.

Built on Anthropic's official Model Context Protocol Python SDK
(``mcp.server.lowlevel.Server``). The SDK handles JSON-RPC dispatch,
the protocol handshake, and the stdio wire — so this module focuses
on the forge-cli specifics:

1. **Tool surface** — ``describe`` / ``sample`` / ``query`` /
   gated ``query_sql``, derived from the bound expose's shape via
   :func:`derive_advertised_tools`.
2. **agentPolicy enforcement** — every ``tools/call`` evaluates
   :meth:`OutputPortPolicy.check_tool_call` against the caller's
   declared ``model_id`` / ``use_case`` (read from the MCP
   ``initialize`` handshake's ``clientInfo``). A deny returns an MCP
   error envelope instead of dispatching the tool.
3. **Audit trail** — every decision (allow + deny) writes a
   ``data_access`` event via
   :func:`fluid_build.copilot.store.audit_trail.write_audit_event`.

The lifespan API binds session state (model_id, use_case, contract,
expose, policy, driver) once at server start; tool handlers read it
through the SDK ``Context`` parameter. This replaces the prior
custom JSON-RPC dispatcher (~330 LOC of plumbing) with the SDK's
maintained protocol implementation.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Mapping, Optional, Tuple

import yaml

# Anthropic SDK — imported at module top so import failures surface
# clearly and so the server can't half-load. The package gate in
# fluid_build.output_ports.mcp.__init__ catches this case for callers
# that don't need the dispatcher (utility-only imports).
from mcp.server.lowlevel import Server  # noqa: E402
from mcp.types import (  # noqa: E402
    CallToolResult,
    EmbeddedResource,
    Resource,
    TextContent,
    Tool,
)

# Version-compat seam (SDK 1.x / 2.x): lowlevel registration + dual-name
# field reads route through fluid_build._mcp_compat — the only module
# allowed to branch on the SDK generation.
from fluid_build._mcp_compat import attr as _mcp_attr  # noqa: E402
from fluid_build._mcp_compat import build_lowlevel_server  # noqa: E402
from fluid_build.copilot.store.audit_trail import (
    rotate_audit_directory,
    write_audit_event,
)

# Tool-call bodies extracted to ``_handlers.py`` (the class kept thin
# delegating ``_tool_*`` methods). Imported as a module — not
# ``from _handlers import ...`` — so a test patching
# ``_handlers.tool_describe`` flows through to the delegation.
from . import (
    _handlers,  # noqa: E402
    _transport,  # noqa: E402
)
from ._expose_utils import (
    _annotate_engine_error,
    _jsonable,
    _summarise_arguments,
)
from ._model_view import (  # noqa: F401
    _CONNECTION_KEYS,
    _CREDENTIAL_NOUNS,
    _OMITTED,
    _binding_summary,
    _hides_value,
    _model_facing,
    _model_facing_walk,
)
from .auth import JURISDICTION_ATTR, MTLS_IDENTITY_ATTRS, PRINCIPAL_ATTR
from .drivers import EngineDriver, build_driver
from .policy import OutputPortPolicy, audit_required
from .query_compiler import QueryValidationError
from .tools import check_tool_permission, derive_advertised_tools

# NOTE: ``fluid_build.observability`` is imported LAZILY (inside the
# functions that use it), never at module top. Importing an
# ``observability`` submodule forces ``observability/__init__.py`` to
# run, which chains reporter → build_runners → cli/__init__ → back
# into ``observability`` — a circular import that only breaks when
# this module is imported before ``fluid_build.cli``. Deferring the
# import to call time sidesteps the cycle entirely; by the time any
# gateway method runs, both packages are fully initialised.


def _get_run_id() -> str:
    """Lazily resolve the cross-stage run-id. Returns "" on any
    failure so a missing observability extra never blocks the
    gateway."""
    try:
        from fluid_build.observability.run_id import get_or_create_run_id

        return get_or_create_run_id()
    except Exception:  # noqa: BLE001
        return ""


def _get_tracer():
    """Lazily resolve the OTel tracer. Returns None when tracing is
    disabled or the observability extra is absent — callers guard
    with a None check via :class:`_NoOpSpanCtx`."""
    try:
        from fluid_build.observability.tracing import _get_tracer as _resolve

        return _resolve()
    except Exception:  # noqa: BLE001
        return None


SERVER_NAME = "forge-cli-output-port-mcp"
SERVER_VERSION = "0.3.0"
DEFAULT_QUERY_TIMEOUT_SECONDS = 60.0

# Sliding-window rate limit defaults. Operators tune via
# FLUID_MCP_RATE_LIMIT (calls) and FLUID_MCP_RATE_WINDOW_SECONDS.
# Defaults: 60 reads / 60 seconds — friendly for interactive
# Claude/Cursor use, defends against runaway tool-call loops.
# Set FLUID_MCP_RATE_LIMIT=0 to disable.
DEFAULT_RATE_LIMIT_CALLS = int(os.environ.get("FLUID_MCP_RATE_LIMIT", "60"))
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = float(os.environ.get("FLUID_MCP_RATE_WINDOW_SECONDS", "60"))

# Backpressure: max concurrent in-flight tool calls per gateway
# process. Prevents a runaway agent from saturating the engine
# connection pool. Set 0 to disable.
DEFAULT_MAX_CONCURRENCY = int(os.environ.get("FLUID_MCP_MAX_CONCURRENCY", "8"))

# Circuit breaker (sliding-window, optional Redis fleet backend) is
# physically extracted to ``_circuit.py`` — it crossed the >1500-LOC
# "extract to natural seams" threshold. Re-imported here so
# ``from fluid_build.output_ports.mcp.server import _CircuitBreaker``
# (tests/output_ports/test_pii_audit_circuit_token.py) keeps resolving.
# ``_CircuitBreaker`` is instantiated below; the DEFAULT_CIRCUIT_*
# constants are re-exported (not used here) for API stability so
# ``from ...server import DEFAULT_CIRCUIT_THRESHOLD`` keeps resolving.
# F401 is intentional on the re-exported constants.
from ._circuit import (  # noqa: E402,F401
    DEFAULT_CIRCUIT_COOLDOWN_SECONDS,
    DEFAULT_CIRCUIT_THRESHOLD,
    DEFAULT_CIRCUIT_WINDOW_SECONDS,
    EngineBusy,
    _CircuitBreaker,
    is_engine_failure,
)


def _error_result(payload: Mapping[str, Any]) -> CallToolResult:
    """Wrap an error envelope in a ``CallToolResult`` with ``isError``.

    Per the MCP spec a failed tool execution is reported INSIDE the
    result with ``isError: true`` (JSON-RPC errors are reserved for
    protocol-level failures), so the calling agent loop can branch on it
    and the model can see what went wrong. Every gateway refusal —
    agentPolicy denial, rate limit, circuit-open, token budget,
    tool-not-allowed, unknown tool, input validation, engine failure —
    used to come back as a plain content list, which the SDK turns into
    ``isError: false``: an agent framework that branches on ``isError``
    read a policy denial as a successful result and fed the error JSON to
    the model as data.

    The body stays the same JSON envelope callers already parse, so this
    only ADDS the error signal.
    """
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(dict(payload), indent=2, default=str))],
        isError=True,
    )


# ---------------------------------------------------------------------
# Session state — bound once at lifespan start, read on every tool call
# ---------------------------------------------------------------------


@dataclass
class SessionState:
    """Per-server state shared across tool handlers via the MCP
    ``Context`` lifespan slot.

    A new server is started per ``stdio_server()`` invocation, so
    one ``SessionState`` corresponds to one operator-supplied
    contract + expose + policy. The ``model_id`` and ``use_case``
    fields are mutated on the first ``initialize`` call (we read
    them from ``clientInfo``) and stay bound for the rest of the
    session — the MCP protocol does not promise per-request
    identity, so per-request rebinding would race.
    """

    contract: Mapping[str, Any]
    expose: Mapping[str, Any]
    policy: OutputPortPolicy
    logger: logging.Logger
    driver: Optional[EngineDriver] = None
    model_id: Optional[str] = None
    use_case: Optional[str] = None
    # Fallback caller attributes for handlers called without a per-request
    # identity (tests, legacy callers). The server always passes the identity
    # :meth:`OutputPortMcpServer._resolve_request_identity` resolved for the
    # request, which is what ``policy.authz.rowFilters`` is enforced against.
    caller_attributes: Dict[str, Any] = field(default_factory=dict)
    query_timeout_seconds: float = DEFAULT_QUERY_TIMEOUT_SECONDS
    # Cross-stage correlation id (auto-stamped onto OTel spans + audit
    # events; stable across the gateway lifetime). Mirrors the same
    # contract every other forge-cli CLI stage already honours.
    run_id: str = field(default="")
    # Sliding-window rate limit. When ``rate_limit_calls`` is 0 the gate
    # is disabled.
    rate_limit_calls: int = DEFAULT_RATE_LIMIT_CALLS
    rate_limit_window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS
    # Monotonic-clock timestamps of recent calls (the sliding window).
    # See :meth:`check_rate_limit`. Typed ``Any`` to keep the dataclass
    # default trivial; the real runtime type is ``deque[float]``.
    _rate_window: Optional[Any] = None
    # In-flight tool-call count INCLUDING calls queued behind the
    # concurrency semaphore; used by graceful-shutdown to drain so
    # nothing is dropped on SIGTERM.
    _in_flight: int = 0
    # Actively-dispatching count — number of calls currently inside
    # the semaphore (i.e. running, not queued). Operators reading
    # OTel spans / metrics want this to size connection pools and
    # capacity-plan against the configured max_concurrency.
    _actively_dispatching: int = 0
    _shutdown_event: Optional[asyncio.Event] = None
    # Backpressure: an asyncio.Semaphore created lazily on first use
    # (must be inside the running loop). Limits how many tool calls
    # the gateway dispatches concurrently.
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    _concurrency_semaphore: Optional[asyncio.Semaphore] = None
    # Circuit breaker: per-driver-class. Trips on repeated engine
    # failures so a downstream outage doesn't pin every event-loop
    # slot waiting for a timeout.
    _circuit: _CircuitBreaker = field(default_factory=_CircuitBreaker)
    # Token-cap counters for agentPolicy.maxTokensPerRequest and
    # maxTokensPerDay enforcement. Token = approximate string-length
    # / 4 of the JSON-serialised response payload (cheap heuristic
    # that matches Anthropic / OpenAI billing within 20%; precise
    # tokeniser would add tiktoken dep without changing the gate
    # outcome at typical contract caps).
    _tokens_today: int = 0
    # Window start MUST default to "now", not 0.0 — time.monotonic()
    # returns a large arbitrary value, so a 0.0 default would make
    # the very first check_token_budget() see ``now - 0.0`` >> the
    # 24h window and wipe the counter before it was ever read.
    _tokens_today_window_start: float = field(default_factory=time.monotonic)
    # Daily window resets at 24-hour boundaries (rolling, not
    # calendar-day, so the gate doesn't reset at midnight in a
    # different timezone than the operator expected).
    _DAILY_WINDOW_SECONDS: int = 86400
    # Held while the driver is built: the first calls run in threads of their
    # own, and each would build one.
    _building_driver: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    def get_driver(self) -> EngineDriver:
        """Lazy driver build — defers cloud SDK loads until the first
        actual data tool fires, so ``describe`` / ``get_policy``
        keep working when credentials are missing."""
        with self._building_driver:
            if self.driver is None:
                self.driver = build_driver(
                    expose=self.expose,
                    contract=self.contract,
                    logger=self.logger,
                    # The ``--readable-paths`` allowlist lives on the policy and
                    # MUST reach the driver: the file-backed drivers gate
                    # the files a binding names (``path``, ``dbFile``, ``attach``) against
                    # it. Omitting it here left the sandbox unarmed — a served
                    # contract could point ``path`` at any host file and the
                    # ``sample`` / ``query`` tools returned its contents.
                    readable_paths=self.policy.readable_paths,
                )
                self.driver.statement_timeout_seconds = self.query_timeout_seconds
                if self.policy.contract_path is not None:
                    self.driver.contract_dir = Path(self.policy.contract_path).resolve().parent
            return self.driver

    def close_driver(self) -> None:
        """Call the driver's close() method (now a first-class part
        of the EngineDriver contract). Idempotent — calling twice
        is a no-op."""
        if self.driver is None:
            return
        try:
            self.driver.close()
            self.logger.debug("output_port_driver_closed")
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("output_port_driver_close_failed: %s", exc)
        self.driver = None

    def check_rate_limit(self) -> tuple[bool, Optional[str]]:
        """Sliding-window rate-limit check. Returns
        ``(allowed, deny_reason)``. ``rate_limit_calls=0`` disables
        the gate.

        In-process single-replica sliding window over a monotonic-clock
        deque: O(1) amortised, no background thread, no dependency.

        (Previously this used PyrateLimiter's ``Limiter(InMemoryBucket)``.
        That spins up a background "leaker" thread per ``Limiter``
        instance; with a fresh ``SessionState`` per session those threads
        leaked without bound, and across a long-lived process the thread
        stacks exhaust virtual address space. A plain deque is the right
        tool for an in-process window — it removes the thread *and* the
        dependency. A Redis fleet backend was already dropped as
        speculative; if a multi-replica deployment ever needs shared
        limits, reintroduce a backend behind this same method.)
        """
        if self.rate_limit_calls <= 0:
            return True, None
        if self._rate_window is None:
            from collections import deque

            self._rate_window = deque()
        now = time.monotonic()
        cutoff = now - self.rate_limit_window_seconds
        window = self._rate_window
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= self.rate_limit_calls:
            return False, (
                f"rate-limit-exceeded ({self.rate_limit_calls} calls per "
                f"{self.rate_limit_window_seconds}s)"
            )
        window.append(now)
        return True, None

    def check_token_budget(self, estimated_tokens: int) -> tuple[bool, Optional[str]]:
        """Per-day token-budget check against
        ``agentPolicy.maxTokensPerDay``. ``maxTokensPerRequest`` is
        checked separately at the per-call site because it depends
        on the response payload size, which we only know after
        execute. Returns ``(allowed, deny_reason)``.

        The agentPolicy block on the expose is the source of truth.
        When the field is absent the budget is unbounded.
        """
        agent_policy = (self.expose.get("policy") or {}).get("agentPolicy") or {}
        max_per_day = agent_policy.get("maxTokensPerDay")
        if not isinstance(max_per_day, int) or max_per_day <= 0:
            return True, None
        # Roll the window if we've crossed the 24h boundary.
        now = time.monotonic()
        if now - self._tokens_today_window_start >= self._DAILY_WINDOW_SECONDS:
            self._tokens_today = 0
            self._tokens_today_window_start = now
        if self._tokens_today + estimated_tokens > max_per_day:
            return False, (
                f"token-budget-exceeded (would consume "
                f"{self._tokens_today + estimated_tokens} > {max_per_day} "
                "maxTokensPerDay)"
            )
        return True, None

    def record_tokens(self, n: int) -> None:
        """Add ``n`` tokens to the daily counter after a successful
        tool dispatch."""
        if n > 0:
            self._tokens_today += n

    def get_concurrency_semaphore(self) -> Optional[asyncio.Semaphore]:
        """Lazily build the concurrency semaphore inside the running
        loop. ``max_concurrency=0`` disables the gate."""
        if self.max_concurrency <= 0:
            return None
        if self._concurrency_semaphore is None:
            self._concurrency_semaphore = asyncio.Semaphore(self.max_concurrency)
        return self._concurrency_semaphore


# ---------------------------------------------------------------------
# Public class — the SDK-bound replacement for OutputPortMcpServer
# ---------------------------------------------------------------------


class OutputPortMcpServer:
    """SDK-bound MCP server bound to one expose.

    Public surface intentionally narrow — instantiate, then call
    :meth:`run` on an asyncio event loop. The class wraps
    :class:`mcp.server.lowlevel.Server` so callers who want to reuse
    the dispatch loop (e.g. for another transport) can subclass
    cleanly.
    """

    def __init__(
        self,
        *,
        contract: Mapping[str, Any],
        expose: Mapping[str, Any],
        policy: OutputPortPolicy,
        logger: Optional[logging.Logger] = None,
        query_timeout_seconds: float = DEFAULT_QUERY_TIMEOUT_SECONDS,
        rate_limit_calls: int = DEFAULT_RATE_LIMIT_CALLS,
        rate_limit_window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        # Auto-resolve the run_id so audit events + OTel spans
        # share the same correlation token as every other forge-cli
        # CLI stage that the operator runs against the same workspace.
        # ``_get_run_id`` is itself lazy + exception-safe (deferred
        # observability import to dodge the cli↔observability cycle).
        run_id = _get_run_id()
        contract, expose = _for_engines(contract, expose)
        self.state = SessionState(
            contract=contract,
            expose=expose,
            policy=policy,
            logger=logger or logging.getLogger("fluid.output_port.mcp.server"),
            query_timeout_seconds=query_timeout_seconds,
            run_id=run_id,
            rate_limit_calls=rate_limit_calls,
            rate_limit_window_seconds=rate_limit_window_seconds,
        )
        # Build the SDK Server with our session as lifespan context.
        # The ``lifespan`` callback yields the SessionState; tool
        # handlers retrieve it via ctx.request_context.lifespan_context.
        # Driver close fires on lifespan exit so cloud connection
        # pools (snowflake-connector, bigquery client) don't leak
        # across server restarts.
        state = self.state

        @asynccontextmanager
        async def _lifespan(_srv: "Server") -> AsyncIterator[SessionState]:
            state._shutdown_event = asyncio.Event()
            try:
                yield state
            finally:
                # Drain any in-flight tool calls before tearing down
                # the driver so we don't yank the connection out
                # from under an active query.
                deadline = time.monotonic() + 5.0
                while state._in_flight > 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                state.close_driver()

        self.server: Server = self._build_server(_lifespan)

    def _build_server(self, lifespan: Any) -> Server:
        """Build the lowlevel server through the version-compat factory.

        Handlers are defined as closures with a version-neutral signature and
        handed to ``fluid_build._mcp_compat.build_lowlevel_server``, which
        registers them via decorators on SDK 1.x and via ``on_*`` constructor
        kwargs on 2.x. ``_call_tool`` receives the version-native request
        context as its first parameter (v1: the ``server.request_context``
        property value, read by the compat adapter; v2: the handler-passed
        ``ServerRequestContext``) — both expose ``.session`` and ``.request``,
        which is all identity resolution reads.
        """

        async def _list_tools() -> List[Tool]:
            return _render_tools(self.state.expose, self.state.policy)

        async def _list_resources() -> List[Resource]:
            return _render_resources(
                contract=self.state.contract,
                expose=self.state.expose,
                contract_path=self.state.policy.contract_path,
            )

        async def _read_resource(uri: str) -> str:
            return _read_resource_payload(
                uri=str(uri),
                contract=self.state.contract,
                expose=self.state.expose,
            )

        async def _call_tool(
            request_context: Any, name: str, arguments: Dict[str, Any]
        ) -> List[TextContent | EmbeddedResource] | CallToolResult:
            # Identity binding — resolved FRESH per request from the
            # request context (NOT cached on the shared SessionState).
            # On HTTP one process serves many concurrent clients
            # over one SessionState; caching the first client's identity
            # bled it onto every later client (wrong agentPolicy
            # model + wrong row-filter principal). The MCP protocol
            # guarantees initialize precedes any tools/call, so the SDK
            # has already received this client's clientInfo + auth attrs
            # by the time we get here.
            model_id, use_case, caller_attributes = self._resolve_request_identity(request_context)
            # Which layer authenticated this call (and, when a trusted proxy
            # forwarded one, which client certificate) — stamped on every
            # data_access record this call writes.
            audit_identity = _audit_identity(request_context)

            # Open an OTel span around the full tool-call path so
            # operators can correlate gateway traffic with the rest
            # of the forge-cli stage spans (apply / verify / publish).
            # Span name mirrors the existing ``fluid.<stage>`` pattern.
            tracer = _get_tracer()
            span_cm = (
                tracer.start_as_current_span("fluid.mcp.call_tool")
                if tracer is not None
                else _NoOpSpanCtx()
            )
            with span_cm as span:
                _set_span_attrs(
                    span,
                    {
                        "fluid.run_id": self.state.run_id,
                        "fluid.tool": name,
                        "fluid.expose_id": self._recorded_expose_id(),
                        "fluid.model_id": model_id or "<unbound>",
                        "fluid.use_case": use_case or "<unset>",
                        "fluid.policy_source": self.state.policy.policy_source,
                    },
                )

                # Sliding-window rate-limit gate. Fired BEFORE the
                # policy check so a buggy agent can't burn through
                # audit storage by hammering denied tools.
                rl_ok, rl_reason = self.state.check_rate_limit()
                if not rl_ok:
                    decision_payload = {
                        "tool": name,
                        "exposeId": self._recorded_expose_id(),
                        "modelId": model_id,
                        "useCase": use_case,
                        "decision": "deny",
                        "reason": rl_reason,
                        "policySource": "rate-limit",
                        "argumentSummary": _summarise_arguments(arguments),
                        "runId": self.state.run_id,
                    }
                    self._write_audit(decision_payload, identity=audit_identity)
                    _set_span_attrs(span, {"fluid.decision": "deny", "fluid.reason": rl_reason})
                    return _error_result(
                        {
                            "error": "RateLimitExceeded",
                            "tool": name,
                            "reason": rl_reason,
                            "message": (
                                "gateway rate limit hit; back off and retry. "
                                "Tune via FLUID_MCP_RATE_LIMIT / "
                                "FLUID_MCP_RATE_WINDOW_SECONDS."
                            ),
                        }
                    )

                decision_payload, allowed, reason = self._evaluate_policy(
                    tool_name=name,
                    arguments=arguments,
                    model_id=model_id,
                    use_case=use_case,
                    caller_jurisdiction=self._resolve_verified_jurisdiction(request_context),
                )
                audited = self._write_audit(decision_payload, identity=audit_identity)
                _set_span_attrs(
                    span,
                    {
                        "fluid.decision": "allow" if allowed else "deny",
                        "fluid.reason": reason or "",
                    },
                )
                if allowed and not audited and self._audit_required():
                    # The record that says this call was allowed is the one that could
                    # not be written, and the expose requires an audit trail: serve nothing.
                    _set_span_attrs(
                        span, {"fluid.decision": "deny", "fluid.reason": "audit-unavailable"}
                    )
                    return _error_result(
                        {
                            "error": "AuditUnavailable",
                            "tool": name,
                            "message": (
                                "agentPolicy.auditRequired is true (the schema default when the "
                                "key is left out) and the audit record "
                                "could not be written, so nothing was served. See the "
                                "gateway log (output_port_audit_write_failed)."
                            ),
                        }
                    )
                if not allowed:
                    return _error_result(
                        {
                            "error": "AgentPolicyDenied",
                            "tool": name,
                            "reason": reason,
                            "message": (
                                f"denied by agentPolicy ({reason}); "
                                "see audit trail for the full decision."
                            ),
                        }
                    )
                # Circuit-breaker fast-fail: if recent driver
                # failures tripped the breaker, refuse the call now
                # rather than queueing behind another doomed
                # connection attempt.
                if self.state._circuit.is_open():
                    self._write_audit(
                        {
                            "tool": name,
                            "exposeId": self._recorded_expose_id(),
                            "modelId": model_id,
                            "useCase": use_case,
                            "decision": "deny",
                            "reason": "circuit-open",
                            "policySource": "circuit-breaker",
                            "argumentSummary": _summarise_arguments(arguments),
                            "runId": self.state.run_id,
                        },
                        identity=audit_identity,
                    )
                    _set_span_attrs(
                        span, {"fluid.decision": "deny", "fluid.reason": "circuit-open"}
                    )
                    return _error_result(
                        {
                            "error": "CircuitOpen",
                            "tool": name,
                            "message": (
                                "engine circuit-breaker tripped after "
                                "repeated failures; cooling down. Tune "
                                "via FLUID_MCP_CIRCUIT_*."
                            ),
                        }
                    )

                # Per-day token-budget pre-check using a small
                # estimate (we don't know the exact response size
                # before execute; we top up after).
                ok_tokens, tok_reason = self.state.check_token_budget(estimated_tokens=64)
                if not ok_tokens:
                    self._write_audit(
                        {
                            "tool": name,
                            "exposeId": self._recorded_expose_id(),
                            "modelId": model_id,
                            "useCase": use_case,
                            "decision": "deny",
                            "reason": tok_reason,
                            "policySource": "token-budget",
                            "argumentSummary": _summarise_arguments(arguments),
                            "runId": self.state.run_id,
                        },
                        identity=audit_identity,
                    )
                    _set_span_attrs(
                        span, {"fluid.decision": "deny", "fluid.reason": tok_reason or ""}
                    )
                    return _error_result(
                        {
                            "error": "TokenBudgetExceeded",
                            "tool": name,
                            "reason": tok_reason,
                            "message": (
                                "agentPolicy.maxTokensPerDay exceeded; "
                                "back off until the daily window rolls."
                            ),
                        }
                    )

                # Backpressure: bound concurrent dispatches so a
                # runaway agent can't saturate the engine pool.
                # ``_in_flight`` includes queued calls (drain
                # semantics); ``_actively_dispatching`` is the
                # narrower count of calls currently executing
                # (operators size connection pools against this).
                semaphore = self.state.get_concurrency_semaphore()
                self.state._in_flight += 1
                try:
                    if semaphore is not None:
                        async with semaphore:
                            self.state._actively_dispatching += 1
                            try:
                                response = await self._dispatch_allowed_tool(
                                    name,
                                    arguments,
                                    caller_attributes=caller_attributes,
                                    audit_identity=audit_identity,
                                )
                            finally:
                                self.state._actively_dispatching = max(
                                    0, self.state._actively_dispatching - 1
                                )
                    else:
                        self.state._actively_dispatching += 1
                        try:
                            response = await self._dispatch_allowed_tool(
                                name,
                                arguments,
                                caller_attributes=caller_attributes,
                                audit_identity=audit_identity,
                            )
                        finally:
                            self.state._actively_dispatching = max(
                                0, self.state._actively_dispatching - 1
                            )
                    # Top up token-budget counter from the actual
                    # response size and check the per-request cap.
                    # ``response`` is either a bare content list (success)
                    # or a ``CallToolResult`` carrying ``isError`` (any
                    # refusal / failure), so read the blocks off both.
                    content_blocks = (
                        response.content if isinstance(response, CallToolResult) else response
                    )
                    response_size = sum(len(getattr(c, "text", "") or "") for c in content_blocks)
                    estimated_tokens = max(1, response_size // 4)
                    self.state.record_tokens(estimated_tokens)
                    agent_policy = (self.state.expose.get("policy") or {}).get("agentPolicy") or {}
                    max_per_request = agent_policy.get("maxTokensPerRequest")
                    if (
                        isinstance(max_per_request, int)
                        and max_per_request > 0
                        and estimated_tokens > max_per_request
                    ):
                        self._write_audit(
                            {
                                "tool": name,
                                "exposeId": self._recorded_expose_id(),
                                "modelId": model_id,
                                "useCase": use_case,
                                "decision": "deny",
                                "reason": (
                                    f"per-request-token-cap-exceeded "
                                    f"({estimated_tokens} > {max_per_request})"
                                ),
                                "policySource": "token-budget",
                                "argumentSummary": _summarise_arguments(arguments),
                                "runId": self.state.run_id,
                            },
                            identity=audit_identity,
                        )
                        return _error_result(
                            {
                                "error": "TokenBudgetExceeded",
                                "tool": name,
                                "reason": "per-request-cap",
                                "message": (
                                    "response would exceed "
                                    "agentPolicy.maxTokensPerRequest; "
                                    "narrow your query (smaller LIMIT, "
                                    "fewer columns) and retry."
                                ),
                            }
                        )
                    return response
                finally:
                    self.state._in_flight = max(0, self.state._in_flight - 1)

        return build_lowlevel_server(
            SERVER_NAME,
            version=SERVER_VERSION,
            lifespan=lifespan,
            on_list_tools=_list_tools,
            on_list_resources=_list_resources,
            on_read_resource=_read_resource,
            on_call_tool=_call_tool,
        )

    # ------------------------------------------------------------------
    # Identity binding (E3)
    # ------------------------------------------------------------------

    def _resolve_request_identity(
        self, request_context: Any
    ) -> tuple[Optional[str], Optional[str], Dict[str, Any]]:
        """Resolve the CALLING client's identity for THIS request — never
        cached on the shared SessionState. On HTTP one process serves many
        concurrent clients over one SessionState, so caching bled the first
        client's identity onto every later client. The SDK isolates identity
        per request via the request context (v1: the ``request_ctx``
        contextvar behind ``server.request_context``; v2: the ctx object
        passed into the handler — the compat factory hands us whichever
        applies), so read it fresh: self-attested clientInfo from
        request_context.session.client_params, and cryptographic
        fluid_auth_attrs (JWT/mTLS, verified by the transport auth middleware)
        from request_context.request.scope — crypto WINS over self-attestation.
        Returns (model_id, use_case, caller_attributes); any failure -> (None,
        None, {}) so the policy fail-closes on missing identity.

        **Trust tiers are not merged when auth is enforced.** Self-attested
        values are whatever the caller typed; cryptographic values were
        verified by the transport auth middleware. Flattening them into one
        dict made "crypto wins" hold only for the keys the JWT claim mapping
        happens to produce (the default mapping yields five:
        ``sub`` / ``model`` / ``use_case`` / ``tenant_id`` /
        ``jurisdiction``). Any attribute outside that set (or, before
        ``FLUID_MCP_JWT_CLAIM_MAPPING`` was made to merge over the defaults
        rather than replace them, any custom mapping at all) was then
        satisfied by the caller's own claim, and a client could re-attest
        ``model`` / ``useCase`` past the agentPolicy gate.
        So: when the transport stamps ``fluid_auth_kind`` (JWT / mTLS
        actually enforced), ONLY verified attributes bind. Self-attestation
        stays authoritative solely when no auth is configured — the
        pre-existing no-auth behaviour — with one exception below.

        **Certificate attributes and the principal are verified-only in every
        mode** (:meth:`_drop_verified_only_attributes`): only the trusted proxy
        can vouch for a certificate, and the principal decides which rows
        ``policy.authz.rowFilters`` lets a caller read. With auth off a
        row-filtered expose therefore refuses every call rather than serve the
        rows of whichever principal the client typed. ``jurisdiction`` has the
        same rule for its gate (:meth:`_resolve_verified_jurisdiction`).
        """
        model_id: Optional[str] = None
        use_case: Optional[str] = None
        # Self-attested tier (client-controlled). Kept separate from the
        # verified tier until the merge policy below decides what binds.
        attrs: Dict[str, Any] = {}
        ctx = request_context
        if ctx is None:
            return None, None, {}
        try:
            session = getattr(ctx, "session", None)
            client_params = getattr(session, "client_params", None)
            # Dual-name read: v1 exposes ``clientInfo``, v2 ``client_info`` —
            # a single-name getattr fail-closes EVERY client silently.
            client_info = (
                _mcp_attr(client_params, "client_info", "clientInfo") if client_params else None
            )
            if client_info is not None:
                extra = getattr(client_info, "model_extra", None) or {}
                if "model" in extra:
                    model_id = str(extra["model"])
                elif hasattr(client_info, "model"):
                    model_id = str(client_info.model)
                if "useCase" in extra:
                    use_case = str(extra["useCase"])
                elif hasattr(client_info, "useCase"):
                    use_case = str(client_info.useCase)
                for key, value in extra.items():
                    if key in {"name", "version", "title", "websiteUrl", "icons"}:
                        continue
                    attrs[key] = value
        except Exception as exc:  # noqa: BLE001
            self.state.logger.debug("output_port_identity_clientinfo_failed: %s", exc)
        try:
            # Second self-attestation channel: a ``fluid`` block under the
            # client's declared capabilities (``extensions`` on SDK 2.x,
            # ``experimental`` on both generations). SDK 2.x DROPS the
            # clientInfo extras above at wire-parse time (v1's
            # ``Implementation`` was ``extra="allow"``, v2 silently ignores
            # unknown fields — upstream regression), so this is the ONLY
            # self-attestation path a 2.x server can see. Explicit
            # capability declaration wins over clientInfo extras.
            capabilities = getattr(getattr(session, "client_params", None), "capabilities", None)
            fluid_block: Dict[str, Any] = {}
            if capabilities is not None:
                for channel_name in ("experimental", "extensions"):
                    channel = getattr(capabilities, channel_name, None)
                    if channel is None:
                        # v1 parses unknown capability keys into model_extra.
                        channel = (getattr(capabilities, "model_extra", None) or {}).get(
                            channel_name
                        )
                    block = (channel or {}).get("fluid")
                    if isinstance(block, Mapping):
                        fluid_block.update(block)
            if fluid_block:
                if "model" in fluid_block:
                    model_id = str(fluid_block["model"])
                if "useCase" in fluid_block:
                    use_case = str(fluid_block["useCase"])
                elif "use_case" in fluid_block:
                    use_case = str(fluid_block["use_case"])
                for key, value in fluid_block.items():
                    if key in {"model", "useCase", "use_case"}:
                        continue
                    attrs[key] = value
        except Exception as exc:  # noqa: BLE001
            self.state.logger.debug("output_port_identity_capability_failed: %s", exc)
        self._drop_verified_only_attributes(attrs)
        try:
            request = getattr(ctx, "request", None)
            scope = getattr(request, "scope", None) or {}
            crypto = scope.get("fluid_auth_attrs") or {}
            # ``fluid_auth_kind`` is stamped by the transport auth middleware
            # alongside the attrs whenever a validator actually ran, so it —
            # not the presence of attrs — is the signal that auth is enforced.
            auth_kind = scope.get("fluid_auth_kind")
            if auth_kind:
                # Auth enforced: the verified tier REPLACES the self-attested
                # one. A caller cannot fill an attribute the claim mapping
                # doesn't cover, nor re-attest model / use_case.
                dropped = sorted(set(attrs) - set(crypto))
                attrs = dict(crypto)
                model_id = str(crypto["model"]) if "model" in crypto else None
                use_case = str(crypto["use_case"]) if "use_case" in crypto else None
                if dropped:
                    self.state.logger.warning(
                        "output_port_identity_self_attested_ignored: "
                        "auth_kind=%s dropped=%s (verified claims bind; widen "
                        "FLUID_MCP_JWT_CLAIM_MAPPING if these should be honoured)",
                        auth_kind,
                        dropped,
                    )
            elif crypto:
                # No auth kind stamped but attrs present (e.g. an mTLS header
                # extraction path): keep the historical merge, crypto last.
                attrs.update(crypto)
                if "model" in crypto:
                    model_id = str(crypto["model"])
                if "use_case" in crypto:
                    use_case = str(crypto["use_case"])
        except Exception as exc:  # noqa: BLE001
            self.state.logger.debug("output_port_identity_crypto_failed: %s", exc)
        if model_id is not None:
            attrs.setdefault("model", model_id)
        if use_case is not None:
            attrs.setdefault("use_case", use_case)
            attrs.setdefault("useCase", use_case)
        return model_id, use_case, attrs

    def _drop_verified_only_attributes(self, attrs: Dict[str, Any]) -> None:
        """Remove from the self-attested tier what binds only from a verified channel:
        the certificate attributes (only the trusted proxy can vouch for a certificate)
        and the row-filter principal (a client naming its own would pick its rows)."""
        dropped = sorted((MTLS_IDENTITY_ATTRS | {PRINCIPAL_ATTR}).intersection(attrs))
        for name in dropped:
            del attrs[name]
        if dropped:
            self.state.logger.debug(
                "output_port_identity_self_attested_verified_only_ignored: dropped=%s "
                "(certificate attributes and the principal bind only from a verified "
                "channel)",
                dropped,
            )

    def _resolve_verified_jurisdiction(self, request_context: Any) -> Optional[str]:
        """The caller's jurisdiction, and ONLY if a credential carried it.

        Deliberately separate from :meth:`_resolve_request_identity`, which
        already keeps the two trust tiers apart but resolves them by a rule
        this attribute must not follow: *self-attestation stays authoritative
        when no auth is configured*. That is right for ``model`` and
        ``use_case``, where the pre-auth behaviour is a caller naming itself
        and the worst case is a narrower policy.

        It is wrong for jurisdiction, because here the claim IS the control. A
        client that could put ``jurisdiction: "EU"`` in its own ``clientInfo``
        would authorise itself past a data-residency rule by typing a string —
        and it would work precisely on the unauthenticated deployments least
        able to notice. So this reads ``request.scope["fluid_auth_attrs"]``
        alone, the map the HTTP auth gate (``fluid_build._mcp_http``) writes only
        after authenticating a request, and never ``clientInfo``. A jurisdiction
        lands in that map only from a validated JWT claim mapped to it.

        There is no no-auth fallback, on purpose. Returns ``None`` when there
        is no request context, no verified attributes, or no jurisdiction among
        them. ``None`` means "unknown", and a contract that pins a jurisdiction
        refuses an unknown one — which is why
        ``_jurisdiction_gate_unsatisfiable`` in the CLI refuses at startup
        rather than letting every call fail separately.
        """
        ctx = request_context
        if ctx is None:
            return None
        try:
            request = getattr(ctx, "request", None)
            scope = getattr(request, "scope", None)
            verified = (scope or {}).get("fluid_auth_attrs") or {}
            value = verified.get(JURISDICTION_ATTR)
            return str(value) if value else None
        except Exception as exc:  # noqa: BLE001
            self.state.logger.debug("output_port_identity_jurisdiction_failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Policy evaluation (E2 wired)
    # ------------------------------------------------------------------

    def _evaluate_policy(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        model_id: Optional[str],
        use_case: Optional[str],
        caller_jurisdiction: Optional[str] = None,
    ) -> tuple[Dict[str, Any], bool, Optional[str]]:
        """Evaluate the policy gate and produce the audit payload.

        ``model_id`` / ``use_case`` are the CALLING client's identity
        resolved per-request by :meth:`_resolve_request_identity` — not
        read from the shared SessionState, which would gate every
        concurrent HTTP client under the first client's identity.

        ``caller_jurisdiction`` comes from
        :meth:`_resolve_verified_jurisdiction`, which reads the verified
        channel only. It is passed with ``verified=True`` for exactly that
        reason — the trust decision is made where the value is read, not here.
        A ``None`` is forwarded as an absent claim, which a contract that pins
        a jurisdiction refuses.
        """
        allowed, reason = self.state.policy.check_tool_call(
            tool=tool_name,
            model_id=model_id,
            use_case=use_case,
            caller_jurisdiction=caller_jurisdiction,
            caller_jurisdiction_verified=caller_jurisdiction is not None,
        )
        payload = {
            "tool": tool_name,
            "exposeId": self._recorded_expose_id(),
            "contractPath": (
                str(self.state.policy.contract_path)
                if self.state.policy.contract_path is not None
                else None
            ),
            "modelId": model_id,
            "useCase": use_case,
            "callerJurisdiction": caller_jurisdiction,
            "decision": "allow" if allowed else "deny",
            "reason": reason,
            "policySource": self.state.policy.policy_source,
            # WHICH rules produced that decision, not just where they came from.
            #
            # `policySource` says "contract" or "cli"; it does not distinguish
            # the contract before an allowedModels edit from the contract after
            # it. So an audit record could say a call was denied for
            # `not-in-allowedModels` without preserving what the allowlist
            # actually was, and the decision could not be reconstructed once the
            # contract moved on — which is most of the value of keeping the
            # record at all.
            #
            # `policy_digest()` is `jcs-sha256:<hash>` over the effective rule
            # set, RFC 8785-canonicalised so the same rules hash identically
            # whichever way the YAML was formatted. Its own docstring already
            # said "for the audit record"; it had simply never been wired to one.
            #
            # Computed per call rather than cached: 6us measured, and the policy
            # is a frozen dataclass, so there is no staleness to trade against.
            "policyDigest": self.state.policy.policy_digest(),
            "argumentSummary": _summarise_arguments(arguments),
            "runId": self.state.run_id,
        }
        return payload, allowed, reason

    def _recorded_expose_id(self) -> Any:
        """The expose id as an audit event, a span attribute or a log record holds it.

        A plain identifier stays as written; a URL password in the id is masked. The protocol
        surface (resource name, describe payload) keeps the id the contract declares.
        """
        from fluid_build.util.masked_values import mask_stored

        return mask_stored({"exposeId": self.state.expose.get("exposeId")})["exposeId"]

    def _audit_required(self) -> bool:
        """Whether the expose requires the audit: see :func:`policy.audit_required`."""
        return audit_required(self.state.expose)

    def _write_audit(
        self, payload: Mapping[str, Any], *, identity: Optional[Mapping[str, Any]] = None
    ) -> bool:
        """Write one ``data_access`` record. ``False`` when it could not be written.

        A failed write never crashes the dispatcher, and it is never silent: it is logged
        at WARNING with the tool and the error. What a caller does with the ``False``
        depends on ``auditRequired`` (see :meth:`_audit_required`).
        """
        if identity:
            payload = {**payload, **identity}
        try:
            # Honour FLUID_AUDIT_ROOT so operators can redirect to a
            # SIEM-forwarded path; the writer falls back to
            # ~/.fluid/store/audit/ when the env var is unset. The record is
            # mirrored to the configured Store either way.
            audit_root_env = os.environ.get("FLUID_AUDIT_ROOT")
            audit_root = Path(audit_root_env) if audit_root_env else None
            write_audit_event(
                "data_access", payload=dict(payload), root=audit_root, mirror_to_store=True
            )
        except Exception as exc:  # noqa: BLE001
            self.state.logger.warning(
                "output_port_audit_write_failed",
                extra={
                    "tool": payload.get("tool"),
                    "exposeId": self._recorded_expose_id(),
                    "exception_type": type(exc).__name__,
                    "error": str(exc)[:300],
                    "audit_required": self._audit_required(),
                },
            )
            return False
        return True

    # ------------------------------------------------------------------
    # Tool dispatch (after policy allowed)
    # ------------------------------------------------------------------

    async def _dispatch_allowed_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
        *,
        caller_attributes: Dict[str, Any],
        audit_identity: Optional[Mapping[str, Any]] = None,
    ) -> List[TextContent] | CallToolResult:
        """Dispatch a tool that has cleared the policy gate.

        ``caller_attributes`` is the CALLING client's per-request
        identity (resolved by :meth:`_resolve_request_identity`),
        threaded explicitly into the data-tool handlers so each
        concurrent HTTP client's ``policy.authz.rowFilters`` resolve
        against ITS OWN principal, not whatever happens to be cached on
        the shared SessionState.

        Each handler is sync today — driver SDKs (snowflake-connector,
        google-cloud-bigquery, duckdb) are blocking. We run them in
        the default executor so the event loop stays responsive for
        concurrent ``ping``/``initialize`` from the same client.
        """
        try:
            check_tool_permission(
                name,
                allowed_tools=self.state.policy.allowed_tools,
                denied_tools=self.state.policy.denied_tools,
                allow_free_form_sql=self.state.policy.allow_free_form_sql,
            )
        except Exception as exc:  # noqa: BLE001
            return _error_result(
                {
                    "error": "ToolNotAllowed",
                    "tool": name,
                    "message": str(exc),
                }
            )

        loop = asyncio.get_running_loop()
        engine_failed = False

        def judged(call: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
            # In the worker thread: asyncio hands a TimeoutError on as a new object, which no
            # longer carries the engine's mark.
            nonlocal engine_failed
            try:
                return call()
            except Exception as exc:
                engine_failed = is_engine_failure(exc)
                raise

        try:
            if name == "describe":
                payload = await loop.run_in_executor(None, judged, self._tool_describe)
            elif name == "sample":
                # functools.partial threads the per-request
                # caller_attributes kwarg through run_in_executor (which
                # only forwards positional args), so the row filter
                # resolves against THIS client's identity.
                payload = await loop.run_in_executor(
                    None,
                    judged,
                    functools.partial(
                        self._tool_sample, arguments, caller_attributes=caller_attributes
                    ),
                )
            elif name == "query":
                payload = await loop.run_in_executor(
                    None,
                    judged,
                    functools.partial(
                        self._tool_query, arguments, caller_attributes=caller_attributes
                    ),
                )
            elif name == "query_sql":
                payload = await loop.run_in_executor(
                    None,
                    judged,
                    functools.partial(
                        self._tool_query_sql, arguments, caller_attributes=caller_attributes
                    ),
                )
            else:
                return _error_result(
                    {
                        "error": "UnknownTool",
                        "tool": name,
                        "message": f"Unknown tool: {name!r}.",
                    }
                )
        except Exception as exc:  # noqa: BLE001
            # ENGINE / BINDING failures carry a sanitised, redacted wire
            # message — binding details (database / schema / table) leak
            # threat-model information to the calling LLM and could be
            # used for reconnaissance. The full annotated error (hints +
            # binding context) lands on the audit trail + operator log.
            #
            # A QueryValidationError is the exception: it's pure INPUT
            # validation (unknown measure, bad filter key, out-of-range
            # limit, non-SELECT free-form SQL, restricted-column
            # reference). Its message references only contract-declared
            # names the caller can already enumerate via `describe`, so
            # it leaks nothing — and surfacing it VERBATIM lets the agent
            # self-correct its next call instead of looping blindly
            # against an opaque "see audit trail".
            if engine_failed and self.state._circuit.record_failure():
                self.state.logger.warning(
                    "output_port_circuit_tripped: cooling down for %.1fs",
                    self.state._circuit.cooldown_seconds,
                )
            # The same for a busy engine: the message names nothing, and
            # says to try again.
            message_is_the_callers = isinstance(exc, (QueryValidationError, EngineBusy))
            full_message = _annotate_engine_error(exc, expose=self.state.expose)
            self.state.logger.warning(
                "output_port_tool_error",
                extra={
                    "tool": name,
                    "exception_type": type(exc).__name__,
                    "annotated_message": full_message,
                    "expose_id": self._recorded_expose_id(),
                },
            )
            try:
                self._write_audit(
                    {
                        "tool": name,
                        "exposeId": self._recorded_expose_id(),
                        "modelId": caller_attributes.get("model"),
                        "useCase": caller_attributes.get("use_case"),
                        "decision": "tool_error",
                        "reason": type(exc).__name__,
                        "policySource": self.state.policy.policy_source,
                        "annotatedMessage": full_message,
                        "argumentSummary": _summarise_arguments(arguments),
                    },
                    identity=audit_identity,
                )
            except Exception:  # noqa: BLE001
                pass
            # isError:true — a tool that raised did NOT succeed, and the
            # MCP spec puts execution failures in the result so the agent
            # loop can react. That holds for a QueryValidationError too:
            # the verbatim message is exactly what the model needs to
            # self-correct, and it can only act on it if it can tell the
            # call failed.
            return _error_result(
                {
                    "error": type(exc).__name__,
                    "tool": name,
                    "message": (
                        str(exc)
                        if message_is_the_callers
                        else (
                            f"Tool {name!r} failed; see server audit trail for the "
                            "full annotated error."
                        )
                    ),
                }
            )
        if name != "describe":  # it reads the contract, so it says nothing about the engine
            self.state._circuit.record_success()
        return [TextContent(type="text", text=json.dumps(payload, indent=2, default=str))]

    # ---- Per-tool implementations -----------------------------------

    # Tool bodies live in ``_handlers.py`` (extracted from this
    # god-class). These thin delegations keep the method surface +
    # the ``run_in_executor(None, self._tool_*)`` dispatch unchanged;
    # ``_handlers.tool_*`` take the bound SessionState explicitly so
    # they're unit-testable without a full server. Going through the
    # ``_handlers`` module (not ``from _handlers import``) so a test
    # patching ``_handlers.tool_describe`` flows through.
    def _tool_describe(self) -> Dict[str, Any]:
        return _handlers.tool_describe(self.state)

    def _tool_sample(
        self, arguments: Mapping[str, Any], *, caller_attributes: Mapping[str, Any]
    ) -> Dict[str, Any]:
        return _handlers.tool_sample(self.state, arguments, caller_attributes=caller_attributes)

    def _tool_query(
        self, arguments: Mapping[str, Any], *, caller_attributes: Mapping[str, Any]
    ) -> Dict[str, Any]:
        return _handlers.tool_query(self.state, arguments, caller_attributes=caller_attributes)

    def _tool_query_sql(
        self, arguments: Mapping[str, Any], *, caller_attributes: Mapping[str, Any]
    ) -> Dict[str, Any]:
        return _handlers.tool_query_sql(self.state, arguments, caller_attributes=caller_attributes)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    # Transport / lifecycle bodies live in ``_transport.py`` (extracted
    # from this god-class — stdio + Streamable HTTP serving is a distinct
    # concern from protocol-handler registration + policy). These thin
    # delegations keep the public method surface + the ``run_stdio``
    # CLI entry point unchanged. Routed through the ``_transport``
    # module so a test patching ``_transport.run_async`` flows through.
    async def run_http_async(self, *, host: str = "127.0.0.1", port: int = 8765) -> None:
        """Serve the gateway over MCP Streamable HTTP at ``/mcp`` (starlette + uvicorn).
        See :func:`_transport.run_http_async`."""
        return await _transport.run_http_async(self, host=host, port=port)

    def stop_http(self, *, force: bool = False) -> None:
        """Signal a running Streamable HTTP transport to shut down.
        Pass ``force=True`` for an immediate stop that does not wait for
        lingering connections to drain. See :func:`_transport.stop_http`."""
        _transport.stop_http(self, force=force)

    async def run_async(self) -> None:
        """Run on the SDK stdio transport until the client disconnects
        (installs SIGTERM/SIGINT drain handlers).
        See :func:`_transport.run_async`."""
        return await _transport.run_async(self)

    def run(self, *, transport: str = "stdio", host: str = "127.0.0.1", port: int = 8765) -> int:
        """Synchronous CLI entry point — dispatch stdio / http.
        See :func:`_transport.run`."""
        return _transport.run(self, transport=transport, host=host, port=port)


# ---------------------------------------------------------------------
# Module-level conveniences (preserving the prior public API shape)
# ---------------------------------------------------------------------


def _for_engines(
    contract: Mapping[str, Any], expose: Mapping[str, Any]
) -> Tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Both as the engines read them: a program may give the server a contract as it is written,
    whose masks stand in an extension. An expose that is none of the contract's is refused when
    it holds an extension that protects and that nobody read."""
    from fluid_build._forge_extensions import for_engines, refuse_unread

    read = for_engines(contract)
    if read is not contract:
        for before, after in zip(contract["exposes"], read["exposes"], strict=True):
            if before is expose or before == expose:
                expose = after
                break
    refuse_unread(expose)
    return read, expose


def run_stdio(
    *,
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    policy: OutputPortPolicy,
    logger: Optional[logging.Logger] = None,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
) -> int:
    """Build a server and run it on the chosen MCP transport.

    Despite the legacy name, the function accepts a ``transport``
    kwarg (``stdio`` or ``http``) so the CLI surface can pick at
    runtime without a forked code path. Wired by
    :mod:`fluid_build.cli.mcp_output_port`.
    """
    server = OutputPortMcpServer(
        contract=contract,
        expose=expose,
        policy=policy,
        logger=logger,
    )
    return server.run(transport=transport, host=host, port=port)


# ---------------------------------------------------------------------
# Tool/resource rendering helpers (sync, no SDK state)
# ---------------------------------------------------------------------


def _audit_identity(request_context: Any) -> Dict[str, Any]:
    """The authentication facts a ``data_access`` record carries.

    ``authKind`` is the layer the transport middleware verified
    (``shared-token`` / ``jwt``), or ``none`` when no auth ran (stdio, or
    HTTP without auth configured). ``clientCertCn`` /
    ``clientCertFingerprint`` appear only when a proxy listed in
    ``FLUID_MCP_TRUSTED_PROXIES`` forwarded them — read from
    ``fluid_mtls_identity``, which the middleware writes for exactly that
    case, never from the self-attested tier or a token claim.
    """
    request = getattr(request_context, "request", None)
    scope = getattr(request, "scope", None)
    if not isinstance(scope, Mapping):
        return {"authKind": "none"}
    identity: Dict[str, Any] = {"authKind": str(scope.get("fluid_auth_kind") or "none")}
    mtls = scope.get("fluid_mtls_identity") or {}
    if mtls.get("client_cn"):
        identity["clientCertCn"] = str(mtls["client_cn"])
    if mtls.get("client_fingerprint"):
        identity["clientCertFingerprint"] = str(mtls["client_fingerprint"])
    return identity


def _render_tools(expose: Mapping[str, Any], policy: OutputPortPolicy) -> List[Tool]:
    """Translate the cherry-picked tool capability list into MCP
    Tool objects."""
    raw = derive_advertised_tools(
        expose=expose,
        allow_free_form_sql=policy.allow_free_form_sql,
        extra_denied=policy.denied_tools,
    )
    tools: List[Tool] = []
    for entry in raw:
        # Honour an explicit allowlist if set — hide tools the
        # policy will reject so the LLM doesn't waste a call.
        name = entry["name"]
        if policy.allowed_tools is not None and name not in policy.allowed_tools:
            continue
        tools.append(
            Tool(
                name=name,
                description=entry.get("description", ""),
                inputSchema=entry.get("inputSchema") or {"type": "object"},
            )
        )
    return tools


def _render_resources(
    *,
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    contract_path: Optional[Path],
) -> List[Resource]:
    """Advertise the contract YAML and expose JSON as MCP resources."""
    expose_id = str(expose.get("exposeId") or "expose")
    base = f"forge://output-port/{expose_id}"
    resources = [
        Resource(
            uri=f"{base}/contract.yaml",
            name="contract.fluid.yaml",
            description=(
                "The FLUID contract this server was started against, as a model may read it: "
                "bindings summarised and credentials omitted."
            ),
            mimeType="application/yaml",
        ),
        Resource(
            uri=f"{base}/expose.json",
            name=f"{expose_id}.expose.json",
            description="The bound expose block as JSON, for browsing without spending a tools/call.",
            mimeType="application/json",
        ),
    ]
    if contract_path is not None:
        resources.append(
            Resource(
                uri=f"{base}/contract-path",
                name="contract-path",
                description="Absolute filesystem path of the contract on the server host.",
                mimeType="text/plain",
            )
        )
    return resources


def _without_access_policy(expose: Any) -> Any:
    """``expose`` without ``policy.authz`` (readers, writers, column restrictions, row
    filters) or the old ``policy.rowFilters``: who may read which rows is policy the
    gateway enforces on its callers, and the ``describe`` tool does not return it either."""
    if not isinstance(expose, Mapping) or not isinstance(expose.get("policy"), Mapping):
        return expose
    policy = {k: v for k, v in expose["policy"].items() if k not in ("authz", "rowFilters")}
    return {**expose, "policy": policy}


def _read_resource_payload(
    *, uri: str, contract: Mapping[str, Any], expose: Mapping[str, Any]
) -> str:
    """Resolve a resource URI to its body. Unknown URIs raise so the
    SDK turns them into a JSON-RPC error. Neither body carries an expose's
    access policy (:func:`_without_access_policy`), the content of a 0.8
    contract's ``extensions`` or anything beyond what :func:`_model_facing`
    shows."""
    from fluid_build._extension_content import expose_without_extensions, without_extensions

    if uri.endswith("/contract.yaml"):
        shown = dict(without_extensions(contract)[0])
        if isinstance(shown.get("exposes"), list):
            shown["exposes"] = [_without_access_policy(item) for item in shown["exposes"]]
        return yaml.safe_dump(_model_facing(_jsonable(shown)), sort_keys=False)
    if uri.endswith("/expose.json"):
        served = _without_access_policy(expose_without_extensions(contract, expose))
        return json.dumps(_model_facing(_jsonable(served)), indent=2, default=str)
    if uri.endswith("/contract-path"):
        # Best-effort — the server may not have a contract_path bound.
        return uri
    raise ValueError(f"Unknown resource URI: {uri!r}")


# ---------------------------------------------------------------------
# OTel span helpers — no-op when tracing is disabled
# ---------------------------------------------------------------------


class _NoOpSpanCtx:
    """Context manager that mimics an OTel span when tracing is off.

    Returning ``None`` from ``__enter__`` lets call sites use
    ``with _NoOpSpanCtx() as span:`` without conditional branching;
    :func:`_set_span_attrs` ignores ``None`` spans.
    """

    def __enter__(self):  # noqa: D401
        return None

    def __exit__(self, *_):  # noqa: D401
        return False


def _set_span_attrs(span: Any, attrs: Mapping[str, Any]) -> None:
    """Stamp attributes on an OTel span, no-op when ``span`` is None
    or the OTel API is missing the ``set_attribute`` method."""
    if span is None:
        return
    setter = getattr(span, "set_attribute", None)
    if setter is None:
        return
    for key, value in attrs.items():
        try:
            setter(key, value if value is not None else "")
        except Exception:  # noqa: BLE001
            pass
