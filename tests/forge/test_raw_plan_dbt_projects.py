# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The dbt projects a plan made straight from a contract file binds.

``collect_plan_projects`` reads each dbt build's project in the checkout the way
``fluid bundle`` reads it, and records what it cannot bind as an ``unbound``
entry instead of failing: ``fluid plan`` never fails over a project, and
``fluid apply`` refuses the plan later. ``inject_digests`` keeps such a record
on a plan with no bundle, and ``verify_plan_binding`` accepts it.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.build_runners.dbt import project_files
from fluid_build.build_runners.dbt.project_files import collect_bundle_projects, file_digests
from fluid_build.forge.core.bundle import merkle_root
from fluid_build.forge.core.plan_digest import (
    DBT_PROJECTS_FIELD,
    PlanBindingError,
    compute_plan_digest,
    inject_digests,
    verify_plan_binding,
)

BUILD: Dict[str, Any] = {
    "id": "transform",
    "pattern": "hybrid-reference",
    "engine": "dbt-duckdb",
    "repository": "./dbt",
    "properties": {"model": "orders"},
}

CONTRACT: Dict[str, Any] = {"id": "demo.orders", "builds": [BUILD]}

FILES = {
    "dbt_project.yml": "name: orders_dbt\nversion: '1.0.0'\nprofile: orders_dbt\n",
    "models/orders.sql": "select 1 as id\n",
}


def _checkout(root: Path) -> Path:
    for rel, text in FILES.items():
        path = root / "dbt" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    contract = root / "contract.fluid.yaml"
    contract.write_text("id: demo.orders\n", encoding="utf-8")
    return contract


def _plan() -> Dict[str, Any]:
    return {
        "format_version": "0.7.5",
        "generated_at": 1.0,
        "mode": "amend-and-build",
        "contract": copy.deepcopy(CONTRACT),
        "actions": [],
    }


