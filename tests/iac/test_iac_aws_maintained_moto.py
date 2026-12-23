# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table forge only maintains, with the real ``tofu`` against moto.

* A state written by the module that managed the table's bucket, database and table is
  upgraded: the plan destroys none of them, the state forgets them and the bucket's
  settings, the bucket keeps its object, and the next plan is empty.
* A table its team made is used with no ``--adopt-tables``.
* A table or bucket that does not exist stops ``fluid apply``, its dry run and
  ``fluid plan --tofu`` with forge's own words.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD, inject_digests
from fluid_build.iac import runner
from fluid_build.iac.naming import safe_ident
from fluid_build.iac.providers import aws_identity, aws_maintained
from tests.iac.test_iac_aws_table_adoption_moto import (  # noqa: F401 - fixtures
    _LOG,
    _REGION,
    _SKIP,
    _SKIP_REASON,
    _account,
    _apply_args,
    _boto,
    _saved_plan,
    _state_addresses,
    _summary,
    _write_plan,
    moto_endpoint,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.aws,
    pytest.mark.skipif(_SKIP, reason=_SKIP_REASON),
]

ACCOUNT = "123456789012"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/garden-maint"
ANALYST = f"arn:aws:iam::{ACCOUNT}:role/analyst"
APP = "app0000000001"
CID = "garden.beds"
BUCKET = "garden-beds-lake"
DATABASE = "garden"
TABLE = "beds"


@pytest.fixture(autouse=True)
def _operator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(aws_identity.EXECUTION_ROLE_ALLOWLIST_ENV, ROLE)
    monkeypatch.setenv(aws_identity.TARGET_ALLOWLIST_ENV, f"emr-serverless:{APP}")


def _contract(*, governed: bool = True, **extra: Any) -> Dict[str, Any]:
    runtime = {"runtime": "emr-serverless", "applicationId": APP, "executionRoleArn": ROLE}
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": CID,
        "name": "Garden beds",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": TABLE,
                "kind": "table",
                "lifecycle": {"retention": "P30D", "expire": True},
                "iceberg": {
                    "maintenance": {
                        "schedule": "0 3 * * *",
                        "runtime": runtime,
                        "compaction": {},
                    }
                },
                "binding": {
                    "platform": "aws",
                    "format": "iceberg",
                    "location": {
                        "database": DATABASE,
                        "table": TABLE,
                        "bucket": BUCKET,
                        "path": "beds/",
                    },
                    "encryption": {"kms": "product"},
                    "governance": {
                        "lakeFormation": {
                            "grants": [{"principal": ANALYST, "permissions": ["SELECT"]}]
                        }
                    },
                },
                "contract": {"schema": [{"name": "id", "type": "bigint", "required": True}]},
            }
        ],
        **extra,
    }
    if not governed:
        del contract["exposes"][0]["binding"]["governance"]
    return contract


def _sidecar(workspace: Path, endpoint: str) -> Path:
    workdir = workspace / ".fluid" / "iac" / "aws" / safe_ident(CID)
    workdir.mkdir(parents=True, exist_ok=True)
    services = ("s3", "glue", "sts", "iam", "kms", "lakeformation")
    override = {
        "provider": {
            "aws": {
                "region": _REGION,
                "access_key": "testing",
                "secret_key": "testing",  # pragma: allowlist secret - moto dummy
                "skip_credentials_validation": True,
                "skip_metadata_api_check": True,
                "skip_requesting_account_id": True,
                "s3_use_path_style": True,
                "endpoints": {service: endpoint for service in services},
            }
        }
    }
    (workdir / "provider_override.tf.json").write_text(json.dumps(override), encoding="utf-8")
    return workdir


def _old_module(monkeypatch: pytest.MonkeyPatch, run: Callable[[], Any]) -> None:
    """Run ``run`` with the module that managed every table's containers."""
    with monkeypatch.context() as before:
        before.setattr(aws_maintained, "unmanaged", lambda _c: aws_maintained.Unmanaged())
        run()


def _theirs(endpoint: str, *, bucket: bool = True, table: bool = True, scheme: str = "s3") -> None:
    """What the table's own team makes."""
    if bucket:
        _boto("s3", endpoint).create_bucket(Bucket=BUCKET)
    glue = _boto("glue", endpoint)
    glue.create_database(DatabaseInput={"Name": DATABASE})
    if table:
        glue.create_table(
            DatabaseName=DATABASE,
            TableInput={
                "Name": TABLE,
                "TableType": "EXTERNAL_TABLE",
                "Parameters": {"table_type": "ICEBERG"},
                "StorageDescriptor": {
                    "Location": f"{scheme}://{BUCKET}/beds",
                    "Columns": [{"Name": "id", "Type": "bigint"}],
                },
            },
        )


