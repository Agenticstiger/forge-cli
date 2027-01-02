# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The extensions of operations and Snowflake: their schemas, what a contract with an old place
or a wrong member is told, the orchestrator an Airflow setting needs, and the containers that a
0.8.0 contract writes where 0.7.7 has them."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build import _forge_extensions as ext
from fluid_build._tool_parts import message, tool_parts
from fluid_build.iac.packaging import (
    PREVIEW_CONTAINER_KINDS,
    PackagingError,
    resolve_packaging,
    shared_only_refusal,
    validate_packaging_block,
)
from fluid_build.schema_manager import FluidSchemaManager, schema_validator

pytestmark = pytest.mark.unit

ROOT = Path(ext.__file__).parent
FIXTURES = Path(__file__).parent / "fixtures" / "extensions"
TOPICS = {"operations": ext.OPERATIONS, "snowflake": ext.SNOWFLAKE}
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
            assert wanted["detail"] in found[0].message


@pytest.mark.parametrize("topic, case", CASES, ids=IDS)
def test_validate_contract_says_the_same(topic: str, case: Dict[str, Any]) -> None:
    result = FluidSchemaManager().validate_contract(
        copy.deepcopy(case["contract"]), offline_only=True
    )

    assert result.is_valid is case["valid"], result.errors
    said = "\n".join(result.errors)
    for wanted in case.get("errors", []):
        assert wanted["pointer"] in said, result.errors


@pytest.mark.parametrize("name", TOPICS.values(), ids=list(TOPICS))
def test_the_schema_and_the_table_have_the_same_members(name: str) -> None:
    defs = json.loads(schema_of(name).read_text(encoding="utf-8"))["$defs"]
    level = {"contract": "ofContract", "builds/*": "ofBuild", "exposes/*": "ofOutput"}
    table: Dict[str, set] = {}
    for row in ext._entries()[name]["moves"]:
        table.setdefault(level[row["at"]], set()).add(row["new"])
    for where, rows in table.items():
        declared = set()
        for member, shape in defs[where]["properties"].items():
            nested = member == "airflow"
            if nested:  # one that the schema refuses whatever it says is no part
                declared |= {
                    f"{member}/{n}" for n, s in shape["properties"].items() if "not" not in s
                }
            else:
                declared.add(member)
        assert declared == rows


# ── the old places ────────────────────────────────────────────────────────────


OLD_PLACES = [
    (("alerts",), (), ext.OPERATIONS, ("alerts",)),
    (
        ("orchestration", "airflow", "poolPerOutputTable"),
        (),
        ext.OPERATIONS,
        ("airflow", "poolPerOutputTable"),
    ),
    (
        ("builds", 0, "execution", "orchestration", "airflow", "taskRunner"),
        ("builds", 0),
        ext.OPERATIONS,
        ("airflow", "taskRunner"),
    ),
    (
        ("builds", 0, "execution", "orchestration", "airflow", "poolPerOutputTable"),
        ("builds", 0),
        ext.OPERATIONS,
        ("airflow", "poolPerOutputTable"),
    ),
    (
        ("exposes", 0, "iceberg", "maintenance"),
        ("exposes", 0),
        ext.OPERATIONS,
        ("icebergMaintenance",),
    ),
    (
        ("builds", 0, "execution", "runtime", "resources", "computeClass"),
        ("builds", 0),
        ext.SNOWFLAKE,
        ("computeClass",),
    ),
]


@pytest.mark.parametrize(
    "path, owner, name, member", OLD_PLACES, ids=[ext.pointer(p) for p, *_ in OLD_PLACES]
)
def test_a_part_at_its_old_place_is_told_its_new_one(
    path: Any, owner: Any, name: str, member: Any
) -> None:
    contract: Dict[str, Any] = {"fluidVersion": PREVIEW, "builds": [{}], "exposes": [{}]}
    node: Any = contract
    for step in path[:-1]:
        node = node[step] if isinstance(step, int) else node.setdefault(step, {})
    node[path[-1]] = {"kind": "bash"}

    ((found, what),) = tool_parts(contract)
    assert found == path
    said = message(contract, found, what)
    assert said.startswith(f"{ext.pointer(path)}: ")
    new = ext.pointer((*owner, "extensions", name, *member))
    assert f"stands in the extension {name}, at {new}." in said


