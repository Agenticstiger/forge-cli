# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A bundle is validated with every contract-level check the contract file is validated with.

``fluid validate <bundle>.tgz``, which pipeline stage 2 and ``fluid ship`` run, checked the
bundle's JSON Schema and the contract rules, but not what ``FluidSchemaManager.validate_contract``
checks beyond the schema (repeated build and expose ids, managed streaming, quality rules that
cannot run) nor the version gates of the file path. Both paths now take these from the same
places: ``FluidSchemaManager.check_whole_contract``, the version gates and
``_run_contract_rules`` plus ``_run_plugin_checks`` in ``cli/validate.py``.

Each check kind is compared finding for finding: severity (a note is a bundle's ``info``),
code, pointer and text. The JSON Schema step is the one part each path words for itself
(``at <path>: ...`` with ``SCHEMA001`` on a bundle), so a schema error is only held to be an
error on both. A source guard fails when a check is added to one path and not the other.

A bundle is also read as the file is: the loader's rewrites (value aliases, the legacy
``build:``) apply to it in plan, apply and validate, its schema step included.
"""

from __future__ import annotations

import ast
import builtins
import copy
import inspect
import json
import logging
import os
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path
from typing import Any, Callable, Dict, List, Set, Tuple

import duckdb
import pytest
import yaml

from fluid_build import _contract_loader, _schema_versions, api
from fluid_build.api import contract as contract_api
from fluid_build.cli import _ship_table, main
from fluid_build.cli import validate as validate_mod
from fluid_build.schema_manager import FluidSchemaManager
from tests._flink_support import flink_contract
from tests.api.test_contract_load import _ALIASES, _LEGACY_BUILD
from tests.cli._ci_env import ci_source_names

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]


def _garden() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.garden_plots_v1",
        "name": "Garden plots",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "greenhouse-team"}},
        "exposes": [
            {
                "exposeId": "plots",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/out/plots.parquet"},
                },
                "contract": {
                    "schema": [
                        {"name": "plot_id", "type": "string"},
                        {"name": "height_cm", "type": "double"},
                    ]
                },
            }
        ],
    }


def _builds(*ids: str) -> List[Dict[str, Any]]:
    return [
        {
            "id": build_id,
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 'P-1' AS plot_id, 1.0 AS height_cm"},
        }
        for build_id in ids
    ]


def _duplicate_expose_id() -> Dict[str, Any]:
    contract = _garden()
    contract["exposes"].append(copy.deepcopy(contract["exposes"][0]))
    return contract


def _duplicate_build_id() -> Dict[str, Any]:
    return {**_garden(), "builds": _builds("load", "load")}


def _quality_rules() -> Dict[str, Any]:
    contract = _garden()
    contract["exposes"][0]["contract"]["dq"] = {
        "rules": [
            {"id": "key", "type": "uniqueness", "selector": "plot_id,plot_id", "severity": "error"},
            {"id": "h", "type": "accuracy", "selector": "plot_id,height_cm", "severity": "warn"},
        ]
    }
    return contract


def _freshness_list() -> Dict[str, Any]:
    contract = _garden()
    contract["exposes"][0]["contract"]["dq"] = {
        "rules": [
            {
                "id": "fresh",
                "type": "freshness",
                "selector": "plot_id,height_cm",
                "window": "P1D",
                "severity": "critical",
            }
        ]
    }
    return contract


def _streaming_types() -> Dict[str, Any]:
    """A nested column definition the streaming type model refuses (0.7.7 schema)."""
    contract = flink_contract("0.7.7")
    contract["exposes"][0]["contract"]["schema"].append(
        {"name": "tags", "type": "string", "element": {"type": "string"}}
    )
    return contract


def _managed_flink_error() -> Dict[str, Any]:
    path = REPO / "examples" / "flink-iceberg" / "contract.fluid.yaml"
    contract = yaml.safe_load(path.read_text(encoding="utf-8"))
    contract["builds"][0]["outputs"] = ["not_an_expose"]
    return contract


def _managed_flink_warning() -> Dict[str, Any]:
    """The managed lane asked for on a schema that has none: it validates, with a warning."""
    contract = flink_contract("0.7.6")
    contract["builds"][0]["properties"]["parameters"] = {"flink": {"management": "operator"}}
    return contract


def _managed_flink_own_sql() -> Dict[str, Any]:
    """A managed build running its own SELECT, which no operator has listed."""
    contract = _managed_flink_error()
    contract["builds"][0]["outputs"] = [contract["exposes"][0]["exposeId"]]
    contract["builds"][0]["properties"]["sql"] = "SELECT * FROM source_stream"
    return contract


def _legacy_singular_build() -> Dict[str, Any]:
    """The legacy ``build:`` key, which a contract file's loader reads as ``builds``."""
    contract = _managed_flink_warning()
    contract["build"] = contract.pop("builds")[0]
    return contract


