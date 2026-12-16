# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for providers/common/codegen_utils.py — shared codegen helpers."""

import keyword

import pytest

from fluid_build.providers.common.codegen_utils import (
    calculate_code_metrics,
    convert_schedule_to_airflow,
    convert_schedule_to_cron,
    detect_circular_dependencies,
    escape_for_docstring,
    escape_sql_for_python,
    generate_file_header,
    generate_task_dependencies_code,
    sanitize_identifier,
    task_identifier,
    unique_task_identifiers,
    validate_contract_for_export,
)


# ── sanitize_identifier ─────────────────────────────────────────────
class TestSanitizeIdentifier:
    def test_basic(self):
        assert sanitize_identifier("my_table") == "my_table"

    def test_replaces_special_chars(self):
        assert sanitize_identifier("my-table.v2") == "my_table_v2"

    def test_strips_leading_digits(self):
        assert sanitize_identifier("123abc") == "abc"

    def test_special_chars_become_underscores(self):
        assert sanitize_identifier("!!!") == "___"

    def test_purely_numeric(self):
        # Leading digits stripped, leaving empty → 'unnamed'
        assert sanitize_identifier("999") == "unnamed"

    def test_python_keyword_gets_suffix(self):
        # A taskId of ``class`` would otherwise emit ``class = Operator(...)``
        # → SyntaxError in the generated DAG. The result must be a valid,
        # NON-keyword Python identifier.
        result = sanitize_identifier("class")
        assert keyword.iskeyword(result) is False
        assert result.isidentifier() is True
        assert result == "class_"

    @pytest.mark.parametrize("kw", ["import", "def", "return", "for", "if", "None", "lambda"])
    def test_all_keywords_become_legal_identifiers(self, kw):
        result = sanitize_identifier(kw)
        assert keyword.iskeyword(result) is False
        assert result.isidentifier() is True


# ── convert_schedule_to_cron ─────────────────────────────────────────
class TestConvertScheduleToCron:
    @pytest.mark.parametrize(
        "keyword,expected",
        [
            ("@hourly", "0 * * * *"),
            ("@daily", "0 0 * * *"),
            ("@weekly", "0 0 * * 0"),
            ("@monthly", "0 0 1 * *"),
            ("@yearly", "0 0 1 1 *"),
            ("@annually", "0 0 1 1 *"),
        ],
    )
    def test_keywords(self, keyword, expected):
        assert convert_schedule_to_cron(keyword) == expected

    def test_keyword_case_insensitive(self):
        assert convert_schedule_to_cron("@DAILY") == "0 0 * * *"

    def test_passthrough_cron(self):
        assert convert_schedule_to_cron("5 4 * * *") == "5 4 * * *"

    def test_default_fallback(self):
        assert convert_schedule_to_cron("every 6 hours") == "0 2 * * *"


# ── convert_schedule_to_airflow ──────────────────────────────────────
class TestConvertScheduleToAirflow:
    @pytest.mark.parametrize("kw", ["@hourly", "@daily", "@weekly", "@monthly", "@yearly", "@once"])
    def test_native_keywords(self, kw):
        assert convert_schedule_to_airflow(kw) == kw

    def test_passthrough_cron(self):
        assert convert_schedule_to_airflow("0 12 * * 1-5") == "0 12 * * 1-5"

    @pytest.mark.parametrize(
        "word,expected",
        [
            ("hourly", "@hourly"),
            ("Weekly", "@weekly"),
            ("monthly", "@monthly"),
            ("annually", "@yearly"),
        ],
    )
    def test_bare_words_are_the_keywords(self, word, expected):
        assert convert_schedule_to_airflow(word) == expected

    def test_default(self):
        assert convert_schedule_to_airflow("garbage") == "@daily"


# ── generate_file_header ─────────────────────────────────────────────
class TestGenerateFileHeader:
    def test_basic_header(self):
        hdr = generate_file_header("c001", "My Pipeline", "gcp")
        assert "Contract ID: c001" in hdr
        assert "Provider: GCP" in hdr
        assert "My Pipeline" in hdr
        assert "DO NOT EDIT MANUALLY" in hdr

    def test_extra_kwargs(self):
        hdr = generate_file_header("c1", "p", "aws", version="1.0", owner="team-x")
        assert "Owner: team-x" in hdr
        assert "Version: 1.0" in hdr

    def test_none_kwargs_excluded(self):
        hdr = generate_file_header("c1", "p", "aws", version=None)
        assert "Version" not in hdr


