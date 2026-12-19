# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply RELEASE_DIR`` from an empty working folder, through the real CLI.

``fluid ship --release-dir`` seals a release in a checkout; the checkout is then never used
again. The release is applied from a folder that holds nothing, as a container with only the
release mounted would: what the builds write lands in the working folder, and the bundle is
unpacked below ``.fluid/release/<manifest digest>/`` there.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterator, Optional

import pytest
import yaml

import fluid_build

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("in_a_scratch_directory")]

REPO_ROOT = Path(fluid_build.__file__).resolve().parent.parent

SQL_CONTRACT = {
    "fluidVersion": "0.7.5",
    "kind": "DataProduct",
    "id": "example.library_loans",
    "name": "Loans",
    "domain": "library",
    "metadata": {"layer": "Silver", "owner": {"team": "data-platform"}},
    "builds": [
        {
            "id": "loans",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 1 AS id, 'Dune' AS title UNION ALL SELECT 2, 'Emma'"},
            "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
            "outputs": ["loans"],
        }
    ],
    "exposes": [
        {
            "exposeId": "loans",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "out/loans.csv"},
            },
            "contract": {
                "schema": [{"name": "id", "type": "integer"}, {"name": "title", "type": "string"}]
            },
        }
    ],
}

DBT_CONTRACT = {
    "fluidVersion": "0.7.5",
    "kind": "DataProduct",
    "id": "example.library_orders",
    "name": "Orders (dbt)",
    "domain": "library",
    "metadata": {"layer": "Silver", "owner": {"team": "data-platform"}},
    "builds": [
        {
            "id": "transform",
            "pattern": "hybrid-reference",
            "engine": "dbt-duckdb",
            "repository": "./dbt",
            "properties": {"model": "orders"},
            "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
            "outputs": ["orders"],
        }
    ],
    "exposes": [
        {
            "exposeId": "orders",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "./out/orders.parquet"},
            },
            "contract": {
                "schema": [
                    {"name": "id", "type": "INTEGER", "required": True},
                    {"name": "amount", "type": "DOUBLE", "required": False},
                ]
            },
        }
    ],
}

DBT_FILES: Dict[str, str] = {
    "dbt_project.yml": "name: orders_dbt\nversion: '1.0.0'\nprofile: orders_dbt\n",
    "models/orders.sql": "select 1 as id, 9.5 as amount\n",
}


def _cli(cwd: Path, *args: str, umask: Optional[int] = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    for name in ("FLUID_RUN_ID", "FLUID_ENV", "GENERATE_EMIT", "APPLY_MODE"):
        env.pop(name, None)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO_ROOT), env.get("PYTHONPATH")) if p)
    env["COLUMNS"] = "200"
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        preexec_fn=(lambda: os.umask(umask)) if umask is not None else None,
    )


def _output(done: subprocess.CompletedProcess) -> str:
    return done.stdout + done.stderr


