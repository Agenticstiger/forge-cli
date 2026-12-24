# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The data-loss gate reads what a plan's new resources delete for a plugin that asks
(``plan_data_changes_on_add``): a storage lifecycle policy attachment is a ``+`` that deletes
rows minutes after the apply, where every other plugin's hook still sees updates only."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Mapping

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine

pytestmark = [pytest.mark.unit]

_PLAN: Dict[str, Any] = {"resource_changes": []}


class _Plugin:
    def __init__(self, on_add: bool) -> None:
        self.calls: List[Mapping[str, Any]] = []
        if on_add:
            self.plan_data_changes_on_add = True

    def plan_data_changes(self, plan: Mapping[str, Any]) -> List[str]:
        self.calls.append(plan)
        return ["LOANS: a new policy deletes rows"]


@pytest.mark.parametrize(
    "on_add, changes, called",
    [
        (False, {"add": 2, "change": 0, "remove": 0}, False),
        (True, {"add": 2, "change": 0, "remove": 0}, True),
        (True, {"add": 0, "change": 0, "remove": 1}, False),
        (False, {"add": 0, "change": 1, "remove": 0}, True),
        (True, {"add": 0, "change": 1, "remove": 0}, True),
    ],
)
def test_the_hook_sees_a_plan_that_only_adds_when_the_plugin_asks(on_add, changes, called):
    plugin = _Plugin(on_add)
    lost = engine._in_place_changes(plugin, changes, "/w", {}, shown=_PLAN)
    assert bool(plugin.calls) is called
    assert lost == (["LOANS: a new policy deletes rows"] if called else [])


def test_a_plan_that_only_adds_and_cannot_be_read_back_counts(monkeypatch):
    monkeypatch.setattr(engine.runner, "tofu_show_plan", lambda *a, **k: None)
    lost = engine._in_place_changes(_Plugin(True), {"add": 1, "change": 0}, "/w", {})
    assert lost == [
        "the saved plan could not be read back, so a dropped column cannot be ruled out"
    ]


# ---------------------------------------------------------------------------- per contract


class _AsksPerContract(_Plugin):
    def __init__(self, answer: Any) -> None:
        super().__init__(False)
        self.answer = answer

    def plan_data_changes_on_add(self, contract: Any) -> bool:
        if isinstance(self.answer, Exception):
            raise self.answer
        return bool(self.answer)


@pytest.mark.parametrize("changes", [{"add": 1, "change": 0}, {"add": 0, "change": 1}])
@pytest.mark.parametrize(
    "answer, called",
    [(True, True), (False, False), (RuntimeError("no answer"), True)],
    ids=["yes", "no", "raises"],
)
def test_a_callable_says_whether_this_contracts_plans_are_read(answer, called, changes):
    # A callable that raises leaves the plan read: the review then fails closed.
    plugin = _AsksPerContract(answer)
    engine._in_place_changes(plugin, changes, "/w", {}, shown=_PLAN, contract={"exposes": []})
    assert bool(plugin.calls) is called


def _reads(monkeypatch) -> List[str]:
    read: List[str] = []

    def show(workdir: str, *, plan_file: str, env: Mapping[str, str]) -> Dict[str, Any]:
        read.append(plan_file)
        return {"resource_changes": []}

    monkeypatch.setattr(engine.runner, "tofu_show_plan", show)
    return read


def _snowflake_contract(expire: bool) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"}
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "binding": {"platform": "snowflake", "format": "snowflake_table", "location": location},
        "contract": {"schema": [{"name": "RETURNED_ON", "type": "date"}]},
    }
    if expire:
        location["partitionBy"] = ["RETURNED_ON"]
        expose["lifecycle"] = {"retention": "P30D", "expire": True}
    return {"id": "library.loans", "exposes": [expose]}


@pytest.mark.parametrize("changes", [{"add": 3, "change": 0}, {"add": 1, "change": 2}])
def test_a_snowflake_plan_without_an_expiry_reads_no_saved_plan(monkeypatch, changes):
    from fluid_build.iac import get_iac_plugin

    read = _reads(monkeypatch)
    lost = engine._in_place_changes(
        get_iac_plugin("snowflake"), changes, "/w", {}, contract=_snowflake_contract(False)
    )
    assert lost == [] and read == []


def test_a_snowflake_plan_that_only_adds_an_expiry_reads_the_saved_plan(monkeypatch):
    from fluid_build.iac import get_iac_plugin

    read = _reads(monkeypatch)
    engine._in_place_changes(
        get_iac_plugin("snowflake"),
        {"add": 2, "change": 0},
        "/w",
        {},
        contract=_snowflake_contract(True),
    )
    assert read == ["tfplan"]


@pytest.mark.parametrize("name", ["aws", "databricks", "kafka"])
def test_the_other_plugins_read_updates_only_as_before(monkeypatch, name):
    from fluid_build.iac import get_iac_plugin

    plugin = get_iac_plugin(name)
    assert not hasattr(plugin, "plan_data_changes_on_add")
    read = _reads(monkeypatch)
    engine._in_place_changes(plugin, {"add": 2, "change": 0}, "/w", {}, contract={})
    assert read == []
    engine._in_place_changes(plugin, {"add": 0, "change": 1}, "/w", {}, contract={})
    assert read == ["tfplan"]


def test_a_snowflake_update_plan_without_an_expiry_runs_as_it_did_before(monkeypatch):
    """A contract that expires no table gets main's review of a ``~`` plan: no saved plan read,
    no Snowflake hook called, nothing for the gate (the column guard covers dropped columns)."""
    from fluid_build.iac import get_iac_plugin
    from fluid_build.iac.providers import snowflake_lifecycle

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read for a contract that expires no table")

    monkeypatch.setattr(engine.runner, "tofu_show_plan", never)
    monkeypatch.setattr(snowflake_lifecycle, "data_changes", never)
    plugin = get_iac_plugin("snowflake")
    changes = {"add": 1, "change": 2, "remove": 0}
    lost = engine._in_place_changes(plugin, changes, "/w", {}, contract=_snowflake_contract(False))
    assert lost == []
    engine._enforce_data_loss_gate(
        SimpleNamespace(allow_data_loss=False),
        engine.logging.getLogger("test"),
        "snowflake",
        changes,
        changes,
        lost,
    )