def _all_at_once() -> Dict[str, Any]:
    contract = _quality_rules()
    contract["exposes"].append(copy.deepcopy(contract["exposes"][0]))
    contract["builds"] = _builds("load", "load")
    contract["metadata"]["owner"]["email"] = "greenhouse@example.com"
    return contract


#: case: (contract, the findings it must give, as (severity, code) on the contract file)
CASES: Dict[str, Tuple[Callable[[], Dict[str, Any]], Set[Tuple[str, str]]]] = {
    "duplicate-expose-id": (
        _duplicate_expose_id,
        {("error", "ERR_CONTRACT_DUPLICATE_EXPOSE_ID")},
    ),
    "duplicate-build-id": (_duplicate_build_id, {("error", "ERR_CONTRACT_DUPLICATE_BUILD_ID")}),
    "quality-rules": (
        _quality_rules,
        {
            ("warning", "ERR_CONTRACT_DQ_RULE_NOT_EXECUTED"),
            ("note", "ERR_CONTRACT_DQ_RULE_NOT_EXECUTED"),
        },
    ),
    "freshness-list": (_freshness_list, {("warning", "ERR_CONTRACT_DQ_RULE_NOT_EXECUTED")}),
    "legacy-singular-build": (
        _legacy_singular_build,
        {("warning", "ERR_CONTRACT_MANAGED_FLINK")},
    ),
    "streaming-types": (_streaming_types, {("error", "ERR_CONTRACT_STREAMING_TYPES")}),
    "managed-flink-error": (_managed_flink_error, {("error", "ERR_CONTRACT_MANAGED_FLINK")}),
    "managed-flink-warning": (_managed_flink_warning, {("warning", "ERR_CONTRACT_MANAGED_FLINK")}),
    "managed-flink-own-sql": (
        _managed_flink_own_sql,
        {("warning", "ERR_CONTRACT_MANAGED_FLINK")},
    ),
    "all-at-once": (
        _all_at_once,
        {
            ("error", "ERR_CONTRACT_DUPLICATE_EXPOSE_ID"),
            ("error", "ERR_CONTRACT_DUPLICATE_BUILD_ID"),
            ("warning", "ERR_CONTRACT_DQ_RULE_NOT_EXECUTED"),
            ("note", "ERR_CONTRACT_DQ_RULE_NOT_EXECUTED"),
        },
    ),
}


def _printed(capsys: pytest.CaptureFixture[str]) -> str:
    """Both streams, whitespace collapsed: an error prints on stderr."""
    captured = capsys.readouterr()
    return " ".join((captured.out + " " + captured.err).split())


def _json(capsys: pytest.CaptureFixture[str], *argv: str) -> Tuple[int, Dict[str, Any]]:
    code = main(["validate", *argv, "--offline", "--format", "json"])
    out = capsys.readouterr().out
    document, _end = json.JSONDecoder().raw_decode(out[out.index("{") :])
    return code, document


