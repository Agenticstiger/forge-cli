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
    rc = audit()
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
    write_csv(
        workspace / "synth.csv", [("tulip", "55", "2025-01-01"), ("lily", "99", "2024-06-01")]
    )
    rc = audit("--holdout", "hold.csv")
    capsys.readouterr()
    assert rc == 0
    by_name = {each["name"]: each for each in entries(workspace)}
    assert set(by_name) == {"exact-match", "nearest-record"}
    assert by_name["exact-match"]["value"] == "0"
    assert by_name["nearest-record"]["metric"] == "closerToTrainingShare"
    assert all(each["result"] == "passed" for each in by_name.values())
    if sys.platform != "win32":
        assert stat.S_IMODE((workspace / DOCUMENT).stat().st_mode) == 0o600


def test_the_entries_are_sorted_by_name(workspace):
    audit("--holdout", "hold.csv")
    names = [each["name"] for each in entries(workspace)]
    assert names == sorted(names)


def test_without_a_holdout_the_distance_checks_are_not_run_and_the_report_says_why(
    workspace, capsys
):
    audit()
    out = squashed(capsys.readouterr().out)
    assert [each["name"] for each in entries(workspace)] == ["exact-match"]
    assert "Not run: nearest-record and membership-inference" in out
    assert "no --holdout was given" in out


def test_the_report_states_the_sample_bound_and_the_columns_it_did_not_audit(workspace, capsys):
    audit("--holdout", "hold.csv")
    out = squashed(capsys.readouterr().out)
    assert "a sample of at most 20,000 rows of each table" in out
    assert "Audited columns: bed, height, planted" in out
    assert "Not audited: column 'notes'" in out


def test_out_names_where_the_entries_go(workspace):
    assert audit("--out", "audits/a.json") == 2
    assert (workspace / "audits" / "a.json").is_file()


def test_a_threshold_sets_the_threshold_and_the_result_follows_it(workspace):
    assert audit("--threshold", "exact-match=0.5", "--threshold", "nearest-record=1") == 0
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
        ("exact-match", "privacy_audit_threshold_unknown"),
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
    rc = audit()
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "'height' row 2" in out
    assert "mulch-5530" not in out


def test_an_out_that_is_a_source_is_refused(workspace, capsys):
    rc = audit("--out", "real.csv")
    out = squashed(capsys.readouterr().out)
    assert rc == 1
    assert "privacy_audit_out_is_the_source" in out
    assert "bed,height" in (workspace / "real.csv").read_text(encoding="utf-8")


def test_an_expose_the_contract_lacks_is_refused(workspace, capsys):
    rc = audit("--expose", "nope")
    assert rc == 1
    assert "privacy_audit_expose_not_found" in squashed(capsys.readouterr().out)


def test_a_table_of_a_file_source_is_refused(workspace, capsys):
    rc = audit("--table", "plots")
    assert rc == 1
    assert "privacy_audit_source_unreadable" in squashed(capsys.readouterr().out)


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
    }
    assert [each["value"] for each in parsed] == ["0", "1"]


def test_a_refusal_for_a_bad_value_names_no_count_and_no_value(workspace, capsys):
    write_csv(
        workspace / "synth.csv",
        [(f"b{i}", "5", "2024-03-01") for i in range(41)] + [("b", "oops-3319", "2024-03-01")],
    )
    rc = audit()
    captured = capsys.readouterr()
    shown = squashed(captured.out + captured.err)
    assert rc == 1
    assert "oops-3319" not in shown
    assert "row 42" in shown  # the row of the value is named, as the design allows


def test_a_real_membership_check_shows_no_count_and_no_value(workspace, capfd, caplog, recwarn):
    pytest.importorskip("syntheval")
    pytest.importorskip("lightgbm")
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
    assert rc in (0, 2)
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
