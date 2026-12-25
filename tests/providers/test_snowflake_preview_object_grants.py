# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The grants a clone brings along on functions, procedures, stages and the like.

``create`` takes every one of them off, whoever holds it, and reads each object again. A kind or an
object whose grants it cannot read or revoke stops nothing: no reviewer gets USAGE on that schema.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import pytest

from fluid_build.providers.snowflake import preview as sp

from .test_snowflake_preview import FakeSession, P, Snowflake, _create, _grant
from .test_snowflake_preview_policy_tables import _selects

pytestmark = pytest.mark.unit

IN = f'"{P}"."LENDING"'
USAGE = f'GRANT USAGE ON SCHEMA {IN} TO ROLE "REVIEW"'

#: What each kind is shown as, the name create must spell, and the privilege another role holds.
KINDS: Dict[str, Tuple[str, Dict[str, str], str, str]] = {
    "FUNCTION": (
        "USER FUNCTIONS",
        {"name": "SHELF_OF", "arguments": "SHELF_OF(NUMBER, DEFAULT VARCHAR) RETURN NUMBER"},
        '"SHELF_OF"(NUMBER, VARCHAR)',
        "USAGE",
    ),
    "FUNCTION of a table": (
        "USER FUNCTIONS",
        {"name": "LOANS_OF", "arguments": "LOANS_OF(NUMBER) RETURN TABLE (ID NUMBER)"},
        '"LOANS_OF"(NUMBER)',
        "USAGE",
    ),
    "FUNCTION with an odd name": (
        "USER FUNCTIONS",
        {"name": "odd name", "arguments": "odd name(VARCHAR) RETURN NUMBER"},
        '"odd name"(VARCHAR)',
        "USAGE",
    ),
    "FUNCTION with an odd name, quoted": (
        "USER FUNCTIONS",
        {"name": "odd name", "arguments": '"odd name"() RETURN NUMBER'},
        '"odd name"()',
        "USAGE",
    ),
    "PROCEDURE": (
        "USER PROCEDURES",
        {"name": "CLOSE_YEAR", "arguments": "CLOSE_YEAR(VECTOR(FLOAT, 3)) RETURN VARCHAR"},
        '"CLOSE_YEAR"(VECTOR(FLOAT, 3))',
        "USAGE",
    ),
    "STAGE": ("STAGES", {"name": "SCANS"}, '"SCANS"', "READ"),
    "SEQUENCE": ("SEQUENCES", {"name": "IDS"}, '"IDS"', "USAGE"),
    "FILE FORMAT": ("FILE FORMATS", {"name": "CSV_IN"}, '"CSV_IN"', "USAGE"),
    "STREAM": ("STREAMS", {"name": "CHANGES"}, '"CHANGES"', "SELECT"),
    "TASK": ("TASKS", {"name": "NIGHTLY"}, '"NIGHTLY"', "OPERATE"),
    "ALERT": ("ALERTS", {"name": "OVERDUE"}, '"OVERDUE"', "OPERATE"),
    "PIPE": ("PIPES", {"name": "INTAKE"}, '"INTAKE"', "OPERATE"),
    "SEMANTIC VIEW": ("SEMANTIC VIEWS", {"name": "MODEL"}, '"MODEL"', "SELECT"),
    "SECRET": ("SECRETS", {"name": "TOKEN"}, '"TOKEN"', "READ"),
    "TAG": ("TAGS", {"name": "LEVEL"}, '"LEVEL"', "APPLY"),
    "MASKING POLICY": ("MASKING POLICIES", {"name": "M"}, '"M"', "APPLY"),
    "ROW ACCESS POLICY": ("ROW ACCESS POLICIES", {"name": "R"}, '"R"', "APPLY"),
}
CASES = pytest.mark.parametrize("case", KINDS, ids=KINDS)


