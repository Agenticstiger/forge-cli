# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` refuses a Snowflake binding the module cannot apply as written."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build.cli.validate import run as validate_run

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.validate_snowflake_binding_shape")


def _contract(location: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.1",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library-data"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": location,
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }


def _validate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contract: Dict[str, Any]) -> int:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    args = cli_mod.build_parser().parse_args(["validate", str(path), "--offline"])
    return validate_run(args, LOG)


def test_a_table_with_no_name_fails_validate(tmp_path, monkeypatch, capsys) -> None:
    code = _validate(
        tmp_path, monkeypatch, _contract({"database": "SHELF_DB", "schema": "LENDING"})
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "exposes[loans]" in out
    assert "binding.location.table" in out


def test_a_key_snowflake_never_reads_fails_validate(tmp_path, monkeypatch, capsys) -> None:
    location = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS", "topic": "t"}
    code = _validate(tmp_path, monkeypatch, _contract(location))
    out = capsys.readouterr().out
    assert code == 1
    assert "binding.location.topic" in out


def test_a_complete_table_passes_validate(tmp_path, monkeypatch, capsys) -> None:
    location = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"}
    assert _validate(tmp_path, monkeypatch, _contract(location)) == 0
