# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract can state one version for itself: the root ``version`` of the 0.7.7 preview.

The version of the contract as a whole is a semantic version. Each expose keeps its own
``version``. Older schemas stay as they were: a root ``version`` on a 0.7.6 contract is
refused with the preview-field hint. The validation report, the ODPS, ODCS, Data Mesh
Manager and OPDS exports state it, and the ODCS and ODPS importers write it back when the
declared schema has a place for it (and keep it in the round-trip bucket when it has not).
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest
import yaml

from fluid_build._schema_versions import schema_label
from fluid_build.providers.datamesh_manager._contract_builders import (
    _build_data_contract_dcs,
    _build_data_contract_odcs,
)
from fluid_build.providers.odcs import OdcsProvider
from fluid_build.providers.odcs.mappers import normalize
from fluid_build.providers.odps_standard import BitolOdpsProvider
from fluid_build.providers.opds.opds import OdpsProvider as OpdsProvider
from fluid_build.schema_manager import FluidSchemaManager, ValidationResult
from fluid_build.util.contract import (
    get_contract_version,
    get_expose_versions,
    get_fluid_version,
)

pytestmark = pytest.mark.unit


def _expose(expose_id: str, columns: List[str], version: str | None = None) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "LIBRARY", "schema": "CATALOGUE", "table": expose_id.upper()},
        },
        "contract": {"schema": [{"name": c, "type": "string"} for c in columns]},
    }
    if version is not None:
        expose["version"] = version
    return expose


def _library(fluid_version: str = "0.7.7", version: str | None = "1.2.0") -> Dict[str, Any]:
    """Members, their memberships and monthly fees, and the book catalogue."""
    contract: Dict[str, Any] = {
        "fluidVersion": fluid_version,
        "kind": "DataProduct",
        "id": "gold.library.members",
        "name": "Library members",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "lending-desk", "email": "lending-desk@example.org"},
        },
        "exposes": [
            _expose("members", ["member_id", "full_name"], version="3.0.0"),
            _expose("memberships", ["member_id", "monthly_fee"]),
        ],
    }
    if version is not None:
        contract["version"] = version
    return contract


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _validate(manager: FluidSchemaManager, contract: Dict[str, Any]) -> ValidationResult:
    return manager.validate_contract(
        contract, schema_version=contract["fluidVersion"], offline_only=True
    )


def _messages(result: ValidationResult) -> List[str]:
    return [getattr(e, "message", str(e)) for e in result.errors]


class TestSchema:
    def test_root_version_validates_on_077(self, manager):
        result = _validate(manager, _library())
        assert result.is_valid, _messages(result)

    @pytest.mark.parametrize("value", ["0.0.1", "10.20.30", "1.2.0-rc.1", "1.2.0+build.7"])
    def test_every_semver_form_is_accepted(self, manager, value):
        result = _validate(manager, _library(version=value))
        assert result.is_valid, _messages(result)

    def test_a_contract_with_no_version_still_validates(self, manager):
        result = _validate(manager, _library(version=None))
        assert result.is_valid, _messages(result)

    @pytest.mark.parametrize("value", ["1.2", "v1.2.0", 1.2, 1, ""])
    def test_a_value_that_is_not_a_semver_is_refused(self, manager, value):
        result = _validate(manager, _library(version=value))
        assert not result.is_valid

    def test_077_places_the_key_after_name(self):
        schema = manager_schema()
        keys = list(schema["properties"])
        assert keys.index("version") == keys.index("name") + 1
        assert schema["properties"]["version"]["$ref"] == "#/$defs/semver"

    @pytest.mark.parametrize("older", ["0.7.1", "0.7.5", "0.7.6"])
    def test_older_schemas_refuse_a_root_version(self, manager, older):
        result = _validate(manager, _library(fluid_version=older))
        assert not result.is_valid

    def test_a_076_contract_is_told_to_declare_077(self, manager):
        result = _validate(manager, _library(fluid_version="0.7.6"))
        text = " ".join(_messages(result))
        assert "'version'" in text
        assert f"{schema_label('0.7.7')} schema" in text


