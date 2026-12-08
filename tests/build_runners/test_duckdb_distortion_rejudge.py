# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Landings that distort: a copy kept elsewhere, a dead-letter row, a rule that reads another
expose, and a shifted date at the edge of the range."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, List

import pytest

pytest.importorskip("duckdb")

from tests.build_runners import test_duckdb_distortion_fix_round as T  # noqa: E402

pytestmark = pytest.mark.unit

SECRET = T.SECRET


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv(T._keys.DEFAULT_SECRET_ENV, SECRET)


class TestCopiesThatDoNotMove:
    def test_a_shared_column_copy_of_an_unmoved_original_refuses_before_a_write(self, tmp_path):
        rows = [(1, 7, dt.date(2024, 1, 5), dt.date(2020, 3, 1))]
        source = T._table(
            tmp_path,
            "loan_id INTEGER, member_id INTEGER, borrowed_on DATE, member_joined DATE",
            rows,
        )
        loans_schema = [
            {"name": "loan_id", "type": "INTEGER"},
            {"name": "member_id", "type": "INTEGER"},
            {"name": "borrowed_on", "type": "DATE"},
            {"name": "member_joined", "type": "DATE"},
        ]
        loans = T._expose("loans", loans_schema, [{"column": "borrowed_on", "strategy": "shift"}])
        loans["semantics"] = {
            "relationships": [
                {
                    "name": "member",
                    "to": "members",
                    "fromColumns": ["member_id"],
                    "toColumns": ["member_id"],
                    "cardinality": "many_to_one",
                    "sharedColumns": ["member_joined"],
                }
            ]
        }
        members = T._expose(
            "members",
            [{"name": "member_id", "type": "INTEGER"}, {"name": "member_joined", "type": "DATE"}],
            [],
        )
        rc, record = T._run(tmp_path, T._contract(source, [loans, members]))
        assert rc != 0
        assert "members.member_joined" in T._run_text(record)
        assert T._landed(tmp_path) == []


class TestDeadLetterRowRefusesBeforeAnyWrite:
    def test_a_row_that_cannot_be_distorted_leaves_no_file_of_the_good_rows(self, tmp_path):
        rows = [(1, "fiction", 7), (2, "garden", 3), (3, "unlisted", None)]
        contract = T.TestNoLostRowAndNoEngineText()._gated(tmp_path, rows)
        rc, record = T._run(tmp_path, contract)
        assert rc != 0
        assert T._landed(tmp_path) == []
        assert not list((tmp_path / "out").rglob("*.parquet"))
        assert "unlisted" not in T._run_text(record)


def _account_world(
    tmp_path: Path,
    invariants,
    landed: str,
    amount_type: str = "DECIMAL(10,2)",
    paid_type: str = "DATE",
):
    from decimal import Decimal

    accounts = T._table(
        tmp_path,
        "account_id INTEGER, joined_on DATE, credit DECIMAL(10,2)",
        [(1, dt.date(2024, 1, 1), Decimal("100.00"))],
        "account",
    )
    dues = T._table(
        tmp_path,
        f"dues_id INTEGER, account_id INTEGER, paid_on {paid_type}, amount {amount_type}",
        [(1, 1, dt.date(2024, 1, 10), Decimal("110.00"))],
        "dues",
    )
    account = T._expose(
        "account",
        [
            {"name": "account_id", "type": "INTEGER"},
            {"name": "joined_on", "type": "DATE"},
            {"name": "credit", "type": "DECIMAL(10,2)"},
        ],
        [
            {"column": "credit", "strategy": "scale"},
            {"column": "joined_on", "strategy": "shift"},
        ],
    )
    due = T._expose(
        "dues",
        [
            {"name": "dues_id", "type": "INTEGER"},
            {"name": "account_id", "type": "INTEGER"},
            {"name": "paid_on", "type": paid_type},
            {"name": "amount", "type": amount_type},
        ],
        [{"column": "amount", "strategy": "scale"}, {"column": "paid_on", "strategy": "shift"}],
        invariants,
    )
    due["semantics"] = {
        "relationships": [
            {
                "name": "account",
                "to": "account",
                "fromColumns": ["account_id"],
                "toColumns": ["account_id"],
                "cardinality": "many_to_one",
            }
        ]
    }
    source = {"account": accounts, "dues": dues}[landed]
    return T._contract(source, [account, due], stream=landed, output=landed)


