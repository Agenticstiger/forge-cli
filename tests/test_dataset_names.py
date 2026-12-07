# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One dataset in every spelling gives one identity, and the lineage emitter names it as before."""

from __future__ import annotations

import pytest

from fluid_build import _dataset_names as names
from fluid_build.build_runners._lineage import _expose_dataset

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "location, expected",
    [
        ({"database": "DB", "schema": "SC", "table": "ORDERS"}, ("DB", "SC", "ORDERS")),
        ({"project": "p", "dataset": "d", "table": "t"}, ("p", "d", "t")),
        ({"catalog": "c", "schema": "s", "view": "v"}, ("c", "s", "v")),
        ({"topic": "events"}, (None, None, "events")),
        ({"path": "./out/orders.parquet"}, (None, None, None)),
        ({"database": "", "project": "p", "table": ""}, ("p", None, None)),
    ],
)
def test_the_parts_a_location_names_are_the_database_the_schema_and_the_table(location, expected):
    assert tuple(names.location_parts(location)) == expected


@pytest.mark.parametrize(
    "binding, namespace, name",
    [
        (
            {"platform": "snowflake", "location": {"database": "DB", "schema": "SC", "table": "T"}},
            "snowflake",
            "DB.SC.T",
        ),
        (
            {"platform": "gcp", "location": {"project": "p", "dataset": "d", "table": "t"}},
            "gcp",
            "p.d.t",
        ),
        (
            {"platform": "local", "location": {"path": "./out/o.parquet"}},
            "local",
            "./out/o.parquet",
        ),
        ({"platform": "kafka", "location": {"topic": "events"}}, "kafka", "events"),
        ({"location": {"table": "only"}}, "fluid", "only"),
        ({"platform": "aws", "location": {"bucket": "b", "path": "k"}}, "aws", "k"),
    ],
)
def test_the_lineage_emitter_names_a_dataset_as_it_always_did(binding, namespace, name):
    found = _expose_dataset({"exposeId": "x", "binding": binding})
    assert (found.namespace, found.name) == (namespace, name)


def test_the_lineage_emitter_falls_back_to_the_expose_id_and_to_nothing():
    assert _expose_dataset({"exposeId": "x", "binding": {"location": {}}}).name == "x"
    assert _expose_dataset({"binding": {"location": {}}}) is None
    assert _expose_dataset("not an expose") is None


@pytest.mark.parametrize(
    "one, other",
    [
        ("s3://Bucket/a/b.parquet", "s3a://bucket/a/b.parquet"),
        ("s3n://bucket/a/b.parquet", "S3://bucket//a/./b.parquet"),
        ("s3://bucket/a/dir/", "s3://bucket/a/dir"),
        ("gs://bucket/a/b", "https://storage.googleapis.com/bucket/a/b"),
        ("gs://bucket/a/b", "https://bucket.storage.googleapis.com/a/b"),
        ("s3://bucket/a/b", "https://s3.eu-west-1.amazonaws.com/bucket/a/b"),
        ("s3://bucket/a/b", "https://bucket.s3.amazonaws.com/a/b"),
    ],
)
def test_one_object_in_every_spelling_has_one_identity(one, other):
    assert names.object_identity(one) == names.object_identity(other) is not None


@pytest.mark.parametrize(
    "one, other",
    [
        ("s3://gym-prod/dues", "s3://gym-archive/dues"),
        ("s3://bucket/Dues", "s3://bucket/dues"),
        ("s3://bucket/dues", "gs://bucket/dues"),
        ("s3://bucket/a/b", "s3://bucket/a"),
    ],
)
def test_two_objects_have_two_identities(one, other):
    assert names.object_identity(one) != names.object_identity(other)


@pytest.mark.parametrize("text", ["d.csv", "/tmp/d.ndjson", "postgres://h/db", "file:///x"])
def test_a_text_that_is_not_an_object_has_none(text):
    assert names.object_identity(text) is None


def test_identifiers_fold_as_their_engine_folds_them():
    assert names.split_identifier('"public"."dues"', "postgres") == ("public", "dues")
    assert names.split_identifier("Public.Dues", "postgres") == ("public", "dues")
    assert names.split_identifier('"Dues"', "postgres") == ("Dues",)
    assert names.split_identifier("gym.public.dues", "snowflake") == ("GYM", "PUBLIC", "DUES")
    assert names.split_identifier('gym."dues"', "snowflake") == ("GYM", "dues")
    assert names.split_identifier('"a.b"."c""d"', "postgres") == ("a.b", 'c"d')
    assert names.split_identifier('"Dues"', "mysql") == ("dues",)
    assert names.split_identifier("", "postgres") == ()
    assert names.split_identifier("P.Gym.Dues", "bigquery") == ("P", "Gym", "Dues")


_PATH = "dues.parquet"


