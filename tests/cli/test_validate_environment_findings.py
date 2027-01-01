# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` tells the environment from the contract (issue 1471).

A service that holds only the text of a contract has no SQL warehouse in its
environment and no dbt project beside the file. Neither is an error of the
contract: ``fluid validate`` warns, and ``fluid plan``, ``fluid apply`` and
``fluid generate iac`` refuse as before.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

ENVIRONMENT = "ERR_CONTRACT_DATABRICKS_ENVIRONMENT"
NOT_CHECKED = "ERR_CONTRACT_DBT_PROJECT_NOT_CHECKED"
BINDING = "ERR_CONTRACT_DATABRICKS_BINDING"

#: The contract of the issue.
CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "gold.sample.orders_summary_v1",
    "name": "Orders Summary",
    "metadata": {"owner": {"team": "sample-team"}},
    "builds": [
        {
            "id": "orders-summary-dbt",
            "pattern": "hybrid-reference",
            "engine": "dbt",
            "repository": "./dbt",
            "properties": {"model": "orders_summary"},
            "execution": {"runtime": {"platform": "databricks"}},
        }
    ],
    "exposes": [
        {
            "exposeId": "orders_summary",
            "kind": "table",
            "binding": {
                "platform": "databricks",
                "format": "delta_table",
                "location": {"database": "main", "schema": "sample", "table": "orders_summary"},
            },
            "contract": {"schema": [{"name": "order_id", "type": "STRING", "required": True}]},
        }
    ],
}


def _changed(**build: Any) -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    contract["builds"][0].update(build)
    return contract


def _expiring(period: str) -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    contract["exposes"][0]["lifecycle"] = {"retention": period, "expire": True}
    contract["builds"][0]["outputs"] = ["orders_summary"]
    return contract


@pytest.fixture
def fluid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    """``fluid <words> contract.fluid.yaml <args>``, in-process, with no Databricks
    environment: ``(exit code, output)``."""
    import os

    from fluid_build.cli import main
    from fluid_build.credentials.dotenv_store import DOTENV_SWITCH

    for name in list(os.environ):
        if name.startswith(("DATABRICKS_", "FLUID_DATABRICKS_")) or name == DOTENV_SWITCH:
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")  # the workspace boundary

    def invoke(contract: Dict[str, Any], *words: str, args: Tuple[str, ...] = ()) -> Any:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        capsys.readouterr()
        try:
            code = main([*words, str(path), *args])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    return invoke


def _validate(fluid, contract: Dict[str, Any], *args: str) -> Tuple[int, Dict[str, Any]]:
    code, out = fluid(contract, "validate", args=("--offline", "--format", "json", *args))
    return code, json.JSONDecoder().raw_decode(out[out.index("{") :])[0]


def _issues(doc: Dict[str, Any], code: str) -> List[Dict[str, Any]]:
    return [issue for issue in doc.get("issues", []) if issue["code"] == code]


def test_the_contract_alone_is_valid_with_two_warnings(fluid) -> None:
    code, doc = _validate(fluid, CONTRACT)

    assert (code, doc["valid"]) == (0, True), doc
    assert not _issues(doc, BINDING)
    (environment,) = _issues(doc, ENVIRONMENT)
    (project,) = _issues(doc, NOT_CHECKED)
    for issue, pointer in ((environment, "/exposes"), (project, "/builds/0")):
        assert issue["severity"] == "warning"
        assert issue["pointer"] == pointer
        assert issue["fix"]
        assert "fluid plan" in issue["message"] and "fluid apply" in issue["message"]
    assert "DATABRICKS_WAREHOUSE_ID" in environment["message"]
    assert "./dbt" in project["message"]


def test_the_text_output_says_what_was_not_checked(fluid) -> None:
    code, out = fluid(CONTRACT, "validate", args=("--offline",))

    assert code == 0, out
    text = " ".join(out.split())
    assert "Not checked here: what the environment of the apply holds" in text
    assert "Not checked here: the dbt project, which is not beside the contract" in text
    assert BINDING not in out


def test_strict_still_fails_on_both(fluid) -> None:
    code, doc = _validate(fluid, CONTRACT, "--strict")

    assert code == 1, doc
    assert _issues(doc, ENVIRONMENT) and _issues(doc, NOT_CHECKED)


