# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One address for each BigQuery table and row access policy, and which one a state follows.

``test_iac_gcp_table_keys_plan.py`` runs the same with real OpenTofu."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.importer import ImportBlock
from fluid_build.iac.providers.gcp_addresses import ROW_POLICY, TABLE, TRIGGER, same_objects

pytestmark = [pytest.mark.unit, pytest.mark.provider]

READER = "group:readers@library.org"


def _expose(
    dataset: str,
    table: str = "loans",
    *,
    project: Optional[str] = "library-prod",
    filtered: bool = False,
    partitioned: bool = False,
    view: bool = False,
) -> Dict[str, Any]:
    location: Dict[str, Any] = {"dataset": dataset, "table": table, "region": "europe-west1"}
    if project:
        location["project"] = project
    if partitioned:
        location["partitionBy"] = ["day"]
    exposure: Dict[str, Any] = {
        "exposeId": f"{dataset}_{table}_{project}",
        "binding": {"platform": "gcp", "format": "bigquery_table", "location": location},
        "contract": {
            "schema": [{"name": "branch", "type": "string"}, {"name": "day", "type": "date"}]
        },
    }
    if view:
        exposure["binding"]["format"] = "bigquery_view"
        location["query"] = "SELECT 1"
    if filtered:
        exposure["policy"] = {
            "authz": {
                "rowFilters": [{"name": "main", "principal": READER, "where": "branch = 'main'"}]
            }
        }
    return exposure


def _contract(*exposes: Dict[str, Any], **more: Any) -> Dict[str, Any]:
    return {"fluidVersion": "0.7.7", "id": "library", "exposes": list(exposes), **more}


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return get_iac_plugin("gcp").emit(contract, [])


def _places(resources: Dict[str, Any], kind: str = TABLE) -> Dict[str, str]:
    """``{table: address name}``, by the dataset reference and the table's id."""
    return {
        f"{body['dataset_id'].split('.')[1]}.{body['table_id']}": name
        for name, body in resources.get(kind, {}).items()
    }


class TestTheAddressOfATable:
    def test_two_datasets_with_one_table_name_keep_both(self):
        tables = _places(_emit(_contract(_expose("adults"), _expose("children"))))
        assert set(tables) == {"library_adults.loans", "library_children.loans"}
        assert all("adults" in n or "children" in n for n in tables.values()), tables

    def test_names_that_differ_in_a_hyphen_keep_both(self):
        exposes = [_expose("adults", "late-loans"), _expose("adults", "late_loans")]
        assert len(_places(_emit(_contract(*exposes)))) == 2

    def test_two_projects_keep_both(self):
        exposes = [_expose("adults", project="library-prod"), _expose("adults", project="archive")]
        bodies = _emit(_contract(*exposes))[TABLE].values()
        assert sorted(body["project"] for body in bodies) == ["archive", "library-prod"]

    @pytest.mark.parametrize("other", [None, "library-prod"])
    def test_one_table_that_two_exposes_name_stays_one(self, other):
        exposes = [_expose("adults"), _expose("adults", project=other)]
        assert list(_emit(_contract(*exposes))[TABLE]) == ["library_loans"]

    @pytest.mark.parametrize(
        "exposes",
        [
            [_expose("adults")],
            [_expose("adults"), _expose("adults", "fines")],
            [_expose("adults"), _expose("children", "fines", view=True)],
        ],
    )
    def test_without_a_second_one_the_address_is_unchanged(self, exposes):
        names = set(_emit(_contract(*exposes))[TABLE])
        tables = {e["binding"]["location"]["table"] for e in exposes}
        assert names == {f"library_{table}" for table in tables}

    def test_no_address_depends_on_the_order(self):
        exposes = [_expose("adults"), _expose("children"), _expose("staff")]
        there = _places(_emit(_contract(*exposes)))
        assert there == _places(_emit(_contract(*reversed(exposes))))
        two = _places(_emit(_contract(*exposes[:2])))
        assert two == {place: there[place] for place in two}  # nor on a third one

    def test_an_import_finds_the_table_at_its_address(self):
        contract = _contract(_expose("adults"), _expose("children"))
        blocks = get_iac_plugin("gcp").discover_imports(contract)
        found = {b.to: b.id for b in blocks if b.to.startswith(TABLE)}
        assert set(found) == {f"{TABLE}.{name}" for name in _emit(contract)[TABLE]}
        assert sorted(found.values()) == [
            "projects/library-prod/datasets/adults/tables/loans",
            "projects/library-prod/datasets/children/tables/loans",
        ]

    def test_what_belongs_to_a_table_names_its_address(self):
        grants = {"grants": [{"principal": READER, "permissions": ["read"]}]}
        exposes = [_expose(d, filtered=True, partitioned=True) for d in ("adults", "children")]
        resources = _emit(_contract(*exposes, accessPolicy=grants))
        for name, body in resources[TABLE].items():
            assert f"{TRIGGER}.{name}_partitioning" in body["lifecycle"]["replace_triggered_by"]
            assert f"{name}_partitioning" in resources[TRIGGER]
        used = {body["table_id"] for body in resources[ROW_POLICY].values()}
        assert used == {f"${{{TABLE}.{name}.table_id}}" for name in resources[TABLE]}


