# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify --strict`` fails when the last run of an acquisition build failed.

The probes printed a red line and the run exited 0: a failed probe counted as non-critical
drift, which ``--strict`` downgrades to a warning. Each test runs ``verify.run`` on a contract
whose local output is there and matches, so the probes alone decide the exit code.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.cli import _acquisition_stage_ext as acquisition
from fluid_build.cli import build_parser
from fluid_build.cli import verify as verify_mod
from tests._signed_run_records import write_signed, write_unsigned

PRODUCT, BUILD = "library.loans", "ingest"
OLD, NEW = "0101M30000000000A1", "0101M30000000000A9"  # run ids sort by time


@pytest.fixture(autouse=True)
def _workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _record(run_id: str = NEW, **fields: Any) -> Dict[str, Any]:
    return {"run_id": run_id, "state": "succeeded", "records_total": 3, "dlq_records": 0, **fields}


def _contract(root: Path, properties: Optional[Dict[str, Any]] = None) -> Path:
    (root / "loans.csv").write_text("loan_id\nl1\n", encoding="utf-8")
    contract = {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "t", "email": "t@example.com"}},
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "outputs": ["loans"],
                "properties": properties or {},
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "loans.csv"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
            }
        ],
    }
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


def _verify(contract: Path, *flags: str) -> int:
    args = build_parser().parse_args(["verify", str(contract), *flags])
    return verify_mod.run(args, logging.getLogger("test"))


def _printed(capsys: pytest.CaptureFixture[str]) -> str:
    out = capsys.readouterr()
    return " ".join((out.out + out.err).split())


LIMITS = {
    "delivery": {"dlq": {"maxRecordsBeforeAbort": 5}},
    "cost": {"budget": {"monthly": {"rows": 10}}},
}


@pytest.mark.parametrize(
    "fields, named",
    [
        ({"state": "failed"}, "ingest: run_state_succeeded (state=failed)"),
        ({"state": "cancelled"}, "ingest: run_state_succeeded (state=cancelled)"),
        ({"dlq_records": 6}, "ingest: no_unexpected_dlq_overflow (dlq_records=6 max=5)"),
        ({"records_total": 11}, "ingest: cost_within_budget"),
    ],
    ids=["failed", "cancelled", "dead letters", "budget"],
)
@pytest.mark.parametrize("flag", ["--strict", "--fail-on-warning"])
def test_a_failed_probe_fails_the_run_and_is_named(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fields: Dict[str, Any],
    named: str,
    flag: str,
) -> None:
    contract = _contract(tmp_path, LIMITS)
    write_signed(tmp_path, PRODUCT, BUILD, _record(OLD))
    write_signed(tmp_path, PRODUCT, BUILD, _record(**fields))

    assert _verify(contract, flag) == 1

    text = _printed(capsys)
    assert f"{flag}: 1 acquisition probe(s) failed: {named}" in text


def test_warn_only_downgrades_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    contract = _contract(tmp_path)
    write_signed(tmp_path, PRODUCT, BUILD, _record(state="failed"))

    assert _verify(contract, "--strict", "--warn-only") == 0

    assert "--warn-only: 1 acquisition probe(s) failed" in _printed(capsys)


def test_without_strict_a_failed_probe_is_only_shown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract(tmp_path)
    write_signed(tmp_path, PRODUCT, BUILD, _record(state="failed"))

    assert _verify(contract) == 0

    assert "run_state_succeeded: state=failed" in _printed(capsys)


def test_a_record_of_another_machine_is_shown_and_does_not_fail_a_checked_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract(tmp_path)
    write_signed(tmp_path, PRODUCT, BUILD, _record(OLD))
    write_unsigned(tmp_path, PRODUCT, BUILD, _record())

    assert _verify(contract, "--strict") == 0

    assert "run_record_present: not checkable" in _printed(capsys)


def test_a_record_of_another_machine_is_no_check_when_nothing_else_was_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract(tmp_path)
    document = yaml.safe_load(contract.read_text(encoding="utf-8"))
    document["exposes"][0]["binding"] = {
        "platform": "aws",
        "format": "parquet",
        "location": {"bucket": "library", "path": "loans/"},
    }
    contract.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    write_unsigned(tmp_path, PRODUCT, BUILD, _record())

    assert _verify(contract, "--strict") == 1

    assert "nothing was verified: all 1 expose(s) were skipped" in _printed(capsys)


