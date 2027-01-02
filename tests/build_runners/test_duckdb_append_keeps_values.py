# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An append writes the Parquet file of an output anew, with the rows that are there and the new
ones, and the wider of two types counts for both. A double holds not every whole number above 2**53,
so one ``3.5`` changed the ids that earlier runs had landed, and the run ended with success. From
FLUID 0.8 on it stops, and before that it says so."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb._declared_types import (  # noqa: E402
    DeclaredAppendError,
    refuse_changing_append,
)

from .test_duckdb_csv_declared_types import contract, landed, load, put, records  # noqa: E402

BEFORE, PREVIEW = "0.7.7", "0.8.0-preview.1"
VERSIONS = [BEFORE, PREVIEW]
LARGE = "9007199254740993"


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def month(number: int, fmt: str, value: str) -> None:
    line = f'{{"id": {number}, "v": {value}}}\n' if fmt == "json" else f"id,v\n{number},{value}\n"
    put(f"in.{fmt}", line)


def product(
    version: str, fmt: str, declared: Optional[str] = None, **kwargs: Any
) -> Dict[str, Any]:
    columns = {"id": "bigint", **({"v": declared} if declared else {})}
    document = contract(
        version, columns=columns, streams=[f"in.{fmt}"], mode="incremental_append", **kwargs
    )
    document["builds"][0]["properties"]["source"]["reader"] = {"format": fmt}
    return document


CHANGED = pytest.mark.parametrize(
    ("fmt", "first", "later"),
    [
        ("csv", LARGE, "3.5"),
        ("csv", LARGE, "12345678901234567890"),
        ("json", LARGE, "3.5"),
        ("json", f"[1, {LARGE}]", "[3.5]"),
        ("json", f'{{"no": {LARGE}}}', '{"no": 3.5}'),
    ],
)


@CHANGED
def test_before_08_an_append_says_which_earlier_values_it_changes(
    work: Path, caplog: Any, fmt: str, first: str, later: str
) -> None:
    """It landed in every version, so a product that runs today goes on."""
    document = product(BEFORE, fmt)
    for number, value in ((1, first), (2, later)):
        month(number, fmt, value)
        assert load(document, work) == 0
    lines = [r.getMessage() for r in caplog.records if "changes_values" in r.getMessage()]
    (line,) = [line for line in lines if "of its earlier values" in line]
    assert "column 'v' of the file is " in line and "changes 1 of its earlier values" in line
    assert LARGE not in line and len(landed()[1]) == 2


@pytest.mark.parametrize("policy", [None, "evolve_all"])
@CHANGED
def test_an_append_that_would_change_an_earlier_value_stops(
    work: Path, capsys: Any, fmt: str, first: str, later: str, policy: Optional[str]
) -> None:
    document = product(PREVIEW, fmt, policy=policy)
    month(1, fmt, first)
    assert load(document, work) == 0
    before = landed()
    assert LARGE in before[1][0][1]
    month(2, fmt, later)
    assert load(document, work) == 1
    assert landed() == before
    said = " ".join((capsys.readouterr().out + records(work)).split())
    if "a whole number that does not fit a BIGINT" not in said:  # of 20 digits, in DuckDB 2.0
        assert "column 'v' of the file is " in said and "changes 1 of its earlier values" in said
    month(3, fmt, first)  # the position did not move, and the next right file lands
    assert load(document, work) == 0
    assert [row[0] for row in landed()[1]] == ["1", "3"]


def test_a_run_that_the_schema_check_stopped_so_far_stops_here_too(work: Path, capsys: Any) -> None:
    """Of a declared text that looks like a date the check stopped the run. It is read as declared
    now, and the run comes to the other column."""
    columns = {"id": "bigint", "code": "string"}
    document = contract(BEFORE, columns=columns, streams=["in.csv"], mode="incremental_append")
    put("in.csv", f"id,code,v\n1,x1,{LARGE}\n")
    assert load(document, work) == 0
    before = landed()
    put("in.csv", "id,code,v\n2,2026-01-31,3.5\n")
    assert load(document, work) == 1
    assert landed() == before
    said = " ".join((capsys.readouterr().out + records(work)).split())
    assert "column 'v' of the file is BIGINT" in said and "changes 1 of its earlier values" in said


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_a_new_value_that_the_file_would_change(
    work: Path, capsys: Any, caplog: Any, fmt: str
) -> None:
    """The file holds fractions, and so a double: the new number would be another one in it."""
    for version in VERSIONS:
        document = product(version, fmt)
        for number, value in ((1, "3.5"), (2, "7"), (3, LARGE)):
            month(number, fmt, value)
            code = load(document, work)
            assert code == (1 if (number, version) == (3, PREVIEW) else 0)
        said = " ".join((capsys.readouterr().out + records(work) + caplog.text).split())
        assert "column 'v' of the new rows is BIGINT, and in the file it is DOUBLE" in said
        assert "changes 1 of its new values" in said and LARGE not in said
        assert [row[0] for row in landed()[1]] == (["1", "2"] if code else ["1", "2", "3"])
        for path in (work / "out").iterdir():
            path.unlink()
        caplog.clear()
        shutil.rmtree(work / ".fluid", ignore_errors=True)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("form", ["%s", '{"at": %s}', "[%s]"])
