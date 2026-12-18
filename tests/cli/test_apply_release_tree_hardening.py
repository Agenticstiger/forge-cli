# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The folders a release is unpacked into are trusted only when they are the user's own.

``place`` refuses a ``.fluid`` or ``.fluid/release`` that is a link, that another user owns or
that others can write to, and the same for a folder it would reuse and everything in it
(dbt's own ``target`` and ``logs`` included: no links there either). Two builds whose dbt
folders differ only by letter case or Unicode form are refused, a stop signal during unpacking
removes the partial folder and exits 143, and a partial folder a dead run left is removed by
the next one. The member cap is the bundler's own cap.
"""

from __future__ import annotations

import errno
import io
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import textwrap
import time
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_release_archive as arc
from fluid_build.cli import _apply_release_tree as tree
from fluid_build.forge.core import bundle as bundle_mod
from tests.cli._release_tars import real_bundle, with_manifest
from tests.cli.test_apply_release_tree import DBT, Setup, _contract, _dbt, _left_behind

pytestmark = pytest.mark.unit


@pytest.fixture
def one(tmp_path: Path) -> Setup:
    return Setup(tmp_path, _contract(), {"orders": dict(DBT)})


def _not_mine(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    """Make these folders (by inode) belong to another user, as far as ``place`` can tell."""
    inodes = {os.lstat(p).st_ino for p in paths}
    real = tree._owned
    monkeypatch.setattr(tree, "_owned", lambda info: info.st_ino not in inodes and real(info))


# ---------------------------------------------------------------------------
# The member cap is the bundler's cap
# ---------------------------------------------------------------------------


def test_the_member_cap_is_the_one_object_the_bundler_checks_against() -> None:
    assert arc.MAX_MEMBERS is bundle_mod.MAX_BUNDLE_MEMBERS
    assert arc.MAX_MEMBERS == 10_000


def test_a_crafted_bundle_of_exactly_the_cap_is_scanned_and_one_more_is_refused() -> None:
    cap = bundle_mod.MAX_BUNDLE_MEMBERS
    files: Dict[str, bytes] = {f"sources/dbt/a/m{i}.sql": b"" for i in range(cap - 1)}
    assert len(arc.scan(with_manifest(files)).files) == cap  # the files and MANIFEST.json
    files["sources/dbt/a/one_more.sql"] = b""
    with pytest.raises(arc.ArchiveRefused, match="more than"):
        arc.scan(with_manifest(files))


def _entries(data: bytes) -> int:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return len(tar.getnames())


def test_a_bundle_the_bundler_wrote_near_its_own_cap_is_accepted(tmp_path: Path) -> None:
    """The bundler counts files and directories as the scan does and refuses more than the cap;
    the apply side must accept every bundle the bundler wrote."""
    contract = _contract()
    out = tmp_path / "probe.tgz"
    count = bundle_mod.MAX_BUNDLE_MEMBERS - 20
    while True:
        files = {f"models/m{i:05d}.sql": b"select 1\n" for i in range(count)}
        files["dbt_project.yml"] = DBT["dbt_project.yml"]
        try:
            real_bundle(out, contract, {"orders": files})
            break
        except ValueError:
            count -= 5
    data = out.read_bytes()
    assert _entries(data) > bundle_mod.MAX_BUNDLE_MEMBERS - 20
    assert len(arc.scan(data).files) > bundle_mod.MAX_BUNDLE_MEMBERS - 100


# ---------------------------------------------------------------------------
# The folders it writes in belong to the user
# ---------------------------------------------------------------------------


def test_a_fluid_folder_that_is_a_link_is_never_written_through(one: Setup, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (one.work / ".fluid").symlink_to(elsewhere)
    with pytest.raises(arc.ArchiveRefused, match="link"):
        one.place()
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o770, 0o722])
@pytest.mark.parametrize("which", [".fluid", ".fluid/release"])
def test_a_folder_others_can_write_to_is_refused(one: Setup, which: str, mode: int) -> None:
    (one.work / ".fluid" / "release").mkdir(parents=True)
    (one.work / ".fluid").chmod(0o755)
    (one.work / ".fluid" / "release").chmod(0o700)
    (one.work / which).chmod(mode)
    with pytest.raises(arc.ArchiveRefused, match="writable"):
        one.place()
    assert _left_behind(one.release) == []


@pytest.mark.parametrize("which", [".fluid", ".fluid/release"])
def test_a_folder_another_user_owns_is_refused(
    one: Setup, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    (one.work / ".fluid" / "release").mkdir(parents=True)
    _not_mine(monkeypatch, one.work / which)
    with pytest.raises(arc.ArchiveRefused, match="owned"):
        one.place()
    assert _left_behind(one.release) == []


def test_a_new_fluid_folder_others_cannot_write_to_is_made(one: Setup) -> None:
    one.place()
    assert (one.work / ".fluid").stat().st_mode & 0o022 == 0
    assert (one.work / ".fluid" / "release").stat().st_mode & 0o077 == 0


def _lose_the_race_to(
    monkeypatch: pytest.MonkeyPatch, target: Path, *, instead: Any = None
) -> List[str]:
    """Make ``os.mkdir`` of ``target`` fail as it does when another run made the folder between
    the check that it is absent and the call: that run's folder is there (``instead`` makes it,
    a plain folder by default), and this call raises ``FileExistsError``. Other folders are made
    as usual. The list holds the folders the race was lost for."""
    real = os.mkdir
    lost: List[str] = []

    def mkdir(path: Any, mode: int = 0o777, *args: Any, **kwargs: Any) -> None:
        if Path(path) == target and not lost:
            lost.append(str(path))
            if instead is None:
                real(path, mode)
            else:
                instead(path)
            raise FileExistsError(errno.EEXIST, "File exists", str(path))
        real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", mkdir)
    return lost


@pytest.mark.parametrize("which", [".fluid", ".fluid/release"])
def test_a_folder_another_run_made_first_is_used_not_an_error(
    one: Setup, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """Two first applies in a fresh workspace both find no ``.fluid/release``: the one that
    makes it second used to end with an uncaught ``FileExistsError`` (exit 2)."""
    lost = _lose_the_race_to(monkeypatch, one.work / which)

    placed = one.place()

    assert lost and placed.folder.is_dir()
    assert (one.work / ".fluid" / "release" / placed.folder.name).is_dir()


@pytest.mark.parametrize("which", [".fluid", ".fluid/release"])
def test_a_folder_another_run_made_first_is_still_checked(
    one: Setup, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, which: str
) -> None:
    """The folder that won the race is trusted as any other: a link there is refused, and
    nothing is written through it."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = one.work / which
    if which == ".fluid/release":
        (one.work / ".fluid").mkdir(mode=0o755)
    lost = _lose_the_race_to(monkeypatch, target, instead=lambda path: os.symlink(elsewhere, path))

    with pytest.raises(arc.ArchiveRefused, match="link"):
        one.place()

    assert lost and list(elsewhere.iterdir()) == []


