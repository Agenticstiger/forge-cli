# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An expose id is used once: a repeated ``exposes[].exposeId`` is an error at default validate.

Two exposes sharing an id passed ``fluid validate``, even under ``--strict``. Plan then
stopped on a message that never names the id (``planner_failed: 'provision_loans'``), and
apply on a build that "declares no outputs": the id names an expose's plan action and its
output, so the second expose collapsed into the first. The rule is the one the build ids
follow, in the same whole-contract validation that validate, plan and apply all run; both
spellings the schema admits (``exposeId`` and its ``id`` alias) are the one id.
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


def _expose(expose_id: Any, path: str = "runtime/out/loans.parquet", *, key: str = "exposeId"):
    expose: Dict[str, Any] = {
        "kind": "table",
        "binding": {"platform": "local", "format": "parquet", "location": {"path": path}},
        "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
    }
    if expose_id is not None:
        expose[key] = expose_id
    return expose


def _contract(*exposes: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.library_loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation-team"}},
        "builds": [
            {
                "id": "load_loans",
                "pattern": "embedded-logic",
                "engine": "sql",
                "outputs": ["loans"],
                "properties": {"sql": "SELECT 1 AS loan_id"},
            }
        ],
        "exposes": copy.deepcopy(list(exposes)),
    }


def _validate(contract: Dict[str, Any]) -> Any:
    return FluidSchemaManager().validate_contract(contract, offline_only=True)


def _repeats(result: Any) -> List[str]:
    return [m for m, (event, _p, _f) in result.issue_meta.items() if event.endswith("expose_id")]


def test_a_repeated_expose_id_is_an_error_naming_both_entries() -> None:
    result = _validate(_contract(_expose("loans"), _expose("loans", "runtime/out/more.parquet")))
    assert result.is_valid is False
    (message,) = _repeats(result)
    assert message.startswith("exposes[1].exposeId:")
    assert "'loans'" in message and "exposes[0]" in message and "own id" in message
    event, pointer, _fix = result.issue_meta[message]
    assert (event, pointer) == ("contract_duplicate_expose_id", "/exposes/1/exposeId")


def test_the_id_alias_and_exposeid_are_one_id() -> None:
    both = _contract(_expose("loans"), _expose("loans", "runtime/out/b.parquet", key="id"))
    (message,) = _repeats(_validate(both))
    assert message.startswith("exposes[1].id:")
    assert _validate(both).issue_meta[message][1] == "/exposes/1/id"

    aliases = _contract(
        _expose("loans", key="id"), _expose("loans", "runtime/out/b.parquet", key="id")
    )
    assert len(_repeats(_validate(aliases))) == 1


def test_every_later_use_is_reported_against_the_first() -> None:
    contract = _contract(
        _expose("a", "x/a.parquet"),
        _expose("b", "x/b.parquet"),
        _expose("a", "x/c.parquet"),
        _expose("a", "x/d.parquet"),
    )
    result = _validate(contract)
    pointers = [result.issue_meta[m][1] for m in _repeats(result)]
    assert pointers == ["/exposes/2/exposeId", "/exposes/3/exposeId"]


def test_distinct_ids_and_ids_that_differ_in_case_pass() -> None:
    assert _validate(_contract(_expose("loans"), _expose("members", "x/m.parquet"))).is_valid
    assert _validate(_contract(_expose("Loans"), _expose("loans", "x/l.parquet"))).is_valid


@pytest.mark.parametrize("missing", [None, "", 7, ["a"]], ids=["absent", "empty", "int", "list"])
def test_exposes_without_a_usable_id_are_left_to_the_schema(missing: Any) -> None:
    result = _validate(_contract(_expose(missing), _expose(missing, "x/b.parquet")))
    assert _repeats(result) == []


def test_it_runs_beside_other_errors_and_never_crashes_on_odd_shapes() -> None:
    contract = _contract(_expose("loans"), _expose("loans", "x/b.parquet"))
    del contract["name"]
    result = _validate(contract)
    assert len(_repeats(result)) == 1 and any("name" in m for m in result.errors)
    contract["exposes"] = "not a list"
    _validate(contract)
    contract["exposes"] = ["x", None, 3]
    _validate(contract)


# ── the real CLI ────────────────────────────────────────────────────────────

_NOT_INHERITED = ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION")


def _fluid(cwd: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.endswith("_API_KEY") and k not in _NOT_INHERITED
    }
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
    )


def test_validate_plan_and_apply_stop_on_a_repeated_expose_id(tmp_path: Path) -> None:
    contract = _contract(_expose("loans"), _expose("loans", "runtime/out/more.parquet"))
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    runs = [
        ["validate", "contract.fluid.yaml", "--offline"],
        ["validate", "contract.fluid.yaml", "--offline", "--strict"],
        ["plan", "contract.fluid.yaml", "--out", "plan.json"],
        ["apply", "contract.fluid.yaml", "--yes"],
    ]
    for argv in runs:
        run = _fluid(tmp_path, *argv)
        output = run.stdout + run.stderr
        assert run.returncode != 0, f"{argv}: {output}"
        assert "exposes[1].exposeId" in output and "'loans'" in output, f"{argv}: {output}"
        assert "planner_failed" not in output and "declares no outputs" not in output, output
    assert not (tmp_path / "plan.json").exists()
    assert not list((tmp_path / "runtime").glob("out/*.parquet"))  # nothing was written


def test_an_overlay_that_patches_an_expose_by_id_is_not_a_repeat(tmp_path: Path) -> None:
    base = _contract(_expose("loans"), _expose("members", "runtime/out/m.parquet"))
    overlay = {"exposes": [{"exposeId": "members", "description": "members, prod"}]}
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(base), encoding="utf-8")
    (tmp_path / "overlays").mkdir()
    (tmp_path / "overlays" / "prod.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")
    run = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--env", "prod", "--offline")
    assert run.returncode == 0, run.stdout + run.stderr
