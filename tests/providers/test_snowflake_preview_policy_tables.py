# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A policy that may answer differently in a preview, with an equal body, gives no SELECT.

A clone copies a row filter's mapping table with the schema, and a name written without its
database then means the copy (measured on Snowflake, row filters and masks alike). The body still
equals the source's, so an entry removed on the source since would go on counting in the preview.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build import preview_env as pe
from fluid_build.providers.snowflake import preview as sp
from fluid_build.providers.snowflake.preview_policies import why_held_back, why_view_held_back

from .test_snowflake_preview import (
    MASK,
    FakeSession,
    P,
    Snowflake,
    _contract,
    _create,
    _grant,
    _role,
)

pytestmark = pytest.mark.unit

FILTER = {**MASK, "policy_kind": "ROW_ACCESS_POLICY", "policy_name": "BRANCH_FILTER"}
IN_PREVIEW = "in the preview"

#: Bodies that read a table of the preview, or may: body, what the reason names.
HELD = {
    "one part": ("EXISTS (SELECT 1 FROM MAP WHERE ID = V)", "MAP"),
    "two parts": ("V IN (SELECT ID FROM LENDING.MAP)", "LENDING.MAP"),
    "two parts, a schema that is not copied": ("V IN (SELECT ID FROM REF.MAP)", "REF.MAP"),
    "three parts, the preview": (f"V IN (SELECT ID FROM {P}.LENDING.MAP)", f"{P}.LENDING.MAP"),
    "three parts, the preview in lower case": (
        f"V IN (SELECT ID FROM {P.lower()}.LENDING.MAP)",
        "LENDING.MAP",
    ),
    "three parts, the preview quoted": (f'V IN (SELECT ID FROM "{P}".LENDING.MAP)', "LENDING.MAP"),
    "three parts, another preview": ("V IN (SELECT ID FROM LIBRARY__PR_8.LENDING.MAP)", "PR_8"),
    "a join of both": (
        "V IN (SELECT A.ID FROM LIBRARY.LENDING.MAP A JOIN MAP2 B ON A.ID = B.ID)",
        "MAP2",
    ),
    "a nested query": (
        "V IN (SELECT ID FROM LIBRARY.LENDING.MAP WHERE ID IN (SELECT ID FROM MAP2))",
        "MAP2",
    ),
}

#: Bodies forge cannot vouch for: a call it does not know, or no reading at all.
UNKNOWN = {
    "a function": ("ALLOWED(V)", "ALLOWED"),
    "a function in a schema": ("LENDING.ALLOWED(V)", "ALLOWED"),
    "a function named like a built-in one, in a schema": ("LENDING.UPPER(V) = 'A'", "UPPER"),
    "a function named like a built-in one, quoted": ("\"UPPER\"(V) = 'A'", "UPPER"),
    "a function only another dialect has": ("SAFE_DIVIDE(V, 2) > 1", "SAFE_DIVIDE"),
    "a table function": ("EXISTS (SELECT 1 FROM TABLE(ALLOWED(V)))", "ALLOWED"),
    "a name made at run time": ("EXISTS (SELECT 1 FROM IDENTIFIER('MAP'))", "IDENTIFIER"),
    "a table named in a string": ("EXISTS (SELECT 1 FROM TABLE('MAP'))", ""),
    "a table named in TABLE()": ("EXISTS (SELECT 1 FROM TABLE(MAP))", ""),
    "a table named by a variable": ("EXISTS (SELECT 1 FROM TABLE($T))", ""),
    "one of them in a join": (
        "V IN (SELECT A.ID FROM LIBRARY.LENDING.MAP A JOIN TABLE('MAP') B ON A.ID = B.ID)",
        "",
    ),
    "a table made of a string by a call": (
        "EXISTS (SELECT 1 FROM TABLE(UPPER('MAP')))",
        "TABLE",
    ),
    "a function Snowflake does not have": (
        "IS_ACCOUNT_ROLE_IN_SESSION('ANALYST')",
        "IS_ACCOUNT_ROLE_IN_SESSION",
    ),
    "a function named like a type": ("TEXT(V) = 'a'", "TEXT"),
    "a function named like a word of the grammar": ("OVER(V)", "cannot read"),
    "a function named like a query": ("EXISTS (WITH F(A) AS (SELECT 1) SELECT F(V))", "F"),
    "a comment two readers end differently": ("TRUE -- x\u2028 AND ALLOWED(V)", "cannot read"),
    "a method of an object": ("LIBRARY.LENDING.MAP!CHECK(V)", "CHECK"),
    "a variable": ("EXISTS (SELECT 1 FROM $T)", ""),
    "a stage": ("EXISTS (SELECT 1 FROM @FILES/x)", ""),
    "no SQL": ("body of X", "cannot read"),
    "two statements": ("TRUE; SELECT 1 FROM LIBRARY.LENDING.MAP", "cannot read"),
    "nothing": ("", "cannot read"),
    "blanks": ("  \n", "cannot read"),
}

