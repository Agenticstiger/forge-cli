# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A sandboxed DuckDB connection refuses a folder whose links lead outside it.

Before ``secure_duckdb_connect`` opens a connection it walks every folder the
connection may read or write, without following links. It refuses when a link
inside leads outside every allowed folder, leads to a folder higher up than the
link itself, or dangles, and when a link above an allowed folder leads outside to
a place holding a path like the folder's own. These tests run on the installed
DuckDB, so the same rows hold on every version the CI matrix installs.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Dict

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers import _duckdb_sandbox as sandbox  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    secure_duckdb_connect,
)

pytestmark = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt", reason="needs POSIX symbolic links"
)


@pytest.fixture(autouse=True)
def _no_earlier_check_stands() -> None:
    """Every test starts without a clean check remembered from another."""
    sandbox._CLEAN_CHECKS.clear()


BORROWED = "BORROWED-ROW-4711"  # pragma: allowlist secret


@pytest.fixture
def shelf(tmp_path: Path) -> Dict[str, Path]:
    """A library's data folder (``stacks``) beside a folder the library does not share."""
    stacks = tmp_path / "stacks"
    (stacks / "loans" / "2024").mkdir(parents=True)
    (stacks / "loans" / "2024" / "march.csv").write_text("n\n1\n", encoding="utf-8")
    (stacks / "ok.csv").write_text("n\n3\n", encoding="utf-8")
    vault = tmp_path / "vault"
    (vault / "inner").mkdir(parents=True)
    (vault / "borrowers.csv").write_text(f"name\n{BORROWED}\n", encoding="utf-8")
    (vault / "inner" / "x.csv").write_text("n\n2\n", encoding="utf-8")
    return {"base": tmp_path, "stacks": stacks, "vault": vault}


def _open(*dirs: Path):
    return secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_dirs(*dirs))


def _refused(*dirs: Path) -> DuckDBSandboxError:
    with pytest.raises(DuckDBSandboxError) as caught:
        _open(*dirs).close()
    return caught.value


def test_a_folder_without_links_opens(shelf):
    con = _open(shelf["stacks"])
    try:
        assert con.execute(f"SELECT * FROM read_csv('{shelf['stacks']}/ok.csv')").fetchall()
    finally:
        con.close()


def test_a_folder_link_that_leads_outside_is_refused(shelf):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    refused = _refused(shelf["stacks"])
    assert "annex" in refused.what
    assert refused.fix
    assert refused.code == "DuckDBSandboxError"
    # The refusal names the link where the contract's author put it, never where it leads.
    assert "vault" not in f"{refused.what} {refused.why} {refused.fix}"


def test_the_local_folder_a_remote_prefix_is_also_read_as_is_checked(shelf, monkeypatch):
    """``s3://stacks/`` names the folder ``s3:/stacks`` below the working directory too."""
    here = shelf["base"] / "branch"
    (here / "s3:" / "stacks").mkdir(parents=True)
    os.symlink(shelf["vault"] / "inner", here / "s3:" / "stacks" / "annex")
    monkeypatch.chdir(here)
    allow = DuckDBAllowlist.none().with_dirs(shelf["stacks"]).with_remote("s3://stacks/")
    with pytest.raises(DuckDBSandboxError) as refused:
        secure_duckdb_connect(":memory:", allow=allow).close()
    assert "annex" in refused.value.what


def test_a_remote_prefix_with_no_local_folder_adds_nothing_to_walk(shelf, monkeypatch):
    monkeypatch.chdir(shelf["base"])
    allow = DuckDBAllowlist.none().with_dirs(shelf["stacks"]).with_remote("s3://stacks/")
    secure_duckdb_connect(":memory:", allow=allow).close()


def test_the_plugin_cache_links_of_a_stack_under_dot_fluid_are_not_walked(shelf):
    """With a shared plugin cache the stack's ``.terraform`` holds links forge made."""
    cache = shelf["base"] / "cache" / "aws"
    cache.mkdir(parents=True)
    providers = shelf["stacks"] / ".fluid" / "iac" / "aws" / "p1" / ".terraform" / "providers"
    providers.mkdir(parents=True)
    os.symlink(cache, providers / "darwin_arm64")
    _open(shelf["stacks"]).close()


