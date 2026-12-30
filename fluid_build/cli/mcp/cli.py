# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
MCP CLI entry point — argparse registration and ``run()``.

Split from ``fluid_build.cli.mcp`` (issue #11) to reduce the 2 446-line
monolith into focused, testable modules.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from fluid_build.cli.mcp.models import COMMAND, DEFAULT_WRITABLE_NAMESPACES
from fluid_build.cli.mcp.policy import (
    _build_fastmcp_app,
    _build_policy_from_args,
    _set_policy,
    tool_name_refusal,
)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        COMMAND, help="Serve forge's authoring tools over MCP (stdio or HTTP)"
    )
    # ``required=False`` so a bare ``fluid mcp`` doesn't blow up
    # with the bare-bones argparse "the following arguments are
    # required: mcp_action" error.  ``run`` catches the
    # ``mcp_action is None`` case and renders a Rich-friendly panel
    # describing the ``serve`` action.
    parser.set_defaults(func=run)
    sp = parser.add_subparsers(dest="mcp_action", required=False)
    serve = sp.add_parser(
        "serve",
        help="Run the MCP server (stdio, or --transport http for remote clients)",
    )
    serve.add_argument(
        "--read-only",
        action="store_true",
        help="Reject any tool that mutates files or store namespaces.",
    )
    serve.add_argument(
        "--allow-tools",
        default=None,
        metavar="TOOL[,TOOL...]",
        help=(
            "Comma-separated allowlist of tool names. Tools outside the "
            "list are blocked and hidden from tools/list. A name that is "
            "not a tool stops the server. Default: all tools allowed."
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
            "Comma-separated filesystem roots path-based read tools may inspect. "
            "Paths are resolved at startup. Default: current working directory."
        ),
    )
    serve.add_argument(
        "--writable-paths",
        default=None,
        metavar="PATH[,PATH...]",
        help=(
            "Comma-separated filesystem roots mutating tools may write "
            "under. Paths are resolved at startup. Default: current "
            "working directory."
        ),
    )
    serve.add_argument(
        "--writable-namespaces",
        default=None,
        metavar="NS[,NS...]",
        help=(
            "Comma-separated store namespaces mutating tools may write "
            "to. Default: " + ",".join(DEFAULT_WRITABLE_NAMESPACES) + "."
        ),
    )
    serve.add_argument(
        "--allow-inline-credentials",
        action="store_true",
        help=(
            "Permit MCP clients to pass raw catalog credentials via "
            "``credentials.inline``. OFF by default because the MCP "
            "wire is normally LLM-facing and the contract is that "
            "the server only accepts ``credential_id`` lookups. Turn "
            "this on only for trusted in-process CLI harnesses. An "
            "inline block that authenticates as this host also needs "
            "--allow-metadata-service: one with no non-blank key, secret or token "
            "of its own as a value, a path to a file on this host (a key file, "
            "gcloud ADC), a named AWS profile, or an endpoint this host's netrc "
            "or DataHub settings would sign in to. A server the block names is "
            "refused when its address is not public, unless "
            "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST lists its host."
        ),
    )
    serve.add_argument(
        "--allow-metadata-service",
        action="store_true",
        help=(
            "Permit inline credential blocks that authenticate as this host (instance role, "
            "workload identity, gcloud ADC, a named AWS profile, a key file on this host, a "
            "netrc login, an Azure CLI or browser login). "
            "OFF by default: they use this host's ambient cloud identity, so they are refused "
            "unless the operator opts in, and so is a client's ``allow_metadata_service``. "
            "FLUID_ALLOW_METADATA_SERVICE=1 in the server's environment opts in too. Either way "
            "it holds for a call that does not ask for it. A source named by ``credential_id`` needs "
            "neither: it is read as the operator saved it."
        ),
    )
    from fluid_build.cli import mcp_output_port as _output_port

    _output_port.add_http_transport_arguments(serve, default_port=_output_port.AUTHORING_HTTP_PORT)
    serve.set_defaults(func=run)
    # Attach the consumer-side output-port action group under the
    # same ``fluid mcp`` parent so operators see one MCP surface
    # with two distinct flavours (authoring vs consumption).
    _output_port.attach_to_mcp_subparsers(sp)


