# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An incremental load into a place that holds rows, when no position is kept for them.

That is so after a full refresh, and where the folder ``.fluid`` is not kept from one run to the
next. The run read the whole source and added every row a second time, with success. Now it says
so, and from FLUID 0.8 on it goes on after the greatest value in the place, or stops.

BigQuery is a stand-in in this process and S3 is moto: no account and no network.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Sequence, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners import _bigquery_load, _state  # noqa: E402
from fluid_build.build_runners.duckdb import _rows_alone  # noqa: E402
from fluid_build.build_runners.duckdb import runner as runner_mod  # noqa: E402
from tests.build_runners import _duckdb_moto  # noqa: E402
from tests.build_runners.test_position_belongs_to_its_place import (  # noqa: E402
    BASE,
    NEW,
    OLD,
    PRODUCT,
    Library,
    _contract,
    _local,
    _Tables,
    upto,
)

FULL = "full_refresh"


@pytest.fixture
def library(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> Library:
    return Library(tmp_path, caplog)


def _lose_the_state(library: Library) -> None:
    shutil.rmtree(library.folder / ".fluid")


class TestEachRowComesOnce:
    def test_a_full_refresh_first(self, library):
        library.run(BASE, mode=FULL)
        for loans, said in ((4, "from_the_place"), (5, "")):
            library.source(loans)
            assert library.run(BASE) == said
            assert library.ids(BASE) == upto(loans)

    def test_a_full_refresh_between_two_runs(self, library):
        library.run(BASE)
        library.source(5)
        library.run(BASE, mode=FULL)
        library.source(6)
        assert library.run(BASE, "prod") == "from_the_place"
        assert library.ids(BASE) == upto(6)
        assert library.run(BASE, "prod") == ""

    def test_a_full_refresh_after_a_position_of_a_release_before(self, library):
        library.run(BASE, version=OLD)
        library.as_kept_before_0_60()
        library.source(5)
        library.run(BASE, version=OLD, mode=FULL)
        library.source(6)
        assert library.run(BASE) == "from_the_place"
        assert library.ids(BASE) == upto(6)

    def test_a_full_refresh_after_rows_left_the_source(self, library):
        """The position was ahead of the rows, and the next ones were left out."""
        library.source(5)
        library.run(BASE)
        library.source(3)
        library.run(BASE, mode=FULL)
        library.source(4)
        assert library.run(BASE) == "from_the_place"
        assert library.ids(BASE) == upto(4)

    def test_a_folder_that_is_lost_after_each_run(self, library):
        """It is a warning then: the rows could be somebody else's."""
        said = []
        for loans in (3, 4, 4, 6):
            library.source(loans)
            said.append(library.run(BASE))
            assert library.ids(BASE) == upto(loans)
            _lose_the_state(library)
        assert said == ["", *["from_the_place!"] * 3]

    def test_a_full_refresh_of_another_place_changes_nothing(self, library):
        library.run(BASE)
        library.run("out/other.parquet", "other", mode=FULL)
        library.source(4)
        assert library.run(BASE) == ""
        assert library.ids(BASE) == upto(4)

    @pytest.mark.parametrize("sink", ["csv", "json"])
    def test_the_other_formats(self, library, sink):
        place = {**_local(f"out/loans.{sink}"), "format": sink}
        for loans, mode in ((3, FULL), (5, "incremental_append")):
            library.source(loans)
            contract = _contract(library.folder, place, mode=mode)
            contract["builds"][0]["properties"]["sink"]["format"] = sink
            library.run_contract(contract)
        rows = duckdb.sql(f"select id from '{library.folder}/out/loans.{sink}'").fetchall()
        assert sorted(row[0] for row in rows) == upto(5)

    def test_a_file_without_rows_gets_all(self, library):
        file = library.folder / BASE
        file.parent.mkdir(parents=True)
        duckdb.sql(f"copy (select 1 as id, 'x' as town where false) to '{file}'")
        assert library.run(BASE) == ""
        assert library.ids(BASE) == upto(3)

    def test_late_rows_in_the_file_beside_it_count(self, library, monkeypatch):
        """They are landed too, and can be the newest."""
        monkeypatch.setattr(runner_mod, "_late_split_plan", lambda _ctx: ("seen", 60.0))
        files = {BASE: (1, 2), "out/base/loans__late_events.parquet": (5,)}
        for name, ids in files.items():
            file = library.folder / name
            file.parent.mkdir(parents=True, exist_ok=True)
            values = ", ".join(f"({i})" for i in ids)
            duckdb.sql(f"copy (select * from (values {values}) as t(id)) to '{file}'")
        from fluid_build.build_runners._acquisition_common import build_acquisition_run_context

        contract = _contract(library.folder, BASE)
        ctx = build_acquisition_run_context(contract["builds"][0], contract, library.folder)
        assert _rows_alone._greatest(ctx, "loans", "id").value == 5


class TestAPlaceWithADate:
    DAY = "out/2027-01-0{}/loans.parquet"

    def test_the_rows_of_every_date_count(self, library):
        """Each new date got the whole source again."""
        for day in (1, 2, 3):
            library.source(day + 1)
            said = library.run(self.DAY.format(day))
            _lose_the_state(library)
        assert said == "from_the_place!"
        assert [library.ids(self.DAY.format(day)) for day in (1, 2, 3)] == [[1, 2], [3], [4]]

    def test_a_full_refresh_on_another_date(self, library):
        library.source(1)
        library.run(self.DAY.format(1))
        library.source(3)
        library.run(self.DAY.format(2), mode=FULL)
        library.source(4)
        assert library.run(self.DAY.format(3)) == "from_the_place"
        assert library.ids(self.DAY.format(3)) == [4]

    def test_another_folder_beside_it_does_not_count(self, library):
        library.run("out/prod/loans.parquet", "prod")
        _lose_the_state(library)
        assert library.run(self.DAY.format(1)) == ""
        assert library.ids(self.DAY.format(1)) == upto(3)


def _rows(library: Library, rows: Sequence[Tuple[Any, str]]) -> None:
    text = "".join(f"{loan},{town}\n" for loan, town in rows)
    (library.folder / "loans.csv").write_text("id,town\n" + text, encoding="utf-8")


def _typed(library: Library, kind: str, **source: Any) -> Dict[str, Any]:
    contract = _contract(library.folder, BASE, **source)
    contract["exposes"][0]["contract"]["schema"][0]["type"] = kind
    return contract


class TestTheGreatestValue:
    def test_rows_that_share_it_are_left_out_and_counted(self, library):
        """Some of them can be there. Which ones, nobody can tell."""
        _rows(library, [(1, "Bern"), (2, "Chur")])
        library.run(BASE, mode=FULL)
        _rows(library, [(1, "Bern"), (2, "Chur"), (2, "Genf"), (3, "Zug")])
        assert library.run(BASE) == "from_the_place"
        (shared,) = library.shared
        assert "the source has 2 rows with the greatest id of the place, and the place has 1" in (
            shared
        )
        assert library.ids(BASE) == [1, 2, 3]
        # The way the message names.
        library.said = shared
        library.go_the_way_it_names(BASE)
        library.run(BASE)
        assert library.ids(BASE) == [1, 2, 2, 3]

    @pytest.mark.parametrize(
        ("kind", "first", "more"),
        [
            ("timestamp", ["2027-01-01 10:00:00", "2027-01-02 23:30:00"], "2027-01-02 23:30:01"),
            ("date", ["2027-01-01", "2027-01-02"], "2027-01-03"),
            ("string", ["A1", "A2"], "A3"),
            ("decimal(12,2)", ["1.10", "1.20"], "1.21"),
        ],
    )
    def test_it_is_compared_as_the_type_it_has(self, library, kind, first, more):
        _rows(library, [(value, "Bern") for value in first])
        library.run_contract(_typed(library, kind, mode=FULL))
        _rows(library, [(value, "Bern") for value in [*first, more]])
        assert library.run_contract(_typed(library, kind)) == "from_the_place"
        assert len(library.ids(BASE)) == 3

    @pytest.mark.parametrize(
        ("there", "now", "first", "more", "why"),
        [
            pytest.param("varchar", "string", "7", "12", "text that holds numbers", id="text"),
            pytest.param(
                *("date", "timestamp", "2027-01-01", "2027-01-02 08:00:00"),
                "DATE there and TIMESTAMP in the source",
                id="a day for a time",
            ),
            pytest.param("double", "bigint", "7", "12", "DOUBLE there", id="a rounded number"),
        ],
    )
    def test_one_that_says_nothing_stops_the_run(self, library, there, now, first, more, why):
        file = library.folder / BASE
        file.parent.mkdir(parents=True)
        duckdb.sql(f"copy (select '{first}'::{there} as id, 'Bern' as town) to '{file}'")
        kept = file.read_bytes()
        _rows(
            library,
            [(first if now != "timestamp" else f"{first} 07:00:00", "Bern"), (more, "Chur")],
        )
        library.run_contract(_typed(library, now))
        assert library.code == 1
        assert why in library.caplog.text and ".fluid" in library.caplog.text
        assert first not in library.caplog.text.split("position:")[1].split("\n")[0]
        assert file.read_bytes() == kept
        if now != "string":  # text that holds numbers is refused as a cursor anyway
            # The way the message names.
            file.unlink()
            library.run_contract(_typed(library, now))
            assert library.code == 0 and len(library.ids(BASE)) == 2

    def test_a_place_without_the_column_stops_it_too(self, library):
        file = library.folder / BASE
        file.parent.mkdir(parents=True)
        duckdb.sql(f"copy (select 'Bern' as town) to '{file}'")
        library.run(BASE)
        assert library.code == 1 and "no column 'id'" in library.caplog.text

    def test_one_stream_that_stops_is_named_before_anything_is_written(self, monkeypatch):
        seen: List[str] = []

        def taken(_con: Any, _ctx: Any, stream: str, _refreshed: bool) -> None:
            seen.append(stream)
            if stream == "fines":
                raise _rows_alone.NoOrder("a reason")

        monkeypatch.setattr(_rows_alone, "_take_position", taken)
        ctx = SimpleNamespace(source=SimpleNamespace(cursor_field="id"))
        said = _rows_alone.take_positions(None, ctx, ["loans", "fines"])
        assert seen == ["loans", "fines"] and "'fines'" in said and "a reason" in said


class _Branches:
    """Two builds of one contract that fill one file, each from a source of its own. The greatest
    id in the file is the one of ``load``."""

    def __init__(self, library: Library, binding: Any = BASE, version: str = NEW) -> None:
        self.library = library
        self.contract = _contract(library.folder, binding, version)
        west = copy.deepcopy(self.contract["builds"][0])
        west["id"] = "west"
        west["properties"]["source"]["connection"]["uri"] = str(library.folder / "west.csv")
        self.contract["builds"].append(west)
        self.rows = {"load": [1, 2, 3, 10], "west": [4, 5, 6]}

    def run(self, build: str, *more: int, mode: str = "incremental_append") -> str:
        self.rows[build] += more
        file = {"load": "loans.csv", "west": "west.csv"}[build]
        rows = "".join(f"{number},Bern\n" for number in self.rows[build])
        (self.library.folder / file).write_text("id,town\n" + rows, encoding="utf-8")
        index = ["load", "west"].index(build)
        contract = copy.deepcopy(self.contract)
        contract["builds"][index]["properties"]["source"]["mode"] = mode
        return self.library.run_contract(contract, build=index)

    def every_row(self) -> List[int]:
        return sorted(self.rows["load"] + self.rows["west"])

    def start_anew(self) -> None:
        """The way the message names."""
        way = self.library.caplog.text.rpartition("empty it")[2]
        assert "run each of these builds again: " in way
        if "delete the folders " in way:
            named = way.split("delete the folders ")[1].split(" beside")[0]
            for folder in named.replace(" and ", ", ").split(", "):
                assert folder.startswith(".fluid/runs/") and folder.count("/") == 3
                shutil.rmtree(self.library.folder / folder, ignore_errors=True)
        (self.library.folder / BASE).unlink()


@pytest.mark.parametrize("version", [NEW, OLD])
class TestBuildsThatFillOnePlace:
    def test_each_row_of_both_comes_once(self, library, version):
        """The rows that are there when the second one loads for the first time are not its own.
        With a position after the greatest of them, its rows with lower ids never came."""
        branches = _Branches(library, version=version)
        assert branches.run("load") == ""
        assert branches.run("west") == "first_beside!"  # nothing shows that it is the first one
        assert f".fluid/runs/{PRODUCT}/west was lost, they come twice" in library.said
        assert library.ids(BASE) == branches.every_row()
        for build, more in (("load", 11), ("west", 7), ("west", 20), ("load", 12)):
            assert branches.run(build, more) == ""
            assert library.code == 0 and library.ids(BASE) == branches.every_row()

    def test_the_rows_of_another_product_are_named(self, library, version):
        """It can be this product under the id that it had before, and then they come twice."""
        branches = _Branches(library, version=version)
        branches.run("load")
        branches.contract["id"] = "library.returns"
        assert branches.run("west") == "first_beside!"
        assert f"came from {PRODUCT}/load" in library.said
        assert library.ids(BASE) == branches.every_row()
        assert branches.run("west", 7) == ""
        assert library.ids(BASE) == branches.every_row()

    @pytest.mark.parametrize("order", [("load", "west"), ("west", "load")])
    def test_without_the_state_the_way_that_is_named_brings_each_row_once(
        self, library, version, order
    ):
        """To empty the place for one of them would take the rows of the other away."""
        branches = _Branches(library, version=version)
        for build in order:
            branches.run(build)
        _lose_the_state(library)
        kept = (library.folder / BASE).read_bytes()
        said = branches.run("west", 7)
        text = library.caplog.text
        assert "west" in text and "load fills" in text
        if version == NEW:  # nothing is kept, so there is nothing to delete
            assert library.code == 1 and (library.folder / BASE).read_bytes() == kept
            assert "empty it and run each of these builds again: west and load." in text
        else:  # as before, with a warning; the run leaves a position
            assert f".fluid/runs/{PRODUCT}/west and .fluid/runs/{PRODUCT}/load" in text
            assert library.code == 0 and said == "none_kept!"
            assert library.ids(BASE).count(4) == 2
        branches.start_anew()
        for build in order:
            branches.run(build)
            assert library.code == 0
        assert library.ids(BASE) == branches.every_row()


class TestBuildsThatFillOnePlaceFrom08:
    def test_after_a_full_refresh_the_rows_are_its_own(self, library):
        branches = _Branches(library)
        branches.run("load")
        branches.run("west", mode=FULL)  # takes the rows of the other one away, as ever
        assert branches.run("west", 7) == "from_the_place"
        assert library.ids(BASE) == [4, 5, 6, 7]

    def test_but_not_when_the_other_one_has_landed_since(self, library):
        branches = _Branches(library)
        branches.run("west", mode=FULL)
        branches.run("load")
        kept = (library.folder / BASE).read_bytes()
        branches.run("west", 7)
        assert library.code == 1 and (library.folder / BASE).read_bytes() == kept
        branches.start_anew()
        for build in ("load", "west"):
            branches.run(build)
        assert library.ids(BASE) == branches.every_row()

    def test_a_build_with_a_new_name_goes_on_after_its_rows(self, library):
        contract = _contract(library.folder, BASE)
        library.run_contract(contract)
        contract["builds"][0]["id"] = "load_of_loans"
        library.source(5)
        assert library.run_contract(contract) == "from_the_place!"
        assert library.ids(BASE) == upto(5)

    def test_with_another_one_beside_it_the_run_stops(self, library):
        """The rows can be its own or the other one's."""
        branches = _Branches(library)
        branches.run("load")
        branches.run("west")
        branches.contract["builds"][1]["id"] = "west_of_the_river"
        kept = (library.folder / BASE).read_bytes()
        branches.run("west", 7)
        assert library.code == 1 and (library.folder / BASE).read_bytes() == kept
        assert "load fills the place too" in library.caplog.text

    def test_one_that_writes_to_a_file_of_its_own_is_not_beside(self, library):
        """Two streams go to a file each, whatever the output names."""
        contract = _contract(library.folder, BASE)
        contract["builds"].append(copy.deepcopy(contract["builds"][0]))
        contract["builds"][1]["id"] = "west"
        contract["builds"][1]["properties"]["source"]["streams"] = ["a.csv", "b.csv"]
        library.run_contract(contract)
        _lose_the_state(library)
        library.source(4)
        assert library.run_contract(contract) == "from_the_place!"
        assert library.ids(BASE) == upto(4)


@pytest.mark.parametrize("version", [NEW, OLD])
class TestARunThatFindsNoRow:
    """It has landed none, and its record says so: what is in the place is another build's. The
    greatest value there was kept as its position, and its rows with lower values never came."""

    @pytest.mark.parametrize("order", [("load", "west"), ("west", "load")])
    def test_the_rows_that_come_later_are_loaded(self, library, version, order):
        branches = _Branches(library, version=version)
        branches.rows["load"] = []
        for build in order:
            branches.run(build)
        assert branches.run("load", 1, 2) == "first_beside" and library.code == 0
        assert library.ids(BASE) == branches.every_row()
        assert branches.run("load", 3) == "" and branches.run("west", 20) == ""
        assert library.ids(BASE) == branches.every_row()

    @pytest.mark.parametrize("apart", ["output", "product"])
    def test_also_where_the_contract_does_not_say_who_writes_there(self, library, version, apart):
        """Another output with the same path, or another product in the same folder."""
        branches = _Branches(library, version=version)
        branches.rows["load"] = []
        other = copy.deepcopy(branches.contract["exposes"][0])
        other["exposeId"] = "returns"
        if apart == "output":
            branches.contract["exposes"].append(other)
            branches.contract["builds"][1]["outputs"] = ["returns"]
        branches.run("west")
        if apart == "product":
            branches.contract["id"] = "library.returns"
        branches.run("load")
        assert branches.run("load", 1, 2).startswith("first_beside") and library.code == 0
        assert library.ids(BASE) == branches.every_row()
        assert branches.run("load", 3) == ""
        assert library.ids(BASE) == branches.every_row()


@pytest.mark.parametrize("version", [NEW, OLD])
class TestWhoseRowsAreThere:
    def test_rows_that_no_record_explains_can_be_its_own(self, library, version):
        """The state of one build alone is gone. Its rows were taken for the other one's."""
        branches = _Branches(library, version=version)
        branches.run("load")
        branches.run("west")
        shutil.rmtree(library.folder / f".fluid/runs/{PRODUCT}/west")
        kept = (library.folder / BASE).read_bytes()
        said = branches.run("west", 7)
        if version == NEW:
            assert library.code == 1 and (library.folder / BASE).read_bytes() == kept
        else:
            assert library.code == 0 and said == "none_kept!"
        branches.start_anew()
        for build in ("load", "west"):
            branches.run(build)
        assert library.ids(BASE) == branches.every_row()

    def test_without_the_state_where_two_outputs_name_one_path(self, library, version):
        """The contract does say who writes there: the other output has the same path."""
        branches = _Branches(library, version=version)
        other = copy.deepcopy(branches.contract["exposes"][0])
        other["exposeId"] = "returns"
        other["binding"]["location"]["path"] = f"./{BASE}"
        branches.contract["exposes"].append(other)
        branches.contract["builds"][1]["outputs"] = ["returns"]
        branches.run("load")
        branches.run("west")
        _lose_the_state(library)
        kept = (library.folder / BASE).read_bytes()
        said = branches.run("west")
        if version == NEW:
            assert library.code == 1 and (library.folder / BASE).read_bytes() == kept
        else:
            assert library.code == 0 and said == "none_kept!"
        assert "load fills the place too" in library.caplog.text

    def test_late_rows_of_the_other_one_are_counted(self, library, version):
        """Its run counts them before it splits them off into the file beside the place."""
        branches = _Branches(library, version=version)
        for build in branches.contract["builds"]:
            build["properties"]["source"]["reader"]["columns"] = None
        seen = {"name": "event_time", "type": "timestamp"}
        branches.contract["exposes"][0]["contract"]["schema"].append(seen)
        source = branches.contract["builds"][1]["properties"]["source"]
        source["watermark"] = {"strategy": "high_water_mark", "allowedLateness": "PT1H"}
        for build in branches.contract["builds"]:
            del build["properties"]["source"]["reader"]["columns"]
        west = "id,town,event_time\n4,Bern,2026-01-01 12:00:00\n5,Bern,2026-01-01 09:00:00\n"
        load = "id,town,event_time\n1,Bern,2026-01-01 12:00:00\n2,Bern,2026-01-01 12:30:00\n"
        (library.folder / "west.csv").write_text(west, encoding="utf-8")
        (library.folder / "loans.csv").write_text(load, encoding="utf-8")
        for index in (1, 0):
            library.run_contract(branches.contract, build=index)
            assert library.code == 0
        late = BASE.replace(".parquet", "__late_events.parquet")
        assert (library.ids(BASE), library.ids(late)) == ([1, 2, 4], [5])
        shutil.rmtree(library.folder / f".fluid/runs/{PRODUCT}/load")
        said = library.run_contract(branches.contract)
        if version == NEW:
            assert library.code == 1 and library.ids(BASE) == [1, 2, 4]
        else:
            assert library.code == 0 and said == "none_kept!"

    def test_a_full_refresh_into_the_one_file_of_a_date(self, library, version):
        """On other dates there can be rows of this build still, so it is told and no more."""
        dated = "out/2027-01-31/loans.parquet"
        branches = _Branches(library, dated, version)
        branches.run("load")
        branches.run("west")
        branches.run("load", mode=FULL)
        assert branches.run("west", 7) == "replaced_since!" and library.code == 0
        assert "full refresh of load" in library.said
        assert branches.run("west", 8) == ""

    def test_a_full_refresh_of_the_other_one_takes_them_away(self, library, version):
        branches = _Branches(library, version=version)
        branches.run("load")
        branches.run("west")
        branches.run("load", mode=FULL)
        assert library.ids(BASE) == branches.rows["load"]
        said = branches.run("west", 7)
        assert library.code == 0
        if version == OLD:  # the one position goes on, as ever, now with a word
            assert said == "replaced_since!" and "full refresh of load" in library.said
            branches.start_anew()
            for build in ("load", "west"):
                branches.run(build)
        else:
            assert said == "first_beside"
        assert library.ids(BASE) == branches.every_row()
        assert branches.run("west", 8) == ""
        assert library.ids(BASE) == branches.every_row()

    def test_a_run_with_a_position_reads_only_the_newer_records(
        self, library, version, monkeypatch
    ):
        """A build that runs each hour has thousands of them."""
        branches = _Branches(library, version=version)
        for _ in range(3):
            branches.run("load")
            branches.run("west")
        read: List[str] = []
        real = _state._read_json

        def noted(path: Path) -> Any:
            read.append(path.parent.parent.name)
            return real(path)

        monkeypatch.setattr(_state, "_read_json", noted)
        branches.run("load", 11)
        assert read.count("west") <= 1 and library.ids(BASE) == branches.every_row()

    def test_a_position_that_an_older_release_took_from_every_row(self, library, version):
        """Two builds ran with a release that took the greatest value of the whole file."""
        branches = _Branches(library, version=version)
        branches.run("west")
        library.state = library.folder / f".fluid/runs/{PRODUCT}/load"
        branches.run("load")
        library.as_kept_before_0_60()
        kept = (library.folder / BASE).read_bytes()
        said = [branches.run("load"), branches.run("load", 7), branches.run("load", 11)]
        assert "where the rows of west are too" in library.caplog.text
        if version == NEW:
            assert library.code == 1 and (library.folder / BASE).read_bytes() == kept
        else:  # in each run, until the position is the one of a row of its own
            assert said == ["of_every_build!"] * 3 and library.code == 0
            assert branches.run("load", 12) == ""
            assert 7 not in library.ids(BASE) and 12 in library.ids(BASE)
            branches.run("load")
            library.as_kept_before_0_60()
            branches.run("load")
        branches.start_anew()
        for build in ("load", "west"):
            branches.run(build)
        assert library.ids(BASE) == branches.every_row()


class TestTwoPlacesOfTwoBuilds:
    """Each environment has a place of its own, and the folder of a build holds the state of all."""

    def _go(self, library: Library, branches: _Branches, place: str) -> List[int]:
        codes = []
        branches.contract["exposes"][0]["binding"]["location"]["path"] = place
        for build in ("load", "west"):
            branches.run(build)
            codes.append(library.code)
        return codes

    def test_the_way_out_of_one_leaves_the_other_alone(self, library):
        """It deleted the positions of every place, and so the other one stopped again."""
        branches = _Branches(library)
        places = ("out/dev/loans.parquet", "out/prod/loans.parquet")
        for place in places:
            assert self._go(library, branches, place) == [0, 0]
        _lose_the_state(library)
        for place in places:
            assert self._go(library, branches, place) == [1, 1]
            assert "Else empty it and run each of these builds again: west and load." in (
                library.caplog.text
            )
            (library.folder / place).unlink()
            assert self._go(library, branches, place) == [0, 0]
        for place in places * 2:
            assert self._go(library, branches, place) == [0, 0]
            assert library.ids(place) == branches.every_row()

    def test_a_way_out_that_deletes_the_positions_of_another_place_says_so(self, library):
        branches = _Branches(library)
        dev, prod = "out/dev/loans.parquet", "out/prod/loans.parquet"
        for place in (dev, prod):
            self._go(library, branches, place)
        shutil.rmtree(library.folder / f".fluid/runs/{PRODUCT}/west")
        branches.run("west")
        assert library.code == 1
        assert f"These folders hold the positions of {dev} too: empty that as well" in (
            library.caplog.text
        )


class TestABuildThatTheContractHasNoMore:
    """Its rows can be the ones of this build under the name that it had before, or not."""

    def _stopped(self, library: Library) -> Tuple[_Branches, Dict[str, Any]]:
        branches = _Branches(library)
        branches.run("load")
        branches.run("west")
        contract = copy.deepcopy(branches.contract)
        contract["builds"][1]["id"] = "river"
        kept = (library.folder / BASE).read_bytes()
        library.run_contract(contract, build=1)
        assert library.code == 1 and (library.folder / BASE).read_bytes() == kept
        assert "The contract has no build west any more" in library.caplog.text
        return branches, contract

    def _moves(self, library: Library, first: str) -> None:
        """Follow the message from ``first`` on: ``delete``, ``rename`` or ``move``."""
        text = library.caplog.text.split(first, 1)[1].split("run again", 1)[0]
        words = text.replace(",", " ").split()
        state = library.folder
        named = [word for word in words if word.startswith(".fluid/runs/")]
        if first == "under a new name":
            gone, before, after = named
            shutil.rmtree(state / gone)
        else:
            before, after = named
        assert (state / before).is_dir() and not (state / after).exists()
        (state / after).parent.mkdir(exist_ok=True)
        (state / before).rename(state / after)

    def test_a_new_name_takes_the_folder_along(self, library):
        branches, contract = self._stopped(library)
        self._moves(library, "under a new name")
        (library.folder / "west.csv").write_text(
            "id,town\n" + "".join(f"{n},Bern\n" for n in (4, 5, 6, 7)), encoding="utf-8"
        )
        assert library.run_contract(contract, build=1) == "" and library.code == 0
        assert library.ids(BASE) == sorted([*branches.rows["load"], 4, 5, 6, 7])

    def test_another_build_reads_its_whole_source(self, library):
        branches, contract = self._stopped(library)
        self._moves(library, "never had another name")
        (library.folder / "west.csv").write_text("id,town\n2,Bern\n8,Bern\n", encoding="utf-8")
        assert library.run_contract(contract, build=1) == "first_beside!" and library.code == 0
        assert library.ids(BASE) == sorted([*branches.every_row(), 2, 8])
        assert library.run_contract(contract, build=1) == "" and library.code == 0
        # A way out that is named later does not ask to run the one that is gone.
        shutil.rmtree(library.folder / f".fluid/runs/{PRODUCT}/river/cursors")
        library.run_contract(contract, build=1)
        assert library.code == 1
        assert "run each of these builds again: river and load. Each" in library.caplog.text
        assert "The rows of west do not come back." in library.caplog.text

    def test_two_new_names_in_one_change(self, library):
        """Each of the old ones can be this one."""
        branches = _Branches(library)
        branches.run("load")
        branches.run("west")
        contract = copy.deepcopy(branches.contract)
        for build, name in zip(contract["builds"], ("loans", "river"), strict=True):
            build["id"] = name
        library.source(0)
        (library.folder / "loans.csv").write_text("id,town\n11,Bern\n", encoding="utf-8")
        for index, (before, now) in enumerate((("load", "loans"), ("west", "river"))):
            library.run_contract(contract, build=index)
            if index == 0:
                assert library.code == 1
                text = library.caplog.text
                assert "If this build is load or west under a new name" in text
                assert f"/{PRODUCT}/load or .fluid/runs/{PRODUCT}/west, the one it was," in text
            state = library.folder / ".fluid" / "runs" / PRODUCT
            shutil.rmtree(state / now, ignore_errors=True)
            (state / before).rename(state / now)
            assert library.run_contract(contract, build=index) == "" and library.code == 0
        assert library.ids(BASE) == [1, 2, 3, 4, 5, 6, 10, 11]


class TestBefore08:
    """One position and every row, as before: only the warning is new."""

    def test_a_lost_folder(self, library):
        assert library.run(BASE, version=OLD) == ""
        _lose_the_state(library)
        library.source(4)
        assert library.run(BASE, version=OLD) == "none_kept!"
        assert library.code == 0
        assert ".fluid" in library.said and "twice" in library.said
        assert library.ids(BASE) == [1, 1, 2, 2, 3, 3, 4]

    def test_a_full_refresh_between_two_runs(self, library):
        library.run(BASE, version=OLD)
        library.source(5)
        library.run(BASE, version=OLD, mode=FULL)
        library.source(6)
        assert library.run(BASE, version=OLD) == "refreshed_since!"
        assert library.ids(BASE) == [1, 2, 3, 4, 4, 5, 5, 6]
        # The way the message names.
        library.file_it_names().unlink()
        (library.folder / BASE).unlink()
        assert library.run(BASE, version=OLD) == ""
        assert library.ids(BASE) == upto(6)

    def test_the_first_load_is_told_nothing(self, library):
        assert library.run(BASE, version=OLD) == ""
        library.source(4)
        assert library.run(BASE, version=OLD) == ""


@pytest.mark.parametrize("version", [NEW, OLD])
def test_a_place_that_cannot_be_looked_at_is_told(library, monkeypatch, version):
    """Most first loads are right, so this one goes on."""
    monkeypatch.setattr(_rows_alone, "holds_rows", lambda *_a: None)
    assert library.run(BASE, version=version) == "none_kept!"
    assert library.code == 0 and library.ids(BASE) == upto(3)


class TestBigQuery:
    TABLE = {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "shelf", "dataset": "base", "table": "loans"},
    }

    @pytest.fixture
    def tables(self, monkeypatch: pytest.MonkeyPatch) -> _Tables:
        monkeypatch.delenv("BIGQUERY_EMULATOR_HOST", raising=False)
        fake = _Tables()
        config = SimpleNamespace
        module = SimpleNamespace(Client=fake.client, LoadJobConfig=lambda **kw: config(**kw))
        monkeypatch.setattr(_bigquery_load, "_bigquery_module", lambda: module)
        fake.ids = {"shelf.base.loans": []}
        return fake

    def test_a_lost_folder(self, library, tables):
        for loans, said in ((3, ""), (5, "from_the_place!"), (6, "from_the_place!")):
            library.source(loans)
            assert library.run(self.TABLE) == said
            assert library.code == 0
            assert tables.ids["shelf.base.loans"] == upto(loans)
            _lose_the_state(library)

    @pytest.mark.parametrize("version", [NEW, OLD])
    def test_two_builds_fill_one_table(self, library, tables, version):
        branches = _Branches(library, self.TABLE, version)
        said = [branches.run("load"), branches.run("west"), branches.run("west", 7)]
        assert said == ["", "first_beside!", ""]
        assert sorted(tables.ids["shelf.base.loans"]) == branches.every_row()

    def test_before_0_8(self, library, tables):
        tables.ids["shelf.base.loans"] = upto(3)
        assert library.run(self.TABLE, version=OLD) == "none_kept!"
        assert tables.ids["shelf.base.loans"] == upto(3) * 2

    def test_the_question(self, tables, monkeypatch):
        asked = []
        monkeypatch.setattr(
            tables, "_query", lambda sql, location=None: asked.append(sql) or _Answer((1, 1, 0, 1))
        )
        target = {"project": "shelf", "dataset": "base", "table": "loans"}
        assert _bigquery_load.greatest_value(target, "ID") == (1, "INTEGER", 1, 0, 1)
        # One pass over the column. A scalar subquery for each number failed on real BigQuery.
        assert asked == [
            "SELECT g.value, COUNTIF(r.`id` = g.value), 0, COUNT(*) FROM `shelf`.`base`.`loans` AS r "
            "CROSS JOIN (SELECT MAX(`id`) AS value FROM `shelf`.`base`.`loans`) AS g "
            "GROUP BY g.value"
        ]
        assert _bigquery_load.greatest_value(target, "nothing") is None


