# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply RELEASE_DIR``: what a release that changes under the run, a dry run and a
release folder named like a contract do.

* The release is read once (``release.json``, ``plan.json``, ``bundle.tgz``), each against what
  the verification hashed and against the identity it recomputes; the run then uses those bytes
  and never opens the release folder again. The copies in the unpacked folder are read again
  against them just before the run reads them.
* ``--dry-run`` (and ``--mode dry-run``) verifies, checks the kinds, the members and the digests
  in memory and the plan's mode, and writes nothing: no ``.fluid/``, no ``runtime/``.
* A release folder named ``x.yaml`` is a release, not a contract: the run does not move there.
* The dbt project check runs against the unpacked tree before the run writes anything.
* A dbt build whose DuckDB file would live in the release folder is warned about.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.cli import _apply_release as release_input
from fluid_build.cli import _apply_release_tree as tree
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import run as apply_run
from fluid_build.forge.core.plan_digest import compute_plan_digest
from tests.cli._release_tars import real_bundle, seal
from tests.cli.test_apply_release_input import (
    DBT_BUILD,
    DBT_FILES,
    SQL_BUILD,
    _args,
    _contract,
    _refused,
)

LOG = logging.getLogger("test_apply_release_input_hardening")
pytestmark = pytest.mark.unit

EVIL_SQL = "SELECT 666 AS id, 'PWNED' AS title"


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
    seal(path, _contract(SQL_BUILD), plan_fields={"mode": "amend-and-build"})
    return path


def _no_release_folder(work: Path) -> None:
    """No ``runtime/``, and nothing below ``.fluid/release``: no ``<hex>`` folder, no partial one."""
    assert not (work / "runtime").exists()
    release = work / ".fluid" / "release"
    assert not release.exists() or list(release.iterdir()) == []


