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
        "openmetadata": OpenMetadataRegistrar(
            base_url="https://openmetadata.test", database_schema="warehouse.shop.public"
        ),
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


# ── a user and password in any shape, in every copy of a contract a catalog is sent ──────────

_ODD = "zz-odd-pw-77"  # pragma: allowlist secret


def _odd_contract() -> Dict[str, Any]:
    """A contract that writes a user and password in the shapes a plain URL check does not read,
    in a build's connection, in a binding, in its labels, its links and its custom block. The
    marker holds none of the words a name check looks for."""
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.library.visits",
        "name": "Library visits",
        "description": "Visits, as the door counters hold them",
        "domain": "library",
        "labels": {"warehouse": f"postgresql://reader:{_ODD}@db.library.example/branch"},
        "links": {"wiki": f"https://wiki:{_ODD}@docs.library.example/visits"},
        "custom": {"dsn": f"reader:{_ODD}@db.library.example:5432/branch"},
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
                        "mode": "full_refresh",
                        "streams": ["visits"],
                        "connection": {
                            "host": f"reader:{_ODD}@db.library.example",
                            "url": f"postgresql://reader:{_ODD}/x@db.library.example/branch",
                            "endpoint": f"https://store.library.example/o?sig={_ODD}",
                            "bootstrap_servers": f"reader:{_ODD}@broker.library.example:9092",
                            "database": f"reader:{_ODD}@db.library.example",
                        },
                    }
                },
                "outputs": ["visits"],
            }
        ],
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "binding": {
                    "platform": "postgres",
                    "format": "table",
                    "location": {
                        "host": f"reader:{_ODD}@db.library.example",
                        "table": "visits",
                    },
                },
                "contract": {"schema": [{"name": "visit_id", "type": "string"}]},
            }
        ],
    }


def _imported_contract() -> Dict[str, Any]:
    """A contract an import wrote: what FLUID has no field for sits in pass-through buckets, in
    extensions, in a column's quality checks and in a description object, all of them a third
    party's text, with a user and password in each."""
    steward = {"property": "steward", "value": "keep-me-library"}
    dsn = {
        "property": "warehouse",
        "value": f"postgresql://reader:{_ODD}@db.library.example/branch",
    }
    custom = [steward, dsn]
    contract = _odd_contract()
    contract["description"] = {
        "purpose": "Visits, as the door counters hold them",
        "authoritativeDefinitions": [
            {"type": "wiki", "url": f"https://wiki:{_ODD}@docs.library.example/visits"}
        ],
        "customProperties": custom,
    }
    contract["metadata"]["odcs_passthrough"] = {
        "custom_properties": custom,
        "servers": [
            {"server": "s", "type": "postgres", "host": f"reader:{_ODD}@db.library.example"}
        ],
    }
    contract["metadata"]["odps_passthrough"] = {"custom_properties": custom}
    contract["extensions"] = {
        "odcs": {"customProperties": custom},
        "odps": {"metadata": {"custom_properties": custom}},
    }
    expose = contract["exposes"][0]
    expose["odcs_passthrough"] = {"custom_properties": custom}
    expose["odps_passthrough"] = {"custom_properties": custom}
    expose["description"] = {
        "purpose": "Visits at the door",
        "customProperties": [{"property": "dbPassword", "value": _ODD}],
    }
    column = expose["contract"]["schema"][0]
    column["description"] = {
        "purpose": "Visit number",
        "authoritativeDefinitions": [
            {"type": "wiki", "url": f"postgresql://reader:{_ODD}@db.library.example/branch"}
        ],
    }
    column["odcs_passthrough"] = {"custom_properties": custom}
    column["quality"] = [
        {
            "type": "custom",
            "engine": "soda",
            "implementation": f"checks link postgresql://reader:{_ODD}@db.library.example/x",
        }
    ]
    return contract


_KNOWN = "zz-known-secret-9876"  # pragma: allowlist secret


@pytest.fixture
def registered_secret() -> Any:
    """A credential this process holds (the environment's ``*_PASSWORD`` values, say): the shared
    redactor masks it by its value wherever it stands."""
    from fluid_build.observability import secret_redactor

    assert secret_redactor.register_secret(_KNOWN)
    yield _KNOWN
    secret_redactor.forget_known_secrets()


