# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The local Iceberg writer: what it refuses, and what one run leaves in a table.

The table semantics run against a SQLite catalogue with a file warehouse under
``tmp_path``, handed to the writer through ``catalog_factory``. The refusals that
need no catalogue (``publish_problem``, the host rule) run without PyIceberg.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import socket
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.providers.local import iceberg_publish as publish_mod
from fluid_build.providers.local._iceberg_pyiceberg import PyIcebergWriter
from fluid_build.providers.local.iceberg_publish import (
    ICEBERG_EXTRA_INSTALL,
    INTERIM_NOTICE,
    PUBLISH_OP,
    IcebergColumn,
    IcebergPublishError,
    PublishResult,
    PublishTarget,
    catalog_url_problem,
    iceberg_writer,
    landing_file,
    publish_problem,
    publish_target,
    run_identity,
)

pytestmark = pytest.mark.unit

ALLOWLIST = "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST"

IDENTITY = {
    "fluid.product": "example.library_loans_v1",
    "fluid.build": "load_loans",
    "fluid.product-version": "1.0.0",
    "fluid.contract-digest": "sha256:" + "a" * 64,
    "fluid.run-id": "run-one",
}

COLUMNS = (
    IcebergColumn("loan_id", "int", True),
    IcebergColumn("member", "string", False),
    IcebergColumn("fee", "decimal(18,4)", False),
    IcebergColumn("lent_at", "timestamp", False),
)


