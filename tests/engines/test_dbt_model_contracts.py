# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for dbt model-contract emission (``--model-contracts``).

Covers the opt-in dbt model contract path (dbt-core >= 1.5):

1. ``config: {contract: {enforced: true}}`` + per-column ``data_type``
   + ``constraints`` on every expose model, derived from
   ``exposes[].contract.schema[]``.
2. The adapter-aware FLUID → SQL type mapper (``util/type_table.py``)
   keyed off ``builds[].execution.runtime.platform`` — BigQuery rejects
   ``varchar``, so generic types alone fail there.
3. Opt-in semantics: without the flag the emitted schema.yml is
   unchanged (no default behavior change), except on a model that builds a
   governed BigQuery table (``test_dbt_governed_bigquery_contracts.py``).
4. The live enforcement proof: a real ``dbt build`` (duckdb) fails when
   the model SQL diverges from the contract schema (integration test,
   self-skipped when dbt is unavailable).

The constraint/enforcement rules adapt datacontract-cli's
``dbt_exporter.py`` (MIT): contracts only on constraint-supporting
materializations (table/incremental); ``not_null`` splits between
``constraints:`` (when supported) and the data-test fallback.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import yaml

from fluid_build.engines.dbt import DbtEngine, _types
from fluid_build.engines.dbt.models import _sql_type
from fluid_build.engines.dbt.schema_yml import generate_schema_yml
from fluid_build.util import type_table

# -----------------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------------


def _contract(
    *,
    schema: Optional[List[Dict[str, Any]]] = None,
    dq_rules: Optional[List[Dict[str, Any]]] = None,
    platform: str = "local",
) -> Dict[str, Any]:
    """Minimal contract with one dbt build + one expose."""
    expose_contract: Dict[str, Any] = {
        "schema": (
            schema
            if schema is not None
            else [
                {"name": "customer_id", "type": "STRING", "required": True},
                {"name": "total_orders", "type": "INTEGER"},
                {"name": "total_amount", "type": "NUMBER"},
            ]
        ),
    }
    if dq_rules is not None:
        expose_contract["dq"] = {"rules": dq_rules}
    return {
        "fluidVersion": "0.7.2",
        "kind": "DataProduct",
        "id": "gold.analytics.contracted_v1",
        "name": "Contracted Product",
        "builds": [
            {
                "id": "main_transform",
                "engine": "dbt",
                "pattern": "hybrid-reference",
                "execution": {"runtime": {"platform": platform}},
            }
        ],
        "exposes": [
            {
                "exposeId": "customer_orders",
                "kind": "table",
                "contract": expose_contract,
            }
        ],
    }


def _parsed_model(out: Dict[str, str]) -> Dict[str, Any]:
    content = out.get("models/marts/schema.yml", "")
    assert content, "expected models/marts/schema.yml in output"
    return yaml.safe_load(content)["models"][0]


def _column(model: Dict[str, Any], name: str) -> Dict[str, Any]:
    return next(c for c in model["columns"] if c["name"] == name)


# -----------------------------------------------------------------------------
# Adapter-aware type mapping (_types.py)
# -----------------------------------------------------------------------------


