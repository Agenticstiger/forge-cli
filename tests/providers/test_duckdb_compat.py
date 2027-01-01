# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One engine on DuckDB 1.5.x and 2.x: ``providers/_duckdb_compat.py``.

Each test runs on whichever DuckDB is installed and states what must hold on
both. CI runs these on 1.5.x in the ``duckdb-floor`` job and on 2.x in every
test job. What 2.0 changed is in the module's
docstring; the cases here are the ones that broke forge-cli's own code.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import (  # noqa: E402
    STORAGE_COMPATIBILITY_VERSION,
    _objects_and_maps,
    _plain_types,
    first_row,
    has_no_value,
    json_read,
    one_row,
    query_relation,
    reads_every_record,
    relation_view,
    storage_compat_config,
)
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    duckdb_version,
    secure_duckdb_connect,
)
from tests._infrastructure.live_needs import extension_missing  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = REPO_ROOT / "fluid_build"
DUCKDB_2 = duckdb_version(duckdb) >= (2, 0, 0)


# ── first_row ────────────────────────────────────────────────────────────


def test_first_row_of_an_execute_result():
    assert first_row(duckdb.connect().execute("SELECT 41 + 1, 'x'")) == (42, "x")


def test_first_row_of_a_relation():
    """DuckDB 2.0 removed ``fetchone()`` from relations."""
    con = duckdb.connect()
    rel = con.sql("SELECT range AS a FROM range(3)")
    assert first_row(rel.aggregate("count(*)")) == (3,)
    assert first_row(rel.count("*")) == (3,)


def test_first_row_is_the_first_of_several_rows():
    con = duckdb.connect()
    assert first_row(con.execute("SELECT range FROM range(3) ORDER BY 1")) == (0,)
    assert first_row(con.sql("SELECT range FROM range(3) ORDER BY 1")) == (0,)


def test_first_row_of_no_rows_is_none():
    con = duckdb.connect()
    assert first_row(con.execute("SELECT 1 WHERE false")) is None
    assert first_row(con.sql("SELECT 1 WHERE false")) is None


def test_one_row_is_the_row_of_an_aggregate():
    con = duckdb.connect()
    assert one_row(con.execute("SELECT count(*) FROM range(0)")) == (0,)
    assert one_row(con.sql("SELECT max(range) FROM range(4)")) == (3,)


def test_one_row_refuses_an_empty_result():
    """An aggregate cannot return no row; a caller indexing [0] must not get None."""
    with pytest.raises(ValueError, match="no row"):
        one_row(duckdb.connect().execute("SELECT 1 WHERE false"))


def test_the_connection_is_free_after_first_row():
    """On DuckDB 2.0 a ``con.execute()`` result read only partway (``fetchone()``
    on a one-row ``COUNT(*)``) keeps the connection busy, and the next relation
    read, ``register`` or ``create_function`` on it raises
    ``ResourceInUseException``. ``first_row`` reads to the end."""
    pd = pytest.importorskip("pandas")
    pytest.importorskip("numpy")  # DuckDB's create_function needs it
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT range AS a FROM range(5)")

    assert first_row(con.execute("SELECT count(*) FROM t")) == (5,)
    assert con.sql("SELECT sum(a) FROM t").fetchall() == [(10,)]
    assert first_row(con.execute("SELECT a FROM t ORDER BY a LIMIT 1")) == (0,)
    con.register("frame", pd.DataFrame({"b": [1, 2]}))
    assert first_row(con.execute("SELECT max(a) FROM t")) == (4,)
    con.create_function("twice", lambda x: x * 2, ["BIGINT"], "BIGINT")
    assert con.sql("SELECT twice(b) FROM frame ORDER BY b").fetchall() == [(2,), (4,)]


@pytest.mark.skipif(not DUCKDB_2, reason="the hazard first_row avoids is DuckDB 2.0's")
def test_on_duckdb_2_a_partial_read_keeps_the_connection_busy():
    """What first_row exists for, pinned: if a later DuckDB relaxes this, the
    module docstring and this test go together."""
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT range AS a FROM range(5)")
    assert con.execute("SELECT count(*) FROM t").fetchone() == (5,)
    with pytest.raises(duckdb.Error, match="(?i)resource in use|busy|open result"):
        con.sql("SELECT 1").fetchall()


# ── query_relation ───────────────────────────────────────────────────────


def _table_t() -> Any:
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT range AS a FROM range(3)")
    return con


@pytest.mark.parametrize(
    "sql, columns",
    [
        ("SELECT 1 AS a", ["a"]),
        ("WITH x AS (SELECT 1 AS a) SELECT * FROM x", ["a"]),
        ("FROM t", ["a"]),
        ("CREATE TABLE made AS SELECT 1 AS q; SELECT * FROM made", ["q"]),
        ("INSERT INTO t VALUES (7) RETURNING a", ["a"]),
        ("UPDATE t SET a = a RETURNING a", ["a"]),
        ('SELECT count(*) AS "Count" FROM t', ["Count"]),
        ("PIVOT t ON a USING count(*)", ["0", "1", "2"]),
        ("DESCRIBE t", None),
        ("CALL pragma_version()", None),
        ("EXPLAIN SELECT 1", None),
        # A CALL whose result is a Success flag: 1.5 returns it as a relation.
        ("CHECKPOINT", ["Success"]),
    ],
)
def test_query_relation_keeps_a_query(sql, columns):
    rel = query_relation(_table_t(), sql)
    assert rel is not None
    if columns is not None:
        assert rel.columns == columns


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE made AS SELECT 1 AS q",
        "CREATE OR REPLACE VIEW v AS SELECT 1 AS q",
        "INSERT INTO t VALUES (7)",
        "UPDATE t SET a = a",
        "DELETE FROM t WHERE a = 100",
        "MERGE INTO t USING (SELECT 1 AS a) s ON t.a = s.a "
        + "WHEN NOT MATCHED THEN INSERT VALUES (s.a)",
        "DROP TABLE t",
        "SET threads = 2",
        "SELECT 1 AS x; CREATE TABLE made AS SELECT 1 AS q",
        # DuckDB 2.0 types a PIVOT whose columns it looks up as MULTI, a query
        # or not: as DDL it returns a Success flag.
        "CREATE TABLE p AS PIVOT t ON a USING count(*)",
        # SQL ending in DML after a query: 2.0's con.sql() returns the query's rows.
        "CREATE TABLE o2 AS SELECT 1 AS id; SELECT * FROM o2; INSERT INTO o2 VALUES (3)",
        "SELECT a FROM t; DELETE FROM t WHERE a = 1",
        "SELECT a FROM t; UPDATE t SET a = a",
        "SELECT a FROM t; ALTER TABLE t ADD COLUMN b INTEGER",
        "SELECT 1 AS x; SET threads = 2",
        "SELECT 1 AS x; DROP TABLE t",
        "BEGIN; SELECT * FROM t; COMMIT",
    ],
)
def test_query_relation_is_none_for_a_statement_that_returns_no_rows(sql):
    """DuckDB 1.5 returned None here; 2.0 returns a relation over a row count,
    which an engine writing "the result" would write as a one-row Count file."""
    assert query_relation(_table_t(), sql) is None


