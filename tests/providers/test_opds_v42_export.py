# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ODPS 4.2 document the Linux Foundation exporter writes.

ODPS 4.2 names its data access interfaces and data contracts in profiles (``default`` is
required), states an ``outputPortType`` on every data access item and names a contract each
item points at. The exporter writes that shape when asked for 4.2 and leaves the 4.1 shape
as it was. Nothing is guessed: an expose whose location says no output port type has no
profile in a 4.2 document, and a contract the contract names no id for is not written.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.providers.opds.opds import OdpsProvider
from fluid_build.providers.opds.validator import _basic_validation, validate_against_opds_schema

pytestmark = pytest.mark.unit


def _expose(expose_id: str, binding: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "version": "1.0.0",
        "kind": "table",
        "binding": binding,
        "contract": {"schema": [{"name": "loan_id", "type": "STRING", "required": True}]},
        **extra,
    }


_WAREHOUSE = {
    "platform": "snowflake",
    "format": "snowflake_table",
    "location": {"database": "LIB", "schema": "PUBLIC", "table": "LOANS"},
}
_ARCHIVE = {
    "platform": "aws",
    "format": "parquet",
    "compression": "zstd",
    "location": {"bucket": "lib-archive", "path": "loans/"},
}
_FEED = {"platform": "local", "format": "jsonl", "location": {"path": "data/loans.jsonl"}}
_UNSAID = {"platform": "custom", "location": {}}


def _contract(exposes: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "sample.loans_v1",
        "name": "Sample Loans",
        "description": "Loans of a sample library.",
        "domain": "Lending",
        "metadata": {"productType": "ADP", "owner": {"team": "library-team"}},
        "exposes": (
            exposes
            if exposes is not None
            else [_expose("loans", _WAREHOUSE), _expose("archive", _ARCHIVE)]
        ),
    }


def _doc(contract: Dict[str, Any], version: str = "4.2", odcs: Optional[str] = "3.2.0") -> Dict:
    rendered = OdpsProvider(version=version, odcs_version=odcs).render(copy.deepcopy(contract))
    return rendered.get("artifacts", rendered)


def test_a_4_2_document_validates_against_the_4_2_schema() -> None:
    doc = _doc(
        _contract([_expose("loans", _WAREHOUSE), _expose("feed", _FEED), _expose("a", _ARCHIVE)])
    )
    valid, errors, kind = validate_against_opds_schema(doc, "4.2")
    assert kind == "full_schema" and valid, errors
    assert doc["version"] == "4.2"
    assert doc["schema"] == "https://opendataproducts.org/v4.2/schema/odps.json"


def test_the_export_reports_it_validated_against_the_version_it_wrote() -> None:
    rendered = OdpsProvider(version="4.2").render(_contract())
    assert rendered["validation"] == {"valid": True, "errors": []}


def test_the_first_profile_is_default_and_each_names_its_contract() -> None:
    doc = _doc(_contract())
    product = doc["product"]
    assert list(product["dataAccess"]) == ["default", "archive"]
    assert product["dataAccess"]["default"]["contract"] == {"$ref": "#/product/contract/default"}
    assert product["dataAccess"]["archive"]["contract"] == {"$ref": "#/product/contract/archive"}
    assert product["contract"] == {
        "default": {"id": "sample.loans_v1.loans", "type": "ODCS", "contractVersion": "3.2.0"},
        "archive": {"id": "sample.loans_v1.archive", "type": "ODCS", "contractVersion": "3.2.0"},
    }


def test_the_contract_of_a_profile_is_the_id_the_expose_pins() -> None:
    pinned = _expose("loans", _WAREHOUSE)
    pinned["contract"]["id"] = "urn:lib:contracts:loans"
    doc = _doc(_contract([pinned]))
    assert doc["product"]["contract"]["default"]["id"] == "urn:lib:contracts:loans"


def test_the_version_of_the_standard_is_the_odcs_version_asked_for() -> None:
    doc = _doc(_contract(), odcs="3.1.0")
    assert {c["contractVersion"] for c in doc["product"]["contract"].values()} == {"3.1.0"}
    default = _doc(_contract(), odcs=None)
    assert {c["contractVersion"] for c in default["product"]["contract"].values()} == {"3.1.0"}


