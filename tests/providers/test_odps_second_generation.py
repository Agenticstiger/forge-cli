# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a contract that came from an ODPS bundle gives when it is exported again.

Its ODCS files import alone into a contract that validates, an input port goes with the build
it was made of, and tags stated twice come back twice.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli.validate import run_on_contract_dict
from fluid_build.providers.odcs.mappers.extras import FLUID_EXTRAS_PROPERTY
from fluid_build.providers.odcs.provider import OdcsProvider
from fluid_build.providers.odps_standard import BitolOdpsProvider

pytestmark = pytest.mark.unit

VERSIONS = pytest.mark.parametrize("fluid_version", ["0.7.5", "0.7.6", "0.7.7"])


def _build(*streams: str) -> Dict[str, Any]:
    return {
        "id": "load",
        "pattern": "acquisition",
        "engine": "dlt",
        "outputs": ["loans"],
        "properties": {
            "source": {
                "kind": "postgres",
                "mode": "full",
                "connection": {"host": "db.library.example", "database": "lending"},
                "streams": list(streams),
            }
        },
    }


def _edit(folder: Path, pattern: str, change: Any) -> None:
    (path,) = folder.glob(pattern)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def _library(**extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "domain": "library",
        "metadata": {
            "layer": "Silver",
            "owner": {"team": "lending", "email": "lending@library.example"},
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
                "contract": {"schema": [{"name": "book_id", "type": "string"}]},
            }
        ],
        **extra,
    }


def _export(contract: Dict[str, Any], out: Path) -> Dict[str, Any]:
    return BitolOdpsProvider(api_version="v1.1.0").render(contract, out_dir=out)


def _import(folder: Path) -> Dict[str, Any]:
    return BitolOdpsProvider().import_directory(folder)


def _import_alone(folder: Path) -> Dict[str, Any]:
    (path,) = folder.glob("*.odcs.yaml")
    return OdcsProvider().import_contract(yaml.safe_load(path.read_text(encoding="utf-8")))


def _record(folder: Path) -> Dict[str, Any]:
    (path,) = folder.glob("*.odcs.yaml")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    properties = document["customProperties"]
    return next(p for p in properties if p["property"] == FLUID_EXTRAS_PROPERTY)["value"]


def _errors(contract: Dict[str, Any]) -> List[Any]:
    result, rc = run_on_contract_dict(copy.deepcopy(contract))
    return [] if rc == 0 else list(result.errors)


def _ports(exported: Dict[str, Any]) -> List[str]:
    return [port["name"] for port in exported["product"].get("inputPorts") or []]


class TestAnOdcsFileOfAnImportedContract:
    @VERSIONS
    def test_it_imports_alone_and_validates(self, tmp_path: Path, fluid_version: str) -> None:
        _export(_library(fluidVersion=fluid_version, tags=["books"]), tmp_path / "first")
        exported = _export(_import(tmp_path / "first"), tmp_path / "second")

        alone = _import_alone(tmp_path / "second")

        assert _errors(alone) == []
        assert alone["fluidVersion"] == fluid_version
        # The version the port has goes out again with it.
        again = OdcsProvider().render(alone, expose_id="loans")
        (before,) = exported["contracts"].values()
        if fluid_version == "0.7.5":
            # No field for the id of a port's own contract before 0.7.6: it is derived anew.
            del again["id"], before["id"]
        assert again == before

    def test_it_holds_nothing_the_odps_import_kept_for_itself(self, tmp_path: Path) -> None:
        _export(_library(), tmp_path / "first")
        _export(_import(tmp_path / "first"), tmp_path / "second")

        assert "odps_passthrough" not in str(_record(tmp_path / "second"))

    @VERSIONS
    def test_a_file_of_an_earlier_version_imports_too(
        self, tmp_path: Path, fluid_version: str
    ) -> None:
        _export(_library(fluidVersion=fluid_version), tmp_path)
        (path,) = tmp_path.glob("*.odcs.yaml")
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        record = next(
            p["value"]
            for p in document["customProperties"]
            if p["property"] == FLUID_EXTRAS_PROPERTY
        )
        state = {"contract_id": "library.loans.loans"}
        record.setdefault("metadata", {})["odps_passthrough"] = {"type": "source-aligned"}
        entry = record.setdefault("exposes", {}).setdefault("loans", {})
        entry.update({"odps_passthrough": state, "version": "1"})
        # A version of the contract itself that its schema has no root field for, or that is free text.
        record.setdefault("root", {})["version"] = "2024-01"

        contract = OdcsProvider().import_contract(document)

        assert _errors(contract) == []
        assert "odps_passthrough" not in str(contract)
        kept = contract["extensions"]["odcs"]
        assert kept["version"] == "2024-01"
        assert kept["exposes"]["loans"]["version"] == "1"

    def test_a_semantic_version_stays_on_the_expose(self, tmp_path: Path) -> None:
        source = _library()
        source["exposes"][0]["version"] = "2.1.0"
        _export(source, tmp_path)

        assert _import_alone(tmp_path)["exposes"][0]["version"] == "2.1.0"


