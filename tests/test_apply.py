# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for fluid_build.cli.apply module."""

import argparse
import inspect
import json
import logging
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from fluid_build.cli._common import CLIError
from fluid_build.cli._release_signature import SIGNER_FLAGS
from fluid_build.cli.apply import _actions_from_source, register, run

logger = logging.getLogger("test_apply")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_args(**kwargs):
    defaults = {
        "contract": "contract.fluid.yaml",
        "env": None,
        "yes": True,
        "dry_run": False,
        "timeout": 120,
        "parallel_phases": False,
        "max_workers": 4,
        "rollback_strategy": "phase_complete",
        "require_approval": False,
        "backup_state": False,
        "validate_dependencies": False,
        "report": None,
        "report_format": "html",
        "metrics_export": "none",
        "notify": None,
        "verbose": False,
        "debug": False,
        "keep_temp_files": False,
        "profile": False,
        "workspace_dir": Path("."),
        "state_file": None,
        "config_override": None,
        "provider_config": None,
        # Explicit so the Mock() below does not auto-vivify it as a
        # truthy Mock — ``apply.run()`` routes ``--bundle`` through
        # ``validate_cli_path`` and a stray Mock would crash it.
        "bundle": None,
        # The release-signature flags, explicit for the same reason: a stray Mock is
        # truthy and reads as "--require-signed was given".
        "require_signed": False,
        **{flag: None for flag in SIGNER_FLAGS},
        "expect_release_digest": None,
    }
    defaults.update(kwargs)
    args = Mock()
    for k, v in defaults.items():
        setattr(args, k, v)
    return args


def _make_provider():
    provider = Mock()
    provider.apply.return_value = {"failed": 0, "applied": 2, "status": "success"}
    return provider


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------


class TestRegister:
    def test_register_adds_apply_command(self):
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)
        args = parser.parse_args(["apply", "contract.fluid.yaml"])
        assert args.contract == "contract.fluid.yaml"

    def test_register_dry_run_flag(self):
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)
        args = parser.parse_args(["apply", "contract.fluid.yaml", "--dry-run"])
        assert args.dry_run is True

    def test_register_env_flag(self):
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)
        args = parser.parse_args(["apply", "contract.fluid.yaml", "--env", "prod"])
        assert args.env == "prod"

    def test_register_rollback_strategy(self):
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)
        args = parser.parse_args(
            ["apply", "contract.fluid.yaml", "--rollback-strategy", "immediate"]
        )
        assert args.rollback_strategy == "immediate"


# ---------------------------------------------------------------------------
# _actions_from_source
# ---------------------------------------------------------------------------


