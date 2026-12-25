# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A live partitioned Glue table the plan replaces for its layout trigger, read from plan JSON
and through the OpenTofu engine with ``tofu`` faked (``iac/providers/aws_layout_trigger.py``,
``cli/_apply_table_layout.py``).

``tests/iac/test_iac_aws_table_layout_moto.py`` runs it with the real ``tofu`` and moto.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac.providers.aws_layout_trigger import (
    partition_keys,
    replaced_layouts,
)
from tests.iac.test_iac_kept_parameters_engine import _contract
from tests.iac.test_iac_table_adoption_engine import (  # noqa: F401 - the fixture
    BUCKET,
    CONTRACT,
    DATABASE,
    TABLE,
    _args,
    tofu,
)

pytestmark = pytest.mark.unit

_LOG = logging.getLogger("test.iac.table_layout")
TRIGGER = f"terraform_data.{TABLE.partition('.')[2]}_partitioning"
REGION: Tuple[Tuple[str, str], ...] = (("region", "string"),)
DAY_REGION = (("day", "date"), ("region", "string"))
REGION_DAY = (("region", "string"), ("day", "date"))
MARKER = {"managed_by": "fluid", "fluid_product_id": str(CONTRACT["id"])}


HERE = "s3://lake/orders/"


def _table(
    keys: Any,
    parameters: Optional[Dict[str, str]] = None,
    location: Any = HERE,
    name: str = "orders",
) -> Dict[str, Any]:
    listed = [{"name": n, "type": t} for n, t in keys] if isinstance(keys, tuple) else keys
    return {
        "database_name": "sales",
        "name": name,
        "partition_keys": listed,
        "storage_descriptor": [{"location": location}],
        "parameters": dict(MARKER if parameters is None else parameters),
    }


def _plan(
    live: Any,
    declared: Any = REGION,
    *,
    actions: Sequence[str] = ("delete", "create"),
    reason: Optional[str] = "replace_by_triggers",
    trigger: Sequence[str] = ("create",),
    recorded: Any = None,
    parameters: Optional[Dict[str, str]] = None,
    at: Tuple[Any, Any] = (HERE, HERE),
    names: Tuple[str, str] = ("orders", "orders"),
) -> Dict[str, Any]:
    """The plan of a run that met the table with ``live`` keys and declares ``declared``;
    ``at`` and ``names`` are its location and name, live and declared."""
    table = {"address": TABLE, "mode": "managed", "type": "aws_glue_catalog_table"}
    if reason:
        table["action_reason"] = reason
    change = {
        "actions": list(actions),
        "before": _table(live, parameters, at[0], names[0]),
        "after": _table(declared, parameters, at[1], names[1]),
    }
    return {
        "prior_state": {"values": {"root_module": {"resources": [dict(table)]}}},
        "resource_changes": [
            {
                "address": TRIGGER,
                "mode": "managed",
                "type": "terraform_data",
                "change": {"actions": list(trigger), "before": recorded, "after": {}},
            },
            {**table, "change": change},
        ],
    }


@pytest.mark.parametrize(
    "live, declared, says, keep",
    [
        (
            REGION,
            DAY_REGION,
            "are (region string), and the contract declares (day date, region string)",
            "to the keys it has, in their order: [region]",
        ),
        (
            REGION_DAY,
            DAY_REGION,
            "are (region string, day date), and the contract declares (day date, region string)",
            "to the keys it has, in their order: [region, day]",
        ),
        (
            (("region", "int"),),
            REGION,
            "are (region int), and the contract declares (region string)",
            "declare these columns with the types the table has: (region int)",
        ),
        ((), REGION, "are none, and the contract declares (region string)", "take partitionBy out"),
    ],
)
def test_other_keys_are_named_on_both_sides(live, declared, says, keep):
    (found,) = replaced_layouts(_plan(live, declared))

    assert found.address == TABLE
    assert found.table == "sales.orders"
    assert says in found.why
    assert "registered partitions" in found.why and "Lake Formation permissions" in found.why
    assert keep in found.keep
    assert found.record == ""


@pytest.mark.parametrize(
    "trigger, recorded",
    [(("create",), None), (("update",), {"input": {"partition_keys": [["day", "date"]]}})],
)
def test_equal_keys_point_at_the_record_in_the_state(trigger, recorded):
    (found,) = replaced_layouts(_plan(REGION, trigger=trigger, recorded=recorded))

    assert "it is as the contract declares it" in found.why
    assert found.keep == ""
    assert found.record == TRIGGER


@pytest.mark.parametrize(
    "plan, says, keep",
    [
        (
            _plan(REGION, at=(HERE, "s3://lake/moved/")),
            "its files are at s3://lake/orders/, and the contract names s3://lake/moved/",
            "set the bucket and path of its binding to s3://lake/orders/",
        ),
        (
            _plan(REGION, names=("orders", "Orders")),
            "the contract names sales.Orders in its place",
            "give the contract its name back",
        ),
        (
            _plan(DAY_REGION, at=(HERE, "s3://other/orders/")),
            "declares (region string), and its files are at s3://lake/orders/, and the contract",
            "in their order: [day, region], and set the bucket and path",
        ),
        (_plan(REGION, at=(HERE, None)), "does not show whether it is where", ""),
    ],
    ids=["location", "name", "keys and location", "location not shown"],
)
def test_another_place_is_named_and_the_record_alone_is_not_the_way(plan, says, keep):
    """Recording the keys would let the next run move the table, with no gate before it."""
    (found,) = replaced_layouts(plan)

    assert says in found.why
    assert keep in found.keep and bool(found.keep) is bool(keep)
    assert found.record == ""


