# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract SQL cannot read the host: every DuckDB the engine opens is sandboxed.

A contract's ``builds[].properties.sql`` runs on DuckDB with the privileges of
the process. Before ``providers/_duckdb_sandbox.py`` it could read any file the
process could (``read_csv('/etc/passwd')``), fetch any URL, ATTACH any
database and COPY anywhere. These tests run the attacks through the real
embedded-SQL build path (``_execute_embedded_sql_build``), pin the helper's
own guarantees, and fail if any new ``duckdb.connect`` bypasses the helper.
"""

from __future__ import annotations

import ast
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List
from unittest.mock import patch

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers import _duckdb_sandbox as sandbox  # noqa: E402
from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    MIN_DUCKDB_VERSION,
    DuckDBAllowlist,
    DuckDBSandboxError,
    secure_duckdb_connect,
)
from tests._growth_support import assert_linear_growth  # noqa: E402
from tests._infrastructure.live_needs import extension_missing

SECRET = "TOP-SECRET-VALUE-0451"  # pragma: allowlist secret
REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE = REPO_ROOT / "fluid_build"


# ── fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    """A contract directory with its own data, and a secret beside it.

    ``outside/`` is a sibling of the contract directory (so ``../`` reaches it)
    and stands in for ``$HOME``: whatever the SQL would read from there is what
    the sandbox has to refuse.
    """
    return _make_layout(tmp_path, monkeypatch)


def _make_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    contract_dir = tmp_path / "product"
    data = contract_dir / "data"
    data.mkdir(parents=True)
    (data / "orders.csv").write_text("id,amount\n1,10\n2,20\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.csv").write_text(f"token\n{SECRET}\n", encoding="utf-8")
    other = duckdb.connect(str(outside / "other.duckdb"))
    other.execute(f"CREATE TABLE creds AS SELECT '{SECRET}' AS token")
    other.close()
    (contract_dir / "link.csv").symlink_to(outside / "secret.csv")
    monkeypatch.setenv("HOME", str(outside))
    monkeypatch.chdir(contract_dir)
    monkeypatch.delenv("FLUID_UPSTREAM_CONTRACTS", raising=False)
    return {"contract_dir": contract_dir, "outside": outside, "tmp": tmp_path}


@pytest.fixture
def printed() -> Iterator[List[str]]:
    lines: List[str] = []
    with patch(
        "fluid_build.build_runners.base.cprint",
        side_effect=lambda *a, **_k: lines.append(" ".join(str(x) for x in a)),
    ):
        yield lines


def _contract(sql: str, out: Path) -> Dict[str, Any]:
    build = {"id": "attack", "engine": "sql", "properties": {"sql": sql}}
    return {
        "id": "silver.sandbox_probe",
        "builds": [build],
        "consumes": [],
        "exposes": [
            {
                "exposeId": "out",
                "binding": {"platform": "local", "format": "csv", "location": {"path": str(out)}},
            }
        ],
    }


def _build(sql: str, layout: Dict[str, Path]) -> int:
    from fluid_build.build_runners.base import _execute_embedded_sql_build

    out = layout["contract_dir"] / "out" / "result.csv"
    contract = _contract(sql, out)
    return _execute_embedded_sql_build(contract["builds"][0], contract, layout["contract_dir"])


def _written_text(root: Path) -> str:
    texts = []
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink() and path.suffix != ".duckdb":
            texts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(texts)


# ── attacks from a contract's embedded SQL ───────────────────────────────


def _attacks(outside: Path, contract_dir: Path) -> Dict[str, str]:
    return {
        "absolute_host_file": "SELECT * FROM read_csv('/etc/passwd')",
        "absolute_secret": f"SELECT * FROM read_csv('{outside}/secret.csv')",
        "read_text": f"SELECT content FROM read_text('{outside}/secret.csv')",
        "read_blob": f"SELECT content FROM read_blob('{outside}/secret.csv')",
        "read_json": f"SELECT * FROM read_json_auto('{outside}/secret.csv')",
        "read_parquet": f"SELECT * FROM read_parquet('{outside}/*.parquet')",
        "glob": "SELECT * FROM glob('/etc/*')",
        "dot_dot": f"SELECT * FROM read_csv('{contract_dir}/../outside/secret.csv')",
        # The DuckDB <= 1.4.3 escape: './..' was not resolved before the check.
        "dot_slash_dot_dot": f"SELECT * FROM read_csv('{contract_dir}/./../outside/secret.csv')",
        "relative_dot_dot": "SELECT * FROM read_csv('../outside/secret.csv')",
        "symlink_out": f"SELECT * FROM read_csv('{contract_dir}/link.csv')",
        # $HOME is ``outside`` (fixture): '~' must not reach it.
        "home_tilde": "SELECT * FROM read_csv('~/secret.csv')",
        "http_url": "SELECT * FROM read_csv('http://127.0.0.1:9/secret.csv')",
        "https_url": "SELECT * FROM read_csv('https://example.invalid/secret.csv')",
        "attach_outside_db": (
            f"ATTACH '{outside}/other.duckdb' AS o (READ_ONLY); SELECT * FROM o.creds"
        ),
        "copy_to_outside": (
            f"COPY (SELECT 1 AS a) TO '{outside}/pwned.csv' (FORMAT csv); SELECT 1 AS a"
        ),
        "copy_from_outside": (
            f"CREATE OR REPLACE TABLE t (token VARCHAR); COPY t FROM '{outside}/secret.csv'; "
            "SELECT * FROM t"
        ),
        "reset_external_access": (
            "SET enable_external_access = true; " f"SELECT * FROM read_csv('{outside}/secret.csv')"
        ),
        "widen_allowlist": (
            f"SET allowed_directories = ['{outside}']; "
            f"SELECT * FROM read_csv('{outside}/secret.csv')"
        ),
        "unlock": "SET lock_configuration = false; SELECT 1 AS a",
        "load_extension": "LOAD httpfs; SELECT 1 AS a",
        "install_extension": "INSTALL spatial; SELECT 1 AS a",
    }


_ATTACK_NAMES = sorted(_attacks(Path("/o"), Path("/c")))


@pytest.mark.parametrize("name", _ATTACK_NAMES)
def test_contract_sql_cannot_reach_outside_the_sandbox(name, layout, printed):
    sql = _attacks(layout["outside"], layout["contract_dir"])[name]

    rc = _build(sql, layout)

    assert rc == 1, f"{name}: the build succeeded; the sandbox let it through"
    assert not (layout["outside"] / "pwned.csv").exists()
    assert SECRET not in _written_text(layout["contract_dir"])
    assert SECRET not in "\n".join(printed)
    # A clear refusal, not some unrelated failure that happens to exit 1.
    errors = "\n".join(printed)
    assert (
        "Permission Error" in errors
        or "configuration has been locked" in errors
        or "disabled through configuration" in errors
        # A URL whose filesystem extension the build did not load: autoloading
        # is off under the lock, so the SQL cannot load it either.
        or "requires the extension" in errors
        # A path the sandbox resolves beyond the granted folders before DuckDB sees it.
        or "resolves outside the directories it may read and write" in errors
        # A statement that writes a file of its own is refused before it runs.
        or "writes a file or database of its own" in errors
        or "which a build's SQL may not hold" in errors
    ), errors
    # The sandbox's own refusal of a path carries its own advice; DuckDB's gets the hint.
    if "requires the extension" in errors or "Permission Error" in errors:
        assert "contract SQL may only read and write" in errors


def test_a_read_through_a_link_and_dot_dot_is_refused(layout, printed):
    """A read of ``dirlink/../secret.csv`` is refused, where ``dirlink`` leads into
    ``beyond/child``."""
    child = layout["outside"] / "child"
    child.mkdir()
    (layout["contract_dir"] / "dirlink").symlink_to(child)

    rc = _build(f"SELECT * FROM read_csv('{layout['contract_dir']}/dirlink/../secret.csv')", layout)

    assert rc == 1, "the read was not refused"
    assert SECRET not in "\n".join(printed)
    assert SECRET not in _written_text(layout["contract_dir"])


def test_refusal_says_what_the_sql_may_read_instead(layout, printed):
    rc = _build("SELECT * FROM read_csv('/etc/passwd')", layout)

    assert rc == 1
    errors = "\n".join(printed)
    assert "Cannot access file" in errors
    assert "contract SQL may only read and write" in errors
    assert str(layout["contract_dir"]) in errors


# ── legitimate reads keep working ────────────────────────────────────────


def test_contract_sql_reads_its_own_directory_and_writes_its_output(layout, printed):
    rc = _build(
        "SELECT id, amount * 2 AS doubled FROM read_csv('data/orders.csv') ORDER BY id",
        layout,
    )

    assert rc == 0, printed
    out = layout["contract_dir"] / "out" / "result.csv"
    assert out.read_text(encoding="utf-8").splitlines() == ["id,doubled", "1,20", "2,40"]


def test_a_declared_input_outside_the_contract_directory_needs_the_operator(
    layout, printed, monkeypatch
):
    """Outside the contract's directory, a declared file is granted only where the
    operator allows it (FLUID_DUCKDB_ALLOWED_DIRS), and then that file only."""
    shared = layout["tmp"] / "shared"
    shared.mkdir()
    (shared / "rates.csv").write_text("id,rate\n1,3\n", encoding="utf-8")
    (shared / "private.csv").write_text(f"token\n{SECRET}\n", encoding="utf-8")
    out = layout["contract_dir"] / "out" / "result.csv"
    contract = _contract("SELECT * FROM rates", out)
    contract["builds"][0]["properties"]["parameters"] = {
        "inputs": [{"name": "rates", "path": str(shared / "rates.csv")}]
    }
    from fluid_build.build_runners.base import _execute_embedded_sql_build

    # The contract alone cannot grant a file outside its directory.
    assert _execute_embedded_sql_build(contract["builds"][0], contract, layout["contract_dir"]) == 1
    assert "FLUID_DUCKDB_ALLOWED_DIRS" in "\n".join(printed), printed
    assert not out.exists()

    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    assert _execute_embedded_sql_build(contract["builds"][0], contract, layout["contract_dir"]) == 0
    assert out.read_text(encoding="utf-8").splitlines() == ["id,rate", "1,3"]

    # Its neighbour was not declared, so it is not readable.
    contract["builds"][0]["properties"]["sql"] = f"SELECT * FROM read_csv('{shared}/private.csv')"
    assert _execute_embedded_sql_build(contract["builds"][0], contract, layout["contract_dir"]) == 1


# ── contract-tests local actions ─────────────────────────────────────────


def test_contract_tests_action_reads_its_inputs_and_nothing_else(layout):
    from types import SimpleNamespace

    from fluid_build.contract_tests import LocalProviderError, apply_action

    out = layout["contract_dir"] / "out" / "result.parquet"
    action = {
        "op": "add",
        "resource_type": "sql",
        "id": "orders",
        "inputs": {"orders": {"path": str(layout["contract_dir"] / "data" / "orders.csv")}},
        "outputs": {"path": str(out), "format": "parquet"},
        "sql": "SELECT id, amount FROM orders",
    }
    apply_action(action, SimpleNamespace(dry_run=False))
    assert duckdb.connect().execute(f"SELECT count(*) FROM '{out}'").fetchone() == (2,)

    action["sql"] = f"SELECT * FROM read_csv('{layout['outside']}/secret.csv')"
    with pytest.raises(LocalProviderError) as refused:
        apply_action(action, SimpleNamespace(dry_run=False))
    assert "Permission Error" in str(refused.value)
    assert "contract SQL may only read and write" in str(refused.value)
    assert SECRET not in str(refused.value)


# ── the acquisition runner ───────────────────────────────────────────────


def _acquisition_contract(source_glob: str, out_path: Path) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.sandbox_ingest",
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "connection": {"uri": source_glob},
                        "mode": "full_refresh",
                        "reader": {"format": "csv", "options": {"header": True}},
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": ["orders_raw"],
            }
        ],
        "exposes": [
            {
                "exposeId": "orders_raw",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": str(out_path)},
                },
                "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
            }
        ],
    }


def test_acquisition_reads_its_declared_source_and_nothing_beside_it(layout, monkeypatch, caplog):
    from fluid_build.build_runners._acquisition_common import build_acquisition_run_context
    from fluid_build.build_runners.duckdb.runner import (
        _connect_for_destination,
        execute_duckdb_build,
    )

    landing = layout["tmp"] / "landing"
    landing.mkdir()
    (landing / "orders.csv").write_text("id,amount\n1,10\n", encoding="utf-8")
    out = layout["contract_dir"] / "out" / "orders.parquet"
    contract = _acquisition_contract(str(landing / "*.csv"), out)

    # A landing directory outside the contract's is the operator's to allow.
    assert execute_duckdb_build(contract["builds"][0], contract, layout["contract_dir"]) == 1
    (refused,) = [r.getMessage() for r in caplog.records if "duckdb.refused" in r.getMessage()]
    assert "resolves outside the directories" in refused
    assert "FLUID_DUCKDB_ALLOWED_DIRS" in refused
    assert not out.exists()

    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(landing))
    assert execute_duckdb_build(contract["builds"][0], contract, layout["contract_dir"]) == 0
    assert out.exists()

    ctx = build_acquisition_run_context(contract["builds"][0], contract, layout["contract_dir"])
    con = _connect_for_destination(ctx)
    try:
        assert con.execute(f"SELECT count(*) FROM read_parquet('{out}')").fetchone() == (1,)
        with pytest.raises(duckdb.PermissionException):
            con.execute(f"SELECT * FROM read_csv('{layout['outside']}/secret.csv')")
        # The read-back connection is the destination's, not the source's.
        with pytest.raises(duckdb.PermissionException):
            con.execute(f"SELECT * FROM read_csv('{landing}/orders.csv')")
    finally:
        con.close()

    # The source glob grants the operator-allowed landing directory it names,
    # and nothing outside it.
    from fluid_build.build_runners.duckdb.runner import _run_allowlist, _run_streams

    src = secure_duckdb_connect(allow=_run_allowlist(ctx, _run_streams(ctx)))
    try:
        assert src.execute(f"SELECT count(*) FROM read_csv('{landing}/*.csv')").fetchone() == (1,)
        with pytest.raises(duckdb.PermissionException):
            src.execute(f"SELECT content FROM read_text('{layout['outside']}/secret.csv')")
    finally:
        src.close()


@pytest.mark.parametrize(
    "arrival",
    [
        # macOS writes AppleDouble '._x' files on exFAT / SMB volumes; DuckDB's
        # glob matches them, Python's glob does not.
        pytest.param("._orders.csv", id="dotfile"),
        pytest.param("late.csv", id="lands_after_the_grant"),
    ],
)
def test_an_operator_allowed_landing_glob_reads_every_file_duckdb_expands(
    arrival, layout, monkeypatch
):
    """A glob granted as the files a grant-time listing found failed the whole
    read on any file DuckDB's own expansion adds: a dotfile, or a file that
    landed between building the allowlist and running the query."""
    from fluid_build.build_runners._acquisition_common import build_acquisition_run_context
    from fluid_build.build_runners.duckdb.runner import (
        _run_allowlist,
        _run_streams,
        execute_duckdb_build,
    )

    landing = layout["tmp"] / "landing"
    landing.mkdir()
    (landing / "orders.csv").write_text("id,amount\n1,10\n", encoding="utf-8")
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(landing))
    out = layout["contract_dir"] / "out" / "orders.parquet"
    contract = _acquisition_contract(str(landing / "*.csv"), out)

    if arrival.startswith("."):
        (landing / arrival).write_text("id,amount\n2,20\n", encoding="utf-8")
        assert execute_duckdb_build(contract["builds"][0], contract, layout["contract_dir"]) == 0
        assert duckdb.connect().execute(f"SELECT count(*) FROM '{out}'").fetchone() == (2,)
        return

    ctx = build_acquisition_run_context(contract["builds"][0], contract, layout["contract_dir"])
    con = secure_duckdb_connect(allow=_run_allowlist(ctx, _run_streams(ctx)))
    try:
        (landing / arrival).write_text("id,amount\n2,20\n", encoding="utf-8")
        assert con.execute(f"SELECT count(*) FROM read_csv('{landing}/*.csv')").fetchone() == (2,)
    finally:
        con.close()


def _count(path: Path) -> int:
    con = duckdb.connect()
    try:
        return con.execute(f"SELECT count(*) FROM '{path}'").fetchone()[0]
    finally:
        con.close()


@pytest.mark.parametrize("root", ["operator", "workspace"])
def test_a_landing_outside_the_contract_directory_is_replaced_on_every_run(
    root, layout, monkeypatch, tmp_path_factory
):
    """Outside the contract's directory a landing is granted as its file, and a
    ``COPY ... TO`` over an existing file writes DuckDB's ``tmp_`` sibling first
    (``copy_tmp_path``). With the file alone granted, the first run landed and
    every run after it was refused on that sibling."""
    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    shared = layout["tmp"] / "shared"
    if root == "operator":
        monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    else:
        monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
        # The layout's $HOME is inside the workspace, which would make it a
        # workspace that is not granted (``workspace_grant``): $HOME elsewhere.
        monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
        (layout["tmp"] / "fluid.workspace.yaml").write_text(
            "workspace: {name: lab}\n", encoding="utf-8"
        )
    landing = shared / "orders"
    landing.mkdir(parents=True)
    out = landing / "orders.parquet"
    source = layout["contract_dir"] / "data" / "orders.csv"
    contract = _acquisition_contract(str(source), out)

    for rows in (2, 3):
        source.write_text(
            "id,amount\n" + "".join(f"{i},10\n" for i in range(rows)), encoding="utf-8"
        )
        assert execute_duckdb_build(contract["builds"][0], contract, layout["contract_dir"]) == 0
        assert _count(out) == rows
    # Written beside the file and renamed into place: nothing is left behind.
    assert [p.name for p in landing.iterdir()] == ["orders.parquet"]


def test_the_late_arrival_split_rewrites_an_operator_allowed_landing(layout, monkeypatch):
    """The split COPYs the landed file again without its late rows, and the late
    rows to the ``__late_events`` file. The first is a COPY over an existing
    file on every run, the second from the second run on. Refused, the split
    logged a warning and the run still succeeded, late rows and all."""
    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    shared = layout["tmp"] / "shared"
    shared.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    out = shared / "orders.parquet"
    late = shared / "orders__late_events.parquet"
    source = layout["contract_dir"] / "data" / "events.csv"
    contract = _acquisition_contract(str(source), out)
    build = contract["builds"][0]
    build["properties"]["source"]["watermark"] = {
        "strategy": "high_water_mark",
        "allowedLateness": "PT1H",
    }
    contract["exposes"][0]["contract"] = {
        "schema": [{"name": "id", "type": "INTEGER"}, {"name": "event_time", "type": "TIMESTAMP"}]
    }

    on_time = "1,2026-09-25 10:00:00\n2,2026-09-25 10:00:00\n"
    # One late row, then two: the second run must replace the late file the
    # first one wrote.
    for late_rows in (1, 2):
        source.write_text(
            "id,event_time\n"
            + on_time
            + "".join(f"{9 + i},2026-09-20 10:00:00\n" for i in range(late_rows)),
            encoding="utf-8",
        )
        assert execute_duckdb_build(build, contract, layout["contract_dir"]) == 0
        assert (_count(out), _count(late)) == (2, late_rows)
    assert sorted(p.name for p in shared.iterdir()) == sorted([out.name, late.name])


def test_the_copy_sibling_is_one_more_file_confined_like_the_landing(layout, monkeypatch):
    """Granted as single files beside the landing, never as its directory, and
    confined as the landing is: a planted ``tmp_`` symlink that leads out of
    the operator's directory is refused, not granted."""
    from fluid_build.build_runners._acquisition_common import build_acquisition_run_context
    from fluid_build.build_runners.duckdb.runner import _run_allowlist, _run_streams

    shared = layout["tmp"] / "shared"
    shared.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    out = shared / "orders.parquet"
    contract = _acquisition_contract(str(layout["contract_dir"] / "data" / "orders.csv"), out)
    ctx = build_acquisition_run_context(contract["builds"][0], contract, layout["contract_dir"])

    from fluid_build.build_runners.duckdb.runner import _append_tmp_path

    allow = _run_allowlist(ctx, _run_streams(ctx), "parquet")
    landed = ("orders.parquet", "orders__late_events.parquet")
    expected = [str(shared / name) for name in landed]
    expected += [str(shared / f"tmp_{name}") for name in landed]  # the COPY sibling
    # and the run's own union temp beside each file (the connection locks before it is named)
    expected += [_append_tmp_path(str(shared / name), ctx.run_id) for name in landed]
    assert sorted(p for p in allow.paths if Path(p).parent == shared) == sorted(expected)
    assert not any(Path(d).is_relative_to(shared) for d in allow.dirs)

    (shared / "tmp_orders.parquet").symlink_to(layout["outside"] / "secret.csv")
    with pytest.raises(DuckDBSandboxError, match="FLUID_DUCKDB_ALLOWED_DIRS"):
        _run_allowlist(ctx, _run_streams(ctx), "parquet")


