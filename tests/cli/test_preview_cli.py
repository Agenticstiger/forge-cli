# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid preview create|list|destroy|sweep``, offline: the record each writes, its output,
and its exit code, with the Snowflake session scripted."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
import yaml

from fluid_build import preview_env as pe
from fluid_build.cli import preview as cli
from fluid_build.cli._common import CLIError
from fluid_build.providers.snowflake import preview as sp
from fluid_build.providers.snowflake.connection import SnowflakeConnection
from tests.providers.test_snowflake_preview import (
    GOOD,
    FakeSession,
    P,
    Snowflake,
    _analyst_select,
    _contract,
    _grant,
    _held,
    _semantic_views,
    _shared,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract()), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _use(monkeypatch: pytest.MonkeyPatch, session: FakeSession) -> None:
    @contextlib.contextmanager
    def connect(_contract: Any) -> Iterator[object]:
        yield object()

    monkeypatch.setattr(cli, "_connect", connect)
    monkeypatch.setattr(cli, "_SnowflakeSession", lambda _connection: session)


def _args(**over: Any) -> argparse.Namespace:
    values: Dict[str, Any] = dict(
        contract="contract.fluid.yaml",
        from_env=None,
        as_json=False,
        pr=7,
        ttl="72h",
        reviewer_roles=[],
        at=None,
        allow_governance_role=False,
        reuse=False,
        live=False,
        expired=True,
        dry_run=False,
    )
    values.update(over)
    return argparse.Namespace(**values)


def _make(monkeypatch: pytest.MonkeyPatch, **over: Any) -> None:
    _use(monkeypatch, Snowflake().session())
    cli.run_create(_args(**over))


