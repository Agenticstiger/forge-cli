# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/loader.py
from __future__ import annotations

import contextlib
import contextvars
import copy
import logging
import os
import threading
from pathlib import Path
from typing import (
    AbstractSet,
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
    cast,
)

from fluid_build._schema_versions import at_least, from_08_on, is_known
from fluid_build.contract_refs import (
    MAX_REF_DEPTH,
    ComposeTrace,
    ContractOrigins,
    Origin,
    RefBudget,
    _is_system_path,
    find_ref_node,
    has_escaped_ref_key,
    is_pointer_node,
    is_ref_node,
    note_quiet_ref_warning,
    parse_ref,
    pointer_merge_error,
    replaces_pointer,
    resolve_file_refs,
    resolve_pointer,
    resolve_pointer_refs,
    shown_pointer,
)
from fluid_build.util.ref_confinement import (
    REF_ROOT_ENV,
    RefConfinementError,
    RefResolutionError,
    iter_external_refs,
    ref_location,
)

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None  # YAML support optional; JSON still works


__all__ = [
    # Kept for callers of 0.24.0: the resolver names, as the loader offered them.
    "_MAX_REF_DEPTH",
    "_is_ref_node",
    "_parse_ref",
    "_resolve_pointer",
    "REF_ROOT_ENV",
    "ComposedContract",
    "RefConfinementError",
    "RefResolutionError",
    "available_overlay_envs",
    "collect_origins",
    "compose_contract",
    "compose_document",
    "contract_has_refs",
    "load_overlay_fields",
    "load_contract",
    "load_with_overlay",
    "compile_contract",
    "note_missing_overlay",
    "parse_contract_text",
]

LOG = logging.getLogger("fluid.loader")


def _read_text(path: Path) -> str:
    """The text of a contract, an overlay or a workspace file.

    Read as a ``$ref`` target is (:func:`fluid_build.util.safe_yaml.read_bounded_text`):
    only a regular file, so a FIFO or a device standing in for one is refused
    instead of blocking or reading without end, and never past the 5 MiB cap
    of a YAML document, whatever the suffix.
    """
    from fluid_build.util.safe_yaml import read_bounded_text

    if not path.exists():
        raise FileNotFoundError(f"Contract/overlay not found: {path}")
    try:
        return read_bounded_text(path)
    except Exception as e:
        raise RuntimeError(f"Failed to read file {path}: {e}") from e


def _safe_yaml_load(text: str, *, name: Optional[str] = None) -> Any:
    """Parse YAML with billion-laughs (anchor-expansion) protection.

    The primary contract-ingestion path MUST cap anchor expansion and
    input size: ``yaml.safe_load`` blocks code execution but NOT the
    exponential alias blow-up, so ``fluid validate`` / ``fluid plan``
    against an untrusted contract would otherwise be a host-OOM DoS.
    Routed through :func:`fluid_build.util.safe_yaml.load_yaml_safe`.
    Imported lazily so ``loader.py`` still imports when PyYAML is absent
    (JSON-only contracts). A key written twice in one mapping is refused,
    the error naming the document by ``name``.
    """
    from fluid_build.util.safe_yaml import load_yaml_safe

    return load_yaml_safe(text, unique_keys=True, name=name)


def _json_load(text: str, *, name: Optional[str]) -> Any:
    """``json.loads``, refusing a name written twice in one object."""
    from fluid_build.util.safe_yaml import load_json_unique

    return load_json_unique(text, name=name)


def _is_duplicate_key(exc: Optional[BaseException]) -> bool:
    from fluid_build.util.safe_yaml import DuplicateKeyError

    return isinstance(exc, DuplicateKeyError)


def _parse_file(path: Path) -> Dict[str, Any]:
    """
    Parse a JSON or YAML file based on extension.
    YAML requires PyYAML; if missing, raise a helpful error.

    The root must be an object, on every entry point, raw loads included: an
    empty YAML file is ``{}``, any other root (a list, a scalar, JSON ``null``)
    is refused, naming the file.

    A key written twice in one mapping is refused, naming the file, the line
    (YAML) and the key: PyYAML and ``json`` would keep the last value and drop
    the other without a word. Every file the composition reads through here is
    held to the rule: a contract, an overlay, and ``fluid.workspace.yaml``.
    """
    suffix = path.suffix.lower()
    text = _read_text(path)
    name = str(path)
    try:
        if suffix in (".json",):
            return _object_root(_json_load(text, name=name), "JSON", path)
        if suffix in (".yaml", ".yml"):
            if yaml is None:
                raise RuntimeError(
                    "YAML parsing requires PyYAML. Install with: pip install pyyaml "
                    "or use JSON (.json) contracts."
                )
            return _object_root(_safe_yaml_load(text, name=name), "YAML", path)
        # Fallback: try JSON first, then YAML (if available)
        try:
            obj = _json_load(text, name=name)
        except Exception as exc:
            if yaml is None or _is_duplicate_key(exc):
                raise
            return _object_root(_safe_yaml_load(text, name=name), "YAML", path)
        return _object_root(obj, "JSON", path)
    except Exception as e:
        if _is_duplicate_key(e):
            # Its message names the file and the line already.
            raise RuntimeError(str(e)) from e
        raise RuntimeError(f"Failed to parse {path}: {e}") from e


def _object_root(obj: Any, kind: str, path: Path) -> Dict[str, Any]:
    """``obj``, the parsed root of ``path``, which must be an object; an empty
    YAML document is ``{}``."""
    if obj is None and kind == "YAML":
        return {}
    if not isinstance(obj, dict):
        raise ValueError(f"{kind} root must be an object/dict: {path}")
    return obj


def parse_contract_text(
    text: str, *, suffix: str = ".yaml", name: Optional[str] = None
) -> Dict[str, Any]:
    """Parse already-read contract text (JSON or YAML) into a dict.

    The on-disk path goes through :func:`_parse_file`, which reads bytes
    off disk and then dispatches on the file extension. Callers that have
    already extracted the contract bytes from elsewhere — most notably the
    ``contract.resolved.{yaml,json}`` member inside a ``.tgz`` bundle,
    which cannot be UTF-8 decoded as a whole because the archive is gzip
    binary — need the *same* parsing semantics without the disk read.

    ``suffix`` selects the parser the same way :func:`_parse_file` keys on
    ``Path.suffix``: ``.json`` → :func:`json.loads`, ``.yaml`` / ``.yml`` →
    :func:`_safe_yaml_load`. Anything else falls back to "try JSON first,
    then YAML". YAML is routed through :func:`_safe_yaml_load` so the
    billion-laughs (anchor-expansion) protection that guards the on-disk
    path applies identically to bundle-extracted contracts.

    As in a file, a key written twice in one mapping is refused, the error
    naming the text by ``name`` (the bundle member it was read from, say).
    """
    suffix = suffix.lower()
    try:
        if suffix == ".json":
            return _json_load(text, name=name)
        if suffix in (".yaml", ".yml"):
            if yaml is None:
                raise RuntimeError(
                    "YAML parsing requires PyYAML. Install with: pip install pyyaml "
                    "or use JSON (.json) contracts."
                )
            obj = _safe_yaml_load(text, name=name)
            if obj is None:
                return {}
            if not isinstance(obj, dict):
                raise ValueError("contract root must be an object/dict")
            return obj
        # Fallback: try JSON first, then YAML (if available).
        try:
            return _json_load(text, name=name)
        except Exception as exc:
            if yaml is None or _is_duplicate_key(exc):
                raise
            obj = _safe_yaml_load(text, name=name)
            if obj is None:
                return {}
            if not isinstance(obj, dict):
                raise ValueError("contract root must be an object/dict")
            return obj
    except Exception as e:
        if _is_duplicate_key(e):
            # Its message names the text (by ``name``) and the line already.
            raise RuntimeError(str(e)) from e
        raise RuntimeError(f"Failed to parse contract text: {e}") from e


#: Top-level contract lists whose items an overlay patches by identity rather
#: than by position, from fluidVersion 0.7.6 on. Kubernetes server-side apply
#: merges a list the same way (``x-kubernetes-list-map-keys``, compound keys
#: such as ``containerPort`` + ``protocol``), as does jsonmerge's
#: ``arrayMergeById``: an entry matches on every key field, and an overlay entry
#: that matches none is appended.
_OVERLAY_IDENTITY_KEYS: Dict[str, Tuple[str, ...]] = {
    "builds": ("id",),
    "exposes": ("exposeId",),
    "consumes": ("productId", "exposeId"),
}
_KEYED_OVERLAY_MERGE_SINCE = "0.7.6"
_BY_ID = _OVERLAY_IDENTITY_KEYS["exposes"]


class OverlayMergeError(ValueError):
    """An overlay entry cannot be matched to the base entry it patches."""


class EnvironmentMergeError(OverlayMergeError):
    """An entry of the contract's ``environments`` block cannot be applied."""


#: A place in a contract: object keys and list indexes, root first.
_Place = Tuple[Union[str, int], ...]


def _deep_merge(
    base: Dict[str, Any],
    overlay: Dict[str, Any],
    *,
    _root: bool = True,
    _at: _Place = (),
    _trace: Optional[ComposeTrace] = None,
    _whole_lists: bool = False,
) -> Dict[str, Any]:
    """
    Recursively merge overlay into base.

    - Dicts (both sides): merged key-by-key recursively.
    - List of dicts (both sides): each overlay entry is a partial patch,
      deep-merged into a base entry. ``builds``, ``exposes`` and ``consumes``
      at the top of a contract whose fluidVersion is 0.7.6 or later are matched
      by identity (``builds[].id``, ``exposes[].exposeId``, ``consumes[]`` by
      ``productId`` + ``exposeId``) when the base entries carry unique ones; an
      overlay entry that matches nothing is appended. Any other list of dicts
      is merged by position, and extra overlay entries are appended. See
      :func:`_merge_dict_list`.
    - Scalar lists / mismatched types: overlay value replaces base value entirely.
    - A same-document pointer (``{$ref: "#/..."}``) over an object of the base
      is refused (:class:`RefResolutionError`): it is resolved only after the
      merge, so merging it would put its ``$ref`` beside the base's keys. Where
      the base has no object, it replaces, as any value does; over a bare
      pointer of the base it replaces too, and the pointer pass refuses it if
      that one named an object (:func:`fluid_build.contract_refs.replaces_pointer`).

    ``_at`` is where ``base`` sits in the contract. ``_trace``, the trace of
    the composition the merge is part of, names a refused pointer where it was
    written and keeps the pointers a pointer replaced. With ``_whole_lists`` a
    list replaces a list, one of dicts too: the rule of the contract's own
    ``environments`` block (:func:`_apply_environment`).
    """
    if is_pointer_node(overlay):
        # Only the overlay's root gets here: below it, _merge_object decides.
        raise _pointer_merged(overlay, _at, _trace)
    keyed = _root and _keyed_overlay_merge(base, overlay)
    contract_id = str(base.get("id") or "the contract") if _root else ""
    for k, v in overlay.items():
        if _whole_lists and not (isinstance(base.get(k), dict) and isinstance(v, dict)):
            base[k] = v
            continue
        if k in base and is_pointer_node(base[k]) and _object_list(v):
            # Matched by id, or merged by position, into what the pointer names:
            # that exists only after the merge. A list of plain values replaces
            # it, as it replaces the value written inline.
            raise _merge_over_pointer(base[k], (*_at, k), "patches a list of objects")
        if k in base and is_pointer_node(v) and _object_list(base[k]):
            # Inline, the list it names would be merged into the base's by id or
            # by position; resolved after the merge, it could only replace it.
            raise _pointer_merged(v, (*_at, k), _trace, "the list of objects")
        if k in base and isinstance(base[k], dict) and isinstance(v, dict):
            base[k] = _merge_object(base[k], v, (*_at, k), _trace, _whole_lists)
        elif (
            k in base
            and isinstance(base[k], list)
            and isinstance(v, list)
            and v
            and all(isinstance(item, dict) for item in v)
        ):
            identity = _OVERLAY_IDENTITY_KEYS.get(k) if _root else None
            base[k] = _merge_dict_list(
                k,
                base[k],
                v,
                identity,
                keyed=keyed,
                contract_id=contract_id,
                at=(*_at, k),
                trace=_trace,
            )
        else:
            base[k] = v
    return base


