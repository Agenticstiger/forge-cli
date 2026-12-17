# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``fluid profile`` speed benchmark: its tables, its parsing, its gate, and one real run.

The last test is the timing smoke: it runs ``fluid profile`` on a small generated table in a
fresh process and checks that every number the benchmark records was read.
"""

from __future__ import annotations

import json
import sys

import pytest

pytest.importorskip("duckdb")

from benchmarks.profiler import __main__ as cli  # noqa: E402
from benchmarks.profiler import data, run  # noqa: E402

OUTPUT = (
    "\x1b[1mProfile written\x1b[0m\n"
    "Timings for account: read 0.12 s, measure 1.50 s, check 0.25 s.\n"
    "Timings for invoice: read 0.30 s, measure 2.00 s, check 0.00 s.\n"
    "Timings for the document: write 0.05 s; total 4.40 s.\n"
)


def _results(walls, peaks, *, rc=0, name="wide-100"):
    runs = [{"rc": rc, "wall_s": w, "peak_mib": p} for w, p in zip(walls, peaks, strict=True)]
    return {"format": run.FORMAT, "cases": [{"name": name, "runs": runs}]}


def test_timings_are_summed_over_tables_and_keep_each_table():
    stages = run.parse_timings(OUTPUT)
    assert stages["read"] == 0.42
    assert stages["measure"] == 3.5
    assert stages["check"] == 0.25
    assert stages["write"] == 0.05 and stages["total"] == 4.4
    assert stages["tables"]["invoice"] == {"read": 0.3, "measure": 2.0, "check": 0.0}


def test_no_timings_lines_read_as_zero_and_no_tables():
    stages = run.parse_timings("nothing timed here\n")
    assert stages == {"read": 0, "measure": 0, "check": 0, "tables": {}}


def test_peak_is_bytes_on_macos_and_kib_elsewhere(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert run.peak_bytes(2048) == 2048
    monkeypatch.setattr(sys, "platform", "linux")
    assert run.peak_bytes(2048) == 2048 * 1024


def test_summary_takes_medians_of_the_runs_that_passed():
    runs = [
        {
            "rc": 0,
            "wall_s": 3.0,
            "peak_mib": 100.0,
            "stages": {"read": 1, "measure": 2, "check": 0},
        },
        {
            "rc": 0,
            "wall_s": 1.0,
            "peak_mib": 300.0,
            "stages": {"read": 1, "measure": 4, "check": 0},
        },
        {"rc": 1, "wall_s": 0.1, "peak_mib": 10.0},
    ]
    summary = run.summarise(runs)
    assert summary["ok"] == 2
    assert summary["wall_s"] == 2.0 and summary["peak_mib"] == 200.0
    assert summary["measure_s"] == 3.0
    assert run.summarise([{"rc": 2, "wall_s": 1, "peak_mib": 1}]) == {"ok": 0}


def test_compare_passes_within_the_allowance():
    base = _results([10.0, 10.2], [100, 101])
    head = _results([10.5, 10.6], [100, 102])
    passed, lines = cli.compare(base, head, max_slowdown=0.10)
    assert passed
    assert any("wide-100 wall" in line and "ok" in line for line in lines)


def test_compare_fails_a_slower_head():
    base = _results([10.0, 10.1], [100, 100])
    head = _results([13.0, 13.1], [100, 100])
    passed, lines = cli.compare(base, head, max_slowdown=0.10)
    assert not passed
    assert any("wide-100 wall" in line and "FAIL" in line for line in lines)


def test_compare_fails_more_memory():
    base = _results([10.0, 10.0], [100, 100])
    head = _results([10.0, 10.0], [150, 150])
    passed, lines = cli.compare(base, head, max_slowdown=0.10)
    assert not passed
    assert any("wide-100 peak" in line and "FAIL" in line for line in lines)


def test_compare_fails_a_case_the_head_lost_or_broke():
    base = _results([10.0, 10.0], [100, 100])
    assert not cli.compare(base, _results([], []), max_slowdown=0.1)[0]
    assert not cli.compare(base, _results([1.0, 1.0], [1, 1], rc=1), max_slowdown=0.1)[0]
    assert not cli.compare(base, _results([1.0, 1.0], [1, 1], name="other"), max_slowdown=0.1)[0]


def test_compare_fails_a_base_with_no_case():
    empty = {"format": run.FORMAT, "cases": []}
    assert not cli.compare(empty, _results([1.0, 1.0], [1, 1]), max_slowdown=0.1)[0]


def test_rounds_in_separate_files_pool_their_runs():
    merged = cli.merge(
        [_results([1.0], [10]), _results([2.0], [20]), _results([5.0], [5], name="other")]
    )
    assert [c["name"] for c in merged["cases"]] == ["wide-100", "other"]
    assert [r["wall_s"] for r in merged["cases"][0]["runs"]] == [1.0, 2.0]


def test_compare_skips_a_case_the_base_never_ran():
    base = _results([1.0, 1.0], [1, 1], rc=1)
    base["cases"] += _results([1.0, 1.0], [1, 1], name="other")["cases"]
    head = _results([1.0, 1.0], [1, 1], name="other")
    passed, lines = cli.compare(base, head, max_slowdown=0.1)
    assert passed and any("skipped" in line for line in lines)


def test_compare_fails_when_no_case_of_the_base_ran():
    base = _results([1.0, 1.0], [1, 1], rc=1)
    passed, lines = cli.compare(base, _results([1.0, 1.0], [1, 1]), max_slowdown=0.1)
    assert not passed and any("nothing was compared" in line for line in lines)


def test_a_run_without_timings_lines_does_not_pass():
    ok = {"rc": 0, "wall_s": 1.0, "peak_mib": 1.0, "problem": "no timings were printed"}
    assert not run.passed(ok)
    assert run.summarise([ok]) == {"ok": 0}


def _fake_fluid(tmp_path, body):
    script = tmp_path / "fake-fluid"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    return [str(script)]


def _timed_case(tmp_path):
    return run.Case(name="x", kind="test", rows=1, argv=[], timed=True)


def test_a_child_that_prints_no_timings_is_flagged(tmp_path):
    result = run.run_case(_fake_fluid(tmp_path, "exit 0"), _timed_case(tmp_path), timeout=60)
    assert result["rc"] == 0 and result["problem"] == "no timings were printed"
    assert "tail" in result


def test_a_hung_child_is_killed_and_recorded(tmp_path):
    result = run.run_case(
        _fake_fluid(tmp_path, "exec sleep 30"), _timed_case(tmp_path), timeout=0.5
    )
    assert result["rc"] == -9 and result["wall_s"] < 10


def test_output_that_is_not_utf8_is_kept_replaced(tmp_path):
    fluid = _fake_fluid(tmp_path, "printf 'caf\\303'; exit 3")
    result = run.run_case(fluid, _timed_case(tmp_path), timeout=60)
    assert result["rc"] == 3 and result["tail"].startswith("caf")


def test_a_case_pattern_that_selects_nothing_stops_the_run(tmp_path, monkeypatch):
    monkeypatch.setitem(run.PRESETS, "none", {"wide": (), "release": (), "related": ()})
    with pytest.raises(SystemExit):
        run.run(work=tmp_path, preset="none", repeat=1, only=["nothing"], say=lambda _l: None)


def test_compare_refuses_a_document_of_another_format(tmp_path):
    path = tmp_path / "other.json"
    path.write_text(json.dumps({"format": "something-else", "cases": []}))
    with pytest.raises(SystemExit) as raised:
        cli.main(["compare", "--base", str(path), "--head", str(path)])
    assert raised.value.code == 2


def test_reference_reads_as_reference_over_head():
    head = {
        "format": run.FORMAT,
        "cases": [{"name": "wide-1000000", "summary": {"wall_s": 9.695, "measure_s": 9.18}}],
    }
    lines = cli.reference(head)
    assert any("| wide-1000000 | wall_s | 193.9 | 9.695 | 20.0x |" == line for line in lines)
    assert any("| wide-1000000 | measure_s | 183.6 | 9.18 | 20.0x |" == line for line in lines)


def test_reference_names_only_preset_cases():
    reference = json.loads((run.HERE / "reference.json").read_text())
    named = {"wide": "wide", "release": "release", "related": "billing"}
    names = {f"{named[kind]}-{n}" for kind, scales in run.PRESETS["audit"].items() for n in scales}
    names |= {f"billing-release-{n}" for n in run.PRESETS["audit"]["related"]}
    assert set(reference["cases"]) == names


def test_tables_are_the_same_on_every_run(tmp_path):
    import duckdb

    def digest(path):
        con = duckdb.connect()
        try:
            return con.execute(
                f"SELECT count(*), sum(hash(columns(*))) FROM '{data._sql_path(path)}'"
            ).fetchall()
        finally:
            con.close()

    for writer in (data.write_wide, data.write_orders):
        first, second = tmp_path / "a.parquet", tmp_path / "b.parquet"
        writer(first, 500)
        writer(second, 500)
        assert digest(first) == digest(second)
        assert digest(first)[0][0] == 500
        first.unlink()
        second.unlink()


def test_billing_tables_keep_their_relationships(tmp_path):
    import duckdb

    counts = data.write_related(tmp_path, 40)
    assert counts["account"] == 40 and counts["product"] == 600
    con = duckdb.connect()
    try:
        p = {t: data._sql_path(tmp_path / f"{t}.parquet") for t in data.BILLING_TABLES}
        orphans = con.execute(
            f"SELECT count(*) FROM '{p['invoice']}' v ANTI JOIN '{p['account']}' a "
            f"ON v.account_id = a.id"
        ).fetchone()[0]
        lines = con.execute(
            f"SELECT count(*) FROM '{p['line']}' l ANTI JOIN '{p['invoice']}' v "
            f"USING (invoice_id)"
        ).fetchone()[0]
        tickets = con.execute(
            f"SELECT count(*) FROM '{p['ticket']}' t ANTI JOIN '{p['account']}' a "
            f"ON t.account_id = a.id"
        ).fetchone()[0]
        most = con.execute(
            f"SELECT max(n) FROM (SELECT count(*) n FROM '{p['invoice']}' GROUP BY account_id)"
        ).fetchone()[0]
    finally:
        con.close()
    assert orphans == 0 and lines == 0
    assert tickets == 1  # the one ticket that names no account
    assert most <= 6


@pytest.mark.slow
def test_timing_smoke_one_real_run(tmp_path, monkeypatch):
    """One fresh ``fluid profile`` process on a 2,000-row table: every number is read."""
    pytest.importorskip("flux_stats")
    monkeypatch.setitem(run.PRESETS, "test", {"wide": (2_000,), "release": (), "related": ()})
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    results = run.run(work=tmp_path, preset="test", repeat=1, say=lambda _line: None)
    (case,) = results["cases"]
    (only,) = case["runs"]
    assert only["rc"] == 0, only.get("tail")
    assert only["wall_s"] > 0 and only["peak_mib"] > 0
    assert set(only["stages"]["tables"]) == {"wide"}
    assert only["stages"]["measure"] > 0
    assert (tmp_path / "out" / "wide-2000.profile.json").exists()
    floor = results["floor"]["runs"]
    assert {row["what"] for row in floor} == {"aggregates", "fetch every value into Python"}
    assert all(row["best_s"] > 0 for row in floor)
    assert results["environment"]["duckdb"]