class TestCreate:
    def test_create_writes_the_record_and_prints_it_as_json(
        self, project, monkeypatch, capsys
    ) -> None:
        _use(monkeypatch, Snowflake().session())
        assert cli.run_create(_args(as_json=True)) == 0
        printed = json.loads(capsys.readouterr().out)
        assert printed["env"] == "pr-7" and printed["privacy"] == "done"
        record = pe.load_record(project, "library.loans", 7)
        assert record is not None and record.previews == (P,)

    def test_create_and_list_name_the_semantic_views_that_still_read_the_source(
        self, project, monkeypatch, capsys
    ) -> None:
        account = Snowflake()
        account.extra += _semantic_views(MODEL="LIBRARY")
        _use(monkeypatch, account.session())
        assert cli.run_create(_args()) == 0
        made = capsys.readouterr()
        assert cli.run_list(_args()) == 0
        listed = capsys.readouterr()
        for shown in (made, listed):
            text = " ".join((shown.out + shown.err).split())
            assert f"{P}.LENDING.MODEL" in text and "still read the source's tables" in text

    def test_create_and_list_name_a_table_whose_source_deletes_expired_rows(
        self, project, monkeypatch, capsys
    ) -> None:
        account = Snowflake()
        account.policies = {
            "LIBRARY.LENDING.LOANS": [
                {"policy_kind": "STORAGE_LIFECYCLE_POLICY", "policy_status": "ACTIVE"}
            ]
        }
        _use(monkeypatch, account.session())
        assert cli.run_create(_args(reviewer_roles=["REVIEW"])) == 0
        made = capsys.readouterr()
        assert cli.run_list(_args()) == 0
        listed = capsys.readouterr()
        for shown in (made, listed):
            text = " ".join((shown.out + shown.err).split())
            assert f"no storage lifecycle policy: {P}.LENDING.LOANS" in text

    def test_a_failed_privacy_step_writes_a_failed_record_and_says_how_to_finish(
        self, project, monkeypatch
    ) -> None:
        session = Snowflake(copied=_analyst_select()).session()
        session.on_execute = []  # the revokes change nothing
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args())
        assert caught.value.event == "preview_create_incomplete"
        assert "only the running role" not in caught.value.context["error"]
        assert any("--reuse" in s for s in caught.value.suggestions)
        assert pe.load_record(project, "library.loans", 7).privacy == "failed"

    def test_the_command_to_try_again_names_the_environment_and_the_reviewers(
        self, project, monkeypatch
    ) -> None:
        overlay = project / "overlays" / "prod.yaml"
        overlay.parent.mkdir()
        overlay.write_text("description: The library's own.\n", encoding="utf-8")
        session = Snowflake(copied=_analyst_select()).session()
        session.on_execute = []  # the revokes change nothing
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(from_env="prod", reviewer_roles=["REVIEW", "OTHER"]))
        again = (
            "fluid preview create contract.fluid.yaml --pr 7 --from-env prod "
            "--reviewer-role REVIEW --reviewer-role OTHER --reuse"
        )
        assert any(again in s for s in caught.value.suggestions)

    def test_it_names_the_rest_of_what_it_was_given_too(self, project, monkeypatch) -> None:
        session = Snowflake(copied=_analyst_select()).session()
        session.on_execute = []  # the revokes change nothing
        _use(monkeypatch, session)
        at = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(at=at, ttl="14d", allow_governance_role=True))
        again = f"--pr 7 --ttl 336h --at {at} --allow-governance-role --reuse"
        assert any(again in s for s in caught.value.suggestions)

    @pytest.mark.parametrize(
        "refused,left",
        [
            # The connection drops: no REVOKE goes through.
            (
                "^REVOKE",
                [
                    "REVIEW USAGE DATABASE",
                    "REVIEW USAGE SCHEMA",
                    "ANALYST SELECT LOANS",
                    "REVIEW SELECT LOANS",
                ],
            ),
            # One REVOKE is refused, and it is the one that would shut the preview.
            ("^REVOKE USAGE ON DATABASE", ["REVIEW USAGE DATABASE"]),
        ],
    )
    def test_a_reuse_that_leaves_a_grant_names_the_preview_a_role_may_still_read(
        self, project, monkeypatch, refused, left
    ) -> None:
        account = _shared()
        session = account.session()
        session.fail_on = (refused, RuntimeError("connection lost"))
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(reuse=True, reviewer_roles=["REVIEW"]))
        assert caught.value.event == "preview_create_incomplete" and _held(account) == left
        error = caught.value.context["error"]
        assert "connection lost. " in error and "only the running role" not in error
        assert f"a role that was given access before may still read {P}. " in error
        assert "Run fluid preview destroy" in error
        assert caught.value.suggestions[0].startswith(
            "Run fluid preview destroy contract.fluid.yaml --pr 7 "
        )
        assert pe.load_record(project, "library.loans", 7).privacy == "failed"

    def test_a_reuse_that_failed_and_left_no_grant_says_only_the_running_role_can_read_it(
        self, project, monkeypatch
    ) -> None:
        account = _shared()
        account.source_grants = {
            "LIBRARY": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
            "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
        }
        session = account.session()
        session.fail_on = ("^GRANT SELECT", RuntimeError("003001 insufficient privileges"))
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(reuse=True, reviewer_roles=["REVIEW"]))
        assert caught.value.event == "preview_create_incomplete" and _held(account) == []
        error = caught.value.context["error"]
        assert "only the running role can read it" in error and "may still read" not in error
        assert "--reuse" in caught.value.suggestions[0]

    def test_a_read_back_that_fails_is_not_said_to_have_found_nothing(
        self, project, monkeypatch
    ) -> None:
        account = _shared()
        lost = RuntimeError("connection reset")
        account.extra.append((rf'SHOW GRANTS ON TABLE "{P}"', lost))
        _use(monkeypatch, account.session())
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(reuse=True, reviewer_roles=["REVIEW"]))
        error = caught.value.context["error"]
        assert "only the running role" not in error
        assert f"a role that was given access before may still read {P}. " in error

    @pytest.mark.parametrize("revoked", [False, True])
    def test_an_interrupt_names_the_preview_only_when_a_grant_may_be_left(
        self, project, monkeypatch, capsys, revoked
    ) -> None:
        account = _shared()
        session = account.session()
        stops = iter([KeyboardInterrupt()])

        def stop(sql: str) -> None:
            if sql.startswith("REVOKE"):
                for error in stops:
                    raise error
                if not revoked:
                    raise RuntimeError("connection lost")

        session.on_execute.insert(0, stop)
        _use(monkeypatch, session)
        with pytest.raises(KeyboardInterrupt):
            cli.run_create(_args(reuse=True, reviewer_roles=["REVIEW"]))
        shown = capsys.readouterr()
        text = " ".join((shown.out + shown.err).split())
        line = (
            f"a role that was given access before may still read {P}. "
            "Run fluid preview destroy contract.fluid.yaml --pr 7 to drop it."
        )
        assert (line in text) is not revoked and (_held(account) == []) is revoked
        assert pe.load_record(project, "library.loans", 7).privacy == "failed"

    @pytest.mark.parametrize("reuse", [False, True])
    def test_a_contract_that_lost_a_database_of_the_preview_is_refused_before_any_sign_in(
        self, project, monkeypatch, reuse
    ) -> None:
        _make(monkeypatch)
        made = pe.load_record(project, "library.loans", 7)
        archive = pe.PreviewDatabase("ARCHIVE", "ARCHIVE__PR_7", ("LENDING",))
        pe.save_record(project, dataclasses.replace(made, databases=(*made.databases, archive)))
        session = FakeSession([])
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(reuse=reuse))
        assert caught.value.event == "preview_contract_changed"
        assert "holds ARCHIVE__PR_7, whose source" in caught.value.context["error"]
        assert "fluid preview destroy" in caught.value.suggestions[0]
        assert session.queries == [] and session.executed == []
        # The record still names both, so destroy drops both.
        assert pe.load_record(project, "library.loans", 7).previews == (P, "ARCHIVE__PR_7")

    @pytest.mark.parametrize("left", [True, False])
    def test_a_record_that_cannot_be_saved_is_added_to_the_error_not_put_in_its_place(
        self, project, monkeypatch, left
    ) -> None:
        account = _shared()
        session = account.session()
        if left:
            session.fail_on = ("^REVOKE", RuntimeError("connection lost"))
        else:
            account.source_grants = {
                name: [_grant(privilege, "REVIEW")]
                for name, privilege in (
                    ("LIBRARY", "USAGE"),
                    ("LIBRARY.LENDING", "USAGE"),
                    ("LIBRARY.LENDING.LOANS", "SELECT"),
                )
            }
            session.fail_on = ("^GRANT SELECT", RuntimeError("connection lost"))
        _use(monkeypatch, session)

        def refuse(_project: Any, _record: Any) -> None:
            raise PermissionError("read-only folder")

        monkeypatch.setattr(pe, "save_record", refuse)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(reuse=True, reviewer_roles=["REVIEW"]))
        assert caught.value.event == "preview_create_incomplete"
        error = caught.value.context["error"]
        assert (f"may still read {P}. " in error) is left
        assert ("only the running role can read it" in error) is not left
        assert "could not be saved (read-only folder)" in error
        assert "record says its privacy step failed" not in error

    @pytest.mark.parametrize("closing", [KeyboardInterrupt(), RuntimeError("no logout")])
    def test_a_connection_that_does_not_close_hides_nothing(
        self, project, monkeypatch, capsys, closing
    ) -> None:
        session = _shared().session()
        session.fail_on = ("^REVOKE", RuntimeError("connection lost"))
        _use(monkeypatch, session)

        @contextlib.contextmanager
        def connect(_contract: Any) -> Iterator[object]:
            try:
                yield object()
            finally:
                raise closing

        monkeypatch.setattr(cli, "_connect", connect)
        with pytest.raises((CLIError, KeyboardInterrupt)) as caught:
            cli.run_create(_args(reuse=True, reviewer_roles=["REVIEW"]))
        shown = capsys.readouterr()
        text = " ".join((shown.out + shown.err).split())
        if isinstance(caught.value, CLIError):
            assert caught.value.event == "preview_create_incomplete"
            text = caught.value.context["error"]
        assert f"a role that was given access before may still read {P}. " in text

    def test_an_interrupt_while_the_record_is_saved_still_names_the_preview(
        self, project, monkeypatch, capsys
    ) -> None:
        session = _shared().session()
        session.fail_on = ("^REVOKE", RuntimeError("connection lost"))
        _use(monkeypatch, session)

        def interrupt(_project: Any, _record: Any) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(pe, "save_record", interrupt)
        with pytest.raises(KeyboardInterrupt):
            cli.run_create(_args(reuse=True, reviewer_roles=["REVIEW"]))
        shown = capsys.readouterr()
        text = " ".join((shown.out + shown.err).split())
        assert f"may still read {P}. Run fluid preview destroy contract.fluid.yaml --pr 7" in text
        assert "could not be saved (KeyboardInterrupt)" in text

    def test_an_error_of_snowflake_before_the_first_change_is_typed(
        self, project, monkeypatch
    ) -> None:
        session = Snowflake().session()
        session.fail_on = ("^CREATE TRANSIENT DATABASE", RuntimeError("003001 no CREATE DATABASE"))
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args())
        assert caught.value.event == "preview_create_failed"
        assert caught.value.context["error"] == "003001 no CREATE DATABASE"
        assert pe.load_record(project, "library.loans", 7) is None

    def test_a_refusal_becomes_a_cli_error_with_its_suggestions(self, project, monkeypatch) -> None:
        account = Snowflake()
        account.extra.append((r"SHOW TAGS IN SCHEMA", []))
        _use(monkeypatch, account.session())
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args())
        assert caught.value.event == "preview_tags_missing"
        assert any(s.startswith("CREATE TAG IF NOT EXISTS") for s in caught.value.suggestions)
        assert pe.load_record(project, "library.loans", 7) is None

    @pytest.mark.parametrize(
        "over,event",
        [
            ({"pr": 0}, "preview_pr_invalid"),
            ({"ttl": "30d"}, "preview_options_invalid"),
            ({"reviewer_roles": ["x y"]}, "preview_options_invalid"),
        ],
    )
    def test_bad_options_are_refused_before_any_sign_in(
        self, project, monkeypatch, over, event
    ) -> None:
        session = FakeSession([])
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_create(_args(**over))
        assert caught.value.event == event
        assert session.queries == [] and session.executed == []

    def test_a_reserved_from_env_is_refused(self, project, monkeypatch) -> None:
        session = FakeSession([])
        _use(monkeypatch, session)
        with pytest.raises(Exception, match="reserved"):
            cli.run_create(_args(from_env="pr-3"))
        assert session.queries == []


