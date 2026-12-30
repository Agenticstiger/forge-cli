# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the text of a dbt model says: the settings of its ``config()``, and the tables it reads.

The Jinja is parsed and never run, so what a macro, a variable or a function gives is not known.
SQL that Jinja or sqlglot cannot parse says nothing."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Set

from ._relations import Relation

_MOST_SQL = 200_000
_DIALECTS = frozenset({"bigquery", "databricks", "snowflake"})
#: What stands in the SQL for an expression that dbt fills in, and for ``{{ this }}``.
_OPEN, _THIS, _ENV = "dbt_fills_in_", "dbt_this_model", "dbt_env_var_"
#: ``do``, and ``break`` and ``continue`` (``dbt_common/clients/jinja.py``).
_DBT_TAGS = ("jinja2.ext.do", "jinja2.ext.loopcontrols")
#: A setting whose value only dbt knows.
UNKNOWN = "{{ }}"


@dataclass(frozen=True)
class ModelSql:
    """``config`` has the settings that the SQL makes itself. ``reads`` are the tables it reads by
    name on every path through its ``{% if %}``, and ``reads_itself`` says the same of
    ``{{ this }}``."""

    config: Dict[str, Any] = field(default_factory=dict)
    reads: FrozenSet[Relation] = frozenset()
    reads_itself: bool = False


def read_model(sql: str, adapter: Optional[str]) -> ModelSql:
    tree = _tree(sql)
    if tree is None:
        return ModelSql()
    try:
        config = _config(tree)
        paths = {_text(tree.body, path) for path in range(_paths(tree))}
        found = [_tables(text, adapter) for text in paths]
    except RecursionError:
        return ModelSql()
    # A path that is no SQL is none that dbt takes: two ``{% if %}where ...{% endif %}``, say.
    reads = [each for each in found if each is not None]
    always: Set[Relation] = set.intersection(*reads) if reads else set()
    this = Relation(None, None, _THIS)
    return ModelSql(config, frozenset(always - {this}), this in always)


def config_of(sql: str) -> Dict[str, Any]:
    """The settings that the SQL of a model makes itself in its ``config()``."""
    tree = _tree(sql)
    try:
        return _config(tree) if tree is not None else {}
    except RecursionError:
        return {}


def _tree(sql: str) -> Any:
    """The parsed Jinja, ``None`` where there is none to read, with the tags that dbt adds."""
    from jinja2 import Environment, TemplateError

    if not sql or len(sql) > _MOST_SQL:
        return None
    try:
        return Environment(autoescape=True, extensions=_DBT_TAGS).parse(sql)
    except (TemplateError, RecursionError):
        return None


def _config(tree: Any) -> Dict[str, Any]:
    """The settings of each ``config(...)`` and ``config.set(...)``, the last one of a name."""
    from jinja2 import nodes

    found: Dict[str, Any] = {}

    def value(node: Any) -> Any:
        return node.value if isinstance(node, nodes.Const) else UNKNOWN

    def pairs(node: Any) -> None:
        if isinstance(node, nodes.Dict):
            for item in node.items:
                if isinstance(item.key, nodes.Const):
                    found[str(item.key.value)] = value(item.value)
        elif isinstance(node, nodes.Call) and getattr(node.node, "name", None) == "dict":
            found.update({each.key: value(each.value) for each in node.kwargs})

    for call in tree.find_all(nodes.Call):
        to = call.node
        if isinstance(to, nodes.Name) and to.name == "config":
            for each in (*call.args, call.dyn_kwargs):
                pairs(each)
            found.update({each.key: value(each.value) for each in call.kwargs})
        elif (
            isinstance(to, nodes.Getattr)
            and to.attr == "set"
            and isinstance(to.node, nodes.Name)
            and to.node.name == "config"
            and len(call.args) == 2
            and isinstance(call.args[0], nodes.Const)
        ):
            found[str(call.args[0].value)] = value(call.args[1])
    return found


def _paths(tree: Any) -> int:
    """How many ways through an ``{% if %}`` there are: its body, each ``elif``, and the rest."""
    from jinja2 import nodes

    return max([2 + len(each.elif_) for each in tree.find_all(nodes.If)], default=1)


def _text(body: List[Any], path: int) -> str:
    """The SQL on one path, the same way through every ``{% if %}``."""
    from jinja2 import nodes

    out: List[str] = []
    for node in body:
        if isinstance(node, nodes.Output):
            out += [_shown(each) for each in node.nodes]
        elif isinstance(node, nodes.If):
            ways = [node.body, *(each.body for each in node.elif_)]
            out.append(_text(ways[path] if path < len(ways) else node.else_, path))
        elif isinstance(node, nodes.For):
            out.append(_text(node.body, path))
        else:
            out.append(" ")
    return "".join(out)


def _shown(node: Any) -> str:
    from jinja2 import nodes

    if isinstance(node, nodes.TemplateData):
        return str(node.data)
    if isinstance(node, nodes.Name) and node.name == "this":
        return _THIS
    if (
        isinstance(node, nodes.Call)
        and isinstance(node.node, nodes.Name)
        and node.node.name == "env_var"
        and node.args
        and isinstance(node.args[0], nodes.Const)
        and str(node.args[0].value).isidentifier()
    ):
        return f"{_ENV}{node.args[0].value}"
    to = node.node if isinstance(node, nodes.Call) else None
    to = to.node if isinstance(to, nodes.Getattr) else to
    if isinstance(to, nodes.Name) and to.name == "config":
        return " "
    return f"{_OPEN}{node.lineno}"


def _tables(text: str, adapter: Optional[str]) -> Optional[Set[Relation]]:
    """The tables that one query reads, ``None`` where the text is not one query. A name that
    its ``WITH`` defines is none, where the ``WITH`` counts: ``with loans as (select * from
    loans)`` reads the table."""
    import sqlglot
    from sqlglot import expressions as exp
    from sqlglot.optimizer.scope import traverse_scope

    quiet, found = logging.getLogger("sqlglot"), set()
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        trees = [
            tree
            for tree in sqlglot.parse(text, read=adapter if adapter in _DIALECTS else None)
            if tree is not None
        ]
        if len(trees) != 1 or not isinstance(trees[0], exp.Query):
            return None
        for scope in traverse_scope(trees[0]):
            for table in scope.tables:
                if not table.name or (not table.db and table.name in scope.cte_sources):
                    continue
                parts = (table.args.get("catalog"), table.args.get("db"), table.this)
                found.add(Relation(*(_part(part, adapter) for part in parts)))
    except Exception:  # noqa: BLE001 - sqlglot raises its own errors and Python's
        return None
    finally:
        quiet.setLevel(level)
    return found


def _part(identifier: Any, adapter: Optional[str]) -> Optional[str]:
    name = str(getattr(identifier, "name", "") or "")
    if not name:
        return None
    if name.startswith(_ENV):
        return "{{ env_var('" + name[len(_ENV) :] + "') }}"
    if _OPEN in name.lower() or _ENV in name:
        return UNKNOWN
    if adapter == "snowflake" and identifier.args.get("quoted") and name != name.upper():
        return UNKNOWN  # another object than the one dbt builds, whose name it does not quote
    return name
