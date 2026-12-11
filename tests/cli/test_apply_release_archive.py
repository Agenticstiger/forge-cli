# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The bundle of a sealed release is read and unpacked as untrusted bytes.

``fluid apply RELEASE_DIR`` unpacks the release's bundle into a folder of its own,
``<workspace>/.fluid/release/<manifest digest>/``. The standard library's ``data`` filter
does the unpacking; before it runs, every member is checked against the rules below, and
nothing is written until all of them pass:

* only files and folders; no link, device or pipe;
* names from an allow list (``MANIFEST.json``, ``contract.resolved.yaml``,
  ``contract.resolved.json``, ``sources/dbt/``), relative, plain, at most 255 bytes and 32
  levels, no two spelled alike once case and Unicode forms are folded;
* at most as many members as `fluid bundle` writes (10,000), 64 MiB a file, 256 MiB in all;
* afterwards, every file is the sha256 the MANIFEST lists and the bytes written are the sizes
  the headers stated.
"""

from __future__ import annotations

import json
import os
import stat
import tarfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_release_archive as arc
from tests.cli._release_tars import claiming, crafted, real_bundle, sha, with_manifest

pytestmark = pytest.mark.unit

CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.5",
    "kind": "DataProduct",
    "id": "example.library_loans",
    "name": "Loans",
    "builds": [{"id": "orders", "engine": "dbt-duckdb", "repository": "./dbt"}],
}
DBT = {
    "dbt_project.yml": b"name: loans\nversion: '1.0.0'\nprofile: loans\n",
    "models/orders.sql": b"select 1 as id\n",
}
GOOD: Dict[str, bytes] = {
    "contract.resolved.yaml": b"id: example.library_loans\n",
    "contract.resolved.json": b'{"id": "example.library_loans"}\n',
    "sources/dbt/orders/dbt_project.yml": DBT["dbt_project.yml"],
    "sources/dbt/orders/models/orders.sql": DBT["models/orders.sql"],
}


def _refusal(data: bytes) -> str:
    with pytest.raises(arc.ArchiveRefused) as err:
        arc.scan(data)
    return str(err.value)


# ---------------------------------------------------------------------------
# What passes
# ---------------------------------------------------------------------------


def test_the_bundle_fluid_bundle_writes_passes_every_check(tmp_path: Path) -> None:
    out = tmp_path / "bundle.tgz"
    digest = real_bundle(out, CONTRACT, {"orders": dict(DBT)})
    scanned = arc.scan(out.read_bytes())
    assert "MANIFEST.json" in scanned.files
    assert "sources/dbt/orders/models/orders.sql" in scanned.files
    dest = tmp_path / "x"
    dest.mkdir(mode=0o700)
    arc.extract(out.read_bytes(), scanned, dest)
    files = arc.check_manifest(dest, digest)
    assert files["sources/dbt/orders/models/orders.sql"] == sha(DBT["models/orders.sql"])
    assert arc.dbt_trees(files) == {"orders": {k: sha(v) for k, v in DBT.items()}}


def test_a_dbt_projects_root_dotfile_the_bundler_packs_passes(tmp_path: Path) -> None:
    out = tmp_path / "bundle.tgz"
    real_bundle(out, CONTRACT, {"orders": {**DBT, ".dbtignore": b"seeds/\n"}})
    assert "sources/dbt/orders/.dbtignore" in arc.scan(out.read_bytes()).files


# ---------------------------------------------------------------------------
# What is refused before anything is written
# ---------------------------------------------------------------------------

_F = b"x"

REFUSED = [
    ("traversal", [("sources/dbt/../../evil.txt", "file", _F)], "leaves"),
    ("traversal at the start", [("../evil.txt", "file", _F)], "leaves"),
    ("absolute name", [("/etc/evil.txt", "file", _F)], "absolute"),
    ("backslash", [("sources\\dbt\\a\\x.sql", "file", _F)], "backslash"),
    ("a dot segment", [("sources/dbt/./a/x.sql", "file", _F)], "plain"),
    ("an empty segment", [("sources/dbt//a/x.sql", "file", _F)], "plain"),
    ("symlink", [("sources/dbt/a/link", "symlink", b"/etc/passwd")], "link"),
    ("symlink out", [("sources/dbt/a/link", "symlink", b"../../../x")], "link"),
    ("hardlink", [("sources/dbt/a/hard", "hardlink", b"MANIFEST.json")], "link"),
    ("character device", [("sources/dbt/a/dev", "chr", None)], "device"),
    ("block device", [("sources/dbt/a/dev", "blk", None)], "device"),
    ("fifo", [("sources/dbt/a/pipe", "fifo", None)], "pipe"),
    (
        "duplicate",
        [("sources/dbt/a/x.sql", "file", _F), ("sources/dbt/a/x.sql", "file", b"y")],
        "twice",
    ),
    (
        "case-fold duplicate",
        [("sources/dbt/a/X.sql", "file", _F), ("sources/dbt/a/x.sql", "file", b"y")],
        "spelled alike",
    ),
    (
        "unicode duplicate",
        [("sources/dbt/a/café.sql", "file", _F), ("sources/dbt/a/café.sql", "file", _F)],
        "spelled alike",
    ),
    ("outside the allowed prefixes", [("evil.txt", "file", _F)], "allowed"),
    ("a fragment folder", [("sources/sql/x.sql", "file", _F)], "allowed"),
    ("a prefix lookalike", [("sources/dbtx/a/x.sql", "file", _F)], "allowed"),
    ("an allowed name as a folder", [("MANIFEST.json/x", "file", _F)], "allowed"),
    ("a folder with a file's name", [("contract.resolved.yaml", "dir", None)], "folder"),
    ("a hidden file", [("sources/dbt/a/.env", "file", _F)], "hidden"),
    ("a hidden folder", [("sources/dbt/a/.git/config", "file", _F)], "hidden"),
    ("a control character", [("sources/dbt/a/x\x01.sql", "file", _F)], "character"),
    ("a bidi control", [("sources/dbt/a/x‮.sql", "file", _F)], "character"),
    ("an over-long name", [("sources/dbt/a/" + "n" * 250 + ".sql", "file", _F)], "255"),
    (
        "too deep",
        [("sources/dbt/a/" + "/".join(["d"] * 31) + "/x.sql", "file", _F)],
        "32 levels",
    ),
    ("an empty name", [("", "file", _F)], "name"),
]


@pytest.mark.parametrize("name,entries,why", REFUSED, ids=[r[0] for r in REFUSED])
def test_a_crafted_member_is_refused_by_name(name: str, entries: List[Any], why: str) -> None:
    message = _refusal(crafted(entries))
    assert why in message


def test_a_refused_member_is_named_in_the_refusal() -> None:
    message = _refusal(crafted([("sources/dbt/a/link", "symlink", b"/etc/passwd")]))
    assert "sources/dbt/a/link" in message


def test_too_many_members_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arc, "MAX_MEMBERS", 4)
    data = crafted([(f"sources/dbt/a/m{i}.sql", "file", _F) for i in range(5)])
    assert "4 members" in _refusal(data)
    # the limit is the bundler's own
    monkeypatch.undo()
    assert arc.MAX_MEMBERS == 10_000


def test_a_member_whose_header_claims_more_than_the_file_limit_is_refused_unread() -> None:
    data = claiming("sources/dbt/a/big.csv", arc.MAX_FILE_BYTES + 1, b"tiny")
    assert "sources/dbt/a/big.csv" in _refusal(data)


def _extended_header(kind: bytes, name: str, claimed: int) -> bytes:
    """A gzip tar whose first member is an extended header (GNU long name or pax) that holds
    ``claimed`` bytes (zeros), which ``tarfile`` reads whole into memory."""
    import zlib

    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = claimed
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)  # a gzip stream
    out = [packer.compress(info.tobuf(tarfile.GNU_FORMAT, "utf-8", "surrogateescape"))]
    block = bytes(1 << 20)
    left = claimed + (-claimed) % 512
    while left > 0:
        out.append(packer.compress(block[: min(left, len(block))]))
        left -= len(block)
    out.append(packer.flush())
    return b"".join(out)


@pytest.mark.parametrize(
    "kind,name",
    [(tarfile.GNUTYPE_LONGNAME, "././@LongLink"), (tarfile.XHDTYPE, "PaxHeader")],
    ids=["gnu long name", "pax header"],
)
def test_an_extended_header_that_claims_more_than_the_bundle_can_need_is_refused_unread(
    monkeypatch: pytest.MonkeyPatch, kind: bytes, name: str
) -> None:
    """The stream is bounded, not only the members: a small gzip file can hold a header that
    states hundreds of megabytes, which ``tarfile`` would otherwise buffer whole."""
    monkeypatch.setattr(arc, "MAX_MEMBERS", 4)
    monkeypatch.setattr(arc, "MAX_TOTAL_BYTES", 1 << 20)
    limit = arc.MAX_TOTAL_BYTES + arc.MAX_MEMBERS * arc._FRAMING_BYTES
    data = _extended_header(kind, name, limit + (4 << 20))
    assert len(data) < 64 * 1024  # small on disk, large when read
    message = _refusal(data)
    assert "expands past" in message and f"{limit:,}" in message


def test_a_header_that_lies_low_is_caught_by_the_size_of_what_was_written(
    tmp_path: Path,
) -> None:
    scanned = arc.scan(with_manifest(GOOD))
    dest = tmp_path / "x"
    dest.mkdir(mode=0o700)
    arc.extract(with_manifest(GOOD), scanned, dest)
    (dest / "sources/dbt/orders/models/orders.sql").write_bytes(b"select 1 as id\n-- longer\n")
    with pytest.raises(arc.ArchiveRefused, match="bytes"):
        arc.check_written(dest, scanned)


def test_the_total_of_the_headers_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arc, "MAX_TOTAL_BYTES", 10)
    data = crafted(
        [("sources/dbt/a/1.sql", "file", b"123456"), ("sources/dbt/a/2.sql", "file", b"123456")]
    )
    assert "bytes in all" in _refusal(data)
    monkeypatch.undo()
    assert arc.MAX_TOTAL_BYTES == 256 * 1024 * 1024
    assert arc.MAX_FILE_BYTES == 64 * 1024 * 1024


def test_a_bundle_without_a_manifest_is_refused() -> None:
    assert "MANIFEST.json" in _refusal(crafted([("contract.resolved.yaml", "file", _F)]))


def test_bytes_that_are_not_a_gzip_tar_are_refused() -> None:
    assert "not a" in _refusal(b"this is not a tarball")


def test_a_manifest_that_is_not_json_is_refused() -> None:
    data = crafted([("MANIFEST.json", "file", b"{")])
    assert "MANIFEST.json" in _refusal(data)


def test_nothing_is_written_when_a_member_is_refused(tmp_path: Path) -> None:
    data = with_manifest(GOOD, extra=[("sources/dbt/orders/link", "symlink", b"/etc/passwd")])
    dest = tmp_path / "x"
    dest.mkdir(mode=0o700)
    with pytest.raises(arc.ArchiveRefused):
        arc.scan(data)
    assert list(dest.iterdir()) == []


# ---------------------------------------------------------------------------
# Unpacking and the tree check
# ---------------------------------------------------------------------------


def _extract(tmp_path: Path, data: bytes) -> Path:
    dest = tmp_path / "x"
    dest.mkdir(mode=0o700)
    arc.extract(data, arc.scan(data), dest)
    return dest


def test_a_tree_that_is_not_the_manifests_is_refused(tmp_path: Path) -> None:
    good = with_manifest(GOOD)
    manifest = json.loads(arc.scan(good).manifest_bytes)
    # a MANIFEST that lists a hash the file does not have
    bad = dict(GOOD)
    forged = dict(manifest)
    forged["files"] = {**manifest["files"], "contract.resolved.yaml": sha(b"another")}
    data = crafted(
        [(n, "file", d) for n, d in sorted(bad.items())]
        + [("MANIFEST.json", "file", json.dumps(forged).encode())]
    )
    dest = _extract(tmp_path, data)
    with pytest.raises(arc.ArchiveRefused, match="contract.resolved.yaml"):
        arc.check_manifest(dest, manifest["digest"])


def test_a_file_the_manifest_does_not_list_is_refused(tmp_path: Path) -> None:
    manifest = json.loads(arc.scan(with_manifest(GOOD)).manifest_bytes)
    data = crafted(
        [(n, "file", d) for n, d in sorted(GOOD.items())]
        + [("sources/dbt/orders/extra.sql", "file", b"select 2")]
        + [("MANIFEST.json", "file", json.dumps(manifest).encode())]
    )
    dest = _extract(tmp_path, data)
    with pytest.raises(arc.ArchiveRefused, match="extra.sql"):
        arc.check_manifest(dest, manifest["digest"])


def test_a_file_the_manifest_lists_and_the_archive_lacks_is_refused(tmp_path: Path) -> None:
    manifest = json.loads(arc.scan(with_manifest(GOOD)).manifest_bytes)
    data = crafted(
        [(n, "file", d) for n, d in sorted(GOOD.items()) if n != "contract.resolved.json"]
        + [("MANIFEST.json", "file", json.dumps(manifest).encode())]
    )
    dest = _extract(tmp_path, data)
    with pytest.raises(arc.ArchiveRefused, match="contract.resolved.json"):
        arc.check_manifest(dest, manifest["digest"])


def test_a_manifest_that_is_not_the_one_the_release_sealed_is_refused(tmp_path: Path) -> None:
    dest = _extract(tmp_path, with_manifest(GOOD))
    with pytest.raises(arc.ArchiveRefused, match="sealed"):
        arc.check_manifest(dest, "sha256:" + "0" * 64)


def test_unpacked_files_are_owner_only(tmp_path: Path) -> None:
    dest = _extract(tmp_path, with_manifest(GOOD))
    for path in [dest, *dest.rglob("*")]:
        assert stat.S_IMODE(path.lstat().st_mode) & 0o077 == 0, path


def test_the_standard_library_filter_does_the_unpacking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: List[Any] = []
    real = tarfile.TarFile.extractall

    def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("filter"))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "extractall", spy)
    _extract(tmp_path, with_manifest(GOOD))
    assert seen == ["data"]


def test_a_python_without_the_filter_is_refused_with_the_versions_that_have_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(tarfile, "data_filter")
    with pytest.raises(arc.PythonTooOld) as err:
        arc.require_data_filter()
    for version in ("3.10.12", "3.11.4", "3.12"):
        assert version in str(err.value)


def test_an_extraction_that_fails_midway_raises_without_a_path_for_the_caller_to_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Any, *args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tarfile.TarFile, "extractall", broken)
    data = with_manifest(GOOD)
    dest = tmp_path / "x"
    dest.mkdir(mode=0o700)
    with pytest.raises(arc.ArchiveRefused, match="disk full"):
        arc.extract(data, arc.scan(data), dest)


def test_nothing_in_the_unpacked_tree_is_a_link(tmp_path: Path) -> None:
    dest = _extract(tmp_path, with_manifest(GOOD))
    assert not [p for p in dest.rglob("*") if p.is_symlink()]
    assert os.path.isfile(dest / "MANIFEST.json")


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_a_link_or_pipe_that_appeared_after_unpacking_is_refused(tmp_path: Path, kind: str) -> None:
    data = with_manifest(GOOD)
    scanned = arc.scan(data)
    dest = _extract(tmp_path, data)
    target = dest / "sources/dbt/orders/planted"
    if kind == "symlink":
        target.symlink_to("/etc/passwd")
    else:
        os.mkfifo(target)
    with pytest.raises(arc.ArchiveRefused, match="planted"):
        arc.check_written(dest, scanned)
