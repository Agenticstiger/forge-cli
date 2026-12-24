# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A check of ``fluid validate`` that raises is an error, because it checked nothing.

``fluid apply`` and ``fluid generate iac`` run the same code later and refuse what it refuses.
A crash in one of the checks below was logged with ``--verbose`` only, and the contract was
reported valid.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main

pytestmark = pytest.mark.unit

QUOTED = "shelf:" + "WHISPER"
CHECKS = [
    ("fluid_build.iac.providers.aws_layout.validate_aws_layout", "Glue table layout check"),
    ("fluid_build.iac.providers.gcp.validate_gcp_binding", "GCP binding check"),
    ("fluid_build.output_ports.vector.validate_vector_binding", "vector binding check"),
    ("fluid_build.iac.packaging.validate_packaging_block", "packaging check"),
    (
        "fluid_build.forge.product_types.normalize_metadata_in_place",
        "metadata consistency check",
    ),
    (
        "fluid_build.forge_datamodel.semantics_builder.validate_semantics_block",
        "semantic model check",
    ),
    (
        "fluid_build.forge.product_types.validate_composition_for_contract",
        "composition rule check",
    ),
]


def _expose(name: str) -> Dict[str, Any]:
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": "local", "format": "csv", "location": {"path": f"{name}.csv"}},
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }


def _write(tmp_path: Path, **fields: Any) -> str:
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation"}},
        "exposes": [_expose("loans"), _expose("returns")],
        **fields,
    }
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return str(path)


def _errors(argv: List[str], capsys: pytest.CaptureFixture[str]) -> List[Dict[str, Any]]:
    """The error findings of a run that must fail."""
    assert main([*argv, "--format", "json"]) != 0
    report = json.loads(capsys.readouterr().out)
    assert "WHISPER" not in json.dumps(report)
    return [issue for issue in report["issues"] if issue["severity"] == "error"]


def _crash(*_: Any, **__: Any) -> Any:
    raise RuntimeError(f"cannot read {QUOTED}")


def test_the_contract_is_valid_when_every_check_runs(tmp_path: Path) -> None:
    assert main(["validate", _write(tmp_path)]) == 0


@pytest.mark.parametrize("target, name", CHECKS, ids=[name for _, name in CHECKS])
def test_a_check_that_raises_fails_validate_and_names_only_the_class(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    name: str,
) -> None:
    monkeypatch.setattr(target, _crash)

    (issue,) = _errors(["validate", _write(tmp_path)], capsys)

    assert issue["code"] == "ERR_CONTRACT_CHECK_FAILED"
    assert f"The {name} stopped with RuntimeError and did not check" in issue["message"]
    assert "not reported valid" in issue["message"]


@pytest.mark.parametrize("target, name", CHECKS, ids=[name for _, name in CHECKS])
def test_beside_a_schema_error_the_crash_adds_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    name: str,
) -> None:
    monkeypatch.setattr(target, _crash)

    issues = _errors(["validate", _write(tmp_path, name=5)], capsys)

    assert issues
    assert not any("stopped with" in issue["message"] for issue in issues)


@pytest.mark.parametrize(
    "fields",
    [
        {"sovereignty": "EU"},
        {"exposes": 5},
        {"exposes": [{**_expose("loans"), "exposeId": []}]},
        {"exposes": [{**_expose("loans"), "policy": None}]},
        {"exposes": [{**_expose("loans"), "policy": ["readers"]}]},
    ],
    ids=[
        "sovereignty is a text",
        "exposes is a number",
        "exposeId is a list",
        "policy is null",
        "policy is a list",
    ],
)
def test_a_block_of_the_wrong_shape_is_a_schema_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fields: Dict[str, Any]
) -> None:
    issues = _errors(["validate", _write(tmp_path, **fields)], capsys)

    assert issues
    assert not any("stopped with" in issue["message"] for issue in issues)


def test_the_glue_layout_check_names_the_expose_it_stops_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def stops_on_returns(contract: Dict[str, Any]) -> Any:
        if any(expose["exposeId"] == "returns" for expose in contract["exposes"]):
            raise KeyError(QUOTED)
        return [], []

    monkeypatch.setattr(
        "fluid_build.iac.providers.aws_layout.validate_aws_layout", stops_on_returns
    )

    (issue,) = _errors(["validate", _write(tmp_path)], capsys)

    assert "stopped with KeyError" in issue["message"]
    assert "projection of expose returns, so" in issue["message"]
