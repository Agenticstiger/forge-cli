# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Keys that no version of the contract schema knows, although a planner or an emitter read them.

``validate``, ``plan``, ``apply`` and ``generate iac`` refuse a contract with one of them, so such a
reader has nothing to read. The planners of Google Cloud, AWS and Snowflake and the modules of AWS
and Snowflake read none of them any more. A key that a later schema takes leaves the table together with a reader for it.
"""

from __future__ import annotations

import copy
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.forge.core.plan_digest import compute_content_digest, compute_plan_digest
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers.aws import CONTRACT_RECORD_PARAMETER
from fluid_build.providers.aws.plan.planner import plan_actions as plan_for_aws
from fluid_build.providers.gcp.plan.planner import plan_actions
from fluid_build.providers.snowflake.plan.planner import plan_actions as plan_for_snowflake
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
JOB_ROLE = "arn:aws:iam::123456789012:role/Desk"
EXPOSE: Tuple[Any, ...] = ("exposes", 0)
LOCATION = (*EXPOSE, "binding", "location")
JOB = ("builds", 0, "properties")

GRANT = {
    "role": "DESK",
    "privilege": "SELECT",
    "object_type": "TABLE",
    "object_name": "SHELF.LENDING.LOANS",
}
ROWS = {"table": "LOANS", "role": "DESK", "condition": "TRUE", "apply_on": "ID"}
POLICIES = {
    "row_access": [{"name": "OPEN_ROWS", "condition": "TRUE"}],
    "masking": [{"name": "HIDDEN", "body": "NULL"}],
}
APPLIED = {
    "row_access": [{"table": "LOANS", "policy": "OPEN_ROWS", "on": ["ID"]}],
    "masking": [{"table": "LOANS", "column": "ID", "policy": "HIDDEN"}],
}
ROUTINE = {"name": "COUNT_LOANS", "body": "SELECT 1"}

#: ``(where it stands, what it holds, the binding, the build)``
KEYS: List[Tuple[Tuple[Any, ...], Any, Tuple[str, str], Dict[str, Any]]] = [
    (("security",), {"access_control": {"grants": [GRANT]}}, SNOWFLAKE, SQL_BUILD),
    (("security",), {"row_level_security": [ROWS]}, SNOWFLAKE, SQL_BUILD),
    (("security",), {"policies": POLICIES}, SNOWFLAKE, SQL_BUILD),
    (("security",), {"policy_applications": APPLIED}, SNOWFLAKE, SQL_BUILD),
    (("views",), [{"name": "LATE", "query": "SELECT 1"}], SNOWFLAKE, SQL_BUILD),
    (("streams",), [{"name": "CHANGES", "source_table": "LOANS"}], SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "procedures"), [ROUTINE], SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "udfs"), [ROUTINE], SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "sql"), "SELECT 1", SNOWFLAKE, SQL_BUILD),
    (("builds", 0, "transformation"), {"engine": "dbt-bigquery"}, GOOGLE, SQL_BUILD),
    ((*EXPOSE, "location"), {"format": "bigquery_table", "properties": {}}, GOOGLE, SQL_BUILD),
    ((*EXPOSE, "schema"), [], GOOGLE, SQL_BUILD),
    ((*EXPOSE, "id"), "loans", GOOGLE, SQL_BUILD),
    ((*EXPOSE, "properties"), {"cluster_by": ["id"]}, SNOWFLAKE, SQL_BUILD),
    (
        ("binding",),
        {"platform": "snowflake", "location": {"schema": "ATTIC"}},
        SNOWFLAKE,
        SQL_BUILD,
    ),
    ((*EXPOSE, "cluster_by"), ["id"], SNOWFLAKE, SQL_BUILD),
    ((*EXPOSE, "contract", "cluster_by"), ["id"], SNOWFLAKE, SQL_BUILD),
    ((*LOCATION, "properties"), {"cluster_by": ["id"]}, SNOWFLAKE, SQL_BUILD),
    ((*JOB, "job_name"), "loans-etl", AWS, GLUE_BUILD),
    ((*JOB, "role"), JOB_ROLE, AWS, GLUE_BUILD),
    ((*JOB, "script_location"), "s3://library/etl.py", AWS, GLUE_BUILD),
    ((*JOB, "glue_version"), "4.0", AWS, GLUE_BUILD),
    ((*JOB, "worker_type"), "G.1X", AWS, GLUE_BUILD),
    ((*JOB, "number_of_workers"), 2, AWS, GLUE_BUILD),
    ((*LOCATION, "admin_username"), "desk", AWS, SQL_BUILD),
    ((*LOCATION, "kms_key_id"), "alias/shelf", AWS, SQL_BUILD),
    ((*LOCATION, "base_capacity"), 8, AWS, SQL_BUILD),
    ((*LOCATION, "publicly_accessible"), False, AWS, SQL_BUILD),
    ((*LOCATION, "subnet_ids"), ["subnet-1"], AWS, SQL_BUILD),
    ((*LOCATION, "security_group_ids"), ["sg-1"], AWS, SQL_BUILD),
    ((*LOCATION, "private_endpoint_subnets"), ["subnet-1"], AWS, SQL_BUILD),
    ((*LOCATION, "private_endpoint_security_group_ids"), ["sg-1"], AWS, SQL_BUILD),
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


def _made_for_aws(contract: Dict[str, Any]) -> Tuple[Any, Any]:
    """The plan and the module, without the copy of the contract that a Glue table keeps."""
    actions = plan_for_aws(contract, "123456789012", "eu-west-1", logging.getLogger("test"))
    module = get_iac_plugin("aws").emit(contract, actions)
    for table in module.get("aws_glue_catalog_table", {}).values():
        table["parameters"].pop(CONTRACT_RECORD_PARAMETER)
    return actions, module


@pytest.mark.parametrize(
    "form, location",
    [
        ("iceberg", {"database": "lending", "table": "loans", "bucket": "library"}),
        ("redshift_serverless", {"namespace": "desk", "workgroup": "desk", "database": "lending"}),
    ],
)
def test_neither_the_planner_nor_the_module_of_aws_reads_one(form, location):
    contract = _contract("0.7.7", AWS, GLUE_BUILD)
    contract["exposes"][0]["binding"].update(format=form, location=location)
    assert _errors(contract) == []
    actions, module = _made_for_aws(contract)
    assert module
    # All of them at once: some were read only beside another one.
    for where, holds, _bound, _build in KEYS:
        if where != ("security",):
            _with(contract, where, holds)
    assert _made_for_aws(contract) == (actions, module)


def test_a_glue_job_comes_from_a_task_not_from_the_build(tmp_path, monkeypatch, caplog):
    contract = _contract("0.7.7", AWS, GLUE_BUILD)
    job = {"name": "loans-etl", "role": JOB_ROLE, "script_location": "s3://library/etl.py"}
    in_the_build = copy.deepcopy(contract)
    in_the_build["builds"][0]["properties"].update(job)
    with caplog.at_level(logging.WARNING, logger="test"):
        actions, module = _made_for_aws(in_the_build)
    assert "aws_glue_job" not in module
    assert "glue.ensure_job" not in {action["op"] for action in actions}
    assert "orchestration.tasks" in caplog.text and "aws.glue.ensure_job" in caplog.text

    task = {"taskId": "etl", "type": "provider_action", "action": "aws.glue.ensure_job"}
    contract["orchestration"] = {"engine": "airflow", "tasks": [{**task, "params": job}]}
    monkeypatch.chdir(tmp_path)
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    assert main(["generate", "iac", "contract.fluid.yaml", "--out", "module"]) == 0
    written = json.loads(Path("module/main.tf.json").read_text(encoding="utf-8"))
    (made,) = written["resource"]["aws_glue_job"].values()
    assert (made["name"], made["role_arn"]) == ("loans-etl", JOB_ROLE)
    assert made["command"]["script_location"] == "s3://library/etl.py"


@pytest.mark.parametrize("mode", [None, "replace-and-build"])
def test_neither_the_planner_nor_the_module_of_snowflake_reads_one(monkeypatch, mode):
    monkeypatch.setattr(time, "time", lambda: 1.0)  # it stands in a backup's name

    def planned(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        place = ("library-main", "DESK_WH", "SHELF", "LENDING")
        actions = plan_for_snowflake(contract, *place, logging.getLogger("test"), mode=mode)
        # A table's action carries the contract itself, and so does a table's comment.
        return [{k: v for k, v in action.items() if k != "contract"} for action in actions]

    def emitted(contract: Dict[str, Any], actions: List[Dict[str, Any]]) -> Dict[str, Any]:
        module = get_iac_plugin("snowflake").emit(contract, actions)
        for table in module["snowflake_table"].values():
            table["comment"] = table["comment"].split("FLUID contract:")[0]
        return module

    def with_all(*, location: bool) -> Dict[str, Any]:
        contract = _contract("0.7.7", SNOWFLAKE, SQL_BUILD)
        security: Dict[str, Any] = {}
        for where, holds, _bound, _build in KEYS:
            if where == ("security",):
                security.update(holds)
            elif location or where[:-1] != LOCATION:
                _with(contract, where, holds)
        # Where the planner looked for these: a root build, before it becomes one of the builds.
        build = {"procedures": [ROUTINE], "udfs": [ROUTINE], "sql": ["SELECT 1"]}
        return {**contract, "security": security, "build": build}

    contract = _contract("0.7.7", SNOWFLAKE, SQL_BUILD)
    actions = planned(contract)
    assert actions and planned(with_all(location=True)) == actions
    assert emitted(with_all(location=False), actions) == emitted(contract, actions)
    # The module names what it does not know in a location, and refuses it.
    with pytest.raises(UnsupportedBindingError, match=r"binding\.location\.base_capacity"):
        emitted(with_all(location=True), actions)


def _refused(capsys: Any, key: str, *command: str) -> None:
    code = main(["--no-color", *command])
    shown = capsys.readouterr()
    said = " ".join((shown.out + shown.err).split())
    assert code != 0, said
    assert f"'{key}'" in said, said


def _written(contract: Dict[str, Any]) -> str:
    text = yaml.safe_dump(contract, sort_keys=False)
    Path("contract.fluid.yaml").write_text(text, encoding="utf-8")
    return "contract.fluid.yaml"


@pytest.fixture
def _here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "library-main")
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")


@pytest.mark.usefixtures("_here")
@pytest.mark.parametrize("packed", [False, True], ids=["contract", "bundle"])
@pytest.mark.parametrize(
    "command, options",
    [
        (("validate",), ()),
        (("plan",), ("--out", "plan.json")),
        (("apply",), ("--yes", "--dry-run")),
        (("generate", "iac"), ("--out", "module")),
    ],
    ids=["validate", "plan", "apply", "generate iac"],
)
@EACH_KEY
def test_each_command_refuses_it(capsys, command, options, packed, where, holds, bound, build):
    source = _written(_with(_contract("0.7.7", bound, build), where, holds))
    if packed:
        assert main(["bundle", source, "--out", "loans.tgz"]) == 0  # it packs what it is given
        source = "loans.tgz"
        capsys.readouterr()
    _refused(capsys, where[-1], *command, source, *options)
    assert not Path("plan.json").exists() and not Path("module").exists()


@pytest.mark.usefixtures("_here")
@EACH_KEY
def test_apply_refuses_it_in_a_saved_plan(capsys, where, holds, bound, build):
    """In the contract that the plan holds, with digests that are right."""
    source = _written(_contract("0.7.7", bound, build))
    assert main(["plan", source, "--out", "plan.json"]) == 0
    saved = json.loads(Path("plan.json").read_text(encoding="utf-8"))
    _with(saved["contract"], where, holds)
    saved["contentDigest"] = compute_content_digest(saved)
    saved["planDigest"] = compute_plan_digest(saved)
    Path("plan.json").write_text(json.dumps(saved), encoding="utf-8")
    capsys.readouterr()
    _refused(capsys, where[-1], "apply", "plan.json", "--yes", "--dry-run")
