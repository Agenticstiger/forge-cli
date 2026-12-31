# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A location field of a FLUID 0.8 contract that nothing reads, and the list of those that are.

``fluid_build._location_fields.READ`` is held to the code here: the source of each platform's
modules is read, and a field read there has to be listed."""

from __future__ import annotations

import ast
import copy
import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Set, Tuple

import pytest
import yaml

from fluid_build._location_fields import READ, READ_BY_FORMAT, unread
from fluid_build.cli import main
from fluid_build.cli._common import CLIError
from fluid_build.cli.plan import _gate_contract_for_plan_or_apply

PREVIEW = "0.8.0-preview.1"
ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "fluid_build"
SCHEMA_FIELDS = frozenset(
    json.loads((PACKAGE / "schemas" / f"fluid-schema-{PREVIEW}.json").read_text(encoding="utf-8"))[
        "$defs"
    ]["bindingLocation"]["properties"]
)

#: The modules that read the location of one platform only.
MODULES = {
    "aws": (
        "iac/providers/aws*.py",
        "providers/aws/**/*.py",
        "providers/aws_validation.py",
        "cli/_verify_athena.py",
        "cli/_verify_lf_*.py",
        "cli/_verify_storage_policy.py",
        "output_ports/mcp/drivers/athena.py",
    ),
    "gcp": (
        "iac/providers/gcp*.py",
        "providers/gcp/**/*.py",
        "providers/bigquery_validation.py",
        "_gcp_project.py",
        "cli/_verify_bigquery*.py",
        "engines/dbt/_bigquery_layout.py",
        "build_runners/_bigquery_load.py",
        "output_ports/mcp/drivers/bigquery.py",
    ),
    "confluent": ("iac/providers/confluent.py",),
    "kafka": ("iac/providers/kafka.py", "iac/kafka_topics.py", "cli/_verify_kafka.py"),
    "local": (
        "providers/local/**/*.py",
        "providers/local_validation.py",
        "output_ports/mcp/drivers/duckdb.py",
    ),
}
#: Fields of the schema that no platform lists, because no code reads them.
READ_BY_NOTHING = frozenset({"branch", "gateway", "workspace", "zone"})

#: Names a location mapping goes by.
_NAMES = {"location", "loc", "place", "dimensions", "coords", "target_location"}


def _holds_location(node: ast.AST, names: Set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in names or node.id in _NAMES or "location" in node.id
    if isinstance(node, ast.Attribute):
        return "location" in node.attr
    if isinstance(node, ast.BoolOp):
        return any(_holds_location(value, names) for value in node.values)
    if isinstance(node, ast.IfExp):
        return _holds_location(node.body, names) or _holds_location(node.orelse, names)
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value == "location"
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get" and node.args:
            first = node.args[0]
            return isinstance(first, ast.Constant) and first.value == "location"
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name in ("dict", "_mapping", "_dict", "_as_mapping"):
            return any(_holds_location(arg, names) for arg in node.args)
    return False


@lru_cache(maxsize=None)
def _fields_read(path: Path) -> frozenset:
    """The schema's location fields that the module at ``path`` reads from a location."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: Set[str] = set()
    for _ in range(2):  # a name of a name
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and _holds_location(node.value, names):
                names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    found: Set[str] = set()
    for node in ast.walk(tree):
        key = mapping = None
        if isinstance(node, ast.Call) and node.args:
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in ("get", "pop"):
                key, mapping = node.args[0], func.value
            elif len(node.args) >= 2:  # a helper: text(location, "database")
                key, mapping = node.args[1], node.args[0]
        elif isinstance(node, ast.Subscript):
            key, mapping = node.slice, node.value
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            key, mapping = node.left, node.comparators[0]
        if (
            isinstance(key, ast.Constant)
            and key.value in SCHEMA_FIELDS
            and _holds_location(mapping, names)
        ):
            found.add(key.value)
    return frozenset(found)


def _listed_anywhere(platform: str) -> Set[str]:
    return set(READ[platform]).union(*READ_BY_FORMAT.values())


@pytest.mark.parametrize("platform", sorted(MODULES))
def test_what_a_platforms_modules_read_is_listed(platform: str) -> None:
    paths = [path for pattern in MODULES[platform] for path in PACKAGE.glob(pattern)]
    assert paths, "the modules moved: say where they are"
    missing = {
        f"{path.relative_to(PACKAGE).as_posix()}: {field}"
        for path in paths
        for field in _fields_read(path) - _listed_anywhere(platform)
    }
    assert not missing, missing


def test_what_is_listed_is_read_somewhere() -> None:
    read: Set[str] = set().union(*(_fields_read(path) for path in PACKAGE.rglob("*.py")))
    listed = set().union(*READ.values(), *READ_BY_FORMAT.values())
    # The OPDS export reads this one through a list of names, which the scan cannot follow.
    assert '("baseUrl", "url")' in (PACKAGE / "providers" / "opds" / "draft.py").read_text("utf-8")
    unused = listed - read - {"baseUrl"}
    assert not unused, f"listed and read nowhere: {sorted(unused)}"
    assert (
        not READ_BY_NOTHING & read
    ), f"now read: list it for its platform, {READ_BY_NOTHING & read}"


