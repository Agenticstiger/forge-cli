# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the Data Mesh Manager registrar puts on the wire for a contract.

Entropy Data models an ODCS quality check's ``implementation`` as a string. The
ODCS export carries the freshness rule's ``implementation`` as an object, which
is spec-valid (ODCS 3.1 and 3.2 allow either), so the export stays as it is and
the registrar adapts the body it sends. Pinned here: a dict goes out as one
deterministic string, so publishing twice sends the same bytes.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import httpx
import pytest
import respx
import yaml

from fluid_build.api.catalog_publication import CatalogPublicationPayload
from fluid_build.build_runners.catalog_registrars.datamesh_manager import (
    DataMeshManagerRegistrar,
)
from fluid_build.providers.datamesh_manager._contract_body import entropy_contract_body


def _library_contract(rule: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """A lending-library product whose loans table carries a freshness rule."""
    rule = rule or {
        "id": "loans_fresh",
        "type": "freshness",
        "selector": "_loaded_at",
        "window": "PT26H",
        "operator": "<=",
        "severity": "warning",
    }
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "gold.library.loans",
        "name": "Library loans",
        "description": "Books out on loan, per branch",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "circulation", "email": "desk@library.example"},
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/loans.parquet"},
                },
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "string"},
                        {"name": "_loaded_at", "type": "timestamp"},
                    ],
                    "dq": {"rules": [rule]},
                },
            }
        ],
    }


def _contract_puts(payload: CatalogPublicationPayload) -> List[Dict[str, Any]]:
    """The contract bodies one publish of ``payload`` sends."""
    seen = len(respx.calls)
    result = DataMeshManagerRegistrar(api_token="test-key").register_payload(payload)
    assert result.succeeded is True, result.error
    return [
        json.loads(call.request.content)
        for call in list(respx.calls)[seen:]
        if call.request.method == "PUT" and "/api/datacontracts/" in str(call.request.url)
    ]


def _implementations(contract_doc: Dict[str, Any]) -> List[Any]:
    found: List[Any] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "quality" and isinstance(value, list):
                    found.extend(q.get("implementation") for q in value if isinstance(q, dict))
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(contract_doc)
    return [value for value in found if value is not None]


def _mock_server() -> None:
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    respx.route(method="PUT").mock(return_value=httpx.Response(200, json={}))
    respx.route(method="POST").mock(return_value=httpx.Response(200, json={}))


@respx.mock
def test_a_freshness_rule_goes_out_with_a_string_implementation() -> None:
    _mock_server()
    payload = CatalogPublicationPayload.from_contract(_library_contract(), {})

    bodies = _contract_puts(payload)

    assert len(bodies) == 1
    implementations = _implementations(bodies[0])
    assert implementations, "the freshness rule did not reach the contract body"
    assert all(isinstance(value, str) for value in implementations), implementations
    assert json.loads(implementations[0]) == {
        "selector": "_loaded_at",
        "window": "PT26H",
        "operator": "<=",
    }


@respx.mock
def test_the_string_is_the_same_whatever_order_the_rule_was_written_in() -> None:
    _mock_server()
    forward = _library_contract(
        {
            "id": "loans_fresh",
            "type": "freshness",
            "selector": "_loaded_at",
            "window": "PT26H",
            "operator": "<=",
        }
    )
    backward = _library_contract(
        {
            "operator": "<=",
            "window": "PT26H",
            "selector": "_loaded_at",
            "type": "freshness",
            "id": "loans_fresh",
        }
    )

    first = _implementations(
        _contract_puts(CatalogPublicationPayload.from_contract(forward, {}))[0]
    )
    second = _implementations(
        _contract_puts(CatalogPublicationPayload.from_contract(backward, {}))[0]
    )

    assert first == second


@respx.mock
def test_publishing_twice_sends_identical_contract_bytes() -> None:
    _mock_server()
    payload = CatalogPublicationPayload.from_contract(_library_contract(), {})

    first = _contract_puts(payload)
    second = _contract_puts(payload)

    assert json.dumps(first, sort_keys=False) == json.dumps(second, sort_keys=False)


def test_an_implementation_that_is_already_a_string_is_left_alone() -> None:
    body = entropy_contract_body(
        {
            "apiVersion": "v3.1.0",
            "schema": [
                {
                    "name": "loans",
                    "quality": [{"type": "custom", "engine": "x", "implementation": "SELECT 1"}],
                }
            ],
        }
    )

    assert body["schema"][0]["quality"][0]["implementation"] == "SELECT 1"


def test_every_level_a_quality_rule_can_sit_at_is_adapted() -> None:
    """ODCS allows ``quality`` on the contract, on a schema object and on a property."""
    check = {"type": "custom", "engine": "fluid", "implementation": {"b": 2, "a": 1}}
    expected = '{"a": 1, "b": 2}'
    body = entropy_contract_body(
        {
            "quality": [dict(check)],
            "schema": [
                {
                    "name": "loans",
                    "quality": [dict(check)],
                    "properties": [{"name": "loan_id", "quality": [dict(check)]}],
                }
            ],
        }
    )

    assert body["quality"][0]["implementation"] == expected
    assert body["schema"][0]["quality"][0]["implementation"] == expected
    assert body["schema"][0]["properties"][0]["quality"][0]["implementation"] == expected