#: Bodies whose answer hangs on the database, or on what a copy lacks: body, the word.
DIFFER = {
    "a tag of the column": (
        "SYSTEM$GET_TAG_ON_CURRENT_COLUMN('GOV.TAGS.LEVEL') = 'open'",
        "SYSTEM$GET_TAG_ON_CURRENT_COLUMN",
    ),
    "a tag of the table": (
        "SYSTEM$GET_TAG_ON_CURRENT_TABLE('GOV.TAGS.LEVEL') = 'open'",
        "SYSTEM$GET_TAG_ON_CURRENT_TABLE",
    ),
    "a tag of an object": (
        "SYSTEM$GET_TAG('GOV.TAGS.LEVEL', 'LOANS', 'TABLE') = 'open'",
        "SYSTEM$GET_TAG",
    ),
    "the database": ("CURRENT_DATABASE() <> 'LIBRARY'", "CURRENT_DATABASE"),
    "the database, without parentheses": ("CURRENT_DATABASE <> 'LIBRARY'", "CURRENT_DATABASE"),
    "the database, in lower case": ("current_database() <> 'LIBRARY'", "current_database"),
    "the schema": ("CURRENT_SCHEMA() = 'LENDING'", "CURRENT_SCHEMA"),
    "the search path": ("CONTAINS(CURRENT_SCHEMAS(), 'LIBRARY')", "CURRENT_SCHEMAS"),
    "the statement": ("CONTAINS(CURRENT_STATEMENT(), 'LIBRARY')", "CURRENT_STATEMENT"),
    "the owner of the view": ("INVOKER_ROLE() = 'DEPLOY'", "INVOKER_ROLE"),
    "a role that owner holds": (
        "IS_GRANTED_TO_INVOKER_ROLE('ANALYST')",
        "IS_GRANTED_TO_INVOKER_ROLE",
    ),
    "a database role": ("IS_DATABASE_ROLE_IN_SESSION('READERS')", "IS_DATABASE_ROLE_IN_SESSION"),
    "a privacy budget": ("PRIVACY_BUDGET(BUDGET_NAME => 'READERS')", "PRIVACY_BUDGET"),
    "a sequence": ("LIBRARY.LENDING.COUNTER.NEXTVAL > 5", "NEXTVAL"),
}

