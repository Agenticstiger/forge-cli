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


def _cached(metadata: dict):
    """A schema as the validation cache hands it back: the columns and the metadata read with them."""
    from fluid_build.providers.validation_provider import (
        FieldSchema,
        ResourceSchema,
        ResourceType,
    )

    return ResourceSchema(
        ResourceType.TABLE,
        "books.csv",
        [FieldSchema("price", "DOUBLE")],
        row_count=3,
        metadata=metadata,
    )


def test_a_cached_schema_keeps_the_kind_of_file_it_was_read_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The cache stores a schema's metadata, so the kind of file is known without resolving the
    path again; an unset ``{{ env.X }}`` in the path does not stop the comparison."""
    monkeypatch.delenv("LIBRARY_DATA_DIR", raising=False)
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})
    spec = _spec("{{ env.LIBRARY_DATA_DIR }}/books.csv", ("price", "decimal(12,2)"))
    result = provider.validate_resource(
        spec, _cached({"format": "csv", "read_function": "read_csv_auto"})
    )
    assert [i.severity for i in result.issues if i.category == "type_mismatch"] == ["info"]


def test_a_schema_that_states_no_format_is_compared_as_typed(tmp_path: Path):
    """A DuckDB table, or a schema with no metadata, is typed: a DOUBLE is not a decimal."""
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})
    spec = _spec("books.duckdb", ("price", "decimal(12,2)"))
    result = provider.validate_resource(spec, _cached({}))
    assert [i.severity for i in result.issues if i.category == "type_mismatch"] == ["error"]


@pytest.mark.parametrize(
    "metadata",
    [
        {"format": ["csv"]},
        {"format": {"csv": 1}},
        {"format": 5},
        {"format": None},
        {"format": ""},
        None,
    ],
    ids=["list", "mapping", "number", "null", "empty", "no metadata"],
)
def test_a_cached_schema_with_an_odd_format_is_compared_as_typed_not_crashed_on(
    tmp_path: Path, metadata
):
    """A cache entry is read back from a file: whatever its ``format`` holds, the comparison
    reads it as a file that states its types."""
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})
    spec = _spec("books.csv", ("price", "decimal(12,2)"))
    schema = _cached({})
    schema.metadata = metadata
    result = provider.validate_resource(spec, schema)
    assert [i.severity for i in result.issues if i.category == "type_mismatch"] == ["error"]


def _returns(tmp_path: Path, *late: str) -> LocalValidationProvider:
    """A JSON output with as many records as DuckDB samples, ``fee`` null in each of them, and
    then one record for each of ``late``."""
    early = "".join(f'{{"book_id": "b{n}", "fee": null}}\n' for n in range(20_480))
    last = "".join(f'{{"book_id": "late{n}", "fee": {fee}}}\n' for n, fee in enumerate(late))
    (tmp_path / "returns.json").write_text(early + last, encoding="utf-8")
    return LocalValidationProvider({"base_dir": str(tmp_path)})


@pytest.mark.parametrize("declared", ["string", "json", "date", "decimal(12,2)", "array<string>"])
@pytest.mark.parametrize("kind", ["json", "parquet"])
def test_a_column_without_any_value_fits_every_declared_type(
    tmp_path: Path, declared: str, kind: str
):
    """DuckDB 2.0's own type for it, ``"NULL"``, was held against the declared one."""
    provider = _returns(tmp_path)
    if kind == "parquet":
        con = duckdb.connect()
        source, target = tmp_path / "returns.json", tmp_path / "returns.parquet"
        con.execute(f"COPY (SELECT * FROM read_json_auto('{source}')) TO '{target}'")
        con.close()
    spec = _spec(f"returns.{kind}", ("book_id", "string"), ("fee", declared))
    schema = provider.get_resource_schema(spec)
    if schema.fields[1].type != '"NULL"':
        pytest.skip("DuckDB 1.5 gives such a field the type JSON")
    result = provider.validate_resource(spec, schema)
    assert [i for i in result.issues if i.category == "type_mismatch"] == []


def test_a_rule_sees_the_later_values_of_a_json_field_that_is_null_at_first(tmp_path: Path):
    """Read as null, a fee below nought passed the rule."""
    provider = _returns(tmp_path, "3.75", "-1.5")
    spec = _spec("returns.json", ("book_id", "string"), ("fee", "double"))
    rule = {"id": "fee-from-nought", "type": "expression", "expression": "fee >= 0"}
    (judged,) = provider.run_quality_results(spec, [rule])
    assert not judged.passed
