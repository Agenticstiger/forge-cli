# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A state that holds two contracts, taken apart with the commands the stop prints.

Real ``tofu`` against moto. Two contracts whose ids fold to one location are applied apart, one
with a Spark build (an IAM role and its policy), both with a Lake Formation grant, and their
states merged into one, as an apply that failed half way leaves it. Each contract's own run is
then stopped, the printed command is run as it is, and afterwards each plans exactly what it
planned before the merge: nothing in the cloud is deleted, created or taken over again.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import runner
from fluid_build.iac.credentials import build_tofu_env
from fluid_build.streaming.policy import HOST_ALLOWLIST_ENV

from .test_iac_aws_apply_engine_moto import (  # noqa: F401 - moto_endpoint is a fixture
    _REGION,
    _SKIP,
    _SKIP_REASON,
    _apply_args,
    _boto,
    _write_plan,
    moto_endpoint,
)
from .test_iac_aws_spark_destroys_moto import CONTRACT as SPARK

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.aws,
    pytest.mark.skipif(_SKIP, reason=_SKIP_REASON),
]

_LOG = logging.getLogger("test.iac.state_separate")
_LOANS, _TWIN = "library-loans", "library_loans"
_STATE_BUCKET = "library-state"
_ANALYST = "arn:aws:iam::123456789012:role/analyst"


def _contract(cid: str, table: str, *, spark: bool) -> Dict[str, Any]:
    contract = copy.deepcopy(SPARK)
    contract.update(id=cid, name=cid)
    expose = contract["exposes"][0]
    location = expose["binding"]["location"]
    location.update(database=table, table=table, bucket=f"{table}-lake", path=f"iceberg/{table}/")
    grant = {"principal": _ANALYST, "permissions": ["SELECT", "DESCRIBE"]}
    expose["binding"]["governance"] = {"lakeFormation": {"grants": [grant]}}
    if not spark:
        contract["builds"] = []
        contract["packaging"] = {"mode": "isolated"}
    return contract


