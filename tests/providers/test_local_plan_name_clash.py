# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An expose named like an input table is refused at plan, and a cycle is never run.

An expose whose id equals a loaded input table got a ``materialize`` action with the same
``resource_id`` as that table's ``load_data``. The plan logged "Dependency cycle detected" and ran
the leftover actions in the order of a set, so one contract gave a different outcome on each run
(``fluid validate`` said Valid). The clash is now a named plan error, and a cycle left after the
sort raises instead of returning an arbitrary order.
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.providers.local.planner import (
    LocalPlanError,
    _topological_sort,
    plan_actions,
)

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]

CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.7",
    "kind": "DataProduct",
    "id": "library.members",
    "name": "Members",
    "description": "Library members",
    "domain": "Library",
    "metadata": {"layer": "Bronze", "owner": {"team": "lib", "email": "lib@library.org"}},
    "builds": [
        {
            "id": "members_build",
            "description": "build",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {
                "sql": "SELECT member_id, name FROM members_raw",
                "parameters": {
                    "inputs": [{"name": "members_raw", "path": "members.csv", "format": "csv"}]
                },
            },
            "outputs": ["members"],
        }
    ],
    "exposes": [
        {
            "exposeId": "members",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "runtime/out/members.csv"},
            },
            "contract": {
                "schema": [
                    {"name": "member_id", "type": "INTEGER"},
                    {"name": "name", "type": "VARCHAR"},
                ]
            },
        },
        {
            "exposeId": "members_raw",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "runtime/out/raw_copy.csv"},
            },
            "contract": {
                "schema": [
                    {"name": "member_id", "type": "INTEGER"},
                    {"name": "name", "type": "VARCHAR"},
                ]
            },
        },
    ],
}


def _without_the_clash() -> Dict[str, Any]:
    fixed = copy.deepcopy(CONTRACT)
    fixed["exposes"][1]["exposeId"] = "members_copy"
    fixed["builds"].append(
        {
            "id": "copy_build",
            "description": "copy",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {
                "sql": "SELECT member_id, name FROM members_raw",
                "parameters": {
                    "inputs": [{"name": "members_raw", "path": "members.csv", "format": "csv"}]
                },
            },
            "outputs": ["members_copy"],
        }
    )
    return fixed


class TestAnExposeNamedLikeAnInputIsACopyWithItsOwnAction:
    def test_each_action_has_its_own_resource_id(self) -> None:
        actions = plan_actions(copy.deepcopy(CONTRACT))
        ids = [a["resource_id"] for a in actions]
        assert len(ids) == len(set(ids)), ids
        copied = next(
            a
            for a in actions
            if a["op"] == "materialize" and a["payload"]["path"].endswith("raw_copy.csv")
        )
        assert copied["resource_id"] == "members_raw__expose"
        assert copied["payload"]["expose_id"] == "members_raw"
        assert copied["depends_on"] == ["members_raw"]

    def test_the_input_is_loaded_before_the_copy_is_written(self) -> None:
        actions = plan_actions(copy.deepcopy(CONTRACT))
        ids = [a["resource_id"] for a in actions]
        assert ids.index("members_raw") < ids.index("members_raw__expose")

    def test_the_plan_is_the_same_every_time(self) -> None:
        plans = {
            tuple((a["op"], a["resource_id"]) for a in plan_actions(copy.deepcopy(CONTRACT)))
            for _ in range(12)
        }
        assert len(plans) == 1

    def test_a_name_that_clashes_with_nothing_keeps_its_id(self) -> None:
        actions = plan_actions(_without_the_clash())
        assert {a["resource_id"] for a in actions if a["op"] == "materialize"} == {
            "members",
            "members_copy",
        }
        assert not any("expose_id" in a["payload"] for a in actions)


class TestACycleIsNeverRun:
    def test_a_cycle_raises_with_its_members_sorted(self) -> None:
        actions = [{"resource_id": rid, "op": "execute_sql"} for rid in ("b", "a", "c")]
        deps = {"a": {"b"}, "b": {"a"}, "c": set()}
        with pytest.raises(LocalPlanError) as caught:
            _topological_sort(actions, deps, None)
        assert caught.value.code == "plan_dependency_cycle"
        assert caught.value.extras["actions"] == ["a", "b"]

    def test_an_acyclic_plan_still_sorts(self) -> None:
        actions = [{"resource_id": rid, "op": "x"} for rid in ("a", "b")]
        got = _topological_sort(actions, {"a": {"b"}, "b": set()}, None)
        assert [a["resource_id"] for a in got] == ["b", "a"]


def _fluid(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_REPO_ROOT), env.get("PYTHONPATH")]))
    env["COLUMNS"] = "200"
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


