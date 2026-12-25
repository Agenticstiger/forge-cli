# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/aws/provider.py
"""
Production-grade AWS Provider for FLUID Build.

Implements comprehensive AWS integration across S3, Glue, Athena, Redshift,
EventBridge, Lambda, and more. Supports planning, idempotent application,
and rich error reporting with proper auth handling.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, Dict, List, NoReturn, Optional

from fluid_build.providers.base import (
    ApplyResult,
    BaseProvider,
    ProviderError,
)

from .plan.planner import plan_actions
from .util.auth import get_auth_report
from .util.circuit_breaker import CircuitBreakerOpenError, get_circuit_breaker
from .util.dependencies import order_actions_by_dependencies
from .util.logging import redact_dict
from .util.validation import ResourceValidator, validate_actions_strict


class AwsProvider(BaseProvider):
    """
    Production AWS provider with comprehensive service support.

    Features:
    - Complete S3 integration (buckets, lifecycle policies, versioning)
    - AWS Glue Data Catalog (databases, tables, crawlers)
    - Amazon Athena query execution
    - Amazon Redshift data warehousing
    - AWS Lambda function deployment
    - EventBridge scheduling and events
    - IAM policy compilation and binding
    - Comprehensive monitoring and error handling
    """

    name = "aws"

    @classmethod
    def get_provider_info(cls):
        from fluid_build.providers.base import ProviderMetadata

        return ProviderMetadata(
            name="aws",
            display_name="Amazon Web Services",
            description="Production AWS provider — S3, Glue, Athena, Redshift, Lambda, EventBridge, IAM",
            version="0.7.1",
            author="Agentics AI / DustLabs",
            supported_platforms=["aws", "s3", "redshift", "athena", "glue"],
            tags=["aws", "cloud", "s3", "glue", "athena", "redshift"],
        )

    def __init__(
        self,
        *,
        account_id: Optional[str] = None,
        region: Optional[str] = None,
        project: Optional[str] = None,  # Alias for account_id
        logger=None,
        **kwargs: Any,
    ) -> None:
        # Normalize account_id/project (for compatibility with GCP patterns)
        account_id = account_id or project

        # Import auth utilities to validate configuration early
        from .util.config import resolve_account_and_region

        self.account_id, self.region = resolve_account_and_region(account_id, region)

        super().__init__(project=account_id, region=self.region, logger=logger, **kwargs)

        from .util.sovereignty import shown_region

        self.info_kv(
            event="provider_initialized",
            provider="aws",
            account_id=self.account_id,
            region=shown_region(self.region),
        )

    def capabilities(self) -> Mapping[str, bool]:
        """Advertise comprehensive AWS provider capabilities."""
        return {
            "planning": True,
            "apply": True,
            "render": True,  # OPDS export support
            "graph": True,  # Resource dependency graphing
            "auth": True,  # Auth context reporting
        }

    # ── Rollback surface ────────────────────────────────────────────

    def restore_ddl(self, snapshot: Mapping[str, Any]) -> List[str]:
        """AWS rollback uses S3 prefix-copy semantics, not SQL DDL.

        Returns an empty list — the rollback CLI's S3 path handles the
        prefix copy directly via ``aws.s3.copy_prefix``. The empty
        list signals the rollback CLI to use the per-provider S3
        executor instead of running SQL. Redshift snapshots route to
        the dedicated :class:`RedshiftProvider` which does emit DDL.
        """
        return []

    def cleanup_backups(self, snapshots: List[Mapping[str, Any]]) -> None:
        """Delete S3 backup prefixes for aged-out snapshots."""
        if not snapshots:
            return
        try:
            import boto3  # type: ignore
        except Exception:  # pragma: no cover
            return
        s3 = boto3.client("s3")
        for snap in snapshots:
            loc = snap.get("location") or {}
            bucket = loc.get("database")  # bucket stored in ``database`` key
            backup_prefix = loc.get("backup_table") or snap.get("backup_name")
            if not (bucket and backup_prefix):
                continue
            try:
                paginator = s3.get_paginator("list_objects_v2")
                pages = paginator.paginate(Bucket=bucket, Prefix=f"{backup_prefix}/")
                for page in pages:
                    objects = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                    if objects:
                        s3.delete_objects(Bucket=bucket, Delete={"Objects": objects})
            except Exception as exc:  # noqa: BLE001
                self.warn_kv(
                    event="backup_cleanup_drop_failed",
                    location=f"s3://{bucket}/{backup_prefix}",
                    error=str(exc),
                )

    def plan(
        self,
        contract: Mapping[str, Any],
        *,
        mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Generate AWS actions from FLUID contract.

        ``mode`` is the apply-time mode (``replace`` /
        ``replace-and-build`` trigger pre-flight S3 prefix-copy backups).
        Converts contract specifications into concrete AWS resource
        operations: S3 buckets, Glue databases / tables / crawlers,
        Athena queries / workgroups, Redshift schemas, Lambda functions,
        EventBridge rules / schedules, IAM roles / policies.
        """
        # Imported here, not at module scope: this module is loaded by
        # ``fluid --help``, whose module count is budgeted.
        from fluid_build._errors import AwsScheduleRunsNoBuildError
        from fluid_build.providers._plan_validation import PlannerFailedError, PlanValidationError

        from .plan.schedule import refuse_schedule_without_build

        self.debug_kv(
            event="plan_started",
            contract_id=contract.get("id"),
            contract_name=contract.get("name"),
            mode=mode,
        )

        try:
            # Validate sovereignty constraints (FLUID 0.7.1). First, and with no
            # account needed: this is the only place AWS enforces jurisdiction.
            self._validate_sovereignty(contract)

            # Before the account is needed: a contract asking AWS to run the product on a
            # schedule or event is refused the same way with or without credentials.
            orchestration = contract.get("orchestration")
            if isinstance(orchestration, Mapping) and orchestration:
                refuse_schedule_without_build(orchestration)

            if not self.account_id:
                self._no_plan_without_account(contract)

            # ``plan_actions`` constructs an :class:`AwsPlanner` and
            # calls :meth:`BasePlanner.plan` which already runs the
            # 6-phase scaffold (infrastructure / IAM / replace-snapshots
            # / expose / build / schedule). Snapshots emit only when
            # ``mode`` is destructive — :func:`is_destructive_mode`
            # gates them inside :meth:`BasePlanner.plan`.
            actions = plan_actions(contract, self.account_id, self.region, self.logger, mode=mode)

            # Add orchestration actions (FLUID 0.7.1)
            orchestration_actions = self._plan_orchestration(contract)
            actions.extend(orchestration_actions)

            # Add schedule actions (FLUID 0.7.1)
            schedule_actions = self._plan_schedule(contract)
            actions.extend(schedule_actions)

            # An op the OpenTofu engine does not create yet is refused here, so
            # `fluid plan` refuses what `fluid apply` would otherwise skip.
            self._refuse_unemitted_ops(actions)

            # Order actions by dependencies
            actions = order_actions_by_dependencies(actions)

            # Validate actions before returning
            validator = ResourceValidator(self.account_id, self.region)
            validation_result = validator.validate_actions(actions)

            if not validation_result["valid"]:
                error_msg = "Plan validation failed:\n" + "\n".join(validation_result["errors"])
                raise PlanValidationError(error_msg)

            # Log warnings if any
            for warning in validation_result.get("warnings", []):
                self.warn_kv(event="validation_warning", message=warning)

            self.info_kv(
                event="plan_completed",
                contract_id=contract.get("id"),
                actions_count=len(actions),
                validated=True,
                resource_counts=validation_result.get("resource_counts", {}),
            )

            return actions

        except ProviderError:
            # Re-raise ProviderError as-is
            raise
        except AwsScheduleRunsNoBuildError:
            # A typed refusal with its own why and fix: not a planner failure to wrap.
            raise
        except Exception as e:
            # Imported here: _iceberg_catalog imports this package's util, so a
            # module-level import would be circular.
            from fluid_build.providers._iceberg_catalog import UnknownIcebergCatalogError

            if isinstance(e, UnknownIcebergCatalogError):
                # The contract's input was refused, and the message carries the
                # remedy: not a planner failure. Logging it as ``plan_failed``
                # too printed it twice, once as a raw JSON line before the error.
                raise ProviderError(str(e)) from e
            self.err_kv(event="plan_failed", contract_id=contract.get("id"), error=str(e))
            raise PlannerFailedError(f"Failed to plan AWS deployment: {e}") from e

    @staticmethod
    def _refuse_unemitted_ops(actions: List[Dict[str, Any]]) -> None:
        """``iac.providers.aws.refuse_unemitted_ops``, as a :class:`PlanValidationError`:
        a planner that ran and refused, which ``generate iac`` and ``apply`` re-raise
        rather than treat as a planner that could not run."""
        # Imported here: the OpenTofu plugin is off the ``fluid --help`` cold path.
        from fluid_build.iac.base import UnsupportedBindingError
        from fluid_build.iac.providers.aws import refuse_unemitted_ops
        from fluid_build.providers._plan_validation import PlanValidationError

        try:
            refuse_unemitted_ops(actions)
        except UnsupportedBindingError as exc:
            raise PlanValidationError(f"{exc} {' '.join(exc.remediation)}".strip()) from exc

    def apply(self, actions: List[Dict[str, Any]], **kwargs: Any) -> ApplyResult:
        """Native AWS apply is retired — AWS uses the OpenTofu engine.

        AWS was cut over to the OpenTofu autogenerator (AUTOGEN_SPIKE.md):
        ``fluid apply`` compiles the contract to ``.tf.json`` and runs
        ``tofu``. The native per-service apply path was removed.
        """
        raise ProviderError(
            "native AWS apply is retired — AWS uses the OpenTofu engine; "
            "`fluid apply` provisions it automatically"
        )

    def render(
        self,
        src: Mapping[str, Any] | List[Mapping[str, Any]],
        *,
        out: Optional[str] = None,
        fmt: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Export FLUID contracts to external formats.

        Supported formats:
        - 'opds': Open Data Product Standard JSON
        - 'dot': GraphViz dependency graph
        """
        if fmt == "opds":
            from .plan.export import export_opds

            return export_opds(src)
        elif fmt == "dot":
            from .plan.export import export_dot_graph

            return export_dot_graph(src)
        else:
            raise ProviderError(f"Unsupported render format: {fmt}. Supported: opds, dot")

    def auth_report(self) -> Dict[str, Any]:
        """Generate authentication and environment report for diagnostics."""
        report = get_auth_report(self.account_id, self.region)
        # Ensure status is set if there's an error
        if "error" in report and "status" not in report:
            report["status"] = "error"
        return report

    def _validate_sovereignty(self, contract: Mapping[str, Any]) -> None:
        """
        Validate sovereignty constraints (FLUID 0.7.1).

        Ensures AWS region matches jurisdiction and data residency requirements. This
        provider's own region only: ``iac/placement.py`` checks each binding's.
        """
        sovereignty = contract.get("sovereignty")
        if not sovereignty:
            return

        from fluid_build._errors import ResidencyViolationError
        from fluid_build.policy.sovereignty import shown_jurisdiction

        from .util.sovereignty import (
            SovereigntyViolationError,
            shown_region,
            validate_sovereignty,
        )

        jurisdiction = sovereignty.get("jurisdiction")
        # Build binding from provider configuration
        binding = {"location": {"region": self.region}}

        try:
            validate_sovereignty(contract, binding)
            self.info_kv(
                event="sovereignty_validated",
                region=shown_region(self.region),
                jurisdiction=jurisdiction and shown_jurisdiction(jurisdiction),
                data_residency=sovereignty.get("dataResidency") in (None, True),
            )
        except (SovereigntyViolationError, ResidencyViolationError) as e:
            # Both, deliberately. ``ResidencyViolationError`` is a *sibling* of
            # ``SovereigntyViolationError`` — each derives straight from
            # ``FluidUserError`` — so catching only the latter let every
            # residency refusal past this handler. It still failed the plan via
            # the outer ``except Exception``, but without the
            # ``sovereignty_violation`` audit event, so the one refusal an
            # operator most needs in the log was the one missing from it.
            self.err_kv(event="sovereignty_violation", error=str(e))
            raise ProviderError(str(e)) from e

    def _no_plan_without_account(self, contract: Mapping[str, Any]) -> NoReturn:
        """No account resolved, so no name can be derived: stop before one is.

        With ``None`` the planner builds ``None-fluid-staging`` and the validator
        refuses the plan with a message about a bucket, hiding the cause. A
        contract whose orchestration AWS plans (an airflow schedule's MWAA
        environment, or its tasks) needs this plan, since that comes from
        nowhere else, so the gap is refused by name. A schedule another engine
        runs plans nothing on AWS and needs no account. Any other contract's
        resources come from its exposes, which tofu applies with its own
        credentials: the planner reports that it could not run
        (``PlannerUnavailableError``), and ``native_actions`` treats that as
        best-effort, as before. ``generate iac`` passes a placeholder account, so
        it never reaches this.
        """
        from fluid_build.providers._plan_validation import PlannerUnavailableError

        from .plan.schedule import plans_on_aws
        from .util.config import AwsAccountUnresolvedError, account_unresolved_message

        orchestration = contract.get("orchestration")
        if isinstance(orchestration, Mapping) and plans_on_aws(dict(orchestration)):
            raise AwsAccountUnresolvedError(account_unresolved_message())
        raise PlannerUnavailableError(f"native AWS plan skipped: {account_unresolved_message()}")

    def _plan_orchestration(self, contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """
        Plan orchestration tasks from contract (FLUID 0.7.1).

        Parses orchestration.tasks with type: provider_action and
        converts them to AWS provider actions.
        """
        orchestration = contract.get("orchestration")
        if not orchestration:
            return []

        from fluid_build.providers._plan_validation import PlanValidationError

        from .plan.orchestration import OrchestrationError, plan_orchestration_tasks

        try:
            actions = plan_orchestration_tasks(contract, self.account_id, self.region, self.logger)

            if actions:
                self.info_kv(
                    event="orchestration_planned",
                    task_count=len(actions),
                    engine=orchestration.get("engine"),
                )

            return actions

        except OrchestrationError as e:
            self.err_kv(event="orchestration_planning_failed", error=str(e))
            raise PlanValidationError(f"Orchestration planning failed: {e}") from e

    def _plan_schedule(self, contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """
        Plan scheduling actions from contract (FLUID 0.7.1).

        Parses orchestration.schedule and orchestration.triggers to create
        AWS scheduling infrastructure (EventBridge, MWAA, Lambda).
        """
        orchestration = contract.get("orchestration")
        if not orchestration:
            return []

        # Only plan schedules if schedule or triggers are present, or the engine asks for
        # a Step Functions state machine, which nothing here can run.
        engine = str(orchestration.get("engine") or "").strip().lower()
        if (
            not orchestration.get("schedule")
            and not orchestration.get("triggers")
            and engine != "step-functions"
        ):
            return []

        from fluid_build._errors import AwsScheduleRunsNoBuildError
        from fluid_build.providers._plan_validation import PlanValidationError

        from .plan.schedule import plan_schedule_actions

        try:
            actions = plan_schedule_actions(contract, self.account_id, self.region, self.logger)

            if actions:
                self.info_kv(
                    event="schedule_planned",
                    action_count=len(actions),
                    has_schedule=bool(orchestration.get("schedule")),
                    has_triggers=bool(orchestration.get("triggers")),
                )

            return actions

        except AwsScheduleRunsNoBuildError as e:
            # The typed refusal reaches `plan`, `generate iac` and `apply` unchanged.
            self.err_kv(event="aws_schedule_runs_no_build", error=str(e))
            raise
        except Exception as e:
            self.err_kv(event="schedule_planning_failed", error=str(e))
            raise PlanValidationError(f"Schedule planning failed: {e}") from e

    def _utc_timestamp(self) -> str:
        """Generate UTC timestamp string."""
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def export(
        self,
        contract: Mapping[str, Any],
        engine: str = "airflow",
        output_dir: str = ".",
        **kwargs: Any,
    ) -> str:
        """
        Export contract as executable DAG/pipeline code.

        Generates ready-to-run orchestration code for the specified engine.
        Supports Airflow, Dagster, and Prefect workflows.

        Args:
            contract: FLUID contract with orchestration section
            engine: Target orchestration engine ("airflow", "dagster", "prefect")
            output_dir: Directory to write generated file (default: current directory)
            **kwargs: Additional parameters for code generation

        Returns:
            Path to generated file

        Raises:
            ProviderError: If export fails or engine is unsupported

        Example:
            >>> provider = AwsProvider(account_id="YOUR_AWS_ACCOUNT_ID", region="us-east-1")
            >>> dag_file = provider.export(contract, engine="airflow", output_dir="./dags")
            >>> print(f"Generated: {dag_file}")
        """
        import os

        from fluid_build.providers.common.codegen_utils import (
            detect_circular_dependencies,
            shown,
            validate_contract_for_export,
        )

        # Validate contract structure
        try:
            validate_contract_for_export(contract)
        except ValueError as e:
            raise ProviderError(f"Invalid contract: {e}") from e

        # Check for circular dependencies
        tasks = contract["orchestration"]["tasks"]
        cycles = detect_circular_dependencies(tasks)
        if cycles:
            raise ProviderError(
                f"Circular dependencies detected in tasks: {', '.join(map(shown, cycles))}"
            )

        orchestration = contract.get("orchestration")
        if not orchestration:
            raise ProviderError("Contract missing orchestration section - cannot export DAG")

        contract_id = contract.get("id", "unnamed")
        # Sanitize contract_id for safe use in filenames (prevent path traversal)
        import re

        from fluid_build.schedulers._whose_file import refuse_the_place_of_another

        safe_id = re.sub(r"[^a-zA-Z0-9_\-.]", "_", contract_id)

        self.info_kv(
            event="export_started", contract_id=contract_id, engine=engine, output_dir=output_dir
        )

        try:
            # Generate code based on engine
            if engine == "airflow" or engine == "mwaa":
                from fluid_build.schedulers.airflow import render_dag

                code = render_dag(
                    contract,
                    provider="aws",
                    provider_config={"account_id": self.account_id, "region": self.region},
                )
                filename = f"{safe_id}_dag.py"

            elif engine == "dagster":
                from fluid_build.schedulers.dagster import render_job

                code = render_job(
                    contract,
                    provider="aws",
                    provider_config={"account_id": self.account_id, "region": self.region},
                )
                filename = f"{safe_id}_pipeline.py"

            elif engine == "prefect":
                from fluid_build.schedulers.prefect import render_flow

                code = render_flow(
                    contract,
                    provider="aws",
                    provider_config={"region": self.region, "env": kwargs.get("env")},
                )
                filename = f"{safe_id}_flow.py"

            else:
                raise ProviderError(
                    f"Unsupported orchestration engine: {engine}. "
                    f"Supported: airflow, dagster, prefect"
                )

            # Ensure output directory exists
            os.makedirs(output_dir, exist_ok=True)

            # Write generated code to file
            refuse_the_place_of_another(output_dir, {filename: code}, unknown_too=True)
            output_path = os.path.join(output_dir, filename)
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(code)

            self.info_kv(
                event="export_completed",
                contract_id=contract_id,
                engine=engine,
                output_file=output_path,
                code_lines=len(code.splitlines()),
            )

            return output_path

        except ProviderError:
            raise
        except Exception as e:
            self.err_kv(event="export_failed", contract_id=contract_id, engine=engine, error=str(e))
            raise ProviderError(f"Failed to export {engine} DAG: {e}") from e
