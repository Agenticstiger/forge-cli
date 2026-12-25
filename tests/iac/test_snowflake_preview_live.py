# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: ``fluid preview`` makes a private copy of a governed product and drops only its own.

A library's loans table is applied with ``fluid apply`` (a mask and a row filter for a reviewer
role, reader grants for it and for another role). Then ``fluid preview create`` clones it:

* the preview is TRANSIENT, retention 0 and tagged; no copied grant is left on it, on a table, a
  function, a procedure, a semantic view, a stage or another object, one its holder passed on
  included, and the source keeps them all; the reviewer
  reads exactly what it reads on the source (masked, filtered), the other source reader reads
  nothing, and a reviewer with no access to the source reads nothing either;
* ``fluid preview destroy`` refuses an untagged look-alike database and leaves it;
* ``fluid preview sweep --expired`` drops an expired preview, refuses the look-alike once it has
  expired too, and leaves the preview that has not;
* ``fluid preview destroy`` drops that preview from a project with no record of it, through the
  live guard alone, although a tag of it carries a masking policy of another database, which stops
  a plain ``DROP DATABASE``; the sweep does the same.

A second test asks what a role without the account's APPLY privileges may vouch for: it owns every
table, and each one that carries a policy or a tag it cannot account for is held back.

``create`` runs once, because it reads every grant its role holds, and that takes minutes for a
role that owns a lot. What it refuses before its first change (a role with account-level APPLY
privileges, a product without the preview tags) and the dry run of a sweep are in
``tests/providers/test_snowflake_preview.py`` and ``tests/cli/test_preview_cli.py``.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1``. Every database, role and the warehouse are named
from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest
import yaml

from fluid_build.providers.snowflake.connection import SnowflakeConnection

from ._live_snowflake import connect_kwargs
from .conftest import LIVE_NAMES

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    # Past the suite's 10 minutes a test (see above). The signal method fails the test instead of
    # ending the process, so the teardown still drops what the test made.
    pytest.mark.timeout(2400, method="signal"),
]

_SCHEMA = "LENDING"
_TABLE = "LOANS"
_TAGS = ("FLUID_PREVIEW", "FLUID_PREVIEW_PR", "FLUID_PREVIEW_SOURCE", "FLUID_PREVIEW_EXPIRES_AT")


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def preview_roles(sf_connection: Any) -> Iterator[Dict[str, str]]:
    """A reviewer, another reader and a role with no access, granted to the signed-in user, on
    a warehouse of their own; dropped after."""
    stem = f"{LIVE_NAMES.snowflake}_PRV"
    roles = {kind: f"{stem}_{kind}" for kind in ("REVIEW", "OTHER", "NOBODY", "OWNER")}
    warehouse = f"{stem}_WH"
    cur = sf_connection.cursor()
    session_warehouse = cur.execute("SELECT CURRENT_WAREHOUSE()").fetchone()[0]
    try:
        cur.execute(
            f"CREATE WAREHOUSE IF NOT EXISTS {_q(warehouse)} WAREHOUSE_TYPE = 'STANDARD' "
            "WAREHOUSE_SIZE = 'XSMALL' AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE"
        )
        if session_warehouse:
            cur.execute(f"USE WAREHOUSE {_q(session_warehouse)}")
        user = cur.execute("SELECT CURRENT_USER()").fetchone()[0]
        for role in roles.values():
            cur.execute(f"CREATE ROLE IF NOT EXISTS {_q(role)}")
            cur.execute(f"GRANT USAGE ON WAREHOUSE {_q(warehouse)} TO ROLE {_q(role)}")
            cur.execute(f"GRANT ROLE {_q(role)} TO USER {_q(user)}")
        yield {**roles, "WAREHOUSE": warehouse}
    finally:
        for role in roles.values():
            with contextlib.suppress(Exception):
                cur.execute(f"DROP ROLE IF EXISTS {_q(role)}")
        with contextlib.suppress(Exception):
            cur.execute(f"DROP WAREHOUSE IF EXISTS {_q(warehouse)}")
        if session_warehouse:
            with contextlib.suppress(Exception):
                cur.execute(f"USE WAREHOUSE {_q(session_warehouse)}")


