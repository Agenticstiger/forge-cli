# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A BigQuery load that was stopped leaves its UTC copy beside the landed file. The next load
replaces that copy. DuckDB is real here, BigQuery is not reached."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

duckdb = pytest.importorskip("duckdb")

_SCHEMA = [SimpleNamespace(name="created_at", field_type="TIMESTAMP")]


def _land(path: Path) -> Path:
    duckdb.sql(
        "COPY (SELECT 7 AS id, TIMESTAMP '2026-03-01 12:00:00' AS created_at) "
        f"TO '{path}' (FORMAT parquet)"
    )
    return path


@pytest.fixture
def landed(tmp_path: Path) -> Path:
    return _land(tmp_path / "loans.parquet")


def _ids(path: str) -> list:
    return duckdb.sql(f"SELECT id FROM read_parquet('{path}')").fetchall()


def _copy(landed: Path) -> str:
    from fluid_build.build_runners._bigquery_load import utc_adjusted_copy

    copy = utc_adjusted_copy(str(landed), _SCHEMA)
    assert copy is not None
    return copy


@pytest.mark.parametrize("content", ["whole", "cut off"])
def test_the_next_load_replaces_it(landed: Path, content: str) -> None:
    left = landed.with_name("loans.bq-load.parquet")
    if content == "whole":
        duckdb.sql(f"COPY (SELECT 1 AS id) TO '{left}' (FORMAT parquet)")
    else:
        left.write_bytes(b"PAR1")

    copy = _copy(landed)

    assert Path(copy) == left
    assert _ids(copy) == [(7,)]
    assert sorted(p.name for p in landed.parent.iterdir()) == [left.name, landed.name]


@pytest.mark.skipif(os.name == "nt", reason="the whole path is too long for Windows")
def test_it_is_removed_first_so_the_longest_name_works_too(tmp_path: Path) -> None:
    """Here ``tmp_`` and the copy's name are longer than a file name may be, so DuckDB could not
    write over the copy."""
    landed = _land(tmp_path / ("x" * 239 + ".parquet"))
    left = tmp_path / ("x" * 239 + ".bq-load.parquet")
    left.write_bytes(b"PAR1")

    copy = _copy(landed)

    assert Path(copy) == left
    assert _ids(copy) == [(7,)]


def test_one_that_cannot_be_removed_is_overwritten(
    landed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = landed.with_name("loans.bq-load.parquet")
    left.write_bytes(b"PAR1")

    def refused(path: object, *_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "remove", refused)
    copy = _copy(landed)

    assert _ids(copy) == [(7,)]


@pytest.mark.skipif(os.name == "nt", reason="a symbolic link needs a privilege on Windows")
def test_a_link_in_its_place_is_replaced_and_not_followed(landed: Path, tmp_path: Path) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    target = other / "members.parquet"
    target.write_bytes(b"not ours")
    landed.with_name("loans.bq-load.parquet").symlink_to(target)

    copy = _copy(landed)

    assert not Path(copy).is_symlink()
    assert _ids(copy) == [(7,)]
    assert target.read_bytes() == b"not ours"
