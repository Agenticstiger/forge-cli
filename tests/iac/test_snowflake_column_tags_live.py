# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: the column tags the emitter writes are on the columns Snowflake reports, and stay there.

Opt in with ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and the ``SNOWFLAKE_*`` sign-in variables
(``tests/iac/_live_snowflake.py``); the run skips itself without them. Every object is
named by the run's live prefix, so the sweep that closes the session finds what a failed
test leaves.
"""

from __future__ import annotations

import contextlib
import copy
import json
from typing import Any, Dict, List

import pytest

from fluid_build.attribution import keys
from fluid_build.cli._verify_snowflake_governance import _attribution_tags
from fluid_build.iac.providers import snowflake_tags

from .conftest import sf_rows

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "S1"
_MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}


def _columns() -> List[Dict[str, Any]]:
    return [
        {
            "name": "LOAN_ID",
            "type": "integer",
            "sensitivity": "pii",
            "labels": {"pii-kind": "id"},
            "tags": ["key", "ids"],
        },
        {"name": "BRANCH", "type": "string", "sensitivity": "internal"},
        {"name": "due date", "type": "date", "labels": {"pii-kind": "date"}},
        # A plain name with a lower case letter is written, and tagged, in upper case (PLAIN).
        {"name": "plain", "type": "string", "sensitivity": "internal"},
    ]


def _contract(database: str, fmt: str = "snowflake_table", **binding: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.columnlive",
        "name": "Library Loans",
        "version": "1.0.0",
        "domain": "lending",
        "metadata": {"layer": "Silver", "owner": {"team": "catalog-team"}},
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": fmt,
                    "location": {"database": database, "schema": _SCHEMA, "table": "LOANS"},
                    **binding,
                },
                "contract": {"schema": _columns()},
            }
        ],
    }


def _qualified(database: str) -> str:
    return f'"{database}"."{_SCHEMA}"."LOANS"'


def _live_column_tags(conn: Any, database: str) -> Dict[str, Dict[str, str]]:
    """``{column: {TAG: value}}`` set directly on the columns of the loans table (a column also
    reads the tags of its table, which Snowflake reports as inherited)."""
    rows = sf_rows(
        conn,
        "SELECT COLUMN_NAME, TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("
        f"\"{database}\".INFORMATION_SCHEMA.TAG_REFERENCES_ALL_COLUMNS('{_qualified(database)}', "
        "'table'))",
    )
    out: Dict[str, Dict[str, str]] = {}
    for column, tag, value, level in rows:
        if str(level).upper() == "COLUMN":  # the others are the table's, read through the column
            out.setdefault(str(column), {})[str(tag).upper()] = value
    return out


def _expected(contract: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    return snowflake_tags.expose_column_tags(contract, contract["exposes"][0])


def _summary(result: Any) -> Dict[str, int]:
    for line in (result.stdout or "").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("type") == "change_summary":
                return obj["changes"]
    return {}


def _planned(result: Any) -> List[tuple]:
    """``(resource type, action)`` of every change a plan makes."""
    found = []
    for line in (result.stdout or "").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("type") == "planned_change":
                change = obj["change"]
                found.append((change["resource"]["resource_type"], change["action"]))
    return found


def _why(result: Any) -> str:
    found = []
    for line in ((result.stdout or "") + "\n" + (result.stderr or "")).splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("@level") == "error":
                diagnostic = obj.get("diagnostic") or {}
                found.append(f"{diagnostic.get('summary')}: {diagnostic.get('detail')}")
    return " | ".join(found) or (result.stderr or "")[-400:]


def _apply(project: Any, contract: Dict[str, Any]) -> None:
    with keys.use_environment("prod"):
        project.apply_ok(contract)


def _reapply(project: Any, contract: Dict[str, Any]) -> Any:
    with keys.use_environment("prod"):
        project.emit(contract)
    plan = project.plan()
    assert plan.ok, _why(plan)
    applied = project.apply()
    assert applied.ok, _why(applied)
    return plan


def test_live_a_tagged_table_carries_the_column_tags_the_emitter_wrote(
    tofu_project, live_db, sf_connection
):
    contract = _contract(live_db)
    _apply(tofu_project, contract)
    with keys.use_environment("prod"):
        expected = _expected(contract)
    assert set(expected) == {"LOAN_ID", "BRANCH", "due date", "PLAIN"}
    assert _live_column_tags(sf_connection, live_db) == expected
    assert expected["LOAN_ID"]["FLUID_SENSITIVITY"] == "pii"
    assert expected["BRANCH"]["FLUID_SENSITIVITY"] == "internal"
    assert expected["PLAIN"] == {"FLUID_SENSITIVITY": "internal"}
    assert expected["due date"] == {"PII_KIND": "date"}


_AWKWARD = {
    "curator": "O'Brien",
    "windows": "C:\\library\\",
    "speech": 'He said "hi"',
    "mixed": "it's a \\' mix",
}


def _live_table_tags(conn: Any, database: str) -> Dict[str, str]:
    """``{TAG: value}`` of the tags set directly on the loans table."""
    rows = sf_rows(
        conn,
        "SELECT TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("
        f"\"{database}\".INFORMATION_SCHEMA.TAG_REFERENCES('{_qualified(database)}', 'table'))",
    )
    return {
        str(name).upper(): value for name, value, level in rows if str(level).upper() == "TABLE"
    }


def test_live_a_tag_value_with_quotes_and_backslashes_is_stored_and_read_back_as_written(
    tofu_project, live_db, sf_connection
):
    """One value per kind of character the provider has to escape when it writes the value
    inside single quotes, on the table and on a column; the next plan is clean."""
    contract = _contract(live_db)
    contract["labels"] = dict(_AWKWARD)
    contract["exposes"][0]["contract"]["schema"][0]["labels"] = {
        "pii-kind": "id",
        "note": "D'Arcy\\",
        "speech": 'say "x"',
    }
    _apply(tofu_project, contract)
    table = _live_table_tags(sf_connection, live_db)
    for key, value in _AWKWARD.items():
        assert table.get(key.upper()) == value, (key, table.get(key.upper()))
    column = _live_column_tags(sf_connection, live_db)["LOAN_ID"]
    assert column["NOTE"] == "D'Arcy\\" and column["SPEECH"] == 'say "x"'
    with keys.use_environment("prod"):
        assert _live_column_tags(sf_connection, live_db) == _expected(contract)
    replan = tofu_project.plan()
    assert replan.ok, _why(replan)
    changes = _summary(replan)
    assert (changes["add"], changes["change"], changes["remove"]) == (0, 0, 0), changes


def test_live_a_changed_value_is_one_in_place_change_and_the_tag_is_never_absent(
    tofu_project, live_db, sf_connection
):
    contract = _contract(live_db)
    _apply(tofu_project, contract)
    edited = copy.deepcopy(contract)
    edited["exposes"][0]["contract"]["schema"][0]["sensitivity"] = "restricted"
    with keys.use_environment("prod"):
        tofu_project.emit(edited)
    plan = tofu_project.plan()
    assert plan.ok, _why(plan)
    changes = _summary(plan)
    assert (changes["add"], changes["remove"]) == (0, 0)
    assert [c for c in _planned(plan) if c[0] == "snowflake_tag_association"] == [
        ("snowflake_tag_association", "update")
    ]
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    assert _live_column_tags(sf_connection, live_db)["LOAN_ID"]["FLUID_SENSITIVITY"] == "restricted"


def test_live_a_column_that_stops_declaring_a_tag_loses_only_that_tag(
    tofu_project, live_db, sf_connection
):
    contract = _contract(live_db)
    _apply(tofu_project, contract)
    edited = copy.deepcopy(contract)
    del edited["exposes"][0]["contract"]["schema"][0]["tags"]
    _reapply(tofu_project, edited)
    live = _live_column_tags(sf_connection, live_db)
    assert live["LOAN_ID"] == {"FLUID_SENSITIVITY": "pii", "PII_KIND": "id"}
    assert live["BRANCH"] == {"FLUID_SENSITIVITY": "internal"}
    assert live["PLAIN"] == {"FLUID_SENSITIVITY": "internal"}
    assert live["due date"] == {"PII_KIND": "date"}


def test_live_a_replaced_table_loses_its_column_tags_and_the_next_apply_restores_them(
    tofu_project, live_db, sf_connection
):
    contract = _contract(live_db)
    _apply(tofu_project, contract)
    sf_rows(
        sf_connection,
        f'CREATE OR REPLACE TABLE {_qualified(live_db)} ("LOAN_ID" NUMBER, "BRANCH" VARCHAR, '
        '"due date" DATE, "PLAIN" VARCHAR)',
    )
    assert _live_column_tags(sf_connection, live_db) == {}
    _reapply(tofu_project, contract)
    with keys.use_environment("prod"):
        assert _live_column_tags(sf_connection, live_db) == _expected(contract)


def test_live_a_snowflake_managed_iceberg_table_takes_its_column_tags(
    tofu_project, live_db, sf_connection
):
    contract = _contract(live_db, "iceberg", **_MANAGED)
    _apply(tofu_project, contract)
    with keys.use_environment("prod"):
        expected = _expected(contract)
    assert expected
    assert _live_column_tags(sf_connection, live_db) == expected


def test_live_a_column_named_with_an_interpolation_or_a_dot_is_tagged_as_written(
    tofu_project, live_db, sf_connection
):
    contract = _contract(live_db)
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": "a${x}b", "type": "string", "sensitivity": "pii"},
        {"name": "c%{y}d", "type": "string", "sensitivity": "internal"},
        {"name": "loan.due", "type": "string", "sensitivity": "restricted"},
    ]
    _apply(tofu_project, contract)
    assert _live_column_tags(sf_connection, live_db) == {
        "a${x}b": {"FLUID_SENSITIVITY": "pii"},
        "c%{y}d": {"FLUID_SENSITIVITY": "internal"},
        "loan.due": {"FLUID_SENSITIVITY": "restricted"},
    }


def test_live_verify_reads_the_column_tags_and_names_one_that_went_missing(
    tofu_project, live_db, sf_connection
):
    contract = _contract(live_db)
    _apply(tofu_project, contract)
    expose = contract["exposes"][0]

    def query(sql: str, params: Any = None) -> List[tuple]:
        with contextlib.closing(sf_connection.cursor()) as cur:
            cur.execute(sql, params) if params is not None else cur.execute(sql)
            return list(cur.fetchall())

    with keys.use_environment("prod"):
        row = _attribution_tags(query, contract, expose, live_db, _qualified(live_db))
        assert row is not None and row["status"] == "pass", row
        sf_rows(
            sf_connection,
            f'ALTER TABLE {_qualified(live_db)} MODIFY COLUMN "LOAN_ID" UNSET TAG '
            f'"{live_db}"."{_SCHEMA}"."FLUID_SENSITIVITY"',
        )
        row = _attribution_tags(query, contract, expose, live_db, _qualified(live_db))
    assert row is not None and row["status"] == "fail", row
    assert [f["message"] for f in row["findings"]] == [
        "column LOAN_ID: tag FLUID_SENSITIVITY is not on the column (expected 'pii')"
    ]