def _as_role(role: str, warehouse: str, sql: str) -> Optional[List[Any]]:
    """``sql`` as ``role`` alone; ``None`` when Snowflake refuses it for want of a privilege."""
    import snowflake.connector

    conn = snowflake.connector.connect(**connect_kwargs(os.environ))
    try:
        cur = conn.cursor()
        cur.execute(f"USE ROLE {_q(role)}")
        cur.execute("USE SECONDARY ROLES NONE")
        cur.execute(f"USE WAREHOUSE {_q(warehouse)}")
        try:
            return cur.execute(sql).fetchall()
        except snowflake.connector.errors.ProgrammingError as exc:
            assert exc.errno in (2003, 3001), f"{sql} as {role}: unexpected error {exc.errno}"
            return None
    finally:
        conn.close()


def _contract(database: str, reviewer: str, other: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.preview",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "accessPolicy": {
            "grants": [
                {"principal": f"role:{reviewer}", "permissions": ["read"]},
                {"principal": f"role:{other}", "permissions": ["read"]},
            ]
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
                },
                "contract": {
                    "schema": [
                        {"name": "LOAN_ID", "type": "integer", "required": True},
                        {"name": "MEMBER_EMAIL", "type": "string"},
                        {"name": "BRANCH", "type": "string"},
                    ]
                },
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": f"role:{reviewer}",
                                "columns": ["MEMBER_EMAIL"],
                                "access": "mask",
                                "mask": "last_four",
                            }
                        ],
                        "rowFilters": [
                            {"principal": f"role:{reviewer}", "where": "BRANCH = 'NORTH'"}
                        ],
                    }
                },
            }
        ],
    }


def _fluid(workdir: Path, *args: str, ok: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=workdir,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=900,
    )
    if ok:
        assert (
            done.returncode == 0
        ), f"fluid {' '.join(args)}: {(done.stdout + done.stderr)[-3000:]}"
    return done


def _databases(cur: Any, name: str) -> List[Dict[str, Any]]:
    cur.execute(f"SHOW DATABASES LIKE '{name}'")
    cols = [d[0] for d in cur.description]
    return [
        dict(zip(cols, row, strict=True))
        for row in cur.fetchall()
        if row[cols.index("name")] == name
    ]


@pytest.fixture
def governance(sf_connection: Any) -> Iterator[str]:
    """Another database, ``ACCESS`` in it with a mask and a tag that carries it; dropped after,
    once the mask is off every tag."""
    name = f"{LIVE_NAMES.snowflake}_PRV_GOV"
    cur = sf_connection.cursor()
    try:
        cur.execute(f"CREATE TRANSIENT DATABASE {_q(name)} DATA_RETENTION_TIME_IN_DAYS = 0")
        cur.execute(f"CREATE SCHEMA {_q(name)}.ACCESS")
        cur.execute(
            f"CREATE MASKING POLICY {_q(name)}.ACCESS.M_BY_TAG AS (V VARCHAR) RETURNS VARCHAR -> 'x'"
        )
        cur.execute(f"CREATE TAG {_q(name)}.ACCESS.LEVEL")
        cur.execute(
            f"ALTER TAG {_q(name)}.ACCESS.LEVEL SET MASKING POLICY {_q(name)}.ACCESS.M_BY_TAG"
        )
        yield name
    finally:
        with contextlib.suppress(Exception):
            cur.execute(f"DROP DATABASE IF EXISTS {_q(name)}")


