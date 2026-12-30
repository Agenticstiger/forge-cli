# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A ``valid_values`` rule may allow a share of other values, and may take its allowed values
from the column's ``enum(...)`` type. Neither change fails a rule that passed before."""

from __future__ import annotations

import itertools
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.providers.quality_engine import execute_quality_checks, value_domain
from fluid_build.util.dq_checks import read_rules
from fluid_build.util.quality_rule_readers import valid_values_share

duckdb = pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

LISTED = "kind valid values: bike, car."


def _rule(**fields: Any) -> Dict[str, Any]:
    return {"id": "kinds", "type": "valid_values", "selector": "kind", **fields}


def _garden(
    values: List[Optional[str]], rule: Dict[str, Any], columns: Any = None, parents: Any = None
):
    """``rule``'s result over a one-column table holding ``values``."""
    seen: List[str] = []
    with duckdb.connect() as con:
        con.execute("create table goods(kind varchar)")
        if values:
            con.executemany("insert into goods values (?)", [[v] for v in values])
        if parents is not None:
            con.execute("create table known(code varchar)")
            con.executemany("insert into known values (?)", [[v] for v in parents])

        def run(sql: str) -> Any:
            seen.append(sql)
            return con.execute(sql).fetchall()

        (result,) = execute_quality_checks(
            [rule],
            "goods",
            run,
            columns=columns,
            resolve_reference=None if parents is None else (lambda product, column: "known"),
        )
    return result, seen


def _mix(allowed: int, other: int, empty: int = 0) -> List[Optional[str]]:
    return ["bike"] * allowed + ["boat"] * other + [None] * empty


class TestShare:
    @pytest.mark.parametrize(
        "allowed, other, threshold, operator, passes",
        [
            (999, 1, 0.99, ">=", True),
            (990, 10, 0.99, ">=", True),
            (989, 11, 0.99, ">=", False),
            (990, 10, 0.99, ">", False),
            (991, 9, 0.99, ">", True),
            (0, 5, 0, ">=", False),
            (0, 5, 0, ">", False),
        ],
    )
    def test_the_share_of_the_rows_with_a_value(
        self, allowed: int, other: int, threshold: float, operator: str, passes: bool
    ) -> None:
        rule = _rule(description=LISTED, threshold=threshold, operator=operator)

        result, _ = _garden(_mix(allowed, other, empty=50), rule)

        assert result.passed is passes

    def test_no_operator_reads_as_at_least(self) -> None:
        result, _ = _garden(_mix(9, 1), _rule(description=LISTED, threshold=0.9))

        assert result.passed

    @pytest.mark.parametrize("values", [[], [None, None]])
    def test_a_column_without_any_value_passes(self, values: List[None]) -> None:
        result, _ = _garden(values, _rule(description=LISTED, threshold=0.99))

        assert result.passed

    def test_the_message_names_both_numbers(self) -> None:
        result, _ = _garden(_mix(980, 20), _rule(description=None, threshold=0.99), _enum_column())

        assert not result.passed
        assert result.message == (
            "kinds: 20 of 1000 values in 'kind' are not allowed (98% allowed, at least 99% asked)"
        )
        assert result.actual == "20 invalid value(s) of 1000"

    def test_more_than_is_said_as_more_than(self) -> None:
        rule = _rule(description=LISTED, threshold=0.5, operator=">")

        result, _ = _garden(_mix(1, 2), rule)

        assert result.message.endswith("(33.33% allowed, more than 50% asked)")

    def test_each_column_is_judged_by_itself(self) -> None:
        rule = _rule(selector="a, b", description="a valid values: x.", threshold=0.5)
        with duckdb.connect() as con:
            con.execute("create table t as select * from (values ('x','y'),('x','x')) as v(a, b)")
            run = lambda sql: con.execute(sql).fetchall()  # noqa: E731
            (passing,) = execute_quality_checks([rule], "t", run)
            (failing,) = execute_quality_checks([{**rule, "threshold": 0.75}], "t", run)

        assert passing.passed
        assert not failing.passed
        assert failing.message == (
            "a valid values: x: 1 of 2 values in 'b' are not allowed "
            "(50% allowed, at least 75% asked)"
        )
        assert failing.actual == "1 invalid value(s)"

    @pytest.mark.parametrize(
        "threshold, operator",
        [(None, ">="), (1.0, ">="), (0.5, "=="), (0.5, "<="), (99, ">="), ("0.5", ">=")],
    )
    def test_without_a_share_the_statement_is_as_before(
        self, threshold: Any, operator: str
    ) -> None:
        rule = _rule(description=LISTED, threshold=threshold, operator=operator)

        _, seen = _garden(["bike"], rule)

        assert seen == [
            'SELECT COUNT(*) AS invalid_count FROM goods WHERE "kind" IS NOT NULL '
            "AND \"kind\" NOT IN ('bike', 'car')"
        ]

    @pytest.mark.parametrize("dialect", ["duckdb", "bigquery", "snowflake", "databricks"])
    def test_one_statement_gives_both_numbers(self, dialect: str) -> None:
        seen: List[str] = []

        def run(sql: str) -> Any:
            seen.append(sql)
            return [(1, 100)]

        (result,) = execute_quality_checks(
            [_rule(description=LISTED, threshold=0.99)], "goods", run, dialect=dialect
        )

        assert result.passed
        assert len(seen) == 1
        assert seen[0].startswith("SELECT SUM(CASE WHEN ")
        assert "COUNT(" in seen[0]


