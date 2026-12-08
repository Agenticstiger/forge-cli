# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""State kept before an environment had a location of its own: whose is it?

The state a run without ``--env`` keeps does not say which environment wrote it, so a run
with one that finds its own location empty and this provider's resources at the old
location must not plan (every resource would be created again) and must not guess. These
rows drive the question end to end on local state with real ``tofu`` and hand-written state
files (nothing is installed to read them): the refusal and its fix, the three answers
(this environment's, another's, ``default``), the copy that leaves its source, the
read-only passes, and the check for a copy that an earlier answer already made in a sibling
environment, which starts this one empty and refuses a second claim on the same state.
``test_state_env_owner_moto.py`` runs the remote half against moto.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import runner
from fluid_build.iac import state_migration as mig

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.databricks,
    pytest.mark.skipif(runner.tofu_path() is None, reason="tofu binary not installed"),
]

_DBX = 'provider["registry.opentofu.org/databricks/databricks"]'
_GOOGLE = 'provider["registry.opentofu.org/hashicorp/google"]'
_CONTRACT = {"id": "library.loans", "name": "Loans"}
_LOG = logging.getLogger("test.iac.state_env_owner")


def _job(name: str, object_id: Optional[str], provider: str = _DBX) -> Dict[str, Any]:
    attributes: Dict[str, Any] = {} if object_id is None else {"id": object_id}
    return {
        "mode": "managed",
        "type": "databricks_job" if provider == _DBX else "google_storage_bucket",
        "name": name,
        "provider": provider,
        "instances": [{"schema_version": 0, "attributes": attributes, "sensitive_attributes": []}],
    }


def _doc(lineage: str, *resources: Dict[str, Any], serial: int = 3) -> Dict[str, Any]:
    return {
        "version": 4,
        "terraform_version": "1.12.0",
        "serial": serial,
        "lineage": lineage,
        "outputs": {},
        "resources": list(resources),
    }


_LINEAGE = "11111111-aaaa-bbbb-cccc-000000000001"
_OLD = _doc(_LINEAGE, _job("loans", "job-1"), _job("alerts", "alert-1"))
_IDS = ("job-1", "alert-1")


