# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The duckdb runner lands a partitioned Glue table in the Hive layout Glue reads.

A Glue table with ``partition_keys`` reads its rows only under
``<location>/<key>=<value>/``. The runner wrote one file directly under the location,
which no partition holds, so it now writes ``COPY ... PARTITION_BY`` into the
location instead: a full refresh replaces each partition it writes, an
``incremental_append`` run adds files, and the shapes a directory of files cannot
take (a late-arrival split, dedup or merge, a stream landing elsewhere) are refused
before anything is written.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import (  # noqa: E402
    PartitionedWrite,
    _build_copy_destination,
    _landed_relation,
    execute_duckdb_build,
)

from . import _duckdb_moto  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_ambient_aws_identity")]

PRODUCT = "sales.orders"
BUILD = "land"
ROWS = [
    ("o1", "2024-01-05", "eu", "10"),
    ("o2", "2024-01-05", "us", "20"),
    ("o3", "2024-01-06", "eu", "30"),
]


def _source(tmp_path: Path, rows=ROWS) -> Path:
    lines = ["id,order_date,region,amount"] + [",".join(r) for r in rows]
    path = tmp_path / "orders.csv"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _contract(
    tmp_path: Path,
    *,
    location: Optional[Dict[str, Any]] = None,
    mode: str = "full_refresh",
    streams: Optional[List[str]] = None,
    source_extra: Optional[Dict[str, Any]] = None,
    connection_extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    connection: Dict[str, Any] = {"uri": str(_source(tmp_path))}
    connection.update(connection_extra or {})
    source: Dict[str, Any] = {
        "kind": "filesystem",
        "mode": mode,
        "connection": connection,
        "reader": {"format": "csv"},
        "streams": streams or ["orders"],
    }
    source.update(source_extra or {})
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Orders",
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {"source": source, "sink": {"format": "parquet"}},
                "outputs": ["orders"],
            }
        ],
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": location
                    or {
                        "path": "./lake/orders",
                        "database": "sales",
                        "table": "orders",
                        "partitionBy": ["order_date", "region"],
                    },
                },
                "contract": {
                    "schema": [
                        {"name": "id", "type": "string"},
                        {"name": "order_date", "type": "date"},
                        {"name": "region", "type": "string"},
                        {"name": "amount", "type": "bigint"},
                    ]
                },
            }
        ],
    }


def _run(tmp_path: Path, contract: Dict[str, Any]):
    runs = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs"
    before = set(runs.glob("*.json")) if runs.is_dir() else set()
    rc = execute_duckdb_build(contract["builds"][0], contract, tmp_path)
    (written,) = set(runs.glob("*.json")) - before
    return rc, json.loads(written.read_text(encoding="utf-8"))