@pytest.mark.integration
def test_apply_gives_one_outcome_on_every_run(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    (tmp_path / "members.csv").write_text("member_id,name\n1,Ann\n2,Bo\n", encoding="utf-8")
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(CONTRACT), encoding="utf-8")
    outcomes = set()
    for _ in range(6):
        shutil.rmtree(tmp_path / "runtime", ignore_errors=True)
        shutil.rmtree(tmp_path / ".fluid", ignore_errors=True)
        res = _fluid("apply", "contract.fluid.yaml", "--yes", cwd=tmp_path)
        text = res.stdout + res.stderr
        assert "Dependency cycle detected" not in text
        assert "does not exist" not in text
        out = tmp_path / "runtime" / "out"
        outcomes.add(
            (
                res.returncode,
                (out / "members.csv").read_text("utf-8"),
                (out / "raw_copy.csv").read_text("utf-8"),
            )
        )
    assert len(outcomes) == 1, outcomes
    ((rc, members, raw),) = outcomes
    assert rc == 0
    assert "Ann" in members and "Ann" in raw


@pytest.mark.integration
def test_the_renamed_contract_applies_every_time(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    (tmp_path / "members.csv").write_text("member_id,name\n1,Ann\n2,Bo\n", encoding="utf-8")
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_without_the_clash()), encoding="utf-8"
    )
    for _ in range(3):
        res = _fluid("apply", "contract.fluid.yaml", "--yes", cwd=tmp_path)
        assert res.returncode == 0, res.stdout + res.stderr


class TestTheRenamedActionStaysTheExposeEverywhereItIsRead:
    def test_a_name_that_is_taken_twice_is_refused_naming_both(self) -> None:
        contract = copy.deepcopy(CONTRACT)
        contract["builds"][0]["properties"]["parameters"]["inputs"].append(
            {"name": "members_raw__expose", "path": "members.csv", "format": "csv"}
        )
        with pytest.raises(LocalPlanError) as caught:
            plan_actions(contract)
        err = caught.value
        assert err.code == "plan_resource_id_collides"
        assert "'members_raw'" in err.what and "'members_raw__expose'" in err.what
        assert "Rename" in err.fix

    def test_the_diff_report_still_names_the_expose(self) -> None:
        from fluid_build.cli.diff import _extract_resource_ids

        ids = _extract_resource_ids(plan_actions(copy.deepcopy(CONTRACT)))
        assert "file:members_raw" in ids and "table:members_raw" in ids
        assert not [i for i in ids if "__expose" in i]

    def test_the_masking_of_a_copy_is_found_by_its_expose_id(self) -> None:
        contract = copy.deepcopy(CONTRACT)
        contract["exposes"][1]["policy"] = {
            "privacy": {"masking": [{"column": "name", "strategy": "hash"}]}
        }
        copied = next(
            a
            for a in plan_actions(contract)
            if a["op"] == "materialize" and a["resource_id"] == "members_raw__expose"
        )
        assert copied["payload"]["expose_id"] == "members_raw"
        assert copied["payload"]["masking"] == [{"column": "name", "strategy": "hash"}]

    def test_the_build_runners_run_record_names_the_expose_not_an_action(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The DuckDB landing never sees a plan action id: its run record facets carry the
        # contract's exposeId, which is what verify's masking evidence matches against.
        from tests.build_runners import test_duckdb_masking_at_landing as landing

        monkeypatch.setenv(landing.m.DEFAULT_SALT_ENV, landing.SALT)
        monkeypatch.setenv(landing.m.DEFAULT_TOKENIZATION_KEY_ENV, landing.TOKEN_KEY)
        monkeypatch.setenv(landing.m.DEFAULT_ENCRYPTION_KEY_ENV, landing.AES_KEY_B64)
        contract = landing._contract(tmp_path, landing.DEFAULT_RULES)
        rc, record = landing._run(tmp_path, contract)
        assert rc == 0, record
        assert record["facets"]["masking"]["expose"] == "subs"
        assert set(record["facets"]["landed"]["destinations"]) == {"subs"}
        assert "__expose" not in str(record["facets"])


@pytest.mark.integration
def test_a_plan_file_made_before_the_change_still_applies(tmp_path: Path) -> None:
    """A built plan holds the contract's abstract actions, never the local planner's ids."""
    pytest.importorskip("duckdb")
    (tmp_path / "members.csv").write_text("member_id,name\n1,Ann\n2,Bo\n", encoding="utf-8")
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(CONTRACT), encoding="utf-8")
    made = _fluid("plan", "contract.fluid.yaml", "--out", "runtime/plan.json", cwd=tmp_path)
    assert made.returncode == 0, made.stdout + made.stderr
    assert "__expose" not in (tmp_path / "runtime" / "plan.json").read_text("utf-8")
    res = _fluid("apply", "runtime/plan.json", "--yes", cwd=tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert (tmp_path / "runtime" / "out" / "raw_copy.csv").is_file()
