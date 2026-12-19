# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What an imported document keeps outside the pass-through buckets is held to the export rules.

An import parks what FLUID has no field for in pass-through buckets, and hoists the buckets
into the contract's root ``extensions`` (``extensions.odcs``, ``extensions.odps``). It also
maps some of what a document holds into FLUID's own fields: a column's ``quality`` checks and
the structured ``description`` of a 0.7.6 contract. An exporter writes each of these back as it
was, so a connection string, a password or a signed link in one of them reached every export
(``providers/_export_safety.py`` reduces them): an item of a list that holds a credential is left
out whole, and what holds none is written as it was.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict

import pytest

from fluid_build.providers.odcs import OdcsProvider
from fluid_build.providers.odps_standard.provider import BitolOdpsProvider
from fluid_build.providers.opds.opds import OdpsProvider

pytestmark = pytest.mark.unit

_PW = "zzmarker123"  # pragma: allowlist secret
_URL = f"postgresql://reader:{_PW}@db.library.example/branch"  # pragma: allowlist secret
_KEEP = "keep-me-library"
_QUALITY = [
    {"type": "library", "metric": "nullValues", "mustBe": 0, "description": _KEEP},
    {"type": "sql", "query": f"select count(*) from dblink('{_URL}')", "mustBe": 0},
    {
        "type": "library",
        "metric": "rowCount",
        "mustBeGreaterThan": 0,
        "customProperties": [{"property": "password", "value": _PW}],
    },
]


