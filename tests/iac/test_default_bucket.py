# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table without a bucket is in ``<account>-fluid-data``: nothing is made or written there before
S3 has said that the account owns it."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Optional, Sequence

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from fluid_build.cli import main
from fluid_build.cli._common import CLIError
from fluid_build.cli._default_bucket import (
    FOREIGN,
    MISSING,
    OURS,
    UNKNOWN,
    check_default_bucket,
    whose_bucket,
)
from fluid_build.iac.default_bucket import default_bucket_uses, expected_owner
from fluid_build.iac.module import build_module
from fluid_build.iac.providers import aws_identity
from fluid_build.iac.providers.aws import AwsIacPlugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]


@pytest.fixture(autouse=True)
def _the_aws_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in below answers for AWS, so these tests run where boto3 is not installed too."""
    if importlib.util.find_spec("boto3") is None:
        monkeypatch.setitem(sys.modules, "boto3", ModuleType("boto3"))


ACCOUNT, OTHER = "111122223333", "444455556666"
BUCKET = f"{ACCOUNT}-fluid-data"


def _contract(bucket: Optional[str] = None, fmt: str = "parquet", **more: Any) -> Dict[str, Any]:
    location = {"database": "garden", "table": "beds", "region": "eu-west-1"}
    if bucket:
        location["bucket"] = bucket
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "Beds",
        "domain": "garden",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "beds",
                "kind": "table",
                "binding": {"platform": "aws", "format": fmt, "location": location},
                "contract": {"schema": [{"name": "bed_id", "type": "string"}]},
            }
        ],
        **more,
    }


SQL = {
    "id": "load",
    "pattern": "embedded-logic",
    "engine": "sql",
    "properties": {"sql": "SELECT 1"},
}
SHARED = {"packaging": {"mode": "isolated", "pool": "garden", "containers": {"bucket": "shared"}}}


class _S3:
    """S3 and STS as far as they are asked: ``owned`` and ``plain`` are HeadBucket's status with
    and without the expected owner, ``buckets`` the account's list or ``None`` when refused."""

    def __init__(
        self,
        owned: int,
        plain: int = 403,
        buckets: Optional[List[str]] = None,
        tables: Sequence[str] = (),
    ) -> None:
        self.owned, self.plain, self.buckets, self.tables = owned, plain, buckets, tables
        self.asked: List[str] = []
        self.regions: List[Optional[str]] = []

    def __call__(self, service: str, region: Optional[str] = None) -> "_S3":
        self.regions.append(region)
        return self

    def get_table(self, DatabaseName: str, Name: str) -> Dict[str, Any]:
        if f"{DatabaseName}.{Name}" not in self.tables:
            raise ClientError({"Error": {"Code": "EntityNotFoundException"}}, "GetTable")
        return {"Table": {}}

    def get_caller_identity(self) -> Dict[str, str]:
        return {"Account": ACCOUNT}

    def head_bucket(self, Bucket: str, ExpectedBucketOwner: Optional[str] = None) -> None:
        self.asked.append(f"head {Bucket} {ExpectedBucketOwner or '-'}")
        status = self.owned if ExpectedBucketOwner else self.plain
        if status == 0:
            raise EndpointConnectionError(endpoint_url="https://s3.test")
        if status != 200:
            meta = {"HTTPStatusCode": status}
            raise ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": meta}, "Head")

    def list_buckets(self, Prefix: str) -> Dict[str, Any]:
        self.asked.append(f"list {Prefix}")
        if self.buckets is None:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "ListBuckets")
        return {"Buckets": [{"Name": name} for name in self.buckets]}


@pytest.mark.parametrize(
    ("s3", "verdict"),
    [
        (_S3(200), OURS),
        (_S3(404), MISSING),
        (_S3(403, 200), FOREIGN),
        (_S3(403, 403, [BUCKET]), OURS),
        (_S3(403, 403, [f"{BUCKET}-old"]), FOREIGN),
        (_S3(403, 403, []), FOREIGN),
        (_S3(403, 403, None), UNKNOWN),
        (_S3(400, 400, None), UNKNOWN),
        (_S3(0, 0, None), UNKNOWN),
        (_S3(0, 0, [BUCKET]), OURS),
    ],
)
def test_what_the_answers_mean(s3: _S3, verdict: str) -> None:
    assert whose_bucket(s3, BUCKET, ACCOUNT) == verdict
    assert s3.asked[0] == f"head {BUCKET} {ACCOUNT}"