class TestActionsFromSource:
    """It resolves actions from the copies ``run()`` gated, and opens no file."""

    @pytest.fixture(autouse=True)
    def _no_file_is_opened(self):
        refuse = Mock(side_effect=AssertionError("_actions_from_source re-read the source"))
        with (
            patch("fluid_build.cli.apply.read_json", new=refuse),
            patch("fluid_build.cli.apply.load_contract_with_overlay", new=refuse),
        ):
            yield

    def test_json_source_reads_actions(self):
        plan = {"actions": [{"op": "ensure_dataset"}, {"op": "ensure_table"}]}
        provider = _make_provider()

        actions = _actions_from_source(
            contract={"id": "test"}, plan_data=plan, provider=provider, logger=logger
        )

        assert len(actions) == 2
        assert actions[0]["op"] == "ensure_dataset"

    def test_yaml_source_uses_provider_plan(self):
        provider = Mock()
        provider.plan.return_value = [{"op": "s3.ensure_bucket"}]
        contract = {"id": "test"}

        actions = _actions_from_source(contract=contract, provider=provider, logger=logger)

        assert len(actions) == 1
        assert actions[0]["op"] == "s3.ensure_bucket"
        provider.plan.assert_called_once_with(contract, mode=None)

    def test_yaml_source_fallback_to_parser(self):
        # A spec-less mock with no plan() method
        provider = Mock(spec=[])

        actions = _actions_from_source(contract={"id": "test"}, provider=provider, logger=logger)

        assert isinstance(actions, list)

    def test_json_source_empty_actions(self):
        provider = _make_provider()

        actions = _actions_from_source(
            contract={"id": "test"}, plan_data={"actions": []}, provider=provider, logger=logger
        )

        assert actions == []

    def test_provider_plan_exception_falls_back(self):
        provider = Mock()
        provider.plan.side_effect = Exception("plan failed")

        actions = _actions_from_source(contract={"id": "test"}, provider=provider, logger=logger)

        assert isinstance(actions, list)

    def test_destructive_plan_replans_the_given_contract(self):
        """A replace re-plans the contract it is handed (the verified embedded
        copy), not ``plan_data["contract"]``, which ``--config-override``
        mutates after the gate."""
        verified = {"id": "verified"}
        plan = {"contract": {"id": "overridden"}, "actions": [{"op": "recorded"}]}
        provider = Mock()
        provider.plan.return_value = [{"op": "replanned"}]

        actions = _actions_from_source(
            contract=verified, plan_data=plan, provider=provider, logger=logger, mode="replace"
        )

        assert actions == [{"op": "replanned"}]
        provider.plan.assert_called_once_with(verified, mode="replace")

    def test_takes_keyword_arguments_only(self):
        """The old ``(path, env, provider, logger)`` call shape is refused: every
        parameter is keyword-only, so a positional call raises ``TypeError``."""
        params = inspect.signature(_actions_from_source).parameters
        assert {"contract", "provider", "logger"} <= set(params)
        positional = [n for n, p in params.items() if p.kind is not inspect.Parameter.KEYWORD_ONLY]
        assert positional == []


# ---------------------------------------------------------------------------
# run() - simple mode (hooks are imported locally inside run())
# ---------------------------------------------------------------------------


def _patch_hooks():
    """Return patch context for the three hooks imported inside apply.run()."""
    return (
        patch("fluid_build.cli.hooks.run_pre_apply", new=Mock(side_effect=lambda p, a, l: a)),
        patch("fluid_build.cli.hooks.run_post_apply", new=Mock()),
        patch("fluid_build.cli.hooks.run_on_error", new=Mock()),
    )


