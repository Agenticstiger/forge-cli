# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a ``valid_values`` rule of a FLUID 0.8.0 contract allows: everything the column says,
and only that. A contract of 0.7 reads the same declarations as it did."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.exporters.dbt_tests import render_project_tests
from fluid_build.exporters.sodacl import render_sodacl_document
from fluid_build.iac.providers import aws_layout
from fluid_build.iac.providers.snowflake_quality import plan_quality
from fluid_build.providers.odcs.provider import OdcsProvider
from fluid_build.providers.quality_engine import (
    execute_quality_checks,
    rule_not_checked,
    rule_references,
)
from fluid_build.util.dq_checks import read_rules

pytestmark = pytest.mark.unit

duckdb = pytest.importorskip("duckdb")

NEW = "0.8.0-preview.1"
OLD = "0.7.7"

Column = Dict[str, Any]


def _enum(constraint: str) -> Dict[str, str]:
    return {"type": "enum", "constraint": constraint}


def _regex(constraint: str) -> Dict[str, str]:
    return {"type": "regex", "constraint": constraint}


def _range(constraint: str) -> Dict[str, str]:
    return {"type": "range", "constraint": constraint}


def _custom(constraint: str) -> Dict[str, str]:
    return {"type": "custom", "constraint": constraint}


def _column(name: str = "state", type_: str = "string", *rules: Any, **more: Any) -> Column:
    found = {"name": name, "type": type_, **more}
    if rules:
        found["validationRules"] = list(rules)
    return found


def _rule(selector: str = "state", **more: Any) -> Dict[str, Any]:
    return {
        "id": "r",
        "type": "valid_values",
        "selector": selector,
        "severity": "error",
        **more,
    }


def _run(
    columns: List[Column],
    values: List[Any],
    *,
    rule: Optional[Dict[str, Any]] = None,
    version: str = NEW,
    sql_type: str = "VARCHAR",
    reference: Optional[List[Any]] = None,
) -> Any:
    """The rule's result over a table whose columns all hold ``values``."""
    con = duckdb.connect()
    names = [c["name"] for c in columns]
    con.execute(f"CREATE TABLE doors ({', '.join(f'{n} {sql_type}' for n in names)})")
    for value in values:
        con.execute(
            f"INSERT INTO doors VALUES ({', '.join('?' * len(names))})", [value] * len(names)
        )
    resolve = None
    if reference is not None:
        con.execute(f"CREATE TABLE known (code {sql_type})")
        for value in reference:
            con.execute("INSERT INTO known VALUES (?)", [value])

        def resolve(product: str, column: str) -> str:
            return "known"

    (result,) = execute_quality_checks(
        [rule or _rule()],
        "doors",
        lambda sql: con.execute(sql).fetchall(),
        columns=columns,
        fluid_version=version,
        resolve_reference=resolve,
    )
    return result


def _state(result: Any) -> str:
    if result.not_checked:
        return "not checked"
    if result.nothing_to_measure:
        return "nothing to measure"
    return "pass" if result.passed else "fail"


REFERS = {"labels": {"references": "gold.library.shelves.code"}}


class TestEverythingTheColumnSays:
    @pytest.mark.parametrize(
        "column, allowed, forbidden",
        [
            (_column("state", "enum('open','shut')", _regex("^[a-z]+$")), "open", "ajar"),
            (_column("state", "string", _regex("^a"), _regex("z$")), "az", "ab"),
            (_column("state", "string", _enum("A|B,C")), "A|B", "A"),
            (_column("state", "string", _enum("open, shut")), "shut", "ajar"),
            (_column("state", "string", _enum("a,b"), _enum("b,c")), "b", "a"),
            (_column("state", "enum('a','b')", _enum("b,c")), "b", "c"),
            (_column("state", "string", _range(">= 1"), _range("<= 5")), "3", "7"),
        ],
        ids=["type-and-regex", "two-regex", "bar", "blank", "two-lists", "type-and-enum", "ranges"],
    )
    def test_an_allowed_and_a_forbidden_value(
        self, column: Column, allowed: str, forbidden: str
    ) -> None:
        number = any(r["type"] == "range" for r in column.get("validationRules", []))
        sql_type = "INTEGER" if number else "VARCHAR"
        assert _state(_run([column], [allowed], sql_type=sql_type)) == "pass"
        assert _state(_run([column], [allowed, forbidden], sql_type=sql_type)) == "fail"

    def test_a_list_and_a_range_on_a_numeric_column(self) -> None:
        column = _column("state", "integer", _enum("1, 2, 9"), _range("between 0 and 5"))
        assert _state(_run([column], [1, 2], sql_type="INTEGER")) == "pass"
        assert _state(_run([column], [1, 3], sql_type="INTEGER")) == "fail"
        assert _state(_run([column], [1, 9], sql_type="INTEGER")) == "fail"

    @pytest.mark.parametrize(
        "more",
        [{"description": "Only valid values: the states a door can have"}, {"validValues": ["x"]}],
        ids=["description", "key-outside-the-schema"],
    )
    def test_the_rule_itself_says_nothing(self, more: Dict[str, Any]) -> None:
        column = _column("state", "enum('open','shut')")
        rule = _rule(**more)
        assert _state(_run([column], ["open", "shut"], rule=rule)) == "pass"
        assert _state(_run([column], ["open", "ajar"], rule=rule)) == "fail"

    def test_each_of_two_columns_is_judged_by_its_own_list(self) -> None:
        columns = [_column("state", "enum('a','b')"), _column("other", "enum('a')")]
        rule = _rule("state,other")
        assert _state(_run(columns, ["a"], rule=rule)) == "pass"
        assert _state(_run(columns, ["a", "b"], rule=rule)) == "fail"

    @pytest.mark.parametrize("operator, expected", [(">=", "pass"), (">", "fail")])
    def test_a_share(self, operator: str, expected: str) -> None:
        rule = _rule(threshold=0.5, operator=operator)
        column = _column("state", "enum('a')", _regex("^[a-z]$"))
        assert _state(_run([column], ["a", "b"], rule=rule)) == expected

    def test_no_value_is_nothing_to_measure(self) -> None:
        for column in (
            _column("state", "enum('a')"),
            _column("state", "enum('a')", _custom("short")),
            _column("state", "string", **REFERS),
        ):
            assert _state(_run([column], [None])) == "nothing to measure"


