# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which columns a ``columnRestrictions[]`` entry covers: its ``columns``, or the ones its ``tag``
selects.

A restriction names its columns (``columns: [EMAIL]``) or selects them by tag (``tag: pii``):
every column of the expose's schema whose ``tags`` hold that word, in schema order. The tag is a
compile-time selector, like the ``has_tag`` column match of a Unity Catalog ABAC policy, but
read against the contract's own schema: it covers the expose's tagged columns and nothing
outside it.

Every reader of restrictions reads them through :func:`selected_columns` (one entry) or
:func:`restriction_selections` (all of an expose's), and an output port, which also leaves out
what a masking rule names, through :func:`restricted_columns`, so a tag-selected restriction covers the
same columns everywhere: the cloud emitters (through
:func:`fluid_build.iac.column_access.restrictions_for`), ``fluid verify``, the MCP output port,
the profiler, the profile checks and the schema policy engine.

A restriction covers whole top-level columns. A tag that a nested field carries (a struct's
``fields``, or the fields in an array's ``element`` or a map's ``key`` and ``value``) while its
top-level column does not is refused, as the field would stay readable.

Fail closed. An entry whose columns cannot be told (not a mapping, neither ``columns`` nor
``tag``, a ``columns`` that is not a list of names, a tag that is not a column tag word, a tag no
column carries, a tag only a nested field carries, or a column, nested or not, whose ``tags``
are not a list of tag words while a tag selects) raises :class:`ColumnSelectionError`, and the
reader refuses: it never reads such an entry as covering no column. An entry that holds both ``columns`` and ``tag``, which the schema and ``fluid apply``
refuse, covers both here, so a reader that meets one anyway restricts more, never less.

This module imports nothing from ``fluid_build`` before an expose has an extension, so light
readers stay light.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterator, List, Mapping, Optional, Set, Tuple

#: A column tag, as ``$defs/tags`` in the FLUID schema writes one: lower-case letters, digits
#: and inner hyphens.
TAG_WORD = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")

_COLUMNS_FIX = (
    "Set columns to one or more column names of this expose's schema, or tag to a tag its "
    "columns carry."
)


class ColumnSelectionError(ValueError):
    """A restriction whose columns cannot be told from the contract.

    ``str()`` is the reason, written to follow where the restriction is (``columnRestrictions[0]
    ...``); :attr:`fix` says what to change.
    """

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fix = fix


def is_tag_word(value: Any) -> bool:
    """Whether ``value`` is a tag the schema lets a column carry."""
    return isinstance(value, str) and TAG_WORD.fullmatch(value) is not None


def _schema(exposure: Any) -> List[Mapping[str, Any]]:
    inner = exposure.get("contract") if isinstance(exposure, Mapping) else None
    schema = inner.get("schema") if isinstance(inner, Mapping) else None
    if not isinstance(schema, (list, tuple)):
        return []
    return [column for column in schema if isinstance(column, Mapping)]


def tagged_columns(exposure: Any, tag: Any) -> Tuple[str, ...]:
    """The names of the expose's columns whose ``tags`` hold ``tag``, in schema order. Columns
    whose ``tags`` are not a list are skipped: :func:`selected_columns` refuses them."""
    if not isinstance(tag, str) or not tag:
        return ()
    out: List[str] = []
    for column in _schema(exposure):
        name = column.get("name")
        tags = column.get("tags")
        if isinstance(name, str) and name and isinstance(tags, (list, tuple)) and tag in tags:
            out.append(name)
    return tuple(out)


#: Where a column's type holds more columns: a struct's ``fields``, and the fields inside an
#: array's ``element`` or a map's ``key`` and ``value``.
_NESTED_TYPES = ("element", "key", "value")


def _named(column: Mapping[str, Any]) -> str:
    name = column.get("name")
    return name if isinstance(name, str) and name else "?"


def _nested_columns(column: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """``(path, column)`` for each column nested in ``column``'s type, at any depth, the path
    written from the top-level column (``CUSTOMER.email``, ``ORDERS[element].sku``)."""
    stack: List[Tuple[str, Mapping[str, Any]]] = [(_named(column), column)]
    while stack:
        path, node = stack.pop()
        fields = node.get("fields")
        for child in reversed(fields) if isinstance(fields, (list, tuple)) else ():
            if isinstance(child, Mapping):
                here = f"{path}.{_named(child)}"
                yield here, child
                stack.append((here, child))
        for key in reversed(_NESTED_TYPES):
            inner = node.get(key)
            if isinstance(inner, Mapping):
                stack.append((f"{path}[{key}]", inner))


def _every_column(exposure: Any) -> Iterator[Tuple[str, Mapping[str, Any], Mapping[str, Any]]]:
    """``(path, column, its top-level column)`` for every column of the expose's schema, nested
    ones included."""
    for column in _schema(exposure):
        yield _named(column), column, column
        for path, nested in _nested_columns(column):
            yield path, nested, column


def _unreadable_tags(exposure: Any) -> List[str]:
    """Columns, nested ones included, whose ``tags`` are present and not a list of tag words,
    or that carry tags and have no name, shown by path."""
    out: List[str] = []
    for path, column, _top in _every_column(exposure):
        tags = column.get("tags")
        if tags is None:
            continue
        name = column.get("name")
        readable = isinstance(tags, (list, tuple)) and all(is_tag_word(t) for t in tags)
        if not readable:
            out.append(repr(path) if isinstance(name, str) and name else f"{path!r} (no name)")
        elif not (isinstance(name, str) and name):
            out.append(f"{path!r} (no name)")
    return out


def _nested_only(exposure: Any, tag: str, selected: Tuple[str, ...]) -> List[Tuple[str, str]]:
    """``(path, top-level column)`` of each nested column that carries ``tag`` while its
    top-level column is not selected: a restriction covers whole top-level columns."""
    out: List[Tuple[str, str]] = []
    for path, column, top in _every_column(exposure):
        if column is top or _named(top) in selected:
            continue
        tags = column.get("tags")
        if isinstance(tags, (list, tuple)) and tag in tags:
            out.append((path, _named(top)))
    return out


def _by_tag(exposure: Any, tag: Any) -> Tuple[str, ...]:
    if not is_tag_word(tag):
        raise ColumnSelectionError(
            f"selects its columns by tag {tag!r}, which is not a column tag: lower-case "
            "letters, digits and inner hyphens, as exposes[].contract.schema[].tags writes them",
            "Set tag to a word the expose's columns carry in their tags, such as pii.",
        )
    unreadable = _unreadable_tags(exposure)
    if unreadable:
        raise ColumnSelectionError(
            f"selects its columns by tag {tag!r}, and the tags of column "
            f"{', '.join(unreadable)} are not a named column's list of tag words, so whether "
            "the tag selects it cannot be told",
            "Give every column a name, and write its tags as a list of lower-case tag words.",
        )
    selected = tagged_columns(exposure, tag)
    nested = _nested_only(exposure, tag, selected)
    if nested:
        path, top = nested[0]
        raise ColumnSelectionError(
            f"selects its columns by tag {tag!r}, and the nested field {path!r} carries it; a "
            "restriction covers whole top-level columns, so the tag alone would leave that field "
            "readable",
            f"Add {tag!r} to the tags of its top-level column {top!r}, or name {top!r} in "
            "columns.",
        )
    if not selected:
        raise ColumnSelectionError(
            f"selects the columns tagged {tag!r}, and no column of the expose's schema carries "
            "that tag, so nothing would be protected",
            f"Add {tag!r} to the tags of the columns to restrict, or select another tag.",
        )
    return selected


def _by_name(columns: Any) -> Tuple[str, ...]:
    if (
        not isinstance(columns, list)
        or not columns
        or not all(isinstance(c, str) and c for c in columns)
    ):
        raise ColumnSelectionError(
            "must list the columns it restricts, or a tag that selects them", _COLUMNS_FIX
        )
    return tuple(columns)


def selected_columns(exposure: Any, entry: Any) -> Tuple[str, ...]:
    """Every column ``entry`` covers: the names in its ``columns``, then the columns its ``tag``
    selects, each once. Raises :class:`ColumnSelectionError` when they cannot be told.

    The names are as written: whether each is a column of the schema is the reader's to judge,
    as it was before a restriction could select by tag.
    """
    if not isinstance(entry, Mapping):
        raise ColumnSelectionError(
            "is not a mapping, so the columns it restricts cannot be told",
            "Write the restriction as a mapping with principal, columns (or tag) and access.",
        )
    if "columns" not in entry and "tag" not in entry:
        raise ColumnSelectionError(
            "names no columns and no tag, so the columns it restricts cannot be told",
            _COLUMNS_FIX,
        )
    found: Dict[str, None] = {}
    if "columns" in entry:
        found.update(dict.fromkeys(_by_name(entry.get("columns"))))
    if "tag" in entry:
        found.update(dict.fromkeys(_by_tag(exposure, entry.get("tag"))))
    return tuple(found)


#: What separates the parts of a nested field's path: ``a.b``, ``a:b``, ``a->b``, ``a[b]``. The
#: step into an array or a map (``a[element]``, ``a[]``, ``a[0]``) is no part of its own.
_PATH_SEPARATOR = re.compile(r"\[\s*(?:element|key|value|\*|\d*)\s*\]|\.|:+|->>?|\[|\]", re.I)
_QUOTES = " \t\r\n\"'`"


def top_level_columns(exposure: Any, name: str) -> Optional[Tuple[str, ...]]:
    """The top-level columns that ``name``, as a rule writes it, covers, compared without case.

    A column covers itself, and the path of a nested field (``address.city``,
    ``orders[element].sku``, ``"address"."city"``) the column it starts with. A single name that
    is no column covers each column that holds a nested field of that name. ``None`` for any
    other name, for a path whose field its column does not declare, and, where the column
    declares no fields, for one that may start with a table's name (``customer.email`` beside a
    column ``email``): a guess would leave the column that was meant unprotected. ``()`` for an
    expose that declares no column, where nothing can be compared."""
    columns = {_named(c).casefold(): c for c in _schema(exposure) if _named(c) != "?"}
    if not columns:
        return ()
    for exact in (name.casefold(), name.strip(_QUOTES).casefold()):
        if exact in columns:
            return (_named(columns[exact]),)
    parts = [part.strip(_QUOTES).casefold() for part in _PATH_SEPARATOR.split(name)]
    parts = [part for part in parts if part]
    # The longest start that is a column: ``user.id.x`` belongs to a column ``user.id``.
    for end in range(len(parts), 0, -1):
        column = columns.get(".".join(parts[:end]))
        if column is not None:
            rest = parts[end:]
            fields = _nested_names(column)
            doubtful = rest and (rest[0] not in fields if fields else set(rest) & set(columns))
            return None if doubtful else (_named(column),)
    if len(parts) != 1:
        return None
    return tuple(_named(c) for c in columns.values() if parts[0] in _nested_names(c)) or None


def _nested_names(column: Mapping[str, Any]) -> Set[str]:
    """The names, in one case, of the fields nested in ``column`` at any depth."""
    return {_named(nested).casefold() for _path, nested in _nested_columns(column)}


def declared_restrictions(exposure: Any) -> List[Any]:
    """``exposes[].policy.authz.columnRestrictions`` as written: ``[]`` when the expose declares
    none (absent or empty, as :func:`~fluid_build.iac.column_access.restrictions_for` reads
    it). Raises :class:`ColumnSelectionError` when it holds something that is not a list."""
    policy = exposure.get("policy") if isinstance(exposure, Mapping) else None
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    raw = authz.get("columnRestrictions") if isinstance(authz, Mapping) else None
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ColumnSelectionError(
            "columnRestrictions is not a list of restrictions, so the columns they restrict "
            "cannot be told",
            "Write columnRestrictions as a list of restrictions.",
        )
    return raw


def restriction_selections(exposure: Any) -> List[Tuple[Any, Tuple[str, ...]]]:
    """``(entry, the columns it covers)`` for each of the expose's column restrictions, in
    order. Raises :class:`ColumnSelectionError`, its reason starting
    ``columnRestrictions[<index>]``, for the first whose columns cannot be told."""
    out: List[Tuple[Any, Tuple[str, ...]]] = []
    for index, entry in enumerate(declared_restrictions(exposure)):
        try:
            out.append((entry, selected_columns(exposure, entry)))
        except ColumnSelectionError as exc:
            raise ColumnSelectionError(
                f"columnRestrictions[{index}] {exc.reason}", exc.fix
            ) from None
    return out


def restricted_columns(exposure: Any) -> Dict[str, str]:
    """The columns of the expose that a port hands on to nobody, each with the rule that says so:
    every column that a restriction covers, whatever its ``access`` and principal, or that a
    privacy ``masking`` rule names, whatever its strategy.

    A port reads or copies with an account of its own, so the platform's masks and column grants
    do not stand between its clients and the raw values. A name of a nested field restricts its
    top-level column; each name stands here as its rule writes it, too. Raises
    :class:`ColumnSelectionError`, its reason starting with where the rule is, when the columns of
    a rule cannot be told, or when ``policy`` or ``policy.authz`` is no mapping."""
    found: Dict[str, str] = {}

    def add(name: str, at: str) -> None:
        covered = top_level_columns(exposure, name)
        if covered is None:
            raise ColumnSelectionError(
                f"{at} names {name!r}, and which column of the expose's schema it means cannot "
                "be told",
                "Write the top-level column as exposes[].contract.schema does.",
            )
        for column in (name, *covered):
            found.setdefault(column, at)

    if isinstance(exposure, Mapping) and exposure.get("extensions"):
        from fluid_build._forge_extensions import refuse_unread  # only where there is one

        refuse_unread(exposure)
    policy = (exposure.get("policy") if isinstance(exposure, Mapping) else None) or {}
    authz = (policy.get("authz") if isinstance(policy, Mapping) else None) or {}
    for at, block in (("policy", policy), ("policy.authz", authz)):
        if not isinstance(block, Mapping):
            raise ColumnSelectionError(
                f"{at} is not a mapping, so the columns it restricts cannot be told",
                f"Write {at} as a mapping, with no '-' before its first key.",
            )
    try:
        selections = restriction_selections(exposure)
    except ColumnSelectionError as exc:
        raise ColumnSelectionError(f"policy.authz.{exc.reason}", exc.fix) from None
    for index, (_restriction, columns) in enumerate(selections):
        for name in columns:
            add(name, f"policy.authz.columnRestrictions[{index}]")
    privacy = policy.get("privacy") or {}
    rules = (privacy.get("masking") if isinstance(privacy, Mapping) else privacy) or []
    for index, rule in enumerate(rules if isinstance(rules, list) else [None]):
        column = rule.get("column") if isinstance(rule, Mapping) else None
        if not isinstance(column, str) or not column:
            raise ColumnSelectionError(
                "policy.privacy.masking is not a list of rules that each name a column",
                "Write masking as a list, each rule with column and strategy.",
            )
        add(column, _mask_place(exposure, index))
    return found


def _mask_place(exposure: Mapping[str, Any], index: int) -> str:
    """Where the author wrote the mask at ``index``: one that distorts stands in an extension of
    Forge from FLUID 0.8 on."""
    if not exposure.get("extensions"):
        return f"policy.privacy.masking[{index}]"
    from fluid_build._written_places import place

    return place(exposure, "policy", "privacy", "masking", index)