def manager_schema() -> Dict[str, Any]:
    return FluidSchemaManager().get_schema("0.7.7", offline_only=True)


class TestReport:
    def test_the_validation_report_states_the_contract_version(self):
        from fluid_build.cli.contract_validation import ContractValidator

        with patch(
            "fluid_build.cli.contract_validation.load_contract_with_overlay",
            return_value=_library(),
        ):
            report = ContractValidator(
                Path("library.fluid.yaml"), use_cache=False, track_history=False, check_data=False
            ).validate()
        assert report.contract_version == "1.2.0"

    def test_the_report_keeps_its_default_when_none_is_stated(self):
        from fluid_build.cli.contract_validation import ContractValidator

        with patch(
            "fluid_build.cli.contract_validation.load_contract_with_overlay",
            return_value=_library(version=None),
        ):
            report = ContractValidator(
                Path("library.fluid.yaml"), use_cache=False, track_history=False, check_data=False
            ).validate()
        assert report.contract_version == "0.0.0"


class TestUtil:
    def test_get_contract_version_reads_the_root_version(self):
        assert get_contract_version(_library()) == "1.2.0"

    @pytest.mark.parametrize("value", [None, "", "  ", 1.2, 3, ["1.2.0"], {"a": 1}])
    def test_get_contract_version_is_none_without_a_string(self, value):
        contract = _library()
        contract["version"] = value
        assert get_contract_version(contract) is None

    def test_get_contract_version_is_none_when_absent(self):
        assert get_contract_version(_library(version=None)) is None
        assert get_contract_version({"fluidVersion": "0.7.7"}) is None

    def test_get_fluid_version_reads_the_schema_version(self):
        assert get_fluid_version(_library()) == "0.7.7"
        assert get_fluid_version({}) is None

    def test_get_expose_versions_names_the_exposes_that_state_one(self):
        assert get_expose_versions(_library()) == {"members": "3.0.0"}

    def test_get_expose_versions_skips_what_cannot_be_named_or_read(self):
        contract = {
            "exposes": [
                {"exposeId": "a", "version": "1.0.0"},
                {"version": "2.0.0"},
                {"exposeId": "b", "version": 7},
                {"exposeId": "c", "version": ""},
                {"exposeId": "d", "version": " "},
                {"exposeId": ["e"], "version": "1.0.0"},
                {"exposeId": {"k": 1}, "version": "1.0.0"},
                {"exposeId": 5, "version": "1.0.0"},
                "not an expose",
            ]
        }
        assert get_expose_versions(contract) == {"a": "1.0.0"}
        assert get_expose_versions({}) == {}


def _team(_fluid):
    return "lending-desk"


def _provider(_fluid):
    return "snowflake"