# ── escape_sql_for_python ────────────────────────────────────────────
class TestEscapeSqlForPython:
    def test_backslashes(self):
        assert escape_sql_for_python("a\\b") == "a\\\\b"

    def test_double_quotes(self):
        assert escape_sql_for_python('say "hi"') == 'say \\"hi\\"'

    def test_triple_quotes(self):
        result = escape_sql_for_python('x"""y')
        assert '"""' not in result

    def test_plain(self):
        assert escape_sql_for_python("SELECT 1") == "SELECT 1"


# ── escape_for_docstring ─────────────────────────────────────────────
class TestEscapeForDocstring:
    def test_plain(self):
        assert escape_for_docstring("My Pipeline") == "My Pipeline"

    def test_double_quotes_escaped(self):
        assert escape_for_docstring('has "quote"') == 'has \\"quote\\"'

    def test_backslash_escaped_before_quote(self):
        # Backslash must be doubled first so an escaped quote is not undone.
        assert escape_for_docstring('a\\"b') == 'a\\\\\\"b'

    def test_triple_quote_cannot_terminate(self):
        result = escape_for_docstring('x"""y')
        assert '"""' not in result

    def test_newline_preserved(self):
        # Newlines are legal inside a triple-quoted docstring; keep them.
        assert escape_for_docstring("line\nbreak") == "line\nbreak"

    def test_none_becomes_empty_string(self):
        # A null contract field renders blank, not the literal text "None"
        # (matches py_str_literal's None handling). This is the single
        # source of truth the snowflake provider's header builder reuses.
        assert escape_for_docstring(None) == ""

    def test_non_string_coerced(self):
        assert escape_for_docstring(123) == "123"


# ── generate_task_dependencies_code ──────────────────────────────────
class TestGenerateTaskDependenciesCode:
    def test_empty_tasks(self):
        assert generate_task_dependencies_code([]) == "# No task dependencies"

    def test_single_dep_airflow(self):
        tasks = [{"taskId": "t2", "dependsOn": ["t1"]}]
        code = generate_task_dependencies_code(tasks, "airflow")
        assert "t1 >> t2" in code

    def test_multi_dep_airflow(self):
        tasks = [{"taskId": "t3", "dependsOn": ["t1", "t2"]}]
        code = generate_task_dependencies_code(tasks, "airflow")
        assert "[t1, t2] >> t3" in code

    def test_no_deps_skipped(self):
        tasks = [{"taskId": "t1", "dependsOn": []}]
        code = generate_task_dependencies_code(tasks, "airflow")
        assert "t1" not in code or "# Task" in code

    def test_dagster_passthrough(self):
        tasks = [{"taskId": "t2", "dependsOn": ["t1"]}]
        code = generate_task_dependencies_code(tasks, "dagster")
        assert ">>" not in code

    def test_prefect_passthrough(self):
        tasks = [{"taskId": "t2", "dependsOn": ["t1"]}]
        code = generate_task_dependencies_code(tasks, "prefect")
        assert ">>" not in code


# ── validate_contract_for_export ─────────────────────────────────────
class TestValidateContractForExport:
    def test_missing_orchestration(self):
        with pytest.raises(ValueError, match="orchestration"):
            validate_contract_for_export({})

    def test_no_tasks(self):
        with pytest.raises(ValueError, match="tasks"):
            validate_contract_for_export({"orchestration": {"other": True}})

    def test_empty_tasks_list(self):
        with pytest.raises(ValueError, match="[Nn]o.*tasks|non-empty"):
            validate_contract_for_export({"orchestration": {"tasks": []}})

    def test_duplicate_task_ids(self):
        tasks = [{"taskId": "t1"}, {"taskId": "t1"}]
        with pytest.raises(ValueError, match="Duplicate"):
            validate_contract_for_export({"orchestration": {"tasks": tasks}})

    def test_dependency_on_nonexistent(self):
        tasks = [{"taskId": "t1", "dependsOn": ["t99"]}]
        with pytest.raises(ValueError, match="non-existent"):
            validate_contract_for_export({"orchestration": {"tasks": tasks}})

    def test_valid_contract(self):
        tasks = [{"taskId": "t1"}, {"taskId": "t2", "dependsOn": ["t1"]}]
        validate_contract_for_export({"orchestration": {"tasks": tasks}})


