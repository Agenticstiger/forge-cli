# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The bundle of a sealed release, read and unpacked as untrusted bytes.

``fluid apply RELEASE_DIR`` runs from what a release holds, and a release is a folder somebody
else produced. Its ``bundle.tgz`` is therefore treated like any archive from outside:

1. :func:`scan` reads every member header and refuses the archive, before anything is written,
   when one member is not what ``fluid bundle`` writes: a link, a device or a pipe, a name that
   is absolute, leaves the folder, is hidden or is not under the allowed names, two names that
   differ only by case or Unicode form, a name over 255 bytes or 32 levels, more members than
   ``fluid bundle`` itself writes (one constant, ``bundle.MAX_BUNDLE_MEMBERS``), a file over
   64 MiB or more than 256 MiB in all. Decompression is bounded as well, so
   a header that lies about its size cannot make the scan read without end.
2. :func:`extract` unpacks into a fresh folder with the standard library's ``data`` filter
   (PEP 706, ``tarfile.TarFile.extractall(filter="data")``), then :func:`check_written` compares
   what is on disk with what the headers stated: the files, their sizes, and nothing else.
3. :func:`check_manifest` proves every file is the sha256 the bundle's MANIFEST lists, that the
   MANIFEST's Merkle root is the one the release sealed, and nothing is unlisted.

There is no hand-written fallback for a Python without the filter (:func:`require_data_filter`).
Standard library only, besides those two constants.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import stat
import tarfile
import unicodedata
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from fluid_build.forge.core.bundle import COMPUTE_POLICY_MEMBER, MAX_BUNDLE_MEMBERS

#: Members of a bundle (files and folders both): the cap ``fluid bundle`` writes under, the one
#: object, so a bundle the bundler wrote is never refused here for its size.
MAX_MEMBERS = MAX_BUNDLE_MEMBERS
#: Bytes of one file.
MAX_FILE_BYTES = 64 * 1024 * 1024
#: Bytes of every file together.
MAX_TOTAL_BYTES = 256 * 1024 * 1024
#: Bytes of a member's whole name, and levels of a name.
MAX_NAME_BYTES = 255
MAX_DEPTH = 32
#: Bytes a tar stream may add around the data (headers, padding, extended headers), per member.
_FRAMING_BYTES = 8192

#: The files a bundle may hold at its top, and the folder its dbt projects sit under.
ALLOWED_FILES = frozenset({"MANIFEST.json", "contract.resolved.yaml", "contract.resolved.json"})
DBT_PREFIX = "sources/dbt/"
_ALLOWED_DIRS = frozenset({"sources", "sources/dbt", "sources/compute"})
#: The one hidden file a packed dbt project holds, at its root (``fluid bundle`` packs it).
_DBT_ROOT_DOTFILE = ".dbtignore"

_ERRORS = (tarfile.TarError, OSError, EOFError, zlib.error)


class ArchiveRefused(Exception):
    """The bundle is not one ``fluid apply`` unpacks. The message says which member and why."""


class PythonTooOld(ArchiveRefused):
    """The running Python has no ``tarfile`` extraction filter."""


def require_data_filter() -> None:
    """Refuse unless ``tarfile`` has the PEP 706 filters; there is no fallback."""
    if not hasattr(tarfile, "data_filter"):
        raise PythonTooOld(
            "this Python's tarfile has no extraction filter (PEP 706), and fluid apply of a "
            "release unpacks nothing without it. Run it on Python 3.10.12, 3.11.4, 3.12 or "
            "later"
        )


@dataclass(frozen=True)
class Scan:
    """What :func:`scan` found: the files with the size their header states, the folders, and
    the bytes of ``MANIFEST.json`` (not yet trusted: :func:`check_manifest` does that)."""

    files: Dict[str, int]
    dirs: FrozenSet[str]
    manifest_bytes: bytes

    @property
    def manifest(self) -> Mapping[str, Any]:
        loaded: Mapping[str, Any] = json.loads(self.manifest_bytes)
        return loaded


