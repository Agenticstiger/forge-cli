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
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _apply_table_layout as table_layout
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD, inject_digests
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.providers.aws_layout_trigger import (
    partition_keys,
    replaced_layouts,
    unkept_layouts,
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


REPLACED = _plan(REGION)
KEPT = _plan(REGION, actions=("no-op",), reason=None)


def _references(module: Dict[str, Any]) -> List[str]:
    """The addresses that name the table's trigger in ``replace_triggered_by``."""
    return sorted(
        f"{kind}.{name}"
        for kind, blocks in module["resource"].items()
        for name, body in blocks.items()
        if TRIGGER in ((body.get("lifecycle") or {}).get("replace_triggered_by") or [])
    )


def test_a_table_the_state_has_no_record_of_is_kept(held, tmp_path, capfd):
    held["shown"] = [REPLACED, KEPT]
    grants = [{"principal": "arn:aws:iam::123456789012:role/reader", "permissions": ["SELECT"]}]
    contract = _contract()
    contract["exposes"][0]["binding"]["governance"] = {"lakeFormation": {"grants": grants}}

    assert engine.apply_via_opentofu(_args(tmp_path, contract=contract), _LOG) == 0

    first, again = held["plans"]
    named = _references(first)
    assert TABLE in named and len(named) > 1, "the table and its Lake Formation grant"
    assert _references(again) == []
    assert TRIGGER.partition(".")[2] in again["resource"]["terraform_data"]
    kind, name = TABLE.split(".")
    ignored = first["resource"][kind][name]["lifecycle"]["ignore_changes"]
    assert again["resource"][kind][name]["lifecycle"] == {"ignore_changes": ignored}
    assert held["apply"] == 1
    out = " ".join(capfd.readouterr().out.split())
    assert "(again: tables whose layout the state had no record of kept)" in out
    assert "sales.orders is kept, not replaced: its partition keys are the contract's" in out


@pytest.mark.parametrize(
    "plan",
    [
        _plan(DAY_REGION, REGION_DAY),
        _plan((("region", "int"),)),
        _plan(()),
        _plan((), ()),
        _plan([{"name": "region"}]),
        _plan(REGION, parameters={}),
        _plan(REGION, parameters={**MARKER, "fluid_product_id": "someone.else"}),
        _plan(REGION, parameters={"fluid_product_id": MARKER["fluid_product_id"]}),
        _plan(REGION, trigger=("update",), recorded={"input": {}}),
        _plan(REGION, trigger=("delete", "create"), recorded={"input": {}}),
        _plan(REGION, reason="replace_because_cannot_update"),
        _plan(REGION, at=(HERE, "s3://lake/moved/")),
        _plan(REGION, at=(HERE, "s3://other/orders/")),
        _plan(REGION, at=(HERE, None)),
        _plan(REGION, at=(None, None)),
        _plan(REGION, names=("orders", "orders_2")),
        {"resource_changes": _plan(REGION)["resource_changes"][1:]},
        None,
    ],
    ids=[
        "order",
        "type",
        "no live keys",
        "no keys",
        "keys unread",
        "no marker",
        "another product",
        "id without marker",
        "other record",
        "record made again",
        "another reason",
        "another path",
        "another bucket",
        "declared location not shown",
        "no location shown",
        "another name",
        "trigger not shown",
        "plan unread",
    ],
)
def test_a_table_of_which_one_condition_is_not_seen_stays_replaced(plan):
    assert table_layout.known(get_iac_plugin("aws"), CONTRACT, plan) == {}


def test_a_hook_that_raises_keeps_nothing(monkeypatch):
    plugin = get_iac_plugin("aws")
    assert table_layout.known(plugin, CONTRACT, REPLACED)

    def fails(*_a: Any) -> bool:
        raise ValueError("unreadable")

    monkeypatch.setattr(type(plugin), "table_made_by_forge", fails)
    assert table_layout.known(plugin, CONTRACT, REPLACED) == {}


def test_a_provider_without_the_capability_keeps_nothing():
    assert table_layout.known(object(), CONTRACT, REPLACED) == {}
    assert table_layout.replaced(object(), REPLACED) == []


@pytest.mark.parametrize(
    "again, says",
    [
        (REPLACED, "sales.orders: the plan would delete/create"),
        (_plan(DAY_REGION, actions=("update",), reason=None), "are not the ones it had"),
        (_plan(REGION, DAY_REGION, actions=("update",), reason=None), "are not the ones it had"),
        (_plan(REGION, actions=("no-op",), reason=None, trigger=("no-op",)), "does not record"),
        (
            _plan(REGION, actions=("update",), reason=None, at=(HERE, "s3://lake/moved/")),
            "would move it to another location",
        ),
        ({"resource_changes": []}, "the plan would leave it out"),
        (None, "could not be read back"),
    ],
    ids=[
        "replaced",
        "live keys moved",
        "keys change in place",
        "no record",
        "moved",
        "left out",
        "unread",
    ],
)
def test_a_plan_made_again_that_is_not_shown_to_keep_it_is_refused(held, tmp_path, again, says):
    held["shown"] = [REPLACED, again]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path, allow_data_loss=True)

    assert raised.value.event == "table_layout_not_kept"
    assert says in raised.value.context["error"]
    assert held["apply"] == 0


