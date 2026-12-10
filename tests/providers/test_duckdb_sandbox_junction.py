# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The link check of a sandboxed connection on every platform, a Windows junction included.

``test_duckdb_sandbox_links.py`` needs POSIX symbolic links. These rows run on the Windows
leg of the DuckDB end-to-end job as well: a plain folder opens, a junction to a folder outside
is refused, a junction to a folder inside opens, and a reparse point that is not a link (a
cloud placeholder, a deduplicated file) is not taken for one.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers import _duckdb_sandbox as sandbox  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    secure_duckdb_connect,
)

pytestmark = pytest.mark.integration

ON_WINDOWS = os.name == "nt"


@pytest.fixture(autouse=True)
def _no_earlier_check_stands() -> None:
    sandbox._CLEAN_CHECKS.clear()


@pytest.fixture
def folders(tmp_path: Path) -> dict:
    stacks = tmp_path / "stacks"
    (stacks / "loans" / "2024").mkdir(parents=True)
    (stacks / "ok.csv").write_text("n\n3\n", encoding="utf-8")
    vault = tmp_path / "vault"
    vault.mkdir()
    return {"stacks": stacks, "vault": vault}


def _open(folder: Path):
    return secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_dirs(folder))


def _junction(target: Path, name: Path) -> None:
    import _winapi  # type: ignore[import-not-found]  # Windows only; no administrator needed

    _winapi.CreateJunction(str(target), str(name))


def test_a_plain_folder_opens_and_reads(folders):
    con = _open(folders["stacks"])
    try:
        rows = con.execute(f"SELECT * FROM read_csv('{folders['stacks'].as_posix()}/ok.csv')")
        assert rows.fetchall() == [(3,)]
    finally:
        con.close()


@pytest.mark.skipif(not ON_WINDOWS, reason="a junction exists on Windows only")
def test_a_junction_to_a_folder_outside_is_refused(folders):
    _junction(folders["vault"], folders["stacks"] / "annex")
    with pytest.raises(DuckDBSandboxError) as refused:
        _open(folders["stacks"]).close()
    assert "annex" in refused.value.what and refused.value.fix


@pytest.mark.skipif(not ON_WINDOWS, reason="a junction exists on Windows only")
def test_a_junction_to_a_folder_inside_that_is_deep_enough_opens(folders):
    _junction(folders["stacks"] / "loans" / "2024", folders["stacks"] / "latest")
    _open(folders["stacks"]).close()


@pytest.mark.skipif(not ON_WINDOWS, reason="a junction exists on Windows only")
def test_a_junction_to_a_folder_higher_up_is_refused(folders):
    deep = folders["stacks"] / "a" / "b"
    deep.mkdir(parents=True)
    _junction(folders["stacks"] / "loans" / "2024", deep / "shortcut")
    with pytest.raises(DuckDBSandboxError):
        _open(folders["stacks"]).close()


class _Stat:
    def __init__(self, tag: int) -> None:
        self.st_reparse_tag = tag


class _ReparseEntry:
    """A directory entry as Windows reports it before Python 3.12 knows junctions."""

    def __init__(self, tag: int) -> None:
        self._tag = tag

    def is_symlink(self) -> bool:
        return False

    def stat(self, *, follow_symlinks: bool = True) -> _Stat:
        return _Stat(self._tag)


MOUNT_POINT = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT: a junction
SYMLINK = 0xA000000C  # IO_REPARSE_TAG_SYMLINK
CLOUD_FILE = 0x9000001A  # IO_REPARSE_TAG_CLOUD: an OneDrive placeholder
DEDUP = 0x80000013  # IO_REPARSE_TAG_DEDUP: a deduplicated file


@pytest.mark.parametrize(
    "tag, is_link",
    [(MOUNT_POINT, True), (SYMLINK, True), (CLOUD_FILE, False), (DEDUP, False), (0, False)],
    ids=["junction", "symlink", "cloud-placeholder", "dedup", "none"],
)
def test_only_a_junction_or_a_symlink_reparse_tag_is_a_link(tag, is_link):
    assert sandbox._reparse_tag_is_link(tag) is is_link


@pytest.mark.parametrize("tag, is_link", [(MOUNT_POINT, True), (CLOUD_FILE, False), (DEDUP, False)])
def test_an_entry_without_is_junction_is_judged_by_its_reparse_tag(monkeypatch, tag, is_link):
    monkeypatch.setattr(sandbox, "_ON_WINDOWS", True)
    assert sandbox._is_junction(_ReparseEntry(tag)) is is_link  # type: ignore[arg-type]


def test_the_reparse_tags_match_the_ones_the_stat_module_names():
    for name, expected in (
        ("IO_REPARSE_TAG_MOUNT_POINT", MOUNT_POINT),
        ("IO_REPARSE_TAG_SYMLINK", SYMLINK),
    ):
        if hasattr(stat, name):
            assert getattr(stat, name) == expected