def _containers(addresses: List[str]) -> List[str]:
    kinds = ("aws_s3_bucket", "aws_glue_catalog_", "aws_kms_", "terraform_data")
    return [a for a in addresses if a.startswith(kinds) and not a.startswith("aws_s3_object")]


def test_an_upgraded_state_forgets_them_and_destroys_nothing(
    moto_endpoint: str, tmp_path: Path, capfd, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = _sidecar(tmp_path, moto_endpoint)
    plan = _write_plan(tmp_path / "contract.json", _contract())
    _old_module(
        monkeypatch,
        lambda: engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG),
    )
    held = _containers(_state_addresses(workdir))
    assert {a.split(".")[0] for a in held} >= {
        "aws_s3_bucket",
        "aws_s3_bucket_lifecycle_configuration",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_kms_key",
        "aws_kms_alias",
        "aws_glue_catalog_database",
        "aws_glue_catalog_table",
    }
    s3 = _boto("s3", moto_endpoint)
    s3.put_object(Bucket=BUCKET, Key="beds/data/row.parquet", Body=b"rows")
    capfd.readouterr()

    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0

    out = capfd.readouterr().out
    assert _summary(out)[2] == "0"
    said = " ".join(out.split())
    assert "state: forgets 7 resource(s), nothing is destroyed:" in said
    assert f"aws_s3_bucket.{safe_ident(CID)}_" in said
    assert _containers(_state_addresses(workdir)) == []
    assert s3.get_object(Bucket=BUCKET, Key="beds/data/row.parquet")["Body"].read() == b"rows"
    assert s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)["Rules"]
    glue = _boto("glue", moto_endpoint)
    assert glue.get_table(DatabaseName=DATABASE, Name=TABLE)["Table"]["Name"] == TABLE

    again = _apply_args(plan, tmp_path, dry_run=True)
    assert engine.apply_via_opentofu(again, _LOG) == 0
    assert _summary(capfd.readouterr().out) == ("0", "0", "0")


@pytest.mark.parametrize("scheme", ["s3", "s3a"])
def test_maintenance_alone_needs_no_adoption(
    moto_endpoint: str, tmp_path: Path, scheme: str
) -> None:
    workdir = _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint, scheme=scheme)
    before = _boto("glue", moto_endpoint).get_table(DatabaseName=DATABASE, Name=TABLE)["Table"]
    plan = _write_plan(tmp_path / "contract.json", _contract(governed=False))

    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0

    assert _containers(_state_addresses(workdir)) == []
    after = _boto("glue", moto_endpoint).get_table(DatabaseName=DATABASE, Name=TABLE)["Table"]
    assert after["VersionId"] == before["VersionId"]


def _apply(tmp_path: Path, plan: Path) -> None:
    engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG)


def _dry_run(tmp_path: Path, plan: Path) -> None:
    engine.apply_via_opentofu(_apply_args(plan, tmp_path, dry_run=True), _LOG)


def _plan_tofu(tmp_path: Path, plan: Path) -> None:
    args = _apply_args(plan, tmp_path)
    engine.plan_with_opentofu(args, _LOG, _contract(), str(tmp_path / "out.json"))


@pytest.mark.parametrize("command", [_apply, _dry_run, _plan_tofu])
def test_a_missing_table_stops_the_run_in_forges_words(
    moto_endpoint: str, tmp_path: Path, command
) -> None:
    workdir = _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint, table=False)
    plan = _write_plan(tmp_path / "contract.json", _contract())

    with pytest.raises(CLIError) as raised:
        command(tmp_path, plan)

    assert raised.value.exit_code == 1
    error = raised.value.context["error"]
    assert f"Glue table {DATABASE}.{TABLE} does not exist" in error, error
    assert "Nothing was changed" in error
    assert _state_addresses(workdir) == []


def test_a_missing_bucket_stops_the_run_in_forges_words(moto_endpoint: str, tmp_path: Path) -> None:
    _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint, bucket=False)
    plan = _write_plan(tmp_path / "contract.json", _contract())

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, plan)

    error = raised.value.context["error"]
    assert f"S3 bucket {BUCKET} does not exist" in error, error


def _grants(endpoint: str) -> List[Any]:
    return _boto("lakeformation", endpoint).list_permissions()["PrincipalResourcePermissions"]


@pytest.mark.parametrize("command", [_apply, _dry_run, _plan_tofu])
def test_governing_a_table_of_another_waits_for_the_flag(
    moto_endpoint: str, tmp_path: Path, command
) -> None:
    workdir = _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint)
    plan = _write_plan(tmp_path / "contract.json", _contract())
    before = _grants(moto_endpoint)

    with pytest.raises(CLIError) as raised:
        command(tmp_path, plan)

    assert raised.value.event == "maintained_table_not_owned"
    error = raised.value.context["error"]
    assert f"{DATABASE}.{TABLE}" in error and "aws_lakeformation_permissions." in error
    assert _grants(moto_endpoint) == before
    assert _state_addresses(workdir) == []


