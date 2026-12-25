# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Keys that no version of the contract schema knows, although a planner or an emitter read them.

``validate``, ``plan``, ``apply`` and ``generate iac`` refuse a contract with one of them, so such a
reader has nothing to read. The planner of Google Cloud reads none of them any more. A key that a
later schema takes leaves the table together with a reader for it.
"""

from __future__ import annotations

import copy
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.providers.gcp.plan.planner import plan_actions
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = [pytest.mark.unit]

VERSIONS = [f"0.7.{patch}" for patch in range(1, 8)]
LOCATIONS: Dict[Tuple[str, str], Dict[str, Any]] = {
    ("gcp", "bigquery_table"): {"project": "library-prod", "dataset": "lending", "table": "loans"},
    ("snowflake", "snowflake_table"): {"database": "SHELF", "schema": "LENDING", "table": "LOANS"},
    # Every version knows this format. ``location`` is one definition for all formats, so the
    # settings of Redshift Serverless are asked about here too.
    ("aws", "parquet"): {"bucket": "library", "path": "lending/loans/"},
}
GOOGLE, SNOWFLAKE, AWS = LOCATIONS
SQL_BUILD = {"pattern": "embedded-logic", "engine": "sql", "properties": {"sql": "SELECT 1 AS id"}}
GLUE_BUILD = {
    "pattern": "hybrid-reference",
    "engine": "glue",
    "repository": "./jobs",
    "properties": {"model": "loans"},
}
EXPOSE: Tuple[Any, ...] = ("exposes", 0)
LOCATION = (*EXPOSE, "binding", "location")
JOB = ("builds", 0, "properties")

#: ``(where it stands, what it holds, the binding, the build)``
KEYS: List[Tuple[Tuple[Any, ...], Any, Tuple[str, str], Dict[str, Any]]] = [
    (("security",), {"access_control": {"grants": []}}, SNOWFLAKE, SQL_BUILD),
    (("security",), {"row_level_security": []}, SNOWFLAKE, SQL_BUILD),
    (("security",), {"policies": {"row_access": [], "masking": []}}, SNOWFLAKE, SQL_BUILD),
    (("security",), {"policy_applications": {}}, SNOWFLAKE, SQL_BUILD),
    (("views",), [{"name": "LATE", "query": "SELECT 1"}], SNOWFLAKE, SQL_BUILD),
    (("streams",), [{"name": "CHANGES", "source_table": "LOANS"}], SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "procedures"), [], SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "udfs"), [], SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "sql"), "SELECT 1", SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "transformation"), {"engine": "dbt-bigquery"}, GOOGLE, SQL_BUILD),
    ((*EXPOSE, "location"), {"format": "bigquery_table", "properties": {}}, GOOGLE, SQL_BUILD),
    ((*EXPOSE, "schema"), [], GOOGLE, SQL_BUILD),
    ((*EXPOSE, "id"), "loans", GOOGLE, SQL_BUILD),
    ((*EXPOSE, "properties"), {"cluster_by": ["id"]}, SNOWFLAKE, SQL_BUILD),
    ((*EXPOSE, "cluster_by"), ["id"], SNOWFLAKE, SQL_BUILD),
    ((*JOB, "job_name"), "loans-etl", AWS, GLUE_BUILD),
    ((*JOB, "script_location"), "s3://library/etl.py", AWS, GLUE_BUILD),
    ((*JOB, "glue_version"), "4.0", AWS, GLUE_BUILD),
    ((*JOB, "worker_type"), "G.1X", AWS, GLUE_BUILD),
    ((*JOB, "number_of_workers"), 2, AWS, GLUE_BUILD),
    ((*LOCATION, "admin_username"), "desk", AWS, SQL_BUILD),
    ((*LOCATION, "kms_key_id"), "alias/shelf", AWS, SQL_BUILD),
    ((*LOCATION, "base_capacity"), 8, AWS, SQL_BUILD),
    ((*LOCATION, "publicly_accessible"), False, AWS, SQL_BUILD),
    ((*LOCATION, "subnet_ids"), [], AWS, SQL_BUILD),
    ((*LOCATION, "security_group_ids"), [], AWS, SQL_BUILD),
    ((*LOCATION, "private_endpoint_subnets"), [], AWS, SQL_BUILD),
    ((*LOCATION, "private_endpoint_security_group_ids"), [], AWS, SQL_BUILD),
    (("metadata", "product_type"), "SDP", SNOWFLAKE, SQL_BUILD),
]


def _named(row: Any) -> str:
    where, holds = row[0], row[1]
    inside = f".{next(iter(holds))}" if where == ("security",) else ""
    return ".".join(str(step) for step in where) + inside


EACH_KEY = pytest.mark.parametrize("where, holds, bound, build", KEYS, ids=map(_named, KEYS))


def _contract(version: str, bound: Tuple[str, str], build: Dict[str, Any]) -> Dict[str, Any]:
    platform, form = bound
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "builds": [{"id": "load", **copy.deepcopy(build), "outputs": ["loans"]}],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": platform,
                    "format": form,
                    "location": dict(LOCATIONS[bound]),
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


def _with(contract: Dict[str, Any], where: Tuple[Any, ...], holds: Any) -> Dict[str, Any]:
    block: Any = contract
    for step in where[:-1]:
        block = block[step]
    assert where[-1] not in block
    block[where[-1]] = copy.deepcopy(holds)
    return contract


def _errors(contract: Dict[str, Any]) -> List[str]:
    manager = FluidSchemaManager()
    return manager.validate_contract(contract, contract["fluidVersion"], offline_only=True).errors


@pytest.mark.parametrize("version", VERSIONS)
@EACH_KEY
def test_no_version_of_the_schema_takes_it(version, where, holds, bound, build):
    assert _errors(_contract(version, bound, build)) == []
    (error,) = _errors(_with(_contract(version, bound, build), where, holds))
    assert "Additional properties" in error and f"'{where[-1]}'" in error


@pytest.mark.parametrize("mode", [None, "replace-and-build"])
@EACH_KEY
def test_the_planner_of_google_cloud_reads_none_of_them(
    monkeypatch, where, holds, bound, build, mode
):
    monkeypatch.setattr(time, "time", lambda: 1.0)  # it stands in a backup's name

    def plan(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        log = logging.getLogger("test")
        actions = plan_actions(contract, "library-prod", "europe-west1", log, mode=mode)
        # A table's action carries the contract itself.
        return [{k: v for k, v in action.items() if k != "contract"} for action in actions]

    contract = _contract("0.7.7", GOOGLE, build)
    assert plan(_with(copy.deepcopy(contract), where, holds)) == plan(contract)


@pytest.mark.parametrize(
    "command",
    [
        ("validate",),
        ("plan", "--out", "plan.json"),
        ("apply", "--yes", "--dry-run"),
        ("generate", "iac", "--out", "module"),
    ],
    ids=["validate", "plan", "apply", "generate iac"],
)
@EACH_KEY
def test_each_command_refuses_it(
    tmp_path, monkeypatch, capsys, command, where, holds, bound, build
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "library-main")
    contract = _with(_contract("0.7.7", bound, build), where, holds)
    Path("contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    verb = 2 if command[0] == "generate" else 1
    code = main(["--no-color", *command[:verb], "contract.fluid.yaml", *command[verb:]])
    shown = capsys.readouterr()
    assert code != 0
    assert re.search(rf"'{where[-1]}'", " ".join((shown.out + shown.err).split()))
    assert not Path("plan.json").exists() and not Path("module").exists()
