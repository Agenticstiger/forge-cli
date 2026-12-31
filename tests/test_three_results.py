# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The three results of ``fluid validate`` for a contract of FLUID 0.8: not valid, not
consistent, and advice. The cases of the specification say which problem and which advice each
contract gets, and where."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build import loader
from fluid_build._spec_results import listed
from fluid_build.cli import main
from fluid_build.cli._common import CLIError
from fluid_build.cli.plan import _gate_contract_for_plan_or_apply
from fluid_build.cli.validate import _spec_only_result
from fluid_build.schema_manager import FluidSchemaManager

PREVIEW = "0.8.0-preview.1"
CASES = Path(__file__).parent / "fixtures" / f"fluid-{PREVIEW}"
FILES = sorted(path.stem for path in CASES.glob("*.json"))
_ARGS = SimpleNamespace(schema_version=None, min_version=None, max_version=None)
SECRET = "hunter2-not-a-real-value"  # pragma: allowlist secret


def _cases(group: str) -> List[Dict[str, Any]]:
    return json.loads((CASES / f"{group}.json").read_text(encoding="utf-8"))["cases"]


def _pairs(found: List[Dict[str, str]], name: str) -> List[Tuple[str, str]]:
    return sorted((item["pointer"], item[name]) for item in found)


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


@pytest.mark.parametrize("group", FILES)
def test_the_problems_and_the_advice_are_those_of_the_specification(
    group: str, manager: FluidSchemaManager
) -> None:
    wrong = []
    for case in _cases(group):
        if not case["valid"]:
            continue
        found = listed(_spec_only_result(copy.deepcopy(case["contract"]), _ARGS, manager, None))
        problems = _pairs(found.get("consistency", []), "rule")
        if problems != _pairs(case.get("problems", []), "rule"):
            wrong.append((case["description"], "consistency", problems))
        # A case without ``advice`` does not say which it gets.
        advice = _pairs(found.get("advice", []), "id")
        if "advice" in case and advice != _pairs(case["advice"], "id"):
            wrong.append((case["description"], "advice", advice))
    assert wrong == []


def _contract(version: str = PREVIEW, **top: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.orders",
        "name": "Garden shop orders",
        "metadata": {"owner": {"team": "shop"}, "layer": "Bronze"},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/orders.parquet"},
                },
                "contract": {"schema": [{"name": "order_id", "type": "string"}]},
            }
        ],
        **top,
    }


def _build(**changes: Any) -> Dict[str, Any]:
    return {
        "id": "load",
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": "SELECT 1 AS order_id"},
        "outputs": ["orders"],
        **changes,
    }