def _files(root: Path) -> List[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*.parquet"))


def _rows(root: Path):
    con = duckdb.connect()
    try:
        return con.execute(
            f"SELECT id, CAST(order_date AS VARCHAR), region, amount FROM read_parquet("
            f"'{root}/**/*.parquet', hive_partitioning = true) ORDER BY id"
        ).fetchall()
    finally:
        con.close()


def _columns_in_files(root: Path) -> List[str]:
    con = duckdb.connect()
    try:
        first = _files(root)[0]
        return [
            row[0]
            for row in con.execute(
                f"DESCRIBE SELECT * FROM read_parquet('{root / first}', hive_partitioning = false)"
            ).fetchall()
        ]
    finally:
        con.close()


# ── The COPY ────────────────────────────────────────────────────────────


def test_an_unpartitioned_copy_is_written_as_before():
    assert _build_copy_destination("/x/o.parquet", "parquet") == (
        "COPY ({select}) TO '/x/o.parquet' (FORMAT 'parquet')"
    )


def test_a_full_refresh_copy_rewrites_each_partition_under_one_name():
    assert _build_copy_destination(
        "s3://b/p", "parquet", PartitionedWrite(("order_date", "region"), file_stem="orders")
    ).replace("{select}", "S", 1) == (
        "COPY (S) TO 's3://b/p' (FORMAT 'parquet', PARTITION_BY (\"order_date\", \"region\"), "
        "OVERWRITE_OR_IGNORE, FILENAME_PATTERN 'orders_{i}')"
    )


def test_an_append_copy_gives_each_file_a_new_name():
    assert _build_copy_destination(
        "s3://b/p", "csv", PartitionedWrite(("region",), append=True)
    ) == (
        "COPY ({select}) TO 's3://b/p' "
        "(FORMAT 'csv', HEADER, PARTITION_BY (\"region\"), APPEND, RETURN_FILES)"
    )


def test_braces_in_the_path_reach_the_copy_as_written(tmp_path):
    """The select is put in with ``replace``: a ``{`` in the path is not a format field."""
    path = tmp_path / "lake" / "a{b}"
    assert f"TO '{path}'" in _build_copy_destination(str(path), "parquet")
    location = {
        "path": "./lake/{orders}",
        "database": "sales",
        "table": "orders",
        "partitionBy": ["region"],
    }
    rc, record = _run(tmp_path, _contract(tmp_path, location=location))
    assert rc == 0, record
    assert (tmp_path / "lake" / "{orders}" / "region=eu" / "orders_0.parquet").is_file()


def test_a_key_named_like_a_sql_keyword_lands(tmp_path):
    location = {
        "path": "./lake/orders",
        "database": "sales",
        "table": "orders",
        "partitionBy": ["order"],
    }
    contract = _contract(tmp_path, location=location)
    contract["exposes"][0]["contract"]["schema"].append({"name": "order", "type": "string"})
    source = tmp_path / "orders.csv"
    source.write_text("id,order\no1,first\n", encoding="utf-8")
    contract["builds"][0]["properties"]["source"]["connection"]["uri"] = str(source)
    assert execute_duckdb_build(contract["builds"][0], contract, tmp_path) == 0
    assert (tmp_path / "lake" / "orders" / "order=first" / "orders_0.parquet").is_file()


def test_a_partition_key_that_is_not_an_identifier_is_refused():
    with pytest.raises(ValueError):
        _build_copy_destination("s3://b/p", "parquet", PartitionedWrite(("region; DROP",)))


def test_the_landed_relation_reads_the_partition_paths_back():
    assert _landed_relation("s3://b/p/", "read_parquet", ("region",)) == (
        "read_parquet('s3://b/p/region=*/*.parquet', hive_partitioning = true)"
    )
    assert _landed_relation("/x/o.parquet", "read_parquet", ()) == "read_parquet('/x/o.parquet')"


# ── A real run ──────────────────────────────────────────────────────────


def test_the_rows_land_in_the_hive_layout_without_the_key_columns(tmp_path):
    rc, record = _run(tmp_path, _contract(tmp_path))
    assert rc == 0, record
    root = tmp_path / "lake" / "orders"
    assert _files(root) == [
        "order_date=2024-01-05/region=eu/orders_0.parquet",
        "order_date=2024-01-05/region=us/orders_0.parquet",
        "order_date=2024-01-06/region=eu/orders_0.parquet",
    ]
    assert _columns_in_files(root) == ["id", "amount"]
    assert _rows(root) == [
        ("o1", "2024-01-05", "eu", 10),
        ("o2", "2024-01-05", "us", 20),
        ("o3", "2024-01-06", "eu", 30),
    ]
    assert record["records_total"] == 3


def test_a_second_full_refresh_replaces_the_partitions_it_writes(tmp_path):
    contract = _contract(tmp_path)
    assert _run(tmp_path, contract)[0] == 0
    _source(tmp_path, rows=[("o1", "2024-01-05", "eu", "11")])
    assert _run(tmp_path, contract)[0] == 0
    rows = _rows(tmp_path / "lake" / "orders")
    # eu/2024-01-05 is replaced; the partitions the run did not write are kept.
    assert rows == [
        ("o1", "2024-01-05", "eu", 11),
        ("o2", "2024-01-05", "us", 20),
        ("o3", "2024-01-06", "eu", 30),
    ]


def test_incremental_append_adds_files_and_reads_its_cursor_across_partitions(tmp_path):
    contract = _contract(
        tmp_path, mode="incremental_append", source_extra={"cursor_field": "amount"}
    )
    assert _run(tmp_path, contract)[0] == 0
    _source(tmp_path, rows=[("o4", "2024-01-06", "eu", "40")])
    rc, record = _run(tmp_path, contract)
    assert rc == 0, record
    root = tmp_path / "lake" / "orders"
    assert [r[0] for r in _rows(root)] == ["o1", "o2", "o3", "o4"]
    assert len(_files(root)) == 4


@pytest.mark.parametrize("version", ["0.7.7", "0.8.0-preview.1"])
@pytest.mark.parametrize("folder", ["orders#1", "{orders}", "orders ü", "bücher/日本"])
def test_a_folder_whose_name_looks_like_a_pattern_keeps_its_position(tmp_path, folder, version):
    """The files of a run were given to the reader by name, which takes a name for a pattern: the
    run failed after its rows had landed, and the next one brought them again."""
    path = {"path": f"lake/{folder}", "database": "sales", "table": "orders"}
    contract = _contract(
        tmp_path,
        mode="incremental_append",
        source_extra={"cursor_field": "amount"},
        location={**path, "partitionBy": ["order_date", "region"]},
    )
    contract["fluidVersion"] = version
    rows = list(ROWS)
    for number, region in ((4, "eu"), (5, "a b"), (6, "x#y"), (7, "{z}"), (8, "ü%")):
        _source(tmp_path, rows=rows)
        rc, record = _run(tmp_path, contract)
        assert rc == 0, record
        rows.append((f"o{number}", "2024-01-06", region, str(number * 10)))
    _source(tmp_path, rows=rows)
    for _ in range(2):
        assert _run(tmp_path, contract)[0] == 0
    cursor = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "cursors" / "orders.json"
    assert json.loads(cursor.read_text(encoding="utf-8"))["value"] == "80"
    # A folder lies below the one of its key, whatever the value is: eight rows, a file for each.
    assert len(_files(tmp_path / "lake" / folder)) == 8
    assert len(_files(tmp_path / "lake")) == 8  # and none in a folder beside it


@pytest.mark.parametrize(
    "folder", ["orders ü", "cafè", "日本", "bücher", "Bücher/orders", "orders"]
)
def test_a_folder_named_with_any_letter_gets_its_partitions(tmp_path, folder):
    """DuckDB before 2.0 takes a letter outside of ASCII off the end of the name, and wrote the
    partitions of ``orders ü`` into ``orders ``, where nothing read them."""
    path = {"path": f"lake/{folder}", "database": "sales", "table": "orders"}
    contract = _contract(tmp_path, location={**path, "partitionBy": ["order_date", "region"]})
    for _ in range(2):  # a full refresh replaces the files of the one before
        rc, record = _run(tmp_path, contract)
        assert rc == 0, record
    assert len(_files(tmp_path / "lake" / folder)) == 3
    assert len(_files(tmp_path / "lake")) == 3
    assert [row[0] for row in _rows(tmp_path / "lake" / folder)] == ["o1", "o2", "o3"]


@pytest.mark.parametrize(
    "path, cut",
    [
        ("s3://lake/silver/orders ü", True),
        ("s3://lake/silver/orders ü/", True),
        ("s3://lake/日本", True),
        ("s3://lake/bücher", False),
        ("s3://lake/Bücher/orders/", False),
        ("s3://lake/orders", False),
    ],
)
def test_a_bucket_path_is_refused_only_where_duckdb_cuts_its_name(monkeypatch, path, cut):
    from fluid_build.build_runners.duckdb import runner
    from fluid_build.providers import _duckdb_sandbox

    monkeypatch.setattr(_duckdb_sandbox, "duckdb_version", lambda _duckdb: (1, 5, 6))
    said = runner._cut_by_duckdb(path)
    assert ("whose name ends in a letter such as ü" in said) is cut
    monkeypatch.setattr(_duckdb_sandbox, "duckdb_version", lambda _duckdb: (2, 0, 0))
    assert runner._cut_by_duckdb(path) == ""


@pytest.mark.parametrize(
    "shape, says",
    [
        (
            {"mode": "incremental_dedup", "source_extra": {"cursor_field": "amount"}},
            "incremental_dedup",
        ),
        (
            {
                "source_extra": {
                    "watermark": {"strategy": "high_water_mark", "allowedLateness": "PT1H"}
                }
            },
            "late-arrival split",
        ),
        ({"streams": ["orders", "refunds"]}, "outside its location"),
    ],
)
def test_a_shape_a_directory_of_files_cannot_take_is_refused_before_it_writes(
    tmp_path, shape, says
):
    rc, record = _run(tmp_path, _contract(tmp_path, **shape))
    assert rc != 0
    text = json.dumps(record)
    assert "partitioned table: expose 'orders' is a Glue table partitioned by" in text
    assert says in text
    assert not (tmp_path / "lake").exists()


def test_an_unpartitioned_aws_table_still_lands_one_file(tmp_path):
    location = {"path": "./lake/orders.parquet", "database": "sales", "table": "orders"}
    rc, record = _run(tmp_path, _contract(tmp_path, location=location))
    assert rc == 0, record
    assert (tmp_path / "lake" / "orders.parquet").is_file()


# ── S3 (moto) ───────────────────────────────────────────────────────────


@pytest.fixture
def moto_s3(monkeypatch):
    for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, "orders-partition-lake"):
        yield endpoint, s3
        _empty_bucket(
            s3, "orders-partition-lake"
        )  # moto's state is the process's, not the server's


