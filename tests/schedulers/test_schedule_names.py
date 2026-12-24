# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two contracts, or two environments of one, never take each other's place by their names.

Each case goes through the root command, into one folder, as people share one.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict

import pytest
import yaml

from fluid_build.cli import main

pytestmark = pytest.mark.unit

COMMANDS = pytest.mark.parametrize("command", ["generate schedule", "export"])


@pytest.fixture(autouse=True)
def _nobodys_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.startswith("AWS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    monkeypatch.chdir(tmp_path)


def _make(command: str, engine: str, contract_id: str, *flags: str) -> int:
    """Write the schedule of ``contract_id`` into ``out``; the exit code."""
    task = {
        "taskId": "make",
        "type": "provider_action",
        "action": "aws.s3.ensure_bucket",
        "params": {"bucket": "beds"},
    }
    contract = {
        "id": contract_id,
        "name": "Garden",
        "provider": "aws",
        "exposes": [
            {
                "exposeId": "beds",
                "binding": {"platform": "aws", "location": {"region": "eu-west-1"}},
            }
        ],
        "orchestration": {"engine": engine, "schedule": "daily", "tasks": [task]},
    }
    Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    flag = "--engine" if command == "export" else "--scheduler"
    again = ["--overwrite"] if command != "export" else []
    return main([*command.split(), "c.fluid.yaml", flag, engine, "-o", "out", *again, *flags])


def _files() -> Dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(Path("out").glob("*.py"))}


def _deployment(command: str, contract_id: str, *flags: str) -> str:
    assert _make(command, "prefect", contract_id, *flags) == 0
    (source,) = _files().values()
    for path in Path("out").iterdir():
        path.unlink()
    (name,) = re.findall(r"\.serve\(\n\s+name='([^']*)'", source)
    return name


@COMMANDS
def test_a_deployment_is_named_after_the_contract_and_the_environment(command: str) -> None:
    assert _deployment(command, "gold.garden") == "gold.garden"
    assert _deployment(command, "gold.garden", "--env", "dev") == "gold.garden__dev"
    assert _deployment(command, "gold.garden", "--env", "prod") == "gold.garden__prod"


@COMMANDS
def test_ids_that_differ_in_punctuation_give_two_deployments(command: str) -> None:
    ids = ["gold.garden", "gold-garden", "gold_garden", "1garden", "garden"]
    assert [_deployment(command, i) for i in ids] == ids


def test_an_id_prefect_would_refuse_is_cleaned() -> None:
    """Prefect takes none of ``/ % & > <`` in a name, and the contract was not validated."""
    assert _deployment("generate schedule", "gold/garden & beds") == "gold_garden___beds"


NAMES = pytest.mark.parametrize(
    ("engine", "ending"), [("airflow", "_dag"), ("dagster", "_pipeline"), ("prefect", "_flow")]
)


@NAMES
def test_a_leading_digit_is_kept_in_the_name_of_the_file(engine: str, ending: str) -> None:
    for contract_id in ("1orders", "2orders", "orders"):
        assert _make("generate schedule", engine, contract_id) == 0
    assert list(_files()) == [
        f"{name}{ending}.py" for name in ("orders", "task_1orders", "task_2orders")
    ]


@COMMANDS
def test_a_leading_digit_is_kept_in_the_dag_id(command: str) -> None:
    assert _make(command, "airflow", "1orders") == 0
    (source,) = _files().values()
    assert "dag_id='task_1orders'," in source


def test_a_dag_id_somebody_types_keeps_its_digit() -> None:
    assert _make("generate schedule", "airflow", "orders", "--dag-id", "2026_orders") == 0
    assert list(_files()) == ["task_2026_orders_dag.py"]


def test_the_composer_dag_keeps_the_digit() -> None:
    assert _make("generate schedule", "airflow", "1orders") == 0
    assert main(["scaffold-composer", "c.fluid.yaml", "--out-dir", "composer"]) == 0
    (path,) = Path("composer").glob("*.py")
    assert path.name == "task_1orders.py"
    assert "dag_id='task_1orders'" in path.read_text(encoding="utf-8")


@NAMES
@pytest.mark.parametrize(
    ("contract_id", "name"),
    [("gold.garden", "gold_garden"), ("Gold-garden", "Gold_garden"), ("_beds", "_beds")],
)
def test_every_other_id_keeps_its_name(
    engine: str, ending: str, contract_id: str, name: str
) -> None:
    """A renamed DAG runs beside the file it was in, and starts without its history."""
    assert _make("generate schedule", engine, contract_id) == 0
    ((file, source),) = _files().items()
    assert file == f"{name}{ending}.py"
    if engine == "airflow":
        assert f"dag_id='{name}'," in source