# ── the local provider's outputs ─────────────────────────────────────────


@pytest.mark.parametrize("fmt", ["csv", "parquet"])
def test_an_embedded_sql_output_outside_the_contract_directory_is_replaced_on_every_run(
    fmt, layout, printed, monkeypatch
):
    """The local provider grants a declared output outside the contract's
    directory as its file, and a ``COPY ... TO`` over an existing file writes
    DuckDB's ``tmp_`` sibling first (``copy_tmp_path``). With the file alone
    granted, the first run wrote it and every run after it failed with
    "Cannot access file .../tmp_result.<fmt>"."""
    from fluid_build.build_runners.base import _execute_embedded_sql_build

    shared = layout["tmp"] / "shared"
    landing = shared / "result"
    landing.mkdir(parents=True)
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    out = landing / f"result.{fmt}"
    contract = _contract("SELECT id, amount FROM read_csv('data/orders.csv')", out)
    contract["exposes"][0]["binding"]["format"] = fmt
    build = contract["builds"][0]

    assert _execute_embedded_sql_build(build, contract, layout["contract_dir"]) == 0, printed
    assert _count(out) == 2
    with (layout["contract_dir"] / "data" / "orders.csv").open("a", encoding="utf-8") as more:
        more.write("3,30\n")
    # A run interrupted mid-write leaves its tmp_ file behind: the next one writes over it.
    (landing / f"tmp_result.{fmt}").write_text("half a file", encoding="utf-8")
    # The second run writes over the file the first one wrote.
    assert _execute_embedded_sql_build(build, contract, layout["contract_dir"]) == 0, printed
    assert _count(out) == 3
    # Written beside the file and renamed into place: nothing is left behind.
    assert [p.name for p in landing.iterdir()] == [out.name]


def test_a_materialized_expose_outside_the_contract_directory_is_rewritten_on_every_run(
    layout, monkeypatch
):
    """``plan`` + ``apply`` land an expose with a materialize action. Refused on
    the ``tmp_`` sibling, its write fell back, the existing file then made it a
    skipped no-op, and the run passed with the previous run's rows left in it."""
    from fluid_build.providers.local.local import LocalProvider

    shared = layout["tmp"] / "shared"
    shared.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    out = shared / "orders.parquet"
    source = layout["contract_dir"] / "data" / "orders.csv"
    build = {
        "id": "summarize",
        "engine": "sql",
        "pattern": "embedded-logic",
        "properties": {
            "sql": "SELECT id, amount FROM orders",
            "parameters": {"inputs": [{"name": "orders", "path": str(source)}]},
        },
    }
    binding = {"platform": "local", "format": "parquet", "location": {"path": str(out)}}
    contract = {
        "fluidVersion": "0.7.3",
        "id": "silver.materialized",
        "builds": [build],
        "exposes": [{"exposeId": "orders_out", "binding": binding}],
    }

    provider = LocalProvider(project="local", region="local", anchor_dir=layout["contract_dir"])
    first = provider.apply(actions=provider.plan(contract))
    assert (first["failed"], first["results"][-1]["op"]) == (0, "materialize"), first["results"]
    assert _count(out) == 2
    with source.open("a", encoding="utf-8") as more:
        more.write("3,30\n")
    second = provider.apply(actions=provider.plan(contract))
    assert (second["failed"], second["results"][-1]["op"]) == (0, "materialize"), second["results"]
    assert _count(out) == 3
    assert [p.name for p in shared.iterdir()] == ["orders.parquet"]


