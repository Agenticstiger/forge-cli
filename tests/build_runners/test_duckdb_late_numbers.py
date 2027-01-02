# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A fraction that comes after the rows from which DuckDB takes the types of a file. In a column of
whole numbers the reader makes ``4`` of ``3.7``, and the run ended with success."""

from __future__ import annotations

import re
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build._errors import SchemaDriftError  # noqa: E402
from fluid_build.build_runners.duckdb._late_csv import _TYPES, with_types  # noqa: E402
from fluid_build.providers._duckdb_sandbox import duckdb_version  # noqa: E402

from .test_duckdb_csv_declared_types import contract, load, put, records  # noqa: E402

BEFORE, PREVIEW = "0.7.7", "0.8.0-preview.1"
VERSIONS = [BEFORE, PREVIEW]
DUCKDB_2 = duckdb_version(duckdb) >= (2, 0, 0)
KINDS = ["csv", "ndjson"]
#: More rows than DuckDB reads the types of a file from.
MANY = 20_700
LAST = MANY - 1
LARGE = 9007199254740993
OUT = Path("out/loans.parquet")


def _looks_at_every_record() -> bool:
    """DuckDB 1.5.0 takes the types of one JSON file from all of its records: none comes late."""
    return duckdb.__version__ == "1.5.0"


def _without_times(said: str) -> str:
    """``said`` without the times and the duration of a run, which can have the digits of a value."""
    return re.sub(r'\d\d:\d\d:\d\d|"duration_seconds": [\d.e-]+', "", said)


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def numbered(
    kind: str, path: str, values: Dict[int, str], rows: int = MANY, first: int = 0
) -> None:
    """``rows`` records of ``id`` and a whole number ``v``; ``values`` are written as they are."""
    cells = [(n, values.get(n, str(n))) for n in range(first, first + rows)]
    if kind == "csv":
        put(path, "id,v\n" + "".join(f"{n},{v}\n" for n, v in cells))
    elif rows == MANY and _looks_at_every_record():
        pytest.skip("this DuckDB looks at every record of one JSON file")
    else:
        put(path, "".join(f'{{"id": {n}, "v": {v}}}\n' for n, v in cells))


def product(version: str, stream: str, declared: Optional[str] = None, **kwargs: Any) -> Any:
    columns = {"id": "bigint", **({"v": declared} if declared else {})}
    return contract(version, columns=columns, streams=[f"./{stream}"], **kwargs)


def ran(document: Any, work: Path) -> Any:
    try:
        return load(document, work)
    except SchemaDriftError:
        return "drift"


def held(path: str = "out/loans.parquet") -> Tuple[Optional[str], Dict[int, Any]]:
    """The type of ``v`` in the output, and ``{id: v}``."""
    if not Path(path).exists():
        return None, {}
    con = duckdb.connect()
    sql = f"SELECT id, v FROM read_parquet('{path}')"
    rows = con.execute(sql).fetchall()
    return con.execute(f"DESCRIBE {sql}").fetchall()[1][1], dict(rows)


def told(caplog: pytest.LogCaptureFixture, what: str) -> List[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(what)]


# ── A load of a whole source ─────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_late_fraction_lands_as_an_early_one(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    results = []
    for place, other in ((0, LAST), (LAST, 0)):
        numbered(kind, f"in.{kind}", {place: "3.7", other: "0"})
        assert load(product(version, f"in.{kind}"), work) == 0
        duck, rows = held()
        fraction, nought = rows.pop(place), rows.pop(other)
        assert (duck, fraction, nought) == ("DOUBLE", 3.7, 0.0)
        results.append(rows)
        OUT.unlink()
    assert results[0] == results[1]
    assert not told(caplog, "duckdb.csv") and not told(caplog, "duckdb.json")


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("value", ["3.0", "1e3", "12.", "-007", ""])
def test_a_late_number_that_loses_nothing_leaves_whole_numbers(
    work: Path, version: str, value: str
) -> None:
    numbered("csv", "in.csv", {LAST: value, 5: str(LARGE)})
    assert load(product(version, "in.csv"), work) == 0
    duck, rows = held()
    assert (duck, rows[5]) == ("BIGINT", LARGE)
    assert rows[LAST] == (int(float(value)) if value else None)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("value", ["007", "+41791234567"])
def test_a_late_postcode_or_telephone_number_stays_a_text(
    work: Path, version: str, value: str
) -> None:
    numbered("csv", "in.csv", {LAST: value})
    assert load(product(version, "in.csv"), work) == 0
    duck, rows = held()
    assert (duck, rows[LAST], rows[7]) == ("VARCHAR", value, "7")


@pytest.mark.parametrize(("declared", "duck"), [("integer", "BIGINT"), ("string", "VARCHAR")])
def test_a_contract_that_says_what_it_is_decides(work: Path, declared: str, duck: str) -> None:
    """Before FLUID 0.8, where a column lands as the file is read: ``007`` is the number 7 in a
    column that is declared as whole numbers."""
    numbered("csv", "in.csv", {LAST: "007"})
    assert load(product(BEFORE, "in.csv", declared, policy="evolve_all"), work) == 0
    assert (held()[0], str(held()[1][LAST])) == (duck, "7" if declared == "integer" else "007")


@pytest.mark.parametrize("version", VERSIONS)
def test_one_fraction_changes_no_large_number(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """A double does not hold 9007199254740993: it stays, the fraction is rounded, and it is said.
    From FLUID 0.8 on the run stops."""
    numbered("csv", "in.csv", {5: str(LARGE), LAST: "3.7"})
    if version == PREVIEW:
        assert load(product(version, "in.csv"), work) == 1 and not OUT.exists()
        line = " ".join(records(work).split())
    else:
        assert load(product(version, "in.csv"), work) == 0
        duck, rows = held()
        assert (duck, rows[5], rows[LAST]) == ("BIGINT", LARGE, 4)
        (line,) = told(caplog, "duckdb.late_values.left_out")
    assert "column 'v' (a DOUBLE does not hold every other number of it)" in line
    assert "3.7" not in line and str(LARGE) not in line


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", KINDS)
def test_in_the_last_of_many_files(work: Path, kind: str, version: str) -> None:
    for number in range(40):
        numbered(kind, f"in/p{number:02}.{kind}", {39: "3.7"}, rows=1, first=number)
    assert load(product(version, f"in/*.{kind}"), work) == 0
    assert held() == ("DOUBLE", {number: 3.7 if number == 39 else number for number in range(40)})


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", KINDS)
def test_beside_a_folder(work: Path, kind: str, version: str) -> None:
    """A column that a folder names is not in the file, and the reader takes no type for it."""
    numbered(kind, f"year=2026/late.{kind}", {LAST: "3.7"})
    assert load(product(version, f"year=*/late.{kind}"), work) == 0
    assert (held()[0], held()[1][LAST]) == ("DOUBLE", 3.7)
    con = duckdb.connect()
    assert con.execute(f"SELECT DISTINCT year FROM '{OUT}'").fetchall() == [(2026,)]


@pytest.mark.parametrize("kind", KINDS)
def test_a_declared_column_stops_from_08_on_and_under_strict(
    work: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    numbered(kind, f"in.{kind}", {LAST: "3.7"})
    for version, policy in ((PREVIEW, None), (BEFORE, "strict")):
        assert ran(product(version, f"in.{kind}", "integer", policy=policy), work) == 1
        assert held() == (None, {})
        said = " ".join((capsys.readouterr().out + records(work)).split())
        assert "column 'v', declared integer" in said
        assert "3.7" not in _without_times(said)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("kind", "value"), [("csv", "north"), ("ndjson", '"north"'), ("ndjson", '"3.7"')]
)
def test_a_late_word_stops_as_it_did(work: Path, kind: str, value: str, version: str) -> None:
    numbered(kind, f"in.{kind}", {LAST: value})
    assert load(product(version, f"in.{kind}"), work) == 1
    assert held() == (None, {})


def test_a_masked_column_keeps_the_pseudonyms_it_has(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a double ``8`` would be masked as the text ``8.0``, and no earlier pseudonym would match."""
    monkeypatch.setenv("FLUID_PII_HASH_SECRET", "a salt of more than sixteen bytes")
    masks: List[Dict[int, Any]] = []
    for value in ("1", "3.7"):
        numbered("csv", "in.csv", {LAST: value})
        document = product(BEFORE, "in.csv", "string", policy="evolve_all")
        document["exposes"][0]["policy"] = {
            "privacy": {"masking": [{"column": "v", "strategy": "hash"}]}
        }
        assert load(document, work) == 0
        masks.append(held()[1])
        OUT.unlink()
    last = [rows.pop(LAST) for rows in masks]
    assert masks[0][7] != "7" and last[0] != last[1]
    assert masks[0] == masks[1]


