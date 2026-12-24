# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The operator lists the host of a REST, Nessie or Hive catalog, with and without
``sink.catalogAuth``. Every test reads a contract only."""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV as HOST_ALLOWLIST
from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
    iceberg_sink_preflight,
    validate_iceberg_sink,
)
from tests.build_runners.test_iceberg_sink_credential_receivers import _MAPS, _contract

pytestmark = [pytest.mark.unit]

_HOST = "catalog.elsewhere.example"


@pytest.fixture(autouse=True)
def _the_operator_lists_nothing(monkeypatch):
    monkeypatch.delenv(HOST_ALLOWLIST, raising=False)


def _at(uri: str) -> Dict[str, Any]:
    contract = _contract(_MAPS[0], {}, auth=None)
    contract["exposes"][0]["binding"]["location"]["uri"] = uri
    return contract


def _said(contract: Dict[str, Any]) -> list:
    errors, warnings = validate_iceberg_sink(contract)
    assert not [e for e in errors if "catalog requests" in e]
    return [w for w in warnings if "catalog requests" in w]


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_the_catalog_of_the_binding_is_listed_or_stops_the_run(monkeypatch, scheme):
    contract = _at(f"{scheme}://{_HOST}:8181/catalog")
    (warning,) = _said(contract)
    assert f"binding.location.uri names '{_HOST}'" in warning
    assert _HOST in iceberg_sink_preflight(contract, "ingest")
    monkeypatch.setenv(HOST_ALLOWLIST, "elsewhere.example")
    assert _said(contract) == []
    assert iceberg_sink_preflight(contract, "ingest") is None


@pytest.mark.parametrize("where", _MAPS)
def test_so_is_one_that_an_override_names(where):
    contract = _contract(where, {"uri": f"http://{_HOST}/v1"}, auth=None)
    assert any(_HOST in warning for warning in _said(contract))
    assert _HOST in iceberg_sink_preflight(contract, "ingest")


@pytest.mark.parametrize(
    "uris", [f"thrift://{_HOST}:9083", f"thrift://localhost:9083, thrift://{_HOST}:9083"]
)
def test_so_is_every_hive_metastore(uris):
    for where, key in ((_MAPS[2], "uri"), (_MAPS[2], "hive.metastore.uris")):
        (warning,) = [w for w in _said(_contract(where, {key: uris}, auth=None)) if _HOST in w]
        assert f"{key} names '{_HOST}'" in warning


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "10.0.0.5", "[::1]"])
def test_a_near_catalog_needs_no_entry(host):
    contract = _at(f"http://{host}:8181/catalog")
    assert _said(contract) == [] and iceberg_sink_preflight(contract, "ingest") is None


def test_with_catalog_auth_the_host_is_named_once():
    contract = _contract(_MAPS[0], {}, auth="bearer")
    assert _said(contract) == []
    assert "catalog.library.example" in iceberg_sink_preflight(contract, "ingest")


@pytest.mark.parametrize(
    "uri",
    [
        "https://storage.googleapis.com/shelf",
        "https://library.blob.core.windows.net/shelf",
        "https://glue.eu-west-1.amazonaws.com/iceberg",
    ],
)
def test_another_host_of_a_cloud_is_listed(uri):
    contract = _at(uri)
    assert _said(contract) and iceberg_sink_preflight(contract, "ingest")


def test_googles_own_catalog_needs_no_entry():
    assert _said(_at("https://biglake.googleapis.com/iceberg/v1/restcatalog")) == []


def test_nessies_own_key_is_read_beside_a_near_uri():
    settings = {"uri": "http://localhost:19120/api/v1", "nessie.uri": f"https://{_HOST}/api/v1"}
    for where in _MAPS:
        contract = _contract(where, settings, auth=None)
        assert any(f"nessie.uri names '{_HOST}'" in w for w in _said(contract))
        assert _HOST in iceberg_sink_preflight(contract, "ingest")


@pytest.mark.parametrize(
    "uris",
    [
        "x://{0}:9083",
        "THRIFT://{0}:9083",
        "x:1,thrift://{0}:9083",
        "http://localhost:1/,thrift://{0}:9083",
        "jdbc:x,thrift://{0}:9083",
        "thrift://{0}:9083,",
        "jdbc://{0}:9083",
        "JDBC://{0}:9083",
    ],
)
def test_hive_takes_any_scheme_and_a_list(uris):
    contract = _contract(_MAPS[2], {"type": "hive", "uri": uris.format(_HOST)}, auth=None)
    (warning,) = _said(contract)
    assert f"names '{_HOST}'" in warning


@pytest.mark.parametrize("key", ["uri", "nessie.uri"])
@pytest.mark.parametrize("user", ["localhost,x", "localhost,https://localhost", "x"])
def test_the_host_after_a_user_part_is_not_taken_for_a_near_one(key, user):
    """The host of a URL is what follows its user part."""
    uri = f"https://{user}@{_HOST}/api/v1"
    for where in _MAPS:
        contract = _contract(where, {key: uri}, auth=None)
        assert iceberg_sink_preflight(contract, "ingest")
        errors, warnings = validate_iceberg_sink(contract)
        assert [m for m in [*errors, *warnings] if key in m]
    if key == "uri":
        assert iceberg_sink_preflight(_at(uri), "ingest")


@pytest.mark.parametrize("uri", ["jdbc:postgresql://db.elsewhere.example,db2.elsewhere.example/c"])
def test_an_address_of_another_kind_gets_no_warning(uri):
    assert _said(_contract(_MAPS[2], {"type": "jdbc", "uri": uri}, auth=None)) == []


def test_an_address_that_an_override_replaces_is_not_judged():
    contract = _contract(_MAPS[0], {"uri": "http://localhost:8181/catalog"}, auth=None)
    contract["exposes"][0]["binding"]["location"]["uri"] = f"https://{_HOST}/catalog"
    assert _said(contract) == []


def test_a_connector_that_is_no_iceberg_sink_keeps_its_metastore():
    contract = _contract(_MAPS[1], {}, auth=None)
    properties = contract["builds"][0]["properties"]
    properties["sink"] = {}
    properties["kafka-connect"] = {
        "sink_connector_config": {
            "connector.class": "io.confluent.connect.hdfs.HdfsSinkConnector",
            "hive.metastore.uris": "thrift://hive-metastore:9083",
        }
    }
    assert _said(contract) == []


@pytest.mark.parametrize("catalog", ["glue", "dynamodb", "hadoop"])
def test_a_catalog_that_reads_no_uri_needs_no_entry(catalog):
    contract = _at(f"https://{_HOST}/unused")
    contract["exposes"][0]["binding"]["location"]["catalog"] = catalog
    assert _said(contract) == []
