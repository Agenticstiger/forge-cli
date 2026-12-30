# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt manifest.json importer tests.

Fixtures under ``tests/cli/fixtures/dbt_manifests/`` are hand-crafted,
modeled on ``dbt parse`` output of dbt-core's jaffle-shop demo (manifest
schema v12, dbt 1.8.x, snowflake adapter), reduced to the fields the
importer consumes. v10/v11 are minimal duckdb variants; v8 exists only to
exercise the minimum-schema-version gate.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build._schema_versions import is_newer_than_default
from fluid_build.cli.import_workflow import DbtManifestImporter, get_importer
from fluid_build.schema_manager import FluidSchemaManager

FIXTURES = Path(__file__).parent / "fixtures" / "dbt_manifests"


@pytest.fixture(scope="module")
def schema_manager() -> FluidSchemaManager:
    return FluidSchemaManager()


@pytest.fixture(scope="module")
def v12_contract() -> tuple[Dict[str, Any], Any]:
    return DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v12.json"))


def _expose(contract: Dict[str, Any], expose_id: str) -> Dict[str, Any]:
    return next(e for e in contract["exposes"] if e["exposeId"] == expose_id)


def _column(expose: Dict[str, Any], name: str) -> Dict[str, Any]:
    return next(c for c in expose["contract"]["schema"] if c["name"] == name)


def _project_dir(tmp_path: Path, with_catalog: bool = True) -> Path:
    """Materialize the v12 fixture as a real dbt project layout."""
    project = tmp_path / "jaffle_shop"
    (project / "target").mkdir(parents=True)
    (project / "models").mkdir()
    (project / "dbt_project.yml").write_text("name: jaffle_shop\nversion: '1.0'\n")
    shutil.copy(FIXTURES / "manifest_v12.json", project / "target" / "manifest.json")
    if with_catalog:
        shutil.copy(FIXTURES / "catalog_v12.json", project / "target" / "catalog.json")
    return project


# ── Registry ────────────────────────────────────────────────────────────


class TestRegistry:
    def test_dbt_importer_registered(self):
        assert get_importer("dbt") is not None

    def test_can_import_project_dir_and_manifest_path(self, tmp_path: Path):
        importer = DbtManifestImporter()
        project = _project_dir(tmp_path)
        assert importer.can_import(str(project))
        assert importer.can_import(str(project / "target" / "manifest.json"))
        assert not importer.can_import(str(tmp_path / "not-a-project"))


# ── v12 happy path — faithful brownfield conversion ─────────────────────


class TestV12Import:
    def test_no_five_model_cap(self, v12_contract):
        contract, _ = v12_contract
        # 6 models + 1 seed survive (ephemeral + disabled + foreign-package don't).
        assert len(contract["exposes"]) == 7 > 5
        assert {e["exposeId"] for e in contract["exposes"]} == {
            "stg_orders",
            "stg_customers",
            "stg_payments",
            "orders",
            "customers",
            "order_payments",
            "raw_country_codes",
        }

    def test_layer_and_product_type_from_folders(self, v12_contract):
        contract, _ = v12_contract
        # marts present → most-downstream layer wins: Gold ↔ CDP.
        assert contract["metadata"]["layer"] == "Gold"
        assert contract["metadata"]["productType"] == "CDP"
        assert contract["id"] == "gold.jaffle_shop"
        assert _expose(contract, "stg_orders")["labels"]["dbt-layer"] == "staging"
        assert _expose(contract, "orders")["labels"]["dbt-layer"] == "marts"

    def test_columns_typed_from_manifest_data_type(self, v12_contract):
        contract, _ = v12_contract
        stg_orders = _expose(contract, "stg_orders")
        assert _column(stg_orders, "order_id")["type"] == "number(38,0)"
        assert _column(stg_orders, "status")["type"] == "varchar"  # character varying
        assert _column(stg_orders, "loaded_at")["type"] == "timestamptz"
        # Unmappable warehouse type honestly defaults to string.
        assert _column(stg_orders, "geo_cell")["type"] == "string"

    def test_ref_derived_lineage_recorded(self, v12_contract):
        contract, _ = v12_contract
        orders = _expose(contract, "orders")
        assert orders["labels"]["dbt-depends-on"] == "stg_orders,int_order_payments"
        build = contract["builds"][0]
        assert build["engine"] == "dbt"
        step = next(t for t in build["transformations"] if t["name"] == "orders")
        assert step["model"] == "models/marts/orders.sql"
        assert step["outputs"] == ["orders"]
        assert set(build["outputs"]) == {e["exposeId"] for e in contract["exposes"]}

    def test_materialized_to_physical_hints(self, v12_contract):
        contract, _ = v12_contract
        assert _expose(contract, "stg_orders")["kind"] == "view"
        assert _expose(contract, "orders")["kind"] == "table"
        materializations = contract["builds"][0]["properties"]["materializations"]
        assert materializations["orders"] == "table"
        assert materializations["stg_orders"] == "view"
        assert materializations["order_payments"] == "incremental"
        binding = _expose(contract, "orders")["binding"]
        assert binding["platform"] == "snowflake"
        assert binding["format"] == "snowflake_table"
        assert binding["location"] == {
            "database": "ANALYTICS",
            "schema": "JAFFLE",
            "table": "orders",
        }
        assert _expose(contract, "stg_orders")["binding"]["format"] == "snowflake_view"

    def test_ephemeral_disabled_and_foreign_models_excluded(self, v12_contract):
        contract, report = v12_contract
        expose_ids = {e["exposeId"] for e in contract["exposes"]}
        assert "int_order_payments" not in expose_ids  # ephemeral
        assert "deprecated_orders" not in expose_ids  # disabled
        assert "audit_helper" not in expose_ids  # foreign package
        assert any("deprecated_orders" in u for u in report.unsupported)
        assert any("ephemeral" in n for n in report.notes)
        assert any("dbt_audit_pkg" in n for n in report.notes)


# ── tests → dq.rules[] via the SHARED reverse table ─────────────────────


class TestDqRuleRecovery:
    def test_rules_recovered_through_shared_reverse_table(self, v12_contract):
        contract, _ = v12_contract
        rules = _expose(contract, "stg_orders")["contract"]["dq"]["rules"]
        by_type = {r["type"]: r for r in rules}
        assert by_type["completeness"]["selector"] == "order_id"  # not_null
        assert by_type["uniqueness"]["selector"] == "order_id"  # unique
        assert by_type["valid_values"]["selector"] == "status"  # accepted_values
        # dbt severity WARN survives.
        assert by_type["valid_values"]["severity"] == "warn"
        assert by_type["completeness"]["severity"] == "error"

    def test_valid_values_description_round_trips(self, v12_contract):
        """The emitted description is the exact shape _test_mapping parses back."""
        import fluid_build.engines.dbt._test_mapping as _tm

        contract, _ = v12_contract
        rules = _expose(contract, "stg_orders")["contract"]["dq"]["rules"]
        rule = next(r for r in rules if r["type"] == "valid_values")
        assert _tm.valid_values(rule) == ["placed", "shipped", "completed", "returned"]

    def test_recency_maps_to_freshness_with_iso_window(self, v12_contract):
        contract, _ = v12_contract
        rules = _expose(contract, "orders")["contract"]["dq"]["rules"]
        rule = next(r for r in rules if r["type"] == "freshness")
        assert rule["window"] == "P1D"  # datepart=day interval=1
        assert rule["selector"] == "most_recent_order_at"

    def test_expression_is_true_maps_to_accuracy(self, v12_contract):
        contract, _ = v12_contract
        rules = _expose(contract, "order_payments")["contract"]["dq"]["rules"]
        rule = next(r for r in rules if r["type"] == "accuracy")
        assert "amount >= 0" in rule["description"]

    def test_importer_consumes_the_shared_hook_not_a_private_table(self, monkeypatch):
        """Patching _test_mapping.test_to_rule_type must flow through — proves
        the importer reuses the shared module rather than a 4th mapper."""
        import fluid_build.engines.dbt._test_mapping as _tm

        monkeypatch.setattr(_tm, "REVERSE_TEST_TO_RULE", {"not_null": "uniqueness"})
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v11.json"))
        rules = _expose(contract, "items")["contract"]["dq"]["rules"]
        assert [r["type"] for r in rules] == ["uniqueness"]  # remapped via the table

    def test_unknown_and_singular_tests_reported_unsupported(self, v12_contract):
        _, report = v12_contract
        assert any("is_even" in u for u in report.unsupported)
        assert any("assert_positive_totals" in u for u in report.unsupported)


# ── PK / FK / range recovery (datacontract-cli borrow) ──────────────────


class TestConstraintRecovery:
    def test_pk_from_unique_plus_not_null_tests(self, v12_contract):
        contract, _ = v12_contract
        col = _column(_expose(contract, "stg_orders"), "order_id")
        assert col["semanticType"] == "identifier"
        assert col["required"] is True

    def test_pk_from_model_level_constraints(self, tmp_path):
        contract, _ = DbtManifestImporter().import_to_contract(str(_project_dir(tmp_path)))
        col = _column(_expose(contract, "customers"), "customer_id")
        assert col["semanticType"] == "identifier"

    def test_fk_recovered_from_relationships_test(self, v12_contract):
        contract, report = v12_contract
        col = _column(_expose(contract, "orders"), "customer_id")
        assert col["validationRules"] == [
            {
                "type": "custom",
                "constraint": "references customers.customer_id",
                "message": "customer_id must exist in customers.customer_id",
            }
        ]
        assert any("FK recovered" in n for n in report.notes)

    def test_range_recovered_from_between_test(self, v12_contract):
        contract, _ = v12_contract
        col = _column(_expose(contract, "order_payments"), "amount")
        assert col["validationRules"] == [{"type": "range", "constraint": ">= 0 and <= 100000"}]


