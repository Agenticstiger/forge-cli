# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A selector that names no column of a FLUID 0.8.0 contract: an expression, or a column the
output does not have. Its rule is not checked. A contract of 0.7 reads as it did."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.cli.contract_validation import ContractValidator  # noqa: E402
from fluid_build.engines.dbt import _test_mapping as tm  # noqa: E402
from fluid_build.exporters.sodacl import render_sodacl_document  # noqa: E402
from fluid_build.iac.providers.snowflake_quality import plan_quality  # noqa: E402
from fluid_build.providers.odcs.provider import OdcsProvider  # noqa: E402
from fluid_build.providers.opds.opds import OdpsProvider  # noqa: E402
from fluid_build.providers.quality_engine import execute_quality_checks  # noqa: E402
from fluid_build.util.dq_checks import read_rules, reading_of  # noqa: E402

pytestmark = pytest.mark.unit

NEW = "0.8.0-preview.1"
OLD = "0.7.7"

COLUMNS: List[Dict[str, Any]] = [
    {"name": "loan_id", "type": "string"},
    {"name": "member_code", "type": "enum('m1','m2')"},
    {"name": "fine", "type": "integer"},
    {"name": "returned_at", "type": "timestamp"},
]

#: What each type of rule needs beside its selector.
NEEDS: Dict[str, Dict[str, Any]] = {
    "completeness": {},
    "uniqueness": {},
    "valid_values": {},
    "accuracy": {"threshold": 0.9},
    "freshness": {"window": "PT6H"},
    "anomaly_detection": {"threshold": 1},
    "schema": {},
}

EXPRESSION = (
    "names 'lower(loan_id)', which is no column but an expression, and forge-cli does not read "
    "expressions there. Name the column alone, and write a condition over rows as an expression "
    "in contract.quality[]."
)
UNKNOWN = (
    "names the column 'nobody', which the output does not have. Name a column of contract.schema."
)


def _rule(kind: str, selector: str, **more: Any) -> Dict[str, Any]:
    needs = NEEDS[kind]
    return {"id": "r", "type": kind, "selector": selector, "severity": "error", **needs, **more}


def _run(rule: Dict[str, Any], version: str = NEW, columns: Any = COLUMNS) -> Any:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE loans (loan_id VARCHAR, member_code VARCHAR, fine INTEGER, "
        "returned_at TIMESTAMP)"
    )
    con.execute("INSERT INTO loans VALUES ('a', 'm1', 1, now()), ('b', 'm2', 2, now())")
    (result,) = execute_quality_checks(
        [rule],
        "loans",
        lambda sql: con.execute(sql).fetchall(),
        columns=columns,
        fluid_version=version,
    )
    return result


class TestASelectorThatNamesNoColumn:
    @pytest.mark.parametrize("kind", NEEDS)
    @pytest.mark.parametrize(
        "selector, why", [("lower(loan_id)", EXPRESSION), ("nobody", UNKNOWN)], ids=["expr", "name"]
    )
    def test_the_rule_is_not_checked(self, kind: str, selector: str, why: str) -> None:
        result = _run(_rule(kind, selector))
        assert result.not_checked and not result.passed
        assert result.message == f"Rule 'r' was not checked: it {why}"

    @pytest.mark.parametrize(
        "kind, selector, named",
        [
            ("completeness", "loan_id,nobody", "the column 'nobody'"),
            ("uniqueness", "loan_id, lower(member_code)", "'lower(member_code)', which is no"),
            ("valid_values", "member_code,nobody", "the column 'nobody'"),
            ("completeness", "round(fine, 2)", "'round(fine, 2)', which is no"),
            ("completeness", "loan_id IS NOT NULL", "'loan_id IS NOT NULL', which is no"),
            ("anomaly_detection", "count(*)", "'count(*)', which is no"),
        ],
    )
    def test_the_part_that_is_wrong_is_named(self, kind: str, selector: str, named: str) -> None:
        result = _run(_rule(kind, selector))
        assert result.not_checked and f"names {named}" in result.message

    def test_a_name_with_the_characters_of_a_column_name_is_a_name(self) -> None:
        columns = [*COLUMNS, {"name": "Late Fee", "type": "integer"}]
        result = _run(_rule("completeness", "Due Fee"), columns=columns)
        assert "names the column 'Due Fee'" in result.message

    @pytest.mark.parametrize(
        "kind, selector", [("completeness", "LOAN_ID"), ("valid_values", "Member_Code")]
    )
    def test_a_column_in_another_case_is_checked(self, kind: str, selector: str) -> None:
        result = _run(_rule(kind, selector))
        assert result.passed and not result.not_checked

    @pytest.mark.parametrize("columns", [None, []])
    def test_without_a_schema_nothing_is_known_about_columns(self, columns: Any) -> None:
        reading = reading_of(_rule("completeness", "nobody"), columns, NEW)
        assert reading is not None and reading.not_checked is None

    def test_a_star_stays_what_it_was(self) -> None:
        assert _run(_rule("anomaly_detection", "*")).passed
        assert "names no column" in _run(_rule("completeness", "*")).message

    @pytest.mark.parametrize("kind", ["completeness", "uniqueness", "freshness"])
    def test_an_older_contract_fails_as_before(self, kind: str) -> None:
        result = _run(_rule(kind, "lower(loan_id)"), version=OLD)
        assert not result.passed and not result.not_checked
        assert result.actual == "not executed"
        assert reading_of(_rule(kind, "nobody"), COLUMNS, OLD) is None