def test_every_field_of_the_schema_is_accounted_for() -> None:
    listed = set().union(*READ.values(), *READ_BY_FORMAT.values())
    assert SCHEMA_FIELDS == listed | READ_BY_NOTHING


def _shipped() -> list:
    found = []
    for folder in ("examples", "fluid_build/templates", "fluid_build/blueprints"):
        for path in sorted((ROOT / folder).rglob("*.y*ml")):
            found.append(path)
    return found


def test_no_shipped_contract_writes_a_field_that_nothing_reads() -> None:
    refused, seen = [], 0
    for path in _shipped():
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError):
            continue
        if not isinstance(document, dict) or "exposes" not in document:
            continue
        seen += 1
        refused += [
            f"{path.relative_to(ROOT)}: {pointer}"
            for pointer, _ in unread({**document, "fluidVersion": PREVIEW})
        ]
    assert seen >= 20, seen
    assert not refused, refused


def _contract(platform: str, fmt: str, location: Dict[str, str], version: str = PREVIEW):
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.orders",
        "name": "Garden shop orders",
        "metadata": {"owner": {"team": "shop", "email": "shop@garden.test"}, "layer": "Bronze"},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {"platform": platform, "format": fmt, "location": location},
                "contract": {"schema": [{"name": "order_id", "type": "string"}]},
            }
        ],
    }


_PLACES: Dict[str, Tuple[str, str, Dict[str, str]]] = {
    "aws": ("aws", "parquet", {"bucket": "garden-data", "path": "o/", "region": "eu-west-1"}),
    "gcp": ("gcp", "bigquery_table", {"project": "shop", "dataset": "sales", "table": "orders"}),
    "local": ("local", "parquet", {"path": "out/orders.parquet"}),
    "snowflake": (
        "snowflake",
        "snowflake_table",
        {"database": "SHOP", "schema": "SALES", "table": "ORDERS"},
    ),
    "databricks": (
        "databricks",
        "delta_table",
        {"database": "shop", "schema": "sales", "table": "orders"},
    ),
}


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """A ``fluid`` command on a contract, in process: ``(exit code, what it printed)``."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".fluid").mkdir()
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "abc123")

    def invoke(contract: Dict[str, Any], *command: str) -> Tuple[int, str]:
        (tmp_path / "contract.fluid.yaml").write_text(
            yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
        )
        capsys.readouterr()
        code = main(list(command))
        return code, "".join(capsys.readouterr())

    return invoke


@pytest.mark.parametrize("platform", sorted(_PLACES))
def test_validate_names_a_field_that_nothing_reads(platform: str, run) -> None:
    name, fmt, location = _PLACES[platform]
    validate = ("validate", "contract.fluid.yaml", "--offline", "--format", "json")

    code, out = run(_contract(name, fmt, location), *validate)
    assert "location.branch" not in out

    code, out = run(_contract(name, fmt, {**location, "branch": "dev"}), *validate)
    assert code == 1
    errors = json.loads(out[out.index("{") :])["errors"]
    assert any("location.branch" in error for error in errors), errors


@pytest.mark.parametrize("platform", ["aws", "gcp", "local"])
def test_plan_and_generate_refuse_it(platform: str, run) -> None:
    name, fmt, location = _PLACES[platform]
    contract = _contract(name, fmt, {**location, "workspace": "sales"})

    code, out = run(contract, "plan", "contract.fluid.yaml", "--out", "runtime/plan.json")
    assert code == 1 and "location.workspace" in out, out
    assert not Path("runtime/plan.json").exists()

    for command in ("plan", "apply", "generate iac"):
        with pytest.raises(CLIError) as stopped:
            _gate_contract_for_plan_or_apply(
                copy.deepcopy(contract), logging.getLogger(__name__), command=command
            )
        assert stopped.value.event == "contract_location_field_not_read"


def test_a_contract_of_0_7_is_not_judged(run) -> None:
    """``project`` on AWS is read by nothing either, and 0.7 takes it as it did."""
    name, fmt, location = _PLACES["aws"]
    location = {**location, "project": "shop"}

    assert unread(_contract(name, fmt, location, "0.7.6")) == []
    assert [pointer for pointer, _ in unread(_contract(name, fmt, location))] == [
        "/exposes/0/binding/location/project"
    ]
    code, out = run(
        _contract(name, fmt, location, "0.7.6"), "validate", "contract.fluid.yaml", "--offline"
    )
    assert code == 0 and "location.project" not in out, out


def test_a_platform_that_is_not_listed_is_not_judged() -> None:
    assert unread(_contract("kubernetes", "other", {"branch": "dev"})) == []
    assert [p for p, _ in unread(_contract("athena", "parquet", {"branch": "dev"}))] == [
        "/exposes/0/binding/location/branch"
    ]