class TestAdapterTypeMapping:
    # (fluid_type, bigquery, snowflake, redshift, duckdb)
    MATRIX = [
        ("string", "string", "varchar", "varchar", "varchar"),
        ("integer", "int64", "number", "integer", "integer"),
        ("number", "numeric", "number", "numeric", "numeric"),
        ("float", "float64", "float", "double precision", "numeric"),
        ("boolean", "bool", "boolean", "boolean", "boolean"),
        ("date", "date", "date", "date", "date"),
        ("timestamp", "timestamp", "timestamp_ntz", "timestamp", "timestamp"),
        ("datetime", "datetime", "timestamp_ntz", "timestamp", "timestamp"),
        ("array", "json", "array", "super", "varchar"),
        ("object", "json", "object", "super", "varchar"),
    ]

    @pytest.mark.parametrize("fluid_type,bq,sf,rs,duck", MATRIX)
    def test_adapter_matrix(self, fluid_type, bq, sf, rs, duck):
        assert type_table.sql_type(fluid_type, "bigquery") == bq
        assert type_table.sql_type(fluid_type, "snowflake") == sf
        assert type_table.sql_type(fluid_type, "redshift") == rs
        assert type_table.sql_type(fluid_type, "duckdb") == duck

    def test_bigquery_never_emits_varchar(self):
        """BigQuery rejects ``varchar`` — the whole reason the mapper is
        adapter-aware. No FLUID type may map to it, unknowns included."""
        for fluid_type, *_ in self.MATRIX:
            assert type_table.sql_type(fluid_type, "bigquery") != "varchar"
        assert type_table.sql_type("mystery_type", "bigquery") == "string"

    def test_adapter_lookup_is_case_insensitive(self):
        assert type_table.sql_type("STRING", "bigquery") == "string"
        assert type_table.sql_type("String", "snowflake") == "varchar"

    def test_generic_mapping_preserved_for_skeleton_casts(self):
        """``adapter=None`` keeps the historical generic table's answers for
        every canonical FLUID scalar, and still falls back to ``varchar`` for
        a genuinely unknown type.

        Mixed case no longer falls back: ``Datetime`` used to hit the
        ``varchar`` fallback purely because the historical table's keys were
        case-sensitive, which is the same silently-wrong-type defect the
        parameterized/alias handling exists to close.
        """
        assert type_table.sql_type("string") == "varchar"
        assert type_table.sql_type("STRING") == "varchar"
        assert type_table.sql_type("float") == "numeric"
        assert type_table.sql_type("Datetime") == "timestamp"
        assert type_table.sql_type("mystery_type") == "varchar"

    def test_unknown_adapter_falls_back_to_generic(self):
        assert type_table.sql_type("string", "postgres") == "varchar"
        assert type_table.sql_type("float", "postgres") == "numeric"

    def test_models_sql_type_delegates_and_patches_flow_through(self):
        """``models._sql_type`` is a thin seam over ``type_table.sql_type``;
        a patch on the extracted module flows through (the repo's
        module-attribute-indirection extraction pattern)."""
        assert _sql_type("string") == "varchar"
        with patch("fluid_build.util.type_table.sql_type", return_value="patched"):
            assert _sql_type("string") == "patched"

    def test_adapter_for_build_platform_dispatch(self):
        """Mirrors profiles.py::_profile_for_platform platform dispatch."""
        cases = {
            "gcp": "bigquery",
            "bigquery": "bigquery",
            "Snowflake": "snowflake",
            "aws": "redshift",
            "redshift": "redshift",
            "databricks": "databricks",
            "local": "duckdb",
            "anything-else": "duckdb",
        }
        for platform, adapter in cases.items():
            build = {"execution": {"runtime": {"platform": platform}}}
            assert _types.adapter_for_build(build) == adapter, platform
        assert _types.adapter_for_build({}) == "duckdb"


# -----------------------------------------------------------------------------
# Opt-in default: no flag → byte-identical schema.yml
# -----------------------------------------------------------------------------


class TestOptInDefault:
    def test_no_flag_emits_no_contract_keys(self):
        out = generate_schema_yml(_contract())
        content = out["models/marts/schema.yml"]
        assert "contract" not in content
        assert "data_type" not in content
        assert "constraints" not in content
        # `config:` always carries `access:` now, so assert on the
        # contract key specifically rather than the container.
        assert "contract:" not in content
        assert "enforced" not in content

    def test_no_flag_is_byte_identical_to_explicit_false(self):
        contract = _contract(
            dq_rules=[{"id": "c", "type": "completeness", "selector": "customer_id"}]
        )
        implicit = generate_schema_yml(contract)
        explicit = generate_schema_yml(contract, model_contracts=False, adapter="snowflake")
        assert implicit == explicit

    def test_engine_default_emits_no_contract_keys(self):
        contract = _contract()
        files = DbtEngine().generate(contract, contract["builds"][0])
        assert "contract:" not in files["models/marts/schema.yml"]
        assert "data_type" not in files["models/marts/schema.yml"]


# -----------------------------------------------------------------------------
# Contract emission (flag on)
# -----------------------------------------------------------------------------


