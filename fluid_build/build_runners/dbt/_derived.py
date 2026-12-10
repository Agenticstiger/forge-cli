# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What dbt derives from a project and keeps in its ``target`` folder.

dbt's partial parsing trusts ``target/partial_parse.msgpack``: files it says are unchanged are
not read again, so a cache that someone else wrote replaces the code of the models. A project
unpacked from a release is reused from one run to the next, so before dbt starts on it the
files dbt derives (the parse cache, the manifests and the compiled and run copies of the models)
are removed. Everything else in ``target`` stays: dbt's default DuckDB file lives there.

Nothing here follows a link; a link, or something the user running this does not own, where a
derived name should be is refused. Standard library only.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import List

#: The names below ``target`` that dbt derives from the project's files.
DERIVED_NAMES = (
    "partial_parse.msgpack",
    "manifest.json",
    "semantic_manifest.json",
    "compiled",
    "run",
)


def _owned(info: os.stat_result) -> bool:
    return not hasattr(os, "geteuid") or info.st_uid == os.geteuid()


def _refuse_odd(path: Path, info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode):
        raise OSError(f"{path} is a link; a derived file of a release's project is never followed")
    if not _owned(info):
        raise OSError(f"{path} is not owned by the user running this")


def clear_derived(project: Path) -> List[str]:
    """Remove the derived names from ``<project>/target``; returns the names removed.

    Raises :class:`OSError` before removing anything when ``target``, a derived name or anything
    inside a derived folder is a link or not the user's own."""
    target = Path(project) / "target"
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return []
    _refuse_odd(target, info)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"{target} is not a folder")
    found: List[Path] = []
    for name in DERIVED_NAMES:
        path = target / name
        try:
            entry = os.lstat(path)
        except FileNotFoundError:
            continue
        _refuse_odd(path, entry)
        if stat.S_ISDIR(entry.st_mode):
            stack = [path]
            while stack:
                folder = stack.pop()
                with os.scandir(folder) as entries:
                    for child in entries:
                        child_info = child.stat(follow_symlinks=False)
                        _refuse_odd(Path(child.path), child_info)
                        if stat.S_ISDIR(child_info.st_mode):
                            stack.append(Path(child.path))
        found.append(path)
    for path in found:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    return [p.name for p in found]