class TestTheAddressOfARowPolicy:
    def test_two_datasets_keep_the_policies_of_both(self):
        exposes = [_expose("adults", filtered=True), _expose("children", filtered=True)]
        policies = _emit(_contract(*exposes))[ROW_POLICY]
        datasets = sorted(body["dataset_id"] for body in policies.values())
        assert len(datasets) == len(set(datasets)) == 2, policies

    def test_a_policy_that_only_one_of_them_has_goes_with_its_table(self):
        """At its earlier address a plain ``tofu apply`` would recreate it with a table that it
        cannot create, and the live table would be left without it."""
        contract = _contract(_expose("adults", filtered=True), _expose("children"))
        (name,) = _emit(contract)[ROW_POLICY]
        assert "adults" in name and name != "library_loans_main"
        forgotten = get_iac_plugin("gcp").standalone_forgotten(contract)
        assert f"{ROW_POLICY}.library_loans_main" in forgotten

    def test_without_a_second_table_its_address_is_unchanged(self):
        exposes = [_expose("adults", filtered=True), _expose("children", "fines", filtered=True)]
        names = set(_emit(_contract(*exposes))[ROW_POLICY])
        assert names == {"library_loans_main", "library_fines_main"}


class TestAModuleAppliedByHand:
    def test_says_which_commands_to_run(self):
        exposes = [_expose(d, filtered=True, partitioned=True) for d in ("adults", "children")]
        contract = _contract(*exposes)
        resources = _emit(contract)
        notes = "\n".join(get_iac_plugin("gcp").standalone_module_notices(contract))
        assert f"tofu state show {TABLE}.library_loans\n" in notes
        for name in resources[TABLE]:
            assert f"tofu state mv {TABLE}.library_loans {TABLE}.{name}" in notes
            assert (
                f"tofu state mv {TRIGGER}.library_loans_partitioning "
                f"{TRIGGER}.{name}_partitioning" in notes
            )
        for name in resources[ROW_POLICY]:
            assert f"tofu state mv {ROW_POLICY}.library_loans_main {ROW_POLICY}.{name}" in notes

        assert set(get_iac_plugin("gcp").standalone_forgotten(contract)) == {
            f"{TABLE}.library_loans",
            f"{ROW_POLICY}.library_loans_main",
        }

    @pytest.mark.parametrize(
        "exposes", [[], [_expose("adults")], [_expose("adults"), _expose("adults", "fines")]]
    )
    def test_says_nothing_without_two_tables_of_one_name(self, exposes):
        assert get_iac_plugin("gcp").standalone_module_notices(_contract(*exposes)) == []
        assert get_iac_plugin("gcp").standalone_forgotten(_contract(*exposes)) == []