class TestContractEmission:
    def test_contract_enforced_on_expose_model(self):
        out = generate_schema_yml(_contract(), model_contracts=True, adapter="duckdb")
        model = _parsed_model(out)
        assert model["config"]["contract"] == {"enforced": True}
        # access shares the dict -- the contract write must MERGE, not assign
        assert model["config"]["access"] == "public"
        # Mesh annotations coexist untouched.
        assert model["config"]["access"] == "public"

    def test_every_schema_column_gets_adapter_correct_data_type(self):
        out = generate_schema_yml(_contract(), model_contracts=True, adapter="bigquery")
        model = _parsed_model(out)
        assert _column(model, "customer_id")["data_type"] == "string"
        assert _column(model, "total_orders")["data_type"] == "int64"
        assert _column(model, "total_amount")["data_type"] == "numeric"

    def test_required_column_gets_not_null_constraint(self):
        out = generate_schema_yml(_contract(), model_contracts=True, adapter="duckdb")
        col = _column(_parsed_model(out), "customer_id")
        assert col["constraints"] == [{"type": "not_null"}]

    def test_optional_column_has_no_constraints(self):
        out = generate_schema_yml(_contract(), model_contracts=True, adapter="duckdb")
        col = _column(_parsed_model(out), "total_orders")
        assert "constraints" not in col

    def test_key_column_gets_primary_key_and_not_null(self):
        schema = [
            {"name": "id", "type": "STRING", "primaryKey": True},
            {"name": "value", "type": "NUMBER"},
        ]
        out = generate_schema_yml(_contract(schema=schema), model_contracts=True, adapter="duckdb")
        col = _column(_parsed_model(out), "id")
        assert col["constraints"] == [{"type": "not_null"}, {"type": "primary_key"}]
        # The unique *test* stays: unique constraints are metadata-only on
        # most warehouses, so the post-build test still adds real checking.
        assert "unique" in col.get("tests", [])

    @pytest.mark.parametrize(
        "flags, key, held",
        [
            ([{"primaryKey": True}, {"primaryKey": True}, {}], ["a", "b"], ["a", "b"]),
            ([{"labels": {"constraint": "primary_key"}}, {"unique": True}, {}], "a", ["a"]),
            ([{"unique": True}, {"semanticType": "identifier"}, {}], None, []),
            ([{"unique": True, "required": True}, {"unique": True}, {}], None, ["a"]),
            ([{}, {"semanticType": "identifier"}, {}], "b", ["b"]),
        ],
        ids=["two flagged", "flagged beside unique", "two unique", "one required", "one"],
    )
    def test_a_model_has_one_primary_key_at_most(self, flags, key, held):
        """dbt refuses a model with a ``primary_key`` constraint on two of its columns."""
        schema = [
            {"name": name, "type": "string", **flag}
            for name, flag in zip("abc", flags, strict=True)
        ]
        out = generate_schema_yml(_contract(schema=schema), model_contracts=True, adapter="duckdb")
        model = _parsed_model(out)
        kinds = {c["name"]: [k["type"] for k in c.get("constraints", [])] for c in model["columns"]}

        on_model = [{"type": "primary_key", "columns": key}] if isinstance(key, list) else None
        assert model.get("constraints") == on_model
        on_columns = [name for name, found in kinds.items() if "primary_key" in found]
        assert on_columns == ([key] if isinstance(key, str) else [])
        assert [name for name, found in kinds.items() if "not_null" in found] == held
        tested = [c["name"] for c in model["columns"] if "unique" in c.get("tests", [])]
        if isinstance(key, list):
            # Each part may repeat: the combination is what may not.
            assert tested == []
            assert model["tests"] == [{"fluid_unique_combination": {"key_columns": key}}]
        else:
            assert tested == [n for n, flag in zip("abc", flags, strict=True) if flag]
            assert "tests" not in model

    @pytest.mark.parametrize("severity", [None, "error", "warn"])
    def test_a_key_of_several_columns_has_one_test_that_fails_the_run(self, severity):
        schema = [
            {"name": "loan_id", "type": "string", "primaryKey": True, "unique": True},
            {"name": "line_no", "type": "integer", "pk": True, "semanticType": "identifier"},
        ]
        contract = _contract(schema=schema)
        if severity:
            rule = {
                "id": "key",
                "type": "uniqueness",
                "selector": "line_no, loan_id",
                "severity": severity,
            }
            contract["exposes"][0]["contract"]["dq"] = {"rules": [rule]}

        model = _parsed_model(generate_schema_yml(contract))

        assert _column(model, "loan_id")["tests"] == ["unique"]
        assert "tests" not in _column(model, "line_no")
        combined = [t["fluid_unique_combination"] for t in model["tests"]]
        levels = [body.get("config", {}).get("severity") for body in combined]
        assert len([level for level in levels if level != "warn"]) == 1
        assert len(combined) == (2 if severity == "warn" else 1)

    def test_a_key_that_no_test_can_name_is_said(self, caplog):
        schema = [
            {"name": "loan id", "type": "string", "primaryKey": True},
            {"name": "line_no", "type": "integer", "primaryKey": True},
        ]
        model = _parsed_model(generate_schema_yml(_contract(schema=schema)))
        assert "tests" not in model
        assert "no dbt test for the primary key (loan id, line_no)" in caplog.text

    def test_not_null_splits_from_tests_into_constraints(self):
        """Borrowed datacontract-cli rule: when constraints are supported,
        not_null intent lives in ``constraints:`` and the redundant
        post-build ``not_null`` data test is dropped — including one
        derived from a dq completeness rule on the same column."""
        contract = _contract(
            dq_rules=[{"id": "c", "type": "completeness", "selector": "customer_id"}]
        )
        # Without the flag the not_null test is present (pre-existing path).
        col_off = _column(_parsed_model(generate_schema_yml(contract)), "customer_id")
        assert "not_null" in col_off["tests"]
        # With the flag it moves into constraints.
        out = generate_schema_yml(contract, model_contracts=True, adapter="duckdb")
        col_on = _column(_parsed_model(out), "customer_id")
        assert col_on["constraints"] == [{"type": "not_null"}]
        assert "not_null" not in col_on.get("tests", [])

    def test_a_not_null_test_that_only_warns_is_superseded_too(self):
        warn = {"id": "id_set", "type": "completeness", "selector": "id", "severity": "warn"}
        columns = [{"name": "id", "type": "integer", "unique": True}]

        model = _parsed_model(
            generate_schema_yml(
                _contract(schema=columns, dq_rules=[warn]), model_contracts=True, adapter="duckdb"
            )
        )

        column = _column(model, "id")
        assert {"type": "not_null"} in column["constraints"]
        assert column["tests"] == ["unique"]

    def test_non_not_null_tests_survive(self):
        contract = _contract(
            dq_rules=[
                {
                    "id": "v",
                    "type": "valid_values",
                    "selector": "customer_id",
                    "values": ["a", "b"],
                }
            ]
        )
        out = generate_schema_yml(contract, model_contracts=True, adapter="duckdb")
        col = _column(_parsed_model(out), "customer_id")
        assert any(isinstance(t, dict) and "accepted_values" in t for t in col["tests"])


