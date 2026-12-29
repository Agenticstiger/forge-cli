# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid mask`` writes every expose a distortion forces it to write with its whole masking
policy, reads paths literally, and shows no engine message."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import (
    main,  # noqa: E402
    mask_cmd,  # noqa: E402
)
from fluid_build.distortion import _keys  # noqa: E402
from tests.distortion import _gym, _world  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(_keys.DEFAULT_SECRET_ENV, _world.SECRET)
    monkeypatch.setenv("FLUID_PII_HASH_SECRET", "member-hash-salt-0123456789abcdef")


def _records(directory: Path) -> None:
    directory.mkdir(exist_ok=True)
    con = duckdb.connect()
    _world.load(con)
    for expose in ("club", "account", "dues"):
        con.execute(f"COPY {expose} TO '{directory / (expose + '.parquet')}' (FORMAT parquet)")
    con.close()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_world.contract()), "utf-8")
    _records(tmp_path / "records")
    return tmp_path


def _mask(*extra, source="records", out="masked"):
    return main(["mask", "contract.fluid.yaml", "--in", source, "--out", out, *extra])


def _document(workspace: Path, out="masked"):
    return json.loads((workspace / out / "masking.json").read_text("utf-8"))


def _rows(path: Path):
    con = duckdb.connect()
    try:
        return con.execute(f"SELECT * FROM read_parquet('{path.as_posix()}')").fetchall()
    finally:
        con.close()


