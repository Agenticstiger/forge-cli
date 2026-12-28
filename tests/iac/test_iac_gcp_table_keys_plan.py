# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A state follows a BigQuery table whose address changed, with the real ``tofu`` and
terraform-provider-google: the plan that ``fluid apply`` goes on with destroys no table that
the contract still declares.

An address changes when a second table of its name joins the contract, in another dataset, and
again when one of two leaves it. The tables live in ``_fake_bigquery.FakeBigQuery``, as in
``test_iac_gcp_governance_plan.py``. The steps are the engine's own, in its order: what exists is
imported (``_adopt_existing``), then the pairs are read from the plan and written into the module
(``cli/_apply_same_objects.py``).

Skipped unless ``tofu`` is on PATH; ``tofu init`` needs the registry or a provider cache.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.cli import _apply_same_objects as same
from fluid_build.cli import generate_iac
from fluid_build.cli._apply_opentofu_engine import _adopt_existing, _data_loss_blocked
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.providers.gcp_addresses import DATASET_MEMBER, TABLE_MEMBER
from fluid_build.iac.same_objects import SameObjects

from .test_iac_gcp_governance_plan import (  # noqa: F401 - fake and tofu_env are fixtures
    PROJECT,
    _apply,
    _live,
    _plan,
    _write,
    fake,
    tofu_env,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.gcp,
    pytest.mark.provider,
    pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH"),
]

READERS = "group:readers@fluid-fake.test-corp.com"


def _expose(dataset: str, governed: bool) -> Dict[str, Any]:
    location: Dict[str, Any] = {
        "project": PROJECT,
        "dataset": dataset,
        "table": "loans",
        "region": "europe-west1",
    }
    exposure: Dict[str, Any] = {
        "exposeId": f"{dataset}_loans",
        "binding": {"platform": "gcp", "format": "bigquery_table", "location": location},
        "contract": {
            "schema": [{"name": "branch", "type": "string"}, {"name": "day", "type": "date"}]
        },
    }
    if governed:
        location["partitionBy"] = ["day"]
        rule = {"name": "main", "principal": READERS, "where": "branch = 'main'"}
        exposure["policy"] = {"authz": {"rowFilters": [rule]}}
    return exposure


def _contract(*datasets: str, governed: bool) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "id": "library",
        "accessPolicy": {"grants": [{"principal": READERS, "permissions": ["read"]}]},
        "exposes": [_expose(dataset, governed) for dataset in datasets],
    }


def _followed(
    contract: Dict[str, Any], workdir: Path, fake: Any, env: Dict[str, str]  # noqa: F811
) -> Tuple[Dict[str, Any], SameObjects, Dict[str, Any]]:
    """``(first plan, what it must do, plan made again)``, as the engine makes them."""
    plugin = get_iac_plugin("gcp")
    _write(contract, workdir, fake.endpoint)
    _adopt_existing(plugin, contract, [], str(workdir), env, logging.getLogger("test.table_keys"))
    first = _plan(workdir, env)
    shown = {"resource_changes": list(first["changes"].values())}
    pairs = same.found(plugin, shown)
    assert same.follow(workdir / "main.tf.json", pairs)
    again = _plan(workdir, env)
    same.check(plugin, {"resource_changes": list(again["changes"].values())})
    return first, pairs, again


def _destroyed(plan: Dict[str, Any]) -> List[str]:
    return sorted(
        address for address, c in plan["changes"].items() if "delete" in c["change"]["actions"]
    )


def _policies(fake: Any, dataset: str) -> Any:  # noqa: F811
    """The row access policies of ``dataset.loans`` now, as the stand-in keeps them."""
    rules = fake.row_policies.get((PROJECT, dataset, "loans")) or {}
    return {name: (rule["filterPredicate"], rule.get("grantees")) for name, rule in rules.items()}


def _deletes(fake: Any, dataset: str) -> List[str]:  # noqa: F811
    """Every request that deleted ``dataset.loans`` or a row access policy of it."""
    place = f"/datasets/{dataset}/tables/loans"
    return [path for method, path in fake.requests if method == "DELETE" and place in path]


def _held(workdir: Path, env: Dict[str, str]) -> List[str]:
    return sorted(
        address
        for address in runner.tofu_state_list(str(workdir), env=env)
        if address.startswith("google_bigquery_table.")
    )


