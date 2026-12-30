# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What another product's contract brings into ``sources.yml`` is a name, and never SQL.

A consumed product can belong to another team. dbt writes the location of its expose into every
statement that reads the source, and its cursor column and freshness filter, as they are, into the
query of ``dbt source freshness``. So each of them has to be what it is called: a name, a column,
a plain condition.
"""

from __future__ import annotations

import re
from typing import Any, Iterator, List, Mapping, Optional, Pattern, Tuple

from fluid_build._errors import FluidUserError, doc_url
from fluid_build.util.dbt_jinja import QUOTED_PLAIN_NAME

#: The adapters that put each part of a relation in quotes, by the quote policy in their packages
#: (read in the versions that ``build_runners/dbt/runner.py`` pins), and the platforms that forge
#: runs with one of them. Every other one counts as writing names bare, as Snowflake, Spark and
#: Glue do: there a space is enough to go on with a clause of its own.
WRITES_QUOTES = frozenset(
    {"athena", "bigquery", "clickhouse", "databricks", "duckdb", "postgres", "redshift", "trino"}
    | {"aws", "gcp", "local"}
)
_PART = r"""(?:[\w$]+(?:-[\w$]+)*|"[\w $.-]+"|`[\w .-]+`)"""
#: One name, with the parts before it, where no quotes stand around it.
_BARE_NAME = re.compile(rf"{_PART}(?:\.{_PART})*")
#: What leaves the quotes, where they do. dbt-adapters before 1.24.6 does not double one in a name,
#: and the queries for metadata put a name into apostrophes (``upper('{{ relation.identifier }}')``
#: in dbt-snowflake and dbt-bigquery, for ``dbt source freshness``).
_LEAVES_QUOTES = re.compile(r"""["'`\\\x00-\x1f\x7f]""")
#: What a condition on the rows of one table does not need, and a second query does; and a quote
#: that is left when every text in quotes is taken out.
_ANOTHER_QUERY = re.compile(
    r"\b(union|intersect|except|minus|from|table|join|with|into|values)\b|['\"`]", re.IGNORECASE
)
_IN_QUOTES = re.compile(r"""'[^']*'|"[^"]*"|`[^`]*`""")
_COLUMN = re.compile(r"[^\W\d][\w$]*(\.[^\W\d][\w$]*)*")


class UpstreamTextError(FluidUserError):
    """A consumed product's contract holds text that dbt would write into SQL as more than a name."""


def reduced(text: str, placeholder: Pattern[str]) -> str:
    """``text`` with each placeholder as its default, or as one letter when it has none.
    ``placeholder``: ``sources._PLACEHOLDER_RE``, which becomes ``env_var(...)``, so only the
    default (group 6) of the contract reaches SQL."""
    return placeholder.sub(lambda m: "x" if m.group(6) is None else m.group(6), text)


def is_one_name(text: str, *, bare: bool) -> bool:
    """Whether ``text``, reduced, is one name for dbt."""
    text = text.strip()
    if not text or QUOTED_PLAIN_NAME.fullmatch(text):
        return True
    return bool(_BARE_NAME.fullmatch(text)) if bare else not _LEAVES_QUOTES.search(text)


def relation_field(
    location: Mapping[str, Any], placeholder: Pattern[str], *, bare: bool
) -> Optional[str]:
    """The field of ``location`` that names the relation, or None when it names none.

    The path of files (``raw/orders/``) is one where dbt puts it in quotes. Where it does not, a
    path is no name of a table, so the expose counts as one that names none."""
    for field in ("table", "object", "view", "path"):
        value = location.get(field)
        if isinstance(value, str) and value.strip():
            if field == "path" and not is_one_name(reduced(value, placeholder), bare=bare):
                return None if bare else field
            return field
    return None


def written_location(
    location: Mapping[str, Any], placeholder: Pattern[str], *, bare: bool
) -> Iterator[Tuple[str, str]]:
    """``(field, text)`` of the location values that ``sources.yml`` gets
    (``sources._resolve_binding`` writes the same ones)."""
    schema = "schema" if location.get("schema") else "dataset"
    for field in ("database", schema, relation_field(location, placeholder, bare=bare)):
        value = location.get(field) if field else None
        if field and value is not None and str(value).strip():
            yield field, str(value)  # a list or a number is written as its text


def is_condition(text: Any) -> bool:
    """Whether ``text`` is a condition on the rows of the table, and no query of its own."""
    from fluid_build.providers._sql_safety import validate_sql_expression_allowlist

    try:
        rest = _IN_QUOTES.sub("x", validate_sql_expression_allowlist(text))
    except ValueError:
        return False
    depth = 0
    for bracket in re.findall(r"[()]", rest):
        depth += 1 if bracket == "(" else -1
        if depth < 0:
            return False
    return depth == 0 and not _ANOTHER_QUERY.search(rest)


def upstream_refusals(
    expose: Mapping[str, Any],
    cursor: Optional[str],
    freshness: Optional[Mapping[str, Any]],
    placeholder: Pattern[str],
    *,
    bare: bool,
) -> List[str]:
    """The fields of a consumed ``expose`` that are not what they are called. ``cursor``: the column
    of ``loaded_at_field``. ``freshness``: the block that is written."""
    binding = expose.get("binding")
    found = binding.get("location") if isinstance(binding, Mapping) else None
    location = found if isinstance(found, Mapping) else {}
    fields = [
        f"binding.location.{field}"
        for field, value in written_location(location, placeholder, bare=bare)
        if not is_one_name(reduced(value, placeholder), bare=bare)
    ]
    if cursor and not (_COLUMN.fullmatch(cursor) or QUOTED_PLAIN_NAME.fullmatch(cursor)):
        fields.append("cursor field")
    condition = freshness.get("filter") if freshness else None
    if condition is not None and not is_condition(condition):
        fields.append("contract.freshness.filter")
    return fields


def refuse_upstream_text(product: Any, expose: Any, fields: List[str], *, bare: bool) -> None:
    """Raise :class:`UpstreamTextError` that names ``fields`` (never their values), if any."""
    if not fields:
        return
    space = (
        " A name with a space goes in quotes: double ones on Snowflake, backticks on Spark and Glue."
        if bare
        else ""
    )
    raise UpstreamTextError(
        what=(
            f"consumes: the expose {expose!r} of the product {product!r} has a "
            f"{' and a '.join(fields)} that is not a plain name or condition"
        ),
        why="dbt would write it into its SQL, and what follows the name would run.",
        fix=f"Have {product!r} write it plainly.{space}",
        doc=doc_url(),
        extras={"product": product, "expose": expose, "fields": list(fields)},
    )