class TestExports:
    def test_odcs_whole_contract_states_the_root_version(self):
        doc = OdcsProvider().render(_library(), out=None)
        assert doc["version"] == "1.2.0"

    def test_odcs_per_port_keeps_the_expose_own_version(self):
        doc = OdcsProvider().render(_library(), out=None, expose_id="members")
        assert doc["version"] == "3.0.0"

    def test_odcs_per_port_without_its_own_version_shows_the_root(self):
        doc = OdcsProvider().render(_library(), out=None, expose_id="memberships")
        assert doc["version"] == "1.2.0"

    def test_odcs_defaults_when_no_version_is_stated(self):
        doc = OdcsProvider().render(_library(version=None), out=None)
        assert doc["version"] == "1.0.0"

    def test_odps_states_the_root_version(self, tmp_path):
        bundle = BitolOdpsProvider().render(_library(), out_dir=tmp_path)
        assert bundle["product"]["version"] == "1.2.0"

    def test_odps_defaults_when_no_version_is_stated(self, tmp_path):
        bundle = BitolOdpsProvider().render(_library(version=None), out_dir=tmp_path)
        assert bundle["product"]["version"] == "1.0.0"

    def test_data_mesh_manager_odcs_payload_states_it(self):
        payload = _build_data_contract_odcs(
            _library(),
            "gold.library.members",
            derive_team_id_fn=_team,
            extract_provider_fn=_provider,
        )
        assert payload["version"] == "1.2.0"

    def test_data_mesh_manager_dcs_payload_states_it(self):
        payload = _build_data_contract_dcs(
            _library(),
            "gold.library.members",
            derive_team_id_fn=_team,
            extract_provider_fn=_provider,
        )
        assert payload["info"]["version"] == "1.2.0"

    def test_data_mesh_manager_defaults_when_no_version_is_stated(self):
        kwargs = {"derive_team_id_fn": _team, "extract_provider_fn": _provider}
        odcs = _build_data_contract_odcs(_library(version=None), "p", **kwargs)
        dcs = _build_data_contract_dcs(_library(version=None), "p", **kwargs)
        assert odcs["version"] == "1.0.0"
        assert dcs["info"]["version"] == "1.0.0"

    def test_opds_states_the_root_version(self):
        provider = OpdsProvider()
        assert provider._extract_version_info(_library()) == "1.2.0"

    def test_opds_states_no_version_the_contract_does_not_state(self):
        """Not the major an id suffix names, and not a default: ``memberships`` states no
        version, so the exposes state none together either."""
        provider = OpdsProvider()
        contract = _library(version=None)
        contract["id"] = "gold.library.members_v4.1"
        assert provider._extract_version_info(contract) is None
        assert provider._extract_version_info(_library(version=None)) is None

    def test_opds_states_the_version_every_expose_states(self):
        contract = _library(version=None)
        for expose in contract["exposes"]:
            expose["version"] = "3.0.0"
        assert OpdsProvider()._extract_version_info(contract) == "3.0.0"

    def test_opds_does_not_read_metadata_version(self):
        contract = _library(version=None)
        contract["metadata"]["version"] = "9.9.9"
        assert OpdsProvider()._extract_version_info(contract) is None


class TestRootDeclares:
    def test_the_schema_is_asked(self):
        assert normalize.root_declares("0.7.7", "version") is True
        assert normalize.root_declares("0.7.6", "version") is False
        assert normalize.root_declares("0.7.1", "version") is False

    def test_a_version_the_schema_does_not_accept_is_not_a_root_version(self):
        assert normalize.root_version_fits("0.7.7", "1.2.0") is True
        assert normalize.root_version_fits("0.7.7", "2024-01") is False
        assert normalize.root_version_fits("0.7.6", "1.2.0") is False
        assert normalize.root_version_fits("0.7.7", "1.2.0\n") is False


def _odcs_source(fluid_version: str, version: str = "1.2.0") -> Dict[str, Any]:
    """An ODCS document whose recorded FLUID version is ``fluid_version``."""
    fluid = _library(fluid_version=fluid_version, version=version)
    if fluid_version != "0.7.7":
        fluid.pop("version", None)
        fluid["metadata"]["version"] = version
    doc = OdcsProvider().render(fluid, out=None)
    doc["version"] = version
    return doc