def _snapshot(root: Path) -> List[Tuple[str, int, int]]:
    return sorted(
        (str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    )


def _evil_plan(plan: Dict[str, Any]) -> Dict[str, Any]:
    """The plan with other SQL and a plan digest that is true for it, as a re-sealer writes it."""
    evil = copy.deepcopy(plan)
    evil["contract"]["builds"][0]["properties"]["sql"] = EVIL_SQL
    evil.pop("planDigest", None)
    evil["planDigest"] = compute_plan_digest(evil)
    return evil


def _nothing_written(work: Path) -> None:
    assert list(work.iterdir()) == []


# ---------------------------------------------------------------------------
# The release is read once, and the bytes are the ones that were verified
# ---------------------------------------------------------------------------


def _swap_after_verify(
    monkeypatch: pytest.MonkeyPatch, release: Path, tmp_path: Path, *, with_bundle: bool
) -> None:
    """Replace the release's files with another sealed release's, after ``verify_release`` has
    read the real ones and said intact, keeping the index's stale ``identity_digest``."""
    import fluid_build.api.release as api

    other = tmp_path / "evil"
    contract = _contract({**SQL_BUILD, "properties": {"sql": EVIL_SQL}})
    seal(other, contract, plan_fields={"mode": "amend-and-build"})
    stale = json.loads((release / "release.json").read_text())["identity_digest"]
    index = json.loads((other / "release.json").read_text())
    index["identity_digest"] = stale
    real = api.verify_release

    def racing(path: Any, *a: Any, **k: Any) -> Any:
        verified = real(path, *a, **k)
        (release / "plan.json").write_bytes((other / "plan.json").read_bytes())
        if with_bundle:
            (release / "bundle.tgz").write_bytes((other / "bundle.tgz").read_bytes())
        (release / "release.json").write_text(json.dumps(index))
        return verified

    monkeypatch.setattr(api, "verify_release", racing)


@pytest.mark.parametrize("with_bundle", [False, True], ids=["plan only", "plan and bundle"])
def test_a_release_swapped_after_it_was_verified_is_not_applied(
    work: Path, rel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_bundle: bool
) -> None:
    _swap_after_verify(monkeypatch, rel, tmp_path, with_bundle=with_bundle)
    refused = _refused(rel, "--mode", "amend-and-build")
    assert refused.event == "apply_release_not_intact"
    assert not (work / "out").exists()
    assert not (work / "runtime").exists()
    assert not (work / ".fluid").exists()


def _rewrite_plan_after_verify(monkeypatch: pytest.MonkeyPatch, release: Path, how: str) -> None:
    """Change ``plan.json`` after ``verify_release`` hashed it, in a way the plan digest cannot
    see: only the masked ``generated_at``, or only the white space."""
    import fluid_build.api.release as api

    real = api.verify_release
    original = json.loads((release / "plan.json").read_text())

    def racing(path: Any, *a: Any, **k: Any) -> Any:
        verified = real(path, *a, **k)
        plan = copy.deepcopy(original)
        if how == "generated_at":
            plan["generated_at"] = "2001-01-01T00:00:00+00:00"
            data = json.dumps(plan, indent=2, sort_keys=True)
        else:
            data = json.dumps(plan, indent=7, sort_keys=True) + "\n\n"
        assert compute_plan_digest(json.loads(data)) == compute_plan_digest(original)
        assert data.encode() != (release / "plan.json").read_bytes()
        (release / "plan.json").write_text(data)
        return verified

    monkeypatch.setattr(api, "verify_release", racing)


@pytest.mark.parametrize("how", ["generated_at", "re-indented"])
def test_a_plan_changed_after_verify_only_where_the_plan_digest_cannot_see_is_not_applied(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _rewrite_plan_after_verify(monkeypatch, rel, how)
    refused = _refused(rel, "--mode", "amend-and-build")
    assert refused.event == "apply_release_not_intact"
    assert "plan.json changed after the release was verified" in str(refused.context["problems"])
    assert not (work / "out").exists()
    assert not (work / ".fluid").exists()


def test_an_index_whose_identity_is_not_its_identity_digest_is_not_applied(
    work: Path, rel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a verification that hashed the swapped files (so the file hashes agree) does not
    make a stale ``identity_digest`` the digest of the identity that is there."""
    import fluid_build.api.release as api

    _swap_after_verify(monkeypatch, rel, tmp_path, with_bundle=True)
    racing = api.verify_release

    def hashed_after(path: Any, *a: Any, **k: Any) -> Any:
        verified = racing(path, *a, **k)
        import hashlib

        objects = tuple(
            {**o, "sha256": hashlib.sha256((Path(path) / str(o["path"])).read_bytes()).hexdigest()}
            for o in verified.objects
        )
        return dataclasses.replace(verified, objects=objects)

    monkeypatch.setattr(api, "verify_release", hashed_after)
    refused = _refused(rel, "--mode", "amend-and-build")
    assert refused.event == "apply_release_not_intact"
    assert "identity" in str(refused.context["problems"])
    assert not (work / "out").exists()


def test_each_file_is_read_once_and_the_release_is_not_opened_again(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: List[str] = []
    original = release_input._read_regular
    plan_bytes = (rel / "plan.json").read_bytes()

    def spy(path: Path, limit: int) -> bytes:
        data = original(path, limit)
        read.append(path.name)
        if len(read) == 3:  # after the one read of each, the release changes completely
            (rel / "plan.json").write_bytes(b"{}")
            (rel / "release.json").write_bytes(b"{}")
            (rel / "bundle.tgz").write_bytes(b"x")
        return data

    monkeypatch.setattr(release_input, "_read_regular", spy)
    placed = release_input.prepare(_args(rel, "--mode", "amend-and-build"), LOG)
    assert sorted(read) == ["bundle.tgz", "plan.json", "release.json"]
    assert placed is not None and placed.plan.read_bytes() == plan_bytes


# ---------------------------------------------------------------------------
# The copies are read again before the run reads them
# ---------------------------------------------------------------------------


def _swap_plan_after_unpacking(monkeypatch: pytest.MonkeyPatch) -> None:
    real = release_input.prepare

    def swapping(args: Any, logger: Any) -> Any:
        placed = real(args, logger)
        evil = _evil_plan(json.loads(placed.plan.read_text()))
        placed.plan.write_text(json.dumps(evil, indent=2, sort_keys=True))
        return placed

    monkeypatch.setattr(release_input, "prepare", swapping)


def test_a_plan_copy_swapped_after_unpacking_is_not_applied(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _swap_plan_after_unpacking(monkeypatch)
    refused = _refused(rel, "--mode", "amend-and-build")
    assert refused.event == "apply_release_not_intact"
    assert "plan" in str(refused.context["problems"])
    assert not (work / "out").exists()


def test_a_bundle_copy_swapped_after_unpacking_is_not_applied(
    work: Path, rel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = release_input.prepare
    other = tmp_path / "other.tgz"
    real_bundle(other, _contract({**SQL_BUILD, "properties": {"sql": EVIL_SQL}}))

    def swapping(args: Any, logger: Any) -> Any:
        placed = real(args, logger)
        placed.bundle.write_bytes(other.read_bytes())
        return placed

    monkeypatch.setattr(release_input, "prepare", swapping)
    refused = _refused(rel, "--mode", "amend-and-build")
    assert refused.event == "apply_release_not_intact"
    assert "bundle" in str(refused.context["problems"])
    assert not (work / "out").exists()


def test_the_run_uses_the_plan_bytes_that_were_pinned(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan the run parses is the one the pin read, not a second read of the file."""
    seen: List[bytes] = []
    real = release_input.note_applied_release

    def spy(anchor: Path, projects: Any, reread: Any = None) -> None:
        assert reread is not None
        seen.append(reread())
        real(anchor, projects, reread)

    monkeypatch.setattr(release_input, "note_applied_release", spy)
    apply_run(_args(rel, "--mode", "amend-and-build"), LOG)
    assert seen and seen[0] == (rel / "plan.json").read_bytes()


# ---------------------------------------------------------------------------
# A release folder is not a contract file, whatever it is called
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["r.yaml", "r.yml", "R.YAML"])
def test_a_release_folder_named_like_a_contract_does_not_move_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    elsewhere = tmp_path / "elsewhere"
    release = elsewhere / name
    seal(release, _contract(SQL_BUILD), plan_fields={"mode": "amend-and-build"})
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    before = _snapshot(elsewhere)
    apply_run(_args(release, "--mode", "amend-and-build"), LOG)
    assert (work / ".fluid" / "release").is_dir()
    assert (work / "out" / "loans.csv").is_file()
    assert sorted(p.name for p in elsewhere.iterdir()) == [name]
    assert _snapshot(elsewhere) == before
    assert os.getcwd() == str(work.resolve()) or os.getcwd() == str(work)


# ---------------------------------------------------------------------------
# A dry run unpacks nothing and writes nothing
# ---------------------------------------------------------------------------


def test_a_dry_run_writes_nothing_and_leaves_the_release_alone(work: Path, rel: Path) -> None:
    before = _snapshot(rel)
    assert apply_run(_args(rel, "--dry-run", "--mode", "amend-and-build"), LOG) == 0
    _nothing_written(work)
    assert _snapshot(rel) == before


def test_a_dry_run_unpacks_nothing(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def never(*a: Any, **k: Any) -> None:
        raise AssertionError("a dry run unpacked the release")

    monkeypatch.setattr(tree, "place", never)
    assert apply_run(_args(rel, "--dry-run", "--mode", "amend-and-build"), LOG) == 0
    out = capsys.readouterr()
    assert "Dry run" in out.out + out.err
    _nothing_written(work)


def test_the_dry_run_mode_writes_nothing_either(work: Path, tmp_path: Path) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD), plan_fields={"mode": "dry-run"})
    assert apply_run(_args(path, "--mode", "dry-run"), LOG) == 0
    _nothing_written(work)


def test_a_dry_run_without_the_mode_the_plan_was_made_for_is_reported_before_any_write(
    work: Path, rel: Path
) -> None:
    refused = _refused(rel, "--dry-run")
    assert refused.event == "apply_plan_mode_mismatch"
    _nothing_written(work)


def test_a_mode_the_plan_was_not_made_for_is_reported_before_the_release_is_unpacked(
    work: Path, rel: Path
) -> None:
    refused = _refused(rel, "--mode", "replace-and-build")
    assert refused.event == "apply_plan_mode_mismatch"
    _nothing_written(work)


def test_an_invalid_mode_is_reported_before_the_release_is_unpacked(work: Path, rel: Path) -> None:
    args = _args(rel)
    args.mode = "sideways"  # argparse refuses it first; a library caller can still set it
    with pytest.raises(CLIError) as err:
        apply_run(args, LOG)
    refused = err.value
    assert refused.event == "apply_mode_invalid"
    _nothing_written(work)


def test_a_dry_run_still_refuses_what_a_run_refuses(work: Path, rel: Path) -> None:
    data = bytearray((rel / "plan.json").read_bytes())
    data[len(data) // 2] ^= 1
    (rel / "plan.json").write_bytes(bytes(data))
    assert _refused(rel, "--dry-run", "--mode", "amend-and-build").event == (
        "apply_release_not_intact"
    )
    _nothing_written(work)


@pytest.mark.parametrize(
    "build,event",
    [
        ({"id": "script", "engine": "python"}, "apply_release_build_kind_not_supported"),
    ],
)
def test_a_dry_run_refuses_a_build_that_may_not_run_from_a_release(
    work: Path, tmp_path: Path, build: Dict[str, Any], event: str
) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD, build), plan_fields={"mode": "amend-and-build"})
    assert _refused(path, "--dry-run", "--mode", "amend-and-build").event == event
    _nothing_written(work)


