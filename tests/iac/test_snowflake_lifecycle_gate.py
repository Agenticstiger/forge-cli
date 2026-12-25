# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The data-loss gate on a Snowflake storage lifecycle policy: what a saved plan starts deleting.

A first attachment deletes rows minutes after the apply, and is a ``+``. A policy put back after
a build recreated the table (the refresh finds it gone and the table created later: a
``resource_drift`` delete of the same attachment and an update of the table's ``created_on``, then
a create with the same table, policy and columns) deletes nothing new. One that is gone from a
table nobody made again was detached by hand, and counts as a first attachment. Fewer
days, another column or another policy delete more; more days and a removal delete nothing. The
plan shapes are the ones OpenTofu printed for provider 2.25.0 against a live account.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac.providers import snowflake_lifecycle
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_ATTACHMENT = "snowflake_table_storage_lifecycle_policy_attachment.shelf_loans_expiry"
_POLICY = "snowflake_storage_lifecycle_policy.shelf_loans_expiry"
_TABLE = '"SHELF_DB"."LENDING"."LOANS"'
_POLICY_NAME = '"SHELF_DB"."LENDING"."FLUID_EXPIRY_LOANS_RETURNED_ON_8FB94975"'


def _attached(**changed: Any) -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "table_name": _TABLE,
        "table_type": "TABLE",
        "storage_lifecycle_policy_name": _POLICY_NAME,
        "on": ["RETURNED_ON"],
    }
    state.update(changed)
    return state


def _policy(days: int = 30, now: str = "CURRENT_DATE") -> Dict[str, Any]:
    return {
        "name": "FLUID_EXPIRY_LOANS_RETURNED_ON_8FB94975",
        "body": f"AGE < DATEADD(day, -{days}, {now}())",
    }


