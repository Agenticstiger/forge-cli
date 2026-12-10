# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Container and Kubernetes task kinds of the generated ``fluid apply`` DAGs (``--task-kind``).

Airflow is not needed here: the generated file runs against stand-in modules that keep each
operator's arguments, so what a DAG says is compared with what the bash DAG says for the same
contract. ``test_fluid_apply_container_airflow_live.py`` parses the same files in a real Airflow.
"""

from __future__ import annotations

import argparse
import ast
import os
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import generate_schedule
from fluid_build.observability.run_id import SCHEDULER_JOB_ENV, SCHEDULER_RUN_ID_ENV
from fluid_build.schedulers.airflow import _container, fluid_apply
from tests.cli._schedule_dag_fixtures import (
    DEMO_CONTRACT,
    DEMO_CONTRACT_PATH,
    _asset_modules,
    _module,
    write_project,
)
from tests.schedulers.fluid_apply_fixtures import CASES, GRAPH_CASES

DIGEST = "sha256:" + "a" * 64
IMAGE = f"registry.example/library/ledger@{DIGEST}"
GOLDEN = Path(__file__).parent / "golden" / "fluid_apply_container"


def _args(**given: Any) -> argparse.Namespace:
    base: Dict[str, Any] = {
        "task_kind": "container",
        "task_image": IMAGE,
        "task_project_dir": None,
        "task_env": None,
        "task_namespace": None,
        "task_secret": None,
        "task_service_account": None,
        "task_verify_release": None,
    }
    base.update(given)
    return argparse.Namespace(**base)


def _runner(**given: Any) -> _container.TaskRunner:
    runner = _container.task_runner_from_args(_args(**given))
    assert runner is not None
    return runner


DOCKER = _runner(task_env=["WAREHOUSE_REGION"])
POD = _runner(
    task_kind="kubernetes",
    task_namespace="data-jobs",
    task_secret="ledger-credentials",  # pragma: allowlist secret
    task_env=["WAREHOUSE_REGION"],
)


# -----------------------------------------------------------------------------
# a stand-in Airflow that keeps each operator's arguments
# -----------------------------------------------------------------------------


class _Op:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.task_id = kwargs.get("task_id")
        LOADED.ops.append(self)

    def __rshift__(self, other: Any) -> Any:
        targets = other if isinstance(other, list) else [other]
        LOADED.edges.extend((self.task_id, t.task_id) for t in targets)
        return other

    def __rrshift__(self, others: List[Any]) -> Any:
        LOADED.edges.extend((o.task_id, self.task_id) for o in others)
        return self


class _DockerBase(_Op):
    def execute(self, context: Any) -> Dict[str, str]:
        return dict(self.environment)  # what the container would be started with

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.environment = kwargs.get("environment")


class _PodBase(_Op):
    def build_pod_request_obj(self, context: Any = None) -> Any:
        return SimpleNamespace(spec=SimpleNamespace(automount_service_account_token=True))


@dataclass
class _Loaded:
    ops: List[_Op] = field(default_factory=list)
    edges: List[Any] = field(default_factory=list)
    dag: Dict[str, Any] = field(default_factory=dict)
    namespace: Dict[str, Any] = field(default_factory=dict)


LOADED = _Loaded()


def _load(source: str, monkeypatch: pytest.MonkeyPatch, *, docker: bool = True, pod: bool = True):
    """Run a generated DAG file against the stand-in modules; return what it built."""
    global LOADED
    LOADED = _Loaded()
    loaded = LOADED

    class _DAG:
        def __init__(self, **kwargs: Any) -> None:
            loaded.dag = kwargs

        def __enter__(self) -> "_DAG":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

    sdk, asset_modules = _asset_modules(True)
    stubs: Dict[str, Optional[types.ModuleType]] = {
        "pendulum": _module("pendulum", datetime=lambda *a, **kw: ("dt", a, kw.get("tz"))),
        "airflow": _module("airflow", DAG=_DAG),
        "airflow.sdk": _module("airflow.sdk", DAG=_DAG, **sdk),
        "airflow.providers": _module("airflow.providers"),
        **asset_modules,
    }
    docker_mod = "airflow.providers.docker.operators.docker"
    pod_mod = "airflow.providers.cncf.kubernetes.operators.pod"
    for name in ("airflow.providers.docker", "airflow.providers.docker.operators"):
        stubs[name] = _module(name) if docker else None
    stubs[docker_mod] = _module(docker_mod, DockerOperator=_DockerBase) if docker else None
    for name in (
        "airflow.providers.cncf",
        "airflow.providers.cncf.kubernetes",
        "airflow.providers.cncf.kubernetes.operators",
    ):
        stubs[name] = _module(name) if pod else None
    stubs[pod_mod] = _module(pod_mod, KubernetesPodOperator=_PodBase) if pod else None
    models = _module(
        "kubernetes.client.models",
        V1EnvVar=lambda **kw: SimpleNamespace(**{"value": None, "value_from": None, **kw}),
        V1EnvVarSource=lambda **kw: SimpleNamespace(**kw),
        V1SecretKeySelector=lambda **kw: SimpleNamespace(**kw),
    )
    client = _module("kubernetes.client", models=models)
    stubs["kubernetes"] = _module("kubernetes", client=client) if pod else None
    stubs["kubernetes.client"] = client if pod else None
    stubs["kubernetes.client.models"] = models if pod else None
    for name, mod in stubs.items():
        monkeypatch.setitem(sys.modules, name, mod)
    namespace: Dict[str, Any] = {"__name__": "generated_dag"}
    exec(compile(source, "generated_dag.py", "exec"), namespace)  # noqa: S102 - test harness
    loaded.namespace = namespace
    return loaded


def _bash_view(source: str, monkeypatch: pytest.MonkeyPatch):
    """The bash DAG's tasks and edges, through the shared stand-in loader."""
    from tests.cli._schedule_dag_fixtures import load_dag

    loaded = load_dag(source, monkeypatch)
    return loaded.tasks, loaded.edges, loaded.dag


