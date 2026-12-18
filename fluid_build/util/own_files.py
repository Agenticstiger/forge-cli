# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Write forge's own files (reports, logs, generated files) without writing through a link.

forge writes files at paths it chooses (``runtime/...``) or that an operator names. A checkout
can hold a symbolic link at such a path, or at a folder on the way to it, and ``open(path,
"w")`` writes wherever the link leads. Here:

- A whole file that exists, is regular and has one name is written in place, opened without
  following a link, so it keeps its mode and owner as ``open(path, "w")`` did. A new file, or
  one with a second hard link, is written to a new file beside it and renamed over the name; a
  link at the name is replaced the same way, unless it leads to a file in the same folder or
  below it, which is written through (a DAG folder that keeps one DAG under two names).
- A line is appended only to a regular file with one name: a link, or a file with a second hard
  link, at a log's name is refused.
- Below the folder forge runs in (the working folder, or the ``root`` a caller gives), each
  folder on the way is opened one name at a time without following a link (``O_NOFOLLOW``
  against the parent's descriptor, as ``cli/_ship_journal.py`` does). A link that leads to
  another folder inside the root is followed, one that leads outside it is refused: the rule of
  Go's ``os.Root``. Missing folders are made, the folder such a link leads to included.
- A path outside the root (an absolute path the operator named) is the operator's: its folders
  are taken as written, and only the name is not written through.
- A name in ``/dev`` or ``/dev/fd`` (``/dev/null``, ``/dev/stdout``, ``/dev/fd/3``) is the
  system's, and is written as named, the link the system keeps at ``/dev/stdout`` included, when
  the folder belongs to root or to this user and no other account may write it. A folder below
  them (``/dev/shm``, a checkout under it) gets the rules above.

A new file gets the mode ``open()`` gives it (the umask decides), or ``0600`` when the caller
asks for a private one (``cli/_io.atomic_write``, a run log). Where the platform has no
directory descriptors (Windows), each folder is looked at before it is used.

Standard library only.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
from typing import List, Optional, Tuple, Union

__all__ = [
    "OwnFileRefused",
    "append_text",
    "check_folder",
    "make_folder",
    "resolve_inside",
    "write_bytes",
    "write_text",
]

PathLike = Union[str, "os.PathLike[str]"]

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_BINARY = getattr(os, "O_BINARY", 0)  # Windows: no newline translation
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # a FIFO planted at a name never blocks the open
#: Directory descriptors: every name below the root is opened relative to its parent's
#: descriptor, so no folder on the way can be swapped for a link after it was looked at.
_DIR_FD = (
    bool(_NOFOLLOW)
    and bool(_DIRECTORY)
    and os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.rename in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
)
#: What opening a link, or a file, as a folder with ``O_NOFOLLOW`` raises.
_NOT_A_FOLDER = frozenset({errno.ELOOP, errno.ENOTDIR})
#: Owner-only, for files a caller marks private and the run logs forge makes.
_PRIVATE = 0o600
#: The system's folders of devices and standard streams, where a name is written as named.
_DEVICE_FOLDERS = ("/dev", "/dev/fd")
#: The most folder links one write follows inside the root, the limit the kernel sets itself.
_MAX_LINKS = 40


class OwnFileRefused(OSError):
    """A path forge would write leads outside the folder it runs in through a link, or a file
    to append to is a link or has another name."""

    def __init__(self, path: str, why: str) -> None:
        super().__init__(f"{path} {why}")
        self.path = path


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _place(path: PathLike, root: Optional[PathLike]) -> Tuple[str, List[str], str, bool]:
    """``(base, folders, name, walked)``: the folder to start from, the folders below it on the
    way, the file's name, and whether the folders are walked without following a link out."""
    base = os.path.realpath(os.fspath(root) if root is not None else os.getcwd())
    full = os.path.normpath(os.path.join(base, os.fspath(path)))
    rel = os.path.relpath(full, base) if full != base and _inside(full, base) else None
    if rel is None:
        rel = _below_alias(full, base)
    if rel is not None:
        *folders, name = rel.split(os.sep)
        return base, folders, name, True
    folder, name = os.path.split(full)
    return folder, [], name, False


def _the_systems(full: str) -> bool:
    """``full`` is a device or a standard stream (``/dev/stdout``, ``/dev/fd/3``): a name in
    ``/dev`` or ``/dev/fd`` whose folder belongs to root or to this user, and no other account
    may write. A folder below them, such as ``/dev/shm`` or a checkout there, is not."""
    if os.name != "posix" or os.path.dirname(full) not in _DEVICE_FOLDERS:
        return False
    try:
        folder = os.stat(os.path.dirname(full))  # /dev/fd is /proc/self/fd on Linux
    except OSError:
        return False
    owners = {0, os.getuid(), os.geteuid()}
    return folder.st_uid in owners and not folder.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _below_alias(full: str, base: str) -> Optional[str]:
    """``full`` relative to ``base`` when one of its folders is ``base`` by another name (a
    link to the working folder, ``/tmp`` for ``/private/tmp``), else ``None``."""
    head, rest = os.path.dirname(full), [os.path.basename(full)]
    while True:
        if os.path.realpath(head) == base:
            return os.path.join(*reversed(rest))
        parent = os.path.dirname(head)
        if parent == head:
            return None
        rest.append(os.path.basename(head))
        head = parent


def _leads_outside(where: str, base: str) -> OwnFileRefused:
    return OwnFileRefused(
        where,
        f"is a symbolic link that leads outside {base}: forge writes its files only inside "
        "the folder it runs in",
    )


def _through_link(base: str, walked: List[str]) -> str:
    """The folder a link on the way leads to, when it stays inside ``base``."""
    where = os.path.join(base, *walked)
    target = os.path.realpath(where)
    if not _inside(target, base):
        raise _leads_outside(where, base)
    return target


def _is_junction(path: str) -> bool:
    is_junction = getattr(os.path, "isjunction", None)  # Python 3.12+
    return bool(is_junction and is_junction(path))


def _open_folder(base: str, folders: List[str], walked: bool, _links: int = 0) -> int:
    """A descriptor of the folder the file goes in, made where missing."""
    if not walked:
        os.makedirs(base, exist_ok=True)  # the operator's path: taken as written
        return os.open(base, os.O_RDONLY | _DIRECTORY | _CLOEXEC)
    fd = os.open(base, os.O_RDONLY | _DIRECTORY | _CLOEXEC)
    try:
        for depth, part in enumerate(folders, start=1):
            child = _open_child(fd, base, folders[:depth], _links)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_child(fd: int, base: str, walked: List[str], links: int) -> int:
    flags = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC
    part = walked[-1]
    for attempt in (1, 2):
        try:
            return os.open(part, flags, dir_fd=fd)
        except FileNotFoundError:
            if attempt == 2:
                raise
        except OSError as exc:
            if exc.errno not in _NOT_A_FOLDER:
                raise
            return _open_link_target(base, walked, links)
        with contextlib.suppress(FileExistsError):  # made meanwhile: opened, and checked, next
            os.mkdir(part, dir_fd=fd)
    raise AssertionError("unreachable")  # pragma: no cover


def _open_link_target(base: str, walked: List[str], links: int) -> int:
    """A descriptor of the folder a link on the way leads to, inside ``base``. One not made
    yet is made by the same walk from ``base``, as any folder on the way is."""
    target = _through_link(base, walked)
    try:
        return os.open(target, os.O_RDONLY | _DIRECTORY | _CLOEXEC)
    except FileNotFoundError:
        return _open_folder(base, _folders_to(base, target, walked, links), True, links + 1)


def _folders_to(base: str, target: str, walked: List[str], links: int) -> List[str]:
    """The folders from ``base`` to ``target``, a link's target to be made; more links on the
    way than the kernel itself follows (a loop) raise ``ELOOP``."""
    if links >= _MAX_LINKS:
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), os.path.join(base, *walked))
    return os.path.relpath(target, base).split(os.sep)


