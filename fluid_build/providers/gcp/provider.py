# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/gcp/provider.py
"""
Production-grade GCP Provider for FLUID Build.

Implements comprehensive GCP integration across BigQuery, Cloud Storage,
Pub/Sub, Cloud Composer, Dataflow, and more. Supports planning, idempotent
application, and rich error reporting with proper auth handling.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, List, Optional

from fluid_build._gcp_project import project_from_env, project_of_the_exposes
from fluid_build.providers.base import (
    ApplyResult,
    BaseProvider,
    ProviderError,
)

from .plan.planner import plan_actions
from .util.auth import get_auth_report
from .util.config import GcpProjectNotSetError, resolve_region


class GcpProvider(BaseProvider):
    """
    Production GCP provider with comprehensive service support.

    Features:
    - Complete BigQuery integration (datasets, tables, views, routines)
    - Cloud Storage lifecycle management
    - Pub/Sub messaging infrastructure
    - Cloud Composer DAG deployment
    - Dataflow pipeline orchestration
    - IAM policy compilation and binding
    - Comprehensive monitoring and error handling
    """

    name = "gcp"

    @classmethod
    def get_provider_info(cls):
        from fluid_build.providers.base import ProviderMetadata

        return ProviderMetadata(
            name="gcp",
            display_name="Google Cloud Platform",
            description="Production GCP provider — BigQuery, Cloud Storage, Pub/Sub, Composer, Dataflow, IAM",
            version="0.7.1",
            author="Agentics AI / DustLabs",
            supported_platforms=["gcp", "bigquery", "gcs", "pubsub"],
            tags=["gcp", "cloud", "bigquery", "gcs", "pubsub", "dataflow"],
        )

    def __init__(
        self,
        *,
        project: Optional[str] = None,
        region: Optional[str] = "us-central1",
        logger=None,
        **kwargs: Any,
    ) -> None:
        super().__init__(project=project, region=region, logger=logger, **kwargs)

        # None until something needs it (:meth:`_project_for`): ``fluid policy apply`` reports
        # what a file holds, and needs no project.
        self.project = project or project_from_env()
        self.region = resolve_region(region)

        self.info_kv(
            event="provider_initialized", provider="gcp", project=self.project, region=self.region
        )

    def _project_for(self, contract: Mapping[str, Any]) -> str:
        """The project to plan or generate ``contract`` in, or a refusal: none is guessed.

        The one given (``--project``, or the location the caller read), else the environment's,
        else the one that the contract's exposes agree on.
        """
        project = self.project or project_of_the_exposes(contract)
        if not project:
            raise GcpProjectNotSetError(
                "The GCP project is not set, and the contract's exposes do not agree on one. Set "
                "binding.location.project, pass --project or set GOOGLE_CLOUD_PROJECT. The "
                "project of your credentials is not used."
            )
        return project

    def capabilities(self) -> Mapping[str, bool]:
        """Advertise comprehensive GCP provider capabilities."""
        return {
            "planning": True,
            "apply": True,
            "render": True,  # OPDS export support
            "graph": True,  # Resource dependency graphing
            "auth": True,  # Auth context reporting
        }

    def restore_ddl(self, snapshot: Mapping[str, Any]) -> List[str]:
        """BigQuery has no restore DDL to record: returns ``[]``, as AWS does.

        ``fluid rollback`` restores a BigQuery table with a data-only query job
        (``cli/rollback.py::_restore_bigquery``): ``SELECT * FROM <backup>``
        into the live table with ``WRITE_TRUNCATE_DATA`` and ``CREATE_NEVER``,
        which replaces the rows and keeps the table, its column policy tags and
        its row access policies. No SQL statement does that. The recipe this
        recorded was ``CREATE OR REPLACE TABLE <orig> AS SELECT * FROM
        <backup>``, which drops every row access policy and every policy tag of
        the table, and the rollback never ran the recorded ``ddl[]`` anyway: it
        rebuilds the job from the validated ``location``.
        """
        return []

    def cleanup_backups(self, snapshots: List[Mapping[str, Any]]) -> None:
        """Drop BigQuery backup tables (best-effort)."""
        if not snapshots:
            return
        try:
            from google.cloud import bigquery  # type: ignore
        except Exception:  # pragma: no cover
            return
        client = bigquery.Client(project=self.project)
        for snap in snapshots:
            loc = snap.get("location") or {}
            db = loc.get("database")
            sch = loc.get("schema")
            backup = loc.get("backup_table") or snap.get("backup_name")
            if not (db and sch and backup):
                continue
            try:
                client.delete_table(f"{db}.{sch}.{backup}", not_found_ok=True)
            except Exception as exc:  # noqa: BLE001
                self.warn_kv(
                    event="backup_cleanup_drop_failed",
                    table=f"{db}.{sch}.{backup}",
                    error=str(exc),
                )

    def plan(
        self,
        contract: Mapping[str, Any],
        *,
        mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Generate GCP actions from FLUID contract.

        Converts contract specifications into concrete GCP resource operations:
        - BigQuery datasets, tables, views
        - GCS buckets and lifecycle policies
        - Pub/Sub topics and subscriptions
        - Composer DAGs and schedules
        - IAM policy bindings

        The optional ``mode`` argument carries the apply-time mode.
        For destructive modes (``replace`` / ``replace-and-build``) a SQL
        build replaces only its target's rows (the SELECT, a structured
        destination and ``WRITE_TRUNCATE_DATA``) instead of the additive
        ``INSERT INTO``, the table definition stays planned, and a
        pre-flight ``CREATE SNAPSHOT TABLE`` backs each table up for
        rollback. Nothing recreates the table, so its policy tags and row
        access policies are kept.
        """
        self.debug_kv(
            event="plan_started",
            contract_id=contract.get("id"),
            contract_name=contract.get("name"),
            mode=mode,
        )

        try:
            project = self._project_for(contract)
            try:
                actions = plan_actions(contract, project, self.region, self.logger, mode=mode)
            except TypeError:
                # Older planner signature without mode kwarg.
                actions = plan_actions(contract, project, self.region, self.logger)

            # Sovereignty, the way AwsProvider.plan does it: a refusal raised
            # here reaches `fluid apply` / `fluid generate iac` through
            # native_actions, which re-raises a sovereignty veto instead of
            # treating it as "planner unavailable".
            self._validate_sovereignty(contract, actions)

            self.info_kv(
                event="plan_completed",
                contract_id=contract.get("id"),
                actions_count=len(actions),
                mode=mode,
            )

            return actions

        except ProviderError:
            raise
        except Exception as e:
            self.err_kv(event="plan_failed", contract_id=contract.get("id"), error=str(e))
            raise ProviderError(f"Failed to plan GCP deployment: {e}") from e

    def _validate_sovereignty(
        self, contract: Mapping[str, Any], actions: List[Dict[str, Any]]
    ) -> None:
        """Refuse a planned placement outside ``contract.sovereignty``.

        Checks each gcp expose's binding region (none is a finding under
        strict) and every ``location`` / ``region`` a planned action carries:
        where the planner fell back to a default (``US`` for a dataset, this
        provider's region for a scheduler job or a staging bucket), that
        default is what gets checked. See ``util/sovereignty.py``.
        """
        if not contract.get("sovereignty"):
            return
        from fluid_build._errors import ResidencyViolationError, SovereigntyViolationError

        from .util.sovereignty import action_placements, enforce_gcp_sovereignty

        try:
            enforce_gcp_sovereignty(contract, action_placements(actions), logger=self.logger)
        except (SovereigntyViolationError, ResidencyViolationError) as e:
            self.err_kv(event="sovereignty_violation", error=str(e))
            raise ProviderError(str(e)) from e
        self.info_kv(event="sovereignty_validated", region=self.region)

    def validate_sovereignty(self, contract: Mapping[str, Any]) -> Optional[List[str]]:
        """``fluid plan --check-sovereignty``: what ``fluid apply`` would refuse, and why.

        Stage 7 checks sovereignty twice, both where the data lands: this
        provider's planned actions (:meth:`_validate_sovereignty`) and every
        resource the OpenTofu plugin emits (``GcpIacPlugin.emit``: the dataset,
        and the KMS key ring and Data Catalog taxonomy governance adds). The
        plan stage used to run only the policy engine over the bindings, so a
        placement the emitter derived passed stage 6 and was refused at stage
        7. This runs the same placements through the same engine, plus the
        engine's own contract-level checks, and returns every error-severity
        finding (``where: message``); a warning or an info finding is logged,
        as apply logs it, and does not block.

        ``None`` (no verdict) for a contract with no ``sovereignty`` block, so
        the plan reports NOT CHECKED rather than a pass. A planner or emitter
        that cannot run raises; ``run_validate_sovereignty`` reads that as no
        verdict too, and the plan falls back to the policy engine.
        """
        if not contract.get("sovereignty"):
            return None
        from fluid_build.iac import get_iac_plugin
        from fluid_build.iac.plan_packaging import filter_referenced_container_actions
        from fluid_build.policy.sovereignty import SovereigntyValidator

        from .util.sovereignty import (
            action_placements,
            gcp_sovereignty_violations,
            resource_placements,
        )

        # Only the places are read below, so a contract without a project is checked all the same.
        project = self.project or project_of_the_exposes(contract) or "no-project-is-set"
        actions = plan_actions(contract, project, self.region, self.logger)
        # What apply emits from: the planned actions less the creations a
        # shared pool already holds (``generate_iac.native_actions``).
        kept, _dropped = filter_referenced_container_actions(contract, list(actions))
        resources = get_iac_plugin("gcp").emit(contract, kept, enforce_sovereignty=False)

        _ok, found = SovereigntyValidator().validate(dict(contract))
        found = list(found)
        found += gcp_sovereignty_violations(contract, action_placements(actions))
        found += gcp_sovereignty_violations(contract, resource_placements(resources))
        errors: List[str] = []
        for v in found:
            line = f"{v.expose_id}: {v.message}"
            if v.severity == "error":
                if line not in errors:
                    errors.append(line)
            else:
                self.warn_kv(event="sovereignty_finding", severity=v.severity, finding=line)
        return errors

    def apply(self, actions: List[Dict[str, Any]], **kwargs: Any) -> ApplyResult:
        """Native GCP apply is retired — GCP uses the OpenTofu engine.

        GCP was cut over to the OpenTofu autogenerator (see
        ``AUTOGEN_SPIKE.md``): ``fluid apply`` compiles the contract to
        ``.tf.json`` and runs ``tofu``. The native per-service apply
        path was removed.
        """
        raise ProviderError(
            "native GCP apply is retired — GCP uses the OpenTofu engine; "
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
        try:
            return get_auth_report(self.project, self.region)
        except Exception as e:
            return {"status": "error", "error": str(e), "provider": "gcp"}

    def apply_policy(self, policy_data: Dict[str, Any], mode: str = "check") -> Dict[str, Any]:
        """Report IAM bindings — GCP IAM is provisioned declaratively.

        forge-cli compiles ``metadata.policies`` to OpenTofu IAM resources
        (BigQuery dataset ``access`` entries, ``google_bigquery_table_iam_member``
        and ``google_storage_bucket_iam_member``); ``fluid apply`` provisions
        them via ``tofu``. This stage no longer mutates GCP IAM through the
        google-cloud SDK — it reports the compiled bindings for visibility in
        both ``check`` and ``enforce`` modes.
        """
        bindings = policy_data.get("bindings", [])
        results = []
        for binding in bindings:
            resource_type = binding.get("resource_type", "")
            principal = binding.get("principal", "")
            roles = binding.get("roles", [])
            target = (
                binding.get("resource_id")
                or binding.get("dataset")
                or binding.get("bucket")
                or binding.get("project")
                or resource_type
            )
            results.append(f"{resource_type} {target}: {roles} -> {principal}")
        return {
            "status": "ok",
            "mode": mode,
            "applied": 0,
            "bindings": len(bindings),
            "message": (
                "GCP IAM is provisioned declaratively by `fluid apply` (the "
                "OpenTofu engine) from metadata.policies; this stage no longer "
                "mutates IAM through the google-cloud SDK."
            ),
            "results": results,
        }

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
        Export contract as executable DAG/pipeline code for GCP.

        Generates ready-to-run orchestration code for the specified engine.
        Supports Airflow (Cloud Composer), Dagster, and Prefect workflows.

        Args:
            contract: FLUID contract with orchestration section
            engine: Target orchestration engine ("airflow", "dagster", "prefect")
            output_dir: Directory to write generated file (default: current directory)
            **kwargs: Additional parameters for code generation

        Returns:
            Path to generated file

        Raises:
            ProviderError: If export fails or engine is unsupported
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
        project = self._project_for(contract)

        self.info_kv(
            event="export_started", contract_id=contract_id, engine=engine, output_dir=output_dir
        )

        # Sanitize contract_id for safe use in filenames (prevent path traversal)
        import re

        from fluid_build.schedulers._whose_file import refuse_the_place_of_another

        safe_id = re.sub(r"[^a-zA-Z0-9_\-.]", "_", contract_id)

        try:
            # Generate code based on engine
            if engine == "airflow" or engine == "composer":
                from fluid_build.schedulers.airflow import render_dag

                code = render_dag(
                    contract,
                    provider="gcp",
                    provider_config={"project": project, "region": self.region},
                )
                filename = f"{safe_id}_dag.py"

            elif engine == "dagster":
                from fluid_build.schedulers.dagster import render_job

                code = render_job(
                    contract,
                    provider="gcp",
                    provider_config={"project": project, "region": self.region},
                )
                filename = f"{safe_id}_pipeline.py"

            elif engine == "prefect":
                from fluid_build.schedulers.prefect import render_flow

                code = render_flow(
                    contract,
                    provider="gcp",
                    provider_config={
                        "project": project,
                        "region": self.region,
                        "env": kwargs.get("env"),
                    },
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

            # Log success
            code_lines = code.count("\n") + 1
            file_size = len(code.encode("utf-8"))

            self.info_kv(
                event="export_completed",
                contract_id=contract_id,
                engine=engine,
                output_file=output_path,
                code_lines=code_lines,
                file_size=file_size,
            )

            return output_path

        except Exception as e:
            self.err_kv(event="export_failed", contract_id=contract_id, engine=engine, error=str(e))
            raise ProviderError(f"Export failed: {e}") from e