class _Account(Snowflake):
    """The scripted account with objects of other kinds in the preview, and grants on them."""

    def __init__(self, *cases: str, holder: str = "OTHER") -> None:
        super().__init__()
        self.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
        }
        self.stays: Optional[str] = None  # a REVOKE that changes nothing
        self.hidden: List[str] = []  # objects whose owner is not shown
        self.fails: List[str] = []  # reads that fail
        self.errno: Optional[int] = None  # the number of that error
        self.shown: Dict[str, List[Dict[str, str]]] = {}
        self.held: Dict[str, List[Dict[str, Any]]] = {}
        for case in cases:
            plural, row, name, privilege = KINDS[case]
            self.shown.setdefault(plural, []).append(row)
            kind = case.split(" of ")[0].split(" with ")[0]
            self.held[f"{kind} {IN}.{name}"] = [_grant(privilege, holder)]
        self.extra = [
            (rf'SHOW {plural} IN SCHEMA "{P}"', self._reading(plural))
            for plural in {k[0] for k in KINDS.values()}
        ] + [(rf'SHOW GRANTS ON (?!DATABASE|SCHEMA|TABLE|VIEW|DYNAMIC)[A-Z ]+ "{P}"', self._grants)]

    def _reading(self, plural: str) -> Any:
        def answer(sql: str) -> List[Dict[str, Any]]:
            if plural in self.fails:
                error = RuntimeError("the text of an error is not what counts")
                error.errno = self.errno  # type: ignore[attr-defined]
                raise error
            return list(self.shown.get(plural, []))

        return answer

    def _grants(self, sql: str) -> List[Dict[str, Any]]:
        on = sql[len("SHOW GRANTS ON ") :]
        if on in self.fails:
            raise RuntimeError("does not exist or not authorized")
        owner = [] if on in self.hidden else [_grant("OWNERSHIP", "DEPLOY")]
        return owner + [dict(r) for r in self.held[on]]

    def execute(self, sql: str) -> None:
        super().execute(sql)
        found = re.fullmatch(r"REVOKE \w+ ON (.+) FROM (?:DATABASE )?ROLE (\S+)( CASCADE)?", sql)
        if found and found.group(1) in self.held and found.group(1) != self.stays:
            holder = found.group(2).split(".")[-1].strip('"')
            rows = self.held[found.group(1)]
            gone = {holder} | ({"THIRD"} if found.group(3) else set())
            rows[:] = [r for r in rows if r["grantee_name"] not in gone]


def _run(account: Snowflake, **options: Any) -> "tuple[FakeSession, List[str]]":
    session = account.session()
    options.setdefault("reviewer_roles", ("REVIEW",))
    return session, list(_create(session, **options).record.notes)


class TestEveryKind:
    @CASES
    def test_what_another_role_holds_is_revoked_and_read_back(self, case: str) -> None:
        account = _Account(case)
        ((on, _rows),) = account.held.items()
        privilege = KINDS[case][3]
        session, notes = _run(account)
        revoke = ("execute", f'REVOKE {privilege} ON {on} FROM ROLE "OTHER" CASCADE')
        read = ("query", f"SHOW GRANTS ON {on}")
        assert account.held[on] == [] and notes == []
        assert session.log.index(read) < session.log.index(revoke)
        assert read in session.log[session.log.index(revoke) :]
        assert session.log.index(revoke) < session.log.index(("execute", USAGE))
        assert len(_selects(session)) == 1

    def test_no_reviewer_is_needed_for_it(self) -> None:
        account = _Account("FUNCTION", "STAGE")
        _run(account, reviewer_roles=())
        assert not any(account.held.values())

    @pytest.mark.parametrize("holder", ["PUBLIC", "OTHER"])
    def test_the_same_on_a_preview_that_is_used_again(self, holder: str) -> None:
        account = _Account("PROCEDURE", holder=holder)
        account.preview_made = True
        _run(account, reuse=True)
        assert not any(account.held.values())

    def test_a_grant_passed_on_goes_with_the_one_it_came_from(self) -> None:
        account = _Account("PROCEDURE")
        ((on, rows),) = account.held.items()
        rows.append(_grant("USAGE", "THIRD"))
        session, notes = _run(account)
        assert rows == [] and notes == []
        assert f'REVOKE USAGE ON {on} FROM ROLE "OTHER" CASCADE' in session.executed

    def test_nothing_of_the_source_is_revoked(self) -> None:
        session, _notes = _run(_Account(*KINDS))
        assert not [s for s in session.executed if s.startswith("REVOKE") and '"LIBRARY"' in s]


