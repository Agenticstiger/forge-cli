# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The tasks of ``orchestration`` run when the contract says, or the command stops.

A schedule nobody could read became a run every night, ``manual`` and ``none`` too, and any text
of five words went into the file as a cron. Each case goes through the root command, for the three
engines and both commands that write a schedule.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli.scaffold_composer import _schedule_of
from fluid_build.schedulers._schedule_rule import read_schedule

pytestmark = pytest.mark.unit

ENGINES = pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
COMMANDS = pytest.mark.parametrize("command", ["generate schedule", "export"])
CLOUDS = {
    "aws": ("aws.s3.ensure_bucket", {"bucket": "beds"}, {"region": "eu-west-1"}),
    "gcp": (
        "gcp.gcs.ensure_bucket",
        {"bucket": "beds", "location": "EU"},
        {"project": "garden-dev", "region": "europe-west1"},
    ),
    "snowflake": (
        "snowflake.sql.query",
        {"sql": "SELECT 1"},
        {"database": "GARDEN", "warehouse": "WH"},
    ),
}


@pytest.fixture(autouse=True)
def _nobodys_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.startswith(("AWS_", "GOOGLE_", "GCLOUD_", "CLOUDSDK_", "SNOWFLAKE_", "SF_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "garden")
    monkeypatch.chdir(tmp_path)


def _contract(section: Dict[str, Any], cloud: str = "aws") -> Dict[str, Any]:
    action, params, location = CLOUDS[cloud]
    task = {"taskId": "make", "type": "provider_action", "action": action, "params": params}
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "gold.garden",
        "name": "Garden",
        "domain": "garden",
        "metadata": {"layer": "Gold", "owner": {"team": "beds"}},
        "exposes": [
            {
                "exposeId": "beds",
                "kind": "table",
                "binding": {"platform": cloud, "format": "parquet", "location": location},
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
        "orchestration": {"engine": "airflow", **section, "tasks": [task]},
    }


def _run(
    command: str, engine: str, section: Dict[str, Any], cloud: str = "aws", again: bool = False
) -> Tuple[int, str]:
    """The exit code, and the file that was written (``""`` when there is none)."""
    Path("c.fluid.yaml").write_text(yaml.safe_dump(_contract(section, cloud)), encoding="utf-8")
    flag = "--engine" if command == "export" else "--scheduler"
    code = main(
        [*command.split(), "c.fluid.yaml", flag, engine, "-o", "out", *["--overwrite"] * again]
    )
    files = list(Path("out").glob("*.py")) if Path("out").is_dir() else []
    return code, files[0].read_text(encoding="utf-8") if files else ""


def _when(source: str) -> List[str]:
    """What the file hands its engine as the schedule."""
    return re.findall(r"(?:\bCron\(|cron_schedule=|\bschedule=(?!Cron))('[^']*'|None)", source)


KEYWORDS = {
    "hourly": "0 * * * *",
    "daily": "0 0 * * *",
    "midnight": "0 0 * * *",
    "weekly": "0 0 * * 0",
    "monthly": "0 0 1 * *",
    "yearly": "0 0 1 1 *",
    "annually": "0 0 1 1 *",
}


@ENGINES
@COMMANDS
@pytest.mark.parametrize("cron", ["0 3 * * 1", "*/5 * * * mon-fri", "0 3 L * *", "0 3 * * L5"])
def test_a_cron_is_written_as_it_stands(command: str, engine: str, cron: str) -> None:
    code, source = _run(command, engine, {"schedule": cron})
    assert code == 0 and _when(source) == [f"'{cron}'"]


@ENGINES
@pytest.mark.parametrize("word", list(KEYWORDS))
def test_a_keyword_means_the_same_with_and_without_the_at_sign(engine: str, word: str) -> None:
    given = [word, f"@{word}", word.upper(), f" {word} "]
    found = {
        _when(_run("generate schedule", engine, {"schedule": g}, again=True)[1])[0] for g in given
    }
    named = {"midnight": "daily", "annually": "yearly"}.get(word, word)
    assert found == {f"'@{named}'" if engine == "airflow" else f"'{KEYWORDS[word]}'"}


@ENGINES
@COMMANDS
@pytest.mark.parametrize(
    "schedule",
    [
        "fortnightly",
        "every day at 3",
        "every day at three o clock",
        "0 3 * *",
        "0 3 * * * *",
        "99 3 * * 1",
        "cron(0 3 * * ? *)",
        "rate(1 day)",
        "PT1H",
        "@reboot",
        "@continuous",
        300,
        False,
    ],
)
def test_what_nobody_can_read_stops_the_command(
    capsys: pytest.CaptureFixture, command: str, engine: str, schedule: Any
) -> None:
    code, source = _run(command, engine, {"schedule": schedule})
    assert (code, source) == (1, "")
    said = capsys.readouterr().err
    assert "orchestration.schedule" in said and "write manual" in said
    assert str(schedule) in said


@ENGINES
@COMMANDS
@pytest.mark.parametrize("cloud", list(CLOUDS))
@pytest.mark.parametrize("word", ["manual", "None"])
def test_manual_starts_nothing(command: str, engine: str, cloud: str, word: str) -> None:
    code, source = _run(command, engine, {"schedule": word}, cloud)
    assert code == 0
    compile(source, "schedule.py", "exec")
    assert _when(source) == (["None"] if engine == "airflow" else [])
    assert "_schedule" not in source and " = ScheduleDefinition(" not in source


@COMMANDS
def test_once_is_for_airflow_only(capsys: pytest.CaptureFixture, command: str) -> None:
    for engine in ("Dagster", "Prefect"):
        assert _run(command, engine.lower(), {"schedule": "@once"}) == (1, "")
        assert f"{engine} has no schedule that runs once" in capsys.readouterr().err
    code, source = _run(command, "airflow", {"schedule": "once"})
    assert code == 0 and _when(source) == ["'@once'"]


@ENGINES
@COMMANDS
def test_the_schedule_of_dag_config_counts(command: str, engine: str) -> None:
    code, source = _run(command, engine, {"dagConfig": {"schedule": "0 5 * * 1"}})
    assert code == 0 and _when(source) == ["'0 5 * * 1'"]


@ENGINES
@COMMANDS
def test_a_timezone_that_is_none_stops_the_command(
    capsys: pytest.CaptureFixture, command: str, engine: str
) -> None:
    section = {"schedule": "0 5 * * 1", "timezone": "Zurich"}
    assert _run(command, engine, section) == (1, "")
    said = capsys.readouterr().err
    assert "orchestration.timezone 'Zurich' is not an IANA zone" in said
    assert "such as Europe/Zurich" in said


@ENGINES
@COMMANDS
def test_a_section_with_no_schedule_says_when_it_runs(
    capsys: pytest.CaptureFixture, command: str, engine: str
) -> None:
    code, source = _run(command, engine, {"timezone": "Europe/Zurich"})
    assert code == 0 and _when(source) == ["'0 2 * * *'"]
    (line,) = [m for m in capsys.readouterr().err.splitlines() if "names no schedule" in m]
    assert "every night at 02:00 (Europe/Zurich)" in line and "manual" in line


@pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect", None])
@pytest.mark.parametrize(
    "schedule, said",
    [
        ("fortnightly", "'fortnightly' is not a five-field cron"),
        ("manual", None),
        ("0 3 * * 1", None),
        (None, None),
    ],
)
def test_validate_warns_and_strict_refuses(
    capsys: pytest.CaptureFixture, engine: Optional[str], schedule: Optional[str], said: Any
) -> None:
    contract = _contract({"schedule": schedule} if schedule else {})
    if engine:
        contract["orchestration"]["engine"] = engine
    else:  # the schema asks for an engine; the warning is for one that generates
        contract["orchestration"]["engine"] = "none"
        said = None
    Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    assert main(["validate", "c.fluid.yaml"]) == 0
    printed = " ".join(capsys.readouterr().out.split())
    assert ("orchestration.schedule" in printed) is bool(said)
    if said:
        assert said in printed
        assert main(["validate", "c.fluid.yaml", "--strict"]) == 1


def test_scaffold_composer_reads_the_same_rule() -> None:
    tasks = _contract({})["orchestration"]["tasks"]

    def of(**section: Any) -> Any:
        return _schedule_of({"id": "gold.garden", "orchestration": {**section, "tasks": tasks}})

    assert of(schedule="manual") == (None, "UTC")
    assert of(dagConfig={"schedule": "weekly"}) == ("@weekly", "UTC")
    assert of() == ("0 2 * * *", "UTC")
    with pytest.raises(ValueError, match="'fortnightly' is not a five-field cron"):
        of(schedule="fortnightly")


def test_a_value_the_rule_gave_reads_the_same_again() -> None:
    for engine in ("Airflow", "Dagster", "Prefect"):
        for word in (*KEYWORDS, "0 3 * * L5"):
            when = read_schedule({"schedule": word}, engine)
            assert read_schedule({"schedule": when.cron}, engine).cron == when.cron


def test_a_schedule_that_is_typed_is_named_as_such(capsys: pytest.CaptureFixture) -> None:
    Path("c.fluid.yaml").write_text(yaml.safe_dump(_contract({"schedule": "weekly"})), "utf-8")
    argv = ["generate", "schedule", "c.fluid.yaml", "-o", "out", "--schedule"]
    assert main([*argv, "fortnightly"]) == 1
    assert "--schedule 'fortnightly' is not a five-field cron" in capsys.readouterr().err
    assert main([*argv, "0 7 * * 2"]) == 0
    (path,) = Path("out").glob("*.py")
    assert _when(path.read_text(encoding="utf-8")) == ["'0 7 * * 2'"]


@ENGINES
def test_a_header_shows_what_the_contract_says(engine: str) -> None:
    for cloud in CLOUDS:
        source = _run("generate schedule", engine, {"schedule": "Daily"}, cloud, again=True)[1]
        shown = re.findall(r"^Schedule: (.*)$", source, re.M)
        assert shown in ([], ["0 0 * * *"] if engine == "prefect" else ["Daily"])