@pytest.mark.parametrize("version", [PREVIEW, "0.7.7"])
def test_the_containers_are_no_tool_part(version: str) -> None:
    containers = {kind: "shared" for kind in PREVIEW_CONTAINER_KINDS}
    binding = {"platform": "aws", "packaging": {"containers": dict(containers)}}
    contract = {
        "fluidVersion": version,
        "packaging": {"pool": "p", "containers": containers},
        "exposes": [{"binding": binding}],
    }

    assert tool_parts(contract) == []
    assert ext.into_extensions(contract) == (contract, [])


# ── an Airflow setting needs its orchestrator ─────────────────────────────────


#: An Airflow setting that each object may have.
_SETTING = {"contract": {"poolPerOutputTable": True}, "build": {"taskRunner": {"kind": "bash"}}}


def _with_setting(at: str, orchestration: Any) -> Dict[str, Any]:
    content = {ext.OPERATIONS: {"airflow": dict(_SETTING[at])}}
    if at == "contract":
        contract: Dict[str, Any] = {"fluidVersion": PREVIEW, "extensions": content}
        if orchestration is not None:
            contract["orchestration"] = orchestration
        return contract
    build: Dict[str, Any] = {"id": "a", "extensions": content}
    if orchestration is not None:
        build["execution"] = {"orchestration": orchestration}
    return {"fluidVersion": PREVIEW, "builds": [build]}


@pytest.mark.parametrize("at", ["contract", "build"])
@pytest.mark.parametrize("orchestration", [None, {}, {"mode": "generated"}], ids=str)
def test_an_airflow_setting_without_an_engine_is_refused(at: str, orchestration: Any) -> None:
    contract = _with_setting(at, orchestration)

    with pytest.raises(ext.ExtensionNotRead) as refused:
        ext.for_engines(contract)

    owner = () if at == "contract" else ("builds", 0)
    (member,) = _SETTING[at]
    assert refused.value.path == (*owner, "extensions", ext.OPERATIONS, "airflow", member)
    place = "orchestration" if at == "contract" else "execution.orchestration"
    assert f"this needs {place}.engine" in refused.value.why


@pytest.mark.parametrize("at", ["contract", "build"])
def test_an_engine_makes_no_schedule_of_its_own(at: str) -> None:
    contract = _with_setting(at, {"engine": "airflow"})

    read = ext.for_engines(contract)

    node = read if at == "contract" else read["builds"][0]["execution"]
    assert node["orchestration"] == {
        "engine": "airflow",
        "airflow": _SETTING[at],
    }
    assert ext.as_written(read) == contract


def test_a_contract_without_the_parts_gets_no_parent() -> None:
    contract = {
        "fluidVersion": PREVIEW,
        "extensions": {ext.OPERATIONS: {"alerts": {"routes": []}}},
        "builds": [{"id": "a"}],
        "exposes": [{"exposeId": "x"}],
    }

    read = ext.for_engines(contract)

    assert "orchestration" not in read and "execution" not in read["builds"][0]
    assert "iceberg" not in read["exposes"][0]


def test_the_parents_that_a_part_needs_are_made_and_taken_away_again() -> None:
    contract = {
        "fluidVersion": PREVIEW,
        "builds": [{"id": "a", "extensions": {ext.SNOWFLAKE: {"computeClass": "small"}}}],
        "exposes": [{"extensions": {ext.OPERATIONS: {"icebergMaintenance": {"backend": "glue"}}}}],
    }

    read = ext.for_engines(contract)

    assert read["builds"][0]["execution"] == {"runtime": {"resources": {"computeClass": "small"}}}
    assert read["exposes"][0]["iceberg"] == {"maintenance": {"backend": "glue"}}
    assert ext.as_written(read) == contract


