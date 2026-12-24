# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What ``fluid publish --target openmetadata`` sends is what OpenMetadata accepts.

The mock server holds every table request against OpenMetadata's own ``createTable.json``
(``tests/fixtures/openmetadata``), and refuses the custom properties and tags it does not know,
as the server does. No live server was asked.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.api.catalog_publication import CatalogPublicationPayload
from fluid_build.build_runners.catalog_registrars import OpenMetadataRegistrar
from fluid_build.build_runners.catalog_registrars._openmetadata_model import (
    column_type,
    database_schema_problem,
    name_parts,
    quoted_name,
)
from fluid_build.build_runners.catalog_registrars._request_plan import PlanRefused
from tests._infrastructure.respx_fixtures import openmetadata_table_validator

pytestmark = pytest.mark.unit

SCHEMA = "warehouse.garden.public"
VENDORED = Path(__file__).resolve().parents[1] / "fixtures" / "openmetadata"


def _registrar(**kwargs: Any) -> OpenMetadataRegistrar:
    settings = {"base_url": "https://openmetadata.test", "database_schema": SCHEMA, **kwargs}
    return OpenMetadataRegistrar(**settings)


def _expose(name: str = "plants", **location: Any) -> Dict[str, Any]:
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": "snowflake", "format": "snowflake_table", "location": location},
        "contract": {
            "schema": [
                {"name": "plant_id", "type": "varchar(20)", "description": "key"},
                {"name": "price", "type": "decimal(12,2)"},
            ]
        },
    }


def _payload(*exposes: Dict[str, Any], product: str = "garden.shop", **extra: Any) -> Any:
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": product,
        "name": "Garden shop",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "exposes": list(exposes) or [_expose()],
        **extra,
    }
    return CatalogPublicationPayload.from_contract(contract, {"plant_id": ("Sensitive", "leaf")})


def _seed(mock: Any, **table: Any) -> None:
    """A table OpenMetadata already has."""
    seeded = {"name": "plants", "databaseSchema": SCHEMA, "columns": [], **table}
    mock.tables.append({**seeded, "fullyQualifiedName": f"{SCHEMA}.{seeded['name']}"})


class TestTheRequest:
    def test_a_publish_is_accepted_and_complete(self, openmetadata_mock) -> None:
        result = _registrar().register_payload(_payload())

        assert result.succeeded, result.error
        (table,) = openmetadata_mock.tables
        assert table["databaseSchema"] == SCHEMA
        assert table["extension"]["fluid_product_id"] == "garden.shop"
        plant, price = table["columns"]
        assert (plant["dataType"], plant["dataLength"], plant["description"]) == (
            "VARCHAR",
            20,
            "key",
        )
        assert plant["tags"] == [
            {
                "tagFQN": "PII.Sensitive",
                "source": "Classification",
                "labelType": "Automated",
                "state": "Confirmed",
            }
        ]
        assert (price["dataType"], price["precision"], price["scale"]) == ("DECIMAL", 12, 2)
        assert price["dataTypeDisplay"] == "decimal(12,2)"

    def test_the_planned_body_is_valid_too(self) -> None:
        bodies = [
            request.body
            for request in _registrar().plan(_payload())
            if request.path == "/api/v1/tables"
        ]

        assert len(bodies) == 1
        assert list(openmetadata_table_validator().iter_errors(bodies[0])) == []

    def test_the_validator_refuses_the_body_sent_before(self) -> None:
        body = {"name": "plants", "fullyQualifiedName": "forge.x.plants", "columns": []}

        found = " ".join(e.message for e in openmetadata_table_validator().iter_errors(body))
        assert "databaseSchema" in found and "fullyQualifiedName" in found

    @pytest.mark.parametrize("run", ["register_payload", "plan"])
    @pytest.mark.parametrize(
        "place", [None, "public", "garden.public", "a.warehouse.garden.public", "garden..public"]
    )
    def test_without_the_three_names_of_a_schema_nothing_is_sent(
        self, openmetadata_mock, run, place
    ) -> None:
        registrar = _registrar(database_schema=place)

        if run == "plan":
            with pytest.raises(PlanRefused, match="FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA"):
                registrar.plan(_payload())
        else:
            result = registrar.register_payload(_payload())
            assert not result.succeeded
            assert "service.database.schema" in (result.error or "")
            assert repr(place) in (result.error or "") or place is None
        assert openmetadata_mock.calls == []

    def test_a_name_with_a_dot_in_it_is_one_of_the_three(self) -> None:
        assert database_schema_problem('"eu.warehouse".garden.public') is None


