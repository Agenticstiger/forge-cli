# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A run record carries ``facets.masking`` when masked output was written, then a step failed.

The masked file is on disk once its COPY has written, whatever the next step makes of the run.
A cursor that cannot be saved fails the stream after that, and the record then read as if nothing
had been written, with no word of which columns the output on disk had treated.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest

duckdb = pytest.importorskip("duckdb")

from tests.build_runners.test_duckdb_masking_at_landing import (  # noqa: E402
    BUILD,
    PRODUCT,
    ROWS,
    _contract,
    _landed,
    _run,
    _secrets,  # noqa: F401  (autouse: sets the salt and keys)
)

pytestmark = pytest.mark.unit

MASK_ZIP = {"column": "zip", "strategy": "mask", "params": {"keepLast": 2}}


def _incremental(tmp_path: Path) -> Dict[str, Any]:
    contract = _contract(tmp_path, [MASK_ZIP])
    source = contract["builds"][0]["properties"]["source"]
    source["mode"] = "incremental_append"
    source["cursor_field"] = "id"
    return contract


def _add_row(tmp_path: Path) -> None:
    line = "5,+46700000000,eva@example.com,Eva,55566\n"
    with open(tmp_path / "subs.csv", "a", encoding="utf-8") as handle:
        handle.write(line)


@pytest.fixture
def cursors(tmp_path: Path) -> Iterator[Path]:
    folder = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "cursors"
    yield folder
    if folder.exists():
        folder.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_failed_cursor_write_still_records_the_masking_of_the_output_it_followed(
    tmp_path, cursors
):
    contract = _incremental(tmp_path)
    rc, first = _run(tmp_path, contract)
    assert rc == 0, first
    assert cursors.is_dir()

    cursors.chmod(0o500)
    assert not os.access(cursors, os.W_OK) or stat.S_IMODE(cursors.stat().st_mode) == 0o500
    _add_row(tmp_path)
    rc, record = _run(tmp_path, contract)

    assert rc == 1, record
    assert record["state"] == "failed"
    rows = _landed(tmp_path / "out" / "subs.parquet")
    assert [r["id"] for r in rows if r["zip"] == "***66"] == ["5"]  # the new row landed, masked
    assert record["facets"]["masking"]["columns"] == {
        "zip": {"strategy": "mask", "keepFirst": 0, "keepLast": 2}
    }
    assert len(ROWS) + 1 == len(rows)


def test_a_landing_refused_before_any_write_still_records_no_masking(tmp_path):
    contract = _contract(tmp_path, [{"column": "imsi", "strategy": "mask"}])  # no such column
    rc, record = _run(tmp_path, contract)
    assert rc == 1 and record["state"] == "failed"
    assert "masking" not in record["facets"]
    assert not (tmp_path / "out" / "subs.parquet").exists()
