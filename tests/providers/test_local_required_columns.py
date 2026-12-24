# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A required column of a local file is judged by its data.

CSV and JSON cannot say that a column holds no null, and DuckDB writes every Parquet column as
optional. So ``fluid test`` warned about each required column of a local
expose, and said nothing when one held nulls.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402

pytestmark = pytest.mark.unit

FORMATS = ["parquet", "csv", "json", "duckdb"]


def _spec(path: Path, *columns: Dict[str, Any]) -> Dict[str, Any]:
    location: Dict[str, Any] = {"path": str(path)}
    if path.suffix == ".duckdb":
        location["table"] = "loans"
    return {
        "exposeId": "loans",
        "binding": {"platform": "local", "location": location},
        "contract": {"schema": list(columns)},
    }


def _land(folder: Path, fmt: str, select: str) -> Path:
    path = folder / f"loans.{fmt}"
    con = duckdb.connect(str(path) if fmt == "duckdb" else ":memory:")
    try:
        if fmt == "duckdb":
            con.execute(f"CREATE TABLE loans AS {select}")
        else:
            con.execute(f"COPY ({select}) TO '{path}'" + (" (HEADER)" if fmt == "csv" else ""))
    finally:
        con.close()
    return path


def _issues(folder: Path, spec: Dict[str, Any]) -> List[Any]:
    provider = LocalValidationProvider({"base_dir": str(folder)})
    result = provider.validate_resource(spec, provider.get_resource_schema(spec))
    found = [i for i in result.issues if i.category == "mode_mismatch"]
    assert result.success is not any(i.severity == "error" for i in result.issues)
    return found


ID = {"name": "id", "type": "integer", "required": True}
NAME = {"name": "name", "type": "string", "required": True}


@pytest.mark.parametrize("fmt", FORMATS)
class TestARequiredColumn:
    def test_without_a_null_it_is_no_finding(self, tmp_path, fmt):
        path = _land(tmp_path, fmt, "SELECT 1 AS id, 'ada' AS name UNION ALL SELECT 2, 'lin'")
        assert _issues(tmp_path, _spec(path, ID, NAME)) == []

    def test_a_null_is_an_error_that_names_the_column_and_the_count(self, tmp_path, fmt):
        path = _land(tmp_path, fmt, "SELECT 1 AS id, 'ada' AS name UNION ALL SELECT 2, NULL")
        (issue,) = _issues(tmp_path, _spec(path, ID, NAME))
        assert issue.severity == "error"
        assert issue.message == "Required field 'name' holds 1 null value in 2 rows"

    def test_a_null_in_a_column_that_may_hold_one_is_no_finding(self, tmp_path, fmt):
        path = _land(tmp_path, fmt, "SELECT 1 AS id, 'ada' AS name UNION ALL SELECT 2, NULL")
        assert _issues(tmp_path, _spec(path, ID, {**NAME, "required": False})) == []

    def test_an_empty_text_is_no_null(self, tmp_path, fmt):
        path = _land(tmp_path, fmt, "SELECT 1 AS id, 'ada' AS name UNION ALL SELECT 2, ''")
        assert _issues(tmp_path, _spec(path, ID, NAME)) == []

    def test_the_name_is_matched_without_regard_to_case_and_quoted(self, tmp_path, fmt):
        select = "SELECT 1 AS id, 'ada' AS \"Full Name\" UNION ALL SELECT 2, NULL"
        path = _land(tmp_path, fmt, select)
        (issue,) = _issues(tmp_path, _spec(path, ID, {**NAME, "name": "full name"}))
        assert "holds 1 null" in issue.message


def test_a_csv_value_that_does_not_fit_the_guessed_type_is_still_a_value(tmp_path):
    """DuckDB guesses the type from the first rows; a later text must not end the check."""
    path = tmp_path / "loans.csv"
    rows = "".join(f"{i},n{i}\n" for i in range(30_000))
    path.write_text("id,name\n" + rows + "late,\n", encoding="utf-8")
    (issue,) = _issues(tmp_path, _spec(path, {**ID, "type": "string"}, NAME))
    assert issue.message == "Required field 'name' holds 1 null value in 30001 rows"