def _contract(version: str = "0.7.3") -> Dict[str, Any]:
    return {
        "fluidVersion": version,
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


def _bitol(contract: Dict[str, Any], *, strict: bool) -> Any:
    provider = BitolOdpsProvider()
    provider.strict_validation = strict
    return provider.render(copy.deepcopy(contract))


def _renders(contract: Dict[str, Any]) -> Dict[str, str]:
    """The same contract as every document an export publishes."""
    return {
        "odcs 3.1.0": json.dumps(OdcsProvider().render(copy.deepcopy(contract), version="3.1.0")),
        "odcs 3.2.0": json.dumps(OdcsProvider().render(copy.deepcopy(contract), version="3.2.0")),
        "bitol": json.dumps(_bitol(contract, strict=False)),
        "lf 4.1": json.dumps(OdpsProvider().render(copy.deepcopy(contract))),
    }


def _third_party_document() -> Dict[str, Any]:
    return {
        "apiVersion": "v3.1.0",
        "kind": "DataContract",
        "id": "library.members",
        "version": "1.0.0",
        "status": "active",
        "name": "Members",
        "schema": [
            {
                "name": "members",
                "properties": [
                    {
                        "name": "member_id",
                        "logicalType": "string",
                        "quality": copy.deepcopy(_QUALITY),
                    }
                ],
            }
        ],
    }


# A column's quality checks ------------------------------------------------------------------


def test_a_credential_in_the_quality_of_an_imported_column_is_not_exported() -> None:
    provider = OdcsProvider()
    contract = provider.import_contract(_third_party_document())
    for version in ("3.1.0", "3.2.0"):
        exported = provider.render(copy.deepcopy(contract), version=version)
        assert _PW not in json.dumps(exported)
        member = exported["schema"][0]["properties"][0]
        assert member["quality"] == [_QUALITY[0]]


def test_a_credential_in_the_quality_parked_in_extensions_is_not_exported() -> None:
    """A contract that declares an older FLUID version keeps a column's quality in the
    extensions an import wrote, and the export moves it back into the column."""
    contract = _contract()
    contract["extensions"] = {
        "odcs": {
            "exposes": {"members": {"fields": {"member_id": {"quality": copy.deepcopy(_QUALITY)}}}}
        }
    }
    for name, published in _renders(contract).items():
        assert _PW not in published, name
    member = OdcsProvider().render(contract)["schema"][0]["properties"][0]
    assert member["quality"] == [_QUALITY[0]]


def test_a_credential_in_the_inline_quality_of_a_column_is_not_exported() -> None:
    contract = _contract("0.7.6")
    contract["exposes"][0]["contract"]["schema"][0]["quality"] = copy.deepcopy(_QUALITY)
    for name, published in _renders(contract).items():
        assert _PW not in published, name
    member = OdcsProvider().render(contract)["schema"][0]["properties"][0]
    assert member["quality"] == [_QUALITY[0]]


def test_a_strict_bitol_export_does_not_quote_a_credential_of_a_quality_check() -> None:
    """The check has no comparator, so the strict validation of the port would name it in its
    message; the check is left out first, so there is nothing to quote."""
    contract = _contract("0.7.6")
    contract["exposes"][0]["contract"]["schema"][0]["quality"] = [
        {"type": "sql", "query": f"select 1 from dblink('{_URL}')"}
    ]
    try:
        published = json.dumps(_bitol(contract, strict=True))
    except Exception as error:  # noqa: BLE001 - what the message holds is the point
        assert _PW not in str(error)
    else:
        assert _PW not in published


def test_the_quality_of_a_column_that_holds_no_credential_is_written_as_it_was() -> None:
    contract = _contract("0.7.6")
    clean = [_QUALITY[0], {"type": "text", "description": "No two members share a card"}]
    contract["exposes"][0]["contract"]["schema"][0]["quality"] = copy.deepcopy(clean)
    member = OdcsProvider().render(contract)["schema"][0]["properties"][0]
    assert member["quality"] == clean


# The extensions an import keeps, in every export ---------------------------------------------


def _servers() -> list:
    return [
        {"server": _KEEP, "type": "postgres", "host": "db.library.example", "port": 5432},
        {"server": "prod", "type": "oracle", "host": "db", "serviceName": f"scott/{_PW}@orcl"},
    ]


def test_a_credential_in_the_extensions_of_an_import_is_not_in_the_lf_export() -> None:
    contract = _contract()
    contract["extensions"] = {"odcs": {"metadata": {"servers": _servers()}}}
    published = json.dumps(OdpsProvider().render(contract))
    assert _PW not in published
    assert _KEEP in published


def test_a_credential_in_the_extensions_of_an_import_is_not_in_the_other_exports() -> None:
    contract = _contract()
    contract["extensions"] = {
        "odcs": {
            "metadata": {"servers": _servers()},
            "metadata_extra": {"tenant": f"https://reader:{_PW}@library.example", "team": _KEEP},
            "owner_extra": {
                "phone": _KEEP,
                "slack": f"https://hooks.library.example/x?token={_PW}",
            },
        }
    }
    for name, published in _renders(contract).items():
        assert _PW not in published, name


def test_a_clean_extension_is_exported_as_it_was() -> None:
    contract = _contract()
    contract["extensions"] = {"odcs": {"metadata": {"servers": [_servers()[0]]}}}
    exported = OdcsProvider().render(copy.deepcopy(contract))
    assert exported["servers"][0]["server"] == _KEEP


# The structured description of a 0.7.6 contract ----------------------------------------------


def _description() -> Dict[str, Any]:
    return {
        "purpose": "Members of the library.",
        "usage": _KEEP,
        "authoritativeDefinitions": [
            {"type": "doc", "url": f"https://wiki.library.example/{_KEEP}"},
            {"type": "doc", "url": _URL},
        ],
        "customProperties": [
            {"property": "steward", "value": _KEEP},
            {"property": "password", "value": _PW},
        ],
    }


def test_a_credential_in_the_description_object_is_not_exported() -> None:
    contract = _contract("0.7.6")
    contract["description"] = _description()
    for name, published in _renders(contract).items():
        assert _PW not in published, name
    odcs = OdcsProvider().render(contract)
    assert odcs["description"]["purpose"] == "Members of the library."
    assert odcs["description"]["usage"] == _KEEP
    assert odcs["description"]["authoritativeDefinitions"] == [
        {"type": "doc", "url": f"https://wiki.library.example/{_KEEP}"}
    ]
    assert odcs["description"]["customProperties"] == [{"property": "steward", "value": _KEEP}]


def test_a_description_object_that_holds_no_credential_is_exported_as_it_was() -> None:
    contract = _contract("0.7.6")
    contract["description"] = {
        "purpose": "Members.",
        "usage": _KEEP,
        "limitations": "None",
        "authoritativeDefinitions": [{"type": "doc", "url": "https://wiki.library.example/a"}],
        "customProperties": [{"property": "steward", "value": _KEEP}],
    }
    expected = copy.deepcopy(contract["description"])
    assert OdcsProvider().render(contract)["description"] == expected


def test_an_import_of_a_description_object_with_a_credential_is_not_exported() -> None:
    provider = OdcsProvider()
    document = _third_party_document()
    document["description"] = _description()
    exported = provider.render(provider.import_contract(document))
    assert _PW not in json.dumps(exported)
    assert exported["description"]["usage"] == _KEEP