def run(args, logger: logging.Logger) -> int:
    action = getattr(args, "mcp_action", None)
    if action is None:
        # Bare ``fluid mcp`` — render the friendly guide instead of
        # exiting non-zero with a generic "subcommand required" error.
        return _render_mcp_guide()
    if action == "serve":
        policy = _build_policy_from_args(args)
        refusal = tool_name_refusal(policy)
        if refusal is not None:
            sys.stderr.write(refusal)
            sys.stderr.flush()
            return 2
        # Build first: when the SDK is missing this raises, and the process must
        # not be left with a policy installed for a server that never started.
        app = _build_fastmcp_app(policy)
        if (getattr(args, "transport", None) or "stdio") == "http":
            return _serve_http(app, policy, args, logger)
        _set_policy(policy)
        # Over stdio the client shares this machine, so an offloaded result is
        # also written to a file it can open (fluid_build/cli/mcp/artifacts.py).
        from fluid_build.cli.mcp import artifacts

        artifacts.write_files_for_local_client()
        try:
            asyncio.run(app.run_stdio_async())
        except KeyboardInterrupt:
            return 0
        return 0
    # ``output-port`` (and any future action) supplies its own
    # ``func`` via attach_to_mcp_subparsers; argparse calls it
    # automatically. We only reach this branch when an action
    # exists but didn't set ``func`` — keep it informative.
    func = getattr(args, "func", None)
    if callable(func):
        return func(args, logger)
    return 1


def _serve_http(app, policy, args, logger: logging.Logger) -> int:
    """Serve ``app`` over MCP Streamable HTTP (``fluid_build._mcp_http``).

    Auth comes from the same ``FLUID_MCP_AUTH_*`` variables as the output port.
    A bad value, or an unauthenticated non-loopback ``--host``, stops here with
    exit 2 before anything listens.
    """
    from fluid_build import _mcp_http
    from fluid_build._mcp_compat import lowlevel_server
    from fluid_build.cli.mcp_output_port import AUTHORING_HTTP_PORT, _http_auth_validator

    command = "fluid mcp serve"
    host = getattr(args, "host", None) or "127.0.0.1"
    port = int(getattr(args, "port", None) or AUTHORING_HTTP_PORT)
    validator = _http_auth_validator()
    refusal = _mcp_http.bind_refusal(command=command, host=host, port=port, validator=validator)
    if refusal is not None:
        sys.stderr.write(refusal)
        sys.stderr.flush()
        return 2
    _set_policy(policy)
    # Many clients share this process's event loop: keep tools off it.
    from fluid_build.cli.mcp import server as _server

    _server.serve_tools_off_loop()
    sys.stderr.write(
        _mcp_http.startup_message(
            command=command, host=host, port=port, validator=validator, what="these tools"
        )
    )
    sys.stderr.flush()
    try:
        asyncio.run(
            _mcp_http.serve_streamable_http(
                lowlevel_server(app),
                command=command,
                host=host,
                port=port,
                validator=validator,
                logger=logger,
            )
        )
    except KeyboardInterrupt:
        return 0
    return 0


def _render_mcp_guide() -> int:
    """Render an intuitive guide for ``fluid mcp`` with no
    subcommand.  Today there's only one sub-action (``serve``),
    so the panel doubles as a walkthrough of the most useful
    flags rather than a multi-row picker.
    """

    from fluid_build.cli._subcommand_guide import (
        SubcommandEntry,
        SubcommandGuide,
        render_subcommand_guide,
    )

    entries = [
        SubcommandEntry(
            name="serve",
            description=(
                "Run the MCP server.  Exposes the staged forge tool "
                "surface (source-catalog reads, contract validation, "
                "logical-model edits) over stdio for Claude Code, Cursor, "
                "Continue, and any MCP client that starts it, or over "
                "Streamable HTTP (--transport http) for remote clients "
                "and agent harnesses."
            ),
            example="fluid mcp serve --read-only",
        ),
        SubcommandEntry(
            name="serve --transport http",
            description=(
                "Serve the same tools at http://127.0.0.1:8766/mcp. Set "
                "FLUID_MCP_AUTH_TOKEN to a random value of 32 or more "
                "characters to require a token (clients send it in an "
                "Authorization header, scheme Bearer); any --host other "
                "than loopback needs one."
            ),
            example="fluid mcp serve --transport http",
        ),
    ]
    guide = SubcommandGuide(
        command_path="fluid mcp",
        headline=(
            "Serve forge tools over the Model Context Protocol so MCP "
            "clients can drive forge from inside the editor."
        ),
        entries=entries,
        # Single-subcommand surface; the recommendation is implicit.
        hint_provider=None,
        quick_start=(
            "fluid mcp serve --read-only "
            "(safe default — denies any tool that mutates files or store namespaces)"
        ),
    )
    return render_subcommand_guide(guide)
