# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Acquisition-pattern extensions for the 11-stage pipeline.

Covers ``policy-apply``, ``verify``, ``publish``, ``schedule-sync``
hooks for ``pattern: acquisition`` builds. Each test exercises one
entry point against a realistic contract + working directory.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.cli import build_parser
from fluid_build.cli._acquisition_stage_ext import (
    PublishResult,
    ScheduleArtifact,
    VerifyCheck,
    VerifyResult,
    acquisition_builds,
    is_acquisition_contract,
    latest_run_record,
    policy_apply_acquisition,
    publish_acquisition,
    schedule_sync_acquisition,
    verify_acquisition,
)
from tests._signed_run_records import write_signed


def _base_contract(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.orders",
        "metadata": {"layer": "Bronze", "owner": {"team": "dp", "email": "dp@x.co"}},
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": "duckdb",
                "capabilities": ["full_refresh"],
                "execution": {
                    "trigger": {"type": "scheduled", "schedule": "0 */4 * * *"},
                    "retry": {"count": 5},
                },
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "connection": {"uri": "s3://b/x"},
                        "mode": "full_refresh",
                    },
                    "sink": {"format": "parquet"},
                    "delivery": {"dlq": {"maxRecordsBeforeAbort": 50}},
                    "cost": {"budget": {"monthly": {"rows": 1_000_000}}},
                    "catalog": {"register": ["datahub"]},
                },
                "outputs": ["orders_raw"],
            }
        ],
        "exposes": [
            {
                "exposeId": "orders_raw",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "/tmp/x.parquet"},
                },
            }
        ],
        "retention": {"runState": "P30D", "runLogs": "P90D"},
        "observability": {
            "alert": {
                "channels": [{"kind": "file", "path": "/tmp/alerts.ndjson"}],
            }
        },
    }
    base.update(overrides)
    return base


def _seed_run_record(
    workdir: Path,
    product_id: str,
    build_id: str,
    *,
    state: str = "SUCCEEDED",
    records_total: int = 100,
    dlq_records: int = 0,
    classifications: Dict[str, Any] = None,
) -> Path:
    rec = {
        "run_id": "01HXX000000000000000000000",
        "state": state,
        "records_total": records_total,
        "dlq_records": dlq_records,
        "facets": {"engine": "duckdb"},
    }
    if classifications:
        rec["facets"]["classifications"] = classifications
    return write_signed(workdir, product_id, build_id, rec)


# ── Helpers ───────────────────────────────────────────────────────────────


class TestHelpers:
    def test_acquisition_builds_filters(self):
        contract = _base_contract()
        contract["builds"].append({"id": "transform", "pattern": "embedded-logic"})
        out = acquisition_builds(contract)
        assert len(out) == 1
        assert out[0]["id"] == "ingest"

    def test_is_acquisition_contract(self):
        assert is_acquisition_contract(_base_contract()) is True
        assert (
            is_acquisition_contract({"builds": [{"id": "t", "pattern": "embedded-logic"}]}) is False
        )

    def test_latest_run_record_missing_returns_none(self, tmp_path: Path):
        assert latest_run_record(tmp_path, "x", "y") is None

    def test_latest_run_record_returns_newest(self, tmp_path: Path):
        _seed_run_record(tmp_path, "p", "b", records_total=50)
        rec = latest_run_record(tmp_path, "p", "b")
        assert rec is not None
        assert rec["records_total"] == 50


# ── Stage: verify ────────────────────────────────────────────────────────