def _render(contract: Dict[str, Any], env: Optional[str], path: str, runner=None) -> Dict[str, str]:
    return fluid_apply.render_fluid_apply_dags(contract, env=env, contract_path=path, runner=runner)


# -----------------------------------------------------------------------------
# what a container DAG says
# -----------------------------------------------------------------------------


class TestContainerRender:
    def test_one_build_runs_fluid_apply_in_the_image(self, monkeypatch):
        ((name, source),) = _render(*CASES["demo_env_aws"], runner=DOCKER).items()
        ast.parse(source)
        assert "BashOperator" not in source and "BASH_COMMAND" not in source
        loaded = _load(source, monkeypatch)
        task = next(o for o in loaded.ops if o.task_id == "fluid_apply")
        assert task.kwargs["image"] == IMAGE
        assert task.kwargs["entrypoint"] == ["fluid"]
        assert task.kwargs["command"] == [
            "apply",
            f"/workspace/{CASES['demo_env_aws'][2]}",
            "--env",
            "aws",
            "--mode",
            "amend-and-build",
            "--build-id",
            loaded.namespace["BUILD_ID"],
            "--yes",
            "--ensure-opentofu",
        ]
        assert task.kwargs["working_dir"] == "/workspace"
        assert task.kwargs["auto_remove"] == "success"
        assert task.kwargs["environment"] == {
            SCHEDULER_JOB_ENV: "{{ dag.dag_id }}",
            SCHEDULER_RUN_ID_ENV: "{{ run_id }}",
        }

    def test_no_env_means_no_env_flag(self, monkeypatch):
        ((_, source),) = _render(*CASES["demo"], runner=DOCKER).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        assert "--env" not in task.kwargs["command"]

    def test_the_markers_other_commands_read_survive(self, tmp_path):
        files = _render(*CASES["demo_env_aws"], runner=DOCKER)
        for name, source in files.items():
            (tmp_path / name).write_text(source, encoding="utf-8")
            product_env = fluid_apply.rendered_dag_of(tmp_path / name)
            assert product_env is not None
            assert product_env[1] == "aws"
            assert source.startswith('"""Scheduled fluid build')

    def test_schedule_sync_reads_a_container_dag(self, tmp_path):
        from fluid_build.cli import schedule_sync

        files = _render(*CASES["demo_env_aws"], runner=POD)
        scope = tmp_path / "schedule" / "product__aws"
        scope.mkdir(parents=True)
        for name, source in files.items():
            (scope / name).write_text(source, encoding="utf-8")
        facts = schedule_sync._dag_facts(next(scope.glob("*.py")))
        assert facts is not None

    @pytest.mark.parametrize("case", sorted({*CASES, *GRAPH_CASES} - {"mixed_triggers"}))
    @pytest.mark.parametrize("runner", [DOCKER, POD], ids=["docker", "pod"])
    def test_every_dag_shape_keeps_its_tasks_edges_and_rules(self, case, runner, monkeypatch):
        """Keepalive, maintenance, graphs, pools and outlets are the same as the bash DAG's."""
        contract, env, path = {**CASES, **GRAPH_CASES}[case]
        bash = _render(contract, env, path)
        boxed = _render(contract, env, path, runner=runner)
        assert set(bash) == set(boxed)
        for name in bash:
            b_tasks, b_edges, b_dag = _bash_view(bash[name], monkeypatch)
            loaded = _load(boxed[name], monkeypatch)
            tasks = [o for o in loaded.ops if o.task_id != "fluid_verify_release"]
            assert [t.task_id for t in tasks] == [t["task_id"] for t in b_tasks]
            for index, mine in enumerate(tasks):
                theirs = b_tasks[index]
                for key in (
                    "retries",
                    "execution_timeout",
                    "trigger_rule",
                    "outlets",
                    "pool",
                    "pool_slots",
                ):
                    assert mine.kwargs.get(key) == theirs.get(key), (name, mine.task_id, key)
            assert loaded.edges == b_edges
            for key in ("dag_id", "schedule", "catchup", "max_active_runs", "default_args"):
                assert loaded.dag.get(key) == b_dag.get(key), (name, key)

    def test_keepalive_and_maintenance_use_their_own_modes(self, monkeypatch):
        files = _render(*GRAPH_CASES["kept_alive_stream_maintained"], runner=DOCKER)
        commands = {}
        for name, source in files.items():
            loaded = _load(source, monkeypatch)
            commands[name] = loaded.ops[0].kwargs["command"]
        joined = [" ".join(c) for c in commands.values()]
        assert any("--mode reconcile" in c and "--ensure-opentofu" not in c for c in joined)
        assert any(
            "--mode maintain --expose-id" in c and "--ensure-opentofu" not in c for c in joined
        )

    def test_the_timeout_follows_the_task(self, monkeypatch):
        ((_, source),) = _render(*CASES["demo"], runner=DOCKER).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        assert task.kwargs["timeout"] == 3 * 3600


