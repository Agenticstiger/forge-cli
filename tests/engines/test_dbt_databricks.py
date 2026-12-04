# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt on Databricks: the generated profile and column types (Trello qonTQaoc).

``fluid generate`` wrote a DuckDB ``profiles.yml`` and DuckDB column types for a
dbt build on Databricks, and a contract that named Databricks only on its
binding got DuckDB too. Pinned: the profile, the types, the binding fallback,
and that the generated profile and the dbt runner's own connect the same way.
"""

from __future__ import annotations

import re
from typing import Any, Dict

import pytest
import yaml

from fluid_build.build_runners.dbt.profiles import _build_generated_dbt_profile
from fluid_build.engines.dbt import _types
from fluid_build.engines.dbt.profiles import _profile_for_platform, generate_profiles
from fluid_build.util import type_table

pytestmark = [pytest.mark.unit, pytest.mark.databricks]


def _contract(runtime_platform: str = "") -> Dict[str, Any]:
    build: Dict[str, Any] = {"id": "dbt_daily", "engine": "dbt", "execution": {"runtime": {}}}
    if runtime_platform:
        build["execution"]["runtime"]["platform"] = runtime_platform
    return {
        "id": "sales.orders",
        "exposes": [
            {
                "exposeId": "orders",
                "binding": {
                    "platform": "databricks",
                    "format": "delta_table",
                    "location": {"database": "main", "schema": "sales", "table": "orders"},
                },
                "contract": {"schema": [{"name": "amount", "type": "number"}]},
            }
        ],
        "builds": [build],
    }


def _dev(content: str) -> Dict[str, Any]:
    return list(yaml.safe_load(content).values())[0]["outputs"]["dev"]


class TestProfile:
    def test_databricks_profile_not_duckdb(self):
        dev = _profile_for_platform("databricks", "p")["p"]["outputs"]["dev"]
        assert dev["type"] == "databricks"

    def test_catalog_and_schema_come_from_the_binding(self):
        contract = _contract("databricks")
        dev = _dev(generate_profiles(contract, contract["builds"][0]))
        assert dev["catalog"] == "main" and dev["schema"] == "sales"
        assert dev["host"] == "{{ env_var('DATABRICKS_HOST') }}"
        assert dev["token"] == "{{ env_var('DATABRICKS_TOKEN') }}"

    def test_the_schema_comes_from_the_catalogs_binding(self):
        # A BigQuery expose listed first must not lend its dataset to the
        # Databricks profile, whose catalog comes from the Databricks binding.
        contract = _contract("databricks")
        gcp = {"exposeId": "bq", "binding": {"platform": "gcp", "location": {"dataset": "ds"}}}
        contract["exposes"].insert(0, gcp)
        dev = _dev(generate_profiles(contract, contract["builds"][0]))
        assert dev["catalog"] == "main" and dev["schema"] == "sales"

    def test_a_binding_only_contract_gets_databricks(self):
        contract = _contract()  # no builds[].execution.runtime.platform
        assert _dev(generate_profiles(contract, contract["builds"][0]))["type"] == "databricks"
        assert _types.adapter_for_build(contract["builds"][0], contract) == "databricks"

    def test_runtime_platform_still_wins(self):
        contract = _contract("snowflake")
        assert _dev(generate_profiles(contract, contract["builds"][0]))["type"] == "snowflake"

    def test_generated_and_runner_profiles_agree(self, monkeypatch):
        """Same keys and the same environment variables as the dbt runner's profile."""
        names = {
            "DATABRICKS_HOST": "h",
            "DATABRICKS_HTTP_PATH": "p",
            "DATABRICKS_TOKEN": "t",  # pragma: allowlist secret
            "DATABRICKS_CATALOG": "c",
            "DATABRICKS_SCHEMA": "s",
        }
        for name, value in names.items():
            monkeypatch.setenv(name, value)
        runner = _build_generated_dbt_profile(
            {"execution": {"runtime": {"platform": "databricks"}}}, {}
        )
        runner_dev = list(runner.values())[0]["outputs"]
        runner_dev = list(runner_dev.values())[0]
        template = _profile_for_platform("databricks", "p")["p"]["outputs"]["dev"]
        assert set(template) == set(runner_dev)
        referenced = set(re.findall(r"env_var\('([A-Z_]+)'", " ".join(map(str, template.values()))))
        assert referenced == set(names)