class _Bounded(io.RawIOBase):
    """A gzip stream that refuses to be read past ``limit`` bytes of tar data.

    ``tarfile`` reads an extended header whole into memory, whatever size its header states,
    so the bound is on the stream, not on the members."""

    def __init__(self, data: bytes, limit: int) -> None:
        self._gz = gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb")
        self._limit = limit

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._gz.tell()

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        position = self._gz.seek(offset, whence)
        if position > self._limit:
            raise self._too_big()
        return position

    def read(self, size: int = -1) -> bytes:
        room = self._limit + 1 - self._gz.tell()
        want = room if size is None or size < 0 else min(size, room)
        chunk = self._gz.read(max(want, 0))
        if self._gz.tell() > self._limit:
            raise self._too_big()
        return chunk

    def readinto(self, buffer: Any) -> int:
        chunk = self.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)

    def _too_big(self) -> ArchiveRefused:
        return ArchiveRefused(
            f"the bundle expands past {self._limit:,} bytes, more than {MAX_MEMBERS:,} members of "
            f"{MAX_TOTAL_BYTES:,} bytes in all can need"
        )


def _open(data: bytes) -> tarfile.TarFile:
    limit = MAX_TOTAL_BYTES + MAX_MEMBERS * _FRAMING_BYTES
    try:
        return tarfile.open(fileobj=_Bounded(data, limit), mode="r:")
    except ArchiveRefused:
        raise
    except _ERRORS as exc:
        raise ArchiveRefused(
            f"the bundle is not a gzip tar archive ({type(exc).__name__}: {exc})"
        ) from None


def _name_problem(name: str, is_dir: bool) -> Optional[str]:
    """Why ``name`` is no name a bundle holds, or ``None``."""
    if not name:
        return "has no name"
    if "\\" in name:
        return "has a backslash in its name"
    if name.startswith("/"):
        return "has an absolute name"
    parts = name.split("/")
    if ".." in parts:
        return "has a name with '..' that leaves the folder it is unpacked into"
    if any(not part or part == "." for part in parts):
        return "has a name that is not a plain relative path (an empty or '.' part)"
    for char in name:
        category = unicodedata.category(char)
        if category[0] == "C" or category in ("Zl", "Zp"):
            return f"has a character in its name that is not printable ({char!r})"
    if len(name.encode("utf-8", "surrogateescape")) > MAX_NAME_BYTES:
        return f"has a name over {MAX_NAME_BYTES} bytes"
    if len(parts) > MAX_DEPTH:
        return f"has a name deeper than {MAX_DEPTH} levels"
    hidden = [p for p in parts if p.startswith(".")]
    if hidden and not (
        not is_dir
        and name.startswith(DBT_PREFIX)
        and len(parts) == 4
        and parts[3] == _DBT_ROOT_DOTFILE
    ):
        return f"has a hidden name ({hidden[0]!r}), which a bundle never holds"
    if is_dir:
        if name in _ALLOWED_DIRS or (name.startswith(DBT_PREFIX) and len(parts) > 2):
            return None
        return (
            "is a folder that is not one a bundle holds (sources, sources/compute, sources/dbt "
            "and below it)"
        )
    if name in ALLOWED_FILES or name == COMPUTE_POLICY_MEMBER:
        return None
    if name.startswith(DBT_PREFIX) and len(parts) >= 4:
        return None
    allowed = ", ".join(
        sorted(ALLOWED_FILES) + [COMPUTE_POLICY_MEMBER, f"{DBT_PREFIX}<build id>/..."]
    )
    return f"has a name outside the allowed ones ({allowed})"


def _kind_problem(member: tarfile.TarInfo) -> Optional[str]:
    if member.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
        return None
    if member.issym() or member.islnk():
        return "is a link, which a bundle never holds"
    if member.ischr() or member.isblk():
        return "is a device, which a bundle never holds"
    if member.isfifo():
        return "is a pipe, which a bundle never holds"
    return f"is an entry of a kind a bundle never holds (tar type {member.type!r})"