class TestAReference:
    def test_beside_a_list_both_have_to_hold(self) -> None:
        column = _column("state", "enum('a','b')", **REFERS)
        assert _state(_run([column], ["a"], reference=["a"])) == "pass"
        assert _state(_run([column], ["a", "b"], reference=["a"])) == "fail"

    def test_one_that_cannot_be_looked_up_stops_nothing(self) -> None:
        for column in (
            _column("state", "string", **REFERS),
            _column("state", "enum('a','b')", **REFERS),
        ):
            result = _run([column], ["a", "b"])
            assert _state(result) == "not checked"
            assert "gold.library.shelves.code" in result.message

    def test_it_never_turns_a_failure_into_a_pass(self) -> None:
        column = _column("state", "enum('a','b')", **REFERS)
        assert _state(_run([column], ["a", "z"])) == "fail"
        half = _rule(threshold=0.5)
        assert _state(_run([column], ["a", "z"], rule=half)) == "not checked"
        assert _state(_run([column], ["y", "z", "a"], rule=half)) == "fail"

    def test_it_is_asked_for_whatever_the_description_says(self) -> None:
        column = _column("state", "string", **REFERS)
        rule = _rule(description="state valid values: a.")
        wanted = [("gold.library.shelves", "code")]
        assert rule_references([rule], [column], NEW) == wanted
        assert rule_references([rule], [column], OLD) == []


class TestWhatCannotBeRead:
    @pytest.mark.parametrize(
        "entry, named",
        [
            (_custom("len(state) < 2"), "len(state) < 2"),
            (_range("small"), "small"),
            (_regex("^(?=a)"), "^(?=a)"),
        ],
        ids=["custom", "range", "regex"],
    )
    def test_a_pass_becomes_not_checked_and_a_failure_stays(
        self, entry: Dict[str, str], named: str
    ) -> None:
        column = _column("state", "enum('a','b')", entry)
        result = _run([column], ["a"])
        assert _state(result) == "not checked"
        assert named in result.message
        assert _state(_run([column], ["a", "z"])) == "fail"

    def test_a_custom_rule_alone(self) -> None:
        column = _column("state", "string", _custom("short"))
        assert _state(_run([column], ["a"])) == "not checked"
        assert rule_not_checked(_rule(), [column], NEW) is not None

    def test_a_column_that_says_nothing(self) -> None:
        result = _run([_column()], ["a"], rule=_rule(description="state valid values: a."))
        assert _state(result) == "not checked"
        assert (
            "column 'state' does not say what is allowed. Write it in its type, such as "
            "enum('a','b'), or in its validationRules." in result.message
        )


def _contract(column: Column, version: str, platform: str = "local", **more: Any) -> Dict[str, Any]:
    location = {"table": "doors"}
    if platform == "snowflake":
        location.update(database="SHOP", schema="PUBLIC")
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "gold.shop.doors_v1",
        "name": "Doors",
        "exposes": [
            {
                "exposeId": "doors",
                "kind": "table",
                "binding": {"platform": platform, "location": location},
                "contract": {"schema": [column], "dq": {"rules": [_rule(**more)]}},
            }
        ],
    }


def _odcs(contract: Dict[str, Any]) -> Dict[str, Any]:
    ((_, document),) = OdcsProvider().render_all_ports(contract)
    return {
        check["id"]: check
        for output in document["schema"]
        for column in output["properties"]
        for check in column.get("quality", [])
    }


#: Columns a writer that takes one list cannot say in full.
MORE_THAN_A_LIST = [
    _column("state", "enum('a','b')", _regex("^a$")),
    _column("state", "string", _enum("a,b"), _enum("b,c")),
    _column("state", "enum('a','b')", _custom("short")),
    _column("state", "enum('a','b')", **REFERS),
]