def _folder_by_path(base: str, folders: List[str], walked: bool, _links: int = 0) -> str:
    """:func:`_open_folder` where there are no directory descriptors: each folder is looked at
    before it is used."""
    if not walked:
        os.makedirs(base, exist_ok=True)
        return base
    current = base
    for depth, part in enumerate(folders, start=1):
        step = os.path.join(current, part)
        # A link or a junction resolves elsewhere (os.path.isjunction is Python 3.12+ only).
        if os.path.realpath(step) != os.path.join(os.path.realpath(current), part):
            step = _through_link(base, folders[:depth])
            if not os.path.exists(step):  # a link to a folder not made yet: made by the walk
                parts = _folders_to(base, step, folders[:depth], _links)
                step = _folder_by_path(base, parts, True, _links + 1)
        elif not os.path.exists(step):
            with contextlib.suppress(FileExistsError):
                os.mkdir(step)
        if not os.path.isdir(step):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), step)
        current = step
    return current


def write_bytes(
    path: PathLike,
    data: bytes,
    *,
    root: Optional[PathLike] = None,
    private: bool = False,
    atomic: bool = False,
    _follow: bool = True,
) -> None:
    """Write ``data`` as the whole file at ``path``, never through a link to another place.

    ``path`` is read from the working folder, or from ``root`` when given. Missing folders are
    made; a folder on the way below the root that is a link leading outside the root raises
    :class:`OwnFileRefused`. See the module docstring for what happens at the name. ``private``
    makes a new file ``0600``. ``atomic`` always writes a new file and renames it over the name,
    so a reader never sees half a file; an existing file's mode is kept.
    """
    base, folders, name, walked = _place(path, root)
    folder = os.path.join(base, *folders)
    if _the_systems(os.path.join(folder, name)):
        with open(os.path.join(folder, name), "wb") as out:  # /dev/stdout, as named
            out.write(data)
        return
    if not _DIR_FD:
        folder = _folder_by_path(base, folders, walked)
    folder_fd = _open_folder(base, folders, walked) if _DIR_FD else None
    try:
        info = _status(folder, name, folder_fd)
        if info is not None and stat.S_ISLNK(info.st_mode):
            target = _link_kept_in(folder, name) if _follow else None
            if target is not None:
                home = os.path.realpath(folder)
                write_bytes(target, data, root=home, private=private, atomic=atomic, _follow=False)
                return
        elif info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            if atomic:
                keep = stat.S_IMODE(info.st_mode)
                _replace(folder, name, folder_fd, data, private=private, mode=keep)
                return
            if _written_in_place(folder, name, folder_fd, data):
                return
        elif info is not None and not stat.S_ISREG(info.st_mode):
            if not walked and (stat.S_ISCHR(info.st_mode) or stat.S_ISFIFO(info.st_mode)):
                with open(os.path.join(folder, name), "wb") as out:  # /dev/null, as named
                    out.write(data)
                return
            if stat.S_ISDIR(info.st_mode):
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
            raise OwnFileRefused(os.fspath(path), "is not a regular file")
        _replace(folder, name, folder_fd, data, private=private)
    finally:
        if folder_fd is not None:
            os.close(folder_fd)