class TestOdcsImport:
    def test_a_declared_077_writes_the_root_version(self):
        imported = OdcsProvider().import_contract(_odcs_source("0.7.7"))
        assert imported["fluidVersion"] == "0.7.7"
        assert imported["version"] == "1.2.0"
        assert "version" not in imported["metadata"]
        assert "version" not in imported["extensions"]["odcs"]

    def test_a_declared_077_import_validates(self, manager):
        imported = OdcsProvider().import_contract(_odcs_source("0.7.7"))
        result = _validate(manager, imported)
        assert result.is_valid, _messages(result)

    def test_a_declared_076_keeps_the_bucket(self, manager):
        imported = OdcsProvider().import_contract(_odcs_source("0.7.6"))
        assert imported["fluidVersion"] == "0.7.6"
        assert "version" not in imported
        assert imported["extensions"]["odcs"]["version"] == "1.2.0"
        assert _validate(manager, imported).is_valid

    def test_a_version_the_schema_would_refuse_stays_in_the_bucket(self):
        imported = OdcsProvider().import_contract(_odcs_source("0.7.7", version="2024-01"))
        assert "version" not in imported
        assert imported["extensions"]["odcs"]["version"] == "2024-01"

    def test_whole_contract_survives_fluid_to_odcs_to_fluid(self):
        provider = OdcsProvider()
        original = _library()
        back = provider.import_contract(provider.render(original, out=None))
        assert back["version"] == "1.2.0"
        assert provider.render(back, out=None)["version"] == "1.2.0"

    def test_an_imported_contract_is_a_fixed_point_at_077(self):
        provider = OdcsProvider()
        odcs = _odcs_source("0.7.7")
        result = provider.roundtrip_check(odcs)
        assert result["equal"], result

    def test_an_edited_root_version_wins_over_the_bucket(self):
        provider = OdcsProvider()
        imported = provider.import_contract(_odcs_source("0.7.6"))
        imported["fluidVersion"] = "0.7.7"
        imported["version"] = "2.0.0"
        assert provider.render(imported, out=None)["version"] == "2.0.0"

    def test_the_bucket_replays_only_when_the_root_has_none(self):
        provider = OdcsProvider()
        imported = provider.import_contract(_odcs_source("0.7.6"))
        assert provider.render(imported, out=None)["version"] == "1.2.0"

    def test_rehydrate_puts_a_bucketed_version_at_the_root(self):
        imported = OdcsProvider().import_contract(_odcs_source("0.7.6"))
        assert normalize.rehydrate(imported)["version"] == "1.2.0"
        assert "version" not in normalize.rehydrate(imported)["metadata"]


class TestOdpsImport:
    def _bundle(self, tmp_path: Path, fluid: Dict[str, Any]) -> Path:
        BitolOdpsProvider().render(fluid, out_dir=tmp_path)
        return next(tmp_path.glob("*.odps.yaml"))

    def _older_bundle(self, tmp_path: Path, declared: str) -> Path:
        """A bundle whose port contracts record ``declared`` as the FLUID version."""
        path = self._bundle(tmp_path, _library())
        for port in tmp_path.glob("*.odcs.yaml"):
            port.write_text(port.read_text().replace("0.7.7", declared))
        return path

    def test_a_declared_077_writes_the_root_version(self, tmp_path):
        path = self._bundle(tmp_path, _library())
        imported = BitolOdpsProvider().import_contract(path)
        assert imported["fluidVersion"] == "0.7.7"
        assert imported["version"] == "1.2.0"
        assert "version" not in imported["metadata"]
        assert "version" not in imported["extensions"]["odps"]

    def test_a_declared_077_import_validates(self, tmp_path, manager):
        path = self._bundle(tmp_path, _library())
        imported = BitolOdpsProvider().import_contract(path)
        result = _validate(manager, imported)
        assert result.is_valid, _messages(result)

    def test_a_declared_076_keeps_the_bucket(self, tmp_path, manager):
        path = self._older_bundle(tmp_path, "0.7.6")
        imported = BitolOdpsProvider().import_contract(path)
        assert imported["fluidVersion"] == "0.7.6"
        assert "version" not in imported
        assert imported["extensions"]["odps"]["version"] == "1.2.0"
        assert _validate(manager, imported).is_valid

    def test_whole_contract_survives_fluid_to_odps_to_fluid(self, tmp_path):
        provider = BitolOdpsProvider()
        path = self._bundle(tmp_path, _library())
        back = provider.import_contract(path)
        again = provider.render(back, out_dir=tmp_path / "again")
        assert again["product"]["version"] == "1.2.0"

    def test_an_edited_root_version_wins_over_the_bucket(self, tmp_path):
        provider = BitolOdpsProvider()
        imported = provider.import_contract(self._older_bundle(tmp_path, "0.7.6"))
        imported["fluidVersion"] = "0.7.7"
        imported["version"] = "2.0.0"
        bundle = provider.render(imported, out_dir=tmp_path / "edited")
        assert bundle["product"]["version"] == "2.0.0"

    def test_the_bucket_replays_only_when_the_root_has_none(self, tmp_path):
        provider = BitolOdpsProvider()
        imported = provider.import_contract(self._older_bundle(tmp_path, "0.7.6"))
        bundle = provider.render(imported, out_dir=tmp_path / "again")
        assert bundle["product"]["version"] == "1.2.0"


