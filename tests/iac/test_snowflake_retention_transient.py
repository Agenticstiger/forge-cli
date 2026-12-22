# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake table that keeps more than a day of Time Travel and that a build left transient.

A transient table keeps 1 day at most, and Snowflake refuses a longer retention on one. So the
module reads the kind of each table that keeps more than a day, and while the table is transient
it writes 1 day, the most a transient table keeps: no apply ever sets a longer retention on a
transient table, and the module applied after a build that made the table permanent sets the declared days.
The plan says so for each table it found transient, and a plan notice says what a table that a
dbt project rebuilds costs and reaches.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.naming import safe_ident
from fluid_build.iac.providers.snowflake_retention import (
    kind_read_name,
    kind_reads,
    retention_notices,
    transient_notices,
)

pytestmark = [pytest.mark.unit, pytest.mark.provider]

KEY = safe_ident("silver_shelf_loans_SHELF_DB_LENDING_BOOK_LOANS")
READ = kind_read_name(KEY)


def _contract(days: Any, **binding: Any) -> Dict[str, Any]:
    location = {"database": "SHELF_DB", "schema": "LENDING", "table": "BOOK_LOANS"}
    location.update(binding.pop("location", {}))
    builds = binding.pop("builds", None)
    contract: Dict[str, Any] = {
        "id": "silver.shelf.loans",
        "name": "Loans",
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": binding.pop("format", "snowflake_table"),
                    "location": location,
                    "properties": {"data_retention_time_in_days": days},
                    **binding,
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }
    if builds is not None:
        contract["builds"] = builds
    return contract


def _plugin() -> Any:
    return get_iac_plugin("snowflake")


# ---------------------------------------------------------------------------- the module


SCHEMA_RES = f"snowflake_schema.{safe_ident('silver_shelf_loans_SHELF_DB_LENDING')}"
DATABASE_RES = f"snowflake_database.{safe_ident('silver_shelf_loans_SHELF_DB')}"


def test_a_table_that_keeps_more_than_a_day_reads_its_kind_in_its_own_schema() -> None:
    body = _plugin().emit_data(_contract(7))["snowflake_tables"][READ]
    assert body == {
        "like": "BOOK\\_LOANS",
        "in": [{"schema": f"${{{SCHEMA_RES}.fully_qualified_name}}"}],
        "with_describe": False,
        "with_parameters": False,
        "depends_on": [DATABASE_RES, SCHEMA_RES],
    }


def test_the_read_holds_no_other_schemas_tables() -> None:
    """Scoped to the schema: nothing of a table of the same name in another schema or database
    reaches the plan, the state or the saved plan."""
    body = _plugin().emit_data(_contract(7))["snowflake_tables"][READ]
    assert body["in"] == [{"schema": f"${{{SCHEMA_RES}.fully_qualified_name}}"}]
    assert "account" not in str(body)


def test_the_read_names_no_table_of_the_module() -> None:
    body = _plugin().emit_data(_contract(7))["snowflake_tables"][READ]
    assert "snowflake_table." not in str(body)


def test_the_retention_is_one_day_while_the_table_is_transient() -> None:
    table = _plugin().emit(_contract(7))["snowflake_table"][KEY]
    value = str(table["data_retention_time_in_days"])
    assert value.startswith("${") and value.endswith("> 0 ? 1 : 7}")
    assert f"data.snowflake_tables.{READ}.tables" in value
    assert 'show_output[0].kind == "TRANSIENT"' in value
    for field, name in (("name", "BOOK_LOANS"), ("schema_name", "LENDING")):
        assert f'show_output[0].{field} == "{name}"' in value
    assert 'show_output[0].database_name == "SHELF_DB"' in value


@pytest.mark.parametrize("days", [0, 1])
def test_a_day_or_less_is_written_as_it_is_and_reads_nothing(days: int) -> None:
    contract = _contract(days)
    assert _plugin().emit(contract)["snowflake_table"][KEY]["data_retention_time_in_days"] == days
    assert kind_reads(contract) == {}


