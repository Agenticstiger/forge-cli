# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A short credential value does not blank ordinary words in what a command emits.

``AWS_SECRET_ACCESS_KEY=test`` is what a local emulator expects, and ``test`` is also a folder, a
column and a word. Text a command prints or writes to the file the operator asked for (``--out``,
``--report``) masks a registered value only at 6 characters or more, as the console does; what
the tool keeps on its own (the validation history, a run record) masks it at any length. A 6-character
or longer value is masked everywhere.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.observability import secret_redactor as sr

pytestmark = pytest.mark.unit

#: Built at run time so no source line holds a literal a scanner takes for a credential.
SHORT = "te" + "st"
LONG = "Zq" + "7x" * 5


def _register(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    sr.forget_known_secrets()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", value)
    sr.register_secrets_from_environ()


def _contract(column_type: str, column: str) -> Dict[str, Any]:
    return {
        "id": "library.loans",
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "name": "loans",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "./loans.csv"},
                },
                "contract": {"schema": [{"name": column, "type": column_type}]},
            }
        ],
    }


def _two_contracts(tmp_path: Path, column: str) -> None:
    (tmp_path / "a.fluid.yaml").write_text(yaml.safe_dump(_contract("string", column)))
    (tmp_path / "b.fluid.yaml").write_text(yaml.safe_dump(_contract("integer", column)))


def _diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.chdir(tmp_path)
    main(["diff", "b.fluid.yaml", "--baseline", "a.fluid.yaml", "--out", "o.json"])
    return capsys.readouterr(), (tmp_path / "o.json").read_text(encoding="utf-8")


def test_diff_keeps_a_column_named_like_a_short_credential_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_contracts(tmp_path, SHORT)
    _register(monkeypatch, SHORT)

    shown, written = _diff(tmp_path, monkeypatch, capsys)

    assert f"schema.{SHORT}.type" in shown.out + shown.err
    assert f"schema.{SHORT}.type" in written
    assert "REDACTED" not in written


def test_diff_still_masks_a_credential_value_of_six_characters_or_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_contracts(tmp_path, LONG)
    _register(monkeypatch, LONG)

    shown, written = _diff(tmp_path, monkeypatch, capsys)

    assert LONG not in shown.out + shown.err
    assert LONG not in written
    assert "REDACTED" in written


def test_a_build_runners_printed_error_keeps_the_word_and_the_stored_one_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.build_runners import base

    _register(monkeypatch, SHORT)
    error = RuntimeError("table test_orders: column test is missing, run a test")

    assert base._printed(error) == str(error)
    # What the run record keeps (``outcome["error"]``) masks the value at any length.
    assert base._redacted(error) == (
        "table test_orders: column ***REDACTED*** is missing, run a ***REDACTED***"
    )


def test_a_credential_value_of_six_characters_is_masked_in_the_printed_error_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.build_runners import base

    _register(monkeypatch, LONG)

    assert LONG not in base._printed(RuntimeError(f"login failed for {LONG}"))


def test_the_bundle_validate_json_and_its_report_keep_a_path_segment_like_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / SHORT
    folder.mkdir()
    (folder / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract("string", "id")), encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    assert (
        main(
            ["bundle", f"{SHORT}/contract.fluid.yaml", "--format", "tgz", "--out", f"{SHORT}/b.tgz"]
        )
        == 0
    )
    capsys.readouterr()
    _register(monkeypatch, SHORT)

    main(["validate", f"{SHORT}/b.tgz", "--format", "json", "--report", "r.json"])

    out = capsys.readouterr().out
    assert f'"input": "{SHORT}/b.tgz"' in out or f"/{SHORT}/b.tgz" in out
    assert "REDACTED" not in out
    assert "REDACTED" not in (tmp_path / "r.json").read_text(encoding="utf-8")


def _record(history: Any, contract: str, resource: str) -> None:
    from fluid_build.providers.validation_provider import ValidationResult

    history.record_validation(
        contract, ValidationResult(resource_name=resource, success=True, issues=[]), "local"
    )


def test_a_history_written_before_the_value_was_registered_still_joins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers.validation_cache import ValidationResultHistory

    sr.forget_known_secrets()
    history = ValidationResultHistory(history_dir=tmp_path)
    for _ in range(2):
        _record(history, f"{SHORT}/contract.fluid.yaml", SHORT)
    _register(monkeypatch, SHORT)

    found = history.detect_drift(f"{SHORT}/contract.fluid.yaml", SHORT)

    assert found["message"] != "Insufficient historical data"


