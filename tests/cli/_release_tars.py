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
    out: Path,
    contract: Dict[str, Any],
    dbt_projects: Optional[Dict[str, Dict[str, bytes]]] = None,
    source: Optional[Dict[str, Any]] = None,
) -> str:
    """``fluid bundle``'s bundle of ``contract`` at ``out``; returns its Merkle root. ``source``
    is the MANIFEST ``source`` block (the environment it was built for)."""
    return bundle_mod.build_bundle_tgz(
        contract,
        out,
        contract_id=str(contract.get("id", "")),
        dbt_projects=dbt_projects,
        source=source,
    )


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def claiming(name: str, size: int, body: bytes = b"") -> bytes:
    """A gzip tar whose one header says ``name`` holds ``size`` bytes, though ``body`` is all
    the archive carries: a header that lies about its size."""
    info = tarfile.TarInfo(name)
    info.size = size
    return gzip.compress(info.tobuf(tarfile.PAX_FORMAT) + body, mtime=0)


def seal(
    directory: Path,
    contract: Dict[str, Any],
    *,
    projects: Optional[Dict[str, Dict[str, bytes]]] = None,
    bundle_bytes: Optional[bytes] = None,
    environment: str = "dev",
    forge_version: Optional[str] = None,
    plan_fields: Optional[Dict[str, Any]] = None,
    bundle_source: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """A sealed ``fluid-release/1`` folder at ``directory``: the bundle (``bundle_bytes`` as
    given, else ``fluid bundle``'s of ``contract`` and ``projects``), a plan bound to it, the
    artifacts MANIFEST, and the index that pins them, as ``fluid ship --release-dir`` writes
    them. ``plan_fields`` are set in the plan before its digest is computed. Returns the index."""
    import fluid_build
    from fluid_build.cli import _ship_release as ship_release
    from fluid_build.forge.core.plan_digest import (
        TEXT_DIGEST_FIELD,
        _text_as_written,
        compute_plan_digest,
    )
    from fluid_build.util import release_record

    directory.mkdir(parents=True)
    bundle = directory / "bundle.tgz"
    if bundle_bytes is None:
        real_bundle(bundle, contract, projects, bundle_source)
    else:
        bundle.write_bytes(bundle_bytes)
    with tarfile.open(bundle, mode="r:gz") as tar:
        member = tar.extractfile("MANIFEST.json")
        assert member is not None
        manifest_digest = json.loads(member.read())["digest"]
    plan: Dict[str, Any] = {
        "format_version": "0.7.5",
        "contract": contract,
        "contract_metadata": {"env": environment, "id": contract.get("id")},
        "actions": [],
        "mode": "amend",
        "bindingMode": "bound",
        "bundleDigest": manifest_digest,
        "packetDigest": sha(bundle.read_bytes()),
    }
    trees = bundle_mod.read_bundle_dbt_trees(bundle)
    if trees:
        plan["dbtProjects"] = {
            build_id: {
                "digest": bundle_mod.merkle_root(files),
                "files": dict(sorted(files.items())),
            }
            for build_id, files in sorted(trees.items())
        }
    plan.update(plan_fields or {})
    place, text_digest = _text_as_written(plan)
    if place is not None:
        plan[TEXT_DIGEST_FIELD] = text_digest
    plan["planDigest"] = compute_plan_digest(plan)
    (directory / "plan.json").write_text(json.dumps(plan, indent=2, sort_keys=True))
    artifacts = {"digest": bundle_mod.merkle_root({}), "files": {}}
    (directory / "artifacts").mkdir()
    (directory / "artifacts" / "MANIFEST.json").write_text(json.dumps(artifacts))
    identity: Dict[str, Any] = {
        "product_id": contract.get("id"),
        "environment": environment,
        "fluid_version": "0.7.5",
        "forge_version": forge_version or fluid_build.__version__,
        "emit": [],
        "required_artifacts": [],
        "bundle": {"manifest_digest": manifest_digest, "sha256": sha(bundle.read_bytes())},
        "artifacts": {"manifest_digest": artifacts["digest"]},
        "plan": {"bundle_digest": manifest_digest, "plan_digest": plan["planDigest"]},
    }
    index = {
        "schema": release_record.RELEASE_SCHEMA,
        "identity": identity,
        "identity_digest": release_record.identity_digest(identity),
        "code_digest": release_record.code_digest(identity),
        "gates": [],
        "files": ship_release._files(directory),
        "provenance": {"run_id": "run-1", "finished_at": "2026-12-10T10:00:00Z"},
    }
    (directory / "release.json").write_text(
        json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return index