def test_query_relation_of_a_copy_is_none(tmp_path):
    con = _table_t()
    assert query_relation(con, f"COPY t TO '{tmp_path / 'x.csv'}'") is None
    assert (tmp_path / "x.csv").read_text(encoding="utf-8").splitlines() == ["a", "0", "1", "2"]


def test_query_relation_runs_each_statement_once():
    con = _table_t()
    assert query_relation(con, "INSERT INTO t VALUES (7)") is None
    assert first_row(con.execute("SELECT count(*) FROM t WHERE a = 7")) == (1,)
    assert query_relation(con, "CREATE TABLE made AS SELECT 1 AS q") is None
    assert con.execute("SELECT q FROM made").fetchall() == [(1,)]
    rel = query_relation(con, "INSERT INTO t VALUES (8); SELECT count(*) AS n FROM t WHERE a = 8")
    assert rel.fetchall() == [(1,)]
    assert query_relation(con, "SELECT a FROM t; DELETE FROM t WHERE a = 8") is None
    assert first_row(con.execute("SELECT count(*) FROM t WHERE a = 8")) == (0,)


def test_query_relation_of_sql_that_does_not_parse_runs_none_of_it():
    """DuckDB 2.0's con.sql() runs the statements ahead of one that does not
    parse before it raises; 1.5 parses the whole SQL first and runs none."""
    con = _table_t()
    with pytest.raises(duckdb.ParserException):
        query_relation(con, "INSERT INTO t VALUES (7); SELEC 1")
    assert first_row(con.execute("SELECT count(*) FROM t WHERE a = 7")) == (0,)


@pytest.mark.parametrize("sql", ["", "-- nothing", "/* nothing */"])
def test_query_relation_of_no_statement_is_none(sql):
    assert query_relation(_table_t(), sql) is None


@pytest.mark.parametrize(
    "sql, value",
    [
        ("SELECT 'x' AS v FROM t; -- the result", "x"),
        ("SELECT 'x' AS v FROM t; /* the result */", "x"),
        ("SELECT 'x' AS v FROM t -- the result", "x"),
        ("SELECT 'x' AS v FROM t;\n-- one\n-- two\n", "x"),
        # A ';' or '--' inside a string is not the end, and the offsets
        # DuckDB's tokenizer gives are bytes, which these characters are not.
        ("SELECT '; --é€' AS v FROM t; -- ü", "; --é€"),
    ],
)
def test_a_comment_after_the_last_statement_leaves_the_relation_usable(sql, value, tmp_path):
    """DuckDB 2.0 reads the statement's text again inside the SQL of a
    relation's aggregate, limit or write, where a comment after the closing
    ';' fails to parse; 1.5 reads it fine."""
    rel = query_relation(_table_t(), sql)
    assert one_row(rel.aggregate("count(*)")) == (3,)
    assert rel.limit(1).fetchall() == [(value,)]
    out = tmp_path / "out.csv"
    rel.write_csv(str(out))
    assert out.read_text(encoding="utf-8").splitlines()[1] == value


@pytest.mark.parametrize(
    "sql, rows",
    [
        # DuckDB 2.0 runs these as the relation is made and holds their rows.
        ("PIVOT t ON a USING count(*)", [(1, 1, 1)]),
        ("SELECT nextval('s') AS n FROM t ORDER BY n", [(1,), (2,), (3,)]),
        ("SELECT a FROM t ORDER BY a", [(0,), (1,), (2,)]),
    ],
    ids=["pivot", "nextval", "lazy"],
)
def test_relation_view_reads_rows_duckdb_already_holds(sql, rows, tmp_path):
    """DuckDB 2.0 refuses a view over such a relation ("it reads rows held in
    this process"); relation_view keeps the COPY the engine runs from it."""
    con = _table_t()
    con.execute("CREATE SEQUENCE s")
    rel = con.sql(sql)
    out = tmp_path / "out.parquet"
    with relation_view(con, rel, "__fluid_test_result") as name:
        con.execute(f"COPY (SELECT * FROM {name}) TO '{out}' (FORMAT parquet)")
    assert duckdb.connect().execute(f"SELECT * FROM '{out}'").fetchall() == rows
    # The query ran once (the sequence moved by three, not six) and nothing is left.
    if "nextval" in sql:
        assert con.execute("SELECT currval('s')").fetchall() == [(3,)]
    left = "SELECT count(*) FROM duckdb_{0}s() WHERE {0}_name = '__fluid_test_result'"
    assert con.execute(left.format("view")).fetchall() == [(0,)]
    assert con.execute(left.format("table")).fetchall() == [(0,)]


# ── a field of a JSON file that is null at first ─────────────────────────


def _returned(tmp_path: Path, *late: str) -> Path:
    """As many records as DuckDB samples with ``returned`` null, then one for each of ``late``."""
    path = tmp_path / "parcels.json"
    early = "".join(f'{{"id": {n}, "returned": null}}\n' for n in range(20_480))
    last = "".join(f'{{"id": {90_001 + n}, "returned": {v}}}\n' for n, v in enumerate(late))
    path.write_text(early + last, encoding="utf-8")
    return path


def _read(path: Path) -> Any:
    con = duckdb.connect()
    asked: List[str] = []

    def describe(sql: str) -> Any:
        asked.append(sql)
        return con.execute(f"DESCRIBE {sql}").fetchall()

    select = f"SELECT * FROM read_json_auto('{path.as_posix()}')"
    return con, select, json_read(con, select, describe), asked


def test_a_column_has_no_value_by_the_type_alone():
    assert has_no_value('"NULL"')
    for said in ("JSON", "VARCHAR", '"NULL"[]', 'STRUCT("NULL" BIGINT)', "NULL"):
        assert not has_no_value(said)


def test_json_read_keeps_a_value_that_comes_after_the_nulls(tmp_path):
    con, _, read, _ = _read(_returned(tmp_path, '"2026-01-31"', "null"))
    late = con.execute(f"SELECT returned FROM ({read}) WHERE id > 90000 ORDER BY id").fetchall()
    assert [str(row[0]).strip('"') for row in late] == ["2026-01-31", "None"]


@pytest.mark.parametrize(
    ("early", "late"),
    [
        ('"kg": null, "KG": null', '"kg": null, "KG": 3.75'),
        ('"it\'s \\"kg\\"": null', '"it\'s \\"kg\\"": 3.75'),
        ('"box": {"kg": null}', '"box": {"kg": 3.75}'),
        ('"kg": null, "box": [null]', '"kg": 3.75, "box": [null]'),
        ('"box": {"NULL": null}', '"box": {"NULL": 3.75}'),
    ],
    ids=["names that differ in case", "a name with quotes", "of an object", "a list", "named NULL"],
)
def test_json_read_finds_the_value_of_any_field(tmp_path, early, late):
    path = tmp_path / "parcels.json"
    path.write_text(f"{{{early}}}\n" * 20_480 + f"{{{late}}}\n", encoding="utf-8")
    con, _, read, _ = _read(path)
    assert "3.75" in str(con.execute(f"SELECT * FROM ({read})").fetchall()[-1])


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 gives such a field the type JSON")
def test_json_read_takes_the_types_of_the_whole_file_only_there(tmp_path):
    con, select, read, _ = _read(_returned(tmp_path, '"2026-01-31"'))
    assert read != select and reads_every_record(read)
    assert json_read(con, read) == read
    # A field without any value, and a file without such a field, are read as they were.
    _, select, read, asked = _read(_returned(tmp_path, "null"))
    assert read == select and len(asked) == 1
    path = tmp_path / "full.json"
    path.write_text('{"id": 1, "box": {"NULL": 1}}\n', encoding="utf-8")
    _, select, read, asked = _read(path)
    assert read == select and len(asked) == 1