class TestRunSimpleMode:
    @pytest.fixture(autouse=True)
    def _stub_pre_apply_gate(self):
        """Stub the pre-apply contract gate for this class.

        ``fluid apply`` now runs a pre-0.7 rejection + JSON-schema
        validation gate on the loaded contract before any DDL (bug fix:
        an end-of-life / structurally-broken contract used to apply with
        exit 0). These unit tests feed deliberately minimal fixture dicts
        to exercise provider dispatch / report generation / mode handling
        — contract validity is covered by the validate tests and the
        dedicated gate tests — so the gate is stubbed out here.
        """
        with patch("fluid_build.cli.apply._gate_contract_for_apply", new=Mock()):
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

    def _minimal_contract(self):
        return {"id": "test-product", "name": "Test Product"}

    def test_run_dry_run_returns_0(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\nname: Test\n")
        args = _make_args(contract=str(contract_file), dry_run=True, yes=True)
        contract = self._minimal_contract()

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=_make_provider()):
                with patch(
                    "fluid_build.cli.apply._actions_from_source",
                    return_value=[{"op": "ensure_dataset"}],
                ):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        result = run(args, logger)
        assert result == 0

    def test_run_no_actions_returns_0(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\nname: Test\n")
        args = _make_args(contract=str(contract_file), yes=True)
        contract = self._minimal_contract()

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=_make_provider()):
                with patch("fluid_build.cli.apply._actions_from_source", return_value=[]):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        result = run(args, logger)
        assert result == 0

    def test_run_success_returns_0(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\nname: Test\n")
        args = _make_args(contract=str(contract_file), yes=True)
        contract = self._minimal_contract()
        actions = [{"op": "ensure_dataset"}]

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=_make_provider()):
                with patch("fluid_build.cli.apply._actions_from_source", return_value=actions):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        pre, post, on_err = _patch_hooks()
                        with pre, post, on_err:
                            result = run(args, logger)
        assert result == 0

    def test_run_failure_returns_1(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\nname: Test\n")
        args = _make_args(contract=str(contract_file), yes=True)
        contract = self._minimal_contract()
        actions = [{"op": "ensure_dataset"}]
        fail_provider = Mock()
        fail_provider.apply.side_effect = RuntimeError("boom")

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=fail_provider):
                with patch("fluid_build.cli.apply._actions_from_source", return_value=actions):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        pre, post, on_err = _patch_hooks()
                        with pre, post, on_err:
                            try:
                                result = run(args, logger)
                            except CLIError as exc:
                                # Provider error wrapped in CLIError — success
                                assert exc.exit_code == 1
                            except RuntimeError:
                                # Provider error re-raised directly — also acceptable
                                pass
                            else:
                                # run() returned instead of raising — must be non-zero
                                assert result != 0, (
                                    "run() should signal failure via CLIError, "
                                    "RuntimeError, or non-zero return code"
                                )

    def test_run_with_config_override(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\nname: Test\n")
        override = json.dumps({"region": "us-east-1"})
        args = _make_args(contract=str(contract_file), yes=True, config_override=override)
        contract = self._minimal_contract()

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=_make_provider()):
                with patch("fluid_build.cli.apply._actions_from_source", return_value=[]):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        result = run(args, logger)
        assert result == 0

    def test_run_with_invalid_config_override_raises_cli_error(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\nname: Test\n")
        args = _make_args(contract=str(contract_file), yes=True, config_override="{invalid-json")
        contract = self._minimal_contract()

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider") as mock_build_provider:
                with pytest.raises(CLIError) as excinfo:
                    run(args, logger)

        assert excinfo.value.exit_code == 2
        assert excinfo.value.event == "invalid_config_override"
        assert excinfo.value.message == "Invalid --config-override JSON"
        mock_build_provider.assert_not_called()

    def test_run_with_gcp_provider_detection(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\n")
        args = _make_args(contract=str(contract_file), yes=True)
        contract = {
            "id": "test",
            "exposes": [
                {
                    "binding": {
                        "platform": "gcp",
                        "location": {"project": "my-project"},
                    }
                }
            ],
        }

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=_make_provider()):
                with patch("fluid_build.cli.apply._actions_from_source", return_value=[]):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        result = run(args, logger)
        assert result == 0

    def test_run_with_aws_provider_detection(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\n")
        args = _make_args(contract=str(contract_file), yes=True)
        contract = {
            "id": "test",
            "exposes": [
                {
                    "binding": {
                        "platform": "aws",
                        "location": {"region": "us-east-1"},
                    }
                }
            ],
        }

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=_make_provider()):
                with patch("fluid_build.cli.apply._actions_from_source", return_value=[]):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        result = run(args, logger)
        assert result == 0

    def test_run_report_json_generated(self, tmp_path):
        contract_file = tmp_path / "contract.fluid.yaml"
        contract_file.write_text("id: test\nname: Test\n")
        report_file = tmp_path / "report.json"
        args = _make_args(
            contract=str(contract_file),
            yes=True,
            report=str(report_file),
            report_format="json",
        )
        contract = self._minimal_contract()
        actions = [{"op": "ensure_dataset"}]

        with patch("fluid_build.cli.apply.load_contract_with_overlay", return_value=contract):
            with patch("fluid_build.cli.apply.build_provider", return_value=_make_provider()):
                with patch("fluid_build.cli.apply._actions_from_source", return_value=actions):
                    with patch("fluid_build.cli.apply.RICH_AVAILABLE", False):
                        pre, post, on_err = _patch_hooks()
                        with pre, post, on_err:
                            result = run(args, logger)
        assert result == 0
