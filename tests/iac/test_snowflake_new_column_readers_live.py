# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a new column and what reads it, declared in one change, on a table that exists.

The real ``fluid`` CLI applies a garden's table with a semantic view, a reader's grant on it and a
quality rule, and a build that creates the table again with the declared columns. Then:

* the saved plan of a contract with one more column shows the table with the columns it has, which
  is what the check rests on, and ``fluid plan --tofu`` says the apply will stop;
* the apply with the build stops, and the view, its grant, the data metric functions and the table
  are as they were, on a second run too;
* the way round works: the column alone with the build, whose second apply goes on, then what
  reads it.

A second table carries a mask and a row filter. Made again outside ``fluid``, with a new column
declared and read, it gets both back: that apply names the column and goes on. So it does when the
policies are dropped too.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database and the role are named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence, Tuple

import pytest
import yaml

from ._live_names import LiveNames

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

LIVE_NAMES = LiveNames.for_this_process()
_COLUMNS = ("SITE_ID", "STATUS", "VISITS")


@pytest.fixture
def reader(sf_connection: Any) -> Iterator[str]:
    role = f"{LIVE_NAMES.snowflake}_NEWCOL_READER"
    cur = sf_connection.cursor()
    try:
        cur.execute(f'CREATE ROLE IF NOT EXISTS "{role}"')
        yield role
    finally:
        with contextlib.suppress(Exception):
            cur.execute(f'DROP ROLE IF EXISTS "{role}"')


def _contract(
    database: str, role: str, columns: Sequence[str], read: Sequence[str]
) -> Dict[str, Any]:
    """The plots with ``columns`` added, those in ``read`` by a dimension and a rule each."""
    more = "".join(f", '{name.lower()}'::VARCHAR AS {name}" for name in columns)
    known = ("SITE_ID", *read)
    schema = [
        {"name": "SITE_ID", "type": "string", "required": True},
        {"name": "STATUS", "type": "string"},
        {"name": "VISITS", "type": "integer"},
        *({"name": name, "type": "string"} for name in columns),
    ]
    rules = [
        {
            "id": f"{name.lower()}_known",
            "type": "completeness",
            "selector": name,
            "severity": "error",
        }
        for name in known
    ]
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.gardens.plots",
        "name": "Garden plots",
        "description": "Garden plots.",
        "domain": "library",
        "metadata": {"owner": {"team": "gardens"}},
        "accessPolicy": {"grants": [{"principal": "group:gardeners", "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "sites",
                "kind": "table",
                "description": "Garden plots.",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": "GROUNDS", "table": "SITES"},
                    "principals": {"group:gardeners": role},
                },
                "contract": {"schema": schema, "dq": {"rules": rules}},
                "semantics": {
                    "entities": [{"name": "site", "type": "primary", "expr": "SITE_ID"}],
                    "dimensions": [
                        {"name": name.lower(), "type": "categorical"} for name in ("STATUS", *read)
                    ],
                    "measures": [{"name": "visit_total", "agg": "sum", "expr": "VISITS"}],
                },
            }
        ],
        "builds": [
            {
                "id": "plots",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {
                    "sql": f'CREATE OR REPLACE TABLE "{database}"."GROUNDS"."SITES" AS SELECT '
                    "'P1'::VARCHAR AS SITE_ID, 'open'::VARCHAR AS STATUS, "
                    f"10::NUMBER(38,0) AS VISITS{more}"
                },
                "execution": {
                    "runtime": {
                        "platform": "snowflake",
                        "resources": {"database": database, "schema": "GROUNDS"},
                    }
                },
            }
        ],
    }


def _fluid(workdir: Path, contract: Dict[str, Any], *args: str) -> Tuple[int, str]:
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", args[0], "contract.fluid.yaml", *args[1:]],
        cwd=workdir,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    return done.returncode, " ".join((done.stdout + done.stderr).split())


def _named(cur: Any, sql: str, *wanted: str) -> List[Tuple[Any, ...]]:
    cur.execute(sql)
    names = [column[0].lower() for column in cur.description]
    return [tuple(row[names.index(name)] for name in wanted) for row in cur.fetchall()]


