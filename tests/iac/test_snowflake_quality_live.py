# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a Snowflake table's quality rules run as data metric functions, and stay attached.

The real ``fluid`` CLI applies a library's loan table whose rules Snowflake's system data metric
functions measure, and one rule none does. Then:

* a dbt ``table`` model creates the table again, TRANSIENT as dbt-snowflake builds it (CREATE
  OR REPLACE drops every association and the table's schedule); ``fluid apply --mode
  amend-and-build`` puts them back, the values with a quote, a backslash, a direction mark and a
  character past four hex digits read back as the data holds them (no expectation is violated),
  and a dry run plans nothing. A second build-mode apply does the same. A table created again
  outside ``fluid`` is put right by the next plain ``fluid apply``, whose module apply meets it
  first. ``fluid verify`` passes the ``data_metric_functions`` dimension until an association is
  dropped by hand;
* a schedule set on the table by hand is kept when the steps run again, and a rule taken out of
  the contract drops its association, with no ``--allow-data-loss``.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database is named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import pytest
import yaml

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "LENDING"
_TABLE = "LOANS"
_BIDI = chr(0x202E)
_BOOKS = chr(0x1F4DA)
#: Branch names the rule accepts: a quote, a backslash, a direction mark, a character past
#: four hex digits.
_BRANCHES = ["NORTH", "O'Br" + chr(92) + "ien", "E" + _BIDI + "AST", _BOOKS]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _enum(values: List[str]) -> str:
    return " | ".join("'" + v.replace("'", "''") + "'" for v in values)


def _rules() -> List[Dict[str, Any]]:
    return [
        {"id": "book_known", "type": "completeness", "selector": "BOOK_ID", "severity": "error"},
        {
            "id": "member_mostly_known",
            "type": "completeness",
            "selector": "MEMBER_ID",
            "threshold": 0.5,
            "operator": ">=",
            "severity": "warn",
        },
        {
            "id": "one_row_per_book",
            "type": "uniqueness",
            "selector": "BOOK_ID",
            "severity": "error",
        },
        {"id": "known_branch", "type": "valid_values", "selector": "BRANCH", "severity": "error"},
        {
            "id": "returned_recently",
            "type": "freshness",
            "selector": "RETURNED_AT",
            "window": "P1D",
            "severity": "warn",
        },
        {"id": "table_fresh", "type": "freshness", "window": "P1D", "severity": "warn"},
        {"id": "fee_bounds", "type": "accuracy", "selector": "MEMBER_ID", "severity": "warn"},
    ]


#: What the rules above attach: ``(function, columns)``.
_ATTACHED = {
    ("NULL_COUNT", ("BOOK_ID",)),
    ("NULL_PERCENT", ("MEMBER_ID",)),
    ("DUPLICATE_PERCENT", ("BOOK_ID",)),
    ("ACCEPTED_VALUES", ("BRANCH",)),
    ("FRESHNESS", ("RETURNED_AT",)),
    ("FRESHNESS", ()),
}


def _contract(database: str, rules: List[Dict[str, Any]], **expose: Any) -> Dict[str, Any]:
    dq: Dict[str, Any] = {"rules": rules}
    if "monitoring" in expose:
        dq["monitoring"] = expose.pop("monitoring")
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
    }
    if "comment" in expose:
        binding["properties"] = {"comment": expose.pop("comment")}
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_quality",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": binding,
                "contract": {
                    "schema": [
                        {"name": "BOOK_ID", "type": "integer", "required": True},
                        {
                            "name": "BRANCH",
                            "type": "string",
                            "validationRules": [{"type": "enum", "constraint": _enum(_BRANCHES)}],
                        },
                        {"name": "MEMBER_ID", "type": "integer"},
                        {"name": "RETURNED_AT", "type": "timestamp_ltz"},
                    ],
                    "dq": dq,
                },
            }
        ],
    }
    if "build" in expose:
        runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
        contract["builds"] = [
            {"id": "rebuild", **expose.pop("build"), "execution": {"runtime": runtime}}
        ]
    return contract


def _write(workdir: Path, contract: Dict[str, Any]) -> None:
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def _fluid(workdir: Path, *args: str, ok: bool = True) -> Tuple[int, str]:
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=workdir,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=1200,
    )
    out = done.stdout + done.stderr
    if ok:
        assert done.returncode == 0, f"fluid {' '.join(args)}: {out[-3000:]}"
    return done.returncode, " ".join(out.split())


def _name(database: str) -> str:
    return f"{database}.{_SCHEMA}.{_TABLE}"


