# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt model that builds a governed BigQuery table keeps its required columns REQUIRED.

dbt-bigquery rebuilds a ``table`` model, and an ``incremental`` one under ``--full-refresh``,
with CREATE OR REPLACE TABLE. Without a model contract the new table takes its schema from the
SELECT, so every column is NULLABLE; the module marks the contract's required columns
REQUIRED, the google provider cannot tighten a mode in place, and the apply that declares the
row access policies and policy tags again plans the table's replacement, which the data-loss
gate refuses. Under an enforced contract dbt-bigquery writes the column list with its
constraints (``create or replace table t (id string not null, ...) as (select ...)``), so a
``not_null`` column stays REQUIRED.

So the dbt project forge generates enforces a contract by default on every model that builds
a BigQuery table the contract governs with row filters or column restrictions, and its types
and modes are the ones the module declares.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._types import unmapped_column_types
from fluid_build.engines.dbt.schema_yml import generate_schema_yml
from fluid_build.iac import build_module, get_iac_plugin, runner
from fluid_build.iac.providers.gcp import governs_bigquery_table
from tests.iac.test_iac_gcp_governance_plan import (  # noqa: F401  (fake, tofu_env: fixtures)
    PROJECT,
    ROW_POLICIES,
    TABLE,
    _actions,
    _addresses,
    _apply,
    _live,
    _plan,
    _row_filtered,
    fake,
    tofu_env,
)

pytestmark = pytest.mark.unit

ANALYSTS = "group:analysts@company.example"

#: BigQuery's two spellings of one type: the DDL name and the name its API returns.
_SAME_TYPE = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL"}


def _contract(*, governed: Optional[str] = "rows", platform: str = "gcp") -> Dict[str, Any]:
    """One table and the dbt build that writes it; ``governed`` is ``rows``, ``columns`` or
    ``None``, and ``platform`` the table's (``gcp`` for BigQuery)."""
    binding: Dict[str, Any] = {"platform": platform}
    if platform == "gcp":
        binding["format"] = "bigquery_table"
        binding["location"] = {"project": "garden-demo-001", "dataset": "sales", "table": "orders"}
        binding["principals"] = {ANALYSTS: "group:analysts@fluid-fake.test-corp.com"}
    else:
        binding["format"] = "snowflake_table"
        binding["location"] = {"database": "GARDEN", "schema": "SALES", "table": "ORDERS"}
    exposure: Dict[str, Any] = {
        "exposeId": "orders",
        "kind": "table",
        "binding": binding,
        "contract": {
            "schema": [
                {"name": "order_id", "type": "string", "required": True},
                {"name": "consent", "type": "boolean", "required": True},
                {"name": "amount", "type": "integer"},
                {"name": "email", "type": "string"},
                {"name": "placed_at", "type": "timestamp"},
            ]
        },
    }
    if governed == "rows":
        exposure["policy"] = {
            "authz": {
                "rowFilters": [
                    {"principal": ANALYSTS, "name": "consented", "where": "consent = true"}
                ]
            }
        }
    elif governed == "columns":
        exposure["policy"] = {
            "authz": {
                "columnRestrictions": [
                    {"principal": ANALYSTS, "columns": ["email"], "access": "deny"}
                ]
            }
        }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.orders",
        "name": "Garden orders",
        "metadata": {"owner": {"team": "garden"}},
        "accessPolicy": {"grants": [{"principal": ANALYSTS, "permissions": ["read"]}]},
        "exposes": [exposure],
        "builds": [
            {
                "id": "orders_model",
                "engine": "dbt-bigquery" if platform == "gcp" else "dbt-snowflake",
                "pattern": "hybrid-reference",
                "outputs": ["orders"],
                "properties": {"model": "orders"},
            }
        ],
    }


def _model(files: Dict[str, str]) -> Dict[str, Any]:
    return yaml.safe_load(files["models/marts/schema.yml"])["models"][0]


def _not_null(column: Dict[str, Any]) -> bool:
    return {"type": "not_null"} in (column.get("constraints") or [])