def _merge_object(
    base: Dict[str, Any],
    overlay: Dict[str, Any],
    at: _Place,
    trace: Optional[ComposeTrace],
    whole_lists: bool = False,
) -> Dict[str, Any]:
    """``overlay`` merged into ``base``, an object of the base contract at ``at``.

    An overlay pointer replaces a bare pointer of the base (kept in ``trace``
    for the pointer pass to check) and is refused over any other object.
    """
    if replaces_pointer(overlay, base):
        if trace is not None:
            trace.note_replaced(overlay, base["$ref"], overlay=True)
        return overlay
    if is_pointer_node(overlay):
        raise _pointer_merged(overlay, at, trace)
    if is_pointer_node(base):
        # The keys would go beside the pointer and be merged over what it names
        # as a merge patch, replacing its lists where the overlay merges them.
        raise _merge_over_pointer(base, at, "patches an object")
    return _deep_merge(base, overlay, _root=False, _at=at, _trace=trace, _whole_lists=whole_lists)


def _environments_of(contract: Mapping[str, Any], version: Any = None) -> Dict[str, Any]:
    """The entries of the ``environments`` block of a contract that forge-cli applies it of, by the
    name ``--env`` gives: from FLUID 0.8 on, whose text says how an entry changes the contract, for
    a version this package knows. ``version``: the contract's own, unless an overlay changes it.

    YAML reads a name such as ``1`` as a number, and the schema sees it as text."""
    block = contract.get("environments")
    version = contract.get("fluidVersion") if version is None else version
    if not isinstance(block, dict) or not from_08_on(version) or not is_known(version):
        return {}
    return {str(name): entry for name, entry in block.items()}


#: The names that YAML, as it is read here, takes for true and for false. To the schema, and to
#: YAML 1.2, they are text, and ``no`` is Norway.
_READ_AS = {True: ("on", "yes", "true"), False: ("no", "off", "false")}


def _unquoted_names(contract: Mapping[str, Any], version: Any = None) -> Dict[bool, str]:
    """The names in the ``environments`` block that were read as true or false, each with what to
    do. What was written is not known any more, so ``--env`` cannot find it."""
    if not _environments_of(contract, version):
        return {}
    return {
        name: f"YAML reads a name in the block 'environments' as {str(name).lower()}. Write it in "
        f'quotes, such as "{_READ_AS[name][0]}", so that every tool reads the same name.'
        for name in contract["environments"]
        if isinstance(name, bool)
    }


def has_environment(contract: Mapping[str, Any], env: str) -> bool:
    """Whether a composed contract still has the entry ``env`` in its ``environments`` block: then
    it was not composed for ``env``, and is not what ``--env`` with that name gives."""
    return env in _environments_of(contract)


def _note_unmatched_entries(contract: Mapping[str, Any]) -> None:
    """Give the :func:`collect_overlay_warnings` block each output that an environment of
    ``contract`` changes and the contract does not have."""
    sink = _OVERLAY_WARNING_SINK.get()
    if sink is None or ENVIRONMENT_ENTRY_UNMATCHED not in sink[0]:
        return
    outputs = contract.get("exposes")
    known = [
        ident[0]
        for output in (outputs if isinstance(outputs, list) else [])
        if (ident := _item_identity(output, _BY_ID))
    ]
    for said in _unquoted_names(contract).values():
        sink[1].append(OverlayWarning(ENVIRONMENT_ENTRY_UNMATCHED, said))
    for name, entry in _environments_of(contract).items():
        changes = entry.get("exposes") if isinstance(entry, dict) else None
        for i, change in enumerate(changes if isinstance(changes, list) else []):
            ident = _item_identity(change, _BY_ID)
            if ident is not None and ident[0] in known:
                continue
            said = f"the output {ident[0]!r}, which the contract does not have" if ident else "none"
            warning = OverlayWarning(
                ENVIRONMENT_ENTRY_UNMATCHED,
                f"environments.{name}.exposes[{i}] has to name an output by its exposeId, and "
                f"names {said} (it has {', '.join(known) or 'none'}). --env {name} stops on it.",
            )
            if warning not in sink[1]:
                sink[1].append(warning)


def _apply_environment(
    contract: Dict[str, Any],
    env: str,
    trace: Optional[ComposeTrace] = None,
    version: Any = None,
) -> Optional[str]:
    """Make the changes of ``environments.<env>`` in ``contract``. Returns the FLUID version they
    were made for, ``None`` when the contract has no such entry.

    By the rule of FLUID 0.8.0: an object changes member by member, an output is found by its
    ``exposeId``, and anything else, such as a list, is replaced by what is given there. The
    overlay file of ``env`` is merged after it, so the file wins. Called before the contract's
    ``#/`` pointers are resolved, as the merge of an overlay is, with the same refusals. What the
    schema says of the entry is asked once they are (:func:`_leave_out_environments`).

    Raises :class:`EnvironmentMergeError` for an entry that is no object, and for one of its
    ``exposes`` that names no output of the contract: an environment has no ``kind`` and no
    ``contract`` for one, so it cannot add it.
    """
    entries = _environments_of(contract, version)
    if is_pointer_node(contract.get("environments")) and entries:
        raise RefResolutionError(
            f"'/environments' is the '#/' pointer '{contract['environments']['$ref']}', which is "
            f"resolved only after the environment {env!r} is applied. Write the block out, or name "
            f"a file ('./environments.yaml')."
        )
    if env not in entries:
        for name, said in _unquoted_names(contract, version).items():
            if env.lower() in _READ_AS[name]:
                raise EnvironmentMergeError(said)
        return None
    applied_for = str(contract.get("fluidVersion") if version is None else version).strip()
    entry = entries[env]
    here = ("environments", env)
    if not isinstance(entry, dict):
        raise EnvironmentMergeError(f"'{shown_pointer(here)}' is not an object, so it says nothing")
    # The merge puts parts of the entry into the contract, and an overlay changes them there. The
    # block keeps the entry as it was written, for the schema.
    block = contract["environments"]
    block[next(name for name in block if str(name) == env)] = copy.deepcopy(entry)
    try:
        if is_pointer_node(entry):
            raise _pointer_merged(entry, here, trace)
        _deep_merge(
            contract,
            {k: v for k, v in entry.items() if k != "exposes"},
            _root=False,
            _trace=trace,
            _whole_lists=True,
        )
        landed = _change_outputs(contract, entry.get("exposes"), here, trace)
    except RefResolutionError as exc:
        # The refusals of an overlay's merge, in the words for this one.
        said = str(exc).replace("the overlay", "the environment")
        raise RefResolutionError(f"applying '{shown_pointer(here)}': {said}") from exc
    if trace is not None and trace.origins is not None:
        # The block itself is hidden: looking up where it was written would end here again.
        trace.origins.alias((), here, ("exposes", "environments"), patch=True)
        for i, j in landed.items():
            trace.origins.alias(("exposes", j), (*here, "exposes", i), (), patch=True)
    return applied_for


def _leave_out_environments(contract: Any, env: str, applied_for: Optional[str]) -> None:
    """Take the ``environments`` block out of a contract that is composed for ``env``, its pointers
    resolved. Where its entry was ``applied_for`` a version, the schema of that version is asked
    about the entry first, whatever version the entry has made of the contract.

    Databricks bundles do the same once a target is selected
    (``bundle/config/mutator/select_target.go`` of databricks/cli). A contract before 0.8
    keeps it: nothing is applied from its block."""
    if not isinstance(contract, dict):
        return
    if applied_for is not None:
        from fluid_build._environment_schema import entry_problems, extension_problems

        entry = _environments_of(contract, applied_for).get(env)
        problems = entry_problems(applied_for, env, entry)
        if problems:
            raise EnvironmentMergeError(
                "; ".join(problems) + ". An environment changes only what the schema of FLUID "
                f"{applied_for} names there. Nothing was applied."
            )
        problems = extension_problems(env, entry)
        if problems:
            raise EnvironmentMergeError(" ".join([*problems, "Nothing was applied."]))
    elif not from_08_on(contract.get("fluidVersion")):
        return
    contract.pop("environments", None)


def _change_outputs(
    contract: Dict[str, Any], changes: Any, here: _Place, trace: Optional[ComposeTrace]
) -> Dict[int, int]:
    """Make ``changes``, the ``exposes`` of the environment at ``here``, each in the output it
    names. Returns the index of that output for the index of each change."""
    outputs = contract.get("exposes")
    if not isinstance(changes, list) or not isinstance(outputs, list):
        return {}  # the schema's to report, of the entry or of the contract
    _refuse_pointer_entries("exposes", outputs, ("exposeId",), ("exposes",))
    known = {ident[0]: j for j, o in enumerate(outputs) if (ident := _item_identity(o, _BY_ID))}
    landed: Dict[int, int] = {}
    for i, change in enumerate(changes):
        where = f"'{shown_pointer((*here, 'exposes', i))}'"
        if is_pointer_node(change):
            raise _pointer_merged(change, (*here, "exposes", i), trace)
        ident = _item_identity(change, _BY_ID)
        if ident is None:
            raise EnvironmentMergeError(f"{where} names no exposeId, so it changes no output.")
        j = known.get(ident[0])
        if j is None:
            raise EnvironmentMergeError(
                f"{where} names the output {ident[0]!r}, and the contract has none of that name "
                f"(it has {', '.join(known) or 'none'}). An environment changes an output that "
                "is there; it cannot add one."
            )
        if j in landed.values():
            raise EnvironmentMergeError(f"{where} names the output {ident[0]!r} a second time.")
        landed[i] = j
        outputs[j] = _merge_object(dict(outputs[j]), change, ("exposes", j), trace, True)
    return landed


def _refuse_pointer_entries(
    name: str, base_items: List[Any], identity: Tuple[str, ...], at: _Place
) -> None:
    """A keyed merge cannot match a base entry written as a ``#/`` pointer: its id
    exists only after the merge, so a patch for it would land by position."""
    for i, item in enumerate(base_items):
        if is_pointer_node(item):
            by = " + ".join(identity)
            raise _merge_over_pointer(item, (*at, i), f"patches '{name}' by {by}")


def _object_list(value: Any) -> bool:
    """A non-empty list of objects: what an overlay merges entry by entry."""
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def _pointer_merged(
    node: Dict[str, Any], at: _Place, trace: Optional[ComposeTrace], what: str = "the object"
) -> RefResolutionError:
    """The refusal of the overlay pointer ``node`` over the base's object (or list
    of objects, ``what``) at ``at``, named where it was written when ``trace`` knows it."""
    site = trace.pointer_site(node) if trace is not None else None
    written = ref_location(shown_pointer(site[1]), site[0]) if site else "in the overlay"
    into = f"{what} the base contract has at '{shown_pointer(at)}'" if at else "the base"
    return pointer_merge_error(node, written, into)


def _merge_over_pointer(pointer: Dict[str, Any], at: _Place, what: str) -> RefResolutionError:
    """The refusal of an overlay merged over the base's ``#/`` pointer at ``at``.

    The pointer is resolved only after the overlay is merged, so the overlay
    cannot see what it names: matched by id, it would be matched by position;
    a list over it would replace what it names whole.
    """
    return RefResolutionError(
        f"the overlay {what} at '{shown_pointer(at)}', where the base contract has the "
        f"'#/' pointer '{pointer.get('$ref')}'; a pointer names a place in the composed "
        f"contract and is resolved only after the overlay is merged, so the overlay cannot "
        f"see what it names. Write that part of the base out, or name a file "
        f"('./part.yaml#/...'), which is read before the merge."
    )


def _keyed_overlay_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> bool:
    """True when the merged contract's fluidVersion is 0.7.6 or later."""
    version = overlay.get("fluidVersion", base.get("fluidVersion"))
    return at_least(version, _KEYED_OVERLAY_MERGE_SINCE)


