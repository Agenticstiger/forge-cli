# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A path named in SQL is confined as the file system resolves it.

A path a contract declares is confined with every link followed
(``confine_declared``). A path written in the SQL text is confined the same way
before the SQL runs: through a link whose target is not there yet, a name with a
``..`` after a link, and a link to a folder elsewhere. These tests pin the rule
and the places that apply it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    _sql_literals,
    confine_sql_paths,
    duckdb_version,
    secure_duckdb_connect,
)
from fluid_build.providers.local.local import LocalProvider  # noqa: E402
from tests._growth_support import assert_linear_growth  # noqa: E402

_LINKED_NAMES = (
    "lead.csv",
    "local.csv",
    "hex.csv",
    "oct.csv",
    "uni.csv",
    "joined.csv",
    "a\nb.csv",
)


@pytest.fixture(autouse=True)
def _links_made_after_the_connection_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check a connection makes for links when it opens is out of the picture here.

    ``tree`` holds links that lead outside; a connection would refuse the folder. These tests
    are about the second check, on the paths a SQL text names, so they behave as if each link
    were made after the connection opened. ``test_duckdb_sandbox_links.py`` covers the first.
    """
    from fluid_build.providers import _duckdb_sandbox

    monkeypatch.setattr(_duckdb_sandbox, "_refuse_outward_links", lambda allow, **kw: None)
    # They write with COPY to see where a path leads; the check for statements that write
    # has its own file, ``test_duckdb_sandbox_statements.py``.
    monkeypatch.setattr(_duckdb_sandbox, "_refuse_file_writing_statements", lambda con, sql: None)


def _slug(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name)


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    """``vf/work`` (the contract's folder, the working directory) beside ``vf/beyond``."""
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    base = tmp_path / "vf"
    (base / "work" / "data").mkdir(parents=True)
    (base / "work" / "other").mkdir()
    (base / "away" / "sub").mkdir(parents=True)
    work = (base / "work").resolve()
    away = (base / "away").resolve()
    # A link in the data folder whose target is not there, and leads out.
    os.symlink("../../away/nothere.csv", work / "data" / "dangl.csv")
    # A name with no extension and no directory, in the working directory.
    os.symlink("../away/noext", work / "out")
    # A name that is a link leading away, and a folder whose name holds a colon.
    os.symlink("../away/T_lnk", work / "lnk")
    (work / "x:").mkdir()
    os.symlink("../../away/T_x_plain", work / "x:" / "plain.csv")
    # The same, leading to a name inside the folder.
    os.symlink("../other/inside.csv", work / "data" / "inlink.csv")
    # A link to an existing file inside the folder.
    (work / "real.csv").write_text("a\n1\n")
    os.symlink("../real.csv", work / "data" / "okfile.csv")
    # A link to an existing folder elsewhere.
    (away / "sub" / "f.csv").write_text("a\n9\n")
    os.symlink("../away/sub", work / "elsewhere")
    os.symlink("../../away/sub", work / "data" / "dirlink")
    # One link per way a name can be written in SQL, each to its own absent target.
    for name in _LINKED_NAMES:
        os.symlink(f"../../away/T_{_slug(name)}", work / "data" / name)
    monkeypatch.chdir(work)
    return {"work": work, "away": away}


def _connect(work: Path):
    provider = LocalProvider(anchor_dir=work)
    return provider._connect(outputs=[])


def _copy(target: str) -> str:
    return f"COPY (SELECT 'payload' AS a) TO '{target}' (HEADER false)"


def test_copy_through_a_dangling_link_is_refused(tree):
    con = _connect(tree["work"])
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, _copy(f"{tree['work']}/data/dangl.csv"))
    finally:
        con.close()
    assert not (tree["away"] / "nothere.csv").exists()


def test_copy_through_a_dangling_link_by_a_relative_path_is_refused(tree):
    con = _connect(tree["work"])
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, _copy("data/dangl.csv"))
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, _copy("./data/../data/dangl.csv"))
    finally:
        con.close()
    assert not (tree["away"] / "nothere.csv").exists()


def test_copy_to_a_name_after_a_link_and_dot_dot_is_refused(tree):
    # A name after a link and ``..`` is refused.
    con = _connect(tree["work"])
    try:
        with pytest.raises((DuckDBSandboxError, duckdb.Error)):
            query_relation(con, _copy(f"{tree['work']}/data/dirlink/../written.csv"))
    finally:
        con.close()
    assert not (tree["away"] / "written.csv").exists()


@pytest.mark.skipif(
    duckdb_version(duckdb) >= (2, 0, 0),
    reason="this write differs on DuckDB 2",
)
def test_a_dangling_link_that_stays_inside_still_takes_a_write(tree):
    con = _connect(tree["work"])
    try:
        query_relation(con, _copy(f"{tree['work']}/data/inlink.csv"))
    finally:
        con.close()
    assert (tree["work"] / "other" / "inside.csv").read_text().strip() == "payload"