class _Workspace:
    """One workspace directory: the contract's old workdir and each environment's own."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.parent = root / ".fluid" / "iac" / "databricks" / "library_loans"

    def args(self, env: Optional[str], owner: Optional[str] = None) -> argparse.Namespace:
        return argparse.Namespace(
            env=env,
            state_backend=None,
            workspace_dir=str(self.root),
            state_owner_env=owner,
            migrate_state_encryption=False,
            contract=None,
        )

    def write(self, where: Path, doc: Any) -> Path:
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        return where

    def seed_old(self, doc: Any = _OLD) -> Path:
        return self.write(self.parent / "terraform.tfstate", doc)

    def seed_env(self, env: str, doc: Any) -> Path:
        return self.write(self.parent / env / "terraform.tfstate", doc)

    def target(self, env: str, owner: Optional[str] = None) -> "engine.StateTarget":
        target = engine.resolve_state_target(self.args(env, owner), _CONTRACT, "databricks")
        target.workdir.mkdir(parents=True, exist_ok=True)
        (target.workdir / "main.tf.json").write_text('{"terraform": {}}', encoding="utf-8")
        assert runner.tofu_init(str(target.workdir), backend=False, env=_tofu_env()).ok
        return target

    def run(self, env, owner=None, *, migrate=True, ask="apply"):
        target = self.target(env, owner)
        return target, engine.reconcile_state_key(
            target, "databricks", _tofu_env(), _LOG, migrate=migrate, ask=ask
        )


def _tofu_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "TF_WORKSPACE"}


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in ("FLUID_STATE_BACKEND", "FLUID_STATE_ENCRYPTION", "TF_WORKSPACE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def ws(tmp_path) -> _Workspace:
    return _Workspace(tmp_path)


def _said(capfd) -> str:
    out, err = capfd.readouterr()
    return " ".join((out + err).split())


def _refusal(ws: _Workspace, env: str, owner=None, **kw) -> CLIError:
    with pytest.raises(CLIError) as raised:
        ws.run(env, owner, **kw)
    return raised.value


def _no_object_id_in(*texts: str) -> None:
    for text in texts:
        for object_id in _IDS:
            assert object_id not in text


# --- the question -----------------------------------------------------------


def test_without_an_answer_the_old_state_is_asked_about_and_nothing_moves(ws, capfd):
    old = ws.seed_old()
    before = old.read_bytes()

    err = _refusal(ws, "prod")

    assert err.event == "state_env_owner_unknown"
    text = err.context["error"]
    assert str(old.resolve()) in text and "--env prod" in text
    assert "nothing was moved and nothing was planned" in text
    fixes = " ".join(err.suggestions)
    assert "--state-owner-env prod" in fixes
    assert "--state-owner-env <that environment>" in fixes
    assert "--state-owner-env default" in fixes
    assert "never put --state-owner-env in a pipeline" in fixes
    assert "already copied to another environment" in fixes
    assert old.read_bytes() == before
    assert not (ws.parent / "prod" / "terraform.tfstate").exists()
    _no_object_id_in(text, fixes, _said(capfd))


def test_the_same_question_is_asked_of_a_dry_run_and_a_read_only_pass(ws):
    ws.seed_old()
    dry = _refusal(ws, "prod", migrate=False)
    read = _refusal(ws, "prod", migrate=False, ask="read")
    assert dry.event == read.event == "state_env_owner_unknown"
    assert read.suggestions[-1] == "Then run this command again."
    plan = _refusal(ws, "prod", ask="plan")
    # Every answer is given with `plan --tofu`, which deploys nothing.
    for fix in (dry, plan, read):
        assert any(
            "fluid plan <contract> --tofu --env prod --state-owner-env prod" in line
            for line in fix.suggestions
        )
        assert not any("fluid apply" in line for line in fix.suggestions)


def test_no_old_state_is_no_question(ws):
    target, outcome = ws.run("prod")
    assert outcome is None
    assert not (target.workdir / "terraform.tfstate").exists()


def test_an_empty_old_state_is_no_question(ws):
    ws.seed_old(_doc(_LINEAGE))
    _, outcome = ws.run("prod")
    assert outcome.outcome == mig.NOTHING


def test_another_cloud_s_old_state_is_left_alone_and_not_asked_about(ws):
    ws.seed_old(_doc(_LINEAGE, _job("assets", "bucket-1", _GOOGLE)))
    _, outcome = ws.run("prod")
    assert outcome.outcome == mig.OTHER_PROVIDER


def test_an_old_state_of_two_clouds_is_refused_as_before(ws):
    ws.seed_old(_doc(_LINEAGE, _job("a", "job-1"), _job("b", "bucket-1", _GOOGLE)))
    assert _refusal(ws, "prod").event == "state_migration_ambiguous"


# --- the answers ------------------------------------------------------------


def test_the_answer_of_this_environment_copies_the_state_and_leaves_its_source(ws, capfd):
    old = ws.seed_old()
    before = old.read_bytes()

    target, outcome = ws.run("prod", "prod")

    assert outcome.outcome == mig.MIGRATED and outcome.resources == 2
    new = mig.read_state(target.workdir, _tofu_env())
    # What `tofu state pull` prints is normalised, so the objects are compared, not bytes.
    assert mig._managed_ids(new.resources) == mig._managed_ids(_OLD["resources"])
    assert new.resources and len(new.resources) == 2
    assert old.read_bytes() == before
    said = _said(capfd)
    assert "state move: moved 2 resource(s) from local:" in said
    assert "the old object is left in place" in said
    assert "remove the old file yourself" in said
    assert f"rm {old.resolve()}" in outcome.cleanup_hint()
    _no_object_id_in(said)

    # A second run finds the state where it belongs: nothing moves, and an answer still
    # on the command line is told it was not needed.
    again_target, again = ws.run("prod", "prod")
    assert again.outcome == mig.CURRENT
    assert "--state-owner-env was not needed" in _said(capfd)


@pytest.mark.parametrize("answer", ["dev", "default", "DEFAULT"])
def test_the_answer_of_another_environment_or_default_leaves_the_old_state_unread(
    ws, capfd, answer
):
    # Unreadable on purpose: an answer that is not this environment's never reads it.
    old = ws.seed_old("not a state document")

    target, outcome = ws.run("prod", answer)

    assert outcome.outcome == mig.LEFT
    said = _said(capfd)
    assert f"--state-owner-env {answer.lower()}: not prod's); prod starts empty" in said
    assert old.read_text(encoding="utf-8") == "not a state document"
    kept = mig.read_state(target.workdir, _tofu_env())
    assert kept.answer == answer.lower() and not kept.resources


def test_an_answer_that_nothing_needed_is_told_so_not_ignored(ws, capfd):
    ws.run("prod", "prod")  # no old state at all
    assert "--state-owner-env was not needed" in _said(capfd)


def test_the_dry_run_with_this_environment_s_answer_reads_the_old_workdir(ws):
    old = ws.seed_old()
    target = ws.target("prod", "prod")
    read = engine.read_target(target, "databricks", _tofu_env(), _LOG)
    assert read.workdir == old.resolve().parent
    assert not (target.workdir / "terraform.tfstate").exists()


@pytest.mark.parametrize("answer", ["a b", "../x", "tfplan", ""])
def test_an_answer_that_cannot_name_an_environment_is_refused(ws, answer):
    with pytest.raises(CLIError) as raised:
        engine.resolve_state_target(ws.args("prod", answer), _CONTRACT, "databricks")
    assert raised.value.event == "apply_state_env_invalid"
    assert "--state-owner-env" in raised.value.context["error"]


@pytest.mark.parametrize("answer", ["prod", "default"])
def test_an_answer_without_an_environment_is_refused(ws, answer):
    with pytest.raises(CLIError) as raised:
        engine.resolve_state_target(ws.args(None, answer), _CONTRACT, "databricks")
    assert raised.value.event == "apply_state_owner_without_env"
    assert raised.value.suggestions == ["Add --env, or drop --state-owner-env."]


# --- a copy an earlier answer already made ----------------------------------


def test_a_local_copy_in_a_sibling_starts_this_environment_empty_without_asking(ws, capfd):
    ws.seed_old()
    ws.run("prod", "prod")  # prod's answer: the real copy
    _said(capfd)

    target, outcome = ws.run("dev")  # dev, no answer

    assert outcome.outcome == mig.SIBLING
    assert [name for name, _ in outcome.holders] == ["prod"]
    said = _said(capfd)
    assert "was already copied to prod (local:" in said and "dev starts empty" in said
    assert not (target.workdir / "terraform.tfstate").exists()
    _no_object_id_in(said)


def _same_objects_elsewhere(ws: _Workspace) -> Path:
    """The old state's objects under another lineage: a remote copy, or another workspace or
    account holding objects of the same names. It cannot be told which."""
    return ws.seed_env(
        "prod",
        _doc(
            "99999999-new-lineage",
            _job("loans", "job-1"),
            _job("alerts", "alert-1"),
            _job("extra", "job-9"),
        ),
    )


def test_the_same_objects_are_evidence_that_is_asked_about_not_decided(ws, capfd):
    ws.seed_old()
    prod = _same_objects_elsewhere(ws)

    err = _refusal(ws, "dev")

    assert err.event == "state_env_owner_unknown"
    assert f"The state of prod (local: {prod.resolve()}) holds the same 2 object(s)" in (
        err.context["error"]
    )
    fixes = " ".join(err.suggestions)
    command = "fluid plan <contract> --tofu --env dev --state-owner-env"
    assert f"If it was copied to prod, run: {command} prod (dev starts empty)." in fixes
    assert "separate workspace or account" in fixes and f"{command} dev (copies it)." in fixes
    assert not (ws.parent / "dev" / "terraform.tfstate").exists()
    _no_object_id_in(err.context["error"], fixes, _said(capfd))


def test_either_answer_to_the_evidence_is_taken(ws):
    ws.seed_old()
    _same_objects_elsewhere(ws)
    _, left = ws.run("dev", "prod")  # it was copied to prod: dev starts empty
    assert left.outcome == mig.LEFT
    _, moved = ws.run("dev", "dev")  # prod only holds the same names: dev's own
    assert moved.outcome == mig.MIGRATED


def test_an_object_replaced_since_the_copy_means_dev_is_asked(ws):
    ws.seed_old()
    ws.seed_env(
        "prod", _doc("99999999-new-lineage", _job("loans", "job-1"), _job("alerts", "alert-2"))
    )
    assert _refusal(ws, "dev").event == "state_env_owner_unknown"


def test_a_fresh_environment_that_shares_one_id_is_still_asked(ws):
    ws.seed_old()
    ws.seed_env("qa", _doc("88888888-qa", _job("grant", "job-1")))
    assert _refusal(ws, "dev").event == "state_env_owner_unknown"


def test_an_old_state_with_no_ids_never_matches_by_objects(ws):
    ws.seed_old(_doc(_LINEAGE, _job("loans", None)))
    ws.seed_env("prod", _doc("99999999-other", _job("loans", None), _job("more", "job-9")))
    assert _refusal(ws, "dev").event == "state_env_owner_unknown"


def test_two_siblings_that_hold_the_copy_are_both_named(ws, capfd):
    ws.seed_old()
    ws.seed_env("prod", _doc(_LINEAGE, _job("loans", "job-1"), _job("alerts", "alert-1")))
    ws.seed_env("qa", _doc(_LINEAGE, _job("loans", "job-1")))  # a copy changed since
    _, outcome = ws.run("dev")
    assert [name for name, _ in outcome.holders] == ["prod", "qa"]
    said = _said(capfd)
    assert "prod (local:" in said and "qa (local:" in said


def test_an_answer_that_claims_a_copied_state_for_a_second_environment_is_refused(ws):
    ws.seed_old()
    prod = ws.seed_env("prod", _OLD)
    err = _refusal(ws, "dev", "dev")
    assert err.event == "state_env_owner_taken"
    assert "one state cannot belong to two environments" in err.context["error"]
    assert f"prod (local: {prod.resolve()})" in err.context["error"]
    assert any("--state-owner-env prod" in fix for fix in err.suggestions)
    # Never advise removing another environment's state.
    assert "remove" not in " ".join(err.suggestions)
    assert not (ws.parent / "dev" / "terraform.tfstate").exists()
    _no_object_id_in(err.context["error"], " ".join(err.suggestions))


def test_another_environment_s_answer_is_not_stopped_by_a_copy(ws):
    ws.seed_old()
    ws.seed_env("prod", _OLD)
    _, outcome = ws.run("dev", "prod")
    assert outcome.outcome == mig.LEFT


def test_a_sibling_that_cannot_be_read_still_asks_and_is_named(ws):
    ws.seed_old()
    ws.seed_env("prod", "not a state document")
    err = _refusal(ws, "dev")
    assert err.event == "state_env_owner_unknown"
    assert "state of prod could not be read" in err.context["error"]


def test_the_answer_of_the_run_s_own_environment_still_copies_when_a_sibling_is_unreadable(ws):
    ws.seed_old()
    ws.seed_env("prod", "not a state document")
    _, outcome = ws.run("dev", "dev")
    assert outcome.outcome == mig.MIGRATED


# --- never fail open ----------------------------------------------------------


def _unreadable(path: Path):
    """``chmod 000`` for the test's life (skipped for a root user, who reads anyway)."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root reads a mode 000 path")
    mode = path.stat().st_mode
    path.chmod(0)
    return lambda: path.chmod(mode)


