# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid preview create`` sends the same SQL, in the same order, as the sequences recorded in
``data/snowflake_preview_create_sequences.json``: every query and statement, the outcome and
the records it hands back, for success, reuse, each refusal, each failure after the first
change, and an interrupt. A change to the order of create's steps shows here first.

``FLUID_PREVIEW_SEQUENCES_WRITE=1`` writes the file again from the code as it is."""

from __future__ import annotations

import copy
import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from fluid_build import preview_env as pe
from fluid_build.providers.snowflake import preview as sp
from tests.providers.test_snowflake_preview import (
    MASK,
    NOW,
    ODD_NAME,
    FakeSession,
    P,
    Snowflake,
    _analyst_select,
    _closure_rows,
    _contract,
    _grant,
    _role,
    _shared,
    _target,
)

pytestmark = pytest.mark.unit

_FILE = Path(__file__).parent / "data" / "snowflake_preview_create_sequences.json"
_READER = {
    "LIBRARY": [_grant("USAGE", "REVIEW")],
    "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
    "LIBRARY.LENDING.LOANS": [_grant("SELECT", "REVIEW")],
}
_WITH_VIEW = [
    {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"},
    {"table_schema": "LENDING", "table_name": "LOANS_V", "table_type": "VIEW"},
]

Setup = Callable[[], Tuple[FakeSession, Dict[str, Any]]]


def _plain() -> Tuple[FakeSession, Dict[str, Any]]:
    return Snowflake(copied=_analyst_select()).session(), {}


def _reviewer() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake(objects=copy.deepcopy(_WITH_VIEW))
    account.source_grants = copy.deepcopy(_READER)
    return account.session(), {"reviewer_roles": ("REVIEW",)}


def _view_only_held_back() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake(objects=copy.deepcopy(_WITH_VIEW))
    account.source_grants = {
        "LIBRARY": [_grant("USAGE", "REVIEW")],
        "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
        "LIBRARY.LENDING.LOANS_V": [_grant("SELECT", "REVIEW")],
    }
    account.policies = {"LIBRARY.LENDING.LOANS": [MASK]}
    return account.session(), {"reviewer_roles": ("REVIEW",)}


def _database_role_reader() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake(objects=copy.deepcopy(_WITH_VIEW))
    account.source_grants = {
        "LIBRARY": [_grant("USAGE", "READERS", "DATABASE_ROLE")],
        "LIBRARY.LENDING": [_grant("USAGE", "READERS", "DATABASE_ROLE")],
        "LIBRARY.LENDING.LOANS": [_grant("SELECT", "READERS", "DATABASE_ROLE")],
    }
    account.closures["REVIEW"] = [
        {"privilege": "USAGE", "granted_on": "DATABASE_ROLE", "name": "LIBRARY.READERS"}
    ]
    account.closures["LIBRARY.READERS"] = []
    return account.session(), {"reviewer_roles": ("REVIEW",)}


def _reuse() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.preview_made = True
    account.on_preview = [
        {"privilege": "USAGE", "granted_to": "ROLE", "grantee_name": "OLD_REVIEW", "on": "DATABASE"}
    ]
    account.extra.append((r"SHOW SCHEMAS IN DATABASE", [{"name": "PUBLIC"}]))
    return account.session(), {"reuse": True}


def _privacy_stuck() -> Tuple[FakeSession, Dict[str, Any]]:
    session = Snowflake(copied=_analyst_select()).session()
    session.on_execute = []
    return session, {"reviewer_roles": ("REVIEW",)}


def _revoke_refused() -> Tuple[FakeSession, Dict[str, Any]]:
    session = Snowflake(copied=_analyst_select()).session()
    session.fail_on = ("^REVOKE", RuntimeError("003001 insufficient privileges"))
    return session, {}


def _reuse_shared_revoke_refused() -> Tuple[FakeSession, Dict[str, Any]]:
    session = _shared().session()
    session.fail_on = ("^REVOKE USAGE ON DATABASE", RuntimeError("003001 insufficient privileges"))
    return session, {"reuse": True, "reviewer_roles": ("REVIEW",)}


def _reuse_shared_roles_unreadable() -> Tuple[FakeSession, Dict[str, Any]]:
    account = _shared()
    account.closures["REVIEW"] = [ODD_NAME]
    return account.session(), {"reuse": True, "reviewer_roles": ("REVIEW",)}


def _clone_fails() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.extra.append((r"SHOW SCHEMAS IN DATABASE", [{"name": "PUBLIC"}]))
    session = account.session()
    session.fail_on = ("^CREATE SCHEMA", RuntimeError("the clone failed"))
    return session, {}


def _first_create_fails() -> Tuple[FakeSession, Dict[str, Any]]:
    session = Snowflake().session()
    session.fail_on = ("^CREATE TRANSIENT DATABASE", RuntimeError("003001 no CREATE DATABASE"))
    return session, {}


def _interrupt_at_grant() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.source_grants = copy.deepcopy(_READER)
    session = account.session()
    session.fail_on = ("^GRANT SELECT", KeyboardInterrupt())
    return session, {"reviewer_roles": ("REVIEW",)}


def _interrupt_at_first_create() -> Tuple[FakeSession, Dict[str, Any]]:
    session = Snowflake().session()
    session.fail_on = ("^CREATE TRANSIENT DATABASE", KeyboardInterrupt())
    return session, {}


def _at() -> Tuple[FakeSession, Dict[str, Any]]:
    return Snowflake().session(), {"at": "2026-12-21T00:00:00Z"}


def _intruder() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.source_grants = copy.deepcopy(_READER)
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
    return session, {"reviewer_roles": ("REVIEW",)}


def _tags_missing() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.extra.append((r"SHOW TAGS IN SCHEMA", [{"name": "FLUID_PREVIEW"}]))
    return account.session(), {}


def _governance_role() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.closures["DEPLOY"] = [
        {"privilege": "APPLY MASKING POLICY", "granted_on": "ACCOUNT", "name": "X"}
    ]
    return account.session(), {}


def _administrator() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.closures["DEPLOY"] = [_role("SYSADMIN")]
    account.closures["SYSADMIN"] = [_role("ACCOUNTADMIN")]
    return account.session(), {}


def _database_tags() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    account.source_grants = copy.deepcopy(_READER)
    account.container_tags = {
        "LIBRARY": [{"tag_name": "SENSITIVITY", "tag_value": "high", "level": "DATABASE"}]
    }
    return account.session(), {"reviewer_roles": ("REVIEW",)}


def _grant_on_the_copy_since_the_clone() -> Tuple[FakeSession, Dict[str, Any]]:
    account = Snowflake()
    session = account.session()
    function = {
        "privilege": "USAGE",
        "granted_on": "FUNCTION",
        "name": f"{P}.LENDING.SHELF_OF(NUMBER)",
    }

    def clone(sql: str) -> None:
        if sql.startswith("CREATE SCHEMA"):
            account.closures["REVIEW"].append(dict(function))
            account.closures["PUBLIC"].append(dict(function))

    session.on_execute.insert(0, clone)
    return session, {"reviewer_roles": ("REVIEW",)}


SCENARIOS: Dict[str, Setup] = {
    "plain": _plain,
    "reviewer": _reviewer,
    "view_only_held_back": _view_only_held_back,
    "database_role_reader": _database_role_reader,
    "reuse": _reuse,
    "privacy_stuck": _privacy_stuck,
    "revoke_refused": _revoke_refused,
    "reuse_shared_revoke_refused": _reuse_shared_revoke_refused,
    "reuse_shared_roles_unreadable": _reuse_shared_roles_unreadable,
    "clone_fails": _clone_fails,
    "first_create_fails": _first_create_fails,
    "interrupt_at_grant": _interrupt_at_grant,
    "interrupt_at_first_create": _interrupt_at_first_create,
    "at": _at,
    "intruder": _intruder,
    "tags_missing": _tags_missing,
    "governance_role": _governance_role,
    "administrator": _administrator,
    "database_tags": _database_tags,
    "grant_on_the_copy_since_the_clone": _grant_on_the_copy_since_the_clone,
}


def _run(setup: Setup) -> Dict[str, Any]:
    session, over = setup()
    records: List[Optional[pe.PreviewRecord]] = []
    options = sp.CreateOptions(pr=7, ttl=timedelta(hours=72), from_env="prod", **over)
    outcome = "done"
    try:
        result = sp.create(
            session, _contract(), _target(), options, now=NOW, on_record=records.append
        )
        outcome = (
            f"done privacy={result.record.privacy} grants={len(result.record.reviewer_grants)}"
        )
    except BaseException as exc:  # noqa: BLE001 - the outcome is part of the sequence
        event = getattr(exc, "event", None) or getattr(getattr(exc, "cause", None), "event", None)
        outcome = f"{type(exc).__name__} {event or ''}".strip()
        if isinstance(exc, sp.PrivacyFailed):
            outcome += f" not_private={list(exc.not_private)}"
    return {
        "log": [f"{kind} {sql}" for kind, sql in session.log],
        "outcome": outcome,
        "records": [r.privacy if r is not None else None for r in records],
    }


def _recorded() -> Dict[str, Any]:
    return {name: _run(setup) for name, setup in SCENARIOS.items()}


def test_the_sequences_file_covers_every_scenario() -> None:
    if os.environ.get("FLUID_PREVIEW_SEQUENCES_WRITE") == "1":
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(json.dumps(_recorded(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
    assert sorted(json.loads(_FILE.read_text(encoding="utf-8"))) == sorted(SCENARIOS)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_create_sends_the_recorded_sequence(name: str) -> None:
    expected = json.loads(_FILE.read_text(encoding="utf-8"))[name]
    got = _run(SCENARIOS[name])
    assert got["outcome"] == expected["outcome"]
    assert got["records"] == expected["records"]
    assert got["log"] == expected["log"]


def test_the_scenarios_reach_every_ending() -> None:
    outcomes = {
        v["outcome"].split(" ")[0] for v in json.loads(_FILE.read_text(encoding="utf-8")).values()
    }
    assert {
        "done",
        "PreviewRefusal",
        "PrivacyFailed",
        "RuntimeError",
        "KeyboardInterrupt",
    } <= outcomes
    assert len(_closure_rows({})("SHOW GRANTS TO ROLE X")) == 0
