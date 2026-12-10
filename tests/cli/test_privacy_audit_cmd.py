# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid privacy-audit`` as an operator runs it."""

from __future__ import annotations

import json
import logging
import re
import stat
import sys

import pytest

from fluid_build.cli import main
from fluid_build.profiler.audit import checks, membership
from tests.profiler.audit._extra import need


@pytest.fixture(autouse=True)
def _few_synthetic_rows_are_enough(monkeypatch):
    # The tables here are small. The minimum is pinned in tests/profiler/audit/test_checks.py,
    # and the test of its refusal below sets it back.
    monkeypatch.setattr(checks, "MIN_SYNTHETIC_ROWS", 1)


pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

CONTRACT = """\
fluidVersion: "0.7.6"
kind: DataProduct
id: garden.plots
name: Plots
exposes:
  - exposeId: plots
    kind: table
    binding: {platform: local, format: csv, location: {path: out/plots.csv}}
    contract:
      schema:
        - {name: bed, type: string}
        - name: height
          type: "decimal(6,1)"
          validationRules:
            - {type: range, constraint: ">= 0 and <= 200"}
        - {name: planted, type: date}
        - {name: notes, type: json}
"""

HEADER = "bed,height,planted\n"
DOCUMENT = "plots.privacy-audit.json"


def write_csv(path, rows):
    path.write_text(HEADER + "".join(f"{b},{h},{d}\n" for b, h, d in rows), encoding="utf-8")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(CONTRACT, encoding="utf-8")
    write_csv(
        tmp_path / "real.csv",
        [("rose", "10.0", "2024-03-01"), ("fern", "20.0", "2024-03-02")],
    )
    write_csv(
        tmp_path / "synth.csv",
        [("rose", "10", "2024-03-01"), ("lily", "99", "2024-06-01")],
    )
    write_csv(
        tmp_path / "hold.csv",
        [("rose", "12", "2024-03-05"), ("lily", "90", "2024-06-02")],
    )
    return tmp_path


def audit(*extra):
    return main(
        [
            "privacy-audit",
            "contract.fluid.yaml",
            "--source",
            "real.csv",
            "--synthetic",
            "synth.csv",
            *extra,
        ]
    )


def entries(workspace, name=DOCUMENT):
    return json.loads((workspace / name).read_text(encoding="utf-8"))


def squashed(text):
    return " ".join(text.split())


# ---- a run ------------------------------------------------------------------------------------


def test_a_failed_check_exits_2_and_the_file_still_states_it(workspace, capsys):
    rc = audit("--without-holdout")
    out = capsys.readouterr().out
    assert rc == 2
    (only,) = entries(workspace)
    assert only["name"] == "exact-match"
    assert only["metric"] == "exactMatchShare"
    assert only["value"] == "0.5"
    assert only["threshold"] == "0.01"
    assert only["passesWhen"] == "atMost"
    assert only["result"] == "failed"
    assert "Failed: exact-match" in squashed(out)


def test_a_passing_audit_exits_0_and_writes_owner_only(workspace, capsys):
    # enough synthetic rows that both intervals lie wholly under their thresholds
    write_csv(
        workspace / "real.csv",
        [(f"rose-{i}", 10 + i, "2024-03-01") for i in range(40)],
    )
    write_csv(
        workspace / "hold.csv",
        [(f"fern-{i}", 10 + i, "2024-03-01") for i in range(40)],
    )
    write_csv(
        workspace / "synth.csv",
        [(f"tulip-{i % 997}", 100 + (i % 89), "2025-01-01") for i in range(1500)],
    )
    rc = audit("--holdout", "hold.csv")
    capsys.readouterr()
    assert rc == 0
    by_name = {each["name"]: each for each in entries(workspace)}
    assert set(by_name) == {"exact-match", "nearest-record"}
    assert by_name["exact-match"]["value"] == "0"
    assert by_name["nearest-record"]["metric"] == "closerToTrainingExcess"
    assert all(each["result"] == "passed" for each in by_name.values())
    assert all(each["verdict"] == "passed" for each in by_name.values())
    if sys.platform != "win32":
        assert stat.S_IMODE((workspace / DOCUMENT).stat().st_mode) == 0o600