def _change(
    address: str,
    actions: List[str],
    before: Optional[Dict[str, Any]] = None,
    after: Optional[Dict[str, Any]] = None,
    unknown: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    kind = address.split(".")[0]
    # As OpenTofu prints it: a known list is ``[false]`` in after_unknown, never left out.
    known = {"on": [False]} if kind == _ATTACHMENT.split(".")[0] and after is not None else {}
    return {
        "address": address,
        "type": kind,
        "change": {
            "actions": actions,
            "before": before,
            "after": after,
            "after_unknown": {**known, **(unknown or {})},
        },
    }


def _plan(changes: List[Dict[str, Any]], drift: List[Dict[str, Any]] = ()) -> Dict[str, Any]:
    return {"resource_changes": changes, "resource_drift": list(drift)}


_CREATED = "2026-12-21T23:25:51.069-08:00"
_LATER = "2026-12-22T09:00:00.5+01:00"


def _table_drift(before: Any = _CREATED, after: Any = _LATER) -> Dict[str, Any]:
    """The refresh of the table, which drifts for its rows too, with its two ``created_on``."""
    sides = [
        {"name": "LOANS", "show_output": [{"created_on": created, "rows": rows}]}
        for rows, created in enumerate((before, after))
    ]
    return _change("snowflake_table.shelf_loans", ["update"], *sides)


_GONE = _change(_ATTACHMENT, ["delete"], _attached(id="x"), None)


def _back() -> Dict[str, Any]:
    return _change(_ATTACHMENT, ["create"], None, _attached(), {"id": True})


def _lines(plan: Dict[str, Any]) -> List[str]:
    return SnowflakeIacPlugin().plan_data_changes(plan)


# ---------------------------------------------------------------------------- attachments


def test_a_first_attachment_is_a_loss():
    (line,) = _lines(_plan([_change(_ATTACHMENT, ["create"], None, _attached(), {"id": True})]))
    assert line.startswith(f"{_TABLE}: a storage lifecycle policy is attached")
    assert "first run, minutes after the apply" in line


def test_an_attachment_a_rebuild_dropped_and_the_plan_puts_back_is_none():
    # The plan probe C printed after CREATE OR REPLACE TABLE outside tofu.
    assert _lines(_plan([_back()], [_GONE, _table_drift()])) == []


@pytest.mark.parametrize(
    "table",
    [
        None,
        _table_drift(after=_CREATED),
        _table_drift(after="2026-12-22T08:25:51.069+01:00"),
        _table_drift(after="2026-12-01T00:00:00Z"),
        _table_drift(before=None),
        _table_drift(after="yesterday"),
        _table_drift(after="2026-13-41T00:00:00Z"),
        _table_drift(after="2026-12-23T09:00:00"),
        {**_table_drift(), "address": "snowflake_table.shelf_returns"},
        {**_table_drift(), "type": "snowflake_view"},
    ],
    ids=[
        "the table did not drift",
        "only its rows did",
        "the same moment in another time zone",
        "created earlier: another table took its name",
        "no time before",
        "no time after",
        "no such day",
        "a time with no zone",
        "another table was made again",
        "not a table",
    ],
)
def test_a_policy_gone_from_a_table_the_plan_does_not_show_made_again_is_a_loss(table):
    """Someone may have detached it to keep rows, which would all go at once."""
    (line,) = _lines(_plan([_back()], [_GONE, *([table] if table else [])]))
    assert "someone detached it, or the table was made again in a way the plan does not" in line


@pytest.mark.parametrize(
    "later",
    [
        "2026-12-22T08:00:00Z",
        "2026-12-22 00:00:00.123456789 -0800 PST",
        "2026-12-21T23:25:51.07-08:00",
    ],
)
def test_a_later_time_in_any_of_its_spellings_proves_the_rebuild(later):
    assert _lines(_plan([_back()], [_GONE, _table_drift(after=later)])) == []


def test_a_known_list_printed_as_false_is_known():
    """OpenTofu prints a known list as ``[false]`` in after_unknown: the put-back still holds,
    and a column change still names both columns."""
    drift = [_change(_ATTACHMENT, ["delete"], _attached(), None), _table_drift()]
    created = _change(_ATTACHMENT, ["create"], None, _attached(), {"id": True, "on": [False]})
    assert _lines(_plan([created], drift)) == []
    moved = _change(
        _ATTACHMENT, ["update"], _attached(), _attached(on=["DUE2"]), {"on": [False, False]}
    )
    (line,) = _lines(_plan([moved]))
    assert "deletes by DUE2 instead of RETURNED_ON" in line
    unknown = _change(_ATTACHMENT, ["update"], _attached(), _attached(), {"on": [True]})
    assert "cannot be ruled out" in _lines(_plan([unknown]))[0]


@pytest.mark.parametrize(
    "drift",
    [
        [],
        [_change(_ATTACHMENT, ["delete"], _attached(on=["LOAN_ID"]), None)],
        [_change(_ATTACHMENT, ["delete"], _attached(storage_lifecycle_policy_name="X"), None)],
        [_change(_ATTACHMENT, ["delete"], _attached(table_name='"A"."B"."C"'), None)],
        [_change(_ATTACHMENT, ["update"], _attached(), _attached())],
        [_change(_ATTACHMENT + "_other", ["delete"], _attached(), None)],
    ],
    ids=[
        "no drift",
        "other column",
        "other policy",
        "other table",
        "not a delete",
        "other address",
    ],
)
def test_an_attachment_the_plan_cannot_prove_was_there_is_a_loss(drift):
    (line,) = _lines(_plan([_back()], [*drift, _table_drift()]))
    assert "someone detached it" not in line


@pytest.mark.parametrize("unknown", ["table_name", "storage_lifecycle_policy_name", "on"])
def test_an_attachment_whose_target_the_plan_cannot_show_is_a_loss_even_after_drift(unknown):
    drift = [_change(_ATTACHMENT, ["delete"], _attached(), None), _table_drift()]
    after = _attached()
    after.pop(unknown)
    plan = _plan([_change(_ATTACHMENT, ["create"], None, after, {unknown: True})], drift)
    assert len(_lines(plan)) == 1


def test_another_column_is_a_loss():
    plan = _plan([_change(_ATTACHMENT, ["update"], _attached(), _attached(on=["DUE2"]))])
    (line,) = _lines(plan)
    assert "deletes by DUE2 instead of RETURNED_ON" in line


def test_another_column_is_named_though_its_new_policy_is_known_after_the_apply():
    """Another column or type is a new policy at a new address, whose name the plan prints as
    known after the apply: the columns it can show still say what changes."""
    after = _attached(on=["RETURNED_AT"])
    after.pop("storage_lifecycle_policy_name")
    unknown = {"storage_lifecycle_policy_name": True, "on": [False]}
    for actions in (["update"], ["delete", "create"]):
        (line,) = _lines(_plan([_change(_ATTACHMENT, actions, _attached(), after, unknown)]))
        assert line == (
            f"{_TABLE}: the storage lifecycle policy deletes by RETURNED_AT instead of RETURNED_ON"
        )


def test_another_policy_is_a_loss():
    other = '"SHELF_DB"."LENDING"."FLUID_EXPIRY_LOANS_RETURNED_AT_0123ABCD"'
    plan = _plan(
        [
            _change(
                _ATTACHMENT,
                ["update"],
                _attached(),
                _attached(storage_lifecycle_policy_name=other),
            )
        ]
    )
    (line,) = _lines(plan)
    assert "another storage lifecycle policy is attached" in line


def test_an_attachment_change_the_plan_cannot_show_is_a_loss():
    after = _attached()
    after.pop("on")
    plan = _plan([_change(_ATTACHMENT, ["update"], _attached(), after, {"on": True})])
    (line,) = _lines(plan)
    assert "cannot be ruled out" in line


def test_a_replaced_attachment_on_another_column_is_a_loss():
    plan = _plan([_change(_ATTACHMENT, ["delete", "create"], _attached(), _attached(on=["X"]))])
    assert len(_lines(plan)) == 1


@pytest.mark.parametrize(
    "change",
    [
        _change(_ATTACHMENT, ["update"], _attached(), _attached()),
        _change(_ATTACHMENT, ["delete"], _attached(), None),
        _change(_ATTACHMENT, ["no-op"], _attached(), _attached()),
    ],
    ids=["nothing it reads changes", "removed", "no-op"],
)
def test_what_deletes_nothing_more_is_no_loss(change):
    assert _lines(_plan([change])) == []


# ---------------------------------------------------------------------------- policies


def test_fewer_days_is_a_loss():
    plan = _plan([_change(_POLICY, ["update"], _policy(20), _policy(5))])
    (line,) = _lines(plan)
    assert "deletes after 5 days instead of 20" in line


@pytest.mark.parametrize(
    "before, after",
    [
        (_policy(10), _policy(20)),
        (_policy(20), _policy(20)),
        (_policy(20), {"name": "P", "body": "AGE  <  DATEADD(day, -20,\n CURRENT_DATE())"}),
    ],
    ids=["more days", "the same days", "other blanks"],
)
def test_as_many_days_or_more_is_no_loss(before, after):
    assert _lines(_plan([_change(_POLICY, ["update"], before, after)])) == []


def test_counting_the_age_another_way_is_a_loss():
    plan = _plan([_change(_POLICY, ["update"], _policy(20), _policy(20, now="CURRENT_TIMESTAMP"))])
    (line,) = _lines(plan)
    assert "counts its age another way" in line


@pytest.mark.parametrize(
    "after, unknown, said",
    [
        ({"name": "P", "body": "AGE IS NOT NULL"}, {}, "a body the module does not write"),
        ({"name": "P"}, {"body": True}, "a body the plan cannot show"),
    ],
)
def test_a_body_the_module_cannot_read_is_a_loss(after, unknown, said):
    (line,) = _lines(_plan([_change(_POLICY, ["update"], _policy(20), after, unknown)]))
    assert said in line


def test_a_replaced_policy_is_a_loss():
    plan = _plan([_change(_POLICY, ["delete", "create"], _policy(20), _policy(20))])
    (line,) = _lines(plan)
    assert "is replaced" in line


@pytest.mark.parametrize(
    "change",
    [
        _change(_POLICY, ["create"], None, _policy(30)),
        _change(_POLICY, ["delete"], _policy(30), None),
    ],
    ids=["created, not yet attached", "removed"],
)
def test_a_policy_alone_deletes_nothing(change):
    assert _lines(_plan([change])) == []


def test_other_resources_are_not_read():
    other = _change("snowflake_table.shelf_loans", ["update"], {"comment": "a"}, {"comment": "b"})
    assert _lines(_plan([other])) == []
    assert snowflake_lifecycle.data_changes({}) == []


# ---------------------------------------------------------------------------- the gate


def test_the_plugin_asks_for_plans_only_of_a_contract_that_expires_rows():
    from tests.iac.test_snowflake_lifecycle import _contract, _expose

    plugin = SnowflakeIacPlugin()
    assert plugin.plan_data_changes_on_add(_contract()) is True
    assert (
        plugin.plan_data_changes_on_add(_contract(_expose(expire=False, partition_by=None)))
        is False
    )
    assert plugin.plan_data_changes_on_add(None) is True


def _first_attachment_plan() -> Dict[str, Any]:
    return _plan([_change(_ATTACHMENT, ["create"], None, _attached(), {"id": True})])


def test_the_engine_reads_a_first_attachment_in_a_plan_that_only_adds():
    lost = engine._in_place_changes(
        SnowflakeIacPlugin(),
        {"add": 1, "change": 0, "remove": 0},
        "/w",
        {},
        _first_attachment_plan(),
    )
    assert len(lost) == 1 and "a storage lifecycle policy is attached" in lost[0]


def test_the_gate_refuses_a_first_attachment_without_the_flag_and_passes_it_with():
    changes = {"add": 1, "change": 0, "remove": 0}
    lost = engine._in_place_changes(
        SnowflakeIacPlugin(), changes, "/w", {}, _first_attachment_plan()
    )
    logger = engine.logging.getLogger("test")
    with pytest.raises(CLIError) as refused:
        engine._enforce_data_loss_gate(
            SimpleNamespace(allow_data_loss=False), logger, "snowflake", changes, changes, lost
        )
    assert refused.value.event == "opentofu_data_loss_gate"
    assert "a storage lifecycle policy is attached" in refused.value.context["error"]
    assert "--allow-data-loss" in refused.value.context["error"]
    engine._enforce_data_loss_gate(
        SimpleNamespace(allow_data_loss=True), logger, "snowflake", changes, changes, lost
    )


def test_the_apply_after_a_build_passes_a_put_back_policy_without_the_flag():
    plan = _plan([_back()], [_GONE, _table_drift()])
    changes = {"add": 1, "change": 0, "remove": 0}
    lost = engine._in_place_changes(SnowflakeIacPlugin(), changes, "/w", {}, plan)
    assert lost == []
    engine._enforce_data_loss_gate(
        SimpleNamespace(allow_data_loss=False),
        engine.logging.getLogger("test"),
        "snowflake",
        changes,
        changes,
        lost,
    )


def test_fewer_days_reach_the_gate_through_the_change_path_of_an_expiring_contract():
    from tests.iac.test_snowflake_lifecycle import _contract

    plan = _plan([_change(_POLICY, ["update"], _policy(20), _policy(5))])
    changes = {"add": 0, "change": 1, "remove": 0}
    lost = engine._in_place_changes(SnowflakeIacPlugin(), changes, "/w", {}, plan, _contract())
    assert len(lost) == 1 and "deletes after 5 days instead of 20" in lost[0]


def test_removing_expire_is_a_removal_the_gate_does_not_count():
    removals = [
        (_POLICY, "snowflake_storage_lifecycle_policy"),
        (_ATTACHMENT, "snowflake_table_storage_lifecycle_policy_attachment"),
    ]
    counted, _revoked = engine._data_bearing_changes(
        {"add": 0, "change": 0, "remove": 2}, removals, SnowflakeIacPlugin()
    )
    assert counted["remove"] == 0
