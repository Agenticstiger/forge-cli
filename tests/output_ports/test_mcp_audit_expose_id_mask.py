# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The expose id an audit event and a span attribute record is masked.

An expose id can be a URL with a password. The audit files and the span attributes carry the
id masked; the protocol surface (resource name, describe payload) is left as the contract has
it.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

pytest.importorskip("mcp")

from fluid_build._mcp_compat import (  # noqa: E402
    open_inmemory_session,
    self_attesting_client_kwargs,
)
from fluid_build.output_ports.mcp import OutputPortMcpServer, OutputPortPolicy  # noqa: E402

from ._fixtures import make_expose, write_customer_csv  # noqa: E402

PASSWORD = "Zq7wvNk3pLm9"  # pragma: allowlist secret
URL_ID = f"postgresql://gym:{PASSWORD}@db.gym.example/members"


class _Span:
    def __init__(self, sink: List[Dict[str, Any]]) -> None:
        self.attrs: Dict[str, Any] = {}
        sink.append(self.attrs)

    def set_attribute(self, key: str, value: Any) -> None:
        self.attrs[key] = value


class _Tracer:
    def __init__(self) -> None:
        self.spans: List[Dict[str, Any]] = []

    @contextlib.contextmanager
    def start_as_current_span(self, _name: str):
        yield _Span(self.spans)


async def _call_describe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expose_id: str):
    audit_root = tmp_path / "audit"
    monkeypatch.setenv("FLUID_AUDIT_ROOT", str(audit_root))
    tracer = _Tracer()
    monkeypatch.setattr("fluid_build.output_ports.mcp.server._get_tracer", lambda: tracer)
    csv_path = write_customer_csv(tmp_path / "customers.csv")
    expose = make_expose(
        expose_id=expose_id,
        binding={
            "platform": "local",
            "format": "csv",
            "location": {"path": str(csv_path), "table": "customer_profiles"},
        },
    )
    contract = {
        "fluidVersion": "0.7.4",
        "kind": "DataProduct",
        "id": "gym.local.demo",
        "exposes": [expose],
    }
    policy = OutputPortPolicy.from_contract_and_flags(
        expose=expose, cli_allowed_models=("audit-driver",), readable_paths=(tmp_path.resolve(),)
    )
    server = OutputPortMcpServer(contract=contract, expose=expose, policy=policy)
    async with open_inmemory_session(
        server.server, **self_attesting_client_kwargs("audit-test", "1.0.0", model="audit-driver")
    ) as client:
        await client.call_tool("describe", {})
    files = sorted(audit_root.rglob("*_data_access.json"))
    return [f.read_text(encoding="utf-8") for f in files], tracer.spans


@pytest.mark.asyncio
async def test_a_url_password_in_the_expose_id_is_not_in_the_audit_files_or_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts, spans = await _call_describe(tmp_path, monkeypatch, URL_ID)
    assert texts, "no audit file was written"
    assert spans, "no span was recorded"
    assert PASSWORD not in "".join(texts)
    assert PASSWORD not in json.dumps(spans)
    assert "db.gym.example" in "".join(texts)


@pytest.mark.asyncio
async def test_an_ordinary_expose_id_is_recorded_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts, spans = await _call_describe(tmp_path, monkeypatch, "visits")
    assert '"exposeId": "visits"' in "".join(texts)
    assert any(span.get("fluid.expose_id") == "visits" for span in spans)
