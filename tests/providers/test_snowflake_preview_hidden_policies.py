# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""SELECT on a copy when the running role may not see every policy, and dropping a copy whose
tag carries a mask of another database.

Snowflake answers POLICY_REFERENCES with the policies a role may see, and says nothing of the
others. GET_DDL writes ``#unknown_policy`` (measured in lower case, documented in upper case) for
a policy on the object itself; for a mask that hangs on a tag it shows the tag alone."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pytest

from fluid_build import preview_env as pe
from fluid_build.providers.snowflake import preview as sp
from fluid_build.providers.snowflake.preview_policies import container_hides, why_hidden

from .test_snowflake_preview import FakeSession, P, Snowflake, _contract, _create, _grant, _target
from .test_snowflake_preview_policy_tables import _record, _selects

pytestmark = pytest.mark.unit

HOME = ("LIBRARY", "LENDING")
SOURCE = "LIBRARY.LENDING.LOANS"
COPY = f"{P}.LENDING.LOANS"
MASKS = "APPLY MASKING POLICY"
ROWS = "APPLY ROW ACCESS POLICY"
SIDES = pytest.mark.parametrize("name", [SOURCE, COPY], ids=["the source", "the copy"])


def _account(*privileges: str) -> Snowflake:
    """LOANS, SHELVES and a view, all read by REVIEW; the running role holds ``privileges`` on
    the account."""
    account = Snowflake(
        objects=[
            {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"},
            {"table_schema": "LENDING", "table_name": "SHELVES", "table_type": "BASE TABLE"},
            {"table_schema": "LENDING", "table_name": "LOANS_V", "table_type": "VIEW"},
        ]
    )
    account.source_grants = {
        "LIBRARY": [_grant("USAGE", "REVIEW")],
        "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
        **{f"LIBRARY.LENDING.{n}": [_grant("SELECT", "REVIEW")] for n in ("LOANS", "SHELVES")},
        "LIBRARY.LENDING.LOANS_V": [_grant("SELECT", "REVIEW")],
    }
    account.closures["DEPLOY"] = [
        {"privilege": p, "granted_on": "ACCOUNT", "name": "ACCOUNT"} for p in privileges
    ]
    return account


def _tag(name: str, home: Any = HOME, level: str = "TABLE") -> Dict[str, Any]:
    return {
        "tag_database": home[0],
        "tag_schema": home[1],
        "tag_name": name,
        "tag_value": "x",
        "level": level,
    }


def _run(account: Snowflake, **options: Any) -> "tuple[List[str], List[str], sp.CreateResult]":
    """``(objects given SELECT, notes, result)``."""
    session = account.session()
    result = _create(
        session, reviewer_roles=("REVIEW",), allow_governance_role=True, reuse=False, **options
    )
    given = [s.split('"LENDING"."')[1].split('"')[0] for s in _selects(session)]
    return given, list(result.record.notes), result


def _why(notes: List[str], name: str = "LOANS") -> str:
    (note,) = [n for n in notes if f".{name} (" in n]
    return note


class TestTheSign:
    @pytest.mark.parametrize(
        "text",
        [
            "create TABLE T ( A VARCHAR WITH MASKING POLICY #unknown_policy );",
            "create TABLE T ( A VARCHAR ) WITH ROW ACCESS POLICY #UNKNOWN_POLICY ;",
            "create TABLE T ( A VARCHAR ) WITH TAG (#UNKNOWN_TAG='#UNKNOWN_VALUE');",
            "create TABLE T ( A VARCHAR ) WITH AGGREGATION POLICY #Unknown_Something ;",
        ],
        ids=["a mask", "in upper case", "a tag", "a kind forge does not know"],
    )
    def test_a_definition_that_hides_something_is_told(self, text: str) -> None:
        reason = why_hidden(text)
        assert reason is not None and "the running role may not see" in reason

    @pytest.mark.parametrize("text", ["", " \n"])
    def test_no_definition_is_no_answer(self, text: str) -> None:
        reason = why_hidden(text)
        assert reason is not None and "cannot be read" in reason

    def test_a_definition_that_hides_nothing_passes(self) -> None:
        assert why_hidden("create TABLE T ( A VARCHAR WITH MASKING POLICY L.S.M );") is None

    @pytest.mark.parametrize(
        "text, hides",
        [
            ("create or replace schema S;\ncreate or replace TABLE T (A #unknown_policy);", False),
            ("create or replace schema S;\nalter schema S set tag #UNKNOWN_TAG='#V';", True),
            ("ALTER SCHEMA S SET TAG G.T.A='x;y', #unknown_tag='#unknown_value';", True),
            ("create or replace transient schema S with tag (#unknown_tag='v');", True),
            ("alter schema S set tag G.T.A='create or replace', #unknown_tag='v';", True),
            ("alter schema S set tag G.T.A='x';\ncreate or replace view V as select 1;", False),
            ("create or replace schema S;\nalter database D set tag #unknown_tag='v';", False),
            ("create or replace TABLE T (A NUMBER);", True),
            ("", True),
        ],
        ids=[
            "of a table in it",
            "its own",
            "after another tag",
            "after a value like a statement",
            "in the statement that makes it",
            "none",
            "of its database",
            "no statement of its own",
            "nothing to read",
        ],
    )
    def test_a_schema_is_read_for_its_own_tags_only(self, text: str, hides: bool) -> None:
        assert container_hides(text, "SCHEMA") is hides


class TestAHiddenPolicy:
    @SIDES
    @pytest.mark.parametrize(
        "privileges", [(), (MASKS, ROWS)], ids=["no privileges", "both privileges"]
    )
    def test_the_sign_on_either_side_holds_back_for_every_role(
        self, name: str, privileges: Any
    ) -> None:
        account = _account(*privileges)
        account.definitions[name] = [{"ddl": "create TABLE LOANS ( A WITH .. #unknown_policy )"}]
        given, notes, _result = _run(account)
        assert given == ["SHELVES"]
        assert "a policy or a tag the running role may not see" in _why(notes)
        assert "another object of the preview is held back" in _why(notes, "LOANS_V")

    @SIDES
    @pytest.mark.parametrize(
        "answer", [RuntimeError("no"), [], [{"ddl": None}]], ids=["an error", "no row", "null"]
    )
    def test_a_definition_nobody_can_read_holds_back(self, name: str, answer: Any) -> None:
        account = _account(MASKS, ROWS)
        account.definitions[name] = answer
        given, notes, _result = _run(account)
        assert given == ["SHELVES"] and "cannot be read" in _why(notes)

    def test_the_sign_on_a_view_holds_the_view_back(self) -> None:
        account = _account()
        account.definitions[f"{P}.LENDING.LOANS_V"] = [{"ddl": "create view V ( A #unknown_x )"}]
        given, notes, _result = _run(account)
        assert given == ["LOANS", "SHELVES"]
        assert "the running role may not see" in _why(notes, "LOANS_V")

    @pytest.mark.parametrize("name", ["LIBRARY.LENDING", f"{P}.LENDING"], ids=["source", "copy"])
    def test_a_hidden_tag_of_the_schema_holds_back_all_of_it(self, name: str) -> None:
        account = _account(MASKS, ROWS)
        account.definitions[name] = [{"ddl": "alter schema S set tag #unknown_tag='#unknown_v';"}]
        given, notes, _result = _run(account)
        assert given == [] and len(notes) == 3
        assert "the running role may not see" in _why(notes)

    @pytest.mark.parametrize(
        "answer",
        [[{"ddl": "alter database D set tag #unknown_tag='v';"}], RuntimeError("no")],
        ids=["a hidden tag", "no answer"],
    )
    def test_so_does_one_of_the_source_database(self, answer: Any) -> None:
        account = _account(MASKS, ROWS)
        account.definitions["LIBRARY"] = answer
        given, notes, _result = _run(account)
        assert given == [] and len(notes) == 3 and "source database" in _why(notes)


class TestATagThatMayCarryAMask:
    """A mask on a tag leaves no sign for a role without the account's APPLY privileges."""

    @SIDES
    @pytest.mark.parametrize("privileges", [(), (MASKS,), (ROWS,)], ids=["none", "one", "other"])
    @pytest.mark.parametrize(
        "tag",
        [
            _tag("LEVEL", ("GOV", "ACCESS")),
            _tag("LEVEL"),
            _tag("FLUID_SENSITIVITY"),
            _tag("FLUID_CLASSIFICATION"),
            _tag("FLUID_REGULATION"),
            _tag("FLUID_JURISDICTION"),
            _tag("FLUID_RESIDENCY"),
            _tag("FLUID_TAGS"),
            _tag("FLUID_CERTIFICATION"),
            _tag("FLUID_PRODUCT_ID", ("GOV", "ACCESS")),
            _tag("fluid_product_id"),
            _tag("LEVEL", ("GOV", "ACCESS"), "ACCOUNT"),
            _tag("LEVEL", ("GOV", "ACCESS"), "COLUMN"),
        ],
        ids=lambda t: ".".join((t["tag_database"], t["tag_name"], t["level"])),
    )
    def test_any_but_forges_own_of_this_home_holds_back(
        self, name: str, privileges: Any, tag: Dict[str, Any]
    ) -> None:
        account = _account(*privileges)
        account.tags[name] = [_tag("FLUID_PRODUCT_ID"), tag]
        given, notes, _result = _run(account)
        assert given == ["SHELVES"]
        shown = f"{tag['tag_database']}.{tag['tag_schema']}.{tag['tag_name']}"
        assert f"the tag {shown}" in _why(notes)

    def test_forges_own_tags_pass_from_the_home_and_from_its_copy(self) -> None:
        from fluid_build.iac.providers.snowflake_tags import attribution_tag_names

        account = _account()
        names = [*sorted(attribution_tag_names()), *sp.PREVIEW_TAGS]
        account.tags[SOURCE] = [_tag(n) for n in names]
        account.tags[COPY] = [_tag(n, (P, "LENDING")) for n in names] + [_tag(n) for n in names]
        given, notes, _result = _run(account)
        assert given == ["LOANS", "LOANS_V", "SHELVES"] and notes == []

    def test_the_copy_of_the_home_counts_in_every_preview_of_the_product(self) -> None:
        one, two = "LIBRARY__PR_7", "BRANCHES__PR_7"
        record = replace(
            _record([]),
            databases=(
                pe.PreviewDatabase("LIBRARY", one, ("LENDING",)),
                pe.PreviewDatabase("BRANCHES", two, ("LENDING",)),
            ),
        )
        check = sp._TagCheck.of(sp.RoleClosure("DEPLOY", ("DEPLOY",), (), ()), record)

        def passes(where: str, home: str) -> bool:
            return check.why(where, [(home, "LENDING", "FLUID_PRODUCT_ID")]) is None

        assert all(passes(where, "LIBRARY") for where in ("LIBRARY", "BRANCHES", one, two))
        assert passes(one, one) and passes(two, one)
        assert not passes("LIBRARY", one) and not passes("BRANCHES", one)
        assert not any(passes(where, home) for where in (one, two) for home in ("BRANCHES", two))

    def test_a_home_that_is_not_cloned_has_no_copy(self) -> None:
        record = replace(_record([]), tag_home=("LIBRARY", "TAGS"))
        check = sp._TagCheck.of(sp.RoleClosure("DEPLOY", ("DEPLOY",), (), ()), record)
        assert check.why(P, [("LIBRARY", "TAGS", "FLUID_PRODUCT_ID")]) is None
        assert check.why(P, [(P, "TAGS", "FLUID_PRODUCT_ID")]) is not None

    def test_a_tag_of_the_preview_does_not_pass_on_the_source(self) -> None:
        account = _account()
        account.tags[SOURCE] = [_tag("FLUID_PRODUCT_ID", (P, "LENDING"))]
        assert _run(account)[0] == ["SHELVES"]

    def test_tags_nobody_can_read_hold_back(self) -> None:
        account = _account()
        account.extra = [(r"ALL_COLUMNS\('\"LIBRARY\".*LOANS\"'", RuntimeError("no"))]
        given, notes, _result = _run(account)
        assert given == ["SHELVES"] and "cannot be read by the running role" in _why(notes)

    @SIDES
    def test_a_role_with_both_privileges_reads_the_masks_themselves(self, name: str) -> None:
        account = _account(MASKS, ROWS)
        account.tags[name] = [_tag("LEVEL", ("GOV", "ACCESS"))]
        given, notes, _result = _run(account)
        assert given == ["LOANS", "LOANS_V", "SHELVES"] and notes == []

    def test_a_tag_of_the_schema_counts_for_all_of_it(self) -> None:
        for privileges, given in (((), []), ((MASKS, ROWS), ["LOANS", "LOANS_V", "SHELVES"])):
            account = _account(*privileges)
            for name in ("LIBRARY.LENDING", f"{P}.LENDING"):
                account.container_tags[name] = [_tag("LEVEL", ("GOV", "ACCESS"), "SCHEMA")]
            assert _run(account)[0] == given

    def test_the_names_are_those_apply_writes_on_a_product(self) -> None:
        from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
        from fluid_build.iac.providers.snowflake_tags import attribution_tag_names

        def written(**over: Any) -> "set[str]":
            resources = SnowflakeIacPlugin().emit(_contract(**over), [])
            return {str(t["name"]) for t in resources["snowflake_tag"].values()}

        assert written() and written() <= attribution_tag_names()
        governed = written(labels={"cost-center": "7"}, tags=["pii"])
        assert governed - attribution_tag_names() == {"COST_CENTER", "FLUID_TAGS"}


class TestTheWayOut:
    WAY = "--allow-governance-role"

    def test_it_is_told_once_when_the_running_role_is_the_reason(self) -> None:
        account = _account()
        account.tags[SOURCE] = [_tag("LEVEL")]
        account.tags["LIBRARY.LENDING.SHELVES"] = [_tag("LEVEL")]
        warnings = _run(account)[2].warnings
        (line,) = [w for w in warnings if "get no SELECT on" in w]
        assert line.count(self.WAY) == 1 and MASKS in line and ROWS in line

    def test_it_is_not_told_when_another_role_changes_nothing(self) -> None:
        account = _account()
        account.views = {f"{P}.LENDING.LOANS_V": "SELECT 1 AS A"}
        (line,) = [w for w in _run(account)[2].warnings if "get no SELECT on" in w]
        assert self.WAY not in line


IN_USE = (
    "391847 (23001): SQL compilation error:\nCannot drop or replace database because: Tag "
    f"'{P}.LENDING.LEVEL' used by schema 'GOV.ACCESS' in another database"
)


class _Held:
    """A preview whose tag LEVEL carries a mask of GOV: the drop fails until it is taken off."""

    def __init__(self, *, seen: bool = True, may: bool = True) -> None:
        self.on = True
        self.unseen = False  # a second mask, on a tag the running role sees nothing of
        self.owned = True  # whether SHOW GRANTS shows who owns the preview
        self.usage = True
        self.other: Optional[str] = None
        account = Snowflake()
        account.preview_made = True
        account.extra = [
            (
                rf'SHOW TAGS IN DATABASE "{P}"',
                [
                    {"name": n, "database_name": d, "schema_name": "LENDING", "owner": "DEPLOY"}
                    for n, d in (("LEVEL", P), ("FLUID_PRODUCT_ID", P), ("LEVEL", "LIBRARY"))
                ],
            ),
            (r"REF_ENTITY_DOMAIN => 'tag'", lambda sql: self._masks(sql) if seen else []),
            (rf'SHOW GRANTS ON DATABASE "{P}"', lambda _sql: self._grants()),
            (
                r"SHOW DATABASES LIKE",
                lambda sql: [{"name": P, "options": self.other or "TRANSIENT"}],
            ),
        ]
        self.session = FakeSession(account.answers())
        self.may = may
        self.real = self.session.execute
        self.session.execute = self.execute  # type: ignore[method-assign]

    def _masks(self, sql: str) -> List[Dict[str, Any]]:
        hangs = '"LEVEL"' in sql and self.on
        own = {"policy_db": P, "policy_schema": "LENDING", "policy_name": "M_OWN"}
        far = {"policy_db": "GOV", "policy_schema": "ACCESS", "policy_name": "M_BY_TAG"}
        return [{**p, "policy_kind": "MASKING_POLICY"} for p in (own, far)] if hangs else []

    def _grants(self) -> List[Dict[str, Any]]:
        if not self.owned:
            return []
        rows = [_grant("OWNERSHIP", "DEPLOY")]
        return rows + ([_grant("USAGE", "REVIEW")] if self.usage else [])

    def execute(self, sql: str) -> None:
        if sql.startswith("DROP") and (self.on or self.unseen):
            raise RuntimeError(IN_USE)
        if sql.startswith("ALTER TAG") and not self.may:
            raise RuntimeError("Insufficient privileges")
        self.real(sql)
        self.on = self.on and not sql.startswith("ALTER TAG")
        self.usage = self.usage and not sql.startswith("REVOKE USAGE ON DATABASE")

    def run(self) -> sp.DestroyResult:
        return sp.destroy(self.session, _target(), 7, known_sources=set())


UNSET = f'ALTER TAG "{P}"."LENDING"."LEVEL" UNSET MASKING POLICY "GOV"."ACCESS"."M_BY_TAG"'
DROP = f'DROP DATABASE "{P}"'
REVOKE = f'REVOKE USAGE ON DATABASE "{P}" FROM ROLE "REVIEW" CASCADE'


class TestADropATagStops:
    def test_the_mask_comes_off_the_copys_tag_once_nobody_can_read_the_copy(self) -> None:
        held = _Held()
        assert held.run().dropped == [P]
        assert [s for s in held.session.executed if not s.startswith(("USE", "ALTER SESSION"))] == [
            REVOKE,
            UNSET,
            DROP,
        ]

    def test_no_statement_names_the_source(self) -> None:
        held = _Held()
        held.run()
        assert not [s for s in held.session.executed if '"LIBRARY"' in s]

    @pytest.mark.parametrize(
        "how, named",
        [
            ({"may": False}, UNSET),
            ({"seen": False}, f"ALTER TAG {P}.LENDING.LEVEL UNSET MASKING POLICY"),
        ],
        ids=["it may not", "it cannot see the mask"],
    )
    def test_a_role_that_cannot_is_told_the_tag_and_the_statement(
        self, how: Dict[str, bool], named: str
    ) -> None:
        held = _Held(**how)
        result = held.run()
        assert result.dropped == [] and named in result.failed[P]
        assert "LENDING.LEVEL" in result.failed[P].replace('"', "")
        assert DROP not in held.session.executed

    def test_a_grant_that_stays_keeps_the_mask_on(self) -> None:
        held = _Held()
        held.session.fail_on = ("^REVOKE", RuntimeError("Insufficient privileges"))
        result = held.run()
        assert result.dropped == [] and P in result.failed
        assert held.on and UNSET not in held.session.executed

    def test_grants_that_may_not_all_be_shown_keep_the_mask_on(self) -> None:
        held = _Held()
        held.owned = False
        result = held.run()
        assert "the role that owns the preview" in result.failed[P]
        assert held.on and not [s for s in held.session.executed if s.startswith("ALTER TAG")]

    def test_a_second_mask_nobody_sees_is_told_too(self) -> None:
        held = _Held()
        held.unseen = True
        result = held.run()
        assert result.dropped == [] and not held.on and not held.usage
        assert f"ALTER TAG {P}.LENDING.LEVEL UNSET MASKING POLICY <policy>" in result.failed[P]

    def test_the_guard_holds_again_before_the_second_drop(self) -> None:
        held = _Held()
        taken = held.execute

        def execute(sql: str) -> None:
            taken(sql)
            if sql.startswith("ALTER TAG"):
                held.other = "permanent"

        held.session.execute = execute  # type: ignore[method-assign]
        result = held.run()
        assert "not TRANSIENT" in result.failed[P] and DROP not in held.session.executed

    def test_another_error_of_a_drop_changes_nothing(self) -> None:
        held = _Held()
        held.on = False
        held.session.fail_on = ("^DROP", RuntimeError("003001: Insufficient privileges"))
        result = held.run()
        assert "003001" in result.failed[P]
        assert not [s for s in held.session.executed if s.startswith(("ALTER TAG", "REVOKE"))]

    def test_sweep_does_the_same(self) -> None:
        held = _Held()
        held.session.answers.insert(
            0, (r"SYSTEM\$GET_TAG\('[^']*EXPIRES_AT'", [{"value": "2026-01-01T00:00:00Z"}])
        )
        now = datetime(2026, 12, 22, tzinfo=timezone.utc)
        _found, result = sp.sweep(held.session, _target(), known_sources=set(), now=now)
        assert result.dropped == [P] and held.session.executed[-3:] == [REVOKE, UNSET, DROP]


class TestCreateBeforeSuchATag:
    @staticmethod
    def _account(*privileges: str, owner: str = "DEPLOY", schema: str = "ACCESS") -> Snowflake:
        account = _account(*privileges)
        mask = {
            "policy_db": "LIBRARY",
            "policy_schema": schema,
            "policy_name": "M_BY_TAG",
            "policy_kind": "MASKING_POLICY",
        }
        account.extra = [
            (
                r"SHOW TAGS IN SCHEMA",
                [
                    {
                        "name": n,
                        "database_name": "LIBRARY",
                        "schema_name": "LENDING",
                        "owner": owner,
                    }
                    for n in (*sp.PREVIEW_TAGS, "LEVEL")
                ],
            ),
            (
                r"REF_ENTITY_DOMAIN => 'tag'",
                lambda sql: [mask] if '"LEVEL"' in sql else [],
            ),
        ]
        return account

    @pytest.mark.parametrize(
        "privileges, owner",
        [((), "DEPLOY"), ((ROWS,), "DEPLOY"), ((MASKS,), "GOVERNOR")],
        ids=["no privilege", "another privilege", "a tag it does not own"],
    )
    def test_a_preview_the_role_could_not_drop_is_not_made(
        self, privileges: Any, owner: str
    ) -> None:
        session = self._account(*privileges, owner=owner).session()
        with pytest.raises(sp.PreviewRefusal) as refused:
            _create(session, allow_governance_role=True)
        assert refused.value.event == "preview_could_not_be_dropped"
        assert "LIBRARY.LENDING.LEVEL" in refused.value.message
        assert "LIBRARY.ACCESS.M_BY_TAG" in refused.value.message
        assert not [s for s in session.executed if s.startswith("CREATE")]

    def test_one_the_role_can_drop_is_made(self) -> None:
        session = self._account(MASKS).session()
        _create(session, allow_governance_role=True)
        assert any(s.startswith("CREATE") for s in session.executed)

    def test_a_mask_in_the_tags_own_schema_is_copied_with_it(self) -> None:
        session = self._account(schema="LENDING").session()
        _create(session)
        assert any(s.startswith("CREATE") for s in session.executed)

    def test_a_preview_that_exists_is_still_checked_again(self) -> None:
        account = self._account()
        account.preview_made = True
        _create(account.session(), reuse=True)
