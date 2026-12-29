# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a Snowflake expose's semantics become a semantic view that its readers query.

The real ``fluid`` CLI applies a garden's two tables, one whose semantics join the other. Then:

* the reader the contract names on both tables queries the view, the join included; a role that
  reads only one of the tables cannot query the view. A dry run plans nothing, and ``fluid
  verify`` passes the ``semantic_view`` dimension. A changed measure replaces the view (the
  provider never sends a change inside it), its grant comes back, and no ``--allow-data-loss`` is
  needed; neither is it to take the semantics out, which drops the view;
* a dbt ``table`` model builds the table (TRANSIENT, as dbt-snowflake builds it), twice: its
  reader queries the view, ``fluid verify`` passes, and a dry run plans nothing;
* a view dropped by hand fails ``fluid verify`` and the next apply creates it again; one replaced
  by hand with another expression fails ``fluid verify`` with the difference; a table built again
  without a column a metric reads fails it as a view that does not answer;
* a contract forge's emitter wrote, with one table whose semantics do not fit a view, applies
  into the source's schema, which is there already: the other table gets its view, which counts
  rows, and the run names the one without;
* a row filter on a table that has a view stops the apply, and nothing changes; with the
  semantics taken out the apply drops the view and sets the policy.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database, the roles and the warehouse are named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from ._live_names import LiveNames
from ._live_snowflake import connect_kwargs
from .conftest import create_container
from .test_snowflake_semantics_forged import _forged_hubs

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

LIVE_NAMES = LiveNames.for_this_process()
_SCHEMA = "GROUNDS"
_VIEW = "SITES_SEMANTIC_MODEL"


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def garden_roles(sf_connection: Any) -> Iterator[Dict[str, str]]:
    """A role that reads both tables, one that reads only the sites, and a warehouse they share,
    granted to the signed-in user so a session can take each on its own; dropped after.

    ``CREATE WAREHOUSE`` makes the new warehouse the session's own, and the session is shared
    by the whole live run, so the warehouse it had is put back at once."""
    stem = f"{LIVE_NAMES.snowflake}_SEM"
    roles = {kind: f"{stem}_{kind}" for kind in ("GARDENER", "VISITOR")}
    warehouse = f"{stem}_WH"
    cur = sf_connection.cursor()
    session_warehouse = cur.execute("SELECT CURRENT_WAREHOUSE()").fetchone()[0]
    try:
        cur.execute(
            f"CREATE WAREHOUSE IF NOT EXISTS {_quoted(warehouse)} WAREHOUSE_SIZE = XSMALL "
            "AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE"
        )
        if session_warehouse:
            cur.execute(f"USE WAREHOUSE {_quoted(session_warehouse)}")
        user = cur.execute("SELECT CURRENT_USER()").fetchone()[0]
        for role in roles.values():
            cur.execute(f"CREATE ROLE IF NOT EXISTS {_quoted(role)}")
            cur.execute(f"GRANT USAGE ON WAREHOUSE {_quoted(warehouse)} TO ROLE {_quoted(role)}")
            cur.execute(f"GRANT ROLE {_quoted(role)} TO USER {_quoted(user)}")
        yield {**roles, "WAREHOUSE": warehouse}
    finally:
        for role in roles.values():
            with contextlib.suppress(Exception):
                cur.execute(f"DROP ROLE IF EXISTS {_quoted(role)}")
        with contextlib.suppress(Exception):
            cur.execute(f"DROP WAREHOUSE IF EXISTS {_quoted(warehouse)}")


def _as_role(role: str, warehouse: str, sql: str) -> Tuple[Optional[List[Any]], Optional[int]]:
    """``sql`` as ``role`` alone, in a session of its own (no secondary roles): its rows, or the
    Snowflake error number it was refused with."""
    import snowflake.connector

    conn = snowflake.connector.connect(**connect_kwargs(os.environ))
    try:
        cur = conn.cursor()
        cur.execute(f"USE ROLE {_quoted(role)}")
        cur.execute("USE SECONDARY ROLES NONE")
        cur.execute(f"USE WAREHOUSE {_quoted(warehouse)}")
        cur.execute("ALTER SESSION SET USE_CACHED_RESULT = FALSE")
        try:
            return cur.execute(sql).fetchall(), None
        except snowflake.connector.errors.ProgrammingError as exc:
            return None, exc.errno
    finally:
        conn.close()