# -----------------------------------------------------------------------------
# Skip rules — cases where enforcement must NOT be emitted
# -----------------------------------------------------------------------------


class TestContractSkipRules:
    def test_orphan_dq_column_skips_contract_for_model(self):
        """dbt hard-errors on a contracted model column without data_type
        ("Contracted models require data_type to be defined for each
        column", verified live on dbt-core 1.11). A dq rule can reference
        a column absent from schema[] whose type is unknowable — such a
        model skips enforcement entirely rather than emitting YAML that
        fails on our output instead of on user drift."""
        contract = _contract(
            dq_rules=[{"id": "x", "type": "completeness", "selector": "not_in_schema"}]
        )
        out = generate_schema_yml(contract, model_contracts=True, adapter="duckdb")
        model = _parsed_model(out)
        assert "contract" not in (model.get("config") or {})
        assert all("data_type" not in c for c in model["columns"])
        assert all("constraints" not in c for c in model["columns"])
        # The orphan's declared check is still emitted as a test.
        orphan = _column(model, "not_in_schema")
        assert "not_null" in orphan["tests"]

    def test_empty_schema_skips_contract(self):
        contract = _contract(
            schema=[],
            dq_rules=[{"id": "c", "type": "completeness", "selector": "some_col"}],
        )
        out = generate_schema_yml(contract, model_contracts=True, adapter="duckdb")
        model = _parsed_model(out)
        assert "contract" not in (model.get("config") or {})

    def test_unsupported_materialization_skips_contract(self):
        """Contracts are only enforced on constraint-supporting
        materializations (table/incremental — datacontract-cli's
        ``_supports_constraints``). If the marts layer ever became a
        view, enforcement must be skipped, and the module-indirection
        seam on ``models._layer_materialization`` carries the patch."""
        with patch("fluid_build.engines.dbt.models._layer_materialization", return_value="view"):
            out = generate_schema_yml(_contract(), model_contracts=True, adapter="duckdb")
        model = _parsed_model(out)
        assert "contract" not in (model.get("config") or {})
        assert all("constraints" not in c for c in model["columns"])
        # Fallback path: not_null intent stays as a data test.
        assert "not_null" in _column(model, "customer_id")["tests"]


