# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The bundled schemas are read by validators other than this one.

Every ``pattern`` must compile as an ECMA-262 regular expression, or a JavaScript validator
such as ajv cannot load the schema at all. And two conditional rules of 0.7.7 apply only to
the documents they name: an ``if`` that does not require the member it tests is true when
the member is absent.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

import fluid_build
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

_SCHEMAS = Path(fluid_build.__file__).parent / "schemas"

_COLUMN_TYPE = "/$defs/column/properties/type/anyOf/1/pattern"

#: Patterns ECMA-262 refuses, in files that are published and copied byte for byte by other
#: projects, so their text stays. Nothing is added here: a new pattern must compile.
_PUBLISHED = {(f"fluid-schema-0.7.{minor}.json", _COLUMN_TYPE) for minor in range(1, 7)} | {
    ("fluid-authoring-schema-0.7.6.json", "/$defs/column/properties/type/else/anyOf/1/pattern")
}

#: ajv compiles each pattern with the ``u`` flag, which refuses the escapes and group
#: syntax that the legacy grammar lets through.
_COMPILE = """
const patterns = JSON.parse(require("fs").readFileSync(0, "utf8"));
console.log(JSON.stringify(patterns.map((pattern) => {
  try { new RegExp(pattern, "u"); return null; } catch (error) { return error.message; }
})));
"""

_MATCH = """
const [pattern, values] = JSON.parse(require("fs").readFileSync(0, "utf8"));
const regexp = new RegExp(pattern, "u");
console.log(JSON.stringify(values.map((value) => regexp.test(value))));
"""


def _node(script: str, argument: Any) -> Any:
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI: it is the ECMA-262 engine this test asks")
        pytest.skip("node not installed")
    result = subprocess.run(
        [node, "-e", script],
        input=json.dumps(argument),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(result.stdout)


def _patterns(node: Any, pointer: str = "") -> Iterator[Tuple[str, str]]:
    if isinstance(node, dict):
        if isinstance(node.get("pattern"), str):
            yield f"{pointer}/pattern", node["pattern"]
        for name in node.get("patternProperties") or {}:
            yield f"{pointer}/patternProperties/{name}", name
        for key, value in node.items():
            yield from _patterns(value, f"{pointer}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _patterns(value, f"{pointer}/{index}")


def test_every_pattern_of_every_bundled_schema_compiles_as_ecma_262() -> None:
    found: List[Tuple[str, str, str]] = [
        (path.name, pointer, pattern)
        for path in sorted(_SCHEMAS.glob("*.json"))
        for pointer, pattern in _patterns(json.loads(path.read_text(encoding="utf-8")))
    ]
    assert any(name == "fluid-schema-0.7.7.json" for name, _, _ in found)
    errors = _node(_COMPILE, [pattern for _, _, pattern in found])
    refused = {
        (name, pointer): error
        for (name, pointer, _), error in zip(found, errors, strict=True)
        if error
    }
    assert set(refused) == _PUBLISHED, refused


def test_a_javascript_validator_judges_column_types_as_meant() -> None:
    schema = json.loads((_SCHEMAS / "fluid-schema-0.7.7.json").read_text(encoding="utf-8"))
    pattern = schema["$defs"]["column"]["properties"]["type"]["anyOf"][1]["pattern"]
    good = [
        "string",
        "VarChar(255)",
        "DECIMAL(18, 4)",
        "timestamp with time zone",
        "enum('Dr.', '>10000', 'O''Brien', 'a, b')",
        'ENUM("x", in review)',
        "\u017ftring",
    ]
    # as 0.7.6 took them
    good += ["enum(,a)", "enum('a' 'b')"]
    bad = ["", "strin", "enum(a.b)", "enum(('a'))", "int;", "decimal(18"]
    assert _node(_MATCH, [pattern, good + bad]) == [True] * len(good) + [False] * len(bad)


def _contract(**extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "orders",
        "name": "Orders",
        "domain": "sales",
        "metadata": {"layer": "Bronze", "owner": {"team": "data"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "data/orders.csv"},
                },
                "contract": {"schema": [{"name": "amount", "type": "int"}]},
            }
        ],
        **extra,
    }


def _errors(contract: Dict[str, Any]) -> List[str]:
    result = FluidSchemaManager().validate_contract(contract, "0.7.7", offline_only=True)
    return list(result.errors)


def _build(**build: Any) -> Dict[str, Any]:
    return _contract(builds=[{"id": "orders_model", "engine": "dbt", **build}])


@pytest.mark.parametrize(
    "build",
    [
        {"properties": {"model": "orders"}},
        {"pattern": "hybrid-reference", "properties": {"model": "orders"}},
        {"pattern": "embedded-logic", "properties": {"sql": "select 1"}},
        {},
    ],
    ids=["no pattern", "hybrid-reference", "embedded-logic", "no properties"],
)
def test_a_build_is_checked_against_its_own_pattern(build: Dict[str, Any]) -> None:
    assert _errors(_build(**build)) == []


@pytest.mark.parametrize(
    "build",
    [
        {"properties": {"sql": "select 1"}},
        {"properties": {"model": "orders", "sql": "select 1"}},
        {"pattern": "hybrid-reference", "properties": {"sql": "select 1"}},
        {"pattern": "embedded-logic", "properties": {"model": "orders"}},
        {"pattern": "multi-stage", "properties": {"model": "orders"}},
        {"pattern": "acquisition", "properties": {"model": "orders"}},
    ],
    ids=[
        "no pattern is hybrid-reference",
        "no pattern, a member of another",
        "hybrid-reference",
        "embedded-logic",
        "multi-stage",
        "acquisition",
    ],
)
def test_a_build_that_breaks_its_pattern_is_refused(build: Dict[str, Any]) -> None:
    assert _errors(_build(**build))


def _task(**task: Any) -> Dict[str, Any]:
    return _contract(
        orchestration={"engine": "airflow", "airflow": {"tasks": [{"taskId": "t", **task}]}}
    )


@pytest.mark.parametrize(
    "task",
    [
        {"type": "bash", "params": {"bash_command": "true"}},
        {"type": "python", "params": {"python_callable": "f"}},
        {"type": "fluid_execute", "params": {"contract_path": "c.yaml"}},
        {"operator": "BashOperator", "params": {"command": "true"}},
        {"operator": "PythonOperator", "params": {"callable": "f"}},
        {"operator": "FluidExecuteOperator", "params": {"contract_path": "c.yaml"}},
        {"type": "custom", "params": {}},
        {"operator": "EmptyOperator", "params": {"x": 1}},
    ],
    ids=lambda task: task.get("type") or task["operator"],
)
def test_a_task_meets_only_its_own_rule(task: Dict[str, Any]) -> None:
    assert _errors(_task(**task)) == []


@pytest.mark.parametrize(
    "task",
    [
        {"type": "bash", "params": {"python_callable": "f"}},
        {"type": "python", "params": {"bash_command": "true"}},
        {"type": "fluid_execute", "params": {}},
        {"operator": "BashOperator", "params": {}},
        {"operator": "PythonOperator", "params": {}},
        {"operator": "FluidExecuteOperator", "params": {}},
        {"type": "custom", "operator": "BashOperator", "params": {}},
        {"type": "provider_action", "params": {}},
    ],
    ids=[
        "bash",
        "python",
        "fluid_execute",
        "BashOperator",
        "PythonOperator",
        "FluidExecuteOperator",
        "type and operator",
        "provider_action",
    ],
)
def test_a_task_that_breaks_its_rule_is_refused(task: Dict[str, Any]) -> None:
    assert _errors(_task(**task))