def test_the_entries_are_sorted_by_name(workspace):
    audit("--holdout", "hold.csv")
    names = [each["name"] for each in entries(workspace)]
    assert names == sorted(names)


def test_without_a_holdout_the_distance_checks_are_not_run_and_the_report_says_why(
    workspace, capsys
):
    audit("--without-holdout")
    out = squashed(capsys.readouterr().out)
    assert [each["name"] for each in entries(workspace)] == ["exact-match"]
    assert "Not run: nearest-record and membership-inference" in out
    assert "--without-holdout was given" in out


def test_the_report_states_the_sample_bound_and_the_columns_it_did_not_audit(workspace, capsys):
    audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert "a sample of at most 20,000 rows of each table" in out
    assert "Audited columns: bed, height, planted" in out
    assert "Not audited: column 'notes'" in out


def test_out_names_where_the_entries_go(workspace):
    assert audit("--without-holdout", "--out", "audits/a.json") == 2
    assert (workspace / "audits" / "a.json").is_file()


def test_a_threshold_sets_the_threshold_and_the_result_follows_it(workspace):
    assert audit("--without-holdout", "--threshold", "exact-match=0.5") in (0, 3)
    (only,) = entries(workspace)
    assert only["threshold"] == "0.5"
    assert only["result"] == "passed"


def test_the_membership_check_runs_through_the_seam_and_is_stated(workspace, monkeypatch):
    seen = {}

    def fake(training, synthetic, holdout, categorical, numerical):
        seen["categorical"], seen["numerical"] = categorical, numerical
        seen["cells"] = (len(training["height"]), len(holdout["height"]))
        return 0.5123

    monkeypatch.setattr(membership, "require_installed", lambda: None)
    monkeypatch.setattr(membership, "_run_membership", fake)
    audit("--holdout", "hold.csv", "--membership")
    by_name = {each["name"]: each for each in entries(workspace)}
    mia = by_name["membership-inference"]
    assert mia["metric"] == "miaMacroF1"
    assert mia["value"] == "0.513"  # rounded up, the strict direction for atMost
    assert mia["tool"] == {"name": "syntheval", "version": membership.SYNTHEVAL_VERSION}
    assert mia["result"] == "passed"
    assert seen["categorical"] == ["bed"] and seen["numerical"] == ["height", "planted"]
    assert seen["cells"] == (2, 2)


def test_a_membership_check_that_is_unavailable_is_refused_and_writes_nothing(
    workspace, monkeypatch, capsys
):
    def missing(*_args):
        raise membership.MembershipUnavailable(
            f"needs {membership.SYNTHEVAL_REQUIREMENT}. Install it with: "
            f"{membership.AUDIT_INSTALL_COMMAND}"
        )

    monkeypatch.setattr(membership, "require_installed", lambda: None)
    monkeypatch.setattr(membership, "_run_membership", missing)
    rc = audit("--holdout", "hold.csv", "--membership")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_membership_unavailable" in out
    assert not (workspace / DOCUMENT).exists()


def test_a_missing_audit_extra_is_refused_before_any_record_is_read(workspace, monkeypatch, capsys):
    def missing():
        raise membership.MembershipUnavailable("needs the extra")

    def must_not_read(*_args, **_kwargs):
        raise AssertionError("a record was read")

    from fluid_build.profiler import sources

    monkeypatch.setattr(membership, "require_installed", missing)
    monkeypatch.setattr(sources, "read_columns", must_not_read)
    rc = audit("--holdout", "hold.csv", "--membership")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_membership_unavailable" in out
    assert "no record was read" in out
    assert not (workspace / DOCUMENT).exists()


