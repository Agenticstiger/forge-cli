# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``<account>-fluid-data`` in another field than ``location.bucket`` on AWS is asked about as well."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import pytest

from fluid_build.cli._common import CLIError
from fluid_build.cli._default_bucket import check_default_bucket
from fluid_build.iac.default_bucket import default_bucket_uses
from tests.iac.test_default_bucket import (
    _S3,
    ACCOUNT,
    BUCKET,
    MODES,
    OTHER,
    SHARED,
    SQL,
    _apply,
    _contract,
    _generate,
    _the_aws_packages,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.unit, pytest.mark.provider]

HERE = f"s3://{BUCKET}/garden/"


def _location(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["exposes"][0]["binding"]["location"]


def _warehouse(address: str) -> Dict[str, Any]:
    contract = _contract(fmt="iceberg")
    _location(contract).update(catalog="rest", uri="https://catalog.test", warehouse=address)
    return contract


def _path(address: str) -> Dict[str, Any]:
    contract = _contract("garden-store")
    _location(contract)["path"] = address
    return contract


def _stream(engine: str, properties: Dict[str, Any]) -> Dict[str, Any]:
    build = {"id": "stream", "engine": engine, "outputs": ["beds"], "properties": properties}
    return _contract("garden-store", fmt="iceberg", builds=[build])


def _in_a_build(engine: str, *path: str) -> Callable[[str], Dict[str, Any]]:
    """A contract whose build has the address at ``properties.<path>``."""

    def contract(address: str) -> Dict[str, Any]:
        inner: Any = address
        for key in reversed(path):
            inner = {key: inner}
        return _stream(engine, inner)

    return contract


def _dbt_resources(address: str) -> Dict[str, Any]:
    contract = _stream("dbt-athena", {})
    contract["builds"][0]["execution"] = {"runtime": {"resources": {"s3_data_dir": address}}}
    return contract


def _iceberg_property(address: str) -> Dict[str, Any]:
    contract = _contract("garden-store", fmt="iceberg")
    properties = {"write.data.path": address}
    contract["exposes"][0]["binding"]["icebergConfig"] = {"properties": properties}
    return contract


#: Where a build holds an address that its job writes to. The reader lists none of them.
IN_BUILDS = [
    ("spark", "stream", "checkpoint"),
    ("flink", "parameters", "flink", "deployment", "checkpointUri"),
    ("flink", "parameters", "flink", "deployment", "savepointUri"),
    ("flink", "parameters", "flink", "deployment", "haUri"),
    ("kafka-connect", "kafka-connect", "iceberg_catalog_overrides", "iceberg.catalog.warehouse"),
    ("debezium", "debezium", "server", "sink", "config", "warehouse"),
    ("meltano", "meltano", "target_config", "warehouse"),
]
#: Each field, the contract that names an address there, and how a message calls it.
FIELDS = {
    "warehouse": (_warehouse, "exposes[beds].binding.location.warehouse"),
    "path": (_path, "exposes[beds].binding.location.path"),
    "iceberg": (
        _iceberg_property,
        "exposes[beds].binding.icebergConfig.properties.write.data.path",
    ),
    "dbt": (_dbt_resources, "builds[stream].execution.runtime.resources.s3_data_dir"),
    **{
        path[-1]: (
            _in_a_build(engine, *path),
            f"builds[stream].properties.{'.'.join(path)}",
        )
        for engine, *path in IN_BUILDS
    },
}


def _confluent(bucket: str) -> Dict[str, Any]:
    contract = _contract(bucket)
    contract["exposes"][0]["binding"].update(platform="confluent", format="iceberg")
    # Snowflake makes a volume on the bucket only with the role it assumes.
    _location(contract)["iam_role_arn"] = f"arn:aws:iam::{ACCOUNT}:role/volume"
    return contract


@pytest.mark.parametrize("s3", [_S3(404), _S3(403, 200), _S3(403, 403, [])])
@pytest.mark.parametrize("field", sorted(FIELDS))
def test_a_missing_or_foreign_bucket_stops_the_run(field: str, s3: _S3) -> None:
    contract, name = FIELDS[field]
    with pytest.raises(CLIError) as refused:
        check_default_bucket(contract(HERE), writes=False, preview=False, clients=s3)
    said = json.dumps(refused.value.context)
    assert BUCKET in said and f"another bucket in {name}" in said
    check_default_bucket(contract(HERE), writes=True, preview=False, clients=_S3(200))


@pytest.mark.parametrize("scheme", ["S3", "s3a", "S3N"])
@pytest.mark.parametrize("field", ["path", "warehouse"])
def test_each_spelling_of_the_scheme_is_the_same_bucket(field: str, scheme: str) -> None:
    [use] = default_bucket_uses(FIELDS[field][0](f"{scheme}://{BUCKET}/garden/"))
    assert (use.account, use.field) == (ACCOUNT, FIELDS[field][1])


@pytest.mark.parametrize(
    "path",
    [
        ("airbyte", "airbyte", "destination_config", "s3_bucket_name"),
        ("kafka-connect", "kafka-connect", "sink_connector_config", "s3.bucket.name"),
    ],
)
def test_a_build_that_names_the_bucket_alone_is_asked_about(path: Any) -> None:
    engine, *keys = path
    contract = _in_a_build(engine, *keys)
    [use] = default_bucket_uses(contract(BUCKET))
    assert (use.account, use.built) == (ACCOUNT, True)
    assert use.field == f"builds[stream].properties.{'.'.join(keys)}"
    assert default_bucket_uses(contract(f"{BUCKET}-old")) == []


def test_an_address_in_a_list_and_a_build_without_outputs_count() -> None:
    contract = _stream("custom", {"targets": ["s3://garden-store/a/", HERE]})
    del contract["builds"][0]["outputs"]
    [use] = default_bucket_uses(contract)
    assert (use.expose, use.field) == ("beds", "builds[stream].properties.targets[1]")


def test_what_a_build_reads_is_not_asked_about() -> None:
    source = {"source": {"connection": {"uri": HERE}}, "sql": f"SELECT * FROM '{HERE}'"}
    assert default_bucket_uses(_stream("duckdb", source)) == []


def test_a_variable_is_filled_in_first(monkeypatch: pytest.MonkeyPatch) -> None:
    contract = _warehouse("{{ env.LAKE }}")
    assert default_bucket_uses(contract) == []
    monkeypatch.setenv("LAKE", HERE)
    assert [use.account for use in default_bucket_uses(contract)] == [ACCOUNT]


@pytest.mark.parametrize(
    "address",
    [
        "lake",
        "garden/beds/",
        "s3://garden-store/beds/",
        f"s3://{BUCKET}-old/beds/",
        f"s3://garden-store/{BUCKET}/",
        f"gs://{BUCKET}/garden/",
        f"abfss://{BUCKET}@garden.dfs.core.windows.net/beds/",
        f"s3://{OTHER}-fluid-data/garden/",  # another account's, named on purpose
        "",
    ],
)
@pytest.mark.parametrize("field", sorted(FIELDS))
def test_any_other_address_asks_nothing(field: str, address: str) -> None:
    s3 = _S3(404)
    check_default_bucket(FIELDS[field][0](address), writes=True, preview=False, clients=s3)
    assert s3.asked == []


@pytest.mark.parametrize(
    ("platform", "asked"),
    [
        ("confluent", True),
        ("snowflake", True),
        ("gcp", False),
        ("gcs", False),
        ("azure", False),
        ("local", False),
        ("postgres", False),
    ],
)
def test_the_bucket_of_another_platform_is_asked_about_where_it_is_in_s3(
    platform: str, asked: bool
) -> None:
    contract, s3 = _confluent(BUCKET), _S3(403, 200)
    contract["exposes"][0]["binding"]["platform"] = platform
    contract["builds"] = [{"id": "load", "engine": "dbt", "outputs": ["beds"]}]
    if asked:
        with pytest.raises(CLIError) as refused:
            check_default_bucket(contract, writes=False, preview=False, clients=s3)
        assert "exposes[beds].binding.location.bucket" in json.dumps(refused.value.context)
    else:
        check_default_bucket(contract, writes=True, preview=False, clients=s3)
        assert s3.asked == []


@pytest.mark.parametrize(("engine", "asked"), [("duckdb", False), ("sql", False), ("spark", True)])
def test_a_bucket_left_on_a_local_expose_counts_only_for_a_spark_stream(
    engine: str, asked: bool
) -> None:
    """An overlay that moves the expose to this machine leaves the bucket in the binding."""
    contract = _confluent(BUCKET)
    contract["exposes"][0]["binding"]["platform"] = "local"
    contract["builds"] = [{"id": "load", "engine": engine, "outputs": ["beds"]}]
    assert bool(default_bucket_uses(contract)) is asked
    contract["builds"][0]["outputs"] = ["seeds"]
    assert default_bucket_uses(contract) == []


@pytest.mark.parametrize("platform", ["confluent", "snowflake"])
@pytest.mark.parametrize("known", ["the account", "nothing"])
def test_what_an_apply_has_written_there_stops_when_nobody_can_tell(
    platform: str, known: str
) -> None:
    """No build is needed: Tableflow and Snowflake write once the table is applied."""
    contract, s3 = _confluent(BUCKET), _S3(403, 403, None)
    contract["exposes"][0]["binding"]["platform"] = platform
    if known == "nothing":
        s3.get_caller_identity = lambda: {}  # type: ignore[method-assign]
    with pytest.raises(CLIError) as refused:
        check_default_bucket(contract, writes=False, preview=False, clients=s3)
    said = json.dumps(refused.value.context)
    assert BUCKET in said and "s3:ListBucket" in said
    assert ("Sign in to AWS" in said) is (known == "nothing")
    assert "name another bucket in exposes[beds].binding.location.bucket" in said


@pytest.mark.parametrize(
    ("change", "asked"),
    [
        ({"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}, False),
        ({"icebergConfig": {"properties": {"external_volume": "GARDEN"}}}, False),
        ({"location": {"catalog": "glue"}}, False),
        ({"location": {"iam_role_arn": None}}, False),
        ({"location": {"bucket": None, "warehouse": HERE}}, True),
    ],
    ids=["snowflakes-own", "a-volume-of-yours", "in-glue", "no-role", "a-warehouse"],
)
def test_snowflake_writes_on_apply_only_to_a_volume_that_the_module_makes(
    change: Dict[str, Any], asked: bool
) -> None:
    contract, unknown = _confluent(BUCKET), _S3(403, 403, None)
    binding = contract["exposes"][0]["binding"]
    binding["platform"] = "snowflake"
    binding["location"].update(change.pop("location", {}))
    binding.update(change)
    assert [use.by_apply for use in default_bucket_uses(contract)] == [True] * asked
    if asked:
        with pytest.raises(CLIError):
            check_default_bucket(contract, writes=False, preview=False, clients=unknown)
        return
    check_default_bucket(contract, writes=False, preview=False, clients=unknown)
    contract["builds"] = [{"id": "load", "engine": "dbt", "outputs": ["beds"]}]
    assert [use.built for use in default_bucket_uses(contract)] == [True]


@pytest.mark.parametrize("builds", [[], [{"id": "load", "engine": "dbt", "outputs": ["beds"]}]])
def test_without_a_sign_in_only_a_run_that_writes_stops(
    builds: List[Dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    contract, s3 = {**_path(HERE), "builds": builds}, _S3(200)
    s3.get_caller_identity = lambda: {}  # type: ignore[method-assign]
    if builds:
        with pytest.raises(CLIError):
            check_default_bucket(contract, writes=False, builds=True, preview=False, clients=s3)
    else:
        check_default_bucket(contract, writes=False, builds=True, preview=False, clients=s3)
        said = " ".join(capsys.readouterr().out.split())
        assert said.count("Warning") == 1 and "Sign in to AWS" in said and BUCKET in said


def test_without_a_sign_in_each_bucket_keeps_its_own_name() -> None:
    contract, s3 = _contract(), _S3(200)
    seeds = json.loads(json.dumps(_path(f"s3://{OTHER}-fluid-data/seeds/")["exposes"][0]))
    contract["exposes"].append({**seeds, "exposeId": "seeds"})
    s3.get_caller_identity = lambda: {}  # type: ignore[method-assign]
    with pytest.raises(CLIError) as refused:
        check_default_bucket(contract, writes=True, preview=False, clients=s3)
    assert f"<account>-fluid-data, {OTHER}-fluid-data of exposes[beds]" in (
        refused.value.context["error"]
    )


@pytest.mark.parametrize("shared", [False, True])
def test_another_address_does_not_take_the_place_of_the_tables_bucket(
    shared: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The module asks for the bucket of the table, also where a path and a checkpoint of the same
    expose name another account's: one of those as the expose's only use would pass the check."""
    contract = _contract(BUCKET, **SHARED) if shared else _contract()
    before = _generate(tmp_path, contract, monkeypatch)
    build = {"id": "stream", "engine": "spark", "outputs": ["beds"]}
    build["properties"] = {"stream": {"checkpoint": f"s3://{OTHER}-fluid-data/garden/"}}
    contract["builds"] = [build]
    uses = default_bucket_uses(contract)
    assert [use.field for use in uses] == [None, FIELDS["checkpoint"][1]]

    from fluid_build.iac.default_bucket import add_module_check

    table = {"garden_beds_garden_beds": {"lifecycle": {}}}
    data: Dict[str, Any] = {}
    assert add_module_check(contract, "garden_beds", {"aws_glue_catalog_table": table}, data)
    [check] = table["garden_beds_garden_beds"]["lifecycle"]["precondition"]
    [was] = next(iter(before["resource"]["aws_glue_catalog_table"].values()))["lifecycle"][
        "precondition"
    ]
    assert check["condition"] == was["condition"] and OTHER not in str(check["condition"])


def test_an_address_alone_puts_nothing_into_the_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = json.dumps(_generate(tmp_path, _path(HERE), monkeypatch))
    assert "aws_s3_buckets" not in module and "precondition" not in module


@pytest.mark.parametrize("cloud", [None, "confluent"])
def test_an_apply_of_another_cloud_asks_for_its_own_tables(
    cloud: Optional[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tableflow writes into the bucket from the apply on."""
    contract = _confluent(BUCKET)
    location = _location(contract)
    location.update(
        environment_id="env-1",
        kafka_cluster_id="lkc-1",
        topic="beds",
        confluent_role_arn=f"arn:aws:iam::{ACCOUNT}:role/tableflow",
    )
    s3 = _S3(403, 200)
    named = ["--provider", cloud] if cloud else []
    assert _apply(tmp_path, contract, s3, monkeypatch, *MODES["amend"], *named) == 1
    assert s3.asked


@pytest.mark.parametrize(("cloud", "asks"), [("confluent", True), ("gcp", False)])
def test_a_plan_of_another_cloud_asks_for_its_own_tables(
    cloud: str, asks: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli import _apply_opentofu_engine as engine
    from fluid_build.cli import _default_bucket

    class Reached(Exception):
        pass

    def stop(*_args: Any, **_kwargs: Any) -> None:
        raise Reached

    s3 = _S3(403, 200)
    eng = SimpleNamespace(contract=_confluent(BUCKET), provider=cloud, target=None, env={})
    monkeypatch.setattr(_default_bucket, "_aws", s3)
    monkeypatch.setattr(engine, "_open_engine", lambda *_args, **_kwargs: eng)
    monkeypatch.setattr(engine, "_say_shell_region", lambda *_args: None)
    monkeypatch.setattr(engine, "reconcile_state_key", stop)
    with pytest.raises(Reached):
        engine._plan_with_opentofu(None, logging.getLogger(), eng.contract, tmp_path / "plan")
    assert bool(s3.asked) is asks


def test_an_apply_of_another_cloud_leaves_the_other_tables_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s3, contract = _S3(403, 200), _confluent("garden-store")
    _location(contract).update(
        environment_id="env-1",
        kafka_cluster_id="lkc-1",
        topic="beds",
        confluent_role_arn=f"arn:aws:iam::{ACCOUNT}:role/tableflow",
    )
    contract["exposes"].append(json.loads(json.dumps(_contract(BUCKET)["exposes"][0])))
    contract["exposes"][1]["exposeId"] = "seeds"
    with pytest.raises(pytest.fail.Exception, match="went on"):
        _apply(tmp_path, contract, s3, monkeypatch, *MODES["amend"], "--provider", "confluent")
    assert s3.asked == []


def _beside_tableflow() -> Dict[str, Any]:
    """A table on AWS in a bucket of its own, and a Tableflow table in the default one."""
    contract = _contract("garden-store")
    contract["exposes"].append(json.loads(json.dumps(_confluent(BUCKET)["exposes"][0])))
    contract["exposes"][1]["exposeId"] = "seeds"
    contract["exposes"][1]["binding"]["location"].update(
        environment_id="env-1",
        kafka_cluster_id="lkc-1",
        topic="seeds",
        confluent_role_arn=f"arn:aws:iam::{ACCOUNT}:role/tableflow",
    )
    return contract


@pytest.mark.parametrize(
    "s3", [_S3(404), _S3(403, 200), _S3(403, 403, None)], ids=["missing", "foreign", "unknown"]
)
def test_an_apply_of_aws_leaves_the_tables_of_another_cloud_alone(
    s3: _S3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = list(s3.asked)
    with pytest.raises(pytest.fail.Exception, match="went on"):
        _apply(tmp_path, _beside_tableflow(), s3, monkeypatch, "--provider", "aws")
    assert s3.asked == before


@pytest.mark.parametrize(("applied", "stops"), [(None, True), (["seeds"], True), (["beds"], False)])
def test_only_what_is_applied_is_written_by_the_apply(
    applied: Optional[List[str]], stops: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build mode asks about every table, and creates those of one cloud."""
    given: Dict[str, Any] = {"writes": False, "builds": True, "preview": False}
    given.update(applied=applied and frozenset(applied), clients=_S3(403, 403, None))
    if stops:
        with pytest.raises(CLIError):
            check_default_bucket(_beside_tableflow(), **given)
    else:
        check_default_bucket(_beside_tableflow(), **given)
        assert "cannot be told" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    ("contracts", "sessions", "used"),
    [(None, None, "us-east-1"), (None, "eu-west-1", None), ("eu-north-1", None, "eu-north-1")],
)
def test_the_account_is_asked_for_without_a_region_too(
    contracts: Optional[str], sessions: Optional[str], used: Optional[str], monkeypatch: Any
) -> None:
    """botocore makes no STS client without one, which read as a missing sign-in."""
    from fluid_build.cli import _default_bucket, _live_client

    session = SimpleNamespace(Session=lambda: SimpleNamespace(region_name=sessions))
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(session=session))
    monkeypatch.setattr(_live_client, "aws_client", lambda service, **given: given["region"])
    assert _default_bucket._aws("sts", contracts) == used
    assert _default_bucket._aws("s3", contracts) == contracts


def test_each_place_is_named_once_with_its_way_out() -> None:
    contract = _contract(builds=[{**SQL, "outputs": ["beds"]}])
    _location(contract)["path"] = HERE
    with pytest.raises(CLIError) as refused:
        check_default_bucket(contract, writes=True, preview=False, clients=_S3(404))
    error = refused.value.context["error"]
    assert "of exposes[beds], exposes[beds].binding.location.path does not exist" in error
    ways = " ".join(refused.value.context["remediation"])
    assert "name another bucket in binding.location.bucket" in ways
    assert "name another bucket in exposes[beds].binding.location.path" in ways