def _contract(rules: List[Dict[str, Any]], platform: str = "local", path: str = "p") -> Dict:
    location: Dict[str, Any] = {"path": path}
    if platform == "snowflake":
        location = {"database": "SHOP", "schema": "LIBRARY", "table": "LOANS"}
    binding: Dict[str, Any] = {"platform": platform, "location": location}
    if platform == "local":
        binding["format"] = "parquet"
    return {
        "fluidVersion": NEW,
        "kind": "DataProduct",
        "id": "bronze.library_loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": binding,
                "contract": {"schema": COLUMNS, "dq": {"rules": rules}},
            }
        ],
    }


class TestEveryWriterLeavesTheRuleOut:
    @pytest.mark.parametrize("kind", NEEDS)
    @pytest.mark.parametrize("selector", ["lower(loan_id)", "nobody"])
    def test_and_says_so(self, kind: str, selector: str) -> None:
        rules = [_rule(kind, selector)]
        found = tm.partition_rules(rules, schema_cols=COLUMNS, fluid_version=NEW)
        assert found == ({}, [])

        soda = render_sodacl_document(_contract(rules))
        assert soda.mapped == [] and [u.not_checked for u in soda.unmapped] == [True]

        read = read_rules(_contract(rules), _contract(rules)["exposes"])
        assert not read.checks and not read.refusals and len(read.not_checked) == 1

        (table,) = plan_quality(_contract(rules, "snowflake")).tables
        assert not table.associations and table.unmapped

        ((_, document),) = OdcsProvider().render_all_ports(_contract(rules))
        written = [
            check.get("id")
            for output in document["schema"]
            for node in [output, *output["properties"]]
            for check in node.get("quality", [])
        ]
        assert "r" not in written

        left_out: List[Dict[str, str]] = []
        quality = OdpsProvider(version="4.1")._extract_data_quality_info(_contract(rules), left_out)
        assert not quality and len(left_out) == 1


class TestTheCommands:
    """``fluid test``, the contract validation behind it, and ``fluid validate``."""

    RULES = [
        {**_rule(kind, selector), "id": f"{kind}_{n}"}
        for kind in NEEDS
        for n, selector in enumerate(["lower(loan_id)", "nobody"])
    ]

    @pytest.fixture
    def written(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.chdir(tmp_path)
        con = duckdb.connect()
        con.execute(
            f"COPY (SELECT 'a' AS loan_id, 'm1' AS member_code, 1 AS fine, "
            f"TIMESTAMP '2026-01-01' AS returned_at) TO '{tmp_path}/loans.parquet' (FORMAT PARQUET)"
        )
        path = tmp_path / "contract.fluid.yaml"
        contract = _contract(self.RULES, path="loans.parquet")
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        return path

    def test_every_rule_is_not_checked_and_the_run_passes(self, written: Path) -> None:
        report = ContractValidator(written, use_cache=False, track_history=False).validate()
        checks = [c for c in report.checks if c.category == "quality"]
        assert len(checks) == len(self.RULES)
        assert all(c.not_checked for c in checks), [c.message for c in checks if not c.not_checked]
        assert main(["test", str(written)]) == 0

    def test_validate_says_so(self, written: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["validate", str(written), "--offline", "--verbose"]) == 0
        said = " ".join(capsys.readouterr().out.split())
        assert "names 'lower(loan_id)', which is no column but an expression" in said
        assert "names the column 'nobody', which the output does not have" in said