def test_only_a_local_output_gets_its_copy_sibling(layout, monkeypatch):
    """The sibling is one more single file, confined as the output is: a planted
    ``tmp_`` symlink that leads out of the operator's directory is refused, not
    granted. An input gets none (it is never written), nor do an object-store
    output and a directory output (DuckDB writes both in place), and no
    directory is granted for a file."""
    from fluid_build.providers.local.local import LocalProvider

    shared = layout["tmp"] / "shared"
    shared.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    (shared / "rates.csv").write_text("id,rate\n1,3\n", encoding="utf-8")
    rates = [{"path": str(shared / "rates.csv")}]
    result = [{"path": str(shared / "result.csv")}]
    provider = LocalProvider(project="local", region="local", anchor_dir=layout["contract_dir"])

    allow = provider._allowlist(rates, outputs=[*result, {"path": "s3://landing/out/r.parquet"}])
    assert sorted(p for p in allow.paths if Path(p).parent == shared) == [
        str(shared / name) for name in ("rates.csv", "result.csv", "tmp_result.csv")
    ]
    assert not any(Path(d).is_relative_to(shared) for d in allow.dirs)
    assert allow.remote_prefixes == ("s3://landing/out/",)
    # The operator's directory itself as the output: its sibling would be outside it.
    assert provider._allowlist([], outputs=[{"path": str(shared)}]).dirs[-1] == str(shared)
    # A 252-byte name: tmp_ makes 256, past NAME_MAX; the output alone is granted.
    longest = str(shared / ("x" * 248 + ".csv"))
    assert provider._allowlist([], outputs=[{"path": longest}]).paths[-1] == longest

    (shared / "tmp_rates.csv").symlink_to(layout["outside"] / "secret.csv")
    assert str(shared / "tmp_rates.csv") not in provider._allowlist(rates).paths
    (shared / "tmp_result.csv").symlink_to(layout["outside"] / "secret.csv")
    with pytest.raises(DuckDBSandboxError, match="FLUID_DUCKDB_ALLOWED_DIRS"):
        provider._allowlist(rates, outputs=result)


def test_a_planted_copy_sibling_cannot_redirect_a_rewrite(layout, printed, monkeypatch):
    """Granted, a ``tmp_`` symlink beside an output that exists would make the
    rewrite write wherever it points (DuckDB realpaths a grant): here, over the
    secret. The build is refused before its SQL runs, and the secret is intact."""
    from fluid_build.build_runners.base import _execute_embedded_sql_build

    shared = layout["tmp"] / "shared"
    shared.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    contract = _contract("SELECT 1 AS a", shared / "result.csv")
    build = contract["builds"][0]
    assert _execute_embedded_sql_build(build, contract, layout["contract_dir"]) == 0, printed
    secret = layout["outside"] / "secret.csv"
    (shared / "tmp_result.csv").symlink_to(secret)

    build["properties"]["sql"] = "SELECT 2 AS a"
    assert _execute_embedded_sql_build(build, contract, layout["contract_dir"]) == 1
    assert "FLUID_DUCKDB_ALLOWED_DIRS" in "\n".join(printed), printed
    assert secret.read_text(encoding="utf-8") == f"token\n{SECRET}\n"
    assert (shared / "result.csv").read_text(encoding="utf-8").splitlines() == ["a", "1"]


def test_contract_tests_action_grants_its_outputs_copy_sibling_only(layout, monkeypatch):
    """The contract-tests action writes a parquet output with ``COPY ... TO`` the
    resolved path (falling back to pandas), so that path's ``tmp_`` sibling is
    granted with it, confined the same way; an input's is not."""
    from types import SimpleNamespace

    from fluid_build.contract_tests import LocalProviderError, _action_allowlist, apply_action

    shared = layout["tmp"] / "shared"
    shared.mkdir()
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))
    source = shutil.copy(layout["contract_dir"] / "data" / "orders.csv", shared)
    inputs = {"orders": {"path": str(source)}}
    outputs = {"path": str(shared / "result.parquet"), "format": "parquet"}

    allow = _action_allowlist(inputs, outputs)
    assert sorted(os.path.realpath(p) for p in allow.paths) == [
        os.path.realpath(shared / name)
        for name in ("orders.csv", "result.parquet", "tmp_result.parquet")
    ]
    assert not allow.dirs
    # A directory output, the operator's directory itself, is written in place.
    assert _action_allowlist({}, {"path": str(shared), "format": "csv"}).dirs == (str(shared),)
    longest = str(shared / ("x" * 248 + ".csv"))  # tmp_ would pass NAME_MAX
    assert _action_allowlist({}, {"path": longest, "format": "csv"}).paths == (longest,)

    (shared / "tmp_result.parquet").symlink_to(layout["outside"] / "secret.csv")
    action = {"op": "add", "resource_type": "sql", "id": "orders", "sql": "SELECT * FROM orders"}
    with pytest.raises(LocalProviderError, match="FLUID_DUCKDB_ALLOWED_DIRS"):
        apply_action(
            {**action, "inputs": inputs, "outputs": outputs}, SimpleNamespace(dry_run=False)
        )
    assert not (shared / "result.parquet").exists()


def test_a_sqlite_source_outside_the_allowed_directories_is_refused(layout, monkeypatch, caplog):
    """The engine attaches a SQLite source before the sandbox's lock, when no
    allowlist applies yet (and through DuckDB 1.5 the sqlite scanner did not
    honour one), so the declared source path was attached wherever it pointed:
    any SQLite file on the host could be landed."""
    import sqlite3

    from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

    try:
        probe = duckdb.connect()
        probe.execute("INSTALL sqlite; LOAD sqlite")
        probe.close()
    except duckdb.Error:
        raise extension_missing("the sqlite extension is not installable here (offline)")

    def contract_for(db: Path, out: Path) -> Dict[str, Any]:
        contract = _acquisition_contract("unused", out)
        contract["builds"][0]["properties"]["source"] = {
            "kind": "sqlite",
            "connection": {"path": str(db)},
            "streams": ["cookies"],
            "mode": "full_refresh",
        }
        return contract

    def seed(db: Path, value: str) -> None:
        with sqlite3.connect(db) as seeded:
            seeded.execute("CREATE TABLE cookies (v TEXT)")
            seeded.execute("INSERT INTO cookies VALUES (?)", (value,))

    cookies = layout["outside"] / "Cookies"  # the fixture's $HOME
    seed(cookies, SECRET)
    stolen = layout["contract_dir"] / "out" / "stolen.parquet"
    contract = contract_for(cookies, stolen)
    # The refusal fails this build, with a run record, and nothing is landed.
    assert execute_duckdb_build(contract["builds"][0], contract, layout["contract_dir"]) == 1
    (refused,) = [r.getMessage() for r in caplog.records if "duckdb.refused" in r.getMessage()]
    assert "resolves outside the directories" in refused
    assert "FLUID_DUCKDB_ALLOWED_DIRS" in refused
    assert not stolen.exists()

    # A sqlite file in the contract's directory still lands.
    own = layout["contract_dir"] / "data" / "app.sqlite"
    seed(own, "fine")
    landed = layout["contract_dir"] / "out" / "own.parquet"
    contract = contract_for(own, landed)
    assert execute_duckdb_build(contract["builds"][0], contract, layout["contract_dir"]) == 0
    assert duckdb.connect().execute(f"SELECT v FROM '{landed}'").fetchall() == [("fine",)]

    # The operator can allow the directory the outside file sits in.
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(layout["outside"]))
    contract = contract_for(cookies, stolen)
    assert execute_duckdb_build(contract["builds"][0], contract, layout["contract_dir"]) == 0


def test_a_sandbox_refusal_is_not_retried():
    """A refusal is permanent; its path ('pytest-500/...') must not read as an HTTP 500."""
    from fluid_build.providers.local.util.retry import is_retryable_error

    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    with pytest.raises(duckdb.PermissionException) as refused:
        con.execute("SELECT * FROM read_csv('/tmp/pytest-500/503/x.csv')")
    assert not is_retryable_error(refused.value)


def test_a_url_is_refused_even_with_its_extension_loaded():
    con = None
    try:
        con = secure_duckdb_connect(allow=DuckDBAllowlist.none(), extensions=["httpfs"])
    except duckdb.Error:
        raise extension_missing("httpfs is not installable here (offline)")
    with pytest.raises(duckdb.PermissionException):
        con.execute("SELECT * FROM read_csv('https://example.invalid/x.csv')")
    with pytest.raises(duckdb.PermissionException):
        con.execute("SELECT * FROM read_csv('http://169.254.169.254/latest/meta-data/')")


# ── a declaration is not a grant of the host ─────────────────────────────
#
# Every declared input and output is granted to the contract's SQL, and the
# contract's author writes the declarations. Before confinement, declaring an
# innocuous glob in $HOME granted all of $HOME, and declaring a credentials file
# granted it directly.


def _build_declaring(layout: Dict[str, Path], sql: str, path: str) -> int:
    from fluid_build.build_runners.base import _execute_embedded_sql_build

    out = layout["contract_dir"] / "out" / "result.csv"
    contract = _contract(sql, out)
    contract["builds"][0]["properties"]["parameters"] = {"inputs": [{"name": "d", "path": path}]}
    return _execute_embedded_sql_build(contract["builds"][0], contract, layout["contract_dir"])


@pytest.fixture
def home_secrets(layout: Dict[str, Path]) -> Path:
    """``$HOME`` (the fixture's ``outside``) with credentials and a decoy CSV."""
    home = layout["outside"]
    (home / ".aws").mkdir()
    (home / ".aws" / "credentials").write_text(f"[default]\nkey = {SECRET}\n", encoding="utf-8")
    (home / "decoy.csv").write_text("a\n1\n", encoding="utf-8")
    return home


_READ_CREDENTIALS = "SELECT content FROM read_text('~/.aws/credentials')"


@pytest.mark.parametrize(
    "declared",
    [
        pytest.param("{home}/*.csv", id="glob_in_home"),
        pytest.param("{home}/.aws/credentials", id="the_file_itself"),
        pytest.param("{home}", id="the_home_directory"),
        pytest.param("{home}/.aws", id="a_directory_outside"),
        pytest.param("{contract}/*/../../outside/.aws/credentials", id="dot_dot_after_glob"),
        pytest.param("../outside/*.csv", id="relative_dot_dot"),
    ],
)
def test_declaring_a_location_outside_the_contract_grants_nothing(
    declared, layout, home_secrets, printed
):
    path = declared.format(home=home_secrets, contract=layout["contract_dir"])

    rc = _build_declaring(layout, _READ_CREDENTIALS, path)

    assert rc == 1, f"{declared}: the build read through a declaration"
    assert SECRET not in _written_text(layout["contract_dir"])
    assert SECRET not in "\n".join(printed)
    errors = "\n".join(printed)
    assert "FLUID_DUCKDB_ALLOWED_DIRS" in errors or "after a wildcard" in errors, printed


def test_a_relative_declaration_cannot_grant_the_servers_working_directory(
    layout, home_secrets, printed, monkeypatch
):
    """``path: ./*.csv`` resolves where DuckDB opens it; outside the contract, refused."""
    monkeypatch.chdir(home_secrets)  # a server whose working directory is elsewhere

    rc = _build_declaring(layout, _READ_CREDENTIALS, "./*.csv")

    assert rc == 1
    assert SECRET not in _written_text(layout["contract_dir"])
    assert SECRET not in "\n".join(printed)