def test_a_link_to_a_file_inside_still_reads_and_writes(tree):
    con = _connect(tree["work"])
    try:
        rel = query_relation(con, f"SELECT * FROM read_csv('{tree['work']}/data/okfile.csv')")
        assert rel.fetchall() == [(1,)]
        query_relation(con, _copy(f"{tree['work']}/data/okfile.csv"))
    finally:
        con.close()
    assert (tree["work"] / "data" / "okfile.csv").read_text().strip() == "payload"


def test_a_folder_link_to_an_existing_folder_elsewhere_is_refused(tree):
    con = _connect(tree["work"])
    try:
        with pytest.raises((DuckDBSandboxError, duckdb.Error)) as refused:
            query_relation(con, f"SELECT * FROM read_csv('{tree['work']}/elsewhere/f.csv')")
    finally:
        con.close()
    assert "9" not in str(refused.value).replace(str(tree["work"]), "")


def test_the_refusal_is_the_same_whether_or_not_the_target_exists(tree):
    sql = _copy(f"{tree['work']}/data/dangl.csv")
    con = _connect(tree["work"])
    try:
        with pytest.raises(DuckDBSandboxError) as missing:
            query_relation(con, sql)
        (tree["away"] / "nothere.csv").write_text("kept\n")
        with pytest.raises(DuckDBSandboxError) as present:
            query_relation(con, sql)
    finally:
        con.close()
    assert str(missing.value) == str(present.value)
    assert (tree["away"] / "nothere.csv").read_text() == "kept\n"
    # The text names the string and the folders, not where the link leads.
    assert str(tree["away"]) not in str(missing.value)
    assert "nothere" not in str(missing.value).replace("dangl", "")


def test_a_url_and_a_path_beyond_the_granted_folders_pass_the_check(tree):
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    # None of these raises: a path not under a folder this grants, and a URL.
    confine_sql_paths("SELECT * FROM read_csv('/etc/hosts')", allow)
    confine_sql_paths("SELECT * FROM read_csv('s3://garden/beds.csv')", allow)
    confine_sql_paths(f"SELECT * FROM read_csv('{tree['away']}/sub/f.csv')", allow)


def test_a_string_that_cannot_be_a_path_is_not_resolved(tree, monkeypatch):
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    calls = []
    real = os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda p, *a, **k: (calls.append(p), real(p))[1])
    sql = f"SELECT 'plain', '', 'a\nb.csv', '{'x/' * 3000}'"
    confine_sql_paths(sql, allow)
    assert calls == [] or all("plain" not in c for c in calls)
    assert all(len(c) < 4096 for c in calls)


def test_quoting_forms_are_read_as_strings(tree):
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    dangling = f"{tree['work']}/data/dangl.csv"
    forms = [
        f"SELECT '{dangling}'",
        f"SELECT E'{dangling}'",
        f"SELECT $${dangling}$$",
        f"SELECT $tag${dangling}$tag$",
        f'SELECT "{dangling}"',
        f"SELECT 'it''s', '{dangling}'",
        f"SELECT E'it\\'s', '{dangling}'",
        f"/* a /* nested */ comment */ SELECT '{dangling}'",
    ]
    for sql in forms:
        with pytest.raises(DuckDBSandboxError):
            confine_sql_paths(sql, allow)
    # In a comment it is not a string.
    confine_sql_paths(f"SELECT 1 -- '{dangling}'", allow)
    confine_sql_paths(f"SELECT 1 /* '{dangling}' */", allow)


def test_the_scanner_unquotes_each_form():
    sql = (
        "SELECT 'a''b', E'c\\'d\\\\e', $$f'g$$, $t$h$$i$t$, \"j\"\"k\", 'l' -- 'x'\n, /* 'y' */ 'm'"
    )
    assert list(_sql_literals(sql)) == ["a'b", "c'd\\e", "f'g", "h$$i", 'j"k', "l", "m"]


def test_a_statement_of_100000_literals_is_cheap(tree):
    # 6,250 literals and then 100,000: the cost may grow with the count, not faster. A ratio,
    # not a time, so a busy machine that slows both runs alike does not fail it.
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    assert_linear_growth(
        lambda n: "SELECT " + ", ".join(f"'v{i}.5'" for i in range(n)),
        lambda sql: confine_sql_paths(sql, allow),
        small=6_250,
        rounds=2,
    )


def test_the_check_is_wired_to_the_connection(tree):
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_dirs(tree["work"]))
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, _copy(f"{tree['work']}/data/dangl.csv"))
    finally:
        con.close()
    # A connection with no allowlist on record is let through.
    plain = duckdb.connect(":memory:")
    try:
        assert query_relation(plain, "SELECT 1").fetchall() == [(1,)]
    finally:
        plain.close()


