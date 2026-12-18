# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two command-line surfaces that accepted what they could not honour.

* ``fluid workspace changes approve`` only takes a request that is in review, and nothing
  moved a request there, so no request could be approved. ``changes review`` is that step,
  and both steps take the 8-character id that ``changes list`` shows.
* ``fluid plan --mode`` took any string and stamped it into ``plan.json``. It takes the modes
  a plan can be applied in, as ``fluid apply --mode`` does.
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
from pathlib import Path

import pytest

from fluid_build.cli.workspace import (
    ChangeRequestStatus,
    WorkspaceManager,
    handle_change_management,
)
from fluid_build.forge.core.apply_modes import CANONICAL_CHOICES, PLAN_CHOICES


@pytest.fixture
def manager(tmp_path: Path) -> WorkspaceManager:
    return WorkspaceManager(workspace_dir=tmp_path)


def _status(manager: WorkspaceManager, request_id: str) -> ChangeRequestStatus:
    return next(r for r in manager.get_change_requests() if r.id == request_id).status


def test_a_request_is_approved_after_it_is_put_in_review(manager: WorkspaceManager) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})

    assert manager.approve_change_request(request_id, "bob") is False
    assert manager.request_review(request_id, "alice", ["bob"]) is True
    assert _status(manager, request_id) is ChangeRequestStatus.IN_REVIEW
    assert manager.approve_change_request(request_id, "bob") is True
    assert _status(manager, request_id) is ChangeRequestStatus.APPROVED


def test_review_names_the_reviewers_once(manager: WorkspaceManager) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})

    manager.request_review(request_id, "alice", ["bob", "bob", "carol"])

    request = next(r for r in manager.get_change_requests() if r.id == request_id)
    assert request.reviewers == ["bob", "carol"]


@pytest.mark.parametrize("state", ["in_review", "approved"])
def test_only_an_open_request_goes_into_review(manager: WorkspaceManager, state: str) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})
    manager.request_review(request_id, "alice")
    if state == "approved":
        manager.approve_change_request(request_id, "bob")

    assert manager.request_review(request_id, "alice") is False
    assert _status(manager, request_id).value == state


def test_the_short_id_from_the_listing_names_the_request(manager: WorkspaceManager) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})
    short = request_id[:8]

    assert manager.request_review(short, "alice") is True
    assert manager.approve_change_request(short, "bob") is True
    assert _status(manager, request_id) is ChangeRequestStatus.APPROVED


def _rename(manager: WorkspaceManager, old: str, new: str) -> None:
    with sqlite3.connect(manager.db_path) as conn:
        conn.execute("UPDATE change_requests SET id = ? WHERE id = ?", (new, old))


def test_a_prefix_two_requests_share_names_neither(manager: WorkspaceManager) -> None:
    first = manager.create_change_request("One", "d", "alice", "c.yaml", {})
    second = manager.create_change_request("Two", "d", "alice", "c.yaml", {})
    _rename(manager, first, "abcd1111-0000-0000-0000-000000000001")
    _rename(manager, second, "abcd2222-0000-0000-0000-000000000002")

    assert manager.resolve_change_request_id("abcd") is None
    assert manager.request_review("abcd", "alice") is False
    assert manager.resolve_change_request_id("abcd1") == "abcd1111-0000-0000-0000-000000000001"
    assert manager.resolve_change_request_id("") is None
    assert manager.resolve_change_request_id("no-such-id") is None


def test_a_prefix_shorter_than_four_characters_names_nothing(manager: WorkspaceManager) -> None:
    request_id = manager.create_change_request("One", "d", "alice", "c.yaml", {})

    assert manager.resolve_change_request_id(request_id[:3]) is None
    assert manager.request_review(request_id[:3], "alice") is False
    assert manager.resolve_change_request_id(request_id[:4]) == request_id
    assert manager.resolve_change_request_id(request_id) == request_id


def _changes(action: str, request_id: str, **extra) -> argparse.Namespace:
    return argparse.Namespace(changes_action=action, request_id=request_id, **extra)


