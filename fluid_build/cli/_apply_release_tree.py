# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a release's bundle is unpacked: ``<workspace>/.fluid/release/<manifest digest>/``.

:func:`place` is the only writer, and it writes only below that one folder:

1. it unpacks the bundle (:mod:`._apply_release_archive`) into ``<digest>.partial-<pid>-<n>``,
   a fresh folder only the owner can enter, checks the tree against the bundle's MANIFEST, and
   lays out what a run needs: ``bundle/`` (the unpacked bundle), ``project/`` (the bundle's
   contract as ``contract.fluid.yaml`` and each dbt project at its build's ``repository``),
   ``plan.json`` and ``bundle.tgz`` (the verified bytes the run reads, so the release folder can
   change without the run noticing);
2. it renames that folder to ``<digest>``. A ``<digest>`` folder that already exists is used
   only when it holds every one of those files byte for byte, and nothing else but what dbt
   writes into its own project (``target``, ``logs``); otherwise the run is refused. A folder
   is never overwritten and never merged into.

The folders are the user's own or they are refused: ``.fluid``, ``.fluid/release`` and a reused
``<digest>`` folder must not be links, must belong to the user running the command and must not
be writable by their group or by others, and nothing inside a reused folder, dbt's own output
folders included, may be a link, a device or a pipe. The owner and mode checks are POSIX only:
Python reports no owner and no real mode bits on Windows, so there a folder is checked by its
kind alone (a link, or a file where a folder belongs, is refused) and keeping other local
accounts out of the workspace is left to its access list, as in
:mod:`fluid_build.util.record_trust`.

Any failure, an interrupt or a stop signal (SIGTERM, exit 143) included, removes the partial
folder, and a run removes the partial folders of runs that no longer exist. A folder in which
nothing was written for :data:`STALE_AFTER_SECONDS` (15 minutes) goes when the process that made
it does not run on this machine; one in which nothing was written for
:data:`ABANDONED_AFTER_SECONDS` (a day) goes whatever its process id says, because that id means
nothing to a run in another container that shares the workspace: every run in a container is
process 1, and no process is looked for on Windows. A caller's check of the unpacked projects
runs before the folder is settled, so a refusal leaves no folder at all. A partial folder
removed under a run is a refusal that says to run again. Standard library only.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import posixpath
import re
import secrets
import shutil
import signal
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Set, Tuple

from fluid_build.cli import _apply_release_archive as arc
from fluid_build.cli._apply_release_archive import ArchiveRefused

#: What dbt writes into a project it runs, which a reused folder may hold. (``dbt_packages`` is
#: not here: ``dbt deps`` never runs from a release.)
_DBT_OUTPUT_DIRS = ("target", "logs")
_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")
#: The working folder of a run that has not finished: ``<hex>.partial-<pid>-<8 hex>``.
_PARTIAL = re.compile(r"[0-9a-f]{64}\.partial-([0-9]{1,10})-[0-9a-f]{8}")
#: A partial folder whose process does not run on this machine is left alone until nothing in
#: it was written for this long: the id may belong to another process namespace.
STALE_AFTER_SECONDS = 15 * 60
#: Any partial folder is removed once nothing in it was written for this long, whatever its
#: process id says: a run holds its working folder for seconds, and the id of a run in a
#: container (always 1), in another namespace or on Windows tells nothing here.
ABANDONED_AFTER_SECONDS = 24 * 60 * 60


class FolderRefused(ArchiveRefused):
    """A folder the release would be unpacked into, or reused, is not the user's own."""


@dataclass(frozen=True)
class Placed:
    """A release unpacked for one run."""

    #: ``<workspace>/.fluid/release/<hex>``.
    folder: Path
    #: The verified ``plan.json`` and ``bundle.tgz`` the run reads.
    plan: Path
    bundle: Path
    #: The dbt project of each build the bundle packs, where the build runner reads it.
    projects: Dict[str, Path]
    #: True when the folder was already there and held exactly these files.
    reused: bool
    #: The sha256 (hex) of the verified bytes of ``plan.json`` and ``bundle.tgz``: :func:`repin`
    #: reads the copies again against them, just before the run reads them.
    plan_sha256: str = ""
    bundle_sha256: str = ""


def place(
    workspace: Path,
    *,
    manifest_digest: str,
    bundle: bytes,
    plan: bytes,
    contract: Mapping[str, Any],
    scanned: arc.Scan,
    check: Optional[Callable[[Dict[str, Path]], None]] = None,
) -> Placed:
    """Unpack ``bundle`` for ``contract`` (the plan's) below ``workspace``; see the module text.

    ``manifest_digest`` is the Merkle root the release's identity pins for the bundle, and
    ``scanned`` is :func:`arc.scan` of ``bundle``. ``check`` is called with the dbt project of
    each build as laid out in the working folder, before that folder is settled; whatever it
    raises stops the run with nothing left behind. Raises :class:`ArchiveRefused`; nothing is
    left behind when it does."""
    arc.require_data_filter()
    match = _DIGEST.fullmatch(manifest_digest)
    if match is None:
        raise ArchiveRefused(f"the release names no bundle digest ({manifest_digest!r})")
    root = _release_root(Path(workspace))
    _remove_stale_partials(root)
    partial = root / f"{match.group(1)}.partial-{os.getpid()}-{secrets.token_hex(4)}"
    with _stop_cleans_up():
        os.mkdir(partial, 0o700)
        try:
            unpacked = partial / "bundle"
            os.mkdir(unpacked, 0o700)
            arc.extract(bundle, scanned, unpacked)
            files = arc.check_manifest(unpacked, manifest_digest)
            repositories = _lay_out_project(partial, unpacked, files, contract)
            _write(partial / "plan.json", plan)
            _write(partial / "bundle.tgz", bundle)
            if check is not None:
                check(_projects(partial, repositories))
            final = root / match.group(1)
            reused = _settle(partial, final, repositories)
        except BaseException as exc:
            shutil.rmtree(partial, ignore_errors=True)
            if isinstance(exc, FileNotFoundError):
                raise FolderRefused(
                    f"the working folder of this run ({partial.name}) was removed while the "
                    "release was unpacked, perhaps by another run that shares this workspace; "
                    "nothing was applied, so run it again"
                ) from None
            raise
    return Placed(
        folder=final,
        plan=final / "plan.json",
        bundle=final / "bundle.tgz",
        projects=_projects(final, repositories),
        reused=reused,
        plan_sha256=hashlib.sha256(plan).hexdigest(),
        bundle_sha256=hashlib.sha256(bundle).hexdigest(),
    )


def _projects(folder: Path, repositories: Mapping[str, str]) -> Dict[str, Path]:
    """The dbt project of each build below ``folder`` (the working folder or the settled one)."""
    return {
        build_id: (folder / "project" / repo) if repo else folder / "project"
        for build_id, repo in repositories.items()
    }


def repin(placed: Placed) -> bytes:
    """Read the ``plan.json`` and ``bundle.tgz`` copies of ``placed`` again and refuse unless
    both are the bytes that were verified. Call it right before the run reads them. Returns the
    plan's bytes, so the run can use exactly those.

    Raises :class:`ArchiveRefused` when a copy changed, is no regular file, or the folder is no
    longer the user's own."""
    _require_own_folder(placed.folder, "the unpacked release")
    try:
        data = arc.read_file(placed.plan, limit=arc.MAX_FILE_BYTES)
        packet = arc.read_file(placed.bundle, limit=arc.MAX_TOTAL_BYTES)
    except OSError as exc:  # a link (ELOOP), a file that went away
        raise ArchiveRefused(
            f"a copy in {placed.folder} cannot be read as the file that was verified "
            f"({exc.strerror or exc})"
        ) from None
    if hashlib.sha256(data).hexdigest() != placed.plan_sha256:
        raise ArchiveRefused(f"{placed.plan} is not the plan that was verified")
    if hashlib.sha256(packet).hexdigest() != placed.bundle_sha256:
        raise ArchiveRefused(f"{placed.bundle} is not the bundle that was verified")
    return data


def _euid() -> int:
    return os.geteuid() if hasattr(os, "geteuid") else -1


def _owned(info: os.stat_result) -> bool:
    """Whether the user running this owns what ``info`` describes (always, where there are no
    owners to ask)."""
    return not hasattr(os, "geteuid") or info.st_uid == _euid()


def _require_own_folder(path: Path, what: str) -> None:
    """``path`` is a folder (not a link) that the user owns and that no one else can write to."""
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise FolderRefused(f"{what} {path} cannot be read ({exc.strerror or exc})") from None
    if stat.S_ISLNK(info.st_mode):
        raise FolderRefused(
            f"{what} {path} is a link, not a folder; a release is never unpacked through one"
        )
    if not stat.S_ISDIR(info.st_mode):
        raise FolderRefused(f"{what} {path} is a file, not a folder")
    if os.name == "nt":
        # Python reports 0o777 for an ordinary folder there: the mode bits say nothing about who
        # can write, so only the kind is checked (as util/record_trust.py does)
        return
    if not _owned(info):
        raise FolderRefused(
            f"{what} {path} is not owned by the user running this, so what is in it is not "
            "trusted"
        )
    if info.st_mode & 0o022:
        raise FolderRefused(
            f"{what} {path} is writable by its group or by others, so what is in it is not "
            f"trusted; run `chmod go-w {path}` if that is not meant"
        )


def _make_folder(path: Path, mode: int) -> None:
    """Make ``path``, or leave what is there. Two first runs in one workspace both find the
    folder absent, and the one that makes it second must go on with the other's folder, which
    the caller checks as it checks any (a link, a file or another user's folder is refused)."""
    try:
        os.mkdir(path, mode)
    except FileExistsError:
        pass


def _release_root(workspace: Path) -> Path:
    """``<workspace>/.fluid/release``, made owner-only if it is new. ``.fluid`` and ``release``
    must be the user's own folders (:func:`_require_own_folder`); never a link."""
    fluid = workspace / ".fluid"
    release = fluid / "release"
    if not os.path.lexists(fluid):
        _make_folder(fluid, 0o755)  # the umask only takes bits off
    _require_own_folder(fluid, "the folder")
    if not os.path.lexists(release):
        _make_folder(release, 0o700)
    _require_own_folder(release, "the folder")
    return release


@contextlib.contextmanager
def _stop_cleans_up() -> Iterator[None]:
    """While a release is unpacked, SIGTERM (what stopping a pod sends) raises ``SystemExit(143)``
    in the main thread, so the partial folder is removed on the way out; the handler is put back
    afterwards. A second signal during the clean-up is ignored."""
    if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum: int, frame: Any) -> None:
        signal.signal(signum, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)


