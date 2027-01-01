# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where the streams, Spark and Kafka extensions of a 0.8.0 contract go and do not go: what
leaves the process, what a message names, what ``fluid diff`` says, and what the engines do with a
contract that has no such extension."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build import _written_places
from fluid_build._extension_content import (
    expose_without_extensions,
    leave_out_of_actions,
    without_extensions,
)
from fluid_build.api.catalog_publication import CatalogPublicationPayload
from fluid_build.api.changelog import compare_contracts
from fluid_build.cli import main
from fluid_build.forge.core import artifact_fanout
from fluid_build.iac.contract_record import contract_record_yaml
from fluid_build.schema_manager import FluidSchemaManager
from fluid_build.streaming.compiler import (
    lane_config,
    managed_builds,
    managed_lane_enabled,
    validation_errors,
    validation_warnings,
)

pytestmark = pytest.mark.unit

LOG = logging.getLogger(__name__)
PREVIEW = "0.8.0-preview.1"
MARKS = (
    "MARKERtopic",
    "MARKERfrom",
    "MARKERpackage",
    "MARKERsparkconf",
    "MARKERretention",
    "MARKERsubject",
    "protobuf",
)


def old_product() -> Dict[str, Any]:
    """A product of 0.7.7 with a marked text in each part."""
    column = {"name": "trip_id", "type": "string", "required": True, "protobuf": {"field": 1}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "bike.trips",
        "name": "Bike trips",
        "domain": "mobility",
        "metadata": {"layer": "Bronze", "owner": {"team": "bike-data"}},
        "builds": [
            {
                "id": "load",
                "engine": "python",
                "pattern": "embedded-logic",
                "outputs": ["trips"],
                "properties": {
                    "sql": "SELECT 1 AS trip_id",
                    "stream": {
                        "kind": "kafka",
                        "topic": "MARKERtopic",
                        "format": "json",
                        "schema": [{"name": "MARKERfrom", "type": "string"}],
                    },
                    "mapping": {"columns": [{"name": "trip_id", "from": "MARKERfrom"}]},
                    "parameters": {
                        "spark": {
                            "runtime": "local",
                            "sparkConf": {"spark.app.name": "MARKERsparkconf"},
                        }
                    },
                },
            },
            {
                "id": "package",
                "engine": "custom",
                "pattern": "embedded-logic",
                "outputs": ["trips"],
                "properties": {
                    "language": "pyspark",
                    "package": {
                        "uri": "s3://bike-code/MARKERpackage.zip",
                        "sha256": "0" * 64,
                        "entryPoint": "jobs:run",
                    },
                    "parameters": {"spark": {"runtime": "local", "mode": "batch"}},
                },
            },
        ],
        "exposes": [
            {
                "exposeId": "trips",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/trips.csv"},
                },
                "contract": {"schema": [dict(column)]},
            },
            {
                "exposeId": "events",
                "kind": "table",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "trips"},
                    "properties": {
                        "topic": {"partitions": 3, "config": {"segment.ms": "MARKERretention"}},
                        "registry": {
                            "kind": "confluent",
                            "url": "https://registry.example.com",
                            "subject": "MARKERsubject",
                        },
                    },
                },
                "contract": {"schema": [dict(column)]},
            },
        ],
    }


def new_product() -> Dict[str, Any]:
    moved, left = ext.into_extensions(old_product())
    assert left == [], left
    required = [name for name, _path in ext.required_by({**moved, "fluidVersion": PREVIEW})]
    return {**moved, "fluidVersion": PREVIEW, "requiredExtensions": required}


def marks_in(text: str) -> List[str]:
    return [mark for mark in (*MARKS, ext.READ_MARK) if mark in text]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    monkeypatch.setenv("DMM_API_KEY", "example-key-not-real")
    # Reading a subject of a registry asks the registry; nothing here connects.
    monkeypatch.setattr(
        "fluid_build.schema_registry.verify.attach_registry_checks", lambda plan, *a, **k: plan
    )
    return tmp_path / "work"