class TestShareOfAReference:
    COLUMNS = [{"name": "kind", "type": "string", "labels": {"references": "shop.kinds.code"}}]

    @pytest.mark.parametrize("threshold, passes", [(None, False), (0.9, True), (0.95, False)])
    def test_the_share_holds_against_another_table(self, threshold: Any, passes: bool) -> None:
        result, _ = _garden(
            _mix(9, 1, empty=3),
            _rule(threshold=threshold),
            self.COLUMNS,
            parents=["bike", "bike", "car"],
        )

        assert result.passed is passes

    def test_an_enum_and_a_reference_are_one_share(self) -> None:
        columns = [
            {
                "name": "kind",
                "type": "string",
                "labels": {"references": "shop.kinds.code"},
                "validationRules": [{"type": "enum", "constraint": "bike | car"}],
            }
        ]
        # One row is not in the enum, another is not in the table: 8 of 10 are allowed.
        values = ["bike"] * 8 + ["boat", "car"]

        passing, _ = _garden(values, _rule(threshold=0.8), columns, parents=["bike", "boat"])
        failing, _ = _garden(values, _rule(threshold=0.9), columns, parents=["bike", "boat"])

        assert passing.passed
        assert not failing.passed

    def test_a_reference_that_cannot_be_looked_up_is_not_executed(self) -> None:
        result, _ = _garden(["bike"], _rule(threshold=0.5), self.COLUMNS)

        assert not result.passed
        assert result.actual == "not executed"


class TestCounting:
    def test_a_key_listed_twice_in_the_other_table_counts_once(self) -> None:
        columns = [{"name": "kind", "labels": {"references": "shop.kinds.code"}}]
        values = ["bike"] * 8 + ["boat"]

        result, _ = _garden(values, _rule(threshold=0.9), columns, parents=["bike", "bike"])

        assert not result.passed
        assert result.actual == "1 invalid value(s) of 9"

    @pytest.mark.parametrize("name", ["known_value", "known"])
    def test_a_column_may_be_called_as_the_join_names_things(self, name: str) -> None:
        columns = [{"name": name, "labels": {"references": "shop.kinds.code"}}]
        rule = {**_rule(threshold=0.5), "selector": name}
        with duckdb.connect() as con:
            con.execute(f"create table goods as select 'x' as {name}")
            con.execute("create table known as select 'x' as code")
            (result,) = execute_quality_checks(
                [rule],
                "goods",
                lambda sql: con.execute(sql).fetchall(),
                columns=columns,
                resolve_reference=lambda product, column: "known",
            )

        assert result.passed, result.message

    def test_the_percentage_is_cut_not_rounded_up(self) -> None:
        result, _ = _garden(_mix(2, 1), _rule(description=LISTED, threshold=0.9))

        assert "(66.66% allowed," in result.message

    def test_a_boolean_is_no_threshold(self) -> None:
        rule = _rule(description=LISTED, threshold=False)

        result, _ = _garden(["boat", "boat"], rule)

        assert valid_values_share(rule) is None
        assert not result.passed


def _enum_column(**more: Any) -> List[Dict[str, Any]]:
    return [{"name": "kind", "type": "enum('bike', 'car')", **more}]