class TestTheTableName:
    def test_it_is_the_table_of_the_binding(self, openmetadata_mock) -> None:
        payload = _payload(_expose("plants", table="PLANTS_V2"), _expose("orders"))

        assert _registrar().register_payload(payload).succeeded
        assert [t["name"] for t in openmetadata_mock.tables] == ["PLANTS_V2", "orders"]

    def test_the_second_expose_of_a_table_is_skipped_and_named(
        self, openmetadata_mock, caplog
    ) -> None:
        payload = _payload(_expose("raw", table="PLANTS"), _expose("clean", table="plants"))

        result = _registrar().register_payload(payload)

        assert result.succeeded
        assert [t["name"] for t in openmetadata_mock.tables] == ["PLANTS"]
        assert result.metadata["exposes_skipped"] == {
            "clean": "it is on the table of the expose raw"
        }
        assert "clean is not published" in caplog.text

    def test_a_topic_is_no_table(self, openmetadata_mock) -> None:
        topic = _expose("events", topic="garden.events")

        mixed = _registrar().register_payload(_payload(topic, _expose()))
        alone = _registrar().register_payload(_payload(topic))

        assert mixed.succeeded and list(mixed.metadata["exposes_skipped"]) == ["events"]
        assert not alone.succeeded and "events: it is no table with columns" in alone.error
        assert [t["name"] for t in openmetadata_mock.tables] == ["plants"]

    @pytest.mark.parametrize(
        "location",
        [
            {"table": "plants", "schema": "mart"},
            {"table": "plants", "dataset": "mart"},
            {"table": "mart.plants"},
            {"table": "plants", "schema": "public", "database": "mart"},
            {"table": "plants", "dataset": "public", "project": "mart"},
            {"table": "mart.public.plants"},
            {"table": "plants", "namespace": "mart"},
        ],
    )
    def test_a_table_of_another_schema_is_refused_before_anything_is_sent(
        self, openmetadata_mock, location
    ) -> None:
        result = _registrar().register_payload(_payload(_expose(**location)))

        assert not result.succeeded and "is in mart" in result.error
        assert openmetadata_mock.calls == []

    def test_the_schema_of_the_binding_may_be_spelt_in_another_case(
        self, openmetadata_mock
    ) -> None:
        payload = _payload(_expose(schema="PUBLIC", table="Garden.Public.plants"))

        assert _registrar().register_payload(payload).succeeded
        assert openmetadata_mock.tables[0]["name"] == "plants"
        assert name_parts('svc."a.b"."sales.eu"') == ["svc", "a.b", "sales.eu"]

    def test_a_glue_database_is_the_schema(self, openmetadata_mock) -> None:
        def publish(database: str, key: str = "database") -> Any:
            expose = _expose(table="plants", **{key: database})
            expose["binding"].update(platform="aws", format="glue_table")
            return _registrar().register_payload(_payload(expose))

        assert publish("public").succeeded
        assert "is in hr" in publish("hr").error
        assert "is in hr" in publish("hr", key="glue_database").error

    def test_a_table_ingested_in_upper_case_is_the_same_table(self, openmetadata_mock) -> None:
        _seed(openmetadata_mock, name="PLANTS")

        assert _registrar().register_payload(_payload()).succeeded
        (table,) = openmetadata_mock.tables
        assert table["name"] == "PLANTS" and table["extension"]["fluid_layer"] == "Gold"

    @pytest.mark.parametrize(
        ("platform", "format_", "one"),
        [
            ("snowflake", "snowflake_table", True),
            ("aws", "glue_table", True),
            ("databricks", "delta_table", True),
            ("postgres", "postgres_table", True),
            ("gcp", "bigquery_table", False),
            ("other", "other", False),
        ],
    )
    def test_another_spelling_is_another_table_where_names_keep_their_case(
        self, openmetadata_mock, platform, format_, one
    ) -> None:
        def expose(name: str) -> Dict[str, Any]:
            made = _expose(name.lower() + "_" + str(name.isupper()), table=name)
            made["binding"].update(platform=platform, format=format_)
            return made

        _seed(openmetadata_mock, name="ORDERS")
        assert _registrar().register_payload(_payload(expose("orders"))).succeeded
        there = [table["name"] for table in openmetadata_mock.tables]
        assert there == (["ORDERS"] if one else ["ORDERS", "orders"])
        assert ("extension" in openmetadata_mock.tables[0]) is one

        both = _registrar().register_payload(_payload(expose("orders"), expose("ORDERS")))
        assert both.succeeded and ("exposes_skipped" in both.metadata) is one

    def test_a_bigquery_dataset_in_another_case_is_another_dataset(self, openmetadata_mock) -> None:
        expose = _expose(table="plants", dataset="PUBLIC")
        expose["binding"].update(platform="gcp", format="bigquery_table")

        assert "is in PUBLIC" in _registrar().register_payload(_payload(expose)).error
        assert openmetadata_mock.calls == []

    def test_a_name_with_a_dot_is_found_again(self, openmetadata_mock) -> None:
        result = _registrar().register_payload(_payload(_expose("eu.plants")))

        assert result.succeeded and "partial" not in result.metadata
        assert openmetadata_mock.tables[0]["fullyQualifiedName"] == f'{SCHEMA}."eu.plants"'
        assert quoted_name('a"b') == '"a""b"' and quoted_name("plants") == "plants"


