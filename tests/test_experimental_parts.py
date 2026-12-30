# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` notes, in one line, the experimental parts of the schema version a
contract uses."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.experimental_parts import experimental_note, listed
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_SCHEMAS = _ROOT / "fluid_build" / "schemas"
_OLDER = [v for v in FluidSchemaManager.BUNDLED_VERSIONS if v.startswith("0.7.") and v < "0.7.7"]


def _at(schema: Any, pointer: str) -> Any:
    node = schema
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        node = node[int(token)] if isinstance(node, list) else node[token]
    return node


def _enum(node: Any) -> List[str]:
    found = list(node.get("enum", ()))
    for word in ("anyOf", "oneOf"):
        for branch in node.get(word, ()):
            found += _enum(branch)
    return found


def _pointers() -> Iterator[Tuple[str, str, str]]:
    for version, listing in listed().items():
        for part in listing["parts"]:
            for pointer in (*part.get("members", ()), *part.get("values", {})):
                yield version, part["name"], pointer


@pytest.mark.parametrize("version, part, pointer", list(_pointers()))
def test_every_pointer_leads_into_the_bundled_schema(version: str, part: str, pointer: str) -> None:
    schema = json.loads((_SCHEMAS / f"fluid-schema-{version}.json").read_text(encoding="utf-8"))
    node = _at(schema, pointer)
    values = next(p for p in listed()[version]["parts"] if p["name"] == part).get("values", {})
    assert isinstance(node, dict)
    assert set(values.get(pointer, ())) <= set(_enum(node))


def _expose(**more: Any) -> Dict[str, Any]:
    return {"exposes": [{"exposeId": "loans", "kind": "table", **more}]}


def _column(**more: Any) -> Dict[str, Any]:
    return _expose(contract={"schema": [{"name": "id", "type": "string", **more}]})


def _rule(**more: Any) -> Dict[str, Any]:
    return _expose(contract={"dq": {"rules": [{"id": "r", **more}]}})


def _masking(**more: Any) -> Dict[str, Any]:
    return _expose(policy={"privacy": {"masking": [{"column": "id", **more}]}})


def _embedded(**properties: Any) -> Dict[str, Any]:
    return {"builds": [{"id": "b", "pattern": "embedded-logic", "properties": properties}]}


_KAFKA = {"platform": "kafka", "format": "kafka_topic"}
_MASKING = "/$defs/exposePolicy/properties/privacy/properties"
_PARAMS = f"{_MASKING}/masking/items/properties/params/properties"