def test_json_read_looks_at_every_record_of_several_files(tmp_path):
    con = duckdb.connect()
    (tmp_path / "2.json").write_text('{"id": 1}\n' * 20_480 + '{"id": 2, "kg": 3}\n', "utf-8")
    (tmp_path / "it's 1.json").write_text('{"id": 1}\n' * 20_480 + '{"id": 2, "m": 3}\n', "utf-8")
    where = tmp_path.as_posix()

    def read(named: str) -> bool:
        return reads_every_record(json_read(con, f"SELECT * FROM read_json_auto({named})"))

    sees_it = len(con.execute(f"DESCRIBE SELECT * FROM '{where}/*.json'").fetchall()) > 1
    if sees_it:
        pytest.skip("this DuckDB samples past the 20,480th record")
    assert read(f"'{where}/*.json'") and read(f"'{where}/*''s*' ") is False
    assert read(f"['{where}/2.json', '{where}/it''s 1.json']")
    # One file, by its name or by a pattern: DuckDB itself ends the read at an unknown key.
    assert not read(f"'{where}/2.json'") and not read(f"'{where}/2.*'")
    assert not read(f"'{where}/2.json', format = 'newline_delimited'")


def _rows_with(rows: List[Dict[str, Any]], more: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    """``rows`` in 40 files, ``more`` in the last record of the last."""
    files = [rows[n : n + 10] for n in range(0, 400, 10)]
    files[-1][-1] = {
        key: {**value, **more[key]} if isinstance(value, dict) and key in more else value
        for key, value in files[-1][-1].items()
    } | {key: value for key, value in more.items() if key not in files[-1][-1]}
    return files


@pytest.mark.parametrize("count", [1, 30, 250])
@pytest.mark.parametrize("inside", [False, True], ids=["of the record", "of an object"])
def test_json_read_keeps_the_columns_when_a_file_brings_many_fields(tmp_path, count, inside):
    """DuckDB makes one MAP of a record, or of an object, whose fields are mostly in few records."""
    more: Dict[str, Any] = {f"f{n}": n for n in range(count)}
    rows = [{"id": n, "box": {"kg": 1, "sent": "no"}} for n in range(400)]
    for number, records in enumerate(_rows_with(rows, {"box": more} if inside else more)):
        text = "".join(json.dumps(record) + "\n" for record in records)
        (tmp_path / f"p{number:02d}.json").write_text(text, encoding="utf-8")
    con = duckdb.connect()
    read = json_read(con, f"SELECT * FROM read_json_auto('{tmp_path.as_posix()}/*.json')")
    types = {row[0]: row[1] for row in con.execute(f"DESCRIBE {read}").fetchall()}
    assert list(types)[:2] == ["id", "box"] and len(types) == (2 if inside else 2 + count)
    assert types["box"].startswith("STRUCT(kg BIGINT, sent VARCHAR")
    last = con.execute(f"SELECT * FROM ({read}) WHERE id = 399").fetchall()[0]
    assert (last[1]["f0"] if inside else last[2]) == 0


def test_json_read_says_where_it_has_to_leave_a_field_out(tmp_path, caplog):
    """A map beside the new fields: no option keeps both. It reads what it read before."""
    rows = [{"id": n, "tags": {f"t{n % 60}": 1}} for n in range(400)]
    for number, records in enumerate(_rows_with(rows, {f"f{n}": n for n in range(30)})):
        text = "".join(json.dumps(record) + "\n" for record in records)
        (tmp_path / f"p{number:02d}.json").write_text(text, encoding="utf-8")
    con = duckdb.connect()
    select = f"SELECT * FROM read_json_auto('{tmp_path.as_posix()}/*.json')"
    assert json_read(con, select) == select
    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith("duckdb.json.sample_only late_fields=30 (f0, f1, ")
    assert "f9, ...)" in line and "f10" not in line


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5.0 samples every record of this file")
@pytest.mark.parametrize("inside", [False, True], ids=["the table", "an object"])
def test_json_read_keeps_the_shape_of_one_file_too(tmp_path, inside):
    """The sixty fields are in a fifth of the records DuckDB samples, and in a thirtieth of all."""
    few = {f"few{number}": number for number in range(60)}
    path = tmp_path / "orders.json"
    with path.open("w", encoding="utf-8") as file:
        for n in range(120_000):
            now = few if n < 4_000 else {}
            box = {"kg": 1.5, **(now if inside else {})}
            back = "2026-01-31" if n == 119_999 else None
            record = {"id": n, "box": box, **({} if inside else now), "returned": back}
            file.write(json.dumps(record) + "\n")
    con, _, read, _ = _read(path)
    types = {str(row[0]): str(row[1]) for row in con.execute(f"DESCRIBE {read}").fetchall()}
    assert list(types)[:2] == ["id", "box"] and len(types) == (3 if inside else 63)
    assert types["box"].startswith("STRUCT(kg DOUBLE")
    late = con.execute(f"SELECT returned FROM ({read}) WHERE id = 119999").fetchall()
    assert "2026-01-31" in str(late[0][0])


def test_json_read_keeps_an_object_inside_of_an_object(tmp_path):
    """Thirty new fields make a MAP of ``box.seal``, while a new object beside it comes too."""
    rows = [{"id": n, "box": {"seal": {"no": n}, "kg": 1}} for n in range(400)]
    late = {"seal": {"no": 399, **{f"f{n}": n for n in range(30)}}, "sent": {"to": "the garden"}}
    for number, records in enumerate(_rows_with(rows, {"box": late})):
        text = "".join(json.dumps(record) + "\n" for record in records)
        (tmp_path / f"p{number:02d}.json").write_text(text, encoding="utf-8")
    con = duckdb.connect()
    read = json_read(con, f"SELECT * FROM read_json_auto('{tmp_path.as_posix()}/*.json')")
    last = con.execute(
        f"SELECT box.seal.no, box.seal.f29, box.sent.to FROM ({read}) WHERE id >= 398 ORDER BY id"
    ).fetchall()
    assert last == [(398, None, None), (399, 29, "the garden")]


def test_json_read_keeps_a_map_beside_a_field_that_comes_late(tmp_path):
    rows = [{"id": n, "tags": {f"t{n}-{m}": m for m in range(3)}} for n in range(400)]
    for number, records in enumerate(_rows_with(rows, {"note": "late"})):
        text = "".join(json.dumps(record) + "\n" for record in records)
        (tmp_path / f"p{number:02d}.json").write_text(text, encoding="utf-8")
    con = duckdb.connect()
    read = json_read(con, f"SELECT * FROM read_json_auto('{tmp_path.as_posix()}/*.json')")
    types = {row[0]: row[1] for row in con.execute(f"DESCRIBE {read}").fetchall()}
    assert types == {"id": "BIGINT", "tags": "MAP(VARCHAR, BIGINT)", "note": "VARCHAR"}


@pytest.mark.parametrize("late", ["0.5", "12345678901234567890"])
@pytest.mark.parametrize("inside", [False, True], ids=["a column", "of an object"])
def test_json_read_changes_no_large_number(tmp_path, caplog, late, inside):
    """One fraction, or one number of more than 19 digits, makes a double of the whole column, and
    a double holds no 9007199254740993."""
    for number in range(40):
        value = late if number == 39 else str(9007199254740993 + 2 * number)
        box = f'{{"no": {value}}}' if inside else value
        row = f'{{"id": {number}, "no": {box}{", " + chr(34) + "note" + chr(34) + ": 1" if number == 39 else ""}}}'
        (tmp_path / f"p{number:02d}.json").write_text(row + "\n", encoding="utf-8")
    con = duckdb.connect()
    select = f"SELECT * FROM read_json_auto('{tmp_path.as_posix()}/*.json')"
    assert json_read(con, select) == select
    (line,) = [r.getMessage() for r in caplog.records]
    assert "late_fields=1 (note). The column no has whole numbers of 16 digits" in line
    assert late not in line and "9007199254740993" not in line


@pytest.mark.parametrize("late", ["0.3333333333333333", "3.7", "1234567890.123456789"])
def test_json_read_takes_a_late_fraction_beside_small_numbers(tmp_path, late):
    for number in range(40):
        row = f'{{"id": {number}, "kg": {late if number == 39 else number}}}'
        (tmp_path / f"p{number:02d}.json").write_text(row + "\n", encoding="utf-8")
    con = duckdb.connect()
    read = json_read(con, f"SELECT * FROM read_json_auto('{tmp_path.as_posix()}/*.json')")
    assert con.execute(f"SELECT kg FROM ({read}) WHERE id >= 38 ORDER BY id").fetchall() == [
        (38.0,),
        (float(late),),
    ]


#: 1.5 ends a read of the first types at such a value, so every record is taken there.
SAMPLE_IS_READ = pytest.mark.skipif(
    duckdb.__version__.startswith("1."), reason="DuckDB 1.5 reads neither with the first types"
)


def _forty_files(folder, first, late, **more):
    """``v`` is ``first`` in 39 files, and ``late`` in the last one, which has the fields of
    ``more`` too."""
    for number in range(40):
        fields = {"id": number, "v": late if number == 39 else first}
        fields.update(more if number == 39 else {})
        text = ", ".join(f'"{name}": {value}' for name, value in fields.items())
        (folder / f"p{number:02d}.json").write_text(f"{{{text}}}\n", encoding="utf-8")
    return f"SELECT * FROM read_json_auto('{folder.as_posix()}/*.json')"


@pytest.mark.parametrize("inside", ["%s", '{"a": %s}', "[%s]", '[{"a": %s}]'])
@pytest.mark.parametrize(
    ("first", "late"),
    [('"x"', "5"), ('"x"', "true"), ('"x"', '{"b": 1}'), ('"1"', "2"), ("5", "-3")],
)
def test_json_read_keeps_a_type_that_holds_every_value(tmp_path, caplog, first, late, inside):
    """Of every record DuckDB makes ``JSON`` of a text beside a number, which puts each text in
    quotes, and ``HUGEINT`` of whole numbers of both signs, which Parquet writes as doubles."""
    select = _forty_files(tmp_path, inside % first, inside % late)
    assert json_read(duckdb.connect(), select) == select
    assert not caplog.records


@SAMPLE_IS_READ
@pytest.mark.parametrize(
    ("first", "late", "was", "now"),
    [
        ('"2026-01-31T10:00:00"', '"2026-01-31T10:00:00+02:00"', "TIMESTAMP", "VARCHAR"),
        ("1.5", '"2.5"', "DOUBLE", "JSON"),
        ("5", "true", "BIGINT", "JSON"),
        ("true", "1", "BOOLEAN", "JSON"),
    ],
)
def test_json_read_says_where_a_type_of_the_first_records_changes_a_late_value(
    tmp_path, caplog, first, late, was, now
):
    select = _forty_files(tmp_path, first, late)
    assert json_read(duckdb.connect(), select) == select
    (line,) = [record.getMessage() for record in caplog.records]
    assert f"late_fields=0. With every record v would change from {was} to {now}." in line
    assert late not in line


@SAMPLE_IS_READ
def test_json_read_names_the_late_field_it_leaves_out_for_the_type_of_another(tmp_path, caplog):
    select = _forty_files(tmp_path, '{"a": "x"}', '{"a": 5}', note='"late"')
    assert json_read(duckdb.connect(), select) == select
    (line,) = [record.getMessage() for record in caplog.records]
    assert "late_fields=1 (note). With every record v.a would change from VARCHAR to JSON" in line


@pytest.mark.parametrize(
    ("first", "late"),
    [
        ('{"a": 1}', '{"a": 1, "b": "late"}'),
        ('[{"a": 1}]', '[{"a": 1, "b": "late"}]'),
        ('{"c": [{"a": 1}]}', '{"c": [{"a": 1, "b": "late"}]}'),
        ('{"a": null}', '{"a": {"b": "late"}}'),
        ("[]", '["late"]'),
        ("[1]", "[3.25]"),
    ],
)
def test_json_read_keeps_what_comes_late_inside_of_a_column(tmp_path, caplog, first, late):
    con = duckdb.connect()
    read = json_read(con, _forty_files(tmp_path, first, late))
    (value,) = one_row(con.execute(f"SELECT CAST(v AS VARCHAR) FROM ({read}) WHERE id = 39"))
    assert "late" in value or "3.25" in value
    assert not caplog.records


@pytest.mark.parametrize(
    ("first", "late"), [('"2026-01-31"', '"no date"'), ("5", '"x"'), ("true", '"x"')]
)
def test_json_read_takes_every_record_where_the_first_types_cannot_read_it(tmp_path, first, late):
    con = duckdb.connect()
    read = json_read(con, _forty_files(tmp_path, first, late))
    assert reads_every_record(read)
    texts = con.execute(f"SELECT CAST(v AS VARCHAR) FROM ({read}) WHERE id >= 38 ORDER BY id")
    assert [value.strip('"') for (value,) in texts.fetchall()] == [
        first.strip('"'),
        late.strip('"'),
    ]


def test_json_read_keeps_a_type_of_one_file_too(tmp_path, caplog):
    path = tmp_path / "in.json"
    with path.open("w", encoding="utf-8") as file:
        for number in range(20490):
            last = number == 20489
            day, v = ('"2026-01-31"', "5") if last else ("null", '"x"')
            file.write(f'{{"id": {number}, "day": {day}, "v": {v}}}\n')
    con = duckdb.connect()
    select = f"SELECT * FROM read_json_auto('{path.as_posix()}')"
    read = json_read(con, select)
    texts = con.execute(f"SELECT v FROM ({read}) WHERE id >= 20488 ORDER BY id").fetchall()
    assert texts == [("x",), ("5",)]
    if duckdb.__version__.startswith("1."):  # ``day`` is JSON there, which holds the late value
        return
    (line,) = [record.getMessage() for record in caplog.records]
    assert "late_fields=1 (day). With every record v would change from VARCHAR to JSON" in line


def test_the_plain_types_of_a_type():
    said = (
        'STRUCT(a BIGINT, "b (,) ""c" STRUCT(d MAP(VARCHAR, STRUCT(e JSON))[])[], "MAP" "NULL", '
        't TIMESTAMP WITH TIME ZONE[], n "NULL"[])'
    )
    b = '"b (,) ""c"'
    assert _plain_types(said) == {
        ("a",): "BIGINT",
        (b,): "[]",
        (b, "d"): "[]",
        (b, "d", "key"): "VARCHAR",
        (b, "d", "value", "e"): "JSON",
        ('"MAP"',): '"NULL"',
        ("t",): "TIMESTAMP WITH TIME ZONE[]",
        ("n",): '"NULL" []',
    }
    for plain in ("BIGINT", "VARCHAR[]", "TIMESTAMP WITH TIME ZONE", '"NULL"'):
        assert _plain_types(plain) == {(): plain}


def test_the_objects_and_maps_of_a_type():
    said = 'STRUCT(a BIGINT, "b (,) ""c" STRUCT(d MAP(VARCHAR, STRUCT(e JSON))[])[], "MAP" "NULL")'
    b = '"b (,) ""c"'
    assert _objects_and_maps(said) == {
        ("STRUCT",),
        (b, "STRUCT"),
        (b, "d", "MAP"),
        (b, "d", "", "STRUCT"),
    }
    for plain in ("BIGINT[]", "DECIMAL(12,2)", '"NULL"', "TIMESTAMP WITH TIME ZONE", "JSON"):
        assert _objects_and_maps(plain) == set()


# ── the engine, end to end ───────────────────────────────────────────────


@pytest.fixture
def product(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    contract_dir = tmp_path / "product"
    (contract_dir / "data").mkdir(parents=True)
    (contract_dir / "data" / "orders.csv").write_text("id,amount\n1,10\n2,20\n", encoding="utf-8")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(contract_dir)
    monkeypatch.delenv("FLUID_UPSTREAM_CONTRACTS", raising=False)
    return contract_dir


def _local_apply(product: Path, *actions: Dict[str, Any]) -> List[Dict[str, Any]]:
    from fluid_build.providers.local.local import LocalProvider

    provider = LocalProvider(project="local", region="local", anchor_dir=product)
    load = {"op": "load_data", "path": str(product / "data" / "orders.csv"), "table_name": "orders"}
    return provider.apply(actions=[load, *actions])["results"]


def test_local_apply_counts_rows_and_materializes(product):
    """On DuckDB 2.0 the SQL action's row count was lost (``rows: None``) and a
    materialize step fell back to a skipped ``noop`` after writing its file."""
    out = product / "out"
    results = _local_apply(
        product,
        {
            "op": "sql",
            "sql": "SELECT * FROM orders",
            "output_table": "t1",
            "outputs": [str(out / "t1.parquet")],
        },
        {"op": "materialize", "source_table": "t1", "dst": str(out / "copy.csv")},
    )
    assert [r["status"] for r in results] == ["ok", "ok", "ok"], results
    assert results[0]["rows"] == 2
    assert results[1]["rows"] == 2
    assert results[2]["op"] == "materialize"
    assert (out / "copy.csv").read_text(encoding="utf-8").splitlines() == [
        "id,amount",
        "1,10",
        "2,20",
    ]


def test_a_sql_build_reads_a_json_field_that_is_null_at_first(product):
    from fluid_build.providers.local.local import LocalProvider

    out = product / "out" / "back.csv"
    load = {"op": "load_data", "table_name": "parcels", "format": "json"}
    sql = "SELECT id, returned FROM parcels WHERE returned IS NOT NULL"
    results = LocalProvider(project="local", region="local", anchor_dir=product).apply(
        actions=[
            {**load, "path": str(_returned(product / "data", '"2026-01-31"'))},
            {"op": "sql", "sql": sql, "output_table": "back", "outputs": [str(out)]},
        ]
    )["results"]
    assert [r["status"] for r in results] == ["ok", "ok"], results
    assert "90001" in out.read_text(encoding="utf-8")
    assert "2026-01-31" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE made AS SELECT * FROM orders",
        "CREATE TABLE made AS PIVOT orders ON id USING sum(amount)",
        "CREATE TABLE made AS SELECT * FROM orders; SELECT * FROM made; "
        + "INSERT INTO made VALUES (3, 30)",
    ],
    ids=["ctas", "pivot-ctas", "dml-after-a-query"],
)
def test_local_sql_that_returns_no_rows_fails_the_same_on_both_versions(product, sql):
    """1.5 failed on ``None.write_csv``; 2.0 wrote a one-row ``Count`` file (or
    a ``Success`` header, or the rows before the INSERT) and reported ok. Both
    now refuse it and say what to write instead."""
    out = product / "out" / "made.csv"
    results = _local_apply(product, {"op": "sql", "sql": sql, "outputs": [str(out)]})
    assert results[1]["status"] == "error", results
    assert "returns no rows" in results[1]["error"]
    assert "write just the SELECT" in results[1]["error"]
    assert not out.exists()


