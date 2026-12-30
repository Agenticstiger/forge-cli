# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A ``valid_values`` rule with a share gives forge's own dbt test, which answers as
``fluid test`` does; every other rule keeps dbt's ``accepted_values``."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.engines.dbt.schema_yml import _build_column_tests
from fluid_build.exporters.dbt_tests import render_project_tests
from fluid_build.providers.quality_engine import execute_quality_checks

pytestmark = pytest.mark.unit

SHARE = "fluid_accepted_share"


def _rule(**fields: Any) -> Dict[str, Any]:
    return {
        "id": "kinds",
        "type": "valid_values",
        "selector": "kind",
        "severity": "error",
        "description": "kind valid values: bike, car.",
        **fields,
    }


def _contract(*rules: Dict[str, Any], **column: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "exposes": [
            {
                "exposeId": "goods",
                "contract": {
                    "schema": [{"name": "kind", "type": "string", **column}],
                    "dq": {"rules": list(rules)},
                },
            }
        ],
    }


def _column_tests(rendered_yaml: str) -> List[Any]:
    column = yaml.safe_load(rendered_yaml)["models"][0]["columns"][0]
    # The key and the place of the arguments follow the dbt that is installed, if one is.
    return [
        {name: body.get("arguments", body) for name, body in test.items()}
        for test in column.get("data_tests") or column["tests"]
    ]


@pytest.mark.parametrize(
    "fields, body",
    [
        ({"threshold": 0.99}, {"values": ["bike", "car"], "at_least": 0.99}),
        (
            {"threshold": 0, "operator": ">"},
            {"values": ["bike", "car"], "at_least": 0.0, "strictly": True},
        ),
    ],
)
def test_a_share_is_tested_as_a_share(fields: Dict[str, Any], body: Dict[str, Any]) -> None:
    assert tm.forward_column_rule(_rule(**fields), "kind") == {SHARE: body}


@pytest.mark.parametrize(
    "fields",
    [{}, {"threshold": 1.0}, {"threshold": 99}, {"threshold": 0.5, "operator": "<="}],
)
def test_without_a_share_it_stays_accepted_values(fields: Dict[str, Any]) -> None:
    assert tm.forward_column_rule(_rule(**fields), "kind") == {
        "accepted_values": {"values": ["bike", "car"]}
    }


def test_both_writers_emit_it_and_ask_for_its_macro() -> None:
    rule = _rule(threshold=0.99)
    expected = [{SHARE: {"values": ["bike", "car"], "at_least": 0.99}}]

    rendered = render_project_tests(_contract(rule))
    (engine_column,), _ = _build_column_tests([{"name": "kind", "type": "string"}], [rule])

    assert rendered.uses_accepted_share
    assert _column_tests(rendered.yaml) == expected
    assert engine_column["tests"] == expected
    assert not render_project_tests(_contract(_rule())).uses_accepted_share


@pytest.mark.parametrize(
    "rules, column",
    [
        ([_rule(threshold=0.9)], {"validationRules": [{"type": "enum", "constraint": "bike,car"}]}),
    ],
)
def test_it_takes_the_place_of_the_columns_own_accepted_values(
    rules: List[Dict[str, Any]], column: Dict[str, Any]
) -> None:
    written = _column_tests(render_project_tests(_contract(*rules, **column)).yaml)

    assert [tm.test_name(t) for t in written] == [SHARE]


def test_a_placeholder_row_is_left_out_of_it() -> None:
    written = _column_tests(
        render_project_tests(_contract(_rule(threshold=0.9), placeholders={"values": ["n/a"]})).yaml
    )

    assert "n/a" in written[0][SHARE]["config"]["where"]


# -- the same answer as fluid test ---------------------------------------------------------


def _sql(test: Dict[str, Any]) -> str:
    """What dbt compiles the macro to on DuckDB for the column ``kind`` of ``goods``."""
    from jinja2 import Environment

    body = re.sub(r"\{% (end)?test[^%]*%\}", "", tm.ACCEPTED_SHARE_MACRO)
    env = Environment()
    target = {"type": "duckdb"}
    given = {"quote": True, "strictly": False, **test[SHARE]}
    given["values"] = [env.from_string(str(v)).render(target=target) for v in given["values"]]
    return env.from_string(body).render(model="goods", column_name="kind", **given)


@pytest.mark.parametrize(
    "values",
    [
        [],
        [None, None],
        ["bike"] * 99 + ["boat"],
        ["bike"] * 98 + ["boat"] * 2 + [None] * 50,
        ["O'Brien", "bike", "boat"],
    ],
    ids=len,
)
@pytest.mark.parametrize(
    "threshold, operator",
    [
        (threshold, operator)
        for threshold in (0, 0.5, 2 / 3, 0.99, 0.9999999)
        for operator in (">=", ">")
        if (threshold, operator) != (0, ">=")  # no share: see valid_values_share
    ],
)
def test_fluid_test_and_the_dbt_test_give_one_answer(
    values: List[Optional[str]], operator: str, threshold: float
) -> None:
    duckdb = pytest.importorskip("duckdb")
    rule = _rule(
        threshold=threshold,
        operator=operator,
        description="kind valid values: bike, car, O'Brien.",
    )
    test = tm.forward_column_rule(rule, "kind")
    with duckdb.connect() as con:
        con.execute("create table goods(kind varchar)")
        if values:
            con.executemany("insert into goods values (?)", [[v] for v in values])
        run = lambda sql: con.execute(sql).fetchall()  # noqa: E731
        (result,) = execute_quality_checks([rule], "goods", run)

        assert (run(_sql(test)) == []) is result.passed