@pytest.mark.parametrize("contract", [_contract(), _contract(BUCKET, **SHARED)])
@pytest.mark.parametrize("writes", [True, False])
@pytest.mark.parametrize("s3", [_S3(404), _S3(403, 200), _S3(403, 403, [])])
def test_a_missing_or_foreign_bucket_stops_the_run(
    contract: Dict[str, Any], writes: bool, s3: _S3, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(CLIError) as refused:
        check_default_bucket(contract, writes=writes, preview=False, clients=s3)
    said = json.dumps(refused.value.context)
    assert BUCKET in said and "beds" in said and "binding.location.bucket" in said
    check_default_bucket(contract, writes=writes, preview=True, clients=s3)
    assert "fluid apply will stop" in " ".join(capsys.readouterr().out.split())


def test_a_run_that_cannot_tell_stops_only_when_it_writes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    unknown = _S3(403, 403, None)
    with pytest.raises(CLIError) as refused:
        check_default_bucket(_contract(), writes=True, preview=False, clients=unknown)
    assert f"s3:ListBucket on arn:aws:s3:::{BUCKET}" in json.dumps(refused.value.context)
    assert not capsys.readouterr().out
    check_default_bucket(_contract(), writes=False, preview=False, clients=unknown)
    said = " ".join(capsys.readouterr().out.split())
    assert said.count("Warning") == 1 and f"s3:ListBucket on arn:aws:s3:::{BUCKET}" in said


def test_an_iceberg_table_that_exists_goes_on_with_a_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    contract = _contract(fmt="iceberg")
    there = _S3(403, 403, None, tables=["garden.beds"])
    check_default_bucket(contract, writes=False, preview=False, clients=there)
    assert "cannot be told" in " ".join(capsys.readouterr().out.split())
    for stops in ({"writes": True}, {"writes": False, "clients": _S3(403, 200)}):
        with pytest.raises(CLIError):
            check_default_bucket(contract, preview=False, **{"clients": there, **stops})


@pytest.mark.parametrize(
    ("builds", "stops"),
    [
        ([], False),
        ([{**SQL, "outputs": ["beds"]}], False),  # a file on this machine
        ([{"id": "load", "engine": "dbt", "outputs": ["seeds"]}], False),
        ([{"id": "load", "engine": "dbt", "outputs": ["beds"]}], True),
        ([{"id": "load", "engine": "dbt"}], True),
    ],
)
def test_a_build_mode_stops_only_for_a_build_that_writes_there(
    builds: List[Dict[str, Any]], stops: bool
) -> None:
    contract, unknown = {**_contract(), "builds": builds}, _S3(403, 403, None)
    if stops:
        with pytest.raises(CLIError):
            check_default_bucket(
                contract, writes=False, builds=True, preview=False, clients=unknown
            )
    else:
        check_default_bucket(contract, writes=False, builds=True, preview=False, clients=unknown)
    check_default_bucket(contract, writes=False, preview=False, clients=unknown)


@pytest.mark.parametrize("path", [None, "garden/beds/"])
def test_local_sql_writes_to_a_path_in_a_bucket_that_the_contract_names(
    path: Optional[str],
) -> None:
    contract = {**_contract(BUCKET, **SHARED), "builds": [{**SQL, "outputs": ["beds"]}]}
    unknown = _S3(403, 403, None)
    if path is None:  # a local file
        check_default_bucket(contract, writes=False, builds=True, preview=False, clients=unknown)
        return
    contract["exposes"][0]["binding"]["location"]["path"] = path
    with pytest.raises(CLIError):
        check_default_bucket(contract, writes=False, builds=True, preview=False, clients=unknown)


def test_local_sql_at_an_address_counts_as_writing() -> None:
    contract = {**_contract(), "builds": [{**SQL, "outputs": ["beds"]}]}
    contract["exposes"][0]["binding"]["location"]["path"] = f"s3://{BUCKET}/garden/beds.parquet"
    assert default_bucket_uses(contract)[0].built


def _spark(contract: Dict[str, Any], *outputs: str) -> Dict[str, Any]:
    build = {"id": "stream", "engine": "spark", "properties": {"parameters": {"spark": {}}}}
    return {**contract, "builds": [{**build, **({"outputs": list(outputs)} if outputs else {})}]}


def test_the_spark_runs_touch_only_what_they_write_or_maintain() -> None:
    from fluid_build.cli.apply import _spark_exposes

    contract = _contract()
    for name in ("seeds", "tools"):
        contract["exposes"].append(json.loads(json.dumps(contract["exposes"][0])))
        contract["exposes"][-1]["exposeId"] = name
    assert _spark_exposes(contract) == frozenset()
    contract["exposes"][2]["iceberg"] = {"maintenance": {"schedule": "0 3 * * *"}}
    assert _spark_exposes(contract) == {"tools"}
    contract["exposes"][0]["iceberg"] = {"maintenance": {"backend": "glue", "roleArn": "arn:x"}}
    assert _spark_exposes(contract) == {"tools"}
    assert _spark_exposes(_spark(contract, "seeds")) == {"seeds", "tools"}
    assert _spark_exposes(_spark(contract)) == {"beds", "seeds", "tools"}


def test_an_expose_that_the_run_does_not_touch_is_not_asked_about() -> None:
    s3, elsewhere = _S3(403, 200), frozenset(["stream"])
    check_default_bucket(_contract(), only=elsewhere, writes=True, preview=False, clients=s3)
    assert s3.asked == []
    unknown = _S3(403, 403, None)
    check_default_bucket(_contract(), writes=elsewhere, preview=False, clients=unknown)
    with pytest.raises(CLIError):
        check_default_bucket(
            _contract(), writes=frozenset(["beds"]), preview=False, clients=unknown
        )


def test_the_region_of_the_contract_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.cli import _default_bucket

    s3 = _S3(200)
    monkeypatch.setattr(_default_bucket, "_aws", s3)
    contract = _contract()
    contract["exposes"][0]["binding"]["location"]["region"] = "cn-north-1"
    check_default_bucket(contract, writes=True, preview=False)
    assert set(s3.regions) == {"cn-north-1"}


def test_an_iceberg_table_counts_as_writing() -> None:
    [iceberg], [plain] = map(default_bucket_uses, (_contract(fmt="iceberg"), _contract()))
    assert iceberg.iceberg_table == ("garden", "beds") and plain.iceberg_table is None
    for contract in (_contract(fmt="iceberg"), _contract(BUCKET, fmt="iceberg", **SHARED)):
        with pytest.raises(CLIError):
            check_default_bucket(contract, writes=False, preview=False, clients=_S3(403, 403, None))
        check_default_bucket(contract, writes=False, preview=False, clients=_S3(200))


@pytest.mark.parametrize("fmt", ["parquet", "iceberg"])
def test_the_accounts_own_bucket_changes_nothing(
    fmt: str, capsys: pytest.CaptureFixture[str]
) -> None:
    check_default_bucket(_contract(fmt=fmt), writes=True, preview=False, clients=_S3(200))
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    "contract",
    [
        _contract("garden-store"),
        _contract(f"{OTHER}-fluid-data"),  # another account's, named on purpose
        {**_contract(), "exposes": []},
    ],
)
def test_other_buckets_are_not_judged(contract: Dict[str, Any]) -> None:
    s3 = _S3(404)
    check_default_bucket(contract, writes=True, preview=False, clients=s3)
    assert s3.asked == []


