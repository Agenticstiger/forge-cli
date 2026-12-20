# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The text output of ``fluid stats`` and ``fluid agents`` masks registered values.

The table and the plain-text fallback of both commands, the ``--since`` error of ``stats``
and the prune warning of ``agents`` carry no registered value, ``key=value`` secret or URL
password, and a run with nothing to mask prints as it did.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict

import pytest

pytestmark = pytest.mark.unit

HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
PASSWORD = "Hunter2value9"  # pragma: allowlist secret
TEXT = (
    f"call failed with {HELD} password={PASSWORD} "  # pragma: allowlist secret
    f"at postgres://svc:{PASSWORD}@db.example.net/app"  # pragma: allowlist secret
)
LOG = logging.getLogger("test.stats_agents_text_masking")
RUN_ID = "20260101-000000-abcdef"


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


@pytest.fixture(autouse=True)
def wide_terminal(monkeypatch):
    monkeypatch.setenv("COLUMNS", "240")


@pytest.fixture(params=["table", "plain"])
def style(request, monkeypatch):
    """Both renderers: the rich table, and the fallback used when rich is unavailable."""
    if request.param == "plain":
        import rich.console

        def unavailable(*args: Any, **kwargs: Any):
            raise RuntimeError("rich is unavailable")

        monkeypatch.setattr(rich.console, "Console", unavailable)
    return request.param


def _assert_masked(text: str) -> None:
    assert HELD not in text, text
    assert PASSWORD not in text, text
    assert "call failed with" in text, text


def _agents_root(tmp_path: Path, cost: Dict[str, Any]) -> Path:
    run = tmp_path / ".fluid" / "agents" / RUN_ID
    run.mkdir(parents=True)
    (run / "cost.json").write_text(json.dumps(cost), encoding="utf-8")
    return tmp_path


# -- fluid stats ---------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["provider", "model"])
def test_stats_text_masks_the_group_key(held, style, by, tmp_path, capsys):
    from fluid_build.cli import stats

    _agents_root(tmp_path, {"provider": TEXT, "model": TEXT, "total_tokens": 5})
    args = argparse.Namespace(root=str(tmp_path), since=None, by=by, emit_json=False)

    assert stats.run(args, LOG) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "1 run" in out


def test_stats_text_with_nothing_to_mask_is_unchanged(style, tmp_path, capsys):
    from fluid_build.cli import stats

    _agents_root(tmp_path, {"provider": "acme", "model": "m1", "total_tokens": 5})
    args = argparse.Namespace(root=str(tmp_path), since=None, by="provider", emit_json=False)

    stats.run(args, LOG)

    out = capsys.readouterr().out
    assert "acme" in out
    assert "5 tokens" in out


def test_stats_since_error_masks_the_value(held, capsys):
    from fluid_build.cli import stats

    args = argparse.Namespace(root=None, since=f"{TEXT}d", by=None, emit_json=False)

    assert stats.run(args, LOG) == 2

    err = capsys.readouterr().err
    assert HELD not in err and PASSWORD not in err, err
    assert "--since must look like" in err


# -- fluid agents list / show / prune ------------------------------------------------------


def test_agents_list_text_masks_the_run_fields(held, style, tmp_path, capsys):
    from fluid_build.cli import agents_cmd

    runs = [
        {
            "run_id": RUN_ID,
            "age_seconds": 60,
            "status": "failed",
            "stages_completed": 1,
            "stages_total": 3,
            "total_usd": 0.5,
            "last_stage": TEXT,
        }
    ]

    agents_cmd._render_list_table(runs, root=tmp_path, no_trunc=True)

    out = capsys.readouterr().out
    _assert_masked(out)
    assert RUN_ID in out


def test_agents_show_text_masks_the_detail(held, style, tmp_path, capsys):
    from fluid_build.cli import agents_cmd

    detail = {
        "run_id": RUN_ID,
        "status": "failed",
        "stages": [{"name": TEXT, "status": "failed", "duration_seconds": 1.5}],
        "cost": {"total_usd": 0.5, "total_tokens": 5, "wall_clock_seconds": 2.0},
        "judge": {"model": TEXT, "total": 3, "axes": {"clarity": 3}},
    }

    agents_cmd._render_show(detail, run_dir=tmp_path / RUN_ID)

    out = capsys.readouterr().out
    _assert_masked(out)
    assert RUN_ID in out


def test_agents_text_with_nothing_to_mask_is_unchanged(style, tmp_path, capsys):
    from fluid_build.cli import agents_cmd

    detail = {
        "run_id": RUN_ID,
        "status": "completed",
        "stages": [{"name": "plan", "status": "completed", "duration_seconds": 1.5}],
        "cost": {"total_usd": 0.5},
    }

    agents_cmd._render_show(detail, run_dir=tmp_path / RUN_ID)

    out = capsys.readouterr().out
    assert RUN_ID in out
    assert "plan" in out
    assert "$0.5000" in out


def test_agents_prune_warning_masks_the_error(held, tmp_path, monkeypatch, capsys):
    from fluid_build.cli import agents_cmd

    root = _agents_root(tmp_path, {"provider": "acme"})

    def refuse(*args: Any, **kwargs: Any):
        raise OSError(TEXT)

    monkeypatch.setattr(agents_cmd, "_archive_one", refuse)
    args = argparse.Namespace(
        root=str(root), older_than="1d", dry_run=False, yes=True, delete=False, run_id=None
    )

    assert agents_cmd._run_prune(args, LOG) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "failed to prune" in out
