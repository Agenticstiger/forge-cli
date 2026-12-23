# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live table parameters the contract does not write, in the OpenTofu engine and in
``fluid diff``, with ``tofu`` faked: the plan is made again with them left alone, and a plan
that still removes one is refused. ``tests/iac/test_iac_aws_kept_parameters_moto.py`` runs
the same flow against the real ``tofu`` and moto.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_kept_parameters as kept_parameters
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin
from tests.iac.test_iac_table_adoption_engine import (  # noqa: F401 - the fixture
    BUCKET,
    DATABASE,
    TABLE,
    _args,
    tofu,
)
from tests.iac.test_iac_table_adoption_engine import CONTRACT as ICEBERG

pytestmark = pytest.mark.unit

_LOG = logging.getLogger("test.iac.kept_parameters")
PROJECTED = {
    "projection.enabled": "true",
    "projection.region.type": "enum",
    "projection.region.values": "eu,us",
}
WIDER = {**PROJECTED, "projection.region.values": "eu,us,apac"}


def _contract(region: str = "enum('eu', 'us', 'apac')") -> Dict[str, Any]:
    contract = copy.deepcopy(ICEBERG)
    (exposure,) = contract["exposes"]
    exposure["binding"]["format"] = "parquet"
    exposure["binding"]["location"]["partitionBy"] = ["region"]
    exposure["contract"]["schema"].append({"name": "region", "type": region, "required": True})
    return contract


def _shown(
    before: Dict[str, str], after: Dict[str, str], recorded: Optional[Dict[str, str]] = None
) -> Dict[str, Any]:
    """The plan of an update; ``recorded`` is the projection the layout trigger holds."""
    table = {
        "database_name": "sales",
        "name": "orders",
        "partition_keys": [{"name": "region", "type": "string"}],
    }
    change = {
        "actions": ["update"],
        "before": {**table, "parameters": before},
        "after": {**table, "parameters": after},
    }
    resource = {"address": TABLE, "mode": "managed", "type": "aws_glue_catalog_table"}
    held = {"input": {"partition_keys": [["region", "string"]], "projection": recorded or {}}}
    return {
        "prior_state": {"values": {"root_module": {"resources": [resource]}}},
        "resource_changes": [
            {
                "address": "terraform_data.sales_orders_sales_orders_partitioning",
                "mode": "managed",
                "type": "terraform_data",
                "change": {"actions": ["no-op"], "before": held, "after": held},
            },
            {**resource, "change": change},
        ],
    }


REMOVES = _shown({**PROJECTED, "owner": "finance"}, WIDER)
KEEPS = _shown({**PROJECTED, "owner": "finance"}, {**WIDER, "owner": "finance"})
#: Set by hand on a table whose contract declares no projection, and in no way it could.
INJECTED = {"projection.enabled": "true", "projection.region.type": "injected"}


@pytest.fixture
def live(tofu):  # noqa: F811
    """The table is in the state, and the plan updates it in place."""
    tofu["in_state"] = [TABLE, BUCKET, DATABASE]
    tofu["summary"] = {"add": 0, "change": 1, "remove": 0}
    return tofu


def _ignored(module: Dict[str, Any]) -> List[str]:
    kind, name = TABLE.split(".")
    return list(module["resource"][kind][name]["lifecycle"]["ignore_changes"])


def _run(tmp_path: Path, **over: Any) -> int:
    return engine.apply_via_opentofu(_args(tmp_path, contract=_contract(), **over), _LOG)


def test_the_plan_is_made_again_with_the_parameter_left_alone(live, tmp_path, capfd):
    live["shown"] = [REMOVES, KEEPS]

    assert _run(tmp_path) == 0

    first, again = live["plans"]
    assert _ignored(again) == [*_ignored(first), 'parameters["owner"]']
    assert live["apply"] == 1
    out = " ".join(capfd.readouterr().out.split())
    assert "(again: table parameters the contract does not write kept)" in out
    assert "not written by the contract: owner on sales.orders" in out


def test_a_plan_that_removes_none_is_made_once(live, tmp_path):
    live["shown"] = [KEEPS]

    assert _run(tmp_path) == 0
    assert len(live["plans"]) == 1


@pytest.mark.parametrize(
    "again, says", [(REMOVES, "still removes owner on sales.orders"), (None, "not be read back")]
)
def test_a_plan_made_again_that_is_not_shown_to_keep_it_is_refused(live, tmp_path, again, says):
    live["shown"] = [REMOVES, again]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path)

    assert raised.value.event == "table_parameters_not_kept"
    assert says in raised.value.context["error"]
    assert live["apply"] == 0


