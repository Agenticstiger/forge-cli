# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A landing that distorts keeps the contract's rules or refuses before it writes, loses no
row, shows no engine message that could hold a value, and reads only what its expose needs."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402
from fluid_build.distortion import _keys  # noqa: E402

pytestmark = pytest.mark.unit

PRODUCT = "library.loans"
BUILD = "ingest"
SECRET = "library-distortion-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(_keys.DEFAULT_SECRET_ENV, SECRET)


def _table(tmp_path: Path, ddl: str, rows: Sequence[Sequence[Any]], name: str = "loans") -> Path:
    path = tmp_path / f"{name}.parquet"
    con = duckdb.connect()
    con.execute(f"CREATE TABLE {name} ({ddl})")
    for row in rows:
        con.execute(f"INSERT INTO {name} VALUES ({', '.join('?' for _ in row)})", list(row))
    con.execute(f"COPY {name} TO '{path}' (FORMAT parquet)")
    con.close()
    return path


def _expose(
    expose_id: str,
    schema: List[Dict[str, Any]],
    rules: List[Dict[str, Any]],
    invariants: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"./out/{expose_id}.parquet"},
        },
        "policy": {"privacy": {"masking": rules}},
        "contract": {"schema": schema, "invariants": invariants or []},
    }


def _contract(
    source: Path,
    exposes: List[Dict[str, Any]],
    *,
    stream: str = "loans",
    output: str = "loans",
    quality: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    props: Dict[str, Any] = {
        "source": {
            "kind": "filesystem",
            "mode": "full_refresh",
            "connection": {"uri": str(source)},
            "reader": {"format": "parquet"},
            "streams": [stream],
        },
        "sink": {"format": "parquet"},
    }
    if quality:
        props["quality"] = quality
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
                "properties": props,
                "outputs": [output],
            }
        ],
        "exposes": exposes,
    }


def _run(tmp_path: Path, contract: Dict[str, Any]):
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    runs = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs"
    (written,) = list(runs.glob("*.json"))
    return rc, json.loads(written.read_text(encoding="utf-8"))


def _landed(tmp_path: Path, name: str = "loans") -> List[Any]:
    found = list((tmp_path / "out").rglob(f"{name}.parquet"))
    if not found:
        return []
    con = duckdb.connect()
    try:
        return con.execute(f"SELECT * FROM read_parquet('{found[-1]}') ORDER BY 1").fetchall()
    finally:
        con.close()


