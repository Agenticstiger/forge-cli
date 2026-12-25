# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Deterministic tgz bundle builder — 11-stage-pipeline stage 1 output.

Produces a content-addressable ``.tgz`` that every downstream stage
re-verifies before reading a byte. Two guarantees:

1. **Byte-identical reproducibility.** Building the same resolved contract
   twice on the same commit produces identical tgz bytes (tar headers
   normalized, file contents canonicalized, entries sorted).

2. **Fragment-level integrity.** Inline SQL / OpenAPI in the contract is
   extracted into ``sources/<kind>/<name>`` files and replaced with a
   ``{"$source": "sources/..."}`` sentinel in ``contract.resolved.{yaml,json}``.
   Each extracted file gets its own SHA-256 in ``MANIFEST.json``, and the
   MANIFEST carries a merkle root over all files. Tamper any byte →
   :func:`validate_manifest` raises.

3. **The dbt code a build runs.** The dbt project of each build that runs
   one from disk is packed byte for byte under ``sources/dbt/<build id>/``
   (the files dbt reads: ``build_runners/dbt/project_files.py``), so the
   merkle root covers it, ``fluid plan`` binds it (``dbtProjects``) and
   ``fluid apply`` refuses a checkout whose files differ.

Layout inside the tgz::

    bundle.tgz
    ├── MANIFEST.json              # SHA-256 per file + merkle root
    ├── contract.resolved.yaml     # $source pointers, not inline content
    ├── contract.resolved.json
    └── sources/
        ├── sql/{builds_N__id}.sql, {exposes_N__id}__view.sql
        ├── openapi/{exposes_N__id}.yaml
        └── dbt/{build id}/dbt_project.yml, models/..., macros/..., ...

Design decisions — see plan Part 5 Phase 2 and Part 8 (D1, D2, D5, D6).
"""

from __future__ import annotations

import contextlib
import copy
import functools
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
import unicodedata
from importlib import import_module
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import yaml

# ``$source`` is the sentinel that replaces inline SQL/OpenAPI content after
# extraction. Distinct from ``$ref`` (unresolved-external-pointer): stage-2
# validate must NOT re-resolve ``$source`` against the filesystem — the
# target lives inside the bundle.
SOURCE_SENTINEL: str = "$source"

# Epoch for deterministic tar headers. ``SOURCE_DATE_EPOCH`` (a widely-used
# reproducible-builds convention) wins if set; otherwise 0.
_DEFAULT_MTIME: int = int(os.environ.get("SOURCE_DATE_EPOCH", "0"))

# Canonical file mode for entries inside the tgz. 0o644 for files, 0o755 for
# dirs. Hard-coded so the caller's umask doesn't bleed into the archive.
_FILE_MODE: int = 0o644
_DIR_MODE: int = 0o755

#: Where a bundle carries the compute policy (``fluid.compute.yaml``) its release was made with.
COMPUTE_POLICY_MEMBER: str = "sources/compute/fluid.compute.yaml"

# MANIFEST.json version. Bump when the on-disk format changes in a
# backwards-incompatible way (adding fields is fine at the same version).
MANIFEST_VERSION: str = "1.0"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_fragments(
    contract: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """Walk a resolved contract and extract inline SQL/OpenAPI into ``sources/``.

    Returns ``(rewritten_contract, sources)`` where ``sources`` maps a bundle-
    relative path (``sources/sql/builds_0__orders.sql``) to the file's raw
    bytes. The contract tree is deep-copied so the caller's input is never
    mutated.

    Extraction rules (every case is array-indexed to prevent collisions):

    * ``builds[N].embeddedLogicPattern.sql`` (string) → ``sources/sql/builds_N__{id}.sql``
    * ``exposes[N].view.sql`` (string) → ``sources/sql/exposes_N__{id}__view.sql``
    * ``exposes[N].openapi`` (dict OR string) → ``sources/openapi/exposes_N__{id}.yaml``

    ``exposes[N].openapiRef`` is NOT extracted here — it's an external-pointer
    field and resolution happens during the ``$ref`` pass before this
    function is called. If the author wants the referenced OpenAPI inside
    the bundle, they can inline it via ``exposes[N].openapi`` (new additive
    schema field).

    The inline content is replaced with ``{"$source": "<bundle-path>"}``
    so the resolved contract carries a stable internal pointer.
    """
    rewritten = copy.deepcopy(contract)
    sources: Dict[str, bytes] = {}

    # ── builds[N].embeddedLogicPattern.sql ──────────────────────────────
    builds = rewritten.get("builds")
    if isinstance(builds, list):
        for idx, build in enumerate(builds):
            if not isinstance(build, dict):
                continue
            pattern = build.get("embeddedLogicPattern")
            if not isinstance(pattern, dict):
                continue
            sql = pattern.get("sql")
            if not isinstance(sql, str):
                continue

            build_id = _slug(build.get("id") or f"build{idx}")
            path = f"sources/sql/builds_{idx}__{build_id}.sql"
            if path in sources:
                raise ValueError(
                    f"fragment-extraction collision: two builds produced "
                    f"the same source path {path!r}. Rename one of the "
                    f"conflicting build ids."
                )
            sources[path] = _canonicalize_sql(sql)
            pattern["sql"] = {SOURCE_SENTINEL: path}

    # ── exposes[N].view.sql + exposes[N].openapi ────────────────────────
    exposes = rewritten.get("exposes")
    if isinstance(exposes, list):
        for idx, expose in enumerate(exposes):
            if not isinstance(expose, dict):
                continue
            expose_id = _slug(expose.get("id") or expose.get("name") or f"expose{idx}")

            # view.sql
            view = expose.get("view")
            if isinstance(view, dict):
                sql = view.get("sql")
                if isinstance(sql, str):
                    path = f"sources/sql/exposes_{idx}__{expose_id}__view.sql"
                    if path in sources:
                        raise ValueError(f"fragment-extraction collision on {path!r}")
                    sources[path] = _canonicalize_sql(sql)
                    view["sql"] = {SOURCE_SENTINEL: path}

            # openapi (inline dict or string)
            openapi = expose.get("openapi")
            if isinstance(openapi, (dict, str)):
                path = f"sources/openapi/exposes_{idx}__{expose_id}.yaml"
                if path in sources:
                    raise ValueError(f"fragment-extraction collision on {path!r}")
                if isinstance(openapi, dict):
                    sources[path] = _canonicalize_yaml(openapi)
                else:  # string — assume YAML or JSON already in serialised form
                    sources[path] = _canonicalize_text(openapi)
                expose["openapi"] = {SOURCE_SENTINEL: path}

    return rewritten, sources


def build_manifest(
    files: Dict[str, bytes],
    *,
    contract_id: str = "",
    generator: str = "fluid bundle",
    source: Optional[Mapping[str, Any]] = None,
    attribution: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute ``MANIFEST.json`` contents for a set of files.

    ``files`` maps bundle-relative paths to raw bytes. Returns a dict ready
    to be json-serialised. The merkle root is SHA-256 over the sorted
    ``"<path>:<hash>\\n"`` sequence — simple, deterministic, easy to
    reproduce with shell tools (``sha256sum | sort | sha256sum``).

    ``source`` (optional) is the MANIFEST ``source`` block: which environment
    overlay was applied and the overlay warnings its merge raised. It must hold
    no path: :func:`build_bundle_tgz` takes the paths of the record
    :func:`make_bundle_source` builds (:data:`PROVENANCE_KEYS`) out before it
    calls this, and writes them to the provenance file beside the bundle. It is
    metadata about the bundle, not bundle content, so it is deliberately
    OUTSIDE the merkle root — the digest still identifies the resolved contract
    alone.

    ``attribution`` (optional) is the cost-attribution block
    (:func:`fluid_build.attribution.block.build_attribution_block`): the keys every billable
    resource carries and which resources cannot carry them. Like ``source`` it is derived
    from the contract and sits outside the merkle root, so adding it moves no digest.
    """
    per_file: Dict[str, str] = {}
    for path in sorted(files.keys()):
        per_file[path] = "sha256:" + hashlib.sha256(files[path]).hexdigest()

    manifest: Dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "generator": generator,
        "contractId": contract_id,
        "files": per_file,
        "digest": merkle_root(per_file),
    }
    if source is not None:
        manifest["source"] = dict(source)
    if attribution is not None:
        manifest["attribution"] = dict(attribution)
    return manifest


