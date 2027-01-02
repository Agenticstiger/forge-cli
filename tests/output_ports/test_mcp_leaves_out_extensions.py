# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a 0.8 contract says in ``extensions`` reaches no model through the MCP gateway.

The gateway hands a contract out three ways: the ``describe`` tool and the resources
``contract.yaml`` and ``expose.json``. The person who starts it reads once what was left out.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
import yaml

pytest.importorskip("mcp")

from fluid_build import _forge_extensions as ext  # noqa: E402
from fluid_build.output_ports.mcp._handlers import tool_describe  # noqa: E402
from fluid_build.output_ports.mcp.server import _read_resource_payload  # noqa: E402
from tests.data_rules_product import MARKS, new_product  # noqa: E402
from tests.output_ports._serve_harness import serve_runner  # noqa: E402
from tests.test_extension_content import NAME, PREVIEW, contract  # noqa: E402

pytestmark = pytest.mark.unit


def _payloads(document: Dict[str, Any]) -> Dict[str, str]:
    (expose,) = document["exposes"]
    descriptor = SimpleNamespace(
        platform="local",
        format="csv",
        table_reference="sales",
        dialect="duckdb",
        capabilities={},
    )
    state = SimpleNamespace(
        contract=document,
        expose=expose,
        get_driver=lambda: SimpleNamespace(descriptor=lambda: descriptor),
    )
    read = {
        uri: _read_resource_payload(uri=uri, contract=document, expose=expose)
        for uri in ("fluid://p/contract.yaml", "fluid://p/expose.json")
    }
    return {"describe": repr(tool_describe(state)), **read}


def test_no_payload_holds_what_an_extension_says() -> None:
    document = contract()

    payloads = _payloads(document)

    for name, text in payloads.items():
        assert "MARKER-" not in text and NAME not in text, f"{name}: {text}"
        # The columns themselves stay, the nested one too.
        assert "sale_id" in text and "code" in text, f"{name}: {text}"
    assert yaml.safe_load(payloads["fluid://p/contract.yaml"])["builds"][0]["properties"][
        "duckdb"
    ] == {"extensions": ["httpfs"]}, "a setting of a tool stays"
    assert document == contract(), "the contract the gateway holds is not changed"


def test_a_contract_before_0_8_is_shown_as_written() -> None:
    payloads = _payloads(contract("0.7.6"))

    # ``describe`` shows the columns of the expose; the two resources show the expose, and
    # ``contract.yaml`` the whole contract. A binding is shown by its place alone, always.
    for place in ("column", "nested"):
        for name, text in payloads.items():
            assert f"MARKER-{place}" in text, f"{name}: {place}"
    assert "MARKER-output" in payloads["fluid://p/expose.json"]
    for place in ("contract", "output", "build", "environment"):
        assert f"MARKER-{place}" in payloads["fluid://p/contract.yaml"]


def test_the_start_says_once_what_was_left_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    document = contract(PREVIEW)
    document["exposes"][0]["binding"] = {
        "platform": "local",
        "format": "csv",
        "location": {"path": "data/sales.csv"},
        "extensions": {NAME: {"note": "MARKER-binding"}},
    }
    document["builds"] = [
        {
            "id": "make",
            "pattern": "embedded-logic",
            "engine": "sql",
            "outputs": ["sales"],
            "extensions": {NAME: {"note": "MARKER-build"}},
            "properties": {"sql": "SELECT 'a' AS sale_id"},
        }
    ]
    del document["environments"]
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    with caplog.at_level(logging.WARNING):
        code, err, started = serve_runner(tmp_path, monkeypatch, capsys, path)()

    assert code == 0 and started, err
    (line,) = [r.getMessage() for r in caplog.records if r.name == "fluid.extensions"]
    assert line.startswith(f"The MCP gateway left out the content of the extension(s) {NAME} (at ")
    assert "MARKER-" not in line


def test_no_payload_holds_a_part_of_forges_extension() -> None:
    """The gateway holds the form for the engines, with each part at its place of 0.7.7."""
    for position in range(3):
        document = ext.for_engines(new_product())
        document["exposes"] = [document["exposes"][position]]

        for name, text in _payloads(document).items():
            found = [mark for mark in (*MARKS, ext.READ_MARK) if mark in text]
            assert found == [], f"{name}: {found}"
