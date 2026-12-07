# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two products' DAGs load in a real Airflow, and the consumer's schedule is the producer's outlet.

The producer's expose is bound per environment, so its DAG has no storage asset to declare; its
tasks declare the expose's logical asset (``x-fluid://<productId>/<exposeId>``, with ``/<env>`` last
for the DAGs generated with ``--env``), and the consumer's ``{productId, exposeId}`` dataset
resolves to it. Each Airflow parses the files of a run with no env, a ``dev`` run and a ``prod``
run, all of them in one ``DagBag``, which runs them as the scheduler does: no import error, the
producer's task has the logical asset among its ``outlets``, and the consumer's timetable waits for
exactly that asset. A consumer is started by the producer of its own env and by no other.
Airflow 2.6 checks an asset's length and the reserved ``airflow`` scheme only; 2.9 and Airflow 3
skip their checks for an ``x-`` scheme, and the same file loads on all of them.

Airflow is not a test dependency, so this runs only against an Airflow you name: set
``FLUID_AIRFLOW2_PYTHON`` and/or ``FLUID_AIRFLOW3_PYTHON`` to the interpreter of a virtualenv with
``apache-airflow`` installed with its constraints file, for example::

    uv venv --python 3.12 af2
    uv pip install --python af2/bin/python "apache-airflow==2.11.2" \\
        --constraint https://raw.githubusercontent.com/apache/airflow/constraints-2.11.2/constraints-3.12.txt
    FLUID_AIRFLOW2_PYTHON=af2/bin/python pytest tests/schedulers/test_logical_assets_airflow_live.py

CI runs it for Airflow 2.6.3, 2.11 and 3.x with pip, no containers
(``.github/workflows/airflow-dag-load.yml``).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple

import pytest

from fluid_build.schedulers.airflow import fluid_apply
from tests.schedulers import logical_asset_fixtures as fx

pytestmark = [pytest.mark.integration, pytest.mark.slow]

#: The runs one Airflow holds: no env, and two envs of the same products.
_ENVS = (None, "dev", "prod")
_SITES = [{"productId": "garden.sites_v1", "exposeId": "sites"}]

_PARSE = r"""
import json, sys
try:
    from airflow.dag_processing.dagbag import DagBag
except ImportError:
    from airflow.models.dagbag import DagBag

try:
    bag = DagBag(sys.argv[1], include_examples=False)
except TypeError:  # Airflow 3.4 reads AIRFLOW__CORE__LOAD_EXAMPLES only
    bag = DagBag(sys.argv[1])


def uris(node):
    if node is None:
        return []
    if isinstance(node, (list, tuple, set)):
        return [u for item in node for u in uris(item)]
    if hasattr(node, "objects"):  # AssetAll / AssetAny, DatasetAll / DatasetAny
        return [u for item in node.objects for u in uris(item)]
    uri = getattr(node, "uri", None)
    return [uri] if isinstance(uri, str) else []


def scheduled_on(dag):
    for attr in ("asset_condition", "dataset_condition"):  # 3.x, then 2.9 to 2.11
        condition = getattr(dag.timetable, attr, None)
        if condition is not None:
            return sorted(set(uris(condition)))
    return sorted(set(uris(getattr(dag, "dataset_triggers", None))))  # 2.4 to 2.8


out = {"errors": {k: str(v)[-800:] for k, v in bag.import_errors.items()}, "dags": {}}
for dag_id, dag in bag.dags.items():
    out["dags"][dag_id] = {
        "outlets": {t.task_id: [o.uri for o in t.outlets] for t in dag.tasks},
        "scheduled_on": scheduled_on(dag),
        "timetable": type(dag.timetable).__name__,
    }
print(json.dumps(out))
"""


@pytest.mark.parametrize("major", ["2", "3"])
def test_the_producers_outlet_is_what_the_consumer_waits_for(major: str, tmp_path: Path) -> None:
    python = os.environ.get(f"FLUID_AIRFLOW{major}_PYTHON")
    if not python:
        pytest.skip(f"set FLUID_AIRFLOW{major}_PYTHON to an Airflow {major} interpreter")
    dags_dir = tmp_path / "dags"
    dags_dir.mkdir()
    dag_ids: Dict[Tuple[str, Optional[str]], str] = {}
    for env in _ENVS:
        for name, contract in (("producer", fx.producer()), ("consumer", fx.consumer(_SITES))):
            files = fluid_apply.render_fluid_apply_dags(
                contract, env=env, contract_path="contract.fluid.yaml"
            )
            (only,) = files  # one build, one DAG file
            (dags_dir / f"{env or 'noenv'}_{name}_{only}").write_text(files[only], encoding="utf-8")
            (dag,) = fluid_apply.scheduled_dags(contract, env=env)
            dag_ids[(name, env)] = fluid_apply.dag_id_for(contract["id"], dag.key, env)

    proc = subprocess.run(  # noqa: S603 - the interpreter the operator named
        [python, "-I", "-c", _PARSE, str(dags_dir)],
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmp_path),
            "AIRFLOW_HOME": str(tmp_path / "airflow"),
            "AIRFLOW__CORE__LOAD_EXAMPLES": "False",
            "AIRFLOW__CORE__DAGS_FOLDER": str(dags_dir),
        },
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    result: Dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["errors"] == {}, result["errors"]
    dags = result["dags"]
    assert sorted(dags) == sorted(dag_ids.values()), "one DAG per product and env, none replaced"

    produced: Dict[Optional[str], Set[str]] = {}
    waited: Dict[Optional[str], Set[str]] = {}
    for env in _ENVS:
        asset = fx.SITES + (f"/{env}" if env else "")
        producer, consumer = dags[dag_ids[("producer", env)]], dags[dag_ids[("consumer", env)]]
        (task_id,) = producer["outlets"]
        assert producer["outlets"][task_id] == [asset]
        assert consumer["scheduled_on"] == [asset]
        assert consumer["outlets"] == {
            "fluid_apply": ["x-fluid://garden.inventory_v1/inventory" + (f"/{env}" if env else "")]
        }
        produced[env] = set(producer["outlets"][task_id])
        waited[env] = set(consumer["scheduled_on"])

    for consumer_env in _ENVS:
        for producer_env in _ENVS:
            started = bool(waited[consumer_env] & produced[producer_env])
            assert started == (consumer_env == producer_env), (consumer_env, producer_env)
