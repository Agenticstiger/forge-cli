# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A model-level sentinel is named after its rule, so a dbt project always compiles.

A rule that dbt cannot test as written becomes a ``fluid_*`` test that no macro defines, so
``dbt test`` fails on it. Two such rules of one kind on a model used to give the same test name
twice, and dbt refused the whole project ("dbt found two data_tests with the name ..."): no
test of it ran. Each sentinel now ends in its rule's id.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.exporters.dbt_tests import render_dbt_tests

pytestmark = pytest.mark.unit

SCHEMA = [
    {"name": "zone", "type": "string"},
    {"name": "read_at", "type": "timestamp"},
    {"name": "water_liters", "type": "double"},
]

#: Two bound rules of each kind that cannot run (an accuracy rule over a text column, an anomaly
#: rule over a column list), and a completeness rule that runs on a built-in dbt test.
RULES: List[Dict[str, Any]] = [
    {"id": "zone_bound", "type": "accuracy", "selector": "zone", "threshold": 1},
    {"id": "zone_floor", "type": "accuracy", "selector": "zone", "threshold": 0},
    {"id": "never_falls", "type": "anomaly_detection", "selector": "zone,water_liters"},
    {"id": "never_jumps", "type": "anomaly_detection", "selector": "read_at,water_liters"},
    {"id": "water_present", "type": "completeness", "selector": "water_liters"},
]
SENTINELS = [
    "fluid_accuracy_columns_zone_bound",
    "fluid_accuracy_columns_zone_floor",
    "fluid_anomaly_detection_columns_never_falls",
    "fluid_anomaly_detection_columns_never_jumps",
]


def _rules() -> List[Dict[str, Any]]:
    return [{**rule, "operator": ">=", "severity": "error"} for rule in RULES]


def _model_tests(rules: List[Dict[str, Any]], schema: Optional[list] = None) -> List[Any]:
    return tm.partition_rules(rules, schema_cols=SCHEMA if schema is None else schema)[1]


def test_each_rule_that_cannot_run_is_its_own_sentinel_named_after_it():
    assert _model_tests(_rules()) == SENTINELS


@pytest.mark.parametrize(
    "rule,sentinel",
    [
        ({"type": "uniqueness", "selector": "zone,zone"}, "fluid_uniqueness_key"),
        ({"type": "completeness", "selector": "*"}, "fluid_completeness_table_level"),
        ({"type": "anomaly_detection", "selector": "*"}, "fluid_anomaly_detection"),
        ({"type": "drift_detection"}, "fluid_drift_detection"),
        ({"type": "custom_sql"}, "fluid_unmapped_custom_sql"),
        ({"type": "freshness", "selector": "*"}, "fluid_freshness_check"),
        ({"type": "accuracy", "selector": "zone,"}, "fluid_accuracy_columns"),
    ],
    ids=["uniqueness-key", "table-level", "no-threshold", "drift", "unmapped", "freshness", "list"],
)
def test_two_rules_of_any_kind_give_two_names(rule: Dict[str, Any], sentinel: str):
    # No temporal column, so a table-wide freshness rule has nothing to measure.
    schema = [{"name": "zone", "type": "string"}]
    pair = [{**rule, "id": "first"}, {**rule, "id": "second"}]

    assert _model_tests(pair, schema) == [f"{sentinel}_first", f"{sentinel}_second"]


def test_ids_that_would_give_one_name_are_numbered():
    ids = ["a-b", "a_b", "A.B", "dup", "dup", None, None, "", "{{ x }}"]
    rules = [{"id": i, "type": "accuracy", "selector": "zone"} for i in ids]

    names = _model_tests(rules)

    assert len({name.lower() for name in names}) == len(ids), names
    assert all(re.fullmatch(r"fluid_accuracy_columns_[A-Za-z0-9_]+", n) for n in names), names
    assert names[:5] == [
        "fluid_accuracy_columns_a_b",
        "fluid_accuracy_columns_a_b_2",
        "fluid_accuracy_columns_A_B_3",
        "fluid_accuracy_columns_dup",
        "fluid_accuracy_columns_dup_2",
    ]
    assert names[5:8] == [
        "fluid_accuracy_columns_rule",
        "fluid_accuracy_columns_rule_2",
        "fluid_accuracy_columns_rule_3",
    ]


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.garden_readings_v1",
        "name": "Garden readings",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "greenhouse-team"}},
        "exposes": [
            {
                "exposeId": "readings",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/out/readings.parquet"},
                },
                "contract": {"schema": SCHEMA, "dq": {"rules": _rules()}},
            }
        ],
    }


def test_the_exported_model_has_each_sentinel_once():
    (model,) = yaml.safe_load(render_dbt_tests(_contract(), tests_key="data_tests"))["models"]

    assert model["data_tests"] == SENTINELS


# ── real dbt: the project compiles, and every sentinel fails ─────────────────────────────


def _dbt() -> str:
    beside = Path(sys.executable).parent / "dbt"
    binary = str(beside) if beside.exists() else shutil.which("dbt")
    if binary is None:
        if os.environ.get("FLUID_REQUIRE_DBT") == "1":
            pytest.fail("FLUID_REQUIRE_DBT=1 and no dbt binary was found")
        pytest.skip("dbt not installed")
    pytest.importorskip("dbt.adapters.duckdb")
    return binary


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A dbt project whose schema.yml ``fluid generate dbt-tests`` writes."""
    from fluid_build.cli.generate_dbt_tests import run

    root = tmp_path_factory.mktemp("sentinels")
    (root / "models").mkdir()
    (root / "dbt_project.yml").write_text(
        'name: garden\nversion: "1.0"\nprofile: garden\nconfig-version: 2\n'
    )
    (root / "profiles.yml").write_text(
        "garden:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: {root / 'g.duckdb'}\n"
    )
    (root / "models" / "readings.sql").write_text(
        "select * from (values ('herb', timestamp '2026-06-01', 3.0)) "
        "as t(zone, read_at, water_liters)"
    )
    contract = root / "contract.fluid.yaml"
    contract.write_text(yaml.safe_dump(_contract()), encoding="utf-8")
    args = SimpleNamespace(
        contract=str(contract),
        out=str(root / "models" / "schema.yml"),
        env=None,
        dbt_tests_key="data_tests",
    )
    assert run(args, logging.getLogger("test")) == 0
    return root


def _run_dbt(root: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    env = {**os.environ, "DBT_PROFILES_DIR": str(root), "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"}
    return subprocess.run(
        [_dbt(), *argv, "--no-use-colors", "--project-dir", str(root)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )


def test_dbt_parses_the_project(project: Path):
    done = _run_dbt(project, "parse")

    assert done.returncode == 0, done.stdout + done.stderr


def test_dbt_runs_the_tests_and_each_sentinel_fails(project: Path):
    done = _run_dbt(project, "build")

    results = json.loads((project / "target" / "run_results.json").read_text())["results"]
    status = {r["unique_id"].split(".")[2]: r["status"] for r in results}
    for sentinel in SENTINELS:
        (name,) = [n for n in status if n.startswith(f"{sentinel}_readings")]
        assert status[name] == "error", (name, status, done.stdout)
    # The rule that can run ran, and passed.
    passed = [n for n, s in status.items() if s == "pass"]
    assert any(n.startswith("not_null_readings_water_liters") for n in passed), (
        status,
        done.stdout,
    )