def write(folder: Path, product: Dict[str, Any]) -> Path:
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(product, sort_keys=False), encoding="utf-8")
    return path


def written(folder: Path) -> str:
    """The text of every file below ``folder``, the contract itself left out."""
    return "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(folder.rglob("*"))
        if path.is_file() and path.name != "contract.fluid.yaml"
    )


# ── what leaves the process ───────────────────────────────────────────────────


def test_each_part_has_its_mark_in_the_written_contract() -> None:
    assert ext.used(new_product()) == {ext.STREAMS, ext.SPARK, ext.KAFKA}
    assert marks_in(yaml.safe_dump(new_product())) == list(MARKS)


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
def test_no_export_holds_a_part(work: Path, capsys: Any, command: str) -> None:
    write(work, new_product())

    assert main(command.split()) == 0

    out = capsys.readouterr()
    assert marks_in(out.out + out.err + written(work)) == []


def test_the_generated_artifacts_hold_no_part(work: Path) -> None:
    given = write(work, new_product())

    for emit in (artifact_fanout._emit_odcs, artifact_fanout._emit_odps_bitol):
        assert emit(given, work / "artifacts", LOG)

    assert marks_in(written(work / "artifacts")) == []


def test_records_and_catalogs_get_none_of_what_the_engines_hold() -> None:
    read = ext.for_engines(new_product())

    record = contract_record_yaml(read, sort_keys=False)
    payload = repr(CatalogPublicationPayload.from_contract(read))
    kept = json.dumps(without_extensions(read)[0])
    shown = json.dumps(expose_without_extensions(read, read["exposes"][1]))
    actions = [{"params": {"build": read["builds"][0], "expose": read["exposes"][1]}}]
    steps = json.dumps(leave_out_of_actions(actions, read, "It"))

    for text in (record, payload, kept, shown, steps):
        assert "trip_id" in text
        assert marks_in(text) == []


def test_the_page_of_a_plan_holds_no_part(work: Path) -> None:
    write(work, new_product())

    assert main("plan contract.fluid.yaml --out plan.json --html plan.html".split()) == 0

    assert marks_in(Path("plan.html").read_text(encoding="utf-8")) == []
    plan = json.loads(Path("plan.json").read_text(encoding="utf-8"))
    assert plan["contract"] == new_product()


@pytest.mark.parametrize("command_center", [True, False], ids=["command center", "catalog"])
def test_publish_sends_the_written_form_or_none_of_the_parts(
    work: Path, command_center: bool
) -> None:
    import asyncio
    from unittest.mock import MagicMock, patch

    from fluid_build.cli import publish
    from fluid_build.providers.catalogs.fluid_cc import FluidCommandCenterProvider

    path = write(work, new_product())
    provider = MagicMock(spec=FluidCommandCenterProvider) if command_center else MagicMock()
    asset = provider.map_contract_to_asset.return_value
    provider.validate_asset.return_value = (True, None)
    config = MagicMock()
    config.get_catalog_config.return_value = {"enabled": True}

    with patch.object(publish, "get_catalog_provider", return_value=provider):
        asyncio.run(
            publish.publish_contract(
                contract_path=path, catalog_name="my-catalog", config=config, dry_run=True
            )
        )

    (sent,) = provider.map_contract_to_asset.call_args.args
    assert yaml.safe_load(asset.contract_yaml) == sent
    if command_center:
        assert sent == new_product()
    else:
        assert marks_in(json.dumps(sent)) == []


# ── a missing entry of requiredExtensions ─────────────────────────────────────


def _missing() -> Dict[str, Any]:
    product = new_product()
    del product["requiredExtensions"]
    return product


@pytest.mark.parametrize(
    "command",
    [
        "validate contract.fluid.yaml",
        "plan contract.fluid.yaml --out plan.json",
        "apply contract.fluid.yaml --yes",
        "test contract.fluid.yaml",
    ],
)
def test_a_missing_entry_is_refused(work: Path, capsys: Any, command: str) -> None:
    write(work, _missing())

    assert main(command.split()) != 0

    said = " ".join("".join(capsys.readouterr()).split())
    assert "requiredExtensions" in said and ext.STREAMS in "".join(said.split())
    assert "is a required property" not in said
    assert not (work / "plan.json").exists() and not (work / "out").exists()