def test_probes_that_did_not_run_fail_strict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(tmp_path)

    def broken(*_: Any) -> Any:
        raise RuntimeError("the run folder cannot be read")

    monkeypatch.setattr(acquisition, "verify_acquisition", broken)

    report = tmp_path / "report.json"

    assert _verify(contract, "--strict", "--out", str(report)) == 1

    assert "the probes did not run (the run folder cannot be read)" in _printed(capsys)
    assert json.loads(report.read_text(encoding="utf-8"))["summary"]["mismatch"] == 1
    assert _verify(contract) == 0


def test_warn_only_does_not_promise_what_fail_on_warning_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract(tmp_path)
    write_signed(tmp_path, PRODUCT, BUILD, _record(state="failed"))

    assert _verify(contract, "--warn-only", "--fail-on-warning") == 1

    assert "Not failing the build" not in _printed(capsys)


def test_a_contract_whose_builds_key_is_empty_has_no_probes() -> None:
    assert acquisition.is_acquisition_contract({"builds": None}) is False
    assert acquisition.acquisition_builds({"builds": ["ingest"]}) == []


@pytest.mark.parametrize(
    "record",
    [_record(), _record(state="PARTIAL"), _record(records_total=0), None],
    ids=["succeeded", "partial", "nothing new", "not applied yet"],
)
def test_a_healthy_last_run_or_none_still_passes(
    tmp_path: Path, record: Optional[Dict[str, Any]]
) -> None:
    contract = _contract(tmp_path, LIMITS)
    if record is not None:
        write_signed(tmp_path, PRODUCT, BUILD, record)

    assert _verify(contract, "--strict") == 0


class TestThePiiScan:
    """``dlp_scan`` and ``tokenize_pii`` name the landed columns that look like PII. Nothing showed
    what they found, though the values land as they are. It is a note: a scan reads a sample and
    goes by patterns, so it turns no report red."""

    FOUND = {"loans": ["email", "phone"]}

    @staticmethod
    def _shown(tmp_path: Path, capsys: Any, *flags: str, **facets: Any) -> "tuple[int, str]":
        contract = _contract(tmp_path, {"preLand": ["tokenize_pii"]})
        write_signed(tmp_path, PRODUCT, BUILD, _record(facets=facets))
        code = _verify(contract, *flags)
        return code, " ".join(capsys.readouterr().out.split())

    def test_a_column_that_looks_like_pii_is_shown_with_the_way_to_mask_it(self, tmp_path, capsys):
        _code, shown = self._shown(tmp_path, capsys, pii_findings=self.FOUND)
        assert "PII scan: loans: email, phone look like PII, by pattern" in shown
        assert "policy.privacy.masking masks a column" in shown

    def test_a_scan_that_did_not_run_is_shown(self, tmp_path, capsys):
        why = {"*": {"hook": None, "error": "IOException"}}
        _code, shown = self._shown(tmp_path, capsys, pii_scan_failures=why)
        assert "PII scan: every stream was not scanned (IOException)" in shown

    @pytest.mark.parametrize("flags", [(), ("--strict",), ("--fail-on-warning",)], ids=str)
    def test_a_finding_fails_no_run_and_no_report(self, tmp_path, capsys, flags):
        out = tmp_path / "report.json"
        code, shown = self._shown(
            tmp_path, capsys, *flags, "--out", str(out), pii_findings=self.FOUND
        )
        assert code == 0, shown
        assert json.loads(out.read_text(encoding="utf-8"))["summary"]["mismatch"] == 0

    @pytest.mark.parametrize(
        ("facets", "note"),
        [
            ({"pii_scanned_streams": ["loans"]}, "nothing found in a sample of loans"),
            ({}, "the last run records no scan"),
            ({"pii_findings": ["loans"], "pii_scan_failures": "x"}, "the last run records no scan"),
            (None, "the last run records no scan"),
        ],
        ids=["clean", "not-scanned", "odd", "no-facets"],
    )
    def test_nothing_found_is_said_only_of_what_was_scanned(self, facets, note):
        build = {"id": BUILD, "properties": {"preLand": ["dlp_scan"]}}
        assert acquisition._pii_scan_notes(build, _record(facets=facets)) == [f"PII scan: {note}"]

    @pytest.mark.parametrize("hooks", [["quality_gate"], None, "dlp_scan"])
    def test_a_build_without_a_scan_has_no_note(self, hooks):
        build = {"id": BUILD, "properties": {"preLand": hooks}}
        assert acquisition._pii_scan_notes(build, _record(facets={})) == []