def test_an_iceberg_table_reads_no_kind() -> None:
    managed = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}
    contract = _contract(7, format="iceberg", location={"catalog": "snowflake"}, **managed)
    assert kind_reads(contract) == {}
    (table,) = _plugin().emit(contract)["snowflake_iceberg_table"].values()
    assert table["data_retention_time_in_days"] == 7


def test_a_name_is_never_a_template_in_the_expression() -> None:
    contract = _contract(7, location={"table": "BOOK_${LOANS}"})
    key = safe_ident("silver_shelf_loans_SHELF_DB_LENDING_BOOK_${LOANS}")
    value = str(_plugin().emit(contract)["snowflake_table"][key]["data_retention_time_in_days"])
    assert '"BOOK_$${LOANS}"' in value


def test_a_quote_in_the_name_reaches_the_read_as_written() -> None:
    """The read's ``like`` is the name with only the LIKE wildcards and the backslash escaped.

    A single quote is left as it is: provider 2.25.0 writes ``SHOW TABLES LIKE '<like>'``
    through its single-quoted keyword, which escapes a backslash, a quote, a double quote and
    the control characters (``pkg/sdk/sql_builder.go``, ``singleQuoteEscapes``), so the name
    cannot end the literal. The expression still compares the exact name.
    """
    name = "O'BRIEN\\SHELF%LOANS"
    contract = _contract(7, location={"table": name})
    key = safe_ident(f"silver_shelf_loans_SHELF_DB_LENDING_{name}")
    body = _plugin().emit_data(contract)["snowflake_tables"][kind_read_name(key)]
    assert body["like"] == "O'BRIEN\\\\SHELF\\%LOANS"
    value = str(_plugin().emit(contract)["snowflake_table"][key]["data_retention_time_in_days"])
    assert 'show_output[0].name == "O\'BRIEN\\\\SHELF%LOANS"' in value


def test_no_retention_reads_nothing() -> None:
    contract = _contract(None)
    assert kind_reads(contract) == {}
    assert "snowflake_tables" not in _plugin().emit_data(contract)


# ---------------------------------------------------------------------------- the plan notes


def _row(**fields: Any) -> Dict[str, Any]:
    row = {
        "name": "BOOK_LOANS",
        "schema_name": "LENDING",
        "database_name": "SHELF_DB",
        "kind": "TRANSIENT",
        "retention_time": 1,
    }
    row.update(fields)
    return row


def _prior(*rows: Dict[str, Any], name: str = READ) -> List[Dict[str, Any]]:
    return [
        {"mode": "managed", "type": "snowflake_table", "name": KEY, "values": {}},
        {
            "mode": "data",
            "type": "snowflake_tables",
            "name": name,
            "values": {"tables": [{"show_output": [row]} for row in rows]},
        },
    ]


def test_a_transient_table_the_plan_found_is_said_with_the_way_on() -> None:
    (line,) = transient_notices(_contract(7), lambda: _prior(_row()))
    assert line.startswith("exposes[loans]: SHELF_DB.LENDING.BOOK_LOANS is a transient table")
    assert "keeps it at 1 day" in line and "declared 7 days" in line
    assert "+transient: false" in line and "fluid generate transformation" in line


@pytest.mark.parametrize(
    "row",
    [
        _row(kind="TABLE"),
        _row(name="BOOK_LOANS_OLD"),
        _row(schema_name="ARCHIVE"),
        _row(database_name="OTHER_DB"),
    ],
)
def test_a_permanent_table_or_another_table_is_not_said(row: Dict[str, Any]) -> None:
    assert transient_notices(_contract(7), lambda: _prior(row)) == []


def test_a_table_the_plan_did_not_find_is_not_said() -> None:
    assert transient_notices(_contract(7), lambda: _prior()) == []
    assert transient_notices(_contract(7), lambda: []) == []


def test_the_state_is_read_only_for_a_table_that_keeps_more_than_a_day() -> None:
    def refuse() -> List[Dict[str, Any]]:
        raise AssertionError("read")

    assert transient_notices(_contract(1), refuse) == []
    assert transient_notices(_contract(None), refuse) == []