def test_a_membership_check_that_stops_inside_syntheval_is_named_by_type_only(
    workspace, monkeypatch, capsys
):
    def stops(*_args):
        return membership._quietly(lambda: (_ for _ in ()).throw(ValueError("real size: 37")))

    monkeypatch.setattr(membership, "require_installed", lambda: None)
    monkeypatch.setattr(membership, "_run_membership", stops)
    rc = audit("--holdout", "hold.csv", "--membership")
    captured = capsys.readouterr()
    out = squashed(captured.out)
    assert rc == 1
    assert "privacy_audit_membership_failed" in out
    assert "ValueError" in out
    assert "37" not in captured.out + captured.err
    assert not (workspace / DOCUMENT).exists()


# ---- refusals ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flag, event",
    [
        ("nonsense=0.5", "privacy_audit_threshold_unknown"),
        ("exact-match", "privacy_audit_threshold_invalid"),
        ("exact-match=abc", "privacy_audit_threshold_invalid"),
        ("exact-match=.5", "privacy_audit_threshold_invalid"),
        ("exact-match=1.5", "privacy_audit_threshold_invalid"),
        ("exact-match=-0.1", "privacy_audit_threshold_invalid"),
    ],
)
def test_a_bad_threshold_is_refused_before_any_record_is_read(workspace, capsys, flag, event):
    (workspace / "real.csv").unlink()  # reading would fail with another event
    rc = audit("--threshold", flag)
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert event in out
    assert "no record was read" in out
    assert not list(workspace.glob("*.privacy-audit.json"))


def test_membership_without_a_holdout_is_refused_before_any_record_is_read(workspace, capsys):
    (workspace / "real.csv").unlink()
    rc = audit("--membership")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_membership_needs_holdout" in out
    assert "no record was read" in out


def test_a_column_missing_from_a_table_is_refused_by_name(workspace, capsys):
    (workspace / "synth.csv").write_text("bed,planted\nrose,2024-03-01\n", encoding="utf-8")
    rc = audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_source_unreadable" in out
    assert "synthetic records" in out and "'height'" in out
    assert not list(workspace.glob("*.privacy-audit.json"))


def test_a_column_missing_from_the_holdout_is_refused_by_name(workspace, capsys):
    (workspace / "hold.csv").write_text("height,planted\n1,2024-03-01\n", encoding="utf-8")
    rc = audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "holdout records" in out and "'bed'" in out


def test_a_value_that_is_no_number_is_refused_naming_column_and_row_not_the_value(
    workspace, capsys
):
    write_csv(
        workspace / "synth.csv",
        [("rose", "10", "2024-03-01"), ("lily", "mulch-5530", "2024-03-02")],
    )
    rc = audit("--without-holdout")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "'height' row 2" in out
    assert "mulch-5530" not in out