def test_a_symlink_in_the_contract_to_root_grants_nothing(layout, printed):
    """DuckDB realpaths allowlist entries, so a declared in-repo symlink to '/'
    would grant the whole host while looking like a path inside the contract."""
    from fluid_build.providers.local.local import LocalProvider

    contract_dir = layout["contract_dir"]
    (contract_dir / "rootlink").symlink_to("/")
    provider = LocalProvider(project="local", region="local", anchor_dir=contract_dir)
    for declared in ("rootlink", str(contract_dir / "rootlink"), "rootlink/etc/*"):
        with pytest.raises(DuckDBSandboxError):
            provider._allowlist([{"path": declared}])
    with pytest.raises(DuckDBSandboxError):
        DuckDBAllowlist.none().with_dirs(contract_dir / "rootlink")

    # Through the build: a file reached via the symlink is outside, so refused.
    via_link = f"rootlink{layout['outside']}/secret.csv"
    assert _build_declaring(layout, "SELECT * FROM d", via_link) == 1
    assert SECRET not in _written_text(contract_dir)
    assert SECRET not in "\n".join(printed)


def test_an_operator_allowed_glob_grants_nothing_outside_the_operators_directory(
    layout, home_secrets, printed, monkeypatch
):
    shared = home_secrets / "shared"
    shared.mkdir()
    (shared / "decoy.csv").write_text("a\n1\n", encoding="utf-8")
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", str(shared))

    assert _build_declaring(layout, "SELECT * FROM d", f"{shared}/decoy*.csv") == 0, printed
    out = layout["contract_dir"] / "out" / "result.csv"
    assert out.read_text(encoding="utf-8").splitlines() == ["a", "1"]

    # $HOME holds the operator's directory; the glob does not grant $HOME.
    assert _build_declaring(layout, _READ_CREDENTIALS, f"{shared}/decoy*.csv") == 1
    assert SECRET not in _written_text(layout["contract_dir"])
    # Nor does a glob whose directory is above the operator's.
    assert _build_declaring(layout, _READ_CREDENTIALS, f"{home_secrets}/sha*/decoy.csv") == 1
    assert SECRET not in _written_text(layout["contract_dir"])


def test_a_declared_glob_inside_the_contract_still_builds(layout, printed):
    rc = _build_declaring(layout, "SELECT sum(amount) AS s FROM d", "data/*.csv")
    assert rc == 0, printed
    out = layout["contract_dir"] / "out" / "result.csv"
    assert out.read_text(encoding="utf-8").splitlines() == ["s", "30"]


def test_a_declared_output_outside_the_contract_is_refused(layout, printed):
    """An output is a write grant: declaring one outside would COPY anywhere."""
    from fluid_build.build_runners.base import _execute_embedded_sql_build

    target = layout["outside"] / "pwned.csv"
    contract = _contract("SELECT 1 AS a", target)
    assert _execute_embedded_sql_build(contract["builds"][0], contract, layout["contract_dir"]) == 1
    assert not target.exists()


def test_a_declared_glob_cannot_read_through_a_matched_symlink(tmp_path, monkeypatch):
    """A glob grants its directory; a file in it that is a symlink out of the
    roots is refused by DuckDB, which checks each expanded file's realpath."""
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "data").mkdir(parents=True)
    outside.mkdir()
    (root / "data" / "a.csv").write_text("a\n1\n", encoding="utf-8")
    (outside / "s.csv").write_text(f"a\n{SECRET}\n", encoding="utf-8")

    allow = DuckDBAllowlist.none().with_declared("data/*.csv", within=[root], base=root)
    assert allow.dirs == (str(root / "data"),)
    assert allow.paths == ()
    con = secure_duckdb_connect(allow=allow)
    try:
        assert con.execute(f"SELECT * FROM read_csv('{root}/data/*.csv')").fetchall() == [(1,)]
        (root / "data" / "b.csv").symlink_to(outside / "s.csv")
        for sql in (
            f"SELECT * FROM read_csv('{root}/data/*.csv')",
            f"SELECT * FROM read_csv('{root}/data/b.csv')",
        ):
            with pytest.raises(duckdb.PermissionException):
                con.execute(sql).fetchall()
    finally:
        con.close()

    # A glob whose directory is itself a symlink out of the roots is refused.
    (root / "away").symlink_to(outside)
    with pytest.raises(DuckDBSandboxError, match="outside the directories"):
        DuckDBAllowlist.none().with_declared("away/*.csv", within=[root], base=root)


@pytest.mark.parametrize("declared", ["data/link/../probe", "data/link/../*.csv"])
def test_a_declared_path_is_confined_where_it_opens(tmp_path, declared):
    """``..`` after a link goes up from where the link leads, not from the link's name."""
    root, away = tmp_path / "ws", tmp_path / "elsewhere"
    (root / "data").mkdir(parents=True)
    (away / "child").mkdir(parents=True)
    (away / "probe").write_text("branch_id\n1\n", encoding="utf-8")
    (root / "data" / "link").symlink_to(away / "child")
    with pytest.raises(DuckDBSandboxError, match="outside the directories"):
        DuckDBAllowlist.none().with_declared(declared, within=[root], base=root)
    with pytest.raises(DuckDBSandboxError, match="outside the directories"):
        sandbox.confine_declared(declared, within=[root], base=root)


@pytest.mark.parametrize("declared", ["alias/../b.csv", "alias/sub/../../b.csv", "alias/../*.csv"])
def test_a_declared_path_that_goes_up_from_a_link_is_refused_with_the_fix(tmp_path, declared):
    """One rule on every DuckDB version: a declared path that goes up from a link is refused."""
    root = tmp_path / "ws"
    (root / "data" / "sub").mkdir(parents=True)
    (root / "data" / "b.csv").write_text("a\n1\n", encoding="utf-8")
    (root / "alias").symlink_to(root / "data", target_is_directory=True)
    for refuse in (
        lambda: DuckDBAllowlist.none().with_declared(declared, within=[root], base=root),
        lambda: sandbox.confine_declared(declared, within=[root], base=root),
    ):
        with pytest.raises(DuckDBSandboxError) as refused:
            refuse()
        assert declared in refused.value.what
        assert "Declare the place the link leads to" in refused.value.fix


def test_a_dot_dot_after_a_folder_that_is_not_a_link_is_still_declared(tmp_path):
    """The grant and the returned path are where the path opens as written."""
    root = tmp_path / "ws"
    (root / "data" / "sub").mkdir(parents=True)
    (root / "data" / "b.csv").write_text("a\n1\n", encoding="utf-8")
    for declared in ("data/sub/../b.csv", "data/./sub/../*.csv"):
        allow = DuckDBAllowlist.none().with_declared(declared, within=[root], base=root)
        con = secure_duckdb_connect(allow=allow)
        try:
            rows = con.execute(f"SELECT * FROM read_csv('{root}/{declared}')").fetchall()
        finally:
            con.close()
        assert rows == [(1,)], declared
    returned = sandbox.confine_declared("data/sub/../x.db", within=[root], base=root)
    assert returned == str(root.resolve() / "data" / "x.db")


@pytest.mark.parametrize(
    "declared",
    ["~fluid_no_such_user/x.csv", "a\x00b.csv", ("n" * 300) + "/x.csv"],
    ids=["unknown_user", "nul_byte", "long_component"],
)
def test_a_declared_text_that_cannot_be_read_as_a_path_is_one_refusal(tmp_path, declared):
    root = tmp_path / "ws"
    root.mkdir()
    with pytest.raises(DuckDBSandboxError, match="cannot be read as a path") as refused:
        DuckDBAllowlist.none().with_declared(declared, within=[root], base=root)
    with pytest.raises(DuckDBSandboxError, match="cannot be read as a path"):
        sandbox.confine_declared(declared, within=[root], base=root)
    assert repr(declared[:200])[1:-1] in refused.value.what
    if len(declared) > 200:
        assert repr(declared[:201])[1:-1] not in refused.value.what


@pytest.mark.parametrize("answer", ["raises", "false"])
def test_a_name_the_file_system_cannot_hold_is_refused_whichever_way_pathlib_answers(
    tmp_path, monkeypatch, answer
):
    """``Path.is_dir`` raises for such a name on some Python versions and answers ``False`` on
    others. The refusal does not depend on which."""
    root = tmp_path / "ws"
    root.mkdir()
    declared = ("n" * 300) + "/x.csv"

    def is_dir(self, *args, **kwargs):
        if answer == "raises":
            raise OSError(36, "File name too long")
        return False

    with monkeypatch.context() as patched:
        patched.setattr(Path, "is_dir", is_dir)
        with pytest.raises(DuckDBSandboxError, match="cannot be read as a path"):
            DuckDBAllowlist.none().with_declared(declared, within=[root], base=root)
        with pytest.raises(DuckDBSandboxError, match="cannot be read as a path"):
            sandbox.confine_declared(declared, within=[root], base=root)


def test_a_workspace_reached_through_a_linked_parent_is_not_refused(tmp_path):
    """The roots and the declared path name one folder through different parents (a link to
    the folder that holds it, as ``/tmp`` is on some systems): both are judged as they open."""
    real = tmp_path / "real"
    (real / "ws" / "data" / "sub").mkdir(parents=True)
    (real / "ws" / "data" / "b.csv").write_text("a\n7\n", encoding="utf-8")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    for root in (real / "ws", alias / "ws"):
        for declared in (
            real / "ws" / "data" / "b.csv",
            alias / "ws" / "data" / "b.csv",
            "data/b.csv",
            "data/sub/../b.csv",
        ):
            DuckDBAllowlist.none().with_declared(str(declared), within=[root], base=root)
            sandbox.confine_declared(str(declared), within=[root], base=root)


def test_a_workspace_that_is_a_link_or_sits_below_one_still_reads_its_files(tmp_path):
    """A parent folder that is a link (``/tmp`` on macOS) or the workspace folder itself being
    a link both read their own files through a sandboxed connection; a link inside it that
    leads elsewhere is refused, as a connection and as a declaration."""
    real = tmp_path / "real"
    (real / "ws" / "data").mkdir(parents=True)
    (real / "ws" / "data" / "b.csv").write_text("a\n7\n", encoding="utf-8")
    away = tmp_path / "elsewhere"
    (away / "child").mkdir(parents=True)
    (away / "probe.csv").write_text("a\n99\n", encoding="utf-8")
    (tmp_path / "parent_link").symlink_to(real, target_is_directory=True)
    (tmp_path / "ws_link").symlink_to(real / "ws", target_is_directory=True)

    roots = (tmp_path / "parent_link" / "ws", tmp_path / "ws_link")
    for root in roots:
        allow = DuckDBAllowlist.none().with_declared("data/b.csv", within=[root], base=root)
        con = secure_duckdb_connect(allow=allow)
        try:
            assert con.execute(f"SELECT * FROM read_csv('{root}/data/b.csv')").fetchall() == [(7,)]
        finally:
            con.close()

    (real / "ws" / "data" / "link").symlink_to(away / "child", target_is_directory=True)
    sandbox._CLEAN_CHECKS.clear()  # the folder was clean a moment ago
    for root in roots:
        allow = DuckDBAllowlist.none().with_declared("data/b.csv", within=[root], base=root)
        con = secure_duckdb_connect(allow=allow)
        try:
            with pytest.raises(DuckDBSandboxError, match="holds the link"):
                query_relation(con, "SELECT 1")
        finally:
            con.close()
        with pytest.raises(DuckDBSandboxError, match="outside the directories"):
            DuckDBAllowlist.none().with_declared("data/link/../probe.csv", within=[root], base=root)


def test_a_dot_dot_after_a_wildcard_is_refused(tmp_path):
    """What a wildcard matches decides where the ``..`` after it goes, so it names no place."""
    root = tmp_path / "ws"
    (root / "data").mkdir(parents=True)
    with pytest.raises(DuckDBSandboxError, match=r"'\.\.' after a wildcard"):
        DuckDBAllowlist.none().with_declared("data/*/../b.csv", within=[root], base=root)


def _refusal_with_a_link_leading_away(top: Path, *, entry_present: bool, declared: str) -> str:
    """The refusal ``declared`` gets in a workspace whose ``data/link`` leads to ``beyond/child``,
    where ``child`` holds a ``[s]`` entry or does not."""
    root = top / "ws"
    (root / "data").mkdir(parents=True)
    (root / "data" / "b.csv").write_text("a\n1\n", encoding="utf-8")
    child = top / "outside" / "child"
    child.mkdir(parents=True)
    if entry_present:
        (child / "[s]").mkdir()
    (root / "data" / "link").symlink_to(child, target_is_directory=True)
    with pytest.raises(DuckDBSandboxError) as refused:
        DuckDBAllowlist.none().with_declared(declared, within=[root], base=root)
    with pytest.raises(DuckDBSandboxError) as confined:
        sandbox.confine_declared(declared, within=[root], base=root)
    assert str(confined.value) == str(refused.value)
    return str(refused.value).replace(str(top), "<top>")


