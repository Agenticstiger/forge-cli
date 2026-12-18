# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A publish sends a catalog only the allow-listed fields of a contract's build connections.

A catalog is a metadata store, not a credential store. A contract's builds say where data
comes from (a host, a URL, a user) and the connection a build holds can carry credentials
in three ways, each held to the same rule here:

* a variable named for a credential (``{{ env.SOURCE_PASSWORD }}``): ``fluid publish``
  does not resolve it, and what it leaves is a template that must not reach a body either;
* a variable with a neutral name whose value is a URL with a user and password in it:
  it is resolved, and the user and password must not reach a body;
* a password written into the contract itself;

and the same three in a binding (where a table or a bucket lives), not only in a build.

Every registrar's unmasked plan, the requests a push sends (recorded as they leave the
client), and the native ``fluid datamesh-manager publish`` are read for all three.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

import httpx
import pytest
import respx

from fluid_build.api.catalog_publication import CatalogPublicationPayload
from fluid_build.cli._common import resolve_contract_env_templates
from tests._infrastructure.recorded_requests import record_push

pytestmark = pytest.mark.unit

_RESOLVED = "zz-resolved-userinfo-456"  # pragma: allowlist secret
_LITERAL = "zz-literal-789"  # pragma: allowlist secret
_TEMPLATE_NAME = "SOURCE_PASSWORD"
_BINDING_RESOLVED = "zz-binding-userinfo-321"  # pragma: allowlist secret
_BINDING_TEMPLATE_NAME = "STORE_API_TOKEN"

#: What no body may hold, and what each is.
_FORBIDDEN = {
    _RESOLVED: "a resolved URL's password",
    _LITERAL: "a password written in the contract",
    _TEMPLATE_NAME: "a credential-named placeholder",
    _BINDING_RESOLVED: "a resolved URL's password in a binding",
    _BINDING_TEMPLATE_NAME: "a credential-named placeholder in a binding",
}


def _contract() -> Dict[str, Any]:
    connection = {
        "host": "db.library.example",
        "port": 5432,
        "database": "branch",
        "user": "reader",
        "password": "{{ env." + _TEMPLATE_NAME + " }}",
        "url": "{{ env.LIBRARY_DB_URL }}",
        "dsn": f"postgresql://reader:{_LITERAL}@db.library.example:5432/branch",
    }
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.library.members",
        "name": "Library members",
        "description": "Members, as the branch system holds them",
        "domain": "library",
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "membership", "email": "members@library.example"},
        },
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": "dlt",
                "properties": {
                    "source": {
                        "kind": "postgres",
                        "mode": "incremental_append",
                        "streams": ["members"],
                        "connection": connection,
                    }
                },
                "outputs": ["members"],
            }
        ],
        "exposes": [
            {
                "exposeId": "members",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/members.parquet"},
                },
                "contract": {"schema": [{"name": "member_id", "type": "string"}]},
            },
            {
                "exposeId": "visits",
                "kind": "object",
                "binding": {
                    "platform": "s3",
                    "format": "parquet",
                    "location": {
                        "bucket": "library-visits",
                        "path": "visits/",
                        "endpointUrl": "{{ env.STORE_URL }}",
                        "prefix": "{{ env." + _BINDING_TEMPLATE_NAME + " }}",
                    },
                },
                "contract": {"schema": [{"name": "visit_id", "type": "string"}]},
            },
        ],
    }


