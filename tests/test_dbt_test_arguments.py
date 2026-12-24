# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate dbt-tests`` writes a test's inputs in the form the dbt engine reads.

``fluid generate transformation`` already does, through ``DbtCapabilities``: both commands ask
the same resolver, so one project never holds two forms.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.build_runners.dbt import runner
from fluid_build.engines.dbt._capabilities import LEGACY, MODERN
from fluid_build.exporters.dbt_tests import render_dbt_tests

pytestmark = pytest.mark.unit

RANGE = "dbt_expectations.expect_column_values_to_be_between"


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "loans",
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "local", "format": "parquet"},
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "integer", "required": True},
                        {
                            "name": "book_id",
                            "type": "integer",
                            "validationRules": [
                                {"type": "custom", "constraint": "references books.book_id"}
                            ],
                        },
                        {
                            "name": "state",
                            "type": "string",
                            "validationRules": [{"type": "enum", "constraint": "open, closed"}],
                        },
                        {
                            "name": "days",
                            "type": "integer",
                            "validationRules": [{"type": "range", "constraint": ">= 0 and <= 60"}],
                        },
                    ],
                    "invariants": [{"id": "short_loan", "check": "days <= 60"}],
                    "dq": {
                        "rules": [
                            {
                                "id": "state_known",
                                "type": "completeness",
                                "selector": "state",
                                "severity": "warn",
                            },
                            {
                                "id": "one_loan",
                                "type": "uniqueness",
                                "selector": "loan_id,book_id",
                                "severity": "error",
                            },
                        ]
                    },
                },
            }
        ],
    }


def _model(capabilities: Any) -> Dict[str, Any]:
    text = render_dbt_tests(_contract(), tests_key="data_tests", capabilities=capabilities)
    return yaml.safe_load(text)["models"][0]


def _columns(model: Dict[str, Any]) -> Dict[str, List[Any]]:
    return {c["name"]: c.get("data_tests") or [] for c in model["columns"]}


#: Each column's tests, and the inputs of each that has some.
INPUTS = {
    "book_id": ("relationships", {"to": "ref('books')", "field": "book_id"}),
    "state": ("accepted_values", {"values": ["open", "closed"]}),
    "days": (RANGE, {"min_value": 0, "max_value": 60}),
}


@pytest.mark.parametrize("capabilities", [None, LEGACY], ids=["default", "legacy"])
def test_an_older_engine_gets_every_input_flat(capabilities: Any) -> None:
    model = _model(capabilities)

    columns = _columns(model)
    for column, (test, inputs) in INPUTS.items():
        assert {test: inputs} in columns[column]
    combination, rule = model["data_tests"]
    assert combination == {"fluid_unique_combination": {"key_columns": ["loan_id", "book_id"]}}
    assert set(rule["fluid_rule"]) == {"name", "rule", "sql", "holds", "config"}


def test_an_engine_that_reads_arguments_gets_every_input_nested() -> None:
    model = _model(MODERN)

    columns = _columns(model)
    for column, (test, inputs) in INPUTS.items():
        assert {test: {"arguments": inputs}} in columns[column]
    assert columns["loan_id"] == ["not_null"]
    assert {"not_null": {"config": {"severity": "warn"}}} in columns["state"]
    combination, rule = model["data_tests"]
    assert combination == {
        "fluid_unique_combination": {"arguments": {"key_columns": ["loan_id", "book_id"]}}
    }
    assert set(rule["fluid_rule"]) == {"name", "config", "arguments"}
    assert set(rule["fluid_rule"]["arguments"]) == {"rule", "sql", "holds"}


def test_nesting_moves_the_inputs_and_changes_none() -> None:
    def flat(tests: List[Any]) -> List[Any]:
        out = []
        for test in tests:
            if isinstance(test, dict):
                ((name, body),) = test.items()
                test = {name: {**{k: v for k, v in body.items() if k != "arguments"}}}
                test[name].update(body.get("arguments") or {})
            out.append(test)
        return out

    nested, legacy = _model(MODERN), _model(LEGACY)

    assert flat(nested["data_tests"]) == legacy["data_tests"]
    assert {c: flat(t) for c, t in _columns(nested).items()} == _columns(legacy)


def test_two_tests_dbt_would_name_alike_keep_the_same_names_in_both_forms() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["dq"]["rules"] = [
        {"id": op, "type": "accuracy", "selector": "days", "operator": op, "threshold": 7}
        for op in (">=", "<=")
    ]

    def names(capabilities: Any) -> List[Any]:
        text = render_dbt_tests(contract, tests_key="data_tests", capabilities=capabilities)
        tests = _columns(yaml.safe_load(text)["models"][0])["days"]
        return [next(iter(t.values())).get("name") for t in tests if isinstance(t, dict)]

    assert names(MODERN) == names(LEGACY)
    assert any(names(MODERN))


# -- the command ---------------------------------------------------------------------------


def _generate(root: Path, **flags: Any) -> Dict[str, Any]:
    from fluid_build.cli.generate_dbt_tests import run

    (root / "models").mkdir(exist_ok=True)
    (root / "dbt_project.yml").write_text(
        'name: library\nversion: "1.0"\nprofile: library\nconfig-version: 2\n'
    )
    contract = root / "contract.fluid.yaml"
    contract.write_text(yaml.safe_dump(_contract()), encoding="utf-8")
    out = root / "models" / "schema.yml"
    args = SimpleNamespace(
        contract=str(contract), out=str(out), env=None, dbt_tests_key="data_tests", **flags
    )
    assert run(args, logging.getLogger("test")) == 0
    return yaml.safe_load(out.read_text())["models"][0]


