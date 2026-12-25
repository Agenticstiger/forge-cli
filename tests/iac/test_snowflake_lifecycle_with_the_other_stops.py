# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A storage lifecycle policy on a plan the other Snowflake stops hold too.

The data-loss gate stops a policy that starts deleting rows. The stop for a row access policy the
plan takes off a table (``_apply_policy_removal``) and the one for a column its table does not have
yet (``_apply_new_columns``) read the same plan. Each still runs beside the others, for a plan
``fluid apply`` has just made and for a saved one, and an expiry that goes is stopped by none.
An expiry over a column its table does not have yet is one of the readers the last one stops for.
"""

from __future__ import annotations

import argparse
import copy
import logging
from typing import Any, Dict, Optional, Tuple

import pytest

from fluid_build.cli import _apply_new_columns as new_columns
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _apply_policy_removal as removal
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.providers.snowflake_lifecycle import ATTACHMENT_TYPE, POLICY_TYPE
from tests.iac import test_snowflake_new_column_readers as readers
from tests.iac.test_snowflake_lifecycle import _SCHEMA, _contract, _expose
from tests.iac.test_snowflake_lifecycle_gate import _ATTACHMENT, _POLICY, _attached, _change
from tests.iac.test_snowflake_lifecycle_gate import _policy as _policy_body
from tests.iac.test_snowflake_ownership_engine import _args, tofu  # noqa: F401  (tofu)
from tests.iac.test_snowflake_policy_removal import _attached as _filter
from tests.iac.test_snowflake_policy_removal import _table

pytestmark = pytest.mark.unit

_LOG = logging.getLogger("t")
_HAND = '"SHELF_DB"."LENDING"."HAND_FILTER"'
_DATA_LOSS = "opentofu_data_loss_gate"


@pytest.fixture(params=["a plan just made", "a saved plan"])
def apply(request, monkeypatch: pytest.MonkeyPatch, tmp_path):
    """The apply of ``plan`` for ``contract``, up to ``tofu apply``: ``True`` when it gets there,
    else the error of the stop that held it."""
    for name in (
        "_report_suppressed_drift",
        "_refuse_another_target",
        "reconcile_state_key",
        "_refuse_stale_before_hooks",
    ):
        monkeypatch.setattr(engine, name, lambda *a, **k: None)
    monkeypatch.setattr(engine, "_planned_destroys", lambda *a, **k: [])
    monkeypatch.setattr(engine, "_finish_apply", lambda *a, **k: True)

    def run(plan: Dict[str, Any], contract: Dict[str, Any], **flags: bool) -> Any:
        monkeypatch.setattr(engine.runner, "tofu_show_plan", lambda *a, **k: plan)
        eng = argparse.Namespace(
            plugin=get_iac_plugin("snowflake"),
            contract=contract,
            actions=[],
            workdir=str(tmp_path),
            env={},
            module="{}",
            provider="snowflake",
            report=None,
            target=argparse.Namespace(place=None),
        )
        given = {"allow_policy_removal": False, "allow_data_loss": False, "dry_run": False}
        args = argparse.Namespace(**{**given, **flags})
        if request.param == "a saved plan":
            record = {"planFile": "plan.tfplan", "sha256": "sha256:" + "0" * 64}
            return engine._apply_bound_plan(eng, args, _LOG, record, b"", applied_state=None)
        changes, removals = runner.saved_plan_changes(plan), runner.saved_plan_removals(plan)
        engine._review_plan(eng, args, _LOG, changes, removals)
        return True

    return run


@pytest.fixture
def preview(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    """What the review of ``plan`` prints, when it lets the plan on."""
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_planned_destroys", lambda *a, **k: [])

    def run(plan: Dict[str, Any], contract: Dict[str, Any], **how: Any) -> str:
        eng = argparse.Namespace(
            plugin=get_iac_plugin("snowflake"),
            contract=contract,
            workdir="",
            env={},
            module="{}",
            provider="snowflake",
            target=argparse.Namespace(place=None),
        )
        args = argparse.Namespace(allow_data_loss=how.pop("allow_data_loss", False))
        changes, removals = runner.saved_plan_changes(plan), runner.saved_plan_removals(plan)
        engine._review_plan(eng, args, _LOG, changes, removals, shown=plan, **how)
        return _said(capsys.readouterr().out)

    return run


def _stopped(apply, plan: Dict[str, Any], contract: Dict[str, Any], **flags: bool) -> CLIError:
    with pytest.raises(CLIError) as stop:
        apply(plan, contract, **flags)
    return stop.value


def _said(text: Any) -> str:
    return " ".join(str(text).split())


def _first_expiry() -> Dict[str, Any]:
    return _change(_ATTACHMENT, ["create"], None, _attached(), {"id": True})


def _expiry_and_a_filter_off() -> Dict[str, Any]:
    """A first expiry of the table, and a filter set outside the contract coming off it."""
    changes = [_table(_filter(_HAND, "LOAN_ID"), []), _first_expiry()]
    return {"resource_changes": changes, "resource_drift": []}


def test_a_plan_both_stops_hold_is_refused_once_and_names_both(apply) -> None:
    stop = _stopped(apply, _expiry_and_a_filter_off(), _contract())
    assert stop.event == _DATA_LOSS
    error = _said(stop.context["error"])
    assert "a storage lifecycle policy is attached" in error and "--allow-data-loss" in error
    assert "HAND_FILTER comes off table" in error and "--allow-policy-removal" in error


@pytest.mark.parametrize(
    "flag, event", [("allow_data_loss", removal.EVENT), ("allow_policy_removal", _DATA_LOSS)]
)
def test_one_flag_leaves_the_other_stop(apply, flag: str, event: str) -> None:
    assert _stopped(apply, _expiry_and_a_filter_off(), _contract(), **{flag: True}).event == event


def test_both_flags_let_the_plan_through(apply) -> None:
    both = {"allow_data_loss": True, "allow_policy_removal": True}
    assert apply(_expiry_and_a_filter_off(), _contract(), **both) is True


@pytest.mark.parametrize("allowed", [False, True], ids=["no flag", "both flags"])
def test_a_new_columns_reader_beside_an_expiry_stops_whatever_the_flags(
    apply, allowed: bool
) -> None:
    contract = readers._contract(readers._WITH_NOTE, dimensions=("NOTE",))
    plan = copy.deepcopy(readers._plan(readers._contract(), contract))
    contract["exposes"].append(_expose())
    plan["resource_changes"].append(_first_expiry())
    stop = _stopped(apply, plan, contract, allow_data_loss=allowed, allow_policy_removal=allowed)
    assert stop.event == new_columns.EVENT


_PLACE = "exposes[loans] binding.location.partitionBy"
_MISSING = f"table SHELF_DB.LENDING.LOANS has no column ADDED_ON yet, read by {_PLACE}"


def _loans(age: Optional[str], *, column: bool = True, **expose: Any) -> Dict[str, Any]:
    """The loans, expired by ``age`` (``None``: kept), with ``ADDED_ON`` declared or not."""
    schema = [*_SCHEMA, *([{"name": "ADDED_ON", "type": "date"}] if column else [])]
    how = {"partition_by": [age]} if age else {"partition_by": None, "expire": False}
    return _contract(_expose(**how, schema=schema, **expose))


def _changed(plan: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """The plan's one change of an object of type ``kind``."""
    (change,) = [c["change"] for c in plan["resource_changes"] if c["type"] == kind]
    return change


