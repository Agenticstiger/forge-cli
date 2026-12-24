# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid scaffold-composer`` and ``fluid generate-airflow`` write into a DAG folder that people
share: a file there that forge did not write stays, and the DAG runs when the contract says."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import generate_airflow, scaffold_composer
from fluid_build.cli._common import CLIError
from fluid_build.schedulers.airflow import fluid_apply

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test_dags_of_others_stay")
CONTRACT = "contract.fluid.yaml"
THEIRS = "# the gardener's own DAG\n"
TASKS = {
    "engine": "airflow",
    "tasks": [
        {
            "taskId": "make_bucket",
            "type": "provider_action",
            "action": "aws.s3.ensure_bucket",
            "params": {"bucket": "garden"},
        }
    ],
}


def _build(name: str, **trigger: Any) -> Dict[str, Any]:
    return {
        "id": name,
        "engine": "sql",
        "properties": {"sql": "SELECT 1"},
        "execution": {"trigger": {"type": "schedule", **trigger}},
    }


def _contract(folder: Path, *builds: Dict[str, Any], **top: Any) -> None:
    document = {"id": "garden.beds", "name": "Beds", "provider": "aws", **top}
    if builds:
        document["builds"] = list(builds)
    (folder / CONTRACT).write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


@pytest.fixture(autouse=True)
def _here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dags").mkdir()


def _run(command: Any, *argv: str) -> int:
    parser = argparse.ArgumentParser()
    command.register(parser.add_subparsers())
    return command.run(parser.parse_args([command.COMMAND, CONTRACT, *argv]), LOG)


def _compose(*argv: str) -> int:
    return _run(scaffold_composer, "--out-dir", "dags", *argv)


def _composed() -> str:
    source = Path("dags/garden_beds.py").read_text(encoding="utf-8")
    compile(source, "dag", "exec")
    return source


# --- scaffold-composer: the file at the DAG's name ------------------------------------------


@pytest.mark.parametrize(
    "theirs",
    [
        THEIRS,
        "with DAG(\n    dag_id='other_product',\n    tags=[\"FLUID\"]\n) as dag: ...\n",
        "with DAG(\n    dag_id='garden_beds',\n    tags=[\"FLUID\"]\n) as dag: ...\n",
        "",
    ],
    ids=["hand-written", "another product's", "one with our names", "empty"],
)
def test_composer_leaves_a_file_it_did_not_write(tmp_path: Path, theirs: str) -> None:
    _contract(tmp_path, _build("water", schedule="0 3 * * *"))
    dag = tmp_path / "dags" / "garden_beds.py"
    dag.write_text(theirs, encoding="utf-8")

    with pytest.raises(CLIError) as refused:
        _compose()

    assert dag.read_text(encoding="utf-8") == theirs
    assert refused.value.exit_code == 1
    assert str(dag) in str(refused.value.context) and "--force" in str(refused.value.context)


def test_composer_replaces_it_when_told_to(tmp_path: Path) -> None:
    _contract(tmp_path, _build("water", schedule="0 3 * * *"))
    (tmp_path / "dags" / "garden_beds.py").write_text(THEIRS, encoding="utf-8")

    assert _compose("--force") == 0

    assert "dag_id='garden_beds'" in _composed()


def test_composer_writes_its_own_dag_again(tmp_path: Path) -> None:
    _contract(tmp_path, _build("water", schedule="0 3 * * *"))
    assert _compose() == 0
    _contract(tmp_path, _build("water", schedule="0 4 * * *"))

    assert _compose() == 0

    assert "schedule='0 4 * * *'" in _composed()


# --- scaffold-composer: when the DAG runs ----------------------------------------------------


