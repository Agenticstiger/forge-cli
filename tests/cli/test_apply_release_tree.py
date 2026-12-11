# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a release's bundle is unpacked, and what a second run finds there.

``place`` writes only below ``<workspace>/.fluid/release/``: a partial folder first (owner-only,
named for the digest and the process), then one rename to ``<manifest digest>``. A folder that
is already there is reused only when it is exactly the same files; a run that fails leaves no
partial folder behind.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.cli import _apply_release_archive as arc
from fluid_build.cli import _apply_release_tree as tree
from tests.cli._release_tars import real_bundle, sha

pytestmark = pytest.mark.unit

DBT = {
    "dbt_project.yml": b"name: loans\nversion: '1.0.0'\nprofile: loans\n",
    "models/orders.sql": b"select 1 as id\n",
}


def _contract(*builds: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "example.library_loans",
        "name": "Loans",
        "builds": list(builds) or [{"id": "orders", "engine": "dbt-duckdb", "repository": "./dbt"}],
    }


def _dbt(build_id: str = "orders", repository: str = "./dbt") -> Dict[str, Any]:
    return {"id": build_id, "engine": "dbt-duckdb", "repository": repository}


class Setup:
    def __init__(self, tmp_path: Path, contract: Dict[str, Any], projects: Dict[str, Any]) -> None:
        self.work = tmp_path / "work"
        self.work.mkdir()
        self.contract = contract
        out = tmp_path / "bundle.tgz"
        self.digest = real_bundle(out, contract, projects)
        self.bundle = out.read_bytes()
        self.plan = b'{"plan": true}'

    def place(self, **extra: Any) -> tree.Placed:
        return tree.place(
            self.work,
            manifest_digest=self.digest,
            bundle=self.bundle,
            plan=self.plan,
            contract=self.contract,
            scanned=arc.scan(self.bundle),
            **extra,
        )

    @property
    def release(self) -> Path:
        return self.work / ".fluid" / "release"


@pytest.fixture
def one(tmp_path: Path) -> Setup:
    return Setup(tmp_path, _contract(), {"orders": dict(DBT)})


def _left_behind(release: Path) -> List[str]:
    return sorted(p.name for p in release.iterdir()) if release.is_dir() else []


# ---------------------------------------------------------------------------
# A fresh place
# ---------------------------------------------------------------------------


def test_a_release_is_unpacked_below_the_workspaces_release_folder(one: Setup) -> None:
    placed = one.place()
    digest_hex = one.digest.split(":")[1]
    assert placed.folder == one.release / digest_hex
    assert _left_behind(one.release) == [digest_hex]
    assert placed.reused is False
    assert (placed.folder / "bundle" / "MANIFEST.json").is_file()
    assert (placed.folder / "project" / "contract.fluid.yaml").is_file()
    assert placed.plan.read_bytes() == one.plan
    assert placed.bundle.read_bytes() == one.bundle


def test_each_dbt_project_is_laid_at_its_builds_repository(one: Setup) -> None:
    placed = one.place()
    project = placed.projects["orders"]
    assert project == placed.folder / "project" / "dbt"
    assert (project / "dbt_project.yml").read_bytes() == DBT["dbt_project.yml"]
    assert (project / "models" / "orders.sql").read_bytes() == DBT["models/orders.sql"]


def test_the_contract_is_the_bundles_resolved_contract(one: Setup) -> None:
    placed = one.place()
    assert (placed.folder / "project" / "contract.fluid.yaml").read_bytes() == (
        placed.folder / "bundle" / "contract.resolved.yaml"
    ).read_bytes()


def test_everything_unpacked_is_owner_only(one: Setup) -> None:
    placed = one.place()
    for path in [placed.folder, *placed.folder.rglob("*")]:
        assert stat.S_IMODE(path.lstat().st_mode) & 0o077 == 0, path
    assert stat.S_IMODE(one.release.lstat().st_mode) == 0o700


def test_a_repository_of_the_contracts_own_folder_is_the_project_folder(tmp_path: Path) -> None:
    setup = Setup(tmp_path, _contract(_dbt(repository="./")), {"orders": dict(DBT)})
    placed = setup.place()
    assert placed.projects["orders"] == placed.folder / "project"
    assert (placed.folder / "project" / "dbt_project.yml").is_file()


def test_a_contract_with_no_dbt_project_gets_a_contract_and_no_project(tmp_path: Path) -> None:
    contract = _contract({"id": "q", "engine": "sql", "properties": {"sql": "select 1"}})
    placed = Setup(tmp_path, contract, {}).place()
    assert placed.projects == {}
    assert sorted(p.name for p in (placed.folder / "project").iterdir()) == ["contract.fluid.yaml"]