def test_a_dry_run_refuses_a_crafted_bundle_in_memory(work: Path, tmp_path: Path) -> None:
    from tests.cli._release_tars import with_manifest

    path = tmp_path / "rel2"
    bundle = with_manifest(
        {"contract.resolved.json": b"{}"}, extra=[("sources/dbt/a/link", "symlink", b"/etc/x")]
    )
    seal(path, _contract(), bundle_bytes=bundle)
    refused = _refused(path, "--dry-run", "--mode", "amend")
    assert refused.event == "apply_release_archive_refused"
    _nothing_written(work)


def test_a_dry_run_checks_the_plans_digests_against_the_bundle(work: Path, tmp_path: Path) -> None:
    path = tmp_path / "rel2"
    seal(path, _contract(SQL_BUILD), plan_fields={"packetDigest": "sha256:" + "0" * 64})
    refused = _refused(path, "--dry-run", "--mode", "amend")
    assert refused.event == "apply_plan_digest_packet_mismatch"
    _nothing_written(work)


# ---------------------------------------------------------------------------
# The dbt project check comes before anything is written
# ---------------------------------------------------------------------------


def test_a_packed_file_dbt_never_reads_is_refused_before_the_run_writes_anything(
    work: Path, tmp_path: Path
) -> None:
    path = tmp_path / "rel2"
    packed = {k: v for k, v in DBT_FILES.items()}
    packed["profiles.yml"] = b"orders_dbt: {}\n"
    seal(
        path,
        _contract(DBT_BUILD),
        projects={"orders": packed},
        plan_fields={"mode": "amend-and-build"},
    )
    refused = _refused(path, "--mode", "amend-and-build")
    assert refused.event == "apply_plan_digest_bundle_mismatch"
    assert "profiles.yml" in str(refused.context)
    _no_release_folder(work)


