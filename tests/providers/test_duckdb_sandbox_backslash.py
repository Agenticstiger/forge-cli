# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

r"""forge gives DuckDB no local path with a backslash in it.

On macOS and Linux a backslash is a letter of a name. DuckDB 1.5 takes it for one, DuckDB 2 for
the separator of folders, so such a path is two files. These tests run on the installed DuckDB,
and the same rows hold on every version the CI matrix installs.
"""

from __future__ import annotations

import errno
import logging
import os
import subprocess
import sys
import threading
import unicodedata
from pathlib import Path
from typing import Any, List, Tuple

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.dbt.profiles import (  # noqa: E402
    DbtProfileError,
    DuckDBSite,
    _duckdb_database,
)
from fluid_build.providers import _duckdb_sandbox as sandbox  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    confine_declared,
    declared_output,
    secure_duckdb_connect,
)
from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator on Windows")

TWO = duckdb.__version__.startswith("2.")
ELSEWHERE = "a-row-of-another-folder"
OUTSIDE = ["..\\..\\outside/data.csv", "..\\..\\outside\\data.csv"]


@pytest.fixture
def product(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    sandbox._CLEAN_CHECKS.clear()
    home = tmp_path.resolve() / "ws" / "product"
    (home / "sub").mkdir(parents=True)
    (home / "own.csv").write_text("v\nown\n", encoding="utf-8")
    outside = tmp_path.resolve() / "outside"
    outside.mkdir()
    (outside / "data.csv").write_text(f"v\n{ELSEWHERE}\n", encoding="utf-8")
    monkeypatch.chdir(home)
    return home


def _outside(product: Path) -> Path:
    return product.parents[1] / "outside" / "data.csv"


def _read(con: Any, path: Any) -> List[Any]:
    return con.execute("SELECT v FROM read_csv(?)", [str(path)]).fetchall()


def _database(path: Path, value: str) -> None:
    con = duckdb.connect(str(path))
    con.execute(f"CREATE TABLE t AS SELECT '{value}' AS v")
    con.close()


# ── what a contract declares ────────────────────────────────────────────


@pytest.mark.parametrize(
    "declared", [*OUTSIDE, "out\\orders.csv", "sub/a\\b.csv", "in\\put", "data\\*.csv", "\\x.csv"]
)
def test_a_declared_path_with_a_backslash_is_refused(product: Path, declared: str) -> None:
    none = DuckDBAllowlist.none()
    for ask in (
        lambda: none.with_declared(declared, within=[product], base=product),
        lambda: none.with_one_file(f"{product}/{declared}", within=[product]),
        lambda: confine_declared(declared, within=[product], base=product),
    ):
        with pytest.raises(DuckDBSandboxError, match="write the path with '/'"):
            ask()


def test_the_way_on_is_said_where_only_the_reason_is_shown(product: Path) -> None:
    for within in ([product], [None]):
        file, why = declared_output("out\\orders.csv", within=within)
        assert file is None and "write the path with '/'" in (why or "")


def test_a_url_is_no_local_path() -> None:
    allow = DuckDBAllowlist.none().with_declared("s3://shelf/a\\b/", within=[])
    assert allow.remote_prefixes == ("s3://shelf/a\\b/",)


# ── what forge grants ───────────────────────────────────────────────────


def test_a_link_to_a_name_with_a_backslash_is_refused(product: Path) -> None:
    named = product / OUTSIDE[1][:-9]
    named.mkdir()
    (named / "data.csv").write_text("v\nown\n", encoding="utf-8")
    (product / "plain.csv").symlink_to(named / "data.csv")
    (product / "way").symlink_to(named)
    none = DuckDBAllowlist.none()
    for ask in (
        lambda: none.with_declared("plain.csv", within=[product], base=product),
        lambda: none.with_declared("way", within=[product], base=product),
        lambda: confine_declared("way/data.csv", within=[product], base=product),
        lambda: none.with_paths(product / "plain.csv"),
        lambda: none.with_dirs(product / "way"),
        lambda: none.with_paths(named / "data.csv"),
        lambda: none.with_dirs(named),
    ):
        with pytest.raises(DuckDBSandboxError, match="Rename|has a backslash"):
            ask()


def test_a_contract_in_a_folder_with_a_backslash_is_refused(product: Path) -> None:
    home = product / "in\\put"
    home.mkdir()
    (home / "a.csv").write_text("v\nown\n", encoding="utf-8")
    with pytest.raises(DuckDBSandboxError, match="has a backslash") as refused:
        DuckDBAllowlist.none().with_declared("a.csv", within=[home], base=home)
    assert "Rename the folder" in refused.value.fix


def test_ordinary_names_go_on(product: Path) -> None:
    home = product / "my product's [old] files"
    home.mkdir()
    for name in ("a file.csv", "it's.csv", "UPPER.csv", "a..b.csv"):
        (home / name).write_text("v\nown\n", encoding="utf-8")
        allow = DuckDBAllowlist.none().with_declared(name, within=[home], base=home)
        con = secure_duckdb_connect(allow=allow)
        assert _read(con, home / name) == [("own",)]
        con.close()


def test_a_file_that_a_pattern_finds_may_have_a_backslash(product: Path) -> None:
    (product / "sub" / "a\\b.csv").write_text("v\none\n", encoding="utf-8")
    (product / "sub" / "c.csv").write_text("v\ntwo\n", encoding="utf-8")
    allow = DuckDBAllowlist.none().with_declared("sub/*.csv", within=[product], base=product)
    con = secure_duckdb_connect(allow=allow)
    # DuckDB 2 leaves such a file out of what a pattern finds, without a word.
    found = [("two",)] if TWO else [("one",), ("two",)]
    assert sorted(_read(con, product / "sub" / "*.csv")) == found
    con.close()


# ── the read-back ───────────────────────────────────────────────────────


class _Reporting:
    """A connection that reports ``paths`` as the allowed ones."""

    def __init__(self, *paths: str, databases: Tuple[str, ...] = ()) -> None:
        self._paths = list(paths)
        self._databases = databases

    def execute(self, sql: str) -> "_Reporting":
        databases = [(path,) for path in self._databases]
        self._rows = databases if "duckdb_databases" in sql else [(self._paths,)]
        return self

    def fetchall(self) -> List[Any]:
        return self._rows


def test_the_read_back_knows_what_was_asked_for(product: Path) -> None:
    own, extra = str(product / "own.csv"), str(_outside(product))
    allow = DuckDBAllowlist.none().with_paths(own)
    sandbox._refuse_ungranted_paths(_Reporting(own), allow, ())
    sandbox._refuse_ungranted_paths(_Reporting(own, extra), allow, (extra,))
    with pytest.raises(DuckDBSandboxError, match="did not ask for"):
        sandbox._refuse_ungranted_paths(_Reporting(own, extra), allow, ())


def test_the_log_of_a_linked_database_is_known(product: Path) -> None:
    (product / "real.db").touch()
    link = product / "link.db"
    link.symlink_to(product / "real.db")
    reported = _Reporting(str(link), f"{link}.wal", f"{link}.wal.recovery", databases=(str(link),))
    sandbox._refuse_ungranted_paths(reported, DuckDBAllowlist.none(), ())
    other = _Reporting(str(product / "other.wal"), databases=(str(link),))
    with pytest.raises(DuckDBSandboxError, match="did not ask for"):
        sandbox._refuse_ungranted_paths(other, DuckDBAllowlist.none(), ())


@pytest.mark.parametrize("declared", ["NFC", "NFD"])
@pytest.mark.parametrize("stored", ["NFC", "NFD"])
def test_the_form_of_an_accent_is_no_other_file(product: Path, declared: str, stored: str) -> None:
    names = {form: unicodedata.normalize(form, "caf\u00e9.csv") for form in ("NFC", "NFD")}
    (product / names[stored]).write_text("v\nown\n", encoding="utf-8")
    if not (product / names[declared]).exists():
        pytest.skip("two files on this file system")
    allow = DuckDBAllowlist.none().with_declared(names[declared], within=[product], base=product)
    con = secure_duckdb_connect(allow=allow)
    con.close()


# ── folders and links whose name DuckDB 2 reads as another path ─────────


def _run(con: Any, sql: str) -> List[Any]:
    """``sql`` as every place that runs contract SQL runs it."""
    sandbox.confine_connection_sql(con, sql)
    return con.execute(sql).fetchall()


def _refused(allow: DuckDBAllowlist, sql: str = "SELECT 1") -> None:
    con = secure_duckdb_connect(allow=allow)
    try:
        if TWO:
            with pytest.raises(DuckDBSandboxError, match="with a backslash in its name"):
                _run(con, sql)
        else:
            _run(con, "SELECT 1")  # DuckDB 1.5 checks the path that it opens
    finally:
        con.close()


@pytest.mark.parametrize("name", ["a\\a\\a\\a\\a\\a", "sub/x\\y", "sub\\f", "..\\z"])
@pytest.mark.parametrize("grant", ["file", "folder"])
def test_a_folder_with_a_backslash_stops_contract_sql(product: Path, name: str, grant: str) -> None:
    (product / name).mkdir()
    none = DuckDBAllowlist.none()
    _refused(none.with_dirs(product) if grant == "folder" else none.with_paths("own.csv"))


def test_a_link_with_a_backslash_stops_it_wherever_it_leads(product: Path) -> None:
    (product / "sub" / "a\\b.csv").symlink_to(product / "own.csv")
    _refused(DuckDBAllowlist.none().with_dirs(product))


def test_no_file_outside_is_read_through_such_a_folder(product: Path) -> None:
    """Six names for DuckDB, one for the file system: three steps up are inside and outside."""
    (product / "a\\a\\a\\a\\a\\a").mkdir()
    sql = "SELECT v FROM read_csv('a\\a\\a\\a\\a\\a' || '/../../../outside/data.csv')"
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(product))
    with pytest.raises((DuckDBSandboxError, duckdb.Error)):
        _run(con, sql)
    con.close()


