# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The saved position of an incremental build belongs to the place its rows go to.

A build had one position, whatever the place. The second environment of a contract, or an output
that moved, got only the rows that came after the last load into the other place, and the run
ended with success. From FLUID 0.8 on each place has its own; before that the run says so.
Places that differ only in a date are one place.

BigQuery is a stand-in in this process and S3 is moto: no account and no network.
"""

from __future__ import annotations

import json
import logging
import random
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.api.state import Cursor  # noqa: E402
from fluid_build.build_runners import _bigquery_load, _state  # noqa: E402
from fluid_build.build_runners._acquisition_destination import landings  # noqa: E402
from fluid_build.build_runners._position import (  # noqa: E402
    Known,
    Place,
    UnreadablePosition,
    place_of,
    positions_for,
    settle,
    undated,
)
from fluid_build.build_runners._state import FileStateStore  # noqa: E402
from fluid_build.build_runners.base import _execute_acquisition_build  # noqa: E402
from fluid_build.build_runners.duckdb import runner as runner_mod  # noqa: E402
from fluid_build.cli import main  # noqa: E402
from tests.build_runners import _duckdb_moto  # noqa: E402

PRODUCT, BUILD, STREAM = "library.loans", "load", "loans"
NEW, OLD = "0.8.0-preview.1", "0.7.7"
TOWNS = ["Basel", "Bern", "Chur", "Genf", "Uster", "Zug"]


def _local(path: str) -> Dict[str, Any]:
    return {"platform": "local", "format": "parquet", "location": {"path": path}}


def _contract(tmp_path: Path, binding: Any, version: str = NEW, **source: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "productType": "SDP", "owner": {"team": "library"}},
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
                        "streams": [STREAM],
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
                "binding": _local(binding) if isinstance(binding, str) else binding,
                "contract": {
                    "schema": [{"name": "id", "type": "bigint"}, {"name": "town", "type": "string"}]
                },
            }
        ],
    }


class Library:
    """A product in its folder: a source that grows, and a run for an environment."""

    def __init__(self, folder: Path, caplog: pytest.LogCaptureFixture) -> None:
        self.folder, self.caplog = folder, caplog
        self.state = folder / ".fluid" / "runs" / PRODUCT / BUILD
        self.source(3)

    def source(self, loans: int) -> None:
        rows = "".join(f"{i},{town}\n" for i, town in enumerate(TOWNS[:loans], 1))
        (self.folder / "loans.csv").write_text("id,town\n" + rows, encoding="utf-8")

    def run(
        self, binding: Any, env: Optional[str] = None, version: str = NEW, **source: Any
    ) -> str:
        """Run the build into ``binding``. Returns what it said of its position, a warning with
        an exclamation mark."""
        contract = _contract(self.folder, binding, version, **source)
        return self.run_contract(contract, env)

    def run_contract(
        self, contract: Dict[str, Any], env: Optional[str] = None, build: int = 0
    ) -> str:
        self.caplog.clear()
        with self.caplog.at_level(logging.INFO):
            self.code = _execute_acquisition_build(
                contract["builds"][build], contract, self.folder, dry_run=False, env=env
            )
        said = [r for r in self.caplog.records if r.msg.startswith("acquisition.position.")]
        said, self.shared = said[:1], [r.getMessage() for r in said[1:]]
        assert all("shared_value" in message for message in self.shared)
        self.said = said[0].getMessage() if said else ""
        event = self.said.split(" ")[0].removeprefix("acquisition.position.")
        return event + ("!" if said and said[0].levelno == logging.WARNING else "")

    def ids(self, path: str) -> Optional[List[int]]:
        file = self.folder / path
        if not file.exists():
            return None
        return sorted(
            r[0] for r in duckdb.connect().read_parquet(str(file)).project("id").fetchall()
        )

    def own(self) -> Path:
        return self.state / "cursors" / f"{STREAM}.json"

    def places(self) -> List[str]:
        """The places that have a position beside the build's own."""
        kept = (self.state / "places").rglob(f"{STREAM}.json")
        return sorted(json.loads(file.read_text(encoding="utf-8"))["place"] for file in kept)

    def file_it_names(self) -> Path:
        """The position file that the message asks to delete."""
        return self.folder / self.said.split("delete the file ")[1].split(" beside")[0]

    def go_the_way_it_names(self, place: str) -> None:
        self.file_it_names().unlink()
        (self.folder / place).unlink()

    def as_kept_before_0_60(self) -> None:
        """The build's own position as a release before 0.60.0 wrote it."""
        kept = json.loads(self.own().read_text(encoding="utf-8"))
        del kept["place"], kept["environment"], kept["run"]
        self.own().write_text(json.dumps(kept), encoding="utf-8")

    def without_records(self) -> None:
        shutil.rmtree(self.state / "runs")