# ── detect_circular_dependencies ─────────────────────────────────────
class TestDetectCircularDependencies:
    def test_no_cycles(self):
        tasks = [{"taskId": "a"}, {"taskId": "b", "dependsOn": ["a"]}]
        assert detect_circular_dependencies(tasks) == []

    def test_simple_cycle(self):
        tasks = [
            {"taskId": "a", "dependsOn": ["b"]},
            {"taskId": "b", "dependsOn": ["a"]},
        ]
        result = detect_circular_dependencies(tasks)
        assert len(result) > 0

    def test_self_cycle(self):
        tasks = [{"taskId": "x", "dependsOn": ["x"]}]
        result = detect_circular_dependencies(tasks)
        assert "x" in result


# ── calculate_code_metrics ───────────────────────────────────────────
class TestCalculateCodeMetrics:
    def test_basic(self):
        code = '# header\ndef foo():\n    """doc"""\n    pass\n\n'
        m = calculate_code_metrics(code)
        assert m["line_count"] == 6
        assert m["non_empty_lines"] == 4
        assert m["comment_lines"] == 1
        assert m["function_count"] == 1
        assert m["class_count"] == 0
        assert m["byte_size"] > 0

    def test_empty(self):
        m = calculate_code_metrics("")
        assert m["line_count"] == 1  # split gives ['']
        assert m["non_empty_lines"] == 0


# ── task_identifier ─────────────────────────────────────────────────
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("load", "load"),
        ("a-b", "a_b"),
        ("2024_run", "task_2024_run"),
        ("__name__", "task___name__"),
        ("..name..", "task___name__"),  # cleans to a dunder name, so it is prefixed too
        ("_private", "_private"),
        ("class", "class_"),
        ("", "unnamed"),
        (None, "unnamed"),
    ],
)
def test_task_identifier(raw, expected):
    assert task_identifier(raw) == expected


@pytest.mark.parametrize("raw", ["__name__", "__builtins__", "-_x", "é_x", "2024", "a b\nc"])
def test_task_identifier_is_a_plain_valid_name(raw):
    result = task_identifier(raw)
    assert result.isidentifier() and not keyword.iskeyword(result)
    assert not result.startswith("__")


# ── unique_task_identifiers ─────────────────────────────────────────
def _tasks(*ids):
    return [{"taskId": i} for i in ids]


@pytest.mark.parametrize(
    "ids, kwargs, expected",
    [
        (("a-b", "a.b", "a b"), {}, {"a-b": "a_b", "a.b": "a_b_2", "a b": "a_b_3"}),
        (("dag",), {"reserved": ("dag",)}, {"dag": "dag_2"}),
        (("2024_run", "9999_run"), {}, {"2024_run": "_run", "9999_run": "_run_2"}),
        (
            ("2024_run", "9999_run"),
            {"identifier": task_identifier},
            {"2024_run": "task_2024_run", "9999_run": "task_9999_run"},
        ),
        # ``x_result`` is the result variable of ``x``: the task of that name moves.
        (
            ("x", "x_result"),
            {"identifier": task_identifier, "derived_suffixes": ("_result",)},
            {"x": "x", "x_result": "x_result_2"},
        ),
        (("a",), {"reserved": ("a_flow",), "derived_suffixes": ("_flow",)}, {"a": "a_2"}),
        (("x", "x_result"), {}, {"x": "x", "x_result": "x_result"}),  # defaults as before
    ],
)
def test_unique_task_identifiers(ids, kwargs, expected):
    assert unique_task_identifiers(_tasks(*ids), **kwargs) == expected


def test_a_repeated_task_id_warns_and_names_the_generator(caplog):
    with caplog.at_level("WARNING"):
        names = unique_task_identifiers(_tasks("a", "a"), label="dagster")
    assert names == {"a": "a"}
    assert "dagster: duplicate taskId 'a'" in caplog.text