class TestVerifyAcquisition:
    def test_no_run_record_fails_check(self, tmp_path: Path):
        contract = _base_contract()
        results = verify_acquisition(contract, tmp_path)
        assert len(results) == 1
        assert results[0].all_passed is False
        names = [c.name for c in results[0].checks]
        assert "run_record_present" in names

    def test_happy_path_passes_all_checks(self, tmp_path: Path):
        contract = _base_contract()
        _seed_run_record(tmp_path, "bronze.orders", "ingest", records_total=100)
        results = verify_acquisition(contract, tmp_path)
        assert len(results) == 1
        assert results[0].all_passed is True
        names = {c.name for c in results[0].checks}
        assert {"run_state_succeeded", "records_landed", "no_unexpected_dlq_overflow"} <= names

    def test_zero_records_fails_records_landed(self, tmp_path: Path):
        contract = _base_contract()
        _seed_run_record(tmp_path, "bronze.orders", "ingest", records_total=0)
        results = verify_acquisition(contract, tmp_path)
        check = next(c for c in results[0].checks if c.name == "records_landed")
        assert check.passed is False

    def test_failed_state_flagged(self, tmp_path: Path):
        contract = _base_contract()
        _seed_run_record(tmp_path, "bronze.orders", "ingest", state="FAILED")
        results = verify_acquisition(contract, tmp_path)
        check = next(c for c in results[0].checks if c.name == "run_state_succeeded")
        assert check.passed is False

    def test_dlq_overflow_flagged(self, tmp_path: Path):
        contract = _base_contract()
        # build's maxRecordsBeforeAbort=50 in fixture
        _seed_run_record(tmp_path, "bronze.orders", "ingest", dlq_records=999)
        results = verify_acquisition(contract, tmp_path)
        check = next(c for c in results[0].checks if c.name == "no_unexpected_dlq_overflow")
        assert check.passed is False
        assert "999" in check.detail

    def test_cost_budget_check_when_under(self, tmp_path: Path):
        contract = _base_contract()
        _seed_run_record(tmp_path, "bronze.orders", "ingest", records_total=500)
        results = verify_acquisition(contract, tmp_path)
        check = next((c for c in results[0].checks if c.name == "cost_within_budget"), None)
        assert check is not None
        assert check.passed is True

    def test_cost_budget_check_when_over(self, tmp_path: Path):
        contract = _base_contract()
        # Cost budget is 1M rows; we report 5M used.
        _seed_run_record(tmp_path, "bronze.orders", "ingest", records_total=5_000_000)
        results = verify_acquisition(contract, tmp_path)
        check = next((c for c in results[0].checks if c.name == "cost_within_budget"), None)
        assert check is not None
        assert check.passed is False

    def test_to_dict_serializable(self, tmp_path: Path):
        _seed_run_record(tmp_path, "bronze.orders", "ingest")
        results = verify_acquisition(_base_contract(), tmp_path)
        d = results[0].to_dict()
        # Round-trips through JSON without error.
        assert json.loads(json.dumps(d))["all_passed"] is True


# ── Stage: publish ────────────────────────────────────────────────────────


class TestPublishAcquisition:
    def test_publish_dispatches_to_registrars(self, tmp_path: Path):
        from fluid_build.api.catalog import RegistrationResult
        from fluid_build.build_runners import _catalog as orch

        # Inject a fake registrar so publish can wire end-to-end.
        registered: list = []

        class _FakeRegistrar:
            target = "datahub"

            def register(self, product_id, expose_id, contract, classifications):
                registered.append((product_id, expose_id, dict(classifications)))
                return RegistrationResult(
                    target="datahub",
                    urn=f"datahub://{product_id}/{expose_id}",
                    succeeded=True,
                )

            def unregister(self, product_id, expose_id):
                return RegistrationResult(target="datahub", urn="", succeeded=True)

        orch.register_registrar("datahub", _FakeRegistrar())
        try:
            _seed_run_record(
                tmp_path,
                "bronze.orders",
                "ingest",
                classifications={"email": ["pii", "email"]},
            )
            results = publish_acquisition(_base_contract(), tmp_path)
            assert len(results) == 1
            assert results[0].succeeded is True
            assert results[0].target == "datahub"
            # Classifications were forwarded.
            assert registered[0][2] == {"email": ["pii", "email"]}
        finally:
            orch._REGISTRY.pop("datahub", None)

    def test_publish_no_targets_yields_no_results(self, tmp_path: Path):
        contract = _base_contract()
        contract["builds"][0]["properties"]["catalog"] = {}
        results = publish_acquisition(contract, tmp_path)
        assert results == []

    def test_publish_missing_registrar_records_failure(self, tmp_path: Path):
        """Unknown target → orchestrator records ``No registrar configured``.

        Pre-unification, this test pointed at ``datahub`` because the
        sync ``_REGISTRY`` was never auto-populated; now every backend
        declared via :func:`register_catalog_backend` is reachable
        through ``build_registrar``, so the only way to genuinely hit
        the "missing registrar" path is to ask for a backend name
        that exists nowhere — neither the legacy ``_REGISTRY`` nor
        ``CATALOG_PROVIDERS``. Using a deliberately fake name pins the
        intent (error reporting for genuinely unknown targets) without
        relying on the no-longer-true "datahub isn't wired" premise.
        """
        from fluid_build.build_runners import _catalog as orch

        contract = _base_contract()
        contract["builds"][0]["properties"]["catalog"]["register"] = ["nonexistent-catalog-xyz"]
        orch._REGISTRY.pop("nonexistent-catalog-xyz", None)
        results = publish_acquisition(contract, tmp_path)
        assert len(results) == 1
        assert results[0].succeeded is False
        assert "No registrar" in (results[0].error or "")

    def test_publish_auto_wires_builtin_registrar_from_env(self, tmp_path: Path, monkeypatch):
        # A declared target with env config needs no explicit
        # register_registrar() — publish_acquisition wires the built-in.
        from fluid_build.build_runners import _catalog as orch
        from fluid_build.build_runners.catalog_registrars import DataHubRegistrar

        orch._REGISTRY.pop("datahub", None)
        monkeypatch.setenv("FLUID_CATALOG_DATAHUB_URL", "https://datahub.test")
        try:
            publish_acquisition(_base_contract(), tmp_path)
            registrar = orch.get_registrar("datahub")
            assert isinstance(registrar, DataHubRegistrar)
            assert registrar.base_url == "https://datahub.test"
        finally:
            orch._REGISTRY.pop("datahub", None)


