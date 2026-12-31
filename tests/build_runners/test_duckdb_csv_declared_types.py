# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A CSV file has no types: a DuckDB build of a FLUID 0.8 contract reads it with the declared
ones, so a library's loans land as the contract says. A contract of 0.7 reads it as before, but for a column its load would stop at.
"""

from __future__ import annotations

import glob
import json
import logging
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402
from fluid_build.cli import main  # noqa: E402

PREVIEW = "0.8.0-preview.1"
PRODUCT = "bronze.library.loans"
#: A postal code with a leading zero, and amounts that a decimal holds exactly.
ROWS = "id,zip,amount\n1,01067,10.50\n2,80331,20.10\n3,00123,0.10\n"


def contract(
    version: str = PREVIEW,
    *,
    columns: Optional[Dict[str, str]] = None,
    streams: Optional[List[str]] = None,
    options: Optional[Dict[str, Any]] = None,
    policy: Optional[str] = None,
    mode: str = "full_refresh",
    **expose_extra: Any,
) -> Dict[str, Any]:
    columns = columns or {"id": "integer", "zip": "string", "amount": "decimal(12,2)"}
    source: Dict[str, Any] = {
        "kind": "filesystem",
        "mode": mode,
        "connection": {},
        "streams": streams or ["./loans.csv"],
    }
    if options:
        source["reader"] = {"format": "csv", "options": options}
    if mode != "full_refresh":
        source["cursor_field"] = "id"
    body: Dict[str, Any] = {"schema": [{"name": n, "type": t} for n, t in columns.items()]}
    if policy:
        body["schemaPolicy"] = policy
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "./out/loans.parquet"},
        },
        "contract": body,
        **expose_extra,
    }
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "productType": "SDP", "owner": {"team": "library"}},
        "builds": [
            {
                "id": "load",
                "pattern": "acquisition",
                "engine": "duckdb",
                "capabilities": [mode],
                "properties": {"source": source},
                "outputs": ["loans"],
            }
        ],
        "exposes": [expose],
    }


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    return tmp_path / "work"


def put(path: str, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding="utf-8")


def load(document: Dict[str, Any], work: Path) -> int:
    return execute_duckdb_build(document["builds"][0], document, work)


def landed(path: str = "out/loans.parquet") -> Tuple[Dict[str, str], List[Tuple[Any, ...]]]:
    """``({column: type}, rows as text)`` of a landed parquet file."""
    con = duckdb.connect()
    try:
        read = f"read_parquet('{path}')"
        types = {r[0]: r[1] for r in con.execute(f"DESCRIBE SELECT * FROM {read}").fetchall()}
        cast = ", ".join(f'CAST("{name}" AS VARCHAR)' for name in types)
        rows = con.execute(f"SELECT {cast} FROM {read} ORDER BY 1, 2").fetchall()
    finally:
        con.close()
    return types, rows


def records(work: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in (work / ".fluid").rglob("*.json"))


#: The cases that showed the fault: name -> (zip, amount, schemaPolicy, reader options,
#: whether a contract of 0.7 loads it today).
CASES: Dict[str, Tuple[str, str, Optional[str], Dict[str, Any], bool]] = {
    "zip_string_amount_double": ("string", "double", None, {}, True),
    "zip_integer_amount_decimal": ("integer", "decimal(12,2)", None, {}, False),
    "zip_integer_amount_double": ("integer", "double", None, {}, False),
    "the_same_policy_strict": ("integer", "double", "strict", {}, False),
    "zip_string_evolve_all": ("string", "double", "evolve_all", {}, True),
    "zip_integer_decimal_evolve_all": ("integer", "decimal(12,2)", "evolve_all", {}, True),
    "all_varchar_all_string": ("string", "string", None, {"all_varchar": True}, True),
    "all_varchar_amount_decimal": ("string", "decimal(12,2)", None, {"all_varchar": True}, False),
    "option_types": (
        "string",
        "decimal(12,2)",
        None,
        {"types": {"zip": "VARCHAR", "amount": "DECIMAL(12,2)"}},
        False,
    ),
}
_DUCK = {"string": "VARCHAR", "integer": "INTEGER", "double": "DOUBLE"}
#: Of 0.7, the columns whose guess the schema gate refuses, in the cases it refuses.
REFUSED = {
    "zip_integer_amount_decimal": {"zip": "INTEGER", "amount": "DECIMAL(12,2)"},
    "zip_integer_amount_double": {"zip": "INTEGER"},
    "the_same_policy_strict": {"id": "INTEGER", "zip": "INTEGER"},
    "all_varchar_amount_decimal": {"amount": "DECIMAL(12,2)"},
    "option_types": {"amount": "DECIMAL(12,2)"},
}


def _columns(case: str) -> Dict[str, str]:
    zip_type, amount, _policy, options, _ = CASES[case]
    return {
        "id": "string" if options.get("all_varchar") else "integer",
        "zip": zip_type,
        "amount": amount,
    }


class TestTheCasesThatShowedIt:
    @pytest.mark.parametrize("case", sorted(CASES))
    def test_of_0_8_the_file_has_the_declared_types(self, work: Path, case: str) -> None:
        _zip, _amount, policy, options, _ = CASES[case]
        columns = _columns(case)
        document = contract(columns=columns, policy=policy, options=options)
        put("contract.fluid.yaml", yaml.safe_dump(document, sort_keys=False))
        put("loans.csv", ROWS)
        for command in (
            ["validate", "contract.fluid.yaml", "--offline"],
            ["apply", "contract.fluid.yaml", "--yes", "--mode", "amend-and-build"],
            ["verify", "contract.fluid.yaml"],
        ):
            assert main(command) == 0, command[0]
        types, rows = landed()
        assert types == {n: _DUCK.get(t, t.upper()) for n, t in columns.items()}
        zips = [row[1] for row in rows]
        expected = ["01067", "80331", "00123"]
        assert zips == (expected if columns["zip"] == "string" else ["1067", "80331", "123"])

    @pytest.mark.parametrize("case", sorted(CASES))
    def test_of_0_7_only_what_stopped_changes(self, work: Path, case: str) -> None:
        _zip, _amount, policy, options, loads = CASES[case]
        document = contract("0.7.7", columns=_columns(case), policy=policy, options=options)
        put("loans.csv", ROWS)
        assert load(document, work) == 0
        types, _rows = landed()
        # The sniffer's own types, whatever is declared: a number is BIGINT or DOUBLE.
        text = bool(options.get("all_varchar"))
        guessed = {
            "id": "VARCHAR" if text else "BIGINT",
            "zip": "VARCHAR",
            "amount": "VARCHAR" if text else "DOUBLE",
        }
        assert types == {**guessed, **({} if loads else REFUSED[case])}


class TestWhatTheDeclaredTypeDoes:
    def test_whole_numbers_land_in_a_double_column(self, work: Path) -> None:
        document = contract(columns={"id": "integer", "amount": "double"})
        put("loans.csv", "id,amount\n1,10\n2,20\n")
        assert load(document, work) == 0
        assert landed()[0] == {"id": "INTEGER", "amount": "DOUBLE"}

    @pytest.mark.parametrize(
        ("declared", "duck"),
        [("decimal(12,2)", "DECIMAL(12,2)"), ("integer", "INTEGER"), ("date", "DATE")],
    )
    def test_a_column_with_no_value_at_all(self, work: Path, declared: str, duck: str) -> None:
        document = contract(columns={"id": "integer", "amount": declared})
        put("loans.csv", "id,amount\n1,\n2,\n")
        assert load(document, work) == 0
        assert landed() == ({"id": "INTEGER", "amount": duck}, [("1", None), ("2", None)])

    def test_a_header_in_another_case_than_the_contract(self, work: Path) -> None:
        document = contract(columns={"ID": "integer", "Amount": "decimal(12,2)"})
        put("loans.csv", "id,AMOUNT\n1,10.50\n")
        assert load(document, work) == 0
        assert landed()[0] == {"id": "INTEGER", "AMOUNT": "DECIMAL(12,2)"}

    def test_two_streams(self, work: Path) -> None:
        columns = {"id": "integer", "amount": "decimal(12,2)"}
        document = contract(columns=columns, streams=["one.csv", "two.csv"])
        put("one.csv", "id,amount\n1,1\n")
        put("two.csv", "id,amount\n2,2.5\n")
        assert load(document, work) == 0
        for name in glob.glob("out/*.parquet"):
            assert landed(name)[0] == {"id": "INTEGER", "amount": "DECIMAL(12,2)"}
        assert len(glob.glob("out/*.parquet")) == 2

    def test_a_glob_over_two_files(self, work: Path) -> None:
        columns = {"id": "integer", "amount": "decimal(12,2)"}
        document = contract(columns=columns, streams=["data/*.csv"])
        put("data/a.csv", "id,amount\n1,1\n")
        put("data/b.csv", "id,amount\n2,2.5\n")
        assert load(document, work) == 0
        types, rows = landed()
        assert types == {"id": "INTEGER", "amount": "DECIMAL(12,2)"}
        assert rows == [("1", "1.00"), ("2", "2.50")]

    def test_incremental_append_twice(self, work: Path) -> None:
        columns = {"id": "integer", "amount": "decimal(12,2)"}
        document = contract(columns=columns, mode="incremental_append")
        put("loans.csv", "id,amount\n1,1\n")
        assert load(document, work) == 0
        put("loans.csv", "id,amount\n1,1\n2,2.5\n")
        assert load(document, work) == 0
        types, rows = landed()
        assert types == {"id": "INTEGER", "amount": "DECIMAL(12,2)"}
        assert rows == [("1", "1.00"), ("2", "2.50")]

    def test_a_masked_column_is_masked_from_the_text_of_the_file(self, work: Path) -> None:
        document = contract(columns={"id": "integer", "zip": "string"})
        rule = {"column": "zip", "strategy": "mask", "params": {"keepLast": 2}}
        document["exposes"][0]["policy"] = {"privacy": {"masking": [rule]}}
        put("loans.csv", "id,zip\n1,01067\n2,80331\n")
        assert load(document, work) == 0
        assert landed() == ({"id": "INTEGER", "zip": "VARCHAR"}, [("1", "***67"), ("2", "***31")])

    def test_over_http(self, work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        probe = duckdb.connect()
        try:
            probe.execute("SET autoinstall_known_extensions=false")
            probe.execute("LOAD httpfs")
        except duckdb.Error:
            pytest.skip("DuckDB's httpfs extension is not installed here")
        finally:
            probe.close()
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            monkeypatch.delenv(name, raising=False)
        put("served/loans.csv", "id,amount\n1,10.50\n")
        handler = partial(SimpleHTTPRequestHandler, directory="served")
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            columns = {"id": "integer", "amount": "decimal(12,2)"}
            document = contract(columns=columns, streams=["loans"])
            source = document["builds"][0]["properties"]["source"]
            source["kind"] = "http"
            source["connection"] = {"uri": f"http://127.0.0.1:{server.server_address[1]}/loans.csv"}
            assert load(document, work) == 0
        finally:
            server.shutdown()
            server.server_close()
        assert landed() == ({"id": "INTEGER", "amount": "DECIMAL(12,2)"}, [("1", "10.50")])


class TestNothingIsChangedWithoutAWord:
    """A value the declared type would cut stops the stream: nothing is written."""

    @pytest.mark.parametrize(
        ("declared", "values"),
        [
            ("integer", ["1", "3.7"]),  # the sniffer says DOUBLE
            ("integer", ["007", "3.7"]),  # the sniffer says text: a leading zero
            ("bigint", [" 3.5 ", "2"]),  # the sniffer says text: a space
            ("integer", [str(n) for n in range(30_000)] + ["3.7"]),  # after its sample
        ],
    )
    def test_a_fraction_for_a_whole_number(
        self, work: Path, declared: str, values: List[str]
    ) -> None:
        document = contract(columns={"id": "integer", "amount": declared})
        put("loans.csv", "id,amount\n" + "".join(f"{n},{v}\n" for n, v in enumerate(values)))
        assert load(document, work) != 0
        assert not (work / "out" / "loans.parquet").exists()

    @pytest.mark.parametrize("policy", [None, "strict", "evolve_all"])
    def test_a_fraction_the_sniffer_sees_stops_it_too(
        self, work: Path, capsys: pytest.CaptureFixture[str], policy: Optional[str]
    ) -> None:
        """The sniffer says DOUBLE. Left to the gate, the default policy landed a DOUBLE where
        the contract says integer, and the run ended well."""
        put("loans.csv", "id,amount\n1,1\n2,3.7\n")
        columns = {"id": "integer", "amount": "integer"}
        assert load(contract(columns=columns, policy=policy), work) != 0
        assert not (work / "out" / "loans.parquet").exists()
        said = " ".join("".join(capsys.readouterr()).split())
        assert "a number with a fraction in a column of whole numbers" in said
        assert "data row 2, column 'amount', declared integer" in said and "3.7" not in said

    def test_a_whole_number_written_with_a_point_is_whole(self, work: Path) -> None:
        put("loans.csv", "id,amount\n1,1.0\n2,3.00\n")
        assert load(contract(columns={"id": "integer", "amount": "integer"}), work) == 0
        assert landed() == ({"id": "INTEGER", "amount": "INTEGER"}, [("1", "1"), ("2", "3")])

    def test_an_offset_is_not_dropped(self, work: Path) -> None:
        put("loans.csv", "id,due\n1,2026-01-02 03:04:05+02:00\n")
        assert load(contract(columns={"id": "integer", "due": "timestamp"}), work) == 0
        types, rows = landed()
        assert types == {"id": "INTEGER", "due": "TIMESTAMP WITH TIME ZONE"}
        assert rows[0][1].startswith("2026-01-02 ") and "+" in rows[0][1]

    @pytest.mark.parametrize(
        ("declared", "value"),
        [
            ("date", "2026-01-02 03:04:05"),
            ("date", "2026-01-02 or so"),
            ("time", "2026-01-02 03:04:05"),
        ],
    )
    def test_a_time_or_an_offset_is_not_dropped(
        self, work: Path, declared: str, value: str
    ) -> None:
        document = contract(columns={"id": "integer", "due": declared}, policy="strict")
        put("loans.csv", f"id,due\n1,{value}\n")
        try:
            assert load(document, work) != 0
        except Exception as exc:  # noqa: BLE001
            assert type(exc).__name__ == "SchemaDriftError"
        assert not (work / "out" / "loans.parquet").exists()


class TestTheFileIsAskedOnce:
    """The gate, the masking check and the load ask for one stream: it is judged once."""

    def _judged(self, monkeypatch: pytest.MonkeyPatch) -> List[str]:
        from fluid_build.build_runners.duckdb import _declared_types

        asked: List[str] = []
        real = _declared_types._judged

        def judged(*args: Any) -> Dict[str, str]:
            asked.append(args[2])
            return real(*args)

        monkeypatch.setattr(_declared_types, "_judged", judged)
        return asked

    def test_for_each_stream(self, work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        asked = self._judged(monkeypatch)
        columns = {"id": "integer", "name": "string"}
        document = contract(columns=columns, streams=["one.csv", "two.csv"])
        rule = {"column": "name", "strategy": "mask", "params": {"keepLast": 2}}
        document["exposes"][0]["policy"] = {"privacy": {"masking": [rule]}}
        put("one.csv", "id,name\n1,Ada\n")
        put("two.csv", "id,name\n2,Bob\n")
        assert load(document, work) == 0
        assert asked == ["one.csv", "two.csv"]

    def test_also_when_it_stops(self, work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        asked = self._judged(monkeypatch)
        put("loans.csv", "id,amount\n1,007\n2,3.7\n")
        assert load(contract(columns={"id": "integer", "amount": "integer"}), work) == 1
        assert asked == ["./loans.csv"]


class TestAValueThatDoesNotFit:
    #: What must not be said: the values of the row and of the row's neighbours.
    SECRET = ("Ada Lovelace", "not-a-number", "99999999999", "Original Line")

    @pytest.mark.parametrize(
        ("declared", "rows", "line"),
        [
            ("decimal(12,2)", "1,Ada Lovelace,not-a-number\n", 2),
            ("integer", "1,Ada Lovelace,99999999999\n", 2),
            (
                "decimal(12,2)",
                "".join(f"{n},x,{n}\n" for n in range(30_000)) + "1,Ada Lovelace,not-a-number\n",
                30_002,
            ),
        ],
    )
    def test_the_message_holds_no_value(
        self, work: Path, capsys, caplog, declared: str, rows: str, line: int
    ) -> None:
        columns = {"id": "integer", "name": "string", "amount": declared}
        document = contract(columns=columns, mode="incremental_append")
        put("loans.csv", "id,name,amount\n" + rows)
        with caplog.at_level(logging.DEBUG):
            assert load(document, work) == 1
        out = capsys.readouterr()
        said = " ".join((out.out + out.err + caplog.text + records(work)).split())
        for secret in self.SECRET:
            assert secret not in said
        assert str(work) not in records(work).split('"error": ')[1].split("\n")[0]
        assert f"./loans.csv, line {line}, column 'amount', declared {declared}" in said
        assert not (work / "out" / "loans.parquet").exists()
        assert not list((work / ".fluid").rglob("cursors/*.json"))

    def test_a_line_that_is_no_csv_line(self, work: Path, capsys, caplog) -> None:
        document = contract(columns={"id": "integer", "name": "string"})
        rows = "".join(f"{n},x\n" for n in range(30_000))
        put("loans.csv", "id,name\n" + rows + "1,Ada Lovelace,extra,cells\n")
        assert load(document, work) == 1
        out = capsys.readouterr()
        said = " ".join((out.out + out.err + caplog.text + records(work)).split())
        assert "Ada Lovelace" not in said and "line 30002" in said


class TestAnOptionThatIsNotHandedOver:
    OPTIONS = {"types": {"amount": "VARCHAR"}}

    def _warnings(self, work: Path, caplog, version: str) -> List[str]:
        columns = {"id": "integer", "amount": "double"}
        document = contract(version, columns=columns, options=self.OPTIONS)
        put("loans.csv", "id,amount\n1,1.5\n")
        try:
            load(document, work)
        except Exception as exc:  # noqa: BLE001 - 0.7 stops at its schema gate
            assert type(exc).__name__ == "SchemaDriftError"
        return [r.getMessage() for r in caplog.records if "option" in r.getMessage()]

    def test_of_0_8_is_named_once(self, work: Path, caplog) -> None:
        (warning,) = self._warnings(work, caplog, PREVIEW)
        assert "types" in warning and "contract.schema" in warning

    def test_of_0_7_is_dropped_as_before(self, work: Path, caplog) -> None:
        assert self._warnings(work, caplog, "0.7.7") == []


def test_the_run_record_is_json(work: Path) -> None:
    put("loans.csv", "id,zip,amount\n1,01067,x\n")
    assert load(contract(), work) == 1
    record = next((work / ".fluid").rglob("runs/*.json"))
    (stream,) = json.loads(record.read_text(encoding="utf-8"))["streams"]
    assert stream["state"] == "failed" and "column 'amount'" in stream["error"]
