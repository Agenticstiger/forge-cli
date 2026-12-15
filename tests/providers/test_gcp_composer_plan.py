# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Composer plan that cannot render its DAG is an error of the plan.

The plan renders a contract's ``orchestration.tasks`` into the DAG it deploys to a Composer
environment. The renderer refuses a task it cannot make an operator of (a ``bash`` or ``python``
task) and an action no emitter maps. The plan used to catch every error as "best-effort" and plan
the deployment with no content, and the apply that followed skipped the DAG and succeeded: the
product had a Composer environment and no DAG in it, and nothing said so.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

import pytest

from fluid_build.providers._plan_validation import PlanValidationError
from fluid_build.providers.gcp.plan.schedule import plan_schedule_actions

pytestmark = [pytest.mark.unit, pytest.mark.provider]

LOG = logging.getLogger("test.gcp_composer_plan")

TRIGGER = {
    "type": "schedule",
    "cron": "0 6 * * *",
    "properties": {
        "composer_environment": "orders-env",
        "dag_gcs_bucket": "europe-west1-orders-env-bucket",
    },
}


def _contract(tasks: List[Dict[str, Any]] | None) -> Dict[str, Any]:
    contract: Dict[str, Any] = {"id": "gold.orders", "name": "Orders", "provider": "gcp"}
    if tasks is not None:
        contract["orchestration"] = {"engine": "airflow", "schedule": "0 6 * * *", "tasks": tasks}
    return contract


def _plan(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
    return plan_schedule_actions(TRIGGER, contract, "garden-prj", "europe-west1", LOG)


GCP_ACTION = "gcp.bigquery.create_dataset"


def _action(task_id: str, action: str, **params: Any) -> Dict[str, Any]:
    return {"taskId": task_id, "type": "provider_action", "action": action, "params": params}


def test_a_rendered_dag_is_planned_with_its_content() -> None:
    contract = _contract([_action("ds", "gcp.bigquery.create_dataset", dataset_id="sales")])

    (deploy,) = _plan(contract)

    assert deploy["op"] == "composer.deploy_dag"
    assert "ds" in deploy["dag_content"]
    assert deploy["dag_bucket"] == "europe-west1-orders-env-bucket"


def test_a_task_the_renderer_refuses_fails_the_plan_and_names_it() -> None:
    contract = _contract(
        [
            _action("ds", "gcp.bigquery.create_dataset", dataset_id="sales"),
            {"taskId": "say_hello", "type": "bash", "params": {"command": "echo hello"}},
        ]
    )

    with pytest.raises(PlanValidationError) as refused:
        _plan(contract)

    text = str(refused.value)
    assert "orders-env" in text and "say_hello" in text and "bash" in text
    assert "no DAG" in text, "it says what would have happened"


def test_an_action_no_emitter_maps_fails_the_plan() -> None:
    contract = _contract([_action("odd", "gcp.nothing.exists")])

    with pytest.raises(PlanValidationError, match="odd"):
        _plan(contract)


@pytest.mark.parametrize(
    "task_id",
    [["a"], {"a": 1}],
    ids=["a-list", "a-mapping"],
)
def test_a_task_id_of_a_shape_the_renderer_cannot_read_fails_the_plan_too(task_id: Any) -> None:
    """The renderer raises a TypeError for it (an unhashable id): a refusal like any other."""
    contract = _contract([{"taskId": task_id, "type": "provider_action", "action": GCP_ACTION}])

    with pytest.raises(PlanValidationError, match="orders-env"):
        _plan(contract)


def test_a_contract_with_no_orchestration_tasks_plans_the_environment_and_no_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing is declared to render, so nothing is refused: the DAGs of such a product come from
    ``fluid generate schedule``, and the plan only names the environment."""
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        (deploy,) = _plan(_contract(None))

    assert deploy["dag_content"] is None
    assert "composer_dag_not_rendered" in caplog.text


def test_generate_iac_and_apply_do_not_take_the_refusal_for_an_unavailable_planner() -> None:
    """``native_actions`` swallows a planner that could not run (no credentials, no SDK) and
    re-raises one that ran and refused, by type: a plain error would have left the module with no
    DAG and exit 0."""
    from fluid_build.cli.generate_iac import _is_plan_validation_refusal
    from fluid_build.providers.gcp.provider import GcpProvider

    contract = _contract([{"taskId": "say_hello", "type": "bash", "params": {"command": "echo"}}])
    contract["execution"] = {"trigger": dict(TRIGGER)}

    provider = GcpProvider(project="garden-prj", region="europe-west1")
    with pytest.raises(Exception) as refused:
        provider.plan(contract)

    assert _is_plan_validation_refusal(refused.value)
    assert "say_hello" in str(refused.value)