def merkle_root(per_file: Mapping[str, str]) -> str:
    """SHA-256 over the sorted ``"<path>:<sha256:hex>\\n"`` lines of ``per_file``.

    The one definition of the root a MANIFEST carries, also used for the digest
    of one dbt project's files (``dbtProjects`` in a plan), with paths relative
    to that project.
    """
    merkle_input = "".join(f"{path}:{per_file[path]}\n" for path in sorted(per_file))
    return "sha256:" + hashlib.sha256(merkle_input.encode("utf-8")).hexdigest()


def write_tgz(out_path: Path, files: Dict[str, bytes]) -> None:
    """Write a deterministic gzipped tar of ``files`` (path to bytes) to ``out_path``.

    Header normalization applied to every entry (:func:`write_tgz_stream`):

    * ``mtime`` = ``SOURCE_DATE_EPOCH`` env var or 0
    * ``uid`` = ``gid`` = 0; ``uname`` = ``gname`` = ``""``
    * mode = 0o644 for files, 0o755 for dirs
    * entries added in sorted path order

    gzip header is also normalized — ``mtime=0`` and no ``FNAME``/``FCOMMENT``
    — so the outer compressed bytes are reproducible, not just the tar
    payload. Two calls with the same ``files`` dict produce byte-identical
    output.
    """
    # Compress in memory first, then write to disk. This keeps gzip from
    # reading ``out_path`` basename off the file handle and stamping it into
    # the FNAME header field — that's the #1 source of accidental
    # non-determinism across two bundle calls that differ only in output
    # path. ``filename=""`` makes gzip clear the FNAME flag entirely.
    gz_buf = io.BytesIO()
    write_tgz_stream(
        gz_buf,
        ((path, len(data), functools.partial(io.BytesIO, data)) for path, data in files.items()),
    )
    from fluid_build.util.own_files import write_bytes

    # Written where it is named, never through a link (util/own_files makes its folders).
    write_bytes(out_path, gz_buf.getvalue())