def _is_nested(model: Dict[str, Any]) -> bool:
    (rule,) = [t["fluid_rule"] for t in model["data_tests"] if "fluid_rule" in t]
    return "arguments" in rule


@pytest.mark.parametrize(
    "engine, nested",
    [
        (("fusion", "2.0.5"), True),
        (("core", "1.12.8"), True),
        (("core", "1.10.8"), True),
        (("core", "1.10.7"), False),
        (("core", "1.7.0"), False),
        (("unknown", ""), False),
    ],
)
def test_the_command_writes_the_form_the_found_engine_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: tuple, nested: bool
) -> None:
    monkeypatch.setattr(runner, "_resolve_dbt_executable", lambda: "/opt/dbt")
    monkeypatch.setattr(runner, "_detect_dbt_engine", lambda binary, **_: engine)

    assert _is_nested(_generate(tmp_path)) is nested


def test_no_dbt_on_the_machine_gives_the_flat_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "_resolve_dbt_executable", lambda: None)

    assert _is_nested(_generate(tmp_path)) is False


@pytest.mark.parametrize("form, nested", [("nested", True), ("flat", False)])
def test_a_named_form_asks_no_dbt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str, nested: bool
) -> None:
    def asked() -> None:
        raise AssertionError("the dbt binary was looked for")

    monkeypatch.setattr(runner, "_resolve_dbt_executable", asked)

    assert _is_nested(_generate(tmp_path, dbt_test_arguments=form)) is nested


def test_the_flag_is_parsed() -> None:
    import argparse

    from fluid_build.cli.generate_dbt_tests import register_subcommand

    parser = argparse.ArgumentParser()
    register_subcommand(parser.add_subparsers())

    assert parser.parse_args(["dbt-tests"]).dbt_test_arguments == "auto"
    given = parser.parse_args(["dbt-tests", "--dbt-test-arguments", "nested"])
    assert given.dbt_test_arguments == "nested"


# -- real dbt ------------------------------------------------------------------------------

#: The macro of each package test the contract uses, as an installed package holds it: the test
#: needs no network, and dbt checks the inputs against the real signature.
_RANGE_MACRO = """
{% test expect_column_values_to_be_between(model, column_name, min_value=None, max_value=None,
                                           row_condition=None, strictly=False) %}
select * from {{ model }}
where not ({{ column_name }} >= {{ min_value }} and {{ column_name }} <= {{ max_value }})
{% endtest %}
"""


def _dbt() -> str:
    """The dbt the command itself asks, so the file is run by the engine it was written for."""
    binary = runner._resolve_dbt_executable()
    required = os.environ.get("FLUID_REQUIRE_DBT") == "1"
    if binary is None:
        if required:
            pytest.fail("FLUID_REQUIRE_DBT=1 and no dbt binary was found")
        pytest.skip("dbt not installed")
    # Asked with a time limit, so a slow machine may get no answer: never a skip where the leg
    # says dbt is there.
    if not required and not runner._dbt_command_supports_adapter(binary, "duckdb"):
        pytest.skip(f"{binary} named no DuckDB adapter")
    return binary


def test_real_dbt_runs_the_generated_file(tmp_path: Path) -> None:
    binary = _dbt()
    model = _generate(tmp_path)
    (tmp_path / "models" / "packages.yml").unlink()
    package = tmp_path / "dbt_packages" / "dbt_expectations"
    (package / "macros").mkdir(parents=True)
    (package / "dbt_project.yml").write_text(
        'name: dbt_expectations\nversion: "0.10.10"\nconfig-version: 2\n'
    )
    (package / "macros" / "between.sql").write_text(_RANGE_MACRO)
    # dbt counts what is installed against what the project asks for.
    (tmp_path / "packages.yml").write_text("packages:\n  - local: dbt_packages/dbt_expectations\n")
    (tmp_path / "profiles.yml").write_text(
        "library:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: {tmp_path / 'library.duckdb'}\n"
    )
    (tmp_path / "models" / "books.sql").write_text("select 1 as book_id")
    (tmp_path / "models" / "loans.sql").write_text(
        "select * from (values (1, 1, 'open', 5), (2, 1, null, 90)) "
        "as t(loan_id, book_id, state, days)"
    )
    env = {
        **os.environ,
        "DBT_PROFILES_DIR": str(tmp_path),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }

    done = subprocess.run(
        [binary, "build", "--no-use-colors", "--project-dir", str(tmp_path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )

    log = done.stdout + done.stderr
    results = tmp_path / "target" / "run_results.json"
    assert results.exists(), log
    status = {
        r["unique_id"].split(".")[2]: r["status"]
        for r in json.loads(results.read_text())["results"]
        if r["unique_id"].startswith("test.")
    }
    assert "MissingArgumentsPropertyInGenericTestDeprecation" not in log or not _is_nested(model)
    assert len(status) == 7, log
    # Loan 2 is 90 days long and has no state: the state rule only warns.
    assert {name for name, s in status.items() if s == "fail"} == {
        name for name in status if name.startswith(("dbt_expectations", "fluid_short_loan"))
    }
    assert [name for name, s in status.items() if s == "warn"] == ["not_null_loans_state"]
