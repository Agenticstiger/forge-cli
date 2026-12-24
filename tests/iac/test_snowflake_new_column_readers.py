# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A new column and what reads it, declared in one change, on a table that exists.

The module leaves a table's columns to the build that writes them, and it is applied before that
build. So a semantic view or a data metric function over a column the build has yet to add fails
at Snowflake, the view after the old one is dropped. The apply stops before ``tofu apply``
instead, and goes on once the table holds the column.

``tofu`` is faked: the saved plan is made from the modules forge writes for the contract before
and after the change, with the table's ``column`` as ``ignore_changes`` leaves it, which is as
the table is (``test_the_plan_shows_the_columns_the_table_has`` checks that with the real one).
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence

import pytest

from fluid_build.cli import _apply_new_columns as new_columns
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError, print_cli_error_to_stderr
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.module import build_module
from fluid_build.observability.secret_redactor import register_secret

from .test_snowflake_ownership_engine import _args, tofu  # noqa: F401  (tofu)

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]

_LOG = logging.getLogger("test.iac.snowflake_new_columns")
_TABLE = "snowflake_table"
_VIEW = "snowflake_semantic_view"
_COLUMNS = ("SITE_ID", "STATUS", "VISITS")


def _contract(
    columns: Sequence[str] = _COLUMNS,
    *,
    dimensions: Sequence[str] = ("STATUS",),
    rules: Sequence[str] = ("SITE_ID",),
) -> Dict[str, Any]:
    """A garden's table of plots, with a dimension and a completeness rule per name given."""
    return {
        "fluidVersion": "0.7.7",
        "id": "library.gardens",
        "name": "Garden plots",
        "exposes": [
            {
                "exposeId": "sites",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "GARDEN_DB", "schema": "GROUNDS", "table": "SITES"},
                },
                "contract": {
                    "schema": [
                        {
                            "name": name,
                            "type": "integer" if name == "VISITS" else "string",
                            "required": name == "SITE_ID",
                        }
                        for name in columns
                    ],
                    "dq": {
                        "rules": [
                            {
                                "id": f"{name.lower()}_known",
                                "type": "completeness",
                                "selector": name,
                                "severity": "error",
                            }
                            for name in rules
                        ]
                    },
                },
                "semantics": {
                    "entities": [{"name": "site", "type": "primary", "expr": "SITE_ID"}],
                    "dimensions": [
                        {"name": name.lower(), "type": "categorical"} for name in dimensions
                    ],
                    "measures": [{"name": "visit_total", "agg": "sum", "expr": "VISITS"}],
                },
            }
        ],
    }


