# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Bundles and sealed releases the ``fluid apply RELEASE_DIR`` tests build.

``crafted`` writes a gzip tar entry by entry, so a test can put in it what ``fluid bundle``
never writes (a link, a device, a name that leaves the folder). ``real_bundle`` is the
bundle ``fluid bundle`` writes, made in process.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fluid_build.forge.core import bundle as bundle_mod

#: One entry: ``(name, kind, data)``; kind is ``file``, ``dir``, ``symlink``, ``hardlink``,
#: ``chr``, ``blk``, ``fifo`` (``data`` is the link target for the two links).
Entry = Tuple[str, str, Optional[bytes]]

_TYPES = {
    "file": tarfile.REGTYPE,
    "dir": tarfile.DIRTYPE,
    "symlink": tarfile.SYMTYPE,
    "hardlink": tarfile.LNKTYPE,
    "chr": tarfile.CHRTYPE,
    "blk": tarfile.BLKTYPE,
    "fifo": tarfile.FIFOTYPE,
}


def crafted(entries: Iterable[Entry]) -> bytes:
    """A gzip tar of ``entries``."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, kind, data in entries:
            info = tarfile.TarInfo(name)
            info.type = _TYPES[kind]
            info.mode = 0o644 if kind == "file" else 0o755
            if kind in ("symlink", "hardlink"):
                info.linkname = (data or b"").decode()
                tar.addfile(info)
            elif kind == "file":
                body = data or b""
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
            else:
                tar.addfile(info)
    return gzip.compress(raw.getvalue(), mtime=0)


def with_manifest(files: Dict[str, bytes], extra: Iterable[Entry] = ()) -> bytes:
    """A bundle of ``files`` with a MANIFEST, as written for them, plus ``extra`` entries."""
    manifest = bundle_mod.build_manifest(dict(files))
    entries: List[Entry] = [(n, "file", d) for n, d in sorted(files.items())]
    entries.append(("MANIFEST.json", "file", json.dumps(manifest).encode()))
    entries.extend(extra)
    return crafted(entries)


def real_bundle(
    out: Path, contract: Dict[str, Any], dbt_projects: Optional[Dict[str, Dict[str, bytes]]] = None
) -> str:
    """``fluid bundle``'s bundle of ``contract`` at ``out``; returns its Merkle root."""
    return bundle_mod.build_bundle_tgz(
        contract, out, contract_id=str(contract.get("id", "")), dbt_projects=dbt_projects
    )


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def claiming(name: str, size: int, body: bytes = b"") -> bytes:
    """A gzip tar whose one header says ``name`` holds ``size`` bytes, though ``body`` is all
    the archive carries: a header that lies about its size."""
    info = tarfile.TarInfo(name)
    info.size = size
    return gzip.compress(info.tobuf(tarfile.PAX_FORMAT) + body, mtime=0)
