# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The late-arrival split rewrites the landed file through a temp file: a write that fails part
way leaves the file as the landing wrote it, and no temp behind."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb import runner as runner_mod  # noqa: E402
from tests.build_runners.test_duckdb_incremental_append_union import (  # noqa: E402
    _contract,
    _run,
    _seqs,
    _source,
)

pytestmark = pytest.mark.unit


class _FailsWritingTheMainFile:
    """A connection that, like an engine on a full disk, leaves a truncated file and raises."""

    def __init__(self, con):
        self._con = con

    def execute(self, sql, *args):
        if sql.lstrip().startswith("COPY") and "__la_main" in sql:
            target = re.search(r"TO '([^']+)'", sql).group(1)
            Path(target).write_bytes(b"PAR1 truncated")
            raise RuntimeError("no space left on device")
        return self._con.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._con, name)


def test_a_failed_rewrite_of_the_main_file_leaves_the_landed_file_and_no_temp(
    tmp_path, monkeypatch
):
    contract = _contract(tmp_path, "parquet", lateness=True, mode="full_refresh")
    _source(tmp_path, [(1, "2024-01-01 12:00:00"), (2, "2024-01-01 11:00:00")])
    real = runner_mod._connect_for_destination
    monkeypatch.setattr(
        runner_mod, "_connect_for_destination", lambda ctx: _FailsWritingTheMainFile(real(ctx))
    )
    assert _run(tmp_path, contract) == 0
    landing_dir = tmp_path / Path(contract["exposes"][0]["binding"]["location"]["path"]).parent
    # The landing wrote both rows; the failed split must not have truncated them.
    assert _seqs(landing_dir / "events.parquet", "parquet") == [1, 2]
    assert [
        p.name for p in landing_dir.iterdir() if ".tmp" in p.name or p.name.startswith(".")
    ] == []