# ── sources → consumes[] ────────────────────────────────────────────────


class TestConsumes:
    def test_sources_become_consumes(self, v12_contract):
        contract, _ = v12_contract
        consumes = {(c["productId"], c["exposeId"]): c for c in contract["consumes"]}
        assert set(consumes) == {
            ("source.raw_jaffle", "orders"),
            ("source.raw_jaffle", "customers"),
            ("source.raw_jaffle", "payments"),
        }

    def test_source_freshness_maps_to_qos(self, v12_contract):
        contract, _ = v12_contract
        by_id = {c["exposeId"]: c for c in contract["consumes"]}
        # error_after takes precedence over warn_after.
        assert by_id["orders"]["qosExpectations"] == {"freshnessMax": "PT24H"}
        # warn_after fallback when error_after absent.
        assert by_id["payments"]["qosExpectations"] == {"freshnessMax": "P1D"}
        assert "qosExpectations" not in by_id["customers"]  # no freshness config


# ── catalog.json overlay ────────────────────────────────────────────────


class TestCatalogOverlay:
    def test_catalog_types_win_case_insensitively(self, tmp_path):
        contract, _ = DbtManifestImporter().import_to_contract(str(_project_dir(tmp_path)))
        orders = _expose(contract, "orders")
        # Manifest had data_type=None; Snowflake catalog names are UPPERCASE.
        assert _column(orders, "order_id")["type"] == "number(38,0)"
        assert _column(orders, "most_recent_order_at")["type"] == "timestamp_ntz"
        assert _column(_expose(contract, "customers"), "full_name")["type"] == "varchar(255)"

    def test_catalog_only_columns_are_added(self, tmp_path):
        contract, _ = DbtManifestImporter().import_to_contract(str(_project_dir(tmp_path)))
        names = [c["name"] for c in _expose(contract, "customers")["contract"]["schema"]]
        assert "SEGMENT" in names  # present only in catalog.json

    def test_without_catalog_types_default_and_are_reported(self, v12_contract):
        contract, report = v12_contract
        assert _column(_expose(contract, "orders"), "order_id")["type"] == "string"
        assert any("catalog.json not found" in d for d in report.required_defaults)
        assert any("orders.order_id" in d for d in report.required_defaults)


# ── schema-version matrix + gate ────────────────────────────────────────


class TestVersionMatrix:
    @pytest.mark.parametrize("fixture", ["manifest_v10.json", "manifest_v11.json"])
    def test_v10_v11_parse_and_map(self, fixture):
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / fixture))
        assert {e["exposeId"] for e in contract["exposes"]} == {"stg_items", "items"}
        # v10 fixture has no attached_node — depends_on fallback must resolve it.
        rules = _expose(contract, "items")["contract"]["dq"]["rules"]
        assert [r["type"] for r in rules] == ["completeness"]
        assert contract["consumes"][0]["productId"] == "source.raw"

    def test_v8_rejected_by_min_version_gate(self):
        with pytest.raises(ValueError, match="v8.*minimum.*v9"):
            DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v8_too_old.json"))

    def test_missing_manifest_advises_dbt_parse(self, tmp_path):
        (tmp_path / "dbt_project.yml").write_text("name: empty\n")
        with pytest.raises(FileNotFoundError, match="dbt parse"):
            DbtManifestImporter().import_to_contract(str(tmp_path))


# ── every emitted contract passes fluid validate ────────────────────────


