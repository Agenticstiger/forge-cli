# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A plan made straight from a contract file binds the dbt code its builds run.

Real ``fluid plan`` and ``fluid apply`` runs through the parser, with a DuckDB
dbt workspace and a dbt stub that records each run (the bundle route's twin is
``test_bundle_dbt_project_binding.py``):

* ``fluid plan contract.fluid.yaml`` records each file dbt reads
  (``dbtProjects``) and never fails over a project it cannot bind;
* ``fluid apply plan.json`` refuses a changed, added, removed, missing or
  unbound project before dbt starts, naming paths only;
* the dbt runner re-checks the directory it runs, and the binding ends with the apply.
"""

from __future__ import annotations

import json
import logging
import stat
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import build_parser
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import (
    compute_content_digest,
    compute_plan_digest,
    inject_digests,
)

LOG = logging.getLogger("test.plan_dbt_project_binding")

CONTRACT = """\
fluidVersion: "0.7.5"
kind: DataProduct
id: demo.orders_dbt
name: Orders (dbt)
description: A dbt build whose project the plan binds.
domain: Demo
metadata:
  layer: Silver
  owner: {team: data-platform, email: data-platform@acme-corp.io}
builds:
  - id: transform
    description: Orders model.
    pattern: hybrid-reference
    engine: dbt-duckdb
    repository: ./dbt
    properties:
      model: orders
    execution:
      trigger: {type: manual}
      runtime: {platform: local}
    outputs: [orders]
exposes:
  - exposeId: orders
    kind: table
    binding:
      platform: local
      format: parquet
      location: {path: ./out/orders.parquet}
    contract:
      schema:
        - {name: id, type: INTEGER, required: true}
        - {name: amount, type: DOUBLE, required: false}