def test_local_sql_ending_in_a_comment_writes_its_result(product):
    out = product / "out" / "orders.csv"
    sql = "SELECT * FROM orders ORDER BY id; -- every order"
    results = _local_apply(product, {"op": "sql", "sql": sql, "outputs": [str(out)]})
    assert results[1]["status"] == "ok", results
    assert out.read_text(encoding="utf-8").splitlines() == ["id,amount", "1,10", "2,20"]


def test_local_sql_with_a_statement_that_does_not_parse_runs_none_of_it(product):
    """On DuckDB 2.0 the statement ahead of the bad one ran, and the next
    action in the same apply saw the table it made."""
    out = product / "out"
    results = _local_apply(
        product,
        {
            "op": "sql",
            "sql": "CREATE TABLE made AS SELECT * FROM orders; SELEC 1",
            "outputs": [str(out / "bad.csv")],
        },
        {
            "op": "sql",
            "sql": "SELECT count(*) AS n FROM duckdb_tables() WHERE table_name = 'made'",
            "outputs": [str(out / "made.csv")],
        },
    )
    assert [r["status"] for r in results] == ["ok", "error", "ok"], results
    assert (out / "made.csv").read_text(encoding="utf-8").splitlines() == ["n", "0"]


def _sales(con: Any) -> Any:
    con.execute(
        "CREATE TABLE sales AS SELECT * FROM (VALUES ('jan', 1), ('feb', 2), ('jan', 3)) "
        "s(month, amount)"
    )
    return con