class TestEveryContractValidates:
    @pytest.mark.parametrize(
        "fixture", ["manifest_v10.json", "manifest_v11.json", "manifest_v12.json"]
    )
    def test_schema_valid_direct_manifest(self, fixture, schema_manager):
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / fixture))
        assert contract["fluidVersion"] == type(schema_manager).latest_bundled_version()
        result = schema_manager.validate_contract(
            contract, contract["fluidVersion"], offline_only=True
        )
        assert result.is_valid, result.errors

    def test_schema_valid_project_dir_with_catalog(self, tmp_path, schema_manager):
        contract, _ = DbtManifestImporter().import_to_contract(str(_project_dir(tmp_path)))
        result = schema_manager.validate_contract(
            contract, contract["fluidVersion"], offline_only=True
        )
        assert result.is_valid, result.errors

    @staticmethod
    def _fluid_validate(tmp_path: Path, contract: Dict[str, Any]) -> tuple[int, str]:
        out = tmp_path / "contract.fluid.yaml"
        out.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        # The composition rule scans the contract's workspace for its upstreams, up to
        # the first boundary; without one it climbs over every test's temp directory.
        (tmp_path / ".git").mkdir()
        proc = subprocess.run(
            [sys.executable, "-m", "fluid_build.cli", "validate", str(out)],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=120,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_fluid_validate_cli_passes_end_to_end(self, tmp_path):
        """The real ``fluid validate`` accepts the emitted YAML and has nothing to note on it,
        without the three semantics a Snowflake semantic view cannot hold (the next test)."""
        contract, _ = DbtManifestImporter().import_to_contract(str(_project_dir(tmp_path)))
        semantics = _expose(contract, "orders")["semantics"]
        for part, name in (
            ("dimensions", "loaded_microbatch"),
            ("measures", "last_order_total"),
            ("metrics", "revenue_growth"),
        ):
            semantics[part] = [entry for entry in semantics[part] if entry["name"] != name]
        rc, output = self._fluid_validate(tmp_path, contract)
        assert rc == 0, output
        assert "no semantic view is written for it" not in output

    def test_fluid_validate_cli_notes_what_a_snowflake_semantic_view_cannot_hold(self, tmp_path):
        """A dbt project's semantics can say more than a Snowflake semantic view holds. The
        emitted YAML is accepted: one note names the table that gets no view and the first of
        the three fields, and counts the others."""
        contract, _ = DbtManifestImporter().import_to_contract(str(_project_dir(tmp_path)))
        rc, output = self._fluid_validate(tmp_path, contract)
        assert rc == 0, output
        assert output.count("no semantic view is written for it") == 1, output
        assert "exposes[orders] semantics.dimensions[1].expr reads 'loaded_microbatch'" in output
        assert "(and 2 more)" in output


class TestDatabricksRuntimePlatform:
    """A dbt build that writes a Databricks table names where it runs, or fluid validate
    refuses it (``contract_dbt_runtime_platform``)."""

    @staticmethod
    def _import(tmp_path: Path, adapter: str) -> tuple[Dict[str, Any], Any]:
        manifest = json.loads((FIXTURES / "manifest_v12.json").read_text(encoding="utf-8"))
        manifest["metadata"]["adapter_type"] = adapter
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return DbtManifestImporter().import_to_contract(str(path))

    def test_a_databricks_project_runs_on_this_machine_and_says_so(self, tmp_path):
        from fluid_build.engines.dbt import _types

        contract, report = self._import(tmp_path, "databricks")
        build = contract["builds"][0]
        assert build["execution"] == {"runtime": {"platform": "local"}}
        assert _types.runtime_platform_unset_for_databricks(build, contract) is None
        assert any("execution.runtime.platform is local" in note for note in report.notes)

    @pytest.mark.parametrize("adapter", ["snowflake", "bigquery", "redshift", "duckdb"])
    def test_another_adapter_gets_no_execution_block(self, tmp_path, adapter):
        contract, report = self._import(tmp_path, adapter)
        assert "execution" not in contract["builds"][0]
        assert not any("runtime.platform" in note for note in report.notes)


# ── legacy directory-scan routing (single dbt path, no fidelity split) ──


def _scan_args(target_dir: Path) -> argparse.Namespace:
    return argparse.Namespace(
        tool=None,
        source=None,
        out_path=None,
        provider="local",
        target_dir=str(target_dir),
        yes=True,
    )


class TestLegacyScanRouting:
    def test_scan_routes_to_manifest_importer_when_manifest_exists(self, tmp_path):
        from fluid_build.cli import import_cmd

        project = _project_dir(tmp_path)
        rc = import_cmd.run(_scan_args(project), logging.getLogger("test"))
        assert rc == 0
        # The manifest importer wrote its contract into the scanned dir …
        written = project / "contract.gold.jaffle_shop.fluid.yaml"
        assert written.exists()
        contract = yaml.safe_load(written.read_text(encoding="utf-8"))
        # … with manifest fidelity (typed columns).
        orders = _expose(contract, "orders")
        assert _column(orders, "order_id")["type"] == "number(38,0)"

    def test_explicit_tool_mode_writes_contract(self, tmp_path, monkeypatch):
        from fluid_build.cli._import_workflow_handler import run_import_from_tool

        project = _project_dir(tmp_path)
        monkeypatch.chdir(tmp_path)
        args = argparse.Namespace(out_path=str(tmp_path / "out.fluid.yaml"))
        rc = run_import_from_tool(args, logging.getLogger("test"), tool="dbt", source=str(project))
        assert rc == 0
        assert (tmp_path / "out.fluid.yaml").exists()


class TestAProjectWithoutAManifest:
    """The SQL files name no column type, test, group or owner, so there is nothing to make a
    contract from: the import stops and names the next command."""

    @staticmethod
    def _project(root: Path) -> Path:
        project = root / "garden shop"
        (project / "models").mkdir(parents=True)
        (project / "dbt_project.yml").write_text("name: garden\nversion: '1.0'\n")
        (project / "models" / "plants.sql").write_text("SELECT plant_id, email FROM raw.plants\n")
        return project

    @pytest.mark.parametrize("yes", [True, False])
    def test_the_directory_import_refuses_it_and_writes_nothing(self, tmp_path, capsys, yes):
        from fluid_build.cli import import_cmd
        from fluid_build.cli._errors import SchemaValidationError

        project = self._project(tmp_path)
        before = sorted(project.rglob("*"))
        args = _scan_args(project)
        args.yes = yes

        with pytest.raises(SchemaValidationError) as refused:
            import_cmd.run(args, logging.getLogger("test"))

        assert "no target/manifest.json" in refused.value.what
        assert "`dbt parse`" in refused.value.fix
        assert "target-path" in refused.value.fix
        # A path with a space is quoted.
        assert f"`fluid import dbt '{project.resolve()}'`" in refused.value.fix
        assert sorted(project.rglob("*")) == before
        assert "Migration Complete" not in capsys.readouterr().out

    def test_the_command_exits_1_with_the_next_step(self, tmp_path, capsys):
        from fluid_build.cli import main

        project = self._project(tmp_path)

        assert main(["import", "--dir", str(project), "--yes"]) == 1

        captured = capsys.readouterr()
        flat = " ".join((captured.out + captured.err).split())
        assert "dbt parse" in flat
        assert "Migration Complete" not in flat
        assert not list(project.glob("*.fluid.yaml"))


# ── ImportReport accounting ─────────────────────────────────────────────


class TestImportReport:
    def test_every_model_and_source_accounted(self, v12_contract):
        contract, report = v12_contract
        for expose in contract["exposes"]:
            uid_name = expose["labels"]["dbt-unique-id"].rsplit(".", 1)[-1]
            assert f"model.{uid_name}" in report.mapped_one_to_one
        for consume in contract["consumes"]:
            assert any(
                consume["exposeId"] in item and item.endswith("→ consumes[]")
                for item in report.mapped_one_to_one
            )

    def test_every_mapped_test_accounted(self, v12_contract):
        contract, report = v12_contract
        emitted_rules = sum(
            len(e["contract"].get("dq", {}).get("rules", [])) for e in contract["exposes"]
        )
        mapped_tests = [i for i in report.mapped_one_to_one if i.startswith("test.")]
        assert emitted_rules == len(mapped_tests) == 5

    def test_defaults_and_boundary_note_present(self, v12_contract):
        _, report = v12_contract
        assert any("metadata.owner defaulted" in d for d in report.required_defaults)
        assert any("ONE DataProduct per dbt project" in n for n in report.notes)


class TestSemanticLayerImport:
    """manifest semantic_models + metrics → exposes[].semantics.

    Round-trip closure: the MetricFlow bridge EXPORTS the semantics
    block; before this leg a brownfield dbt project lost its semantic
    layer on import.
    """

    def _orders_semantics(self) -> Dict[str, Any]:
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v12.json"))
        expose = _expose(contract, "orders")
        assert "semantics" in expose, "orders semantic model must attach to the orders expose"
        return expose["semantics"]

    def test_semantic_model_attaches_to_the_right_expose(self) -> None:
        semantics = self._orders_semantics()
        assert semantics["name"] == "orders"
        assert semantics["description"] == "Order fact semantic model"
        assert semantics["defaultAggTimeDimension"] == "most_recent_order_at"

    def test_entities_map_with_unsupported_type_dropped(self) -> None:
        entities = {e["name"]: e for e in self._orders_semantics()["entities"]}
        assert entities["order"] == {"name": "order", "type": "primary", "expr": "order_id"}
        assert entities["customer"]["type"] == "foreign"
        assert "shard" not in entities  # type: hyperscale — dropped with a note

    def test_dimensions_map_and_granularity_normalizes_or_omits(self) -> None:
        dimensions = {d["name"]: d for d in self._orders_semantics()["dimensions"]}
        assert dimensions["most_recent_order_at"]["type"] == "time"
        assert dimensions["most_recent_order_at"]["typeParams"] == {"timeGranularity": "day"}
        # nanosecond has no contract equivalent — granularity omitted, dimension kept
        assert dimensions["loaded_microbatch"]["type"] == "time"
        assert "typeParams" not in dimensions["loaded_microbatch"]
        assert dimensions["customer_id"]["type"] == "categorical"

    def test_measures_map_with_extras_and_unsupported_agg_dropped(self) -> None:
        measures = {m["name"]: m for m in self._orders_semantics()["measures"]}
        assert measures["revenue"]["agg"] == "sum"
        assert measures["revenue"]["expr"] == "order_total"
        assert measures["revenue"]["createMetric"] is True
        assert measures["last_order_total"]["nonAdditiveDimension"] == {
            "name": "most_recent_order_at",
            "windowChoice": "max",
        }
        # dbt's agg_params map to the contract's aggParams (schema 0.7.6), so the p95 stays a p95.
        assert measures["p95_order_value"] == {
            "name": "p95_order_value",
            "agg": "percentile",
            "expr": "order_total",
            "aggParams": {"percentile": 0.95},
        }
        assert "weird" not in measures  # agg: hyperloglog — dropped

    def test_metrics_map_simple_ratio_derived_and_skip_cumulative(self) -> None:
        metrics = {m["name"]: m for m in self._orders_semantics()["metrics"]}
        assert metrics["total_revenue"]["type"] == "simple"
        assert metrics["total_revenue"]["measure"] == "revenue"
        assert metrics["total_revenue"]["filter"] == "order_total > 0"
        assert metrics["aov"] == {
            "name": "aov",
            "type": "ratio",
            "numerator": "revenue",
            "denominator": "order_count",
        }
        assert metrics["revenue_growth"]["type"] == "derived"
        assert metrics["revenue_growth"]["inputMetrics"] == ["total_revenue"]
        assert "rolling_28d" not in metrics  # cumulative — no contract slot yet

    def test_losses_are_reported_not_silent(self) -> None:
        _, report = DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v12.json"))
        text = "\n".join(report.unsupported)
        assert "ghost" in text  # semantic model on an ephemeral model
        assert "p95_order_value" not in text  # its agg_params are carried, not lost
        assert "window_groupings" in text
        assert "cumulative" in text
        assert "hyperscale" in text or "shard" in text

    def test_imported_contract_still_passes_schema_validation(self, schema_manager) -> None:
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v12.json"))
        result = schema_manager.validate_contract(
            contract, contract["fluidVersion"], offline_only=True
        )
        assert result.is_valid, result.errors


class TestGovernanceMetaRoundTrip:
    """owner / tags / labels ride into dbt as namespaced config.meta (the
    MetricFlow bridge side) — the importer recovers them so the contract's
    governance surface survives contract → dbt → contract."""

    def test_semantic_model_tags_and_labels_recovered(self) -> None:
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v12.json"))
        semantics = _expose(contract, "orders")["semantics"]
        assert semantics["tags"] == ["certified"]
        assert semantics["labels"] == {"tier": "gold"}

    def test_metric_owner_recovered(self) -> None:
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v12.json"))
        semantics = _expose(contract, "orders")["semantics"]
        total_revenue = next(m for m in semantics["metrics"] if m["name"] == "total_revenue")
        assert total_revenue["owner"] == "finance-team"

    def test_contract_with_recovered_governance_still_schema_valid(self, schema_manager) -> None:
        contract, _ = DbtManifestImporter().import_to_contract(str(FIXTURES / "manifest_v12.json"))
        result = schema_manager.validate_contract(
            contract, contract["fluidVersion"], offline_only=True
        )
        assert result.is_valid, result.errors


class TestJinjaHardening:
    """A hostile third-party manifest can carry Jinja in free-text fields;
    dbt renders Jinja in YAML on `dbt parse`, so importing → generating →
    parsing would leak env vars into the operator's artifact. Display fields
    are stripped; SQL-bearing fields (expr/filter) are preserved but flagged
    for review, with legitimate MetricFlow templates recognised."""

    def _import_hostile(self):
        return DbtManifestImporter().import_to_contract(
            str(FIXTURES / "manifest_v12_jinja_hostile.json")
        )

    def _orders(self, contract) -> Dict[str, Any]:
        return _expose(contract, "orders")["semantics"]

    def test_display_fields_are_stripped_of_jinja(self) -> None:
        contract, _ = self._import_hostile()
        sem = self._orders(contract)
        assert "{{" not in sem["description"] and "env_var" not in sem["description"]
        # tags/labels scrubbed
        assert all("{{" not in t for t in sem["tags"])
        assert "certified" in sem["tags"]  # clean sibling preserved
        # the fully-templated label scrubbed away; the clean sibling survived
        assert all("{{" not in v for v in sem["labels"].values())
        assert sem["labels"] == {"domain": "commerce"}
        # nested descriptions scrubbed
        entity = next(e for e in sem["entities"] if e["name"] == "order")
        assert "{{" not in entity["description"]
        measure = next(m for m in sem["measures"] if m["name"] == "revenue")
        assert "{%" not in measure["description"] and "{{" not in measure["description"]

    def test_metric_owner_and_description_stripped(self) -> None:
        contract, _ = self._import_hostile()
        total = next(m for m in self._orders(contract)["metrics"] if m["name"] == "total_revenue")
        assert "{{" not in total["owner"] and "env_var" not in total["owner"]
        assert "{{" not in total["description"]

    def test_hostile_expr_preserved_but_flagged(self) -> None:
        """A hostile measure expr is SQL-bearing so it is kept verbatim, but
        the operator gets a REVIEW-before-generate warning."""
        contract, report = self._import_hostile()
        measure = next(m for m in self._orders(contract)["measures"] if m["name"] == "revenue")
        assert measure["expr"] == "amount + {{ env_var('BONUS') }}"  # preserved
        text = "\n".join(report.unsupported)
        assert "REVIEW before generating" in text
        assert "measure revenue expr" in text

    def test_metricflow_filter_template_preserved_and_noted_not_flagged(self) -> None:
        """A legitimate {{ Dimension(...) }} filter is expected templating —
        preserved, noted, NOT surfaced as a review risk."""
        contract, report = self._import_hostile()
        total = next(m for m in self._orders(contract)["metrics"] if m["name"] == "total_revenue")
        assert total["filter"] == "{{ Dimension('order__status') }} = 'completed'"
        assert any("MetricFlow object templating" in n for n in report.notes)

    def test_hostile_filter_env_var_is_flagged(self) -> None:
        contract, report = self._import_hostile()
        leaky = next(m for m in self._orders(contract)["metrics"] if m["name"] == "leaky")
        assert leaky["filter"] == "amount > {{ env_var('SECRET') }}"  # preserved
        text = "\n".join(report.unsupported)
        assert "metric leaky filter" in text and "REVIEW before generating" in text

    def test_hardened_contract_still_schema_valid(self, schema_manager) -> None:
        contract, _ = self._import_hostile()
        result = schema_manager.validate_contract(
            contract, contract["fluidVersion"], offline_only=True
        )
        assert result.is_valid, result.errors

    def test_no_rendered_env_var_survives_anywhere_in_contract(self) -> None:
        """Belt-and-suspenders: no imported display field anywhere in the
        contract still carries a strippable Jinja span (SQL exprs/filters are
        the only allowed carriers, and those are flagged)."""
        import json as _json

        contract, _ = self._import_hostile()
        semantics_json = _json.dumps([e.get("semantics", {}) for e in contract["exposes"]])
        # env_var may survive ONLY inside expr/filter values (SQL-bearing).
        sem = self._orders(contract)
        allowed = {sem["measures"][0].get("expr", "")}
        for m in sem["metrics"]:
            allowed.add(m.get("filter", ""))
        leaked = "env_var" in semantics_json
        if leaked:
            # every env_var occurrence must be inside an allowed SQL carrier
            residual = semantics_json
            for a in allowed:
                residual = residual.replace(_json.dumps(a)[1:-1], "")
            assert "env_var" not in residual, "env_var leaked into a non-SQL field"


class TestJinjaScrubIsReformationProof:
    """A single regex pass can reform a delimiter at a gap junction
    (e.g. {{%%}%set x=env_var('S')%} -> {%set x=env_var('S')%}), which
    would then EXECUTE on dbt parse. The scrub loops to a fixpoint +
    strips stray delimiter fragments, so no Jinja delimiter can survive."""

    _DELIM = __import__("re").compile(r"\{\{|\}\}|\{%|%\}|\{#|#\}")

    @__import__("pytest").mark.parametrize(
        "hostile",
        [
            "{{%%}%set q=env_var('S')%}#",  # reforms {% %} after one pass
            "{{{{ x }}}}",  # leaves dangling }} without cleanup
            "{{ '{{' }}",
            "{ {{ } }}",
            "{{ }}{{ }}",
            "{%{% set x=1 %}%}",  # nested statement tags
            "{#{# c #}#}",
            "{{-  env_var('S')  -}}",  # whitespace-control
            "{% set x = env_var('SECRET') %}{{ x }}",
        ],
    )
    def test_no_delimiter_survives_reformation(self, hostile):
        from fluid_build.cli.import_workflow.dbt import _scrub_display_text
        from fluid_build.cli.import_workflow.registry import ImportReport

        out = _scrub_display_text(hostile, field_desc="d", report=ImportReport())
        assert not self._DELIM.findall(out), f"delimiter survived: {out!r}"
        assert "env_var" not in out and "SECRET" not in out

    def test_single_braces_are_legitimate_display_text(self):
        from fluid_build.cli.import_workflow.dbt import _scrub_display_text
        from fluid_build.cli.import_workflow.registry import ImportReport

        report = ImportReport()
        assert (
            _scrub_display_text("use {value} here", field_desc="d", report=report)
            == "use {value} here"
        )
        assert not report.unsupported  # no Jinja -> no redaction note


# ── --split-by: product-boundary control (folder | group) ────────────────


MULTIDOMAIN = "manifest_v12_multidomain.json"


def _split_import(split_by: str) -> tuple[list, Any]:
    return DbtManifestImporter().import_to_contracts(
        str(FIXTURES / MULTIDOMAIN), options={"split_by": split_by}
    )


def _by_id(contracts: list) -> Dict[str, Dict[str, Any]]:
    return {c["id"]: c for c in contracts}


class TestSplitByFolder:
    @pytest.fixture(scope="class")
    def folder_result(self) -> tuple[list, Any]:
        return _split_import("folder")

    def test_one_product_per_top_level_folder_plus_root(self, folder_result):
        contracts, _ = folder_result
        ids = sorted(c["id"] for c in contracts)
        assert ids == ["gold.shopco.marketing", "gold.shopco.root", "gold.shopco.sales"]

    def test_models_land_in_their_folder_product(self, folder_result):
        by_id = _by_id(folder_result[0])
        sales = {e["exposeId"] for e in by_id["gold.shopco.sales"]["exposes"]}
        marketing = {e["exposeId"] for e in by_id["gold.shopco.marketing"]["exposes"]}
        assert sales == {"stg_orders", "orders_mart"}
        assert marketing == {"campaigns_mart"}
        assert {e["exposeId"] for e in by_id["gold.shopco.root"]["exposes"]} == {"overview"}

    def test_cross_folder_ref_becomes_cross_product_consumes(self, folder_result):
        by_id = _by_id(folder_result[0])
        marketing_consumes = {
            (c["productId"], c["exposeId"]) for c in by_id["gold.shopco.marketing"]["consumes"]
        }
        assert ("gold.shopco.sales", "orders_mart") in marketing_consumes
        root_consumes = {
            (c["productId"], c["exposeId"]) for c in by_id["gold.shopco.root"]["consumes"]
        }
        assert ("gold.shopco.sales", "orders_mart") in root_consumes
        assert ("gold.shopco.marketing", "campaigns_mart") in root_consumes

    def test_sources_stay_with_the_referencing_product(self, folder_result):
        by_id = _by_id(folder_result[0])
        sales_sources = {
            c["productId"]
            for c in by_id["gold.shopco.sales"]["consumes"]
            if "source" in c["productId"]
        }
        marketing_sources = {
            c["productId"]
            for c in by_id["gold.shopco.marketing"]["consumes"]
            if "source" in c["productId"]
        }
        assert sales_sources == {"source.raw"}
        assert marketing_sources == {"source.raw"}
        # sales consumes raw.events (with freshness), marketing raw.ad_spend
        sales_exposes = {c["exposeId"] for c in by_id["gold.shopco.sales"]["consumes"]}
        assert "events" in sales_exposes and "ad_spend" not in sales_exposes

    def test_every_split_contract_passes_schema_validation(self, folder_result, schema_manager):
        for contract in folder_result[0]:
            result = schema_manager.validate_contract(contract, offline_only=True)
            assert result.is_valid, f"{contract['id']}: {result.errors}"

    def test_build_model_root_scoped_to_folder(self, folder_result):
        by_id = _by_id(folder_result[0])
        assert by_id["gold.shopco.sales"]["builds"][0]["properties"]["model"] == "models/sales/"
        assert by_id["gold.shopco.root"]["builds"][0]["properties"]["model"] == "models/"

    def test_semantics_attach_once_to_the_owning_product(self, folder_result):
        by_id = _by_id(folder_result[0])
        assert "semantics" in _expose(by_id["gold.shopco.sales"], "orders_mart")
        for pid in ("gold.shopco.marketing", "gold.shopco.root"):
            assert all("semantics" not in e for e in by_id[pid]["exposes"])
        _, report = folder_result
        assert not any("semantic model" in x and "dropped" in x for x in report.unsupported)

    def test_report_entries_carry_product_prefixes(self, folder_result):
        _, report = folder_result
        assert any(x.startswith("[gold.shopco.sales] ") for x in report.mapped_one_to_one)
        assert any("split-by folder: 3 products" in x for x in report.notes)


class TestSplitByGroup:
    def test_one_product_per_group_with_ungrouped_bucket(self):
        contracts, report = _split_import("group")
        ids = sorted(c["id"] for c in contracts)
        assert ids == ["gold.shopco.marketing", "gold.shopco.sales", "gold.shopco.ungrouped"]
        assert any("ungrouped" in x and "overview" in x for x in report.notes)

    def test_groupless_manifest_fails_with_folder_suggestion(self):
        with pytest.raises(Exception, match="no dbt groups.*--split-by folder"):
            DbtManifestImporter().import_to_contracts(
                str(FIXTURES / "manifest_v12.json"), options={"split_by": "group"}
            )

    def test_group_split_contracts_pass_schema_validation(self, schema_manager):
        contracts, _ = _split_import("group")
        for contract in contracts:
            result = schema_manager.validate_contract(contract, offline_only=True)
            assert result.is_valid, f"{contract['id']}: {result.errors}"


class TestSplitDefaultStability:
    def test_project_mode_is_the_default_and_single(self):
        contracts, _ = _split_import("project")
        assert len(contracts) == 1
        assert contracts[0]["id"] == "gold.shopco"

    def test_singular_api_ignores_split_and_matches_project_mode(self):
        single, _ = DbtManifestImporter().import_to_contract(
            str(FIXTURES / MULTIDOMAIN), options={"split_by": "folder"}
        )
        project, _ = _split_import("project")
        assert single == project[0]

    def test_unknown_split_mode_rejected(self):
        with pytest.raises(ValueError, match="unknown split-by mode"):
            _split_import("banana")


class TestVersionedModels:
    """The versions of one dbt model share its name, and an expose id names one output."""

    @staticmethod
    def _manifest(tmp_path: Path) -> Path:
        manifest = json.loads((FIXTURES / "manifest_v12.json").read_text(encoding="utf-8"))
        nodes = manifest["nodes"]
        first = nodes["model.jaffle_shop.orders"]
        first["version"] = 1
        second = copy.deepcopy(first)
        second["version"] = 2
        second["unique_id"] = "model.jaffle_shop.orders.v2"
        nodes["model.jaffle_shop.orders.v2"] = second
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path

    def test_each_version_is_its_own_expose_and_the_contract_validates(
        self, tmp_path: Path, schema_manager: FluidSchemaManager
    ) -> None:
        contract, _ = DbtManifestImporter().import_to_contract(str(self._manifest(tmp_path)))

        ids = [e["exposeId"] for e in contract["exposes"]]
        assert {"orders_v1", "orders_v2"} <= set(ids)
        assert "orders" not in ids
        assert len(ids) == len(set(ids))
        result = schema_manager.validate_contract(contract, offline_only=True)
        assert result.is_valid, result.errors

    def test_a_model_without_a_version_keeps_its_name(self) -> None:
        from fluid_build.cli.import_workflow.dbt import _expose_id

        assert _expose_id({"name": "orders"}, "orders") == "orders"
        assert _expose_id({"name": "orders", "version": None}, "orders") == "orders"
        assert _expose_id({"name": "orders", "version": 3}, "orders") == "orders_v3"
        # a version dbt allows as text goes through the same identifier rule as a name
        assert _expose_id({"name": "orders", "version": "2024-q1"}, "orders") == "orders_v2024-q1"
        assert " " not in _expose_id({"name": "orders", "version": "2024 q1"}, "orders")


class TestDbt110ArgumentsNesting:
    def test_arguments_nested_test_params_recovered(self):
        """dbt >=1.10 authors test params under `arguments:` — the reverse
        path must accept both that and the legacy flat kwargs shape."""
        contracts, _ = _split_import("project")
        orders = _expose(contracts[0], "orders_mart")
        rules = orders["contract"]["dq"]["rules"]
        vv = next(r for r in rules if r["type"] == "valid_values")
        assert vv["selector"] == "status"
        assert "paid" in vv.get("description", "") and "refunded" in vv.get("description", "")


class TestExposeDescriptionScrubbed:
    def test_hostile_jinja_in_model_description_is_stripped(self, tmp_path: Path):
        """The expose description round-trips into generated schema.yml (Jinja-
        rendered by dbt parse) — hostile templates must not survive import."""
        manifest = json.loads((FIXTURES / MULTIDOMAIN).read_text())
        node = manifest["nodes"]["model.shopco.orders_mart"]
        node["description"] = "Orders {{ env_var('AWS_SECRET_ACCESS_KEY') }} table"
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(manifest))

        contract, report = DbtManifestImporter().import_to_contract(str(path))
        desc = _expose(contract, "orders_mart").get("description", "")
        assert "env_var" not in desc and "{{" not in desc
        assert "Orders" in desc and "table" in desc
        assert any("orders_mart description" in x for x in report.notes + report.unsupported)


