# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Names for DuckDB that stand for one file or one directory, whatever it is called.

DuckDB takes ``*``, ``?`` and ``[`` in a path for a pattern before it takes them for a name: for
``v[1].csv`` it reads a ``v1.csv`` beside it, for ``a*.csv`` both files. On a connection that may
read the other file as well, a check of one is then a check of the other. No spelling of such a
name is safe: escaped (``v[[]1].csv``), DuckDB opens what is at the escaped name when the pattern
finds nothing, and it splits a pattern at a backslash that belongs to a name.

So the file is given another name: a link in a private directory, for as long as the connection
is open. DuckDB opens the link and checks the file it leads to against the allowed paths, so a
link grants nothing.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, List

from fluid_build.providers._duckdb_sandbox import _first_glob, _local_glob_prefix, _sandbox_error

__all__ = ["PlainNames", "directory_as_named"]

#: The end of a file's name that tells DuckDB its format and its compression.
_SUFFIXES = re.compile(r"(?:\.[A-Za-z0-9]+){1,2}\Z")


def directory_as_named(path: str) -> str:
    """``path`` for :mod:`glob`, with the directory above its wildcard taken as it is named."""
    below = _local_glob_prefix(path)[0]
    return glob.escape(below) + path[len(below) :]


class PlainNames:
    """The names of one connection's files. Use it around the connection: the links go with it.

    A path is given here only after it was granted, so that it is confined already.
    """

    def __init__(self) -> None:
        self._home = ""
        self._links: List[str] = []

    def __enter__(self) -> "PlainNames":
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._home:
            shutil.rmtree(self._home, ignore_errors=True)

    def file(self, path: str, *, alone: bool = False) -> str:
        """What to call the file at ``path``: ``path`` itself unless DuckDB takes it for a pattern.

        ``alone``: the connection may read no other file, so one that the pattern finds instead is
        refused. Then ``path`` will do where no link can be made.
        """
        if _first_glob(path) is None:
            return path
        found = _SUFFIXES.search(os.path.basename(path))
        try:
            return self._link(path, "file" + (found.group() if found else ""))
        except OSError as exc:
            if alone:
                return path
            raise _no_link(path) from exc

    def pattern(self, path: str) -> str:
        """What to call the files of the pattern ``path`` (``<directory>/*.csv``), whose directory
        is meant by its own name when it is there (``old [1]``)."""
        below, globbed = _local_glob_prefix(path)
        if os.sep == "/" and "\\" in path and _first_glob(os.path.dirname(path)) is not None:
            raise _no_link(path)  # DuckDB would end a folder's name at the backslash
        if not globbed or _first_glob(below) is None:
            return path
        name = os.path.basename(below)
        try:
            return self._link(below, name if _is_key(name) else "files") + path[len(below) :]
        except OSError as exc:
            raise _no_link(path) from exc

    def _link(self, path: str, name: str) -> str:
        real = os.path.realpath(path)
        if os.sep == "/" and "\\" in real:
            raise OSError("DuckDB takes the backslash in a name for the end of a folder's")
        if not self._home:
            self._home = tempfile.mkdtemp(prefix="fluid-names-")
        if _first_glob(self._home) is not None:
            raise OSError("the temporary directory has a pattern in its own name")
        keys = [part for part in Path(path).parent.parts if _is_key(part)]
        folder = os.path.join(self._home, str(len(self._links)), *keys)
        os.makedirs(folder)
        link = os.path.join(folder, name)
        os.symlink(real, link, target_is_directory=os.path.isdir(real))
        self._links.append(link)
        return link


def _is_key(part: str) -> bool:
    """Whether DuckDB makes a column of the folder ``part`` (``year=2024``) of a path it reads."""
    return "=" in part and _first_glob(part) is None


def _no_link(path: str) -> Exception:
    return _sandbox_error(
        what=f"DuckDB cannot be told to read {path!r} alone",
        why="It takes '*', '?' and '[' in a name for a pattern, and no link with a plain name "
        "can stand for it: none could be made in the temporary directory, or the name holds a "
        "backslash too.",
        fix="Rename the file or the folder without '*', '?', '[' and a backslash.",
    )
