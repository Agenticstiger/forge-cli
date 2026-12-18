# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the composition rule's workspace scan parsed, kept between calls.

``fluid validate`` checks one contract per call, and the composition rule reads every
``*.fluid.yaml`` under the workspace for its ``id`` and productType
(:func:`fluid_build.forge.product_types._build_product_type_index`), so a job that validated each
of N contracts parsed N files N times. The scan now keeps what it parsed, keyed by the SHA-256 of
each file's bytes, and a later scan parses only a file whose digest it has not kept.

An entry holds what the file says: its ``id`` and its productType as written (its
``metadata.productType``, else its ``metadata.layer``). The scan maps that to a productType code
each time, so the cache answers for the file's bytes alone and never for the mapping.

Keyed by the bytes, not by the file's times and size: ``cp -p``, ``rsync -t`` and ``tar`` restore
a modification time, a file system stamps times one tick at a time (two seconds on FAT), and a
key two contents can share would hand one contract's productType to the other. A digest costs
one read of each file per scan, against the parse it saves. The same bytes at another path, in a
moved or copied workspace, are the same entry.

Nothing is kept of a file:

* whose values were composed from other files (a ``$ref`` along ``id`` or ``metadata``,
  :func:`fluid_build.loader.noting_composed`): its own bytes do not settle them;
* that changed while it was parsed, which may have read either version: an entry is kept only
  when the file's bytes, size, times and inode are the same before and after the parse;
* that could not be read or parsed: it is parsed, and counted, on every scan.

One cache file per workspace, named by the digest of the scan's widest root, under
``~/.fluid/cache/composition-index`` (:func:`fluid_build.paths.user_cache_dir`, which
``FLUID_USER_HOME`` moves), owner-only, and only for a root that holds a workspace marker
(``.git``, ``.fluid``, ``pyproject.toml``, ...): a scan the depth cap stopped has no workspace to
keep a cache for. At most :data:`MAX_CACHE_FILES` are kept; a scan that writes one past that
removes the least recently used. Removing the folder clears the cache.

The cache is a speed-up and never the reason a scan fails or answers wrong. A cache file that
cannot be read, is damaged, is over :data:`MAX_CACHE_BYTES`, or was written by another forge
version or :data:`FORMAT` is no cache. So is one that another account could have written: on
POSIX, the folder and the file must belong to this account, be no symlink, and be writable by no
one else. A cache that cannot be found or written is skipped, and so is any other error. It
lives in the user's own home, not in the workspace, so nothing a repository carries can stand in
for it.

Shaped after black's cache (``src/black/cache.py``, MIT): one record per file, a read that takes
any damage for an empty cache, a version-scoped file, an atomic replace.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
from pathlib import Path
from typing import AbstractSet, Callable, Dict, Optional, Sequence, Tuple, cast

LOG = logging.getLogger("fluid.forge.product_types")

#: The layout of a cache file. Raise it when an entry changes what it means, or when
#: :func:`fluid_build.forge.product_types._index_fields` or the loader it calls would read the same
#: bytes differently: the forge version alone does not change in a development install.
FORMAT = 1

#: The most of a cache file that is read: past this it is no cache.
MAX_CACHE_BYTES = 16 * 1024 * 1024

#: The most cache files kept in the folder.
MAX_CACHE_FILES = 256

#: What a contract says for the index: ``(product id, productType as written)``, the second
#: ``None`` when it names neither a productType nor a layer; ``None`` when it names no id.
Fields = Optional[Tuple[str, Optional[str]]]

#: What :meth:`ScanCache.lookup` returns for a file it holds no entry for.
MISS = object()

#: A file's size, modification and change times and inode, and the SHA-256 of its bytes.
State = Tuple[Tuple[int, int, int, int], str]

_DIGEST = re.compile(r"[0-9a-f]{64}")
_FILE_NAME = re.compile(r"[0-9a-f]{32}\.json")


def default_cache_dir() -> Path:
    """``~/.fluid/cache/composition-index``. The one place the folder is named: the test suite
    points it at a per-test folder."""
    from fluid_build.paths import user_cache_dir

    return user_cache_dir() / "composition-index"


