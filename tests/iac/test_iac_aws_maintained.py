# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table forge only maintains (``iceberg.maintenance.runtime``, no forge build writes it):
its bucket, database and table are looked up and never declared, and the addresses an earlier
module managed are forgotten (``iac/providers/aws_maintained.py``).
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _diff_state
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.module import build_module
from fluid_build.iac.providers import aws_identity, aws_maintained
from fluid_build.spark.compiler import CONTRACT_SQL_ALLOWLIST_ENV
from fluid_build.streaming.policy import HOST_ALLOWLIST_ENV

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ROLE = "arn:aws:iam::123456789012:role/garden-maint"
APP = "app0000000001"
ANALYST = "arn:aws:iam::123456789012:role/analyst"
CID = "garden_beds"
BUCKET = f"{CID}_garden_lake"
DB = f"{CID}_garden"
TABLE = f"{CID}_garden_beds"
TRIGGER = f"terraform_data.{TABLE}_partitioning"
CONTAINERS = [
    f"aws_glue_catalog_database.{DB}",
    f"aws_glue_catalog_table.{TABLE}",
    f"aws_s3_bucket.{BUCKET}",
]
FORMER = sorted(
    [
        *CONTAINERS,
        TRIGGER,
        f"aws_s3_bucket_lifecycle_configuration.{BUCKET}",
        f"aws_s3_bucket_server_side_encryption_configuration.{BUCKET}",
        f"aws_kms_key.{BUCKET}_kms",
        f"aws_kms_alias.{BUCKET}_kms",
    ]
)


@pytest.fixture(autouse=True)
def _operator(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        CONTRACT_SQL_ALLOWLIST_ENV,
        aws_identity.SPARK_CONF_ALLOWLIST_ENV,
        HOST_ALLOWLIST_ENV,
        "FLUID_ACQUISITION_SECRET_REF_ALLOWLIST",
        "AWS_ENDPOINT_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(aws_identity.EXECUTION_ROLE_ALLOWLIST_ENV, ROLE)
    monkeypatch.setenv(aws_identity.TARGET_ALLOWLIST_ENV, f"emr-serverless:{APP}")


def _maintenance(runtime: str = "emr-serverless") -> Dict[str, Any]:
    target = {"runtime": runtime}
    if runtime != "local":
        target.update(applicationId=APP, executionRoleArn=ROLE)
    return {"schedule": "0 3 * * *", "runtime": target, "compaction": {}}


def _expose(
    expose_id: str = "beds",
    *,
    maintained: bool = True,
    database: str = "garden",
    bucket: str = "garden-lake",
    governance: Optional[Dict[str, Any]] = None,
    encryption: bool = False,
    retention: bool = False,
) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "aws",
        "format": "iceberg",
        "location": {
            "database": database,
            "table": expose_id,
            "bucket": bucket,
            "path": f"{expose_id}/",
        },
    }
    if governance:
        binding["governance"] = {"lakeFormation": governance}
    if encryption:
        binding["encryption"] = {"kms": "product"}
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "table",
        "binding": binding,
        "contract": {"schema": [{"name": "id", "type": "bigint", "required": True}]},
    }
    if retention:
        expose["lifecycle"] = {"retention": "P30D", "expire": True}
    if maintained:
        expose["iceberg"] = {"maintenance": _maintenance()}
    return expose


def _contract(*exposes: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "Garden beds",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": list(exposes) or [_expose()],
        **extra,
    }


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    document: Dict[str, Any] = json.loads(build_module(get_iac_plugin("aws"), contract))
    return document


def _declared(document: Dict[str, Any], section: str = "resource") -> List[str]:
    return sorted(f"{k}.{n}" for k, v in document.get(section, {}).items() for n in v)


def _removed(document: Dict[str, Any]) -> List[str]:
    blocks = document.get("removed", [])
    assert all(block["lifecycle"] == {"destroy": False} for block in blocks)
    return [block["from"] for block in blocks]


