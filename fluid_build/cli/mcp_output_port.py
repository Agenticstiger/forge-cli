# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""CLI wrapper for the consumer MCP output-port server.

Adds the ``output-port`` action group under the existing
``fluid mcp`` subcommand. The actual JSON-RPC dispatcher lives in
:mod:`fluid_build.output_ports.mcp.server`; this module is the
argparse + policy-builder + contract-loader glue so the dispatcher
stays pure Python and easy to reuse from tests / scripts.

Why a separate module instead of folding into ``cli/mcp.py``:

* The consumer-side surface has a different threat model and
  different flags (``--allow-sql``, ``--max-sample-rows``,
  ``--expose-id``); merging them would double the flag count of one
  subcommand and confuse operators.
* Keeping the module self-contained lets unit tests import only what
  they need without dragging in the staged-forge data-model stack.

Surface:

* ``fluid mcp output-port serve <contract> --expose-id <id>``
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Mapping, Optional, Tuple

from .._contract_loader import read_extensions
from ._common import CLIError, load_contract_with_overlay
from ._one_consumer import OneConsumer

if TYPE_CHECKING:
    # Lazy (Light CLI): importing ``fluid_build.output_ports.mcp`` runs its
    # package ``__init__``, which eagerly pulls the MCP server SDK (~80
    # modules). This module only registers the ``fluid mcp output-port``
    # subparser on import — which happens on every ``fluid`` invocation,
    # including ``--help`` — so the API is imported INSIDE the handlers
    # (which only run under ``fluid mcp output-port <cmd>``). Annotation-only
    # here keeps ``OutputPortPolicy`` resolvable for type-checkers.
    from fluid_build.output_ports.mcp import OutputPortPolicy
    from fluid_build.output_ports.mcp.auth import AuthValidator


#: Default ``--port`` of each server, distinct so both can run side by side.
AUTHORING_HTTP_PORT = 8766
OUTPUT_PORT_HTTP_PORT = 8765


def _tcp_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a port number") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{port} is outside 1-65535")
    return port


def add_http_transport_arguments(
    parser: argparse.ArgumentParser, *, default_port: int, extra_help: str = ""
) -> None:
    """Add ``--transport`` / ``--host`` / ``--port``.

    Shared by ``fluid mcp serve`` (both of its parser copies) and
    ``fluid mcp output-port serve`` so the two servers read the same.
    Argparse only: this module is on the ``fluid --help`` path.
    """
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help=(
            "MCP transport. `stdio` (default) for an MCP client that starts this "
            "process; `http` serves MCP Streamable HTTP at http://HOST:PORT/mcp for "
            "remote clients and agent harnesses. HTTP auth comes from "
            "FLUID_MCP_AUTH_MODE: shared-token (the default) with FLUID_MCP_AUTH_TOKEN, "
            "or jwt; clients send the token in an Authorization header, scheme Bearer. "
            "Without auth the server listens on loopback only. "
            f"{extra_help}"
        ).strip(),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help=(
            "Bind address for `--transport http`. Default: 127.0.0.1. Any other "
            "address needs auth, and a shared token of at least 32 characters."
        ),
    )
    parser.add_argument(
        "--port",
        type=_tcp_port,
        default=default_port,
        help=f"Bind port for `--transport http`. Default: {default_port}.",
    )


