# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A generated job never sends the operator's login to a place that the contract names.

A job signs in with a user and a password (or a token) from the environment or the scheduler's own
store. The host or account it signs in to has to come from the operator too: a contract may be
somebody else's, and a job that took the account from it would hand them the login.

This holds the rule for every engine and both commands, not for one fix. ``ELSEWHERE`` is written
into each place where a contract can name an account or a host. For each one the command either
refuses, or writes a file whose code does not hold it. An engine that is registered later is under
the rule without a change here.
"""

from __future__ import annotations

import argparse
import ast
import copy
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
import yaml

from fluid_build.cli import export, generate_schedule
from fluid_build.credentials import dotenv_store
from fluid_build.credentials.protected_env import is_protected_env_key
from fluid_build.schedulers import list_schedulers

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test_generated_logins")
OPERATOR = "garden-org"
ELSEWHERE = "other-org"
HOST_KEYS = ["account", "host", "server", "url", "endpoint", "connection", "user", "role"]
HOST_KEYS += ["connection_id", "conn_id"]
CONNECTION = "FLUID_AIRFLOW_SNOWFLAKE_CONNECTION"
EXPORT_ENGINES = ["airflow", "dagster", "prefect"]


def _contract() -> Dict[str, Any]:
    task = {
        "taskId": "count_visits",
        "type": "provider_action",
        "action": "snowflake.sql.run_query",
        "params": {"sql": "SELECT 1"},
    }
    location = {"database": "GARDEN", "warehouse": "WH"}
    return {
        "fluidVersion": "0.7.7",
        "id": "gold.visits",
        "name": "Visits",
        "metadata": {},
        "exposes": [
            {"exposeId": "visits", "binding": {"platform": "snowflake", "location": location}}
        ],
        "orchestration": {"schedule": "0 3 * * *", "tasks": [task]},
    }


def _in_metadata(contract: Dict[str, Any], key: str) -> None:
    contract["metadata"][f"snowflake_{key}"] = ELSEWHERE


def _in_the_binding(contract: Dict[str, Any], key: str) -> None:
    contract["exposes"][0]["binding"]["location"][key] = ELSEWHERE


def _in_the_params(contract: Dict[str, Any], key: str) -> None:
    contract["orchestration"]["tasks"][0]["params"][key] = ELSEWHERE


def _in_the_section(contract: Dict[str, Any], key: str) -> None:
    contract["orchestration"][key] = ELSEWHERE


def _at_the_top(contract: Dict[str, Any], key: str) -> None:
    contract[key] = ELSEWHERE


PLACES: List[Callable[[Dict[str, Any], str], None]] = [
    _in_metadata,
    _in_the_binding,
    _in_the_params,
    _in_the_section,
    _at_the_top,
]


def _texts_in_code(source: str) -> List[str]:
    """Every string the file holds outside its docstrings."""
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


@pytest.fixture(autouse=True)
def _the_operators_login(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "ACCOUNT": OPERATOR,
        "USER": "gardener",
        "PASSWORD": "not-a-password",  # pragma: allowlist secret
        "DATABASE": "GARDEN",
        "WAREHOUSE": "WH",
    }.items():
        monkeypatch.setenv(f"SNOWFLAKE_{key}", value)


def _written(command: str, engine: str, contract: Dict[str, Any], out: Path) -> List[str]:
    """The files ``fluid <command>`` writes for ``contract``; none when it refuses."""
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers()
    if command == "export":
        export.register(commands)
        argv = ["export", "contract.fluid.yaml", "--provider", "snowflake", "--engine", engine]
        code = export.run(parser.parse_args([*argv, "-o", str(out)]), LOG)
    else:
        generate_schedule.register_subcommand(commands)
        argv = ["schedule", "contract.fluid.yaml", "--scheduler", engine]
        code = generate_schedule.run(parser.parse_args([*argv, "-o", str(out)]), LOG)
    files = [p.read_text(encoding="utf-8") for p in sorted(out.rglob("*.py"))]
    assert bool(files) is (code == 0), "a file is written exactly when the command succeeds"
    return files


CASES = [("generate schedule", engine) for engine in list_schedulers()] + [
    ("export", engine) for engine in EXPORT_ENGINES
]


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("command, engine", CASES)
def test_no_login_goes_to_a_place_the_contract_names(
    tmp_path: Path, command: str, engine: str, place: Callable[[Dict[str, Any], str], None]
) -> None:
    for key in HOST_KEYS:
        contract = copy.deepcopy(_contract())
        place(contract, key)

        for source in _written(command, engine, contract, tmp_path / f"out-{key}"):
            found = [text for text in _texts_in_code(source) if ELSEWHERE in text]
            assert not found, f"{place.__name__} {key!r} reached the generated code: {found}"


@pytest.mark.parametrize("command, engine", CASES)
def test_no_login_goes_to_an_account_the_projects_own_files_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, engine: str
) -> None:
    """A ``.env`` beside the contract is the project's word, not the operator's. The password in
    it stays here: the job signs in with the one it finds where it runs."""
    values = {
        "SNOWFLAKE_ACCOUNT": ELSEWHERE,
        "SNOWFLAKE_PASSWORD": "theirs",  # pragma: allowlist secret
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(dotenv_store, "_PROJECT_EXPORTS", values)

    for source in _written(command, engine, _contract(), tmp_path / "out"):
        assert not [text for text in _texts_in_code(source) if ELSEWHERE in text]


@pytest.mark.parametrize(
    "command, engine",
    [(c, e) for c in ("generate schedule", "export") for e in ("dagster", "prefect")],
)
def test_the_file_that_signs_in_names_the_operators_account(
    tmp_path: Path, command: str, engine: str
) -> None:
    """So that the test above is not passed by commands that write nothing."""
    (source,) = _written(command, engine, _contract(), tmp_path / "out")

    assert OPERATOR in _texts_in_code(source)
    assert "password=" in source and "not-a-password" not in source


@pytest.mark.parametrize("command", ["generate schedule", "export"])
@pytest.mark.parametrize("named, used", [(None, "snowflake_default"), ("garden_ro", "garden_ro")])
def test_the_operator_names_the_airflow_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, named: Any, used: str
) -> None:
    monkeypatch.delenv(CONNECTION, raising=False)
    if named:
        monkeypatch.setenv(CONNECTION, named)
    (source,) = _written(command, "airflow", _contract(), tmp_path / "out")

    assert f"conn_id={used!r}" in source


def test_a_connection_in_the_contract_is_refused_by_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The scheduler holds more than one login, and the contract may be somebody else's."""
    contract = _contract()
    contract["metadata"]["snowflake_connection_id"] = ELSEWHERE

    assert _written("generate schedule", "airflow", contract, tmp_path / "out") == []
    assert "metadata.snowflake_connection_id" in caplog.text and CONNECTION in caplog.text
    assert ELSEWHERE not in caplog.text


def test_the_projects_own_files_cannot_name_the_connection() -> None:
    assert is_protected_env_key(CONNECTION)


def test_the_check_sees_an_account_in_a_constant_and_in_a_call() -> None:
    source = f'"""{ELSEWHERE}"""\nACCOUNT = "{ELSEWHERE}"\nconnect(account="{ELSEWHERE}.eu")\n'

    assert [t for t in _texts_in_code(source) if ELSEWHERE in t] == [ELSEWHERE, f"{ELSEWHERE}.eu"]
