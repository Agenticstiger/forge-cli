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
    """What dbt-glue's session receives for ``sql``, read back by Python, as
    ``gluedbapi/cursor.py`` builds it: a space after a statement that ends in a quote, the
    whole statement sent as Python when it holds ``custom_glue_code_for_dbt_adapter``, else
    ``SqlWrapper2.execute('''<sql>''', ...)``; the session splits on ``dbt_next_query``.
    Raises unless the call is one, its argument one string, and the statement one."""
    text = sql + " " if sql.endswith("'") else sql
    if "custom_glue_code_for_dbt_adapter" in text or "dbt_next_query" in text:
        raise ValueError("dbt-glue reads a control word in the statement")
    source = f"SqlWrapper2.execute('''{text}''', use_arrow=False, location='s3://b/')"
    tree = ast.parse(source, mode="exec")
    call = tree.body[0].value if len(tree.body) == 1 else None
    if not isinstance(call, ast.Call) or len(call.args) != 1:
        raise ValueError("the statement is not one call")
    argument = call.args[0]
    if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
        raise ValueError("the statement is not one Python string")
    return sql if argument.value == text else argument.value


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
    # Either the session would read another statement, or the source is not one call.
    try:
        read_back = _glue_python(sql)
    except (SyntaxError, ValueError):
        read_back = None
    assert read_back != sql  # not the statement that was written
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


def _profile_types(profile: Any) -> set:
    """The adapter ``type`` of every output of every profile in ``profile``."""
    return {
        output.get("type")
        for body in (profile or {}).values()
        if isinstance(body, dict)
        for output in (body.get("outputs") or {}).values()
        if isinstance(output, dict)
    }


@pytest.mark.parametrize("engine", ["dbt-glue", "dbt", "dbt-spark"])
@pytest.mark.parametrize("platform", ["glue", "aws-glue", " Glue "])
def test_the_runner_checks_every_glue_profile_it_writes(engine: str, platform: str) -> None:
    from fluid_build.build_runners.dbt import profiles

    runtime = {"platform": platform, "resources": {"schema": "garden's"}}
    with pytest.raises(profiles.DbtProfileError, match="dbt-glue"):
        profiles._build_generated_dbt_profile(
            {"engine": engine, "execution": {"runtime": runtime}}, {}
        )


@pytest.mark.parametrize("platform", [None, "local", "aws", "athena", "snowflake"])
def test_the_runner_checks_a_dbt_glue_build_s_profile_on_any_platform(platform: Any) -> None:
    """A ``dbt-glue`` engine on another platform gets that platform's profile, whose values
    a glue target written in its place would carry: refused as for a glue platform."""
    from fluid_build.build_runners.dbt import profiles

    runtime: Dict[str, Any] = {"resources": {"schema": "garden's"}}
    if platform:
        runtime["platform"] = platform
    build = {"engine": "dbt-glue", "execution": {"runtime": runtime}}
    with pytest.raises(profiles.DbtProfileError, match="resources.schema") as refused:
        profiles._build_generated_dbt_profile(build, {})
    assert "garden's" not in str(refused.value)


@pytest.mark.parametrize("engine", ["dbt", "dbt-redshift", "dbt-spark"])
def test_a_build_that_does_not_target_glue_keeps_its_profile_text(engine: str) -> None:
    from fluid_build.build_runners.dbt import profiles

    runtime = {"platform": "aws", "resources": {"schema": "garden's"}}
    profile = profiles._build_generated_dbt_profile(
        {"engine": engine, "execution": {"runtime": runtime}}, {}
    )
    assert _profile_types(profile) == {"redshift"}


