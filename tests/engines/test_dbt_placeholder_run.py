# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A generated project run by dbt itself, on DuckDB, over tables that hold rows or do not exist.

Skipped where dbt-duckdb is not installed. ``DBT_EXECUTABLE`` names a dbt that is not on the PATH.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import main

duckdb = pytest.importorskip("duckdb")


def _installed() -> Optional[str]:
    try:
        adapter = importlib.util.find_spec("dbt.adapters.duckdb")
    except ImportError:  # no dbt at all
        return None
    return shutil.which("dbt") if adapter else None


DBT = os.environ.get("DBT_EXECUTABLE") or _installed()
pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not DBT, reason="dbt-duckdb is not installed"),
]


@pytest.fixture(autouse=True)
def _in_a_folder_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _contract(**expose: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "town.library",
        "name": "Library",
        "domain": "town",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "builds": [
            {
                "id": "main",
                "engine": "dbt",
                "pattern": "hybrid-reference",
                "repository": "./out",
                "properties": {"model": "books"},
                "execution": {"runtime": {"platform": "local"}},
            }
        ],
        "exposes": [
            {
                "exposeId": "books",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/books.parquet"},
                },
                "contract": {
                    "schema": [
                        {"name": "id", "type": "string"},
                        {"name": "title", "type": "string"},
                    ]
                },
            }
            | expose
        ],
    }


def _project(contract: Dict[str, Any]) -> None:
    Path("library.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    assert main(["generate", "transformation", "library.fluid.yaml", "-o", "out"]) == 0
    project = yaml.safe_load(Path("out/dbt_project.yml").read_text(encoding="utf-8"))
    output = {"type": "duckdb", "path": str(Path("town.duckdb").resolve()), "schema": "main"}
    Path("out/profiles.yml").write_text(
        yaml.safe_dump({project["profile"]: {"target": "dev", "outputs": {"dev": output}}}),
        encoding="utf-8",
    )


def _sql(*statements: str) -> List[Any]:
    with duckdb.connect("town.duckdb") as connection:
        for statement in statements:
            answer = connection.execute(statement).fetchall()
    return list(answer)


def _dbt(*command: str) -> subprocess.CompletedProcess:
    env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    env.update(DBT_SEND_ANONYMOUS_USAGE_STATS="false", DO_NOT_TRACK="1")
    at = ["--project-dir", "out", "--profiles-dir", "out"]
    return subprocess.run(
        [str(DBT), "--no-version-check", "--no-use-colors", *command, *at],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


BOOKS = (
    "create table books as select * from (values ('1', 'Garden'), ('2', 'Harbour')) t(id, title)"
)


def test_rows_stay_and_a_new_project_runs_twice() -> None:
    _project(_contract())
    for _ in range(2):
        first = _dbt("run")
        assert first.returncode == 0, first.stdout
        assert first.stdout.count("it has no SQL yet and is built empty") == 1
    assert _sql("select count(*) from books") == [(0,)]

    _sql("insert into books values ('1', 'Garden')")
    stopped = _dbt("run")
    assert stopped.returncode == 1
    assert 'books" exists already and holds rows. This model is a placeholder' in stopped.stdout
    assert _sql("select * from books") == [("1", "Garden")]
    # Reading the project is no harm.
    assert _dbt("compile").returncode == 0


def test_the_check_comes_before_anything_dbt_does_to_the_relation() -> None:
    """A view in the table's place would be dropped, and a hook of the model would run first."""
    _project(_contract())
    model = Path("out/models/marts/books.sql")
    text = model.read_text(encoding="utf-8")
    hook = "materialized='table', pre_hook='create table hook_ran as select 1 as x'"
    model.write_text(text.replace("materialized='table'", hook), encoding="utf-8")
    _sql("create view books as select '1' as id, 'x' as title where false")

    assert _dbt("run").returncode == 1
    kinds = _sql("select table_name, table_type from information_schema.tables")
    assert kinds == [("books", "VIEW")]


def test_the_table_the_alias_names_is_the_one_that_is_asked() -> None:
    _project(_contract())
    entry = {"version": 2, "models": [{"name": "books", "config": {"alias": "kept"}}]}
    Path("out/models/marts/schema.yml").write_text(yaml.safe_dump(entry), encoding="utf-8")
    _sql("create table kept as select '1' as id, 'Garden' as title")

    assert _dbt("run").returncode == 1
    assert _sql("select count(*) from kept") == [(1,)]


def test_a_view_of_a_layout_runs_again() -> None:
    _project(_contract())
    model = Path("out/models/marts/books.sql")
    text = model.read_text(encoding="utf-8").replace("'table'", "'view'", 1)
    model.write_text(text, encoding="utf-8")
    assert [_dbt("run").returncode for _ in range(2)] == [0, 0]


def test_a_staging_view_leaves_a_table_of_its_name() -> None:
    contract = _contract()
    contract["consumes"] = [{"productId": "town.raw", "exposeId": "loans"}]
    _project(contract)
    _sql("create schema raw", "create table raw.loans as select '1' as id, 'x' as title")
    Path("out/models/sources.yml").write_text(
        yaml.safe_dump(
            {"sources": [{"name": "raw", "schema": "raw", "tables": [{"name": "loans"}]}]}
        )
    )
    assert [_dbt("run").returncode for _ in range(2)] == [0, 0]
    _sql("drop view stg_loans cascade", "create table stg_loans as select 1 as id")

    assert _dbt("run").returncode == 1
    kinds = _sql("select table_type from information_schema.tables where table_name = 'stg_loans'")
    assert kinds == [("BASE TABLE",)]


def test_fluid_apply_ends_with_the_sentence(
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(_contract())
    monkeypatch.setenv("DBT_EXECUTABLE", str(DBT))
    monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    apply = ["apply", "library.fluid.yaml", "--yes", "--mode", "amend-and-build"]
    assert main(apply) == 0, capfd.readouterr().out
    _sql("drop table if exists books", BOOKS)
    capfd.readouterr()

    assert main(apply) != 0

    printed = capfd.readouterr()
    said = " ".join((printed.out + printed.err).split())
    failed = said.index("failed with exit code")
    assert "holds rows. This model is a placeholder" in said[failed : failed + 400]
    assert _sql("select count(*) from books") == [(2,)]