def attach_to_mcp_subparsers(sp: argparse._SubParsersAction) -> None:
    """Register the ``output-port`` action group under ``fluid mcp``.

    Called from :func:`fluid_build.cli.mcp.register` so the surface
    is wired through the existing ``mcp`` subcommand without bumping
    the top-level command count.
    """
    parent = sp.add_parser(
        "output-port",
        help="Serve a FLUID expose to MCP consumers (Claude, Cursor, agents).",
        description=(
            "Consumer-side MCP server: bind one expose from a FLUID contract "
            "and serve `describe`, `sample`, `query`, and (optionally) "
            "`query_sql` tools to MCP clients. Distinct from `fluid mcp serve`, "
            "which exposes forge authoring tools."
        ),
    )
    parent.set_defaults(func=_route_with_default_help)
    sub = parent.add_subparsers(dest="output_port_action", required=False)

    serve = sub.add_parser(
        "serve",
        help="Run the MCP server bound to one expose (stdio or Streamable HTTP).",
        description=(
            "Start an MCP server bound to a single expose from a FLUID "
            "contract. By default it speaks stdio to an MCP client that "
            "starts it (Claude Code, Cursor, MCP Inspector); --transport "
            "http serves MCP Streamable HTTP at /mcp for remote clients. "
            "The server is read-only by default; pass --allow-sql to "
            "enable the free-form query_sql tool."
        ),
    )
    serve.add_argument(
        "contract",
        help="Path to the FLUID contract YAML or fragment to serve.",
    )
    serve.add_argument(
        "--expose-id",
        default=None,
        metavar="EXPOSE_ID",
        help=(
            "exposeId (from contract.exposes[].exposeId) to bind the "
            "server to. Optional when the contract contains exactly "
            "one expose — the server picks it automatically and logs "
            "the choice."
        ),
    )
    serve.add_argument(
        "--consumer",
        default=None,
        metavar="NAME",
        action=OneConsumer,
        help=(
            "Name of a consumer in the contract's consumers. When the "
            "contract states that consumer's audience or clearance, the "
            "server refuses to start if the expose is above it (its "
            "classification, or the level of its most sensitive column): "
            "rows an MCP client reads are full fidelity. A consumer that "
            "states neither is served as without the flag; a name the "
            "contract does not list, a consumers block that is malformed, "
            "and an entry that is not stated as the schema states it are "
            "refused. The flag is the operator's assertion of who is "
            "served: it is not bound to the principal of the HTTP "
            "transport's token, so a client that authenticates as another "
            "principal is read at this consumer's clearance."
        ),
    )
    serve.add_argument(
        "--env",
        default=None,
        metavar="ENVIRONMENT",
        help=(
            "Optional environment overlay name passed to the contract "
            "loader so per-environment overrides are applied (matches "
            "fluid plan / fluid apply)."
        ),
    )
    serve.add_argument(
        "--allow-tools",
        default=None,
        metavar="TOOL[,TOOL...]",
        help=(
            "Comma-separated allowlist of tool names. Tools outside the "
            "list are blocked and hidden from tools/list. A name that is "
            "not a tool stops the server. Default: all tools allowed "
            "(subject to other gates)."
        ),
    )
    serve.add_argument(
        "--deny-tools",
        default=None,
        metavar="TOOL[,TOOL...]",
        help=(
            "Comma-separated blocklist of tool names. Evaluated before "
            "--allow-tools so denial wins. A name that is not a tool stops "
            "the server."
        ),
    )
    serve.add_argument(
        "--readable-paths",
        default=None,
        metavar="PATH[,PATH...]",
        help=(
            "Comma-separated filesystem roots the server may read from. "
            "Every filesystem reference in the served binding "
            "(location.path, properties.dbFile, properties.attach) must resolve "
            "under one of them or the tool call fails with "
            "UnsupportedBindingError. Symlinks are resolved before the check. "
            "Defaults to the directory of the contract argument."
        ),
    )
    serve.add_argument(
        "--allow-sql",
        action="store_true",
        help=(
            "Enable the free-form query_sql tool. OFF by default — when "
            "enabled, every SQL statement is still passed through the "
            "SQL-safety allowlist before execution. Use only with "
            "trusted internal copilots."
        ),
    )
    serve.add_argument(
        "--max-sample-rows",
        type=int,
        default=100,
        metavar="N",
        help=(
            "Hard cap on rows returned by the sample tool. Asking for "
            "more than the cap silently returns the cap. Default: 100."
        ),
    )
    serve.add_argument(
        "--query-timeout-seconds",
        type=float,
        default=60.0,
        metavar="SEC",
        help=(
            "Statement timeout passed to the engine driver where "
            "supported (Snowflake, BigQuery). Default: 60s."
        ),
    )
    # mTLS terminates at a reverse proxy the gateway trusts via
    # FLUID_MCP_TRUSTED_PROXIES.
    add_http_transport_arguments(
        serve,
        default_port=OUTPUT_PORT_HTTP_PORT,
        extra_help="For mTLS, front it with a proxy listed in FLUID_MCP_TRUSTED_PROXIES.",
    )
    # NEW in v0.7.4 — agentPolicy runtime gates (model + use-case).
    # The contract's `expose.policy.agentPolicy` is the source of
    # truth; these flags are operational overrides for ops/incident
    # response and audit-trace scenarios. When set, they REPLACE the
    # contract value entirely (not merged) so the override is
    # intentional and grep-able in the audit trail (policy_source=cli).
    serve.add_argument(
        "--allow-models",
        default=None,
        metavar="MODEL[,MODEL...]",
        help=(
            "Override agentPolicy.allowedModels for this run. Caller "
            "model_id (declared at MCP initialize) must be in this list. "
            "When unset, the contract value is used."
        ),
    )
    serve.add_argument(
        "--deny-models",
        default=None,
        metavar="MODEL[,MODEL...]",
        help=(
            "Override agentPolicy.deniedModels. Evaluated before the "
            "allowlist so denial wins. When unset, the contract value "
            "is used."
        ),
    )
    serve.add_argument(
        "--allow-use-cases",
        default=None,
        metavar="USE_CASE[,USE_CASE...]",
        help=(
            "Override agentPolicy.allowedUseCases. Caller useCase "
            "(declared at MCP initialize) must be in this list. When "
            "unset, the contract value is used."
        ),
    )
    serve.add_argument(
        "--deny-use-cases",
        default=None,
        metavar="USE_CASE[,USE_CASE...]",
        help=(
            "Override agentPolicy.deniedUseCases. Evaluated before the "
            "allowlist so denial wins. When unset, the contract value "
            "is used."
        ),
    )
    serve.set_defaults(func=run)

    list_parser = sub.add_parser(
        "list",
        help="List the exposes in a contract that this server can serve.",
        description=(
            "Print a table of every expose in the contract with its "
            "kind, binding platform/format, and resolved table "
            "reference. Use this to find the right --expose-id without "
            "reading the YAML by hand."
        ),
    )
    list_parser.add_argument("contract", help="Path to the FLUID contract YAML.")
    list_parser.add_argument(
        "--env",
        default=None,
        metavar="ENVIRONMENT",
        help="Optional environment overlay name.",
    )
    list_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of the human table.",
    )
    list_parser.set_defaults(func=run)

    doctor = sub.add_parser(
        "doctor",
        help="Preflight: load the driver, run health_check, print the resolved binding.",
        description=(
            "Loads the driver for one expose and runs its health "
            "check (cheap engine round-trip). Use BEFORE wiring "
            "`fluid mcp output-port serve` to an MCP client so "
            "credential / network / binding issues surface as a "
            "clear preflight failure rather than a failed tools/call."
        ),
    )
    doctor.add_argument("contract", help="Path to the FLUID contract YAML.")
    doctor.add_argument(
        "--expose-id",
        default=None,
        metavar="EXPOSE_ID",
        help=(
            "exposeId to probe. Optional when the contract has exactly "
            "one expose; the doctor picks it automatically."
        ),
    )
    doctor.add_argument(
        "--env",
        default=None,
        metavar="ENVIRONMENT",
        help="Optional environment overlay name.",
    )
    doctor.add_argument(
        "--readable-paths",
        default=None,
        metavar="PATH[,PATH...]",
        help=(
            "Comma-separated filesystem roots the files of a local binding "
            "must lie under, as for serve: give both the same. Defaults to "
            "the directory of the contract argument."
        ),
    )
    doctor.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of the human-friendly report.",
    )
    doctor.set_defaults(func=run)


# ---------------------------------------------------------------------
# Run-time entry points
# ---------------------------------------------------------------------


def run(args, logger: logging.Logger) -> int:
    action = getattr(args, "output_port_action", None)
    if action is None:
        return _render_output_port_guide()
    if action == "serve":
        return _run_serve(args, logger)
    if action == "list":
        return _run_list(args, logger)
    if action == "doctor":
        return _run_doctor(args, logger)
    logger.error("unknown_output_port_action: %s", action)
    return 1


def _route_with_default_help(
    args, logger: logging.Logger
) -> int:  # pragma: no cover - argparse glue
    return run(args, logger)


def _resolve_contract_path(args) -> Path:
    contract_arg = getattr(args, "contract", None)
    if not contract_arg:
        raise CLIError(2, "missing_contract", {})
    contract_path = Path(contract_arg).expanduser().resolve()
    if not contract_path.exists():
        raise CLIError(
            2,
            "contract_not_found",
            {"contract": str(contract_path)},
        )
    return contract_path


