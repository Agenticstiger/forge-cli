# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a 0.8 contract says in ``extensions`` reaches no export and no catalog.

A marked value stands in each place that takes an extension. Only what carries the contract as
written (the plan, the bundle, the Command Center) may hold it, and whatever leaves it out says
that it did.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, Set

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build import _schema_versions
from fluid_build._extension_content import (
    leave_out_extensions,
    leave_out_of_actions,
    without_extensions,
)
from fluid_build.api.catalog_publication import CatalogPublicationPayload
from fluid_build.cli import main
from fluid_build.forge.core import artifact_fanout
from fluid_build.iac.contract_record import contract_record_yaml
from tests.data_rules_product import MARKS, new_product, write_product

pytestmark = pytest.mark.unit

LOG = logging.getLogger(__name__)
PREVIEW = "0.8.0-preview.1"
SCHEMA = Path(_schema_versions.__file__).parent / "schemas" / f"fluid-schema-{PREVIEW}.json"
NAME = "com.example.costs"


def said(place: str) -> Dict[str, Any]:
    return {NAME: {"note": f"MARKER-{place}"}}


def contract(version: str = PREVIEW) -> Dict[str, Any]:
    """A garden shop's sales, with a marked value wherever 0.8 takes an extension."""
    nested = {"name": "code", "type": "string", "extensions": said("nested")}
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.shop.sales",
        "name": "Garden shop sales",
        "domain": "retail",
        "extensions": said("contract"),
        "metadata": {"layer": "Bronze", "owner": {"team": "garden-shop"}},
        "consumes": [{"productId": "shop.orders", "exposeId": "orders", "extensions": said("in")}],
        "consumers": [{"name": "board", "type": "dashboard", "extensions": said("consumer")}],
        "exposes": [
            {
                "exposeId": "sales",
                "kind": "table",
                "extensions": said("output"),
                "contract": {
                    "schema": [
                        {"name": "sale_id", "type": "string", "extensions": said("column")},
                        {"name": "item", "type": "struct", "fields": [nested]},
                    ]
                },
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {
                        "region": "eu-central-1",
                        "database": "garden_shop",
                        "table": "sales",
                        "bucket": "garden-shop-example",
                        "path": "sales/",
                    },
                    "extensions": said("binding"),
                },
            }
        ],
        "builds": [
            {
                "id": "make",
                "engine": "dbt",
                "outputs": ["sales"],
                "extensions": said("build"),
                "properties": {"model": "sales", "duckdb": {"extensions": ["httpfs"]}},
            }
        ],
        "environments": {
            "dev": {
                "extensions": said("environment"),
                "exposes": [{"exposeId": "sales", "extensions": said("override")}],
            }
        },
    }


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path / "work")
    for name in ("FLUID_PROVIDER", "DMM_API_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DMM_API_KEY", "example-key-not-real")
    known = sorted({*_schema_versions.BUNDLED_VERSIONS, PREVIEW}, key=_schema_versions.order_key)
    monkeypatch.setattr(_schema_versions, "BUNDLED_VERSIONS", known)
    text = yaml.safe_dump(contract(), sort_keys=False)
    Path("contract.fluid.yaml").write_text(text)
    return tmp_path / "work"


def written(folder: Path) -> str:
    return "\n".join(
        path.read_text(errors="replace")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
        and path.name != "contract.fluid.yaml"
        and not {"runtime", "data"} & set(path.relative_to(folder).parts)
    )


class TestWhatIsLeftOut:
    def test_every_place_and_nothing_else(self) -> None:
        given = contract()
        kept, left = without_extensions(given)
        assert "MARKER" not in json.dumps(kept)
        assert given == contract(), "the contract passed in is not changed"
        assert kept["builds"][0]["properties"]["duckdb"] == {"extensions": ["httpfs"]}
        assert {place for place, _names in left} == {
            "the contract",
            "consumes[0]",
            "consumers[0]",
            "exposes[0]",
            "exposes[0].binding",
            "exposes[0].contract.schema[0]",
            "exposes[0].contract.schema[1].fields[0]",
            "builds[0]",
            "environments.dev",
            "environments.dev.exposes[0]",
        }
        assert {names for _place, names in left} == {NAME}

    def test_an_older_contract_is_the_same_object(self) -> None:
        given = contract("0.7.7")
        assert without_extensions(given) == (given, [])
        assert without_extensions(given)[0] is given

    def test_one_line_says_what_was_left_out(self, caplog: pytest.LogCaptureFixture) -> None:
        leave_out_extensions(contract(), "The export")
        lines = [r.getMessage() for r in caplog.records if r.name == "fluid.extensions"]
        assert len(lines) == 1
        assert lines[0].startswith(f"The export left out the content of the extension(s) {NAME} ")
        assert "MARKER" not in lines[0]

    @pytest.mark.skipif(not SCHEMA.exists(), reason="the preview's schema is not bundled yet")
    def test_the_schema_has_no_other_place_for_an_extension(self) -> None:
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))

        def places(node: Any, at: str) -> Iterator[str]:
            if isinstance(node, dict):
                own = (node.get("properties") or {}).get("extensions")
                # ``builds[].properties.duckdb.extensions`` names DuckDB's own: a list.
                if own and own.get("type") != "array":
                    yield at
                for key, value in node.items():
                    yield from places(value, f"{at}/{key}")
            elif isinstance(node, list):
                for item in node:
                    yield from places(item, at)

        found: Set[str] = set(places(schema, "#"))
        assert found == {
            "#",
            "#/$defs/binding",
            "#/$defs/build",
            "#/$defs/column",
            "#/$defs/consumeRef",
            "#/$defs/consumerRef",
            "#/$defs/environmentConfig",
            "#/$defs/environmentConfig/properties/exposes/items",
            "#/$defs/expose",
        }


