# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake plan that takes a row access or masking policy off a table stops the apply.

The plans here are ``tofu show -json`` documents of the shape the snowflakedb/snowflake
provider gives: a table carries its row access policy in ``row_access_policy`` (a list of
``policy_name`` and ``on``), and a column mask the contract declares is a
``snowflake_table_column_masking_policy_application`` of its own. The shapes were read from
live plans: a policy attached outside the contract, with state kept and with state adopted
afresh, and a mask and a row filter the contract declared and then dropped.
"""

from __future__ import annotations

import argparse
import logging
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _apply_policy_removal as removal
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.providers.snowflake_policy_removal import name_parts, plan_policy_removals

pytestmark = pytest.mark.unit

TABLE = '"LIBRARY"."LENDING"."LOANS"'
HAND = '"LIBRARY"."LENDING"."HAND_FILTER"'
OURS = '"LIBRARY"."LENDING"."FLUID_RF_LOANS_E3C62804"'
NEWER = '"LIBRARY"."LENDING"."FLUID_RF_LOANS_0A1B2C3D"'
MASK = "LIBRARY.LENDING.FLUID_MASK_LOANS_LABEL_AF10B6C7"


def _table(
    before: Optional[List[Dict[str, Any]]],
    after: Optional[List[Dict[str, Any]]],
    *,
    actions: Any = ("update",),
    unknown: Optional[Dict[str, Any]] = None,
    name: str = TABLE,
) -> Dict[str, Any]:
    attrs = {"name": "LOANS", "database": "LIBRARY", "schema": "LENDING"}
    after_body = None if after is None else {**attrs, "row_access_policy": after}
    return {
        "address": "snowflake_table.loans",
        "mode": "managed",
        "type": "snowflake_table",
        "name": "loans",
        "change": {
            "actions": list(actions),
            "before": (
                None
                if before is None
                else {**attrs, "fully_qualified_name": name, "row_access_policy": before}
            ),
            "after": after_body,
            "after_unknown": unknown or {},
        },
    }


def _attached(policy: str, *on: str) -> List[Dict[str, Any]]:
    return [{"policy_name": policy, "on": list(on or ("BRANCH",))}]


def _mask(
    actions: Any, *, column: str = "LABEL", address: str = "loans_mask_LABEL"
) -> Dict[str, Any]:
    body = {"table": TABLE, "column": column, "masking_policy": MASK}
    return {
        "address": f"snowflake_table_column_masking_policy_application.{address}",
        "mode": "managed",
        "type": "snowflake_table_column_masking_policy_application",
        "change": {
            "actions": list(actions),
            "before": None if list(actions) == ["create"] else body,
            "after": None if list(actions) == ["delete"] else body,
            "after_unknown": {},
        },
    }


def _plan(
    *changes: Dict[str, Any],
    prior: Optional[List[Dict[str, Any]]] = None,
    planned: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """A saved plan: ``prior`` the module's resources in the prior state, ``planned`` in the
    planned values."""
    plan: Dict[str, Any] = {"format_version": "1.2", "resource_changes": list(changes)}
    if prior is not None:
        plan["prior_state"] = {"values": {"root_module": {"resources": prior}}}
    if planned is not None:
        plan["planned_values"] = {"root_module": {"resources": planned}}
    return plan


def _ours(name: str = OURS) -> Dict[str, Any]:
    """The module's own row access policy resource, as the prior state or planned values hold
    it."""
    return {
        "address": "snowflake_row_access_policy.loans",
        "mode": "managed",
        "type": "snowflake_row_access_policy",
        "values": {"fully_qualified_name": name},
    }


def _made(name: str) -> Dict[str, Any]:
    """The module's new row access policy, as planned: its parts known, its fully qualified
    name not yet."""
    return {
        "address": "snowflake_row_access_policy.loans_new",
        "mode": "managed",
        "type": "snowflake_row_access_policy",
        "values": {"database": "LIBRARY", "schema": "LENDING", "name": name},
    }


def _policy_created() -> Dict[str, Any]:
    return {
        "address": "snowflake_row_access_policy.loans_new",
        "mode": "managed",
        "type": "snowflake_row_access_policy",
        "change": {
            "actions": ["create"],
            "before": None,
            "after": {"name": "FLUID_RF_LOANS_0A1B2C3D"},
            "after_unknown": {"fully_qualified_name": True},
        },
    }


DECLARE_IT = (
    ": it is set outside forge. Declare its row filter in the contract "
    "(policy.authz.rowFilters) to keep it, or pass --allow-policy-removal to take it off"
)
NO_LONGER = (
    ": it is no longer declared by the contract. Pass --allow-policy-removal if that is intended"
)


# ── what the Snowflake plugin reports ────────────────────────────────────


def test_a_row_access_policy_attached_outside_the_contract_comes_off() -> None:
    (line,) = plan_policy_removals(_plan(_table(_attached(HAND, "ID"), [])), {})
    assert line == (
        "row access policy LIBRARY.LENDING.HAND_FILTER comes off table LIBRARY.LENDING.LOANS"
        + DECLARE_IT
    )


def test_one_the_contract_declared_and_dropped_comes_off_too() -> None:
    plan = _plan(_table(_attached(OURS), []), prior=[_ours()])
    (line,) = plan_policy_removals(plan, {})
    assert line == (
        "row access policy LIBRARY.LENDING.FLUID_RF_LOANS_E3C62804 comes off table "
        "LIBRARY.LENDING.LOANS" + NO_LONGER
    )


def test_a_policy_set_outside_the_contract_replaced_by_the_declared_one_is_reported() -> None:
    plan = _plan(_table(_attached(HAND), None, unknown={"row_access_policy": True}))
    (line,) = plan_policy_removals(plan, {})
    assert line == (
        "row access policy LIBRARY.LENDING.HAND_FILTER on table LIBRARY.LENDING.LOANS gives "
        "way to the one the contract declares: it is set outside forge. Pass "
        "--allow-policy-removal to put the contract's in its place"
    )


def test_the_module_own_policy_replaced_by_one_the_module_does_not_plan_is_reported() -> None:
    plan = _plan(_table(_attached(OURS), _attached(NEWER)), prior=[_ours()], planned=[])
    (line,) = plan_policy_removals(plan, {})
    assert "gives way to the one the contract declares" in line and line.endswith(NO_LONGER[2:])


def test_a_policy_named_like_the_module_but_not_in_its_state_is_not_its_own() -> None:
    """Told apart by the module's own resources, never by a name pattern: with the state lost,
    a policy of the module's naming that the state does not hold counts as set outside."""
    plan = _plan(
        _table(_attached(OURS), None, unknown={"row_access_policy": True}),
        _policy_created(),
        planned=[_made("FLUID_RF_LOANS_0A1B2C3D")],
    )
    (line,) = plan_policy_removals(plan, {})
    assert "FLUID_RF_LOANS_E3C62804 on table" in line


