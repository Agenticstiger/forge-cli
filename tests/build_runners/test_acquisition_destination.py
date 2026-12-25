# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A DuckDB acquisition build lands where its expose is bound, or refuses.

The runner read the binding only for one stream with a ``location.path``. A bucket without a path,
a second stream, or a Snowflake table fell to ``out/<stream>.parquet`` on this machine with exit 0.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from fluid_build.build_runners._acquisition_destination import refused_destination
from fluid_build.build_runners.duckdb.runner import _object_store_uri, execute_duckdb_build

PRODUCT, BUILD = "library.loans", "ingest"
BUCKET = {"bucket": "shelf", "region": "eu-west-1"}
TABLE = {"database": "library", "table": "loans"}


def _expose(
    platform: Optional[str],
    location: Dict[str, Any],
    name: str = "loans",
    fmt: str = "parquet",
) -> Dict[str, Any]:
    binding: Dict[str, Any] = {"format": fmt, "location": location}
    if platform is not None:
        binding["platform"] = platform
    return {
        "exposeId": name,
        "kind": "table",
        "binding": binding,
        "contract": {"schema": [{"name": "id", "type": "bigint"}]},
    }


def _contract(tmp_path: Path, exposes: List[Dict[str, Any]], streams: List[str]) -> Dict[str, Any]:
    source = tmp_path / "loans.csv"
    source.write_text("id\n1\n2\n", encoding="utf-8")
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": "full_refresh",
                        "connection": {"uri": str(source)},
                        "reader": {"format": "csv"},
                        "streams": streams,
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": [e["exposeId"] for e in exposes],
            }
        ],
        "exposes": exposes,
    }