def _sites(database: str, roles: Dict[str, str]) -> Dict[str, Any]:
    return {
        "exposeId": "sites",
        "kind": "table",
        "description": "Garden plots and their visits.",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": database, "schema": _SCHEMA, "table": "SITES"},
            "principals": {
                "group:gardeners": roles["GARDENER"],
                "group:visitors": roles["VISITOR"],
            },
        },
        "contract": {
            "schema": [
                {"name": "SITE_ID", "type": "string", "required": True, "description": "Plot key"},
                {"name": "COUNTRY_CODE", "type": "string"},
                {"name": "KEEPER_EMAIL", "type": "string"},
                {"name": "STATUS", "type": "string"},
                {"name": "VISITS", "type": "integer"},
                {"name": "OPENED", "type": "date"},
            ]
        },
        "semantics": {
            "description": "Visits to garden plots.",
            "labels": {"ai-synonyms": "plots; beds", "ai-instructions": "One row per plot."},
            "entities": [
                {"name": "site", "type": "primary", "expr": "SITE_ID"},
                {"name": "country", "type": "foreign", "expr": "COUNTRY_CODE"},
            ],
            "dimensions": [
                {"name": "status", "type": "categorical"},
                {"name": "keeper_email", "type": "categorical"},
                {
                    "name": "opened_month",
                    "type": "time",
                    "expr": "OPENED",
                    "typeParams": {"timeGranularity": "month"},
                },
            ],
            "measures": [
                {"name": "visit_total", "agg": "sum", "expr": "VISITS"},
                {"name": "plot_count", "agg": "count_distinct", "expr": "SITE_ID"},
            ],
            "metrics": [
                {
                    "name": "closed_visits",
                    "type": "simple",
                    "measure": "visit_total",
                    "filter": "STATUS = 'closed'",
                },
                {
                    "name": "visits_per_plot",
                    "type": "ratio",
                    "numerator": "visit_total",
                    "denominator": "plot_count",
                },
            ],
            "relationships": [
                {
                    "name": "site_country",
                    "to": "countries",
                    "fromColumns": ["COUNTRY_CODE"],
                    "toColumns": ["CODE"],
                    "cardinality": "many_to_one",
                }
            ],
        },
    }


def _countries(database: str, roles: Dict[str, str]) -> Dict[str, Any]:
    return {
        "exposeId": "countries",
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": database, "schema": _SCHEMA, "table": "COUNTRIES"},
            "principals": {"group:gardeners": roles["GARDENER"]},
        },
        "contract": {
            "schema": [
                {"name": "CODE", "type": "string", "required": True},
                {"name": "NAME", "type": "string"},
            ]
        },
        "semantics": {
            "entities": [{"name": "code", "type": "primary", "expr": "CODE"}],
            "dimensions": [{"name": "country_name", "type": "categorical", "expr": "NAME"}],
        },
    }