@pytest.mark.parametrize("tail", ["x.csv", "../x.csv", "../../../../x.csv"])
def test_a_literal_path_through_a_link_in_the_skipped_folder_is_still_refused(shelf, tail):
    """The folder is not walked, but the path the SQL names is read as the file system does."""
    cache = shelf["base"] / "cache" / "aws"
    cache.mkdir(parents=True)
    (cache / "x.csv").write_text("n\n9\n", encoding="utf-8")
    providers = shelf["stacks"] / ".fluid" / "iac" / "aws" / "p1" / ".terraform" / "providers"
    providers.mkdir(parents=True)
    os.symlink(cache, providers / "darwin_arm64")
    con = _open(shelf["stacks"])
    try:
        sql = f"SELECT * FROM read_csv('{providers}/darwin_arm64/{tail}')"
        with pytest.raises(DuckDBSandboxError):
            sandbox.confine_connection_sql(con, sql)
    finally:
        con.close()


@pytest.mark.parametrize(
    ("link", "said"),
    [
        ("lab/.terraform/providers/x", "TF_DATA_DIR"),
        ("web/node_modules/b", "--node-linker=hoisted"),
        ("shop/dbt_packages/core", "local: <a path inside the project>"),
        ("bazel-out/k8-fastbuild", "--symlink_prefix=/"),
        ("result", "--no-link"),
        (".direnv/flake", "--no-link"),
    ],
)
def test_a_link_a_build_tool_makes_is_refused_with_the_way_around_it(shelf, link, said):
    target = shelf["stacks"] / link
    target.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(shelf["vault"] / "inner", target)
    refused = _refused(shelf["stacks"])
    assert said in refused.fix


def test_a_link_with_no_tool_behind_it_gets_the_plain_fix(shelf):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    assert "TF_DATA_DIR" not in _refused(shelf["stacks"]).fix


def test_a_terraform_folder_elsewhere_is_walked(shelf):
    cache = shelf["base"] / "cache" / "aws"
    cache.mkdir(parents=True)
    providers = shelf["stacks"] / "stack" / ".terraform" / "providers"
    providers.mkdir(parents=True)
    os.symlink(cache, providers / "darwin_arm64")
    assert "darwin_arm64" in _refused(shelf["stacks"]).what


def test_a_folder_link_that_leads_outside_is_refused_deep_inside_the_folder(shelf):
    deep = shelf["stacks"] / "loans" / "2024"
    os.symlink(shelf["vault"], deep / "annex")
    assert "annex" in _refused(shelf["stacks"]).what


def test_a_link_to_the_folder_above_is_refused(shelf):
    os.symlink(shelf["base"], shelf["stacks"] / "up")
    assert "up" in _refused(shelf["stacks"]).what


def test_a_folder_link_that_climbs_out_after_it_is_refused(shelf):
    """The link leads inside, but to a folder higher up than the link itself."""
    deep = shelf["stacks"] / "a" / "b"
    deep.mkdir(parents=True)
    os.symlink(shelf["stacks"] / "loans" / "2024", deep / "shortcut")
    assert "shortcut" in _refused(shelf["stacks"]).what


def test_a_link_to_the_folder_itself_is_refused(shelf):
    os.symlink(shelf["stacks"], shelf["stacks"] / "self")
    assert "self" in _refused(shelf["stacks"]).what


def test_a_folder_link_to_a_place_as_deep_or_deeper_opens(shelf):
    stacks = shelf["stacks"]
    os.symlink(stacks / "loans" / "2024", stacks / "latest")  # link depth 1, target depth 2
    os.symlink(stacks / "loans" / "2024", stacks / "loans" / "recent")  # 2 and 2
    _open(stacks).close()


def test_a_relative_link_that_stays_inside_opens(shelf):
    stacks = shelf["stacks"]
    os.symlink(os.path.join("loans", "2024"), stacks / "latest")
    _open(stacks).close()


def test_a_chain_of_links_is_followed_to_where_it_leads(shelf):
    stacks = shelf["stacks"]
    os.symlink(shelf["vault"] / "inner", shelf["base"] / "hop")
    os.symlink(shelf["base"] / "hop", stacks / "annex")
    assert "annex" in _refused(stacks).what


def test_a_link_into_another_allowed_folder_opens(shelf):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    _open(shelf["stacks"], shelf["vault"]).close()


def test_a_dangling_link_is_refused(shelf):
    os.symlink(shelf["vault"] / "new.csv", shelf["stacks"] / "pending.csv")
    refused = _refused(shelf["stacks"])
    assert "pending.csv" in refused.what and refused.fix