@pytest.fixture
def library(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> Library:
    return Library(tmp_path, caplog)


BASE, DEV, PROD = "out/base/loans.parquet", "out/dev/loans.parquet", "out/prod/loans.parquet"


def upto(loans: int) -> List[int]:
    return list(range(1, loans + 1))


class TestEachPlaceHasItsOwn:
    def test_two_environments_on_one_machine_get_every_row_each(self, library):
        said = []
        for loans in (3, 4, 6):
            library.source(loans)
            for env, place in (("dev", DEV), ("prod", PROD)):
                said.append(library.run(place, env))
                assert library.code == 0
                assert library.ids(place) == upto(loans)
        assert said == ["", "starts_anew", "", "", "", ""]
        assert library.own().exists() and library.places() == [PROD]

    def test_environments_that_write_to_one_place_share_it(self, library):
        """With a position for each name, the second run appended every row again."""
        for loans, env in ((3, None), (4, "dev"), (5, "prod"), (6, None)):
            library.source(loans)
            assert library.run(BASE, env) == ""
            assert library.ids(BASE) == upto(loans)
        assert library.places() == []

    def test_they_share_it_also_when_the_first_run_was_for_one(self, library):
        for loans, env in ((3, "dev"), (4, "prod"), (5, None), (6, "dev")):
            library.source(loans)
            assert library.run(BASE, env) == ""
            assert library.ids(BASE) == upto(loans)
        assert library.places() == []

    def test_an_environment_beside_the_base_gets_every_row(self, library):
        library.run(BASE)
        kept = library.own().read_bytes()
        library.source(4)
        assert library.run(PROD, "prod") == "starts_anew"
        assert PROD in library.said
        assert library.ids(PROD) == upto(4)
        assert library.ids(BASE) == upto(3)
        assert library.own().read_bytes() == kept  # 0.59.0 and a run without --env read it
        library.source(5)
        assert library.run(PROD, "prod") == library.run(BASE) == ""
        assert library.ids(PROD) == library.ids(BASE) == upto(5)

    def test_an_output_that_moves_gets_every_row_and_it_is_a_warning(self, library):
        """Nobody said that this is another environment: it can be a path with a date in it."""
        library.run(BASE)
        library.source(4)
        assert library.run(PROD) == "starts_anew!"
        assert "{{ env.RUN_DATE }}" in library.said
        assert library.ids(PROD) == upto(4)
        library.source(5)
        assert library.run(PROD) == library.run(BASE) == ""  # and back: its position is there
        assert library.ids(PROD) == library.ids(BASE) == upto(5)

    def test_rows_moved_by_hand_are_not_loaded_again_and_it_is_said(self, library):
        library.run(BASE)
        (library.folder / PROD).parent.mkdir(parents=True)
        shutil.move(library.folder / BASE, library.folder / PROD)
        library.source(4)
        assert library.run(PROD, "prod") == "from_the_place!"
        assert library.ids(PROD) == upto(4)
        library.source(5)
        assert library.run(PROD, "prod") == ""
        assert library.ids(PROD) == upto(5)

    def test_a_run_that_fails_keeps_no_position(self, library):
        library.run(BASE)
        (library.folder / "loans.csv").unlink()
        library.run(PROD, "prod")
        assert library.code == 1
        assert library.places() == []
        library.source(3)
        assert library.run(PROD, "prod") == "starts_anew"
        assert library.ids(PROD) == upto(3)

    def test_a_full_refresh_keeps_none(self, library):
        for env, place in (("dev", DEV), ("prod", PROD)):
            assert library.run(place, env, mode="full_refresh") == ""
            assert library.ids(place) == upto(3)
        assert library.places() == [] and not library.own().exists()

    def test_another_format_in_the_same_folder_is_another_place(self, library):
        """The location says nothing here, so the format alone tells the two files apart."""
        unnamed = {"platform": "local", "format": "parquet", "location": {}}
        contract = _contract(library.folder, unnamed)
        assert library.run_contract(contract, "prod") == ""
        contract["builds"][0]["properties"]["sink"]["format"] = "csv"
        library.source(4)
        assert library.run_contract(contract, "prod") == "starts_anew!"
        rows = duckdb.connect().read_csv(str(library.folder / "out" / "loans.csv")).fetchall()
        assert len(rows) == 4


class TestAFileThatIsGone:
    """Somebody takes the file away after each run, or deleted it to load it again."""

    @pytest.mark.parametrize("version", [NEW, OLD])
    def test_the_run_goes_on_and_names_the_way_to_start_anew(self, library, version):
        library.run(BASE, version=version)
        (library.folder / BASE).unlink()
        library.source(4)
        assert library.run(BASE, version=version) == "file_gone!"
        assert library.ids(BASE) == [4]
        (library.folder / BASE).unlink()
        library.file_it_names().unlink()
        assert library.run(BASE, version=version) == ""
        assert library.ids(BASE) == upto(4)


class TestAPositionThatDoesNotSayItsPlace:
    """A release before 0.60.0 kept it."""

    def test_an_empty_place_gets_every_row(self, library):
        library.run(BASE)
        library.as_kept_before_0_60()
        assert library.run(PROD, "prod") == "starts_anew!"
        assert library.ids(PROD) == upto(3)

    @pytest.mark.parametrize("env", [None, "prod"])
    def test_the_place_every_run_wrote_to_keeps_it(self, library, env):
        library.run(BASE)
        library.as_kept_before_0_60()
        library.source(4)
        assert library.run(BASE, env) == ""
        assert library.ids(BASE) == upto(4)
        assert json.loads(library.own().read_text(encoding="utf-8"))["place"] == BASE
        assert library.places() == []

    def test_so_does_one_whose_file_is_gone(self, library):
        library.run(BASE)
        library.as_kept_before_0_60()
        (library.folder / BASE).unlink()
        library.source(4)
        assert library.run(BASE, "prod") == "file_gone!"
        assert library.ids(BASE) == [4]

    def test_without_a_record_a_place_with_rows_goes_on_and_is_told_the_way_back(self, library):
        library.run(BASE)
        library.as_kept_before_0_60()
        kept = library.own().read_bytes()
        library.without_records()
        library.source(4)
        assert library.run(BASE, "prod") == "from_the_place!"
        assert library.ids(BASE) == upto(4)
        assert library.own().read_bytes() == kept
        # The way the message names.
        library.go_the_way_it_names(BASE)
        library.source(5)
        assert library.run(BASE, "prod") == ""
        assert library.ids(BASE) == upto(5)

    def test_one_that_two_places_shared_is_no_proof_for_either(self, library):
        library.run(DEV, "dev", version=OLD)
        library.source(4)
        library.run(PROD, "prod", version=OLD)
        assert library.ids(PROD) == [4]
        library.as_kept_before_0_60()
        assert library.run(PROD, "prod") == "from_the_place!"
        # Row 1 to 3 went to the other place only, and the message says how to get them.
        library.go_the_way_it_names(PROD)
        assert library.run(PROD, "prod") == ""
        assert library.ids(PROD) == upto(4)

    def test_a_place_that_the_one_position_left_empty_is_filled(self, library):
        """What the one position of 0.7.7 left out arrives with the first run in 0.8."""
        library.run(DEV, "dev", version=OLD)
        library.run(PROD, "prod", version=OLD)
        assert library.ids(PROD) == []
        assert library.run(PROD, "prod") == "starts_anew"
        assert library.ids(PROD) == upto(3)


class TestOnlyTheVersionChanges:
    """No row twice and none too few, in both directions and from a release before too."""

    @pytest.mark.parametrize("env", [None, "prod"])
    @pytest.mark.parametrize("versions", [(OLD, NEW, NEW, OLD, NEW), (NEW, OLD, OLD, NEW, OLD)])
    @pytest.mark.parametrize("before", [True, False])
    def test_each_run_adds_the_one_new_row(self, library, env, versions, before):
        for loans, version in enumerate(versions, 2):
            library.source(loans)
            assert library.run(BASE, env, version=version) == ""
            assert library.ids(BASE) == upto(loans)
            if before:
                library.as_kept_before_0_60()
        assert library.places() == []

    def test_a_dated_path_goes_on_too(self, library, monkeypatch):
        for day, version in enumerate((OLD, OLD, OLD, NEW, NEW, OLD), 1):
            monkeypatch.setenv("RUN_DATE", f"2027-01-0{day}")
            library.source(day)
            assert library.run(TestAPlaceWithADate.DATED, "prod", version=version) == ""
            assert library.ids(f"out/2027-01-0{day}/loans.parquet") == [day]

    def test_a_place_with_a_position_of_its_own_keeps_it_before_0_8(self, library):
        library.run(DEV, "dev")
        library.source(4)
        library.run(PROD, "prod")
        library.source(5)
        assert library.run(PROD, "prod", version=OLD) == ""
        assert library.ids(PROD) == upto(5)


class TestAnOlderReleaseInBetween:
    """0.59.0 and earlier know the one position of a build. Somebody can go back to one, and
    forward again: the rows that it landed do not come once more."""

    def _as_0_59(self, library: Library, place: str) -> None:
        """A run into ``place`` as 0.59.0 does it: on from the build's own position, whosever it
        is, without a look at the others, and with nothing written beside the one it reaches."""
        places, aside = library.state / "places", library.state / "aside"
        library.as_kept_before_0_60()
        places.rename(aside)
        library.run(place, version=OLD)
        assert library.code == 0
        library.as_kept_before_0_60()
        aside.rename(places)

    def _with_two_places(self, library: Library) -> None:
        for loans, place, env in ((3, DEV, "dev"), (4, PROD, "prod")):
            library.source(loans)
            library.run(place, env)

    def test_the_place_it_wrote_to_goes_on_after_its_rows(self, library):
        self._with_two_places(library)
        library.source(5)
        self._as_0_59(library, PROD)
        landed = library.ids(PROD)
        assert landed == [1, 2, 3, 4, 4, 5]  # its own doing: on from the position of the other
        library.source(6)
        assert library.run(PROD, "prod") == "from_the_place!"
        assert library.ids(PROD) == [*landed, 6]
        # The other place lost its position to that run, and has its rows.
        assert library.run(DEV, "dev") == "from_the_place!"
        assert library.ids(DEV) == upto(6)
        assert library.run(PROD, "prod") == library.run(DEV, "dev") == ""

    def test_another_place_goes_on_from_its_own(self, library):
        self._with_two_places(library)
        library.source(5)
        self._as_0_59(library, DEV)
        library.source(6)
        assert library.run(PROD, "prod") == ""
        assert library.ids(PROD) == upto(6)


class TestAPlaceWithADate:
    """It is one place on every date."""

    DATED = "out/{{ env.RUN_DATE }}/loans.parquet"

    def _day(self, monkeypatch: pytest.MonkeyPatch, library: Library, day: int, loans: int) -> str:
        monkeypatch.setenv("RUN_DATE", f"2027-01-0{day}")
        library.source(loans)
        return f"out/2027-01-0{day}/loans.parquet"

    @pytest.mark.parametrize("env", [None, "prod"])
    def test_each_date_gets_only_the_new_rows(self, library, monkeypatch, env):
        for day, (loans, new) in enumerate(((3, [1, 2, 3]), (4, [4]), (6, [5, 6])), 1):
            place = self._day(monkeypatch, library, day, loans)
            assert library.run(self.DATED, env) == ""
            assert library.ids(place) == new

    def test_a_day_that_runs_twice_has_no_row_twice(self, library, monkeypatch):
        for day, loans in ((1, 2), (1, 3), (2, 4), (2, 5), (3, 6)):
            place = self._day(monkeypatch, library, day, loans)
            assert library.run(self.DATED, "prod") == ""
        assert library.ids("out/2027-01-01/loans.parquet") == [1, 2, 3]
        assert library.ids("out/2027-01-02/loans.parquet") == [4, 5]
        assert library.ids(place) == [6]

    def test_runs_with_and_without_an_environment_load_no_row_twice(self, library, monkeypatch):
        runs = ((1, "prod"), (2, "prod"), (1, None), (1, "prod"), (3, "prod"), (3, None))
        said = []
        for loans, (day, env) in enumerate(runs, 1):
            self._day(monkeypatch, library, day, loans)
            said.append(library.run(self.DATED, env))
        assert said == ["", "", "another_date!", "", "", ""]
        found = [library.ids(f"out/2027-01-0{day}/loans.parquet") for day in (1, 2, 3)]
        assert found == [[1, 3, 4], [2], [5, 6]]

    def test_two_environments_that_differ_in_a_date_are_told(self, library):
        """They can be one place on two dates or two places: the run cannot know."""
        library.run("saved/2026-12-31/loans.parquet", "dev")
        library.source(4)
        assert library.run("saved/2027-01-15/loans.parquet", "prod") == "another_date!"
        assert "2026-12-31" in library.said and "for dev" in library.said
        assert library.ids("saved/2027-01-15/loans.parquet") == [4]
        # The way the message names.
        library.run("saved/prod/2027-01-15/loans.parquet", "prod")
        assert library.ids("saved/prod/2027-01-15/loans.parquet") == upto(4)

    def test_a_new_folder_with_dates_gets_every_row_after_an_update_too(self, library):
        """No run on record wrote there on another date, so that it is empty says something."""
        for day in (1, 2):
            library.source(day)
            library.run(f"dev/2027-01-0{day}/x.parquet", version=OLD)
        library.as_kept_before_0_60()
        library.source(3)
        assert library.run("prod/2027-01-03/x.parquet", "prod") == "starts_anew!"
        assert library.ids("prod/2027-01-03/x.parquet") == upto(3)

    @pytest.mark.parametrize("records", [True, False])
    @pytest.mark.parametrize("days", [(1,), (1, 1), (1, 1, 2), (1, 2, 3), (1, 2, 1)])
    def test_an_update_of_forge_reads_nothing_again(self, library, monkeypatch, days, records):
        """Nor does a date that came back once: somebody loaded it again."""
        for loans, day in enumerate(days, 1):
            self._day(monkeypatch, library, day, loans)
            library.run(self.DATED, "prod", version=OLD)
        library.as_kept_before_0_60()
        if not records:
            library.without_records()
        place = self._day(monkeypatch, library, 4, 6)
        assert library.run(self.DATED, "prod") == ("" if records else "from_the_place!")
        assert library.ids(place) == list(range(len(days) + 1, 7))

    def test_another_name_of_the_output_changes_nothing(self, library, monkeypatch):
        self._day(monkeypatch, library, 1, 3)
        library.run(self.DATED, "prod")
        place = self._day(monkeypatch, library, 2, 4)
        contract = _contract(library.folder, self.DATED)
        contract["exposes"][0]["exposeId"] = "loans_v2"
        contract["builds"][0]["outputs"] = ["loans_v2"]
        library.run_contract(contract, "prod")
        assert library.ids(place) == [4]

    def test_a_place_without_one_keeps_its_own_beside_it(self, library, monkeypatch):
        """The path got a date, and lost it again."""
        library.run(BASE, "prod")
        place = self._day(monkeypatch, library, 1, 4)
        assert library.run(self.DATED, "prod") == "starts_anew!"
        assert library.ids(place) == upto(4)
        library.source(5)
        assert library.run(BASE, "prod") == ""
        assert library.ids(BASE) == upto(5)

    @pytest.mark.parametrize(
        ("one", "another"),
        [
            ("loans/2027-01-31/x", "loans/2027-02-01/x"),
            ("loans_20270131.parquet", "loans_20270201.parquet"),
            ("loans_2027_01_31.parquet", "loans_2027_02_01.parquet"),
            ("loans/2027/01/31/x", "loans/2027/02/01/x"),
            ("loans/2027/01/31/23/x", "loans/2027/02/01/00/x"),
            ("loans/2027/01/x", "loans/2027/02/x"),
            ("loans/year=2027/month=01/day=31/x", "loans/year=2028/month=2/day=1/x"),
            ("loans/dt=2027-01-31/hour=23/x", "loans/dt=2027-02-01/hour=0/x"),
            ("loans/dt=2027-01-31T23:59:59Z/x", "loans/dt=2027-02-01T00:00:00+01:00/x"),
            ("loans/2027-01-31_23-59/x", "loans/2027-02-01_00-00/x"),
            ("loans/20270131T235959Z/x", "loans/20270201T000000Z/x"),
            ("loans/2027013123/x", "loans/2027020100/x"),
            ("loans/2027-01/x", "loans/2027-02/x"),
            ("loans/2027-W04/x", "loans/2027-W05/x"),
            ("loans/31.01.2027/x", "loans/01.02.2027/x"),
            ("p.d.loans$20270131", "p.d.loans$20270201"),
        ],
    )
    def test_a_date_is_seen_in_any_common_form(self, one, another):
        assert undated(one) == undated(another) != one

    @pytest.mark.parametrize(
        ("one", "another"),
        [
            ("loans_v1.parquet", "loans_v2.parquet"),
            ("store=17/x", "store=18/x"),
            ("run-1021/x", "run-1022/x"),
            ("s3://lake-123456789012/x", "s3://lake-210987654321/x"),
            ("s3://dev/2027-01-31/x", "s3://prod/2027-01-31/x"),
            ("iso27001/x", "iso27002/x"),
            # A store, a customer and a part, and no year, no month and no hour.
            ("store_2001/x", "store_2002/x"),
            ("stores/2001/x", "stores/2002/x"),
            ("cust_200101/x", "cust_200102/x"),
            ("loans/2027-01-31/12/x", "loans/2027-01-31/14/x"),
            ("loans_2027-01-31_12.parquet", "loans_2027-01-31_14.parquet"),
        ],
    )
    def test_another_number_is_another_place(self, one, another):
        assert undated(one) != undated(another)


class TestAPlaceWithAVariable:
    """Its value makes the place, whatever the name of the environment."""

    @pytest.mark.parametrize("named", [True, False])
    def test_environments_told_apart_by_it_get_every_row_each(self, library, monkeypatch, named):
        for loans in (3, 5):
            library.source(loans)
            for env in ("dev", "prod"):
                monkeypatch.setenv("LAKE", f"lake-{env}")
                library.run("out/{{ env.LAKE }}/loans.parquet", env if named else None)
                assert library.ids(f"out/lake-{env}/loans.parquet") == upto(loans)

    def test_an_environment_that_it_moves_gets_every_row_and_it_is_said(self, library, monkeypatch):
        for loans, lake, said in ((3, "old", ""), (4, "old", ""), (5, "new", "starts_anew!")):
            monkeypatch.setenv("LAKE", lake)
            library.source(loans)
            assert library.run("out/{{ env.LAKE }}/loans.parquet", "prod") == said
        assert library.ids("out/new/loans.parquet") == upto(5)

    def test_a_number_for_each_run_makes_a_place_for_each_and_the_way_out_is_named(
        self, library, monkeypatch
    ):
        for run in (1, 2, 3):
            monkeypatch.setenv("RUN", str(run))
            library.source(run)
            said = library.run("out/run-{{ env.RUN }}/loans.parquet", "prod")
            assert library.ids(f"out/run-{run}/loans.parquet") == upto(run)
        assert said == "starts_anew!" and "written as 2027-01-31" in library.said


class TestBefore08:
    def test_one_position_stays_and_another_place_is_told(self, library):
        library.run(DEV, "dev", version=OLD)
        library.source(4)
        assert library.run(PROD, "prod", version=OLD) == "other_place!"
        assert DEV in library.said and PROD in library.said
        assert library.code == 0
        assert library.ids(PROD) == [4]  # as in every release before
        assert library.places() == []
        # The way the message names.
        library.file_it_names().unlink()
        (library.folder / PROD).unlink()
        library.run(PROD, "prod", version=OLD)
        assert library.ids(PROD) == upto(4)

    def test_it_is_told_each_time_the_place_changes(self, library):
        library.run(DEV, "dev", version=OLD)
        for loans, env, place in ((4, "prod", PROD), (5, "dev", DEV), (6, "prod", PROD)):
            library.source(loans)
            assert library.run(place, env, version=OLD) == "other_place!"
        assert library.run(PROD, "prod", version=OLD) == ""

    def test_a_place_that_was_left_behind_catches_up(self, library):
        """A run that finds no new row takes the position back to the last row of its place, and
        the next one brings what went to the other place alone."""
        library.run(DEV, "dev", version=OLD)
        library.source(4)
        library.run(PROD, "prod", version=OLD)
        for landed in (3, 4):
            library.run(DEV, "dev", version=OLD)
            assert library.ids(DEV) == upto(landed)

    def test_the_same_place_is_told_nothing(self, library):
        for loans in (3, 4, 5):
            library.source(loans)
            assert library.run(BASE, version=OLD) == ""
            library.as_kept_before_0_60()
        assert library.ids(BASE) == upto(5)

    def test_a_path_with_a_date_is_told_nothing(self, library, monkeypatch):
        for day in range(1, 6):
            monkeypatch.setenv("RUN_DATE", f"2027-01-0{day}")
            library.source(day)
            assert library.run(TestAPlaceWithADate.DATED, version=OLD) == ""

    def test_a_number_for_each_run_is_told_until_that_is_plain(self, library, monkeypatch):
        said = []
        for run in range(1, 6):
            # Each run finds a new row: one that finds none says nothing of its place, and which
            # runs did is a matter of the second they start in.
            library.source(run)
            monkeypatch.setenv("RUN", str(run))
            said.append(library.run("out/run-{{ env.RUN }}/loans.parquet", version=OLD))
        assert said == ["", "other_place!", "other_place!", "", ""]

    def test_one_environment_after_another_is_told_each_time(self, library):
        said = [library.run(f"{env}/loans.parquet", env, version=OLD) for env in "abcde"]
        assert said == ["", *["other_place!"] * 4]

    def test_dates_in_another_folder_are_told(self, library, monkeypatch):
        said = []
        for day, lake in ((1, "dev"), (2, "dev"), (3, "dev"), (4, "prod")):
            monkeypatch.setenv("RUN_DATE", f"2027-01-0{day}")
            monkeypatch.setenv("LAKE", lake)
            library.source(day)
            said.append(library.run("{{ env.LAKE }}/{{ env.RUN_DATE }}/x.parquet", version=OLD))
        assert said == ["", "", "", "other_place!"]

    def test_an_empty_place_is_told_when_no_record_is_left(self, library):
        library.run(DEV, version=OLD)
        library.as_kept_before_0_60()
        library.without_records()
        assert library.run(PROD, version=OLD) == "other_place!"
        assert "holds no rows yet" in library.said


class TestOnePlaceInManySpellings:
    """To take one place for two reads everything again and doubles the rows."""

    def _name(self, folder: Path, path: str, place: Optional[Dict[str, str]] = None) -> Any:
        contract = _contract(folder, {**_local(path), **({"location": place} if place else {})})
        if place:
            contract["exposes"][0]["binding"]["platform"] = "aws"
        from fluid_build.build_runners._acquisition_common import build_acquisition_run_context

        ctx = build_acquisition_run_context(contract["builds"][0], contract, folder)
        return runner_mod._place_of_stream(ctx, STREAM)

    @pytest.mark.parametrize("seed", range(12))
    def test_a_file_has_one_name_however_it_is_written(self, tmp_path, seed):
        chance = random.Random(seed)
        names = ["out", "lake", "a b", "über", "x.y"]
        home = tmp_path / "project"
        home.mkdir()
        (home / "linked").symlink_to(home / "out", target_is_directory=True)

        def spelled(parts: List[str]) -> str:
            written = []
            for part in parts[:-1]:
                written += chance.choice([[part], [".", part], [part, "..", part], [part, ""]])
            lead = chance.choice(["", "./", f"{home}/", f"{home}/../project/"])
            text = lead + "/".join([*written, parts[-1]])
            if parts[0] == "out" and written[0] == "out" and chance.random() < 0.5:
                text = text.replace("out", "linked", 1)
            return text

        files = {
            tuple([*(chance.choice(names) for _ in range(chance.randint(1, 3))), f"{n}.parquet"])
            for n in range(6)
        }
        for parts in files:
            (home / Path(*parts)).parent.mkdir(parents=True, exist_ok=True)
        found = {
            parts: {self._name(home, spelled(list(parts))).name for _ in range(8)}
            for parts in files
        }
        assert all(names == {"/".join(parts)} for parts, names in found.items())

    def test_a_project_that_moved_knows_its_places(self, tmp_path, caplog):
        (tmp_path / "here").mkdir()
        library = Library(tmp_path / "here", caplog)
        library.run(BASE)
        (tmp_path / "here").rename(tmp_path / "there")
        moved = Library(tmp_path / "there", caplog)
        moved.source(4)
        assert moved.run(BASE, "prod") == ""
        assert moved.ids(BASE) == upto(4)

    def test_a_link_that_points_elsewhere_now_is_another_place(self, library):
        for name in ("a", "b"):
            (library.folder / "out" / name).mkdir(parents=True)
        link = library.folder / "out" / "current"
        link.symlink_to("a", target_is_directory=True)
        library.run("out/current/loans.parquet", "prod")
        link.unlink()
        link.symlink_to("b", target_is_directory=True)
        library.source(4)
        assert library.run("out/current/loans.parquet", "prod") == "starts_anew!"
        assert library.ids("out/b/loans.parquet") == upto(4)
        assert library.ids("out/a/loans.parquet") == upto(3)

    def test_a_disk_that_reads_names_in_any_case_has_one_file(self, library):
        library.run(BASE)
        if not (library.folder / BASE.upper()).exists():
            pytest.skip("this disk tells names in another case apart")
        library.source(4)
        assert library.run("OUT/Base/loans.parquet", "prod") == ""
        assert library.ids(BASE) == upto(4)

    def test_an_object_has_one_name(self, tmp_path):
        def names(*paths: str) -> Any:
            at = [{"bucket": "shelf", "path": path} for path in paths]
            return {self._name(tmp_path, "", place).name for place in at}

        assert len(names("loans/", "loans", "s3://shelf/loans/", "S3://Shelf/loans/")) == 1
        # A whole URL without a slash at its end is the object itself.
        assert len(names("loans/", "s3://shelf/loans", "Loans/", "loans/x/", "loan/")) == 5

    def test_a_table_is_named_as_its_platform_reads_it(self):
        def name(platform: str, **location: str) -> str:
            return place_of({"platform": platform, "location": location})

        folds = name("snowflake", database="RAW", schema="public", warehouse="a", region="x")
        assert folds == name("snowflake", database="raw", schema="PUBLIC", warehouse="b")
        assert folds != name("snowflake", database="raw", schema="public2")
        # BigQuery tells Loans and loans apart.
        assert name("gcp", dataset="d", table="Loans") != name("gcp", dataset="d", table="loans")
        # Two serverless warehouses can each have the same database.
        serverless = {"database": "d", "schema": "s", "table": "t"}
        assert name("aws", workgroup="a", **serverless) != name("aws", workgroup="b", **serverless)

    @pytest.mark.parametrize("word", ["s3cret", "s3c@s3cret", "s3c/s3cret"])
    def test_a_name_holds_no_credential(self, word):
        location = {
            "host": f"loader:{word}@db.example.org",
            "uri": "https://loader:s3c@s3cret@db.example.org/x?sig=s3cret",  # pragma: allowlist secret
            "table": "loans",
        }
        place = place_of({"platform": "postgres", "location": location})
        assert place == "postgres: host=db.example.org, uri=https://db.example.org/x, table=loans"


class TestPositionFilesThatAreNone:
    @pytest.mark.parametrize("version", [NEW, OLD])
    @pytest.mark.parametrize(
        "text",
        [
            *("[1]", "7", '"x"', "{}", '{"value": 1}', "{", ""),
            *(
                f'{{"stream": "loans", "value": 9, "updated_at": "2027", "place": "{name}"}}'
                for name in (r"a\u0000b", r"a\ud800", "s3://[", "https://x:y")
            ),
        ],
    )
    def test_they_are_passed_over(self, library, text, version):
        library.run(BASE)
        other = library.state / "places" / "prod-0123456789ab" / "cursors" / f"{STREAM}.json"
        other.parent.mkdir(parents=True)
        other.write_text(text, encoding="utf-8")
        library.source(4)
        assert library.run(BASE, "prod", version=version) == ""
        assert library.ids(BASE) == upto(4)

    @pytest.mark.parametrize("text", ["{}", '{"stream": "loans"}', "[1]", "7", "null"])
    def test_before_08_json_without_a_position_stops_the_run(self, library, capsys, text):
        """It ended in a ``KeyError`` in every release. Read as no position, the run would add the
        whole source to the rows that are there."""
        library.run(BASE, version=OLD)
        library.own().write_text(text, encoding="utf-8")
        library.source(4)
        library.run(BASE, version=OLD)
        assert library.code == 1 and library.ids(BASE) == upto(3)
        said = " ".join((capsys.readouterr().out + library.caplog.text).split())
        assert f"cursors/{STREAM}.json beside the contract is damaged" in said
        assert "Nothing was loaded" in said and "delete the file" in said
        assert library.own().read_text(encoding="utf-8") == text

    def test_places_that_cannot_be_listed_are_none(self, library):
        library.run(BASE)
        (library.state / "places").write_text("no folder", encoding="utf-8")
        library.source(4)
        assert library.run(BASE, "prod") == ""
        assert library.ids(BASE) == upto(4)

    def test_a_huge_file_is_not_read(self, library, monkeypatch):
        library.run(BASE)
        monkeypatch.setattr("fluid_build.build_runners._state.MAX_RECORD_BYTES", 10)
        store = FileStateStore(library.folder / ".fluid")
        assert store.positions(PRODUCT, BUILD, STREAM) == []


class _Tables:
    """BigQuery's tables by their name: a load job adds the ids of its file, and a query is the one
    for the greatest id."""

    def __init__(self) -> None:
        self.ids: Dict[str, List[int]] = {}
        self.asked = 0

    def client(self, project: Optional[str] = None) -> Any:
        self.asked += 1
        return SimpleNamespace(
            project=project,
            get_table=self._get,
            load_table_from_file=self._load,
            query=self._query,
        )

    def _get(self, name: str) -> Any:
        if name not in self.ids:
            raise type("NotFound", (Exception,), {"code": 404})(name)
        rows = len(self.ids[name])
        columns = [("id", "INTEGER"), ("town", "STRING")]
        schema = [SimpleNamespace(name=n, field_type=kind) for n, kind in columns]
        return SimpleNamespace(schema=schema, num_rows=rows, streaming_buffer=None, location="EU")

    def _query(self, sql: str, location: Any = None) -> Any:
        ids = self.ids[sql.split("FROM ")[1].split(" AS ")[0].replace("`", "")]
        top = max(ids, default=None)
        row = SimpleNamespace(values=lambda: (top, ids.count(top), 0, len(ids)))
        return SimpleNamespace(result=lambda: [row] if ids else [])

    def _load(self, file: Any, name: str, job_config: Any = None, location: Any = None) -> Any:
        rows = duckdb.connect().read_parquet(file.name)  # 1.5.0 takes no open file
        ids = [row[0] for row in rows.project("id").fetchall()]
        self.ids[name] += ids
        return SimpleNamespace(result=lambda: None, output_rows=len(ids), job_id="job")


@pytest.fixture
def tables(monkeypatch: pytest.MonkeyPatch) -> _Tables:
    monkeypatch.delenv("BIGQUERY_EMULATOR_HOST", raising=False)
    fake = _Tables()
    module = SimpleNamespace(Client=fake.client, LoadJobConfig=lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(_bigquery_load, "_bigquery_module", lambda: module)
    return fake


class TestBigQuery:
    def _table(self, dataset: str) -> Dict[str, Any]:
        place = {"project": "shelf", "dataset": dataset, "table": "loans"}
        return {"platform": "gcp", "format": "bigquery_table", "location": place}

    def test_each_dataset_gets_every_row(self, library, tables):
        tables.ids = {"shelf.dev.loans": [], "shelf.prod.loans": []}
        for loans in (3, 5):
            library.source(loans)
            for env in ("dev", "prod"):
                library.run(self._table(env), env)
                assert library.code == 0
        assert tables.ids == {f"shelf.{env}.loans": upto(5) for env in ("dev", "prod")}

    def test_a_table_with_rows_of_others_goes_on_and_is_told(self, library, tables):
        tables.ids = {"shelf.base.loans": [], "shelf.prod.loans": [1, 2, 3]}
        library.run(self._table("base"))
        library.source(4)
        assert library.run(self._table("prod"), "prod") == "from_the_place!"
        assert tables.ids["shelf.prod.loans"] == upto(4)

    def test_the_record_names_the_table_and_not_the_file_it_came_from(self, library, tables):
        tables.ids = {"shelf.base.loans": []}
        library.run(self._table("base"))
        records = FileStateStore(library.folder / ".fluid").list_runs(PRODUCT, BUILD)
        assert [landing.place for landing in landings(records, STREAM)] == ["shelf.base.loans"]
        library.as_kept_before_0_60()
        library.source(4)
        assert library.run(self._table("base"), "prod") == ""
        assert tables.ids["shelf.base.loans"] == upto(4)

    def test_a_build_that_is_refused_asks_for_no_table(self, library, tables):
        """A position beside the contract must not send the credentials anywhere first."""
        library.run(BASE)
        nowhere = {**self._table("prod"), "location": {"dataset": "prod", "table": "loans"}}
        library.run(nowhere, "prod")
        library.run(self._table("prod"), "prod", streams=["loans", "fines"])
        assert library.code == 1 and tables.asked == 0


class TestAnObjectInABucket:
    """One object is replaced whole, so a run that goes on must not write over rows it lacks."""

    BASE, PROD = "base/", "prod/"

    @pytest.fixture
    def shelf(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
        for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, "shelf"):
            monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", _duckdb_moto.DUMMY_KEY)
            monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _duckdb_moto.DUMMY_KEY)
            yield s3
            for kept in s3.list_objects_v2(Bucket="shelf").get("Contents", []):
                s3.delete_object(Bucket="shelf", Key=kept["Key"])

    def _at(self, key: str) -> Dict[str, Any]:
        place = {"bucket": "shelf", "path": key, "region": "us-east-1"}
        return {"platform": "aws", "format": "parquet", "location": place}

    def _ids(self, s3: Any, path: str, folder: Path) -> List[int]:
        file = folder / "read.parquet"
        s3.download_file("shelf", f"{path}loans.parquet", str(file))
        return sorted(
            r[0] for r in duckdb.connect().read_parquet(str(file)).project("id").fetchall()
        )

    @pytest.mark.emulated
    def test_a_new_object_beside_the_base_gets_every_row(self, library, shelf):
        library.run(self._at(self.BASE))
        assert library.code == 0
        library.source(4)
        assert library.run(self._at(self.PROD), "prod") == "starts_anew"
        assert library.code == 0
        assert self._ids(shelf, self.PROD, library.folder) == upto(4)

    @pytest.mark.emulated
    @pytest.mark.parametrize("listed", [True, False])
    def test_an_object_nobody_can_say_who_wrote_is_not_replaced(
        self, library, shelf, monkeypatch, listed
    ):
        library.run(self._at(self.BASE))
        library.as_kept_before_0_60()
        library.without_records()
        library.source(4)
        if not listed:  # a role that may write to the bucket and not list it
            monkeypatch.setattr(runner_mod, "_list_files", lambda *_a: 1 / 0)
        assert library.run(self._at(self.BASE), "prod") == "not_proven!"
        assert library.code == 1
        assert self._ids(shelf, self.BASE, library.folder) == upto(3)
        assert library.places() == []  # so the next run asks again

    @pytest.mark.emulated
    def test_so_is_one_that_cannot_be_looked_at(self, library, shelf, monkeypatch):
        """Also when every position names another place: this one can hold rows of its own."""
        library.run(self._at(self.PROD), "prod")
        library.run(self._at(self.BASE))
        shutil.rmtree(library.state / "places")
        library.without_records()
        library.source(4)
        monkeypatch.setattr(runner_mod, "_list_files", lambda *_a: 1 / 0)
        assert library.run(self._at(self.BASE)) == "not_proven!"
        assert library.code == 1
        assert self._ids(shelf, self.BASE, library.folder) == upto(3)

    @pytest.mark.emulated
    @pytest.mark.parametrize("version", [NEW, OLD])
    def test_the_object_of_another_date_is_looked_at_first(
        self, library, shelf, monkeypatch, version
    ):
        """Another machine loaded it. Before 0.8 nobody looked, and its rows were replaced."""
        other = library.folder / "loans.parquet"
        duckdb.sql(f"copy (select 99 as id, 'Thun' as town) to '{other}'")
        said = []
        for day in (1, 2, 3):
            if day == 2:
                shelf.upload_file(str(other), "shelf", "base/2027-01-02/loans.parquet")
            library.source(day + 2)
            said.append(library.run(self._at(f"base/2027-01-0{day}/"), version=version))
            said.append(library.code)
        stops = 1 if version == NEW else 0
        assert said == ["", 0, "", stops, "", 0]
        kept = self._ids(shelf, "base/2027-01-02/", library.folder)
        assert kept == ([99] if version == NEW else [4])
        # A role that may write there and not list it goes on: each date has an object of its own.
        monkeypatch.setattr(runner_mod, "_list_files", lambda *_a: 1 / 0)
        library.source(6)
        assert library.run(self._at("base/2027-01-04/"), version=version) == ""
        assert library.code == 0
        assert self._ids(shelf, "base/2027-01-04/", library.folder) == [6]

    @pytest.mark.emulated
    def test_partitions_count_as_rows(self, library, shelf):
        """A Glue table's new files are added beside the ones that are there."""
        binding = self._at("base/loans/")
        binding["location"].update(database="library", table="loans", partitionBy=["town"])
        library.run(binding)
        assert library.code == 0
        library.as_kept_before_0_60()
        library.without_records()
        library.source(4)
        assert library.run(binding, "prod") == "from_the_place!"
        assert library.code == 0
        keys = [kept["Key"] for kept in shelf.list_objects_v2(Bucket="shelf")["Contents"]]
        assert len(keys) == 4 and all(key.startswith("base/loans/town=") for key in keys)


class TestASingerTarget:
    """Nobody looks into the target of a Meltano build, and its record does not name the place."""

    def _settled(self, folder: Path, schema: str, env: Optional[str], version: str = NEW) -> Any:
        binding = {"platform": "snowflake", "location": {"database": "RAW", "schema": schema}}
        store = FileStateStore(folder / ".fluid")
        versioned = {"fluidVersion": version}
        ctx = SimpleNamespace(
            state_store=store, product_id=PRODUCT, build_id=BUILD, contract=versioned, run_id="1"
        )
        with positions_for(env):
            known = settle(ctx, "_singer", Place(place_of(binding)))
        return store, known is not Known.NOTHING

    def _landed(self, store: FileStateStore, at: Any) -> None:
        store.set_cursor(PRODUCT, BUILD, Cursor("_singer", {"at": at}, "2027-01-01T00:00:00Z"))

    def _goes_on_from(self, store: FileStateStore) -> Any:
        kept = store.get_cursor(PRODUCT, BUILD, "_singer")
        return kept and kept.value["at"]

    def test_each_environment_starts_at_the_beginning_once(self, tmp_path):
        for schema in ("DEV", "PROD"):
            store, proven = self._settled(tmp_path, schema, schema.lower())
            assert proven and self._goes_on_from(store) is None
            self._landed(store, schema)
        for schema in ("dev", "PROD"):
            store, proven = self._settled(tmp_path, schema, schema.lower())
            assert proven and self._goes_on_from(store) == schema.upper()

    def test_an_older_position_goes_on_unproven_until_it_is_taken_away(self, tmp_path):
        self._landed(FileStateStore(tmp_path / ".fluid"), 1)
        store, proven = self._settled(tmp_path, "PROD", "prod")
        assert not proven and self._goes_on_from(store) == 1
        self._landed(store, 2)
        store, proven = self._settled(tmp_path, "PROD", "prod")
        assert proven and self._goes_on_from(store) == 2
        # The way the message names: the file alone, not its folder.
        (file,) = (tmp_path / ".fluid").rglob("places/*/cursors/_singer.json")
        file.unlink()
        store, proven = self._settled(tmp_path, "PROD", "prod")
        assert proven and self._goes_on_from(store) is None

    def test_an_older_release_in_between_moves_it_on(self, tmp_path):
        """It reads and writes the position of the build alone. Passed over, the next run loaded
        the rows of the older release again, without a word."""
        own = FileStateStore(tmp_path / ".fluid")
        self._landed(own, 20)
        store, _ = self._settled(tmp_path, "PROD", "prod")
        store.set_cursor(PRODUCT, BUILD, Cursor("_singer", {"at": 40}, "2027-01-02T00:00:00Z"))
        own.set_cursor(PRODUCT, BUILD, Cursor("_singer", {"at": 60}, "2027-01-03T00:00:00Z"))
        store, proven = self._settled(tmp_path, "PROD", "prod")
        assert not proven and self._goes_on_from(store) == 60
        store.set_cursor(PRODUCT, BUILD, Cursor("_singer", {"at": 70}, "2027-01-04T00:00:00Z"))
        store, proven = self._settled(tmp_path, "PROD", "prod")
        assert proven and self._goes_on_from(store) == 70

    def test_a_place_is_found_among_more_than_are_listed(self, tmp_path, monkeypatch):
        """With a place for each run a build gets there. Passed over, the position of a place
        counted as one that was taken away by hand, and the whole source was read again."""
        schemas = [f"RUN{number}" for number in range(6)]
        for schema in schemas:
            store, _ = self._settled(tmp_path, schema, None)
            self._landed(store, schema)
        monkeypatch.setattr(_state, "MAX_PLACES", 1)
        for schema in schemas:
            store, proven = self._settled(tmp_path, schema, None)
            assert proven and self._goes_on_from(store) == schema

    @pytest.mark.parametrize("text", ["", "{", "[]", '{"stream": "_singer"}'])
    def test_a_damaged_position_stops_the_run_and_is_named(self, tmp_path, caplog, text):
        """Read as a missing one, the whole source would be in the target twice."""
        for schema in ("DEV", "PROD"):
            store, _ = self._settled(tmp_path, schema, schema.lower())
            self._landed(store, schema)
        (file,) = (tmp_path / ".fluid").rglob("places/*/cursors/_singer.json")
        file.write_text(text, encoding="utf-8")
        with pytest.raises(UnreadablePosition) as stopped:
            self._settled(tmp_path, "PROD", "prod")
        named = f".fluid/{file.relative_to(tmp_path / '.fluid').as_posix()}"
        said = str(stopped.value)
        assert named in said and "nothing was loaded" in said.lower() and "raw" in said.lower()
        # The other place has its own, and goes on.
        store, proven = self._settled(tmp_path, "DEV", "dev")
        assert proven and self._goes_on_from(store) == "DEV"
        # The one of the build itself, which every release before 0.60.0 kept.
        (own,) = (tmp_path / ".fluid").glob("runs/*/*/cursors/_singer.json")
        own.write_text(text, encoding="utf-8")
        with pytest.raises(UnreadablePosition):
            self._settled(tmp_path, "DEV", "dev")
        caplog.clear()
        if text in ("", "{"):  # before FLUID 0.8 a file that is no JSON counts as none, as ever
            store, _ = self._settled(tmp_path, "DEV", "dev", version="0.7.7")
            assert self._goes_on_from(store) is None
            assert "position.unreadable" in caplog.text and "_singer.json" in caplog.text
        else:  # and one that is JSON stopped the run, with a KeyError
            with pytest.raises(UnreadablePosition, match="(?s)_singer.json.*Nothing was loaded"):
                self._settled(tmp_path, "DEV", "dev", version="0.7.7")

    def test_before_08_a_long_position_is_read_as_ever(self, tmp_path, caplog, monkeypatch):
        """It is only too long for the list of the positions of every place."""
        store, _ = self._settled(tmp_path, "DEV", "dev", version="0.7.7")
        self._landed(store, "DEV")
        monkeypatch.setattr(_state, "MAX_RECORD_BYTES", 10)
        store, _ = self._settled(tmp_path, "DEV", "dev", version="0.7.7")
        assert self._goes_on_from(store) == "DEV" and "unreadable" not in caplog.text


class TestManyHistories:
    """Random runs for three environments that move, with dates, full refreshes, folders
    ``.fluid`` that get lost, and releases before 0.60.0 at the start. Whatever happened: no row
    twice in a table, and none missing there without a word. A table is a place without its
    date."""

    def _run(self, folder: Path, chance: random.Random, said: List[str]) -> None:
        rows: Dict[str, List[int]] = {}  # by place
        told: Dict[str, set] = {}  # by table
        records: List[Dict[str, Any]] = []
        has_records, at = chance.random() < 0.75, {e: "a" for e in (None, "dev", "prod")}
        before, last, day, clock = chance.choice([0, 0, 2, 3]), 3, 1, 0
        for run in range(before + chance.randint(1, 6)):
            last, day, clock = last + chance.randint(0, 2), day + chance.randint(0, 1), clock + 1
            env = chance.choice([None, "dev", "prod"])
            if chance.random() < 0.3:
                at[env] = chance.choice(["a", "b", "dev/", "prod/"])
            place = at[env]
            if place.endswith("/"):  # a date, and now and then one that was loaded already
                place += f"2027-01-{chance.choice([day, day, day, 1]):02}"
            table = place.split("2027")[0]
            if chance.random() < 0.1:
                shutil.rmtree(folder, ignore_errors=True)
                records.clear()
            store = FileStateStore(folder)
            store.list_runs = lambda *_a, **_k: list(records)  # type: ignore[method-assign]
            ctx = SimpleNamespace(
                state_store=store,
                product_id="p",
                build_id="b",
                contract={"fluidVersion": NEW},
                run_id=f"{clock:04}",
            )
            said.clear()
            on_any_date = [name for name in rows if name.split("2027")[0] == table]
            whole = chance.random() < 0.15
            if whole:  # a full refresh replaces the rows of its own date
                for name in on_any_date:
                    rows[name] = []
            there = [i for name in on_any_date for i in rows[name]]
            if run >= before and not whole:
                with positions_for(env):
                    known = settle(ctx, STREAM, Place(place, lambda ids=there: bool(ids)))
                if known in (Known.ROWS_ALONE, Known.REFRESHED):
                    store.go_on_after("p", "b", Cursor(STREAM, max(there), "2027"))
                if known is Known.ROWS_ALONE:
                    said.append("as the runner says it")
            kept = None if whole else store.get_cursor("p", "b", STREAM)
            new = list(range(int(kept.value) + 1 if kept else 1, last + 1))
            assert run < before or not set(new) & set(there), f"twice in {place}"
            rows.setdefault(place, []).extend(new)
            if new and not whole:
                store.set_cursor("p", "b", Cursor(STREAM, last, f"2027-01-01T00:00:{clock:02}Z"))
            missing = set(range(1, last + 1)) - set(there) - set(new)
            if run >= before:
                assert said or missing <= told.get(table, set()), f"missing in {place}"
                told[table] = missing
            if run >= before or has_records:
                mode = "full_refresh" if whole else "incremental_append"
                landed = {"landed": {"destinations": {STREAM: place}, "mode": mode}}
                result = [{"name": STREAM, "state": "succeeded"}]
                began = f"2027-01-01T00:00:{clock:02}Z"
                record = {"run_id": f"{clock:04}", "started_at": began}
                records.insert(0, {**record, "facets": landed, "streams": result})

    @pytest.mark.parametrize("seed", range(4))
    def test_no_row_is_lost_without_a_word_and_none_comes_twice(self, tmp_path, caplog, seed):
        chance, said = random.Random(seed), []

        class Ear(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                said.append(record.getMessage())

        ear, log = Ear(logging.WARNING), logging.getLogger("fluid.build_runners._position")
        log.addHandler(ear)
        try:
            for history in range(60):
                self._run(tmp_path / str(history), chance, said)
        finally:
            log.removeHandler(ear)


def test_fluid_apply_loads_each_environment(library, monkeypatch):
    """The whole way: the overlay files, ``--env`` and the build phase of ``fluid apply``."""
    monkeypatch.chdir(library.folder)
    (library.folder / "pyproject.toml").touch()
    (library.folder / "overlays").mkdir()
    (library.folder / "contract.fluid.yaml").write_text(
        json.dumps(_contract(library.folder, BASE)), encoding="utf-8"
    )
    for env, place in (("dev", DEV), ("prod", PROD)):
        overlay = {"exposes": [{"exposeId": "loans", "binding": {"location": {"path": place}}}]}
        (library.folder / "overlays" / f"{env}.json").write_text(json.dumps(overlay))
    for loans in (3, 4):
        library.source(loans)
        for env in ("dev", "prod"):
            argv = ["apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes"]
            assert main([*argv, "--env", env]) == 0
    assert library.ids(DEV) == library.ids(PROD) == upto(4)
    assert library.ids(BASE) is None