def _guarded(tags: Dict[str, Any], exists: bool = True) -> FakeSession:
    def tag(sql: str) -> List[Dict[str, Any]]:
        name = re.search(r"SYSTEM\$GET_TAG\('LIBRARY\.LENDING\.(\w+)'", sql).group(1)  # type: ignore[union-attr]
        return [{"value": tags.get(name)}]

    rows = [{"name": P, "options": "TRANSIENT"}] if exists else []
    return FakeSession([(r"SYSTEM\$GET_TAG", tag), (r"SHOW DATABASES LIKE", rows)])


class TestDestroy:
    def test_destroy_drops_the_guarded_preview_and_its_record(
        self, project, monkeypatch, capsys
    ) -> None:
        _make(monkeypatch)
        capsys.readouterr()
        session = _guarded(GOOD)
        _use(monkeypatch, session)
        assert cli.run_destroy(_args(as_json=True)) == 0
        printed = json.loads(capsys.readouterr().out)
        assert printed == {
            "absent": [],
            "dropped": [P],
            "failed": {},
            "pr": 7,
            "record_deleted": True,
        }
        assert f'DROP DATABASE "{P}"' in session.executed
        assert pe.load_record(project, "library.loans", 7) is None

    def test_destroy_of_an_untagged_look_alike_is_refused_and_keeps_the_record(
        self, project, monkeypatch
    ) -> None:
        _make(monkeypatch)
        session = _guarded({})
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_destroy(_args())
        assert caught.value.event == "preview_guard_refused"
        assert "no FLUID_PREVIEW tag" in caught.value.context["error"]
        assert not [s for s in session.executed if s.startswith("DROP")]
        assert pe.load_record(project, "library.loans", 7) is not None

    def test_destroy_with_another_from_env_than_the_record_is_refused(
        self, project, monkeypatch
    ) -> None:
        _make(monkeypatch, from_env=None)
        session = _guarded(GOOD)
        _use(monkeypatch, session)
        with pytest.raises(CLIError) as caught:
            cli.run_destroy(_args(from_env="prod"))
        assert caught.value.event == "preview_env_mismatch"
        assert session.queries == [] and pe.load_record(project, "library.loans", 7) is not None

    def test_destroy_reads_the_databases_from_the_record(self, project, monkeypatch) -> None:
        _make(monkeypatch)
        # The contract now binds another database; the preview the record names still goes.
        (project / "contract.fluid.yaml").write_text(
            yaml.safe_dump(_contract()).replace("LIBRARY", "GYM"), encoding="utf-8"
        )
        session = _guarded(GOOD)
        _use(monkeypatch, session)
        assert cli.run_destroy(_args()) == 0
        assert f'DROP DATABASE "{P}"' in session.executed

    def test_a_preview_already_gone_deletes_the_record(self, project, monkeypatch) -> None:
        _make(monkeypatch)
        _use(monkeypatch, _guarded(GOOD, exists=False))
        assert cli.run_destroy(_args()) == 0
        assert pe.load_record(project, "library.loans", 7) is None


