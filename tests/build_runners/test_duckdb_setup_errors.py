# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A source or an object store the duckdb runner cannot set up fails its own build.

A sqlite source with no path, a file outside the directories a build may read, and a refused
object-store block raised out of the runner: no run record, an OpenLineage START with no FAIL,
and the builds after it did not run whatever ``--fail-fast`` said.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.api.lineage import RunEventType  # noqa: E402
from fluid_build.build_runners._lineage import BufferedLineageEmitter  # noqa: E402
from fluid_build.build_runners.base import run_builds_from_args  # noqa: E402
from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def lineage(monkeypatch) -> BufferedLineageEmitter:
    buffered = BufferedLineageEmitter()
    monkeypatch.setattr(
        "fluid_build.build_runners._lineage.resolve_lineage_emitter", lambda *a, **k: buffered
    )
    return buffered


def _expose(name: str) -> Dict[str, Any]:
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"./lake/{name}.parquet"},
        },
        "contract": {"schema": [{"name": "id", "type": "bigint"}]},
    }


def _build(name: str, source: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": f"land_{name}",
        "pattern": "acquisition",
        "engine": "duckdb",
        "properties": {
            "source": {"mode": "full_refresh", **source},
            "sink": {"format": "parquet"},
        },
        "outputs": [name],
    }


def _contract(tmp_path: Path, source: Dict[str, Any]) -> Dict[str, Any]:
    """The build under test, then one that reads a CSV file."""
    (tmp_path / "books.csv").write_text("id\n1\n2\n", encoding="utf-8")
    books = {
        "kind": "filesystem",
        "connection": {"uri": str(tmp_path / "books.csv")},
        "reader": {"format": "csv"},
    }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "builds": [_build("loans", source), _build("books", books)],
        "exposes": [_expose("loans"), _expose("books")],
    }


def _apply(tmp_path: Path, contract: Dict[str, Any], *, fail_fast: bool = False) -> int:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    args = argparse.Namespace(
        contract=str(path),
        env=None,
        build_id=None,
        dry_run=False,
        delay=0,
        no_output=True,
        fail_fast=fail_fast,
        mode="amend-and-build",
    )
    return run_builds_from_args(
        args, logging.getLogger("test"), force_run=True, contract=copy.deepcopy(contract)
    )


def _records(tmp_path: Path, build: str) -> List[Dict[str, Any]]:
    found = []
    for path in sorted((tmp_path / ".fluid").rglob("*.json")):
        body = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(body, dict) and "streams" in body and build in str(path):
            found.append(body)
    return found


def _outside(tmp_path: Path) -> Dict[str, Any]:
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    elsewhere.mkdir()
    sqlite3.connect(elsewhere / "private.sqlite").close()
    return {"kind": "sqlite", "connection": {"path": str(elsewhere / "private.sqlite")}}


SETUPS = {
    "sqlite-without-a-path": (
        lambda tmp: {"kind": "sqlite", "connection": {}},
        "source: sqlite source requires connection.uri, .path, or .database",
    ),
    "sqlite-outside-the-folders": (_outside, "FLUID_DUCKDB_ALLOWED_DIRS"),
    "file-outside-the-folders": (
        lambda tmp: {
            "kind": "filesystem",
            "connection": {"uri": str(tmp.parent / "elsewhere.csv")},
            "reader": {"format": "csv"},
        },
        "FLUID_DUCKDB_ALLOWED_DIRS",
    ),
    "object-store-block": (
        lambda tmp: {
            "kind": "filesystem",
            "connection": {
                "uri": str(tmp / "books.csv"),
                "s3": {"endpoint": "169.254.169.254"},
            },
            "reader": {"format": "csv"},
        },
        "object store: ",
    ),
}


@pytest.mark.parametrize("setup", sorted(SETUPS))
class TestASetupRefusalFailsItsOwnBuild:
    def test_the_run_is_recorded_and_the_next_build_runs(self, tmp_path, lineage, setup):
        make, reason = SETUPS[setup]
        source = {"streams": ["loans"], **make(tmp_path)}
        assert _apply(tmp_path, _contract(tmp_path, source)) == 1

        (record,) = _records(tmp_path, "land_loans")
        assert record["state"] == "failed"
        (stream,) = record["streams"]
        assert reason in stream["error"]
        if setup != "sqlite-without-a-path":
            assert "Fix: " in stream["error"]
        assert not (tmp_path / "lake" / "loans.parquet").exists()

        assert (tmp_path / "lake" / "books.parquet").exists()
        by_run: Dict[str, List[Any]] = {}
        for event in lineage.events:
            by_run.setdefault(event.run_id, []).append(event.event_type)
        assert list(by_run.values()) == [
            [RunEventType.START, RunEventType.FAIL],
            [RunEventType.START, RunEventType.COMPLETE],
        ]

    def test_fail_fast_stops_after_it(self, tmp_path, setup):
        make, _reason = SETUPS[setup]
        source = {"streams": ["loans"], **make(tmp_path)}
        assert _apply(tmp_path, _contract(tmp_path, source), fail_fast=True) == 1
        assert _records(tmp_path, "land_loans")
        assert not (tmp_path / "lake" / "books.parquet").exists()