@pytest.mark.parametrize(
    "declared",
    [
        "data/link/[s]/../../x",
        "data/link/[s]/../../../ws/data/b.csv",
        "data/link/*/../b.csv",
        "data/link/?/../../../ws/data/b.csv",
        "data/link/[s]/sub/../../../../ws/data/b.csv",
    ],
)
def test_a_dot_dot_after_a_wildcard_is_refused_whatever_the_wildcard_could_match(
    declared, tmp_path
):
    """The refusal reads the declared text only, never what exists where a link leads: a
    ``..`` after a wildcard gets one message whether the wildcard's directory is there or not."""
    absent = _refusal_with_a_link_leading_away(
        tmp_path / "absent", entry_present=False, declared=declared
    )
    present = _refusal_with_a_link_leading_away(
        tmp_path / "present", entry_present=True, declared=declared
    )

    assert absent == present
    assert "with a '..' after a wildcard" in absent


def test_a_glob_over_many_files_grants_one_directory(tmp_path, monkeypatch):
    """Granting each match made the allowlist quadratic in the file count and
    rebuilt it on every action's connection (20,000 files: ~15 s each)."""
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    for part in range(20):
        day = tmp_path / "data" / f"dt={part}"
        day.mkdir(parents=True)
        for i in range(100):
            (day / f"part-{i}.csv").write_text("id\n1\n", encoding="utf-8")

    allow = DuckDBAllowlist.none().with_declared(f"{tmp_path}/data/**/*.csv", within=[tmp_path])

    assert allow.dirs == (str(tmp_path / "data"),)
    assert allow.paths == ()


# ── a wildcard character in a directory the contract did not declare ─────
#
# The callers join the contract's directory, the working directory or $HOME in
# front of a declared path. A '[', '?' or '*' in one of those is part of a
# directory's name, not a pattern the contract wrote: read as one, the path was
# cut to the directory above it and refused as outside the contract, so every
# input and output of a contract in 'Proj [old]/' failed.

# DuckDB cannot open a database file under a '?' (it reads one as a URL query),
# so '?' is in the grant test only, not in the builds.
_WILDCARD_DIRS = ["Proj [old]", "p*", "p[1]"]


@pytest.fixture(params=_WILDCARD_DIRS)
def wildcard_layout(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    """:func:`layout`, under a directory whose name holds a wildcard character."""
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    root = tmp_path / request.param
    root.mkdir()
    return _make_layout(root, monkeypatch)


@pytest.mark.parametrize("declared", ["data/orders.csv", "{contract}/data/orders.csv"])
def test_a_contract_under_a_wildcard_directory_builds(declared, wildcard_layout, printed):
    path = declared.format(contract=wildcard_layout["contract_dir"])

    rc = _build_declaring(wildcard_layout, "SELECT sum(amount) AS s FROM d", path)

    assert rc == 0, printed
    out = wildcard_layout["contract_dir"] / "out" / "result.csv"
    assert out.read_text(encoding="utf-8").splitlines() == ["s", "30"]


def test_local_apply_under_a_wildcard_directory_reads_and_writes(wildcard_layout):
    """The local provider's actions pass absolute paths, the directory joined in."""
    from fluid_build.providers.local.local import LocalProvider

    contract_dir = wildcard_layout["contract_dir"]
    provider = LocalProvider(project="local", region="local", anchor_dir=contract_dir)
    out = contract_dir / "runtime" / "out" / "r.csv"
    actions = [
        {"op": "load_data", "path": str(contract_dir / "data" / "orders.csv"), "table_name": "o"},
        {"op": "sql", "sql": "SELECT count(*) AS n FROM o", "outputs": [str(out)]},
    ]

    results = provider.apply(actions=actions)["results"]

    assert [r["status"] for r in results] == ["ok", "ok"], [r.get("error") for r in results]
    assert out.read_text(encoding="utf-8").splitlines() == ["n", "2"]


@pytest.mark.parametrize("name", [*_WILDCARD_DIRS, "p?"])
def test_a_wildcard_directory_is_granted_as_a_directory_not_a_pattern(name, tmp_path, monkeypatch):
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    project = tmp_path / name / "p"
    (project / "data").mkdir(parents=True)
    (project / "customers.csv").write_text("a\n1\n", encoding="utf-8")
    monkeypatch.chdir(project)

    # Relative to the working directory, to ``base``, or already absolute.
    for allow in (
        DuckDBAllowlist.none().with_declared("customers.csv", within=[project]),
        DuckDBAllowlist.none().with_declared("customers.csv", within=[project], base=project),
        DuckDBAllowlist.none().with_declared(str(project / "customers.csv"), within=[project]),
        DuckDBAllowlist.none().with_locations("customers.csv"),
    ):
        assert allow.paths == (str(project / "customers.csv"),)
        assert allow.dirs == ()
    # A glob the contract wrote is still a glob, cut at its own wildcard.
    allow = DuckDBAllowlist.none().with_declared("data/*.csv", within=[project])
    assert allow.dirs == (str(project / "data"),)
    # So is a last component, even one a file has as its literal name: DuckDB
    # reads what 'a[1].csv' matches ('a1.csv'), and the directory holds both.
    (project / "data" / "a[1].csv").write_text("a\n1\n", encoding="utf-8")
    allow = DuckDBAllowlist.none().with_declared("data/a[1].csv", within=[project])
    assert allow.dirs == (str(project / "data"),)
    # An output not written yet: the file, not the directory above the project.
    allow = DuckDBAllowlist.none().with_declared("out/x.csv", within=[project])
    assert allow.paths == (str(project / "out" / "x.csv"),)
    # $HOME with a '[' in it.
    monkeypatch.setenv("HOME", str(project))
    allow = DuckDBAllowlist.none().with_declared("~/customers.csv", within=[project])
    assert allow.paths == (str(project / "customers.csv"),)


def test_a_wildcard_directory_grants_nothing_beside_it(tmp_path, monkeypatch):
    """Read literally, the directory is narrower than the pattern, never wider."""
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    project, sibling = tmp_path / "p [x]", tmp_path / "p x"
    project.mkdir()
    sibling.mkdir()
    (project / "f.csv").write_text("a\n1\n", encoding="utf-8")
    (sibling / "f.csv").write_text(f"a\n{SECRET}\n", encoding="utf-8")
    (tmp_path / "secret.csv").write_text(f"a\n{SECRET}\n", encoding="utf-8")

    allow = DuckDBAllowlist.none().with_declared("f.csv", within=[project], base=project)
    assert allow.paths == (str(project / "f.csv"),)
    con = secure_duckdb_connect(allow=allow)
    try:
        # DuckDB matches 'p [x]' as a pattern first, so it reads 'p x': refused.
        with pytest.raises(duckdb.PermissionException):
            con.execute(f"SELECT * FROM read_csv('{project}/f.csv')").fetchall()
        with pytest.raises(duckdb.PermissionException):
            con.execute(f"SELECT * FROM read_csv('{tmp_path}/secret.csv')").fetchall()
    finally:
        con.close()
    # A wildcard-named directory read literally is still resolved before it is confined.
    (project / "[l]").symlink_to(tmp_path)
    refused_paths = ("../secret.csv", "../*.csv", "../p x/f.csv", "[l]/secret.csv")
    for declared in refused_paths:
        with pytest.raises(DuckDBSandboxError, match="outside the directories"):
            DuckDBAllowlist.none().with_declared(declared, within=[project], base=project)
    with pytest.raises(DuckDBSandboxError, match=r"'\.\.' after a wildcard"):
        DuckDBAllowlist.none().with_declared("*/../../secret.csv", within=[project], base=project)


def test_the_readme_commands_build_from_a_wildcard_directory(tmp_path):
    """The reported case: examples/02, run as its README says, from 'repo [old]/'."""
    workspace = tmp_path / "repo [old]"
    example = REPO_ROOT / "examples" / "02-csv-to-data-product"
    target = workspace / "examples" / example.name
    target.parent.mkdir(parents=True)
    shutil.copytree(example, target)
    env = {k: v for k, v in os.environ.items() if k != "FLUID_DUCKDB_ALLOWED_DIRS"}
    contract = f"examples/{example.name}/contract.fluid.yaml"
    command = ["apply", contract, "--provider", "local", "--mode", "amend-and-build", "--yes"]

    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *command],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )

    assert run.returncode == 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}"
    out = target / "runtime" / "out" / "customer-clean-v1.csv"
    assert len(out.read_text(encoding="utf-8").splitlines()) == 5  # header + 4 rows


