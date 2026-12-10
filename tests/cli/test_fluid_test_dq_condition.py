# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` on dq rules of ``type: condition``: judged on local DuckDB through one view per
file expose (the real ``test`` command, with passing and failing data), on BigQuery and Databricks
through the tables the bindings name (fake-backed), and as not executed, at each rule's own
severity, wherever it cannot be judged (Snowflake, AWS, ``--engine soda``). The typed dq engine
never reads a condition, so a rule is never reported twice or as an unknown type."""

from __future__ import annotations

import json
import types
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import contract_validation  # noqa: E402
from fluid_build.cli import main as cli_main  # noqa: E402
from fluid_build.cli.contract_validation import ContractValidator  # noqa: E402
from fluid_build.providers.bigquery_validation import BigQueryValidationProvider  # noqa: E402
from fluid_build.providers.databricks_validation import DatabricksValidationProvider  # noqa: E402
from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402
from tests.data_rules._condition_support import (  # noqa: E402
    BOOKINGS,
    ONE_CURRENT,
    OVERLAP,
    REFUND,
    ROOMS,
    VERSIONS,
    library,
    rules_of,
)

pytestmark = pytest.mark.unit


def _write_data(
    directory: Path,
    bookings: List[tuple],
    versions: List[tuple],
    rooms: List[tuple] = (),
    flags: List[Any] = (),
    undeclared: str = "",
) -> None:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE room_bookings (booking_id VARCHAR, room_id VARCHAR, booked_from TIMESTAMP, "
        "booked_to TIMESTAMP, status VARCHAR, booked_minutes INTEGER, refunded_minutes INTEGER, "
        "refund_class VARCHAR, fee DECIMAL(10,2), ratio DOUBLE, attendee_ok BOOLEAN, day DATE, "
        'notes VARCHAR, "Net Fee" DECIMAL(10,2))'
    )
    for row in bookings:
        con.execute(
            "INSERT INTO room_bookings (booking_id, room_id, booked_from, booked_to, status, "
            "booked_minutes, refunded_minutes, refund_class) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            list(row),
        )
    if undeclared:  # a physical column the contract does not declare, all NULL
        con.execute(f'ALTER TABLE room_bookings ADD COLUMN "{undeclared}" TIMESTAMP')
    for row, flag in zip(bookings, flags, strict=False):
        con.execute("UPDATE room_bookings SET attendee_ok = ? WHERE booking_id = ?", [flag, row[0]])
    con.execute(
        "CREATE TABLE document_versions (doc_key VARCHAR, status VARCHAR, is_current BOOLEAN, "
        "version_no INTEGER)"
    )
    for row in versions:
        con.execute("INSERT INTO document_versions VALUES (?, ?, ?, ?)", list(row))
    con.execute("CREATE TABLE rooms (room_id VARCHAR, capacity INTEGER)")
    for row in rooms:
        con.execute("INSERT INTO rooms VALUES (?, ?)", list(row))
    for table in ("room_bookings", "document_versions", "rooms"):
        con.execute(f"COPY {table} TO '{directory / (table + '.parquet')}' (FORMAT PARQUET)")
    con.close()


def _booking(n: int, start: int, end: int, room: str = "ra", refunded: int = 0) -> tuple:
    return (
        f"b{n}",
        room,
        datetime(2026, 3, 1, start),
        datetime(2026, 3, 1, end),
        "ACTIVE",
        60,
        refunded,
        "NONE",
    )


PASSING = [_booking(1, 9, 10), _booking(2, 10, 11), _booking(3, 12, 13, room="rb")]
FAILING = [_booking(1, 9, 12), _booking(2, 10, 11), _booking(3, 11, 13, refunded=5)]
VERSIONS_OK = [("d1", "APPROVED", True, 2), ("d1", "APPROVED", False, 1), ("d2", "DRAFT", True, 1)]
VERSIONS_BAD = [("d1", "APPROVED", True, 2), ("d1", "APPROVED", True, 1)]


def _validate(tmp_path: Path, contract: Dict[str, Any], **kwargs: Any):
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return ContractValidator(path, use_cache=False, track_history=False, **kwargs).validate()


def _conditions(report) -> Dict[str, Any]:
    return {c.rule_id: c for c in report.checks if c.rule_type == "condition"}


# -- local DuckDB -----------------------------------------------------------------------------


def test_the_three_rules_pass_on_good_data_and_say_how_many_rows_satisfy_them(
    tmp_path: Path,
) -> None:
    _write_data(tmp_path, PASSING, VERSIONS_OK)
    report = _validate(tmp_path, library())
    checks = _conditions(report)
    assert set(checks) == {OVERLAP["id"], REFUND["id"], ONE_CURRENT["id"]}
    assert all(c.passed for c in checks.values()), [c.message for c in checks.values()]
    overlap = checks[OVERLAP["id"]]
    assert overlap.actual == "3 of 3 covered row(s) satisfy it"
    assert overlap.message == (
        "Condition rule 'bookings_do_not_overlap' on 'room_bookings' holds: 3 of 3 covered "
        "row(s) satisfy it, within its band"
    )
    assert overlap.expose_id == BOOKINGS and overlap.severity == "error"
    assert overlap.expected == "the share of covered rows that satisfy it must be at least 100%"
    assert checks[ONE_CURRENT["id"]].actual == "1 of 1 covered row(s) satisfy it"
    assert report.is_valid() is True


def test_bad_data_fails_the_rules_with_the_counts(tmp_path: Path) -> None:
    _write_data(tmp_path, FAILING, VERSIONS_BAD)
    report = _validate(tmp_path, library())
    checks = _conditions(report)
    overlap = checks[OVERLAP["id"]]
    assert overlap.passed is False and overlap.actual == "1 of 3 covered row(s) satisfy it"
    assert overlap.message.endswith("outside its band")
    assert checks[REFUND["id"]].actual == "2 of 3 covered row(s) satisfy it"
    assert checks[ONE_CURRENT["id"]].actual == "0 of 2 covered row(s) satisfy it"
    assert report.is_valid() is False
    issue_paths = {i.path for i in report.issues if i.category == "quality"}
    assert "contract.dq.rules.bookings_do_not_overlap" in issue_paths


def test_rows_tied_on_the_first_order_column_are_judged_by_the_second_in_the_real_command(
    tmp_path: Path,
) -> None:
    """The real ``test`` path on parquet, with the tied rows in the reverse of the order the
    rule sorts them in: the second ``orderBy`` column puts them in order, not the file."""
    rule = {
        "id": "ends_follow_starts",
        "type": "condition",
        "severity": "error",
        "group": {
            "by": ["room_id"],
            "orderBy": ["booked_from", "booked_to"],
            "summaries": {
                "latest_end": {"function": "max", "column": "booked_to", "rows": "before"}
            },
        },
        "check": "latest_end IS NULL OR booked_to >= latest_end",
    }
    tied = [_booking(1, 9, 12), _booking(2, 9, 11), _booking(3, 9, 10)]
    for rows in (tied, list(reversed(tied))):
        _write_data(tmp_path, rows, VERSIONS_OK)
        report = _validate(tmp_path, library(rules={BOOKINGS: [dict(rule)]}))
        check = _conditions(report)["ends_follow_starts"]
        assert check.passed is True, check.message
        assert check.actual == "3 of 3 covered row(s) satisfy it"


def test_a_rule_that_covers_nothing_says_it_holds_vacuously(tmp_path: Path) -> None:
    _write_data(tmp_path, PASSING, [])
    report = _validate(tmp_path, library())
    check = _conditions(report)[ONE_CURRENT["id"]]
    assert check.passed is True
    assert "holds vacuously: no row was covered" in check.message
    assert "holds vacuously: no row was covered" in check.actual


@pytest.mark.parametrize("undeclared", ["earlier_end", "EARLIER_END"])
def test_an_undeclared_column_named_like_a_summary_does_not_change_the_verdict(
    tmp_path: Path, undeclared: str
) -> None:
    _write_data(tmp_path, FAILING, VERSIONS_OK, undeclared=undeclared)
    checks = _conditions(_validate(tmp_path, library()))
    overlap = checks[OVERLAP["id"]]
    assert overlap.actual == "1 of 3 covered row(s) satisfy it"
    assert overlap.passed is False


@pytest.mark.parametrize(
    "check",
    ["attendee_ok", "booked_minutes >= refunded_minutes"],
    ids=["a boolean column", "a comparison of a nullable column"],
)
def test_a_check_that_is_null_for_a_row_does_not_satisfy_it(tmp_path: Path, check: str) -> None:
    # TRUE, NULL and FALSE for each check: the second row's flag and refunded_minutes are NULL
    rows = [
        _booking(1, 9, 10, refunded=10),
        _booking(2, 10, 11, refunded=None),
        _booking(3, 12, 13, refunded=100),
    ]
    _write_data(tmp_path, rows, [], flags=[True, None, False])
    contract = library(rules={BOOKINGS: [{**REFUND, "check": check}]})
    check_row = _conditions(_validate(tmp_path, contract))[REFUND["id"]]
    assert check_row.actual == "1 of 3 covered row(s) satisfy it"
    assert check_row.passed is False
    assert check_row.message.endswith("outside its band")


@pytest.mark.parametrize(
    ("severity", "valid"),
    [("info", True), ("warn", True), ("error", False), ("critical", False)],
)
def test_a_failing_rule_fails_the_run_only_at_a_blocking_severity(
    tmp_path: Path, severity: str, valid: bool
) -> None:
    _write_data(tmp_path, PASSING, VERSIONS_BAD)
    contract = library()
    rules_of(contract, VERSIONS)[0]["severity"] = severity
    report = _validate(tmp_path, contract)
    check = _conditions(report)[ONE_CURRENT["id"]]
    assert check.passed is False and check.severity == severity
    assert report.is_valid() is valid


def test_a_condition_is_reported_once_and_never_as_an_unknown_type(tmp_path: Path) -> None:
    _write_data(tmp_path, PASSING, VERSIONS_OK)
    contract = library()
    rules_of(contract).append(
        {"id": "ids_set", "type": "completeness", "severity": "warn", "selector": "booking_id"}
    )
    report = _validate(tmp_path, contract)
    rows = [c for c in report.checks if c.rule_id in (OVERLAP["id"], REFUND["id"], "ids_set")]
    assert sorted((c.rule_id, c.rule_type) for c in rows) == [
        ("bookings_do_not_overlap", "condition"),
        ("ids_set", "completeness"),
        ("refund_within_booking", "condition"),
    ]
    assert not any("Unknown DQ rule type" in i.message for i in report.issues)
    assert not any("not executed" in (i.message or "") for i in report.issues)


def test_the_check_count_has_one_row_per_rule(tmp_path: Path) -> None:
    _write_data(tmp_path, PASSING, VERSIONS_OK)
    report = _validate(tmp_path, library())
    quality = [c for c in report.checks if c.category == "quality"]
    assert len(quality) == 3
    assert report.checks_passed == 3 and report.checks_failed == 0


def test_the_declared_rule_count_counts_a_condition_once(tmp_path: Path) -> None:
    _write_data(tmp_path, PASSING, VERSIONS_OK)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(library()), encoding="utf-8")
    validator = ContractValidator(path, use_cache=False, track_history=False)
    validator.contract = library()
    assert validator._declared_dq_rule_count() == 3


def test_the_real_test_command_prints_the_json_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _write_data(tmp_path, FAILING, VERSIONS_OK)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(library()), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    try:
        code = cli_main(["test", "contract.fluid.yaml", "--output", "json"])
    except SystemExit as stopped:
        code = stopped.code
    assert code == 1
    document = json.loads(capsys.readouterr().out)
    rows = {c["rule_id"]: c for c in document["checks"] if c.get("rule_type") == "condition"}
    assert set(rows) == {OVERLAP["id"], REFUND["id"], ONE_CURRENT["id"]}
    assert rows[OVERLAP["id"]]["actual"] == "1 of 3 covered row(s) satisfy it"
    assert rows[OVERLAP["id"]]["passed"] is False
    assert rows[ONE_CURRENT["id"]]["passed"] is True


def test_the_real_test_command_passes_on_good_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _write_data(tmp_path, PASSING, VERSIONS_OK)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(library()), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    try:
        code = cli_main(["test", "contract.fluid.yaml", "--output", "json"])
    except SystemExit as stopped:
        code = stopped.code
    assert code in (0, None)
    document = json.loads(capsys.readouterr().out)
    rows = [c for c in document["checks"] if c.get("rule_type") == "condition"]
    assert len(rows) == 3 and all(r["passed"] for r in rows)


def test_a_threshold_lets_a_share_of_rows_violate(tmp_path: Path) -> None:
    _write_data(tmp_path, FAILING, VERSIONS_OK)
    contract = library()
    rules_of(contract)[1].update(threshold=0.6)  # two of three rows satisfy the refund rule
    check = _conditions(_validate(tmp_path, contract))[REFUND["id"]]
    assert check.passed is True
    assert check.expected == "the share of covered rows that satisfy it must be at least 60%"


def test_the_view_connection_reads_only_the_declared_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers import quality_invariants as qi

    _write_data(tmp_path, PASSING, VERSIONS_OK)
    seen: Dict[str, Any] = {}

    def spy(connection: Any, contract: Any, *, dialect: str, table_of: Any) -> List[Any]:
        with pytest.raises(Exception):
            connection.execute("SELECT * FROM read_text('/etc/hosts')")
        seen["table_of"] = dict(table_of)
        return []

    monkeypatch.setattr(qi, "judge", spy)
    LocalValidationProvider({"base_dir": str(tmp_path)}).run_invariants(library())
    assert set(seen["table_of"]) == {BOOKINGS, VERSIONS, ROOMS}


def test_a_missing_file_lists_the_rules_that_read_it_as_not_executed(tmp_path: Path) -> None:
    _write_data(tmp_path, PASSING, VERSIONS_OK)
    (tmp_path / "document_versions.parquet").unlink()
    checks = _conditions(_validate(tmp_path, library()))
    assert checks[ONE_CURRENT["id"]].actual == "not executed"
    assert "no table of this run" in checks[ONE_CURRENT["id"]].message
    assert checks[OVERLAP["id"]].passed is True


# -- held, listed and unsupported platforms --------------------------------------------------


def test_snowflake_lists_every_condition_not_executed_at_its_own_severity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(contract_validation, "SNOWFLAKE_VALIDATION_AVAILABLE", False)
    contract = library("snowflake")
    rules_of(contract)[1]["severity"] = "warn"
    checks = _conditions(_validate(tmp_path, contract))
    assert set(checks) == {OVERLAP["id"], REFUND["id"], ONE_CURRENT["id"]}
    assert all(c.passed is False and c.actual == "not executed" for c in checks.values())
    assert "on hold" in checks[OVERLAP["id"]].message
    assert checks[REFUND["id"]].severity == "warn" and checks[OVERLAP["id"]].severity == "error"
    assert checks[OVERLAP["id"]].message.startswith(
        "Condition rule 'bookings_do_not_overlap' on 'room_bookings' was not executed"
    )


class _AwsWithNoInvariantCheck:
    def __init__(self, config: Any) -> None:
        self.config = config

    def validate_connection(self) -> bool:
        return True

    def run_invariants(self, contract: Any) -> None:
        return None


def test_aws_lists_every_condition_not_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers import aws_validation

    monkeypatch.setattr(contract_validation, "AWS_VALIDATION_AVAILABLE", True)
    monkeypatch.setattr(aws_validation, "AWSValidationProvider", _AwsWithNoInvariantCheck)
    checks = _conditions(_validate(tmp_path, library("aws")))
    assert set(checks) == {OVERLAP["id"], REFUND["id"], ONE_CURRENT["id"]}
    assert all(c.passed is False and c.actual == "not executed" for c in checks.values())
    assert "does not judge them on aws" in checks[OVERLAP["id"]].message


def test_the_real_aws_provider_does_not_judge_conditions() -> None:
    from fluid_build.providers.validation_provider import ValidationProvider

    assert ValidationProvider.run_invariants(object(), library("aws")) is None  # type: ignore[arg-type]


def test_the_soda_engine_lists_each_condition_as_not_mapped_once() -> None:
    from fluid_build.cli import test as test_cmd
    from fluid_build.exporters.sodacl import render_sodacl_document

    contract = library()
    contract["exposes"][0]["contract"]["invariants"] = [
        {"id": "positive_minutes", "check": "booked_minutes > 0"}
    ]
    rendering = render_sodacl_document(contract)
    listed = [(u.expose, u.rule_id, u.rule_type) for u in rendering.unmapped]
    assert (BOOKINGS, OVERLAP["id"], "condition") in listed
    assert (BOOKINGS, REFUND["id"], "condition") in listed
    assert (VERSIONS, ONE_CURRENT["id"], "condition") in listed
    assert not rendering.mapped and rendering.emitted_checks == 0
    reason = next(u.reason for u in rendering.unmapped if u.rule_id == OVERLAP["id"])
    assert "SodaCL has no check" in reason
    invariants = test_cmd._invariant_rules_unmapped(contract)
    assert [u.rule_id for u in invariants] == ["positive_minutes"]


# -- BigQuery and Databricks, fake-backed ---------------------------------------------------------


class _Row:
    def __init__(self, *values: Any) -> None:
        self._values = values

    def values(self) -> tuple:
        return self._values


class _Job:
    def __init__(self, rows: List[_Row]) -> None:
        self._rows = rows

    def result(self, timeout: Any = None) -> List[_Row]:
        return self._rows


class _BigQueryClient:
    def __init__(self) -> None:
        self.queries: List[str] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        self.queries.append(sql)
        return _Job([_Row(3, 2, 0)])


def test_bigquery_judges_the_conditions_through_the_bound_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.providers import bigquery_validation as module

    stub = types.SimpleNamespace(QueryJobConfig=lambda **kw: types.SimpleNamespace(**kw))
    monkeypatch.setattr(module, "bigquery", stub, raising=False)
    provider = BigQueryValidationProvider({"project_id": "study-demo-001"})
    client = _BigQueryClient()
    provider._client = client
    results = provider.run_invariants(library("gcp"))
    by_id = {r.rule_id: r for r in results}
    assert set(by_id) == {OVERLAP["id"], REFUND["id"], ONE_CURRENT["id"]}
    overlap = by_id[OVERLAP["id"]]
    assert overlap.rule_type == "condition" and overlap.passed is False
    assert overlap.actual == "1 of 3 covered row(s) satisfy it"
    sql = next(q for q in client.queries if "earlier_end" in q)
    assert "`study-demo-001`.`rooms_ds`.`room_bookings`" in sql
    assert "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING" in sql and " FILTER " not in sql


class _Api:
    def __init__(self) -> None:
        self.statements: List[str] = []

    def do(self, method: str, path: str, query: Any = None, body: Any = None, **kw: Any) -> Any:
        self.statements.append(body["statement"])
        columns = [{"name": n, "type_name": "LONG"} for n in ("c", "v", "h")]
        return {
            "statement_id": "s",
            "status": {"state": "SUCCEEDED"},
            "manifest": {"schema": {"columns": columns}},
            "result": {"data_array": [["0", "0", "1"]]},
        }


def test_databricks_judges_the_conditions_through_the_bound_tables() -> None:
    api = _Api()
    provider = DatabricksValidationProvider(
        {"client_factory": lambda: types.SimpleNamespace(api_client=api), "warehouse_id": "w"}
    )
    by_id = {r.rule_id: r for r in provider.run_invariants(library("databricks"))}
    assert by_id[ONE_CURRENT["id"]].passed is True
    assert "holds vacuously" in by_id[ONE_CURRENT["id"]].message
    sql = next(s for s in api.statements if "approved_current" in s)
    assert "`main`.`rooms_ds`.`document_versions`" in sql and "OVER (PARTITION BY" in sql
