# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What ``fluid validate``, ``fluid contract-validation`` and ``fluid plan`` print when they stop.

``--quiet`` means errors only: the error, on one line. A traceback is for ``--debug``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import contract_validation, main

pytestmark = pytest.mark.unit

_LONG = "a-reading-room-with-a-name-longer-than-a-line-of-the-terminal-" * 2


@pytest.fixture(autouse=True)
def _the_log_level_of_a_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """``conftest.py`` turns debug logging on for every test of the CLI."""
    monkeypatch.delenv("FLUID_LOG_LEVEL", raising=False)


def _contract(**fields: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation"}},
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
        **fields,
    }


def _write(folder: Path, document: Any) -> str:
    path = folder / "loans.fluid.yaml"
    text = document if isinstance(document, str) else yaml.safe_dump(document, sort_keys=False)
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    "document, flags, said",
    [
        (None, [], "Contract file not found: "),
        ("exposes: [", [], "Validation error: contract_load_failed: "),
        (_contract(fluidVersion="0.5.7"), [], "upgrade the contract to fluidVersion 0.7.x"),
        (_contract(), ["--min-version", ">=0.7.7"], "does not meet minimum requirement >=0.7.7"),
        (_contract(), ["--max-version", "<0.7.6"], "exceeds maximum allowed <0.7.6"),
    ],
    ids=["missing", "cannot be loaded", "old version", "below", "above"],
)
def test_quiet_prints_one_line_that_says_what_failed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    document: Any,
    flags: List[str],
    said: str,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    folder = tmp_path / _LONG
    folder.mkdir()
    path = str(folder / "gone.fluid.yaml") if document is None else _write(folder, document)

    assert main(["validate", path, "--quiet", *flags]) != 0

    printed = capsys.readouterr()
    lines = printed.err.strip().splitlines()
    assert len(lines) == 1 and said in lines[0], printed.err
    assert "error:" not in printed.out and "💡" not in printed.out
    if document in (None, "exposes: ["):
        assert _LONG in lines[0], "the path is broken over two lines"


def test_quiet_names_the_bundle_that_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = tmp_path / "loans.tgz"
    bundle.write_bytes(b"not an archive")

    assert main(["validate", str(bundle), "--quiet"]) != 0

    (line,) = capsys.readouterr().err.strip().splitlines()
    assert "bundle_validation_failed: " in line and line.count("loans.tgz") == 1


def test_quiet_prints_the_words_of_an_error_without_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deep = tmp_path.joinpath(*(["d"] * 40)) / "loans.fluid.yaml"

    assert main(["validate", str(deep), "--quiet"]) != 0

    assert "path_too_deep: Path depth exceeds maximum" in capsys.readouterr().err


def test_without_quiet_the_guidance_still_comes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["validate", _write(tmp_path, "exposes: [")]) != 0

    printed = capsys.readouterr()
    assert "Validation error: contract_load_failed" in printed.err
    assert "ERR_CONTRACT_LOAD_FAILED" in printed.out


@pytest.mark.parametrize("flags, traceback", [([], False), (["--debug"], True)])
def test_contract_validation_keeps_the_traceback_for_debug(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: List[str], traceback: bool
) -> None:
    path = _write(tmp_path, "exposes: [")

    assert main([*flags, "contract-validation", path]) == 1

    printed = capsys.readouterr()
    assert "Validation failed" in printed.err
    assert ("Traceback (most recent call last)" in printed.out + printed.err) is traceback


def test_the_plain_report_prints_an_issue_field_by_field(
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue = contract_validation.ValidationIssue(
        severity="error", category="schema", message="no column", path="exposes[0]", expected="id"
    )

    report = contract_validation.ValidationReport(
        contract_path="loans.fluid.yaml",
        contract_id="library.loans",
        contract_version="0.7.6",
        validation_time=datetime(2025, 1, 1),
        duration=0.0,
        issues=[issue],
    )

    contract_validation.output_plain_report(report)

    printed = capsys.readouterr().out
    assert "[ERROR] schema: no column\n  Path: exposes[0]\n  Expected: id\n" in printed
    assert "ValidationIssue(" not in printed


def test_plan_names_the_build_id_that_is_there_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    build = {
        "id": "load_loans",
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": "SELECT 1 AS loan_id"},
        "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
    }

    assert main(["plan", _write(tmp_path, _contract(builds=[build, dict(build)]))]) != 0

    printed = capsys.readouterr()
    said = " ".join((printed.out + printed.err).split())
    assert "load_loans" in said and "already used by" in said