class TestAPortVersionThatIsFreeText:
    """An expose cannot state it, so an import parks it; every export writes it again."""

    FOREIGN = {
        "apiVersion": "v3.1.0",
        "kind": "DataContract",
        "id": "garden.beds",
        "name": "beds",
        "version": "2024-01",
        "status": "active",
        "schema": [
            {
                "name": "beds",
                "physicalType": "table",
                "properties": [{"name": "bed_id", "logicalType": "string"}],
            }
        ],
    }

    @staticmethod
    def _versions(contract: Dict[str, Any]) -> List[str]:
        product = BitolOdpsProvider(api_version="v1.1.0").render(contract)["product"]
        return [port["version"] for port in product["outputPorts"]]

    def test_of_a_foreign_file(self, tmp_path: Path) -> None:
        contract = OdcsProvider().import_contract(self.FOREIGN)

        assert _errors(contract) == []
        assert self._versions(contract) == ["2024-01"]
        assert OdcsProvider().render(contract, expose_id="beds")["version"] == "2024-01"

    def test_of_a_folder_with_no_product(self, tmp_path: Path) -> None:
        (tmp_path / "beds.odcs.yaml").write_text(yaml.safe_dump(self.FOREIGN), encoding="utf-8")
        contract = _import(tmp_path)

        assert _errors(contract) == []
        assert self._versions(contract) == ["2024-01"]

    def test_a_version_written_since_wins(self) -> None:
        contract = OdcsProvider().import_contract(self.FOREIGN)
        contract["exposes"][0]["version"] = "3.0.0"

        assert self._versions(contract) == ["3.0.0"]