def test_the_plan_is_checked_again_after_the_other_reviews(held, tmp_path):
    """Live parameters the contract does not write are kept by one more plan: that is the one
    applied, so it is the one that must keep the table."""
    extra = {**MARKER, "owner": "finance"}
    updated = _plan(REGION, actions=("update",), reason=None, parameters=extra)
    updated["resource_changes"][1]["change"]["after"]["parameters"] = dict(MARKER)
    held["shown"] = [_plan(REGION, parameters=extra), updated, REPLACED]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path)

    assert raised.value.event == "table_layout_not_kept"
    assert len(held["plans"]) == 3 and held["apply"] == 0


def test_a_saved_plan_records_the_tables_it_keeps_and_its_apply_checks_them():
    plugin = get_iac_plugin("aws")
    known = table_layout.known(plugin, CONTRACT, REPLACED)
    record = json.loads(json.dumps(table_layout.record_field(known)))

    table_layout.check_bound(plugin, KEPT, record)
    table_layout.check_bound(plugin, REPLACED, {})
    for plan in (REPLACED, None):
        with pytest.raises(CLIError) as raised:
            table_layout.check_bound(plugin, plan, record)
        assert raised.value.event == "table_layout_not_kept"
    with pytest.raises(CLIError):
        table_layout.check_bound(plugin, KEPT, {"keptLayouts": ["edited"]})


def test_a_kept_table_may_still_be_updated_in_place():
    plugin = get_iac_plugin("aws")
    known = table_layout.known(plugin, CONTRACT, REPLACED)
    assert unkept_layouts(_plan(REGION, actions=("update",), reason=None), known) == []


def test_a_diff_keeps_it_as_the_apply_does_and_leaves_the_module(held, tmp_path, monkeypatch):
    from fluid_build.cli import _diff_state

    held["shown"] = [_plan(REGION, actions=("no-op",), reason=None, trigger=("no-op",))]
    assert _run(tmp_path) == 0
    module = next((tmp_path / ".fluid").rglob("main.tf.json"))
    module.with_name("terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    held["plans"].clear()

    def detailed(workdir, *, out_file, env=None):
        held["plans"].append(json.loads(module.read_text(encoding="utf-8")))
        module.with_name(out_file).write_bytes(b"saved plan")
        return engine.runner.TofuResult("plan-detailed", 2, "", "")

    monkeypatch.setattr(engine.runner, "tofu_plan_detailed", detailed)
    before = module.read_bytes()
    args = _args(tmp_path, contract=_contract())
    held["shown"] = [REPLACED, KEPT]

    report = _diff_state.check_state_drift(_contract(), _args(tmp_path, contract=_contract()), _LOG)

    assert report.checked, report.detail
    first, again = held["plans"]
    assert TABLE in _references(first) and _references(again) == []
    assert module.read_bytes() == before

    held["shown"] = [REPLACED, REPLACED]
    report = _diff_state.check_state_drift(_contract(), args, _LOG)
    assert not report.checked and not report.has_drift
    assert "does not keep a live table" in (report.detail or "")


def _saved(tmp_path: Path) -> Dict[str, Any]:
    args = _args(tmp_path, contract=_contract())
    return engine.plan_with_opentofu(args, _LOG, _contract(), str(tmp_path / "plan.json"))


def test_the_saved_plan_is_the_second_one_and_its_record_binds_the_table(held, tmp_path):
    held["shown"] = [REPLACED, KEPT]

    record = _saved(tmp_path)

    first, again = held["plans"]
    assert TABLE in _references(first) and _references(again) == []
    assert record["keptLayouts"] == [
        {
            "address": TABLE,
            "table": "sales.orders",
            "trigger": TRIGGER,
            "partitionKeys": [["region", "string"]],
        }
    ]
    assert record["changes"] == {"add": 1, "change": 0, "remove": 0}


def test_a_saved_plan_that_does_not_keep_the_table_is_not_written(held, tmp_path):
    held["shown"] = [REPLACED, REPLACED]

    with pytest.raises(CLIError) as raised:
        _saved(tmp_path)

    assert raised.value.event == "table_layout_not_kept"
    assert not (tmp_path / "plan.tfplan").exists()


@pytest.mark.parametrize("flag", [False, True])
def test_the_apply_of_a_saved_plan_refuses_one_that_does_not_keep_it(held, tmp_path, flag):
    held["shown"] = [REPLACED, KEPT]
    contract = _contract()
    bound = {"contract": contract, "actions": [], TOFU_PLAN_FIELD: _saved(tmp_path)}
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(inject_digests(bound)), encoding="utf-8")
    args = _args(tmp_path, no_verify_plan_binding=False, allow_data_loss=flag)
    args.contract = str(plan)
    held["shown"] = REPLACED

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(args, _LOG)

    assert raised.value.event == "table_layout_not_kept"
    assert held["apply"] == 0
    held["shown"] = KEPT
    assert engine.apply_via_opentofu(args, _LOG) == 0
    assert held["apply"] == 1


