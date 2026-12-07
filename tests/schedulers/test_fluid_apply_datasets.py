# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``trigger.type: dataset | schedule_and_dataset`` render as data-aware DAGs, and every task
declares the assets of the exposes its build writes as ``outlets``.

Airflow 3 names them ``Asset`` (``airflow.sdk``), Airflow 2 ``Dataset`` (``airflow.datasets``);
the generated file imports the Airflow 3 name first, as it does ``DAG`` and ``BashOperator``.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.schedulers.airflow import fluid_apply
from tests.cli._schedule_dag_fixtures import (
    StubAny,
    StubAsset,
    StubAssetOrTime,
    StubCron,
    load_dag,
)
from tests.schedulers.fluid_apply_fixtures import SPARK_CONTRACT, events_pipeline

DAILY = "s3://lake/iceberg/curated/events_daily"
#: The logical asset of the same expose: what a ``{productId, exposeId}`` dataset names.
LOGICAL = "x-fluid://platform.events/events_daily"
RAW = "s3://lake/iceberg/raw/events"


def _with_consumer(trigger: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["builds"].append(
        {
            "id": "consumer",
            "engine": "dbt",
            "outputs": [],
            "execution": {"trigger": trigger},
            **extra,
        }
    )
    return contract


def _files(contract: Dict[str, Any], env: Any = None) -> Dict[str, str]:
    return fluid_apply.render_fluid_apply_dags(
        contract, env=env, contract_path="contract.fluid.yaml"
    )


def _refused(contract: Dict[str, Any]) -> str:
    with pytest.raises(fluid_apply.ScheduleRenderError) as exc:
        _files(contract)
    return str(exc.value)


def _expose_ref(expose_id: str, product: str = "platform.events") -> Dict[str, str]:
    return {"productId": product, "exposeId": expose_id}


# --- the schedule ----------------------------------------------------------------------------


@pytest.mark.parametrize("airflow3", [True, False])
def test_a_dataset_trigger_runs_when_every_dataset_updates(monkeypatch, airflow3: bool):
    contract = _with_consumer(
        {"type": "dataset", "datasets": [_expose_ref("events_daily"), "bigquery://p/d/t"]}
    )
    source = _files(contract)["consumer_dag.py"]
    loaded = load_dag(source, monkeypatch, airflow3=airflow3)
    kind = "Asset" if airflow3 else "Dataset"
    assert loaded.dag["schedule"] == [StubAsset(LOGICAL, kind), StubAsset("bigquery://p/d/t", kind)]
    assert loaded.namespace["DATASETS"] == [LOGICAL, "bigquery://p/d/t"]
    assert "SCHEDULE" not in loaded.namespace
    assert "This DAG runs when every asset in DATASETS has been updated since its last run." in (
        " ".join(source.split())
    )


@pytest.mark.parametrize("airflow3", [True, False])
def test_datasets_operator_any_runs_on_any_update(monkeypatch, airflow3: bool):
    contract = _with_consumer(
        {"type": "dataset", "datasetsOperator": "any", "datasets": ["s3://a/x", "s3://b/y"]}
    )
    loaded = load_dag(_files(contract)["consumer_dag.py"], monkeypatch, airflow3=airflow3)
    kind = "Asset" if airflow3 else "Dataset"
    assert loaded.dag["schedule"] == StubAny(
        (StubAsset("s3://a/x", kind), StubAsset("s3://b/y", kind)),
        "AssetAny" if airflow3 else "DatasetAny",
    )


@pytest.mark.parametrize("airflow3", [True, False])
def test_schedule_and_dataset_runs_on_the_cron_or_the_datasets(monkeypatch, airflow3: bool):
    contract = _with_consumer(
        {
            "type": "schedule_and_dataset",
            "schedule": "0 * * * *",
            "timezone": "Europe/Berlin",
            "datasets": [_expose_ref("events_daily")],
        }
    )
    loaded = load_dag(_files(contract)["consumer_dag.py"], monkeypatch, airflow3=airflow3)
    kind = "Asset" if airflow3 else "Dataset"
    assert loaded.dag["schedule"] == StubAssetOrTime(
        StubCron("0 * * * *", "Europe/Berlin"),
        [StubAsset(LOGICAL, kind)],
        "AssetOrTimeSchedule" if airflow3 else "DatasetOrTimeSchedule",
    )
    assert loaded.namespace["SCHEDULE"] == "0 * * * *"


def test_the_events_pipeline_runs_hourly_and_after_the_daily_batch(monkeypatch):
    """The stream runs alone; the daily DAG writes events_daily; the hourly DAG runs on its cron
    and whenever that table updates: the whole graph comes from the contract."""
    files = _files(events_pipeline())
    assert sorted(files) == ["daily_curated_dag.py", "hourly_marts_dag.py"]
    daily = load_dag(files["daily_curated_dag.py"], monkeypatch)
    assert [(t["task_id"], t.get("trigger_rule")) for t in daily.tasks] == [
        ("daily-curated", None),
        ("daily-users", "all_success"),
    ]
    assert daily.edges == [("daily-curated", "daily-users")]
    assert daily.tasks[0]["outlets"] == [StubAsset(LOGICAL, "Asset"), StubAsset(DAILY, "Asset")]
    hourly = load_dag(files["hourly_marts_dag.py"], monkeypatch)
    assert hourly.dag["schedule"].assets == [StubAsset(LOGICAL, "Asset")]
    assert hourly.dag["schedule"].timetable == StubCron("0 * * * *", "UTC")


def test_a_dataset_trigger_counts_as_a_scheduled_build():
    contract = {"id": "p", "builds": [{"id": "b", "execution": {"trigger": {"type": "dataset"}}}]}
    assert fluid_apply.has_scheduled_builds(contract)
    assert fluid_apply.uses_fluid_apply_dags(contract, engine=None)


# --- what a dataset names ---------------------------------------------------------------------


def test_another_products_expose_resolves_to_its_logical_asset(monkeypatch):
    """Nothing here can see that product's contract, and nothing needs to: every DAG fluid renders
    for it declares ``x-fluid://<productId>/<exposeId>`` on the tasks that write the expose."""
    contract = _with_consumer({"type": "dataset", "datasets": [_expose_ref("x", "sales.orders")]})
    loaded = load_dag(_files(contract)["consumer_dag.py"], monkeypatch)
    assert loaded.namespace["DATASETS"] == ["x-fluid://sales.orders/x"]
    assert loaded.dag["schedule"] == [StubAsset("x-fluid://sales.orders/x", "Asset")]


def test_an_expose_the_contract_does_not_declare_is_refused():
    message = _refused(_with_consumer({"type": "dataset", "datasets": [_expose_ref("nope")]}))
    assert "names expose 'nope', which this contract does not declare" in message
    assert "'events_raw', 'events_daily'" in message


def test_an_expose_written_only_by_a_stream_would_never_fire():
    message = _refused(_with_consumer({"type": "dataset", "datasets": [_expose_ref("events_raw")]}))
    assert "is written by 'stream-raw', which no DAG runs" in message
    assert "the trigger would never fire" in message


def test_an_expose_bound_per_environment_still_has_a_logical_asset(monkeypatch):
    """The issue: a binding filled in per environment has no storage asset, so a consumer could
    not trigger on it. Its logical asset needs no binding."""
    contract = _with_consumer({"type": "dataset", "datasets": [_expose_ref("events_daily")]})
    contract["exposes"][1]["binding"]["location"]["bucket"] = "{{ env.LAKE_BUCKET }}"
    files = _files(contract)
    assert load_dag(files["consumer_dag.py"], monkeypatch).namespace["DATASETS"] == [LOGICAL]
    producer = load_dag(files["daily_curated_dag.py"], monkeypatch)
    assert producer.tasks[0]["outlets"] == [StubAsset(LOGICAL, "Asset")]


@pytest.mark.parametrize(
    "raw, why",
    [
        ("airflow://x", "Airflow reserves the airflow scheme"),
        ("s3://reader@bucket/k", "carries user info"),
        ("s3://bucket/k?v=1", "takes no query or fragment"),
        ("bigquery://p/only-one", "has 2 path parts after its host"),
        ('s3://b/k"""', "holds a character a URI cannot"),
        ("{{ env.URI }}", "filled in on the worker at run time"),
    ],
)
def test_a_dataset_uri_airflow_would_refuse_is_refused_here(raw: str, why: str):
    assert why in _refused(_with_consumer({"type": "dataset", "datasets": [raw]}))


@pytest.mark.parametrize(
    "trigger, message",
    [
        ({"type": "dataset"}, "needs trigger.datasets"),
        ({"type": "dataset", "datasets": []}, "needs trigger.datasets"),
        ({"type": "dataset", "datasets": ["s3://a/b"], "schedule": "@daily"}, "takes no schedule"),
        ({"type": "schedule_and_dataset", "datasets": ["s3://a/b"]}, "needs trigger.schedule"),
        (
            {"type": "schedule", "schedule": "@daily", "datasets": ["s3://a/b"]},
            "trigger.datasets needs",
        ),
        (
            {"type": "dataset", "datasets": ["s3://a/b"], "datasetsOperator": "some"},
            "not all or any",
        ),
        ({"type": "dataset", "datasets": [7]}, "must be an asset URI or {productId, exposeId}"),
        ({"type": "dataset", "datasets": [{"exposeId": "x"}]}, "needs both productId and exposeId"),
    ],
)
def test_a_trigger_that_cannot_be_rendered_says_what_to_change(trigger, message):
    assert message in _refused(_with_consumer(trigger))


# --- outlets ----------------------------------------------------------------------------------


def test_each_task_declares_the_assets_its_build_writes(monkeypatch):
    loaded = load_dag(
        _files(events_pipeline())["daily_curated_dag.py"], monkeypatch, airflow3=False
    )
    assert [t["outlets"] for t in loaded.tasks] == [
        [StubAsset(LOGICAL, "Dataset"), StubAsset(DAILY, "Dataset")],
        [
            StubAsset("x-fluid://platform.events/users_daily", "Dataset"),
            StubAsset("s3://lake/iceberg/curated/users_daily", "Dataset"),
        ],
    ]


def test_a_build_without_outputs_writes_every_expose_no_build_claims():
    contract = {
        "id": "p",
        "builds": [{"id": "only", "execution": {"trigger": {"cron": "@daily"}}}],
        "exposes": [
            {
                "exposeId": "x",
                "binding": {
                    "platform": "gcp",
                    "location": {"project": "pr", "dataset": "d", "table": "x"},
                },
            },
            {
                "exposeId": "y",
                "binding": {"platform": "local", "location": {"path": "./out/y.parquet"}},
            },
        ],
    }
    (dag,) = fluid_apply.scheduled_dags(contract)
    assert dag.tasks[0].outlets == ("bigquery://pr/d/x",)


def test_an_expose_that_names_no_storage_asset_has_only_its_logical_outlet(monkeypatch):
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["exposes"][1]["binding"]["location"]["bucket"] = "{{ env.LAKE }}"
    loaded = load_dag(_files(contract)["daily_curated_dag.py"], monkeypatch)
    assert [t["outlets"] for t in loaded.tasks] == [[StubAsset(LOGICAL, "Asset")]]


# --- loops ------------------------------------------------------------------------------------


def test_a_dag_triggered_by_its_own_output_is_refused():
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["builds"][1]["execution"]["trigger"] = {
        "type": "schedule_and_dataset",
        "schedule": "@daily",
        "datasets": [DAILY + "/"],
    }
    message = _refused(contract)
    assert (
        f"the DAG of build 'daily-curated' writes {DAILY}, which is also one of its own" in message
    )


def test_dags_that_trigger_each_other_are_refused():
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["builds"][1]["execution"]["trigger"] = {
        "type": "dataset",
        "datasets": ["s3://lake/other"],
    }
    contract["builds"].append(
        {
            "id": "other",
            "outputs": ["other_table"],
            "execution": {
                "trigger": {"type": "dataset", "datasets": [_expose_ref("events_daily")]}
            },
        }
    )
    contract["exposes"].append(
        {
            "exposeId": "other_table",
            "binding": {"platform": "aws", "location": {"bucket": "lake", "path": "other"}},
        }
    )
    message = _refused(contract)
    assert "start each other in a loop through the assets they write" in message


def _uris(dags: List[fluid_apply.ScheduledDag]) -> List[tuple]:
    return [(d.build_id, d.schedule.datasets, tuple(t.outlets for t in d.tasks)) for d in dags]


def test_a_dataset_given_twice_is_one_asset():
    """Spellings of one URI, and the same expose named twice, are one asset. The logical asset of
    an expose and the storage address it lands at are two assets, each written by its task."""
    twice = _with_consumer(
        {
            "type": "dataset",
            "datasets": [
                _expose_ref("events_daily"),
                _expose_ref("events_daily"),
                DAILY,
                DAILY + "/",
            ],
        }
    )
    consumer = [d for d in fluid_apply.scheduled_dags(twice) if d.build_id == "consumer"]
    assert _uris(consumer) == [("consumer", (LOGICAL, DAILY), ((),))]


def test_a_schedule_and_dataset_trigger_needs_a_recurring_cron():
    message = _refused(
        _with_consumer(
            {"type": "schedule_and_dataset", "schedule": "@once", "datasets": ["s3://a/b"]}
        )
    )
    assert "runs on a recurring cron, and @once is not one" in message


@pytest.mark.parametrize(
    "writer, why",
    [
        (
            {"execution": {"orchestration": {"engine": "dagster"}, "trigger": {"cron": "@daily"}}},
            "names another engine",
        ),
        ({"execution": {"trigger": {"type": "manual"}}}, "its trigger.type is manual"),
        ({}, "it has no trigger, and no build it depends on has one"),
    ],
)
def test_a_dataset_trigger_on_what_no_task_writes_is_refused(writer, why):
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["builds"] = [
        {"id": "writer", "outputs": ["events_daily"], **writer},
        {
            "id": "consumer",
            "outputs": [],
            "execution": {
                "trigger": {"type": "dataset", "datasets": [_expose_ref("events_daily")]}
            },
        },
    ]
    message = _refused(contract)
    assert "is written by 'writer', which no DAG runs" in message and why in message


def test_a_writer_that_runs_in_another_builds_dag_fires_the_trigger():
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["builds"] = [
        {"id": "root", "outputs": [], "execution": {"trigger": {"cron": "@daily"}}},
        {"id": "writer", "outputs": ["events_daily"], "dependencies": [{"buildId": "root"}]},
        {
            "id": "consumer",
            "outputs": [],
            "execution": {
                "trigger": {"type": "dataset", "datasets": [_expose_ref("events_daily")]}
            },
        },
    ]
    assert sorted(_files(contract)) == ["consumer_dag.py", "root_dag.py"]


def test_a_self_trigger_says_how_outputs_change_who_writes_what():
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["builds"][1]["execution"]["trigger"] = {
        "type": "schedule_and_dataset",
        "schedule": "@daily",
        "datasets": [DAILY],
    }
    assert "a build with no outputs counts as writing every expose no build lists" in _refused(
        contract
    )


def test_a_writer_whose_id_is_no_string_is_no_task_and_no_crash():
    contract = copy.deepcopy(SPARK_CONTRACT)
    contract["builds"] = [
        {"id": ["w"], "outputs": ["events_daily"]},
        {
            "id": "consumer",
            "outputs": [],
            "execution": {
                "trigger": {"type": "dataset", "datasets": [_expose_ref("events_daily")]}
            },
        },
    ]
    assert "which no DAG runs" in _refused(contract)
