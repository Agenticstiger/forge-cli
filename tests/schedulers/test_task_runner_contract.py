# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The task kind and image named in the contract or an overlay
(``builds[].execution.orchestration.airflow.taskRunner``).

A flag beats the contract, which beats the default (bash). An image the contract names must be
on the operator's allowlist; one given with ``--task-image`` is the operator's own. The same
plan reaches ``fluid generate schedule`` and ``fluid generate artifacts --emit schedule``.
"""

from __future__ import annotations

import argparse
import copy
import logging
import os
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import generate_schedule
from fluid_build.cli._common import CLIError
from fluid_build.schedulers.airflow import _container, fluid_apply
from tests.cli._schedule_dag_fixtures import (
    DEMO_CONTRACT,
    DEMO_CONTRACT_PATH,
    write_project,
)
from tests.schedulers.fluid_apply_fixtures import CASES
from tests.schedulers.test_fluid_apply_container import (
    DOCKER,
    GOLDEN,
    IMAGE,
    _load,
    _Op,
    _runner,
)

pytestmark = pytest.mark.unit

ALLOW = "FLUID_SCHEDULE_IMAGE_ALLOWLIST"
NOT_ALLOWED = "generate_schedule_task_image_not_allowed"
OTHER_IMAGE = "registry.example/library/loans@sha256:" + "b" * 64
FLAGS = (
    "task_kind",
    "task_image",
    "task_project_dir",
    "task_env",
    "task_namespace",
    "task_secret",
    "task_service_account",
    "task_verify_release",
    "task_run_as_user",
)


@pytest.fixture(autouse=True)
def _allowlist(monkeypatch):
    monkeypatch.setenv(ALLOW, "registry.example/library")


def _flags(**given: Any) -> argparse.Namespace:
    return argparse.Namespace(**{name: given.get(name) for name in FLAGS})


def _contract(kind: Optional[str] = None, image: Optional[str] = None) -> Dict[str, Any]:
    doc = copy.deepcopy(CASES["demo_env_aws"][0])
    block = {k: v for k, v in (("kind", kind), ("image", image)) if v is not None}
    if block:
        doc["builds"][0]["execution"]["orchestration"] = {
            "engine": "airflow",
            "airflow": {"taskRunner": block},
        }
    return doc


def _render(contract: Dict[str, Any], **flags: Any) -> Dict[str, str]:
    plan = _container.task_plan_from_args(_flags(**flags), contract)
    return fluid_apply.render_fluid_apply_dags(
        contract,
        env=CASES["demo_env_aws"][1],
        contract_path=CASES["demo_env_aws"][2],
        runner=plan.default,
        task_plan=plan,
    )


def _refusal(contract: Dict[str, Any], **flags: Any) -> fluid_apply.ScheduleRenderError:
    with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
        _render(contract, **flags)
    return caught.value


def _golden(case: str) -> Dict[str, str]:
    return {
        p.name[: -len(".txt")]: p.read_text(encoding="utf-8")
        for p in (GOLDEN / case).glob("*.py.txt")
    }


# -----------------------------------------------------------------------------
# the contract alone, and each flag over it
# -----------------------------------------------------------------------------


class TestContractNamesTheRunner:
    def test_a_container_block_renders_the_bytes_the_flags_do(self):
        from_contract = _render(_contract("container", IMAGE), task_env=["WAREHOUSE_REGION"])
        from_flags = fluid_apply.render_fluid_apply_dags(
            _contract(),
            env=CASES["demo_env_aws"][1],
            contract_path=CASES["demo_env_aws"][2],
            runner=DOCKER,
        )
        assert from_contract == from_flags
        assert from_contract == _golden("container_docker")

    def test_a_kubernetes_block_renders_the_bytes_the_flags_do(self):
        pod = dict(task_namespace="data-jobs", task_secret="ledger-credentials")
        from_contract = _render(_contract("kubernetes", IMAGE), **pod)
        from_flags = fluid_apply.render_fluid_apply_dags(
            _contract(),
            env=CASES["demo_env_aws"][1],
            contract_path=CASES["demo_env_aws"][2],
            runner=_runner(task_kind="kubernetes", **pod),
        )
        assert from_contract == from_flags
        assert "KubernetesPodOperator" in next(iter(from_contract.values()))

    def test_no_block_and_no_flag_is_the_bash_task(self):
        plan = _container.task_plan_from_args(_flags(), _contract())
        assert plan.default is None and dict(plan.by_build) == {}
        bash = fluid_apply.render_fluid_apply_dags(
            _contract(), env="aws", contract_path=CASES["demo_env_aws"][2]
        )
        assert _render(_contract()) == bash

    def test_kind_bash_in_the_contract_is_the_default(self):
        assert _render(_contract("bash")) == _render(_contract())

    def test_a_pod_from_the_contract_still_needs_a_namespace_flag(self):
        error = _refusal(_contract("kubernetes", IMAGE))
        assert "--task-namespace" in str(error)

    def test_only_kind_and_image_come_from_the_contract(self):
        doc = _contract("kubernetes", IMAGE)
        doc["builds"][0]["execution"]["orchestration"]["airflow"]["taskRunner"]["namespace"] = "x"
        assert "namespace" in str(_refusal(doc, task_namespace="data-jobs"))


class TestFlagsBeatTheContract:
    def test_a_kind_flag_beats_the_contract_kind(self):
        got = _render(
            _contract("container", IMAGE),
            task_kind="kubernetes",
            task_namespace="ns",
            task_secret="loans-credentials",  # pragma: allowlist secret
        )
        assert "KubernetesPodOperator" in next(iter(got.values()))

    def test_an_image_flag_beats_the_contract_image(self, monkeypatch):
        monkeypatch.delenv(ALLOW)  # the flag is the operator's own
        got = _render(_contract("container", IMAGE), task_image=OTHER_IMAGE)
        text = next(iter(got.values()))
        assert OTHER_IMAGE in text and IMAGE not in text

    def test_kind_bash_flag_turns_the_contract_off(self):
        assert _render(_contract("container", IMAGE), task_kind="bash") == _render(_contract())

    def test_the_kind_flag_can_turn_a_plain_contract_on_and_use_the_contract_image(self):
        got = _render(_contract("bash"), task_kind="container", task_image=IMAGE)
        assert "DockerOperator" in next(iter(got.values()))

    def test_a_flag_that_needs_a_container_still_refuses_with_kind_bash_from_the_contract(self):
        assert "--task-namespace" in str(_refusal(_contract("bash"), task_namespace="ns"))


# -----------------------------------------------------------------------------
# the refusals of the flags alone hold for the merged result
# -----------------------------------------------------------------------------


class TestMergedResultIsHeldToTheSameRefusals:
    def test_a_tag_only_image_in_the_contract_is_refused(self):
        error = _refusal(_contract("container", "registry.example/library/ledger:1.2"))
        assert "digest" in str(error)

    def test_an_image_with_kind_bash_is_refused(self):
        assert "taskRunner" in str(_refusal(_contract("bash", IMAGE)))

    def test_an_image_without_a_kind_is_refused(self):
        assert "taskRunner" in str(_refusal(_contract(None, IMAGE)))

    def test_a_kind_without_an_image_is_refused(self):
        assert "image" in str(_refusal(_contract("container")))

    def test_a_kind_without_an_image_takes_the_flag_image(self):
        got = _render(_contract("container"), task_image=IMAGE)
        assert IMAGE in next(iter(got.values()))

    def test_a_kind_outside_the_three_is_refused(self):
        assert "swarm" in str(_refusal(_contract("swarm", IMAGE)))

    def test_a_variable_that_cannot_pass_is_refused_for_a_contract_runner_too(self):
        assert "AIRFLOW" in str(_refusal(_contract("container", IMAGE), task_env=["AIRFLOW_X"]))

    def test_the_top_level_orchestration_block_does_not_read_it(self):
        doc = _contract()
        doc["orchestration"] = {
            "engine": "airflow",
            "airflow": {"taskRunner": {"kind": "container", "image": IMAGE}},
        }
        error = _refusal(doc)
        assert "builds[]" in str(error)


# -----------------------------------------------------------------------------
# the image allowlist
# -----------------------------------------------------------------------------


class TestImageAllowlist:
    @pytest.mark.parametrize(
        "allowlist",
        [
            None,
            "",
            "other.example/library",
            "registry.example.com.evil.net/library",
            "registry.example/other",
            "registry.example/lib",
            "registry.example:5000/library",
            "https://registry.example/library",
            "registry.example/library,*",
            "registry.example/library,",
        ],
    )
    def test_denied(self, monkeypatch, allowlist):
        if allowlist is None:
            monkeypatch.delenv(ALLOW)
        else:
            monkeypatch.setenv(ALLOW, allowlist)
        error = _refusal(_contract("container", IMAGE))
        assert error.code == NOT_ALLOWED
        assert ALLOW in str(error) and "--task-image" in str(error)

    @pytest.mark.parametrize(
        "allowlist",
        [
            "registry.example/library",
            "REGISTRY.EXAMPLE/library",
            "registry.example/library/ledger",
            "other.example/x, registry.example/library",
        ],
    )
    def test_allowed(self, monkeypatch, allowlist):
        monkeypatch.setenv(ALLOW, allowlist)
        assert IMAGE in next(iter(_render(_contract("container", IMAGE)).values()))

    def test_a_lookalike_host_of_the_image_is_denied(self, monkeypatch):
        image = "registry.example.com.evil.net/library/ledger@sha256:" + "a" * 64
        error = _refusal(_contract("container", image))
        assert error.code == NOT_ALLOWED

    def test_the_image_flag_is_exempt(self, monkeypatch):
        monkeypatch.delenv(ALLOW)
        got = _render(_contract(), task_kind="container", task_image=IMAGE)
        assert IMAGE in next(iter(got.values()))

    def test_a_bash_task_needs_no_list(self, monkeypatch):
        monkeypatch.delenv(ALLOW)
        _render(_contract("bash"))

    def test_the_message_prints_no_list_entry(self, monkeypatch):
        entry = "@".join(
            ["user:hunter2token", "registry.example/library"]
        )  # pragma: allowlist secret
        monkeypatch.setenv(ALLOW, entry)
        assert "hunter2token" not in str(_refusal(_contract("container", IMAGE)))


# -----------------------------------------------------------------------------
# one build per task: a DAG file set may mix kinds
# -----------------------------------------------------------------------------


def _two_builds(first: Dict[str, Any], second: Dict[str, Any], *, chained: bool = False):
    doc = copy.deepcopy(CASES["demo_env_aws"][0])
    one = doc["builds"][0]
    two = copy.deepcopy(one)
    doc["builds"].append(two)
    one["id"], two["id"] = "ingest_books", "ingest_loans"
    two["outputs"] = ["loans"]
    doc["exposes"].append(copy.deepcopy(doc["exposes"][0]))
    doc["exposes"][1]["exposeId"] = "loans"
    doc["exposes"][1]["binding"]["location"]["path"] = "./out/loans.parquet"
    for build, block in ((one, first), (two, second)):
        if block:
            build["execution"]["orchestration"] = {
                "engine": "airflow",
                "airflow": {"taskRunner": block},
            }
    if chained:
        two["dependencies"] = [{"buildId": "ingest_books"}]
        two["execution"].pop("trigger", None)
    return doc


class TestPerBuild:
    def test_one_bash_build_and_one_container_build(self, monkeypatch):
        doc = _two_builds({}, {"kind": "container", "image": IMAGE})
        files = _render(doc)
        assert len(files) == 2
        bash = next(s for n, s in files.items() if "ingest_books" in s and "BashOperator" in s)
        box = next(s for s in files.values() if "DockerOperator" in s)
        assert "BASH_COMMAND" not in box and "DockerOperator" not in bash
        assert IMAGE in box and IMAGE not in bash
        _load(box, monkeypatch)

    def test_two_containers_with_two_images(self):
        doc = _two_builds(
            {"kind": "container", "image": IMAGE}, {"kind": "kubernetes", "image": OTHER_IMAGE}
        )
        files = _render(doc, task_namespace="data-jobs", task_secret="loans-credentials")
        assert sum(IMAGE in s for s in files.values()) == 1
        assert sum(OTHER_IMAGE in s for s in files.values()) == 1

    def test_a_flag_kind_takes_every_build_and_the_contract_image_each(self):
        doc = _two_builds({"kind": "container", "image": IMAGE}, {})
        error = _refusal(doc, task_kind="container")
        assert "image" in str(error)  # the second build names none

    def test_a_dag_that_holds_a_bash_task_and_a_container_task(self, monkeypatch):
        doc = _two_builds({}, {"kind": "container", "image": IMAGE}, chained=True)
        (source,) = _render(doc).values()
        assert "BashOperator" in source and "FluidDockerOperator" in source
        bash = types.ModuleType("airflow.providers.standard.operators.bash")
        bash.BashOperator = _Op
        monkeypatch.setitem(sys.modules, bash.__name__, bash)
        loaded = _load(source, monkeypatch)
        assert {o.task_id for o in loaded.ops} == {"ingest_books", "ingest_loans"}
        kinds = {o.task_id: o.kwargs.get("image") for o in loaded.ops}
        assert kinds["ingest_loans"] == IMAGE

    def test_one_dag_never_holds_two_images(self):
        doc = _two_builds(
            {"kind": "container", "image": IMAGE},
            {"kind": "container", "image": OTHER_IMAGE},
            chained=True,
        )
        error = _refusal(doc)
        assert "one DAG" in str(error)

    def test_a_declared_runner_on_a_build_with_no_task_is_refused_not_ignored(self):
        doc = _two_builds({}, {"kind": "container", "image": IMAGE})
        doc["builds"][1]["execution"]["trigger"] = {"type": "continuous"}
        assert "ingest_loans" in str(_refusal(doc))


# -----------------------------------------------------------------------------
# the real commands
# -----------------------------------------------------------------------------

SECRET_VALUE = "s3cr3t-library-value"  # pragma: allowlist secret


def _project(tmp_path: Path, contract: Dict[str, Any]) -> None:
    write_project(tmp_path, yaml.safe_dump(contract, sort_keys=False))


def _schedule(tmp_path: Path, *argv: str) -> int:
    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        parser = argparse.ArgumentParser()
        generate_schedule.register_subcommand(parser.add_subparsers())
        args = parser.parse_args(["schedule", DEMO_CONTRACT_PATH, "-o", "out", *argv])
        return int(generate_schedule.run(args, logging.getLogger("test.task_runner_contract")))
    finally:
        os.chdir(cwd)


def _artifacts(tmp_path: Path, *argv: str) -> Any:
    from fluid_build.cli import build_parser

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        args = build_parser().parse_args(
            [
                "generate",
                "artifacts",
                DEMO_CONTRACT_PATH,
                "--out",
                str(tmp_path / "artifacts"),
                "--emit",
                "schedule",
                *argv,
            ]
        )
        try:
            return int(args.func(args, logging.getLogger("test.task_runner_contract")) or 0)
        except CLIError as exc:
            return exc
    finally:
        os.chdir(cwd)


def _dags(root: Path) -> List[Path]:
    return sorted(root.rglob("*_dag.py"))


class TestGenerateSchedule:
    def test_the_allowlist_and_the_block_write_a_container_dag(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PGPASSWORD", SECRET_VALUE)
        _project(tmp_path, _contract("container", IMAGE))
        assert _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws") == 0
        (dag,) = _dags(tmp_path / "out")
        text = dag.read_text(encoding="utf-8")
        assert "DockerOperator" in text and IMAGE in text and SECRET_VALUE not in text

    def test_without_the_allowlist_it_exits_2_and_names_the_variable(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.delenv(ALLOW)
        _project(tmp_path, _contract("container", IMAGE))
        with caplog.at_level(logging.ERROR):
            rc = _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws")
        assert rc == 2
        assert ALLOW in caplog.text and NOT_ALLOWED in caplog.text
        assert not _dags(tmp_path / "out")

    def test_the_image_flag_makes_it_pass_without_the_allowlist(self, tmp_path, monkeypatch):
        monkeypatch.delenv(ALLOW)
        _project(tmp_path, _contract("container", IMAGE))
        rc = _schedule(
            tmp_path, "--scheduler", "airflow", "--env", "aws", "--task-image", OTHER_IMAGE
        )
        assert rc == 0
        (dag,) = _dags(tmp_path / "out")
        assert OTHER_IMAGE in dag.read_text(encoding="utf-8")

    def test_kind_bash_turns_the_contract_off(self, tmp_path):
        _project(tmp_path, _contract("container", IMAGE))
        assert _schedule(tmp_path, "--scheduler", "airflow", "--task-kind", "bash") == 0
        (dag,) = _dags(tmp_path / "out")
        assert "BashOperator" in dag.read_text(encoding="utf-8")

    @pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
    def test_another_scheduler_refuses_a_declared_runner(self, tmp_path, scheduler, caplog):
        _project(tmp_path, _contract("container", IMAGE))
        with caplog.at_level(logging.ERROR):
            rc = _schedule(tmp_path, "--scheduler", scheduler)
        assert rc == 2
        assert "generate_schedule_task_kind_not_supported" in caplog.text
        assert "taskRunner" in caplog.text
        assert not list((tmp_path / "out").rglob("*"))

    def test_an_overlay_sets_the_digest_per_env(self, tmp_path):
        _project(tmp_path, _contract("container", IMAGE))
        overlays = tmp_path / Path(DEMO_CONTRACT_PATH).parent / "overlays"
        for env, image in (("blue", IMAGE), ("green", OTHER_IMAGE)):
            (overlays / f"{env}.yaml").write_text(
                yaml.safe_dump(
                    {
                        "builds": [
                            {
                                "id": _contract()["builds"][0]["id"],
                                "execution": {
                                    "orchestration": {
                                        "engine": "airflow",
                                        "airflow": {
                                            "taskRunner": {"kind": "container", "image": image}
                                        },
                                    }
                                },
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
        for env, image in (("blue", IMAGE), ("green", OTHER_IMAGE)):
            out = f"out-{env}"
            assert _schedule(tmp_path, "--scheduler", "airflow", "--env", env, "-o", out) == 0
            (dag,) = _dags(tmp_path / out)
            text = dag.read_text(encoding="utf-8")
            assert image in text
            assert (OTHER_IMAGE if image == IMAGE else IMAGE) not in text

    def test_a_contract_with_a_pod_and_no_namespace_exits_2(self, tmp_path, caplog):
        _project(tmp_path, _contract("kubernetes", IMAGE))
        with caplog.at_level(logging.ERROR):
            rc = _schedule(tmp_path, "--scheduler", "airflow")
        assert rc == 2 and "--task-namespace" in caplog.text


class TestGenerateArtifacts:
    def test_the_same_dag_as_generate_schedule(self, tmp_path):
        _project(tmp_path, _contract("container", IMAGE))
        assert _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws") == 0
        assert _artifacts(tmp_path, "--env", "aws") == 0
        (via_schedule,) = _dags(tmp_path / "out")
        (via_artifacts,) = _dags(tmp_path / "artifacts" / "schedule")
        text = via_artifacts.read_text(encoding="utf-8")
        assert "DockerOperator" in text and IMAGE in text
        assert text == via_schedule.read_text(encoding="utf-8")

    def test_without_the_allowlist_it_exits_2_and_names_the_variable(self, tmp_path, monkeypatch):
        monkeypatch.delenv(ALLOW)
        _project(tmp_path, _contract("container", IMAGE))
        result = _artifacts(tmp_path, "--env", "aws")
        assert isinstance(result, CLIError) and result.exit_code == 2
        assert result.event == NOT_ALLOWED
        assert ALLOW in str(result.context)

    def test_the_image_flag_makes_it_pass(self, tmp_path, monkeypatch):
        monkeypatch.delenv(ALLOW)
        _project(tmp_path, _contract("container", IMAGE))
        assert _artifacts(tmp_path, "--env", "aws", "--task-image", OTHER_IMAGE) == 0
        (dag,) = _dags(tmp_path / "artifacts" / "schedule")
        assert OTHER_IMAGE in dag.read_text(encoding="utf-8")

    def test_another_scheduler_refuses_a_declared_runner(self, tmp_path):
        doc = _contract("container", IMAGE)
        doc["orchestration"] = {"engine": "dagster"}
        _project(tmp_path, doc)
        result = _artifacts(tmp_path, "--env", "aws")
        assert isinstance(result, CLIError) and result.exit_code == 2
        assert result.event == "generate_schedule_task_kind_not_supported"
        assert "taskRunner" in str(result.context)

    def test_kind_bash_turns_the_contract_off(self, tmp_path):
        _project(tmp_path, _contract("container", IMAGE))
        assert _artifacts(tmp_path, "--env", "aws", "--task-kind", "bash") == 0
        (dag,) = _dags(tmp_path / "artifacts" / "schedule")
        assert "BashOperator" in dag.read_text(encoding="utf-8")


# -----------------------------------------------------------------------------
# one planner: every refusal comes before anything is written or cleared
# -----------------------------------------------------------------------------

TASK_FLAGS_ONLY_WITH_A_KIND = "only apply with --task-kind"


def _plan(
    contract: Dict[str, Any],
    *,
    engine: Optional[str] = None,
    emits_schedule: bool = True,
    **flags: Any,
) -> _container.TaskPlan:
    return _container.task_plan_from_args(
        _flags(**flags), contract, engine=engine, env="aws", emits_schedule=emits_schedule
    )


def _plan_refusal(contract: Dict[str, Any], **kwargs: Any) -> fluid_apply.ScheduleRenderError:
    with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
        _plan(contract, **kwargs)
    return caught.value


def _nothing_scheduled(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract["builds"][0]["execution"]["trigger"] = {"type": "continuous"}
    return contract


class TestFlagsWithNoRunnerAreRefused:
    """A ``--task-*`` flag that no runner of the scheduled builds uses is never ignored."""

    def test_a_flag_with_engine_none(self):
        doc = _contract()
        doc["orchestration"] = {"engine": "none"}
        error = _plan_refusal(doc, engine="none", task_image=IMAGE)
        assert TASK_FLAGS_ONLY_WITH_A_KIND in str(error)

    def test_a_flag_when_the_emit_set_has_no_schedule(self):
        error = _plan_refusal(_contract(), emits_schedule=False, task_image=IMAGE)
        assert TASK_FLAGS_ONLY_WITH_A_KIND in str(error)

    def test_a_flag_when_no_build_is_scheduled(self):
        error = _plan_refusal(_nothing_scheduled(_contract()), task_env=["WAREHOUSE_REGION"])
        assert TASK_FLAGS_ONLY_WITH_A_KIND in str(error)

    @pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
    @pytest.mark.parametrize(
        "flags",
        [
            {"task_env": ["WAREHOUSE_REGION"]},
            {"task_image": IMAGE},
            {"task_verify_release": "/release"},
            {"task_run_as_user": "10001"},
            {"task_project_dir": "/work"},
        ],
    )
    @pytest.mark.parametrize("block", [{"kind": "bash"}, {}])
    def test_another_scheduler_refuses_any_flag_even_over_a_bash_block(
        self, scheduler, flags, block
    ):
        doc = _contract()
        doc["builds"][0]["execution"]["orchestration"] = {
            "engine": "airflow",
            "airflow": {"taskRunner": block},
        }
        error = _plan_refusal(doc, engine=scheduler, **flags)
        assert TASK_FLAGS_ONLY_WITH_A_KIND in str(error)

    def test_a_kind_flag_with_no_schedule_emit_is_refused(self):
        error = _plan_refusal(
            _contract(), emits_schedule=False, task_kind="container", task_image=IMAGE
        )
        assert "--emit" in str(error) and "schedule" in str(error)

    def test_nothing_to_refuse_without_flags_or_blocks(self):
        for engine, emits in ((None, True), ("none", True), (None, False), ("dagster", True)):
            plan = _plan(_contract(), engine=engine, emits_schedule=emits)
            assert not plan.active


class TestPlanChecksTheScheduledDags:
    def test_a_block_on_a_build_with_no_schedule_is_refused_by_the_plan(self):
        doc = _two_builds({}, {"kind": "container", "image": IMAGE})
        doc["builds"][1]["execution"]["trigger"] = {"type": "continuous"}
        error = _plan_refusal(doc)
        assert "ingest_loans" in str(error) and "no task of a DAG runs it" in str(error)

    def test_two_runners_in_one_dag_are_refused_by_the_plan(self):
        doc = _two_builds(
            {"kind": "container", "image": IMAGE},
            {"kind": "container", "image": OTHER_IMAGE},
            chained=True,
        )
        error = _plan_refusal(doc)
        assert "one DAG" in str(error) and "ingest_books" in str(error)

    def test_one_runner_per_dag_over_two_dags_is_fine(self):
        doc = _two_builds(
            {"kind": "container", "image": IMAGE}, {"kind": "container", "image": OTHER_IMAGE}
        )
        assert _plan(doc).active

    @pytest.mark.parametrize(
        "flags",
        [
            {"task_env": ["WAREHOUSE_REGION"]},
            {"task_verify_release": "/release"},
            {"task_run_as_user": "10001"},
        ],
    )
    def test_a_runner_only_flag_needs_every_scheduled_build_to_run_in_the_image(self, flags):
        doc = _two_builds({}, {"kind": "container", "image": IMAGE}, chained=True)
        error = _plan_refusal(doc, **flags)
        assert "ingest_books" in str(error) and "ingest_loans" not in str(error)

    @pytest.mark.parametrize(
        "flags",
        [
            {},
            {"task_secret": "loans-credentials"},  # pragma: allowlist secret
            {"task_service_account": "loans-runner"},
        ],
    )
    def test_a_pod_flag_needs_every_scheduled_build_to_run_in_a_pod(self, flags):
        doc = _two_builds({}, {"kind": "kubernetes", "image": IMAGE}, chained=True)
        error = _plan_refusal(doc, task_namespace="data-jobs", **flags)
        assert "ingest_books" in str(error)

    def test_the_flags_pass_when_every_scheduled_build_has_a_runner(self):
        doc = _two_builds(
            {"kind": "container", "image": IMAGE}, {"kind": "container", "image": IMAGE}
        )
        plan = _plan(doc, task_env=["WAREHOUSE_REGION"], task_run_as_user="10001")
        assert {r.run_as_user for r in plan.runners()} == {10001}

    def test_a_kind_flag_gives_every_build_a_runner_so_the_flags_pass(self):
        doc = _two_builds({}, {"kind": "container", "image": IMAGE}, chained=True)
        plan = _plan(doc, task_kind="container", task_image=IMAGE, task_env=["A"])
        assert plan.active


# -----------------------------------------------------------------------------
# the two commands refuse the same inputs, and nothing under the output moves
# -----------------------------------------------------------------------------


def _tree(root: Path) -> Dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _idle_block() -> Dict[str, Any]:
    doc = _two_builds({}, {"kind": "container", "image": IMAGE})
    doc["builds"][1]["execution"]["trigger"] = {"type": "continuous"}
    return doc


def _two_images() -> Dict[str, Any]:
    return _two_builds(
        {"kind": "container", "image": IMAGE},
        {"kind": "container", "image": OTHER_IMAGE},
        chained=True,
    )


def _mixed_dag() -> Dict[str, Any]:
    return _two_builds({}, {"kind": "container", "image": IMAGE}, chained=True)


def _dagster_over_a_bash_block() -> Dict[str, Any]:
    doc = _contract("bash")
    doc["orchestration"] = {"engine": "dagster"}
    return doc


def _engine_none() -> Dict[str, Any]:
    doc = _contract()
    doc["orchestration"] = {"engine": "none"}
    return doc


#: name: (the second run's contract, the flags that make it bad)
BAD_SECOND_RUNS = {
    "a block on a build with no schedule": (_idle_block, ()),
    "two runners in one dag": (_two_images, ()),
    "a runner flag over a mixed dag": (_mixed_dag, ("--task-env", "WAREHOUSE_REGION")),
    "a flag with another scheduler": (
        _dagster_over_a_bash_block,
        ("--task-env", "WAREHOUSE_REGION"),
    ),
    "a flag with engine none": (_engine_none, ("--task-image", IMAGE)),
}


class TestBadSecondRunLeavesTheFirstRunInPlace:
    @pytest.mark.parametrize("case", sorted(BAD_SECOND_RUNS))
    def test_generate_artifacts(self, tmp_path, case):
        build, flags = BAD_SECOND_RUNS[case]
        _project(tmp_path, _contract("container", IMAGE))
        assert _artifacts(tmp_path, "--env", "aws") == 0
        before = _tree(tmp_path / "artifacts")
        assert "MANIFEST.json" in before and len(before) > 1
        _project(tmp_path, build())
        result = _artifacts(tmp_path, "--env", "aws", *flags)
        assert isinstance(result, CLIError) and result.exit_code == 2, result
        assert result.event == "generate_artifacts_invalid_task_runner"
        assert _tree(tmp_path / "artifacts") == before

    @pytest.mark.parametrize("case", sorted(BAD_SECOND_RUNS))
    def test_generate_schedule(self, tmp_path, case, caplog):
        build, flags = BAD_SECOND_RUNS[case]
        _project(tmp_path, _contract("container", IMAGE))
        assert _schedule(tmp_path, "--scheduler", "airflow", "--env", "aws") == 0
        before = _tree(tmp_path / "out")
        _project(tmp_path, build())
        with caplog.at_level(logging.ERROR):
            rc = _schedule(tmp_path, "--env", "aws", "--overwrite", *flags)
        assert rc == 2
        assert "generate_schedule_invalid_task_runner" in caplog.text
        assert _tree(tmp_path / "out") == before

    @pytest.mark.parametrize(
        "emit, flags",
        [
            ("odcs", ("--task-image", IMAGE)),
            ("odcs", ("--task-env", "WAREHOUSE_REGION")),
            ("schedule", ("--task-run-as-user", "10001")),
        ],
    )
    def test_a_flag_no_runner_uses_is_exit_2_for_every_emit_set(self, tmp_path, emit, flags):
        doc = _contract()
        if emit == "schedule":
            _nothing_scheduled(doc)
        _project(tmp_path, doc)
        result = _artifacts(tmp_path, "--env", "aws", "--emit", emit, *flags)
        assert isinstance(result, CLIError) and result.exit_code == 2, result
        assert result.event == "generate_artifacts_invalid_task_runner"
        assert not (tmp_path / "artifacts").exists()


class TestKindFlagWithoutImage:
    def test_artifacts_matches_schedule_when_the_contract_names_the_image(self, tmp_path):
        _project(tmp_path, _contract("container", IMAGE))
        flags = ("--env", "aws", "--task-kind", "container")
        assert _schedule(tmp_path, "--scheduler", "airflow", *flags) == 0
        assert _artifacts(tmp_path, *flags) == 0
        (via_schedule,) = _dags(tmp_path / "out")
        (via_artifacts,) = _dags(tmp_path / "artifacts" / "schedule")
        assert via_artifacts.read_bytes() == via_schedule.read_bytes()
        assert IMAGE in via_artifacts.read_text(encoding="utf-8")

    def test_both_refuse_when_no_source_names_an_image(self, tmp_path, caplog):
        _project(tmp_path, _contract())
        flags = ("--env", "aws", "--task-kind", "container")
        with caplog.at_level(logging.ERROR):
            assert _schedule(tmp_path, "--scheduler", "airflow", *flags) == 2
        assert "needs --task-image" in caplog.text
        result = _artifacts(tmp_path, *flags)
        assert isinstance(result, CLIError) and result.exit_code == 2
        assert "needs --task-image" in str(result.context)

    def test_an_image_the_allowlist_does_not_list_is_refused_by_both(self, tmp_path, monkeypatch):
        monkeypatch.setenv(ALLOW, "registry.example/other")
        _project(tmp_path, _contract("container", IMAGE))
        flags = ("--env", "aws", "--task-kind", "container")
        assert _schedule(tmp_path, "--scheduler", "airflow", *flags) == 2
        result = _artifacts(tmp_path, *flags)
        assert isinstance(result, CLIError) and result.event == NOT_ALLOWED


# -----------------------------------------------------------------------------
# the block is read as strictly as the schema reads it
# -----------------------------------------------------------------------------


def _with_block(block: Any) -> Dict[str, Any]:
    doc = _contract()
    doc["builds"][0]["execution"]["orchestration"] = {
        "engine": "airflow",
        "airflow": {"taskRunner": block},
    }
    return doc


class TestStrictBlock:
    @pytest.mark.parametrize(
        "kind", ["", 0, False, {}, [], None, "Container", "swarm", 1, ["bash"]]
    )
    def test_a_kind_that_is_not_one_of_the_three_is_refused(self, kind):
        error = _refusal(_with_block({"kind": kind}))
        assert "is not one of bash, container, kubernetes" in str(error)

    @pytest.mark.parametrize("kind", ["", 0, False, {}, []])
    def test_a_falsy_kind_does_not_fall_back_to_bash(self, kind):
        error = _refusal(_with_block({"kind": kind, "image": IMAGE}))
        assert "is not one of" in str(error)

    @pytest.mark.parametrize("image", [0, 12, False, {}, [], ["a"], {"name": "x"}, 1.5])
    def test_an_image_must_be_a_string(self, image):
        error = _refusal(_with_block({"kind": "container", "image": image}))
        assert "image" in str(error) and "string" in str(error)

    def test_a_kind_flag_does_not_hide_a_bad_block(self):
        error = _refusal(_with_block({"kind": "swarm"}), task_kind="bash")
        assert "swarm" in str(error)

    @pytest.mark.parametrize("kind", ["bash", "container", "kubernetes"])
    def test_each_of_the_three_is_read(self, kind):
        block = {"kind": kind} if kind == "bash" else {"kind": kind, "image": IMAGE}
        flags = {"task_namespace": "data-jobs"} if kind == "kubernetes" else {}
        assert _plan(_with_block(block), **flags) is not None


# -----------------------------------------------------------------------------
# a refusal never echoes an unbounded value
# -----------------------------------------------------------------------------

HUGE = 10 * 1024 * 1024
SMALL = 1500


class TestRefusalsStayBounded:
    def test_a_huge_image(self):
        error = _refusal(_with_block({"kind": "container", "image": "a" * HUGE}))
        assert len(str(error)) < SMALL

    def test_a_huge_tag_only_image_shows_a_cut_value(self):
        error = _refusal(_with_block({"kind": "container", "image": "r.example/x:" + "t" * HUGE}))
        assert len(str(error)) < SMALL and "..." in str(error)

    def test_a_huge_kind(self):
        error = _refusal(_with_block({"kind": "k" * HUGE}))
        assert len(str(error)) < SMALL and "..." in str(error)

    def test_a_huge_non_string_kind(self):
        error = _refusal(_with_block({"kind": ["k" * HUGE]}))
        assert len(str(error)) < SMALL

    def test_a_huge_build_id(self):
        doc = _with_block({"kind": "container"})
        doc["builds"][0]["id"] = "b" * HUGE
        error = _plan_refusal(doc)
        assert len(str(error)) < SMALL and "..." in str(error)

    def test_a_huge_build_id_in_a_plan_refusal(self):
        doc = _two_builds({}, {"kind": "container", "image": IMAGE})
        doc["builds"][1]["id"] = "c" * HUGE
        doc["builds"][1]["execution"]["trigger"] = {"type": "continuous"}
        error = _plan_refusal(doc)
        assert len(str(error)) < SMALL

    def test_a_huge_extra_key(self):
        error = _refusal(_with_block({"kind": "container", "image": IMAGE, "x" * HUGE: 1}))
        assert len(str(error)) < SMALL

    def test_a_huge_image_flag(self):
        with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
            _container.task_runner_from_args(_flags(task_kind="container", task_image="a" * HUGE))
        assert len(str(caught.value)) < SMALL

    def test_the_cut_keeps_the_start_of_the_value(self):
        error = _refusal(_with_block({"kind": "swarm" + "k" * 500}))
        assert "swarm" in str(error)


class TestAnotherSchedulerRefusesEveryFlag:
    """``--scheduler dagster|prefect`` has no fluid apply DAG for any ``--task-*`` flag to shape."""

    @pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
    @pytest.mark.parametrize(
        "flag",
        [
            ("--task-env", "WAREHOUSE_REGION"),
            ("--task-image", IMAGE),
            ("--task-verify-release", "/release"),
            ("--task-run-as-user", "10001"),
        ],
    )
    @pytest.mark.parametrize("block", ["bash", None])
    def test_a_flag_is_exit_2_whatever_the_blocks_say(self, tmp_path, scheduler, flag, block):
        _project(tmp_path, _contract(block))
        assert _schedule(tmp_path, "--scheduler", scheduler, *flag) == 2
        assert not list((tmp_path / "out").rglob("*"))
