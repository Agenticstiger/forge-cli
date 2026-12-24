# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for fluid_build.cli.import_cmd — `fluid import` migration command.

These tests were previously part of test_init.py and test_init_extra_branches.py
under the name ``fluid init --scan``. The functionality moved verbatim into
``fluid import`` so tests were re-homed here with patched import paths.
"""

import argparse
import logging
from unittest.mock import MagicMock, patch

import pytest

from fluid_build.schema_manager import FluidSchemaManager


def _make_args(**overrides):
    defaults = dict(
        provider="local",
        target_dir=None,
        yes=True,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


@pytest.fixture
def logger():
    return logging.getLogger("test_import_cmd")


# ===========================================================================
# import_cmd.run — entry point (formerly scan_mode)
# ===========================================================================


class TestImportCmdRun:
    def test_no_project_detected_returns_1(self, logger):
        from fluid_build.cli.import_cmd import run

        args = _make_args(provider="local")
        with patch("fluid_build.cli.import_cmd.detect_project_type", return_value=None):
            result = run(args, logger)
        assert result == 1

    @patch("fluid_build.cli.import_cmd.show_migration_summary")
    @patch("fluid_build.cli.import_cmd.generate_contracts_from_scan")
    @patch("fluid_build.cli.import_cmd.show_scan_results")
    def test_scan_success_no_sensitive(
        self, _mock_results, mock_gen, _mock_summary, tmp_path, logger, monkeypatch
    ):
        from fluid_build.cli.import_cmd import run

        monkeypatch.chdir(tmp_path)
        args = _make_args(provider="local")
        mock_detector = MagicMock()
        mock_detector.scan.return_value = {
            "project_type": "sql",
            "metadata": {},
            "files": [],
            "sensitive_columns": [],
        }
        mock_gen.return_value = [
            {
                "fluidVersion": FluidSchemaManager.latest_bundled_version(),
                "kind": "DataProduct",
                "id": "garden.plants",
                "name": "c1",
                "metadata": {"owner": {"team": "garden"}},
                "exposes": [
                    {
                        "exposeId": "plants",
                        "kind": "table",
                        "binding": {
                            "platform": "local",
                            "format": "csv",
                            "location": {"path": "plants.csv"},
                        },
                        "contract": {"schema": [{"name": "plant_id", "type": "string"}]},
                    }
                ],
            }
        ]

        with patch("fluid_build.cli.import_cmd.detect_project_type", return_value=mock_detector):
            with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
                result = run(args, logger)
        assert result == 0

    @patch("fluid_build.cli.import_cmd.detect_project_type", side_effect=RuntimeError("scan boom"))
    def test_exception_returns_1(self, _mock_detect, logger):
        from fluid_build.cli.import_cmd import run

        args = _make_args()
        result = run(args, logger)
        assert result == 1

    @pytest.mark.parametrize("rich", [True, False])
    def test_a_contract_that_fails_validation_is_not_written(
        self, tmp_path, logger, capsys, monkeypatch, rich
    ):
        from rich.console import Console

        from fluid_build.cli import import_cmd

        (tmp_path / "plants.sql").write_text("SELECT 1")
        broken = {"fluidVersion": "0.7.6", "kind": "DataProduct", "id": "garden", "exposes": []}
        monkeypatch.setattr(import_cmd, "generate_contracts_from_scan", lambda *_a: [broken])
        monkeypatch.setattr(import_cmd, "RICH_AVAILABLE", rich)
        monkeypatch.setattr(import_cmd, "console", Console(width=400))

        assert import_cmd.run(_make_args(target_dir=str(tmp_path)), logger) == 1

        out = capsys.readouterr().out
        assert "No contract written" in out and "metadata" in out
        assert "Migration Complete" not in out
        assert not list(tmp_path.glob("*.fluid.yaml"))

    @pytest.mark.parametrize("provider", ["local", "gcp", "aws", "snowflake"])
    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("plants.sql", "SELECT 1"),
            ("main.tf", 'resource "google_bigquery_dataset" "garden" {}'),
            ("lake.tf", 'resource "snowflake_database" "garden" {}'),
            ("bucket.tf", 'resource "aws_s3_bucket" "garden" {}'),
        ],
    )
    def test_what_the_scan_writes_passes_validation(self, tmp_path, logger, provider, name, text):
        import yaml

        from fluid_build.cli.import_cmd import run
        from fluid_build.cli.validate import validate_loaded_contract

        (tmp_path / name).write_text(text)

        assert run(_make_args(target_dir=str(tmp_path), provider=provider), logger) == 0

        (written,) = tmp_path.glob("*.fluid.yaml")
        contract = yaml.safe_load(written.read_text(encoding="utf-8"))
        assert validate_loaded_contract(contract).errors == []

    def test_a_databricks_table_is_refused_for_what_the_scan_cannot_know(
        self, tmp_path, logger, capsys
    ):
        """A Databricks table needs a catalog, a schema and columns, and SQL files name none."""
        from fluid_build.cli.import_cmd import run

        (tmp_path / "plants.sql").write_text("SELECT 1")

        assert run(_make_args(target_dir=str(tmp_path), provider="databricks"), logger) == 1

        assert "No contract written" in capsys.readouterr().out
        assert not list(tmp_path.glob("*.fluid.yaml"))

    def test_bad_target_dir_returns_1(self, tmp_path, logger):
        """``--dir`` pointing to a non-existent path should fail fast."""
        from fluid_build.cli.import_cmd import run

        args = _make_args(target_dir=str(tmp_path / "does-not-exist"))
        result = run(args, logger)
        assert result == 1


# ===========================================================================
# show_scan_results
# ===========================================================================


class TestShowScanResults:
    def test_no_rich_prints_project_type(self):
        from fluid_build.cli.import_cmd import show_scan_results

        results = {"project_type": "dbt", "metadata": {}, "sensitive_columns": []}
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            with patch("fluid_build.cli.import_cmd.cprint") as mock_cprint:
                show_scan_results(results)
        calls = " ".join(str(c) for c in mock_cprint.call_args_list)
        assert "dbt" in calls

    def test_rich_terraform_type(self):
        from fluid_build.cli.import_cmd import show_scan_results

        results = {
            "project_type": "terraform",
            "metadata": {"files_count": 3, "target_platform": "aws"},
            "sensitive_columns": [],
        }
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", True):
            with patch("fluid_build.cli.import_cmd.console") as mock_con:
                mock_con.print = MagicMock()
                show_scan_results(results)
        mock_con.print.assert_called()

    def test_rich_sql_type(self):
        from fluid_build.cli.import_cmd import show_scan_results

        results = {
            "project_type": "sql",
            "metadata": {"files_count": 5},
            "sensitive_columns": [],
        }
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", True):
            with patch("fluid_build.cli.import_cmd.console") as mock_con:
                mock_con.print = MagicMock()
                show_scan_results(results)
        mock_con.print.assert_called()


# ===========================================================================
# detect_project_type
# ===========================================================================


class TestDetectProjectType:
    def test_detects_dbt(self, tmp_path):
        from fluid_build.cli.import_cmd import DbtDetector, detect_project_type

        (tmp_path / "dbt_project.yml").write_text("name: myproject\n")
        detector = detect_project_type(tmp_path)
        assert isinstance(detector, DbtDetector)

    def test_detects_terraform(self, tmp_path):
        from fluid_build.cli.import_cmd import TerraformDetector, detect_project_type

        (tmp_path / "main.tf").write_text("resource {}")
        detector = detect_project_type(tmp_path)
        assert isinstance(detector, TerraformDetector)

    def test_detects_sql(self, tmp_path):
        from fluid_build.cli.import_cmd import SqlFileDetector, detect_project_type

        (tmp_path / "query.sql").write_text("SELECT 1")
        detector = detect_project_type(tmp_path)
        assert isinstance(detector, SqlFileDetector)

    def test_returns_none_when_nothing_found(self, tmp_path):
        from fluid_build.cli.import_cmd import detect_project_type

        detector = detect_project_type(tmp_path)
        assert detector is None

    def test_dbt_takes_priority_over_sql(self, tmp_path):
        from fluid_build.cli.import_cmd import DbtDetector, detect_project_type

        (tmp_path / "dbt_project.yml").write_text("name: x\n")
        (tmp_path / "model.sql").write_text("SELECT 1")
        detector = detect_project_type(tmp_path)
        assert isinstance(detector, DbtDetector)


# ===========================================================================
# DbtDetector
# ===========================================================================


class TestDbtDetector:
    def test_can_detect_true(self, tmp_path):
        from fluid_build.cli.import_cmd import DbtDetector

        (tmp_path / "dbt_project.yml").write_text("name: x\n")
        assert DbtDetector().can_detect(tmp_path) is True

    def test_can_detect_false(self, tmp_path):
        from fluid_build.cli.import_cmd import DbtDetector

        assert DbtDetector().can_detect(tmp_path) is False


# ===========================================================================
# TerraformDetector
# ===========================================================================


class TestTerraformDetector:
    def test_can_detect_true(self, tmp_path):
        from fluid_build.cli.import_cmd import TerraformDetector

        (tmp_path / "main.tf").write_text("resource {}")
        assert TerraformDetector().can_detect(tmp_path) is True

    def test_can_detect_false(self, tmp_path):
        from fluid_build.cli.import_cmd import TerraformDetector

        assert TerraformDetector().can_detect(tmp_path) is False

    def test_scan_detects_gcp(self, tmp_path, logger):
        from fluid_build.cli.import_cmd import TerraformDetector

        (tmp_path / "main.tf").write_text('resource "google_bigquery_dataset" "ds" {}')
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = TerraformDetector().scan(tmp_path, logger)
        assert results["metadata"].get("target_platform") == "gcp"

    def test_scan_detects_snowflake(self, tmp_path, logger):
        from fluid_build.cli.import_cmd import TerraformDetector

        (tmp_path / "main.tf").write_text('resource "snowflake_database" "db" {}')
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = TerraformDetector().scan(tmp_path, logger)
        assert results["metadata"].get("target_platform") == "snowflake"

    def test_scan_returns_files_count(self, tmp_path, logger):
        from fluid_build.cli.import_cmd import TerraformDetector

        (tmp_path / "main.tf").write_text("resource {}")
        (tmp_path / "variables.tf").write_text("variable x {}")
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = TerraformDetector().scan(tmp_path, logger)
        assert results["metadata"]["files_count"] == 2

    # ---- .tf.json (OpenTofu autogen) -------------------------------------
    # Branch ``feat/opentofu-iac-autogen`` extended TerraformDetector to
    # also recognise ``.tf.json`` files: `fluid generate iac` emits those,
    # and a user re-importing their own emitted module must be picked up
    # by the migration detector. The HCL substring checks in ``scan`` do
    # not match JSON syntax, so a structural pass over the resource map
    # is required.

    def test_can_detect_tf_json(self, tmp_path):
        """``.tf.json`` (the format emitted by ``fluid generate iac``)
        is detected even when no ``.tf`` files are present."""
        import json as _json

        from fluid_build.cli.import_cmd import TerraformDetector

        (tmp_path / "main.tf.json").write_text(_json.dumps({"resource": {}}))
        assert TerraformDetector().can_detect(tmp_path) is True

    def test_scan_detects_gcp_from_tf_json(self, tmp_path, logger):
        """A ``.tf.json`` containing a ``google_bigquery_dataset`` resource
        sets target_platform to ``gcp`` — same outcome as the HCL form."""
        import json as _json

        from fluid_build.cli.import_cmd import TerraformDetector

        doc = {"resource": {"google_bigquery_dataset": {"ds": {"dataset_id": "x"}}}}
        (tmp_path / "main.tf.json").write_text(_json.dumps(doc))
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = TerraformDetector().scan(tmp_path, logger)
        assert results["metadata"].get("target_platform") == "gcp"

    def test_scan_detects_snowflake_from_tf_json(self, tmp_path, logger):
        """A ``.tf.json`` containing a ``snowflake_database`` resource
        sets target_platform to ``snowflake``."""
        import json as _json

        from fluid_build.cli.import_cmd import TerraformDetector

        doc = {"resource": {"snowflake_database": {"db": {"name": "X"}}}}
        (tmp_path / "main.tf.json").write_text(_json.dumps(doc))
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = TerraformDetector().scan(tmp_path, logger)
        assert results["metadata"].get("target_platform") == "snowflake"

    def test_scan_handles_malformed_tf_json(self, tmp_path, logger):
        """A corrupt ``.tf.json`` does not crash the scan — the
        malformed file is skipped and the count still reflects it."""
        from fluid_build.cli.import_cmd import TerraformDetector

        (tmp_path / "broken.tf.json").write_text("{not-valid-json")
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = TerraformDetector().scan(tmp_path, logger)
        # File was counted (broken or not), but no platform was extracted.
        assert results["metadata"]["files_count"] == 1
        assert "target_platform" not in results["metadata"]

    def test_scan_counts_tf_and_tf_json(self, tmp_path, logger):
        """Mixed-format projects count both file kinds toward the total."""
        import json as _json

        from fluid_build.cli.import_cmd import TerraformDetector

        (tmp_path / "main.tf").write_text("resource {}")
        (tmp_path / "generated.tf.json").write_text(_json.dumps({"resource": {}}))
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = TerraformDetector().scan(tmp_path, logger)
        assert results["metadata"]["files_count"] == 2


# ===========================================================================
# SqlFileDetector
# ===========================================================================


class TestSqlFileDetector:
    def test_can_detect_true(self, tmp_path):
        from fluid_build.cli.import_cmd import SqlFileDetector

        (tmp_path / "query.sql").write_text("SELECT 1")
        assert SqlFileDetector().can_detect(tmp_path) is True

    def test_can_detect_false_no_sql(self, tmp_path):
        from fluid_build.cli.import_cmd import SqlFileDetector

        assert SqlFileDetector().can_detect(tmp_path) is False

    def test_can_detect_false_when_dbt_exists(self, tmp_path):
        from fluid_build.cli.import_cmd import SqlFileDetector

        (tmp_path / "query.sql").write_text("SELECT 1")
        (tmp_path / "dbt_project.yml").write_text("name: x\n")
        assert SqlFileDetector().can_detect(tmp_path) is False

    def test_scan_lists_files(self, tmp_path, logger):
        from fluid_build.cli.import_cmd import SqlFileDetector

        (tmp_path / "a.sql").write_text("SELECT 1")
        (tmp_path / "b.sql").write_text("SELECT 2")
        with patch("fluid_build.cli.import_cmd.RICH_AVAILABLE", False):
            results = SqlFileDetector().scan(tmp_path, logger)
        assert results["project_type"] == "sql"
        assert results["metadata"]["files_count"] == 2


# ===========================================================================
# _safe_contract_filename — path-traversal guard
# ===========================================================================


class TestSafeContractFilename:
    def test_strips_parent_directory_components(self):
        from fluid_build.cli.import_cmd import _safe_contract_filename

        # A malicious dbt model named ../../evil must not be able to
        # escape the output directory.
        result = _safe_contract_filename("../../evil", 0)
        assert ".." not in result
        assert "/" not in result

    def test_normal_name_slugified(self):
        from fluid_build.cli.import_cmd import _safe_contract_filename

        result = _safe_contract_filename("customer_analytics", 0)
        assert result  # non-empty
        assert "/" not in result
        assert ".." not in result

    def test_empty_name_falls_back_to_index(self):
        from fluid_build.cli.import_cmd import _safe_contract_filename

        result = _safe_contract_filename("", 3)
        assert result == "contract-3"

    def test_absolute_path_stripped(self):
        from fluid_build.cli.import_cmd import _safe_contract_filename

        result = _safe_contract_filename("/etc/passwd", 0)
        assert "/" not in result
        assert "etc" not in result or result == "passwd"  # Path().name → "passwd", then slugified


# ===========================================================================
# register() — argparse wiring
# ===========================================================================


class TestRegister:
    def test_register_adds_import_subcommand(self):
        from fluid_build.cli.import_cmd import register

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)

        # Parse a known set of args to confirm the command is registered.
        args = parser.parse_args(["import", "--provider", "snowflake", "--yes"])
        assert args.cmd == "import"
        assert args.provider == "snowflake"
        assert args.yes is True