def test_an_out_that_is_a_source_is_refused(workspace, capsys):
    rc = audit("--without-holdout", "--out", "real.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_out_is_the_source" in out
    assert "bed,height" in (workspace / "real.csv").read_text(encoding="utf-8")


def test_an_expose_the_contract_lacks_is_refused(workspace, capsys):
    rc = audit("--without-holdout", "--expose", "nope")
    assert rc == 1
    assert "privacy_audit_expose_not_found" in squashed(capsys.readouterr().out)


def test_a_table_when_no_records_are_in_a_database_is_refused(workspace, capsys):
    rc = audit("--without-holdout", "--table", "plots")
    assert rc == 1
    assert "privacy_audit_table_unused" in squashed(capsys.readouterr().out)


# ---- disclosure -------------------------------------------------------------------------------

TRAINING_ROWS, SYNTHETIC_ROWS, HOLDOUT_ROWS = 37, 23, 29
SECRETS = ("quince", "zinnia", "aster", str(checks.SAMPLE_SEED), str(membership.MEMBERSHIP_SEED))


def _holds_count(text, count):
    return re.search(rf"(?<![0-9.]){count}(?![0-9])", text) is not None


def test_no_count_no_value_and_no_seed_leaves(workspace, capsys, caplog):
    # Every bed differs between the tables, so the category term is 1 for every pair and the
    # heights decide: each synthetic height has an equal in the training table, and every
    # holdout height is far away. Exact match is 0 and the nearest-record share is 1.
    write_csv(
        workspace / "real.csv",
        [(f"quince-{i}", 10 + i, "2024-03-01") for i in range(TRAINING_ROWS)],
    )
    write_csv(
        workspace / "synth.csv",
        [(f"zinnia-{i}", 10 + i, "2024-03-01") for i in range(SYNTHETIC_ROWS)],
    )
    write_csv(
        workspace / "hold.csv",
        [(f"aster-{i}", 150 + i, "2024-03-01") for i in range(HOLDOUT_ROWS)],
    )
    caplog.set_level(logging.DEBUG)
    rc = audit("--holdout", "hold.csv")
    captured = capsys.readouterr()
    assert rc == 2  # the share of 1 fails its threshold, and is stated
    here = "".join(str(workspace).split())
    shown = "".join((captured.out + captured.err + caplog.text).split()).replace(here, "<dir>")
    written = (workspace / DOCUMENT).read_text(encoding="utf-8")
    for text in (shown, written):
        for count in (TRAINING_ROWS, SYNTHETIC_ROWS, HOLDOUT_ROWS):
            assert not _holds_count(text, count), count
        for secret in SECRETS:
            assert secret not in text
    parsed = json.loads(written)
    assert {key for each in parsed for key in each} == {
        "name",
        "tool",
        "metric",
        "value",
        "threshold",
        "passesWhen",
        "result",
        "interval",
        "verdict",
    }
    assert [each["value"] for each in parsed] == ["0", "1"]


def test_a_refusal_for_a_bad_value_names_no_count_and_no_value(workspace, capsys):
    write_csv(
        workspace / "synth.csv",
        [(f"b{i}", "5", "2024-03-01") for i in range(41)] + [("b", "oops-3319", "2024-03-01")],
    )
    rc = audit("--without-holdout")
    captured = capsys.readouterr()
    shown = squashed(captured.out + captured.err)
    assert rc == 1
    assert "oops-3319" not in shown
    assert "row 42" in shown  # the row of the value is named, as the design allows


def test_a_real_membership_check_shows_no_count_and_no_value(workspace, capfd, caplog, recwarn):
    need("syntheval")
    need("lightgbm")
    # The holdout is more than twice the training table, so SynthEval warns with both sizes.
    write_csv(
        workspace / "real.csv",
        [(f"quince-{i}", 10 + i, "2024-03-01") for i in range(TRAINING_ROWS)],
    )
    write_csv(
        workspace / "synth.csv",
        [(f"zinnia-{i}", 10 + i, "2024-03-01") for i in range(SYNTHETIC_ROWS)],
    )
    write_csv(
        workspace / "hold.csv",
        [(f"aster-{i}", 150 + i, "2024-03-01") for i in range(3 * TRAINING_ROWS)],
    )
    caplog.set_level(logging.DEBUG)
    rc = audit("--holdout", "hold.csv", "--membership")
    captured = capfd.readouterr()
    assert rc in (0, 2, 3)
    here = "".join(str(workspace).split())
    warned = " ".join(str(each.message) for each in recwarn)
    shown = "".join((captured.out + captured.err + caplog.text + warned).split()).replace(
        here, "<dir>"
    )
    for count in (TRAINING_ROWS, SYNTHETIC_ROWS, 3 * TRAINING_ROWS):
        assert not _holds_count(shown, count), count
    for secret in SECRETS:
        assert secret not in shown
    names = [each["name"] for each in entries(workspace)]
    assert names == ["exact-match", "membership-inference", "nearest-record"]


# ---- a run without a holdout, and a holdout that is the training table --------------------------


def test_a_run_without_a_holdout_is_refused_before_any_record_is_read(workspace, capsys):
    (workspace / "real.csv").unlink()
    rc = audit()
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_holdout_required" in out
    assert "--without-holdout" in out
    assert "no record was read" in out
    assert not list(workspace.glob("*.privacy-audit.json"))


@pytest.mark.parametrize("extra", [("--holdout", "hold.csv"), ("--membership",)])
def test_without_holdout_with_a_holdout_or_a_membership_check_is_refused(workspace, capsys, extra):
    (workspace / "real.csv").unlink()
    rc = audit("--without-holdout", *extra)
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_without_holdout_conflict" in out
    assert "no record was read" in out


def test_a_holdout_that_is_the_training_table_is_refused_with_no_figure(workspace, capsys):
    (workspace / "hold.csv").write_text(
        (workspace / "real.csv").read_text(encoding="utf-8"), encoding="utf-8"
    )
    rc = audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_holdout_overlaps" in out
    assert "compare a table with itself" in out
    assert not list(workspace.glob("*.privacy-audit.json"))


def test_a_holdout_sharing_a_fifth_of_its_rows_with_the_training_table_is_read(workspace, capsys):
    write_csv(workspace / "real.csv", [(f"t{i}", i, "2024-03-01") for i in range(40)])
    write_csv(
        workspace / "hold.csv",
        [(f"t{i}", i, "2024-03-01") for i in range(4)]
        + [(f"h{i}", 100 + i, "2024-03-01") for i in range(16)],
    )
    rc = audit("--holdout", "hold.csv")
    capsys.readouterr()
    assert rc in (0, 2, 3)
    assert (workspace / DOCUMENT).is_file()


def test_a_holdout_of_three_in_four_training_rows_on_a_distinct_table_is_refused(workspace, capsys):
    rows = [(f"t{i}", i, "2024-03-01") for i in range(40)]
    write_csv(workspace / "real.csv", rows)
    write_csv(
        workspace / "hold.csv", rows[:30] + [(f"h{i}", 100 + i, "2024-03-01") for i in range(10)]
    )
    rc = audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_holdout_overlaps" in out
    assert not list(workspace.glob("*.privacy-audit.json"))


def test_a_table_of_few_distinct_rows_with_an_independent_holdout_is_read(workspace, capsys):
    import random

    rnd = random.Random(2)
    combos = [
        (b, h, d)
        for b in ("rose", "fern", "lily", "aster")
        for h in (10, 20)
        for d in ("2024-03-01", "2024-03-02", "2024-03-03")
    ]
    write_csv(workspace / "real.csv", [rnd.choice(combos) for _ in range(2000)])
    write_csv(workspace / "hold.csv", [rnd.choice(combos) for _ in range(1000)])
    rc = audit("--holdout", "hold.csv")
    capsys.readouterr()
    assert rc in (0, 2, 3)
    assert (workspace / DOCUMENT).is_file()


def test_a_holdout_under_a_quarter_of_the_training_records_is_refused_with_no_count(
    workspace, capsys
):
    write_csv(workspace / "real.csv", [(f"t{i}", i, "2024-03-01") for i in range(37)])
    write_csv(workspace / "hold.csv", [(f"h{i}", 100 + i, "2024-03-01") for i in range(5)])
    rc = audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_holdout_too_small" in out
    assert "at least a fifth of the records" in out
    assert not _holds_count(out, 37) and not _holds_count(out, 5)
    assert not list(workspace.glob("*.privacy-audit.json"))


# ---- a boolean read from the contract's type ---------------------------------------------------


@pytest.mark.parametrize("declared", ["boolean", "BOOL"])
def test_a_column_the_contract_types_as_a_boolean_reads_every_spelling_as_one_level(
    workspace, capsys, declared
):
    (workspace / "contract.fluid.yaml").write_text(
        CONTRACT.replace("{name: bed, type: string}", f"{{name: bed, type: {declared}}}"),
        encoding="utf-8",
    )
    write_csv(workspace / "real.csv", [("TRUE", "10", "2024-03-01"), ("1", "20", "2024-03-02")])
    write_csv(workspace / "synth.csv", [("true", "10", "2024-03-01"), ("true", "20", "2024-03-02")])
    assert audit("--without-holdout") == 2
    capsys.readouterr()
    (only,) = entries(workspace)
    assert only["value"] == "1"
    write_csv(workspace / "synth.csv", [("yes", "10", "2024-03-01"), ("true", "20", "2024-03-02")])
    rc = audit("--without-holdout")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_value_unreadable" in out
    assert "'bed'" in out and "row 1" in out
    assert "yes" not in out


# ---- flags for checks that do not run ------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        ("--table", "holdout=anything"),
        ("--threshold", "nearest-record=0.5"),
        ("--threshold", "membership-inference=0.5"),
    ],
)
def test_without_holdout_with_a_holdout_table_or_a_threshold_of_a_check_that_does_not_run_is_refused(
    workspace, capsys, extra
):
    (workspace / "real.csv").unlink()
    rc = audit("--without-holdout", *extra)
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_without_holdout_conflict" in out
    assert "no record was read" in out


