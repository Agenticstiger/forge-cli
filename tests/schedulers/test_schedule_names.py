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


def _make(
    command: str, engine: str, contract_id: str, *flags: str, name: str = "Garden", sql: str = ""
) -> int:
    """Write the schedule of ``contract_id`` into ``out``; the exit code."""
    task = {
        "taskId": "make",
        "type": "provider_action",
        "action": "aws.s3.ensure_bucket",
        "params": {"bucket": "beds"},
    }
    if sql:
        task |= {
            "action": "aws.athena.query",
            "params": {"query": sql, "output_location": "s3://b/"},
        }
    contract = {
        "id": contract_id,
        "name": name,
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


SAME_NAME = ["gold.garden", "gold-garden"]


@NAMES
def test_a_second_contract_does_not_take_the_file_of_the_first(
    engine: str, ending: str, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = SAME_NAME
    assert _make("generate schedule", engine, first) == 0
    before = _files()
    capsys.readouterr()

    assert _make("generate schedule", engine, second) == 1

    assert _files() == before and list(before) == [f"gold_garden{ending}.py"]
    said = "".join(capsys.readouterr())
    assert f"gold_garden{ending}.py" in said and first in said and second in said
    assert "another folder" in said and "another id" in said and "delete the file" in said
    # In one Airflow another folder does not help: the DAG id is the same.
    assert ("--dag-id" in said) is (engine == "airflow")


def test_two_exported_dags_with_one_dag_id_do_not_share_a_folder(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The files have two names, and Airflow keeps one DAG of an id, whichever it reads last."""
    first, second = SAME_NAME
    assert _make("export", "airflow", first) == 0
    before = _files()
    capsys.readouterr()

    assert _make("export", "airflow", second) == 1

    assert _files() == before
    said = "".join(capsys.readouterr())
    assert "gold_garden" in said and first in said and second in said


@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_two_exported_files_whose_names_differ_share_a_folder(engine: str) -> None:
    for contract_id in SAME_NAME:
        assert _make("export", engine, contract_id) == 0
    assert len(_files()) == 2


@NAMES
def test_ids_that_differ_in_case_alone(engine: str, ending: str) -> None:
    """One file where the file system ignores the case (macOS, Windows), two where it does not."""
    assert _make("generate schedule", engine, "Garden") == 0
    before = _files()
    Path("probe").write_text("", encoding="utf-8")
    one_file = Path("PROBE").exists()

    code = _make("generate schedule", engine, "garden")

    if one_file:
        assert code == 1 and _files() == before
    else:
        assert code == 0 and list(_files()) == [f"Garden{ending}.py", f"garden{ending}.py"]


@COMMANDS
@pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
def test_a_contract_writes_its_own_file_again(command: str, engine: str) -> None:
    assert _make(command, engine, "gold.garden") == 0
    assert _make(command, engine, "gold.garden", "--env", "dev") == 0
    assert len(_files()) == 1


def test_the_dags_of_two_environments_share_a_folder_under_two_ids() -> None:
    for env in ("dev", "prod"):
        flags = ("--env", env, "--dag-id", f"garden_{env}")
        assert _make("generate schedule", "airflow", "gold.garden", *flags) == 0
    assert list(_files()) == ["garden_dev_dag.py", "garden_prod_dag.py"]


FOREIGN = {
    "hand-written": "# the gardener's own\n",
    "empty": "",
    "not Python": "dag_id = '\n",
    "no id in it": '"""\nFLUID Generated DAG: Beds\n\nAuto-generated by FLUID Forge\n"""\n',
    "an id outside the header": "# Contract ID: gold.garden\n",
    "an id in somebody's own words": '"""\nOur beds.\n\nContract ID: gold.garden\n"""\n',
}


@pytest.mark.parametrize("theirs", list(FOREIGN.values()), ids=list(FOREIGN))
def test_export_leaves_a_file_that_does_not_say_whose_it_is(theirs: str) -> None:
    Path("out").mkdir()
    Path("out/gold.garden_dag.py").write_text(theirs, encoding="utf-8")

    assert _make("export", "airflow", "gold.garden") == 1

    assert _files() == {"gold.garden_dag.py": theirs}


@pytest.mark.parametrize(
    ("engine", "ending", "title"),
    [
        ("airflow", "_dag", "FLUID Generated Pipeline"),
        ("dagster", "_pipeline", "FLUID Generated Dagster Pipeline"),
        ("prefect", "_flow", "FLUID Generated Prefect Flow"),
    ],
)
def test_a_file_of_an_earlier_release_says_whose_it_is(
    engine: str, ending: str, title: str
) -> None:
    """The header as 0.55.0 wrote it: an upgrade stops nobody, and guards their files too."""

    def exported_by_0_55(contract_id: str) -> str:
        return (
            f'"""\n{title}: Garden\n\nContract ID: {contract_id}\nAWS Region: eu-west-1\n\n'
            "Auto-generated by FLUID Forge - DO NOT EDIT MANUALLY\n"
            'Generated: 2026-12-01T08:00:00.000000\n"""\n\nimport json\n'
        )

    Path("out").mkdir()
    path = Path(f"out/gold.garden{ending}.py")
    path.write_text(exported_by_0_55("silver.garden"), encoding="utf-8")
    assert _make("export", engine, "gold.garden") == 1
    assert path.read_text(encoding="utf-8") == exported_by_0_55("silver.garden")

    path.write_text(exported_by_0_55("gold.garden"), encoding="utf-8")
    assert _make("export", engine, "gold.garden") == 0
    assert path.read_text(encoding="utf-8") != exported_by_0_55("gold.garden")


def _build(contract_id: str, build_id: str) -> int:
    build = {
        "id": build_id,
        "engine": "sql",
        "properties": {"sql": "SELECT 1"},
        "execution": {"trigger": {"type": "schedule", "schedule": "0 3 * * *"}},
    }
    contract = {"id": contract_id, "name": "Beds", "provider": "aws", "builds": [build]}
    Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    return main(["generate", "schedule", "c.fluid.yaml", "-o", "out", "--overwrite"])


def test_a_scheduled_build_of_another_contract_keeps_its_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``fluid apply`` DAGs are named after the build, and two contracts may both have one."""
    assert _build("garden.beds", "water") == 0
    before = _files()
    assert list(before) == ["water_dag.py"]
    capsys.readouterr()

    assert _build("garden.trees", "water") == 1

    assert _files() == before
    said = "".join(capsys.readouterr())
    # Neither the contract's id nor --dag-id is in the name of this file.
    assert "one of the two builds another id" in said and "--dag-id" not in said
    assert _build("garden.trees", "water_trees") == 0
    assert _build("garden.beds", "water") == 0


@pytest.mark.parametrize("name", ["Garden\nContract ID: see the wiki", "a\n\nContract ID: b"])
def test_a_name_that_looks_like_an_id_does_not_hide_the_contract(name: str) -> None:
    assert _make("export", "airflow", "gold.garden", name=name) == 0
    assert _make("export", "airflow", "gold.garden", name=name) == 0
    before = _files()
    assert _make("export", "airflow", "gold-garden", name=name) == 1
    assert _files() == before


def test_a_large_file_says_whose_it_is_too() -> None:
    sql = "SELECT 1 -- " + "x" * 1_100_000
    assert _make("generate schedule", "airflow", "gold.garden", sql=sql) == 0
    before = _files()
    assert _make("generate schedule", "airflow", "gold-garden") == 1
    assert _files() == before
    assert _make("generate schedule", "airflow", "gold.garden", sql=sql) == 0


def _compose(contract_id: str, *flags: str) -> int:
    _make("generate schedule", "dagster", contract_id, "-o", f"aside-{contract_id}")
    return main(["scaffold-composer", "c.fluid.yaml", "--out-dir", "out", *flags])


def test_scaffold_composer_keeps_the_dag_of_another_contract(
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, second = SAME_NAME
    assert _compose(first) == 0
    before = _files()
    assert list(before) == ["gold_garden.py"]
    capsys.readouterr()

    assert _compose(second) == 1

    said = "".join(capsys.readouterr())
    assert _files() == before and first in said and second in said and "--out-dir" in said
    assert _compose(first) == 0
    assert _compose(second, "--force") == 0


@pytest.mark.parametrize("composer_first", [True, False])
def test_the_composer_dag_and_a_generated_one_with_its_dag_id_are_kept_apart(
    composer_first: bool,
) -> None:
    def generate(contract_id: str) -> int:
        return _make("generate schedule", "airflow", contract_id)

    one, other = (_compose, generate) if composer_first else (generate, _compose)
    assert one("gold.garden") == 0
    before = _files()
    assert other("gold-garden") == 1
    assert _files() == before


def test_generate_airflow_takes_the_file_of_another_contract_when_forced(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _make("generate schedule", "airflow", "gold.garden") == 0
    _make("generate schedule", "airflow", "gold-garden")  # leaves c.fluid.yaml for the next runs

    for target in ("out", "out/gold_garden_dag.py"):
        before = _files()
        capsys.readouterr()
        assert main(["generate-airflow", "c.fluid.yaml", "-o", target]) == 1
        assert _files() == before and "--force" in "".join(capsys.readouterr())
    assert main(["generate-airflow", "c.fluid.yaml", "-o", "out", "--force"]) == 0
    assert "Contract ID: gold-garden" in _files()["gold_garden_dag.py"]


def test_a_file_somebody_named_is_not_blamed_on_the_id(capsys: pytest.CaptureFixture[str]) -> None:
    assert _make("generate schedule", "airflow", "gold.garden", "-o", "aside") == 0
    assert main(["generate-airflow", "c.fluid.yaml", "-o", "out/current.py"]) == 0
    assert _make("generate schedule", "airflow", "silver.garden", "-o", "aside2") == 0
    capsys.readouterr()

    assert main(["generate-airflow", "c.fluid.yaml", "-o", "out/current.py"]) == 1

    said = "".join(capsys.readouterr())
    assert "another file with -o" in said and "another id" not in said
