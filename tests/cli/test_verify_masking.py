# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` fails a local file whose masked columns hold cleartext.

Stage 9 checked a local output's column names and row count, so a file that
carried ``policy.privacy.masking`` columns in cleartext passed ``--strict``.
The masking dimension counts, per masked column, the non-null values without
their strategy's shape, and one is CRITICAL. The S3+Glue path runs the same
check through Athena (``test_verify_athena.py``).

The round-trip tests land the file with the real DuckDB runner first.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import verify as verify_cmd

duckdb = pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.verify_masking")

SALT = "verify-test-salt-0123456789"
MSISDNS = ["+46701234567", "+46709876543", None]

_CONTRACT = """\
fluidVersion: "0.7.5"
kind: DataProduct
id: bronze.subs
name: Subs
builds:
  - id: make_rows
    pattern: embedded-logic
    engine: sql
    properties:
      sql: "SELECT 1"
    outputs: [subs]
exposes:
  - exposeId: subs
    kind: table
    binding:
      platform: local
      format: parquet
      location: {path: ./out/subs.parquet}
    policy:
      privacy:
        masking:
          - {column: msisdn, strategy: hash}
          - {column: zip, strategy: mask, params: {keepLast: 2}}
    contract:
      schema:
        - {name: id, type: INTEGER}
        - {name: msisdn, type: VARCHAR}
        - {name: zip, type: VARCHAR}
"""


def _sha(value: str) -> str:
    return hashlib.sha256((SALT + value).encode("utf-8")).hexdigest()


@pytest.fixture
def contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(_CONTRACT, encoding="utf-8")
    (tmp_path / "out").mkdir()
    return path


def _land(contract: Path, rows: List[tuple]) -> None:
    target = (contract.parent / "out" / "subs.parquet").as_posix()
    con = duckdb.connect()
    con.execute("CREATE TABLE t (id INTEGER, msisdn VARCHAR, zip VARCHAR)")
    con.executemany("INSERT INTO t VALUES (?, ?, ?)", rows)
    con.execute(f"COPY t TO '{target}' (FORMAT parquet)")
    con.close()


def _treated() -> List[tuple]:
    return [(i, _sha(v) if v else None, "***" + str(i) * 2) for i, v in enumerate(MSISDNS)]


def _verify(contract: Path, *flags: str) -> int:
    parser = argparse.ArgumentParser(prog="fluid")
    sub = parser.add_subparsers(dest="cmd")
    verify_cmd.register(sub)
    argv: List[str] = ["verify", str(contract), "--out", "report.json", *flags]
    return verify_cmd.run(parser.parse_args(argv), LOG)


def _report(contract: Path) -> Dict[str, Any]:
    doc = json.loads((contract.parent / "report.json").read_text(encoding="utf-8"))
    return doc["results"]["subs"]


def _with_rules(contract: Path, rules: List[Dict[str, Any]]) -> None:
    doc = yaml.safe_load(contract.read_text(encoding="utf-8"))
    doc["exposes"][0]["policy"]["privacy"]["masking"] = rules
    contract.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def test_treated_values_pass_strict(contract: Path) -> None:
    _land(contract, _treated())

    assert _verify(contract, "--strict") == 0
    masking = _report(contract)["dimensions"]["masking"]
    assert masking["status"] == "match"
    by_column = {c["column"]: c for c in masking["columns"]}
    assert by_column["msisdn"]["non_null"] == 2 and by_column["msisdn"]["offending"] == 0
    assert by_column["zip"]["non_null"] == 3 and by_column["zip"]["offending"] == 0


