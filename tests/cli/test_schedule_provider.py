# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The cloud a schedule's tasks run on is read from the contract's bindings.

The engines pick a task's code by ``contract["provider"]``, a key that no schema has. So a contract
that ``fluid validate`` accepts had each of its ``provider_action`` tasks refused. The cloud now
comes from ``exposes[].binding.platform``; a ``provider`` that is written still wins.
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build._gcp_project import PROJECT_ENV
from fluid_build.cli import export, generate_schedule
from fluid_build.cli._schedule_target import schedule_target, with_schedule_provider
from fluid_build.cli.validate import _check_orchestration_tasks
from fluid_build.schema_manager import ValidationResult
from fluid_build.util.env_templates import EnvTemplateError

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test_schedule_provider")
CONTRACT = "contract.fluid.yaml"
QUERY = {
    "taskId": "count_visits",
    "type": "provider_action",
    "action": "gcp.bigquery.run_query",
    "params": {"query": "SELECT COUNT(*) FROM garden.visits"},
}


def _expose(name: str, platform: Any, **location: Any) -> Dict[str, Any]:
    return {"exposeId": name, "binding": {"platform": platform, "location": location}}


def _contract(exposes: List[Any], **fields: Any) -> Dict[str, Any]:
    base = {"fluidVersion": "0.7.7", "id": "gold.visits", "name": "Visits", "exposes": exposes}
    return {**base, **fields}


def _with_tasks(exposes: List[Any], engine: str = "airflow", **fields: Any) -> Dict[str, Any]:
    section = {"engine": engine, "schedule": "0 3 * * *", "tasks": [QUERY]}
    return _contract(exposes, orchestration=section, **fields)


def _generate(root: Path, monkeypatch: pytest.MonkeyPatch, contract: Any, *argv: str) -> int:
    (root / CONTRACT).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    parser = argparse.ArgumentParser()
    generate_schedule.register_subcommand(parser.add_subparsers())
    monkeypatch.chdir(root)
    return generate_schedule.run(parser.parse_args(["schedule", CONTRACT, "-o", "out", *argv]), LOG)


def _export(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract: Any,
    *globals_: str,
    engine: str = "dagster",
) -> int:
    """The exit code of ``fluid export``, writing to ``root/exported``. Parsed by the real root
    command, which fills in a region and reads two variables before ``export`` sees anything."""
    from fluid_build.cli import build_parser

    (root / CONTRACT).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(root)
    argv = [*globals_, "export", CONTRACT, "--engine", engine, "-o", "exported"]
    return export.run(build_parser().parse_args(argv), LOG)


def _exported(root: Path) -> str:
    (path,) = (root / "exported").glob("*.py")
    return path.read_text(encoding="utf-8")


def _warnings(contract: Dict[str, Any]) -> List[str]:
    result = ValidationResult(is_valid=True)
    _check_orchestration_tasks(result, contract)
    assert result.errors == []
    return list(result.warnings)


# ── The rule ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "exposes, provider",
    [
        ([_expose("a", "gcp")], "gcp"),
        ([_expose("a", "GCP"), _expose("b", "gcp")], "gcp"),
        ([_expose("a", "redshift")], "aws"),  # a retired name stands for its successor
        ([_expose("a", "local"), _expose("b", "snowflake")], "snowflake"),
        ([_expose("a", "kafka"), _expose("b", "aws")], "aws"),
        ([_expose("a", "local")], "local"),
        ([], None),
        ([{"exposeId": "a"}], None),
    ],
)
def test_the_provider_is_the_cloud_the_bindings_name(exposes: Any, provider: Any) -> None:
    assert with_schedule_provider(_contract(exposes)).get("provider") == provider


def test_a_provider_that_is_written_wins() -> None:
    contract = _contract([_expose("a", "gcp"), _expose("b", "aws")], provider="snowflake")

    assert with_schedule_provider(contract)["provider"] == "snowflake"