def _contract(database: str, roles: Dict[str, str], build: bool = False) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.grounds.visits",
        "name": "Garden visits",
        "description": "Visits to the plots of a community garden.",
        "domain": "garden",
        "metadata": {"owner": {"team": "grounds"}},
        "accessPolicy": {
            "grants": [
                {"principal": "group:gardeners", "permissions": ["read"]},
                {
                    "principal": "group:visitors",
                    "permissions": ["read"],
                    "resources": ["$.exposes[?(@.exposeId=='sites')]"],
                },
            ]
        },
        "exposes": [_sites(database, roles), _countries(database, roles)],
    }
    if build:
        runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
        contract["builds"] = [
            {
                "id": "plots",
                "pattern": "hybrid-reference",
                "engine": "dbt-snowflake",
                "repository": "./transform",
                "properties": {"model": "sites"},
                "execution": {"runtime": runtime},
            }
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


def _fqn(database: str, name: str = _VIEW) -> str:
    return ".".join(_quoted(p) for p in (database, _SCHEMA, name))


def _seed(cur: Any, database: str) -> None:
    sites = _fqn(database, "SITES")
    cur.execute(
        f"INSERT INTO {sites} (SITE_ID, COUNTRY_CODE, KEEPER_EMAIL, STATUS, VISITS, OPENED) VALUES "
        "('P1', 'NL', 'ann@example.org', 'open', 10, '2026-01-05'), "
        "('P2', 'NL', 'bo@example.org', 'closed', 30, '2026-02-07'), "
        "('P3', 'DE', 'cy@example.org', 'open', 5, '2026-02-09')"
    )
    cur.execute(
        f"INSERT INTO {_fqn(database, 'COUNTRIES')} (CODE, NAME) VALUES "
        "('NL', 'Netherlands'), ('DE', 'Germany')"
    )


def _expressions(cur: Any, database: str) -> Dict[Tuple[str, str], str]:
    rows = cur.execute(f"DESCRIBE SEMANTIC VIEW {_fqn(database)}").fetchall()
    return {
        (r[2], r[1]): r[4] for r in rows if r[0] in ("DIMENSION", "METRIC") and r[3] == "EXPRESSION"
    }


def _view_created(cur: Any, database: str) -> Any:
    rows = cur.execute(
        f"SHOW SEMANTIC VIEWS LIKE '{_VIEW}' IN SCHEMA {_quoted(database)}.{_quoted(_SCHEMA)}"
    ).fetchall()
    assert len(rows) == 1, rows
    return rows[0][0]


def _verify(workdir: Path, ok: bool = True) -> Dict[str, Any]:
    report = workdir / "report.json"
    code, out = _fluid(
        workdir, "verify", "contract.fluid.yaml", "--strict", "--out", str(report), ok=ok
    )
    if not ok:
        assert code != 0, out[-1500:]
    return json.loads(report.read_text())["results"]["sites"]["dimensions"]["semantic_view"]


def _clean_replan(workdir: Path) -> None:
    _code, replan = _fluid(workdir, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]


_BY_COUNTRY = (
    'SELECT * FROM SEMANTIC_VIEW({view} DIMENSIONS "COUNTRIES"."COUNTRY_NAME" '
    'METRICS "SITES"."VISIT_TOTAL", "SITES"."PLOT_COUNT") ORDER BY 1'
)


def test_live_readers_of_every_table_query_the_view(
    sf_connection, live_db, garden_roles, tmp_path: Path
) -> None:
    _write(tmp_path, _contract(live_db, garden_roles))
    _code, applied = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert f"semantics become the semantic view {live_db}.{_SCHEMA}.{_VIEW}" in applied, applied[
        -2000:
    ]
    cur = sf_connection.cursor()
    _seed(cur, live_db)
    view = _fqn(live_db)
    wh = garden_roles["WAREHOUSE"]

    owner = cur.execute(_BY_COUNTRY.format(view=view)).fetchall()
    assert owner == [("Germany", 5, 1), ("Netherlands", 40, 2)]
    # The gardener reads both tables, so it queries the view (the join included).
    rows, errno = _as_role(garden_roles["GARDENER"], wh, _BY_COUNTRY.format(view=view))
    assert errno is None and rows == owner, (rows, errno)
    rows, errno = _as_role(
        garden_roles["GARDENER"],
        wh,
        f'SELECT * FROM SEMANTIC_VIEW({view} DIMENSIONS "SITES"."STATUS" '
        'METRICS "SITES"."CLOSED_VISITS") ORDER BY 1',
    )
    assert errno is None and rows == [("closed", 30), ("open", None)], (rows, errno)
    # The visitor reads the sites but not the countries the view joins: no SELECT on the view.
    rows, errno = _as_role(garden_roles["VISITOR"], wh, _BY_COUNTRY.format(view=view))
    assert rows is None and errno == 2003, (rows, errno)

    expressions = _expressions(cur, live_db)
    assert expressions[("SITES", "CLOSED_VISITS")] == (
        'SUM(CASE WHEN "SITES"."STATUS" = \'closed\' THEN "SITES"."VISITS" END)'
    )
    assert expressions[("SITES", "VISITS_PER_PLOT")] == (
        '"SITES"."VISIT_TOTAL" / NULLIF("SITES"."PLOT_COUNT", 0)'
    )
    _clean_replan(tmp_path)
    assert _verify(tmp_path)["status"] == "pass"

    # A changed measure replaces the view; the gardener's SELECT comes back with it.
    changed = _contract(live_db, garden_roles)
    changed["exposes"][0]["semantics"]["measures"][0]["expr"] = "VISITS * 2"
    _write(tmp_path, changed)
    # Exit 0 without --allow-data-loss: the replaced view and its digest hold no data.
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _expressions(cur, live_db)[("SITES", "VISIT_TOTAL")] == 'SUM("SITES"."VISITS" * 2)'
    rows, errno = _as_role(garden_roles["GARDENER"], wh, _BY_COUNTRY.format(view=view))
    assert errno is None and rows == [("Germany", 10, 1), ("Netherlands", 80, 2)], (rows, errno)
    _clean_replan(tmp_path)

    # The semantics taken out: the view is dropped, with no --allow-data-loss.
    plain = copy.deepcopy(changed)
    plain["exposes"][0].pop("semantics")
    _write(tmp_path, plain)
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    gone = cur.execute(
        f"SHOW SEMANTIC VIEWS LIKE '{_VIEW}' IN SCHEMA {_quoted(live_db)}.{_quoted(_SCHEMA)}"
    ).fetchall()
    assert gone == []
    assert cur.execute(f"SELECT COUNT(*) FROM {_fqn(live_db, 'SITES')}").fetchone()[0] == 3


def _dbt_project(workdir: Path) -> None:
    project = workdir / "transform"
    (project / "models").mkdir(parents=True)
    (project / "dbt_project.yml").write_text(
        'name: garden\nversion: "1.0.0"\nprofile: garden\nmodel-paths: ["models"]\n',
        encoding="utf-8",
    )
    rows = [
        "select 'P1' as SITE_ID, 'NL' as COUNTRY_CODE, 'ann@example.org' as KEEPER_EMAIL, "
        "'open' as STATUS, 10::number(38,0) as VISITS, '2026-01-05'::date as OPENED",
        "select 'P2', 'NL', 'bo@example.org', 'closed', 30, '2026-02-07'::date",
        "select 'P3', 'DE', 'cy@example.org', 'open', 5, '2026-02-09'::date",
    ]
    (project / "models" / "sites.sql").write_text(
        "{{ config(materialized='table', alias='SITES') }}\n" + "\nunion all ".join(rows) + "\n",
        encoding="utf-8",
    )


def _table_created(cur: Any, database: str) -> Any:
    rows = cur.execute(
        f"SHOW TABLES LIKE 'SITES' IN SCHEMA {_quoted(database)}.{_quoted(_SCHEMA)}"
    ).fetchall()
    assert len(rows) == 1, rows
    return rows[0][0]


def test_live_a_dbt_built_table_keeps_the_view_answering(
    sf_connection, live_db, garden_roles, tmp_path: Path
) -> None:
    pytest.importorskip("dbt.adapters.snowflake")
    _dbt_project(tmp_path)
    _write(tmp_path, _contract(live_db, garden_roles, build=True))
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    created, view_created = _table_created(cur, live_db), _view_created(cur, live_db)
    cur.execute(
        f"INSERT INTO {_fqn(live_db, 'COUNTRIES')} (CODE, NAME) VALUES "
        "('NL', 'Netherlands'), ('DE', 'Germany')"
    )

    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _table_created(cur, live_db) != created, "the build did not create the table again"
    assert _view_created(cur, live_db) == view_created
    view = _fqn(live_db)
    rows, errno = _as_role(
        garden_roles["GARDENER"], garden_roles["WAREHOUSE"], _BY_COUNTRY.format(view=view)
    )
    assert errno is None and rows == [("Germany", 5, 1), ("Netherlands", 40, 2)], (rows, errno)
    _clean_replan(tmp_path)
    assert _verify(tmp_path)["status"] == "pass"

    # A second build-mode apply meets the table the first build left.
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    rows, errno = _as_role(
        garden_roles["GARDENER"], garden_roles["WAREHOUSE"], _BY_COUNTRY.format(view=view)
    )
    assert errno is None and rows == [("Germany", 5, 1), ("Netherlands", 40, 2)], (rows, errno)
    assert _verify(tmp_path)["status"] == "pass"


def test_live_a_view_changed_or_dropped_by_hand_is_found_and_put_right(
    sf_connection, live_db, garden_roles, tmp_path: Path
) -> None:
    _write(tmp_path, _contract(live_db, garden_roles))
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    view = _fqn(live_db)

    cur.execute(f"DROP SEMANTIC VIEW {view}")
    dimension = _verify(tmp_path, ok=False)
    assert dimension["status"] == "fail" and "does not exist" in dimension["message"]
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _verify(tmp_path)["status"] == "pass"

    sites, countries = _fqn(live_db, "SITES"), _fqn(live_db, "COUNTRIES")
    cur.execute(
        f'CREATE OR REPLACE SEMANTIC VIEW {view} TABLES ("SITES" AS {sites} PRIMARY KEY '
        f'("SITE_ID"), "COUNTRIES" AS {countries} PRIMARY KEY ("CODE")) '
        'METRICS ("SITES"."VISIT_TOTAL" AS COUNT("SITES"."VISITS")) COPY GRANTS'
    )
    dimension = _verify(tmp_path, ok=False)
    assert dimension["status"] == "fail"
    assert "differs from the contract: dimension" in dimension["message"], dimension
    assert "drop the semantic view and run fluid apply" in dimension["fix"]
    # The message names the first differences and how many more there are; the --out report
    # lists every one. The view made by hand holds none of the dimensions, so they come first,
    # and the changed metric is among the rest.
    assert "which the --out report lists under differences" in dimension["message"], dimension
    differences = dimension["differences"]
    assert len(differences) > 5, differences
    assert any(
        d.startswith('metric SITES.VISIT_TOTAL is \'COUNT("SITES"."VISITS")\', the contract gives')
        for d in differences
    ), differences
    cur.execute(f"DROP SEMANTIC VIEW {view}")
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _verify(tmp_path)["status"] == "pass"

    # A table built again without a column the semantics read: the view no longer answers.
    cur.execute(
        f"CREATE OR REPLACE TABLE {sites} AS SELECT 'P1'::VARCHAR AS SITE_ID, "
        "'NL'::VARCHAR AS COUNTRY_CODE, 'x'::VARCHAR AS KEEPER_EMAIL, 10::NUMBER(38,0) AS VISITS, "
        "'2026-01-05'::DATE AS OPENED"
    )
    dimension = _verify(tmp_path, ok=False)
    assert dimension["status"] == "fail" and "does not answer" in dimension["message"], dimension


def _row_policies(cur: Any, database: str) -> List[Any]:
    """The row access policies set on the sites table."""
    rows = cur.execute(
        f"SELECT POLICY_NAME, POLICY_KIND FROM TABLE({_quoted(database)}.INFORMATION_SCHEMA."
        "POLICY_REFERENCES(REF_ENTITY_NAME => %s, REF_ENTITY_DOMAIN => 'TABLE'))",
        (_fqn(database, "SITES"),),
    ).fetchall()
    return [r for r in rows if r[1] == "ROW_ACCESS_POLICY"]


def test_live_a_forged_contract_gives_a_view_to_the_table_that_fits(
    sf_connection, live_db, tmp_path: Path
) -> None:
    contract = _forged_hubs(tmp_path)
    contract.pop("builds", None)
    contract["metadata"]["owner"]["team"] = "library"
    for expose in contract["exposes"]:
        expose["binding"]["location"].update(database=live_db, schema=_SCHEMA)
    # The contract shares the database and the schema of its source, so an apply creates neither.
    assert contract["packaging"]["containers"]["schema"] == "shared"
    create_container(sf_connection, live_db, _SCHEMA)
    (loans,) = [e for e in contract["exposes"] if e["exposeId"] == "hub_loans"]
    loans["semantics"]["dimensions"].append(
        {
            "name": "loaned_month",
            "type": "time",
            "expr": "LOAN_ID",
            "typeParams": {"timeGranularity": "month"},
        }
    )
    workdir = tmp_path / "run"
    workdir.mkdir()
    _write(workdir, contract)

    _fluid(workdir, "validate", "contract.fluid.yaml")
    _code, applied = _fluid(workdir, "apply", "contract.fluid.yaml", "--yes")
    assert applied.count("no semantic view is written for it") == 1, applied[-3000:]
    assert "exposes[hub_loans] (table HUB_LOANS)" in applied
    assert "not known to be a date, timestamp or time" in applied

    cur = sf_connection.cursor()
    views = cur.execute(
        f"SHOW SEMANTIC VIEWS IN SCHEMA {_quoted(live_db)}.{_quoted(_SCHEMA)}"
    ).fetchall()
    assert [r[1] for r in views] == ["HUB_MEMBERS_SEMANTIC_MODEL"], views
    cur.execute(f"INSERT INTO {_fqn(live_db, 'HUB_MEMBERS')} (MEMBER_ID) VALUES ('M1'), ('M2')")
    view = _fqn(live_db, "HUB_MEMBERS_SEMANTIC_MODEL")
    counted = cur.execute(
        f'SELECT * FROM SEMANTIC_VIEW({view} METRICS "HUB_MEMBERS"."RECORD_COUNT")'
    ).fetchall()
    assert counted == [(2,)]

    report = workdir / "report.json"
    _fluid(workdir, "verify", "contract.fluid.yaml", "--strict", "--out", str(report))
    found = json.loads(report.read_text())["results"]
    assert found["hub_members"]["dimensions"]["semantic_view"]["status"] == "pass"
    _clean_replan(workdir)


def test_live_a_row_filter_on_a_table_with_a_view_stops_until_the_semantics_are_out(
    sf_connection, live_db, garden_roles, tmp_path: Path
) -> None:
    _write(tmp_path, _contract(live_db, garden_roles))
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    created = _view_created(cur, live_db)

    governed = _contract(live_db, garden_roles)
    sites = governed["exposes"][0]
    sites["policy"] = {
        "authz": {"rowFilters": [{"principal": "group:visitors", "where": "STATUS = 'open'"}]}
    }
    _write(tmp_path, governed)
    code, stopped = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes", ok=False)
    assert code != 0, stopped[-3000:]
    assert f"would drop the semantic view {live_db}.{_SCHEMA}.{_VIEW}" in stopped
    assert "which drops the view" in stopped
    assert "Traceback" not in stopped and "Unexpected error" not in stopped
    assert _view_created(cur, live_db) == created
    assert _row_policies(cur, live_db) == []

    sites.pop("semantics")
    _write(tmp_path, governed)
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    gone = cur.execute(
        f"SHOW SEMANTIC VIEWS LIKE '{_VIEW}' IN SCHEMA {_quoted(live_db)}.{_quoted(_SCHEMA)}"
    ).fetchall()
    assert gone == []
    assert len(_row_policies(cur, live_db)) == 1


#: Text that would end a string literal early if its quotes were written as they are.
_QUOTED_TEXTS = ("the site's plot", "the '' two quotes ''", "'; --")


def _described(cur: Any, database: str) -> Dict[Tuple[str, str, str], str]:
    rows = cur.execute(f"DESCRIBE SEMANTIC VIEW {_fqn(database)}").fetchall()
    return {(str(r[0]), str(r[1]), str(r[3])): str(r[4]) for r in rows}


def test_live_quotes_in_a_comment_and_a_synonym_read_back_as_written(
    sf_connection, live_db, tofu_project
) -> None:
    contract = _contract(live_db, {"GARDENER": "UNUSED", "VISITOR": "UNUSED"})
    contract.pop("accessPolicy")
    sites = contract["exposes"][0]
    sites["binding"].pop("principals")
    contract["exposes"] = [sites]
    semantics = sites["semantics"]
    semantics.pop("relationships")
    text = f"Comment: {'. '.join(_QUOTED_TEXTS)}"
    semantics["description"] = text
    semantics["labels"] = {}
    # A contract splits synonyms on ';', so the text that holds one goes into the module.
    slot = "SEMICOLON_SLOT"
    sites["contract"]["schema"][3]["labels"] = {"synonyms": "; ".join((*_QUOTED_TEXTS[:2], slot))}
    module = tofu_project.emit(contract)
    assert module.count(json.dumps(slot)) == 1, module
    (tofu_project.workdir / "main.tf.json").write_text(
        module.replace(json.dumps(slot), json.dumps(_QUOTED_TEXTS[2])), encoding="utf-8"
    )
    for step in (tofu_project.init, tofu_project.plan, tofu_project.apply):
        result = step()
        assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
    cur = sf_connection.cursor()
    shown = cur.execute(
        f"SHOW SEMANTIC VIEWS LIKE '{_VIEW}' IN SCHEMA {_quoted(live_db)}.{_quoted(_SCHEMA)}"
    )
    column = [c[0].lower() for c in shown.description].index("comment")
    assert [row[column] for row in shown.fetchall()] == [text]
    held = _described(cur, live_db)
    assert sorted(json.loads(held[("DIMENSION", "STATUS", "SYNONYMS")])) == sorted(_QUOTED_TEXTS)
