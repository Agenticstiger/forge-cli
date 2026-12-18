# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Schedule Planning for AWS Provider.

Maps FLUID ``orchestration`` to AWS resources, where AWS is the right place to run it.

- ``engine: airflow`` or ``mwaa`` with a schedule plans an MWAA environment.
- ``engine: dagster``, ``prefect``, ``kubeflow`` or ``custom`` with a schedule plans nothing
  on AWS: that engine's own scheduler runs it (``fluid generate schedule``).
- Anything else that asks AWS to run the product on a schedule or event is refused:
  forge deploys nothing on AWS that runs a product's builds, so a generated schedule
  would fire and do nothing.
"""

import logging
from typing import Any, Dict, List, Optional

from fluid_build._errors import AwsScheduleRunsNoBuildError
from fluid_build.attribution.keys import tags_for

from ..util.names import MWAA_ENVIRONMENT_NAME, bounded_aws_name

logger = logging.getLogger(__name__)

#: Engines whose own scheduler reads ``orchestration.schedule``: AWS plans nothing for them.
_EXTERNAL_SCHEDULER_ENGINES = ("dagster", "prefect", "kubeflow", "custom")
_MWAA_ENGINES = ("airflow", "mwaa")


def _engine(orchestration: Dict[str, Any]) -> str:
    raw = orchestration.get("engine")
    return str(raw).strip().lower() if raw else ""


def plans_on_aws(orchestration: Dict[str, Any]) -> bool:
    """Whether AWS plans anything for ``orchestration``: an MWAA environment for an airflow
    schedule, or the actions its tasks name. A schedule another engine runs plans nothing."""
    if orchestration.get("tasks"):
        return True
    return bool(orchestration.get("schedule")) and _engine(orchestration) in _MWAA_ENGINES


def refuse_schedule_without_build(orchestration: Dict[str, Any]) -> None:
    """Raise :class:`AwsScheduleRunsNoBuildError` when AWS is asked to run the product.

    Covers a schedule with engine none, unset or any engine that is not named above,
    any ``orchestration.triggers`` and ``orchestration.engine: step-functions``.
    """
    raw_engine = orchestration.get("engine")
    engine = _engine(orchestration)
    findings: List[str] = []
    if engine == "step-functions":
        findings.append("orchestration.engine: step-functions")
    if orchestration.get("triggers"):
        findings.append("orchestration.triggers")
    if (
        orchestration.get("schedule")
        and engine not in _MWAA_ENGINES
        and engine not in _EXTERNAL_SCHEDULER_ENGINES
        and engine != "step-functions"
    ):
        findings.append("orchestration.schedule")
    if findings:
        raise AwsScheduleRunsNoBuildError.for_orchestration(
            findings=findings, engine=str(raw_engine) if raw_engine else None
        )


class SchedulePlanner:
    """Plans the scheduling resources AWS hosts for a contract (an MWAA environment)."""

    def __init__(self, account_id: str, region: str, logger: Optional[logging.Logger] = None):
        self.account_id = account_id
        self.region = region
        self.logger = logger or logging.getLogger(__name__)

    def plan_schedule_actions(self, contract: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Generate AWS scheduling actions, or raise when AWS cannot run the product.

        Raises:
            AwsScheduleRunsNoBuildError: see :func:`refuse_schedule_without_build`.
        """
        orchestration = contract.get("orchestration") or {}
        if not orchestration:
            return []

        refuse_schedule_without_build(orchestration)

        if not orchestration.get("schedule"):
            return []

        engine = _engine(orchestration)
        if engine in _MWAA_ENGINES:
            actions = self._plan_mwaa_schedule(contract, orchestration)
            self.logger.info(f"Planned {len(actions)} scheduling actions")
            return actions

        self.logger.info(
            "orchestration.schedule runs in the %s scheduler; no AWS schedule resources planned",
            engine,
        )
        return []

    def _plan_mwaa_schedule(
        self, contract: Dict[str, Any], orchestration: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """
        Plan MWAA (Managed Airflow) scheduling.

        Note: MWAA DAGs are deployed separately via S3, but we can
        create the MWAA environment and supporting infrastructure.
        """
        actions = []

        contract_id = contract.get("id", "unknown")
        environment_name = bounded_aws_name(f"mwaa-{contract_id}", MWAA_ENVIRONMENT_NAME)

        # Check if MWAA environment already specified
        mwaa_config = orchestration.get("mwaa", {})
        if "environmentName" in mwaa_config:
            environment_name = mwaa_config["environmentName"]

        # 1. Ensure MWAA environment exists
        actions.append(
            {
                "id": f"mwaa_environment_{contract_id}",
                "op": "mwaa.ensure_environment",
                "environment_name": environment_name,
                "region": self.region,
                "airflow_version": mwaa_config.get("airflowVersion", "2.8.1"),
                "environment_class": mwaa_config.get("environmentClass", "mw1.small"),
                "dag_s3_path": mwaa_config.get("dagS3Path", f"s3://mwaa-{self.account_id}/dags/"),
                "execution_role_arn": mwaa_config.get("executionRoleArn"),
                "source_bucket_arn": mwaa_config.get("sourceBucketArn"),
                "schedulers": mwaa_config.get("schedulers", 2),
                "max_workers": mwaa_config.get("maxWorkers", 10),
                "min_workers": mwaa_config.get("minWorkers", 1),
                "tags": self._get_schedule_tags(contract),
            }
        )

        # 2. The actual DAG file will be rendered by schedulers/airflow
        # and uploaded to S3 separately

        self.logger.info(f"Planned MWAA environment: {environment_name}")
        return actions

    def _get_schedule_tags(self, contract: Dict[str, Any]) -> Dict[str, str]:
        """Get tags for scheduling resources."""
        return {
            **tags_for("aws", contract),
            "fluid:contract_name": contract.get("name", "unknown"),
            "fluid:component": "scheduling",
            "fluid:managed_by": "fluid-forge",
        }


def plan_schedule_actions(
    contract: Dict[str, Any], account_id: str, region: str, logger: Optional[logging.Logger] = None
) -> List[Dict[str, Any]]:
    """
    Convenience function to plan scheduling actions.

    Args:
        contract: FLUID contract with orchestration section
        account_id: AWS account ID
        region: AWS region
        logger: Optional logger

    Returns:
        List of AWS scheduling actions
    """
    planner = SchedulePlanner(account_id, region, logger)
    return planner.plan_schedule_actions(contract)
