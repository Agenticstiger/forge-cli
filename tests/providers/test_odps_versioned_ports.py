# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One Bitol ODPS port name in several versions, and the v1.1.0 fields in a v1.0.0 export.

ODPS identifies a port by its name and its version. A FLUID exposeId is unique, so each
version is an expose of its own, and the port's name is kept beside it for the export.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli.validate import run_on_contract_dict
from fluid_build.providers.base import ProviderError
from fluid_build.providers.odps_standard import BitolOdpsProvider

pytestmark = pytest.mark.unit


def _port(version: str, name: str = "loans", **extra: Any) -> Dict[str, Any]:
    return {"name": name, "version": version, "contractId": f"{name}-{version}", **extra}


def _document(*ports: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {
        "apiVersion": "v1.1.0",
        "kind": "DataProduct",
        "id": "library.lending",
        "name": "Library lending",
        "version": "1.0.0",
        "status": "active",
        "outputPorts": list(ports),
        **extra,
    }


def _import(document: Dict[str, Any], base: Path) -> Dict[str, Any]:
    return BitolOdpsProvider().import_contract(document, base_path=base, lenient=True)


def _export(contract: Dict[str, Any], version: str = "v1.1.0", **kwargs: Any) -> Dict[str, Any]:
    return BitolOdpsProvider(api_version=version).render(contract, **kwargs)


def _ids(contract: Dict[str, Any]) -> List[str]:
    return [expose["exposeId"] for expose in contract["exposes"]]


class TestExposeIds:
    def test_each_version_of_a_shared_name_is_an_expose_of_its_own(self, tmp_path: Path) -> None:
        document = _document(_port("1.0.0"), _port("2.0.0"), _port("1.0.0", name="returns"))

        imported = _import(document, tmp_path)

        assert _ids(imported) == ["loans_v1_0_0", "loans_v2_0_0", "returns"]
        assert run_on_contract_dict(copy.deepcopy(imported))[1] == 0
        assert _export(imported)["product"] == document

    def test_the_ids_do_not_depend_on_the_order_of_the_document(self, tmp_path: Path) -> None:
        one, two = _port("1.0.0"), _port("v2.0.0")

        forward = _import(_document(one, two), tmp_path)
        backward = _import(_document(two, one), tmp_path)

        assert _ids(forward) == ["loans_v1_0_0", "loans_v2_0_0"]
        assert _ids(backward) == _ids(forward)[::-1]

    def test_an_id_another_port_already_has_is_not_given_twice(self, tmp_path: Path) -> None:
        document = _document(
            _port("1.0.0", name="loans_v1_0_0"), _port("1.0.0"), _port("1-0-0"), _port("2.0.0")
        )

        imported = _import(document, tmp_path)

        assert _ids(imported) == [
            "loans_v1_0_0",
            "loans_v1_0_0_2",
            "loans_v1_0_0_3",
            "loans_v2_0_0",
        ]
        assert _export(imported)["product"] == document


class TestTheSamePortTwice:
    def test_an_import_refuses_one_name_and_one_version_twice(self, tmp_path: Path) -> None:
        second = {**_port("1.0.0"), "contractId": "another"}

        with pytest.raises(ProviderError, match="both named 'loans' with version '1.0.0'"):
            _import(_document(_port("1.0.0"), second), tmp_path)

    def test_an_export_refuses_a_version_edited_to_a_siblings(self, tmp_path: Path) -> None:
        imported = _import(_document(_port("1.0.0"), _port("2.0.0")), tmp_path)
        imported["exposes"][1]["version"] = "1.0.0"
        out = tmp_path / "out"

        with pytest.raises(ProviderError, match="'loans' version '1.0.0'.*'loans_v2_0_0'"):
            _export(imported, out_dir=out)
        assert not out.exists()


def test_what_was_filled_in_after_an_import_is_exported(tmp_path: Path) -> None:
    """The import fills what FLUID requires and the document does not say. The export takes that
    back off, and only that."""
    imported = _import(_document(_port("1.0.0")), tmp_path)
    expose = imported["exposes"][0]
    assert expose["contract"]["schema"] == [] and expose["binding"]["platform"] == "other"
    assert "type" not in _export(imported)["product"]["outputPorts"][0]

    expose["contract"]["schema"] = [{"name": "book_id", "type": "string"}]
    expose["binding"] = {"platform": "kafka", "format": "json", "location": {"topic": "loans"}}
    exported = _export(imported)

    assert exported["product"]["outputPorts"][0]["type"] == "kafka"
    (contract,) = exported["contracts"].values()
    assert [p["name"] for p in contract["schema"][0]["properties"]] == ["book_id"]


def test_an_export_names_what_belongs_to_an_expose_that_was_renamed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    imported = _import(_document(_port("1.0.0", deprecated=True), _port("2.0.0")), tmp_path)
    imported["exposes"][0]["exposeId"] = "borrowings"

    caplog.set_level(logging.WARNING)
    ports = _export(imported)["product"]["outputPorts"]

    assert [port["name"] for port in ports] == ["borrowings", "loans"]
    assert not any("deprecated" in port for port in ports)
    (message,) = [r.getMessage() for r in caplog.records if "is left out" in r.getMessage()]
    assert "'exposes[loans_v1_0_0]'" in message and "loans_v2_0_0" not in message


def test_a_folder_gives_each_version_the_schema_of_its_own_contract(tmp_path: Path) -> None:
    contract = _import(_document(_port("1.0.0"), _port("2.0.0")), tmp_path)
    for expose, column in zip(contract["exposes"], ("book_id", "copy_id"), strict=True):
        expose["contract"]["schema"] = [{"name": column, "type": "string"}]
    exported = _export(contract, out_dir=tmp_path / "out")
    assert sorted(exported["contracts"]) == ["loans-1.0.0", "loans-2.0.0"]

    imported = BitolOdpsProvider().import_directory(tmp_path / "out")

    columns = {e["exposeId"]: e["contract"]["schema"][0]["name"] for e in imported["exposes"]}
    assert columns == {"loans_v1_0_0": "book_id", "loans_v2_0_0": "copy_id"}
    assert _export(imported)["product"] == exported["product"]


def test_versions_of_one_input_port_each_take_their_own_contract(tmp_path: Path) -> None:
    ports = [_port("1.0.0", name="books"), _port("2.0.0", name="books")]
    for port in ports:
        odcs = {
            "apiVersion": "v3.1.0",
            "kind": "DataContract",
            "id": port["contractId"],
            "version": port["version"],
            "status": "active",
            "schema": [
                {
                    "name": "books",
                    "logicalType": "object",
                    "properties": [{"name": f"c{port['version'][0]}", "logicalType": "string"}],
                }
            ],
        }
        path = tmp_path / f"{port['contractId']}.odcs.yaml"
        path.write_text(yaml.safe_dump(odcs), encoding="utf-8")

    imported = _import(_document(_port("1.0.0"), inputPorts=ports), tmp_path)

    expects = imported["extensions"]["odps"]["expects"]
    assert [e["contract"]["schema"][0]["name"] for e in expects] == ["c1", "c2"]
    assert _export(imported)["product"]["inputPorts"] == ports


class TestCatalogs:
    """A catalog keeps a port under its name, so there each version has a name of its own."""

    def _contract(self, base: Path) -> Dict[str, Any]:
        return _import(_document(_port("1.0.0"), _port("2.0.0")), base)

    def test_the_data_mesh_manager_gets_one_name_per_version(self, tmp_path: Path) -> None:
        from fluid_build.providers.datamesh_manager import DataMeshManagerProvider

        contract = self._contract(tmp_path)
        before = copy.deepcopy(contract)
        provider = DataMeshManagerProvider(api_key="test", api_url="http://127.0.0.1:9")

        ports = provider._to_data_product_odps(contract)["outputPorts"]

        assert [port["name"] for port in ports] == ["loans_v1_0_0", "loans_v2_0_0"]
        assert [port["contractId"] for port in ports] == ["loans-1.0.0", "loans-2.0.0"]
        assert contract == before

    def test_the_published_document_has_one_name_per_version(self, tmp_path: Path) -> None:
        from fluid_build.api.catalog_publication import _render_odps_yaml

        rendered = yaml.safe_load(_render_odps_yaml(self._contract(tmp_path)) or "")

        assert [p["name"] for p in rendered["outputPorts"]] == ["loans_v1_0_0", "loans_v2_0_0"]

    def test_a_port_with_one_version_keeps_the_name_it_was_published_under(
        self, tmp_path: Path
    ) -> None:
        """Another name would put the published product's port in the catalog a second time."""
        from fluid_build.api.catalog_publication import _render_odps_yaml
        from fluid_build.providers.datamesh_manager import DataMeshManagerProvider

        document = _document(
            _port("1.0.0"), _port("1.0.0", name="returns"), _port("2.0.0", "returns")
        )
        contract = _import(document, tmp_path)
        provider = DataMeshManagerProvider(api_key="test", api_url="http://127.0.0.1:9")

        published = yaml.safe_load(_render_odps_yaml(contract) or "")["outputPorts"]
        sent = provider._to_data_product_odps(contract)["outputPorts"]

        names = ["loans", "returns_v1_0_0", "returns_v2_0_0"]
        assert [port["name"] for port in published] == names
        assert [port["name"] for port in sent] == names


class TestAV100Export:
    FIELDS = {"deprecated": True, "synonyms": [{"synonym": "Borrowed books"}]}

    def test_it_names_what_v100_has_no_field_for(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        document = _document(
            _port("1.0.0", id="out", **self.FIELDS),
            inputPorts=[_port("1.0.0", name="books", id="in")],
            **self.FIELDS,
        )
        imported = _import(document, tmp_path)

        caplog.set_level(logging.WARNING)
        product = _export(imported, "v1.0.0")["product"]

        assert not {"deprecated", "synonyms"} & product.keys()
        assert not {"id", "deprecated", "synonyms"} & product["outputPorts"][0].keys()
        (message,) = [
            r.getMessage() for r in caplog.records if "has no field for" in r.getMessage()
        ]
        for name in (
            "'deprecated'",
            "'synonyms'",
            "'outputPorts[loans].id'",
            "'outputPorts[loans].deprecated'",
            "'inputPorts[books].id'",
        ):
            assert name in message
        assert "ODPS_API_VERSION=v1.1.0" in message

    @pytest.mark.parametrize("version", ["v1.0.0", "v1.1.0"])
    def test_it_says_nothing_when_nothing_is_left_out(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, version: str
    ) -> None:
        fields = self.FIELDS if version == "v1.1.0" else {}
        imported = _import(_document(_port("1.0.0"), **fields), tmp_path)

        caplog.set_level(logging.WARNING)
        _export(imported, version)

        assert "has no field for" not in caplog.text