# ── Binding identifier: warehouse-resolved, not the source spelling ─────
#
# dbt emits unquoted SQL, so a lowercase model alias lands in Snowflake as an
# UPPERCASE object. Binding to the alias made `fluid apply` create a second,
# case-sensitive, quoted-lowercase object beside the real one:
#
#   FLUID_TEST.FORGE_DBTB.CUSTOMER_ORDERS   BASE TABLE   5000 rows (dbt)
#   FLUID_TEST.FORGE_DBTB."customer_orders" BASE TABLE      0 rows (forge)
#
# and `fluid verify` then greened against the empty shadow. catalog.json —
# which the importer already reads for column types — carries the name the
# warehouse actually resolved.


class TestBindingIdentifierFromCatalog:
    def test_catalog_name_wins_over_the_manifest_alias(self, tmp_path: Path):
        project = _project_dir(tmp_path, with_catalog=True)
        contract, _ = DbtManifestImporter().import_to_contract(str(project))
        assert _expose(contract, "orders")["binding"]["location"] == {
            "database": "ANALYTICS",
            "schema": "JAFFLE",
            "table": "ORDERS",
        }
        assert _expose(contract, "customers")["binding"]["location"]["table"] == "CUSTOMERS"

    def test_alias_is_the_fallback_when_no_catalog_was_generated(self, tmp_path: Path):
        project = _project_dir(tmp_path, with_catalog=False)
        contract, _ = DbtManifestImporter().import_to_contract(str(project))
        assert _expose(contract, "orders")["binding"]["location"]["table"] == "orders"

    def test_models_absent_from_the_catalog_keep_their_alias(self, tmp_path: Path):
        """catalog.json only lists what was built; a model dbt never ran is
        not in it and must still get a binding."""
        project = _project_dir(tmp_path, with_catalog=True)
        contract, _ = DbtManifestImporter().import_to_contract(str(project))
        # stg_orders is in the manifest but not in catalog_v12.json.
        assert _expose(contract, "stg_orders")["binding"]["location"]["table"] == "stg_orders"