# ---- the unexpected ---------------------------------------------------------------------------


def test_an_unexpected_error_in_a_check_is_refused_naming_its_type_only(
    workspace, monkeypatch, capsys, caplog
):
    def breaks(self):
        raise RuntimeError("table of 37 rows, quince")

    monkeypatch.setattr(checks.Workspace, "exact_match_counts", breaks)
    caplog.set_level(logging.DEBUG)
    rc = audit("--without-holdout")
    captured = capsys.readouterr()
    shown = captured.out + captured.err + caplog.text
    assert rc == 1
    assert "privacy_audit_failed" in squashed(shown)
    assert "RuntimeError" in shown
    assert "37" not in shown and "quince" not in shown
    assert "Traceback" not in shown
    assert not (workspace / DOCUMENT).exists()


def test_an_unexpected_error_while_the_tables_are_loaded_is_refused_the_same_way(
    workspace, monkeypatch, capsys
):
    def breaks(*_args, **_kwargs):
        raise OSError("disk full, 37")

    monkeypatch.setattr(checks.Workspace, "__init__", breaks)
    rc = audit("--without-holdout")
    out = capsys.readouterr().out
    assert rc == 1
    assert "privacy_audit_failed" in out and "OSError" in out and "37" not in out


def test_a_text_that_cannot_be_stored_is_refused_naming_column_row_and_role(workspace, capsys):
    (workspace / "real.ndjson").write_text(
        '{"bed": "rose", "height": 1, "planted": "2024-03-01"}\n'
        '{"bed": "\\ud800", "height": 2, "planted": "2024-03-01"}\n',
        encoding="utf-8",
    )
    rc = main(
        [
            "privacy-audit",
            "contract.fluid.yaml",
            "--source",
            "real.ndjson",
            "--synthetic",
            "synth.csv",
            "--without-holdout",
        ]
    )
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_value_unreadable" in out
    assert "'bed' row 2" in out and "training records" in out