class TestVerifyRelease:
    def test_a_verify_task_runs_before_every_root_task(self, monkeypatch):
        runner = _runner(task_verify_release="/release")
        contract, env, path = GRAPH_CASES["events_pipeline"]
        for name, source in _render(contract, env, path, runner=runner).items():
            loaded = _load(source, monkeypatch)
            verify = next(o for o in loaded.ops if o.task_id == "fluid_verify_release")
            assert verify.kwargs["command"] == ["runs", "verify-release", "/release"]
            assert verify.kwargs["retries"] == 0
            roots = {
                o.task_id
                for o in loaded.ops
                if o.task_id != "fluid_verify_release"
                and not any(t == o.task_id for _, t in loaded.edges if _ != "fluid_verify_release")
            }
            assert {t for s, t in loaded.edges if s == "fluid_verify_release"} == roots

    def test_the_command_is_one_the_cli_has(self):
        from fluid_build.cli import build_parser

        parsed = build_parser().parse_args(["runs", "verify-release", "/release"])
        assert parsed is not None


# -----------------------------------------------------------------------------
# the image and every other flag
# -----------------------------------------------------------------------------


class TestImageAndFlags:
    @pytest.mark.parametrize(
        "image",
        [
            "registry.example/library/ledger:latest",
            "registry.example/library/ledger:1.2",
            "registry.example/library/ledger",
            f"registry.example/library/ledger@sha256:{'a' * 63}",
            f"registry.example/library/ledger@sha256:{'a' * 65}",
            f"registry.example/library/ledger@sha256:{'A' * 64}",
            f"registry.example/library/ledger@sha512:{'a' * 64}",
            f"registry.example/library/led ger@{DIGEST}",
            f"registry.example/library/ledger @{DIGEST}",
            f"{{{{x}}}}@{DIGEST}",
            f"a'@{DIGEST}",
            f'a"@{DIGEST}',
            f"a$b@{DIGEST}",
            f"Registry.example/Ledger@{DIGEST}",
            f"registry.example/library/ledger@{DIGEST}\n",
            f"registry.example/library/ledger@{DIGEST}; rm -rf /",
            "",
        ],
    )
    def test_anything_but_a_digest_pinned_name_is_refused(self, image):
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_runner_from_args(_args(task_image=image))

    @pytest.mark.parametrize(
        "image",
        [
            f"ledger@{DIGEST}",
            f"registry.example:5000/library/ledger@{DIGEST}",
            f"registry.example/library/ledger:1.2@{DIGEST}",
        ],
    )
    def test_a_pinned_name_is_accepted(self, image):
        assert _container.task_runner_from_args(_args(task_image=image)).image == image

    def test_a_kind_needs_its_image(self):
        with pytest.raises(fluid_apply.ScheduleRenderError, match="--task-image"):
            _container.task_runner_from_args(_args(task_image=None))

    @pytest.mark.parametrize(
        "given",
        [
            {"task_image": IMAGE},
            {"task_env": ["NAME"]},
            {"task_namespace": "ns"},
            {"task_verify_release": "/release"},
        ],
    )
    def test_a_setting_without_a_container_kind_is_refused_not_ignored(self, given):
        args = _args(task_kind=None, **{"task_image": None, **given})
        with pytest.raises(fluid_apply.ScheduleRenderError, match="only apply with --task-kind"):
            _container.task_runner_from_args(args)

    def test_no_flag_at_all_is_the_bash_task(self):
        assert _container.task_runner_from_args(_args(task_kind=None, task_image=None)) is None
        assert _container.task_runner_from_args(argparse.Namespace()) is None

    @pytest.mark.parametrize(
        "name", ["AIRFLOW_X", "airflow__core__x", "AIRFLOW", "1BAD", "a-b", "a b", "", "A=B"]
    )
    def test_env_names_that_cannot_pass_are_refused(self, name):
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_runner_from_args(_args(task_env=[name]))

    @pytest.mark.parametrize("name", [SCHEDULER_JOB_ENV, SCHEDULER_RUN_ID_ENV])
    def test_the_tasks_own_run_names_are_refused(self, name):
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_runner_from_args(_args(task_env=[name]))

    @pytest.mark.parametrize(
        "path", ["relative/dir", "/a/../b", "/a/.hidden", "/a b", "/a{{x}}", "/a$b", "/"]
    )
    def test_project_dir_is_an_absolute_plain_path(self, path):
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_runner_from_args(_args(task_project_dir=path))

    def test_project_dir_is_used(self, monkeypatch):
        runner = _runner(task_project_dir="/srv/product")
        ((_, source),) = _render(*CASES["demo"], runner=runner).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        assert task.kwargs["command"][1] == f"/srv/product/{CASES['demo'][2]}"
        assert task.kwargs["working_dir"] == "/srv/product"