class TestTheInputPortOfABuild:
    def test_a_source_that_names_no_streams_has_one_port(self, tmp_path: Path) -> None:
        build = _build()
        del build["properties"]["source"]["streams"]
        exported = _export(_library(builds=[build]), tmp_path)
        assert _ports(exported) == ["postgres-lending"]

        imported = _import(tmp_path)
        assert _export(imported, tmp_path / "again")["product"] == exported["product"]

        del imported["builds"]
        assert _ports(_export(imported, tmp_path / "without")) == []

    def test_a_port_added_by_hand_stays(self, tmp_path: Path) -> None:
        _export(_library(builds=[_build("loans_raw")]), tmp_path)
        archive = {
            "name": "loans_raw",
            "version": "2.0.0",
            "contractId": "postgres://archive/loans_raw",
        }
        _edit(tmp_path, "*.odps.yaml", lambda document: document["inputPorts"].append(archive))
        imported = _import(tmp_path)

        del imported["builds"]

        assert _export(imported, tmp_path / "again")["product"]["inputPorts"] == [archive]

    def test_of_two_sources_with_one_stream_name(self, tmp_path: Path) -> None:
        shop = _build("loans")
        shop["id"] = "shop"
        shop["properties"]["source"].update({"kind": "mysql"})
        _export(_library(builds=[_build("loans"), shop]), tmp_path)
        imported = _import(tmp_path)

        del imported["builds"][0]

        (port,) = _export(imported, tmp_path / "again")["product"]["inputPorts"]
        assert port["contractId"].startswith("mysql://")

    @staticmethod
    def _source(database: Any) -> Dict[str, Any]:
        """A build on a source that names no streams."""
        build = _build()
        source = build["properties"]["source"]
        del source["streams"]
        source["connection"] = {"database": database} if database else {}
        return {**build, "id": f"load_{database}"}

    @pytest.mark.parametrize("before", ["lending", None])
    def test_a_source_added_after_the_import_gets_its_port(
        self, tmp_path: Path, before: Any
    ) -> None:
        exported = _export(_library(builds=[self._source(before)]), tmp_path)
        imported = _import(tmp_path)

        imported["builds"].append(self._source("shop"))
        ports = _ports(_export(imported, tmp_path / "both"))
        assert ports == ["postgres-shop", *_ports(exported)]

        del imported["builds"][0]
        assert _ports(_export(imported, tmp_path / "one")) == ["postgres-shop"]

    def test_a_connection_put_back_changes_no_port(self, tmp_path: Path) -> None:
        source = _library(builds=[self._source("lending"), _build("loans_raw")])
        exported = _export(source, tmp_path)
        imported = _import(tmp_path)

        imported["builds"] = source["builds"]

        assert _export(imported, tmp_path / "again")["product"] == exported["product"]

    @pytest.mark.parametrize("streams", [("loans",), ()], ids=["a stream", "a whole source"])
    def test_a_port_edited_in_the_document_stays_as_edited(
        self, tmp_path: Path, streams: Any
    ) -> None:
        source = _library(builds=[_build(*streams)])
        _export(source, tmp_path)
        edit = {"contractId": "library.lending.loans", "version": "2.0.0", "tags": ["source"]}
        _edit(tmp_path, "*.odps.yaml", lambda document: document["inputPorts"][0].update(edit))
        imported = _import(tmp_path)

        for builds in (imported["builds"], source["builds"]):
            (port,) = _export({**imported, "builds": builds}, tmp_path / "again")["product"][
                "inputPorts"
            ]
            assert {key: port[key] for key in edit} == edit

        del imported["builds"]
        assert _ports(_export(imported, tmp_path / "without")) == []

    def test_a_stream_of_another_database_is_another_port(self, tmp_path: Path) -> None:
        _export(_library(builds=[_build("loans_raw")]), tmp_path)
        imported = _import(tmp_path)

        moved = _build("loans_raw")
        moved["properties"]["source"]["connection"]["database"] = "archive"
        imported["builds"] = [moved]

        (port,) = _export(imported, tmp_path / "again")["product"]["inputPorts"]
        assert port["contractId"] == "postgres://archive/loans_raw"

    @pytest.mark.parametrize("stream", ["postgres", "postgres-lending"])
    def test_a_stream_called_like_its_source(self, tmp_path: Path, stream: str) -> None:
        exported = _export(_library(builds=[_build(stream)]), tmp_path)
        imported = _import(tmp_path)
        assert _export(imported, tmp_path / "again")["product"] == exported["product"]

        del imported["builds"]
        assert _ports(_export(imported, tmp_path / "without")) == []

    @pytest.mark.parametrize(
        "properties",
        [
            "x",
            {"source": {"kind": 5}},
            {"source": {"kind": ["postgres"], "streams": ["loans"]}},
            {"source": {"kind": "postgres", "connection": "x"}},
            {"source": {"kind": "postgres", "connection": ["x"], "streams": ["loans"]}},
        ],
    )
    def test_odd_types_in_a_recorded_build_do_not_stop_the_import(
        self, tmp_path: Path, properties: Any
    ) -> None:
        _export(_library(builds=[_build("loans_raw")]), tmp_path)

        def change(document: Dict[str, Any]) -> None:
            for item in document["customProperties"]:
                if item["property"] == FLUID_EXTRAS_PROPERTY:
                    item["value"]["root"]["builds"][0]["properties"] = properties

        _edit(tmp_path, "*.odcs.yaml", change)

        assert _import(tmp_path)["builds"][0]["properties"] == properties

    def test_it_goes_with_the_build(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        exported = _export(_library(builds=[_build("public.loans")]), tmp_path)
        assert _ports(exported) == ["public.loans"]
        imported = _import(tmp_path)

        del imported["builds"]
        caplog.clear()
        again = _export(imported, tmp_path / "again")

        assert _ports(again) == []
        (message,) = [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING and "is left out" in r.getMessage()
        ]
        assert "inputPorts[public.loans]" in message

    def test_it_goes_with_its_stream_and_the_others_stay(self, tmp_path: Path) -> None:
        exported = _export(_library(builds=[_build("loans_raw", "books_raw")]), tmp_path)
        imported = _import(tmp_path)

        source = imported["builds"][0]["properties"]["source"]
        source["streams"] = ["books_raw", "members_raw"]
        ports = _export(imported, tmp_path / "again")["product"]["inputPorts"]

        assert {port["name"] for port in ports} == {"books_raw", "members_raw"}
        # The one that stayed is as the document had it: its build came back without a connection.
        before = {port["name"]: port for port in exported["product"]["inputPorts"]}
        assert next(p for p in ports if p["name"] == "books_raw") == before["books_raw"]

    def test_with_its_build_it_comes_back_as_it_was(self, tmp_path: Path) -> None:
        exported = _export(_library(builds=[_build("public.loans")]), tmp_path)

        again = _export(_import(tmp_path), tmp_path / "again")

        assert again["product"] == exported["product"]

    def test_a_port_of_another_contract_stays_whatever_the_builds_are(self, tmp_path: Path) -> None:
        _export(_library(builds=[_build("public.loans")]), tmp_path)
        (product,) = tmp_path.glob("*.odps.yaml")
        document = yaml.safe_load(product.read_text(encoding="utf-8"))
        members = {"name": "members", "version": "1.0.0", "contractId": "library.members.members"}
        document["inputPorts"].append(members)
        product.write_text(yaml.safe_dump(document), encoding="utf-8")
        imported = _import(tmp_path)

        del imported["builds"]

        assert _export(imported, tmp_path / "again")["product"]["inputPorts"] == [members]


class TestTagsStatedTwice:
    @pytest.mark.parametrize(
        ("root", "metadata"),
        [(["books"], ["books"]), (["books"], ["daily"]), (["books"], None), (None, ["books"])],
        ids=["the same", "different", "root only", "metadata only"],
    )
    def test_both_lists_come_back(self, tmp_path: Path, root: Any, metadata: Any) -> None:
        source = _library()
        if root:
            source["tags"] = root
        if metadata:
            source["metadata"]["tags"] = metadata
        _export(source, tmp_path)

        # The same from the folder and from its one ODCS file.
        for imported in (_import(tmp_path), _import_alone(tmp_path)):
            assert (imported.get("tags"), imported["metadata"].get("tags")) == (root, metadata)

    @pytest.mark.parametrize("edited", [["rare"], ["books", "rare"], None])
    def test_tags_changed_in_an_odcs_file_change_both(self, tmp_path: Path, edited: Any) -> None:
        source = _library(tags=["books"])
        source["metadata"]["tags"] = ["books"]
        _export(source, tmp_path)

        def change(document: Dict[str, Any]) -> None:
            document.pop("tags")
            if edited:
                document["tags"] = edited

        _edit(tmp_path, "*.odcs.yaml", change)
        imported = _import_alone(tmp_path)

        assert imported.get("tags") == imported["metadata"].get("tags") == edited

    def test_no_tags_recorded_as_null(self, tmp_path: Path) -> None:
        _export(_library(), tmp_path)

        def change(document: Dict[str, Any]) -> None:
            for item in document["customProperties"]:
                if item["property"] == FLUID_EXTRAS_PROPERTY:
                    item["value"].setdefault("metadata", {})["tags"] = None

        _edit(tmp_path, "*.odcs.yaml", change)

        for imported in (_import(tmp_path), _import_alone(tmp_path)):
            assert not imported.get("tags") and not imported["metadata"].get("tags")

    @pytest.mark.parametrize("edited", [["books"], ["rare"], None])
    def test_a_folder_of_odcs_files_gives_both(self, tmp_path: Path, edited: Any) -> None:
        source = _library(tags=["books"])
        source["metadata"]["tags"] = ["books"]
        _export(source, tmp_path)
        next(tmp_path.glob("*.odps.yaml")).unlink()
        _edit(tmp_path, "*.odcs.yaml", lambda document: document.update(tags=edited))

        imported = _import(tmp_path)

        assert imported.get("tags") == imported["metadata"].get("tags") == edited
        assert "_tags_in_both" not in str(imported)

    def test_tags_changed_in_the_document_change_both(self, tmp_path: Path) -> None:
        source = _library(tags=["books"])
        source["metadata"]["tags"] = ["books"]
        _export(source, tmp_path)
        (product,) = tmp_path.glob("*.odps.yaml")
        document = yaml.safe_load(product.read_text(encoding="utf-8"))
        document["tags"] = ["books", "daily"]
        product.write_text(yaml.safe_dump(document), encoding="utf-8")

        imported = _import(tmp_path)

        assert imported["tags"] == imported["metadata"]["tags"] == ["books", "daily"]