def _resources(contract: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """``address -> body`` of the module forge writes for ``contract``."""
    module = json.loads(build_module(get_iac_plugin("snowflake"), copy.deepcopy(contract)))
    return {
        f"{kind}.{name}": body
        for kind, named in module["resource"].items()
        for name, body in named.items()
    }


def _unknown_policies(body: Dict[str, Any], old: Dict[str, Any]) -> None:
    """A policy ``old`` holds has its name in the plan; one the plan creates does not yet."""

    def there(reference: str) -> bool:
        return reference[2:].rpartition(".")[0] in old

    if "masking_policy" in body and not there(body["masking_policy"]):
        del body["masking_policy"]
    for attached in body.get("row_access_policy") or []:
        if not there(attached["policy_name"]):
            del attached["policy_name"]


def _plan(
    before: Optional[Dict[str, Any]],
    after: Dict[str, Any],
    live: Optional[Sequence[str]] = None,
    replaced: bool = False,
) -> Dict[str, Any]:
    """The saved plan from ``before`` applied (``None``: nothing exists) to ``after``. ``live``:
    the columns the table has, when a build has written others than ``before`` declares.
    ``replaced``: the plan replaces the table, which is then created with what is declared."""
    old, new = _resources(before) if before else {}, _resources(after)
    changes: List[Dict[str, Any]] = []
    for address in sorted({*old, *new}):
        kind = address.partition(".")[0]
        was, will = copy.deepcopy(old.get(address)), copy.deepcopy(new.get(address))
        if will is not None:
            _unknown_policies(will, old)
        if kind == _TABLE and was is not None and will is not None:
            if live is not None:
                was["column"] = [{"name": name, "type": "VARCHAR"} for name in live]
            if not replaced:
                will["column"] = was["column"]  # ignore_changes
        if kind == _TABLE and replaced:
            actions = ["delete", "create"]
        elif was is None:
            actions = ["create"]
        elif will is None:
            actions = ["delete"]
        elif was == will:
            actions = ["no-op"]
        else:
            actions = ["delete", "create"] if kind in (_VIEW, "snowflake_execute") else ["update"]
        changes.append(
            {
                "address": address,
                "mode": "managed",
                "type": kind,
                "name": address.partition(".")[2],
                "change": {
                    "actions": actions,
                    "before": was,
                    "after": will,
                    "after_unknown": {},
                },
            }
        )
    return {
        "format_version": "1.2",
        "resource_changes": changes,
        "prior_state": {"values": {"root_module": {}}},
    }


@pytest.fixture
def apply(tofu, tmp_path, monkeypatch):  # noqa: F811
    """``fluid apply`` of ``contract`` against ``plan``: how many times ``tofu apply`` ran."""
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    tofu["exists"] = set()
    saved = engine.runner.saved_plan_removals
    monkeypatch.setattr(engine.runner, "planned_removals", lambda _plan: saved(tofu["shown"]))

    def run(contract: Dict[str, Any], plan: Dict[str, Any], **how: Any) -> int:
        tofu["shown"] = plan
        tofu["summary"] = engine.runner.saved_plan_changes(plan)
        args = _args(tmp_path, contract=contract, allow_data_loss=True)
        engine.apply_via_opentofu(args, _LOG, contract=contract, **how)
        return int(tofu["apply"])

    run.calls = tofu
    return run


def _lines(contract: Dict[str, Any], plan: Dict[str, Any]) -> List[str]:
    lines, _protected = get_iac_plugin("snowflake").plan_unbuilt_columns(plan, contract)
    return lines


def _said(text: str) -> str:
    """What was printed, its wrapping undone."""
    return " ".join(text.split())


_WITH_NOTE = (*_COLUMNS, "NOTE")
_READERS = pytest.mark.parametrize(
    "readers, place",
    [
        ({"dimensions": ("STATUS", "NOTE")}, "exposes[sites] semantics.dimensions[1]"),
        ({"rules": ("SITE_ID", "NOTE")}, "quality rule note_known"),
    ],
    ids=["dimension", "quality rule"],
)


# ── the apply ────────────────────────────────────────────────────────────


@_READERS
def test_a_new_column_and_its_reader_in_one_change_stop_before_tofu_apply(
    apply, readers, place
) -> None:
    contract = _contract(_WITH_NOTE, **readers)
    with pytest.raises(CLIError) as stopped:
        apply(contract, _plan(_contract(), contract))
    assert apply.calls["apply"] == 0
    assert stopped.value.event == new_columns.EVENT
    error = stopped.value.context["error"]
    assert "every table, view, grant, quality rule and expiry stays as it is" in error
    assert f"table GARDEN_DB.GROUNDS.SITES has no column NOTE yet, read by {place}." in error
    first, second = stopped.value.suggestions
    assert "keep the column" in first and "--mode amend-and-build" in first
    assert "run it first" in second and "plan saved before the build" in second


@_READERS
def test_the_apply_after_a_build_that_added_the_column_goes_on(
    apply, capsys, readers, place
) -> None:
    contract = _contract(_WITH_NOTE, **readers)
    plan = _plan(_contract(), contract, live=_WITH_NOTE)
    assert apply(contract, plan, redeclare=True) == 1
    assert apply(contract, plan) == 2  # and so does a later run
    assert "NOTE" not in capsys.readouterr().out


@_READERS
def test_the_apply_after_a_build_that_did_not_add_it_says_so_and_goes_on(
    apply, capsys, readers, place
) -> None:
    """It puts masks, the row filter and grants back on a table the build made again."""
    contract = _contract(_WITH_NOTE, **readers)
    assert apply(contract, _plan(_contract(), contract), redeclare=True) == 1
    out = _said(capsys.readouterr().out)
    assert "the build did not add a column the contract declares" in out
    assert f"no column NOTE yet, read by {place}" in out


def test_a_new_table_goes_on(apply) -> None:
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE",))
    assert apply(contract, _plan(None, contract)) == 1


def test_a_table_the_plan_replaces_goes_on(apply) -> None:
    """It is created again with every declared column."""
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE",))
    assert apply(contract, _plan(_contract(), contract, replaced=True)) == 1


def test_the_new_column_alone_goes_on(apply) -> None:
    contract = _contract(_WITH_NOTE)
    assert apply(contract, _plan(_contract(), contract)) == 1


def test_the_stop_comes_before_the_data_loss_gate_and_announces_no_override(
    apply, caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",))
    with caplog.at_level(logging.WARNING), pytest.raises(CLIError) as stopped:
        apply(contract, _plan(_contract(), contract))  # runs with --allow-data-loss
    assert stopped.value.event == new_columns.EVENT
    assert "bypassing the data-loss gate" not in caplog.text


def test_an_apply_of_a_saved_plan_stops(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",))
    plan = _plan(_contract(), contract)
    for name in ("_refuse_another_target", "reconcile_state_key", "_refuse_stale_before_hooks"):
        monkeypatch.setattr(engine, name, lambda *a, **k: None)
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    monkeypatch.setattr(engine.runner, "tofu_show_plan", lambda *a, **k: plan)
    monkeypatch.setattr(engine, "_finish_apply", lambda *a, **k: pytest.fail("applied"))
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
    record = {"planFile": "plan.tfplan", "sha256": "sha256:" + "0" * 64}
    with pytest.raises(CLIError) as stopped:
        engine._apply_bound_plan(
            eng, argparse.Namespace(), _LOG, record, b"saved", applied_state=None
        )
    assert stopped.value.event == new_columns.EVENT


def _review(contract: Dict[str, Any], shown: Any, **how: Any) -> str:
    eng = argparse.Namespace(
        plugin=get_iac_plugin("snowflake"), contract=contract, workdir="", env={}
    )
    how = {"enforce": True, "after_build": False, **how}
    said = engine._review_new_columns(eng, {"add": 1, "change": 0, "remove": 1}, shown, **how)
    if said:
        engine.cprint_literal(said)
    return said


def test_the_plan_preview_says_the_apply_will_stop(monkeypatch, capsys) -> None:
    """``fluid plan --tofu``, through the plan review itself."""
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",))
    plan = _plan(_contract(), contract)
    eng = argparse.Namespace(
        plugin=get_iac_plugin("snowflake"),
        contract=contract,
        workdir="",
        env={},
        module="{}",
        provider="snowflake",
        target=argparse.Namespace(place=None),
    )
    runner = engine.runner
    changes, removals = runner.saved_plan_changes(plan), runner.saved_plan_removals(plan)
    engine._review_plan(
        eng, argparse.Namespace(), _LOG, changes, removals, enforce=False, shown=plan
    )
    out = _said(capsys.readouterr().out)
    assert "`fluid apply` will stop" in out
    assert "has no column NOTE yet, read by exposes[sites] semantics.dimensions[0]" in out
    assert "--mode amend-and-build" in out


def test_a_plan_that_cannot_be_read_back_is_said_and_goes_on(capsys) -> None:
    _review(_contract(), None)
    assert "could not be read back" in _said(capsys.readouterr().out)


def test_a_check_that_fails_is_said_and_goes_on(apply, monkeypatch, capsys) -> None:
    """The apply it would hold back may be the one that puts masks back after a build."""
    from fluid_build.iac.providers import snowflake_new_columns

    monkeypatch.setattr(snowflake_new_columns, "_reads", lambda *a: {}["x"])
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",))
    for number, after_build in enumerate((True, False), start=1):
        assert apply(contract, _plan(_contract(), contract), redeclare=after_build) == number
        assert "could not be checked (KeyError)" in _said(capsys.readouterr().out)


def _governed(columns: Sequence[str], *, filtered: str = "STATUS", masked: str = "VISITS") -> Any:
    """The plots with a mask and a row filter, and rules, as semantics are not for such a table."""
    contract = _contract(columns, rules=("SITE_ID", *(c for c in columns if c == "NOTE")))
    expose = contract["exposes"][0]
    del expose["semantics"]
    expose["policy"] = {
        "authz": {
            "columnRestrictions": [
                {"principal": "role:VISITOR", "columns": [masked], "access": "deny"}
            ],
            "rowFilters": [{"principal": "role:VISITOR", "where": f"{filtered} = 'open'"}],
        }
    }
    return contract


def _made_again(plan: Dict[str, Any], *, lost: Sequence[str]) -> Dict[str, Any]:
    """``plan`` when something outside fluid has created the governed table again: its row filter
    is gone from the refreshed state (``lost``), its mask application is, or both. The policies
    themselves stay, so the plan knows their names."""
    names = {"database": "GARDEN_DB", "schema": "GROUNDS", "name": "SITES"}
    full_name = '"GARDEN_DB"."GROUNDS"."SITES"'
    for entry in plan["resource_changes"]:
        change = entry["change"]
        if entry["type"] == _TABLE and change["before"] and "row_access_policy" in change["after"]:
            change["before"].update(names, fully_qualified_name=full_name)
            change["before"]["row_access_policy"] = copy.deepcopy(
                [] if "filter" in lost else change["after"]["row_access_policy"]
            )
        application = entry["type"] == "snowflake_table_column_masking_policy_application"
        if application and change["after"]:
            change["after"]["table"] = full_name
            if "mask" in lost:
                # As provider 2.25.0 plans it: read back with no policy, then attached again.
                change["actions"] = ["delete", "create"]
                change["before"] = {**change["after"], "masking_policy": ""}
    return plan


@pytest.mark.parametrize("lost", [("mask",), ("filter",), ("mask", "filter")])
def test_an_apply_that_protects_a_table_again_goes_on(apply, capsys, lost) -> None:
    """A stop would leave the table open until someone changed the contract."""
    contract = _governed(_WITH_NOTE)
    plan = _made_again(_plan(_governed(_COLUMNS), contract), lost=lost)
    assert apply(contract, plan) == 1
    out = _said(capsys.readouterr().out)
    assert "has no column NOTE yet, read by quality rule note_known" in out
    assert "The apply goes on, as it also puts a mask or a row filter back on GARDEN_DB." in out
    assert "--mode amend-and-build" in out
    _review(contract, plan, enforce=False)
    assert "The apply will go on" in _said(capsys.readouterr().out)


def _with_beds(governed: Dict[str, Any], columns: Sequence[str]) -> Dict[str, Any]:
    """``governed`` beside a table of beds with semantics over ``columns``."""
    beds = _contract(columns, dimensions=columns[3:], rules=())["exposes"][0]
    beds["exposeId"] = "beds"
    beds["binding"]["location"]["table"] = "BEDS"
    governed["exposes"].append(beds)
    return governed


@pytest.mark.parametrize("declared", ["columnRestrictions", "rowFilters", "one more column"])
def test_a_mask_or_a_filter_declared_for_the_first_time_does_not_let_it_on(apply, declared) -> None:
    """Its policy is new too. The view of the other table would be lost for a table that nothing
    has made again."""
    before, after = _governed(_COLUMNS), _governed(_COLUMNS)
    if declared == "one more column":
        restrictions = after["exposes"][0]["policy"]["authz"]["columnRestrictions"]
        restrictions[0]["columns"].append("SITE_ID")
    else:
        del before["exposes"][0]["policy"]["authz"][declared]
    before, after = _with_beds(before, _COLUMNS), _with_beds(after, _WITH_NOTE)
    plan = _made_again(_plan(before, after), lost=())
    for entry in plan["resource_changes"]:
        address, change = entry["address"], entry["change"]
        if address not in _resources(before) and "mask" in address:
            assert change["actions"] == ["create"]
        if declared == "rowFilters" and address.endswith("_SITES") and entry["type"] == _TABLE:
            change["before"]["row_access_policy"] = []
    with pytest.raises(CLIError) as stopped:
        apply(after, plan)
    assert stopped.value.event == new_columns.EVENT
    assert "GARDEN_DB.GROUNDS.BEDS has no column NOTE yet" in stopped.value.context["error"]


def _policies_gone_too(plan: Dict[str, Any], *, lost: Sequence[str]) -> Dict[str, Any]:
    """``_made_again`` when the policies went as well, as with a schema put in the place of
    another: the plan creates them. The state still tells the attachments were there: a mask by its
    empty policy, a row filter by the drift."""
    plan = _made_again(plan, lost=lost)
    drift = []
    for entry in plan["resource_changes"]:
        change, kind = entry["change"], entry["type"]
        if kind in ("snowflake_masking_policy", "snowflake_row_access_policy"):
            change.update(actions=["create"], before=None)
        if kind == "snowflake_table_column_masking_policy_application":
            change["after"].pop("masking_policy", None)
        if kind == _TABLE and change["after"].get("row_access_policy") and "filter" in lost:
            had = copy.deepcopy(change["after"])
            for attached in change["after"]["row_access_policy"]:
                attached.pop("policy_name", None)
            left = {**had, "row_access_policy": []}
            drift.append({**entry, "change": {"actions": ["update"], "before": had, "after": left}})
    return {**plan, "resource_drift": drift}


@pytest.mark.parametrize("lost", [("mask",), ("filter",)])
def test_a_table_whose_policies_went_with_it_is_protected_again(apply, capsys, lost) -> None:
    before = _with_beds(_governed(_COLUMNS), _COLUMNS)
    after = _with_beds(_governed(_COLUMNS), _WITH_NOTE)
    plan = _policies_gone_too(_plan(before, after), lost=lost)
    assert apply(after, plan) == 1
    out = _said(capsys.readouterr().out)
    assert "row filter back on GARDEN_DB.GROUNDS.SITES." in out
    assert "what it replaces is gone (a view with its grants, or the expiry a table had)" in out
    del plan["resource_drift"]
    for entry in plan["resource_changes"]:
        if entry["type"] == "snowflake_table_column_masking_policy_application":
            entry["change"].update(actions=["create"], before=None)
    with pytest.raises(CLIError):  # neither sign: the policies read as declared just now
        apply(after, plan)


@pytest.mark.parametrize("case", ["the mask is on, its policy new", "the policy is there"])
def test_how_a_mask_is_attached_tells_whether_it_goes_back_on(apply, case) -> None:
    """A mask that is on and gets another policy, as for a new column type, was never off: the
    apply stops. One the state never held, whose policy is there, is what a run that failed
    between the two left behind: it goes on."""
    before = _with_beds(_governed(_COLUMNS), _COLUMNS)
    after = _with_beds(_governed(_COLUMNS), _WITH_NOTE)
    plan = _made_again(_plan(before, after), lost=())
    kind = "snowflake_table_column_masking_policy_application"
    (mask,) = [e["change"] for e in plan["resource_changes"] if e["type"] == kind]
    if case == "the policy is there":
        mask.update(actions=["create"], before=None)
        assert apply(after, plan) == 1
        return
    mask["actions"] = ["delete", "create"]
    del mask["after"]["masking_policy"]  # not known until it is made
    assert mask["before"]["masking_policy"]
    with pytest.raises(CLIError) as stopped:
        apply(after, plan)
    assert stopped.value.event == new_columns.EVENT


def test_other_drift_protects_nothing(apply) -> None:
    """A table whose comment someone changed, or that lost a grant, and that gets its first mask
    and row filter in this change: nothing it had is put back."""
    before, after = _governed(_COLUMNS), _governed(_COLUMNS)
    del before["exposes"][0]["policy"]
    before, after = _with_beds(before, _COLUMNS), _with_beds(after, _WITH_NOTE)
    plan = _made_again(_plan(before, after), lost=("filter",))
    kinds = [entry["type"] for entry in plan["resource_changes"]]
    assert "snowflake_table_column_masking_policy_application" in kinds
    bare = {"comment": "by hand", "row_access_policy": []}
    changed = {"actions": ["update"], "before": bare, "after": {**bare, "comment": ""}}
    grant = {"type": "snowflake_grant_privileges_to_account_role", "address": "x.y"}
    plan["resource_drift"] = [
        *({**e, "change": changed} for e in plan["resource_changes"] if e["type"] == _TABLE),
        {**grant, "change": {"actions": ["delete"], "before": {}, "after": None}},
        None,
        {"type": _TABLE},
    ]
    with pytest.raises(CLIError) as stopped:
        apply(after, plan)
    assert stopped.value.event == new_columns.EVENT


@pytest.mark.parametrize("kind", ["snowflake_iceberg_table", "snowflake_view"])
@pytest.mark.parametrize("lost", ["mask", "filter"])
def test_an_iceberg_table_or_a_view_is_protected_again_too(kind: str, lost: str) -> None:
    before = _with_beds(_governed(_COLUMNS), _COLUMNS)
    after = _with_beds(_governed(_COLUMNS), _WITH_NOTE)
    plan = _made_again(_plan(before, after), lost=(lost,))
    for entry in plan["resource_changes"]:
        if entry["address"].endswith("_SITES") and entry["type"] == _TABLE:
            entry["type"] = kind
    _lines_, protected = get_iac_plugin("snowflake").plan_unbuilt_columns(plan, after)
    assert protected == ["GARDEN_DB.GROUNDS.SITES"]


def test_the_table_protected_may_be_another_than_the_one_with_the_new_column(apply) -> None:
    before = _with_beds(_governed(_COLUMNS), _COLUMNS)
    after = _with_beds(_governed(_COLUMNS), _WITH_NOTE)
    assert apply(after, _made_again(_plan(before, after), lost=("mask", "filter"))) == 1


def test_a_new_governed_table_is_not_one_protected_again() -> None:
    before = _with_beds(_governed(_COLUMNS), _COLUMNS)
    after = _with_beds(_governed(_COLUMNS), _WITH_NOTE)
    plan = _made_again(_plan(before, after), lost=("mask", "filter"))
    for entry in plan["resource_changes"]:
        if entry["address"].endswith("_SITES") and entry["type"] == _TABLE:
            entry["change"].update(actions=["create"], before=None)
    assert get_iac_plugin("snowflake").plan_unbuilt_columns(plan, after)[1] == []


def test_a_governed_table_that_keeps_its_policies_stops(apply) -> None:
    contract = _governed(_WITH_NOTE)
    with pytest.raises(CLIError) as stopped:
        apply(contract, _made_again(_plan(_governed(_COLUMNS), contract), lost=()))
    assert stopped.value.event == new_columns.EVENT


@pytest.mark.parametrize("policy", [{"masked": "NOTE"}, {"filtered": "NOTE"}])
def test_a_mask_or_a_filter_over_the_missing_column_protects_nothing(apply, policy) -> None:
    """The policy is there and the table was made again without the column: it cannot go back."""
    before, contract = _governed(_WITH_NOTE, **policy), _governed(_WITH_NOTE, **policy)
    del before["exposes"][0]["contract"]["dq"]
    lost = ("mask",) if "masked" in policy else ("filter",)
    plan = _made_again(_plan(before, contract, live=_COLUMNS), lost=lost)
    with pytest.raises(CLIError) as stopped:
        apply(contract, plan)
    assert stopped.value.event == new_columns.EVENT


def test_what_goes_on_is_not_said_when_a_gate_stops_the_apply(apply, capsys, monkeypatch) -> None:
    def refused(*_a: Any, **_k: Any) -> None:
        raise CLIError(1, "opentofu_data_loss_gate", {"error": "x"})

    monkeypatch.setattr(engine, "_enforce_gates", refused)
    contract = _contract(_WITH_NOTE, rules=("NOTE",))
    with pytest.raises(CLIError):
        apply(contract, _plan(_contract(), contract), redeclare=True)
    assert "goes on" not in _said(capsys.readouterr().out)


def test_the_stop_never_says_a_view_would_be_dropped(apply) -> None:
    """There may be none yet, or only a rule reads the column."""
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",))
    with pytest.raises(CLIError) as stopped:
        apply(contract, _plan(_contract(), contract))
    said = " ".join([str(stopped.value.context["error"]), *stopped.value.suggestions])
    assert "drop" not in said and "replace" not in said


# ── what counts ──────────────────────────────────────────────────────────


def _joined(*, code_there: bool, opened: Sequence[str] = ()) -> Dict[str, Any]:
    """The plots joined to a table of countries, which holds CODE or gains it, and ``opened``."""
    contract = _contract((*_COLUMNS, "COUNTRY"))
    sites = contract["exposes"][0]
    names = [*(["CODE"] if code_there else []), "TITLE", *opened]
    contract["exposes"].append(
        {
            "exposeId": "countries",
            "kind": "table",
            "binding": {
                "platform": "snowflake",
                "format": "snowflake_table",
                "location": {"database": "GARDEN_DB", "schema": "GROUNDS", "table": "COUNTRIES"},
            },
            "contract": {"schema": [{"name": name, "type": "string"} for name in names]},
            "semantics": {
                "dimensions": [
                    {"name": f"country_{name.lower()}", "type": "categorical", "expr": name}
                    for name in ("TITLE", *opened)
                ]
            },
        }
    )
    if code_there:
        sites["semantics"]["relationships"] = [
            {
                "name": "site_country",
                "to": "countries",
                "fromColumns": ["COUNTRY"],
                "toColumns": ["CODE"],
                "cardinality": "many_to_one",
            }
        ]
    return contract


def test_a_column_missing_in_a_joined_table_counts_once_with_every_reader() -> None:
    """OPENED is read by the joined table's own view and by the view that joins it: one line,
    one place."""
    before, after = _joined(code_there=True), _joined(code_there=True, opened=("OPENED",))
    assert _lines(after, _plan(before, after)) == [
        "table GARDEN_DB.GROUNDS.COUNTRIES has no column OPENED yet, read by "
        "exposes[countries] semantics.dimensions[1]"
    ]


def test_a_join_on_a_new_column_of_the_joined_table_names_the_relationship() -> None:
    before, after = _joined(code_there=False), _joined(code_there=True)
    assert _lines(after, _plan(before, after)) == [
        "table GARDEN_DB.GROUNDS.COUNTRIES has no column CODE yet, read by "
        "exposes[sites] semantics.relationships[0]"
    ]


def test_a_join_on_a_new_column_of_the_main_table_names_the_relationship() -> None:
    before, after = _joined(code_there=True), _joined(code_there=True)
    del before["exposes"][0]["semantics"]["relationships"]
    del before["exposes"][0]["contract"]["schema"][-1]
    assert _lines(after, _plan(before, after)) == [
        "table GARDEN_DB.GROUNDS.SITES has no column COUNTRY yet, read by "
        "exposes[sites] semantics.relationships[0]"
    ]


def test_a_name_two_joined_tables_share_is_told_apart() -> None:
    """CODE is missing in one of two joined tables, and TITLE in none: only what reads that
    table's CODE is named."""
    before, after = _joined(code_there=True), _joined(code_there=True)
    for contract in (before, after):
        first = contract["exposes"][1]
        first["semantics"]["dimensions"].append({"name": "country_code", "expr": "CODE"})
        second = copy.deepcopy(first)
        second["exposeId"] = "regions"
        second["binding"]["location"]["table"] = "REGIONS"
        second["semantics"]["dimensions"] = [
            {"name": "region_title", "expr": "TITLE"},
            {"name": "region_code", "expr": "CODE"},
        ]
        contract["exposes"].append(second)
        relationships = contract["exposes"][0]["semantics"]["relationships"]
        relationships.append({**relationships[0], "name": "site_region", "to": "regions"})
    del before["exposes"][2]["contract"]["schema"][0]
    del before["exposes"][2]["semantics"]
    del before["exposes"][0]["semantics"]["relationships"][1]
    assert _lines(after, _plan(before, after)) == [
        "table GARDEN_DB.GROUNDS.REGIONS has no column CODE yet, read by "
        "exposes[regions] semantics.dimensions[1], exposes[sites] semantics.relationships[1]"
    ]


def test_a_reader_that_stays_beside_one_the_plan_creates_does_not_count() -> None:
    """The column went from the table. The new rule reads another one, and neither the view nor
    the old rule is touched."""
    before = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE",))
    after = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE", "STATUS"))
    plan = _plan(before, after, live=_COLUMNS)
    created = [c["type"] for c in plan["resource_changes"] if "create" in c["change"]["actions"]]
    assert created == ["snowflake_execute"]
    assert _lines(after, plan) == []


@pytest.mark.parametrize(
    "first, second",
    [
        (("entities", {"name": "note", "type": "unique", "expr": "NOTE"}), '"NOTE"'),
        (("dimensions", {"name": "loud", "type": "categorical", "expr": "UPPER(NOTE)"}), None),
    ],
    ids=["an entity and a quoted dimension", "two equal dimensions"],
)
def test_two_entries_the_view_holds_as_one_are_both_named(first, second) -> None:
    contract = _contract(_WITH_NOTE, dimensions=())
    semantics = contract["exposes"][0]["semantics"]
    kind, entry = first
    semantics[kind].append(entry)
    semantics["dimensions"].append(
        {**entry, "type": "categorical", "expr": second or entry["expr"]}
    )
    (line,) = _lines(contract, _plan(_contract(), contract))
    where = "exposes[sites] semantics."
    places = {
        "entities": ["entities[1]", "dimensions[0]"],
        "dimensions": ["dimensions[0]", "dimensions[1]"],
    }
    assert line.partition(" yet, read by ")[2].split(", ") == [where + p for p in places[kind]]


def test_only_the_metrics_computed_from_the_column_are_named() -> None:
    """Whatever order they are declared in, and by the keys the view is made from."""
    contract = _contract(_WITH_NOTE)
    semantics = contract["exposes"][0]["semantics"]
    semantics["measures"].append({"name": "notes", "agg": "count", "expr": "NOTE"})
    ratio = {"type": "ratio", "denominator": "visit_total"}
    semantics["metrics"] = [
        {"name": "far", "type": "derived", "expr": "near + 1"},
        {"name": "near", "type": "ratio", "inputMetrics": ["visit_total", "notes"]},
        {**ratio, "name": "even", "numerator": "visit_total", "inputMetrics": ["notes"]},
        {**ratio, "name": "over", "numerator": "visit_total", "denominator": "notes"},
        {"name": "plain", "type": "simple", "measure": "visit_total", "expr": "notes"},
    ]
    (line,) = _lines(contract, _plan(_contract(), contract))
    where = "exposes[sites] semantics."
    assert line.partition(" yet, read by ")[2].split(", ") == [
        where + place for place in ("measures[1]", "metrics[0]", "metrics[1]", "metrics[3]")
    ]


def test_every_reader_is_named_once() -> None:
    """An entity and a dimension over one column are one dimension of the view; a metric of the
    measure's own name is the measure; a ratio reads the column through its measure."""
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE",))
    semantics = contract["exposes"][0]["semantics"]
    semantics["entities"].append({"name": "note", "type": "unique", "expr": "NOTE"})
    semantics["measures"].append({"name": "notes", "agg": "count", "expr": "NOTE"})
    semantics["metrics"] = [
        {"name": "visit_total", "type": "simple", "measure": "visit_total"},
        {"name": "notes", "type": "simple", "measure": "notes"},
        {
            "name": "noted_share",
            "type": "ratio",
            "numerator": "notes",
            "denominator": "visit_total",
        },
        {"name": "noted_twice", "type": "derived", "expr": "noted_share * 2"},
    ]
    (line,) = _lines(contract, _plan(_contract(), contract))
    said, _, places = line.partition(" yet, read by ")
    assert said == "table GARDEN_DB.GROUNDS.SITES has no column NOTE"
    where = "exposes[sites] semantics."
    assert sorted(places.split(", ")) == sorted(
        [
            f"{where}entities[1]",
            f"{where}dimensions[0]",
            f"{where}measures[1]",
            f"{where}metrics[1]",
            f"{where}metrics[2]",
            f"{where}metrics[3]",
            "quality rule note_known",
        ]
    )


def test_two_new_columns_are_two_lines() -> None:
    contract = _contract((*_WITH_NOTE, "SOIL"), dimensions=("NOTE", "SOIL"), rules=("SOIL",))
    lines = _lines(contract, _plan(_contract(), contract))
    assert [line.partition(" has no column ")[2] for line in lines] == [
        "NOTE yet, read by exposes[sites] semantics.dimensions[0]",
        "SOIL yet, read by exposes[sites] semantics.dimensions[1], quality rule soil_known",
    ]


def test_a_view_the_plan_leaves_as_it_is_does_not_count() -> None:
    """A column someone dropped from the table: the view is broken already, and nothing this
    plan does touches it."""
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE",))
    changed = copy.deepcopy(contract)
    changed["exposes"][0]["description"] = "Garden plots by the river."
    plan = _plan(contract, changed, live=_COLUMNS)
    view = next(c["change"] for c in plan["resource_changes"] if c["type"] == _VIEW)
    for actions in (["no-op"], ["update"]):  # the comment alone is altered in place
        view["actions"] = actions
        assert _lines(changed, plan) == []


@pytest.mark.parametrize("live", ["note", "Note"])
def test_a_column_there_in_another_case_does_not_count(live: str) -> None:
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE",))
    assert _lines(contract, _plan(_contract(), contract, live=(*_COLUMNS, live))) == []


@pytest.mark.parametrize("column", [None, [], "unknown", [{"name": "STATUS"}, {"type": "VARCHAR"}]])
def test_a_table_whose_columns_the_plan_does_not_say_does_not_count(column: Any) -> None:
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",))
    plan = _plan(_contract(), contract)
    table = next(c["change"] for c in plan["resource_changes"] if c["type"] == _TABLE)
    table["after"]["column"] = column
    assert _lines(contract, plan) == []


def test_contract_text_in_a_line_is_spelled_and_masked(capsys: pytest.CaptureFixture) -> None:
    secret = "Zk7-plot-gate-93Qx"  # pragma: allowlist secret
    register_secret(secret)
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",), rules=("NOTE",))
    expose = contract["exposes"][0]
    expose["exposeId"] = f"sites\n  forged: line\x1b[31m {secret}"
    expose["contract"]["dq"]["rules"][0]["id"] = f"note\x1b[2K\nknown {secret}"
    plan = _plan(_contract(), contract)
    (line,) = _lines(contract, plan)
    assert line.isprintable()
    with pytest.raises(CLIError) as stopped:
        _review(contract, plan)
    print_cli_error_to_stderr(stopped.value)
    _review(contract, plan, enforce=False)
    _review(contract, plan, after_build=True)
    said = capsys.readouterr()
    assert "has no column NOTE yet" in said.out and "has no column NOTE yet" in said.err
    for text in (said.out, said.err):
        assert secret not in text and "\x1b" not in text
        assert not any(row.strip().startswith("forged:") for row in text.splitlines())


def test_a_large_model_is_checked_in_the_time_of_its_missing_columns() -> None:
    """The metrics are read once for each column that is missing, not for every column."""
    from unittest import mock

    from fluid_build.iac.providers import snowflake_new_columns as module

    names = [f"C{number}" for number in range(30)]
    contract = _contract((*_COLUMNS, *names))
    semantics = contract["exposes"][0]["semantics"]
    semantics["measures"] += [{"name": f"m_{n}", "agg": "count", "expr": n} for n in names]
    plan = _plan(_contract(), contract, live=(*_COLUMNS, *names[1:]))
    with mock.patch.object(module, "_metric_places", wraps=module._metric_places) as places:
        (line,) = _lines(contract, plan)
    assert "no column C0 yet, read by exposes[sites] semantics.measures[1]" in line
    assert places.call_count == 1


# ── the cost, and the plan it rests on ───────────────────────────────────


def test_only_the_snowflake_plugin_has_the_check() -> None:
    for name in ("aws", "gcp", "databricks"):
        assert not hasattr(get_iac_plugin(name), "plan_unbuilt_columns"), name


def test_a_plan_with_no_new_reader_reads_neither_module() -> None:
    code = (
        "import sys; from fluid_build.iac import get_iac_plugin; "
        "from fluid_build.cli import _apply_opentofu_engine; "
        "plan = {'resource_changes': [{'type': 'snowflake_table', 'address': 'snowflake_table.t', "
        "'change': {'actions': ['create'], 'after': {}}}]}; "
        "assert get_iac_plugin('snowflake').plan_unbuilt_columns(plan, {}) == ([], []); "
        "print([m for m in sys.modules if m.endswith('_new_columns')])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.stdout.strip() == "[]", done.stderr


@pytest.mark.skipif(shutil.which("tofu") is None, reason="needs the tofu binary")
def test_the_plan_shows_the_columns_the_table_has(tmp_path) -> None:
    """What the check rests on, with the real ``tofu`` and its built-in resource: a planned
    attribute in ``ignore_changes`` is the one in the state, unless the plan replaces the
    resource. ``test_snowflake_new_column_readers_live.py`` shows it for ``snowflake_table``."""

    def write(columns: List[str], made: str) -> None:
        body = {
            "input": {"column": columns},
            "triggers_replace": made,
            "lifecycle": {"ignore_changes": ["input"]},
        }
        module = {"resource": {"terraform_data": {"table": body}}}
        (tmp_path / "main.tf.json").write_text(json.dumps(module), encoding="utf-8")

    def tofu(*command: str) -> str:
        return subprocess.run(
            ["tofu", *command], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout

    def planned() -> Any:
        tofu("plan", "-input=false", "-out=saved")
        (change,) = json.loads(tofu("show", "-json", "saved"))["resource_changes"]
        return change["change"]["actions"], change["change"]["after"]["input"]["column"]

    write(["STATUS"], "first")
    tofu("init", "-input=false")
    tofu("apply", "-input=false", "-auto-approve")
    write(["STATUS", "NOTE"], "first")
    assert planned() == (["no-op"], ["STATUS"])
    write(["STATUS", "NOTE"], "second")
    assert planned() == (["delete", "create"], ["STATUS", "NOTE"])


@pytest.mark.parametrize("enforce", [True, False], ids=["fluid apply", "fluid plan --tofu"])
def test_one_cause_gives_one_stop(apply, capsys, monkeypatch, enforce) -> None:
    """Semantics that no longer fit a view, which reads the new column too: the stop for the view
    the plan would drop says it, and this one has no view to judge."""
    contract = _contract(_WITH_NOTE, dimensions=("NOTE", "NOWHERE"))
    plan = _plan(_contract(), contract)
    assert _lines(contract, plan) == []
    if enforce:
        with pytest.raises(CLIError) as stopped:
            apply(contract, plan)
        assert stopped.value.event == "unsupported_binding"
        assert "nowhere" in stopped.value.context["error"]
        assert apply.calls["apply"] == 0
        return
    eng = argparse.Namespace(
        plugin=get_iac_plugin("snowflake"),
        contract=contract,
        workdir="",
        env={},
        module="{}",
        provider="snowflake",
        target=argparse.Namespace(place=None),
    )
    changes = engine.runner.saved_plan_changes(plan)
    removals = engine.runner.saved_plan_removals(plan)
    engine._review_plan(
        eng, argparse.Namespace(), _LOG, changes, removals, enforce=False, shown=plan
    )
    out = _said(capsys.readouterr().out)
    assert out.count("the apply will stop") == 1 and "`fluid apply` will stop" not in out


def test_both_stops_on_one_plan_are_each_said(apply, capsys, monkeypatch) -> None:
    """One table's view would be dropped, and another's reads a column it does not have. The
    preview says both. The apply stops for the view that would go, and for the column once the
    first contract is mended."""
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    before = _with_beds(_contract(), _COLUMNS)
    after = _with_beds(_contract(dimensions=("NOWHERE",)), _WITH_NOTE)
    plan = _plan(before, after)
    eng = argparse.Namespace(
        plugin=get_iac_plugin("snowflake"),
        contract=after,
        workdir="",
        env={},
        module="{}",
        provider="snowflake",
        target=argparse.Namespace(place=None),
    )
    changes = engine.runner.saved_plan_changes(plan)
    removals = engine.runner.saved_plan_removals(plan)
    engine._review_plan(
        eng, argparse.Namespace(), _LOG, changes, removals, enforce=False, shown=plan
    )
    out = _said(capsys.readouterr().out)
    assert "note: the apply will stop" in out and "nowhere" in out
    assert "`fluid apply` will stop" in out
    assert "table GARDEN_DB.GROUNDS.BEDS has no column NOTE yet" in out

    with pytest.raises(CLIError) as stopped:
        apply(after, plan)
    assert stopped.value.event == "unsupported_binding"
    assert "nowhere" in stopped.value.context["error"]

    mended = _with_beds(_contract(), _WITH_NOTE)
    with pytest.raises(CLIError) as stopped:
        apply(mended, _plan(before, mended))
    assert stopped.value.event == new_columns.EVENT
    assert "GARDEN_DB.GROUNDS.BEDS has no column NOTE yet" in stopped.value.context["error"]
    assert apply.calls["apply"] == 0


def test_two_exposes_with_semantics_on_one_table_give_no_view_to_judge(apply) -> None:
    contract = _contract(_WITH_NOTE, dimensions=("NOTE",))
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "plots"
    contract["exposes"].append(second)
    plan = _plan(_contract(), contract)
    assert _lines(contract, plan) == []
    with pytest.raises(CLIError) as stopped:  # the old view would go
        apply(contract, plan)
    assert stopped.value.event == "unsupported_binding"


def test_a_value_the_contract_holds_as_a_credential_is_masked_in_every_line(apply, capsys) -> None:
    """Nothing registers it: the lines and the table names are masked with the contract's own."""
    held = "Kp4-bench-gate-71Zq"  # pragma: allowlist secret
    contract = _contract(_WITH_NOTE, rules=("SITE_ID", "NOTE"))
    contract["metadata"] = {"password": held}
    expose = contract["exposes"][0]
    expose["contract"]["dq"]["rules"][1]["id"] = f"note_{held}"
    plan = _plan(_contract(), contract)
    (line,) = _lines(contract, plan)
    assert "has no column NOTE yet, read by quality rule" in line and held not in line
    with pytest.raises(CLIError) as stopped:
        apply(contract, plan)
    assert held not in stopped.value.context["error"]
    _review(contract, plan, enforce=False)
    assert held not in capsys.readouterr().out


def test_a_protected_table_s_name_is_masked_with_the_contract_s_credentials(apply, capsys) -> None:
    held = "garden_db"  # pragma: allowlist secret
    contract = _governed(_WITH_NOTE)
    contract["metadata"] = {"password": held}
    plan = _made_again(_plan(_governed(_COLUMNS), contract), lost=("filter",))
    lines, protected = get_iac_plugin("snowflake").plan_unbuilt_columns(plan, contract)
    assert lines and protected
    assert not any(held.upper() in text for text in [*lines, *protected])
    assert apply(contract, plan) == 1
    assert "back on GARDEN_DB" not in _said(capsys.readouterr().out)
