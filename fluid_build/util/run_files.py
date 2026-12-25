# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The records forge keeps of its runs, below a workspace's ``.fluid``: the cost receipt, the
stage checkpoints, the enrichment, a rejected draft and the receipt of a forge.

A checkout can hold a link at ``.fluid`` or at a folder below it. These files are written by the
rules of :mod:`fluid_build.util.own_files`: a folder link that stays in the project is followed,
one that leads outside is refused, and a link at a file's own name is replaced unless it leads to a
file in the same folder or below it. The project is the working folder when the workspace is in it,
else the workspace itself: the folder ``FLUID_WORKSPACE_ROOT`` names (``fluid_build/paths.py``),
for one. The workspace's own links are the caller's: it is taken where it leads, and a record that
would not be below it is refused.

Standard library only.
"""

from __future__ import annotations

import os
from typing import Tuple, Union

from fluid_build.util import own_files

PathLike = Union[str, "os.PathLike[str]"]


def _below(folder: str, root: str) -> bool:
    return folder.startswith(root.rstrip(os.sep) + os.sep)


def _place(workspace: PathLike, path: PathLike) -> Tuple[str, str]:
    """``(project, path)`` with the workspace's own links resolved in both, so ``own_files``
    walks every folder below the project, whatever name the workspace was given by."""
    where, full = os.path.realpath(os.fspath(workspace)), os.path.abspath(path)
    for named in (os.path.abspath(workspace), where):
        if _below(full, named):
            full = os.path.join(where, os.path.relpath(full, named))
            break
    else:
        raise own_files.OwnFileRefused(full, f"is not below {where}, which keeps its own records")
    here = os.path.realpath(os.getcwd())
    return (here if where == here or _below(where, here) else where), full


def write(workspace: PathLike, path: PathLike, text: str) -> None:
    """Write ``text`` as the whole file at ``path``, a record of ``workspace``, in one step: a
    reader sees the old file or the new one. Missing folders are made."""
    project, full = _place(workspace, path)
    os.makedirs(project, exist_ok=True)  # own_files makes what is below it
    own_files.write_text(full, text, encoding="utf-8", root=project, atomic=True)


def make_folder(workspace: PathLike, folder: PathLike) -> None:
    """Make ``folder``, below ``workspace``, as :func:`write` reaches it."""
    project, inside = _place(workspace, os.path.join(folder, "_"))
    os.makedirs(project, exist_ok=True)
    own_files.make_folder(inside, root=project)


def check(workspace: PathLike, *folders: str) -> None:
    """Raise the :class:`~fluid_build.util.own_files.OwnFileRefused` that :func:`write` raises for
    the run records of ``workspace``, or for the ``folders`` below them. Nothing is made: a
    command asks before it starts."""
    project, inside = _place(workspace, os.path.join(workspace, ".fluid", "agents", *folders, "_"))
    own_files.check_folder(inside, root=project)


__all__ = ["check", "make_folder", "write"]