@pytest.mark.parametrize(
    "one, other",
    [
        ("gcs://depot/dues", "gs://depot/dues"),
        ("https://storage.googleapis.com/Depot/dues", "gs://depot/dues"),
        ("abfss://data@acct.dfs.core.windows.net/k", "abfs://data@acct.dfs.core.windows.net/k"),
        ("wasbs://data@acct.blob.core.windows.net/k", "wasb://data@acct.blob.core.windows.net/k"),
        ("https://acct.blob.core.windows.net/data/k", "wasbs://data@acct.blob.core.windows.net/k"),
        ("https://ACCT.dfs.core.windows.net/Data/k/", "abfss://data@acct.dfs.core.windows.net/k"),
    ],
)
def test_an_object_has_one_identity_in_every_scheme_and_host_it_is_named_by(one, other):
    assert names.object_identity(one) == names.object_identity(other) is not None


@pytest.mark.parametrize(
    "one, other",
    [
        ("abfss://data@acct.dfs.core.windows.net/k", "abfss://archive@acct.dfs.core.windows.net/k"),
        ("abfss://data@acct.dfs.core.windows.net/k", "abfss://data@other.dfs.core.windows.net/k"),
        ("abfss://data@acct.dfs.core.windows.net/K", "abfss://data@acct.dfs.core.windows.net/k"),
        ("https://acct.blob.core.windows.net/data/k", "https://acct.blob.core.windows.net/data/j"),
    ],
)
def test_two_azure_objects_have_two_identities(one, other):
    assert names.object_identity(one) != names.object_identity(other)


def test_a_bucket_and_a_path_that_is_a_url_name_no_object():
    assert names.bucket_url({"bucket": "b", "path": "s3://other/x"}, "aws") is None
    assert names.bucket_url({"bucket": "b", "path": _PATH}, "bigquery") == f"gs://b/{_PATH}"
    assert names.bucket_url({"bucket": "b", "path": _PATH}, "aws") == f"s3://b/{_PATH}"


def _first(location, platform):
    return names.table_identities(location, platform)[0]


def test_a_mapping_host_is_in_lower_case_whatever_the_form_it_is_written_in():
    mapping = {"host": "DB.Example", "database": "gym", "table": "dues"}
    url = names.database_identity("postgres", "db.example", None, "/gym", "public.dues")
    assert _first(mapping, "postgres") == url
    assert _first(mapping, "postgresql") == url
    assert _first(mapping, "pgvector") == url


def test_a_generic_table_is_its_host_and_its_parts_in_lower_case():
    mapping = {"host": "DB.Example", "database": "X", "schema": "Y", "table": "Z"}
    assert _first(mapping, "aws") == ("table", "db.example", "x", "y", "z")


def test_a_snowflake_account_is_in_lower_case():
    base = {"database": "GYM", "schema": "PUBLIC", "table": "DUES"}
    assert _first({"account": "ACME", **base}, "snowflake") == _first(
        {"account": "acme", **base}, "snowflake"
    )
    assert _first({"account": "acme", **base}, "snowflake") != _first(base, "snowflake")


def test_a_database_named_as_well_as_a_project_is_not_a_bigquery_table():
    mixed = {"project": "P", "dataset": "DS", "table": "T", "database": "D"}
    assert _first(mixed, "aws") == ("table", "", "d", "ds", "t")
    assert _first({"project": "P", "dataset": "DS", "table": "T"}, "aws") == (
        "table",
        "bigquery",
        "P",
        "DS",
        "T",
    )


def test_a_quoted_name_has_no_identity_without_its_platform():
    quoted = {"database": "GYM", "schema": "PUBLIC", "table": '"dues"'}
    assert len(names.table_identities(quoted, "snowflake")) == 1
    plain = {"database": "GYM", "schema": "PUBLIC", "table": "dues"}
    assert len(names.table_identities(plain, "snowflake")) == 2
    assert len(names.table_identities({"project": "p", "dataset": "d", "table": "t"}, "gcp")) == 1


def test_a_dotted_text_names_a_table_only_where_the_platform_says_it_is_one():
    assert names.text_table_identities("GYM.PUBLIC.DUES", "snowflake")
    assert names.text_table_identities("gym.public.dues", "postgres")
    assert names.text_table_identities("p.gym.dues", "gcp")
    assert names.text_table_identities("p.gym.dues", "bigquery")
    assert names.text_table_identities("dues.parquet", "gcp") == []
    assert names.text_table_identities("gym/dues.parquet", "snowflake") == []
    assert names.text_table_identities("s3://depot/dues", "snowflake") == []
    assert names.text_table_identities("gym.public.dues", "aws") == []


@pytest.mark.parametrize("port", [float("inf"), float("-inf"), float("nan"), [5432], {"a": 1}])
def test_a_port_that_is_not_a_number_names_no_port(port):
    location = {"table": "dues", "host": "db.example", "port": port, "database": "gym"}
    found = names.table_identities(location, "postgres")
    assert found and found[0][3] == names.DEFAULT_PORTS["postgres"]