#: More objects of the product, on each of which another reader of the source holds a grant: the
#: kind, its name, what makes it, and the privilege.
_OTHERS = (
    ("TABLE", "RETURNS", "TABLE {}.RETURNS (ID NUMBER)", "SELECT"),
    ("VIEW", "RETURNS_V", "VIEW {0}.RETURNS_V AS SELECT ID FROM {0}.RETURNS", "SELECT"),
    (
        "PROCEDURE",
        "CLOSE_YEAR(NUMBER)",
        "PROCEDURE {}.CLOSE_YEAR(Y NUMBER) RETURNS NUMBER LANGUAGE SQL AS 'BEGIN RETURN 1; END'",
        "USAGE",
    ),
    (
        "FUNCTION",
        "SHELF_OF(NUMBER, VARCHAR)",
        "FUNCTION {}.SHELF_OF(N NUMBER, B VARCHAR DEFAULT 'N') RETURNS NUMBER AS 'N'",
        "USAGE",
    ),
    ("FUNCTION", '"odd name"()', "FUNCTION {}.\"odd name\"() RETURNS NUMBER AS '1'", "USAGE"),
    (
        "SEMANTIC VIEW",
        "MODEL",
        'SEMANTIC VIEW {0}.MODEL TABLES ("R" AS {0}.RETURNS PRIMARY KEY ("ID")) METRICS ("R"."TOTAL" AS SUM("ID"))',
        "SELECT",
    ),
    (
        "STAGE",
        "OPEN_DATA",
        "STAGE {}.OPEN_DATA URL = 's3://snowflake-docs/tutorials/dataloading/'",
        "USAGE",
    ),
    ("SEQUENCE", "IDS", "SEQUENCE {}.IDS", "USAGE"),
    ("FILE FORMAT", "CSV_IN", "FILE FORMAT {}.CSV_IN TYPE = CSV", "USAGE"),
    ("TAG", "SHELF", "TAG {}.SHELF", "APPLY"),
    (
        "TASK",
        "NIGHTLY",
        "TASK {}.NIGHTLY WAREHOUSE = {wh} SCHEDULE = '1440 MINUTE' AS SELECT 1",
        "MONITOR",
    ),
)
#: The kinds whose holder passes the grant on to a third role. That one is no reviewer role:
#: create would find a reviewer's grants by its own list as well.
_PASSED_ON = ("TABLE", "VIEW", "PROCEDURE")
#: Snowflake's error for a grant on a task whose owner may not run one.
_NO_EXECUTE_TASK = 91089


def _held_on(cur: Any, kind: str, name: str) -> List[str]:
    """The roles that hold more than ownership on an object."""
    cur.execute(f"SHOW GRANTS ON {kind} {name}")
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    assert any(r["privilege"] == "OWNERSHIP" for r in rows), (kind, name, rows)
    return sorted(str(r["grantee_name"]) for r in rows if r["privilege"] != "OWNERSHIP")


def _grant_others(
    cur: Any, home: str, roles: Dict[str, str], warehouse: str
) -> Dict[Any, List[str]]:
    """Make :data:`_OTHERS` in the source and grant on each: ``(kind, name)`` to its holders."""
    import snowflake.connector

    held: Dict[Any, List[str]] = {}
    for kind, name, made_by, privilege in _OTHERS:
        cur.execute(f"CREATE {made_by.format(home, wh=_q(warehouse))}")
        grant = f"GRANT {privilege} ON {kind} {home}.{name} TO ROLE "
        option = " WITH GRANT OPTION" if kind in _PASSED_ON else ""
        try:
            cur.execute(f"{grant}{_q(roles['OTHER'])}{option}")
        except snowflake.connector.errors.ProgrammingError as exc:
            assert (kind, exc.errno) == ("TASK", _NO_EXECUTE_TASK), exc
            print("left out: the role may not grant on a task")
            continue
        if kind in _PASSED_ON:
            passed = _as_role(roles["OTHER"], warehouse, f"{grant}{_q(roles['OWNER'])}")
            assert passed is not None, f"{kind} not passed on"
        holders = [roles["OTHER"], *([roles["OWNER"]] if kind in _PASSED_ON else [])]
        held[kind, name] = sorted(holders)
        assert _held_on(cur, kind, f"{home}.{name}") == held[kind, name]
    return held