# ---- flags ------------------------------------------------------------------------------------


def test_a_repeated_threshold_is_refused_before_any_record_is_read(workspace, capsys):
    (workspace / "real.csv").unlink()
    rc = audit(
        "--without-holdout", "--threshold", "exact-match=0.1", "--threshold", "exact-match=0.2"
    )
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_threshold_repeated" in out and "exact-match" in out
    assert "no record was read" in out


def test_a_repeated_table_role_is_refused_before_any_record_is_read(workspace, capsys):
    (workspace / "real.csv").unlink()
    rc = audit("--without-holdout", "--table", "source=a", "--table", "source=b")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_table_repeated" in out and "training records" in out
    assert "no record was read" in out


def test_a_threshold_without_an_equals_sign_says_the_form(workspace, capsys):
    rc = audit("--without-holdout", "--threshold", "exact-match")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "NAME=VALUE" in out


def test_a_threshold_stated_to_more_than_three_places_is_refused(workspace, capsys):
    rc = audit("--without-holdout", "--threshold", "exact-match=0.0125")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_threshold_invalid" in out
    assert "3 decimal places" in out


def _database(workspace):
    import sqlite3

    con = sqlite3.connect(workspace / "db.sqlite")
    con.execute("create table plots(bed text, height real, planted text)")
    con.execute(
        "insert into plots values('rose', 10.0, '2024-03-01'), ('fern', 20.0, '2024-03-02')"
    )
    con.commit()
    con.close()
    return "sqlite:///" + str(workspace / "db.sqlite")