@pytest.mark.parametrize("side", ["source", "destination"])
def test_a_bucket_the_operator_does_not_list_still_stops_the_apply(tmp_path, monkeypatch, side):
    from fluid_build.providers._object_store_policy import (
        ALLOWLIST_ENV,
        ObjectStoreNotAllowedError,
    )

    monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
    uri = "s3://other-lake/loans.csv" if side == "source" else str(tmp_path / "books.csv")
    source = {
        "kind": "filesystem",
        "connection": {"uri": uri},
        "reader": {"format": "csv"},
        "streams": ["loans"],
    }
    contract = _contract(tmp_path, source)
    if side == "destination":
        contract["exposes"][0]["binding"]["location"]["path"] = "s3://other-lake/loans.parquet"
    with pytest.raises(ObjectStoreNotAllowedError):
        _apply(tmp_path, contract)
    assert not (tmp_path / "lake" / "books.parquet").exists()


class TestTheSqliteSourceIsReadOnly:
    @pytest.fixture(autouse=True)
    def _needs_the_extension(self):
        con = duckdb.connect()
        try:
            con.execute("INSTALL sqlite; LOAD sqlite")
        except duckdb.Error:
            pytest.skip("the sqlite extension is not installable here (offline)")
        finally:
            con.close()

    def test_the_attach_names_read_only_and_a_wal_database_is_read(self, tmp_path):
        db = tmp_path / "loans.sqlite"
        source = sqlite3.connect(db)
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE loans (id INTEGER)")
        source.execute("INSERT INTO loans VALUES (1), (2)")
        source.commit()
        # Left open: the rows are in the -wal file, as beside a running application.
        try:
            contract = _contract(
                tmp_path,
                {"kind": "sqlite", "connection": {"path": str(db)}, "streams": ["loans"]},
            )
            assert execute_duckdb_build(contract["builds"][0], contract, tmp_path) == 0
        finally:
            source.close()
        landed = duckdb.connect().execute(
            f"SELECT count(*) FROM read_parquet('{tmp_path}/lake/loans.parquet')"
        )
        assert landed.fetchone() == (2,)

    def test_a_database_that_is_not_there_is_not_created(self, tmp_path):
        db = tmp_path / "missing.sqlite"
        contract = _contract(
            tmp_path, {"kind": "sqlite", "connection": {"path": str(db)}, "streams": ["loans"]}
        )
        assert execute_duckdb_build(contract["builds"][0], contract, tmp_path) == 1
        assert not db.exists()
        (record,) = _records(tmp_path, "land_loans")
        assert "missing.sqlite" in record["streams"][0]["error"]


class TestTheSchemaGateSaysThatItDidNotLook:
    def test_a_fingerprint_that_fails_is_one_warning_without_its_text(self, tmp_path, caplog):
        contract = _contract(
            tmp_path, {"kind": "sqlite", "connection": {}, "streams": ["loans", "returns"]}
        )
        with caplog.at_level(logging.WARNING):
            execute_duckdb_build(contract["builds"][0], contract, tmp_path)
        (line,) = [
            r.getMessage() for r in caplog.records if "schema_gate_skipped" in r.getMessage()
        ]
        assert "build=land_loans" in line and "streams=loans,returns" in line
        assert "err=_SourceSetupError" in line
        assert "connection.uri" not in line

    def test_a_runner_with_no_fingerprint_stays_quiet(self, tmp_path, caplog):
        from types import SimpleNamespace

        from fluid_build.build_runners._acquisition_common import enforce_schema_policy_or_raise

        contract = _contract(tmp_path, {"kind": "sqlite", "connection": {}})
        ctx = SimpleNamespace(
            contract=contract, build_id="land_loans", source=SimpleNamespace(streams=["loans"])
        )
        with caplog.at_level(logging.WARNING):
            enforce_schema_policy_or_raise(ctx, SimpleNamespace(name="other"))
        assert "schema_gate_skipped" not in caplog.text