def _merge_dict_list(
    name: str,
    base_items: List[Any],
    overlay_items: List[Dict[str, Any]],
    identity: Optional[Tuple[str, ...]],
    *,
    keyed: bool,
    contract_id: str = "",
    at: _Place = (),
    trace: Optional[ComposeTrace] = None,
) -> List[Any]:
    """Patch ``overlay_items`` into ``base_items``, by identity or by position.

    Merging by position retargets an overlay as soon as the base gains,
    loses or reorders an entry, without any error. From 0.7.6 a list with an
    identity key merges by it when the base's entries carry unique ones, and
    an overlay entry that names none, or names one twice, is refused: falling
    back to position would retarget it. Before 0.7.6, or when the base's ids
    are missing or repeated, the merge is by position and warns when a patch
    lands on an entry that names another id. ``at`` is where the list sits in
    the contract; ``trace`` is :func:`_deep_merge`'s.
    """
    if identity and keyed:
        _refuse_pointer_entries(name, base_items, identity, at)
    base_ids = [_item_identity(item, identity) for item in base_items] if identity else []
    overlay_ids = [_item_identity(item, identity) for item in overlay_items] if identity else []
    if identity and keyed and _unique_ids(base_ids):
        if len(base_items) > 1 or any(overlay_ids):
            return _merge_by_identity(
                name,
                identity,
                base_items,
                overlay_items,
                base_ids,
                overlay_ids,
                contract_id,
                at=at,
                trace=trace,
            )
        # At most one base entry and id-less patches: nothing else they could mean.

    if identity and len(base_items) > 1:
        _warn_positional_overlay(
            name, identity, base_items, overlay_items, keyed=keyed, contract_id=contract_id
        )
    merged = list(base_items)
    for i, overlay_item in enumerate(overlay_items):
        if i < len(merged) and isinstance(merged[i], dict):
            merged[i] = _merge_object(dict(merged[i]), overlay_item, (*at, i), trace)
        elif i < len(merged):
            merged[i] = overlay_item
        else:
            merged.append(overlay_item)
    return merged


def _merge_by_identity(
    name: str,
    keys: Tuple[str, ...],
    base_items: List[Any],
    overlay_items: List[Dict[str, Any]],
    base_ids: List[Optional[Tuple[str, ...]]],
    overlay_ids: List[Optional[Tuple[str, ...]]],
    contract_id: str = "",
    *,
    at: _Place = (),
    trace: Optional[ComposeTrace] = None,
) -> List[Any]:
    key_label = " + ".join(keys)
    seen: Dict[Tuple[str, ...], int] = {}
    for i, ident in enumerate(overlay_ids):
        if ident is None:
            raise OverlayMergeError(
                f"the overlay's {name}[{i}] names no {key_label}. In a contract whose "
                f"fluidVersion is 0.7.6 or later, every overlay entry of {name} names the "
                f"{key_label} of the entry it patches, or of a new entry to add."
            )
        if ident in seen:
            raise OverlayMergeError(
                f"the overlay's {name}[{seen[ident]}] and {name}[{i}] both name "
                f"{key_label} {'/'.join(ident)}; patch each entry once."
            )
        seen[ident] = i
    merged: List[Any] = list(base_items)
    position = {ident: i for i, ident in enumerate(base_ids)}
    for ident, overlay_item in zip(overlay_ids, overlay_items, strict=True):
        i = position.get(ident)
        if i is None:
            # A new entry, or a patch whose id has a typo: say which.
            _warn_once(
                "overlay_entry_added",
                name,
                None,
                "overlay_entry_added: the overlay for %s adds %s %s %s, which the base does "
                "not have (the base has %s). If it was meant to patch one of those, fix its %s.",
                contract_id,
                name,
                key_label,
                "/".join(ident),
                ", ".join("/".join(b) for b in base_ids if b) or "none",
                key_label,
            )
            merged.append(overlay_item)
        else:
            merged[i] = _merge_object(dict(merged[i]), overlay_item, (*at, i), trace)
    return merged


def _item_identity(item: Any, keys: Tuple[str, ...]) -> Optional[Tuple[str, ...]]:
    if not isinstance(item, Mapping):
        return None
    values = tuple(item.get(key) for key in keys)
    if all(isinstance(value, str) and value for value in values):
        return values
    return None


def _unique_ids(ids: List[Optional[Tuple[str, ...]]]) -> bool:
    return all(ids) and len(set(ids)) == len(ids)


def _warn_positional_overlay(
    name: str,
    keys: Tuple[str, ...],
    base_items: List[Any],
    overlay_items: List[Dict[str, Any]],
    *,
    keyed: bool,
    contract_id: str = "",
) -> None:
    key_label = " + ".join(keys)
    remedy = (
        f"give every base entry of {name} a unique {key_label}"
        if keyed
        else f"set fluidVersion 0.7.6 or later to merge {name} by {key_label}"
    )
    # Only the positions both lists have: an overlay entry past the base's end is appended.
    for i, (overlay_item, base_item) in enumerate(zip(overlay_items, base_items, strict=False)):
        overlay_id = _key_fields(overlay_item, keys)
        base_id = _key_fields(base_item, keys)
        # A key field both entries name, with different values: the patch is
        # for another entry, even when the overlay names only part of the key.
        if any(k in overlay_id and k in base_id and overlay_id[k] != base_id[k] for k in keys):
            _warn_once(
                "overlay_patch_retargeted",
                name,
                i,
                "overlay_patch_retargeted: in %s, the overlay's %s[%d] names %s %s but "
                "patches the base's %s[%d], %s %s, because lists merge by position. Put "
                "the overlay's entries in the base's order, or %s.",
                contract_id,
                name,
                i,
                " + ".join(overlay_id),
                "/".join(overlay_id.values()),
                name,
                i,
                " + ".join(base_id),
                "/".join(base_id.values()),
                remedy,
            )
    if keyed:
        _warn_once(
            "overlay_merged_by_position",
            name,
            None,
            "overlay_merged_by_position: in %s, %s is merged by position, not by %s, "
            "because not every base entry carries a unique %s; %s.",
            contract_id,
            name,
            key_label,
            key_label,
            remedy,
        )


def _key_fields(item: Any, keys: Tuple[str, ...]) -> Dict[str, str]:
    """The identity fields ``item`` names, of the ones in ``keys``."""
    if not isinstance(item, Mapping):
        return {}
    return {k: item[k] for k in keys if isinstance(item.get(k), str) and item[k]}


#: Overlay merge warnings already logged by this process, each naming its
#: contract: a command that loads its contract twice (``fluid apply`` does)
#: says each once, as :func:`note_missing_overlay` does for a missing overlay.
#: Tests reset it with ``_NOTED_OVERLAY_MERGE_WARNINGS.clear()``.
_NOTED_OVERLAY_MERGE_WARNINGS: Set[str] = set()
_NOTED_OVERLAY_MERGE_WARNINGS_LOCK = threading.Lock()


class OverlayWarning(NamedTuple):
    """An overlay merge warning: its event name and its message."""

    event: str
    message: str


#: The warning that ``--env`` matched no overlay (:func:`note_missing_overlay`).
OVERLAY_NOT_FOUND = "overlay_not_found"

#: The warning that an entry of ``environments`` changes an output that is not there. ``--env``
#: with its name stops on it; a run without one only says so.
ENVIRONMENT_ENTRY_UNMATCHED = "environment_entry_unmatched"

#: Overlay warnings ``fluid validate`` and ``fluid contract-validation`` report
#: as their own warnings, and ``fluid bundle`` records, so that ``--strict``
#: fails on them: a positional patch that landed on another entry, an
#: ``--env`` that is none of the contract's environments, and an entry of its
#: ``environments`` that no ``--env`` could apply.
#: ``overlay_entry_added`` is often intended (a build only prod runs) and
#: ``--strict`` could not be silenced on it, so it stays a log line.
STRICT_OVERLAY_WARNINGS = frozenset(
    {"overlay_patch_retargeted", OVERLAY_NOT_FOUND, ENVIRONMENT_ENTRY_UNMATCHED}
)

#: The events and the list of the :func:`collect_overlay_warnings` block that
#: is running, ``None`` outside one. A context variable, as
#: ``warnings.catch_warnings`` is under Python 3.14's ``context_aware_warnings``,
#: so a load in another thread or task does not add to this block's list.
_OVERLAY_WARNING_SINK: contextvars.ContextVar[
    Optional[Tuple[AbstractSet[str], List[OverlayWarning]]]
] = contextvars.ContextVar("overlay_warning_sink", default=None)


@contextlib.contextmanager
def collect_overlay_warnings(
    events: AbstractSet[str] = STRICT_OVERLAY_WARNINGS,
) -> Iterator[List[OverlayWarning]]:
    """Hand the overlay merge warnings named in ``events`` to the caller.

    The loader logs its warnings, and a command's ``--strict`` reads its own
    findings, never the log. Inside this block a warning named in ``events`` is
    appended to the yielded list instead, once, and logged at DEBUG only: the
    caller reports it, so the terminal does not show it twice. A warning the
    block takes is not marked as said, so a later load outside a block still
    logs it. A block that raises cannot report what it took, such as a patch
    retargeted before another overlay entry failed the merge, so those
    warnings are logged here before the error propagates.
    """
    sink: List[OverlayWarning] = []
    token = _OVERLAY_WARNING_SINK.set((events, sink))
    try:
        yield sink
    except Exception:
        for warning in sink:
            _log_warning_once(warning.message, {"event": warning.event})
        raise
    finally:
        _OVERLAY_WARNING_SINK.reset(token)


def _warn_once(event: str, name: str, index: Optional[int], message: str, *args: Any) -> None:
    text = message % args
    extra: Dict[str, Any] = {"event": event, "list": name}
    if index is not None:
        extra["index"] = index
    collecting = _OVERLAY_WARNING_SINK.get()
    if collecting is not None and event in collecting[0]:
        warning = OverlayWarning(event, text)
        if warning not in collecting[1]:
            collecting[1].append(warning)
        LOG.debug("%s", text, extra=extra)
        return
    _log_warning_once(text, extra)


def _log_warning_once(text: str, extra: Dict[str, Any]) -> None:
    with _NOTED_OVERLAY_MERGE_WARNINGS_LOCK:
        if text in _NOTED_OVERLAY_MERGE_WARNINGS:
            return
        _NOTED_OVERLAY_MERGE_WARNINGS.add(text)
    LOG.warning("%s", text, extra=extra)


# ---------------------------------------------------------------------------
# $ref resolution — multi-file contract composition
# ---------------------------------------------------------------------------

# The resolver lives in ``fluid_build.contract_refs``; these names stay here for
# the callers that import them from the loader, as 0.24.0 offered them (pinned
# by tests/fragments/test_compat_gate.py), and are listed in ``__all__``.
_MAX_REF_DEPTH = MAX_REF_DEPTH
_is_ref_node = is_ref_node
_parse_ref = parse_ref
_resolve_pointer = resolve_pointer

# ``RefResolutionError`` and its confinement subclass live in
# ``fluid_build.util.ref_confinement`` (stdlib-only, shared with the bundle
# OpenAPI validator) and are re-exported here, so
# ``from fluid_build.loader import RefResolutionError`` keeps working.

_REF_ROOT_HINT = (
    f"To compose fragments from a wider tree (e.g. a monorepo's shared/ "
    f"directory), declare ref_root in the workspace's fluid.workspace.yaml, set "
    f"{REF_ROOT_ENV} to that directory, or pass ref_root= to the loader; see "
    f"docs/contract-refs.md."
)

#: The ``fluid.workspace.yaml`` key that widens the ref root of the contracts
#: under it, relative to the file (``refRoot`` is read too).
WORKSPACE_REF_ROOT_KEY = "ref_root"

#: Set by an operator to ignore every workspace ``ref_root``: a service that
#: validates uploaded contracts keeps each to its own directory. A project
#: ``.env`` cannot set it (``credentials/protected_env.py``).
IGNORE_WORKSPACE_REF_ROOT_ENV = "FLUID_IGNORE_WORKSPACE_REF_ROOT"