@pytest.fixture
def bundled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Dict[str, Any]], None]:
    """Write ``contract.fluid.yaml`` and bundle it as ``b.tgz``, in a directory of its own."""

    def make(contract: Dict[str, Any]) -> None:
        monkeypatch.delenv("FLUID_FLINK_CONTRACT_SQL_ALLOWLIST", raising=False)
        monkeypatch.chdir(tmp_path)
        Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
        with monkeypatch.context() as patched:
            # ``fluid bundle`` refuses a version it has no schema for: the archive of such a
            # contract is one a newer Forge wrote, and ``validate`` still reports on it.
            patched.setattr(_schema_versions, "why_not_act", lambda _contract: None)
            argv = ["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"]
            assert main(argv) == 0

    return make


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_bundle_gives_the_findings_the_contract_file_gives(
    case: str, bundled, capsys: pytest.CaptureFixture[str]
):
    build, expected = CASES[case]
    bundled(build())
    capsys.readouterr()

    file_code, document = _json(capsys, "contract.fluid.yaml")
    bundle_code, report = _json(capsys, "b.tgz")

    on_file = sorted(
        (
            "info" if i["severity"] == "note" else i["severity"],
            i["code"],
            i["pointer"],
            i["message"],
        )
        for i in document["issues"]
    )
    on_bundle = sorted(
        (row["severity"], row["rule"], row["pointer"], row["message"])
        for row in report["issues"]
        if row["validator"] == "contract"
    )
    assert expected <= {(i["severity"], i["code"]) for i in document["issues"]}, document
    assert on_bundle == on_file, report
    assert bundle_code == file_code, report


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_bundle_fails_strict_when_the_contract_file_does(
    case: str, bundled, capsys: pytest.CaptureFixture[str]
):
    bundled(CASES[case][0]())
    capsys.readouterr()

    file_code, _document = _json(capsys, "contract.fluid.yaml", "--strict")
    bundle_code, report = _json(capsys, "b.tgz", "--strict")

    assert (file_code, bundle_code) == (1, 1), report


def test_a_schema_error_is_an_error_on_both(bundled, capsys: pytest.CaptureFixture[str]):
    bundled({**_garden(), "unknownField": 1})
    capsys.readouterr()

    file_code, document = _json(capsys, "contract.fluid.yaml")
    bundle_code, report = _json(capsys, "b.tgz")

    assert (file_code, bundle_code) == (1, 1), report
    assert any("unknownField" in message for message in document["errors"])
    assert any(
        row["severity"] == "error" and "unknownField" in row["message"] for row in report["issues"]
    )