class TestNothingLeaks:
    @pytest.mark.parametrize(
        "command",
        [
            "generate standard contract.fluid.yaml --format odps --out out",
            "generate standard contract.fluid.yaml --format odps-bitol --out out",
            "generate standard contract.fluid.yaml --format odcs --out out",
            "generate standard contract.fluid.yaml --format odps-v4.1 --out out",
            "generate standard contract.fluid.yaml --format opds --out out",
            "export-opds contract.fluid.yaml --out out",
            "odcs export contract.fluid.yaml --out out",
            "odps-bitol export contract.fluid.yaml --out out",
            "docs --src . --out out",
            "datamesh-manager publish contract.fluid.yaml --dry-run --with-contract",
        ],
    )
    def test_no_export_holds_a_marked_value(self, work: Path, capsys, command: str) -> None:
        assert main(command.split()) == 0
        out = capsys.readouterr()
        assert "MARKER" not in out.out + out.err + written(work)

    def test_the_generated_standards_and_not_what_the_scaffold_plugin_reads(
        self, work: Path
    ) -> None:
        given = work / "contract.fluid.yaml"
        for emit in (artifact_fanout._emit_odcs, artifact_fanout._emit_odps_bitol):
            assert emit(given, work / "artifacts", LOG)
        assert "MARKER" not in written(work / "artifacts")
        assert artifact_fanout._load_contract(given)["extensions"] == said("contract")

    def test_the_bundle_keeps_the_contract_as_written(self, work: Path) -> None:
        assert main(["bundle", "contract.fluid.yaml", "--out", "bundle.yaml"]) == 0
        assert "MARKER-binding" in (work / "bundle.yaml").read_text()

    def test_the_plan_keeps_it_and_the_page_of_the_plan_does_not(self, work: Path) -> None:
        """The page is made for people, who pass it on."""
        written = contract()
        written["builds"][0]["properties"].pop("duckdb")  # an acquisition build has these
        Path("contract.fluid.yaml").write_text(yaml.safe_dump(written, sort_keys=False))

        argv = ["plan", "contract.fluid.yaml", "--out", "plan.json", "--html", "plan.html"]
        assert main(argv) == 0

        assert "MARKER-column" in Path("plan.json").read_text()
        page = Path("plan.html").read_text()
        assert "MARKER" not in page and "garden_shop" in page

    def test_a_setting_of_a_tool_stays_on_the_page(self) -> None:
        actions = [{"params": {"duckdb": {"extensions": ["httpfs"]}, "extensions": said("x")}}]
        kept = leave_out_of_actions(actions, contract(), "The page")
        assert kept == [{"params": {"duckdb": {"extensions": ["httpfs"]}}}]
        assert leave_out_of_actions(actions, contract("0.7.6"), "The page") is actions

    def test_the_record_beside_a_table(self) -> None:
        record = contract_record_yaml(contract(), sort_keys=False)
        assert "MARKER" not in record and "garden_shop" in record
        assert "MARKER-binding" in contract_record_yaml(contract("0.7.7"), sort_keys=False)

    def test_the_entry_a_catalog_backend_gets(self) -> None:
        payload = CatalogPublicationPayload.from_contract(contract())
        assert "MARKER" not in repr(payload)


class TestNothingOfForgesExtensionLeaks:
    """The engines read the data rules at their places of 0.7.7; nothing that tells others
    about the contract may see them there."""

    @pytest.fixture
    def product(self, work: Path) -> Path:
        write_product(work, new_product())
        return work

    @pytest.mark.parametrize(
        "command",
        [
            "generate standard contract.fluid.yaml --format odps --out out",
            "generate standard contract.fluid.yaml --format odps-bitol --out out",
            "generate standard contract.fluid.yaml --format odcs --out out",
            "generate standard contract.fluid.yaml --format odps-v4.1 --out out",
            "generate standard contract.fluid.yaml --format opds --out out",
            "export-opds contract.fluid.yaml --out out",
            "odcs export contract.fluid.yaml --out out",
            "odps-bitol export contract.fluid.yaml --out out",
            "docs --src . --out out",
            "datamesh-manager publish contract.fluid.yaml --dry-run --with-contract",
            "viz-graph contract.fluid.yaml --out out/graph.dot",
        ],
    )
    def test_no_export_holds_a_part(self, product: Path, capsys, command: str) -> None:
        assert main(command.split()) == 0
        out = capsys.readouterr()
        text = out.out + out.err + written(product)
        assert [mark for mark in (*MARKS, ext.READ_MARK) if mark in text] == []

    def test_what_the_engines_hold_is_left_out_of_records_and_catalogs(self) -> None:
        read = ext.for_engines(new_product())

        record = contract_record_yaml(read, sort_keys=False)
        payload = repr(CatalogPublicationPayload.from_contract(read))

        for text in (record, payload):
            assert "sale_id" in text
            assert [mark for mark in (*MARKS, ext.READ_MARK) if mark in text] == []

    def test_the_artifacts_generated_from_the_contract(self, product: Path) -> None:
        given = product / "contract.fluid.yaml"
        for emit in (artifact_fanout._emit_odcs, artifact_fanout._emit_odps_bitol):
            assert emit(given, product / "artifacts", LOG)
        text = written(product / "artifacts")
        assert [mark for mark in (*MARKS, ext.READ_MARK) if mark in text] == []
