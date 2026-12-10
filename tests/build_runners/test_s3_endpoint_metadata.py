# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract's ``connection.s3`` is checked the way the environment's endpoint is.

Every ``s3://bucket/key`` read on a connection with an endpoint is a GET to
``<endpoint>/<bucket>/<key>``, so the endpoint, the region and the addressing style decide which
host a signed request goes to. ``AWS_ENDPOINT_URL[_S3]`` was checked for a link-local or
cloud-metadata host already; the contract's own block was not. Loopback, private and named hosts
stay allowed: that is how MinIO, LocalStack and a compose service stand in for S3.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb import runner  # noqa: E402
from fluid_build.providers._object_store_policy import ObjectStoreNotAllowedError  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_ambient_aws_identity")]


class _Recorder:
    def __init__(self) -> None:
        self.statements: List[str] = []

    def execute(self, sql: str, *args: Any) -> None:
        self.statements.append(sql)


def _ctx(endpoint: Any) -> Any:
    block = {
        "endpoint": endpoint,
        "url_style": "path",
        "use_ssl": False,
        "key_id": "k",
        "secret": "s",
    }
    return SimpleNamespace(source=SimpleNamespace(connection=SimpleNamespace(raw={"s3": block})))


@pytest.mark.parametrize(
    "endpoint",
    [
        "169.254.169.254",
        "169.254.169.254:80",
        "169.254.170.2",
        "169.254.169.254.",
        "0xa9fea9fe",
        "2852039166",
        "[fd00:ec2::254]",
        "[fd00:ec2::254]:80",
        "fd00:ec2::254",
        "[::ffff:169.254.169.254]",
        "100.100.100.200",
        "100.100.100.200:80",
        "  169.254.169.254  ",
    ],
)
def test_a_metadata_endpoint_in_the_contract_is_refused_and_no_secret_is_made(endpoint) -> None:
    con = _Recorder()
    with pytest.raises(ObjectStoreNotAllowedError, match="link-local or cloud-metadata"):
        runner._apply_object_store_secret(con, _ctx(endpoint))
    assert con.statements == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "169%2e254%2e169%2e254",
        "%31%36%39.254.169.254",
        "u@169.254.169.254",
        "user:pw@169.254.169.254:80",
        "169.254.169.254/latest",
        "http://169.254.169.254",
        "http://169.254.169.254/latest",
        "https://minio:9000",
        "169.254.169.254:80:80",
        "169.254.169.254::",
        "169.254.169.254:80:",
        "2852039166:1:1",
        "127.0.0.1::9000",
        "[::ffff:0169.254.169.254]:80",
        "[::ffff:169.254.169.0254]",
        "[::ffff:00169.254.169.254]",
        "[64:ff9b::0169.254.169.254]",
        "[169.254.169.254]",
        "[2852039166]",
        "[]",
        "[::1",
        "[::1]x",
        "[not-an-address]",
        "127.0.0.1:9000/../x",
        "host name",
        "host\tname",
        "host\nname",
        "169\u3002254\u3002169\u3002254",
        "evil.example\\@169.254.169.254",
        "[fd00:ec2::254",
        "minio:99999999",
        "-minio",
        "ftp://minio",
        "http://",
        "?s3_endpoint=x",
    ],
)
def test_an_endpoint_that_is_not_a_plain_host_is_refused(endpoint) -> None:
    con = _Recorder()
    with pytest.raises(ObjectStoreNotAllowedError, match="not a plain host name or address"):
        runner._apply_object_store_secret(con, _ctx(endpoint))
    assert con.statements == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "127.0.0.1:9000",
        "localhost:4566",
        "[::1]:9000",
        "10.0.0.5:9000",
        "192.168.1.20",
        "minio:9000",
        "my_minio:9000",
        "_minio",
        "minio_:9000",
        "9minio:9000",
        "minio.internal:9000/",
        "0.0.0.0:9000",
        "host.docker.internal:4566",
        "s3.eu-north-1.amazonaws.com",
        "",
        None,
    ],
)
def test_an_object_store_endpoint_stays_allowed(endpoint) -> None:
    con = _Recorder()
    runner._apply_object_store_secret(con, _ctx(endpoint))
    assert len(con.statements) == 1 and con.statements[0].startswith("CREATE OR REPLACE SECRET")


_WITH_USERINFO = ["http://user:" + "hunter2" + "@169.254.169.254", "u:" + "hunter2" + "@10.0.0.1"]


@pytest.mark.parametrize("endpoint", _WITH_USERINFO)
def test_the_refusal_does_not_echo_the_endpoint(endpoint) -> None:
    with pytest.raises(ObjectStoreNotAllowedError) as caught:
        runner._apply_object_store_secret(_Recorder(), _ctx(endpoint))
    text = f"{caught.value.what} {caught.value.why} {caught.value.fix}"
    assert "hunter2" not in text


def _region_ctx(region: Any) -> Any:
    block = {"region": region, "key_id": "k", "secret": "s"}
    return SimpleNamespace(source=SimpleNamespace(connection=SimpleNamespace(raw={"s3": block})))


@pytest.mark.parametrize(
    "region",
    [
        "x@169.254.169.254/a",
        "x.attacker.example/",
        "eu-north-1.evil.example",
        "eu north",
        "eu-north-1/",
        "%65u-north-1",
        "a" * 65,
        "eu-north-1\n",
        7,
    ],
)
def test_a_region_that_could_move_the_host_is_refused(region) -> None:
    con = _Recorder()
    with pytest.raises(ObjectStoreNotAllowedError, match="not a plain region name"):
        runner._apply_object_store_secret(con, _region_ctx(region))
    assert con.statements == []
    with pytest.raises(ObjectStoreNotAllowedError, match="not a plain region name"):
        runner.create_s3_secret(con, region=region)  # type: ignore[arg-type]
    assert con.statements == []