# -----------------------------------------------------------------------------
# Engine plumbing — DbtEngine.generate resolves the adapter from the build
# -----------------------------------------------------------------------------


class TestEnginePlumbing:
    def test_generate_passes_adapter_from_build_platform(self):
        contract = _contract(platform="snowflake")
        files = DbtEngine().generate(contract, contract["builds"][0], model_contracts=True)
        model = yaml.safe_load(files["models/marts/schema.yml"])["models"][0]
        assert model["config"]["contract"] == {"enforced": True}
        # access shares the dict -- the contract write must MERGE, not assign
        assert model["config"]["access"] == "public"
        assert _column(model, "total_orders")["data_type"] == "number"  # snowflake

    def test_generate_bigquery_platform_yields_bigquery_types(self):
        contract = _contract(platform="gcp")
        files = DbtEngine().generate(contract, contract["builds"][0], model_contracts=True)
        model = yaml.safe_load(files["models/marts/schema.yml"])["models"][0]
        assert _column(model, "customer_id")["data_type"] == "string"
        assert _column(model, "total_orders")["data_type"] == "int64"


# -----------------------------------------------------------------------------
# CLI wiring — --model-contracts flag
# -----------------------------------------------------------------------------


class TestGenerateSpeedTransformationArgparse:
    def _parse(self, argv):
        from fluid_build.cli import generate_speed_transformation

        parser = argparse.ArgumentParser()
        sp = parser.add_subparsers(dest="generate_sub")
        generate_speed_transformation.register_subcommand(sp)
        return parser.parse_args(argv)

    def test_model_contracts_flag_registered(self):
        ns = self._parse(["speed-transformation", "--model-contracts"])
        assert ns.model_contracts is True

    def test_model_contracts_default_false(self):
        """Opt-in: enforcement fails builds for already-drifted user SQL,
        so the right first ship is default-off."""
        ns = self._parse(["speed-transformation"])
        assert ns.model_contracts is False


# -----------------------------------------------------------------------------
# Live enforcement proof — real dbt build on duckdb
# -----------------------------------------------------------------------------


def _find_dbt() -> Optional[str]:
    """Locate the dbt CLI: prefer the running venv's bin, then PATH."""
    candidate = Path(sys.executable).parent / "dbt"
    if candidate.exists():
        return str(candidate)
    return shutil.which("dbt")


_CONFORMANT_SQL = """{{ config(materialized='table') }}
select
    cast('c1' as varchar) as customer_id,
    cast(3 as integer) as total_orders,
    cast(12.5 as numeric) as total_amount
"""

_DRIFTED_SQL_DROPPED_COLUMN = """{{ config(materialized='table') }}
select
    cast('c1' as varchar) as customer_id,
    cast(3 as integer) as total_orders
"""

_DRIFTED_SQL_RETYPED_COLUMN = """{{ config(materialized='table') }}
select
    cast('c1' as varchar) as customer_id,
    cast('three' as varchar) as total_orders,
    cast(12.5 as numeric) as total_amount
"""


