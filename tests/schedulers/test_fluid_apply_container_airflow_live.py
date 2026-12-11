# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The container and pod DAGs (``--task-kind``) load in a real Airflow 2 and Airflow 3.

Airflow and its providers are not test dependencies, so this runs only against an Airflow you
name: set ``FLUID_AIRFLOW2_PYTHON`` and/or ``FLUID_AIRFLOW3_PYTHON`` to the interpreter of a
virtualenv with ``apache-airflow`` installed (with its constraints file), for example::

    uv venv --python 3.12 af3
    uv pip install --python af3/bin/python "apache-airflow==3.4.0" \\
        apache-airflow-providers-docker apache-airflow-providers-cncf-kubernetes \\
        --constraint https://raw.githubusercontent.com/apache/airflow/constraints-3.4.0/constraints-3.12.txt
    FLUID_AIRFLOW3_PYTHON=af3/bin/python pytest tests/schedulers/test_fluid_apply_container_airflow_live.py

With the providers installed the test parses each DAG with that Airflow's own ``DagBag`` and
checks what Airflow built: the operator, the image, the command, the variables a pod reads from
its Secret, the security context, and (with the operators' own ``execute`` and
``build_pod_request_obj`` replaced) the environment a container would start with and the
service-account token a pod would mount. Without them (the oldest Airflow of the CI matrix has
none) it checks that the DAG fails to import with a message that names the package to install.
No container or pod runs.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.observability.run_id import SCHEDULER_JOB_ENV, SCHEDULER_RUN_ID_ENV
from fluid_build.schedulers.airflow import _container, fluid_apply
from tests.schedulers.fluid_apply_fixtures import CASES, GRAPH_CASES

DIGEST = "sha256:" + "b" * 64
IMAGE = f"registry.example/library/ledger@{DIGEST}"

_PARSE = r"""
import json, os, sys
try:
    from airflow.dag_processing.dagbag import DagBag
except ImportError:
    from airflow.models.dagbag import DagBag

try:
    bag = DagBag(sys.argv[1], include_examples=False)
except TypeError:  # Airflow 3.4 reads AIRFLOW__CORE__LOAD_EXAMPLES only
    bag = DagBag(sys.argv[1])
out = {"errors": {k: str(v)[-1500:] for k, v in bag.import_errors.items()}, "dags": {}}
for dag_id, dag in bag.dags.items():
    tasks = {}
    for t in dag.tasks:
        info = {"class": type(t).__name__, "downstream": sorted(t.downstream_task_ids)}
        if hasattr(t, "command"):
            info.update(image=t.image, entrypoint=t.entrypoint, command=t.command,
                        environment=dict(t.environment), working_dir=t.working_dir)
            if type(t).__name__ == "FluidDockerOperator":
                from airflow.providers.docker.operators.docker import DockerOperator
                DockerOperator.execute = lambda self, context: dict(self.environment)
                t.render_template_fields({"dag": dag, "run_id": "run-1"})
                info["rendered_environment"] = dict(t.environment)
                info["started_with"] = t.execute({})
        if hasattr(t, "cmds"):
            from kubernetes.client import models as k8s
            from airflow.providers.cncf.kubernetes.operators.pod import KubernetesPodOperator
            info.update(image=t.image, cmds=t.cmds, arguments=t.arguments, namespace=t.namespace,
                        security=t.container_security_context,
                        env=[[e.name, e.value,
                              None if e.value_from is None else
                              [e.value_from.secret_key_ref.name, e.value_from.secret_key_ref.key,
                               e.value_from.secret_key_ref.optional]] for e in t.env_vars],
                        service_account=getattr(t, "service_account_name", None))
            t.render_template_fields({"dag": dag, "run_id": "run-1"})
            info["rendered_env"] = {e.name: e.value for e in t.env_vars if e.value is not None}
            KubernetesPodOperator.build_pod_request_obj = (
                lambda self, context=None: k8s.V1Pod(spec=k8s.V1PodSpec(containers=[])))
            pod = t.build_pod_request_obj({})
            info["automount_service_account_token"] = pod.spec.automount_service_account_token
        tasks[t.task_id] = info
    out["dags"][dag_id] = tasks
print(json.dumps(out, default=str))
"""

_HAS_PROVIDERS = (
    "import importlib\n"
    "for m in ('airflow.providers.docker.operators.docker',"
    " 'airflow.providers.cncf.kubernetes.operators.pod', 'kubernetes.client'):\n"
    "    importlib.import_module(m)\n"
)


def _runner(kind: str) -> _container.TaskRunner:
    import argparse

    runner = _container.task_runner_from_args(
        argparse.Namespace(
            task_kind=kind,
            task_image=IMAGE,
            task_project_dir=None,
            task_env=["WAREHOUSE_REGION"],
            task_namespace="data-jobs" if kind == "kubernetes" else None,
            task_secret=(
                "ledger-credentials" if kind == "kubernetes" else None
            ),  # pragma: allowlist secret
            task_service_account=None,
            task_verify_release="/release",
        )
    )
    assert runner is not None
    return runner


def _airflow_env(tmp_path: Path, dags: Path, extra: Dict[str, str]) -> Dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "AIRFLOW_HOME": str(tmp_path / "airflow"),
        "AIRFLOW__CORE__LOAD_EXAMPLES": "False",
        "AIRFLOW__CORE__DAGS_FOLDER": str(dags),
        **extra,
    }


