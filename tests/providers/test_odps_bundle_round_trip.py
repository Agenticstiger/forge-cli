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
        source = _library("loans", "returns", fluidVersion="0.7.7", version="3.0.0")
        _bundle(source, tmp_path)
        next(tmp_path.glob("*.odps.yaml")).unlink()

        imported = BitolOdpsProvider().import_directory(tmp_path)

        assert imported["version"] == "3.0.0"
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


class TestADocumentEditedAfterTheExport:
    """What the product document states wins, and what the record says against it is named."""

    @staticmethod
    def _cycle(contract: Dict[str, Any], base: Path, change: Any) -> Dict[str, Any]:
        _bundle(contract, base)
        _edit(next(base.glob("*.odps.yaml")), change)
        return BitolOdpsProvider().import_directory(base)

    def test_the_team(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        team = {"name": "risk", "members": [{"username": "risk@library.example"}]}

        imported = self._cycle(_library(), tmp_path, lambda doc: doc.update(team=team))

        assert imported["metadata"]["owner"] == {"team": "risk", "email": "risk@library.example"}
        assert _again(imported)["product"]["team"] == team
        assert any("team was changed" in m for m in _warnings(caplog))

    def test_an_owner_completed_after_an_import_is_no_edited_team(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        document = {
            "apiVersion": "v1.1.0",
            "kind": "DataProduct",
            "id": "library.loans",
            "name": "Library loans",
            "status": "active",
            "team": {"name": "lending"},
            "outputPorts": [{"name": "loans", "version": "1.0.0", "contractId": "loans"}],
        }
        contract = BitolOdpsProvider().import_contract(document, base_path=tmp_path, lenient=True)
        owner = {"team": "lending", "email": "lending@library.example", "oncall": "desk"}
        contract["metadata"]["owner"] = owner

        caplog.clear()
        imported = self._cycle(contract, tmp_path / "out", lambda doc: None)

        assert imported["metadata"]["owner"] == owner
        assert not any("team was changed" in m for m in _warnings(caplog))

    def test_the_version(self, tmp_path: Path) -> None:
        contract = _library(fluidVersion="0.7.7", version="2.0.0")

        imported = self._cycle(contract, tmp_path, lambda doc: doc.update(version="3.0.0"))

        assert imported["version"] == "3.0.0"
        assert _again(imported)["product"]["version"] == "3.0.0"

    @pytest.mark.parametrize("home", ["root", "metadata"])
    @pytest.mark.parametrize("tags", [["weekly"], None])
    def test_the_tags(self, tmp_path: Path, home: str, tags: Any) -> None:
        contract = _library()
        (contract if home == "root" else contract["metadata"])["tags"] = ["daily"]
        contract["exposes"][0]["tags"] = ["pii"]

        def change(document: Dict[str, Any]) -> None:
            del document["tags"], document["outputPorts"][0]["tags"]
            if tags:
                document["tags"] = tags

        product = _again(self._cycle(contract, tmp_path, change))["product"]

        assert product.get("tags") == tags
        assert "tags" not in product["outputPorts"][0]

    @pytest.mark.parametrize(
        "change",
        [
            lambda doc: doc["inputPorts"][0].update(version="3.0.0"),
            lambda doc: doc["inputPorts"][0].update(contractId="another"),
            lambda doc: doc["inputPorts"].pop(0),
            lambda doc: doc.pop("inputPorts"),
        ],
        ids=["version", "contract", "one-deleted", "all-deleted"],
    )
    def test_the_input_ports(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, change: Any
    ) -> None:
        contract = _library(consumes=copy.deepcopy(TestInputPorts.CONSUMES))

        imported = self._cycle(contract, tmp_path, change)

        document = yaml.safe_load(next(tmp_path.glob("*.odps.yaml")).read_text(encoding="utf-8"))

        def by_name(product: Dict[str, Any]) -> List[Any]:
            return sorted(product.get("inputPorts") or [], key=lambda port: port["name"])

        assert by_name(_again(imported)["product"]) == by_name(document)
        assert any("'books' 2.1.0" in m for m in _warnings(caplog))


@pytest.mark.parametrize("fluid_version", ["0.7.5", "0.7.6", "0.7.7"])
def test_a_second_round_trip_still_validates(tmp_path: Path, fluid_version: str) -> None:
    contract = _library(fluidVersion=fluid_version)
    del contract["exposes"][0]["version"]
    if fluid_version == "0.7.5":
        del contract["packaging"]

    for cycle in ("first", "second", "third"):
        _bundle(contract, tmp_path / cycle)
        contract = BitolOdpsProvider().import_directory(tmp_path / cycle)
        result, rc = run_on_contract_dict(copy.deepcopy(contract))
        assert rc == 0, (cycle, result.errors)


@pytest.mark.parametrize(
    "blocks",
    [
        {"root": {"builds": [{"id": "b", "properties": "x"}], "consumes": "x"}},
        {"root": {"builds": "x", "consumes": ["x", {"exposeId": 5}]}},
        {"root": [], "metadata": {"layer": ["Gold"], "tags": 5, "owner": "x"}},
        {"root": {"expects": 5}, "metadata": []},
    ],
)
def test_odd_types_in_a_record_do_not_stop_the_import_itself(tmp_path: Path, blocks: Any) -> None:
    """The validation before the write refuses them, with a message that names them."""
    _bundle(_library(consumes=TestInputPorts.CONSUMES), tmp_path)

    def change(document: Dict[str, Any]) -> None:
        document["customProperties"] = [{"property": "fluidExtras", "value": blocks}]

    _edit(next(tmp_path.glob("*.odcs.yaml")), change)

    assert BitolOdpsProvider().import_directory(tmp_path)["id"] == "library.loans"


def test_files_of_two_products_do_not_lend_each_other_their_blocks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("loans", "returns"):
        _bundle(_library(name, id=f"library.{name}"), tmp_path)
    for product in tmp_path.glob("*.odps.yaml"):
        product.unlink()

    imported = BitolOdpsProvider().import_directory(tmp_path)

    assert not {"builds", "packaging"} & imported.keys()
    assert any("blocks of different contracts" in m for m in _warnings(caplog))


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

    @staticmethod
    def _deprecate_books(document: Dict[str, Any]) -> None:
        port = next(p for p in document["inputPorts"] if p["name"] == "books")
        port["deprecated"] = True
        port["customProperties"].append({"property": "shelf", "value": "B2"})

    def test_what_the_document_says_beyond_the_consume_goes_out_with_it(
        self, tmp_path: Path
    ) -> None:
        _bundle(_library(consumes=self.CONSUMES), tmp_path)
        product = next(tmp_path.glob("*.odps.yaml"))
        _edit(product, self._deprecate_books)
        imported = BitolOdpsProvider().import_directory(tmp_path)

        # Another order in the contract gives no port the data of another one.
        imported["consumes"].reverse()

        ports = {p["name"]: p for p in _again(imported)["product"]["inputPorts"]}
        edited = yaml.safe_load(product.read_text(encoding="utf-8"))["inputPorts"]
        assert ports == {port["name"]: port for port in edited}

    @pytest.mark.parametrize("change", ["version", "deleted"])
    def test_a_consume_changed_since_keeps_its_own_word_and_the_rest_is_named(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, change: str
    ) -> None:
        _bundle(_library(consumes=self.CONSUMES), tmp_path)
        _edit(next(tmp_path.glob("*.odps.yaml")), self._deprecate_books)
        imported = BitolOdpsProvider().import_directory(tmp_path)
        if change == "deleted":
            del imported["consumes"][0]
        else:
            imported["consumes"][0]["versionConstraint"] = "^3.0"

        caplog.clear()
        ports = {p["name"]: p for p in _again(imported)["product"]["inputPorts"]}

        assert "deprecated" not in ports["members"]
        if change == "deleted":
            assert "books" not in ports
        else:
            assert ports["books"]["version"] == "3.0.0" and "deprecated" not in ports["books"]
        (message,) = [m for m in _warnings(caplog) if "is left out" in m]
        assert "'inputPorts[books] version 2.1.0'" in message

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