# ── Stage: schedule-sync ─────────────────────────────────────────────────


class TestScheduleSyncAcquisition:
    def test_default_emits_airflow_and_cron(self, tmp_path: Path):
        artifacts = schedule_sync_acquisition(_base_contract(), tmp_path)
        kinds = sorted(a.orchestrator for a in artifacts)
        assert kinds == ["airflow", "cron"]
        # Airflow DAG content includes the cron schedule + apply command.
        airflow = next(a for a in artifacts if a.orchestrator == "airflow")
        body = Path(airflow.artifact_path).read_text()
        assert '"0 */4 * * *"' in body
        assert "BashOperator" in body
        assert (
            "fluid apply contracts/bronze.orders.fluid.yaml --mode amend-and-build --build-id ingest"
            in body
        )

    def test_dagster_and_prefect_emitted_when_requested(self, tmp_path: Path):
        artifacts = schedule_sync_acquisition(
            _base_contract(),
            tmp_path,
            orchestrators=["dagster", "prefect"],
        )
        kinds = sorted(a.orchestrator for a in artifacts)
        assert kinds == ["dagster", "prefect"]
        dagster = next(a for a in artifacts if a.orchestrator == "dagster")
        body = Path(dagster.artifact_path).read_text()
        assert "ScheduleDefinition" in body
        assert '"0 */4 * * *"' in body

        prefect = next(a for a in artifacts if a.orchestrator == "prefect")
        body = Path(prefect.artifact_path).read_text()
        assert "CronSchedule" in body

    def test_no_schedule_means_no_artifacts(self, tmp_path: Path):
        contract = _base_contract()
        contract["builds"][0]["execution"]["trigger"] = {"type": "manual"}
        artifacts = schedule_sync_acquisition(contract, tmp_path)
        assert artifacts == []

    def test_dag_id_is_python_safe(self, tmp_path: Path):
        contract = _base_contract()
        # Force an id with dots + dashes — they should be normalized.
        contract["id"] = "bronze.crm-salesforce-accounts"
        artifacts = schedule_sync_acquisition(contract, tmp_path, orchestrators=["airflow"])
        body = Path(artifacts[0].artifact_path).read_text()
        # The dag_id has no dots or dashes.
        assert 'dag_id="fluid_bronze_crm_salesforce_accounts_ingest"' in body

    @pytest.mark.parametrize("orchestrator", ["airflow", "dagster", "prefect", "cron"])
    def test_every_file_runs_a_command_that_fluid_takes(self, tmp_path: Path, orchestrator: str):
        """The Dagster and the Prefect file passed ``--build``, which ``fluid apply`` refuses."""
        (artifact,) = schedule_sync_acquisition(
            _base_contract(), tmp_path, orchestrators=[orchestrator]
        )
        source = Path(artifact.artifact_path).read_text(encoding="utf-8")
        words = re.search(r"fluid\W+apply.*?--build-id[\s\",]+[\w.-]+", source, re.S)
        assert words, source
        argv = re.findall(r"[\w./-]+", words.group(0))

        args = build_parser().parse_args(argv[1:])

        assert (args.mode, args.build_id) == ("amend-and-build", artifact.build_id)

    def test_retry_count_propagates(self, tmp_path: Path):
        artifacts = schedule_sync_acquisition(_base_contract(), tmp_path, orchestrators=["airflow"])
        body = Path(artifacts[0].artifact_path).read_text()
        # Build's execution.retry.count=5 in fixture.
        assert '"retries": 5' in body

    def test_cron_artifact_has_canonical_format(self, tmp_path: Path):
        artifacts = schedule_sync_acquisition(_base_contract(), tmp_path, orchestrators=["cron"])
        body = Path(artifacts[0].artifact_path).read_text()
        assert body.strip().endswith(
            "0 */4 * * * fluid apply contracts/bronze.orders.fluid.yaml --mode amend-and-build --build-id ingest"
        )