def test_a_time_that_would_get_quotes_is_another(
    work: Path, caplog: Any, form: str, version: str
) -> None:
    """Of times and one number in a file DuckDB makes JSON, and so it would be for those that are
    there: ``"2026-01-31 10:30:00"`` with its quotes."""
    document = product(version, "json")
    month(1, "json", form % '"2026-01-31T10:30:00"')
    assert load(document, work) == 0
    before = landed()
    rows = (form % '"2026-02-01T10:30:00"', form % "5")
    put("in.json", "".join(f'{{"id": {n}, "v": {v}}}\n' for n, v in enumerate(rows, 2)))
    code = load(document, work)
    told = [r for r in caplog.records if "changes_values" in r.getMessage()]
    if version == PREVIEW or code:  # DuckDB 1.5.0 has no way from a time to JSON, and stops
        assert code == 1 and landed() == before
    else:
        assert len(told) == 1 and len(landed()[1]) == 3


def _appended(work: Path, version: str, first: str, later: str) -> int:
    """Two runs of records, in which ``%d`` is the id: what the second one ends with."""
    document = product(version, "json")
    put("in.json", "".join(f"{line}\n" for line in first.splitlines()))
    assert load(document, work) == 0
    put("in.json", "".join(f"{line}\n" for line in later.splitlines()))
    return load(document, work)


def _told(caplog: Any) -> List[str]:
    return [r.getMessage() for r in caplog.records if "changes_values" in r.getMessage()]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("first", "later", "old"),
    [
        (  # a field with two kinds of values, which is JSON, beside a new one
            '{"id": 1, "v": {"a": 1, "k": 1}}\n{"id": 2, "v": {"a": "x", "k": 2}}',
            '{"id": 3, "v": {"a": 1, "k": 1, "b": 7}}\n{"id": 4, "v": {"a": "x", "k": 2, "b": 8}}',
            [("1", 1), ('"x"', 2)],
        ),
        (  # a field without any value
            '{"id": 1, "v": {"a": 1, "k": 1, "n": null}}',
            '{"id": 3, "v": {"a": 1, "k": 1, "n": null, "b": 7}}',
            [("1", 1)],
        ),
    ],
)
def test_an_object_that_gets_a_field_holds_the_same_values(
    work: Path, caplog: Any, first: str, later: str, old: Any, version: str
) -> None:
    assert _appended(work, version, first, later) == 0
    assert _told(caplog) == []
    rows = duckdb.sql("SELECT v.a::VARCHAR, v.k, v.b FROM 'out/loans.parquet' ORDER BY id")
    values = rows.fetchall()
    assert [row[:2] for row in values[: len(old)]] == old
    assert [row[2] for row in values] == [None] * len(old) + [7, 8][: len(old)]