def _run(python: str, args: list, env: Dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - the interpreter the operator named
        [python, "-I", *args], env=env, capture_output=True, text=True, timeout=600, check=False
    )


def _python(major: str) -> str:
    python = os.environ.get(f"FLUID_AIRFLOW{major}_PYTHON")
    if not python:
        pytest.skip(f"set FLUID_AIRFLOW{major}_PYTHON to an Airflow {major} interpreter")
    return python


def _write(dags: Path, kind: str) -> Dict[str, Dict[str, Any]]:
    expected: Dict[str, Dict[str, Any]] = {}
    for case, (contract, env, path) in {
        "demo": CASES["demo_env_aws"],
        "graph": GRAPH_CASES["events_pipeline"],
    }.items():
        folder = dags / f"{kind}_{case}"
        folder.mkdir(parents=True)
        files = fluid_apply.render_fluid_apply_dags(
            contract, env=env, contract_path=path, runner=_runner(kind)
        )
        for name, source in files.items():
            (folder / name).write_text(source, encoding="utf-8")
        product = fluid_apply.validate_id(contract["id"], kind="contract.id")
        for dag in fluid_apply.scheduled_dags(contract, env=env):
            dag_id = fluid_apply.dag_id_for(product, dag.key, env)
            expected[f"{kind}_{case}:{dag_id}"] = {
                "tasks": sorted(
                    t.build_id if len(dag.tasks) > 1 else "fluid_apply" for t in dag.tasks
                ),
                "edges": sorted((u, t.build_id) for t in dag.tasks for u in t.upstream),
            }
    return expected


@pytest.mark.parametrize("major", ["2", "3"])
@pytest.mark.parametrize("kind", ["container", "kubernetes"])
def test_container_dags_load_in_airflow(major: str, kind: str, tmp_path: Path) -> None:
    python = _python(major)
    dags = tmp_path / "dags"
    expected = _write(dags, kind)
    env = _airflow_env(
        tmp_path,
        dags,
        {"WAREHOUSE_REGION": "eu-west-9", "AIRFLOW__X": "never", "AIRFLOW_CONN_Y": "never"},
    )
    providers = _run(python, ["-c", _HAS_PROVIDERS], env).returncode == 0
    package = (
        "apache-airflow-providers-docker"
        if kind == "container"
        else "apache-airflow-providers-cncf-kubernetes"
    )
    got: Dict[str, Dict[str, Any]] = {}
    for folder in sorted(p for p in dags.iterdir()):
        proc = _run(python, ["-c", _PARSE, str(folder)], env)
        assert proc.returncode == 0, proc.stderr[-2000:]
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        if not providers:
            # The oldest Airflow of the matrix has no provider package: the error says which.
            assert result["dags"] == {}
            assert result["errors"], "a DAG that needs a missing provider must not load"
            assert all(package in message for message in result["errors"].values()), result[
                "errors"
            ]
            continue
        assert result["errors"] == {}, result["errors"]
        for dag_id, tasks in result["dags"].items():
            got[f"{folder.name}:{dag_id}"] = tasks
    if not providers:
        return
    assert set(got) == set(expected)
    for key, tasks in got.items():
        build_tasks = {k: v for k, v in tasks.items() if k != "fluid_verify_release"}
        assert sorted(build_tasks) == expected[key]["tasks"], key
        assert sorted((t, d) for t, info in build_tasks.items() for d in info["downstream"]) == [
            tuple(e) for e in expected[key]["edges"]
        ], key
        verify = tasks["fluid_verify_release"]
        assert set(verify["downstream"]) <= set(build_tasks)
        for info in build_tasks.values():
            _check_task(kind, info)


def _check_task(kind: str, info: Dict[str, Any]) -> None:
    if kind == "container":
        assert info["class"] == "FluidDockerOperator"
        assert info["image"] == IMAGE and info["entrypoint"] == ["fluid"]
        assert info["command"][0] == "apply" and info["command"][-1] == "--ensure-opentofu"
        assert info["environment"][SCHEDULER_JOB_ENV] == "{{ dag.dag_id }}"
        assert info["rendered_environment"][SCHEDULER_RUN_ID_ENV] == "run-1"
        assert info["started_with"]["WAREHOUSE_REGION"] == "eu-west-9"
        assert not [k for k in info["started_with"] if k.startswith("AIRFLOW")]
        assert info["started_with"][SCHEDULER_RUN_ID_ENV] == "run-1"
        return
    assert info["class"] == "FluidPodOperator"
    assert info["image"] == IMAGE and info["cmds"] == ["fluid"]
    assert info["arguments"][0] == "apply" and info["arguments"][-1] == "--ensure-opentofu"
    assert info["namespace"] == "data-jobs"
    from_secret = [e for e in info["env"] if e[2] is not None]
    assert from_secret and all(e[1] is None for e in from_secret)
    assert {e[2][0] for e in from_secret} == {"ledger-credentials"}
    assert all(e[2][1] == e[0] and e[2][2] is True for e in from_secret)
    assert "WAREHOUSE_REGION" in [e[0] for e in from_secret]
    assert info["rendered_env"][SCHEDULER_RUN_ID_ENV] == "run-1"
    assert info["security"]["allowPrivilegeEscalation"] is False
    assert info["security"]["capabilities"] == {"drop": ["ALL"]}
    assert info["service_account"] in (None, "default")
    assert info["automount_service_account_token"] is False