def test_the_module_moving_its_own_policy_to_a_new_name_is_not_reported() -> None:
    unknown = _plan(
        _table(_attached(OURS), None, unknown={"row_access_policy": True}),
        _policy_created(),
        prior=[_ours()],
        planned=[_made("FLUID_RF_LOANS_0A1B2C3D")],
    )
    known = _plan(
        _table(_attached(OURS), _attached(NEWER)), prior=[_ours()], planned=[_ours(NEWER)]
    )
    assert plan_policy_removals(unknown, {}) == []
    assert plan_policy_removals(known, {}) == []


@pytest.mark.parametrize(
    "change",
    [
        _table(_attached(HAND), _attached(HAND)),
        _table(
            _attached(HAND, "ID"), _attached('"LIBRARY"."LENDING"."HAND_FILTER"', "ID", "BRANCH")
        ),
        _table([], []),
        _table(None, [], actions=("create",)),
        _table(_attached(HAND), None, actions=("delete",)),
    ],
    ids=["kept", "kept on other columns", "none held", "a new table", "the table goes"],
)
def test_what_is_not_a_removal(change: Dict[str, Any]) -> None:
    assert plan_policy_removals(_plan(change), {}) == []


def test_a_table_the_plan_replaces_loses_its_policy_and_says_so() -> None:
    plan = _plan(_table(_attached(HAND), [], actions=("delete", "create")))
    assert len(plan_policy_removals(plan, {})) == 1


