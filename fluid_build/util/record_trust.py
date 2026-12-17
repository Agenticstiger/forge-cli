# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A run record counts as evidence only if this machine wrote it.

A record that sits in a project's folder can be edited, copied from another project or
committed with the code, so reading it back is not proof that an apply on this machine wrote
it. :func:`sign` adds a ``trust`` field: an HMAC-SHA256 over the record's canonical JSON, keyed
by a random key kept in an owner-only folder of the user's own state area (``trust`` beside
``store`` under :func:`fluid_build.paths.user_home`). :func:`is_trusted` recomputes it.

The key is made on the first :func:`sign`, never by :func:`is_trusted`, and never leaves its
folder. On POSIX a folder or key file that is a link, belongs to another account or can be
reached by group or others is refused. Nothing here names a value of a record or of the key.

A record without a valid field is not an error: it is a record this machine did not write
(another machine's, an older release's, one that was edited), and the caller decides what
that means.

The check shows who wrote a record, not which of this machine's records is the latest: a
record it signed earlier can be put back. :func:`remember_latest` and :func:`latest` keep, for
a scope the caller names, the highest record id this machine has signed (itself signed, in the
same folder), so a caller can tell a record that is older than the latest one.

Not checked on Windows: that the folder named by ``FLUID_USER_HOME`` (or the profile) cannot be
written by other local users. The uid and mode checks are POSIX only.

Standard library only, imported where it is used.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import time
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

LOG = logging.getLogger(__name__)

FIELD = "trust"
BOUND = "bound"
ALGORITHM = "hmac-sha256"
_FOLDER = "trust"
_KEY_FILE = "record.key"
_KEY_BYTES = 32
_MARK_BYTES = 4096
_MARK_KIND = "latest-mark"  # in the signed body, so a mark can never pass for a record
_LOCK_WAIT = 2.0  # seconds to wait for another writer of the same mark
_LOCK_STALE = 30.0  # a lock file older than this is a dead writer's
_MAC = re.compile(r"^[0-9a-f]{64}\Z")

_warned_unsigned = False


class RecordTrustError(Exception):
    """The key folder or key file cannot be trusted; the message names the path, no content."""


def _key_folder() -> Path:
    from fluid_build.paths import user_store_dir

    return user_store_dir().parent / _FOLDER


def _refuse(path: Path, why: str) -> RecordTrustError:
    return RecordTrustError(
        f"{path} {why}, so the check that a run record was written by this machine cannot be "
        "made. Fix or remove it"
    )


def _check(path: Path, info: os.stat_result, *, folder: bool) -> None:
    """Refuse a link, the wrong kind of file, another account's and a group or world one."""
    if stat.S_ISLNK(info.st_mode):
        raise _refuse(path, "is a link")
    if not (stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode)):
        raise _refuse(path, "is not a folder" if folder else "is not a regular file")
    if os.name == "nt":
        return
    if info.st_uid != os.getuid():
        raise _refuse(path, "belongs to another account")
    if info.st_mode & 0o077:
        need = "0700" if folder else "0600"
        raise _refuse(path, f"can be reached by other accounts (it must be {need})")


def _checked_folder(*, create: bool) -> Optional[Path]:
    """The key folder, checked; ``None`` when it is absent and ``create`` is false."""
    folder = _key_folder()
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        if not create:
            return None
        folder.parent.mkdir(parents=True, exist_ok=True)
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = os.lstat(folder)
    _check(folder, info, folder=True)
    return folder


def _read_key(folder: Path) -> Optional[bytes]:
    """The checked key, or ``None`` when there is none or it is not a whole key."""
    path = folder / _KEY_FILE
    try:
        fd = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
    except FileNotFoundError:
        return None
    except OSError:
        raise _refuse(path, "could not be opened") from None
    with os.fdopen(fd, "rb") as handle:
        _check(path, os.fstat(handle.fileno()), folder=False)
        key = handle.read(_KEY_BYTES + 1)
    return key if len(key) == _KEY_BYTES else None


def _make_key(folder: Path) -> bytes:
    """Create the key if no one has; the file appears whole or not at all, never replaced."""
    final = folder / _KEY_FILE
    temp = folder / f".{_KEY_FILE}.{secrets.token_hex(8)}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(_KEY_BYTES))
        try:
            os.link(temp, final)  # fails if a key is there, so a racing maker's key wins
        except FileExistsError:
            pass
    finally:
        temp.unlink(missing_ok=True)
    stored = _read_key(folder)
    if stored is None:
        raise _refuse(final, "does not hold a whole key")
    return stored