@pytest.mark.parametrize("governed", ["rows", "columns"])
def test_a_model_that_builds_a_governed_bigquery_table_enforces_its_contract(
    governed: str,
) -> None:
    model = _model(generate_schema_yml(_contract(governed=governed), adapter="bigquery"))

    assert model["config"]["contract"] == {"enforced": True}
    assert model["config"]["access"] == "public"
    columns = {c["name"]: c for c in model["columns"]}
    assert {name: _not_null(c) for name, c in columns.items()} == {
        "order_id": True,
        "consent": True,
        "amount": False,
        "email": False,
        "placed_at": False,
    }
    assert all(c.get("data_type") for c in columns.values())


@pytest.mark.parametrize(
    ("governed", "platform", "adapter"),
    [(None, "gcp", "bigquery"), ("rows", "snowflake", "snowflake")],
    ids=["ungoverned-bigquery-table", "governed-table-elsewhere"],
)
def test_other_models_keep_the_opt_in_default(
    governed: Optional[str], platform: str, adapter: str
) -> None:
    content = generate_schema_yml(_contract(governed=governed, platform=platform), adapter=adapter)
    assert "contract:" not in content["models/marts/schema.yml"]


def _with_keys() -> Dict[str, Any]:
    """The contract with two key columns that are not required: ``amount`` and ``email``."""
    contract = _contract()
    for column in contract["exposes"][0]["contract"]["schema"][2:4]:
        column["unique"] = True
    return contract


def test_the_default_contract_holds_only_what_the_module_declares() -> None:
    """A key column the contract does not require stays NULLABLE, as the module declares it,
    and gets no primary key: dbt refuses two column-level primary keys, and BigQuery would
    hold a key the module does not declare."""
    model = _model(generate_schema_yml(_with_keys(), adapter="bigquery"))
    constraints = {c["name"]: c.get("constraints", []) for c in model["columns"]}
    assert constraints == {
        "order_id": [{"type": "not_null"}],
        "consent": [{"type": "not_null"}],
        "amount": [],
        "email": [],
        "placed_at": [],
    }


def test_an_opted_in_contract_keeps_its_key_constraints() -> None:
    """The one primary key: ``email`` is a key too, and dbt refuses a second constraint."""
    contract = _with_keys()
    contract["exposes"][0]["contract"]["schema"][2]["primaryKey"] = True
    model = _model(generate_schema_yml(contract, model_contracts=True, adapter="bigquery"))
    constraints = {c["name"]: c.get("constraints") for c in model["columns"]}
    assert constraints["amount"] == [{"type": "not_null"}, {"type": "primary_key"}]
    assert constraints["email"] is None


