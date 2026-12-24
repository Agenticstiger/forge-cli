# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The names OpenTofu opens itself in its workdir, looked at before it runs.

forge writes its own files there by the rules of :mod:`fluid_build.util.own_files`. OpenTofu opens
the saved plan, the state and its lock by name, so forge applies the same rules to those names:

- a link at the name of a file that holds nothing between two runs (a saved plan, the lock beside
  a state) is removed, and OpenTofu makes the file;
- a link at a state, its backups, the state of a workspace or the one OpenTofu saves when it
  cannot reach the backend is followed while it stays in the project, and refused when it leads
  outside. So is one at a data directory that ``TF_DATA_DIR`` names below the project, and at the
  record of the backend in it.

A link made while OpenTofu runs is not seen. Standard library only.
"""

from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path
from typing import List, Mapping, Optional, Union

from fluid_build.iac import data_dir
from fluid_build.util.own_files import resolve_inside

PathLike = Union[str, "os.PathLike[str]"]

#: The plan ``fluid apply`` and ``fluid plan --tofu`` save, and the one the drift check saves.
PLAN_NAMES = ("tfplan", "fluid-drift.tfplan")

_STATE = "terraform.tfstate"
_WORKSPACES = _STATE + ".d"
#: Where OpenTofu saves the state when it cannot save it to the backend.
_ERRORED = "errored.tfstate"


def lock_name(state: PathLike) -> Path:
    """The record OpenTofu keeps beside the state file ``state`` while it holds its lock."""
    path = Path(state)
    return path.with_name(f".{path.name}.lock.info")


def _remove_link(path: Path) -> None:
    if path.is_symlink():
        with suppress(FileNotFoundError):  # another run was faster
            path.unlink()


def _data_dir_below(workdir: Path, project: PathLike, env: Mapping[str, str]) -> Optional[Path]:
    """The data directory the operator named, when it is below the project; else it is theirs."""
    if data_dir.forge_chose(env):
        return None
    # OpenTofu reads a relative one from where the workdir really is.
    named = Path(os.path.normpath(data_dir.data_dir_for(os.path.realpath(workdir), env)))
    base = os.path.realpath(project).rstrip(os.sep) + os.sep
    # As it is spelled, then with its folder resolved: an absolute path can name the project by
    # another name (a link to it, ``/tmp`` for ``/private/tmp``).
    for path in (named, Path(os.path.realpath(named.parent), named.name)):
        if str(path).startswith(base):
            return path
    return None


def clear_links(workdir: PathLike, *, project: PathLike, env: Mapping[str, str]) -> None:
    """Remove the links at the names of files that hold nothing between two runs, and raise
    :class:`~fluid_build.util.own_files.OwnFileRefused` for one at a name OpenTofu keeps that
    leads outside ``project``. The refusal comes first, so a run that stops has removed nothing."""
    base = Path(workdir)
    kept: List[Path] = [base / _WORKSPACES, base / _ERRORED]
    states = [base / _STATE]
    resolve_inside(base / _WORKSPACES, root=project)  # before what is in it is listed
    if (base / _WORKSPACES).is_dir():
        states += [folder / _STATE for folder in sorted((base / _WORKSPACES).iterdir())]
    named = _data_dir_below(base, project, env)
    if named is not None:
        kept += [named, named / "providers"]
        states.append(named / data_dir.RECORD_NAME)
    for state in states:
        # The timestamped ones are what ``tofu state rm`` leaves.
        kept += [
            state,
            state.with_name(_STATE + ".backup"),
            *state.parent.glob(_STATE + ".*.backup"),
        ]
    for path in kept:
        resolve_inside(path, root=project)
    for path in (*(base / name for name in PLAN_NAMES), *(lock_name(state) for state in states)):
        _remove_link(path)


def clear_lock_link(state: PathLike) -> None:
    """Remove a link at the lock of a state outside the workdir that is about to be copied."""
    _remove_link(lock_name(state))


__all__ = ["PLAN_NAMES", "clear_links", "clear_lock_link", "lock_name"]
