# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Airflow task of ``aws.glue.ensure_table`` gives Glue the table the contract describes.

The task and the helper it calls are taken from the rendered DAG and run against a Glue client
that holds one table, so the keys the task passes and the keys the helper reads are one test.
"""

from __future__ import annotations

import ast
import copy
import json
import logging
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from fluid_build.schedulers.airflow import render_dag

pytestmark = pytest.mark.unit

ACCOUNT = "123456789012"
COLUMNS = [{"name": "bed", "type": "string"}, {"name": "litres", "type": "double"}]
KEYS = [{"name": "day", "type": "date"}]
AS_GLUE = [{"Name": "bed", "Type": "string"}, {"Name": "litres", "Type": "double"}]
PARQUET = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
CSV = "org.apache.hadoop.hive.serde2.OpenCSVSerde"
#: A table as ``get_table`` returns it, with settings no task names.
LIVE: Dict[str, Any] = {
    "Name": "waterings",
    "DatabaseName": "garden",
    "Description": "What each bed was given",
    "Owner": "gardener",
    "CreateTime": "2026-01-01",
    "UpdateTime": "2026-01-02",
    "CreatedBy": "arn:aws:iam::123456789012:user/gardener",
    "IsRegisteredWithLakeFormation": False,
    "CatalogId": ACCOUNT,
    "VersionId": "7",
    "Retention": 30,
    "FederatedTable": {"Identifier": "greenhouse"},
    "ViewOriginalText": "kept as it is",
    "TableType": "EXTERNAL_TABLE",
    "Parameters": {"classification": "csv", "skip.header.line.count": "1"},
    "PartitionKeys": [{"Name": "day", "Type": "date", "Comment": "local time"}],
    "StorageDescriptor": {
        "Columns": [
            {"Name": "bed", "Type": "string", "Comment": "the bed's name"},
            {"Name": "litres", "Type": "double"},
        ],
        "Location": "s3://garden/waterings/",
        "InputFormat": "org.apache.hadoop.mapred.TextInputFormat",
        "OutputFormat": "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
        "Compressed": True,
        "NumberOfBuckets": 4,
        "SerdeInfo": {
            "SerializationLibrary": "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe",
            "Parameters": {"field.delim": ";"},
        },
        "SortColumns": [{"Column": "bed", "SortOrder": 1}],
    },
}
#: What ``get_table`` returns and ``update_table`` does not take.
READ_ONLY = {
    "DatabaseName",
    "CreateTime",
    "UpdateTime",
    "CreatedBy",
    "IsRegisteredWithLakeFormation",
    "CatalogId",
    "VersionId",
}


def _params(**changes: Any) -> Dict[str, Any]:
    params = {
        "database": "garden",
        "table": "waterings",
        "s3_location": "s3://garden/waterings/",
        "schema": {"columns": COLUMNS, "partition_keys": KEYS},
        **changes,
    }
    return {key: value for key, value in params.items() if value is not None}


def _render(params: Dict[str, Any], action: str = "aws.glue.ensure_table", **config: Any) -> str:
    task = {"taskId": "make_it", "type": "provider_action", "action": action, "params": params}
    contract = {"id": "garden.waterings", "name": "Waterings", "orchestration": {"tasks": [task]}}
    return render_dag(contract, provider="aws", provider_config={"region": "eu-west-1", **config})


class _Glue:
    def __init__(self, table: Optional[Dict[str, Any]]) -> None:
        self.table = copy.deepcopy(table)
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        missing = type("EntityNotFoundException", (Exception,), {})
        self.exceptions = types.SimpleNamespace(EntityNotFoundException=missing)

    def get_table(self, **kw: Any) -> Dict[str, Any]:
        if self.table is None:
            raise self.exceptions.EntityNotFoundException()
        return {"Table": copy.deepcopy(self.table)}

    def create_table(self, **kw: Any) -> None:
        self.calls.append(("create_table", kw))

    def update_table(self, **kw: Any) -> None:
        self.calls.append(("update_table", kw))


def _run(
    monkeypatch: pytest.MonkeyPatch, table: Optional[Dict[str, Any]], params: Dict[str, Any]
) -> List[Tuple[str, Dict[str, Any]]]:
    """Run the rendered task's own call, with the helper the DAG defines, on ``table``."""
    glue = _Glue(table)
    monkeypatch.setitem(
        sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: glue)  # type: ignore
    )
    tree = ast.parse(_render(params))
    helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    (call,) = [n.body for n in ast.walk(tree) if isinstance(n, ast.Lambda)]
    names: Dict[str, Any] = {"json": json, "logger": logging.getLogger("dag")}
    exec(compile(ast.Module(helpers, []), "dag", "exec"), names)  # noqa: S102 - the DAG's own code
    eval(compile(ast.Expression(call), "dag", "eval"), names)  # noqa: S307
    return glue.calls


def _updated(monkeypatch: pytest.MonkeyPatch, table: Dict[str, Any], params: Any) -> Any:
    ((name, sent),) = _run(monkeypatch, table, params)
    assert name == "update_table"
    return sent["TableInput"]