def _status(folder: str, name: str, folder_fd: Optional[int]) -> Optional[os.stat_result]:
    """What is at ``name``, without following a link; ``None`` when nothing is."""
    try:
        if folder_fd is not None:
            return os.lstat(name, dir_fd=folder_fd)
        return os.lstat(os.path.join(folder, name))
    except FileNotFoundError:
        return None


def _written_in_place(folder: str, name: str, folder_fd: Optional[int], data: bytes) -> bool:
    """Write over the regular file at ``name``, keeping its mode and owner; ``False`` when what
    the open met is not a regular file with one name (then the caller replaces it)."""
    flags = os.O_WRONLY | _NOFOLLOW | _NONBLOCK | _CLOEXEC | _BINARY
    try:
        if folder_fd is not None:
            fd = os.open(name, flags, dir_fd=folder_fd)
        else:
            fd = os.open(os.path.join(folder, name), flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):  # swapped for a link or a FIFO meanwhile
            return False
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        os.ftruncate(fd, 0)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        return True
    finally:
        os.close(fd)


def _temp_name(name: str) -> str:
    """A new name beside ``name``: at most its first 100 bytes, cut where a letter ends, so a
    name that fits the file system's limit (255 bytes on most) still fits with what is added."""
    stem = name
    while len(os.fsencode(stem)) > 100:
        stem = stem[:-1]
    return f".{stem}.{secrets.token_hex(6)}.tmp"