def _resolve_refs(
    obj: Any,
    base_dir: Path,
    *,
    ref_root: Optional[Path] = None,
    root_hint: str = _REF_ROOT_HINT,
    ignored_ref_root_env: Optional[str] = None,
    _source: Optional[Path] = None,
    _trace: Optional[ComposeTrace] = None,
) -> Any:
    """Resolve every ``$ref`` to a file in a parsed contract tree.

    See :func:`fluid_build.contract_refs.resolve_file_refs`: a ref resolves
    relative to the file that contains it, confined to ``ref_root`` (default
    ``base_dir``); a text target (``.sql``, ``.md``, ...) is its text; keys
    beside ``$ref`` are merged over its target (RFC 7386). Same-document
    ``#/...`` pointers are kept for the pointer pass. ``root_hint`` and
    ``ignored_ref_root_env`` come from :func:`_effective_ref_root`.
    """
    return resolve_file_refs(
        obj,
        base_dir,
        ref_root=ref_root,
        root_hint=root_hint,
        ignored_ref_root_env=ignored_ref_root_env,
        source=_source,
        trace=_trace,
    )


class _RefRoot(NamedTuple):
    """What :func:`_effective_ref_root` decided; each field is the
    :func:`_resolve_refs` keyword argument of the same name."""

    ref_root: Path
    #: Ends an escape error: how to widen the root, or, when
    #: ``FLUID_REF_ROOT`` was ignored, that it was and why.
    root_hint: str = _REF_ROOT_HINT
    #: The ignored ``FLUID_REF_ROOT`` value, else ``None``.
    ignored_ref_root_env: Optional[str] = None


def _effective_ref_root(
    contract_path: Path,
    contract: Any,
    ref_root: Optional[Union[str, Path]],
    *,
    reads_outside: bool = False,
    contract_dir: Optional[Path] = None,
) -> _RefRoot:
    """The directory every ``$ref`` of *contract* must stay inside.

    Default: the directory of the root contract file (symlinks resolved).
    Widened only by an explicit caller choice — the ``ref_root`` argument,
    else the ``FLUID_REF_ROOT`` environment variable — and even then the
    contract itself must live inside the wider root. A blank variable counts
    as unset (the confined default), never as "no confinement".

    The opt-in is only consulted when the contract has an external ref, or
    when ``reads_outside`` says the composition reads a file outside the
    contract's directory that no ref names (an overlay reached through a
    symlink, :func:`load_overlay_document`).

    Without either, the workspace may widen it: ``ref_root`` in the nearest
    ``fluid.workspace.yaml`` above the contract (:func:`_workspace_ref_root`),
    held to that file's own directory. That is also the root a contract gets
    when ``FLUID_REF_ROOT`` is ignored for it: the root it would get with the
    variable unset.

    The two explicit sources fail differently when the root is unusable
    (cannot be resolved, is not a directory, or does not contain the
    contract):

    * ``ref_root=`` is a choice the caller made for THIS contract, so it is a
      :class:`RefResolutionError`.
    * ``FLUID_REF_ROOT`` is process-wide: set once in a shell or a service
      container, it applies to every contract that process loads, most of
      which live elsewhere (a platform materialises each uploaded contract
      in a fresh temp directory). It is ignored for such a contract, with a
      WARNING, and the contract gets the default root: exactly the root it
      would get with the variable unset, so the fallback widens nothing and
      refs that leave the contract's directory still fail, as escapes.
      Those escape errors say the variable was ignored and why, on every
      load: the WARNING is logged once per value per process, and in a
      service it reaches the server log, not the caller.
    """
    # ``contract_dir`` is given when no file is read for the contract (the
    # in-memory API): the caller's directory is resolved, never a name under
    # it, so a symlink planted at that name cannot move the root.
    contract_dir = (
        Path(contract_dir).resolve() if contract_dir is not None else contract_path.resolve().parent
    )
    if not reads_outside and next(iter_external_refs(contract), None) is None:
        return _RefRoot(contract_dir)
    if ref_root is not None:
        explicit, origin = str(ref_root), "ref_root"
    else:
        explicit, origin = os.environ.get(REF_ROOT_ENV, "").strip(), REF_ROOT_ENV
    if not explicit:
        if ref_root is not None:
            return _RefRoot(contract_dir)
        # The root without the variable: the workspace's, else the contract's own.
        return _workspace_ref_root(contract_dir).root
    try:
        # A stale value can fail to resolve at all: ``~gone/repo`` for a
        # user that no longer exists, a symlink loop, or a parent the
        # process cannot traverse (``is_dir`` does not swallow EACCES).
        # Those are unusable roots too, and take the same path below.
        root = Path(explicit).expanduser().resolve()
        if not root.is_dir():
            # Python 3.13 stopped raising from a non-strict resolve() on a
            # symlink loop (it returns the path instead), so ask strictly: a
            # loop or an untraversable parent then reads "cannot be resolved"
            # on every version, while a plain missing directory stays
            # "is not a directory".
            try:
                Path(explicit).expanduser().resolve(strict=True)
            except FileNotFoundError:
                # A plain missing directory is reported as "not a directory"
                # just below; only a loop or a permission failure raises on.
                pass
            problem = f"{origin}={explicit!r} is not a directory (resolved to {root})"
        elif not contract_dir.is_relative_to(root):
            problem = (
                f"contract {contract_path} is outside {origin}={explicit!r} "
                f"(resolved to {root}); the ref root must contain the contract"
            )
        else:
            return _RefRoot(root)
    except (OSError, RuntimeError, ValueError) as exc:
        # The problem is followed by ". ..." in the warning and the hint.
        problem = f"{origin}={explicit!r} cannot be resolved: {str(exc).rstrip('.')}"
    if origin != REF_ROOT_ENV:
        raise RefResolutionError(problem)
    # The root without the variable, read only now: a ref_root= or a
    # FLUID_REF_ROOT that applies leaves the workspace file unread.
    unset, refused = _workspace_ref_root(contract_dir)
    _note_ref_root_env_ignored(unset.ref_root, explicit, problem)
    return _RefRoot(
        unset.ref_root,
        root_hint=(
            f"{REF_ROOT_ENV} is set but was ignored for this contract: {problem}. "
            f"{refused}To compose fragments from a wider tree, set {REF_ROOT_ENV} to a "
            f"directory that contains the contract or pass ref_root= to the "
            f"loader; see docs/contract-refs.md."
        ),
        ignored_ref_root_env=explicit,
    )


#: Ends an escape error while ``FLUID_IGNORE_WORKSPACE_REF_ROOT`` is set: the
#: default hint would suggest declaring the one setting the operator switched off.
_WORKSPACE_REF_ROOT_OFF_HINT = (
    f"{IGNORE_WORKSPACE_REF_ROOT_ENV} is set, so no workspace's ref_root applies in this "
    f"process. To compose fragments from a wider tree, set {REF_ROOT_ENV} to a directory "
    f"that contains the contract, or pass ref_root= to the loader; see docs/contract-refs.md."
)


class _WorkspaceRoot(NamedTuple):
    """What a contract's workspace makes of its ref root (:func:`_workspace_ref_root`)."""

    #: The root, and the hint its escape errors end with, that the contract
    #: gets with no ``ref_root=`` and no ``FLUID_REF_ROOT``.
    root: _RefRoot
    #: Why the workspace's ``ref_root`` was ignored for the contract, a
    #: sentence its escape errors repeat; ``""`` when it applied or none was set.
    refused: str = ""


class _WorkspaceProblem(NamedTuple):
    """Why a workspace's ``ref_root`` cannot widen anything."""

    #: What kind of problem: a word, or a ``broad_root_reason`` code.
    code: str
    #: The sentence a WARNING and an escape error give: the value, what it
    #: resolved to, and why that cannot be the root.
    text: str
    #: The declared value as a message shows it; for a file that cannot be
    #: parsed, why. With ``code`` it keys the warn-once registry, and neither
    #: names a directory, so the same mistake in a fresh directory is no new key.
    value: str


def _workspace_ref_root(contract_dir: Path) -> _WorkspaceRoot:
    """The ref root a contract in ``contract_dir`` gets from its workspace: the
    one the workspace declares, if usable, else the contract's own directory.

    ``ref_root`` in the nearest ``fluid.workspace.yaml`` above the contract,
    a path relative to that file, read at its top level or in its
    ``workspace:`` mapping (:func:`_declared_ref_root`). A project file must
    not reach outside its own tree (a project ``.env`` may not set
    ``FLUID_REF_ROOT`` for that reason), so the root must be a directory at or
    below the file's own, contain the contract, and pass the vetting the
    DuckDB sandbox gives a workspace grant: not the filesystem root, a home or
    a temp root, and not above the repository the contract is in. A workspace
    file planted higher up therefore widens nothing it does not own.

    A value that cannot be used, or a file that cannot be parsed, is ignored:
    the contract keeps its own directory, a WARNING says why
    (:func:`_note_workspace_ref_root_ignored`), and so does every escape error
    of the contract (``refused``), which is all a service's caller sees. A
    file that writes a key twice cannot be parsed (it is read as every file
    the composition reads is): its ``ref_root`` is refused, the WARNING naming
    the line and the key, rather than the last value used without a word.
    ``FLUID_IGNORE_WORKSPACE_REF_ROOT`` switches the setting off, and the
    file is then not read at all.
    """
    if os.environ.get(IGNORE_WORKSPACE_REF_ROOT_ENV, "").strip():
        return _WorkspaceRoot(_RefRoot(contract_dir, root_hint=_WORKSPACE_REF_ROOT_OFF_HINT))
    from .util.workspace_root import WORKSPACE_CONFIG_FILENAME, find_workspace_root

    own = _WorkspaceRoot(_RefRoot(contract_dir))
    try:
        found = find_workspace_root(contract_dir)
    except Exception:  # noqa: BLE001 - a tree that cannot be searched declares nothing
        return own
    if found is None:
        return own
    source = found / WORKSPACE_CONFIG_FILENAME
    try:
        workspace = _parse_file(source)
        if not isinstance(workspace, dict):
            raise ValueError(f"its root is a {type(workspace).__name__}, not a mapping")
    except Exception as exc:  # noqa: BLE001 - a file that cannot be parsed declares nothing
        why = _why_unparseable(exc, source)
        problem = _WorkspaceProblem("unparseable", f"{source.name} cannot be parsed ({why})", why)
        return _workspace_refused(contract_dir, source, problem)
    value = _declared_ref_root(workspace, source)
    if value is None:
        return own
    root = _workspace_root_or_problem(found, value, contract_dir)
    if isinstance(root, _WorkspaceProblem):
        return _workspace_refused(contract_dir, source, root)
    return _WorkspaceRoot(
        _RefRoot(
            root,
            root_hint=(
                f"The ref root {root} is the workspace's (ref_root in {source}). To compose "
                f"from a wider tree, move ref_root up, set {REF_ROOT_ENV}, or pass ref_root= "
                f"to the loader; see docs/contract-refs.md."
            ),
        )
    )


def _declared_ref_root(workspace: Mapping[str, Any], source: Path) -> Any:
    """The ``ref_root`` a parsed workspace file declares, ``None`` for none.

    Read in its ``workspace:`` mapping and at its top level: ``fluid init``
    writes the mapping with envelope keys beside it, and a flat file has only
    the top level. ``ref_root`` is read before ``refRoot``. When both places
    set it, to different values, the ``workspace:`` one is used and a WARNING
    says so (:func:`_note_workspace_ref_root_conflict`).
    """

    def declared(block: Mapping[str, Any]) -> Any:
        return block.get(WORKSPACE_REF_ROOT_KEY, block.get("refRoot"))

    top = declared(workspace)
    block = workspace.get("workspace")
    inner = declared(block) if isinstance(block, dict) else None
    if inner is None:
        return top
    # Compared as text: a YAML alias can make a value that contains itself.
    if top is not None and repr(top) != repr(inner):
        _note_workspace_ref_root_conflict(source, inner, top)
    return inner


