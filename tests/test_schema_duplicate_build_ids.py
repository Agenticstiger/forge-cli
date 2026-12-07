# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build id is used once: a repeated ``builds[].id`` is an error at default validate.

Two builds sharing an id passed ``fluid validate``, even under ``--strict``. Later stages
then failed with a message that does not name the id (``planner_failed: 'schedule_...'``,
a dependency cycle), or one build wrote over the other's result: the id names the build's
run state, its result table and its schedule task. JSON Schema cannot say "unique on one
key" (``uniqueItems`` compares whole items), so the rule is a code check in the shared
whole-contract validation that validate, plan and apply all run.
"""

from __future__ import annotations

import copy
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit


def _build(build_id: Any, sql: str = "SELECT 1 AS loan_id") -> Dict[str, Any]:
    build: Dict[str, Any] = {
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": sql},
    }
    if build_id is not None:
        build["id"] = build_id
    return build


def _contract(*builds: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.library_loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation-team"}},
        "builds": copy.deepcopy(list(builds)),
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/out/loans.parquet"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
        ],
    }


def _validate(contract: Dict[str, Any]) -> Any:
    return FluidSchemaManager().validate_contract(contract, offline_only=True)


def test_a_repeated_build_id_is_an_error_naming_both_entries() -> None:
    result = _validate(_contract(_build("load_loans"), _build("load_loans", "SELECT 2")))
    assert result.is_valid is False
    assert len(result.errors) == 1
    message = result.errors[0]
    assert message.startswith("builds[1].id:")
    assert "'load_loans'" in message
    assert "builds[0]" in message and "builds[1]" in message
    assert "own id" in message  # the fix
    event, pointer, _fix = result.issue_meta[message]
    assert (event, pointer) == ("contract_duplicate_build_id", "/builds/1/id")


def test_every_later_use_is_reported_against_the_first() -> None:
    result = _validate(_contract(_build("a"), _build("b"), _build("a"), _build("a")))
    assert [m.split(":")[0] for m in result.errors] == ["builds[2].id", "builds[3].id"]
    assert all("builds[0]" in m for m in result.errors)
    assert [result.issue_meta[m][1] for m in result.errors] == ["/builds/2/id", "/builds/3/id"]


def test_distinct_ids_pass() -> None:
    result = _validate(_contract(_build("load_loans"), _build("load_members", "SELECT 2")))
    assert result.is_valid is True and result.errors == []


def test_ids_that_differ_only_in_case_are_not_this_checks_to_refuse() -> None:
    # the planner refuses two ids that share one result table (build_ids_collide), and an id's
    # case is the author's; this check is about the one literal id
    result = _validate(_contract(_build("Load"), _build("load", "SELECT 2")))
    assert result.is_valid is True


@pytest.mark.parametrize("missing", [None, "", 7, ["a"]], ids=["absent", "empty", "int", "list"])
def test_builds_without_a_usable_id_are_left_to_the_schema(missing: Any) -> None:
    contract = _contract(_build(missing), _build(missing, "SELECT 2"))
    result = _validate(contract)
    assert not any("contract_duplicate_build_id" == v[0] for v in result.issue_meta.values())


def test_the_check_runs_beside_other_errors() -> None:
    contract = _contract(_build("a"), _build("a"))
    del contract["name"]  # a schema error
    result = _validate(contract)
    events = {event for event, _p, _f in result.issue_meta.values()}
    assert "contract_duplicate_build_id" in events
    assert any("name" in m for m in result.errors)


def test_a_contract_without_builds_is_unchanged() -> None:
    contract = _contract()
    del contract["builds"]
    assert _validate(contract).is_valid is True
    contract["builds"] = "not a list"  # the schema's to refuse, never a crash here
    _validate(contract)


# ── the real CLI ────────────────────────────────────────────────────────────

_NOT_INHERITED = ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION")


def _cli_env() -> Dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.endswith("_API_KEY") and k not in _NOT_INHERITED
    }


def _fluid(cwd: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_cli_env(),
    )


def test_validate_plan_and_apply_stop_on_a_repeated_build_id(tmp_path: Path) -> None:
    contract = _contract(_build("load_loans"), _build("load_loans", "SELECT 2"))
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    runs: List[List[str]] = [
        ["validate", "contract.fluid.yaml", "--offline"],
        ["validate", "contract.fluid.yaml", "--offline", "--strict"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--yes"],
    ]
    for argv in runs:
        run = _fluid(tmp_path, *argv)
        output = run.stdout + run.stderr
        assert run.returncode != 0, f"{argv}: {output}"
        assert "builds[1].id" in output and "'load_loans'" in output, f"{argv}: {output}"
        assert "planner_failed" not in output, f"{argv}: {output}"
    assert not (tmp_path / "plan.json").exists()


def test_an_overlay_that_patches_a_build_by_id_is_not_a_repeat(tmp_path: Path) -> None:
    base = _contract(_build("load_loans"), _build("load_members", "SELECT 2"))
    overlay = {"builds": [{"id": "load_members", "description": "members, prod"}]}
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(base), encoding="utf-8")
    (tmp_path / "overlays").mkdir()
    (tmp_path / "overlays" / "prod.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")
    run = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--env", "prod", "--offline")
    assert run.returncode == 0, run.stdout + run.stderr
