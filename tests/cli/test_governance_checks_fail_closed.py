# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Governance checks report what they did not do.

``fluid validate`` fails when its governance check cannot run: a crash inside it used to be
swallowed (logged only with ``--verbose``), so the contract was reported valid with none of its
grants, masks or row filters checked. It is an error now, naming the exception's class and
never its message, which could quote the contract. ``fluid policy compile`` reports a grant it
refuses as a refusal, not as a compiler crash, and ``fluid policy-apply`` on Snowflake says
what ``fluid apply`` writes there.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main

pytestmark = pytest.mark.unit

CONTRACT_TEXT = "role:" + "WHISPER"


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
            }
        ],
    }


def _write(tmp_path: Path) -> str:
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(), sort_keys=False), encoding="utf-8")
    return str(path)


def _flat(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    return " ".join((captured.out + " " + captured.err).split())


def test_the_contract_is_valid_when_the_check_runs(tmp_path: Path) -> None:
    assert main(["validate", _write(tmp_path)]) == 0


@pytest.mark.parametrize("verbose", [False, True], ids=["quiet", "verbose"])
def test_a_check_that_crashes_fails_validate_and_names_only_the_class(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    verbose: bool,
) -> None:
    def _crash(_contract: Any) -> Any:
        raise RuntimeError(f"cannot resolve {CONTRACT_TEXT}")

    monkeypatch.setattr("fluid_build.iac.governance_validation.validate_governance", _crash)
    argv = ["validate", _write(tmp_path)] + (["--verbose"] if verbose else [])
    assert main(argv) != 0
    out = _flat(capsys)
    assert "The governance check stopped with RuntimeError" in out
    assert "WHISPER" not in out


def test_the_crash_is_reported_as_a_check_that_did_not_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    def _crash(_contract: Any) -> Any:
        raise KeyError(CONTRACT_TEXT)

    monkeypatch.setattr("fluid_build.iac.governance_validation.validate_governance", _crash)
    assert main(["validate", _write(tmp_path), "--format", "json"]) != 0
    report = json.loads(capsys.readouterr().out)
    (issue,) = [i for i in report["issues"] if "governance check stopped" in i["message"]]
    assert issue["code"] == "ERR_CONTRACT_CHECK_FAILED"
    assert "WHISPER" not in json.dumps(report)


@pytest.mark.parametrize("schema_valid", [True, False], ids=["schema-valid", "schema-invalid"])
def test_a_crash_is_reported_only_when_the_schema_holds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    schema_valid: bool,
) -> None:
    """A contract with schema errors is not valid already, and the fix of a crash there is
    to fix those errors first: the crash adds no finding of its own. On a contract the schema
    accepts, the crash is the finding that keeps it from being reported valid."""
    import json

    crashed: List[bool] = []

    def _crash(_contract: Any) -> Any:
        crashed.append(True)
        raise TypeError(CONTRACT_TEXT)

    monkeypatch.setattr("fluid_build.iac.governance_validation.validate_governance", _crash)
    contract = _contract()
    if not schema_valid:
        contract["name"] = 5
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    assert main(["validate", str(path), "--format", "json"]) != 0
    assert crashed
    report = json.loads(capsys.readouterr().out)
    codes = [issue["code"] for issue in report["issues"] if issue["severity"] == "error"]
    if schema_valid:
        assert codes == ["ERR_CONTRACT_CHECK_FAILED"]
    else:
        assert codes and all(code.startswith("ERR_CONTRACT_SCHEMA_") for code in codes), codes
    assert report["valid"] is False
    assert "WHISPER" not in json.dumps(report)


@pytest.mark.parametrize("mode", ["check", "enforce"])
def test_policy_apply_on_snowflake_names_what_fluid_apply_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    """``fluid policy-apply`` applies nothing on Snowflake; it says what ``fluid apply`` does
    write there, not that a cloud provider's IAM is applied elsewhere."""
    contract = _contract()
    contract["accessPolicy"] = {
        "grants": [{"principal": "role:LIBRARIAN", "permissions": ["read"]}]
    }
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    bindings = tmp_path / "bindings.json"
    assert main(["policy", "compile", str(path), "--out", str(bindings)]) == 0
    capsys.readouterr()
    assert main(["policy-apply", str(bindings), "--mode", mode]) == 0
    out = _flat(capsys)
    assert "'snowflake' provider has no standalone policy applier" in out
    assert "column restrictions become masking policies" in out
    assert "IAM/GRANT" not in out


def test_a_grant_policy_compile_refuses_is_a_refusal_not_a_crash(tmp_path: Path) -> None:
    import argparse
    import logging

    from fluid_build.cli import _error_catalog as catalog
    from fluid_build.cli import policy_compile
    from fluid_build.cli._common import CLIError

    contract = _contract()
    contract["accessPolicy"] = {
        "grants": [{"principal": "role:LIBRARIAN", "permissions": ["admin"]}]
    }
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    args = argparse.Namespace(contract=str(path), out=str(tmp_path / "bindings.json"))
    with pytest.raises(CLIError) as caught:
        policy_compile.run(args, logging.getLogger("test.policy.refused"))
    assert caught.value.event == "policy_compile_refused"
    assert "policy compile refused a grant" in str(caught.value.context["error"])
    assert "traceback" not in " ".join(catalog.suggestions_for("policy_compile_refused"))