@pytest.mark.emulated
def test_the_hive_layout_lands_on_s3(tmp_path, moto_s3):
    endpoint, s3 = moto_s3
    location = {
        "bucket": "orders-partition-lake",
        "path": "silver/orders/",
        "database": "sales",
        "table": "orders",
        "region": "us-east-1",
        "partitionBy": ["order_date", "region"],
    }
    contract = _contract(
        tmp_path, location=location, connection_extra={"s3": _duckdb_moto.duckdb_secret(endpoint)}
    )
    rc, record = _run(tmp_path, contract)
    assert rc == 0, record
    keys = sorted(o["Key"] for o in s3.list_objects_v2(Bucket="orders-partition-lake")["Contents"])
    assert keys == [
        "silver/orders/order_date=2024-01-05/region=eu/orders_0.parquet",
        "silver/orders/order_date=2024-01-05/region=us/orders_0.parquet",
        "silver/orders/order_date=2024-01-06/region=eu/orders_0.parquet",
    ]
    assert _run(tmp_path, contract)[0] == 0  # a second run overwrites, on S3 too
    assert len(s3.list_objects_v2(Bucket="orders-partition-lake")["Contents"]) == 3


def _empty_bucket(s3, bucket):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            s3.delete_object(Bucket=bucket, Key=obj["Key"])