def _alive(pid: int) -> bool:
    """Whether a process with this id exists (a process of another user counts as alive).

    On Windows no process is probed: ``os.kill`` there ends the process for any signal but a
    console event, so one that exists would be killed by the question. A process on Windows
    counts as running, so a partial folder a run left behind there goes by
    :data:`ABANDONED_AFTER_SECONDS` alone. So does one named for process 1 or for this
    process, which are alive here whoever made the folder."""
    if pid <= 0 or pid == os.getpid() or os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


def _newest_write(folder: str, info: os.stat_result) -> float:
    """The latest modification time of ``folder`` and of everything below it (no link followed).
    A folder that cannot be read counts as written just now."""
    newest = info.st_mtime
    stack = [folder]
    try:
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    child = entry.stat(follow_symlinks=False)
                    newest = max(newest, child.st_mtime)
                    if stat.S_ISDIR(child.st_mode):
                        stack.append(entry.path)
    except OSError:
        return time.time()
    return newest


def _remove_stale_partials(root: Path) -> None:
    """Remove the ``<digest>.partial-<pid>-<hex>`` folders of runs that are gone (killed with
    no chance to clean up). Only a real folder the user owns, only by that exact name, and only
    one in which nothing was written for :data:`STALE_AFTER_SECONDS` when its process does not
    exist on this machine, or for :data:`ABANDONED_AFTER_SECONDS` whatever its process id says;
    anything it cannot remove stays."""
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        found = _PARTIAL.fullmatch(entry.name)
        if found is None:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if not (stat.S_ISDIR(info.st_mode) and _owned(info)):
                continue
            limit = ABANDONED_AFTER_SECONDS if _alive(int(found.group(1))) else STALE_AFTER_SECONDS
            if time.time() - _newest_write(entry.path, info) <= limit:
                continue
            shutil.rmtree(entry.path)
        except OSError:
            continue