class _Cloud:
    def __init__(self, root: Path, endpoint: str, remote: bool) -> None:
        self.root, self.endpoint, self.remote = root, endpoint, remote

    def workdir(self, project: str) -> Path:
        return self.root / project / ".fluid" / "iac" / "aws" / _TWIN

    def apply(self, project: str, contract: Dict[str, Any], at: Optional[str] = None) -> int:
        """One ``fluid apply`` in ``project``, its module aimed at moto by an override file."""
        workdir = self.workdir(project)
        workdir.mkdir(parents=True, exist_ok=True)
        services = "s3 glue sts iam logs kms emrserverless lakeformation".split()
        provider = {
            "region": _REGION,
            "access_key": "testing",
            "secret_key": "testing",  # pragma: allowlist secret - moto only
            "skip_credentials_validation": True,
            "skip_metadata_api_check": True,
            "skip_requesting_account_id": True,
            "s3_use_path_style": True,
            "endpoints": dict.fromkeys(services, self.endpoint),
        }
        override: Dict[str, Any] = {"provider": {"aws": provider}}
        if contract["builds"]:
            # moto knows the engine only as "SPARK"; AWS takes the "spark" forge emits.
            app = {f"{_TWIN}_spark": {"type": "SPARK"}}
            override["resource"] = {"aws_emrserverless_application": app}
        (workdir / "provider_override.tf.json").write_text(json.dumps(override), encoding="utf-8")
        plan = _write_plan(self.root / f"{contract['id']}.json", contract)
        args = _apply_args(plan, self.root / project, state_backend=at)
        return engine.apply_via_opentofu(args, _LOG)

    def state(self, project: str) -> Dict[str, Any]:
        text = (self.workdir(project) / "terraform.tfstate").read_text(encoding="utf-8")
        return json.loads(text)

    def planned(self, project: str) -> Dict[str, List[str]]:
        """What the last apply in ``project`` planned to change, from the plan it left."""
        workdir = self.workdir(project)
        env = build_tofu_env()
        done = runner.tofu_show_plan(str(workdir), plan_file="tfplan", env=env)
        assert done is not None
        changes = {c["address"]: c["change"]["actions"] for c in done["resource_changes"]}
        return {
            a: actions for a, actions in changes.items() if actions not in (["no-op"], ["read"])
        }

    def run(self, command: str, project: str, *, ok: bool = True) -> None:
        done = subprocess.run(
            ["sh", "-c", command],
            env={**os.environ, "NEW": str(self.root / project)},
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert (done.returncode == 0) is ok, f"{command}\n{done.stdout}\n{done.stderr}"


@pytest.fixture
def cloud(moto_endpoint, tmp_path, monkeypatch, request):  # noqa: F811
    import moto.emrserverless.models as emr_models

    monkeypatch.setattr(emr_models, "APPLICATION_STATUS", "CREATED", raising=False)
    for name in ("FLUID_STATE_BACKEND", "AWS_PROFILE", "TF_WORKSPACE", "FLUID_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(HOST_ALLOWLIST_ENV, "example.internal")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")  # pragma: allowlist secret
    monkeypatch.setenv("AWS_DEFAULT_REGION", _REGION)
    monkeypatch.setenv("AWS_REGION", _REGION)
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    # The two calls the printed command makes of the AWS CLI. They run under the interpreter of
    # this test: another ``python`` on PATH need not have boto3.
    calls = tmp_path / "aws_calls.py"
    calls.write_text(
        "import os, sys, boto3\n"
        "s3 = boto3.client('s3', endpoint_url=os.environ['AWS_ENDPOINT_URL'])\n"
        "if sys.argv[1:3] == ['s3', 'cp']:\n"
        "    s3.download_file(*sys.argv[3][len('s3://'):].split('/', 1), sys.argv[4])\n"
        "else:\n"
        "    assert sys.argv[1:3] == ['s3api', 'put-object'], sys.argv\n"
        "    given = dict(zip(sys.argv[3::2], sys.argv[4::2]))\n"
        "    s3.put_object(Bucket=given['--bucket'], Key=given['--key'],\n"
        "                  Body=open(given['--body'], 'rb'), IfNoneMatch=given['--if-none-match'])\n",
        encoding="utf-8",
    )
    aws = tmp_path / "bin" / "aws"
    aws.parent.mkdir()
    run = f"exec {shlex.quote(sys.executable)} {shlex.quote(str(calls))}"
    aws.write_text(f'#!/bin/sh\n{run} "$@"\n', encoding="utf-8")
    aws.chmod(0o755)
    monkeypatch.setenv("PATH", f"{aws.parent}{os.pathsep}{os.environ['PATH']}")
    return _Cloud(tmp_path, moto_endpoint, request.param)


def _command(refused: CLIError) -> str:
    found = re.search(r"(?:then run|First run): (.+?)  Then ", refused.suggestions[0])
    assert found, refused.suggestions[0]
    return found.group(1)


def _unnamed(state: Dict[str, Any]) -> List[str]:
    kinds = ("aws_iam_role_policy", "aws_lakeformation_permissions")
    return [r["type"] for r in state["resources"] if r["type"] in kinds]


@pytest.mark.parametrize("cloud", [False, True], ids=["local", "remote"], indirect=True)
def test_the_printed_commands_take_the_two_apart(cloud: _Cloud) -> None:
    loans = _contract(_LOANS, "loans", spark=True)
    twin = _contract(_TWIN, "shelves", spark=False)
    # moto does not give back every attribute, so a plan can repeat an in-place change: what
    # counts is that taking the two apart adds none to what each plans on its own.
    alone = {}
    for project, contract in (("one", loans), ("two", twin)):
        for _ in range(3):
            assert cloud.apply(project, contract) == 0
        alone[contract["id"]] = cloud.planned(project)
        assert all(actions == ["update"] for actions in alone[contract["id"]].values())
    mixed = cloud.state("one")
    print("planned alone:", alone)
    assert set(_unnamed(mixed)) == {"aws_iam_role_policy", "aws_lakeformation_permissions"}
    mixed["resources"] += [r for r in cloud.state("two")["resources"] if r["mode"] == "managed"]
    at = None
    if cloud.remote:
        at = f"s3://{_STATE_BUCKET}"
        s3 = _boto("s3", cloud.endpoint)
        s3.create_bucket(Bucket=_STATE_BUCKET)
        key = f"fluid/{_TWIN}/aws/terraform.tfstate"
        s3.put_object(Bucket=_STATE_BUCKET, Key=key, Body=json.dumps(mixed).encode())
    else:
        cloud.workdir("both").mkdir(parents=True)
        shared = cloud.workdir("both") / "terraform.tfstate"
        shared.write_text(json.dumps(mixed), encoding="utf-8")

    for contract, project in ((twin, "three"), (loans, "four")):
        with pytest.raises(CLIError) as caught:
            cloud.apply("both", contract, at)
        assert caught.value.event == "state_removes_another_contract"
        assert "name no contract, in a state that holds two" in caught.value.context["error"]
        cloud.run(_command(caught.value), project)
        own = None
        if cloud.remote:
            own = re.search(r"--state-backend (\S+?)\.$", caught.value.suggestions[0]).group(1)
        for _ in range(2):
            assert cloud.apply(project, contract, own) == 0
            assert cloud.planned(project) == alone[contract["id"]]
        # Run again, it does not put the old state over the one just applied.
        cloud.run(_command(caught.value), project, ok=False)
        assert cloud.apply(project, contract, own) == 0
        assert cloud.planned(project) == alone[contract["id"]]

    iam, glue = _boto("iam", cloud.endpoint), _boto("glue", cloud.endpoint)
    (role,) = [r["RoleName"] for r in iam.list_roles()["Roles"] if "ingest" in r["RoleName"]]
    assert iam.list_role_policies(RoleName=role)["PolicyNames"]
    assert {d["Name"] for d in glue.get_databases()["DatabaseList"]} == {"loans", "shelves"}
    grants = _boto("lakeformation", cloud.endpoint).list_permissions()
    held = [g for g in grants["PrincipalResourcePermissions"] if _ANALYST in str(g["Principal"])]
    assert len(held) >= 2
