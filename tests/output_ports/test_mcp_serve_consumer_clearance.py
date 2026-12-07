# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""`fluid mcp output-port serve --consumer` refuses a consumer above its clearance at start.

Rows an MCP client reads are full fidelity, so the check is made at the full tier, before the
transport starts. A consumer that states neither an audience nor a clearance, and a start
without the flag, are served exactly as before.
"""

from __future__ import annotations

import argparse
import copy
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import mcp_output_port as cli_module
from tests.output_ports._serve_harness import serve_runner
from tests.policy import _consumers

pytestmark = pytest.mark.unit


@pytest.fixture
def serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    built = _consumers.contract()
    for expose in built["exposes"]:
        path = tmp_path / f"{expose['exposeId']}.csv"
        path.write_text("a\n1\n", encoding="utf-8")
        expose["binding"] = {
            "platform": "local",
            "format": "csv",
            "location": {"path": str(path), "table": expose["exposeId"]},
        }
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(yaml.safe_dump(built), encoding="utf-8")
    return serve_runner(tmp_path, monkeypatch, capsys, contract, expose_id="dues")


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_a_consumer_cleared_below_the_table_is_refused_before_the_transport_starts(
    serve, transport: str
) -> None:
    rc, err, started = serve(transport, consumer="partner_portal")
    assert rc == 1
    assert "partner_portal" in err and "dues" in err and "consumer_above_clearance" in err
    assert started == []


def test_a_consumer_cleared_for_the_table_reaches_the_transport(serve) -> None:
    rc, err, started = serve(consumer="front_desk")
    assert rc == 0
    assert "consumer_" not in err
    assert len(started) == 1


def test_an_external_consumer_is_refused_a_restricted_table_whatever_its_clearance(serve) -> None:
    rc, err, started = serve(consumer="partner_portal", expose_id="members")
    assert rc == 1
    assert "consumer_restricted_never_leaves" in err
    assert started == []


def test_a_consumer_the_contract_does_not_name_is_refused(serve) -> None:
    rc, err, started = serve(consumer="nobody")
    assert rc == 1
    assert "consumer_unknown" in err
    assert started == []


def test_a_consumer_that_states_neither_field_is_served_as_without_the_flag(serve) -> None:
    rc_plain, err_plain, started_plain = serve()
    rc_named, err_named, started_named = serve(consumer="legacy_board")
    assert (rc_plain, rc_named) == (0, 0)
    assert err_named == err_plain
    first, second = started_plain[0], started_named[0]
    assert first["policy"] == second["policy"] and first["expose"] == second["expose"]


def test_a_start_without_the_flag_is_served_whatever_the_consumers_state(serve) -> None:
    rc, err, started = serve()
    assert rc == 0 and "consumer_" not in err
    assert len(started) == 1


def _rewrite(tmp_path: Path, mutate: Any) -> None:
    path = tmp_path / "contract.fluid.yaml"
    built = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(built)
    path.write_text(yaml.safe_dump(built), encoding="utf-8")


def test_a_name_two_entries_carry_is_refused_whichever_comes_first(serve, tmp_path) -> None:
    bare = {"name": "partner_portal", "type": "application"}
    stated = {
        "name": "partner_portal",
        "type": "application",
        "audience": "external",
        "clearance": "internal",
    }
    for entries in ([bare, stated], [stated, bare]):
        _rewrite(tmp_path, lambda built: built.update(consumers=entries))
        rc, err, started = serve(consumer="partner_portal", expose_id="members")
        assert rc == 1
        assert "consumer_ambiguous" in err and "partner_portal" in err
        assert started == []


def test_a_copy_of_the_expose_after_the_original_is_refused(serve, tmp_path) -> None:
    def add_public_copy(built: Dict[str, Any]) -> None:
        copy_of = copy.deepcopy(built["exposes"][-1])
        copy_of["policy"]["classification"] = "Public"
        built["exposes"].append(copy_of)

    _rewrite(tmp_path, add_public_copy)
    rc, err, started = serve(consumer="partner_portal", expose_id="members")
    assert rc == 1
    assert "consumer_expose_ambiguous" in err and "members" in err
    assert started == []


def test_a_second_consumer_flag_is_refused_by_name_before_anything_is_bound() -> None:
    parser = argparse.ArgumentParser(prog="fluid mcp")
    cli_module.attach_to_mcp_subparsers(parser.add_subparsers(dest="mcp_command"))
    with pytest.raises(SystemExit) as raised:
        parser.parse_args(
            ["output-port", "serve", "c.yaml", "--consumer", "front_desk", "--consumer", "x"]
        )
    assert raised.value.code == 2
    named = parser.parse_args(["output-port", "serve", "c.yaml", "--consumer", "front_desk"])
    assert named.consumer == "front_desk"
    assert parser.parse_args(["output-port", "serve", "c.yaml"]).consumer is None


def test_a_consumer_that_states_neither_field_is_served_beside_a_malformed_other_entry(
    serve, tmp_path
) -> None:
    rc_plain, err_plain, started_plain = serve()
    before = len(started_plain)

    def add_malformed(built: Dict[str, Any]) -> None:
        built["consumers"].append({"name": "other", "type": "ml", "audience": "sideways"})

    _rewrite(tmp_path, add_malformed)
    rc_named, err_named, started = serve(consumer="legacy_board")
    assert (rc_plain, rc_named) == (0, 0)
    assert err_named == err_plain
    assert len(started) == before + 1