def write_tgz_stream(
    out: BinaryIO, entries: Iterable[Tuple[str, int, Callable[[], BinaryIO]]]
) -> None:
    """Write a deterministic gzipped tar to ``out``, one entry at a time: each entry is a
    path, its size and an opener for its bytes, read in chunks, so an entry of several GiB is
    never held in memory. The rules of :func:`write_tgz`: sorted paths, each parent directory
    first, fixed mtime, owner 0 and no owner names, 0o644 and 0o755, USTAR headers, and a gzip
    header with mtime 0 and no file name (the rules the Reproducible Builds project gives for
    archives). Raises ``ValueError`` for a path a USTAR header cannot hold, and
    :class:`~fluid_build.util.inside_only.InsideOnlyRefused` (a ``ValueError``) for an entry that
    is an inside-only review file, before anything is written."""
    from fluid_build.util import inside_only

    ordered = sorted(entries, key=lambda entry: entry[0])
    for path, size, opener in ordered:
        inside_only.check_entry(path, size, opener)
    with gzip.GzipFile(filename="", fileobj=out, mode="wb", compresslevel=6, mtime=0) as gz:
        # The tar goes through the gzip stream it is written to: tarfile.open(mode="w:gz")
        # would stamp the current time into the gzip header.
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            # Track parent dirs we've emitted so we don't duplicate. Sorted file
            # order guarantees parent directory emission precedes children.
            emitted_dirs: set = set()
            for path, size, opener in ordered:
                parts = path.split("/")
                for i in range(1, len(parts)):
                    dir_path = "/".join(parts[:i])
                    if dir_path and dir_path not in emitted_dirs:
                        emitted_dirs.add(dir_path)
                        info = tarfile.TarInfo(name=dir_path)
                        info.type = tarfile.DIRTYPE
                        info.mode = _DIR_MODE
                        info.mtime = _DEFAULT_MTIME
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        tar.addfile(info)
                info = tarfile.TarInfo(name=path)
                info.size = size
                info.mode = _FILE_MODE
                info.mtime = _DEFAULT_MTIME
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                with opener() as body:
                    tar.addfile(info, body)


# Bundles are caller-supplied (federation, marketplace, CI artifact
# mirrors), so ``validate_manifest`` runs against untrusted bytes BEFORE
# the SHA-256 gate can reject them. Cap per-member and per-archive reads
# so a decompression-bomb tar cannot OOM the process first.
MAX_BUNDLE_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB per file
MAX_BUNDLE_MEMBERS = 10_000


def read_tar_member_bounded(
    tar: tarfile.TarFile, path: str, *, cap: int = MAX_BUNDLE_MEMBER_BYTES
) -> bytes:
    """Read a single tar member, refusing to buffer more than ``cap`` bytes.

    ``tarfile`` reports a member's *declared* size, which an attacker
    controls — so read ``cap + 1`` bytes and raise if the member is at or
    over the cap rather than trusting the header.
    """
    fh = tar.extractfile(path)
    if fh is None:
        raise ValueError(f"{path!r} is not a regular file in the bundle")
    data = fh.read(cap + 1)
    if len(data) > cap:
        raise ValueError(
            f"bundle member {path!r} exceeds the {cap}-byte read cap "
            "(possible decompression bomb)"
        )
    return data


def validate_manifest(tgz_path: Path) -> None:
    """Verify that every file in the tgz matches its MANIFEST.json SHA-256.

    Raises :class:`ValueError` on any mismatch (file missing, extra file,
    wrong hash, or merkle-root mismatch). Used by stage-2 validate and any
    downstream stage that reads the bundle.
    """
    with tarfile.open(tgz_path, mode="r:gz") as tar:
        names = tar.getnames()
        if len(names) > MAX_BUNDLE_MEMBERS:
            raise ValueError(
                f"{tgz_path} contains {len(names)} entries, exceeding the "
                f"{MAX_BUNDLE_MEMBERS}-entry bundle cap"
            )
        if "MANIFEST.json" not in names:
            raise ValueError(f"MANIFEST.json missing from {tgz_path}")

        manifest = json.loads(read_tar_member_bounded(tar, "MANIFEST.json").decode("utf-8"))

        declared_files = manifest.get("files") or {}
        expected_paths = set(declared_files.keys())
        # Exclude MANIFEST.json itself (it can't hash itself) and directory
        # entries (tar lists them).
        actual_files = {n for n in names if n != "MANIFEST.json" and tar.getmember(n).isfile()}

        missing = expected_paths - actual_files
        extra = actual_files - expected_paths
        if missing:
            raise ValueError(
                f"MANIFEST declares {sorted(missing)} but they are absent from {tgz_path}"
            )
        if extra:
            raise ValueError(f"{tgz_path} contains {sorted(extra)} not declared in MANIFEST")

        # Per-file hash check, then the merkle root over the verified hashes.
        verified: Dict[str, str] = {}
        for path in sorted(expected_paths):
            data = read_tar_member_bounded(tar, path)
            actual = "sha256:" + hashlib.sha256(data).hexdigest()
            expected = declared_files[path]
            if actual != expected:
                raise ValueError(
                    f"SHA-256 mismatch for {path!r} in {tgz_path}: "
                    f"expected {expected!r}, got {actual!r}"
                )
            verified[path] = actual

        expected_merkle = manifest.get("digest", "")
        actual_merkle = merkle_root(verified)
        if actual_merkle != expected_merkle:
            raise ValueError(
                f"merkle root mismatch in {tgz_path}: "
                f"expected {expected_merkle!r}, got {actual_merkle!r}"
            )