def _fold(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold()


def scan(data: bytes) -> Scan:
    """Check every member of the bundle ``data`` (the bytes of a ``.tgz``) and say what it
    holds, or raise :class:`ArchiveRefused` naming the first member that is not allowed.

    Writes nothing. Each header is judged before the data after it is skipped, so a member that
    claims more than the limits allow is refused unread."""
    files: Dict[str, int] = {}
    dirs: Set[str] = set()
    folded: Dict[str, str] = {}
    manifest = b""
    total = 0
    with _open(data) as tar:
        count = 0
        while True:
            try:
                member = tar.next()
            except ArchiveRefused:
                raise
            except _ERRORS as exc:
                raise ArchiveRefused(
                    f"the bundle cannot be read as a tar archive ({type(exc).__name__}: {exc})"
                ) from None
            if member is None:
                break
            count += 1
            if count > MAX_MEMBERS:
                raise ArchiveRefused(f"the bundle holds more than {MAX_MEMBERS} members")
            name = member.name
            shown = _shown(name)
            problem = _kind_problem(member) or _name_problem(name, member.isdir())
            if problem:
                raise ArchiveRefused(f"{shown} {problem}")
            if name in files or name in dirs:
                raise ArchiveRefused(f"{shown} is in the bundle twice")
            key = _fold(name)
            if key in folded:
                raise ArchiveRefused(
                    f"{shown} and {_shown(folded[key])} are spelled alike once case and "
                    "Unicode forms are folded, and would be one file on some file systems"
                )
            folded[key] = name
            if member.isdir():
                dirs.add(name)
                continue
            if member.size > MAX_FILE_BYTES:
                raise ArchiveRefused(
                    f"{shown} states {member.size:,} bytes; a file holds at most "
                    f"{MAX_FILE_BYTES:,}"
                )
            total += member.size
            if total > MAX_TOTAL_BYTES:
                raise ArchiveRefused(
                    f"the bundle's files hold more than {MAX_TOTAL_BYTES:,} bytes in all"
                )
            files[name] = member.size
            if name == "MANIFEST.json":
                handle = tar.extractfile(member)
                manifest = handle.read(MAX_FILE_BYTES + 1) if handle is not None else b""
    _check_collisions(files, dirs)
    if "MANIFEST.json" not in files:
        raise ArchiveRefused("the bundle holds no MANIFEST.json")
    try:
        parsed = json.loads(manifest)
    except (ValueError, RecursionError):
        raise ArchiveRefused("MANIFEST.json is not JSON") from None
    if not isinstance(parsed, dict):
        raise ArchiveRefused("MANIFEST.json is not a JSON object")
    return Scan(files=files, dirs=frozenset(dirs), manifest_bytes=manifest)


def _check_collisions(files: Mapping[str, int], dirs: Set[str]) -> None:
    """No name is both a file and a folder (a file under another file's name)."""
    for name in files:
        parts = name.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if parent in files:
                raise ArchiveRefused(f"{_shown(name)} sits under {_shown(parent)}, which is a file")
    for name in dirs:
        if name in files:
            raise ArchiveRefused(f"{_shown(name)} is both a file and a folder")


def _shown(name: str) -> str:
    """A member name as the refusal prints it: escaped, so it cannot rewrite the terminal."""
    text = name.encode("unicode_escape", "backslashreplace").decode("ascii")
    return repr(text if len(text) <= 120 else text[:117] + "...")


def extract(data: bytes, scanned: Scan, dest: Path) -> None:
    """Unpack the scanned bundle ``data`` into ``dest``, a fresh empty folder, with the
    standard library's ``data`` filter, and check what was written (:func:`check_written`).

    Raises :class:`ArchiveRefused` for a failure of any kind while unpacking; the caller
    removes ``dest``."""
    require_data_filter()
    try:
        with _open(data) as tar:
            members: List[tarfile.TarInfo] = tar.getmembers()
            again = {m.name: m.size for m in members if m.isfile()}
            if again != scanned.files or {m.name for m in members if m.isdir()} != scanned.dirs:
                raise ArchiveRefused("the bundle changed between its check and its unpacking")
            tar.extractall(path=dest, members=members, filter="data")  # nosec B202
    except ArchiveRefused:
        raise
    except _ERRORS as exc:
        raise ArchiveRefused(
            f"the bundle could not be unpacked ({type(exc).__name__}: {exc})"
        ) from None
    check_written(dest, scanned)
    owner_only(dest)


def owner_only(dest: Path) -> None:
    """Take every group and other permission bit off what was unpacked (the folder itself is
    already owner-only, so nothing in it is reachable by others either way)."""
    for root, dirs, files in os.walk(dest):
        for name in (*dirs, *files):
            path = os.path.join(root, name)
            os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) & 0o700)


def _walk(dest: Path) -> Tuple[Dict[str, int], Set[str]]:
    """``({file: size}, {folder})`` below ``dest`` (names relative, ``/``-separated); a link,
    a device or a pipe is refused. Nothing is followed."""
    files: Dict[str, int] = {}
    dirs: Set[str] = set()
    stack = [(dest, "")]
    while stack:
        folder, prefix = stack.pop()
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                rel = f"{prefix}{entry.name}"
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    dirs.add(rel)
                    stack.append((Path(entry.path), rel + "/"))
                elif stat.S_ISREG(info.st_mode):
                    files[rel] = info.st_size
                else:
                    raise ArchiveRefused(
                        f"{_shown(rel)} in the unpacked bundle is not a file or a folder "
                        "(a link, a device or a pipe)"
                    )
    return files, dirs