class TestATableThatIsThere:
    def test_one_that_ingestion_made_is_only_added_to(self, openmetadata_mock, caplog) -> None:
        """The normal case: OpenMetadata's own ingestion made it, and people have worked on it."""
        openmetadata_mock.custom_properties.append("steward_note")
        openmetadata_mock.tags.append("Tier.Tier1")
        label = {
            "tagFQN": "Tier.Tier1",
            "source": "Classification",
            "labelType": "Manual",
            "state": "Confirmed",
        }
        price = {
            "name": "PRICE",
            "dataType": "STRUCT",
            "description": "net of VAT",
            "constraint": "NOT_NULL",
            "tags": [label],
            "children": [{"name": "amount", "dataType": "INT"}],
        }
        table = {
            "description": "Curated by the steward",
            "tableType": "Regular",
            "tableConstraints": [{"constraintType": "PRIMARY_KEY", "columns": ["PRICE"]}],
            "tags": [label],
            "columns": [
                price,
                {"name": "plant_id", "dataType": "VARCHAR", "dataLength": 20, "tags": []},
                {"name": "loaded_at", "dataType": "TIMESTAMP"},
            ],
            "extension": {"steward_note": "keep"},
        }
        _seed(openmetadata_mock, **table)

        result = _registrar().register_payload(_payload(description="Plants we sell"))

        assert result.succeeded, result.error
        assert "put_table" not in openmetadata_mock.calls
        (found,) = openmetadata_mock.tables
        for untouched in ("description", "tableType", "tableConstraints", "tags"):
            assert found[untouched] == table[untouched]
        assert found["columns"][0] == price and found["columns"][2] == table["columns"][2]
        assert found["columns"][1]["description"] == "key"
        assert [tag["tagFQN"] for tag in found["columns"][1]["tags"]] == ["PII.Sensitive"]
        assert found["extension"]["steward_note"] == "keep"
        assert found["extension"]["fluid_product_id"] == "garden.shop"
        assert result.metadata["kept_in_catalog"] == {
            f"{SCHEMA}.plants": [
                "the description of the table",
                "the type of column PRICE (STRUCT there, decimal(12,2) in the contract)",
                "columns the contract does not have (loaded_at)",
            ]
        }
        assert "It has: the description of the table; the type" in caplog.text

    def test_a_tag_of_the_same_classification_stays_and_is_named(self, openmetadata_mock) -> None:
        """PII takes one tag at a time: a second one would fail the whole publish."""
        openmetadata_mock.tags.append("PII.NonSensitive")
        label = {
            "tagFQN": "PII.NonSensitive",
            "source": "Classification",
            "labelType": "Derived",
            "state": "Suggested",
        }
        column = {"name": "plant_id", "dataType": "VARCHAR", "dataLength": 50, "tags": [label]}
        exact = {"name": "price", "dataType": "INT"}
        other = {"name": "Price", "dataType": "DECIMAL", "precision": 12, "scale": 2}
        _seed(openmetadata_mock, columns=[column, exact, other])

        result = _registrar().register_payload(_payload())

        assert result.succeeded, result.error
        assert openmetadata_mock.tables[0]["columns"][0]["tags"] == [label]
        assert result.metadata["kept_in_catalog"][f"{SCHEMA}.plants"] == [
            "the tag PII.NonSensitive of column plant_id (PII.Sensitive in the contract)",
            "the type of column plant_id (VARCHAR there, varchar(20) in the contract)",
            "the type of column price (INT there, decimal(12,2) in the contract)",
            "columns the contract does not have (Price)",
        ]

    @pytest.mark.parametrize("inherited", [False, True])
    def test_a_stewards_data_contract_is_not_written_over(
        self, openmetadata_mock, caplog, inherited
    ) -> None:
        # Named as forge's own would be: a name does not say who wrote a contract.
        openmetadata_mock.entity_contracts["om-1"] = {"name": "plants", "inherited": inherited}
        _seed(openmetadata_mock)

        _registrar().register_payload(_payload())
        result = _registrar().register_payload(_payload())

        assert result.succeeded
        assert bool(openmetadata_mock.odcs_contracts) is inherited
        if not inherited:
            assert "'plants'" in result.metadata["odcs_contract_degraded"]["plants"]
            assert result.metadata["partial"] and "It is kept" in caplog.text

    def test_forges_own_data_contract_follows_a_new_title(self, openmetadata_mock) -> None:
        for title in ("Plants", "All our plants"):
            result = _registrar().register_payload(_payload({**_expose(), "title": title}))
            assert result.succeeded and "partial" not in result.metadata

        assert len(openmetadata_mock.odcs_contracts) == 2
        assert openmetadata_mock.tables[0]["extension"]["fluid_data_contract"] == "Plants"

    def test_a_deleted_spelling_does_not_hide_the_live_table(self, openmetadata_mock) -> None:
        _seed(openmetadata_mock, deleted=True)
        _seed(openmetadata_mock, name="PLANTS")

        assert _registrar().register_payload(_payload()).succeeded
        assert "extension" not in openmetadata_mock.tables[0]
        assert openmetadata_mock.tables[1]["extension"]["fluid_layer"] == "Gold"

    def test_an_escaped_description_is_the_same_description(self, openmetadata_mock) -> None:
        payload = _payload(description="Price < 100")
        _registrar().register_payload(payload)
        openmetadata_mock.tables[0]["description"] = "Price &lt; 100"

        assert "kept_in_catalog" not in _registrar().register_payload(payload).metadata

    def test_a_column_only_the_contract_has_is_added(self, openmetadata_mock) -> None:
        _seed(openmetadata_mock, columns=[{"name": "loaded_at", "dataType": "TIMESTAMP"}])

        assert _registrar().register_payload(_payload()).succeeded
        names = [column["name"] for column in openmetadata_mock.tables[0]["columns"]]
        assert names == ["loaded_at", "plant_id", "price"]

    def test_a_deleted_table_is_not_brought_back(self, openmetadata_mock) -> None:
        _seed(openmetadata_mock, deleted=True)

        result = _registrar().register_payload(_payload())

        assert not result.succeeded and "was deleted" in result.error
        assert not {"put_table", "patch_table"} & set(openmetadata_mock.calls)

    def test_a_deleted_table_of_another_product_names_that_product(self, openmetadata_mock) -> None:
        _seed(openmetadata_mock, deleted=True, extension={"fluid_product_id": "garden.stock"})

        assert "garden.stock" in _registrar().register_payload(_payload()).error

    def test_another_products_table_is_refused_and_both_are_named(self, openmetadata_mock) -> None:
        _seed(openmetadata_mock, extension={"fluid_product_id": "garden.stock"})

        result = _registrar().register_payload(_payload())

        assert not result.succeeded
        assert "garden.stock" in result.error and "garden.shop" in result.error
        assert "put_table" not in openmetadata_mock.calls

    def test_a_second_publish_of_one_product_goes_through(self, openmetadata_mock) -> None:
        assert _registrar().register_payload(_payload(version="1.0.0")).succeeded
        first = openmetadata_mock.tables[0]["extension"]["odcs_contract"]
        assert _registrar().register_payload(_payload(name="Garden shop, new")).succeeded

        (table,) = openmetadata_mock.tables
        assert table["extension"]["odcs_contract"] != first
        assert openmetadata_mock.calls.count("put_table") == 1

    def test_no_table_is_ever_deleted_its_own_included(self, openmetadata_mock) -> None:
        assert _registrar().register_payload(_payload()).succeeded
        before = list(openmetadata_mock.calls)

        result = _registrar().unregister("garden.shop", "plants")

        assert not result.succeeded and "delete the table in OpenMetadata" in result.error
        assert openmetadata_mock.calls == before and openmetadata_mock.deletions == []