def _attached(cur: Any, database: str) -> Set[Tuple[str, Tuple[str, ...]]]:
    rows = cur.execute(
        "SELECT METRIC_NAME, REF_ARGUMENTS FROM TABLE("
        f"{_quoted(database)}.INFORMATION_SCHEMA.DATA_METRIC_FUNCTION_REFERENCES("
        f"REF_ENTITY_NAME => '{_name(database)}', REF_ENTITY_DOMAIN => 'TABLE'))"
    ).fetchall()
    found = set()
    for metric, arguments in rows:
        columns = tuple(a["name"] for a in json.loads(arguments) if a["domain"] == "COLUMN")
        found.add((metric, columns))
    return found


def _schedule(cur: Any, database: str) -> Tuple[str, str]:
    table = ".".join(_quoted(p) for p in (database, _SCHEMA, _TABLE))
    cur.execute(f"SHOW PARAMETERS LIKE 'DATA_METRIC_SCHEDULE' IN TABLE {table}")
    row = cur.fetchall()[0]
    return row[1], row[3]


def _violated(cur: Any, database: str) -> Dict[str, bool]:
    rows = cur.execute(
        "SELECT EXPECTATION_NAME, EXPECTATION_VIOLATED FROM TABLE("
        f"SYSTEM$EVALUATE_DATA_QUALITY_EXPECTATIONS(REF_ENTITY_NAME => '{_name(database)}'))"
    ).fetchall()
    # Snowflake returns the verdict as the text TRUE or FALSE.
    return {name: str(violated).upper() == "TRUE" for name, violated in rows}


def _table_row(cur: Any, database: str) -> Any:
    rows = cur.execute(
        f"SHOW TABLES LIKE '{_TABLE}' IN SCHEMA {_quoted(database)}.{_quoted(_SCHEMA)}"
    ).fetchall()
    assert len(rows) == 1, rows
    return rows[0]


def _created_on(cur: Any, database: str) -> Any:
    return _table_row(cur, database)[0]


def _kind(cur: Any, database: str) -> str:
    """``TABLE`` or ``TRANSIENT`` (``SHOW TABLES`` column ``kind``)."""
    return str(_table_row(cur, database)[4])


def _dbt_project(workdir: Path) -> None:
    project = workdir / "transform"
    (project / "models").mkdir(parents=True)
    (project / "dbt_project.yml").write_text(
        'name: library\nversion: "1.0.0"\nprofile: library\nmodel-paths: ["models"]\n',
        encoding="utf-8",
    )
    branch = [b.replace(chr(92), chr(92) * 2).replace("'", "''") for b in _BRANCHES]
    rows = [
        f"select 1::number(38,0) as BOOK_ID, '{branch[0]}' as BRANCH, 10::number(38,0) as "
        "MEMBER_ID, current_timestamp()::timestamp_ltz as RETURNED_AT",
        f"select 2, '{branch[1]}', null, current_timestamp()::timestamp_ltz",
        f"select 3, '{branch[2]}', 30, current_timestamp()::timestamp_ltz",
        f"select 4, '{branch[3]}', 40, current_timestamp()::timestamp_ltz",
    ]
    (project / "models" / "loans.sql").write_text(
        "{{ config(materialized='table', alias='LOANS') }}\n" + "\nunion all ".join(rows) + "\n",
        encoding="utf-8",
    )


def test_live_a_dbt_rebuild_leaves_the_data_metric_functions_attached(
    sf_connection, live_db, tmp_path: Path
) -> None:
    pytest.importorskip("dbt.adapters.snowflake")
    _dbt_project(tmp_path)
    build = {
        "pattern": "hybrid-reference",
        "engine": "dbt-snowflake",
        "repository": "./transform",
        "properties": {"model": "loans"},
    }
    _write(tmp_path, _contract(live_db, _rules(), build=build))
    _code, applied = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert "rule fee_bounds is not attached as a data metric function" in applied, applied[-2000:]
    cur = sf_connection.cursor()
    assert _attached(cur, live_db) == _ATTACHED
    assert _schedule(cur, live_db) == ("TRIGGER_ON_CHANGES", "TABLE")
    created = _created_on(cur, live_db)

    _code, built = _fluid(
        tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes"
    )
    assert _created_on(cur, live_db) != created, "the build did not create the table again"
    assert _kind(cur, live_db) == "TRANSIENT", "dbt-snowflake builds a table model transient"
    assert "data metric functions: applying them again" in built
    assert _attached(cur, live_db) == _ATTACHED
    assert _schedule(cur, live_db) == ("TRIGGER_ON_CHANGES", "TABLE")
    # Every branch the data holds is one the rule lists: the literals read back exactly.
    violated = _violated(cur, live_db)
    assert set(violated) == {
        "BOOK_KNOWN",
        "MEMBER_MOSTLY_KNOWN",
        "ONE_ROW_PER_BOOK",
        "KNOWN_BRANCH",
        "RETURNED_RECENTLY",
        "TABLE_FRESH",
    }, violated
    assert not any(violated.values()), violated

    _code, replan = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]

    # A second build-mode apply: its module apply meets the table the first build left.
    created = _created_on(cur, live_db)
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _created_on(cur, live_db) != created
    assert _attached(cur, live_db) == _ATTACHED
    assert _schedule(cur, live_db) == ("TRIGGER_ON_CHANGES", "TABLE")

    report = tmp_path / "report.json"
    _fluid(tmp_path, "verify", "contract.fluid.yaml", "--strict", "--out", str(report))
    dimension = json.loads(report.read_text())["results"]["loans"]["dimensions"]
    assert dimension["data_metric_functions"]["status"] == "pass", dimension