@pytest.mark.parametrize(
    "content, said",
    [
        ({"airflow": []}, "airflow: this is an object, with poolPerOutputTable."),
        ({"airflow": {"dagId": "x"}}, "airflow/dagId: this extension has no such member here."),
        ({"taskRunner": {}}, "taskRunner: this extension has no such member here."),
    ],
    ids=["a list", "another member", "one level up"],
)
def test_what_has_no_place_in_operations_is_refused(content: Any, said: str) -> None:
    contract = {
        "fluidVersion": PREVIEW,
        "orchestration": {"engine": "airflow"},
        "extensions": {ext.OPERATIONS: content},
    }

    with pytest.raises(ext.ExtensionNotRead) as refused:
        ext.for_engines(contract)

    assert f"/extensions/{ext.OPERATIONS}/{said}" in str(refused.value)


# ── the upkeep of a table ─────────────────────────────────────────────────────


def _maintained() -> Dict[str, Any]:
    content = {ext.OPERATIONS: {"icebergMaintenance": {"backend": "glue"}}}
    return {"fluidVersion": PREVIEW, "exposes": [{"extensions": content}]}


def test_the_upkeep_needs_no_entry_in_required_extensions() -> None:
    """Whether it does is the ``requires`` of one row of the table."""
    assert ext.required_by(_maintained()) == []
    assert ext.for_engines(_maintained()) is not None


def test_one_word_of_the_table_asks_for_the_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    document = copy.deepcopy(ext._document())
    rows = document["extensions"][ext.OPERATIONS]["moves"]
    (row,) = (r for r in rows if r["new"] == "icebergMaintenance")
    row["requires"] = True
    monkeypatch.setattr(ext, "_document", lambda: document)
    place = ("exposes", 0, "extensions", ext.OPERATIONS, "icebergMaintenance")

    assert ext.required_by(_maintained()) == [(ext.OPERATIONS, place)]
    with pytest.raises(ext.ExtensionNotRead) as refused:
        ext.for_engines(_maintained())
    assert refused.value.path == place
    records = {record.name: record for record in ext.forge_extensions()}
    assert records[ext.OPERATIONS].required == "when it says so"


# ── the containers ────────────────────────────────────────────────────────────


def _packaged(version: str, containers: Dict[str, str], *, binding: bool) -> Dict[str, Any]:
    block = {"mode": "shared", "pool": "lake", "containers": containers}
    expose: Dict[str, Any] = {"exposeId": "trips", "binding": {"platform": "aws"}}
    contract: Dict[str, Any] = {"fluidVersion": version, "exposes": [expose]}
    if binding:
        expose["binding"]["packaging"] = block
    else:
        contract["packaging"] = block
    return contract


@pytest.mark.parametrize("binding", [False, True], ids=["contract", "binding"])
@pytest.mark.parametrize("version", [PREVIEW, "0.7.7"])
def test_mwaa_of_its_own_is_refused_in_both_versions(version: str, binding: bool) -> None:
    contract = _packaged(version, {"mwaaEnvironment": "isolated"}, binding=binding)

    errors, _warnings = validate_packaging_block(contract)

    assert errors and "packaging (shared-only-container)" in errors[0]
    refused = shared_only_refusal(contract)
    assert (refused is not None) is (version == PREVIEW)


@pytest.mark.parametrize("binding", [False, True], ids=["contract", "binding"])
def test_an_unknown_container_of_0_8_is_a_warning_with_the_nearest_name(binding: bool) -> None:
    contract = _packaged(PREVIEW, {"kmskey": "shared", "sqs_queue": "isolated"}, binding=binding)

    errors, warnings = validate_packaging_block(contract)

    where = "exposes[0].binding.packaging" if binding else "packaging"
    assert errors == []
    assert warnings == [
        f"{where}.containers.kmskey: forge knows no container of this kind, so it does "
        "nothing with it. Did you mean kmsKey?",
        f"{where}.containers.sqs_queue: forge knows no container of this kind, so it does "
        "nothing with it.",
    ]
    assert resolve_packaging(contract).exposures