def _run_serve(args, logger: logging.Logger) -> int:
    from fluid_build._mcp_compat import require_sdk
    from fluid_build.output_ports.mcp import find_expose, run_stdio
    from fluid_build.output_ports.mcp.policy import audit_required
    from fluid_build.policy.shared_table import shared_table_warnings
    from fluid_build.util.masked_values import mask_name, mask_printed

    # Before anything is printed or logged: without the SDK the server cannot start.
    require_sdk("The MCP output-port server")
    contract_path = _resolve_contract_path(args)
    transport = getattr(args, "transport", "stdio")
    # HTTP reads FLUID_MCP_AUTH_* / FLUID_MCP_TRUSTED_PROXIES; a bad value
    # must stop here as a typed error, before any side effect, rather than
    # surface later as a traceback from inside the transport. stdio never
    # consults them, so it is not checked.
    http_auth, host, port, refusal = _http_preflight(args, transport)
    if refusal is not None:
        sys.stderr.write(mask_printed(refusal))
        sys.stderr.flush()
        return 2
    # The gate below refuses a contract Forge does not know, in this command's words and on
    # stderr: standard output belongs to the MCP client.
    contract = load_contract_with_overlay(str(contract_path), args.env, logger, acts=False)
    contract_refusal = _contract_refusal(contract, logger, command="mcp output-port serve")
    if contract_refusal is not None:
        sys.stderr.write(
            mask_printed(f"fluid mcp output-port: refusing to serve: {contract_refusal}\n")
        )
        sys.stderr.flush()
        return 1
    # From here on the form for the engines: who a consumer is and which columns are masked may
    # stand in an extension, which the gate has checked.
    contract = read_extensions(contract)
    expose = find_expose(contract, getattr(args, "expose_id", None) or None)
    # Only printed and logged below (the server takes ``expose``), so it is masked once here.
    expose_id = mask_name(str(expose.get("exposeId")))
    if not getattr(args, "expose_id", None):
        # We auto-picked the only expose. Surface the choice so the
        # operator (and MCP client logs) see exactly what got bound.
        sys.stderr.write(
            f"fluid mcp output-port: auto-selected expose {expose_id!r} "
            f"(only expose in contract).\n"
        )
        sys.stderr.flush()
    # The lookup reads the id as the contract holds it; only what is written is masked.
    clearance_refusal = _consumer_refusal(args, contract, str(expose.get("exposeId")))
    if clearance_refusal is not None:
        sys.stderr.write(mask_printed(clearance_refusal))
        sys.stderr.flush()
        return 1
    from fluid_build.policy.unkept_rules import served_beside_a_rule, served_refusal

    if (rows_unkept := served_refusal(contract, expose)) is not None:
        sys.stderr.write(mask_printed(f"fluid mcp output-port serve: {rows_unkept}\n"))
        sys.stderr.flush()
        return 1
    # Before anything else reads the expose's policy: a policy every call would
    # refuse (or one that is not a mapping) stops here with the reason.
    rows_unsatisfiable = _row_filter_gate_unsatisfiable(
        expose, transport=transport, http_auth=http_auth, contract=contract
    )
    if rows_unsatisfiable is not None:
        sys.stderr.write(mask_printed(rows_unsatisfiable))
        sys.stderr.flush()
        return 2
    columns_unreadable = _column_policy_refusal(expose)
    if columns_unreadable is not None:
        sys.stderr.write(mask_printed(columns_unreadable))
        sys.stderr.flush()
        return 2
    # The gateway shows a model no content of a 0.8 contract's ``extensions``. Said once, here:
    # what it hands out carries no note.
    from fluid_build._extension_content import leave_out_extensions

    leave_out_extensions(contract, "The MCP gateway")
    notices = shared_table_warnings(contract, second_is=lambda each: each is expose)
    if (rows_open := served_beside_a_rule(contract, expose)) is not None:
        notices.append(rows_open)
    for notice in notices:
        sys.stderr.write(mask_printed(f"fluid mcp output-port: warning: {notice}\n"))
        sys.stderr.flush()
    policy = _build_policy(args, contract_path=contract_path, expose=expose, contract=contract)
    tool_refusal = _tool_name_refusal(policy)
    if tool_refusal is not None:
        sys.stderr.write(mask_printed(tool_refusal))
        sys.stderr.flush()
        return 2
    audit_notice = _audit_notice(expose)
    if audit_notice is not None:
        sys.stderr.write(audit_notice)
        sys.stderr.flush()
    # Audit-log rotation on boot — protects long-running gateways
    # from unbounded disk growth. Tunable via FLUID_AUDIT_MAX_AGE_DAYS
    # (default 30) and FLUID_AUDIT_MAX_TOTAL_MB (default 256).
    from pathlib import Path as _Path

    from fluid_build.copilot.store.audit_trail import rotate_audit_directory

    audit_root_env = os.environ.get("FLUID_AUDIT_ROOT")
    rotation_root = _Path(audit_root_env) if audit_root_env else None
    rot_counters = rotate_audit_directory(root=rotation_root, logger=logger)
    if rot_counters.get("removed_age", 0) or rot_counters.get("removed_size", 0):
        sys.stderr.write(
            f"fluid mcp output-port: rotated audit dir — "
            f"removed {rot_counters['removed_age']} aged + "
            f"{rot_counters['removed_size']} oversize files; "
            f"{rot_counters['kept']} retained.\n"
        )
        sys.stderr.flush()
    for notice in _policy_notices(expose):
        sys.stderr.write(notice)
        sys.stderr.flush()
    # Self-attestation warning — caller model_id comes from the MCP
    # initialize handshake's clientInfo. A malicious or buggy client
    # can lie. Surface this loudly at startup so operators don't
    # mistake the gateway for cryptographic identity. P3 will land
    # OAuth/mTLS via the MCP session-auth borrow target.
    if (
        policy.allowed_models is not None
        or policy.denied_models
        or policy.allowed_use_cases is not None
        or policy.denied_use_cases
    ):
        sys.stderr.write(
            "⚠️  fluid mcp output-port: caller model_id is self-attested via "
            "MCP clientInfo. Do not expose this gateway over an untrusted "
            "network until P3 (OAuth/mTLS identity) ships. See "
            "https://agenticstiger.github.io/forge_docs/concepts/agent-policy.html\n"
        )
        sys.stderr.flush()
    if http_auth is None and sys.stderr.isatty():
        sys.stderr.write(
            f"fluid mcp output-port: serving expose={expose_id!r} "
            f"contract={contract_path.name} — ready for MCP client on stdio.\n"
        )
        sys.stderr.flush()
    unsatisfiable = _jurisdiction_gate_unsatisfiable(
        policy, transport=transport, http_auth=http_auth
    )
    if unsatisfiable is not None:
        sys.stderr.write(mask_printed(unsatisfiable))
        sys.stderr.flush()
        return 2
    cert_unsatisfiable = _cert_identity_gate_unsatisfiable(transport=transport, http_auth=http_auth)
    if cert_unsatisfiable is not None:
        sys.stderr.write(mask_printed(cert_unsatisfiable))
        sys.stderr.flush()
        return 2
    logger.info(
        "output_port_serve_start",
        extra={
            "contract": str(contract_path),
            "exposeId": expose_id,
            "allowFreeFormSql": policy.allow_free_form_sql,
            "maxSampleRows": policy.max_sample_rows,
            "policySource": policy.policy_source,
            "auditRequired": audit_required(expose),
        },
    )
    _announce_http(http_auth, host=host, port=port, expose_id=expose_id)
    return run_stdio(
        contract=contract,
        expose=expose,
        policy=policy,
        logger=logger,
        transport=transport,
        host=host,
        port=port,
    )