def test_a_table_that_redshift_keeps_needs_no_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract, s3 = _contract(), _S3(404)
    location = contract["exposes"][0]["binding"]["location"]
    location["workgroup"] = "garden"  # Athena has workgroups as well
    assert default_bucket_uses(contract)
    location["namespace"] = "garden"
    check_default_bucket(contract, writes=True, preview=False, clients=s3)
    assert s3.asked == [] and default_bucket_uses(contract) == []
    module = _generate(tmp_path, contract, monkeypatch)
    assert not [kind for kind in module["resource"] if kind.startswith("aws_glue_catalog_")]
    assert "precondition" not in json.dumps(module) and _pin(module) == "~> 6.0"
    contract["exposes"][0]["binding"]["format"] = "iceberg"
    assert default_bucket_uses(contract), "Glue writes the metadata file of an Iceberg table"


def _dbt(engine: str, platform: Optional[str] = None) -> Dict[str, Any]:
    runtime = {"execution": {"runtime": {"platform": platform}}} if platform else {}
    return {"id": "load", "engine": engine, **runtime}


@pytest.mark.parametrize("outputs", [["beds"], None])
@pytest.mark.parametrize(
    ("build", "asked"),
    [
        (_dbt("dbt", "aws"), False),
        (_dbt("dbt", "redshift"), False),
        (_dbt("dbt-redshift"), False),
        (SQL, False),  # a local file
        (_dbt("dbt"), True),  # the user's own profile says where
        (_dbt("dbt", "athena"), True),
        (_dbt("dbt-athena-community"), True),
        (_dbt("dbt-glue"), True),
        ({"id": "load", "engine": "spark", "properties": {"parameters": {"spark": {}}}}, True),
        ({"id": "load", "engine": "duckdb", "properties": {"source": {}}}, True),
        ({"id": "load", "engine": "glue"}, True),
        ({"id": "load", "engine": "python"}, True),
        ({"id": "load", "engine": "custom"}, True),
        ({"id": "load"}, True),
    ],
    ids=lambda value: str(value)[:60] if isinstance(value, dict) else None,
)
def test_a_redshift_table_is_left_out_only_when_no_build_can_write_to_s3(
    build: Dict[str, Any], asked: bool, outputs: Optional[List[str]]
) -> None:
    contract = {**_contract(), "builds": [{**build, **({"outputs": outputs} if outputs else {})}]}
    contract["exposes"][0]["binding"]["location"].update(namespace="garden", workgroup="garden")
    s3 = _S3(403, 200)
    if asked:
        with pytest.raises(CLIError):
            check_default_bucket(contract, writes=False, builds=True, preview=False, clients=s3)
    else:
        check_default_bucket(contract, writes=False, builds=True, preview=False, clients=s3)
        assert s3.asked == []
    beside = {**contract, "builds": [SQL | {"outputs": ["beds"]}, {**build, "outputs": ["seeds"]}]}
    assert default_bucket_uses(beside) == [], "a build of another expose does not count"


