# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where OpenTofu keeps its data directory for a forge workdir.

OpenTofu writes ``.terraform`` (the installed providers, the recorded backend) into the
directory it runs in, unless ``TF_DATA_DIR`` names another one (opentofu.org/docs/cli/config/
environment-variables: "the path given in ``TF_DATA_DIR`` will be used instead if non-empty", and it
must be the same for every command, starting with ``tofu init``). A forge workdir is
``.fluid/iac/<provider>/<contract>/<environment>``, inside the project. With a shared plugin
cache (``TF_PLUGIN_CACHE_DIR``) OpenTofu fills ``.terraform/providers`` with directory links that
lead out of the project, and the local DuckDB link walk refuses a folder that holds one.

So when the operator has not set ``TF_DATA_DIR``, forge sets it for every ``tofu`` it runs, to
``<user cache>/fluid/tofu-data/<short sha256 of the workdir's real path>``: the same workdir always
maps to the same directory, nothing is left inside the project, and ``tofu init`` (which every
plan and apply runs first, :func:`fluid_build.cli._apply_opentofu_engine._open_engine`) rebuilds
what a fresh machine lacks. An operator's own setting is used as it is. Terragrunt keeps the same
split, a per-unit working directory with its provider links outside the project
(docs.terragrunt.com, "terragrunt-cache"); the cache root is the one the other forge caches use
(``$XDG_CACHE_HOME`` or ``~/.cache``, then ``fluid/``). Where no cache can be made (no home
directory, a read-only one: a container run as an arbitrary user with ``HOME=/``) the directory
goes under the system temp folder instead, ``<temp>/fluid-tofu-data-<user>/<short sha256>``, which is
still outside the project.

This module is the one place that decides. Every reader of the recorded backend
(:func:`fluid_build.iac.state_migration.recorded_backend`) and every command printed for a user to
run by hand goes through it, so none of them looks at ``<workdir>/.terraform`` by itself.

**Upgrade.** A workdir an older release initialised holds its record at
``<workdir>/.terraform/terraform.tfstate``. :func:`import_old_record` copies that one file into the
new directory before the first ``init``, so OpenTofu sees the backend it recorded and the run
decides as the last one would have (``-reconfigure`` for a changed lock flag, no surprise state move).
After a ``tofu init`` in the new directory succeeds, :func:`remove_old_data_dir` removes the old
``.terraform`` from forge's own workdirs (under ``.fluid/iac``), and its provider links go with it.
The record outlives the workspace: a data directory is keyed by the workdir's path alone, so wiping
the workspace does not reset it, and a later run at that path against another backend gets tofu's
own "Backend configuration changed" (:func:`reset_hint` says where to delete it).

**Clean-up.** A directory whose workdir was deleted from a temporary folder is removed after 7 days
(:mod:`fluid_build.iac.data_dir_cleanup`, which reads the note :func:`ensure` leaves in each).

**Scratch directories** (the ``-migrate-state`` copy, the state probes) are temporary and removed
whole, so each keeps its data inside itself (:func:`scratch_env`) rather than leave one cache
directory per run behind.
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
import os
import shlex
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Dict, Mapping, Optional, Union

from fluid_build.paths import xdg_cache_home

#: OpenTofu's name for it.
ENV_NAME = "TF_DATA_DIR"

#: The record of the backend ``tofu init`` last made, inside a data directory.
RECORD_NAME = "terraform.tfstate"

#: A record is a few hundred bytes; a larger file is not one.
_MAX_RECORD_BYTES = 1_000_000

_HASH_CHARS = 16

PathLike = Union[str, "os.PathLike[str]"]


class DataDirError(RuntimeError):
    """The directory forge chose for OpenTofu's data cannot be used."""


def _operator_choice(env: Mapping[str, str]) -> Optional[str]:
    value = env.get(ENV_NAME)
    return value if value else None


def forge_chose(env: Mapping[str, str]) -> bool:
    """True when ``env`` leaves the data directory to forge (no non-empty ``TF_DATA_DIR``)."""
    return _operator_choice(env) is None


def _user() -> str:
    if hasattr(os, "getuid"):
        return str(os.getuid())
    try:
        return getpass.getuser()
    except Exception:  # no account name to read (a bare container): one folder per machine
        return "user"


def _can_make(path: Path) -> bool:
    """True when ``path`` exists or its nearest existing parent lets this process make it."""
    probe = path
    while not os.path.lexists(probe):
        if probe.parent == probe:
            return False
        probe = probe.parent
    return os.access(probe, os.W_OK | os.X_OK)


def _base(env: Mapping[str, str]) -> Path:
    """The folder that holds one data directory per workdir: in the user cache when one can be made
    there, else under the system temp folder (still outside the project)."""
    root = xdg_cache_home(env)
    if root is not None:
        base = root / "fluid" / "tofu-data"
        if _can_make(base):
            return base
    return Path(tempfile.gettempdir()) / f"fluid-tofu-data-{_user()}"


