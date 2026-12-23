# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``orchestration.tasks`` on Snowflake: one entry is one task, scheduled as written, or refused.

A Snowflake product's planner reads each ``orchestration.tasks`` entry with a ``name`` and
``sql`` as a Snowflake task, created in the database and schema of the run's Snowflake
settings. ``fluid validate`` passed three entries that then did something else:

* ``sql`` beside an Airflow ``operator`` (or ``type``): a Snowflake task and an Airflow task;
* a schedule such as ``1 HOUR``: written through as a cron expression Snowflake refuses;
* a run with no database or schema: the task was left out of the module without a word.

Now ``<n> HOUR[S]`` is that many minutes, a cron expression needs five fields and a time zone,
anything else is refused at validate and by the emitter, and a task with no database or schema
to be created in is refused by the emitter.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Mapping

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build.iac import build_module
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin, validate_snowflake_column_types
from fluid_build.iac.providers.snowflake_tasks import MAX_MINUTES, schedule_block, task_findings

pytestmark = [pytest.mark.unit, pytest.mark.provider]

LOG = logging.getLogger("test.snowflake_orchestration_tasks")


def _contract(*tasks: Dict[str, Any], platform: str = "snowflake") -> Dict[str, Any]:
    """A product with one table on ``platform`` and ``tasks`` as its orchestration.tasks."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.tasks_v1",
        "name": "Library loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": platform,
                    "format": "snowflake_table" if platform == "snowflake" else "parquet",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
        "orchestration": {"engine": "none", "tasks": list(tasks)},
    }


def _task(**entry: Any) -> Dict[str, Any]:
    return {"name": "ROLLUP_LOANS", "sql": "SELECT 1", **entry}


def _action(**overrides: Any) -> Dict[str, Any]:
    action: Dict[str, Any] = {
        "op": "sf.task.ensure",
        "database": "SHELF_DB",
        "schema": "LENDING",
        "name": "ROLLUP_LOANS",
        "sql": "SELECT 1",
        "schedule": "1 HOUR",
        "warehouse": "SHELF_WH",
        "after": [],
    }
    action.update(overrides)
    return action


def _errors(contract: Mapping[str, Any]) -> List[str]:
    errors, _warnings = validate_snowflake_column_types(contract)
    return [e for e in errors if "orchestration.tasks" in e]


# --- the schedule ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, minutes",
    [
        ("5 MINUTE", 5),
        ("1 MINUTES", 1),
        ("  60   minutes ", 60),
        ("1 HOUR", 60),
        ("3 hours", 180),
        (f"{MAX_MINUTES} MINUTE", MAX_MINUTES),
        ("192 HOURS", MAX_MINUTES),
    ],
)
def test_an_interval_is_minutes(raw: str, minutes: int) -> None:
    assert schedule_block(raw) == {"minutes": minutes}


@pytest.mark.parametrize(
    "raw, cron",
    [
        ("USING CRON 0 9 * * * UTC", "0 9 * * * UTC"),
        ("  using   cron   0 9 * * * UTC ", "0 9 * * * UTC"),
        ("0 9 * * MON-FRI Europe/Zurich", "0 9 * * MON-FRI Europe/Zurich"),
        ("*/5 * * * * America/Los_Angeles", "*/5 * * * * America/Los_Angeles"),
        ("0 9 L * * UTC", "0 9 L * * UTC"),
        ("0 9 * JAN SUN UTC", "0 9 * JAN SUN UTC"),
        ("0 9 1,15 * * UTC", "0 9 1,15 * * UTC"),
        ("0 9 * * 1-5 Etc/GMT+5", "0 9 * * 1-5 Etc/GMT+5"),
        ("0 9 * * * America/Argentina/Buenos_Aires", "0 9 * * * America/Argentina/Buenos_Aires"),
        # Taken by Snowflake too (measured).
        ("0 9 * * 5L UTC", "0 9 * * 5L UTC"),
        ("0 9 * * 5l UTC", "0 9 * * 5L UTC"),
        ("0 9 * * mon-fri UTC", "0 9 * * mon-fri UTC"),
        ("00 09 * * * UTC", "00 09 * * * UTC"),
        ("0 9 1/5 * * UTC", "0 9 1/5 * * UTC"),
        ("0 0-23/2 * * * UTC", "0 0-23/2 * * * UTC"),
        ("0 9 29 2 * UTC", "0 9 29 2 * UTC"),
    ],
)
def test_a_cron_expression_keeps_its_five_fields_and_time_zone(raw: str, cron: str) -> None:
    assert schedule_block(raw) == {"using_cron": cron}


@pytest.mark.parametrize(
    "raw, says",
    [
        ("0 MINUTE", "1 to 11520"),
        (f"{MAX_MINUTES + 1} MINUTE", "1 to 11520"),
        ("193 HOURS", "1 to 11520"),
        ("1 DAY", "five fields"),
        ("hourly", "five fields"),
        ("0 9 * * *", "five fields"),
        ("USING CRON 0 9 * * *", "five fields"),
        ("0 9 * * * * UTC", "five fields"),
        # Each refused by Snowflake too (CREATE TASK ... SCHEDULE, measured).
        ("0 9 ? * * UTC", "not a valid day of month field"),
        ("0 9 * * MON#2 UTC", "not a valid day of week field"),
        ("0 9 15W * * UTC", "not a valid day of month field"),
        ("0 9 * * 7 UTC", "not a valid day of week field"),
        ("0 9 * * 5-7 UTC", "not a valid day of week field"),
        ("0 9 * * 07 UTC", "not a valid day of week field"),
        ("0 9 * * 5-1 UTC", "not a valid day of week field"),
        ("0 9 31 2 * UTC", "in none of the months"),
        ("0 9 31 4,6 * UTC", "in none of the months"),
        ("30 SECONDS", "seconds"),
        ("61 9 * * * UTC", "not a valid minute field"),
        ("0 25 * * * UTC", "not a valid hour field"),
        ("0 9 32 * * UTC", "not a valid day of month field"),
        ("0 9 * 13 * UTC", "not a valid month field"),
        ("0 9 * * * europe/zurich", "not a time zone"),
        ("0 9 * * * Mars/Olympus", "not a time zone"),
        (60, "not text"),
    ],
)
def test_any_other_schedule_is_refused_with_the_reason(raw: Any, says: str) -> None:
    with pytest.raises(ValueError, match=says):
        schedule_block(raw)


# --- fluid validate ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key, value", [("operator", "SnowflakeOperator"), ("type", "provider_action")]
)
def test_sql_beside_an_operator_is_refused(key: str, value: str) -> None:
    (error,) = _errors(_contract(_task(**{key: value})))
    assert f"has sql and an Airflow {key}" in error
    assert "orchestration.tasks[ROLLUP_LOANS]" in error


def test_sql_with_no_name_is_refused() -> None:
    (error,) = _errors(_contract({"sql": "SELECT 1", "schedule": "5 MINUTE"}))
    assert "orchestration.tasks[0] has sql but no name" in error


def test_sql_with_no_name_beside_an_operator_is_named_for_the_missing_name() -> None:
    """The planner skips an entry with no name, so it is not two tasks: its sql is unread."""
    (error,) = _errors(_contract({"taskId": "load", "operator": "SnowflakeOperator", "sql": "1"}))
    assert "has sql but no name" in error


@pytest.mark.parametrize(
    "orchestration, says",
    [
        (None, "orchestration is empty, not a mapping"),
        ("tasks", "orchestration is a str, not a mapping"),
        ({"tasks": None}, "orchestration.tasks is empty, not a list"),
        ({"tasks": {"a": 1}}, "orchestration.tasks is a dict, not a list"),
        ({"tasks": ["junk", _task()]}, "orchestration.tasks[0] is a str, not a mapping"),
    ],
)
def test_a_shape_the_planner_cannot_read_is_refused(orchestration: Any, says: str) -> None:
    """The planner stops on it, and the run then plans none of the product's tasks."""
    contract = {**_contract(), "orchestration": orchestration}
    errors, _warnings = validate_snowflake_column_types(contract)
    (error,) = [e for e in errors if e.startswith("orchestration")]
    assert says in error
    with pytest.raises(UnsupportedBindingError, match=says.split(",")[0].replace("[", r"\[")):
        build_module(SnowflakeIacPlugin(), contract)


