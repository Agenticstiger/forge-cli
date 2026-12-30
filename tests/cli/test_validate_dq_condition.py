# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` on a dq rule of ``type: condition``: through the real parser and
``validate.run``, a valid contract passes (the tie note never fails ``--strict``), and a refusal
reaches the JSON document's ``issues[]`` under its own catalog code with its pointer and fix."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build._schema_versions import schema_label
from fluid_build.cli.validate import run as validate_run
from tests.data_rules._condition_support import library, rules_of

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.validate_dq_condition")


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    return tmp_path


def _fluid(contract: Dict[str, Any], *flags: str) -> int:
    path = Path("contract.fluid.yaml")
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    args = cli_mod.build_parser().parse_args(["validate", str(path), "--offline", *flags])
    return validate_run(args, LOG)


def _json(contract: Dict[str, Any], capsys) -> Dict[str, Any]:
    _fluid(contract, "--format", "json")
    return json.loads(capsys.readouterr().out)


def _condition_issues(doc: Dict[str, Any]) -> list:
    return [i for i in doc.get("issues", []) if i["code"] == "ERR_CONTRACT_DQ_CONDITION"]


def test_the_three_rules_validate_even_with_strict(workspace: Path, capsys) -> None:
    assert _fluid(library(), "--strict") == 0
    assert "Valid FLUID contract" in capsys.readouterr().out


def test_the_tie_note_is_a_note_under_the_condition_code(workspace: Path, capsys) -> None:
    doc = _json(library(), capsys)
    assert doc["valid"] is True
    [issue] = _condition_issues(doc)
    assert issue["severity"] == "note"
    assert issue["pointer"] == "/exposes/0/contract/dq/rules/0/group/summaries"
    assert "tie on every orderBy column" in issue["message"]


def test_a_refusal_fails_the_run_with_its_pointer_code_and_fix(workspace: Path, capsys) -> None:
    contract = library()
    rules_of(contract)[0]["group"]["orderBy"] = ["status"]
    assert _fluid(contract) == 1
    capsys.readouterr()
    doc = _json(contract, capsys)
    assert doc["valid"] is False
    [issue] = [i for i in _condition_issues(doc) if i["severity"] == "error"]
    assert issue["pointer"] == "/exposes/0/contract/dq/rules/0/group/orderBy/0"
    assert "collation" in issue["message"]
    assert issue["fix"].startswith("order by a number, date or timestamp column")
    assert issue["example"].startswith("fluid validate")


def test_the_schema_refusals_come_through_validate(workspace: Path, capsys) -> None:
    contract = library()
    rules_of(contract)[1]["operator"] = "!="
    rules_of(contract)[1]["selector"] = "booked_minutes"
    doc = _json(contract, capsys)
    assert doc["valid"] is False
    joined = " ".join(doc["errors"])
    assert "selector is not allowed on it" in joined
    assert "is not one of" in joined


def test_a_0_7_6_contract_is_told_to_declare_0_7_7(workspace: Path, capsys) -> None:
    contract = library()
    contract["fluidVersion"] = "0.7.6"
    for expose in contract["exposes"]:
        expose.pop("semantics", None)
    doc = _json(contract, capsys)
    assert doc["valid"] is False
    assert f"fields of the {schema_label('0.7.7')} schema" in " ".join(doc["errors"])
