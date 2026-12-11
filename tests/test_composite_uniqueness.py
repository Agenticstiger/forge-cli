# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A uniqueness rule over several columns is one composite key.

``selector: "branch_id,loaned_at"`` means the COMBINATION of the columns is the key. A row
with a NULL in any key column leaves both counts (the Soda and datacontract-cli rule; the
single-column rule already ignores NULLs). Every surface that reads a rule reads it the same
way: the native engine (``fluid test``), ``util/dq_checks`` and the Databricks dbt and
Lakeflow lowerings, the SodaCL and ODCS exports, the dbt test mapping, and ``fluid validate``,
which warns about a rule no engine can run.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import duckdb
import pytest
import yaml

from fluid_build.providers import quality_engine as qe
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

KEY = "branch_id,loaned_at"
SCHEMA = [
    {"name": "branch_id", "type": "string"},
    {"name": "loaned_at", "type": "string"},
    {"name": "copies", "type": "integer"},
]


def _rule(selector: str = KEY, **extra: Any) -> Dict[str, Any]:
    return {"id": "key_unique", "type": "uniqueness", "selector": selector, **extra}


def _run(rows: str, rules: List[Dict[str, Any]], columns: Any = SCHEMA):
    """``rows`` is the body of a VALUES list of (branch_id, loaned_at)."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE loans AS SELECT * FROM (VALUES {rows}) AS t(branch_id, loaned_at)")
    return qe.execute_quality_checks(
        rules, '"loans"', lambda sql: con.execute(sql).fetchall(), "ansi", columns
    )


ISSUE_ROWS = "('S1','d1'),('S1','d1'),('S2','d2')"


# ── (a) the issue's rows, through a real DuckDB ────────────────────────────


def test_the_combination_is_the_key_and_a_repeat_fails() -> None:
    (result,) = _run(ISSUE_ROWS, [_rule(threshold=1.0)])
    assert result.passed is False
    assert result.actual == "0.6667" and result.expected == ">= 1.0"
    assert "uniqueness for 'branch_id, loaned_at' (the combination) is 66.67%" in result.message


def test_without_the_repeat_the_combination_passes() -> None:
    (result,) = _run("('S1','d1'),('S2','d2')", [_rule(threshold=1.0)])
    assert result.passed is True and result.actual == "1.0000"


def test_a_column_alone_is_judged_as_before() -> None:
    (result,) = _run(ISSUE_ROWS, [_rule("branch_id", threshold=1.0)])
    assert result.passed is False and result.actual == "0.6667"
    assert "uniqueness for 'branch_id' is 66.67%" in result.message
    (other,) = _run(ISSUE_ROWS, [_rule("loaned_at")])
    assert other.actual == "0.6667" and other.expected == "1.0"


def test_a_partial_threshold_is_compared_with_the_combination_share() -> None:
    (result,) = _run(ISSUE_ROWS, [_rule(threshold=0.6, operator=">=")])
    assert result.passed is True and result.actual == "0.6667"


# ── (b) NULL in any key column leaves both counts ─────────────────────────


def test_rows_with_a_null_key_column_are_not_counted() -> None:
    rows = "(1,NULL),(1,NULL),(2,3)"
    (result,) = _run(rows, [_rule()])
    assert result.passed is True and result.actual == "1.0000"
    # a NULL in the other column too
    (second,) = _run("(NULL,1),(NULL,1),(2,3)", [_rule()])
    assert second.passed is True


def test_an_all_null_key_is_not_measured_and_reads_as_the_single_column_rule() -> None:
    # No row has a value for every key column, so no key can repeat: the rule
    # passes unmeasured instead of reporting 0.00 % (#1277). The composite and
    # the single-column rule read the same way, as they do for every other row.
    (key,) = _run("(NULL,NULL),(NULL,NULL)", [_rule()])
    (single,) = _run("(NULL,NULL),(NULL,NULL)", [_rule("branch_id")])
    assert (key.passed, key.actual) == (single.passed, single.actual) == (True, "not measured")


def test_a_key_member_null_on_every_row_is_not_a_failure() -> None:
    # The issue's shape: one column of the key is empty on every row, and no
    # two rows share the rest of the key.
    (result,) = _run("(1,NULL),(2,NULL),(3,NULL)", [_rule(threshold=1.0, operator=">=")])
    assert result.passed is True
    assert result.actual == "not measured"
    assert (
        "uniqueness for 'branch_id, loaned_at' (the combination) was not measured" in result.message
    )
    assert "no row has a value for every column of the key" in result.message


def test_a_real_repeat_still_fails_around_null_rows() -> None:
    rows = "(1,2),(1,2),(3,NULL)"
    (result,) = _run(rows, [_rule(threshold=1.0, operator=">=")])
    assert result.passed is False and result.actual == "0.5000"


def test_an_empty_table_is_not_measured_either() -> None:
    # No row at all: no key can repeat, the same as a key that no row completes.
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE loans AS SELECT * FROM (VALUES (1, 2)) AS t(branch_id, loaned_at) WHERE false"
    )
    (result,) = qe.execute_quality_checks(
        [_rule()], '"loans"', lambda sql: con.execute(sql).fetchall(), "ansi", SCHEMA
    )
    assert (result.passed, result.actual) == (True, "not measured")


@pytest.mark.parametrize("no_result", [None, []])
def test_a_query_that_returns_no_row_is_not_read_as_not_measured(no_result: Any) -> None:
    # A connection can hand back no result at all (Snowflake's returns None when
    # reading the result fails). That is not the query's one row with a NULL
    # ratio, so it fails as it did before instead of passing unmeasured.
    result = qe._check_uniqueness(
        "key_unique",
        KEY,
        "error",
        None,
        None,
        None,
        '"loans"',
        lambda sql: no_result,
        "ansi",
        key=("branch_id", "loaned_at"),
    )
    assert (result.passed, result.actual) == (False, "0.0000")


def test_the_share_leaves_null_rows_out_of_both_counts() -> None:
    rows = "(1,2),(1,2),(3,4),(5,NULL),(5,NULL)"
    (result,) = _run(rows, [_rule()])
    assert result.actual == "0.6667"  # 2 combinations over the 3 rows that have a full key


# ── (c) separators, quotes and the word NULL are plain values ─────────────


def test_values_holding_a_comma_do_not_collide() -> None:
    (result,) = _run("('a,b','c'),('a','b,c')", [_rule()])
    assert result.passed is True


def test_quotes_and_the_text_null_are_ordinary_values() -> None:
    rows = "('it''s','\"x\"'),('NULL','NULL'),('NULL','NULL')"
    (result,) = _run(rows, [_rule()])
    assert result.actual == "0.6667"  # the text NULL repeats; the quoted pair does not


# ── (d) a key that cannot be one is refused with the fix, never run ───────


@pytest.mark.parametrize(
    "selector,needle",
    [
        ("branch_id,branch_id", "twice"),
        ("branch_id,BRANCH_ID", "twice"),
        ("branch_id,,loaned_at", "empty column name"),
        ("branch_id,loaned_at,", "empty column name"),
        ("branch_id,shelf", "'shelf'"),
    ],
)
def test_a_bad_key_is_refused_and_nothing_runs(selector: str, needle: str) -> None:
    ran: List[str] = []
    (result,) = qe.execute_quality_checks(
        [_rule(selector)], '"loans"', lambda sql: ran.append(sql) or [(1.0,)], "ansi", SCHEMA
    )
    assert ran == []
    assert result.passed is False and result.actual == "not executed"
    assert needle in result.message and "key_unique" in result.message
    assert (
        "Name columns" in result.message
        or "List each" in result.message
        or "Write" in result.message
    )


def test_uniqueness_key_parser() -> None:
    assert qe.uniqueness_key(" a , b ") == ("a", "b")
    assert qe.uniqueness_key("a") == ("a",) and qe.uniqueness_key("") == ()
    assert qe.uniqueness_key("a,b", None) == ("a", "b")  # no schema: nothing to compare with
    assert qe.uniqueness_key("a,b", []) == ("a", "b")
    with pytest.raises(ValueError, match="twice"):
        qe.uniqueness_key("a,A")
    with pytest.raises(ValueError, match="does not declare"):
        qe.uniqueness_key("a,b", [{"name": "a"}])


@pytest.mark.parametrize("dialect,double", [("ansi", "DOUBLE PRECISION"), ("databricks", "DOUBLE")])
def test_the_key_sql_per_dialect(dialect: str, double: str) -> None:
    sql = qe._uniqueness_sql("t", ("a", "b"), dialect)
    q = "`" if dialect == "databricks" else '"'
    assert sql == (
        f"SELECT CAST(COUNT(*) AS {double}) / NULLIF(SUM(n), 0) AS uniqueness_ratio FROM "
        f"(SELECT COUNT(*) AS n FROM t WHERE {q}a{q} IS NOT NULL AND {q}b{q} IS NOT NULL "
        f"GROUP BY {q}a{q}, {q}b{q}) AS k"
    )
    with pytest.raises(ValueError):
        qe._uniqueness_sql("t", ("a", "b; drop table t"), dialect)


# ── (f) single-column output is what it was ───────────────────────────────


def test_the_single_column_sql_is_unchanged() -> None:
    assert qe._uniqueness_sql("t", "a") == (
        'SELECT CAST(COUNT(DISTINCT "a") AS DOUBLE PRECISION) / NULLIF(COUNT("a"), 0) '
        "AS uniqueness_ratio FROM t"
    )
    assert qe._uniqueness_sql("t", ("a",)) == qe._uniqueness_sql("t", "a")


# ── (e) one composite rule through every surface ──────────────────────────

_RULE = _rule(severity="error")


def _expose(rule: Dict[str, Any] = _RULE) -> Dict[str, Any]:
    return {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "databricks",
            "format": "delta_table",
            "location": {"database": "main", "schema": "library", "table": "loans"},
        },
        "contract": {"schema": SCHEMA, "dq": {"rules": [rule]}},
    }


def _check(rule: Dict[str, Any] = _RULE):
    from fluid_build.util.dq_checks import read_rules

    read = read_rules({"id": "library.loans"}, [_expose(rule)])
    return read, (read.checks[0] if read.checks else None)


def _native() -> str:
    return qe._uniqueness_sql("t", qe.uniqueness_key(KEY, SCHEMA), "ansi")


def _dq_read() -> str:
    read, check = _check()
    assert not read.refusals
    return f"{check.kind} {check.column} {check.key}"


def _dbt_job() -> str:
    from fluid_build.iac.providers.databricks_dbt_tests import render

    _, check = _check()
    return render(check, "loans")


def _lakeflow() -> str:
    from fluid_build.iac.providers import databricks_lakeflow as lf

    _, check = _check()
    rule = lf._Rule("key_unique", "error", (check,), "")
    table = SimpleNamespace(name="loans")
    refusals: List[Any] = []
    return lf._check_view(table, rule, check, None, "w", refusals)


def _soda() -> str:
    from fluid_build.exporters.sodacl import _convert_dq_rule

    checks, reason = _convert_dq_rule(_RULE, "uniqueness", SCHEMA)
    return str(checks or reason)


def _odcs() -> str:
    from fluid_build.providers.odcs.mappers import quality as q

    check, _ = q._dq_rule_to_quality(_RULE)
    props = {c["name"]: {} for c in SCHEMA}
    columns, _ = q._dq_rule_columns(_RULE, props)
    return str(q._composite_uniqueness(check, _RULE, columns))


def _dbt_mapping() -> str:
    from fluid_build.engines.dbt import _test_mapping as tm

    by_column, model_tests = tm.partition_rules([_RULE], schema_cols=SCHEMA)
    assert by_column == {}
    return str(model_tests)


@pytest.mark.parametrize(
    "surface,needles",
    [
        (
            _native,
            [
                '"branch_id" IS NOT NULL',
                '"loaned_at" IS NOT NULL',
                'GROUP BY "branch_id", "loaned_at"',
            ],
        ),
        (_dq_read, ["unique None ('branch_id', 'loaned_at')"]),
        (_dbt_job, ["`branch_id` is not null", "`loaned_at` is not null", "having count(*) > 1"]),
        (
            _lakeflow,
            ["`branch_id` IS NOT NULL", "`loaned_at` IS NOT NULL", "EXPECT (_fluid_rows = 1)"],
        ),
        (_soda, ["duplicate_count(branch_id, loaned_at) = 0"]),
        (_odcs, ["duplicateValues", "'properties': ['branch_id', 'loaned_at']", "NULL key column"]),
        (_dbt_mapping, ["fluid_unique_combination", "'key_columns': ['branch_id', 'loaned_at']"]),
    ],
    ids=lambda v: getattr(v, "__name__", None),
)
def test_every_surface_states_the_key(surface: Any, needles: List[str]) -> None:
    text = surface()
    for needle in needles:
        assert needle in text, text


@pytest.mark.parametrize(
    "selector", ["branch_id,branch_id", "branch_id,shelf", "branch_id,", ",branch_id"]
)
def test_every_surface_refuses_a_bad_key_by_name(selector: str) -> None:
    from fluid_build.engines.dbt import _test_mapping as tm
    from fluid_build.exporters.sodacl import _convert_dq_rule
    from fluid_build.providers.odcs.mappers import quality as q

    rule = _rule(selector, severity="error")
    read, check = _check(rule)
    assert check is None and read.refusals[0].rule_id == "key_unique"
    assert "key" in read.refusals[0].message and read.refusals[0].fix
    checks, reason = _convert_dq_rule(rule, "uniqueness", SCHEMA)
    assert checks == [] and "key" in reason
    columns, why = q._dq_rule_columns(rule, {c["name"]: {} for c in SCHEMA})
    assert columns == [] and ("key" in why or "does not declare" in why)
    if selector.startswith(",") or selector.endswith(","):
        assert "empty column name" in why
    _, model_tests = tm.partition_rules([rule], schema_cols=SCHEMA)
    assert model_tests == ["fluid_uniqueness_key_key_unique"]
    assert qe.rule_not_executed(rule, SCHEMA) is not None


def test_the_no_project_error_names_the_macro_a_key_needs(tmp_path: Any) -> None:
    from fluid_build.cli._common import CLIError
    from fluid_build.cli.generate_dbt_tests import _macro_path
    from fluid_build.engines.dbt._test_mapping import UNIQUE_COMBINATION_MACRO_FILE

    with pytest.raises(CLIError) as refused:
        _macro_path(tmp_path / "models" / "schema.yml", None, UNIQUE_COMBINATION_MACRO_FILE)

    detail = refused.value.context["detail"]
    assert "fluid_unique_combination" in detail and "--macros-dir" in detail
    assert "invariants" not in detail


def test_a_threshold_below_one_is_a_share_on_the_job_and_refused_by_soda_and_odcs() -> None:
    from fluid_build.exporters.sodacl import _convert_dq_rule
    from fluid_build.iac.providers.databricks_dbt_tests import render
    from fluid_build.providers.odcs.mappers import quality as q

    rule = _rule(threshold=0.9, operator=">=", severity="error")
    _, check = _check(rule)
    text = render(check, "loans")
    assert "try_divide(count(*), sum(n))" in text and "required_share" in text
    assert "`branch_id` is not null and `loaned_at` is not null" in text
    assert _convert_dq_rule(rule, "uniqueness", SCHEMA)[0] == []
    assert q._dq_rule_to_quality(rule)[0] is None


def test_a_job_test_for_a_key_has_the_row_form_text() -> None:
    text = _dbt_job()
    assert "select `branch_id`, `loaned_at`, count(*) as n\nfrom {{ ref(" in text
    assert "group by `branch_id`, `loaned_at`\nhaving count(*) > 1" in text


def test_the_lakeflow_view_is_the_keys_groups() -> None:
    assert _lakeflow().endswith(
        "AS SELECT `branch_id`, `loaned_at`, count(*) AS _fluid_rows FROM `loans`\n"
        " WHERE `branch_id` IS NOT NULL AND `loaned_at` IS NOT NULL "
        "GROUP BY `branch_id`, `loaned_at`;\n"
    )


def test_odcs_places_the_key_once_on_the_object() -> None:
    from fluid_build.providers.odcs.mappers import quality as q

    obj: Dict[str, Any] = {
        "name": "loans",
        "properties": [{"name": c["name"]} for c in SCHEMA],
    }
    contract = {"dq": {"rules": [_RULE]}}
    ctx = SimpleNamespace(logger=SimpleNamespace(warning=lambda *a, **k: None))
    q._attach_declared_quality(ctx, obj, contract, "loans")
    (entry,) = obj["quality"]
    assert entry["metric"] == "duplicateValues" and entry["mustBe"] == 0
    assert entry["arguments"] == {"properties": ["branch_id", "loaned_at"]}
    assert entry["id"] == "key_unique" and "NULL key column" in entry["description"]
    q._attach_declared_quality(ctx, obj, contract, "loans")  # a re-export adds nothing
    assert len(obj["quality"]) == 1


def test_dbt_exporter_ships_the_macro_flag_and_the_test() -> None:
    from fluid_build.engines.dbt._test_mapping import UNIQUE_COMBINATION_MACRO
    from fluid_build.exporters.dbt_tests import render_project_tests

    contract = {
        "fluidVersion": "0.7.6",
        "id": "library.loans",
        "exposes": [_expose()],
    }
    rendered = render_project_tests(contract)
    assert rendered.uses_unique_combination is True
    doc = yaml.safe_load(rendered.yaml)
    tests = doc["models"][0]["tests"]
    assert tests == [{"fluid_unique_combination": {"key_columns": ["branch_id", "loaned_at"]}}]
    assert UNIQUE_COMBINATION_MACRO.startswith("-- managed-by: fluid")
    assert "{% test fluid_unique_combination(model, key_columns) %}" in UNIQUE_COMBINATION_MACRO


def test_the_dbt_macro_writes_the_key_columns_as_they_are_named() -> None:
    """Quoted, ``site_id`` would not find the ``SITE_ID`` that Snowflake folds an unquoted name to."""
    jinja2 = pytest.importorskip("jinja2")
    from fluid_build.engines.dbt._test_mapping import UNIQUE_COMBINATION_MACRO

    head = "{% test fluid_unique_combination(model, key_columns) %}"
    body = UNIQUE_COMBINATION_MACRO.split(head)[1].split("{% endtest %}")[0]

    sql = jinja2.Environment().from_string(body).render(model="loans", key_columns=["a", "b"])

    assert '"' not in sql and "`" not in sql
    assert " ".join(sql.split()) == (
        "select a, b, count(*) as n from loans where a is not null and b is not null "
        "group by a, b having count(*) > 1"
    )


def test_a_single_column_uniqueness_rule_maps_as_before() -> None:
    from fluid_build.engines.dbt import _test_mapping as tm
    from fluid_build.exporters.dbt_tests import render_project_tests
    from fluid_build.exporters.sodacl import _convert_dq_rule

    by_column, model_tests = tm.partition_rules([_rule("branch_id")], schema_cols=SCHEMA)
    assert by_column == {"branch_id": ["unique"]} and model_tests == []
    assert _convert_dq_rule(_rule("branch_id"), "uniqueness", SCHEMA) == (
        ["duplicate_count(branch_id) = 0"],
        "",
    )
    contract = {"fluidVersion": "0.7.6", "id": "p", "exposes": [_expose(_rule("branch_id"))]}
    assert render_project_tests(contract).uses_unique_combination is False
    assert tm.REVERSE_TEST_TO_RULE["unique"] == "uniqueness"
    assert tm.UNIQUE_COMBINATION_TEST_NAME not in tm.REVERSE_TEST_TO_RULE


# ── (g) fluid validate warns about a rule no engine can run ───────────────


def _contract(*rules: Dict[str, Any], schema: Any = SCHEMA) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.library_loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation-team"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/out/rows.parquet"},
                },
                "contract": {"schema": schema, "dq": {"rules": list(rules)}},
            }
        ],
    }


def _warnings(contract: Dict[str, Any]) -> List[Any]:
    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    assert result.is_valid is True, result.errors
    return [
        (event, pointer, msg)
        for msg in result.warnings
        for event, pointer, _fix in [result.issue_meta[msg]]
        if event == "contract_dq_rule_not_executed"
    ]


def test_the_issues_contract_validates_with_no_warning() -> None:
    assert _warnings(_contract(_rule(threshold=1.0, operator=">=", severity="error"))) == []


@pytest.mark.parametrize(
    "rule,needle",
    [
        (_rule("branch_id,branch_id", severity="error"), "twice"),
        (_rule("branch_id,shelf", severity="error"), "'shelf'"),
        (
            {"id": "age", "type": "freshness", "selector": "loaned_at,branch_id", "window": "P1D"},
            "takes one",
        ),
    ],
)
def test_a_rule_no_engine_runs_is_one_warning_at_its_pointer(
    rule: Dict[str, Any], needle: str
) -> None:
    rule = {"severity": "error", **rule}
    found = _warnings(_contract(_rule(severity="error"), rule))
    assert len(found) == 1, found
    event, pointer, message = found[0]
    assert pointer == "/exposes/0/contract/dq/rules/1"
    assert needle in message and "not executed" in message


@pytest.mark.parametrize(
    "rule",
    [
        {"id": "none", "type": "completeness"},
        {"id": "vv", "type": "valid_values", "selector": "branch_id"},
    ],
)
def test_a_rule_that_declares_too_little_is_left_to_fluid_test(rule: Dict[str, Any]) -> None:
    # fluid test fails these; validate does not warn (shipped templates carry such rules)
    assert qe.rule_not_executed({"severity": "error", **rule}, SCHEMA) is None
    assert _warnings(_contract({"severity": "error", **rule})) == []


def test_a_valid_values_rule_with_declared_values_is_not_flagged() -> None:
    schema = [
        {
            "name": "status",
            "type": "string",
            "validationRules": [{"type": "enum", "constraint": "OPEN | CLOSED"}],
        }
    ]
    rule = {"id": "vv", "type": "valid_values", "selector": "status", "severity": "error"}
    assert _warnings(_contract(rule, schema=schema)) == []
    described = {**rule, "description": "status valid values: OPEN, CLOSED."}
    assert _warnings(_contract(described, schema=[{"name": "status", "type": "string"}])) == []


# ── (h) the CLI, as the issue runs it ─────────────────────────────────────

_NOT_INHERITED = ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION")


def _cli_env() -> Dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.endswith("_API_KEY") and k not in _NOT_INHERITED
    }


def _fluid(cwd: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_cli_env(),
    )


def _product(rows: str) -> Dict[str, Any]:
    contract = _contract(_rule(threshold=1.0, operator=">=", severity="error"))
    contract["builds"] = [
        {
            "id": "load_loans",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {
                "sql": (
                    "SELECT branch_id, loaned_at, copies FROM (VALUES "
                    + rows
                    + ") AS t(branch_id, loaned_at, copies)"
                )
            },
        }
    ]
    return contract


def _test_json(cwd: Path) -> Dict[str, Any]:
    import json

    run = _fluid(cwd, "test", "contract.fluid.yaml", "--output", "json")
    start = run.stdout.index("{")
    return {"code": run.returncode, "doc": json.loads(run.stdout[start:]), "raw": run.stdout}


def test_the_cli_fails_the_repeated_key_and_passes_the_fixed_one(tmp_path: Path) -> None:
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_product("('S1','d1',1),('S1','d1',2),('S2','d2',3)")), encoding="utf-8"
    )
    applied = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert (tmp_path / "runtime" / "out" / "rows.parquet").exists()
    failing = _test_json(tmp_path)
    assert failing["code"] != 0, failing["raw"]
    assert "0.6667" in failing["raw"] and "not executed" not in failing["raw"]

    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_product("('S1','d1',1),('S2','d2',3)")), encoding="utf-8"
    )
    assert _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes").returncode == 0
    passing = _test_json(tmp_path)
    assert passing["code"] == 0, passing["raw"]


def test_strict_validate_fails_on_the_warning_and_default_passes(tmp_path: Path) -> None:
    bad = _contract(_rule("branch_id,branch_id", severity="error"))
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(bad), encoding="utf-8")
    plain = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--offline")
    strict = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--offline", "--strict")
    assert plain.returncode == 0, plain.stdout + plain.stderr
    assert strict.returncode != 0
    assert "contract_dq_rule_not_executed" in strict.stdout + strict.stderr or (
        "not executed" in strict.stdout + strict.stderr
    )


@pytest.mark.parametrize("name", ["branch id", 'a"b', "x;drop", "1st", "a-b"])
def test_a_key_column_that_is_not_a_plain_identifier_is_refused_everywhere(name: str) -> None:
    # The key reaches SQL on every surface, and the dbt test quotes it with the adapter only.
    from fluid_build.engines.dbt import _test_mapping as tm

    selector = f"branch_id,{name}"
    with pytest.raises(qe.UniquenessKeyError) as raised:
        qe.uniqueness_key(selector)
    assert "not a plain column name" in str(raised.value)
    assert qe.rule_not_executed(_rule(selector, severity="error")) is not None
    _, model_tests = tm.partition_rules([_rule(selector, severity="error")], schema_cols=[])
    assert model_tests == ["fluid_uniqueness_key_key_unique"]