# -- the macro reaches the project ----------------------------------------------------------


def _generate(tmp_path, contract: Dict[str, Any], *more: str) -> int:
    import argparse

    from fluid_build.cli import generate_dbt_tests

    contract.update({"kind": "DataProduct", "id": "shop.goods", "name": "goods"})
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract))
    parser = argparse.ArgumentParser()
    generate_dbt_tests.register_subcommand(parser.add_subparsers())
    args = parser.parse_args(
        ["dbt-tests", "contract.fluid.yaml", "--out", "models/schema.yml"]
        + ["--dbt-test-arguments", "flat", *more]
    )
    return args.func(args, logging.getLogger("test"))


def test_generate_dbt_tests_writes_the_macro(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dbt_project.yml").write_text("name: shop\nmacro-paths: [macros]\n")

    assert _generate(tmp_path, _contract(_rule(threshold=0.99))) == 0

    macro = tmp_path / "macros" / "fluid" / "fluid_accepted_share.sql"
    assert macro.read_text() == tm.ACCEPTED_SHARE_MACRO


class TestEmptyColumn:
    """A warehouse does not promise the order in a WHERE, so the macro never divides by 0."""

    def test_the_division_cannot_be_by_zero(self) -> None:
        assert "/ nullif(value_count, 0)" in tm.ACCEPTED_SHARE_MACRO

    @pytest.mark.parametrize("rows", [[], [None, None]])
    def test_it_gives_no_failing_row(self, rows: List[None]) -> None:
        duckdb = pytest.importorskip("duckdb")
        test = tm.forward_column_rule(_rule(threshold=0.99), "kind")
        with duckdb.connect() as con:
            con.execute("create table goods(kind varchar)")
            if rows:
                con.executemany("insert into goods values (?)", [[v] for v in rows])

            assert con.execute(_sql(test)).fetchall() == []


class TestWithoutAMacroFolder:
    """A share alone never stops the command."""

    def test_the_rule_keeps_accepted_values_and_says_so(
        self, tmp_path, monkeypatch, caplog
    ) -> None:
        monkeypatch.chdir(tmp_path)

        with caplog.at_level(logging.WARNING):
            assert _generate(tmp_path, _contract(_rule(threshold=0.99))) == 0

        written = (tmp_path / "models" / "schema.yml").read_text()
        assert _column_tests(written) == [{"accepted_values": {"values": ["bike", "car"]}}]
        (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "every value" in warning and "--macros-dir" in warning and "kinds" in warning
        assert not list(tmp_path.rglob("*.sql"))

    def test_a_composite_key_gets_no_test_without_its_macro_either(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        contract = _contract(_rule(threshold=0.99))
        contract["exposes"][0]["contract"]["schema"] += [
            {"name": name, "type": "string", "primaryKey": True} for name in ("bed", "row")
        ]

        assert _generate(tmp_path, contract) == 0

        written = (tmp_path / "models" / "schema.yml").read_text()
        assert "fluid_unique_combination" not in written
        assert SHARE not in written
        assert not list(tmp_path.rglob("*.sql"))

    def test_macros_dir_gives_the_share_test(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)

        assert _generate(tmp_path, _contract(_rule(threshold=0.99)), "--macros-dir", "m") == 0

        written = (tmp_path / "models" / "schema.yml").read_text()
        assert [tm.test_name(t) for t in _column_tests(written)] == [SHARE]
        assert (tmp_path / "m" / "fluid" / "fluid_accepted_share.sql").is_file()


class TestDbtEngine:
    def test_the_project_it_writes_holds_the_macro(self) -> None:
        from fluid_build.engines.dbt import DbtEngine

        contract = _contract(_rule(threshold=0.99))
        contract.update({"kind": "DataProduct", "id": "shop.goods", "name": "goods"})
        contract["builds"] = [{"id": "goods", "engine": "dbt", "pattern": "hybrid-reference"}]

        files = DbtEngine().generate(contract, contract["builds"][0])

        assert files["macros/fluid/fluid_accepted_share.sql"] == tm.ACCEPTED_SHARE_MACRO


class TestImport:
    @pytest.mark.parametrize(
        "fields",
        [{"threshold": 0.99, "operator": ">="}, {"threshold": 0.5, "operator": ">"}],
    )
    def test_an_exported_rule_is_read_back(self, tmp_path, fields: Dict[str, Any]) -> None:
        from tests.cli.test_dbt_manifest_importer import _imported_rules, _manifest_with_tests

        rule = _rule(selector="status", description="status valid values: bike, car.", **fields)
        column = {"name": "status", "type": "string"}
        contract = _contract(rule)
        contract["exposes"][0]["contract"]["schema"] = [column]
        ((name, body),) = _column_tests(render_project_tests(contract).yaml)[0].items()
        path = _manifest_with_tests(tmp_path, "status", [(name, None, body, "ERROR")])

        (imported,), report = _imported_rules(path)

        for key in ("type", "selector", "description", "threshold", "operator", "severity"):
            assert imported[key] == rule[key], key
        assert not [u for u in report.unsupported if SHARE in u]

    def test_a_share_test_without_values_is_reported(self, tmp_path) -> None:
        from tests.cli.test_dbt_manifest_importer import _imported_rules, _manifest_with_tests

        path = _manifest_with_tests(tmp_path, "status", [(SHARE, None, {"at_least": 0.9}, "ERROR")])

        rules, report = _imported_rules(path)

        assert rules == []
        assert [u for u in report.unsupported if SHARE in u]