def test_a_product_placed_on_snowflake_by_fluid_provider_is_read_as_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = _contract(_task(type="provider_action"))
    for expose in contract["exposes"]:
        del expose["binding"]["platform"]
    assert task_findings(contract) == []
    monkeypatch.setenv("FLUID_PROVIDER", "snowflake")
    (refusal,) = task_findings(contract)
    assert "has sql and an Airflow type" in str(refusal)


def test_the_emitter_reads_every_contract_it_is_given_as_snowflake() -> None:
    """The Snowflake plugin was chosen: its emitter refuses whatever the contract's platform."""
    contract = _contract(_task(type="provider_action"), platform="gcp")
    with pytest.raises(UnsupportedBindingError, match="has sql and an Airflow type"):
        build_module(SnowflakeIacPlugin(), contract, actions=[_action()])


def test_a_schedule_snowflake_would_refuse_is_refused_naming_the_forms() -> None:
    (error,) = _errors(_contract(_task(schedule="every hour")))
    assert "orchestration.tasks[ROLLUP_LOANS].schedule" in error
    assert "<n> MINUTE[S]" in error and "<n> HOUR[S]" in error and "time zone" in error


@pytest.mark.parametrize("schedule", [None, "5 MINUTE", "2 HOURS", "USING CRON 0 9 * * * UTC"])
def test_a_task_as_snowflake_runs_it_passes(schedule: Any) -> None:
    entry = _task() if schedule is None else _task(schedule=schedule)
    assert _errors(_contract(entry)) == []


