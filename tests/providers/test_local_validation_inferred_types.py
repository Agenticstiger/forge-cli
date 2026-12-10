# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A CSV, TSV or JSON file stores no column types, so DuckDB reads a decimal back as DOUBLE
(or BIGINT for whole numbers). ``fluid test`` accepts that for a declared ``decimal(p,s)`` and
says what it cannot check; a typed file (parquet) states its decimal and is compared exactly."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402

pytestmark = pytest.mark.unit


def _spec(file_name: str, *columns: tuple) -> dict:
    return {
        "exposeId": "books",
        "binding": {"platform": "local", "location": {"path": file_name}},
        "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
    }


def _write(tmp_path: Path, name: str) -> None:
    """Three books with a price, a copy count and a title, in the file kind ``name`` names."""
    path = tmp_path / name
    rows = [("b1", "10.50", 3, "Tide"), ("b2", "3.33", 1, "Moss"), ("b3", "0.10", 2, "Fern")]
    if name.endswith((".csv", ".tsv")):
        sep = "\t" if name.endswith(".tsv") else ","
        header = sep.join(["book_id", "price", "copies", "title"])
        body = "\n".join(sep.join(map(str, row)) for row in rows)
        path.write_text(f"{header}\n{body}\n", encoding="utf-8")
    elif name.endswith((".json", ".jsonl", ".ndjson")):
        path.write_text(
            "\n".join(
                json.dumps({"book_id": b, "price": float(p), "copies": c, "title": t})
                for b, p, c, t in rows
            )
            + "\n",
            encoding="utf-8",
        )
    elif name.endswith(".parquet"):
        con = duckdb.connect()
        con.execute(
            "COPY (SELECT 'b1' AS book_id, CAST(10.50 AS DECIMAL(12,2)) AS price, "
            "3 AS copies, 'Tide' AS title, CAST(2.5 AS DOUBLE) AS weight) "
            f"TO '{path}' (FORMAT PARQUET)"
        )
        con.close()
    else:
        raise AssertionError(name)


def _type_issues(tmp_path: Path, file_name: str, *columns: tuple) -> List[Any]:
    _write(tmp_path, file_name)
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})
    spec = _spec(file_name, *columns)
    result = provider.validate_resource(spec, provider.get_resource_schema(spec))
    return [i for i in result.issues if i.category == "type_mismatch"]


def _severities(issues: List[Any]) -> List[str]:
    return [i.severity for i in issues]


@pytest.mark.parametrize(
    "file_name, kind",
    [
        ("books.csv", "csv"),
        ("books.tsv", "tsv"),
        ("books.json", "json"),
        ("books.jsonl", "json"),
        ("books.ndjson", "json"),
    ],
)
def test_a_declared_decimal_is_accepted_over_a_file_that_stores_no_types(
    tmp_path: Path, file_name: str, kind: str
):
    issues = _type_issues(tmp_path, file_name, ("price", "decimal(12,2)"))
    assert _severities(issues) == ["info"]
    assert f"{kind} file has no decimal type" in issues[0].message
    assert issues[0].actual == "DOUBLE"


def test_whole_numbers_read_as_integers_still_satisfy_a_declared_decimal(tmp_path: Path):
    issues = _type_issues(tmp_path, "books.csv", ("copies", "decimal(12,2)"))
    assert _severities(issues) == ["info"] and issues[0].actual == "BIGINT"


def test_a_declared_decimal_without_precision_passes_over_a_csv_with_no_note(tmp_path: Path):
    assert _type_issues(tmp_path, "books.csv", ("price", "decimal"), ("copies", "numeric")) == []


def test_text_in_a_csv_is_not_a_decimal(tmp_path: Path):
    issues = _type_issues(tmp_path, "books.csv", ("title", "decimal(12,2)"))
    assert _severities(issues) == ["error"]
    assert issues[0].actual == "VARCHAR"


def test_a_typed_file_is_compared_by_its_decimal(tmp_path: Path):
    assert _type_issues(tmp_path, "books.parquet", ("price", "decimal(12,2)")) == []
    assert _severities(_type_issues(tmp_path, "books.parquet", ("price", "decimal(18,3)"))) == [
        "error"
    ]
    assert _type_issues(tmp_path, "books.parquet", ("price", "decimal")) == []


@pytest.mark.parametrize("column, reported", [("weight", "DOUBLE"), ("copies", "INTEGER")])
def test_a_typed_float_or_integer_is_not_a_declared_decimal(
    tmp_path: Path, column: str, reported: str
):
    issues = _type_issues(tmp_path, "books.parquet", (column, "decimal(12,2)"))
    assert _severities(issues) == ["error"] and issues[0].actual == reported


def test_a_csv_column_declared_as_its_own_type_has_no_issue(tmp_path: Path):
    assert (
        _type_issues(
            tmp_path,
            "books.csv",
            ("book_id", "string"),
            ("copies", "integer"),
            ("price", "double"),
            ("title", "string"),
        )
        == []
    )


def test_a_path_that_cannot_be_resolved_leaves_the_types_compared_as_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A schema served from the cache is judged without reading the file; an unset
    ``{{ env.X }}`` in the path then must not stop the comparison."""
    from fluid_build.providers.validation_provider import (
        FieldSchema,
        ResourceSchema,
        ResourceType,
    )

    monkeypatch.delenv("LIBRARY_DATA_DIR", raising=False)
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})
    spec = _spec("{{ env.LIBRARY_DATA_DIR }}/books.csv", ("price", "decimal(12,2)"))
    cached = ResourceSchema(
        ResourceType.TABLE, "books.csv", [FieldSchema("price", "DOUBLE")], row_count=3
    )
    result = provider.validate_resource(spec, cached)
    assert [i.severity for i in result.issues if i.category == "type_mismatch"] == ["error"]