class TestKubernetesFlags:
    def test_a_namespace_is_required(self):
        with pytest.raises(fluid_apply.ScheduleRenderError, match="--task-namespace"):
            _container.task_runner_from_args(_args(task_kind="kubernetes"))

    @pytest.mark.parametrize(
        "namespace", ["Data", "data_jobs", "-a", "a-", "a.b", "a" * 64, "a b", "{{x}}"]
    )
    def test_namespace_is_a_dns_label(self, namespace):
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_runner_from_args(
                _args(task_kind="kubernetes", task_namespace=namespace)
            )

    @pytest.mark.parametrize("secret", ["Bad", "a_b", "a..b", ".a", "a" * 254, "{{x}}", "a b"])
    def test_secret_is_a_dns_subdomain(self, secret):
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _container.task_runner_from_args(
                _args(task_kind="kubernetes", task_namespace="ns", task_secret=secret)
            )

    def test_kubernetes_settings_are_refused_on_a_container(self):
        with pytest.raises(fluid_apply.ScheduleRenderError, match="--task-namespace"):
            _container.task_runner_from_args(_args(task_namespace="ns"))

    def test_variables_need_a_secret_to_come_from(self):
        runner = _runner(task_kind="kubernetes", task_namespace="ns")
        with pytest.raises(fluid_apply.ScheduleRenderError, match="--task-secret"):
            _render(*CASES["demo"], runner=runner)

    def test_a_pod_reads_every_variable_from_the_secret_and_holds_no_value(self, monkeypatch):
        ((_, source),) = _render(*CASES["demo"], runner=POD).items()
        loaded = _load(source, monkeypatch)
        task = next(o for o in loaded.ops if o.task_id == "fluid_apply")
        namespace = loaded.namespace
        env_vars = task.kwargs["env_vars"]
        from_secret = [e for e in env_vars if e.value_from is not None]
        assert [e.name for e in from_secret] == namespace["TASK_ENV_NAMES"].split()
        assert all(e.value is None for e in from_secret)
        for e in from_secret:
            selector = e.value_from.secret_key_ref
            assert (selector.name, selector.key, selector.optional) == (
                "ledger-credentials",
                e.name,
                True,
            )
        plain = {e.name: e.value for e in env_vars if e.value_from is None}
        assert plain == {
            SCHEDULER_JOB_ENV: "{{ dag.dag_id }}",
            SCHEDULER_RUN_ID_ENV: "{{ run_id }}",
        }
        assert task.kwargs["namespace"] == "data-jobs"
        assert task.kwargs["cmds"] == ["fluid"]
        assert task.kwargs["on_finish_action"] == "delete_pod"
        assert task.kwargs["image_pull_policy"] == "IfNotPresent"

    def test_the_pod_drops_every_capability_and_privilege_escalation(self, monkeypatch):
        ((_, source),) = _render(*CASES["demo"], runner=POD).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        context = task.kwargs["container_security_context"]
        assert context["allowPrivilegeEscalation"] is False
        assert context["capabilities"] == {"drop": ["ALL"]}

    def test_no_service_account_token_is_mounted_unless_one_is_named(self, monkeypatch):
        ((_, source),) = _render(*CASES["demo"], runner=POD).items()
        loaded = _load(source, monkeypatch)
        task = next(o for o in loaded.ops if o.task_id == "fluid_apply")
        assert "service_account_name" not in task.kwargs
        pod = task.build_pod_request_obj({})
        assert pod.spec.automount_service_account_token is False

        named = _runner(
            task_kind="kubernetes",
            task_namespace="data-jobs",
            task_secret="ledger-credentials",  # pragma: allowlist secret
            task_service_account="ledger-runner",
        )
        ((_, source),) = _render(*CASES["demo"], runner=named).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        assert task.kwargs["service_account_name"] == "ledger-runner"
        assert task.build_pod_request_obj({}).spec.automount_service_account_token is True