def _run_text(record: Dict[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, default=str)


FEE_SCHEMA = [
    {"name": "loan_id", "type": "INTEGER"},
    {"name": "fee", "type": "DECIMAL(10,2)"},
    {"name": "cap", "type": "DECIMAL(10,2)"},
    {"name": "renewals", "type": "BIGINT"},
]
FEE_DDL = "loan_id INTEGER, fee DECIMAL(10,2), cap DECIMAL(10,2), renewals BIGINT"
FEE_ROWS = [
    (1, Decimal("0.50"), Decimal("2.00"), 50),
    (2, Decimal("1.25"), Decimal("2.00"), 125),
    (3, Decimal("2.00"), Decimal("2.00"), 200),
]
SCALE_FEE = [{"column": "fee", "strategy": "scale"}]


class TestRulesAtLanding:
    def test_a_check_that_relates_a_distorted_column_to_an_undistorted_one_refuses(self, tmp_path):
        source = _table(tmp_path, FEE_DDL, FEE_ROWS)
        invariants = [{"id": "fee_within_cap", "check": "fee <= cap"}]
        contract = _contract(source, [_expose("loans", FEE_SCHEMA, SCALE_FEE, invariants)])
        rc, record = _run(tmp_path, contract)
        assert rc != 0
        assert "fee_within_cap" in _run_text(record)
        assert _landed(tmp_path) == []

    def test_an_equality_check_is_recomputed_so_no_ratio_shows_the_factor(self, tmp_path):
        source = _table(tmp_path, FEE_DDL, FEE_ROWS)
        invariants = [{"id": "renewals_follow_fee", "check": "renewals = fee * 100"}]
        contract = _contract(source, [_expose("loans", FEE_SCHEMA, SCALE_FEE, invariants)])
        rc, record = _run(tmp_path, contract)
        assert rc == 0, _run_text(record)
        rows = _landed(tmp_path)
        assert [r[1] for r in rows] != [r[1] for r in FEE_ROWS]
        for loan_id, fee, _cap, renewals in rows:
            assert renewals == fee * 100
        ratios = {Decimal(r[3]) / Decimal(r[1]) for r in rows}
        assert ratios == {Decimal(100)}

    def test_a_literal_bound_that_held_and_would_break_refuses_before_a_file_is_written(
        self, tmp_path
    ):
        source = _table(tmp_path, FEE_DDL, FEE_ROWS)
        invariants = [{"id": "fee_in_the_price_list", "check": "fee BETWEEN 0.50 AND 2.00"}]
        contract = _contract(source, [_expose("loans", FEE_SCHEMA, SCALE_FEE, invariants)])
        rc, record = _run(tmp_path, contract)
        assert rc != 0
        assert "fee_in_the_price_list" in _run_text(record)
        assert _landed(tmp_path) == []

    def test_dates_of_the_expose_move_together_so_an_order_holds_with_one_rule(self, tmp_path):
        source = _table(
            tmp_path,
            "loan_id INTEGER, borrowed_on DATE, due_on DATE",
            [(1, dt.date(2024, 1, 5), dt.date(2024, 1, 19)), (2, dt.date(2024, 2, 1), None)],
        )
        schema = [
            {"name": "loan_id", "type": "INTEGER"},
            {"name": "borrowed_on", "type": "DATE"},
            {"name": "due_on", "type": "DATE"},
        ]
        invariants = [{"id": "due_after_borrowed", "check": "due_on >= borrowed_on"}]
        rules = [{"column": "due_on", "strategy": "shift"}]
        contract = _contract(source, [_expose("loans", schema, rules, invariants)])
        rc, record = _run(tmp_path, contract)
        assert rc == 0, _run_text(record)
        first, second = _landed(tmp_path)
        assert first[1] != dt.date(2024, 1, 5)  # the date with no rule of its own moved too
        assert first[2] >= first[1]
        assert (first[2] - first[1]).days == 14
        assert second[2] is None
        assert "borrowed_on" in _run_text(record)


class TestNoLostRowAndNoEngineText:
    def _gated(self, tmp_path: Path, rows) -> Dict[str, Any]:
        source = _table(tmp_path, "loan_id INTEGER, shelf VARCHAR, renewals BIGINT", rows)
        schema = [
            {"name": "loan_id", "type": "INTEGER"},
            {
                "name": "shelf",
                "type": "VARCHAR",
                "validationRules": [{"type": "enum", "constraint": "fiction,garden,travel"}],
            },
            {"name": "renewals", "type": "BIGINT"},
        ]
        quality = {
            "gates": [{"rule": "not_null", "columns": ["renewals"]}],
            "onError": "route_to_dlq",
        }
        rules = [{"column": "shelf", "strategy": "permute"}]
        return _contract(source, [_expose("loans", schema, rules)], quality=quality)

    def test_a_dlq_row_that_cannot_be_distorted_fails_the_run(self, tmp_path):
        rows = [(1, "fiction", 7), (2, "garden", 3), (3, "unlisted", None)]
        rc, record = _run(tmp_path, self._gated(tmp_path, rows))
        assert rc != 0
        assert record.get("state") != "succeeded"
        assert "unlisted" not in _run_text(record)

    def test_a_dlq_row_that_can_be_distorted_is_kept(self, tmp_path):
        rows = [(1, "fiction", 7), (2, "garden", 3), (3, "travel", None)]
        rc, record = _run(tmp_path, self._gated(tmp_path, rows))
        assert rc == 0, _run_text(record)
        assert list(tmp_path.rglob("*.ndjson")) or list(tmp_path.rglob("*dlq*"))

    def test_a_failed_run_that_wrote_masked_rows_to_the_dlq_records_the_masking(self, tmp_path):
        rows = [(1, "fiction", 7), (2, "garden", 3), (3, "travel", None)]
        contract = self._gated(tmp_path, rows)
        contract["builds"][0]["properties"]["quality"]["onError"] = "fail"
        rc, record = _run(tmp_path, contract)
        assert rc != 0
        assert record.get("state") == "failed"
        assert len(_landed(tmp_path)) == 2
        assert "masking" in (record.get("facets") or {})

    def test_a_float_overflow_names_the_column_and_shows_no_value(self, tmp_path):
        source = _table(tmp_path, "loan_id INTEGER, weight FLOAT", [(1, 3.4e38)])
        schema = [{"name": "loan_id", "type": "INTEGER"}, {"name": "weight", "type": "FLOAT"}]
        rules = [{"column": "weight", "strategy": "scale"}]
        contract = _contract(source, [_expose("loans", schema, rules)])
        # A factor above 1 overflows a FLOAT at its maximum; about half of all secrets draw one.
        for secret in (f"overflow-candidate-{n:02d}-" + "0123456789abcdef" * 2 for n in range(64)):
            import os

            os.environ[_keys.DEFAULT_SECRET_ENV] = secret
            runs = tmp_path / ".fluid"
            if runs.exists():
                import shutil

                shutil.rmtree(runs)
            rc, record = _run(tmp_path, contract)
            text = _run_text(record)
            assert "e+38" not in text and "3.4" not in text.replace("3.4e38", "")
            if rc != 0:
                assert "loans.weight" in text
                break
        else:
            pytest.fail("no secret made the factor overflow a float at its maximum")

    def test_an_integer_overflow_in_a_recomputed_column_shows_no_operand(self, tmp_path):
        source = _table(
            tmp_path,
            "loan_id INTEGER, copies BIGINT, price BIGINT, total BIGINT",
            [(1, 9223372036854775000, 1, 9223372036854775000)],
        )
        schema = [
            {"name": "loan_id", "type": "INTEGER"},
            {"name": "copies", "type": "BIGINT"},
            {"name": "price", "type": "BIGINT"},
            {"name": "total", "type": "BIGINT"},
        ]
        rules = [{"column": "copies", "strategy": "scale"}]
        invariants = [{"id": "total_is_copies", "derive": "total", "expr": "copies * price * 9"}]
        contract = _contract(source, [_expose("loans", schema, rules, invariants)])
        rc, record = _run(tmp_path, contract)
        text = _run_text(record)
        assert rc != 0
        assert "9223372036854775" not in text.replace("9223372036854775000", "")
        assert "Overflow in multiplication" not in text


class TestOnlyWhatTheExposeNeeds:
    def _two(self, tmp_path: Path, other_rules, other_invariants=None):
        source = _table(tmp_path, FEE_DDL, FEE_ROWS)
        loans = _expose("loans", FEE_SCHEMA, [])
        other = _expose(
            "fees",
            [{"name": "fee_id", "type": "INTEGER"}, {"name": "amount", "type": "DECIMAL(10,2)"}],
            other_rules,
            other_invariants,
        )
        return _contract(source, [loans, other])

    def test_another_exposes_unset_secret_does_not_affect_this_landing(self, tmp_path):
        other = "FLUID_DISTORTION_FEES"  # pragma: allowlist secret
        params = {"secretEnv": other}
        rules = [{"column": "amount", "strategy": "scale", "params": params}]
        rc, record = _run(tmp_path, self._two(tmp_path, rules))
        assert rc == 0, _run_text(record)
        assert len(_landed(tmp_path)) == len(FEE_ROWS)

    def test_another_exposes_bad_rule_does_not_affect_this_landing(self, tmp_path):
        rules = [{"column": "amount", "strategy": "hash", "params": {"saltEnv": "lower_case"}}]
        rc, record = _run(tmp_path, self._two(tmp_path, rules))
        assert rc == 0, _run_text(record)

    def test_another_exposes_bad_distortion_rule_does_not_affect_this_landing(self, tmp_path):
        rules = [
            {
                "column": "amount",
                "strategy": "scale",
                "params": {"minPercent": 14, "maxPercent": 15},
            }
        ]
        rc, record = _run(tmp_path, self._two(tmp_path, rules))
        assert rc == 0, _run_text(record)

    def test_an_untouched_landing_records_no_masking_facet(self, tmp_path):
        rules = [{"column": "amount", "strategy": "scale"}]
        rc, record = _run(tmp_path, self._two(tmp_path, rules))
        assert rc == 0, _run_text(record)
        assert "masking" not in (record.get("facets") or {})
        assert [r[1] for r in _landed(tmp_path)] == [r[1] for r in FEE_ROWS]


class TestFamilyNeedsOneLevelSet:
    def test_columns_tied_into_one_permute_family_declare_the_same_levels(self, tmp_path):
        source = _table(tmp_path, "loan_id INTEGER, p VARCHAR, q VARCHAR", [(1, "x", "x")])
        schema = [
            {"name": "loan_id", "type": "INTEGER"},
            {
                "name": "p",
                "type": "VARCHAR",
                "validationRules": [{"type": "enum", "constraint": "x,y,z"}],
            },
            {
                "name": "q",
                "type": "VARCHAR",
                "validationRules": [{"type": "enum", "constraint": "x,y,z,w"}],
            },
        ]
        rules = [{"column": "p", "strategy": "permute"}, {"column": "q", "strategy": "permute"}]
        invariants = [{"id": "p_is_q", "check": "p = q"}]
        contract = _contract(source, [_expose("loans", schema, rules, invariants)])
        rc, record = _run(tmp_path, contract)
        assert rc != 0
        text = _run_text(record)
        assert "loans.p" in text and "loans.q" in text
        assert _landed(tmp_path) == []