class TestEmit:
    def test_nothing_of_the_table_is_declared_and_both_are_looked_up(self) -> None:
        document = _module(_contract())

        assert not set(CONTAINERS) & set(_declared(document))
        data = document["data"]
        assert data["aws_s3_bucket"] == {BUCKET: {"bucket": "garden-lake"}}
        lookup = dict(data["aws_glue_catalog_table"][TABLE])
        lifecycle = lookup.pop("lifecycle")
        assert lifecycle["postcondition"]
        assert lookup == {"name": "beds", "database_name": "garden"}
        for body in document["resource"]["aws_s3_object"].values():
            assert body["bucket"] == f"${{data.aws_s3_bucket.{BUCKET}.id}}"
        assert _removed(document) == FORMER
        assert not set(_removed(document)) & set(_declared(document))

    def test_a_bucket_and_database_another_expose_uses_stay_managed(self) -> None:
        document = _module(_contract(_expose(), _expose("paths", maintained=False)))

        declared = _declared(document)
        assert f"aws_s3_bucket.{BUCKET}" in declared
        assert f"aws_glue_catalog_database.{DB}" in declared
        assert f"aws_glue_catalog_table.{CID}_garden_paths" in declared
        assert f"aws_glue_catalog_table.{TABLE}" not in declared
        assert "aws_s3_bucket" not in document["data"]
        assert _removed(document) == sorted([f"aws_glue_catalog_table.{TABLE}", TRIGGER])

    def test_only_the_database_shared(self) -> None:
        other = _expose("paths", maintained=False, bucket="paths-lake")
        document = _module(_contract(_expose(), other))

        assert f"aws_glue_catalog_database.{DB}" in _declared(document)
        assert f"aws_s3_bucket.{BUCKET}" not in _declared(document)
        assert f"aws_glue_catalog_database.{DB}" not in _removed(document)
        assert f"aws_s3_bucket.{BUCKET}" in _removed(document)

    def test_grants_name_the_looked_up_table(self) -> None:
        governance = {
            "registerLocation": True,
            "grants": [
                {"principal": ANALYST, "permissions": ["SELECT"]},
                {
                    "principal": "arn:aws:iam::210987654321:role/reader",
                    "permissions": ["SELECT"],
                },
            ],
            "tags": {"area": "outdoor"},
            "rowFilter": {"name": "some_beds", "rowExpression": "id > 0"},
        }
        document = _module(_contract(_expose(governance=governance)))

        text = json.dumps(document["resource"])
        for kind in ("aws_s3_bucket", "aws_glue_catalog_table", "aws_glue_catalog_database"):
            assert f"${{{kind}." not in text
        assert f"${{data.aws_glue_catalog_table.{TABLE}.name}}" in text
        assert f"${{data.aws_glue_catalog_table.{TABLE}.database_name}}" in text
        assert f"${{data.aws_s3_bucket.{BUCKET}.id}}" in text
        resources = document["resource"]
        for kind in ("permissions", "resource_lf_tags", "data_cells_filter", "resource"):
            assert resources[f"aws_lakeformation_{kind}"]

    def test_retention_and_encryption_are_the_teams(self, caplog) -> None:
        contract = _contract(_expose(encryption=True, retention=True))
        document = _module(contract)

        kinds = {address.split(".")[0] for address in _declared(document)}
        assert not kinds & {
            "aws_s3_bucket_lifecycle_configuration",
            "aws_s3_bucket_server_side_encryption_configuration",
            "aws_kms_key",
            "aws_kms_alias",
        }
        assert "aws_kms_key" not in json.dumps(document["data"])
        assert _removed(document) == FORMER
        assert "aws_maintained_bucket_settings_not_emitted" in caplog.text

    def test_a_table_in_the_default_bucket_waits_for_no_bucket_that_is_only_looked_up(self) -> None:
        """The maintained table names the account's default bucket, the other one falls back to
        it: no resource makes that bucket, so the generated module asks whose it is instead."""
        ours = _expose("plots", maintained=False, database="plots")
        del ours["binding"]["location"]["bucket"]
        contract = _contract(_expose(bucket="111122223333-fluid-data"), ours)
        plugin = get_iac_plugin("aws")
        resources, data = plugin.emit(contract, []), plugin.emit_data(contract, [])
        plugin.standalone_module_checks(contract, resources, data, {"aws": {}})

        assert "aws_s3_bucket" not in resources
        table = resources["aws_glue_catalog_table"][f"{CID}_plots_plots"]
        assert not [at for at in table.get("depends_on") or [] if at.startswith("aws_s3_bucket.")]
        [check] = table["lifecycle"]["precondition"]
        assert "data.aws_s3_buckets." in str(check["condition"])

    def test_under_a_pool_the_table_is_still_not_declared(self) -> None:
        packaging = {"mode": "shared", "pool": "garden-pool"}
        contract = _contract(_expose(bucket="pool-lake"), packaging=packaging)
        document = _module(contract)

        declared = _declared(document)
        assert not [a for a in declared if a.split(".")[0] == "aws_glue_catalog_table"]
        assert f"aws_glue_catalog_table.{CID}_garden_beds" in _removed(document)
        assert list(document["data"]["aws_glue_catalog_table"]) == [TABLE]

    @pytest.mark.parametrize(
        "change",
        ["local", "a build writes it", "a build names no output", "it names a model", "no runtime"],
    )
    def test_any_other_table_is_as_before(self, change: str) -> None:
        expose = _expose()
        contract = _contract(expose)
        if change == "local":
            expose["iceberg"]["maintenance"] = _maintenance("local")
        elif change == "a build writes it":
            contract["builds"] = [{"id": "load", "engine": "dbt", "outputs": ["beds"]}]
        elif change == "a build names no output":
            contract["builds"] = [{"id": "load", "engine": "dbt"}]
        elif change == "it names a model":
            contract["builds"] = [{"id": "load", "engine": "dbt", "outputs": ["stg_beds"]}]
        else:
            del expose["iceberg"]
        plugin = get_iac_plugin("aws")

        assert not aws_maintained.unmanaged(contract)
        assert plugin.emit_removed(contract) == []
        if change != "local":  # a local runtime is not a Glue table's: emit refuses it
            assert set(CONTAINERS) <= set(_declared({"resource": plugin.emit(contract)}))

    @pytest.mark.parametrize("outputs", [None, [], ["stg_beds"]])
    def test_a_build_that_names_no_expose_is_said(self, outputs: Any) -> None:
        """It may write the table: a dbt model's name does not say which one it is."""
        build = {"id": "load", "engine": "dbt", "outputs": outputs}
        paths = _expose("paths", maintained=False)
        other = {"id": "lay", "engine": "dbt", "outputs": ["paths", "stg_paths"]}
        contract = _contract(_expose(encryption=True), paths, builds=[build, other])

        assert not aws_maintained.unmanaged(contract)
        [note] = aws_maintained.silent_build_notes(contract)
        assert "build load names no expose in its outputs" in note and "expose beds" in note

    def test_builds_that_name_other_exposes_do_not_write_it(self) -> None:
        paths = _expose("paths", maintained=False, database="lanes", bucket="lanes-lake")
        build = {"id": "lay", "engine": "dbt", "outputs": ["paths", "stg_paths"]}
        contract = _contract(_expose(), paths, builds=[build])

        assert set(aws_maintained.unmanaged(contract).tables) == {TABLE}
        assert aws_maintained.silent_build_notes(contract) == []