def build_bundle_tgz(
    resolved_contract: Dict[str, Any],
    out_path: Path,
    *,
    contract_id: str = "",
    source: Optional[Mapping[str, Any]] = None,
    dbt_projects: Optional[Mapping[str, Mapping[str, bytes]]] = None,
    compute_policy: Optional[bytes] = None,
) -> str:
    """Full pipeline: extract fragments, serialize, write deterministic tgz.

    Returns the merkle root digest (``sha256:...``) — the same value
    downstream stages compare against when verifying the bundle.
    ``source`` is recorded in ``MANIFEST.json`` (see :func:`build_manifest`). The bundle carries
    no attribution block: its bytes and digest must not depend on the environment of the
    machine that built it (``fluid generate artifacts`` writes the block).
    ``dbt_projects`` maps a build id to its dbt project's files (path relative
    to the project, raw bytes), packed under ``sources/dbt/<build id>/`` as they
    are (``fluid bundle`` reads them with
    ``build_runners.dbt.project_files.collect_bundle_projects``).

    Raises :class:`ValueError` for a bundle the reader would refuse: a dbt
    path that is not a plain relative path, more than
    :data:`MAX_DBT_SOURCE_BYTES` of dbt files, a file over
    :data:`MAX_BUNDLE_MEMBER_BYTES`, more than :data:`MAX_BUNDLE_MEMBERS`
    entries, or a path the tar format cannot hold.

    ``resolved_contract`` is composed: every ``$ref`` key it holds is a literal
    key, written ``$$ref`` in ``contract.resolved.*``
    (:func:`fluid_build.contract_refs.escape_ref_keys`).
    """
    from fluid_build.contract_refs import escape_ref_keys

    rewritten, sources = extract_fragments(resolved_contract)
    # ``contract.resolved.*`` stays contract input: a payload's literal ``$ref``
    # key (one the composition read from ``$$ref``) is written ``$$ref`` again,
    # and the bundle reader reads it back. After the extraction, so a payload
    # moved to ``sources/`` (an OpenAPI document) keeps its own ``$ref`` keys.
    rewritten = escape_ref_keys(rewritten)

    # Canonical YAML + JSON serialisations of the rewritten contract.
    yaml_bytes = _canonicalize_yaml(rewritten)
    json_bytes = _canonicalize_json(rewritten)

    files: Dict[str, bytes] = {
        "contract.resolved.yaml": yaml_bytes,
        "contract.resolved.json": json_bytes,
        **sources,
    }
    files.update(_dbt_source_files(dbt_projects or {}))
    if compute_policy is not None:
        files[COMPUTE_POLICY_MEMBER] = compute_policy
    _check_readable(files)

    # MANIFEST carries the hash of every file above. Written last inside the
    # tar so it's the authoritative record.
    # The paths in ``source`` are where this machine keeps the checkout: they go to
    # the provenance file next to the bundle, so the archive's bytes are the same
    # whatever ``--out`` and checkout it was built from.
    manifest_source = (
        None
        if source is None
        else {key: value for key, value in source.items() if key not in PROVENANCE_KEYS}
    )
    manifest = build_manifest(files, contract_id=contract_id, source=manifest_source)
    manifest_bytes = _canonicalize_json(manifest)
    files["MANIFEST.json"] = manifest_bytes

    write_tgz(out_path, files)
    _write_provenance(Path(out_path), str(manifest["digest"]), source)
    return str(manifest["digest"])


# ---------------------------------------------------------------------------
# dbt projects (``sources/dbt/<build id>/``)
# ---------------------------------------------------------------------------

#: Where a build's dbt project lives in a bundle: ``sources/dbt/<build id>/<path>``.
DBT_SOURCES_PREFIX = "sources/dbt/"

#: The most bytes of dbt project files one bundle carries, every build together.
#: The same limit ``build_runners/dbt/project_files.py`` reads projects with.
MAX_DBT_SOURCE_BYTES = 128 * 1024 * 1024


#: The hidden files a packed dbt project may hold, at its root only: dbt reads
#: ``.dbtignore`` to skip files (``build_runners/dbt/project_files.py``).
_DBT_ROOT_DOTFILES = frozenset({".dbtignore"})


def _plain_segments(path: str, *, allowed_root: frozenset = frozenset()) -> bool:
    """True for a relative POSIX path of plain names: no ``..``, ``.``, empty or hidden
    part (but a top-level name in ``allowed_root``), and no control character, which
    would let one MANIFEST line pass for two."""
    if not path or "\\" in path or path.startswith("/"):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if path in allowed_root:
        return True
    return all(part and not part.startswith(".") for part in path.split("/"))


def _dbt_source_files(projects: Mapping[str, Mapping[str, bytes]]) -> Dict[str, bytes]:
    """``sources/dbt/<build id>/<path>`` → bytes, refusing any path that is not plain.

    The caller checks the build id grammar (``build_runners/_ids.py``); this keeps
    every entry a plain relative path whatever it is given, so a bundle never
    holds a member that would land outside its directory when extracted.
    """
    out: Dict[str, bytes] = {}
    total = 0
    for build_id in sorted(projects):
        if not _plain_segments(build_id) or "/" in build_id:
            raise ValueError(f"dbt project build id {build_id!r} cannot be a bundle directory")
        for rel in sorted(projects[build_id]):
            if not _plain_segments(rel, allowed_root=_DBT_ROOT_DOTFILES):
                raise ValueError(
                    f"dbt project file {rel!r} of build {build_id!r} is not a plain relative path"
                )
            data = projects[build_id][rel]
            total += len(data)
            out[f"{DBT_SOURCES_PREFIX}{build_id}/{rel}"] = bytes(data)
    if total > MAX_DBT_SOURCE_BYTES:
        raise ValueError(
            f"the dbt projects hold {total} bytes; a bundle carries {MAX_DBT_SOURCE_BYTES} "
            "bytes of dbt project files at most"
        )
    return out