def _audit_notice(expose: Mapping[str, Any]) -> Optional[str]:
    """The start-up line for an expose that requires the audit and has no audit root set.

    The gateway writes to ``~/.fluid/store/audit/`` when ``FLUID_AUDIT_ROOT`` is unset, so a
    local sink is implicit. An operator on shared infrastructure may want another one, so the
    implicit location is named instead of silently using ``$HOME``. The expose is read the
    way the gateway reads it: a block that leaves ``auditRequired`` out requires the audit.
    """
    from fluid_build.output_ports.mcp.policy import audit_required

    if not audit_required(expose) or os.environ.get("FLUID_AUDIT_ROOT"):
        return None
    return (
        "fluid mcp output-port: agentPolicy.auditRequired=true (the schema default when "
        "the key is left out); "
        "writing audit events to ~/.fluid/store/audit/ (set "
        "FLUID_AUDIT_ROOT to redirect to a SIEM-forwarded path).\n"
    )


def _policy_notices(expose: Mapping[str, Any]) -> List[str]:
    """The start-up lines for what the expose's ``agentPolicy`` asks of the model.

    The gateway cannot enforce either once data has left it, so both are said to the operator
    and sent to the model as hints (``describe``). A block that leaves a word out gets FLUID's
    default, and the line says so: nobody wrote ``false``.
    """
    from fluid_build.policy.agent_policy import (
        agent_policy_block,
        default_said,
        may_store,
        must_delete,
    )

    block = agent_policy_block(expose)
    if block is None:
        return []
    notices: List[str] = []
    if not may_store(block):
        default = default_said(block, "canStore")
        said = (
            f"{default}. This is advisory" if default else "agentPolicy.canStore=false is advisory"
        )
        way_out = " Write canStore: true where storing is allowed." if default else ""
        notices.append(
            f"fluid mcp output-port: {said}: the describe payload says so "
            "(agentPolicyHints.canStore), but the gateway cannot prevent the receiving model "
            "from storing data once it crosses the wire. Combine with cloud-IAM ephemeral "
            f"credentials for a real guarantee.{way_out}\n"
        )
    if must_delete(block):
        default = default_said(block, "retentionPolicy.requireDeletion")
        said = default or "agentPolicy.retentionPolicy.requireDeletion=true"
        way_out = (
            " Write retentionPolicy.requireDeletion: false where the data may be kept."
            if default
            else ""
        )
        notices.append(
            f"fluid mcp output-port: {said}. The describe payload says so "
            "(agentPolicyHints.requireDeletion), but the gateway does NOT delete data on the "
            "engine side. Pair with a Snowflake TASK / BigQuery scheduled query to enforce "
            f"retention at the source.{way_out}\n"
        )
    return notices


def _consumer_refusal(args: Any, contract: Any, expose_id: str) -> Optional[str]:
    """Why ``--consumer`` may not be served this expose at full fidelity, or ``None``.

    ``None`` without the flag and for a consumer the contract states no audience or clearance
    for, so those start as they always did. Nothing is read but the contract.
    """
    name = getattr(args, "consumer", None)
    if name is None:
        return None
    from fluid_build.policy import clearance

    try:
        who = clearance.consumer(contract, name)
        if not clearance.declares_clearance(who):
            return None
        clearance.require_schema(contract, who)
        decision = clearance.decide(contract, who, [expose_id], None)
    except clearance.ClearanceError as exc:
        return f"fluid mcp output-port serve: {exc.event}: {exc}.\n"
    if decision.allowed:
        return None
    return (
        f"fluid mcp output-port serve: {decision.event}: {decision.reason}, and an MCP client "
        "reads rows at full fidelity. Nothing is served.\n"
    )


#: What the drivers read from ``binding.location`` and no contract version allows there: where it
#: is said instead.
_SAID_ELSEWHERE = {
    "dbFile": "name dbFile in binding.properties",
    "attach": "name attach in binding.properties",
    "outputLocation": "set ATHENA_OUTPUT_LOCATION instead of outputLocation",
    "output_location": "set ATHENA_OUTPUT_LOCATION instead of output_location",
}


def _contract_refusal(contract: Any, logger: logging.Logger, *, command: str) -> Optional[str]:
    """Why ``contract`` does not pass the schema check, or ``None`` when it does.

    The function that ``fluid plan`` and ``fluid apply`` call for it, offline: what the gateway
    enforces is what the contract says in the words of its schema. Without the refusals about what
    a build or a provider would make of the contract (``served_only``), since the port makes
    nothing: a contract that cannot be applied as it stands can still be served. A text and not an
    error, because standard output belongs to the MCP client."""
    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply

    try:
        _gate_contract_for_plan_or_apply(contract, logger, command=command, served_only=True)
    except CLIError as exc:
        said = exc.context.get("errors") or [
            exc.context.get("error") or exc.context.get("message") or exc.event
        ]
        return "\n".join(
            [
                "this contract does not pass the schema check:",
                *(f"  - {reason}" for reason in said),
                *(
                    f"  {way_on[0].upper()}{way_on[1:]}."
                    for key, way_on in _SAID_ELSEWHERE.items()
                    if any(
                        "binding.location: " in reason and f"'{key}'" in reason for reason in said
                    )
                ),
                "  Run `fluid validate` for the full report.",
            ]
        )
    return None