@pytest.fixture
def resolved_contract(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The contract as ``fluid publish`` hands it to a catalog: environment placeholders
    resolved (a credential-named one is refused and left as the template)."""
    monkeypatch.setenv(_TEMPLATE_NAME, "zz-credential-named-000")  # pragma: allowlist secret
    monkeypatch.setenv(
        "LIBRARY_DB_URL",
        f"postgresql://reader:{_RESOLVED}@db.library.example:5432/branch",
    )
    monkeypatch.setenv("STORE_URL", f"http://store:{_BINDING_RESOLVED}@store.library.example:9000")
    monkeypatch.setenv(
        _BINDING_TEMPLATE_NAME, "zz-binding-credential-000"
    )  # pragma: allowlist secret
    return resolve_contract_env_templates(_contract())


def _registrars() -> Dict[str, Any]:
    from fluid_build.build_runners.catalog_registrars.datahub import DataHubRegistrar
    from fluid_build.build_runners.catalog_registrars.datamesh_manager import (
        DataMeshManagerRegistrar,
    )
    from fluid_build.build_runners.catalog_registrars.openmetadata import (
        OpenMetadataRegistrar,
    )

    return {
        "datamesh_manager": DataMeshManagerRegistrar(
            api_url="https://catalog.library.example", api_token="k"
        ),
        "datahub": DataHubRegistrar(base_url="https://datahub.test"),
        "openmetadata": OpenMetadataRegistrar(base_url="https://openmetadata.test"),
    }


def _held(text: str) -> List[str]:
    return sorted(what for needle, what in _FORBIDDEN.items() if needle in text)


def _text_of(path: str, params: Any, body: Any) -> str:
    return json.dumps([path, list(params), body], default=str, ensure_ascii=False)


def test_the_test_contract_has_all_three_cases(resolved_contract: Dict[str, Any]) -> None:
    """The guard: the contract the others read does hold each of the three."""
    connection = resolved_contract["builds"][0]["properties"]["source"]["connection"]

    assert connection["password"] == "{{ env." + _TEMPLATE_NAME + " }}"
    assert _RESOLVED in connection["url"]
    assert _LITERAL in connection["dsn"]
    location = resolved_contract["exposes"][1]["binding"]["location"]
    assert _BINDING_RESOLVED in location["endpointUrl"]
    assert location["prefix"] == "{{ env." + _BINDING_TEMPLATE_NAME + " }}"


@pytest.mark.parametrize("target", ["datamesh_manager", "datahub", "openmetadata"])
def test_a_planned_publish_carries_only_allow_listed_fields(
    target: str, resolved_contract: Dict[str, Any]
) -> None:
    payload = CatalogPublicationPayload.from_contract(resolved_contract, {})

    carried: Dict[str, List[str]] = {}
    for request in _registrars()[target].plan(payload):
        found = _held(_text_of(request.path, request.params, request.body))
        if found:
            carried[f"{request.method} {request.path}"] = found

    assert carried == {}


@respx.mock
def test_a_dmm_push_sends_only_allow_listed_fields(
    resolved_contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_push(monkeypatch)
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    respx.get("https://catalog.library.example/api/dataproducts").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.route(method="PUT").mock(return_value=httpx.Response(200, json={}))
    registrar = _registrars()["datamesh_manager"]

    result = registrar.register_payload(
        CatalogPublicationPayload.from_contract(resolved_contract, {})
    )

    assert result.succeeded, result.error
    assert sent, "the push sent nothing"
    assert [r.path for r in sent if _held(_text_of(r.path, r.params, r.body))] == []


def test_a_datahub_push_sends_only_allow_listed_fields(
    datahub_mock: Any, resolved_contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_push(monkeypatch)

    result = _registrars()["datahub"].register_payload(
        CatalogPublicationPayload.from_contract(resolved_contract, {})
    )

    assert result.succeeded, result.error
    assert sent, "the push sent nothing"
    assert [r.path for r in sent if _held(_text_of(r.path, r.params, r.body))] == []


def test_an_openmetadata_push_sends_only_allow_listed_fields(
    openmetadata_mock: Any, resolved_contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_push(monkeypatch)

    result = _registrars()["openmetadata"].register_payload(
        CatalogPublicationPayload.from_contract(resolved_contract, {})
    )

    assert result.succeeded, result.error
    assert sent, "the push sent nothing"
    assert [r.path for r in sent if _held(_text_of(r.path, r.params, r.body))] == []


def test_the_native_data_mesh_manager_publish_sends_only_allow_listed_fields(
    resolved_contract: Dict[str, Any],
) -> None:
    """``fluid datamesh-manager publish`` sends the SourceSystem, the contract and the product
    itself, and holds them to the same rule."""
    from unittest.mock import MagicMock

    from fluid_build.providers.datamesh_manager import DataMeshManagerProvider

    calls: List[Tuple[str, str, Any]] = []

    def request(method: str, path: str, *, json_body: Any = None, **_: Any) -> Any:
        calls.append((method, path, json_body))
        response = MagicMock(status_code=200)
        response.json.return_value = {}
        if method == "GET" and (path.startswith("/api/datacontracts/") or "dataproducts" in path):
            response.status_code = 404
        return response

    provider = DataMeshManagerProvider(api_key="k", api_url="https://catalog.library.example")
    provider._request = request  # type: ignore[method-assign]
    provider._ensure_team = lambda *a, **k: None  # type: ignore[method-assign]
    provider._publish_one(
        resolved_contract, publish_contract=True, data_product_specification="odps"
    )

    writes = [(m, p, b) for m, p, b in calls if m in ("PUT", "POST")]
    assert writes, "the native publish sent nothing"
    carried = {f"{m} {p}": _held(_text_of(p, [], b)) for m, p, b in writes}
    assert {k: v for k, v in carried.items() if v} == {}


@pytest.mark.parametrize("fmt", ["odcs", "dcs"])
def test_the_native_data_contract_publish_sends_only_allow_listed_fields(
    fmt: str, resolved_contract: Dict[str, Any]
) -> None:
    """``DataMeshManagerProvider.publish_data_contract``, the companion contract of a product, in
    both formats it writes, holds the builds to the same rule."""
    from unittest.mock import MagicMock

    from fluid_build.providers.datamesh_manager import DataMeshManagerProvider

    calls: List[Tuple[str, str, Any]] = []

    def request(method: str, path: str, *, json_body: Any = None, **_: Any) -> Any:
        calls.append((method, path, json_body))
        response = MagicMock(status_code=200)
        response.json.return_value = {}
        return response

    provider = DataMeshManagerProvider(api_key="k", api_url="https://catalog.library.example")
    provider._request = request  # type: ignore[method-assign]
    provider.publish_data_contract(resolved_contract, fmt=fmt)

    [(method, path, body)] = calls
    assert method == "PUT" and path.startswith("/api/datacontracts/")
    assert _held(_text_of(path, [], body)) == []
    assert "builds" in json.dumps(body), "the contract carries no builds at all"


_PLAIN_URL = "https://store.library.example:9000"


@pytest.fixture
def plain_binding_contract(resolved_contract: Dict[str, Any]) -> Dict[str, Any]:
    """The same contract with an ordinary URL, nothing to leave out, in the binding."""
    location = resolved_contract["exposes"][1]["binding"]["location"]
    location["endpointUrl"] = _PLAIN_URL
    location.pop("prefix")
    return resolved_contract


def test_a_plain_binding_url_is_still_sent_to_entropy(
    plain_binding_contract: Dict[str, Any],
) -> None:
    """Leaving out what holds a credential leaves everything else as it was."""
    payload = CatalogPublicationPayload.from_contract(plain_binding_contract, {})

    requests = _registrars()["datamesh_manager"].plan(payload)

    contract_bodies = [
        json.dumps(r.body) for r in requests if r.method == "PUT" and "/datacontracts/" in r.path
    ]
    assert any(_PLAIN_URL in text for text in contract_bodies), contract_bodies


@pytest.mark.parametrize("fmt", ["odcs", "dcs"])
def test_a_plain_binding_url_is_still_in_the_native_data_contract(
    fmt: str, plain_binding_contract: Dict[str, Any]
) -> None:
    from unittest.mock import MagicMock

    from fluid_build.providers.datamesh_manager import DataMeshManagerProvider

    calls: List[Any] = []

    def request(method: str, path: str, *, json_body: Any = None, **_: Any) -> Any:
        calls.append(json_body)
        return MagicMock(status_code=200)

    provider = DataMeshManagerProvider(api_key="k", api_url="https://catalog.library.example")
    provider._request = request  # type: ignore[method-assign]
    provider.publish_data_contract(plain_binding_contract, fmt=fmt)

    assert _PLAIN_URL in json.dumps(calls[0])
