# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a contract takes from a source: the names of tables and columns, and other text.

A contract's text is read for placeholders (``{{ ... }}``), and what comes from a source has to
stay what it is there. A table or column whose name holds one is left out and named
(:func:`usable_table`). In every other name and text of a contract made from a source, such as an
owner, a tag, a folder or a description, the braces are written apart (:func:`as_plain_text`).

SQL, the settings of a connection and the arguments of a task may mean their placeholders, and so
may a contract that somebody else wrote (ODPS, ODCS): those are left as they are.
"""

from __future__ import annotations

import re
from typing import Any, Callable, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from fluid_build.util.env_templates import ENV_TEMPLATE_RE

_WHY = "holds a placeholder ({{ ... }}), which a contract cannot use as a name"

_AIRFLOW = "builds.*.execution.orchestration.airflow"
_SEMANTICS = "exposes.*.semantics"
#: Where a contract may mean its placeholders: SQL, a connection, what a task is given. By place
#: and never by a key's name alone: a label can have any name, and its value is text. ``*`` is
#: any one entry of a list; a place covers all that is under it.
_MEANT: FrozenSet[Tuple[str, ...]] = frozenset(
    tuple(place.split("."))
    for place in (
        "builds.*.properties.connection",
        "builds.*.properties.parameters",
        "builds.*.properties.query",
        "builds.*.properties.sink.connection",
        "builds.*.properties.source.connection",
        "builds.*.properties.sql",
        "builds.*.execution.trigger.schedule",
        f"{_AIRFLOW}.dagConfig.schedule",
        f"{_AIRFLOW}.tasks.*.params",
        f"{_SEMANTICS}.dimensions.*.expr",
        f"{_SEMANTICS}.entities.*.expr",
        f"{_SEMANTICS}.measures.*.expr",
        f"{_SEMANTICS}.metrics.*.expr",
        f"{_SEMANTICS}.metrics.*.filter",
    )
)
_BRACE_BEFORE_BRACE = re.compile(r"\{(?=\{)")


def without_env_reference(text: str) -> str:
    """``text``, in which another tool's template may be meant, with each ``{{ env.NAME }}`` that
    forge fills in written apart. dbt's ``{{ env_var('NAME') }}`` and MetricFlow's
    ``{{ Dimension('x') }}`` stay as they are."""
    while ENV_TEMPLATE_RE.search(text):  # a name can hold the next one
        text = ENV_TEMPLATE_RE.sub(lambda found: "{ " + found.group(0)[1:], text)
    return text


def plain_when_from_source(contract: Any, source_summary: Any) -> Any:
    """The ``contract`` of a logical model as it is written: plain text throughout, its expressions
    included, since every text of a catalog or of DDL is the source's. A model that says it was
    made from a person's intent, or is ``custom``, may mean its placeholders and keeps them. One
    that says nothing is taken as a source's: a model an LLM made of DDL need not name it."""
    if (source_summary or {}).get("source_kind") in ("custom", "intent"):
        return contract
    return as_plain_text(contract, meant=frozenset())


def as_plain_text(contract: Any, *, meant: FrozenSet[Tuple[str, ...]] = _MEANT) -> Any:
    """``contract``, made from a source, with no placeholder in its names and texts but those at
    a place in ``meant``.

    ``{{ x }}`` becomes ``{ { x }}``, which reads the same and is filled in by nothing. The keys
    of a mapping are left: only values are filled in (``util/env_templates.py``)."""

    def walk(value: Any, place: Tuple[str, ...]) -> Any:
        if place in meant:
            return value
        if isinstance(value, dict):
            return {key: walk(item, (*place, str(key))) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item, (*place, "*")) for item in value]
        return _BRACE_BEFORE_BRACE.sub("{ ", value) if isinstance(value, str) else value

    return walk(contract, ())


def holds_placeholder(*texts: Any) -> bool:
    return any(isinstance(text, str) and "{{" in text for text in texts)


def usable_columns(
    table: str, columns: Iterable[Tuple[str, Optional[str]]], say: Callable[[str], None]
) -> List[str]:
    """The names in ``columns``, ``(name, type)`` pairs of ``table``, that a contract can use.

    A type counts too: that of a struct spells out its fields' names."""
    kept = []
    for name, kind in columns:
        part = "name" if holds_placeholder(name) else "type" if holds_placeholder(kind) else ""
        if part:
            say(f"left out the column {name!a} of {table!a}: its {part} {_WHY}")
        else:
            kept.append(name)
    return kept


def usable_table(
    names: Sequence[Optional[str]],
    columns: Sequence[Tuple[str, Optional[str]]],
    say: Callable[[str], None],
) -> Optional[List[str]]:
    """The columns of a table a contract can use, or ``None`` when the table is left out.

    ``names`` are the table's own name first, then those of its schema and database."""
    shown = str(names[0])
    if holds_placeholder(*names):
        say(f"left out the table {shown!a}: its name, schema or database {_WHY}")
        return None
    kept = usable_columns(shown, columns, say)
    if columns and not kept:
        say(f"left out the table {shown!a}: it has no other column")
        return None
    return kept


def usable_names(what: str, names: Iterable[str], say: Callable[[str], None]) -> List[str]:
    """The ``names`` a contract can use, for a source that gives no columns."""
    kept = []
    for name in names:
        if holds_placeholder(name):
            say(f"left out the {what} {name!a}: its name {_WHY}")
        else:
            kept.append(name)
    return kept