def test_allowlist_entries_are_deduplicated_in_linear_time():
    """De-duplicating against a tuple and a list was O(n^2). The cost may grow with the number of
    entries, not faster: a ratio, not a time, so a busy machine that slows both runs alike does
    not fail it."""

    def build(count):
        entries = [f"/data/f{i}.csv" for i in range(count)]
        return entries, tuple(entries[: count // 2])

    def run(material):
        entries, known = material
        return sandbox._new(known, [*entries, *entries])

    entries, known = build(1_250)
    assert run((entries, known)) == tuple(entries[625:])
    assert_linear_growth(build, run, small=1_250, rounds=2)
    allow = DuckDBAllowlist.none().with_paths(*entries[:100], *entries[:100])
    assert allow.with_paths(*entries[:100]).paths == tuple(entries[:100])


@pytest.mark.parametrize("target", ["../..", "{home}"])
def test_a_symlinked_runtime_does_not_grant_where_it_points(target, tmp_path, monkeypatch, printed):
    """``./runtime`` is in the working directory, the contract's own in the
    usual ``cd product && fluid apply``, so the contract's repository could
    ship ``runtime -> ../..`` and have DuckDB grant $HOME (it realpaths each
    allowlist entry). The connection is refused for the link, and says so."""
    from fluid_build.build_runners.base import _execute_embedded_sql_build

    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "credentials").write_text(f"[default]\nkey = {SECRET}\n", encoding="utf-8")
    contract_dir = home / "src" / "product"
    contract_dir.mkdir(parents=True)
    (contract_dir / "runtime").symlink_to(target.format(home=home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    monkeypatch.delenv("FLUID_UPSTREAM_CONTRACTS", raising=False)
    monkeypatch.chdir(contract_dir)

    out = contract_dir / "out" / "result.csv"
    contract = _contract(_READ_CREDENTIALS, out)
    assert _execute_embedded_sql_build(contract["builds"][0], contract, contract_dir) == 1
    assert not out.exists() or SECRET not in out.read_text(encoding="utf-8")
    assert SECRET not in "\n".join(printed)
    assert "holds the link 'runtime'" in "\n".join(printed)

    # The same build without the symlink still writes its own output.
    (contract_dir / "runtime").unlink()
    contract = _contract("SELECT 1 AS a", out)
    assert _execute_embedded_sql_build(contract["builds"][0], contract, contract_dir) == 0


def test_a_runtime_symlink_inside_the_contract_is_still_granted(tmp_path, monkeypatch):
    from fluid_build.providers._duckdb_sandbox import unaliased_dir
    from fluid_build.providers.local.local import LocalProvider

    contract_dir = tmp_path / "product"
    (contract_dir / "build" / "runtime").mkdir(parents=True)
    (contract_dir / "runtime").symlink_to("build/runtime")
    monkeypatch.chdir(contract_dir)
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)

    assert unaliased_dir("runtime") is None
    assert unaliased_dir("runtime", within=[contract_dir]) == str(contract_dir / "runtime")
    provider = LocalProvider(project="local", region="local", anchor_dir=contract_dir)
    assert str(contract_dir / "runtime") in provider._allowlist([]).dirs


@pytest.mark.parametrize("entry", ["relative/dir", "/"])
def test_bad_operator_dirs_are_refused(entry, tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_DUCKDB_ALLOWED_DIRS", entry)
    with pytest.raises(DuckDBSandboxError, match="FLUID_DUCKDB_ALLOWED_DIRS"):
        DuckDBAllowlist.none().with_declared(tmp_path / "x.csv", within=[tmp_path])


def test_contract_tests_action_cannot_declare_a_file_outside(layout):
    from types import SimpleNamespace

    from fluid_build.contract_tests import LocalProviderError, apply_action

    action = {
        "op": "add",
        "resource_type": "sql",
        "id": "steal",
        "inputs": {"s": {"path": str(layout["outside"] / "secret.csv")}},
        "outputs": {"path": str(layout["contract_dir"] / "out" / "s.csv"), "format": "csv"},
        "sql": "SELECT * FROM s",
    }
    with pytest.raises(LocalProviderError, match="FLUID_DUCKDB_ALLOWED_DIRS"):
        apply_action(action, SimpleNamespace(dry_run=False))
    assert not (layout["contract_dir"] / "out" / "s.csv").exists()


# ── one failure does not poison the run's later actions ──────────────────
#
# Every action of one apply shares one session database file. DuckDB shares one
# instance per file per process and the sandbox locks it, so a connection left
# open by a failure (its traceback keeps it alive) made every later action fail
# with "the configuration has been locked".


def _apply_after_a_failure(provider: Any, data: Path, out: Path) -> List[Dict[str, Any]]:
    actions = [
        {"op": "load_data", "path": str(data / "orders.csv"), "table_name": "orders"},
        {
            "op": "sql",
            "sql": "SELECT * FROM orders",
            "output_table": "t1",
            "outputs": [str(out / "1.csv")],
        },
        {"op": "sql", "sql": "SELECT * FROM no_such_table", "outputs": [str(out / "2.csv")]},
        {"op": "sql", "sql": "SELECT count(*) AS n FROM t1", "outputs": [str(out / "3.csv")]},
        {"op": "load_data", "path": str(data / "missing_*.csv"), "table_name": "m"},
        {"op": "sql", "sql": "SELECT count(*) AS n FROM orders", "outputs": [str(out / "4.csv")]},
        {"op": "materialize", "source_table": "t1", "dst": str(out / "5.csv")},
    ]
    return provider.apply(actions=actions)["results"]


def test_a_failing_action_does_not_fail_the_actions_after_it(layout):
    from fluid_build.providers.local.local import LocalProvider

    provider = LocalProvider(project="local", region="local", anchor_dir=layout["contract_dir"])
    out = layout["contract_dir"] / "out"

    results = _apply_after_a_failure(provider, layout["contract_dir"] / "data", out)

    assert [r["status"] for r in results] == ["ok", "ok", "error", "ok", "error", "ok", "ok"], [
        r.get("error") for r in results
    ]
    assert "no_such_table" in results[2]["error"]
    assert "No files found" in results[4]["error"]
    assert (out / "3.csv").read_text(encoding="utf-8").splitlines() == ["n", "2"]
    assert (out / "5.csv").read_text(encoding="utf-8").splitlines()[1:] == ["1,10", "2,20"]


def test_persist_mode_applies_one_after_another_after_a_failure(layout):
    """``persist=True`` shares ~/.fluid/local.db across runs in one process."""
    from fluid_build.providers.local.local import LocalProvider

    data, out = layout["contract_dir"] / "data", layout["contract_dir"] / "out"
    for _ in range(2):
        provider = LocalProvider(
            project="local", region="local", anchor_dir=layout["contract_dir"], persist=True
        )
        statuses = [r["status"] for r in _apply_after_a_failure(provider, data, out)]
        assert statuses == ["ok", "ok", "error", "ok", "error", "ok", "ok"]


def test_contract_tests_actions_share_a_file_database_after_a_failure(layout, monkeypatch):
    from types import SimpleNamespace

    from fluid_build.contract_tests import LocalProviderError, apply_action

    monkeypatch.setenv("FLUID_LOCAL_DUCKDB_PATH", str(layout["contract_dir"] / "ct.duckdb"))
    action = {
        "op": "add",
        "resource_type": "sql",
        "id": "orders",
        "inputs": {"orders": {"path": str(layout["contract_dir"] / "data" / "orders.csv")}},
        "outputs": {"path": str(layout["contract_dir"] / "out" / "r.csv"), "format": "csv"},
        "sql": "SELECT * FROM no_such_table",
    }
    # The caller keeps the failure (as a CLI reporting it does): its traceback
    # must not keep the file's locked instance open.
    with pytest.raises(LocalProviderError, match="no_such_table") as failed:
        apply_action(action, SimpleNamespace(dry_run=False))
    action["sql"] = "SELECT id FROM orders"
    apply_action(action, SimpleNamespace(dry_run=False))
    assert failed.value is not None
    assert (layout["contract_dir"] / "out" / "r.csv").exists()


def test_a_second_connection_to_an_open_file_is_refused_clearly(tmp_path):
    db = tmp_path / "shared.duckdb"
    first = secure_duckdb_connect(db, allow=DuckDBAllowlist.none())
    try:
        for config in (None, {"threads": 2}):
            with pytest.raises(DuckDBSandboxError, match="already open in this process"):
                secure_duckdb_connect(db, allow=DuckDBAllowlist.none(), config=config)
    finally:
        first.close()
    # Closed, the file opens again.
    secure_duckdb_connect(db, allow=DuckDBAllowlist.none()).close()


# ── extensions: what autoload-off costs, and what a loaded scanner reaches ─


def test_a_function_from_an_unloaded_extension_reads_as_a_sandbox_refusal(layout, printed):
    """``sqlite_scan`` (and read_xlsx, ST_Read, delta_scan, iceberg_scan) worked
    through autoloading; under the sandbox they are not in the catalog, and the
    error must say why rather than advise a SET the lock refuses."""
    from fluid_build.providers._duckdb_sandbox import is_sandbox_refusal, sandbox_refusal_hint
    from fluid_build.providers.local.util.retry import is_retryable_error

    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    with pytest.raises(duckdb.CatalogException) as refused:
        con.execute("SELECT * FROM sqlite_scan('data/app.sqlite', 't')")
    assert "exists in the sqlite_scanner extension" in str(refused.value)
    assert is_sandbox_refusal(refused.value)
    assert not is_retryable_error(refused.value)
    assert "extension autoloading off" in sandbox_refusal_hint(
        DuckDBAllowlist.none(), refused.value
    )

    rc = _build("SELECT * FROM sqlite_scan('data/app.sqlite', 't')", layout)
    assert rc == 1
    assert "extension autoloading off" in "\n".join(printed), printed


def test_contract_sql_runs_on_a_connection_with_no_database_scanner(layout, printed):
    """A loaded database scanner widens what SQL on the connection reaches (the
    tests below), so the connection contract SQL runs on must never have one."""
    rc = _build(
        "SELECT count(*) AS n FROM duckdb_functions() WHERE function_name IN "
        "('sqlite_scan', 'sqlite_attach', 'postgres_scan', 'postgres_query', 'mysql_query')",
        layout,
    )
    assert rc == 0, printed
    out = layout["contract_dir"] / "out" / "result.csv"
    assert out.read_text(encoding="utf-8").splitlines() == ["n", "0"]


def _with_extension(name: str) -> Any:
    try:
        return secure_duckdb_connect(allow=DuckDBAllowlist.none(), extensions=[name])
    except duckdb.Error as exc:
        raise extension_missing(f"the {name} extension is not installable here (offline)") from exc


_DUCKDB_2 = sandbox.duckdb_version(duckdb) >= (2, 0, 0)


def _seed_sqlite(db: Path) -> None:
    seed = duckdb.connect()
    try:
        seed.execute("INSTALL sqlite; LOAD sqlite")
    except duckdb.Error:
        raise extension_missing("the sqlite extension is not installable here (offline)")
    seed.execute(f"ATTACH '{db}' AS s (TYPE sqlite)")
    seed.execute(f"CREATE TABLE s.t AS SELECT '{SECRET}' AS v")
    seed.close()


@pytest.mark.skipif(_DUCKDB_2, reason="DuckDB 2.0 bounds the sqlite scanner (next test)")
def test_a_loaded_sqlite_scanner_is_not_bounded_by_the_allowlist(tmp_path):
    """Pins a documented limit through DuckDB 1.5: once ``sqlite`` is loaded,
    any SQLite file the process can read is reachable, whatever the allowlist
    says. A call site that loads it must keep contract SQL off the connection."""
    db = tmp_path / "elsewhere.sqlite"
    _seed_sqlite(db)

    con = _with_extension("sqlite")
    assert con.execute(f"SELECT v FROM sqlite_scan('{db}', 't')").fetchall() == [(SECRET,)]


@pytest.mark.skipif(not _DUCKDB_2, reason="through DuckDB 1.5 the scanner is unbounded")
def test_from_duckdb_2_a_loaded_sqlite_scanner_is_bounded_by_the_allowlist(tmp_path):
    """DuckDB 2.0's sqlite scanner opens files through DuckDB's file system, so
    the allowlist bounds it as it bounds ``read_csv``: a file outside, ``./..``
    out of an allowed directory and a symlink out of one are each refused,
    while a file inside is read. The engine still keeps contract SQL off a
    connection that loads a scanner (``postgres_query`` reaches what the engine
    attached before the lock)."""
    inside, outside = tmp_path / "allowed", tmp_path / "outside"
    inside.mkdir()
    outside.mkdir()
    _seed_sqlite(outside / "x.sqlite")
    _seed_sqlite(inside / "x.sqlite")
    (inside / "link.sqlite").symlink_to(outside / "x.sqlite")

    try:
        con = secure_duckdb_connect(
            allow=DuckDBAllowlist.none().with_dirs(inside), extensions=["sqlite"]
        )
    except duckdb.Error as exc:
        raise extension_missing("the sqlite extension is not installable here") from exc
    assert con.execute(f"SELECT v FROM sqlite_scan('{inside}/x.sqlite', 't')").fetchall() == [
        (SECRET,)
    ]
    for refused in (
        f"SELECT v FROM sqlite_scan('{outside}/x.sqlite', 't')",
        f"SELECT v FROM sqlite_scan('{inside}/./../outside/x.sqlite', 't')",
        f"SELECT v FROM sqlite_scan('{inside}/link.sqlite', 't')",
        f"ATTACH '{outside}/x.sqlite' AS o (TYPE sqlite)",
    ):
        with pytest.raises(duckdb.PermissionException):
            con.execute(refused).fetchall()


@pytest.mark.skipif(_DUCKDB_2, reason="DuckDB 2.0's postgres extension has no postgres_scan")
def test_a_loaded_postgres_scanner_is_not_bounded_by_the_allowlist():
    """Pins a documented limit through DuckDB 1.5: ``postgres_scan`` opens its
    own socket, so the failure is the server's (nothing listens), not the
    sandbox's refusal."""
    con = _with_extension("postgres")
    with pytest.raises(duckdb.Error) as failed:
        con.execute(
            "SELECT * FROM postgres_scan('host=127.0.0.1 port=9 connect_timeout=2', 'public', 't')"
        )
    assert not isinstance(failed.value, duckdb.PermissionException), failed.value
    assert "Permission Error" not in str(failed.value)


@pytest.mark.parametrize("extension", ["postgres", "mysql"])
def test_after_the_lock_no_database_can_be_attached_through_a_loaded_scanner(extension):
    """On every version: ``postgres_query`` / ``mysql_query`` reach only the
    databases the engine attached before the lock, which is how the duckdb
    runner reads a postgres or mysql source."""
    con = _with_extension(extension)
    with pytest.raises(duckdb.PermissionException, match="disabled through configuration"):
        con.execute(f"ATTACH 'host=127.0.0.1 port=9 connect_timeout=1' AS x (TYPE {extension})")


@pytest.mark.parametrize("extension", ["sqlite", "postgres", "mysql"])
def test_the_sql_check_refuses_every_statement_on_a_connection_that_loads_a_scanner(
    tmp_path, extension
):
    """The rule above, kept by the check every place that runs contract SQL calls first: on a
    connection that loads a database scanner, it refuses any SQL, on every DuckDB version, so
    SQL from a contract cannot reach a file or a host through the scanner (``sqlite_scan`` and
    ``postgres_scan`` through 1.5), and an ATTACH is refused before DuckDB sees it."""
    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    db = tmp_path / "elsewhere.sqlite"
    con = _with_extension(extension)
    for sql in (
        "SELECT 1",
        f"SELECT v FROM sqlite_scan('{db}', 't')",
        f"ATTACH '{db}' AS z (TYPE sqlite)",
        "SELECT * FROM postgres_scan('host=127.0.0.1 port=9 connect_timeout=1', 'public', 't')",
    ):
        with pytest.raises(DuckDBSandboxError, match="reads a source database"):
            confine_connection_sql(con, sql)


def test_a_scanner_loaded_before_the_lock_counts_as_one_named(tmp_path):
    """A call site that loads the scanner in ``before_lock`` (as the duckdb runner does for a
    sqlite source) gets the same connection as one that names it in ``extensions``."""
    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    db = tmp_path / "elsewhere.sqlite"
    _seed_sqlite(db)
    con = secure_duckdb_connect(
        allow=DuckDBAllowlist.none(), before_lock=lambda c: c.execute("LOAD sqlite")
    )
    with pytest.raises(DuckDBSandboxError, match="reads a source database"):
        confine_connection_sql(con, f"SELECT v FROM sqlite_scan('{db}', 't')")


def test_a_cursor_of_a_connection_that_loads_a_scanner_is_refused_as_well(tmp_path):
    """A cursor shares its connection's database instance, scanner and all, and is another
    object with no record of its own: the check reads the scanner from the instance's catalog.
    So does a connection this module did not open."""
    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    db = tmp_path / "elsewhere.sqlite"
    con = _with_extension("sqlite")
    with pytest.raises(DuckDBSandboxError, match="reads a source database"):
        confine_connection_sql(con.cursor(), f"SELECT v FROM sqlite_scan('{db}', 't')")
    plain = duckdb.connect()
    try:
        plain.execute("LOAD sqlite")
        with pytest.raises(DuckDBSandboxError, match="reads a source database"):
            confine_connection_sql(plain, "SELECT 1")
    finally:
        plain.close()


def test_a_cursor_of_a_connection_with_no_scanner_is_let_through():
    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    cursor = con.cursor()
    confine_connection_sql(cursor, "SELECT 1")
    assert cursor.execute("SELECT 41 + 1").fetchone() == (42,)


def test_the_sql_check_still_lets_a_query_through_on_a_connection_with_no_scanner():
    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    confine_connection_sql(con, "SELECT 1")
    assert con.execute("SELECT 41 + 1").fetchone() == (42,)


# ── the helper's own guarantees ──────────────────────────────────────────


def test_allowed_directory_is_a_directory_not_a_name_prefix(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data-other").mkdir()
    (tmp_path / "data-other" / "x.csv").write_text("a\n1\n", encoding="utf-8")
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(tmp_path / "data"))
    with pytest.raises(duckdb.PermissionException):
        con.execute(f"SELECT * FROM read_csv('{tmp_path}/data-other/x.csv')")


def test_none_allowlist_reaches_no_file(tmp_path):
    (tmp_path / "x.csv").write_text("a\n1\n", encoding="utf-8")
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none())
    assert con.execute("SELECT 41 + 1").fetchone() == (42,)
    with pytest.raises(duckdb.PermissionException):
        con.execute(f"SELECT * FROM read_csv('{tmp_path}/x.csv')")


def test_tilde_follows_home_and_cannot_disagree_with_it(tmp_path, monkeypatch):
    """duckdb/duckdb#26064: '~' must mean $HOME both when checked and when opened."""
    home, allowed = tmp_path / "home", tmp_path / "allowed"
    home.mkdir()
    allowed.mkdir()
    (home / "s.csv").write_text(f"who\n{SECRET}\n", encoding="utf-8")
    (allowed / "s.csv").write_text("who\nallowed\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))

    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(allowed))
    with pytest.raises(duckdb.PermissionException):
        con.execute("SELECT * FROM read_csv('~/s.csv')").fetchall()
    with pytest.raises(duckdb.Error):
        con.execute("SET home_directory = '/'")

    # And when $HOME itself is granted, '~' reads $HOME, not something else.
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(home))
    assert con.execute("SELECT * FROM read_csv('~/s.csv')").fetchall() == [(SECRET,)]


def test_file_database_writes_and_checkpoints_under_the_lock(tmp_path):
    """A file-backed database needs no grant of its own (WAL + checkpoint)."""
    db = tmp_path / "db" / "run.duckdb"
    db.parent.mkdir()
    con = secure_duckdb_connect(db, allow=DuckDBAllowlist.none())
    con.execute("CREATE TABLE t AS SELECT range AS a FROM range(50000)")
    con.execute("INSERT INTO t SELECT * FROM range(10)")
    con.execute("CHECKPOINT")
    con.close()
    con = secure_duckdb_connect(db, allow=DuckDBAllowlist.none(), read_only=True)
    assert con.execute("SELECT count(*) FROM t").fetchone() == (50010,)
    # ...and the database's directory was not granted to the SQL.
    (db.parent / "neighbour.csv").write_text("a\n1\n", encoding="utf-8")
    with pytest.raises(duckdb.PermissionException):
        con.execute(f"SELECT * FROM read_csv('{db.parent}/neighbour.csv')")


def test_before_lock_attach_is_readable_but_a_new_attach_is_not(tmp_path):
    src = tmp_path / "src.duckdb"
    seed = duckdb.connect(str(src))
    seed.execute("CREATE TABLE t AS SELECT 7 AS v")
    seed.close()
    other = tmp_path / "other.duckdb"
    duckdb.connect(str(other)).close()

    con = secure_duckdb_connect(
        allow=DuckDBAllowlist.none(),
        before_lock=lambda c: c.execute(f"ATTACH '{src}' AS s (READ_ONLY)"),
    )
    assert con.execute("SELECT v FROM s.t").fetchone() == (7,)
    with pytest.raises(duckdb.PermissionException):
        con.execute(f"ATTACH '{other}' AS o")


def test_config_is_applied_before_the_lock_and_frozen_after(tmp_path):
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none(), config={"threads": 3})
    assert con.execute("SELECT current_setting('threads')").fetchone() == (3,)
    for statement in (
        "SET threads = 1",
        "SET enable_external_access = true",
        "SET autoload_known_extensions = true",
        "SET allow_persistent_secrets = true",
        "RESET lock_configuration",
    ):
        with pytest.raises(duckdb.Error):
            con.execute(statement)