def _drop(cur: Any, name: str, gov: str) -> None:
    """Teardown: drop ``name``, the masks of ``gov`` off its tags first."""
    with contextlib.suppress(Exception):
        cur.execute(f"SHOW TAGS IN DATABASE {_q(name)}")
        cols = [d[0] for d in cur.description]
        for row in [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]:
            if row["database_name"] != name:
                continue
            tag = f"{_q(name)}.{_q(row['schema_name'])}.{_q(row['name'])}"
            with contextlib.suppress(Exception):
                cur.execute(f"ALTER TAG {tag} UNSET MASKING POLICY {_q(gov)}.ACCESS.M_BY_TAG")
    if "__PR_" in name:
        with contextlib.suppress(Exception):
            cur.execute(f"DROP DATABASE IF EXISTS {_q(name)}")


def _refused_drop(cur: Any, name: str) -> int:
    """The number of Snowflake's error for a plain drop of ``name``."""
    import snowflake.connector

    with pytest.raises(snowflake.connector.errors.ProgrammingError) as refused:
        cur.execute(f"DROP DATABASE {_q(name)}")
    return int(refused.value.errno)


def test_live_a_preview_is_private_and_only_its_own_databases_are_dropped(
    sf_connection, live_db, preview_roles, governance, tmp_path: Path
) -> None:
    roles, warehouse = preview_roles, preview_roles["WAREHOUSE"]
    contract = _contract(live_db, roles["REVIEW"], roles["OTHER"])
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    table = f"{_q(live_db)}.{_q(_SCHEMA)}.{_q(_TABLE)}"
    cur.execute(
        f"INSERT INTO {table} VALUES (1, 'ada@library.test', 'NORTH'), (2, 'bea@library.test', 'SOUTH')"
    )
    home = f"{_q(live_db)}.{_q(_SCHEMA)}"
    preview = f"{live_db}__PR_7"
    expired = f"{live_db}__PR_8"
    look_alike = f"{live_db}__PR_99"
    try:
        for tag in _TAGS:
            allowed = " ALLOWED_VALUES 'true'" if tag == "FLUID_PREVIEW" else ""
            cur.execute(f"CREATE TAG IF NOT EXISTS {home}.{_q(tag)}{allowed}")
        # A tag of the product that carries a mask of another database: the copy keeps both.
        mask = f"{_q(governance)}.ACCESS.M_BY_TAG"
        cur.execute(f"CREATE TAG {home}.LEVEL")
        cur.execute(f"ALTER TAG {home}.LEVEL SET MASKING POLICY {mask}")
        cur.execute(f"CREATE TABLE {home}.SHELVES (CODE VARCHAR WITH TAG ({home}.LEVEL = 'high'))")
        others = _grant_others(cur, home, roles, warehouse)
        # A dynamic table the reviewer reads as well: Snowflake wants it named as one.
        cur.execute(
            f"CREATE DYNAMIC TABLE {home}.NEWEST TARGET_LAG = '1 day' WAREHOUSE = {_q(warehouse)} "
            f"INITIALIZE = ON_SCHEDULE AS SELECT ID FROM {home}.RETURNS"
        )
        for role in (roles["OTHER"], roles["REVIEW"]):
            cur.execute(f"GRANT SELECT ON DYNAMIC TABLE {home}.NEWEST TO ROLE {_q(role)}")
        cur.execute(f"GRANT MONITOR ON DYNAMIC TABLE {home}.NEWEST TO ROLE {_q(roles['OTHER'])}")
        made = _fluid(
            tmp_path,
            "preview",
            "create",
            "contract.fluid.yaml",
            "--pr",
            "7",
            "--allow-governance-role",
            "--reviewer-role",
            roles["REVIEW"],
            "--reviewer-role",
            roles["NOBODY"],
            "--json",
        )
        record = json.loads(made.stdout)
        assert record["privacy"] == "done" and record["databases"][0]["preview"] == preview

        (row,) = _databases(cur, preview)
        assert "TRANSIENT" in str(row["options"]) and str(row["retention_time"]) == "0"
        for tag, value in (
            ("FLUID_PREVIEW", "true"),
            ("FLUID_PREVIEW_PR", "7"),
            ("FLUID_PREVIEW_SOURCE", live_db),
        ):
            got = cur.execute(
                f"SELECT SYSTEM$GET_TAG('{live_db}.{_SCHEMA}.{tag}', '{preview}', 'database')"
            ).fetchone()[0]
            assert got == value, (tag, got)
        privileges = cur.execute(
            f"SELECT GRANTEE, PRIVILEGE_TYPE, TABLE_NAME FROM {_q(preview)}.INFORMATION_SCHEMA.TABLE_PRIVILEGES "
            "WHERE PRIVILEGE_TYPE <> 'OWNERSHIP'"
        ).fetchall()
        assert sorted(privileges) == [
            (roles["REVIEW"], "SELECT", table) for table in (_TABLE, "NEWEST")
        ], privileges
        copied = f"{_q(preview)}.{_q(_SCHEMA)}.NEWEST"
        assert _held_on(cur, "DYNAMIC TABLE", copied) == [roles["REVIEW"]]
        print("create took", record["seconds"], "seconds, objects", len(others) + 3)

        assert record["notes"] == [], record["notes"]
        for (kind, name), holders in others.items():
            assert _held_on(cur, kind, f"{_q(preview)}.{_q(_SCHEMA)}.{name}") == [], (kind, name)
            assert _held_on(cur, kind, f"{home}.{name}") == holders, (kind, name)

        read = f"SELECT LOAN_ID, MEMBER_EMAIL, BRANCH FROM {{db}}.{_q(_SCHEMA)}.{_q(_TABLE)} ORDER BY 1"
        on_source = _as_role(roles["REVIEW"], warehouse, read.format(db=_q(live_db)))
        assert on_source == [(1, "XXXXXtest", "NORTH")]
        assert _as_role(roles["REVIEW"], warehouse, read.format(db=_q(preview))) == on_source
        assert _as_role(roles["OTHER"], warehouse, read.format(db=_q(live_db))) is not None
        assert _as_role(roles["OTHER"], warehouse, read.format(db=_q(preview))) is None
        assert _as_role(roles["NOBODY"], warehouse, read.format(db=_q(preview))) is None

        cur.execute(f"CREATE TRANSIENT DATABASE {_q(look_alike)}")
        refused = _fluid(
            tmp_path, "preview", "destroy", "contract.fluid.yaml", "--pr", "99", ok=False
        )
        assert refused.returncode != 0 and "Refusing to drop" in refused.stdout + refused.stderr
        assert _databases(cur, look_alike) != []

        # An expired preview, tagged by the statement that makes it as ``create`` does, and the
        # look-alike with an expiry that has passed and still no FLUID_PREVIEW tag: the sweep
        # lists both as expired, drops the first, refuses the second and says so. The preview made
        # above has not expired, so the sweep leaves it.
        past = "2026-01-01T00:00:00Z"
        cur.execute(
            f"CREATE TRANSIENT DATABASE {_q(expired)} DATA_RETENTION_TIME_IN_DAYS = 0 WITH TAG ("
            f"{home}.FLUID_PREVIEW = 'true', {home}.FLUID_PREVIEW_PR = '8', "
            f"{home}.FLUID_PREVIEW_SOURCE = '{live_db}', {home}.FLUID_PREVIEW_EXPIRES_AT = '{past}')"
        )
        cur.execute(f"CREATE TAG {_q(expired)}.PUBLIC.LEVEL")
        cur.execute(f"ALTER TAG {_q(expired)}.PUBLIC.LEVEL SET MASKING POLICY {mask}")
        assert _refused_drop(cur, expired) == 391847
        cur.execute(
            f"ALTER DATABASE {_q(look_alike)} SET TAG {home}.FLUID_PREVIEW_EXPIRES_AT = '{past}'"
        )
        swept = _fluid(
            tmp_path, "preview", "sweep", "contract.fluid.yaml", "--expired", "--json", ok=False
        )
        body = json.loads(swept.stdout)
        assert swept.returncode == 1 and body["expired"] == [expired, look_alike], body
        assert body["dropped"] == [expired] and list(body["refused"]) == [look_alike], body
        assert "no FLUID_PREVIEW tag" in body["refused"][look_alike], body
        assert _databases(cur, expired) == []
        assert _databases(cur, look_alike) != [], "the sweep dropped a database it did not make"
        assert _databases(cur, preview) != [], "the sweep dropped a preview that has not expired"

        # As a CI job on a closed pull request does, from a checkout with no record: destroy
        # finds the preview through the contract and the live guard alone.
        assert _refused_drop(cur, preview) == 391847
        shutil.rmtree(tmp_path / ".fluid" / "previews")
        _fluid(tmp_path, "preview", "destroy", "contract.fluid.yaml", "--pr", "7")
        assert _databases(cur, preview) == []
        hangs = cur.execute(
            f"SELECT POLICY_NAME FROM TABLE({_q(live_db)}.INFORMATION_SCHEMA.POLICY_REFERENCES("
            f"REF_ENTITY_NAME => '{home}.LEVEL', REF_ENTITY_DOMAIN => 'tag'))"
        ).fetchall()
        assert hangs == [("M_BY_TAG",)], "the source's own tag lost its mask"
    finally:
        for name in (preview, look_alike, expired, live_db):
            _drop(cur, name, governance)