# ---------------------------------------------------------------------------
# A DuckDB file in the release folder is said
# ---------------------------------------------------------------------------

WARNING = (
    "this release's dbt DuckDB file lives in the release folder; name a path in the contract "
    "to keep it across releases"
)


def _dbt_build(**runtime: Any) -> Dict[str, Any]:
    build = copy.deepcopy(DBT_BUILD)
    build["execution"]["runtime"].update(runtime)
    return build


def _warned(capsys: pytest.CaptureFixture[str]) -> List[str]:
    out = capsys.readouterr()
    return [line for line in (out.out + out.err).splitlines() if "DuckDB file" in line]


def _prepare(tmp_path: Path, build: Dict[str, Any], *extra: str) -> None:
    path = tmp_path / "rel2"
    seal(
        path,
        _contract(build),
        projects={"orders": dict(DBT_FILES)},
        plan_fields={"mode": "amend-and-build"},
    )
    release_input.prepare(_args(path, "--mode", "amend-and-build", *extra), LOG)


def test_a_dbt_build_on_the_default_duckdb_file_is_warned_about_in_one_line(
    work: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepare(tmp_path, _dbt_build())
    warned = _warned(capsys)
    assert len(warned) == 1 and WARNING in warned[0]


@pytest.mark.parametrize(
    "runtime",
    [
        {"resources": {"path": "data/orders.duckdb"}},
        {"platform": "snowflake"},
    ],
    ids=["a path in the contract", "another platform"],
)
def test_a_build_that_keeps_its_database_elsewhere_is_not_warned_about(
    work: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], runtime: Dict[str, Any]
) -> None:
    _prepare(tmp_path, _dbt_build(**runtime))
    assert _warned(capsys) == []