class TestRuleThatReadsAnotherExpose:
    @pytest.mark.parametrize("landed", ["account", "dues"])
    def test_a_literal_across_exposes_refuses_before_a_write(self, tmp_path, landed):
        invariants = [{"id": "slack_within_credit", "check": "amount <= account.credit + 10"}]
        contract = _account_world(tmp_path, invariants, landed)
        rc, record = T._run(tmp_path, contract)
        assert rc != 0
        text = T._run_text(record)
        assert "slack_within_credit" in text and "fluid mask" in text
        assert T._landed(tmp_path, landed) == []

    @pytest.mark.parametrize("landed", ["account", "dues"])
    @pytest.mark.parametrize(
        "check",
        [
            "paid_on <= ADD_MONTHS(account.joined_on, 1)",
            "DAYS_BETWEEN(account.joined_on, paid_on) <= amount + 10",
            "DAYS_BETWEEN(account.joined_on, paid_on) <= amount",
            "amount <= 2 / account.credit",
            "ROUND(amount, 0) <= account.credit",
        ],
    )
    def test_a_rule_that_is_not_a_plain_column_comparison_refuses(self, tmp_path, landed, check):
        contract = _account_world(tmp_path, [{"id": "kept_rule", "check": check}], landed)
        rc, record = T._run(tmp_path, contract)
        assert rc != 0
        text = T._run_text(record)
        assert "kept_rule" in text and "fluid mask" in text
        assert T._landed(tmp_path, landed) == []

    def test_a_plain_comparison_in_one_family_still_lands(self, tmp_path):
        invariants = [
            {"id": "paid_after_joining", "check": "paid_on >= account.joined_on"},
            {"id": "within_credit", "check": "amount <= account.credit"},
        ]
        contract = _account_world(tmp_path, invariants, "dues")
        rc, record = T._run(tmp_path, contract)
        assert rc == 0, T._run_text(record)
        assert len(T._landed(tmp_path, "dues")) == 1


class TestBareComparisonsUnderScale:
    @pytest.mark.parametrize("landed", ["account", "dues"])
    @pytest.mark.parametrize(
        "check",
        [
            "amount < account.credit",
            "amount > account.credit",
            "amount <> account.credit",
            "NOT (amount = account.credit)",
            "NOT (amount <= account.credit)",
            "amount <= account.credit AND NOT (amount > account.credit)",
        ],
    )
    def test_a_comparison_that_rounding_can_break_refuses(self, tmp_path, landed, check):
        contract = _account_world(tmp_path, [{"id": "bare_rule", "check": check}], landed)
        rc, record = T._run(tmp_path, contract)
        assert rc != 0
        assert "bare_rule" in T._run_text(record)
        assert T._landed(tmp_path, landed) == []

    @pytest.mark.parametrize("landed", ["account", "dues"])
    def test_columns_of_another_declared_type_refuse(self, tmp_path, landed):
        invariants = [{"id": "bare_rule", "check": "amount <= account.credit"}]
        contract = _account_world(tmp_path, invariants, landed, amount_type="DECIMAL(12,4)")
        rc, record = T._run(tmp_path, contract)
        assert rc != 0
        assert "bare_rule" in T._run_text(record)
        assert T._landed(tmp_path, landed) == []

    @pytest.mark.parametrize("check", ["amount <= account.credit", "amount >= account.credit"])
    def test_a_loose_bound_and_an_equality_of_one_type_still_land(self, tmp_path, check):
        contract = _account_world(tmp_path, [{"id": "ok_rule", "check": check}], "dues")
        rc, record = T._run(tmp_path, contract)
        assert rc == 0, T._run_text(record)

    def test_an_equality_of_one_type_still_lands(self, tmp_path):
        contract = _account_world(
            tmp_path, [{"id": "ok_rule", "check": "amount = account.credit"}], "dues"
        )
        rc, record = T._run(tmp_path, contract)
        assert rc == 0, T._run_text(record)

    @pytest.mark.parametrize(
        "check",
        [
            "paid_on < account.joined_on",
            "paid_on <> account.joined_on",
            "NOT (paid_on < account.joined_on)",
        ],
    )
    def test_a_shifted_date_keeps_every_comparison_and_a_not(self, tmp_path, check):
        contract = _account_world(tmp_path, [{"id": "date_rule", "check": check}], "dues")
        rc, record = T._run(tmp_path, contract)
        assert rc == 0, T._run_text(record)

    def test_a_zoned_timestamp_in_a_shifted_family_refuses(self, tmp_path):
        landed = "dues"
        invariants = [{"id": "zoned_rule", "check": "paid_on >= account.joined_on"}]
        contract = _account_world(
            tmp_path, invariants, landed, paid_type="TIMESTAMP WITH TIME ZONE"
        )
        rc, record = T._run(tmp_path, contract)
        assert rc != 0
        assert "time zone" in T._run_text(record)
        assert T._landed(tmp_path, landed) == []


