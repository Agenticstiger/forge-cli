# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A private, per-user directory for the programs JAX compiles during a privacy selection.

AIM and MST run on JAX (through OpenDP and mbi), and XLA compiling their programs takes about
half of a selection's time. JAX can keep what it compiled on disk and skip the compile on a later
run (https://docs.jax.dev/en/latest/persistent_compilation_cache.html, Apache-2.0). This module
turns that on for the selection, under the rules that page states or implies:

* **The cache is trusted code.** A program read from it runs in this process, so anyone who can
  write to the directory can run code as the user. The directory is the user's own, mode 0700,
  and not a symlink (checked on the open directory), and every parent of it is owned by the user
  or root and is not writable by group or others (a root-owned sticky directory such as /tmp
  excepted), so nobody can swap the directory for theirs while JAX runs. Any other state, a
  platform where that cannot be checked and a run as root included, turns the cache off.
* **Small compiles count.** JAX writes only compiles slower than a threshold, 1 s by default, and
  a selection's programs are many and short, so the threshold goes to 0 unless the user set one.
* **The directory does not grow without end.** JAX evicts only under a size cap, which needs the
  ``filelock`` package, so an entry untouched for :data:`MAX_AGE_DAYS` days is removed instead.

A directory JAX already has (``JAX_COMPILATION_CACHE_DIR``, or one set on ``jax.config``) is kept when it passes
the same checks, and otherwise replaced by forge's own, or the cache goes off. ``FLUID_JAX_CACHE_DIR`` names another
directory (an absolute path, held to the same rules) and ``FLUID_JAX_CACHE=off`` turns the cache
off. The setting is process-wide: any JAX program that runs after it in the same process is cached
too, and the cache holds the selection's differentially private measurements, never raw values.
Nothing here raises: a cache that cannot be set up costs the compile it would have saved.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import time
from typing import Any, Mapping, Optional

__all__ = ["CACHE_DIR_ENV", "CACHE_SWITCH_ENV", "MAX_AGE_DAYS", "configure", "default_directory"]

_log = logging.getLogger(__name__)

#: The directory to use in place of the default (an absolute path).
CACHE_DIR_ENV = "FLUID_JAX_CACHE_DIR"
#: ``off`` (or ``0``, ``false``, ``no``) turns the cache off.
CACHE_SWITCH_ENV = "FLUID_JAX_CACHE"
#: JAX's own variable; when it is set, JAX decides.
_JAX_DIR_ENV = "JAX_COMPILATION_CACHE_DIR"
_JAX_THRESHOLD_ENV = "JAX_PERSISTENT_CACHE_MIN_COMPILE_TIME_SECS"
#: An entry not written or read for this long is removed when the cache is set up.
MAX_AGE_DAYS = 30

#: The names JAX gives its entries: ``<program>-<sha256 of its key>-cache`` and ``-atime``.
_ENTRY_NAME = re.compile(r".+-[0-9a-f]{64}-(?:cache|atime)")
_OFF = ("off", "0", "false", "no")


def default_directory(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """``$XDG_CACHE_HOME/fluid/jax``, else ``~/.cache/fluid/jax``; ``None`` without a home."""
    env = os.environ if environ is None else environ
    base = env.get("XDG_CACHE_HOME")
    if not base or not os.path.isabs(base):
        home = os.path.expanduser("~")
        if not home or home == "~" or not os.path.isabs(home):
            return None
        base = os.path.join(home, ".cache")
    return os.path.join(base, "fluid", "jax")


def _refusal(path: str) -> Optional[str]:
    """Why ``path`` cannot hold a trusted cache, or ``None`` after creating and checking it."""
    if os.name != "posix":
        return "this platform cannot check that a directory is private to the user"
    if os.getuid() == 0:  # before any directory is made: sudo must not leave root-owned ones
        return "a run as root would trust a directory under a user's home"
    if not os.path.isabs(path):
        return "the directory is not an absolute path"
    missing = []
    probe = path
    while probe and not os.path.lexists(probe):
        missing.append(probe)
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    for directory in reversed(missing):  # each new level private, whatever the umask
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:  # a second first run made it; the checks below decide
            pass
    parent = os.path.dirname(path)
    while True:
        info = os.stat(parent)
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid not in (0, os.getuid()) or (
            stat.S_IMODE(info.st_mode) & 0o022 and not sticky_root
        ):
            return f"a parent directory ({parent}) can be changed by another user"
        up = os.path.dirname(parent)
        if up == parent:
            break
        parent = up
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        return f"the directory cannot be opened without following a link ({error.strerror})"
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISDIR(info.st_mode):
        return "the path is not a directory"
    if info.st_uid != os.getuid():
        return "the directory belongs to another user"
    if stat.S_IMODE(info.st_mode) != 0o700:
        return f"the directory is mode {stat.S_IMODE(info.st_mode):04o}, not 0700"
    return None


def _prune(path: str, now: float, max_age_days: int = MAX_AGE_DAYS) -> None:
    """Remove the JAX entries (``<program>-<sha256>-cache`` and ``-atime``) in ``path`` last touched more than ``max_age_days`` ago."""
    cutoff = now - max_age_days * 86400
    try:
        entries = list(os.scandir(path))
    except OSError:
        return
    for entry in entries:
        try:
            if not _ENTRY_NAME.fullmatch(entry.name):  # a file JAX did not write is not ours
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            info = entry.stat(follow_symlinks=False)
            if max(info.st_mtime, info.st_atime) < cutoff:
                os.unlink(entry.path)
        except OSError:  # gone already, or not ours to remove: the cache is best effort
            continue


def configure() -> Optional[str]:
    """Point JAX's compilation cache at a private per-user directory; return it, else ``None``.

    Call it before the first JAX compile of a selection. ``None`` means forge set nothing: the
    cache is off, or JAX's own configuration governs, or the directory failed its checks (the
    reason is logged at WARNING). It never raises.
    """
    environ = os.environ
    if str(environ.get(CACHE_SWITCH_ENV, "")).strip().lower() in _OFF:
        return None
    path = environ.get(CACHE_DIR_ENV) or default_directory(environ)
    if not path:
        _log.warning("the JAX compile cache is off: there is no home directory to keep it in")
        return None
    path = os.path.expanduser(path)
    try:
        import jax as _jax  # the selection imports it next; this loads no more than that does

        jax: Any = _jax
        chosen = getattr(jax.config, "jax_compilation_cache_dir", None)  # JAX's env var or the app
        if chosen:
            problem = _refusal(str(chosen))
            if problem is None:
                return None  # their directory passes the same checks as ours: it stays
            _log.warning("ignoring JAX's own cache directory: %s (%s)", problem, chosen)
        reason = _refusal(path)
        if reason is not None:
            _log.warning("the JAX compile cache is off: %s (%s)", reason, path)
            if chosen:
                jax.config.update("jax_compilation_cache_dir", None)  # theirs failed too: off
            return None
        _prune(path, time.time())
        jax.config.update("jax_compilation_cache_dir", path)
        if not environ.get(_JAX_THRESHOLD_ENV) and (
            getattr(jax.config, "jax_persistent_cache_min_compile_time_secs", 1.0) == 1.0
        ):  # JAX's default: a threshold the user set stays
            jax.config.update("jax_persistent_cache_min_compile_time_secs", 0.0)
    except ImportError:
        return None  # the selection reports the missing package with its install command
    except Exception as error:  # noqa: BLE001 - a cache that cannot start must not stop a release
        _log.warning("the JAX compile cache is off: %s: %s", type(error).__name__, error)
        return None
    return path