def test_a_bare_table_applies_to_the_database_records_only(workspace, capsys):
    uri = _database(workspace)
    rc = main(
        [
            "privacy-audit",
            "contract.fluid.yaml",
            "--source",
            uri,
            "--synthetic",
            "synth.csv",
            "--table",
            "plots",
            "--without-holdout",
        ]
    )
    capsys.readouterr()
    assert rc == 2  # the audit ran; one of two synthetic rows is a training row
    assert entries(workspace)[0]["value"] == "0.5"


def test_a_database_without_a_table_is_refused_naming_its_role_not_a_flag(workspace, capsys):
    uri = _database(workspace)
    rc = main(
        [
            "privacy-audit",
            "contract.fluid.yaml",
            "--source",
            uri,
            "--synthetic",
            "synth.csv",
            "--without-holdout",
        ]
    )
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "training records" in out
    assert "--source" not in out and "the source" not in out


def test_a_table_named_for_records_in_a_file_is_refused_naming_its_role(workspace, capsys):
    rc = audit("--without-holdout", "--table", "synthetic=plots")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "synthetic records" in out
    assert "--source" not in out


# ---- where the entries go -----------------------------------------------------------------------


def test_an_out_that_is_a_directory_is_refused_before_any_record_is_read(workspace, capsys):
    (workspace / "adir").mkdir()
    (workspace / "real.csv").unlink()
    rc = audit("--without-holdout", "--out", "adir")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_out_is_a_directory" in out
    assert "no record was read" in out


def test_an_out_that_is_the_contract_is_refused_and_leaves_it_alone(workspace, capsys):
    rc = audit("--without-holdout", "--out", "contract.fluid.yaml")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_out_is_the_contract" in out
    assert "fluidVersion" in (workspace / "contract.fluid.yaml").read_text(encoding="utf-8")


# ---- the membership figure ----------------------------------------------------------------------


@pytest.mark.parametrize("figure", [float("nan"), 1.5, -0.25])
def test_a_membership_figure_that_is_not_a_share_is_a_failure_of_the_check(
    workspace, monkeypatch, capsys, figure
):
    monkeypatch.setattr(membership, "require_installed", lambda: None)
    monkeypatch.setattr(membership, "_run_membership", lambda *_args: figure)
    rc = audit("--holdout", "hold.csv", "--membership")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_membership_failed" in out
    assert not (workspace / DOCUMENT).exists()


def test_the_membership_figure_is_taken_exactly_and_rounded_up(workspace, monkeypatch):
    monkeypatch.setattr(membership, "require_installed", lambda: None)
    monkeypatch.setattr(membership, "_run_membership", lambda *_args: 0.1)
    audit("--holdout", "hold.csv", "--membership")
    by_name = {each["name"]: each for each in entries(workspace)}
    # The float 0.1 is a little above one tenth, and the strict direction rounds it up.
    assert by_name["membership-inference"]["value"] == "0.101"


# ---- the help ---------------------------------------------------------------------------------


def test_the_help_states_the_cost_of_the_nearest_record_check_and_what_repeats():
    from fluid_build.cli import build_parser

    parser = build_parser()
    action = next(
        each
        for each in parser._actions
        if isinstance(getattr(each, "choices", None), dict) and "privacy-audit" in each.choices
    )
    text = squashed(action.choices["privacy-audit"].format_help())
    assert "can take minutes at 20,000 rows" in text
    assert "same rows on every run over the same input in the same order" in text
    assert "same DuckDB version" in text
    assert "closerToTrainingExcess" in text
    assert "0.2" in text
    assert "a quarter" in text
    assert "above 20,000 training rows" in text
    assert "--without-holdout" in text