def _new_file(where: str, folder_fd: Optional[int], private: bool) -> int:
    """Make the new file ``where`` names (in the folder ``folder_fd`` holds, when given) and
    return its descriptor; ``O_CREAT | O_EXCL`` makes a new file and follows no link.

    A private file is owner-only. Any other gets the mode ``open()`` gives a new file, ``0o666``
    less the umask: it is made with ``os.open``'s own default, ``0o777`` less the umask, and the
    execute bits are taken off before anything is written. (A literal ``0o666`` here reads as
    world writable to a scanner that does not model the umask.)
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY
    if private:
        return os.open(where, flags, _PRIVATE, dir_fd=folder_fd)
    fd = os.open(where, flags, dir_fd=folder_fd)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IMODE(os.fstat(fd).st_mode) & 0o666)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):  # the error being raised is the one to report
            os.unlink(where, dir_fd=folder_fd)
        raise
    return fd


def _replace(
    folder: str,
    name: str,
    folder_fd: Optional[int],
    data: bytes,
    *,
    private: bool,
    mode: Optional[int] = None,
) -> None:
    """Write ``data`` to a new file beside ``name`` and rename it over the name; ``mode`` is the
    mode of the file it replaces, kept on the new one."""
    temp = _temp_name(name)
    # Made through the descriptor of the folder that was opened, as the rename below is, so a
    # folder swapped for a link meanwhile gets nothing.
    fd = _new_file(
        temp if folder_fd is not None else os.path.join(folder, temp), folder_fd, private
    )
    out = os.fdopen(fd, "wb")
    try:
        with out:
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), mode)  # the replaced file's own mode
            out.write(data)
        # rename(2) replaces the name, a link at it included, in one step.
        if folder_fd is not None:
            os.rename(temp, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
        else:
            os.replace(os.path.join(folder, temp), os.path.join(folder, name))
    except BaseException:
        with contextlib.suppress(OSError):  # the error being raised is the one to report
            if folder_fd is not None:
                os.unlink(temp, dir_fd=folder_fd)
            else:
                os.unlink(os.path.join(folder, temp))
        raise


def _link_kept_in(folder: str, name: str) -> Optional[str]:
    """Where a link at ``name`` leads, when that is a file in ``folder`` or below it; else
    ``None``: one that leads elsewhere, to a folder, or round in a loop, which the write
    replaces."""
    place = os.path.join(folder, name)
    home = os.path.realpath(folder)
    target = os.path.realpath(place)
    if (
        target == home
        or not _inside(target, home)
        or os.path.islink(target)  # a loop: realpath stops at a link
        or os.path.isdir(target)
    ):
        return None
    return target


def check_folder(path: PathLike, *, root: Optional[PathLike] = None) -> None:
    """Raise the :class:`OwnFileRefused` that :func:`make_folder` and :func:`write_bytes`
    raise for ``path`` when a folder on the way, below the root, is a link leading outside
    it. A path outside the root is the operator's.

    Nothing is made, so a command can refuse before it writes its first file, and a dry run
    can say what the write would refuse. A folder that is not made yet has no link below it.
    """
    base, folders, _, walked = _place(path, root)
    if not walked:
        return
    for depth in range(1, len(folders) + 1):
        where = os.path.join(base, *folders[:depth])
        if os.path.islink(where) or _is_junction(where):
            if not _inside(os.path.realpath(where), base):
                raise _leads_outside(where, base)
        elif not os.path.isdir(where):
            return  # missing, so made by the write, or not a folder, which the write reports


def resolve_inside(path: PathLike, *, root: Optional[PathLike] = None) -> str:
    """The file ``path`` names, for a command that edits it in place: its links followed
    while they stay inside the root, the link at its name included. A link on the way, or at
    the name, that leads outside the root raises :class:`OwnFileRefused`, as a write would. A
    path outside the root is the operator's, and is returned resolved."""
    base, folders, name, walked = _place(path, root)
    full = os.path.join(base, *folders, name)
    if not walked:
        return os.path.realpath(full)
    check_folder(path, root=root)
    target = os.path.realpath(full)
    if not _inside(target, base):
        raise _leads_outside(full, base)
    return target


