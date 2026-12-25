# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Branch coverage tests for apply.py and orchestration.py."""

import argparse
import asyncio
import json
import logging
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.usefixtures("in_a_scratch_directory")

# ``apply.run()`` routes the positional ``contract`` arg through
# ``validate_cli_path`` (path-traversal hardening), which rejects a
# non-existent path before the mocked loader runs. These tests mock the
# loader / read_json, so file content is irrelevant — but the path must
# exist on disk with an accepted extension. Provide real throwaway files.
_REAL_CONTRACT = tempfile.NamedTemporaryFile(  # noqa: SIM115 — lives for the test session
    suffix=".fluid.yaml", delete=False, mode="w"
)
_REAL_CONTRACT.write("fluidVersion: '0.7.3'\nid: test\n")
_REAL_CONTRACT.close()
_REAL_CONTRACT_PATH = _REAL_CONTRACT.name

_REAL_PLAN = tempfile.NamedTemporaryFile(  # noqa: SIM115 — lives for the test session
    suffix=".json", delete=False, mode="w"
)
json.dump({"actions": [], "contract": {"name": "test"}}, _REAL_PLAN)
_REAL_PLAN.close()
_REAL_PLAN_PATH = _REAL_PLAN.name

# ---- Orchestration enums and dataclasses ----


class TestOrchestrationEnums:
    def test_execution_phase_values(self):
        from fluid_build.cli.orchestration import ExecutionPhase

        phases = list(ExecutionPhase)
        assert len(phases) >= 3

    def test_action_status_values(self):
        from fluid_build.cli.orchestration import ActionStatus

        statuses = list(ActionStatus)
        assert len(statuses) >= 3

    def test_rollback_strategy_values(self):
        from fluid_build.cli.orchestration import RollbackStrategy

        strategies = list(RollbackStrategy)
        assert len(strategies) >= 2

    def test_rollback_strategy_members(self):
        from fluid_build.cli.orchestration import RollbackStrategy

        vals = [s.value for s in RollbackStrategy]
        assert len(vals) >= 2


class TestExecutionAction:
    def test_create(self):
        from fluid_build.cli.orchestration import ActionStatus, ExecutionAction, ExecutionPhase

        action = ExecutionAction(
            id="act-1",
            phase=ExecutionPhase.VALIDATION,
            provider="local",
            operation="ensure_table",
            description="Create table",
        )
        assert action.id == "act-1"
        assert action.status == ActionStatus.PENDING

    def test_with_optional_fields(self):
        from fluid_build.cli.orchestration import ExecutionAction, ExecutionPhase

        action = ExecutionAction(
            id="act-2",
            phase=ExecutionPhase.INFRASTRUCTURE,
            provider="aws",
            operation="create_bucket",
            description="Create S3 bucket",
            dependencies=["act-1"],
            timeout_seconds=600,
            retry_count=5,
            rollback_operation="delete_bucket",
            metadata={"region": "us-east-1"},
        )
        assert action.timeout_seconds == 600
        assert action.retry_count == 5


class TestExecutionMetrics:
    def test_create_default(self):
        from fluid_build.cli.orchestration import ExecutionMetrics

        metrics = ExecutionMetrics()
        assert metrics.total_actions == 0
        assert metrics.successful_actions == 0
        assert metrics.failed_actions == 0

    def test_create_with_values(self):
        from fluid_build.cli.orchestration import ExecutionMetrics

        metrics = ExecutionMetrics(total_actions=10, successful_actions=8, failed_actions=2)
        assert metrics.total_actions == 10


class TestPhaseExecution:
    def test_create(self):
        from fluid_build.cli.orchestration import ActionStatus, ExecutionPhase, PhaseExecution

        phase = PhaseExecution(phase=ExecutionPhase.VALIDATION, actions=[])
        assert phase.status == ActionStatus.PENDING

    def test_with_parallel(self):
        from fluid_build.cli.orchestration import ExecutionPhase, PhaseExecution, RollbackStrategy

        phase = PhaseExecution(
            phase=ExecutionPhase.INFRASTRUCTURE,
            actions=[],
            parallel_execution=True,
            rollback_strategy=RollbackStrategy.PHASE_COMPLETE,
        )
        assert phase.parallel_execution is True


