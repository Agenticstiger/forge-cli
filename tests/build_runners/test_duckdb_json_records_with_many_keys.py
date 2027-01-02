# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""JSON records with more than 200 keys, of which DuckDB makes one map, in one column ``json``. From
FLUID 0.8 on a contract that declares columns gets these, or the run stops where the keys are data.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from .test_duckdb_csv_declared_types import load, records  # noqa: E402
from .test_duckdb_late_values import (  # noqa: E402, F401
    BEFORE,
    DUCKDB_2,
    OUT,
    PREVIEW,
    VERSIONS,
    _clear,
    _document,
    _files,
    _held,
    _ran,
    _records,
    work,
)

MANY_KEYS = {f"k{n:03}": n for n in range(250)}
DECLARED = {"id": "bigint", **dict.fromkeys([*MANY_KEYS][:100], "bigint")}


def _told(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [m for m in caplog.messages if m.startswith("duckdb.json.records_as_map")]


def _maps() -> List[Any]:
    """The records of an output in which each is one map."""
    columns = duckdb.sql(f"DESCRIBE SELECT * FROM '{OUT}'").fetchall()
    assert [row[0] for row in columns] == ["json"]
    return [
        json.loads(row[0]) for row in duckdb.sql(f"SELECT to_json(json) FROM '{OUT}'").fetchall()
    ]


@pytest.mark.parametrize("files", [1, 40])
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
def test_declared_columns(
    work: Path, caplog: pytest.LogCaptureFixture, mode: str, files: int
) -> None:
    rows = [{"id": n, **MANY_KEYS} for n in range(40)]
    _files(rows) if files > 1 else _records("in/a.ndjson", rows)
    assert _ran(_document(PREVIEW, "ndjson", DECLARED, mode=mode), work) == 0
    types, held = _held()
    assert list(types) == ["id", *MANY_KEYS] and set(types.values()) == {"BIGINT"}
    assert held[-1] == (39, *MANY_KEYS.values()) and _told(caplog) == []


@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
@pytest.mark.parametrize("columns", [dict.fromkeys(DECLARED, "string"), {"id": "string"}])
def test_before_0_8_the_map_lands_as_it_did(
    work: Path, caplog: pytest.LogCaptureFixture, columns: Dict[str, str], mode: str
) -> None:
    """Also with a later value of another kind, at which a read by columns would end."""
    texts = {**dict.fromkeys(MANY_KEYS, "x"), "k001": "2026-01-01"}
    rows: List[Dict[str, Any]] = [{"id": f"a{n}", **texts} for n in range(40)]
    rows[-1]["k001"] = "zebracorn"
    _files(rows)
    document = _document(BEFORE, "ndjson", columns, cursor="json", mode=mode)
    assert _ran(document, work) == 0 and len(_told(caplog)) == 1
    assert _maps()[-1]["k001"] == "zebracorn" and "zebracorn" not in caplog.text


@pytest.mark.parametrize(("keys", "code"), [(200, 0), (201, 1)])
def test_so_many_keys_that_the_contract_does_not_declare_are_data(
    work: Path, keys: int, code: int
) -> None:
    rows = [{"id": n, **{f"k{k:03}": k for k in range(keys)}} for n in range(3)]
    _records("in/a.ndjson", rows)
    assert _ran(_document(PREVIEW, "ndjson", {"id": "bigint"}), work) == code
    if code:
        said = records(work)
        assert "more than 200 keys of the records are not declared" in said and not OUT.exists()
    else:
        assert len(_held()[0]) == 201


@pytest.mark.parametrize("shared", [0, 40])
def test_keys_that_are_in_few_records(work: Path, shared: int) -> None:
    """A column for each of thousands of them would take gigabytes."""
    common = {f"c{n}": n for n in range(shared)}
    _records("in/a.ndjson", [{"id": n, **common, f"user{n}": n} for n in range(300)])
    assert _ran(_document(PREVIEW, "ndjson", {"id": "bigint", "c1": "bigint"}), work) == 1
    assert "more than 200 keys of the records are not declared" in records(work)
    assert "user7" not in records(work) and not OUT.exists()


@pytest.mark.parametrize("left", [0, 200, 201])
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
def test_declared_keys_that_are_in_few_records(work: Path, mode: str, left: int) -> None:
    """Each record has one of 300 keys, and the contract declares all of them but ``left``."""
    _records("in/a.ndjson", [{"id": n, f"k{n:03}": n} for n in range(300)])
    columns = {"id": "bigint", **{f"k{n:03}": "bigint" for n in range(left, 300)}}
    code = _ran(_document(PREVIEW, "ndjson", columns, mode=mode), work)
    assert code == (1 if left == 201 else 0)
    if not code:
        types, held = _held()
        assert len(types) == 301 and set(types.values()) == {"BIGINT"} and len(held) == 300
        assert [dict(zip(types, row, strict=True))[f"k{n:03}"] for n, row in enumerate(held)] == [
            *range(300)
        ]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("way_out", ["an object", "a column json"])
def test_the_ways_out(
    work: Path, caplog: pytest.LogCaptureFixture, way_out: str, version: str
) -> None:
    if way_out == "an object":
        _records("in/a.ndjson", [{"id": n, "values": {f"u{n}": n}} for n in range(300)])
        columns = {"id": "bigint", "values": "json"}
    else:
        _records("in/a.ndjson", [{"id": n, f"u{n}": n} for n in range(300)])
        columns = {"json": "json"}
    assert _ran(_document(version, "ndjson", columns), work) == 0 and _told(caplog) == []
    if way_out == "an object":
        assert json.loads(_held()[1][7][1]) == {"u7": 7}
    else:
        assert json.loads(_maps()[7] if isinstance(_maps()[7], str) else json.dumps(_maps()[7]))[
            "u7"
        ]


@pytest.mark.parametrize("sparse", [True, False])
@pytest.mark.parametrize("version", VERSIONS)
def test_a_key_without_a_name(
    work: Path, caplog: pytest.LogCaptureFixture, version: str, sparse: bool
) -> None:
    """DuckDB 2.0 makes a map of every record with such a key, and no option changes it."""
    rows = [{"id": n, **({f"k{n:03}": n} if sparse else MANY_KEYS)} for n in range(250)]
    rows[0][""] = 7
    _records("in/a.ndjson", rows)
    columns = {"id": "bigint", **dict.fromkeys(MANY_KEYS, "bigint")}
    code = _ran(_document(version, "ndjson", columns), work)
    if version == BEFORE:
        assert code == 0 and len(_told(caplog)) == 1
    elif DUCKDB_2:
        assert code == 1 and "a key without a name" in records(work) and not OUT.exists()
    else:
        assert code == 0 and len(_held()[0]) >= 251


def test_a_late_text_in_a_declared_key_of_few_records(work: Path) -> None:
    """The keys are asked of the records as they are: the map of numbers does not hold a text."""
    rows: List[Dict[str, Any]] = [{"id": n, f"k{n % 300:03}": n} for n in range(21_000)]
    rows.append({"id": 21_000, "k007": "zebracorn"})
    _records("in/a.ndjson", rows)
    columns = {"id": "bigint", **{f"k{n:03}": "string" for n in range(300)}}
    assert _ran(_document(PREVIEW, "ndjson", columns), work) == 0
    found = duckdb.sql(f"SELECT k007 FROM '{OUT}' WHERE id IN (7, 21000) ORDER BY id").fetchall()
    assert found == [("7",), ("zebracorn",)]


def test_what_comes_late_beside_them(work: Path) -> None:
    rows: List[Dict[str, Any]] = [{"id": n, **MANY_KEYS} for n in range(40)]
    rows[-1].update(k000=3.7, **({"more": "x"} if DUCKDB_2 else {}))  # 1.5 ends at a new key
    _files(rows)
    columns = {name: kind for name, kind in DECLARED.items() if name != "k000"}
    assert _ran(_document(PREVIEW, "ndjson", columns), work) == 0
    types, held = _held()
    last = dict(zip(types, held[-1], strict=True))
    assert types["k000"] == "DOUBLE" and (last["k000"], last["k249"]) == (3.7, 249)
    assert last.get("more") == ("x" if DUCKDB_2 else None)


def test_a_second_load(work: Path) -> None:
    document = _document(PREVIEW, "ndjson", DECLARED, mode="incremental_append")
    for first in (0, 5):
        _clear() if first else None
        _records("in/a.ndjson", [{"id": first + n, **MANY_KEYS} for n in range(5)])
        assert load(document, work) == 0
    types, held = _held()
    assert len(types) == 251 and [row[0] for row in held] == [*range(10)]


@pytest.mark.parametrize("version", VERSIONS)
def test_no_declared_column(work: Path, caplog: pytest.LogCaptureFixture, version: str) -> None:
    _records("in/a.ndjson", [{"id": n, **MANY_KEYS} for n in range(3)])
    document = _document(version, "ndjson")
    del document["exposes"][0]["contract"]["schema"]
    assert _ran(document, work) == 0 and len(_told(caplog)) == 1 and len(_maps()) == 3


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", ["bigint", None])
def test_a_field_json_that_is_a_map(
    work: Path, caplog: pytest.LogCaptureFixture, declared: Any, version: str
) -> None:
    """It is no map of the record, and nothing is said."""
    _records("in/a.ndjson", [{"json": {f"k{n}": n}} for n in range(60)])
    document = _document(version, "ndjson", {"id": "bigint"})
    if declared is None:
        del document["exposes"][0]["contract"]["schema"]
    assert _ran(document, work) == 0 and _told(caplog) == []
