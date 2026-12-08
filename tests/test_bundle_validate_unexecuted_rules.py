# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A bundle, and so ``fluid ship``, reports the rules that cannot run.

``fluid validate contract.fluid.yaml`` reports each ``exposes[].contract.dq.rules[]`` entry the
native quality engine reads as "not executed" (``contract_dq_rule_not_executed``): a warning for
``error`` and ``critical`` severity, which ``--strict`` fails on, and a note for ``warn`` and
``info``. The report of ``fluid validate <bundle>.tgz``, which pipeline stage 2 and ``fluid ship``
run with ``--strict``, never read the finding: a rule that checks nothing shipped with
``issues: 0 total``. Both paths now run it through ``FluidSchemaManager.check_whole_contract``,
so the bundle lists the same text under the same code: a ``warning`` row for a rule that must
block, an ``info`` row for one that does not.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build._validation_issues import build_issues
from fluid_build.cli import _ship_table, main
from fluid_build.forge.core.bundle import build_bundle_tgz
from fluid_build.schema_manager import FluidSchemaManager, ValidationResult
from tests.cli._ci_env import ci_source_names

pytestmark = pytest.mark.unit

SCHEMA = [
    {"name": "plot_id", "type": "string"},
    {"name": "read_at", "type": "timestamp"},
    {"name": "water_liters", "type": "decimal(10,2)"},
    {"name": "zone", "type": "STRING"},
    {"name": "height_cm", "type": "DECIMAL"},
]

#: One rule of each kind that can never run: the two bound rules of the quality fix and the
#: uniqueness and freshness rules of 0.46.0.
KINDS: Dict[str, Dict[str, Any]] = {
    "anomaly-list": {
        "id": "water_never_falls",
        "type": "anomaly_detection",
        "selector": "plot_id,read_at,water_liters",
        "threshold": 1.0,
        "operator": ">=",
    },
    "accuracy-text": {
        "id": "zone_bound",
        "type": "accuracy",
        "selector": "zone,height_cm",
        "threshold": 1.0,
        "operator": ">=",
    },
    "uniqueness-repeat": {"id": "plot_key", "type": "uniqueness", "selector": "plot_id,plot_id"},
    "freshness-list": {
        "id": "reading_fresh",
        "type": "freshness",
        "selector": "read_at,plot_id",
        "window": "P1D",
    },
}
#: What a rule that cannot run is at each severity: the bundle row's severity, the exit code of
#: ``--strict``, and the list of a ``ValidationResult`` that holds it.
AT: Dict[str, Tuple[str, int, str]] = {
    "critical": ("warning", 1, "warnings"),
    "error": ("warning", 1, "warnings"),
    "warn": ("info", 0, "notes"),
    "info": ("info", 0, "notes"),
}
RULE_AT = "/exposes/0/contract/dq/rules/0"
#: The catalog code of the finding, as `issues[]` of `fluid validate --format json` lists it.
FINDING = "ERR_CONTRACT_DQ_RULE_NOT_EXECUTED"
#: How a text report names the row of the first rule of the first expose.
ROW = "contract: contract.resolved.yaml: exposes[0].contract.dq.rules[0]: "


def _contract(*rules: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.garden_readings_v1",
        "name": "Garden readings",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "greenhouse-team"}},
        "exposes": [
            {
                "exposeId": "readings",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/out/readings.parquet"},
                },
                "contract": {"schema": SCHEMA, "dq": {"rules": list(rules)}},
            }
        ],
    }


def _rule(kind: str, severity: str) -> Dict[str, Any]:
    return {**KINDS[kind], "severity": severity}


def _bundle(tmp_path: Path, contract: Dict[str, Any]) -> Path:
    path = tmp_path / "bundle.tgz"
    build_bundle_tgz(contract, path, contract_id=contract["id"])
    return path


def _validate(tgz: Path, capsys: pytest.CaptureFixture[str], *flags: str) -> Tuple[int, Dict]:
    """``fluid validate <bundle> --format json`` in this process: its exit code and report."""
    code = main(["validate", str(tgz), "--offline", "--format", "json", *flags])
    out = capsys.readouterr().out
    report, _end = json.JSONDecoder().raw_decode(out[out.index("{") :])
    return code, report