class TestExecutionPlan:
    def test_create(self):
        from fluid_build.cli.orchestration import ExecutionPlan

        plan = ExecutionPlan(contract_path="test.yaml", environment="dev", phases=[])
        assert plan.phases == []
        assert plan.global_timeout_minutes == 60

    def test_with_options(self):
        from fluid_build.cli.orchestration import ExecutionPlan, RollbackStrategy

        plan = ExecutionPlan(
            contract_path="test.yaml",
            environment="staging",
            phases=[],
            dry_run=True,
            parallel_phases=True,
            rollback_strategy=RollbackStrategy.PHASE_COMPLETE,
        )
        assert plan.dry_run is True


class TestExecutionContext:
    def test_create(self, tmp_path):
        from fluid_build.cli.orchestration import ExecutionContext, ExecutionPlan

        plan = ExecutionPlan(contract_path="test.yaml", environment="dev", phases=[])
        ctx = ExecutionContext(execution_id="test-123", contract={"name": "test"}, plan=plan)
        assert ctx.execution_id == "test-123"


# ---- FluidPlanGenerator ----


class TestFluidPlanGenerator:
    def test_init(self):
        from fluid_build.cli.orchestration import FluidPlanGenerator

        gen = FluidPlanGenerator(contract={"name": "test", "version": "1.0"}, environment="dev")
        assert gen.environment == "dev"

    def test_generate_execution_plan(self):
        from fluid_build.cli.orchestration import FluidPlanGenerator

        gen = FluidPlanGenerator(
            contract={"name": "test", "version": "1.0", "schema": {"fields": []}}, environment="dev"
        )
        plan = gen.generate_execution_plan("test.yaml")
        assert plan is not None
        assert hasattr(plan, "phases")

    def test_generate_plan_with_provider(self):
        from fluid_build.cli.orchestration import FluidPlanGenerator

        gen = FluidPlanGenerator(
            contract={
                "name": "test",
                "version": "1.0",
                "schema": {"fields": [{"name": "id", "type": "integer"}]},
                "exposes": [{"binding": {"platform": "gcp"}}],
            },
            environment="staging",
        )
        plan = gen.generate_execution_plan("test.yaml")
        assert plan is not None

    def test_detected_providers(self):
        from fluid_build.cli.orchestration import FluidPlanGenerator

        gen = FluidPlanGenerator(
            contract={
                "name": "test",
                "version": "1.0",
                "exposes": [{"binding": {"platform": "aws"}}],
                "builds": [{"execution": {"runtime": {"platform": "gcp"}}}],
            },
            environment="prod",
        )
        plan = gen.generate_execution_plan("test.yaml")
        assert plan is not None


# ---- FluidOrchestrationEngine ----


class TestFluidOrchestrationEngine:
    def test_init(self):
        from fluid_build.cli.orchestration import (
            ExecutionContext,
            ExecutionPlan,
            FluidOrchestrationEngine,
        )

        plan = ExecutionPlan(contract_path="test.yaml", environment="dev", phases=[])
        ctx = ExecutionContext(
            execution_id="test-123",
            contract={"name": "test"},
            plan=plan,
            logger=logging.getLogger("test"),
        )
        engine = FluidOrchestrationEngine(ctx)
        assert engine is not None

    def test_execute_empty_plan(self):
        from fluid_build.cli.orchestration import (
            ExecutionContext,
            ExecutionPlan,
            FluidOrchestrationEngine,
        )

        plan = ExecutionPlan(contract_path="test.yaml", environment="dev", phases=[])
        ctx = ExecutionContext(
            execution_id="test-123",
            contract={"name": "test"},
            plan=plan,
            logger=logging.getLogger("test"),
        )
        engine = FluidOrchestrationEngine(ctx)
        result = asyncio.run(engine.execute_plan())
        assert result is not None
        assert "success" in result or "execution_id" in result


# ---- Apply CLI ----


class TestApplyRegister:
    def test_register(self):
        from fluid_build.cli.apply import register

        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers()
        register(sub)

    def test_register_has_args(self):
        from fluid_build.cli.apply import register

        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers()
        register(sub)
        # Parse with apply subcommand
        args = parser.parse_args(["apply", "test.yaml", "--dry-run", "--yes"])
        assert args.dry_run is True


