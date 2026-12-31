# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The file of a stream's dead letters. A stream is often a path, and its file stays in the
run's folder, holds that stream alone, and is found by who reads the queue back."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Dict, List

import pytest

from fluid_build.build_runners._dlq import DLQConfig, DLQWriter

pytestmark = pytest.mark.unit


def _queued(folder: Path) -> Dict[Path, List[str]]:
    """Each file of ``folder`` with the streams whose records it holds, as ``fluid logs``
    lists them."""
    return {
        found: sorted({json.loads(line)["stream"] for line in found.read_text().splitlines()})
        for found in sorted(folder.glob("*.ndjson"))
    }


def _write(root: Path, streams: List[str]) -> DLQWriter:
    writer = DLQWriter(DLQConfig(), "run-1", root)
    with writer:
        for stream in streams:
            writer.append(stream, {"id": 1}, "not_null")
    return writer


class TestAStreamThatIsAPath:
    @pytest.mark.parametrize(
        "stream",
        [
            "./data/people.csv",
            "data/people.csv",
            "../../outside",
            "..",
            ".",
            "",
            "/etc/people",
            "s3://garden-lake/people.csv",
            "C:\\data\\people.csv",
            "line\nbreak",
            "nul\x00byte",
            "bad\udcffname",
            "x" * 400,
            "/".join(["deep"] * 100),
        ],
    )
    def test_the_file_is_in_the_runs_folder(self, tmp_path: Path, stream: str) -> None:
        root = tmp_path / "state"
        _write(root, [stream])

        ((found, streams),) = _queued(root / "dlq" / "run-1").items()
        assert streams == [stream]
        assert [p for p in tmp_path.rglob("*") if p.is_file()] == [found]

    @pytest.mark.parametrize("stream", ["people", "public.people", "My Orders", "100%", "a~2"])
    def test_a_name_that_was_a_file_name_keeps_it(self, tmp_path: Path, stream: str) -> None:
        _write(tmp_path, [stream])

        assert [p.name for p in (tmp_path / "dlq" / "run-1").glob("*.ndjson")] == [
            f"{stream}.ndjson"
        ]

    def test_a_stream_keeps_its_file_after_the_writer_is_closed(self, tmp_path: Path) -> None:
        writer = _write(tmp_path, ["a/b"])
        writer.append("a/b", {"id": 2}, "not_null")
        writer.close()

        ((found, _streams),) = _queued(tmp_path / "dlq" / "run-1").items()
        assert len(found.read_text().splitlines()) == 2

    @pytest.mark.parametrize("seed", range(100))
    def test_generated_names_never_share_a_file(self, tmp_path: Path, seed: int) -> None:
        rng = random.Random(seed)
        parts = ["a", "A", "/", "\\", ".", "..", "%", "%2F", "~", "~2", "\n", "é", "é", "x" * 130]
        streams = list(
            dict.fromkeys(
                "".join(rng.choice(parts) for _ in range(rng.randint(1, 4))) for _ in range(12)
            )
        )
        _write(tmp_path / "state", streams)

        found = _queued(tmp_path / "state" / "dlq" / "run-1")
        assert sorted(s for held in found.values() for s in held) == sorted(streams)
        assert all(len(held) == 1 for held in found.values())
        assert sorted(p for p in tmp_path.rglob("*") if p.is_file()) == list(found)


class TestABuildWhoseStreamIsAPath:
    def test_the_rejected_record_is_queued(self, tmp_path: Path, monkeypatch) -> None:
        pytest.importorskip("duckdb")
        from fluid_build.build_runners.duckdb import runner as duck
        from fluid_build.cli.ops.logs import LogComponent, fetch_logs

        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "people.csv").write_text("id,name\n1,Ada\n2,\n")
        gate = {"rule": "not_null", "columns": ["name"], "severity": "error"}
        properties = {
            "source": {
                "kind": "filesystem",
                "mode": "full_refresh",
                "reader": {"format": "csv"},
                "streams": ["./data/people.csv"],
            },
            "sink": {"format": "parquet"},
            "quality": {"gates": [gate], "onError": "route_to_dlq"},
        }
        build = {
            "id": "load",
            "pattern": "acquisition",
            "engine": "duckdb",
            "properties": properties,
            "outputs": ["people"],
        }
        binding = {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "out/people.parquet"},
        }
        contract = {
            "fluidVersion": "0.7.6",
            "kind": "DataProduct",
            "id": "bronze.garden_people",
            "name": "Garden people",
            "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
            "builds": [build],
            "exposes": [
                {
                    "exposeId": "people",
                    "kind": "table",
                    "binding": binding,
                    "contract": {"schema": [{"name": "id", "type": "integer"}]},
                }
            ],
        }

        assert duck.execute_duckdb_build(build, contract, tmp_path) == 0

        (folder,) = (tmp_path / ".fluid" / "dlq").iterdir()
        lines = fetch_logs(
            tmp_path / ".fluid",
            "bronze.garden_people",
            component=LogComponent.DLQ,
            run_id=folder.name,
        )
        (line,) = [json.loads(entry.message) for entry in lines]
        assert line["stream"] == "./data/people.csv"
        assert line["record"]["id"] == 2