def _workspace_refused(
    contract_dir: Path, source: Path, problem: _WorkspaceProblem
) -> _WorkspaceRoot:
    """The contract's own directory, for a workspace whose ``ref_root`` was
    ignored: the WARNING, and the sentence the contract's escape errors carry."""
    _note_workspace_ref_root_ignored(source, problem)
    refused = f"The workspace's ref_root was ignored for this contract: {problem.text} ({source}). "
    return _WorkspaceRoot(
        _RefRoot(
            contract_dir,
            root_hint=(
                f"{refused}To compose fragments from a wider tree, fix that file, set "
                f"{REF_ROOT_ENV} to a directory that contains the contract, or pass "
                f"ref_root= to the loader; see docs/contract-refs.md."
            ),
        ),
        refused,
    )


def _why_unparseable(exc: BaseException, source: Path) -> str:
    """Why ``source`` could not be parsed, in one line that quotes none of it."""
    seen = {id(exc)}
    while exc.__cause__ is not None and id(exc.__cause__) not in seen:
        exc = exc.__cause__  # the parser's own error, under the loader's wrapping
        seen.add(id(exc))
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        # A YAML syntax error prints the line it is on; name the place instead.
        what = getattr(exc, "problem", None) or "invalid YAML"
        return _shown(f"{what} at line {mark.line + 1}, column {mark.column + 1}")
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    # The file is named beside the reason already, and its directory differs
    # per upload: neither belongs in the reason.
    text = str(exc).removesuffix(f": {source}").replace(str(source), source.name)
    return _shown(text.splitlines()[0] if text.strip() else type(exc).__name__)


#: How many characters of a value from a workspace file a message shows. The
#: file may hold megabytes in its ref_root, and every escape error of a
#: contract under it repeats why that ref_root was ignored.
_SHOWN_CHARS = 200


def _shown(text: str) -> str:
    """``text`` for a message, cut after :data:`_SHOWN_CHARS` characters."""
    if len(text) <= _SHOWN_CHARS:
        return text
    return f"{text[:_SHOWN_CHARS]}... ({len(text) - _SHOWN_CHARS:,} more characters)"


def _workspace_root_or_problem(
    found: Path, value: Any, contract_dir: Path
) -> Union[Path, _WorkspaceProblem]:
    """The directory a workspace ``ref_root`` names, or why it cannot widen anything."""
    from pathlib import PurePosixPath, PureWindowsPath

    if not isinstance(value, str) or not value.strip():
        shown = _shown(repr(value))
        return _WorkspaceProblem(
            "not_a_path",
            f"ref_root must be a directory path relative to the workspace file, got {shown}",
            shown,
        )
    text = value.strip()
    shown = _shown(repr(text))

    def problem(code: str, why: str) -> _WorkspaceProblem:
        return _WorkspaceProblem(code, f"ref_root {shown} {why}", shown)

    if (
        text.startswith("~")
        or PurePosixPath(text).is_absolute()
        or PureWindowsPath(text).is_absolute()
        or PureWindowsPath(text).drive
    ):
        return problem("not_relative", "must be a path relative to the workspace file's directory")
    try:
        workspace_dir = found.resolve()
        root = (found / text).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return problem("cannot_resolve", f"cannot be resolved: {_shown(str(exc))}")
    at = _shown(str(root))
    if not root.is_relative_to(workspace_dir):
        return problem(
            "outside_workspace",
            f"resolves to {at}, outside the workspace directory {workspace_dir}; a workspace "
            f"file may only widen the root within its own tree",
        )
    try:
        is_dir = root.is_dir()
    except OSError as exc:
        # A name too long to look up, or a parent the process may not enter:
        # Python 3.13 and older raise where 3.14 answers False.
        why = exc.strerror or _shown(str(exc))
        return problem("cannot_stat", f"resolves to {at}, which cannot be read: {why}")
    if not is_dir:
        return problem("not_a_directory", f"resolves to {at}, which is not a directory")
    if not contract_dir.is_relative_to(root):
        return problem("contract_outside", f"resolves to {at}, which does not contain the contract")
    # The DuckDB sandbox's vetting of a workspace, reused so the two never
    # disagree on what a project directory is. Imported here only: most
    # contracts never get this far.
    from fluid_build.providers._duckdb_sandbox import _repository_below, broad_root_reason

    reason = broad_root_reason(root)
    if reason is not None:
        return problem(reason, f"resolves to {at}, which is too broad a root ({reason})")
    repository = _repository_below(root, contract_dir)
    if repository is not None:
        return problem(
            "outside_repository",
            f"resolves to {at}, above the repository the contract is in ({repository}); a "
            f"workspace file there would reach every checkout under it",
        )
    return root


#: The workspace ``ref_root`` problems already reported in this process, each
#: as ``(code, value)``: once per value and reason, not once per file, because
#: a service loads each upload from a fresh temp directory and a per-file key
#: would log the same mistake once per upload. A conflict between the two
#: places a file may set it is ``("conflict", used, ignored)``. Bounded by
#: :func:`_first_time`. Tests reset it with ``.clear()``.
_NOTED_WORKSPACE_REF_ROOT_IGNORED: Set[Any] = set()
#: What :data:`_NOTED_WORKSPACE_REF_ROOT_IGNORED` reports, as its cap notice names it.
_WORKSPACE_REF_ROOT = "workspace ref_root"


def _note_workspace_ref_root_ignored(source: Path, problem: _WorkspaceProblem) -> None:
    """WARN, once per value and reason per process, that a workspace's
    ``ref_root`` was ignored, why, and the file that declares it."""
    text = (
        f"workspace_ref_root_ignored: {problem.text} ({source}). Contracts under it keep their "
        f"own directory as the ref root."
    )
    extra = {
        "event": "workspace_ref_root_ignored",
        "workspace": str(source),
        "reason": problem.code,
    }
    if note_quiet_ref_warning("workspace_ref_root_ignored", str(source), text, extra):
        return  # another product's workspace, read for a few values: a DEBUG line
    key = (problem.code, problem.value)
    if not _first_time(_NOTED_WORKSPACE_REF_ROOT_IGNORED, key, _WORKSPACE_REF_ROOT):
        return
    LOG.warning(
        "%s Logged once per value and reason in this process; a later contract it is ignored "
        "for gets no warning, but its escape errors say why.",
        text,
        extra=extra,
    )


def _note_workspace_ref_root_conflict(source: Path, used: Any, ignored: Any) -> None:
    """WARN, once per pair of values per process, that a workspace file sets
    ``ref_root`` in its ``workspace:`` mapping and, to another value, at its
    top level."""
    used_text, ignored_text = _shown(repr(used)), _shown(repr(ignored))
    text = (
        f"workspace_ref_root_conflict: {source} sets ref_root to {used_text} in its workspace: "
        f"mapping and to {ignored_text} at its top level; the workspace: one is used. Keep one "
        f"of them."
    )
    extra = {"event": "workspace_ref_root_conflict", "workspace": str(source)}
    if note_quiet_ref_warning("workspace_ref_root_conflict", str(source), text, extra):
        return  # another product's workspace, read for a few values: a DEBUG line
    key = ("conflict", used_text, ignored_text)
    if _first_time(_NOTED_WORKSPACE_REF_ROOT_IGNORED, key, _WORKSPACE_REF_ROOT):
        LOG.warning("%s", text, extra=extra)


#: FLUID_REF_ROOT values already reported by :func:`_note_ref_root_env_ignored`
#: in this process. Keyed on the value alone, not the contract directory: a
#: service loads each upload from a fresh temp directory, so a per-directory
#: key would grow without bound and log once per upload. The escape errors
#: of every later contract carry their own explanation (``root_hint``).
#: Tests reset it with ``.clear()``.
_NOTED_REF_ROOT_ENV_IGNORED: Set[str] = set()
_NOTED_REF_ROOT_ENV_IGNORED_LOCK = threading.Lock()


#: How many keys one ref-root warn-once registry records. Its keys name no
#: directory, but a value can still differ per load (each upload declares its
#: own), so past this a new key is neither recorded nor warned about.
_MAX_NOTED_REF_ROOT_KEYS = 32

#: Recorded in a registry that is full, so that it says so once.
_REGISTRY_FULL = object()


def _first_time(noted: Set[Any], key: Any, what: str = REF_ROOT_ENV) -> bool:
    """Record ``key`` in a ref-root warn-once registry; ``True`` the first time.

    ``False`` for a new key once the registry holds
    :data:`_MAX_NOTED_REF_ROOT_KEYS`: the first such key logs one WARNING,
    naming ``what`` the registry reports, that later ones go unlogged. Their
    escape errors still say why their root was not widened, on every load.
    """
    with _NOTED_REF_ROOT_ENV_IGNORED_LOCK:
        if key in noted:
            return False
        if len(noted) < _MAX_NOTED_REF_ROOT_KEYS:
            noted.add(key)
            return True
        if _REGISTRY_FULL in noted:
            return False
        noted.add(_REGISTRY_FULL)
    LOG.warning(
        "ref_root_warnings_capped: %d different %s problems were logged in this process, "
        "the most it records; later ones are not, but the escape errors of the contracts "
        "they affect still say why.",
        _MAX_NOTED_REF_ROOT_KEYS,
        what,
        extra={"event": "ref_root_warnings_capped", "registry": what},
    )
    return False


def _note_ref_root_env_ignored(contract_dir: Path, value: str, problem: str) -> None:
    """WARN, once per ``FLUID_REF_ROOT`` value per process, that it does not
    apply to this contract and the root it gets without it (``contract_dir``:
    its own directory, or its workspace's ``ref_root``) is used."""
    extra = {
        "event": "ref_root_env_ignored",
        "ref_root_env": value,
        "contract_dir": str(contract_dir),
    }
    text = (
        f"ref_root_env_ignored: {problem}. Ignoring it for this contract: its $refs are "
        f"confined to {contract_dir}, the root it gets without the variable."
    )
    if note_quiet_ref_warning("ref_root_env_ignored", value, text, extra):
        return  # another product's contract, read for a few values: a DEBUG line
    if not _first_time(_NOTED_REF_ROOT_ENV_IGNORED, value):
        return
    LOG.warning(
        "%s Logged once per value in this process; a later contract it is ignored for gets "
        "no warning, but its escape errors say the variable was ignored and why.",
        text,
        extra=extra,
    )