"""

NO_DBT_CONTRACT = CONTRACT.split("builds:")[0] + "exposes:" + CONTRACT.split("exposes:")[1]

DBT_FILES = {
    "dbt_project.yml": "name: orders_dbt\nversion: '1.0.0'\nprofile: orders_dbt\n",
    "models/orders.sql": "select 1 as id, 9.5 as amount\n",
    "macros/cents.sql": "{% macro cents(x) %}({{ x }} * 100){% endmacro %}\n",
    "seeds/rates.csv": "code,rate\nEUR,1\n",
}


def _write(root: Path, files: Dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    monkeypatch.delenv("DBT_PROFILES_DIR", raising=False)
    (tmp_path / "contract.fluid.yaml").write_text(CONTRACT, encoding="utf-8")
    _write(tmp_path / "dbt", DBT_FILES)
    (tmp_path / "runtime").mkdir()
    stub = tmp_path / "bin" / "dbt"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\necho "$@" >> "$FLUID_TEST_DBT_RUNS"\nexit 0\n', encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("DBT_EXECUTABLE", str(stub))
    monkeypatch.setenv("FLUID_TEST_DBT_RUNS", str(tmp_path / "dbt_runs.log"))
    return tmp_path


def _fluid(*argv: str) -> int:
    args = build_parser().parse_args(list(argv))
    return args.func(args, LOG)


def _plan(contract: str = "contract.fluid.yaml") -> Dict[str, Any]:
    out = "runtime/plan.json"
    assert _fluid("plan", contract, "--mode", "amend-and-build", "--out", out) == 0
    return json.loads(Path(out).read_text(encoding="utf-8"))


def _apply(*extra: str) -> int:
    return _fluid("apply", "runtime/plan.json", "--mode", "amend-and-build", "--yes", *extra)


def _dbt_runs(ws: Path) -> List[str]:
    log = ws / "dbt_runs.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _refused(event: str) -> CLIError:
    with pytest.raises(CLIError) as exc:
        _apply()
    assert exc.value.event == event
    return exc.value


class TestPlanRecordsTheTree:
    def test_each_file_dbt_reads_is_recorded(self, ws: Path) -> None:
        plan = _plan()
        assert plan["bindingMode"] == "raw"
        record = plan["dbtProjects"]["transform"]
        assert sorted(record["files"]) == sorted(DBT_FILES)
        assert record["digest"].startswith("sha256:")

    def test_the_plan_says_what_it_bound(
        self, ws: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _plan()
        assert "dbt project bound: transform (4 files" in capsys.readouterr().out

    def test_a_contract_with_no_dbt_build_has_the_keys_it_had(self, ws: Path) -> None:
        (ws / "plain.fluid.yaml").write_text(NO_DBT_CONTRACT, encoding="utf-8")
        plan = _plan("plain.fluid.yaml")
        assert "dbtProjects" not in plan
        assert plan["bindingMode"] == "raw"
        assert _apply() == 0


class TestApplyChecksTheCheckout:
    def test_an_unchanged_checkout_runs_dbt(self, ws: Path) -> None:
        _plan()
        assert _apply() == 0
        assert len(_dbt_runs(ws)) == 1

    def test_a_model_edited_after_the_plan_is_refused_before_dbt(self, ws: Path) -> None:
        _plan()
        (ws / "dbt" / "models" / "orders.sql").write_text("select 2", encoding="utf-8")
        exc = _refused("apply_plan_digest_dbt_project_changed")
        assert exc.context["kind"] == "dbt-project-changed"
        message = exc.context["error"]
        assert "changed since fluid plan" in message and "changed models/orders.sql" in message
        assert "Re-run ``fluid plan``" in message
        assert _dbt_runs(ws) == []

    def test_an_added_model_is_refused_naming_it(self, ws: Path) -> None:
        _plan()
        (ws / "dbt" / "models" / "new.sql").write_text("select 3", encoding="utf-8")
        exc = _refused("apply_plan_digest_dbt_project_changed")
        assert "added models/new.sql" in exc.context["error"]
        assert _dbt_runs(ws) == []

    def test_a_removed_macro_is_refused_naming_it(self, ws: Path) -> None:
        _plan()
        (ws / "dbt" / "macros" / "cents.sql").unlink()
        exc = _refused("apply_plan_digest_dbt_project_changed")
        assert "removed macros/cents.sql" in exc.context["error"]

    def test_a_file_dbt_never_reads_may_change(self, ws: Path) -> None:
        _plan()
        (ws / "dbt" / "profiles.yml").write_text("rotated: true\n", encoding="utf-8")
        (ws / "dbt" / "target").mkdir()
        (ws / "dbt" / "target" / "manifest.json").write_text("{}", encoding="utf-8")
        assert _apply() == 0

    def test_a_project_removed_after_the_plan_is_missing(self, ws: Path) -> None:
        _plan()
        (ws / "dbt" / "dbt_project.yml").unlink()
        exc = _refused("apply_plan_digest_dbt_project_missing")
        assert exc.context["kind"] == "dbt-project-missing"
        assert "build 'transform': no dbt_project.yml for repository './dbt'" in (
            exc.context["error"]
        )
        assert "Run ``fluid apply`` in the checkout ``fluid plan`` ran in" in exc.context["error"]
        assert _dbt_runs(ws) == []

    def test_a_plan_applied_from_another_checkout_is_missing(self, ws: Path) -> None:
        _plan()
        (ws / "contract.fluid.yaml").rename(ws / "moved.fluid.yaml")
        exc = _refused("apply_plan_digest_dbt_project_missing")
        assert "the checkout to check it against cannot be found: plan.json" in (
            exc.context["error"]
        )

    def test_a_plan_from_an_older_fluid_is_unbound(self, ws: Path) -> None:
        plan = _plan()
        del plan["dbtProjects"]
        plan = inject_digests(plan, force=True)
        assert "dbtProjects" not in plan
        Path("runtime/plan.json").write_text(json.dumps(plan), encoding="utf-8")
        exc = _refused("apply_plan_digest_dbt_project_unbound")
        assert exc.context["kind"] == "dbt-project-unbound"
        assert "binds no dbt project for build 'transform'" in exc.context["error"]
        assert "Re-run ``fluid plan`` and apply that plan." in exc.context["error"]
        assert _dbt_runs(ws) == []

    def test_a_record_for_a_build_the_contract_lacks_is_refused(self, ws: Path) -> None:
        plan = _plan()
        plan["dbtProjects"]["ghost"] = dict(plan["dbtProjects"]["transform"])
        plan["contentDigest"] = compute_content_digest(plan)
        plan["planDigest"] = compute_plan_digest(plan)
        Path("runtime/plan.json").write_text(json.dumps(plan), encoding="utf-8")
        exc = _refused("apply_plan_digest_dbt_project_changed")
        assert "binds a dbt project for build 'ghost', which is not a dbt build" in (
            exc.context["error"]
        )

    def test_a_record_edited_without_resigning_is_plan_tamper(self, ws: Path) -> None:
        plan = _plan()
        plan["dbtProjects"]["transform"]["files"]["models/orders.sql"] = "sha256:0"
        Path("runtime/plan.json").write_text(json.dumps(plan), encoding="utf-8")
        _refused("apply_plan_digest_plan_tamper")


class TestAPlanMadeWhereTheProjectIsNot:
    def _plan_elsewhere(self, ws: Path, caplog: pytest.LogCaptureFixture) -> None:
        empty = ws / "elsewhere"
        empty.mkdir()
        (empty / "contract.fluid.yaml").write_text(CONTRACT, encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            assert (
                _fluid(
                    "plan",
                    str(empty / "contract.fluid.yaml"),
                    "--mode",
                    "amend-and-build",
                    "--out",
                    "runtime/plan.json",
                )
                == 0
            )

    def test_plan_succeeds_with_a_warning_and_apply_quotes_the_reason(
        self, ws: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._plan_elsewhere(ws, caplog)
        warnings = [r.getMessage() for r in caplog.records if "dbt project" in r.getMessage()]
        assert len(warnings) == 1
        assert "'transform'" in warnings[0] and "fluid apply of this plan will refuse" in (
            warnings[0]
        )
        entry = json.loads(Path("runtime/plan.json").read_text("utf-8"))["dbtProjects"]
        assert list(entry["transform"]) == ["unbound"]
        exc = _refused("apply_plan_digest_dbt_project_unbound")
        reason = entry["transform"]["unbound"]
        assert "fluid plan could not bind the dbt project of build 'transform'" in (
            exc.context["error"]
        )
        assert reason in exc.context["error"]
        assert "no dbt_project.yml" in reason
        assert _dbt_runs(ws) == []

    def test_the_waiver_skips_the_check_and_says_so(
        self, ws: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._plan_elsewhere(ws, caplog)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            _apply("--no-verify-plan-binding")
        assert "plan-binding verification was SKIPPED" in caplog.text


class TestADryRunWarnsInsteadOfRefusing:
    """A dry run runs no dbt, and the journey makes the dbt project after the plan."""

    def _dry(self) -> int:
        # The builds still skip a dbt project that is not there (a separate gate).
        return _apply("--dry-run", "--allow-skipped-builds")

    def test_a_plan_made_where_the_project_is_not_warns(
        self, ws: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        TestAPlanMadeWhereTheProjectIsNot()._plan_elsewhere(ws, caplog)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert self._dry() == 0
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "dbt-project-unbound" in text
        assert "real apply" in text and "fluid plan" in text
        assert _dbt_runs(ws) == []

    def test_a_model_edited_after_the_plan_warns_naming_the_file(
        self, ws: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _plan()
        (ws / "dbt" / "models" / "orders.sql").write_text("select 2", encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            assert self._dry() == 0
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "dbt-project-changed" in text and "models/orders.sql" in text
        assert _dbt_runs(ws) == []

    def test_the_same_plans_are_still_refused_for_real(
        self, ws: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        TestAPlanMadeWhereTheProjectIsNot()._plan_elsewhere(ws, caplog)
        _refused("apply_plan_digest_dbt_project_unbound")

    def test_a_tampered_plan_is_refused_even_in_a_dry_run(self, ws: Path) -> None:
        plan = _plan()
        plan["dbtProjects"]["transform"]["files"]["models/orders.sql"] = "sha256:0"
        Path("runtime/plan.json").write_text(json.dumps(plan), encoding="utf-8")
        with pytest.raises(CLIError) as exc:
            self._dry()
        assert exc.value.event == "apply_plan_digest_plan_tamper"


class TestTheRunnerRechecks:
    def test_a_file_changed_after_the_gate_is_refused_by_the_runner(
        self, ws: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import apply as apply_mod

        _plan()
        gate = apply_mod._bind_plan_dbt_projects

        def gate_then_edit(*args: Any, **kwargs: Any) -> None:
            gate(*args, **kwargs)
            (ws / "dbt" / "models" / "orders.sql").write_text("select 2", encoding="utf-8")

        monkeypatch.setattr(apply_mod, "_bind_plan_dbt_projects", gate_then_edit)
        exc = _refused("apply_plan_digest_dbt_project_changed")
        assert exc.context["kind"] == "dbt-project-changed"
        assert "changed since fluid plan bound it" in exc.context["error"]
        assert "dbt did not run" in exc.context["error"]
        assert _dbt_runs(ws) == []

    def test_a_build_the_plan_does_not_bind_is_refused(self, ws: Path) -> None:
        from fluid_build.build_runners.dbt.project_files import (
            BoundProject,
            reset_bound_projects,
            set_bound_projects,
        )
        from fluid_build.build_runners.dbt.runner import _check_bound_project

        other = BoundProject(build_id="other", files={}, bundle="plan.json", source="plan")
        token = set_bound_projects({"other": other})
        try:
            with pytest.raises(CLIError) as exc:
                _check_bound_project("transform", ws / "dbt")
        finally:
            reset_bound_projects(token)
        assert exc.value.event == "apply_plan_digest_dbt_project_unbound"
        assert "does not bind" in exc.value.context["error"]

    @pytest.mark.parametrize("ignore_hidden", [True, False])
    def test_the_runner_reads_the_project_as_its_record_was_made(
        self, ws: Path, ignore_hidden: bool
    ) -> None:
        """A record made without hidden files (a Databricks job's upload) is checked the
        same way: a file in a hidden directory is no difference then, and refused otherwise."""
        from fluid_build.build_runners.dbt.project_files import (
            BoundProject,
            file_digests,
            read_project_files,
            reset_bound_projects,
            set_bound_projects,
        )
        from fluid_build.build_runners.dbt.runner import _check_bound_project

        project = ws / "dbt"
        files = file_digests(read_project_files(project))
        _write(project, {"models/.scratch/draft.sql": "select 2 as id\n"})
        bound = BoundProject(
            build_id="transform",
            files=files,
            bundle="plan.json",
            source="plan",
            ignore_hidden=ignore_hidden,
        )
        token = set_bound_projects({"transform": bound})
        try:
            if ignore_hidden:
                _check_bound_project("transform", project)
                return
            with pytest.raises(CLIError) as exc:
                _check_bound_project("transform", project)
        finally:
            reset_bound_projects(token)
        assert exc.value.event == "apply_plan_digest_dbt_project_changed"
        assert "models/.scratch/draft.sql" in exc.value.context["error"]

    def test_the_binding_ends_with_the_apply(self, ws: Path) -> None:
        from fluid_build.build_runners.dbt.project_files import binding_active, bound_project

        _plan()
        assert _apply() == 0
        assert bound_project("transform") is None
        assert not binding_active()


def _resign(plan: Dict[str, Any]) -> None:
    plan = inject_digests(plan, force=True)
    Path("runtime/plan.json").write_text(json.dumps(plan), encoding="utf-8")


class TestTheGateItself:
    def test_the_gate_refuses_before_the_apply_starts_any_build(self, ws: Path) -> None:
        """The refusal comes from ``fluid apply``'s own comparison, not the dbt runner's
        re-check: its message is the gate's, and no dbt run or run record exists."""
        _plan()
        (ws / "dbt" / "models" / "orders.sql").write_text("select 2", encoding="utf-8")
        exc = _refused("apply_plan_digest_dbt_project_changed")
        message = exc.context["error"]
        assert "changed since fluid plan:" in message
        assert "dbt did not run" not in message
        assert _dbt_runs(ws) == []
        assert not list((ws / ".fluid").rglob("runtime/*"))

    def test_a_digest_that_is_not_the_root_of_its_files_is_unbound(self, ws: Path) -> None:
        plan = _plan()
        plan["dbtProjects"]["transform"]["digest"] = "sha256:" + "0" * 64
        _resign(plan)
        exc = _refused("apply_plan_digest_dbt_project_unbound")
        assert "not a file list with its digest" in exc.context["error"]
        assert _dbt_runs(ws) == []


class TestABuildWithNoId:
    def test_plan_warns_and_apply_refuses(self, ws: Path, caplog: pytest.LogCaptureFixture) -> None:
        nameless = CONTRACT.replace("  - id: transform\n    description", "  - description")
        assert nameless != CONTRACT
        (ws / "contract.fluid.yaml").write_text(nameless, encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            plan = _plan()
        assert "dbtProjects" not in plan
        assert "builds[0]: a dbt build needs an id for fluid plan to bind its project" in (
            caplog.text
        )
        exc = _refused("apply_plan_digest_dbt_project_unbound")
        assert "builds[0] is a dbt build with no id, so plan.json cannot bind its project" in (
            exc.context["error"]
        )
        assert _dbt_runs(ws) == []


class TestTheRecordNamesNoAbsolutePath:
    def test_two_plans_of_one_contract_in_two_directories_agree(
        self, ws: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        plans = []
        for name in ("one", "two"):
            where = ws / name
            where.mkdir()
            (where / "contract.fluid.yaml").write_text(CONTRACT, encoding="utf-8")
            out = f"runtime/{name}.json"
            assert (
                _fluid(
                    "plan",
                    str(where / "contract.fluid.yaml"),
                    "--mode",
                    "amend-and-build",
                    "--out",
                    out,
                )
                == 0
            )
            plan = json.loads(Path(out).read_text(encoding="utf-8"))
            assert list(plan["dbtProjects"]["transform"]) == ["unbound"]
            assert str(where) not in json.dumps(plan["dbtProjects"])
            assert str(ws) not in json.dumps(plan["dbtProjects"])
            plan["contract_metadata"]["source_path"] = "/masked/contract.fluid.yaml"
            plan["generated_at"] = 1.0
            plans.append(inject_digests(plan, force=True))
        assert plans[0]["dbtProjects"] == plans[1]["dbtProjects"]
        assert plans[0]["planDigest"] == plans[1]["planDigest"]
        reason = plans[0]["dbtProjects"]["transform"]["unbound"]
        assert "fluid plan binds the dbt project a build runs" in reason
        assert "bundle" not in reason


class TestPlanNeverFailsOverAProject:
    def test_a_symbolic_link_loop(self, ws: Path) -> None:
        import os

        os.symlink("loop", ws / "loop")
        text = CONTRACT.replace("repository: ./dbt", "repository: ./loop")
        (ws / "contract.fluid.yaml").write_text(text, encoding="utf-8")
        plan = _plan()
        reason = plan["dbtProjects"]["transform"]["unbound"]
        # Python 3.13 and later meet the loop while the repository path is looked up, earlier
        # versions when the project is read: the plan is written and the build unbound either way.
        assert reason.startswith(
            ("its dbt project could not be read (", "repository './loop' is not a usable path (")
        )
        assert str(ws) not in reason

    def test_a_directory_that_cannot_be_entered(self, ws: Path) -> None:
        import os

        if os.geteuid() == 0:
            pytest.skip("root enters any directory")
        (ws / "dbt").chmod(0o644)
        try:
            plan = _plan()
        finally:
            (ws / "dbt").chmod(0o755)
        assert list(plan["dbtProjects"]["transform"]) == ["unbound"]
        assert str(ws) not in plan["dbtProjects"]["transform"]["unbound"]


class TestHiddenFilesInTheGate:
    """A Databricks job's upload leaves a hidden dbt file out, so the gate does not refuse it."""

    def _gate(self, ws: Path, platform: str) -> None:
        import yaml

        from fluid_build.cli.apply import _bind_plan_dbt_projects
        from fluid_build.forge.core.plan_digest import inject_digests as _inject

        contract = yaml.safe_load(CONTRACT)
        contract["builds"][0]["execution"]["runtime"]["platform"] = platform
        scratch = ws / "dbt" / "models" / ".scratch"
        scratch.mkdir()
        (scratch / "old.sql").write_text("select 0\n", encoding="utf-8")
        from fluid_build.build_runners.dbt.project_files import collect_plan_projects

        record = collect_plan_projects(contract, ws / "contract.fluid.yaml")
        plan = _inject({"contract": contract, "dbtProjects": record})
        if platform == "local":
            assert list(record["transform"]) == ["unbound"]
        else:
            assert "files" in record["transform"]
        _bind_plan_dbt_projects(plan, lambda: (ws / "contract.fluid.yaml", ""))

    def test_a_databricks_job_build_passes(self, ws: Path) -> None:
        from fluid_build.build_runners.dbt.project_files import (
            reset_bound_projects,
            set_bound_projects,
        )

        token = set_bound_projects(None)
        try:
            self._gate(ws, "databricks")
        finally:
            reset_bound_projects(token)

    def test_a_local_build_is_refused(self, ws: Path) -> None:
        from fluid_build.forge.core.plan_digest import PlanBindingError

        with pytest.raises(PlanBindingError) as exc:
            self._gate(ws, "local")
        assert exc.value.kind == "dbt-project-unbound"
