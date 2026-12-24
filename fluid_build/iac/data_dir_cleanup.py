# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Removes the OpenTofu data directories of workspaces deleted from a temporary folder.

:mod:`fluid_build.iac.data_dir` keeps one directory for each workdir, named by a hash of its path,
with the installed providers and the record of the backend. A workdir in a temporary folder (a CI
job, a test) left its directory behind for good.

:func:`note_use` writes into each directory which workdir it belongs to and whether that lies in a
temporary folder, and dates the note at every use. :func:`remove_unused` runs after a good
``tofu init``, at most once a day, and removes a directory only when **all** of this holds:

* its note names a workdir whose hash is the directory's own name;
* the workdir lay in a temporary folder when the note was written (``TMPDIR`` differs from shell to
  shell, so it is not asked again). One elsewhere is somebody's project, which may lie on a disk
  that is not mounted at the moment: it is only counted;
* nothing used it for ``FLUID_TOFU_DATA_KEEP_DAYS`` days (7; ``0`` keeps everything);
* the workdir is not there any more: the nearest folder above it that exists can be read and does
  not hold the next one (:func:`_is_gone`). Whatever cannot be told counts as there;
* it does not hold the choice of an OpenTofu workspace (``tofu workspace select``): in a workdir made
  again at the same path, a run would go on in ``default``, against another state;
* it is a directory of this user, not a link. Links inside it are removed, never followed.

A directory without a note, from an older release, is only counted too (``fluid doctor``). What is lost
with a directory is a download, and that ``tofu init`` notices another backend in a workspace made
again at the same path. State is never in it: a local one lies in the workdir.

A run waits for it no longer than two and a half seconds. A removal that is not done by then goes on
beside the run, and what the end of the process cuts short is finished at a later cleaning.

After Cargo's own cache cleaning (blog.rust-lang.org/2023/12/11/cargo-cache-cleaning): by last use,
once a day, after a command that worked, and never a reason for that command to fail.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional

from fluid_build.iac import data_dir

KEEP_DAYS_ENV = "FLUID_TOFU_DATA_KEEP_DAYS"
KEEP_DAYS = 7
NOTE_NAME = "fluid-workspace.json"

_DAY_S = 24 * 60 * 60
#: How long a run waits for the cleaning, and ``fluid doctor`` for the sizes.
_LIMIT_S = 2.0
#: Dated at each cleaning, beside the directories.
_STAMP_NAME = ".cleaned"
_REMOVING = ".removing-"
#: Where OpenTofu keeps the workspace that was selected; there is no such file for ``default``.
_CHOICE_NAME = "environment"
_DIRECTORY = re.compile(r"[0-9a-f]{16}")


def keep_days() -> int:
    """The days an unused directory is kept; ``0``, or anything that is no number, for ever."""
    raw = os.environ.get(KEEP_DAYS_ENV, "").strip()
    if not raw:
        return KEEP_DAYS
    return int(raw) if raw.isascii() and raw.isdigit() else 0


def _temporary_folders() -> List[str]:
    """The real paths of ``/tmp`` and of this process's temporary folder.

    Not the working directory, which Python falls back to where no temporary folder can be used,
    and not a folder that holds the user's home (``TMPDIR=$HOME``): projects lie in those."""
    # Compared with a workspace's path only: no file is made in it.
    found = {os.path.realpath("/tmp")} if os.name == "posix" else set()  # nosec B108
    shells = os.path.realpath(tempfile.gettempdir())
    if shells != os.path.realpath(os.getcwd()):
        found.add(shells)
    home = Path(os.path.realpath(os.path.expanduser("~")))
    return sorted(real for real in found if Path(real) not in (home, *home.parents))


def _is_temporary(real: Path) -> bool:
    return any(Path(folder) in real.parents for folder in _temporary_folders())


def note_use(directory: Path, workdir: data_dir.PathLike) -> None:
    """Write into ``directory`` that it is ``workdir``'s and is used now. Never fails a run: a
    directory with no note is kept."""
    with contextlib.suppress(OSError):
        real = Path(os.path.realpath(os.fspath(workdir)))
        note = {"workdir": str(real), "temporary": _is_temporary(real)}
        path = directory / NOTE_NAME
        if _read_note(directory) == note:
            os.utime(path)
            return
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".note-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(note, handle)
            os.replace(temporary, path)
        except OSError:
            os.unlink(temporary)
            raise


def _read_note(directory: Path) -> Optional[Dict[str, Any]]:
    """The note of ``directory``, when it is one this module wrote for it."""
    text = data_dir.read_record_text(directory / NOTE_NAME)
    try:
        note = json.loads(text) if text else None
        if not isinstance(note, dict) or not isinstance(note.get("workdir"), str):
            return None
        return note if data_dir.name_for(note["workdir"]) == directory.name else None
    except (ValueError, RecursionError):  # not JSON, or no path
        return None


def _is_gone(note: Mapping[str, Any]) -> bool:
    """Whether the workdir of ``note`` was removed. Whatever cannot be told is ``False``."""
    missing = Path(note["workdir"])
    try:
        for holder in missing.parents:
            try:
                with os.scandir(holder):  # raises for a folder it may not read
                    pass
            except FileNotFoundError:
                missing = holder
                continue
            try:
                os.lstat(missing)
            except FileNotFoundError:
                return True
            return False
    except (OSError, ValueError):
        pass
    return False