_DBT = {
    "id": "loans_model",
    "engine": "dbt-snowflake",
    "pattern": "hybrid-reference",
    "repository": "./transform",
    "outputs": ["loans"],
    "properties": {"model": "loans"},
}


def test_a_table_a_dbt_project_rebuilds_gets_the_cost_and_reach_notice() -> None:
    (line,) = retention_notices(_contract(7, builds=[_DBT]))
    assert line.startswith("exposes[loans] keeps 7 days of Time Travel")
    assert "loans_model" in line and "CREATE OR REPLACE" in line
    assert "7 days of Fail-safe" in line and "UNDROP TABLE" in line
    assert "transient: false" in line
    assert line == _plugin().plan_notices(_contract(7, builds=[_DBT]))[-1]


@pytest.mark.parametrize(
    "builds",
    [
        [],
        [{**_DBT, "properties": {"sql": "SELECT 1 AS LOAN_ID"}, "pattern": "embedded-logic"}],
        [{**_DBT, "engine": "spark"}],
        [{**_DBT, "outputs": ["returns"]}],
    ],
)
def test_no_cost_notice_without_a_dbt_project_that_rebuilds_it(builds: List[Any]) -> None:
    assert retention_notices(_contract(7, builds=builds)) == []


def test_no_cost_notice_for_a_day_or_less() -> None:
    assert retention_notices(_contract(1, builds=[_DBT])) == []


# ---------------------------------------------------------------------------- the engine hook


def test_the_engine_prints_each_refreshed_notice(monkeypatch, capsys) -> None:
    from fluid_build.cli import _apply_opentofu_engine as engine

    read: List[str] = []

    def prior(workdir: str, *, plan_file: str, env: Any) -> List[Dict[str, Any]]:
        read.append(plan_file)
        return _prior(_row())

    monkeypatch.setattr(engine.runner, "tofu_prior_state_resources", prior)
    eng = SimpleNamespace(plugin=_plugin(), contract=_contract(7), workdir="w", env={})
    engine._report_refreshed_notices(eng, logging.getLogger("t"))
    out = capsys.readouterr().out
    assert "note: exposes[loans]: SHELF_DB.LENDING.BOOK_LOANS is a transient table" in out
    assert read == ["tfplan"]


def test_a_failing_hook_never_fails_the_apply(capsys) -> None:
    from fluid_build.cli import _apply_opentofu_engine as engine

    class Broken:
        def refreshed_notices(self, contract: Any, read_prior: Any) -> List[str]:
            raise RuntimeError("no state")

    eng = SimpleNamespace(plugin=Broken(), contract={}, workdir="w", env={})
    engine._report_refreshed_notices(eng, logging.getLogger("t"))
    assert "note:" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "prior",
    [
        None,
        "not a state",
        [None, 3, "x"],
        [{"mode": "data", "type": "snowflake_tables", "name": READ, "values": None}],
        [{"mode": "data", "type": "snowflake_tables", "name": READ, "values": {"tables": "x"}}],
        [{"mode": "data", "type": "snowflake_tables", "name": READ, "values": {"tables": [None]}}],
        [
            {
                "mode": "data",
                "type": "snowflake_tables",
                "name": READ,
                "values": {"tables": [{"show_output": [None, "row"]}]},
            }
        ],
    ],
)
def test_a_missing_or_malformed_state_gives_no_notice_and_no_error(prior: Any) -> None:
    assert transient_notices(_contract(7), lambda: prior) == []


def test_a_reader_that_fails_gives_no_notice_and_no_error() -> None:
    def broken() -> List[Dict[str, Any]]:
        raise OSError("tofu show failed")

    assert transient_notices(_contract(7), broken) == []


def test_only_the_kind_read_this_module_emitted_is_read() -> None:
    other = _prior(_row(), name="someone_elses_read")
    managed = [{**other[1], "mode": "managed"}]
    assert transient_notices(_contract(7), lambda: other) == []
    assert transient_notices(_contract(7), lambda: managed) == []


