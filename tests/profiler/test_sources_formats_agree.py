# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One table, written as JSON lines and as Parquet, gives one profile."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.profiler import sources
from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ExposeSource, profile_exposes

duckdb = pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

LOAN = "loan"


def _contract(fine_type: str = "decimal(10,2)") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "exposes": [
            {
                "exposeId": LOAN,
                "kind": "table",
                "contract": {
                    "schema": [
                        {"name": "branch", "type": "string"},
                        {"name": "fine", "type": fine_type},
                        {"name": "renewals", "type": "integer"},
                        {"name": "weight_g", "type": "decimal(8)"},
                        {"name": "borrowed", "type": "date"},
                    ]
                },
            }
        ],
    }


def _rows(count: int = 240) -> List[Dict[str, Any]]:
    return [
        {
            "branch": ["north", "south", "east"][n % 3],
            # amounts with trailing zeros, whole amounts and a few fraction digits
            "fine": Decimal(n % 17) * Decimal("0.25") + Decimal(n % 5),
            "renewals": n % 4,
            "weight_g": Decimal(120 + (n * 7) % 300),
            "borrowed": f"2025-{1 + n % 12:02d}-{1 + n % 28:02d}",
        }
        for n in range(count)
    ]


def _json_lines(path: Path, rows: List[Dict[str, Any]]) -> str:
    """Rows as a tool that writes numbers as numbers writes them: ``12.5``, ``3.0``, ``7``."""
    lines = []
    for row in rows:
        shown = {
            **row,
            "fine": float(row["fine"]),
            "weight_g": float(row["weight_g"]) if row["weight_g"] % 2 else int(row["weight_g"]),
        }
        lines.append(json.dumps(shown))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _parquet(path: Path, rows: List[Dict[str, Any]]) -> str:
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TABLE loan (branch VARCHAR, fine DECIMAL(10,2), renewals INTEGER, "
            "weight_g DECIMAL(8,0), borrowed DATE)"
        )
        con.executemany(
            "INSERT INTO loan VALUES (?, ?, ?, ?, ?)",
            [(r["branch"], r["fine"], r["renewals"], r["weight_g"], r["borrowed"]) for r in rows],
        )
        con.execute(f"COPY loan TO '{path}' (FORMAT PARQUET)")
    finally:
        con.close()
    return str(path)


def _profile(source: str, contract: Dict[str, Any]) -> bytes:
    return profile_exposes(contract, [ExposeSource(LOAN, source)], backend=load_backend()).canonical


def test_the_scales_the_contract_states_reach_the_reader(tmp_path, monkeypatch):
    seen = []
    real = sources.read_columns

    def spy(*args, **kwargs):
        seen.append(kwargs.get("scales"))
        return real(*args, **kwargs)

    monkeypatch.setattr(sources, "read_columns", spy)
    _profile(_json_lines(tmp_path / "loan.jsonl", _rows(30)), _contract())
    assert seen == [{"fine": 2, "renewals": 0, "weight_g": 0}]


def test_the_same_table_as_json_lines_and_as_parquet_gives_byte_identical_profiles(tmp_path):
    rows = _rows()
    as_lines = _profile(_json_lines(tmp_path / "loan.jsonl", rows), _contract())
    as_parquet = _profile(_parquet(tmp_path / "loan.parquet", rows), _contract())
    assert as_lines == as_parquet
    # the profile measured the decimal columns, not left them out
    assert b'"fine"' in as_lines and b'"weight_g"' in as_lines


def test_a_number_past_the_scale_of_its_column_is_refused_at_the_line_that_holds_it(tmp_path):
    rows = _rows()
    path = tmp_path / "loan.jsonl"
    _json_lines(path, rows)
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[5] = lines[5].replace(f'"fine": {float(rows[5]["fine"])}', '"fine": 0.125')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(sources.SourceError, match=r"line 6: column 'fine'.*scale of 2"):
        _profile(str(path), _contract())