#: Bodies that answer in the preview as on the source.
GIVEN = {
    "no table": "CASE WHEN IS_ROLE_IN_SESSION('ANALYST') THEN V ELSE '***' END",
    "a role by name": "CURRENT_ROLE() IN ('ANALYST', 'SUPPORT')",
    "a hash": "CASE WHEN CURRENT_ROLE() = 'ANALYST' THEN V ELSE SHA2(V, 256) END",
    "a table name in a comment": "TRUE -- FROM MAP",
    "a table name in a string": "V = 'x FROM MAP'",
    "such a word in a string": "V = 'CURRENT_DATABASE'",
    "a binary hash": "SHA2_BINARY(V) = TO_BINARY('00')",
    "a type": "CAST(V AS VARCHAR(10)) = 'a' OR V::NUMBER(10, 2) = 1",
    "a path": "V:owner.team::STRING = 'circulation'",
    "the values of the argument": "EXISTS (SELECT 1 FROM TABLE(FLATTEN(INPUT => V)) F WHERE F.VALUE = 1)",
    "listed values": "V IN (SELECT $1 FROM VALUES (1), (2))",
    "a constraint": "AGGREGATION_CONSTRAINT(MIN_GROUP_SIZE => 5)",
    "the source": "V IN (SELECT ID FROM LIBRARY.LENDING.MAP)",
    "the source, quoted": 'EXISTS (SELECT 1 FROM "LIBRARY"."LENDING"."MAP" M WHERE M.ID = V)',
    "the source, by a name of its own": (
        "EXISTS (WITH M AS (SELECT ID FROM LIBRARY.LENDING.MAP) SELECT 1 FROM M WHERE M.ID = V)"
    ),
    "another database": "V IN (SELECT ID FROM GOV.ACCESS.MAP)",
}


class TestTheBody:
    @pytest.mark.parametrize("body, named", HELD.values(), ids=HELD.keys())
    def test_one_that_reads_the_preview_is_named(self, body: str, named: str) -> None:
        reason = why_held_back(body)
        assert reason is not None and named in reason and IN_PREVIEW in reason

    @pytest.mark.parametrize("body, named", UNKNOWN.values(), ids=UNKNOWN.keys())
    def test_one_forge_cannot_vouch_for_counts_as_one_that_does(
        self, body: str, named: str
    ) -> None:
        reason = why_held_back(body)
        assert reason is not None and named in reason

    @pytest.mark.parametrize("body, word", DIFFER.values(), ids=DIFFER.keys())
    def test_one_whose_answer_hangs_on_the_database_is_named(self, body: str, word: str) -> None:
        assert why_held_back(body) == f"calls {word}, whose answer can differ in the preview"

    @pytest.mark.parametrize("body", GIVEN.values(), ids=GIVEN.keys())
    def test_one_that_reads_nothing_of_the_preview_passes(self, body: str) -> None:
        assert why_held_back(body) is None

    def test_a_reason_never_repeats_a_body_forge_cannot_read(self) -> None:
        for body in ("V = 'token-1234' FROM (", "V = 'token-1234' OR 'token-1234' = OVER(V)"):
            reason = why_held_back(body)
            assert reason is not None and "token-1234" not in reason

    def test_every_policy_forge_writes_itself_passes(self) -> None:
        from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

        bodies: List[str] = []
        for rule in ("last_four", "first_four", "nullify"):
            resources = SnowflakeIacPlugin().emit(_governed(rule), [])
            for kind in ("snowflake_masking_policy", "snowflake_row_access_policy"):
                bodies += [str(r["body"]) for r in resources[kind].values()]
        assert len(bodies) == 6 and all("IS_ROLE_IN_SESSION" in body for body in bodies)
        assert [body for body in bodies if why_held_back(body) is not None] == []


def _governed(rule: str) -> Dict[str, Any]:
    contract = _contract()
    expose = contract["exposes"][0]
    expose["contract"]["schema"] += [
        {"name": "MEMBER_EMAIL", "type": "string"},
        {"name": "BRANCH", "type": "string"},
    ]
    expose["policy"] = {
        "authz": {
            "columnRestrictions": [
                {
                    "principal": "role:REVIEW",
                    "columns": ["MEMBER_EMAIL"],
                    "access": "mask",
                    "mask": rule,
                }
            ],
            "rowFilters": [{"principal": "role:REVIEW", "where": "BRANCH = 'NORTH'"}],
        }
    }
    return contract


