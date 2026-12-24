# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A completeness rule that allows some empty rows gives a dbt test that allows them too."""

from __future__ import annotations

from typing import Any, Dict

import pytest
import yaml

from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.engines.dbt.packages_yml import required_packages
from fluid_build.engines.dbt.schema_yml import _build_column_tests
from fluid_build.exporters.dbt_tests import render_dbt_tests

pytestmark = pytest.mark.unit

SHARE = "dbt_utils.not_null_proportion"


def _test(**rule: Any) -> Any:
    return tm.forward_column_rule({"type": "completeness", **rule}, "email")


@pytest.mark.parametrize(
    "rule, body",
    [
        ({"threshold": 0.95}, {"at_least": 0.95}),
        ({"threshold": 0.95, "operator": ">="}, {"at_least": 0.95}),
        ({"threshold": 0, "operator": ">="}, {"at_least": 0}),
        ({"threshold": 0.2, "operator": "<="}, {"at_least": 0, "at_most": 0.2}),
        ({"threshold": 1, "operator": "<="}, {"at_least": 0, "at_most": 1}),
        ({"threshold": 0.5, "operator": "=="}, {"at_least": 0.5, "at_most": 0.5}),
    ],
)
def test_a_share_is_tested_as_a_share(rule: Dict[str, Any], body: Dict[str, Any]) -> None:
    assert _test(**rule) == {SHARE: body}


@pytest.mark.parametrize(
    "rule",
    [
        {},
        {"threshold": None, "operator": ">="},
        {"threshold": 1},
        {"threshold": 1.0, "operator": ">="},
        {"threshold": 1, "operator": "=="},
    ],
)
def test_every_row_is_still_not_null(rule: Dict[str, Any]) -> None:
    assert _test(**rule) == "not_null"


@pytest.mark.parametrize("operator", [">", "<", "!=", "~"])
def test_a_comparison_the_test_cannot_make_is_refused_by_name(operator: str) -> None:
    assert _test(threshold=0.95, operator=operator) == "fluid_completeness_operator_email"


@pytest.mark.parametrize("threshold", [95, -0.1, "0.95", True, float("nan"), float("inf")])
def test_a_threshold_that_is_no_share_is_refused_by_name(threshold: Any) -> None:
    assert _test(threshold=threshold) == "fluid_completeness_threshold_email"


def test_a_nested_columns_name_is_no_package_to_dbt() -> None:
    rule = {"type": "completeness", "threshold": 0.5, "operator": ">"}

    test = tm.forward_column_rule(rule, "address.city")

    assert test == "fluid_completeness_operator_address_city"


@pytest.mark.parametrize("threshold", [None, 1, 0.95])
def test_every_form_reads_back_as_completeness(threshold: Any) -> None:
    assert tm.test_to_rule_type(_test(threshold=threshold)) == "completeness"


def _rule(**fields: Any) -> Dict[str, Any]:
    return {"id": "email_mostly_there", "type": "completeness", "selector": "email", **fields}


def test_both_writers_emit_the_share_and_the_package_it_needs() -> None:
    column = {"name": "email", "type": "STRING"}
    rule = _rule(severity="warn", threshold=0.95, operator=">=")
    contract = {
        "fluidVersion": "0.7.1",
        "exposes": [
            {"exposeId": "members", "contract": {"schema": [column], "dq": {"rules": [rule]}}}
        ],
    }
    expected = [{SHARE: {"at_least": 0.95, "config": {"severity": "warn"}}}]

    text = render_dbt_tests(contract)
    (engine_column,), _ = _build_column_tests([column], [rule])

    assert yaml.safe_load(text)["models"][0]["columns"][0]["tests"] == expected
    assert engine_column["tests"] == expected
    assert required_packages({"schema.yml": text}) == ["dbt_utils"]


def test_a_required_column_stays_not_null_beside_a_softer_share() -> None:
    column = {"name": "email", "type": "STRING", "required": True}

    (written,), _ = _build_column_tests([column], [_rule(severity="error", threshold=0.95)])

    assert written["tests"] == [{SHARE: {"at_least": 0.95}}, "not_null"]


# -- the same answer as fluid test ---------------------------------------------------------

#: What dbt compiles the two tests to on DuckDB for the column ``email`` of ``members``. The
#: second is dbt_utils 1.4.0's default__test_not_null_proportion (Apache-2.0) with no grouping.
_NOT_NULL_SQL = "select * from members where email is null"
_SHARE_SQL = """
with validation as (
  select sum(case when email is null then 0 else 1 end) / cast(count(*) as numeric(28, 6))
    as not_null_proportion
  from members
)
select * from validation
where not_null_proportion < {at_least} or not_null_proportion > {at_most}
"""


def _answers(rule: Dict[str, Any], filled: int, rows: int) -> tuple:
    """``(fluid test passes, the dbt test passes)`` on ``rows`` rows, ``filled`` of them set."""
    duckdb = pytest.importorskip("duckdb")
    from fluid_build.providers.quality_engine import execute_quality_checks

    test = tm.forward_column_rule(rule, "email")
    sql = _NOT_NULL_SQL
    if test != "not_null":
        sql = _SHARE_SQL.format(**{"at_most": 1, **test[SHARE]})
    with duckdb.connect() as connection:
        connection.execute(
            f"create table members as select case when i < {filled} then 'x' end as email "
            f"from range({rows}) as t(i)"
        )

        def run(statement: str) -> Any:
            return connection.execute(statement).fetchall()

        (result,) = execute_quality_checks([rule], "members", run)
        return result.passed, run(sql) == []


RULES = [
    {},
    {"threshold": 1.0},
    {"threshold": 0.95},
    {"threshold": 0.9, "operator": ">="},
    {"threshold": 0, "operator": ">="},
    {"threshold": 0.5, "operator": "<="},
    {"threshold": 0.9, "operator": "=="},
]


@pytest.mark.parametrize("filled, rows", [(20, 20), (19, 20), (18, 20), (2, 3), (1, 2), (0, 5)])
@pytest.mark.parametrize("bound", RULES, ids=str)
def test_fluid_test_and_the_dbt_test_give_one_answer(
    bound: Dict[str, Any], filled: int, rows: int
) -> None:
    by_fluid, by_dbt = _answers(_rule(severity="error", **bound), filled, rows)

    assert by_dbt is by_fluid


def test_an_empty_table_passes_in_dbt_and_has_no_filled_rows_for_fluid_test() -> None:
    # The one known difference, in the changelog: dbt's tests find no row that is wrong, and
    # fluid test reads the share of no rows as 0. A row-count rule catches it in both.
    for bound in ({}, {"threshold": 0.95}):
        assert _answers(_rule(severity="error", **bound), 0, 0) == (False, True)
