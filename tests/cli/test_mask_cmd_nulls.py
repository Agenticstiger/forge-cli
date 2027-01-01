# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid mask`` passes a NULL through as NULL in a scaled, shifted or permuted column."""

from __future__ import annotations

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.distortion import _keys  # noqa: E402
from tests.distortion import _world  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(_keys.DEFAULT_SECRET_ENV, _world.SECRET)


def _contract(rules):
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./out/loans.parquet"},
                },
                "policy": {"privacy": {"masking": rules}},
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "INT"},
                        {"name": "fee", "type": "DECIMAL(10,2)"},
                        {"name": "borrowed_on", "type": "DATE"},
                        {"name": "shelf", "type": "enum('fiction','garden','travel')"},
                    ]
                },
            }
        ],
    }


ROWS = """
    (1, 10.00::DECIMAL(10,2), DATE '2024-01-05', 'fiction'),
    (2, 20.00::DECIMAL(10,2), DATE '2024-01-06', 'garden'),
    (3, NULL, NULL, NULL),
    (4, 40.00::DECIMAL(10,2), DATE '2024-01-08', 'travel')
"""


@pytest.mark.parametrize(
    "rule,column",
    [
        ({"column": "fee", "strategy": "scale"}, "fee"),
        ({"column": "borrowed_on", "strategy": "shift"}, "borrowed_on"),
        ({"column": "shelf", "strategy": "permute"}, "shelf"),
    ],
)
def test_a_null_stays_null(tmp_path, monkeypatch, rule, column):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract([rule])), "utf-8")
    (tmp_path / "records").mkdir()
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE loans AS SELECT * FROM (VALUES "
        + ROWS
        + ") t(loan_id, fee, borrowed_on, shelf)"
    )
    con.execute(
        f"COPY loans TO '{(tmp_path / 'records' / 'loans.parquet').as_posix()}' (FORMAT parquet)"
    )
    con.close()
    rc = main(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked"])
    assert rc == 0
    con = duckdb.connect()
    try:
        rows = con.execute(
            f"SELECT loan_id, {column} FROM read_parquet('{(tmp_path / 'masked' / 'loans.parquet').as_posix()}') "
            "ORDER BY loan_id"
        ).fetchall()
    finally:
        con.close()
    assert rows[2][1] is None
    assert all(r[1] is not None for i, r in enumerate(rows) if i != 2)


def test_a_json_field_that_is_null_at_first_keeps_its_later_values(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rules = [{"column": "fee", "strategy": "scale"}]
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract(rules)), "utf-8")
    (tmp_path / "records").mkdir()
    early = "".join(
        f'{{"loan_id": {n}, "fee": 1.50, "borrowed_on": null, "shelf": "fiction"}}\n'
        for n in range(20_480)
    )
    late = '{"loan_id": 90001, "fee": 2.50, "borrowed_on": "2026-01-31", "shelf": "garden"}\n'
    (tmp_path / "records" / "loans.jsonl").write_text(early + late, "utf-8")
    assert main(["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked"]) == 0
    masked = f"read_parquet('{(tmp_path / 'masked' / 'loans.parquet').as_posix()}')"
    con = duckdb.connect()
    sent = con.execute(
        f"SELECT loan_id, borrowed_on FROM {masked} WHERE borrowed_on IS NOT NULL"
    ).fetchall()
    con.close()
    assert [(row[0], str(row[1]).strip('"')) for row in sent] == [(90001, "2026-01-31")]