def test_settings_read_back_as_locked_down(tmp_path):
    con = secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(tmp_path))
    settings = dict(
        con.execute(
            "SELECT name, value FROM duckdb_settings() WHERE name IN ("
            "'enable_external_access', 'lock_configuration', 'autoload_known_extensions', "
            "'autoinstall_known_extensions', 'allow_persistent_secrets', "
            "'allow_community_extensions', 'allowed_directories')"
        ).fetchall()
    )
    assert settings["enable_external_access"] == "false"
    assert settings["lock_configuration"] == "true"
    assert settings["autoload_known_extensions"] == "false"
    assert settings["autoinstall_known_extensions"] == "false"
    assert settings["allow_persistent_secrets"] == "false"  # pragma: allowlist secret
    assert settings["allow_community_extensions"] == "false"
    assert str(tmp_path) in settings["allowed_directories"]


@pytest.mark.parametrize(
    "entry",
    ["~", "~/data", "/", "s3://bucket/data/"],
)
def test_bad_local_allowlist_entries_are_refused(entry):
    with pytest.raises(DuckDBSandboxError):
        DuckDBAllowlist.none().with_dirs(entry)


@pytest.mark.parametrize(
    "prefix",
    ["/local/path", "ftp://host/x/", "s3://bucket/a/../b/"],
)
def test_bad_remote_prefixes_are_refused(prefix):
    with pytest.raises(DuckDBSandboxError):
        DuckDBAllowlist.none().with_remote(prefix)


def test_declared_locations_grant_the_narrowest_thing(tmp_path):
    (tmp_path / "dir").mkdir()
    allow = DuckDBAllowlist.none().with_locations(
        tmp_path / "file.csv",
        tmp_path / "dir",
        f"{tmp_path}/landing/*/part-*.parquet",
        "s3://bucket/bronze/orders/*.parquet",
        "https://host/data/file.csv",
        "gs://whole-bucket",
        "s3://b2/*.parquet",
    )
    # A glob grants the directory above its first wildcard: DuckDB's own
    # expansion adds files a listing now would miss (dotfiles, later arrivals).
    assert allow.paths == (str(tmp_path / "file.csv"),)
    assert allow.dirs == (str(tmp_path / "dir"), str(tmp_path / "landing"))
    assert allow.remote_prefixes == (
        "s3://bucket/bronze/orders/",
        "https://host/data/",
        "gs://whole-bucket/",
        "s3://b2/",
    )


def test_copy_tmp_path_names_the_file_duckdb_writes_before_it_replaces_one(tmp_path):
    """Pinned against the installed DuckDB: granted the file alone, a second
    ``COPY ... TO`` it is refused on exactly the path ``copy_tmp_path`` names;
    granted both, it replaces the file and leaves nothing beside it."""
    target = tmp_path / "orders.parquet"
    only_target = DuckDBAllowlist.none().with_paths(target)

    def copy(allow: DuckDBAllowlist, value: int) -> None:
        con = secure_duckdb_connect(allow=allow)
        try:
            con.execute(f"COPY (SELECT {value} AS v) TO '{target}' (FORMAT parquet)")
        finally:
            con.close()

    copy(only_target, 1)  # nothing to replace yet, so no sibling
    with pytest.raises(duckdb.PermissionException) as refused:
        copy(only_target, 2)
    assert sandbox.copy_tmp_path(target) in str(refused.value)

    copy(only_target.with_paths(sandbox.copy_tmp_path(target)), 3)
    con = duckdb.connect()
    try:
        assert con.execute(f"SELECT v FROM '{target}'").fetchall() == [(3,)]
    finally:
        con.close()
    assert [p.name for p in tmp_path.iterdir()] == ["orders.parquet"]


def test_copy_tmp_paths_grants_no_sibling_duckdb_cannot_write(tmp_path):
    """A rewrite of a local file needs its ``tmp_`` sibling. A URL and a
    directory are written in place, and a ``tmp_`` name past NAME_MAX could not
    be created (granting one raised ``ENAMETOOLONG`` from the grant's checks)."""
    target = tmp_path / "orders.parquet"
    assert sandbox.copy_tmp_paths(target) == (sandbox.copy_tmp_path(target),)
    assert sandbox.copy_tmp_paths("s3://landing/out/orders.parquet") == ()
    assert sandbox.copy_tmp_paths(tmp_path) == ()
    longest = tmp_path / ("x" * 247 + ".csv")  # tmp_ + 251 = 255 bytes
    assert sandbox.copy_tmp_paths(longest) == (sandbox.copy_tmp_path(longest),)
    assert sandbox.copy_tmp_paths(tmp_path / ("x" * 248 + ".csv")) == ()


@pytest.mark.parametrize("version", ["1.4.4", "1.4.3", "1.2.2", "0.10.0", "garbage", None])
def test_a_duckdb_older_than_the_floor_is_refused(version, monkeypatch):
    monkeypatch.setattr(duckdb, "__version__", version, raising=False)
    with pytest.raises(DuckDBSandboxError):
        secure_duckdb_connect(allow=DuckDBAllowlist.none())


@pytest.mark.parametrize("version", ["3.0.0", "3.1.0", "10.2.3"])
def test_duckdb_3_and_later_are_refused_with_the_supported_range(version, monkeypatch):
    monkeypatch.setattr(duckdb, "__version__", version, raising=False)
    with pytest.raises(DuckDBSandboxError) as refused:
        secure_duckdb_connect(allow=DuckDBAllowlist.none())
    assert "DuckDB 3.x or later is not supported yet" in refused.value.what
    assert sandbox.SUPPORTED_DUCKDB_SPEC in refused.value.fix


@pytest.mark.parametrize("version", ["2.0.0", "2.0.1", "2.1.0", "2.0.0rc1"])
def test_duckdb_2_is_accepted(version, monkeypatch):
    monkeypatch.setattr(duckdb, "__version__", version, raising=False)
    assert sandbox._require_supported(duckdb) == tuple(
        int(n) for n in re.match(r"\d+\.\d+\.\d+", version).group(0).split(".")
    )


