# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build runs on the warehouse its compute class names. The order, first that applies:
``fluid apply --warehouse``, the build's ``computeClass``, the warehouse the contract names (the
build's ``resources.warehouse``, then ``binding.location.warehouse``, then
``binding.properties.warehouse``), the policy's default class, and ``COMPUTE_WH``.
``SNOWFLAKE_WAREHOUSE`` counts only where there is no policy file, and without one nothing about a
run changes."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build import compute_policy as cp
from fluid_build import compute_run, compute_snapshot
from fluid_build._gcp_project import DBT_PROJECT_ENV
from fluid_build.build_runners import base
from fluid_build.build_runners.dbt import runner as dbt_runner
from fluid_build.cli.bundle import run as bundle_run
from fluid_build.cli.plan import run as plan_run
from fluid_build.providers.snowflake import connection as sf_connection
from fluid_build.providers.snowflake.util import config as sf_config

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.compute_class_run")

_POLICY = """\
fluidComputePolicy: 1
environments: [dev, prod]
defaultEnvironment: dev
snowflake:
  defaultClass: transform-small
  classes:
    transform-small:
      statementTimeoutSeconds: 3600
      statementQueuedTimeoutSeconds: 120
      warehouses: {dev: DEV_XS, prod: PRD_S}
    transform-large:
      statementTimeoutSeconds: 7200
      warehouses: {dev: DEV_L, prod: PRD_L}
    named:
      warehouses: {dev: RES_WH, prod: RES_WH}
    listed:
      warehouses: {dev: PROP_WH, prod: PROP_WH}
"""
_NO_DEFAULT = _POLICY.replace("  defaultClass: transform-small\n", "")


@pytest.fixture(autouse=True)
def _environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.chdir(tmp_path)
    real = subprocess.run

    def _no_container(command: Any, *args: Any, **kwargs: Any) -> Any:
        assert Path(str(command[0])).name not in ("docker", "dbt"), "a test starts no real dbt"
        return real(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _no_container)
    for name in list(os.environ):
        if name.startswith(("SNOWFLAKE_", "SF_", "DBT_")) or name == "FLUID_ENV":
            monkeypatch.delenv(name)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "xy12345")
    monkeypatch.setenv("SNOWFLAKE_USER", "LOADER")
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", "not-a-real-password")
    # No keyring and no secret store of the machine the tests run on.
    monkeypatch.setattr(sf_config, "_resolve_with_adapter", lambda *a, **k: (None, None))


@pytest.fixture()
def sessions(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """The connection parameters of each Snowflake session a run opens."""
    opened: List[Dict[str, Any]] = []

    class _Connection:
        def __init__(self, **params: Any) -> None:
            opened.append(params)

        def __enter__(self) -> "_Connection":
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def executescript(self, sql: str) -> None:
            return None

    monkeypatch.setattr(sf_connection, "SnowflakeConnection", _Connection)
    return opened


def _build(build_id: str = "transform", **resources: Any) -> Dict[str, Any]:
    return {
        "id": build_id,
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": "select 1 as LOAN_ID"},
        "execution": {
            "trigger": {"type": "manual"},
            "runtime": {"platform": "snowflake", "resources": resources},
        },
    }


def _contract(
    *builds: Dict[str, Any],
    location: Optional[Dict[str, Any]] = None,
    properties: Optional[Dict[str, Any]] = None,
    table_format: str = "snowflake_table",
) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": table_format,
        "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
    }
    binding["location"].update(location or {})
    if properties:
        binding["properties"] = properties
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library-data"}},
        "builds": list(builds) or [_build()],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": binding,
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }


def _write(contract: Dict[str, Any], policy: Optional[str] = _POLICY) -> None:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    if policy is not None:
        Path(cp.POLICY_FILENAME).write_text(policy)


def _run(source: str = "contract.fluid.yaml", **options: Any) -> int:
    args = argparse.Namespace(
        contract=source,
        env=None,
        build_id=None,
        dry_run=False,
        fail_fast=True,
        no_output=False,
        delay=0,
        warehouse=None,
    )
    for name, value in options.items():
        setattr(args, name, value)
    return base.run_builds_from_args(args, LOG, force_run=True)


def _warehouses(sessions: List[Dict[str, Any]]) -> List[str]:
    return [params["warehouse"] for params in sessions]


def _said(caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]) -> str:
    """What the run warned and printed, on one line (the console wraps)."""
    out = capsys.readouterr()
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    return " ".join(" ".join(warned + [out.out, out.err]).split())


# ------------------------------------------------------------------ the order, one test per row


def test_the_flag_beats_the_class_and_says_so(sessions, caplog, capsys) -> None:
    _write(_contract(_build(computeClass="transform-small")))
    assert _run(warehouse="BREAK_GLASS_WH") == 0
    assert _warehouses(sessions) == ["BREAK_GLASS_WH"]
    assert "--warehouse" in _said(caplog, capsys)


def test_apply_takes_a_warehouse_flag() -> None:
    args = cli_mod.build_parser().parse_args(["apply", "c.yaml", "--warehouse", "BREAK_GLASS_WH"])
    assert args.warehouse == "BREAK_GLASS_WH"


@pytest.mark.parametrize(("env", "warehouse"), [(None, "DEV_L"), ("prod", "PRD_L")])
def test_the_class_names_the_warehouse_of_the_environment(sessions, env, warehouse) -> None:
    _write(_contract(_build(computeClass="transform-large")))
    assert _run(env=env) == 0
    assert _warehouses(sessions) == [warehouse]