def _own_directory(path: Path) -> bool:
    info = os.lstat(path)
    return stat.S_ISDIR(info.st_mode) and (os.name != "posix" or info.st_uid == os.getuid())


def _directories(base: Path) -> Iterator[Path]:
    """The data directories in ``base`` that are this user's own."""
    with os.scandir(base) as entries:
        names = sorted(entry.name for entry in entries if _DIRECTORY.fullmatch(entry.name))
    for name in names:
        with contextlib.suppress(OSError):
            if _own_directory(base / name):
                yield base / name


def _within_limit(work: Any) -> None:
    """Run ``work(deadline)`` and wait for it, no longer than the limit. In a thread, because a
    network share that no longer answers holds whoever asks for a path on it."""

    def run() -> None:
        with contextlib.suppress(OSError):
            work(time.monotonic() + _LIMIT_S)

    worker = threading.Thread(target=run, name="fluid-tofu-data", daemon=True)
    try:
        worker.start()
    except RuntimeError:  # no more threads here: another day
        return
    worker.join(_LIMIT_S + 0.5)


def _due(base: Path, now: float) -> bool:
    """Whether the last cleaning of ``base`` was a day ago; if so, this one is dated."""
    stamp = base / _STAMP_NAME
    with contextlib.suppress(FileNotFoundError):
        if 0 <= now - os.lstat(stamp).st_mtime < _DAY_S:
            return False
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    os.close(os.open(stamp, flags, 0o600))
    os.utime(stamp, (now, now))
    return True


def _remove(directory: Path) -> None:
    """Take ``directory`` out of use in one step, then remove it. ``rmtree`` unlinks a link and
    never enters it."""
    aside = directory.with_name(f"{_REMOVING}{directory.name}-{os.getpid()}")
    os.rename(directory, aside)
    shutil.rmtree(aside, ignore_errors=True)


def remove_unused(workdir: data_dir.PathLike, env: Mapping[str, str]) -> int:
    """Remove the directories nobody needs any more, beside the one of ``workdir``, and say how
    many. Nothing when the operator named the directory (``TF_DATA_DIR``)."""
    days = keep_days()
    if days == 0 or not data_dir.forge_chose(env):
        return 0
    in_use = data_dir.data_dir_for(workdir, env)
    base, now, removed = in_use.parent, time.time(), []

    def work(deadline: float) -> None:
        if not _own_directory(base) or not _due(base, now):
            return
        for left in base.glob(f"{_REMOVING}*"):  # by a run that was stopped
            with contextlib.suppress(OSError):  # another run was quicker
                if _own_directory(left) and now - os.lstat(left).st_mtime > _DAY_S:
                    shutil.rmtree(left, ignore_errors=True)
        for directory in _directories(base):
            if time.monotonic() > deadline:
                return
            if directory == in_use:
                continue
            with contextlib.suppress(OSError):
                note = _read_note(directory)
                if note is None or note.get("temporary") is not True:
                    continue
                if os.path.lexists(directory / _CHOICE_NAME):
                    continue
                if now - os.lstat(directory / NOTE_NAME).st_mtime < days * _DAY_S:
                    continue
                if _is_gone(note):
                    _remove(directory)
                    removed.append(directory)

    _within_limit(work)
    return len(removed)


class Usage(NamedTuple):
    """What the data directories take, for ``fluid doctor``."""

    base: Path
    directories: int
    bytes: int
    #: Those that will be removed: the workdir was deleted from a temporary folder.
    leaving: int
    #: Those that never are by themselves: the workdir was deleted elsewhere, or there is no note.
    gone: int
    unnoted: int
    #: False when the time was up before everything was counted.
    complete: bool


def usage(env: Mapping[str, str]) -> Optional[Usage]:
    """Count the data directories. ``None`` when there are none, or the operator keeps their own."""
    if not data_dir.forge_chose(env):
        return None
    base = data_dir.data_dir_for(os.getcwd(), env).parent
    found = {"directories": 0, "bytes": 0, "leaving": 0, "gone": 0, "unnoted": 0, "complete": 0}

    def work(deadline: float) -> None:
        every = list(_directories(base))
        found["directories"] = len(every)
        for directory in every:
            note = _read_note(directory)
            found["unnoted"] += note is None
            if note is not None and _is_gone(note):
                chosen = os.path.lexists(directory / _CHOICE_NAME)
                found["leaving" if note.get("temporary") is True and not chosen else "gone"] += 1
            for folder, _folders, names in os.walk(directory):
                for name in names:
                    with contextlib.suppress(OSError):
                        found["bytes"] += os.lstat(os.path.join(folder, name)).st_size
            if time.monotonic() > deadline:
                return
        found["complete"] = 1

    _within_limit(work)
    if not found["directories"]:
        return None
    return Usage(
        base=base,
        directories=found["directories"],
        bytes=found["bytes"],
        leaving=found["leaving"],
        gone=found["gone"],
        unnoted=found["unnoted"],
        complete=bool(found["complete"]),
    )
