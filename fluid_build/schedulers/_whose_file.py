# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A generated schedule never takes the place of another contract's.

The name of a file, and an Airflow DAG id, is an identifier, so ``gold.garden`` and
``gold-garden`` have the same ones. The second contract written into a folder replaced the
schedule of the first, and nothing said so. Which contract a file is for is read from the file
itself, never from its name.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import FrozenSet, Mapping, NamedTuple, Optional, Union

from fluid_build.providers.common.codegen_utils import shown

_ID_LINE = re.compile(r"^Contract ID: (.+)$", re.MULTILINE)


class _Schedule(NamedTuple):
    contract: Optional[str]  # None: the file does not say, or forge did not write it
    dag_ids: FrozenSet[str]
    of_a_build: bool = False  # named after a scheduled build, not after the contract


_UNKNOWN = _Schedule(None, frozenset())


def _read(source: str) -> _Schedule:
    """What a generated file says of itself. The file is parsed and never run."""
    from fluid_build.schedulers.airflow.fluid_apply import rendered_dag_in

    if "Contract ID: " not in source and "PRODUCT_ID" not in source:
        return _UNKNOWN  # a DAG folder holds other people's files too
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return _UNKNOWN
    dag_ids = frozenset(
        str(keyword.value.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "DAG"
        for keyword in node.keywords
        if keyword.arg == "dag_id" and isinstance(keyword.value, ast.Constant)
    )
    built = rendered_dag_in(tree)
    if built is not None:
        return _Schedule(built[0], dag_ids, of_a_build=True)
    header = ast.get_docstring(tree, clean=False) or ""
    # The last one: the contract's name stands above it, and can hold a line that looks like it.
    ids = _ID_LINE.findall(header) if header.startswith("\nFLUID Generated ") else []
    return _Schedule(ids[-1] if ids else None, dag_ids)


def _read_file(path: Path) -> _Schedule:
    try:
        # Not a folder, and not a pipe, which a read would wait on.
        return _read(path.read_text(encoding="utf-8")) if path.is_file() else _UNKNOWN
    except (OSError, ValueError):
        return _UNKNOWN


def refuse_the_place_of_another(
    folder: Union[str, Path],
    files: Mapping[str, str],
    *,
    unknown_too: bool = False,
    place: str = "another folder with -o",
    named_by_hand: bool = False,
    can_force: bool = False,
) -> None:
    """Raise a ``ValueError`` when writing ``files`` into ``folder`` would put a contract in the
    place of another: at its file, or in Airflow under its DAG id. Nothing is changed.

    A file that does not say which contract it is for is never taken for this one's. With
    ``unknown_too`` it is refused; without, the caller has its own rule for such a file. The rest
    is for the message: the ``place`` to write to instead, whether the user named the file, and
    whether the command has a ``--force``.
    """
    force = " --force writes it all the same." if can_force else ""
    for name, source in sorted(files.items()):
        ours, target = _read(source), Path(folder, name)
        if target.exists():
            theirs = _read_file(target)
            if theirs.contract is None:
                if unknown_too:
                    raise ValueError(
                        f"{target} exists, and does not say that forge wrote it for "
                        f"{_named(ours)}. Nothing was changed. Move it, or write to {place}."
                    )
            elif theirs.contract != ours.contract:
                raise ValueError(_taken(ours, theirs, target, place, named_by_hand) + force)
        if not ours.dag_ids:
            continue
        for path in sorted(Path(folder).glob("*.py")):
            theirs = _read_file(path)
            if ours.dag_ids & theirs.dag_ids and theirs.contract not in (None, ours.contract):
                raise ValueError(_taken(ours, theirs, path, place, named_by_hand) + force)


def _named(schedule: _Schedule) -> str:
    return f"the contract {shown(schedule.contract)!r}" if schedule.contract else "this contract"


def _taken(ours: _Schedule, theirs: _Schedule, path: Path, place: str, named_by_hand: bool) -> str:
    """Why a file is not written, and what helps: that depends on what the two have in common."""
    shared = ours.dag_ids & theirs.dag_ids
    if shared:
        why = f"has the same DAG id, {shown(min(shared))!r}"
        way_out = (
            "give one of the two contracts another id, or one of the two DAGs with "
            f"fluid generate schedule --dag-id. To write to {place} is enough only when they go "
            "to two Airflows."
        )
    else:
        why = "would be written to the same file"
        way_out = f"write to {place}"
        if ours.of_a_build:
            way_out += ", or give one of the two builds another id"
        elif not named_by_hand:
            way_out += ", or give one of the two contracts another id"
        way_out += "."
    return (
        f"{path} is the schedule of {_named(theirs)}, and {_named(ours)} {why}. Nothing was "
        "changed. If the first one is gone, or is the old name of the second, delete the file. "
        f"Otherwise {way_out}"
    )
