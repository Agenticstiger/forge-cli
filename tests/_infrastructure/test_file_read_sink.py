# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The file-read sink must see a read made below the interpreter, or it proves nothing.

``watch_opens`` hooks the interpreter's ``open`` audit event. The Snowflake connector from
5.x reads ``private_key_file`` in native code, so the hook sees nothing: a test that says
"the file was never opened" passes whatever the code did, and a test that says "the SDK
reads the file" can never pass. ``PipeWatch`` puts a named pipe where the file is and
counts every open of it. These tests show that it sees what the hook cannot, and that a
check built on it can fail.
"""

from __future__ import annotations

import os
import subprocess
import threading

import pytest

from tests._infrastructure.file_read_sink import PipeWatch, watch_opens

pytestmark = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")

_KEY = b"original key text\n"


@pytest.fixture()
def key(tmp_path):
    path = tmp_path / "home" / ".snowflake" / "rsa_key.p8"
    path.parent.mkdir(parents=True)
    path.write_bytes(_KEY)
    path.chmod(0o640)
    return path


def _cat(path) -> bytes:
    """A reader written in no Python at all."""
    return subprocess.run(["cat", str(path)], capture_output=True, check=True, timeout=30).stdout


def test_a_read_by_another_program_is_seen_though_the_audit_hook_is_blind_to_it(key):
    with watch_opens(key) as hooked:  # the hook alone
        _cat(key)
    assert hooked == []

    with watch_opens(key, native=[key]) as opened:
        served = _cat(key)
    assert opened == [os.path.realpath(key)]
    assert served == b"not-a-key\n"  # the reader gets an unusable file, never the real one


def test_a_read_by_python_in_this_process_is_seen(key):
    with watch_opens(native=[key]) as opened:
        with open(key, "rb") as handle:
            assert handle.read() == b"not-a-key\n"
    # the hook lists each Python open, and the pipe adds the file once more
    assert opened.count(os.path.realpath(key)) >= 2 and set(opened) == {os.path.realpath(key)}


def test_a_never_opened_file_is_reported_as_never_opened(key):
    with watch_opens(key, native=[key]) as opened:
        pass
    assert opened == []


def test_a_check_that_nothing_was_opened_fails_when_something_was(key):
    """The negative control: the assertion the tests rely on can fail."""
    with pytest.raises(AssertionError):
        with watch_opens(native=[key]) as opened:
            _cat(key)
        assert opened == []


def test_a_second_open_is_served_not_left_waiting(key):
    with PipeWatch(key) as pipe:
        assert _cat(key) == b"not-a-key\n"
        assert _cat(key) == b"not-a-key\n"
        pipe.settle()
        assert pipe.opened and pipe.take() is True and pipe.take() is False


def test_wait_for_open_is_a_positive_control(key):
    with PipeWatch(key) as pipe:
        assert pipe.wait_for_open(0.2) is False
        _cat(key)
        assert pipe.wait_for_open(5) is True


def test_the_file_comes_back_as_it_was_and_no_thread_is_left(key):
    before = _pipe_threads()
    with PipeWatch(key):
        assert len(_pipe_threads()) == len(before) + 1
        assert not key.is_file()  # a pipe stands in while the block runs
    assert key.read_bytes() == _KEY and (key.stat().st_mode & 0o777) == 0o640
    assert not key.with_name(key.name + ".watched").exists()
    assert _pipe_threads() == before


def test_the_file_comes_back_when_the_block_raises(key):
    with pytest.raises(RuntimeError):
        with PipeWatch(key):
            raise RuntimeError("boom")
    assert key.read_bytes() == _KEY


def _pipe_threads() -> list:
    return [th for th in threading.enumerate() if th.name == "PipeWatch" and th.is_alive()]


def test_leaving_at_once_never_leaves_the_serving_thread_blocked(tmp_path):
    """The thread can be between its stop check and its open when the block ends: one wake
    would come too early, so the exit keeps waking it until it has ended."""
    key = tmp_path / "key.p8"
    key.write_text("k", encoding="utf-8")
    before = _pipe_threads()
    for _ in range(300):
        with PipeWatch(key):
            pass
    assert _pipe_threads() == before
    assert key.read_text(encoding="utf-8") == "k"


def test_a_second_watch_of_the_same_path_is_refused_and_the_file_survives(tmp_path):
    key = tmp_path / "key.p8"
    key.write_text("original", encoding="utf-8")
    with pytest.raises(FileExistsError):
        with PipeWatch(key):
            with PipeWatch(key):
                pass
    assert key.read_text(encoding="utf-8") == "original"
    assert not (tmp_path / "key.p8.watched").exists()


def test_a_file_set_aside_by_a_stopped_run_is_not_overwritten(tmp_path):
    key = tmp_path / "key.p8"
    aside = tmp_path / "key.p8.watched"
    key.write_text("new", encoding="utf-8")
    aside.write_text("kept", encoding="utf-8")
    with pytest.raises(FileExistsError):
        PipeWatch(key).__enter__()
    assert aside.read_text(encoding="utf-8") == "kept"
    assert key.read_text(encoding="utf-8") == "new"


def test_the_file_comes_back_when_the_pipe_cannot_be_made(tmp_path, monkeypatch):
    key = tmp_path / "key.p8"
    key.write_text("original", encoding="utf-8")

    def refuse(*_args, **_kwargs):
        raise OSError("no pipes today")

    monkeypatch.setattr(os, "mkfifo", refuse)
    with pytest.raises(OSError, match="no pipes today"):
        with PipeWatch(key):
            pass
    assert key.read_text(encoding="utf-8") == "original"
    assert not (tmp_path / "key.p8.watched").exists()


def test_the_file_comes_back_when_the_code_under_test_removes_the_path(tmp_path):
    key = tmp_path / "key.p8"
    key.write_text("original", encoding="utf-8")
    with PipeWatch(key):
        key.unlink()
    assert key.read_text(encoding="utf-8") == "original"
    assert not (tmp_path / "key.p8.watched").exists()