class TestExposeSelection:
    @pytest.mark.parametrize("chosen", ["dues", "club", "account"])
    def test_choosing_one_expose_writes_the_ones_the_distortion_forces(self, workspace, chosen):
        assert _mask("--expose", chosen) == 0
        written = {p.stem for p in (workspace / "masked").glob("*.parquet")}
        assert written == {"club", "account", "dues"}
        document = _document(workspace)
        assert set(document["exposes"]) == written
        assert document["rules"]["alreadyFailing"] == []

    def test_the_epilog_example_runs(self, workspace):
        assert _mask("--expose", "dues", "--json") == 0

    def test_an_expose_with_no_masking_rule_and_no_family_is_not_pulled_in(self, workspace):
        doc = _world.contract()
        doc["exposes"].append(
            {
                "exposeId": "towel",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./out/towel.parquet"},
                },
                "contract": {"schema": [{"name": "towel_id", "type": "INT"}]},
            }
        )
        (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
        assert _mask("--expose", "dues") == 0
        assert not (workspace / "masked" / "towel.parquet").exists()


@pytest.mark.parametrize("named", [["towel"], ["dues", "towel"]])
def test_naming_an_expose_with_no_masking_rule_is_refused_and_writes_nothing(
    workspace, capsys, named
):
    """Copying the records of an expose no rule touches would look like masking and not be."""
    doc = _world.contract()
    doc["exposes"].append({"exposeId": "towel", "contract": {"schema": []}})
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    capsys.readouterr()
    assert _mask(*[f for name in named for f in ("--expose", name)]) == 1
    out = capsys.readouterr().out
    assert "mask_no_rules" in out and "towel" in out
    assert "name an expose that has a masking rule" in out
    assert not (workspace / "masked").exists()


def test_an_expose_a_distortion_recomputes_is_written_though_it_has_no_rule_of_its_own(workspace):
    """``club`` declares no masking rule, but its ``dues_total`` is recomputed from the
    scaled amounts, so naming it is not refused."""
    doc = _world.contract()
    _gym.expose(doc, "club")["policy"]["privacy"]["masking"] = []
    account = _gym.expose(doc, "account")["contract"]
    account["invariants"] = [
        i for i in account["invariants"] if i.get("id") != "joined_after_opening"
    ]
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
    assert _mask("--expose", "club") == 0
    assert (workspace / "masked" / "club.parquet").is_file()
    columns = {c["column"] for c in _document(workspace)["exposes"]["club"]["columns"]}
    assert columns == {"club.dues_total"}


class TestWholePolicyOnEveryWrittenExpose:
    def _hashed(self, workspace):
        doc = _world.contract()
        dues = _gym.expose(doc, "dues")
        dues["policy"]["privacy"]["masking"].append({"column": "dues_id", "strategy": "hash"})
        dues["contract"]["schema"][0]["type"] = "string"
        (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")

    def test_a_summary_childs_string_rule_is_applied_when_only_the_parent_is_chosen(
        self, workspace
    ):
        self._hashed(workspace)
        assert _mask("--expose", "club") == 0
        ids = [str(r[0]) for r in _rows(workspace / "masked" / "dues.parquet")]
        assert ids and all(len(i) == 64 for i in ids)

    def test_the_record_lists_every_written_exposes_rules(self, workspace):
        self._hashed(workspace)
        assert _mask("--expose", "club") == 0
        document = _document(workspace)
        kinds = {
            (c["column"], c["kind"])
            for entry in document["exposes"].values()
            for c in entry["columns"]
        }
        assert ("dues.dues_id", "hash") in kinds
        assert ("dues.amount", "scale") in kinds
        assert ("club.dues_total", "derived") in kinds
        assert ("account.plan_tier", "permute") in kinds


class TestPathsAndErrors:
    def test_a_source_with_a_backslash_in_its_name_is_refused(self, workspace, capsys):
        """DuckDB 2 would read ``rec/in``, another folder, and mask that one."""
        (workspace / "records").rename(workspace / "rec\\in")
        assert _mask(source="rec\\in") == 1
        captured = capsys.readouterr()
        said = " ".join((captured.out + captured.err).replace("│", " ").split())
        assert "has a backslash in it" in said
        assert "Rename the folder (or the file) without the backslash" in said
        assert not list(workspace.glob("masked/**/*"))

    def test_a_quote_in_a_directory_name_is_read_as_itself(self, workspace):
        (workspace / "records").rename(workspace / "o'hara")
        assert _mask(source="o'hara", out="out'x") == 0

    def test_relation_names_quote_what_they_hold(self):
        assert mask_cmd._rel("in", 'a"b') == '"in_a""b"'

    def test_a_float_overflow_shows_no_value(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "in").mkdir()
        con = duckdb.connect()
        con.execute("CREATE TABLE t (id INTEGER, weight FLOAT)")
        con.execute("INSERT INTO t VALUES (1, 3.4e38)")
        con.execute(
            f"COPY t TO '{(tmp_path / 'in' / 'loans.parquet').as_posix()}' (FORMAT parquet)"
        )
        con.close()
        doc = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.loans",
            "name": "Loans",
            "exposes": [
                {
                    "exposeId": "loans",
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "parquet",
                        "location": {"path": "./out/loans.parquet"},
                    },
                    "policy": {"privacy": {"masking": [{"column": "weight", "strategy": "scale"}]}},
                    "contract": {
                        "schema": [
                            {"name": "id", "type": "INT"},
                            {"name": "weight", "type": "FLOAT"},
                        ]
                    },
                }
            ],
        }
        (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
        refused = False
        for n in range(8):
            monkeypatch.setenv(
                _keys.DEFAULT_SECRET_ENV, f"secret-number-{n}-" + "0123456789abcdef" * 2
            )
            rc = main(["mask", "contract.fluid.yaml", "--in", "in", "--out", f"out{n}"])
            shown = capsys.readouterr().out
            assert "e+38" not in shown and "e+3" not in shown
            if rc == 1:
                refused = True
                assert "loans.weight" in shown
                break
        assert refused


class TestReportAndCounts:
    def test_a_rule_the_compiler_cannot_run_is_listed_with_its_reason(self, workspace):
        doc = _world.contract()
        _gym.expose(doc, "dues")["contract"]["invariants"].append(
            {
                "id": "months_and_clock",
                "check": "months > 0 AND EXTRACT(year FROM CURRENT_DATE) > 2000",
            }
        )
        (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
        assert _mask() == 0
        listed = {e["id"]: e["reason"] for e in _document(workspace)["rules"]["notMeasured"]}
        assert "months_and_clock" in listed and listed["months_and_clock"]

    def test_small_integers_that_came_back_unchanged_are_counted_per_scaled_column(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "in").mkdir()
        con = duckdb.connect()
        con.execute(
            "CREATE TABLE t AS SELECT range AS id, range // 3 AS renewals FROM range(1, 21)"
        )
        con.execute(
            f"COPY t TO '{(tmp_path / 'in' / 'loans.parquet').as_posix()}' (FORMAT parquet)"
        )
        con.close()
        doc = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.loans",
            "name": "Loans",
            "exposes": [
                {
                    "exposeId": "loans",
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "parquet",
                        "location": {"path": "./out/loans.parquet"},
                    },
                    "policy": {
                        "privacy": {"masking": [{"column": "renewals", "strategy": "scale"}]}
                    },
                    "contract": {
                        "schema": [
                            {"name": "id", "type": "BIGINT"},
                            {"name": "renewals", "type": "BIGINT"},
                        ]
                    },
                }
            ],
        }
        (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
        assert main(["mask", "contract.fluid.yaml", "--in", "in", "--out", "out"]) == 0
        (entry,) = [
            c
            for c in _document(tmp_path, "out")["exposes"]["loans"]["columns"]
            if c["kind"] == "scale"
        ]
        rows = {r[0]: r[1] for r in _rows(tmp_path / "out" / "loans.parquet")}
        same = sum(1 for i in range(1, 21) if rows[i] == i // 3)
        assert entry["unchanged"] == same and same > 0
        assert set(entry) == {"column", "kind", "family", "unchanged"}


class TestBackslashInThePath:
    def test_a_backslash_in_the_output_directory_name_is_written_to(self, workspace, capsys):
        assert _mask(out="masked\\run") == 0, capsys.readouterr().out
        written = workspace / "masked" / "run"
        assert (written / "masking.json").is_file()
        con = duckdb.connect()
        try:
            read = lambda d: con.execute(  # noqa: E731
                f"SELECT amount FROM read_parquet('{d}') ORDER BY 1"
            ).fetchall()
            assert read(written / "dues.parquet") != read(workspace / "records" / "dues.parquet")
        finally:
            con.close()


class TestUnreadableInput:
    def test_an_unreadable_record_file_gives_a_message_without_engine_text(self, workspace, capsys):
        (workspace / "records" / "dues.parquet").write_bytes(b"garden-marker-0123 not a parquet")
        assert _mask() == 1
        shown = capsys.readouterr().out
        assert "garden-marker-0123" not in shown
        assert "nothing was written" in shown
        assert not (workspace / "masked" / "masking.json").exists()


class TestShiftedDateRange:
    def test_a_date_shifted_past_year_9999_refuses_without_a_value(
        self, tmp_path, monkeypatch, capsys
    ):
        import datetime as dt

        monkeypatch.chdir(tmp_path)
        (tmp_path / "in").mkdir()
        con = duckdb.connect()
        con.execute("CREATE TABLE t (id INTEGER, borrowed_on DATE)")
        con.execute("INSERT INTO t VALUES (1, ?)", [dt.date(9999, 12, 31)])
        con.execute(
            f"COPY t TO '{(tmp_path / 'in' / 'loans.parquet').as_posix()}' (FORMAT parquet)"
        )
        con.close()
        doc = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.loans",
            "name": "Loans",
            "exposes": [
                {
                    "exposeId": "loans",
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "parquet",
                        "location": {"path": "./out/loans.parquet"},
                    },
                    "policy": {
                        "privacy": {"masking": [{"column": "borrowed_on", "strategy": "shift"}]}
                    },
                    "contract": {
                        "schema": [
                            {"name": "id", "type": "INT"},
                            {"name": "borrowed_on", "type": "DATE"},
                        ]
                    },
                }
            ],
        }
        (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
        # Only a forward shift leaves the range; about half of all secrets draw one.
        for n in range(64):
            monkeypatch.setenv(
                _keys.DEFAULT_SECRET_ENV, f"shift-candidate-{n:02d}-" + "0123456789abcdef" * 2
            )
            out = f"out{n:02d}"
            rc = main(["mask", "contract.fluid.yaml", "--in", "in", "--out", out])
            shown = capsys.readouterr().out
            if rc == 1:
                break
        else:
            pytest.fail("no secret shifted the last date forward")
        assert "loans.borrowed_on" in shown and "out of range" in shown
        assert "9999" not in shown and "10000" not in shown
        assert not (tmp_path / out / "loans.parquet").exists()


class TestAnExposeTheCommandCannotPlan:
    def test_an_integer_exposeid_with_a_scale_rule_refuses_and_writes_nothing(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.chdir(tmp_path)
        doc = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.loans",
            "name": "Loans",
            "exposes": [
                {
                    "exposeId": 7,
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "parquet",
                        "location": {"path": "./out/loans.parquet"},
                    },
                    "policy": {"privacy": {"masking": [{"column": "fee", "strategy": "scale"}]}},
                    "contract": {"schema": [{"name": "fee", "type": "DECIMAL(10,2)"}]},
                }
            ],
        }
        (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")
        (tmp_path / "records").mkdir()
        con = duckdb.connect()
        con.execute("CREATE TABLE t AS SELECT 1.50::DECIMAL(10,2) AS fee")
        con.execute(
            f"COPY t TO '{(tmp_path / 'records' / '7.parquet').as_posix()}' (FORMAT parquet)"
        )
        con.close()
        assert _mask("--expose", "7") != 0
        assert "distortion plan" in capsys.readouterr().out
        assert not (tmp_path / "masked" / "7.parquet").exists()


class TestAMeasureThatIsNotANumber:
    """A band bound or a measured figure that is NaN or infinite is no measure: the rule is
    reported as one that could not be measured, and a run never ends in a traceback."""

    def _nan_contract(self, workspace, bound):
        doc = _world.contract()
        dues = _gym.expose(doc, "dues")
        dues["contract"].setdefault("invariants", []).append(
            {"id": "amount_floor", "check": "amount >= 0", "mustBeLessThan": bound}
        )
        (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(doc), "utf-8")

    @pytest.mark.parametrize("bound", [float("nan"), float("inf")])
    def test_a_non_finite_band_bound_ends_in_a_refusal_not_a_traceback(self, workspace, bound):
        self._nan_contract(workspace, bound)
        assert _mask() == 0  # main returns 2 for an unhandled exception
        unmeasured = _document(workspace)["rules"]["notMeasured"]
        assert any("amount_floor" in str(item) for item in unmeasured)

    def test_measure_rule_gives_none_for_a_non_finite_bound(self):
        from fluid_build.distortion import _apply

        class _Band:
            operator, value = "mustBeLessThan", float("nan")
            unit = "rows"

        class _Rule:
            band = _Band()

            def measure(self, table):
                return "SELECT 0"

        con = duckdb.connect()
        try:
            assert _apply.measure_rule(con, _Rule(), lambda e: e) is None
        finally:
            con.close()