#: Ordinary analytic views: what follows AS.
ANALYTIC = {
    "all of a table": "SELECT * FROM LOANS",
    "a window": """
        WITH RANKED (MEMBER, N) AS (
            SELECT MEMBER, ROW_NUMBER() OVER (PARTITION BY MEMBER ORDER BY LENT_ON DESC) FROM LOANS
        ) SELECT MEMBER, LAG(N, 1) IGNORE NULLS OVER (ORDER BY N) AS P FROM RANKED QUALIFY N = 1""",
    "aggregates": """
        SELECT BRANCH, COUNT(DISTINCT MEMBER), APPROX_PERCENTILE(DAYS, 0.9),
               LISTAGG(TITLE, ', ') WITHIN GROUP (ORDER BY TITLE), MAX_BY(TITLE, DAYS)
        FROM LENDING.LOANS GROUP BY ROLLUP (BRANCH) HAVING COUNT(*) > 10""",
    "semi-structured": """
        SELECT L.ID, F.VALUE:title::VARCHAR(200) AS TITLE, OBJECT_CONSTRUCT('id', L.ID) AS O
        FROM LOANS L, LATERAL FLATTEN(INPUT => PARSE_JSON(L.RAW):items) F""",
    "a table function": """
        SELECT DATEADD(DAY, SEQ4(), '2026-01-01'::DATE) AS D
        FROM TABLE(GENERATOR(ROWCOUNT => 365)) UNION ALL SELECT CURRENT_DATE""",
    "a pivot": "SELECT * FROM LOANS PIVOT (SUM(DAYS) FOR BRANCH IN ('N', 'S')) AS P (ID, N, S)",
    "who is reading, over the source alone": """
        SELECT L.* FROM LIBRARY.LENDING.LOANS L WHERE L.BRANCH IN (
            SELECT BRANCH FROM "LIBRARY".LENDING.MAP WHERE R = CURRENT_ROLE())""",
    "the same, by a name of the view's own": """
        WITH MINE AS (SELECT BRANCH FROM LIBRARY.LENDING.MAP WHERE R = CURRENT_ROLE()),
             "Few" AS (SELECT * FROM MINE)
        SELECT L.* FROM LIBRARY.LENDING.LOANS L JOIN (SELECT * FROM "Few") F ON F.BRANCH = L.BRANCH""",
    "a join in time": """
        SELECT * EXCLUDE (RAW) FROM LOANS L ASOF JOIN PRICES P MATCH_CONDITION (L.AT >= P.AT)
        ON L.TITLE = P.TITLE""",
    "a place": "SELECT ST_DISTANCE(ST_MAKEPOINT(X, Y), TO_GEOGRAPHY(HOME)) AS M FROM LOANS",
}