# ── Semantic round trip: agg spelling and percentile parameters ─────────
#
# `fluid generate transformation` exports the semantics block to MetricFlow
# YAML and this importer reads it back. Two defects broke that loop:
#
#   * FLUID's `avg` was passed straight through to dbt, whose AggregationType
#     enum has `average` and no `avg` — `dbt parse` aborted with
#     "ValueError: Invalid enum value: `avg` in enum AggregationType". On the
#     way back, the importer rejected dbt's own `average` and dropped the
#     measure, taking every metric built on it with it.
#   * A percentile measure's `agg_params` were once reported as dropped while the
#     measure itself was kept, so it silently re-defaulted to percentile=0.5.
#     Live on Snowflake, a round-tripped `p90_value` metric compiled to
#     PERCENTILE_CONT(0.5) and returned 144038.895 (the median) where the
#     original contract returned 272789.339.


def _manifest_with_measures(tmp_path: Path, measures: list) -> Path:
    manifest = json.loads((FIXTURES / "manifest_v12.json").read_text())
    sm = manifest["semantic_models"]["semantic_model.jaffle_shop.orders"]
    sm["measures"] = measures
    manifest["metrics"] = {
        k: v
        for k, v in (manifest.get("metrics") or {}).items()
        if v.get("type_params", {}).get("measure", {}).get("name") in {m["name"] for m in measures}
    }
    out = tmp_path / "manifest.json"
    out.write_text(json.dumps(manifest))
    return out


class TestSemanticAggRoundTrip:
    def test_metricflow_average_folds_to_fluid_avg(self, tmp_path: Path):
        path = _manifest_with_measures(
            tmp_path, [{"name": "aov", "agg": "average", "expr": "order_total"}]
        )
        contract, report = DbtManifestImporter().import_to_contract(str(path))
        measures = _expose(contract, "orders")["semantics"]["measures"]
        assert {m["name"]: m["agg"] for m in measures} == {"aov": "avg"}
        assert not any("average" in u for u in report.unsupported)

    def test_export_and_import_tables_are_inverses(self):
        from fluid_build.cli.import_workflow.dbt import METRICFLOW_TO_AGG
        from fluid_build.engines.dbt.semantic_models import AGG_TO_METRICFLOW

        for fluid_agg, mf_agg in AGG_TO_METRICFLOW.items():
            assert METRICFLOW_TO_AGG[mf_agg] == fluid_agg

    def test_sum_boolean_has_no_fluid_equivalent_and_is_reported(self, tmp_path: Path):
        path = _manifest_with_measures(
            tmp_path, [{"name": "is_paid", "agg": "sum_boolean", "expr": "paid"}]
        )
        contract, report = DbtManifestImporter().import_to_contract(str(path))
        assert "measures" not in (_expose(contract, "orders")["semantics"])
        assert any("sum_boolean" in u for u in report.unsupported)


def _percentile_measure(tmp_path: Path, agg_params: Any, agg: str = "percentile") -> tuple:
    """``(the imported measure or None, what the report says of it)``."""
    measure = {"name": "wait_days", "agg": agg, "expr": "order_total", "agg_params": agg_params}
    path = _manifest_with_measures(tmp_path, [measure])
    contract, report = DbtManifestImporter().import_to_contract(str(path))
    measures = _expose(contract, "orders")["semantics"].get("measures") or [None]
    return measures[0], [line for line in report.unsupported if "wait_days" in line]