def test_a_local_result_duckdb_already_holds_is_copied_to_a_remote_output(tmp_path):
    """``_copy_relation_to_uri`` (an ``s3://`` output) made a view of the
    result, which DuckDB 2.0 refuses for a PIVOT without an IN list. A local
    path stands in for the bucket: the COPY is the same statement."""
    from fluid_build.providers.local.local import LocalProvider

    con = _sales(duckdb.connect())
    rel = con.sql("PIVOT sales ON month USING sum(amount)")
    out = tmp_path / "pivot.parquet"
    provider = LocalProvider(project="local", region="local", anchor_dir=tmp_path)
    provider._copy_relation_to_uri(con, rel, str(out), "parquet")
    assert duckdb.connect().execute(f"SELECT feb, jan FROM '{out}'").fetchall() == [(2, 4)]


def test_contract_tests_writes_a_result_duckdb_already_holds_to_parquet(tmp_path):
    pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    from fluid_build.contract_tests import _execute_sql, _write_output

    rel = _execute_sql(_sales(duckdb.connect()), "PIVOT sales ON month USING sum(amount)")
    out = tmp_path / "pivot.parquet"
    assert _write_output(rel, {"path": str(out), "format": "parquet"}, dry_run=False) == (
        1,
        str(out.resolve()),
    )
    assert duckdb.connect().execute(f"SELECT feb, jan FROM '{out}'").fetchall() == [(2, 4)]