# ── Stage: policy-apply ──────────────────────────────────────────────────


class TestPolicyApplyAcquisition:
    def test_writes_retention_and_alert_files(self, tmp_path: Path):
        results = policy_apply_acquisition(_base_contract(), tmp_path)
        assert len(results) == 1
        applied = set(results[0].actions_applied)
        assert {"retention", "alert_channels", "cost_budget"} <= applied
        # Files materialized under .fluid/policies/<id>/.
        retention_file = tmp_path / ".fluid" / "policies" / "bronze.orders" / "retention.json"
        assert retention_file.exists()
        assert json.loads(retention_file.read_text())["runState"] == "P30D"

        alert_file = tmp_path / ".fluid" / "policies" / "bronze.orders" / "alert_channels.json"
        assert alert_file.exists()
        assert json.loads(alert_file.read_text())["channels"][0]["kind"] == "file"

        cost_file = tmp_path / ".fluid" / "policies" / "bronze.orders" / "ingest_cost_budget.json"
        assert cost_file.exists()

    def test_a_retention_block_that_went_away_takes_its_policy_file_with_it(self, tmp_path: Path):
        """The file is a copy of the contract's block. Left behind after the block was removed,
        it kept the old periods and made the sweep refuse the product as disagreeing."""
        retention_file = tmp_path / ".fluid" / "policies" / "bronze.orders" / "retention.json"
        policy_apply_acquisition(_base_contract(), tmp_path)
        assert retention_file.exists()

        without = _base_contract()
        del without["retention"]
        results = policy_apply_acquisition(without, tmp_path)

        assert not retention_file.exists()
        assert "retention" not in results[0].actions_applied
        assert (retention_file.parent / "alert_channels.json").exists(), "only its own file goes"

    def test_a_retention_file_that_cannot_be_removed_stops_nothing_else(self, tmp_path: Path):
        """A folder where the file should be cannot be unlinked: the sweep will say the contract and
        the policy disagree, and the other policy files are still written."""
        policies = tmp_path / ".fluid" / "policies" / "bronze.orders"
        (policies / "retention.json").mkdir(parents=True)
        without = _base_contract()
        del without["retention"]

        results = policy_apply_acquisition(without, tmp_path)

        assert (policies / "retention.json").is_dir()
        assert (policies / "alert_channels.json").exists()
        assert "retention" not in results[0].actions_applied

    def test_a_retention_link_is_removed_and_not_the_file_it_points_at(self, tmp_path: Path):
        policies = tmp_path / ".fluid" / "policies" / "bronze.orders"
        policies.mkdir(parents=True)
        (policies / "notes.json").write_text("{}", encoding="utf-8")
        (policies / "retention.json").symlink_to("notes.json")
        without = _base_contract()
        del without["retention"]

        policy_apply_acquisition(without, tmp_path)

        assert not (policies / "retention.json").is_symlink()
        assert (policies / "notes.json").exists()

    def test_a_contract_that_never_declared_retention_has_no_file_to_remove(self, tmp_path: Path):
        without = _base_contract()
        del without["retention"]

        policy_apply_acquisition(without, tmp_path)

        assert not (tmp_path / ".fluid" / "policies" / "bronze.orders" / "retention.json").exists()

    def test_pii_masking_applied_when_classifications_known(self, tmp_path: Path):
        _seed_run_record(
            tmp_path,
            "bronze.orders",
            "ingest",
            classifications={"email": ["pii", "email"], "ssn": ["pii", "ssn"]},
        )
        results = policy_apply_acquisition(_base_contract(), tmp_path)
        applied = results[0].actions_applied
        # Two columns classified.
        assert any(a == "pii_masking:2_columns" for a in applied)
        masking_file = (
            tmp_path / ".fluid" / "policies" / "bronze.orders" / "ingest_pii_masking.json"
        )
        assert masking_file.exists()
        body = json.loads(masking_file.read_text())
        assert "email" in body["masking"]
        assert "ssn" in body["masking"]

    def test_no_classifications_skips_masking(self, tmp_path: Path):
        results = policy_apply_acquisition(_base_contract(), tmp_path)
        skipped = results[0].skipped
        assert any("pii_masking" in s for s in skipped)