def test_cleartext_in_a_masked_column_fails_strict_as_critical(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _treated()
    rows[1] = (1, "+46709876543", rows[1][2])  # one row landed untreated
    _land(contract, rows)

    assert _verify(contract, "--strict") == 1
    result = _report(contract)
    assert result["status"] == "mismatch"
    assert result["severity"]["level"] == "CRITICAL"
    msisdn = next(c for c in result["dimensions"]["masking"]["columns"] if c["column"] == "msisdn")
    assert (msisdn["status"], msisdn["offending"], msisdn["non_null"]) == ("fail", 1, 2)
    assert "msisdn" in result["severity"]["reason"]
    # The failing value is the cleartext: it goes nowhere near the report.
    report_text = (contract.parent / "report.json").read_text(encoding="utf-8")
    assert "+46709876543" not in report_text
    assert "+46709876543" not in capsys.readouterr().out


def test_without_strict_cleartext_is_reported_as_a_mismatch(contract: Path) -> None:
    _land(contract, [(0, "+46701234567", "***00")])
    assert _verify(contract) == 0
    assert _report(contract)["dimensions"]["masking"]["status"] == "mismatch"


def test_a_masked_column_missing_from_the_file_fails(contract: Path) -> None:
    _with_rules(contract, [{"column": "imsi", "strategy": "hash"}])
    _land(contract, _treated())

    assert _verify(contract, "--strict") == 1
    (entry,) = _report(contract)["dimensions"]["masking"]["columns"]
    assert entry["status"] == "fail" and "not in the file" in entry["message"]


def test_k_anonymity_cannot_pass(contract: Path) -> None:
    """The build refuses it and no value can show it was applied."""
    _with_rules(contract, [{"column": "zip", "strategy": "k_anonymity"}])
    _land(contract, _treated())

    assert _verify(contract, "--strict") == 1
    (entry,) = _report(contract)["dimensions"]["masking"]["columns"]
    assert entry["strategy"] == "k_anonymity" and entry["status"] == "fail"


def test_a_rule_the_build_would_refuse_fails_the_dimension(contract: Path) -> None:
    _with_rules(contract, [{"column": "msisdn", "strategy": "hash", "params": {"salt": "x" * 20}}])
    _land(contract, _treated())

    assert _verify(contract, "--strict") == 1
    masking = _report(contract)["dimensions"]["masking"]
    assert masking["status"] == "mismatch"
    assert "literal 'salt'" in masking["message"]
    assert "x" * 20 not in json.dumps(masking)


def test_an_expose_without_masking_rules_has_no_masking_dimension(contract: Path) -> None:
    doc = yaml.safe_load(contract.read_text(encoding="utf-8"))
    del doc["exposes"][0]["policy"]
    contract.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _land(contract, [(0, "+46701234567", "11122")])

    assert _verify(contract, "--strict") == 0
    assert "masking" not in _report(contract)["dimensions"]


def test_a_value_smuggled_after_a_newline_is_not_a_hash(contract: Path) -> None:
    _land(contract, [(0, "+46701234567\n" + _sha("x"), "***00")])
    assert _verify(contract, "--strict") == 1


# ── Round trip: the runner lands it, verify checks it ───────────────────


_ACQUISITION = """\
fluidVersion: "0.7.5"
kind: DataProduct
id: bronze.subs
name: Subs
builds:
  - id: ingest
    pattern: acquisition
    engine: duckdb
    properties:
      source:
        kind: filesystem
        mode: full_refresh
        connection: {{uri: {source}}}
        reader: {{format: csv, options: {{all_varchar: true}}}}
        streams: [subs]
      sink: {{format: parquet}}
    outputs: [subs]
exposes:
  - exposeId: subs
    kind: table
    binding:
      platform: local
      format: parquet
      location: {{path: ./out/subs.parquet}}
    policy:
      privacy:
        masking:
          - {{column: msisdn, strategy: hash}}
    contract:
      schema:
        - {{name: id, type: VARCHAR}}
        - {{name: msisdn, type: VARCHAR}}
"""


def test_what_the_runner_lands_passes_and_a_cleartext_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FLUID_PII_HASH_SECRET", SALT)
    source = tmp_path / "subs.csv"
    source.write_text("id,msisdn\n1,+46701234567\n2,+46709876543\n", encoding="utf-8")
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(_ACQUISITION.format(source=source.as_posix()), encoding="utf-8")
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert execute_duckdb_build(doc["builds"][0], doc, tmp_path) == 0
    assert _verify(path, "--strict") == 0
    assert _report(path)["dimensions"]["masking"]["status"] == "match"

    # The same file with the source's cleartext in it, as a build that ignored
    # the policy would have written.
    landed = (tmp_path / "out" / "subs.parquet").as_posix()
    duckdb.sql(
        f"COPY (SELECT * FROM read_csv('{source.as_posix()}', all_varchar=true)) TO '{landed}'"
    )
    assert _verify(path, "--strict") == 1
    assert _report(path)["severity"]["level"] == "CRITICAL"


# ── Type-keeping strategies ─────────────────────────────────────────────


def _levels(contract: Path, rules: List[Dict[str, Any]]) -> None:
    doc = yaml.safe_load(contract.read_text(encoding="utf-8"))
    doc["exposes"][0]["policy"]["privacy"]["masking"] = rules
    zip_column = doc["exposes"][0]["contract"]["schema"][2]
    zip_column["validationRules"] = [{"type": "enum", "constraint": "north,south,east"}]
    zip_column["placeholders"] = {"values": ["unknown"]}
    contract.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def test_scale_and_shift_are_reported_as_not_checkable_from_the_data(contract: Path) -> None:
    _levels(contract, [{"column": "id", "strategy": "scale"}])
    _land(contract, _treated())

    assert _verify(contract) == 0
    (entry,) = _report(contract)["dimensions"]["masking"]["columns"]
    assert entry["strategy"] == "scale" and entry["status"] == "info"
    assert entry["status"] != "pass"
    assert "not checkable from the data" in entry["message"]
    assert "verified" not in entry["message"]


def test_a_dimension_of_scale_and_shift_only_is_not_a_pass(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(contract, [{"column": "id", "strategy": "scale"}])
    _land(contract, _treated())

    assert _verify(contract) == 0
    masking = _report(contract)["dimensions"]["masking"]
    assert masking["status"] == "skip"
    assert "not checkable from the data" in masking["message"]
    shown = capsys.readouterr().out
    assert "PASS - every non-null value" not in shown
    assert "not checkable from the data" in shown


def test_the_summary_of_a_contract_that_cannot_be_checked_says_so(contract: Path) -> None:
    _levels(contract, [{"column": "id", "strategy": "scale"}])
    _land(contract, _treated())

    assert _verify(contract) == 0
    reason = _report(contract)["severity"]["reason"]
    assert reason != "All checks passed"
    assert "passed" in reason and "masking is not checkable from the data" in reason


def test_a_permuted_column_is_still_checked_next_to_a_scaled_one(contract: Path) -> None:
    _levels(
        contract,
        [{"column": "id", "strategy": "scale"}, {"column": "zip", "strategy": "permute"}],
    )
    _land(contract, [(0, "a", "north"), (1, "b", "cleartext-value"), (2, "c", "south")])

    assert _verify(contract, "--strict") == 1
    masking = _report(contract)["dimensions"]["masking"]
    assert masking["status"] == "mismatch"
    by = {e["column"]: e for e in masking["columns"]}
    assert by["id"]["status"] == "info" and by["zip"]["status"] == "fail"


def test_a_permuted_column_that_holds_passes_next_to_a_scaled_one(contract: Path) -> None:
    _levels(
        contract,
        [{"column": "id", "strategy": "scale"}, {"column": "zip", "strategy": "permute"}],
    )
    _land(contract, [(0, "a", "north"), (1, "b", "south"), (2, "c", None)])

    assert _verify(contract) == 0
    masking = _report(contract)["dimensions"]["masking"]
    assert masking["status"] == "match"


def test_the_console_names_every_rule_the_report_marks_not_checkable(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A permute that passes next to a scale and a shift: the console and the JSON agree."""
    _levels(
        contract,
        [
            {"column": "id", "strategy": "scale"},
            {"column": "visits", "strategy": "shift"},
            {"column": "zip", "strategy": "permute"},
        ],
    )
    doc = yaml.safe_load(contract.read_text(encoding="utf-8"))
    doc["exposes"][0]["contract"]["schema"].append({"name": "visits", "type": "INTEGER"})
    contract.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    target = (contract.parent / "out" / "subs.parquet").as_posix()
    con = duckdb.connect()
    con.execute("CREATE TABLE t (id INTEGER, msisdn VARCHAR, zip VARCHAR, visits INTEGER)")
    con.execute("INSERT INTO t VALUES (0, 'a', 'north', 4), (1, 'b', 'south', 7)")
    con.execute(f"COPY t TO '{target}' (FORMAT parquet)")
    con.close()

    assert _verify(contract) == 0
    shown = capsys.readouterr().out
    columns = _report(contract)["dimensions"]["masking"]["columns"]
    unchecked = [e for e in columns if e["status"] == "info"]
    assert {(e["column"], e["strategy"]) for e in unchecked} == {
        ("id", "scale"),
        ("visits", "shift"),
    }
    for entry in unchecked:
        line = next(
            line
            for line in shown.splitlines()
            if f"{entry['column']} ({entry['strategy']})" in line
        )
        assert "⚪" in line and "not checkable from the data" in line, line
    assert "zip (permute)" in shown


def test_permuted_values_that_are_declared_levels_or_placeholders_pass(contract: Path) -> None:
    _levels(contract, [{"column": "zip", "strategy": "permute"}])
    _land(contract, [(0, "a", "north"), (1, "b", "unknown"), (2, "c", None)])

    assert _verify(contract) == 0
    (entry,) = _report(contract)["dimensions"]["masking"]["columns"]
    assert (entry["status"], entry["offending"], entry["non_null"]) == ("pass", 0, 2)


def test_strict_fails_a_permuted_column_whose_levels_a_cleartext_file_also_holds(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(contract, [{"column": "zip", "strategy": "permute"}])
    # Never masked: every value is still a declared level, so the domain check passes.
    _land(contract, [(0, "a", "north"), (1, "b", "south"), (2, "c", None)])

    assert _verify(contract) == 0
    capsys.readouterr()
    assert _verify(contract, "--strict") == 1
    shown = capsys.readouterr()
    assert "--strict: 1 masking rule(s) cannot be checked" in shown.out + shown.err
    assert "zip (permute)" in shown.out + shown.err
    assert _verify(contract, "--strict", "--warn-only") == 0


def test_the_masking_gate_refusal_names_the_pipeline_switch(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pipeline that runs ``--strict`` passes no ``--warn-only``: its switch is the
    ``VERIFY_STRICT`` variable, which the refusal names beside ``--warn-only``."""
    _levels(contract, [{"column": "zip", "strategy": "permute"}])
    _land(contract, [(0, "a", "north"), (1, "b", "south"), (2, "c", None)])
    for flag in ("--strict", "--fail-on-warning"):
        assert _verify(contract, flag) == 1
        shown = capsys.readouterr()
        text = " ".join((shown.out + shown.err).split())
        assert f"{flag}: 1 masking rule(s) cannot be checked" in text
        assert "--warn-only" in text and "VERIFY_STRICT=false" in text


def test_the_help_of_both_strict_flags_names_the_masking_gate() -> None:
    parser = argparse.ArgumentParser(prog="fluid")
    sub = parser.add_subparsers(dest="cmd")
    verify_cmd.register(sub)
    verify_parser = sub.choices["verify"]
    helps = {a.dest: " ".join(str(a.help).split()) for a in verify_parser._actions}
    for dest in ("strict", "fail_on_warning"):
        assert "scale, shift or permute" in helps[dest], dest
        assert "VERIFY_STRICT=false" in helps[dest], dest


def test_a_permute_only_report_says_it_cannot_show_the_rule_was_applied(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(contract, [{"column": "zip", "strategy": "permute"}])
    _land(contract, [(0, "a", "north"), (1, "b", "south"), (2, "c", None)])

    assert _verify(contract, "--strict") == 1
    shown = capsys.readouterr()
    text = shown.out + shown.err
    assert "not checkable from the data" in text.split("Dimension 2: Masking")[1]
    assert "All checks passed" not in text
    assert "--strict: 1 masking rule(s) cannot be checked" in text


def test_a_value_outside_the_levels_fails_as_critical_and_is_only_counted(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(contract, [{"column": "zip", "strategy": "permute"}])
    _land(contract, [(0, "a", "north"), (1, "b", "cleartext-value"), (2, "c", "south")])

    assert _verify(contract, "--strict") == 1
    result = _report(contract)
    assert result["severity"]["level"] == "CRITICAL"
    (entry,) = result["dimensions"]["masking"]["columns"]
    assert (entry["status"], entry["offending"], entry["non_null"]) == ("fail", 1, 3)
    assert "cleartext-value" not in (contract.parent / "report.json").read_text(encoding="utf-8")
    assert "cleartext-value" not in capsys.readouterr().out


def test_permute_without_declared_levels_fails_the_dimension(contract: Path) -> None:
    _with_rules(contract, [{"column": "zip", "strategy": "permute"}])
    _land(contract, _treated())

    assert _verify(contract, "--strict") == 1
    (entry,) = _report(contract)["dimensions"]["masking"]["columns"]
    assert entry["status"] == "fail" and "declared levels" in entry["message"]


def test_the_cloud_plans_count_values_outside_the_levels(contract: Path) -> None:
    from fluid_build.cli import _verify_masking as vm

    _levels(contract, [{"column": "zip", "strategy": "permute"}])
    expose = yaml.safe_load(contract.read_text(encoding="utf-8"))["exposes"][0]

    athena, finish = vm.athena_plan(expose, ["id", "msisdn", "zip"])
    assert "count_if" in athena[1] and "'north'" in athena[1] and "'unknown'" in athena[1]
    bigquery, params, _ = vm.bigquery_plan(expose, ["id", "msisdn", "zip"])
    assert "COUNTIF" in bigquery[1] and params == []
    masking = finish([3, 1])
    assert masking is not None and masking["status"] == "fail"


def test_the_roll_up_counts_an_expose_that_cannot_be_checked_apart_from_a_match(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(contract, [{"column": "id", "strategy": "scale"}])
    _land(contract, _treated())

    assert _verify(contract) == 0
    shown = capsys.readouterr().out
    assert "Match: 0" in shown
    assert "Not checkable from the data: 1" in shown
    summary = json.loads((contract.parent / "report.json").read_text(encoding="utf-8"))["summary"]
    assert summary["match"] == 0 and summary["not_checkable"] == 1


def test_the_roll_up_still_counts_a_checked_expose_as_a_match(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _land(contract, _treated())

    assert _verify(contract, "--strict") == 0
    shown = capsys.readouterr().out
    assert "Match: 1" in shown and "Not checkable" not in shown


def test_strict_fails_a_rule_the_data_cannot_show(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(contract, [{"column": "id", "strategy": "scale"}])
    # A file that was never masked: the source values, untouched.
    _land(contract, _treated())

    assert _verify(contract, "--strict") == 1
    shown = capsys.readouterr()
    assert "id (scale)" in shown.out + shown.err
    assert "not checkable" in shown.out + shown.err


def test_strict_fails_a_scaled_column_next_to_a_permuted_one_that_holds(contract: Path) -> None:
    _levels(
        contract,
        [{"column": "id", "strategy": "scale"}, {"column": "zip", "strategy": "permute"}],
    )
    _land(contract, [(0, "a", "north"), (1, "b", "south"), (2, "c", None)])

    assert _verify(contract, "--strict") == 1


def test_the_failure_is_named_for_the_flag_that_asked_for_it(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(contract, [{"column": "id", "strategy": "scale"}])
    _land(contract, _treated())

    assert _verify(contract, "--fail-on-warning") == 1
    shown = capsys.readouterr()
    text = shown.out + shown.err
    assert "--fail-on-warning: 1 masking rule(s) cannot be checked" in text
    assert "--strict: 1 masking rule(s)" not in text

    assert _verify(contract, "--strict") == 1
    shown = capsys.readouterr()
    assert "--strict: 1 masking rule(s) cannot be checked" in shown.out + shown.err


def test_the_warn_only_help_lists_the_uncheckable_masking_rule() -> None:
    parser = argparse.ArgumentParser(prog="fluid")
    sub = parser.add_subparsers(dest="cmd")
    verify_cmd.register(sub)
    action = next(a for a in sub.choices["verify"]._actions if "--warn-only" in a.option_strings)
    assert "masking rule" in " ".join(action.help.split())


def test_warn_only_lets_an_uncheckable_rule_pass_strict(contract: Path) -> None:
    _levels(contract, [{"column": "id", "strategy": "scale"}])
    _land(contract, _treated())

    assert _verify(contract, "--strict", "--warn-only") == 0


def test_a_rule_that_cannot_be_checked_is_not_drawn_as_a_failure(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _levels(
        contract,
        [{"column": "id", "strategy": "scale"}, {"column": "zip", "strategy": "permute"}],
    )
    _land(contract, [(0, "a", "north"), (1, "b", "cleartext-value"), (2, "c", "south")])

    _verify(contract)
    shown = capsys.readouterr().out
    assert "❌ zip (permute)" in shown
    assert "❌ id (scale)" not in shown
    assert "⚪ id (scale)" in shown