@pytest.mark.parametrize("version", ["1.0.0", "0.7"])
def test_a_version_with_no_schema_is_an_error_on_both(
    version: str,
    bundled,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(FluidSchemaManager, "_fetch_schema", lambda self, v: None)
    bundled({**_garden(), "fluidVersion": version})
    capsys.readouterr()

    file_code, document = _json(capsys, "contract.fluid.yaml")
    bundle_code, report = _json(capsys, "b.tgz")

    assert (file_code, bundle_code) == (1, 1), report
    message = _schema_versions.why_no_schema(
        version
    )  # from 0.8 on it says that an upgrade is the way
    assert message in document["errors"], document
    assert ("error", message) in [(r["severity"], r["message"]) for r in report["issues"]]


def test_a_pre_07_contract_is_refused_on_both(
    bundled, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    # No schema of that version ships: the bundle's schema step must not go to the network.
    monkeypatch.setattr(FluidSchemaManager, "_fetch_schema", lambda self, version: None)
    bundled({**_garden(), "fluidVersion": "0.5.7"})
    capsys.readouterr()

    file_code = main(["validate", "contract.fluid.yaml", "--offline"])
    file_text = _printed(capsys)
    bundle_code, report = _json(capsys, "b.tgz")

    assert (file_code, bundle_code) == (1, 1), report
    (row,) = [r for r in report["issues"] if r["validator"] == "contract"]
    assert (row["severity"], row["rule"]) == ("error", "ERR_CONTRACT_VERSION_UNSUPPORTED")
    assert row["pointer"] == "/fluidVersion"
    assert " ".join(row["message"].split()) in file_text


@pytest.mark.parametrize(
    "flags,exit_code,said",
    [
        (["--min-version", "0.7.7"], 2, "does not meet minimum requirement 0.7.7"),
        (["--max-version", "0.7.5"], 2, "exceeds maximum allowed 0.7.5"),
        (["--min-version", "bogus"], 1, "invalid_min_version"),
    ],
    ids=["below-minimum", "above-maximum", "not-a-constraint"],
)
def test_the_version_constraints_apply_to_a_bundle(
    bundled, capsys: pytest.CaptureFixture[str], flags: List[str], exit_code: int, said: str
):
    bundled(_garden())
    capsys.readouterr()

    outputs = []
    for target in ("contract.fluid.yaml", "b.tgz"):
        code = main(["validate", target, "--offline", *flags])
        text = _printed(capsys)
        assert code == exit_code, text
        assert said in text, text
        outputs.append(text[: text.index(said) + len(said)].rsplit("❌", 1)[-1])
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("flags", [["--min-version", "0.7.6"], ["--max-version", "0.7.6"]])
def test_a_bundle_within_the_constraints_passes(
    bundled, capsys: pytest.CaptureFixture[str], flags: List[str]
):
    bundled(_garden())
    capsys.readouterr()

    code, report = _json(capsys, "b.tgz", *flags, "--strict")

    assert code == 0, report


def _ship(root: Path, *argv: str) -> Tuple[int, str]:
    """``fluid ship contract.fluid.yaml --env dev`` in ``root``: exit code and output."""
    dropped = {"FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_RUN_ID", *ci_source_names()}
    dropped.update(_ship_table.STAGE_TOGGLES.values(), _ship_table.SHIP_VARIABLES)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY") and k not in dropped}
    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "ship", "contract.fluid.yaml", "--env", "dev"]
        + list(argv),
        cwd=str(root),
        capture_output=True,
        text=True,
        env=env,
    )
    return run.returncode, " ".join((run.stdout + run.stderr).split())


def test_fluid_ship_stops_a_repeated_build_id_at_validate(tmp_path: Path):
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_duplicate_build_id()), encoding="utf-8"
    )

    code, out = _ship(tmp_path, "--stage", "1-2")

    assert code == 1, out
    assert "stage 2 validate failed (exit 1)" in out and "Ship complete" not in out
    assert "builds[1].id: the build id 'load' is already used by builds[0]" in out


# ── a bundle is read as the contract file is ─────────────────────────────────────────────

#: The loader's rewrites: aliases (``pg``, ``incremental``, ``iceberg_table``), the legacy
#: ``build:``, and an alias under a legacy ``build:``, which the file loader leaves as written.
_READ_AS = {
    "aliases": _ALIASES,
    "legacy-build": _LEGACY_BUILD,
    "alias-under-legacy-build": _LEGACY_BUILD.replace("kind: postgres", "kind: pg"),
}


@pytest.mark.parametrize("fixture", sorted(_READ_AS))
def test_plan_apply_and_the_api_read_a_bundle_as_they_read_the_file(
    fixture: str, bundled, capsys: pytest.CaptureFixture[str]
):
    bundled(yaml.safe_load(_READ_AS[fixture]))

    log = logging.getLogger("test")
    of_file = _contract_loader.load_contract_with_overlay("contract.fluid.yaml", None, log)

    assert _contract_loader.load_contract_with_overlay("b.tgz", None, log) == of_file
    assert api.load_contract("b.tgz").contract == of_file


@pytest.mark.parametrize("fixture", ["aliases", "legacy-build"])
def test_a_bundle_accepts_what_the_contract_file_accepts(
    fixture: str, bundled, capsys: pytest.CaptureFixture[str]
):
    bundled(yaml.safe_load(_READ_AS[fixture]))
    capsys.readouterr()

    file_code, document = _json(capsys, "contract.fluid.yaml")
    bundle_code, report = _json(capsys, "b.tgz")

    assert (file_code, bundle_code) == (0, 0), report
    assert [row for row in report["issues"] if row["validator"] == "json-schema"] == []
    assert sorted(row["message"] for row in report["issues"]) == sorted(
        issue["message"] for issue in document["issues"]
    )


