# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A landing path that names a codec (``.gz``, ``.zst``) holds a file in that codec.

Every local landing is written to a temp file beside the target and renamed over it. DuckDB
takes the codec of a CSV or JSON write from the extension of the path it writes, so the temp
file must be told the codec of the real path or the landed file holds plain text under a
compressed name. Full refresh, the append rewrite and the late-arrival split all write that
way."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb import runner as runner_mod  # noqa: E402
from tests.build_runners.test_duckdb_incremental_append_union import (  # noqa: E402
    RUN1,
    RUN2,
    _json_contract,
    _land,
    _run,
    _seqs,
)

pytestmark = pytest.mark.unit

GZIP = b"\x1f\x8b"
ZSTD = b"\x28\xb5\x2f\xfd"
#: (sink format, landing name, magic of the codec)
KINDS = [
    pytest.param("csv", "events.csv.gz", GZIP, id="csv.gz"),
    pytest.param("json", "events.json.gz", GZIP, id="json.gz"),
    pytest.param("csv", "events.csv.zst", ZSTD, id="csv.zst"),
]
LATE = "(2::BIGINT, TIMESTAMP '2024-01-01 11:00:00', 3.00::DECIMAL(10,2), '555')"


def _contract(tmp_path: Path, name: str, *, mode: str, lateness: bool = False) -> Dict[str, Any]:
    contract = _json_contract(tmp_path, "json" if ".json" in name else "csv", lateness=lateness)
    contract["builds"][0]["properties"]["source"]["mode"] = mode
    contract["exposes"][0]["binding"]["location"]["path"] = f"./lake/{name}"
    return contract


def _head(path: Path, magic: bytes) -> bytes:
    return path.read_bytes()[: len(magic)]


@pytest.mark.parametrize("fmt, name, magic", KINDS)
def test_a_full_refresh_keeps_the_codec_of_the_landing_path(tmp_path, fmt, name, magic):
    contract = _contract(tmp_path, name, mode="full_refresh")
    _land(tmp_path, RUN1, RUN2)
    assert _run(tmp_path, contract) == 0
    landed = tmp_path / "lake" / name
    assert _head(landed, magic) == magic
    assert _seqs(landed, fmt) == [1, 2]
    assert not [p for p in (tmp_path / "lake").iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("fmt, name, magic", KINDS)
def test_an_append_keeps_the_codec_on_the_first_run_and_the_rewrite(tmp_path, fmt, name, magic):
    contract = _contract(tmp_path, name, mode="incremental_append")
    landed = tmp_path / "lake" / name
    _land(tmp_path, RUN1)
    assert _run(tmp_path, contract) == 0
    assert _head(landed, magic) == magic
    _land(tmp_path, RUN1, RUN2)
    assert _run(tmp_path, contract) == 0
    assert _head(landed, magic) == magic
    assert _seqs(landed, fmt) == [1, 2]
    assert not [p for p in (tmp_path / "lake").iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
@pytest.mark.parametrize("fmt, name, magic", KINDS)
def test_the_late_split_keeps_the_codec_of_the_main_and_the_side_file(
    tmp_path, fmt, name, magic, mode
):
    contract = _contract(tmp_path, name, mode=mode, lateness=True)
    _land(tmp_path, RUN1, LATE)
    assert _run(tmp_path, contract) == 0
    lake = tmp_path / "lake"
    main = lake / name
    side = next(p for p in lake.iterdir() if "__late_events" in p.name)
    assert _head(main, magic) == magic
    assert _head(side, magic) == magic
    assert _seqs(main, fmt) == [1]
    assert _seqs(side, fmt) == [2]
    assert not [p for p in lake.iterdir() if p.name.startswith(".")]


def test_the_temp_copy_is_given_the_codec_of_the_real_path_only_for_csv_and_json():
    build = runner_mod._build_copy_destination
    real = "/lake/x.csv.gz"
    tmp = "/lake/.x.csv.gz.run1.fluid-append"
    assert re.search(r"COMPRESSION 'gzip'", build(tmp, "csv", compression_from=real))
    assert re.search(r"COMPRESSION 'zstd'", build(tmp, "json", compression_from="/lake/x.json.ZST"))
    assert "COMPRESSION" not in build(tmp, "csv", compression_from="/lake/x.csv")
    assert "COMPRESSION" not in build(tmp, "csv")
    assert "COMPRESSION" not in build(tmp, "csv", compression_from="/lake/x.csv.gzip")
    assert "COMPRESSION" not in build(tmp, "parquet", compression_from="/lake/x.parquet.gz")
