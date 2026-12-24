# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The SQL stages template describes what it runs: inline SQL, no file nothing reads."""

from __future__ import annotations

from pathlib import Path

TEMPLATE = (
    Path(__file__).resolve().parent.parent / "fluid_build" / "templates" / "external-sql-files"
)


class TestSqlStagesTemplate:
    def test_no_sql_file_ships_that_the_contract_does_not_read(self) -> None:
        contract = (TEMPLATE / "contract.fluid.yaml").read_text(encoding="utf-8")
        unread = [
            path.name for path in TEMPLATE.rglob("*.sql") if path.name not in contract
        ]
        assert not unread

    def test_the_readme_teaches_no_key_the_schema_lacks(self) -> None:
        readme = (TEMPLATE / "README.md").read_text(encoding="utf-8")
        assert "sql_file" not in readme
        assert "{{ ref(" not in readme
