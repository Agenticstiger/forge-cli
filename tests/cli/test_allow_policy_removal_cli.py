# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The stop for a policy an apply takes off, through the real ``fluid`` entry point.

``tofu`` is faked (the fixture of ``tests/iac/test_iac_table_adoption_engine.py``), and the
plugin of the contract's cloud is given the optional capability ``plan_policy_removals`` for
the test, so each path that applies a saved plan is seen to reach the stop: an apply of the
contract, ``fluid plan --tofu`` (which only says the apply will stop), and an apply of that
saved plan. Which Snowflake changes count is pinned in
``tests/iac/test_snowflake_policy_removal.py``.
"""

from __future__ import annotations

from typing import Any, List

import pytest

from fluid_build.iac import get_iac_plugin
from tests.cli.test_adopt_tables_cli import _contract, _main, _out
from tests.iac.test_iac_iceberg_update_hold_engine import IN_STATE
from tests.iac.test_iac_table_adoption_engine import tofu  # noqa: F401 - a fixture

pytestmark = pytest.mark.unit

FLAG = "--allow-policy-removal"
LINE = "row access policy LIBRARY.LENDING.SHELF_FILTER comes off table LIBRARY.LENDING.LOANS"


@pytest.fixture
def removing(tofu, monkeypatch):  # noqa: F811 - the fixture above
    """The plan takes one policy off: the contract's plugin says so for every saved plan."""
    seen: List[Any] = []

    def plan_policy_removals(self: Any, plan: Any, contract: Any) -> List[str]:
        seen.append(plan)
        return [LINE]

    plugin = type(get_iac_plugin("aws"))
    monkeypatch.setattr(plugin, "plan_policy_removals", plan_policy_removals, raising=False)
    tofu["in_state"] = list(IN_STATE)  # nothing to adopt: the table is the state's already
    tofu["summary"] = {"add": 0, "change": 1, "remove": 0}
    tofu["shown"] = {
        "format_version": "1.2",
        "resource_changes": [
            {
                "address": "aws_s3_bucket.landing",
                "mode": "managed",
                "type": "aws_s3_bucket",
                "change": {"actions": ["update"], "before": {}, "after": {}},
            }
        ],
    }
    tofu["seen"] = seen
    return tofu


@pytest.mark.parametrize("command", ["apply", "ship"])
def test_help_names_the_flag(command: str, capfd):
    try:
        code = _main(command, "--help")
    except SystemExit as done:  # argparse's own help exits
        code = int(done.code or 0)

    assert code == 0
    assert FLAG in capfd.readouterr().out


def test_an_apply_of_the_contract_stops_and_applies_nothing(removing, tmp_path, capsys):
    assert _main("apply", str(_contract(tmp_path)), "--yes") == 1

    out = _out(capsys)
    assert "opentofu_policy_removal_gate" in out or "OPENTOFU_POLICY_REMOVAL_GATE" in out
    assert LINE in out and FLAG in out
    assert removing["apply"] == 0 and removing["seen"]


def test_the_flag_lets_the_apply_through_and_says_what_comes_off(removing, tmp_path, capsys):
    assert _main("apply", str(_contract(tmp_path)), "--yes", FLAG) == 0

    out = _out(capsys)
    assert f"{FLAG}: the apply takes these policies off" in out and LINE in out
    assert removing["apply"] == 1


def test_allow_data_loss_does_not_let_it_through(removing, tmp_path, capsys):
    assert _main("apply", str(_contract(tmp_path)), "--yes", "--allow-data-loss") == 1
    assert removing["apply"] == 0


def test_plan_tofu_says_ahead_and_applying_its_saved_plan_stops(removing, tmp_path, capsys):
    assert _main("plan", str(_contract(tmp_path)), "--tofu") == 0

    assert f"`fluid apply` will stop unless given {FLAG}" in _out(capsys)

    assert _main("apply", "plan.json", "--yes") == 1
    assert LINE in _out(capsys)
    assert removing["apply"] == 0

    assert _main("apply", "plan.json", "--yes", FLAG) == 0
    assert removing["apply"] == 1