def _to_a_new_column(before: Optional[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(plan, contract)``: the loans gain ``ADDED_ON`` and expire by it, from ``before``."""
    contract = _loans("ADDED_ON")
    return copy.deepcopy(readers._plan(_loans(before, column=False), contract)), contract


_FROM = pytest.mark.parametrize("before", [None, "RETURNED_ON"], ids=["first", "moved"])


@_FROM
@pytest.mark.parametrize("allowed", [False, True], ids=["no flag", "every flag"])
def test_an_expiry_over_a_new_column_stops_whatever_the_flags(apply, before, allowed) -> None:
    """The data-loss gate does not count it, as Snowflake would refuse it. This stop holds it."""
    plan, contract = _to_a_new_column(before)
    assert get_iac_plugin("snowflake").plan_data_changes(plan) == []
    assert _changed(plan, ATTACHMENT_TYPE)["actions"] == (["update"] if before else ["create"])
    stop = _stopped(apply, plan, contract, allow_data_loss=allowed, allow_policy_removal=allowed)
    assert stop.event == new_columns.EVENT
    error = _said(stop.context["error"])
    assert _MISSING in error and "expiry stays as it is" in error
    assert "--allow-data-loss" not in error


def test_a_move_whose_policy_is_there_already_stops_too(apply) -> None:
    """The run before made the new policy and got no further: this plan adds nothing."""
    plan, contract = _to_a_new_column("RETURNED_ON")
    plan["resource_changes"] = [c for c in plan["resource_changes"] if c["type"] != POLICY_TYPE]
    assert runner.saved_plan_changes(plan)["add"] == 0
    stop = _stopped(apply, plan, contract, allow_data_loss=True)
    assert stop.event == new_columns.EVENT and _MISSING in _said(stop.context["error"])


def test_every_expose_that_expires_the_table_is_named() -> None:
    plan, contract = _to_a_new_column(None)
    contract["exposes"].append({**copy.deepcopy(contract["exposes"][0]), "exposeId": "returns"})
    (line,), _ = get_iac_plugin("snowflake").plan_unbuilt_columns(plan, contract)
    assert line == f"{_MISSING}, {_PLACE.replace('loans', 'returns')}"


@pytest.mark.parametrize(
    "before, after, live",
    [
        (_loans("RETURNED_ON"), _loans("RETURNED_AT"), None),
        (_loans("RETURNED_ON", column=False), _loans("RETURNED_ON"), None),
        (_loans("ADDED_ON"), _loans("ADDED_ON", retention="P60D"), ("LOAN_ID",)),
        (_loans("ADDED_ON"), _loans(None), ("LOAN_ID",)),
        (_loans(None, column=False), _loans("ADDED_ON"), ("LOAN_ID", "ADDED_ON")),
        (_loans(None, column=False), _loans("ADDED_ON"), ("LOAN_ID", "added_on")),
        (None, _loans("ADDED_ON"), None),
    ],
    ids=[
        "moved to a column that is there",
        "the new column is not the age column",
        "the attachment stays as it is",
        "the expiry goes",
        "the build has added the column",
        "the column is there in another case",
        "a new table",
    ],
)
def test_an_expiry_that_does_not_count(before, after, live) -> None:
    plan = readers._plan(before, after, live=live)
    for column in (_changed(plan, "snowflake_table")["after"] or {}).get("column", []):
        if live and column["name"] == "ADDED_ON":
            column["type"] = "DATE"
    assert get_iac_plugin("snowflake").plan_unbuilt_columns(plan, after) == ([], [])


def _retyped(held: Any, declared: str = "timestamp") -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The loans expired by ``RETURNED_ON``, declared as another type now, which the table has as
    ``held`` until the build runs."""
    schema = [{**c, "type": declared} if c["name"] == "RETURNED_ON" else c for c in _SCHEMA]
    contract = _contract(_expose(schema=schema))
    plan = copy.deepcopy(readers._plan(_contract(), contract))
    for column in _changed(plan, "snowflake_table")["after"]["column"]:
        if column["name"] == "RETURNED_ON":
            column["type"] = held
    return plan, contract


@pytest.mark.parametrize("allowed", [False, True], ids=["no flag", "every flag"])
def test_an_expiry_over_a_column_of_another_type_stops_whatever_the_flags(apply, allowed) -> None:
    """The old policy would come off, the new one be refused (003554), and the build that changes
    the type never run."""
    plan, contract = _retyped("DATE")
    assert _changed(plan, ATTACHMENT_TYPE)["actions"] == ["update"]
    stop = _stopped(apply, plan, contract, allow_data_loss=allowed, allow_policy_removal=allowed)
    assert stop.event == new_columns.EVENT
    assert (
        "table SHELF_DB.LENDING.LOANS has column RETURNED_ON as DATE and not yet as the "
        f"TIMESTAMP_NTZ the contract declares, read by {_PLACE} (if the build keeps making it a "
        "DATE, declare that type; an incremental dbt model is made again in full with "
        "--mode replace-and-build)"
    ) in _said(stop.context["error"])


@pytest.mark.parametrize(
    "held, declared, stops",
    [
        ("TIMESTAMP_NTZ(9)", "date", True),
        ("TIMESTAMP_LTZ(9)", "timestamp", True),
        ("timestamp_tz(3)", "timestamp_ltz", True),
        ("VARCHAR(16777216)", "date", True),
        ("TIMESTAMP(9)", "date", True),
        ("DATETIME", "date", True),
        ("TIMESTAMP_NTZ(9)", "timestamp", False),
        ("timestamp_ntz", "timestamp", False),
        ("DATE", "date", False),
        ("TIMESTAMP(9)", "timestamp_ltz", False),
        ("DATETIME", "timestamp_tz", False),
        ("", "date", False),
        (None, "date", False),
    ],
)
def test_the_type_of_the_age_column_is_compared_when_the_plan_knows_it(
    held, declared, stops
) -> None:
    plan, contract = _retyped(held, declared)
    _changed(plan, ATTACHMENT_TYPE)["actions"] = ["update"]
    lines, _ = get_iac_plugin("snowflake").plan_unbuilt_columns(plan, contract)
    assert len(lines) == int(stops)


def test_another_type_is_still_a_data_loss() -> None:
    """Snowflake would refuse it too, but only the missing column is left out of the gate."""
    plan, _contract_ = _retyped("DATE")
    assert len(get_iac_plugin("snowflake").plan_data_changes(plan)) == 1


@_FROM
def test_the_preview_says_ahead_that_an_expiry_over_a_new_column_stops(before, preview) -> None:
    said = preview(*_to_a_new_column(before), enforce=False)
    assert "`fluid apply` will stop" in said and _MISSING in said


# The two applies that name the column and go on.


def _beside_a_table_protected_again(before: Optional[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The expiry over a new column in a plan that puts a row filter back on another table."""
    plan, contract = _to_a_new_column(before)
    _filter_back(plan, contract)
    return plan, contract


def _filter_back(plan: Dict[str, Any], contract: Dict[str, Any]) -> None:
    """Add a table to both whose row filter the plan puts back on."""
    governed = readers._governed(readers._COLUMNS)
    again = readers._made_again(readers._plan(governed, copy.deepcopy(governed)), lost=("filter",))
    for entry in again["resource_changes"]:
        if entry["type"] == "snowflake_table":
            entry["change"]["actions"] = ["update"]
    plan["resource_changes"] += again["resource_changes"]
    contract["exposes"] += governed["exposes"]


@_FROM
@pytest.mark.parametrize("allowed", [False, True], ids=["no flag", "allow data loss"])
def test_an_apply_that_protects_a_table_again_goes_on_past_an_expiry(
    before, allowed, preview
) -> None:
    """An expiry the table had comes off and the new one is refused, so the table keeps its rows
    until the column is there."""
    plan, contract = _beside_a_table_protected_again(before)
    said = preview(plan, contract, allow_data_loss=allowed)
    assert _MISSING in said and "row filter back on GARDEN_DB.GROUNDS.SITES" in said
    assert "or the expiry a table had) until that is mended" in said


@_FROM
@pytest.mark.parametrize("apply", ["a saved plan"], indirect=True)
def test_a_saved_plan_counts_what_snowflake_may_take_by_then(apply, before) -> None:
    """A build outside fluid may add the column after the plan is saved, which leaves the state,
    and so OpenTofu's check of a stale plan, as they were: the policy would delete rows."""
    plan, contract = _beside_a_table_protected_again(before)
    stop = _stopped(apply, plan, contract)
    assert stop.event == _DATA_LOSS
    error = _said(stop.context["error"])
    assert "may have it by now, so run fluid apply on the contract, which plans again" in error
    assert apply(plan, contract, allow_data_loss=True) is True


@_FROM
@pytest.mark.parametrize("apply", ["a plan just made"], indirect=True)
def test_a_plan_just_made_does_not(apply, before) -> None:
    assert apply(*_beside_a_table_protected_again(before)) is True


def test_fluid_plan_says_ahead_that_the_saved_plan_needs_the_flag(preview) -> None:
    plan, contract = _beside_a_table_protected_again(None)
    said = preview(plan, contract, enforce=False, saved=True)
    assert "The apply will go on" in said and "unless given --allow-data-loss" in said


def _built_without_the_column(*, seen: bool) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """A build has made the table again without ``ADDED_ON``, so its attachment is gone.
    ``seen``: the refresh found that out."""
    contract = _loans("ADDED_ON")
    held = [column["name"] for column in _SCHEMA]
    plan = copy.deepcopy(readers._plan(contract, contract, live=held))
    (entry,) = [c for c in plan["resource_changes"] if c["type"] == ATTACHMENT_TYPE]
    was = entry["change"]["before"]
    entry["change"].update(actions=["create"], before=None)
    gone = {**entry, "change": {"actions": ["delete"], "before": was, "after": None}}
    plan["resource_drift"] = [gone] if seen else []
    return plan, contract


@pytest.mark.parametrize("seen", [True, False], ids=["it was attached", "not shown"])
def test_the_apply_after_a_build_that_took_the_column_goes_on(seen, preview) -> None:
    """It puts masks, filters and grants back. The expiry went with the old table and stays off:
    nothing is deleted until a build adds the column."""
    said = preview(*_built_without_the_column(seen=seen), after_build=True)
    assert "the build did not add a column the contract declares" in said and _MISSING in said


def test_that_apply_puts_the_filter_back_and_fails_on_the_expiry(
    tofu, tmp_path, monkeypatch, capsys  # noqa: F811
) -> None:
    """Through the engine, without the flag: ``tofu apply`` runs, and its failure is the run's."""
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    plan, contract = _built_without_the_column(seen=False)
    _filter_back(plan, contract)
    said = "Error: 000904 (42000): SQL compilation error: invalid identifier 'ADDED_ON'"
    tofu.update(exists=set(), shown=plan, summary=runner.saved_plan_changes(plan))
    tofu["apply_result"] = runner.TofuResult("apply", 1, "", said)
    monkeypatch.setattr(runner, "planned_removals", lambda _: runner.saved_plan_removals(plan))
    args = _args(tmp_path, contract=contract)
    with pytest.raises(CLIError) as failed:
        engine.apply_again_after_build(args, _LOG, contract, lambda losses: losses)
    assert tofu["apply"] == 1 and failed.value.event == "opentofu_apply_failed"
    assert _MISSING in _said(capsys.readouterr().out)


@pytest.mark.parametrize(
    "columns",
    [None, [], [{"name": "LOAN_ID"}, {"type": "DATE"}], [{"name": "added_on"}]],
    ids=["unknown", "empty", "a name unknown", "there in another case"],
)
def test_after_a_build_the_gate_refuses_what_snowflake_may_take(columns, preview) -> None:
    """The plan does not show that the column is missing, nor that the expiry was there."""
    plan, contract = _built_without_the_column(seen=False)
    _changed(plan, "snowflake_table")["after"]["column"] = columns
    (line,) = get_iac_plugin("snowflake").plan_data_changes(plan)
    assert "a storage lifecycle policy is attached" in line
    with pytest.raises(CLIError) as stop:
        preview(plan, contract, after_build=True)
    assert stop.value.event == _DATA_LOSS


@pytest.mark.parametrize("unknown", [{"on": [True]}, {"on": True}, {"table_name": True}])
def test_an_attachment_the_plan_does_not_show_whole_still_counts(unknown) -> None:
    plan, _contract_ = _built_without_the_column(seen=False)
    _changed(plan, ATTACHMENT_TYPE)["after_unknown"] = unknown
    assert len(get_iac_plugin("snowflake").plan_data_changes(plan)) == 1


def test_a_column_list_the_plan_cannot_show_or_a_table_it_leaves_out_still_counts() -> None:
    plan, _contract_ = _built_without_the_column(seen=False)
    _changed(plan, "snowflake_table")["after_unknown"] = {"column": True}
    assert len(get_iac_plugin("snowflake").plan_data_changes(plan)) == 1
    plan["resource_changes"] = [
        c for c in plan["resource_changes"] if c["type"] != "snowflake_table"
    ]
    assert len(get_iac_plugin("snowflake").plan_data_changes(plan)) == 1


def test_removing_an_expiry_trips_no_stop(apply, capsys: pytest.CaptureFixture) -> None:
    """A policy and its attachment that go delete no row and change no reader: no flag."""
    gone = [
        _change(_ATTACHMENT, ["delete"], _attached(), None),
        _change(_POLICY, ["delete"], _policy_body(), None),
    ]
    contract = _contract(_expose(expire=False, partition_by=None))
    assert apply({"resource_changes": gone, "resource_drift": []}, contract) is True
    said = _said(capsys.readouterr().out)
    assert "Not gated: 2 resource(s) that hold no data: Snowflake storage lifecycle" in said
