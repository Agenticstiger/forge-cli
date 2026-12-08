# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where ``--review-out`` may point, and what is refused before a record is read.

The records are a gym's dues (``tests/profiler/_gym.py``). The review file is the owner's alone:
its name ends with ``.inside-review.json``, which is what everything that packs files refuses.
"""

from __future__ import annotations

import json
import unicodedata

import pytest

from fluid_build.cli import main
from fluid_build.profiler import sources
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import contract, rows, secret  # noqa: F401

pytestmark = pytest.mark.unit


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return _gym.workspace(tmp_path / "work", monkeypatch, contract(), rows())


@pytest.fixture
def reads(monkeypatch):
    """The sources read from: each call of ``read_columns`` is recorded."""
    found = []
    real = sources.read_columns

    def counting(*args, **kwargs):
        found.append(args[0])
        return real(*args, **kwargs)

    monkeypatch.setattr(sources, "read_columns", counting)
    return found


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
