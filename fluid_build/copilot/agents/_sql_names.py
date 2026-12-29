# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Names of a logical model in the SQL the builder writes, as text: never as code.

An engine takes the SQL of a stage as the author's own code and writes it into its file as it
is. So a name in it is run by whatever reads that file next:

- dbt renders the file as Jinja. Before that, forge turns ``$NAME`` and ``{{ env.NAME }}`` in it
  into ``env_var('NAME')`` (``engines/dbt/sources.py``), so a column ``SYS$ID`` read an
  environment variable. dbt-glue then sends each statement as Python source
  (``engines/dbt/_glue_text.py``).
- Dataform runs ``${ ... }`` as JavaScript.
- Spark SQL replaces ``${ ... }`` by a setting or an environment variable
  (``spark.sql.variable.substitute``, on unless it is switched off), in quotes too, and has no way
  to write one as text. It can run what dbt, a SQL script or a Spark job sends.

:func:`text`, :func:`source_literal` and :func:`column` write a name so that what comes out in
the end is the name. A name that needs nothing is written as it was before. The few names no
writing helps are refused by :func:`refuse_unwritable_names`, which the command that writes the
files calls before it writes the first one; a forge that only keeps the plan has no reason to
stop for a name.
"""

from __future__ import annotations

import re
from typing import Iterator, List, NamedTuple, Optional

from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
from fluid_build.util.dbt_jinja import jinja_literal

_JINJA_OPENS = re.compile(r"\{[{%#]|\$")
_NOT_PLAIN_IN_QUOTES = re.compile(r"['{}$%`]")
_LINE_OR_CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}]")
#: Three quotes in a row open a long string in BigQuery, so the quotes around the name no longer
#: end it. A quote inside a name is doubled.
_THREE_QUOTES = re.compile(r'^"|"$|""')
#: What a name that is made may not hold: dbt writes it bare on Snowflake.
_NOT_IN_A_MADE_NAME = re.compile(r"[\"'`;]|--|[^\S ]")
#: What leaves the Python string dbt-glue sends a statement in, or is a command to dbt-glue. No
#: engine's name may hold it: an overlay can turn a build into a Glue one after its files are
#: written, and a profile of the user's own is not seen here at all.
_GLUE_ANYWHERE = re.compile(r"'''|custom_glue_code_for_dbt_adapter|dbt_next_query", re.IGNORECASE)


class UnwritableName(ValueError):
    """A name of the logical model that no engine's file can hold as a name."""


def _escaped(value: str) -> str:
    """``value`` as a double-quoted literal of Jinja and of JavaScript, with no character left
    that opens a template."""
    literal = jinja_literal(value)
    return re.sub(r"[{}$%`]", lambda found: f"\\u{ord(found.group()):04x}", literal)


def text(value: str, engine: str) -> str:
    """``value`` where the engine's file holds plain SQL: in a comment, or in quotes."""
    if engine in ("spark", "sql"):
        return value
    if engine == "dataform":
        # The file becomes a JavaScript template, which a backtick would end.
        return value.replace("`", f"${{{_escaped('`')}}}")
    return f"{{{{ {_escaped(value)} }}}}" if _JINJA_OPENS.search(value) else value


def source_literal(value: str) -> str:
    """``value`` as the string argument of dbt's ``source(...)``."""
    return _escaped(value) if _NOT_PLAIN_IN_QUOTES.search(value) else f"'{value}'"


def column(value: str, engine: str) -> str:
    """``value`` as a quoted identifier."""
    return text('"' + value.replace('"', '""') + '"', engine)


def dimension_source(name: str) -> str:
    """The table a dimension is read from."""
    return name.replace("dim_", "")


def fact_source(name: str) -> str:
    """The table a fact is read from. ``fct_`` is the prefix of older models."""
    return name.removeprefix("fact_").removeprefix("fct_")


class Name(NamedTuple):
    field: str
    value: str
    is_column: bool = False  # written in quotes
    is_made: bool = False  # names a file, a dbt model and what the warehouse makes