#: The record fields that can carry text the engine echoed: the run's and each stream's error.
_ECHO_FIELDS = frozenset({"error", "message", "reason", "detail", "value", "values"})


def _echoed_text(record: Any) -> str:
    """Every string under an error or value field of a run record, and nothing else.

    A float duration or an ISO timestamp can hold any digits (``0.05164361000061035`` holds
    ``10000``), so a check that no refused value is echoed reads these fields, not the whole
    record as text."""
    found: List[str] = []

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for name, child in node.items():
                walk(child, str(name))
        elif isinstance(node, (list, tuple)):
            for child in node:
                walk(child, key)
        elif isinstance(node, str) and key in _ECHO_FIELDS:
            found.append(node)

    walk(record)
    return "\n".join(found)


class TestTheEchoCheckReadsErrorFieldsOnly:
    RECORD = {
        "state": "failed",
        "started_at": "2026-12-08T10:09:59.999912+00:00",
        "streams": [
            {
                "name": "loans",
                "duration_seconds": 0.05164361000061035,
                "error": "loans.borrowed_on: the shifted date is out of range",
            }
        ],
        "error": "stream 'loans': the shifted date is out of range",
    }

    def test_a_timing_field_holding_the_digits_is_not_an_echoed_value(self):
        assert "10000" in T._run_text(self.RECORD)  # what the whole-record check tripped on
        text = _echoed_text(self.RECORD)
        assert "loans.borrowed_on" in text and "out of range" in text
        assert "9999" not in text and "10000" not in text

    def test_a_value_echoed_in_an_error_is_still_found(self):
        record = {"streams": [{"error": "date 9999-12-31 shifted to 10000-01-04"}], "error": "x"}
        text = _echoed_text(record)
        assert "9999" in text and "10000" in text

    def test_a_value_echoed_in_a_nested_value_field_is_still_found(self):
        record = {"facets": {"detail": ["row 3: 10000-01-04"]}}
        assert "10000" in _echoed_text(record)