def test_a_new_table_gets_its_columns_partitions_location_and_format(monkeypatch) -> None:
    ((name, sent),) = _run(monkeypatch, None, _params(format="orc", description="Water"))

    assert name == "create_table" and sent["DatabaseName"] == "garden"
    made = sent["TableInput"]
    assert made["Name"] == "waterings" and made["Description"] == "Water"
    assert made["StorageDescriptor"]["Columns"] == AS_GLUE
    assert made["PartitionKeys"] == [{"Name": "day", "Type": "date"}]
    assert made["StorageDescriptor"]["Location"] == "s3://garden/waterings/"
    assert "OrcSerde" in made["StorageDescriptor"]["SerdeInfo"]["SerializationLibrary"]


@pytest.mark.parametrize(
    "written",
    [
        {"schema": None, "columns": AS_GLUE, "partition_keys": [{"Name": "day", "Type": "date"}]},
        {"schema": COLUMNS, "partitionKeys": KEYS},
        {"schema": {"columns": COLUMNS, "partitionKeys": KEYS}},
        {"s3_location": None, "location": "s3://garden/waterings/"},
        {"input_format": "Parquet"},
    ],
    ids=["as Glue writes it", "a list", "camel case", "location", "input_format"],
)
def test_each_spelling_makes_the_same_table(monkeypatch, written: Dict[str, Any]) -> None:
    ((_, sent),) = _run(monkeypatch, None, _params(**written))

    made = sent["TableInput"]
    assert made["StorageDescriptor"]["Columns"] == AS_GLUE
    assert made["PartitionKeys"] == [{"Name": "day", "Type": "date"}]
    assert made["StorageDescriptor"]["Location"] == "s3://garden/waterings/"
    assert made["StorageDescriptor"]["SerdeInfo"]["SerializationLibrary"] == PARQUET


def test_an_update_changes_what_the_task_names_and_nothing_else(monkeypatch) -> None:
    more = [*COLUMNS, {"name": "gardener", "type": "string", "description": "who"}]

    sent = _updated(monkeypatch, LIVE, _params(schema={"columns": more}))

    expected = {k: v for k, v in copy.deepcopy(LIVE).items() if k not in READ_ONLY}
    expected["StorageDescriptor"]["Columns"].append(
        {"Name": "gardener", "Type": "string", "Comment": "who"}
    )
    assert sent == expected


def test_the_update_names_the_version_it_read(monkeypatch) -> None:
    ((_, sent),) = _run(monkeypatch, LIVE, _params(s3_location="s3://garden/new/"))

    assert sent["VersionId"] == "7"
    assert sent["TableInput"]["StorageDescriptor"]["Location"] == "s3://garden/new/"


@pytest.mark.parametrize("fmt", [None, "csv"], ids=["no format", "the format it has"])
def test_a_table_that_is_as_declared_is_left_alone(monkeypatch, fmt: Optional[str]) -> None:
    assert _run(monkeypatch, LIVE, _params(format=fmt)) == []


def test_another_format_brings_its_own_serde(monkeypatch) -> None:
    storage = _updated(monkeypatch, LIVE, _params(format="parquet"))["StorageDescriptor"]

    # field.delim belongs to the serde that was replaced.
    assert storage["SerdeInfo"] == {"SerializationLibrary": PARQUET}
    assert "MapredParquetInputFormat" in storage["InputFormat"]
    assert storage["NumberOfBuckets"] == 4


def test_a_partition_key_is_no_column_as_well(monkeypatch) -> None:
    both = {"columns": [*COLUMNS, {"name": "Day", "type": "date"}]}

    assert _run(monkeypatch, LIVE, _params(schema=both)) == []


@pytest.mark.parametrize(("fmt", "serde"), [(None, PARQUET), ("csv", CSV)])
def test_a_table_an_earlier_dag_emptied_is_filled_again(
    monkeypatch, fmt: Optional[str], serde: str
) -> None:
    """The earlier helper made every table Parquet, whatever ``format`` said."""
    emptied = {k: LIVE[k] for k in ("Name", "VersionId", "TableType", "Parameters")}
    emptied["StorageDescriptor"] = {
        "Columns": [],
        "Location": "",
        "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
        "OutputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
        "SerdeInfo": {"SerializationLibrary": PARQUET},
    }

    sent = _updated(monkeypatch, emptied, _params(format=fmt))

    assert sent["StorageDescriptor"]["Columns"] == AS_GLUE
    assert sent["StorageDescriptor"]["Location"] == "s3://garden/waterings/"
    assert sent["StorageDescriptor"]["SerdeInfo"] == {"SerializationLibrary": serde}
    assert sent["PartitionKeys"] == [{"Name": "day", "Type": "date"}]


def test_a_table_that_names_no_serde_keeps_its_storage_format(monkeypatch) -> None:
    storage = {**LIVE["StorageDescriptor"], "InputFormat": "x.Custom"}
    storage["SerdeInfo"] = {"Parameters": {"k": "v"}}
    live = {**LIVE, "StorageDescriptor": storage}

    sent = _updated(monkeypatch, live, _params(s3_location="s3://garden/new/"))

    assert sent["StorageDescriptor"] == {**storage, "Location": "s3://garden/new/"}