def test_a_dangling_link_that_points_inside_opens(shelf):
    stacks = shelf["stacks"]
    os.symlink(stacks / "loans" / "later.csv", stacks / "pending.csv")  # depth 1, target depth 2
    _open(stacks).close()


def test_a_dangling_link_that_points_to_a_shallower_place_is_refused(shelf):
    stacks = shelf["stacks"]
    (stacks / "loans" / "recent").mkdir()
    os.symlink(stacks / "later.csv", stacks / "loans" / "recent" / "pending")
    assert "pending" in _refused(stacks).what


def test_a_dangling_link_that_names_a_place_outside_by_a_relative_path_is_refused(shelf):
    os.symlink(
        os.path.join("loans", "gone", "..", "..", "..", "vault", "new.csv"),
        shelf["stacks"] / "pending.csv",
    )
    assert "pending.csv" in _refused(shelf["stacks"]).what


def test_a_link_loop_is_refused(shelf):
    os.symlink(shelf["stacks"] / "b", shelf["stacks"] / "a")
    os.symlink(shelf["stacks"] / "a", shelf["stacks"] / "b")
    assert _refused(shelf["stacks"]).fix


def test_a_file_link_that_leads_outside_opens_and_reads_nothing(shelf):
    """A link to a file is not refused: the sandbox refuses the read and the write itself."""
    os.symlink(shelf["vault"] / "borrowers.csv", shelf["stacks"] / "borrowers.csv")
    con = _open(shelf["stacks"])
    try:
        with pytest.raises(duckdb.Error) as refused:
            con.execute(f"SELECT * FROM read_csv('{shelf['stacks']}/borrowers.csv')").fetchall()
        assert BORROWED not in str(refused.value)
        with pytest.raises(duckdb.Error):
            con.execute(f"COPY (SELECT 1 AS n) TO '{shelf['stacks']}/borrowers.csv' (FORMAT csv)")
    finally:
        con.close()
    assert BORROWED in (shelf["vault"] / "borrowers.csv").read_text(encoding="utf-8")


def test_a_file_link_that_leads_inside_reads(shelf):
    stacks = shelf["stacks"]
    os.symlink(stacks / "ok.csv", stacks / "alias.csv")
    con = _open(stacks)
    try:
        assert con.execute(f"SELECT * FROM read_csv('{stacks}/alias.csv')").fetchall() == [(3,)]
    finally:
        con.close()


def test_the_path_through_a_refused_link_never_reads_outside(shelf):
    """Without the connection ever opening, nothing reads, and nothing is written."""
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    with pytest.raises(DuckDBSandboxError):
        con = _open(shelf["stacks"])
        con.execute(f"SELECT * FROM read_csv('{shelf['stacks']}/annex/../borrowers.csv')")
    os.symlink(shelf["vault"] / "made.csv", shelf["stacks"] / "pending.csv")
    with pytest.raises(DuckDBSandboxError):
        _open(shelf["stacks"]).execute(
            f"COPY (SELECT 1 AS n) TO '{shelf['stacks']}/pending.csv' (FORMAT csv)"
        )
    assert not (shelf["vault"] / "made.csv").exists()


def test_the_walk_happens_before_duckdb_connects(shelf, monkeypatch):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")

    def boom(*args, **kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("duckdb.connect ran before the folder was checked")

    monkeypatch.setattr(duckdb, "connect", boom)
    with pytest.raises(DuckDBSandboxError):
        _open(shelf["stacks"])


def test_a_refusal_is_logged_as_a_named_event(shelf, caplog):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    with caplog.at_level(logging.WARNING, logger=sandbox.__name__):
        _refused(shelf["stacks"])
    assert any(
        r.getMessage().startswith("duckdb_sandbox_link_refused") for r in caplog.records
    ), caplog.text


def test_a_connection_with_no_folder_walks_nothing(monkeypatch):
    real_scandir = os.scandir

    def boom(path=".", *args, **kwargs):
        if isinstance(path, int):  # a clean-up of a temp folder lists by descriptor
            return real_scandir(path)
        raise AssertionError("a folder was walked")  # pragma: no cover - must not be reached

    monkeypatch.setattr(os, "scandir", boom)
    secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none()).close()


def test_nested_folders_are_walked_once(shelf, monkeypatch):
    seen = []
    real_scandir = os.scandir

    def counting(path="."):
        if not isinstance(path, int):  # a clean-up of a temp folder lists by descriptor
            seen.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting)
    _open(shelf["stacks"], shelf["stacks"] / "loans").close()
    assert len(seen) == len(set(seen))