# ── A table that is there ────────────────────────────────────────────────


def appended(
    work: Path, version: str, kind: str, first: str, later: Dict[int, str], declared: Any = None
) -> Tuple[Optional[str], Dict[int, Any]]:
    """What an append leaves: a file of three rows with ``first``, and one with ``later``."""
    numbered(kind, f"in.{kind}", {-10: "1", -9: first, -8: "2"}, rows=3, first=-10)
    document = product(version, f"in.{kind}", declared, mode="incremental_append")
    assert load(document, work) == 0
    numbered(kind, f"in.{kind}", later)
    assert load(document, work) == 0
    return held()


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", KINDS)
def test_an_append_leaves_the_type_and_the_rows_of_the_table(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    if version == PREVIEW:
        with pytest.raises(AssertionError):  # the second load
            appended(work, version, kind, str(LARGE), {LAST: "3.7"})
        assert held()[0] == "BIGINT" and held()[1][-9] == LARGE and max(held()[1]) < 0
        line = " ".join(records(work).split())
    else:
        duck, rows = appended(work, version, kind, str(LARGE), {LAST: "3.7"})
        assert (duck, rows[-9], rows[7], rows[LAST]) == ("BIGINT", LARGE, 7, 4)
        (line,) = told(caplog, "duckdb.late_values.left_out")
    assert "column 'v' (it does not fit the table that the rows go to)" in line
    assert "3.7" not in line


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", KINDS)
def test_an_append_takes_a_fraction_that_the_table_holds(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    duck, rows = appended(work, version, kind, "0.5", {LAST: "3.7"})
    assert (duck, rows[-9], rows[7], rows[LAST]) == ("DOUBLE", 0.5, 7.0, 3.7)
    assert not told(caplog, "duckdb.csv") and not told(caplog, "duckdb.json")


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("value", ["007", "3.7"])
def test_an_append_to_texts_takes_the_text(
    work: Path, caplog: pytest.LogCaptureFixture, version: str, value: str
) -> None:
    duck, rows = appended(work, version, "csv", "0123", {LAST: value})
    assert (duck, rows[-9], rows[7], rows[LAST]) == ("VARCHAR", "0123", "7", value)
    assert not told(caplog, "duckdb.csv")


LATE = ['"t124"', "537.25", "-482", "12345678901234568014", "false", '{"k": 1}', '"10:30"']


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("policy", [None, "evolve_all"])
@pytest.mark.parametrize("late", LATE)
@pytest.mark.parametrize("declared", ["date", "timestamp", "boolean"])
def test_a_late_value_that_a_declared_column_cannot_hold(
    work: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    declared: str,
    late: str,
    policy: Optional[str],
    version: str,
) -> None:
    """After many records without a value. From FLUID 0.8 on it stops the run. Before, the table
    stays what it is, the value is left out, and a warning names the column."""
    if late == "false" and declared == "boolean":
        pytest.skip("it can")
    first = {"date": '"2026-01-31"', "timestamp": '"2026-01-31T10:00:00"', "boolean": "true"}
    put("in/a.ndjson", f'{{"id": 1, "v": {first[declared]}}}\n')
    document = product(version, "in/*.ndjson", declared, mode="incremental_append", policy=policy)
    assert load(document, work) == 0
    before = held()
    Path("in/a.ndjson").unlink()
    for number in range(40):
        value = late if number == 39 else "null"
        put(f"in/b{number:02}.ndjson", f'{{"id": {100 + number}, "v": {value}}}\n')
    capsys.readouterr()
    code = ran(document, work)
    said = " ".join((capsys.readouterr().out + records(work) + caplog.text).split())
    assert late.strip('"') not in _without_times(said)
    if version == BEFORE and policy and not DUCKDB_2:
        # A column without a value is JSON there, which holds all of them, and evolve_all takes it.
        assert held() == before if code else told(caplog, "duckdb.declared_types.not_as_declared")
    elif version == PREVIEW or not told(caplog, "duckdb.late_values.left_out"):
        assert code != 0 and held() == before
    else:
        assert code == 0 and held()[0] == before[0] and held()[1][139] is None


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("declared", "first", "late"),
    [
        ("date", '"2026-01-31"', '"2026-02-01"'),
        ("timestamp", '"2026-01-31T10:00:00"', '"2026-02-01T10:00:00"'),
        ("timestamp", '"2026-01-31T10:00:00"', '"2026-02-01"'),
        ("string", '"x"', "5"),
        ("double", "1.5", "7"),
        ("bigint", "1", "7"),
    ],
)
def test_a_late_value_that_it_can_hold_lands(
    work: Path, declared: str, first: str, late: str, version: str
) -> None:
    put("in/a.ndjson", f'{{"id": 1, "v": {first}}}\n')
    document = product(version, "in/*.ndjson", declared, mode="incremental_append")
    assert load(document, work) == 0
    kind = held()[0]
    Path("in/a.ndjson").unlink()
    for number in range(40):
        value = late if number == 39 else "null"
        put(f"in/b{number:02}.ndjson", f'{{"id": {100 + number}, "v": {value}}}\n')
    assert load(document, work) == 0
    duck, rows = held()
    assert duck == kind and rows[1] is not None
    if version == PREVIEW or declared != "string":
        assert str(rows[139]).startswith(late.strip('"').replace("T", " "))


def test_the_position_stays_a_number(work: Path) -> None:
    """Compared as a text, 10 comes before 9, and the next load would leave rows out."""
    document = product(BEFORE, "in.csv", mode="incremental_append")
    document["builds"][0]["properties"]["source"]["cursor_field"] = "v"
    numbered("csv", "in.csv", {LAST: "0020699"})
    assert load(document, work) == 0
    assert held()[0] == "BIGINT"
    numbered("csv", "in.csv", {}, rows=MANY + 100_000)
    assert load(document, work) == 0
    assert len(held()[1]) == MANY + 100_000


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("sink", ["csv", "json"])
def test_an_append_to_a_file_of_texts_or_of_json(work: Path, sink: str, kind: str) -> None:
    """A JSON output is read back by the declared types, and written anew: an earlier ``3.7`` of a
    column that is declared as whole numbers came back as ``4``, and a time of day was cut off."""
    columns = {"id": "bigint", "v": "integer", "day": "date"}
    document = contract(
        BEFORE,
        columns=columns,
        streams=[f"./in.{kind}"],
        mode="incremental_append",
        policy="evolve_all",
    )
    out = f"out/loans.{sink}"
    document["builds"][0]["properties"]["sink"] = {"format": sink}
    document["exposes"][0]["binding"].update(format=sink, location={"path": f"./{out}"})
    for first, v in ((0, "3.7"), (MANY, str(LARGE)), (2 * MANY, "5")):
        rows = [(n, v if n == first + LAST else "8") for n in range(first, first + MANY)]
        days = [f"2026-01-31 10:{n % 60:02}:00" for n, _ in rows]
        if kind == "csv":
            lines = [f"{n},{v},{day}" for (n, v), day in zip(rows, days, strict=True)]
            put("in.csv", "\n".join(["id,v,day", *lines]) + "\n")
        elif _looks_at_every_record():
            pytest.skip("this DuckDB looks at every record of one JSON file")
        else:
            put(
                "in.ndjson",
                "".join(
                    f'{{"id": {n}, "v": {v}, "day": "{day}"}}\n'
                    for (n, v), day in zip(rows, days, strict=True)
                ),
            )
        assert load(document, work) == 0
    reader = {"csv": "read_csv", "json": "read_json"}[sink]
    con = duckdb.connect()
    texts = con.execute(
        f"SELECT id, v, day FROM {reader}('{out}', columns={{'id': 'BIGINT', 'v': 'VARCHAR', "
        "'day': 'VARCHAR'}) ORDER BY id"
    ).fetchall()
    assert len(texts) == 3 * MANY
    late = {row[0]: row[1] for row in texts}
    assert [late[LAST], late[MANY + LAST], late[2 * MANY + LAST]] == ["3.7", str(LARGE), "5"]
    assert {float(row[1]) for row in texts if row[0] % MANY != LAST} == {8.0}
    assert all(row[2] == f"2026-01-31 10:{row[0] % MANY % 60:02}:00" for row in texts[:MANY])


@pytest.mark.parametrize("declared", ["integer", "double", "decimal(12,2)"])
@pytest.mark.parametrize(
    "runs",
    [
        [["8", str(LARGE)], ["3.75", "0.1"], ["7"], ["2.5"]],
        [["-1", "-0.5"], ["7"]],
        [["8"], ["x7"], ["9"]],
        [["8"], ["9"], ["12345678901234567890"]],
    ],
    ids=["whole numbers and fractions", "a fraction", "a text", "a huge number"],
)
def test_a_number_of_a_json_output_is_written_again_as_it_is(
    work: Path, runs: List[List[str]], declared: str
) -> None:
    """Each line of the file is the same after more runs, whatever is declared, and new."""
    document = product(BEFORE, "in.csv", declared, mode="incremental_append", policy="evolve_all")
    document["builds"][0]["properties"]["sink"] = {"format": "json"}
    document["exposes"][0]["binding"].update(format="json", location={"path": "./out/loans.json"})
    before: List[str] = []
    for number, values in enumerate(runs):
        rows = [f"{10 * number + n},{value}" for n, value in enumerate(values)]
        put("in.csv", "\n".join(["id,v", *rows]) + "\n")
        assert load(document, work) == 0
        lines = Path("out/loans.json").read_text(encoding="utf-8").splitlines()
        assert lines[: len(before)] == before and len(lines) == len(before) + len(values)
        before = lines


# ── What it costs ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("version", "first", "declared", "more"),
    [
        (BEFORE, "1", "integer", 2),
        (BEFORE, "a", "string", 2),
        (PREVIEW, "1", None, 2),
        (PREVIEW, "a", None, 2),
    ],
    ids=["whole numbers", "none", "whole numbers, not declared", "none, not declared"],
)
def test_a_file_over_http_is_fetched_once_more(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    first: str,
    declared: Optional[str],
    more: int,
) -> None:
    """A HEAD and a GET: each row is asked once, for its quotes and its numbers together."""
    from fluid_build.build_runners.duckdb import _late_read  # noqa: E402

    probe = duckdb.connect()
    try:
        probe.execute("SET autoinstall_known_extensions=false")
        probe.execute("LOAD httpfs")
    except duckdb.Error:
        pytest.skip("DuckDB's httpfs extension is not installed here")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    put("served/p.csv", f"k,w\n{first},1.5\n")

    def requests() -> int:
        seen: List[str] = []

        class Served(SimpleHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                seen.append(str(args))

        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(Served, directory=str(work / "served"))
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            address = f"http://127.0.0.1:{server.server_address[1]}/p.csv"
            columns = {"w": "double", **({"k": declared} if declared else {})}
            document = contract(version, columns=columns, streams=["p"])
            source = document["builds"][0]["properties"]["source"]
            source.update(kind="http", connection={"uri": address}, reader={"format": "csv"})
            assert load(document, work) == 0
        finally:
            server.shutdown()
            server.server_close()
        OUT.unlink()
        return len(seen)

    checked = requests()
    monkeypatch.setattr(_late_read, "csv_as_written", lambda con, sql, *args: (sql, {}))
    assert checked == requests() + more


def test_the_types_in_a_read_with_names_full_of_quotes() -> None:
    """The header of a file gives the names. A pattern that can take a quote in two ways would try
    every way, and each quote more would double the time."""
    types = {"': '": "BIGINT", "a', 'b": "DOUBLE", "''": "VARCHAR"}
    first = with_types("SELECT * FROM read_csv_auto('a.csv')", types)
    both = with_types(first, {"c": "BOOLEAN", "''": "DATE"})
    assert both.count("types={") == 1 and "'a'', ''b': 'DOUBLE'" in both
    assert "'''''': 'DATE'" in both and "'''''': 'VARCHAR'" not in both
    assert _TYPES.search(", types={'': '" + "'''': '" * 200) is None
