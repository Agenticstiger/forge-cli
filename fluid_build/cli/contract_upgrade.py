# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid contract upgrade``: a contract of 0.7.7 as one of the newest preview of FLUID.

Each part that an extension of Forge holds moves there (``_forge_extensions.into_extensions``),
in the file that holds it: the contract, a file it names with ``$ref``, or an overlay. The text
is spliced (:mod:`fluid_build.cli._upgrade_text`), and nothing is written before the new files
are shown to say what the old ones said:

* they compose to ``into_extensions`` of what the old ones compose to, with the new version,
  for the base, for every environment with an overlay and for every one that the contract's own
  ``environments`` block names;
* the engines read from that what they read before;
* it passes the checks of ``fluid validate`` for the new version.

An environment that does not compose stops the upgrade: what it says cannot be compared. So
does a file other than the contract that another contract below its folder reads too. An
overlay ``<contract>.<env>.yaml`` that is a whole contract with the ``id`` of this one is
checked a second time, as the contract it is. With another ``id`` it is another contract, as
one under a bare name, and neither it nor an overlay under its name is touched.

Each environment lists in ``requiredExtensions`` what it needs: the contract its own list, and
an overlay the whole list where its environment needs another.

A part that no extension can take as it stands, such as the life cycle of two entities with one
name, keeps the contract on 0.7.7. That version passes over the ``environments`` block, and the
new one applies it: what changes by that is said.
"""

from __future__ import annotations

import copy
import difflib
import functools
import json
import logging
import os
import re
import secrets
import stat
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
)

import yaml

from fluid_build import _forge_extensions as ext
from fluid_build._console import one_line, shown_error
from fluid_build._schema_versions import (
    BUNDLED_VERSIONS,
    older_than,
    order_key,
    why_no_schema,
    why_preview_replaced,
)
from fluid_build.cli._upgrade_text import (
    WHOLE_FILE,
    comments_of,
    differences,
    first_difference,
    same,
    upgrade_yaml,
    value_at,
)
from fluid_build.cli._yaml_text import SpliceRefused
from fluid_build.util.excerpt import spelled

Steps = ext.Steps
Move = ext.Move
pointer = ext.pointer

#: The version a contract is moved from.
FROM = ext.moved_from()

#: What differs in a composed contract by the version alone: an environment that is chosen has no
#: block left.
_OF_A_VERSION = ("fluidVersion", "environments")

#: A file with all of these members is a contract of its own.
_WHOLE = frozenset({"fluidVersion", "kind", "id", "exposes"})

#: How the file of a contract is named, wherever it stands below the folder.
_CONTRACT_NAMES = (".fluid.yaml", ".fluid.yml", ".fluid.json")

#: Folders that hold no contract of their owner, besides the hidden ones.
_PASSED_OVER = frozenset({"node_modules", "venv"})

#: The most files that are looked at for other contracts.
_MOST_FILES = 2000

#: A ``$ref`` in the text of a file, which may not parse.
_TEXT_REF = re.compile(
    r"""\$ref["']?[ \t]*:\s*(?:"([^"\n]*)"|'([^'\n]*)'|([^\s,\[\]{}"'#][^\s,\[\]{}]*))"""
)

#: A ``\uXXXX`` escape in a JSON text.
_ESCAPED = re.compile(r"(?<!\\)(?:\\\\)*\\u[0-9a-fA-F]{4}")


#: A name with no value on its line, in a comment: ``# password:``.
_COMMENTED_NAME = re.compile(r"[ \t-]*([\w.-]+)[ \t]*:[ \t]*(?:[|>][-+0-9]*)?[ \t]*")


class UpgradeRefused(Exception):
    """Why the contract is not upgraded; nothing is written."""


@dataclass
class Change:
    """One file that an upgrade writes."""

    path: Path
    #: ``None`` for a file that is not there yet (``--out``).
    old: Optional[bytes]
    new: bytes
    #: The file the text came from.
    source: Path
    #: The parts that were written anew, by their JSON Pointer.
    anew: List[str] = field(default_factory=list)
    #: The comments of the old text that the new one does not have.
    lost: List[str] = field(default_factory=list)


@dataclass
class Upgrade:
    """What an upgrade of one contract writes, after every check of it."""

    contract: Path
    #: The contract's file is written at this place: itself, or ``--out``.
    target: Path
    version: str
    changes: List[Change]
    #: ``(file, from where, to where)`` of each part.
    moves: List[Tuple[Path, str, str]]
    #: What each environment composes to afterwards; ``None`` is the base.
    expected: Dict[Optional[str], Any]
    #: The places that the contract's own ``environments`` block changes, by the environment:
    #: nothing did before.
    in_force: Dict[str, List[str]]
    #: The whole contracts beside it under a bare name, which are not touched. With each, the
    #: name by which ``--env`` of the contract reads it, if it does and it is of an older version.
    left: List[Tuple[Path, Optional[str]]]
    #: What could not be looked at.
    notes: List[str]
    #: Each credential of the contract as it is written: masked in what is printed.
    secrets: Tuple[str, ...] = field(repr=False)
    #: A line for each file with a bare name that is no environment of the contract.
    no_environments: List[str]

    def write(self) -> List[Tuple[Path, BaseException]]:
        """Write every file, or none: see :func:`_replace_all`."""
        return _replace_all(self)


def target_version() -> str:
    """The newest version of FLUID that this data-product-forge bundles."""
    return BUNDLED_VERSIONS[-1]


# ── what moves ───────────────────────────────────────────────────────────────


def _listed_for(document: Any, version: str) -> List[str]:
    """What a contract has to list in ``requiredExtensions`` that composes to ``document``, one
    of FLUID 0.7.7 or with its version alone changed, once its parts are moved: what its author
    listed, and then what its parts ask for."""
    listed = list(document.get("requiredExtensions") or [])
    asked = sorted(name for name, _place in ext.required_by(_upgraded(document, version, [])))
    return listed + [name for name in asked if name not in listed]


def _needs_a_list(whole: Path, version: str) -> bool:
    """Whether ``whole``, a contract of its own, has to list an extension once it is moved. One
    that cannot be read is :func:`_check_as_its_own`'s to refuse."""
    from fluid_build.loader import compose_contract

    try:
        return bool(_listed_for(compose_contract(whole).document, version))
    except Exception:  # noqa: BLE001 - said by the check of it as its own contract
        return False


def _upgraded(document: Any, version: str, listed: List[str]) -> Any:
    """What an environment that composed to ``document`` has to compose to, which lists
    ``listed`` in ``requiredExtensions``."""
    new, _left = ext.into_extensions(document)
    new = {**new, "fluidVersion": version}
    if listed:
        new["requiredExtensions"] = listed
    return new