class TestActionsFromSource:
    def test_json_source(self):
        from fluid_build.cli.apply import _actions_from_source

        actions = _actions_from_source(
            contract={"name": "test"},
            plan_data={"actions": [{"op": "test"}]},
            provider=MagicMock(),
            logger=logging.getLogger("test"),
        )
        assert actions == [{"op": "test"}]

    def test_provider_plan_method(self):
        from fluid_build.cli.apply import _actions_from_source

        provider = MagicMock()
        provider.plan.return_value = [{"op": "create"}, {"op": "insert"}]
        actions = _actions_from_source(
            contract={"name": "test"}, provider=provider, logger=logging.getLogger("test")
        )
        assert len(actions) == 2

    def test_provider_plan_fails_fallback(self):
        from fluid_build.cli.apply import _actions_from_source

        provider = MagicMock()
        provider.plan.side_effect = Exception("plan failed")
        actions = _actions_from_source(
            contract={"name": "test"}, provider=provider, logger=logging.getLogger("test")
        )
        # Falls back to action parser or final fallback
        assert actions is not None

    def test_no_plan_method(self):
        from fluid_build.cli.apply import _actions_from_source

        provider = MagicMock(spec=[])  # no plan method
        actions = _actions_from_source(
            contract={"name": "test"}, provider=provider, logger=logging.getLogger("test")
        )
        assert actions is not None


def _make_simple_args(**overrides):
    """Helper to create args namespace for simple mode tests."""
    defaults = dict(
        contract=_REAL_CONTRACT_PATH,
        env="dev",
        dry_run=False,
        yes=True,
        verbose=False,
        debug=False,
        report=None,
        report_format="html",
        rollback_strategy="none",
        parallel_phases=False,
        timeout=60,
        metrics_export="none",
        notify=None,
        config_override=None,
        provider_config=None,
        bundle=None,
        workspace_dir=Path("."),
        state_file=None,
        keep_temp_files=False,
        profile=False,
        max_workers=4,
        require_approval=False,
        backup_state=False,
        validate_dependencies=False,
    )
    defaults.update(overrides)
    args = argparse.Namespace(**defaults)
    return args


