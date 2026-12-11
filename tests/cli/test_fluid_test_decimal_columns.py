# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` exits 0 on correct data whose contract declares decimal columns over CSV
files: DuckDB reads those columns as DOUBLE, a CSV has no decimal type, and the run says so
instead of calling the type wrong."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

SHELVES = "shelf_id,line_count\ns1,2\ns2,1\n"
BOOKS = (
    "book_id,shelf_id,copies,price,qty,total\n"
    "b1,s1,3,10.50,2.00,21.00\n"
    "b2,s1,1,3.33,3.00,9.99\n"
    "b3,s2,2,0.10,0.10,0.01\n"
)

CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.7",
    "kind": "DataProduct",
    "id": "library.shelves",
    "name": "Library shelves",
    "metadata": {"owner": {"team": "library-data"}},
    "exposes": [
        {
            "exposeId": "shelves",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "./data/shelves.csv"},
            },
            "contract": {
                "schema": [
                    {"name": "shelf_id", "type": "string"},
                    {"name": "line_count", "type": "integer"},
                ],
                "invariants": [
                    {
                        "id": "shelf_line_count",
                        "derive": "line_count",
                        "aggregate": {"function": "count", "from": "books", "via": "shelf"},
                    }
                ],
            },
        },
        {
            "exposeId": "books",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "./data/books.csv"},
            },
            "contract": {
                "schema": [
                    {"name": "book_id", "type": "string"},
                    {"name": "shelf_id", "type": "string"},
                    {"name": "copies", "type": "integer"},
                    {"name": "price", "type": "decimal(12,2)"},
                    {"name": "qty", "type": "decimal(12,2)"},
                    {"name": "total", "type": "decimal(12,2)"},
                ],
                "invariants": [
                    {"id": "copies_positive", "check": "copies > 0"},
                    {"id": "total_is_price_times_qty", "check": "ROUND(price * qty, 2) = total"},
                ],
            },
            "semantics": {
                "relationships": [
                    {
                        "name": "shelf",
                        "to": "shelves",
                        "fromColumns": ["shelf_id"],
                        "toColumns": ["shelf_id"],
                        "cardinality": "many_to_one",
                    }
                ]
            },
        },
    ],
}


def _run(tmp_path: Path, *extra: str, contract: Dict[str, Any] = CONTRACT) -> Tuple[int, Any]:
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "shelves.csv").write_text(SHELVES, encoding="utf-8")
    (tmp_path / "data" / "books.csv").write_text(BOOKS, encoding="utf-8")
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    run = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from fluid_build.cli import main; sys.exit(main())",
            "test",
            str(path),
            "--output",
            "json",
            *extra,
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=300,
    )
    return run.returncode, json.loads(run.stdout[run.stdout.index("{") :])


def _type_issues(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [i for i in doc["issues"] if i["category"] == "type_mismatch"]


def test_correct_data_with_decimal_columns_over_csv_files_exits_zero(tmp_path: Path):
    code, doc = _run(tmp_path)
    assert code == 0 and doc["is_valid"] is True
    assert doc["summary"]["errors"] == 0
    assert {c["rule_id"]: c["passed"] for c in doc["checks"]} == {
        "shelf_line_count": True,
        "copies_positive": True,
        "total_is_price_times_qty": True,
    }


def test_each_decimal_column_is_noted_as_read_without_its_precision(tmp_path: Path):
    _, doc = _run(tmp_path)
    notes = _type_issues(doc)
    assert sorted(n["path"] for n in notes) == [
        "fields.price.type",
        "fields.qty.type",
        "fields.total.type",
    ]
    assert {n["severity"] for n in notes} == {"info"}
    assert {(n["expected"], n["actual"]) for n in notes} == {("decimal(12,2)", "DOUBLE")}
    assert all("csv file has no decimal type" in n["message"] for n in notes)


def test_a_column_that_is_not_a_number_still_fails_the_run(tmp_path: Path):
    contract = json.loads(json.dumps(CONTRACT))
    contract["exposes"][1]["contract"]["schema"][0]["type"] = "decimal(12,2)"  # book_id is text
    code, doc = _run(tmp_path, contract=contract)
    assert code == 1 and doc["is_valid"] is False
    errors = [i for i in _type_issues(doc) if i["severity"] == "error"]
    assert [(e["path"], e["actual"]) for e in errors] == [("fields.book_id.type", "VARCHAR")]


def test_the_run_has_no_warning_so_strict_mode_passes_too(tmp_path: Path):
    code, doc = _run(tmp_path, "--strict")
    assert code == 0 and doc["is_valid"] is True
    assert doc["summary"]["warnings"] == 0
    assert [i for i in doc["issues"] if i["severity"] == "warning"] == []
