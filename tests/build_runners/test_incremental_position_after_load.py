# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The saved position of an incremental DuckDB build never passes rows that did not arrive.

The position moved as soon as the rows were in the local file. A BigQuery load that then failed
left them out of the table for good: the next run read only newer rows and succeeded. And a build
that appends to one object in a bucket replaced the object with its newest rows on every run, so
a run that would do that is refused before anything is read.

BigQuery is a stand-in in this process and S3 is moto: no account and no network.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.api.state import Cursor  # noqa: E402
from fluid_build.build_runners import _bigquery_load  # noqa: E402
from fluid_build.build_runners._state import FileStateStore  # noqa: E402
from fluid_build.build_runners.duckdb import runner as runner_mod  # noqa: E402
from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402
from tests.build_runners import _duckdb_moto  # noqa: E402

PRODUCT, BUILD = "library.loans", "ingest"
STATE = Path(".fluid") / "runs" / PRODUCT / BUILD
IN_BIGQUERY = {
    "platform": "gcp",
    "format": "bigquery_table",
    "location": {"project": "shelf", "dataset": "library", "table": "loans"},
}
DAY = "2024-01-01 {}:00"


def _source(tmp_path: Path, *loans: Tuple[int, str]) -> None:
    rows = "".join(f"{loan},{DAY.format(at)}\n" for loan, at in loans)
    (tmp_path / "loans.csv").write_text("id,lent_at\n" + rows, encoding="utf-8")


def _contract(tmp_path: Path, binding: Dict[str, Any], **source: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": "incremental_append",
                        "cursor_field": "id",
                        "connection": {"uri": str(tmp_path / "loans.csv")},
                        "reader": {"format": "csv"},
                        "streams": ["loans"],
                        **source,
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": binding,
                "contract": {
                    "schema": [
                        {"name": "id", "type": "bigint"},
                        {"name": "lent_at", "type": "timestamp"},
                    ]
                },
            }
        ],
    }