def test_a_link_inside_a_folder_is_not_followed_while_walking(shelf, monkeypatch):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    walked = []
    real_scandir = os.scandir

    def watching(path):
        walked.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", watching)
    _refused(shelf["stacks"])
    assert all(shelf["vault"].name not in p for p in walked)


def test_a_folder_with_too_many_entries_is_refused_with_the_fix(shelf, monkeypatch):
    for n in range(12):
        (shelf["stacks"] / f"f{n}.csv").write_text("n\n1\n", encoding="utf-8")
    monkeypatch.setenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV, "5")
    refused = _refused(shelf["stacks"])
    assert sandbox.LINK_WALK_MAX_ENTRIES_ENV in refused.fix
    monkeypatch.setenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV, "100000")
    _open(shelf["stacks"]).close()


@pytest.mark.parametrize("value", ["0", "-3", "many", "1.5", ""])
def test_a_bad_walk_limit_is_refused_by_name(shelf, monkeypatch, value):
    monkeypatch.setenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV, value)
    if value == "":
        _open(shelf["stacks"]).close()  # unset and empty both mean the default
        return
    assert sandbox.LINK_WALK_MAX_ENTRIES_ENV in _refused(shelf["stacks"]).what


def test_the_walk_limit_is_an_operator_only_setting():
    from fluid_build.credentials import protected_env

    assert sandbox.LINK_WALK_MAX_ENTRIES_ENV in protected_env.PROTECTED_ENV_KEYS


@pytest.mark.parametrize("text", [".", "./", "loans/..", "../stacks", "../stacks/"])
def test_a_link_that_leads_to_its_own_folder_by_any_spelling_is_refused(shelf, text):
    os.symlink(text, shelf["stacks"] / "here")
    assert "here" in _refused(shelf["stacks"]).what


def test_a_link_at_the_top_of_the_folder_to_a_folder_directly_below_opens(shelf):
    os.symlink("loans", shelf["stacks"] / "current")
    _open(shelf["stacks"]).close()


# ── a single granted file ────────────────────────────────────────────────


def _open_file(path: Path):
    return secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_paths(path))


def _run(con, sql: str = "SELECT 1 AS n"):
    from fluid_build.providers._duckdb_compat import query_relation

    return query_relation(con, sql)


def test_a_link_beside_a_granted_file_is_refused_when_the_contracts_sql_runs(shelf):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    con = _open_file(shelf["stacks"] / "ok.csv")  # opening alone looks at no file's folder
    try:
        with pytest.raises(DuckDBSandboxError) as refused:
            _run(con)
    finally:
        con.close()
    assert "annex" in refused.value.what


def test_a_link_below_the_folder_of_a_granted_file_is_refused(shelf):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "loans" / "annex")
    con = _open_file(shelf["stacks"] / "ok.csv")
    try:
        with pytest.raises(DuckDBSandboxError):
            _run(con)
    finally:
        con.close()


def test_a_granted_file_in_a_folder_without_links_reads(shelf):
    con = _open_file(shelf["stacks"] / "ok.csv")
    try:
        rows = _run(con, f"SELECT * FROM read_csv('{shelf['stacks']}/ok.csv')").fetchall()
        assert rows == [(3,)]
    finally:
        con.close()


def test_the_folder_of_a_granted_file_is_not_walked_by_a_connection_that_runs_no_contract_sql(
    shelf,
):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    _open_file(shelf["stacks"] / "ok.csv").close()


def test_a_broad_folder_holding_a_granted_file_is_not_walked_but_its_entries_are(
    shelf, monkeypatch
):
    """A broad folder (a home directory, a temp folder) is not walked whole; a link among its
    direct entries to a place holding a file of the granted file's name is refused."""
    monkeypatch.setattr(sandbox, "broad_root_reason", lambda path: "temp_root")
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")  # no ok.csv beside inner
    con = _open_file(shelf["stacks"] / "ok.csv")
    try:
        _run(con)  # nothing like the granted file lies beside the link's target
    finally:
        con.close()
    sandbox._CLEAN_CHECKS.clear()
    (shelf["vault"] / "ok.csv").write_text("n\n9\n", encoding="utf-8")
    con = _open_file(shelf["stacks"] / "ok.csv")
    try:
        with pytest.raises(DuckDBSandboxError) as refused:
            _run(con)
    finally:
        con.close()
    assert "annex" in refused.value.what