def test_an_unknown_container_before_0_8_is_refused_as_it_was() -> None:
    contract = _packaged("0.7.7", {"kmskey": "shared"}, binding=False)

    errors, warnings = validate_packaging_block(contract)

    assert errors and "packaging (invalid-container-kind)" in errors[0] and warnings == []
    with pytest.raises(PackagingError):
        resolve_packaging(contract)


# ── a task runner of the contract ─────────────────────────────────────────────

_OF_A_BUILD = (
    "a task runner is not read at the contract: it is a field of a build, "
    f"builds[].extensions.{ext.OPERATIONS}.airflow.taskRunner"
)


def _runner_of_the_contract(at: str) -> Dict[str, Any]:
    runner = {"kind": "bash"}
    contract: Dict[str, Any] = {
        "fluidVersion": PREVIEW,
        "kind": "DataProduct",
        "id": "bike_trips",
        "name": "Bike trips",
        "metadata": {"owner": {"team": "bike-data"}},
        "exposes": [],
        "orchestration": {"engine": "airflow"},
    }
    if at == "old place":
        contract["orchestration"]["airflow"] = {"taskRunner": runner}
    else:
        contract["extensions"] = {ext.OPERATIONS: {"airflow": {"taskRunner": runner}}}
    return contract


def test_a_task_runner_of_the_contract_is_told_its_place_at_the_old_one() -> None:
    contract = _runner_of_the_contract("old place")

    ((path, what),) = tool_parts(contract)

    said = message(contract, path, what)
    assert said == f"/orchestration/airflow/taskRunner: {_OF_A_BUILD}."
    assert ext.into_extensions({**contract, "fluidVersion": "0.7.7"}) == (
        {**contract, "fluidVersion": "0.7.7"},
        [],
    )


def test_a_task_runner_in_the_extension_of_the_contract_is_told_the_same() -> None:
    contract = _runner_of_the_contract("extension")
    at = f"/extensions/{ext.OPERATIONS}/airflow/taskRunner"

    result = FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)

    assert not result.is_valid
    (said,) = [error for error in result.errors if "taskRunner" in error]
    assert said.startswith(at) and _OF_A_BUILD in said, result.errors
    with pytest.raises(ext.ExtensionNotRead) as refused:
        ext.for_engines(contract)
    assert str(refused.value) == f"{at}: {_OF_A_BUILD}"


# ── what a move leaves behind ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "old, left",
    [
        (
            {"builds": [{"execution": {"runtime": {"resources": {"computeClass": "s"}}}}]},
            {"builds": [{}]},
        ),
        (
            {"builds": [{"execution": {"runtime": {"platform": "snowflake", "resources": {}}}}]},
            {"builds": [{"execution": {"runtime": {"platform": "snowflake", "resources": {}}}}]},
        ),
        ({"exposes": [{"iceberg": {"maintenance": {"backend": "glue"}}}]}, {"exposes": [{}]}),
        (
            {"orchestration": {"engine": "a", "airflow": {"poolPerOutputTable": True}}},
            {"orchestration": {"engine": "a"}},
        ),
        ({"builds": [{"properties": {"sink": {"changes": "apply"}}}]}, {"builds": [{}]}),
        (
            {"builds": [{"properties": {"parameters": {"flink": {"management": "session"}}}}]},
            {"builds": [{}]},
        ),
    ],
    ids=["resources", "an object that was empty", "iceberg", "airflow", "sink", "flink"],
)
def test_a_move_leaves_no_object_that_it_alone_emptied(old: Any, left: Any) -> None:
    old = {"fluidVersion": "0.7.7", **old}

    new, stayed = ext.into_extensions(old)

    assert stayed == []
    held = json.loads(json.dumps(new))
    for node in (held, *held.get("builds", []), *held.get("exposes", [])):
        node.pop("extensions", None)
    assert held == {"fluidVersion": "0.7.7", **left}
    back = {**new, "fluidVersion": PREVIEW}
    required = [name for name, _place in ext.required_by(back)]
    if required:
        back["requiredExtensions"] = required
    assert ext.as_written(ext.for_engines(back)) == back
