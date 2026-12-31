# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An import never writes over a file that holds something else.

A command that makes a contract from something else (a dbt project, an ODCS file, a database, an
intent) hands :func:`look_at` every file it is about to write, with the content, before it writes
the first one. :func:`refuse` stops the command when one of them exists with other content, unless
``--force`` is given, and :func:`write` then writes what is new or replaced. So a contract that
somebody has worked on is not lost to a second import, and no half of an import stays behind.

* A file whose content is already what would be written is left alone and is no reason to stop.
  The ``metadata.provenance`` block forge writes into a contract does not count: it holds the time
  of the run and the version of forge.
* A link, a directory or a device at the path is refused, with ``--force`` too: it is looked at
  with ``lstat`` and never read through or written through.
* An existing file is read only as far as it could equal what would be written.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import AbstractSet, Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from fluid_build.cli._errors import SchemaValidationError
from fluid_build.cli.console import cprint_literal
from fluid_build.util.safe_yaml import read_bounded_file

#: File states ``--force`` replaces: a file that differs, and one that cannot be read.
REPLACEABLE = ("different", "unreadable")

_IMPORT_DOC = "https://agenticstiger.github.io/forge_docs/cli/import.html"
#: ``metadata.provenance`` as ``forge_contract_factory.write_contract`` writes it.
_PROVENANCE = re.compile(rb"^  provenance:\n(?:    [^\n]*\n)+", re.MULTILINE)
#: Room for the provenance block of an existing contract, which may be longer than the new one.
_PROVENANCE_ROOM = 4096


class Planned(NamedTuple):
    """A file a command is about to write, and what is at its path now (:func:`file_state`)."""

    path: Path
    text: str
    state: str


def file_state(path: Path, data: bytes, *, guarded: bool = True, devices: bool = False) -> str:
    """What is at ``path``, looked at without following a link:

    * ``new``: nothing is there; or, with ``devices``, a stream such as ``/dev/stdout``, which
      holds nothing that could be lost;
    * ``special``: a link, a directory, a device or anything that is not a regular file: it is
      never read and never written, whatever the flags;
    * ``inaccessible``: the path cannot be looked at (a folder above it that this process may not
      enter, a name in the path that is a file): nobody can say what is there, so it is never
      written, whatever the flags;
    * ``unchanged`` / ``different``: a regular file holding the bytes that would be written (line
      endings and forge's provenance block aside) or other bytes. The file is read as far as it
      could equal ``data``: a bigger one is ``different`` without being read in full;
    * ``unreadable``: a regular file this process may not read: nobody can say whether it
      differs, and ``--force`` replaces it like a file that does;
    * ``overwrite``: a regular file, when the caller does not guard it.
    """
    if devices and _is_stream(path):
        return "new"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "new"
    except OSError:
        return "inaccessible"
    if not stat.S_ISREG(info.st_mode):
        return "special"
    if not guarded:
        return "overwrite"
    limit = 2 * len(data) + 1  # room for a copy whose line endings were converted
    if _PROVENANCE.search(data):
        limit += _PROVENANCE_ROOM
    if info.st_size > limit:
        return "different"
    try:
        existing = read_bounded_file(path, limit)
    except PermissionError:
        return "unreadable"
    except OSError:
        return "special"
    if existing is None:
        return "different"
    return "unchanged" if _content(existing) == _content(data) else "different"


def _content(data: bytes) -> bytes:
    return _PROVENANCE.sub(b"", data.replace(b"\r\n", b"\n"), count=1)