@pytest.mark.parametrize(
    "build_resources, location, field",
    [
        ({"schema": "garden's"}, {}, "builds[].execution.runtime.resources.schema"),
        ({"dataset": "a\\b"}, {}, "builds[].execution.runtime.resources.dataset"),
        ({}, {"schema": 'sa"les'}, "exposes[0].binding.location.schema"),
    ],
)
def test_fluid_generate_refuses_the_profile_schema_of_a_glue_build(
    build_resources: Dict[str, Any], location: Dict[str, Any], field: str
) -> None:
    """The ``profiles.yml`` ``fluid generate`` writes takes its schema from these, and the
    glue target forge asks for keeps it; a double quote counts, as in the runner's profile."""
    contract = _contract({"name": "status"})
    contract["exposes"][0]["binding"] = {"platform": "aws", "location": location}
    build = {"execution": {"runtime": {"platform": "aws", "resources": build_resources}}}
    errors = _glue_errors(contract, build)
    assert any(field in message for message in errors), errors


def test_a_placeholder_in_a_profile_schema_is_checked_by_its_default() -> None:
    contract = _contract({"name": "status"})
    build = {"execution": {"runtime": {"resources": {"schema": "${GARDEN_SCHEMA}"}}}}
    assert _glue_errors(contract, build) == []


def test_another_adapter_keeps_its_profile_schema() -> None:
    contract = _contract({"name": "status"})
    build = {
        "engine": "dbt-duckdb",
        "execution": {"runtime": {"resources": {"schema": "garden's"}}},
    }
    assert [m for is_error, m in engine_issues(build, contract) if is_error] == []


@pytest.mark.parametrize("platform", [None, "glue", "aws-glue", "aws", "local"])
def test_fluid_generate_writes_no_glue_profile(platform: Any) -> None:
    """``fluid generate`` writes no glue target (``engine_issues`` warns to add one), so
    the contract text in its profiles.yml never reaches dbt-glue; a profile the user writes
    for glue is theirs."""
    import yaml

    from fluid_build.engines.dbt.profiles import generate_profiles

    runtime: Dict[str, Any] = {"resources": {"schema": "garden's"}}
    if platform:
        runtime["platform"] = platform
    build = {"engine": "dbt-glue", "execution": {"runtime": runtime}}
    contract = {**_contract({"name": "status"}), "id": "garden", "builds": [build]}
    text = generate_profiles(contract, build) or ""
    assert "glue" not in _profile_types(yaml.safe_load(text) or {})


# ----------------------------------------------------------------------- every glue route


def test_a_glue_runtime_is_a_glue_build_whatever_the_engine_says() -> None:
    contract = _contract({"name": "sta'tus"})
    for engine in ("dbt", "dbt-core", "dbt-spark"):
        for platform in ("glue", "aws-glue", "Glue", " AWS-Glue "):
            build = {"engine": engine, "execution": {"runtime": {"platform": platform}}}
            errors = [m for is_error, m in engine_issues(build, contract) if is_error]
            assert any("schema[0].name" in m for m in errors), (engine, platform)


def test_each_field_is_named_once_across_the_glue_builds() -> None:
    from fluid_build.engines.dbt._glue_text import GlueTextError, refuse_builds_text

    rule = {"selector": "sta'tus", "type": "not_null"}
    contract = {
        **_contract({"name": "sta'tus", "enum": ["o'pen"]}, [rule]),
        "builds": [{"engine": "dbt-glue"}, {"engine": "dbt-glue"}, {"engine": "dbt-duckdb"}],
    }
    with pytest.raises(GlueTextError) as caught:
        refuse_builds_text(contract)
    assert caught.value.extras["fields"] == [
        "exposes[0].contract.schema[0].name",
        "exposes[0].contract.schema[0] accepted values",
        "exposes[0].contract.dq.rules[0].selector",
    ]


@pytest.mark.parametrize("name", ["custom_glue_code_for_dbt_adapter", "a dbt_next_query b"])
def test_dbt_glue_s_control_words_are_refused(name: str) -> None:
    errors = _glue_errors(_contract({"name": name}))
    assert len(errors) == 1 and "control word" in errors[0]


def _upstream(tmp_path: Any, location: Dict[str, Any]) -> None:
    import json

    upstream = {
        "id": "bronze.up",
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "exposes": [{"exposeId": "orders", "binding": {"location": location}}],
    }
    (tmp_path / "up").mkdir()
    (tmp_path / "up" / "contract.fluid.yaml").write_text(json.dumps(upstream), encoding="utf-8")