def test_two_builds_that_share_a_repository_share_one_identical_project(tmp_path: Path) -> None:
    contract = _contract(_dbt("a"), _dbt("b"))
    placed = Setup(tmp_path, contract, {"a": dict(DBT), "b": dict(DBT)}).place()
    assert placed.projects["a"] == placed.projects["b"]
    assert (placed.projects["a"] / "models" / "orders.sql").is_file()


def test_two_builds_that_share_a_repository_with_different_projects_are_refused(
    tmp_path: Path,
) -> None:
    other = {**DBT, "models/orders.sql": b"select 2 as id\n"}
    setup = Setup(tmp_path, _contract(_dbt("a"), _dbt("b")), {"a": dict(DBT), "b": other})
    with pytest.raises(arc.ArchiveRefused, match="share the dbt folder"):
        setup.place()
    assert _left_behind(setup.release) == []


def test_builds_in_different_repositories_each_get_their_own(tmp_path: Path) -> None:
    contract = _contract(_dbt("a", "./one"), _dbt("b", "two/inner"))
    other = {**DBT, "models/orders.sql": b"select 2 as id\n"}
    placed = Setup(tmp_path, contract, {"a": dict(DBT), "b": other}).place()
    assert (placed.projects["a"] / "models/orders.sql").read_bytes() == DBT["models/orders.sql"]
    assert placed.projects["b"] == placed.folder / "project" / "two" / "inner"
    assert (placed.projects["b"] / "models/orders.sql").read_bytes() == b"select 2 as id\n"


@pytest.mark.parametrize(
    "repository",
    ["../outside", "a/../../outside", "/abs/dbt", "~/dbt", "{{ env.REPO }}/dbt", "", "a\\b"],
)
def test_a_repository_that_leaves_the_contracts_folder_is_refused(
    tmp_path: Path, repository: str
) -> None:
    setup = Setup(tmp_path, _contract(_dbt(repository="./dbt")), {"orders": dict(DBT)})
    setup.contract = _contract(_dbt(repository=repository))
    with pytest.raises(arc.ArchiveRefused, match="repository"):
        setup.place()
    assert _left_behind(setup.release) == []
    assert not (tmp_path / "outside").exists()


def test_a_project_for_a_build_that_is_no_dbt_build_is_refused(tmp_path: Path) -> None:
    setup = Setup(tmp_path, _contract(), {"orders": dict(DBT)})
    setup.contract = _contract({"id": "orders", "engine": "python"})
    with pytest.raises(arc.ArchiveRefused, match="not a dbt build"):
        setup.place()
    assert _left_behind(setup.release) == []


def test_one_projects_file_below_anothers_file_is_refused(tmp_path: Path) -> None:
    contract = _contract(_dbt("a", "./dbt"), _dbt("b", "./dbt/models/orders.sql"))
    setup = Setup(tmp_path, contract, {"a": dict(DBT), "b": {"dbt_project.yml": b"x"}})
    with pytest.raises(arc.ArchiveRefused):
        setup.place()
    assert _left_behind(setup.release) == []


# ---------------------------------------------------------------------------
# A folder that is already there
# ---------------------------------------------------------------------------


def test_the_same_release_unpacked_twice_is_reused(one: Setup) -> None:
    first = one.place()
    marker = first.folder / "bundle" / "MANIFEST.json"
    before = marker.stat().st_mtime_ns
    second = one.place()
    assert second.reused is True
    assert second.folder == first.folder
    assert marker.stat().st_mtime_ns == before
    assert _left_behind(one.release) == [first.folder.name]


def test_what_dbt_writes_into_its_own_project_does_not_stop_a_reuse(one: Setup) -> None:
    first = one.place()
    for name in ("target", "logs"):
        out = first.projects["orders"] / name / "deep"
        out.mkdir(parents=True)
        (out / "run.json").write_text("{}")
    assert one.place().reused is True


def _break(path: Path, how: str) -> None:
    if how == "change":
        path.write_bytes(b"tampered")
    elif how == "delete":
        path.unlink()
    elif how == "extra file":
        (path.parent / "extra.sql").write_text("select 2")
    elif how == "extra folder":
        (path.parent / "extra").mkdir()
    elif how == "link":
        path.unlink()
        path.symlink_to("/etc/hostname")
    elif how == "pipe":
        (path.parent / "pipe").parent.mkdir(exist_ok=True)
        os.mkfifo(path.parent / "pipe")