def _is_stream(path: Path) -> bool:
    """``/dev/stdout``, ``/dev/null``, a named pipe: what the operator named to read from."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    if os.path.dirname(os.path.abspath(path)) in ("/dev", "/dev/fd"):
        return not stat.S_ISDIR(mode)
    return stat.S_ISFIFO(mode) and not os.path.islink(path)


def look_at(files: Iterable[Tuple[Path, str]], *, devices: bool = False) -> List[Planned]:
    """Every file a command is about to write, with what is at its path now."""
    planned = [
        Planned(path, text, file_state(path, text.encode("utf-8"), devices=devices))
        for path, text in files
    ]
    _refuse_two_in_one(planned)
    return planned


def shown(paths: Iterable[Path], limit: int = 5) -> str:
    """The files, for a sentence. An error is laid out in a box, which breaks a long path at any
    character: the name of a file stands before its folder, so that it stays in one piece."""
    names = [
        f"{_clean(path.name)} in {_clean(path.parent)}" if path.is_absolute() else _clean(path)
        for path in paths
    ]
    return ", ".join(names[:limit]) + (
        f", and {len(names) - limit} more" if len(names) > limit else ""
    )


def _clean(path: object) -> str:
    from fluid_build.cli.import_workflow._pysource import clean_chars

    return clean_chars(path)


def refuse(
    planned: Iterable[Planned],
    *,
    force: bool,
    out: Optional[str] = "--out",
    also: str = "",
    doc: str = _IMPORT_DOC,
    named: Optional[Path] = None,
    cleared: AbstractSet[Path] = frozenset(),
    so_far: str = "Nothing was written.",
) -> None:
    """Stop, before the first file is written, when one of ``planned`` must not be.

    ``out`` is the flag that names another place (``None``: the command has none; ``"--a or --b"``
    when several do, the one that names ``named`` first), ``named`` the file it names itself (the others get their names from the command), and ``also`` one more
    sentence for a command that offers something better than ``--force``. ``cleared`` holds paths
    that were looked at before and may be replaced: the files of this very run, once the user has
    edited them; ``so_far`` says what was written by then.
    """
    planned = list(planned)
    _refuse_what_is_no_file(planned, out=out, named=named, doc=doc, so_far=so_far)
    clash = [p.path for p in planned if p.state in REPLACEABLE and p.path not in cleared]
    if clash and not force:
        raise _would_replace(
            clash,
            why="what is there is not what this command would write",
            fix=f"{_another_place(out)}, or pass --force to overwrite. {also}".rstrip(),
            doc=doc,
            so_far=so_far,
        )


def refuse_before_asking(paths: List[Path], *, force: bool, asked: str, doc: str) -> None:
    """Stop before ``asked`` (a model, a catalog) is asked when a file is there already: what
    would be written is known only after an answer that may cost something. The first of
    ``paths`` is the file the user named."""
    planned = [
        Planned(path, "", file_state(path, b"", guarded=False, devices=True)) for path in paths
    ]
    _refuse_what_is_no_file(planned, out="--output", named=paths[0], doc=doc)
    there = [file.path for file in planned if file.state == "overwrite"]
    if there and not force:
        raise _would_replace(
            there,
            why=f"what would be written is known only after {asked} was asked, which may cost "
            "something, so nothing was asked",
            fix=f"{_another_place('--output')}, or pass --force to overwrite.",
            doc=doc,
        )


def _another_place(out: Optional[str]) -> str:
    return f"Name another place with {out}" if out else "Move it away"


def _would_replace(
    clash: List[Path], *, why: str, fix: str, doc: str, so_far: str = "Nothing was written."
) -> SchemaValidationError:
    return SchemaValidationError(
        what=f"refusing to overwrite {len(clash)} existing file(s)",
        why=f"{shown(clash)}: {why}. {so_far}",
        fix=fix,
        doc=doc,
        extras={"files": [_clean(path) for path in clash]},
    )


def _refuse_two_in_one(planned: List[Planned]) -> None:
    """Two contracts of one run at one path: the second would replace the first."""
    seen: Dict[Path, str] = {}
    twice = [f.path for f in planned if seen.setdefault(f.path, f.text) != f.text]
    if twice:
        raise SchemaValidationError(
            what=f"{len(twice)} file(s) would be written twice, with different content",
            why=f"{shown(twice)}: two contracts of this run have the same name. "
            "Nothing was written.",
            fix="Give them different names in the source.",
            doc=_IMPORT_DOC,
            extras={"files": [_clean(path) for path in twice]},
        )


def _refuse_what_is_no_file(
    planned: List[Planned],
    *,
    out: Optional[str],
    named: Optional[Path],
    doc: str,
    so_far: str = "Nothing was written.",
) -> None:
    blind = [p.path for p in planned if p.state == "inaccessible"]
    if blind:
        raise SchemaValidationError(
            what=f"cannot look at {len(blind)} path(s) this command would write",
            why=(
                f"{shown(blind)}: a folder above it cannot be entered, or a name in the path is "
                f"a file, so nobody can say what is there, with or without --force. {so_far}"
            ),
            fix="Fix the permissions of the folder"
            + (f", or name another place with {out}." if out else "."),
            doc=doc,
            extras={"files": [_clean(path) for path in blind]},
        )
    special = [p.path for p in planned if p.state == "special"]
    if special:
        raise SchemaValidationError(
            what=f"refusing to write over {len(special)} path(s) that are not regular files",
            why=(
                f"{shown(special)}: a symbolic link, a directory or a device is never written "
                f"through or replaced, with or without --force. {so_far}"
            ),
            fix=_way_past(special[0], out, named),
            doc=doc,
            extras={"files": [_clean(path) for path in special]},
        )


def _way_past(path: Path, out: Optional[str], named: Optional[Path]) -> str:
    """What to do about a path that is no regular file. A link the user named leads to a file that
    can be named instead; one at a name the command chose can only be taken away."""
    if path == named:
        flag = (out or "").split(" ")[0]
        if os.path.islink(path):
            real = _clean(_from_here(os.path.realpath(path)))
            return f"{shown([path])} is a link: name the file it leads to, {flag} {real}"
        if os.path.isdir(path):
            return f"{shown([path])} is a directory: name a file in it with {flag}."
    return "Remove it yourself" + (f", or name another place with {out}." if out else ".")


def _from_here(path: str) -> str:
    """``path`` as it can be typed after a flag: from the working folder when it is below it."""
    here = os.path.join(os.path.realpath(os.curdir), "")
    return path[len(here) :] if path.startswith(here) else path


def label(state: str, force: bool) -> str:
    """What ``--dry-run`` says about a file."""
    if state in REPLACEABLE:
        if force:
            return "replaces the existing file (--force)"
        if state == "unreadable":
            return "cannot be read: refused without --force"
        return "differs from the existing file: refused without --force"
    return {
        "new": "new",
        "unchanged": "unchanged",
        "special": "refused: not a regular file",
        "inaccessible": "refused: cannot be looked at",
    }.get(state, state)


def done(state: str) -> str:
    """What happened to a file: the word a command prints before its path."""
    kept = "Kept, as you edited it, the"
    return {"unchanged": "Unchanged", "new": "Wrote", "kept": kept}.get(state, "Replaced")


def write(
    planned: Iterable[Planned],
    writer: Callable[[Planned], None],
    say: Optional[Callable[[Planned], None]] = None,
) -> List[Path]:
    """Write every file that is not already what it should be; the paths written. A caller gives
    a file the state ``kept`` when an edit the user made during the run must stay."""
    written: List[Path] = []
    for file in planned:
        if file.state not in ("unchanged", "kept"):
            writer(file)
            written.append(file.path)
        if say is not None:
            say(file)
    return written


def write_one(
    path: Path, text: str, writer: Callable[[str], None], *, force: bool, out: str, doc: str
) -> str:
    """Write the one file of a command that names a new one itself; what became of a file that
    was there is said here, and its state is returned."""
    planned = look_at([(path, text)], devices=True)
    refuse(planned, force=force, out=out, named=path, doc=doc)
    write(planned, lambda file: writer(file.text))
    if planned[0].state != "new":
        cprint_literal(f"{done(planned[0].state)} {_clean(path)}")
    return planned[0].state