def test_an_expose_that_says_no_output_port_type_has_no_profile_at_4_2() -> None:
    contract = _contract([_expose("mystery", _UNSAID), _expose("loans", _WAREHOUSE)])
    v4_2 = _doc(contract)
    assert list(v4_2["product"]["dataAccess"]) == ["default"]
    assert v4_2["product"]["dataAccess"]["default"]["name"] == {"en": "loans"}
    assert list(v4_2["product"]["contract"]) == ["default"]
    v4_1 = _doc(contract, version="4.1")
    assert list(v4_1["product"]["dataAccess"]) == ["default", "loans"]


def test_a_document_with_no_profile_names_no_data_access_and_no_contract() -> None:
    doc = _doc(_contract([_expose("mystery", _UNSAID)]))
    assert "dataAccess" not in doc["product"] and "contract" not in doc["product"]
    valid, errors, _kind = validate_against_opds_schema(doc, "4.2")
    assert valid, errors


def test_parquet_jsonl_and_compression_are_written_at_4_2_only() -> None:
    contract = _contract(
        [_expose("loans", _WAREHOUSE), _expose("a", _ARCHIVE), _expose("f", _FEED)]
    )
    items = _doc(contract)["product"]["dataAccess"]
    assert items["a"]["format"] == "Parquet" and items["a"]["compression"] == "zstd"
    assert items["f"]["format"] == "JSONL" and "compression" not in items["f"]
    older = _doc(contract, version="4.1")["product"]["dataAccess"]
    assert all("compression" not in item and "format" not in item for item in older.values())


@pytest.mark.parametrize("compression", ["snappy", "lz4", "", None, 7])
def test_a_compression_odps_does_not_name_is_not_written(compression: Any) -> None:
    binding = {**_ARCHIVE, "compression": compression}
    item = _doc(_contract([_expose("a", binding)]))["product"]["dataAccess"]["default"]
    assert "compression" not in item


def test_4_1_is_written_as_it_was() -> None:
    contract = _contract()
    explicit = _doc(contract, version="4.1")
    assert explicit["version"] == "4.1"
    assert explicit["schema"] == "https://opendataproducts.org/v4.1/schema/odps.json"
    assert "contract" not in explicit["product"]
    assert all("contract" not in item for item in explicit["product"]["dataAccess"].values())
    without = OdpsProvider().render(copy.deepcopy(contract))
    assert _strip_dates(without.get("artifacts", without)) == _strip_dates(explicit)


def _strip_dates(doc: Dict[str, Any]) -> Dict[str, Any]:
    copy_of = copy.deepcopy(doc)
    for details in copy_of["product"]["details"].values():
        details.pop("created", None)
        details.pop("updated", None)
    return copy_of


def test_a_4_2_document_carries_no_credential_of_a_binding() -> None:
    binding = {
        "platform": "aws",
        "format": "csv",
        "location": {"bucket": "lib-archive", "path": "{{ env.API_TOKEN }}"},
    }
    doc = _doc(_contract([_expose("archive", binding)]))
    assert "API_TOKEN" not in repr(doc)


def test_a_profile_name_is_written_as_a_part_of_a_json_pointer() -> None:
    from fluid_build.providers.opds.opds import _json_pointer_part

    assert _json_pointer_part("default") == "default"
    assert _json_pointer_part("a/b~c") == "a~1b~0c"
    assert _json_pointer_part("a b") == "a%20b"


@pytest.mark.parametrize("version", ["4.1", "4.2"])
def test_the_basic_check_reads_a_4_2_document_as_it_reads_a_4_1_one(version: str) -> None:
    """The structural fallback (a schema file that is not found) checks both versions."""
    valid, errors = _basic_validation({"product": {}}, version)
    assert not valid and errors == ["Missing required field: product.details"]
    good = _doc(_contract(), version=version)
    assert _basic_validation(good, version) == (True, None)