def test_a_broad_folder_granted_whole_is_not_walked(shelf, monkeypatch):
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    monkeypatch.setattr(sandbox, "broad_root_reason", lambda path: "home")
    _open(shelf["stacks"]).close()


# ── the folders above an allowed folder ──────────────────────────────────


@pytest.fixture
def tree_with_a_like_path(tmp_path: Path) -> Dict[str, Path]:
    """``repo`` holding ``etc`` (the allowed folder), beside a host that also holds an ``etc``."""
    repo = tmp_path / "repo"
    (repo / "etc").mkdir(parents=True)
    (repo / "etc" / "f.csv").write_text("n\n1\n", encoding="utf-8")
    host = tmp_path / "host"
    (host / "etc").mkdir(parents=True)
    (host / "etc" / "f.csv").write_text(f"name\n{BORROWED}\n", encoding="utf-8")
    (host / "srv").mkdir()
    return {"repo": repo, "etc": repo / "etc", "host": host}


def test_a_link_above_the_folder_to_a_place_holding_a_like_path_is_refused(tree_with_a_like_path):
    os.symlink(tree_with_a_like_path["host"] / "srv", tree_with_a_like_path["repo"] / "mount")
    with pytest.raises(DuckDBSandboxError) as refused:
        _open(tree_with_a_like_path["etc"]).close()
    assert "mount" in refused.value.what and refused.value.fix
    assert "host" not in f"{refused.value.what} {refused.value.why} {refused.value.fix}"


def test_a_link_above_the_folder_to_a_place_without_a_like_path_opens(
    tree_with_a_like_path, tmp_path
):
    (tmp_path / "other" / "srv").mkdir(parents=True)
    os.symlink(tmp_path / "other" / "srv", tree_with_a_like_path["repo"] / "mount")
    _open(tree_with_a_like_path["etc"]).close()


def test_a_link_above_the_folder_to_a_sibling_folder_opens(tree_with_a_like_path):
    (tree_with_a_like_path["repo"] / "releases").mkdir()
    os.symlink("releases", tree_with_a_like_path["repo"] / "current")
    _open(tree_with_a_like_path["etc"]).close()


def test_a_link_above_the_folder_is_refused_without_a_version_control_root(tmp_path):
    stacks = tmp_path / "etc"
    stacks.mkdir()
    host = tmp_path.parent / (tmp_path.name + "-host")
    (host / "etc").mkdir(parents=True)
    (host / "srv").mkdir()
    os.symlink(host / "srv", tmp_path / "mount")
    with pytest.raises(DuckDBSandboxError):
        _open(stacks).close()


def test_a_link_at_the_top_of_the_file_system_that_leads_nowhere_near_opens(tmp_path):
    """A link like ``/tmp`` above the folder reaches no path like the folder's own."""
    stacks = tmp_path / "work" / "etc"
    stacks.mkdir(parents=True)
    _open(stacks).close()


# ── a folder that cannot be listed ───────────────────────────────────────


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root user")
def test_a_folder_that_can_be_entered_but_not_listed_is_refused(shelf):
    closed = shelf["stacks"] / "closed"
    closed.mkdir()
    closed.chmod(0o111)
    try:
        refused = _refused(shelf["stacks"])
    finally:
        closed.chmod(0o755)
    assert "closed" in refused.what and refused.fix


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root user")
def test_a_folder_that_cannot_be_entered_is_skipped(shelf):
    shut = shelf["stacks"] / "shut"
    shut.mkdir()
    shut.chmod(0o000)
    try:
        _open(shelf["stacks"]).close()
    finally:
        shut.chmod(0o755)


# ── a Windows junction is a link ─────────────────────────────────────────


class _Entry:
    def __init__(self, symlink: bool, junction: bool) -> None:
        self._symlink, self._junction = symlink, junction

    def is_symlink(self) -> bool:
        return self._symlink

    def is_junction(self) -> bool:
        return self._junction


def test_a_junction_counts_as_a_link():
    assert sandbox._is_link(_Entry(symlink=False, junction=True))
    assert sandbox._is_link(_Entry(symlink=True, junction=False))
    assert not sandbox._is_link(_Entry(symlink=False, junction=False))


# ── a clean check stands for a short while ───────────────────────────────


def _count_listings(monkeypatch) -> list:
    seen: list = []
    real_scandir = os.scandir

    def counting(path="."):
        if not isinstance(path, int):  # a clean-up of a temp folder lists by descriptor
            seen.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting)
    return seen