def test_a_run_as_the_operator_does_not_list_is_a_warning(fluid) -> None:
    account = "abcdef01-2345-6789-abcd-ef0123456789"
    contract = _changed(
        execution={"runtime": {"platform": "databricks", "serviceAccount": account}}
    )

    code, doc = _validate(fluid, contract)

    assert code == 0, doc
    messages = " ".join(issue["message"] for issue in _issues(doc, ENVIRONMENT))
    assert "FLUID_DATABRICKS_RUN_AS_ALLOWLIST" in messages


def test_a_folder_without_dbt_project_yml_is_an_error(fluid, tmp_path: Path) -> None:
    (tmp_path / "dbt").mkdir()

    code, doc = _validate(fluid, CONTRACT)

    assert code == 1, doc
    assert [issue["severity"] for issue in _issues(doc, BINDING)] == ["error"]
    assert not _issues(doc, NOT_CHECKED)
    assert _issues(doc, ENVIRONMENT)


@pytest.mark.parametrize("expire", [False, True], ids=["plain", "expire"])
def test_a_path_that_leaves_the_workspace_is_an_error(fluid, expire: bool) -> None:
    contract = _expiring("P365D") if expire else copy.deepcopy(CONTRACT)
    contract["builds"][0]["repository"] = "../elsewhere"

    code, doc = _validate(fluid, contract)

    assert code == 1, doc
    assert _issues(doc, BINDING)
    assert not _issues(doc, NOT_CHECKED)
    assert _issues(doc, ENVIRONMENT)


def test_a_binding_error_beside_both_warnings_is_still_an_error(fluid) -> None:
    contract = copy.deepcopy(CONTRACT)
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "other"
    second["binding"]["location"] = {"catalog": "main", "schema": "sample", "table": "other"}
    contract["exposes"].append(second)

    code, doc = _validate(fluid, contract)

    assert (code, doc["valid"]) == (1, False), doc
    assert _issues(doc, BINDING)
    assert _issues(doc, ENVIRONMENT) and _issues(doc, NOT_CHECKED)


@pytest.mark.parametrize("period", ["P365D", "P1D"])
def test_expire_with_an_absent_project_is_no_error(fluid, period: str) -> None:
    # P1D is shorter than Delta's default history: only the unread model could say otherwise.
    code, doc = _validate(fluid, _expiring(period))

    assert code == 0, doc
    assert _issues(doc, NOT_CHECKED)


@pytest.mark.parametrize("words", [("plan",), ("generate", "iac")], ids=["plan", "iac"])
def test_plan_and_generate_iac_still_refuse_an_absent_project(
    fluid, words: Tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "0123456789abcdef")

    code, out = fluid(CONTRACT, *words)

    assert code == 1, out
    assert "databricks-job-project-absent" in out


def test_the_default_answer_for_diff_is_as_before_and_the_refusals_are_there_to_ask(
    fluid, tmp_path: Path
) -> None:
    """``fluid diff`` reads ``errors`` alone, so both stay errors there."""
    from fluid_build.iac.providers.databricks import validate_databricks_binding
    from fluid_build.iac.source import contract_source

    refused: List[Any] = []
    with contract_source(str(tmp_path / "contract.fluid.yaml")):
        errors, _warnings = validate_databricks_binding(CONTRACT, {}, refused=refused)

    assert sorted(refusal.kind for refusal in refused) == [
        "databricks-job-project-absent",
        "databricks-warehouse-unset",
    ]
    assert len(errors) == 2


@pytest.mark.parametrize("operation", ["generate", "plan", "apply", "ship"])
def test_the_report_before_an_apply_calls_both_unsupported(fluid, operation: str) -> None:
    code, out = fluid(CONTRACT, "doctor", "--contract", args=("--operation", operation, "--json"))
    report = json.JSONDecoder().raw_decode(out[out.index("{") :])[0]
    found = [c for c in report["capabilities"] if c["area"] == "databricks-binding"]
    assert code == 1
    assert [c["class"] for c in found] == ["unsupported", "unsupported"], found


def test_the_report_before_validate_says_what_validate_says(fluid) -> None:
    code, out = fluid(CONTRACT, "doctor", "--contract", args=("--operation", "validate", "--json"))
    report = json.JSONDecoder().raw_decode(out[out.index("{") :])[0]
    areas = {c["area"]: c["class"] for c in report["capabilities"]}
    assert code == 0, report
    assert areas["databricks-environment"] == "requires-live-proof"
    assert areas["dbt-project-not-checked"] == "requires-live-proof"