def test_contract_tests_sql_that_returns_no_rows_fails_clearly():
    from fluid_build.contract_tests import LocalProviderError, _execute_sql

    with pytest.raises(LocalProviderError, match="returns no rows"):
        _execute_sql(duckdb.connect(), "CREATE TABLE made AS SELECT 1 AS q")
    assert _execute_sql(duckdb.connect(), "SELECT 1 AS q").fetchall() == [(1,)]


def test_contract_tests_dry_run_counts_a_real_relation(tmp_path):
    from fluid_build.contract_tests import _write_output

    rel = duckdb.connect().sql("SELECT range AS a FROM range(42)")
    out = tmp_path / "out.csv"
    assert _write_output(rel, {"path": str(out), "format": "csv"}, dry_run=True) == (42, None)
    assert not out.exists()


def test_a_remote_landing_is_probed_without_keeping_the_connection_busy(tmp_path, monkeypatch):
    """``_artifact_exists`` probes a remote landing with ``SELECT 1 ... LIMIT 1``
    on the run's own connection; on DuckDB 2.0 a result read only partway keeps
    the connection busy for the next relation read on it."""
    from fluid_build.build_runners.duckdb import runner

    landed = tmp_path / "landed.parquet"
    duckdb.connect().execute(f"COPY (SELECT 1 AS a) TO '{landed}' (FORMAT parquet)")
    monkeypatch.setattr(runner, "_is_remote_uri", lambda _path: True)
    con = duckdb.connect()
    assert runner._artifact_exists(con, str(landed), "read_parquet") is True
    assert con.sql(f"SELECT a FROM read_parquet('{landed}')").fetchall() == [(1,)]
    assert runner._artifact_exists(con, str(tmp_path / "missing.parquet"), "read_parquet") is False


@pytest.mark.parametrize("function", ["postgres_query", "mysql_query", "sqlite_scan", "read_xlsx"])
def test_a_function_of_an_extension_the_sandbox_did_not_load_reads_as_a_refusal(function):
    from fluid_build.providers._duckdb_sandbox import is_sandbox_refusal, is_unloaded_function

    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    with pytest.raises(duckdb.Error) as refused:
        con.execute(f"SELECT * FROM {function}('x', 'y')")
    assert is_unloaded_function(refused.value), refused.value
    assert is_sandbox_refusal(refused.value)


@pytest.mark.skipif(not DUCKDB_2, reason="postgres_scan exists through DuckDB 1.5")
def test_duckdb_2_has_no_postgres_scan_even_with_the_extension_loaded():
    """Why the duckdb runner reads a Postgres source through ATTACH: DuckDB 2.0's
    postgres extension dropped ``postgres_scan``. Not a sandbox refusal either:
    loading the extension would not bring it back."""
    from fluid_build.providers._duckdb_sandbox import is_sandbox_refusal

    try:
        con = secure_duckdb_connect(allow=DuckDBAllowlist.none(), extensions=["postgres"])
    except duckdb.Error as exc:
        raise extension_missing("the postgres extension is not installable here") from exc
    with pytest.raises(duckdb.CatalogException) as missing:
        con.execute("SELECT * FROM postgres_scan('host=127.0.0.1 port=9', 'public', 't')")
    assert "does not exist" in str(missing.value)
    assert not is_sandbox_refusal(missing.value)


def test_an_unknown_function_is_not_a_sandbox_refusal():
    from fluid_build.providers._duckdb_sandbox import is_sandbox_refusal

    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    with pytest.raises(duckdb.Error) as missing:
        con.execute("SELECT * FROM no_such_function_anywhere()")
    assert not is_sandbox_refusal(missing.value)


# ── storage format ───────────────────────────────────────────────────────


def _storage(con, name: str) -> str:
    tags = con.execute(
        "SELECT tags FROM duckdb_databases() WHERE database_name = ?", [name]
    ).fetchall()[0][0]
    return dict(tags)["storage_version"]


def test_storage_compat_config_pins_only_from_duckdb_2():
    assert storage_compat_config((1, 5, 0)) == {}
    assert storage_compat_config((1, 99, 99)) == {}
    for version in ((2, 0, 0), (2, 3, 1), (3, 0, 0)):
        assert storage_compat_config(version) == {
            "storage_compatibility_version": STORAGE_COMPATIBILITY_VERSION
        }
    # What DuckDB 1.5 writes by default: storage version 64, "v1.0.0+".
    assert STORAGE_COMPATIBILITY_VERSION == "v1.0.0"


def test_a_database_file_the_engine_creates_is_readable_by_duckdb_1_5(tmp_path):
    """A 2.x install must not write files a 1.5 one (a tool or an environment still
    pinned below 2) cannot open: 1.5.6 reads storage versions 64 to 68 only."""
    db = tmp_path / "new.duckdb"
    con = secure_duckdb_connect(db, allow=DuckDBAllowlist.none())
    con.execute("CREATE TABLE t AS SELECT 1 AS a")
    # The same format on both: 1.5's own default, which 2.x is pinned to.
    assert _storage(con, "new") == "v1.0.0+"
    assert con.execute("SELECT current_setting('storage_compatibility_version')").fetchall() == [
        (STORAGE_COMPATIBILITY_VERSION if DUCKDB_2 else "v0.10.2",)
    ]


def test_a_new_database_file_has_the_header_duckdb_1_5_writes(tmp_path):
    """Byte-level: storage version 64 in the main header, which DuckDB 1.0 and
    later read; 2.0's own default writes 999 there, which no 1.5 opens."""
    db = tmp_path / "header.duckdb"
    con = secure_duckdb_connect(db, allow=DuckDBAllowlist.none())
    con.execute("CREATE TABLE t AS SELECT 1 AS a")
    con.close()
    header = db.read_bytes()[:20]
    assert header[8:12] == b"DUCK"
    assert int.from_bytes(header[12:20], "little") == 64


def test_an_attached_new_database_follows_the_same_format(tmp_path):
    con = secure_duckdb_connect(
        allow=DuckDBAllowlist.none(),
        before_lock=lambda c: c.execute(f"ATTACH '{tmp_path / 'att.duckdb'}' AS att"),
    )
    con.execute("CREATE TABLE att.t AS SELECT 1 AS a")
    assert _storage(con, "att") == "v1.0.0+"


def test_a_database_file_that_exists_keeps_its_format(tmp_path):
    db = tmp_path / "theirs.duckdb"
    raw = duckdb.connect(str(db))
    raw.execute("CREATE TABLE t AS SELECT 1 AS a")
    before = _storage(raw, "theirs")
    raw.close()

    con = secure_duckdb_connect(db, allow=DuckDBAllowlist.none())
    con.execute("INSERT INTO t VALUES (2)")
    assert _storage(con, "theirs") == before
    assert con.execute("SELECT count(*) FROM t").fetchall() == [(2,)]
    con.close()
    con = secure_duckdb_connect(db, allow=DuckDBAllowlist.none(), read_only=True)
    assert con.execute("SELECT count(*) FROM t").fetchall() == [(2,)]