def _s3_contract(tmp_path, endpoint, *, mode="full_refresh", required=None, **kw):
    location = {
        "bucket": "orders-partition-lake",
        "path": "silver/orders/",
        "database": "sales",
        "table": "orders",
        "region": "us-east-1",
        "partitionBy": ["order_date", "region"],
    }
    contract = _contract(
        tmp_path,
        location=location,
        mode=mode,
        connection_extra={"s3": _duckdb_moto.duckdb_secret(endpoint)},
        **kw,
    )
    for column in contract["exposes"][0]["contract"]["schema"]:
        if column["name"] == required:
            column["required"] = True
    return contract


@pytest.mark.emulated
def test_a_full_refresh_on_s3_is_refused_where_another_run_left_partition_files(tmp_path, moto_s3):
    """The listing that finds them is forge's own, not the contract connection's."""
    endpoint, s3 = moto_s3
    contract = _s3_contract(tmp_path, endpoint)
    assert _run(tmp_path, contract)[0] == 0
    key = "silver/orders/order_date=2024-01-05/region=eu/0b1c2d3e-uuid.parquet"
    s3.copy_object(
        Bucket="orders-partition-lake",
        Key=key,
        CopySource={
            "Bucket": "orders-partition-lake",
            "Key": "silver/orders/order_date=2024-01-05/region=eu/orders_0.parquet",
        },
    )
    rc, record = _run(tmp_path, contract)
    assert rc != 0
    assert "a full refresh would leave 1 file(s) another run wrote" in json.dumps(record)
    assert key in json.dumps(record)


