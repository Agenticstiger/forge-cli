# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The types that DuckDB names, as trees and as text again."""

from __future__ import annotations

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_types import parts_of, text_of, tree_of  # noqa: E402


@pytest.mark.parametrize(
    "said",
    [
        "BIGINT",
        "DECIMAL(12,2)",
        "TIMESTAMP WITH TIME ZONE",
        "VARCHAR[]",
        "DATE[][]",
        "STRUCT(a BIGINT, b DECIMAL(5,2)[])",
        'STRUCT("a b" VARCHAR, "say ""hi""" STRUCT("x, y" DATE, z "NULL"))',
        "MAP(VARCHAR, STRUCT(seen TIMESTAMP WITH TIME ZONE, n INTEGER[])[])",
    ],
)
def test_a_type_as_duckdb_writes_it_comes_back(said: str) -> None:
    assert text_of(tree_of(said)).replace(", ", ",") == said.replace(", ", ",")
    if "NULL" not in said:
        ((_, known, *_),) = duckdb.sql(f"DESCRIBE SELECT CAST(NULL AS {said}) AS c").fetchall()
        assert text_of(tree_of(known)) == text_of(tree_of(said))


def test_the_parts_of_a_type() -> None:
    assert parts_of(tree_of("BIGINT")) == []
    assert parts_of(tree_of('STRUCT(a DATE, "b c" BIGINT[])')) == [
        ("a", "DATE"),
        ('"b c"', ("[]", "BIGINT")),
    ]
    assert parts_of(tree_of("MAP(VARCHAR, DATE)")) == [("0", "VARCHAR"), ("1", "DATE")]


def test_a_field_without_a_value_can_have_another_type() -> None:
    assert text_of(tree_of('STRUCT(a "NULL", b "NULL"[])'), "VARCHAR") == (
        "STRUCT(a VARCHAR, b VARCHAR[])"
    )