# ── the place a message names ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "message, said",
    [
        (
            "builds[load].properties.stream.topic: x",
            f"builds[load].extensions.{ext.STREAMS}.stream.topic: x",
        ),
        (
            "Spark build load: parameters.spark.runtime x",
            f"Spark build load: extensions.{ext.SPARK}.parameters.runtime x",
        ),
        (
            "/builds/0/properties/mapping: x",
            f"/builds/0/extensions/{ext.STREAMS}/mapping: x",
        ),
        (
            "exposes[events].binding.properties.registry.url: x",
            f"exposes[events].binding.extensions.{ext.KAFKA}.registry.url: x",
        ),
        (
            "/exposes/1/contract/schema/0/protobuf: x",
            f"/exposes/1/contract/schema/0/extensions/{ext.KAFKA}/protobuf: x",
        ),
        ("properties.mapping is read", f"extensions.{ext.STREAMS}.mapping is read"),
        ("parameters.flink.source.groupId", "parameters.flink.source.groupId"),
        ("builds[load].properties.sql: x", "builds[load].properties.sql: x"),
    ],
)
def test_a_finding_names_the_place_of_the_file(message: str, said: str) -> None:
    read = ext.for_engines(new_product())

    assert _written_places.text(message, read) == said
    assert _written_places.text(said, read) == said, "a place is translated once"


def test_validate_names_the_places_of_the_extensions(work: Path) -> None:
    write(work, new_product())

    main("validate contract.fluid.yaml --report report.json".split())

    said = Path("report.json").read_text(encoding="utf-8")
    assert "properties.stream" not in said and "parameters.spark" not in said
    assert "gives it no meaning" not in said, "advice on a part at its old place"


@pytest.mark.parametrize("seed", range(3))
def test_an_unfilled_extension_is_never_passed_over(seed: int) -> None:
    name = (ext.STREAMS, ext.SPARK, ext.KAFKA)[seed]
    product = new_product()
    owner = product["exposes"][1]["binding"] if name == ext.KAFKA else product["builds"][0]
    owner["extensions"][name] = {}

    result = FluidSchemaManager().validate_contract(product, offline_only=True)

    assert not result.is_valid
    assert any(f"extensions/{name}" in error for error in result.errors), result.errors