@pytest.mark.integration
@pytest.mark.slow
class TestLiveDbtBuildEnforcement:
    """ACCEPTANCE: with --model-contracts, a REAL ``dbt build`` fails when
    the model SQL diverges from exposes[].contract.schema[] (duckdb)."""

    @pytest.fixture()
    def dbt_project(self, tmp_path: Path):
        dbt = _find_dbt()
        if dbt is None:
            pytest.skip("dbt CLI not available")
        contract = _contract()  # local platform → duckdb profile
        build = contract["builds"][0]
        out_dir = tmp_path / "dbt_project"
        files = DbtEngine().generate(contract, build, output_dir=out_dir, model_contracts=True)
        out_dir.mkdir(parents=True)
        for rel_path, content in files.items():
            target = out_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return dbt, out_dir

    def _dbt_build(self, dbt: str, project_dir: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [dbt, "build", "--project-dir", str(project_dir), "--profiles-dir", str(project_dir)],
            capture_output=True,
            text=True,
            check=False,
            cwd=project_dir,
            timeout=300,
        )

    def test_conformant_model_builds_then_drift_fails(self, dbt_project):
        dbt, project_dir = dbt_project
        model_sql = project_dir / "models" / "marts" / "customer_orders.sql"

        # 1. Conformant SQL → dbt build passes with the enforced contract.
        model_sql.write_text(_CONFORMANT_SQL, encoding="utf-8")
        ok = self._dbt_build(dbt, project_dir)
        assert ok.returncode == 0, f"conformant build failed:\n{ok.stdout}\n{ok.stderr}"

        # 2. Drop a contracted column → contract failure.
        model_sql.write_text(_DRIFTED_SQL_DROPPED_COLUMN, encoding="utf-8")
        dropped = self._dbt_build(dbt, project_dir)
        assert dropped.returncode != 0
        assert "enforced contract that failed" in dropped.stdout
        assert "missing in definition" in dropped.stdout

        # 3. Retype a contracted column → contract failure.
        model_sql.write_text(_DRIFTED_SQL_RETYPED_COLUMN, encoding="utf-8")
        retyped = self._dbt_build(dbt, project_dir)
        assert retyped.returncode != 0
        assert "enforced contract that failed" in retyped.stdout
        assert "data type mismatch" in retyped.stdout

    def test_without_flag_drifted_model_ships_silently(self, tmp_path: Path):
        """The pre-flag status quo the card exists to fix: schema drift in
        user-edited SQL builds fine without enforcement."""
        dbt = _find_dbt()
        if dbt is None:
            pytest.skip("dbt CLI not available")
        contract = _contract()
        build = contract["builds"][0]
        out_dir = tmp_path / "dbt_project_noflag"
        files = DbtEngine().generate(contract, build, output_dir=out_dir)
        out_dir.mkdir(parents=True)
        for rel_path, content in files.items():
            target = out_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        (out_dir / "models" / "marts" / "customer_orders.sql").write_text(
            _DRIFTED_SQL_DROPPED_COLUMN, encoding="utf-8"
        )
        # dbt run (not build) — skip the not_null data tests; the point is
        # that the *schema shape* is unenforced without the flag.
        result = subprocess.run(
            [dbt, "run", "--project-dir", str(out_dir), "--profiles-dir", str(out_dir)],
            capture_output=True,
            text=True,
            check=False,
            cwd=out_dir,
            timeout=300,
        )
        assert result.returncode == 0, f"unexpected failure:\n{result.stdout}\n{result.stderr}"


# -----------------------------------------------------------------------------
# Parameterized / alias contract types (regression)
#
# ``column.type`` explicitly admits SQL alias spellings and "a parameterized
# form such as decimal(18,4)". Every one of them used to miss the 10-key
# adapter table and land on ``_ADAPTER_FALLBACK['snowflake'] = 'varchar'``, so
# a Snowflake table declared ``number(12,2)`` was built as
# ``VARCHAR(16777216)`` and ``dbt run`` reported success.
# -----------------------------------------------------------------------------