@pytest.mark.skipif(not DUCKDB_2, reason="only 2.x has a newer format to choose")
def test_a_callers_own_storage_setting_wins(tmp_path):
    db = tmp_path / "latest.duckdb"
    con = secure_duckdb_connect(
        db, allow=DuckDBAllowlist.none(), config={"storage_compatibility_version": "latest"}
    )
    con.execute("CREATE TABLE t AS SELECT 1 AS a")
    assert _storage(con, "latest").startswith("v2.")


def test_the_storage_setting_is_locked_with_the_rest(tmp_path):
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    with pytest.raises(duckdb.Error):
        con.execute("SET storage_compatibility_version = 'latest'")


# ── no partial reads in DuckDB code ──────────────────────────────────────

#: Reads that DuckDB 2.0 removed from relations or ``con.execute()`` results, or
#: that leave a result open (the connection stays busy until it is drained):
#: ``fetchone``/``fetchmany`` (``first_row`` replaces them), the Arrow batch
#: readers, ``rel.arrow()``. Caught separately: a relation's argument-less
#: ``execute()`` (gone), and an ``execute()`` of a query whose result is thrown
#: away unread (open until the next ``execute()``). ``rel.pl()`` is not listed:
#: relations keep it in 2.0.
_PARTIAL_OR_GONE = frozenset(
    {"fetchone", "fetchmany", "fetch_df_chunk", "fetch_arrow_table", "fetch_record_batch"}
    | {"fetch_arrow_reader", "record_batch", "arrow"}
)

#: Modules whose ``fetchone`` (or ``execute``) belongs to another client, never
#: DuckDB's; each must keep importing no DuckDB.
_OTHER_CLIENTS = {
    "fluid_build/cli/doctor.py": "sqlite3 / Snowflake connector cursors",
    "fluid_build/cli/workspace.py": "sqlite3 workspace registry",
    "fluid_build/copilot/catalog/snowflake.py": "Snowflake connector cursor",
    "fluid_build/copilot/store/backends/sqlite.py": "sqlite3 connection",
    "fluid_build/forge_datamodel/from_ddl/snowflake_dumper.py": "Snowflake connector cursor",
    "fluid_build/providers/gcp/util/auth.py": "googleapiclient request .execute()",
    "fluid_build/output_ports/mcp/drivers/postgres.py": "psycopg cursor health probe",
    "fluid_build/output_ports/mcp/drivers/snowflake.py": "Snowflake cursor health probe",
    "fluid_build/spark/runner/forge_spark_runner.py": "Iceberg's Spark actions' .execute()",
}

#: The start of a statement that returns rows, for an ``execute()`` whose result
#: is thrown away.
_QUERY_START = re.compile(
    r"\s*(SELECT|WITH|FROM|TABLE|VALUES|DESCRIBE|SHOW|SUMMARIZE|PRAGMA|CALL|EXPLAIN|PIVOT)\b",
    re.IGNORECASE,
)