# -----------------------------------------------------------------------------
# values: names only, never a value; the worker's own settings never pass
# -----------------------------------------------------------------------------


class TestEnvironmentValues:
    def test_the_file_holds_names_and_never_a_value(self, monkeypatch):
        monkeypatch.setenv("WAREHOUSE_REGION", "value-that-must-not-leak")
        monkeypatch.setenv("PGPASSWORD", "another-secret-value")
        for runner in (DOCKER, POD):
            for source in _render(*CASES["demo"], runner=runner).values():
                assert "value-that-must-not-leak" not in source
                assert "another-secret-value" not in source
                assert "WAREHOUSE_REGION" in source

    def test_a_docker_task_gets_declared_names_at_run_time(self, monkeypatch):
        ((_, source),) = _render(*CASES["demo"], runner=DOCKER).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        assert task.environment == {
            SCHEDULER_JOB_ENV: "{{ dag.dag_id }}",
            SCHEDULER_RUN_ID_ENV: "{{ run_id }}",
        }, "at parse time only the run constants are there"
        monkeypatch.setenv("WAREHOUSE_REGION", "eu-west-9")
        monkeypatch.setenv("PGHOST", "db.example")
        monkeypatch.setenv("PGPASSWORD", "run-time-secret")
        monkeypatch.setenv("UNDECLARED", "never")
        monkeypatch.setenv("AIRFLOW__CORE__FERNET_KEY", "never")
        monkeypatch.setenv("AIRFLOW_CONN_X", "never")
        monkeypatch.setenv("FLUID_DAG_ENV_PASSTHROUGH", "EXTRA_NAME AIRFLOW_Y bad-name")
        monkeypatch.setenv("EXTRA_NAME", "extra-value")
        monkeypatch.setenv(SCHEDULER_JOB_ENV, "worker-claims-another-dag")
        seen = task.execute({})
        assert seen["WAREHOUSE_REGION"] == "eu-west-9"
        assert seen["PGHOST"] == "db.example"
        assert seen["PGPASSWORD"] == "run-time-secret"  # pragma: allowlist secret
        assert seen["EXTRA_NAME"] == "extra-value"
        assert "UNDECLARED" not in seen
        assert not [k for k in seen if k.upper().startswith("AIRFLOW")]
        assert "bad-name" not in seen
        assert seen[SCHEDULER_JOB_ENV] == "{{ dag.dag_id }}", "the run's own value wins"

    def test_contract_names_that_start_airflow_are_dropped_like_the_bash_task(self):
        runner = _runner()
        assert runner.names_for(["AIRFLOW__X", "PGHOST", "bad name"]) == ("PGHOST",)


# -----------------------------------------------------------------------------
# a flag a path cannot honour is refused
# -----------------------------------------------------------------------------


def _generate(tmp_path: Path, *argv: str, contract: str = DEMO_CONTRACT) -> int:
    write_project(tmp_path, contract)
    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        parser = argparse.ArgumentParser()
        generate_schedule.register_subcommand(parser.add_subparsers())
        args = parser.parse_args(["schedule", DEMO_CONTRACT_PATH, "-o", "out", *argv])
        import logging

        return int(generate_schedule.run(args, logging.getLogger("test.container")))
    finally:
        os.chdir(cwd)


class TestCommandLine:
    def test_container_dag_is_written(self, tmp_path):
        rc = _generate(
            tmp_path,
            "--scheduler",
            "airflow",
            "--env",
            "dev",
            "--task-kind",
            "container",
            "--task-image",
            IMAGE,
        )
        assert rc == 0
        (dag,) = (tmp_path / "out").rglob("*_dag.py")
        assert "DockerOperator" in dag.read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        "extra",
        [
            ["--task-kind", "container", "--task-image", "registry.example/library/ledger:1.2"],
            ["--task-kind", "container"],
            ["--task-kind", "kubernetes", "--task-image", IMAGE],
            ["--task-image", IMAGE],
        ],
    )
    def test_bad_flags_exit_2_and_write_nothing(self, tmp_path, extra):
        rc = _generate(tmp_path, "--scheduler", "airflow", *extra)
        assert rc == 2
        assert not list((tmp_path / "out").rglob("*.py"))

    @pytest.mark.parametrize("scheduler", ["dagster", "prefect"])
    def test_other_schedulers_refuse_the_task_flags(self, tmp_path, scheduler):
        rc = _generate(
            tmp_path,
            "--scheduler",
            scheduler,
            "--task-kind",
            "container",
            "--task-image",
            IMAGE,
        )
        assert rc == 2
        assert not list((tmp_path / "out").rglob("*"))

    def test_a_contract_with_explicit_tasks_refuses_them(self, tmp_path):
        contract = DEMO_CONTRACT + (
            "\norchestration:\n  engine: airflow\n  tasks:\n"
            "    - taskId: load\n      type: provider_action\n      provider: local\n"
            "      action: generic.noop\n"
        )
        rc = _generate(
            tmp_path,
            "--scheduler",
            "airflow",
            "--task-kind",
            "container",
            "--task-image",
            IMAGE,
            contract=contract,
        )
        assert rc == 2

    def test_the_flags_are_on_generate_artifacts_too(self):
        from fluid_build.cli import build_parser

        args = build_parser().parse_args(
            [
                "generate",
                "artifacts",
                "contract.fluid.yaml",
                "--emit",
                "schedule",
                "--task-kind",
                "kubernetes",
                "--task-image",
                IMAGE,
                "--task-namespace",
                "ns",
                "--task-env",
                "A",
                "--task-env",
                "B",
            ]
        )
        assert args.task_kind == "kubernetes" and args.task_env == ["A", "B"]


