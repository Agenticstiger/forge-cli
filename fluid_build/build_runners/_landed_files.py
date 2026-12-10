# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The digest of a file a run landed, kept in its run record and read back by ``fluid verify``.

A ``scale``, ``shift`` or ``permute`` rule leaves no shape in the data, so a masked file and a copy
of its source read alike. The run record says the rule was applied; this digest says which file
that is. ``fluid verify`` accepts the record as evidence only for a file whose SHA-256 and size it
holds, so a record that outlives a replaced file proves nothing, and only if this machine wrote it
(the record carries this machine's check, ``fluid_build.util.record_trust``), so a record that came
with the project's files proves nothing either.

The pattern is the subject of an in-toto statement (a name and a SHA-256 that the verifier
recomputes from the file it holds). It is local evidence, not a signed attestation for others: it
detects a file that was never masked or was replaced after landing, and a record this machine did
not write, and it does not stop someone who holds this machine's key.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

PathLike = Union[str, Path]

_CHUNK = 1 << 20


def file_digest(path: PathLike) -> Optional[Dict[str, Any]]:
    """``{"sha256", "bytes"}`` of the regular file at ``path``; ``None`` when it is not one."""
    target = Path(path)
    try:
        if not target.is_file():
            return None
        digest = hashlib.sha256()
        size = 0
        with target.open("rb") as handle:
            while True:
                chunk = handle.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
    except OSError:
        return None
    return {"sha256": digest.hexdigest(), "bytes": size}


def landed_files(destinations: Mapping[str, str], workdir: PathLike) -> Dict[str, Dict[str, Any]]:
    """``facets.landed.files``: for each stream that landed in a local regular file, its
    destination as the record keeps it, and the file's digest and size.

    A remote destination (``s3://...``) and a directory are left out: the verifier has no file to
    recompute a digest from, so a rule on them stays unchecked.
    """
    root = Path(workdir)
    files: Dict[str, Dict[str, Any]] = {}
    for stream, destination in destinations.items():
        if "://" in destination:
            continue
        path = Path(destination)
        found = file_digest(path if path.is_absolute() else root / path)
        if found is not None:
            files[stream] = {"path": destination, **found}
    return files