def compile_contract(
    path: Union[str, Path],
    *,
    resolve_refs: bool = True,
    logger: Optional[logging.Logger] = None,
    ref_root: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Load a contract and resolve all ``$ref`` pointers into a single document.

    This is the explicit "bundle" / "compile" entry point — equivalent to
    ``swagger-cli bundle`` for OpenAPI specs.

    Args:
        path: Path to the root contract file.
        resolve_refs: If False, skip ref resolution (for debugging).
        logger: Optional logger for diagnostics.
        ref_root: Directory every ``$ref`` must stay inside. Default: the
            root contract's directory (or ``FLUID_REF_ROOT`` when set). Must
            contain the contract. See ``docs/contract-refs.md``.

    Returns:
        Fully resolved contract dict with no remaining ``$ref`` nodes.
    """
    log = logger or LOG
    p = Path(path).resolve()

    if not resolve_refs:
        return _parse_file(p)

    # Parsed once, by the composition: a contract without refs costs one read.
    log.info("compile_start", extra={"path": str(p)})
    compiled = compose_contract(p, ref_root=ref_root, logger=log).document
    log.info("compile_done", extra={"path": str(p)})
    return compiled


class ComposedContract(NamedTuple):
    """A contract composed from its files, as every command reads it."""

    #: The contract: every ``$ref`` resolved, the overlay merged.
    document: Dict[str, Any]
    #: The overlay merged in; ``None`` when no env was asked for or none matched.
    overlay: Optional[Path]
    #: Every file read, first-read order, resolved: the contract, its
    #: fragments, then the overlay and its fragments.
    files: Tuple[Path, ...]
    #: Which file, and line, each part of ``document`` came from.
    origins: ContractOrigins
    #: Whether the entry of ``env`` in the contract's ``environments`` block was applied.
    environment: bool = False


def compose_contract(
    contract_path: str | Path,
    env: Optional[str] = None,
    *,
    ref_root: Optional[Union[str, Path]] = None,
    logger: Optional[logging.Logger] = None,
) -> ComposedContract:
    """The contract at ``contract_path`` as every command reads it for ``env``.

    The one composition behind ``validate``, ``plan``, ``apply``, ``bundle``,
    ``generate`` and the contract API, so no two of them see different
    documents:

    1. The contract's file refs resolve (:mod:`fluid_build.contract_refs`).
    2. From FLUID 0.8 on, the contract's own ``environments.<env>`` is applied
       (:func:`_apply_environment`).
    3. The ``env`` overlay (:func:`load_overlay_document`) has its own file
       refs resolved, relative to the overlay file and confined to the same
       ref root, so an environment is composed from fragments like the base.
       Then it is merged (:func:`_deep_merge`), so its ``builds``, ``exposes``
       and ``consumes`` entries match by the ids their fragments name.
    4. Same-document pointers resolve against the result. From FLUID 0.8 on,
       a contract composed for an environment has no ``environments`` block
       left: a reader that applied another entry would mix the two.

    The overlay is never dropped: one that cannot be applied is an error. An
    ``env`` with no overlay and no entry gets the base, with the notice of
    :func:`note_missing_overlay`. The overlay is looked up beside the contract
    file a symlink leads to, where its refs resolve, and is read as a ref
    target is: a regular file inside the ref root (:func:`load_overlay_document`).

    Raises:
        RefResolutionError: a ``$ref`` cannot be resolved; the message names
            it and the file and JSON pointer it was written at. Also a ``#/``
            pointer the overlay would merge into an object of the base, and
            an overlay outside the ref root (:class:`RefConfinementError`).
        OverlayMergeError: an overlay entry cannot be matched; the message
            starts with the overlay file, and with the contract file for an
            entry of its ``environments`` block.
        ValueError: the contract or the overlay root is not an object.
        FileNotFoundError, RuntimeError: the contract cannot be read or parsed.
        CLIError: ``contract_env_invalid``, ``env`` is not an environment name.
    """
    log = logger or LOG
    path = Path(contract_path)
    contract = _parse_file(path)
    if not isinstance(contract, dict):
        raise ValueError(f"contract root must be an object/dict: {path}")
    source = path.resolve()
    found = load_overlay_document(source, env, ref_root=ref_root)
    overlay_path = found[0] if found is not None else None
    # The ref root is widened only for a contract with a ref to another file;
    # an overlay's refs count too.
    root = _effective_ref_root(path, [contract, found[1]] if found else contract, ref_root)
    trace = ComposeTrace(ContractOrigins(source))
    trace.add_file(source)
    trace.origins.add((), Origin(source, ()))
    try:
        document = _compose(
            contract,
            base_dir=source.parent,
            source=source,
            root=root,
            trace=trace,
            overlay=found[1] if found else None,
            overlay_dir=overlay_path.resolve().parent if overlay_path else None,
            overlay_source=overlay_path.resolve() if overlay_path else None,
            env=env,
        )
    except EnvironmentMergeError as exc:
        raise EnvironmentMergeError(f"{path}: {exc}") from exc
    except OverlayMergeError as exc:
        raise OverlayMergeError(f"{overlay_path}: {exc}") from exc
    if trace.environment:
        log.info("environment_applied", extra={"env": env})
    elif not env:
        _note_unmatched_entries(document)
    if overlay_path is not None:
        log.info("overlay_applied", extra={"overlay": str(overlay_path)})
    elif env and not trace.environment:
        # No overlay found. This used to be a DEBUG line, so ``--env prod``
        # with a typo'd or missing overlay silently deployed the BASE
        # contract at the default log level. Say so, once per contract/env.
        note_missing_overlay(path, env, log, contract=document)
    composed = ComposedContract(
        document, overlay_path, tuple(trace.files), trace.origins, trace.environment is not None
    )
    sink = _ORIGINS_SINK.get()
    if sink is not None:
        sink.append(composed.origins)
    return composed


def compose_document(
    document: Mapping[str, Any],
    base_dir: Path,
    *,
    overlay: Optional[Mapping[str, Any]] = None,
    overlay_dir: Optional[Path] = None,
    env: Optional[str] = None,
) -> ComposedContract:
    """``document`` composed as :func:`compose_contract` composes a contract
    file in ``base_dir``: its refs confined to the ref root such a file gets
    (``base_dir``, unless ``FLUID_REF_ROOT`` or the workspace's ``ref_root``
    widens it, by the same rules), its ``environments.<env>`` applied, the
    overlay's refs resolved against ``overlay_dir`` (default ``base_dir``).
    Neither input is modified; ``files`` lists the fragments read."""
    trace = ComposeTrace(ContractOrigins())
    layers = [document, overlay] if overlay is not None else document
    composed = _compose(
        dict(document),
        base_dir=base_dir,
        source=None,
        # No file is read for the contract itself: the root is the one a
        # contract file in ``base_dir`` would get, taken from ``base_dir``
        # itself, so a symlink at a file name inside it moves nothing.
        root=_effective_ref_root(
            base_dir / "contract.fluid.yaml", layers, None, contract_dir=base_dir
        ),
        trace=trace,
        overlay=dict(overlay) if overlay is not None else None,
        overlay_dir=overlay_dir if overlay_dir is not None else base_dir,
        overlay_source=None,
        env=env,
    )
    return ComposedContract(
        composed, None, tuple(trace.files), trace.origins, trace.environment is not None
    )


def _compose(
    contract: Dict[str, Any],
    *,
    base_dir: Path,
    source: Optional[Path],
    root: _RefRoot,
    trace: ComposeTrace,
    overlay: Optional[Dict[str, Any]],
    overlay_dir: Optional[Path],
    overlay_source: Optional[Path],
    env: Optional[str] = None,
) -> Dict[str, Any]:
    """``contract``'s file refs, then its ``environments.<env>``, then the overlay's
    merged over it, then the same-document pointers of the result: nothing that is
    a ``$ref`` is left."""
    budget = RefBudget()

    def refs(
        document: Dict[str, Any],
        directory: Path,
        file: Optional[Path],
        origins: Optional[ContractOrigins],
    ) -> Any:
        return resolve_file_refs(
            document,
            directory,
            ref_root=root.ref_root,
            root_hint=root.root_hint,
            ignored_ref_root_env=root.ignored_ref_root_env,
            source=file,
            trace=trace,
            budget=budget,
            origins=origins,
        )

    composed = refs(contract, base_dir, source, trace.origins)
    if not isinstance(composed, dict):
        # A root ``$ref`` may name a list or a scalar; a contract is an object.
        raise ValueError(
            f"contract root must be an object/dict: {source or base_dir} composes to a "
            f"{type(composed).__name__}"
        )
    layer: Any = None
    layer_origins = ContractOrigins()
    if overlay is not None and overlay_dir is not None:
        if overlay_source is not None:
            trace.add_file(overlay_source)
        # Resolved first, so a keyed merge sees the ids its fragments name.
        layer = refs(overlay, overlay_dir, overlay_source, layer_origins)
        if not isinstance(layer, dict):
            raise ValueError(
                f"Overlay root must be an object/dict: {overlay_source or overlay_dir} "
                f"composes to a {type(layer).__name__}"
            )
    if env:
        # The version the result has: an overlay can change it, and its merge goes by it too.
        version = layer.get("fluidVersion") if layer else None
        trace.environment = _apply_environment(composed, env, trace, version)
    if layer is not None:
        if trace.environment is not None:
            # The schema is asked about the entry that was applied, not about what an overlay
            # makes of the block, which the result does not have.
            layer.pop("environments", None)
        # A section that is not a list (``builds: 5``) is the schema's to report.
        lengths = {
            name: len(section) if isinstance(section := composed.get(name), list) else 0
            for name in _OVERLAY_IDENTITY_KEYS
        }
        # The trace names a refused pointer where it was written (the overlay,
        # or a fragment of it) and keeps the pointers a pointer replaced.
        try:
            composed = _deep_merge(composed, layer, _trace=trace)
        except RefResolutionError as exc:
            # Name the overlay a refusal is about, when the message cannot.
            if overlay_source is None or str(overlay_source) in str(exc):
                raise
            raise RefResolutionError(f"merging the overlay {overlay_source}: {exc}") from exc
        if trace.origins is not None:
            _note_overlay_origins(
                trace.origins, layer, layer_origins, composed, overlay_source, lengths
            )
    document = resolve_pointer_refs(composed, trace=trace, budget=budget)
    if env and (trace.environment or overlay is not None):
        _leave_out_environments(document, env, trace.environment)
    return cast(Dict[str, Any], document)


def _note_overlay_origins(
    origins: ContractOrigins,
    layer: Dict[str, Any],
    layer_origins: ContractOrigins,
    merged: Dict[str, Any],
    overlay_source: Optional[Path],
    lengths: Mapping[str, int],
) -> None:
    """Record what the overlay wrote, at the paths its entries landed on.

    An entry of a keyed list (``builds``, ``exposes``, ``consumes``) may land at
    another index than it has in the overlay: matched by id, or appended. The
    entry with the same id in the merged list is where it landed; an entry that
    names no id was merged by position. The overlay patches what the base
    wrote, except an entry it appends, which it wrote whole.
    """
    moved: Dict[str, Dict[int, int]] = {}
    for name, keys in _OVERLAY_IDENTITY_KEYS.items():
        items, landed = layer.get(name), merged.get(name)
        if not isinstance(items, list) or not isinstance(landed, list):
            continue
        # The first merged entry with each id, indexed once: a lookup per overlay
        # entry, not a scan of the merged list (quadratic for large lists).
        first: Dict[Tuple[str, ...], int] = {}
        for j, landed_item in enumerate(landed):
            landed_id = _item_identity(landed_item, keys)
            if landed_id is not None:
                first.setdefault(landed_id, j)
        moved[name] = {}
        for i, item in enumerate(items):
            ident = _item_identity(item, keys)
            moved[name][i] = first.get(ident, i) if ident is not None else i

    def move(at: Tuple[Union[str, int], ...]) -> Tuple[Union[str, int], ...]:
        if len(at) > 1 and at[0] in moved and isinstance(at[1], int):
            return (at[0], moved[at[0]].get(at[1], at[1]), *at[2:])
        return at

    if overlay_source is not None:
        origins.add((), Origin(overlay_source, (), hide=frozenset(moved), patch=True))
        for name, landing in moved.items():
            for i, j in landing.items():
                appended = j >= lengths.get(name, 0)
                origins.add((name, j), Origin(overlay_source, (name, i), patch=not appended))
    origins.extend(layer_origins, move, patch=True)


#: The :class:`ContractOrigins` of each composition inside a
#: :func:`collect_origins` block, ``None`` outside one.
_ORIGINS_SINK: contextvars.ContextVar[Optional[List[ContractOrigins]]] = contextvars.ContextVar(
    "origins_sink", default=None
)


@contextlib.contextmanager
def collect_origins() -> Iterator[List[ContractOrigins]]:
    """Hand the caller where each part of the contracts composed in the block came from.

    ``fluid validate`` loads through the CLI loader, which returns the contract
    alone; inside this block every :func:`compose_contract` call also appends
    its :class:`ContractOrigins`, so an error can name the fragment it is in.
    """
    sink: List[ContractOrigins] = []
    token = _ORIGINS_SINK.set(sink)
    try:
        yield sink
    finally:
        _ORIGINS_SINK.reset(token)


def _overlay_candidates(contract_path: Path, env: str) -> Tuple[Path, ...]:
    """
    Given a contract path and env name, return likely overlay file candidates.
    Search order (first match wins):
      1) <dir>/overlays/<env>.yaml
      2) <dir>/overlays/<env>.yml
      3) <dir>/overlays/<env>.json
      4) <dir>/<env>.yaml
      5) <dir>/<env>.yml
      6) <dir>/<env>.json
      7) <same-filename>.<env>.yaml (e.g., contract.fluid.<env>.yaml)
      8) <same-filename>.<env>.yml
      9) <same-filename>.<env>.json
    """
    d = contract_path.parent
    stem = contract_path.stem  # e.g., "contract.fluid"
    return (
        d / "overlays" / f"{env}.yaml",
        d / "overlays" / f"{env}.yml",
        d / "overlays" / f"{env}.json",
        d / f"{env}.yaml",
        d / f"{env}.yml",
        d / f"{env}.json",
        d / f"{stem}.{env}.yaml",
        d / f"{stem}.{env}.yml",
        d / f"{stem}.{env}.json",
    )


#: The environment that is the base contract by convention: ``--env dev``
#: with no dev overlay is expected, not a mistake.
BASE_ENV_BY_CONVENTION = "dev"

_OVERLAY_SUFFIXES = (".yaml", ".yml", ".json")


def available_environments(contract_path: str | Path) -> List[str]:
    """Every name that ``--env`` changes this contract for: its overlay files, and from FLUID 0.8
    on the names in its ``environments`` block. Only the files when it cannot be read."""
    names = available_overlay_envs(contract_path)
    try:
        declared = _environments_of(
            load_contract_fields(contract_path, "fluidVersion", "environments")
        )
    except Exception:  # noqa: BLE001 - whoever loads the contract says what is wrong with it
        return names
    usable = (name for name in declared if _is_env_component(name))
    return [*names, *(name for name in usable if name not in names)]


def available_overlay_envs(contract_path: str | Path) -> List[str]:
    """Environment names that DO have an overlay next to ``contract_path``.

    Covers the two unambiguous candidate shapes of :func:`_overlay_candidates`
    (``overlays/<env>.<ext>`` and ``<contract-stem>.<env>.<ext>``). The bare
    ``<dir>/<env>.<ext>`` shape is not listed: any YAML file beside the
    contract would match it, and naming unrelated files as "overlays" would
    mislead more than it helps.
    """
    base = Path(contract_path)
    d = base.parent
    stem = base.stem
    envs: Set[str] = set()
    overlays_dir = d / "overlays"
    if overlays_dir.is_dir():
        for entry in overlays_dir.iterdir():
            if entry.is_file() and entry.suffix.lower() in _OVERLAY_SUFFIXES:
                envs.add(entry.stem)
    prefix = f"{stem}."
    if d.is_dir():
        for entry in d.iterdir():
            name = entry.name
            if not entry.is_file() or not name.startswith(prefix):
                continue
            suffix = entry.suffix.lower()
            if suffix not in _OVERLAY_SUFFIXES:
                continue
            middle = name[len(prefix) : -len(suffix)]
            if middle and "." not in middle:
                envs.add(middle)
    return sorted(envs)


#: (resolved contract path, env) pairs already reported by
#: :func:`note_missing_overlay` in this process. Tests reset it with
#: ``_NOTED_MISSING_OVERLAYS.clear()``.
_NOTED_MISSING_OVERLAYS: Set[Tuple[str, str]] = set()
_NOTED_MISSING_OVERLAYS_LOCK = threading.Lock()


#: The ``fluid.workspace.yaml`` key that names, per product, the environments
#: it is deployed to (``{product: [env, ...]}``, the product being the
#: contract's directory name or its id). Written by workspaces whose own gate
#: checks one overlay per environment (fluid-demo-env's ``make targets``);
#: read here so ``--env`` for a declared environment cannot fall back to the
#: base contract.
EXPECTED_ENVIRONMENTS_KEY = "expected-environments"


def _base_platforms(contract: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    exposes = contract.get("exposes")
    for expose in exposes if isinstance(exposes, list) else []:
        binding = expose.get("binding") if isinstance(expose, dict) else None
        platform = binding.get("platform") if isinstance(binding, dict) else None
        if platform and str(platform) not in out:
            out.append(str(platform))
    return out


#: How :func:`declared_environments` names the contract's own block.
CONTRACT_ENVIRONMENTS_BLOCK = "the contract's environments block"


def declared_environments(
    contract_path: str | Path, contract: Mapping[str, Any]
) -> List[Tuple[str, List[str]]]:
    """``[(source, envs)]``: where this product's environments are declared.

    Two declarations are read: the contract's own ``environments`` block
    (schema ``$defs.environmentConfig``, one key per environment), and the
    workspace's ``expected-environments`` entry for this product, looked up
    by the contract's directory name, then by its id. Unreadable or absent
    declarations are simply not listed.

    A workspace file that writes a key twice is refused instead, its error
    naming the file, the line and the key: which environments it declares
    cannot be told, and listing none would let ``--env`` without an overlay
    pass the gate the declaration exists for (:func:`refuse_declared_missing_overlay`).
    """
    found: List[Tuple[str, List[str]]] = []
    environments = contract.get("environments")
    if isinstance(environments, dict) and environments:
        found.append((CONTRACT_ENVIRONMENTS_BLOCK, [str(k) for k in environments]))
    try:
        from .util.workspace_root import WORKSPACE_CONFIG_FILENAME, find_workspace_root

        base = Path(contract_path).resolve()
        root = find_workspace_root(base.parent)
        if root is None:
            return found
        workspace = _parse_file(root / WORKSPACE_CONFIG_FILENAME)
    except Exception as exc:  # noqa: BLE001 - an unreadable workspace declares nothing
        if _is_duplicate_key(exc) or _is_duplicate_key(exc.__cause__):
            raise
        return found
    if not isinstance(workspace, dict):
        return found
    block = workspace.get(EXPECTED_ENVIRONMENTS_KEY)
    if not isinstance(block, dict):
        return found
    for key in (base.parent.name, contract.get("id")):
        envs = block.get(key) if isinstance(key, str) else None
        if isinstance(envs, list):
            found.append(
                (
                    f"{WORKSPACE_CONFIG_FILENAME} {EXPECTED_ENVIRONMENTS_KEY} ({key})",
                    [str(e) for e in envs],
                )
            )
            break
    return found


def refuse_declared_missing_overlay(
    contract_path: str | Path, env: str, contract: Mapping[str, Any]
) -> None:
    """Refuse ``--env <env>`` with no overlay when the workspace expects ``env``.

    Without an overlay the base contract is used unchanged, which for a
    declared environment means deploying it as if it were that environment
    (measured: silver ``--env gcp`` validated and planned the local base,
    rc=0). The declaration that refuses is the workspace's
    ``expected-environments``: a statement that this product has one overlay
    per environment. The contract's own ``environments`` block does not
    refuse. It is schema-valid, forge-cli applies nothing from it, and
    refusing on it broke contracts that validated before, so
    :func:`note_missing_overlay` names it in its warning instead. The
    base-by-convention ``dev`` and an env the base contract is already bound
    to (``local`` for a local base) are the base, and pass.
    """
    if env == BASE_ENV_BY_CONVENTION:
        return
    platforms = _base_platforms(contract)
    if env in platforms:
        return
    for source, envs in declared_environments(contract_path, contract):
        if source == CONTRACT_ENVIRONMENTS_BLOCK:
            continue
        if env in envs:
            from ._contract_loader import CLIError

            refusal = CLIError(
                1,
                "overlay_declared_but_missing",
                {
                    "env": env,
                    "contract": str(Path(contract_path)),
                    "declared_by": source,
                    "base_platforms": platforms,
                    "available_envs": available_overlay_envs(contract_path),
                    "error": (
                        f"--env {env!r} has no overlay, but {source} declares {env!r} an "
                        f"environment of this product, so the base contract (bound to "
                        f"{', '.join(platforms) or 'nothing'}) would be used as if it were "
                        f"{env!r}. Add overlays/{env}.yaml, or remove {env!r} from {source}"
                        + (
                            f". An entry {env!r} in the contract's environments block does too"
                            if from_08_on(contract.get("fluidVersion"))
                            else ""
                        )
                    ),
                },
            )
            # ``str()`` of the error is its sentence, not just the event: most
            # callers wrap a load failure as ``{"error": str(e)}``.
            refusal.args = (refusal.context["error"],)
            raise refusal


def note_missing_overlay(
    contract_path: str | Path,
    env: str,
    logger: Optional[logging.Logger] = None,
    *,
    contract: Optional[Mapping[str, Any]] = None,
) -> None:
    """Report that ``env`` matched no overlay for ``contract_path``, once.

    WARNING for any env but the base's, naming the env, the overlays that do
    exist and the platforms the base binds to, because the caller is about to
    use the base contract where it asked for an environment. INFO for
    :data:`BASE_ENV_BY_CONVENTION` (``dev``) and for an env that names a
    platform the base binds to (``--env gcp`` on a GCP base), which are the
    base, as :func:`refuse_declared_missing_overlay` has it. Emitted once per
    (contract, env) per process: one command loads the same contract several
    times.

    When the contract has environments (overlay files, or names in its
    ``environments`` block) and ``env`` is none of them, the name is most likely
    mistyped: a :func:`collect_overlay_warnings` block gets the warning instead
    of the log, each time, so that ``--strict`` fails on it. A contract with no
    environment at all has nothing the name could have missed. ``--env`` also
    names the state and the run there, so it stays a log line.

    ``contract`` (the base) enables the refusal: an env the workspace
    expects (:func:`refuse_declared_missing_overlay`) is an error, every
    time. An env only the contract's ``environments`` block names is said in
    the warning.
    """
    log = logger or LOG
    if contract is not None:
        refuse_declared_missing_overlay(contract_path, env, contract)
    contract_key = str(Path(contract_path).resolve())
    platforms = _base_platforms(contract) if contract is not None else []
    if env == BASE_ENV_BY_CONVENTION or env in platforms:
        if _first_note_of_missing_overlay(contract_key, env):
            log.info(
                "overlay_base_env: --env %r has no overlay for %s; using the base contract (%s)",
                env,
                contract_key,
                f"it binds to {env}" if env in platforms else f"{env} is the base by convention",
                extra={"event": "overlay_base_env", "env": env},
            )
        return
    existing = available_overlay_envs(contract_key)
    environments = contract.get("environments") if contract is not None else None
    in_block = isinstance(environments, dict) and env in environments
    known = {*existing, *(environments if isinstance(environments, dict) else ())}
    collecting = _OVERLAY_WARNING_SINK.get()
    collected = bool(
        known and env not in known and collecting and OVERLAY_NOT_FOUND in collecting[0]
    )
    # A bundle records what is collected, and its bytes do not depend on where it was built.
    shown = Path(contract_key).name if collected else contract_key
    declared = list(_environments_of(contract)) if contract is not None else []
    message = _missing_overlay_message(shown, env, platforms, existing, known, in_block, declared)
    if collecting and collected:
        warning = OverlayWarning(OVERLAY_NOT_FOUND, message)
        if warning not in collecting[1]:
            collecting[1].append(warning)
        return
    if _first_note_of_missing_overlay(contract_key, env):
        log.warning(
            "%s",
            message,
            extra={
                "event": OVERLAY_NOT_FOUND,
                "env": env,
                "available_envs": existing,
                "base_platforms": platforms,
                "declared_in_environments_block": in_block,
            },
        )


def _missing_overlay_message(
    shown: str,
    env: str,
    platforms: Sequence[str],
    existing: Sequence[str],
    known: AbstractSet[str],
    in_block: bool,
    declared: Sequence[str] = (),
) -> str:
    """What is said of ``env``, which has no overlay for the contract file ``shown``."""
    parts = [
        f"{OVERLAY_NOT_FOUND}: --env {env!r} matched no overlay for {shown}, so the BASE "
        "contract is used unchanged"
        + (f" (it binds to {', '.join(platforms)}, not to {env!r})" if platforms else "")
        + "."
    ]
    if not known:
        parts.append(
            "No environment settings were found for the contract (an overlay file or an "
            f"environments block), so --env {env!r} changes nothing in it."
        )
    if in_block:
        parts.append(
            f"The contract's environments block names {env!r}, but forge-cli applies "
            "nothing from that block; an overlay is what changes a binding."
        )
    if declared:
        parts.append(f"The contract's environments block names {', '.join(declared)}.")
    parts.append(
        f"Overlays that exist: {', '.join(existing) or 'none'}. Add an overlay for it under "
        "overlays/ or pass one of the existing environments."
    )
    return " ".join(parts)


def _first_note_of_missing_overlay(contract_key: str, env: str) -> bool:
    """Whether this process has not yet said that ``env`` has no overlay for the contract."""
    with _NOTED_MISSING_OVERLAYS_LOCK:
        if (contract_key, env) in _NOTED_MISSING_OVERLAYS:
            return False
        _NOTED_MISSING_OVERLAYS.add((contract_key, env))
        return True


def load_contract_fields(path: Union[str, Path], *fields: str) -> Dict[str, Any]:
    """The contract at ``path``, composed only when a value the caller reads needs it.

    For a reader that scans many contracts for a few values (the composition
    rule's product index, apply's replay walk): ``fields`` are dotted paths
    (``metadata.productType``). The root is parsed, and the contract composed
    only when one of those values, or an object above it, is a ``$ref``, so a
    tree of contracts costs what parsing it does. Other parts are left as
    written. Raises as :func:`load_contract` does.
    """
    raw = _parse_file(Path(path))
    if any(_ref_along(raw, field.split(".")) for field in fields):
        noted = _COMPOSED_SINK.get()
        if noted is not None:
            noted.add(str(path))
        return load_contract(path)
    return raw


#: The set of the :func:`noting_composed` block that is running, ``None`` outside one. A context
#: variable, so a load in another thread or task does not add to this block's set.
_COMPOSED_SINK: contextvars.ContextVar[Optional[Set[str]]] = contextvars.ContextVar(
    "composed_sink", default=None
)


@contextlib.contextmanager
def noting_composed() -> Iterator[Set[str]]:
    """The paths :func:`load_contract_fields` composed inside the block, as it was given them.

    For a reader that keeps what it read between runs (the composition rule's index cache): a
    contract read raw is settled by its own bytes, one that was composed by its fragments too.
    """
    noted: Set[str] = set()
    token = _COMPOSED_SINK.set(noted)
    try:
        yield noted
    finally:
        _COMPOSED_SINK.reset(token)


def _ref_along(node: Any, keys: List[str]) -> bool:
    """True when the value at ``keys`` under ``node``, or an object above it, holds a
    ``$ref``, or the value holds a ``$$ref`` escape the composition reads as ``$ref``."""
    for key in keys:
        if is_ref_node(node):
            return True
        if not isinstance(node, dict):
            return False
        node = node.get(key)
    return find_ref_node(node) is not None or has_escaped_ref_key(node)


def load_contract(
    path: str | Path,
    *,
    resolve_refs: bool = True,
    ref_root: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Load a single FLUID contract file (JSON or YAML).

    By default, every ``$ref`` is resolved transparently so callers always
    receive a fully-expanded document (:func:`compose_contract`, no overlay).
    Pass ``resolve_refs=False`` to load the raw document without expansion.

    ``$ref`` targets are confined to the contract's directory tree; pass
    ``ref_root`` (or set ``FLUID_REF_ROOT``) to widen it to a directory that
    contains the contract. A ref outside the root raises
    :class:`RefConfinementError`.
    """
    if not resolve_refs:
        return _parse_file(Path(path))
    return compose_contract(path, ref_root=ref_root).document


def load_overlay_document(
    contract_path: str | Path,
    env: Optional[str],
    *,
    ref_root: Optional[Union[str, Path]] = None,
) -> Optional[Tuple[Path, Dict[str, Any]]]:
    """Return ``(path, document)`` for the overlay :func:`load_with_overlay`
    would apply for ``env``, or ``None`` when there is no ``env`` / no
    matching overlay file.

    Loading the overlay SEPARATELY is what lets a validator compare the
    author's override against the base. Once ``load_with_overlay`` has
    deep-merged them the distinction is gone, and checks that need it —
    e.g. "this overlay flips ``packaging.mode`` but inherits the base's
    ``containers`` map, which wins over ``mode``" — cannot be written at
    all. Same candidate search order, so the two never disagree about
    which file is in play.

    The overlay is a file the composition reads, held to the rules of a
    ``$ref`` target. ``env`` names it, so it must be one path component
    (:func:`_refuse_env_path`), never a path that reaches another directory;
    an empty ``env`` is no env, as ``None`` is, and names no file (``fluid
    generate artifacts --env ''`` relies on it). It is looked up beside the
    contract file a symlink leads to, where the contract's refs resolve. It
    is read only if, symlinks resolved, it is a regular file inside the ref
    root: the contract's directory, or the root ``ref_root``,
    ``FLUID_REF_ROOT`` or the workspace widens it to
    (:func:`_effective_ref_root`), and not in a system directory. It is read
    with the 5 MiB cap, never past it.

    Raises:
        CLIError: ``contract_env_invalid``, ``env`` is not one path component.
        RefConfinementError: the overlay resolves outside the ref root.
        RefResolutionError: it resolves into a system directory.
        RuntimeError: it is not a regular file, is over the cap, or cannot be parsed.
        ValueError: its root is not an object.
    """
    if not env:
        return None
    _refuse_env_path(env, contract_path)
    _refuse_reserved_env(env, contract_path)
    contract = Path(contract_path).resolve()
    for cand in _overlay_candidates(contract, env):
        if cand.exists():
            _confine_overlay(cand, contract, ref_root)
            document = _parse_file(cand)
            if not isinstance(document, dict):
                raise ValueError(f"Overlay root must be an object/dict: {cand}")
            return cand, document
    return None


def load_overlay_fields(
    contract_path: str | Path,
    env: Optional[str],
    *fields: str,
    ref_root: Optional[Union[str, Path]] = None,
) -> Optional[Tuple[Path, Dict[str, Any]]]:
    """The overlay of :func:`load_overlay_document` for a caller that reads ``fields`` of it:
    its own file refs are resolved, as :func:`compose_contract` resolves them before the merge,
    when one of these values holds a ``$ref`` (:func:`load_contract_fields`). A ref elsewhere
    in it that does not resolve is not this caller's. ``#/`` pointers are kept: they name places
    of the merged contract. Raises as those functions do."""
    source = Path(contract_path).resolve()
    found = load_overlay_document(source, env, ref_root=ref_root)
    if found is None or not any(_ref_along(found[1], field.split(".")) for field in fields):
        return found
    path, document = found
    root = _effective_ref_root(source, document, ref_root)
    composed = _resolve_refs(
        document,
        path.resolve().parent,
        ref_root=root.ref_root,
        root_hint=root.root_hint,
        ignored_ref_root_env=root.ignored_ref_root_env,
        _source=path.resolve(),
    )
    if not isinstance(composed, dict):
        raise ValueError(f"Overlay root must be an object/dict: {path}")
    return path, composed


def contract_has_refs(path: Union[str, Path]) -> bool:
    """True when the contract file at ``path`` itself holds a ``$ref``, to a file or a
    ``#/`` pointer."""
    return find_ref_node(_parse_file(Path(path).resolve())) is not None


def _confine_overlay(overlay: Path, contract: Path, ref_root: Optional[Union[str, Path]]) -> None:
    """Refuse ``overlay`` unless, symlinks resolved, it is inside the ref root.

    An overlay in the contract's own directory is inside every root. One a
    symlink leads out of it is held to the root the contract's refs get,
    widened by the same opt-ins, and to the system-directory deny list.
    """
    real = overlay.resolve()
    if real.is_relative_to(contract.parent):
        return
    root = _effective_ref_root(contract, None, ref_root, reads_outside=True)
    resolved_root = root.ref_root.resolve()
    if not real.is_relative_to(resolved_root):
        raise RefConfinementError(
            f"overlay {overlay} escapes the ref root {resolved_root} (after resolving '..' "
            f"and symlinks it is {real}); an overlay is read only from inside it. "
            f"{root.root_hint}",
            ref=str(overlay),
            pointer="",
            source=str(contract),
            root=str(resolved_root),
            ignored_ref_root_env=root.ignored_ref_root_env,
        )
    if _is_system_path(real):
        raise RefResolutionError(
            f"overlay {overlay} resolves to a blocked system path: {real}. An overlay is "
            f"never read from a system directory, whatever the ref root."
        )


#: :func:`_is_env_component` in words, for ``contract_env_invalid``.
_ENV_RULE = (
    "an env names an overlay file next to the contract, so it must be one path "
    "component: not empty, not '.' or '..', no '/', '\\' or NUL, not drive-qualified ('C:prod')"
)


def _is_env_component(env: Any) -> bool:
    """True when ``env`` keeps every overlay path built from it in the contract's directory.

    Only what makes ``env`` a path is refused, so every other name loads as
    ``fluid plan --env`` loads it (``_staging``, ``prod+eu``, a long name).
    The rule does not depend on the platform, so one env means the same thing
    everywhere: both separators are refused, which also refuses every absolute
    path, and a Windows drive (``C:prod``) is found with ``ntpath`` on every
    platform, not with ``os.path``, which finds none on POSIX.
    """
    import ntpath

    if not isinstance(env, str) or env in ("", ".", ".."):
        return False
    if "\x00" in env or "/" in env or "\\" in env:
        return False
    return not ntpath.splitdrive(env)[0]


def _refuse_reserved_env(env: str, contract_path: Union[str, Path]) -> None:
    """Refuse ``pr-<number>`` in any spelling: ``contract_env_reserved``.

    Those names belong to preview databases (:mod:`fluid_build.preview_env`), so an overlay of
    that name is never read, and an environment meant for a preview never falls back to the
    base contract and the databases the base binds.
    """
    from .preview_env import is_reserved_env, reserved_env_refusal

    if not is_reserved_env(env):
        return
    from ._contract_loader import CLIError

    refusal = CLIError(
        1,
        "contract_env_reserved",
        {"env": env, "contract": str(contract_path), "error": reserved_env_refusal(env, "--env")},
    )
    refusal.args = (refusal.context["error"],)
    raise refusal


def _refuse_env_path(env: Any, contract_path: Union[str, Path]) -> None:
    """Refuse an ``env`` that is not one path component: ``contract_env_invalid``.

    The overlay paths are built from ``env`` (``overlays/<env>.yaml`` and the
    others of :func:`_overlay_candidates`), so ``../x`` or ``/abs/x`` would
    read a file from anywhere. Checked where the overlay is looked up, so
    every command holds ``--env`` to the rule the contract API holds ``env``
    to, under the API's event name.
    """
    if _is_env_component(env):
        return
    from ._contract_loader import CLIError

    refusal = CLIError(
        1,
        "contract_env_invalid",
        {
            "env": env,
            "contract": str(contract_path),
            "error": f"--env {env!r} is not an environment name: {_ENV_RULE}",
        },
    )
    # ``str()`` of the error is its sentence, as for overlay_declared_but_missing.
    refusal.args = (refusal.context["error"],)
    raise refusal


def _rebuilt(node: Any) -> Any:
    """``node`` with no dict or list in it that stands in two places."""
    if isinstance(node, dict):
        return {key: _rebuilt(value) for key, value in node.items()}
    return [_rebuilt(value) for value in node] if isinstance(node, list) else node


def load_with_overlay(
    contract_path: str | Path,
    env: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
    *,
    resolve_refs: bool = True,
    ref_root: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Load a contract and, if env is provided, deep-merge a matching overlay.

    The document of :func:`compose_contract`: ``$ref`` resolves in the base
    and in the overlay *before* the merge, so environment overrides can target
    any field — including those pulled from external fragments — and an
    overlay can itself be composed from fragments.

    Example:
      base: examples/customer360/contract.fluid.yaml
      overlay search (env=dev):
        examples/customer360/overlays/dev.yaml  (etc...)
    """
    log = logger or logging.getLogger("fluid.loader")
    if not resolve_refs:
        base = _parse_file(Path(contract_path))
        found = load_overlay_document(contract_path, env, ref_root=ref_root)
        if not env:
            return base
        # Rebuilt, so that no change reaches every place a YAML alias stands for.
        base = _rebuilt(base)
        layer = dict(found[1]) if found is not None else None
        applied_for = _apply_environment(base, env, version=(layer or {}).get("fluidVersion"))
        if layer is not None:
            if applied_for is not None:
                layer.pop("environments", None)
            base = _deep_merge(base, layer)
        if applied_for is not None or layer is not None:
            _leave_out_environments(base, env, applied_for)
        return base
    try:
        return compose_contract(contract_path, env, ref_root=ref_root, logger=log).document
    except EnvironmentMergeError as exc:
        raise RuntimeError(f"Failed to apply the environment of {exc}") from exc
    except OverlayMergeError as exc:
        raise RuntimeError(f"Failed to apply overlay {exc}") from exc