def _finding(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    found = [row for row in rows if row.get("rule") == FINDING]
    assert len(found) == 1, f"expected one {FINDING} row, the report lists {rows}"
    return found[0]


# ── the file and the bundle give the same finding ────────────────────────────────────────


def _file_issue(contract: Dict[str, Any]) -> Dict[str, Any]:
    """The finding ``fluid validate contract.fluid.yaml --format json`` lists for ``contract``."""
    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    assert result.is_valid is True, result.errors
    (issue,) = [i for i in build_issues(result) if i["code"] == FINDING]
    return issue


@pytest.mark.parametrize("severity", sorted(AT))
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_the_bundle_lists_the_finding_the_file_lists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str, severity: str
):
    level = AT[severity][0]
    contract = _contract(_rule(kind, severity))
    ours = _file_issue(contract)

    _code, report = _validate(_bundle(tmp_path, contract), capsys)

    row = _finding(report["issues"])
    same = ("message", "pointer", "fix", "example", "docs_url")
    assert {key: row[key] for key in same} == {key: ours[key] for key in same}
    assert (row["severity"], row["pointer"]) == (level, RULE_AT)
    assert (row["validator"], row["file"], row["code"]) == (
        "contract",
        "contract.resolved.yaml",
        "CONTRACT-RULE",
    )
    assert "not executed" in row["message"] and f"rule '{KINDS[kind]['id']}'" in row["message"]
    summary = report["summary"]
    assert (summary[level], summary["total"]) == (1, 1), summary


@pytest.mark.parametrize("severity", sorted(AT))
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_strict_bundle_validate_fails_only_for_a_rule_that_must_block(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str, severity: str
):
    level, strict_exit, _ = AT[severity]

    tgz = _bundle(tmp_path, _contract(_rule(kind, severity)))
    code, report = _validate(tgz, capsys, "--strict")

    assert code == strict_exit, report
    assert report["status"] == ("fail" if strict_exit else "pass")
    assert _finding(report["issues"])["severity"] == level


@pytest.mark.parametrize("severity", sorted(AT))
def test_a_bundle_that_is_not_strict_passes_and_still_lists_the_finding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], severity: str
):
    code, report = _validate(_bundle(tmp_path, _contract(_rule("anomaly-list", severity))), capsys)

    assert code == 0, report
    assert report["status"] == "pass"
    assert _finding(report["issues"])["pointer"] == RULE_AT


