# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""forge lists the objects it names on a connection of its own.

DuckDB 1.5.x reads ``*`` in an S3 URL literally on the connections that run contract SQL (the
sandbox turns ``s3_url_compatibility_mode`` on there), so a listing run on one of them found
nothing. These tests hold the listing helper to what it promises on every supported DuckDB:
it lists what is stored, takes only a pattern forge could have built, runs under the operator's
bucket allow list, and closes its connection.
"""

from __future__ import annotations

from typing import Any, List

import pytest

pytest.importorskip("duckdb")

from fluid_build.providers import _s3_listing  # noqa: E402
from fluid_build.providers._s3_listing import (  # noqa: E402
    S3ListingError,
    list_s3_pattern,
    refuse_unreadable_names,
)

from . import _duckdb_moto  # noqa: E402

pytestmark = pytest.mark.unit

BUCKET = "listing-lake"


@pytest.mark.parametrize(
    "pattern",
    [
        "/local/dir/*.parquet",
        "gs://b/p/*.parquet",
        "s3://",
        "s3://lake*-x/p/*.parquet",
        "s3://lake",
        "s3:///p/*.parquet",
        "s3://b/p?s3_endpoint=evil/*.parquet",
        "s3://b/p#frag/*.parquet",
        "s3://b/p[1]/*.parquet",
        "s3://b/{a,b}/*.parquet",
        "s3://b/p\\q/*.parquet",
        "s3://b/p/*.parquet?s3_endpoint=evil",
        "s3://b/p/*.parquet#x",
        "s3://b/p/*[ab].parquet",
        "s3://b/p/*.parquet;DROP",
        "s3://b/p/*.par quet",
        "s3://b/p/*\n",
    ],
)
def test_a_pattern_forge_could_not_have_built_is_refused_before_a_connection(
    pattern: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    def no_connection(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a refused pattern must not open a connection")

    monkeypatch.setattr(duckdb, "connect", no_connection)
    with pytest.raises(S3ListingError):
        list_s3_pattern(pattern)


def test_a_bucket_off_the_operators_list_is_refused_before_a_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import duckdb

    from fluid_build.providers._object_store_policy import ObjectStoreNotAllowedError

    monkeypatch.setenv("FLUID_OBJECT_STORE_ALLOWLIST", "s3://some-other-lake")
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: pytest.fail("connected"))
    with pytest.raises(ObjectStoreNotAllowedError):
        list_s3_pattern(f"s3://{BUCKET}/p/*.parquet")


@pytest.fixture
def moto_s3(monkeypatch):
    for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, BUCKET):
        yield endpoint, s3
        # moto's state is the process's, not the server's: leave the bucket as found.
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
            for obj in page.get("Contents", []):
                s3.delete_object(Bucket=BUCKET, Key=obj["Key"])


def _put(s3: Any, *keys: str) -> None:
    for key in keys:
        s3.put_object(Bucket=BUCKET, Key=key, Body=b"x")


def _authenticate(endpoint: str):
    from fluid_build.build_runners.duckdb.runner import _build_create_secret

    sql = _build_create_secret("s3", _duckdb_moto.duckdb_secret(endpoint))
    assert sql is not None
    return lambda con: con.execute(sql)


@pytest.mark.emulated
def test_the_objects_under_a_prefix_are_listed_and_nothing_else(moto_s3) -> None:
    endpoint, s3 = moto_s3
    _put(
        s3,
        "silver/orders/a.parquet",
        "silver/orders/b.parquet",
        "silver/orders/_SUCCESS",
        "silver/orders/sub/c.parquet",
        "silver/other/d.parquet",
    )
    got = list_s3_pattern(
        f"s3://{BUCKET}/silver/orders/*.parquet", authenticate=_authenticate(endpoint)
    )
    assert got == [
        f"s3://{BUCKET}/silver/orders/a.parquet",
        f"s3://{BUCKET}/silver/orders/b.parquet",
    ]


@pytest.mark.emulated
def test_a_hive_layout_is_listed_by_its_keys(moto_s3) -> None:
    endpoint, s3 = moto_s3
    _put(
        s3,
        "t/order_date=2024-01-05/region=eu/x_0.parquet",
        "t/order_date=2024-01-05/region=us/x_0.parquet",
        "t/order_date=2024-01-06/other=1/x_0.parquet",
        "t/x_0.parquet",
    )
    got = list_s3_pattern(
        f"s3://{BUCKET}/t/order_date=*/region=*/*.parquet", authenticate=_authenticate(endpoint)
    )
    assert got == [
        f"s3://{BUCKET}/t/order_date=2024-01-05/region=eu/x_0.parquet",
        f"s3://{BUCKET}/t/order_date=2024-01-05/region=us/x_0.parquet",
    ]


@pytest.mark.emulated
def test_a_prefix_with_nothing_under_it_lists_empty(moto_s3) -> None:
    endpoint, _ = moto_s3
    assert (
        list_s3_pattern(f"s3://{BUCKET}/none/*.parquet", authenticate=_authenticate(endpoint)) == []
    )


@pytest.mark.emulated
def test_the_ambient_credential_chain_and_endpoint_list_too(moto_s3, monkeypatch) -> None:
    endpoint, s3 = moto_s3
    _put(s3, "chain/a.parquet")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _duckdb_moto.DUMMY_KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _duckdb_moto.DUMMY_KEY)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assert list_s3_pattern(f"s3://{BUCKET}/chain/*.parquet", region="us-east-1") == [
        f"s3://{BUCKET}/chain/a.parquet"
    ]


@pytest.mark.emulated
def test_the_listing_connection_is_closed_and_runs_one_statement(moto_s3, monkeypatch) -> None:
    import duckdb

    endpoint, s3 = moto_s3
    _put(s3, "one/a.parquet")
    opened: List[Any] = []
    seen: List[str] = []
    real = duckdb.connect

    class Spy:
        def __init__(self, con: Any) -> None:
            self.con = con

        def execute(self, sql: str, *args: Any) -> Any:
            seen.append(sql)
            return self.con.execute(sql, *args)

        def close(self) -> None:
            self.con.close()

        def __getattr__(self, name: str) -> Any:
            return getattr(self.con, name)

    def connect(*args: Any, **kwargs: Any) -> Spy:
        spy = Spy(real(*args, **kwargs))
        opened.append(spy)
        return spy

    monkeypatch.setattr(duckdb, "connect", connect)
    list_s3_pattern(f"s3://{BUCKET}/one/*.parquet", authenticate=_authenticate(endpoint))
    [spy] = opened
    with pytest.raises(duckdb.Error):
        spy.con.execute("SELECT 1")
    listings = [sql for sql in seen if "glob(" in sql]
    assert len(listings) == 1 and listings[0].startswith("SELECT file FROM glob(")
    assert not any("s3_url_compatibility_mode = true" in sql for sql in seen)
    assert any("lock_configuration = true" in sql for sql in seen), "the sandbox locks it"
    assert not any("s3_url_compatibility_mode" in sql for sql in seen)


@pytest.mark.emulated
def test_a_prefix_with_more_objects_than_the_cap_is_refused(moto_s3, monkeypatch) -> None:
    endpoint, s3 = moto_s3
    _put(s3, "cap/a.parquet", "cap/b.parquet")
    monkeypatch.setattr(_s3_listing, "MAX_LISTED", 1)
    with pytest.raises(S3ListingError, match="narrow the prefix"):
        list_s3_pattern(f"s3://{BUCKET}/cap/*.parquet", authenticate=_authenticate(endpoint))


@pytest.mark.parametrize(
    "name",
    ["s3://b/p/a*.parquet", "s3://b/p/a?.parquet", "s3://b/p/[a].parquet", "s3://b/p/a\nb.parquet"],
)
def test_an_object_named_like_a_pattern_is_not_handed_to_a_reader(name: str) -> None:
    with pytest.raises(S3ListingError, match="rename it"):
        refuse_unreadable_names(["s3://b/p/ok.parquet", name])
    assert refuse_unreadable_names(["s3://b/p/order_date=2024-01-05/x_0.parquet"]) == [
        "s3://b/p/order_date=2024-01-05/x_0.parquet"
    ]


@pytest.mark.emulated
def test_an_upper_case_scheme_lists_like_a_lower_case_one(moto_s3) -> None:
    endpoint, s3 = moto_s3
    _put(s3, "case/a.parquet")
    assert list_s3_pattern(
        f"S3://{BUCKET}/case/*.parquet", authenticate=_authenticate(endpoint)
    ) == [f"s3://{BUCKET}/case/a.parquet"]
