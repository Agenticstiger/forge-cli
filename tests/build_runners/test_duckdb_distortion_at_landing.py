# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The DuckDB runner lands ``scale``, ``shift`` and ``permute`` columns distorted, with
their types kept, or refuses before it lands anything."""

from __future__ import annotations

import datetime as dt
import json
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402
from fluid_build.distortion import _keys  # noqa: E402

pytestmark = pytest.mark.unit

PRODUCT = "library.loans"
BUILD = "ingest"
SECRET = "library-distortion-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret
LOANS = [
    (1, dt.date(2024, 1, 5), dt.date(2024, 1, 19), Decimal("0.50"), "fiction", 7),
    (2, dt.date(2024, 2, 1), dt.date(2024, 2, 20), Decimal("1.25"), "garden", 3),
    (3, dt.date(2024, 2, 9), dt.date(2024, 2, 14), None, "travel", None),
]


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(_keys.DEFAULT_SECRET_ENV, SECRET)


def _source(tmp_path: Path) -> Path:
    path = tmp_path / "loans.parquet"
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE loans (loan_id INTEGER, borrowed_on DATE, due_on DATE, "
        "fee DECIMAL(10,2), shelf VARCHAR, renewals BIGINT)"
    )
    for row in LOANS:
        con.execute("INSERT INTO loans VALUES (?, ?, ?, ?, ?, ?)", list(row))
    con.execute(f"COPY loans TO '{path}' (FORMAT parquet)")
    con.close()
    return path


def _contract(tmp_path: Path, rules: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    schema = [
        {"name": "loan_id", "type": "INTEGER"},
        {"name": "borrowed_on", "type": "DATE"},
        {"name": "due_on", "type": "DATE"},
        {"name": "fee", "type": "DECIMAL(10,2)"},
        {
            "name": "shelf",
            "type": "VARCHAR",
            "validationRules": [{"type": "enum", "constraint": "fiction,garden,travel"}],
        },
        {"name": "renewals", "type": "BIGINT"},
    ]
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "./out/loans.parquet"},
        },
        "policy": {"privacy": {"masking": rules}},
        "contract": {
            "schema": schema,
            "invariants": [{"id": "due_after_borrowed", "check": "due_on >= borrowed_on"}],
        },
    }
    expose.update(extra)
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": "full_refresh",
                        "connection": {"uri": str(_source(tmp_path))},
                        "reader": {"format": "parquet"},
                        "streams": ["loans"],
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": ["loans"],
            }
        ],
        "exposes": [expose],
    }


def _run(tmp_path: Path, contract: Dict[str, Any]):
    runs = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs"
    before = set(runs.glob("*.json")) if runs.is_dir() else set()
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    (written,) = set(runs.glob("*.json")) - before
    return rc, json.loads(written.read_text(encoding="utf-8")), written


RULES = [
    {"column": "fee", "strategy": "scale"},
    {"column": "borrowed_on", "strategy": "shift"},
    {"column": "due_on", "strategy": "shift"},
    {"column": "shelf", "strategy": "permute"},
    {"column": "renewals", "strategy": "scale"},
]


def _landed(tmp_path: Path):
    con = duckdb.connect()
    path = tmp_path / "out" / "loans.parquet"
    rows = con.execute(f"SELECT * FROM read_parquet('{path}') ORDER BY loan_id").fetchall()
    types = [r[1] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()]
    con.close()
    return rows, types


def test_columns_land_distorted_with_their_types_kept(tmp_path):
    rc, record, _ = _run(tmp_path, _contract(tmp_path, RULES))
    assert rc == 0, record
    rows, types = _landed(tmp_path)
    assert types == ["INTEGER", "DATE", "DATE", "DECIMAL(10,2)", "VARCHAR", "BIGINT"]
    assert [r[3] for r in rows] != [r[3] for r in LOANS]
    assert rows[2][3] is None and rows[2][5] is None
    assert all(r[2] >= r[1] for r in rows)
    assert {r[4] for r in rows} <= {"fiction", "garden", "travel"}
    assert record["facets"]["masking"]["columns"]["fee"] == {
        "strategy": "scale",
        "family": "loans.fee",
    }
    assert record["facets"]["masking"]["columns"]["shelf"]["strategy"] == "permute"


def test_no_parameter_or_secret_is_in_the_file_or_the_record(tmp_path):
    from fluid_build.distortion import _draws

    rc, record, written = _run(tmp_path, _contract(tmp_path, RULES))
    key = _keys.read_key(_keys.SecretSource())
    from fluid_build.distortion._families import Request, resolve

    doc = _contract(tmp_path, RULES)
    fam = resolve(
        doc,
        [Request("loans", "fee", "scale"), Request("loans", "borrowed_on", "shift")],
    )
    factor = str(_draws.scale_factor(key, fam[("loans", "fee")].key))
    days = str(_draws.shift_days(key, fam[("loans", "borrowed_on")].key))
    haystacks = [written.read_bytes(), json.dumps(record).encode()]
    for text in (factor, SECRET):
        for blob in haystacks:
            assert text.encode() not in blob
    assert f'"{days}"' not in json.dumps(record)


def test_a_missing_secret_refuses_before_anything_lands(tmp_path, monkeypatch):
    monkeypatch.delenv(_keys.DEFAULT_SECRET_ENV)
    rc, record, _ = _run(tmp_path, _contract(tmp_path, RULES))
    assert rc != 0
    assert not (tmp_path / "out" / "loans.parquet").exists()
    assert _keys.DEFAULT_SECRET_ENV in json.dumps(record)


def test_a_type_the_strategy_cannot_take_refuses(tmp_path):
    rules = [{"column": "shelf", "strategy": "scale"}]
    rc, record, _ = _run(tmp_path, _contract(tmp_path, rules))
    assert rc != 0
    assert "shelf" in json.dumps(record)
    assert not (tmp_path / "out" / "loans.parquet").exists()


def test_a_summary_over_a_distorted_column_is_refused_naming_fluid_mask(tmp_path):
    contract = _contract(tmp_path, [{"column": "fee", "strategy": "scale"}])
    contract["exposes"].append(
        {
            "exposeId": "reader",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "./out/reader.parquet"},
            },
            "contract": {
                "schema": [
                    {"name": "reader_id", "type": "INT"},
                    {"name": "fees", "type": "DECIMAL(10,2)"},
                ],
                "invariants": [
                    {
                        "id": "fees_from_loans",
                        "derive": "fees",
                        "aggregate": {
                            "function": "sum",
                            "column": "fee",
                            "from": "loans",
                            "via": "reader",
                        },
                    }
                ],
            },
        }
    )
    loans = contract["exposes"][0]
    loans["contract"]["schema"].append({"name": "reader_id", "type": "INT"})
    loans["semantics"] = {
        "relationships": [
            {
                "name": "reader",
                "to": "reader",
                "fromColumns": ["reader_id"],
                "toColumns": ["reader_id"],
                "cardinality": "many_to_one",
            }
        ]
    }
    rc, record, _ = _run(tmp_path, contract)
    assert rc != 0
    assert "fluid mask" in json.dumps(record)
    assert not (tmp_path / "out" / "loans.parquet").exists()


def test_string_and_distortion_rules_land_together(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_PII_HASH_SECRET", "landing-test-salt-0123456789")
    rules = [{"column": "shelf", "strategy": "hash"}, {"column": "fee", "strategy": "scale"}]
    contract = _contract(tmp_path, rules)
    rc, record, _ = _run(tmp_path, contract)
    assert rc == 0, record
    rows, types = _landed(tmp_path)
    assert types[3] == "DECIMAL(10,2)" and len(rows[0][4]) == 64


def _two_streams(tmp_path: Path, second_fee_type: str) -> Dict[str, Any]:
    paths = []
    for index, fee_type in enumerate(("DECIMAL(10,2)", second_fee_type)):
        path = tmp_path / f"loans_{index}.parquet"
        con = duckdb.connect()
        con.execute(f"CREATE TABLE loans (loan_id INTEGER, fee {fee_type})")
        con.execute("INSERT INTO loans VALUES (1, 2)")
        con.execute(f"COPY loans TO '{path}' (FORMAT parquet)")
        con.close()
        paths.append(str(path))
    contract = _contract(tmp_path, [{"column": "fee", "strategy": "scale"}])
    contract["exposes"][0]["contract"]["invariants"] = []
    source = contract["builds"][0]["properties"]["source"]
    source["connection"] = {}
    source["streams"] = paths
    contract["exposes"][0]["binding"]["location"] = {}
    return contract


def test_a_wrong_type_in_a_later_stream_refuses_before_any_stream_lands(tmp_path):
    contract = _two_streams(tmp_path, "VARCHAR")
    rc, record, _ = _run(tmp_path, contract)
    assert rc != 0
    assert "fee" in json.dumps(record)
    assert not list(tmp_path.rglob("*.parquet.tmp*"))
    sources = {"loans.parquet", "loans_0.parquet", "loans_1.parquet"}
    assert {p.name for p in tmp_path.rglob("*.parquet")} <= sources


def test_two_well_typed_streams_land(tmp_path):
    contract = _two_streams(tmp_path, "DECIMAL(10,2)")
    rc, record, _ = _run(tmp_path, contract)
    assert rc == 0, record


def test_a_permuted_column_never_lands_as_it_was(tmp_path):
    # The fixture product drew the identity for ``shelf`` before a draw was refused as one.
    rc, record, _ = _run(tmp_path, _contract(tmp_path, RULES))
    assert rc == 0, record
    rows, _ = _landed(tmp_path)
    assert [r[4] for r in rows] != [r[4] for r in LOANS]


def test_a_permute_column_with_a_single_level_refuses_and_records_nothing_applied(tmp_path):
    contract = _contract(tmp_path, [{"column": "shelf", "strategy": "permute"}])
    schema = contract["exposes"][0]["contract"]["schema"]
    schema[4]["validationRules"] = [{"type": "enum", "constraint": "fiction"}]
    rc, record, _ = _run(tmp_path, contract)
    assert rc != 0
    assert not (tmp_path / "out" / "loans.parquet").exists()
    assert "applied" not in json.dumps(record.get("facets", {}).get("masking", {}))


def test_a_refused_landing_records_no_masking_section(tmp_path):
    contract = _contract(tmp_path, RULES)
    source = Path(contract["builds"][0]["properties"]["source"]["connection"]["uri"])
    folder = tmp_path / "src"
    folder.mkdir()
    shutil.copy(source, folder / "loans.parquet")
    con = duckdb.connect()
    con.execute(
        f"COPY (SELECT * REPLACE ('poetry-OUTSIDE' AS shelf) FROM '{source}') "
        f"TO '{folder / 'loans2.parquet'}' (FORMAT parquet)"
    )
    con.close()
    properties = contract["builds"][0]["properties"]["source"]
    properties["connection"]["uri"] = str(folder)
    properties["streams"] = ["loans", "loans2"]

    rc, record, written = _run(tmp_path, contract)

    assert rc != 0
    assert record["state"] == "failed"
    assert "masking" not in record.get("facets", {})
    assert "OUTSIDE" not in written.read_text(encoding="utf-8")


@pytest.mark.parametrize("bad_id", [7, None, ["a"]], ids=["int", "null", "list"])
def test_a_contract_id_that_is_not_a_string_is_a_named_refusal_not_a_traceback(
    tmp_path, caplog, bad_id
):
    contract = _contract(tmp_path, [dict(r) for r in RULES])
    contract["id"] = bad_id
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    assert rc == 1
    assert "product `id`" in caplog.text
    assert not list((tmp_path / ".fluid").rglob("*.json"))