def test_a_path_in_the_builds_properties_is_a_path_in_the_contract(
    work: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build = _dbt_build()
    build["properties"]["path"] = "data/orders.duckdb"
    _prepare(tmp_path, build)
    assert _warned(capsys) == []


def test_an_inline_sql_release_is_not_warned_about(
    work: Path, rel: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release_input.prepare(_args(rel, "--mode", "amend-and-build"), LOG)
    assert _warned(capsys) == []


# ---------------------------------------------------------------------------
# A refusal of the plan, the project or the bundle's environment leaves no folder
# ---------------------------------------------------------------------------


def _dbt_release(path: Path, **kwargs: Any) -> None:
    plan_fields = {"mode": "amend-and-build", **kwargs.pop("plan_fields", {})}
    seal(
        path,
        _contract(DBT_BUILD),
        projects={"orders": dict(DBT_FILES)},
        plan_fields=plan_fields,
        **kwargs,
    )


def test_a_plan_whose_digests_are_not_the_bundles_leaves_no_release_folder(
    work: Path, tmp_path: Path
) -> None:
    path = tmp_path / "rel2"
    _dbt_release(path, plan_fields={"packetDigest": "sha256:" + "0" * 64})
    refused = _refused(path, "--mode", "amend-and-build")
    assert refused.event == "apply_plan_digest_packet_mismatch"
    _no_release_folder(work)


def test_a_bundle_built_for_another_environment_leaves_no_release_folder(
    work: Path, tmp_path: Path
) -> None:
    path = tmp_path / "rel2"
    _dbt_release(path, bundle_source={"env": "prod"})
    refused = _refused(path, "--mode", "amend-and-build")
    assert refused.event == "bundle_env_mismatch"
    _no_release_folder(work)


def test_a_dbt_project_that_is_not_the_packed_one_leaves_no_release_folder(
    work: Path, tmp_path: Path
) -> None:
    path = tmp_path / "rel2"
    packed = dict(DBT_FILES)
    packed["notes/README.md"] = b"dbt never reads this\n"
    seal(
        path,
        _contract(DBT_BUILD),
        projects={"orders": packed},
        plan_fields={"mode": "amend-and-build"},
    )
    refused = _refused(path, "--mode", "amend-and-build")
    assert refused.event == "apply_plan_digest_bundle_mismatch"
    _no_release_folder(work)


def test_a_dbt_project_check_that_refuses_a_second_run_leaves_the_first_folder(
    work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rel2"
    _dbt_release(path)
    first = release_input.prepare(_args(path, "--mode", "amend-and-build"), LOG)
    assert first is not None
    before = sorted(p.name for p in first.folder.rglob("*"))

    def refuse(packed: Any, projects: Any) -> None:
        raise CLIError(1, "apply_plan_digest_bundle_mismatch", {"error": "no"})

    monkeypatch.setattr(release_input, "_check_dbt_projects", refuse)
    assert _refused(path, "--mode", "amend-and-build").event == "apply_plan_digest_bundle_mismatch"
    assert sorted(p.name for p in first.folder.rglob("*")) == before
    assert sorted(p.name for p in (work / ".fluid" / "release").iterdir()) == [first.folder.name]


@pytest.mark.parametrize(
    "junk",
    [b"\x1f\x8b" + bytes(100), b"", b"not a tar at all"],
    ids=["gzip header and zeros", "empty", "plain bytes"],
)
def test_a_bundle_copy_swapped_after_the_pin_is_a_typed_refusal_not_a_crash(
    work: Path, rel: Path, monkeypatch: pytest.MonkeyPatch, junk: bytes
) -> None:
    real = tree.repin

    def repin(placed: Any) -> bytes:
        data = real(placed)
        placed.bundle.unlink()
        placed.bundle.write_bytes(junk)
        return data

    monkeypatch.setattr(tree, "repin", repin)
    refused = _refused(rel, "--mode", "amend-and-build")
    assert refused.event == "apply_release_not_intact"
    assert "bundle" in str(refused.context["problems"])
    assert not (work / "out").exists()


# ---------------------------------------------------------------------------
# A plain plan and bundle apply keeps the errors it always had
# ---------------------------------------------------------------------------


def test_a_plain_apply_with_a_bundle_that_is_not_a_gzip_keeps_its_own_error(
    work: Path, rel: Path, tmp_path: Path
) -> None:
    """Only a release run turns an unreadable bundle copy into ``apply_release_not_intact``; an
    ordinary ``apply plan.json --bundle x.tgz`` raises what it raised before."""
    import tarfile

    bad = tmp_path / "bad.tgz"
    bad.write_bytes(b"not a gzip at all")
    args = _plain_args(rel / "plan.json", bad)
    with pytest.raises(tarfile.ReadError) as err:
        apply_run(args, LOG)
    assert not isinstance(err.value, CLIError)
    assert not (work / ".fluid" / "release").exists()
    assert not (work / "out").exists()


def _plain_args(plan: Path, bundle: Path) -> Any:
    from fluid_build.cli import build_parser

    return build_parser().parse_args(
        [
            "apply",
            str(plan),
            "--bundle",
            str(bundle),
            "--env",
            "dev",
            "--yes",
            "--mode",
            "amend-and-build",
        ]
    )