def _seal(root: Path, contract: Dict[str, object], files: Optional[Dict[str, str]] = None) -> Path:
    """Seal a release of ``contract`` in a checkout at ``root``, then remove the checkout."""
    import shutil

    root.mkdir(parents=True)
    (root / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    for rel, text in (files or {}).items():
        path = root / "dbt" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    done = _cli(
        root,
        "ship",
        "contract.fluid.yaml",
        "--env",
        "dev",
        "--until",
        "plan",
        "--apply-mode",
        "amend-and-build",
        "--no-strict",
        "--no-exit-on-drift",
        "--ci-output",
        "plain",
        "--release-dir",
        "rel",
    )
    assert done.returncode == 0, _output(done)[-3000:]
    sealed = root.parent / f"{root.name}-release"
    shutil.copytree(root / "rel", sealed)
    shutil.rmtree(root)  # the checkout is gone: only the release is left
    return sealed


@pytest.fixture(scope="module")
def sql_release(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _seal(tmp_path_factory.mktemp("sql") / "checkout", SQL_CONTRACT)


@pytest.fixture(scope="module")
def dbt_release(tmp_path_factory: pytest.TempPathFactory) -> Path:
    pytest.importorskip("dbt.adapters.duckdb")
    return _seal(tmp_path_factory.mktemp("dbt") / "checkout", DBT_CONTRACT, DBT_FILES)


@pytest.fixture
def empty(tmp_path: Path) -> Iterator[Path]:
    folder = tmp_path / "workspace"
    folder.mkdir()
    yield folder


def _apply(work: Path, release: Path, *extra: str) -> subprocess.CompletedProcess:
    return _cli(
        work, "apply", str(release), "--env", "dev", "--mode", "amend-and-build", "--yes", *extra
    )


def _tree(root: Path) -> Dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _unpacked(work: Path) -> Path:
    folders = [p for p in (work / ".fluid" / "release").iterdir() if ".partial-" not in p.name]
    assert len(folders) == 1
    return folders[0]


# ---------------------------------------------------------------------------
# Inline SQL
# ---------------------------------------------------------------------------


def test_an_inline_sql_release_applies_from_an_empty_folder(empty: Path, sql_release: Path) -> None:
    done = _apply(empty, sql_release)
    assert done.returncode == 0, _output(done)[-3000:]
    landed = (empty / "out" / "loans.csv").read_text()
    assert "Dune" in landed and "Emma" in landed
    assert not (empty / "contract.fluid.yaml").exists()  # nothing of a checkout is here
    assert (_unpacked(empty) / "project" / "contract.fluid.yaml").is_file()


def test_the_release_is_read_and_never_written(empty: Path, sql_release: Path) -> None:
    before = (_tree(sql_release), sorted(p.name for p in sql_release.rglob("*")))
    assert _apply(empty, sql_release).returncode == 0
    assert (_tree(sql_release), sorted(p.name for p in sql_release.rglob("*"))) == before


def test_a_release_on_a_read_only_mount_applies(empty: Path, sql_release: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes to a read-only mode")
    for path in [sql_release, *sql_release.rglob("*")]:
        path.chmod(path.stat().st_mode & ~0o222)
    try:
        done = _apply(empty, sql_release)
    finally:
        for path in [sql_release, *sql_release.rglob("*")]:
            path.chmod(path.stat().st_mode | 0o200)
    assert done.returncode == 0, _output(done)[-3000:]


def test_the_same_release_applied_twice_reuses_what_it_unpacked(
    empty: Path, sql_release: Path
) -> None:
    assert _apply(empty, sql_release).returncode == 0
    unpacked = _unpacked(empty)
    before = _tree(unpacked)
    again = _apply(empty, sql_release)
    assert again.returncode == 0, _output(again)[-3000:]
    assert "reusing" in _output(again)
    assert _tree(unpacked) == before


def test_state_and_outputs_stay_in_the_working_folder(empty: Path, sql_release: Path) -> None:
    assert _apply(empty, sql_release).returncode == 0
    assert (empty / "out" / "loans.csv").is_file()
    assert (empty / "runtime").is_dir()
    unpacked = _unpacked(empty)
    # the unpacked release holds no output and no state of the run
    assert not (unpacked / "project" / "out").exists()
    assert not list(unpacked.rglob("*.jsonl"))


def test_a_changed_release_is_refused_before_anything_is_written(
    empty: Path, sql_release: Path, tmp_path: Path
) -> None:
    import shutil

    copy = tmp_path / "copy"
    shutil.copytree(sql_release, copy)
    plan = copy / "plan.json"
    plan.write_text(plan.read_text().replace('"amend-and-build"', '"replace-and-build"'))
    done = _apply(empty, copy)
    assert done.returncode == 1
    assert "apply_release_not_intact" in _output(done)
    assert not (empty / "out").exists() and not (empty / "runtime").exists()
    assert not (empty / ".fluid").exists()


def test_the_wrong_environment_is_refused_by_the_real_cli(empty: Path, sql_release: Path) -> None:
    done = _cli(empty, "apply", str(sql_release), "--env", "prod", "--yes")
    assert done.returncode == 1
    assert "apply_release_env_mismatch" in _output(done)
    assert not (empty / ".fluid").exists() and not (empty / "runtime").exists()


def test_a_release_does_not_take_a_bundle_too(empty: Path, sql_release: Path) -> None:
    done = _apply(empty, sql_release, "--bundle", str(sql_release / "bundle.tgz"))
    assert done.returncode == 2
    assert "apply_release_input_conflict" in _output(done)


# ---------------------------------------------------------------------------
# dbt
# ---------------------------------------------------------------------------


def test_a_dbt_release_applies_from_an_empty_folder(empty: Path, dbt_release: Path) -> None:
    done = _apply(empty, dbt_release)
    text = _output(done)
    assert done.returncode == 0, text[-4000:]
    project = _unpacked(empty) / "project" / "dbt"
    assert (project / "dbt_project.yml").read_text() == DBT_FILES["dbt_project.yml"]
    assert "bundle_mismatch" not in text
    assert not (empty / "dbt").exists()  # no project was ever in the working folder
    assert list((project / "target").glob("*.duckdb"))


def test_a_dbt_release_applied_twice_still_reuses_its_folder(
    empty: Path, dbt_release: Path
) -> None:
    """dbt writes ``target/`` and ``logs/`` into the unpacked project; they are not a change."""
    assert _apply(empty, dbt_release).returncode == 0
    again = _apply(empty, dbt_release)
    assert again.returncode == 0, _output(again)[-4000:]
    assert "reusing" in _output(again)


def test_an_edited_dbt_project_is_not_run(empty: Path, dbt_release: Path) -> None:
    assert _apply(empty, dbt_release).returncode == 0
    model = _unpacked(empty) / "project" / "dbt" / "models" / "orders.sql"
    model.write_text("select 2 as id, 1.5 as amount\n")
    done = _apply(empty, dbt_release)
    assert done.returncode == 1
    text = _output(done)
    assert "apply_release_archive_refused" in text and "orders.sql" in text
    assert model.read_text() == "select 2 as id, 1.5 as amount\n"  # never overwritten


def test_the_release_names_what_it_is_in_its_own_digests(sql_release: Path) -> None:
    index = json.loads((sql_release / "release.json").read_text())
    assert index["identity"]["environment"] == "dev"
    assert index["identity"]["bundle"]["manifest_digest"].startswith("sha256:")


# ---------------------------------------------------------------------------
# A dry run, a release folder named like a contract, and the notes a run prints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["sql_release", "dbt_release"])
def test_a_dry_run_from_an_empty_folder_writes_nothing(
    empty: Path, which: str, request: pytest.FixtureRequest
) -> None:
    release = request.getfixturevalue(which)
    before = _tree(release)
    done = _apply(empty, release, "--dry-run")
    assert done.returncode == 0, _output(done)[-3000:]
    assert "Nothing was unpacked or applied" in _output(done)
    assert list(empty.iterdir()) == []
    assert _tree(release) == before


def test_a_dry_run_without_the_mode_of_the_plan_is_refused_before_any_write(
    empty: Path, sql_release: Path
) -> None:
    done = _cli(empty, "apply", str(sql_release), "--env", "dev", "--dry-run", "--yes")
    assert done.returncode == 1
    assert "apply_plan_mode_mismatch" in _output(done)
    assert list(empty.iterdir()) == []


def test_a_release_folder_named_like_a_contract_applies_in_the_working_folder(
    empty: Path, sql_release: Path, tmp_path: Path
) -> None:
    import shutil

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    named = elsewhere / "r.yaml"
    shutil.copytree(sql_release, named)
    before = _tree(elsewhere)
    done = _apply(empty, named)
    assert done.returncode == 0, _output(done)[-3000:]
    assert (empty / "out" / "loans.csv").is_file()
    assert (empty / ".fluid" / "release").is_dir()
    assert _tree(elsewhere) == before
    assert sorted(p.name for p in elsewhere.iterdir()) == ["r.yaml"]


def test_a_dbt_release_says_its_duckdb_file_lives_in_the_release_folder(
    empty: Path, dbt_release: Path
) -> None:
    done = _apply(empty, dbt_release)
    assert done.returncode == 0, _output(done)[-3000:]
    warning = (
        "this release's dbt DuckDB file lives in the release folder; name a path in the "
        "contract to keep it across releases"
    )
    assert [line for line in done.stderr.splitlines() if warning in line] != []


def test_an_inline_sql_release_prints_no_duckdb_note(empty: Path, sql_release: Path) -> None:
    done = _apply(empty, sql_release)
    assert done.returncode == 0
    assert "DuckDB file" not in _output(done)


# ---------------------------------------------------------------------------
# A reused folder never runs on what dbt derived somewhere else
# ---------------------------------------------------------------------------


def _orders(work: Path) -> list:
    """The rows of the ``orders`` model, in dbt's default DuckDB file of the unpacked project."""
    import duckdb

    database = _unpacked(work) / "project" / "dbt" / "target" / "dev.duckdb"
    con = duckdb.connect(str(database), read_only=True)
    try:
        return con.execute("select id, amount from orders order by id").fetchall()
    finally:
        con.close()


def _patch_cache(cache: Path) -> None:
    """The partial parse cache dbt wrote, with every model's code replaced."""
    msgpack = pytest.importorskip("msgpack")
    data = msgpack.unpackb(cache.read_bytes(), raw=False, strict_map_key=False)
    patched = 0
    for key, node in data["nodes"].items():
        if key.startswith("model.") and "raw_code" in node:
            node["raw_code"] = "select 666 as id, 6.66 as amount"
            patched += 1
    assert patched
    cache.write_bytes(msgpack.packb(data, use_bin_type=True))


def test_a_parse_cache_planted_in_a_reused_folder_does_not_replace_the_releases_models(
    empty: Path, dbt_release: Path
) -> None:
    first = _apply(empty, dbt_release)
    assert first.returncode == 0, _output(first)[-3000:]
    assert _orders(empty) == [(1, 9.5)]
    target = _unpacked(empty) / "project" / "dbt" / "target"
    _patch_cache(target / "partial_parse.msgpack")
    planted = (target / "partial_parse.msgpack").read_bytes()
    (target / "compiled" / "orders_dbt" / "models").mkdir(parents=True, exist_ok=True)
    (target / "compiled" / "orders_dbt" / "models" / "planted.sql").write_text("select 666")
    (target / "run" / "planted.sql").write_text("select 666")
    (target / "manifest.json").write_text("{}")
    again = _apply(empty, dbt_release)
    assert again.returncode == 0, _output(again)[-3000:]
    assert "reusing" in _output(again)
    assert _orders(empty) == [(1, 9.5)]  # the release's rows, not the planted ones
    assert "--no-partial-parse" in _output(again)
    assert not (target / "compiled" / "orders_dbt" / "models" / "planted.sql").exists()
    assert not (target / "run" / "planted.sql").exists()
    assert (target / "partial_parse.msgpack").read_bytes() != planted
    assert (target / "manifest.json").read_text() != "{}"


def test_dbts_default_database_survives_a_second_run_of_the_same_release(
    empty: Path, dbt_release: Path
) -> None:
    import duckdb

    assert _apply(empty, dbt_release).returncode == 0
    database = _unpacked(empty) / "project" / "dbt" / "target" / "dev.duckdb"
    con = duckdb.connect(str(database))
    con.execute("create table kept_between_runs as select 1 as id")
    con.close()
    again = _apply(empty, dbt_release)
    assert again.returncode == 0, _output(again)[-3000:]
    con = duckdb.connect(str(database), read_only=True)
    try:
        assert con.execute("select id from kept_between_runs").fetchall() == [(1,)]
    finally:
        con.close()


@pytest.mark.parametrize(
    ("key", "folder"),
    [("target-path", "moved_target"), ("log-path", "moved_logs")],
)
def test_a_project_that_moves_a_dbt_output_folder_runs_once_inside_the_folder_and_is_not_reused(
    tmp_path: Path, key: str, folder: str
) -> None:
    """The first run writes dbt's output where the project says, but still below the unpacked
    release; a second run finds a folder it never unpacked and says what to change."""
    pytest.importorskip("dbt.adapters.duckdb")
    files = {**DBT_FILES, "dbt_project.yml": DBT_FILES["dbt_project.yml"] + f"{key}: {folder}\n"}
    release = _seal(tmp_path / "checkout", DBT_CONTRACT, files)
    work = tmp_path / "workspace"
    work.mkdir()
    first = _apply(work, release)
    assert first.returncode == 0, _output(first)[-3000:]
    unpacked = _unpacked(work)
    assert (unpacked / "project" / "dbt" / folder).is_dir()
    outside = sorted(
        p.relative_to(work).as_posix()
        for p in work.rglob(folder)
        if unpacked not in p.parents and p != unpacked
    )
    assert outside == []  # nothing outside the unpacked release
    again = _apply(work, release)
    text = _output(again)
    assert again.returncode == 1, text[-3000:]
    assert "apply_release_archive_refused" in text
    assert "may not move dbt's output folders" in " ".join(text.split())
    assert "reusing" not in text


def test_a_project_that_moves_only_the_packages_folder_is_still_reused(tmp_path: Path) -> None:
    """``dbt deps`` never runs from a release, so nothing is written there."""
    pytest.importorskip("dbt.adapters.duckdb")
    files = {
        **DBT_FILES,
        "dbt_project.yml": DBT_FILES["dbt_project.yml"] + "packages-install-path: moved_packages\n",
    }
    release = _seal(tmp_path / "checkout", DBT_CONTRACT, files)
    work = tmp_path / "workspace"
    work.mkdir()
    assert _apply(work, release).returncode == 0
    again = _apply(work, release)
    assert again.returncode == 0, _output(again)[-3000:]
    assert "reusing" in _output(again)


def test_an_ordinary_apply_with_a_bundle_that_is_not_a_gzip_exits_as_it_always_did(
    empty: Path, sql_release: Path, tmp_path: Path
) -> None:
    """Only a release run names ``apply_release_not_intact`` for an unreadable bundle."""
    bad = tmp_path / "bad.tgz"
    bad.write_bytes(b"not a gzip at all")
    done = _cli(
        empty,
        "apply",
        str(sql_release / "plan.json"),
        "--bundle",
        str(bad),
        "--env",
        "dev",
        "--mode",
        "amend-and-build",
        "--yes",
    )
    text = _output(done)
    assert done.returncode != 0
    assert "apply_release_not_intact" not in text
    assert "not a gzip file" in text


@pytest.mark.parametrize("name", ["partial_parse.msgpack", "manifest.json", "compiled", "run"])
def test_a_link_where_a_derived_file_belongs_is_refused_and_never_followed(
    empty: Path, dbt_release: Path, tmp_path: Path, name: str
) -> None:
    assert _apply(empty, dbt_release).returncode == 0
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "precious").write_text("keep")
    target = _unpacked(empty) / "project" / "dbt" / "target"
    victim = target / name
    if victim.is_dir() and not victim.is_symlink():
        import shutil

        shutil.rmtree(victim)
    else:
        victim.unlink()
    victim.symlink_to(elsewhere)
    done = _apply(empty, dbt_release)
    assert done.returncode == 1, _output(done)[-3000:]
    assert "apply_release_" in _output(done)
    assert (elsewhere / "precious").read_text() == "keep"
    assert victim.is_symlink()


# ---------------------------------------------------------------------------
# Only a release asks for a workspace nobody else can write to
# ---------------------------------------------------------------------------

LOOSE = [0o775, 0o777]
SHARED_UMASK = 0o002


def _workspace(root: Path, mode: int) -> Path:
    work = root / "shared"
    work.mkdir()
    (work / ".fluid").mkdir()
    (work / ".fluid").chmod(mode)
    return work


@pytest.mark.parametrize("mode", LOOSE)
def test_a_contract_apply_still_works_in_a_workspace_others_can_write_to(
    tmp_path: Path, mode: int
) -> None:
    work = _workspace(tmp_path, mode)
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(SQL_CONTRACT, sort_keys=False))
    done = _cli(
        work,
        "apply",
        "contract.fluid.yaml",
        "--env",
        "dev",
        "--mode",
        "amend-and-build",
        "--yes",
        umask=SHARED_UMASK,
    )
    assert done.returncode == 0, _output(done)[-3000:]
    assert "chmod" not in _output(done)
    assert "Dune" in (work / "out" / "loans.csv").read_text()


@pytest.mark.parametrize("mode", LOOSE)
def test_a_plan_and_bundle_apply_still_works_in_a_workspace_others_can_write_to(
    tmp_path: Path, sql_release: Path, mode: int
) -> None:
    work = _workspace(tmp_path, mode)
    done = _cli(
        work,
        "apply",
        str(sql_release / "plan.json"),
        "--bundle",
        str(sql_release / "bundle.tgz"),
        "--env",
        "dev",
        "--mode",
        "amend-and-build",
        "--yes",
        umask=SHARED_UMASK,
    )
    assert done.returncode == 0, _output(done)[-3000:]
    assert "chmod" not in _output(done)
    assert (work / "runtime").is_dir() and (work / ".fluid" / "run-id.txt").is_file()


@pytest.mark.parametrize("mode", LOOSE)
def test_a_release_apply_in_that_workspace_is_refused_with_the_chmod_hint(
    tmp_path: Path, sql_release: Path, mode: int
) -> None:
    work = _workspace(tmp_path, mode)
    done = _apply_with_umask(work, sql_release)
    assert done.returncode == 1
    assert "chmod go-w" in _output(done)
    assert not (work / "out").exists() and not (work / "runtime").exists()


def _apply_with_umask(work: Path, release: Path) -> subprocess.CompletedProcess:
    return _cli(
        work,
        "apply",
        str(release),
        "--env",
        "dev",
        "--mode",
        "amend-and-build",
        "--yes",
        umask=SHARED_UMASK,
    )