class TestCredentialPlaceholders:
    @pytest.mark.parametrize(
        "value",
        [
            "{{ env.DATABRICKS_TOKEN }}",
            "${DATABRICKS_TOKEN}",
            "{{ env_var('DB_PASSWORD') }}",
            # Jinja beyond the allowlist is refused whatever it reads.
            '{{ env_var("DATABRICKS_" ~ "TOKEN") }}',
            '{{ env_var ("DATABRICKS_TOKEN") }}',
            '{% set n = "DATABRICKS_TOKEN" %}{{ env_var(n) }}',
            "{# a comment #}main",
            # A placeholder in the default would become a second, unscanned env_var.
            "{{ env_var('DBX_CATALOG', '$DATABRICKS_TOKEN') }}",
            # Translated, the inner placeholder splits the default: the outer call
            # then reads DATABRICKS_TOKEN with nothing left to scan it.
            "{{ env_var('DATABRICKS_TOKEN', 'a{{ env.or }}b') }}",
            "{{ env_var('a{{ env.or }}') }}",
            # Jinja reads '\' as an open string, so the call runs on into the rest.
            "{{ env_var('A', '\\') }}x' ~ env_var('DATABRICKS_TOKEN') ~ '') }}",
        ],
    )
    def test_a_credential_never_becomes_the_catalog_or_schema(self, value):
        contract = _contract("databricks")
        contract["exposes"][0]["binding"]["location"].update(database=value, schema=value)
        dev = _dev(generate_profiles(contract, contract["builds"][0]))
        assert dev["catalog"] == "{{ env_var('DATABRICKS_CATALOG') }}"
        assert dev["schema"] == "{{ env_var('DATABRICKS_SCHEMA', 'default') }}"

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("{{ env_var('DBX_CATALOG') }}", "{{ env_var('DBX_CATALOG') }}"),
            ("{{ env_var('DBX_CATALOG', 'main') }}", "{{ env_var('DBX_CATALOG', 'main') }}"),
            ("lake_{{ env.ENV_NAME }}", "lake_{{ env_var('ENV_NAME') }}"),
        ],
    )
    def test_the_allowed_forms_pass(self, value, expected):
        contract = _contract("databricks")
        contract["exposes"][0]["binding"]["location"]["database"] = value
        assert _dev(generate_profiles(contract, contract["builds"][0]))["catalog"] == expected

    def test_an_ordinary_placeholder_still_resolves(self):
        contract = _contract("databricks")
        contract["exposes"][0]["binding"]["location"]["database"] = "{{ env.DBX_CATALOG }}"
        dev = _dev(generate_profiles(contract, contract["builds"][0]))
        assert dev["catalog"] == "{{ env_var('DBX_CATALOG') }}"


class TestTypes:
    @pytest.mark.parametrize(
        "fluid,databricks",
        [
            ("string", "string"),
            ("integer", "int"),
            ("int8", "bigint"),
            ("bigint", "bigint"),
            ("float", "double"),
            ("double", "double"),
            ("number", "decimal"),
            ("decimal(12, 2)", "decimal(12,2)"),
            ("boolean", "boolean"),
            ("timestamp", "timestamp"),
            ("datetime", "timestamp_ntz"),
            ("time", "string"),
            ("array", "array<string>"),
            ("object", "variant"),
            ("json", "variant"),
            ("bytes", "binary"),
            ("varchar(25)", "string"),
            ("geography", "string"),
        ],
    )
    def test_sql_type(self, fluid, databricks):
        assert type_table.sql_type(fluid, "databricks") == databricks

    @pytest.mark.parametrize(
        "fluid,known",
        [("number", True), ("varchar(25)", True), ("json", True), ("geography", False)],
    )
    def test_known_type_tells_a_mapping_from_the_fallback(self, fluid, known):
        assert type_table.known_type(fluid, "databricks") is known
        assert type_table.known_type("array<int>", "databricks") is False

    def test_a_bare_number_warns_about_scale_zero(self):
        contract = _contract("databricks")
        warnings = _types.precision_warnings(contract, contract["builds"][0])
        assert warnings and "DECIMAL(10,0)" in warnings[0]