def cache_file(root: Path) -> Path:
    """The cache file of the workspace whose widest scan root is ``root``."""
    name = hashlib.sha256(os.fsencode(str(_resolved(root)))).hexdigest()[:32]
    return default_cache_dir() / f"{name}.json"


class ScanCache:
    """The entries one scan reuses, and those it keeps for the next. Without a cache file
    (:meth:`for_roots`) it reads nothing and every file is parsed."""

    def __init__(self, path: Optional[Path], kept: Dict[str, Fields]) -> None:
        self._path = path
        self._kept = kept
        self._now: Dict[str, Fields] = {}
        #: Files whose entry the scan reused.
        self.reused = 0
        #: Files the scan parsed.
        self.parsed = 0

    @classmethod
    def for_roots(cls, roots: Sequence[Path], is_workspace: Callable[[Path], bool]) -> "ScanCache":
        """The cache of a scan over ``roots``: the file of their widest root, when every root lies
        inside it (a contract's roots do: its folder and the ancestors up to its workspace),
        ``is_workspace`` says it holds a workspace marker, and its folder is this account's own.
        Otherwise none: the scan parses every file, as without a cache."""
        try:
            widest = _widest(roots)
            if widest is None or not is_workspace(widest):
                return cls(None, {})
            path = cache_file(widest)
            if not _own_folder(path.parent):
                return cls(None, {})
            return cls(path, _read(path))
        except Exception as exc:  # noqa: BLE001 - the cache is never the reason a scan fails
            _unused(exc)
            return cls(None, {})

    def state(self, path: Path) -> Optional[State]:
        """``path``'s :data:`State`, ``None`` when there is no cache or the file cannot be read
        whole (not a regular file, over the YAML size cap, gone): such a file is parsed, and
        nothing of it kept."""
        if self._path is None:
            return None
        try:
            from fluid_build.util.safe_yaml import MAX_YAML_BYTES, read_bounded_file

            info = os.stat(path)
            data = read_bounded_file(path, MAX_YAML_BYTES)
        except Exception:  # noqa: BLE001 - the file is parsed, and reports its own error
            return None
        if data is None:
            return None
        times = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
        return times, hashlib.sha256(data).hexdigest()

    def fields(
        self, path: Path, parse: Callable[[Path], Fields], composed: AbstractSet[str]
    ) -> Fields:
        """``path``'s fields: kept by an earlier scan, or ``parse(path)``, kept for the next
        unless it was composed (``str(path)`` in ``composed``) or changed while parsed. An error
        of ``parse`` propagates: the file could not be read."""
        before = self.state(path)
        found = self.lookup(before)
        if found is not MISS:
            return cast(Fields, found)
        parsed = parse(path)
        self.keep(path, before, parsed, composed=str(path) in composed)
        return parsed

    def lookup(self, state: Optional[State]) -> object:
        """The fields kept for a file in ``state``, or :data:`MISS`: the file is to be parsed."""
        if state is not None:
            digest = state[1]
            for entries in (self._now, self._kept):
                if digest in entries:
                    self._now[digest] = entries[digest]
                    self.reused += 1
                    return entries[digest]
        self.parsed += 1
        return MISS

    def keep(self, path: Path, before: Optional[State], fields: Fields, *, composed: bool) -> None:
        """Keep ``fields``, parsed from ``path`` in state ``before``, unless its values came from
        other files too (``composed``) or the file changed while it was parsed."""
        if before is None or composed or self.state(path) != before:
            return
        self._now[before[1]] = fields

    def carry(self, path: Path) -> None:
        """Keep the entry of ``path``, the contract being validated, which the scan skips: the
        next contract's scan needs it."""
        state = self.state(path)
        if state is not None and state[1] in self._kept:
            self._now[state[1]] = self._kept[state[1]]

    def save(self) -> None:
        """Write what the scan kept, when it differs from what it found, else mark the file used.
        Never raises."""
        LOG.debug(
            "composition_index_cache: the workspace scan reused %d entries and parsed %d files",
            self.reused,
            self.parsed,
            extra={
                "event": "composition_index_cache",
                "reused": self.reused,
                "parsed": self.parsed,
            },
        )
        if self._path is None:
            return
        try:
            if self._now == self._kept:
                if self._kept:
                    os.utime(self._path)  # used: the least recently used file goes first
                return
            from fluid_build import __version__
            from fluid_build.util.atomic_write import atomic_write_bytes

            entries = {
                digest: [fields[0], fields[1]] if fields else [None, None]
                for digest, fields in self._now.items()
            }
            document = {"format": FORMAT, "forge": __version__, "entries": entries}
            data = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if len(data) > MAX_CACHE_BYTES:
                return  # a cache this module would refuse to read
            os.makedirs(self._path.parent, mode=0o700, exist_ok=True)
            atomic_write_bytes(self._path, data)
            _trim(self._path)
        except Exception as exc:  # noqa: BLE001 - the cache is never the reason a scan fails
            _unused(exc)


