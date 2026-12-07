# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A distortion that refuses a row of a partitioned landing leaves no partition file behind
(DuckDB 2.0 removes what it had begun to write; this pins that, since the runner's own temp-file
write covers a single local file only)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from fluid_build.distortion import _keys  # noqa: E402
from tests.build_runners import test_duckdb_partitioned_landing as P  # noqa: E402

pytestmark = pytest.mark.unit


def test_a_refusal_part_way_through_the_rows_leaves_no_partition_file(tmp_path, monkeypatch):
    # Many rows in the first partitions and a date at the top of the range in the last one.
    lines = ["id,order_date,region,amount"]
    lines += [f"a{i},2024-01-05,eu,1" for i in range(2000)]
    lines += [f"b{i},2024-01-06,us,1" for i in range(2000)]
    lines += ["z,9999-12-31,zz,1"]
    for n in range(64):
        monkeypatch.setenv(
            _keys.DEFAULT_SECRET_ENV, f"garden-shift-{n:02d}-" + "0123456789abcdef" * 2
        )
        workspace = tmp_path / f"try{n:02d}"
        workspace.mkdir()
        contract = P._contract(workspace)
        Path(contract["builds"][0]["properties"]["source"]["connection"]["uri"]).write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        expose = contract["exposes"][0]
        expose["binding"]["location"]["partitionBy"] = ["region"]
        expose["policy"] = {"privacy": {"masking": [{"column": "order_date", "strategy": "shift"}]}}
        rc, _record = P._run(workspace, contract)
        if rc != 0:
            break
    else:
        pytest.fail("no secret shifted the last date forward")
    landing_dir = Path(expose["binding"]["location"]["path"]).parent
    landed = workspace / landing_dir / "orders"
    assert not landed.exists() or P._files(landed) == []