def _literal_start(node: ast.expr) -> str:
    """The leading literal text of a ``str`` or f-string argument, else ``""``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return ""


def _unread_query(node: ast.AST) -> bool:
    """``<x>.execute("SELECT ...")`` as a statement of its own: its rows are never read."""
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
        return False
    call = node.value
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "execute"
        and bool(call.args)
        and bool(_QUERY_START.match(_literal_start(call.args[0])))
    )


def _partial_reads(path: Path) -> List[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    where = path.relative_to(REPO_ROOT).as_posix() if REPO_ROOT in path.parents else path.name
    found = [
        f"{where}:{node.lineno} .{node.func.attr}()"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and (
            node.func.attr in _PARTIAL_OR_GONE
            or (node.func.attr == "execute" and not node.args and not node.keywords)
        )
    ]
    found += [
        f"{where}:{node.lineno} unread .execute()" for node in ast.walk(tree) if _unread_query(node)
    ]
    return found


@pytest.mark.parametrize(
    "shape",
    [
        "con.execute('select 1').fetchone()\n",
        "rel.aggregate('count(*)').fetchone()[0]\n",
        "con.execute('select 1').fetchmany(2)\n",
        "con.execute('select 1').fetch_arrow_table()\n",
        "rel.fetch_df_chunk()\n",
        "con.execute('select 1').fetch_record_batch(10)\n",
        "rel.fetch_arrow_reader(1000)\n",
        "rel.record_batch()\n",
        "rel.arrow()\n",
        "rel.execute()\n",
        "con.execute('SELECT 1')\n",
        "con.execute(f'select count(*) FROM {table}')\n",
        "con.execute('DESCRIBE t')\n",
    ],
)
def test_the_partial_read_detector_catches_each_shape(shape, tmp_path):
    sample = tmp_path / "probe.py"
    sample.write_text(shape, encoding="utf-8")
    assert _partial_reads(sample), shape


@pytest.mark.parametrize(
    "shape",
    [
        "con.execute('SELECT 1').fetchall()\n",
        "rows = con.execute('SELECT 1')\n",
        "con.execute('CREATE TABLE t AS SELECT 1')\n",
        "con.execute(f'COPY ({select}) TO {path}')\n",
        "con.execute(sql)\n",
    ],
)
def test_the_partial_read_detector_leaves_a_read_or_a_write_alone(shape, tmp_path):
    sample = tmp_path / "probe.py"
    sample.write_text(shape, encoding="utf-8")
    assert not _partial_reads(sample), shape


def test_no_partial_reads_in_duckdb_code():
    offenders, scanned = [], 0
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.relative_to(REPO_ROOT).as_posix() in _OTHER_CLIENTS:
            continue
        scanned += 1
        offenders.extend(_partial_reads(path))
    # A fence that scans nothing passes; it must see the DuckDB modules.
    assert scanned > 500, scanned
    assert not offenders, (
        "On DuckDB 2.0 a relation has no fetchone/fetchmany, and a con.execute() "
        "result read partway keeps its connection busy (the next relation read, "
        "register or create_function raises ResourceInUseException). Use "
        "fluid_build.providers._duckdb_compat.first_row with a one-row query; if the "
        "call is another database's client, list the module in _OTHER_CLIENTS:\n  "
        + "\n  ".join(offenders)
    )


def test_every_other_client_module_still_needs_its_exemption():
    """An exemption outlives its reason silently; a stale one would hide DuckDB code."""
    for module in _OTHER_CLIENTS:
        path = REPO_ROOT / module
        assert path.is_file(), module
        assert _partial_reads(path), f"{module} no longer needs its exemption; drop it"
        # The exemption is for another client's calls: DuckDB code there would
        # go unchecked.
        assert not re.search(
            r"import duckdb|from duckdb|secure_duckdb_connect", path.read_text(encoding="utf-8")
        ), f"{module} now uses DuckDB; it cannot stay exempt"


class TestLocalOutputTable:
    """``output_table`` is built from the relation of the SQL, not from its text.

    The text used to be run a second time inside ``CREATE TABLE ... AS SELECT *
    FROM (<sql>)``. SQL of several statements, or with a comment after its last
    ``;``, does not parse there, and a retry ran every statement again.
    """

    COUNTED_INSERT = (
        "CREATE TABLE IF NOT EXISTS log(x INTEGER); INSERT INTO log VALUES (1); "
        "SELECT count(*)::INTEGER AS n FROM log"
    )

    @staticmethod
    def _run(product: Path, sql: str) -> Dict[str, Any]:
        out = product / "out" / "t1.csv"
        action = {"op": "sql", "sql": sql, "output_table": "t1", "outputs": [str(out)]}
        copy = {"op": "materialize", "source_table": "t1", "dst": str(product / "out" / "c.csv")}
        _, ran, copied = _local_apply(product, action, copy)
        ran["copied"] = copied["status"]
        for name in ("t1", "c"):
            path = product / "out" / f"{name}.csv"
            ran[name] = path.read_text(encoding="utf-8").split() if path.exists() else None
        return ran

    @staticmethod
    def _flaky_reads(monkeypatch, failures: int) -> List[int]:
        """``flaky(x)`` is ``x``, after *failures* transient errors while rows are read."""
        from fluid_build.providers.local.local import LocalProvider

        calls: List[int] = []

        def flaky(x: int) -> int:
            calls.append(x)
            if len(calls) <= failures:
                raise OSError("connection reset by peer")
            return x

        real = LocalProvider._connect

        def connect(self, *args, **kwargs):
            con = real(self, *args, **kwargs)
            con.create_function("flaky", flaky, ["INTEGER"], "INTEGER", side_effects=True)
            return con

        monkeypatch.setattr(LocalProvider, "_connect", connect)
        monkeypatch.setattr("time.sleep", lambda _seconds: None)  # no wait between attempts
        return calls

    @staticmethod
    def _fail_after(monkeypatch, name: str) -> List[int]:
        """The first call of *name* in the provider does its work, then raises a transient error."""
        import contextlib

        from fluid_build.providers.local import local

        real, calls = getattr(local, name), []

        def once(done: Any = None) -> Any:
            calls.append(1)
            if len(calls) == 1:
                raise duckdb.IOException("IO Error: connection reset")
            return done

        @contextlib.contextmanager
        def view(*args):
            with real(*args) as read:
                yield read
                once()

        def query(*args):
            return once(real(*args))

        monkeypatch.setattr(local, name, view if name == "relation_view" else query)
        monkeypatch.setattr("time.sleep", lambda _seconds: None)  # no wait between attempts
        return calls

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1 AS n; -- done",
            "SELECT 1 AS n; /* done */",
            "SELECT 1 AS n;;",
            "SELECT 1 AS n -- done",
            "CREATE TEMP TABLE s AS SELECT 1 AS n; SELECT * FROM s",
            COUNTED_INSERT,
        ],
    )
    def test_sql_lands_its_rows_whatever_its_shape(self, product, sql):
        ran = self._run(product, sql)
        assert (ran["status"], ran["copied"]) == ("ok", "ok"), ran
        assert ran["t1"] == ran["c"] == ["n", "1"]
        assert ran["rows"] == 1

    def test_the_sql_runs_once_for_the_table_the_file_and_the_count(self, product):
        ran = self._run(product, "SELECT i AS n FROM range(1000) r(i) WHERE random() < 0.5")
        assert ran["status"] == "ok", ran
        assert ran["t1"] == ran["c"]
        assert ran["rows"] == len(ran["t1"]) - 1  # without the header

    @pytest.mark.parametrize("kind", ["TABLE", "VIEW"])
    def test_a_temp_object_of_the_same_name_is_not_read_instead(self, product, kind):
        rows = "SELECT id AS n, amount FROM orders"
        ran = self._run(product, f"CREATE TEMP {kind} T1 AS {rows}; SELECT n FROM t1 WHERE n = 1")
        assert ran["t1"] == ran["c"] == ["n", "1"], ran
        assert ran["rows"] == 1

    @pytest.mark.parametrize("kind", ["TABLE", "VIEW"])
    def test_nor_by_the_copy_to_an_object_store(self, product, monkeypatch, kind):
        """That copy reads through a view, where DuckDB 2.x drops the database from a name."""
        from fluid_build.providers.local import local

        copied = product / "object.csv"
        real = local.LocalProvider._copy_relation_to_uri
        monkeypatch.setattr(local.LocalProvider, "_attach_object_stores", lambda *_args: None)
        monkeypatch.setattr(
            local.LocalProvider,
            "_copy_relation_to_uri",
            lambda self, con, rel, _uri, fmt: real(self, con, rel, str(copied), fmt),
        )
        rows = "SELECT id AS n FROM orders"
        action = {
            "op": "sql",
            "sql": f"CREATE TEMP {kind} t1 AS {rows}; SELECT 100 AS n",
            "output_table": "t1",
            "outputs": [{"path": "s3://shelf/t1.csv", "format": "csv"}],
        }
        result = _local_apply(product, action)[1]
        assert result["status"] == "ok", result
        assert copied.read_text(encoding="utf-8").split() == ["n", "100"]

    def test_sql_may_read_the_table_it_replaces(self, product):
        out = str(product / "out" / "t1.csv")
        first = {"op": "sql", "sql": "SELECT id FROM orders", "output_table": "t1"}
        again = {**first, "sql": "SELECT id + 10 AS id FROM t1 ORDER BY id", "outputs": [out]}
        results = _local_apply(product, first, again)
        assert results[2]["status"] == "ok", results
        assert Path(out).read_text(encoding="utf-8").split() == ["id", "11", "12"]

    def test_an_error_while_the_rows_are_read_is_retried(self, product, monkeypatch):
        calls = self._flaky_reads(monkeypatch, failures=1)
        ran = self._run(product, "SELECT flaky(1) AS n")
        assert (ran["status"], ran["c"]) == ("ok", ["n", "1"]), ran
        assert calls == [1, 1]  # the failed read and the retried one, no third for the file

    def test_a_retried_read_does_not_repeat_the_statements_before_it(self, product, monkeypatch):
        self._flaky_reads(monkeypatch, failures=1)
        ran = self._run(product, self.COUNTED_INSERT.replace("count(*)::INTEGER", "flaky(x)"))
        assert ran["status"] == "ok", ran
        assert ran["c"] == ["n", "1"]  # one row: the INSERT ran once

    def test_a_retried_table_build_does_not_insert_again(self, product, monkeypatch):
        calls = self._fail_after(monkeypatch, "relation_view")
        _, _, ran, after = _local_apply(
            product,
            {"op": "sql", "sql": "CREATE TABLE log(x INTEGER); SELECT 1 AS made"},
            {
                "op": "sql",
                "sql": "INSERT INTO log VALUES (3) RETURNING x AS n",
                "output_table": "t1",
            },
            {"op": "sql", "sql": "SELECT * FROM log"},
        )
        assert (ran["status"], ran["rows"], len(calls)) == ("ok", 1, 2), ran
        assert after["rows"] == 1, after  # inserted once

    def test_several_statements_get_one_attempt(self, product, monkeypatch):
        calls = self._fail_after(monkeypatch, "query_relation")
        ran = self._run(product, self.COUNTED_INSERT)
        assert ran["status"] == "error", ran
        assert "connection reset" in ran["error"]
        assert (len(calls), ran["t1"], ran["c"]) == (1, None, None)

    def test_one_statement_is_still_retried(self, product, monkeypatch):
        calls = self._fail_after(monkeypatch, "query_relation")
        ran = self._run(product, "SELECT 1 AS n; -- done")
        assert (ran["status"], ran["c"], len(calls)) == ("ok", ["n", "1"], 2), ran