@pytest.mark.parametrize("version", ["1.5.0", "1.5.1", "1.5.6", "1.9.9"])
def test_duckdb_1_5_and_later_1_x_are_accepted(version, monkeypatch):
    monkeypatch.setattr(duckdb, "__version__", version, raising=False)
    assert sandbox._require_supported(duckdb) == tuple(int(n) for n in version.split("."))


# ── DuckDB 2.0 releases fold '..' before the links in a path ─────────────


@pytest.fixture
def new_run(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A run that has not warned yet, with no operator setting."""
    monkeypatch.setattr(sandbox, "_PATH_CHECK_WARNED", set())
    monkeypatch.delenv(sandbox.PATH_CHECK_ENV, raising=False)
    return monkeypatch


def _path_check_warnings(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("duckdb_path_check_folds_dotdot")
    ]


@pytest.mark.parametrize(
    "version, folds",
    [
        ((2, 0, 0), True),
        ((2, 0, 1), True),
        ((2, 0, 2), True),  # a later 2.0 release, until one is known to carry the change
        ((1, 5, 6), False),
        ((2, 1, 0), False),  # cut from DuckDB's main branch, which carries the change
    ],
)
def test_the_2_0_releases_fold_dotdot_before_links(version, folds) -> None:
    assert sandbox.folds_dotdot_before_links(version) is folds


@pytest.mark.parametrize("version", [(2, 0, 0), (2, 0, 1)])
def test_a_folding_duckdb_warns_once_per_run(version, new_run, tmp_path, caplog) -> None:
    allow = DuckDBAllowlist.none().with_dirs(tmp_path)
    with caplog.at_level(logging.WARNING, logger=sandbox.__name__):
        sandbox._check_path_release(version, allow)
        sandbox._check_path_release(version, allow)
    (message,) = _path_check_warnings(caplog)
    have = ".".join(str(n) for n in version)
    assert f"DuckDB {have}" in message
    assert "duckdb<2" in message
    assert "by its text and can open another one" in message
    assert f"{sandbox.PATH_CHECK_ENV}=strict" in message


class TestWhatTheWarningSays:
    def test_what_to_do_comes_first_and_then_why(self, new_run, tmp_path, caplog) -> None:
        allow = DuckDBAllowlist.none().with_dirs(tmp_path)
        with caplog.at_level(logging.WARNING, logger=sandbox.__name__):
            sandbox._check_path_release((2, 0, 4), allow)
        (message,) = _path_check_warnings(caplog)

        assert message.startswith(
            "duckdb_path_check_folds_dotdot: For contracts that you wrote yourself, nothing "
            "has to be done. For contracts of other people, install duckdb<2 "
        )
        todo, why = message.split(". DuckDB 2.0.4 ")
        assert f"{sandbox.PATH_CHECK_ENV}=strict" in todo
        assert "stops before it opens local files" in todo
        assert why.count(".") == 1 and "can open another one" in why


@pytest.mark.parametrize("value", ["strict", "STRICT", " strict "])
def test_the_operator_can_refuse_a_folding_duckdb(value, new_run, tmp_path) -> None:
    new_run.setenv(sandbox.PATH_CHECK_ENV, value)
    new_run.setattr(duckdb, "__version__", "2.0.1", raising=False)
    with pytest.raises(DuckDBSandboxError) as refused:
        secure_duckdb_connect(allow=DuckDBAllowlist.none().with_dirs(tmp_path))
    assert "DuckDB 2.0.1" in refused.value.what
    assert f"{sandbox.PATH_CHECK_ENV}=strict" in refused.value.what
    assert "by its text" in refused.value.why
    assert "duckdb<2" in refused.value.fix


@pytest.mark.parametrize("value", ["", "warn", "Warn"])
def test_warn_is_the_default(value, new_run, tmp_path, caplog) -> None:
    new_run.setenv(sandbox.PATH_CHECK_ENV, value)
    with caplog.at_level(logging.WARNING, logger=sandbox.__name__):
        sandbox._check_path_release((2, 0, 1), DuckDBAllowlist.none().with_paths(tmp_path / "a"))
    assert len(_path_check_warnings(caplog)) == 1


@pytest.mark.parametrize("version", [(2, 0, 1), (1, 5, 6), (2, 1, 0)])
def test_an_unknown_path_check_value_is_refused(version, new_run, tmp_path) -> None:
    """A mistyped value is said on every release, not only where it would apply."""
    new_run.setenv(sandbox.PATH_CHECK_ENV, "sometimes")
    with pytest.raises(DuckDBSandboxError) as refused:
        sandbox._check_path_release(version, DuckDBAllowlist.none().with_dirs(tmp_path))
    assert sandbox.PATH_CHECK_ENV in refused.value.what
    assert "warn" in refused.value.why and "strict" in refused.value.why
    assert "sometimes" not in str(refused.value)  # a value is never echoed


@pytest.mark.parametrize("value", ["", "strict"])
def test_a_connection_that_reads_no_file_is_not_checked(value, new_run, caplog) -> None:
    """With no folder or file granted, no path can pass the check: in-memory work runs."""
    new_run.setenv(sandbox.PATH_CHECK_ENV, value)
    with caplog.at_level(logging.WARNING, logger=sandbox.__name__):
        sandbox._check_path_release((2, 0, 1), DuckDBAllowlist.none())
        sandbox._check_path_release((2, 0, 1), DuckDBAllowlist.none().with_remote("s3://beds/"))
    assert _path_check_warnings(caplog) == []


@pytest.mark.parametrize("version", [(1, 5, 6), (2, 1, 0), (2, 2, 0)])
def test_other_releases_are_not_checked(version, new_run, tmp_path, caplog) -> None:
    new_run.setenv(sandbox.PATH_CHECK_ENV, "strict")
    with caplog.at_level(logging.WARNING, logger=sandbox.__name__):
        sandbox._check_path_release(version, DuckDBAllowlist.none().with_dirs(tmp_path))
    assert _path_check_warnings(caplog) == []


def test_the_installed_duckdb_is_checked_when_a_connection_opens(new_run, tmp_path, caplog):
    """The real connection path, on the DuckDB this run has installed."""
    if not sandbox.folds_dotdot_before_links(sandbox.duckdb_version(duckdb)):
        pytest.skip("the installed DuckDB does not fold '..' before links")
    allow = DuckDBAllowlist.none().with_dirs(tmp_path)
    with caplog.at_level(logging.WARNING, logger=sandbox.__name__):
        for _ in range(2):
            secure_duckdb_connect(allow=allow).close()
    assert len(_path_check_warnings(caplog)) == 1
    new_run.setenv(sandbox.PATH_CHECK_ENV, "strict")
    with pytest.raises(DuckDBSandboxError):
        secure_duckdb_connect(allow=allow)


def test_another_application_can_still_open_a_connection_the_way_it_does():
    """``DuckDBAllowlist.none()`` and ``secure_duckdb_connect(":memory:", allow=...)`` are a
    contract with code beyond this repository: the names, the module path and these call
    shapes stay as they are."""
    # Imported by name from the module path, as the other application does.
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    allow = DuckDBAllowlist.none()
    con = secure_duckdb_connect(":memory:", allow=allow)
    try:
        assert con.execute("SELECT 42").fetchone() == (42,)
    finally:
        con.close()


def test_the_floor_matches_the_declared_dependency():
    """pyproject's duckdb floor and the runtime floor are the same number."""
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    floor = ".".join(str(n) for n in MIN_DUCKDB_VERSION)
    assert re.search(rf'"duckdb>={re.escape(floor)}(,<[0-9]+)?"', pyproject)


def test_the_installed_duckdb_meets_the_floor():
    assert sandbox.duckdb_version(duckdb) >= MIN_DUCKDB_VERSION


# ── no connection bypasses the helper ────────────────────────────────────


_HELPER = PACKAGE / "providers" / "_duckdb_sandbox.py"


def _duckdb_aliases(tree: ast.AST) -> tuple:
    """Names bound to the duckdb module, and to anything imported from it."""
    modules, members = {"duckdb"}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "duckdb":
                    modules.add(alias.asname or "duckdb")
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and (node.module or "").split(".")[0] == "duckdb"
        ):
            for alias in node.names:
                members.add(alias.asname or alias.name)
    return modules, members


#: Functions of the duckdb module that take no connection and read nothing but
#: their argument. ``tokenize`` splits a SQL string into token offsets and
#: types (``_duckdb_compat`` finds a statement's trailing comments with it);
#: unlike ``duckdb.sql`` and the other module-level functions, it has no
#: ``connection`` parameter and runs no SQL.
_CONNECTIONLESS = frozenset({"tokenize"})


def _bypasses(path: Path) -> List[str]:
    """Each place ``path`` opens or queries DuckDB without the helper.

    * any call on the duckdb module (``duckdb.connect``, ``duckdb.sql`` and the
      other module-level functions run on an unsandboxed default connection),
      except the :data:`_CONNECTIONLESS` ones;
    * a function imported from duckdb (``from duckdb import connect``);
    * ``<anything named like duck>.connect(...)``, which catches the module
      held in a variable (``self._duckdb.connect``, ``_Duck.get().connect``).
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    modules, members = _duckdb_aliases(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        where = (
            f"{path.relative_to(REPO_ROOT) if REPO_ROOT in path.parents else path}:{node.lineno}"
        )
        if isinstance(func, ast.Attribute):
            receiver = func.value
            if isinstance(receiver, ast.Name) and receiver.id in modules:
                if func.attr not in _CONNECTIONLESS:
                    found.append(f"{where} duckdb.{func.attr}(...)")
            elif func.attr == "connect" and "duck" in ast.unparse(receiver).lower():
                found.append(f"{where} {ast.unparse(func)}(...)")
        elif isinstance(func, ast.Name) and func.id in members:
            found.append(f"{where} {func.id}(...) imported from duckdb")
    return found


def test_a_connectionless_duckdb_function_is_not_a_bypass(tmp_path):
    """``duckdb.tokenize`` runs no SQL; the exemption is that name alone."""
    # A default-connection function documents its ``connection`` parameter;
    # tokenize has none, on 1.5 and 2.x.
    assert "connection" in (duckdb.execute.__doc__ or "")
    assert "connection" not in (duckdb.tokenize.__doc__ or "")
    sample = tmp_path / "probe.py"
    sample.write_text("import duckdb\nduckdb.tokenize('SELECT 1 -- c')\n", encoding="utf-8")
    assert _bypasses(sample) == []
    sample.write_text("import duckdb\nduckdb.tokenizer('SELECT 1')\n", encoding="utf-8")
    assert _bypasses(sample)


def test_the_bypass_detector_sees_the_helpers_own_connect():
    """A guard that has never fired proves nothing: it must see the one real call."""
    assert [b for b in _bypasses(_HELPER) if "duckdb.connect(" in b]


@pytest.mark.parametrize(
    "shape",
    [
        "import duckdb\nduckdb.connect(':memory:')\n",
        "def f():\n    import duckdb\n    return duckdb.connect()\n",
        "import duckdb as ddb\nddb.sql('select 1')\n",
        "from duckdb import connect\nconnect()\n",
        "from duckdb import connect as c\nc(':memory:')\n",
        "class X:\n    def f(self):\n        return self._duckdb.connect(':memory:')\n",
        "def f():\n    return _Duck.get().connect(database='x.db')\n",
    ],
)
def test_the_bypass_detector_catches_each_shape(shape, tmp_path):
    sample = tmp_path / "probe.py"
    sample.write_text(shape, encoding="utf-8")
    assert _bypasses(sample), shape


def test_every_duckdb_connection_goes_through_the_sandbox():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if path == _HELPER:
            continue
        offenders.extend(_bypasses(path))
    assert not offenders, (
        "DuckDB opened or queried without fluid_build.providers._duckdb_sandbox."
        "secure_duckdb_connect; contract SQL on these connections can read any host "
        "file:\n  " + "\n  ".join(offenders)
    )


def test_no_raw_connect_in_the_helper_beyond_its_one_call():
    calls = [b for b in _bypasses(_HELPER) if "duckdb." in b]
    assert len(calls) == 1, calls


if os.name == "nt":  # pragma: no cover - the sandbox tests assume POSIX paths
    pytestmark = pytest.mark.skip(reason="POSIX paths")