@pytest.mark.parametrize("how", ["change", "delete", "extra file", "extra folder", "link", "pipe"])
@pytest.mark.parametrize(
    "where", ["project/dbt/models/orders.sql", "bundle/MANIFEST.json", "plan.json"]
)
def test_a_folder_that_differs_is_refused_and_left_as_it_is(
    one: Setup, how: str, where: str
) -> None:
    first = one.place()
    _break(first.folder / where, how)
    snapshot = sorted(str(p.relative_to(first.folder)) for p in first.folder.rglob("*"))
    with pytest.raises(arc.ArchiveRefused, match="never overwritten"):
        one.place()
    assert sorted(str(p.relative_to(first.folder)) for p in first.folder.rglob("*")) == snapshot
    assert _left_behind(one.release) == [first.folder.name]


def test_a_folder_that_is_a_file_or_a_link_is_refused(one: Setup, tmp_path: Path) -> None:
    one.release.mkdir(parents=True)
    final = one.release / one.digest.split(":")[1]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    final.symlink_to(elsewhere)
    with pytest.raises(arc.ArchiveRefused):
        one.place()
    assert list(elsewhere.iterdir()) == []
    assert _left_behind(one.release) == [final.name]


# ---------------------------------------------------------------------------
# The folders it writes in
# ---------------------------------------------------------------------------


def test_a_release_folder_that_is_a_link_is_never_written_through(
    one: Setup, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (one.work / ".fluid").mkdir()
    (one.work / ".fluid" / "release").symlink_to(elsewhere)
    with pytest.raises(arc.ArchiveRefused, match="link"):
        one.place()
    assert list(elsewhere.iterdir()) == []


def test_nothing_is_written_outside_the_release_folder(one: Setup, tmp_path: Path) -> None:
    before = {p for p in tmp_path.rglob("*") if one.work not in p.parents and p != one.work}
    one.place()
    after = {p for p in tmp_path.rglob("*") if one.work not in p.parents and p != one.work}
    assert after == before
    written = sorted(p.relative_to(one.work).parts[:2] for p in one.work.rglob("*"))
    assert all(parts[:2] == (".fluid", "release") or parts == (".fluid",) for parts in written)


# ---------------------------------------------------------------------------
# A failure leaves nothing
# ---------------------------------------------------------------------------


def _fail_extract(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise arc.ArchiveRefused("disk full")

    monkeypatch.setattr(arc, "extract", boom)


def _fail_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise arc.ArchiveRefused("not the manifest")

    monkeypatch.setattr(arc, "check_manifest", boom)


def _fail_write(monkeypatch: pytest.MonkeyPatch) -> None:
    real = tree._write

    def boom(path: Path, data: bytes) -> None:
        if path.name == "plan.json":
            raise OSError("no space left")
        real(path, data)

    monkeypatch.setattr(tree, "_write", boom)


def _fail_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(src: Any, dst: Any) -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(os, "rename", boom)


def _interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(tree, "_lay_out_project", boom)


@pytest.mark.parametrize(
    "fail,error",
    [
        (_fail_extract, arc.ArchiveRefused),
        (_fail_manifest, arc.ArchiveRefused),
        (_fail_write, OSError),
        (_fail_rename, OSError),
        (_interrupt, KeyboardInterrupt),
    ],
    ids=["extract", "manifest", "write", "rename", "interrupt"],
)
def test_a_failure_at_any_step_leaves_no_partial_folder(
    one: Setup, monkeypatch: pytest.MonkeyPatch, fail: Callable[[Any], None], error: type
) -> None:
    fail(monkeypatch)
    with pytest.raises(error):
        one.place()
    assert _left_behind(one.release) == []


def test_a_bundle_that_does_not_match_the_sealed_digest_leaves_nothing(one: Setup) -> None:
    one.digest = "sha256:" + "1" * 64
    with pytest.raises(arc.ArchiveRefused, match="sealed"):
        one.place()
    assert _left_behind(one.release) == []


def test_a_digest_that_is_not_a_sha256_is_refused_before_anything_is_written(one: Setup) -> None:
    one.digest = "sha256:../../x"
    with pytest.raises(arc.ArchiveRefused, match="digest"):
        one.place()
    assert not (one.work / ".fluid").exists()


def test_a_python_without_the_filter_writes_nothing(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    monkeypatch.delattr(tarfile, "data_filter")
    with pytest.raises(arc.PythonTooOld):
        one.place()
    assert not (one.work / ".fluid").exists()


def test_the_digest_of_a_placed_projects_files_is_the_bundles(one: Setup) -> None:
    placed = one.place()
    manifest_files = arc.check_manifest(placed.folder / "bundle", one.digest)
    assert manifest_files["sources/dbt/orders/models/orders.sql"] == sha(DBT["models/orders.sql"])
