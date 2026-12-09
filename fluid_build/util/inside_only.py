# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Files that stay inside the data owner's environment, and the refusal to pack one.

``fluid profile --tier distorted`` writes, beside the profile, a review file that holds how far
each released figure lies from the measured one. It is for the owner only. It is named
``<profile>.inside-review.json`` and holds ``"insideOnly": true``, and anything that packs files
to leave the environment (a bundle, a sealed release, a release's external files) refuses a file
that carries either mark. A name that merely contains the suffix counts, so a pending or temporary
copy of a review is refused too.

Standard library only.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import BinaryIO, Callable

__all__ = [
    "INSIDE_ONLY_KEY",
    "INSIDE_ONLY_SUFFIX",
    "InsideOnlyRefused",
    "check_entry",
    "check_file",
    "holds_mark",
    "is_inside_only_name",
]

#: The key a file sets to ``true`` to say it never leaves.
INSIDE_ONLY_KEY = "insideOnly"
#: The name a review file ends with, and that a copy of one contains.
INSIDE_ONLY_SUFFIX = ".inside-review.json"
#: The largest file read to look for the key, whatever its name. A bigger one is not a review file.
_MOST_BYTES = 8 * 1024 * 1024


class InsideOnlyRefused(ValueError):
    """A file that stays inside the environment was offered to be packed."""


def is_inside_only_name(name: str) -> bool:
    """Whether a file name is one an inside-only review file, or a copy of one, has.

    The name only has to contain the suffix: a pending or temporary copy of a review file, which
    a crash can leave truncated (``..<name>.<pid>.pending.<pid>.tmp``), is refused as well.
    """
    return INSIDE_ONLY_SUFFIX in name.lower()


def holds_mark(data: bytes) -> bool:
    """Whether *data* is a JSON object that sets :data:`INSIDE_ONLY_KEY` to ``true``."""
    if not data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"{":
        return False  # no JSON object starts otherwise: a large file of anything else is not parsed
    try:
        found = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return False
    return isinstance(found, dict) and found.get(INSIDE_ONLY_KEY) is True


_PROBE_BYTES = 4096
_SKIPPED = b"\xef\xbb\xbf \t\r\n"


def _body_holds_mark(body: BinaryIO) -> bool:
    """Whether the bytes of *body* (up to the size cap) are a JSON object with the mark.

    Only the first bytes are read at first: the rest is read when, after an optional byte order
    mark and whitespace, the content starts with ``{``. A file of anything else costs one probe.
    """
    seen = b""
    while True:
        more = body.read(_PROBE_BYTES)
        if not more:
            return False
        seen += more
        head = seen.lstrip(_SKIPPED)
        if head:
            break
        if len(seen) > _MOST_BYTES:
            return False
    if head[:1] != b"{":
        return False
    data = seen + body.read(_MOST_BYTES + 1 - len(seen))
    return len(data) <= _MOST_BYTES and holds_mark(data)


def _refuse(name: str) -> InsideOnlyRefused:
    return InsideOnlyRefused(
        f"{name} is an inside-only review file, which is never packed or shipped: "
        "leave it out of what is packed"
    )


def check_entry(name: str, size: int, opener: Callable[[], BinaryIO]) -> None:
    """Refuse an entry to pack that is named, or marked, as an inside-only file.

    *opener* opens the entry's bytes anew; an entry small enough to be one is read, whatever its
    name, so a review file renamed is still refused.
    """
    if is_inside_only_name(name):
        raise _refuse(name)
    if size > _MOST_BYTES:
        return
    with opener() as body:
        marked = _body_holds_mark(body)
    if marked:
        raise _refuse(name)


def check_file(path: Path) -> None:
    """Refuse a file to pack that is named, or marked, as an inside-only file.

    A link is not followed, and a file that cannot be read is left to the packer's own checks.
    A regular file up to the size cap is read whatever its name, so a renamed review file is
    still refused.
    """
    name = path.name
    if is_inside_only_name(name):
        raise _refuse(name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    with os.fdopen(fd, "rb") as body:
        if not stat.S_ISREG(os.fstat(body.fileno()).st_mode):
            return
        marked = _body_holds_mark(body)
    if marked:
        raise _refuse(name)
