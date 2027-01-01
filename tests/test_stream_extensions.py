# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The extensions of streams, Spark and Kafka: their schemas, the entry in
``requiredExtensions``, and what a contract with an old place or a wrong member is told."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build import _forge_extensions as ext
from fluid_build._tool_parts import message, tool_parts
from fluid_build.schema_manager import FluidSchemaManager, schema_validator

pytestmark = pytest.mark.unit

ROOT = Path(ext.__file__).parent
FIXTURES = Path(__file__).parent / "fixtures" / "extensions"
TOPICS = {"streams": ext.STREAMS, "spark": ext.SPARK, "kafka": ext.KAFKA}
PREVIEW = "0.8.0-preview.1"
CASES: List[Tuple[str, Dict[str, Any]]] = [
    (topic, case)
    for topic in TOPICS
    for case in json.loads((FIXTURES / f"{topic}-cases.json").read_text(encoding="utf-8"))["cases"]
]
IDS = [f"{topic}: {case['description']}" for topic, case in CASES]


def schema_of(name: str) -> Path:
    return ROOT / "schemas" / f"fluid-extension-{name}.json"


def errors_of(contract: Dict[str, Any]) -> List[Any]:
    """What the core's extensions schemas say about ``contract``, each schema of one it uses."""
    found: List[Any] = []
    for name in sorted(ext.used(contract) & set(TOPICS.values())):
        schema = json.loads(schema_of(name).read_text(encoding="utf-8"))
        found.extend(schema_validator(schema).iter_errors(contract))
    return found


def pointer(error: Any) -> str:
    return "".join(f"/{step}" for step in error.absolute_path)


@pytest.mark.parametrize("name", TOPICS.values(), ids=list(TOPICS))
def test_a_schema_says_nothing_of_a_prototype(name: str) -> None:
    text = schema_of(name).read_text(encoding="utf-8")

    assert "prototype" not in text and "NEW in" not in text
    schema = json.loads(text)
    assert schema["title"] == f"{name}, edition 1"
    assert schema["$schema"].endswith("2020-12/schema")
    schema_validator(schema).check_schema(schema)


@pytest.mark.parametrize("topic, case", CASES, ids=IDS)
def test_each_case_comes_out_as_its_schema_says(topic: str, case: Dict[str, Any]) -> None:
    errors = errors_of(case["contract"])

    assert (errors == []) is case["valid"], [(pointer(e), e.message) for e in errors]
    for wanted in case.get("errors", []):
        found = [
            e
            for e in errors
            if pointer(e) == wanted["pointer"] and e.validator == wanted["keyword"]
        ]
        assert found, [(pointer(e), e.validator, e.message) for e in errors]
        if "detail" in wanted:
            said = f"{found[0].message} {found[0].schema.get('description', '')}"
            assert wanted["detail"] in said


@pytest.mark.parametrize("topic, case", CASES, ids=IDS)
def test_validate_contract_says_the_same(topic: str, case: Dict[str, Any]) -> None:
    result = FluidSchemaManager().validate_contract(
        copy.deepcopy(case["contract"]), offline_only=True
    )

    assert result.is_valid is case["valid"], result.errors
    said = "\n".join(result.errors)
    assert "'requiredExtensions' is a required property" not in said
    for wanted in case.get("errors", []):
        if wanted.get("detail") == "requiredExtensions":
            assert f"add {TOPICS[topic]} to requiredExtensions" in said
        else:
            assert wanted["pointer"] in said, result.errors


def test_a_missing_entry_is_said_once_at_the_member_that_asks() -> None:
    contract = {
        "fluidVersion": PREVIEW,
        "kind": "DataProduct",
        "id": "bike_trips",
        "name": "Bike trips",
        "metadata": {"owner": {"team": "bike-data"}},
        "exposes": [],
        "builds": [
            {"id": "one", "extensions": {ext.STREAMS: {"changes": "append"}}},
            {
                "id": "two",
                "pattern": "embedded-logic",
                "engine": "flink",
                "properties": {},
                "extensions": {ext.STREAMS: {"stream": {"kind": "kafka"}}},
            },
        ],
    }

    assert ext.required_by(contract) == [
        (ext.STREAMS, ("builds", 1, "extensions", ext.STREAMS, "stream"))
    ]
    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    said = [e for e in result.errors if "requiredExtensions" in e]
    assert said == [f"/builds/1/extensions/{ext.STREAMS}/stream: {ext.why_required(ext.STREAMS)}"]
    with pytest.raises(ext.ExtensionNotRead) as refused:
        ext.for_engines(contract)
    assert refused.value.path == ("builds", 1, "extensions", ext.STREAMS, "stream")
    assert ext.for_findings(contract) is not contract


