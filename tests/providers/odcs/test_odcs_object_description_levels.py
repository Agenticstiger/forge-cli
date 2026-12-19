# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A description object below the root of a contract is read as the text it states.

ODCS gives the root of a contract a description object (``{purpose, usage, limitations}``) and a
schema object and a property a string, and so does FLUID. A third party's document may still write
an object at those levels, and ``fluid odcs import`` keeps the file. The object is read as its
``purpose``: its other members (``authoritativeDefinitions``, ``customProperties``) are metadata of
their own, no text to show, and one may hold a credential.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict

import pytest

from fluid_build.providers.odcs import OdcsProvider

pytestmark = pytest.mark.unit

_PW = "zz-level-pw-91"  # pragma: allowlist secret
_OBJECT_OF_THE_TABLE = {
    "purpose": "Loans, per branch",
    "customProperties": [{"property": "dbPassword", "value": _PW}],
}
_OBJECT_OF_THE_COLUMN = {
    "purpose": "Loan number",
    "authoritativeDefinitions": [
        {"type": "wiki", "url": f"postgresql://reader:{_PW}@db.library.example/branch"}
    ],
}


def _document() -> Dict[str, Any]:
    return {
        "apiVersion": "v3.1.0",
        "kind": "DataContract",
        "id": "library.loans",
        "version": "1.0.0",
        "status": "active",
        "name": "Loans",
        "schema": [
            {
                "name": "loans",
                "description": copy.deepcopy(_OBJECT_OF_THE_TABLE),
                "properties": [
                    {
                        "name": "loan_id",
                        "logicalType": "string",
                        "description": copy.deepcopy(_OBJECT_OF_THE_COLUMN),
                    }
                ],
            }
        ],
    }


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.library.loans",
        "name": "Loans",
        "description": "Loans, as the desk holds them",
        "domain": "library",
        "metadata": {
            "layer": "Bronze",
            "owner": {"team": "circulation", "email": "c@library.example"},
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "description": copy.deepcopy(_OBJECT_OF_THE_TABLE),
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/loans.parquet"},
                },
                "contract": {
                    "schema": [
                        {
                            "name": "loan_id",
                            "type": "string",
                            "description": copy.deepcopy(_OBJECT_OF_THE_COLUMN),
                        }
                    ]
                },
            }
        ],
    }


def test_the_importer_reads_a_description_object_as_its_purpose() -> None:
    contract = OdcsProvider().import_contract(_document())

    expose = contract["exposes"][0]
    assert expose["description"] == "Loans, per branch"
    assert expose["contract"]["schema"][0]["description"] == "Loan number"
    assert _PW not in json.dumps(contract)


@pytest.mark.parametrize("version", ["3.1.0", "3.2.0"])
def test_the_exporter_writes_a_description_object_as_its_purpose(version: str) -> None:
    document = OdcsProvider().render(_contract(), version=version)

    table = document["schema"][0]
    assert table["description"] == "Loans, per branch"
    assert table["properties"][0]["description"] == "Loan number"
    assert _PW not in json.dumps(document)


def test_a_description_string_is_written_as_it_was() -> None:
    contract = _contract()
    expose = contract["exposes"][0]
    expose["description"] = "Loans, per branch"
    expose["contract"]["schema"][0]["description"] = "Loan number"

    table = OdcsProvider().render(contract)["schema"][0]

    assert table["description"] == "Loans, per branch"
    assert table["properties"][0]["description"] == "Loan number"