@pytest.mark.parametrize("variable", PROJECT_ENV)
def test_beside_a_written_provider_a_binding_only_replaces_a_default(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    for name in ("FLUID_REGION", "GOOGLE_CLOUD_REGION", *PROJECT_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, "garden-dev")
    exposes = [_expose("a", "gcp", project="garden-prod", region="europe-west1")]

    found = with_schedule_provider(_contract(exposes, provider="gcp"))["metadata"]

    assert found == {"gcp_region": "europe-west1"}, "the environment names the project"


def test_the_binding_names_the_project_where_the_metadata_does_not() -> None:
    exposes = [_expose("a", "gcp", project="garden-dev", region="europe-west1", table="t")]

    assert with_schedule_provider(_contract(exposes))["metadata"] == {
        "gcp_project": "garden-dev",
        "gcp_region": "europe-west1",
    }
    written = with_schedule_provider(_contract(exposes, metadata={"gcp_project": "garden-prod"}))
    assert written["metadata"]["gcp_project"] == "garden-prod"


def test_a_placeholder_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    contract = _contract([_expose("a", "gcp", project="{{ env.GARDEN_PROJECT }}")])
    monkeypatch.setenv("GARDEN_PROJECT", "garden-prod")
    assert with_schedule_provider(contract)["metadata"] == {"gcp_project": "garden-prod"}

    monkeypatch.delenv("GARDEN_PROJECT")
    with pytest.raises(EnvTemplateError, match="GARDEN_PROJECT"):
        with_schedule_provider(contract)  # never the project the environment happens to name
    assert with_schedule_provider(contract, strict=False)["metadata"] == {}


def test_the_settings_of_every_binding_count() -> None:
    exposes = [
        _expose("a", "gcp", dataset="d"),
        _expose("b", "gcp", project="garden-prod"),
        _expose("c", "gcp", project="garden-prod", region="europe-west1"),
    ]

    assert schedule_target(_contract(exposes)) == (
        "gcp",
        {"project": "garden-prod", "region": "europe-west1"},
    )


@pytest.mark.parametrize("key", ["project", "region"])
def test_two_places_are_refused_by_the_exposes_that_name_them(key: str) -> None:
    exposes = [_expose("a", "gcp", **{key: "one"}), _expose("b", "gcp", **{key: "two"})]

    with pytest.raises(ValueError, match=rf"2 {key}s \(one: a; two: b\)"):
        with_schedule_provider(_contract(exposes))


def test_two_databases_name_no_default_one() -> None:
    exposes = [
        _expose("a", "snowflake", database="A", warehouse="WH"),
        _expose("b", "snowflake", database="B", warehouse="WH"),
    ]

    assert schedule_target(_contract(exposes)) == ("snowflake", {"warehouse": "WH"})


def test_a_snowflake_account_is_never_read_from_the_contract() -> None:
    exposes = [_expose("a", "snowflake", account="other-org", database="A")]

    assert schedule_target(_contract(exposes)) == ("snowflake", {"database": "A"})


def test_two_clouds_are_refused_by_the_exposes_that_name_them() -> None:
    exposes = [_expose("visits", "gcp"), _expose("plants", "aws"), {"binding": {"platform": "aws"}}]

    with pytest.raises(ValueError, match=r"2 clouds \(aws: plants, #3; gcp: visits\)"):
        with_schedule_provider(_contract(exposes))


# ── The commands ────────────────────────────────────────────────────────


@pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
def test_a_contract_without_the_key_runs_its_tasks_on_its_cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    contract = _with_tasks([_expose("visits", "gcp", project="garden-dev")], engine)

    assert _generate(tmp_path, monkeypatch, contract) == 0

    (path,) = (tmp_path / "out").glob("*.py")
    code = path.read_text(encoding="utf-8")
    compile(code, str(path), "exec")
    assert "garden-dev" in code and "SELECT COUNT(*) FROM garden.visits" in code
    assert _warnings(contract) == []


@pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
def test_two_clouds_stop_the_command_and_validate_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    contract = _with_tasks([_expose("visits", "gcp"), _expose("plants", "aws")], engine)

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract) == 1

    assert "aws: plants; gcp: visits" in caplog.text
    assert not (tmp_path / "out").exists()
    (warning,) = _warnings(contract)
    assert warning.startswith("orchestration.tasks:") and "aws: plants; gcp: visits" in warning


def test_a_build_with_a_trigger_keeps_its_dag_on_two_clouds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trigger = {"type": "schedule", "cron": "0 3 * * *"}
    build = {"id": "nightly", "engine": "sql", "execution": {"trigger": trigger}}
    contract = _contract([_expose("visits", "gcp"), _expose("plants", "aws")], builds=[build])

    assert _generate(tmp_path, monkeypatch, contract) == 0


