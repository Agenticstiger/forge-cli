# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Record every attempt to open a given set of files, in this process or a child.

Tests that must prove a credential file on the host was never read watch it
here and assert that nothing opened it. The record comes from the interpreter's
``open`` audit event (PEP 578), which ``open()``, ``io.open``, ``os.open`` and
``pathlib`` all raise before touching the file, so it sees an SDK's read however
the SDK spells the path: absolute, relative, through ``~`` or a symlink.

* In this process, :func:`watch_opens` records into a list.
* In a child process (a real ``fluid mcp serve`` over stdio),
  :func:`child_env` returns the environment that makes the child record into a
  log file, through a ``sitecustomize`` module; :func:`read_child_log` reads it.

The audit event is raised by the interpreter, so it misses a read made below it. The
Snowflake connector from 5.x reads ``private_key_file`` in native code: the hook sees
nothing, a "never opened" check passes whatever the code did, and a positive control can
never pass. For such a file :class:`PipeWatch` puts a named pipe in its place for the
length of the block and records every open of it, by any code in any process.
"""

from __future__ import annotations

import os
import stat
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

_WATCH_ENV = "FLUID_TEST_WATCH_FILES"
_LOG_ENV = "FLUID_TEST_OPEN_LOG"

_lock = threading.Lock()
_watches: List[Tuple[Set[str], List[str]]] = []
_installed = False
#: Set in the thread of a :class:`PipeWatch`, whose own opens of the pipe are not reads.
_quiet = threading.local()


def _resolved(paths: Iterable[Path]) -> Set[str]:
    return {os.path.realpath(path) for path in paths}


def _audit(event: str, args: Tuple[Any, ...]) -> None:
    if event != "open" or not _watches or getattr(_quiet, "on", False):
        return
    target = args[0] if args else None
    if not isinstance(target, (str, bytes, os.PathLike)):
        return  # an already-open descriptor
    opened = os.path.realpath(os.fsdecode(target))
    with _lock:
        for files, seen in _watches:
            if opened in files:
                seen.append(opened)


@contextmanager
def watch_opens(*files: Path, native: Iterable[Path] = ()) -> Iterator[List[str]]:
    """Yield a list that collects every open of ``files`` while the block runs.

    Audit hooks cannot be removed, so one hook is installed for the process and
    each block registers its own watch with it. Each file in ``native`` is also
    watched by a :class:`PipeWatch`, so a read made by native code, which the hook
    cannot see, is recorded too: the hook lists every Python open, and the pipe adds
    the file once more when anything opened it.
    """
    global _installed
    seen: List[str] = []
    native = tuple(native)
    watch = (_resolved((*files, *native)), seen)
    with ExitStack() as stack:
        pipes = [stack.enter_context(PipeWatch(path)) for path in native]
        with _lock:
            if not _installed:
                sys.addaudithook(_audit)
                _installed = True
            _watches.append(watch)
        stack.callback(_forget, watch)
        try:
            yield seen
        finally:
            for pipe in pipes:
                pipe.settle()
                if pipe.take():
                    seen.append(os.path.realpath(pipe.path))


def _forget(watch: Tuple[Set[str], List[str]]) -> None:
    with _lock:
        _watches.remove(watch)


class PipeWatch:
    """Put a named pipe where a file is, and learn whether any code opened it.

    A thread blocks in ``open(path, O_WRONLY)``, which returns only when some process opens
    the path for reading: whatever language made the read, in this process or in a child.
    The open is noted and answered with ``content`` (the reader gets an unusable file and
    then end of file, never a hang), and the thread waits for the next reader, so a reader
    that opens again is served again. On exit the pipe is removed and the file is put back
    as it was. It says whether the path was opened, not how many times: a reader that is
    slow to close can be served twice.
    """

    #: Seconds before the thread waits for a next reader: the reader just served is still
    #: reading its end of file, and a writer that came straight back would serve it again.
    _REARM = 0.05

    def __init__(self, path: Path, content: bytes = b"not-a-key\n") -> None:
        if not hasattr(os, "mkfifo"):
            raise OSError("this platform has no named pipes")
        self.path = Path(path)
        self.content = content
        self._aside = self.path.with_name(self.path.name + ".watched")
        self._opened = False
        self._fresh = False
        self._stopping = False
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "PipeWatch":
        # A file set aside already belongs to a watch of this path that is still in place, or to
        # a run that was killed before it put the file back: setting it aside again would
        # overwrite the original.
        if os.path.lexists(self._aside):
            raise FileExistsError(
                f"{self._aside} exists: this path is watched already, or an earlier run was "
                "stopped before it put the file back"
            )
        os.replace(self.path, self._aside)
        try:
            os.mkfifo(self.path, 0o600)
            thread = threading.Thread(target=self._serve, name="PipeWatch", daemon=True)
            thread.start()
        except BaseException:
            self._put_back()
            raise
        self._thread = thread
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stopping = True
        thread, self._thread = self._thread, None
        try:
            if thread is not None:
                self._free(thread)
        finally:
            self._put_back()

    def _free(self, thread: threading.Thread) -> None:
        """Wake the thread out of its blocking open, and keep waking it until it has ended.

        One wake is not enough: a thread that has just passed its ``_stopping`` check and has
        not yet entered the open would block in it after the only wake had come and gone.
        """
        deadline = time.monotonic() + 5
        while thread.is_alive() and time.monotonic() < deadline:
            try:
                # A nonblocking read open succeeds with no writer; it frees a waiting thread.
                os.close(os.open(self.path, os.O_RDONLY | os.O_NONBLOCK))
            except OSError:
                # The code under test removed the path: the thread stays in its open until the
                # process ends (it is a daemon), and the file below is still put back.
                return
            thread.join(0.05)

    def _put_back(self) -> None:
        """Remove the pipe and put the file back, whatever the code under test did to the path."""
        try:
            if stat.S_ISFIFO(os.lstat(self.path).st_mode):
                os.unlink(self.path)
        except FileNotFoundError:
            pass
        if os.path.lexists(self._aside):
            os.replace(self._aside, self.path)

    def _serve(self) -> None:
        _quiet.on = True
        while not self._stopping:
            try:
                fd = os.open(self.path, os.O_WRONLY)  # blocks until a reader opens the path
            except OSError:
                return
            try:
                if self._stopping:
                    return
                with _lock:
                    self._opened = self._fresh = True
                try:
                    os.write(fd, self.content)
                except BrokenPipeError:
                    pass
            finally:
                os.close(fd)
            time.sleep(self._REARM)

    @property
    def opened(self) -> bool:
        """Whether any code has opened the path since the pipe was put in place."""
        with _lock:
            return self._opened

    def settle(self, seconds: float = 0.2) -> None:
        """Give the thread time to note an open that happened just before this call."""
        time.sleep(seconds)

    def take(self) -> bool:
        """Whether the path was opened since the last call, and forget it."""
        with _lock:
            fresh, self._fresh = self._fresh, False
            return fresh

    def wait_for_open(self, timeout: float = 5.0) -> bool:
        """Whether an open is noted within ``timeout`` seconds (a positive control)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.opened:
                return True
            time.sleep(0.01)
        return self.opened