def test_destroy_without_a_record_that_finds_nothing_fails_and_says_why(
    project, monkeypatch
) -> None:
    _use(monkeypatch, _guarded(GOOD, exists=False))
    with pytest.raises(CLIError) as caught:
        cli.run_destroy(_args(from_env=None))
    assert caught.value.event == "preview_not_found"
    assert any("--from-env" in s for s in caught.value.suggestions)


def test_a_corrupt_record_of_another_preview_is_skipped_with_a_warning(
    project, monkeypatch, capsys
) -> None:
    bad = pe.record_path(project, "library.loans", 9)
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json")
    _use(monkeypatch, Snowflake().session())
    assert cli.run_create(_args()) == 0
    assert "preview record skipped" in capsys.readouterr().out
    assert pe.load_record(project, "library.loans", 7) is not None


def test_a_dry_run_sweep_says_what_it_would_keep_and_exits_one(
    project, monkeypatch, capsys
) -> None:
    session = _guarded({"FLUID_PREVIEW": None, "FLUID_PREVIEW_EXPIRES_AT": "2026-01-01T00:00:00Z"})
    session.answers.insert(0, (r"SHOW DATABASES LIKE 'LIBRARY__PR_%'", [{"name": P}]))
    _use(monkeypatch, session)
    assert cli.run_sweep(_args(dry_run=True)) == 1
    assert "would keep" in capsys.readouterr().out


