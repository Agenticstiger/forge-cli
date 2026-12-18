# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the output-port gateway does when it cannot write an audit record.

The record that says a call was allowed is written before the tool runs. When the expose
declares ``agentPolicy.auditRequired: true`` and that record cannot be written, nothing is
served. Otherwise the call is served and the failure is logged at WARNING, not at DEBUG.
The record is also mirrored to the configured Store when ``FLUID_AUDIT_ROOT`` redirects the
files, which an explicit ``root`` used to switch off.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

pytest.importorskip("mcp")

from fluid_build._mcp_compat import (  # noqa: E402
    open_inmemory_session,
    self_attesting_client_kwargs,
)
from fluid_build.copilot.store import audit_trail  # noqa: E402
from fluid_build.output_ports.mcp import OutputPortMcpServer, OutputPortPolicy  # noqa: E402

from ._fixtures import make_expose, write_customer_csv  # noqa: E402


@pytest.fixture(autouse=True)
def _own_working_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)


def _is_error(result: Any) -> bool:
    """``isError`` on mcp 1.x, ``is_error`` on 2.x."""
    value = getattr(result, "isError", None)
    return bool(getattr(result, "is_error", False) if value is None else value)


def _server(
    tmp_path: Path, *, audit_required: Any = None, agent_policy: Any = None
) -> OutputPortMcpServer:
    csv_path = write_customer_csv(tmp_path / "customers.csv")
    expose = make_expose(
        binding={
            "platform": "local",
            "format": "csv",
            "location": {"path": str(csv_path), "table": "customer_profiles"},
        },
    )
    if audit_required is not None:
        expose["policy"] = {"agentPolicy": {"auditRequired": audit_required}}
    if agent_policy is not None:
        expose["policy"] = {"agentPolicy": agent_policy}
    contract = {
        "fluidVersion": "0.7.4",
        "kind": "DataProduct",
        "id": "gym.local.demo",
        "exposes": [expose],
    }
    policy = OutputPortPolicy.from_contract_and_flags(
        expose=expose, cli_allowed_models=("audit-driver",), readable_paths=(tmp_path.resolve(),)
    )
    return OutputPortMcpServer(contract=contract, expose=expose, policy=policy)


def _unwritable_audit_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An audit root below a regular file: creating it fails with NotADirectoryError."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a folder", encoding="utf-8")
    monkeypatch.setenv("FLUID_AUDIT_ROOT", str(blocker / "audit"))


async def _call(server: OutputPortMcpServer, tool: str = "describe") -> Any:
    async with open_inmemory_session(
        server.server, **self_attesting_client_kwargs("audit-test", "1.0.0", model="audit-driver")
    ) as client:
        return await client.call_tool(tool, {})


def _text(result: Any) -> str:
    return "".join(getattr(block, "text", "") for block in result.content)