class TestRecord:
    def test_a_bound_project_is_its_files_and_their_root(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        record = project_files.collect_plan_projects(CONTRACT, contract)
        digests = file_digests({rel: text.encode() for rel, text in FILES.items()})
        assert record == {"transform": {"digest": merkle_root(digests), "files": digests}}

    def test_it_is_the_record_the_bundle_route_makes(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        bundled = collect_bundle_projects(CONTRACT, contract)
        assert project_files.collect_plan_projects(CONTRACT, contract)["transform"][
            "files"
        ] == file_digests(bundled["transform"])

    def test_a_contract_with_no_dbt_build_records_nothing(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        other = {"id": "x", "builds": [{"id": "job", "engine": "python", "pattern": "embedded"}]}
        assert project_files.collect_plan_projects(other, contract) == {}
        assert project_files.collect_plan_projects({"id": "x"}, contract) == {}

    def test_a_build_without_a_string_id_is_left_out(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        nameless = {"id": "x", "builds": [{k: v for k, v in BUILD.items() if k != "id"}]}
        assert project_files.collect_plan_projects(nameless, contract) == {}


class TestUnbound:
    def _unbound(self, contract: Dict[str, Any], path: Path) -> str:
        entry = project_files.collect_plan_projects(contract, path)["transform"]
        assert list(entry) == ["unbound"]
        return entry["unbound"]

    def test_a_missing_project(self, tmp_path: Path) -> None:
        contract = tmp_path / "contract.fluid.yaml"
        contract.write_text("id: demo.orders\n", encoding="utf-8")
        reason = self._unbound(CONTRACT, contract)
        assert "no dbt_project.yml" in reason
        assert str(tmp_path.resolve()) not in reason

    def test_a_templated_repository(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        templated = {"builds": [{**BUILD, "repository": "{{ env.DBT_DIR }}"}]}
        why = self._unbound(templated, contract)
        assert "is a template" in why
        assert "the project's directory, or a Git URL with its ref" in why

    def test_a_symbolic_link(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        (tmp_path / "secret.sql").write_text("select 'secret-body'", encoding="utf-8")
        os.symlink(tmp_path / "secret.sql", tmp_path / "dbt" / "models" / "leak.sql")
        reason = self._unbound(CONTRACT, contract)
        assert "models/leak.sql" in reason and "symbolic link" in reason
        assert "secret-body" not in reason

    def test_two_builds_sharing_an_id(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        twice = {"builds": [BUILD, dict(BUILD)]}
        assert "share the id 'transform'" in self._unbound(twice, contract)

    def test_the_other_builds_are_still_bound(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        two = {"builds": [BUILD, {**BUILD, "id": "other", "repository": "./nowhere"}]}
        record = project_files.collect_plan_projects(two, contract)
        assert "files" in record["transform"]
        assert list(record["other"]) == ["unbound"]

    def test_the_bundle_route_keeps_its_messages(self, tmp_path: Path) -> None:
        from fluid_build.build_runners.dbt.project_files import DbtProjectFilesError

        contract = tmp_path / "contract.fluid.yaml"
        contract.write_text("id: demo.orders\n", encoding="utf-8")
        with pytest.raises(DbtProjectFilesError, match="build 'transform': no dbt_project.yml"):
            collect_bundle_projects(CONTRACT, contract)


class TestPlanDigests:
    def _record(self, tmp_path: Path) -> Dict[str, Any]:
        return project_files.collect_plan_projects(CONTRACT, _checkout(tmp_path))

    def test_a_raw_plan_keeps_its_record(self, tmp_path: Path) -> None:
        record = self._record(tmp_path)
        plan = inject_digests({**_plan(), DBT_PROJECTS_FIELD: record})
        assert plan[DBT_PROJECTS_FIELD] == record
        assert plan["bindingMode"] == "raw"

    def test_a_forced_rebind_keeps_it(self, tmp_path: Path) -> None:
        record = self._record(tmp_path)
        plan = inject_digests({**_plan(), DBT_PROJECTS_FIELD: record})
        again = inject_digests({**plan, "cost_estimate": {}}, force=True)
        assert again[DBT_PROJECTS_FIELD] == record
        assert again["planDigest"] == compute_plan_digest(again)

    def test_the_record_is_under_plan_digest(self, tmp_path: Path) -> None:
        plan = inject_digests({**_plan(), DBT_PROJECTS_FIELD: self._record(tmp_path)})
        edited = copy.deepcopy(plan)
        edited[DBT_PROJECTS_FIELD]["transform"]["files"]["models/orders.sql"] = "sha256:0"
        assert compute_plan_digest(edited) != plan["planDigest"]

    def test_a_raw_plan_with_a_record_verifies(self, tmp_path: Path) -> None:
        plan = inject_digests({**_plan(), DBT_PROJECTS_FIELD: self._record(tmp_path)})
        verify_plan_binding(plan)

    def test_an_edited_record_is_plan_tamper(self, tmp_path: Path) -> None:
        plan = inject_digests({**_plan(), DBT_PROJECTS_FIELD: self._record(tmp_path)})
        plan[DBT_PROJECTS_FIELD]["transform"]["files"]["models/orders.sql"] = "sha256:0"
        with pytest.raises(PlanBindingError) as exc:
            verify_plan_binding(plan)
        assert exc.value.kind == "plan-tamper"

    def test_a_raw_plan_with_none_is_unchanged(self) -> None:
        assert DBT_PROJECTS_FIELD not in inject_digests(_plan())


DATABRICKS_BUILD = {**BUILD, "execution": {"runtime": {"platform": "databricks"}}}


class TestHiddenFiles:
    """A Databricks job's upload leaves hidden files out, so they are not refused;
    a local dbt build still refuses one, as the bundle route does."""

    def _hidden(self, root: Path) -> Path:
        contract = _checkout(root)
        scratch = root / "dbt" / "models" / ".scratch"
        scratch.mkdir()
        (scratch / "old.sql").write_text("select 0\n", encoding="utf-8")
        return contract

    def test_a_databricks_job_build_binds_without_the_hidden_file(self, tmp_path: Path) -> None:
        contract = self._hidden(tmp_path)
        record = project_files.collect_plan_projects({"builds": [DATABRICKS_BUILD]}, contract)
        assert sorted(record["transform"]["files"]) == sorted(FILES)

    def test_a_local_dbt_build_refuses_it(self, tmp_path: Path) -> None:
        contract = self._hidden(tmp_path)
        entry = project_files.collect_plan_projects(CONTRACT, contract)["transform"]
        assert "models/.scratch/old.sql" in entry["unbound"]

    def test_the_gate_compares_the_same_selection(self, tmp_path: Path) -> None:
        self._hidden(tmp_path)
        digests = file_digests({rel: text.encode() for rel, text in FILES.items()})
        project = tmp_path / "dbt"
        assert project_files.check_project(project, digests, ignore_hidden=True) is None
        assert "models/.scratch/old.sql" in (project_files.check_project(project, digests) or "")


class TestNoAbsolutePathInAReason:
    def test_a_missing_project_names_the_repository_as_written(self, tmp_path: Path) -> None:
        contract = tmp_path / "contract.fluid.yaml"
        contract.write_text("id: demo.orders\n", encoding="utf-8")
        reason = project_files.collect_plan_projects(CONTRACT, contract)["transform"]["unbound"]
        assert "'./dbt'" in reason
        assert str(tmp_path.resolve()) not in reason and str(tmp_path) not in reason
        assert "fluid plan binds the dbt project a build runs" in reason

    def test_an_unreadable_dbt_project_yml_names_no_path(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        (tmp_path / "dbt" / "dbt_project.yml").write_text(": : [\n", encoding="utf-8")
        reason = project_files.collect_plan_projects(CONTRACT, contract)["transform"]["unbound"]
        assert str(tmp_path) not in reason


class TestUnnamedBuilds:
    def test_the_builds_with_no_string_id_are_listed(self) -> None:
        nameless = {k: v for k, v in BUILD.items() if k != "id"}
        contract = {"builds": [BUILD, nameless, {**BUILD, "id": 7}]}
        assert project_files.unnamed_dbt_builds(contract) == [1, 2]


EMBEDDED_JOB = {
    **DATABRICKS_BUILD,
    "pattern": "embedded-logic",
    "properties": {"sql": "select 1", "model": "orders"},
}


class TestADatabricksJobUploadsWhateverItsPattern:
    """The job's upload reads the on-disk project of every Databricks job build, so
    the plan and the bundle bind it whatever its pattern or inline SQL."""

    def test_the_plan_records_it(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        record = project_files.collect_plan_projects({"builds": [EMBEDDED_JOB]}, contract)
        assert sorted(record["transform"]["files"]) == sorted(FILES)

    def test_a_local_embedded_sql_build_is_still_not_bound(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        local = {**BUILD, "pattern": "embedded-logic", "properties": {"sql": "select 1"}}
        assert project_files.collect_plan_projects({"builds": [local]}, contract) == {}

    def test_a_git_repository_is_not_bound(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        git = {**EMBEDDED_JOB, "repository": "https://github.com/o/r?tag=v1"}
        assert project_files.collect_plan_projects({"builds": [git]}, contract) == {}

    def test_an_unnamed_one_is_listed(self) -> None:
        nameless = {k: v for k, v in EMBEDDED_JOB.items() if k != "id"}
        assert project_files.unnamed_dbt_builds({"builds": [nameless]}) == [0]

    def test_the_bundle_packs_it(self, tmp_path: Path) -> None:
        contract = _checkout(tmp_path)
        packed = project_files.collect_bundle_projects({"builds": [EMBEDDED_JOB]}, contract)
        assert sorted(packed["transform"]) == sorted(FILES)

    def test_an_edit_after_the_plan_is_refused_by_the_gate(self, tmp_path: Path) -> None:
        from fluid_build.cli.apply import _bind_plan_dbt_projects

        contract = {"id": "x", "builds": [EMBEDDED_JOB]}
        path = _checkout(tmp_path)
        plan = inject_digests(
            {
                "contract": contract,
                DBT_PROJECTS_FIELD: project_files.collect_plan_projects(contract, path),
            }
        )
        (tmp_path / "dbt" / "models" / "orders.sql").write_text("select 2\n", encoding="utf-8")
        with pytest.raises(PlanBindingError) as exc:
            _bind_plan_dbt_projects(plan, lambda: (path, ""))
        assert exc.value.kind == "dbt-project-changed"
        assert "changed models/orders.sql" in str(exc.value)


class TestAFifoNamedDbtProjectYml:
    def test_planning_returns_instead_of_hanging(self, tmp_path: Path) -> None:
        import threading

        if not hasattr(os, "mkfifo"):
            pytest.skip("no FIFOs here")
        contract = _checkout(tmp_path)
        (tmp_path / "dbt" / "dbt_project.yml").unlink()
        os.mkfifo(tmp_path / "dbt" / "dbt_project.yml")

        result: Dict[str, Any] = {}

        def plan() -> None:
            result.update(project_files.collect_plan_projects(CONTRACT, contract))

        worker = threading.Thread(target=plan, daemon=True)
        worker.start()
        worker.join(30)
        assert not worker.is_alive(), "fluid plan hangs on a FIFO named dbt_project.yml"
        assert list(result["transform"]) == ["unbound"]
