# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Drive ``fluid mcp output-port serve`` in a test, with the transport stubbed out.

:func:`serve_runner` sets the auth environment a start needs, replaces the stdio transport with a
recorder, and returns a callable that runs the command's handler with the flags it is given and
answers ``(exit code, stderr, [what the transport was started with])``. With ``checked=False`` a
start goes past the check of the contract, for a test of a refusal behind it: each of those holds
by itself, also for a contract that the check does not let through today.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from fluid_build.cli import mcp_output_port as cli_module

Run = Callable[..., Tuple[int, str, List[Dict[str, Any]]]]


def serve_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    contract: Path,
    *,
    expose_id: Optional[str] = None,
) -> Run:
    pytest.importorskip("mcp")
    monkeypatch.setenv("FLUID_AUDIT_ROOT", str(tmp_path / "audit"))
    monkeypatch.setenv("FLUID_MCP_AUTH_MODE", "shared-token")
    monkeypatch.setenv("FLUID_MCP_AUTH_TOKEN", "t" * 32)
    started: List[Dict[str, Any]] = []

    def _fake_run_stdio(**kwargs: Any) -> int:
        started.append(kwargs)
        return 0

    monkeypatch.setattr("fluid_build.output_ports.mcp.run_stdio", _fake_run_stdio)

    def _serve(transport: str = "stdio", *, checked: bool = True, **flags: Any):
        values: Dict[str, Any] = {
            "contract": str(contract),
            "env": None,
            "expose_id": expose_id,
            "allow_tools": None,
            "deny_tools": None,
            "readable_paths": None,
            "allow_sql": False,
            "max_sample_rows": 100,
            "query_timeout_seconds": 60.0,
            "transport": transport,
            "host": "127.0.0.1",
            "port": 8765,
            "allow_models": None,
            "deny_models": None,
            "allow_use_cases": None,
            "deny_use_cases": None,
        }
        values.update(flags)
        args = type("Args", (), values)()
        with monkeypatch.context() as patched:
            if not checked:
                patched.setattr(cli_module, "_contract_refusal", lambda *_, **__: None)
            rc = cli_module._run_serve(args, logging.getLogger("test"))
        return rc, capsys.readouterr().err, started

    return _serve