def test_the_flag_governs_it_and_a_state_with_the_grants_goes_on(
    moto_endpoint: str, tmp_path: Path
) -> None:
    _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint)
    plan = _write_plan(tmp_path / "contract.json", _contract())

    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path, adopt_tables=True), _LOG) == 0
    assert engine.apply_via_opentofu(_apply_args(plan, tmp_path), _LOG) == 0


@pytest.mark.parametrize("flag", [True, False])
def test_a_saved_plan_governs_only_what_it_was_made_to(
    moto_endpoint: str, tmp_path: Path, flag: bool
) -> None:
    _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint)
    saved = _saved_plan(tmp_path, _contract(), adopt_tables=True)
    record = json.loads(saved.read_text(encoding="utf-8"))
    assert record[TOFU_PLAN_FIELD]["governedTables"] == [f"{DATABASE}.{TABLE}"]
    args = _apply_args(saved, tmp_path, no_verify_plan_binding=False)
    if flag:
        assert engine.apply_via_opentofu(args, _LOG) == 0
        return
    del record[TOFU_PLAN_FIELD]["governedTables"]
    saved.write_text(json.dumps(inject_digests(record, force=True)), encoding="utf-8")

    with pytest.raises(CLIError) as raised:
        engine.apply_via_opentofu(args, _LOG)

    assert raised.value.event == "maintained_table_not_owned"


def test_a_table_that_reads_elsewhere_stops_the_run(moto_endpoint: str, tmp_path: Path) -> None:
    workdir = _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint)
    contract = _contract(governed=False)
    contract["exposes"][0]["binding"]["location"]["path"] = "elsewhere/"
    plan = _write_plan(tmp_path / "contract.json", contract)

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, plan)

    error = raised.value.context["error"]
    assert "reads another location than the contract names" in error, error
    assert raised.value.context["kind"] == "maintained-table-location"
    assert _state_addresses(workdir) == []


def test_a_table_without_a_location_stops_the_run(moto_endpoint: str, tmp_path: Path) -> None:
    workdir = _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint, table=False)
    _boto("glue", moto_endpoint).create_table(
        DatabaseName=DATABASE, TableInput={"Name": TABLE, "TableType": "EXTERNAL_TABLE"}
    )

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, _write_plan(tmp_path / "contract.json", _contract(governed=False)))

    error = raised.value.context["error"]
    assert "names no location" in error and "another location" not in error, error
    assert raised.value.context["kind"] == "maintained-table-location"
    assert _state_addresses(workdir) == []


def test_two_applies_under_isolated_packaging(moto_endpoint: str, tmp_path: Path) -> None:
    _sidecar(tmp_path, moto_endpoint)
    _theirs(moto_endpoint)
    contract = _contract(governed=False, packaging={"mode": "isolated"})
    plan = _write_plan(tmp_path / "contract.json", contract)

    _apply(tmp_path, plan)
    _apply(tmp_path, plan)


def test_without_the_first_apply_a_removed_expose_waits_at_the_gate(
    moto_endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = _sidecar(tmp_path, moto_endpoint)
    plan = _write_plan(tmp_path / "contract.json", _contract())
    _old_module(monkeypatch, lambda: _apply(tmp_path, plan))
    held = _state_addresses(workdir)
    other = _contract(governed=False)
    expose = other["exposes"][0]
    del expose["iceberg"], expose["lifecycle"], expose["binding"]["encryption"]
    expose["binding"]["location"] = {
        "database": "shed",
        "table": "tools",
        "bucket": "shed-tools-lake",
        "path": "tools/",
    }

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, _write_plan(tmp_path / "other.json", other))

    assert raised.value.event == "opentofu_data_loss_gate"
    assert _state_addresses(workdir) == held


@pytest.mark.parametrize("applied_first", [False, True])
def test_tofu_destroy_keeps_them_only_after_an_apply(
    moto_endpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, applied_first: bool
) -> None:
    """``tofu destroy`` does not honour a ``removed`` block: with the new module on a state
    the old one wrote, it destroys the bucket with its objects. After one apply the state no
    longer holds them, and it stays."""
    workdir = _sidecar(tmp_path, moto_endpoint)
    plan = _write_plan(tmp_path / "contract.json", _contract(governed=False))
    _old_module(monkeypatch, lambda: _apply(tmp_path, plan))
    s3 = _boto("s3", moto_endpoint)
    s3.put_object(Bucket=BUCKET, Key="beds/data/row.parquet", Body=b"rows")
    if applied_first:
        _apply(tmp_path, plan)
    else:
        _dry_run(tmp_path, plan)  # writes the new module, and no state

    result = runner.tofu_destroy(str(workdir), env=dict(os.environ))

    assert result.ok, result.stdout[-2000:]
    kept = BUCKET in [bucket["Name"] for bucket in s3.list_buckets()["Buckets"]]
    assert kept == applied_first