@pytest.mark.parametrize(
    ("trigger", "says"),
    [
        ({"schedule": "0 */4 * * *"}, "0 */4 * * *"),
        ({"cron": "0 3 * * *"}, "0 3 * * *"),
        ({"schedule": "0 5 * * *", "cron": "0 3 * * *"}, "0 5 * * *"),
        ({"schedule": "@Hourly"}, "@hourly"),
        ({"schedule": "0 6 * * MON"}, "0 6 * * MON"),
    ],
)
def test_composer_reads_the_trigger_as_generate_schedule_does(
    tmp_path: Path, trigger: Dict[str, str], says: str
) -> None:
    build = _build("water", **trigger)
    _contract(tmp_path, build)

    assert _compose() == 0

    assert f"schedule='{says}'" in _composed()
    (theirs,) = fluid_apply.scheduled_builds({"id": "garden.beds", "builds": [build]})
    assert theirs.schedule == says


def test_the_postgres_example_gets_its_schedule(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    example = root / "examples" / "source-aligned-postgres-duckdb" / CONTRACT
    (tmp_path / CONTRACT).write_text(example.read_text(encoding="utf-8"), encoding="utf-8")

    assert _compose() == 0

    (dag,) = (tmp_path / "dags").glob("*.py")
    assert "schedule='0 */4 * * *'" in dag.read_text(encoding="utf-8")


def test_the_timezone_goes_with_the_schedule(tmp_path: Path) -> None:
    _contract(tmp_path, _build("water", schedule="0 3 * * *", timezone="Europe/Zurich"))

    assert _compose() == 0

    source = _composed()
    assert "from zoneinfo import ZoneInfo\n" in source
    assert "start_date=datetime(2024,1,1, tzinfo=ZoneInfo('Europe/Zurich'))," in source


def test_the_section_that_declares_the_tasks_sets_the_schedule(tmp_path: Path) -> None:
    section = {**TASKS, "schedule": "@daily", "timezone": "Europe/Zurich"}
    _contract(tmp_path, _build("water", schedule="0 3 * * *"), orchestration=section)

    assert _compose() == 0

    assert "schedule='@daily'" in _composed() and "Europe/Zurich" in _composed()


def test_the_section_s_timezone_counts_without_a_schedule(tmp_path: Path) -> None:
    _contract(tmp_path, orchestration={**TASKS, "timezone": "Europe/Zurich"})

    assert _compose() == 0

    assert "schedule='0 2 * * *'" in _composed() and "Europe/Zurich" in _composed()


@pytest.mark.parametrize("engine", ["none", "dagster", "custom"])
def test_a_build_another_engine_runs_keeps_its_cron_here(tmp_path: Path, engine: str) -> None:
    """No other build names a time, and 02:00 is in no contract."""
    build = _build("water", cron="0 9 * * *")
    build["execution"]["orchestration"] = {"engine": engine}
    _contract(tmp_path, build)

    assert _compose() == 0

    assert "schedule='0 9 * * *'" in _composed()


def test_a_build_that_waits_for_another_does_not_set_the_time(tmp_path: Path) -> None:
    waits = _build("weed", type="dependency", cron="0 9 * * *")
    _contract(tmp_path, waits)
    assert _compose() == 0
    assert "schedule='0 9 * * *'" in _composed()

    _contract(tmp_path, waits, _build("water", schedule="0 3 * * *"))
    assert _compose() == 0
    assert "schedule='0 3 * * *'" in _composed()


@pytest.mark.parametrize(
    "value",
    [
        "99 25 * * *",
        "99 25 * * WED",
        "0 25 * JUL *",
        "99 25 * * L5",
        "0 3 ? * 5L",
        "0 3 LW * *",
        "0 3 1 * 2#1",
        "0 3 1 * L5",
        "0 3 ? * L5",
        "0 0 3 * * ?",
        "daily",
        "0 3 * *",
    ],
)
def test_composer_refuses_a_schedule_airflow_cannot_load(tmp_path: Path, value: str) -> None:
    _contract(tmp_path, _build("water", schedule=value))

    with pytest.raises(CLIError, match="scaffold_composer_failed"):
        _compose()

    assert list((tmp_path / "dags").iterdir()) == []


@pytest.mark.parametrize("value", ["0 3 * * L5", "0 3 * * L5,L1", "0 3 L * *"])
def test_composer_takes_the_last_day_as_airflow_writes_it(tmp_path: Path, value: str) -> None:
    _contract(tmp_path, _build("water", cron=value))

    assert _compose() == 0

    assert f"schedule='{value}'" in _composed()


@pytest.mark.parametrize("kind", ["manual", "event", "timetable"])
def test_a_build_nobody_schedules_never_sets_the_time(tmp_path: Path, kind: str) -> None:
    by_hand = _build("water", type=kind, cron="0 5 * * 1")
    by_hand["execution"]["orchestration"] = {"engine": "none"}
    plain = {k: v for k, v in _build("weed").items() if k != "execution"}
    _contract(tmp_path, by_hand, plain)

    assert _compose() == 0

    assert "schedule='0 2 * * *'" in _composed()


@pytest.mark.parametrize(
    "trigger", [{"cron": "daily"}, {"cron": "0 9 * * *", "timezone": "Mars/Base"}]
)
def test_a_build_that_does_not_set_the_time_does_not_stop_the_run(
    tmp_path: Path, trigger: Dict[str, str]
) -> None:
    elsewhere = _build("weed", **trigger)
    elsewhere["execution"]["orchestration"] = {"engine": "dagster"}
    _contract(tmp_path, _build("water", schedule="0 3 * * *"), elsewhere)

    assert _compose() == 0

    assert "schedule='0 3 * * *'" in _composed()


def test_two_builds_of_another_engine_get_advice_that_helps(tmp_path: Path) -> None:
    builds = [_build("water", cron="0 3 * * *"), _build("weed", cron="0 9 * * *")]
    for build in builds:
        build["execution"]["orchestration"] = {"engine": "dagster"}
    _contract(tmp_path, *builds)

    with pytest.raises(CLIError) as refused:
        _compose()

    said = str(refused.value.context)
    assert "Give them one schedule" in said and "fluid generate schedule" not in said


@pytest.mark.parametrize(
    ("builds", "named"),
    [
        (
            [_build("water", schedule="0 3 * * *"), _build("weed", schedule="0 9 * * *")],
            ["'water' on 0 3 * * *", "'weed' on 0 9 * * *"],
        ),
        (
            [
                _build("water", schedule="0 3 * * *"),
                _build("weed", schedule="0 3 * * *", timezone="Europe/Zurich"),
            ],
            ["UTC", "Europe/Zurich"],
        ),
        ([_build("water", type="dataset", datasets=["s3://garden/rain/"])], ["'water'", "dataset"]),
    ],
    ids=["two crons", "two timezones", "a dataset"],
)
def test_composer_refuses_what_one_dag_cannot_hold(
    tmp_path: Path, builds: List[Dict[str, Any]], named: List[str]
) -> None:
    _contract(tmp_path, *builds)

    with pytest.raises(CLIError) as refused:
        _compose()

    said = str(refused.value.context)
    assert all(part in said for part in named) and "fluid generate schedule" in said
    assert list((tmp_path / "dags").iterdir()) == []


def test_two_builds_on_one_schedule_share_the_dag(tmp_path: Path) -> None:
    _contract(
        tmp_path, _build("water", schedule="0 3 * * *"), _build("weed", schedule="0  3 * * *")
    )

    assert _compose() == 0

    assert "schedule='0 3 * * *'" in _composed()


# --- generate-airflow --------------------------------------------------------------------------


def _airflow(target: str, *argv: str) -> int:
    return _run(generate_airflow, "-o", target, *argv)


WRITTEN = pytest.mark.parametrize(
    ("top", "name"),
    [
        ({"builds": [_build("water", schedule="0 3 * * *")]}, "water_dag.py"),
        ({"orchestration": TASKS}, "garden_beds_dag.py"),
    ],
    ids=["a build", "tasks"],
)


@WRITTEN
@pytest.mark.parametrize("to_a_file", [False, True], ids=["folder", "file"])
def test_generate_airflow_leaves_a_file_forge_did_not_write(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, top: Any, name: str, to_a_file: bool
) -> None:
    _contract(tmp_path, **top)
    dag = tmp_path / "dags" / name
    dag.write_text(THEIRS, encoding="utf-8")
    target = f"dags/{name}" if to_a_file else "dags"

    with caplog.at_level(logging.ERROR):
        assert _airflow(target) == 1

    assert dag.read_text(encoding="utf-8") == THEIRS
    assert name in caplog.text and "--force" in caplog.text

    assert _airflow(target, "--force") == 0
    assert fluid_apply.forge_wrote_dag(dag)


@WRITTEN
@pytest.mark.parametrize("to_a_file", [False, True], ids=["folder", "file"])
def test_generate_airflow_writes_forge_s_own_dag_again(
    tmp_path: Path, top: Any, name: str, to_a_file: bool
) -> None:
    _contract(tmp_path, **top)
    target = f"dags/{name}" if to_a_file else "dags"

    assert _airflow(target) == 0
    assert _airflow(target) == 0

    assert [p.name for p in (tmp_path / "dags").iterdir()] == [name]


def test_one_foreign_file_stops_the_run_before_anything_changes(tmp_path: Path) -> None:
    _contract(tmp_path, _build("prune", schedule="0 3 * * *"))
    assert _airflow("dags") == 0  # a DAG the next contract no longer makes
    _contract(tmp_path, _build("water", schedule="0 3 * * *"), _build("weed", schedule="0 9 * * *"))
    (tmp_path / "dags" / "weed_dag.py").write_text(THEIRS, encoding="utf-8")

    assert _airflow("dags") == 1
    names = sorted(p.name for p in (tmp_path / "dags").iterdir())
    assert names == ["prune_dag.py", "weed_dag.py"]

    assert _airflow("dags", "--force") == 0
    names = sorted(p.name for p in (tmp_path / "dags").iterdir())
    assert names == ["water_dag.py", "weed_dag.py"]


@pytest.mark.parametrize(
    "earlier",
    [
        '"""\nAirflow DAG for FLUID Data Product: Beds\n\n'
        'Auto-generated from FLUID contract v0.7.1\nGenerated at: 2026-01-01\n"""\n',
        '"""\nEmpty Airflow DAG - No provider actions found\n"""\n',
        '"""\nFLUID Generated DAG: Beds\n\n'
        'Auto-generated by FLUID Forge - DO NOT EDIT MANUALLY\n"""\n',
    ],
    ids=["0.30.1", "0.30.1 empty", "0.54.0 and before"],
)
def test_a_dag_of_an_earlier_release_is_forge_s_too(tmp_path: Path, earlier: str) -> None:
    _contract(tmp_path, _build("water", schedule="0 3 * * *"))
    dag = tmp_path / "dags" / "water_dag.py"
    dag.write_text(earlier, encoding="utf-8")

    assert _airflow("dags") == 0

    assert "Scheduled fluid build, " in dag.read_text(encoding="utf-8")


def test_a_link_to_forge_s_own_dag_is_written_through(tmp_path: Path) -> None:
    _contract(tmp_path, _build("water", schedule="0 3 * * *"))
    dags = tmp_path / "dags"
    assert _airflow("dags") == 0
    (dags / "water_dag.py").rename(dags / "kept.py")
    (dags / "water_dag.py").symlink_to("kept.py")

    assert _airflow("dags") == 0

    assert (dags / "water_dag.py").is_symlink()
    assert fluid_apply.rendered_dag_of(dags / "kept.py") == ("garden.beds", "")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_pipe_at_the_name_is_refused_and_not_read(tmp_path: Path) -> None:
    pipe = tmp_path / "pipe_dag.py"
    os.mkfifo(pipe)

    assert not fluid_apply.forge_wrote_dag(pipe)


def test_generate_schedule_replaces_when_told_to(tmp_path: Path) -> None:
    from fluid_build.cli import generate_schedule

    _contract(tmp_path, _build("water", schedule="0 3 * * *"))
    dag = tmp_path / "dags" / "water_dag.py"
    dag.write_text(THEIRS, encoding="utf-8")
    parser = argparse.ArgumentParser()
    generate_schedule.register_subcommand(parser.add_subparsers())
    args = parser.parse_args(["schedule", CONTRACT, "-o", "dags", "--overwrite"])

    assert generate_schedule.run(args, LOG) == 0

    assert fluid_apply.forge_wrote_dag(dag)
