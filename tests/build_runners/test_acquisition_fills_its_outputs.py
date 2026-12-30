# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A DuckDB acquisition build fills each output it names, with its own settings, or refuses.

Two builds without an id ran as one: the second took the first one's expose and quality gates and
wrote over its rows. One stream and two outputs filled the first only. Both ended with exit 0.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners._acquisition_common import landed_exposes
from fluid_build.build_runners._acquisition_destination import refused_outputs
from fluid_build.cli import main
from fluid_build.util.contract import BuildOutputsError

pytestmark = [pytest.mark.unit]

ROWS = {"north": "id\n1\n", "south": "id\n2\n3\n"}


def _expose(name: str, platform: str = "local", **location: Any) -> Dict[str, Any]:
    form = "parquet" if platform in ("local", "aws") else "other"
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {
            "platform": platform,
            "format": form,
            "location": location or {"path": f"out/{name}.parquet"},
        },
        "contract": {"schema": [{"name": "id", "type": "integer"}]},
    }


def _build(rows: str, outputs: List[str], streams: Optional[List[str]] = None, **settings: Any):
    quality = settings.pop("quality", None)
    source = {
        "kind": "filesystem",
        "connection": {"uri": f"{rows}.csv"},
        "mode": "full_refresh",
        "streams": streams or [rows],
        "reader": {"format": "csv"},
    }
    properties = {"source": source, **({"quality": quality} if quality else {})}
    return {
        "pattern": "acquisition",
        "engine": "duckdb",
        "properties": properties,
        "outputs": outputs,
        **settings,
    }


@pytest.fixture
def apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any):
    monkeypatch.chdir(tmp_path)
    for name, text in ROWS.items():
        Path(f"{name}.csv").write_text(text, encoding="utf-8")

    def run(builds: List[Dict[str, Any]], exposes: List[Dict[str, Any]]) -> "tuple[int, str]":
        contract = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.loans",
            "name": "Loans",
            "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
            "builds": builds,
            "exposes": exposes,
        }
        Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
        command = ["apply", "contract.fluid.yaml", "--yes", "--mode", "amend-and-build"]
        code = main(["--no-color", *command])
        said = capsys.readouterr()
        return code, " ".join((said.out + said.err + caplog.text).split())

    return run


def _ids(name: str) -> List[int]:
    found = duckdb.sql(f"SELECT id FROM read_parquet('out/{name}.parquet') ORDER BY id")
    return [row[0] for row in found.fetchall()]


def _written() -> List[str]:
    return sorted(p.name for p in Path("out").glob("*.*")) if Path("out").exists() else []


class TestTwoBuildsOfOneEngine:
    def test_without_an_id_neither_runs_as_the_other(self, apply):
        builds = [_build("north", ["north"]), _build("south", ["south"])]
        code, said = apply(builds, [_expose("north"), _expose("south")])
        assert code != 0
        assert "give each build an id of its own" in said
        assert _written() == []

    def test_with_an_id_each_fills_its_own(self, apply):
        builds = [_build("north", ["north"], id="one"), _build("south", ["south"], id="two")]
        code, _said = apply(builds, [_expose("north"), _expose("south")])
        assert code == 0
        assert (_ids("north"), _ids("south")) == ([1], [2, 3])

    @pytest.mark.parametrize("named", [True, False], ids=["with an id", "without one"])
    def test_the_second_is_held_to_its_own_gates(self, apply, named):
        gate = {"rule": "range", "column": "id", "max": 2, "severity": "error"}
        small = {"gates": [gate], "onError": "abort_run"}
        builds = [
            _build("north", ["north"], id="one"),
            _build("south", ["south"], quality=small, **({"id": "two"} if named else {})),
        ]
        code, _said = apply(builds, [_expose("north"), _expose("south")])
        assert code != 0
        assert _ids("north") == [1]

    @pytest.mark.parametrize("sql_first", [False, True], ids=["load first", "SQL first"])
    @pytest.mark.parametrize("exposes", [["north", "shaped"], ["shaped", "north"]])
    def test_a_load_and_sql_without_an_id_are_told_apart(self, apply, sql_first, exposes):
        """Both have ``engine: duckdb``, in the most ordinary contract there is."""
        shape = {
            "pattern": "embedded-logic",
            "engine": "duckdb",
            "properties": {"sql": "SELECT 7 AS id"},
            "outputs": ["shaped"],
        }
        builds = [_build("north", ["north"]), shape]
        code, said = apply(builds[::-1] if sql_first else builds, [_expose(x) for x in exposes])
        assert code == 0, said
        assert (_ids("north"), _ids("shaped")) == ([1], [7])

    @pytest.mark.parametrize("engine", ["duckdb", "sql"])
    @pytest.mark.parametrize("sql_first", [False, True], ids=["load first", "SQL first"])
    def test_a_load_that_names_no_output_never_takes_the_other_s(self, apply, sql_first, engine):
        load = _build("north", [])
        del load["outputs"]
        shape = {
            "pattern": "embedded-logic",
            "engine": engine,
            "properties": {"sql": "SELECT 7 AS id"},
            "outputs": ["shaped"],
        }
        builds = [shape, load] if sql_first else [load, shape]
        code, said = apply(builds, [_expose("north"), _expose("shaped")])
        assert code != 0
        assert "outputs" in said
        assert not Path("out/shaped.parquet").exists() or _ids("shaped") == [7]

    def test_one_without_an_id_still_runs(self, apply):
        code, _said = apply([_build("north", ["north"])], [_expose("north")])
        assert code == 0
        assert _ids("north") == [1]