def test_destroy_from_a_fresh_checkout_with_no_record_drops_the_guarded_preview(
    project, monkeypatch
) -> None:
    session = _guarded(GOOD)
    _use(monkeypatch, session)
    assert cli.run_destroy(_args()) == 0
    assert f'DROP DATABASE "{P}"' in session.executed


def test_create_refuses_a_record_of_this_pull_request_made_with_another_env(
    project, monkeypatch
) -> None:
    _make(monkeypatch, from_env="staging")
    session = FakeSession([])
    _use(monkeypatch, session)
    with pytest.raises(CLIError) as caught:
        cli.run_create(_args())
    assert caught.value.event == "preview_env_mismatch"
    assert "'staging'" in caught.value.context["error"] and session.queries == []


def test_destroy_never_signs_in_with_another_environments_settings(project, monkeypatch) -> None:
    _make(monkeypatch, from_env="staging")
    (project / "overlays").mkdir()
    (project / "overlays" / "staging.yaml").write_text("{not: [yaml", encoding="utf-8")
    session = _guarded(GOOD)
    _use(monkeypatch, session)
    with pytest.raises(CLIError) as caught:
        cli.run_destroy(_args())
    assert caught.value.event == "preview_env_unreadable"
    assert session.queries == [] and pe.load_record(project, "library.loans", 7) is not None