class TestAnImportOfWhatTheStateHolds:
    AT = "projects/library-prod/datasets/adults/tables/loans"

    @pytest.mark.parametrize(
        ("import_id", "held_id", "address", "held"),
        [
            (AT, AT, "library_loans", True),
            ("adults/loans", AT, "library_loans", True),
            (AT, AT, "library_adults", False),  # the address the block imports to
            ("lts/loans", AT, "library_loans", False),
            (AT, AT.replace("adults", "children"), "library_loans", False),
            (AT, AT.replace("library-prod", "archive"), "library_loans", False),
        ],
    )
    def test_is_told_by_the_id(self, import_id, held_id, address, held):
        state = [{"type": TABLE, "address": f"{TABLE}.{address}", "values": {"id": held_id}}]
        block = ImportBlock(to=f"{TABLE}.library_adults", id=import_id)
        assert get_iac_plugin("gcp").held_elsewhere(block, state) is held

    @pytest.mark.parametrize("held", [True, False])
    def test_a_table_held_at_its_earlier_address_asks_for_nothing(self, monkeypatch, held):
        """Neither a check of the session, which comes before an import, nor an import."""
        contract = _contract(_expose("adults"), _expose("children"))
        tables = _places(_emit(contract))
        adults = f"{TABLE}.{tables['library_adults.loans']}"
        in_state = {block.to for block in get_iac_plugin("gcp").discover_imports(contract)}
        place = self.AT if held else self.AT.replace("adults", "staff")
        earlier = {"type": TABLE, "address": f"{TABLE}.library_loans", "values": {"id": place}}
        asked: List[str] = []

        def tofu_import(_workdir: str, address: str, _id: str, **_env: Any) -> Any:
            asked.append(address)
            return engine.runner.TofuResult("import", 0, "", "")

        runner = engine.runner
        monkeypatch.setattr(runner, "tofu_state_list", lambda *_a, **_k: [*in_state - {adults}])
        monkeypatch.setattr(runner, "tofu_state_resources", lambda *_a, **_k: [earlier])
        monkeypatch.setattr(runner, "tofu_import", tofu_import)
        monkeypatch.setattr(engine, "_check_session", lambda *_a: asked.append("session"))
        log = logging.getLogger("test.table_keys")
        engine._adopt_existing(get_iac_plugin("gcp"), contract, [], "/w", {}, log)
        assert asked == ([] if held else ["session", adults])


# ── which address a state follows ────────────────────────────────────────


def _values(dataset: str, table: str = "loans", **more: Any) -> Dict[str, Any]:
    return {"project": "library-prod", "dataset_id": dataset, "table_id": table, **more}


def _change(address: str, before: Any, after: Any, *actions: str, **more: Any) -> Dict[str, Any]:
    return {
        "address": address,
        "mode": "managed",
        "type": address.split(".")[0],
        "change": {"actions": list(actions), "before": before, "after": after},
        **more,
    }


def _gone(address: str, values: Any) -> Dict[str, Any]:
    reason = {"action_reason": "delete_because_no_resource_config"}
    return _change(address, values, None, "delete", **reason)


def _made(address: str, values: Any) -> Dict[str, Any]:
    return _change(address, None, values, "create")


def _kept(address: str, values: Any) -> Dict[str, Any]:
    return _change(address, values, values, "no-op")