def _check_readable(files: Mapping[str, bytes]) -> None:
    """Refuse to write a bundle :func:`validate_manifest` would refuse to read back.

    Counts the entries :func:`write_tgz` writes (each file and each parent
    directory) and builds each one's USTAR header as it does, so a path the
    format cannot hold is reported by name before anything is written.
    """
    dirs = set()
    for path in files:
        parts = path.split("/")
        dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
    # +1: MANIFEST.json, written after this check.
    count = len(files) + len(dirs) + 1
    if count > MAX_BUNDLE_MEMBERS:
        raise ValueError(
            f"the bundle would hold {count} entries (files and directories); a bundle "
            f"holds {MAX_BUNDLE_MEMBERS} at most. Trim the dbt project the build packs"
        )
    for path, data in files.items():
        if len(data) > MAX_BUNDLE_MEMBER_BYTES:
            raise ValueError(
                f"{path} is {len(data)} bytes; a bundle member holds "
                f"{MAX_BUNDLE_MEMBER_BYTES} at most"
            )
    for name in sorted(set(files) | dirs):
        info = tarfile.TarInfo(name=name)
        if name in dirs:
            info.type = tarfile.DIRTYPE
        try:
            info.tobuf(tarfile.USTAR_FORMAT, "utf-8", "surrogateescape")
        except ValueError as exc:
            raise ValueError(
                f"{name} is too long a path for the bundle's tar format ({exc}); shorten "
                "the build id or the project's file and directory names"
            ) from exc


def read_bundle_dbt_trees(tgz_path: Path) -> Dict[str, Dict[str, str]]:
    """Each build's bundled dbt project as ``{build id: {path in the project: sha256:<hex>}}``.

    Read from ``MANIFEST.json`` (bounded), whose per-file digests and merkle root
    :func:`validate_manifest` proves; the caller runs that first. ``{}`` for a
    bundle that packs no dbt project.
    """
    with tarfile.open(tgz_path, mode="r:gz") as tar:
        if "MANIFEST.json" not in tar.getnames():
            return {}
        manifest = json.loads(read_tar_member_bounded(tar, "MANIFEST.json").decode("utf-8"))
    declared = manifest.get("files") if isinstance(manifest, dict) else None
    trees: Dict[str, Dict[str, str]] = {}
    for path, digest in sorted((declared or {}).items()):
        if not isinstance(path, str) or not path.startswith(DBT_SOURCES_PREFIX):
            continue
        build_id, _, rel = path[len(DBT_SOURCES_PREFIX) :].partition("/")
        if build_id and rel:
            trees.setdefault(build_id, {})[rel] = str(digest)
    return trees


# ---------------------------------------------------------------------------
# Source provenance (MANIFEST ``source`` block + the provenance file)
# ---------------------------------------------------------------------------

#: Suffixes a recorded source contract may carry. Anything else in a
#: recorded ``source.contract`` is not a contract and is ignored.
_SOURCE_CONTRACT_SUFFIXES = (".yaml", ".yml", ".json")

#: The ``source`` keys that are paths on the machine that built the bundle. They
#: are provenance, not content: written to the provenance file next to the bundle
#: (:func:`provenance_path`), never into the archive, whose bytes would otherwise
#: change with ``--out`` and the checkout. A MANIFEST that carries them anyway
#: (a bundle from an older fluid) has them ignored.
PROVENANCE_KEYS: Tuple[str, ...] = ("contract", "overlay")

#: Appended to the bundle's file name, like ``.intoto.jsonl`` and ``.sigstore.json``. The
#: pattern is Helm's ``<chart>.tgz.prov``: a file beside the archive that names
#: the archive's sha256.
PROVENANCE_SUFFIX = ".provenance.json"

#: ``version`` of the provenance file's format.
PROVENANCE_VERSION = "1"

#: The most bytes of provenance file read. It holds two relative paths.
MAX_PROVENANCE_BYTES = 64 * 1024


def provenance_path(tgz_path: Path) -> Path:
    """The provenance file that belongs next to the bundle at ``tgz_path``."""
    path = Path(tgz_path)
    return path.with_name(path.name + PROVENANCE_SUFFIX)


