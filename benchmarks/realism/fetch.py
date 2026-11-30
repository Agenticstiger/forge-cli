# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Fetch an archive by URL and sha256, then read named members out of it.

The archive is downloaded to a temporary file in the cache and kept only when its sha256 is the
manifest's (the pattern of pooch's ``known_hash``, BSD-3-Clause). The download goes through
forge's SSRF-guarded client: https only, every address public, no redirect followed, at most
the manifest's ``maxBytes``. A cached copy is hashed again before every use.

Members are read by the exact names the manifest gives, never by extracting the archive: no
path from inside an archive is ever used on disk, an entry that is a directory, a link, an
encrypted entry or a duplicated name is refused, and every read is bounded by the bytes it
actually yields, not by the size the entry's header claims.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

from benchmarks.realism.manifest import FileSpec, TableSpec

CHUNK = 1 << 16


class FetchError(RuntimeError):
    """An archive or member that failed its check; nothing of it is kept."""


def archive_path(cache: Path, table: TableSpec) -> Path:
    return Path(cache) / f"{table.archive_sha256}.archive"


def sha256_file(path: Path, max_bytes: int) -> str:
    digest = hashlib.sha256()
    total = 0
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise FetchError(f"{Path(path).name}: more than {max_bytes} bytes")
            digest.update(chunk)
    return digest.hexdigest()


def _client(timeout: float) -> Any:
    from fluid_build.util.safe_http import safe_httpx_client

    return safe_httpx_client(require_https=True, follow_redirects=False, timeout=timeout)


def fetch(
    table: TableSpec,
    cache: Path,
    *,
    client: Optional[Callable[[], Any]] = None,
    timeout: float = 120.0,
) -> Path:
    """The verified archive of ``table`` in ``cache``, downloaded when no good copy is there."""
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = archive_path(cache, table)
    if target.is_symlink():
        raise FetchError(f"{table.name}: the cached archive is a link")
    if target.exists():
        if sha256_file(target, table.archive_max_bytes) == table.archive_sha256:
            return target
        target.unlink()
    make = client or (lambda: _client(timeout))
    descriptor, temporary = tempfile.mkstemp(dir=cache, prefix=".fetch-", suffix=".part")
    try:
        digest = hashlib.sha256()
        total = 0
        with os.fdopen(descriptor, "wb") as out:
            try:
                with make() as session, session.stream("GET", table.url) as response:
                    if response.status_code != 200:
                        raise FetchError(
                            f"{table.name}: the archive URL answered {response.status_code}"
                        )
                    for chunk in response.iter_bytes(CHUNK):
                        total += len(chunk)
                        if total > table.archive_max_bytes:
                            raise FetchError(
                                f"{table.name}: the archive is over {table.archive_max_bytes} bytes"
                            )
                        digest.update(chunk)
                        out.write(chunk)
            except FetchError:
                raise
            except Exception as error:  # the guard's refusals and transport errors alike
                raise FetchError(f"{table.name}: fetch failed ({type(error).__name__})") from None
        got = digest.hexdigest()
        if got != table.archive_sha256:
            raise FetchError(
                f"{table.name}: the archive's sha256 is {got}, the manifest pins "
                f"{table.archive_sha256}; nothing was kept"
            )
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


def _entry(archive: zipfile.ZipFile, name: str, max_bytes: int, where: str) -> bytes:
    found = [info for info in archive.infolist() if info.filename == name]
    if not found:
        raise FetchError(f"{where}: no member {name!r}")
    if len(found) > 1:
        raise FetchError(f"{where}: the member {name!r} appears {len(found)} times")
    info = found[0]
    if info.is_dir():
        raise FetchError(f"{where}: {name!r} is a directory")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise FetchError(f"{where}: {name!r} is a link")
    if info.flag_bits & 0x1:
        raise FetchError(f"{where}: {name!r} is encrypted")
    if info.file_size > max_bytes:
        raise FetchError(f"{where}: {name!r} claims more than {max_bytes} bytes")
    out = bytearray()
    with archive.open(info) as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            out += chunk
            if len(out) > max_bytes:
                raise FetchError(f"{where}: {name!r} holds more than {max_bytes} bytes")
    return bytes(out)


def _gunzip(data: bytes, max_bytes: int, where: str) -> bytes:
    out = bytearray()
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as handle:
            while True:
                chunk = handle.read(CHUNK)
                if not chunk:
                    break
                out += chunk
                if len(out) > max_bytes:
                    raise FetchError(f"{where}: more than {max_bytes} bytes after gzip")
    except (OSError, EOFError) as error:
        raise FetchError(f"{where}: not a gzip stream ({type(error).__name__})") from None
    return bytes(out)


def read_member(archive: Path, spec: FileSpec, table: str) -> bytes:
    """The bytes of one member, through any nested archive, checked against the manifest."""
    where = f"{table}/files/{spec.key}"
    try:
        with zipfile.ZipFile(archive) as outer:
            data = _entry(outer, spec.path[0], spec.max_bytes, where)
        for name in spec.path[1:]:
            with zipfile.ZipFile(io.BytesIO(data)) as inner:
                data = _entry(inner, name, spec.max_bytes, where)
    except zipfile.BadZipFile as error:
        raise FetchError(f"{where}: not a readable archive ({error})") from None
    got = hashlib.sha256(data).hexdigest()
    if got != spec.sha256:
        raise FetchError(f"{where}: sha256 {got}, the manifest pins {spec.sha256}")
    if spec.format == "csv.gz":
        data = _gunzip(data, spec.max_bytes, where)
        if spec.gunzipped_sha256 is not None:
            got = hashlib.sha256(data).hexdigest()
            if got != spec.gunzipped_sha256:
                raise FetchError(
                    f"{where}: sha256 after gzip {got}, the manifest pins {spec.gunzipped_sha256}"
                )
    return data