#: A type that says more levels than the list beside it: the list is what is allowed.
NARROWED = _column("state", "enum('a','b','c')", _enum("a, b"))


class TestTheOtherReaders:
    def test_dbt_takes_the_one_list_or_leaves_the_rule_out(self) -> None:
        by_column, _ = tm.partition_rules([_rule()], schema_cols=[NARROWED], fluid_version=NEW)
        assert by_column == {"state": [{"accepted_values": {"values": ["a", "b"]}}]}
        for column in MORE_THAN_A_LIST:
            found = tm.partition_rules([_rule()], schema_cols=[column], fluid_version=NEW)
            assert found == ({}, [])

    def test_dbt_splits_a_column_list_at_commas(self) -> None:
        column = _column("state", "string", _enum("A|B,C"))
        assert "A|B" in render_project_tests(_contract(column, NEW)).yaml
        assert "A|B" not in render_project_tests(_contract(column, OLD)).yaml

    def test_odcs_splits_a_column_list_at_commas(self) -> None:
        column = _column("state", "string", _enum("A|B,C"))
        for version, values in ((NEW, ["A|B", "C"]), (OLD, ["A", "B", "C"])):
            checks = _odcs(_contract(column, version))
            assert checks["state-enum"]["arguments"] == {"validValues": values}

    def test_odcs_takes_the_one_list_or_leaves_the_rule_out(self) -> None:
        assert _odcs(_contract(NARROWED, NEW))["r"]["arguments"] == {"validValues": ["a", "b"]}
        for column in MORE_THAN_A_LIST:
            assert "r" not in _odcs(_contract(column, NEW))

    def test_sodacl_says_all_of_it_or_leaves_the_rule_out(self) -> None:
        column = _column("state", "enum('a','b')", _regex("^a$"))
        text = render_sodacl_document(_contract(column, NEW)).text
        (checks,) = yaml.safe_load(text).values()
        assert checks == [
            {"invalid_count(state) = 0": {"valid values": ["a", "b"], "valid regex": "^a$"}}
        ]
        for column in MORE_THAN_A_LIST[1:]:
            assert render_sodacl_document(_contract(column, NEW)).mapped == []
        two = _column("state", "string", _regex("^a"), _regex("z$"))
        assert render_sodacl_document(_contract(two, NEW)).mapped == []

    def test_snowflake_takes_the_one_list_or_leaves_the_rule_out(self) -> None:
        (table,) = plan_quality(_contract(NARROWED, NEW, "snowflake")).tables
        assert len(table.associations) == 1 and not table.unmapped
        for column in MORE_THAN_A_LIST:
            (table,) = plan_quality(_contract(column, NEW, "snowflake")).tables
            assert not table.associations and table.unmapped

    def test_databricks_checks_each_part_of_a_rule_for_every_row(self) -> None:
        column = _column("state", "string", _enum("A|B,C"), _regex("^[A-C]"), _regex("B$"))
        contract = _contract(column, NEW)
        checks = read_rules(contract, contract["exposes"]).checks
        assert [c.kind for c in checks] == ["accepted_values", "regex", "regex"]
        assert checks[0].values == ("A|B", "C")
        assert len({c.name for c in checks}) == 3
        for other, more in (
            (column, {"threshold": 0.5}),
            (_column("state", "enum('a')", _custom("short")), {}),
        ):
            contract = _contract(other, NEW, **more)
            read = read_rules(contract, contract["exposes"])
            assert not read.checks and len(read.not_checked) == 1


class TestAPartitionProjection:
    @pytest.mark.parametrize("version, values", [(NEW, ["a|b", "c"]), (OLD, ["a", "b", "c"])])
    def test_the_values_of_a_list(self, version: str, values: List[str]) -> None:
        column = _column("region", "string", _enum("a|b,c"))
        assert aws_layout._enum_values(column, version) == values


class TestAnOlderContractReadsAsItDid:
    @pytest.mark.parametrize(
        "column, values, expected",
        [
            (_column("state", "enum('open','shut')", _regex("^[a-z]+$")), ["ajar"], "pass"),
            (_column("state", "string", _regex("^a"), _regex("z$")), ["ab"], "pass"),
            (_column("state", "string", _enum("A|B,C")), ["A", "B"], "pass"),
            (_column("state", "string", _enum("a,b"), _enum("b,c")), ["a"], "pass"),
            (_column("state", "string", _enum("a"), _custom("short")), ["a"], "pass"),
            (_column("state", "enum('a')", **REFERS), ["a"], "fail"),
        ],
    )
    def test_the_first_declarations(self, column: Column, values: List[str], expected: str) -> None:
        assert _state(_run([column], values, version=OLD)) == expected

    def test_the_description_and_the_key_still_list_values(self) -> None:
        rule = _rule(description="state valid values: a.")
        assert _state(_run([_column()], ["a"], rule=rule, version=OLD)) == "pass"
        assert _state(_run([_column()], ["b"], rule=rule, version=OLD)) == "fail"
        assert (
            _state(_run([_column()], ["a"], rule=_rule(validValues=["a"]), version=OLD)) == "pass"
        )