SNOWFLAKE_QUERY = {
    "taskId": "count_visits",
    "type": "provider_action",
    "action": "snowflake.sql.run_query",
    "params": {"sql": "SELECT 1"},
}


@pytest.mark.parametrize("account, code", [("garden-org", 0), ("GARDEN-ORG", 0), ("other-org", 1)])
def test_a_dagster_job_logs_in_to_the_operators_account_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    account: str,
    code: int,
) -> None:
    """The job sends SNOWFLAKE_USER and SNOWFLAKE_PASSWORD to the account it names."""
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "garden-org")
    location = {"account": account, "database": "GARDEN", "warehouse": "WH"}
    contract = _with_tasks([_expose("visits", "snowflake", **location)], "dagster")
    contract["orchestration"]["tasks"] = [SNOWFLAKE_QUERY]
    contract["metadata"] = {"snowflake_account": "other-org"}

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract) == code

    written = "".join(p.read_text("utf-8") for p in (tmp_path / "out").glob("*.py"))
    assert "other-org" not in written
    assert ("garden-org" in written) is (code == 0)
    assert ("another Snowflake account" in caplog.text) is (code == 1)


@pytest.mark.parametrize("engine", ["airflow", "dagster"])
def test_an_aws_region_nobody_named_is_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    bucket = {**QUERY, "action": "aws.s3.ensure_bucket", "params": {"bucket": "garden"}}
    contract = _with_tasks([_expose("visits", "aws", bucket="b")], engine)
    contract["orchestration"]["tasks"] = [bucket]

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract) == 1
    assert "No AWS region is named" in caplog.text

    contract["exposes"].append(_expose("plants", "aws", region="eu-central-1"))
    assert _generate(tmp_path, monkeypatch, contract) == 0
    (path,) = (tmp_path / "out").glob("*.py")
    assert "eu-central-1" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["generate", "export"])
def test_a_dataset_is_not_made_in_a_region_nobody_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, command: str
) -> None:
    for name in ("FLUID_REGION", "GOOGLE_CLOUD_REGION"):
        monkeypatch.delenv(name, raising=False)
    contract = _with_tasks([_expose("visits", "gcp", project="garden-dev")], "dagster")
    made = {**QUERY, "action": "gcp.bigquery.create_dataset", "params": {"dataset_id": "garden"}}
    contract["orchestration"]["tasks"] = [made]
    run = _generate if command == "generate" else _export

    with caplog.at_level(logging.ERROR):
        assert run(tmp_path, monkeypatch, contract) == 1
    assert "No GCP region is named" in caplog.text

    made["params"]["location"] = "EU"
    assert run(tmp_path, monkeypatch, contract) == 0


def test_export_asks_for_the_aws_region_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    contract = _with_tasks([_expose("visits", "aws", bucket="b")], "dagster")
    contract["orchestration"]["tasks"] = [
        {**QUERY, "action": "aws.s3.ensure_bucket", "params": {"bucket": "garden"}}
    ]

    with caplog.at_level(logging.ERROR):
        assert _export(tmp_path, monkeypatch, contract) == 1
    assert "No AWS region is named" in caplog.text
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    assert _export(tmp_path, monkeypatch, contract) == 0


def test_export_runs_in_the_database_and_the_warehouse_of_the_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "garden-org")
    monkeypatch.setenv("SNOWFLAKE_DATABASE", "PROD")
    monkeypatch.delenv("SNOWFLAKE_WAREHOUSE", raising=False)
    contract = _with_tasks([_expose("visits", "snowflake", database="GARDEN")], "dagster")
    contract["orchestration"]["tasks"] = [SNOWFLAKE_QUERY]

    with caplog.at_level(logging.ERROR):
        assert _export(tmp_path, monkeypatch, contract) == 1
    assert "No Snowflake warehouse is named" in caplog.text

    contract["exposes"][0]["binding"]["location"]["warehouse"] = "WATERING"
    assert _export(tmp_path, monkeypatch, contract) == 0
    (path,) = (tmp_path / "exported").glob("*.py")
    code = path.read_text(encoding="utf-8")
    assert "'GARDEN'" in code and "'WATERING'" in code and "PROD" not in code