_SITECUSTOMIZE = f'''\
"""Test-only: log every open of the files named in ${_WATCH_ENV}."""
import os
import sys

_files = {{
    os.path.realpath(p) for p in os.environ.get("{_WATCH_ENV}", "").split(os.pathsep) if p
}}
_log = open(os.environ["{_LOG_ENV}"], "a", buffering=1, encoding="utf-8")


def _audit(event, args):
    if event != "open" or not args or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    opened = os.path.realpath(os.fsdecode(args[0]))
    if opened in _files:
        _log.write(opened + "\\n")


sys.addaudithook(_audit)
'''


def child_env(base: Dict[str, str], hook_dir: Path, log: Path, *files: Path) -> Dict[str, str]:
    """``base`` plus what makes a child Python process log opens of ``files`` to ``log``."""
    hook_dir.mkdir(parents=True, exist_ok=True)
    (hook_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
    log.write_text("", encoding="utf-8")
    env = dict(base)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(hook_dir), base.get("PYTHONPATH")]))
    env[_WATCH_ENV] = os.pathsep.join(str(path) for path in files)
    env[_LOG_ENV] = str(log)
    return env


def read_child_log(log: Path) -> List[str]:
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line]


__all__ = ["PipeWatch", "child_env", "read_child_log", "watch_opens"]
