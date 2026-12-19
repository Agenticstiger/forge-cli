# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live Snowflake check of what ``fluid policy compile`` and the sovereignty policy say.

Skipped unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` is set (the one switch every live Snowflake
test honours), snowflake-connector-python is installed, an account is named
(``SNOWFLAKE_ACCOUNT``, or ``SNOWFLAKE_ORGANIZATION_NAME`` with ``SNOWFLAKE_ACCOUNT_NAME``)
and ``SNOWFLAKE_USER`` and ``SNOWFLAKE_WAREHOUSE`` are set with key-pair auth
(``SNOWFLAKE_PRIVATE_KEY_PATH``, optionally ``SNOWFLAKE_PRIVATE_KEY_PASSPHRASE``) or
``SNOWFLAKE_OAUTH_TOKEN``. The role needs CREATE DATABASE. Everything is made in one
throwaway database, ``FLUID_POLICYTEST_<hex>`` (``FLUID_POLICY_LIVE_DB_PREFIX`` names
another prefix), which is dropped at the end.

The compiled bindings are applied as the GRANTs they describe, to database roles, on
tables a database role owns, so the session's own role holds a privilege only through
the database role it is given for each check.
"""

from __future__ import annotations

import os
import uuid
from typing import Any, Dict, Iterator, List

import pytest

try:
    import snowflake.connector

    HAS_SNOWFLAKE = True
except ImportError:  # pragma: no cover - the snowflake extra is not installed
    HAS_SNOWFLAKE = False

from fluid_build.policy.compiler import compile_policy
from fluid_build.policy.sovereignty import (
    SovereigntyValidator,
    binding_region,
    region_jurisdiction_map,
)
from fluid_build.providers._sql_safety import validate_ident
from tests._infrastructure import live_snowflake
from tests.iac._live_snowflake import snowflake_account

REQUIRED_ENV_VARS = ["SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_WAREHOUSE"]
MISSING_ENV_VARS = [
    name
    for name in REQUIRED_ENV_VARS
    if not (snowflake_account(os.environ) if name == "SNOWFLAKE_ACCOUNT" else os.getenv(name))
]
HAS_SECURE_AUTH = bool(
    os.getenv("SNOWFLAKE_PRIVATE_KEY_PATH") or os.getenv("SNOWFLAKE_OAUTH_TOKEN")
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.snowflake,
    pytest.mark.skipif(
        not live_snowflake.switch_is_on()
        or not HAS_SNOWFLAKE
        or bool(MISSING_ENV_VARS)
        or not HAS_SECURE_AUTH,
        reason=(
            "live Snowflake policy test needs FLUID_IAC_LIVE_SNOWFLAKE=1, "
            "snowflake-connector-python, "
            + ", ".join(REQUIRED_ENV_VARS)
            + " (or SNOWFLAKE_ORGANIZATION_NAME and SNOWFLAKE_ACCOUNT_NAME for the account)"
            + " and SNOWFLAKE_PRIVATE_KEY_PATH or SNOWFLAKE_OAUTH_TOKEN"
        ),
    ),
]

ROLES = ("LIBRARIAN", "CATALOGUER", "VISITOR", "KEEPER")


def _connect() -> Any:
    kwargs: Dict[str, Any] = {
        "account": snowflake_account(os.environ),
        "user": os.environ["SNOWFLAKE_USER"],
        "warehouse": os.environ["SNOWFLAKE_WAREHOUSE"],
        "session_parameters": {"QUERY_TAG": "fluid-policy-live-test"},
    }
    if os.getenv("SNOWFLAKE_ROLE"):
        kwargs["role"] = os.environ["SNOWFLAKE_ROLE"]
    if os.getenv("SNOWFLAKE_PRIVATE_KEY_PATH"):
        from cryptography.hazmat.primitives import serialization

        passphrase = os.getenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")
        with open(os.environ["SNOWFLAKE_PRIVATE_KEY_PATH"], "rb") as handle:
            key = serialization.load_pem_private_key(
                handle.read(), password=passphrase.encode() if passphrase else None
            )
        kwargs["private_key"] = key.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        kwargs["authenticator"] = "SNOWFLAKE_JWT"
    else:
        kwargs["token"] = os.environ["SNOWFLAKE_OAUTH_TOKEN"]
        kwargs["authenticator"] = "oauth"
    return snowflake.connector.connect(**kwargs)


def _contract(database: str, region: str, **sovereignty: Any) -> Dict[str, Any]:
    return {
        "sovereignty": {"enforcementMode": "strict", **sovereignty},
        "accessPolicy": {
            "grants": [
                {
                    "principal": "role:LIBRARIAN",
                    "permissions": ["read", "select", "insert", "update"],
                    "resources": ["$.exposes[?(@.exposeId=='loans')]"],
                },
                {
                    "principal": "role:CATALOGUER",
                    "permissions": ["delete"],
                    "resources": ["$.exposes[?(@.exposeId=='members')]"],
                },
                {"principal": "role:VISITOR", "permissions": ["read"], "resources": []},
            ]
        },
        "exposes": [
            {
                "exposeId": expose_id,
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": database,
                        "schema": "LENDING",
                        "table": expose_id.upper(),
                        "region": region,
                    },
                },
            }
            for expose_id in ("loans", "members")
        ],
    }


def _rows(cursor: Any, sql: str) -> List[Dict[str, Any]]:
    cursor.execute(sql)
    columns = [c[0].lower() for c in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _refused(cursor: Any, sql: str) -> bool:
    try:
        cursor.execute(sql)
    except snowflake.connector.errors.ProgrammingError:
        return True
    return False


def scratch_database_name() -> str:
    """``<prefix>_<hex>``: the prefix is ``FLUID_POLICY_LIVE_DB_PREFIX``, which the release gate
    sets to the run's family, or ``FLUID_POLICYTEST``."""
    prefix = os.getenv("FLUID_POLICY_LIVE_DB_PREFIX", "").strip() or "FLUID_POLICYTEST"
    return validate_ident(f"{prefix}_{uuid.uuid4().hex[:6].upper()}")


@pytest.fixture()
def session() -> Iterator[Dict[str, Any]]:
    """A connection, the session's region and role, and a throwaway database."""
    database = scratch_database_name()
    connection = _connect()
    cursor = connection.cursor()
    cursor.execute("select current_region(), current_role()")
    region, role = cursor.fetchone()
    granted: List[str] = []
    try:
        cursor.execute(f"create database {database}")
        yield {
            "cursor": cursor,
            "database": database,
            "region": region,
            "role": role,
            "granted": granted,
        }
    finally:
        for database_role in granted:
            _refused(cursor, f'revoke database role {database}.{database_role} from role "{role}"')
        cursor.execute(f"drop database if exists {database}")
        connection.close()


def test_the_account_region_resolves_and_the_region_lists_read_it(session):
    """The region id ``CURRENT_REGION()`` returns is one the policy can place: it reads as
    a cloud region with a known jurisdiction, an allow list naming it passes, and a deny
    list naming its cloud code refuses it."""
    region = session["region"]
    contract = _contract(session["database"], region, jurisdiction="Global")
    code = binding_region(contract["exposes"][0]["binding"])
    assert region_jurisdiction_map().get(code, "Unknown") != "Unknown"

    allowed = _contract(session["database"], region, jurisdiction="Global", allowedRegions=[region])
    assert SovereigntyValidator().validate(allowed) == (True, [])
    denied = _contract(session["database"], region, jurisdiction="Global", deniedRegions=[code])
    ok, violations = SovereigntyValidator().validate(denied)
    assert ok is False
    assert {v.message for v in violations} == {
        f"Region '{region}' ({code}) is explicitly denied by sovereignty policy"
    }


def test_the_compiled_grants_are_the_privileges_snowflake_holds_and_enforces(session):
    cursor, database = session["cursor"], session["database"]
    bindings, warnings = compile_policy(
        _contract(database, session["region"], jurisdiction="Global")
    )
    assert [w for w in warnings if "role:VISITOR" in w], warnings
    compiled = {(b["principal"].split(":", 1)[1], b["table"]): b["grants"] for b in bindings}
    assert compiled == {
        ("LIBRARIAN", "LOANS"): ["INSERT", "UPDATE", "SELECT"],
        ("CATALOGUER", "MEMBERS"): ["DELETE", "SELECT"],
    }

    loans, members = f"{database}.LENDING.LOANS", f"{database}.LENDING.MEMBERS"
    for sql in (
        f"create schema {database}.LENDING",
        f"create table {loans} (LOAN_ID int, TITLE string)",
        f"insert into {loans} values (1, 'Dune'), (2, 'Emma')",
        f"create table {members} (MEMBER_ID int, NAME string)",
        f"insert into {members} values (1, 'Ada'), (2, 'Grace')",
    ):
        cursor.execute(sql)
    for database_role in ROLES:
        cursor.execute(f"create database role {database}.{database_role}")
        cursor.execute(
            f"grant usage on schema {database}.LENDING to database role {database}.{database_role}"
        )
    for table in (loans, members):
        cursor.execute(f"grant ownership on table {table} to database role {database}.KEEPER")

    # Act as the owner only to apply the bindings, as the GRANTs they describe.
    session["granted"].append("KEEPER")
    cursor.execute(f'grant database role {database}.KEEPER to role "{session["role"]}"')
    for binding in bindings:
        grantee = validate_ident(binding["principal"].split(":", 1)[1])
        privileges = ", ".join(binding["grants"])
        cursor.execute(
            f"grant {privileges} on table {binding['resource_id']} "
            f"to database role {database}.{grantee}"
        )
    # Read while the session can still see the tables: SHOW GRANTS leaves out the
    # grants on objects the session's role cannot see.
    held = {
        database_role: sorted(
            (row["name"].rsplit(".", 1)[-1], row["privilege"])
            for row in _rows(cursor, f"show grants to database role {database}.{database_role}")
            if row["granted_on"] == "TABLE"
        )
        for database_role in ("LIBRARIAN", "CATALOGUER", "VISITOR")
    }
    cursor.execute(f'revoke database role {database}.KEEPER from role "{session["role"]}"')
    session["granted"].remove("KEEPER")
    assert held == {
        "LIBRARIAN": [("LOANS", "INSERT"), ("LOANS", "SELECT"), ("LOANS", "UPDATE")],
        "CATALOGUER": [("MEMBERS", "DELETE"), ("MEMBERS", "SELECT")],
        "VISITOR": [],
    }

    cursor.execute("use secondary roles none")
    checks = {
        "LIBRARIAN": [
            (f"select count(*) from {loans}", False),
            (f"insert into {loans} values (3, 'Kim')", False),
            (f"update {loans} set TITLE = 'Dune I' where LOAN_ID = 1", False),
            (f"delete from {loans} where LOAN_ID = 3", True),
            (f"select count(*) from {members}", True),
        ],
        "CATALOGUER": [
            (f"delete from {members} where MEMBER_ID = 2", False),
            (f"insert into {members} values (3, 'Hedy')", True),
        ],
        "VISITOR": [(f"select count(*) from {loans}", True)],
    }
    for database_role, statements in checks.items():
        session["granted"].append(database_role)
        cursor.execute(
            f'grant database role {database}.{database_role} to role "{session["role"]}"'
        )
        outcome = [(sql, _refused(cursor, sql)) for sql, _ in statements]
        cursor.execute(
            f'revoke database role {database}.{database_role} from role "{session["role"]}"'
        )
        session["granted"].remove(database_role)
        assert outcome == statements, database_role
