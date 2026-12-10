# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``judge_rules`` with ``table_of`` (an expose is the table the caller names) and
``skip_on_error`` (an engine that fails one rule's query does not stop the others)."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.data_rules import _judge as judge

LOCAL = {"platform": "local", "format": "parquet"}


def garden() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden",
        "name": "garden",
        "exposes": [
            {
                "exposeId": "beds",
                "binding": LOCAL,
                "contract": {
                    "schema": [
                        {"name": "bed_id", "type": "string"},
                        {"name": "height_cm", "type": "integer"},
                    ]
                },
            },
            {
                "exposeId": "plots",
                "binding": LOCAL,
                "contract": {
                    "schema": [
                        {"name": "plot_id", "type": "string"},
                        {"name": "bed_id", "type": "string"},
                    ],
                    "invariants": [
                        {"id": "bed_is_tall", "check": "bed.height_cm > 10", "severity": "warning"},
                        {"id": "plot_named", "check": "plot_id IS NOT NULL"},
                    ],
                },
                "semantics": {
                    "relationships": [
                        {
                            "name": "bed",
                            "to": "beds",
                            "fromColumns": ["bed_id"],
                            "toColumns": ["bed_id"],
                            "cardinality": "many_to_one",
                        }
                    ]
                },
            },
        ],
    }


@pytest.fixture()
def db() -> Any:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE beds_raw AS SELECT * FROM (VALUES ('b1', 20), ('b2', 5)) t(bed_id, h)"
    )
    con.execute("CREATE VIEW garden_beds AS SELECT bed_id, h AS height_cm FROM beds_raw")
    con.execute(
        "CREATE TABLE plots AS SELECT * FROM "
        "(VALUES ('p1', 'b1'), ('p2', 'b2'), ('p3', 'b2')) t(plot_id, bed_id)"
    )
    return con


def test_an_expose_is_the_table_the_caller_names(db: Any) -> None:
    out = judge.judge_rules(
        db,
        garden(),
        dialect="duckdb",
        table_of={"beds": '"garden_beds"', "plots": '"plots"'},
    )
    assert out["bed_is_tall"] == {"covered": 3, "violating": 2, "holds": False}
    assert out["plot_named"] == {"covered": 3, "violating": 0, "holds": True}


def test_without_table_of_each_expose_is_the_table_its_id_names(db: Any) -> None:
    with pytest.raises(Exception):
        judge.judge_rules(db, garden(), dialect="duckdb")  # no table named beds


def test_a_rule_reading_an_unlisted_expose_is_skipped_and_runs_no_query(db: Any) -> None:
    seen: List[str] = []

    class Spy:
        def cursor(self) -> Any:
            return self

        def execute(self, sql: str) -> Any:
            seen.append(sql)
            return db.execute(sql)

        def fetchall(self) -> Any:
            return db.fetchall()

        def close(self) -> None:
            pass

    out = judge.judge_rules(Spy(), garden(), dialect="duckdb", table_of={"plots": '"plots"'})
    assert out["bed_is_tall"]["skipped"] == judge.NO_TABLE
    assert out["plot_named"]["holds"] is True
    assert len(seen) == 1 and '"plots"' in seen[0]


def test_an_engine_error_stops_the_run_unless_asked_to_skip(db: Any) -> None:
    table_of = {"beds": '"missing_table"', "plots": '"plots"'}
    with pytest.raises(Exception):
        judge.judge_rules(db, garden(), dialect="duckdb", table_of=table_of)
    out = judge.judge_rules(db, garden(), dialect="duckdb", table_of=table_of, skip_on_error=True)
    assert out["bed_is_tall"] == {
        "covered": None,
        "violating": None,
        "holds": None,
        "skipped": judge.ENGINE_ERROR,
        "error": "CatalogException",
    }
    assert out["plot_named"]["holds"] is True  # the next rule still ran


def test_the_skipped_entry_never_carries_the_engines_text(db: Any) -> None:
    out = judge.judge_rules(
        db,
        garden(),
        dialect="duckdb",
        table_of={"beds": '"no_such_table_tulip_0042"', "plots": '"plots"'},
        skip_on_error=True,
    )
    assert "tulip" not in repr(out)


def test_a_rule_with_no_exact_sql_is_skipped_only_when_asked(db: Any) -> None:
    contract = garden()
    contract["exposes"][1]["contract"]["invariants"].append(
        {"id": "bad_band", "check": "plot_id IS NOT NULL", "mustBeBetween": [1]}
    )
    table_of = {"beds": '"garden_beds"', "plots": '"plots"'}
    with pytest.raises(ValueError):
        judge.judge_rules(db, contract, dialect="duckdb", table_of=table_of)
    out = judge.judge_rules(db, contract, dialect="duckdb", table_of=table_of, skip_on_error=True)
    assert out["bad_band"]["skipped"] == judge.UNSUPPORTED
    assert out["plot_named"]["holds"] is True