class TestSweepAndList:
    def test_sweep_exits_one_when_an_expired_preview_fails_the_guard(
        self, project, monkeypatch
    ) -> None:
        session = _guarded(
            {"FLUID_PREVIEW": None, "FLUID_PREVIEW_EXPIRES_AT": "2026-01-01T00:00:00Z"}
        )
        session.answers.insert(0, (r"SHOW DATABASES LIKE 'LIBRARY__PR_%'", [{"name": P}]))
        _use(monkeypatch, session)
        assert cli.run_sweep(_args()) == 1
        assert not [s for s in session.executed if s.startswith("DROP")]

    def test_list_reads_the_records(self, project, monkeypatch, capsys) -> None:
        _make(monkeypatch)
        capsys.readouterr()
        assert cli.run_list(_args(as_json=True)) == 0
        listed = json.loads(capsys.readouterr().out)
        assert [p["pr"] for p in listed["previews"]] == [7]

    def test_an_error_of_snowflake_in_a_live_list_is_typed(self, project, monkeypatch) -> None:
        _use(monkeypatch, FakeSession([(r".", RuntimeError("no active warehouse"))]))
        with pytest.raises(CLIError) as caught:
            cli.run_list(_args(live=True))
        assert caught.value.event == "preview_list_failed"
        assert caught.value.context["error"] == "no active warehouse"


class _Cursor:
    """A connector cursor over one scripted result: column names, then rows of its own types."""

    def __init__(self, columns: Any, rows: Any, statements: List[str]):
        self.description = None if columns is None else [(name,) for name in columns]
        self._rows = rows
        self._statements = statements

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def execute(self, sql: str) -> None:
        self._statements.append(sql)

    def fetchall(self) -> Any:
        if isinstance(self._rows, Exception):
            raise self._rows
        return self._rows


def _session(columns: Any, rows: Any) -> Any:
    """The CLI's session over forge's own connection, the connector's cursor scripted."""
    statements: List[str] = []
    connection = SnowflakeConnection(account="a", user="u")
    connection._conn = SimpleNamespace(cursor=lambda: _Cursor(columns, rows, statements))
    session = cli._SnowflakeSession(connection)
    session.statements = statements
    return session


def test_a_query_is_one_statement_and_its_rows_are_keyed_by_lower_case_column_name() -> None:
    session = _session(["name", "TABLE_SCHEMA"], [("LOANS", "LENDING")])
    rows = session.query("SHOW TABLES IN SCHEMA X")
    assert rows == [{"name": "LOANS", "table_schema": "LENDING"}]
    assert session.statements == ["SHOW TABLES IN SCHEMA X"]


def test_a_query_whose_rows_cannot_be_fetched_raises_instead_of_reading_as_empty() -> None:
    with pytest.raises(RuntimeError, match="no chunk"):
        _session(["name"], RuntimeError("no chunk")).query("SHOW GRANTS ON DATABASE X")
    with pytest.raises(RuntimeError, match="no columns"):
        _session(None, []).query("SHOW GRANTS ON DATABASE X")
    assert _session(["name"], []).query("SHOW GRANTS ON DATABASE X") == []


