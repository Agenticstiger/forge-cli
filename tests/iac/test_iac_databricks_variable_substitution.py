# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No Databricks statement forge writes holds ``${`` inside a string literal.

Spark replaces ``${var}``, ``${env:X}``, ``${system:x}`` and ``${spark:x}`` anywhere in a
statement, string literals included, before it parses it (``spark.sql.variable.substitute``,
on by default). ``databricks_access.string_literal`` writes a value holding ``${`` across two
adjacent literals, which Spark joins in an expression; a place that takes exactly one literal
(``TBLPROPERTIES``) refuses it instead.
"""

from __future__ import annotations

from typing import Any, Dict, List

import jinja2
import pytest

from fluid_build.build_runners._databricks_load import LoadTarget, insert_overwrite_statement
from fluid_build.iac.providers import databricks_dbt_tests as dbt_tests
from fluid_build.iac.providers import databricks_keys
from fluid_build.iac.providers.databricks_access import _member_sql, string_literal
from fluid_build.iac.providers.databricks_metrics import MetricView
from fluid_build.util.dq_checks import DqCheck

pytestmark = pytest.mark.unit

REFERENCE = "${env:HOME}"


def test_a_string_literal_splits_a_variable_reference() -> None:
    assert string_literal(REFERENCE) == "'$' '{env:HOME}'"
    assert string_literal("o'brien\\x") == "'o\\'brien\\\\x'"


def test_a_principal_test_holds_no_variable_reference() -> None:
    sql = _member_sql("group:${spark.app.name}")
    assert "${" not in sql
    assert sql.startswith("is_account_group_member('group:$' '{spark.app.name}')")


def test_the_product_tag_lookup_holds_no_variable_reference() -> None:
    statements: List[str] = []

    class Runner:
        def execute(self, statement: str) -> Dict[str, Any]:
            statements.append(statement)
            return {}

    databricks_keys.lookup(Runner(), client=None, products=["orders", "p" + REFERENCE])
    assert len(statements) == 1 and "${" not in statements[0]
    assert "'p$' '{env:HOME}'" in statements[0]


def _check(**fields: Any) -> DqCheck:
    return DqCheck(
        name="accepted",
        rule_id="accepted",
        rule_type="validity",
        expose_id="orders",
        severity="error",
        column="status",
        **fields,
    )


def _rendered(jinja: str) -> str:
    return jinja2.Environment().from_string(jinja).render()


def test_a_dbt_accepted_values_test_holds_no_variable_reference() -> None:
    literals = dbt_tests._literals(_check(kind="accepted_values", values=("ok", REFERENCE)))
    assert literals == ["'ok'", "'$' '{env:HOME}'"]


def test_a_dbt_regex_test_holds_no_variable_reference() -> None:
    predicate = dbt_tests._predicate(_check(kind="regex", pattern="^" + REFERENCE), "`status`")
    sql = _rendered(predicate)
    assert "${" not in sql
    assert sql == "cast(`status` as string) rlike '^$' '{env:HOME}'"


def _metric_view(product_id: str) -> MetricView:
    return MetricView(
        full_name="main.sales.orders_metrics",
        source="main.sales.orders",
        expose_id="orders",
        product_id=product_id,
        definition="version: 1.1\n",
        readers=(),
        restricted=False,
        where="",
    )


def test_metric_view_properties_refuse_a_variable_reference() -> None:
    # TBLPROPERTIES takes one literal per value, so the joined form would not parse there.
    assert "'fluid.product_id' = 'sales'" in _metric_view("sales").create
    with pytest.raises(ValueError, match=r"\$ \{"):
        _ = _metric_view("sales" + REFERENCE).create


def test_the_load_statement_holds_no_variable_reference() -> None:
    target = LoadTarget(catalog="main", schema="sales", table="orders", columns=("id",))
    sql = insert_overwrite_statement(target, "/Volumes/main/sales/stage/" + REFERENCE + "/f")
    assert "${" not in sql
    assert "read_files('/Volumes/main/sales/stage/$' '{env:HOME}/f', format => 'parquet')" in sql


def test_a_lakeflow_single_literal_refuses_a_variable_reference_on_its_own() -> None:
    # COMMENT and TBLPROPERTIES take one literal: even without the Lakeflow check before
    # it, a ``${`` there is refused rather than split into text that does not parse.
    from fluid_build.iac.providers import databricks_lakeflow as lakeflow

    refusals: list = []
    assert lakeflow._literal("a${b", "table comment", "x", refusals, single_token=True) == "''"
    assert len(refusals) == 1
    with pytest.raises(ValueError, match=r"\$ \{"):
        string_literal("a${b}", single_token=True)
