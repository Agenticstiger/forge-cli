# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The dbt model that builds a declared BigQuery table leaves the table as declared: partitions,
clustering, partition expiry, required columns and the labels of its product.

dbt-bigquery replaces a table in place only when the model names the same partitioning and
clustering. The generated models named none, so a dbt run dropped the table that ``fluid apply``
had made and left one without partitions, where no row expires. The rebuild also made every
column optional, and the google provider cannot make one required in place, so the next apply
planned to replace the table. ``test_dbt_governed_bigquery_contracts.py`` has the tables with row
filters or column restrictions."""

from __future__ import annotations

import copy
import itertools
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._bigquery_layout import _RESERVED
from fluid_build.engines.dbt.schema_yml import generate_schema_yml
from fluid_build.iac import runner
from fluid_build.iac.providers.gcp import GcpIacPlugin
from tests.iac.test_iac_gcp_governance_plan import (  # noqa: F401  (fake, tofu_env: fixtures)
    PROJECT,
    _apply,
    _live,
    _plan,
    _write,
    fake,
    tofu_env,
)

pytestmark = pytest.mark.unit

_LAYOUT_KEYS = ("partition_by", "cluster_by")
_SCHEMA = [
    {"name": "loan_id", "type": "string", "required": True},
    {"name": "loaned_on", "type": "date"},
    {"name": "returned_at", "type": "timestamp"},
    {"name": "scanned_at", "type": "datetime"},
    {"name": "branch", "type": "string"},
]


def _contract(
    *,
    partition: Optional[str] = None,
    cluster: Any = None,
    retention: Optional[str] = None,
    table: str = "loans",
    version: Optional[str] = None,
    governed: bool = False,
    fmt: str = "bigquery_table",
) -> Dict[str, Any]:
    location: Dict[str, Any] = {"project": "library-prod", "dataset": "lending", "table": table}
    if partition:
        location["partitionBy"] = [partition]
    binding: Dict[str, Any] = {"platform": "gcp", "format": fmt, "location": location}
    if cluster:
        binding["properties"] = {"cluster_by": cluster}
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": binding,
        "contract": {"schema": _SCHEMA},
    }
    if retention:
        expose["lifecycle"] = {"retention": retention, "expire": True}
    if version:
        expose["contract"] = {"schema": _SCHEMA, "version": version}
    if governed:
        reader = {"principal": "group:clerks@library.example", "name": "mine", "where": "TRUE"}
        expose["policy"] = {"authz": {"rowFilters": [reader]}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [expose],
        "builds": [
            {
                "id": "loans_model",
                "engine": "dbt-bigquery",
                "pattern": "hybrid-reference",
                "outputs": ["loans"],
                "properties": {"model": "loans"},
                "execution": {"runtime": {"platform": "gcp"}},
            }
        ],
    }


def _model(contract: Dict[str, Any]) -> Dict[str, Any]:
    files = DbtEngine().generate(contract, contract["builds"][0])
    [model] = yaml.safe_load(files["models/marts/schema.yml"])["models"]
    return model


def _model_config(contract: Dict[str, Any]) -> Dict[str, Any]:
    config = _model(contract)["config"]
    return {key: config[key] for key in _LAYOUT_KEYS if key in config}


def _module_table(contract: Dict[str, Any]) -> Dict[str, Any]:
    [table] = GcpIacPlugin().emit(contract)["google_bigquery_table"].values()
    return table


_CASES = [
    {},
    {"partition": "loaned_on"},
    {"partition": "returned_at"},
    {"partition": "scanned_at"},
    {"cluster": ["branch", "loan_id"]},
    {"cluster": "branch"},
    {"partition": "loaned_on", "cluster": ["branch"], "retention": "P30D"},
    {"partition": "loaned_on", "retention": "PT36H"},
]


@pytest.mark.parametrize("case", _CASES, ids=str)
def test_the_model_names_the_layout_that_the_module_declares(case: Dict[str, Any]) -> None:
    contract = _contract(**case)
    config, table = _model_config(contract), _module_table(contract)
    partitions = table.get("time_partitioning") or {}
    written = config.get("partition_by") or {}
    assert written.get("field") == partitions.get("field")
    assert (written.get("granularity") or "").upper() == partitions.get("type", "")
    assert config.get("cluster_by") == table.get("clustering")
    if written:
        types = {column["name"]: column["type"] for column in _SCHEMA}
        assert written["data_type"] == types[written["field"]]


@pytest.mark.parametrize("case", _CASES, ids=str)
def test_dbt_bigquery_replaces_the_declared_table_in_place(case: Dict[str, Any]) -> None:
    """The adapter's own check, against a table with the module's values."""
    impl = pytest.importorskip("dbt.adapters.bigquery.impl")
    from google.cloud.bigquery import Table, TimePartitioning

    contract = _contract(**case)
    config, declared = _model_config(contract), _module_table(contract)
    table = Table("library-prod.lending.loans")
    if declared.get("time_partitioning"):
        partitions = declared["time_partitioning"]
        table.time_partitioning = TimePartitioning(
            type_=partitions["type"],
            field=partitions.get("field"),
            expiration_ms=partitions.get("expiration_ms"),
        )
    if declared.get("clustering"):
        table.clustering_fields = declared["clustering"]
    adapter = impl.BigQueryAdapter
    wanted = impl.PartitionConfig.parse(config.get("partition_by"))
    assert adapter._partitions_match(table, wanted)
    assert adapter._clusters_match(table, config.get("cluster_by"))


@pytest.mark.parametrize("technique", [None, "dimensional", "data_vault_2"])
def test_no_file_of_the_project_names_an_expiry(technique: Optional[str]) -> None:
    """One project builds in several environments, and dbt would set the expiry of the one it was
    generated for on the table of another, where it deletes rows that should stay."""
    contract = _contract(partition="loaned_on", cluster=["branch"], retention="P7D")
    intent = TransformationIntent(data_modeling_technique=technique) if technique else None
    files = DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)
    text = "".join(files.values())
    assert "partition_by" in text and "expiration" not in text


def test_a_retention_without_a_partition_column_is_refused() -> None:
    """dbt-bigquery never replaces a table partitioned by ingestion time in place."""
    contract = _contract(retention="P30D")
    assert "field" not in _module_table(contract)["time_partitioning"]
    with pytest.raises(ValueError, match="binding.location.partitionBy") as refused:
        DbtEngine().generate(contract, contract["builds"][0])
    assert "exposes[loans]" in str(refused.value)


def test_a_retention_that_no_model_of_this_project_fills_is_not_refused() -> None:
    contract = _contract(retention="P30D")
    files = generate_schema_yml(contract, adapter="bigquery", emitted_models={"loans_model"})
    assert "partition" not in files["models/marts/schema.yml"]


@pytest.mark.parametrize(
    ("case", "named"),
    [
        ({"table": "loans_2026"}, False),
        ({"version": "1"}, False),
        ({"table": "loans_2026", "governed": True}, True),
        ({"version": "1", "governed": True}, True),
    ],
    ids=["other-table", "versioned", "governed-other-table", "governed-versioned"],
)
def test_only_the_model_that_builds_the_declared_table_names_its_layout(
    case: Dict[str, Any], named: bool
) -> None:
    config = _model_config(_contract(partition="loaned_on", cluster=["branch"], **case))
    assert set(config) == ({"partition_by", "cluster_by"} if named else set())


@pytest.mark.parametrize("technique", ["dimensional", "data_vault_2"])
def test_a_modelling_layout_gets_it_in_the_project_file(
    technique: str, caplog: pytest.LogCaptureFixture
) -> None:
    """These layouts write their own schema.yml, so dbt reads it from ``dbt_project.yml``."""
    contract = _contract(partition="loaned_on", cluster=["branch"], retention="P30D")
    intent = TransformationIntent(data_modeling_technique=technique)
    files = DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)
    assert "models/marts/loans.sql" in files
    project = yaml.safe_load(files["dbt_project.yml"])
    entry = project["models"][project["name"]]["marts"]["loans"]
    assert entry == {
        "+partition_by": {"field": "loaned_on", "data_type": "date", "granularity": "day"},
        "+cluster_by": ["branch"],
        "+labels": _model(contract)["config"]["labels"],
    }
    assert "'loans'" in caplog.text and "required columns" in caplog.text  # no contract there


_TECHNIQUES = pytest.mark.parametrize("technique", [None, "dimensional", "data_vault_2"])


def _loans_config(contract: Dict[str, Any], technique: Optional[str]) -> Dict[str, Any]:
    """What dbt reads for the model ``loans``, wherever forge writes it."""
    intent = TransformationIntent(data_modeling_technique=technique) if technique else None
    files = DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)
    if technique is None:
        models = yaml.safe_load(files["models/marts/schema.yml"])["models"]
        return next(model["config"] for model in models if model["name"] == "loans")
    project = yaml.safe_load(files["dbt_project.yml"])
    entry = project["models"][project["name"]]["marts"].get("loans") or {}
    return {key.lstrip("+"): value for key, value in entry.items()}


def _second(contract: Dict[str, Any], **location: Any) -> Dict[str, Any]:
    """The contract with a second expose, of a table that is also named ``loans``."""
    other = copy.deepcopy(contract["exposes"][0])
    other["exposeId"] = "loans_raw"
    other["binding"]["location"].update(location)
    contract["exposes"].append(other)
    contract["builds"][0]["execution"]["runtime"]["resources"] = {
        "project": "library-prod",
        "dataset": "lending",
    }
    return other


@_TECHNIQUES
@pytest.mark.parametrize("place", [{"dataset": "raw"}, {"project": "library-raw"}], ids=str)
@pytest.mark.parametrize("order", [1, -1], ids=["declared-first", "declared-last"])
def test_two_tables_of_one_name_have_to_agree(
    place: Dict[str, str], order: int, technique: Optional[str], caplog: pytest.LogCaptureFixture
) -> None:
    """dbt drops a table whose layout is not the model's. So the model names a layout only where all
    tables of its name declare the same one, and both exposes are named otherwise."""
    contract = _contract(partition="loaned_on")
    other = _second(contract, **place)
    contract["exposes"] = contract["exposes"][::order]
    assert _loans_config(contract, technique)["partition_by"]["field"] == "loaned_on"
    assert "dbt_bigquery_layout_skipped" not in caplog.text
    other["binding"]["location"]["partitionBy"] = ["returned_at"]
    config = _loans_config(contract, technique)
    assert not set(config) & {*_LAYOUT_KEYS, "labels", "contract"}
    assert "'loans', 'loans_raw'" in caplog.text and "different layouts" in caplog.text


@_TECHNIQUES
@pytest.mark.parametrize(
    "resources",
    [{"dataset": "scratch"}, {"project": "library-dev"}, {"dataset": "{{ env.DATASET }}"}],
    ids=str,
)
def test_a_model_that_dbt_builds_in_another_place_names_no_layout(
    resources: Dict[str, str], technique: Optional[str], caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(partition="loaned_on")
    contract["builds"][0]["execution"]["runtime"]["resources"] = resources
    assert not set(_loans_config(contract, technique)) & {*_LAYOUT_KEYS, "labels", "contract"}
    assert "library-prod.lending.loans" in caplog.text


@_TECHNIQUES
def test_the_same_placeholder_on_both_sides_is_one_place(technique: Optional[str]) -> None:
    contract = _contract(partition="loaned_on")
    contract["exposes"][0]["binding"]["location"].update(
        project="{{ env.PROJECT }}", dataset="${DATASET}"
    )
    contract["builds"][0]["execution"]["runtime"]["resources"] = {"dataset": "{{ env.DATASET }}"}
    assert "partition_by" in _loans_config(contract, technique)


def test_a_table_without_a_project_is_where_the_variables_of_opentofu_say() -> None:
    contract = _contract(partition="loaned_on")
    del contract["exposes"][0]["binding"]["location"]["project"]
    assert "partition_by" in _loans_config(contract, None)


def test_a_table_that_no_model_is_certain_to_fill_is_named(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A model with the table's name, which another expose describes or another build writes."""
    contract = _contract(partition="loaned_on", table="loans_2026")
    other = copy.deepcopy(_contract(partition="loaned_on")["exposes"][0])
    other["exposeId"] = "loans_out"
    contract["exposes"].append(other)
    assert not set(_loans_config(contract, None)) & set(_LAYOUT_KEYS)
    assert "'loans_out'" in caplog.text
    caplog.clear()
    templated = _contract(partition="loaned_on", table="{{ env.LOANS_TABLE }}")
    assert not set(_loans_config(templated, None)) & set(_LAYOUT_KEYS)
    assert "'loans'" in caplog.text and "layout_skipped" in caplog.text