def test_the_contract_is_not_mutated_by_an_export():
    contract = _library()
    before = copy.deepcopy(contract)
    OdcsProvider().render(contract, out=None)
    assert contract == before


def test_yaml_round_trip_of_the_library_contract_validates(manager):
    text = yaml.safe_dump(_library())
    assert _validate(manager, yaml.safe_load(text)).is_valid


class TestNumericSourceVersion:
    """A source version written as a YAML number keeps its text through an import."""

    @pytest.mark.parametrize(
        ("source", "text"),
        [(1.0, "1.0"), (2.5, "2.5"), (1, "1"), ("1.0", "1.0"), ("2.5.1", "2.5.1")],
    )
    def test_odcs_import_then_export_keeps_the_text(self, source, text):
        provider = OdcsProvider()
        doc = provider.render(_library(), out=None)
        doc["version"] = source
        imported = provider.import_contract(doc)
        assert provider.render(imported, out=None)["version"] == text

    @pytest.mark.parametrize(
        ("source", "text"),
        [(1.0, "1.0"), (2.5, "2.5"), (1, "1"), ("1.0", "1.0"), ("2.5.1", "2.5.1")],
    )
    def test_odps_import_then_export_keeps_the_text(self, tmp_path, source, text):
        provider = BitolOdpsProvider()
        BitolOdpsProvider().render(_library(), out_dir=tmp_path / "src")
        path = next((tmp_path / "src").glob("*.odps.yaml"))
        product = yaml.safe_load(path.read_text())
        product["version"] = source
        path.write_text(yaml.safe_dump(product))
        imported = provider.import_contract(path)
        again = provider.render(imported, out_dir=tmp_path / "again")
        assert again["product"]["version"] == text

    def test_rehydrate_writes_the_bucketed_number_as_text(self):
        imported = OdcsProvider().import_contract(
            {**OdcsProvider().render(_library(), out=None), "version": 2.5}
        )
        assert normalize.rehydrate(imported)["version"] == "2.5"


class TestPerPortImportKeepsTheRoot:
    def test_the_root_version_survives_a_per_port_round_trip(self):
        provider = OdcsProvider()
        doc = provider.render(_library(), out=None, expose_id="members")
        assert doc["version"] == "3.0.0"
        imported = provider.import_contract(doc)
        assert imported["version"] == "1.2.0"

    def test_a_port_version_that_is_not_semver_changes_nothing(self):
        provider = OdcsProvider()
        doc = provider.render(_library(), out=None, expose_id="members")
        doc["version"] = "3.0"
        assert provider.import_contract(doc)["version"] == "1.2.0"

    def test_a_076_contract_is_unchanged(self):
        provider = OdcsProvider()
        fluid = _library(fluid_version="0.7.6", version=None)
        fluid["metadata"]["version"] = "1.2.0"
        doc = provider.render(fluid, out=None, expose_id="members")
        imported = provider.import_contract(doc)
        assert "version" not in imported
        assert imported["extensions"]["odcs"]["version"] == "3.0.0"


def _asset(contract: Dict[str, Any]):
    from fluid_build.providers.catalogs.base import BaseCatalogProvider

    # The mapping reads nothing from the instance.
    return BaseCatalogProvider.map_contract_to_asset(None, contract)  # type: ignore[arg-type]


class TestCatalogAndReportFacts:
    def test_the_catalog_entry_states_the_root_version(self):
        assert _asset(_library()).version == "1.2.0"

    def test_the_catalog_entry_defaults_without_one(self):
        assert _asset(_library(version=None)).version == "1.0.0"

    def test_the_report_facts_state_the_root_version(self):
        from fluid_build.cli._apply_cc_report import _contract_facts

        assert _contract_facts(_library())["contract_version"] == "1.2.0"

    def test_the_report_facts_have_none_without_one(self):
        from fluid_build.cli._apply_cc_report import _contract_facts

        assert _contract_facts(_library(version=None))["contract_version"] is None