def _written_empties(node: Any, path: Steps = ()) -> Iterator[Steps]:
    """The place of each empty object that a document holds."""
    if node == {} and path:
        yield path
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _written_empties(value, (*path, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _written_empties(value, (*path, index))


def _with_empty(new: Any, old: Any, path: Steps) -> Any:
    """``new`` with an empty object at ``path`` where ``old`` has something and the move left
    nothing: its author wrote the object, so it stays."""
    step, rest = path[0], path[1:]
    if isinstance(new, dict) and isinstance(old, dict) and step in old:
        if not rest:
            return new if step in new else {**new, step: {}}
        return {**new, step: _with_empty(new.get(step, {}), old[step], rest)}
    if rest and isinstance(new, list) and isinstance(old, list) and isinstance(step, int):
        if step < len(new) and step < len(old):
            return [*new[:step], _with_empty(new[step], old[step], rest), *new[step + 1 :]]
    return new


def _list_holder(contract: Path, overlay: Path, documents: Mapping[Path, Any]) -> Path:
    """The file of the overlay at ``overlay`` in which its members of the contract stand, where
    its ``requiredExtensions`` goes: the overlay, or the file that its ``$ref`` brings in."""
    from fluid_build.contract_refs import TEXT_REF_SUFFIXES

    path = overlay
    while True:
        document = documents.get(path)
        if not isinstance(document, Mapping) or "$ref" not in document:
            return path
        if "requiredExtensions" in document:
            return path
        ref = document["$ref"]
        brings = isinstance(ref, str) and "#" not in ref
        if len(document) > 1 or not brings or Path(ref).suffix.lower() in TEXT_REF_SUFFIXES:
            raise UpgradeRefused(
                f"{_one(os.path.relpath(path, contract.parent))}: this overlay needs another "
                "requiredExtensions list than the contract, and at its $ref it is not clear "
                "where the list stands. Write the members of the overlay in one file"
            )
        path = Path(os.path.normpath(path.resolve().parent / ref))


def _environment_lists(
    contract: Path,
    version: str,
    said: Mapping[Optional[str], Any],
    overlays: Mapping[str, Path],
    documents: Mapping[Path, Any],
) -> Tuple[Dict[Optional[str], List[str]], Dict[Path, List[str]]]:
    """``(what each environment lists, what each file is given)`` in ``requiredExtensions``.
    ``said`` is what each environment composes to, and ``documents`` each file of the contract
    and of its overlays. A list cannot be empty, so an environment that needs none keeps the
    contract's."""
    base = _listed_for(said[None], version)
    lists: Dict[Optional[str], List[str]] = {None: base}
    given: Dict[Path, List[str]] = {}
    if base != (documents[contract].get("requiredExtensions") or []):
        given[contract] = base
    for env, document in said.items():
        if env is None:
            continue
        needed = _listed_for(document, version)
        overlay = overlays.get(env)
        if overlay is None:  # the environments block alone, which holds no list
            if needed and needed != base:
                raise UpgradeRefused(
                    f"--env {_one(env)} needs requiredExtensions {needed}, and the contract "
                    f"lists {base}. An entry of the environments block cannot hold a list: give "
                    f"env {_one(env)} an overlay file, overlays/{_one(env)}.yaml or "
                    f"{_one(contract.stem)}.{_one(env)}{contract.suffix}, and upgrade again"
                )
            lists[env] = base
            continue
        declared = next(
            (
                documents[file.path]["requiredExtensions"]
                for file in _with_refs(overlay, ())
                if not file.mount and "requiredExtensions" in (documents.get(file.path) or {})
            ),
            None,
        )
        kept = base if declared is None else declared
        lists[env] = needed or kept
        # A whole contract that is also an overlay by its name has to list its own, too.
        own = declared is None and bool(lists[env]) and _is_whole_overlay(contract, overlay)
        if lists[env] != kept or (own and _needs_a_list(overlay, version)):
            holder = _list_holder(contract, overlay, documents)
            if given.setdefault(holder, lists[env]) != lists[env]:
                raise UpgradeRefused(
                    f"{_one(os.path.relpath(holder, contract.parent))} is used by two "
                    "environments that need different requiredExtensions lists. Give each a "
                    "file of its own"
                )
    return lists, given


def _in_environments(document: Any, version: str, moves: List[Move]) -> Iterator[Tuple[str, str]]:
    """``(where, why)`` for what an entry of the contract's own ``environments`` block says
    about a part. Nothing there can take an extension, and a list it replaces would bring back
    what has moved out of that list."""
    from fluid_build._tool_parts import tool_parts

    environments = document.get("environments") if isinstance(document, Mapping) else None
    if not isinstance(environments, Mapping):
        return
    moved: Dict[Any, List[Steps]] = {}
    for move in moves:
        if len(move.owner) == 2 and move.owner[0] == "exposes":
            identity = value_at(document, (*move.owner, "exposeId"))
            moved.setdefault(identity, []).append(move.source[2:])
    for name, entry in environments.items():
        outputs = value_at(entry, ("exposes",))
        if not isinstance(outputs, list):
            continue
        base = ("environments", str(name), "exposes")
        for path, what in tool_parts({"fluidVersion": version, "exposes": outputs}):
            yield pointer((*base, *path[1:])), f"{what}, in an environment of the contract"
        for index, output in enumerate(outputs):
            for source in moved.get(value_at(output, ("exposeId",)), []):
                for end in range(1, len(source)):
                    if isinstance(value_at(output, source[:end]), list):
                        yield (
                            pointer((*base, index, *source[:end])),
                            "a list that an environment replaces, out of which a part moves",
                        )
                        break


def _check_can_move(documents: Mapping[Optional[str], Any], version: str) -> None:
    """Refuse a contract with an extension of Forge already, or with a part none can take as it
    stands."""
    from fluid_build._tool_parts import tool_parts

    there: Dict[str, None] = {}
    stays: Dict[str, str] = {}
    for env, document in documents.items():
        where = f" (env {env})" if env else ""
        try:
            there.update((pointer(place) + where, None) for place in ext.places(document))
            _new, left = ext.into_extensions(document)
            moves = ext.moves(document)
            stays.update(_in_environments(document, version, moves))
            moving = [move.source for move in moves]
            for path, name in tool_parts({**document, "fluidVersion": version}):
                if path == ("orchestration", "airflow", "taskRunner"):
                    name = ext.TASK_RUNNER_OF_A_BUILD
                if not any(path[: len(source)] == source for source in moving):
                    stays.setdefault(pointer(path), f"{name}{where}")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise UpgradeRefused(
                f"the contract{where} does not have the shape of {FROM} ({exc}); "
                "see what fluid validate says about it"
            ) from exc
        for found, why in left:
            stays[found] = f"{why}{where}"
    if there:
        raise UpgradeRefused(
            f"the contract holds an extension of Forge already: {', '.join(map(spelled, there))}. "
            f"{FROM} gives it no meaning and {version} does; take it out, or move the "
            "contract by hand"
        )
    if stays:
        lines = "".join(f"\n   {spelled(at)}: {spelled(why)}" for at, why in sorted(stays.items()))
        raise UpgradeRefused(
            f"no extension of Forge can take these parts as they stand:{lines}\n"
            f"The contract stays on fluidVersion {FROM} until they are changed"
        )


# ── the files of the contract ────────────────────────────────────────────────


@dataclass
class _File:
    path: Path
    #: Where what it holds stands in the composed contract.
    mount: Steps
    data: bytes
    document: Any
    is_json: bool


def _parsed(path: Path, data: bytes) -> Tuple[Any, bool]:
    """``(document, is_json)`` of ``data``, the content of the file at ``path``."""
    from fluid_build.util.safe_yaml import load_json_unique, load_yaml_safe

    text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    is_json = path.suffix.lower() == ".json"
    if not is_json and path.suffix.lower() not in (".yaml", ".yml"):
        try:
            json.loads(text)
            is_json = True
        except ValueError:  # not JSON: read as YAML below, whose error names the file and line
            pass
    if is_json:
        return load_json_unique(text, name=str(path)), True
    return load_yaml_safe(text, unique_keys=True, name=str(path)), False


def _read(path: Path, mount: Steps) -> _File:
    from fluid_build.util.safe_yaml import MAX_YAML_BYTES, read_bounded_file

    data = read_bounded_file(path, MAX_YAML_BYTES)
    if data is None:
        raise UpgradeRefused(f"{path} is too large to read")
    document, is_json = _parsed(path, data)
    return _File(path, mount, data, document, is_json)


def _refs(document: Any, at: Steps = ()) -> Iterator[Tuple[Steps, str]]:
    """Each ``$ref`` that brings in a whole file as it is, with its place."""
    from fluid_build.contract_refs import TEXT_REF_SUFFIXES

    if isinstance(document, dict):
        ref = document.get("$ref")
        if isinstance(ref, str):
            whole = len(document) == 1 and "#" not in ref
            if whole and Path(ref).suffix.lower() not in TEXT_REF_SUFFIXES:
                yield at, ref
            return
        for key, value in document.items():
            yield from _refs(value, (*at, key))
    elif isinstance(document, list):
        for index, value in enumerate(document):
            yield from _refs(value, (*at, index))


def _with_refs(path: Path, mount: Steps) -> Iterator[_File]:
    """The file at ``path`` and each that it brings in. The composition has read them all, so
    they exist, lie inside the ref root and hold no circle."""
    read = _read(path, mount)
    yield read
    for at, ref in _refs(read.document):
        below = Path(os.path.normpath(path.resolve().parent / ref))
        yield from _with_refs(below, (*mount, *at))


def _new_document(file: _File, version: str) -> Tuple[Any, List[Move]]:
    """What ``file`` has to say afterwards, and the parts of it that move."""
    wrapped = file.document
    for step in reversed(file.mount):
        wrapped = {step: wrapped} if isinstance(step, str) else [*[None] * step, wrapped]
    depth = len(file.mount)
    moves = ext.moves(wrapped)
    if not moves:
        new = file.document
    else:
        for move in moves:
            if move.owner[:depth] != file.mount:
                raise UpgradeRefused(
                    f"{file.path}: the part at {pointer(move.source)} stands in this file, and "
                    "the extension that takes it belongs to an object of another one. Move the "
                    "part into the file of that object"
                )
        new = value_at(ext.into_extensions(wrapped)[0], file.mount)
    if not depth and isinstance(new, dict) and "fluidVersion" in new:
        new = {**new, "fluidVersion": version}
    here = [Move(m.source[depth:], m.owner[depth:], m.target) for m in moves]
    return new, here


def _json_text(text: str, new: Any) -> str:
    """``new`` as JSON in the way of ``text``: its indent, its line ends, a final newline or
    none, and what is not ASCII escaped when ``text`` had it so."""
    indented = re.search(r"\n([ \t]+)\S", text)
    indent: Any = indented.group(1) if indented else 0 if "\n" in text.strip() else None
    escaped = text.isascii() and _ESCAPED.search(text) is not None
    written = json.dumps(new, indent=indent, ensure_ascii=escaped)
    written += "\n" if text.endswith("\n") else ""
    return written.replace("\n", "\r\n" if "\r\n" in text else "\n")


def _new_bytes(file: _File, new: Any, moves: List[Move]) -> Tuple[bytes, List[str], List[str]]:
    """``(data, anew, lost)``: the new content of ``file``."""
    text = file.data.decode("utf-8")
    mark = "\ufeff" if text.startswith("\ufeff") else ""
    if file.is_json:
        written = mark + _json_text(text[len(mark) :], new)
        return written.encode("utf-8"), [WHOLE_FILE], []
    try:
        written, anew = upgrade_yaml(text, file.document, new, moves)
    except SpliceRefused as exc:
        raise UpgradeRefused(f"{file.path}: {exc}") from exc
    lost = Counter(comments_of(text[len(mark) :])) - Counter(comments_of(written[len(mark) :]))
    return written.encode("utf-8"), anew, list(lost.elements())


# ── the environments ─────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=None)
def _members() -> FrozenSet[str]:
    """The members that a contract of :data:`FROM` can have."""
    schema = Path(ext.__file__).parent / "schemas" / f"fluid-schema-{FROM}.json"
    return frozenset(json.loads(schema.read_text(encoding="utf-8"))["properties"])


@functools.lru_cache(maxsize=4096)
def _is_overlay(path: Path, stamp: Tuple[int, int, int]) -> Optional[bool]:
    """Whether the file at ``path`` can be what an environment changes: ``True`` when it holds
    members of a contract or a ``$ref`` and nothing else, ``False`` when it is a whole contract,
    ``None`` for any other file."""
    from fluid_build.loader import _parse_file

    try:
        keys = frozenset(_parse_file(path))
    except Exception:  # noqa: BLE001 - what cannot be read as an object is neither
        return None
    if _WHOLE <= keys:
        return False
    return True if keys and keys <= _members() | {"$ref"} else None


def _stamp(path: Path) -> Tuple[int, int, int]:
    """What changes when the file at ``path`` does, for what is kept of it."""
    try:
        found = path.stat()
    except OSError:
        return 0, 0, 0
    return found.st_ino, found.st_mtime_ns, found.st_size


def _kind(path: Path) -> Optional[bool]:
    """:func:`_is_overlay` of the file as it is now."""
    return _is_overlay(path, _stamp(path))


@functools.lru_cache(maxsize=4096)
def _id_at(path: Path, stamp: Tuple[int, int, int]) -> Optional[str]:
    """The ``id`` in the file at ``path``; ``None`` when it names none or cannot be read."""
    try:
        found = _read(path, ()).document.get("id")
    except Exception:  # noqa: BLE001 - what cannot be read names none
        return None
    return None if found in (None, "") else str(found)


def _of_others(contract: Path, beside: List[Path]) -> Callable[[Path], bool]:
    """Whether a file beside ``contract`` belongs to another contract: it is a whole contract
    with another ``id``, or an overlay under the name of one. A file belongs to the contract
    with the longest name it starts with; an ``id`` that is missing counts as the same one."""
    own = _id_at(contract, _stamp(contract))
    whole = {
        file.stem: own is not None and _id_at(file, _stamp(file)) not in (None, own)
        for file in beside
        if _kind(file) is False
    }

    def theirs(path: Path) -> bool:
        names = [
            stem
            for stem in (contract.stem, *whole)
            if path.stem == stem or path.stem.startswith(f"{stem}.")
        ]
        owner = max(names, key=len, default="")
        if owner == contract.stem and path.stem != owner:
            return False
        return whole.get(owner, False)

    return theirs


def _of_forge(path: Path) -> bool:
    """Whether ``path`` is a file that Forge reads for itself, which is no environment and no
    contract: the workspace file, the compute policy, or the project's configuration (the names
    of ``config_manager``), as ``.yaml`` or ``.yml``."""
    from fluid_build.compute_policy import POLICY_FILENAME
    from fluid_build.util.workspace_root import WORKSPACE_CONFIG_FILENAME

    names = (WORKSPACE_CONFIG_FILENAME, POLICY_FILENAME, "fluid.config.yaml", ".fluidrc.yaml")
    return path.suffix.lower() in (".yaml", ".yml") and path.stem in {Path(n).stem for n in names}


def _beside_it(contract: Path) -> List[Path]:
    """Each other YAML or JSON file in the folder of ``contract``, but Forge's own."""
    from fluid_build.loader import _OVERLAY_SUFFIXES

    if not contract.parent.is_dir():
        return []
    return [
        file
        for file in sorted(contract.parent.iterdir())
        if file != contract
        and file.suffix.lower() in _OVERLAY_SUFFIXES
        and file.is_file()
        and not _of_forge(file)
    ]


def _environments(contract: Path) -> List[str]:
    """Every environment that ``--env`` would find an overlay for beside ``contract``: each
    ``overlays/<env>.yaml``, each ``<contract>.<env>.yaml``, with a dot in ``<env>`` too, and
    each file ``<env>.yaml`` that can be one (:func:`_is_overlay`), such as not ``cards.yaml``,
    a whole contract, beside ``loans.yaml``. A file that belongs to another contract
    (:func:`_of_others`) is none. A name of a preview, ``pr-12``, reads no overlay."""
    from fluid_build.loader import _is_env_component, available_overlay_envs
    from fluid_build.preview_env import is_reserved_env

    found = dict.fromkeys(available_overlay_envs(contract))
    prefix = f"{contract.stem}."
    beside = _beside_it(contract)
    for file in beside:
        if file.stem.startswith(prefix):
            found.setdefault(file.stem[len(prefix) :])
        elif _kind(file):
            found.setdefault(file.stem)
    theirs = _of_others(contract, beside)
    names = [name for name in found if _is_env_component(name) and not is_reserved_env(name)]
    return [
        name
        for name in names
        if not (
            (overlay := _overlay_of(contract, name))
            and (_of_forge(overlay) or (overlay.parent == contract.parent and theirs(overlay)))
        )
    ]


def _left_alone(contract: Path) -> List[Path]:
    """The whole contracts beside ``contract`` that are no overlay of it: one under a bare name,
    and one under ``<contract>.<env>.yaml`` with another ``id``."""
    prefix = f"{contract.stem}."
    beside = _beside_it(contract)
    theirs = _of_others(contract, beside)
    return [
        file
        for file in beside
        if _kind(file) is False and (not file.stem.startswith(prefix) or theirs(file))
    ]


def _env_that_reads(contract: Path, path: Path, version: str) -> Optional[str]:
    """The name with which ``--env`` of the contract at ``contract`` reads ``path``, a whole
    contract of a version before ``version``; ``None`` when none does."""
    from fluid_build.loader import _is_env_component
    from fluid_build.preview_env import is_reserved_env

    env = path.stem.removeprefix(f"{contract.stem}.")
    if not _is_env_component(env) or is_reserved_env(env) or _overlay_of(contract, env) != path:
        return None
    return env if _older(path, version) else None


def _declared(document: Any, version: str) -> List[str]:
    """Each name in the ``environments`` block of ``document`` that ``--env`` applies once the
    contract is on ``version``."""
    from fluid_build.loader import _environments_of, _is_env_component
    from fluid_build.preview_env import is_reserved_env

    names = (name for name in _environments_of(document, version) if _is_env_component(name))
    return [name for name in names if not is_reserved_env(name)]


def _overlay_of(contract: Path, env: str) -> Optional[Path]:
    from fluid_build.loader import _overlay_candidates

    return next((p for p in _overlay_candidates(contract, env) if p.is_file()), None)


def _stray(contract: Path, env: Optional[str], overlay: Optional[Path]) -> str:
    """What to add to a refusal about ``env`` when its overlay may be none: a file that is read
    as one by its name and holds something else."""
    if env is None or overlay is None or _kind(overlay) is not None:
        return ""
    name = _one(os.path.relpath(overlay, contract.parent))
    return (
        f"\n{name} is read as the overlay of env {_one(env)}. If it is none, move it away, or "
        "give it a name that no --env reads"
    )


@dataclass
class _Now:
    """What the contract composes to before anything changes."""

    documents: Dict[Optional[str], Any]
    origins: Dict[Optional[str], Any]
    #: The overlay of each environment that has one, as named: a link is not followed.
    overlays: Dict[str, Path]
    #: Every file that was read.
    read: Dict[Path, None]


def _composed_now(contract: Path, base: Any, names: List[str], block: bool = False) -> _Now:
    """What the contract composes to for the base, which is ``base``, and each of ``names``;
    refused when one of them does not compose. An environment without an overlay is the base,
    or with ``block`` what the ``environments`` block makes of it."""
    from fluid_build.loader import compose_contract

    now = _Now({None: base.document}, {None: base.origins}, {}, dict.fromkeys(base.files))
    failed: List[Tuple[str, Optional[Path], Exception]] = []
    for name in names:
        overlay = _overlay_of(contract, name)
        try:
            composed = compose_contract(contract, name) if overlay or block else base
        except Exception as exc:  # noqa: BLE001 - said, with the others
            failed.append((name, overlay, exc))
            continue
        now.documents[name], now.origins[name] = composed.document, composed.origins
        now.read.update(dict.fromkeys(composed.files))
        if overlay:
            now.overlays[name] = overlay
    if failed:
        lines, files = "", any(overlay for _name, overlay, _why in failed)
        for name, overlay, why in failed:
            where = os.path.relpath(overlay, contract.parent) if overlay else "its block"
            reason = spelled(" ".join(str(why).split()))
            lines += f"\n   env {_one(name)} ({_one(where)}): {reason}"
            lines += _stray(contract, name, overlay)
        raise UpgradeRefused(
            "the contract does not compose for every environment, so what those say cannot be "
            f"checked:{lines}\n"
            + ("Repair it, or move the file away first" if files else "Repair that entry")
        )
    return now


# ── other contracts that read a file ─────────────────────────────────────────


def _identity(path: Path) -> Optional[Tuple[int, int]]:
    """The file itself, by whatever name it is reached."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_dev, found.st_ino


def _is_whole(path: Path) -> bool:
    """Whether the file at ``path`` is a whole contract. Its text is asked first: to parse each
    file below a folder takes long."""
    from fluid_build.util.safe_yaml import MAX_YAML_BYTES, read_bounded_file

    try:
        data = read_bounded_file(path, MAX_YAML_BYTES)
    except (OSError, RuntimeError, ValueError):
        return False
    return b"fluidVersion" in (data or b"") and _kind(path) is False


def _contracts_below(folder: Path) -> Tuple[List[Path], bool]:
    """Each file below ``folder`` that is a contract by its name, and each whole contract by
    whatever name. No link is followed. ``True`` when there are more YAML and JSON files than
    are looked at."""
    found: List[Path] = []
    looked = 0
    for top, folders, files in os.walk(folder):
        folders[:] = sorted(
            name for name in folders if not name.startswith(".") and name not in _PASSED_OVER
        )
        for name in sorted(files):
            path = Path(top) / name
            if path.suffix.lower() not in (".yaml", ".yml", ".json"):
                continue
            if looked == _MOST_FILES:
                return found, True
            looked += 1
            if path.is_symlink() or _of_forge(path):
                continue
            if name.lower().endswith(_CONTRACT_NAMES) or _is_whole(path):
                found.append(path)
    return found, False


def _named_in(starts: List[Path]) -> Iterator[Path]:
    """Each file that the text of ``starts`` names with ``$ref``, and that the text of one of
    those names: for a contract that does not compose."""
    from fluid_build.util.safe_yaml import MAX_YAML_BYTES, read_bounded_file

    pending, seen = list(starts), set()
    while pending:
        path = pending.pop()
        try:
            data = read_bounded_file(path, MAX_YAML_BYTES)
        except (OSError, RuntimeError, ValueError):
            continue
        for found in _TEXT_REF.finditer((data or b"").decode("utf-8", "replace")):
            name = next(group for group in found.groups() if group is not None).split("#", 1)[0]
            if not name or "\x00" in name:
                continue
            named = Path(os.path.normpath(path.resolve().parent / name))
            identity = _identity(named)
            if identity is not None and identity not in seen:
                seen.add(identity)
                yield named
                pending.append(named)


def _read_by(other: Path, upgraded: Path) -> Iterator[Path]:
    """Each file that the contract at ``other`` reads, for its base or an environment. An
    overlay under the name of ``upgraded``, a longer one beside it, is that contract's: its
    name alone does not make ``other`` read it."""
    from fluid_build.loader import compose_contract

    quiet = logging.getLogger(f"{__name__}.others")
    quiet.disabled = True  # what the loader notes about another contract is not this upgrade's
    starts, composed = [other], True
    for env in (None, *_environments(other)):
        overlay = _overlay_of(other, env) if env else None
        if env and overlay is None:
            continue
        if (
            overlay
            and other.parent == upgraded.parent == overlay.parent
            and len(upgraded.stem) > len(other.stem)
            and overlay.stem.startswith(f"{upgraded.stem}.")
        ):
            continue
        if overlay:
            starts.append(overlay)
            yield overlay
        try:
            yield from compose_contract(other, env, logger=quiet).files
        except Exception:  # noqa: BLE001 - then what its text names counts
            composed = False
    if not composed:
        yield from _named_in(starts)


def _check_not_shared(
    contract: Path, written: List[Path], overlays: Mapping[str, Path]
) -> List[str]:
    """Refuse when a file of ``written``, none of them the contract itself, is read by another
    contract below its folder; ``overlays`` are those of the contract, by environment. What
    could not be looked at is returned."""
    others, more = _contracts_below(contract.parent)
    prefix = f"{contract.stem}."
    folder = contract.parent / "overlays"
    # An overlay under a name of this contract is its own.
    own = [p for p in overlays.values() if p.parent == folder or p.stem.startswith(prefix)]
    ours = {_identity(path) for path in (contract, *own)}
    targets = {_identity(path): path for path in written}
    shared: List[str] = []
    taken: Dict[Path, List[Path]] = {}
    for other in others:
        identity = _identity(other)
        if identity in ours:
            continue
        read = {_identity(path) for path in _read_by(other, contract)}
        for found, path in targets.items():
            if found not in read:
                continue
            name = _one(os.path.relpath(path, contract.parent))
            if found != identity:
                shared.append(f"{name} is read by {_one(os.path.relpath(other, contract.parent))}")
                taken.setdefault(path, []).append(other)
            elif _kind(other) is False:
                shared.append(f"{name} is a whole contract of its own")
                taken.setdefault(path, [])
    if shared:
        listed = "".join(f"\n   {line}" for line in shared)
        # The environment of each file that is read by its name and not by a ``$ref``.
        named = {p: env for env, p in overlays.items() if p.parent == folder or p.stem == env}
        advice = []
        for path, readers in taken.items():
            env = named.get(path)
            if env is None:
                continue
            name = _one(os.path.relpath(path, contract.parent))
            copies = [f"{c.stem}.{env}{path.suffix}" for c in (contract, *readers[:1])]
            advice.append(
                f"Give each contract its own copy of {name} under <contract>.{_one(env)}"
                f"{path.suffix}, such as {_one(' and '.join(copies))}, and remove {name}"
            )
        rest = [_one(os.path.relpath(p, contract.parent)) for p in taken if p not in named]
        if rest:
            advice.append(
                f"Give {_one(contract.name)} a copy of its own of {', '.join(rest)} first, then "
                "upgrade it"
            )
        raise UpgradeRefused(
            f"these files have to change and belong to another contract too:{listed}\nThat "
            "contract would stop working. " + ". ".join(advice)
        )
    if not more:
        return []
    return [
        f"Only the first {_MOST_FILES} YAML and JSON files below the folder were looked at for "
        "other "
        "contracts that read a file written here; there are more."
    ]


# ── what is printed ──────────────────────────────────────────────────────────


def _commented_secrets(text: str) -> Iterator[str]:
    """Each value that a comment writes below the name of a credential, such as ``# password:``
    and then ``#   the value``: the masking of a line sees no name beside it."""
    from fluid_build.observability.secret_redactor import collect_secret_values

    name, depth = "", 0
    for line in text.splitlines():
        comment = line.lstrip()
        if not comment.startswith("#"):
            name = ""
            continue
        body = comment[1:]
        indent = len(body) - len(body.lstrip())
        if name and indent > depth and body.strip():
            yield from collect_secret_values({name: body.strip().lstrip("- ").strip("\"'")})
            continue
        opened = _COMMENTED_NAME.fullmatch(body)
        name, depth = (opened.group(1), indent) if opened else ("", 0)


def _secrets(documents: List[Any], texts: List[str]) -> Tuple[str, ...]:
    """Each credential value in ``documents``, each line of it, and each line of ``texts`` that
    writes one: a value on a line of its own has no name beside it that would mask it."""
    from fluid_build.observability.secret_redactor import collect_secret_values

    values = {value for document in documents for value in collect_secret_values(document)}
    commented = {value for text in texts for value in _commented_secrets(text)}
    if not values:
        return tuple(sorted(commented))
    written = {line for value in values for line in value.splitlines()}
    written.update(json.dumps(value, ensure_ascii=False)[1:-1] for value in values)
    written.update(json.dumps(value)[1:-1] for value in values)
    for text in texts:
        try:
            for token in yaml.scan(text):
                if isinstance(token, yaml.ScalarToken) and token.value in values:
                    own = text[token.start_mark.index : token.end_mark.index].splitlines()
                    # The first line of a block scalar is its header.
                    written.update(own[1:] if token.style in ("|", ">") else own)
        except yaml.YAMLError:
            continue
    lines = {line.strip() for line in written}
    lines |= {line.strip("\"'").rstrip("\\") for line in lines}
    return tuple(sorted(values | commented | (lines - {""})))


def _hidden(text: str, secrets: Tuple[str, ...]) -> str:
    """``text`` with each of ``secrets`` masked."""
    from fluid_build.observability.secret_redactor import redact_known_values

    return redact_known_values(text, extra=secrets) if secrets else text


# ── checks of the new files ──────────────────────────────────────────────────


def _composed(
    upgrade_to: Path,
    read: Collection[Path],
    new: Mapping[Path, Any],
    data: Mapping[Path, bytes],
    contract: Path,
    envs: List[Optional[str]],
) -> Dict[Optional[str], Any]:
    """What the new files compose to for each of ``envs``, before one of them is written."""
    from fluid_build.loader import compose_contract, compose_document

    overlays = {env: _overlay_of(upgrade_to, env) if env else None for env in envs}
    in_memory = {contract, *(p for p in overlays.values() if p)}
    composed: Dict[Optional[str], Any] = {}
    if all(path in in_memory for path in data):
        for env, overlay in overlays.items():
            layer = None
            if overlay is not None:
                layer = new[overlay] if overlay in new else _read(overlay, ()).document
            composed[env] = compose_document(
                copy.deepcopy(new[contract]),
                upgrade_to.parent,
                overlay=copy.deepcopy(layer),
                overlay_dir=overlay.resolve().parent if overlay else None,
                env=env,
            ).document
        return composed
    # A file that the contract names changes too: compose from a copy of all of them.
    root = Path(os.path.commonpath([str(p.parent) for p in read]))
    with tempfile.TemporaryDirectory() as folder:
        copied = Path(folder).resolve()
        for path in read:
            place = copied / path.relative_to(root)
            place.parent.mkdir(parents=True, exist_ok=True)
            place.write_bytes(data[path] if path in data else path.read_bytes())
        # An overlay or a ``$ref`` file that is a link stands in the copy as a link too.
        for path in dict.fromkeys((*new, *filter(None, overlays.values()))):
            leads = path.resolve()
            if leads != path and root in path.parents:
                place = copied / path.relative_to(root)
                place.parent.mkdir(parents=True, exist_ok=True)
                place.symlink_to(copied / leads.relative_to(root))
        for env in envs:
            composed[env] = compose_contract(
                copied / contract.relative_to(root), env, ref_root=copied
            ).document
    return composed


def _with_the_version_alone(
    contract: Path,
    files: Mapping[Path, _File],
    read: Collection[Path],
    old: Mapping[Optional[str], Any],
    version: str,
) -> Dict[Optional[str], Any]:
    """What the old files compose to for each environment when nothing of them changes but the
    version: :data:`FROM` passes over the ``environments`` block, and ``version`` applies it."""
    if not any("environments" in document for document in old.values()):
        return dict(old)
    new = {path: file.document for path, file in files.items()}
    data: Dict[Path, bytes] = {}
    for path, file in files.items():
        if not file.mount and isinstance(file.document, dict) and "fluidVersion" in file.document:
            new[path] = {**file.document, "fluidVersion": version}
            data[path] = _new_bytes(file, new[path], [])[0]
    try:
        return _composed(contract, read, new, data, contract, list(old))
    except Exception as exc:  # noqa: BLE001 - reported; nothing is written
        raise UpgradeRefused(
            f"{version} applies the environments block of the contract, which {FROM} passes "
            f"over, and that would stop: {exc}"
        ) from exc


def _stripped(node: Any) -> Any:
    """``node`` without what Forge's extensions hold."""
    if isinstance(node, list):
        return [_stripped(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: _stripped(value) for key, value in node.items()}
    held = out.get("extensions")
    if isinstance(held, dict):
        out["extensions"] = {k: v for k, v in held.items() if k not in ext.names()}
        if not out["extensions"]:
            del out["extensions"]
    return out


def _check_engines(old: Any, new: Any) -> Optional[Steps]:
    """The first place where the engines would read something else from ``new`` than from
    ``old``; ``None`` when there is none."""
    read = _stripped(ext.for_engines(new))
    wanted = _stripped(old)
    for name in ("fluidVersion", "requiredExtensions", ext.READ_MARK):
        read.pop(name, None)
        wanted.pop(name, None)
    return first_difference(read, wanted)


def _schema_errors(manager: Any, contract: Any) -> List[str]:
    """What ``fluid validate`` says against ``contract``, which it reads as every command does."""
    from fluid_build import _column_type_gate
    from fluid_build._contract_loader import (
        _normalize_contract_aliases,
        _normalize_map_keys,
        _normalize_singular_build_key,
    )
    from fluid_build._open_names import findings

    read = _normalize_contract_aliases(copy.deepcopy(contract))
    read = _normalize_map_keys(_normalize_singular_build_key(read))
    errors = list(manager.validate_contract(read, offline_only=True).errors)
    errors += [message for _path, message in _column_type_gate.unread_types(read)]
    return errors + [str(unknown) for unknown in findings(read)]


def _check_place(contract: Path, path: Path) -> None:
    """Refuse a file that is not the contract's own to write: outside its folder, or reached
    through a symbolic link."""
    from fluid_build.util.own_files import check_folder

    folder = contract.parent
    if folder not in path.parents:
        raise UpgradeRefused(
            f"{path}, which has to change, stands outside the folder of the contract; other "
            "contracts may read it, so it is not written"
        )
    for part in (path, *path.parents):
        if part == folder:
            break
        if part.is_symlink():
            raise UpgradeRefused(f"{part} is a symbolic link; upgrade writes no file through one")
    check_folder(path)


# ── the plan of an upgrade ───────────────────────────────────────────────────


def _check_version(found: Any, version: str) -> bool:
    """``True`` when a contract of ``found`` has something to upgrade, ``False`` when it is at
    ``version`` already; refused for any other."""
    key = order_key(found)
    if found in (None, ""):
        raise UpgradeRefused("the contract names no fluidVersion")
    if key == order_key(version):
        return False
    if key == order_key(FROM):
        return True
    if older_than(found, FROM):
        raise UpgradeRefused(
            f"the contract is on fluidVersion {str(found)[:64]}. Move it to {FROM} first: set "
            f"fluidVersion: {FROM}, then run fluid validate"
        )
    raise UpgradeRefused(why_preview_replaced(found) or why_no_schema(str(found)[:64]))


def _check_format(contract: Path, target: Path) -> None:
    """Refuse a ``--out`` name of another format than the contract's."""
    suffix = target.suffix.lower()
    if suffix not in (".json", ".yaml", ".yml"):
        return
    is_json = _read(contract, ()).is_json
    if is_json != (suffix == ".json"):
        have, want = ("JSON", "YAML") if is_json else ("YAML", "JSON")
        raise UpgradeRefused(
            f"the contract is {have} and {_one(target.name)} names a {want} file; upgrade does "
            f"not change the format. Give --out a name that ends in .{have.lower()}"
        )


def _check_names(document: Any, version: str) -> None:
    """Refuse a name in the ``environments`` block that YAML read as true or false: ``--env``
    would not find it once ``version`` applies the block."""
    from fluid_build.loader import _unquoted_names

    said = _unquoted_names(document, version)
    if said:
        raise UpgradeRefused(" ".join(said.values()).rstrip("."))


def _names_of(contract: Path, base: Any, version: str) -> List[str]:
    """Every environment of the contract at ``contract``, which composes to ``base``."""
    return list(dict.fromkeys([*_environments(contract), *_declared(base.document, version)]))


def _why_not_today(contract: Path, base: Any, env: str) -> str:
    """Why the contract at ``contract``, which composes to ``base``, is not valid today with
    ``--env env``; ``""`` when nothing says so that it does not say without it."""
    from fluid_build.loader import compose_contract
    from fluid_build.schema_manager import FluidSchemaManager

    try:
        document = compose_contract(contract, env).document
    except Exception as exc:  # noqa: BLE001 - that is the reason
        return " ".join(str(exc).split())
    manager = FluidSchemaManager()
    of_the_base = set(_schema_errors(manager, base.document))
    errors = [e for e in _schema_errors(manager, document) if e not in of_the_base]
    return _hidden(errors[0], _secrets([document], [])) if errors else ""


def _today(
    contract: Path, base: Any, version: str, names: List[str]
) -> Tuple[List[str], List[str]]:
    """``(names, said)``: those of ``names`` that are environments of the contract, and one line
    for each file with a bare name, ``<env>.yaml``, that is none, since the contract is not
    valid with it today. A file in ``overlays/`` or under the name of the contract, and a name
    of the ``environments`` block, is an environment by that."""
    from fluid_build.loader import _OVERLAY_SUFFIXES

    declared = set(_declared(base.document, version))
    kept: List[str] = []
    said: List[str] = []
    for name in names:
        overlay = _overlay_of(contract, name)
        bare = overlay and overlay.parent == contract.parent and overlay.stem == name
        named = name in declared or any(
            (contract.parent / f"{contract.stem}.{name}{suffix}").is_file()
            for suffix in _OVERLAY_SUFFIXES
        )
        why = _why_not_today(contract, base, name) if bare and not named else ""
        if overlay and why:
            said.append(
                f"Left alone: {_one(overlay.name)} is read by --env {_one(name)}, and the "
                f"contract is not valid with it today ({_one(why)[:200]}), so it is taken for "
                "no environment. If you meant it as one, repair it"
            )
        else:
            kept.append(name)
    return kept, said


def _older(path: Path, version: str) -> bool:
    """Whether the file at ``path`` names a fluidVersion that comes before ``version``."""
    try:
        found = _read(path, ()).document.get("fluidVersion")
    except Exception:  # noqa: BLE001 - what cannot be read names none
        return False
    return older_than(found, version)


def _is_whole_overlay(contract: Path, path: Path) -> bool:
    """Whether ``path`` is ``<contract>.<env>.yaml``, an overlay of ``contract`` by its name, and
    a whole contract with its ``id``."""
    return (
        path != contract
        and path.parent == contract.parent
        and path.stem.startswith(f"{contract.stem}.")
        and _kind(path) is False
        and not _of_others(contract, _beside_it(contract))(path)
    )


def _check_newest(contract: Path, base: Any, version: str) -> List[str]:
    """Refuse a contract on ``version`` already, which composes to ``base``, that does not pass
    what a contract that was upgraded passes. A whole contract of an older version under a name
    of an overlay is no error of this one, nor is an overlay under its name: what is to be said
    about each such contract, and about each file that is no environment, is returned."""
    from fluid_build.schema_manager import FluidSchemaManager

    found, said = _today(contract, base, version, _names_of(contract, base, version))
    older = []
    for name in found:
        overlay = _overlay_of(contract, name)
        if overlay and _is_whole_overlay(contract, overlay) and _older(overlay, version):
            older.append((name, overlay))
    theirs = tuple(f"{path.stem}." for _name, path in older)
    names = [
        name
        for name in found
        if not (
            (overlay := _overlay_of(contract, name))
            and overlay.parent == contract.parent
            and (overlay.stem.startswith(theirs) or (name, overlay) in older)
        )
    ]
    # One with another id is no environment of this contract, and --env reads it all the same.
    prefix = f"{contract.stem}."
    for path in _left_alone(contract):
        if path.stem.startswith(prefix) and (env := _env_that_reads(contract, path, version)):
            older.append((env, path))
    now = _composed_now(contract, base, names, block=True)
    manager = FluidSchemaManager()
    masked = _secrets(list(now.documents.values()), [])
    wrong: List[str] = []
    for env, document in now.documents.items():
        where = f"env {_one(env)}: " if env else ""
        found = document.get("fluidVersion")
        if found in (None, "") or order_key(found) != order_key(version):
            wrong.append(f"{where}fluidVersion is {_one(str(found)[:64])}")
        else:
            errors = _schema_errors(manager, document)
            wrong += [f"{where}{_hidden(error, masked)}" for error in errors]
    if wrong:
        listed = "".join(f"\n   {line}" for line in wrong[:20])
        listed += "".join(_stray(contract, env, path) for env, path in now.overlays.items())
        raise UpgradeRefused(
            f"the contract is on fluidVersion {version} already, and does not pass the checks "
            f"of that version:{listed}\nRun fluid validate on it, with --env for an environment "
            "named above, and repair what it says"
        )
    for env, path in older:
        said.append(
            f"Left alone: {_one(path.name)} is a whole contract on an older version. --env "
            f"{_one(env)} of {_one(contract.name)} reads it too, and does not work as it is. "
            "It is upgraded by a call of its own."
        )
    return said


def _to_move(contract: Path, base: Any, version: str, names: List[str]) -> _Now:
    """What the contract, which composes to ``base``, composes to for each of ``names``;
    refused when one of them cannot be moved to ``version``."""
    now = _composed_now(contract, base, names)
    for env, document in now.documents.items():
        if env:
            try:
                _check_version(document.get("fluidVersion"), version)
            except UpgradeRefused as refused:
                stray = _stray(contract, env, now.overlays.get(env))
                raise UpgradeRefused(f"for env {env}, {refused}{stray}") from refused
    _check_can_move(now.documents, version)
    return now


def _compared(
    contract: Path,
    target: Path,
    version: str,
    now: _Now,
    files: Mapping[Path, _File],
    new: Mapping[Path, Any],
    data: Mapping[Path, bytes],
    said: Mapping[Optional[str], Any],
    lists: Mapping[Optional[str], List[str]],
) -> Dict[Optional[str], Any]:
    """Refuse unless each environment composes from the new files, ``new`` as documents and
    ``data`` as the bytes of those that change, to what it ``said`` before, moved, with its
    list of ``lists``, and passes the checks of ``version``. Returns what each has to say."""
    from fluid_build.schema_manager import FluidSchemaManager

    expected: Dict[Optional[str], Any] = {}
    of_the_base = list(_written_empties(now.documents[None]))
    for env, document in said.items():
        wanted = _upgraded(document, version, lists[env])
        overlay = now.overlays.get(env or "")
        of_the_env = [
            path
            for file in (_with_refs(overlay, ()) if overlay else ())
            if not file.mount
            for path in _written_empties(file.document)
        ]
        # An empty object inside a part that moves goes with the part.
        moving = [move.source for move in ext.moves(document)]
        for path in (*of_the_base, *of_the_env):
            if not any(path[: len(source)] == source for source in moving):
                wanted = _with_empty(wanted, document, path)
        expected[env] = wanted
    try:
        built = _composed(target, list(now.read), new, data, contract, list(expected))
    except Exception as exc:  # noqa: BLE001 - reported; nothing is written
        raise UpgradeRefused(f"the new contract would not compose: {exc}") from exc
    for env, wanted in expected.items():
        origins = now.origins.get(env)
        _check_says_the_same(env, said[env], wanted, built[env], contract, target, origins)
    manager = FluidSchemaManager()
    for env, document in built.items():
        errors = _schema_errors(manager, document)
        if errors:
            where = f" for env {env}" if env else ""
            masked = _secrets([document, *now.documents.values()], [])
            listed = "".join(f"\n   {_hidden(error, masked)}" for error in errors[:20])
            stray = _stray(contract, env, now.overlays.get(env or ""))
            raise UpgradeRefused(
                f"the new contract{where} does not pass the checks of fluidVersion "
                f"{version}:{listed}{stray}"
            )
    return expected


def _check_as_its_own(
    contract: Path, other: Path, version: str, data: Mapping[Path, bytes]
) -> None:
    """``other`` is an overlay of ``contract`` by its name and a whole contract. Refuse unless the
    bytes of ``data`` are right for it as that contract too, in each of its own environments."""
    from fluid_build.loader import compose_contract

    try:
        base = compose_contract(other)
        _check_version(base.document.get("fluidVersion"), version)
        _check_names(base.document, version)
        names, _said = _today(other, base, version, _names_of(other, base, version))
        now = _to_move(other, base, version, names)
        files = {
            file.path: file
            for start in dict.fromkeys((other, *now.overlays.values()))
            for file in _with_refs(start, ())
        }
        new = {
            path: _parsed(path, data[path])[0] if path in data else file.document
            for path, file in files.items()
        }
        written = {path: new for path, new in data.items() if path == other or path in now.read}
        said = _with_the_version_alone(other, files, list(now.read), now.documents, version)
        lists, _given = _environment_lists(other, version, said, now.overlays, new)
        _compared(other, other, version, now, files, new, written, said, lists)
    except Exception as exc:  # noqa: BLE001 - whatever stops it, nothing is written
        env = _one(other.stem[len(contract.stem) + 1 :])
        raise UpgradeRefused(
            f"{_one(other.name)} is read by --env {env} of {_one(contract.name)}, and is a whole "
            f"contract of its own. As that contract the upgrade would not be right: {exc}\n"
            "Give it an id of its own, which makes it and the overlays under its name another "
            "contract, or move its overlay, then upgrade each of the two by itself"
        ) from exc


def plan_upgrade(
    contract: Path, out: Optional[Path] = None, said_of_newest: Optional[List[str]] = None
) -> Optional[Upgrade]:
    """What the upgrade of the contract at ``contract`` writes, with ``out`` the file to write
    in its place; ``None`` when it is at the newest version already. Nothing is written. Then
    ``said_of_newest`` gets what :func:`_check_newest` says.

    Raises:
        UpgradeRefused: the contract cannot be upgraded, or is at the newest version already
            and does not pass its checks.
    """
    from fluid_build.loader import compose_contract

    contract = contract.resolve()
    target = Path(os.path.abspath(out)) if out else contract
    version = target_version()
    base = compose_contract(contract)
    newest = not _check_version(base.document.get("fluidVersion"), version)
    _check_names(base.document, version)
    if newest:
        lines = _check_newest(contract, base, version)
        if said_of_newest is not None:
            said_of_newest.extend(lines)
        return None
    if out and os.path.lexists(target):
        raise UpgradeRefused(
            f"{target} already exists; upgrade writes over no other file. To change the "
            "contract itself, use --write"
        )
    if out:
        _check_format(contract, target)

    # Every environment, what it composes to now, and the files it reads.
    found = _names_of(contract, base, version)
    if out:
        found = list(dict.fromkeys([*found, *_environments(target)]))
    found, no_environments = _today(contract, base, version, found)
    now = _to_move(contract, base, version, found)
    old = now.documents
    files: Dict[Path, _File] = {}
    new: Dict[Path, Any] = {}
    parts: Dict[Path, List[Move]] = {}
    moves: List[Tuple[Path, str, str]] = []
    for start in (contract, *dict.fromkeys(now.overlays.values())):
        for file in _with_refs(start, ()):
            document, here = _new_document(file, version)
            if file.path in new and not same(new[file.path], document):
                raise UpgradeRefused(
                    f"{file.path} is used at two places, which need it written in two ways"
                )
            if file.path not in new:
                for move in here:
                    source = (*file.mount, *move.source)
                    goes = (*file.mount, *move.owner, *move.target)
                    moves.append((file.path, pointer(source), pointer(goes)))
            files[file.path], new[file.path], parts[file.path] = file, document, here

    said = _with_the_version_alone(contract, files, list(now.read), old, version)
    lists, given = _environment_lists(contract, version, said, now.overlays, new)
    for path, listed in given.items():
        new[path] = {**(new[path] or {}), "requiredExtensions": listed}
    changes: Dict[Path, Change] = {}
    for path, file in files.items():
        if same(file.document, new[path]):
            continue
        if out and path != contract:
            raise UpgradeRefused(
                f"{path} has to change too, and --out writes one file. Use --write to change "
                "the files of the contract"
            )
        written, anew, lost = _new_bytes(file, new[path], parts[path])
        place = target if path == contract else path
        changes[path] = Change(place, None if out else file.data, written, path, anew, lost)
        if not out:
            _check_place(contract, path)
    if out and contract not in changes:
        raise UpgradeRefused(f"{contract} does not hold its fluidVersion itself; use --write")

    # The check that decides: the new files say what the old ones said.
    data = {path: change.new for path, change in changes.items()}
    expected = _compared(contract, target, version, now, files, new, data, said, lists)
    for path in changes:
        if _is_whole_overlay(contract, path):
            _check_as_its_own(contract, path, version, data)
    notes: List[str] = []
    beside = [path for path in changes if path != contract]
    if beside:  # with --out there is none: it writes one file
        notes = _check_not_shared(contract, beside, now.overlays)
        behind = [path for path in beside if path not in now.overlays.values()]
        if behind:  # a ``$ref`` file, which a contract anywhere can name
            read = ", ".join(_one(os.path.relpath(path, contract.parent)) for path in behind)
            notes.append(
                f"A contract in another folder that reads {read} has to be upgraded too; that "
                "is not looked for."
            )
    ordered = sorted(changes.values(), key=lambda change: change.source != contract)
    in_force = {
        env: [pointer(p) for p in differences(old[env], document) if p[0] not in _OF_A_VERSION]
        for env, document in said.items()
        if env
    }
    # One that an environment of the block names is read as its overlay all the same.
    left = [
        (file, _env_that_reads(target, file, version))
        for file in _left_alone(contract)
        if file not in now.overlays.values()
    ]
    secrets_of = _secrets(
        [*old.values(), *(d for path in changes for d in (files[path].document, new[path]))],
        [data.decode("utf-8") for c in changes.values() for data in (c.old, c.new) if data],
    )
    return Upgrade(
        contract,
        target,
        version,
        ordered,
        moves,
        expected,
        in_force,
        left,
        notes,
        secrets_of,
        no_environments,
    )


def _check_says_the_same(
    env: Optional[str],
    old: Any,
    wanted: Any,
    got: Any,
    contract: Path,
    target: Path,
    origins: Any,
) -> None:
    difference = first_difference(got, wanted)
    if difference is None:
        try:
            difference = _check_engines(old, got)
        except ext.ExtensionNotRead as exc:
            difference = exc.path
    if difference is None:
        return
    overlay = _overlay_of(contract, env) if env else None
    if env and overlay and _overlay_of(target, env) != overlay:  # --out under another name
        raise UpgradeRefused(
            f"for env {_one(env)}, {_one(overlay)} belongs to the name {_one(contract.name)}: "
            f"{_one(target.name)} would not have it, and --env {_one(env)} of the new file would "
            "not say the same. Use --write to change the contract itself"
        )
    found = origins.locate(difference) if origins is not None else None
    file = found[0] if found else contract
    where = f"for env {env} ({overlay}) " if env else ""
    raise UpgradeRefused(
        f"{where}the new contract would not say the same as the old one: first difference at "
        f"{pointer(difference) or '/'}, written in {file}. Move that part by hand"
        + _stray(contract, env, overlay)
    )


# ── writing ──────────────────────────────────────────────────────────────────


def _beside(path: Path, kind: str) -> Path:
    return path.with_name(f".{path.name[:80]}.{secrets.token_hex(6)}.{kind}")


def _removed(places: List[Path]) -> List[Tuple[Path, BaseException]]:
    """Remove the files that were written beside the others; those that are left, each with
    what stopped it."""
    left: List[Tuple[Path, BaseException]] = []
    for place in places:
        try:
            place.unlink(missing_ok=True)
        except (OSError, KeyboardInterrupt) as exc:
            if os.path.lexists(place):
                left.append((place, exc))
    return left


def _replace_all(upgrade: Upgrade) -> List[Tuple[Path, BaseException]]:
    """Write every file of ``upgrade``, or none.

    Each new text, and a copy of each old one, is written beside its file first, so a full
    disk stops it before anything changes. Then each file is renamed over, the contract last,
    and the result is read back. An error or an interrupt renames the old texts back. After
    that the upgrade is done, and the copies that cannot be removed are returned.
    """
    from fluid_build.util.own_files import write_bytes

    staged: List[Tuple[Change, Path, Optional[Path]]] = []
    made: List[Path] = []
    replaced: List[Tuple[Change, Optional[Path]]] = []
    try:
        for change in reversed(upgrade.changes):
            new, kept = _beside(change.path, "new"), None
            mode = None
            if change.old is None:
                if os.path.lexists(change.path):
                    raise OSError(f"{change.path} is there now; it is not written over")
            else:
                if change.path.is_symlink() or change.path.read_bytes() != change.old:
                    raise OSError(f"{change.path} changed while it was read")
                mode = stat.S_IMODE(change.path.stat().st_mode)
                kept = _beside(change.path, "old")
            for place, data in ((new, change.new), (kept, change.old)):
                if place is None or data is None:
                    continue
                made.append(place)
                write_bytes(place, data)
                if mode is not None:
                    os.chmod(place, mode)
            staged.append((change, new, kept))
        for change, new, kept in staged:
            # Noted first: an interrupt may come right after the rename.
            replaced.append((change, kept))
            os.replace(new, change.path)
        _read_back(upgrade)
    except BaseException:
        for change, kept in reversed(replaced):
            try:
                if kept is None:
                    change.path.unlink(missing_ok=True)
                elif change.path.read_bytes() != change.old:
                    os.replace(kept, change.path)
            except OSError as exc:
                if kept is not None:
                    made.remove(kept)  # the one copy of the old text stays
                _say(f"Could not put back {change.path}, its old text is in {kept}: {exc}")
        for place, why in _removed(made):
            _say(f"Could not remove {_one(place)}: {why}")
        raise
    return _removed(made)


def _read_back(upgrade: Upgrade) -> None:
    from fluid_build.loader import compose_contract

    declared = _declared(upgrade.expected[None], upgrade.version)
    for env, document in upgrade.expected.items():
        if env and env not in declared and _overlay_of(upgrade.target, env) is None:
            continue
        if not same(compose_contract(upgrade.target, env).document, document):
            raise ValueError("the files that were written do not say what was checked")


# ── the command ──────────────────────────────────────────────────────────────


def _unended(why: object) -> str:
    """``why`` without the full stop at its end, for a sentence that goes on to end itself."""
    return str(why).rstrip().rstrip(".")


def _say(text: str) -> None:
    sys.stderr.write(shown_error(text) + "\n")


def _one(value: Any) -> str:
    """``value``, a name, a path or a comment, for one printed line: masked, and each character
    that is not printable spelled, line breaks and bidi controls among them."""
    return spelled(one_line(value))


def _shown_file(upgrade: Upgrade, path: Path) -> str:
    return os.path.relpath(path, upgrade.contract.parent)


def _say_left(upgrade: Upgrade) -> None:
    for line in upgrade.no_environments:
        _say(line)
    if not upgrade.left:
        return
    said = "Left alone, as each is a whole contract of its own, upgraded by a call of its own:"
    for path, env in upgrade.left:
        said += f"\n   {_one(_shown_file(upgrade, path))}"
        if env:
            said += (
                f": --env {_one(env)} of {_one(upgrade.target.name)} reads it, and does not work "
                "until it is upgraded too"
            )
    if any(env for _path, env in upgrade.left):
        said += (
            "\nIf you meant such a file as that environment, upgrade it next. If you did not, "
            "leave it: that name is then no environment of this contract."
        )
    _say(said)


def _diff(upgrade: Upgrade) -> str:
    lines: List[str] = []
    for change in upgrade.changes:
        name = _one(_shown_file(upgrade, change.source))
        before = (change.old or b"").decode("utf-8").splitlines()
        after = change.new.decode("utf-8").splitlines()
        lines += difflib.unified_diff(before, after, name, name, lineterm="")
    return "".join(f"{line}\n" for line in lines)


def _summary(upgrade: Upgrade) -> None:
    from fluid_build.util.masked_values import mask_pointer

    def say(line: str) -> None:
        _say(_hidden(line, upgrade.secrets))

    def place_of(pointer: str) -> str:
        return spelled(mask_pointer(pointer))

    say(f"fluidVersion {FROM} -> {upgrade.version}")
    if upgrade.moves:
        say("Parts that move into an extension:")
    for path, source, target in upgrade.moves:
        where = "" if path == upgrade.contract else f"  (in {_one(_shown_file(upgrade, path))})"
        say(f"   {place_of(source)} -> {place_of(target)}{where}")
    for change in upgrade.changes:
        name = _one(_shown_file(upgrade, change.source))
        if change.anew:
            what = [a if a == WHOLE_FILE else f"the part at {place_of(a)}" for a in change.anew]
            say(f"{name}: written anew, its layout is not kept: {', '.join(what)}")
        if change.lost:
            say(f"{name}: {len(change.lost)} comments were not kept:")
            for comment in change.lost:
                say(f"   {_one(_hidden(comment, upgrade.secrets))[:100]}")
    in_force = {env: places for env, places in upgrade.in_force.items() if places}
    if in_force:
        say(
            f"{FROM} passes over the environments block of a contract, and {upgrade.version} "
            "applies it. So these change too:"
        )
    for env, places in in_force.items():
        more = f" and {len(places) - 5} more" if len(places) > 5 else ""
        say(f"   --env {_one(env)}: {', '.join(place_of(p) for p in places[:5])}{more}")
    for note in upgrade.notes:
        say(note)


def run(args: Any, logger: logging.Logger) -> int:
    from fluid_build.cli.security import validate_cli_path
    from fluid_build.util.own_files import check_folder
    from fluid_build.util.ref_confinement import RefResolutionError

    try:
        check_folder(args.contract)
        contract = validate_cli_path(args.contract, mode="read", file_type="contract")
        out = None
        if args.out:
            check_folder(args.out)
            validate_cli_path(args.out, mode="write", must_exist=False, file_type="output")
            out = Path(os.path.abspath(args.out))
        said_of_newest: List[str] = []
        upgrade = plan_upgrade(contract, out, said_of_newest)
    except UpgradeRefused as refused:
        _say(f"Not upgraded: {_unended(refused)}. Nothing was written.")
        return 1
    except (OSError, RuntimeError, ValueError, RefResolutionError) as exc:
        _say(f"Not upgraded: {_unended(exc)}. Nothing was written.")
        return 1

    if upgrade is None:
        name = _one(args.contract)
        _say(f"{name} is already on fluidVersion {target_version()}; nothing to change.")
        for line in said_of_newest:
            _say(line)
        return 0
    if not args.write and out is None:
        diff = _diff(upgrade)
        shown = shown_error(_hidden(diff, upgrade.secrets))
        sys.stdout.write(shown)
        sys.stdout.flush()
        _summary(upgrade)
        if shown != diff:
            _say("What looks like a credential is masked in the lines above.")
        _say("Nothing was written. Run with --write to change the files.")
        _say_left(upgrade)
        return 0
    try:
        copies = upgrade.write()
    except (OSError, RuntimeError, ValueError, RefResolutionError) as exc:
        _say(f"Not upgraded: {_unended(exc)}. The files are as they were.")
        return 1
    _summary(upgrade)
    for change in upgrade.changes:
        _say(f"Written: {_one(os.path.relpath(change.path))}")
    for place, why in copies:
        reason = "interrupted" if isinstance(why, KeyboardInterrupt) else why
        _say(
            f"The upgrade is done. A copy of an old text could not be removed ({reason}), "
            f"delete it: {_one(os.path.relpath(place))}"
        )
    _say_left(upgrade)
    logger.info("contract_upgrade_complete", extra={"files": len(upgrade.changes)})
    return 0