class TestParameterizedAndAliasTypes:
    # (declared type, snowflake, bigquery, redshift, duckdb)
    MATRIX = [
        ("number(12,2)", "number(12,2)", "numeric(12,2)", "numeric(12,2)", "numeric(12,2)"),
        ("decimal(18,4)", "decimal(18,4)", "numeric(18,4)", "decimal(18,4)", "decimal(18,4)"),
        # BigQuery: the type the BigQuery IaC emitter writes, which carries a
        # precision on a decimal only (tests/iac/test_iac_type_table_drift.py).
        ("varchar(25)", "varchar(25)", "string", "varchar(25)", "varchar(25)"),
        # 38 integer digits are a BIGNUMERIC on BigQuery (a NUMERIC holds 29).
        ("NUMBER(38,0)", "number(38,0)", "bignumeric(38,0)", "numeric(38,0)", "numeric(38,0)"),
        ("bigint", "number", "int64", "bigint", "bigint"),
        ("text", "varchar", "string", "varchar", "varchar"),
        ("double", "float", "float64", "double precision", "numeric"),
        # A zone-less timestamp is BigQuery DATETIME.
        ("timestamp_ntz", "timestamp_ntz", "datetime", "timestamp", "timestamp"),
        ("variant", "variant", "json", "super", "varchar"),
        ("decimal", "decimal", "numeric", "decimal", "decimal"),
    ]

    @pytest.mark.parametrize("declared,sf,bq,rs,duck", MATRIX)
    def test_declared_type_is_honoured(self, declared, sf, bq, rs, duck):
        assert type_table.sql_type(declared, "snowflake") == sf
        assert type_table.sql_type(declared, "bigquery") == bq
        assert type_table.sql_type(declared, "redshift") == rs
        assert type_table.sql_type(declared, "duckdb") == duck

    def test_no_parameterized_type_collapses_to_bare_varchar(self):
        """The exact 0.13.0 symptom: every parameterized form fell through to
        ``_ADAPTER_FALLBACK['snowflake']`` and the column landed as
        ``VARCHAR(16777216)``."""
        for declared, *_ in self.MATRIX:
            if "(" not in declared:
                continue
            assert type_table.sql_type(declared, "snowflake") != "varchar"
            assert "(" in type_table.sql_type(declared, "snowflake")

    def test_arguments_are_whitespace_normalized(self):
        """Generated artifacts must be byte-stable for the same intent."""
        assert type_table.sql_type("number(12, 2)", "snowflake") == type_table.sql_type(
            "number(12,2)", "snowflake"
        )

    def test_arguments_dropped_when_the_resolved_type_takes_none(self):
        """Better a bare type than SQL the warehouse rejects."""
        assert type_table.sql_type("array(4)", "snowflake") == "array"
        assert type_table.sql_type("boolean(1)", "snowflake") == "boolean"

    def test_split_parameterized(self):
        assert type_table.split_parameterized("decimal(18,4)") == ("decimal", "18,4")
        assert type_table.split_parameterized("varchar(25)") == ("varchar", "25")
        assert type_table.split_parameterized("bigint") == ("bigint", None)
        assert type_table.split_parameterized("number()") == ("number", None)


# -----------------------------------------------------------------------------
# Skeleton casts and contract data_type must resolve through ONE table
#
# ``models._sql_type`` used the generic table (float→numeric, array→varchar,
# object→varchar) while ``schema_yml`` used the adapter table (float→float,
# array→array, object→object), so a freshly generated ``--model-contracts``
# project failed its own contract on the first ``dbt run``:
# ``C_FLOAT FIXED vs REAL``, ``C_ARRAY TEXT vs ARRAY``.
# -----------------------------------------------------------------------------


class TestSkeletonCastsMatchContractDataType:
    DIVERGENT = ["float", "array", "object", "number(12,2)", "variant", "timestamp"]

    @pytest.mark.parametrize("fluid_type", DIVERGENT)
    def test_cast_and_data_type_agree_on_snowflake(self, fluid_type):
        contract = _contract(schema=[{"name": "c", "type": fluid_type}], platform="snowflake")
        files = DbtEngine().generate(contract, contract["builds"][0], model_contracts=True)
        model = _parsed_model(files)
        declared = _column(model, "c")["data_type"]
        sql = files["models/marts/customer_orders.sql"]
        assert f"cast(null as {declared}) as c" in sql, sql

    def test_generic_table_is_still_used_without_an_adapter(self):
        assert _sql_type("float") == "numeric"
        assert _sql_type("float", "snowflake") == "float"
