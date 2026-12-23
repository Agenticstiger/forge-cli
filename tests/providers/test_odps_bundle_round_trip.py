# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Bitol ODPS bundle gives back the blocks its product document has no field for.

The export writes a contract's ``builds``, ``packaging`` and ``metadata.layer`` into the ODCS
contract beside each output port. The import of one ODCS file read them back and the import of
the bundle did not. Both go through one reader now, and these cases hold the two together.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli.validate import run_on_contract_dict
from fluid_build.providers.odcs.provider import OdcsProvider
from fluid_build.providers.odps_standard import BitolOdpsProvider

pytestmark = pytest.mark.unit

HELLO_WORLD = (
    Path(__file__).resolve().parents[2] / "examples" / "01-hello-world" / "contract.fluid.yaml"
)


def _hello_world() -> Dict[str, Any]:
    contract = yaml.safe_load(HELLO_WORLD.read_text(encoding="utf-8"))
    contract["fluidVersion"] = "0.7.6"
    contract["packaging"] = {"mode": "isolated"}
    return contract


def _port(name: str) -> Dict[str, Any]:
    return {
        "exposeId": name,
        "title": f"The {name} of the library",
        "kind": "table",
        "version": "1.0.0",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"out/{name}.parquet"},
        },
        "contract": {"schema": [{"name": "book_id", "type": "string", "required": True}]},
    }


def _library(*ports: str, **extra: Any) -> Dict[str, Any]:
    names = ports or ("loans",)
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "domain": "library",
        "metadata": {
            "layer": "Silver",
            "owner": {"team": "lending", "email": "lending@library.example", "oncall": "desk"},
        },
        "packaging": {"mode": "isolated"},
        "builds": [
            {"id": "make", "pattern": "embedded-logic", "engine": "sql", "outputs": list(names)}
        ],
        "exposes": [_port(name) for name in names],
    }
    contract.update(extra)
    return contract


def _bundle(contract: Dict[str, Any], out: Path, version: str = "v1.1.0") -> Dict[str, Any]:
    return BitolOdpsProvider(api_version=version).render(contract, out_dir=out)


def _again(imported: Dict[str, Any], version: str = "v1.1.0") -> Dict[str, Any]:
    return BitolOdpsProvider(api_version=version).render(imported)


def _edit(path: Path, change: Any) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def _recorded(odcs: Dict[str, Any]) -> Dict[str, Any]:
    return next(p for p in odcs["customProperties"] if p["property"] == "fluidExtras")["value"]