def test_a_sibling_that_cannot_be_looked_at_still_asks_and_is_named(ws):
    ws.seed_old()
    prod = ws.seed_env("prod", _OLD).parent
    restore = _unreadable(prod)
    try:
        err = _refusal(ws, "dev")
    finally:
        restore()
    assert err.event == "state_env_owner_unknown"
    assert "prod could not be read" in err.context["error"]
    assert not (ws.parent / "dev" / "terraform.tfstate").exists()


def test_an_old_state_that_cannot_be_read_is_refused_not_taken_for_none(ws):
    old = ws.seed_old()
    restore = _unreadable(old)
    try:
        err = _refusal(ws, "prod")
    finally:
        restore()
    assert err.event.startswith("state_migration_") or err.event.startswith("opentofu_")
    assert not (ws.parent / "prod" / "terraform.tfstate").exists()


def test_a_linked_sibling_state_cannot_make_this_environment_start_empty(ws):
    old = ws.seed_old()
    sibling = ws.parent / "prod" / "terraform.tfstate"
    sibling.parent.mkdir()
    sibling.symlink_to(old)  # the same lineage, but not a copy anyone made
    assert _refusal(ws, "dev").event == "state_env_owner_unknown"


def test_an_answer_that_differs_only_in_case_is_refused(ws):
    with pytest.raises(CLIError) as raised:
        engine.resolve_state_target(ws.args("prod", "Prod"), _CONTRACT, "databricks")
    assert raised.value.event == "apply_state_env_invalid"
    assert "only in case" in raised.value.context["error"]