class TestWhatTheServerDoesNotKnow:
    def test_unknown_properties_and_tags_are_left_out_and_named(
        self, openmetadata_mock, caplog
    ) -> None:
        openmetadata_mock.custom_properties = ["fluid_layer"]

        with caplog.at_level(logging.WARNING):
            result = _registrar().register_payload(_payload(tags=["Tier.Tier1", "garden"]))

        assert result.succeeded, result.error
        assert openmetadata_mock.tables[0]["extension"] == {"fluid_layer": "Gold"}
        assert "fluid_product_id" in result.metadata["custom_properties_left_out"]
        assert result.metadata["tags_left_out"] == ["PII.leaf", "Tier.Tier1", "garden"]
        said = " ".join(record.getMessage() for record in caplog.records)
        assert said.count("cannot tell whether a table belongs to another data product") == 1
        assert "'Tier.Tier1'" in said and "odcs_contract" in said

    def test_nothing_is_said_when_nothing_is_left_out(self, openmetadata_mock, caplog) -> None:
        openmetadata_mock.tags.append("PII.leaf")

        with caplog.at_level(logging.WARNING):
            result = _registrar().register_payload(_payload())

        assert not {"custom_properties_left_out", "tags_left_out"} & result.metadata.keys()
        assert "OpenMetadata has no" not in caplog.text


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("string", {"dataType": "STRING"}),
        ("INT64", {"dataType": "BIGINT"}),
        ("NUMBER(38,0)", {"dataType": "NUMBER", "precision": 38, "scale": 0}),
        ("numeric(10)", {"dataType": "NUMERIC", "precision": 10, "scale": 0}),
        ("character varying(255)", {"dataType": "VARCHAR", "dataLength": 255}),
        ("varchar", {"dataType": "STRING"}),
        ("binary", {"dataType": "BYTES"}),
        ("timestamp_ntz(9)", {"dataType": "TIMESTAMP"}),
        ("timestamp with time zone", {"dataType": "TIMESTAMPZ"}),
        ("double precision", {"dataType": "DOUBLE"}),
        ("array<string>", {"dataType": "ARRAY", "arrayDataType": "STRING"}),
        ("ARRAY<STRUCT<a INT64>>", {"dataType": "ARRAY", "arrayDataType": "UNKNOWN"}),
        ("array", {"dataType": "ARRAY", "arrayDataType": "UNKNOWN"}),
        ("map<string,int>", {"dataType": "MAP"}),
        ("struct<a:int>", {"dataType": "UNKNOWN"}),
        ("", {"dataType": "STRING"}),
    ],
)
def test_a_column_type_in_openmetadatas_words(native: str, expected: Dict[str, Any]) -> None:
    found = column_type(native)
    displayed = found.pop("dataTypeDisplay")

    assert displayed == (native or "string")
    assert found == expected
    body = {
        "name": "t",
        "databaseSchema": SCHEMA,
        "columns": [{"name": "c", "dataTypeDisplay": native, **found}],
    }
    assert list(openmetadata_table_validator().iter_errors(body)) == []


@pytest.mark.parametrize("complete", [True, False])
def test_an_environment_without_the_schema_leaves_it_to_the_configuration(
    monkeypatch, complete
) -> None:
    """The acquisition publish asks the environment first and the ``catalogs`` block after it."""
    from fluid_build.build_runners.catalog_registrars import build_registrar

    monkeypatch.setenv("FLUID_CATALOG_OPENMETADATA_URL", "https://openmetadata.test")
    monkeypatch.delenv("FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA", raising=False)
    if complete:
        monkeypatch.setenv("FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA", SCHEMA)

    registrar = build_registrar("openmetadata")

    assert (registrar.database_schema if complete else registrar) == (SCHEMA if complete else None)


def test_the_vendored_files_are_the_published_ones() -> None:
    readme = (VENDORED / "README.md").read_text(encoding="utf-8")
    listed = dict(re.findall(r"\| `([^`]+\.json)` \| `([0-9a-f]{64})` \|", readme))
    root = VENDORED / "schema-2.1.2"
    files: List[Path] = sorted(root.rglob("*.json"))

    found = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in files
    }
    assert found == listed
    assert all(json.loads(path.read_text(encoding="utf-8")) for path in files)