class TestApplyRunSimple:
    """Tests for simple mode (no complex config keys)."""

    @pytest.fixture(autouse=True)
    def _stub_pre_apply_gate(self):
        """Stub the pre-apply contract gate — these unit tests feed
        deliberately minimal mock contracts to exercise provider
        detection / dispatch, not contract schema validity (covered by
        the validate tests + dedicated gate tests)."""
        with patch("fluid_build.cli.apply._gate_contract_for_apply", new=MagicMock()):
            yield

    @pytest.fixture(autouse=True)
    def _pin_native_engine(self):
        """Pin the native engine: these tests exercise its provider detection.

        ``fluid apply`` chooses the engine from the contract it loaded, so an
        aws / gcp / snowflake fixture would now route to the OpenTofu engine,
        as it does in production. These tests used to reach the native path
        only because the engine was chosen from a second read of the real
        local contract file while the native path applied the mocked one.
        """
        with patch(
            "fluid_build.cli._apply_opentofu_engine.resolve_apply_engine",
            return_value="native",
        ):
            yield

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_run_dry_run_simple(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_build.return_value = mock_provider
        args = _make_simple_args(dry_run=True)
        result = run(args, logging.getLogger("test"))
        assert result == 0

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_run_apply_success(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 0, "applied": 1, "results": []}
        mock_build.return_value = mock_provider
        args = _make_simple_args()
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                result = run(args, logging.getLogger("test"))
                assert result == 0

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_run_apply_failure(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 1, "applied": 0, "error": "failed"}
        mock_build.return_value = mock_provider
        args = _make_simple_args()
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                result = run(args, logging.getLogger("test"))
                assert result == 1

    @patch("fluid_build.cli.apply._actions_from_source", return_value=[])
    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_run_no_actions(self, mock_load, mock_build, _mock_actions):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_build.return_value = MagicMock()
        args = _make_simple_args()
        result = run(args, logging.getLogger("test"))
        assert result == 0

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_detect_aws_provider(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {
            "name": "test",
            "version": "1.0",
            "exposes": [
                {
                    "binding": {
                        "platform": "aws",
                        "location": {"project": "123456", "region": "us-east-1"},
                    }
                }
            ],
        }
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 0, "applied": 1, "results": []}
        mock_build.return_value = mock_provider
        args = _make_simple_args()
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                run(args, logging.getLogger("test"))
                # Check aws was detected
                mock_build.assert_called_once()
                call_args = mock_build.call_args
                assert call_args[0][0] == "aws"

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_detect_gcp_provider(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {
            "name": "test",
            "version": "1.0",
            "exposes": [{"binding": {"platform": "gcp", "location": {"project": "my-project"}}}],
        }
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 0, "applied": 1, "results": []}
        mock_build.return_value = mock_provider
        args = _make_simple_args()
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                run(args, logging.getLogger("test"))
                call_args = mock_build.call_args
                assert call_args[0][0] == "gcp"

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_detect_provider_from_builds(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {
            "name": "test",
            "version": "1.0",
            "builds": [{"execution": {"runtime": {"platform": "snowflake"}}}],
        }
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 0, "applied": 1, "results": []}
        mock_build.return_value = mock_provider
        args = _make_simple_args()
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                run(args, logging.getLogger("test"))
                call_args = mock_build.call_args
                assert call_args[0][0] == "snowflake"

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_config_override(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 0, "applied": 1, "results": []}
        mock_build.return_value = mock_provider
        args = _make_simple_args(config_override='{"extra": "val"}')
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                result = run(args, logging.getLogger("test"))
                assert result == 0

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_report_json(self, mock_load, mock_build, tmp_path):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 0, "applied": 1, "results": []}
        mock_build.return_value = mock_provider
        report_path = tmp_path / "report.json"
        args = _make_simple_args(report=str(report_path), report_format="json")
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                result = run(args, logging.getLogger("test"))
                assert result == 0
                assert report_path.exists()

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_report_html(self, mock_load, mock_build, tmp_path):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.return_value = {"failed": 0, "applied": 1, "results": []}
        mock_build.return_value = mock_provider
        report_path = tmp_path / "report.html"
        args = _make_simple_args(report=str(report_path), report_format="html")
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_post_apply"):
                result = run(args, logging.getLogger("test"))
                assert result == 0
                assert report_path.exists()

    @patch("fluid_build.cli.apply.build_provider")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_apply_exception_on_error_hook(self, mock_load, mock_build):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0"}
        mock_provider = MagicMock()
        mock_provider.plan.return_value = [{"op": "ensure_table"}]
        mock_provider.apply.side_effect = RuntimeError("provider failed")
        mock_build.return_value = mock_provider
        args = _make_simple_args(debug=True)
        with patch("fluid_build.cli.hooks.run_pre_apply", return_value=[{"op": "ensure_table"}]):
            with patch("fluid_build.cli.hooks.run_on_error"):
                with pytest.raises(Exception):
                    run(args, logging.getLogger("test"))

    @patch(
        "fluid_build.cli.apply.load_contract_with_overlay",
        side_effect=FileNotFoundError("not found"),
    )
    def test_run_contract_not_found(self, _mock_load):
        from fluid_build.cli.apply import run

        args = _make_simple_args()
        with pytest.raises(Exception):
            run(args, logging.getLogger("test"))