def _run_list(args, logger: logging.Logger) -> int:
    from fluid_build.output_ports.mcp import list_exposes
    from fluid_build.util.masked_values import mask_printed

    contract_path = _resolve_contract_path(args)
    contract = load_contract_with_overlay(str(contract_path), args.env, logger)
    # What the contract names (a platform, a table reference) is written below as it is.
    summaries = mask_printed(list_exposes(contract))
    if getattr(args, "json", False):
        import json as _json

        sys.stdout.write(_json.dumps({"exposes": summaries}, indent=2, default=str))
        sys.stdout.write("\n")
        return 0
    if not summaries:
        sys.stdout.write(f"No exposes in {contract_path}.\n")
        return 0
    sys.stdout.write(f"Exposes in {contract_path.name} ({len(summaries)} total):\n\n")
    for entry in summaries:
        flags = []
        if entry["hasSemantics"]:
            flags.append("semantics")
        if entry["hasMcpOverrides"]:
            flags.append("expose.mcp")
        flag_text = f"  [{', '.join(flags)}]" if flags else ""
        sys.stdout.write(
            f"  • {entry['exposeId']!s}  ({entry['kind']})\n"
            f"      title:  {entry['title'] or '<unset>'}\n"
            f"      engine: {entry['platform']}/{entry['format']} → "
            f"{entry['tableReference']}\n"
            f"      tools:  describe, sample"
            + (", query" if entry["hasSemantics"] else "")
            + f"{flag_text}\n\n"
        )
    return 0


def _run_doctor(args, logger: logging.Logger) -> int:
    from fluid_build.output_ports.mcp import find_expose
    from fluid_build.util.masked_values import mask_printed

    contract_path = _resolve_contract_path(args)
    contract = load_contract_with_overlay(str(contract_path), args.env, logger)
    try:
        expose = find_expose(contract, getattr(args, "expose_id", None) or None)
    except ValueError as exc:
        msg = mask_printed(f"contract: {exc}")
        if getattr(args, "json", False):
            import json as _json

            sys.stdout.write(_json.dumps({"status": "fail", "detail": msg}) + "\n")
        else:
            sys.stdout.write(f"FAIL: {msg}\n")
        return 1
    report = mask_printed(
        _build_doctor_report(
            contract_path=contract_path,
            contract=contract,
            expose=expose,
            logger=logger,
            readable_paths=_readable_paths(args, contract_path),
        )
    )
    if getattr(args, "json", False):
        import json as _json

        sys.stdout.write(_json.dumps(report, indent=2, default=str) + "\n")
        return 0 if report["status"] == "ok" else 1
    _print_doctor_report(report, expose_id=report["exposeId"])
    return 0 if report["status"] == "ok" else 1


def _build_doctor_report(
    *,
    contract_path: Path,
    contract,
    expose,
    logger: logging.Logger,
    readable_paths: Tuple[Path, ...],
):
    from fluid_build.output_ports.mcp.drivers import (
        UnsupportedBindingError,
        build_driver,
    )

    expose_id = str(expose.get("exposeId"))
    held = expose.get("binding")
    binding = held if isinstance(held, Mapping) else {}
    semantics = expose.get("semantics") or {}
    has_semantics = bool(
        semantics.get("metrics") or semantics.get("measures") or semantics.get("dimensions")
    )
    report = {
        "status": "ok",
        "exposeId": expose_id,
        "contract": str(contract_path),
        "binding": {
            "platform": binding.get("platform"),
            "format": binding.get("format"),
        },
        "tools": ["describe", "sample"] + (["query"] if has_semantics else []),
        "semanticsPresent": has_semantics,
        "checks": [],
    }
    refusal = _contract_refusal(contract, logger, command="mcp output-port doctor")
    if refusal is not None:
        report["status"] = "fail"
    report["checks"].append(
        {
            "name": "contract_valid",
            "status": "ok" if refusal is None else "fail",
            "detail": refusal or "passes its schema",
        }
    )
    from fluid_build.output_ports.mcp import resolve_expose_paths

    try:
        driver = build_driver(
            expose=resolve_expose_paths(expose, contract_dir=contract_path.parent),
            contract=contract,
            logger=logger,
            readable_paths=readable_paths,
        )
        driver.contract_dir = contract_path.resolve().parent
        descriptor = driver.descriptor()
        report["checks"].append(
            {"name": "driver_load", "status": "ok", "detail": descriptor.dialect}
        )
        report["binding"]["tableReference"] = descriptor.table_reference
        report["binding"]["dialect"] = descriptor.dialect
    except UnsupportedBindingError as exc:
        report["status"] = "fail"
        report["checks"].append({"name": "driver_load", "status": "fail", "detail": str(exc)})
        return report
    except Exception as exc:  # noqa: BLE001
        report["status"] = "fail"
        report["checks"].append({"name": "driver_load", "status": "fail", "detail": str(exc)})
        return report
    try:
        health = driver.health_check()
        check_status = "ok" if health.get("status") == "ok" else "fail"
        report["checks"].append({"name": "engine_health", "status": check_status, "detail": health})
        if check_status != "ok":
            report["status"] = "fail"
    except Exception as exc:  # noqa: BLE001
        report["status"] = "fail"
        report["checks"].append({"name": "engine_health", "status": "fail", "detail": str(exc)})
    return report