@pytest.mark.parametrize(
    "value, asks", [("apply", True), ("append", False), (None, False)], ids=str
)
def test_changes_asks_only_when_it_applies(value: Any, asks: bool) -> None:
    contract = {
        "fluidVersion": PREVIEW,
        "builds": [{"id": "a", "extensions": {ext.STREAMS: {"changes": value}}}],
    }

    assert bool(ext.required_by(contract)) is asks
    assert ext.required_by({**contract, "fluidVersion": "0.7.7"}) == []


def test_the_values_of_a_managed_job_are_those_forge_runs() -> None:
    from fluid_build.streaming.compiler import _TARGETS

    rows = ext._entries()[ext.STREAMS]["moves"]
    (values,) = (row["requires"] for row in rows if row["new"] == "flinkManagement")
    schema = json.loads(schema_of(ext.STREAMS).read_text(encoding="utf-8"))
    member = schema["$defs"]["ofBuild"]["properties"]["flinkManagement"]

    assert sorted(values) == sorted(_TARGETS) == sorted(member["enum"])


@pytest.mark.parametrize("name", TOPICS.values(), ids=list(TOPICS))
def test_the_schema_and_the_table_have_the_same_members(name: str) -> None:
    defs = json.loads(schema_of(name).read_text(encoding="utf-8"))["$defs"]
    for row in ext._entries()[name]["moves"]:
        level = {"builds/*": "ofBuild", "exposes/*/binding": "ofBinding", "column": "ofColumn"}
        assert row["new"] in defs[level[row["at"]]]["properties"]


OLD_PLACES = [
    (("builds", 0, "properties", "package"), ext.STREAMS, "package"),
    (("builds", 0, "properties", "stream"), ext.STREAMS, "stream"),
    (("builds", 0, "properties", "mapping"), ext.STREAMS, "mapping"),
    (("builds", 0, "properties", "sink", "changes"), ext.STREAMS, "changes"),
    (
        ("builds", 0, "properties", "parameters", "flink", "management"),
        ext.STREAMS,
        "flinkManagement",
    ),
    (("builds", 0, "properties", "parameters", "spark"), ext.SPARK, "parameters"),
    (("exposes", 0, "binding", "properties", "topic"), ext.KAFKA, "topic"),
    (("exposes", 0, "binding", "properties", "registry"), ext.KAFKA, "registry"),
    (("exposes", 0, "contract", "schema", 0, "protobuf"), ext.KAFKA, "protobuf"),
]


@pytest.mark.parametrize("path, name, member", OLD_PLACES, ids=[m for _p, _n, m in OLD_PLACES])
def test_a_part_at_its_old_place_is_told_its_new_one(path: Any, name: str, member: str) -> None:
    binding = {"platform": "kafka", "format": "kafka_topic", "location": {"topic": "t"}}
    contract: Dict[str, Any] = {
        "fluidVersion": PREVIEW,
        "builds": [{"id": "load", "properties": {}}],
        "exposes": [{"binding": binding, "contract": {"schema": [{"name": "a"}]}}],
    }
    node: Any = contract
    for step in path[:-1]:
        node = node[step] if isinstance(step, int) else node.setdefault(step, {})
    node[path[-1]] = "x"

    ((found, what),) = tool_parts(contract)
    assert found == path
    end = path.index("properties") if "properties" in path else len(path) - 1
    owner = path[:end]
    new = ext.pointer((*owner, "extensions", name, member))
    said = message(contract, found, what)
    assert said.startswith(f"{ext.pointer(path)}: ")
    assert f"stands in the extension {name}, at {new}." in said


def test_a_topic_of_another_binding_is_no_part_of_forge() -> None:
    binding = {"platform": "gcp", "format": "pubsub_topic", "properties": {"topic": "t"}}
    old = {"fluidVersion": "0.7.7", "exposes": [{"binding": binding}]}

    assert ext.into_extensions(old) == (old, [])


def test_a_topic_that_nothing_reads_is_told() -> None:
    binding = {"platform": "local", "extensions": {ext.KAFKA: {"topic": {"partitions": 3}}}}
    contract = {"fluidVersion": PREVIEW, "exposes": [{"binding": binding}]}

    ((path, said),) = ext.unread(contract)

    assert path == ("exposes", 0, "binding", "extensions", ext.KAFKA, "topic")
    assert "nothing reads the topic" in said
