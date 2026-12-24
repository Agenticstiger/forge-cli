# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The records forge keeps of its runs, below a workspace's ``.fluid``: the cost receipt, the
stage checkpoints, the enrichment and the receipt of a forge.

A checkout can hold a link at ``.fluid`` or at a folder below it. These files are written by the
rules of :mod:`fluid_build.util.own_files`: a link that stays in the project is followed, one that
leads outside is refused, and a link at a file's own name is replaced. The project is the working
folder when the workspace is in it, else the workspace itself: the folder ``FLUID_WORKSPACE_ROOT``
names (``fluid_build/paths.py``), for one.

Standard library only.
"""

from __future__ import annotations

import os
from typing import Union

from fluid_build.util import own_files

PathLike = Union[str, "os.PathLike[str]"]


def _project(workspace: PathLike) -> str:
    here, where = os.path.realpath(os.getcwd()), os.path.realpath(os.fspath(workspace))
    inside = where == here or where.startswith(here.rstrip(os.sep) + os.sep)
    return here if inside else where


def _made(workspace: PathLike) -> str:
    """The project of ``workspace``, made when missing: ``own_files`` makes what is below it."""
    project = _project(workspace)
    os.makedirs(project, exist_ok=True)
    return project


def write(workspace: PathLike, path: PathLike, text: str) -> None:
    """Write ``text`` as the whole file at ``path``, a record of ``workspace``, in one step: a
    reader sees the old file or the new one. Missing folders are made."""
    own_files.write_text(os.path.abspath(path), text, root=_made(workspace), atomic=True)


def make_folder(workspace: PathLike, folder: PathLike) -> None:
    """Make ``folder``, below ``workspace``, as :func:`write` reaches it."""
    inside = os.path.join(os.path.abspath(folder), "_")
    own_files.make_folder(inside, root=_made(workspace))


def check(workspace: PathLike) -> None:
    """Raise the :class:`~fluid_build.util.own_files.OwnFileRefused` that :func:`write` raises for
    the run records of ``workspace``. Nothing is made: a command asks before it starts."""
    inside = os.path.join(os.path.abspath(workspace), ".fluid", "agents", "_")
    own_files.check_folder(inside, root=_project(workspace))


__all__ = ["check", "make_folder", "write"]