def test_a_policy_name_quoted_as_written_is_shown_as_snowflake_resolves_it() -> None:
    plan = _plan(_table(_attached('"LIBRARY"."LENDING"."hand filter"'), []))
    (line,) = plan_policy_removals(plan, {})
    assert 'row access policy LIBRARY.LENDING."hand filter" comes off' in line


def test_names_are_spelled_never_printed_raw() -> None:
    plan = _plan(
        _table(
            _attached('"LIBRARY"."LENDING"."HAND\x1b[2J\u202e"'),
            [],
            name='"LIBRARY"."LENDING"."LO\nANS"',
        )
    )
    (line,) = plan_policy_removals(plan, {})
    assert "\x1b" not in line and "\u202e" not in line and "\n" not in line
    assert "\\x1b" in line and "\\u202e" in line


def test_a_declared_column_mask_the_plan_destroys_is_reported() -> None:
    (line,) = plan_policy_removals(_plan(_mask(["delete"])), {})
    assert line == (
        "masking policy LIBRARY.LENDING.FLUID_MASK_LOANS_LABEL_AF10B6C7 comes off column "
        "LABEL of table LIBRARY.LENDING.LOANS" + NO_LONGER
    )


def test_a_mask_replaced_with_its_table_made_again_is_not_reported() -> None:
    """A replaced application whose table name is known only once applied: the same table
    resource, made again."""
    change = _mask(["delete", "create"])
    change["change"]["after"] = {"column": "LABEL", "masking_policy": MASK}
    change["change"]["after_unknown"] = {"table": True}
    assert plan_policy_removals(_plan(change), {}) == []


def test_a_mask_that_moves_to_another_column_is_reported_for_the_one_it_leaves() -> None:
    (line,) = plan_policy_removals(
        _plan(_mask(["delete"]), _mask(["create"], column="MEMBER_EMAIL", address="email")), {}
    )
    assert "comes off column LABEL of table" in line


@pytest.mark.parametrize(
    "changes",
    [
        [_mask(["create", "delete"])],
        [_mask(["delete"]), _mask(["create"], address="renamed")],
        [_mask(["delete"]), _table(_attached(HAND), None, actions=("delete",))],
    ],
    ids=["replaced in place", "moved to another address", "its table goes"],
)
def test_a_mask_that_stays_or_goes_with_its_table_is_not_reported(
    changes: List[Dict[str, Any]],
) -> None:
    assert plan_policy_removals(_plan(*changes), {}) == []


def test_the_live_case_of_a_declared_filter_and_mask_dropped_reports_both() -> None:
    plan = _plan(_table(_attached(OURS), []), _mask(["delete"]), prior=[_ours()])
    assert len(plan_policy_removals(plan, {})) == 2


def test_names_are_read_as_snowflake_reads_them() -> None:
    assert name_parts('"A"."b""c".t') == ("A", 'b"c', "T")
    assert name_parts("a.b") == ("A", "B")
    for broken in ('"open', "a..b", '"x"y', "", None, 7):
        assert name_parts(broken) is None


def test_only_the_snowflake_plugin_has_the_check() -> None:
    """Other plugins plan as before: none of them has the capability."""
    for name in ("aws", "gcp", "databricks", "kafka", "local"):
        try:
            plugin = get_iac_plugin(name)
        except Exception:  # noqa: BLE001 - a plugin this build does not ship
            continue
        assert not hasattr(plugin, "plan_policy_removals"), name
    assert callable(get_iac_plugin("snowflake").plan_policy_removals)


# ── through the plan review ──────────────────────────────────────────────


def _said(capsys: pytest.CaptureFixture) -> str:
    """What the run printed, its wrapping undone."""
    return " ".join(capsys.readouterr().out.split())


class _Eng:
    def __init__(self, plugin: Any, contract: Optional[Dict[str, Any]] = None) -> None:
        self.plugin, self.contract, self.workdir, self.env = plugin, contract or {}, "", {}