class TestImports:
    def test_neither_imported_nor_offered_for_adoption(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
        contract = _contract(_expose(encryption=True, retention=True))
        plugin = get_iac_plugin("aws")

        assert plugin.discover_imports(contract) == []
        assert plugin.adoptable_tables(contract) == {}

    def test_a_shared_bucket_and_database_are_still_imported(self, monkeypatch) -> None:
        monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
        contract = _contract(_expose(), _expose("paths", maintained=False))
        plugin = get_iac_plugin("aws")

        assert sorted(b.to for b in plugin.discover_imports(contract)) == sorted(
            [
                f"aws_glue_catalog_database.{DB}",
                f"aws_glue_catalog_table.{CID}_garden_paths",
                f"aws_s3_bucket.{BUCKET}",
            ]
        )
        assert list(plugin.adoptable_tables(contract)) == [
            f"aws_glue_catalog_table.{CID}_garden_paths"
        ]


def _diagnostic(address: str, detail: str) -> str:
    return json.dumps(
        {
            "type": "diagnostic",
            "diagnostic": {
                "severity": "error",
                "summary": "reading",
                "detail": detail,
                "address": address,
            },
        }
    )


MISSING = "operation error Glue: GetTable, StatusCode: 400, EntityNotFoundException: not found"
TABLE_DATA = f"data.aws_glue_catalog_table.{TABLE}"


class TestMissing:
    def _explain(self, output: str):
        return get_iac_plugin("aws").explain_plan_failure(output, _contract(), [])

    def test_a_missing_table_is_named(self) -> None:
        refusal = self._explain(_diagnostic(TABLE_DATA, MISSING))

        assert "Glue table garden.beds does not exist" in str(refusal)
        assert "no forge build writes it" in str(refusal)
        assert "Nothing was changed" in str(refusal)

    def test_the_providers_own_word_for_no_table_counts(self) -> None:
        output = _diagnostic(TABLE_DATA, "reading Glue Catalog Table: couldn't find resource")

        assert "garden.beds" in str(self._explain(output))

    def test_a_printed_error_of_an_import_is_read_too(self) -> None:
        output = (
            f"\nError: reading Glue Catalog Table: {MISSING}\n\n"
            f"  with {TABLE_DATA},\n  on main.tf.json line 3:\n"
        )
        assert "garden.beds" in str(self._explain(output))

    def test_a_missing_bucket_is_named(self) -> None:
        output = _diagnostic(f"data.aws_s3_bucket.{BUCKET}", "couldn't find resource")

        assert "S3 bucket garden-lake does not exist" in str(self._explain(output))

    @pytest.mark.parametrize(
        "output",
        [
            _diagnostic(TABLE_DATA, "StatusCode: 400, AccessDeniedException: no"),
            _diagnostic(f"data.aws_s3_bucket.{BUCKET}", "StatusCode: 403, Forbidden"),
            _diagnostic("aws_glue_catalog_table.other", MISSING),
            _diagnostic("data.aws_glue_catalog_table.other", MISSING),
            _diagnostic(TABLE_DATA, MISSING) + "\n" + _diagnostic("aws_iam_policy.x", "denied"),
            "",
        ],
    )
    def test_anything_else_keeps_its_own_text(self, output: str) -> None:
        assert self._explain(copy.copy(output)) is None


class TestFluidDiff:
    def test_a_missing_table_is_named_when_the_plan_fails(self, monkeypatch, tmp_path) -> None:
        """``fluid diff`` plans without ``-json``: the plugin explains the printed error."""
        output = (
            f"\nError: reading Glue Catalog Table (123456789012:garden:beds): {MISSING}\n\n"
            f"  with {TABLE_DATA},\n  on main.tf.json line 3, in data.aws_glue_catalog_table:\n"
        )
        failed = runner.TofuResult("plan-detailed", 1, "", output)
        monkeypatch.setattr(runner, "tofu_plan_detailed", lambda *_a, **_k: failed)
        monkeypatch.setattr(runner, "tofu_state_resources", lambda *_a, **_k: [])

        with pytest.raises(CLIError) as raised:
            _diff_state._plan_as_the_apply(
                get_iac_plugin("aws"), _contract(), tmp_path / "main.tf.json", {}
            )

        error = raised.value.context["error"]
        assert "Glue table garden.beds does not exist" in error
        assert "EntityNotFoundException" not in error and "123456789012" not in error


class TestNamesThatFoldAlike:
    @pytest.mark.parametrize("swapped", [False, True], ids=["as written", "swapped"])
    @pytest.mark.parametrize("maintained", [False, True], ids=["ours", "maintained too"])
    def test_another_teams_bucket_is_never_taken_for_one_beside_it(
        self, maintained: bool, swapped: bool
    ) -> None:
        """The team's bucket was managed, with ``force_destroy``, or the policy written for one
        of two looked-up buckets landed on the other."""
        beds = _expose("beds", bucket="garden-lake")
        paths = _expose("paths", bucket="garden.lake", maintained=maintained)
        contract = _contract(*((paths, beds) if swapped else (beds, paths)))

        with pytest.raises(UnsupportedBindingError) as refused:
            get_iac_plugin("aws").emit(contract)
        said = str(refused.value)
        assert refused.value.kind == "aws-name-collision"
        assert "garden-lake" in said and "garden.lake" in said and BUCKET in said
        errors, _warnings = validate_governance(contract)
        assert [error for error in errors if said in error]

    def test_a_table_beside_one_of_ours(self) -> None:
        beds = _expose("beds_x", bucket="team-lake")
        ours = _expose("beds-x", maintained=False)
        with pytest.raises(UnsupportedBindingError, match="Glue tables"):
            get_iac_plugin("aws").emit(_contract(beds, ours))

    def test_one_bucket_and_database_of_both_is_no_pair(self) -> None:
        contract = _contract(_expose(), _expose("paths"), _expose("lanes", maintained=False))
        declared = _declared(_module(contract))
        assert f"aws_s3_bucket.{BUCKET}" in declared