# -----------------------------------------------------------------------------
# the guarded import names its package
# -----------------------------------------------------------------------------


class TestGuardedImport:
    @pytest.mark.parametrize(
        "runner,package,kwargs",
        [
            (DOCKER, "apache-airflow-providers-docker", {"docker": False}),
            (POD, "apache-airflow-providers-cncf-kubernetes", {"pod": False}),
        ],
        ids=["docker", "pod"],
    )
    def test_a_missing_provider_is_an_import_error_that_names_it(
        self, runner, package, kwargs, monkeypatch
    ):
        ((_, source),) = _render(*CASES["demo"], runner=runner).items()
        with pytest.raises(ImportError, match=package):
            _load(source, monkeypatch, **kwargs)


# -----------------------------------------------------------------------------
# generated text: no contract value reaches a Jinja-rendered field
# -----------------------------------------------------------------------------


class TestNoTemplateInjection:
    def test_only_the_two_run_constants_carry_braces(self):
        for runner in (DOCKER, POD):
            source = next(iter(_render(*CASES["demo"], runner=runner).values()))
            tree = ast.parse(source)
            texts = [
                n.value
                for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            ]
            braced = {t for t in texts if "{" in t or "%" in t.replace("%s", "")}
            doc = ast.get_docstring(tree) or ""
            braced.discard(doc)
            assert braced <= {"{{ dag.dag_id }}", "{{ run_id }}"}, braced

    def test_a_hostile_contract_path_or_env_never_reaches_the_file(self):
        for bad_path in ["a/{{ x }}.yaml", "a/$(x).yaml", "a/b'c.yaml", "a/b;c.yaml"]:
            with pytest.raises(fluid_apply.ScheduleRenderError):
                _render(CASES["demo"][0], None, bad_path, runner=DOCKER)
        with pytest.raises(fluid_apply.ScheduleRenderError):
            _render(CASES["demo"][0], "dev{{x}}", CASES["demo"][2], runner=DOCKER)


# -----------------------------------------------------------------------------
# snapshots
# -----------------------------------------------------------------------------

_SNAPSHOT_CASES = {
    "container_docker": (CASES["demo_env_aws"], DOCKER),
    "container_pod": (
        CASES["demo_env_aws"],
        _runner(
            task_kind="kubernetes",
            task_namespace="data-jobs",
            task_secret="ledger-credentials",  # pragma: allowlist secret
            task_verify_release="/release",
        ),
    ),
    "container_graph": (GRAPH_CASES["events_pipeline"], _runner(task_verify_release="/release")),
}


@pytest.mark.parametrize("case", sorted(_SNAPSHOT_CASES))
def test_each_container_dag_matches_its_snapshot(case: str) -> None:
    (contract, env, path), runner = _SNAPSHOT_CASES[case]
    rendered = _render(contract, env, path, runner=runner)
    folder = GOLDEN / case
    if os.environ.get("UPDATE_FLUID_APPLY_GOLDEN"):
        folder.mkdir(parents=True, exist_ok=True)
        for name, source in rendered.items():
            (folder / f"{name}.txt").write_text(source, encoding="utf-8")
    pinned = {p.name[: -len(".txt")] for p in folder.glob("*.py.txt")}
    assert set(rendered) == pinned
    for name, source in rendered.items():
        assert source == (folder / f"{name}.txt").read_text(encoding="utf-8"), name


# -----------------------------------------------------------------------------
# fuzz: whatever the flags and the contract path hold, a Jinja-rendered field never carries them
# -----------------------------------------------------------------------------

from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

_NASTY = st.text(
    alphabet=st.sampled_from(list("{}%#$'\"`\\ \n;|&<>()/.-_:@aZ09=")),
    max_size=24,
)
_FUZZ = settings(
    max_examples=120, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)


