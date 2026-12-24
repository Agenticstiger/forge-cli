# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dlt writes into the BigQuery project that the contract or the environment names, never into
the one its credentials belong to, and makes its dataset in the binding's region. Nothing here
makes a client."""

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
REGIONS = ("BIGQUERY_LOCATION", "GCP_LOCATION")
OLDER = ("GCP_PROJECT", "BIGQUERY_PROJECT", "PROJECT_ID")


@pytest.fixture(autouse=True)
def _nothing_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    others = ("FLUID_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS", "BIGQUERY_KEYFILE_PATH")
    for name in list(os.environ):
        if name.startswith(("DESTINATION__", "DLT_")):
            monkeypatch.delenv(name)
    for name in (*TOFU_PROJECT_ENV, *OLDER, *others, *REGIONS):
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


class TestTheRegion:
    WHERE = "DESTINATION__BIGQUERY__LOCATION"

    def _ran(self, folder: Path, monkeypatch: Any, **location: Any) -> Optional[str]:
        found: List[Optional[str]] = []

        def source(*_args: Any) -> Any:
            found.append(os.environ.get(self.WHERE))
            raise RuntimeError("the source is open")

        monkeypatch.setitem(sys.modules, "dlt", ModuleType("dlt"))
        monkeypatch.setattr(runner, "_make_custom_source", source)
        _run(folder, _contract(_build(), project="library-prod", **location))
        (region,) = found
        return region

    @pytest.mark.parametrize("key", ["region", "location"])
    def test_is_the_binding_s(self, tmp_path, monkeypatch, key):
        monkeypatch.setenv("GCP_LOCATION", "US")
        assert self._ran(tmp_path, monkeypatch, **{key: "europe-west1"}) == "europe-west1"

    def test_is_dlt_s_default_without_one(self, tmp_path, monkeypatch):
        """``US``, where OpenTofu creates the datasets of such a contract too."""
        monkeypatch.setenv("GCP_LOCATION", "EU")
        assert self._ran(tmp_path, monkeypatch) is None

    def test_that_the_operator_gave_dlt_stays(self, tmp_path, monkeypatch):
        monkeypatch.setenv(self.WHERE, "EU")
        assert self._ran(tmp_path, monkeypatch, region="europe-west1") == "EU"


class TestWhatTheOperatorGaveDlt:
    @pytest.mark.parametrize(
        "name",
        [
            NAME,
            "DESTINATION__PROJECT_ID",
            "FLUID_LIBRARY_LOANS__DESTINATION__BIGQUERY__PROJECT_ID",
            "FLUID_LIBRARY_LOANS__PROJECT_ID",
        ],
    )
    def test_stays(self, tmp_path, monkeypatch, seen, name):
        monkeypatch.setenv(name, "library-own")
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert seen == ["library-own" if name == NAME else None]

    def test_does_not_mean_the_project_of_its_credentials(self, tmp_path, monkeypatch, seen):
        """That one says who signs in."""
        monkeypatch.setenv("DESTINATION__BIGQUERY__CREDENTIALS__PROJECT_ID", "of-the-key")
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert seen == ["library-prod"]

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


def test_nothing_is_left_for_a_build_of_another_engine(tmp_path, seen):
    before = dict(os.environ)
    _run(tmp_path, _contract(_build(), project="library-prod", region="europe-west1"))
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    ("other", "runs"),
    [
        ({"project": "library-prod", "region": "EU"}, True),
        ({"region": "eu"}, True),
        ({"project": "library-test", "region": "EU"}, False),
        ({"project": "library-prod"}, False),
    ],
)
def test_one_build_writes_to_one_project_and_region(tmp_path, monkeypatch, seen, other, runs):
    monkeypatch.setenv("GOOGLE_PROJECT", "library-prod")
    build = {**_build(), "outputs": ["loans", "fines"]}
    contract = _contract(build, project="library-prod", region="EU")
    (loans,) = contract["exposes"]
    fines = {**loans, "exposeId": "fines", "binding": {**loans["binding"], "location": other}}
    contract["exposes"].append(fines)
    _run(tmp_path, contract)
    assert seen == (["library-prod"] if runs else [])


def test_another_place_has_another_working_folder(tmp_path, monkeypatch):
    """dlt keeps the position of an incremental load there: with the old one, only newer rows
    would reach the new place."""
    folders: List[str] = []

    def stop(*_args: Any, **_kwargs: Any) -> Any:
        folders.append(os.environ["DLT_DATA_DIR"])
        raise RuntimeError("stopped")

    monkeypatch.setitem(sys.modules, "dlt", ModuleType("dlt"))
    monkeypatch.setattr(runner, "_make_custom_source", lambda *_args: object())
    monkeypatch.setattr(runner, "_project_endpoints_for_destination", stop)
    places = [
        ({"project": "library-prod", "region": "EU"}, {}),
        ({"project": "library-prod", "region": "EU"}, {}),
        ({"project": "library-test", "region": "EU"}, {}),
        ({"project": "library-prod", "region": "US"}, {}),
        ({"project": "library-prod", "region": "EU"}, {"dataset_name": "loans"}),
    ]
    for location, settings in places:
        contract = _contract(_build(**settings), **location)
        with pytest.raises(RuntimeError, match="stopped"):
            runner.execute_dlt_build(contract["builds"][0], contract, tmp_path, dry_run=False)
    assert folders[0] == folders[1] and len(set(folders)) == 4
    assert all(Path(folder).is_dir() for folder in folders)


def test_another_destination_needs_no_project(tmp_path, seen):
    _run(tmp_path, _contract(_build(destination="snowflake"), platform="snowflake"))
    assert seen == [None]


class TestWithTheRealDlt:
    @pytest.fixture
    def asked(self, monkeypatch: pytest.MonkeyPatch) -> List[Any]:
        """What dlt resolves for its destination when the load begins. No client is made."""
        dlt = pytest.importorskip("dlt")
        from dlt.common.configuration import inject_section
        from dlt.common.configuration.specs.config_section_context import ConfigSectionContext
        from dlt.destinations.impl.bigquery.configuration import BigQueryClientConfiguration

        found: List[Any] = []

        def load(*_args: Any, **_kwargs: Any) -> Any:
            blank = BigQueryClientConfiguration()._bind_dataset_name("library")
            with inject_section(ConfigSectionContext(pipeline_name="fluid_library_loans")):
                found.append(dlt.destinations.bigquery().configuration(blank))
            raise RuntimeError("stopped before the load")

        monkeypatch.setattr(runner, "_make_custom_source", lambda *_args: object())
        monkeypatch.setattr(runner, "_load", load)
        key = {"project_id": "of-the-key", "private_key": "none", "client_email": "a@b.example"}
        monkeypatch.setenv("DESTINATION__BIGQUERY__CREDENTIALS", json.dumps(key))
        return found

    def _files(self, folder: Path, monkeypatch: Any, **files: str) -> None:
        """dlt reads its files once in a process."""
        from dlt.common.configuration.container import Container
        from dlt.common.configuration.specs.pluggable_run_context import PluggableRunContext

        (folder / ".dlt").mkdir()
        for name, text in files.items():
            (folder / ".dlt" / f"{name}.toml").write_text(text, encoding="utf-8")
        monkeypatch.setenv("DLT_PROJECT_DIR", str(folder))
        monkeypatch.chdir(folder)
        Container()[PluggableRunContext].reload_providers()

    def test_its_destination_has_the_binding_s(self, tmp_path, monkeypatch, asked):
        self._files(tmp_path, monkeypatch)
        _run(tmp_path, _contract(_build(), project="library-prod", region="europe-west1"))
        (configuration,) = asked
        assert configuration.project_id == "library-prod"
        assert configuration.location == "europe-west1"
        assert configuration.credentials.project_id == "of-the-key"

    def test_the_project_in_its_credentials_does_not_choose_the_place(
        self, tmp_path, monkeypatch, asked
    ):
        """The usual form of its secrets.toml."""
        monkeypatch.delenv("DESTINATION__BIGQUERY__CREDENTIALS")
        block = 'project_id = "of-the-key"\nprivate_key = "none"\nclient_email = "a@b.example"\n'
        block = "[destination.bigquery.credentials]\n" + block
        self._files(tmp_path, monkeypatch, secrets=block)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        (configuration,) = asked
        assert configuration.project_id == "library-prod"
        assert configuration.credentials.project_id == "of-the-key"

    @pytest.mark.parametrize(
        "section",
        ["destination.bigquery", "destination", "fluid_library_loans.destination.bigquery"],
    )
    def test_its_own_files_win(self, tmp_path, monkeypatch, asked, section):
        text = f'[{section}]\nproject_id = "library-own"\nlocation = "EU"\n'
        self._files(tmp_path, monkeypatch, config=text)
        _run(tmp_path, _contract(_build(), project="library-prod", region="europe-west1"))
        (configuration,) = asked
        assert (configuration.project_id, configuration.location) == ("library-own", "EU")
