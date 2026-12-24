# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dlt writes into the BigQuery project that the contract or the environment names, never into
the one its credentials belong to. Nothing here makes a client."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Optional

import pytest
from fluid_build._gcp_project import TOFU_PROJECT_ENV

from fluid_build.build_runners.dlt import runner

pytestmark = [pytest.mark.unit]

NAME = "DESTINATION__BIGQUERY__PROJECT_ID"
OLDER = ("GCP_PROJECT", "BIGQUERY_PROJECT", "PROJECT_ID")


@pytest.fixture(autouse=True)
def _nothing_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    others = ("FLUID_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS", "BIGQUERY_KEYFILE_PATH")
    for name in list(os.environ):
        if name.startswith(("DESTINATION__", "DLT_")):
            monkeypatch.delenv(name)
    for name in (*TOFU_PROJECT_ENV, *OLDER, *others):
        monkeypatch.delenv(name, raising=False)


def _build(build_id: str = "ingest", **settings: Any) -> Dict[str, Any]:
    source = {"kind": "faker", "connection": {}, "mode": "full_refresh", "streams": ["loans"]}
    return {
        "id": build_id,
        "pattern": "acquisition",
        "engine": "dlt",
        "capabilities": ["full_refresh"],
        "properties": {
            "source": source,
            "sink": {"format": "parquet"},
            "dlt": {"destination": "bigquery", "source_module": "loans.py", **settings},
        },
        "outputs": ["loans"],
    }


def _contract(*builds: Dict[str, Any], platform: str = "gcp", **location: Any) -> Dict[str, Any]:
    where = {"dataset": "library", "table": "loans", **location}
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "builds": list(builds),
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": platform, "format": "bigquery_table", "location": where},
                "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
            }
        ],
    }


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> List[Optional[str]]:
    """The variable at the time each build opens its source, where these runs stop."""
    found: List[Optional[str]] = []

    def source(*_args: Any) -> Any:
        found.append(os.environ.get(NAME))
        raise RuntimeError("the source is open")

    monkeypatch.setitem(sys.modules, "dlt", ModuleType("dlt"))
    monkeypatch.setattr(runner, "_make_custom_source", source)
    return found


def _run(folder: Path, contract: Dict[str, Any]) -> None:
    for build in contract["builds"]:
        assert runner.execute_dlt_build(build, contract, folder, dry_run=False) != 0


class TestTheProject:
    @pytest.mark.parametrize("platform", ["gcp", "bigquery"])
    def test_is_the_binding_s(self, tmp_path, monkeypatch, seen, platform):
        for name in (*TOFU_PROJECT_ENV, *OLDER):
            monkeypatch.setenv(name, "library-dev")
        _run(tmp_path, _contract(_build(), platform=platform, project="library-prod"))
        assert seen == ["library-prod"]

    @pytest.mark.parametrize("platform", ["gcp", "bigquery", "snowflake"])
    def test_is_the_environment_s_in_opentofu_s_order(self, tmp_path, monkeypatch, seen, platform):
        names = (*TOFU_PROJECT_ENV, *OLDER)
        for name in reversed(names):
            monkeypatch.setenv(name, f"of-{name}")
            _run(tmp_path, _contract(_build(), platform=platform))
        assert seen == [f"of-{name}" for name in reversed(names)]

    def test_is_not_another_cloud_s(self, tmp_path, monkeypatch, seen):
        monkeypatch.setenv("GOOGLE_PROJECT", "library-prod")
        _run(tmp_path, _contract(_build(), platform="snowflake", project="not-of-google"))
        assert seen == ["library-prod"]

    @pytest.mark.parametrize("platform", ["gcp", "bigquery"])
    def test_of_the_credentials_is_not_used(
        self, tmp_path, monkeypatch, capsys, caplog, seen, platform
    ):
        key = tmp_path / "key.json"
        key.write_text(json.dumps({"project_id": "of-the-key"}), encoding="utf-8")
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))
        monkeypatch.setenv("FLUID_PROJECT", "library-dev")  # OpenTofu does not read it
        _run(tmp_path, _contract(_build(), platform=platform))
        said = capsys.readouterr().out + caplog.text
        assert seen == []
        assert "nothing names the project for dlt's destination 'bigquery'" in said
        assert "of-the-key" not in said


class TestWhatTheOperatorGaveDlt:
    @pytest.mark.parametrize(
        "name",
        [
            NAME,
            "DESTINATION__PROJECT_ID",
            "DESTINATION__BIGQUERY__CREDENTIALS__PROJECT_ID",
            "FLUID_LIBRARY_LOANS__DESTINATION__BIGQUERY__PROJECT_ID",
        ],
    )
    def test_stays(self, tmp_path, monkeypatch, seen, name):
        monkeypatch.setenv(name, "library-own")
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert seen == ["library-own" if name == NAME else None]

    def test_does_not_count_when_blank(self, tmp_path, monkeypatch, seen):
        monkeypatch.setenv(NAME, " ")
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert seen == ["library-prod"]


def test_a_later_build_does_not_take_it_over(tmp_path, monkeypatch, seen):
    """It is no setting of the operator's: the next build finds the environment as it was."""
    contract = _contract(_build("first"), _build("second"), project="library-prod")
    other = {**contract["exposes"][0], "exposeId": "fines"}
    other["binding"] = {**other["binding"], "location": {"project": "library-test"}}
    contract["exposes"].append(other)
    contract["builds"][1]["outputs"] = ["fines"]
    _run(tmp_path, contract)
    assert seen == ["library-prod", "library-test"]


def test_another_destination_needs_no_project(tmp_path, seen):
    _run(tmp_path, _contract(_build(destination="snowflake"), platform="snowflake"))
    assert seen == [None]


class TestWithTheRealDlt:
    @pytest.fixture
    def asked(self, monkeypatch: pytest.MonkeyPatch) -> List[Any]:
        """What dlt resolves for its destination when the load begins. No client is made."""
        dlt = pytest.importorskip("dlt")
        from dlt.destinations.impl.bigquery.configuration import BigQueryClientConfiguration

        found: List[Any] = []

        def load(*_args: Any, **_kwargs: Any) -> Any:
            blank = BigQueryClientConfiguration()._bind_dataset_name("library")
            found.append(dlt.destinations.bigquery().configuration(blank))
            raise RuntimeError("stopped before the load")

        monkeypatch.setattr(runner, "_make_custom_source", lambda *_args: object())
        monkeypatch.setattr(runner, "_load", load)
        key = {"project_id": "of-the-key", "private_key": "none", "client_email": "a@b.example"}
        monkeypatch.setenv("DESTINATION__BIGQUERY__CREDENTIALS", json.dumps(key))
        return found

    def test_its_destination_has_the_binding_s(self, tmp_path, monkeypatch, asked):
        monkeypatch.chdir(tmp_path)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        (configuration,) = asked
        assert configuration.project_id == "library-prod"
        assert configuration.credentials.project_id == "of-the-key"

    def test_its_toml_files_win(self, tmp_path, monkeypatch, asked):
        (tmp_path / ".dlt").mkdir()
        (tmp_path / ".dlt" / "config.toml").write_text(
            '[destination.bigquery]\nproject_id = "library-own"\n', encoding="utf-8"
        )
        monkeypatch.chdir(tmp_path)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        (configuration,) = asked
        assert configuration.project_id == "library-own"