def test_approve_says_to_review_first(
    manager: WorkspaceManager, capsys: pytest.CaptureFixture[str]
) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})
    logger = logging.getLogger("test")

    code = handle_change_management(
        _changes("approve", request_id[:8], approver="bob"), manager, logger
    )

    assert code == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "fluid workspace changes review" in out


def test_review_then_approve_through_the_command_handlers(manager: WorkspaceManager) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})
    logger = logging.getLogger("test")

    review = _changes("review", request_id[:8], reviewer=["bob"], requester="alice")
    assert handle_change_management(review, manager, logger) == 0
    assert handle_change_management(review, manager, logger) == 1  # no longer open
    approve = _changes("approve", request_id[:8], approver="bob")
    assert handle_change_management(approve, manager, logger) == 0
    assert _status(manager, request_id) is ChangeRequestStatus.APPROVED


def test_a_refusal_survives_ids_that_are_rich_markup(
    manager: WorkspaceManager, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = logging.getLogger("test")

    for action, extra in (
        ("review", {"reviewer": [], "requester": "a"}),
        ("approve", {"approver": "b"}),
    ):
        code = handle_change_management(_changes(action, "[/x]", **extra), manager, logger)
        assert code == 1
    assert "[/x]" in capsys.readouterr().out


def test_a_refusal_survives_an_unreadable_row(
    manager: WorkspaceManager, capsys: pytest.CaptureFixture[str]
) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})
    manager.request_review(request_id, "alice")
    with sqlite3.connect(manager.db_path) as conn:
        conn.execute("UPDATE change_requests SET comments = '{bad' WHERE id = ?", (request_id,))
    logger = logging.getLogger("test")

    code = handle_change_management(
        _changes("approve", request_id[:8], approver="bob"), manager, logger
    )

    assert code == 1
    assert "could not be saved" in " ".join(capsys.readouterr().out.split())


def test_a_refusal_survives_a_status_no_step_knows(
    manager: WorkspaceManager, capsys: pytest.CaptureFixture[str]
) -> None:
    request_id = manager.create_change_request("Fix", "d", "alice", "c.yaml", {})
    with sqlite3.connect(manager.db_path) as conn:
        conn.execute("UPDATE change_requests SET status = 'weird' WHERE id = ?", (request_id,))
    logger = logging.getLogger("test")

    review = _changes("review", request_id[:8], reviewer=[], requester="a")
    assert handle_change_management(review, manager, logger) == 1
    assert (
        handle_change_management(_changes("approve", request_id[:8], approver="b"), manager, logger)
        == 1
    )
    assert "could not be read" in " ".join(capsys.readouterr().out.split())


def test_the_workspace_parser_has_the_review_step() -> None:
    from fluid_build.cli import workspace

    root = argparse.ArgumentParser()
    workspace.register(root.add_subparsers(dest="command"))

    args = root.parse_args(
        ["workspace", "changes", "review", "abc12345", "--reviewer", "bob", "--reviewer", "carol"]
    )

    assert (args.changes_action, args.request_id, args.reviewer) == (
        "review",
        "abc12345",
        ["bob", "carol"],
    )


def _plan_parser() -> argparse.ArgumentParser:
    from fluid_build.cli import plan

    root = argparse.ArgumentParser()
    plan.register(root.add_subparsers(dest="command"))
    return root


@pytest.mark.parametrize("mode", PLAN_CHOICES)
def test_plan_takes_each_mode_a_plan_can_be_applied_in(mode: str) -> None:
    assert _plan_parser().parse_args(["plan", "c.yaml", "--mode", mode]).mode == mode


@pytest.mark.parametrize("mode", ["reconcile", "maintain", "replac", "AMEND", ""])
def test_plan_refuses_a_mode_no_plan_is_made_for(
    mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as refused:
        _plan_parser().parse_args(["plan", "c.yaml", "--mode", mode])

    assert refused.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_plan_modes_are_the_apply_modes_that_take_a_plan() -> None:
    assert set(CANONICAL_CHOICES) - set(PLAN_CHOICES) == {"reconcile", "maintain"}
    assert PLAN_CHOICES == [m for m in CANONICAL_CHOICES if m not in ("reconcile", "maintain")]