@pytest.mark.emulated
def test_a_null_value_of_a_required_key_fails_the_stream_on_s3(tmp_path, moto_s3):
    endpoint, _ = moto_s3
    contract = _s3_contract(tmp_path, endpoint, required="region")
    _source(tmp_path, rows=[("o1", "2024-01-05", "", "10")])
    rc, record = _run(tmp_path, contract)
    assert rc != 0
    assert "rows with a null region, which the contract declares required" in json.dumps(record)


@pytest.mark.emulated
def test_the_null_partition_check_lists_the_s3_layout_it_checks(tmp_path, moto_s3, monkeypatch):
    """An append run's null row is under the same marker: the check reads the bucket, so it
    cannot pass on a listing that matched nothing."""
    from types import SimpleNamespace

    from fluid_build.build_runners.duckdb import runner

    endpoint, s3 = moto_s3
    monkeypatch.setattr(runner, "_required_null_keys", lambda ctx, partitioned: ("region",))
    monkeypatch.setattr(runner, "_destination_region", lambda ctx: None)
    secret = runner._build_create_secret("s3", _duckdb_moto.duckdb_secret(endpoint))
    monkeypatch.setattr(runner, "_apply_object_store_secret", lambda con, ctx: con.execute(secret))
    monkeypatch.setattr(runner, "_apply_destination_secret", lambda con, ctx, uri: None)
    partitioned = PartitionedWrite(keys=("order_date", "region"), file_stem="orders", append=True)
    out = "s3://orders-partition-lake/silver/orders"
    ctx = SimpleNamespace()
    s3.put_object(
        Bucket="orders-partition-lake",
        Key="silver/orders/order_date=2024-01-05/region=eu/a.parquet",
        Body=b"x",
    )
    runner._refuse_null_partitions(None, ctx, out, partitioned, "parquet")  # nothing null yet
    s3.put_object(
        Bucket="orders-partition-lake",
        Key="silver/orders/order_date=2024-01-05/region=__HIVE_DEFAULT_PARTITION__/b.parquet",
        Body=b"x",
    )
    with pytest.raises(RuntimeError, match="rows with a null region"):
        runner._refuse_null_partitions(None, ctx, out, partitioned, "parquet")


# ── Shapes found by the review ──────────────────────────────────────────


def test_a_file_where_the_partition_directory_goes_is_refused(tmp_path):
    (tmp_path / "lake").mkdir()
    (tmp_path / "lake" / "orders").write_text("an unpartitioned run's file", encoding="utf-8")
    rc, record = _run(tmp_path, _contract(tmp_path))
    assert rc != 0
    assert "is a file (an unpartitioned run's)" in json.dumps(record)