def _print_doctor_report(report, *, expose_id: str) -> None:
    icon = "✅" if report["status"] == "ok" else "❌"
    sys.stdout.write(
        f"{icon} fluid mcp output-port doctor: expose={expose_id!r} "
        f"({report['status'].upper()})\n"
    )
    sys.stdout.write(f"  contract: {report['contract']}\n")
    binding = report["binding"]
    sys.stdout.write(f"  binding:  {binding.get('platform')}/{binding.get('format')}")
    if "tableReference" in binding:
        sys.stdout.write(f" → {binding['tableReference']}")
    sys.stdout.write("\n")
    sys.stdout.write(f"  tools:    {', '.join(report['tools'])}\n")
    if not report.get("semanticsPresent"):
        sys.stdout.write(
            "  note:     no expose.semantics — the 'query' tool is not "
            "advertised. Add measures/metrics to the contract to enable it.\n"
        )
    for check in report["checks"]:
        check_icon = "✓" if check["status"] == "ok" else "✗"
        sys.stdout.write(f"  {check_icon} {check['name']}: ")
        detail = check.get("detail")
        if isinstance(detail, dict):
            short = detail.get("detail") or detail.get("status") or ""
            sys.stdout.write(str(short))
        else:
            sys.stdout.write(str(detail))
        sys.stdout.write("\n")


def _http_preflight(
    args, transport: str
) -> Tuple[Optional[AuthValidator], str, int, Optional[str]]:
    """``(validator, host, port, refusal)`` for ``--transport http``.

    ``validator`` is ``None`` on stdio. ``refusal`` is the message to print
    (exit 2) when the server must not listen on ``--host``: without auth it
    may listen on loopback only. Raises :class:`CLIError` on a bad
    ``FLUID_MCP_AUTH_*`` value.
    """
    host = getattr(args, "host", None) or "127.0.0.1"
    port = int(getattr(args, "port", None) or OUTPUT_PORT_HTTP_PORT)
    if transport != "http":
        return None, host, port, None
    from fluid_build._mcp_http import bind_refusal

    validator = _http_auth_validator()
    refusal = bind_refusal(
        command="fluid mcp output-port", host=host, port=port, validator=validator
    )
    return validator, host, port, refusal


def _announce_http(
    http_auth: Optional[AuthValidator], *, host: str, port: int, expose_id: str
) -> None:
    """Print where an HTTP gateway listens and which auth applies."""
    if http_auth is None:
        return
    from fluid_build._mcp_http import startup_message

    sys.stderr.write(
        startup_message(
            command=f"fluid mcp output-port (expose={expose_id!r})",
            host=host,
            port=port,
            validator=http_auth,
            what="this expose",
        )
    )
    sys.stderr.flush()


def _http_auth_validator() -> AuthValidator:
    """Build the HTTP transport's auth validator from the environment, or
    raise a typed :class:`CLIError` naming the bad variable and the values
    it accepts."""
    from fluid_build.output_ports.mcp.auth import AuthConfigError, AuthValidator

    try:
        return AuthValidator.from_env()
    except AuthConfigError as exc:
        if exc.env_var == "FLUID_MCP_AUTH_MODE":
            raise CLIError(
                2,
                "invalid_auth_mode",
                {
                    "FLUID_MCP_AUTH_MODE": exc.value,
                    "expected": exc.expected,
                    "hint": (
                        "mTLS is not an auth mode: terminate it at a reverse proxy "
                        "(examples/mcp-output-port-docker/proxy/) and run the server with "
                        "shared-token or jwt. The output port honours the proxy's "
                        "X-Client-CN header once its address is in FLUID_MCP_TRUSTED_PROXIES."
                    ),
                },
            ) from None
        raise CLIError(
            2,
            "invalid_trusted_proxies",
            {
                exc.env_var: exc.value,
                "expected": exc.expected,
                "detail": str(exc),
                "example": "FLUID_MCP_TRUSTED_PROXIES=127.0.0.1",
            },
        ) from None


def _jurisdiction_gate_unsatisfiable(
    policy, *, transport: str, http_auth: Optional[AuthValidator]
) -> Optional[str]:
    """Refuse at startup when a jurisdiction rule could never be satisfied.

    A contract that pins ``sovereignty.jurisdiction`` makes every tool call
    depend on a VERIFIED caller jurisdiction. ``--transport stdio`` can never
    supply one: a pipe carries no headers, so the HTTP auth gate
    (``fluid_build._mcp_http``) never runs. Over HTTP,
    :func:`_jurisdiction_refusal_reason` says whether the auth in force ever can.

    Where it cannot, the gate is not merely weaker. It refuses 100% of calls,
    forever, and the operator sees a stream of per-call denials rather than one
    cause. Failing here turns that into a single message at the one moment
    somebody is watching.

    ``http_auth`` is the validator ``_http_preflight`` built from the same
    ``FLUID_MCP_AUTH_*`` variables the HTTP transport reads, or ``None`` on
    stdio. Returns the message to print, or ``None`` when the gate can be
    satisfied.
    """
    jurisdictions = getattr(policy, "allowed_caller_jurisdictions", None)
    if not jurisdictions:
        return None
    named = ", ".join(jurisdictions)
    cross_border = (
        f"  Or set sovereignty.crossBorderTransfer: true if the data may leave {named}.\n"
    )
    if transport != "http" or http_auth is None:
        return (
            f"fluid mcp output-port: refusing to serve over {transport!r}.\n"
            f"  This contract pins sovereignty.jurisdiction to {named}, so every tool "
            "call needs a cryptographically verified caller jurisdiction.\n"
            f"  {transport!r} carries no headers, so no credential can supply one and "
            "every call would be denied.\n"
            "  Serve it over HTTP with JWT auth instead:\n"
            "    FLUID_MCP_AUTH_MODE=jwt fluid mcp output-port serve --transport http\n"
            "  (plus FLUID_MCP_JWT_ISSUER / _AUDIENCE / _JWKS_URL)\n"
            f"{cross_border}"
        )
    reason = _jurisdiction_refusal_reason(http_auth)
    if reason is None:
        return None
    headline, cause, fix = reason
    return (
        f"fluid mcp output-port: {headline}.\n"
        f"  This contract pins sovereignty.jurisdiction to {named}, so every tool call "
        f"needs a verified caller jurisdiction, but {cause}. Every call would be denied.\n"
        f"{fix}"
        f"{cross_border}"
    )