class _Answer:
    def __init__(self, row: Tuple[Any, ...]) -> None:
        self._row = SimpleNamespace(values=lambda: row)

    def result(self) -> List[Any]:
        return [self._row]


class TestABucket:
    @pytest.fixture
    def shelf(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
        for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, "shelf"):
            monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", _duckdb_moto.DUMMY_KEY)
            monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _duckdb_moto.DUMMY_KEY)
            yield s3
            for kept in s3.list_objects_v2(Bucket="shelf").get("Contents", []):
                s3.delete_object(Bucket="shelf", Key=kept["Key"])

    def _at(self, key: str, **more: Any) -> Dict[str, Any]:
        place = {"bucket": "shelf", "path": key, "region": "us-east-1", **more}
        return {"platform": "aws", "format": "parquet", "location": place}

    def _ids(self, s3: Any, library: Library) -> Dict[str, List[int]]:
        found = {}
        for kept in s3.list_objects_v2(Bucket="shelf")["Contents"]:
            file = library.folder / "read.parquet"
            s3.download_file("shelf", kept["Key"], str(file))
            rows = duckdb.connect().read_parquet(str(file)).project("id").fetchall()
            found[kept["Key"]] = sorted(row[0] for row in rows)
        return found

    @pytest.mark.emulated
    def test_one_object_is_replaced_whole_and_told_nothing(self, library, shelf):
        for loans in (3, 4):
            library.source(loans)
            assert library.run(self._at("base/")) == ""
            _lose_the_state(library)
        assert self._ids(shelf, library) == {"base/loans.parquet": upto(4)}

    @pytest.mark.emulated
    def test_an_object_for_each_date(self, library, shelf):
        for day in (1, 2, 3):
            library.source(day + 1)
            said = library.run(self._at(f"base/2027-01-0{day}/"))
            assert library.code == 0
            _lose_the_state(library)
        assert said == "from_the_place!"
        found = self._ids(shelf, library)
        assert found == {
            f"base/2027-01-0{day}/loans.parquet": ids
            for day, ids in ((1, [1, 2]), (2, [3]), (3, [4]))
        }
        # The same date once more: its object holds rows that the new ones would replace.
        library.source(5)
        library.run(self._at("base/2027-01-03/"))
        assert library.code == 1 and self._ids(shelf, library) == found

    @pytest.mark.emulated
    def test_a_partitioned_table(self, library, shelf):
        binding = self._at("base/loans/", database="library", table="loans", partitionBy=["town"])
        for loans in (3, 5):
            library.source(loans)
            said = library.run(binding)
            assert library.code == 0
            _lose_the_state(library)
        assert said == "from_the_place!"
        assert sorted(i for ids in self._ids(shelf, library).values() for i in ids) == upto(5)

    @pytest.mark.emulated
    @pytest.mark.parametrize("version", [NEW, OLD])
    def test_two_builds_fill_one_partitioned_table(self, library, shelf, version):
        """Each run adds files of its own, and its next position comes from them alone."""
        binding = self._at("base/loans/", database="library", table="loans", partitionBy=["town"])
        branches = _Branches(library, binding, version)
        said = [branches.run("load"), branches.run("west"), branches.run("west")]
        for build, more in (("west", 7), ("load", 11), ("west", 8)):
            said.append(branches.run(build, more))
            assert library.code == 0
            assert sorted(i for ids in self._ids(shelf, library).values() for i in ids) == (
                branches.every_row()
            )
        assert said == ["", "first_beside!", "", "", "", ""]
