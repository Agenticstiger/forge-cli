# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dlt writes into the BigQuery project that the contract or the environment names, never into
the one its credentials belong to, and makes its dataset in the binding's region. Nothing here
makes a client."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator, List, Optional

import pytest

from fluid_build._gcp_project import TOFU_PROJECT_ENV
from fluid_build.build_runners.dlt import runner
from fluid_build.build_runners.dlt.destinations import place_folder

pytestmark = [pytest.mark.unit]

NAME = "DESTINATION__BIGQUERY__PROJECT_ID"
REGIONS = ("BIGQUERY_LOCATION", "GCP_LOCATION", "LOCATION")
OLDER = ("GCP_PROJECT", "BIGQUERY_PROJECT", "PROJECT_ID")


def _dlt_reads_its_files_again() -> None:
    """It reads them once in a process."""
    try:
        from dlt.common.configuration.container import Container
        from dlt.common.configuration.specs.pluggable_run_context import PluggableRunContext
    except ImportError:
        return
    Container()[PluggableRunContext].reload_providers()


@pytest.fixture(autouse=True)
def _nothing_is_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    others = ("FLUID_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS", "BIGQUERY_KEYFILE_PATH")
    for name in list(os.environ):
        if name.startswith(("DESTINATION__", "DLT_")):
            monkeypatch.delenv(name)
    for name in (*TOFU_PROJECT_ENV, *OLDER, *others, *REGIONS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DLT_PROJECT_DIR", str(tmp_path))
    _dlt_reads_its_files_again()
    yield
    monkeypatch.undo()
    _dlt_reads_its_files_again()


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

    def test_is_the_one_of_the_first_output_on_google_cloud(self, tmp_path, monkeypatch, seen):
        monkeypatch.setenv("GOOGLE_PROJECT", "library-dev")
        contract = _contract(_build(), project="library-prod")
        (loans,) = contract["exposes"]
        contract["exposes"].insert(0, {**loans, "exposeId": "here", "binding": {}})
        contract["builds"][0]["outputs"] = ["here", "loans"]
        _run(tmp_path, contract)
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
        assert seen == ["library-own"] and os.environ[name] == "library-own"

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


@pytest.mark.parametrize("source", ["loans.py", None], ids=["its own source", "a built-in one"])
def test_another_place_has_another_working_folder(tmp_path, monkeypatch, source):
    """dlt keeps the position of an incremental load there: with the old one, only newer rows
    would reach the new place."""
    folders: List[str] = []

    def stop(*_args: Any, **_kwargs: Any) -> Any:
        folders.append(os.environ["DLT_DATA_DIR"])
        raise RuntimeError("stopped")

    stand_in = ModuleType("dlt")
    stand_in.pipeline = stop  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dlt", stand_in)
    monkeypatch.setattr(runner, "_make_custom_source", lambda *_args: object())
    monkeypatch.setattr(runner, "_make_sql_database_source", lambda *_args: object())

    def made(settings: Dict[str, Any], location: Dict[str, Any]) -> Dict[str, Any]:
        contract = _contract(_build(source_module=source, **settings), **location)
        contract["builds"][0]["properties"]["source"]["kind"] = "postgres"
        return contract

    places = [
        ({"project": "library-prod", "region": "EU"}, {}),
        ({"project": "library-prod", "region": "EU"}, {}),
        ({"project": "library-test", "region": "EU"}, {}),
        ({"project": "library-prod", "region": "US"}, {}),
        ({"project": "library-prod", "region": "EU"}, {"dataset_name": "loans"}),
    ]
    for location, settings in places:
        contract = made(settings, location)
        with pytest.raises(RuntimeError, match="stopped"):
            runner.execute_dlt_build(contract["builds"][0], contract, tmp_path, dry_run=False)
    assert folders[0] == folders[1] and len(set(folders)) == 4
    # One that the operator gave dlt itself is a place too.
    monkeypatch.setenv("DESTINATION__PROJECT_ID", "library-own")
    contract = made({}, {"project": "library-prod", "region": "EU"})
    with pytest.raises(RuntimeError, match="stopped"):
        runner.execute_dlt_build(contract["builds"][0], contract, tmp_path, dry_run=False)
    assert folders[-1] not in folders[:-1]
    assert all(Path(folder).is_dir() for folder in folders)


def test_another_destination_needs_no_project(tmp_path, seen):
    _run(tmp_path, _contract(_build(destination="snowflake"), platform="snowflake"))
    assert seen == [None]


class TestAfterTheUpgrade:
    """The folder for each place is new for everybody. In the place a build has loaded into before,
    it goes on where it was. DuckDB stands in for BigQuery: dlt keeps its position in both."""

    def _load(self, folder: Path, database: Path, rows: int) -> int:
        """How many rows an incremental load appends that works in ``folder``."""
        dlt = pytest.importorskip("dlt")

        @dlt.resource(name="loans", write_disposition="append")
        def loans(at: Any = dlt.sources.incremental("id")) -> Any:  # noqa: B008
            yield [{"id": number} for number in range(1, rows + 1)]

        pipeline = dlt.pipeline(
            "library_loans",
            destination=dlt.destinations.duckdb(str(database)),
            dataset_name="library",
            pipelines_dir=str(folder),
        )
        pipeline.run(loans())
        return pipeline.last_trace.last_normalize_info.row_counts.get("loans", 0)

    def test_dlt_fetches_its_position_from_the_destination(self, tmp_path):
        pytest.importorskip("dlt")
        from dlt.common.destination.client import WithStateSync
        from dlt.destinations.impl import bigquery
        from dlt.destinations.job_client_impl import SqlJobClientWithStagingDataset

        # Read, not imported: the client needs Google's package.
        client = Path(bigquery.__path__[0], "bigquery.py").read_text(encoding="utf-8")
        assert "class BigQueryClient(SqlJobClientWithStagingDataset" in client
        assert issubclass(SqlJobClientWithStagingDataset, WithStateSync)
        database = tmp_path / "store.duckdb"
        assert self._load(tmp_path / "old", database, rows=3) == 3
        assert self._load(tmp_path / "new", database, rows=5) == 2
        assert self._load(tmp_path / "newest", tmp_path / "other.duckdb", rows=5) == 5

    def test_dlt_stores_its_position_when_that_is_switched_on_again(self, tmp_path, monkeypatch):
        """In the folder that has it: one run there is enough for the next one in another."""
        database = tmp_path / "store.duckdb"
        monkeypatch.setenv("RESTORE_FROM_DESTINATION", "false")
        assert self._load(tmp_path / "old", database, rows=3) == 3
        monkeypatch.delenv("RESTORE_FROM_DESTINATION")
        assert self._load(tmp_path / "old", database, rows=4) == 1
        assert self._load(tmp_path / "new", database, rows=6) == 2

    @pytest.fixture
    def used(self, monkeypatch: pytest.MonkeyPatch) -> List[Path]:
        """The folder each build works in, seen when its load begins, where these runs stop."""
        pytest.importorskip("dlt")
        found: List[Path] = []

        def load(pipeline: Any, *_args: Any, **_kwargs: Any) -> Any:
            found.append(Path(pipeline.pipelines_dir).parent)
            raise RuntimeError("stopped before the load")

        monkeypatch.setattr(runner, "_make_custom_source", lambda *_args: object())
        monkeypatch.setattr(runner, "_load", load)
        return found

    def _worked_in(self, folder: Path, build: str = "ingest", pending: bool = False) -> Path:
        """A folder that an earlier version left, as ``build``'s."""
        import dlt

        root = folder / ".fluid" / "dlt" / "library.loans" / build
        earlier = dlt.pipeline("fluid_library_loans", pipelines_dir=str(root / "pipelines"))
        if pending:
            earlier.extract([{"id": 1}], table_name="loans")
        earlier.deactivate()
        return root

    def _says(self, folder: Path, capsys: Any, caplog: Any, **settings: Any) -> str:
        """What a run prints and logs, without its line breaks."""
        capsys.readouterr()
        caplog.clear()
        _run(folder, _contract(_build(**settings), project="library-prod"))
        return "".join((capsys.readouterr().out + caplog.text).split())

    PLACE = place_folder("library-prod", None, "fluid_acquire")

    @pytest.mark.parametrize("build", ["ingest", "first"])
    def test_a_build_gets_the_folder_of_its_place(self, tmp_path, used, build):
        self._worked_in(tmp_path, build)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert used == [tmp_path / ".fluid" / "dlt" / "library.loans" / "ingest" / self.PLACE]

    def test_the_old_folder_stays_when_dlt_does_not_fetch_its_position(
        self, tmp_path, monkeypatch, used
    ):
        """It is nowhere else: another folder would load every row again."""
        monkeypatch.setenv("RESTORE_FROM_DESTINATION", "false")
        root = self._worked_in(tmp_path)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert used == [root]

    def test_its_own_old_folder_goes_before_another_build_s(self, tmp_path, monkeypatch, used):
        monkeypatch.setenv("RESTORE_FROM_DESTINATION", "false")
        self._worked_in(tmp_path, "first")
        root = self._worked_in(tmp_path)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert used == [root]

    @pytest.mark.parametrize("builds", [["first"], ["first", "second"]])
    @pytest.mark.parametrize("ran_before", [True, False])
    def test_it_does_not_take_over_the_folder_of_another_build(
        self, tmp_path, monkeypatch, used, capsys, caplog, builds, ran_before
    ):
        """The builds of one run shared the folder of the first. Two in one folder load each
        other's rows, and a build that never ran would take over a position that is not its own."""
        monkeypatch.setenv("RESTORE_FROM_DESTINATION", "false")
        others = [self._worked_in(tmp_path, build) for build in builds]
        said = self._says(tmp_path, capsys, caplog)
        own = tmp_path / ".fluid" / "dlt" / "library.loans" / "ingest"
        assert used == [] and all(str(path) in said for path in [own, *others])
        # As it says: a copy when it ran before, else an empty folder.
        name = Path("pipelines", "fluid_library_loans")
        if ran_before:
            shutil.copytree(others[0] / name, own / name)
        else:
            (own / name).mkdir()
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert used == [own]

    @pytest.mark.parametrize("build", ["ingest", "first"])
    def test_rows_that_a_failed_run_left_stop_it(self, tmp_path, used, capsys, caplog, build):
        earlier = self._worked_in(tmp_path, build, pending=True) / "pipelines"
        said = self._says(tmp_path, capsys, caplog)
        assert used == [] and "anearlierrunleftrowsin" in said
        # Moved as it says, the build goes on with them. The place to move them to is there.
        here = tmp_path / ".fluid" / "dlt" / "library.loans" / "ingest" / self.PLACE
        (earlier / "fluid_library_loans").rename(here / "pipelines" / "fluid_library_loans")
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert used == [here]

    def test_rows_of_another_build_are_not_loaded_into_its_place(
        self, tmp_path, monkeypatch, used, capsys, caplog
    ):
        monkeypatch.setenv("RESTORE_FROM_DESTINATION", "false")
        self._worked_in(tmp_path, "first", pending=True)
        assert "runthatonefirst" in self._says(tmp_path, capsys, caplog)
        assert used == []

    def test_a_look_into_the_old_folder_does_not_empty_it(self, tmp_path, monkeypatch, used):
        """dlt's ``dev_mode`` starts each pipeline from scratch."""
        from fluid_build.build_runners.dlt.destinations import _left_in

        earlier = self._worked_in(tmp_path, pending=True) / "pipelines" / "fluid_library_loans"
        monkeypatch.setenv("DEV_MODE", "true")
        before = sorted(earlier.rglob("*"))
        assert _left_in(earlier) == (True, True)
        assert sorted(earlier.rglob("*")) == before

    def test_an_old_folder_that_dlt_cannot_read_stops_it(self, tmp_path, used, capsys, caplog):
        root = self._worked_in(tmp_path)
        (root / "pipelines" / "fluid_library_loans" / "state.json").write_text("{", "utf-8")
        said = self._says(tmp_path, capsys, caplog)
        assert used == [] and "dltcannotread" in said and str(root) in said

    def test_dlt_does_not_look_before_the_project_s_settings_are_refused(
        self, tmp_path, monkeypatch, used
    ):
        """dlt makes the destination that ``DESTINATION_TYPE`` names when it reads the folder."""
        from fluid_build.build_runners.dlt import destinations

        self._worked_in(tmp_path)
        looked: List[Path] = []
        monkeypatch.setattr(destinations, "_left_in", lambda path: looked.append(path))
        monkeypatch.setattr(
            runner, "_project_dlt_settings", lambda *_args, **_kwargs: ["DESTINATION_TYPE"]
        )
        _run(tmp_path, _contract(_build(), project="library-prod"))
        assert used == [] and looked == []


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
        (folder / ".dlt").mkdir()
        for name, text in files.items():
            (folder / ".dlt" / f"{name}.toml").write_text(text, encoding="utf-8")
        monkeypatch.chdir(folder)
        _dlt_reads_its_files_again()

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

    @pytest.mark.parametrize(
        "variable, section, wins",
        [
            ("DESTINATION__BIGQUERY__PROJECT_ID", "destination.bigquery", "variable"),
            ("DESTINATION__PROJECT_ID", "destination.bigquery", "variable"),
            ("DESTINATION__BIGQUERY__PROJECT_ID", "fluid_library_loans", "file"),
            ("DESTINATION__BIGQUERY__PROJECT_ID", "fluid_library_loans.destination", "file"),
            ("FLUID_LIBRARY_LOANS__PROJECT_ID", "fluid_library_loans.destination", "variable"),
            (None, "destination", "file"),
            (None, "destination.bigquery", "secret"),
        ],
    )
    def test_the_working_folder_is_the_one_of_the_place_dlt_uses(
        self, tmp_path, monkeypatch, asked, variable, section, wins
    ):
        """dlt looks behind the pipeline's name first, in the variables and then in its files."""
        if variable:
            monkeypatch.setenv(variable, "library-variable")
        files = {"config": f'[{section}]\nproject_id = "library-file"\n'}
        if wins == "secret":
            files["secrets"] = f'[{section}]\nproject_id = "library-secret"\n'
        self._files(tmp_path, monkeypatch, **files)
        _run(tmp_path, _contract(_build(), project="library-prod", region="EU"))
        (configuration,) = asked
        assert configuration.project_id == f"library-{wins}"
        own = tmp_path / ".fluid" / "dlt" / "library.loans" / "ingest"
        place = place_folder(configuration.project_id, configuration.location, "fluid_acquire")
        assert [folder.name for folder in own.iterdir()] == [place]

    @pytest.mark.parametrize(
        "exported",
        [
            {"PROJECT_ID": "library-dev", "LOCATION": "US"},
            {NAME: "", "DESTINATION__BIGQUERY__LOCATION": ""},
            {"FLUID_LIBRARY_LOANS__DESTINATION__BIGQUERY__PROJECT_ID": ""},
        ],
        ids=["bare", "blank", "blank behind the pipeline's name"],
    )
    def test_a_bare_or_blank_variable_does_not_win_over_its_files(
        self, tmp_path, monkeypatch, asked, exported
    ):
        for name, value in exported.items():
            monkeypatch.setenv(name, value)
        text = '[destination.bigquery]\nproject_id = "library-own"\nlocation = "EU"\n'
        self._files(tmp_path, monkeypatch, config=text)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        (configuration,) = asked
        assert (configuration.project_id, configuration.location) == ("library-own", "EU")
        assert {name: os.environ[name] for name in exported} == exported

    def test_the_bare_region_is_dlt_s_when_the_binding_has_none(self, tmp_path, monkeypatch, asked):
        monkeypatch.setenv("LOCATION", "EU")
        self._files(tmp_path, monkeypatch)
        _run(tmp_path, _contract(_build(), project="library-prod"))
        (configuration,) = asked
        assert configuration.location == "EU"
        own = tmp_path / ".fluid" / "dlt" / "library.loans" / "ingest"
        place = place_folder("library-prod", "EU", "fluid_acquire")
        assert [folder.name for folder in own.iterdir()] == [place]