#: For each pointer of the data file, a contract that uses it and where in it.
_CASES: Dict[str, Tuple[Dict[str, Any], str]] = {
    "/$defs/embeddedLogicPattern/properties/package": (
        _embedded(package="jobs.whl"),
        "/builds/0/properties/package",
    ),
    "/$defs/embeddedLogicPattern/properties/parameters/properties/spark": (
        _embedded(parameters={"spark": {}}),
        "/builds/0/properties/parameters/spark",
    ),
    "/$defs/embeddedLogicPattern/properties/stream": (
        _embedded(stream={}),
        "/builds/0/properties/stream",
    ),
    "/$defs/embeddedLogicPattern/properties/mapping": (
        _embedded(mapping={}),
        "/builds/0/properties/mapping",
    ),
    "/$defs/binding/allOf/2/then/properties/properties/properties/topic": (
        _expose(binding={**_KAFKA, "properties": {"topic": {}}}),
        "/exposes/0/binding/properties/topic",
    ),
    "/$defs/binding/properties/properties/properties/registry": (
        _expose(binding={**_KAFKA, "properties": {"registry": {}}}),
        "/exposes/0/binding/properties/registry",
    ),
    "/$defs/column/properties/protobuf": (
        _column(protobuf={"number": 1}),
        "/exposes/0/contract/schema/0/protobuf",
    ),
    "/$defs/acquisitionSink/properties/changes": (
        {"builds": [{"pattern": "acquisition", "properties": {"sink": {"changes": "apply"}}}]},
        "/builds/0/properties/sink/changes",
    ),
    "/$defs/expose/properties/iceberg/properties/maintenance": (
        _expose(iceberg={"maintenance": {}}),
        "/exposes/0/iceberg/maintenance",
    ),
    "/$defs/airflowOrchestration/properties/poolPerOutputTable": (
        {"orchestration": {"engine": "airflow", "airflow": {"poolPerOutputTable": True}}},
        "/orchestration/airflow/poolPerOutputTable",
    ),
    "/$defs/airflowOrchestration/properties/taskRunner": (
        {"builds": [{"execution": {"orchestration": {"airflow": {"taskRunner": "x"}}}}]},
        "/builds/0/execution/orchestration/airflow/taskRunner",
    ),
    "/$defs/runtime/properties/resources/properties/computeClass": (
        {"builds": [{"execution": {"runtime": {"resources": {"computeClass": "small"}}}}]},
        "/builds/0/execution/runtime/resources/computeClass",
    ),
    "/properties/alerts": ({"alerts": {}}, "/alerts"),
    "/$defs/exposeContract/properties/invariants": (
        _expose(contract={"invariants": []}),
        "/exposes/0/contract/invariants",
    ),
    "/$defs/dqRule/properties/check": (
        _rule(check="a > 0"),
        "/exposes/0/contract/dq/rules/0/check",
    ),
    "/$defs/dqRule/properties/when": (_rule(when="a > 0"), "/exposes/0/contract/dq/rules/0/when"),
    "/$defs/dqRule/properties/group": (_rule(group=["a"]), "/exposes/0/contract/dq/rules/0/group"),
    "/$defs/dqRule/properties/type": (
        _rule(type="condition"),
        "/exposes/0/contract/dq/rules/0/type",
    ),
    "/$defs/semanticModel/properties/entities/items/properties/lifecycle": (
        _expose(semantics={"entities": [{"name": "loan", "lifecycle": {}}]}),
        "/exposes/0/semantics/entities/0/lifecycle",
    ),
    "/$defs/semanticRelationship/properties/minChildren": (
        _expose(semantics={"relationships": [{"name": "r", "minChildren": 1}]}),
        "/exposes/0/semantics/relationships/0/minChildren",
    ),
    "/$defs/expose/properties/profile": (_expose(profile={}), "/exposes/0/profile"),
    "/$defs/expose/properties/kind": (
        {"exposes": [{"exposeId": "p", "kind": "data_profile"}]},
        "/exposes/0/kind",
    ),
    "/properties/privacy": ({"privacy": {}}, "/privacy"),
    f"{_MASKING}/contributorKey": (
        _expose(policy={"privacy": {"contributorKey": ["id"]}}),
        "/exposes/0/policy/privacy/contributorKey",
    ),
    f"{_MASKING}/sensitiveSums": (
        _expose(policy={"privacy": {"sensitiveSums": "perturb"}}),
        "/exposes/0/policy/privacy/sensitiveSums",
    ),
    f"{_MASKING}/perturbation": (
        _expose(policy={"privacy": {"perturbation": {}}}),
        "/exposes/0/policy/privacy/perturbation",
    ),
    **{
        f"{_PARAMS}/{name}": (
            _masking(strategy="hash", params={name: 1}),
            f"/exposes/0/policy/privacy/masking/0/params/{name}",
        )
        for name in ("family", "minPercent", "maxPercent", "minDays", "maxDays")
        + ("secretEnv", "secretKeyring")
    },
    f"{_MASKING}/masking/items/properties/strategy": (
        _masking(strategy="shift"),
        "/exposes/0/policy/privacy/masking/0/strategy",
    ),
    "/$defs/column/properties/identifierFormat": (
        _column(identifierFormat=[]),
        "/exposes/0/contract/schema/0/identifierFormat",
    ),
    "/$defs/column/properties/placeholders": (
        _column(placeholders=[]),
        "/exposes/0/contract/schema/0/placeholders",
    ),
    "/$defs/column/properties/sharedAttribute": (
        _column(fields=[{"name": "inner", "type": "string", "sharedAttribute": "x"}]),
        "/exposes/0/contract/schema/0/fields/0/sharedAttribute",
    ),
    "/$defs/expose/properties/producer": (_expose(producer={}), "/exposes/0/producer"),
    "/$defs/consumerRef/properties/audience": (
        {"consumers": [{"audience": "internal"}]},
        "/consumers/0/audience",
    ),
    "/$defs/consumerRef/properties/clearance": (
        {"consumers": [{"clearance": "public"}]},
        "/consumers/0/clearance",
    ),
}


@pytest.mark.parametrize("version, part, pointer", list(_pointers()))
def test_a_contract_with_the_member_uses_the_part(version: str, part: str, pointer: str) -> None:
    body, where = _CASES[pointer]  # a new pointer of the data file needs a case here
    note = experimental_note({"fluidVersion": version, **body})
    assert note is not None
    (use,) = note.parts
    assert (use.name, use.pointer, use.further_places) == (part, where, 0)


@pytest.mark.parametrize("declared", _OLDER)
def test_an_older_version_has_no_note_for_any_of_them(declared: str) -> None:
    for body, _where in _CASES.values():
        assert experimental_note({"fluidVersion": declared, **body}) is None


@pytest.mark.parametrize(
    "body",
    [
        # ``topic`` is a member of a Kafka topic binding only; on another it holds any value.
        _expose(binding={"platform": "aws", "format": "parquet", "properties": {"topic": {}}}),
        # ``stream`` is a member of embedded logic only.
        {"builds": [{"pattern": "declarative", "properties": {"stream": {}}}]},
        # keys of the user's own with the name of a member
        {"labels": {"alerts": "x", "profile": "y"}},
        _column(labels={"protobuf": "1"}),
        _masking(strategy="hash"),
        _rule(type="completeness"),
        {"exposes": "none", "builds": [None, 3]},
    ],
)
def test_the_name_alone_is_no_use(body: Dict[str, Any]) -> None:
    assert experimental_note({"fluidVersion": "0.7.7", **body}) is None


