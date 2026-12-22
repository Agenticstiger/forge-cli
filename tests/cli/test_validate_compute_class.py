# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` checks the compute classes a contract names against ``fluid.compute.yaml``,
and reads no policy file for a contract that names none."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build import compute_policy as cp
from fluid_build.cli.validate import _run_contract_rules
from fluid_build.cli.validate import run as validate_run
from fluid_build.schema_manager import ValidationResult

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.validate_compute_class")

_POLICY = """\
fluidComputePolicy: 1
environments: [dev, prod]
snowflake:
  classes:
    transform-small:
      warehouses: {dev: DEV_XS, prod: PRD_S}
    dev-only:
      warehouses: {dev: DEV_XS}
"""


def _contract(**resources: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.1",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library-data"}},
        "builds": [
            {
                "id": "transform",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "select 1"},
                "execution": {
                    "trigger": {"type": "manual"},
                    "runtime": {"platform": "snowflake", "resources": resources},
                },
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }


def _validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contract: Dict[str, Any], *extra: str
) -> int:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    args = cli_mod.build_parser().parse_args(["validate", str(path), "--offline", *extra])
    return validate_run(args, LOG)


@pytest.fixture
def policy(tmp_path: Path) -> Path:
    (tmp_path / cp.POLICY_FILENAME).write_text(_POLICY)
    return tmp_path


def test_a_class_the_policy_defines_passes(policy, monkeypatch, capsys) -> None:
    assert _validate(policy, monkeypatch, _contract(computeClass="transform-small")) == 0
    assert "contract_compute_class" not in capsys.readouterr().out


def test_a_class_the_policy_does_not_define_fails_and_lists_the_defined_ones(
    policy, monkeypatch, capsys
) -> None:
    assert _validate(policy, monkeypatch, _contract(computeClass="transform-xl")) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "'transform-xl' is not in fluid.compute.yaml" in out
    assert "Defined: transform-small, dev-only." in out


def test_a_class_with_no_warehouse_in_an_environment_fails_for_that_environment(
    policy, monkeypatch, capsys
) -> None:
    assert _validate(policy, monkeypatch, _contract(computeClass="dev-only")) == 1
    assert "has no warehouse for 'prod'" in " ".join(capsys.readouterr().out.split())


def test_a_class_with_no_policy_file_fails_naming_where_it_looked(
    tmp_path, monkeypatch, capsys
) -> None:
    assert _validate(tmp_path, monkeypatch, _contract(computeClass="transform-small")) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "needs fluid.compute.yaml at the workspace root" in out


def test_a_policy_that_is_no_policy_fails_with_its_problem(policy, monkeypatch, capsys) -> None:
    (policy / cp.POLICY_FILENAME).write_text("fluidComputePolicy: 1\n")
    assert _validate(policy, monkeypatch, _contract(computeClass="transform-small")) == 1
    assert "environments" in capsys.readouterr().out


def test_both_a_class_and_a_warehouse_fail(policy, monkeypatch, capsys) -> None:
    contract = _contract(computeClass="transform-small", warehouse="LOANS_WH")
    assert _validate(policy, monkeypatch, contract) == 1
    assert "which cannot be used together" in " ".join(capsys.readouterr().out.split())


def test_a_contract_that_names_no_class_reads_no_policy_file(tmp_path, monkeypatch, capsys) -> None:
    """Not even to look for it: a workspace with no policy, or a broken one, is no concern of a
    contract that never names a class."""

    def touched(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a policy file was looked for")

    monkeypatch.setattr(cp, "locate", touched)
    monkeypatch.setattr(cp, "load_policy", touched)
    (tmp_path / cp.POLICY_FILENAME).write_text("not: [a policy")
    assert _validate(tmp_path, monkeypatch, _contract(warehouse="LOANS_WH")) == 0
    assert _validate(tmp_path, monkeypatch, _contract()) == 0
    assert "contract_compute_class" not in capsys.readouterr().out


def test_the_check_runs_for_the_environment_given(policy, monkeypatch, capsys) -> None:
    contract = _contract(computeClass="dev-only")
    assert _validate(policy, monkeypatch, contract, "--env", "dev") == 0


def test_the_rules_run_for_a_caller_that_passes_no_contract_path(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = ValidationResult(is_valid=True)
    args = SimpleNamespace(quiet=True, verbose=False, strict=False, offline=True)

    _run_contract_rules(_contract(), None, result, args, LOG)

    assert not [error for error in result.errors if "compute class" in str(error)]
