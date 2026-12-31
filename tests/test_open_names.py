# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A platform, a format or an engine a 0.8 contract names and Forge does not know is nobody's.

No command that acts falls back to a cloud, a runner or a file format for it, and the refusal
names the place, the names known there and the likely one. What only reads the contract goes on.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build import _open_names, _schema_versions
from fluid_build._contract_loader import CLIError, load_contract_with_overlay
from fluid_build.cli import main

pytestmark = pytest.mark.unit

PREVIEW = "0.8.0-preview.1"
REPO = Path(__file__).resolve().parents[1]
LOG = logging.getLogger(__name__)
#: Commands below the loader need the schema of the preview; the others only its number.
NOT_BUNDLED = PREVIEW not in _schema_versions.BUNDLED_VERSIONS


def contract(version: str = PREVIEW, **binding: Any) -> Dict[str, Any]:
    """A garden shop's sales, built by inline SQL."""
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.shop.sales",
        "name": "Garden shop sales",
        "metadata": {"owner": {"team": "garden-shop"}},
        "exposes": [
            {
                "exposeId": "sales",
                "kind": "table",
                "contract": {"schema": [{"name": "sale_id", "type": "string"}]},
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/sales.csv"},
                    **binding,
                },
            }
        ],
        "builds": [
            {
                "id": "make",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 'a' AS sale_id"},
                "outputs": ["sales"],
            }
        ],
    }


def only(found: list) -> _open_names.UnknownName:
    assert len(found) == 1, [str(item) for item in found]
    return found[0]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty project with HOME outside it, and a Forge that knows the preview's number."""
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    known = sorted({*_schema_versions.BUNDLED_VERSIONS, PREVIEW}, key=_schema_versions.order_key)
    monkeypatch.setattr(_schema_versions, "BUNDLED_VERSIONS", known)
    return tmp_path / "work"


def write(document: Dict[str, Any]) -> str:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(document, sort_keys=False))
    return "contract.fluid.yaml"