def test_every_rule_of_a_contract_is_listed_at_its_own_position(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    rules = [
        _rule("anomaly-list", "warn"),
        {
            "id": "sound",
            "type": "anomaly_detection",
            "selector": "water_liters",
            "severity": "error",
        },
        _rule("uniqueness-repeat", "error"),
    ]
    code, report = _validate(_bundle(tmp_path, _contract(*rules)), capsys, "--strict")

    found = sorted(
        (row["pointer"], row["severity"]) for row in report["issues"] if row.get("rule") == FINDING
    )
    assert found == [
        ("/exposes/0/contract/dq/rules/0", "info"),
        ("/exposes/0/contract/dq/rules/2", "warning"),
    ]
    assert code == 1, report


def test_rules_that_can_run_add_nothing_to_a_bundle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    sound = [
        ("accuracy", "height_cm"),
        ("anomaly_detection", "water_liters"),
        ("anomaly_detection", "*"),
        ("accuracy", "undeclared"),  # the data decides at run time
        ("anomaly_detection", None),  # declares too little: `fluid test` fails it, not validate
        ("uniqueness", "plot_id,read_at"),
    ]
    rules = [
        {"id": f"r{n}", "type": kind, "threshold": 0, "severity": "error"}
        | ({"selector": selector} if selector else {})
        for n, (kind, selector) in enumerate(sound)
    ]
    code, report = _validate(_bundle(tmp_path, _contract(*rules)), capsys, "--strict")

    assert (code, report["issues"]) == (0, []), report


# ── the checks both paths run ────────────────────────────────────────────────────────────


def _checked(contract: Dict[str, Any], *, schema_valid: bool = True) -> ValidationResult:
    result = ValidationResult(is_valid=True)
    FluidSchemaManager().check_whole_contract(contract, result, schema_valid=schema_valid)
    return result


@pytest.mark.parametrize("severity", sorted(AT))
def test_the_shared_checks_add_a_warning_or_a_note_by_severity(severity: str):
    attribute = AT[severity][2]

    result = _checked(_contract(_rule("anomaly-list", severity)))

    other = "notes" if attribute == "warnings" else "warnings"
    assert len(getattr(result, attribute)) == 1 and getattr(result, other) == []
    assert result.errors == [] and result.is_valid is True
    message = getattr(result, attribute)[0]
    assert result.issue_meta[message][:2] == ("contract_dq_rule_not_executed", RULE_AT)


def test_validate_contract_reports_what_the_shared_checks_report():
    contract = _contract(_rule("anomaly-list", "error"), _rule("freshness-list", "warn"))
    direct = _checked(contract)

    via_schema = FluidSchemaManager().validate_contract(contract, offline_only=True)

    assert via_schema.warnings == direct.warnings and via_schema.notes == direct.notes
    assert len(direct.warnings) == len(direct.notes) == 1


@pytest.mark.parametrize(
    "contract",
    [
        {},
        {"exposes": None},
        {"exposes": "readings"},
        {"exposes": [None, 5, "x", []]},
        {"exposes": [{}]},
        {"exposes": [{"contract": None}]},
        {"exposes": [{"contract": {"dq": None}}]},
        {"exposes": [{"contract": {"dq": {"rules": "all"}}}]},
        {"exposes": [{"contract": {"dq": {"rules": [None, 3, "r", []]}}}]},
        {"exposes": [{"contract": {"schema": "x", "dq": {"rules": [{"selector": ["a", "a"]}]}}}]},
    ],
)
def test_the_shared_checks_skip_a_shape_they_cannot_read(contract: Dict[str, Any]):
    # A bundle's report runs them on a contract that already failed its schema check.
    result = _checked(contract, schema_valid=False)

    assert (result.warnings, result.notes, result.errors) == ([], [], [])


@pytest.mark.parametrize("severity", [True, 5, ["error"], None])
def test_a_severity_that_is_not_text_is_only_a_note_here(severity: Any):
    # The schema check reports it; this finding must not crash on it.
    contract = _contract({**KINDS["anomaly-list"], "severity": severity})
    result = _checked(contract, schema_valid=False)

    assert result.warnings == [] and len(result.notes) == 1


@pytest.mark.parametrize("path", ["file", "bundle"])
def test_a_check_that_fails_unexpectedly_is_a_finding_on_both_paths(
    path: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    def broken(*_args: Any) -> bool:
        raise RuntimeError("a bug in a check")

    contract = _contract(_rule("anomaly-list", "warn"))
    tgz = _bundle(tmp_path, contract)
    monkeypatch.setattr(FluidSchemaManager, "_validate_unique_build_ids", broken)
    message = "Validation failed with error: a bug in a check"

    if path == "file":
        result = FluidSchemaManager().validate_contract(contract, offline_only=True)
        assert result.errors == [message] and result.is_valid is False
        return
    code, report = _validate(tgz, capsys)
    assert code == 1, report
    assert ("error", message) in [(row["severity"], row["message"]) for row in report["issues"]]


# ── the real CLI, as pipeline stage 2 and `fluid ship` run it ────────────────────────────

_NOT_INHERITED = ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION", "FLUID_RUN_ID")


def _env() -> Dict[str, str]:
    """The environment of a developer's shell without anything ``fluid ship`` reads from it."""
    dropped = set(_NOT_INHERITED)
    dropped.update(_ship_table.STAGE_TOGGLES.values())
    dropped.update(_ship_table.SHIP_VARIABLES)
    dropped.update(ci_source_names())
    return {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY") and k not in dropped}


def _fluid(cwd: Path, *argv: str) -> Tuple[int, str]:
    """Exit code and both streams (whitespace collapsed) of ``fluid`` run in ``cwd``."""
    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_env(),
    )
    return run.returncode, " ".join((run.stdout + run.stderr).split())


def _project(root: Path, severity: str) -> Path:
    """A project whose contract carries a column-list rule at ``severity``."""
    contract = _contract(_rule("anomaly-list", severity))
    (root / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    return root


def _built(root: Path) -> Path:
    """``root`` with ``b.tgz``, the bundle ``fluid bundle --env dev`` makes of its contract."""
    argv = ["contract.fluid.yaml", "--env", "dev", "--format", "tgz", "--out", "b.tgz"]
    code, out = _fluid(root, "bundle", *argv)
    assert code == 0, out
    return root


def _validate_cli(root: Path, *flags: str) -> Tuple[int, str]:
    return _fluid(root, "validate", "b.tgz", "--env", "dev", "--offline", *flags)


def _ship(root: Path, *flags: str) -> Tuple[int, str]:
    """``fluid ship`` through bundle and validate, the stages before anything is applied."""
    return _fluid(root, "ship", "contract.fluid.yaml", "--env", "dev", "--stage", "1-2", *flags)


@pytest.fixture(scope="module")
def blocking_project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A bundle of a contract whose ``error`` rule cannot run."""
    return _built(_project(tmp_path_factory.mktemp("blocking"), "error"))


def test_the_cli_fails_a_strict_bundle_and_says_why(blocking_project: Path):
    code, out = _validate_cli(blocking_project, "--strict")

    assert code == 1, out
    assert "Bundle fail" in out and "issues: 1 total (0 error, 1 warning, 0 info)" in out
    assert f"[warning] {ROW}" in out
    assert "rule 'water_never_falls' is an anomaly_detection rule over a column list" in out
    assert "Validation failed: warnings treated as errors (--strict)" in out


def test_the_cli_passes_a_bundle_that_is_not_strict_and_lists_the_warning(blocking_project: Path):
    code, out = _validate_cli(blocking_project)

    assert code == 0, out
    assert "Bundle pass" in out and f"[warning] {ROW}" in out


def test_the_cli_names_the_rule_as_the_error_under_quiet_strict(blocking_project: Path):
    code, out = _validate_cli(blocking_project, "--quiet", "--strict")

    assert code == 1, out
    assert out.startswith(f"ERROR (--strict): {ROW}"), out


@pytest.mark.parametrize("severity", ["warn", "info"])
def test_the_cli_passes_a_strict_bundle_and_lists_the_note_as_info(tmp_path: Path, severity: str):
    code, out = _validate_cli(_built(_project(tmp_path, severity)), "--strict")

    assert code == 0, out
    assert "issues: 1 total (0 error, 0 warning, 1 info)" in out and f"[info] {ROW}" in out
    assert "treated as errors" not in out


def test_fluid_ship_stops_at_validate_for_a_rule_that_must_block(tmp_path: Path):
    code, out = _ship(_project(tmp_path, "error"))

    assert code == 1, out
    assert "$ fluid validate runtime/bundle.tgz --env dev " in out and "--strict" in out
    assert f"[warning] {ROW}" in out
    assert "rule 'water_never_falls' is an anomaly_detection rule over a column list" in out
    assert "stage 2 validate failed (exit 1)" in out and "Ship complete" not in out
    report = json.loads((tmp_path / "runtime" / "validate-report.json").read_text("utf-8"))
    assert (report["status"], report["strict"]) == ("fail", True)
    assert report["summary"] == {"total": 1, "error": 0, "warning": 1, "info": 0}


@pytest.mark.parametrize(
    "severity,flags,row",
    [("warn", [], "info"), ("info", [], "info"), ("error", ["--no-strict"], "warning")],
    ids=["warn", "info", "error-no-strict"],
)
def test_fluid_ship_goes_on_when_the_rule_does_not_stop_it(
    tmp_path: Path, severity: str, flags: List[str], row: str
):
    code, out = _ship(_project(tmp_path, severity), *flags)

    assert code == 0, out
    assert f"[{row}] {ROW}" in out
    assert "Ship complete: 2 stage(s) passed" in out