#: Every column the preview reads of a row, all of them text in Snowflake.
_COLUMNS = """arguments body database_name ddl external_access_integrations grantee grantee_name
granted_on granted_to is_dynamic is_external_function level name options owner policy_db
policy_kind policy_name policy_schema policy_status privilege property property_value
ref_arg_column_names ref_column_name return_type role schema_name signature table_name
table_schema table_type tag_database tag_name tag_schema tag_value text value""".split()


@pytest.mark.parametrize("column", _COLUMNS)
def test_a_column_reads_as_its_text_and_a_null_is_left_out(column: str) -> None:
    assert _session([column], [("Y",)]).query("SELECT 1") == [{column: "Y"}]
    assert _session([column], [(None,)]).query("SELECT 1") == [{}]


@pytest.mark.parametrize(
    "value, read",
    [
        (True, True),
        (False, False),
        (0, 0),
        (Decimal("7"), 7),
        (Decimal("0.5"), 0.5),
        (datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), "2026-01-02 03:04:05+00:00"),
        (b"\x0f", "0F"),
    ],
)
def test_the_connector_types_become_text_truth_values_or_numbers(value: Any, read: Any) -> None:
    ((got,),) = [row.values() for row in _session(["value"], [(value,)]).query("SELECT 1")]
    assert got == read and type(got) is type(read)


def test_two_columns_of_one_name_raise_instead_of_one_hiding_the_other() -> None:
    with pytest.raises(RuntimeError, match="two columns"):
        _session(["name", "NAME"], [("A", "B")]).query("SELECT 1")


def test_the_comparisons_that_open_or_close_a_preview_hold_over_the_cursor_rows() -> None:
    grants = _session(
        ["privilege", "granted_to", "grantee_name"],
        [("OWNERSHIP", "ROLE", "DEPLOY"), ("SELECT", "DATABASE_ROLE", "LIBRARY.READERS")],
    )
    shown, hidden = sp._shown_grants(grants, "TABLE", "LIBRARY.LENDING.LOANS")
    assert [(g.privilege, g.holder) for g in shown] == [("SELECT", "LIBRARY.READERS")]
    assert hidden == []
    tables = _session(
        ["TABLE_SCHEMA", "TABLE_NAME", "TABLE_TYPE", "IS_DYNAMIC"],
        [("LENDING", "NEWEST", "BASE TABLE", "YES"), ("LENDING", "SEEN", "VIEW", None)],
    )
    assert sp._objects(tables, "LIBRARY", ["LENDING"]) == [
        ("LENDING", "NEWEST", "DYNAMIC TABLE"),
        ("LENDING", "SEEN", "VIEW"),
    ]
    held = _session(
        ["privilege", "granted_on", "name"],
        [("APPLY MASKING POLICY", "ACCOUNT", "X"), ("USAGE", "ROLE", "PUBLIC")],
    )
    closure = sp.role_closure(held, "DEPLOY")
    assert closure.roles == ("DEPLOY", "PUBLIC")
    with pytest.raises(sp.PreviewRefusal, match="APPLY MASKING POLICY"):
        sp.check_running_role(closure, allow_governance_role=False)


def test_the_parser_has_the_four_actions() -> None:
    root = argparse.ArgumentParser()
    cli.register(root.add_subparsers())
    for argv in (
        ["preview", "create", "c.yaml", "--pr", "1"],
        ["preview", "list"],
        ["preview", "destroy", "c.yaml", "--pr", "1"],
        ["preview", "sweep", "c.yaml", "--expired"],
    ):
        assert callable(root.parse_args(argv).func)
    with pytest.raises(SystemExit):
        root.parse_args(["preview", "sweep", "c.yaml"])