def test_the_whole_repository_is_looked_at(product: Path) -> None:
    repository = product.parent
    (repository / ".git").mkdir()
    (repository / "other" / "deep" / "..\\product\\a\\a").mkdir(parents=True)
    _refused(DuckDBAllowlist.none().with_dirs(product))


def test_a_submodule_is_looked_at_with_the_repository_around_it(product: Path) -> None:
    (product.parent / ".git").mkdir()
    (product / ".git").write_text("gitdir: ../.git/modules/product\n", encoding="utf-8")
    (product.parent / "a\\b").mkdir()
    _refused(DuckDBAllowlist.none().with_dirs(product))


@pytest.mark.parametrize("checkout", [True, False], ids=["a repository", "none"])
def test_a_home_folder_that_is_a_repository_counts_only_alone(
    product: Path, monkeypatch: pytest.MonkeyPatch, checkout: bool
) -> None:
    """Settings kept in git make ``$HOME`` the outermost checkout; one below it comes first."""
    home = product.parents[1]
    monkeypatch.setenv("HOME", str(home))
    (home / ".git").mkdir()
    (home / "music" / "a\\b").mkdir(parents=True)
    if checkout:
        (product / ".git").mkdir()
    allow = DuckDBAllowlist.none().with_dirs(product / "sub")
    if not checkout:  # then the home folder is the repository the contract is in
        _refused(allow)
        return
    con = secure_duckdb_connect(allow=allow)
    assert _run(con, "SELECT 1") == [(1,)]
    con.close()
    (product / "a\\b").mkdir()
    sandbox.folders_may_have_changed()
    _refused(allow)


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
def test_a_home_folder_that_is_too_large_says_git_init_first(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = product.parents[1]
    monkeypatch.setenv("HOME", str(home))
    (home / ".git").mkdir()
    for number in range(30):
        (home / f"photo-{number}").touch()
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(product))
    monkeypatch.setenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV, "20")
    with pytest.raises(DuckDBSandboxError, match="more than 20") as refused:
        _run(con, "SELECT 1")
    fix = refused.value.fix
    assert repr(str(product)) in fix[: fix.index(sandbox.LINK_WALK_MAX_ENTRIES_ENV)]
    assert fix.index("git init") < fix.index(sandbox.LINK_WALK_MAX_ENTRIES_ENV)
    assert fix.index(sandbox.LINK_WALK_MAX_ENTRIES_ENV) < fix.index("duckdb<2")
    con.close()


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
def test_a_database_below_a_home_folder_in_git_names_its_own_folder(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project is a repository already, so "git init" there would not help."""
    home = product.parents[1]
    monkeypatch.setenv("HOME", str(home))
    (home / ".git").mkdir()
    (product / ".git").mkdir()
    (home / "data").mkdir()
    (home / "music" / "a\\b").mkdir(parents=True)
    _database(home / "data" / "d.duckdb", "own")

    def refusal(allow: DuckDBAllowlist) -> str:
        with pytest.raises(DuckDBSandboxError) as refused:
            secure_duckdb_connect(
                home / "data" / "d.duckdb",
                allow=allow,
                read_only=True,
                contract_dir=product,
            )
        return refused.value.fix

    said = f"'git init' in the project that {str(home / 'data')!r}"
    none = DuckDBAllowlist.none()
    assert said in refusal(none)
    assert said in refusal(none.with_dirs(product))  # the project comes first, and is not named
    monkeypatch.setenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV, "3")
    assert said in refusal(none)
    monkeypatch.delenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV)
    (home / "data" / ".git").mkdir()  # what the message says
    con = secure_duckdb_connect(
        home / "data" / "d.duckdb",
        allow=DuckDBAllowlist.none(),
        read_only=True,
        contract_dir=product,
    )
    assert _run(con, "SELECT v FROM t") == [("own",)]
    con.close()


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
@pytest.mark.parametrize(
    "number, platform, passes",
    [
        (errno.EPERM, "darwin", True),  # the Trash, for a terminal without full disk access
        (errno.EPERM, "linux", False),
        (errno.EIO, "darwin", False),
    ],
)
def test_a_folder_that_macos_keeps_to_itself_is_passed_over(
    product: Path, monkeypatch: pytest.MonkeyPatch, number: int, platform: str, passes: bool
) -> None:
    real = os.scandir

    def scandir(path: Any) -> Any:
        if str(path).endswith("sub"):
            raise OSError(number, os.strerror(number))
        return real(path)

    monkeypatch.setattr(sandbox.os, "scandir", scandir)
    monkeypatch.setattr(sandbox.sys, "platform", platform)
    if passes:
        assert sandbox._look_at_names(str(product), 100, 100, deep=True) == 98
        return
    with pytest.raises(DuckDBSandboxError, match="cannot be listed") as refused:
        sandbox._look_at_names(str(product), 100, 100, deep=True)
    assert os.strerror(number) in str(refused.value)
    assert "duckdb<2" in refused.value.fix


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
def test_a_folder_too_deep_to_be_listed_is_not_passed_over(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(90):  # one name at a time: the whole path is longer than a call takes
        os.mkdir("d" * 60)
        monkeypatch.chdir("d" * 60)
    os.mkdir("a\\b")
    monkeypatch.chdir(product)
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(product))
    with pytest.raises(DuckDBSandboxError):
        _run(con, "SELECT 1")
    con.close()


@pytest.mark.parametrize("around", ["a home folder that is the repository", "a workspace"])
@pytest.mark.parametrize("brought", ["a folder named .hg", "a submodule"])
def test_what_came_with_the_repository_does_not_stand_for_one(
    product: Path, monkeypatch: pytest.MonkeyPatch, around: str, brought: str
) -> None:
    top = product.parent
    if around == "a workspace":
        (top / "fluid.workspace.yaml").write_text("{}\n", encoding="utf-8")
    else:
        monkeypatch.setenv("HOME", str(top))
        (top / ".git").mkdir()
    if brought == "a submodule":
        (product / ".git").write_text("gitdir: ../.git/modules/product\n", encoding="utf-8")
    else:
        (product / ".hg").mkdir()
    (top / "other" / "deep" / "a\\b").mkdir(parents=True)
    _refused(DuckDBAllowlist.none().with_dirs(product))


@pytest.mark.parametrize("clone", ["outside the home folder", "in the home folder"])
def test_a_worktree_or_clone_of_its_own_ends_the_repository(
    product: Path, monkeypatch: pytest.MonkeyPatch, clone: str
) -> None:
    home = product.parent
    monkeypatch.setenv("HOME", str(home))
    (home / ".git").mkdir()
    (home / "music" / "a\\b").mkdir(parents=True)
    place = product.parents[1] if clone == "outside the home folder" else home / "src"
    elsewhere = place / "clone" / ".git" / "worktrees" / "product"
    (product / ".git").write_text(f"gitdir: {elsewhere}\n", encoding="utf-8")
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(product))
    assert _run(con, "SELECT 1") == [(1,)]
    con.close()


def test_a_submodule_in_a_worktree_counts_with_that_worktree(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree, home = product.parent, product.parents[1]
    monkeypatch.setenv("HOME", str(home))
    (home / ".git").mkdir()
    git = home / "src" / "clone" / ".git" / "worktrees" / "tree"
    (git / "modules" / "product").mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {git}\n", encoding="utf-8")
    (product / ".git").write_text(f"gitdir: {git}/modules/product\n", encoding="utf-8")
    (worktree / "other" / "deep" / "a\\b").mkdir(parents=True)
    _refused(DuckDBAllowlist.none().with_dirs(product))


def test_without_a_repository_the_home_folder_s_own_entries_are_looked_at(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = product.parents[1]
    monkeypatch.setenv("HOME", str(home))
    (home / "a\\b").mkdir()
    _refused(DuckDBAllowlist.none().with_dirs(product))


def test_without_a_repository_the_folders_above_are_looked_at(product: Path) -> None:
    (product.parent / "a\\b").mkdir()
    _refused(DuckDBAllowlist.none().with_dirs(product))


def test_the_folders_of_consumed_products_are_looked_at(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = product.parents[1] / "elsewhere" / "upstream"
    (upstream / "sales").mkdir(parents=True)
    (upstream / ".git").mkdir()
    (upstream / "docs" / "a\\b").mkdir(parents=True)
    monkeypatch.setenv("FLUID_UPSTREAM_CONTRACTS", str(upstream / "sales"))
    _refused(DuckDBAllowlist.none().with_dirs(product))


def _git(top: Path) -> None:
    (top / ".git" / "refs").mkdir(parents=True)


def _honest_submodule(product: Path) -> None:
    _git(product.parent)
    (product / ".git").write_text("gitdir: ../.git/modules/product\n", encoding="utf-8")


def _honest_worktree_below_a_git_home(product: Path) -> None:
    _git(product.parents[1])
    elsewhere = product.parents[1].parent / "clone" / ".git" / "worktrees" / "product"
    (product / ".git").write_text(f"gitdir: {elsewhere}\n", encoding="utf-8")


def _honest_worktree_beside_its_clone_in_a_git_home(product: Path) -> None:
    _git(product.parents[1])
    clone = product.parent / "clone"
    _git(clone)
    git = clone / ".git" / "worktrees" / "product"
    (product / ".git").write_text(f"gitdir: {git}\n", encoding="utf-8")
    (product.parents[1] / "music" / "a\\b").mkdir(parents=True)


def _honest_workspace(product: Path) -> None:
    (product.parent / "fluid.workspace.yaml").write_text("{}\n", encoding="utf-8")


def _honest_mercurial_clone_in_a_workspace(product: Path) -> None:
    _honest_workspace(product)
    (product / ".hg" / "store").mkdir(parents=True)


@pytest.mark.parametrize(
    "layout",
    [
        lambda product: _git(product),
        lambda product: _git(product.parent),
        lambda product: _git(product.parents[1]),
        lambda product: (product / ".hg" / "store").mkdir(parents=True),
        lambda product: None,
        _honest_submodule,
        _honest_worktree_below_a_git_home,
        _honest_worktree_beside_its_clone_in_a_git_home,
        _honest_workspace,
        _honest_mercurial_clone_in_a_workspace,
    ],
    ids=[
        "a repository",
        "a folder of a repository",
        "a home folder that is the repository",
        "a Mercurial clone",
        "no repository",
        "a submodule",
        "a worktree below a home folder in git",
        "a worktree beside its clone, both below a home folder in git",
        "a workspace",
        "a Mercurial clone in a workspace",
    ],
)
@pytest.mark.parametrize("database", ["none", "in the project", "elsewhere"])
def test_an_ordinary_project_runs_its_sql(
    product: Path, monkeypatch: pytest.MonkeyPatch, layout: Any, database: str
) -> None:
    """Beside a neighbour with packages, links and a data file with a backslash in its name."""
    monkeypatch.setenv("HOME", str(product.parents[1]))
    layout(product)
    packages = product.parent / "neighbour" / "node_modules" / "@scope" / "a..b [1]"
    packages.mkdir(parents=True)
    (packages / "index.js").touch()
    (packages.parent / "link").symlink_to(packages)
    (product.parent / "neighbour" / "a\\b.csv").touch()
    if database == "none":
        con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(product))
        assert _run(con, f"SELECT v FROM read_csv('{product}/own.csv')") == [("own",)]
        con.close()
        return
    folder = product if database == "in the project" else product.parents[1] / "data"
    folder.mkdir(exist_ok=True)
    if database == "elsewhere" and (product.parents[1] / "music").exists():
        _git(folder)  # else the home folder is what the database came with
    file = folder / "d.duckdb"
    _database(file, "own")
    con = duckdb.connect(str(file))
    con.execute("CREATE VIEW w AS SELECT v FROM t")
    con.close()
    con = secure_duckdb_connect(
        file, allow=DuckDBAllowlist.none(), read_only=True, contract_dir=product
    )
    assert _run(con, "SELECT v FROM w") == [("own",)]
    con.close()


def test_a_repository_without_such_a_name_goes_on(product: Path) -> None:
    (product.parent / ".git").mkdir()
    (product.parent / "other").mkdir()
    (product.parent / "other" / "a\\file.csv").write_text("v\n", encoding="utf-8")
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(product))
    assert _run(con, f"SELECT v FROM read_csv('{product}/own.csv')") == [("own",)]
    con.close()


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
def test_a_repository_that_is_too_large_is_refused_and_not_let_through(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (product.parent / ".git").mkdir()
    for number in range(30):
        (product.parent / f"padding-{number}").touch()
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(product))
    monkeypatch.setenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV, "20")
    with pytest.raises(DuckDBSandboxError, match="more than 20") as refused:
        _run(con, "SELECT 1")
    assert "git init" not in refused.value.fix  # it is a repository
    assert sandbox.LINK_WALK_MAX_ENTRIES_ENV in refused.value.fix
    assert "duckdb<2" in refused.value.fix
    con.close()


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
def test_a_folder_made_by_a_step_of_the_run_is_seen(product: Path) -> None:
    allow = DuckDBAllowlist.none().with_dirs(product)
    con = secure_duckdb_connect(allow=allow)
    _run(con, "SELECT 1")
    (product / "made\\by a tool").mkdir()
    sandbox.folders_may_have_changed()
    with pytest.raises(DuckDBSandboxError, match="with a backslash in its name"):
        _run(con, "SELECT 1")
    con.close()


# ── a database that DuckDB opens itself ─────────────────────────────────


@pytest.mark.parametrize("name", ["..\\..\\outside/db.duckdb", "sub\\my.duckdb", "way/db.duckdb"])
def test_a_database_with_a_backslash_in_its_path_is_not_opened(product: Path, name: str) -> None:
    _database(_outside(product).with_name("db.duckdb"), ELSEWHERE)
    named = product / OUTSIDE[1][:-9]
    named.mkdir()
    (product / "way").symlink_to(named)
    before = sorted(product.rglob("*"))
    with pytest.raises(DuckDBSandboxError, match="has a backslash"):
        secure_duckdb_connect(f"{product}/{name}", allow=DuckDBAllowlist.none())
    assert sorted(product.rglob("*")) == before


def test_a_database_and_an_attached_one_go_on(product: Path) -> None:
    file = product / "plain.duckdb"
    for _ in range(2):
        con = secure_duckdb_connect(file, allow=DuckDBAllowlist.none())
        con.execute("CREATE OR REPLACE TABLE t AS SELECT 1 AS v")
        con.close()
    (product / "link.duckdb").symlink_to(file)
    for path in (file, product / "link.duckdb"):
        con = secure_duckdb_connect(
            allow=DuckDBAllowlist.none(),
            before_lock=lambda c, path=path: c.execute(f"ATTACH '{path}' AS d (READ_ONLY)"),
        )
        assert con.execute("SELECT v FROM d.t").fetchall() == [(1,)]
        con.close()
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    con.close()


def test_a_served_database_stays_below_the_readable_paths(product: Path) -> None:
    from fluid_build.output_ports.mcp.drivers.duckdb import DuckDBDriver

    _database(_outside(product).with_name("db.duckdb"), ELSEWHERE)
    location = {"table": "t", "dbFile": f"{product}/..\\..\\outside/db.duckdb"}
    expose = {
        "exposeId": "names",
        "binding": {"platform": "local", "format": "other", "location": location},
        "contract": {"schema": [{"name": "v", "type": "string"}]},
    }
    driver = DuckDBDriver(expose=expose, contract={"exposes": [expose]}, readable_paths=(product,))
    with pytest.raises(DuckDBSandboxError, match="has a backslash"):
        driver._get_connection()


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 checks the path that it opens")
def test_the_views_of_a_database_file_are_contract_sql_too(product: Path) -> None:
    """DuckDB lets SQL on a database file read that file, and so any path it takes for it."""
    from fluid_build.output_ports.mcp.drivers.duckdb import DuckDBDriver

    file = product / "d.duckdb"
    (product / "x\\..\\d.duckdb").symlink_to(_outside(product))
    con = duckdb.connect(str(file))
    con.execute(f"CREATE VIEW w AS SELECT content AS v FROM read_text('{product}/x\\..\\d.duckdb')")
    con.close()
    with pytest.raises(DuckDBSandboxError, match="with a backslash in its name"):
        secure_duckdb_connect(file, allow=DuckDBAllowlist.none(), read_only=True)
    expose = {
        "exposeId": "names",
        "binding": {
            "platform": "local",
            "format": "other",
            "location": {"table": "w", "dbFile": str(file)},
        },
        "contract": {"schema": [{"name": "v", "type": "string"}]},
    }
    driver = DuckDBDriver(expose=expose, contract={"exposes": [expose]}, readable_paths=(product,))
    with pytest.raises(DuckDBSandboxError, match="with a backslash in its name"):
        driver._get_connection()


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 checks the path that it opens")
def test_a_database_elsewhere_is_opened_with_a_look_at_the_contract_s_folder(product: Path) -> None:
    from fluid_build.output_ports.mcp.drivers.duckdb import DuckDBDriver

    data = product.parents[1] / "data"
    data.mkdir()
    _database(data / "w.duckdb", "own")
    (product.parent / ".git").mkdir()
    (product.parent / "other" / "a\\b").mkdir(parents=True)
    location = {"table": "t", "dbFile": str(data / "w.duckdb")}
    expose = {
        "exposeId": "names",
        "binding": {"platform": "local", "format": "other", "location": location},
        "contract": {"schema": [{"name": "v", "type": "string"}]},
    }
    driver = DuckDBDriver(expose=expose, contract={"exposes": [expose]}, readable_paths=(data,))
    driver.contract_dir = product
    with pytest.raises(DuckDBSandboxError, match="with a backslash in its name"):
        driver._get_connection()

    provider = LocalValidationProvider({"base_dir": str(product)})
    with pytest.raises(DuckDBSandboxError, match="with a backslash in its name"):
        provider._connect(str(data / "w.duckdb"), allow=DuckDBAllowlist.none(), read_only=True)


def test_the_server_tells_the_driver_where_the_contract_is(product: Path) -> None:
    from types import SimpleNamespace

    from fluid_build.output_ports.mcp import server

    expose = {
        "exposeId": "names",
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"table": "t", "path": "own.csv"},
        },
        "contract": {"schema": [{"name": "v", "type": "string"}]},
    }
    contract = {"id": "library.names_v1", "exposes": [expose]}
    policy = SimpleNamespace(
        readable_paths=(product,), contract_path=product / "contract.fluid.yaml"
    )
    state = object.__new__(server.SessionState)
    state.__dict__.update(
        driver=None,
        expose=expose,
        contract=contract,
        logger=logging.getLogger("test"),
        policy=policy,
        query_timeout_seconds=5.0,
        _building_driver=threading.Lock(),
    )
    driver = state.get_driver()
    assert driver.contract_dir == product


def test_a_look_that_a_step_ended_during_is_not_remembered(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    look = sandbox._look_at_names

    def slow(*args: Any, **kwargs: Any) -> int:
        left = look(*args, **kwargs)
        sandbox.folders_may_have_changed()  # another thread's build ends here
        return left

    monkeypatch.setattr(sandbox, "_look_at_names", slow)
    sandbox._refuse_backslash_names(DuckDBAllowlist.none().with_dirs(product))
    assert not [key for key in sandbox._CLEAN_CHECKS if str(key[0]).startswith("names")]


def test_a_link_check_that_a_step_ended_during_is_not_remembered(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    walk = sandbox._walk_folder

    def slow(*args: Any, **kwargs: Any) -> Any:
        walk(*args, **kwargs)
        sandbox.folders_may_have_changed()

    monkeypatch.setattr(sandbox, "_walk_folder", slow)
    sandbox._refuse_outward_links(DuckDBAllowlist.none().with_dirs(product))
    assert not sandbox._CLEAN_CHECKS


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
def test_a_look_is_not_repeated_for_the_same_grants(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow = DuckDBAllowlist.none().with_dirs(product)
    sandbox._refuse_backslash_names(allow)
    monkeypatch.setattr(sandbox, "_look_at_names", lambda *a, **k: pytest.fail("looked again"))
    monkeypatch.setattr(sandbox, "_repositories_of", lambda *a: pytest.fail("looked again"))
    sandbox._refuse_backslash_names(allow)


def test_a_sqlite_file_with_a_backslash_is_not_attached() -> None:
    from fluid_build.cli.discover._jdbc_introspect import _attach_string_sqlite

    with pytest.raises(DuckDBSandboxError, match="has a backslash") as refused:
        _attach_string_sqlite({"path": "/shelf/..\\x.db"}, "s")
    assert "write '/' instead" in refused.value.fix


@pytest.mark.parametrize("container", [False, True])
@pytest.mark.parametrize("path", ["target\\dev.duckdb", "..\\..\\dbt.duckdb", "way/dbt.duckdb"])
def test_dbt_gets_no_database_with_a_backslash(product: Path, path: str, container: bool) -> None:
    (product / "a\\b").mkdir()
    (product / "way").symlink_to(product / "a\\b")
    site = DuckDBSite(product, product, product, lambda: container)
    if container and "\\" not in path:
        assert _duckdb_database({"id": "b"}, "path", path, site, path) == path
        return
    with pytest.raises(DbtProfileError, match="backslash"):
        _duckdb_database({"id": "b"}, "path", path, site, path)


def test_dbt_gets_no_default_database_in_a_folder_with_a_backslash(product: Path) -> None:
    home = product / "x\\..\\..\\far"
    home.mkdir()
    with pytest.raises(DbtProfileError, match="backslash"):
        _duckdb_database({"id": "b"}, "path", None, DuckDBSite(home, home, home, bool), None)
    assert not (home / "target").exists()


# ── through the command ─────────────────────────────────────────────────


def _contract(sql: str, path: str) -> str:
    return yaml.safe_dump(
        {
            "fluidVersion": "0.7.5",
            "kind": "DataProduct",
            "id": "library.names_v1",
            "name": "Names",
            "description": "The names of a library's shelves",
            "domain": "Library",
            "metadata": {"layer": "Bronze", "owner": {"team": "library"}},
            "builds": [
                {
                    "id": "names",
                    "pattern": "embedded-logic",
                    "engine": "sql",
                    "properties": {
                        "sql": sql,
                        "parameters": {"inputs": [{"name": "shelves", "path": path}]},
                    },
                    "outputs": ["copied"],
                }
            ],
            "exposes": [
                {
                    "exposeId": "copied",
                    "title": "Copied",
                    "version": "1.0.0",
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "csv",
                        "location": {"path": "out/copied.csv"},
                    },
                    "contract": {"schema": [{"name": "v", "type": "string"}]},
                }
            ],
        }
    )


def _apply(product: Path) -> "subprocess.CompletedProcess[str]":
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLUID_")}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "apply", "contract.fluid.yaml", "--yes"],
        cwd=product,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


@pytest.mark.skipif(not TWO, reason="DuckDB 1.5 needs no such look")
def test_a_folder_made_by_an_earlier_build_stops_the_next_one(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argparse import Namespace

    from fluid_build.build_runners import base
    from fluid_build.build_runners.python import runner as python_runner

    allow, seen = DuckDBAllowlist.none().with_dirs(product), []

    def build(one: Any, *_args: Any, **_kwargs: Any) -> int:
        con = secure_duckdb_connect(allow=allow)
        try:
            _run(con, "SELECT 1")
            seen.append(one["id"])
        except DuckDBSandboxError:
            seen.append("refused")
            return 1
        finally:
            con.close()
        (product / "made\\by a tool").mkdir()
        return 0

    file = product / "contract.fluid.yaml"
    file.touch()
    script = {"engine": "python", "repository": ".", "properties": {"model": "run"}}
    contract = {"id": "library.x", "builds": [{"id": n, **script} for n in ("first", "second")]}
    monkeypatch.setattr(base, "load_contract_with_overlay", lambda *_a, **_k: contract)
    monkeypatch.setattr(python_runner, "execute_build", build)
    monkeypatch.setattr(python_runner, "resolve_script_path", lambda *_a, **_k: file)
    options = {"contract": str(file), "build_id": None, "dry_run": False, "fail_fast": False}
    args = Namespace(**options, delay=0, no_output=True, env=None)
    base.run_builds_from_args(args, logging.getLogger("test"))
    assert seen == ["first", "refused"]


@pytest.mark.parametrize("path", ["own.csv", *OUTSIDE])
def test_apply_copies_no_file_from_outside(product: Path, path: str) -> None:
    folder = product if path == "own.csv" else _outside(product).parent
    name = "own" if path == "own.csv" else "data"
    sql = f"SELECT v FROM read_csv('{folder}/{name[:2]}' || '{name[2:]}.csv')"
    (product / "contract.fluid.yaml").write_text(_contract(sql, path), encoding="utf-8")
    done = _apply(product)
    copied = product / "out" / "copied.csv"
    if path == "own.csv":
        assert done.returncode == 0, done.stderr[-2000:]
        assert "own" in copied.read_text(encoding="utf-8")
        return
    assert done.returncode != 0
    assert "write the path with '/'" in " ".join((done.stdout + done.stderr).split())
    assert not copied.exists()


@pytest.mark.parametrize("folder", ["a\\a\\a\\a\\a\\a", "../other/..\\product\\a\\a\\a\\a"])
def test_apply_copies_no_file_through_a_folder_of_the_repository(
    product: Path, folder: str
) -> None:
    (product.parent / ".git").mkdir()
    (product.parent / "other").mkdir()
    (product / folder).mkdir()
    sql = f"SELECT v FROM read_csv('{product}/{folder}' || '/../../../outside/data.csv')"
    (product / "contract.fluid.yaml").write_text(_contract(sql, "own.csv"), encoding="utf-8")
    done = _apply(product)
    assert done.returncode != 0
    copied = product / "out" / "copied.csv"
    assert not copied.exists() or ELSEWHERE not in copied.read_text(encoding="utf-8")