def test_a_folder_that_cannot_be_made_for_another_reason_is_not_hidden(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a folder that is there is the race: a full disk or a read-only workspace still
    says so (the caller reports it), and nothing is made believed."""
    real = os.mkdir

    def mkdir(path: Any, mode: int = 0o777, *args: Any, **kwargs: Any) -> None:
        if Path(path) == one.work / ".fluid":
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", mkdir)

    with pytest.raises(OSError) as raised:
        one.place()

    assert raised.value.errno == errno.ENOSPC


@pytest.mark.parametrize("inside", ["", "project", "project/dbt", "bundle"])
def test_a_reused_folder_others_can_write_to_is_refused(one: Setup, inside: str) -> None:
    first = one.place()
    (first.folder / inside).chmod(0o770)
    with pytest.raises(arc.ArchiveRefused, match="writable"):
        one.place()


@pytest.mark.parametrize("inside", ["", "project/dbt", "plan.json"])
def test_a_reused_folder_another_user_owns_is_refused(
    one: Setup, monkeypatch: pytest.MonkeyPatch, inside: str
) -> None:
    first = one.place()
    _not_mine(monkeypatch, first.folder / inside)
    with pytest.raises(arc.ArchiveRefused, match="owned"):
        one.place()


def _another_user_while_checking(monkeypatch: pytest.MonkeyPatch, *, only: Path) -> None:
    """Make the process another user than the files' owner (``os.geteuid`` is what ``_owned``
    asks) while the folder ``only`` is checked."""
    real_euid = os.geteuid()
    real = tree._require_own_folder

    def check(path: Any, what: str) -> None:
        if Path(path) != only:
            return real(path, what)
        with monkeypatch.context() as patch:
            patch.setattr(os, "geteuid", lambda: real_euid + 1)
            return real(path, what)

    monkeypatch.setattr(tree, "_require_own_folder", check)


@pytest.mark.parametrize("which", [".fluid", ".fluid/release"])
def test_a_folder_the_process_is_not_the_owner_of_is_refused_by_the_real_uid_comparison(
    one: Setup, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    (one.work / ".fluid" / "release").mkdir(parents=True)
    (one.work / ".fluid").chmod(0o755)
    (one.work / ".fluid" / "release").chmod(0o700)
    _another_user_while_checking(monkeypatch, only=one.work / which)
    with pytest.raises(arc.ArchiveRefused, match="not owned") as err:
        one.place()
    assert which in str(err.value)
    assert _left_behind(one.release) == []


def test_a_reused_folder_the_process_is_not_the_owner_of_is_refused_by_the_real_uid_comparison(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = one.place()
    _another_user_while_checking(monkeypatch, only=first.folder)
    with pytest.raises(arc.ArchiveRefused, match="not owned") as err:
        one.place()
    assert first.folder.name in str(err.value)


def test_a_file_in_a_reused_folder_the_process_does_not_own_is_refused_by_the_real_uid_comparison(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    one.place()
    real_tree = tree._tree
    real_euid = os.geteuid()

    def as_another_user(root: Path, skip: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(os, "geteuid", lambda: real_euid + 1)
            return real_tree(root, skip)

    monkeypatch.setattr(tree, "_tree", as_another_user)
    with pytest.raises(arc.ArchiveRefused, match="not owned"):
        one.place()


@pytest.mark.parametrize("where", ["target", "logs", "target/deep", "target/deep/er"])
@pytest.mark.parametrize("what", ["file link", "folder link"])
def test_a_link_inside_a_reused_dbt_output_folder_is_refused(
    one: Setup, tmp_path: Path, where: str, what: str
) -> None:
    first = one.place()
    out = first.projects["orders"] / where
    out.mkdir(parents=True, exist_ok=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    (out / "x").symlink_to(elsewhere if what == "folder link" else "/etc/hostname")
    with pytest.raises(arc.ArchiveRefused, match="link"):
        one.place()
    assert list(elsewhere.iterdir()) == []


def test_a_pipe_inside_a_reused_dbt_output_folder_is_refused(one: Setup) -> None:
    first = one.place()
    out = first.projects["orders"] / "target"
    out.mkdir()
    os.mkfifo(out / "pipe")
    with pytest.raises(arc.ArchiveRefused, match="pipe"):
        one.place()


@pytest.mark.parametrize(
    "planted",
    ["target/run_results.json", "target/graph.gpickle", "logs/dbt.log"],
)
def test_a_hard_link_in_a_reused_dbt_output_folder_is_refused_and_the_outside_file_is_left_alone(
    one: Setup, tmp_path: Path, planted: str
) -> None:
    """dbt writes through a hard link as it would to the file itself, so a regular file with
    another name elsewhere is no more welcome in ``target`` or ``logs`` than a symbolic link."""
    first = one.place()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    where = first.projects["orders"] / planted
    where.parent.mkdir(parents=True, exist_ok=True)
    os.link(outside, where)
    with pytest.raises(arc.ArchiveRefused, match="is a link, a device or a pipe"):
        one.place()
    assert outside.read_text() == "keep"


def test_a_hard_link_anywhere_else_in_a_reused_folder_is_refused(
    one: Setup, tmp_path: Path
) -> None:
    first = one.place()
    outside = tmp_path / "outside.txt"
    same = first.projects["orders"] / "dbt_project.yml"
    outside.write_bytes(same.read_bytes())  # same bytes: only the second name gives it away
    before = outside.read_bytes()
    same.unlink()
    os.link(outside, same)
    with pytest.raises(arc.ArchiveRefused, match="is a link, a device or a pipe"):
        one.place()
    assert outside.read_bytes() == before


@pytest.mark.parametrize("where", ["target", "logs"])
def test_a_file_with_one_name_in_a_reused_dbt_output_folder_is_still_fine(
    one: Setup, where: str
) -> None:
    first = one.place()
    out = first.projects["orders"] / where
    out.mkdir(parents=True, exist_ok=True)
    (out / "x.json").write_text("{}")
    assert one.place().reused is True


def test_extra_links_under_new_names_in_a_reused_folder_are_refused(one: Setup) -> None:
    first = one.place()
    project = first.projects["orders"]
    (project / "evil").symlink_to("/etc")
    (project / "evil2").symlink_to("/etc/hostname")
    with pytest.raises(arc.ArchiveRefused, match="is a link, a device or a pipe"):
        one.place()


@pytest.mark.parametrize("key", ["target-path", "log-path"])
def test_a_project_that_moves_a_dbt_output_folder_is_refused_on_reuse_and_told_what_to_do(
    tmp_path: Path, key: str
) -> None:
    """dbt then writes outside the two folders a reused release folder allows, so the second
    run is refused; the message says the project may not move them."""
    files = {**DBT, "dbt_project.yml": DBT["dbt_project.yml"] + f"{key}: elsewhere\n".encode()}
    setup = Setup(tmp_path, _contract(), {"orders": files})
    first = setup.place()
    (first.projects["orders"] / "elsewhere").mkdir()
    (first.projects["orders"] / "elsewhere" / "run.json").write_text("{}")
    with pytest.raises(arc.ArchiveRefused, match="may not move dbt's output folders") as err:
        setup.place()
    assert "elsewhere" in str(err.value)
    assert "seal the release again" in str(err.value)


def test_another_refusal_of_a_reused_folder_does_not_blame_the_output_folders(
    one: Setup,
) -> None:
    first = one.place()
    (first.projects["orders"] / "extra.txt").write_text("x")
    with pytest.raises(arc.ArchiveRefused) as err:
        one.place()
    assert "output folders" not in str(err.value)


def test_what_dbt_writes_into_target_and_logs_still_does_not_stop_a_reuse(one: Setup) -> None:
    first = one.place()
    for name in ("target", "logs"):
        out = first.projects["orders"] / name / "deep"
        out.mkdir(parents=True)
        (out / "run.json").write_text("{}")
    assert one.place().reused is True


def test_a_dbt_packages_folder_is_not_tolerated_because_no_dbt_deps_ever_runs(
    one: Setup,
) -> None:
    first = one.place()
    (first.projects["orders"] / "dbt_packages" / "x").mkdir(parents=True)
    with pytest.raises(arc.ArchiveRefused, match="dbt_packages"):
        one.place()


# ---------------------------------------------------------------------------
# Two builds whose folders are one folder on some file systems
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "first,second",
    [
        ("./Dbt", "./dbt"),
        ("./DBT/inner", "./dbt/INNER"),
        ("./café", "./café"),
        ("./ﬁle", "./file"),
    ],
    ids=["case", "case below a folder", "unicode form", "compatibility form"],
)
@pytest.mark.parametrize("same_bytes", [False, True], ids=["different", "identical"])
def test_builds_whose_dbt_folders_differ_only_by_case_or_unicode_are_refused(
    tmp_path: Path, first: str, second: str, same_bytes: bool
) -> None:
    other = dict(DBT) if same_bytes else {**DBT, "models/orders.sql": b"select 2 as id\n"}
    setup = Setup(
        tmp_path, _contract(_dbt("a", first), _dbt("b", second)), {"a": dict(DBT), "b": other}
    )
    with pytest.raises(arc.ArchiveRefused) as err:
        setup.place()
    message = str(err.value)
    assert "'a'" in message and "'b'" in message
    assert "case" in message and "Unicode" in message
    assert "re-run" not in message.lower() and "fluid bundle" not in message
    # the two spellings are told apart on the page: Unicode forms are escaped
    assert ascii(first[2:])[1:-1] in message and ascii(second[2:])[1:-1] in message
    assert _left_behind(setup.release) == []


def test_two_builds_that_share_one_spelling_are_still_one_project(tmp_path: Path) -> None:
    setup = Setup(
        tmp_path,
        _contract(_dbt("a", "./Dbt"), _dbt("b", "Dbt/")),
        {"a": dict(DBT), "b": dict(DBT)},
    )
    placed = setup.place()
    assert placed.projects["a"] == placed.projects["b"]


# ---------------------------------------------------------------------------
# A stop signal during unpacking
# ---------------------------------------------------------------------------

_DRIVER = textwrap.dedent("""
    import os, signal, sys, time
    from pathlib import Path
    from fluid_build.cli import _apply_release_archive as arc
    from fluid_build.cli import _apply_release_tree as tree

    work = Path(sys.argv[1])
    bundle = Path(sys.argv[2]).read_bytes()
    digest = sys.argv[3]
    real = arc.extract

    def stop(*a, **k):
        real(*a, **k)  # the large part is already on disk
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(30)

    arc.extract = stop
    tree.place(
        work, manifest_digest=digest, bundle=bundle, plan=b"{}",
        contract={"builds": []}, scanned=arc.scan(bundle),
    )
    """)


def test_a_stop_signal_while_unpacking_removes_the_partial_folder_and_exits_143(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    out = tmp_path / "b.tgz"
    digest = real_bundle(out, {"id": "x.y", "builds": []})
    done = subprocess.run(
        [sys.executable, "-I", "-c", _DRIVER, str(work), str(out), digest],
        capture_output=True,
        timeout=60,
    )
    assert done.returncode == 143, done.stderr.decode()[-500:]
    assert _left_behind(work / ".fluid" / "release") == []


def test_the_stop_signal_handler_is_put_back_after_a_place(one: Setup) -> None:
    before = signal.getsignal(signal.SIGTERM)
    one.place()
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_stop_signal_handler_is_put_back_after_a_refusal(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = signal.getsignal(signal.SIGTERM)

    def boom(*a: Any, **k: Any) -> None:
        raise arc.ArchiveRefused("disk full")

    monkeypatch.setattr(arc, "extract", boom)
    with pytest.raises(arc.ArchiveRefused):
        one.place()
    assert signal.getsignal(signal.SIGTERM) is before


# ---------------------------------------------------------------------------
# A partial folder a dead run left
# ---------------------------------------------------------------------------


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    child.wait()
    return child.pid


def _partial(
    release: Path, digest_hex: str, pid: int, tail: str = "0a1b2c3d", *, age: float = 3600.0
) -> Path:
    """A working folder of a run, last written ``age`` seconds ago (an hour by default)."""
    path = release / f"{digest_hex}.partial-{pid}-{tail}"
    path.mkdir(mode=0o700)
    (path / "bundle").mkdir()
    (path / "bundle" / "big").write_bytes(b"x" * 1000)
    then = time.time() - age
    for name in (path / "bundle" / "big", path / "bundle", path):
        os.utime(name, (then, then))
    return path


def _private_release(one: Setup) -> str:
    one.release.mkdir(parents=True)
    one.release.chmod(0o700)
    return one.digest.split(":")[1]


def test_a_partial_folder_of_a_dead_run_is_removed_by_the_next_run(one: Setup) -> None:
    digest_hex = _private_release(one)
    stale = _partial(one.release, digest_hex, _dead_pid())
    other_digest = _partial(one.release, "f" * 64, _dead_pid(), "ffffffff")
    placed = one.place()
    assert not stale.exists() and not other_digest.exists()
    assert _left_behind(one.release) == [placed.folder.name]


def test_a_partial_folder_of_a_live_run_is_left_alone(one: Setup) -> None:
    digest_hex = _private_release(one)
    live = _partial(one.release, digest_hex, os.getppid())
    mine = _partial(one.release, digest_hex, os.getpid(), "11111111")
    one.place()
    assert live.is_dir() and mine.is_dir()


def test_what_is_not_a_partial_folder_of_ours_is_left_alone(one: Setup, tmp_path: Path) -> None:
    digest_hex = _private_release(one)
    dead = _dead_pid()
    kept: List[Path] = []
    for name in (
        f"notes.partial-{dead}-0a1b2c3d",
        f"{digest_hex}.partial-{dead}",
        f"{digest_hex}.partial-x-0a1b2c3d",
        f"{digest_hex}.partial-{dead}-0a1b2c3dX",
    ):
        path = one.release / name
        path.mkdir()
        kept.append(path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "precious").write_text("keep")
    link = one.release / f"{digest_hex}.partial-{dead}-aaaaaaaa"
    link.symlink_to(elsewhere)
    kept.append(link)
    one.place()
    assert all(os.path.lexists(p) for p in kept)
    assert (elsewhere / "precious").read_text() == "keep"


def test_a_partial_folder_another_user_owns_is_left_alone(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest_hex = _private_release(one)
    stale = _partial(one.release, digest_hex, _dead_pid())
    _not_mine(monkeypatch, stale)
    one.place()
    assert stale.is_dir()


def test_the_cleanup_of_a_dead_runs_folder_never_stops_a_run(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest_hex = _private_release(one)
    stale = _partial(one.release, digest_hex, _dead_pid())
    real = tree.shutil.rmtree

    def refuse(path: Any, *a: Any, **k: Any) -> None:
        if Path(path) == stale:
            raise OSError("busy")
        real(path, *a, **k)

    monkeypatch.setattr(tree.shutil, "rmtree", refuse)
    assert one.place().reused is False
    assert stale.is_dir()


def test_a_folder_a_run_in_another_process_namespace_is_writing_is_kept(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two containers can share the workspace volume; a process id means nothing across them,
    so a folder with no live process but a recent write is not swept."""
    digest_hex = _private_release(one)
    monkeypatch.setattr(tree, "_alive", lambda pid: False)
    fresh = _partial(one.release, digest_hex, 4242, "aaaaaaaa", age=10)
    placed = one.place()
    assert fresh.is_dir() and (fresh / "bundle" / "big").is_file()
    assert placed.folder.is_dir()