def test_a_named_default_bucket_that_the_module_creates_may_be_missing() -> None:
    contract = _contract(BUCKET)
    [use] = default_bucket_uses(contract)
    assert use.created_here
    check_default_bucket(contract, writes=True, preview=False, clients=_S3(404))
    with pytest.raises(CLIError):
        check_default_bucket(contract, writes=False, preview=False, clients=_S3(403, 200))


def _generate(tmp_path: Path, contract: Dict[str, Any], monkeypatch: Any) -> Dict[str, Any]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
    Path("contract.json").write_text(json.dumps(contract), encoding="utf-8")
    try:
        code = main(["generate", "iac", "contract.json", "--out", "module"])
    except SystemExit as exc:
        code = exc.code
    assert not code
    return json.loads((tmp_path / "module" / "main.tf.json").read_text(encoding="utf-8"))


def _pin(module: Dict[str, Any]) -> str:
    return module["terraform"]["required_providers"]["aws"]["version"]


@pytest.mark.parametrize("fmt", ["parquet", "iceberg"])
def test_a_generated_module_asks_itself(
    fmt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _generate(tmp_path, _contract(fmt=fmt), monkeypatch)
    [table] = module["resource"]["aws_glue_catalog_table"].values()
    [check] = table["lifecycle"]["precondition"]
    assert "parameters" in table["lifecycle"]["ignore_changes"], "what was there stays"
    caller = "data.aws_caller_identity.fluid_lf_caller.account_id"
    assert check["condition"] == (
        "${contains(data.aws_s3_buckets.fluid_default_bucket.buckets[*].name, "
        f'"${{{caller}}}-fluid-data")}}'
    )
    assert module["data"]["aws_s3_buckets"]["fluid_default_bucket"]["prefix"] == (
        f"${{{caller}}}-fluid-data"
    )
    assert _pin(module) == "~> 6.56"


def test_a_named_shared_default_bucket_is_asked_about_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _generate(tmp_path, _contract(BUCKET, **SHARED), monkeypatch)
    [table] = module["resource"]["aws_glue_catalog_table"].values()
    [check] = table["lifecycle"]["precondition"]
    assert f'account_id != "{ACCOUNT}" || contains(' in check["condition"]
    assert f'"{BUCKET}")' in check["condition"]


@pytest.mark.parametrize("bucket", ["garden-store", BUCKET])
def test_a_module_that_creates_its_bucket_is_as_before(
    bucket: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _generate(tmp_path, _contract(bucket), monkeypatch)
    [table] = module["resource"]["aws_glue_catalog_table"].values()
    assert "precondition" not in table["lifecycle"]
    assert "aws_s3_buckets" not in module.get("data", {})
    assert _pin(module) == "~> 6.0"


def test_the_module_of_an_apply_has_no_check() -> None:
    module = json.loads(build_module(AwsIacPlugin(), _contract()))
    [table] = module["resource"]["aws_glue_catalog_table"].values()
    assert "precondition" not in table["lifecycle"] and _pin(module) == "~> 6.0"


def _owner(statement: Dict[str, Any]) -> List[Any]:
    return [
        c["values"] for c in statement.get("condition", []) if c["variable"] == "s3:ResourceAccount"
    ]


CALLER = "${data.aws_caller_identity.x.account_id}"


@pytest.mark.parametrize(
    ("bucket", "owner"),
    [
        (f"{CALLER}-fluid-data", [[CALLER]]),
        (BUCKET, [[ACCOUNT]]),
        (f"{OTHER}-fluid-data", [[OTHER]]),
        ("garden-store", []),
        (f"{BUCKET}-old", []),
    ],
)
def test_a_role_forge_writes_reaches_the_bucket_only_while_it_is_owned(
    bucket: str, owner: List[Any]
) -> None:
    assert [c["values"] for c in expected_owner(bucket, CALLER)] == owner
    document = aws_identity.registration_document(
        bucket, "garden/beds/", region="eu-west-1", account=CALLER
    )
    for statement in document["statement"]:
        on_s3 = all(action.startswith("s3:") for action in statement["actions"])
        assert _owner(statement) == (owner if on_s3 else []), statement["sid"]
    [listing] = [s for s in document["statement"] if s["sid"] == "List"]
    assert any(c["variable"] == "s3:prefix" for c in listing["condition"]), "kept beside it"


def test_the_schedulers_policy_reads_the_code_only_from_an_owned_bucket() -> None:
    def run(bucket: str) -> aws_identity.CallerRun:
        return aws_identity.CallerRun(
            sid="Load",
            runtime="glue",
            target="job",
            role_arn="arn:aws:iam::111122223333:role/x",
            objects=(f"arn:aws:s3:::{bucket}/runner.py", f"arn:aws:s3:::{bucket}/config.json"),
        )

    document = aws_identity.caller_document(
        [run(BUCKET), run("garden-store")], account=CALLER, region="eu-west-1"
    )
    reads = [s for s in document["statement"] if s["actions"] == ["s3:GetObject"]]
    assert {str(_owner(s)): len(s["resources"]) for s in reads} == {f"[['{ACCOUNT}']]": 2, "[]": 2}
    assert len({s["sid"] for s in document["statement"]}) == len(document["statement"])
    [listing] = [s for s in document["statement"] if s["actions"] == ["s3:ListBucket"]]
    assert listing["resources"] == [f"arn:aws:s3:::{BUCKET}"] and _owner(listing) == [[ACCOUNT]]


def test_a_job_role_reaches_the_bucket_only_while_it_is_owned() -> None:
    access = aws_identity.JobAccess(
        region="eu-west-1",
        account=CALLER,
        s3=(
            aws_identity.S3Grant(BUCKET, write=("garden/beds/",), read=("garden/seeds/",)),
            aws_identity.S3Grant("garden-store", read=("garden/tools/",)),
        ),
        database="garden",
        table="beds",
        log_group_arn="arn:aws:logs:eu-west-1:111122223333:log-group:x",
    )
    on_default, elsewhere = [], []
    for statement in aws_identity.access_document(access)["statement"]:
        resources = [str(r) for r in statement["resources"]]
        if any(BUCKET in r for r in resources):
            on_default.append(_owner(statement))
        elif any("garden-store" in r for r in resources):
            elsewhere.append(_owner(statement))
    assert len(on_default) == 5 and set(map(str, on_default)) == {f"[['{ACCOUNT}']]"}
    assert elsewhere and set(map(str, elsewhere)) == {"[]"}


#: Each way an apply starts, and whether it makes the buckets that the contract names.
MODES = {
    "the default": [],
    "create-only": ["--mode", "create-only"],
    "amend": ["--mode", "amend"],
    "replace": ["--mode", "replace", "--allow-data-loss"],
    "amend-and-build": ["--mode", "amend-and-build"],
    "replace-and-build": ["--mode", "replace-and-build", "--allow-data-loss"],
    "reconcile": ["--mode", "reconcile"],
    "maintain": ["--mode", "maintain"],
}


def _apply(tmp_path: Path, contract: Dict[str, Any], s3: _S3, monkeypatch: Any, *more: str) -> int:
    from fluid_build.build_runners import base
    from fluid_build.cli import _apply_opentofu_engine, _default_bucket, _spark_apply

    def started(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("the apply went on after the refusal")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setattr(_default_bucket, "_aws", s3)
    monkeypatch.setattr(_apply_opentofu_engine, "apply_via_opentofu", started)
    monkeypatch.setattr(base, "run_builds_from_args", started)
    for name in ("reconcile_only", "maintain_only"):
        monkeypatch.setattr(_spark_apply, name, started)
    Path("contract.json").write_text(json.dumps(contract), encoding="utf-8")
    Path("contract.json").rename("contract.fluid.yaml")
    try:
        return int(main(["apply", "contract.fluid.yaml", "--yes", *more]) or 0)
    except SystemExit as exc:
        return int(exc.code or 0)


@pytest.mark.parametrize("mode", sorted(MODES))
def test_every_mode_asks_before_it_starts_anything(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.cli import apply

    monkeypatch.setattr(apply, "_spark_exposes", lambda contract: frozenset(["beds"]))
    s3 = _S3(403, 200)
    assert _apply(tmp_path, _contract(), s3, monkeypatch, *MODES[mode]) == 1
    captured = capsys.readouterr()
    said = " ".join((captured.out + captured.err).split())
    assert s3.asked, said
    assert "apply_default_bucket_refused" in said.lower() and BUCKET in said


def _two_clouds(**more: Any) -> Dict[str, Any]:
    contract = _contract(fmt="iceberg", **more)
    contract["exposes"].append(
        {
            "exposeId": "seeds",
            "kind": "table",
            "binding": {
                "platform": "gcp",
                "format": "bigquery_table",
                "location": {"project": "garden", "dataset": "garden", "table": "seeds"},
            },
            "contract": {"schema": [{"name": "seed_id", "type": "string"}]},
        }
    )
    return contract


@pytest.mark.parametrize("mode", ["create-only", "amend", "replace"])
def test_an_apply_of_another_cloud_asks_nothing(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3 = _S3(0, 0, None)
    with pytest.raises(pytest.fail.Exception, match="went on"):
        _apply(tmp_path, _two_clouds(), s3, monkeypatch, *MODES[mode], "--provider", "gcp")
    assert s3.asked == []
    assert s3.regions == []


@pytest.mark.parametrize(
    ("cloud", "mode", "spark"),
    [("aws", "amend", False), ("gcp", "amend", True), ("gcp", "amend-and-build", False)],
)
def test_what_an_apply_writes_on_aws_is_asked_for_whatever_the_cloud(
    cloud: str, mode: str, spark: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import apply

    monkeypatch.setattr(apply, "_spark_exposes", lambda _: frozenset(["beds"] if spark else []))
    s3 = _S3(403, 200)
    contract = _two_clouds(builds=[SQL])
    assert _apply(tmp_path, contract, s3, monkeypatch, *MODES[mode], "--provider", cloud) == 1
    assert s3.asked


@pytest.mark.parametrize(("cloud", "asks"), [("aws", True), ("gcp", False)])
def test_a_plan_asks_only_for_its_own_cloud(
    cloud: str, asks: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging
    from types import SimpleNamespace

    from fluid_build.cli import _apply_opentofu_engine as engine
    from fluid_build.cli import _default_bucket

    class Reached(Exception):
        pass

    def stop(*_args: Any, **_kwargs: Any) -> None:
        raise Reached

    s3 = _S3(403, 200)
    eng = SimpleNamespace(contract=_two_clouds(), provider=cloud, target=None, env={})
    monkeypatch.setattr(_default_bucket, "_aws", s3)
    monkeypatch.setattr(engine, "_open_engine", lambda *_args, **_kwargs: eng)
    monkeypatch.setattr(engine, "_say_shell_region", lambda *_args: None)
    monkeypatch.setattr(engine, "reconcile_state_key", stop)
    with pytest.raises(Reached):
        engine._plan_with_opentofu(None, logging.getLogger(), eng.contract, tmp_path / "plan")
    assert bool(s3.asked) is asks


@pytest.mark.parametrize("mode", ["reconcile", "maintain"])
def test_a_mode_that_creates_no_bucket_needs_the_named_one_to_exist(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import apply

    monkeypatch.setattr(apply, "_spark_exposes", lambda contract: frozenset(["beds"]))
    assert _apply(tmp_path, _contract(BUCKET), _S3(404), monkeypatch, *MODES[mode]) == 1


@pytest.mark.parametrize("mode", ["reconcile", "maintain"])
def test_a_mode_with_nothing_to_start_asks_nothing(mode: str, tmp_path: Path) -> None:
    from fluid_build.cli import _default_bucket

    s3 = _S3(403, 200)
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        patch.setattr(_default_bucket, "_aws", s3)
        Path("contract.fluid.yaml").write_text(json.dumps(_contract()), encoding="utf-8")
        try:
            code = main(["apply", "contract.fluid.yaml", "--yes", *MODES[mode]])
        except SystemExit as exc:
            code = exc.code
    assert not code and s3.asked == []


@pytest.mark.parametrize("missing", ["boto3", "a sign-in"])
def test_an_account_that_cannot_be_told_says_what_to_do(
    missing: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    s3 = _S3(200)
    if missing == "boto3":
        monkeypatch.setitem(sys.modules, "boto3", None)
        remedy = "pip install 'data-product-forge[aws]'"
    else:
        s3.get_caller_identity = lambda: {}  # type: ignore[method-assign]
        remedy = "aws sts get-caller-identity"
    with pytest.raises(CLIError) as refused:
        check_default_bucket(_contract(), writes=True, preview=False, clients=s3)
    assert remedy in str(refused.value.context) and "Give the role" not in str(
        refused.value.context
    )
    check_default_bucket(_contract(), writes=False, preview=False, clients=s3)
    assert remedy in " ".join(capsys.readouterr().out.split())
    assert s3.asked == []


@pytest.mark.parametrize("s3", [_S3(404), _S3(403, 200), _S3(403, 403, None)])
def test_the_way_out_does_not_give_an_existing_bucket_to_the_product(s3: _S3) -> None:
    with pytest.raises(CLIError) as refused:
        check_default_bucket(_contract(), writes=True, preview=False, clients=s3)
    said = str(refused.value.context)
    assert "mark it shared" in said and "containers: {bucket: shared}" in said


def test_the_way_out_that_the_message_names_works() -> None:
    contract = _contract(BUCKET)
    contract["exposes"][0]["binding"]["packaging"] = SHARED["packaging"]
    [use] = default_bucket_uses(contract)
    assert not use.created_here
    assert "aws_s3_bucket" not in json.loads(build_module(AwsIacPlugin(), contract))["resource"]


def test_a_bucket_that_only_a_managed_job_names_is_not_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.streaming import compiler

    contract = _contract(BUCKET)
    contract["exposes"].append(json.loads(json.dumps(_contract()["exposes"][0])))
    contract["exposes"][1]["exposeId"] = "seeds"
    check_default_bucket(contract, writes=True, preview=False, clients=_S3(404))
    monkeypatch.setattr(compiler, "without_managed", lambda c: {**c, "exposes": [c["exposes"][1]]})
    with pytest.raises(CLIError):
        check_default_bucket(contract, writes=True, preview=False, clients=_S3(404))


def test_the_newer_provider_is_not_left_for_the_next_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = json.dumps(AwsIacPlugin.required_providers)
    assert _pin(_generate(tmp_path, _contract(), monkeypatch)) == "~> 6.56"
    assert json.dumps(AwsIacPlugin.required_providers) == before


def test_a_table_waits_for_a_default_bucket_that_its_module_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(BUCKET)
    second = json.loads(json.dumps(_contract()["exposes"][0]))
    second["exposeId"] = second["binding"]["location"]["table"] = "seeds"
    contract["exposes"].append(second)
    module = _generate(tmp_path, contract, monkeypatch)
    [bucket] = module["resource"]["aws_s3_bucket"]
    tables = {t["name"]: t for t in module["resource"]["aws_glue_catalog_table"].values()}
    for table in tables.values():
        assert f"aws_s3_bucket.{bucket}" in table["depends_on"]
    assert "precondition" not in tables["beds"]["lifecycle"]
    [check] = tables["seeds"]["lifecycle"]["precondition"]
    assert f'account_id == "{ACCOUNT}" || contains(' in check["condition"]