@pytest.mark.parametrize("large", [False, True])
@pytest.mark.parametrize("many_first", [True, False])
@pytest.mark.parametrize("version", VERSIONS)
def test_an_object_beside_a_map_holds_the_same_values(
    work: Path, caplog: Any, version: str, many_first: bool, large: bool
) -> None:
    """Of objects with many different fields DuckDB makes a map, and of a few ones an object."""
    start = 1 if many_first else 1000
    many = "\n".join(f'{{"id": {start + n}, "v": {{"k{n}": {n}.5}}}}' for n in range(299))
    number = LARGE if large else "7"
    few = f'{{"id": 900, "v": {{"k900": {number}}}}}\n{{"id": 901, "v": {{"k900": 8}}}}'
    code = _appended(work, version, *((many, few) if many_first else (few, many)))
    changes = large  # of whole numbers and fractions it makes doubles
    assert code == (1 if changes and version == PREVIEW else 0)
    assert len(_told(caplog)) == (1 if changes and version == BEFORE else 0)
    assert len(landed()[1]) == (301 if code == 0 else 299 if many_first else 2)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("first", "later", "changes"),
    [
        ("3.7", "{n}", True),  # all values of a map have one type, here a whole number
        ("-3", "{n}", False),
        ('"2026-06-11 10:30:00"', '"2026-06-11"', True),
        ('"2026-06-11"', '"2026-06-11 10:30:00"', False),
        ('"2026-06-11"', '{n}, "x": "y"', True),  # as JSON it gets quotes
        ('"a"', '"b{n}"', False),
    ],
)
def test_an_object_that_becomes_a_map(
    work: Path, caplog: Any, first: str, later: str, changes: bool, version: str
) -> None:
    one = f'{{"id": 1, "v": {{"a": {first}}}}}\n{{"id": 2, "v": {{"b": {first}}}}}'
    lines = [f'{{"id": {n + 10}, "v": {{"k{n}": {later.format(n=n)}}}}}' for n in range(299)]
    lines[0] = lines[0].replace(": 0", ": -1")  # whole numbers of both signs
    code = _appended(work, version, one, "\n".join(lines))
    assert code == (1 if changes and version == PREVIEW else 0)
    assert len(_told(caplog)) == (1 if changes and version == BEFORE else 0)
    assert len(landed()[1]) == (2 if code else 301)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "value",
    ['{"a": 1}', "[1, 2]", '"2026-01-31"', '"2026-01-31T10:00:00"', "1e-7", "1e20", "true", "-3"],
)
def test_a_column_of_json_takes_every_kind_of_value(
    work: Path, caplog: Any, value: str, version: str
) -> None:
    """Numbers and texts in the first file make ``JSON``, in which a text has quotes."""
    if duckdb.__version__ == "1.5.0" and "T" in value:
        pytest.skip("it reads this time as a text, and stops: there is no way from it to JSON")
    first = '{"id": 1, "v": 5}\n{"id": 2, "v": "x"}'
    assert _appended(work, version, first, f'{{"id": 3, "v": {value}}}') == 0
    assert _told(caplog) == []
    types, rows = landed()
    assert types["v"] == "JSON" and [row[1] for row in rows[:2]] == ["5", '"x"']
    same = duckdb.execute(
        "SELECT json(?)::VARCHAR = json(?)::VARCHAR OR TRY_CAST(? AS DOUBLE) = TRY_CAST(? AS DOUBLE)"
        " OR replace(?, ' ', 'T') = ?",
        [rows[2][1], value] * 3,
    )
    assert same.fetchall() == [(True,)]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("later", ['"7"', '"abc"', "7.5", '["a"]'])
def test_a_column_of_json_takes_a_later_value_of_any_kind(
    work: Path, caplog: Any, later: str, version: str
) -> None:
    """DuckDB reads a file with texts alone as text, and then ``"7"`` was 7 as ``JSON``, and a word
    ended the load. An earlier contract still lands 7, and is told so."""
    first = '{"id": 1, "v": 5}\n{"id": 2, "v": "x"}'
    assert _appended(work, version, first, f'{{"id": 3, "v": {later}}}') == 0
    lands = "7" if (later, version) == ('"7"', BEFORE) else later
    assert [row[1] for row in landed()[1]] == ["5", '"x"', lands]
    assert len(_told(caplog)) == (lands != later)