def test_plan_tofu_says_why_a_table_is_replaced_and_how_to_keep_it(held, tmp_path, capfd):
    held["shown"] = [_plan(DAY_REGION)]

    record = _saved(tmp_path)

    assert "keptLayouts" not in record
    out = " ".join(capfd.readouterr().out.split())
    assert "`fluid apply` will refuse it unless given --allow-data-loss" in out
    assert "(day date, region string), and the contract declares (region string)" in out
    assert "To keep sales.orders, set partitionBy" in out


def test_the_apply_after_a_build_keeps_it_too(held, tmp_path):
    held["shown"] = [REPLACED, KEPT]
    args = _args(tmp_path, contract=_contract())

    assert engine.apply_via_opentofu(args, _LOG, contract=_contract(), redeclare=True) == 0

    assert _references(held["plans"][-1]) == []
    assert held["apply"] == 1


@pytest.mark.parametrize("flag", [False, True])
def test_only_the_plan_made_again_is_judged_and_applied(held, tmp_path, monkeypatch, caplog, flag):
    """Each plan writes its own bytes: the ones applied are the second plan's, and with
    ``--allow-data-loss`` no destroy of the first one is let through and audited."""
    runner = engine.runner
    planning, applied, judged = runner.tofu_plan, [], []

    def plan(workdir, *, out_file="tfplan", env=None):
        result = planning(workdir, out_file=out_file, env=env)
        (Path(workdir) / out_file).write_bytes(f"plan {len(held['plans'])}".encode())
        return result

    def apply(workdir, *, plan_file="tfplan", env=None):
        applied.append((Path(workdir) / plan_file).read_bytes())
        return runner.TofuResult("apply", 0, "", "")

    gate = engine._enforce_gates

    def enforce(args, logger, provider, changes, data_changes, *rest, **more):
        judged.append((dict(data_changes), more["replaced"]))
        return gate(args, logger, provider, changes, data_changes, *rest, **more)

    monkeypatch.setattr(runner, "tofu_plan", plan)
    monkeypatch.setattr(runner, "tofu_apply", apply)
    monkeypatch.setattr(engine, "_enforce_gates", enforce)
    held["shown"] = [REPLACED, KEPT]

    with caplog.at_level(logging.WARNING):
        assert _run(tmp_path, allow_data_loss=flag) == 0

    assert applied == [b"plan 2"]
    assert judged == [({"add": 1, "change": 0, "remove": 0}, None)]
    assert "opentofu_destructive_gate_override" not in caplog.text


def test_a_plan_that_cannot_be_made_again_applies_nothing(held, tmp_path, monkeypatch):
    runner = engine.runner
    planning = runner.tofu_plan

    def plan(workdir, *, out_file="tfplan", env=None):
        if held["plans"]:
            return runner.TofuResult("plan", 1, "", "Error: no")
        return planning(workdir, out_file=out_file, env=env)

    monkeypatch.setattr(runner, "tofu_plan", plan)
    held["shown"] = [REPLACED]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path, allow_data_loss=True)

    assert raised.value.event == "opentofu_plan_failed"
    assert held["apply"] == 0


def test_a_second_cause_of_the_replacement_stops_the_run(held, tmp_path):
    """OpenTofu names one reason. Where it names the trigger though something else forces the
    replacement too, the plan made again still replaces the table, and no flag applies it."""
    still = _plan(REGION, reason="replace_because_cannot_update")
    held["shown"] = [REPLACED, still]

    with pytest.raises(CLIError) as raised:
        _run(tmp_path, allow_data_loss=True)

    assert raised.value.event == "table_layout_not_kept"
    assert held["apply"] == 0


def test_the_flag_still_lets_the_replacement_through(held, tmp_path):
    held["shown"] = [_plan(DAY_REGION)] * 2

    assert _run(tmp_path, allow_data_loss=True) == 0
    assert held["apply"] == 1