@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_an_operation_of_another_cloud_does_not_run_on_this_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    contract = _with_tasks([_expose("visits", "gcp", project="garden-dev")], engine)
    contract["orchestration"]["tasks"] = [{**QUERY, "action": "other.bigquery.run_query"}]

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract) == 1
    assert "other.bigquery.run_query" in caplog.text


@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_export_and_generate_schedule_write_the_same_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "garden-dev")
    exposes = [_expose("visits", "gcp", project="garden-prod", region="europe-west1")]
    assert _generate(tmp_path, monkeypatch, _with_tasks(exposes, engine)) == 0

    assert _export(tmp_path, monkeypatch, _with_tasks(exposes, engine), engine=engine) == 0

    (generated,) = (tmp_path / "out").glob("*.py")
    (exported,) = (tmp_path / "exported").glob("*.py")
    lines = [
        [line for line in p.read_text("utf-8").splitlines() if not line.startswith("Generated")]
        for p in (generated, exported)
    ]
    assert lines[0] == lines[1]
    assert any("garden-prod" in line for line in lines[0])


@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_a_build_with_a_trigger_is_not_told_that_it_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    trigger = {"type": "schedule", "cron": "0 3 * * *"}
    build = {"id": "nightly", "engine": "sql", "execution": {"trigger": trigger}}

    with caplog.at_level(logging.ERROR):
        contract = _contract([_expose("visits", "gcp")], builds=[build])
        assert _generate(tmp_path, monkeypatch, contract, "--scheduler", engine) == 1

    assert f"The {engine} scheduler starts no builds" in caplog.text and "nightly" in caplog.text
    assert "Nothing says when" not in caplog.text


@pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
def test_a_build_with_no_trigger_is_asked_for_one_and_gets_no_nightly_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    monkeypatch.delenv("FLUID_AIRFLOW_ALLOW_UNMAPPED", raising=False)
    build = {"id": "load", "engine": "sql", "properties": {"sql": "SELECT 1"}}
    contract = _contract([_expose("visits", "gcp", project="garden-dev")], builds=[build])

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract, "--scheduler", engine) == 1

    assert "Nothing says when these builds run: load" in caplog.text
    assert "execution.trigger" in caplog.text
    assert not (tmp_path / "out").exists()


# ── The global --project and --region ───────────────────────────────────

MAKE_BEDS = {
    "taskId": "make_beds",
    "type": "provider_action",
    "action": "gcp.bigquery.create_dataset",
    "params": {"dataset_id": "beds"},
}
LIST_BEDS = {
    "taskId": "list_beds",
    "type": "provider_action",
    "action": "aws.athena.query",
    "params": {"query": "SELECT 1", "output_location": "s3://garden/results/"},
}
ASK_BEDS = {
    "taskId": "ask_beds",
    "type": "provider_action",
    "action": "snowflake.sql.query",
    "params": {"sql": "SELECT 1"},
}
#: What the root command fills in when nobody names a region.
FILLED_IN = "europe-west3"