def test_a_sql_action_of_the_local_provider_is_confined(tree):
    provider = LocalProvider(anchor_dir=tree["work"])
    action = {"sql": _copy(f"{tree['work']}/data/dangl.csv"), "preview": False}
    started = time.perf_counter()
    with pytest.raises(PermissionError, match="resolves outside the directories"):
        provider._run_sql_action(0, action)
    assert time.perf_counter() - started < 5
    assert not (tree["away"] / "nothere.csv").exists()


def test_a_quality_rule_query_is_confined(tree, monkeypatch):
    from fluid_build.providers import local_validation

    data = tree["work"] / "data" / "beds.csv"
    data.write_text("a\n1\n")
    granted = DuckDBAllowlist.none().with_dirs(tree["work"])
    monkeypatch.setattr(
        local_validation.LocalValidationProvider,
        "_with_references",
        lambda self, allow, spec, rules, names: (granted.with_paths(data), None),
    )
    asked = []

    def run_rules(*, execute_fn, **_kwargs):
        try:
            execute_fn(_copy(f"{tree['work']}/data/dangl.csv"))
        except DuckDBSandboxError as refusal:
            asked.append(refusal)
        return []

    monkeypatch.setattr(local_validation, "execute_quality_checks", run_rules)
    provider = local_validation.LocalValidationProvider({"base_dir": str(tree["work"])})
    provider.run_quality_checks({"binding": {"location": {"path": str(data)}}}, [{"id": "r"}])
    assert len(asked) == 1
    assert not (tree["away"] / "nothere.csv").exists()


def test_a_bare_name_that_is_a_dangling_link_is_refused(tree):
    provider = LocalProvider(anchor_dir=tree["work"])
    action = {"sql": _copy("out"), "preview": False}
    with pytest.raises(PermissionError, match="resolves outside the directories"):
        provider._run_sql_action(0, action)
    assert not (tree["away"] / "noext").exists()


def test_a_bare_data_string_that_names_nothing_is_not_refused(tree):
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    confine_sql_paths("SELECT 'A', 'B', 'plain text' AS c", allow)
    con = _connect(tree["work"])
    try:
        assert query_relation(con, "SELECT 'A' AS a").fetchall() == [("A",)]
    finally:
        con.close()


def test_an_existing_file_with_a_bare_name_inside_the_roots_still_reads_and_writes(tree):
    (tree["work"] / "out").unlink()
    (tree["work"] / "out").write_text("a\n1\n")
    con = _connect(tree["work"])
    try:
        assert query_relation(con, "SELECT * FROM read_csv('out')").fetchall() == [(1,)]
        query_relation(con, _copy("out"))
    finally:
        con.close()
    assert (tree["work"] / "out").read_text().strip() == "payload"