@pytest.mark.parametrize(
    "library",
    ["org.apache.hive.hcatalog.data.JsonSerDe", "org.apache.hadoop.hive.serde2.JsonSerDe"],
)
def test_another_serde_that_reads_the_format_stays(monkeypatch, library: str) -> None:
    serde = {"SerializationLibrary": library, "Parameters": {"ignore.malformed.json": "true"}}
    live = {**LIVE, "StorageDescriptor": {**LIVE["StorageDescriptor"], "SerdeInfo": serde}}

    assert _run(monkeypatch, live, _params(format="json")) == []


def test_a_description_becomes_the_one_line_glue_takes(monkeypatch) -> None:
    columns = [
        {"name": "bed", "type": "string", "description": "the bed's\nname\n"},
        {"name": "litres", "type": "double", "description": "l" * 300},
    ]

    ((_, sent),) = _run(monkeypatch, None, _params(schema={"columns": columns}))

    bed, litres = sent["TableInput"]["StorageDescriptor"]["Columns"]
    assert bed["Comment"] == "the bed's name" and litres["Comment"] == "l" * 255


def test_a_table_left_with_no_column_fails_the_task(monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="partitions by every column"):
        _run(monkeypatch, LIVE, _params(schema={"columns": KEYS}))


@pytest.mark.parametrize(
    "live",
    [
        {"TableType": "VIRTUAL_VIEW"},
        {"ViewDefinition": {"IsProtected": True}},
        {"TargetTable": {"Name": "other"}},
    ],
)
def test_a_view_or_a_link_at_the_name_fails_the_task(monkeypatch, live: Dict[str, Any]) -> None:
    with pytest.raises(RuntimeError, match="garden.waterings is a view or a link"):
        _run(monkeypatch, {**LIVE, **live}, _params())


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"schema": None}, "schema.columns"),
        ({"schema": {"columns": []}}, "schema.columns"),
        ({"s3_location": None}, "s3_location"),
        ({"schema": {"columns": [{"name": "bed"}]}}, "a name and a type"),
        ({"schema": {"columns": ["bed"]}}, "a name and a type"),
        ({"partition_keys": ["day"]}, "a name and a type"),
        ({"format": "avro"}, "parquet, orc, json, csv"),
        ({"s3_location": "s3://garden/{{ ds }}/"}, "template"),
    ],
)
def test_a_table_that_cannot_be_described_is_refused_by_task(
    changes: Dict[str, Any], says: str
) -> None:
    with pytest.raises(ValueError, match="'make_it'") as refused:
        _render(_params(**changes))
    assert says in str(refused.value)


def test_the_account_id_is_filled_in_wherever_a_task_names_it() -> None:
    table = _render(_params(s3_location="s3://garden-{{account_id}}/w/"), account_id=ACCOUNT)
    bucket = _render(
        {"bucket": "garden-{{ account_id }}"}, "aws.s3.ensure_bucket", account_id=ACCOUNT
    )
    query = {"query": "SELECT 1", "output_location": "s3://garden-{{account_id}}/r/"}

    assert f"s3://garden-{ACCOUNT}/w/" in table
    assert f"bucket_name='garden-{ACCOUNT}'" in bucket
    assert f"s3://garden-{ACCOUNT}/r/" in _render(
        query, "aws.athena.execute_query", account_id=ACCOUNT
    )


def test_an_account_id_that_is_not_known_is_refused() -> None:
    with pytest.raises(ValueError, match="'make_it'.*account id"):
        _render({"bucket": "garden-{{account_id}}"}, "aws.s3.ensure_bucket")


def test_an_account_id_in_a_param_no_operator_takes_is_no_reason_to_refuse() -> None:
    params = {"bucket": "garden", "tags": {"owner": "{{account_id}}"}}

    assert "bucket_name='garden'" in _render(params, "aws.s3.ensure_bucket")


def test_airflows_own_templates_stay() -> None:
    query = {"query": "SELECT '{{ ds }}'", "output_location": "s3://garden/{{ ds }}/"}

    assert "s3://garden/{{ ds }}/" in _render(query, "aws.athena.execute_query")


def test_the_example_dag_describes_its_table_and_names_an_account() -> None:
    root = Path(__file__).resolve().parents[2] / "examples" / "generated_dags"
    source = (root / "financial_analytics_dag.py").read_text(encoding="utf-8")

    assert "account_id}}" not in source
    (call,) = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_ensure_glue_table"
    ]
    (given,) = [k.value for k in call.keywords if k.arg == "params"]
    described = json.loads(ast.literal_eval(given.args[0]))  # type: ignore[attr-defined]
    assert [c["Name"] for c in described["partition_keys"]] == ["year", "month", "day"]
    assert len(described["columns"]) == 6 and described["location"].startswith("s3://")
