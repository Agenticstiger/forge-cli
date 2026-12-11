# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``taskRunner.release`` and ``--task-release DIR``: a DAG whose build tasks apply from a sealed
release.

The apply task of a container or pod runs ``fluid apply <release> --env E --mode amend-and-build
--build-id B --yes``, and a verify task (``fluid runs verify-release <release>``) gates it. The
release is a path inside the image. The same plan reaches ``fluid generate schedule`` and ``fluid
generate artifacts --emit schedule``, and every refusal comes before anything is written.
"""

from __future__ import annotations

import argparse
import ast
import copy
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.cli._common import CLIError
from fluid_build.schedulers.airflow import _container, fluid_apply
from tests.schedulers.fluid_apply_fixtures import CASES, GRAPH_CASES
from tests.schedulers.test_fluid_apply_container import (
    GOLDEN,
    IMAGE,
    _load,
    _runner,
    _template_fields_hold_no_braces,
)
from tests.schedulers.test_task_runner_contract import (
    ALLOW,
    FLAGS,
    _artifacts,
    _dags,
    _project,
    _schedule,
    _tree,
    _two_builds,
)

pytestmark = pytest.mark.unit

RELEASE = "/release"
ENV = CASES["demo_env_aws"][1]
PATH = CASES["demo_env_aws"][2]


@pytest.fixture(autouse=True)
def _allowlist(monkeypatch):
    monkeypatch.setenv(ALLOW, "registry.example/library")


def _flags(**given: Any) -> argparse.Namespace:
    return argparse.Namespace(**{name: given.get(name) for name in (*FLAGS, "task_release")})


def _block(kind: Optional[str] = "container", **fields: Any) -> Dict[str, Any]:
    block: Dict[str, Any] = {} if kind is None else {"kind": kind}
    block.update(fields)
    return block


def _contract(block: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    doc = copy.deepcopy(CASES["demo_env_aws"][0])
    if block is not None:
        doc["builds"][0]["execution"]["orchestration"] = {
            "engine": "airflow",
            "airflow": {"taskRunner": block},
        }
    return doc


def _plan(contract: Dict[str, Any], *, engine: Optional[str] = None, **flags: Any):
    return _container.task_plan_from_args(_flags(**flags), contract, engine=engine, env=ENV)


def _render(contract: Dict[str, Any], **flags: Any) -> Dict[str, str]:
    plan = _plan(contract, **flags)
    return fluid_apply.render_fluid_apply_dags(
        contract, env=ENV, contract_path=PATH, runner=plan.default, task_plan=plan
    )


def _refusal(contract: Dict[str, Any], **flags: Any) -> str:
    with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
        _render(contract, **flags)
    return str(caught.value)


def _only(files: Dict[str, str]) -> str:
    ((_, source),) = files.items()
    return source


def _release_block() -> Dict[str, Any]:
    return _block("container", image=IMAGE, release=RELEASE)


# -----------------------------------------------------------------------------
# the contract alone, and the flag over it
# -----------------------------------------------------------------------------


class TestReleaseFromTheContractOrTheFlag:
    def test_a_contract_release_renders_the_bytes_the_flags_do(self):
        from_contract = _render(_contract(_release_block()), task_env=["WAREHOUSE_REGION"])
        from_flags = _render(
            _contract(),
            task_kind="container",
            task_image=IMAGE,
            task_release=RELEASE,
            task_env=["WAREHOUSE_REGION"],
        )
        assert from_contract == from_flags
        assert "TASK_RELEASE = '/release'" in _only(from_contract)

    def test_a_kubernetes_release_renders_the_bytes_the_flags_do(self):
        pod = dict(task_namespace="data-jobs", task_secret="ledger-credentials")
        from_contract = _render(
            _contract(_block("kubernetes", image=IMAGE, release=RELEASE)), **pod
        )
        from_flags = _render(
            _contract(), task_kind="kubernetes", task_image=IMAGE, task_release=RELEASE, **pod
        )
        assert from_contract == from_flags
        assert "KubernetesPodOperator" in _only(from_contract)

    def test_the_flag_beats_the_contract(self):
        files = _render(_contract(_release_block()), task_release="/releases/next")
        source = _only(files)
        assert "TASK_RELEASE = '/releases/next'" in source
        assert "'/release'" not in source

    def test_the_flag_completes_a_block_that_names_no_release(self):
        block = _block("container", image=IMAGE)
        files = _render(_contract(block), task_release=RELEASE)
        assert "TASK_RELEASE = '/release'" in _only(files)

    def test_no_release_is_the_checkout_task_as_before(self):
        source = _only(_render(_contract(_block("container", image=IMAGE))))
        assert "TASK_RELEASE" not in source
        assert 'TASK_CONTRACT = TASK_PROJECT_DIR + "/" + CONTRACT_PATH' in source
        assert "fluid_verify_release" not in source

    def test_the_path_is_normalised_like_the_other_task_paths(self):
        a = _render(_contract(_release_block()))
        b = _render(_contract(_block("container", image=IMAGE, release="//release/./")))
        assert a == b


# -----------------------------------------------------------------------------
# the verify flag and the release name one folder
# -----------------------------------------------------------------------------


class TestVerifyReleaseAndRelease:
    def test_two_folders_are_refused_for_two_flags(self):
        message = _refusal(
            _contract(),
            task_kind="container",
            task_image=IMAGE,
            task_release="/release",
            task_verify_release="/other",
        )
        assert "--task-release" in message and "--task-verify-release" in message
        assert "/release" in message and "/other" in message

    def test_two_folders_are_refused_for_a_contract_release_and_the_verify_flag(self):
        message = _refusal(_contract(_release_block()), task_verify_release="/other")
        assert "two different folders" in message

    def test_the_same_folder_is_the_release_alone(self):
        both = _render(_contract(_release_block()), task_verify_release="/release/")
        alone = _render(_contract(_release_block()))
        assert both == alone

    def test_verify_alone_still_verifies_first_and_applies_the_checkout(self, monkeypatch):
        files = _render(
            _contract(),
            task_kind="container",
            task_image=IMAGE,
            task_verify_release="/release",
        )
        loaded = _load(_only(files), monkeypatch)
        apply_task = next(o for o in loaded.ops if o.task_id == "fluid_apply")
        assert apply_task.kwargs["command"][:2] == ["apply", f"/workspace/{PATH}"]
        verify = next(o for o in loaded.ops if o.task_id == "fluid_verify_release")
        assert verify.kwargs["command"] == ["runs", "verify-release", "/release"]
        assert "TASK_RELEASE" not in _only(files)


# -----------------------------------------------------------------------------
# what the DAG runs
# -----------------------------------------------------------------------------


class TestTheApplyTask:
    @pytest.mark.parametrize("kind", ["container", "kubernetes"])
    def test_the_apply_task_applies_the_release_after_the_verify_task(self, monkeypatch, kind):
        pod = dict(task_namespace="data-jobs", task_secret="ledger-credentials")
        flags = dict(task_kind=kind, task_image=IMAGE, task_release=RELEASE)
        source = _only(_render(_contract(), **flags, **(pod if kind == "kubernetes" else {})))
        loaded = _load(source, monkeypatch)
        key = "command" if kind == "container" else "arguments"
        apply_task = next(o for o in loaded.ops if o.task_id == "fluid_apply")
        assert apply_task.kwargs[key] == [
            "apply",
            "/release",
            "--env",
            "aws",
            "--mode",
            "amend-and-build",
            "--build-id",
            loaded.namespace["BUILD_ID"],
            "--yes",
            "--ensure-opentofu",
        ]
        verify = next(o for o in loaded.ops if o.task_id == "fluid_verify_release")
        assert verify.kwargs[key] == ["runs", "verify-release", "/release"]
        assert ("fluid_verify_release", "fluid_apply") in loaded.edges
        assert [o.task_id for o in loaded.ops].count("fluid_verify_release") == 1

    def test_the_env_flag_is_left_out_when_the_dag_has_no_env(self, monkeypatch):
        contract, _, path = CASES["demo"]
        plan = _container.task_plan_from_args(
            _flags(task_kind="container", task_image=IMAGE, task_release=RELEASE), contract
        )
        files = fluid_apply.render_fluid_apply_dags(
            contract, env=None, contract_path=path, runner=plan.default, task_plan=plan
        )
        loaded = _load(_only(files), monkeypatch)
        apply_task = next(o for o in loaded.ops if o.task_id == "fluid_apply")
        assert apply_task.kwargs["command"][:2] == ["apply", "/release"]
        assert "--env" not in apply_task.kwargs["command"]

    def test_the_command_is_one_the_cli_has(self):
        from fluid_build.cli import build_parser

        parsed = build_parser().parse_args(
            [
                "apply",
                "/release",
                "--env",
                "aws",
                "--mode",
                "amend-and-build",
                "--build-id",
                "ingest_subscriptions",
                "--yes",
                "--ensure-opentofu",
            ]
        )
        assert parsed is not None

    def test_every_build_of_a_graph_applies_the_release_once_one_verify_gates_them(
        self, monkeypatch
    ):
        contract, env, path = GRAPH_CASES["events_pipeline"]
        plan = _container.task_plan_from_args(
            _flags(task_kind="container", task_image=IMAGE, task_release=RELEASE), contract
        )
        files = fluid_apply.render_fluid_apply_dags(
            contract, env=env, contract_path=path, runner=plan.default, task_plan=plan
        )
        assert files
        for source in files.values():
            loaded = _load(source, monkeypatch)
            builds = [o for o in loaded.ops if o.task_id != "fluid_verify_release"]
            assert builds
            for op in builds:
                assert op.kwargs["command"][:2] == ["apply", "/release"]
            verifies = [o for o in loaded.ops if o.task_id == "fluid_verify_release"]
            assert len(verifies) == 1

    def test_a_dependency_that_starts_whatever_the_verify_task_did_is_refused(self):
        contract, env, path = GRAPH_CASES["events_pipeline"]
        contract = copy.deepcopy(contract)
        for build in contract["builds"]:
            for dep in build.get("dependencies", []):
                dep["condition"] = "completion"
        plan = _container.task_plan_from_args(
            _flags(task_kind="container", task_image=IMAGE, task_release=RELEASE), contract
        )
        with pytest.raises(fluid_apply.ScheduleRenderError, match="--task-release"):
            fluid_apply.render_fluid_apply_dags(
                contract, env=env, contract_path=path, runner=plan.default, task_plan=plan
            )


class TestWhatTheDagNames:
    def test_the_constant_and_the_docstring_name_the_release(self):
        source = _only(_render(_contract(_release_block())))
        tree = ast.parse(source)
        doc = ast.get_docstring(tree) or ""
        assert "TASK_RELEASE = '/release'" in source
        assert "$TASK_RELEASE" in doc and "fluid runs verify-release" in doc
        assert "TASK_VERIFY_RELEASE" not in source
        assert "verifies the release again" in " ".join(doc.split())

    def test_the_release_is_not_a_secret_and_the_secret_flags_stay_flags(self):
        message = _refusal(_contract(_block("container", image=IMAGE, secret="x")))
        assert "secret" in message


# -----------------------------------------------------------------------------
# the goldens: one per kind, the existing ones stay as they are
# -----------------------------------------------------------------------------

_GOLDEN_CASES = {
    "container_docker_release": _runner(task_env=["WAREHOUSE_REGION"], task_release=RELEASE),
    "container_pod_release": _runner(
        task_kind="kubernetes",
        task_namespace="data-jobs",
        task_secret="ledger-credentials",  # pragma: allowlist secret
        task_env=["WAREHOUSE_REGION"],
        task_release=RELEASE,
    ),
}


@pytest.mark.parametrize("case", sorted(_GOLDEN_CASES))
def test_each_release_dag_matches_its_snapshot(case: str) -> None:
    contract, env, path = CASES["demo_env_aws"]
    rendered = fluid_apply.render_fluid_apply_dags(
        contract, env=env, contract_path=path, runner=_GOLDEN_CASES[case]
    )
    folder = GOLDEN / case
    if os.environ.get("UPDATE_FLUID_APPLY_GOLDEN"):
        folder.mkdir(parents=True, exist_ok=True)
        for name, source in rendered.items():
            (folder / f"{name}.txt").write_text(source, encoding="utf-8")
    pinned = {p.name[: -len(".txt")] for p in folder.glob("*.py.txt")}
    assert set(rendered) == pinned
    for name, source in rendered.items():
        assert source == (folder / f"{name}.txt").read_text(encoding="utf-8"), name


def test_the_existing_snapshots_hold_no_release_constant() -> None:
    for path in GOLDEN.glob("container_*/*.py.txt"):
        if path.parent.name.endswith("_release"):
            continue
        assert "TASK_RELEASE" not in path.read_text(encoding="utf-8"), path


# -----------------------------------------------------------------------------
# refusals
# -----------------------------------------------------------------------------


class TestRefusals:
    def test_a_release_with_kind_bash_is_refused(self):
        message = _refusal(_contract(_block("bash", release=RELEASE)))
        assert "release" in message and "container or kubernetes" in message

    def test_a_release_with_no_kind_is_refused(self):
        message = _refusal(_contract(_block(None, release=RELEASE)))
        assert "release" in message and "container or kubernetes" in message

    def test_the_flag_with_no_kind_is_refused(self):
        message = _refusal(_contract(), task_release=RELEASE)
        assert "--task-release" in message and "--task-kind" in message

    def test_the_flag_with_kind_bash_is_refused(self):
        message = _refusal(_contract(_release_block()), task_kind="bash", task_release="/release")
        assert "--task-release" in message

    @pytest.mark.parametrize(
        "value",
        [
            "release",
            "./release",
            "/",
            "//",
            "/a/../b",
            "/a/.hidden",
            "/a/-x",
            "/a b",
            "/a/{{ x }}",
            "/a/{% x %}",
            "/a/$(x)",
            "/a;b",
            "/a'b",
            "/a\nb",
            "/" + "a" * 600,
            7,
            ["/release"],
            None,
        ],
    )
    def test_a_path_the_grammar_does_not_take_is_refused(self, value):
        block = _block("container", image=IMAGE)
        block["release"] = value
        message = _refusal(_contract(block))
        assert "release" in message
        assert len(message) < 400

    @pytest.mark.parametrize("value", ["release", "/a/../b", "/a/{{ x }}", "/a b"])
    def test_a_bad_flag_value_is_refused(self, value):
        message = _refusal(_contract(), task_kind="container", task_image=IMAGE, task_release=value)
        assert "--task-release" in message

    def test_a_release_that_ends_like_a_template_file_is_refused_for_a_container(self):
        message = _refusal(_contract(_block("container", image=IMAGE, release="/release.sh")))
        assert "template" in message

    @pytest.mark.parametrize("name", ["keepalive", "maintenance"])
    def test_a_release_with_a_keepalive_or_maintenance_task_names_the_build(self, name):
        case = {
            "keepalive": "kept_alive_stream",
            "maintenance": "batch_maintained",
        }[name]
        contract, env, path = GRAPH_CASES[case]
        with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
            _container.task_plan_from_args(
                _flags(task_kind="container", task_image=IMAGE, task_release=RELEASE),
                contract,
                engine="airflow",
                env=env,
            )
        message = str(caught.value)
        build = "stream-raw" if name == "keepalive" else "daily-curated"
        assert build in message
        assert "checkout" in message and name in message

    def test_a_release_on_the_batch_builds_leaves_a_bash_keepalive_alone(self):
        contract, env, path = GRAPH_CASES["kept_alive_stream"]
        contract = copy.deepcopy(contract)
        batch = next(b for b in contract["builds"] if b["id"] == "daily-curated")
        batch.setdefault("execution", {})["orchestration"] = {
            "engine": "airflow",
            "airflow": {"taskRunner": _release_block()},
        }
        plan = _container.task_plan_from_args(_flags(), contract, engine="airflow", env=env)
        files = fluid_apply.render_fluid_apply_dags(
            contract, env=env, contract_path=path, runner=plan.default, task_plan=plan
        )
        assert "BashOperator" in files["stream_raw_dag.py"]
        assert "TASK_RELEASE" in files["daily_curated_dag.py"]

    @pytest.mark.parametrize("case", ["kept_alive_stream", "batch_maintained"])
    def test_the_renderer_refuses_it_too_when_the_planner_was_bypassed(self, case):
        contract, env, path = GRAPH_CASES[case]
        runner = _runner(task_release=RELEASE)
        with pytest.raises(fluid_apply.ScheduleRenderError, match="checkout"):
            fluid_apply.render_fluid_apply_dags(
                contract, env=env, contract_path=path, runner=runner
            )

    def test_two_releases_in_one_dag_are_two_runners(self):
        doc = _two_builds(
            _block("container", image=IMAGE, release="/release"),
            _block("container", image=IMAGE, release="/other"),
            chained=True,
        )
        with pytest.raises(fluid_apply.ScheduleRenderError, match="different task runners"):
            _container.task_plan_from_args(_flags(), doc, engine="airflow", env=ENV)

    def test_dagster_refuses_the_flag_like_every_task_flag(self):
        with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
            _container.task_plan_from_args(
                _flags(task_release=RELEASE), _contract(), engine="dagster", env=ENV
            )
        assert "--task-release" in str(caught.value)

    @pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
    def test_another_scheduler_refuses_the_release_flags_and_writes_nothing(
        self, tmp_path, scheduler, caplog
    ):
        _project(tmp_path, _contract())
        flags = ("--task-kind", "container", "--task-image", IMAGE, "--task-release", RELEASE)
        with caplog.at_level(logging.ERROR):
            rc = _schedule(tmp_path, "--scheduler", scheduler, *flags)
        assert rc == 2
        assert "generate_schedule_task_kind_not_supported" in caplog.text
        assert not list((tmp_path / "out").rglob("*"))

    @pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
    def test_another_scheduler_refuses_a_contract_release_and_writes_nothing(
        self, tmp_path, scheduler, caplog
    ):
        _project(tmp_path, _contract(_release_block()))
        with caplog.at_level(logging.ERROR):
            rc = _schedule(tmp_path, "--scheduler", scheduler)
        assert rc == 2
        assert "generate_schedule_task_kind_not_supported" in caplog.text
        assert not list((tmp_path / "out").rglob("*"))

    @pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
    def test_the_planner_refuses_a_release_for_another_scheduler(self, scheduler):
        for contract, flags in (
            (_contract(_release_block()), {}),
            (
                _contract(),
                dict(task_kind="container", task_image=IMAGE, task_release=RELEASE),
            ),
        ):
            with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
                _container.task_plan_from_args(_flags(**flags), contract, engine=scheduler, env=ENV)
            assert caught.value.code == _container.TASK_KIND_NOT_SUPPORTED

    def test_the_flag_needs_every_scheduled_build_to_run_in_the_image(self):
        doc = _two_builds({}, _block("container", image=IMAGE), chained=True)
        with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
            _container.task_plan_from_args(
                _flags(task_release=RELEASE), doc, engine="airflow", env=ENV
            )
        assert "--task-release" in str(caught.value)
        assert "ingest_books" in str(caught.value)

    def test_the_release_is_not_covered_by_the_image_allowlist(self, monkeypatch):
        monkeypatch.setenv(ALLOW, "registry.example/library")
        block = _block("container", image=IMAGE, release="/anything/at/all")
        assert "TASK_RELEASE = '/anything/at/all'" in _only(_render(_contract(block)))


# -----------------------------------------------------------------------------
# generate schedule and generate artifacts: one planner
# -----------------------------------------------------------------------------


def _both(tmp_path: Path, doc: Dict[str, Any], *argv: str, caplog=None, env: Optional[str] = "aws"):
    _project(tmp_path, doc)
    env_flags = ("--env", env) if env else ()
    if caplog is not None:
        with caplog.at_level(logging.ERROR):
            via_schedule = _schedule(tmp_path, "--scheduler", "airflow", *env_flags, *argv)
    else:
        via_schedule = _schedule(tmp_path, "--scheduler", "airflow", *env_flags, *argv)
    via_artifacts = _artifacts(tmp_path, *env_flags, *argv)
    return via_schedule, via_artifacts


class TestOnePlannerForBothCommands:
    def test_the_same_dag_bytes_from_the_contract(self, tmp_path):
        via_schedule, via_artifacts = _both(tmp_path, _contract(_release_block()))
        assert via_schedule == 0 and via_artifacts == 0
        (one,) = _dags(tmp_path / "out")
        (two,) = _dags(tmp_path / "artifacts" / "schedule")
        assert one.read_bytes() == two.read_bytes()
        text = one.read_text(encoding="utf-8")
        assert "TASK_RELEASE = '/release'" in text and "fluid_verify_release" in text

    def test_the_same_dag_bytes_from_the_flags(self, tmp_path):
        flags = ("--task-kind", "container", "--task-image", IMAGE, "--task-release", "/release")
        via_schedule, via_artifacts = _both(tmp_path, _contract(), *flags)
        assert via_schedule == 0 and via_artifacts == 0
        (one,) = _dags(tmp_path / "out")
        (two,) = _dags(tmp_path / "artifacts" / "schedule")
        assert one.read_bytes() == two.read_bytes()
        assert "TASK_RELEASE = '/release'" in one.read_text(encoding="utf-8")

    def test_the_flags_and_the_contract_write_the_same_file(self, tmp_path):
        flags = ("--task-kind", "container", "--task-image", IMAGE, "--task-release", "/release")
        _project(tmp_path, _contract(_release_block()))
        assert _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws") == 0
        (a,) = _dags(tmp_path / "out")
        first = a.read_bytes()
        _project(tmp_path, _contract())
        assert (
            _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws", "--overwrite", *flags)
            == 0
        )
        (b,) = _dags(tmp_path / "out")
        assert b.read_bytes() == first

    @pytest.mark.parametrize(
        "name",
        [
            "bash with a release",
            "keepalive",
            "maintenance",
            "bad path",
            "two folders",
            "flag without a kind",
        ],
    )
    def test_a_refusal_has_the_same_exit_code_from_both(self, tmp_path, name, caplog):
        doc, flags = _refused_case(name)
        spark = name in ("keepalive", "maintenance")
        via_schedule, via_artifacts = _both(
            tmp_path, doc, *flags, caplog=caplog, env=None if spark else "aws"
        )
        assert via_schedule == 2
        assert isinstance(via_artifacts, CLIError) and via_artifacts.exit_code == 2
        assert not _dags(tmp_path / "out")
        assert not (tmp_path / "artifacts").exists()
        assert "generate_schedule_invalid_task_runner" in caplog.text
        assert via_artifacts.event == "generate_artifacts_invalid_task_runner"


def _refused_case(name: str):
    flags: tuple = ()
    doc: Dict[str, Any] = _contract(_release_block())
    if name == "bash with a release":
        doc = _contract(_block("bash", release=RELEASE))
    elif name == "bad path":
        doc = _contract(_block("container", image=IMAGE, release="relative/path"))
    elif name == "two folders":
        flags = ("--task-verify-release", "/other")
    elif name == "flag without a kind":
        doc = _contract()
        flags = ("--task-release", RELEASE)
    elif name in ("keepalive", "maintenance"):
        # A Spark contract: it has a keepalive DAG, or the table's maintenance DAG.
        case = "kept_alive_stream" if name == "keepalive" else "batch_maintained"
        doc = copy.deepcopy(GRAPH_CASES[case][0])
        flags = ("--task-kind", "container", "--task-image", IMAGE, "--task-release", RELEASE)
    return doc, flags


class TestABadSecondRunLeavesTheFirstRunInPlace:
    BAD = {
        "bash with a release": lambda: (_contract(_block("bash", release=RELEASE)), ()),
        "bad path": lambda: (
            _contract(_block("container", image=IMAGE, release="/a/../b")),
            (),
        ),
        "two folders": lambda: (_contract(_release_block()), ("--task-verify-release", "/other")),
        "flag without a kind": lambda: (_contract(), ("--task-release", RELEASE)),
    }

    @pytest.mark.parametrize("case", sorted(BAD))
    def test_generate_artifacts(self, tmp_path, case):
        _project(tmp_path, _contract(_release_block()))
        assert _artifacts(tmp_path, "--env", "aws") == 0
        before = _tree(tmp_path / "artifacts")
        assert "MANIFEST.json" in before and len(before) > 1
        doc, flags = self.BAD[case]()
        _project(tmp_path, doc)
        result = _artifacts(tmp_path, "--env", "aws", *flags)
        assert isinstance(result, CLIError) and result.exit_code == 2, result
        assert result.event == "generate_artifacts_invalid_task_runner"
        assert _tree(tmp_path / "artifacts") == before

    @pytest.mark.parametrize("case", sorted(BAD))
    def test_generate_schedule(self, tmp_path, case, caplog):
        _project(tmp_path, _contract(_release_block()))
        assert _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws") == 0
        before = _tree(tmp_path / "out")
        doc, flags = self.BAD[case]()
        _project(tmp_path, doc)
        with caplog.at_level(logging.ERROR):
            rc = _schedule(tmp_path, "--env", "aws", "--overwrite", *flags)
        assert rc == 2
        assert "generate_schedule_invalid_task_runner" in caplog.text
        assert _tree(tmp_path / "out") == before


# -----------------------------------------------------------------------------
# no template syntax reaches a Jinja-rendered field from a release value
# -----------------------------------------------------------------------------

HOSTILE = [
    "/{{ x }}",
    "/a/{{ run_id }}",
    "/{%x%}",
    "/{#x#}",
    "/a{{b}}c",
    "/a/${HOME}",
    "/a/$(id)",
    "/a/`id`",
    "/a\\{{b}}",
    "/release{{",
    "{{ dag.dag_id }}",
]


@pytest.mark.parametrize("value", HOSTILE)
def test_a_hostile_release_never_reaches_the_file(value):
    for kwargs in (
        dict(task_kind="container", task_image=IMAGE, task_release=value),
        dict(task_kind="kubernetes", task_image=IMAGE, task_release=value, task_namespace="x"),
    ):
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _render(_contract(), **kwargs)
    with pytest.raises(fluid_apply.ScheduleRenderError):
        _render(_contract(_block("container", image=IMAGE, release=value)))


from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

_NASTY = st.text(
    alphabet=st.sampled_from(list("{}%#$'\"`\\ \n;|&<>()/.-_:@aZ09=")),
    max_size=24,
)
_FUZZ = settings(
    max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)


@given(value=_NASTY, tail=_NASTY)
@_FUZZ
def test_no_release_value_reaches_a_template_field(value, tail):
    for release in (value, "/" + value, "/" + value + "/" + tail):
        for kind in ("container", "kubernetes"):
            block = _block(kind, image=IMAGE, release=release)
            flags = dict(task_namespace="x") if kind == "kubernetes" else {}
            for source_of in (
                lambda: _render(_contract(block), **flags),
                lambda: _render(
                    _contract(), task_kind=kind, task_image=IMAGE, task_release=release, **flags
                ),
            ):
                try:
                    files = source_of()
                except fluid_apply.ScheduleRenderError:
                    continue
                for source in files.values():
                    _template_fields_hold_no_braces(source)
                    tree = ast.parse(source)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Constant) and isinstance(node.value, str):
                            if node.value.startswith("/") and release.strip("/"):
                                assert "{" not in node.value and "$" not in node.value


def test_the_fuzz_alphabet_does_take_a_good_path():
    assert _only(_render(_contract(_block("container", image=IMAGE, release="/r0_a-b.c/d"))))


# -----------------------------------------------------------------------------
# a refusal shows a value as it is, never as a lookalike
# -----------------------------------------------------------------------------


class TestAValueIsShownEscaped:
    @pytest.mark.parametrize(
        "value, escaped",
        [
            ("/releаse", "\\u0430"),  # a Cyrillic a
            ("／release", "\\uff0f"),  # a fullwidth slash
            ("/release‮", "\\u202e"),  # a right-to-left override
            ("/rel​ase", "\\u200b"),  # a zero-width space
            ("/rel\x00ease", "\\x00"),
        ],
    )
    def test_a_non_ascii_or_control_character_is_escaped(self, value, escaped):
        shown = _container._shown(value)
        assert shown.isascii() and shown.isprintable()
        assert escaped in shown
        assert shown != _container._shown("/release")

    @pytest.mark.parametrize("value", ["/releаse", "／release", "/release‮"])
    def test_the_refusal_of_a_flag_does_not_read_as_the_plain_path(self, value):
        message = _refusal(_contract(), task_kind="container", task_image=IMAGE, task_release=value)
        assert message.isascii() and "\\u" in message

    def test_the_refusal_of_a_contract_value_is_escaped_too(self):
        block = _block("container", image=IMAGE, release="/releаse")
        message = _refusal(_contract(block))
        assert message.isascii() and "\\u0430" in message

    @pytest.mark.parametrize("char", ["a", "а", "‮", "\U0001f600"])
    def test_the_bound_holds_for_a_long_value(self, char):
        shown = _container._shown("/" + char * 600)
        assert len(shown) <= _container._SHOWN + 5
        assert shown.endswith("...") and shown.isascii()

    def test_a_plain_value_is_shown_as_before(self):
        assert _container._shown("/release") == "'/release'"


# -----------------------------------------------------------------------------
# a refusal names the source of the release
# -----------------------------------------------------------------------------


def _completion_graph():
    contract, env, path = GRAPH_CASES["events_pipeline"]
    contract = copy.deepcopy(contract)
    for build in contract["builds"]:
        for dep in build.get("dependencies", []):
            dep["condition"] = "completion"
    return contract, env, path


class TestTheRefusalNamesWhereTheReleaseCameFrom:
    def _render_graph(self, contract, env, path, **flags):
        plan = _container.task_plan_from_args(_flags(**flags), contract)
        with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
            fluid_apply.render_fluid_apply_dags(
                contract, env=env, contract_path=path, runner=plan.default, task_plan=plan
            )
        return str(caught.value)

    def test_a_flag_says_to_drop_the_flag(self):
        contract, env, path = _completion_graph()
        message = self._render_graph(
            contract, env, path, task_kind="container", task_image=IMAGE, task_release=RELEASE
        )
        assert "Drop --task-release" in message

    def test_a_contract_field_says_to_drop_the_field_and_never_the_flag(self):
        contract, env, path = _completion_graph()
        for build in contract["builds"]:
            if build["id"] in ("daily-curated", "daily-users"):
                build.setdefault("execution", {})["orchestration"] = {
                    "engine": "airflow",
                    "airflow": {"taskRunner": _release_block()},
                }
        message = self._render_graph(contract, env, path)
        assert "taskRunner.release" in message
        assert "Drop --task-release" not in message
        assert "Drop taskRunner.release" in message

    def test_the_verify_flag_alone_still_names_its_flag(self):
        contract, env, path = _completion_graph()
        message = self._render_graph(
            contract,
            env,
            path,
            task_kind="container",
            task_image=IMAGE,
            task_verify_release=RELEASE,
        )
        assert "Drop --task-verify-release" in message

    @pytest.mark.parametrize("source", ["flag", "contract"])
    def test_a_build_named_like_the_verify_task_names_the_source(self, source):
        contract = _contract(_release_block() if source == "contract" else None)
        contract["builds"][0]["id"] = "fluid_verify_release"
        flags = (
            dict(task_kind="container", task_image=IMAGE, task_release=RELEASE)
            if source == "flag"
            else {}
        )
        message = _refusal(contract, **flags)
        assert "fluid_verify_release" in message
        if source == "contract":
            assert "--task-release" not in message and "taskRunner.release" in message
        else:
            assert "--task-release" in message


# -----------------------------------------------------------------------------
# one DAG: a release for every build, or none
# -----------------------------------------------------------------------------

_MIXED = "ingest_books"  # the first build of _two_builds


class TestAReleaseDagHoldsNoCheckoutBuild:
    def _mixed(self):
        # The first build stays bash (runs from the worker's checkout), the second applies a
        # sealed release, and the second waits for the first.
        return _two_builds({}, _release_block(), chained=True)

    def test_the_contract_refuses_a_bash_build_beside_a_release_build(self):
        with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
            _container.task_plan_from_args(_flags(), self._mixed(), engine="airflow", env=ENV)
        message = str(caught.value)
        assert _MIXED in message and "release" in message
        assert caught.value.code == _container.TASK_RELEASE_WITH_CHECKOUT_BUILD

    def test_a_bash_build_after_a_release_build_is_refused_too(self):
        doc = _two_builds(_release_block(), {}, chained=True)
        with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
            _container.task_plan_from_args(_flags(), doc, engine="airflow", env=ENV)
        assert "ingest_loans" in str(caught.value)
        assert caught.value.code == _container.TASK_RELEASE_WITH_CHECKOUT_BUILD

    def test_the_flags_give_every_build_of_the_dag_the_release(self):
        # A flag beats a build's own block, so the flags alone cannot leave a build on the
        # checkout: the release is the same for every build of the DAG.
        doc = _two_builds({"kind": "bash"}, {}, chained=True)
        flags = _flags(task_kind="container", task_image=IMAGE, task_release=RELEASE)
        plan = _container.task_plan_from_args(flags, doc, engine="airflow", env=ENV)
        assert [r.release for r in plan.runners()] == [RELEASE]
        files = fluid_apply.render_fluid_apply_dags(
            doc, env=ENV, contract_path=PATH, runner=plan.default, task_plan=plan
        )
        assert all("TASK_RELEASE" in s and "BashOperator" not in s for s in files.values())

    def test_the_flag_that_turns_the_runner_off_leaves_a_release_flag_refused(self):
        # ``--task-kind bash`` turns every block off, and a release flag then names no runner.
        doc = _two_builds({}, _release_block(), chained=True)
        flags = _flags(task_kind="bash", task_release=RELEASE)
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_plan_from_args(flags, doc, engine="airflow", env=ENV)

    def test_a_container_build_with_no_release_beside_a_release_build_is_refused(self):
        doc = _two_builds(_block("container", image=IMAGE), _release_block(), chained=True)
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_plan_from_args(_flags(), doc, engine="airflow", env=ENV)

    def test_the_same_release_on_every_build_is_one_dag(self):
        doc = _two_builds(_release_block(), _release_block(), chained=True)
        plan = _container.task_plan_from_args(_flags(), doc, engine="airflow", env=ENV)
        assert [r.release for r in plan.runners()] == [RELEASE]

    def test_bash_builds_in_another_dag_are_left_alone(self):
        # Neither build waits for the other: two DAGs, so the release one holds only itself.
        doc = _two_builds({}, _release_block())
        plan = _container.task_plan_from_args(_flags(), doc, engine="airflow", env=ENV)
        files = fluid_apply.render_fluid_apply_dags(
            doc, env=ENV, contract_path=PATH, runner=plan.default, task_plan=plan
        )
        assert sum("TASK_RELEASE" in s for s in files.values()) == 1

    def test_both_commands_exit_2_with_the_same_code_and_write_nothing(self, tmp_path, caplog):
        via_schedule, via_artifacts = _both(tmp_path, self._mixed(), caplog=caplog)
        assert via_schedule == 2
        assert isinstance(via_artifacts, CLIError) and via_artifacts.exit_code == 2
        assert via_artifacts.event == _container.TASK_RELEASE_WITH_CHECKOUT_BUILD
        assert _container.TASK_RELEASE_WITH_CHECKOUT_BUILD in caplog.text
        assert _MIXED in via_artifacts.context["error"]
        assert not _dags(tmp_path / "out")
        assert not (tmp_path / "artifacts").exists()

    def test_a_bad_second_run_leaves_the_first_in_place(self, tmp_path, caplog):
        _project(tmp_path, _contract(_release_block()))
        assert _artifacts(tmp_path, "--env", "aws") == 0
        assert _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws") == 0
        artifacts, out = _tree(tmp_path / "artifacts"), _tree(tmp_path / "out")
        _project(tmp_path, self._mixed())
        result = _artifacts(tmp_path, "--env", "aws")
        assert isinstance(result, CLIError) and result.exit_code == 2
        with caplog.at_level(logging.ERROR):
            assert _schedule(tmp_path, "--env", "aws", "--overwrite") == 2
        assert _tree(tmp_path / "artifacts") == artifacts
        assert _tree(tmp_path / "out") == out


class TestTheReleaseFlagHelpSaysWhenItApplies:
    def test_it_names_the_task_kinds(self):
        from fluid_build.util.airflow_task_flags import add_task_flags

        parser = argparse.ArgumentParser()
        add_task_flags(parser)
        action = next(a for a in parser._actions if "--task-release" in a.option_strings)
        assert "--task-kind" in action.help
        assert "container" in action.help and "kubernetes" in action.help