class TestWhichNamesAreUnknown:
    @pytest.mark.parametrize(
        ("binding", "place", "likely"),
        [
            ({"platform": "acme"}, "exposes[0].binding.platform", None),
            ({"platform": "GCP"}, "exposes[0].binding.platform", "gcp"),
            ({"platform": "snowflak"}, "exposes[0].binding.platform", "snowflake"),
            ({"platform": " aws"}, "exposes[0].binding.platform", "aws"),
            ({"format": "CSV"}, "exposes[0].binding.format", "csv"),
            ({"format": "bigquery-table"}, "exposes[0].binding.format", "bigquery_table"),
            ({"format": "kafka"}, "exposes[0].binding.format", "kafka_topic"),
            ({"format": "iceberg_table"}, "exposes[0].binding.format", "iceberg"),
        ],
    )
    def test_a_binding(self, binding: Dict[str, str], place: str, likely: str) -> None:
        found = only(_open_names.unknown_names(contract(**binding)))
        assert (found.place, found.likely) == (place, likely)
        assert found.pointer == "/exposes/0/binding/" + place.rsplit(".", 1)[1]
        assert ", ".join(sorted(found.known)) in str(found)

    @pytest.mark.parametrize(
        ("build", "place", "likely"),
        [
            ({"engine": "acme-engine"}, "builds[0].engine", None),
            ({"engine": "DBT"}, "builds[0].engine", "dbt"),
            ({"engine": "dbt-acme"}, "builds[0].engine", None),
            (
                {"execution": {"runtime": {"platform": "Databricks"}}},
                "builds[0].execution.runtime.platform",
                "databricks",
            ),
            (
                {"execution": {"orchestration": {"engine": "Airflow"}}},
                "builds[0].execution.orchestration.engine",
                "airflow",
            ),
            ({"properties": {"language": "SQL"}}, "builds[0].properties.language", "sql"),
            (
                {"properties": {"sink": {"format": "Parquet"}}},
                "builds[0].properties.sink.format",
                "parquet",
            ),
            (
                {"properties": {"catalog": {"register": ["datahub", "Glue"]}}},
                "builds[0].properties.catalog.register[1]",
                "glue",
            ),
        ],
    )
    def test_a_build(self, build: Dict[str, Any], place: str, likely: str) -> None:
        document = contract()
        document["builds"][0].update(build)
        found = only(_open_names.unknown_names(document))
        assert found.place == place
        assert likely is None or found.likely == likely

    @pytest.mark.parametrize("version", ["0.7.6", "0.7.7", None])
    def test_an_older_contract_is_never_asked(self, version: str) -> None:
        document = contract(version, platform="acme")
        document["builds"][0]["engine"] = "acme-engine"
        assert _open_names.unknown_names(document) == []

    def test_a_place_that_names_nothing_keeps_its_default(self) -> None:
        document = contract()
        del document["exposes"][0]["binding"]["platform"]
        del document["exposes"][0]["binding"]["format"]
        del document["builds"][0]["engine"]
        assert _open_names.unknown_names(document) == []

    def test_a_templated_name_is_judged_as_it_is_filled_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        document = contract(platform="{{ env.SHOP_PLATFORM }}")
        monkeypatch.delenv("SHOP_PLATFORM", raising=False)
        assert _open_names.unknown_names(document) == []
        monkeypatch.setenv("SHOP_PLATFORM", "acme")
        assert only(_open_names.unknown_names(document)).name == "acme"

    def test_a_value_of_the_environment_is_never_in_the_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The writer of a contract picks the variable; whoever runs the command owns it."""
        monkeypatch.setenv("SHOP_ADDRESS", "made-up-value-77421")
        said = "{{ env.SHOP_ADDRESS }}"
        document = contract(platform=said, format=said)
        document["builds"][0]["engine"] = said
        document["builds"][0]["properties"] = {"language": f"x-{said}", "sink": {"format": said}}
        document["orchestration"] = {"engine": said}
        found = _open_names.unknown_names(document)
        assert len(found) == 6
        for text in [*map(str, found), _open_names.why_not_act(document)]:
            assert "made-up-value" not in text and "{{ env.SHOP_ADDRESS }}" in text, text
        assert str(found[0]).startswith(
            "exposes[0].binding.platform says '{{ env.SHOP_ADDRESS }}', whose value is a name this "
            "data-product-forge does not know. It knows "
        )

    def test_a_templated_name_still_gets_the_likely_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SHOP_PLATFORM", "GCP")
        document = contract(platform="{{ env.SHOP_PLATFORM }}")
        said = str(only(_open_names.unknown_names(document)))
        assert "'{{ env.SHOP_PLATFORM }}'" in said and "(did you mean 'gcp'?)" in said
        assert "'GCP'" not in said

    def test_every_name_the_0_7_7_schema_lists_is_known(self) -> None:
        schema = json.loads(
            (REPO / "fluid_build/schemas/fluid-schema-0.7.7.json").read_text(encoding="utf-8")
        )
        defs = schema["$defs"]
        listed = {
            "platform": defs["binding"]["properties"]["platform"],
            "format": defs["binding"]["properties"]["format"],
            "engine": defs["build"]["properties"]["engine"],
            "runtime": defs["runtime"]["properties"]["platform"],
        }
        known = {
            "platform": _open_names.PLATFORMS,
            "format": _open_names.FORMATS,
            "engine": _open_names.ENGINES,
            "runtime": _open_names.RUNTIME_PLATFORMS,
        }
        for kind, definition in listed.items():
            choices = [definition, *definition.get("anyOf", [])]
            names = {name for choice in choices for name in choice.get("enum", [])}
            assert names and not names - known[kind], kind

    def test_the_examples_of_the_repository_name_nothing_unknown_as_0_8(self) -> None:
        read = 0
        for path in sorted((REPO / "examples").rglob("*.fluid.y*ml")):
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not str(document.get("fluidVersion", "")).startswith("0.7"):
                continue
            read += 1
            found = _open_names.unknown_names({**document, "fluidVersion": PREVIEW})
            assert not found, f"{path}: {found[0]}"
        assert read > 20


class TestWhatWouldRunOrBeWrittenByGuess:
    @pytest.mark.parametrize(
        ("build", "stops"),
        [
            ({"pattern": "acquisition", "engine": "python"}, True),
            ({"pattern": "embedded-logic", "engine": "python", "properties": {}}, True),
            ({"pattern": "hybrid-reference", "engine": "python", "properties": {}}, True),
            ({"pattern": "acquisition", "engine": "duckdb", "properties": {}}, False),
            ({"pattern": "acquisition", "engine": "sql", "properties": {}}, False),
            ({"pattern": "acquisition", "engine": "python", "properties": {"model": "x"}}, False),
        ],
    )
    def test_a_script_the_contract_never_names(self, build: Dict[str, Any], stops: bool) -> None:
        document = contract()
        document["builds"][0] = {"id": "load", "outputs": ["sales"], **build}
        assert bool(_open_names.builds_that_run_nothing(document)) is stops
        assert _open_names.why_not_act(document) is None  # it is valid: nothing stops
        older = {**document, "fluidVersion": "0.7.7"}
        assert not _open_names.builds_that_run_nothing(older)

    @pytest.mark.parametrize(
        ("pattern", "written", "stops"),
        [
            ("embedded-logic", "parquet", False),
            ("embedded-logic", "json", True),
            ("embedded-logic", "orc", True),
            ("acquisition", "json", False),
            ("acquisition", "orc", True),
        ],
    )
    def test_a_format_the_writer_does_not_write(
        self, pattern: str, written: str, stops: bool
    ) -> None:
        document = contract(format=written)
        document["builds"][0].update(pattern=pattern, engine="duckdb")
        said = _open_names.why_not_act(document)
        assert (said is not None and "does not write" in said) is stops
        older = {**document, "fluidVersion": "0.7.7"}
        assert _open_names.why_not_act(older) is None

    @pytest.mark.parametrize("written", ["csv", "parquet"])
    def test_a_dead_letter_format_that_is_not_written(self, written: str) -> None:
        document = contract()
        document["builds"][0]["properties"]["delivery"] = {"dlq": {"sink": {"format": written}}}
        found = only(_open_names.unknown_names(document))
        assert found.place == "builds[0].properties.delivery.dlq.sink.format"

    def test_the_script_is_not_run(self, work: Path) -> None:
        document = contract()
        document["builds"][0] = {
            "id": "load",
            "pattern": "acquisition",
            "engine": "polars",
            "outputs": ["sales"],
        }
        write(document)
        Path("ingest.py").write_text("open('RAN', 'w').write('1')\n")
        for engine in ("polars", "python"):
            document["builds"][0]["engine"] = engine
            write(document)
            command = ["apply", "contract.fluid.yaml", "--yes", "--mode", "amend-and-build"]
            assert main(command) != 0
            assert not (work / "RAN").exists()


class TestWhatStopsAndWhatGoesOn:
    def test_the_loader_refuses_for_a_command_that_acts(self, work: Path) -> None:
        path = write(contract(platform="acme"))
        with pytest.raises(CLIError) as refused:
            load_contract_with_overlay(path, None, LOG)
        assert refused.value.event == "contract_name_unknown"
        said = str(refused.value)
        assert "exposes[0].binding.platform says 'acme'" in said
        assert "Nothing was built." in said

    def test_what_only_reads_the_contract_goes_on(self, work: Path) -> None:
        path = write(contract(platform="acme"))
        for reading in ({"acts": False}, {"names": False}):
            loaded = load_contract_with_overlay(path, None, LOG, **reading)
            assert loaded["exposes"][0]["binding"]["platform"] == "acme"

    def test_a_format_is_not_rewritten_before_it_is_judged(self, work: Path) -> None:
        kept = load_contract_with_overlay(write(contract(format="kafka")), None, LOG, acts=False)
        assert kept["exposes"][0]["binding"]["format"] == "kafka"
        old = load_contract_with_overlay(write(contract("0.7.7", format="kafka")), None, LOG)
        assert old["exposes"][0]["binding"]["format"] == "kafka_topic"

    @pytest.mark.parametrize(
        "command",
        [
            ["plan", "contract.fluid.yaml", "--out", "plan.json"],
            ["apply", "contract.fluid.yaml", "--yes"],
            ["generate", "iac", "contract.fluid.yaml", "--provider", "gcp", "--out", "iac"],
            ["policy", "compile", "contract.fluid.yaml", "--out", "bindings.json"],
            ["generate", "ci", "contract.fluid.yaml", "--out", "ci.yml"],
        ],
    )
    @pytest.mark.parametrize("platform", ["acme", "snowflak"])
    def test_a_command_that_acts_names_the_platform_and_writes_nothing(
        self, work: Path, capsys, caplog, command: list, platform: str
    ) -> None:
        write(contract(platform=platform))
        assert main(command) != 0
        out = capsys.readouterr()
        assert "contract_name_unknown" in (out.out + out.err + caplog.text).lower()
        left = {p.name for p in work.iterdir()} - {".fluid", "runtime"}
        assert left == {"contract.fluid.yaml"}

    def test_an_unknown_engine_runs_nothing(self, work: Path) -> None:
        document = contract()
        document["builds"][0]["engine"] = "acme-engine"
        write(document)
        assert main(["apply", "contract.fluid.yaml", "--yes"]) != 0
        assert not (work / "out").exists()

    def test_an_export_goes_on(self, work: Path) -> None:
        write(contract(platform="acme"))
        command = ["generate", "standard", "contract.fluid.yaml", "--format", "odcs"]
        assert main([*command, "--out", "odcs"]) == 0

    @pytest.mark.skipif(NOT_BUNDLED, reason="the preview's schema is not bundled yet")
    def test_validate_names_it_and_spec_only_goes_on(self, work: Path, capsys) -> None:
        write(contract(platform="acme"))
        assert main(["validate", "contract.fluid.yaml", "--offline", "--spec-only"]) == 0
        capsys.readouterr()
        assert main(["validate", "contract.fluid.yaml", "--offline", "--format", "json"]) != 0
        issues = json.loads(capsys.readouterr().out)["issues"]
        named = [i for i in issues if i["code"] == "ERR_CONTRACT_NAME_UNKNOWN"]
        assert [i["pointer"] for i in named] == ["/exposes/0/binding/platform"]

    @pytest.mark.skipif(NOT_BUNDLED, reason="the preview's schema is not bundled yet")
    def test_no_rule_about_the_location_of_an_unknown_platform_speaks(self) -> None:
        from fluid_build.iac.iceberg_validation import validate_iceberg_bindings

        location = {"catalog": "main", "namespace": "shop", "table": "sales"}
        document = contract(platform="palantir-foundry", format="iceberg")
        document["exposes"][0]["binding"]["location"] = location
        assert validate_iceberg_bindings(document) == ([], [])
        older = copy.deepcopy(document)
        older["fluidVersion"] = "0.7.7"
        assert "is not a catalog kind" in validate_iceberg_bindings(older)[0][0]