def test_what_the_plan_read_is_spelled_before_it_is_shown() -> None:
    contract = _contract(7, location={"table": "BOOK\x1bLOANS"})
    key = safe_ident("silver_shelf_loans_SHELF_DB_LENDING_BOOK\x1bLOANS")
    rows = _prior(_row(name="BOOK\x1bLOANS"), name=kind_read_name(key))
    (line,) = transient_notices(contract, lambda: rows)
    assert "\x1b" not in line
    assert "BOOK\\x1bLOANS" in line


def test_the_plugin_runs_each_notice_function_of_its_chain(monkeypatch) -> None:
    from fluid_build.iac.providers import snowflake

    seen: List[str] = []
    chain = (
        lambda contract, read: seen.append("first") or ["a"],
        lambda contract, read: seen.append("second") or ["b"],
    )
    monkeypatch.setattr(snowflake, "_REFRESHED_NOTICES", chain)
    assert _plugin().refreshed_notices({}, lambda: []) == ["a", "b"]
    assert seen == ["first", "second"]


def test_the_retention_notice_is_the_first_entry_of_the_chain() -> None:
    from fluid_build.iac.providers import snowflake

    assert snowflake._REFRESHED_NOTICES[0] is transient_notices


def test_other_plugins_say_nothing_after_the_plan() -> None:
    for name in ("aws", "gcp", "databricks"):
        assert not callable(getattr(get_iac_plugin(name), "refreshed_notices", None)), name


@pytest.mark.parametrize(
    ("location", "key_table"),
    [({"table": None, "view": "LOANS_T"}, "LOANS_T"), ({"table": 5}, "5")],
)
def test_the_kind_read_names_the_table_as_the_emitter_does(
    location: Dict[str, Any], key_table: str, tmp_path: Any
) -> None:
    """``location.view`` on a plain table, or a name that is no string: the expression and the
    read it names come from one key."""
    contract = _contract(7, location=location)
    key = safe_ident(f"silver_shelf_loans_SHELF_DB_LENDING_{key_table}")
    value = str(_plugin().emit(contract)["snowflake_table"][key]["data_retention_time_in_days"])
    assert f"data.snowflake_tables.{kind_read_name(key)}.tables" in value
    assert kind_read_name(key) in _plugin().emit_data(contract)["snowflake_tables"]
    assert f'show_output[0].name == "{key_table}"' in value


@pytest.mark.parametrize(
    "binding",
    [
        {"platform": "bigquery", "format": "table"},
        {"format": "iceberg", "location": {"catalog": "snowflake"}},
        {"format": "snowflake_view"},
    ],
)
def test_no_cost_notice_for_what_is_no_plain_snowflake_table(binding: Dict[str, Any]) -> None:
    contract = _contract(7, builds=[_DBT])
    contract["exposes"][0]["binding"].update({k: v for k, v in binding.items() if k != "location"})
    contract["exposes"][0]["binding"]["location"].update(binding.get("location", {}))
    assert retention_notices(contract) == []