@pytest.fixture
def review(monkeypatch: pytest.MonkeyPatch):
    """``_review_plan`` itself on a saved plan, with what it reads from a workdir stubbed out:
    ``fluid apply`` of ``plan``, the lines the stop read."""
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_planned_destroys", lambda *a, **k: [])

    def run(
        plan: Dict[str, Any], *, allow: bool = False, allow_data_loss: bool = False
    ) -> List[str]:
        eng = argparse.Namespace(
            plugin=get_iac_plugin("snowflake"),
            contract={},
            workdir="",
            env={},
            module="{}",
            provider="snowflake",
            target=argparse.Namespace(place=None),
        )
        args = argparse.Namespace(allow_policy_removal=allow, allow_data_loss=allow_data_loss)
        changes = runner.saved_plan_changes(plan)
        removals = runner.saved_plan_removals(plan)
        engine._review_plan(eng, args, logging.getLogger("t"), changes, removals, shown=plan)
        return removal.policy_removals(eng, changes, plan)

    return run


def test_the_apply_stops_without_the_flag(review, capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(CLIError) as stopped:
        review(_plan(_table(_attached(HAND, "ID"), [])))
    assert stopped.value.event == "opentofu_policy_removal_gate"
    error = str(stopped.value.context["error"])
    assert "--allow-policy-removal" in error and "policy.authz.rowFilters" in error
    assert "HAND_FILTER comes off table LIBRARY.LENDING.LOANS" in _said(capsys)


def test_the_flag_lets_it_through_and_says_what_comes_off(
    review, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert len(review(_plan(_table(_attached(HAND, "ID"), [])), allow=True)) == 1
    assert "--allow-policy-removal: the apply takes these policies off" in _said(capsys)
    assert "--allow-policy-removal: the apply takes 1 row access" in caplog.text


def test_allow_data_loss_alone_does_not_let_it_through(review) -> None:
    with pytest.raises(CLIError) as stopped:
        review(_plan(_table(_attached(HAND, "ID"), [])), allow_data_loss=True)
    assert stopped.value.event == "opentofu_policy_removal_gate"


def _replaced() -> Dict[str, Any]:
    """A plan that replaces the table, which the data-loss gate holds, and takes a policy set
    outside forge off it, which the stop holds."""
    return _plan(_table(_attached(HAND), [], actions=("delete", "create")))


def test_a_plan_both_stops_hold_raises_one_error_saying_both(
    review, capsys: pytest.CaptureFixture
) -> None:
    with pytest.raises(CLIError) as stopped:
        review(_replaced())
    assert stopped.value.event == "opentofu_data_loss_gate"
    error = " ".join(str(stopped.value.context["error"]).split())
    assert "plan destroys 1 resource(s)" in error and "--allow-data-loss" in error
    assert "The apply also stops for the policies it takes off" in error
    assert "HAND_FILTER comes off table LIBRARY.LENDING.LOANS" in error
    assert "HAND_FILTER comes off table" in _said(capsys)


def test_allow_data_loss_with_the_stop_holding_audits_no_override(
    review, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """The stop is raised before the data-loss gate says, and logs, an override for an apply
    that does not happen."""
    with caplog.at_level(logging.WARNING), pytest.raises(CLIError) as stopped:
        review(_replaced(), allow_data_loss=True)
    assert stopped.value.event == "opentofu_policy_removal_gate"
    assert "will be DESTROYED" not in _said(capsys)
    assert "bypassing the data-loss gate" not in caplog.text


def test_the_flag_with_the_data_loss_gate_refusing_says_nothing_is_taken_off(
    review, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING), pytest.raises(CLIError) as stopped:
        review(_replaced(), allow=True)
    assert stopped.value.event == "opentofu_data_loss_gate"
    assert "the apply takes these policies off" not in _said(capsys)
    assert "--allow-policy-removal" not in caplog.text


def test_both_flags_let_it_through(review, capsys: pytest.CaptureFixture) -> None:
    assert len(review(_replaced(), allow=True, allow_data_loss=True)) == 1
    out = _said(capsys)
    assert "will be DESTROYED" in out and "the apply takes these policies off" in out


def test_the_apply_after_a_build_refused_by_the_data_loss_gate_names_the_policies_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = CLIError(1, "opentofu_data_loss_gate", {"error": "plan destroys 1 resource(s)"})
    stop = CLIError(1, removal.EVENT, {"error": "x"})
    stop.policy_lines = ["row access policy P comes off table T" + DECLARE_IT]
    both = removal.with_data_loss(refused, stop)

    def stopped(*_a: Any, **_k: Any) -> int:
        raise both

    monkeypatch.setattr(engine, "apply_via_opentofu", stopped)
    with pytest.raises(CLIError) as raised:
        engine.apply_again_after_build(
            argparse.Namespace(allow_data_loss=False), logging.getLogger("t"), {}, str
        )
    assert raised.value.event == "apply_governance_after_build_refused"
    error = str(raised.value.context["error"])
    assert "The apply after the build also stops for the policies it takes off" in error
    assert "row access policy P comes off table T" in error


def test_a_plan_that_changes_nothing_is_not_read() -> None:
    plugin = get_iac_plugin("snowflake")
    assert removal.policy_removals(_Eng(plugin), {"add": 0, "change": 0, "remove": 0}, None) == []


def test_an_unreadable_plan_stops_the_apply() -> None:
    (line,) = removal.policy_removals(
        _Eng(get_iac_plugin("snowflake")), {"add": 0, "change": 1, "remove": 0}, None
    )
    assert "could not be read back" in line


def test_a_plugin_without_the_check_plans_as_before() -> None:
    assert removal.policy_removals(_Eng(object()), {"add": 1, "change": 1, "remove": 1}, None) == []


def test_fluid_plan_says_ahead_and_stops_nothing(capsys: pytest.CaptureFixture) -> None:
    args = argparse.Namespace()
    assert (
        removal.stop_for_policy_removal(
            args, logging.getLogger("t"), ["row access policy X comes off table T"], enforce=False
        )
        is None
    )
    assert "`fluid apply` will stop unless given --allow-policy-removal" in _said(capsys)


@pytest.mark.parametrize("allowed", [False, True], ids=["run without the flag", "with it"])
def test_the_apply_after_a_build_stops_with_its_own_event_and_says_the_build_ran(
    allowed: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The second apply after a build keeps the stop's event and says the build ran and the
    apply after it stopped. Neither --allow-policy-removal nor --allow-data-loss reaches it: a
    build can attach a policy the contract does not declare, which the flag given for the plan
    before the build does not cover."""
    seen: List[argparse.Namespace] = []
    what = "row access policy LIBRARY.LENDING.HAND_FILTER comes off table LIBRARY.LENDING.LOANS"
    plan = _plan(_table(_attached(HAND, "ID"), []))
    (line,) = plan_policy_removals(plan, {})
    assert line == what + DECLARE_IT and line.without_fix == what + ": it is set outside forge"

    def stopped(again: argparse.Namespace, *_a: Any, **_k: Any) -> int:
        seen.append(again)
        stop = removal.stop_for_policy_removal(again, logging.getLogger("t"), [line])
        assert stop is not None
        raise stop

    monkeypatch.setattr(engine, "apply_via_opentofu", stopped)
    args = argparse.Namespace(allow_data_loss=True, allow_policy_removal=allowed)
    with pytest.raises(CLIError) as raised:
        engine.apply_again_after_build(args, logging.getLogger("t"), {}, str)

    assert seen[0].allow_data_loss is False and seen[0].allow_policy_removal is False
    assert args.allow_policy_removal is allowed  # the run's own arguments are left as they were
    assert raised.value.event == removal.EVENT
    error = str(raised.value.context["error"])
    assert error == (
        "the build ran, and the apply after it stopped before tofu apply: row access policy "
        "LIBRARY.LENDING.HAND_FILTER comes off table LIBRARY.LENDING.LOANS: it is set outside "
        "forge. This run's --allow-policy-removal covers only the apply before the build. These "
        "policies are on the table after the build. To keep one, declare its rule in the "
        "contract. To drop one, take it out of the build first, then run fluid apply with "
        "--allow-policy-removal. Until an apply after the build runs, what the build took off "
        "the table (its grants, masks and tags) stays off."
    )
    assert "to take it off" not in error and "policy.authz.rowFilters" not in error


def test_a_forgotten_mask_application_puts_no_mask_on_a_replaced_table() -> None:
    """A ``removed`` block with ``destroy = false`` forgets an old address and applies nothing:
    the replaced table's mask on that column is still reported."""
    table = _table([], [], actions=("delete", "create"))
    table["change"]["before"]["column"] = [
        {"name": "LABEL", "masking_policy": [{"policy_name": '"LIBRARY"."LENDING"."SHELF_MASK"'}]}
    ]
    forgotten = _mask(["forget"])
    forgotten["change"]["after"] = None
    (line,) = plan_policy_removals(_plan(table, forgotten), {})
    assert "SHELF_MASK comes off column LABEL" in line


def test_a_hand_mask_on_a_table_the_plan_replaces_is_reported() -> None:
    """The old table goes with what was set on it; a mask on its column set outside the
    contract is reported, one the contract declares (its application made again) is not."""
    table = _table(
        _attached(OURS), None, actions=("delete", "create"), unknown={"row_access_policy": True}
    )
    table["change"]["before"]["column"] = [
        {"name": "LABEL", "masking_policy": [{"policy_name": MASK, "using": ["LABEL"]}]},
        {
            "name": "MEMBER_EMAIL",
            "masking_policy": [{"policy_name": '"LIBRARY"."LENDING"."SHELF_MASK"'}],
        },
        {"name": "FEE", "masking_policy": []},
    ]
    again = _mask(["delete", "create"])
    again["change"]["after"] = {"column": "LABEL", "masking_policy": MASK}
    again["change"]["after_unknown"] = {"table": True}
    plan = _plan(table, again, _policy_created(), prior=[_ours()], planned=[_made("X")])
    (line,) = plan_policy_removals(plan, {})
    assert line == (
        "masking policy LIBRARY.LENDING.SHELF_MASK comes off column MEMBER_EMAIL of table "
        "LIBRARY.LENDING.LOANS: it is set outside forge. Declare its column restriction in the "
        "contract (policy.authz.columnRestrictions) to keep it, or pass --allow-policy-removal "
        "to take it off"
    )


def test_a_policy_entry_unknown_as_a_whole_counts_as_the_module_own() -> None:
    """``after_unknown`` marks the block element by element (``[true]``, ``after`` ``[null]``)."""
    change = _table(_attached(OURS), [None], unknown={"row_access_policy": [True]})
    plan = _plan(change, _policy_created(), prior=[_ours()], planned=[_made("X")])
    assert plan_policy_removals(plan, {}) == []


def test_a_mask_application_updated_with_its_table_unknown_stays_on_the_column() -> None:
    change = _mask(["update"])
    change["change"]["after"] = {"column": "LABEL", "masking_policy": MASK}
    change["change"]["after_unknown"] = {"table": True}
    assert plan_policy_removals(_plan(change), {}) == []


def test_the_flag_is_off_unless_given_and_ship_passes_it_to_apply_only(tmp_path: Any) -> None:
    from fluid_build.cli import _ship_stages as st
    from fluid_build.cli import build_parser

    parser = build_parser()
    flag = removal.FLAG
    assert parser.parse_args(["apply", "c.fluid.yaml"]).allow_policy_removal is False
    assert parser.parse_args(["apply", "c.fluid.yaml", flag]).allow_policy_removal is True
    ws = st.Workspace(tmp_path)
    on = st.resolve_options(parser.parse_args(["ship", "c.fluid.yaml", flag]), "c.fluid.yaml", {})
    off = st.resolve_options(
        parser.parse_args(["ship", "c.fluid.yaml"]),
        "c.fluid.yaml",
        {"ALLOW_POLICY_REMOVAL": "true", "FLUID_ALLOW_POLICY_REMOVAL": "1"},
    )
    assert flag in (st.build_stage(7, on, ws).argv or [])
    assert flag not in (st.build_stage(6, on, ws).argv or [])
    assert flag not in (st.build_stage(7, off, ws).argv or [])


@pytest.mark.parametrize("enforce", [True, False], ids=["fluid apply", "fluid plan --tofu"])
def test_the_plan_review_itself_runs_the_stop(
    enforce: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """``_review_plan``, which every path that applies a saved plan goes through (an apply of a
    contract or a plan.json, of a saved ``fluid plan --tofu`` plan, and the apply after a
    build), stops; ``fluid plan --tofu`` (``enforce=False``) only says so."""
    monkeypatch.setattr(engine, "_report_suppressed_drift", lambda *a, **k: None)
    plan = _plan(_table(_attached(HAND, "ID"), []))
    eng = argparse.Namespace(
        plugin=get_iac_plugin("snowflake"),
        contract={},
        workdir="",
        env={},
        module="{}",
        provider="snowflake",
        target=argparse.Namespace(place=None),
    )
    args = argparse.Namespace(allow_policy_removal=False, allow_data_loss=False)
    changes = runner.saved_plan_changes(plan)
    review = lambda: engine._review_plan(  # noqa: E731
        eng, args, logging.getLogger("t"), changes, [], enforce=enforce, shown=plan
    )
    if enforce:
        with pytest.raises(CLIError) as stopped:
            review()
        assert stopped.value.event == "opentofu_policy_removal_gate"
    else:
        review()
        assert "will stop unless given --allow-policy-removal" in _said(capsys)


def test_a_mask_goes_with_an_iceberg_table_the_plan_destroys() -> None:
    """A destroyed table or view takes its policies with it, whatever its prior state lists:
    the data-loss gate holds that plan."""
    iceberg = {
        "address": "snowflake_iceberg_table.loans",
        "mode": "managed",
        "type": "snowflake_iceberg_table",
        "change": {"actions": ["delete"], "before": {"fully_qualified_name": TABLE}, "after": None},
    }
    assert plan_policy_removals(_plan(iceberg, _mask(["delete"])), {}) == []


def test_a_mask_the_contract_drops_on_a_table_the_plan_replaces_is_one_line() -> None:
    """The replaced table's column lists the mask the module's application put there: the
    application's line is the one, with its case, never a second line calling it set outside."""
    table = _table([], [], actions=("delete", "create"))
    table["change"]["before"]["column"] = [
        {"name": "LABEL", "masking_policy": [{"policy_name": MASK, "using": ["LABEL"]}]}
    ]
    (line,) = plan_policy_removals(_plan(table, _mask(["delete"])), {})
    assert line.endswith(NO_LONGER[2:])


def test_an_application_made_again_on_a_renamed_table_stays() -> None:
    """A replaced application is the contract's own restriction moved, whatever table name it
    reads now."""
    change = _mask(["delete", "create"])
    change["change"]["after"] = {
        "table": '"LIBRARY"."LENDING"."LOANS_2026"',
        "column": "LABEL",
        "masking_policy": MASK,
    }
    assert plan_policy_removals(_plan(change), {}) == []


def test_a_mask_the_data_loss_gate_does_not_count_is_still_stopped(
    review, capsys: pytest.CaptureFixture
) -> None:
    """The destroyed mask application is listed as access only, which the data-loss gate does
    not count, and the stop holds it."""
    with pytest.raises(CLIError) as stopped:
        review(_plan(_mask(["delete"])))
    assert stopped.value.event == "opentofu_policy_removal_gate"
    out = _said(capsys)
    assert (
        "1 access grant(s), policy tag(s) or tag assignment(s) removed (access or metadata "
        "only, no data lost; the data-loss gate does not count them): "
        "snowflake_table_column_masking_policy_application.loans_mask_LABEL"
    ) in out
    assert "not gated" not in out
    assert "comes off column LABEL of table LIBRARY.LENDING.LOANS" in out


def test_a_dry_run_with_the_flag_says_what_a_run_takes_off_and_logs_nothing(
    capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    args = argparse.Namespace(allow_policy_removal=True, dry_run=True)
    with caplog.at_level(logging.WARNING):
        removal.announce(args, logging.getLogger("t"), ["row access policy P comes off table T"])
    out = _said(capsys)
    assert "--allow-policy-removal: a run without --dry-run takes these policies off" in out
    assert "the apply takes these policies off" not in out
    assert caplog.text == ""