BY_ROLE = (
    "SELECT L.* FROM LOANS L WHERE L.BRANCH IN (SELECT BRANCH FROM {} WHERE R = CURRENT_ROLE())"
)
#: Views that may show their reader something else in the preview: what follows AS, the reason.
OTHERWISE = {
    "one part": (BY_ROLE.format("MAP"), "(CURRENT_ROLE) and reads LOANS in the preview"),
    "two parts": (BY_ROLE.format("LENDING.MAP"), "(CURRENT_ROLE) and reads LOANS in the preview"),
    "one table of two with the source's database": (
        BY_ROLE.format("LIBRARY.LENDING.MAP"),
        "asks who is reading (CURRENT_ROLE) and reads LOANS in the preview",
    ),
    "a table with the name of the query over it": (
        "WITH MAP AS (SELECT * FROM MAP WHERE R = CURRENT_ROLE()) SELECT * FROM MAP",
        "reads MAP in the preview",
    ),
    "a name given only later": (
        "WITH A AS (SELECT * FROM MAP WHERE R = CURRENT_ROLE()), MAP AS (SELECT 1 AS R) "
        "SELECT * FROM A",
        "reads MAP in the preview",
    ),
    "a name given in another query": (
        "SELECT * FROM (WITH MAP AS (SELECT 1 AS R) SELECT * FROM MAP) A, MAP "
        "WHERE MAP.R = CURRENT_ROLE()",
        "reads MAP in the preview",
    ),
    "a name spelled otherwise": (
        'WITH "map" AS (SELECT 1 AS R) SELECT * FROM MAP WHERE R = CURRENT_ROLE()',
        "reads MAP in the preview",
    ),
    "the preview itself": (
        f"SELECT * FROM {P}.LENDING.LOANS WHERE R = CURRENT_ROLE()",
        "asks who is reading",
    ),
    "a join": (
        "SELECT L.* FROM LOANS L JOIN MAP M ON M.BRANCH = L.BRANCH AND M.U = CURRENT_USER",
        "asks who is reading (CURRENT_USER) and reads LOANS",
    ),
    "names in the text": (
        "SELECT * FROM LOANS WHERE IS_ROLE_IN_SESSION('ANALYST')",
        "asks who is reading (IS_ROLE_IN_SESSION) and reads LOANS",
    ),
    "a session variable": ("SELECT * FROM LOANS WHERE B = GETVARIABLE('B')", "GETVARIABLE"),
    "the database": ("SELECT * FROM LOANS WHERE CURRENT_DATABASE() = 'LIBRARY'", "can differ"),
    "a function": ("SELECT * FROM LOANS WHERE ALLOWED(BRANCH)", "calls ALLOWED"),
    "a table function of a user": ("SELECT * FROM TABLE(ALLOWED_LOANS())", "calls"),
    "the roles of the session": (
        "SELECT * FROM LOANS WHERE R IN (SELECT ROLE_NAME FROM INFORMATION_SCHEMA.ENABLED_ROLES)",
        "reads INFORMATION_SCHEMA",
    ),
    "no query": ("SELECT * FROM (", "cannot read"),
}


class TestTheViewsText:
    @pytest.mark.parametrize("query", ANALYTIC.values(), ids=ANALYTIC.keys())
    @pytest.mark.parametrize(
        "head",
        [
            "CREATE VIEW LIBRARY.LENDING.V AS ",
            'create or replace secure view "LIBRARY"."LENDING"."V" (A, B) '
            "with row access policy P on (A) comment = 'x AS SELECT CURRENT_ROLE()' as ",
        ],
        ids=["plain", "secure"],
    )
    def test_an_ordinary_one_passes(self, head: str, query: str) -> None:
        assert why_view_held_back(head + query) is None

    @pytest.mark.parametrize("query, named", OTHERWISE.values(), ids=OTHERWISE.keys())
    def test_one_that_may_show_something_else_is_named(self, query: str, named: str) -> None:
        reason = why_view_held_back("CREATE SECURE VIEW LIBRARY.LENDING.V AS " + query)
        assert reason is not None and named in reason

    @pytest.mark.parametrize("text", ["", "  ", "SELECT 1", "CREATE VIEW V", "CREATE VIEW V AS"])
    def test_a_text_that_is_not_all_there_cannot_be_read(self, text: str) -> None:
        assert why_view_held_back(text) == "is one forge cannot read"


