# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A projected Glue table is read only for the key values its projection names.

A row with another value lands and is never read, so the build refuses it before it
writes. The folder names are checked again after the write, because the source can change
between the two reads.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_ambient_aws_identity")]

PRODUCT = "gym.visits"
BUILD = "land"

KEYS: Dict[str, Dict[str, Any]] = {
    "room": {
        "name": "room",
        "type": "string",
        "required": True,
        "validationRules": [{"type": "enum", "constraint": "pool | track"}],
    },
    "floor": {
        "name": "floor",
        "type": "bigint",
        "required": True,
        "validationRules": [{"type": "range", "constraint": "between 0 and 3"}],
    },
    "day": {"name": "day", "type": "date", "required": True},
    "open": {"name": "open", "type": "boolean", "required": True},
}


def _contract(
    tmp_path: Path,
    keys: List[str],
    rows: List[str],
    *,
    projected: bool = True,
    masked: Optional[str] = None,
    mode: str = "full_refresh",
) -> Dict[str, Any]:
    source = tmp_path / "visits.csv"
    source.write_text("\n".join(["id," + ",".join(keys)] + rows) + "\n", encoding="utf-8")
    columns: List[Dict[str, Any]] = [{"name": "id", "type": "string"}]
    for name in keys:
        column = dict(KEYS[name])
        if not projected:
            column.pop("required")
        columns.append(column)
    expose: Dict[str, Any] = {
        "exposeId": "visits",
        "kind": "table",
        "binding": {
            "platform": "aws",
            "format": "parquet",
            "location": {
                "path": "./lake/visits",
                "database": "gym",
                "table": "visits",
                "partitionBy": keys,
            },
        },
        "contract": {"schema": columns},
    }
    if masked:
        expose["policy"] = {"privacy": {"masking": [{"column": masked, "strategy": "hash"}]}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Visits",
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": mode,
                        **({"cursor_field": "id"} if mode == "incremental_append" else {}),
                        "connection": {"uri": str(source)},
                        "reader": {"format": "csv"},
                        "streams": ["visits"],
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": ["visits"],
            }
        ],
        "exposes": [expose],
    }


def _run(tmp_path: Path, contract: Dict[str, Any]):
    runs = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs"
    before = set(runs.glob("*.json")) if runs.is_dir() else set()
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    (written,) = set(runs.glob("*.json")) - before
    return rc, json.loads(written.read_text(encoding="utf-8"))


def _error(record: Dict[str, Any]) -> str:
    return str(record["streams"][0]["error"])


@pytest.mark.parametrize(
    "key, good, bad, shown, way",
    [
        ("room", "pool", "sauna", "'sauna'", "enum validationRules of"),
        ("floor", "2", "7", "'7'", "range rule under validationRules of"),
        ("day", "2024-01-05", "1969-12-31", "'1969-12-31'", "drop required: true from"),
    ],
)
def test_a_value_outside_the_projection_is_refused_before_anything_is_written(
    tmp_path, key, good, bad, shown, way
):
    rows = [f"v1,{good}", f"v2,{bad}", f"v3,{bad}"]
    rc, record = _run(tmp_path, _contract(tmp_path, [key], rows))

    assert rc != 0
    text = _error(record)
    assert f"key {key}: 2 row(s) in all" in text
    assert shown in text and way in text and "or correct the rows" in text
    assert f"exposes[visits].contract.schema column {key}" in text
    assert not list((tmp_path / "lake").rglob("*.parquet"))


def test_values_inside_the_projection_and_later_dates_land(tmp_path):
    rows = ["v1,pool,0,1970-01-01,true", "v2,track,3,2999-01-01,false"]
    rc, record = _run(tmp_path, _contract(tmp_path, ["room", "floor", "day", "open"], rows))

    assert rc == 0, record
    assert len(list((tmp_path / "lake").rglob("*.parquet"))) == 2
    assert record["facets"]["partition_registration"]["status"] == "not_needed"


def test_only_five_values_are_named_and_a_long_one_is_cut(tmp_path):
    rows = [f"v{i},room{i}{'x' * 100}" for i in range(9)]
    rc, record = _run(tmp_path, _contract(tmp_path, ["room"], rows))

    assert rc != 0
    text = _error(record)
    assert "9 row(s) in all" in text
    assert text.count("more characters)") == 5
    assert "room5" not in text