@pytest.mark.parametrize("quoted", ["", '""'], ids=["bare", "quoted"])
def test_an_empty_number_in_a_csv_is_a_null(tmp_path, quoted):
    """``csv.writer`` with ``QUOTE_ALL`` writes ``None`` as a quoted empty value."""
    path = tmp_path / "loans.csv"
    path.write_text(f'"id","name"\n"1","ada"\n{quoted},"lin"\n"3",""\n', encoding="utf-8")
    (issue,) = _issues(tmp_path, _spec(path, ID, NAME))
    assert issue.message == "Required field 'id' holds 1 null value in 3 rows"


def test_a_json_value_that_does_not_fit_the_guessed_type_is_still_a_value(tmp_path):
    path = tmp_path / "loans.jsonl"
    rows = '{"id":1,"name":"ada"}\n' * 30_000
    path.write_text(rows + '{"id":"late","name":null}\n', encoding="utf-8")
    (issue,) = _issues(tmp_path, _spec(path, {**ID, "type": "string"}, NAME))
    assert issue.message == "Required field 'name' holds 1 null value in 30001 rows"


def test_a_csv_without_a_header_is_still_read(tmp_path):
    """The two reads disagree about the first row, so the column is judged by its mode."""
    path = tmp_path / "loans.csv"
    path.write_text('1,""\n2,3\n', encoding="utf-8")
    (issue,) = _issues(tmp_path, _spec(path, {**ID, "name": "column0"}))
    assert issue.severity == "warning"


def test_a_count_over_other_rows_than_the_schema_was_read_from_is_left_out():
    from fluid_build.providers.validation_provider import FieldSchema

    provider, con = LocalValidationProvider({}), duckdb.connect()
    con.execute("CREATE TABLE loans AS SELECT 1 AS id UNION ALL SELECT NULL")
    asked = (con, "loans", [FieldSchema(name="id", type="INTEGER")], _spec(Path("x.csv"), ID))
    assert provider._required_nulls(*asked, 2) == {"id": 1}
    assert provider._required_nulls(*asked, 3) == {}


def test_a_cached_schema_does_not_answer_for_another_required_column(tmp_path, monkeypatch, capsys):
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    _land(tmp_path, "parquet", "SELECT 1 AS id, CAST(NULL AS VARCHAR) AS name")

    def run(*columns: Dict[str, Any]) -> int:
        contract = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.loans_v1",
            "name": "Loans",
            "metadata": {"layer": "Gold", "owner": {"team": "desk", "email": "d@example.com"}},
            "exposes": [
                {
                    "exposeId": "loans",
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "parquet",
                        "location": {"path": "loans.parquet"},
                    },
                    "contract": {"schema": list(columns)},
                }
            ],
        }
        (tmp_path / "c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
        return main(["test", "c.fluid.yaml", "--env", "dev", "--cache"])

    assert run(ID, {**NAME, "required": False}) == 0
    assert run(ID, NAME) == 1
    assert "holds 1 null value" in " ".join(capsys.readouterr().out.replace("│", " ").split())


def test_a_schema_without_counts_is_judged_by_its_mode(tmp_path):
    path = _land(tmp_path, "parquet", "SELECT 1 AS id, 'ada' AS name")
    spec = _spec(path, ID)
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})
    schema = provider.get_resource_schema(spec)
    schema.metadata.pop("required_nulls")
    (issue,) = [
        i for i in provider.validate_resource(spec, schema).issues if i.category == "mode_mismatch"
    ]
    assert issue.severity == "warning"


@pytest.mark.parametrize("name, code", [("'ada'", 0), ("NULL", 1)], ids=["filled", "null"])
def test_fluid_test_after_fluid_apply(tmp_path, monkeypatch, capsys, name, code):
    import yaml

    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans_v1",
        "name": "Loans",
        "metadata": {
            "layer": "Gold",
            "productType": "ADP",
            "owner": {"team": "library", "email": "library@example.com"},
        },
        "builds": [
            {
                "id": "make_loans",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": f"SELECT 1 AS id, CAST({name} AS VARCHAR) AS name"},
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/loans.parquet"},
                },
                "contract": {"schema": [ID, NAME]},
            }
        ],
    }
    (tmp_path / "c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    assert main(["apply", "c.fluid.yaml", "--env", "dev", "--yes"]) == 0
    capsys.readouterr()
    assert main(["test", "c.fluid.yaml", "--env", "dev"]) == code
    shown = " ".join(capsys.readouterr().out.replace("│", " ").split())
    assert "incorrect mode" not in shown
    assert ("holds 1 null value" in shown) is bool(code)
