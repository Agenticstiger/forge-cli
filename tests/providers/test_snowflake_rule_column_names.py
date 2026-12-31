# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` on Snowflake finds a column that the contract writes as ``loan_id``.

``fluid apply`` creates it as ``LOAN_ID``, and a rule asked for ``"loan_id"``: a real account
answered every rule of such a contract with an error. The stand-in here reads names as
Snowflake does: one in quotes exactly, one without in upper case.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest

pytest.importorskip("sqlglot")

from sqlglot import parse_one  # noqa: E402
from sqlglot.errors import OptimizeError  # noqa: E402
from sqlglot.optimizer.qualify import qualify  # noqa: E402

from fluid_build.providers.snowflake_validation import SnowflakeValidationProvider  # noqa: E402

COLUMNS = {"LOAN_ID": "number", "MEMBER_CODE": "varchar", "LOANED_ON": "timestamp"}


class ProgrammingError(Exception):
    """What the connector raises for a name Snowflake does not know."""


class Account:
    """One table, ``SHOP.LIBRARY.LOANS``. A statement that names a column it does not have
    fails; any other gets ``answer``."""

    def __init__(self, columns: Sequence[str], answer: float = 1.0, names_fail: bool = False):
        self.columns = {name: COLUMNS.get(name.upper(), "varchar") for name in columns}
        self.answer = answer
        self.names_fail = names_fail
        self.statements: List[str] = []
        self.asked_for_names = 0

    def execute(self, sql: str, params: Optional[List[Any]] = None) -> List[Tuple[Any, ...]]:
        if "INFORMATION_SCHEMA.COLUMNS" in sql:
            assert params == ["LIBRARY", "LOANS"]
            self.asked_for_names += 1
            if self.names_fail:
                raise ProgrammingError("no access")
            return [(name, "TEXT", "YES", None) for name in self.columns]
        if "INFORMATION_SCHEMA.TABLES" in sql:
            return []
        self.statements.append(sql)
        tree = parse_one(sql, dialect="snowflake")
        schema = {
            "SHOP": {"LIBRARY": {"LOANS": {f'"{n}"': kind for n, kind in self.columns.items()}}}
        }
        try:
            made = qualify(tree, schema=schema, dialect="snowflake", validate_qualify_columns=True)
        except OptimizeError as exc:
            raise ProgrammingError(str(exc)) from None
        return [tuple(self.answer for _ in made.selects)]


def _provider(account: Account, monkeypatch: pytest.MonkeyPatch, version: str) -> Any:
    provider = SnowflakeValidationProvider({"account": "none", "user": "nobody"})
    provider.fluid_version = version

    @contextmanager
    def connect() -> Iterator[Account]:
        yield account

    monkeypatch.setattr(provider, "_connect", connect)
    return provider


def _expose(*names: str) -> Dict[str, Any]:
    kinds = {"loan_id": "bigint", "loaned_on": "timestamp", "member_code": "enum('M01','M02')"}
    return {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "location": {"database": "SHOP", "schema": "LIBRARY", "table": "LOANS"},
        },
        "contract": {
            "schema": [{"name": n, "type": kinds.get(n.lower(), "string")} for n in names]
        },
    }


WRITTEN = ("loan_id", "member_code", "loaned_on")
RULES: Dict[str, Dict[str, Any]] = {
    "completeness": {"type": "completeness", "selector": "loan_id", "threshold": 1.0},
    "completeness of two": {"type": "completeness", "selector": "loan_id, member_code"},
    "uniqueness": {"type": "uniqueness", "selector": "loan_id", "threshold": 1.0},
    "a key of two": {"type": "uniqueness", "selector": "loan_id,member_code"},
    "allowed values": {
        "type": "valid_values",
        "selector": "member_code",
        "description": "member_code valid values: M01, M02.",
    },
    "freshness": {"type": "freshness", "selector": "loaned_on", "window": "P1D"},
    "a limit": {
        "type": "anomaly_detection",
        "selector": "loan_id",
        "operator": ">=",
        "threshold": 1,
    },
    "number of rows": {"type": "anomaly_detection", "selector": "*", "threshold": 1},
}


@pytest.mark.parametrize("version", ["0.7.6", "0.8.0-preview.1"])
@pytest.mark.parametrize("name", RULES)
def test_a_rule_finds_the_column_that_apply_created(name, version, monkeypatch) -> None:
    account = Account(tuple(COLUMNS))
    provider = _provider(account, monkeypatch, version)

    issues = provider.run_quality_checks(_expose(*WRITTEN), [{"id": "r", **RULES[name]}])

    assert account.statements, "the rule asked nothing"
    assert not [issue for issue in issues if "not executed" in issue.message], account.statements


@pytest.mark.parametrize(
    "stored",
    [("loan_id", "member_code"), ("LOAN_ID", "loan_id"), ("Loan_Id", "LOAN_id")],
    ids=["stored-as-written", "both-spellings", "neither-of-two"],
)
def test_the_table_is_read_as_it_is(stored, monkeypatch) -> None:
    """A column that has the contract's spelling is the one, and of two others none is."""
    account = Account(stored)
    provider = _provider(account, monkeypatch, "0.7.6")

    provider.run_quality_checks(_expose("loan_id"), [{"id": "r", **RULES["uniqueness"]}])

    assert account.statements
    assert all(sql.endswith('FROM "SHOP"."LIBRARY"."LOANS"') for sql in account.statements)


def test_the_one_column_that_differs_in_case_is_found(monkeypatch) -> None:
    account = Account(("Loan_Id",))
    provider = _provider(account, monkeypatch, "0.7.6")

    issues = provider.run_quality_checks(_expose("loan_id"), [{"id": "r", **RULES["uniqueness"]}])

    assert issues == [] and '"Loan_Id" AS "loan_id"' in account.statements[0]


def test_a_name_that_is_no_identifier_reaches_no_statement(monkeypatch) -> None:
    account = Account(('LOAN" ID', "LOAN_ID"))
    provider = _provider(account, monkeypatch, "0.7.6")
    rule = {"id": "r", "type": "uniqueness", "selector": 'loan" id'}

    issues = provider.run_quality_checks(_expose('loan" id', "loan_id"), [rule])

    assert account.statements == [] and len(issues) == 1


def test_a_rule_still_reports_when_the_names_cannot_be_read(monkeypatch) -> None:
    account = Account(tuple(COLUMNS), names_fail=True)
    provider = _provider(account, monkeypatch, "0.7.6")

    issues = provider.run_quality_checks(_expose(*WRITTEN), [{"id": "r", **RULES["uniqueness"]}])

    assert len(issues) == 1 and "ProgrammingError" in issues[0].message


def test_the_names_are_read_once(monkeypatch) -> None:
    account = Account(tuple(COLUMNS))
    provider = _provider(account, monkeypatch, "0.7.6")

    assert provider.get_resource_schema(_expose(*WRITTEN)) is not None
    provider.run_quality_checks(_expose(*WRITTEN), [{"id": "r", **RULES["uniqueness"]}])

    assert account.asked_for_names == 1