def _unused(exc: BaseException) -> None:
    LOG.debug(
        "composition_index_cache: no cache this time (%s)",
        type(exc).__name__,
        extra={"event": "composition_index_cache_unused"},
    )


def _resolved(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:  # pragma: no cover - defensive (a loop of links, permissions)
        return Path(path).absolute()


def _widest(roots: Sequence[Path]) -> Optional[Path]:
    """The last of ``roots`` when every other lies inside it, else ``None``."""
    resolved = [_resolved(root) for root in roots]
    if not resolved:
        return None
    widest = resolved[-1]
    if all(root == widest or root.is_relative_to(widest) for root in resolved):
        return widest
    return None


def _owned(info: os.stat_result) -> bool:
    """On POSIX: ``info`` names something of this account's that no one else can write."""
    if not hasattr(os, "geteuid"):  # pragma: no cover - Windows: no owner or mode bits to read
        return True
    return info.st_uid == os.geteuid() and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _own_folder(folder: Path) -> bool:
    """``folder`` is absent (it will be made 0700) or a folder of this account's alone."""
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        return True
    return stat.S_ISDIR(info.st_mode) and _owned(info)


def _read(path: Path) -> Dict[str, Fields]:
    """The entries of the cache file at ``path``; empty when there is none that this forge wrote,
    that this account alone could have written, and that can be read whole."""
    from fluid_build import __version__
    from fluid_build.util.safe_yaml import read_bounded_file

    try:
        info = os.lstat(path)
        if not (stat.S_ISREG(info.st_mode) and _owned(info)):
            return {}
        data = read_bounded_file(path, MAX_CACHE_BYTES)
        document = json.loads(data) if data is not None else None
    except (OSError, ValueError, RecursionError):
        return {}
    if (
        not isinstance(document, dict)
        or document.get("format") != FORMAT
        or document.get("forge") != __version__
        or not isinstance(document.get("entries"), dict)
    ):
        return {}
    kept: Dict[str, Fields] = {}
    for digest, value in document["entries"].items():
        if not (isinstance(digest, str) and _DIGEST.fullmatch(digest)):
            continue
        if not (isinstance(value, list) and len(value) == 2):
            continue
        pid, written = value
        if pid is None and written is None:
            kept[digest] = None
        elif isinstance(pid, str) and pid and (written is None or isinstance(written, str)):
            kept[digest] = (pid, written)
    return kept


def _trim(written: Path) -> None:
    """Remove the least recently used cache files past :data:`MAX_CACHE_FILES`, never
    ``written`` and never a file this module did not name."""
    try:
        with os.scandir(written.parent) as listing:
            files = [
                (entry.stat(follow_symlinks=False).st_mtime_ns, entry.path)
                for entry in listing
                if _FILE_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
            ]
    except OSError:
        return
    excess = len(files) - MAX_CACHE_FILES
    if excess <= 0:
        return
    for _, path in sorted(files)[:excess]:
        if path == str(written):
            continue
        try:
            os.unlink(path)
        except OSError:
            continue