def test_the_bundle_is_rewritten_with_the_file_loaders_steps():
    # tests/api/test_contract_load.py holds _ENGINE_REWRITES to the file loader's own steps.
    rewrites = {
        node.func.id
        for node in _calls(_contract_loader._as_loaded)
        if isinstance(node.func, ast.Name)
    }
    assert rewrites == set(contract_api._ENGINE_REWRITES)


_PLOTS = """\
fluidVersion: 0.7.6
kind: DataProduct
id: example.garden_plots_v1
name: Garden plots
domain: garden
metadata:
  layer: Bronze
  owner:
    team: greenhouse-team
build:
  id: load
  pattern: embedded-logic
  engine: sql
  properties:
    sql: SELECT 'P-1' AS plot_id
exposes:
- exposeId: plots
  kind: table
  binding:
    platform: local
    format: parquet
    location:
      path: runtime/out/plots.parquet
  contract:
    schema:
    - {name: plot_id, type: string}
"""


def test_fluid_ship_runs_the_legacy_build_of_a_bundle(tmp_path: Path):
    # Stages 6 and 7 read the bundle: they used to find no build, run nothing and exit 0.
    (tmp_path / "contract.fluid.yaml").write_text(_PLOTS, encoding="utf-8")

    code, out = _ship(tmp_path, "--apply-mode", "amend-and-build", "--stage", "1-7", "--yes")

    assert code == 0, out
    assert "No builds defined" not in out, out
    written = tmp_path / "runtime" / "out" / "plots.parquet"
    assert written.exists(), out
    rows = duckdb.connect().execute(f"SELECT plot_id FROM '{written}'").fetchall()
    assert rows == [("P-1",)]


_LEGACY_DBT = """\
fluidVersion: "0.7.5"
kind: DataProduct
id: example.garden_orders_dbt
name: Garden orders
domain: garden
metadata:
  layer: Silver
  owner: {team: greenhouse-team}
build:
  id: transform
  pattern: hybrid-reference
  engine: dbt-duckdb
  repository: ./dbt
  properties:
    model: orders
  execution:
    trigger: {type: manual}
    runtime: {platform: local}
  outputs: [orders]
exposes:
  - exposeId: orders
    kind: table
    binding:
      platform: local
      format: parquet
      location: {path: ./out/orders.parquet}
    contract:
      schema:
        - {name: id, type: INTEGER, required: true}
"""


def test_a_legacy_dbt_build_is_packed_and_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    # Plan and apply now read the legacy build from a bundle, so its project must be in it.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dbt" / "models").mkdir(parents=True)
    (tmp_path / "dbt" / "dbt_project.yml").write_text("name: g\nversion: '1'\nprofile: g\n")
    (tmp_path / "dbt" / "models" / "orders.sql").write_text("select 1 as id\n")
    (tmp_path / "contract.fluid.yaml").write_text(_LEGACY_DBT, encoding="utf-8")
    assert main(["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"]) == 0
    with tarfile.open("b.tgz", "r:gz") as tar:
        names = tar.getnames()
        bundled_contract = tar.extractfile("contract.resolved.yaml").read().decode()
    capsys.readouterr()

    _code, report = _json(capsys, "b.tgz")
    planned = main(["plan", "b.tgz", "--mode", "amend-and-build", "--out", "plan.json"])
    capsys.readouterr()

    assert "sources/dbt/transform/models/orders.sql" in names
    assert bundled_contract.startswith("build:") or "\nbuild:" in bundled_contract  # as authored
    assert [r["code"] for r in report["issues"] if r["validator"] == "dbt"] == ["DBT-PROJECT-BOUND"]
    assert planned == 0
    bound = json.loads(Path("plan.json").read_text("utf-8"))["dbtProjects"]["transform"]
    assert "unbound" not in bound and "models/orders.sql" in bound["files"], bound