def _prose_contract() -> Dict[str, Any]:
    """Plain prose that holds a credential: a registered value inside a description, and
    ``password: x`` and ``api_key=x`` in a label, a tag, an expose and a column description."""
    contract = {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.library.desk",
        "name": "Library desk",
        "description": f"Desk visits. The sync uses the key {_KNOWN} nightly.",
        "domain": "library",
        "tags": ["desk", "password: hunter-desk-17"],
        "labels": {"note": "api_key=desk-library-9"},
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "membership", "email": "members@library.example"},
        },
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "description": "Visits per day. Use password: hunter-desk-17 to read.",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/visits.parquet"},
                },
                "contract": {
                    "schema": [
                        {
                            "name": "visit_id",
                            "type": "string",
                            "description": f"One per visit; {_KNOWN} is no part of it.",
                        }
                    ]
                },
            }
        ],
    }
    return contract


_PROSE_SECRETS = (_KNOWN, "hunter-desk-17", "desk-library-9")


@pytest.fixture(params=["odd-shapes", "imported"])
def odd_contract(request: pytest.FixtureRequest) -> Dict[str, Any]:
    return _odd_contract() if request.param == "odd-shapes" else _imported_contract()


@pytest.mark.parametrize("target", ["datamesh_manager", "datahub", "openmetadata"])
def test_a_planned_publish_leaves_out_a_user_and_password_in_every_shape(
    target: str, odd_contract: Dict[str, Any]
) -> None:
    payload = CatalogPublicationPayload.from_contract(odd_contract, {})

    carried = [
        f"{request.method} {request.path}"
        for request in _registrars()[target].plan(payload)
        if _ODD in _text_of(request.path, request.params, request.body)
    ]

    assert carried == []


def _native_writes(contract: Dict[str, Any], **publish: Any) -> List[Tuple[str, str, Any]]:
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
    provider._publish_one(contract, publish_contract=True, **publish)
    return [call for call in calls if call[0] in ("PUT", "POST")]


@pytest.mark.parametrize("specification", ["odps", "dps"])
def test_the_native_publish_leaves_out_a_user_and_password_in_every_shape(
    specification: str, odd_contract: Dict[str, Any]
) -> None:
    writes = _native_writes(odd_contract, data_product_specification=specification)

    assert writes, "the native publish sent nothing"
    carried = [f"{m} {p}" for m, p, body in writes if _ODD in _text_of(p, [], body)]
    assert carried == []


@pytest.mark.parametrize("fmt", ["odcs", "dcs"])
def test_the_native_data_contract_leaves_out_a_user_and_password_in_every_shape(
    fmt: str, odd_contract: Dict[str, Any]
) -> None:
    from unittest.mock import MagicMock

    from fluid_build.providers.datamesh_manager import DataMeshManagerProvider

    calls: List[Any] = []

    def request(method: str, path: str, *, json_body: Any = None, **_: Any) -> Any:
        calls.append((path, json_body))
        return MagicMock(status_code=200)

    provider = DataMeshManagerProvider(api_key="k", api_url="https://catalog.library.example")
    provider._request = request  # type: ignore[method-assign]
    provider.publish_data_contract(odd_contract, fmt=fmt)

    [(path, body)] = calls
    assert _ODD not in _text_of(path, [], body)


# ── the dry run and the push agree: what the report masks is not in what is sent ─────────────


@pytest.fixture(params=["env-resolved", "odd-shapes", "imported", "prose"])
def a_contract(request: pytest.FixtureRequest, resolved_contract: Dict[str, Any]) -> Dict[str, Any]:
    """Each contract this module holds a catalog to: the three cases, the odd shapes, what an
    import brings along, and prose that holds a credential."""
    if request.param == "env-resolved":
        return resolved_contract
    if request.param == "prose":
        request.getfixturevalue("registered_secret")
        return _prose_contract()
    return _odd_contract() if request.param == "odd-shapes" else _imported_contract()