def test_a_history_written_after_the_value_was_registered_joins_when_it_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers.validation_cache import ValidationResultHistory

    history = ValidationResultHistory(history_dir=tmp_path)
    _register(monkeypatch, SHORT)
    for _ in range(2):
        _record(history, f"{SHORT}/contract.fluid.yaml", SHORT)
    stored = history.history_file.read_text(encoding="utf-8")
    # The tool's own history masks the value at any length, and holds the value nowhere.
    assert f'"contract": "{SHORT}/' not in stored
    sr.forget_known_secrets()

    found = history.detect_drift(f"{SHORT}/contract.fluid.yaml", SHORT)

    assert found["message"] != "Insufficient historical data"


def test_a_history_written_and_read_under_the_same_registration_reports_its_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers.validation_cache import ValidationResultHistory
    from fluid_build.providers.validation_provider import ValidationIssue, ValidationResult

    history = ValidationResultHistory(history_dir=tmp_path)
    _register(monkeypatch, SHORT)
    history.record_validation(
        f"{SHORT}/c.yaml", ValidationResult(resource_name=SHORT, success=True, issues=[]), "local"
    )
    broken = ValidationResult(
        resource_name=SHORT,
        success=False,
        issues=[ValidationIssue(severity="error", category="schema", message="m", path="p")],
    )
    history.record_validation(f"{SHORT}/c.yaml", broken, "local")

    found = history.detect_drift(f"{SHORT}/c.yaml", SHORT)

    assert found["drift_detected"] is True


# One row per sink family that only prints (or raises an error that is only shown): the text of a
# column called like a 4-character credential value survives, a 6-character value does not.


def _sinks() -> Any:
    from fluid_build.build_runners.spark._reconcile import _clean
    from fluid_build.cli._airflow_api import _short
    from fluid_build.forge.core.custom_scaffold_artifacts import FanoutError, _refuse

    def scaffold(text: str) -> str:
        try:
            _refuse(text, "x")
        except FanoutError as exc:
            return str(exc)
        return ""

    return {
        "airflow api": _short,
        "spark reconcile": _clean,
        "scaffold refusal": scaffold,
    }


@pytest.mark.parametrize("family", ["airflow api", "spark reconcile", "scaffold refusal"])
def test_a_printed_sink_keeps_the_word_of_a_short_value_and_masks_a_long_one(
    family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = _sinks()[family]
    _register(monkeypatch, SHORT)
    assert SHORT in sink(f"column {SHORT} is missing")

    _register(monkeypatch, LONG)
    assert LONG not in sink(f"login failed for {LONG}")


def test_the_opentofu_failure_text_keeps_the_word_of_a_short_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from fluid_build.cli._apply_opentofu_engine import _apply_failure

    _register(monkeypatch, SHORT)
    result = SimpleNamespace(
        events=[],
        stderr=f"Error: column {SHORT} is missing",
        stdout="",
        returncode=1,
    )

    error = _apply_failure(result, ".")

    assert f"column {SHORT} is missing" in str(error.__dict__)


def test_a_credential_variable_with_a_short_value_draws_one_warning_that_names_it_not_the_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    sr.forget_known_secrets()
    sr._warned.clear()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SHORT)
    with caplog.at_level(logging.WARNING, logger="fluid.observability.redaction"):
        sr.register_secrets_from_environ()
        sr.register_secrets_from_environ()  # a second registration is not a second warning

    lines = [r.getMessage() for r in caplog.records if "AWS_SECRET_ACCESS_KEY" in r.getMessage()]
    assert len(lines) == 1
    assert SHORT not in lines[0].replace("AWS_SECRET_ACCESS_KEY", "")
    assert "6 characters" in lines[0] and "printed output" in lines[0] and "--out" in lines[0]


def test_a_credential_variable_with_a_long_value_draws_no_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    sr.forget_known_secrets()
    sr._warned.clear()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", LONG)
    with caplog.at_level(logging.WARNING, logger="fluid.observability.redaction"):
        sr.register_secrets_from_environ()

    assert not [r for r in caplog.records if "AWS_SECRET_ACCESS_KEY" in r.getMessage()]
