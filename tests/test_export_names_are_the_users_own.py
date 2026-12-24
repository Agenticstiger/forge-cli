# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Exported pipeline code names only places that the contract or the settings name."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.providers.aws.provider import AwsProvider
from fluid_build.providers.base import ProviderError

pytestmark = pytest.mark.unit

ACCOUNT = "123456789012"
ENGINES = ("airflow", "dagster", "prefect")


def _export(tmp_path: Path, engine: str, **params: Any) -> ast.Module:
    """The exported file, parsed. ``compile`` also refuses what ``ast.parse`` lets pass."""
    task: Dict[str, Any] = {
        "taskId": "daily_report",
        "type": "provider_action",
        "action": "aws.athena.execute_query",
        "params": {"query": "SELECT 1", **params},
    }
    contract = {
        "id": "garden.readings",
        "name": "Readings",
        "orchestration": {"schedule": "0 2 * * *", "tasks": [task]},
    }
    provider = AwsProvider(account_id=ACCOUNT, region="eu-west-1")
    source = Path(provider.export(contract, engine=engine, output_dir=str(tmp_path))).read_text(
        encoding="utf-8"
    )
    compile(source, "exported.py", "exec")
    return ast.parse(source)


def _results(tree: ast.Module) -> List[Dict[str, Any]]:
    """Each ``ResultConfiguration`` a query is started with, by its literal keys."""
    found = []
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        given = {word.arg: word.value for word in call.keywords}
        if "ResultConfiguration" in given:
            found.append(ast.literal_eval(given["ResultConfiguration"]))
        elif "output_location" in given:  # AthenaOperator puts it into the result configuration
            extra = given.get("result_configuration")
            found.append(
                {
                    "OutputLocation": ast.literal_eval(given["output_location"]),
                    **(ast.literal_eval(extra) if extra is not None else {}),
                }
            )
    return found


@pytest.mark.parametrize("spelling", ["output_location", "outputLocation"])
@pytest.mark.parametrize("engine", ENGINES)
def test_query_results_go_where_the_contract_says(
    tmp_path: Path, engine: str, spelling: str
) -> None:
    """Its bucket may rightly be in another account, so no owner is expected of it."""
    tree = _export(tmp_path, engine, **{spelling: "s3://garden-results/daily/"})
    assert _results(tree) == [{"OutputLocation": "s3://garden-results/daily/"}]


@pytest.mark.parametrize("unset", [{}, {"output_location": None}, {"outputLocation": ""}])
@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_without_a_place_for_the_results_the_export_stops(
    tmp_path: Path, engine: str, unset: Dict[str, Any]
) -> None:
    with pytest.raises(ProviderError) as refused:
        _export(tmp_path, engine, **unset)
    message = str(refused.value)
    assert "'daily_report'" in message and "params.output_location" in message
    assert not list(tmp_path.iterdir()), "nothing is written"


def test_the_accounts_default_bucket_must_belong_to_the_account(tmp_path: Path) -> None:
    """Neither forge nor the query creates it."""
    assert _results(_export(tmp_path, "airflow")) == [
        {
            "OutputLocation": f"s3://aws-athena-query-results-{ACCOUNT}-eu-west-1/",
            "ExpectedBucketOwner": ACCOUNT,
        }
    ]


@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_a_task_with_empty_params_is_refused_the_same_way(tmp_path: Path, engine: str) -> None:
    contract = {
        "id": "garden.readings",
        "name": "Readings",
        "orchestration": {
            "tasks": [
                {
                    "taskId": "daily_report",
                    "type": "provider_action",
                    "action": "aws.athena.execute_query",
                    "params": None,
                }
            ]
        },
    }
    provider = AwsProvider(account_id=ACCOUNT, region="eu-west-1")
    with pytest.raises(ProviderError, match=r"params\.output_location"):
        provider.export(contract, engine=engine, output_dir=str(tmp_path))


@pytest.mark.parametrize("name", ["pipeline", "flow"])
def test_the_checked_in_example_uses_its_contracts_location(name: str) -> None:
    examples = Path(__file__).parents[1] / "examples" / "generated_dags"
    tree = ast.parse((examples / f"financial_analytics_{name}.py").read_text(encoding="utf-8"))
    [results] = _results(tree)
    assert results["OutputLocation"].endswith("/results/daily_summary/")


@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_a_location_with_quotes_and_braces_stays_text(tmp_path: Path, engine: str) -> None:
    place = "s3://garden/{__import__('os').getcwd()}/\"'\n/"
    assert _results(_export(tmp_path, engine, output_location=place)) == [{"OutputLocation": place}]