def _consumer(platform: str) -> Dict[str, Any]:
    return {
        "id": "silver.me",
        "consumes": [{"productId": "bronze.up", "exposeId": "orders"}],
        "exposes": [{"exposeId": "mart", "contract": {"schema": [{"name": "id"}]}}],
        "builds": [{"engine": "dbt", "execution": {"runtime": {"platform": platform}}}],
    }


def test_an_upstream_location_a_glue_build_cannot_send_is_refused(tmp_path: Any) -> None:
    # Another team's contract: its location goes into this build's statements.
    from fluid_build.engines.dbt._glue_text import GlueTextError
    from fluid_build.engines.dbt.sources import generate_sources

    _upstream(tmp_path, {"schema": "raw", "table": ESCAPE})
    with pytest.raises(GlueTextError) as refused:
        generate_sources(_consumer("glue"), workspace_root=tmp_path)
    assert "binding.location.table" in str(refused.value)
    assert ESCAPE not in str(refused.value)


def test_an_upstream_placeholder_still_reaches_a_glue_build(tmp_path: Any) -> None:
    from fluid_build.engines.dbt.sources import generate_sources

    _upstream(tmp_path, {"schema": "${GLUE_SCHEMA}", "table": "orders_raw"})
    sources = generate_sources(_consumer("glue"), workspace_root=tmp_path)
    assert sources is not None and "GLUE_SCHEMA" in sources


def test_an_upstream_location_is_not_refused_off_glue(tmp_path: Any) -> None:
    from fluid_build.engines.dbt.sources import generate_sources

    # A control word of dbt-glue is a name like any other elsewhere. What no adapter can take is
    # refused by test_dbt_upstream_text.py.
    _upstream(tmp_path, {"schema": "raw", "table": "a dbt_next_query b"})
    assert generate_sources(_consumer("duckdb"), workspace_root=tmp_path)


def test_generate_dbt_tests_refuses_for_a_glue_build() -> None:
    from fluid_build.engines.dbt._glue_text import GlueTextError
    from fluid_build.exporters.dbt_tests import render_project_tests

    contract = {
        **_contract({"name": "sta'tus"}),
        "builds": [{"engine": "dbt", "execution": {"runtime": {"platform": "glue"}}}],
    }
    with pytest.raises(GlueTextError, match=r"schema\[0\]\.name"):
        render_project_tests(contract)


@pytest.mark.parametrize("value", ['s3://b/x"+"y', 'sales"x'])
def test_the_runner_s_glue_profile_refuses_a_double_quote(value: str) -> None:
    from fluid_build.build_runners.dbt import profiles

    for key in ("schema", "location"):
        build = {"execution": {"runtime": {"platform": "glue", "resources": {key: value}}}}
        with pytest.raises(profiles.DbtProfileError, match=key):
            profiles._build_generated_dbt_profile(build, {})


def test_the_build_being_generated_counts_for_the_upstream_check(tmp_path: Any) -> None:
    # A caller may pass the glue build without listing it in contract.builds.
    from fluid_build.engines.dbt._glue_text import GlueTextError
    from fluid_build.engines.dbt.sources import generate_sources

    _upstream(tmp_path, {"schema": "raw", "table": ESCAPE})
    consumer = {**_consumer("duckdb"), "builds": []}
    glue = {"engine": "dbt", "execution": {"runtime": {"platform": "glue"}}}
    with pytest.raises(GlueTextError):
        generate_sources(consumer, workspace_root=tmp_path, build=glue)


def test_an_upstream_placeholder_default_is_checked_too(tmp_path: Any) -> None:
    # The default is what reaches the statement when the variable is unset.
    from fluid_build.engines.dbt._glue_text import GlueTextError
    from fluid_build.engines.dbt.sources import generate_sources

    _upstream(tmp_path, {"schema": "{{ env_var('S', 'a dbt_next_query b') }}", "table": "t"})
    with pytest.raises(GlueTextError, match="binding.location.schema"):
        generate_sources(_consumer("glue"), workspace_root=tmp_path)