class TestValuesFromTheType:
    def test_the_type_lists_the_values(self) -> None:
        good, _ = _garden(["bike", "car"], _rule(), _enum_column())
        bad, _ = _garden(["bike", "boat"], _rule(), _enum_column())

        assert good.passed
        assert not bad.passed
        assert "1 invalid value(s)" in bad.message

    def test_the_rules_own_list_wins(self) -> None:
        domain = value_domain(_rule(description="kind valid values: boat."), _enum_column())

        assert domain.values == ("boat",)

    @pytest.mark.parametrize(
        "more, values",
        [
            ({"validationRules": [{"type": "enum", "constraint": "boat"}]}, ("boat",)),
            ({"validationRules": [{"type": "regex", "constraint": "^[a-z]+$"}]}, ()),
            ({"validationRules": [{"type": "range", "constraint": ">= 0"}]}, ()),
            ({"validationRules": [{"type": "range", "constraint": "small"}]}, ()),
            ({"labels": {"references": "shop.kinds.code"}}, ()),
            ({"labels": {"references": "nonsense"}}, ()),
        ],
    )
    def test_another_declaration_leaves_the_type_alone(self, more: Any, values: Any) -> None:
        assert value_domain(_rule(), _enum_column(**more)).values == values

    def test_a_list_the_parser_cannot_read_gives_none(self) -> None:
        result, _ = _garden(["bike"], _rule(), [{"name": "kind", "type": "enum(a,,b)"}])

        assert not result.passed
        assert "declares no allowed values" in result.message

    def test_the_other_readers_of_the_rules_take_them_too(self) -> None:
        rule = _rule(severity="error")
        expose = {"exposeId": "goods", "contract": {"schema": _enum_column()}}
        expose["contract"]["dq"] = {"rules": [rule]}

        read = read_rules({}, [expose])

        assert not read.refusals
        assert [c.values for c in read.checks] == [("bike", "car")]


# -- nothing that passed before fails now ----------------------------------------------------

OPERATORS = [">=", ">", "<=", "<", "==", "=", "!=", "~", None, "absent"]
THRESHOLDS = [None, -1, 0, 0.0, 0.5, 0.99, 1, 1.0, 1.5, 99, "0.99", True, float("nan")]
TABLES = [[], [None], ["bike"], ["boat"], [None, "bike", "boat"], _mix(99, 1, 5), _mix(5, 0)]


def _passed_before(values: List[Optional[str]], allowed: tuple) -> bool:
    """The decision as it was: no row with a value outside the allowed ones."""
    return not [v for v in values if v is not None and v not in allowed]


@pytest.mark.parametrize("values", TABLES, ids=lambda v: f"{len(v)}rows-{v.count('boat')}other")
def test_a_rule_that_passed_still_passes(values: List[Optional[str]]) -> None:
    reference = [{"name": "kind", "labels": {"references": "shop.kinds.code"}}]
    declared = [
        ({"description": LISTED}, None, None, ("bike", "car")),
        ({}, [{"name": "kind", "validationRules": [{"type": "enum", "constraint": "bike|car"}]}],
         None, ("bike", "car")),
        ({}, reference, ["bike", "car"], ("bike", "car")),
    ]  # fmt: skip
    for operator, threshold, (more, columns, parents, allowed) in itertools.product(
        OPERATORS, THRESHOLDS, declared
    ):
        rule = _rule(threshold=threshold, **more)
        if operator != "absent":
            rule["operator"] = operator
        result, _ = _garden(values, rule, columns, parents)

        if _passed_before(values, allowed):
            assert result.passed, (operator, threshold, more, columns)
        elif valid_values_share(rule) is None:
            assert not result.passed, (operator, threshold, more, columns)


class TestAThresholdOfZero:
    """``>= 0`` would hold whatever the column says, so it is no share: every value has to be
    allowed. ``> 0`` still asks for one allowed value."""

    @pytest.mark.parametrize("operator", [">=", "absent"])
    @pytest.mark.parametrize("threshold", [0, 0.0, -0.0])
    @pytest.mark.parametrize("values", TABLES, ids=lambda v: f"{len(v)}rows-{v.count('boat')}other")
    def test_every_value_has_to_be_allowed(
        self, values: List[Optional[str]], threshold: float, operator: str
    ) -> None:
        rule = _rule(description=LISTED, threshold=threshold)
        if operator != "absent":
            rule["operator"] = operator

        result, _ = _garden(values, rule)

        assert valid_values_share(rule) is None
        assert result.passed == _passed_before(values, ("bike", "car"))

    def test_more_than_zero_is_a_share(self) -> None:
        rule = _rule(description=LISTED, threshold=0, operator=">")

        assert _garden(["bike", "boat"], rule)[0].passed
        assert not _garden(["boat"], rule)[0].passed