def _run(tmp_path: Path, contract: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """The exit code and the record this run wrote."""
    records = tmp_path / STATE / "runs"
    before = set(records.glob("*.json"))
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    (record,) = set(records.glob("*.json")) - before
    return rc, json.loads(record.read_text(encoding="utf-8"))


def _position(tmp_path: Path) -> Optional[str]:
    saved = tmp_path / STATE / "cursors" / "loans.json"
    return json.loads(saved.read_text(encoding="utf-8"))["value"] if saved.exists() else None


class _Table:
    """The table in BigQuery: a load job adds the ids of its file. ``fails`` is raised by the
    next load, which then leaves the table as it is."""

    def __init__(self) -> None:
        self.ids: List[int] = []
        self.fails: Optional[BaseException] = None

    def client(self, project: Optional[str] = None) -> Any:
        return SimpleNamespace(
            project=project,
            get_table=lambda _table: SimpleNamespace(schema=[]),
            load_table_from_file=self._load,
        )

    def _load(self, file: Any, _table: str, job_config: Any = None, location: Any = None) -> Any:
        if self.fails is not None:
            fails, self.fails = self.fails, None
            raise fails
        ids = [row[0] for row in duckdb.connect().read_parquet(file).project("id").fetchall()]
        kept = self.ids if job_config.write_disposition == "WRITE_APPEND" else []
        self.ids = [*kept, *ids]
        return SimpleNamespace(result=lambda: None, output_rows=len(ids), job_id="job")


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    monkeypatch.delenv("BIGQUERY_EMULATOR_HOST", raising=False)
    fake = _Table()
    module = SimpleNamespace(Client=fake.client, LoadJobConfig=lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(_bigquery_load, "_bigquery_module", lambda: module)
    return fake


class TestTheLoadIntoBigQuery:
    def test_rows_of_a_failed_load_arrive_with_the_next_run(self, tmp_path, table):
        contract = _contract(tmp_path, IN_BIGQUERY)
        _source(tmp_path, (1, "09:00"), (2, "09:01"))
        assert _run(tmp_path, contract)[0] == 0
        _source(tmp_path, (1, "09:00"), (2, "09:01"), (3, "09:02"))
        table.fails = ConnectionError("503 backend unavailable")
        rc, record = _run(tmp_path, contract)
        assert rc != 0
        assert "503 backend unavailable" in record["streams"][0]["error"]
        assert _position(tmp_path) == "2"
        _source(tmp_path, (1, "09:00"), (2, "09:01"), (3, "09:02"), (4, "09:03"))
        assert _run(tmp_path, contract)[0] == 0
        assert table.ids == [1, 2, 3, 4]

    def test_rows_of_a_stopped_first_load_arrive_with_the_next_run(self, tmp_path, table):
        contract = _contract(tmp_path, IN_BIGQUERY)
        _source(tmp_path, (1, "09:00"), (2, "09:01"))
        table.fails = KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            execute_duckdb_build(contract["builds"][0], contract, tmp_path)
        assert _position(tmp_path) is None
        assert _run(tmp_path, contract)[0] == 0
        assert table.ids == [1, 2]

    def test_a_finished_load_moves_the_position(self, tmp_path, table):
        _source(tmp_path, (1, "09:00"), (2, "09:01"))
        assert _run(tmp_path, _contract(tmp_path, IN_BIGQUERY))[0] == 0
        assert _position(tmp_path) == "2"

    def test_a_build_that_starts_anew_brings_missing_rows_back(self, tmp_path, table):
        """The way of the upgrade note, for a position that an earlier release moved too soon."""
        contract = _contract(tmp_path, IN_BIGQUERY)
        _source(tmp_path, (1, "09:00"), (2, "09:01"), (3, "09:02"))
        assert _run(tmp_path, contract)[0] == 0
        table.ids = []
        (tmp_path / STATE).rename(tmp_path / "moved-away")
        assert _run(tmp_path, contract)[0] == 0
        assert table.ids == [1, 2, 3]
        assert _position(tmp_path) == "3"

    def test_the_position_passes_rows_split_off_as_late(self, tmp_path, table):
        """They leave the file before the load, and are not read again."""
        late = {"watermark": {"strategy": "high_water_mark", "allowedLateness": "PT30M"}}
        contract = _contract(tmp_path, IN_BIGQUERY, **late)
        _source(tmp_path, (1, "12:00"), (2, "09:00"))
        rc, record = _run(tmp_path, contract)
        assert rc == 0, record
        assert table.ids == [1]
        assert _position(tmp_path) == "2"

    def test_a_position_that_cannot_be_saved_fails_the_run_and_says_so(
        self, tmp_path, monkeypatch, table
    ):
        def full(*_args: Any) -> None:
            raise OSError("No space left on device")

        monkeypatch.setattr(FileStateStore, "set_cursor", full)
        _source(tmp_path, (1, "09:00"))
        rc, record = _run(tmp_path, _contract(tmp_path, IN_BIGQUERY))
        assert rc != 0
        assert table.ids == [1]
        assert "the rows are in the table, but the position" in record["streams"][0]["error"]
        assert "No space left on device" in record["streams"][0]["error"]


BUCKET = {"bucket": "shelf", "path": "loans/"}
GLUE = {**BUCKET, "database": "library", "table": "loans"}


class TestOneObjectInABucket:
    @pytest.fixture
    def unread(self, monkeypatch):
        """Nothing is read or written without a connection."""

        def connects(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("connected")

        monkeypatch.setattr(runner_mod, "secure_duckdb_connect", connects)

    def _ran(self, tmp_path: Path, uri: str, position: bool = True, state: str = "succeeded"):
        """An earlier run, with what 0.55.0 keeps of it."""
        store = FileStateStore(tmp_path / ".fluid")
        if position:
            store.set_cursor(PRODUCT, BUILD, Cursor("loans", "2", "2024-01-01T00:00:00Z"))
        landed = {"mode": "incremental_append", "destinations": {"loans": uri}}
        streams = [{"name": "loans", "state": state}]
        record = {"run_id": "run-1", "streams": streams, "facets": {"landed": landed}}
        store.write_run_record(PRODUCT, BUILD, record)

    @pytest.mark.parametrize(
        ("platform", "location", "uri", "partitions"),
        [
            pytest.param("aws", GLUE, "s3://shelf/loans/loans.parquet", True, id="glue-table"),
            pytest.param("aws", BUCKET, "s3://shelf/loans/loans.parquet", False, id="bucket"),
            pytest.param("local", {"path": "s3://shelf/l.parquet"}, "s3://shelf/l.parquet", False),
            pytest.param("gcp", BUCKET, "gs://shelf/loans/loans.parquet", False, id="gcs"),
            pytest.param("azure", BUCKET, "azure://shelf/loans/loans.parquet", False, id="azure"),
        ],
    )
    def test_replacing_an_earlier_run_is_refused_before_anything_is_read(
        self, tmp_path, unread, platform, location, uri, partitions
    ):
        self._ran(tmp_path, uri)
        _source(tmp_path, (3, "09:02"))
        binding = {"platform": platform, "format": "parquet", "location": location}
        rc, record = _run(tmp_path, _contract(tmp_path, binding))
        assert rc != 0
        error = record["streams"][0]["error"]
        assert f"would replace {uri}, which run run-1 of this build wrote" in error
        assert "full_refresh" in error
        # A Glue table reads one path: it would show the rows of the last run only.
        assert ("another one in each run" in error) is not partitions
        assert ("partitionBy" in error) is partitions
        assert (".fluid/runs/library.loans/ingest/ beside" in error) is partitions

    @pytest.mark.parametrize("cannot", ["late rows", "json"])
    def test_partitions_are_not_named_to_a_build_that_cannot_write_them(
        self, tmp_path, unread, cannot
    ):
        late = {"watermark": {"strategy": "high_water_mark", "allowedLateness": "PT30M"}}
        binding = {"platform": "aws", "format": "parquet", "location": GLUE}
        contract = _contract(tmp_path, binding, **(late if cannot == "late rows" else {}))
        name = "loans.parquet"
        if cannot == "json":
            contract["builds"][0]["properties"]["sink"]["format"] = "json"
            name = "loans.ndjson"
        self._ran(tmp_path, f"s3://shelf/loans/{name}")
        _source(tmp_path, (3, "09:02"))
        rc, record = _run(tmp_path, contract)
        assert rc != 0
        assert "would replace" in record["streams"][0]["error"]
        assert "partitionBy" not in record["streams"][0]["error"]

    @pytest.mark.parametrize(
        "earlier",
        [
            pytest.param({"uri": "s3://shelf/yesterday/loans.parquet"}, id="another-object"),
            pytest.param({"position": False}, id="no-position"),
            pytest.param({"state": "failed"}, id="a-run-that-is-repeated"),
        ],
    )
    def test_a_run_that_takes_nothing_away_goes_on(self, tmp_path, unread, earlier):
        self._ran(tmp_path, **{"uri": "s3://shelf/loans/loans.parquet", **earlier})
        _source(tmp_path, (3, "09:02"))
        binding = {"platform": "aws", "format": "parquet", "location": GLUE}
        contract = _contract(tmp_path, binding)
        with pytest.raises(AssertionError, match="connected"):
            execute_duckdb_build(contract["builds"][0], contract, tmp_path)

    @pytest.fixture
    def shelf(self, monkeypatch):
        for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, "shelf"):
            monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", _duckdb_moto.DUMMY_KEY)
            monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _duckdb_moto.DUMMY_KEY)
            yield s3
            for kept in s3.list_objects_v2(Bucket="shelf").get("Contents", []):
                s3.delete_object(Bucket="shelf", Key=kept["Key"])

    def _ids(self, tmp_path: Path, shelf: Any) -> Dict[str, List[int]]:
        """The ids in each object of the bucket."""
        ids = {}
        for number, kept in enumerate(shelf.list_objects_v2(Bucket="shelf").get("Contents", [])):
            copy = tmp_path / f"copy-{number}.parquet"
            shelf.download_file("shelf", kept["Key"], str(copy))
            rows = duckdb.connect().read_parquet(str(copy)).project("id").fetchall()
            ids[kept["Key"]] = sorted(row[0] for row in rows)
        return ids

    def _two_runs(
        self, tmp_path: Path, *paths: str, anew: bool = False, stream: str = "loans", **more: Any
    ):
        """An append run into each of two paths; the second one finds one more row."""
        for number, path in enumerate(paths):
            location = {**GLUE, "region": "us-east-1", "path": path, **more}
            binding = {"platform": "aws", "format": "parquet", "location": location}
            _source(tmp_path, *[(1, "09:00"), (2, "09:01"), (3, "09:02")][: number + 2])
            if number and anew:
                (tmp_path / STATE).rename(tmp_path / "another-machine")
            rc, record = _run(tmp_path, _contract(tmp_path, binding, streams=[stream]))
        return rc, record

    @pytest.mark.emulated
    @pytest.mark.parametrize("stream", ["loans", "public.authors"])
    def test_the_object_of_an_earlier_run_stays(self, tmp_path, shelf, stream):
        """``authors`` too: a record masks what it keeps under a key with ``auth`` in it."""
        rc, record = self._two_runs(tmp_path, "loans/", "loans/", stream=stream)
        assert rc != 0
        assert "would replace s3://shelf/loans/loans.parquet" in record["streams"][0]["error"]
        assert self._ids(tmp_path, shelf) == {"loans/loans.parquet": [1, 2]}

    @pytest.mark.emulated
    def test_a_path_for_each_run_keeps_every_row(self, tmp_path, shelf):
        rc, record = self._two_runs(tmp_path, "day-1/", "day-2/")
        assert rc == 0, record
        ids = self._ids(tmp_path, shelf)
        assert ids == {"day-1/loans.parquet": [1, 2], "day-2/loans.parquet": [3]}

    @pytest.mark.emulated
    def test_a_run_without_a_position_writes_every_row(self, tmp_path, shelf):
        rc, record = self._two_runs(tmp_path, "loans/", "loans/", anew=True)
        assert rc == 0, record
        assert self._ids(tmp_path, shelf) == {"loans/loans.parquet": [1, 2, 3]}

    @pytest.mark.emulated
    def test_partitions_keep_every_row(self, tmp_path, shelf):
        rc, record = self._two_runs(tmp_path, "loans/", "loans/", partitionBy=["lent_at"])
        assert rc == 0, record
        assert sorted(sum(self._ids(tmp_path, shelf).values(), [])) == [1, 2, 3]

    def test_one_file_on_this_machine_still_takes_them(self, tmp_path):
        path = tmp_path / "lake" / "loans.parquet"
        binding = {"platform": "local", "format": "parquet", "location": {"path": str(path)}}
        contract = _contract(tmp_path, binding)
        for number, at in ((1, "09:00"), (2, "09:01")):
            _source(tmp_path, (number, at))
            assert _run(tmp_path, contract)[0] == 0
        assert len(duckdb.connect().read_parquet(str(path)).fetchall()) == 2


class TestAnotherPlace:
    """The position is kept for the build, not for the place: rows it has passed do not come."""

    FOLDER = ".fluid/runs/library.loans/ingest/cursors/"

    def _elsewhere(self, tmp_path: Path, **source: Any) -> str:
        binding = {"platform": "aws", "format": "parquet", "location": {"bucket": "shelf"}}
        _source(tmp_path, (1, "09:00"))
        rc, record = _run(tmp_path, _contract(tmp_path, binding, **source))
        assert rc != 0
        return record["streams"][0]["error"]

    def test_the_refusal_names_the_folder_to_remove(self, tmp_path):
        error = self._elsewhere(tmp_path)
        assert "names no location.path" in error
        assert self.FOLDER in error

    def test_a_full_refresh_has_no_position(self, tmp_path):
        assert "cursors" not in self._elsewhere(tmp_path, mode="full_refresh")

    def test_without_the_folder_every_row_comes(self, tmp_path):
        """What the message and the change notes tell the operator to do."""
        first, second = (
            {"platform": "local", "format": "parquet", "location": {"path": f"lake/{n}.parquet"}}
            for n in ("first", "second")
        )
        _source(tmp_path, (1, "09:00"), (2, "09:01"))
        assert _run(tmp_path, _contract(tmp_path, first))[0] == 0
        for kept in (tmp_path / self.FOLDER).iterdir():
            kept.unlink()
        (tmp_path / self.FOLDER).rmdir()
        assert _run(tmp_path, _contract(tmp_path, second))[0] == 0
        landed = duckdb.connect().read_parquet(str(tmp_path / "lake" / "second.parquet"))
        assert len(landed.fetchall()) == 2