def test_an_environment_changes_one_setting_of_a_topic(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka.example:9092")
    product = new_product()
    events = product["exposes"][1]
    binding = {key: events["binding"][key] for key in ("platform", "format", "location")}
    binding["extensions"] = {ext.KAFKA: {"topic": {"partitions": 12}}}
    entry = {"exposes": [{"exposeId": "events", "binding": binding}]}
    product["environments"] = {"prod": entry}
    write(work, product)

    assert main("validate contract.fluid.yaml --env prod --report report.json".split()) == 0
    argv = "generate iac contract.fluid.yaml --env prod --provider kafka --out tofu"
    assert main(argv.split()) == 0

    module = json.loads(Path("tofu/main.tf.json").read_text(encoding="utf-8"))
    (topic,) = module["resource"]["kafka_topic"].values()
    assert topic["partitions"] == 12
    assert topic["config"]["segment.ms"] == "MARKERretention", "the other settings stay"


# ── fluid diff ────────────────────────────────────────────────────────────────


def _another_topic(product: Dict[str, Any]) -> None:
    product["builds"][0]["properties"]["stream"]["topic"] = "trips.v2"


def _another_source(product: Dict[str, Any]) -> None:
    stream = product["builds"][0]["properties"]["stream"]
    stream["schema"].append({"name": "bike", "type": "string"})
    product["builds"][0]["properties"]["mapping"]["columns"][0]["from"] = "bike"


def _no_stream(product: Dict[str, Any]) -> None:
    del product["builds"][0]["properties"]["stream"]
    del product["builds"][0]["properties"]["mapping"]


def _changed(edit: Any, moved: bool) -> Any:
    before, after = old_product(), old_product()
    edit(after)
    sides = []
    for contract in (before, after):
        if moved:
            new, left = ext.into_extensions(contract)
            assert left == []
            required = [n for n, _p in ext.required_by({**new, "fluidVersion": PREVIEW})]
            contract = {**new, "fluidVersion": PREVIEW, "requiredExtensions": required}
        sides.append(contract)
    report = compare_contracts(*sides, validate=False)
    return sorted(
        (change.kind, change.severity, change.path)
        for change in (*report.breaking, *report.non_breaking, *report.info)
    )


@pytest.mark.parametrize("edit", [_another_topic, _another_source, _no_stream])
def test_a_change_of_a_stream_has_the_same_grade_and_names_the_extension(edit: Any) -> None:
    old, new = _changed(edit, moved=False), _changed(edit, moved=True)

    assert old and [each[:2] for each in new] == [each[:2] for each in old]
    for (_kind, _severity, before), (_k, _s, after) in zip(old, new, strict=True):
        member = before.split(".", 2)[2]
        assert after == f"builds[0].extensions.{ext.STREAMS}.{member}"


@pytest.mark.parametrize("back", [False, True], ids=["to 0.8", "to 0.7.7"])
def test_a_move_between_the_versions_changes_no_stream(back: bool) -> None:
    sides = (old_product(), new_product())

    report = compare_contracts(*(sides[::-1] if back else sides), validate=False)

    kinds = [change.kind for change in (*report.breaking, *report.non_breaking, *report.info)]
    assert [kind for kind in kinds if kind.startswith("stream")] == []


# ── a contract without an extension ───────────────────────────────────────────


def _free_flink(parameters: Any) -> Dict[str, Any]:
    """A 0.8.0 contract whose ``parameters.flink`` is a setting of somebody else."""
    return {
        "fluidVersion": PREVIEW,
        "kind": "DataProduct",
        "id": "a.b",
        "name": "b",
        "metadata": {"owner": {"team": "t"}},
        "builds": [
            {
                "id": "job",
                "engine": "sql",
                "pattern": "embedded-logic",
                "properties": {"sql": "SELECT 1", "parameters": {"flink": parameters}},
            }
        ],
        "exposes": [],
    }


@pytest.mark.parametrize("parameters", [{"parallelism": 2}, {}, "a text", None], ids=str)
def test_a_flink_setting_of_0_8_does_not_opt_in(parameters: Any) -> None:
    contract = _free_flink(parameters)
    read = ext.for_engines(contract)

    assert managed_lane_enabled(read)
    assert lane_config(read, read["builds"][0]) is None
    assert managed_builds(read) == []
    assert validation_errors(read) == [] and validation_warnings(read) == []


def test_the_same_setting_of_0_7_7_still_opts_in() -> None:
    contract = {**_free_flink({"parallelism": 2}), "fluidVersion": "0.7.7"}
    contract["builds"][0]["engine"] = "flink"

    assert managed_builds(contract)
    (error,) = validation_errors(contract)
    assert "management" in error


def test_the_lane_of_an_earlier_preview_stays_off() -> None:
    assert not managed_lane_enabled({"fluidVersion": "0.8.0-preview.0"})
    assert not managed_lane_enabled({"fluidVersion": "0.9.0"})


def test_a_copy_of_a_product_is_unchanged() -> None:
    product = new_product()
    before = copy.deepcopy(product)

    assert ext.as_written(ext.for_engines(product)) == before == product


@pytest.mark.parametrize("name", [ext.STREAMS, ext.SPARK, ext.KAFKA], ids=str)
def test_plan_refuses_an_empty_extension_too(work: Path, name: str) -> None:
    product = new_product()
    owner = product["exposes"][1]["binding"] if name == ext.KAFKA else product["builds"][0]
    owner["extensions"][name] = {}
    write(work, product)

    assert main("plan contract.fluid.yaml --out plan.json".split()) != 0
    assert not Path("plan.json").exists()