@pytest.mark.parametrize("governed", [False, True], ids=["plain", "governed"])
@pytest.mark.parametrize("live", ["adults", "children"], ids=["first", "last"])
def test_a_second_table_of_the_name_costs_the_live_one_nothing(
    tmp_path, fake, tofu_env, live, governed  # noqa: F811
):
    """Also the contract that had both from the start: only the last was ever created."""
    _live(_contract(live, governed=governed), tmp_path, fake, tofu_env)
    assert _held(tmp_path, tofu_env) == ["google_bigquery_table.library_loans"]
    rules = _policies(fake, live)

    contract = _contract("adults", "children", governed=governed)
    first, pairs, again = _followed(contract, tmp_path, fake, tofu_env)

    assert "google_bigquery_table.library_loans" in _destroyed(first)  # what it is for
    assert set(pairs.moved) >= {"google_bigquery_table.library_loans"} and not pairs.destroyed
    assert _destroyed(again) == [] and again["summary"]["remove"] == 0, again["summary"]
    assert not _data_loss_blocked(again["summary"], allow_data_loss=False)

    _apply(tmp_path, tofu_env)
    assert _deletes(fake, live) == []
    assert _policies(fake, live) == rules and bool(rules) is governed
    assert {key[1] for key in fake.tables} == {"adults", "children"}
    assert len(_held(tmp_path, tofu_env)) == 2
    _write(contract, tmp_path, fake.endpoint)  # the next run's module has no moved block
    assert _plan(tmp_path, tofu_env)["summary"] == {"add": 0, "change": 0, "remove": 0}


@pytest.mark.parametrize("governed", [False, True], ids=["plain", "governed"])
def test_when_one_of_two_leaves_only_that_one_is_destroyed(
    tmp_path, fake, tofu_env, governed  # noqa: F811
):
    _live(_contract("adults", "children", governed=governed), tmp_path, fake, tofu_env)
    first, pairs, again = _followed(
        _contract("children", governed=governed), tmp_path, fake, tofu_env
    )
    tables = [a for a in _destroyed(again) if a.startswith("google_bigquery_table.")]

    assert len([a for a in _destroyed(first) if a.startswith("google_bigquery_table.")]) == 2
    assert "google_bigquery_table.library_loans" in pairs.moved.values()
    assert len(tables) == 1 and "adults" in tables[0]
    assert _data_loss_blocked(again["summary"], allow_data_loss=False)  # the contract drops it

    rules = _policies(fake, "children")
    _apply(tmp_path, tofu_env)
    assert {key[1] for key in fake.tables} == {"children"}
    assert _deletes(fake, "children") == [] and _deletes(fake, "adults")
    assert _policies(fake, "children") == rules and bool(rules) is governed
    assert _held(tmp_path, tofu_env) == ["google_bigquery_table.library_loans"]


def test_a_state_that_holds_the_table_twice_forgets_the_earlier_address(
    tmp_path, fake, tofu_env, monkeypatch  # noqa: F811
):
    """As an earlier run left it that imported the table at its new address."""
    monkeypatch.setattr(type(get_iac_plugin("gcp")), "held_elsewhere", lambda *_a: False)
    _live(_contract("adults", governed=True), tmp_path, fake, tofu_env)
    rules = _policies(fake, "adults")

    contract = _contract("adults", "children", governed=True)
    _first, pairs, again = _followed(contract, tmp_path, fake, tofu_env)
    assert set(pairs.forgotten) == {"google_bigquery_table.library_loans"}
    assert _destroyed(again) == [], again["summary"]

    _apply(tmp_path, tofu_env)
    assert _deletes(fake, "adults") == []
    assert rules and _policies(fake, "adults") == rules


def test_a_table_replaced_in_the_same_run_gets_its_row_policies_back(
    tmp_path, fake, tofu_env  # noqa: F811
):
    before = _contract("adults", governed=True)
    del before["exposes"][0]["binding"]["location"]["partitionBy"]
    _live(before, tmp_path, fake, tofu_env)
    rules = _policies(fake, "adults")

    contract = _contract("adults", "children", governed=True)  # partitioned now
    _first, pairs, again = _followed(contract, tmp_path, fake, tofu_env)
    assert "google_bigquery_table.library_loans" in pairs.moved
    assert _data_loss_blocked(again["summary"], allow_data_loss=False)

    _apply(tmp_path, tofu_env)  # as with --allow-data-loss
    assert fake.tables[(PROJECT, "adults", "loans")]["timePartitioning"]["field"] == "day"
    assert rules and _policies(fake, "adults") == rules


@pytest.mark.parametrize("filters", [("main", None), ("main", "other")], ids=["one", "two names"])
def test_a_filter_that_only_the_live_table_has_stays_on_it(
    tmp_path, fake, tofu_env, filters  # noqa: F811
):
    _live(_contract("adults", governed=True), tmp_path, fake, tofu_env)
    rules = _policies(fake, "adults")
    contract = _filtered(_contract("adults", "children", governed=True), filters)
    _first, pairs, again = _followed(contract, tmp_path, fake, tofu_env)
    assert "google_bigquery_row_access_policy.library_loans_main" in pairs.moved
    assert _destroyed(again) == [], again["summary"]
    _apply(tmp_path, tofu_env)
    assert _deletes(fake, "adults") == [] and _policies(fake, "adults") == rules


ELSEWHERE = "fluid-archive"


def _in_projects(*projects: str, scoped: bool) -> Dict[str, Any]:
    """``adults.loans`` in each project, with the readers on the dataset, or on that table alone."""
    contract = _contract(*(["adults"] * len(projects)), governed=False)
    for number, (exposure, project) in enumerate(zip(contract["exposes"], projects, strict=True)):
        exposure["exposeId"] = f"loans_{number}"
        exposure["binding"]["location"]["project"] = project
    if scoped:
        contract["accessPolicy"]["grants"][0]["resources"] = [
            f"$.exposes[?(@.exposeId=='{exposure['exposeId']}')]"
            for exposure in contract["exposes"]
        ]
        for exposure in copy.deepcopy(contract["exposes"]):
            exposure["exposeId"] = exposure["exposeId"].replace("loans", "fines")
            exposure["binding"]["location"]["table"] = "fines"
            contract["exposes"].append(exposure)
    return contract


