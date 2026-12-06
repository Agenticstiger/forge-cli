# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` names the columns the privacy block withholds by a tie, before a profile.

A note, not a warning: the contract is right as written, and ``--strict`` must not fail on it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

from fluid_build.cli.validate import _privacy_check
from fluid_build.schema_manager import ValidationResult
from tests.profiler import _library as library


def _checked(block):
    contract = library.contract()
    contract["privacy"] = block
    result = ValidationResult(is_valid=True)
    _privacy_check(result, contract, SimpleNamespace(verbose=False), None)
    return result


def test_a_column_tied_to_a_sensitive_one_is_named_before_a_profile():
    result = _checked(
        {
            "formalDpRequired": False,
            "sensitiveColumns": [{"expose": "branch", "column": "branch_id"}],
        }
    )
    notes = [str(each) for each in result.notes]
    tied = [each for each in notes if "card.branch_id" in each]
    assert tied, notes
    assert "branch.branch_id" in tied[0] and "relationship" in tied[0]
    assert not result.warnings and not result.errors


def test_a_listed_column_alone_is_not_named_again():
    result = _checked(
        {"formalDpRequired": False, "sensitiveColumns": [{"expose": "card", "column": "valid_to"}]}
    )
    assert not [each for each in map(str, result.notes) if "card.valid_to is withheld" in each]


def test_a_block_with_an_error_names_no_tie():
    result = _checked({"sensitiveColumns": [{"expose": "nowhere", "column": "x"}]})
    assert result.errors
    assert not [each for each in map(str, result.notes) if "withheld" in each]


def test_the_check_imports_no_profiler():
    contract = library.contract()
    contract["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [{"expose": "branch", "column": "branch_id"}],
    }
    code = (
        "import json, sys\n"
        "from types import SimpleNamespace\n"
        "from fluid_build.cli.validate import _privacy_check\n"
        "from fluid_build.schema_manager import ValidationResult\n"
        "r = ValidationResult(is_valid=True)\n"
        "_privacy_check(r, json.load(sys.stdin), SimpleNamespace(verbose=False), None)\n"
        "assert r.notes\n"
        "print(sorted(m for m in sys.modules if m.startswith('fluid_build.profiler')))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps(contract),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.strip() == "[]"