def test_a_saved_plan_is_the_one_made_again(live, tmp_path):
    live["shown"] = [REMOVES, KEEPS]
    contract = _contract()

    args = _args(tmp_path, contract=contract)
    engine.plan_with_opentofu(args, _LOG, contract, str(tmp_path / "plan.json"))

    assert 'parameters["owner"]' in _ignored(live["plans"][-1])
    assert len(live["plans"]) == 2


def test_a_provider_without_the_capability_keeps_nothing():
    assert kept_parameters.kept(object(), REMOVES) == {}
    assert kept_parameters.kept(get_iac_plugin("gcp"), REMOVES) == {}


def test_the_note_counts_the_names_it_leaves_out_and_the_event_has_them(capfd, caplog):
    many = {f"p{n:02}": "1" for n in range(12)}
    found = kept_parameters.kept(get_iac_plugin("aws"), _shown({**PROJECTED, **many}, WIDER))

    with caplog.at_level(logging.DEBUG):
        kept_parameters.say_kept(_LOG, found)

    assert "p09 and 2 more on sales.orders" in " ".join(capfd.readouterr().out.split())
    assert "table_parameters_kept" in caplog.text


def test_a_projection_set_by_hand_is_kept_and_named_and_no_apply_stops(live, tmp_path, capfd):
    live["shown"] = [_shown(INJECTED, {}), _shown(INJECTED, INJECTED)]

    args = _args(tmp_path, contract=_contract("string"))
    assert engine.apply_via_opentofu(args, _LOG) == 0

    first, again = live["plans"]
    kept = ['parameters["projection.enabled"]', 'parameters["projection.region.type"]']
    assert _ignored(again) == [*_ignored(first), *kept]
    assert live["apply"] == 1
    out = " ".join(capfd.readouterr().out.split())
    assert "projection.enabled, projection.region.type on sales.orders" in out


def test_a_projection_forge_wrote_and_the_contract_drops_stops_at_the_gate(live, tmp_path):
    live["shown"] = [_shown(PROJECTED, {}, recorded=PROJECTED)] * 4

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(_args(tmp_path, contract=_contract("string")), _LOG)

    assert raised.value.event == "opentofu_data_loss_gate"
    assert "Athena partition projection is turned off" in raised.value.context["error"]
    assert len(live["plans"]) == 1 and live["apply"] == 0


# ── fluid diff ──────────────────────────────────────────────────────────────


@pytest.fixture
def diffed(live, monkeypatch, tmp_path):
    """``fluid diff`` over what an apply left, its plans answered from ``shown``."""
    live["shown"] = [KEEPS]
    assert _run(tmp_path) == 0
    module = next((tmp_path / ".fluid").rglob("main.tf.json"))
    module.with_name("terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    live["plans"].clear()

    def detailed(workdir, *, out_file, env=None):
        live["plans"].append(json.loads(module.read_text(encoding="utf-8")))
        module.with_name(out_file).write_bytes(b"saved plan")
        return engine.runner.TofuResult("plan-detailed", 2, "", "")

    monkeypatch.setattr(engine.runner, "tofu_plan_detailed", detailed)
    return live, module


def _drift(tmp_path: Path) -> Any:
    from fluid_build.cli import _diff_state

    args: argparse.Namespace = _args(tmp_path, contract=_contract())
    return _diff_state.check_state_drift(_contract(), args, _LOG)


def test_a_diff_plans_again_as_the_apply_does_and_leaves_the_module(diffed, tmp_path):
    live, module = diffed
    before = module.read_bytes()
    live["shown"] = [REMOVES, KEEPS]

    report = _drift(tmp_path)

    assert report.checked, report.detail
    assert 'parameters["owner"]' in _ignored(live["plans"][1])
    assert module.read_bytes() == before


def test_a_diff_keeps_a_projection_set_by_hand_as_the_apply_does(diffed, tmp_path):
    live, _module = diffed
    live["shown"] = [_shown(INJECTED, {}), _shown(INJECTED, INJECTED)]

    report = _drift(tmp_path)

    assert report.checked and not report.has_drift, report.detail
    assert 'parameters["projection.region.type"]' in _ignored(live["plans"][1])


def test_a_diff_that_cannot_keep_it_is_an_error_not_drift(diffed, tmp_path):
    live, _module = diffed
    live["shown"] = [REMOVES, REMOVES]

    report = _drift(tmp_path)

    assert not report.has_drift
    assert "still removes owner on sales.orders" in (report.detail or "")