def name_for(real: str) -> str:
    """The name of the data directory of the workdir whose real path is ``real``."""
    text = os.path.normcase(real)
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:_HASH_CHARS]


def _key(workdir: PathLike) -> str:
    return name_for(os.path.realpath(os.fspath(workdir)))


def data_dir_for(workdir: PathLike, env: Mapping[str, str]) -> Path:
    """The data directory ``tofu`` uses in ``workdir`` when run with ``env``. Makes nothing."""
    theirs = _operator_choice(env)
    if theirs is not None:
        # ``tofu`` runs in the workdir, so a relative setting is relative to it, never to forge's
        # own working directory (OpenTofu reads ``TF_DATA_DIR`` from its own cwd).
        return Path(os.path.join(os.fspath(workdir), theirs))
    return _base(env) / _key(workdir)


def _check_private(path: Path) -> None:
    """Refuse ``path`` unless it is a real directory this user owns that others cannot write to."""
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise DataDirError(
            f"cannot use OpenTofu's data directory {path}: {exc.strerror or exc}. "
            "Set TF_DATA_DIR to a directory you can write to."
        ) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DataDirError(
            f"{path} is a link or not a directory; remove it, or set TF_DATA_DIR to your own."
        )
    if os.name == "posix":
        if info.st_uid != os.getuid():
            raise DataDirError(f"{path} belongs to another user; remove it.")
        if info.st_mode & 0o022:
            raise DataDirError(
                f"{path} is writable by others, and it holds programs tofu runs; "
                "run `chmod 700` on it, or remove it."
            )


def ensure(workdir: PathLike, env: Mapping[str, str]) -> Path:
    """:func:`data_dir_for`, made (owner-only) and checked when forge chose it.

    Refused: a link in its place, a directory another user owns, one others can write to, for the
    directory and for the folder that holds it. The directory holds provider executables ``tofu``
    will run, so a planted one is the point of the check; the run stops rather than fall back to
    ``<workdir>/.terraform``.
    """
    chosen = data_dir_for(workdir, env)
    if not forge_chose(env):
        return chosen
    try:
        chosen.parent.parent.mkdir(parents=True, exist_ok=True)
        for made in (chosen.parent, chosen):
            with contextlib.suppress(FileExistsError):
                os.mkdir(made, 0o700)
    except OSError as exc:
        raise DataDirError(
            f"cannot make OpenTofu's data directory {chosen}: {exc.strerror or exc}. "
            "Set TF_DATA_DIR to a directory you can write to."
        ) from None
    _check_private(chosen.parent)
    _check_private(chosen)
    from fluid_build.iac.data_dir_cleanup import note_use

    note_use(chosen, workdir)
    return chosen


def reset_hint(workdir: PathLike, env: Mapping[str, str]) -> str:
    """One sentence for a failed ``init`` that says where forge keeps this workdir's OpenTofu data,
    so a user who wiped the workspace knows what still holds the old backend record. Empty when the
    operator named the directory."""
    if not forge_chose(env):
        return ""
    try:
        chosen = data_dir_for(workdir, env)
    except DataDirError:
        return ""
    return (
        f"forge keeps this workdir's OpenTofu data (providers and the recorded backend) in {chosen}, "
        "which a wiped workspace does not clear: delete that folder to start from a clean init."
    )


def env_for(workdir: PathLike, env: Mapping[str, str]) -> Dict[str, str]:
    """A copy of ``env`` for ``tofu`` in ``workdir``: forge's data directory when the operator
    set none (made and checked), the operator's own otherwise."""
    result = dict(env)
    if forge_chose(env):
        result[ENV_NAME] = str(ensure(workdir, env))
    return result


def scratch_env(env: Mapping[str, str], scratch: PathLike) -> Dict[str, str]:
    """``env`` for ``tofu`` in a temporary directory that is deleted whole: its data goes in
    ``<scratch>/.terraform``, whatever the operator set. A scratch run shares nothing with the
    apply's own directory (an operator's ``TF_DATA_DIR`` would otherwise be overwritten by it)."""
    result = dict(env)
    result[ENV_NAME] = str(Path(scratch) / ".terraform")
    return result


def old_record_path(workdir: PathLike) -> Path:
    """Where releases before this one left the backend record: inside the workdir."""
    return Path(workdir) / ".terraform" / RECORD_NAME