# ── a check added to one path only ───────────────────────────────────────────────────────


def _called_with(function: Callable[..., Any], *names: str) -> Set[str]:
    """What ``function`` calls with one of the variables ``names`` as an argument."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        values = [*node.args, *(keyword.value for keyword in node.keywords)]
        if any(isinstance(value, ast.Name) and value.id in names for value in values):
            callee = node.func
            found.add(callee.attr if isinstance(callee, ast.Attribute) else callee.id)
    return found


def _calls(function: Callable[..., Any]) -> List[ast.Call]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def _added_itself(function: Callable[..., Any]) -> Set[str]:
    """The events of the findings ``function`` adds inline, not through a check it calls."""
    events = set()
    for node in _calls(function):
        callee = node.func
        if not isinstance(callee, ast.Attribute):
            continue
        if callee.attr in {"add_error", "add_warning", "add_note"}:
            event = next((k.value for k in node.keywords if k.arg == "event"), None)
            events.add(event.value if isinstance(event, ast.Constant) else "?")
    return events


def test_validate_contract_checks_only_through_the_schema_step_and_the_shared_checks():
    # A check written into validate_contract itself would not reach a bundle: add it to
    # check_whole_contract instead.
    of_itself = {
        node.func.attr
        for node in _calls(FluidSchemaManager.validate_contract)
        if isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "self"
    }
    assert of_itself == {
        "detect_version",
        "get_schema",
        "_validate_with_jsonschema",
        "check_whole_contract",
        "_validate_basic",
    }
    assert _called_with(FluidSchemaManager.validate_contract, "result") == {
        "_validate_with_jsonschema",
        "check_whole_contract",
        "_validate_basic",
    }
    # What it adds inline is about reading the schema, not about the contract's content.
    assert _added_itself(FluidSchemaManager.validate_contract) == {
        "contract_schema_required",
        "invalid_schema_version",
        "schema_not_available",
        "validation_error",
        "contract_version_unsupported",
    }


def test_the_contract_file_path_adds_no_finding_of_its_own():
    # An overlay warning reaches a bundle through what ``fluid bundle`` recorded.
    assert _added_itself(validate_mod._add_overlay_warnings) == {
        "contract_overlay",
        "contract_overlay_missing",
    }
    assert _added_itself(validate_mod.run) == set()
    assert _added_itself(validate_mod._check_contract) == set()
    assert _added_itself(validate_mod._validate_with_version_fallback) == set()
    assert _added_itself(validate_mod._validate_contract_for_version) == set()


def test_the_bundle_path_calls_every_check_the_contract_file_path_calls():
    on_file = set()
    for function in (
        validate_mod.run,
        validate_mod._check_contract,
        validate_mod._validate_with_version_fallback,
        validate_mod._validate_contract_for_version,
    ):
        on_file |= _called_with(
            function, "contract", "target_version", "validation_result", "result"
        )
    not_checks = {
        "_check_contract",  # walked above
        "_validate_with_version_fallback",  # walked above
        "_validate_contract_for_version",  # walked above
        "_find_previous_compatible_version",  # picks the schema to retry with
        "validate_contract",  # a bundle: its own schema step, then check_whole_contract
        "_add_overlay_warnings",  # a bundle: what fluid bundle recorded
        "_show_schema_info",
        "_output_results",
    }
    on_bundle = _called_with(
        validate_mod._bundle_contract_rule_issues, "contract", "target_version", "result"
    )

    checks = on_file - not_checks - set(dir(builtins))
    # The names this guard stands on: a rename must not leave it comparing nothing.
    assert {
        "_reject_pre_07_contract",
        "_validate_version_constraints",
        "_run_contract_rules",
        "_run_plugin_checks",
    } <= checks, checks
    assert checks <= on_bundle, f"not run on a bundle: {sorted(checks - on_bundle)}"
    assert "check_whole_contract" in on_bundle