def _template_fields_hold_no_braces(source: str) -> None:
    tree = ast.parse(source)
    allowed = {"{{ dag.dag_id }}", "{{ run_id }}"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in allowed or node.value == (ast.get_docstring(tree, clean=False) or ""):
                continue
            assert "{{" not in node.value and "{%" not in node.value and "{#" not in node.value


@given(
    path=_NASTY,
    env=_NASTY,
    image=_NASTY,
    namespace=_NASTY,
    secret=_NASTY,
    names=st.lists(_NASTY, max_size=3),
    project=_NASTY,
)
@_FUZZ
def test_no_flag_reaches_a_template_field(path, env, image, namespace, secret, names, project):
    for kind in ("container", "kubernetes"):
        args = _args(
            task_kind=kind,
            task_image=image + "@" + DIGEST if image else image,
            task_namespace=namespace if kind == "kubernetes" else None,
            task_secret=secret if kind == "kubernetes" and secret else None,
            task_env=names or None,
            task_project_dir=project or None,
        )
        try:
            runner = _container.task_runner_from_args(args)
            files = _render(CASES["demo"][0], env or None, path, runner=runner)
        except fluid_apply.ScheduleRenderError:
            continue
        for source in files.values():
            _template_fields_hold_no_braces(source)


# -----------------------------------------------------------------------------
# fluid generate artifacts --emit schedule
# -----------------------------------------------------------------------------


def _artifacts(tmp_path: Path, *argv: str, contract: str = DEMO_CONTRACT) -> int:
    import logging

    from fluid_build.cli import build_parser
    from fluid_build.cli._common import CLIError

    path = write_project(tmp_path, contract)
    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        args = build_parser().parse_args(
            ["generate", "artifacts", str(path), "--out", str(tmp_path / "artifacts"), *argv]
        )
        try:
            return int(args.func(args, logging.getLogger("test.container.artifacts")) or 0)
        except CLIError as exc:
            return int(exc.exit_code)
    finally:
        os.chdir(cwd)


class TestGenerateArtifacts:
    def test_the_dag_is_written_in_the_products_schedule_folder(self, tmp_path):
        rc = _artifacts(
            tmp_path,
            "--emit",
            "schedule",
            "--env",
            "dev",
            "--task-kind",
            "container",
            "--task-image",
            IMAGE,
            "--task-env",
            "WAREHOUSE_REGION",
        )
        assert rc == 0
        (dag,) = (tmp_path / "artifacts" / "schedule").rglob("*_dag.py")
        assert dag.parent.name == "bronze.customer_subscriptions__dev"
        text = dag.read_text(encoding="utf-8")
        assert "FluidDockerOperator" in text and "BashOperator" not in text
        assert "WAREHOUSE_REGION" in text

    def test_the_schedule_sync_dry_run_accepts_the_folder(self, tmp_path):
        from fluid_build.cli import schedule_sync

        _artifacts(
            tmp_path,
            "--emit",
            "schedule",
            "--env",
            "dev",
            "--task-kind",
            "kubernetes",
            "--task-image",
            IMAGE,
            "--task-namespace",
            "data-jobs",
            "--task-secret",
            "ledger-credentials",
        )
        dags = tmp_path / "artifacts" / "schedule"
        args = argparse.Namespace(
            scheduler="airflow",
            dags_dir=str(dags),
            destination=str(tmp_path / "airflow-dags"),
            environment_name=None,
            location=None,
            workspace=None,
            env="dev",
            dry_run=True,
            timeout=60,
            report=None,
            bundle=None,
            verify_signature=False,
            verify_key=None,
            verify_certificate_identity=None,
            verify_certificate_oidc_issuer=None,
            verify_identity_regexp=None,
            verify_oidc_issuer_regexp=None,
            git_commit_author=None,
        )
        assert schedule_sync.run(args) == 0

    def test_a_tag_only_image_is_refused_before_anything_is_written(self, tmp_path):
        rc = _artifacts(
            tmp_path,
            "--emit",
            "schedule",
            "--task-kind",
            "container",
            "--task-image",
            "registry.example/library/ledger:1.2",
        )
        assert rc == 2
        assert not (tmp_path / "artifacts").exists()

    def test_task_flags_without_the_schedule_emit_are_refused_not_dropped(self, tmp_path):
        rc = _artifacts(
            tmp_path, "--emit", "odcs", "--task-kind", "container", "--task-image", IMAGE
        )
        assert rc == 1

    def test_another_scheduler_is_refused(self, tmp_path):
        contract = DEMO_CONTRACT + "\norchestration:\n  engine: dagster\n"
        rc = _artifacts(
            tmp_path,
            "--emit",
            "schedule",
            "--task-kind",
            "container",
            "--task-image",
            IMAGE,
            contract=contract,
        )
        assert rc == 1


class TestRunAsUser:
    @pytest.mark.parametrize("uid", ["0", "-1", "abc", "1.5", "01", "2147483648", "", "1 2"])
    def test_a_user_id_must_be_a_number_above_zero(self, uid):
        with pytest.raises(fluid_apply.ScheduleRenderError, match="--task-run-as-user"):
            _container.task_runner_from_args(_args(task_run_as_user=uid))

    def test_a_container_runs_as_that_user(self, monkeypatch):
        runner = _runner(task_run_as_user="10001")
        ((_, source),) = _render(*CASES["demo"], runner=runner).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        assert task.kwargs["user"] == 10001

    def test_a_pod_runs_as_that_user_and_not_as_root(self, monkeypatch):
        runner = _runner(
            task_kind="kubernetes",
            task_namespace="data-jobs",
            task_run_as_user="10001",
            task_secret="ledger-credentials",  # pragma: allowlist secret
        )
        ((_, source),) = _render(*CASES["demo"], runner=runner).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        context = task.kwargs["container_security_context"]
        assert context["runAsUser"] == 10001 and context["runAsNonRoot"] is True

    def test_without_it_a_pod_does_not_claim_non_root(self, monkeypatch):
        ((_, source),) = _render(*CASES["demo"], runner=POD).items()
        task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
        assert "runAsNonRoot" not in task.kwargs["container_security_context"]


class TestVerifyReleaseGate:
    def test_a_dependency_that_starts_on_completion_or_always_is_refused(self):
        runner = _runner(task_verify_release="/release")
        contract, env, path = GRAPH_CASES["rules_and_any"]
        with pytest.raises(fluid_apply.ScheduleRenderError, match="--task-verify-release"):
            _render(contract, env, path, runner=runner)

    def test_a_build_named_like_the_verify_task_is_refused(self):
        runner = _runner(task_verify_release="/release")
        dag = fluid_apply.ScheduledDag(
            build_id="a",
            schedule=fluid_apply.DagSchedule(cron="0 2 * * *", timezone="UTC"),
            tasks=(
                fluid_apply.BuildTask("a", 0),
                fluid_apply.BuildTask("fluid_verify_release", 0, upstream=("a",)),
            ),
        )
        with pytest.raises(fluid_apply.ScheduleRenderError, match="fluid_verify_release"):
            fluid_apply._verify_task(dag, runner, "p")


class TestFlagsAreNeverIgnored:
    def test_nothing_to_schedule_refuses_the_task_flags(self, tmp_path):
        import yaml

        doc = yaml.safe_load(DEMO_CONTRACT)
        doc["builds"][0]["execution"] = {"trigger": {"type": "continuous"}}
        rc = _generate(
            tmp_path,
            "--scheduler",
            "airflow",
            "--task-kind",
            "container",
            "--task-image",
            IMAGE,
            contract=yaml.safe_dump(doc),
        )
        assert rc == 2

    def test_artifacts_with_no_schedule_to_write_refuse_the_task_flags(self, tmp_path):
        import yaml

        doc = yaml.safe_load(DEMO_CONTRACT)
        doc["builds"][0]["execution"] = {"trigger": {"type": "continuous"}}
        rc = _artifacts(
            tmp_path,
            "--emit",
            "schedule,odcs",
            "--task-kind",
            "container",
            "--task-image",
            IMAGE,
            contract=yaml.safe_dump(doc),
        )
        assert rc == 1


def test_a_pod_name_is_given_a_random_suffix_explicitly(monkeypatch):
    ((_, source),) = _render(*CASES["demo"], runner=POD).items()
    task = next(o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_apply")
    assert task.kwargs["random_name_suffix"] is True


class TestTemplateFileNames:
    @pytest.mark.parametrize("name", ["nightly.env", "load.sh", "load.bash"])
    def test_a_docker_task_refuses_a_build_id_airflow_would_read_as_a_template_file(self, name):
        import copy

        contract = copy.deepcopy(CASES["demo"][0])
        contract["builds"][0]["id"] = name
        with pytest.raises(fluid_apply.ScheduleRenderError, match="template file"):
            _render(contract, None, CASES["demo"][2], runner=DOCKER)

    def test_the_verify_task_has_its_own_time_limit(self, monkeypatch):
        runner = _runner(task_verify_release="/release")
        ((_, source),) = _render(*CASES["demo"], runner=runner).items()
        verify = next(
            o for o in _load(source, monkeypatch).ops if o.task_id == "fluid_verify_release"
        )
        assert verify.kwargs["execution_timeout"] is not None


def test_the_parser_does_not_import_the_scheduler_package():
    """The ``--task-*`` flags are defined where the parser can read them without the engines."""
    import subprocess

    code = (
        "import sys\n"
        "from fluid_build.cli import build_parser\n"
        "build_parser()\n"
        "print('fluid_build.schedulers.airflow' in sys.modules)\n"
    )
    out = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"


def test_the_verify_path_is_held_to_the_same_template_file_rule():
    runner = _runner(task_verify_release="/release.env")
    with pytest.raises(fluid_apply.ScheduleRenderError, match="template file"):
        _render(*CASES["demo"], runner=runner)