def read_record_text(path: Path) -> Optional[str]:
    """``path``'s text when it is a small regular file (not a link), else ``None``."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECORD_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def record_text(workdir: PathLike, env: Mapping[str, str]) -> Optional[str]:
    """The backend record for ``workdir``: the data directory's, else (when forge chose the
    directory) the one an older release left in the workdir. ``None`` when neither exists."""
    text = read_record_text(data_dir_for(workdir, env) / RECORD_NAME)
    if text is None and forge_chose(env):
        text = read_record_text(old_record_path(workdir))
    return text


def _put_once(target: Path, text: str, like: Optional[Path] = None) -> bool:
    """Write ``text`` to ``target`` only if it does not exist, whole or not at all: a temporary file
    in the same folder, then a hard link (which fails when ``target`` exists). ``True`` when written.
    """
    try:
        descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".import-")
    except OSError:
        return False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        if like is not None:
            with contextlib.suppress(OSError):
                shutil.copymode(like, temporary)
        os.link(temporary, target)
        return True
    except OSError:  # it exists already (a run that came first), or the folder cannot link
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def import_old_record(workdir: PathLike, env: Mapping[str, str]) -> bool:
    """Copy what an older release's ``.terraform`` recorded into the data directory, once.

    The backend record (``terraform.tfstate``) and the workspace choice (``environment``), each only
    when the new directory does not hold one yet and the old one is a small regular file (not a
    link). The old files stay. Only for a directory forge chose. ``True`` when the record was copied.
    """
    if not forge_chose(env):
        return False
    old = old_record_path(workdir).parent
    wanted = {name: read_record_text(old / name) for name in (RECORD_NAME, *_COMPANIONS)}
    if all(text is None for text in wanted.values()):
        return False
    target_dir = ensure(workdir, env)
    copied = False
    for name, text in wanted.items():
        if text is None or (target_dir / name).exists():
            continue
        if _put_once(target_dir / name, text, like=old / name) and name == RECORD_NAME:
            copied = True
    return copied


#: Files of an old ``.terraform`` besides the record that carry a choice, not a download.
_COMPANIONS = ("environment",)


def _under_forge_workdirs(workdir: PathLike) -> bool:
    """True when ``workdir`` is below a ``.fluid/iac`` folder: a directory forge itself makes
    (``.fluid/iac/<provider>/<contract>[/<env>]``), as opposed to one a user named."""
    parts = Path(os.path.realpath(os.fspath(workdir))).parts
    return any(a == ".fluid" and b == "iac" for a, b in zip(parts, parts[1:], strict=False))


def remove_old_data_dir(workdir: PathLike, env: Mapping[str, str]) -> bool:
    """Remove the ``.terraform`` an older release left in one of forge's own workdirs.

    Called after a ``tofu init`` in the new data directory succeeded. It holds installed providers
    (links, with a shared plugin cache, that the DuckDB link walk refuses) and the backend record,
    which :func:`import_old_record` has copied. Only when forge chose the directory, the workdir is
    under ``.fluid/iac``, the folder is a real directory (not a link), and a record it held is now
    in the new directory. Nothing a link inside it leads to is touched: ``shutil.rmtree`` unlinks a
    link and never enters it. ``True`` when it was removed; a failure is ignored (the next run
    tries again).
    """
    if not forge_chose(env) or not _under_forge_workdirs(workdir):
        return False
    old = old_record_path(workdir).parent
    try:
        info = os.lstat(old)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    chosen = data_dir_for(workdir, env)
    # Everything the old folder holds that the new one keeps must be there first.
    for name in (RECORD_NAME, *_COMPANIONS):
        if read_record_text(old / name) is not None and not (chosen / name).is_file():
            return False
    try:
        shutil.rmtree(old)
    except OSError:
        return False
    return True


def data_dir_setting(workdir: PathLike, env: Mapping[str, str]) -> str:
    """``TF_DATA_DIR=<path>`` as a word for a hint, when forge chose the directory; else ``""``."""
    if not forge_chose(env):
        return ""
    try:
        chosen = data_dir_for(workdir, env)
    except DataDirError:
        return ""
    return f"{ENV_NAME}={shlex.quote(str(chosen))}"


def hand_run_prefix(workdir: PathLike, env: Mapping[str, str]) -> str:
    """What to put before a ``tofu`` command printed for the user to run by hand, so it reads the
    directory forge's own runs use. Empty when the operator's ``TF_DATA_DIR`` is already in play
    (they run it in their own shell) or no directory can be chosen."""
    if not forge_chose(env):
        return ""
    try:
        chosen = data_dir_for(workdir, env)
    except DataDirError:
        return ""
    if os.name == "nt":
        return f'set "{ENV_NAME}={chosen}" && '
    return f"{ENV_NAME}={shlex.quote(str(chosen))} "


def hand_command(workdir: PathLike, env: Optional[Mapping[str, str]] = None) -> str:
    """``tofu -chdir=<workdir>``, with :func:`hand_run_prefix` before it, for a hint that tells the
    user to run ``tofu`` themselves in ``workdir``. ``env`` defaults to this process's."""
    return (
        hand_run_prefix(workdir, os.environ if env is None else env)
        + f"tofu -chdir={shlex.quote(os.fspath(workdir))}"
    )