class TestRuntimePlatformRequired:
    """A dbt build for a Databricks expose must say where it runs."""

    @staticmethod
    def _issues(contract: Dict[str, Any]):
        return [m for e, m in _types.engine_issues(contract["builds"][0], contract) if e]

    def test_validate_refuses_and_names_the_field(self, tmp_path, monkeypatch, capsys):
        from fluid_build.cli import main

        monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh1")
        contract = _contract()
        contract.update({"fluidVersion": "0.7.3", "kind": "DataProduct", "name": "orders"})
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract))
        code = main(["validate", str(path)])
        out = capsys.readouterr()
        text = out.out + out.err
        assert code != 0
        assert "builds[0].execution.runtime.platform" in text
        assert "databricks" in text

    def test_databricks_runtime_is_not_refused(self):
        assert self._issues(_contract("databricks")) == []

    def test_local_runtime_is_not_refused(self):
        assert self._issues(_contract("local")) == []

    def test_local_exposes_without_runtime_are_not_refused(self):
        contract = _contract()
        contract["exposes"][0]["binding"]["platform"] = "duckdb"
        assert self._issues(contract) == []

    def test_a_build_whose_outputs_are_local_only_is_not_refused(self):
        contract = _contract()
        contract["exposes"].append(
            {"exposeId": "orders_local", "binding": {"platform": "local", "format": "csv"}}
        )
        contract["builds"][0]["outputs"] = ["orders_local"]
        assert self._issues(contract) == []

    def test_a_build_whose_outputs_name_the_databricks_expose_is_refused(self):
        contract = _contract()
        contract["exposes"].append(
            {"exposeId": "orders_local", "binding": {"platform": "local", "format": "csv"}}
        )
        contract["builds"][0]["outputs"] = ["orders_local", "orders"]
        (message,) = self._issues(contract)
        assert "builds[0].execution.runtime.platform" in message

    def test_dbt_databricks_engine_is_refused(self):
        contract = _contract()
        contract["builds"][0]["engine"] = "dbt-databricks"
        (message,) = self._issues(contract)
        assert "builds[0].execution.runtime.platform" in message

    def test_message_names_the_id_and_no_other_contract_value(self):
        contract = _contract()
        contract["builds"][0]["id"] = "we ird'\"id"
        contract["exposes"][0]["binding"]["location"]["table"] = "secret_table_name"
        (message,) = self._issues(contract)
        assert "build 'we ird'\"id'" in message
        assert "secret_table_name" not in message
        assert "sales" not in message

    def test_an_id_is_spelled_out_when_unprintable_and_cut_when_long(self):
        contract = _contract()
        contract["builds"][0]["id"] = "b\x1b[2J\nPASSED: forged‮"
        (message,) = self._issues(contract)
        assert "\n" not in message and "\x1b" not in message and "‮" not in message
        assert "build 'b\\x1b[2J\\nPASSED: forged\\u202e'" in message
        contract["builds"][0]["id"] = "b" * 5000
        (message,) = self._issues(contract)
        assert len(message) < 600
        assert f"build '{'b' * 80}... (4,920 more characters)'" in message


@pytest.mark.parametrize(
    ("check", "said"),
    [
        ("unmapped_column_types", "dbt column type check could not run"),
        ("runtime_platform_unset_for_databricks", "dbt runtime-platform check could not run"),
    ],
)
def test_a_dbt_check_that_crashes_fails_validate_closed(
    check: str, said: str, tmp_path, monkeypatch, capsys
) -> None:
    from fluid_build.cli import main

    def crash(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(_types, check, crash)
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh1")
    contract = _contract()
    contract.update({"fluidVersion": "0.7.3", "kind": "DataProduct", "name": "orders"})
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract))
    code = main(["validate", str(path)])
    out = capsys.readouterr()
    assert code != 0
    assert said in out.out + out.err
