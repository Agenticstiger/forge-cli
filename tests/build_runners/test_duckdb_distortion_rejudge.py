# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Landings that distort: a copy kept elsewhere, a dead-letter row, a rule that reads another
expose, and a shifted date at the edge of the range."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from tests.build_runners import test_duckdb_distortion_fix_round as T  # noqa: E402

pytestmark = pytest.mark.unit

SECRET = T.SECRET
_secret = T._secret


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