def test_one_part_is_said_in_one_line_with_its_first_place_and_the_others() -> None:
    contract = {
        "fluidVersion": "0.7.7",
        "exposes": [
            {"exposeId": "a", "iceberg": {"maintenance": {}}},
            {"exposeId": "b", "iceberg": {"maintenance": {}}},
            {"exposeId": "c", "iceberg": {"maintenance": {}}},
        ],
    }
    note = experimental_note(contract)
    assert note is not None
    assert note.message == (
        "this contract uses an experimental part of FLUID 0.7.7: Upkeep of Iceberg tables. It "
        "works in 0.7.7. The promise that later versions accept it does not cover it: it can "
        "change or move in FLUID 0.8.0."
    )
    (use,) = note.parts
    assert (use.place, use.further_places) == ("exposes[0].iceberg.maintenance", 2)


def test_several_parts_are_named_in_one_line_in_the_order_of_the_data_file() -> None:
    contract = {
        "fluidVersion": "0.7.7",
        # Written the other way round than the data file names them.
        "exposes": [
            {
                "exposeId": "a",
                "semantics": {"entities": [{"name": "loan", "lifecycle": {}}]},
                "contract": {"invariants": []},
            }
        ],
    }
    note = experimental_note(contract)
    assert note is not None
    assert note.message == (
        "this contract uses experimental parts of FLUID 0.7.7: Rules about valid data, Lifecycle "
        "of an entity. They work in 0.7.7. The promise that later versions accept them does not "
        "cover them: they can change or move in FLUID 0.8.0."
    )
    assert [use.name for use in note.parts] == ["Rules about valid data", "Lifecycle of an entity"]


def test_an_object_inside_itself_ends_the_walk() -> None:
    column: Dict[str, Any] = {"name": "a", "protobuf": {}}
    column["fields"] = [column]
    contract = {"fluidVersion": "0.7.7", **_expose(contract={"schema": [column]})}
    note = experimental_note(contract)
    assert note is not None
    assert [use.pointer for use in note.parts] == ["/exposes/0/contract/schema/0/protobuf"]


_CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.7",
    "kind": "DataProduct",
    "id": "library.loans",
    "name": "Loans",
    "metadata": {"layer": "Gold", "owner": {"team": "library"}},
    "alerts": {"routes": []},
    "exposes": [
        {
            "exposeId": "loans",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "./out/loans.parquet"},
            },
            "contract": {"schema": [{"name": "id", "type": "string"}]},
        }
    ],
}


def _validate(
    contract: Dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture, *flags: str
) -> Tuple[int, str]:
    path = tmp_path / "loans.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    capsys.readouterr()
    code = main(["validate", str(path), *flags])
    return code, capsys.readouterr().out


_SAID = "this contract uses an experimental part of FLUID 0.7.7: Alerts. It works in 0.7.7."


class TestFluidValidate:
    @pytest.mark.parametrize("flags", [(), ("--strict",), ("--verbose",)])
    def test_the_note_is_no_warning_and_no_error(
        self, flags: Tuple[str, ...], tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        code, out = _validate(_CONTRACT, tmp_path, capsys, "--format", "json", *flags)
        document = json.loads(out[out.index("{") :])
        assert (code, document["errors"], document["warnings"]) == (0, [], [])
        (issue,) = document["issues"]
        assert (issue["severity"], issue["pointer"]) == ("note", "")
        assert issue["code"] == "ERR_CONTRACT_EXPERIMENTAL_PART"
        assert issue["parts"] == [{"name": "Alerts", "pointer": "/alerts", "further_places": 0}]
        assert "name" not in issue
        assert document["notes"] == [issue["message"]]
        assert issue["message"].startswith(_SAID)

    def test_the_text_is_one_line_and_names_the_places_with_verbose_only(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        code, out = _validate(_CONTRACT, tmp_path, capsys)
        assert code == 0
        (line,) = [line for line in out.split("\n") if "experimental" in line.lower()]
        assert line.startswith(f" 1. {_SAID}") and line.endswith("in FLUID 0.8.0.")
        code, out = _validate(_CONTRACT, tmp_path, capsys, "--verbose")
        assert code == 0
        assert "Experimental parts:\n===================\n - Alerts: alerts\n" in out

    def test_diagnostics_keeps_the_note_on_one_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        _code, out = _validate(_CONTRACT, tmp_path, capsys, "--diagnostics")
        (line,) = [line for line in out.split("\n") if "experimental" in line]
        assert "note ERR_CONTRACT_EXPERIMENTAL_PART: " in line and line.endswith("0.8.0.")

    @pytest.mark.parametrize("declared", _OLDER)
    def test_an_older_version_says_nothing_of_it(
        self, declared: str, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        contract = copy.deepcopy(_CONTRACT)
        contract["fluidVersion"] = declared
        del contract["alerts"]  # not a member of the older schemas
        _code, out = _validate(contract, tmp_path, capsys, "--format", "json", "--verbose")
        assert "experimental" not in out.lower()