def _masked_by_the_dry_run(sent: List[Any]) -> List[str]:
    """What the dry run prints masked in the requests ``sent``: a string the shared redactor
    changes (a registered credential, ``password: x``, userinfo), a key that names a secret, and a
    query parameter named for one. The dry run masks it and the push sends it as it is, so each
    is a secret sent. (The printer also masks the value under a few key names that hold no secret,
    ``authoritativeDefinitions`` among them: that is more careful than a push needs to be, and is
    not read here.)"""
    from fluid_build.observability.secret_key_names import is_secret_key
    from fluid_build.observability.secret_redactor import is_sensitive_key_name, redact_secret_text

    def found(value: Any, where: str) -> List[str]:
        if isinstance(value, str):
            masked = redact_secret_text(value, short_values=False) != value
            return [f"{where}: a string the redactor masks"] if masked else []
        if isinstance(value, dict):
            out: List[str] = []
            for key, item in value.items():
                if isinstance(key, str) and is_secret_key(key):
                    out.append(f"{where}.{key}: a key that names a secret")
                out += found(item, f"{where}.{key}")
            return out
        if isinstance(value, list):
            return [hit for i, item in enumerate(value) for hit in found(item, f"{where}[{i}]")]
        return []

    hits: List[str] = []
    for request in sent:
        where = f"{request.method} {request.path}"
        hits += found(request.body, where)
        hits += [f"{where}: query {n}" for n, _ in request.params if is_sensitive_key_name(n)]
    return hits


@respx.mock
def test_nothing_the_dry_run_masks_is_sent_to_entropy(
    a_contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_push(monkeypatch)
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    respx.get("https://catalog.library.example/api/dataproducts").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.route(method="PUT").mock(return_value=httpx.Response(200, json={}))

    result = _registrars()["datamesh_manager"].register_payload(
        CatalogPublicationPayload.from_contract(a_contract, {})
    )

    assert result.succeeded, result.error
    assert sent, "the push sent nothing"
    assert _masked_by_the_dry_run(sent) == []


def test_nothing_the_dry_run_masks_is_sent_to_datahub(
    datahub_mock: Any, a_contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_push(monkeypatch)

    result = _registrars()["datahub"].register_payload(
        CatalogPublicationPayload.from_contract(a_contract, {})
    )

    assert result.succeeded, result.error
    assert sent, "the push sent nothing"
    assert _masked_by_the_dry_run(sent) == []


def test_nothing_the_dry_run_masks_is_sent_to_openmetadata(
    openmetadata_mock: Any, a_contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = record_push(monkeypatch)

    result = _registrars()["openmetadata"].register_payload(
        CatalogPublicationPayload.from_contract(a_contract, {})
    )

    assert result.succeeded, result.error
    assert sent, "the push sent nothing"
    assert _masked_by_the_dry_run(sent) == []


@pytest.mark.parametrize("target", ["datamesh_manager", "datahub", "openmetadata"])
def test_a_registered_secret_and_prose_that_holds_one_are_not_planned(
    target: str, registered_secret: str
) -> None:
    payload = CatalogPublicationPayload.from_contract(_prose_contract(), {})

    carried = [
        f"{request.method} {request.path}: {secret}"
        for request in _registrars()[target].plan(payload)
        for secret in _PROSE_SECRETS
        if secret in _text_of(request.path, request.params, request.body)
    ]

    assert carried == []


@pytest.mark.parametrize("specification", ["odps", "dps"])
def test_the_native_publish_leaves_out_a_registered_secret_and_prose_that_holds_one(
    specification: str, registered_secret: str
) -> None:
    writes = _native_writes(_prose_contract(), data_product_specification=specification)

    assert writes, "the native publish sent nothing"
    carried = [
        f"{m} {p}: {secret}"
        for m, p, body in writes
        for secret in _PROSE_SECRETS
        if secret in _text_of(p, [], body)
    ]
    assert carried == []


def test_the_invariant_sees_a_masked_value_when_one_is_sent() -> None:
    """Fails once on purpose: the check above is not vacuous."""
    from fluid_build.build_runners.catalog_registrars._request_plan import PlannedRequest

    carrying = PlannedRequest(
        step=1,
        method="PUT",
        path="/api/x",
        params=(("api_key", "abc"),),
        body={
            "password": "zz-library-pw-55",  # pragma: allowlist secret
            "note": "use password: zz-library-pw-55",  # pragma: allowlist secret
        },
    )

    assert _masked_by_the_dry_run([carrying]) == [
        "PUT /api/x.password: a key that names a secret",
        "PUT /api/x.note: a string the redactor masks",
        "PUT /api/x: query api_key",
    ]