def test_a_json_sink_is_refused_before_it_writes(tmp_path):
    contract = _contract(tmp_path)
    contract["builds"][0]["properties"]["sink"]["format"] = "json"
    rc, record = _run(tmp_path, contract)
    assert rc != 0
    assert "sink format is json, which DuckDB does not write partitioned" in json.dumps(record)
    assert not (tmp_path / "lake").exists()


@pytest.mark.parametrize("raw", [[1], ["region", ""], {"region": True}])
def test_a_malformed_partition_by_is_refused_as_validate_refuses_it(tmp_path, raw):
    location = {"path": "./lake/orders", "database": "sales", "table": "orders", "partitionBy": raw}
    rc, record = _run(tmp_path, _contract(tmp_path, location=location))
    assert rc != 0
    assert "it must name the columns to partition by" in json.dumps(record)


def test_a_full_refresh_is_refused_where_another_run_left_partition_files(tmp_path):
    """An append run's uuid files would be read beside the refreshed ones."""
    append = _contract(tmp_path, mode="incremental_append", source_extra={"cursor_field": "amount"})
    assert _run(tmp_path, append)[0] == 0
    rc, record = _run(tmp_path, _contract(tmp_path))
    assert rc != 0
    assert "a full refresh would leave 3 file(s) another run wrote" in json.dumps(record)
    assert len(_rows(tmp_path / "lake" / "orders")) == 3


def test_a_marker_file_does_not_break_the_cursor_read_back(tmp_path):
    contract = _contract(
        tmp_path, mode="incremental_append", source_extra={"cursor_field": "amount"}
    )
    (tmp_path / "lake" / "orders").mkdir(parents=True)
    (tmp_path / "lake" / "orders" / "_SUCCESS").write_text("", encoding="utf-8")
    rc, record = _run(tmp_path, contract)
    assert rc == 0, record


def test_a_partitioned_landing_outside_the_contract_directory_lands(tmp_path, monkeypatch):
    """The sandbox grants the partition directory itself, not only its contents."""
    outside = tmp_path / "data"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(outside))
    location = {
        "path": str(outside / "lake" / "orders"),
        "database": "sales",
        "table": "orders",
        "partitionBy": ["region"],
    }
    rc, record = _run(project, _contract(project, location=location))
    assert rc == 0, record
    assert (outside / "lake" / "orders" / "region=eu" / "orders_0.parquet").is_file()


def test_a_downstream_read_of_a_partitioned_upstream_globs_its_layout():
    from fluid_build.build_runners._embedded_sql_io import _prefix_glob

    binding = {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "database": "sales",
            "table": "orders",
            "partitionBy": ["order_date", "region"],
        },
    }
    assert _prefix_glob(binding, "s3://b/silver/orders/", "parquet") == (
        "s3://b/silver/orders/order_date=*/region=*/*.parquet"
    )
    del binding["location"]["partitionBy"]
    assert _prefix_glob(binding, "s3://b/silver/orders/", "parquet") == (
        "s3://b/silver/orders/*.parquet"
    )


def test_a_null_value_of_a_required_key_fails_the_stream(tmp_path):
    """Athena projects a required key, and never reads ``__HIVE_DEFAULT_PARTITION__``."""
    contract = _contract(tmp_path)
    for column in contract["exposes"][0]["contract"]["schema"]:
        if column["name"] == "region":
            column["required"] = True
    _source(tmp_path, rows=[("o1", "2024-01-05", "", "10")])
    rc, record = _run(tmp_path, contract)
    assert rc != 0
    assert "rows with a null region, which the contract declares required" in json.dumps(record)


def test_a_null_value_of_an_optional_key_lands(tmp_path):
    contract = _contract(tmp_path)  # writes the default source first
    _source(tmp_path, rows=[("o1", "2024-01-05", "", "10")])
    assert _run(tmp_path, contract)[0] == 0
    assert _files(tmp_path / "lake" / "orders") == [
        "order_date=2024-01-05/region=__HIVE_DEFAULT_PARTITION__/orders_0.parquet"
    ]