def test_the_class_beats_the_bindings_warehouse(sessions) -> None:
    _write(_contract(_build(computeClass="transform-large"), location={"warehouse": "LOCATION_WH"}))
    assert _run() == 0
    assert _warehouses(sessions) == ["DEV_L"]


@pytest.mark.parametrize(
    ("resources", "location", "properties", "warehouse"),
    [
        (
            {"warehouse": "RES_WH"},
            {"warehouse": "LOCATION_WH"},
            {"warehouse": "PROP_WH"},
            "RES_WH",
        ),
        ({}, {"warehouse": "LOCATION_WH"}, {"warehouse": "PROP_WH"}, "LOCATION_WH"),
        ({}, {}, {"warehouse": "PROP_WH"}, "PROP_WH"),
    ],
    ids=["build-resources", "binding-location", "binding-properties"],
)
def test_the_contracts_warehouse_beats_the_default_class(
    sessions, resources, location, properties, warehouse
) -> None:
    _write(_contract(_build(**resources), location=location, properties=properties))
    assert _run() == 0
    assert _warehouses(sessions) == [warehouse]


@pytest.mark.parametrize("field", ["resources", "properties"])
def test_a_deprecated_warehouse_the_policy_does_not_list_is_refused(sessions, field) -> None:
    contract = (
        _contract(_build(warehouse="UNLISTED_WH"))
        if field == "resources"
        else _contract(properties={"warehouse": "UNLISTED_WH"})
    )
    _write(contract)
    assert _run() != 0
    assert sessions == []


def test_another_builds_warehouse_does_not_reach_a_build(sessions) -> None:
    _write(_contract(_build("first", warehouse="RES_WH"), _build("second")))
    assert _run() == 0
    assert _warehouses(sessions) == ["RES_WH", "DEV_XS"]


def test_a_build_that_names_nothing_gets_the_default_class(sessions) -> None:
    _write(_contract())
    assert _run(env="prod") == 0
    assert _warehouses(sessions) == ["PRD_S"]


def test_the_environment_variable_is_ignored_where_a_policy_is(
    sessions, monkeypatch, caplog, capsys
) -> None:
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "SHELL_WH")
    _write(_contract())
    assert _run() == 0
    assert _warehouses(sessions) == ["DEV_XS"]
    said = _said(caplog, capsys)
    assert "SNOWFLAKE_WAREHOUSE" in said and "transform-small" in said and "DEV_XS" in said


def test_with_no_class_and_no_default_the_build_runs_on_compute_wh(
    sessions, monkeypatch, caplog, capsys
) -> None:
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "SHELL_WH")
    _write(_contract(), _NO_DEFAULT)
    assert _run() == 0
    assert _warehouses(sessions) == ["COMPUTE_WH"]
    said = _said(caplog, capsys)
    assert "SNOWFLAKE_WAREHOUSE" in said and "defaultClass" in said


def test_an_iceberg_bindings_location_warehouse_is_not_compute(sessions) -> None:
    _write(_contract(location={"warehouse": "shelf_catalog"}, table_format="iceberg"))
    assert _run() == 0
    assert _warehouses(sessions) == ["DEV_XS"]


def test_the_session_takes_the_classs_timeouts_and_tag(sessions) -> None:
    _write(_contract(_build(computeClass="transform-small")))
    assert _run(env="prod") == 0
    assert sessions[0]["session_params"] == {
        "QUERY_TAG": "forge:silver.shelf.loans:prod",
        "STATEMENT_TIMEOUT_IN_SECONDS": 3600,
        "STATEMENT_QUEUED_TIMEOUT_IN_SECONDS": 120,
    }


@pytest.mark.parametrize("policy", [_POLICY, None], ids=["policy", "no-policy"])
def test_the_deprecated_fields_are_warned_about_once_a_run(sessions, policy, caplog) -> None:
    _write(
        _contract(
            _build("first", warehouse="RES_WH"),
            _build("second"),
            properties={"warehouse": "PROP_WH"},
        ),
        policy,
    )
    assert _run() == 0
    assert len([r for r in caplog.records if "deprecated" in r.getMessage().lower()]) == 1


@pytest.mark.parametrize(
    "policy",
    [None, "fluidComputePolicy: 1\nenvironments: [dev\n", _POLICY.replace("dev: DEV_L, ", "")],
    ids=["no-file", "unreadable", "no-warehouse-for-env"],
)
def test_a_class_the_policy_cannot_answer_opens_no_session(sessions, policy) -> None:
    _write(_contract(_build(computeClass="transform-large")), policy)
    assert _run() != 0
    assert sessions == []


# ------------------------------------------------------------------ a release and a saved plan


def _make_bundle() -> None:
    args = cli_mod.build_parser().parse_args(
        ["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "out.tgz"]
    )
    assert bundle_run(args, LOG) == 0


def _make_plan() -> Dict[str, Any]:
    args = cli_mod.build_parser().parse_args(["plan", "contract.fluid.yaml", "--out", "plan.json"])
    assert plan_run(args, LOG) == 0
    return json.loads(Path("plan.json").read_text())


def test_a_run_from_a_bundle_reads_the_bundles_policy(sessions) -> None:
    _write(_contract(_build(computeClass="transform-large")))
    _make_bundle()
    Path(cp.POLICY_FILENAME).write_text(_POLICY.replace("DEV_L", "LATER_WH"))
    assert _run("out.tgz") == 0
    assert _warehouses(sessions) == ["DEV_L"]


def test_a_bundle_without_a_policy_runs_as_it_did(sessions, monkeypatch) -> None:
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "SHELL_WH")
    _write(_contract(), None)
    _make_bundle()
    Path(cp.POLICY_FILENAME).write_text(_POLICY)
    assert _run("out.tgz") == 0
    assert _warehouses(sessions) == ["SHELL_WH"]