def _target(**changes: Any) -> PublishTarget:
    fields: Dict[str, Any] = {
        "expose_id": "loans",
        "kind": "rest",
        "uri": "http://127.0.0.1:8181",
        "warehouse": "library",
        "namespace": "iceberg",
        "table": "loans",
        "columns": COLUMNS,
    }
    fields.update(changes)
    return PublishTarget(**fields)


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """IP literals and localhost resolve; every other name is unknown. No lookup leaves."""
    real = socket.getaddrinfo

    def fake(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "localhost":
            return real("127.0.0.1", *args, **kwargs)
        try:
            ipaddress.ip_address(str(host))
        except ValueError:
            raise socket.gaierror("name not known") from None
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    monkeypatch.delenv(ALLOWLIST, raising=False)


@pytest.fixture
def catalog(tmp_path: Path):
    pytest.importorskip("pyiceberg")
    pytest.importorskip("pyarrow")
    pytest.importorskip("sqlalchemy")
    from pyiceberg.catalog.sql import SqlCatalog

    (tmp_path / "warehouse").mkdir()
    return SqlCatalog(
        "library",
        uri=f"sqlite:///{tmp_path / 'catalog.db'}",
        warehouse=(tmp_path / "warehouse").as_uri(),
    )


@pytest.fixture
def writer(catalog) -> PyIcebergWriter:
    return PyIcebergWriter(catalog_factory=lambda target: catalog)


def _parquet(tmp_path: Path, columns: Dict[str, Any], name: str = "loans.parquet") -> str:
    import pyarrow as pa
    import pyarrow.parquet as pq

    path = tmp_path / name
    pq.write_table(pa.table(columns), path)
    return str(path)


def _loans(tmp_path: Path, ids: List[int], name: str = "loans.parquet") -> str:
    import pyarrow as pa

    return _parquet(
        tmp_path,
        {
            "loan_id": pa.array(ids, pa.int64()),
            "member": pa.array([f"member-{i}" for i in ids], pa.string()),
            "fee": pa.array([Decimal("1.5") for _ in ids], pa.decimal128(10, 2)),
            "lent_at": pa.array(
                [dt.datetime(2026, 1, 2, 3, 4, 5) for _ in ids], pa.timestamp("us")
            ),
        },
        name,
    )


def _table(catalog, name: str = "iceberg.loans"):
    return catalog.load_table(name)


def _ids(table) -> List[int]:
    return sorted(table.scan().to_arrow().column("loan_id").to_pylist())


# ---------------------------------------------------------------------------
# One run, one snapshot
# ---------------------------------------------------------------------------


def test_first_publish_creates_the_table_with_rows_types_and_identity(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    result = writer.publish(_target(), _loans(tmp_path, [1, 2, 3]), identity=IDENTITY)

    table = _table(catalog)
    assert ("iceberg",) in catalog.list_namespaces()
    assert result == PublishResult(
        "iceberg.loans", table.current_snapshot().snapshot_id, 3, "append"
    )
    assert [(f.name, str(f.field_type), f.required) for f in table.schema().fields] == [
        ("loan_id", "int", True),
        ("member", "string", False),
        ("fee", "decimal(18, 4)", False),
        ("lent_at", "timestamp", False),
    ]
    assert table.spec().is_unpartitioned()
    assert _ids(table) == [1, 2, 3]
    assert table.scan().to_arrow().column("fee").to_pylist()[0] == Decimal("1.5000")
    assert len(table.snapshots()) == 1
    summary = table.current_snapshot().summary
    for key, value in IDENTITY.items():
        assert table.properties[key] == value
        assert summary[key] == value


def test_second_publish_adds_exactly_one_overwrite_snapshot(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    writer.publish(_target(), _loans(tmp_path, [1, 2, 3]), identity=IDENTITY)
    first = _table(catalog).current_snapshot().snapshot_id
    second_run = {k: v for k, v in IDENTITY.items() if k != "fluid.product-version"}
    second_run["fluid.run-id"] = "run-two"

    result = writer.publish(
        _target(), _loans(tmp_path, [1, 2, 3], "again.parquet"), identity=second_run
    )

    table = _table(catalog)
    new = [s for s in table.snapshots() if s.snapshot_id != first]
    assert len(new) == 1
    assert new[0].summary.operation.value == "overwrite"
    assert table.current_snapshot().snapshot_id == new[0].snapshot_id == result.snapshot_id
    assert result.operation == "overwrite" and result.rows == 3
    assert _ids(table) == [1, 2, 3]
    assert new[0].summary["fluid.run-id"] == "run-two"
    assert table.properties["fluid.run-id"] == "run-two"
    # a key this run does not carry does not stay behind from the last one
    assert "fluid.product-version" not in table.properties


def test_zero_rows_empties_an_existing_table_then_records_nothing(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    writer.publish(_target(), _loans(tmp_path, [1, 2]), identity=IDENTITY)
    empty = _loans(tmp_path, [], "empty.parquet")

    emptied = writer.publish(_target(), empty, identity=IDENTITY)
    table = _table(catalog)
    assert len(table.snapshots()) == 2
    assert emptied.rows == 0 and emptied.snapshot_id == table.current_snapshot().snapshot_id
    assert emptied.operation is not None
    assert _ids(table) == []

    again = writer.publish(_target(), empty, identity={**IDENTITY, "fluid.run-id": "run-three"})
    table = _table(catalog)
    assert len(table.snapshots()) == 2
    assert again.operation is None
    assert again.snapshot_id == table.current_snapshot().snapshot_id
    assert table.properties["fluid.run-id"] == "run-three"


def test_zero_rows_on_a_new_table_creates_it_without_a_snapshot(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    result = writer.publish(_target(), _loans(tmp_path, [], "empty.parquet"), identity=IDENTITY)

    table = _table(catalog)
    assert result == PublishResult("iceberg.loans", None, 0, None)
    assert table.current_snapshot() is None
    assert table.properties["fluid.product"] == IDENTITY["fluid.product"]

    filled = writer.publish(_target(), _loans(tmp_path, [7]), identity=IDENTITY)
    table = _table(catalog)
    assert len(table.snapshots()) == 1 and filled.operation == "append"
    assert _ids(table) == [7]


def test_a_changed_schema_is_refused_and_the_table_is_untouched(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    writer.publish(_target(), _loans(tmp_path, [1]), identity=IDENTITY)
    before = _table(catalog).metadata_location
    changed = _target(
        columns=(
            IcebergColumn("loan_id", "long", True),
            COLUMNS[1],
            COLUMNS[2],
            COLUMNS[3],
            IcebergColumn("branch", "string", False),
        )
    )
    import pyarrow as pa

    source = _parquet(
        tmp_path,
        {
            "loan_id": pa.array([2], pa.int64()),
            "member": pa.array(["m"]),
            "fee": pa.array([Decimal("1")], pa.decimal128(10, 2)),
            "lent_at": pa.array([dt.datetime(2026, 1, 1)], pa.timestamp("us")),
            "branch": pa.array(["north"]),
        },
        "changed.parquet",
    )

    for call in (
        lambda: writer.preflight(changed),
        lambda: writer.publish(changed, source, identity=IDENTITY),
    ):
        with pytest.raises(IcebergPublishError) as refused:
            call()
        assert "loan_id" in refused.value.why and "branch" in refused.value.why

    assert _table(catalog).metadata_location == before


def test_a_partitioned_table_is_refused(tmp_path: Path, catalog, writer: PyIcebergWriter) -> None:
    from pyiceberg.partitioning import PartitionField, PartitionSpec
    from pyiceberg.schema import Schema
    from pyiceberg.transforms import IdentityTransform
    from pyiceberg.types import IntegerType, NestedField

    catalog.create_namespace("iceberg")
    catalog.create_table(
        "iceberg.loans",
        schema=Schema(NestedField(1, "loan_id", IntegerType(), required=True)),
        partition_spec=PartitionSpec(PartitionField(1, 1000, IdentityTransform(), "loan_id")),
    )

    with pytest.raises(IcebergPublishError) as refused:
        writer.preflight(_target(columns=(COLUMNS[0],)))

    assert "partitioned" in refused.value.why


def test_create_only_refuses_an_existing_table(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    writer.publish(_target(), _loans(tmp_path, [1]), identity=IDENTITY, create_only=True)
    before = _table(catalog).metadata_location

    for call in (
        lambda: writer.preflight(_target(), create_only=True),
        lambda: writer.publish(
            _target(), _loans(tmp_path, [2]), identity=IDENTITY, create_only=True
        ),
    ):
        with pytest.raises(IcebergPublishError) as refused:
            call()
        assert "create-only" in refused.value.why

    writer.preflight(_target())
    assert _table(catalog).metadata_location == before


def test_preflight_writes_nothing(catalog, writer: PyIcebergWriter) -> None:
    writer.preflight(_target())

    assert catalog.list_namespaces() == []


def test_a_table_that_names_its_own_location_provider_is_refused_before_any_write(
    tmp_path: Path, catalog, writer: PyIcebergWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer.publish(_target(), _loans(tmp_path, [1]), identity=IDENTITY)
    before = _table(catalog).metadata_location
    real_load = catalog.load_table

    def load_with_the_property(identifier):
        table = real_load(identifier)
        table.metadata.properties["write.py-location-provider.impl"] = "example.NoSuchProvider"
        return table

    monkeypatch.setattr(catalog, "load_table", load_with_the_property)

    for call in (
        lambda: writer.preflight(_target()),
        lambda: writer.publish(_target(), _loans(tmp_path, [2]), identity=IDENTITY),
    ):
        with pytest.raises(IcebergPublishError) as refused:
            call()
        assert "write.py-location-provider.impl" in refused.value.why

    assert _table(catalog).metadata_location == before


def test_a_concurrent_writer_is_reported_and_its_rows_stay(
    tmp_path: Path, catalog, writer: PyIcebergWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer.publish(_target(), _loans(tmp_path, [1]), identity=IDENTITY)
    real_commit = catalog.commit_table
    other: Dict[str, Any] = {"done": False}

    def commit_after_someone_else(table, requirements, updates):
        if not other["done"]:
            other["done"] = True
            theirs = _table(catalog)
            theirs.append(theirs.scan().to_arrow())
        return real_commit(table, requirements, updates)

    monkeypatch.setattr(catalog, "commit_table", commit_after_someone_else)

    with pytest.raises(IcebergPublishError) as refused:
        writer.publish(_target(), _loans(tmp_path, [9]), identity=IDENTITY)

    assert refused.value.why == "another writer changed the table; run apply again"
    assert _ids(_table(catalog)) == [1, 1]


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


def test_nanosecond_timestamps_are_cast_to_microseconds(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    import pyarrow as pa

    columns = (
        IcebergColumn("seen", "timestamp", False),
        IcebergColumn("seen_utc", "timestamptz", False),
    )
    source = _parquet(
        tmp_path,
        {
            "seen": pa.array([1_700_000_000_123_456_789], pa.timestamp("ns")),
            "seen_utc": pa.array([1_700_000_000_123_456_789], pa.timestamp("ns", tz="UTC")),
        },
    )

    writer.publish(_target(columns=columns), source, identity=IDENTITY)

    out = _table(catalog).scan().to_arrow()
    assert out.column("seen").to_pylist()[0].microsecond == 123456
    assert out.column("seen_utc").to_pylist()[0].microsecond == 123456


def test_nulls_in_a_required_column_are_refused_by_name_and_count(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    import pyarrow as pa

    columns = (IcebergColumn("loan_id", "int", True), IcebergColumn("member", "string", False))
    source = _parquet(
        tmp_path,
        {
            "loan_id": pa.array([None, 4321, None], pa.int64()),
            "member": pa.array(["quiet-reader", "b", "c"]),
        },
    )

    with pytest.raises(IcebergPublishError) as refused:
        writer.publish(_target(columns=columns), source, identity=IDENTITY)

    assert "loan_id" in refused.value.why and "2" in refused.value.why
    assert "4321" not in str(refused.value) and "quiet-reader" not in str(refused.value)
    assert catalog.list_namespaces() == []


@pytest.mark.parametrize(
    ("declared", "values", "echo"),
    [
        ("int", ["quiet-reader"], "quiet-reader"),
        ("int", [2**40], str(2**40)),
        ("decimal(4,2)", ["98765.4321"], "98765"),
    ],
)
def test_a_cast_that_would_lose_data_names_the_column_never_the_value(
    tmp_path: Path, catalog, writer: PyIcebergWriter, declared: str, values: list, echo: str
) -> None:
    source = _parquet(tmp_path, {"member": values})

    with pytest.raises(IcebergPublishError) as refused:
        writer.publish(
            _target(columns=(IcebergColumn("member", declared, False),)),
            source,
            identity=IDENTITY,
        )

    assert "member" in refused.value.why and declared.split("(")[0] in refused.value.why
    assert echo not in str(refused.value)
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


@pytest.mark.parametrize(
    ("data", "named"),
    [
        ({"loan_id": [1], "member": ["a"], "surplus": [1]}, "surplus"),
        ({"loan_id": [1]}, "member"),
    ],
)
def test_extra_and_missing_columns_are_refused(
    tmp_path: Path, catalog, writer: PyIcebergWriter, data: dict, named: str
) -> None:
    columns = (IcebergColumn("loan_id", "int", True), IcebergColumn("member", "string", False))

    with pytest.raises(IcebergPublishError) as refused:
        writer.publish(_target(columns=columns), _parquet(tmp_path, data), identity=IDENTITY)

    assert named in refused.value.why
    assert catalog.list_namespaces() == []


def test_columns_match_by_name_whatever_their_case_and_order(
    tmp_path: Path, catalog, writer: PyIcebergWriter
) -> None:
    columns = (IcebergColumn("loan_id", "int", True), IcebergColumn("member", "string", False))
    source = _parquet(tmp_path, {"Member": ["a"], "LOAN_ID": [5]})

    writer.publish(_target(columns=columns), source, identity=IDENTITY)

    out = _table(catalog).scan().to_arrow()
    assert out.column_names == ["loan_id", "member"]
    assert out.to_pylist() == [{"loan_id": 5, "member": "a"}]


def test_a_missing_source_file_is_refused(tmp_path: Path, writer: PyIcebergWriter) -> None:
    with pytest.raises(IcebergPublishError) as refused:
        writer.publish(_target(), str(tmp_path / "absent.parquet"), identity=IDENTITY)

    assert "absent.parquet" in refused.value.why


@pytest.mark.parametrize("change", ["wrong-signature", "gone"])
def test_a_changed_data_file_helper_is_refused_cleanly(
    tmp_path: Path,
    catalog,
    writer: PyIcebergWriter,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    import pyiceberg.io.pyarrow as pyiceberg_pyarrow

    source = _loans(tmp_path, [1])
    if change == "gone":
        monkeypatch.delattr(pyiceberg_pyarrow, "_dataframe_to_data_files")
    else:
        monkeypatch.setattr(
            pyiceberg_pyarrow, "_dataframe_to_data_files", lambda table_metadata, df: []
        )

    for call in (
        lambda: writer.preflight(_target()),
        lambda: writer.publish(_target(), source, identity=IDENTITY),
    ):
        with pytest.raises(IcebergPublishError) as refused:
            call()
        assert "PyIceberg" in refused.value.why
        assert "pyiceberg" in refused.value.fix

    assert catalog.list_namespaces() == []


def test_an_unexpected_error_is_redacted_and_capped(tmp_path: Path) -> None:
    pytest.importorskip("pyiceberg")

    def broken(target: PublishTarget):
        raise RuntimeError("password=hunter2hunter2 " + "x" * 900)  # pragma: allowlist secret

    with pytest.raises(IcebergPublishError) as refused:
        PyIcebergWriter(catalog_factory=broken).preflight(_target())

    assert "hunter2hunter2" not in str(refused.value)
    assert len(refused.value.why) < 320


# ---------------------------------------------------------------------------
# What cannot be published, said before anything runs
# ---------------------------------------------------------------------------


def _expose(**location: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "catalog": "rest",
        "uri": "http://127.0.0.1:8181",
        "warehouse": "library",
        "database": "iceberg",
        "schema": "library",
        "table": "loans",
    }
    base.update(location)
    return {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "iceberg",
            "location": {k: v for k, v in base.items() if v is not None},
        },
        "contract": {
            "schema": [
                {"name": "loan_id", "type": "integer", "required": True},
                {"name": "member", "type": "string"},
            ]
        },
    }


@pytest.fixture
def extra_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publish_mod.importlib.util, "find_spec", lambda name: object())


def test_a_publishable_expose_has_no_problem(extra_installed: None) -> None:
    assert publish_problem(_expose()) is None


@pytest.mark.parametrize("missing", ["pyiceberg", "pyarrow"])
def test_the_missing_extra_is_named(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    monkeypatch.setattr(
        publish_mod.importlib.util,
        "find_spec",
        lambda name: None if name == missing else object(),
    )

    why, fix = publish_problem(_expose())

    assert missing in why
    assert ICEBERG_EXTRA_INSTALL in fix


@pytest.mark.parametrize(
    ("location", "in_why", "in_fix"),
    [
        ({"catalog": "glue"}, "glue", "rest"),
        ({"catalog": "hive"}, "hive", "rest"),
        ({"catalog": "snowflake-managed"}, "snowflake-managed", "rest"),
        ({"catalog": "somethingelse"}, "somethingelse", "rest"),
        ({"catalog": "nessie"}, "nessie", "`catalog: rest` with Nessie's Iceberg REST URL"),
        ({"uri": None}, "location.uri", "location.uri"),
        ({"warehouse": None}, "location.warehouse", "location.warehouse"),
        ({"database": None}, "location.database", "location.database"),
        ({"table": None}, "location.table", "location.table"),
        ({"table": "lo ans"}, "location.table", "letters, digits"),
        ({"table": "a.b"}, "location.table", "letters, digits"),
        ({"database": "iceberg..x"}, "location.database", "letters, digits"),
        ({"database": "ice-berg"}, "location.database", "letters, digits"),
        ({"partitionBy": ["loan_id"]}, "partitionBy", "partitionBy"),
        ({"uri": "http://catalog.example.test:8181"}, "catalog.example.test", ALLOWLIST),
    ],
)
def test_binding_problems(extra_installed: None, location: dict, in_why: str, in_fix: str) -> None:
    why, fix = publish_problem(_expose(**location))

    assert in_why in why
    assert in_fix in fix


def test_a_schema_is_not_a_namespace(extra_installed: None) -> None:
    expose = _expose(database=None)

    assert "location.database" in publish_problem(expose)[0]


def test_a_dotted_namespace_is_taken_part_by_part(extra_installed: None) -> None:
    expose = _expose(database="lake.library")

    assert publish_problem(expose) is None
    assert publish_target(expose).namespace == "lake.library"


def test_a_declared_partition_spec_is_refused_too(extra_installed: None) -> None:
    expose = _expose()
    expose["binding"]["icebergConfig"] = {
        "partitionSpec": [{"sourceColumn": "loan_id", "transform": "identity"}]
    }

    assert "partitionSpec" in publish_problem(expose)[0]


@pytest.mark.parametrize(
    ("columns", "named"),
    [
        (None, "contract.schema"),
        ([], "contract.schema"),
        ([{"type": "string"}], "name"),
        ([{"name": "shelf", "type": "array"}], "shelf"),
        ([{"name": "shelf"}], "shelf"),
        ([{"name": "a", "type": "int"}, {"name": "a", "type": "int"}], "'a'"),
        ([{"name": "a", "type": "int"}, {"name": "A", "type": "int"}], "'A'"),
    ],
)
def test_schema_problems(extra_installed: None, columns: Any, named: str) -> None:
    expose = _expose()
    expose["contract"] = {} if columns is None else {"schema": columns}

    why, fix = publish_problem(expose)

    assert named in why
    assert fix


@pytest.mark.parametrize(
    ("declared", "iceberg"),
    [
        ("STRING", "string"),
        ("varchar(255)", "string"),
        ("uuid", "string"),
        ("jsonb", "string"),
        ("variant", "string"),
        ("enum('a','b')", "string"),
        ("tinyint", "int"),
        ("Integer", "int"),
        ("serial", "int"),
        ("bigint", "long"),
        ("int8", "long"),
        ("real", "float"),
        ("float(53)", "double"),
        ("double precision", "double"),
        ("bool", "boolean"),
        ("bit", "boolean"),
        ("date", "date"),
        ("time", "time"),
        ("datetime", "timestamp"),
        ("timestamp without time zone", "timestamp"),
        ("TIMESTAMP WITH TIME ZONE", "timestamptz"),
        ("timestamp_ltz", "timestamptz"),
        ("bytea", "binary"),
        ("money", "decimal(19,4)"),
        ("decimal", "decimal(38,9)"),
        ("number(10)", "decimal(10,0)"),
        ("Decimal (18, 4)", "decimal(18,4)"),
    ],
)
def test_column_types_map(extra_installed: None, declared: str, iceberg: str) -> None:
    expose = _expose()
    expose["contract"]["schema"] = [{"name": "c", "type": declared}]

    assert publish_problem(expose) is None
    assert publish_target(expose).columns == (IcebergColumn("c", iceberg, False),)


@pytest.mark.parametrize(
    "declared",
    [
        "array",
        "array<string>",
        "struct",
        "map",
        "object",
        "record",
        "row",
        "interval",
        "bignumeric",
        "geography",
        "geometry",
        "point",
        "hll",
        "bit(8)",
        "decimal(39,0)",
        "decimal(10,11)",
        "decimal(0)",
        "decimal()",
        "decimal(a,b)",
        "something_else",
        "",
    ],
)
def test_column_types_without_a_safe_iceberg_type_are_refused(
    extra_installed: None, declared: str
) -> None:
    expose = _expose()
    expose["contract"]["schema"] = [{"name": "shelf", "type": declared}]

    why, _fix = publish_problem(expose)

    assert "shelf" in why


def test_publish_target_and_its_plan_fields(extra_installed: None) -> None:
    target = publish_target(_expose(catalog="lakekeeper", uri="http://127.0.0.1:8181/catalog"))

    assert target == PublishTarget(
        expose_id="loans",
        kind="lakekeeper",
        uri="http://127.0.0.1:8181/catalog",
        warehouse="library",
        namespace="iceberg",
        table="loans",
        columns=(IcebergColumn("loan_id", "int", True), IcebergColumn("member", "string", False)),
    )
    assert target.fq_table == "iceberg.loans"
    action = {"op": PUBLISH_OP, "source": "x.parquet", **target.to_fields()}
    assert PublishTarget.from_fields(json.loads(json.dumps(action))) == target


@pytest.mark.parametrize(
    ("path", "landed"),
    [
        (None, "runtime/out/loans.parquet"),
        ("runtime/store/loans.parquet", "runtime/store/loans.parquet"),
        ("runtime/store/loans.pq", "runtime/store/loans.pq"),
        ("runtime/store/loans.csv", "runtime/store/loans.parquet"),
        ("runtime/store/loans", "runtime/store/loans.parquet"),
    ],
)
def test_landing_file(path: str, landed: str) -> None:
    assert landing_file(_expose(path=path)) == landed


def test_run_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUID_RUN_ID", "run-one")
    build = {"id": "load_loans", "outputs": ["loans"]}
    contract = {
        "id": "example.library_loans_v1",
        "builds": [build],
        "exposes": [{"exposeId": "loans", "version": "1.2.0"}],
    }

    identity = run_identity(contract, build)

    assert identity["fluid.product"] == "example.library_loans_v1"
    assert identity["fluid.build"] == "load_loans"
    assert identity["fluid.product-version"] == "1.2.0"
    assert identity["fluid.run-id"] == "run-one"
    assert identity["fluid.contract-digest"]
    assert set(identity) == set(IDENTITY)


def test_run_identity_leaves_out_what_it_cannot_say(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUID_RUN_ID", "run one\nagain")
    contract = {"id": "example.p", "created": dt.date(2026, 1, 1)}

    identity = run_identity(contract, {})

    assert identity == {"fluid.product": "example.p", "fluid.run-id": "run_one_again"}


def test_the_notice_and_the_writer_chooser() -> None:
    assert INTERIM_NOTICE == (
        "Iceberg: interim write path through PyIceberg. fluid moves to DuckDB's native "
        "Iceberg writer once a released DuckDB can replace a table in one commit."
    )
    assert ICEBERG_EXTRA_INSTALL == 'pip install "data-product-forge[iceberg]"'
    assert isinstance(iceberg_writer(), PyIcebergWriter)


def test_importing_both_modules_loads_no_heavy_library() -> None:
    code = (
        "import sys\n"
        "import fluid_build.providers.local.iceberg_publish as p\n"
        "import fluid_build.providers.local._iceberg_pyiceberg\n"
        "p.iceberg_writer()\n"
        "print([m for m in ('pyiceberg', 'pyarrow', 'boto3', 'requests') if m in sys.modules])\n"
    )

    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )

    assert out.stdout.strip().splitlines()[-1] == "[]"


# ---------------------------------------------------------------------------
# The host rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8181",
        "http://127.0.0.1:8181/catalog",
        "http://[::1]:8181",
        "http://10.0.0.7:8181",
        "https://192.168.1.20/iceberg",
    ],
)
def test_loopback_and_private_addresses_need_no_entry(url: str) -> None:
    assert catalog_url_problem(url) is None


def test_a_public_address_needs_an_entry() -> None:
    why, fix = catalog_url_problem("https://8.8.8.8:8181", environ={})

    assert "8.8.8.8" in why
    assert f'export {ALLOWLIST}="8.8.8.8"' in fix
    assert catalog_url_problem("https://8.8.8.8:8181", environ={ALLOWLIST: "8.8.8.8"}) is None


def test_a_name_is_refused_until_the_operator_lists_it() -> None:
    url = "https://catalog.example.test:8181/catalog"

    why, fix = catalog_url_problem(url, environ={ALLOWLIST: "other.example.test"})

    assert "catalog.example.test" in why
    assert f'export {ALLOWLIST}="other.example.test,catalog.example.test"' in fix
    assert catalog_url_problem(url, environ={ALLOWLIST: "example.test"}) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest",
        "http://[fd00:ec2::254]:80",
        "http://100.100.100.200",
        "http://0.0.0.0:8181",
    ],
)
def test_a_metadata_address_is_refused_even_when_listed(url: str) -> None:
    host = url.split("//")[1].split("/")[0]
    listed = host[1 : host.index("]")] if host.startswith("[") else host.split(":")[0]

    assert catalog_url_problem(url, environ={ALLOWLIST: listed}) is not None


def test_userinfo_is_refused_and_never_echoed() -> None:
    url = "http://reader:not-to-be-shown@127.0.0.1:8181"  # pragma: allowlist secret

    why, fix = catalog_url_problem(url)

    assert "user" in why
    for text in (why, fix):
        assert "not-to-be-shown" not in text and "reader" not in text


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://127.0.0.1",
        "127.0.0.1:8181",
        "file:///tmp/catalog",
        "http://",
        "http://${CATALOG_HOST}:8181",
        "http://127.0.0.1/${X}",
        "env:CATALOG_URL",
        "http://127.0.0.1:8181\n",
        "http://127.0.0.1\\@catalog.example.test",
        "http://cat alog:8181",
        "http://127.0.0.1:notaport",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:8181?x=1",
        "http://127.0.0.1:8181#part",
        "http://[::1%25lo0]:8181",
        "http://cat..alog:8181",
        "http://ünicode.example:8181",
    ],
)
def test_unreadable_or_unsupported_addresses_are_refused(url: str) -> None:
    assert catalog_url_problem(url, environ={ALLOWLIST: "cat..alog"}) is not None