def _typo() -> Dict[str, Any]:
    """A contract with one advice: a misspelled name at a place no command of forge acts on."""
    return _contract(sovereignty={"jurisdiction": "EU", "regulatoryFramework": ["GDRP"]})


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """``fluid validate`` of a contract, in process: ``(exit code, stdout)``."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".fluid").mkdir()

    def invoke(contract: Dict[str, Any], *args: str) -> Tuple[int, str]:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        capsys.readouterr()
        code = main(["validate", str(path), "--offline", *args])
        return code, capsys.readouterr().out

    return invoke


def _json(run: Any, contract: Dict[str, Any], *args: str) -> Tuple[int, Dict[str, Any]]:
    code, out = run(contract, "--format", "json", *args)
    return code, json.loads(out[out.index("{") :])


@pytest.mark.parametrize("flags", [(), ("--spec-only",)], ids=["full", "spec-only"])
def test_a_build_that_names_no_output_is_not_consistent(run, flags) -> None:
    contract = _contract(builds=[_build(outputs=["orderz"])])

    code, doc = _json(run, contract, *flags)

    assert code == 1 and doc["valid"] is False
    assert [(c["pointer"], c["rule"]) for c in doc["consistency"]] == [
        ("/builds/0/outputs/0", "build-output")
    ]
    assert doc["consistency"][0]["message"] in doc["errors"]
    issue = next(i for i in doc["issues"] if i["code"] == "ERR_CONTRACT_INCONSISTENT")
    assert issue["severity"] == "error" and "orderz" in issue["message"]


@pytest.mark.parametrize("flags", [(), ("--spec-only",)], ids=["full", "spec-only"])
def test_the_id_of_build_is_seen_beside_builds(run, flags) -> None:
    """The loader drops ``build`` beside ``builds``; not when a rule of FLUID is about it."""
    contract = _contract(build=_build(), builds=[_build()])

    code, doc = _json(run, contract, *flags)

    assert code == 1
    assert [(c["pointer"], c["rule"]) for c in doc["consistency"]] == [("/builds/0/id", "build-id")]


def test_a_repeated_output_is_said_once(run) -> None:
    contract = _contract()
    contract["exposes"].append(copy.deepcopy(contract["exposes"][0]))

    _, doc = _json(run, contract)

    at = [i for i in doc["issues"] if i["pointer"] == "/exposes/1/exposeId"]
    assert [i["code"] for i in at] == ["ERR_CONTRACT_INCONSISTENT"]


@pytest.mark.parametrize("flags", [(), ("--strict",), ("--spec-only",)])
def test_advice_never_makes_a_contract_invalid(run, flags) -> None:
    code, doc = _json(run, _typo(), *flags)

    assert doc["valid"] is True, doc["errors"]
    assert code == 0, doc
    assert [(a["pointer"], a["id"]) for a in doc["advice"]] == [
        ("/sovereignty/regulatoryFramework/0", "unknown-name")
    ]
    message = doc["advice"][0]["message"]
    assert "Did you mean 'GDPR'?" in message
    assert message in doc["notes"]
    assert "consistency" not in doc


def _with_a_secret() -> Dict[str, Any]:
    """A case of the specification with a secret written into it, and ``SECRET`` as its value."""
    for case in _cases("advice-rules"):
        found = [a for a in case.get("advice", []) if a["id"] == "secret-in-contract"]
        if found:
            contract = copy.deepcopy(case["contract"])
            *steps, last = found[0]["pointer"].split("/")[1:]
            node: Any = contract
            for step in steps:
                node = node[int(step)] if isinstance(node, list) else node[step]
            node[last] = SECRET
            return contract
    raise AssertionError("the specification has no case with a secret")


def test_advice_does_not_repeat_what_the_contract_says(run) -> None:
    contract = _with_a_secret()

    for flags in ((), ("--format", "json"), ("--spec-only",)):
        _, out = run(contract, *flags)
        assert "does not carry a secret" in out
        assert SECRET not in out


def _with_a_password(version: str = PREVIEW) -> Dict[str, Any]:
    source = {
        "kind": "postgres",
        "mode": "full_refresh",
        "connection": {"host": "db.garden.test", "user": "shop", "password": SECRET},
    }
    build = {
        "id": "load",
        "pattern": "acquisition",
        "engine": "duckdb",
        "outputs": ["orders"],
        "properties": {"source": source, "sink": {"format": "parquet"}},
    }
    return _contract(version, builds=[build])


@pytest.mark.parametrize("flags", [(), ("--spec-only",), ("--strict",)])
def test_validate_shows_a_password_in_the_connection_as_advice(run, flags) -> None:
    code, out = run(_with_a_password(), *flags)

    assert code == 0, out
    assert "Advice:" in out
    said = " ".join(out.split())
    assert "Name it with secretRef" in said and "properties.source.connection.password" in said
    assert "<redacted>" not in out and SECRET not in out


def test_every_command_that_acts_warns_of_it_once(run, capsys: pytest.CaptureFixture[str]) -> None:
    run(_with_a_password())
    for command in (
        ["plan", "contract.fluid.yaml", "--out", "runtime/plan.json"],
        ["generate", "artifacts", "contract.fluid.yaml", "--out", "dist"],
        ["generate", "schedule", "contract.fluid.yaml", "--scheduler", "airflow", "--out", "dags"],
        ["apply", "contract.fluid.yaml", "--mode", "dry-run"],
        ["publish", "contract.fluid.yaml", "--target", "datahub", "--dry-run"],
    ):
        loader._NOTED_OVERLAY_MERGE_WARNINGS.clear()
        capsys.readouterr()
        code = main(command)
        said = " ".join("".join(capsys.readouterr()).split())
        warnings = said.count("Advice on 'garden.orders': This secret does not stand")
        assert warnings == 1, f"{command[:2]} (exit {code}): {said[-1500:]}"
        assert SECRET not in said, command[:2]


def test_the_warning_changes_no_exit_code(run, capsys: pytest.CaptureFixture[str]) -> None:
    codes = []
    for password in (True, False):
        contract = _with_a_password()
        if not password:
            del contract["builds"][0]["properties"]["source"]["connection"]["password"]
        run(contract)
        loader._NOTED_OVERLAY_MERGE_WARNINGS.clear()
        codes.append(main(["plan", "contract.fluid.yaml", "--out", "runtime/plan.json"]))
        assert ("secretRef" in "".join(capsys.readouterr())) is password
    assert codes[0] == codes[1]


def test_the_text_shows_the_three_apart(run) -> None:
    broken = _typo()
    broken["builds"] = [_build(outputs=["orderz"])]

    code, out = run(broken)

    assert code == 1
    assert "Not consistent FLUID contract" in out
    assert "Not Consistent:" in out and "Advice:" in out
    assert "Validation Errors:" not in out
    assert out.index("Not Consistent:") < out.index("orderz") < out.index("Advice:")


def test_a_contract_that_only_forge_refuses_is_called_valid_fluid(run) -> None:
    """FLUID 0.8 takes any name. "Invalid FLUID contract" was wrong for one Forge cannot run."""
    contract = _contract()
    contract["exposes"][0]["binding"]["platform"] = "garden-cloud"

    code, out = run(contract)

    assert code == 1
    assert (
        "❌ This data-product-forge cannot run the contract (1 error(s)). It is valid FLUID "
        "0.8.0-preview.1." in " ".join(out.split())
    )
    # What a passed run prints, and what people and scripts look for.
    assert "Valid FLUID contract" not in out and "garden-cloud" in out
    assert run(contract, "--spec-only")[0] == 0


@pytest.mark.parametrize(
    ("version", "broken"),
    [
        ("0.8.0-preview.1", {"surprise": True}),
        ("0.8.0-preview.1", {"surprise": True, "platform": "garden-cloud"}),
        ("0.7.7", {"platform": "garden-cloud"}),
    ],
)
def test_a_contract_the_schema_refuses_is_called_invalid(run, version, broken) -> None:
    contract = _contract(version)
    if "platform" in broken:
        contract["exposes"][0]["binding"]["platform"] = broken["platform"]
    if "surprise" in broken:
        contract["surprise"] = True

    code, out = run(contract)

    assert code == 1
    assert "❌ Invalid FLUID contract" in out and "It is valid FLUID" not in out


def test_not_valid_stays_the_schemas_result(run) -> None:
    contract = _typo()
    contract["surprise"] = True

    code, doc = _json(run, contract)

    assert code == 1
    assert "consistency" not in doc and "advice" not in doc
    assert any(i["code"].startswith("ERR_CONTRACT_SCHEMA_") for i in doc["issues"])


def test_a_contract_of_0_7_gets_neither(run) -> None:
    contract = _contract("0.7.6", builds=[_build(outputs=["orderz"])])

    code, doc = _json(run, contract)

    assert code == 0, doc
    assert "consistency" not in doc and "advice" not in doc


def test_plan_and_apply_refuse_a_contract_that_is_not_consistent() -> None:
    contract = _contract(builds=[_build(outputs=["orderz"])])

    for command in ("plan", "apply", "generate iac"):
        with pytest.raises(CLIError) as stopped:
            _gate_contract_for_plan_or_apply(
                copy.deepcopy(contract), logging.getLogger(__name__), command=command
            )
        assert "not consistent" in " ".join(stopped.value.context["errors"])


def test_a_bundle_reports_both(tmp_path: Path, run, capsys: pytest.CaptureFixture[str]) -> None:
    contract = _typo()
    contract["builds"] = [_build(outputs=["orderz"])]
    run(contract)
    assert main(["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "b.tgz"]) == 0
    capsys.readouterr()

    code = main(["validate", "b.tgz", "--format", "json"])
    out = capsys.readouterr().out
    rows = json.loads(out[out.index("{") :])["issues"]

    assert code == 1
    found = {(row.get("rule"), row["severity"]) for row in rows}
    assert ("ERR_CONTRACT_INCONSISTENT", "error") in found
    assert ("ERR_CONTRACT_ADVICE", "info") in found