class TestPercentileParameters:
    @pytest.mark.parametrize(
        "agg_params, expected",
        [
            ({"percentile": 0.9}, {"percentile": 0.9}),
            ({"percentile": 0.5}, {"percentile": 0.5}),
            ({"percentile": 0}, {"percentile": 0}),
            ({"percentile": 1}, {"percentile": 1}),
            (
                {"percentile": 0.5, "use_discrete_percentile": True},
                {"percentile": 0.5, "useDiscretePercentile": True},
            ),
            # As a real manifest writes them: every parameter, the unset ones too.
            (
                {
                    "percentile": 0.95,
                    "use_discrete_percentile": False,
                    "use_approximate_percentile": False,
                },
                {"percentile": 0.95},
            ),
        ],
    )
    def test_the_parameters_are_carried(self, tmp_path: Path, agg_params: dict, expected: dict):
        measure, said = _percentile_measure(tmp_path, agg_params)
        assert measure["aggParams"] == expected
        assert said == []

    @pytest.mark.parametrize("agg_params", [None, {}, {"percentile": None}])
    def test_no_parameters_stay_no_parameters(self, tmp_path: Path, agg_params: Any):
        measure, said = _percentile_measure(tmp_path, agg_params)
        assert measure["agg"] == "percentile"
        assert "aggParams" not in measure
        assert said == []

    @pytest.mark.parametrize(
        "agg_params, why",
        [
            ({"percentile": 95}, "not a number from 0 to 1"),
            ({"percentile": -0.1}, "not a number from 0 to 1"),
            ({"percentile": "0.95"}, "not a number from 0 to 1"),
            ({"percentile": True}, "not a number from 0 to 1"),
            ({"percentile": float("nan")}, "not a number from 0 to 1"),
            ({"percentile": 0.9, "interpolation": "lower"}, "set interpolation"),
            ([0.9], "not a mapping"),
        ],
    )
    def test_parameters_the_contract_cannot_hold_drop_the_measure_by_name(
        self, tmp_path: Path, agg_params: Any, why: str
    ):
        measure, (line,) = _percentile_measure(tmp_path, agg_params)
        assert measure is None
        assert "dropped" in line
        assert why in line

    def test_an_approximate_percentile_is_kept_as_an_exact_one_and_said(self, tmp_path: Path):
        measure, (line,) = _percentile_measure(
            tmp_path, {"percentile": 0.9, "use_approximate_percentile": True}
        )
        assert measure["aggParams"] == {"percentile": 0.9}
        assert "use_approximate_percentile" in line

    def test_another_aggregation_keeps_its_measure_and_says_what_it_lost(self, tmp_path: Path):
        measure, (line,) = _percentile_measure(tmp_path, {"percentile": 0.9}, agg="sum")
        assert measure == {"name": "wait_days", "agg": "sum", "expr": "order_total"}
        assert "percentile measure only" in line


class TestPercentileRoundTrip:
    @pytest.mark.parametrize(
        "agg_params",
        [{"percentile": 0.95}, {"percentile": 0.25, "useDiscretePercentile": True}],
    )
    def test_an_export_and_a_reimport_change_nothing(self, tmp_path: Path, agg_params: dict):
        from fluid_build.engines.dbt.semantic_models import _percentile_agg_params

        measure, _ = _percentile_measure(tmp_path, _percentile_agg_params(agg_params))
        assert measure["aggParams"] == agg_params
        again, _ = _percentile_measure(tmp_path, _percentile_agg_params(measure["aggParams"]))
        assert again == measure

    def test_the_imported_measure_is_valid_in_the_contract(self, tmp_path: Path, schema_manager):
        path = _manifest_with_measures(
            tmp_path,
            [
                {
                    "name": "p90_order_value",
                    "agg": "percentile",
                    "expr": "order_total",
                    "agg_params": {"percentile": 0.9, "use_discrete_percentile": True},
                }
            ],
        )
        contract, _ = DbtManifestImporter().import_to_contract(str(path))
        assert "aggParams" in json.dumps(contract)
        result = schema_manager.validate_contract(
            contract, contract["fluidVersion"], offline_only=True
        )
        assert result.is_valid, result.errors


# ── Schema 0.7.7: relationships and SCD validity windows ────────────────
#
# RFC-semantics-tier1 §4/§5, importer column: dbt `validity_params` come back
# as `typeParams.validityParams`, and the entity graph's joins (a foreign
# entity and the one primary/unique/natural entity of that name in the same
# contract) as `semantics.relationships`. Only a contract that carries one
# moves to the 0.7.7 preview that holds them.


def _semantic_model(name: str, model: str, entities: list, dimensions: list = ()) -> dict:
    return {
        f"semantic_model.jaffle_shop.{name}": {
            "name": name,
            "resource_type": "semantic_model",
            "package_name": "jaffle_shop",
            "model": f"ref('{model}')",
            "entities": entities,
            "dimensions": list(dimensions),
            "measures": [],
            "depends_on": {"nodes": [f"model.jaffle_shop.{model}"]},
            "config": {"enabled": True},
        }
    }


_CUSTOMERS_SM = _semantic_model(
    "customers", "customers", [{"name": "customer", "type": "primary", "expr": "customer_id"}]
)

_HISTORY_SM = _semantic_model(
    "customer_history",
    "stg_customers",
    [{"name": "customer", "type": "natural", "expr": "customer_id"}],
    [
        {
            "name": "valid_from",
            "type": "time",
            "type_params": {
                "time_granularity": "day",
                "validity_params": {"is_start": True, "is_end": False},
            },
        },
        {
            "name": "valid_to",
            "type": "time",
            "type_params": {
                "time_granularity": "day",
                "validity_params": {"is_start": False, "is_end": True},
            },
        },
    ],
)


def _manifest_with_semantic_models(tmp_path: Path, *extra: dict) -> Path:
    manifest = json.loads((FIXTURES / "manifest_v12.json").read_text())
    for semantic_model in extra:
        manifest["semantic_models"].update(copy.deepcopy(semantic_model))
    out = tmp_path / "manifest.json"
    out.write_text(json.dumps(manifest))
    return out


def _semantic_lint(contract: Dict[str, Any]) -> tuple:
    from fluid_build.forge_datamodel.semantics_builder import validate_semantics_block

    return validate_semantics_block(contract)


class TestRelationshipAndValidityImport:
    def test_a_project_without_them_keeps_the_stable_version(self, v12_contract):
        contract, report = v12_contract
        assert contract["fluidVersion"] == FluidSchemaManager.latest_bundled_version()
        assert not any((e.get("semantics") or {}).get("relationships") for e in contract["exposes"])
        assert not any("fluidVersion" in note for note in report.notes)

    def test_entity_graph_join_becomes_a_relationship(self, tmp_path, schema_manager):
        path = _manifest_with_semantic_models(tmp_path, _CUSTOMERS_SM)
        contract, report = DbtManifestImporter().import_to_contract(str(path))
        assert _expose(contract, "orders")["semantics"]["relationships"] == [
            {
                "name": "orders_to_customers",
                "to": "customers",
                "fromColumns": ["customer_id"],
                "toColumns": ["customer_id"],
                "cardinality": "many_to_one",
            }
        ]
        assert any("relationships[orders_to_customers]" in m for m in report.mapped_one_to_one)
        assert contract["fluidVersion"] == "0.7.7"
        # The note says a contract was moved to a preview; with 0.7.7 the default none is.
        moved = any("fluidVersion 0.7.7 (preview)" in note for note in report.notes)
        assert moved is is_newer_than_default("0.7.7")
        result = schema_manager.validate_contract(
            contract, schema_version="0.7.7", offline_only=True
        )
        assert result.is_valid, [getattr(e, "message", str(e)) for e in result.errors]
        assert _semantic_lint(contract) == ([], [])

    def test_validity_params_are_recovered(self, tmp_path, schema_manager):
        path = _manifest_with_semantic_models(tmp_path, _HISTORY_SM)
        contract, _ = DbtManifestImporter().import_to_contract(str(path))
        dimensions = {
            d["name"]: d for d in _expose(contract, "stg_customers")["semantics"]["dimensions"]
        }
        assert dimensions["valid_from"]["typeParams"] == {
            "timeGranularity": "day",
            "validityParams": {"isStart": True},
        }
        assert dimensions["valid_to"]["typeParams"]["validityParams"] == {"isEnd": True}
        # A foreign entity joins a natural (SCD) key too.
        assert _expose(contract, "orders")["semantics"]["relationships"][0]["to"] == "stg_customers"
        assert contract["fluidVersion"] == "0.7.7"
        result = schema_manager.validate_contract(
            contract, schema_version="0.7.7", offline_only=True
        )
        assert result.is_valid, [getattr(e, "message", str(e)) for e in result.errors]
        assert _semantic_lint(contract) == ([], [])

    def test_every_target_of_the_entity_gets_a_relationship(self, tmp_path):
        """MetricFlow joins a foreign entity to each model keyed on its name."""
        path = _manifest_with_semantic_models(tmp_path, _CUSTOMERS_SM, _HISTORY_SM)
        contract, report = DbtManifestImporter().import_to_contract(str(path))
        relationships = _expose(contract, "orders")["semantics"]["relationships"]
        assert [(r["name"], r["to"]) for r in relationships] == [
            ("orders_to_customers", "customers"),
            ("orders_to_stg_customers", "stg_customers"),
        ]
        assert not any("relationship" in u for u in report.unsupported)
        assert _semantic_lint(contract) == ([], [])

    def test_an_expression_key_is_reported_not_written(self, tmp_path):
        expression = _semantic_model(
            "customers",
            "customers",
            [{"name": "customer", "type": "primary", "expr": "CAST(customer_id AS INT)"}],
        )
        path = _manifest_with_semantic_models(tmp_path, expression)
        contract, report = DbtManifestImporter().import_to_contract(str(path))
        assert "relationships" not in _expose(contract, "orders")["semantics"]
        assert any("is not a column both exposes declare" in u for u in report.unsupported)

    def test_a_target_in_another_product_is_reported_not_written(self, tmp_path):
        staged = _semantic_model(
            "stg_orders",
            "stg_orders",
            [{"name": "customer", "type": "foreign", "expr": "customer_id"}],
        )
        path = _manifest_with_semantic_models(tmp_path, _CUSTOMERS_SM, staged)
        contracts, report = DbtManifestImporter().import_to_contracts(
            str(path), options={"split_by": "folder"}
        )
        exposes = {e["exposeId"]: e for c in contracts for e in c["exposes"]}
        assert "relationships" not in exposes["stg_orders"]["semantics"]
        assert any(
            "foreign entity 'customer' joins customers in another product" in u
            for u in report.unsupported
        ), report.unsupported
        # The marts product still gets its own join, and only it moves to 0.7.7.
        assert exposes["orders"]["semantics"]["relationships"][0]["to"] == "customers"
        versions = {
            c["id"]: c["fluidVersion"]
            for c in contracts
            if any(e["exposeId"] == "orders" for e in c["exposes"])
        }
        assert set(versions.values()) == {"0.7.7"}
        others = {c["fluidVersion"] for c in contracts if c["id"] not in versions}
        assert others <= {FluidSchemaManager.latest_bundled_version()}