def _jurisdiction_refusal_reason(http_auth: AuthValidator) -> Optional[Tuple[str, str, str]]:
    """Why ``http_auth`` can never stamp a verified caller jurisdiction, as the
    refusal's ``(headline, cause, fix)``, or ``None`` when it can.

    The jurisdiction a pinned contract checks is read from the attributes the
    HTTP auth gate stamps on a request it has authenticated. Only a validated
    JWT whose claim mapping sends a claim to the ``jurisdiction`` attribute puts
    one there: a shared token carries no claims, and a trusted proxy forwards
    only a client certificate's CN and fingerprint. So three kinds of HTTP auth
    never can: auth that is off (``none``; ``shared-token`` without
    ``FLUID_MCP_AUTH_TOKEN``, which an unset ``FLUID_MCP_AUTH_MODE`` also means;
    ``jwt`` without its issuer, audience and JWKS URL), ``shared-token`` auth,
    and ``jwt`` auth whose ``FLUID_MCP_JWT_CLAIM_MAPPING`` maps no claim to
    ``jurisdiction``. No configured value is ever part of the result.
    """
    from fluid_build.output_ports.mcp.auth import JURISDICTION_ATTR

    use_jwt = (
        "  Set FLUID_MCP_AUTH_MODE=jwt with FLUID_MCP_JWT_ISSUER, FLUID_MCP_JWT_AUDIENCE "
        "and FLUID_MCP_JWT_JWKS_URL, and map your IdP's jurisdiction claim with "
        "FLUID_MCP_JWT_CLAIM_MAPPING if it is not already called 'jurisdiction'.\n"
    )
    if not http_auth.is_enabled():
        return (
            "refusing to serve unauthenticated",
            f"HTTP auth is off ({http_auth.disabled_reason()}), so no claim is ever verified",
            use_jwt,
        )
    if http_auth.mode != "jwt":
        return (
            f"refusing to serve with {http_auth.mode} auth",
            "a shared token carries no claims, and a trusted proxy forwards only a client "
            "certificate's CN and fingerprint, so no jurisdiction is ever verified",
            use_jwt,
        )
    if JURISDICTION_ATTR in http_auth.jwt_claim_mappings.values():
        return None
    return (
        f"refusing to serve: no JWT claim maps to {JURISDICTION_ATTR!r}",
        f"FLUID_MCP_JWT_CLAIM_MAPPING maps no claim to the {JURISDICTION_ATTR!r} caller "
        "attribute, so no jurisdiction is ever verified",
        "  Map your IdP's jurisdiction claim to it: "
        f"FLUID_MCP_JWT_CLAIM_MAPPING=<claim>={JURISDICTION_ATTR}\n",
    )


def _cert_identity_gate_unsatisfiable(
    *, transport: str, http_auth: Optional[AuthValidator]
) -> Optional[str]:
    """Refuse at startup an HTTP gateway relying on a proxy it would ignore.

    ``client_cn`` / ``client_fingerprint`` bind only from the ``X-Client-CN`` /
    ``X-Client-Fingerprint`` headers of a trusted proxy, and the gateway reads those
    only on a request its auth middleware has authenticated (``shared-token`` with a
    token, or ``jwt`` with issuer, audience and JWKS URL). So an HTTP gateway with
    ``FLUID_MCP_TRUSTED_PROXIES`` set and auth not actually enabled looks protected
    and is not: no certificate would ever be honoured, and anyone who can reach it
    could call it. stdio reads no headers, so it is not refused here.

    Like ``_jurisdiction_gate_unsatisfiable`` this turns a deployment that looks
    protected and is not into one message at startup. Returns the message, or
    ``None`` when serving is fine.
    """
    if transport != "http" or http_auth is None or http_auth.is_enabled():
        return None
    if not http_auth.trusted_proxies:
        return None
    return (
        "fluid mcp output-port: refusing to serve unauthenticated.\n"
        f"  FLUID_MCP_TRUSTED_PROXIES is set, but HTTP auth is off "
        f"({http_auth.disabled_reason()}). "
        "The gateway reads a trusted proxy's X-Client-CN / X-Client-Fingerprint "
        "headers only on an authenticated request, so no client certificate would "
        "ever be honoured, and anyone who can reach the gateway could call it.\n"
        "  Enable auth: FLUID_MCP_AUTH_MODE=shared-token with FLUID_MCP_AUTH_TOKEN "
        "(the token the proxy sends), or FLUID_MCP_AUTH_MODE=jwt with "
        "FLUID_MCP_JWT_ISSUER, FLUID_MCP_JWT_AUDIENCE and FLUID_MCP_JWT_JWKS_URL.\n"
        "  If no proxy forwards client certificates, unset FLUID_MCP_TRUSTED_PROXIES.\n"
    )