class TestWhatCannotBeRevoked:
    def _held_back(self, account: _Account, named: str) -> None:
        session, notes = _run(account)
        assert USAGE not in session.executed and _selects(session) == []
        (note,) = notes
        assert f"{P}.LENDING.LOANS (" in note and named in note

    @pytest.mark.parametrize("plural", sorted({k[0] for k in KINDS.values()}))
    def test_a_kind_that_cannot_be_listed(self, plural: str) -> None:
        account = _Account()
        account.fails = [plural]
        _done, still_open = sp._revoke_others(account.session(), P, ("LENDING",))
        assert list(still_open) == ["LENDING"] and plural.lower() in still_open["LENDING"]
        # The inventory after it lists these as well, and stops create when it cannot.
        if not plural.endswith(("POLICIES", "FUNCTIONS", "PROCEDURES", "VIEWS")):
            self._held_back(account, plural.lower())

    @pytest.mark.parametrize(
        "plural, errno, lacks",
        [
            ("ALERTS", 2, True),
            ("SECRETS", 1003, True),
            ("ALERTS", 3001, False),
            ("ALERTS", 604, False),
            ("STAGES", 2, False),
            ("SEQUENCES", 1003, False),
        ],
    )
    def test_only_a_kind_an_account_may_lack_counts_as_not_there(
        self, plural: str, errno: int, lacks: bool
    ) -> None:
        account = _Account()
        account.fails, account.errno = [plural], errno
        session, notes = _run(account)
        assert (USAGE in session.executed) is lacks and bool(notes) is not lacks

    def test_an_error_of_the_operating_system_says_nothing_of_the_account(self) -> None:
        assert not sp._account_lacks("ALERT", FileNotFoundError(2, "No such file or directory"))

    @CASES
    @pytest.mark.parametrize("how", ["stays", "hidden", "fails"])
    def test_an_object_that_is_not_known_to_be_free(self, case: str, how: str) -> None:
        account = _Account(case)
        ((on, _rows),) = account.held.items()
        setattr(account, how, on if how == "stays" else [on])
        self._held_back(account, on.split(" ")[0].lower())

    def test_a_signature_forge_cannot_spell(self) -> None:
        account = _Account("FUNCTION")
        ((on, rows),) = account.held.items()
        odd = {"name": "F", "arguments": "F(X'; DROP) RETURN NUMBER"}
        account.shown["USER FUNCTIONS"].insert(0, odd)
        account.fails = [f'FUNCTION {IN}."F"']
        self._held_back(account, "function")
        assert rows == [], f"{on} is revoked all the same"

    def test_the_others_are_still_revoked(self) -> None:
        account = _Account("FUNCTION", "STAGE", "PROCEDURE")
        account.stays = next(on for on in account.held if on.startswith("FUNCTION"))
        _run(account)
        assert [on for on, rows in account.held.items() if rows] == [account.stays]

    @pytest.mark.parametrize("stays", [False, True], ids=["revoked", "not revoked"])
    def test_a_grant_to_public_on_an_odd_name_does_not_stop_create(self, stays: bool) -> None:
        account = _Account("FUNCTION with an odd name", holder="PUBLIC")
        ((on, rows),) = account.held.items()
        name = f'{P}.LENDING."odd name"(VARCHAR)'
        account.closures["PUBLIC"] = [
            {"privilege": "USAGE", "granted_on": "FUNCTION", "name": name}
        ]
        if stays:
            account.stays = on
            self._held_back(account, "function")
        else:
            session, notes = _run(account)
            assert rows == [] and notes == [] and USAGE in session.executed

    def test_a_schema_without_a_table_is_named_itself(self) -> None:
        account = _Account("STAGE")
        account.fails = list(account.held)
        account.objects = []
        session, notes = _run(account)
        (note,) = notes
        assert f"{P}.LENDING (a role may still hold a grant on stage " in note
        assert USAGE not in session.executed

    def test_a_list_that_may_be_cut_off_counts_as_unread(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sp, "_SHOWN_AT_MOST", 2)
        account = _Account("STAGE")
        account.shown["STAGES"] *= 2
        self._held_back(account, "stages")
        assert not any(account.held.values()), "what is listed is revoked all the same"

    def test_a_name_that_looks_like_a_signature_names_no_other_function(self) -> None:
        odd = {"name": "x() RETURN c", "arguments": "x() RETURN c(NUMBER) RETURN NUMBER"}
        assert sp._named("FUNCTION", odd) == '"x() RETURN c"'

    def test_it_holds_back_no_view_of_another_schema(self) -> None:
        assert not sp.Parity({}, {}, None, closed={"LENDING": "a grant"}).views_blocked
        assert sp.Parity({}, {"LENDING": "its tags"}, None).views_blocked

    def test_without_a_reviewer_it_is_no_matter(self) -> None:
        account = _Account("STAGE")
        account.fails = list(account.held)
        _session, notes = _run(account, reviewer_roles=())
        assert notes == []