def test_a_run_from_a_plan_uses_what_the_plan_records(sessions) -> None:
    _write(_contract(_build(computeClass="transform-large")))
    plan = _make_plan()
    Path(cp.POLICY_FILENAME).write_text(_POLICY.replace("DEV_L", "LATER_WH").replace("7200", "60"))
    assert _run("plan.json", plan_data=None) == 0
    assert _warehouses(sessions) == ["DEV_L"]
    assert sessions[0]["session_params"]["STATEMENT_TIMEOUT_IN_SECONDS"] == 7200
    assert plan["attribution"]["compute"][0]["warehouse"] == "DEV_L"


def test_a_plan_with_no_record_for_a_class_is_refused(sessions) -> None:
    _write(_contract(_build(computeClass="transform-large")))
    plan = _make_plan()
    del plan["attribution"]["compute"]
    Path("plan.json").write_text(json.dumps(plan))
    assert _run("plan.json") != 0
    assert sessions == []


@pytest.mark.parametrize("flag", [None, "BREAK_GLASS_WH"])
def test_a_plan_of_an_older_fluid_runs_as_it_did(sessions, monkeypatch, caplog, flag) -> None:
    """0.55.0 recorded no warehouse and no content digest, and applied no class."""
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "SHELL_WH")
    _write(_contract(_build("first", computeClass="transform-large"), _build("second")))
    plan = _make_plan()
    del plan["attribution"]["compute"], plan["contentDigest"]
    Path("plan.json").write_text(json.dumps(plan))
    caplog.clear()
    assert _run("plan.json", warehouse=flag) == 0
    assert _warehouses(sessions) == [flag or "SHELL_WH"] * 2
    said = [m for m in _warned(caplog) if "is not applied" in m]
    assert len(said) == 1 and "transform-large" in said[0] and "Plan again" in said[0]


# ------------------------------------------------------------------ what the plan records


def _policy() -> cp.ComputePolicy:
    return cp.parse_policy(_POLICY.encode())


def _recorded(contract: Dict[str, Any]) -> Dict[str, str]:
    rows = compute_snapshot.plan_record(contract, _policy(), None)
    return {row["build"]: row["warehouse"] for row in rows}


def test_another_builds_warehouse_does_not_drop_a_build_from_the_record() -> None:
    contract = _contract(_build("first", warehouse="RES_WH"), _build("second"))
    assert _recorded(contract) == {"second": "DEV_XS"}


def test_an_iceberg_location_warehouse_does_not_drop_a_build_from_the_record() -> None:
    contract = _contract(location={"warehouse": "shelf_catalog"}, table_format="iceberg")
    assert _recorded(contract) == {"transform": "DEV_XS"}


def _acquisition() -> Dict[str, Any]:
    build = _build("ingest", computeClass="transform-small")
    build.update(pattern="acquisition", engine="dlt")
    del build["properties"]
    return build


def test_an_acquisition_build_is_not_in_the_record() -> None:
    assert _recorded(_contract(_acquisition())) == {}


@pytest.mark.parametrize(
    ("build", "noted"),
    [
        (_build(computeClass="transform-small"), False),
        (_acquisition(), True),
    ],
    ids=["sql-build", "acquisition-build"],
)
def test_only_a_runner_that_applies_no_class_is_noted(build, noted) -> None:
    assert bool(cp.unapplied_class_notes(_contract(build))) is noted


# ------------------------------------------------------------------ dbt