# --- a state without resources is not the environment's yet -------------------


def test_an_empty_state_left_behind_does_not_stop_the_copy(ws):
    """What an adoption taken back by a dry run leaves at the environment's location."""
    old = ws.seed_old()
    before = old.read_bytes()
    ws.seed_env("prod", _doc("55555555-left-behind"))

    target, outcome = ws.run("prod", "prod")

    assert outcome.outcome == mig.MIGRATED and outcome.resources == 2
    read = mig.read_state(target.workdir, _tofu_env())
    assert mig._managed_ids(read.resources) == mig._managed_ids(_OLD["resources"])
    assert old.read_bytes() == before


def test_an_empty_state_left_behind_is_still_asked_about(ws):
    ws.seed_old()
    ws.seed_env("prod", _doc("55555555-left-behind"))
    assert _refusal(ws, "prod").event == "state_env_owner_unknown"


# --- workspace state is never taken for none ----------------------------------


def _park(ws: _Workspace, name: str) -> Path:
    return ws.write(ws.parent / "terraform.tfstate.d" / name / "terraform.tfstate", _OLD)


def _run_workspace(ws: _Workspace, env: str, owner=None, *, name: str = "blue"):
    target = engine.resolve_state_target(ws.args(env, owner), _CONTRACT, "databricks")
    return engine.reconcile_state_key(
        target, "databricks", {**_tofu_env(), "TF_WORKSPACE": name}, _LOG, migrate=True
    )


