# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""`fluid mcp output-port serve --consumer` treats audience and clearance as validate does.

Both fields belong to the 0.7.7 schema. A contract that declares an older version and sets one is
refused with the declare-0.7.7 text before the transport starts.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from fluid_build._schema_versions import schema_label
from tests.output_ports._serve_harness import serve_runner
from tests.policy import _consumers

pytestmark = pytest.mark.unit


def _serve(tmp_path, monkeypatch, capsys, version):
    built = _consumers.contract()
    built["fluidVersion"] = version
    for expose in built["exposes"]:
        path = Path(tmp_path) / f"{expose['exposeId']}.csv"
        path.write_text("a\n1\n", encoding="utf-8")
        expose["binding"] = {
            "platform": "local",
            "format": "csv",
            "location": {"path": str(path), "table": expose["exposeId"]},
        }
    contract = Path(tmp_path) / "contract.fluid.yaml"
    contract.write_text(yaml.safe_dump(built), encoding="utf-8")
    return serve_runner(tmp_path, monkeypatch, capsys, contract, expose_id="clubs")


@pytest.mark.parametrize("version", ["0.7.6", "0.7.1"])
def test_a_clearance_on_an_older_contract_is_refused_before_the_transport_starts(
    tmp_path, monkeypatch, capsys, version
):
    serve = _serve(tmp_path, monkeypatch, capsys, version)
    rc, err, started = serve(consumer="newsletter", checked=False)
    assert rc == 1
    said = f"{schema_label('0.7.7')} schema: set the contract's fluidVersion to 0.7.7 to use it"
    assert said in err
    assert "'audience'" in err and "'clearance'" in err
    assert started == []


def test_the_clearance_check_lets_a_consumer_without_either_field_pass_on_an_older_contract(
    tmp_path, monkeypatch, capsys
):
    """The check of the contract, which comes first, refuses this one: its other consumers use
    fields that 0.7.6 does not have."""
    assert _serve(tmp_path, monkeypatch, capsys, "0.7.6")(consumer="legacy_board")[0] == 1
    rc, err, started = _serve(tmp_path, monkeypatch, capsys, "0.7.6")(
        consumer="legacy_board", checked=False
    )
    assert rc == 0 and "consumer_" not in err
    assert len(started) == 1


def test_the_same_contract_at_0_7_7_serves_a_cleared_consumer(tmp_path, monkeypatch, capsys):
    rc, err, started = _serve(tmp_path, monkeypatch, capsys, "0.7.7")(consumer="newsletter")
    assert rc == 0 and "consumer_" not in err
    assert len(started) == 1