def _run(tmp_path: Path, contract: Dict[str, Any]) -> "tuple[int, Dict[str, Any]]":
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    (record,) = (tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs").glob("*.json")
    return rc, json.loads(record.read_text(encoding="utf-8"))


REFUSED = [
    pytest.param("aws", BUCKET, 1, "names no location.path", id="aws-bucket"),
    pytest.param("glue", {**BUCKET, **TABLE}, 1, "location.path: library/loans/", id="glue-table"),
    pytest.param("aws", TABLE, 1, "Add binding.location.bucket and", id="aws-table-only"),
    pytest.param("gcp", {"bucket": "shelf"}, 1, "names no location.path", id="gcs-bucket"),
    pytest.param("azure", {"bucket": "shelf"}, 1, "names no location.path", id="azure"),
    pytest.param("azure", TABLE, 1, "names no location.bucket", id="azure-table"),
    pytest.param("azure", {"path": "loans/"}, 1, "names no location.bucket", id="azure-path"),
    pytest.param("gcp", {"topic": "loans"}, 1, "or a BigQuery table", id="pubsub"),
    pytest.param("gcp", {"path": "loans/"}, 2, "names no location.bucket", id="gcp-path"),
    pytest.param("aws", {"stream": "loans"}, 1, "(location.stream), which", id="kinesis"),
    pytest.param("aws", {"workgroup": "shelf"}, 2, "(location.workgroup), which", id="redshift"),
    pytest.param("snowflake", TABLE, 1, "does not write", id="snowflake"),
    *(
        pytest.param(platform, location, streams, f"writes to {platform}, or bind", id=name)
        for name, platform, location, streams in (
            ("kafka", "kafka", {"topic": "loans"}, 1),
            ("confluent", "confluent", {"topic": "loans"}, 1),
            ("postgres", "postgres", TABLE, 1),
            ("postgres-path", "postgres", {"path": "./lake/loans.parquet"}, 2),
            ("pgvector", "pgvector", TABLE, 1),
            ("kubernetes", "kubernetes", {"namespace": "library"}, 1),
            ("other", "other", {"path": "./lake/loans.parquet"}, 1),
            ("nobody-knows-it", "shelfstore", {}, 1),
        )
    ),
    pytest.param("aws", {**BUCKET, "path": "loans/"}, 2, "reads 2 streams", id="aws-two-streams"),
    pytest.param("aws", {"path": "s3://shelf/loans/"}, 2, "reads 2 streams", id="uri-two-streams"),
    pytest.param(None, {"path": "gs://shelf/loans/"}, 2, "names a URI", id="uri-no-platform"),
    pytest.param(
        "aws", {"bucket": "{{ env.NO_SHELF }}", "path": "loans/"}, 1, "is not set", id="unset"
    ),
]


@pytest.mark.parametrize(("platform", "location", "streams", "says"), REFUSED)
def test_a_build_that_would_land_on_this_machine_is_refused(
    tmp_path, monkeypatch, platform, location, streams, says
):
    monkeypatch.delenv("NO_SHELF", raising=False)
    contract = _contract(
        tmp_path, [_expose(platform, location)], ["loans", "members", "fines"][:streams]
    )
    rc, record = _run(tmp_path, contract)
    assert rc != 0
    assert record["state"] == "failed"
    assert len(record["streams"]) == streams
    for stream in record["streams"]:
        assert stream["error"].startswith("destination: expose 'loans'")
        assert says in stream["error"]
    assert not list(tmp_path.rglob("*.parquet"))


@pytest.mark.parametrize(
    ("platform", "location", "streams"),
    [
        ("local", {}, 1),
        ("local", {}, 2),
        ("local", {"path": "./lake/loans.parquet"}, 2),
        (None, {"path": "./lake/loans.parquet"}, 2),
        ("aws", {"path": "./lake/loans.parquet"}, 1),
        ("aws", {"path": "./lake/loans.parquet"}, 2),
        ("aws", {"path": "./lake/loans.parquet", **TABLE}, 1),
        ("aws", {}, 1),
        ("duckdb", {}, 1),
    ],
)
def test_what_lands_on_this_machine_on_purpose_still_does(tmp_path, platform, location, streams):
    contract = _contract(tmp_path, [_expose(platform, location)], ["loans", "members"][:streams])
    rc, record = _run(tmp_path, contract)
    assert rc == 0, record
    assert len(list(tmp_path.rglob("*.parquet"))) == streams


def test_the_contract_discover_writes_lands_each_table(tmp_path):
    """One build with a stream and a local expose per table, each at ``./out/<table>``."""
    exposes = [
        _expose("local", {"path": f"./out/{name}.parquet"}, name) for name in ("loans", "members")
    ]
    rc, record = _run(tmp_path, _contract(tmp_path, exposes, ["loans", "members"]))
    assert rc == 0, record
    assert sorted(p.name for p in (tmp_path / "out").glob("*.parquet")) == [
        "loans.parquet",
        "members.parquet",
    ]


def test_every_output_counts_when_a_build_reads_several_streams():
    exposes = [
        _expose("local", {"path": "./out/loans.parquet"}),
        _expose("aws", {**BUCKET, "path": "members/"}, "members"),
    ]
    assert "expose 'members' is bound to aws" in refused_destination(exposes, 2)
    assert refused_destination(exposes, 1) == ""


BIGQUERY = {"project": "shelf-1", "dataset": "library", "table": "members"}
UNITY = {"catalog": "library", "schema": "public", "table": "members"}


@pytest.mark.parametrize(
    ("platform", "fmt", "location", "names"),
    [
        ("gcp", "bigquery_table", BIGQUERY, "a BigQuery table"),
        ("bigquery", "bigquery_table", BIGQUERY, "a BigQuery table"),
        ("databricks", "delta_table", UNITY, "a Databricks table"),
    ],
)
def test_a_second_output_with_a_load_of_its_own_is_refused(
    tmp_path, platform, fmt, location, names
):
    """The load looks at the first output, so the rows of this one stayed in ``out/``."""
    exposes = [_expose("local", {}), _expose(platform, location, "members", fmt)]
    rc, record = _run(tmp_path, _contract(tmp_path, exposes, ["loans", "members"]))
    assert rc != 0
    (error,) = {stream["error"] for stream in record["streams"]}
    assert error.startswith("destination: expose 'members'")
    assert f"loads one stream into {names}" in error
    assert not list(tmp_path.rglob("*.parquet"))
    assert refused_destination(exposes[1:], 1) == ""  # alone, its own load decides


@pytest.mark.parametrize("platform", ["pgvector", "kafka", "confluent"])
def test_a_further_output_that_another_stage_delivers_is_a_warning(tmp_path, caplog, platform):
    """As for an inline-SQL build. The same port as the first output is refused (``REFUSED``)."""
    port = _expose(platform, {"topic": "loans"}, "port")
    exposes = [_expose("local", {}), _expose("local", {}, "members"), port]
    with caplog.at_level("WARNING"):
        rc, record = _run(tmp_path, _contract(tmp_path, exposes, ["loans", "members"]))
    assert rc == 0, record
    assert len(list((tmp_path / "out").glob("*.parquet"))) == 2
    assert f"'port' is named in the build's outputs, but binds {platform}" in caplog.text

    assert f"writes to {platform}, or bind" in refused_destination([port, exposes[0]], 2)
    port["binding"]["location"] = {"path": "s3://shelf/loans/"}
    assert "reads 2 streams" in refused_destination(exposes, 2)


def test_a_further_output_on_another_platform_is_refused():
    exposes = [_expose("local", {}), _expose("postgres", TABLE, "members", "postgres_table")]
    assert "expose 'members' is bound to postgres" in refused_destination(exposes, 2)


def test_a_redshift_table_is_not_told_to_name_a_bucket_for_a_glue_table():
    expose = _expose("redshift", TABLE, fmt="redshift_table")
    assert "(format redshift_table), which a DuckDB" in refused_destination([expose], 1)
    # A file in a bucket is what Redshift reads through an external schema.
    expose["binding"]["location"] = {**TABLE, **BUCKET, "path": "loans/"}
    assert refused_destination([expose], 1) == ""


@pytest.mark.parametrize("location", [None, "s3", ["a"]])
def test_a_location_that_is_no_mapping_is_left_to_the_schema(location):
    assert refused_destination([{"exposeId": "x", "binding": {"location": location}}], 1) == ""
    assert refused_destination([{"exposeId": "x", "binding": location}], 2) == ""
    assert refused_destination([], 2) == ""


@pytest.mark.parametrize(
    ("platform", "uri"),
    [
        ("aws", "s3://shelf/loans/"),
        ("S3", "s3://shelf/loans/"),
        ("glue", "s3://shelf/loans/"),
        ("gcs", "gs://shelf/loans/"),
        ("azure", "azure://shelf/loans/"),
        ("local", None),
        ("", None),
    ],
)
def test_another_spelling_of_a_cloud_lands_in_its_bucket(platform, uri):
    """``platform: s3`` got its Glue table from the IaC, and its rows in ``./loans`` here."""
    assert _object_store_uri({"platform": platform}, {"bucket": "shelf"}, "loans") == uri