def test_a_layout_that_the_module_refuses_is_said_only_where_a_model_fills_the_table() -> None:
    contract = _contract(partition="branch")
    with pytest.raises(ValueError, match="'branch'"):
        DbtEngine().generate(contract, contract["builds"][0])
    contract["exposes"][0]["binding"]["location"]["table"] = "loans_2026"
    assert DbtEngine().generate(contract, contract["builds"][0])


@pytest.mark.parametrize(
    "config",
    [
        "alias='loans_history'",
        "materialized='table', schema=\"archive\"",
        "tags=['a'], partition_by={'field': 'loaned_on'}, database='library-raw'",
    ],
)
def test_a_model_that_names_its_own_table_gets_no_layout(
    config: str, caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(partition="loaned_on")
    sql = "{{ config(CONFIG) }} select 1 as loan_id".replace("CONFIG", config)
    contract["builds"][0].update(id="loans", pattern="embedded-logic", properties={"sql": sql})
    assert not set(_model(contract)["config"]) & {*_LAYOUT_KEYS, "labels", "contract"}
    assert "names a table, dataset or project itself" in caplog.text


def test_the_version_in_a_table_name_is_written_as_dbt_writes_it() -> None:
    contract = _contract(partition="loaned_on", version="1.0", table="loans_v1_0")
    assert "partition_by" in _model(contract)["config"]


def test_another_adapter_names_no_layout() -> None:
    contract = _contract(partition="loaned_on", cluster=["branch"])
    for adapter in ("duckdb", "snowflake", None):
        files = generate_schema_yml(contract, adapter=adapter, emitted_models={"loans"})
        [model] = yaml.safe_load(files["models/marts/schema.yml"])["models"]
        assert not set(model["config"]) & {*_LAYOUT_KEYS, "labels", "contract"}


def test_the_labels_say_whose_table_it_is_and_no_more() -> None:
    """One generated project serves several environments, so it names none, nor the contract's own
    labels: the next apply puts those back. The values are the module's own."""
    contract = _contract()
    contract.update(domain="lending", labels={"cost_center": "42"})
    declared = _module_table(contract)["labels"]
    labels = _model(contract)["config"]["labels"]
    assert set(labels) == {"managed_by", "fluid_product_id", "fluid_product_hash"}
    assert labels == {key: declared[key] for key in labels}
    assert {"fluid_domain", "cost_center"} <= set(declared)


def test_a_required_column_stays_required_through_the_model_s_contract() -> None:
    model = _model(_contract())
    assert model["config"]["contract"] == {"enforced": True}
    columns = {column["name"]: column.get("constraints") for column in model["columns"]}
    assert columns.pop("loan_id") == [{"type": "not_null"}]
    assert not any(columns.values())


def test_a_table_without_a_required_column_gets_no_contract() -> None:
    """There is nothing to lose, and a contract stops a model whose columns differ."""
    assert "contract" not in _model(_optional(_contract(partition="loaned_on")))["config"]


@pytest.mark.parametrize("case", [{"table": "loans_2026"}, {"version": "1"}], ids=str)
def test_a_model_that_fills_another_table_gets_no_contract(case: Dict[str, Any]) -> None:
    config = _model(_contract(**case))["config"]
    assert not set(config) & {"contract", "labels"}


def _with_column(contract: Dict[str, Any], **column: Any) -> Dict[str, Any]:
    contract["exposes"][0]["contract"] = {"schema": [*_SCHEMA, column]}
    return contract


@pytest.mark.parametrize(
    "column",
    [
        {"name": "tags", "type": "array", "element": {"type": "string"}},
        {"name": "shelf", "type": "struct", "fields": [{"name": "row", "type": "string"}]},
    ],
    ids=["array", "struct"],
)
def test_a_table_with_a_nested_column_gets_its_layout_and_no_contract(
    column: Dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """The contract would name the type ``json``, which stops every build of a correct model."""
    contract = _with_column(_contract(partition="loaned_on"), **column)
    contract["builds"][0].update(
        id="loans", pattern="embedded-logic", properties={"sql": "select 1 as loan_id"}
    )
    model = _model(contract)
    assert "contract" not in model["config"] and "partition_by" in model["config"]
    assert f"column {column['name']!r} is nested" in caplog.text


@pytest.mark.parametrize("name", ["order", "Kunden-Nr", "loan_id"])
def test_a_contract_quotes_the_column_names_that_need_it(name: str) -> None:
    contract = _with_column(_contract(), name=name, type="string") if name != "loan_id" else None
    [column] = [c for c in _model(contract or _contract())["columns"] if c["name"] == name]
    assert column.get("quote") is (None if name == "loan_id" else True)


@pytest.mark.parametrize("name", ["order", "Kunden-Nr"])
@pytest.mark.parametrize("key", ["partitionBy", "cluster_by"])
def test_a_layout_by_a_column_that_needs_quotes_is_refused(name: str, key: str) -> None:
    """dbt-bigquery writes these names without quotes, so the build fails after the drop."""
    contract = _with_column(_contract(cluster=["branch"]), name=name, type="date")
    binding = contract["exposes"][0]["binding"]
    if key == "partitionBy":
        binding["location"][key] = [name]
    else:
        binding["properties"][key] = [name]
    with pytest.raises(ValueError, match="without quotes") as refused:
        DbtEngine().generate(contract, contract["builds"][0])
    assert repr(name) in str(refused.value)


def test_the_reserved_words_are_those_of_sqlglot() -> None:
    bigquery = pytest.importorskip("sqlglot.dialects.bigquery").BigQuery
    assert {word.lower() for word in bigquery.Generator.RESERVED_KEYWORDS} == _RESERVED


def test_dbt_accepts_the_model_when_it_is_made_incremental() -> None:
    """dbt refuses an incremental model with a contract and its own default for changed columns."""
    config = _model(_contract())["config"]
    model_config = pytest.importorskip("dbt.artifacts.resources.v1.model").ModelConfig
    made = model_config.from_dict({**config, "materialized": "incremental"})
    assert made.contract.enforced and made.on_schema_change == "append_new_columns"


def test_a_model_that_cannot_take_a_contract_says_so(caplog: pytest.LogCaptureFixture) -> None:
    contract = _contract()
    contract["exposes"][0]["contract"] = {
        "schema": _SCHEMA,
        "dq": {"rules": [{"id": "known", "type": "completeness", "selector": "shelf_mark"}]},
    }
    assert "contract" not in _model(contract)["config"]
    assert "would have to replace the table" in caplog.text


def _optional(contract: Dict[str, Any]) -> Dict[str, Any]:
    columns = [
        {key: value for key, value in column.items() if key != "required"} for column in _SCHEMA
    ]
    contract["exposes"][0]["contract"] = {"schema": columns}
    return contract


def _rebuild(fake: Any, model: Dict[str, Any]) -> None:  # noqa: F811
    """Leave the stored table as dbt-bigquery's CREATE OR REPLACE TABLE does: what ``model`` says
    of the layout and the labels and nothing else, a column REQUIRED only under an enforced
    contract with ``not_null``, and no description. The build succeeds here, and the column types
    are those the table had: a build that fails, or one that writes another type, is not shown."""
    key = (PROJECT, "lending", "loans")
    table = copy.deepcopy(fake.tables[key])
    config = model.get("config") or {}
    for gone in ("timePartitioning", "clustering", "labels", "description"):
        table.pop(gone, None)
    if config.get("partition_by"):
        table["timePartitioning"] = {"type": "DAY", "field": config["partition_by"]["field"]}
    if config.get("cluster_by"):
        table["clustering"] = {"fields": config["cluster_by"]}
    if config.get("labels"):
        table["labels"] = dict(config["labels"])
    held = {
        column["name"]
        for column in model.get("columns") or []
        if "contract" in config and {"type": "not_null"} in (column.get("constraints") or [])
    }
    for field in table["schema"]["fields"]:
        field["mode"] = "REQUIRED" if field["name"] in held else "NULLABLE"
        field.pop("description", None)
    fake.tables[key] = table


def _planned_for_the_table(workdir: Any, env: Dict[str, str]) -> Any:
    plan = _plan(workdir, env)
    [change] = [
        item["change"]
        for address, item in plan["changes"].items()
        if address.startswith("google_bigquery_table.")
    ]
    before, after = change["before"] or {}, change["after"] or {}
    return change["actions"], {key for key in after if after[key] != before.get(key)}


def _case(required: bool, partitioned: bool, clustered: bool) -> Dict[str, Any]:
    contract = _contract(
        partition="loaned_on" if partitioned else None,
        cluster=["branch"] if clustered else None,
        retention="P30D" if partitioned else None,
    )
    contract["exposes"][0]["binding"]["location"]["project"] = PROJECT
    contract = contract if required else _optional(contract)
    schema = copy.deepcopy(contract["exposes"][0]["contract"]["schema"])
    schema[0]["description"] = "The number on the loan slip"
    contract["exposes"][0]["contract"] = {"schema": schema}
    return contract


_NEEDS_TOFU = pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH")


@pytest.mark.integration
@_NEEDS_TOFU
@pytest.mark.parametrize(
    ("required", "partitioned", "clustered"), list(itertools.product([True, False], repeat=3))
)
def test_the_apply_after_a_build_never_replaces_the_table(
    required: bool,
    partitioned: bool,
    clustered: bool,
    tmp_path: Any,
    fake: Any,  # noqa: F811
    tofu_env: Dict[str, str],  # noqa: F811
) -> None:
    """The real provider's plan. Labels, descriptions and the expiry come back in place."""
    contract = _case(required, partitioned, clustered)
    _live(contract, tmp_path, fake, tofu_env)
    _rebuild(fake, _model(contract))
    actions, changed = _planned_for_the_table(tmp_path, tofu_env)
    assert actions == ["update"]
    in_place = {"labels", "effective_labels", "terraform_labels", "schema"}
    assert changed <= in_place | ({"time_partitioning"} if partitioned else set())
    _apply(tmp_path, tofu_env)
    kept = fake.tables[(PROJECT, "lending", "loans")].get("timePartitioning") or {}
    assert kept.get("expirationMs") == ("2592000000" if partitioned else None)
    assert _planned_for_the_table(tmp_path, tofu_env)[0] == ["no-op"]


@pytest.mark.integration
@_NEEDS_TOFU
def test_a_partition_column_for_a_table_by_ingestion_time_replaces_it(
    tmp_path: Any, fake: Any, tofu_env: Dict[str, str]  # noqa: F811
) -> None:
    """The upgrade note says to copy the table and to allow this one replacement."""
    contract = _case(False, False, False)
    contract["exposes"][0]["lifecycle"] = {"retention": "P30D", "expire": True}
    _live(contract, tmp_path, fake, tofu_env)
    contract["exposes"][0]["binding"]["location"]["partitionBy"] = ["loaned_on"]
    _write(contract, tmp_path, fake.endpoint)
    assert "delete" in _planned_for_the_table(tmp_path, tofu_env)[0]
    _apply(tmp_path, tofu_env)
    _rebuild(fake, _model(contract))
    assert _planned_for_the_table(tmp_path, tofu_env)[0] == ["update"]


@pytest.mark.integration
@_NEEDS_TOFU
def test_the_way_out_for_a_table_that_an_earlier_project_rebuilt(
    tmp_path: Any, fake: Any, tofu_env: Dict[str, str]  # noqa: F811
) -> None:
    """Without the new project the apply plans to replace the table, which the data-loss gate
    refuses. One dbt run of the new project, then the apply changes it in place."""
    contract = _case(True, True, True)
    _live(contract, tmp_path, fake, tofu_env)
    _rebuild(fake, {})
    assert "delete" in _planned_for_the_table(tmp_path, tofu_env)[0]
    _rebuild(fake, _model(contract))
    assert _planned_for_the_table(tmp_path, tofu_env)[0] == ["update"]
    stored = fake.tables[(PROJECT, "lending", "loans")]
    assert stored["timePartitioning"]["field"] == "loaned_on"
    assert [f["mode"] for f in stored["schema"]["fields"]].count("REQUIRED") == 1