class TestApplyRunComplex:
    """Tests for complex orchestration mode."""

    @pytest.fixture(autouse=True)
    def _stub_pre_apply_gate(self):
        """Stub the pre-apply contract gate — these unit tests feed
        minimal mock contracts to exercise the orchestration engine
        path, not contract schema validity."""
        with patch("fluid_build.cli.apply._gate_contract_for_apply", new=MagicMock()):
            yield

    @patch("fluid_build.cli.apply.FluidOrchestrationEngine")
    @patch("fluid_build.cli.apply.FluidPlanGenerator")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_complex_dry_run(self, mock_load, mock_plangen, _mock_engine_cls):
        from fluid_build.cli.apply import run

        mock_load.return_value = {
            "name": "test",
            "version": "1.0",
            "infrastructure": {"provider": "aws"},
        }
        mock_plan = MagicMock()
        mock_plan.phases = []
        mock_plangen.return_value.generate_execution_plan.return_value = mock_plan
        args = _make_simple_args(dry_run=True)
        result = run(args, logging.getLogger("test"))
        assert result == 0

    @patch("fluid_build.cli.apply.FluidOrchestrationEngine")
    @patch("fluid_build.cli.apply.FluidPlanGenerator")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_complex_runs_where_no_event_loop_was_set(self, mock_load, mock_plangen, mock_engine):
        """``asyncio.get_event_loop()`` raises there, as it always does on Python 3.14."""
        import asyncio
        from unittest.mock import AsyncMock

        from fluid_build.cli.apply import run

        mock_load.return_value = {
            "name": "test",
            "version": "1.0",
            "infrastructure": {"provider": "aws"},
        }
        mock_plan = MagicMock()
        mock_plan.phases = []
        mock_plangen.return_value.generate_execution_plan.return_value = mock_plan
        done = AsyncMock(return_value={"success": True, "phases_executed": 2})
        mock_engine.return_value.execute_plan = done
        asyncio.set_event_loop(None)
        assert run(_make_simple_args(), logging.getLogger("test")) == 0
        done.assert_awaited_once()

    @patch("asyncio.run")
    @patch("fluid_build.cli.apply.FluidOrchestrationEngine")
    @patch("fluid_build.cli.apply.FluidPlanGenerator")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_complex_success(self, mock_load, mock_plangen, _mock_engine_cls, mock_arun):
        from fluid_build.cli.apply import run

        mock_load.return_value = {
            "name": "test",
            "version": "1.0",
            "infrastructure": {"provider": "aws"},
        }
        mock_plan = MagicMock()
        mock_plan.phases = []
        mock_plangen.return_value.generate_execution_plan.return_value = mock_plan

        mock_arun.return_value = {"success": True, "phases_executed": 2}

        args = _make_simple_args()
        result = run(args, logging.getLogger("test"))
        assert result == 0

    @patch("asyncio.run")
    @patch("fluid_build.cli.apply.FluidOrchestrationEngine")
    @patch("fluid_build.cli.apply.FluidPlanGenerator")
    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_complex_failure(self, mock_load, mock_plangen, _mock_engine_cls, mock_arun):
        from fluid_build.cli.apply import run

        mock_load.return_value = {"name": "test", "version": "1.0", "sources": [{"type": "kafka"}]}
        mock_plan = MagicMock()
        mock_plan.phases = []
        mock_plangen.return_value.generate_execution_plan.return_value = mock_plan

        mock_arun.return_value = {"success": False, "error": "deploy failed"}

        args = _make_simple_args()
        result = run(args, logging.getLogger("test"))
        assert result == 1

    def test_keyboard_interrupt(self):
        from fluid_build.cli.apply import run

        args = _make_simple_args()
        with patch(
            "fluid_build.cli.apply.load_contract_with_overlay", side_effect=KeyboardInterrupt()
        ):
            result = run(args, logging.getLogger("test"))
            assert result == 130

    @patch("fluid_build.cli.apply.load_contract_with_overlay")
    def test_json_plan_input(self, _mock_load):
        from fluid_build.cli.apply import run
        from fluid_build.forge.core.plan_digest import inject_digests

        args = _make_simple_args(contract=_REAL_PLAN_PATH, dry_run=True)
        # Post-Phase-6B, plan.json MUST carry planDigest for the stage-7
        # verification gate. Stamp one in so this test exercises the
        # happy path of digest verification alongside the JSON-load branch.
        plan_data = inject_digests(
            {
                "contract": {"name": "test"},
                "plan": {
                    "contract_path": "test.yaml",
                    "environment": "dev",
                    "phases": [],
                },
            },
            bundle_path=None,
        )
        with patch("fluid_build.cli.apply.read_json", return_value=plan_data):
            result = run(args, logging.getLogger("test"))
            assert result == 0


class TestApplyDisplayHelpers:
    def test_display_execution_plan(self):
        from fluid_build.cli.apply import _display_execution_plan
        from fluid_build.cli.orchestration import ExecutionPlan

        plan = ExecutionPlan(contract_path="test.yaml", environment="dev", phases=[])
        _display_execution_plan(plan, None, logging.getLogger("test"))

    def test_display_dry_run_summary(self):
        from fluid_build.cli.apply import _display_dry_run_summary
        from fluid_build.cli.orchestration import ExecutionPlan

        plan = ExecutionPlan(contract_path="test.yaml", environment="dev", phases=[])
        _display_dry_run_summary(plan, None, logging.getLogger("test"))
