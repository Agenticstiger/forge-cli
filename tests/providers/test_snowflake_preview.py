# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid preview`` on Snowflake, offline: the SQL a preview runs, in order, against a scripted
session that fails on any query it was not told about, and every refusal on its way."""

from __future__ import annotations

import copy
import dataclasses
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import pytest

from fluid_build import preview_env as pe
from fluid_build.providers.snowflake import preview as sp

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
HOME = ("LIBRARY", "LENDING")
P = "LIBRARY__PR_7"
Rows = List[Dict[str, Any]]
Answer = Union[Rows, Callable[[str], Rows], Exception]


class FakeSession:
    """Answers each query from the first pattern that matches it, fails on any other, and
    records every statement."""

    def __init__(self, answers: Sequence[Tuple[str, Answer]]):
        self.answers = list(answers)
        self.queries: List[str] = []
        self.executed: List[str] = []
        self.fail_on: Optional[Tuple[str, Exception]] = None
        self.on_execute: List[Callable[[str], None]] = []
        self.log: List[Tuple[str, str]] = []

    def query(self, sql: str) -> Rows:
        self.queries.append(sql)
        self.log.append(("query", sql))
        for pattern, answer in self.answers:
            if re.search(pattern, sql):
                if isinstance(answer, Exception):
                    raise answer
                return answer(sql) if callable(answer) else copy.deepcopy(answer)
        raise AssertionError(f"unexpected query: {sql}")

    def execute(self, sql: str) -> None:
        if self.fail_on and re.search(self.fail_on[0], sql):
            raise self.fail_on[1]
        self.executed.append(sql)
        self.log.append(("execute", sql))
        for hook in self.on_execute:
            hook(sql)


def _contract(**over: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "LIBRARY", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }
    contract.update(over)
    return contract


def _target() -> sp.Target:
    return sp.target_of(_contract())


class TestTarget:
    def test_the_bound_schema_and_the_tag_home_are_found(self) -> None:
        target = _target()
        assert target.schemas == (sp.SourceSchema("LIBRARY", "LENDING", ("LOANS",)),)
        assert target.tag_home == HOME
        assert target.databases == ("LIBRARY",)

    def test_another_platform_is_refused(self) -> None:
        contract = _contract()
        contract["exposes"].append(
            {"exposeId": "x", "kind": "table", "binding": {"platform": "aws", "location": {}}}
        )
        with pytest.raises(sp.PreviewRefusal, match="bound to aws"):
            sp.target_of(contract)

    def test_a_shared_pool_database_is_refused(self) -> None:
        contract = _contract(
            packaging={"mode": "shared", "pool": "LIBRARY", "containers": {"database": "shared"}}
        )
        with pytest.raises(sp.PreviewRefusal, match="does not own"):
            sp.target_of(contract)

    @pytest.mark.parametrize("schema", ["PUBLIC", "INFORMATION_SCHEMA"])
    def test_a_schema_every_new_database_has_is_refused(self, schema: str) -> None:
        contract = _contract()
        contract["exposes"][0]["binding"]["location"]["schema"] = schema
        with pytest.raises(sp.PreviewRefusal, match="from the start") as caught:
            sp.target_of(contract)
        assert f"exposes[0] is bound to LIBRARY.{schema}." in caught.value.message

    def test_the_snowflake_database_is_no_source(self) -> None:
        contract = _contract()
        contract["exposes"][0]["binding"]["location"]["database"] = "SNOWFLAKE"
        with pytest.raises(sp.PreviewRefusal, match="keeps for itself"):
            sp.target_of(contract)

    def test_a_session_without_a_warehouse_is_refused_before_any_change(self) -> None:
        account = Snowflake()
        account.extra.append(
            (r"INFORMATION_SCHEMA\.SCHEMATA", RuntimeError("000606 No active warehouse"))
        )
        session = account.session()
        options = sp.CreateOptions(pr=7, ttl=timedelta(hours=72), from_env="prod")
        with pytest.raises(sp.PreviewRefusal, match="needs a warehouse"):
            sp.create(
                session, _contract(), _target(), options, now=NOW, on_record=lambda _record: None
            )
        assert not [s for s in session.executed if s.startswith("CREATE")]

    def test_a_lower_case_name_is_refused(self) -> None:
        contract = _contract()
        contract["exposes"][0]["binding"]["location"]["schema"] = "lending"
        with pytest.raises(sp.PreviewRefusal, match="upper-case unquoted"):
            sp.target_of(contract)


def _closure_rows(grants: Dict[str, Rows]) -> Callable[[str], Rows]:
    def answer(sql: str) -> Rows:
        found = re.search(r"SHOW GRANTS TO (?:DATABASE )?ROLE (.+)$", sql)
        key = found.group(1).replace('"', "") if found else ""
        return copy.deepcopy(grants.get(key, []))

    return answer


def _role(name: str) -> Dict[str, Any]:
    return {"privilege": "USAGE", "granted_on": "ROLE", "name": name}


class TestRoles:
    def test_a_database_role_of_snowflake_still_counts_to_the_hierarchy_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sp, "_MAX_ROLES", 3)
        rows = [
            {"privilege": "USAGE", "granted_on": "DATABASE_ROLE", "name": f"SNOWFLAKE.R{i}"}
            for i in range(3)
        ]
        session = FakeSession([(r"SHOW GRANTS TO", _closure_rows({"DEPLOY": rows}))])
        with pytest.raises(sp.PreviewRefusal, match="more than 3 roles"):
            sp.role_closure(session, "DEPLOY")

    def test_a_database_role_of_snowflake_is_held_but_its_grants_are_not_read(self) -> None:
        def held(name: str) -> Dict[str, Any]:
            return {"privilege": "USAGE", "granted_on": "DATABASE_ROLE", "name": name}

        names = [
            "SNOWFLAKE.CORTEX_USER",
            '"SNOWFLAKE".ML_USER',
            '"SNOWFLAKE.X".ROLE',
            "SNOWFLAKE_X.ROLE",
            '"snowflake".ROLE',
            "LIBRARY.READERS",
        ]
        session = FakeSession(
            [(r"SHOW GRANTS TO", _closure_rows({"DEPLOY": [held(n) for n in names]}))]
        )
        closure = sp.role_closure(session, "DEPLOY")
        assert set(closure.database_roles) == {n.replace('"', "") for n in names}
        read = {q.rsplit(" ", 1)[1] for q in session.queries if "DATABASE ROLE" in q}
        assert read == {
            '"SNOWFLAKE"."X.ROLE"',
            '"SNOWFLAKE_X"."ROLE"',
            '"snowflake"."ROLE"',
            '"LIBRARY"."READERS"',
        }

    def test_the_walk_follows_roles_database_roles_and_public(self) -> None:
        session = FakeSession(
            [
                (
                    "SHOW GRANTS TO",
                    _closure_rows(
                        {
                            "DEPLOY": [_role("MIDDLE")],
                            "MIDDLE": [
                                {
                                    "privilege": "USAGE",
                                    "granted_on": "DATABASE_ROLE",
                                    "name": "LIBRARY.READERS",
                                }
                            ],
                            "LIBRARY.READERS": [
                                {
                                    "privilege": "SELECT",
                                    "granted_on": "TABLE",
                                    "name": "LIBRARY.LENDING.LOANS",
                                }
                            ],
                        }
                    ),
                )
            ]
        )
        closure = sp.role_closure(session, "DEPLOY")
        assert closure.roles == ("DEPLOY", "MIDDLE", "PUBLIC")
        assert closure.database_roles == ("LIBRARY.READERS",)
        assert any(g["holder"] == "LIBRARY.READERS" for g in closure.grants)
        assert 'SHOW GRANTS TO DATABASE ROLE "LIBRARY"."READERS"' in session.queries

    def test_an_administrator_role_held_through_the_hierarchy_is_refused(self) -> None:
        session = FakeSession(
            [
                (
                    "SHOW GRANTS TO",
                    _closure_rows(
                        {"DEPLOY": [_role("SYSADMIN")], "SYSADMIN": [_role("SECURITYADMIN")]}
                    ),
                )
            ]
        )
        closure = sp.role_closure(session, "DEPLOY")
        with pytest.raises(sp.PreviewRefusal, match="SECURITYADMIN") as caught:
            sp.check_running_role(closure, allow_governance_role=True)
        assert caught.value.event == "preview_role_refused"

    def test_an_account_apply_policy_privilege_is_refused_unless_allowed(self) -> None:
        grants = {
            "DEPLOY": [{"privilege": "APPLY MASKING POLICY", "granted_on": "ACCOUNT", "name": "X"}]
        }
        closure = sp.role_closure(
            FakeSession([("SHOW GRANTS TO", _closure_rows(grants))]), "DEPLOY"
        )
        with pytest.raises(sp.PreviewRefusal, match="APPLY MASKING POLICY") as caught:
            sp.check_running_role(closure, allow_governance_role=False)
        assert "--allow-governance-role" in " ".join(caught.value.suggestions)
        sp.check_running_role(closure, allow_governance_role=True)

    def test_a_hierarchy_too_large_to_read_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sp, "_MAX_ROLES", 3)
        chain = {f"R{i}": [_role(f"R{i + 1}")] for i in range(10)}
        with pytest.raises(sp.PreviewRefusal, match="more than 3 roles"):
            sp.role_closure(FakeSession([("SHOW GRANTS TO", _closure_rows(chain))]), "R0")


def _owner(name: str, on: str = "DATABASE") -> Dict[str, Any]:
    return {
        "privilege": "OWNERSHIP",
        "granted_on": on,
        "name": name,
        "granted_to": "ROLE",
        "grantee_name": "DEPLOY",
    }


def _tables(rows: Rows) -> Callable[[str], Rows]:
    return lambda sql: copy.deepcopy(rows)


class Snowflake:
    """A scripted account: a source LIBRARY.LENDING with LOANS, a preview that exists once its
    CREATE ran, and grants that the statements change."""

    def __init__(self, *, objects: Optional[Rows] = None, copied: Optional[Rows] = None):
        self.objects = objects or [
            {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"}
        ]
        self.preview_made = False
        self.copied: Rows = copy.deepcopy(copied or [])  # grants on its tables but ownership
        self.on_preview: Rows = []  # SHOW GRANTS ON DATABASE / SCHEMA rows but ownership
        self.closures: Dict[str, Rows] = {"DEPLOY": [], "PUBLIC": [], "REVIEW": [], "OTHER": []}
        self.source_grants: Dict[str, Rows] = {}
        self.policies: Dict[str, Rows] = {}
        self.extra: List[Tuple[str, Answer]] = []
        self.revoke_fails = False
        self.bodies: Dict[str, str] = {}
        self.container_tags: Dict[str, Rows] = {}
        self.views: Dict[str, str] = {}  # the query of a view, by its full name
        self.definitions: Dict[str, Answer] = {}  # what GET_DDL gives, by full name
        self.tags: Dict[str, Rows] = {}  # the tags of a table or view, by its full name
        self.columns: Dict[str, List[str]] = {}  # those of a table or view, by its full name

    def execute(self, sql: str) -> None:
        if sql.startswith("CREATE TRANSIENT DATABASE"):
            self.preview_made = True
        if sql.startswith("REVOKE"):
            found = re.match(r'REVOKE (\w+) ON (.+?) (\S+) FROM ROLE "?([^" ]+)"?( CASCADE)?$', sql)
            if found:
                privilege, on, name, holder, _cascade = found.groups()
                plain = name.replace('"', "")
                self.copied = [
                    r
                    for r in self.copied
                    if not (
                        r["grantee"] == holder
                        and r["privilege_type"] == privilege
                        and plain.endswith("." + r["table_name"])
                    )
                ]
                self.on_preview = [
                    r
                    for r in self.on_preview
                    if (r["grantee_name"], r["privilege"], r["on"]) != (holder, privilege, on)
                ]
                for key in self.closures:
                    self.closures[key] = [
                        g
                        for g in self.closures[key]
                        if g.get("name", "").replace('"', "") != plain or key != holder
                    ]
        if sql.startswith("GRANT USAGE ON DATABASE") or sql.startswith("GRANT USAGE ON SCHEMA"):
            role = re.search(r'TO ROLE "([^"]+)"', sql).group(1)  # type: ignore[union-attr]
            self.on_preview.append(
                {
                    "privilege": "USAGE",
                    "granted_to": "ROLE",
                    "grantee_name": role,
                    "on": sql.split(" ")[3],
                }
            )
        if sql.startswith("GRANT SELECT ON"):
            target, role = sql.split(" TO ROLE ")
            name = target.rsplit(".", 1)[1].strip('"')
            self.copied.append(
                {
                    "grantee": role.strip('"'),
                    "privilege_type": "SELECT",
                    "table_schema": "LENDING",
                    "table_name": name,
                }
            )

    def answers(self) -> List[Tuple[str, Answer]]:
        def databases(sql: str) -> Rows:
            like = re.search(r"LIKE '([^']+)'", sql).group(1)  # type: ignore[union-attr]
            if like == "LIBRARY":
                return [{"name": "LIBRARY", "options": ""}]
            if like == P and self.preview_made:
                return [{"name": P, "options": "TRANSIENT"}]
            return []

        def grants_on(sql: str) -> Rows:
            target = sql.rsplit(" ", 1)[1].replace('"', "")
            if target in (P, f"{P}.LENDING"):
                on = "DATABASE" if target == P else "SCHEMA"
                return [_owner(target, on)] + [
                    dict(r) for r in self.on_preview if r.get("on") == on
                ]
            if re.match(r"\w+__PR_7\.", target):
                kept = [_owner(target, "OBJECT")]
                if not re.match(
                    r"SHOW GRANTS ON (DYNAMIC |EXTERNAL |EVENT |MATERIALIZED )?(TABLE|VIEW)", sql
                ):
                    return kept
                return kept + [
                    _grant(r["privilege_type"], r["grantee"])
                    for r in self.copied
                    if target.endswith("." + r["table_name"])
                ]
            return copy.deepcopy(self.source_grants.get(target, []))

        def table_privileges(sql: str) -> Rows:
            owned = [
                {
                    "grantee": "DEPLOY",
                    "privilege_type": "OWNERSHIP",
                    "table_schema": o["table_schema"],
                    "table_name": o["table_name"],
                }
                for o in self.objects
            ]
            return owned + copy.deepcopy(self.copied)

        def policies(sql: str) -> Rows:
            name = re.search(r"REF_ENTITY_NAME => '([^']+)'", sql).group(1)  # type: ignore[union-attr]
            return copy.deepcopy(self.policies.get(name.replace('"', ""), []))

        def describe(sql: str) -> Rows:
            name = sql.rsplit(" ", 1)[1].replace('"', "")
            body = self.bodies.get(name, "'body of " + name.rsplit(".", 1)[1] + "'")
            return [{"signature": "(V VARCHAR)", "return_type": "VARCHAR", "body": body}]

        def views(sql: str) -> Rows:
            scope = sql.rsplit(" ", 1)[1].replace('"', "")
            return [
                {
                    "name": o["table_name"],
                    "text": f"CREATE VIEW {scope}.{o['table_name']} AS "
                    + self.views.get(f"{scope}.{o['table_name']}", "SELECT L.* FROM LOANS L"),
                }
                for o in self.objects
                if "VIEW" in o["table_type"]
            ]

        def columns(sql: str) -> Rows:
            database = re.search(r'FROM "([^"]+)"', sql).group(1)  # type: ignore[union-attr]
            return [
                {"table_schema": schema, "table_name": name, "column_name": column}
                for schema, name in ((o["table_schema"], o["table_name"]) for o in self.objects)
                for column in self.columns.get(f"{database}.{schema}.{name}", ["LOAN_ID"])
            ]

        def tag_refs(sql: str) -> Rows:
            name = re.search(r"TAG_REFERENCES\('([^']+)'", sql).group(1)  # type: ignore[union-attr]
            if not name.startswith('"'):
                return copy.deepcopy(self.container_tags.get(name, []))
            # Of a table or view: one function answers for the object, the other for its columns.
            asked = {
                level
                for function, level in (("REFERENCES", "TABLE"), ("ALL_COLUMNS", "COLUMN"))
                if f"{function}('" in sql
            }
            return [
                dict(r)
                for r in self.tags.get(name.replace('"', ""), [])
                if ("COLUMN" if r["level"] == "COLUMN" else "TABLE") in asked
            ]

        def definition(sql: str) -> Rows:
            kind, name = re.search(r"GET_DDL\('(\w+)', '([^']+)'\)", sql).groups()  # type: ignore[union-attr]
            plain = name.replace('"', "")
            answer = self.definitions.get(plain, [{"ddl": f"create or replace {kind} {plain};"}])
            if isinstance(answer, Exception):
                raise answer
            return copy.deepcopy(answer)  # type: ignore[arg-type]

        return self.extra + [
            (r"SELECT CURRENT_ROLE", [{"role": "DEPLOY"}]),
            (r"SHOW GRANTS TO", lambda sql: _closure_rows(self.closures)(sql)),
            (r"INFORMATION_SCHEMA\.SCHEMATA LIMIT 1", [{"schema_name": "LENDING"}]),
            (r"SHOW DATABASES LIKE", databases),
            (r"SHOW SCHEMAS LIKE 'LENDING' IN DATABASE", [{"name": "LENDING"}]),
            (r"SHOW SCHEMAS IN DATABASE", [{"name": "LENDING"}, {"name": "PUBLIC"}]),
            (r"SHOW TABLES IN SCHEMA", [{"name": "LOANS"}]),
            (r"SHOW VIEWS IN SCHEMA", views),
            (r"SHOW SEMANTIC VIEWS IN SCHEMA", []),
            (r"SHOW TAGS IN SCHEMA", [{"name": t} for t in sp.PREVIEW_TAGS]),
            (r"INFORMATION_SCHEMA.TABLES", _tables(self.objects)),
            (r"INFORMATION_SCHEMA\.COLUMNS", columns),
            (r"TABLE_PRIVILEGES", table_privileges),
            (r"SHOW GRANTS ON", grants_on),
            (r"POLICY_REFERENCES", policies),
            (r"^DESCRIBE ", describe),
            (r"TAG_REFERENCES\(", tag_refs),
            (r"GET_DDL\(", definition),
            (r"SHOW (MASKING|ROW ACCESS) POLICIES", []),
            (
                r"SHOW (STAGES|SEQUENCES|FILE FORMATS|STREAMS|TASKS|ALERTS|PIPES|SECRETS) IN SCHEMA",
                [],
            ),
            (r"SHOW EXTERNAL FUNCTIONS", []),
            (r"SHOW USER (FUNCTIONS|PROCEDURES)", []),
            (r"SYSTEM\$GET_TAG", lambda sql: [{"value": _tag_of(sql)}]),
        ]

    def session(self) -> FakeSession:
        session = FakeSession(self.answers())
        session.on_execute.append(self.execute)
        return session


def _tag_of(sql: str) -> Optional[str]:
    tag = re.search(r"SYSTEM\$GET_TAG\('LIBRARY\.LENDING\.(\w+)'", sql).group(1)  # type: ignore[union-attr]
    return {
        "FLUID_PREVIEW": "true",
        "FLUID_PREVIEW_PR": "7",
        "FLUID_PREVIEW_SOURCE": "LIBRARY",
    }.get(tag)


def _semantic_views(**over: Optional[str]) -> List[Tuple[str, Answer]]:
    """The answers for a preview that holds these semantic views, each over a table of the
    database given; ``None``: one that cannot be read."""

    def described(sql: str) -> Rows:
        database = over[sql.rsplit(".", 1)[1].strip('"')]
        if database is None:
            raise RuntimeError("Insufficient privileges")
        return [
            {"property": "BASE_TABLE_DATABASE_NAME", "property_value": database},
            {"property": "BASE_TABLE_SCHEMA_NAME", "property_value": "LENDING"},
            {"property": "BASE_TABLE_NAME", "property_value": "LOANS"},
        ]

    return [
        (r"SHOW SEMANTIC VIEWS IN SCHEMA", [{"name": name} for name in over]),
        (r"^DESCRIBE SEMANTIC VIEW", described),
    ]


def _create(session: FakeSession, **options: Any) -> sp.CreateResult:
    defaults = dict(pr=7, ttl=timedelta(hours=72), from_env="prod")
    defaults.update(options)
    return sp.create(session, _contract(), _target(), sp.CreateOptions(**defaults), now=NOW)


def _analyst_select() -> Rows:
    return [
        {
            "grantee": "ANALYST",
            "privilege_type": "SELECT",
            "table_schema": "LENDING",
            "table_name": "LOANS",
        }
    ]


def _shared() -> Snowflake:
    """A preview made earlier: REVIEW holds USAGE on it and SELECT on its table, and ANALYST a
    SELECT that opens nothing."""
    account = Snowflake(copied=_analyst_select())
    account.copied.append({**_analyst_select()[0], "grantee": "REVIEW"})
    account.preview_made = True
    account.on_preview = [
        {"privilege": "USAGE", "granted_to": "ROLE", "grantee_name": "REVIEW", "on": on}
        for on in ("DATABASE", "SCHEMA")
    ]
    return account


def _held(account: Snowflake) -> List[str]:
    """Every grant on the scripted preview but ownership."""
    return [f"{r['grantee_name']} {r['privilege']} {r['on']}" for r in account.on_preview] + [
        f"{r['grantee']} {r['privilege_type']} {r['table_name']}" for r in account.copied
    ]


#: A grant on a preview object whose name ``create`` does not revoke from: the walk of a
#: reviewer's roles stops at it.
ODD_NAME = {
    "privilege": "USAGE",
    "granted_on": "MODEL",
    "name": f'{P}.LENDING."odd name"',
}


class TestCreate:
    def test_the_preview_is_created_tagged_cloned_by_schema_and_kept_private(self) -> None:
        account = Snowflake(copied=_analyst_select())
        session = account.session()
        result = _create(session)
        assert session.executed[:6] == [
            "USE SECONDARY ROLES NONE",
            "ALTER SESSION SET MULTI_STATEMENT_COUNT = 1",
            f'CREATE TRANSIENT DATABASE "{P}" DATA_RETENTION_TIME_IN_DAYS = 0 WITH TAG ('
            '"LIBRARY"."LENDING"."FLUID_PREVIEW" = \'true\', '
            '"LIBRARY"."LENDING"."FLUID_PREVIEW_PR" = \'7\', '
            '"LIBRARY"."LENDING"."FLUID_PREVIEW_SOURCE" = \'LIBRARY\', '
            '"LIBRARY"."LENDING"."FLUID_PREVIEW_EXPIRES_AT" = \'2026-12-25T09:00:00Z\')',
            f'CREATE SCHEMA "{P}"."LENDING" CLONE "LIBRARY"."LENDING"',
            f'ALTER SCHEMA "{P}"."LENDING" SET DATA_RETENTION_TIME_IN_DAYS = 0',
            f'REVOKE SELECT ON TABLE "{P}"."LENDING"."LOANS" FROM ROLE "ANALYST" CASCADE',
        ]
        assert not any(s.startswith("GRANT") for s in session.executed)
        record = result.record
        assert record.privacy == "done" and record.env == "pr-7"
        assert record.databases == (pe.PreviewDatabase("LIBRARY", P, ("LENDING",)),)
        assert record.expires_at == NOW + timedelta(hours=72) and record.role == "DEPLOY"

    def test_every_check_runs_before_the_first_change(self) -> None:
        session = Snowflake().session()
        _create(session)
        first = next(
            i
            for i, (kind, sql) in enumerate(session.log)
            if kind == "execute" and sql.startswith("CREATE")
        )
        before = [sql for kind, sql in session.log[:first] if kind == "query"]
        for check in (
            "CURRENT_ROLE",
            "SHOW GRANTS TO ROLE",
            "SHOW TABLES IN SCHEMA",
            "SHOW TAGS IN SCHEMA",
            f"LIKE '{P}'",
        ):
            assert any(check in sql for sql in before), check

    def test_missing_tags_are_refused_with_the_lines_that_create_them(self) -> None:
        account = Snowflake()
        account.extra.append((r"SHOW TAGS IN SCHEMA", [{"name": "FLUID_PREVIEW"}]))
        session = account.session()
        with pytest.raises(sp.PreviewRefusal) as caught:
            _create(session)
        assert caught.value.event == "preview_tags_missing"
        assert (
            "FLUID_PREVIEW_PR, FLUID_PREVIEW_SOURCE, FLUID_PREVIEW_EXPIRES_AT"
            in caught.value.message
        )
        assert (
            'CREATE TAG IF NOT EXISTS "LIBRARY"."LENDING"."FLUID_PREVIEW" ALLOWED_VALUES \'true\';'
            in caught.value.suggestions
        )
        assert not [s for s in session.executed if s.startswith("CREATE")]

    def test_a_bound_table_the_role_cannot_see_is_refused(self) -> None:
        account = Snowflake()
        account.extra.append((r"SHOW TABLES IN SCHEMA", []))
        with pytest.raises(sp.PreviewRefusal, match="LIBRARY.LENDING.LOANS") as caught:
            _create(account.session())
        assert caught.value.event == "preview_source_missing"

    def test_a_running_role_that_is_not_an_unquoted_name_is_refused_before_any_change(self) -> None:
        account = Snowflake()
        account.extra.append((r"SELECT CURRENT_ROLE", [{"role": "Deploy-Role"}]))
        session = account.session()
        with pytest.raises(sp.PreviewRefusal, match="upper-case unquoted"):
            _create(session)
        assert session.executed == [
            "USE SECONDARY ROLES NONE",
            "ALTER SESSION SET MULTI_STATEMENT_COUNT = 1",
        ]

    def test_a_reviewer_whose_grants_cannot_be_read_is_refused_before_any_change(self) -> None:
        account = Snowflake()
        account.extra.append(
            (r'SHOW GRANTS TO ROLE "REVIEW"', RuntimeError("003001 insufficient privileges"))
        )
        session = account.session()
        with pytest.raises(sp.PreviewRefusal) as caught:
            _create(session, reviewer_roles=("REVIEW",))
        assert caught.value.event == "preview_reviewer_unreadable"
        assert session.executed == [
            "USE SECONDARY ROLES NONE",
            "ALTER SESSION SET MULTI_STATEMENT_COUNT = 1",
        ]

    def test_an_existing_preview_is_refused_without_reuse(self) -> None:
        account = Snowflake()
        account.preview_made = True
        with pytest.raises(sp.PreviewRefusal, match="already exists") as caught:
            _create(account.session())
        assert "--reuse" in " ".join(caught.value.suggestions)

    def test_reuse_keeps_the_preview_clones_new_schemas_moves_its_expiry_and_revokes_old_usage(
        self,
    ) -> None:
        account = Snowflake()
        account.preview_made = True
        account.on_preview = [
            {
                "privilege": "USAGE",
                "granted_to": "ROLE",
                "grantee_name": "OLD_REVIEW",
                "on": "DATABASE",
            }
        ]
        account.extra.append((r"SHOW SCHEMAS IN DATABASE", [{"name": "PUBLIC"}]))
        session = account.session()
        _create(session, reuse=True)
        assert not any(s.startswith("CREATE TRANSIENT DATABASE") for s in session.executed)
        assert f'CREATE SCHEMA "{P}"."LENDING" CLONE "LIBRARY"."LENDING"' in session.executed
        assert any(
            s.startswith(f'ALTER DATABASE "{P}" SET TAG') and "2026-12-25T09:00:00Z" in s
            for s in session.executed
        )
        assert f'REVOKE USAGE ON DATABASE "{P}" FROM ROLE "OLD_REVIEW" CASCADE' in session.executed

    def test_reuse_of_a_database_that_is_not_a_preview_is_refused(self) -> None:
        account = Snowflake()
        account.preview_made = True
        account.extra.append((r"SYSTEM\$GET_TAG", [{"value": None}]))
        with pytest.raises(sp.PreviewRefusal, match="not a preview this contract made") as caught:
            _create(account.session(), reuse=True)
        assert "FLUID_PREVIEW tag" in caught.value.message

    def test_a_privacy_step_that_leaves_a_grant_fails_closed_and_grants_nothing(self) -> None:
        account = Snowflake(copied=_analyst_select())
        session = account.session()
        session.on_execute = []  # the revokes change nothing: the grant stays
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session, reviewer_roles=("REVIEW",))
        record = caught.value.record
        assert record.privacy == "failed" and "still on" in record.notes[0]
        assert caught.value.not_private == (P,)
        assert any("not revoked: SELECT" in note for note in record.notes[1:])
        assert not any(s.startswith("GRANT") for s in session.executed)

    def test_a_revoke_that_snowflake_refuses_fails_closed_with_a_record(self) -> None:
        account = Snowflake(copied=_analyst_select())
        session = account.session()
        session.fail_on = ("^REVOKE", RuntimeError("003001 insufficient privileges"))
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session)
        assert "003001" in caught.value.record.notes[0]
        assert caught.value.record.privacy == "failed" and caught.value.not_private == (P,)

    def test_an_object_whose_ownership_the_role_cannot_see_fails_closed(self) -> None:
        account = Snowflake()
        session = account.session()
        session.answers.insert(0, (rf'SHOW GRANTS ON TABLE "{P}"', []))
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session)
        assert "cannot see who owns" in caught.value.record.notes[0]
        assert caught.value.not_private == (P,)

    def test_a_grant_create_did_not_make_after_the_reviewer_step_fails_closed(self) -> None:
        account = Snowflake()
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
        }
        session = account.session()

        def intrude(sql: str) -> None:
            if sql.startswith("GRANT SELECT"):
                account.on_preview.append(
                    {
                        "privilege": "USAGE",
                        "granted_to": "ROLE",
                        "grantee_name": "INTRUDER",
                        "on": "DATABASE",
                    }
                )

        session.on_execute.append(intrude)
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session, reviewer_roles=("REVIEW",))
        assert "INTRUDER" in caught.value.record.notes[0]
        assert caught.value.not_private == () and _held(account) == []
        assert f'REVOKE USAGE ON DATABASE "{P}" FROM ROLE "INTRUDER" CASCADE' in session.executed
        assert (
            f'REVOKE SELECT ON TABLE "{P}"."LENDING"."LOANS" FROM ROLE "REVIEW" CASCADE'
            in session.executed
        )

    def test_at_must_be_a_utc_time(self) -> None:
        with pytest.raises(sp.PreviewRefusal, match="YYYY-MM-DDTHH:MM:SSZ"):
            _create(Snowflake().session(), at="yesterday")

    def test_a_time_outside_retention_is_explained_and_recorded(self) -> None:
        session = Snowflake().session()
        session.fail_on = (
            "CLONE",
            RuntimeError("000707 (02000): Time travel data is not available for database LIBRARY."),
        )
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session, at="2026-11-01T00:00:00Z")
        assert caught.value.cause.event == "preview_at_out_of_retention"  # type: ignore[attr-defined]
        assert caught.value.record.privacy == "failed" and caught.value.not_private == ()

    def test_at_clones_every_schema_at_that_time(self) -> None:
        session = Snowflake().session()
        _create(session, at="2026-12-21T00:00:00Z")
        assert (
            f'CREATE SCHEMA "{P}"."LENDING" CLONE "LIBRARY"."LENDING" '
            "AT (TIMESTAMP => TO_TIMESTAMP_TZ('2026-12-21T00:00:00Z'))"
        ) in session.executed

    def test_a_policy_of_the_preview_the_running_role_owns_is_warned_about(self) -> None:
        account = Snowflake()
        account.extra.append(
            (
                rf"SHOW MASKING POLICIES IN SCHEMA \"{P}\"",
                [{"name": "FLUID_MASK_LOANS_X", "owner": "DEPLOY"}],
            )
        )
        result = _create(account.session())
        assert any(
            f"{P}.LENDING.FLUID_MASK_LOANS_X is owned by DEPLOY" in w for w in result.warnings
        )


def _grant(privilege: str, grantee: str, to: str = "ROLE") -> Dict[str, Any]:
    return {"privilege": privilege, "granted_to": to, "grantee_name": grantee}


MASK = {
    "policy_db": "LIBRARY",
    "policy_schema": "LENDING",
    "policy_kind": "MASKING_POLICY",
    "ref_column_name": "MEMBER_EMAIL",
    "policy_name": "FLUID_MASK_X",
    "tag_name": None,
}
MASK_COPY = {**MASK, "policy_db": P}


class TestReviewers:
    def _account(
        self, source_grants: Dict[str, Rows], closures: Optional[Dict[str, Rows]] = None
    ) -> Snowflake:
        account = Snowflake(
            objects=[
                {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"},
                {"table_schema": "LENDING", "table_name": "LOANS_V", "table_type": "VIEW"},
            ]
        )
        account.source_grants = source_grants
        account.closures.update(closures or {})
        return account

    def _usage(self, grantee: str = "REVIEW", to: str = "ROLE") -> Dict[str, Rows]:
        return {
            "LIBRARY": [_grant("USAGE", grantee, to)],
            "LIBRARY.LENDING": [_grant("USAGE", grantee, to)],
        }

    def test_a_reviewer_gets_select_only_where_it_reads_the_source(self) -> None:
        account = self._account(
            {
                **self._usage(),
                "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
                "LIBRARY.LENDING.LOANS_V": [_grant("SELECT", "OTHER")],
            }
        )
        session = account.session()
        result = _create(session, reviewer_roles=("REVIEW",))
        grants = [s for s in session.executed if s.startswith("GRANT")]
        assert grants == [
            f'GRANT USAGE ON DATABASE "{P}" TO ROLE "REVIEW"',
            f'GRANT USAGE ON SCHEMA "{P}"."LENDING" TO ROLE "REVIEW"',
            f'GRANT SELECT ON TABLE "{P}"."LENDING"."LOANS" TO ROLE "REVIEW"',
        ]
        assert result.record.reviewer_grants == (("REVIEW", f"{P}.LENDING.LOANS", "TABLE"),)

    def test_select_through_a_held_role_or_database_role_counts(self) -> None:
        account = self._account(
            {
                **self._usage("READERS", "DATABASE_ROLE"),
                "LIBRARY.LENDING.LOANS": [_grant("SELECT", "READERS", "DATABASE_ROLE")],
                "LIBRARY.LENDING.LOANS_V": [_grant("SELECT", "PARENT")],
            },
            {
                "REVIEW": [
                    _role("PARENT"),
                    {
                        "privilege": "USAGE",
                        "granted_on": "DATABASE_ROLE",
                        "name": "LIBRARY.READERS",
                    },
                ],
                "PARENT": [],
                "LIBRARY.READERS": [],
            },
        )
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert [s for s in session.executed if s.startswith("GRANT SELECT")] == [
            f'GRANT SELECT ON TABLE "{P}"."LENDING"."LOANS" TO ROLE "REVIEW"',
            f'GRANT SELECT ON VIEW "{P}"."LENDING"."LOANS_V" TO ROLE "REVIEW"',
        ]

    def test_select_without_usage_on_the_source_database_gives_nothing(self) -> None:
        account = self._account({"LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")]})
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert not [s for s in session.executed if s.startswith("GRANT")]

    def test_a_copy_that_lacks_a_policy_of_its_source_holds_select_back(self) -> None:
        account = self._account(
            {
                **self._usage(),
                "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
                "LIBRARY.LENDING.LOANS_V": [_grant("SELECT", "REVIEW")],
            }
        )
        account.policies = {"LIBRARY.LENDING.LOANS": [MASK]}
        session = account.session()
        result = _create(session, reviewer_roles=("REVIEW",))
        assert not [s for s in session.executed if s.startswith("GRANT SELECT")]
        assert any("Reviewers get no SELECT on these objects" in w for w in result.warnings)
        assert result.record.reviewer_grants == ()

    def test_a_copy_with_every_policy_of_its_source_is_granted(self) -> None:
        account = self._account(
            {**self._usage(), "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")]}
        )
        account.policies = {"LIBRARY.LENDING.LOANS": [MASK], f"{P}.LENDING.LOANS": [MASK_COPY]}
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert f'GRANT SELECT ON TABLE "{P}"."LENDING"."LOANS" TO ROLE "REVIEW"' in session.executed

    def test_a_copied_grant_a_reviewer_holds_on_any_preview_object_is_revoked(self) -> None:
        function = {
            "privilege": "USAGE",
            "granted_on": "MODEL",
            "name": f"{P}.LENDING.FORECAST",
        }
        account = self._account({}, {"REVIEW": [function]})
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert (
            f'REVOKE USAGE ON MODEL {P}.LENDING.FORECAST FROM ROLE "REVIEW" CASCADE'
            in session.executed
        )

    def test_a_reviewer_role_that_is_not_an_unquoted_name_is_refused(self) -> None:
        with pytest.raises(ValueError, match="upper-case unquoted"):
            _create(Snowflake().session(), reviewer_roles=("review",))


class TestReviewersHoldBack:
    def _account(self) -> Snowflake:
        account = Snowflake()
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
        }
        account.policies = {"LIBRARY.LENDING.LOANS": [MASK], f"{P}.LENDING.LOANS": [MASK_COPY]}
        return account

    def _selects(self, account: Snowflake) -> List[str]:
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        return [s for s in session.executed if s.startswith("GRANT SELECT")]

    def test_matching_policies_are_granted(self) -> None:
        assert self._selects(self._account()) == [
            f'GRANT SELECT ON TABLE "{P}"."LENDING"."LOANS" TO ROLE "REVIEW"'
        ]

    def test_a_source_policy_whose_body_changed_since_the_clone_holds_the_object_back(self) -> None:
        account = self._account()
        account.bodies = {
            "LIBRARY.LENDING.FLUID_MASK_X": "NULL",
            f"{P}.LENDING.FLUID_MASK_X": "V",
        }
        assert self._selects(account) == []

    def test_a_tag_on_the_source_database_holds_everything_back(self) -> None:
        account = self._account()
        account.container_tags = {
            "LIBRARY": [{"tag_name": "SENSITIVITY", "tag_value": "high", "level": "DATABASE"}]
        }
        assert self._selects(account) == []

    def test_a_schema_whose_tags_differ_from_its_source_is_held_back(self) -> None:
        account = self._account()
        account.container_tags = {
            "LIBRARY.LENDING": [{"tag_name": "SENSITIVITY", "tag_value": "high", "level": "SCHEMA"}]
        }
        assert self._selects(account) == []

    def test_matching_schema_tags_are_granted(self) -> None:
        account = self._account()
        tag = {"tag_name": "FLUID_PRODUCT_ID", "tag_value": "library.loans", "level": "SCHEMA"}
        account.container_tags = {
            f"{database}.LENDING": [{**tag, "tag_database": database, "tag_schema": "LENDING"}]
            for database in ("LIBRARY", P)
        }
        assert len(self._selects(account)) == 1

    def test_the_policy_lookup_names_the_object_quoted(self) -> None:
        account = self._account()
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        lookups = [q for q in session.queries if "POLICY_REFERENCES" in q]
        assert any(
            'REF_ENTITY_NAME => \'"LIBRARY"."LENDING"."LOANS"\'' in q for q in lookups
        ), lookups

    def test_a_share_named_like_a_held_role_is_not_that_role(self) -> None:
        account = self._account()
        account.source_grants["LIBRARY.LENDING.LOANS"] = [_grant("SELECT", "REVIEW", "SHARE")]
        assert self._selects(account) == []

    def test_a_grant_on_a_name_forge_does_not_revoke_from_fails_closed(self) -> None:
        account = Snowflake()
        account.closures["REVIEW"] = [ODD_NAME]
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(account.session(), reviewer_roles=("REVIEW",))
        assert "a name forge does not revoke from" in caught.value.record.notes[0]


def test_an_account_apply_tag_privilege_is_refused_unless_allowed() -> None:
    grants = {"DEPLOY": [{"privilege": "APPLY TAG", "granted_on": "ACCOUNT", "name": "X"}]}
    closure = sp.role_closure(FakeSession([("SHOW GRANTS TO", _closure_rows(grants))]), "DEPLOY")
    with pytest.raises(sp.PreviewRefusal, match="APPLY TAG"):
        sp.check_running_role(closure, allow_governance_role=False)


class TestAContractThatChanged:
    """A create for a contract that lost a database or a schema of the preview made earlier."""

    @staticmethod
    def _record(*databases: pe.PreviewDatabase) -> pe.PreviewRecord:
        made = _create(Snowflake().session()).record
        return dataclasses.replace(made, databases=databases)

    def test_what_the_contract_no_longer_binds_is_named(self) -> None:
        record = self._record(
            pe.PreviewDatabase("LIBRARY", P, ("LENDING", "RETURNS")),
            pe.PreviewDatabase("ARCHIVE", "ARCHIVE__PR_7", ("LENDING",)),
        )
        assert sp.left_behind(record, _target()) == [f"{P}.RETURNS", "ARCHIVE__PR_7"]

    def test_a_contract_that_only_gained_something_leaves_nothing_behind(self) -> None:
        record = self._record(pe.PreviewDatabase("LIBRARY", P, ("LENDING",)))
        grown = sp.Target(
            "library.loans",
            (
                sp.SourceSchema("LIBRARY", "LENDING", ()),
                sp.SourceSchema("LIBRARY", "RETURNS", ()),
                sp.SourceSchema("ARCHIVE", "LENDING", ()),
            ),
            HOME,
        )
        assert sp.left_behind(record, grown) == []

    def test_a_schema_left_in_the_preview_is_found_without_a_record(self) -> None:
        account = _shared()
        names = ("INFORMATION_SCHEMA", "LENDING", "PUBLIC", "RETURNS")
        account.extra.append((r"SHOW SCHEMAS IN DATABASE", [{"name": n} for n in names]))
        session = account.session()
        with pytest.raises(sp.PreviewRefusal) as caught:
            _create(session, reuse=True)
        assert caught.value.event == "preview_contract_changed"
        assert f"holds {P}.RETURNS, whose source" in caught.value.message
        assert not [s for s in session.executed if s.startswith(("ALTER DATABASE", "REVOKE"))]


class TestRevokingAgain:
    """What a create that failed after its first change leaves on the preview, and says of it."""

    @staticmethod
    def _reuse(session: FakeSession) -> sp.PrivacyFailed:
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session, reuse=True, reviewer_roles=("REVIEW",))
        return caught.value

    @pytest.mark.parametrize(
        "refused,left",
        [
            ("REVOKE USAGE ON DATABASE", ["REVIEW USAGE DATABASE"]),
            ("REVOKE USAGE ON SCHEMA", ["REVIEW USAGE SCHEMA"]),
            ('REVOKE SELECT .* FROM ROLE "ANALYST"', ["ANALYST SELECT LOANS"]),
        ],
    )
    def test_one_revoke_that_is_refused_stops_none_of_the_others(
        self, refused: str, left: List[str]
    ) -> None:
        account = _shared()
        session = account.session()
        session.fail_on = (f"^{refused}", RuntimeError("003001 insufficient privileges"))
        failure = self._reuse(session)
        assert _held(account) == left
        assert failure.not_private == (P,)
        assert any("not revoked: " in note for note in failure.record.notes)

    def test_usage_goes_first_whatever_the_walk_of_the_reviewers_roles_meets(self) -> None:
        account = _shared()
        account.closures["REVIEW"] = [ODD_NAME]
        session = account.session()
        failure = self._reuse(session)
        assert _held(account) == []
        assert [s for s in session.executed if s.startswith("REVOKE")][:2] == [
            f'REVOKE USAGE ON DATABASE "{P}" FROM ROLE "REVIEW" CASCADE',
            f'REVOKE USAGE ON SCHEMA "{P}"."LENDING" FROM ROLE "REVIEW" CASCADE',
        ]
        # The grant on the odd name is still there, so nothing says the preview is private.
        assert failure.not_private == (P,)
        assert "odd name" in failure.record.notes[-1]

    def test_a_read_that_fails_stops_no_revoke_and_is_not_read_as_nothing_left(self) -> None:
        account = _shared()
        lost = RuntimeError("connection reset")
        account.extra.append((rf'SHOW GRANTS ON TABLE "{P}"', lost))
        failure = self._reuse(account.session())
        assert _held(account) == ["ANALYST SELECT LOANS", "REVIEW SELECT LOANS"]
        assert failure.not_private == (P,)
        assert "cannot be read back: connection reset" in failure.record.notes[-1]

    def test_a_read_back_that_fails_never_counts_as_one_that_found_nothing(self) -> None:
        account = _shared()

        def shown(sql: str) -> Rows:
            if not _held(account):
                raise RuntimeError("connection lost")
            return [_owner(P), *account.on_preview[:1]]

        account.extra.append((rf'SHOW GRANTS ON DATABASE "{P}"', shown))
        failure = self._reuse(account.session())
        assert _held(account) == []  # every REVOKE went through, and no read says so
        assert failure.not_private == (P,)
        assert "cannot be read back: connection lost" in failure.record.notes[-1]

    @pytest.mark.parametrize("first", [KeyboardInterrupt(), RuntimeError("connection lost")])
    def test_an_interrupt_while_revoking_again_takes_nothing_for_revoked(
        self, first: BaseException
    ) -> None:
        account = _shared()
        session = account.session()
        stops = iter([first])

        def stop(sql: str) -> None:
            if sql.startswith("REVOKE"):
                raise next(stops, KeyboardInterrupt())

        session.on_execute.insert(0, stop)
        records: List[Optional[pe.PreviewRecord]] = []
        told: List[Sequence[str]] = []
        options = sp.CreateOptions(
            pr=7, ttl=timedelta(hours=1), reviewer_roles=("REVIEW",), reuse=True
        )

        def tell(previews: Sequence[str], _unsaved: Optional[BaseException]) -> None:
            told.append(previews)

        with pytest.raises(KeyboardInterrupt):
            sp.create(
                session,
                _contract(),
                _target(),
                options,
                now=NOW,
                on_record=records.append,
                on_interrupt=tell,
            )
        assert told == [[P]]
        assert [r.privacy for r in records if r] == ["failed"]
        assert records[-1] is not None
        assert records[-1].notes[-1] == "revoking again stopped: KeyboardInterrupt"

    def test_a_preview_whose_grants_cannot_be_read_at_all_is_not_called_private(self) -> None:
        account = _shared()
        session = account.session()

        def lose_the_connection(sql: str) -> None:
            if sql.startswith("ALTER DATABASE"):
                session.answers.insert(0, (r".", RuntimeError("connection lost")))

        session.on_execute.append(lose_the_connection)
        failure = self._reuse(session)
        assert failure.not_private == (P,)
        assert failure.record.notes[-1] == f"{P}: its grants cannot be read back: connection lost"

    def test_everything_revoked_and_read_back_leaves_the_preview_private(self) -> None:
        account = _shared()
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
        }
        session = account.session()
        session.fail_on = ("^GRANT SELECT", RuntimeError("003001 insufficient privileges"))
        failure = self._reuse(session)
        assert _held(account) == [] and failure.not_private == ()
        assert failure.record.notes == ("create stopped: 003001 insufficient privileges",)

    def test_a_preview_create_made_is_read_even_when_snowflake_does_not_list_it(self) -> None:
        account = Snowflake(copied=_analyst_select())
        session = account.session()
        session.on_execute = []  # no REVOKE changes a thing, and SHOW DATABASES has no preview
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session)
        assert caught.value.not_private == (P,)

    def test_a_clone_whose_answer_was_lost_is_revoked_and_read_back(self) -> None:
        account = Snowflake(copied=_analyst_select())
        session = account.session()
        session.fail_on = ("^CREATE SCHEMA", RuntimeError("no answer"))
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session)
        assert _held(account) == [] and caught.value.not_private == ()

    def test_a_listing_that_fails_takes_no_schema_for_absent(self) -> None:
        account = Snowflake(copied=_analyst_select())
        account.extra.append((r"SHOW SCHEMAS IN DATABASE", RuntimeError("no answer")))
        session = account.session()
        session.fail_on = ("^(CREATE SCHEMA|REVOKE)", RuntimeError("no answer"))
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session)
        assert caught.value.not_private == (P,)

    def test_a_schema_create_never_cloned_is_not_read(self) -> None:
        account = Snowflake()
        account.extra += [
            (r"SHOW SCHEMAS IN DATABASE", [{"name": "PUBLIC"}]),
            (rf'SHOW GRANTS ON SCHEMA "{P}"', RuntimeError("002003 does not exist")),
        ]
        session = account.session()
        session.fail_on = ("^CREATE SCHEMA", RuntimeError("the clone failed"))
        with pytest.raises(sp.PrivacyFailed) as caught:
            _create(session)
        assert caught.value.not_private == ()
        assert caught.value.record.notes == ("create stopped: the clone failed",)

    @pytest.mark.parametrize("unread", ["LIBRARY", "ARCHIVE"])
    def test_only_the_database_whose_read_back_is_clean_counts_as_private(
        self, unread: str
    ) -> None:
        contract = _contract()
        archive = copy.deepcopy(contract["exposes"][0])
        archive["exposeId"] = "old_loans"
        archive["binding"]["location"]["database"] = "ARCHIVE"
        contract["exposes"].append(archive)
        account = Snowflake(copied=_analyst_select())

        def shown(sql: str) -> Rows:
            database = re.search(r'ON (?:DATABASE|SCHEMA) "(\w+)"', sql).group(1)  # type: ignore[union-attr]
            if database == f"{unread}__PR_7":
                raise RuntimeError("connection lost")
            return [_owner(database)]

        account.extra += [
            (r"SHOW DATABASES LIKE 'ARCHIVE'", [{"name": "ARCHIVE", "options": ""}]),
            (r'SHOW GRANTS ON (DATABASE|SCHEMA) "\w+__PR_7"', shown),
        ]
        with pytest.raises(sp.PrivacyFailed) as caught:
            sp.create(
                account.session(),
                contract,
                sp.target_of(contract),
                sp.CreateOptions(pr=7, ttl=timedelta(hours=1)),
                now=NOW,
            )
        assert len(caught.value.record.databases) == 2
        assert caught.value.not_private == (f"{unread}__PR_7",)

    @pytest.mark.parametrize("lost", [PermissionError("read-only"), KeyboardInterrupt()])
    def test_a_record_that_cannot_be_written_hides_nothing(self, lost: BaseException) -> None:
        account = _shared()
        session = account.session()
        session.fail_on = ("^REVOKE", RuntimeError("connection lost"))
        told: List[Any] = []

        def write(record: Optional[pe.PreviewRecord]) -> None:
            raise lost

        options = sp.CreateOptions(pr=7, ttl=timedelta(hours=1), reuse=True)
        expected = sp.PrivacyFailed if isinstance(lost, Exception) else KeyboardInterrupt
        with pytest.raises(expected) as caught:
            sp.create(
                session,
                _contract(),
                _target(),
                options,
                now=NOW,
                on_record=write,
                on_interrupt=lambda previews, unsaved: told.append((list(previews), unsaved)),
            )
        if isinstance(caught.value, sp.PrivacyFailed):
            assert caught.value.not_private == (P,) and caught.value.unsaved is lost
        else:
            assert told == [([P], lost)]

    def test_the_notes_name_five_and_count_the_rest(self) -> None:
        assert sp._first_five(["a", "b"]) == ["a", "b"]
        assert sp._first_five([str(i) for i in range(7)]) == ["0", "1", "2", "3", "4", "and 2 more"]


class TestCreateAfterTheClone:
    def test_a_grant_a_reviewer_holds_on_the_copy_since_the_clone_is_revoked_on_the_first_run(
        self,
    ) -> None:
        account = Snowflake()
        session = account.session()
        function = {
            "privilege": "USAGE",
            "granted_on": "MODEL",
            "name": f"{P}.LENDING.FORECAST",
        }

        def clone(sql: str) -> None:
            if sql.startswith("CREATE SCHEMA"):
                account.closures["REVIEW"].append(dict(function))
                account.closures["PUBLIC"].append(dict(function))

        session.on_execute.insert(0, clone)
        result = _create(session, reviewer_roles=("REVIEW",))
        assert result.record.privacy == "done"
        assert (
            f'REVOKE USAGE ON MODEL {P}.LENDING.FORECAST FROM ROLE "REVIEW" CASCADE'
            in session.executed
        )
        assert (
            f'REVOKE USAGE ON MODEL {P}.LENDING.FORECAST FROM ROLE "PUBLIC" CASCADE'
            in session.executed
        )

    def test_a_first_create_that_fails_leaves_no_record_and_its_own_error(self) -> None:
        session = Snowflake().session()
        session.fail_on = ("^CREATE TRANSIENT DATABASE", RuntimeError("003001 no CREATE DATABASE"))
        records: List[Optional[pe.PreviewRecord]] = []
        with pytest.raises(RuntimeError, match="003001"):
            sp.create(
                session,
                _contract(),
                _target(),
                sp.CreateOptions(pr=7, ttl=timedelta(hours=1)),
                now=NOW,
                on_record=records.append,
            )
        assert [r.privacy if r else None for r in records] == ["pending", None]

    def test_a_record_is_written_before_the_first_change_and_again_when_it_ends(self) -> None:
        session = Snowflake().session()
        records: List[Optional[pe.PreviewRecord]] = []
        sp.create(
            session,
            _contract(),
            _target(),
            sp.CreateOptions(pr=7, ttl=timedelta(hours=1)),
            now=NOW,
            on_record=records.append,
        )
        assert [r.privacy for r in records if r] == ["pending"]

    def test_an_interrupt_after_the_clone_revokes_again_records_failed_and_is_raised(self) -> None:
        account = Snowflake()
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
        }
        session = account.session()
        session.fail_on = ("^GRANT SELECT", KeyboardInterrupt())
        records: List[Optional[pe.PreviewRecord]] = []
        told: List[Sequence[str]] = []
        with pytest.raises(KeyboardInterrupt):
            sp.create(
                session,
                _contract(),
                _target(),
                sp.CreateOptions(pr=7, ttl=timedelta(hours=1), reviewer_roles=("REVIEW",)),
                now=NOW,
                on_record=records.append,
                on_interrupt=lambda previews, _unsaved: told.append(previews),
            )
        assert told == [] and _held(account) == []
        assert [r.privacy for r in records if r] == ["pending", "failed"]
        assert f'REVOKE USAGE ON DATABASE "{P}" FROM ROLE "REVIEW" CASCADE' in session.executed

    @pytest.mark.parametrize(
        "at,expected",
        [("2026-13-45T25:61:61Z", "YYYY-MM-DD"), ("2027-01-01T00:00:00Z", "in the future")],
    )
    def test_an_impossible_or_future_at_is_refused_before_any_change(
        self, at: str, expected: str
    ) -> None:
        session = Snowflake().session()
        with pytest.raises(sp.PreviewRefusal, match=expected):
            _create(session, at=at)
        assert session.executed == []

    def test_a_preview_name_longer_than_snowflake_takes_is_refused_before_any_query(self) -> None:
        target = sp.Target(
            "library.loans", (sp.SourceSchema("L" * 250, "LENDING", ("LOANS",)),), HOME
        )
        session = FakeSession([])
        with pytest.raises(sp.PreviewRefusal) as caught:
            sp.create(
                session,
                _contract(),
                target,
                sp.CreateOptions(pr=123456, ttl=timedelta(hours=1)),
                now=NOW,
            )
        assert caught.value.event == "preview_name_invalid" and session.queries == []

    def test_a_location_that_is_not_a_mapping_is_refused(self) -> None:
        contract = _contract()
        contract["exposes"][0]["binding"]["location"] = "LIBRARY.LENDING.LOANS"
        with pytest.raises(sp.PreviewRefusal, match="not a mapping"):
            sp.target_of(contract)

    def test_an_external_table_a_reviewer_reads_is_named_as_held_back(self) -> None:
        account = Snowflake(
            objects=[
                {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"},
                {
                    "table_schema": "LENDING",
                    "table_name": "RAW_FILES",
                    "table_type": "EXTERNAL TABLE",
                },
            ]
        )
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.RAW_FILES": [_grant("SELECT", "REVIEW")],
        }
        result = _create(account.session(), reviewer_roles=("REVIEW",))
        assert any("RAW_FILES (external table" in w for w in result.warnings)


class TestViewsAndTheirTables:
    def _account(self) -> Snowflake:
        account = Snowflake(
            objects=[
                {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"},
                {"table_schema": "LENDING", "table_name": "LOANS_V", "table_type": "VIEW"},
            ]
        )
        # The reviewer reads the view only, never its table.
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS_V": [_grant("SELECT", "REVIEW")],
        }
        return account

    def test_a_view_only_reviewer_gets_the_view_when_every_copy_matches(self) -> None:
        account = self._account()
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert [s for s in session.executed if s.startswith("GRANT SELECT")] == [
            f'GRANT SELECT ON VIEW "{P}"."LENDING"."LOANS_V" TO ROLE "REVIEW"'
        ]

    def test_a_view_only_reviewer_gets_nothing_when_a_copy_does_not_match(self) -> None:
        account = self._account()
        account.policies = {"LIBRARY.LENDING.LOANS": [MASK]}
        session = account.session()
        result = _create(session, reviewer_roles=("REVIEW",))
        assert not [s for s in session.executed if s.startswith("GRANT SELECT")]
        assert any("LOANS_V" in w for w in result.warnings)

    def test_no_view_is_given_when_the_copy_of_another_view_does_not_match(self) -> None:
        account = Snowflake(
            objects=[
                {"table_schema": "LENDING", "table_name": "LOANS_V1", "table_type": "VIEW"},
                {"table_schema": "LENDING", "table_name": "LOANS_V2", "table_type": "VIEW"},
            ]
        )
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS_V2": [_grant("SELECT", "REVIEW")],
        }
        account.policies = {
            "LIBRARY.LENDING.LOANS_V1": [{**MASK, "policy_kind": "ROW_ACCESS_POLICY"}]
        }
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert not [s for s in session.executed if s.startswith("GRANT SELECT")]

    def test_no_view_is_given_when_the_copy_of_an_external_table_does_not_match(self) -> None:
        account = Snowflake(
            objects=[
                {
                    "table_schema": "LENDING",
                    "table_name": "RAW_FILES",
                    "table_type": "EXTERNAL TABLE",
                },
                {"table_schema": "LENDING", "table_name": "FILES_V", "table_type": "VIEW"},
            ]
        )
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.FILES_V": [_grant("SELECT", "REVIEW")],
        }
        account.policies = {"LIBRARY.LENDING.RAW_FILES": [MASK]}
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert not [s for s in session.executed if s.startswith("GRANT SELECT")]

    def test_an_interrupt_during_the_first_create_keeps_the_pending_record(self) -> None:
        session = Snowflake().session()
        session.fail_on = ("^CREATE TRANSIENT DATABASE", KeyboardInterrupt())
        records: List[Optional[pe.PreviewRecord]] = []
        with pytest.raises(KeyboardInterrupt):
            sp.create(
                session,
                _contract(),
                _target(),
                sp.CreateOptions(pr=7, ttl=timedelta(hours=1)),
                now=NOW,
                on_record=records.append,
            )
        assert [r.privacy if r else None for r in records] == ["pending"]


class TestInventory:
    def test_external_functions_and_external_access_are_listed(self) -> None:
        session = FakeSession(
            [
                (r"SHOW EXTERNAL FUNCTIONS", [{"name": "SCORE"}]),
                (
                    r"SHOW USER FUNCTIONS",
                    [
                        {"name": "LOOKUP", "external_access_integrations": "[NET]"},
                        {"name": "PLAIN", "external_access_integrations": "[]"},
                        {"name": "SOURCE_PLAIN", "external_access_integrations": ""},
                    ],
                ),
                (
                    r"SHOW USER PROCEDURES",
                    [{"name": "FETCH", "external_access_integrations": "[NET]"}],
                ),
            ]
        )
        assert sp.external_calls(session, P, ("LENDING",)) == [
            f"external function {P}.LENDING.SCORE",
            f"function {P}.LENDING.LOOKUP (external access [NET])",
            f"procedure {P}.LENDING.FETCH (external access [NET])",
        ]

    def test_views_whose_text_names_a_source_are_listed(self) -> None:
        session = FakeSession(
            [
                (
                    r"SHOW VIEWS",
                    [
                        {
                            "name": "FQ",
                            "text": 'create view FQ as select * from "LIBRARY"."LENDING"."LOANS"',
                        },
                        {"name": "REL", "text": "create view REL as select * from LENDING.LOANS"},
                        {"name": "BAD", "text": "create view BAD as select (((("},
                    ],
                )
            ]
        )
        assert sp.views_reading_sources(session, P, ("LENDING",), ("LIBRARY",)) == [
            f"{P}.LENDING.BAD",
            f"{P}.LENDING.FQ",
        ]

    def test_semantic_views_over_a_source_table_are_listed(self) -> None:
        session = FakeSession(_semantic_views(MODEL="LIBRARY", OTHER="GYM", UNREADABLE=None))
        found = sp.semantic_views_reading_sources(session, P, ("LENDING",), ("LIBRARY",))
        assert found == [f"{P}.LENDING.MODEL", f"{P}.LENDING.UNREADABLE"]

    def test_create_names_the_semantic_views_that_still_read_the_source(self) -> None:
        account = Snowflake()
        account.extra += _semantic_views(MODEL="LIBRARY")
        result = _create(account.session())
        assert result.record.semantic_views_reading_source == (f"{P}.LENDING.MODEL",)
        (line,) = [w for w in result.warnings if "emantic view" in w]
        assert f"{P}.LENDING.MODEL" in line and "still read the source's tables" in line

    def test_a_preview_without_a_semantic_view_says_nothing_of_them(self) -> None:
        result = _create(Snowflake().session())
        assert result.record.semantic_views_reading_source == ()
        assert not [w for w in result.warnings if "emantic view" in w]

    def test_more_than_five_semantic_views_are_counted(self) -> None:
        names = {f"MODEL_{n}": "LIBRARY" for n in range(7)}
        account = Snowflake()
        account.extra += _semantic_views(**names)
        result = _create(account.session())
        (line,) = [w for w in result.warnings if "emantic view" in w]
        assert "MODEL_4 and 2 more" in line and "MODEL_5" not in line
        assert len(result.record.semantic_views_reading_source) == 7


GOOD = {"FLUID_PREVIEW": "true", "FLUID_PREVIEW_PR": "7", "FLUID_PREVIEW_SOURCE": "LIBRARY"}


def _guard_session(
    *, tags: Dict[str, Optional[str]], options: str = "TRANSIENT", exists: bool = True
) -> FakeSession:
    def tag(sql: str) -> Rows:
        name = re.search(r"SYSTEM\$GET_TAG\('LIBRARY\.LENDING\.(\w+)'", sql).group(1)  # type: ignore[union-attr]
        return [{"value": tags.get(name)}]

    rows = [{"name": P, "options": options}] if exists else []
    return FakeSession([(r"SYSTEM\$GET_TAG", tag), (r"SHOW DATABASES LIKE", rows)])


class TestGuard:
    def test_a_preview_with_every_part_is_dropped(self) -> None:
        session = _guard_session(tags=GOOD)
        assert sp.drop_preview(session, _target(), P, known_sources=set()) == f'DROP DATABASE "{P}"'
        assert session.executed == [f'DROP DATABASE "{P}"']

    @pytest.mark.parametrize(
        "tags,options,expected",
        [
            ({**GOOD, "FLUID_PREVIEW": None}, "TRANSIENT", "no FLUID_PREVIEW tag"),
            ({**GOOD, "FLUID_PREVIEW_PR": "8"}, "TRANSIENT", "FLUID_PREVIEW_PR tag is not 7"),
            (
                {**GOOD, "FLUID_PREVIEW_SOURCE": "GYM"},
                "TRANSIENT",
                "FLUID_PREVIEW_SOURCE tag is not LIBRARY",
            ),
            (GOOD, "", "not TRANSIENT"),
        ],
    )
    def test_a_missing_part_refuses_the_drop(self, tags, options, expected) -> None:
        session = _guard_session(tags=tags, options=options)
        with pytest.raises(sp.PreviewRefusal, match=expected):
            sp.drop_preview(session, _target(), P, known_sources=set())
        assert session.executed == []

    @pytest.mark.parametrize(
        "name", ["LIBRARY", "LIBRARY_COPY", "GYM__PR_7", "LIBRARY__PR_07", "LIBRARY__PR_7__PR_8"]
    )
    def test_a_name_that_is_not_a_preview_of_this_contract_is_refused_without_reading_it(
        self, name
    ) -> None:
        session = _guard_session(tags=GOOD)
        with pytest.raises(sp.PreviewRefusal, match="Refusing to drop"):
            sp.drop_preview(session, _target(), name, known_sources=set())
        assert session.executed == [] and session.queries == []

    def test_a_preview_named_as_another_records_source_is_refused(self) -> None:
        session = _guard_session(tags=GOOD)
        with pytest.raises(sp.PreviewRefusal, match="source database"):
            sp.drop_preview(session, _target(), P, known_sources={P})

    def test_destroy_reports_a_preview_that_does_not_exist(self) -> None:
        session = _guard_session(tags=GOOD, exists=False)
        result = sp.destroy(session, _target(), 7, known_sources=set())
        assert (result.dropped, result.absent, result.failed) == ([], [P], {})
        assert session.executed == [
            "USE SECONDARY ROLES NONE",
            "ALTER SESSION SET MULTI_STATEMENT_COUNT = 1",
        ]

    def test_destroy_reports_a_guard_failure_instead_of_stopping(self) -> None:
        session = _guard_session(tags={})
        result = sp.destroy(session, _target(), 7, known_sources=set())
        assert result.dropped == [] and "no FLUID_PREVIEW tag" in result.failed[P]

    def test_the_target_of_a_record_is_what_create_made(self) -> None:
        record = pe.PreviewRecord(
            pr=7,
            from_env="prod",
            contract_id="library.loans",
            created_at=NOW,
            expires_at=NOW + timedelta(hours=1),
            at=None,
            role="DEPLOY",
            reviewer_roles=(),
            tag_home=("GYM", "VISITS"),
            databases=(pe.PreviewDatabase("GYM", "GYM__PR_7", ("VISITS", "STAFF")),),
            privacy="done",
        )
        target = sp.target_of_record(record)
        assert target.databases == ("GYM",) and target.schemas_of("GYM") == ("STAFF", "VISITS")
        assert target.tag_home == ("GYM", "VISITS")


class TestSweep:
    def _session(
        self, previews: Dict[str, Dict[str, Optional[str]]], options: Dict[str, str]
    ) -> FakeSession:
        def tag(sql: str) -> Rows:
            found = re.search(r"SYSTEM\$GET_TAG\('LIBRARY\.LENDING\.(\w+)', '(\w+)'", sql)
            return [{"value": previews.get(found.group(2), {}).get(found.group(1))}]  # type: ignore[union-attr]

        def databases(sql: str) -> Rows:
            like = re.search(r"LIKE '([^']+)'", sql).group(1)  # type: ignore[union-attr]
            if like.endswith("%"):
                return [{"name": n, "options": options.get(n, "")} for n in previews] + [
                    {"name": "LIBRARY__PR_X"}
                ]
            return [{"name": like, "options": options.get(like, "")}] if like in previews else []

        return FakeSession([(r"SYSTEM\$GET_TAG", tag), (r"SHOW DATABASES LIKE", databases)])

    def _tags(self, pr: int, expires: Optional[str]) -> Dict[str, Optional[str]]:
        return {
            "FLUID_PREVIEW": "true",
            "FLUID_PREVIEW_PR": str(pr),
            "FLUID_PREVIEW_SOURCE": "LIBRARY",
            "FLUID_PREVIEW_EXPIRES_AT": expires,
        }

    def test_only_expired_guarded_previews_are_dropped_and_the_others_reported(self) -> None:
        session = self._session(
            {
                "LIBRARY__PR_1": self._tags(1, "2026-12-21T00:00:00Z"),
                "LIBRARY__PR_2": self._tags(2, "2026-12-30T00:00:00Z"),
                "LIBRARY__PR_3": self._tags(3, None),
                "LIBRARY__PR_4": self._tags(4, "2026-12-01T00:00:00Z"),
            },
            {
                "LIBRARY__PR_1": "TRANSIENT",
                "LIBRARY__PR_2": "TRANSIENT",
                "LIBRARY__PR_3": "TRANSIENT",
            },
        )
        expired, result = sp.sweep(session, _target(), known_sources=set(), now=NOW)
        assert [f.database for f in expired] == ["LIBRARY__PR_1", "LIBRARY__PR_4"]
        assert result.dropped == ["LIBRARY__PR_1"]
        assert result.failed == {"LIBRARY__PR_4": "it is not TRANSIENT"}
        assert [s for s in session.executed if s.startswith("DROP")] == [
            'DROP DATABASE "LIBRARY__PR_1"'
        ]

    def test_a_dry_run_reports_what_the_guard_would_refuse(self) -> None:
        session = self._session(
            {"LIBRARY__PR_1": self._tags(1, "2026-12-21T00:00:00Z")}, {"LIBRARY__PR_1": ""}
        )
        expired, result = sp.sweep(session, _target(), known_sources=set(), now=NOW, dry_run=True)
        assert result.failed == {"LIBRARY__PR_1": "it is not TRANSIENT"} and result.dropped == []

    def test_a_dry_run_drops_nothing(self) -> None:
        session = self._session(
            {"LIBRARY__PR_1": self._tags(1, "2026-12-21T00:00:00Z")}, {"LIBRARY__PR_1": "TRANSIENT"}
        )
        expired, result = sp.sweep(session, _target(), known_sources=set(), now=NOW, dry_run=True)
        assert [f.database for f in expired] == ["LIBRARY__PR_1"] and result.dropped == []
        assert not [s for s in session.executed if s.startswith("DROP")]


def test_the_only_drop_statement_in_the_module_is_the_guarded_one() -> None:
    """Every DROP the module can issue: one, and it runs after the guard."""
    text = Path(sp.__file__).read_text(encoding="utf-8")
    assert len(re.findall(r"DROP\b", text.split('"""', 2)[2])) == 1
    assert re.findall(r'f"DROP [A-Z ]+', text) == ['f"DROP DATABASE ']