@pytest.fixture()
def dbt(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Each dbt command a run starts: its environment and the profile it was given."""
    started: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        dbt_runner,
        "_dbt_launch",
        lambda build: dbt_runner._DbtLaunch("host", executable="dbt-stub", adapter="snowflake"),
    )
    real = subprocess.run

    def _fake(command: Any, *args: Any, **kwargs: Any) -> Any:
        if command[0] != "dbt-stub" or "--profiles-dir" not in command:
            return real(command, *args, **kwargs)
        profiles = Path(command[command.index("--profiles-dir") + 1]) / "profiles.yml"
        document = yaml.safe_load(profiles.read_text())
        (profile,) = document.values()
        started.append(
            {"env": dict(kwargs["env"]), "output": profile["outputs"][profile["target"]]}
        )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(dbt_runner.subprocess, "run", _fake)
    return started


def _dbt_contract(**resources: Any) -> Dict[str, Any]:
    build = _build(**resources)
    build.update(
        pattern="hybrid-reference",
        engine="dbt-snowflake",
        repository="./dbt",
        properties={"model": "loans"},
    )
    Path("dbt").mkdir()
    Path("dbt/dbt_project.yml").write_text("name: shelf\nprofile: shelf\nversion: '1'\n")
    return _contract(build)


def _own_profile(warehouse: str) -> None:
    Path("dbt/profiles.yml").write_text(
        "shelf:\n  target: dev\n  outputs:\n    dev:\n      type: snowflake\n"
        f"      account: xy12345\n      warehouse: {warehouse}\n"
    )


def test_dbt_gets_the_classs_warehouse_in_its_profile_and_environment(dbt) -> None:
    _write(_dbt_contract(computeClass="transform-large"))
    assert _run(env="prod") == 0
    assert dbt[0]["output"]["warehouse"] == "PRD_L"
    assert dbt[0]["output"]["query_tag"] == "forge:silver.shelf.loans:prod"
    assert dbt[0]["env"]["SNOWFLAKE_WAREHOUSE"] == "PRD_L"


def test_dbt_keeps_its_environment_where_no_policy_is(dbt) -> None:
    _write(_dbt_contract(), None)
    assert _run() == 0
    assert "SNOWFLAKE_WAREHOUSE" not in dbt[0]["env"]
    assert dbt[0]["output"]["warehouse"] == ""


def test_a_profile_that_names_another_warehouse_is_warned_about(dbt, caplog, capsys) -> None:
    _write(_dbt_contract(computeClass="transform-large"))
    _own_profile("PROFILE_WH")
    assert _run() == 0
    said = _said(caplog, capsys)
    assert "PROFILE_WH" in said and "DEV_L" in said


def test_dbt_in_a_container_is_handed_the_classs_warehouse(monkeypatch) -> None:
    _write(_dbt_contract(computeClass="transform-large"))
    commands: List[List[str]] = []
    monkeypatch.setattr(
        dbt_runner,
        "_dbt_launch",
        lambda build: dbt_runner._DbtLaunch("container", adapter="snowflake"),
    )

    def _fake(command: Any, *args: Any, **kwargs: Any) -> Any:
        commands.append(list(command))
        assert kwargs["env"]["SNOWFLAKE_WAREHOUSE"] == "DEV_L"
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(dbt_runner.subprocess, "run", _fake)
    assert _run() == 0
    (run_command,) = [c for c in commands if c[:2] == ["docker", "run"]]
    assert "SNOWFLAKE_WAREHOUSE" in run_command


@pytest.mark.parametrize("launch", ["host", "container"])
def test_dbt_gets_the_runs_project_and_the_classs_warehouse(monkeypatch, launch) -> None:
    _write(_dbt_contract(computeClass="transform-large"))
    seen: List[Any] = []
    monkeypatch.setattr(
        dbt_runner,
        "_dbt_launch",
        lambda build: dbt_runner._DbtLaunch(launch, executable="dbt-stub", adapter="snowflake"),
    )
    monkeypatch.setattr(
        dbt_runner,
        "_hand_over_place",
        lambda *args: dbt_runner._RUN_PLACE.set({DBT_PROJECT_ENV: "shelf-project"}),
    )

    def _fake(command: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append((list(command), dict(kwargs["env"])))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(dbt_runner.subprocess, "run", _fake)
    try:
        assert _run() == 0
    finally:
        dbt_runner._RUN_PLACE.set({})
    command, env = seen[-1]
    assert env["SNOWFLAKE_WAREHOUSE"] == "DEV_L"
    assert env[DBT_PROJECT_ENV] == "shelf-project"
    if launch == "container":
        assert {"SNOWFLAKE_WAREHOUSE", DBT_PROJECT_ENV} <= set(command)


# ------------------------------------------------------------------ no policy file, no change

_NO_CHANGE = {
    "shell-variable": ({}, {}, {}, "SHELL_WH", "SHELL_WH"),
    "nothing": ({}, {}, {}, None, "COMPUTE_WH"),
    "location": ({}, {"warehouse": "LOCATION_WH"}, {}, "SHELL_WH", "LOCATION_WH"),
    "location-and-properties": (
        {},
        {"warehouse": "LOCATION_WH"},
        {"warehouse": "PROP_WH"},
        None,
        "LOCATION_WH",
    ),
    "resources-and-location": (
        {"warehouse": "RES_WH"},
        {"warehouse": "LOCATION_WH"},
        {},
        None,
        "RES_WH",
    ),
    "properties": ({}, {}, {"warehouse": "PROP_WH"}, "SHELL_WH", "PROP_WH"),
}


@pytest.mark.parametrize("case", list(_NO_CHANGE))
def test_without_a_policy_a_sql_build_runs_as_it_did(sessions, monkeypatch, case) -> None:
    resources, location, properties, shell, warehouse = _NO_CHANGE[case]
    if shell:
        monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", shell)
    _write(_contract(_build(**resources), location=location, properties=properties), None)
    assert _run(env="prod") == 0
    assert sessions == [
        {
            "account": "xy12345",
            "user": "LOADER",
            "password": "not-a-real-password",  # pragma: allowlist secret
            "warehouse": warehouse,
            "database": "SHELF_DB",
            "schema": "LENDING",
            "session_params": {"QUERY_TAG": "forge:silver.shelf.loans"},
        }
    ]


def test_without_a_policy_another_builds_warehouse_still_reaches_a_build(sessions) -> None:
    _write(_contract(_build("first"), _build("second", warehouse="RES_WH")), None)
    assert _run() == 0
    assert _warehouses(sessions) == ["RES_WH", "RES_WH"]


@pytest.mark.parametrize(
    ("resources", "location", "shell", "warehouse"),
    [
        ({}, {}, "SHELL_WH", "SHELL_WH"),
        ({"warehouse": "RES_WH"}, {}, "SHELL_WH", "RES_WH"),
        ({}, {"warehouse": "LOCATION_WH"}, None, ""),
    ],
    ids=["shell-variable", "resources", "location-not-read"],
)
def test_without_a_policy_dbts_profile_is_what_it_was(
    dbt, monkeypatch, resources, location, shell, warehouse
) -> None:
    if shell:
        monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", shell)
    contract = _dbt_contract(**resources)
    contract["exposes"][0]["binding"]["location"].update(location)
    _write(contract, None)
    assert _run() == 0
    assert dbt[0]["output"]["warehouse"] == warehouse
    assert "query_tag" not in dbt[0]["output"]
    assert dbt[0]["env"].get("SNOWFLAKE_WAREHOUSE") == shell


# ------------------------------------------------------------------ timeouts and the flag's line


def test_a_dbt_build_records_no_statement_timeout() -> None:
    contract = _dbt_contract(computeClass="transform-large")
    (row,) = compute_snapshot.plan_record(contract, _policy(), None)
    assert row["statementTimeoutSeconds"] is None


def test_a_dbt_run_says_once_that_the_class_timeout_is_not_applied(dbt, caplog) -> None:
    contract = _dbt_contract(computeClass="transform-large")
    contract["builds"][0]["execution"]["trigger"] = {"type": "manual", "iterations": 2}
    _write(contract)
    assert _run(delay=0) == 0
    said = [r.getMessage() for r in caplog.records if "statement timeout" in r.getMessage()]
    assert len(dbt) == 2
    assert len(said) == 1
    assert "transform" in said[0] and "warehouse or the user" in said[0]


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_resolve_gives_a_dbt_build_no_timeout_it_will_not_have(capsys, as_json) -> None:
    _write(_dbt_contract(computeClass="transform-large"))
    argv = ["compute", "resolve", "contract.fluid.yaml", *(["--json"] if as_json else [])]
    assert cli_mod.main(argv) == 0
    out = " ".join(capsys.readouterr().out.split())
    if as_json:
        assert '"statementTimeoutSeconds": null' in out
    else:
        assert "statement timeout 7200s" not in out
        assert "dbt does not apply" in out and "warehouse or the user" in out


def test_the_flag_keeps_the_classs_statement_timeout(sessions) -> None:
    _write(_contract(_build(computeClass="transform-small")))
    assert _run(warehouse="BREAK_GLASS_WH") == 0
    assert sessions[0]["session_params"]["STATEMENT_TIMEOUT_IN_SECONDS"] == 3600
    assert sessions[0]["session_params"]["STATEMENT_QUEUED_TIMEOUT_IN_SECONDS"] == 120


def test_a_contract_warehouse_takes_no_timeout_and_no_plan_row(sessions) -> None:
    contract = _contract(_build(warehouse="RES_WH"))
    _write(contract)
    assert _run() == 0
    assert sessions[0]["session_params"] == {"QUERY_TAG": "forge:silver.shelf.loans"}
    assert compute_snapshot.plan_record(contract, _policy(), None) == []


def test_the_flags_line_names_the_build_the_warehouse_and_the_flag(sessions, capsys) -> None:
    _write(_contract(_build(computeClass="transform-small")))
    assert _run(warehouse="BREAK_GLASS_WH") == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "Build transform: running on BREAK_GLASS_WH, from --warehouse." in out
    assert "DEV_XS" not in out


@pytest.mark.parametrize("source", ["plan.json", "out.tgz"])
def test_the_flag_over_a_recorded_warehouse_names_both(sessions, caplog, source) -> None:
    _write(_contract(_build(computeClass="transform-large")))
    _make_plan() if source == "plan.json" else _make_bundle()
    assert _run(source, warehouse="BREAK_GLASS_WH") == 0
    assert _warehouses(sessions) == ["BREAK_GLASS_WH"]
    assert sessions[0]["session_params"]["STATEMENT_TIMEOUT_IN_SECONDS"] == 7200
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("BREAK_GLASS_WH" in m and "DEV_L" in m for m in warned)


@pytest.mark.parametrize(
    ("profile", "recorded"),
    [("PROFILE_WH", "PROFILE_WH"), (None, "DEV_L")],
    ids=["profile-names-another", "generated-profile"],
)
def test_dbts_run_record_holds_the_warehouse_dbt_ran_on(dbt, profile, recorded) -> None:
    _write(_dbt_contract(computeClass="transform-large"))
    if profile:
        _own_profile(profile)
    Path("dbt/target").mkdir()
    Path("dbt/target/run_results.json").write_text(
        json.dumps({"metadata": {}, "results": [], "elapsed_time": 0})
    )
    assert _run() == 0
    (record,) = Path(".fluid/runs/silver.shelf.loans/transform/runs").glob("*.json")
    assert json.loads(record.read_text())["facets"]["warehouse"] == recorded


# ------------------------------------------------------------------ a plan from a policy, no rows


def _warned(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("resources", "policy", "warehouse"),
    [({"warehouse": "RES_WH"}, _POLICY, "RES_WH"), ({}, _NO_DEFAULT, "COMPUTE_WH")],
    ids=["contract-warehouse", "no-default"],
)
def test_a_plan_with_no_rows_runs_as_the_contract_does(
    sessions, monkeypatch, resources, policy, warehouse
) -> None:
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "SHELL_WH")
    _write(_contract(_build(**resources)), policy)
    assert _make_plan()["attribution"]["compute"] == []
    assert _run("plan.json") == 0
    assert _warehouses(sessions) == [warehouse]
    assert sessions[0]["session_params"] == {"QUERY_TAG": "forge:silver.shelf.loans"}


def test_the_flag_over_a_plans_contract_warehouse_names_both(sessions, caplog) -> None:
    _write(_contract(_build(warehouse="RES_WH")))
    _make_plan()
    assert _run("plan.json", warehouse="BREAK_GLASS_WH") == 0
    assert any("BREAK_GLASS_WH" in m and "RES_WH" in m for m in _warned(caplog))


@pytest.mark.parametrize("case", ["no-policy", "not-snowflake"])
def test_a_plan_records_nothing_where_no_policy_answers(case) -> None:
    contract = _contract()
    if case == "not-snowflake":
        contract["builds"][0]["execution"]["runtime"]["platform"] = "local"
        contract["exposes"][0]["binding"] = {
            "platform": "local",
            "format": "csv",
            "location": {"path": "out/loans.csv"},
        }
    _write(contract, None if case == "no-policy" else _POLICY)
    assert "compute" not in _make_plan()["attribution"]


# ------------------------------------------------------------------ a plan of another environment


def test_a_plan_of_another_environment_is_refused(sessions, caplog, capsys) -> None:
    _write(_contract(_build("first", warehouse="RES_WH"), _build("second")))
    _make_plan()
    assert _run("plan.json", env="prod") != 0
    assert sessions == []
    said = _said(caplog, capsys)
    assert "environment dev," in said
    assert "Plan again with --env prod." in said
    assert any("compute-plan-environment" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------ the queued timeout in a plan


def test_a_plan_records_and_applies_the_queued_timeout(sessions) -> None:
    _write(_contract(_build(computeClass="transform-small")))
    assert _make_plan()["attribution"]["compute"][0]["statementQueuedTimeoutSeconds"] == 120
    assert _run("plan.json") == 0
    assert sessions[0]["session_params"]["STATEMENT_QUEUED_TIMEOUT_IN_SECONDS"] == 120


def test_a_dbt_build_records_no_queued_timeout() -> None:
    contract = _dbt_contract(computeClass="transform-small")
    (row,) = compute_snapshot.plan_record(contract, _policy(), None)
    assert row["statementQueuedTimeoutSeconds"] is None


def test_a_queued_timeout_that_is_no_number_is_unusable(sessions, caplog) -> None:
    _write(_contract(_build(computeClass="transform-small")))
    plan = _make_plan()
    plan["attribution"]["compute"][0]["statementQueuedTimeoutSeconds"] = "120"
    Path("plan.json").write_text(json.dumps(plan))
    assert _run("plan.json", no_verify_plan_binding=True) != 0
    assert sessions == []


def test_the_attribution_schema_lists_the_queued_timeout() -> None:
    schema = Path(cp.__file__).parent / "schemas" / "attribution-1.json"
    row = json.loads(schema.read_text())["properties"]["compute"]["items"]["properties"]
    assert row["statementQueuedTimeoutSeconds"] == {"type": ["integer", "null"]}


# ------------------------------------------------------------------ a contract warehouse's value


@pytest.mark.parametrize("written", ["   ", "{{ env.WH }}"], ids=["blank", "empty-variable"])
@pytest.mark.parametrize("field", ["resources", "location", "properties"])
def test_an_empty_contract_warehouse_is_not_named(sessions, monkeypatch, written, field) -> None:
    monkeypatch.setenv("WH", "")
    named = {"warehouse": written}
    contract = (
        _contract(_build(**named))
        if field == "resources"
        else _contract(**{field: named})  # type: ignore[arg-type]
    )
    _write(contract)
    if written.startswith("{{"):
        # The SQL runner refuses an empty variable when it renders the contract, so the
        # decision is read where it is made.
        (made,) = compute_run.prepare_run(
            contract=contract,
            builds=contract["builds"],
            source="contract.fluid.yaml",
            plan_data=None,
            environment=None,
            flag=None,
            log=LOG,
        ).values()
        assert made.warehouse == "DEV_XS"
        return
    assert _run() == 0
    assert _warehouses(sessions) == ["DEV_XS"]


_MARKER = "$$$DBT_SECRET_START$$$DBT_ENV_SECRET_X$$$DBT_SECRET_END$$$"


@pytest.mark.parametrize("source", ["contract.fluid.yaml", "out.tgz", "plan.json"])
@pytest.mark.parametrize(
    "written", ["two words", _MARKER, "{{ env.WH }}"], ids=["words", "marker", "variable"]
)
def test_a_contract_warehouse_that_is_no_name_is_refused(
    sessions, monkeypatch, caplog, capsys, source, written
) -> None:
    monkeypatch.setenv("WH", "from the shell")
    _write(_contract(location={"warehouse": written}))
    if source == "plan.json":
        _make_plan()
    elif source == "out.tgz":
        _make_bundle()
    capsys.readouterr()
    caplog.clear()
    assert _run(source) != 0
    assert sessions == []
    assert any("compute-warehouse-unusable" in r.getMessage() for r in caplog.records)
    assert "from the shell" not in _said(caplog, capsys)


def test_the_flags_own_value_is_not_checked(sessions) -> None:
    _write(_contract())
    assert _run(warehouse="BREAK-GLASS") == 0
    assert _warehouses(sessions) == ["BREAK-GLASS"]


# ----------------------------------------------- --warehouse where a build names no class


_SOURCES = ["contract.fluid.yaml", "out.tgz", "plan.json"]
_NO_ENVIRONMENT = _POLICY.replace("defaultEnvironment: dev\n", "")


def _input(source: str, env: Optional[str]) -> None:
    if source == "out.tgz":
        _make_bundle()
    elif source == "plan.json":
        argv = ["plan", "contract.fluid.yaml", "--out", "plan.json"]
        args = cli_mod.build_parser().parse_args(argv + (["--env", env] if env else []))
        assert plan_run(args, LOG) == 0


@pytest.mark.parametrize(
    ("source", "env"),
    [(source, None) for source in _SOURCES]
    + [("contract.fluid.yaml", "staging"), ("plan.json", "staging")],
)
def test_the_flag_needs_no_environment_the_policy_lists(sessions, source, env) -> None:
    _write(_contract(), _NO_ENVIRONMENT)
    _input(source, env)
    assert _run(source, env=env) != 0, "without the flag the default class has no warehouse"
    assert _run(source, env=env, warehouse="BREAK_GLASS_WH") == 0
    assert _warehouses(sessions) == ["BREAK_GLASS_WH"]
    # Such a plan records no class, so no timeout either.
    timeout = None if source == "plan.json" else 3600
    params = sessions[0].get("session_params") or {}
    assert params.get("STATEMENT_TIMEOUT_IN_SECONDS") == timeout


@pytest.mark.parametrize("source", _SOURCES)
def test_the_flag_does_not_answer_for_a_class_that_is_named(sessions, source) -> None:
    _write(_contract(_build(), _build("named", computeClass="transform-large")), _NO_ENVIRONMENT)
    _input(source, None)
    assert _run(source, warehouse="BREAK_GLASS_WH") != 0
    assert sessions == []


@pytest.mark.parametrize("source", ["contract.fluid.yaml", "plan.json"])
def test_the_flag_does_not_answer_for_a_policy_that_cannot_be_read(sessions, source) -> None:
    _write(_contract(), "apiVersion: nonsense\n")
    _input(source, None)
    assert _run(source, warehouse="BREAK_GLASS_WH") != 0
    assert sessions == []


def test_the_flag_does_not_take_a_plan_to_another_environment(sessions) -> None:
    _write(_contract())
    _input("plan.json", "dev")
    with pytest.raises(base.CLIError, match="plan_env_mismatch"):
        _run("plan.json", env="prod", warehouse="BREAK_GLASS_WH")
    assert sessions == []


@pytest.mark.parametrize("source", _SOURCES)
def test_the_flag_wins_over_a_contract_warehouse_that_is_no_name(sessions, caplog, source) -> None:
    _write(_contract(location={"warehouse": "loans-wh"}))
    _input(source, None)
    caplog.clear()
    assert _run(source, warehouse="BREAK_GLASS_WH") == 0
    assert _warehouses(sessions) == ["BREAK_GLASS_WH"]
    assert not any("not on" in m for m in _warned(caplog))


# ------------------------------------------------------------------ rows, flags and dbt profiles


def test_a_build_with_no_applied_class_does_not_fail_the_record() -> None:
    policy = cp.parse_policy(_POLICY.replace(", prod: PRD_S}", "}").encode())
    ingest = _acquisition()
    del ingest["execution"]["runtime"]["resources"]["computeClass"]
    contract = _contract(ingest, _build(computeClass="transform-large"))
    rows = compute_snapshot.plan_record(contract, policy, "prod")
    assert [row["warehouse"] for row in rows] == ["PRD_L"]


def test_a_flag_that_no_build_uses_is_warned_about(caplog) -> None:
    build = _build()
    build["execution"]["runtime"]["platform"] = "local"
    compute_run.prepare_run(
        contract=_contract(build),
        builds=[build],
        source="contract.fluid.yaml",
        plan_data=None,
        environment=None,
        flag="BREAK_GLASS_WH",
        log=LOG,
    )
    (said,) = _warned(caplog)
    assert "--warehouse was not used" in said


def test_a_relative_profiles_dir_is_read_from_where_dbt_runs() -> None:
    Path("proj/prof").mkdir(parents=True)
    Path("proj/prof/profiles.yml").write_text(
        "shelf:\n  target: dev\n  outputs:\n    dev:\n      type: snowflake\n"
        "      warehouse: PROFILE_WH\n"
    )
    chosen = compute_run.BuildCompute(
        build="transform", runner=compute_run.DBT, warehouse="DEV_L", source="a class"
    )
    result = dbt_runner._warehouse_of_run(
        chosen, _build(), {"profile": "shelf"}, Path("prof"), Path("proj"), False
    )
    assert result[0] == ("PROFILE_WH", "dbt profile")


def test_a_generated_profile_that_is_not_snowflakes_is_warned_about(dbt, caplog, capsys) -> None:
    contract = _dbt_contract(computeClass="transform-large")
    del contract["builds"][0]["execution"]["runtime"]["platform"]
    _write(contract)
    assert _run(warehouse="BREAK_GLASS_WH") == 0
    assert dbt[0]["output"]["type"] == "duckdb"
    said = _said(caplog, capsys)
    assert "not a Snowflake one" in said
    assert "from --warehouse" not in said
    assert "statement timeout" not in said


@pytest.mark.parametrize("applied", [True, False], ids=["applied", "not-applied"])
def test_resolve_json_says_when_a_class_is_not_applied(capsys, applied) -> None:
    build = _build(computeClass="transform-small") if applied else _acquisition()
    _write(_contract(build))
    assert cli_mod.main(["compute", "resolve", "contract.fluid.yaml", "--json"]) == 0
    (decision,) = json.loads(capsys.readouterr().out)["decisions"]
    assert decision.get("applied", True) is applied
    assert ("applied" in decision) is not applied


# ------------------------------------------------------- a policy that cannot answer at plan time


@pytest.mark.parametrize(
    ("env", "policy"),
    [
        ("staging", _POLICY),
        (None, "apiVersion: nonsense\n"),
    ],
    ids=["environment-not-listed", "policy-unreadable"],
)
def test_a_plan_made_where_the_policy_cannot_answer_is_refused(
    sessions, monkeypatch, env, policy
) -> None:
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "SHELL_WH")
    _write(_contract(_build()), policy)
    assert _run(env=env) != 0
    argv = ["plan", "contract.fluid.yaml", "--out", "plan.json"]
    args = cli_mod.build_parser().parse_args(argv + (["--env", env] if env else []))
    assert plan_run(args, LOG) == 0
    plan = json.loads(Path("plan.json").read_text())
    assert plan["attribution"]["computeUnresolved"]
    assert _run("plan.json", env=env) != 0
    assert sessions == []


def test_a_bundle_without_a_policy_says_the_class_is_not_applied(sessions, caplog) -> None:
    _write(_contract(_build(computeClass="transform-small")))
    _make_bundle()
    with mock.patch.object(compute_snapshot, "read_bundle_policy", return_value=None):
        assert _run("out.tgz") == 0
    said = [r.getMessage() for r in caplog.records if "not applied" in r.getMessage()]
    assert len(said) == 1 and "transform-small" in said[0] and "fluid bundle" in said[0]


# ------------------------------------------------------ refused before anything is applied


@pytest.fixture
def tofu(monkeypatch) -> List[str]:
    """Each call of the OpenTofu engine, which applies nothing here."""
    from fluid_build.iac import runner

    calls: List[str] = []
    monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
    monkeypatch.setattr(runner, "require_tofu_version", lambda: None)

    def _applied(args: Any, logger: Any, **kwargs: Any) -> int:
        calls.append(str(args.contract))
        return 0

    monkeypatch.setattr("fluid_build.cli._apply_opentofu_engine.apply_via_opentofu", _applied)
    return calls


def _apply(source: str, *extra: str, mode: str = "amend-and-build") -> int:
    return cli_mod.main(["apply", source, "--mode", mode, "--yes", *extra])


def _applied_input(source: str, env: Any) -> None:
    if source == "out.tgz":
        _make_bundle()
    elif source == "plan.json":
        argv = ["plan", "contract.fluid.yaml", "--out", "plan.json", "--env", env]
        args = cli_mod.build_parser().parse_args(argv + ["--mode", "amend-and-build"])
        assert plan_run(args, LOG) == 0


@pytest.mark.parametrize(
    ("source", "resources", "env"),
    [
        ("contract.fluid.yaml", {"warehouse": "ROGUE_WH"}, None),
        ("out.tgz", {"warehouse": "ROGUE_WH"}, None),
        ("plan.json", {"computeClass": "transform-small"}, "staging"),
    ],
    ids=["contract", "bundle", "plan"],
)
def test_an_apply_is_refused_before_anything_is_applied(
    sessions, tofu, capsys, source, resources, env
) -> None:
    _write(_contract(_build(**resources)))
    _applied_input(source, env)
    assert _apply(source, *(["--env", env] if env else [])) != 0
    said = " ".join("".join(capsys.readouterr()).split())
    assert "nothing was applied" in said
    assert tofu == [] and sessions == []


def test_a_mode_that_runs_no_build_is_not_refused(sessions, tofu) -> None:
    _write(_contract(_build(warehouse="ROGUE_WH")))
    assert _apply("contract.fluid.yaml", mode="amend") == 0
    assert tofu and sessions == []


def test_the_gate_says_nothing_the_run_says(sessions, tofu, capsys) -> None:
    _write(_contract(_build(warehouse="DEV_XS")))
    assert _apply("contract.fluid.yaml") == 0
    assert tofu and len(sessions) == 1
    assert "".join(capsys.readouterr()).count("are deprecated") == 1


# ------------------------------------------------- a managed job beside the Snowflake build


def _mixed(monkeypatch, build: Dict[str, Any], flink: Any = None, own: Any = None) -> None:
    """A managed Flink job beside ``build``. ``flink``: the job's table is a Snowflake binding
    with these properties. ``own``: the properties of the binding the build writes."""
    monkeypatch.setattr(
        "fluid_build.streaming.runtime.reconcile",
        lambda *a, **k: [{"build": "ingest-orders", "status": "running"}],
    )
    example = Path(cli_mod.__file__).resolve().parents[2] / "examples" / "flink-iceberg"
    contract = yaml.safe_load((example / "contract.fluid.yaml").read_text())
    if flink:
        contract["exposes"][0]["binding"].update(platform="snowflake", properties=flink)
    build["outputs"] = ["loans"]
    contract["builds"] = contract["builds"] + [build]
    contract["exposes"] = contract["exposes"] + _contract(build, properties=own)["exposes"]
    _write(contract)


def test_the_gate_reads_the_contract_the_builds_get(sessions, tofu, monkeypatch) -> None:
    _mixed(monkeypatch, _build(), flink={"warehouse": "RES_WH"}, own={"warehouse": "ROGUE_WH"})
    assert _apply("contract.fluid.yaml", "--env", "dev") != 0
    assert tofu == [] and sessions == []


def test_the_gate_does_not_refuse_for_a_managed_jobs_table(sessions, tofu, monkeypatch) -> None:
    _mixed(monkeypatch, _build(), flink={"warehouse": "ROGUE_WH"})
    assert _apply("contract.fluid.yaml", "--env", "dev") == 0
    assert tofu and len(sessions) == 1


@pytest.mark.parametrize("resources", [{"computeClass": "transform-large"}, {}])
def test_a_mixed_plan_records_a_build_without_an_id_where_the_run_looks(
    sessions, tofu, monkeypatch, resources
) -> None:
    build = _build(**resources)
    del build["id"]
    _mixed(monkeypatch, build)
    assert _apply("contract.fluid.yaml", "--env", "dev") == 0
    _applied_input("plan.json", "dev")
    assert _apply("plan.json", "--env", "dev") == 0
    assert len(sessions) == 2
    assert sessions[0]["warehouse"] == sessions[1]["warehouse"]