def test_workspace_state_kept_without_an_environment_stops_the_run(ws):
    parked = _park(ws, "blue")
    with pytest.raises(CLIError) as raised:
        _run_workspace(ws, "prod")
    assert raised.value.event == "state_env_workspace_unmoved"
    assert str(parked) in raised.value.context["error"]
    with pytest.raises(CLIError):
        _run_workspace(ws, "prod", "prod")


def test_workspace_state_that_is_not_this_environment_s_can_be_left(ws, capfd):
    _park(ws, "blue")
    outcome = _run_workspace(ws, "prod", "default")
    assert outcome.outcome == mig.LEFT
    assert "prod starts empty" in _said(capfd)


# --- the answer is kept --------------------------------------------------------


def test_a_leave_answer_is_kept_so_the_next_run_is_not_asked(ws, capfd):
    old = ws.seed_old()
    before = old.read_bytes()
    ws.run("prod", "default")
    _said(capfd)

    target, outcome = ws.run("prod")  # a pipeline's run: no answer

    assert outcome.outcome == mig.LEFT and outcome.recorded
    assert "--state-owner-env default, answered earlier: not prod's); prod starts empty" in (
        _said(capfd)
    )
    kept = mig.read_state(target.workdir, _tofu_env())
    assert kept.answer == "default" and not kept.resources
    assert old.read_bytes() == before