#: The values of a column in each run, where DuckDB 1.5 has the first ones as JSON, or any version.
KINDS = {
    "a number, then an object": ("null", "5", '{"a": 1}'),
    "an object, then a number": ("null", '{"a": 1}', "5"),
    "a date, then a number": ("null", '"2026-01-05"', "5"),
    "true, then a number": ("null", "true", "5"),
    "a large number, then a fraction": ("null", LARGE, "2.5"),
    "a list of numbers, then one of objects": ("[]", "[5]", '[{"a": 1}]'),
    "a field of an object": ('{"b": null}', '{"b": 5}', '{"b": {"c": 1}}'),
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", [None, "json"])
@pytest.mark.parametrize("kinds", KINDS)
def test_a_column_that_begins_without_a_value_takes_every_kind(
    work: Path, caplog: Any, kinds: str, declared: Optional[str], version: str
) -> None:
    """DuckDB 1.5 writes it as JSON, which holds the values of each later run as they are. The
    type of the second run is none that the third one has to fit, also where the contract declares
    the column then."""
    values = KINDS[kinds]
    if duckdb.__version__ >= "2" and values[0] != "[]":
        pytest.skip("it has no JSON for a column of nulls")
    if declared and values[0] != "null":
        pytest.skip("a list or an object is another declared type")
    for number, value in enumerate(values, 1):
        month(number, "json", value)
        document = product(version, "json", declared if number == 3 else None)
        assert load(document, work) == 0, records(work)
    held = [json.loads(row[1]) for row in _as_json()]
    assert held == [json.loads(value) for value in values] and _told(caplog) == []


def _as_json() -> List[Any]:
    asked = "SELECT id, to_json(v) FROM 'out/loans.parquet' ORDER BY id"
    return [(number, said or "null") for number, said in duckdb.sql(asked).fetchall()]


@pytest.mark.skipif(duckdb.__version__ >= "2", reason="it has no JSON for a column of nulls")
@pytest.mark.parametrize("value", ["5", '"2026-01-05"', '[{"z": 1}]'])
def test_before_08_a_run_of_nulls_alone_makes_json_of_a_column_as_it_did(
    work: Path, value: str
) -> None:
    for number, later in enumerate((value, "null", '{"a": 1}'), 1):
        month(number, "json", later)
        assert load(product(BEFORE, "json"), work) == 0
    assert landed()[0]["v"] == "JSON"
    assert [json.loads(row[1]) for row in _as_json()] == [json.loads(value), None, {"a": 1}]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_decimal_beside_json_in_an_object_keeps_its_digits(work: Path, version: str) -> None:
    """The word ended the load. Over JSON the whole object went through a double in DuckDB 1.5."""
    digits = "12345678901234567.123456789"
    for number, text in ((1, "'5'::JSON"), (2, "'x'")):
        value = f"{{'a': {text}, 'd': {digits}::DECIMAL(38, 9), 'l': [{text}]}}"
        duckdb.sql(f"SELECT {number}::BIGINT AS id, {value} AS v").write_parquet("in.parquet")
        assert load(product(version, "parquet"), work) == 0, records(work)
    rows = duckdb.sql("SELECT v.a, v.d, v.l FROM 'out/loans.parquet' ORDER BY id").fetchall()
    assert [(a, str(d), each) for a, d, each in rows] == [
        ("5", digits, ["5"]),
        ('"x"', digits, ['"x"']),
    ]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_time_that_would_get_quotes_beside_a_new_field(
    work: Path, caplog: Any, version: str
) -> None:
    first = '{"id": 1, "v": {"at": "2026-01-31T10:30:00"}}'
    later = (
        '{"id": 2, "v": {"at": "2026-02-01T10:30:00", "b": 1}}\n{"id": 3, "v": {"at": 5, "b": 2}}'
    )
    code = _appended(work, version, first, later)
    assert code == 1 or (version == BEFORE and len(_told(caplog)) == 1)
    assert version == BEFORE or len(landed()[1]) == 1


@pytest.mark.skipif(duckdb.__version__ >= "2", reason="it has no JSON for a column of nulls")
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("value", ["%s", '{"a": %s}'])
def test_a_column_without_a_value_keeps_the_digits_of_a_later_number(
    work: Path, value: str, version: str
) -> None:
    """DuckDB 1.5 writes it as JSON, which holds each digit. With numbers of both signs the new rows
    have a type that a Parquet file does not, and DuckDB would write a DOUBLE."""
    first = '{"id": 1, "v": %s}' % (value % "null")
    later = "\n".join(
        '{"id": %d, "v": %s}' % (number, value % text) for number, text in ((2, LARGE), (3, "-1"))
    )
    assert _appended(work, version, first, later) == 0
    assert LARGE in str(landed()[1][1][1])


def test_an_append_of_numbers_with_20_digits_lands_like_the_first_load(
    work: Path, caplog: Any
) -> None:
    """Parquet has no type for them, and DuckDB writes a double in every load. From FLUID 0.8 on
    the first one stops (test_duckdb_whole_numbers.py)."""
    number = '{"id": %d, "v": 12345678901234567890}'
    assert _appended(work, BEFORE, number % 1, number % 2) == 0
    assert _told(caplog) == []
    assert len({row[1] for row in landed()[1]}) == 1


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", ["decimal(38,9)", "string"])
@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_what_the_message_advises_holds_both(
    work: Path, fmt: str, declared: str, version: str
) -> None:
    document = product(version, fmt, declared)
    for number, value in ((1, LARGE), (2, "3.5")):
        month(number, fmt, value)
        assert load(document, work) == 0
    values = [row[1].rstrip("0").rstrip(".") for row in landed()[1]]
    assert values == [LARGE, "3.5"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("first", "later", "kind", "lands"),
    [
        ("7", "3.5", "DOUBLE", ["7.0", "3.5"]),
        ("9007199254740992", "3.5", "DOUBLE", ["9007199254740992.0", "3.5"]),
        ("7", "-3", "BIGINT", ["7", "-3"]),
        ("2026-01-31", "2026-02-01 10:00:00", "TIMESTAMP", ["2026-01-31 00:00:00", None]),
        ("7", "x7", "VARCHAR", ["7", "x7"]),
        ("true", "maybe", "VARCHAR", ["true", "maybe"]),
    ],
)
def test_a_wider_type_that_holds_the_earlier_values_lands_as_before(
    work: Path, first: str, later: str, kind: str, lands: Any, version: str
) -> None:
    document = product(version, "csv")
    for number, value in ((1, first), (2, later)):
        month(number, "csv", value)
        assert load(document, work) == 0
    types, rows = landed()
    assert types["v"] == kind
    assert [row[1] for row in rows] == [want or "2026-02-01 10:00:00" for want in lands]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", ["decimal(38,0)", "decimal(38,9)", "bigint"])
def test_a_declared_value_that_the_file_would_change(
    work: Path, caplog: pytest.LogCaptureFixture, declared: str, version: str
) -> None:
    """The file is one of an earlier run. Before FLUID 0.8 such a run ended with success."""
    Path("out").mkdir()
    duckdb.connect().execute("COPY (SELECT 1::BIGINT AS id, 5::DOUBLE AS v) TO 'out/loans.parquet'")
    put("in/a.ndjson", f'{{"id": 2, "v": {LARGE}}}\n')
    columns = {"id": "bigint", "v": declared}
    document = contract(
        version, columns=columns, streams=["./in/a.ndjson"], mode="incremental_append"
    )
    code = load(document, work)
    said = [m for m in caplog.messages if "duckdb.append.changes_values" in m]
    if version == PREVIEW:
        assert code == 1 and len(landed()[1]) == 1
        assert "which changes 1 of its new values" in records(work)
        assert "Move the file aside, and with it the position of this stream" in records(work)
        Path("out/loans.parquet").unlink()
        assert load(document, work) == 0 and str(landed()[1][0][1]).startswith(LARGE)
    else:
        assert code == 0 and len(landed()[1]) == 2 and len(said) == 1


def test_a_huge_whole_number_counts_as_the_double_it_is_stored_as() -> None:
    con = duckdb.connect()
    new = "SELECT 2 AS id, 1::HUGEINT AS v"
    refuse_changing_append(con, "SELECT 1 AS id, 7::BIGINT AS v", new, [])
    with pytest.raises(DeclaredAppendError, match="is BIGINT, and with the new rows it is DOUBLE"):
        refuse_changing_append(con, f"SELECT 1 AS id, {LARGE}::BIGINT AS V", new, [])


MANY_KEYS = 400


def _keys(number: int, *values: Any) -> Dict[str, Any]:
    """An object with more keys than DuckDB makes fields of: a ``MAP`` of the type of its values."""
    return {f"k{number}_{n}": values[n % len(values)] for n in range(MANY_KEYS)}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "shape",
    [lambda m: m, lambda m: [m], lambda m: {"m": m, "n": 1}],
    ids=["a map", "a map in a list", "a map in an object"],
)
@pytest.mark.parametrize(
    "later", [("x",), (5,), ({"b": "y"},)], ids=["texts", "numbers", "objects"]
)
def test_a_map_of_json_takes_later_values_of_one_kind(
    work: Path, later: Any, shape: Any, version: str
) -> None:
    """A word in a map of texts was read as JSON, which ended the load."""
    runs = [[shape(_keys(n, 1, "t", {"a": n})) for n in range(20)]]
    runs.append([shape(_keys(n, *later)) for n in range(20, 40)])
    values = [value for run in runs for value in run]
    for number, run in enumerate(runs):
        lines = (json.dumps({"id": 20 * number + n, "v": value}) for n, value in enumerate(run))
        put("in.json", "\n".join(lines) + "\n")
        assert load(product(version, "json"), work) == 0, records(work)
    assert [json.loads(row[1]) for row in _as_json()] == values


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("later", ['{"a": "x"}', '{"a": {"b": "y"}, "c d": null}', "null"])
def test_an_empty_object_takes_later_ones_with_fields(work: Path, later: str, version: str) -> None:
    """DuckDB has no field for it, and writes a map of JSON."""
    for number, value in enumerate(("{}", later, '{"z": 1}'), 1):
        month(number, "json", value)
        assert load(product(version, "json"), work) == 0, records(work)
    held = [json.loads(row[1]) for row in _as_json()]
    assert held == [{}, json.loads(later), {"z": 1}]