def test_100000_bare_names_are_cheap(tree):
    # Distinct names and the same two names over and over, 6,250 and then 100,000 of them: the
    # cost may grow with the count, not faster (a ratio, not a time).
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    for values in (
        lambda n: ", ".join(f"('v{i}')" for i in range(n)),
        lambda n: ", ".join("('A'), ('B')" for _ in range(n // 2)),
    ):
        assert_linear_growth(
            lambda n, values=values: f"SELECT * FROM (VALUES {values(n)})",
            lambda sql: confine_sql_paths(sql, allow),
            small=6_250,
            rounds=2,
        )


def _refused_and_absent(tree, sql: str, name: str) -> None:
    con = _connect(tree["work"])
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, sql)
    finally:
        con.close()
    assert not (tree["away"] / f"T_{_slug(name)}").exists()


def test_a_path_with_two_leading_slashes_is_confined(tree):
    sql = _copy(f"/{tree['work']}/data/lead.csv")
    assert sql.count("'//") == 1
    _refused_and_absent(tree, sql, "lead.csv")


def test_a_file_uri_on_localhost_is_confined(tree):
    sql = _copy(f"file://localhost{tree['work']}/data/local.csv")
    _refused_and_absent(tree, sql, "local.csv")
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    # A file URI on another host names no local path here.
    confine_sql_paths(_copy(f"file://example.org{tree['work']}/data/local.csv"), allow)


def test_escapes_of_an_e_string_are_read(tree):
    work = tree["work"]
    _refused_and_absent(tree, _copy(f"{work}/data/hex\\x2ecsv").replace("TO '", "TO E'"), "hex.csv")
    _refused_and_absent(tree, _copy(f"{work}/data/oct\\056csv").replace("TO '", "TO E'"), "oct.csv")
    _refused_and_absent(
        tree, _copy(f"{work}/data/uni\\u002ecsv").replace("TO '", "TO E'"), "uni.csv"
    )


def test_e_string_escapes_decode_as_postgresql_reads_them():
    cases = {
        "E'a\\x2eb'": "a.b",
        "E'a\\x2Eb'": "a.b",
        "E'a\\056b'": "a.b",
        "E'a\\56b'": "a.b",
        "E'a\\u002eb'": "a.b",
        "E'a\\U0000002eb'": "a.b",
        "E'\\b\\f\\n\\r\\t'": "\b\f\n\r\t",
        "E'a\\qb'": "aqb",
        "E'a\\\\b'": "a\\b",
        "E'it\\'s ''x'": "it's 'x",
        "E'caf\\xc3\\xa9'": "caf\u00e9",
    }
    for sql, want in cases.items():
        assert list(_sql_literals(sql)) == [want], sql


def test_strings_separated_by_a_newline_are_one_string(tree):
    work = tree["work"]
    sql = f"COPY (SELECT 1) TO '{work}/data/join'\n  'ed.csv' (HEADER false)"
    _refused_and_absent(tree, sql, "joined.csv")
    assert list(_sql_literals("SELECT 'a'\n\n'b' -- c\n'd', 'e' 'f'")) == ["abd", "e", "f"]
    assert list(_sql_literals("SELECT 'a', \n'b'")) == ["a", "b"]
    assert list(_sql_literals("SELECT E'a\\x2e'\n'b'")) == ["a.b"]


def test_a_name_with_a_newline_is_confined(tree):
    sql = _copy(f"{tree['work']}/data/a\nb.csv")
    _refused_and_absent(tree, sql, "a\nb.csv")


def test_a_colon_and_slashes_inside_a_name_do_not_make_it_a_url(tree):
    sql = _copy("./x://plain.csv")
    _refused_and_absent(tree, sql, "x_plain")
    allow = DuckDBAllowlist.none().with_dirs(tree["work"])
    confine_sql_paths(_copy("s3://garden/beds.csv"), allow)
    confine_sql_paths(_copy("https://library.example/books.csv"), allow)


def test_the_local_sql_action_gives_the_refusal_of_a_path_as_it_is(tree):
    provider = LocalProvider(anchor_dir=tree["work"])
    with pytest.raises(PermissionError) as refused:
        provider._run_sql_action(0, {"sql": "select 'lnk'", "preview": False})
    message = str(refused.value)
    # The refusal's own text, with its why and its fix: nothing the local provider adds.
    assert message == refused.value.__cause__.detail()
    assert message.startswith("The SQL names the path 'lnk', which resolves outside")
    assert "DuckDB refused it" not in message
    assert "Declare the file" not in message


#: Runs of comment dashes that no quote follows. Each is read in a child process with a time
#: limit, so a scan that does not end fails its test and cannot hold the suite.
_DASH_RUNS = {
    "dashes right after a string": "SELECT 'a'" + "-" * 64,
    "comment dashes after a newline": "SELECT 'a'\n" + "--" * 64,
    "comment dashes after a comment line": "SELECT 'a' -- c\n" + "--" * 64,
    "two lines of comment dashes": "SELECT 'a'\n" + "--" * 64 + "\n" + "--" * 64,
}
_SCAN_LIMIT_SECONDS = 20

_SCAN_CHILD = """
import sys
from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, _sql_literals, confine_sql_paths
sql = sys.stdin.read()
print(list(_sql_literals(sql)))
confine_sql_paths(sql, DuckDBAllowlist.none().with_dirs(sys.argv[1]))
"""


@pytest.mark.parametrize("sql", list(_DASH_RUNS.values()), ids=list(_DASH_RUNS))
def test_a_long_run_of_comment_dashes_is_read_once(sql, tmp_path):
    try:
        child = subprocess.run(
            [sys.executable, "-c", _SCAN_CHILD, str(tmp_path)],
            input=sql,
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=_SCAN_LIMIT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"reading {len(sql)} characters of SQL took over {_SCAN_LIMIT_SECONDS}s")
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "['a']"


def test_a_comment_between_two_strings_ends_at_the_end_of_its_line():
    # A quote inside a comment is part of the comment, not the start of the next string.
    assert list(_sql_literals("SELECT 'a'\n-- it's x'\nnext 'z'")) == ["a", "z"]
    assert list(_sql_literals("SELECT 'a' -- it's\n-- and 'this'\n 'b'")) == ["ab"]
    # Whitespace, comments and either line ending still join strings.
    assert list(_sql_literals("SELECT 'a' -- c\r\n  -- d\r\n 'b'")) == ["ab"]
    assert list(_sql_literals("SELECT 'a'--c\n'b'")) == ["ab"]
    assert list(_sql_literals("SELECT 'a' -- c")) == ["a"]