def _account(body: str, copy: Any = None) -> Snowflake:
    account = Snowflake(
        objects=[
            {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"},
            {"table_schema": "LENDING", "table_name": "SHELVES", "table_type": "BASE TABLE"},
            {"table_schema": "LENDING", "table_name": "LOANS_V", "table_type": "VIEW"},
        ]
    )
    account.source_grants = {
        name: [_grant(privilege, "REVIEW")]
        for name, privilege in (
            ("LIBRARY", "USAGE"),
            ("LIBRARY.LENDING", "USAGE"),
            ("LIBRARY.LENDING.LOANS", "SELECT"),
            ("LIBRARY.LENDING.SHELVES", "SELECT"),
            ("LIBRARY.LENDING.LOANS_V", "SELECT"),
        )
    }
    account.policies = {
        "LIBRARY.LENDING.LOANS": [FILTER],
        f"{P}.LENDING.LOANS": [copy or {**FILTER, "policy_db": P}],
    }
    account.bodies = {
        "LIBRARY.LENDING.BRANCH_FILTER": body,
        f"{P}.LENDING.BRANCH_FILTER": body,
        "GOV.ACCESS.BRANCH_FILTER": body,
    }
    return account


def _selects(session: Any) -> List[str]:
    return [s for s in session.executed if s.startswith("GRANT SELECT")]


LOOKS_UP = "EXISTS (SELECT 1 FROM MAP WHERE ID = V)"
SHELVES = f'GRANT SELECT ON TABLE "{P}"."LENDING"."SHELVES" TO ROLE "REVIEW"'


class TestCreate:
    @pytest.mark.parametrize(
        "options", [{}, {"at": "2026-12-21T09:00:00Z"}], ids=["now", "at a time"]
    )
    def test_the_table_and_every_view_are_held_back_and_named(self, options: Any) -> None:
        session = _account(LOOKS_UP).session()
        result = _create(session, reviewer_roles=("REVIEW",), **options)
        assert _selects(session) == [SHELVES]
        why = "its policy BRANCH_FILTER looks up MAP in the preview"
        assert sum("LOANS (" in note for note in result.record.notes) == 1
        assert any(f"{P}.LENDING.LOANS ({why}) (for REVIEW)" in w for w in result.warnings)
        assert any(f"held back: {P}.LENDING.LOANS ({why})" in n for n in result.record.notes)
        assert any(f"held back: {P}.LENDING.LOANS_V (" in n for n in result.record.notes)

    def test_reuse_takes_the_select_away_again(self) -> None:
        account = _account(LOOKS_UP)
        account.preview_made = True
        account.copied = [
            {
                "grantee": "REVIEW",
                "privilege_type": "SELECT",
                "table_schema": "LENDING",
                "table_name": "LOANS",
            }
        ]
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",), reuse=True)
        assert any(s.startswith("REVOKE SELECT") and "LOANS" in s for s in session.executed)
        assert _selects(session) == [SHELVES]

    def test_a_policy_kept_in_another_database_is_held_to_the_same_rule(self) -> None:
        elsewhere = {**FILTER, "policy_db": "GOV", "policy_schema": "ACCESS"}
        account = _account(LOOKS_UP, elsewhere)
        account.policies["LIBRARY.LENDING.LOANS"] = [elsewhere]
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert _selects(session) == [SHELVES]

    def test_a_policy_nobody_can_read_is_held_back_though_both_sides_are_equal(self) -> None:
        elsewhere = {**FILTER, "policy_db": "GOV", "policy_schema": "ACCESS"}
        account = _account("TRUE", elsewhere)
        account.policies["LIBRARY.LENDING.LOANS"] = [elsewhere]
        account.extra = [(r"^DESCRIBE .*GOV", RuntimeError("Insufficient privileges"))]
        session = account.session()
        notes = _create(session, reviewer_roles=("REVIEW",)).record.notes
        assert _selects(session) == [SHELVES]
        assert any("its policy BRANCH_FILTER is one forge cannot read" in n for n in notes)

    @pytest.mark.parametrize("body", [body for body, _word in DIFFER.values()], ids=DIFFER.keys())
    def test_a_body_that_can_answer_differently_there_gives_no_select(self, body: str) -> None:
        session = _account(body).session()
        _create(session, reviewer_roles=("REVIEW",))
        assert _selects(session) == [SHELVES]

    def test_a_filter_over_the_sources_own_table_gives_what_it_gave(self) -> None:
        session = _account("V IN (SELECT ID FROM LIBRARY.LENDING.MAP)").session()
        result = _create(session, reviewer_roles=("REVIEW",))
        assert len(_selects(session)) == 3
        assert result.record.notes == ()

    def test_every_object_held_back_says_why(self) -> None:
        account = _account("TRUE")
        account.policies[f"{P}.LENDING.LOANS"] = []
        notes = _create(account.session(), reviewer_roles=("REVIEW",)).record.notes
        assert len(notes) == 2
        assert any("LOANS (its policies are not those of its source)" in n for n in notes)
        assert any("LOANS_V (a view, and another object" in n for n in notes)

    def test_an_object_two_reviewers_read_is_named_once(self) -> None:
        account = _account(LOOKS_UP)
        for rows in account.source_grants.values():
            rows.append({**rows[0], "grantee_name": "OTHER"})
        notes = _create(account.session(), reviewer_roles=("REVIEW", "OTHER")).record.notes
        assert len(notes) == 2 and all(n.endswith("(for REVIEW, OTHER)") for n in notes)


class TestTheComparison:
    """What the policies of a copy and its source must agree on."""

    def _held(self, account: Snowflake) -> List[str]:
        session = account.session()
        result = _create(session, reviewer_roles=("REVIEW",))
        assert f'"{P}"."LENDING"."LOANS" TO' not in " ".join(_selects(session))
        return [n for n in result.record.notes if ".LOANS (" in n]

    def test_a_filter_moved_to_another_column_on_the_source(self) -> None:
        account = _account("TRUE")
        account.policies["LIBRARY.LENDING.LOANS"] = [
            {**FILTER, "ref_arg_column_names": '[ "REGION" ]'}
        ]
        account.policies[f"{P}.LENDING.LOANS"] = [
            {**FILTER, "policy_db": P, "ref_arg_column_names": '[ "HOME" ]'}
        ]
        assert "its policies are not those of its source" in self._held(account)[0]

    def test_a_policy_only_the_copy_still_has(self) -> None:
        account = _account("TRUE")
        lenient = {**MASK, "policy_db": P, "policy_name": "LENIENT"}
        account.policies[f"{P}.LENDING.LOANS"].append(lenient)
        assert "its policies are not those of its source" in self._held(account)[0]

    @pytest.mark.parametrize("database", ["LIBRARY", P], ids=["the source", "the copy"])
    def test_an_object_the_running_role_does_not_own_is_held_back(self, database: str) -> None:
        account = _account("TRUE")
        account.policies = {}
        account.extra = [
            (
                rf'GRANTEE, TABLE_SCHEMA, TABLE_NAME FROM "{database}"',
                [
                    {"grantee": g, "table_schema": "LENDING", "table_name": n}
                    for g, n in (
                        ("GOVERNOR", "LOANS"),
                        ("DEPLOY", "SHELVES"),
                        ("DEPLOY", "LOANS_V"),
                    )
                ],
            )
        ]
        assert "create cannot confirm its policies" in self._held(account)[0]

    def test_an_object_a_held_role_owns_counts_as_owned(self) -> None:
        account = _account("TRUE")
        account.closures["DEPLOY"] = [_role("BUILDER")]
        account.closures["BUILDER"] = []
        owners = [
            {"grantee": "BUILDER", "table_schema": "LENDING", "table_name": n}
            for n in ("LOANS", "SHELVES", "LOANS_V")
        ]
        account.extra = [(r"GRANTEE, TABLE_SCHEMA, TABLE_NAME FROM", owners)]
        session = account.session()
        _create(session, reviewer_roles=("REVIEW",))
        assert len(_selects(session)) == 3


class TestViews:
    def _create(self, views: Dict[str, str], extra: Any = ()) -> "tuple[FakeSession, List[str]]":
        account = _account("TRUE")
        account.objects.append(
            {"table_schema": "LENDING", "table_name": "OVER_V", "table_type": "VIEW"}
        )
        account.source_grants["LIBRARY.LENDING.OVER_V"] = [_grant("SELECT", "REVIEW")]
        account.views = {
            f"{database}.LENDING.{name}": query
            for name, query in {"OVER_V": "SELECT ID FROM LOANS_V", **views}.items()
            for database in ("LIBRARY", P)
        }
        account.extra = list(extra)
        session = account.session()
        return session, list(_create(session, reviewer_roles=("REVIEW",)).record.notes)

    def test_ordinary_ones_are_given(self) -> None:
        session, notes = self._create({"LOANS_V": ANALYTIC["a window"]})
        assert len(_selects(session)) == 4 and notes == []

    @pytest.mark.parametrize("query, named", OTHERWISE.values(), ids=OTHERWISE.keys())
    def test_one_that_may_show_something_else_holds_back_the_view_over_it(
        self, query: str, named: str
    ) -> None:
        session, notes = self._create({"LOANS_V": query})
        assert all(" ON TABLE " in s for s in _selects(session)) and len(_selects(session)) == 2
        assert any(".LOANS_V (its text " in n and named in n for n in notes)
        assert any(".OVER_V (a view, and another object" in n for n in notes)

    def test_a_text_the_running_role_is_not_shown_counts_as_unreadable(self) -> None:
        blank = [{"name": "LOANS_V", "text": ""}, {"name": "OVER_V", "text": ""}]
        session, notes = self._create({}, [(rf'SHOW VIEWS IN SCHEMA "{P}"', blank)])
        assert all(" ON TABLE " in s for s in _selects(session))
        assert all("its text is not that of its source" in n for n in notes) and len(notes) == 2
        session, notes = self._create({}, [(r"SHOW VIEWS IN SCHEMA", blank)])
        assert all("its text is one forge cannot read" in n for n in notes) and len(notes) == 2

    def test_one_the_source_has_narrowed_since_is_held_back(self) -> None:
        account = _account("TRUE")
        account.views = {
            "LIBRARY.LENDING.LOANS_V": "SELECT * FROM LOANS WHERE NOT SEALED",
            f"{P}.LENDING.LOANS_V": "SELECT * FROM LOANS",
        }
        session = account.session()
        notes = _create(session, reviewer_roles=("REVIEW",)).record.notes
        assert len(_selects(session)) == 2
        assert [n for n in notes if "its text is not that of its source" in n] == list(notes)


def _record(notes: List[str]) -> pe.PreviewRecord:
    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    return pe.PreviewRecord(
        pr=7,
        from_env="prod",
        contract_id="library.loans",
        created_at=now,
        expires_at=now + timedelta(hours=72),
        at=None,
        role="DEPLOY",
        reviewer_roles=("REVIEW",),
        tag_home=("LIBRARY", "LENDING"),
        databases=(pe.PreviewDatabase("LIBRARY", P, ("LENDING",)),),
        privacy="done",
        notes=tuple(notes),
    )


class TestTheLine:
    def test_nothing_held_back_says_nothing(self) -> None:
        assert sp.held_back_line(_record([])) == []

    def test_five_are_named_and_the_rest_counted(self) -> None:
        (line,) = sp.held_back_line(_record([f"held back: {P}.LENDING.T{i} (x)" for i in range(7)]))
        assert "T4" in line and "T5" not in line and "and 2 more" in line

    def test_list_says_it_too(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        from fluid_build.cli import preview as cli

        pe.save_record(tmp_path, _record([f"held back: {P}.LENDING.LOANS (its policy F looks)"]))
        contract = tmp_path / "contract.fluid.yaml"
        contract.write_text("id: library.loans\n", encoding="utf-8")
        args = argparse.Namespace(
            contract=str(contract), project_root=str(tmp_path), live=False, as_json=False
        )
        assert cli.run_list(args) == 0
        shown = capsys.readouterr()
        assert "LOANS (its policy F looks)" in " ".join((shown.out + shown.err).split())
