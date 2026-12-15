# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` reads a table's schema live, and a cached one only with ``--cache``.

A cached schema can predate a change to the table: a column dropped after a passing run still
matched for the cache's hour, so the next run passed. The schema is read live unless
``--cache`` is given, and a check a cached schema answered says so, with the schema's age.
The BigQuery client is a stand-in, and the cache lives under a temporary home.
"""

from __future__ import annotations

import types
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build.cli import contract_validation
from fluid_build.cli import test as fluid_test_command
from fluid_build.cli.contract_validation import ContractValidator
from fluid_build.cli.test import _PASS, _SKIP, _build_check_rows
from fluid_build.providers.bigquery_validation import BigQueryValidationProvider
from tests.cli.test_fluid_test_bigquery_location import BOTH_COLUMNS, PROJECT, _Client, _contract

pytestmark = pytest.mark.unit

ISBN_ONLY = [("isbn", "STRING", "REQUIRED")]
LOCATION = {"project": PROJECT, "dataset": "library", "table": "books"}
SCHEMA_RULE = {"id": "conforms", "type": "schema", "selector": "*", "severity": "error"}


@pytest.fixture
def contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The contract file, with the validation cache under a temporary home."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(contract_validation, "BIGQUERY_AVAILABLE", True)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(LOCATION)), encoding="utf-8")
    return path


def _run(
    contract: Path,
    monkeypatch: pytest.MonkeyPatch,
    columns: List[Tuple[str, str, str]],
    **options: Any,
) -> Tuple[Any, _Client]:
    """One validation of the table, as it has ``columns`` now."""
    client = _Client(columns)
    monkeypatch.setattr(BigQueryValidationProvider, "client", property(lambda self: client))
    validator = ContractValidator(
        contract, provider_name="gcp", track_history=False, project=PROJECT, **options
    )
    return validator.validate(), client


def _rows(report: Any) -> Dict[str, Tuple[str, str]]:
    return {name: (status, detail) for status, name, detail in _build_check_rows(report)}


def test_a_column_dropped_after_a_passing_run_fails_the_next_run(
    contract: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = _run(contract, monkeypatch, BOTH_COLUMNS)
    second, client = _run(contract, monkeypatch, ISBN_ONLY)

    assert first.is_valid()
    assert client.asked, "the second run read the table"
    assert not second.is_valid()
    assert any("pages" in i.message for i in second.issues if i.category == "missing_field")
    assert [i for i in second.issues if i.category == "cache"] == []


def test_with_cache_the_checks_a_cached_schema_answered_say_so(
    contract: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(contract, monkeypatch, BOTH_COLUMNS, use_cache=True)
    report, client = _run(contract, monkeypatch, ISBN_ONLY, use_cache=True)

    assert client.asked == [], "the cache answered"
    (cached,) = [i for i in report.issues if i.category == "cache"]
    assert cached.severity == "info"
    assert isinstance(cached.actual, int) and 0 <= cached.actual < 60
    assert "--cache" in cached.message and "without --cache" in cached.suggestion
    rows = _rows(report)
    for name in ("Resource exists", "Schema fields", "Row count / SLA"):
        status, detail = rows[name]
        assert status == _PASS
        assert "schema read from the cache for 1 resource(s), written up to" in detail
        assert detail.endswith("(--cache)")
    assert "cache" not in rows["Binding configuration"][1]


def test_with_cache_a_schema_rule_the_cached_schema_decided_says_so(
    contract: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = _contract(LOCATION)
    document["exposes"][0]["contract"]["dq"] = {"rules": [SCHEMA_RULE]}
    contract.write_text(yaml.safe_dump(document), encoding="utf-8")
    _run(contract, monkeypatch, BOTH_COLUMNS, use_cache=True)
    report, _ = _run(contract, monkeypatch, ISBN_ONLY, use_cache=True)

    (outcome,) = [c for c in report.checks if c.rule_type == "schema"]
    assert outcome.passed
    assert "schema read from the cache, written" in outcome.message
    status, detail = _rows(report)["Quality tests"]
    assert status == _PASS and detail.endswith("(--cache)")


def test_with_cache_the_junit_report_prints_the_cache_note(
    contract: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _run(contract, monkeypatch, BOTH_COLUMNS, use_cache=True)
    report, _ = _run(contract, monkeypatch, ISBN_ONLY, use_cache=True)
    out = tmp_path / "report.xml"

    fluid_test_command._output_junit(report, str(out))

    cases = [c for c in ET.parse(out).getroot().iter("testcase") if c.get("name") == "cache"]
    assert len(cases) == 1 and cases[0].find("failure") is None
    assert cases[0].findtext("system-out").startswith("[INFO] Schema read from the cache, written")


def test_the_cache_note_skips_a_row_that_did_not_run() -> None:
    issue = contract_validation.ValidationIssue("info", "cache", "m", "p", actual=12)
    report = types.SimpleNamespace(issues=[issue], checks=[])
    rows = [(_SKIP, "Schema fields", "not checked (--no-data)"), (_PASS, "Row count / SLA", "OK")]

    note = "schema read from the cache for 1 resource(s), written up to 12s ago (--cache)"
    assert fluid_test_command._note_cached_schemas(rows, report) == [
        (_SKIP, "Schema fields", "not checked (--no-data)"),
        (_PASS, "Row count / SLA", f"OK; {note}"),
    ]


@pytest.mark.parametrize("command", ["test", "contract-validation"])
def test_the_commands_read_live_unless_asked(command: str) -> None:
    from fluid_build.cli import build_parser

    parser = build_parser()

    def cache(*flags: str) -> bool:
        return parser.parse_args([command, "contract.fluid.yaml", *flags]).cache

    assert cache() is False
    assert cache("--cache") is True
    assert cache("--no-cache") is False


def test_cache_clear_empties_the_cache_when_the_run_reads_live(
    contract: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(contract, monkeypatch, BOTH_COLUMNS, use_cache=True)
    cache_dir = Path.home() / ".fluid" / "cache"
    assert list(cache_dir.glob("*.json"))

    ContractValidator(
        contract, provider_name="gcp", track_history=False, use_cache=False, cache_clear=True
    )

    assert list(cache_dir.glob("*.json")) == []