@pytest.mark.parametrize(
    "schedule",
    ["{{ env.TASK_SCHEDULE }}", "0 {{ env.HOUR }} * * * UTC", "{{ env.TASK-SCHEDULE }}"],
)
def test_a_schedule_with_a_variable_is_left_to_the_emitter(schedule: str) -> None:
    """``fluid validate`` reads the contract as written; the emitter reads it filled in, and
    refuses a variable that nothing filled in."""
    contract = _contract(_task(schedule=schedule))
    assert _errors(contract) == []
    (refusal,) = task_findings(contract, on_snowflake=True)
    assert "orchestration.tasks[ROLLUP_LOANS].schedule" in str(refusal)


@pytest.mark.parametrize("wrong", ["every hour", ["{{ env.TASK_SCHEDULE }}"]])
def test_a_wrong_schedule_beside_one_with_a_variable_is_still_refused(wrong: Any) -> None:
    held = {**_task(schedule="{{ env.TASK_SCHEDULE }}"), "name": "HELD"}
    (error,) = _errors(_contract(held, _task(schedule=wrong)))
    assert "orchestration.tasks[ROLLUP_LOANS].schedule" in error


def test_airflow_tasks_without_sql_are_left_to_airflow() -> None:
    airflow = {"taskId": "load", "type": "provider_action", "action": "sf.table.ensure"}
    assert _errors(_contract(airflow)) == []


def test_another_platforms_tasks_are_not_read_as_snowflake_tasks() -> None:
    contract = _contract(_task(type="bash", schedule="hourly"), platform="gcp")
    assert task_findings(contract) == []


# --- the emitter ------------------------------------------------------------------------------


def _task_body(actions: List[Mapping[str, Any]]) -> Dict[str, Any]:
    module = json.loads(build_module(SnowflakeIacPlugin(), _contract(_task()), actions=actions))
    (body,) = module["resource"]["snowflake_task"].values()
    return body


def test_an_hour_schedule_is_written_as_minutes() -> None:
    assert _task_body([_action()])["schedule"] == {"minutes": 60}


@pytest.mark.parametrize("missing", ["database", "schema"])
def test_a_task_with_no_placement_is_refused_not_left_out(missing: str) -> None:
    with pytest.raises(UnsupportedBindingError) as caught:
        build_module(SnowflakeIacPlugin(), _contract(_task()), actions=[_action(**{missing: None})])
    text = " ".join([str(caught.value), *caught.value.remediation])
    assert f"has no {missing}" in text
    assert "SNOWFLAKE_DATABASE and SNOWFLAKE_SCHEMA" in text


def test_a_schedule_the_emitter_cannot_read_is_refused_not_written_through() -> None:
    with pytest.raises(UnsupportedBindingError, match="ROLLUP_LOANS.*schedule"):
        build_module(SnowflakeIacPlugin(), _contract(_task()), actions=[_action(schedule="1 DAY")])


