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
(``$XDG_CACHE_HOME`` or ``~/.cache``, then ``fluid/``).

This module is the one place that decides. Every reader of the recorded backend
(:func:`fluid_build.iac.state_migration.recorded_backend`) and every command printed for a user to
run by hand goes through it, so none of them looks at ``<workdir>/.terraform`` by itself.

**Upgrade.** A workdir an older release initialised holds its record at
``<workdir>/.terraform/terraform.tfstate``. :func:`import_old_record` copies that one file into the
new directory before the first ``init``, so OpenTofu sees the backend it recorded and the run
decides as the last one would have (``-reconfigure`` for a changed lock flag, no surprise state move).
The old ``.terraform`` is left where it is: delete it once, and its provider links go with it.

**Scratch directories** (the ``-migrate-state`` copy, the state probes) are temporary and removed
whole, so each keeps its data inside itself (:func:`scratch_env`) rather than leave one cache
directory per run behind.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shlex
import shutil
import stat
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


def _cache_root(env: Mapping[str, str]) -> Path:
    root = xdg_cache_home(env)
    if root is None:
        raise DataDirError(
            "forge keeps OpenTofu's data outside the project, and there is no user cache to put it in "
            "(no home directory, no absolute XDG_CACHE_HOME). Set TF_DATA_DIR to a directory "
            "of your own, or set HOME or XDG_CACHE_HOME."
        )
    return root


def _key(workdir: PathLike) -> str:
    real = os.path.normcase(os.path.realpath(os.fspath(workdir)))
    return hashlib.sha256(real.encode("utf-8", "surrogateescape")).hexdigest()[:_HASH_CHARS]


def data_dir_for(workdir: PathLike, env: Mapping[str, str]) -> Path:
    """The data directory ``tofu`` uses in ``workdir`` when run with ``env``. Makes nothing."""
    theirs = _operator_choice(env)
    if theirs is not None:
        # ``tofu`` runs in the workdir, so a relative setting is relative to it, never to forge's
        # own working directory (OpenTofu reads ``TF_DATA_DIR`` from its own cwd).
        return Path(os.path.join(os.fspath(workdir), theirs))
    return _cache_root(env) / "fluid" / "tofu-data" / _key(workdir)


def ensure(workdir: PathLike, env: Mapping[str, str]) -> Path:
    """:func:`data_dir_for`, made (owner-only) and checked when forge chose it.

    Refused: a link in its place, a directory another user owns, one others can write to. The
    directory holds provider executables ``tofu`` will run, so a planted one is the point of
    the check; the run stops rather than fall back to ``<workdir>/.terraform``.
    """
    chosen = data_dir_for(workdir, env)
    if not forge_chose(env):
        return chosen
    try:
        chosen.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            os.mkdir(chosen, 0o700)
        info = os.lstat(chosen)
    except OSError as exc:
        raise DataDirError(
            f"cannot make OpenTofu's data directory {chosen}: {exc.strerror or exc}. "
            "Set TF_DATA_DIR to a directory you can write to."
        ) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DataDirError(
            f"{chosen} is a link or not a directory; remove it, or set TF_DATA_DIR to your own."
        )
    if os.name == "posix":
        if info.st_uid != os.getuid():
            raise DataDirError(f"{chosen} belongs to another user; remove it.")
        if info.st_mode & 0o022:
            raise DataDirError(
                f"{chosen} is writable by others, and it holds programs tofu runs; "
                "run `chmod 700` on it, or remove it."
            )
    return chosen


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


def import_old_record(workdir: PathLike, env: Mapping[str, str]) -> bool:
    """Copy an older release's backend record into the data directory, once.

    Only for a directory forge chose, and only when the new directory holds no record yet and
    the old one is a small regular file (not a link). The workspace choice
    (``.terraform/environment``) comes with it. The old files stay. ``True`` when the record was
    copied.
    """
    if not forge_chose(env):
        return False
    old = old_record_path(workdir)
    text = read_record_text(old)
    if text is None:
        return False
    target_dir = ensure(workdir, env)
    target = target_dir / RECORD_NAME
    if target.exists():
        return False
    try:
        # ``x``: never over a record that appeared meanwhile; the old file keeps its own mode.
        with open(target, "x", encoding="utf-8") as handle:
            handle.write(text)
        shutil.copymode(old, target)
    except OSError:
        return False
    for name in _COMPANIONS:
        companion = read_record_text(old.parent / name)
        if companion is None or (target_dir / name).exists():
            continue
        with contextlib.suppress(OSError):  # the workspace falls back to ``default``
            with open(target_dir / name, "x", encoding="utf-8") as handle:
                handle.write(companion)
    return True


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
    if (
        read_record_text(old / RECORD_NAME) is not None
        and not (data_dir_for(workdir, env) / RECORD_NAME).is_file()
    ):
        return False
    try:
        shutil.rmtree(old)
    except OSError:
        return False
    return True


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