def test_a_folder_whose_files_were_written_recently_is_kept_though_the_folder_is_old(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest_hex = _private_release(one)
    monkeypatch.setattr(tree, "_alive", lambda pid: False)
    busy = _partial(one.release, digest_hex, 4242, "bbbbbbbb")
    now = time.time()
    os.utime(busy / "bundle" / "big", (now, now))
    one.place()
    assert busy.is_dir()


def test_a_folder_with_no_live_process_and_no_write_for_fifteen_minutes_is_swept(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest_hex = _private_release(one)
    monkeypatch.setattr(tree, "_alive", lambda pid: False)
    old = _partial(one.release, digest_hex, 4242, "cccccccc", age=16 * 60)
    young = _partial(one.release, digest_hex, 4243, "dddddddd", age=14 * 60)
    one.place()
    assert not old.exists()
    assert young.is_dir()


DAY = 24 * 60 * 60


@pytest.mark.parametrize("who", ["process one", "this process", "a running process"])
def test_a_partial_folder_nothing_wrote_in_for_a_day_is_swept_whatever_its_process_id_says(
    one: Setup, who: str
) -> None:
    """A process id means nothing across containers: every run in one is process 1, and the id
    of a run in another namespace may be this process's or an unrelated one's here. A run holds
    its working folder for seconds, so one nothing wrote in for a day was abandoned."""
    digest_hex = _private_release(one)
    pid = {"process one": 1, "this process": os.getpid(), "a running process": os.getppid()}[who]
    old = _partial(one.release, digest_hex, pid, "aaaaaaaa", age=DAY + 3600)
    young = _partial(one.release, digest_hex, pid, "bbbbbbbb", age=DAY - 3600)

    one.place()

    assert not old.exists()
    assert young.is_dir()


def test_a_write_in_an_old_partial_folder_keeps_it_for_another_day(one: Setup) -> None:
    digest_hex = _private_release(one)
    busy = _partial(one.release, digest_hex, 1, "cccccccc", age=2 * DAY)
    now = time.time()
    os.utime(busy / "bundle" / "big", (now - 3600, now - 3600))

    one.place()

    assert busy.is_dir()


def test_what_is_not_a_partial_folder_of_ours_is_left_alone_however_old(
    one: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest_hex = _private_release(one)
    dead = _dead_pid()
    long_ago = time.time() - 3 * DAY
    kept: List[Path] = []
    for name in (
        f"notes.partial-{dead}-0a1b2c3d",
        f"{digest_hex}.partial-{dead}",
        f"{digest_hex}.partial-x-0a1b2c3d",
        f"{digest_hex}.partial-1-0a1b2c3dX",
    ):
        path = one.release / name
        path.mkdir()
        os.utime(path, (long_ago, long_ago))
        kept.append(path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "precious").write_text("keep")
    link = one.release / f"{digest_hex}.partial-1-aaaaaaaa"
    link.symlink_to(elsewhere)
    kept.append(link)
    foreign = _partial(one.release, digest_hex, 1, "eeeeeeee", age=3 * DAY)
    _not_mine(monkeypatch, foreign)
    kept.append(foreign)
    a_file = one.release / f"{digest_hex}.partial-1-bbbbbbbb"
    a_file.write_text("not a folder")
    os.utime(a_file, (long_ago, long_ago))
    kept.append(a_file)

    one.place()

    assert all(os.path.lexists(p) for p in kept)
    assert (elsewhere / "precious").read_text() == "keep"


def test_a_folder_that_vanishes_while_it_is_read_counts_as_written_just_now(
    tmp_path: Path,
) -> None:
    """The age of a partial folder comes from what was written in it. One that cannot be read,
    because another run removed it between the listing and the read, is not taken for old."""
    gone = tmp_path / "gone"
    gone.mkdir()
    info = os.lstat(gone)
    os.utime(gone, (info.st_atime, 1000))
    gone.rmdir()

    assert abs(tree._newest_write(str(gone), os.lstat(tmp_path)) - time.time()) < 60


def test_a_partial_folder_is_swept_after_a_day_on_windows_where_no_process_is_probed(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest_hex = _private_release(one)
    old = _partial(one.release, digest_hex, 4242, "aaaaaaaa", age=DAY + 3600)
    hour = _partial(one.release, digest_hex, 4243, "bbbbbbbb", age=3600)
    monkeypatch.setattr(tree, "os", _windows_os())

    tree._remove_stale_partials(one.release)

    assert not old.exists()
    assert hour.is_dir()  # a process there counts as running: only the day's limit applies


def test_the_two_limits_are_the_ones_the_changelog_names() -> None:
    """15 minutes for a run whose process is gone, a day for any other."""
    assert tree.STALE_AFTER_SECONDS == 15 * 60
    assert tree.ABANDONED_AFTER_SECONDS == 24 * 60 * 60


def test_a_working_folder_that_vanishes_while_a_run_unpacks_is_a_typed_refusal(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another run's sweep removed this run's folder: the rename fails, and that is a refusal
    that says to run again, not an unhandled error."""
    real = tree._settle

    def vanish(partial: Path, final: Path, repositories: Any) -> bool:
        shutil.rmtree(partial)
        return real(partial, final, repositories)

    monkeypatch.setattr(tree, "_settle", vanish)
    with pytest.raises(tree.FolderRefused, match="run it again"):
        one.place()
    assert _left_behind(one.release) == []


def test_a_file_of_the_working_folder_that_vanishes_is_the_same_refusal(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tree._write

    def vanish(path: Path, data: bytes) -> None:
        if path.name == "plan.json":
            shutil.rmtree(path.parent)
        real(path, data)

    monkeypatch.setattr(tree, "_write", vanish)
    with pytest.raises(tree.FolderRefused, match="run it again"):
        one.place()
    assert _left_behind(one.release) == []


# ---------------------------------------------------------------------------
# The copies are read again against what was verified
# ---------------------------------------------------------------------------


def test_the_copies_are_pinned_to_the_bytes_that_were_verified(one: Setup) -> None:
    placed = one.place()
    assert tree.repin(placed) == one.plan


@pytest.mark.parametrize("copy", ["plan", "bundle"])
def test_a_copy_changed_after_it_was_verified_is_refused(one: Setup, copy: str) -> None:
    placed = one.place()
    path = getattr(placed, copy)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(arc.ArchiveRefused, match="verified"):
        tree.repin(placed)


@pytest.mark.parametrize("copy", ["plan", "bundle"])
def test_a_copy_that_became_a_link_is_refused(one: Setup, tmp_path: Path, copy: str) -> None:
    placed = one.place()
    path = getattr(placed, copy)
    other = tmp_path / "other"
    other.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(other)
    with pytest.raises(arc.ArchiveRefused):
        tree.repin(placed)


def test_a_folder_that_others_can_write_to_is_refused_when_the_copies_are_read_again(
    one: Setup,
) -> None:
    placed = one.place()
    placed.folder.chmod(0o777)
    with pytest.raises(arc.ArchiveRefused, match="writable"):
        tree.repin(placed)


# ---------------------------------------------------------------------------
# A check the caller makes on the unpacked projects runs before the folder is settled
# ---------------------------------------------------------------------------


def test_the_check_sees_the_unpacked_projects_in_the_working_folder(one: Setup) -> None:
    seen: List[Path] = []

    def check(projects: Dict[str, Path]) -> None:
        seen.extend(projects.values())
        assert all((p / "dbt_project.yml").is_file() for p in projects.values())
        assert ".partial-" in str(seen[0])

    placed = one.place(check=check)
    assert len(seen) == 1
    assert seen[0] != placed.projects["orders"] and not seen[0].exists()


def test_a_check_that_refuses_leaves_no_folder_behind(one: Setup) -> None:
    def check(projects: Dict[str, Path]) -> None:
        raise arc.ArchiveRefused("the project is not the packed one")

    with pytest.raises(arc.ArchiveRefused, match="not the packed one"):
        one.place(check=check)
    assert _left_behind(one.release) == []


def test_a_check_that_refuses_leaves_a_folder_that_was_already_there_alone(one: Setup) -> None:
    first = one.place()
    before = sorted(p.name for p in first.folder.rglob("*"))

    def check(projects: Dict[str, Path]) -> None:
        raise arc.ArchiveRefused("the project is not the packed one")

    with pytest.raises(arc.ArchiveRefused):
        one.place(check=check)
    assert _left_behind(one.release) == [first.folder.name]
    assert sorted(p.name for p in first.folder.rglob("*")) == before


# ---------------------------------------------------------------------------
# Windows: a folder is checked by its kind, not by mode bits
# ---------------------------------------------------------------------------


def _windows_shaped(real: os.stat_result, *, entry: bool = False) -> os.stat_result:
    """What Python reports on Windows: no permission bits (a folder reads 0o777, a file 0o666,
    whatever its access list says) and no owner. The status a directory entry carries also has
    no inode, device or link count (zero); ``os.lstat`` of the file has them. The times are real."""
    kind = stat.S_IFMT(real.st_mode)
    mode = kind | (0o777 if stat.S_ISDIR(real.st_mode) else 0o666)
    ino, dev, nlink = (0, 0, 0) if entry else (real.st_ino, real.st_dev, real.st_nlink)
    times = (int(real.st_atime), int(real.st_mtime), int(real.st_ctime))
    return os.stat_result((mode, ino, dev, nlink, 0, 0, real.st_size, *times))


class _WindowsEntry:
    def __init__(self, entry: "os.DirEntry[str]") -> None:
        self.name, self.path, self._entry = entry.name, entry.path, entry

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        return _windows_shaped(self._entry.stat(follow_symlinks=follow_symlinks), entry=True)

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._entry, attr)


class _WindowsScan:
    def __init__(self, folder: Any) -> None:
        self._scan = os.scandir(folder)

    def __iter__(self) -> Any:
        return (_WindowsEntry(entry) for entry in self._scan)

    def __enter__(self) -> "_WindowsScan":
        self._scan.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._scan.__exit__(*exc)


class _WindowsOs(types.ModuleType):
    """``os`` as the release code sees it on Windows: ``name == "nt"``, no ``geteuid``, stat
    results without permission bits; the rest is real."""

    def __getattr__(self, attr: str) -> Any:
        if attr == "geteuid":
            raise AttributeError(attr)  # nothing owns a file there to ask about
        return getattr(os, attr)


def _windows_os() -> types.ModuleType:
    fake = _WindowsOs("os")
    fake.name = "nt"  # type: ignore[attr-defined]
    fake.lstat = lambda path, *a, **k: _windows_shaped(os.lstat(path, *a, **k))  # type: ignore[attr-defined]
    fake.scandir = _WindowsScan  # type: ignore[attr-defined]
    return fake


def test_a_folder_is_checked_by_kind_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python reports 0o777 for an ordinary folder there, so the group and other write bits
    mean nothing: reading them refused every release folder."""
    folder = tmp_path / "release"
    folder.mkdir()
    monkeypatch.setattr(tree, "os", _windows_os())

    tree._require_own_folder(folder, "the folder")


def test_a_link_and_a_file_are_still_refused_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    file = tmp_path / "file"
    file.write_text("x", encoding="utf-8")
    monkeypatch.setattr(tree, "os", _windows_os())

    with pytest.raises(tree.FolderRefused, match="is a link"):
        tree._require_own_folder(link, "the folder")
    with pytest.raises(tree.FolderRefused, match="is a file, not a folder"):
        tree._require_own_folder(file, "the folder")


def test_a_release_folder_is_reused_on_windows(one: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second apply of a release finds its folder and uses it. A Windows directory entry has
    no link count, so a plain file read through one must not look like a link or a second name."""
    first = one.place()
    monkeypatch.setattr(tree, "os", _windows_os())

    second = one.place()

    assert second.folder == first.folder


def test_no_process_is_probed_with_a_signal_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``os.kill`` with any signal but a console event ends the process there: asking whether a
    process exists must never do that, so a process on Windows always counts as running."""
    fake = _windows_os()

    def kill(*_args: Any) -> None:
        raise AssertionError("os.kill was called")

    fake.kill = kill  # type: ignore[attr-defined]
    monkeypatch.setattr(tree, "os", fake)

    assert tree._alive(os.getpid() + 1) is True


def test_dbts_own_folder_is_checked_for_a_second_name_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain file in ``target`` is fine, and one that dbt would write through to another name
    is not, though a Windows directory entry carries no link count."""
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "run.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(tree, "os", _windows_os())
    assert tree._output_problem(tmp_path, "target") is None

    os.link(tmp_path / "target" / "run.json", tmp_path / "target" / "again.json")

    assert "is a link" in str(tree._output_problem(tmp_path, "target"))


def test_a_file_with_a_second_name_is_still_found_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "one.txt").write_text("x", encoding="utf-8")
    os.link(folder / "one.txt", folder / "two.txt")
    (folder / "plain.txt").write_text("y", encoding="utf-8")
    monkeypatch.setattr(tree, "os", _windows_os())

    files, _folders, odd, _foreign, _loose = tree._tree(folder, set())

    assert sorted(odd) == ["one.txt", "two.txt"] and sorted(files) == ["plain.txt"]


def test_a_reused_folder_is_compared_by_kind_on_windows(
    one: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing in a folder reads as writable by others there, so a reused folder is not
    refused for it: the folders and files are found as they are."""
    first = one.place()
    monkeypatch.setattr(tree, "os", _windows_os())

    files, folders, odd, foreign, loose = tree._tree(first.folder, set())

    assert files and folders and odd == [] and foreign == [] and loose == []