def test_the_emitter_refuses_sql_beside_an_operator() -> None:
    contract = _contract(_task(operator="SnowflakeOperator"))
    with pytest.raises(UnsupportedBindingError, match="has sql and an Airflow operator"):
        build_module(SnowflakeIacPlugin(), contract, actions=[_action()])


# --- a task's name, as the messages show it ---------------------------------------------------

#: A right-to-left override, a bell and a line break in a task's name: each moves the terminal or
#: the text when sent as written.
ODD_NAME = "ROLLUP\u202eLOANS\x07\nNEXT"
#: How every message names that task: on one line, each such character spelled.
ODD_LABEL = "orchestration.tasks[ROLLUP\\u202eLOANS\\x07\\nNEXT]"


def _sent_as_written(text: str) -> bool:
    return any(char in text for char in ("\u202e", "\x07", "\n"))


def test_validate_names_a_task_on_one_line_with_what_a_terminal_would_not_show_spelled() -> None:
    errors = _errors(_contract(_task(name=ODD_NAME, operator="SnowflakeOperator")))
    assert any(
        ODD_LABEL in error and "has sql and an Airflow operator" in error for error in errors
    )
    assert not any(_sent_as_written(error) for error in errors)


def test_the_placement_refusal_names_a_task_on_one_line() -> None:
    """The emitter refuses a name it cannot quote first; this message names the task as well."""
    from fluid_build.iac.providers.snowflake_tasks import placement_refusal

    refusal = placement_refusal(_action(name=ODD_NAME, database=None))
    assert refusal is not None
    assert f"{ODD_LABEL} has no database" in str(refusal)
    assert not _sent_as_written(str(refusal))


def test_the_schedule_refusal_names_a_task_on_one_line() -> None:
    from fluid_build.iac.providers.snowflake import _task_schedule

    with pytest.raises(UnsupportedBindingError) as caught:
        _task_schedule("1 DAY", ODD_NAME)
    assert f"{ODD_LABEL}.schedule" in str(caught.value)
    assert not _sent_as_written(str(caught.value))


# --- through the commands ---------------------------------------------------------------------


def _write(tmp_path: Path, contract: Mapping[str, Any]) -> str:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(dict(contract), sort_keys=False), encoding="utf-8")
    return str(path)


def test_fluid_validate_fails_on_sql_beside_an_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    path = _write(tmp_path, _contract(_task(operator="SnowflakeOperator")))
    rc = cli_mod.main(["validate", path, "--offline"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "has sql and an Airflow operator" in captured.out + captured.err


def test_generate_iac_refuses_a_task_when_the_run_names_no_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("SNOWFLAKE_DATABASE", "SNOWFLAKE_SCHEMA", "FLUID_ENV"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "shelforg-shelfacct")
    path = _write(tmp_path, _contract(_task(schedule="1 HOUR", warehouse="SHELF_WH")))
    out = tmp_path / "iac"
    rc = cli_mod.main(["generate", "iac", path, "--provider", "snowflake", "--out", str(out)])
    captured = capsys.readouterr()
    assert rc != 0
    assert "orchestration.tasks[ROLLUP_LOANS] has no database" in captured.out + captured.err
    assert not (out / "main.tf.json").exists()


def test_generate_iac_writes_the_task_when_the_run_names_its_placement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "shelforg-shelfacct")
    monkeypatch.setenv("SNOWFLAKE_DATABASE", "SHELF_DB")
    monkeypatch.setenv("SNOWFLAKE_SCHEMA", "LENDING")
    path = _write(tmp_path, _contract(_task(schedule="1 HOUR", warehouse="SHELF_WH")))
    out = tmp_path / "iac"
    rc = cli_mod.main(["generate", "iac", path, "--provider", "snowflake", "--out", str(out)])
    captured = capsys.readouterr()
    assert rc == 0, captured.out[-3000:] + captured.err[-3000:]
    module = json.loads((out / "main.tf.json").read_text(encoding="utf-8"))
    (body,) = module["resource"]["snowflake_task"].values()
    assert (body["database"], body["schema"], body["name"]) == (
        "SHELF_DB",
        "LENDING",
        "ROLLUP_LOANS",
    )
    assert body["schedule"] == {"minutes": 60}