def _readers(fake: Any, project: str, scoped: bool) -> bool:  # noqa: F811
    """Whether the readers have ``adults``, or its table ``loans``, in ``project`` now."""
    if scoped:
        return READERS in json.dumps(fake.table_iam.get((project, "adults", "loans")))
    return READERS.split(":")[1] in json.dumps(fake.datasets[(project, "adults")]["access"])


@pytest.mark.parametrize("scoped", [False, True], ids=["dataset", "table"])
def test_the_readers_of_a_table_in_two_projects_keep_both(
    tmp_path,
    fake,
    tofu_env,
    scoped,  # noqa: F811
):
    kind = TABLE_MEMBER if scoped else DATASET_MEMBER
    fake.datasets[(ELSEWHERE, "adults")] = {"access": [], "location": "europe-west1", "etag": "e"}
    _live(_in_projects(PROJECT, scoped=scoped), tmp_path, fake, tofu_env)
    (old,) = [a for a in runner.tofu_state_list(str(tmp_path), env=tofu_env) if a.startswith(kind)]
    assert _readers(fake, PROJECT, scoped)

    contract = _in_projects(PROJECT, ELSEWHERE, scoped=scoped)
    first, pairs, again = _followed(contract, tmp_path, fake, tofu_env)
    assert old in _destroyed(first) and "fluid_fake" in pairs.moved[old]
    assert _destroyed(again) == [], again["summary"]

    _apply(tmp_path, tofu_env)
    assert _readers(fake, PROJECT, scoped) and _readers(fake, ELSEWHERE, scoped)
    _write(contract, tmp_path, fake.endpoint)
    assert _plan(tmp_path, tofu_env)["summary"] == {"add": 0, "change": 0, "remove": 0}

    _first, back, _again = _followed(_in_projects(PROJECT, scoped=scoped), tmp_path, fake, tofu_env)
    assert old in back.moved.values()
    _apply(tmp_path, tofu_env)
    assert _readers(fake, PROJECT, scoped)


def _filtered(contract: Dict[str, Any], names: Any) -> Dict[str, Any]:
    """The contract with a row filter of that name on each table, or none for ``None``."""
    for exposure, name in zip(contract["exposes"], names, strict=True):
        rules = exposure["policy"]["authz"]["rowFilters"]
        exposure["policy"]["authz"]["rowFilters"] = [{**r, "name": name} for r in rules if name]
    return contract


@pytest.mark.parametrize("filters", [("main", "main"), ("main", None), ("main", "other")])
@pytest.mark.parametrize("by_hand", [False, True], ids=["without the commands", "with them"])
def test_a_plain_apply_of_the_generated_module_destroys_nothing(
    tmp_path, fake, tofu_env, capsys, by_hand, filters  # noqa: F811
):
    work = tmp_path / "work"
    _live(_contract("adults", governed=True), work, fake, tofu_env)
    rules = _policies(fake, "adults")

    contract = _filtered(_contract("adults", "children", governed=True), filters)
    # what the schema, which the command asks first, needs beside it
    owner = {"team": "library", "email": "desk@library.example"}
    contract.update(kind="DataProduct", name="Loans", metadata={"layer": "Gold", "owner": owner})
    for exposure in contract["exposes"]:
        exposure["kind"] = "table"
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(json.dumps(contract), encoding="utf-8")
    args = argparse.Namespace(
        contract=str(path), provider="auto", out=str(tmp_path / "out"), env=None,
        validate=False, shadow=False, allow_empty=False,
    )  # fmt: skip
    assert generate_iac.run(args, logging.getLogger("test.table_keys")) == 0
    (work / "main.tf.json").write_text((tmp_path / "out" / "main.tf.json").read_text())
    if by_hand:
        shown = capsys.readouterr().out
        for kind, old in (
            ("google_bigquery_table", "library_loans"),
            ("terraform_data", "library_loans_partitioning"),
            ("google_bigquery_row_access_policy", "library_loans_main"),
        ):
            (command,) = {
                line.strip()
                for line in shown.splitlines()
                if f"state mv {kind}.{old} " in line and "adults" in line
            }
            argv = command.split()[1:]
            done = runner._run(argv, workdir=str(work), env=tofu_env, command="state")
            assert done.ok, done.stderr

    plan = _plan(work, tofu_env)
    assert not [a for a in _destroyed(plan) if a.startswith("google_")], _destroyed(plan)
    done = runner.tofu_apply(str(work), plan_file="tfplan", env=tofu_env)
    assert done.ok is by_hand, done.stderr  # else BigQuery has the table already
    assert _deletes(fake, "adults") == []
    assert rules and _policies(fake, "adults") == rules