class TestMoreOutputsThanStreams:
    def test_one_stream_and_two_outputs_are_refused(self, apply):
        builds = [_build("north", ["north", "copy"], id="load")]
        code, said = apply(builds, [_expose("north"), _expose("copy")])
        assert code != 0
        assert "nothing would write 'copy'" in said
        assert "Give each output a build of its own" in said
        assert _written() == []

    def test_so_are_two_streams_and_three_outputs(self, apply):
        names = ["north", "south", "copy"]
        builds = [_build("north", names, streams=["north", "south"], id="load")]
        code, said = apply(builds, [_expose(name) for name in names])
        assert code != 0
        assert "reads 2 streams and names 3 outputs ('north', 'south', 'copy')" in said
        assert _written() == []

    def test_two_names_of_one_place_are_one_output(self, apply):
        builds = [_build("north", ["north", "again"], id="load")]
        same = _expose("again", path="out/north.parquet")
        code, _said = apply(builds, [_expose("north"), same])
        assert code == 0
        assert _ids("north") == [1]

    def test_an_output_that_another_stage_delivers_is_a_warning(self, apply):
        builds = [_build("north", ["north", "events"], id="load")]
        port = _expose("events", platform="kafka", topic="loans")
        code, said = apply(builds, [_expose("north"), port])
        assert code == 0, said
        assert "expose 'events' is named in the build's outputs, but binds kafka" in said


class TestOnePlace:
    """What counts as one output, asked without a run."""

    @pytest.mark.parametrize(
        "first, second",
        [
            ({"path": "out/north.parquet"}, {"path": "./out/north.parquet"}),
            ({"path": "out/north"}, {"path": "out/north/"}),
        ],
    )
    def test_spelled_in_two_ways(self, first, second):
        assert refused_outputs([_expose("north", **first), _expose("again", **second)], 1) == ""

    def test_two_tables_called_after_their_exposes_are_two(self):
        """Without ``location.table`` a BigQuery table has the name of its expose."""
        where = {"project": "library-prod", "dataset": "lending"}
        tables = [_expose(name, "gcp", **where) for name in ("loans", "fines")]
        assert "nothing would write 'fines'" in refused_outputs(tables, 1)
        named = [_expose(name, "gcp", **where, table="loans") for name in ("loans", "fines")]
        assert refused_outputs(named, 1) == ""

    def test_a_path_does_not_make_two_tables_of_a_warehouse_one(self):
        """A load into BigQuery reads the table, not the path."""
        where = {"project": "library-prod", "dataset": "lending", "path": "gs://shelf/lending/"}
        for tables in (("loans", "fines"), (None, None)):
            both = [
                _expose(name, "gcp", **where, **({"table": table} if table else {}))
                for name, table in zip(("loans", "fines"), tables, strict=True)
            ]
            assert "nothing would write 'fines'" in refused_outputs(both, 1)

    def test_a_prefix_and_an_object_in_a_store_are_two(self):
        """``s3://shelf/north`` is one object, ``s3://shelf/north/`` holds one per stream."""
        both = [_expose("a", path="s3://shelf/north"), _expose("b", path="s3://shelf/north/")]
        assert "nothing would write 'b'" in refused_outputs(both, 1)

    def test_the_file_of_the_late_rows_is_no_output(self):
        both = [_expose("north"), _expose("late", path="out/north__late_events.parquet")]
        assert "take it out of the outputs" in refused_outputs(both, 1)


class TestABuildWithoutIdAndOutputs:
    """It is told apart by its engine; which expose is its own is a guess beside another build."""

    def _landed(self, engine: str, *others: dict):
        load = {"pattern": "acquisition", "engine": engine}
        contract = {"builds": [*others, load], "exposes": [_expose("north"), _expose("shaped")]}
        return landed_exposes(SimpleNamespace(contract=contract, build_id="unknown"), engine)

    @pytest.mark.parametrize("engine", ["duckdb", "dlt", "meltano", "airbyte"])
    @pytest.mark.parametrize("other", ["duckdb", "sql", "dbt"])
    def test_beside_another_build_it_is_refused(self, engine, other):
        with pytest.raises(BuildOutputsError) as caught:
            self._landed(engine, {"engine": other, "outputs": ["shaped"]})
        assert caught.value.code == "build_outputs_undeclared"

    def test_the_only_build_keeps_the_first_expose(self):
        assert [e["exposeId"] for e in self._landed("duckdb")] == ["north"]