def test_live_a_table_created_again_outside_fluid_is_put_right_by_the_next_apply(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """dbt run on its own, or any CREATE OR REPLACE: the next plain ``fluid apply``, whose module
    apply meets the table first, attaches everything again and stops on nothing."""
    _write(tmp_path, _contract(live_db, _rules()))
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    assert _attached(cur, live_db) == _ATTACHED

    table = ".".join(_quoted(p) for p in (live_db, _SCHEMA, _TABLE))
    cur.execute(
        f"CREATE OR REPLACE TRANSIENT TABLE {table} AS SELECT 1::NUMBER(38,0) AS BOOK_ID, "
        "'NORTH' AS BRANCH, 10::NUMBER(38,0) AS MEMBER_ID, "
        "CURRENT_TIMESTAMP()::TIMESTAMP_LTZ AS RETURNED_AT"
    )
    assert _attached(cur, live_db) == set()
    assert _schedule(cur, live_db)[1] == ""  # back to the account's schedule
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _attached(cur, live_db) == _ATTACHED
    assert _schedule(cur, live_db) == ("TRIGGER_ON_CHANGES", "TABLE")
    _code, replan = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]

    report = tmp_path / "report.json"
    _fluid(tmp_path, "verify", "contract.fluid.yaml", "--strict", "--out", str(report))
    dimension = json.loads(report.read_text())["results"]["loans"]["dimensions"]
    assert dimension["data_metric_functions"]["status"] == "pass", dimension

    cur.execute(
        f'ALTER TABLE {table} DROP DATA METRIC FUNCTION SNOWFLAKE.CORE.NULL_COUNT ON ("BOOK_ID")'
    )
    code, _out = _fluid(
        tmp_path, "verify", "contract.fluid.yaml", "--strict", "--out", str(report), ok=False
    )
    assert code != 0
    dimension = json.loads(report.read_text())["results"]["loans"]["dimensions"]
    assert dimension["data_metric_functions"]["status"] == "fail"
    assert "NULL_COUNT on BOOK_ID" in dimension["data_metric_functions"]["message"]


def test_live_a_schedule_of_its_own_is_kept_and_a_removed_rule_is_dropped(
    sf_connection, live_db, tmp_path: Path
) -> None:
    rules = [_rules()[0], _rules()[2], _rules()[3]]
    _write(tmp_path, _contract(live_db, rules, comment="Loans, first"))
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    assert _attached(cur, live_db) == {
        ("NULL_COUNT", ("BOOK_ID",)),
        ("DUPLICATE_PERCENT", ("BOOK_ID",)),
        ("ACCEPTED_VALUES", ("BRANCH",)),
    }
    table = ".".join(_quoted(p) for p in (live_db, _SCHEMA, _TABLE))
    cur.execute(f"ALTER TABLE {table} SET DATA_METRIC_SCHEDULE = '5 MINUTE'")

    # An in-place change of the table runs the steps again: a schedule of its own stays.
    _write(tmp_path, _contract(live_db, rules, comment="Loans, second"))
    _code, changed = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    replaced = re.search(r"tofu plan: \+(\d+) ~\d+ -(\d+)", changed)
    assert replaced and int(replaced.group(2)) >= 3, changed[-1500:]  # the steps ran again
    assert _schedule(cur, live_db) == ("5 MINUTE", "TABLE")
    assert len(_attached(cur, live_db)) == 3

    # The rules taken out drop their associations (the value list's too); the gate does not
    # stop on it.
    _write(tmp_path, _contract(live_db, [rules[0]], comment="Loans, second"))
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _attached(cur, live_db) == {("NULL_COUNT", ("BOOK_ID",))}
    assert _schedule(cur, live_db) == ("5 MINUTE", "TABLE")

    # A table dropped outside fluid: the apply creates it and attaches the rule again, and a
    # step whose table is gone does not stop it.
    cur.execute(f"DROP TABLE {table}")
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _attached(cur, live_db) == {("NULL_COUNT", ("BOOK_ID",))}
    assert _schedule(cur, live_db) == ("TRIGGER_ON_CHANGES", "TABLE")
    _code, replan = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]
