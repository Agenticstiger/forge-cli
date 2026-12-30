# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --consumer`` treats a consumer's audience and clearance as validate does.

Both fields belong to the 0.7.7 schema. A contract that declares an older version and sets one
is refused with the declare-0.7.7 text before any record is read.
"""

from __future__ import annotations

import pytest
import yaml

from fluid_build._schema_versions import schema_label
from fluid_build.cli import main
from fluid_build.profiler import sources
from tests.policy import _consumers
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import rows

pytestmark = pytest.mark.unit


def _workspace(tmp_path, monkeypatch, version):
    monkeypatch.chdir(tmp_path)
    built = _consumers.contract()
    built["fluidVersion"] = version
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")
    _gym.write(tmp_path, rows(), "clubs.ndjson")
    return tmp_path


def _profile(consumer):
    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--expose",
            "clubs",
            "--source",
            "clubs.ndjson",
            "--consumer",
            consumer,
        ]
    )


@pytest.mark.parametrize("version", ["0.7.6", "0.7.5", "0.7.1"])
def test_a_consumer_that_states_a_clearance_on_an_older_contract_is_refused_before_reading(
    tmp_path, monkeypatch, capsys, version
):
    workspace = _workspace(tmp_path, monkeypatch, version)

    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)
    assert _profile("partner_portal") == 1
    out = " ".join(capsys.readouterr().out.split())
    said = f"{schema_label('0.7.7')} schema: set the contract's fluidVersion to 0.7.7 to use it"
    assert said in out
    assert "'audience'" in out and "'clearance'" in out
    assert "nothing: no record was read" in out
    assert not list(workspace.glob("*.profile.json"))


def test_a_consumer_that_states_neither_field_is_served_on_an_older_contract(
    tmp_path, monkeypatch, capsys
):
    _workspace(tmp_path, monkeypatch, "0.7.6")
    assert _profile("legacy_board") == 0
    assert "Served to the consumer" not in capsys.readouterr().out


def test_the_same_contract_at_0_7_7_serves_the_consumer(tmp_path, monkeypatch, capsys):
    _workspace(tmp_path, monkeypatch, "0.7.7")
    assert _profile("front_desk") == 0
    assert "Served to the consumer front_desk" in " ".join(capsys.readouterr().out.split())
