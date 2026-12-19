# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What an imported document brings along is held to what an export may publish.

``fluid odcs import`` and ``fluid odps import`` park what FLUID has no field for in
pass-through buckets (``odcs_passthrough``, ``odps_passthrough``) on the contract, and the
exporters write those buckets back verbatim so the round trip loses nothing. The buckets are a
third party's text, so a connection string or a password in one reached every export and every
catalog push. Each exporter now reduces the buckets by the rules of the rest of the export
(``providers/_export_safety.py``) before it reads them: a value that holds a credential is left
out, and a value that holds none is written as it was.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.providers.odcs import OdcsProvider
from fluid_build.providers.odps_standard.provider import BitolOdpsProvider

pytestmark = pytest.mark.unit

_PW = "zzmarker123"  # pragma: allowlist secret
_URL = f"postgresql://reader:{_PW}@db.library.example/branch"  # pragma: allowlist secret
_KEEP = "keep-me-library"
_CP = [
    {"property": "steward", "value": _KEEP},
    {"property": "dsn", "value": _URL},
]


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.library.members",
        "name": "Library members",
        "description": "Members of the library.",
        "domain": "library",
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "membership", "email": "m@library.example"},
        },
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
            }
        ],
    }


def _with(setter: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
    contract = _contract()
    setter(contract)
    return contract


def _metadata(key: str, bucket: str, value: Any) -> Callable[[Dict[str, Any]], None]:
    return lambda c: c["metadata"].setdefault(bucket, {}).__setitem__(key, value)


def _expose(key: str, bucket: str, value: Any) -> Callable[[Dict[str, Any]], None]:
    return lambda c: c["exposes"][0].setdefault(bucket, {}).__setitem__(key, value)


def _field(key: str, value: Any) -> Callable[[Dict[str, Any]], None]:
    return (
        lambda c: c["exposes"][0]["contract"]["schema"][0]
        .setdefault("odcs_passthrough", {})
        .__setitem__(key, value)
    )


_ODCS_CASES: Dict[str, Callable[[Dict[str, Any]], None]] = {
    "metadata custom_properties": _metadata("custom_properties", "odcs_passthrough", _CP),
    "metadata authoritative_definitions": _metadata(
        "authoritative_definitions",
        "odcs_passthrough",
        [
            {"type": "doc", "url": f"https://wiki.library.example/{_KEEP}"},
            {"type": "x", "url": _URL},
        ],
    ),
    "metadata roles": _metadata(
        "roles",
        "odcs_passthrough",
        [
            {"role": _KEEP, "access": "read"},
            {"role": "r", "access": "read", "customProperties": _CP},
        ],
    ),
    "metadata price": _metadata(
        "price", "odcs_passthrough", {"priceAmount": 9, "priceCurrency": _KEEP, "priceUnit": _URL}
    ),
    "metadata support": _metadata(
        "support",
        "odcs_passthrough",
        [{"channel": _KEEP, "url": "https://help.library.example"}, {"channel": "c", "url": _URL}],
    ),
    "metadata servers": _metadata(
        "servers",
        "odcs_passthrough",
        [
            {"server": _KEEP, "type": "postgres", "host": "db.library.example", "port": 5432},
            {
                "server": "s",
                "type": "postgres",
                "host": f"reader:{_PW}@db",
                "customProperties": _CP,
            },
        ],
    ),
    "expose custom_properties": _expose("custom_properties", "odcs_passthrough", _CP),
    "expose relationships": _expose(
        "relationships",
        "odcs_passthrough",
        [{"type": "foreignKey", "to": f"{_KEEP}.id"}, {"type": "foreignKey", "to": _URL}],
    ),
    "expose object_quality": _expose(
        "object_quality",
        "odcs_passthrough",
        [
            {"type": "library", "metric": _KEEP},
            {"type": "sql", "query": f"select * from dblink('{_URL}')"},
        ],
    ),
    "field custom_properties": _field("custom_properties", _CP),
    "field transform_logic": _field("transform_logic", f"dblink('{_URL}')"),
}


_SECRET_CP = [
    {"property": "steward", "value": _KEEP},
    {"property": "dbPassword", "value": _PW},
]
_ODCS_CASES.update(
    {
        "metadata named secret": _metadata("custom_properties", "odcs_passthrough", _SECRET_CP),
        "expose named secret": _expose("custom_properties", "odcs_passthrough", _SECRET_CP),
        "field named secret": _field("custom_properties", _SECRET_CP),
        "role named secret": _metadata(
            "roles",
            "odcs_passthrough",
            [{"role": _KEEP, "access": "read"}, {"role": "r", "customProperties": _SECRET_CP}],
        ),
    }
)


@pytest.mark.parametrize("case", sorted(_ODCS_CASES))
@pytest.mark.parametrize("version", ["3.1.0", "3.2.0"])
def test_a_credential_in_an_odcs_bucket_is_not_exported(case: str, version: str) -> None:
    contract = _with(_ODCS_CASES[case])
    published = json.dumps(OdcsProvider().render(contract, version=version))
    assert _PW not in published


@pytest.mark.parametrize(
    "case",
    [
        "metadata custom_properties",
        "metadata authoritative_definitions",
        "metadata roles",
        "metadata support",
        "metadata servers",
        "expose custom_properties",
        "expose relationships",
        "expose object_quality",
        "field custom_properties",
        "metadata named secret",
        "expose named secret",
        "field named secret",
        "role named secret",
    ],
)
def test_what_an_odcs_bucket_holds_beside_the_credential_is_still_exported(case: str) -> None:
    contract = _with(_ODCS_CASES[case])
    assert _KEEP in json.dumps(OdcsProvider().render(contract))


def test_a_pass_through_server_that_holds_a_credential_goes_whole() -> None:
    contract = _with(_ODCS_CASES["metadata servers"])
    servers = OdcsProvider().render(contract)["servers"]
    assert servers == [
        {"server": _KEEP, "type": "postgres", "host": "db.library.example", "port": 5432}
    ]


def test_an_item_of_a_bucket_that_holds_a_credential_goes_whole() -> None:
    contract = _with(_ODCS_CASES["metadata roles"])
    roles = OdcsProvider().render(contract)["roles"]
    assert roles == [{"role": _KEEP, "access": "read"}]


def test_a_pass_through_server_keeps_an_address_in_its_description() -> None:
    server = {
        "server": "s",
        "type": "postgres",
        "host": "db.library.example",
        "description": "Ask data-team@library.example",
    }
    contract = _with(_metadata("servers", "odcs_passthrough", [server]))
    assert OdcsProvider().render(contract)["servers"] == [server]


def _odps_cases() -> Dict[str, Callable[[Dict[str, Any]], None]]:
    return {
        "metadata custom_properties": _metadata("custom_properties", "odps_passthrough", _CP),
        "metadata authoritative_definitions": _metadata(
            "authoritative_definitions",
            "odps_passthrough",
            [
                {"type": "doc", "url": f"https://wiki.library.example/{_KEEP}"},
                {"type": "x", "url": _URL},
            ],
        ),
        "metadata support": _metadata(
            "support",
            "odps_passthrough",
            [
                {"channel": _KEEP, "url": "https://help.library.example"},
                {"channel": "c", "url": _URL},
            ],
        ),
        "metadata management_ports": _metadata(
            "management_ports",
            "odps_passthrough",
            [
                {"name": _KEEP, "content": "https://ops.library.example"},
                {"name": "m", "content": _URL},
            ],
        ),
        "metadata description": _metadata(
            "description", "odps_passthrough", {"purpose": _KEEP, "usage": _URL}
        ),
        "expose custom_properties": _expose("custom_properties", "odps_passthrough", _CP),
        "metadata named secret": _metadata("custom_properties", "odps_passthrough", _SECRET_CP),
        "expose named secret": _expose("custom_properties", "odps_passthrough", _SECRET_CP),
        "extensions named secret": lambda c: c.__setitem__(
            "extensions", {"odps": {"metadata": {"custom_properties": _SECRET_CP}}}
        ),
        "extensions custom_properties": lambda c: c.__setitem__(
            "extensions", {"odps": {"metadata": {"custom_properties": _CP}}}
        ),
        "extensions authoritative_definitions": lambda c: c.__setitem__(
            "extensions",
            {"odps": {"metadata": {"authoritative_definitions": [{"type": "x", "url": _URL}]}}},
        ),
    }


@pytest.mark.parametrize("case", sorted(_odps_cases()))
def test_a_credential_in_a_bitol_odps_bucket_is_not_exported(case: str) -> None:
    contract = _with(_odps_cases()[case])
    bundle = BitolOdpsProvider().render(contract)
    assert _PW not in json.dumps(bundle)


@pytest.mark.parametrize(
    "case",
    [
        "metadata custom_properties",
        "metadata authoritative_definitions",
        "metadata support",
        "metadata named secret",
        "expose named secret",
        "extensions named secret",
    ],
)
def test_what_a_bitol_odps_bucket_holds_beside_the_credential_is_still_exported(case: str) -> None:
    contract = _with(_odps_cases()[case])
    assert _KEEP in json.dumps(BitolOdpsProvider().render(contract))


def test_a_contract_with_clean_buckets_exports_as_it_did() -> None:
    clean: List[Callable[[Dict[str, Any]], None]] = [
        _metadata("custom_properties", "odcs_passthrough", [_CP[0]]),
        _metadata("price", "odcs_passthrough", {"priceAmount": 9, "priceUnit": "month"}),
        _expose("relationships", "odcs_passthrough", [{"type": "foreignKey", "to": f"{_KEEP}.id"}]),
        _field("transform_logic", "upper(member_id)"),
    ]
    contract = _contract()
    for apply in clean:
        apply(contract)
    before = copy.deepcopy(contract)
    published = OdcsProvider().render(contract)
    assert contract == before
    assert published["customProperties"][0] == _CP[0]
    assert published["price"] == {"priceAmount": 9, "priceUnit": "month"}


def _third_party_document() -> Dict[str, Any]:
    return {
        "apiVersion": "v3.1.0",
        "kind": "DataContract",
        "id": "library.members",
        "version": "1.0.0",
        "status": "active",
        "name": "Members",
        "customProperties": copy.deepcopy(_CP),
        "authoritativeDefinitions": [
            {"type": "doc", "url": f"https://wiki.library.example/{_KEEP}"},
            {"type": "x", "url": _URL},
        ],
        "support": [{"channel": _KEEP, "url": "https://help.library.example"}],
        "servers": [
            {
                "server": _KEEP,
                "type": "postgres",
                "host": "db.library.example",
                "port": 5432,
                "database": "branch",
                "schema": "public",
            },
            {
                "server": "s",
                "type": "postgres",
                "host": f"reader:{_PW}@db",
                "port": 5432,
                "database": "branch",
                "schema": "public",
            },
        ],
        "schema": [
            {
                "name": "members",
                "properties": [
                    {
                        "name": "member_id",
                        "logicalType": "string",
                        "customProperties": copy.deepcopy(_CP),
                        "transformLogic": f"dblink('{_URL}')",
                        "transformDescription": _KEEP,
                    }
                ],
            }
        ],
    }


def test_an_imported_document_is_exported_without_its_credentials_and_with_the_rest() -> None:
    provider = OdcsProvider()
    document = _third_party_document()
    exported = provider.render(provider.import_contract(copy.deepcopy(document)))
    published = json.dumps(exported)
    assert _PW not in published
    assert exported["customProperties"] == [_CP[0]]
    assert exported["authoritativeDefinitions"] == [document["authoritativeDefinitions"][0]]
    assert exported["support"] == document["support"]
    assert exported["servers"][0] == document["servers"][0]
    member = exported["schema"][0]["properties"][0]
    assert member["customProperties"] == [_CP[0]]
    assert "transformLogic" not in member and member["transformDescription"] == _KEEP