def _plan(*changes: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(json.dumps({"resource_changes": list(changes)}))


OLD, ADULTS, CHILDREN = (f"{TABLE}.library_{name}" for name in ("loans", "adults_l", "children_l"))


class TestWhichAddressAStateFollows:
    @pytest.mark.parametrize(
        ("held", "target"), [("adults", ADULTS), ("children", CHILDREN)], ids=["first", "last"]
    )
    def test_the_table_that_the_state_holds(self, held, target):
        plan = _plan(
            _gone(OLD, _values(held)),
            _made(ADULTS, _values("adults")),
            _made(CHILDREN, _values("children")),
        )
        pairs = same_objects(plan)
        assert pairs.moved == {OLD: target} and not pairs.destroyed and not pairs.settled

    def test_one_of_two_that_leaves_the_contract_is_destroyed_alone(self):
        plan = _plan(
            _gone(ADULTS, _values("adults")),
            _gone(CHILDREN, _values("children")),
            _made(OLD, _values("children")),
        )
        pairs = same_objects(plan)
        assert pairs.moved == {CHILDREN: OLD} and pairs.destroyed == (ADULTS,)

    def test_a_table_that_an_import_found_is_forgotten_at_the_old_address(self):
        plan = _plan(_gone(OLD, _values("adults")), _kept(ADULTS, _values("adults")))
        pairs = same_objects(plan)
        assert pairs.forgotten == {OLD: ADULTS} and not pairs.moved and not pairs.settled

    @pytest.mark.parametrize("imported", [False, True])
    def test_the_partition_trigger_goes_with_its_table(self, imported):
        """Created anew at the new address, it would replace the table."""
        triggers = [f"{TRIGGER}.library_{name}_partitioning" for name in ("loans", "adults_l")]
        there = _kept if imported else _made
        plan = _plan(
            _gone(OLD, _values("adults")),
            there(ADULTS, _values("adults")),
            _gone(triggers[0], {"input": "day"}),
            _made(triggers[1], {"input": "day"}),
        )
        pairs = same_objects(plan)
        assert pairs.moved[triggers[0]] == triggers[1]
        assert (OLD in pairs.forgotten) is imported and (OLD in pairs.moved) is not imported

    def test_a_row_policy_follows_its_table_and_its_name(self):
        old, new = f"{ROW_POLICY}.library_loans_main", f"{ROW_POLICY}.library_adults_loans_main_x"
        other = f"{ROW_POLICY}.library_children_loans_main_y"
        plan = _plan(
            _gone(old, _values("adults", policy_id="main")),
            _made(new, _values("adults", policy_id="main")),
            _made(other, _values("children", policy_id="main")),
        )
        assert same_objects(plan).moved == {old: new}

    def test_the_plan_that_follows_it_is_settled(self):
        moved = _change(ADULTS, _values("adults"), _values("adults"), "no-op", previous_address=OLD)
        pairs = same_objects(_plan(moved, _made(CHILDREN, _values("children"))))
        assert not pairs and pairs.moved == {OLD: ADULTS}

    @pytest.mark.parametrize("known", ["library-prod", None])
    def test_a_project_decides_when_the_plan_knows_it(self, known):
        other = {**_values("adults"), "project": "archive"}
        mine = {**_values("adults"), "project": known}
        pairs = same_objects(
            _plan(_gone(OLD, _values("adults")), _made(ADULTS, mine), _made(CHILDREN, other))
        )
        assert pairs.moved == {OLD: ADULTS} and not pairs.uncertain

    def test_two_projects_are_never_one_table(self):
        """The module says no project, so the plan does not either."""
        other = f"{TABLE}.library_archive_l"
        pairs = same_objects(
            _plan(
                _gone(ADULTS, _values("adults")),
                _gone(other, {**_values("adults"), "project": "archive"}),
                _made(OLD, {**_values("adults"), "project": None}),
            )
        )
        assert len(pairs.uncertain) == 2 and not pairs.moved and not pairs.forgotten

    def test_what_the_plan_does_not_settle_is_uncertain(self):
        unknown = {**_values("adults"), "project": None}
        pairs = same_objects(
            _plan(_gone(OLD, _values("adults")), _made(ADULTS, unknown), _made(CHILDREN, unknown))
        )
        (line,) = pairs.uncertain
        assert OLD in line and ADULTS in line and CHILDREN in line and not pairs.moved

    @pytest.mark.parametrize(
        "changes",
        [
            [_kept(OLD, _values("adults"))],
            [_gone(OLD, _values("adults"))],
            [_gone(OLD, _values("adults")), _made(ADULTS, _values("staff"))],
            [_change(OLD, _values("adults"), _values("adults"), "delete", "create")],
        ],
        ids=["unchanged", "dropped", "another", "replaced"],
    )
    def test_a_real_change_is_left_as_the_plan_has_it(self, changes: List[Dict[str, Any]]):
        pairs = same_objects(_plan(*changes))
        assert not pairs and not pairs.moved and not pairs.forgotten