@pytest.mark.parametrize(
    "region", ["eu-north-1", "us-gov-west-1", "us-iso-east-1", "cn-north-1", "local"]
)
def test_a_region_name_is_accepted(region) -> None:
    con = _Recorder()
    runner._apply_object_store_secret(con, _region_ctx(region))
    runner.create_s3_secret(con, region=region)
    assert len(con.statements) == 2


def test_the_listing_connection_refuses_it_too() -> None:
    """The partition listing authenticates through the same function."""
    from fluid_build.providers._s3_listing import list_s3_pattern

    ctx = _ctx("169.254.169.254")

    def authenticate(listing: Any) -> None:
        runner._apply_object_store_secret(listing, ctx)

    with pytest.raises(ObjectStoreNotAllowedError):
        list_s3_pattern("s3://lake/p/*.parquet", authenticate=authenticate)

    with pytest.raises(ObjectStoreNotAllowedError, match="not a plain region name"):
        list_s3_pattern("s3://lake/p/*.parquet", region="x@127.0.0.1:1/a")


@pytest.mark.parametrize(
    "endpoint", [2852039166, 0xA9FEA9FE, 2130706433, 169.254, True, ["a"], {"h": 1}]
)
def test_an_endpoint_that_is_not_text_is_refused(endpoint) -> None:
    """YAML reads ``endpoint: 2852039166`` as an integer, which DuckDB reads as an address."""
    con = _Recorder()
    with pytest.raises(ObjectStoreNotAllowedError, match="not a plain host name or address"):
        runner._apply_object_store_secret(con, _ctx(endpoint))
    assert con.statements == []


def _block(**kw: Any) -> Any:
    block = {"key_id": "k", "secret": "s", **kw}
    return SimpleNamespace(source=SimpleNamespace(connection=SimpleNamespace(raw={"s3": block})))


@pytest.mark.parametrize("style", ["vhost", "VHOST", "Vhost"])
def test_virtual_host_addressing_on_a_custom_endpoint_is_refused(style) -> None:
    """With vhost the host is ``<bucket>.<endpoint>``: bucket 169.254.169.254 under ``nip.io``
    is the metadata address, past the check of the endpoint host."""
    con = _Recorder()
    with pytest.raises(ObjectStoreNotAllowedError, match="vhost on an endpoint that is not AWS"):
        runner._apply_object_store_secret(con, _block(endpoint="nip.io", url_style=style))
    assert con.statements == []


@pytest.mark.parametrize("style", ["bogus", "", 3, ["path"]])
def test_an_unknown_url_style_is_refused(style) -> None:
    with pytest.raises(ObjectStoreNotAllowedError, match="url_style is not path or vhost"):
        runner._apply_object_store_secret(
            _Recorder(), _block(endpoint="minio:9000", url_style=style)
        )


def test_a_custom_endpoint_without_a_style_is_addressed_by_path() -> None:
    con = _Recorder()
    runner._apply_object_store_secret(con, _block(endpoint="nip.io:9000"))
    [sql] = con.statements
    assert "URL_STYLE 'path'" in sql and "ENDPOINT 'nip.io:9000'" in sql


@pytest.mark.parametrize("style", ["path", "PATH", "Path", "pAtH"])
def test_an_explicit_path_style_is_kept_and_rendered_as_duckdb_reads_it(style) -> None:
    """DuckDB reads the style case-sensitively: ``PATH`` would drop the bucket from the path."""
    con = _Recorder()
    runner._apply_object_store_secret(con, _block(endpoint="minio:9000", url_style=style))
    [sql] = con.statements
    assert sql.count("URL_STYLE") == 1 and "URL_STYLE 'path'" in sql


@pytest.mark.parametrize(
    "endpoint",
    ["s3.eu-north-1.amazonaws.com", "s3.cn-north-1.amazonaws.com.cn", "s3.amazonaws.com."],
)
def test_aws_endpoints_keep_virtual_host_addressing(endpoint) -> None:
    con = _Recorder()
    runner._apply_object_store_secret(con, _block(endpoint=endpoint, url_style="VHost"))
    [sql] = con.statements
    assert "URL_STYLE 'vhost'" in sql and sql.count("URL_STYLE") == 1


def test_no_endpoint_keeps_the_given_style() -> None:
    con = _Recorder()
    runner._apply_object_store_secret(con, _block(url_style="vhost"))
    [sql] = con.statements
    assert "URL_STYLE 'vhost'" in sql


def _azure(**kw: Any) -> Any:
    return SimpleNamespace(
        source=SimpleNamespace(
            connection=SimpleNamespace(raw={"azure": {"account_name": "x", **kw}})
        )
    )


@pytest.mark.parametrize(
    "name", ["127.0.0.1:9/#", "a.b", "ab", "A" * 3, "x" * 25, "acct%2e", 5, ""]
)
def test_an_azure_account_name_that_moves_the_host_is_refused(name) -> None:
    ctx = _azure(account_name=name)
    with pytest.raises(ObjectStoreNotAllowedError, match="not a storage account name"):
        runner._apply_object_store_secret(_Recorder(), ctx)


def test_an_azure_account_name_is_accepted() -> None:
    con = _Recorder()
    runner._apply_object_store_secret(con, _azure(account_name="mystorage01"))
    assert len(con.statements) == 1