def test_the_values_of_a_masked_key_are_not_named(tmp_path, monkeypatch, caplog, capsys):
    monkeypatch.setenv("FLUID_PII_HASH_SECRET", "library-test-salt-0123456789")
    rows = ["v1,sauna"]
    rc, record = _run(tmp_path, _contract(tmp_path, ["room"], rows, masked="room"))

    assert rc != 0
    text = _error(record)
    assert "key room: 1 row(s) in all" in text
    assert "values:" not in text
    assert "sauna" not in json.dumps(record) + caplog.text + capsys.readouterr().out


def test_a_table_without_projection_is_not_checked(tmp_path, monkeypatch):
    from fluid_build.build_runners.duckdb import _glue_partitions

    def _checked(*_a, **_kw):
        raise AssertionError("checked")

    monkeypatch.setattr(_glue_partitions, "check_rows", _checked)
    rc, record = _run(tmp_path, _contract(tmp_path, ["room"], ["v1,sauna"], projected=False))
    assert rc == 0, record


def test_the_check_quotes_a_key_it_is_given():
    from fluid_build.build_runners.duckdb import _glue_partitions

    key = 'ro"om'
    projection = {f"projection.{key}.type": "enum", f"projection.{key}.values": "pool"}
    con = duckdb.connect()
    try:
        with pytest.raises(_glue_partitions.UnreachablePartitionError, match="sauna"):
            _glue_partitions.check_rows(
                con,
                """SELECT 'sauna' AS "ro""om" """,
                [key],
                projection,
                expose_id="visits",
                masked=set(),
            )
    finally:
        con.close()


def test_a_folder_written_outside_the_projection_fails_the_stream(tmp_path, monkeypatch):
    """The source changed between the two reads: the check of the rows saw none."""
    from fluid_build.build_runners.duckdb import _glue_partitions

    monkeypatch.setattr(_glue_partitions, "check_rows", lambda *_a, **_kw: None)
    rc, record = _run(tmp_path, _contract(tmp_path, ["room"], ["v1,sauna"]))

    assert rc != 0
    text = _error(record)
    assert "the files are there" in text and "'sauna'" in text
    assert "Remove this run's files before running again" in text
    assert "nothing was written" not in text


def test_a_folder_that_was_there_before_the_run_does_not_fail_it(tmp_path):
    old = tmp_path / "lake" / "visits" / "room=sauna"
    old.mkdir(parents=True)
    con = duckdb.connect()
    con.execute(f"COPY (SELECT 'v0' AS id) TO '{old / 'other.parquet'}' (FORMAT 'parquet')")
    con.close()

    rc, record = _run(
        tmp_path, _contract(tmp_path, ["room"], ["v1,pool"], mode="incremental_append")
    )

    assert rc == 0, record
    assert record["facets"]["partition_registration"]["status"] == "not_needed"


class TestTheContractsSpelling:
    """Athena reads ``room=``, never ``Room=``, which DuckDB writes for a source column
    ``Room``."""

    def _contract(self, tmp_path, *, masked=False, gates=False):
        contract = _contract(tmp_path, ["room"], ["v1,pool", ",track"], projected=False)
        source = tmp_path / "visits.csv"
        source.write_text("id,Room\nv1,pool\n,track\n", encoding="utf-8")
        if masked:
            contract["exposes"][0]["policy"] = {
                "privacy": {"masking": [{"column": "room", "strategy": "hash"}]}
            }
        if gates:
            contract["builds"][0]["properties"]["quality"] = {
                "gates": [{"column": "id", "rule": "not_null"}],
                "onError": "warn",
            }
        return contract

    @pytest.mark.parametrize(
        "options", [{}, {"masked": True}, {"gates": True}], ids=["plain", "masked", "gated"]
    )
    def test_the_folders_are_written_in_it(self, tmp_path, monkeypatch, options):
        monkeypatch.setenv("FLUID_PII_HASH_SECRET", "library-test-salt-0123456789")
        rc, record = _run(tmp_path, self._contract(tmp_path, **options))

        assert rc == 0, record
        names = {p.name for p in (tmp_path / "lake" / "visits").iterdir()}
        assert names and all(name.startswith("room=") for name in names), names


class TestProjectedDate:
    def test_the_way_out_names_the_cast_first(self):
        from fluid_build.build_runners.duckdb import _glue_partitions

        text = _glue_partitions.way_out(
            "visits",
            "day",
            {"projection.day.type": "date", "projection.day.range": "1970-01-01,NOW"},
        )
        assert text.index("CAST(") < text.index("required: true")
