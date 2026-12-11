# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply RELEASE_DIR``: the order in which a release is accepted.

A directory that holds ``release.json`` is a fourth kind of input beside a contract, a plan and
a bundle. Before anything is applied the run goes through these stages, each of which can
refuse, and none of which writes ``runtime/``, a state file or a partial folder when it does:

1. the release verifies as intact (the check ``fluid runs verify-release`` makes);
2. its environment is the ``--env`` given (a different Forge version is a warning);
3. each build is of a kind that may run from a release;
4. every member of the bundle passes the member check;
5. the plan binding (the plan's digests against the bundle) and the environment the bundle was
   built for are checked on the bytes, before anything is unpacked;
6. the bundle is unpacked below ``.fluid/release/<manifest digest>/``, matches its MANIFEST, and
   each dbt project is checked against the packed files before the folder is settled.
"""

from __future__ import annotations

import json
import logging
import os
import tarfile
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build import _contract_loader as loader
from fluid_build.cli import _apply_release as release_input
from fluid_build.cli import _apply_release_archive as arc
from fluid_build.cli import build_parser
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import run as apply_run
from fluid_build.forge.core.plan_digest import is_release_dir
from tests.cli._release_tars import crafted, seal, with_manifest

LOG = logging.getLogger("test_apply_release_input")
pytestmark = pytest.mark.unit

SQL_BUILD = {
    "id": "loans",
    "pattern": "embedded-logic",
    "engine": "sql",
    "properties": {"sql": "SELECT 1 AS id, 'a' AS title"},
    "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
    "outputs": ["loans"],
}
DBT_BUILD = {
    "id": "orders",
    "pattern": "hybrid-reference",
    "engine": "dbt-duckdb",
    "repository": "./dbt",
    "properties": {"model": "orders"},
    "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
    "outputs": ["orders"],
}
DBT_FILES = {
    "dbt_project.yml": b"name: loans\nversion: '1.0.0'\nprofile: loans\n",
    "models/orders.sql": b"select 1 as id\n",
}


def _contract(*builds: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "example.library_loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "data-platform"}},
        "builds": list(builds),
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/loans.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FLUID_ENV", "FLUID_PROVIDER", "FLUID_RUN_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def rel(tmp_path: Path) -> Path:
    path = tmp_path / "rel"
    seal(path, _contract(SQL_BUILD))
    return path


def _args(release: Path, *extra: str, env: str = "dev") -> Any:
    argv = ["apply", str(release), *(["--env", env] if env else []), "--yes", *extra]
    return build_parser().parse_args(argv)


def _refused(release: Path, *extra: str, env: str = "dev") -> CLIError:
    with pytest.raises(CLIError) as err:
        apply_run(_args(release, *extra, env=env), LOG)
    return err.value


def _nothing_applied(work: Path, *, unpacked: bool = False) -> None:
    """No ``runtime/``, no state, no partial folder; the folder it unpacked, if it got so far."""
    assert not (work / "runtime").exists()
    fluid = work / ".fluid"
    if not unpacked:
        assert not fluid.exists()
        return
    assert sorted(p.name for p in fluid.iterdir()) == ["release"]
    assert not [p for p in (fluid / "release").iterdir() if ".partial-" in p.name]


def rel_digest(release: Path) -> str:
    """The hex of the manifest digest a release pins for its bundle."""
    index = json.loads((release / "release.json").read_text())
    return str(index["identity"]["bundle"]["manifest_digest"]).split(":")[1]


def _flip(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0x01
    path.write_bytes(bytes(data))


# ---------------------------------------------------------------------------
# The input
# ---------------------------------------------------------------------------


def test_a_directory_with_a_release_index_is_a_release_dir(rel: Path, tmp_path: Path) -> None:
    assert is_release_dir(str(rel)) is True
    assert is_release_dir(str(tmp_path)) is False
    assert is_release_dir(str(rel / "plan.json")) is False
    assert is_release_dir(str(tmp_path / "missing")) is False
    assert is_release_dir("contract.fluid.yaml") is False


def test_a_release_cannot_be_combined_with_a_bundle(work: Path, rel: Path) -> None:
    refused = _refused(rel, "--bundle", str(rel / "bundle.tgz"))
    assert refused.event == "apply_release_input_conflict"
    assert refused.exit_code == 2
    assert "--bundle" in str(refused.context)
    _nothing_applied(work)


def test_a_release_cannot_waive_the_plan_binding(work: Path, rel: Path) -> None:
    refused = _refused(rel, "--no-verify-plan-binding")
    assert refused.event == "apply_release_input_conflict"
    _nothing_applied(work)


# ---------------------------------------------------------------------------
# 1. Verify
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "victim", ["plan.json", "bundle.tgz", "artifacts/MANIFEST.json", "release.json"]
)
def test_a_release_that_is_not_intact_stops_before_anything_is_written(
    work: Path, rel: Path, victim: str
) -> None:
    _flip(rel / victim)
    refused = _refused(rel)
    assert refused.event == "apply_release_not_intact"
    assert refused.exit_code == 1
    assert refused.context["problems"]
    assert len(refused.context["problems"]) <= 5
    _nothing_applied(work)


def test_a_release_that_cannot_be_read_is_undecided(work: Path, rel: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can read any file")
    (rel / "plan.json").chmod(0)
    try:
        refused = _refused(rel)
    finally:
        (rel / "plan.json").chmod(0o644)
    assert refused.event == "apply_release_not_intact"
    assert refused.exit_code == 2
    assert refused.context["status"] == "undecided"
    _nothing_applied(work)


def test_a_release_with_a_file_added_to_it_is_still_the_release_it_names(
    work: Path, rel: Path
) -> None:
    """A file the index does not list is not part of the release and is not read."""
    (rel / "notes.txt").write_text("not listed")
    placed = release_input.prepare(_args(rel), LOG)
    assert placed.plan.is_file()


# ---------------------------------------------------------------------------
# 2. Environment and version
# ---------------------------------------------------------------------------


def test_a_release_sealed_for_another_environment_is_refused(work: Path, rel: Path) -> None:
    refused = _refused(rel, env="prod")
    assert refused.event == "apply_release_env_mismatch"
    assert "dev" in str(refused.context) and "prod" in str(refused.context)
    _nothing_applied(work)


def test_a_release_applied_without_an_environment_is_refused(work: Path, rel: Path) -> None:
    refused = _refused(rel, env="")
    assert refused.event == "apply_release_env_mismatch"
    assert "--env dev" in str(refused.context)
    _nothing_applied(work)


def test_a_release_sealed_by_another_forge_version_is_a_warning_naming_both(
    work: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from fluid_build import __version__ as running_version

    path = tmp_path / "old"
    seal(path, _contract(SQL_BUILD), forge_version="0.1.0")
    with caplog.at_level(logging.WARNING):
        release_input.prepare(_args(path), LOG)
    warned = [r.getMessage() for r in caplog.records if "0.1.0" in r.getMessage()]
    assert warned and running_version in warned[0]


def test_a_bundle_built_for_another_environment_than_the_release_is_refused(
    work: Path, tmp_path: Path
) -> None:
    """The check every bundle gets (``bundle_env_mismatch``) still applies to the unpacked one."""
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD), bundle_source={"env": "prod"})
    refused = _refused(path)
    assert refused.event == "bundle_env_mismatch"
    _nothing_applied(work)


# ---------------------------------------------------------------------------
# 3. Build kinds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "build,kind",
    [
        ({"id": "script", "pattern": "hybrid-reference", "properties": {"model": "x"}}, "python"),
        ({"id": "ingest", "pattern": "acquisition", "engine": "meltano"}, "acquisition"),
        ({"id": "cdc", "pattern": "acquisition", "engine": "debezium"}, "acquisition"),
        ({"id": "quantum", "engine": "quantum-etl"}, "python (engine 'quantum-etl')"),
    ],
    ids=["python", "meltano", "debezium", "unknown engine"],
)
def test_a_build_that_reads_files_the_release_lacks_is_refused_by_id_and_kind(
    work: Path, tmp_path: Path, build: Dict[str, Any], kind: str
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD, build))
    refused = _refused(path)
    assert refused.event == "apply_release_build_kind_not_supported"
    assert refused.exit_code == 1
    assert refused.context["builds"] == [{"build": build["id"], "kind": kind}]
    assert build["id"] in str(refused.context["hint"]) and kind in str(refused.context["hint"])
    _nothing_applied(work)


def test_a_dbt_build_whose_project_the_bundle_does_not_pack_is_refused(
    work: Path, tmp_path: Path
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(DBT_BUILD))  # bundled with no dbt project
    refused = _refused(path)
    assert refused.event == "apply_release_build_kind_not_supported"
    assert refused.context["builds"][0]["build"] == "orders"
    assert "packs no project" in refused.context["builds"][0]["kind"]
    _nothing_applied(work)


def test_the_kind_check_comes_before_the_archive_is_opened(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract({"id": "script", "engine": "python"}))

    def never(*a: Any, **k: Any) -> None:
        raise AssertionError("the archive was opened")

    monkeypatch.setattr(arc, "scan", never)
    assert _refused(path).event == "apply_release_build_kind_not_supported"


def test_every_build_is_checked_whatever_the_mode_and_build_id(work: Path, tmp_path: Path) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD, {"id": "script", "engine": "python"}))
    for extra in (["--mode", "amend"], ["--build-id", "loans", "--mode", "amend-and-build"]):
        assert _refused(path, *extra).event == "apply_release_build_kind_not_supported"
    _nothing_applied(work)


def test_a_contract_with_no_builds_is_not_refused_for_its_builds(
    work: Path, tmp_path: Path
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract())
    placed = release_input.prepare(_args(path), LOG)
    assert placed.projects == {}


# ---------------------------------------------------------------------------
# 4. Members of the bundle
# ---------------------------------------------------------------------------

GOOD = {
    "contract.resolved.yaml": b"id: example.library_loans\n",
    "contract.resolved.json": b'{"id": "example.library_loans"}\n',
}
_F = b"x"

CRAFTED = {
    "traversal": [("sources/dbt/../../evil.txt", "file", _F)],
    "absolute name": [("/tmp/evil.txt", "file", _F)],
    "symlink": [("sources/dbt/a/link", "symlink", b"/etc/passwd")],
    "hardlink": [("sources/dbt/a/hard", "hardlink", b"MANIFEST.json")],
    "device": [("sources/dbt/a/dev", "chr", None)],
    "duplicate": [("sources/dbt/a/x.sql", "file", _F), ("sources/dbt/a/x.sql", "file", _F)],
    "case-fold duplicate": [
        ("sources/dbt/a/X.sql", "file", _F),
        ("sources/dbt/a/x.sql", "file", _F),
    ],
    "over-long name": [("sources/dbt/a/" + "n" * 250 + ".sql", "file", _F)],
    "outside the prefixes": [("evil.txt", "file", _F)],
}


@pytest.mark.parametrize("name", sorted(CRAFTED))
def test_a_crafted_bundle_is_refused_before_anything_is_unpacked(
    work: Path, tmp_path: Path, name: str
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD), bundle_bytes=with_manifest(GOOD, extra=CRAFTED[name]))
    refused = _refused(path)
    assert refused.event == "apply_release_archive_refused"
    assert refused.exit_code == 1
    _nothing_applied(work)
    assert not (tmp_path / "evil.txt").exists() and not Path("/tmp/evil.txt").exists()


def test_too_many_members_are_refused(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rel2"
    extra = [(f"sources/dbt/a/m{i}.sql", "file", _F) for i in range(6)]
    seal(path, _contract(SQL_BUILD), bundle_bytes=with_manifest(GOOD, extra=extra))
    monkeypatch.setattr(arc, "MAX_MEMBERS", 5)
    assert _refused(path).event == "apply_release_archive_refused"
    _nothing_applied(work)


def test_a_member_over_the_file_limit_is_refused(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD), bundle_bytes=with_manifest(GOOD))
    monkeypatch.setattr(arc, "MAX_FILE_BYTES", 8)
    assert _refused(path).event == "apply_release_archive_refused"
    _nothing_applied(work)


def _bundle_whose_files_are_not_the_manifests(tmp_path: Path) -> Path:
    manifest = json.loads(arc.scan(with_manifest(GOOD)).manifest_bytes)
    bad = crafted(
        [(n, "file", b"changed") for n in sorted(GOOD)]
        + [("MANIFEST.json", "file", json.dumps(manifest).encode())]
    )
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD), bundle_bytes=bad)
    return path


def test_a_bundle_whose_files_are_not_the_manifests_is_refused_by_the_plan_binding_first(
    work: Path, tmp_path: Path
) -> None:
    """The bundle's sha256 is the one the identity pins, so this release verifies; the plan
    binding reads the bundle's own MANIFEST on the bytes and refuses before anything is unpacked."""
    refused = _refused(_bundle_whose_files_are_not_the_manifests(tmp_path))
    assert refused.event == "apply_plan_digest_bundle_manifest_invalid"
    _nothing_applied(work)


def test_unpacking_holds_the_files_to_the_manifest_too(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check of the unpacked files does not rest on the plan binding having run."""
    monkeypatch.setattr(release_input, "_check_bundle_bytes", lambda *a, **k: None)
    refused = _refused(_bundle_whose_files_are_not_the_manifests(tmp_path))
    assert refused.event == "apply_release_archive_refused"
    _nothing_applied(work, unpacked=True)
    assert list((work / ".fluid" / "release").iterdir()) == []


def test_a_python_without_the_tar_filter_is_refused_and_nothing_is_written(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(tarfile, "data_filter")
    refused = _refused(rel)
    assert refused.event == "apply_release_python_too_old"
    for version in ("3.10.12", "3.11.4", "3.12"):
        assert version in str(refused.context)
    _nothing_applied(work)


# ---------------------------------------------------------------------------
# 5. Unpacking
# ---------------------------------------------------------------------------


def test_the_release_is_unpacked_below_the_workspace_and_the_run_reads_those_copies(
    work: Path, rel: Path
) -> None:
    args = _args(rel)
    placed = release_input.prepare(args, LOG)
    assert placed.folder.parent.resolve() == (work / ".fluid" / "release").resolve()
    assert placed.folder.name == rel_digest(rel)
    assert Path(args.contract) == placed.plan and Path(args.bundle) == placed.bundle
    assert placed.plan.read_bytes() == (rel / "plan.json").read_bytes()
    assert placed.bundle.read_bytes() == (rel / "bundle.tgz").read_bytes()


def test_a_folder_already_there_that_is_not_this_bundle_is_refused(work: Path, rel: Path) -> None:
    placed = release_input.prepare(_args(rel), LOG)
    (placed.folder / "bundle" / "contract.resolved.yaml").write_text("tampered")
    refused = _refused(rel)
    assert refused.event == "apply_release_archive_refused"
    assert "never overwritten" in str(refused.context)
    assert (placed.folder / "bundle" / "contract.resolved.yaml").read_text() == "tampered"
    _nothing_applied(work, unpacked=True)


def test_a_folder_already_there_that_is_this_bundle_is_reused(work: Path, rel: Path) -> None:
    first = release_input.prepare(_args(rel), LOG)
    second = release_input.prepare(_args(rel), LOG)
    assert second.reused is True and second.folder == first.folder


def test_a_failure_while_unpacking_leaves_no_partial_folder(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tarfile.TarFile, "extractall", boom)
    refused = _refused(rel)
    assert refused.event == "apply_release_archive_refused"
    _nothing_applied(work, unpacked=True)
    assert list((work / ".fluid" / "release").iterdir()) == []


# ---------------------------------------------------------------------------
# 6. Plan binding
# ---------------------------------------------------------------------------


def test_a_plan_bound_to_other_bundle_bytes_is_refused_by_the_plan_binding(
    work: Path, tmp_path: Path
) -> None:
    """The release is intact (it pins this plan), the bundle unpacks, and the plan binding,
    which is the one every plan gets, refuses before anything is applied."""
    path = tmp_path / "rel2"
    seal(
        path,
        _contract(SQL_BUILD),
        plan_fields={"packetDigest": "sha256:" + "0" * 64, "mode": "amend-and-build"},
    )
    refused = _refused(path, "--mode", "amend-and-build")
    assert refused.event == "apply_plan_digest_packet_mismatch"
    _nothing_applied(work)


def test_a_plan_that_binds_a_saved_opentofu_plan_is_refused(work: Path, tmp_path: Path) -> None:
    path = tmp_path / "rel2"
    record = {"planFile": "plan.tfplan", "sha256": "sha256:" + "1" * 64}
    seal(path, _contract(SQL_BUILD), plan_fields={"opentofuPlan": record})
    refused = _refused(path)
    assert refused.event == "apply_release_plan_unsupported"
    _nothing_applied(work)


# ---------------------------------------------------------------------------
# The seam
# ---------------------------------------------------------------------------


def test_a_release_run_anchors_at_the_workspace_and_never_at_a_recorded_path(
    work: Path, tmp_path: Path
) -> None:
    recorded = tmp_path / "ci-checkout" / "contract.fluid.yaml"
    recorded.parent.mkdir()
    recorded.write_text("id: elsewhere\n")
    plan_data = {"contract_metadata": {"source_contract": str(recorded)}}
    with loader.applied_bundle_scope():
        assert loader.resolve_source_contract("plan.json", plan_data=plan_data)[0] == recorded
        loader.note_applied_release(work / "contract.fluid.yaml", {})
        found, why = loader.resolve_source_contract("plan.json", plan_data=plan_data)
        assert (found, why) == (work / "contract.fluid.yaml", "")
        assert loader.resolve_source_contract("bundle.tgz")[0] == work / "contract.fluid.yaml"
    assert loader.resolve_source_contract("plan.json", plan_data=plan_data)[0] == recorded


def test_a_release_runs_the_dbt_project_it_unpacked_not_one_in_the_checkout(
    work: Path, tmp_path: Path
) -> None:
    from fluid_build.build_runners.dbt.runner import resolve_dbt_project_path

    project = work / "elsewhere" / "dbt"
    project.mkdir(parents=True)
    (project / "dbt_project.yml").write_text("name: x\n")
    build = {"id": "orders", "repository": "./dbt"}
    anchor = work / "contract.fluid.yaml"
    assert resolve_dbt_project_path(anchor, build) is None
    with loader.applied_bundle_scope():
        loader.note_applied_release(anchor, {"orders": project})
        assert resolve_dbt_project_path(anchor, build) == project
        assert resolve_dbt_project_path(anchor, {"id": "another"}) is None
    assert resolve_dbt_project_path(anchor, build) is None


def test_the_scope_of_a_run_ends_with_it(work: Path, rel: Path) -> None:
    with loader.applied_bundle_scope():
        loader.note_applied_release(work / "contract.fluid.yaml", {})
        assert loader.applied_release() is not None
    assert loader.applied_release() is None


def test_the_one_dbt_project_per_build_is_the_one_in_the_unpacked_release(
    work: Path, tmp_path: Path
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(DBT_BUILD), projects={"orders": dict(DBT_FILES)})
    args = _args(path)
    placed = release_input.prepare(args, LOG)
    assert placed.projects["orders"] == placed.folder / "project" / "dbt"
    assert (placed.projects["orders"] / "dbt_project.yml").is_file()
    with loader.applied_bundle_scope():
        release_input.note(placed, work)
        found = loader.applied_release()
        assert found is not None and found.projects["orders"] == placed.projects["orders"]
        assert found.anchor == work.resolve() / "contract.fluid.yaml"


def test_the_apply_gate_for_a_released_dbt_project_checks_the_unpacked_bytes(
    work: Path, tmp_path: Path
) -> None:
    """The dbt project check every bundle gets runs against the unpacked tree, in a working
    folder with no checkout; an edit to the unpacked tree is refused by name."""
    from fluid_build.build_runners.dbt.project_files import (
        reset_bound_projects,
        set_bound_projects,
    )
    from fluid_build.cli import apply as apply_mod

    path = tmp_path / "rel2"
    seal(
        path,
        _contract(DBT_BUILD),
        projects={"orders": dict(DBT_FILES)},
        plan_fields={"mode": "amend-and-build"},
    )
    args = _args(path, "--mode", "amend-and-build")
    placed = release_input.prepare(args, LOG)
    plan = json.loads(placed.plan.read_text())
    token = set_bound_projects(None)
    try:
        with loader.applied_bundle_scope():
            release_input.note(placed, work)
            apply_mod._verify_plan_digests(plan, args, LOG, bundle_path=placed.bundle)
            (placed.projects["orders"] / "models" / "orders.sql").write_text("select 2 as id\n")
            with pytest.raises(CLIError) as err:
                apply_mod._verify_plan_digests(plan, args, LOG, bundle_path=placed.bundle)
    finally:
        reset_bound_projects(token)
    assert err.value.event == "apply_plan_digest_bundle_mismatch"
    assert "models/orders.sql" in str(err.value.context)


def test_a_packed_file_dbt_never_reads_fails_the_dbt_project_check(
    work: Path, tmp_path: Path
) -> None:
    """A bundle can list a ``profiles.yml`` in a dbt tree (the member check allows plain names
    there). The project check reads a tree as dbt does, which never takes that file, so the
    tree it finds is not the packed one: the release step refuses it, before the run writes
    ``runtime/`` or its run id."""
    path = tmp_path / "rel2"
    packed = {**DBT_FILES, "profiles.yml": b"orders_dbt: {}\n"}
    seal(
        path,
        _contract(DBT_BUILD),
        projects={"orders": packed},
        plan_fields={"mode": "amend-and-build"},
    )
    refused = _refused(path, "--mode", "amend-and-build")
    assert refused.event == "apply_plan_digest_bundle_mismatch"
    assert "profiles.yml" in str(refused.context)
    _nothing_applied(work, unpacked=True)


def test_two_builds_that_share_a_repository_with_different_projects_are_refused(
    work: Path, tmp_path: Path
) -> None:
    other = {**DBT_FILES, "models/orders.sql": b"select 2 as id\n"}
    second = {**DBT_BUILD, "id": "orders_again"}
    path = tmp_path / "rel2"
    seal(
        path,
        _contract(DBT_BUILD, second),
        projects={"orders": dict(DBT_FILES), "orders_again": other},
    )
    refused = _refused(path)
    assert refused.event == "apply_release_archive_refused"
    assert "share the dbt folder" in str(refused.context)
    _nothing_applied(work, unpacked=True)
    assert list((work / ".fluid" / "release").iterdir()) == []
