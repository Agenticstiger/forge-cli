# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What ``fluid validate``, ``fluid test --help`` and the Soda engine say about
``contract.quality[]`` and ``contract.invariants[]``."""

from __future__ import annotations

import argparse
from typing import Any, Dict

import pytest

from fluid_build.cli import test as test_cmd
from fluid_build.cli import validate as validate_cmd
from fluid_build.exporters.sodacl import render_sodacl_document
from fluid_build.schema_manager import ValidationResult


def _contract(platform: str, severity: str = "error") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "Beds",
        "exposes": [
            {
                "exposeId": "beds",
                "binding": {"platform": platform, "format": "parquet"},
                "contract": {
                    "schema": [{"name": "height_cm", "type": "INTEGER"}],
                    "quality": [
                        {"rule": "tall", "expression": "height_cm > 10", "severity": severity}
                    ],
                    "invariants": [{"id": "positive", "check": "height_cm > 0"}],
                },
            }
        ],
    }


def _result() -> ValidationResult:
    return ValidationResult(is_valid=True, errors=[], warnings=[], notes=[])


@pytest.mark.parametrize("platform", ["local", "gcp", "databricks"])
def test_validate_notes_where_a_quality_rule_runs(platform: str) -> None:
    result = _result()
    validate_cmd._quality_run_check(result, _contract(platform))
    assert len(result.notes) == 1 and not result.warnings
    assert "tall" in result.notes[0] and "fluid test` runs" in result.notes[0]


@pytest.mark.parametrize("platform", ["aws", "snowflake", "postgres"])
def test_validate_warns_when_an_error_rule_can_never_run_and_notes_the_others(
    platform: str,
) -> None:
    loud = _result()
    validate_cmd._quality_run_check(loud, _contract(platform, "error"))
    assert len(loud.warnings) == 1 and not loud.notes
    assert "not executed" in loud.warnings[0] and platform in loud.warnings[0]
    quiet = _result()
    validate_cmd._quality_run_check(quiet, _contract(platform, "warning"))
    assert len(quiet.notes) == 1 and not quiet.warnings


def test_a_contract_with_no_quality_block_gets_no_note() -> None:
    contract = _contract("local")
    del contract["exposes"][0]["contract"]["quality"]
    result = _result()
    validate_cmd._quality_run_check(result, contract)
    assert not result.notes and not result.warnings


def test_the_engine_help_says_which_engine_reads_which_rules() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    test_cmd.register(sub)
    text = " ".join(sub.choices["test"].format_help().split())
    assert (
        "The native and Soda engines read exposes[].contract.dq.rules[]; the native engine "
        "also runs contract.quality[] and contract.invariants[]" in text
    )


def test_the_soda_engine_lists_quality_and_invariants_as_not_checked() -> None:
    contract = _contract("local")
    rendering = render_sodacl_document(contract)
    rendering.unmapped.extend(test_cmd._invariant_rules_unmapped(contract))
    described = " ".join(rule.describe() for rule in rendering.unmapped)
    assert "beds.tall" in described and "without --engine soda" in described
    assert "beds.positive" in described
    assert rendering.has_checks is False and rendering.declared == 2
