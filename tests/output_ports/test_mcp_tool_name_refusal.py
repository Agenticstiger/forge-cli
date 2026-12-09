# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""`fluid mcp output-port serve` refuses a tool name that names no tool.

A mistyped ``--deny-tools`` name used to deny nothing and leave the tool
callable; a mistyped ``--allow-tools`` name served fewer tools without a word.
`fluid mcp serve` has refused both since #884; the output port now does too, at
startup and before either transport binds.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.output_ports._serve_harness import serve_runner

_CONTRACT = """
fluidVersion: "0.7.4"
kind: DataProduct
id: demo.local.tool_name_check
name: Tool name check
domain: demo
metadata:
  layer: Bronze
  owner: {{team: x, email: x@example.com}}
exposes:
  - exposeId: rows
    kind: table
    binding:
      platform: local
      format: csv
      location: {{path: "{csv}", table: rows}}
    contract:
      schema:
        - name: a
          type: STRING
          required: true
"""


@pytest.fixture
def serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    csv = tmp_path / "rows.csv"
    csv.write_text("a\n1\n", encoding="utf-8")
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(_CONTRACT.format(csv=csv), encoding="utf-8")
    return serve_runner(tmp_path, monkeypatch, capsys, contract)


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_an_unknown_deny_name_refuses_before_binding(serve, transport: str) -> None:
    rc, err, started = serve(transport, deny_tools="no_such_tool")
    assert rc == 2
    assert "fluid mcp output-port serve: --deny-tools names no such tool: no_such_tool." in err
    assert "  Tools: " in err and "describe" in err
    assert started == []


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_an_unknown_allow_name_refuses_before_binding(serve, transport: str) -> None:
    rc, err, started = serve(transport, allow_tools="no_such_tool")
    assert rc == 2
    assert "--allow-tools names no such tool: no_such_tool." in err
    assert started == []


def test_only_the_unknown_names_are_named(serve) -> None:
    rc, err, started = serve(allow_tools="describe,sampel", deny_tools="sample, nope ,query")
    assert rc == 2
    assert "--allow-tools names no such tool: sampel." in err
    assert "--deny-tools names no such tool: nope." in err
    tools_line = err.strip().splitlines()[-1]
    names = tools_line.removeprefix("  Tools: ").rstrip(".").split(", ")
    assert names == sorted(names) and "describe" in names
    assert started == []


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_known_names_start_as_before(serve, transport: str) -> None:
    rc, err, started = serve(transport, allow_tools="describe,sample", deny_tools="sample")
    assert rc == 0
    assert "no such tool" not in err
    assert len(started) == 1
    policy = started[0]["policy"]
    assert policy.allowed_tools == ("describe", "sample")
    assert policy.denied_tools == ("sample",)


def test_no_flags_and_empty_values_mean_all_tools(serve) -> None:
    for flags in ({}, {"allow_tools": "", "deny_tools": ""}):
        rc, _, started = serve(**flags)
        assert rc == 0
        assert started[-1]["policy"].allowed_tools is None
        assert started[-1]["policy"].denied_tools == ()
