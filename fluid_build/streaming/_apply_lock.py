# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One apply at a time per session build on this machine.

The lock is a file made with ``O_CREAT | O_EXCL``: the kernel lets exactly one of two
racing callers create it, which a read followed by a write cannot promise. This is the
idiom of git's ``index.lock`` and of ``filelock.SoftFileLock``. A lock whose lease has
run out is taken over, because a killed apply leaves its file behind.

Two machines still do not share it; the job-name check after the submit covers that.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Iterator, Optional


class LockBusy(Exception):
    """Another apply holds the lock; ``holder`` names its process, never a value of the contract."""

    def __init__(self, holder: str) -> None:
        super().__init__(holder)
        self.holder = holder


def _read(path: Path) -> Optional[dict[str, object]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _expired(path: Path, now: float) -> bool:
    """An unreadable or lease-less file counts as held until its own age passes the lease."""
    held = _read(path)
    lease = held.get("lease_until") if held else None
    if isinstance(lease, (int, float)) and not isinstance(lease, bool):
        return now >= lease
    try:
        return now - path.stat().st_mtime > 900
    except OSError:
        return True  # gone already: the next create decides


def _create(path: Path, payload: bytes) -> bool:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
    return True


@contextlib.contextmanager
def exclusive(path: Path, lease_seconds: float) -> Iterator[None]:
    """Hold ``path`` for the block, or raise :class:`LockBusy` naming who holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    now = time.time()
    payload = json.dumps(
        {"holder": f"pid-{os.getpid()}", "token": token, "lease_until": now + lease_seconds}
    ).encode()
    for _ in range(3):
        if _create(path, payload):
            break
        if _expired(path, time.time()):
            _take_over(path)
            continue
        held = _read(path) or {}
        raise LockBusy(str(held.get("holder") or "another process"))
    else:
        raise LockBusy("another process")
    try:
        yield
    finally:
        current = _read(path)
        if current is not None and current.get("token") == token:
            with contextlib.suppress(OSError):
                path.unlink()


def _take_over(path: Path) -> None:
    """Move a dead lock aside so the caller's own create can win.

    Between the look and the move another taker may have made a live lock. The moved file is
    read again: a live one is put back and this caller refuses, so a lock that was held is
    never lost to a taker that saw the old file.
    """
    aside = path.with_name(f"{path.name}.stale-{uuid.uuid4().hex}")
    try:
        os.rename(path, aside)
    except OSError:
        return  # someone else moved it first; the next create decides
    if not _expired(aside, time.time()):
        with contextlib.suppress(OSError):
            os.link(aside, path)  # refuses if the path is taken again, which is fine
        with contextlib.suppress(OSError):
            aside.unlink()
        held = _read(path) or {}
        raise LockBusy(str(held.get("holder") or "another process"))
    with contextlib.suppress(OSError):
        aside.unlink()
