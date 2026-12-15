# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` warns about a reference ``fluid test`` could not resolve, reading the
workspace the same way, and says nothing without one."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import validate as validate_cmd
from fluid_build.schema_manager import ValidationResult

UPSTREAM = "example.branches_v1"


def _expose(expose_id: str, platform: str = "local", path: str = "data/b.parquet"):
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {"platform": platform, "format": "parquet", "location": {"path": path}},
        "contract": {"schema": [{"name": "branch_id", "type": "integer"}]},
    }


#: The products the loans contract lists in consumes[]: the references below are in its scope.
CONSUMED = (UPSTREAM, "other.product_v1")


def _downstream(label: str, consumes: tuple = CONSUMED, platform: str = "local") -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.loans_v1",
        "name": "Loans",
        "consumes": [{"productId": product, "exposeId": "branches"} for product in consumes],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": platform, "format": "parquet", "location": {"path": "l.p"}},
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "integer"},
                        {"name": "branch_id", "type": "integer", "labels": {"references": label}},
                    ],
                    "dq": {
                        "rules": [
                            {
                                "id": "branch_ref",
                                "type": "valid_values",
                                "selector": "branch_id",
                                "severity": "error",
                            }
                        ]
                    },
                },
            }
        ],
    }


@pytest.fixture()
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("FLUID_UPSTREAM_CONTRACTS", "FLUID_DUCKDB_ALLOWED_DIRS"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "branches").mkdir()
    (tmp_path / "loans").mkdir()
    return tmp_path.resolve()


def _upstream(tree: Path, *exposes: Dict[str, Any]) -> None:
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": UPSTREAM,
        "name": "Branches",
        "exposes": list(exposes),
    }
    (tree / "branches" / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), "utf-8")


def _run(tree: Path, label: str, *, workspace: bool = True, **downstream: Any) -> ValidationResult:
    if workspace:
        (tree / "fluid.workspace.yaml").write_text("{}\n", encoding="utf-8")
    path = tree / "loans" / "contract.fluid.yaml"
    contract = _downstream(label, **downstream)
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    result = ValidationResult(is_valid=True, errors=[], warnings=[], notes=[])
    args = argparse.Namespace(contract=str(path), env=None, verbose=False)
    validate_cmd._reference_check(result, contract, args, logging.getLogger("t"))
    return result


TOPIC = {
    "exposeId": "branch_events",
    "kind": "topic",
    "binding": {"platform": "kafka", "format": "avro", "location": {"properties": {"topic": "t"}}},
    "contract": {"schema": [{"name": "branch_id", "type": "integer"}]},
}


def test_a_reference_that_resolves_says_nothing(tree: Path) -> None:
    _upstream(tree, _expose("branches"), TOPIC)
    assert _run(tree, f"{UPSTREAM}.branch_id").warnings == []
    assert _run(tree, f"{UPSTREAM}.branches.branch_id").warnings == []


def test_two_readable_exposes_warn_with_the_fix_and_a_pointer(tree: Path) -> None:
    _upstream(tree, _expose("branches"), _expose("branches_archive", path="data/a.parquet"))
    result = _run(tree, f"{UPSTREAM}.branch_id")
    (warning,) = result.warnings
    assert "would be a guess" in warning and "not executed" in warning
    tagged = result.issue_details[0] if hasattr(result, "issue_details") else None
    assert tagged is None or tagged.get("event") == "contract_reference_unresolved"


def test_no_readable_expose_warns(tree: Path) -> None:
    _upstream(tree, _expose("a", platform="aws", path="s3://b/a/"), _expose("b", path="x.duckdb"))
    (warning,) = _run(tree, f"{UPSTREAM}.branch_id").warnings
    assert "can open none of them" in warning


def test_a_named_expose_that_does_not_exist_warns(tree: Path) -> None:
    _upstream(tree, _expose("branches"))
    (warning,) = _run(tree, f"{UPSTREAM}.shelves.branch_id").warnings
    assert "no expose 'shelves'" in warning


def test_an_upstream_the_workspace_does_not_hold_warns_when_a_workspace_exists(tree: Path) -> None:
    (warning,) = _run(tree, "other.product_v1.branch_id").warnings
    assert "no contract in the workspace declares id" in warning


def test_no_workspace_means_no_warning(tree: Path) -> None:
    assert _run(tree, "other.product_v1.branch_id", workspace=False).warnings == []


def test_a_rule_that_lists_its_values_reads_no_reference(tree: Path) -> None:
    contract = _downstream("other.product_v1.branch_id")
    contract["exposes"][0]["contract"]["dq"]["rules"][0]["validValues"] = [1, 2]
    (tree / "fluid.workspace.yaml").write_text("{}\n", encoding="utf-8")
    path = tree / "loans" / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    result = ValidationResult(is_valid=True, errors=[], warnings=[], notes=[])
    args = argparse.Namespace(contract=str(path), env=None, verbose=False)
    validate_cmd._reference_check(result, contract, args, logging.getLogger("t"))
    assert result.warnings == []


# ── a reference outside the contract's scope, as `fluid test` refuses it ───


@pytest.mark.parametrize(
    ("consumes", "workspace"),
    [((), True), ((), False), (("example",), True)],
    ids=["not-consumed", "not-consumed-alone", "read-as-another-product"],
)
def test_a_product_outside_the_scope_warns(tree: Path, consumes: tuple, workspace: bool) -> None:
    # ``example`` is a product id the head starts with, but the workspace reads the head as
    # the product example.branches_v1, which is not consumed.
    _upstream(tree, _expose("branches"))
    result = _run(tree, f"{UPSTREAM}.branch_id", workspace=workspace, consumes=consumes)
    (warning,) = result.warnings
    assert "reads a product outside this contract's scope" in warning
    assert f"{UPSTREAM} is not this product and consumes[] does not list it" in warning


def test_the_operators_allow_list_widens_the_scope(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLUID_QUALITY_REFERENCE_ALLOWLIST", UPSTREAM)
    _upstream(tree, _expose("branches"))
    assert _run(tree, f"{UPSTREAM}.branch_id", consumes=()).warnings == []


def test_on_databricks_the_whole_head_is_the_product(tree: Path) -> None:
    assert _run(tree, f"{UPSTREAM}.branch_id", platform="databricks").warnings == []
    (warning,) = _run(tree, f"{UPSTREAM}.branches.branch_id", platform="databricks").warnings
    assert f"{UPSTREAM}.branches is not this product" in warning