def test_a_governed_model_that_cannot_enforce_a_contract_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A data rule on a column the schema does not declare leaves the contract unwritable."""
    contract = _contract()
    contract["exposes"][0]["contract"]["dq"] = {
        "rules": [{"id": "known", "type": "completeness", "selector": "loyalty_tier"}]
    }
    with caplog.at_level(logging.WARNING):
        model = _model(generate_schema_yml(contract, adapter="bigquery"))

    assert "contract" not in model.get("config", {})
    warned = " ".join(r.getMessage() for r in caplog.records)
    assert "orders" in warned and "NULLABLE" in warned


@pytest.mark.parametrize("schema", ["no-required-column", "empty"])
def test_a_governed_model_with_no_required_column_has_nothing_to_lose(
    caplog: pytest.LogCaptureFixture, schema: str
) -> None:
    """Without a required column the rebuild's NULLABLE columns are what the module declares,
    so a contract that cannot be written loses nothing and draws no warning."""
    contract = _contract()
    section = contract["exposes"][0]["contract"]
    if schema == "empty":
        section["schema"] = []
    else:
        for column in section["schema"]:
            column.pop("required", None)
        section["dq"] = {
            "rules": [{"id": "known", "type": "completeness", "selector": "loyalty_tier"}]
        }
    with caplog.at_level(logging.WARNING):
        generate_schema_yml(contract, adapter="bigquery")

    assert "dbt_model_contract_skipped" not in caplog.text


@pytest.mark.parametrize(("governed", "refused"), [("rows", 1), (None, 0)])
def test_the_default_contract_types_an_embedded_logic_model_s_columns(
    governed: Optional[str], refused: int
) -> None:
    """The default contract types each column of a governed table's model whatever the build's
    pattern, so a type dbt on BigQuery does not map is refused, as under --model-contracts. An
    ungoverned table's embedded-logic model is the build's own SQL, so it is not judged."""
    contract = _contract(governed=governed)
    contract["builds"][0]["pattern"] = "embedded-logic"
    contract["exposes"][0]["contract"]["schema"].append({"name": "visits", "type": "hugeint"})

    messages = unmapped_column_types(contract["builds"][0], contract)

    assert len(messages) == refused
    assert all("'visits'" in m and "'hugeint'" in m for m in messages)


def test_the_generated_project_enforces_it() -> None:
    contract = _contract()
    files = DbtEngine().generate(contract, contract["builds"][0])
    assert _model(files)["config"]["contract"] == {"enforced": True}


def _module_columns(contract: Dict[str, Any]) -> Dict[str, Tuple[str, str]]:
    """``{name: (type, mode)}`` of the BigQuery table the GCP module declares."""
    module = json.loads(build_module(get_iac_plugin("gcp"), contract))
    [table] = module["resource"]["google_bigquery_table"].values()
    return {f["name"]: (f["type"], f["mode"]) for f in json.loads(table["schema"])}


def _contract_columns(contract: Dict[str, Any]) -> Dict[str, Tuple[str, str]]:
    """``{name: (type, mode)}`` of the table an enforced-contract CTAS creates."""
    model = _model(generate_schema_yml(contract, adapter="bigquery"))
    return {
        c["name"]: (str(c["data_type"]).upper(), "REQUIRED" if _not_null(c) else "NULLABLE")
        for c in model["columns"]
    }


def test_the_contract_builds_the_table_the_module_declares() -> None:
    """Same types, same modes: the apply after a rebuild finds nothing to replace."""

    def same(columns: Dict[str, Tuple[str, str]]) -> Dict[str, Tuple[str, str]]:
        return {name: (_SAME_TYPE.get(t, t), mode) for name, (t, mode) in columns.items()}

    contract = _with_keys()
    assert same(_contract_columns(contract)) == same(_module_columns(contract))


def test_the_predicate_reads_only_bigquery_tables_with_row_filters_or_column_restrictions() -> None:
    def judged(**options: Any) -> bool:
        return governs_bigquery_table(_contract(**options)["exposes"][0], 0)

    assert judged(governed="rows") and judged(governed="columns")
    assert not judged(governed=None)
    assert not judged(governed="rows", platform="snowflake")


# ── The apply after a rebuild, on the in-process BigQuery stand-in ──────


def _rebuilt_under_the_contract(
    fake: Any, contract: Dict[str, Any], key: Tuple[str, str, str]
) -> List[str]:
    """Leave the table as an enforced-contract CTAS leaves it: no row access policy, and each
    column REQUIRED exactly where the generated contract puts ``not_null``. Returns the modes."""
    fake.row_policies[key].clear()
    contracted = _contract_columns(contract)
    for field in fake.tables[key]["schema"]["fields"]:
        field["mode"] = contracted[field["name"]][1]
    return [field["mode"] for field in fake.tables[key]["schema"]["fields"]]


@pytest.mark.integration
@pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH")
def test_after_a_contracted_rebuild_the_apply_only_creates_the_policies(
    tmp_path, fake, tofu_env
) -> None:
    contract = _row_filtered()
    contract["builds"] = _contract()["builds"]
    _live(contract, tmp_path, fake, tofu_env)
    key = (PROJECT, "sales", "orders")

    assert "REQUIRED" in _rebuilt_under_the_contract(fake, contract, key)
    plan = _plan(tmp_path, tofu_env)
    created = [_actions(plan, address) for address in _addresses(plan, ROW_POLICIES)]
    assert (_actions(plan, TABLE), created) == (["no-op"], [["create"]] * 2)

    _apply(tmp_path, tofu_env)
    assert sorted(fake.row_policies[key]) == ["analysts_consented", "fluid_all_rows"]