@pytest.fixture
def bare(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """No variable that names a project, a region or an account."""
    for name in list(os.environ):
        if name.startswith(("AWS_", "GOOGLE_", "GCLOUD_", "SNOWFLAKE_", "SF_", "CLOUDSDK_")):
            monkeypatch.delenv(name)
    for name in ("FLUID_REGION", "FLUID_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    return monkeypatch


def _of(cloud: str, task: Dict[str, Any], **location: Any) -> Dict[str, Any]:
    section = {"schedule": "0 3 * * *", "tasks": [task]}
    return _contract([_expose("a", cloud, **location)], orchestration=section)


@pytest.mark.parametrize(
    ("contract", "bound"),
    [
        (_of("gcp", MAKE_BEDS, project="garden-dev", region="us-central1"), "us-central1"),
        (_of("aws", LIST_BEDS, region="eu-west-1"), "eu-west-1"),
    ],
    ids=["gcp", "aws"],
)
def test_an_export_runs_in_the_region_of_the_bindings(
    tmp_path: Path, bare: pytest.MonkeyPatch, contract: Dict[str, Any], bound: str
) -> None:
    assert _export(tmp_path, bare, contract) == 0

    assert bound in _exported(tmp_path) and FILLED_IN not in _exported(tmp_path)


@pytest.mark.parametrize(
    "contract",
    [_of("gcp", MAKE_BEDS, project="garden-dev"), _of("aws", LIST_BEDS)],
    ids=["gcp", "aws"],
)
def test_an_export_asks_for_a_region_nobody_named(
    tmp_path: Path, bare: pytest.MonkeyPatch, caplog: Any, contract: Dict[str, Any]
) -> None:
    assert _export(tmp_path, bare, contract) == 1

    assert "region is named" in caplog.text and not (tmp_path / "exported").exists()


def test_a_region_that_is_typed_wins_even_when_it_is_the_one_filled_in(
    tmp_path: Path, bare: pytest.MonkeyPatch
) -> None:
    contract = _of("gcp", MAKE_BEDS, project="garden-dev", region="us-central1")
    typed = "-".join(["europe", "west3"])  # a text of its own, as the shell gives one

    assert _export(tmp_path, bare, contract, "--region", typed) == 0

    assert FILLED_IN in _exported(tmp_path) and "us-central1" not in _exported(tmp_path)


def test_a_project_that_is_typed_wins_and_one_of_the_environment_does_not(
    tmp_path: Path, bare: pytest.MonkeyPatch
) -> None:
    contract = _of("gcp", MAKE_BEDS, project="garden-dev", region="us-central1")
    bare.setenv("FLUID_PROJECT", "from-the-shell")
    assert _export(tmp_path, bare, contract) == 0
    assert "garden-dev" in _exported(tmp_path) and "from-the-shell" not in _exported(tmp_path)

    assert _export(tmp_path, bare, contract, "--project", "typed-one") == 0
    assert "typed-one" in _exported(tmp_path) and "garden-dev" not in _exported(tmp_path)


def test_a_project_that_is_typed_wins_with_the_text_of_the_variable_too(
    tmp_path: Path, bare: pytest.MonkeyPatch
) -> None:
    """``fluid --project "$FLUID_PROJECT" export``, as a pipeline writes it."""
    contract = _of("gcp", MAKE_BEDS, project="garden-dev", region="us-central1")
    bare.setenv("FLUID_PROJECT", "garden-prod")

    assert _export(tmp_path, bare, contract, "--project", "-".join(["garden", "prod"])) == 0

    assert "garden-prod" in _exported(tmp_path) and "garden-dev" not in _exported(tmp_path)


@pytest.mark.parametrize("engine", ["dagster", "airflow"])
def test_a_region_that_is_typed_settles_bindings_that_differ(
    tmp_path: Path, bare: pytest.MonkeyPatch, engine: str
) -> None:
    exposes = [
        _expose("a", "aws", region="eu-west-1"),
        _expose("b", "aws", region="us-east-1"),
        _expose("c", "aws", region="{{ env.NOT_SET_HERE }}"),
    ]
    section = {"schedule": "0 3 * * *", "tasks": [LIST_BEDS]}
    contract = _contract(exposes, orchestration=section)

    assert _export(tmp_path, bare, contract, engine=engine) == 1
    assert _export(tmp_path, bare, contract, "--region", "eu-west-1", engine=engine) == 0

    assert "eu-west-1" in _exported(tmp_path) and "us-east-1" not in _exported(tmp_path)


@pytest.mark.parametrize(
    ("contract", "variables", "wins", "loses"),
    [
        (
            _of("aws", LIST_BEDS),
            {"AWS_REGION": "eu-west-1", "FLUID_REGION": "eu-north-1"},
            "eu-west-1",
            "eu-north-1",
        ),
        (
            _of("gcp", MAKE_BEDS, region="us-central1"),
            {"GOOGLE_CLOUD_PROJECT": "garden-cloud", "FLUID_PROJECT": "garden-fluid"},
            "garden-cloud",
            "garden-fluid",
        ),
        (
            _of("gcp", MAKE_BEDS, region="us-central1"),
            {"GOOGLE_PROJECT": "garden-tofu", "FLUID_PROJECT": "garden-fluid"},
            "garden-tofu",
            "garden-fluid",
        ),
        (
            _of("snowflake", ASK_BEDS, warehouse="WH"),
            {
                "SNOWFLAKE_ACCOUNT": "garden",
                "SNOWFLAKE_DATABASE": "CLOUD_DB",
                "FLUID_PROJECT": "FLUID_DB",
            },
            "CLOUD_DB",
            "FLUID_DB",
        ),
    ],
    ids=["aws", "gcp", "gcp as OpenTofu", "snowflake"],
)
@pytest.mark.parametrize("command", ["schedule", "export"])
def test_both_commands_read_the_environment_in_one_order(
    tmp_path: Path,
    bare: pytest.MonkeyPatch,
    command: str,
    contract: Dict[str, Any],
    variables: Dict[str, str],
    wins: str,
    loses: str,
) -> None:
    for name, value in variables.items():
        bare.setenv(name, value)
    if command == "schedule":
        assert _generate(tmp_path, bare, contract, "--scheduler", "dagster") == 0
        (path,) = (tmp_path / "out").glob("*.py")
        source = path.read_text(encoding="utf-8")
    else:
        assert _export(tmp_path, bare, contract) == 0
        source = _exported(tmp_path)

    assert wins in source and loses not in source


def test_on_snowflake_the_project_that_is_typed_is_the_database(
    tmp_path: Path, bare: pytest.MonkeyPatch
) -> None:
    bare.setenv("SNOWFLAKE_ACCOUNT", "garden")
    contract = _of("snowflake", ASK_BEDS, database="PROD", warehouse="WH")
    assert _export(tmp_path, bare, contract) == 0
    assert "PROD" in _exported(tmp_path)

    assert _export(tmp_path, bare, contract, "--project", "STAGING") == 0
    assert "STAGING" in _exported(tmp_path) and "PROD" not in _exported(tmp_path)


@pytest.mark.parametrize("command", ["schedule", "export"])
def test_both_commands_take_aws_region_first(
    tmp_path: Path, bare: pytest.MonkeyPatch, command: str
) -> None:
    bare.setenv("AWS_REGION", "eu-west-1")
    bare.setenv("AWS_DEFAULT_REGION", "us-east-1")
    contract = _of("aws", LIST_BEDS)
    if command == "schedule":
        assert _generate(tmp_path, bare, contract, "--scheduler", "dagster") == 0
        (path,) = (tmp_path / "out").glob("*.py")
        source = path.read_text(encoding="utf-8")
    else:
        assert _export(tmp_path, bare, contract) == 0
        source = _exported(tmp_path)

    assert "eu-west-1" in source and "us-east-1" not in source


def test_an_airflow_export_on_aws_is_not_given_a_gcp_region(
    tmp_path: Path, bare: pytest.MonkeyPatch
) -> None:
    assert _export(tmp_path, bare, _of("aws", LIST_BEDS), engine="airflow") == 0

    assert FILLED_IN not in _exported(tmp_path)


def test_an_airflow_export_on_gcp_keeps_the_region_it_had(
    tmp_path: Path, bare: pytest.MonkeyPatch
) -> None:
    contract = _of("gcp", MAKE_BEDS, project="garden-dev")

    assert _export(tmp_path, bare, contract, engine="airflow") == 0

    assert FILLED_IN in _exported(tmp_path)


@pytest.mark.parametrize("command", ["schedule", "export"])
def test_both_commands_read_the_schedule_of_the_dag_config(
    tmp_path: Path, bare: pytest.MonkeyPatch, command: str
) -> None:
    contract = _of("gcp", QUERY, project="garden-dev", region="us-central1")
    contract["orchestration"] = {"dagConfig": {"schedule": "15 4 * * *"}, "tasks": [QUERY]}
    if command == "schedule":
        assert _generate(tmp_path, bare, contract, "--scheduler", "dagster") == 0
        (path,) = (tmp_path / "out").glob("*.py")
        source = path.read_text(encoding="utf-8")
    else:
        assert _export(tmp_path, bare, contract) == 0
        source = _exported(tmp_path)

    assert "15 4 * * *" in source and "0 2 * * *" not in source


def test_two_ids_that_are_one_as_text_are_refused(
    tmp_path: Path, bare: pytest.MonkeyPatch, caplog: Any
) -> None:
    contract = _of("gcp", QUERY, project="garden-dev", region="us-central1")
    contract["orchestration"]["tasks"] = [{**QUERY, "taskId": 1}, {**QUERY, "taskId": "1"}]

    assert _export(tmp_path, bare, contract) == 1

    assert "share an id: 1" in caplog.text