def test_a_dry_run_keeps_no_answer(ws):
    ws.seed_old()
    ws.run("prod", "default", migrate=False)
    assert not (ws.parent / "prod" / "terraform.tfstate").exists()
    assert _refusal(ws, "prod").event == "state_env_owner_unknown"


def test_a_later_answer_of_the_run_s_own_replaces_the_kept_one(ws):
    ws.seed_old()
    ws.run("prod", "default")
    _, outcome = ws.run("prod", "prod")
    assert outcome.outcome == mig.MIGRATED


def test_an_environment_emptied_after_its_copy_is_not_asked_again(ws):
    ws.seed_old()
    ws.seed_env("prod", _doc(_LINEAGE, serial=9))  # prod's copy, everything destroyed since
    _, outcome = ws.run("prod")
    assert outcome.outcome == mig.CURRENT


def test_the_evidence_is_shown_with_an_explicit_claim(ws, capfd):
    ws.seed_old()
    prod = _same_objects_elsewhere(ws)
    _, outcome = ws.run("dev", "dev")
    assert outcome.outcome == mig.MIGRATED
    # The line itself (the printed one wraps a long path at the terminal width).
    note = f"Note: the state of prod (local: {prod.resolve()}) holds the same 2 object(s)"
    assert note in outcome.summary()
    said = _said(capfd)
    assert "Note: the state of prod" in said
    _no_object_id_in(said, outcome.summary())


def test_the_drift_pass_sees_workspace_state_kept_without_an_environment(ws, monkeypatch):
    from fluid_build.cli import _diff_state

    _park(ws, "blue")
    monkeypatch.setenv("TF_WORKSPACE", "blue")
    target = engine.resolve_state_target(ws.args("prod"), _CONTRACT, "databricks")
    assert _diff_state._kept_without_env(target)


def _applied_builtin_state(where: Path) -> Path:
    """A real state holding one resource that needs no provider (``terraform_data``)."""
    where.parent.mkdir(parents=True, exist_ok=True)
    maker = where.parent / "maker"
    maker.mkdir()
    module = {
        "terraform": {"backend": {"local": {"path": str(where)}}},
        "resource": {"terraform_data": {"x": {"input": "kept"}}},
    }
    (maker / "main.tf.json").write_text(json.dumps(module), encoding="utf-8")
    for step in (runner.tofu_init, runner.tofu_plan, runner.tofu_apply):
        result = step(str(maker), env=_tofu_env())
        assert result.ok, result.stderr
    return where


def test_the_answer_write_never_destroys_resources_that_appeared(ws):
    """An apply of this environment finishing between the empty read and the answer write."""
    state = _applied_builtin_state(ws.parent / "prod" / "terraform.tfstate")
    before = state.read_bytes()

    with pytest.raises(mig.StateMigrationError) as raised:
        mig._record_answer({"local": {"path": str(state)}}, "default", _tofu_env(), None)

    assert raised.value.code == "state_env_answer_unrecorded"
    assert "holds resources now" in str(raised.value)
    assert state.read_bytes() == before