def make_folder(path: PathLike, *, root: Optional[PathLike] = None) -> None:
    """Make the folder ``path`` goes in, reaching it as :func:`write_bytes` does.

    Below the root, a folder link that leads outside it raises :class:`OwnFileRefused` before
    anything is made where it leads; a path outside the root is the operator's, and its folders
    are made as written.
    """
    base, folders, _, walked = _place(path, root)
    if _DIR_FD:
        os.close(_open_folder(base, folders, walked))
    else:
        _folder_by_path(base, folders, walked)


def write_text(
    path: PathLike,
    text: str,
    *,
    encoding: str = "utf-8",
    root: Optional[PathLike] = None,
    private: bool = False,
    atomic: bool = False,
) -> None:
    """:func:`write_bytes` of ``text``, encoded."""
    write_bytes(path, text.encode(encoding), root=root, private=private, atomic=atomic)


def append_text(
    path: PathLike, text: str, *, encoding: str = "utf-8", root: Optional[PathLike] = None
) -> None:
    """Append ``text`` to the file at ``path``, made when missing.

    A name that is a link, or a file with a second hard link, raises :class:`OwnFileRefused`:
    a log is appended to only when it is forge's own. Folders are reached as by
    :func:`write_bytes`.
    """
    base, folders, name, walked = _place(path, root)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NOFOLLOW | _NONBLOCK | _CLOEXEC | _BINARY
    shown = os.path.join(base, *folders, name)
    try:
        if _DIR_FD:
            folder_fd = _open_folder(base, folders, walked)
            try:
                fd = os.open(name, flags, _PRIVATE, dir_fd=folder_fd)
            finally:
                os.close(folder_fd)
        else:
            final = os.path.join(_folder_by_path(base, folders, walked), name)
            if os.path.islink(final) or _is_junction(final):
                raise OwnFileRefused(final, "is a symbolic link: forge appends to its own files")
            fd = os.open(final, flags, _PRIVATE)
    except OSError as exc:
        if exc.errno == errno.ENXIO:  # a FIFO nobody reads
            raise OwnFileRefused(
                shown, "is not a regular file with one name: forge appends to its own files"
            ) from None
        if exc.errno == errno.ELOOP:  # O_NOFOLLOW met a link at the name
            raise OwnFileRefused(
                shown, "is a symbolic link: forge appends to its own files"
            ) from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OwnFileRefused(
                shown, "is not a regular file with one name: forge appends to its own files"
            )
        data = text.encode(encoding)
        while data:
            data = data[os.write(fd, data) :]
    finally:
        os.close(fd)