def packet_digest(tgz_path: Path) -> str:
    """``sha256:<hex>`` of the bundle file's bytes: the packet's identity.

    The merkle ``digest`` in MANIFEST.json names the resolved contract and its
    inputs, and two packets holding them can still differ in the MANIFEST's own
    fields (the ``--env`` recorded, the overlay warnings). This names the exact
    bytes, which is what a plan made from the packet is bound to.
    """
    hasher = hashlib.sha256()
    with open(tgz_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return "sha256:" + hasher.hexdigest()


def _write_provenance(
    tgz_path: Path, bundle_digest: str, source: Optional[Mapping[str, Any]]
) -> None:
    """Write the provenance file for the bundle just written to ``tgz_path``, or
    remove a stale one when ``source`` records no path.

    It names the packet it describes (``packetDigest``), so a file left beside
    other bytes (the bundle rebuilt without it, or copied over) is not read as
    theirs. Written owner-only (0600) to a temporary file and renamed over, so a
    symlink planted at the name is replaced, never followed.
    """
    target = provenance_path(tgz_path)
    recorded = {key: (source or {}).get(key) for key in PROVENANCE_KEYS}
    if not any(recorded.values()):
        # No path to record: a file left by an earlier build at this name would
        # describe other bytes. None there is the usual case.
        with contextlib.suppress(FileNotFoundError):
            target.unlink()
        return
    document = {
        "version": PROVENANCE_VERSION,
        "bundleDigest": bundle_digest,
        "packetDigest": packet_digest(tgz_path),
        "source": recorded,
    }
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.")
    try:
        # mkstemp's owner-only mode stays: the file names paths on this machine.
        with os.fdopen(fd, "wb") as handle:
            handle.write(_canonicalize_json(document))
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_bundle_provenance(tgz_path: Path) -> Optional[Dict[str, Optional[str]]]:
    """``{"contract": ..., "overlay": ...}`` from the bundle's provenance file, or ``None``.

    ``None`` when there is no such regular file, when it is over
    :data:`MAX_PROVENANCE_BYTES`, is not the format this version writes, or names
    another packet (its ``packetDigest`` is not the bundle's). A value that is not
    a string reads as ``None``. Like the MANIFEST ``source`` block before it, the
    file is outside every digest: its paths are hints the readers check
    (:func:`resolve_bundle_source_contract`), never trusted.
    """
    path = provenance_path(tgz_path)
    try:
        if not path.is_file():
            return None
        with open(path, "rb") as handle:
            raw = handle.read(MAX_PROVENANCE_BYTES + 1)
        if len(raw) > MAX_PROVENANCE_BYTES:
            return None
        document = json.loads(raw.decode("utf-8"))
        if not isinstance(document, dict) or document.get("version") != PROVENANCE_VERSION:
            return None
        if document.get("packetDigest") != packet_digest(tgz_path):
            return None
        recorded = document.get("source")
    except (OSError, ValueError):
        return None
    if not isinstance(recorded, dict):
        return None
    return {
        key: (recorded.get(key) if isinstance(recorded.get(key), str) else None)
        for key in PROVENANCE_KEYS
    }


#: The MANIFEST ``source`` value ``fluid bundle --env`` records for a contract whose privacy
#: block, and every tie to a column it lists, the overlay left as they were.
PRIVACY_UNCHANGED = "unchanged"


def make_bundle_source(
    contract_path: Path,
    out_path: Path,
    *,
    env: Optional[str] = None,
    overlay_path: Optional[Path] = None,
    overlay_warnings: Sequence[str] = (),
    privacy_unchanged: bool = False,
) -> Dict[str, Any]:
    """Build the ``source`` record for a bundle written to ``out_path``.

    :func:`build_bundle_tgz` splits it: ``env`` and ``overlayWarnings`` go into
    MANIFEST.json, and the paths (:data:`PROVENANCE_KEYS`) into the provenance
    file beside the bundle (:func:`provenance_path`), so the archive's bytes do
    not depend on where it was written. :func:`read_bundle_source` joins them.

    ``contract`` is the source contract's path RELATIVE to the directory the
    bundle is written to (POSIX separators), so the record is the same on
    every checkout of the same tree and survives the workspace moving —
    an absolute path would differ per CI agent. ``env`` is the ``--env`` the
    bundle was built with (``None`` when none was given) and ``overlay`` the
    overlay file actually merged, relative to the contract's directory
    (``None`` when no overlay was applied). ``overlayWarnings``, present only
    when there are any, lists the overlay merge warnings ``fluid validate
    --strict`` fails on (:func:`fluid_build.loader.collect_overlay_warnings`):
    a bundle is never re-overlaid, so validating it cannot see them otherwise.
    ``privacyBlock: "unchanged"``, present only when ``privacy_unchanged``, says
    ``fluid bundle --env`` checked that the overlay left the contract's privacy block
    and every tie to a column it lists as they were
    (:func:`fluid_build.cli._privacy_overlay.bundle_privacy_unchanged` reads it).

    Downstream stages use it to anchor relative ``binding.location.path``
    values at the source contract's directory, to refuse an ``--env`` that
    disagrees with the environment the bundle was built for, and to report
    the overlay warnings (:func:`bundle_overlay_warnings`).
    """
    contract_abs = Path(contract_path).resolve()
    out_dir = Path(out_path).resolve().parent
    try:
        contract_rel: Optional[str] = Path(os.path.relpath(contract_abs, out_dir)).as_posix()
    except ValueError:
        # Different drives on Windows: no relative path exists. Recording an
        # absolute one would make the record machine-specific, so record
        # nothing and let readers fall back to the bundle's own directory.
        contract_rel = None
    overlay_rel: Optional[str] = None
    if overlay_path is not None:
        try:
            overlay_rel = Path(
                os.path.relpath(Path(overlay_path).resolve(), contract_abs.parent)
            ).as_posix()
        except ValueError:
            overlay_rel = Path(overlay_path).name
    source: Dict[str, Any] = {"contract": contract_rel, "env": env or None, "overlay": overlay_rel}
    if overlay_warnings:
        source["overlayWarnings"] = list(overlay_warnings)
    if privacy_unchanged:
        source["privacyBlock"] = PRIVACY_UNCHANGED
    return source


def read_bundle_source(tgz_path: Path) -> Optional[Dict[str, Any]]:
    """The bundle's ``source`` record, or ``None`` for a bundle without one.

    The MANIFEST ``source`` block (``env``, ``overlayWarnings``) joined with the
    paths of the provenance file beside the bundle (:func:`read_bundle_provenance`);
    a path with no usable provenance file reads as ``None``, so a bundle copied
    without it is anchored at its own directory. Paths inside the MANIFEST are
    never read. Bundles built by callers that pass no ``source`` return ``None``.
    Reads through the bounded member reader; raises ``ValueError`` /
    ``tarfile.TarError`` on a bundle that is not a readable tgz.
    """
    with tarfile.open(tgz_path, mode="r:gz") as tar:
        if "MANIFEST.json" not in tar.getnames():
            return None
        manifest = json.loads(read_tar_member_bounded(tar, "MANIFEST.json").decode("utf-8"))
    block = manifest.get("source") if isinstance(manifest, dict) else None
    recorded = read_bundle_provenance(tgz_path)
    if not isinstance(block, dict) and recorded is None:
        return None
    source = {
        key: value
        for key, value in (block if isinstance(block, dict) else {}).items()
        if key not in PROVENANCE_KEYS
    }
    source.update(recorded or dict.fromkeys(PROVENANCE_KEYS))
    return source


def bundle_overlay_warnings(source: Optional[Mapping[str, Any]]) -> List[str]:
    """The overlay merge warnings a MANIFEST ``source`` block records.

    ``[]`` when it records none: a bundle built without ``--env``, one whose
    overlay merged cleanly, and one built before the record existed. Like the
    rest of the block it is outside the merkle root, a hint rather than bundle
    content: editing it keeps the digest. So only the entries that are
    non-empty strings are read, and in each a character that is not printable
    is escaped as ``repr`` writes it (``\\x1b``, ``\\n``, ``\\ud800``), as the
    block's other values are quoted with ``!r``: printed, an edited entry
    cannot move the terminal's cursor, forge a line or fail to encode.
    """
    recorded = source.get("overlayWarnings") if source else None
    if not isinstance(recorded, list):
        return []
    return [
        "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in warning)
        for warning in recorded
        if isinstance(warning, str) and warning
    ]


#: An environment name as a MANIFEST may record it: a plain name, never a
#: path. It selects the overlay file whose ``id`` the recorded source
#: contract is checked with, so a value like ``../../x`` must not be able to
#: pick an arbitrary file for that check.
_ENV_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


def bundle_source_contract(
    tgz_path: Path, source: Optional[Mapping[str, Any]] = None
) -> Optional[Path]:
    """Resolve the source contract a bundle was built from, when it still exists.

    The path half of :func:`resolve_bundle_source_contract`: ``None`` when the
    recorded source cannot be used, for any of the reasons listed there.
    """
    return resolve_bundle_source_contract(tgz_path, source)[0]


def resolve_bundle_source_contract(
    tgz_path: Path, source: Optional[Mapping[str, Any]] = None
) -> Tuple[Optional[Path], str]:
    """Resolve the source contract a bundle was built from: ``(path, "")`` or ``(None, why)``.

    ``source`` defaults to :func:`read_bundle_source`. The ``source`` block is
    outside the merkle root, so it is a hint, checked here rather than
    trusted. The path is ``None`` (the caller falls back, and says why, using
    the returned reason) when:

    * the bundle records no source contract;
    * the recorded value is not a relative path to a ``.yaml`` / ``.yml`` /
      ``.json`` file, or the recorded env is not a plain environment name;
    * that file is no longer on disk (e.g. the bundle was copied out of its
      workspace);
    * that file, with the overlay ``fluid bundle --env`` applied for the
      recorded env, does not declare the same ``id`` as the contract INSIDE
      the bundle (``contract.resolved.json``, which the merkle root covers).
      The overlay counts because an overlay may set an env-specific product
      id. An edited block therefore cannot point the anchor at an unrelated
      file's directory, only at the contract the bundle was built from.
    """
    tgz_path = Path(tgz_path)
    if source is None:
        source = read_bundle_source(tgz_path)
    rel = source.get("contract") if source else None
    if rel is None or rel == "":
        return None, (
            f"does not record a source contract (no usable {provenance_path(tgz_path).name} "
            "beside it)"
        )
    if (
        not isinstance(rel, str)
        or "\x00" in rel
        or PurePosixPath(rel).is_absolute()
        or PureWindowsPath(rel).is_absolute()
        or not rel.lower().endswith(_SOURCE_CONTRACT_SUFFIXES)
    ):
        return None, (
            f"records a source contract {rel!r} that is not a relative path to a "
            ".yaml/.yml/.json file"
        )
    env = source.get("env") if source else None
    if env is not None and not (isinstance(env, str) and _ENV_NAME_RE.match(env)):
        return None, f"records an env {env!r} that is not an environment name"
    candidate = (tgz_path.resolve().parent / Path(*PurePosixPath(rel).parts)).resolve()
    if not candidate.is_file():
        return None, f"records source contract {candidate}, which no longer exists"
    bundled_id = _bundled_contract_id(tgz_path)
    if bundled_id is None:
        return None, "holds no contract id to check its recorded source contract against"
    declared_id = _effective_contract_id(candidate, env)
    if declared_id != bundled_id:
        with_overlay = f" with its {env!r} overlay applied" if env else ""
        return None, (
            f"records source contract {candidate}, but that file declares id "
            f"{declared_id!r}{with_overlay} while the bundled contract's id is "
            f"{bundled_id!r}"
        )
    return candidate, ""


def _bundled_contract_id(tgz_path: Path) -> Optional[str]:
    """``id`` of the resolved contract inside the bundle (merkle-covered)."""
    try:
        with tarfile.open(tgz_path, mode="r:gz") as tar:
            if "contract.resolved.json" not in tar.getnames():
                return None
            doc = json.loads(read_tar_member_bounded(tar, "contract.resolved.json"))
    except (tarfile.TarError, OSError, ValueError, KeyError):
        return None
    ident = doc.get("id") if isinstance(doc, dict) else None
    return ident if isinstance(ident, str) and ident else None


def _declared_contract_id(path: Path) -> Optional[str]:
    """Top-level string ``id`` a contract file declares, a ``$ref`` followed, or ``None``."""
    # Resolved by name, never a literal import: ``fluid_build.loader`` reaches
    # ``cli`` lazily, and ``_contract_loader`` (a leaf ``build_runners``
    # imports) imports this module, so a static edge would land
    # ``build_runners -> ... -> cli`` in the import-linter graph.
    loader = import_module("fluid_build.loader")
    try:
        doc = loader.load_contract_fields(path, "id")
    except Exception:  # noqa: BLE001 - a contract that cannot be read declares no id
        return None
    ident = doc.get("id")
    return ident if isinstance(ident, str) and ident else None


def _effective_contract_id(path: Path, env: Optional[str]) -> Optional[str]:
    """The ``id`` ``fluid bundle <path> --env <env>`` bundles.

    The file's own ``id``, unless the overlay for ``env`` (found by the same
    search ``fluid bundle`` uses, :func:`fluid_build.loader.load_overlay_fields`)
    sets one: the overlay deep-merges over the base, so its scalar ``id``
    wins. ``None`` when either file cannot be read.
    """
    ident = _declared_contract_id(path)
    if not env:
        return ident
    loader = import_module("fluid_build.loader")  # by name: see _declared_contract_id
    try:
        found = loader.load_overlay_fields(path, env, "id")
    except import_module("fluid_build._contract_loader").CLIError:
        raise  # an environment no overlay may have: that is the answer, not a missing id
    except Exception:  # noqa: BLE001 - an overlay that cannot be read gives no id
        return None
    if found is not None:
        overlay_id = found[1].get("id")
        if isinstance(overlay_id, str) and overlay_id:
            return overlay_id
    return ident


# ---------------------------------------------------------------------------
# Canonicalisation helpers
# ---------------------------------------------------------------------------


#: What a YAML reader reads as a line break and a scalar written plain or
#: single-quoted does not keep: NEL (U+0085) folds into a space, and PS and LS
#: (U+2028, U+2029) are broken lines other readers fold too.
_LINE_SEPARATORS = re.compile("[\x85\u2028\u2029]")


def _represent_text(dumper: yaml.BaseDumper, value: str) -> yaml.ScalarNode:
    """A string as YAML scalar: double-quoted, with escapes (``\\N``, ``\\L``, ``\\P``),
    when it holds NEL, LS or PS, so every reader gets the text back as it was
    written; any other string is written as PyYAML writes it."""
    style = '"' if _LINE_SEPARATORS.search(value) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


class ExactSafeDumper(yaml.SafeDumper):
    """``yaml.SafeDumper`` that keeps NEL, LS and PS in text (:func:`_represent_text`)."""


class ExactDumper(yaml.Dumper):
    """``yaml.Dumper`` that keeps NEL, LS and PS in text (:func:`_represent_text`)."""


ExactSafeDumper.add_representer(str, _represent_text)
ExactDumper.add_representer(str, _represent_text)


def _canonicalize_yaml(obj: Any) -> bytes:
    """YAML with ``sort_keys=True`` and no trailing whitespace.

    ``default_flow_style=False`` forces block scalars (multi-line strings
    render as ``|``-blocks, not ``"foo\\nbar"``). ``allow_unicode=True`` so
    non-ASCII IDs don't get ``\\uXXXX`` escaped. A text that holds a line
    separator YAML would fold (:data:`_LINE_SEPARATORS`) is the one exception,
    so ``contract.resolved.yaml`` reads back as ``contract.resolved.json`` does.
    """
    text = yaml.dump(
        obj,
        Dumper=ExactSafeDumper,
        default_flow_style=False,
        sort_keys=True,
        allow_unicode=True,
        width=float("inf"),  # type: ignore[arg-type]
    )
    # Ensure trailing newline only (strip any extra).
    if not text.endswith("\n"):
        text += "\n"
    return text.encode("utf-8")


def _canonicalize_json(obj: Any) -> bytes:
    """Compact JSON, sorted keys, trailing newline."""
    return (
        json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode("utf-8")


def _canonicalize_sql(sql: str) -> bytes:
    """SQL byte content as NFC-normalized UTF-8 with exactly one trailing newline.

    Why not run a formatter: because formatters mutate the hash. Every
    upgrade of the formatter would flip every SQL fragment's digest, and
    ``sqlfmt --fix`` locally would desync the author's working tree from
    the bundle. Linting is stage-2's job.
    """
    normalized = unicodedata.normalize("NFC", sql)
    if not normalized.endswith("\n"):
        normalized += "\n"
    return normalized.encode("utf-8")


def _canonicalize_text(text: str) -> bytes:
    """Opaque text (e.g. user-supplied OpenAPI YAML string) — NFC + trailing newline."""
    normalized = unicodedata.normalize("NFC", text)
    if not normalized.endswith("\n"):
        normalized += "\n"
    return normalized.encode("utf-8")


# ---------------------------------------------------------------------------
# Slug helpers
# ---------------------------------------------------------------------------

# Keep letters, digits, dashes, underscores, dots. Collapse runs of other
# characters into a single dash. Leading/trailing dashes stripped.
_SLUG_RE: re.Pattern[str] = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_DASH_RE: re.Pattern[str] = re.compile(r"-{2,}")


def _slug(raw: str) -> str:
    """Deterministic ID → filename-safe slug.

    ``"My Build (v2)"`` → ``"My-Build-v2"``. Keeps case because contract IDs
    are case-sensitive — preserving them makes the generated filenames
    readable without guessing.
    """
    if not raw:
        return "unnamed"
    slug = _SLUG_RE.sub("-", str(raw))
    slug = _MULTI_DASH_RE.sub("-", slug)
    slug = slug.strip("-")
    return slug or "unnamed"


# Re-export for tests + stage-2 validate.
__all__ = [
    "DBT_SOURCES_PREFIX",
    "MAX_DBT_SOURCE_BYTES",
    "SOURCE_SENTINEL",
    "MANIFEST_VERSION",
    "MAX_PROVENANCE_BYTES",
    "PROVENANCE_KEYS",
    "PROVENANCE_SUFFIX",
    "PROVENANCE_VERSION",
    "ExactDumper",
    "ExactSafeDumper",
    "build_bundle_tgz",
    "build_manifest",
    "bundle_overlay_warnings",
    "bundle_source_contract",
    "extract_fragments",
    "make_bundle_source",
    "merkle_root",
    "packet_digest",
    "provenance_path",
    "read_bundle_dbt_trees",
    "read_bundle_provenance",
    "read_bundle_source",
    "resolve_bundle_source_contract",
    "validate_manifest",
    "write_tgz",
    "write_tgz_stream",
]