# The schema defaults ``auditRequired`` to true, so a block that leaves the key out requires it.
REQUIRING_BLOCKS = [{"auditRequired": True}, {"canStore": False}, {}, {"auditRequired": None}]


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_policy", REQUIRING_BLOCKS)
async def test_a_required_audit_that_cannot_be_written_serves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_policy: Dict[str, Any]
) -> None:
    _unwritable_audit_root(tmp_path, monkeypatch)

    result = await _call(_server(tmp_path, agent_policy=agent_policy))

    assert _is_error(result)
    body = json.loads(_text(result))
    assert body["error"] == "AuditUnavailable"
    assert "customer_id" not in _text(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_policy", REQUIRING_BLOCKS)
async def test_a_required_audit_that_can_be_written_serves_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_policy: Dict[str, Any]
) -> None:
    monkeypatch.setenv("FLUID_AUDIT_ROOT", str(tmp_path / "audit"))

    result = await _call(_server(tmp_path, agent_policy=agent_policy))

    assert not _is_error(result)
    assert "customer_id" in _text(result)
    assert list((tmp_path / "audit").rglob("*_data_access.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_required", [None, False])
async def test_an_optional_audit_failure_is_logged_at_warning_and_the_call_is_served(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    audit_required: Any,
) -> None:
    _unwritable_audit_root(tmp_path, monkeypatch)

    with caplog.at_level(logging.DEBUG, logger="fluid.output_port.mcp.server"):
        result = await _call(_server(tmp_path, audit_required=audit_required))

    assert not _is_error(result)
    assert "customer_id" in _text(result)
    failures = [r for r in caplog.records if r.getMessage() == "output_port_audit_write_failed"]
    assert failures, "the failed audit write was not logged"
    assert all(r.levelno == logging.WARNING for r in failures)
    assert failures[0].tool == "describe"
    assert failures[0].exception_type in {"NotADirectoryError", "FileExistsError"}
    assert failures[0].audit_required is False


@pytest.mark.asyncio
async def test_a_denied_call_is_still_a_denial_when_the_audit_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unwritable_audit_root(tmp_path, monkeypatch)
    server = _server(tmp_path, audit_required=True)

    async with open_inmemory_session(
        server.server,
        **self_attesting_client_kwargs("audit-test", "1.0.0", model="not-allowed-model"),
    ) as client:
        result = await client.call_tool("describe", {})

    assert _is_error(result)
    assert json.loads(_text(result))["error"] == "AgentPolicyDenied"


@pytest.mark.asyncio
async def test_a_bad_webhook_setting_does_not_turn_a_written_record_into_a_failed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLUID_AUDIT_ROOT", str(tmp_path / "audit"))
    monkeypatch.setenv("FLUID_MCP_AUDIT_WEBHOOK_URL", "https://siem.gym.example/hook")
    monkeypatch.setenv("FLUID_MCP_AUDIT_WEBHOOK_TIMEOUT_SECONDS", "not-a-number")

    result = await _call(_server(tmp_path, audit_required=True))

    assert not _is_error(result)
    assert list((tmp_path / "audit").rglob("*_data_access.json"))


def test_a_store_that_raises_does_not_fail_the_file_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("store down")

    monkeypatch.setattr(audit_trail, "_route_to_store", _boom)

    path = audit_trail.write_audit_event(
        "data_access", payload={"tool": "x"}, root=tmp_path, mirror_to_store=True
    )

    assert path.exists()


# --- the Store mirror --------------------------------------------------------------------


@pytest.fixture
def mirrored(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[str, Dict[str, Any]]]:
    sent: List[Tuple[str, Dict[str, Any]]] = []

    def _record(event: str, document: Dict[str, Any], _when: Any) -> bool:
        sent.append((event, document))
        return True

    monkeypatch.setattr(audit_trail, "_route_to_store", _record)
    return sent


@pytest.mark.asyncio
async def test_the_gateway_mirrors_a_record_to_the_store_when_the_audit_root_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mirrored: List[Tuple[str, Dict[str, Any]]]
) -> None:
    monkeypatch.setenv("FLUID_AUDIT_ROOT", str(tmp_path / "audit"))

    await _call(_server(tmp_path, audit_required=None))

    assert [event for event, _ in mirrored] == ["data_access"]
    assert mirrored[0][1]["payload"]["tool"] == "describe"


def test_an_explicit_root_alone_still_keeps_the_write_local(
    tmp_path: Path, mirrored: List[Tuple[str, Dict[str, Any]]]
) -> None:
    audit_trail.write_audit_event("data_access", payload={"tool": "x"}, root=tmp_path)

    assert mirrored == []


def test_a_root_with_mirroring_asked_for_writes_both(
    tmp_path: Path, mirrored: List[Tuple[str, Dict[str, Any]]]
) -> None:
    path = audit_trail.write_audit_event(
        "data_access", payload={"tool": "x"}, root=tmp_path, mirror_to_store=True
    )

    assert path.exists()
    assert len(mirrored) == 1


def test_no_root_mirrors_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mirrored: List[Tuple[str, Dict[str, Any]]]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    audit_trail.write_audit_event("data_access", payload={"tool": "x"})

    assert len(mirrored) == 1