def _state(cur: Any, database: str) -> Dict[str, Any]:
    """What the account holds: the table, the view with its dimensions and readers, the rules."""
    schema = f'"{database}"."GROUNDS"'
    view = f'{schema}."SITES_SEMANTIC_MODEL"'
    views = _named(cur, f"SHOW SEMANTIC VIEWS IN SCHEMA {schema}", "created_on")
    described = _named(cur, f"DESCRIBE SEMANTIC VIEW {view}", "object_kind", "object_name")
    grants = _named(cur, f"SHOW GRANTS ON SEMANTIC VIEW {view}", "privilege", "grantee_name")
    cur.execute(
        "SELECT METRIC_NAME, REF_ARGUMENTS FROM TABLE("
        f'"{database}".INFORMATION_SCHEMA.DATA_METRIC_FUNCTION_REFERENCES('
        f"REF_ENTITY_NAME => '{database}.GROUNDS.SITES', REF_ENTITY_DOMAIN => 'TABLE'))"
    )
    rules = sorted(
        f"{metric}({','.join(a['name'] for a in json.loads(args) if a['domain'] == 'COLUMN')})"
        for metric, args in cur.fetchall()
    )
    return {
        "table": _named(cur, f"SHOW TABLES LIKE 'SITES' IN SCHEMA {schema}", "created_on"),
        "columns": [name for (name,) in _named(cur, f'DESCRIBE TABLE {schema}."SITES"', "name")],
        "view": views,
        "dimensions": sorted({name for kind, name in described if kind == "DIMENSION"}),
        "readers": sorted(name for privilege, name in grants if privilege == "SELECT"),
        "rules": rules,
    }


def test_live_a_new_column_and_what_reads_it(
    sf_connection: Any, live_db: str, reader: str, tmp_path: Path
) -> None:
    cur = sf_connection.cursor()
    build = ("apply", "--mode", "amend-and-build", "--yes")

    code, out = _fluid(tmp_path, _contract(live_db, reader, [], []), *build)
    assert code == 0, out[-2000:]
    first = _state(cur, live_db)
    assert first["readers"] == [reader] and first["rules"] == ["NULL_COUNT(SITE_ID)"]

    # The plan: the table keeps the columns it has, and the preview says what the apply does.
    at_once = _contract(live_db, reader, ["NOTE"], ["NOTE"])
    table = _planned(tmp_path, at_once, "snowflake_table")
    assert [column["name"] for column in table["after"]["column"]] == list(_COLUMNS), table
    code, out = _fluid(tmp_path, at_once, "plan", "--tofu", "--out", "plan.json")
    assert code == 0 and "`fluid apply` will stop" in out, out[-2000:]

    # Both at once, twice: the apply stops, and everything is as it was.
    for _ in range(2):
        code, out = _fluid(tmp_path, at_once, *build)
        assert code != 0
        assert f"table {live_db}.GROUNDS.SITES has no column NOTE yet" in out, out[-2000:]
        assert "semantics.dimensions[1], quality rule note_known" in out, out[-2000:]
        assert _state(cur, live_db) == first

    # The way round: the column alone with the build, whose second apply goes on.
    code, out = _fluid(tmp_path, _contract(live_db, reader, ["NOTE"], []), *build)
    assert code == 0, out[-2000:]
    built = _state(cur, live_db)
    assert built["columns"] == [*_COLUMNS, "NOTE"]
    assert (built["view"], built["readers"], built["rules"]) == (
        first["view"],
        first["readers"],
        first["rules"],
    )
    code, out = _fluid(tmp_path, at_once, *build)
    assert code == 0, out[-2000:]
    after = _state(cur, live_db)
    assert after["dimensions"] == ["NOTE", "SITE_ID", "STATUS"]
    assert after["readers"] == [reader]
    assert after["rules"] == ["NULL_COUNT(NOTE)", "NULL_COUNT(SITE_ID)"]


def _governed(database: str, role: str, columns: Sequence[str]) -> Dict[str, Any]:
    """The plots with VISITS masked and the rows filtered for the reader, and a rule over each of
    ``columns``; no semantics, which such a table does not take."""
    contract = copy.deepcopy(_contract(database, role, columns, columns))
    expose = contract["exposes"][0]
    del expose["semantics"], contract["builds"]
    reader = "group:gardeners"
    expose["policy"] = {
        "authz": {
            "columnRestrictions": [{"principal": reader, "columns": ["VISITS"], "access": "deny"}],
            "rowFilters": [{"principal": reader, "where": "STATUS = 'open'"}],
        }
    }
    return contract