def test_the_engine_reuses_the_plan_the_review_read(monkeypatch, capsys) -> None:
    from fluid_build.cli import _apply_opentofu_engine as engine

    def refuse(*args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        raise AssertionError("read the plan again")

    monkeypatch.setattr(engine.runner, "tofu_prior_state_resources", refuse)
    shown = {"prior_state": {"values": {"root_module": {"resources": _prior(_row())}}}}
    eng = SimpleNamespace(plugin=_plugin(), contract=_contract(7), workdir="w", env={})
    engine._report_refreshed_notices(eng, logging.getLogger("t"), shown)
    assert "is a transient table" in capsys.readouterr().out


def test_a_referenced_schema_is_read_by_its_quoted_name() -> None:
    contract = _contract(7)
    contract["packaging"] = {"mode": "shared", "pool": "shelf-pool"}
    body = kind_reads(contract)["snowflake_tables"][READ]
    assert body["in"] == [{"schema": '"SHELF_DB"."LENDING"'}]
    assert "depends_on" not in body


def test_a_referenced_schema_in_an_owned_database_waits_for_the_database() -> None:
    contract = _contract(7)
    contract["packaging"] = {
        "mode": "isolated",
        "containers": {"schema": "shared"},
        "pool": "shelf-pool",
    }
    body = kind_reads(contract)["snowflake_tables"][READ]
    assert body["in"] == [{"schema": '"SHELF_DB"."LENDING"'}]
    assert body["depends_on"] == [DATABASE_RES]


# ---------------------------------------------------------------------------- the value tofu writes

_TOFU = shutil.which("tofu")


def _shown(name: str, schema: str, database: str, kind: str) -> Dict[str, Any]:
    row = {"name": name, "schema_name": schema, "database_name": database, "kind": kind}
    return {"show_output": [dict(row, retention_time=1)]}


#: What the kind read can find, and the days the module must then write for 7 declared.
_FOUND = {
    "absent": ([], 7),
    "permanent": ([_shown("BOOK_LOANS", "LENDING", "SHELF_DB", "TABLE")], 7),
    "transient": ([_shown("BOOK_LOANS", "LENDING", "SHELF_DB", "TRANSIENT")], 1),
    "transient_in_another_database": ([_shown("BOOK_LOANS", "LENDING", "OTHER", "TRANSIENT")], 7),
    "transient_in_another_schema_beside_ours": (
        [
            _shown("BOOK_LOANS", "ARCHIVE", "SHELF_DB", "TRANSIENT"),
            _shown("BOOK_LOANS", "LENDING", "SHELF_DB", "TABLE"),
        ],
        7,
    ),
    "ours_transient_beside_a_permanent_elsewhere": (
        [
            _shown("BOOK_LOANS", "ARCHIVE", "SHELF_DB", "TABLE"),
            _shown("BOOK_LOANS", "LENDING", "SHELF_DB", "TRANSIENT"),
        ],
        1,
    ),
    "transient_of_another_case": ([_shown("book_loans", "LENDING", "SHELF_DB", "TRANSIENT")], 7),
    "transient_the_wildcard_would_match": (
        [_shown("BOOKXLOANS", "LENDING", "SHELF_DB", "TRANSIENT")],
        7,
    ),
}


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
def test_tofu_writes_the_right_days_for_every_table_the_read_can_find(tmp_path: Path) -> None:
    """The emitted expression, evaluated by ``tofu`` itself against the rows the kind read can
    return: 1 only for this table while it is transient, the declared days otherwise."""
    value = str(_plugin().emit(_contract(7))["snowflake_table"][KEY]["data_retention_time_in_days"])
    read = f"data.snowflake_tables.{READ}.tables"
    assert read in value
    module: Dict[str, Any] = {"locals": {}, "output": {}}
    for case, (rows, _days) in _FOUND.items():
        module["locals"][f"rows_{case}"] = rows
        module["output"][case] = {"value": value.replace(read, f"local.rows_{case}")}
    (tmp_path / "main.tf.json").write_text(json.dumps(module), encoding="utf-8")
    run = {"cwd": tmp_path, "capture_output": True, "text": True, "stdin": subprocess.DEVNULL}
    applied = subprocess.run(
        [_TOFU, "apply", "-auto-approve", "-input=false", "-no-color"], timeout=120, **run
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr
    shown = subprocess.run([_TOFU, "output", "-json", "-no-color"], timeout=60, **run)
    assert shown.returncode == 0, shown.stderr
    outputs = json.loads(shown.stdout)
    assert {case: outputs[case]["value"] for case in _FOUND} == {
        case: days for case, (_rows, days) in _FOUND.items()
    }


def test_two_exposes_of_one_table_get_one_cost_notice() -> None:
    builds = [{"id": "loans", "engine": "dbt-snowflake", "outputs": ["loans", "loans_again"]}]
    contract = _contract(7, builds=builds)
    twin = json.loads(json.dumps(contract["exposes"][0]))
    twin["exposeId"] = "loans_again"
    contract["exposes"].append(twin)
    assert len(retention_notices(contract)) == 1