def _mac(key: bytes, record: Mapping[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != FIELD}
    text = json.dumps(body, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hmac.new(key, text.encode("ascii"), hashlib.sha256).hexdigest()


def sign(record: Mapping[str, Any]) -> dict[str, Any]:
    """The record with a ``trust`` field from this machine's key; the key is made if need be.

    A key that cannot be made (a read-only home) gives the record back unsigned and logs one
    warning: such a record is not trusted later, which is the safe side. A key folder or file
    that cannot be trusted raises :class:`RecordTrustError`.
    """
    global _warned_unsigned
    body = {k: v for k, v in record.items() if k != FIELD}
    try:
        folder = _checked_folder(create=True)
        assert folder is not None
        key = _read_key(folder) or _make_key(folder)
    except OSError as exc:
        if not _warned_unsigned:
            _warned_unsigned = True
            LOG.warning(
                "No key for run records could be kept (%s); records written now are not "
                "trusted as written by this machine",
                type(exc).__name__,
            )
        return body
    return {**body, FIELD: {"alg": ALGORITHM, "mac": _mac(key, body)}}


def bind(record: Mapping[str, Any], product_id: str, build_id: str) -> dict[str, Any]:
    """The record with a ``bound`` field naming the product and build it was written for.

    Meant to be called before :func:`sign`, so the check covers it: a record copied into the
    folder of another product or build then names the wrong one.
    """
    return {**record, BOUND: {"product_id": product_id, "build_id": build_id}}


def is_bound_to(record: Any, product_id: str, build_id: str) -> bool:
    """True only if the record's ``bound`` field names exactly this product and build."""
    if not isinstance(record, Mapping):
        return False
    bound = record.get(BOUND)
    return (
        isinstance(bound, Mapping)
        and bound.get("product_id") == product_id
        and bound.get("build_id") == build_id
    )


def is_trusted_for(record: Any, product_id: str, build_id: str) -> bool:
    """:func:`is_trusted`, and the record is bound to this product and build."""
    return is_bound_to(record, product_id, build_id) and is_trusted(record)


def is_trusted(record: Any) -> bool:
    """True only if ``record`` carries the MAC this machine's key gives for its content.

    Never creates the key. A missing key, a missing or malformed field, an unsafe key folder
    and a mismatch are all False.
    """
    if not isinstance(record, Mapping):
        return False
    field = record.get(FIELD)
    if not isinstance(field, Mapping) or field.get("alg") != ALGORITHM:
        return False
    mac = field.get("mac")
    if not isinstance(mac, str) or not _MAC.match(mac):
        return False
    try:
        folder = _checked_folder(create=False)
        key = _read_key(folder) if folder is not None else None
        if key is None:
            return False
        return hmac.compare_digest(mac, _mac(key, record))
    except (OSError, RecordTrustError, TypeError, ValueError, RecursionError) as exc:
        LOG.warning("A run record could not be checked (%s)", type(exc).__name__)
        return False


def _mark_path(folder: Path, scope: str) -> Path:
    return folder / f"latest-{hashlib.sha256(scope.encode('utf-8')).hexdigest()[:32]}.json"


def latest(scope: str) -> Optional[str]:
    """The highest record id this machine has signed for ``scope``, or ``None``.

    ``None`` means no history was kept here (a first use, a fresh machine, a mark that is not
    this machine's or is damaged): it says nothing about older records. Never creates anything.
    """
    try:
        folder = _checked_folder(create=False)
        if folder is None:
            return None
        path = _mark_path(folder, scope)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as handle:
            _check(path, os.fstat(handle.fileno()), folder=False)
            document = json.loads(handle.read(_MARK_BYTES + 1)[:_MARK_BYTES])
    except (OSError, RecordTrustError, ValueError, RecursionError) as exc:
        LOG.warning("The latest-record mark could not be read (%s)", type(exc).__name__)
        return None
    run_id = document.get("run_id") if isinstance(document, Mapping) else None
    if not is_trusted(document) or not isinstance(run_id, str):
        return None
    if document.get("scope") != scope or document.get("kind") != _MARK_KIND:
        return None
    return run_id


@contextlib.contextmanager
def _locked(folder: Path, name: str) -> Iterator[bool]:
    """Hold ``.<name>.lock`` in the folder (made with O_EXCL) for the block; False if it was not got.

    Two checkouts of one contract on one machine share a mark, so the read, the comparison and
    the replacement of it are one step. A lock file left by a dead writer is taken over.
    """
    lock = folder / f".{name}.lock"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    deadline = time.monotonic() + _LOCK_WAIT
    while True:
        try:
            os.close(os.open(lock, flags, 0o600))
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                age = time.time() - lock.stat().st_mtime
                # Older than a live writer ever is, or dated in the future (the clock went back)
                if age > _LOCK_STALE or age < -_LOCK_WAIT:
                    lock.unlink(missing_ok=True)
                    continue
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.02)
    try:
        yield True
    finally:
        with contextlib.suppress(OSError):
            lock.unlink(missing_ok=True)


def remember_latest(scope: str, run_id: str) -> bool:
    """Keep ``run_id`` as the latest this machine signed for ``scope``, if it is higher.

    The mark is signed like a record and replaced whole (a temporary file, then a rename), at
    mode 0600 in the key's folder, under a lock file so that two writers cannot lose the higher
    id. Returns ``False`` when no key can be kept here or the lock was not got; a folder or key
    that cannot be trusted raises :class:`RecordTrustError`.
    """
    document = sign({"kind": _MARK_KIND, "scope": scope, "run_id": run_id})
    if FIELD not in document:
        return False
    folder = _checked_folder(create=True)
    assert folder is not None
    path = _mark_path(folder, scope)
    with _locked(folder, path.name) as held:
        if not held:
            return False
        current = latest(scope)
        if current is not None and run_id <= current:
            return True
        temp = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temp, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(json.dumps(document, sort_keys=True).encode("ascii"))
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return True


def can_keep() -> bool:
    """True if this machine can sign now and keep a mark: the key is there (made if need be)
    and a file can be written and removed in its folder (a read-only home or a full disk is not).

    Meant to be asked before anything is changed. A folder or key that cannot be trusted raises
    :class:`RecordTrustError`.
    """
    if FIELD not in sign({}):
        return False
    folder = _checked_folder(create=True)
    assert folder is not None
    probe = folder / f".probe.{secrets.token_hex(8)}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(probe, flags, 0o600)
        try:
            os.write(fd, b"x")
        finally:
            os.close(fd)
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            probe.unlink(missing_ok=True)
    return True
