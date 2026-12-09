# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The apply lock of a session build: exactly one of two racing applies holds it."""

from __future__ import annotations

import json
import multiprocessing
import os
import time
from pathlib import Path

import pytest

from fluid_build.streaming._apply_lock import LockBusy, exclusive


def _race(path: str, start_at: float, hold: float, queue) -> None:
    while time.time() < start_at:
        pass
    try:
        with exclusive(Path(path), 60):
            queue.put(("won", os.getpid()))
            time.sleep(hold)
    except LockBusy as busy:
        queue.put(("busy", busy.holder))


def test_two_processes_started_in_the_same_instant_cannot_both_hold_the_lock(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    path = tmp_path / "apply.lock"
    for _ in range(5):  # one race can be won by luck of timing; five in a row cannot
        queue = ctx.Queue()
        start_at = time.time() + 1.5
        procs = [
            ctx.Process(target=_race, args=(str(path), start_at, 1.0, queue)) for _ in range(2)
        ]
        for proc in procs:
            proc.start()
        outcomes = sorted(queue.get(timeout=30)[0] for _ in procs)
        for proc in procs:
            proc.join(timeout=30)
        assert outcomes == ["busy", "won"]
        assert not path.exists()  # the winner removed its own lock on the way out


def test_the_refusal_names_the_holder(tmp_path):
    path = tmp_path / "apply.lock"
    with exclusive(path, 60):
        with pytest.raises(LockBusy) as busy:
            with exclusive(path, 60):
                raise AssertionError("the second caller must not get the lock")
    assert busy.value.holder == f"pid-{os.getpid()}"


def test_a_lock_is_released_when_the_block_raises(tmp_path):
    path = tmp_path / "apply.lock"
    with pytest.raises(RuntimeError):
        with exclusive(path, 60):
            raise RuntimeError("boom")
    with exclusive(path, 60):
        pass


def test_a_lock_whose_lease_ran_out_is_taken_over(tmp_path):
    path = tmp_path / "apply.lock"
    path.write_text(json.dumps({"holder": "pid-1", "token": "x", "lease_until": time.time() - 5}))
    with exclusive(path, 60):
        assert json.loads(path.read_text())["holder"] == f"pid-{os.getpid()}"
    assert not list(tmp_path.glob("apply.lock*"))


def test_a_live_lock_is_not_taken_over_even_when_a_taker_saw_the_old_file(tmp_path, monkeypatch):
    """A taker that judged the file dead, then found a live lock in its place, puts it back."""
    from fluid_build.streaming import _apply_lock

    path = tmp_path / "apply.lock"
    live = json.dumps({"holder": "pid-7", "token": "y", "lease_until": time.time() + 600})
    path.write_text(live)
    calls = iter([True, False])  # first look says dead (it saw the old file), then live
    monkeypatch.setattr(_apply_lock, "_expired", lambda *_: next(calls, False))
    with pytest.raises(LockBusy) as busy:
        with exclusive(path, 60):
            raise AssertionError("must not run")
    assert busy.value.holder == "pid-7"
    assert json.loads(path.read_text())["token"] == "y"  # the live lock is still there
    assert not list(tmp_path.glob("apply.lock.stale-*"))


def test_an_unreadable_lock_is_held_until_it_is_old(tmp_path):
    path = tmp_path / "apply.lock"
    path.write_text("")  # created, not yet written by its holder
    with pytest.raises(LockBusy):
        with exclusive(path, 60):
            raise AssertionError("must not run")
    old = time.time() - 3600
    os.utime(path, (old, old))
    with exclusive(path, 60):
        pass


def test_a_lock_that_is_a_link_is_refused_not_followed(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    path = tmp_path / "apply.lock"
    path.symlink_to(target)
    with pytest.raises(LockBusy):
        with exclusive(path, 60):
            raise AssertionError("must not run")
    assert target.read_text() == "keep"