class _Connection:
    """The two methods of forge's connection a preview session uses, over the connector's own."""

    records = SnowflakeConnection.records

    def __init__(self, conn: Any):
        self._conn = conn

    def execute(self, sql: str) -> List[Any]:
        return self._conn.cursor().execute(sql).fetchall()


#: The tables of the second test: what each carries, and whether its owner can vouch for it.
_VOUCHED = {
    "NOTHING": True,
    "OF_THE_PRODUCT": True,
    "MASKED": False,
    "FILTERED": False,
    "OWN_TAG": False,
    "FAR_TAG": False,
    "FAR_NAMESAKE": False,
}


def test_live_an_owner_vouches_only_for_what_it_can_account_for(
    sf_connection, live_db, preview_roles, governance
) -> None:
    from fluid_build import preview_env as pe
    from fluid_build.cli.preview import _SnowflakeSession
    from fluid_build.providers.snowflake import preview as sp

    owner, warehouse = preview_roles["OWNER"], preview_roles["WAREHOUSE"]
    preview = f"{live_db}__PR_7"
    cur = sf_connection.cursor()
    me = cur.execute("SELECT CURRENT_ROLE()").fetchone()[0]
    home, gov = f"{_q(live_db)}.{_SCHEMA}", f"{_q(governance)}.ACCESS"

    def run(*statements: str) -> None:
        for statement in statements:
            cur.execute(statement)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    record = pe.PreviewRecord(
        pr=7,
        from_env=None,
        contract_id="library.loans.preview",
        created_at=now,
        expires_at=now + timedelta(hours=1),
        at=None,
        role=owner,
        reviewer_roles=(),
        tag_home=(live_db, _SCHEMA),
        databases=(pe.PreviewDatabase(live_db, preview, (_SCHEMA,)),),
        privacy="pending",
    )

    def parity(role: str) -> "sp.Parity":
        """What create reads of the two databases, as ``role`` alone."""
        import snowflake.connector

        conn = snowflake.connector.connect(**connect_kwargs(os.environ))
        try:
            session = _SnowflakeSession(_Connection(conn))
            session.execute(f"USE ROLE {_q(role)}")
            session.execute(f"USE WAREHOUSE {_q(warehouse)}")
            sp.begin(session)
            running = sp.role_closure(session, role)
            check = sp._TagCheck.of(running, record)
            assert check.own is not None, f"{role} holds the account's APPLY privileges"
            return sp.parity_of(session, live_db, preview, (_SCHEMA,), running, check)
        finally:
            conn.close()

    try:
        run(
            f"GRANT ROLE {_q(owner)} TO ROLE {_q(me)}",
            f"CREATE TRANSIENT DATABASE IF NOT EXISTS {_q(live_db)} DATA_RETENTION_TIME_IN_DAYS = 0",
            f"CREATE SCHEMA {home}",
            f"CREATE ROW ACCESS POLICY {gov}.R AS (V VARCHAR) RETURNS BOOLEAN -> TRUE",
            f"CREATE TAG {gov}.FLUID_PRODUCT_ID",
            f"CREATE TAG {home}.FLUID_PRODUCT_ID",
            f"CREATE TAG {home}.LEVEL",
            *(f"CREATE TABLE {home}.{table} (A VARCHAR)" for table in _VOUCHED),
            f"CREATE VIEW {home}.OVER_NOTHING AS SELECT A FROM {home}.NOTHING",
            f"ALTER TABLE {home}.MASKED MODIFY COLUMN A SET MASKING POLICY {gov}.M_BY_TAG",
            f"ALTER TABLE {home}.FILTERED ADD ROW ACCESS POLICY {gov}.R ON (A)",
            f"ALTER TABLE {home}.OF_THE_PRODUCT SET TAG {home}.FLUID_PRODUCT_ID = 'loans'",
            f"ALTER TABLE {home}.OWN_TAG MODIFY COLUMN A SET TAG {home}.LEVEL = 'high'",
            f"ALTER TABLE {home}.FAR_TAG MODIFY COLUMN A SET TAG {gov}.LEVEL = 'high'",
            f"ALTER TABLE {home}.FAR_NAMESAKE SET TAG {gov}.FLUID_PRODUCT_ID = 'loans'",
            f"CREATE TRANSIENT DATABASE {_q(preview)} DATA_RETENTION_TIME_IN_DAYS = 0",
            f"CREATE SCHEMA {_q(preview)}.{_SCHEMA} CLONE {home}",
        )
        for database in (live_db, preview):
            schema = f"{_q(database)}.{_SCHEMA}"
            run(
                f"GRANT OWNERSHIP ON ALL TABLES IN SCHEMA {schema} TO ROLE {_q(owner)}",
                f"GRANT OWNERSHIP ON ALL VIEWS IN SCHEMA {schema} TO ROLE {_q(owner)}",
                f"GRANT OWNERSHIP ON SCHEMA {schema} TO ROLE {_q(owner)}",
                f"GRANT OWNERSHIP ON DATABASE {_q(database)} TO ROLE {_q(owner)}",
            )
        held = {(_SCHEMA, table) for table, passes in _VOUCHED.items() if not passes}

        def far(verb: str) -> None:
            to = "TO" if verb == "GRANT" else "FROM"
            run(
                f"{verb} USAGE ON DATABASE {_q(governance)} {to} ROLE {_q(owner)}",
                f"{verb} USAGE ON SCHEMA {gov} {to} ROLE {_q(owner)}",
            )

        # With and without USAGE where the policies are: a tag shows its name, or does not.
        for verb in ("GRANT", "REVOKE"):
            far(verb)
            seen = parity(owner)
            print(verb, dict(seen.failing), dict(seen.schemas), seen.database)
            assert set(seen.failing) == held, (verb, seen.failing)
            assert not seen.schemas and seen.database is None, (verb, seen)

        run(
            *(
                f"ALTER SCHEMA {_q(d)}.{_SCHEMA} SET TAG {gov}.LEVEL = 'high'"
                for d in (live_db, preview)
            )
        )
        for verb in ("GRANT", "REVOKE"):
            far(verb)
            seen = parity(owner)
            print(verb, "schema", dict(seen.schemas))
            assert set(seen.schemas) == {_SCHEMA}, (verb, seen)
        run(f"ALTER DATABASE {_q(live_db)} SET TAG {gov}.LEVEL = 'high'")
        for verb in ("GRANT", "REVOKE"):
            far(verb)
            seen = parity(owner)
            print(verb, "database", seen.database)
            assert seen.database is not None, (verb, seen)
    finally:
        # The tags of ``governance`` go with it; its own drop needs no reference to be left.
        for name in (preview, live_db):
            with contextlib.suppress(Exception):
                cur.execute(f"DROP DATABASE IF EXISTS {_q(name)}")