def _warnings(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("version", ["v1.0.0", "v1.1.0"])
class TestTheBundleKeepsWhatTheContractSays:
    def test_builds_packaging_and_layer_come_back(self, tmp_path: Path, version: str) -> None:
        source = _hello_world()
        _bundle(source, tmp_path, version)

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert [b["id"] for b in imported["builds"]] == [b["id"] for b in source["builds"]]
        assert imported["packaging"] == source["packaging"]
        assert imported["metadata"] == source["metadata"]

    def test_the_folder_and_the_single_file_read_the_same_blocks(
        self, tmp_path: Path, version: str
    ) -> None:
        _bundle(_library(), tmp_path, version)

        folder = BitolOdpsProvider().import_directory(tmp_path)
        single = OdcsProvider().import_contract(next(tmp_path.glob("*.odcs.yaml")))

        for key in ("fluidVersion", "kind", "builds", "packaging", "metadata"):
            assert folder[key] == single[key], key

    def test_the_imported_contract_validates_and_exports_the_same_product(
        self, tmp_path: Path, version: str
    ) -> None:
        exported = _bundle(_library("loans", "returns"), tmp_path, version)

        imported = BitolOdpsProvider().import_directory(tmp_path)

        result, rc = run_on_contract_dict(copy.deepcopy(imported))
        assert rc == 0, result.errors
        again = _again(imported, version)
        assert again["product"] == exported["product"]
        assert {k: _recorded(v)["root"] for k, v in again["contracts"].items()} == {
            k: _recorded(v)["root"] for k, v in exported["contracts"].items()
        }


class TestWhatThePortRecorded:
    def test_an_expose_keeps_its_title(self, tmp_path: Path) -> None:
        _bundle(_library(), tmp_path)

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert imported["exposes"][0]["title"] == "The loans of the library"

    def test_a_folder_of_odcs_files_alone_keeps_the_blocks(self, tmp_path: Path) -> None:
        source = _library("loans", "returns")
        _bundle(source, tmp_path)
        next(tmp_path.glob("*.odps.yaml")).unlink()

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert imported["packaging"] == source["packaging"]
        assert imported["metadata"]["layer"] == "Silver"
        assert [b["id"] for b in imported["builds"]] == ["make"]


class TestTagsAndDescription:
    @pytest.mark.parametrize("home", ["root", "metadata"])
    def test_tags_come_back_where_the_contract_has_them(self, tmp_path: Path, home: str) -> None:
        source = _library()
        (source if home == "root" else source["metadata"])["tags"] = ["books", "daily"]
        _bundle(source, tmp_path)

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert imported.get("tags") == source.get("tags")
        assert imported["metadata"].get("tags") == source["metadata"].get("tags")

    @pytest.mark.parametrize(
        "description", ["Every loan.", {"purpose": "Every loan.", "usage": "Join."}]
    )
    def test_a_description_keeps_its_form(self, tmp_path: Path, description: Any) -> None:
        _bundle(_library(description=description), tmp_path)

        assert BitolOdpsProvider().import_directory(tmp_path)["description"] == description


class TestTheProductType:
    def test_a_type_derived_from_the_layer_adds_no_product_type(self, tmp_path: Path) -> None:
        exported = _bundle(_library(), tmp_path)
        assert exported["product"]["type"]

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert "productType" not in imported["metadata"]

    def test_a_type_edited_in_the_document_wins(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        contract = _library()
        contract["metadata"]["productType"] = "ADP"
        _bundle(contract, tmp_path)
        _edit(
            next(tmp_path.glob("*.odps.yaml")),
            lambda doc: doc.update(type="consumerAligned"),
        )

        imported = BitolOdpsProvider().import_directory(tmp_path)

        # Silver is the layer of an aggregate product, and ``fluid validate`` refuses the pair.
        assert imported["metadata"]["productType"] == "CDP"
        assert "layer" not in imported["metadata"]
        assert any("'Silver'" in m and "'consumerAligned'" in m for m in _warnings(caplog))
        assert run_on_contract_dict(copy.deepcopy(imported))[1] == 0
        assert _again(imported)["product"]["type"] == "consumerAligned"


class TestSiblingContracts:
    def test_identical_copies_come_back_once_and_say_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _bundle(_library("loans", "returns"), tmp_path)

        caplog.clear()
        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert len(imported["builds"]) == 1
        assert not [m for m in _warnings(caplog) if "different values" in m]

    @pytest.mark.parametrize("edited", ["loans", "returns"])
    def test_the_first_port_of_the_document_wins_a_conflict_and_a_warning_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, edited: str
    ) -> None:
        # v1.0.0 has no ``type``, which would settle a layer the siblings disagree on.
        _bundle(_library("loans", "returns"), tmp_path, "v1.0.0")

        def change(document: Dict[str, Any]) -> None:
            blocks = _recorded(document)
            blocks["root"]["packaging"] = {"mode": "shared"}
            blocks["metadata"]["layer"] = "Gold"

        _edit(tmp_path / f"library.loans.{edited}.odcs.yaml", change)

        imported = BitolOdpsProvider().import_directory(tmp_path)

        first_was_edited = edited == "loans"
        assert imported["packaging"]["mode"] == ("shared" if first_was_edited else "isolated")
        assert imported["metadata"]["layer"] == ("Gold" if first_was_edited else "Silver")
        conflicts = [m for m in _warnings(caplog) if "different values" in m]
        assert len(conflicts) == 2
        assert all("'loans'" in m and "'returns'" in m for m in conflicts)
        assert "'packaging'" in conflicts[0] and "'metadata.layer'" in conflicts[1]


class TestInputPorts:
    CONSUMES = [
        {"productId": "library.catalogue", "exposeId": "books", "versionConstraint": "^2.1"},
        {"productId": "library.members", "exposeId": "members"},
    ]

    def test_consumes_come_back_and_are_not_parked_a_second_time(self, tmp_path: Path) -> None:
        exported = _bundle(_library(consumes=self.CONSUMES), tmp_path)
        assert len(exported["product"]["inputPorts"]) == 2

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert imported["consumes"] == self.CONSUMES
        assert "expects" not in imported["extensions"]["odps"]
        assert _again(imported)["product"] == exported["product"]

    def test_a_consume_deleted_after_the_import_stays_deleted(self, tmp_path: Path) -> None:
        _bundle(_library(consumes=self.CONSUMES), tmp_path)
        imported = BitolOdpsProvider().import_directory(tmp_path)

        del imported["consumes"][0]

        ports = _again(imported)["product"]["inputPorts"]
        assert [port["name"] for port in ports] == ["members"]

    def test_the_port_of_an_acquisition_build_keeps_what_the_document_said(
        self, tmp_path: Path
    ) -> None:
        build = {
            "id": "make",
            "pattern": "acquisition",
            "engine": "duckdb",
            "outputs": ["loans"],
            "properties": {
                "source": {
                    "kind": "postgres",
                    "mode": "full",
                    "connection": {"host": "db.library.example", "database": "lending"},
                    "streams": ["public.loans"],
                }
            },
        }
        exported = _bundle(_library(builds=[build]), tmp_path)
        assert exported["product"]["inputPorts"]

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert "connection" not in imported["builds"][0]["properties"]["source"]
        assert _again(imported)["product"] == exported["product"]
