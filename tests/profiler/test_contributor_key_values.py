# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a contributor key column may hold: a scalar per record, and a null or NaN is no club."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from fluid_build.profiler import _stats
from fluid_build.profiler.runner import ExposeSource, profile_exposes
from tests.profiler import test_contributor_holding as base

pytestmark = pytest.mark.unit


def _contract(withheld: bool):
    built = copy.deepcopy(base.FEES)
    if withheld:
        # the key column is one the privacy block withholds: it is read only for the key
        built["privacy"] = {
            "formalDpRequired": False,
            "sensitiveColumns": [{"expose": "fees", "column": "club"}],
        }
    return built


def _run(tmp_path: Path, source: str, withheld: bool = False):
    return profile_exposes(
        _contract(withheld),
        [ExposeSource("fees", source)],
        backend=_stats.load_backend(),
        cwd=tmp_path,
    )


@pytest.mark.parametrize("withheld", [False, True])
@pytest.mark.parametrize(
    "club, shape", [(lambda n: ["VALUEMARK", n % 7], "list"), (lambda n: {"k": n % 7}, "dict")]
)
def test_a_key_value_that_is_not_a_scalar_is_refused_as_without_a_key(
    tmp_path, club, shape, withheld
):
    rows = [{"fee": str(1 + n % 9), "club": club(n)} for n in range(40)]
    with pytest.raises(_stats.ReadRefused) as caught:
        _run(tmp_path, base._write(tmp_path, rows), withheld)
    assert f"column 'club' row 0: value class '{shape}' (FLX-5005)" == str(caught.value)


def test_a_key_value_that_is_a_parquet_list_is_refused(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "f.parquet"
    con = duckdb.connect()
    con.execute(
        "COPY (SELECT (1 + range % 9)::DECIMAL(10,2) AS fee, [range % 7, 1] AS club "
        f"FROM range(40)) TO '{path}' (FORMAT parquet)"
    )
    con.close()
    with pytest.raises(_stats.ReadRefused, match=r"FLX-5005"):
        _run(tmp_path, str(path), withheld=True)


def test_a_nan_key_part_is_a_null_one_contributor_for_all_of_them(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "f.parquet"
    con = duckdb.connect()
    con.execute(
        "COPY (SELECT (1 + range % 9)::DECIMAL(10,2) AS fee, 'NaN'::DOUBLE AS club "
        f"FROM range(40)) TO '{path}' (FORMAT parquet)"
    )
    con.close()
    result = _run(tmp_path, str(path), withheld=True)
    column = result.document["tables"]["fees"]["columns"]["fee"]
    assert column["metrics"]["sum"]["status"] == "A"


def test_a_key_on_a_withheld_column_groups_contributors_and_publishes_none_of_its_values(
    tmp_path,
):
    rows = [{"fee": str(1 + n % 9), "club": f"CLUBMARK{n % 12:02d}"} for n in range(48)]
    result = _run(tmp_path, base._write(tmp_path, rows), withheld=True)
    assert b"CLUBMARK" not in result.canonical
    assert "club" not in result.document["tables"]["fees"]["columns"]
    column = result.document["tables"]["fees"]["columns"]["fee"]
    assert column["metrics"]["sum"]["disclosure"] == base.HELD
