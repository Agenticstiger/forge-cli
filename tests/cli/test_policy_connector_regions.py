# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A region in the raw settings of a connector is asked of the sovereignty policy too. No list of
their names is whole, so name and value decide together."""

from __future__ import annotations

import pytest

from fluid_build._build_region import VIEW_KEY, build_views
from fluid_build.policy.sovereignty import placement_view, validate_sovereignty
from tests.cli.test_policy_build_regions import (  # noqa: F401 - _offline is a fixture
    AWS,
    BUILD,
    GCP,
    THERE,
    _apply,
    _contract,
    _expose,
    _load,
    _offline,
    _places,
)

pytestmark = pytest.mark.unit


class TestConnectorSettings:
    @pytest.mark.parametrize(
        ("engine", "settings", "said"),
        [
            ("meltano", {"target_config": {"location": THERE}}, "target_config.location"),
            ("meltano", {"target_config": {"s3_region": THERE}}, "target_config.s3_region"),
            *(
                ("airbyte", {"destination_config": {key: THERE}}, f"destination_config.{key}")
                for key in ("dataset_location", "s3_bucket_region", "dynamodb_region", "region")
            ),
            (
                "airbyte",
                {"destination_config": {"uploading_method": {"s3_bucket_region": THERE}}},
                "destination_config.uploading_method.s3_bucket_region",
            ),
            *(
                (
                    "kafka-connect",
                    {"sink_connector_config": {key: THERE}},
                    f"sink_connector_config.{key}",
                )
                for key in (
                    *("iceberg.catalog.client.region", "s3.region", "aws.s3.region"),
                    *("awsRegion", "aws.region.name", "value.converter.region"),
                    *("iceberg.catalog.gcp.bigquery.location", "store.region.primary"),
                    *("gcs.bucket.location", "regions"),
                )
            ),
            *(
                (
                    "debezium",
                    {
                        "server": {"sink": {"type": kind, "config": {key: THERE}}},
                    },
                    f"server.sink.config.{key}",
                )
                for kind, key in (
                    *(("iceberg", "client.region"), ("kinesis", "region")),
                    *(("pubsublite", "region"), ("bigquerybatch", "location")),
                    ("iceberg", "gcp.bigquery.location"),
                )
            ),
            (
                "debezium",
                {"extra_config": {"schema.history.internal.s3.region.name": THERE}},
                "extra_config.schema.history.internal.s3.region.name",
            ),
        ],
    )
    def test_the_raw_settings_of_a_loader(self, engine, settings, said):
        contract = _contract([_expose("fines", "gcp", GCP)], [_load("fines", engine, **settings)])
        assert _places(contract) == {f"properties.{engine}.{said}": THERE}
        valid, messages = validate_sovereignty(contract)
        assert not valid and f"{said} of build load-fines" in messages[0]

    @pytest.mark.parametrize(
        ("engine", "settings"),
        [
            ("duckdb", {"connection": {"s3": {"region": THERE}}}),
            ("kafka-connect", {"sink_connector_config": {"rest.signing-region": THERE}}),
            *(
                ("kafka-connect", {"sink_connector_config": {key: value}})
                for key, value in (
                    *(("aws.sts.region", THERE), ("awsStsRegion", THERE)),
                    *(("transforms.add.static.region", THERE), ("client.rack", THERE)),
                    ("location", "shelves/loans"),
                    # Names of tables and tags are the user's.
                    ("iceberg.table.library.loans_region_us.route-regex", "US"),
                    *(("iceberg.catalog.s3.write.tags.region", v) for v in ("emea", "US")),
                    ("s3.region", "record['region'].upper()"),
                )
            ),
            ("debezium", {"extra_config": {"database.region": THERE}}),
            ("meltano", {"target_config": {"labels": {"region": "US"}}}),
            ("airbyte", {"destination_config": {"resource_tags": {"region": "US"}}}),
        ],
    )
    def test_a_setting_that_is_no_place_there_is_left_alone(self, engine, settings):
        contract = _contract([_expose("loans", "aws", AWS)], [_load("loans", engine, **settings)])
        assert _places(contract) == {}

    @pytest.mark.parametrize("maps", ["stream_maps", "stream_map_config"])
    def test_a_column_is_no_place(self, maps):
        settings = {"target_config": {maps: {"public-loans": {"sales_region": "area_code"}}}}
        contract = _contract(
            [_expose("fines", "gcp", GCP)], [_load("fines", "meltano", **settings)]
        )
        assert _places(contract) == {}

    def test_the_overrides_of_a_catalog_are_read_too(self):
        key = "iceberg.catalog.client.region"
        build = _load("loans", "kafka-connect", iceberg_catalog_overrides={key: THERE})
        said = f"properties.kafka-connect.iceberg_catalog_overrides.{key}"
        assert _places(_contract([_expose("loans", "aws", AWS)], [build])) == {said: THERE}

    def test_each_of_a_list_counts(self):
        build = _load("fines", "airbyte", destination_config={"replica_regions": [GCP, THERE]})
        valid, messages = validate_sovereignty(_contract([_expose("fines", "gcp", GCP)], [build]))
        assert not valid and f"Region '{THERE}' not in allowed regions" in messages[0]

    def test_an_unknown_location_counts_for_bigquery_alone(self):
        build = _load("fines", "meltano", target_config={"location": "europe-north99"})
        on_bigquery = _contract([_expose("fines", "gcp", GCP)], [build])
        assert list(_places(on_bigquery).values()) == ["europe-north99"]
        assert _places(_contract([_expose("fines", "aws", AWS)], [build])) == {}

    def test_a_region_nobody_knows_counts_where_nothing_else_can_stand(self):
        unknown = {"s3.region": "eu-north-99", "s3.location": "eu-north-99"}
        build = _load("fines", "kafka-connect", sink_connector_config=unknown)
        said = "properties.kafka-connect.sink_connector_config.s3.region"
        assert _places(_contract([_expose("fines", "gcp", GCP)], [build])) == {said: "eu-north-99"}

    def test_a_mode_that_does_not_send_it_changes_nothing(self):
        """One rule for every mode: a line that is not used is easy to delete, a missed one is
        seen by nobody."""
        for engine, settings in (
            ("airbyte", {"destination_config": {"s3_bucket_region": THERE}}),
            ("debezium", {"server": {"sink": {"config": {"client.region": THERE}}}}),
        ):
            for mode in ("embedded", "bring-your-own", "managed"):
                build = _load("loans", engine, deployment={"mode": mode}, **settings)
                contract = _contract([_expose("loans", "aws", AWS)], [build])
                assert list(_places(contract).values()) == [THERE], (engine, mode)

    def test_a_value_from_the_environment_counts_when_it_is_a_region(self, tmp_path, monkeypatch):
        settings = {"sink_connector_config": {"store.location": "${PLACE}"}}
        contract = _contract(
            [_expose("fines", "gcp", GCP)], [_load("fines", "kafka-connect", **settings)]
        )
        monkeypatch.setenv("PLACE", "shelves/loans")
        assert _apply(contract, tmp_path, *BUILD)[0] is None
        monkeypatch.setenv("PLACE", THERE)
        assert "store.location of build load-fines" in _apply(contract, tmp_path, *BUILD)[0].what

    def test_the_view_holds_the_names_and_nothing_else(self):
        settings = {"sink_connector_config": {"s3.region": THERE, "aws.secret.access.key": "x"}}
        contract = _contract(
            [_expose("loans", "aws", AWS)], [_load("loans", "kafka-connect", **settings)]
        )
        view = placement_view(contract)
        assert view[VIEW_KEY] == build_views(contract)
        assert "aws.secret.access.key" not in str(view)
