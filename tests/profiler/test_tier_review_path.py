# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where ``--review-out`` may point, and what is refused before a record is read.

The records are a gym's dues (``tests/profiler/_gym.py``). The review file is the owner's alone:
its name ends with ``.inside-review.json``, which is what everything that packs files refuses.
"""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pytest

from fluid_build.cli import main
from fluid_build.profiler import sources
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import contract, rows, secret  # noqa: F401

pytestmark = pytest.mark.unit


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return _gym.workspace(tmp_path / "work", monkeypatch, contract(), rows())


_run = _gym.run_profile


def _said(capsys):
    return " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    "review",
    ["../r.inside-review.json", "sub/../r2.inside-review.json", "/etc/r.inside-review.json"],
)
def test_a_review_path_the_path_validator_refuses_is_refused_before_reading(
    workspace, reads, capsys, review
):
    assert _run("--tier", "distorted", "--out", "p.json", "--review-out", review) == 1
    assert "profile_review_unusable" in _said(capsys)
    assert reads == []
    assert not (workspace / "p.json").exists()


def test_a_review_path_that_is_the_profile_under_another_unicode_form_is_refused_before_reading(
    workspace, reads, capsys
):
    precomposed = unicodedata.normalize("NFC", "café.inside-review.json")
    decomposed = unicodedata.normalize("NFD", precomposed)
    assert precomposed != decomposed
    assert _run("--tier", "distorted", "--out", precomposed, "--review-out", decomposed) == 1
    assert "profile_review_is_the_profile" in _said(capsys)
    assert reads == []
    assert not list(workspace.glob("caf*"))


@pytest.mark.parametrize("review", ["seeds/review.txt", "r.json", "review.inside-review.json.txt"])
def test_a_review_file_not_named_as_an_inside_only_file_is_refused_before_reading(
    workspace, reads, capsys, review
):
    assert _run("--tier", "distorted", "--out", "p.json", "--review-out", review) == 1
    said = _said(capsys)
    assert "profile_review_name" in said
    assert ".inside-review.json" in said
    assert reads == []
    assert not (workspace / "p.json").exists()
    assert not (workspace / "seeds").exists()


def test_a_review_file_named_as_an_inside_only_file_is_written(workspace):
    assert (
        _run("--tier", "distorted", "--out", "p.json", "--review-out", "mine.inside-review.json")
        == 0
    )
    body = json.loads((workspace / "mine.inside-review.json").read_text())
    assert body["insideOnly"] is True


def test_a_review_out_beside_the_private_releases_flags_is_refused_before_reading(
    workspace, reads, capsys
):
    request = {
        "_schemaURL": "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json",
        "tables": {"dues": {"rowCount": True, "columns": {"club": {"domain": "category"}}}},
    }
    (workspace / "r.yml").write_text(json.dumps(request), encoding="utf-8")
    rc = main(
        [
            "profile",
            "contract.fluid.yaml",
            "--request",
            "r.yml",
            "--source",
            "dues.ndjson",
            "--privacy-unit",
            "member",
            "--review-out",
            "x.inside-review.json",
        ]
    )
    assert rc == 1
    assert "profile_review_with_release" in _said(capsys)
    assert reads == []
    assert not (workspace / "x.inside-review.json").exists()


def test_a_review_target_that_is_a_folder_is_refused_before_reading(workspace, reads, capsys):
    (workspace / "r.inside-review.json").mkdir()
    code = _run("--tier", "coarse", "--out", "p.json", "--review-out", "r.inside-review.json")
    assert code == 1
    said = _said(capsys)
    assert "profile_review_unusable" in said and "no record was read" in said
    assert reads == [] and not (workspace / "p.json").exists()


def test_a_default_review_target_that_is_a_folder_is_refused_before_reading(
    workspace, reads, capsys
):
    (workspace / "p.inside-review.json").mkdir()
    code = _run("--tier", "coarse", "--out", "p.json")
    assert code == 1
    said = _said(capsys)
    assert "profile_review_unusable" in said and "no record was read" in said
    assert reads == [] and not (workspace / "p.json").exists()


def test_a_review_folder_that_cannot_be_written_is_refused_before_reading(workspace, reads, capsys):
    import os
    import stat

    if os.geteuid() == 0:
        pytest.skip("a superuser writes anywhere")
    shut = workspace / "shut"
    shut.mkdir()
    shut.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        args = ("--tier", "coarse", "--out", "p.json", "--review-out", "shut/r.inside-review.json")
        code = _run(*args)
        assert code == 1
    finally:
        shut.chmod(stat.S_IRWXU)
    said = _said(capsys)
    assert "profile_review_unusable" in said and "no record was read" in said
    assert reads == [] and not (workspace / "p.json").exists()


@pytest.mark.parametrize(
    "breakage", ["directory_at_the_path", "file_in_the_path", "read_only_parent"]
)
def test_a_review_that_cannot_be_written_leaves_no_profile_behind(workspace, capsys, breakage):
    import os
    import stat

    target = workspace / "r" / "x.inside-review.json"
    if breakage == "directory_at_the_path":
        target.mkdir(parents=True)
    elif breakage == "file_in_the_path":
        (workspace / "r").write_text("a file", encoding="utf-8")
    else:
        (workspace / "r").mkdir()
        os.chmod(workspace / "r", stat.S_IRUSR | stat.S_IXUSR)
    try:
        assert _run("--tier", "distorted", "--out", "p.json", "--review-out", str(target)) == 1
    finally:
        if breakage == "read_only_parent":
            os.chmod(workspace / "r", stat.S_IRWXU)
    said = _said(capsys)
    assert "profile_write_failed" in said or "profile_review_unusable" in said
    assert "written" in said and "nothing" in said
    assert not (workspace / "p.json").exists()


def test_a_profile_that_cannot_be_written_leaves_no_review_behind(workspace, capsys):
    (workspace / "p.json").mkdir()
    review = workspace / "p.inside-review.json"
    assert _run("--tier", "distorted", "--out", "p.json") == 1
    assert not review.exists()
    assert "nothing" in _said(capsys)


# -- the review and the profile are one unit: a failure leaves a previous pair as it was -------


def _pair(workspace):
    profile, review = workspace / "p.json", workspace / "p.inside-review.json"
    profile.write_bytes(b"old profile")
    review.write_bytes(b"old review")
    return profile, review


def test_a_rerun_whose_profile_write_fails_keeps_the_previous_pair(workspace, monkeypatch):
    from fluid_build.cli import profile_cmd
    from fluid_build.profiler.runner import ProfileError

    profile, review = _pair(workspace)
    real = profile_cmd._write

    def failing(path, data):
        if Path(path).name.startswith(".p.json."):
            raise ProfileError("profile_write_failed", "no", {"written": "nothing"})
        real(path, data)

    monkeypatch.setattr(profile_cmd, "_write", failing)
    assert _run("--tier", "distorted", "--out", "p.json") == 1
    assert profile.read_bytes() == b"old profile"
    assert review.read_bytes() == b"old review"
    assert not list(workspace.glob("*.pending"))


def test_an_interrupt_between_the_two_writes_leaves_no_review_without_a_profile(
    workspace, monkeypatch
):
    from fluid_build.cli import profile_cmd

    review = workspace / "p.inside-review.json"
    real = profile_cmd._write

    def interrupted(path, data):
        if Path(path).name.startswith(".p.json."):
            raise KeyboardInterrupt
        real(path, data)

    monkeypatch.setattr(profile_cmd, "_write", interrupted)
    assert _run("--tier", "distorted", "--out", "p.json") != 0  # the CLI ends on the interrupt
    assert not review.exists()
    assert not (workspace / "p.json").exists()
    assert not list(workspace.glob("*.pending"))


def test_an_interrupt_on_a_rerun_keeps_the_previous_pair(workspace, monkeypatch):
    from fluid_build.cli import profile_cmd

    profile, review = _pair(workspace)
    real = profile_cmd._write

    def interrupted(path, data):
        if Path(path).name.startswith(".p.json."):
            raise KeyboardInterrupt
        real(path, data)

    monkeypatch.setattr(profile_cmd, "_write", interrupted)
    assert _run("--tier", "distorted", "--out", "p.json") != 0  # the CLI ends on the interrupt
    assert profile.read_bytes() == b"old profile"
    assert review.read_bytes() == b"old review"
    assert not list(workspace.glob("*.pending"))


def test_a_rerun_that_succeeds_replaces_both_files(workspace):
    profile, review = _pair(workspace)
    assert _run("--tier", "distorted", "--out", "p.json") == 0
    assert profile.read_bytes() != b"old profile"
    assert json.loads(review.read_bytes())["insideOnly"] is True
    assert review.stat().st_mode & 0o777 == 0o600
    assert not list(workspace.glob("*.pending"))


# -- the two renames: a failure before the first leaves the pair, between them is said exactly --


def _renames_failing(monkeypatch, target_name, how):
    """Make the rename onto *target_name* fail (``how`` is an error, or ``"interrupt"`` for a
    KeyboardInterrupt raised on the second rename, the review file's); every other rename is the
    real one. The interrupt is raised, not sent as a signal, so it cannot be lost or reordered."""
    import os

    real = os.replace

    def replace(src, dst, *args, **kwargs):
        name = Path(dst).name
        if how == "interrupt":
            if name == "p.inside-review.json":
                raise KeyboardInterrupt
            real(src, dst, *args, **kwargs)
            return
        if name == target_name:
            raise how
        real(src, dst, *args, **kwargs)

    from fluid_build.cli import profile_cmd

    monkeypatch.setattr(profile_cmd.os, "replace", replace)


def _no_space_for(monkeypatch, prefix):
    """Make the write of a temporary file whose name starts with *prefix* fail: no space left."""
    import fluid_build.util.atomic_write as atomic

    real = atomic.atomic_write_bytes

    def failing(path, data, **kwargs):
        if Path(path).name.startswith(prefix):
            raise OSError(28, "No space left on device")
        real(path, data, **kwargs)

    monkeypatch.setattr(atomic, "atomic_write_bytes", failing)


def test_a_profile_write_that_fails_says_nothing_was_written_and_keeps_the_pair(
    workspace, monkeypatch, capsys
):
    profile, review = _pair(workspace)
    _no_space_for(monkeypatch, ".p.json.")
    assert _run("--tier", "distorted", "--out", "p.json") == 1
    assert "profile_write_failed" in _said(capsys)
    assert profile.read_bytes() == b"old profile"
    assert review.read_bytes() == b"old review"
    assert sorted(each.name for each in workspace.iterdir() if each.name.startswith(".")) == []


def test_a_first_rename_that_fails_says_nothing_was_written_and_keeps_the_pair(
    workspace, monkeypatch, capsys
):
    profile, review = _pair(workspace)
    _renames_failing(monkeypatch, "p.json", PermissionError(13, "Permission denied"))
    assert _run("--tier", "distorted", "--out", "p.json") == 1
    said = _said(capsys)
    assert "profile_write_failed" in said
    assert "written" in said and "nothing" in said
    assert profile.read_bytes() == b"old profile"
    assert review.read_bytes() == b"old review"
    assert not list(workspace.glob(".*.pending"))


def test_a_second_rename_that_fails_says_which_file_was_written_and_which_was_not(
    workspace, monkeypatch, capsys
):
    profile, review = _pair(workspace)
    _renames_failing(monkeypatch, "p.inside-review.json", PermissionError(13, "Permission denied"))
    assert _run("--tier", "distorted", "--out", "p.json") == 1
    said = _said(capsys)
    assert "profile_write_incomplete" in said
    assert "p.json only" in said
    assert "p.inside-review.json was not" in said
    assert "nothing" not in said
    assert profile.read_bytes() != b"old profile"
    assert review.read_bytes() == b"old review"
    assert not list(workspace.glob(".*.pending"))


def test_an_interrupt_between_the_two_renames_says_which_file_was_written_and_which_was_not(
    workspace, monkeypatch, capsys
):
    profile, review = _pair(workspace)
    _renames_failing(monkeypatch, "", "interrupt")
    assert _run("--tier", "distorted", "--out", "p.json") == 1
    said = _said(capsys)
    assert "profile_write_incomplete" in said
    assert "interrupted" in said
    assert "p.json only" in said
    assert "p.inside-review.json was not" in said
    assert "nothing" not in said
    assert profile.read_bytes() != b"old profile"
    assert review.read_bytes() == b"old review"
    assert not list(workspace.glob(".*.pending"))


def test_a_review_that_cannot_be_written_says_nothing_was_written(workspace, monkeypatch, capsys):
    _no_space_for(monkeypatch, ".p.inside-review.json.")
    code = _run("--tier", "distorted", "--out", "p.json")
    assert code == 1
    said = _said(capsys)
    assert "profile_write_failed" in said
    assert "written: nothing" in said
    assert "the profile was written" not in said
    assert not (workspace / "p.json").exists()
    assert not (workspace / "p.inside-review.json").exists()
    assert not list(workspace.glob(".*.pending"))