def _names(logical: LogicalDraft) -> Iterator[Name]:
    """Each name of ``logical`` that the builder writes, as it writes it, with its field."""
    if logical.dv2 is not None:
        for hub in logical.dv2.hubs:
            yield Name("hubs[].hub_table_name", hub.hub_table_name, is_made=True)
            yield _source("hubs", hub.mapped_source_tables, hub.entity_name)
            for value in hub.business_key_columns:
                yield Name("hubs[].business_key_columns", value.strip(), True)
        for link in logical.dv2.links:
            yield Name("links[].link_table_name", link.link_table_name, is_made=True)
            for value in link.hubs_involved:
                yield Name("links[].hubs_involved", value, is_made=True)
            for key in link.join_keys[:1]:
                yield Name("links[].join_keys[].table1", key.table1)
                yield Name("links[].join_keys[].table2", key.table2)
            for key in link.join_keys:
                yield Name("links[].join_keys[].column1", key.column1.strip(), True)
                yield Name("links[].join_keys[].column2", key.column2.strip(), True)
        for satellite in logical.dv2.satellites:
            made = satellite.satellite_table_name
            yield Name("satellites[].satellite_table_name", made, is_made=True)
            yield Name("satellites[].parent_hub", satellite.parent_hub, is_made=True)
            yield _source("satellites", satellite.mapped_source_tables, satellite.entity_name)
            for value in satellite.attributes:
                yield Name("satellites[].attributes", value.strip(), True)
    if logical.dimensional is not None:
        for dimension in logical.dimensional.dimensions:
            yield Name("dimensions[].name", dimension.name, is_made=True)
            yield Name("dimensions[].name", dimension_source(dimension.name))
            for field in dimension.attributes:
                yield Name("dimensions[].attributes[].name", field.name.strip(), True)
        for fact in logical.dimensional.facts:
            yield Name("facts[].name", fact.name, is_made=True)
            for field in fact.measures:
                yield Name("facts[].measures[].name", field.name.strip(), True)
            for value in fact.foreign_keys:
                yield Name("facts[].foreign_keys", value.strip(), True)


def _source(kind: str, mapped: List[str], entity: str) -> Name:
    """The one name the builder takes a hub's or a satellite's rows from."""
    if mapped:
        return Name(f"{kind}[].mapped_source_tables", mapped[0])
    return Name(f"{kind}[].entity_name", entity)


def why_unwritable(name: Name, for_glue: bool = False) -> Optional[str]:
    """Why no writing helps ``name``, or ``None``."""
    from fluid_build.engines.dbt._glue_text import RULE, WHY, glue_unsafe

    value = name.value
    if _LINE_OR_CONTROL.search(value):
        return "it holds a line break or another control character, which ends a comment"
    if "\\" in value:
        return "it holds a backslash, which means different things in different warehouses"
    if "${" in value:
        return (
            "it holds ${, which Spark SQL replaces by a setting or an environment variable and "
            "Dataform runs"
        )
    if name.is_column and _THREE_QUOTES.search(value):
        return (
            "it holds a double quote at its start or end, or two in a row, and BigQuery reads "
            "three in a row as the start of a long string"
        )
    if _GLUE_ANYWHERE.search(value):
        return "it holds three apostrophes in a row or a word that is a command to dbt-glue"
    if for_glue and glue_unsafe(value):
        return f"it holds {RULE}, and {WHY}"
    if name.is_made and _NOT_IN_A_MADE_NAME.search(value):
        return (
            "it names a file and a table, and holds a quote, a semicolon, two hyphens in a row or "
            "an unusual space"
        )
    return None


def refuse_unwritable_names(logical: LogicalDraft, *, for_glue: bool = False) -> None:
    """Raise :class:`UnwritableName` for the first name that cannot be written as itself.
    ``for_glue``: a build sends its statements through dbt-glue."""
    for name in _names(logical):
        why = why_unwritable(name, for_glue)
        if why is not None:
            raise UnwritableName(
                f"the model's {name.field} {name.value!r} cannot be written into the SQL: {why}. "
                "Nothing was written. Rename it in the model."
            )
