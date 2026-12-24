# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A load into BigQuery writes into a project that the binding or the environment names. The
client here is a stand-in that, as the real one, takes the project of the credentials when it
is given none."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from fluid_build._gcp_project import PROJECT_ENV, TOFU_PROJECT_ENV
from fluid_build.build_runners import _bigquery_load
from fluid_build.build_runners._embedded_sql_io import EmbeddedSqlLandingError, bigquery_landing
from fluid_build.build_runners.duckdb.runner import DuckdbRunner, execute_duckdb_build
from fluid_build.cli.verify import _bigquery_verify_client

pytestmark = [pytest.mark.unit]

LOG = logging.getLogger("test.load_project")
OF_THE_CREDENTIALS = "somebodys-own-project"


@pytest.fixture(autouse=True)
def clients(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """No setting names a project. Holds the project of each client that is made."""
    for name in (*PROJECT_ENV, "GCP_PROJECT", _bigquery_load.EMULATOR_HOST_ENV):
        monkeypatch.delenv(name, raising=False)
    made: List[str] = []

    class Client:
        def __init__(self, project: Optional[str] = None, credentials: Any = None) -> None:
            self.project = project or OF_THE_CREDENTIALS
            made.append(self.project)

        def get_table(self, table_id: str) -> Any:
            return SimpleNamespace(schema=[], location="EU")

        def load_table_from_file(self, _file: Any, table_id: str, **_job: Any) -> Any:
            return SimpleNamespace(result=lambda: None, output_rows=2, job_id=table_id)

        def query(self, _sql: str, location: Optional[str] = None) -> Any:
            row = SimpleNamespace(values=lambda: (2,))
            return SimpleNamespace(result=lambda: [row])

    module = SimpleNamespace(Client=Client, LoadJobConfig=lambda **given: given)
    monkeypatch.setattr(_bigquery_load, "_bigquery_module", lambda: module)
    monkeypatch.setattr(_bigquery_load, "_anonymous_credentials", lambda: None)
    return made


def _contract(folder: Path, mode: str = "full_refresh", **location: Any) -> Dict[str, Any]:
    (folder / "loans.csv").write_text("id,branch\n1,north\n2,south\n", encoding="utf-8")
    source = {
        "kind": "filesystem",
        "connection": {"uri": str(folder / "loans.csv")},
        "mode": mode,
        "cursor_field": "id",
        "reader": {"format": "csv", "options": {"header": True}},
    }
    where = {"dataset": "library", "table": "loans", "region": "EU", **location}
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": "duckdb",
                "capabilities": [mode],
                "properties": {"source": source, "sink": {"format": "parquet"}},
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "gcp", "format": "bigquery_table", "location": where},
                "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
            }
        ],
    }


def _run(contract: Dict[str, Any], folder: Path) -> int:
    return execute_duckdb_build(contract["builds"][0], contract, folder, dry_run=False)


def _load(folder: Path, mode: str = "full_refresh", project: Optional[str] = None) -> Any:
    landed = folder / "landed.parquet"
    landed.write_bytes(b"")
    target = {"project": project, "dataset": "library", "table": "loans", "location": "EU"}
    return _bigquery_load.load_file(
        str(landed), target, mode=mode, sink_format="parquet", expected_rows=2, logger=LOG
    )


MODES = pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])


class TestWithNoProjectNothingIsWritten:
    @MODES
    def test_an_acquisition_stops_before_it_lands_anything(self, tmp_path, caplog, clients, mode):
        assert _run(_contract(tmp_path, mode), tmp_path) != 0
        assert clients == [] and not list(tmp_path.rglob("*.parquet"))
        assert "nothing names the project of the table library.loans" in caplog.text
        assert "GOOGLE_PROJECT, GOOGLE_CLOUD_PROJECT" in caplog.text

    def test_a_declared_schema_is_not_compared_with_the_source_first(self, tmp_path, monkeypatch):
        """The gate for that opens the source, and a drift would hide what to set."""
        contract = _contract(tmp_path)
        contract["exposes"][0]["contract"] = {"schema": [{"name": "id", "type": "integer"}]}
        opened: List[Any] = []
        monkeypatch.setattr(DuckdbRunner, "fingerprint", lambda _self, ctx: opened.append(ctx))
        assert _run(contract, tmp_path) != 0 and opened == []

    def test_a_build_from_sql_stops_before_it_runs(self, tmp_path):
        contract = _contract(tmp_path)
        with pytest.raises(EmbeddedSqlLandingError) as stopped:
            bigquery_landing(contract, contract["builds"][0])
        assert "expose loans: nothing names the project" in str(stopped.value)

    @MODES
    @pytest.mark.parametrize("emulator", [None, "127.0.0.1:9"])
    def test_the_load_itself_makes_no_client(self, tmp_path, monkeypatch, clients, mode, emulator):
        """An emulator's client looks up the project of the credentials too."""
        if emulator:
            monkeypatch.setenv(_bigquery_load.EMULATOR_HOST_ENV, emulator)
        with pytest.raises(_bigquery_load.BigQueryLoadError, match="not used"):
            _load(tmp_path, mode)
        assert clients == []

    def test_a_setting_that_opentofu_does_not_read_is_none(self, tmp_path, monkeypatch, clients):
        monkeypatch.setenv("FLUID_PROJECT", "library-prod")
        assert _run(_contract(tmp_path), tmp_path) != 0 and clients == []


class TestWithAProject:
    @pytest.mark.parametrize("name", TOFU_PROJECT_ENV)
    def test_each_variable_that_opentofu_reads_names_it(self, tmp_path, monkeypatch, clients, name):
        monkeypatch.setenv(name, "library-prod")
        assert _run(_contract(tmp_path), tmp_path) == 0
        assert clients == ["library-prod"]

    def test_the_binding_comes_first(self, tmp_path, monkeypatch, clients):
        monkeypatch.setenv("GOOGLE_PROJECT", "library-dev")
        assert _run(_contract(tmp_path, project="library-prod"), tmp_path) == 0
        assert clients == ["library-prod"]

    def test_a_build_from_sql_lands_in_it(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "library-prod")
        contract = _contract(tmp_path)
        landing = bigquery_landing(contract, contract["builds"][0])
        assert landing is not None and landing.table_id == "library-prod.library.loans"


def test_verify_only_reads_and_still_takes_the_client_s_own():
    module = _bigquery_load._bigquery_module()
    assert _bigquery_verify_client(module, "")[1] == OF_THE_CREDENTIALS