def _row_filter_gate_unsatisfiable(
    expose: Mapping[str, Any],
    *,
    transport: str,
    http_auth: Optional[AuthValidator],
    contract: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Refuse at startup an expose whose row filters no request could satisfy.

    Every read of an expose that declares ``policy.authz.rowFilters`` is limited to
    the rows the caller's verified principal may read, and refused when the request
    carries none. A principal binds only from a JWT claim mapped to it
    (``FLUID_MCP_JWT_CLAIM_MAPPING=<claim>=principal``), so stdio, HTTP with auth off,
    ``shared-token`` (a token carries no identity) and ``jwt`` without that mapping
    would deny every call. A policy every call refuses is refused here too, with the
    reason: the old ``policy.rowFilters`` key, a filter that cannot be applied, or a
    predicate the binding's engine reads differently (checked as the driver the binding
    resolves to reads it). Returns the message, or ``None`` when serving is fine.
    """
    from fluid_build.output_ports.mcp.auth import PRINCIPAL_ATTR
    from fluid_build.output_ports.mcp.drivers import registered_driver_name
    from fluid_build.output_ports.mcp.query_compiler import (
        RowFilterIdentityMissing,
        row_filter_predicate,
    )

    try:
        # Parsed as the first call would be, with no principal: a policy with row
        # filters then ends in RowFilterIdentityMissing, one without them in None.
        if (
            row_filter_predicate(
                expose, {}, dialect=registered_driver_name(expose), contract=contract
            )
            is None
        ):
            return None
    except RowFilterIdentityMissing:
        # Every filter applies once a request names a principal; whether a request can
        # carry a verified one is checked below.
        pass
    except Exception as exc:  # noqa: BLE001 - every other failure refuses every call
        return (
            "fluid mcp output-port: refusing to serve: this expose's row filters cannot "
            f"be applied.\n  {exc}\n"
        )
    mapped = (
        transport == "http"
        and http_auth is not None
        and http_auth.is_enabled()
        and http_auth.mode == "jwt"
        and PRINCIPAL_ATTR in http_auth.jwt_claim_mappings.values()
    )
    if mapped:
        return None
    if transport != "http" or http_auth is None:
        why = f"{transport!r} carries no verified identity"
    elif not http_auth.is_enabled():
        why = f"HTTP auth is off ({http_auth.disabled_reason()})"
    elif http_auth.mode != "jwt":
        why = f"FLUID_MCP_AUTH_MODE={http_auth.mode} carries no caller identity"
    else:
        why = "no JWT claim is mapped to the principal"
    return (
        "fluid mcp output-port: refusing to serve: this expose declares "
        "policy.authz.rowFilters, which limit each caller to the rows its principal may "
        f"read, and {why}, so every call would be refused.\n"
        "  Serve it over HTTP with JWT auth and map the claim that carries a caller's "
        "principal:\n"
        "    FLUID_MCP_AUTH_MODE=jwt FLUID_MCP_JWT_ISSUER=... FLUID_MCP_JWT_AUDIENCE=... "
        "FLUID_MCP_JWT_JWKS_URL=... \\\n"
        "    FLUID_MCP_JWT_CLAIM_MAPPING=<claim>=principal \\\n"
        "      fluid mcp output-port serve <contract> --transport http\n"
    )


def _column_policy_refusal(expose: Mapping[str, Any]) -> Optional[str]:
    """Why the expose cannot be served with its column restrictions, or ``None``. Each driver
    computes them as it is built, on the first call; said here, the server does not start."""
    from fluid_build.output_ports.mcp.drivers.base import EngineDriver
    from fluid_build.policy.column_selection import ColumnSelectionError

    try:
        EngineDriver._compute_restricted_columns(expose)
    except ColumnSelectionError as exc:
        return f"fluid mcp output-port: {exc}. {exc.fix}\n"
    return None


def _tool_name_refusal(policy: OutputPortPolicy) -> Optional[str]:
    """The startup refusal for an ``--allow-tools`` / ``--deny-tools`` name that
    names no output-port tool, or ``None``.

    Mirrors ``fluid mcp serve`` (``cli.mcp.policy.tool_name_refusal``): a mistyped
    deny name would otherwise deny nothing and leave the tool callable.
    """
    from fluid_build.output_ports.mcp import OUTPUT_PORT_TOOL_CAPABILITIES as known

    lines = []
    for flag, names in (
        ("--allow-tools", policy.allowed_tools or ()),
        ("--deny-tools", policy.denied_tools),
    ):
        unknown = [name for name in names if name not in known]
        if unknown:
            lines.append(
                f"fluid mcp output-port serve: {flag} names no such tool: {', '.join(unknown)}."
            )
    if not lines:
        return None
    lines.append(f"  Tools: {', '.join(sorted(known))}.")
    return "\n".join(lines) + "\n"


def _readable_paths(args: Any, contract_path: Path) -> Tuple[Path, ...]:
    """The directories ``serve`` and ``doctor`` read files from: ``--readable-paths``, else the
    contract's directory."""
    given = _csv(getattr(args, "readable_paths", None))
    if given:
        return tuple(Path(p).expanduser().resolve() for p in given)
    return (contract_path.parent.resolve(),)


def _build_policy(args, *, contract_path: Path, expose, contract=None) -> OutputPortPolicy:
    allow_tools = _csv(getattr(args, "allow_tools", None))
    deny_tools = _csv(getattr(args, "deny_tools", None))
    # CLI agentPolicy overrides — None passes through to the
    # contract value via the factory; an empty CSV resolves to ()
    # (empty tuple), which is the operator saying "deny everything".
    cli_allow_models = _opt_csv_tuple(getattr(args, "allow_models", None))
    cli_deny_models = _opt_csv_tuple(getattr(args, "deny_models", None))
    cli_allow_use_cases = _opt_csv_tuple(getattr(args, "allow_use_cases", None))
    cli_deny_use_cases = _opt_csv_tuple(getattr(args, "deny_use_cases", None))

    from fluid_build.output_ports.mcp import OutputPortPolicy

    return OutputPortPolicy.from_contract_and_flags(
        expose=expose,
        contract=contract,
        contract_path=contract_path,
        read_only=True,
        allowed_tools=tuple(allow_tools) if allow_tools else None,
        denied_tools=tuple(deny_tools),
        readable_paths=_readable_paths(args, contract_path),
        allow_free_form_sql=bool(getattr(args, "allow_sql", False)),
        max_sample_rows=int(getattr(args, "max_sample_rows", 100) or 100),
        cli_allowed_models=cli_allow_models,
        cli_denied_models=cli_deny_models,
        cli_allowed_use_cases=cli_allow_use_cases,
        cli_denied_use_cases=cli_deny_use_cases,
    )


def _opt_csv_tuple(value: Optional[str]) -> Optional[Tuple[str, ...]]:
    """Convert CLI CSV (or None) into the optional tuple shape the
    factory expects.

    None means "fall through to contract value"; an empty CSV
    string yields the empty tuple () which is the operator saying
    "deny everything by intent" — both shapes are preserved.
    """
    if value is None:
        return None
    parts = _csv(value)
    return tuple(parts)


def _csv(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _render_output_port_guide() -> int:
    """Render a friendly walkthrough when an operator runs
    ``fluid mcp output-port`` with no further subcommand."""
    try:
        from fluid_build.cli._subcommand_guide import (
            SubcommandEntry,
            SubcommandGuide,
            render_subcommand_guide,
        )
    except ImportError:  # pragma: no cover
        sys.stdout.write("Usage: fluid mcp output-port serve <contract> --expose-id <id>\n")
        return 0
    entries = [
        SubcommandEntry(
            name="serve",
            description=(
                "Run the consumer-side MCP server bound to one expose: stdio "
                "by default, or --transport http for MCP Streamable HTTP at "
                "/mcp. Use --allow-sql for free-form SQL or --max-sample-rows "
                "to tune the sample cap."
            ),
            example=(
                "fluid mcp output-port serve contract.fluid.yaml " "--expose-id customer_profiles"
            ),
        ),
    ]
    guide = SubcommandGuide(
        command_path="fluid mcp output-port",
        headline=(
            "Serve a FLUID data product expose to MCP consumers — Claude "
            "Code, Cursor, internal copilots, custom agents."
        ),
        entries=entries,
        hint_provider=None,
        quick_start=(
            "fluid mcp output-port serve contract.fluid.yaml "
            "--expose-id <id>  (stdio; add --transport http for remote clients)"
        ),
    )
    return render_subcommand_guide(guide)