class TestShiftedDateStaysInTheRepresentableRange:
    def _contract(self, tmp_path: Path, day: dt.date):
        source = T._table(
            tmp_path,
            "loan_id INTEGER, borrowed_on DATE",
            [(1, dt.date(2024, 1, 5)), (2, day)],
        )
        schema = [{"name": "loan_id", "type": "INTEGER"}, {"name": "borrowed_on", "type": "DATE"}]
        rules = [{"column": "borrowed_on", "strategy": "shift"}]
        return T._contract(source, [T._expose("loans", schema, rules)])

    def test_a_date_shifted_past_year_9999_refuses_and_names_the_column(
        self, tmp_path, monkeypatch
    ):
        # Only a forward shift leaves the range; about half of all secrets draw one.
        for n in range(64):
            secret = f"shift-candidate-{n:02d}-" + "0123456789abcdef" * 2
            monkeypatch.setenv(T._keys.DEFAULT_SECRET_ENV, secret)
            workspace = tmp_path / f"try{n:02d}"
            workspace.mkdir()
            rc, record = T._run(workspace, self._contract(workspace, dt.date(9999, 12, 31)))
            if rc != 0:
                break
        else:
            pytest.fail("no secret shifted the last date forward")
        tmp_path = workspace
        text = _echoed_text(record)
        assert "loans.borrowed_on" in text and "out of range" in text
        assert "9999" not in text and "10000" not in text
        assert T._landed(tmp_path) == []

    def test_a_refusal_after_many_rows_leaves_no_file_in_the_output_folder(
        self, tmp_path, monkeypatch
    ):
        # The bad date is the last of many rows, so the write is well under way when it refuses.
        for n in range(64):
            secret = f"shift-candidate-{n:02d}-" + "0123456789abcdef" * 2
            monkeypatch.setenv(T._keys.DEFAULT_SECRET_ENV, secret)
            workspace = tmp_path / f"try{n:02d}"
            workspace.mkdir()
            source = workspace / "loans.parquet"
            con = T.duckdb.connect()
            con.execute(
                "COPY (SELECT i::INTEGER AS loan_id, DATE '2024-01-05' AS borrowed_on "
                "FROM range(300000) t(i) UNION ALL SELECT 300000, DATE '9999-12-31' "
                f"ORDER BY loan_id) TO '{source}' (FORMAT parquet)"
            )
            con.close()
            schema = [
                {"name": "loan_id", "type": "INTEGER"},
                {"name": "borrowed_on", "type": "DATE"},
            ]
            rules = [{"column": "borrowed_on", "strategy": "shift"}]
            contract = T._contract(source, [T._expose("loans", schema, rules)])
            rc, record = T._run(workspace, contract)
            if rc != 0:
                break
        else:
            pytest.fail("no secret shifted the last date forward")
        text = _echoed_text(record)
        assert "loans.borrowed_on" in text and "out of range" in text
        assert "9999" not in text and "10000" not in text
        left = [p for p in (workspace / "out").rglob("*") if p.is_file()]
        assert left == []

    def test_an_ordinary_date_lands(self, tmp_path):
        rc, record = T._run(tmp_path, self._contract(tmp_path, dt.date(2023, 6, 1)))
        assert rc == 0, T._run_text(record)


class _PartialWriter:
    """An engine that, like DuckDB before 2.0, leaves the half-written file behind on error."""

    def execute(self, sql: str):
        target = sql.split("TO '", 1)[1].split("'", 1)[0]
        Path(target).write_bytes(b"PAR1 truncated")
        raise RuntimeError("the shifted date is out of range")


class TestAFailedWriteLeavesNoFile:
    def test_a_mid_write_failure_leaves_neither_the_target_nor_a_temp(self, tmp_path):
        from fluid_build.build_runners.duckdb.runner import _copy_to_file_atomically

        target = tmp_path / "out" / "loans.parquet"
        target.parent.mkdir()
        with pytest.raises(RuntimeError):
            _copy_to_file_atomically(_PartialWriter(), str(target), "parquet", "SELECT 1")
        assert list(target.parent.rglob("*")) == []

    def test_a_mid_write_failure_keeps_the_previous_file_as_it_was(self, tmp_path):
        from fluid_build.build_runners.duckdb.runner import _copy_to_file_atomically

        target = tmp_path / "loans.parquet"
        target.write_bytes(b"previous")
        with pytest.raises(RuntimeError):
            _copy_to_file_atomically(_PartialWriter(), str(target), "parquet", "SELECT 1")
        assert target.read_bytes() == b"previous"
        assert [p.name for p in tmp_path.iterdir()] == ["loans.parquet"]