def _policies(cur: Any, database: str) -> List[str]:
    cur.execute(
        "SELECT POLICY_KIND FROM TABLE("
        f'"{database}".INFORMATION_SCHEMA.POLICY_REFERENCES('
        f"REF_ENTITY_NAME => '{database}.GROUNDS.SITES', REF_ENTITY_DOMAIN => 'TABLE'))"
    )
    return sorted(str(kind) for (kind,) in cur.fetchall())


def _planned(workdir: Path, contract: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """The change of the one resource of type ``kind`` in the saved plan of ``contract``."""
    code, out = _fluid(workdir, contract, "plan", "--tofu", "--out", "plan.json")
    assert code == 0, out[-2000:]
    saved = json.loads((workdir / "plan.tfplan.json").read_text(encoding="utf-8"))
    (change,) = [c["change"] for c in saved["resource_changes"] if c["type"] == kind]
    return change


def test_live_a_governed_table_made_again_gets_its_policies_back(
    sf_connection: Any, live_db: str, reader: str, tmp_path: Path
) -> None:
    cur = sf_connection.cursor()
    # A policy the plan creates has no name in it yet, which tells it from one that is there.
    mask = "snowflake_table_column_masking_policy_application"
    new = _planned(tmp_path, _governed(live_db, reader, []), mask)
    assert new["after_unknown"]["masking_policy"] is True, new
    code, out = _fluid(tmp_path, _governed(live_db, reader, []), "apply", "--yes")
    assert code == 0, out[-2000:]
    both = ["MASKING_POLICY", "ROW_ACCESS_POLICY"]
    assert _policies(cur, live_db) == both

    cur.execute(
        f'CREATE OR REPLACE TABLE "{live_db}"."GROUNDS"."SITES" AS SELECT '
        "'P1'::VARCHAR AS SITE_ID, 'open'::VARCHAR AS STATUS, 10::NUMBER(38,0) AS VISITS"
    )
    assert _policies(cur, live_db) == []

    # The table is updated in place here (its row filter goes back on), and keeps its columns.
    contract = _governed(live_db, reader, ["NOTE"])
    table = _planned(tmp_path, contract, "snowflake_table")
    assert table["actions"] == ["update"]
    assert [column["name"] for column in table["after"]["column"]] == list(_COLUMNS), table
    again = _planned(tmp_path, contract, mask)
    assert again["actions"] == ["delete", "create"] and again["after"]["masking_policy"], again
    assert again["before"]["masking_policy"] == "", again
    assert again["after"]["table"], again  # known though the table is updated in the same plan

    code, out = _fluid(tmp_path, contract, "apply", "--yes")
    assert code != 0  # the rule over the missing column fails, and nothing else
    assert "The apply goes on, as it also puts a mask or a row filter back on" in out, out[-2000:]
    assert _policies(cur, live_db) == both

    # The policies go with the table: the plan creates them. The mask was read back with no
    # policy, and the drift shows the row filter the table had.
    cur.execute(
        f'CREATE OR REPLACE TABLE "{live_db}"."GROUNDS"."SITES" AS SELECT '
        "'P1'::VARCHAR AS SITE_ID, 'open'::VARCHAR AS STATUS, 10::NUMBER(38,0) AS VISITS"
    )
    for kind in ("MASKING", "ROW ACCESS"):
        schema = f'"{live_db}"."GROUNDS"'
        for (name,) in _named(cur, f"SHOW {kind} POLICIES IN SCHEMA {schema}", "name"):
            cur.execute(f'DROP {kind} POLICY {schema}."{name}"')
    again = _planned(tmp_path, contract, mask)
    assert again["actions"] == ["delete", "create"], again
    assert again["before"]["masking_policy"] == "" and not again["after"].get("masking_policy")
    saved = json.loads((tmp_path / "plan.tfplan.json").read_text(encoding="utf-8"))
    (table,) = [c["change"] for c in saved["resource_drift"] if c["type"] == "snowflake_table"]
    assert table["before"]["row_access_policy"] and not table["after"]["row_access_policy"]
    code, out = _fluid(tmp_path, contract, "apply", "--yes")
    assert code != 0
    assert "The apply goes on, as it also puts a mask or a row filter back on" in out, out[-2000:]
    assert _policies(cur, live_db) == both