def _write(path: Path, data: bytes) -> None:
    """A new file, owner-only; never over a file and never through a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _repository(build_id: str, build: Mapping[str, Any]) -> str:
    """The folder of ``project/`` the build's dbt project goes in (``""`` is ``project/`` itself).

    The build's ``repository`` made relative to a contract that sits at ``project/``; one that
    names a place outside it is refused."""
    repository = build.get("repository", "./")
    if (
        not isinstance(repository, str)
        or not repository
        or "{{" in repository
        or "{%" in repository
        or "\\" in repository
        or "\x00" in repository
        or repository.startswith(("/", "~"))
    ):
        raise ArchiveRefused(
            f"build {build_id!r} names repository {repository!r}, which is not a relative "
            "folder the release can place its dbt project in"
        )
    normal = posixpath.normpath(repository)
    if normal == ".." or normal.startswith("../"):
        raise ArchiveRefused(
            f"build {build_id!r} names repository {repository!r}, which leaves the folder its "
            "contract sits in; a release places a dbt project only below it"
        )
    return "" if normal == "." else normal


def _lay_out_project(
    partial: Path, unpacked: Path, files: Mapping[str, str], contract: Mapping[str, Any]
) -> Dict[str, str]:
    """Write ``partial/project``; returns ``{build id: its dbt project's folder in project/}``."""
    project = partial / "project"
    os.mkdir(project, 0o700)
    for name in ("contract.resolved.yaml", "contract.resolved.json"):
        if name in files:
            _write(project / "contract.fluid.yaml", arc.read_file(unpacked / name))
            break
    else:
        raise ArchiveRefused("the bundle holds no contract.resolved.yaml or contract.resolved.json")
    builds: Dict[str, Mapping[str, Any]] = {
        b["id"]: b
        for b in contract.get("builds") or []
        if isinstance(b, Mapping) and isinstance(b.get("id"), str)
    }
    from fluid_build.build_runners.base import is_dbt_build

    #: folded target name -> (digest, who placed it, how it is spelled). Names are folded as the
    #: bundle's own member names are (case and Unicode form), so two spellings of one file on a
    #: file system that treats them alike are a refusal, never a silent keep of the first.
    placed: Dict[str, Tuple[str, str, str]] = {
        arc._fold("contract.fluid.yaml"): ("", "the contract", "contract.fluid.yaml")
    }
    repositories: Dict[str, str] = {}
    sources: Dict[str, Path] = {}
    for build_id, tree in sorted(arc.dbt_trees(files).items()):
        build = builds.get(build_id)
        if build is None or not is_dbt_build(dict(build)):
            raise ArchiveRefused(
                f"the bundle packs a dbt project for build {build_id!r}, which is not a dbt "
                "build of the plan's contract"
            )
        repo = _repository(build_id, build)
        repositories[build_id] = repo
        for rel, digest in sorted(tree.items()):
            target = posixpath.join(repo, rel) if repo else rel
            earlier = placed.get(arc._fold(target))
            if earlier is not None:
                _check_shared(earlier, build_id, target, rel, repo, digest)
            placed[arc._fold(target)] = (digest, build_id, target)
            sources[target] = unpacked / f"{arc.DBT_PREFIX}{build_id}/{rel}"
    _check_no_file_is_a_folder(placed)
    for target in sorted(sources):
        destination = project / target
        os.makedirs(destination.parent, mode=0o700, exist_ok=True)
        if not destination.exists():
            _write(destination, arc.read_file(sources[target]))
    arc.owner_only(project)
    return repositories


def _check_shared(
    earlier: Tuple[str, str, str],
    build_id: str,
    target: str,
    rel: str,
    repo: str,
    digest: str,
) -> None:
    """A second build places a file at a name that, folded, is taken: the same spelling and the
    same bytes is one shared project; any other is refused."""
    first_digest, first_build, spelled = earlier
    if first_build == "the contract":
        if spelled == target and digest == first_digest:
            return
        raise ArchiveRefused(f"build {build_id!r} places {rel!r} where the contract file goes")
    if spelled != target:
        raise ArchiveRefused(
            f"builds {first_build!r} and {build_id!r} place dbt files at {ascii(spelled)} and "
            f"{ascii(target)}, which differ only by letter case or Unicode form and are one file "
            "on some file systems; give both builds' repository the same folder, spelled one way"
        )
    if first_digest != digest:
        raise ArchiveRefused(
            f"builds {first_build!r} and {build_id!r} share the dbt folder "
            f"{repo or './'!r} and their projects differ at {rel!r}"
        )


def _check_no_file_is_a_folder(placed: Mapping[str, Tuple[str, str, str]]) -> None:
    for _, _, target in placed.values():
        parts = target.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            if arc._fold(parent) in placed:
                raise ArchiveRefused(
                    f"the dbt projects place {target!r} below {parent!r}, which is a file in "
                    "another project"
                )


def _settle(partial: Path, final: Path, repositories: Mapping[str, str]) -> bool:
    """Rename ``partial`` to ``final``, or accept the ``final`` that is already the same files.
    Returns True for the second. Raises :class:`ArchiveRefused` for a ``final`` that differs and
    :class:`FolderRefused` for one that is not the user's own."""
    if not os.path.lexists(final):
        try:
            os.rename(partial, final)
            return False
        except OSError:
            if not os.path.lexists(final):
                raise
    tolerated = {
        f"project/{repo}/{name}".replace("//", "/") if repo else f"project/{name}"
        for repo in repositories.values()
        for name in _DBT_OUTPUT_DIRS
    }
    problem = _difference(partial, final, tolerated)
    if problem is not None:
        raise ArchiveRefused(
            f"{final} already exists and is not this release's bundle: {problem}. It is never "
            "overwritten or merged into; move it away and run again"
            + _moved_output_hint(partial, repositories)
        )
    shutil.rmtree(partial)
    return True


_MOVED_OUTPUT = re.compile(rb"^(target-path|log-path)[ \t]*:", re.MULTILINE)


def _moved_output_hint(partial: Path, repositories: Mapping[str, str]) -> str:
    """What to do when a project names its own ``target-path`` or ``log-path``: dbt then writes
    outside the two folders a reused release folder allows, so the second run is refused."""
    for repo in sorted(set(repositories.values())):
        config = partial / "project" / repo / "dbt_project.yml"
        try:
            text = arc.read_file(config, limit=arc.MAX_FILE_BYTES)
        except OSError:
            continue
        if _MOVED_OUTPUT.search(text):
            return (
                ". The dbt_project.yml of this release sets target-path or log-path; a project "
                "applied from a release may not move dbt's output folders (they stay target and "
                "logs), so remove the setting and seal the release again"
            )
    return ""


def _digest(path: Path) -> str:
    return hashlib.sha256(arc.read_file(path, limit=arc.MAX_FILE_BYTES)).hexdigest()


def _entry_info(entry: "os.DirEntry[str]") -> os.stat_result:
    """``entry``'s own status, a link not followed. A Windows directory entry leaves the link
    count (and the inode and device) at zero, so a regular file's is read from the file."""
    info = entry.stat(follow_symlinks=False)
    if os.name == "nt" and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
        return os.lstat(entry.path)
    return info


def _tree(
    root: Path, skip: Set[str]
) -> Tuple[Dict[str, Path], Set[str], List[str], List[str], List[str]]:
    """``(files, folders, odd, foreign, loose)`` below ``root`` (relative names). ``skip`` names
    folders that are listed but not entered; ``odd`` holds anything that is no file or folder,
    a link, or a file that has another name elsewhere; ``foreign`` what the user does not own; ``loose`` the files and folders (the
    skipped ones aside) that their group or others can write to."""
    files: Dict[str, Path] = {}
    folders: Set[str] = set()
    odd: List[str] = []
    foreign: List[str] = []
    loose: List[str] = []
    modes_tell = (
        os.name != "nt"
    )  # on Windows a folder reads 0o777 and a file 0o666: no bits to read
    stack = [(root, "")]
    while stack:
        folder, prefix = stack.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                rel = f"{prefix}{entry.name}"
                info = _entry_info(entry)
                mode = info.st_mode
                if not _owned(info):
                    foreign.append(rel)
                if stat.S_ISDIR(mode):
                    folders.add(rel)
                    if rel not in skip:
                        if modes_tell and mode & 0o022:
                            loose.append(rel)
                        stack.append((Path(entry.path), rel + "/"))
                elif stat.S_ISREG(mode) and info.st_nlink == 1:
                    files[rel] = Path(entry.path)
                    if modes_tell and mode & 0o022:
                        loose.append(rel)
                else:  # a device, a pipe, a link, or a file that has another name elsewhere
                    odd.append(rel)
    return files, folders, odd, foreign, loose


def _output_problem(root: Path, rel: str) -> Optional[str]:
    """Why dbt's own output folder ``rel`` (``root`` is the folder it sits in) cannot stay: a
    link, a device or a pipe anywhere in it, a file with a second name elsewhere (dbt would write
    through it), or an entry the user does not own. Its files are not compared (dbt writes
    them), and their modes are dbt's."""
    stack = [(root / rel, rel)]
    while stack:
        folder, name = stack.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    shown = f"{name}/{entry.name}"
                    info = _entry_info(entry)
                    if stat.S_ISDIR(info.st_mode):
                        stack.append((Path(entry.path), shown))
                    elif not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                        return f"{shown!r} is a link, a device or a pipe"
                    if not _owned(info):
                        return f"{shown!r} is not owned by the user running this"
        except OSError as exc:
            return f"{name!r} cannot be read ({exc.strerror or exc})"
    return None


def _difference(fresh: Path, existing: Path, tolerated: Set[str]) -> Optional[str]:
    """What keeps ``existing`` from being the files of ``fresh``, or ``None``. Raises
    :class:`FolderRefused` when ``existing`` is not the user's own, or holds anything that is
    not (the user's own files and folders that nobody else can write to, and links nowhere)."""
    if stat.S_ISLNK(os.lstat(existing).st_mode) or not existing.is_dir():
        return "it is not a folder"
    _require_own_folder(existing, "the folder")
    try:
        want_files, want_dirs, *_ = _tree(fresh, set())
        have_files, have_dirs, odd, foreign, loose = _tree(existing, tolerated)
    except OSError as exc:
        return f"it cannot be read ({exc.strerror or exc})"
    if odd:
        return f"{odd[0]!r} is a link, a device or a pipe"
    if foreign:
        raise FolderRefused(
            f"{existing} holds {sorted(foreign)[0]!r}, which is not owned by the user running "
            "this, so the folder is not trusted"
        )
    if loose:
        raise FolderRefused(
            f"{existing} holds {sorted(loose)[0]!r}, which is writable by its group or by "
            "others, so the folder is not trusted"
        )
    for name in sorted(have_files):
        if name not in want_files:
            return f"it holds {name!r}, which the bundle does not"
    for name in sorted(have_dirs - want_dirs):
        if not any(name == t or name.startswith(t + "/") for t in tolerated):
            return f"it holds the folder {name!r}, which the bundle does not"
    for name in sorted(tolerated & have_dirs):
        problem = _output_problem(existing, name)
        if problem is not None:
            return problem
    for name in sorted(want_files):
        if name not in have_files:
            return f"it lacks {name!r}"
        if _digest(want_files[name]) != _digest(have_files[name]):
            return f"{name!r} differs"
    return None