@pytest.mark.parametrize(
    "plan",
    [
        _plan(REGION, actions=("update",), reason=None),
        _plan(REGION, reason="replace_because_cannot_update"),
        _plan([{"name": "region"}]),
        _plan("region"),
        _plan(REGION, ["region"]),
        {},
        {"resource_changes": [None, {"address": TABLE, "type": "aws_glue_catalog_table"}]},
    ],
    ids=["updated", "another reason", "no type", "no list", "declared unread", "empty", "odd"],
)
def test_what_the_plan_does_not_show_in_full_is_not_explained(plan):
    assert replaced_layouts(plan) == []


def test_the_keys_of_a_table_are_read_whole_or_not_at_all():
    assert partition_keys({"partition_keys": None}) == ()
    assert partition_keys({}) == ()
    assert partition_keys(None) is None
    assert partition_keys({"partition_keys": [{"name": "", "type": "string"}]}) is None
    assert partition_keys(_table(DAY_REGION)) == DAY_REGION


# ── the engine ───────────────────────────────────────────────────────────


@pytest.fixture
def held(tofu, monkeypatch):  # noqa: F811
    """The table is in the state, and the plan deletes it and makes it again."""
    tofu["in_state"] = [TABLE, BUCKET, DATABASE]
    runner = engine.runner
    monkeypatch.setattr(runner, "tofu_plan", _planning(tofu))
    pulled = runner.TofuResult("state-pull", 0, "", "")
    monkeypatch.setattr(runner, "tofu_state_pull", lambda *a, **k: pulled)
    return tofu


def _planning(tofu):  # noqa: F811
    """A ``tofu plan`` whose stream says what the plan it is asked for next would remove
    (``tofu["shown"]``, one entry per plan)."""

    def plan(workdir, *, out_file="tfplan", env=None):
        module = json.loads((Path(workdir) / "main.tf.json").read_text(encoding="utf-8"))
        tofu["plans"].append(module)
        (Path(workdir) / out_file).write_bytes(b"saved plan")
        shown = tofu["shown"][0] if isinstance(tofu["shown"], list) else tofu["shown"]
        changes = (shown or _plan(DAY_REGION))["resource_changes"]
        replaced = [c for c in changes if "delete" in c["change"]["actions"]]
        events = [
            {
                "type": "planned_change",
                "change": {
                    "action": "replace",
                    "resource": {"addr": c["address"], "resource_type": c["type"]},
                },
            }
            for c in replaced
        ]
        updates = sum(c["change"]["actions"] == ["update"] for c in changes)
        counts = {"add": 1 + len(replaced), "change": updates, "remove": len(replaced)}
        events.append({"type": "change_summary", "changes": counts})
        return engine.runner.TofuResult("plan", 0, "", "", events=events)

    return plan


def _run(tmp_path: Path, **over: Any) -> int:
    return engine.apply_via_opentofu(_args(tmp_path, contract=_contract(), **over), _LOG)


def test_the_gate_names_both_lists_and_the_flag_last(held, tmp_path):
    held["shown"] = [_plan(DAY_REGION)]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path)

    assert raised.value.event == "opentofu_data_loss_gate"
    error = raised.value.context["error"]
    assert error.startswith("plan destroys 1 resource(s); Glue table sales.orders is deleted")
    assert "(day date, region string), and the contract declares (region string)" in error
    assert "--allow-data-loss" not in error
    keep, flag = raised.value.context["remediation"]
    assert keep == (
        "To keep sales.orders, set partitionBy of its binding to the keys it has, in their "
        "order: [day, region]"
    )
    assert flag == (
        "To accept every loss the error names, re-run with --allow-data-loss: it deletes "
        "sales.orders and makes it again"
    )
    assert held["apply"] == 0


def test_a_table_without_the_marker_gets_the_way_by_hand(held, tmp_path):
    """One a person imported into the state, or whose marker is gone: its keys are the
    contract's, and recording them keeps the table."""
    held["shown"] = [_plan(REGION, parameters={})]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path)

    record, flag = raised.value.context["remediation"]
    assert f"apply -target={TRIGGER}" in record
    assert "put back the OpenTofu state if you have a copy" in record
    assert "--allow-data-loss" in flag
    assert held["apply"] == 0


def test_a_plan_that_cannot_be_read_back_keeps_the_gate_as_it_was(held, tmp_path):
    held["shown"] = [None]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path)

    assert raised.value.event == "opentofu_data_loss_gate"
    assert "plan destroys 1 resource(s)" in raised.value.context["error"]
    assert held["apply"] == 0


def _saved(tmp_path: Path) -> Dict[str, Any]:
    args = _args(tmp_path, contract=_contract())
    return engine.plan_with_opentofu(args, _LOG, _contract(), str(tmp_path / "plan.json"))


def test_plan_tofu_says_why_a_table_is_replaced_and_how_to_keep_it(held, tmp_path, capfd):
    held["shown"] = [_plan(DAY_REGION)]

    _saved(tmp_path)

    out = " ".join(capfd.readouterr().out.split())
    assert "`fluid apply` will refuse it unless given --allow-data-loss" in out
    assert "(day date, region string), and the contract declares (region string)" in out
    assert "To keep sales.orders, set partitionBy" in out


def test_the_flag_still_lets_the_replacement_through(held, tmp_path):
    held["shown"] = [_plan(DAY_REGION)] * 2

    assert _run(tmp_path, allow_data_loss=True) == 0
    assert held["apply"] == 1