def test_the_export_itself_still_carries_the_object_form() -> None:
    """Only the registrar adapts: the ODCS export stays spec-valid for every other reader."""
    payload = CatalogPublicationPayload.from_contract(_library_contract(), {})
    odcs = yaml.safe_load(payload.assets[0].odcs_yaml)

    objects = [value for value in _implementations(odcs) if isinstance(value, dict)]
    assert objects, "the export no longer carries the freshness rule as an object"


def test_adapting_a_body_does_not_change_the_document_it_was_given() -> None:
    source = {"quality": [{"type": "custom", "implementation": {"a": 1}}]}
    entropy_contract_body(source)

    assert source["quality"][0]["implementation"] == {"a": 1}


def test_an_implementation_with_keys_of_two_types_is_text_too() -> None:
    """YAML allows ``1: a`` beside ``b: c``; JSON cannot sort the two, and the body must still go."""
    body = entropy_contract_body(
        {"quality": [{"type": "custom", "implementation": {1: "a", "b": {2: "c", "d": "e"}}}]}
    )

    text = body["quality"][0]["implementation"]
    assert json.loads(text) == {"1": "a", "b": {"2": "c", "d": "e"}}


@pytest.mark.parametrize("value", [None, "", 0, False])
def test_an_absent_or_empty_implementation_is_not_invented(value: Any) -> None:
    body = entropy_contract_body({"quality": [{"type": "custom", "implementation": value}]})

    assert body["quality"][0]["implementation"] == value


def _product_puts(payload: CatalogPublicationPayload) -> List[Dict[str, Any]]:
    seen = len(respx.calls)
    result = DataMeshManagerRegistrar(api_token="test-key").register_payload(payload)
    assert result.succeeded is True, result.error
    return [
        json.loads(call.request.content)
        for call in list(respx.calls)[seen:]
        if call.request.method == "PUT" and "/api/dataproducts/" in str(call.request.url)
    ]


@pytest.mark.parametrize(
    "product_type, archetype",
    [("SDP", "source-aligned"), ("ADP", "aggregate"), ("CDP", "consumer-aligned")],
)
@pytest.mark.parametrize("odps_version", ["v1.0.0", "v1.1.0"])
@respx.mock
def test_the_product_names_its_archetype_the_way_entropy_reads_it(
    monkeypatch: pytest.MonkeyPatch, product_type: str, archetype: str, odps_version: str
) -> None:
    """Bitol's examples spell the v1.1.0 ``type`` in camelCase; Entropy reads kebab."""
    _mock_server()
    monkeypatch.setenv("ODPS_API_VERSION", odps_version)
    contract = _library_contract()
    contract["metadata"]["productType"] = product_type

    [body] = _product_puts(CatalogPublicationPayload.from_contract(contract, {}))

    custom = {p["property"]: p["value"] for p in body.get("customProperties") or []}
    assert custom.get("type") == archetype
    if "type" in body:
        assert body["type"] == archetype


def test_a_custom_organisation_type_is_left_as_written() -> None:
    from fluid_build.providers.datamesh_manager._odps_helpers import (
        ensure_odps_archetype_custom_property,
    )

    document = {"apiVersion": "v1.1.0", "type": "branchLedger"}
    ensure_odps_archetype_custom_property(document, {"metadata": {}})

    assert document["type"] == "branchLedger"


@respx.mock
def test_entropy_gets_the_versions_it_was_verified_with_whatever_the_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the exporters' defaults move to newer versions, the publish does not."""
    from fluid_build.providers.odcs import versions

    _mock_server()
    monkeypatch.setenv("ODPS_API_VERSION", "v1.1.0")
    monkeypatch.setattr(versions, "DEFAULT_VERSION", "v3.2.0")
    payload = CatalogPublicationPayload.from_contract(_library_contract(), {})
    assert yaml.safe_load(payload.assets[0].odcs_yaml)["apiVersion"] == "v3.2.0"
    assert yaml.safe_load(payload.specs.odps_yaml)["apiVersion"] == "v1.1.0"

    [contract_body] = _contract_puts(payload)
    [product_body] = _product_puts(payload)

    assert contract_body["apiVersion"] == DataMeshManagerRegistrar.ODCS_VERSION == "v3.1.0"
    assert product_body["apiVersion"] == DataMeshManagerRegistrar.ODPS_VERSION == "v1.0.0"
    custom = {p["property"]: p["value"] for p in product_body.get("customProperties") or []}
    assert custom.get("type") == "consumer-aligned"


@respx.mock
def test_a_payload_already_in_the_pinned_versions_is_not_rendered_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.api import catalog_publication

    _mock_server()
    payload = CatalogPublicationPayload.from_contract(_library_contract(), {})
    rebuilt: List[Any] = []
    real = catalog_publication.CatalogPublicationPayload.from_contract

    def counting(*args: Any, **kwargs: Any) -> Any:
        rebuilt.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(catalog_publication.CatalogPublicationPayload, "from_contract", counting)
    _contract_puts(payload)

    assert rebuilt == []