def test_fewer_synthetic_rows_than_the_minimum_are_refused_by_the_nearest_record_check(
    workspace, capsys, monkeypatch
):
    monkeypatch.setattr(checks, "MIN_SYNTHETIC_ROWS", 1_000)
    rc = audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_synthetic_too_small" in out
    assert "1,000" in out
    assert not (workspace / DOCUMENT).exists()


# ---- intervals ---------------------------------------------------------------------------------


def test_every_entry_states_an_interval_and_a_verdict_and_keeps_its_result(workspace, capsys):
    rc = audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    stated = entries(workspace)
    assert {each["name"] for each in stated} == {"exact-match", "nearest-record"}
    for each in stated:
        bounds = each["interval"]
        assert bounds["level"] == "0.95"
        assert float(bounds["low"]) <= float(each["value"]) <= float(bounds["high"])
        assert each["verdict"] in {"passed", "failed", "inconclusive"}
        assert each["result"] in {"passed", "failed"}
    assert "95% interval" in out
    assert rc in (0, 2, 3)


def test_a_check_whose_interval_straddles_its_threshold_is_inconclusive_not_passed(
    workspace, capsys
):
    # two synthetic rows, one equal to a training row: the share is 0.5 and the exact interval is
    # wide, so against a threshold of 0.6 the point passes and the verdict cannot say so
    rc = audit("--without-holdout", "--threshold", "exact-match=0.6")
    out = squashed(capsys.readouterr().out)
    (only,) = entries(workspace)
    assert only["result"] == "passed"
    assert only["verdict"] == "inconclusive"
    assert "Inconclusive: exact-match" in out
    assert rc == 3  # nothing failed, and the figure cannot say the check passed


def test_a_failed_check_still_exits_2_beside_an_inconclusive_one(workspace):
    assert audit("--without-holdout") == 2


def test_a_check_far_from_its_threshold_on_many_rows_is_passed(workspace, capsys):
    write_csv(
        workspace / "real.csv",
        [(f"quince-{i}", 10 + i, "2024-03-01") for i in range(TRAINING_ROWS)],
    )
    write_csv(
        workspace / "synth.csv",
        [(f"zinnia-{i}", 10 + i, "2024-03-01") for i in range(400)],
    )
    audit("--without-holdout", "--threshold", "exact-match=0.5")
    (only,) = entries(workspace)
    assert only["value"] == "0" or float(only["value"]) < 0.01
    assert only["verdict"] == "passed"


def test_the_interval_is_the_same_on_every_run(workspace):
    audit("--holdout", "hold.csv")
    first = entries(workspace)
    audit("--holdout", "hold.csv")
    assert entries(workspace) == first


def _membership_with(monkeypatch, result):
    monkeypatch.setattr(membership, "require_installed", lambda: None)
    monkeypatch.setattr(membership, "_run_membership", lambda *args: result)


def test_the_membership_interval_is_a_t_interval_on_the_repeats_spread(workspace, monkeypatch):
    _membership_with(monkeypatch, (0.5123, 0.01))
    audit("--holdout", "hold.csv", "--membership")
    mia = {each["name"]: each for each in entries(workspace)}["membership-inference"]
    assert mia["interval"] == {
        "level": "0.95",
        "method": "student-t-4df",
        "low": "0.484",
        "high": "0.541",
    }
    assert mia["verdict"] == "passed"


@pytest.mark.parametrize("result", [0.5123, (0.5123, float("nan"))])
def test_a_membership_figure_without_a_spread_states_no_interval_and_no_verdict(
    workspace, monkeypatch, result
):
    _membership_with(monkeypatch, result)
    audit("--holdout", "hold.csv", "--membership")
    mia = {each["name"]: each for each in entries(workspace)}["membership-inference"]
    assert "interval" not in mia and "verdict" not in mia
    assert mia["result"] == "passed"