class TestLater:
    def test_a_grant_made_while_create_ran_fails_closed(self) -> None:
        account = _Account("STAGE")
        ((on, rows),) = account.held.items()
        session = account.session()

        def grant_again(sql: str) -> None:
            if sql == USAGE:
                rows.append(_grant("READ", "OTHER"))

        session.on_execute.append(grant_again)
        with pytest.raises(sp.PrivacyFailed) as failed:
            _create(session, reviewer_roles=("REVIEW",))
        assert failed.value.cause.event == "preview_grants_unexpected"  # type: ignore[attr-defined]
        assert rows == [] and not failed.value.not_private

    def test_a_last_check_that_cannot_be_finished_says_so(self) -> None:
        account = _Account("STAGE")
        session = account.session()

        def lose(sql: str) -> None:
            if sql == USAGE:
                account.fails.append("TASKS")

        session.on_execute.append(lose)
        with pytest.raises(sp.PrivacyFailed) as failed:
            _create(session, reviewer_roles=("REVIEW",))
        assert "could not be finished: LENDING: the grants on the tasks" in str(failed.value.cause)

    def test_revoking_again_takes_them_off_too(self) -> None:
        account = _Account("FUNCTION", "SEMANTIC VIEW")
        session = account.session()
        session.fail_on = (r"^ALTER SCHEMA", RuntimeError("no"))
        with pytest.raises(sp.PrivacyFailed):
            _create(session, reviewer_roles=("REVIEW",))
        assert not any(account.held.values())


class TestATable:
    """A role with the grant option passes SELECT on: only SHOW GRANTS ON the table shows it."""

    TABLE = f'{IN}."LOANS"'

    def _account(self, stays: bool = False, on: str = "TABLE") -> "tuple[Snowflake, List[Any]]":
        account = Snowflake()
        account.objects[0]["is_dynamic"] = "YES" if on == "DYNAMIC TABLE" else "NO"
        held = [_grant("SELECT", "OTHER"), _grant("SELECT", "THIRD")]

        def shown(sql: str) -> List[Dict[str, Any]]:
            if f" ON {on} " not in sql:
                raise RuntimeError("Object found is of type 'DYNAMIC_TABLE'")
            return [_grant("OWNERSHIP", "DEPLOY"), *held]

        account.extra = [(rf"SHOW GRANTS ON (DYNAMIC )?TABLE {self.TABLE}", shown)]
        real = account.execute

        def execute(sql: str) -> None:
            real(sql)
            if sql == f'REVOKE SELECT ON {on} {self.TABLE} FROM ROLE "OTHER" CASCADE':
                held[:] = held[1:] if stays else []

        account.execute = execute  # type: ignore[method-assign]
        return account, held

    @pytest.mark.parametrize("on", ["TABLE", "DYNAMIC TABLE"])
    def test_both_grants_go(self, on: str) -> None:
        account, held = self._account(on=on)
        _create(account.session())
        assert held == []

    def test_a_dynamic_table_is_named_as_one_for_a_reviewer_too(self) -> None:
        account = _Account()
        account.objects[0]["is_dynamic"] = "YES"
        session, notes = _run(account)
        assert _selects(session) == [f'GRANT SELECT ON DYNAMIC TABLE {self.TABLE} TO ROLE "REVIEW"']
        assert notes == []
        assert any(f"GET_DDL('DYNAMIC_TABLE', '{self.TABLE}')" in s for s in session.queries)
        assert not [s for s in session.queries if f"ON TABLE {self.TABLE}" in s]

    def test_revoking_again_reads_each_table_on_its_own(self) -> None:
        names = ("LOANS", "RETURNS", "SHELVES")
        account = Snowflake(
            objects=[
                {"table_schema": "LENDING", "table_name": n, "table_type": "BASE TABLE"}
                for n in names
            ],
            copied=[
                {
                    "grantee": "OTHER",
                    "privilege_type": "SELECT",
                    "table_schema": "LENDING",
                    "table_name": n,
                }
                for n in names
            ],
        )
        account.extra = [(rf"SHOW GRANTS ON TABLE {self.TABLE}", RuntimeError("not authorized"))]
        with pytest.raises(sp.PrivacyFailed) as failed:
            _create(account.session())
        assert [r["table_name"] for r in account.copied] == ["LOANS"]
        assert failed.value.not_private == (P,)

    def test_one_that_stays_stops_create(self) -> None:
        account, _held = self._account(stays=True)
        with pytest.raises(sp.PrivacyFailed) as failed:
            _create(account.session())
        assert "THIRD" in str(failed.value.cause)
        assert failed.value.not_private == (P,)