@pytest.mark.integration
@pytest.mark.slow
def test_validity_window_and_relationship_survive_a_dbt_round_trip(tmp_path: Path, schema_manager):
    """contract → fluid generate (dbt) → real ``dbt parse`` → fluid import → contract.

    The bridge exports the window field for field; the importer reads it back and
    re-derives the relationship from the entity pair the contract declares.
    """
    dbt = Path(sys.executable).parent / "dbt"
    dbt_cli = str(dbt) if dbt.exists() else shutil.which("dbt")
    if dbt_cli is None:
        pytest.skip("dbt CLI not available")
    from fluid_build.engines.dbt import DbtEngine

    def expose(expose_id: str, columns: list, semantics: dict) -> dict:
        return {
            "exposeId": expose_id,
            "kind": "table",
            "contract": {"schema": [{"name": c, "type": "STRING"} for c in columns]},
            "semantics": semantics,
        }

    window = {
        "valid_from": {"isStart": True},
        "valid_to": {"isEnd": True},
    }
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gold.analytics.orders_v1",
        "name": "Orders",
        "builds": [
            {
                "id": "main",
                "engine": "dbt",
                "pattern": "hybrid-reference",
                "execution": {"runtime": {"platform": "local"}},
            }
        ],
        "exposes": [
            expose(
                "orders",
                ["order_id", "customer_id", "ordered_at", "amount"],
                {
                    "name": "orders",
                    "defaultAggTimeDimension": "ordered_at",
                    "entities": [
                        {"name": "order", "type": "primary", "expr": "order_id"},
                        {"name": "customer", "type": "foreign", "expr": "customer_id"},
                    ],
                    "relationships": [
                        {
                            "name": "orders_to_customer_history",
                            "to": "customer_history",
                            "fromColumns": ["customer_id"],
                            "toColumns": ["customer_id"],
                            "cardinality": "many_to_one",
                        }
                    ],
                    "dimensions": [
                        {
                            "name": "ordered_at",
                            "type": "time",
                            "typeParams": {"timeGranularity": "day"},
                        }
                    ],
                    "measures": [{"name": "order_total", "agg": "sum", "expr": "amount"}],
                    "metrics": [
                        {"name": "order_total", "type": "simple", "measure": "order_total"}
                    ],
                },
            ),
            expose(
                "customer_history",
                ["customer_id", "segment", "valid_from", "valid_to"],
                {
                    "name": "customer_history",
                    "entities": [{"name": "customer", "type": "natural", "expr": "customer_id"}],
                    "dimensions": [{"name": "segment", "type": "categorical"}]
                    + [
                        {
                            "name": name,
                            "type": "time",
                            "typeParams": {"timeGranularity": "day", "validityParams": flags},
                        }
                        for name, flags in window.items()
                    ],
                },
            ),
        ],
    }
    project = tmp_path / "dbt_project"
    files = DbtEngine().generate(contract, contract["builds"][0], output_dir=project)
    project.mkdir(parents=True)
    for rel_path, content in files.items():
        (project / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (project / rel_path).write_text(content, encoding="utf-8")
    result = subprocess.run(
        [dbt_cli, "parse", "--project-dir", str(project), "--profiles-dir", str(project)],
        capture_output=True,
        text=True,
        check=False,
        cwd=project,
        timeout=300,
    )
    assert result.returncode == 0, f"dbt parse failed:\n{result.stdout}\n{result.stderr}"

    imported, _ = DbtManifestImporter().import_to_contract(str(project))
    assert imported["fluidVersion"] == "0.7.7"
    history = _expose(imported, "customer_history")["semantics"]
    assert {
        d["name"]: d["typeParams"]["validityParams"]
        for d in history["dimensions"]
        if "validityParams" in d.get("typeParams", {})
    } == window
    assert [e["type"] for e in history["entities"]] == ["natural"]
    assert _expose(imported, "orders")["semantics"]["relationships"] == (
        contract["exposes"][0]["semantics"]["relationships"]
    )
    check = schema_manager.validate_contract(imported, schema_version="0.7.7", offline_only=True)
    assert check.is_valid, [getattr(e, "message", str(e)) for e in check.errors]
    assert _semantic_lint(imported) == ([], [])


def test_the_import_report_prints_bracketed_paths_literally(capsys):
    """Report items quote expose paths (``exposes[orders]``); Rich markup must not eat them."""
    from fluid_build.cli._import_workflow_handler import _print_report
    from fluid_build.cli.import_workflow.registry import ImportReport

    report = ImportReport(
        mapped_one_to_one=["semantic_model.orders → exposes[orders].semantics"],
        unsupported=["semantic model orders: foreign entity 'customer' matches [bold]2[/bold]"],
        notes=["[x]: fluidVersion 0.7.7 (preview)"],
    )
    _print_report(report)
    out = capsys.readouterr().out
    assert "exposes[orders].semantics" in out
    assert "[bold]2[/bold]" in out
    assert "[x]: fluidVersion 0.7.7" in out


# ── Rule ids: one per imported test ─────────────────────────────────────


def _manifest_with_tests(tmp_path: Path, column: str, tests: list) -> Path:
    """The v12 fixture with ``tests`` as the only tests of ``stg_orders.<column>``, each a
    ``(test name, namespace, kwargs, severity)``."""
    manifest = json.loads((FIXTURES / "manifest_v12.json").read_text())
    model = "model.jaffle_shop.stg_orders"
    nodes = {k: v for k, v in manifest["nodes"].items() if v.get("resource_type") != "test"}
    for number, (name, namespace, kwargs, severity) in enumerate(tests):
        nodes[f"test.jaffle_shop.t{number}"] = {
            "resource_type": "test",
            "package_name": "jaffle_shop",
            "name": f"t{number}",
            "attached_node": model,
            "column_name": column,
            "config": {"enabled": True, "severity": severity},
            "depends_on": {"macros": [], "nodes": [model]},
            "test_metadata": {
                "name": name,
                "namespace": namespace,
                "kwargs": {"column_name": column, **kwargs},
            },
        }
    manifest["nodes"] = nodes
    out = tmp_path / "manifest.json"
    out.write_text(json.dumps(manifest))
    return out


def _imported_rules(path: Path) -> tuple:
    contract, report = DbtManifestImporter().import_to_contract(str(path))
    return _expose(contract, "stg_orders")["contract"].get("dq", {}).get("rules", []), report


class TestImportedRuleIds:
    def test_two_tests_of_one_type_on_one_column_get_two_ids(self, tmp_path: Path):
        path = _manifest_with_tests(
            tmp_path,
            "status",
            [
                ("accepted_values", None, {"values": ["placed", "shipped"]}, "WARN"),
                ("accepted_values", None, {"values": ["placed"]}, "ERROR"),
                ("accepted_values", None, {"values": ["shipped"]}, "ERROR"),
            ],
        )

        rules, _ = _imported_rules(path)

        assert [r["id"] for r in rules] == [
            "stg_orders_valid_values_status",
            "stg_orders_valid_values_status_2",
            "stg_orders_valid_values_status_3",
        ]
        assert [r["severity"] for r in rules] == ["warn", "error", "error"]

    def test_a_number_never_meets_the_id_another_column_has(self):
        from fluid_build.cli.import_workflow.dbt import ImportReport, _build_dq_rules

        tests = [
            {"name": "not_null", "column": column, "severity": "error"}
            for column in ("code", "code_2", "code", "CODE")
        ]

        rules = _build_dq_rules("books", tests, ImportReport())

        ids = [r["id"] for r in rules]
        assert ids[:2] == ["books_completeness_code", "books_completeness_code_2"]
        assert len({i.lower() for i in ids}) == 4


# ── A share of rows with a value ────────────────────────────────────────

SHARE = "not_null_proportion"


class TestCompletenessShareImport:
    @pytest.mark.parametrize(
        "bounds, expected",
        [
            ({"at_least": 0.95}, [(">=", 0.95)]),
            ({"at_least": 0.95, "at_most": 1}, [(">=", 0.95)]),
            ({"at_least": 0, "at_most": 0.5}, [("<=", 0.5)]),
            ({"at_least": 0.5, "at_most": 0.5}, [("==", 0.5)]),
            ({"at_least": 0.2, "at_most": 0.8}, [(">=", 0.2), ("<=", 0.8)]),
            ({"arguments": {"at_least": 0.95}}, [(">=", 0.95)]),
        ],
    )
    def test_the_bounds_become_thresholds(self, tmp_path: Path, bounds: dict, expected: list):
        path = _manifest_with_tests(tmp_path, "status", [(SHARE, "dbt_utils", bounds, "WARN")])

        rules, report = _imported_rules(path)

        assert [(r["operator"], r["threshold"]) for r in rules] == expected
        assert {(r["type"], r["selector"], r["severity"]) for r in rules} == {
            ("completeness", "status", "warn")
        }
        assert len({r["id"] for r in rules}) == len(rules)
        assert not any(SHARE in line for line in report.unsupported)

    @pytest.mark.parametrize(
        "bounds, why",
        [
            ({"at_least": "{{ var('share') }}"}, "not a number from 0 to 1"),
            ({"at_most": 0.5}, "not a number from 0 to 1"),
            ({"at_least": 95}, "not a number from 0 to 1"),
            ({"at_least": 0.95, "group_by_columns": ["branch"]}, "per group"),
        ],
    )
    def test_a_test_no_rule_can_say_is_reported(self, tmp_path: Path, bounds: dict, why: str):
        path = _manifest_with_tests(tmp_path, "status", [(SHARE, "dbt_utils", bounds, "ERROR")])

        rules, report = _imported_rules(path)

        assert rules == []
        (line,) = [line for line in report.unsupported if SHARE in line]
        assert "stg_orders.status" in line
        assert why in line

    def test_a_filtered_share_is_reported_and_never_read_as_every_row(self, tmp_path: Path):
        path = _manifest_with_tests(
            tmp_path, "status", [(SHARE, "dbt_utils", {"at_least": 0.9}, "ERROR")]
        )
        manifest = json.loads(path.read_text())
        manifest["nodes"]["test.jaffle_shop.t0"]["config"]["where"] = "order_id > 10"
        path.write_text(json.dumps(manifest))

        rules, report = _imported_rules(path)

        assert rules == []
        assert any(SHARE in line and "its where" in line for line in report.unsupported)

    def test_an_exported_share_comes_back_as_the_rule_it_was(self, tmp_path: Path):
        import fluid_build.engines.dbt._test_mapping as _tm

        rule = {"type": "completeness", "threshold": 0.95, "operator": ">="}
        ((name, arguments),) = _tm.forward_column_rule(rule, "status").items()
        namespace, _, short = name.partition(".")
        path = _manifest_with_tests(tmp_path, "status", [(short, namespace, arguments, "ERROR")])

        (back,), _ = _imported_rules(path)

        assert {key: back[key] for key in rule} == rule


# ── A test that only warns, or judges only some rows ────────────────────

BETWEEN = "expect_column_values_to_be_between"

#: Every dbt test the importer reads: ``(name, namespace, kwargs)``.
READ_TESTS = [
    ("not_null", None, {}),
    ("unique", None, {}),
    ("accepted_values", None, {"values": ["placed"]}),
    ("relationships", None, {"to": "ref('customers')", "field": "customer_id"}),
    ("expression_is_true", "dbt_utils", {"expression": "> 0"}),
    ("recency", "dbt_utils", {"field": "loaded_at", "datepart": "day", "interval": 1}),
    (SHARE, "dbt_utils", {"at_least": 0.9}),
    (BETWEEN, "dbt_expectations", {"min_value": 0}),
]


def _imported_status(tmp_path: Path, tests: list, **config: Any) -> tuple:
    """``(the column, its rules, the report)`` with ``tests`` on ``stg_orders.status``."""
    path = _manifest_with_tests(tmp_path, "status", tests)
    manifest = json.loads(path.read_text())
    for node in manifest["nodes"].values():
        if node.get("resource_type") == "test":
            node["config"].update(config)
    path.write_text(json.dumps(manifest))
    contract, report = DbtManifestImporter().import_to_contract(str(path))
    expose = _expose(contract, "stg_orders")
    return _column(expose, "status"), expose["contract"].get("dq", {}).get("rules", []), report


class TestOnlyAnEnforcedTestShapesTheColumn:
    def test_a_not_null_that_warns_requires_nothing(self, tmp_path: Path):
        column, (rule,), _ = _imported_status(tmp_path, [("not_null", None, {}, "WARN")])

        assert "required" not in column
        assert (rule["type"], rule["severity"]) == ("completeness", "warn")

    def test_a_unique_that_warns_makes_no_key(self, tmp_path: Path):
        tests = [("unique", None, {}, "WARN"), ("not_null", None, {}, "ERROR")]

        column, rules, _ = _imported_status(tmp_path, tests)

        assert "semanticType" not in column
        assert column["required"] is True
        assert {r["type"]: r["severity"] for r in rules} == {
            "uniqueness": "warn",
            "completeness": "error",
        }

    def test_tests_that_fail_the_run_still_shape_the_column(self, tmp_path: Path):
        tests = [("unique", None, {}, "ERROR"), ("not_null", None, {}, "ERROR")]

        column, _, _ = _imported_status(tmp_path, tests)

        assert column["required"] is True
        assert column["semanticType"] == "identifier"

    def test_a_warning_comes_back_out_as_a_warning(self, tmp_path: Path):
        import fluid_build.engines.dbt._test_mapping as _tm

        column, rules, _ = _imported_status(tmp_path, [("not_null", None, {}, "WARN")])
        by_column, _ = _tm.partition_rules(rules, schema_cols=[column])

        written = _tm.merge_tests(by_column["status"], _tm.constraint_tests(column))
        assert written == [{"not_null": {"config": {"severity": "warn"}}}]

    @pytest.mark.parametrize("test", [READ_TESTS[3], READ_TESTS[7]], ids=lambda t: t[0])
    @pytest.mark.parametrize("severity, said", [("WARN", 1), ("ERROR", 0)])
    def test_a_validation_rule_that_loses_its_warning_is_reported(
        self, tmp_path: Path, test: tuple, severity: str, said: int
    ):
        column, _, report = _imported_status(tmp_path, [(*test, severity)])

        assert len(column["validationRules"]) == 1
        lost = [line for line in report.unsupported if "only warns" in line]
        assert len(lost) == said
        assert all(test[0] in line and "stg_orders.status" in line for line in lost)


def _keys(tmp_path: Path, tests: list) -> set:
    """The key columns of ``stg_orders`` with ``tests``, each ``(column, name, config)``."""
    path = _manifest_with_tests(
        tmp_path, "status", [(name, None, {}, "ERROR") for _, name, _ in tests]
    )
    manifest = json.loads(path.read_text())
    for number, (column, _, config) in enumerate(tests):
        node = manifest["nodes"][f"test.jaffle_shop.t{number}"]
        node["column_name"] = node["test_metadata"]["kwargs"]["column_name"] = column
        node["config"].update(config)
    path.write_text(json.dumps(manifest))
    contract, _ = DbtManifestImporter().import_to_contract(str(path))
    schema = _expose(contract, "stg_orders")["contract"]["schema"]
    return {c["name"] for c in schema if c.get("semanticType") == "identifier"}


LOOSE = [{"severity": "WARN"}, {"where": "order_id > 10"}, {"error_if": ">100"}]


class TestAKeyIsWhatTheProjectEnforces:
    """``order_id`` has a unique and a not_null test, ``status`` a unique one: order_id is the key."""

    TESTS = [("order_id", "unique", {}), ("order_id", "not_null", {}), ("status", "unique", {})]

    def test_the_column_with_both_tests_is_the_key(self, tmp_path: Path):
        assert _keys(tmp_path, self.TESTS) == {"order_id"}

    @pytest.mark.parametrize("config", LOOSE, ids=lambda c: next(iter(c)))
    @pytest.mark.parametrize("loose", [(0,), (1,), (0, 1)], ids=["unique", "not_null", "both"])
    def test_a_loose_test_takes_the_key_away_and_gives_it_to_no_other(
        self, tmp_path: Path, config: dict, loose: tuple
    ):
        tests = [(c, n, config if i in loose else {}) for i, (c, n, _) in enumerate(self.TESTS)]

        assert _keys(tmp_path, tests) == set()

    def test_a_not_null_that_warns_on_another_column_changes_nothing(self, tmp_path: Path):
        tests = [("order_id", "unique", {}), ("status", "not_null", {"severity": "WARN"})]

        assert _keys(tmp_path, tests) == {"order_id"}


class TestATestThatAllowsFailingRows:
    @pytest.mark.parametrize(
        "config, said",
        [
            ({"error_if": ">100"}, "error_if: >100"),
            ({"severity": "WARN", "warn_if": "> 5"}, "warn_if: > 5"),
        ],
    )
    def test_it_is_reported_and_writes_nothing(self, tmp_path: Path, config: dict, said: str):
        column, rules, report = _imported_status(
            tmp_path, [("not_null", None, {}, "ERROR")], **config
        )

        assert rules == [] and "required" not in column
        (line,) = [line for line in report.unsupported if "not_null" in line]
        assert said in line and "stg_orders.status" in line

    @pytest.mark.parametrize(
        "config",
        [
            {"error_if": "!= 0", "warn_if": "!= 0"},  # as dbt writes the defaults
            {"error_if": ">0"},
            {"warn_if": ">10"},  # not read for a test that fails the run
        ],
        ids=["defaults", "same as default", "other level"],
    )
    def test_the_defaults_are_no_exception(self, tmp_path: Path, config: dict):
        column, (rule,), _ = _imported_status(tmp_path, [("not_null", None, {}, "ERROR")], **config)

        assert column["required"] is True
        assert rule["type"] == "completeness"

    def test_a_range_over_some_rows_is_no_range(self, tmp_path: Path):
        kwargs = {"min_value": 0, "row_condition": "order_id > 10"}

        column, _, report = _imported_status(
            tmp_path, [(BETWEEN, "dbt_expectations", kwargs, "ERROR")]
        )

        assert "validationRules" not in column
        assert any("its row_condition" in line for line in report.unsupported)


class TestAFilteredTestIsNoRule:
    @pytest.mark.parametrize("test", READ_TESTS, ids=lambda t: t[0])
    def test_it_is_reported_once_and_writes_nothing(self, tmp_path: Path, test: tuple):
        column, rules, report = _imported_status(
            tmp_path, [(*test, "ERROR")], where="order_id > 10"
        )

        assert rules == []
        assert not {"required", "semanticType", "validationRules"} & set(column)
        (line,) = [line for line in report.unsupported if test[0] in line]
        assert "stg_orders.status" in line
        assert "its where" in line
        assert not any(test[0] in line for line in report.mapped_one_to_one)

    @pytest.mark.parametrize("where", [None, ""])
    def test_an_unset_where_filters_nothing(self, tmp_path: Path, where: Any):
        column, rules, _ = _imported_status(
            tmp_path, [("not_null", None, {}, "ERROR")], where=where
        )

        assert column["required"] is True
        assert [r["type"] for r in rules] == ["completeness"]