def check_written(dest: Path, scanned: Scan) -> None:
    """The files below ``dest`` are the scanned ones, with the sizes their headers stated, and
    nothing else is there."""
    try:
        files, dirs = _walk(dest)
    except OSError as exc:
        raise ArchiveRefused(f"the unpacked bundle cannot be read ({exc})") from None
    for name in sorted(files):
        if name not in scanned.files:
            raise ArchiveRefused(f"{_shown(name)} was written and no header named it")
    for name in sorted(scanned.files):
        if name not in files:
            raise ArchiveRefused(f"{_shown(name)} was not written")
        if files[name] != scanned.files[name]:
            raise ArchiveRefused(
                f"{_shown(name)} holds {files[name]:,} bytes; its header stated "
                f"{scanned.files[name]:,}"
            )
    parents = {
        "/".join(n.split("/")[:i]) for n in scanned.files for i in range(1, n.count("/") + 1)
    }
    for name in sorted(dirs):
        if name not in scanned.dirs and name not in parents:
            raise ArchiveRefused(f"{_shown(name)} is a folder no header named")


def read_file(path: Path, limit: int = MAX_FILE_BYTES) -> bytes:
    """A regular file's bytes, opened without following a link."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ArchiveRefused(f"{_shown(path.name)} is not a regular file")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ArchiveRefused(f"{_shown(path.name)} holds more than {limit:,} bytes")
    return data


def check_manifest(dest: Path, expected_digest: str) -> Dict[str, str]:
    """Prove the unpacked bundle at ``dest`` is the one its MANIFEST lists and the release sealed.

    Every file but ``MANIFEST.json`` must be listed with its sha256, and every listed file must
    be there; the Merkle root of the list must be the MANIFEST's own, and equal to
    ``expected_digest`` (the digest the release's identity pins). Returns ``{name: sha256}``."""
    from fluid_build.forge.core.bundle import merkle_root

    try:
        manifest = json.loads(read_file(dest / "MANIFEST.json"))
        listed = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(listed, dict):
            raise ArchiveRefused("MANIFEST.json lists no files")
        for name, digest in listed.items():
            problem = _name_problem(name, False) if isinstance(name, str) else "is no name"
            if problem or name == "MANIFEST.json":
                raise ArchiveRefused(f"MANIFEST.json lists {_shown(str(name))}, which {problem}")
            if not isinstance(digest, str) or not _is_digest(digest):
                raise ArchiveRefused(f"MANIFEST.json lists {_shown(name)} without a sha256")
        found, _ = _walk(dest)
        present = {n for n in found if n != "MANIFEST.json"}
        for name in sorted(present - set(listed)):
            raise ArchiveRefused(
                f"{_shown(name)} is in the bundle and MANIFEST.json does not list it"
            )
        for name in sorted(set(listed) - present):
            raise ArchiveRefused(
                f"MANIFEST.json lists {_shown(name)} and the bundle has no such file"
            )
        for name in sorted(listed):
            actual = "sha256:" + hashlib.sha256(read_file(dest / name)).hexdigest()
            if actual != listed[name]:
                raise ArchiveRefused(f"{_shown(name)} is not the sha256 MANIFEST.json lists")
        root = merkle_root(listed)
    except ArchiveRefused:
        raise
    except (ValueError, RecursionError, OSError) as exc:
        raise ArchiveRefused(
            f"the unpacked bundle cannot be checked ({type(exc).__name__})"
        ) from None
    if manifest.get("digest") != root:
        raise ArchiveRefused("MANIFEST.json's digest is not the Merkle root of the files it lists")
    if root != expected_digest:
        raise ArchiveRefused(
            f"the bundle's digest {root} is not the one the release sealed ({expected_digest})"
        )
    return dict(listed)


def _is_digest(text: str) -> bool:
    return (
        len(text) == 71
        and text.startswith("sha256:")
        and all(c in "0123456789abcdef" for c in text[7:])
    )


def dbt_trees(files: Mapping[str, str]) -> Dict[str, Dict[str, str]]:
    """``{build id: {path in the project: sha256}}`` of the dbt projects ``files`` lists."""
    trees: Dict[str, Dict[str, str]] = {}
    for name, digest in sorted(files.items()):
        if not name.startswith(DBT_PREFIX):
            continue
        build_id, _, rel = name[len(DBT_PREFIX) :].partition("/")
        if build_id and rel:
            trees.setdefault(build_id, {})[rel] = digest
    return trees
