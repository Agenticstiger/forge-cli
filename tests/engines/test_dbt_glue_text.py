# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract text dbt-glue cannot send is refused, with the field and the rule.

dbt-glue hands each statement to its Glue interactive session as Python source,
``SqlWrapper2.execute('''<sql>''', ...)``: a non-raw triple-quoted string. A backslash
there is a Python escape, and a run of quotes can end the string before the statement
does. A value holding a quote, a backslash, ``${`` or a
control character is refused for dbt-glue: at generation for a ``dbt-glue`` engine, by the
dbt compile for a project whose profile targets glue, and in the runner's glue profile.
"""

from __future__ import annotations

import ast
import itertools
from types import SimpleNamespace
from typing import Any, Dict, List

import jinja2
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.engines.dbt._types import engine_issues
from fluid_build.providers._sql_safety import quote_string_literal

pytestmark = pytest.mark.unit

ESCAPE = "x''' + '''y"


class _CompileError(Exception):
    pass


def _raise(message: str) -> None:
    raise _CompileError(message)


def _render(value: Any, adapter: str) -> str:
    return (
        jinja2.Environment()
        .from_string(str(value))
        .render(
            target=SimpleNamespace(type=adapter),
            exceptions=SimpleNamespace(raise_compiler_error=_raise),
        )
    )


def _glue_python(sql: str) -> str:
    """What dbt-glue's session receives: the SQL inside a non-raw ``'''`` string, read back
    by Python. Raises when the SQL ends the string or is not a string at all."""
    source = "'''" + sql + "'''"
    tree = ast.parse(source, mode="eval")
    if not isinstance(tree.body, ast.Constant) or not isinstance(tree.body.value, str):
        raise ValueError("the statement is not one Python string")
    return tree.body.value


def _accepted_values_sql(values: List[Any], adapter: str) -> str:
    test = tm.accepted_values_test(values, field="status")["accepted_values"]
    if test.get("quote", True):  # dbt's macro writes ``'{{ value }}'``
        listed = ", ".join(f"'{v}'" for v in test["values"])
    else:
        listed = ", ".join(_render(v, adapter) for v in test["values"])
    return f"select status from orders where status not in ({listed})"


def test_a_quote_run_cannot_end_dbt_glue_s_python_string() -> None:
    # Before: the generic literal doubled each quote, and the run of quotes ended the
    # ``'''`` string before the statement did.
    sql = "select 1 where x in (" + quote_string_literal(ESCAPE) + ")"
    try:
        assert _glue_python(sql) != sql  # not the statement that was written
    except (SyntaxError, ValueError):
        pass
    with pytest.raises(_CompileError) as refused:
        _accepted_values_sql(["A", ESCAPE], "glue")
    message = str(refused.value)
    assert "status" in message and "dbt-glue" in message
    assert ESCAPE not in message and "x'''" not in message


@pytest.mark.parametrize("value", ["O'Neil", "a\\", "x${env:HOME}", "tab\there", "\n"])
def test_dbt_glue_refuses_each_unsafe_value(value: str) -> None:
    with pytest.raises(_CompileError):
        _accepted_values_sql(["A", value], "glue")


@pytest.mark.parametrize("adapter", ["duckdb", "databricks", "postgres", "snowflake"])
def test_other_adapters_still_get_their_literal(adapter: str) -> None:
    assert "not in ('A'," in _accepted_values_sql(["A", "O'Neil", "a\\"], adapter)


_ALPHABET = ["'", "\\", "$", "{", "a", '"', "\n", "N"]


def _glue_round_trip(value: str) -> None:
    """Either dbt-glue's compile refuses ``value``, or the statement reaches Spark as written,
    with ``value`` one plain literal that holds no quote and no backslash."""
    try:
        sql = _accepted_values_sql(["A", value], "glue")
    except _CompileError:
        assert any(c in value for c in "'\\\n") or "${" in value
        return
    assert _glue_python(sql) == sql
    assert f"'{value}'" in sql and "'" not in value and "\\" not in value


def test_every_short_value_is_refused_or_sent_as_written() -> None:
    for size in range(0, 5):
        for chars in itertools.product(_ALPHABET, repeat=size):
            _glue_round_trip("".join(chars))


@settings(max_examples=400, deadline=None)
@given(
    value=st.lists(st.sampled_from(_ALPHABET + ["'''", "\\'", "${x}"]), max_size=12).map("".join)
)
def test_any_value_is_refused_or_sent_as_written(value: str) -> None:
    _glue_round_trip(value)


# ----------------------------------------------------------------- generation for dbt-glue


def _contract(column: Dict[str, Any], rules: List[Dict[str, Any]] = ()) -> Dict[str, Any]:
    return {
        "exposes": [
            {
                "exposeId": "orders",
                "contract": {"schema": [column], "dq": {"rules": list(rules)}},
            }
        ]
    }


def _glue_errors(contract: Dict[str, Any], build: Dict[str, Any] = None) -> List[str]:
    build = {"engine": "dbt-glue", **(build or {})}
    return [message for is_error, message in engine_issues(build, contract) if is_error]


def test_a_clean_contract_generates_for_dbt_glue() -> None:
    column = {"name": "status", "enum": ["open", "closed"]}
    assert _glue_errors(_contract(column)) == []


@pytest.mark.parametrize(
    ("column", "rules", "build", "field"),
    [
        ({"name": "sta'tus"}, [], {}, "exposes[0].contract.schema[0].name"),
        ({"name": "status", "enum": ["open", ESCAPE]}, [], {}, "schema[0] accepted values"),
        (
            {"name": "status", "foreign_key": {"to": "cust'''", "field": "id"}},
            [],
            {},
            "schema[0] relationship",
        ),
        (
            {"name": "status"},
            [{"type": "valid_values", "selector": "status", "validValues": ["a\\b"]}],
            {},
            "dq.rules[0] valid values",
        ),
        (
            {"name": "status"},
            [{"type": "completeness", "selector": "sta${x}tus"}],
            {},
            "dq.rules[0].selector",
        ),
        (
            {"name": "status"},
            [],
            {"properties": {"stages": [{"name": "stage'\n", "dependsOn": []}]}},
            "stages[0].name",
        ),
        (
            {"name": "status"},
            [],
            {"properties": {"stages": [{"name": "clean", "dependsOn": ["raw'"]}]}},
            "stages[0].dependsOn[0]",
        ),
    ],
)
def test_dbt_glue_generation_refuses_each_site(
    column: Dict[str, Any], rules: List[Dict[str, Any]], build: Dict[str, Any], field: str
) -> None:
    errors = _glue_errors(_contract(column, rules), build)
    assert len(errors) == 1 and field in errors[0], errors
    assert "dbt-glue" in errors[0] and "quote, a backslash" in errors[0]
    assert ESCAPE not in errors[0] and "cust" not in errors[0]


def test_another_adapter_does_not_get_the_glue_refusal() -> None:
    contract = _contract({"name": "sta'tus", "enum": [ESCAPE]})
    issues = engine_issues({"engine": "dbt-duckdb"}, contract)
    assert not any("dbt-glue" in message for _, message in issues)


# --------------------------------------------------------------------- the runner's profile


@pytest.mark.parametrize(
    "resources",
    [{"schema": "sales'''"}, {"glue_database": "a\\b"}, {"location": "s3://b/${x}/"}],
)
def test_the_runner_s_glue_profile_refuses_unsafe_text(resources: Dict[str, Any]) -> None:
    from fluid_build.build_runners.dbt import profiles

    build = {"execution": {"runtime": {"platform": "glue", "resources": resources}}}
    with pytest.raises(profiles.DbtProfileError, match="dbt-glue") as refused:
        profiles._build_generated_dbt_profile(build, {})
    assert "'''" not in str(refused.value) and "${x}" not in str(refused.value)


def test_the_runner_s_glue_profile_keeps_plain_text() -> None:
    from fluid_build.build_runners.dbt import profiles

    resources = {"schema": "sales", "location": "s3://bucket/warehouse/"}
    build = {"execution": {"runtime": {"platform": "glue", "resources": resources}}}
    (profile,) = profiles._build_generated_dbt_profile(build, {}).values()
    output = profile["outputs"][profile["target"]]
    assert output["schema"] == "sales" and output["location"] == "s3://bucket/warehouse/"