def test_a_second_connection_on_the_same_folders_lists_nothing(shelf, monkeypatch):
    _open(shelf["stacks"]).close()
    seen = _count_listings(monkeypatch)
    _open(shelf["stacks"]).close()
    assert seen == []


def test_a_clean_check_stands_for_a_short_while_only(shelf, monkeypatch):
    from types import SimpleNamespace

    clock = [1000.0]
    monkeypatch.setattr(sandbox, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    _open(shelf["stacks"]).close()
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "annex")
    clock[0] += sandbox.LINK_CHECK_MEMO_SECONDS - 1
    _open(shelf["stacks"]).close()  # still standing
    clock[0] += 2
    assert "annex" in _refused(shelf["stacks"]).what


def test_a_refusal_is_not_remembered(shelf):
    link = shelf["stacks"] / "annex"
    os.symlink(shelf["vault"] / "inner", link)
    _refused(shelf["stacks"])
    os.unlink(link)
    _open(shelf["stacks"]).close()


def test_the_check_stands_only_for_the_same_folders(shelf):
    _open(shelf["stacks"]).close()
    os.symlink(shelf["stacks"] / "loans", shelf["vault"] / "annex")
    assert "annex" in _refused(shelf["vault"]).what


# ── layouts that must keep working, and the limits of the check ─────────


def test_a_link_to_the_root_of_another_allowed_folder_is_refused_like_one_higher_up(shelf):
    os.symlink(shelf["vault"], shelf["stacks"] / "ref")
    assert "ref" in _refused(shelf["stacks"], shelf["vault"]).what
    os.unlink(shelf["stacks"] / "ref")
    sandbox._CLEAN_CHECKS.clear()
    os.symlink(shelf["vault"] / "inner", shelf["stacks"] / "ref")  # a child of it: fine
    _open(shelf["stacks"], shelf["vault"]).close()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root user")
def test_a_link_to_a_place_this_process_may_not_enter_is_not_refused(shelf):
    locked = shelf["stacks"] / "locked"
    (locked / "sub").mkdir(parents=True)
    os.symlink(locked / "sub", shelf["stacks"] / "l")
    locked.chmod(0o000)
    try:
        _open(shelf["stacks"]).close()
    finally:
        locked.chmod(0o755)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root user")
def test_a_folder_above_that_cannot_be_listed_is_skipped(tmp_path):
    above = tmp_path / "above"
    folder = above / "proj"
    folder.mkdir(parents=True)
    above.chmod(0o111)
    try:
        _open(folder).close()
    finally:
        above.chmod(0o755)


def test_a_folder_above_is_listed_once_for_many_roots(shelf, monkeypatch):
    for n in range(5):
        (shelf["stacks"] / f"d{n}").mkdir()
    seen = _count_listings(monkeypatch)
    _open(*[shelf["stacks"] / f"d{n}" for n in range(5)]).close()
    assert seen.count(os.fspath(shelf["stacks"])) == 1


def test_a_big_folder_above_is_named_in_the_refusal_not_the_allowed_folder(shelf, monkeypatch):
    for n in range(30):
        (shelf["stacks"] / f"f{n}.csv").write_text("n\n1\n", encoding="utf-8")
    inner = shelf["stacks"] / "loans" / "2024"
    monkeypatch.setenv(sandbox.LINK_WALK_MAX_ENTRIES_ENV, "10")
    sandbox._CLEAN_CHECKS.clear()
    refused = _refused(inner)
    assert os.fspath(shelf["stacks"]) in refused.what or os.fspath(inner.parent) in refused.what


def test_a_name_the_file_system_cannot_hold_is_not_an_error_of_another_kind(shelf):
    allow = DuckDBAllowlist.none().with_dirs(shelf["stacks"])
    object.__setattr__(allow, "dirs", (*allow.dirs, "/x/a\x00b"))
    sandbox._refuse_outward_links(allow)  # the check skips it; it raises nothing of its own


def test_grants_that_differ_only_in_files_inside_a_walked_folder_share_one_check(
    shelf, monkeypatch
):
    def with_file(name: str):
        return DuckDBAllowlist.none().with_dirs(shelf["stacks"]).with_paths(shelf["stacks"] / name)

    secure_duckdb_connect(":memory:", allow=with_file("ok.csv")).close()
    seen = _count_listings(monkeypatch)
    secure_duckdb_connect(":memory:", allow=with_file("other.csv")).close()
    assert seen == []
