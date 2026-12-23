# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The tables and views of the module that a Snowflake view's body reads.

A view the module makes (an expose view with a body, or one of the contract's ``views[]``) runs
SQL that names the relations it reads, which OpenTofu cannot see: without a dependency it may
create the view before its table, and Snowflake refuses a view over a relation that does not
exist yet. :func:`depend_on_read_relations` gives each ``snowflake_view`` of the module a
``depends_on`` its read relations, so the first apply makes the tables first.

The body is read with sqlglot (Snowflake dialect) scope by scope, so a CTE or a derived table is
not taken for a table, and each name is resolved as Snowflake resolves it: an unquoted part in
upper case, a quoted one as written, and a part the name leaves out from the view's own database
and schema. A body that cannot be read that way (it does not parse, names a relation through
``IDENTIFIER()``, or reads a table function) is taken to read every table of the module.

:func:`order_grants` makes each grant on a view that reads a governed table of the module (one
with a row access policy or a column mask, read directly or through another view of the module)
depend on that table and its column mask applications, so an apply makes the grant after them.
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Set, Tuple

#: A Snowflake object name as its parts, each as Snowflake resolves it.
Name = Tuple[str, ...]

#: The resources a view can read, and the ones it is.
_TABLES = ("snowflake_table", "snowflake_iceberg_table")
_VIEW = "snowflake_view"
_GRANT = "snowflake_grant_privileges_to_account_role"
_MASK = "snowflake_table_column_masking_policy_application"


#: A body longer than this is not read: it waits for every table (the time to parse it grows
#: with its size, and a view body of this size is no view a person writes).
_MAX_BODY = 100_000

#: A body with more syntax nodes, or more ``WITH`` entries, than these is not read either: it
#: waits for every table (sqlglot's scopes copy the ``WITH`` entries for each scope).
_MAX_NODES = 20_000
_MAX_CTES = 200

#: A part Snowflake takes unquoted, which it resolves in upper case.
_UNQUOTED = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


def _part(identifier: Any) -> Optional[str]:
    """One part of a name as Snowflake resolves it; ``None`` when there is none. A part that is
    not an identifier (a name made at run time) or not one Snowflake takes unquoted (a stage, a
    character outside ASCII) cannot be resolved here: :class:`ValueError`."""
    from sqlglot import expressions as exp

    if identifier is None:
        return None
    if not isinstance(identifier, exp.Identifier):
        raise ValueError("a name made at run time")
    if identifier.quoted:
        return identifier.name
    if not _UNQUOTED.fullmatch(identifier.name):
        raise ValueError("a name Snowflake does not take unquoted")
    return identifier.name.upper()


def _reads_columns_only(source: Any) -> bool:
    """Whether a table-function source of a scope reads no relation of its own: FLATTEN over a
    column (``LATERAL FLATTEN``, ``TABLE(FLATTEN(...))``), or a lateral subquery, whose own
    tables are read where it stands."""
    from sqlglot import expressions as exp

    expression = getattr(source, "expression", None)
    if isinstance(expression, exp.Lateral):
        return isinstance(expression.this, (exp.Explode, exp.Subquery))
    if isinstance(expression, exp.TableFromRows):
        return isinstance(expression.this, exp.Explode)
    return False


def read_names(statement: Any, database: str, schema: str) -> Optional[FrozenSet[Name]]:
    """The relations ``statement`` reads, as ``(database, schema, name)``, a part it leaves
    out taken from ``database`` and ``schema``; ``None`` when the body cannot be read: it does
    not parse as one query, is larger than :data:`_MAX_BODY`, :data:`_MAX_NODES` or
    :data:`_MAX_CTES`, names a relation it cannot resolve, names a table sqlglot cannot place
    in a scope, or reads a table function other than FLATTEN. Every table each scope names
    counts (``MATCH_RECOGNIZE`` included), but a name that scope's ``WITH`` defines, matched as
    Snowflake matches names (quoted as written, unquoted in upper case). Never raises, and
    sqlglot's own log stays quiet: it can quote the body."""
    if not isinstance(statement, str) or not statement.strip() or len(statement) > _MAX_BODY:
        return None
    import logging

    quiet = logging.getLogger("sqlglot")
    previous = quiet.level
    quiet.setLevel(logging.CRITICAL)
    try:
        return _read_names(statement, database, schema)
    except Exception:  # noqa: BLE001 - a body sqlglot cannot read is read as "every table"
        return None
    finally:
        quiet.setLevel(previous)


def _read_names(statement: str, database: str, schema: str) -> Optional[FrozenSet[Name]]:
    import sqlglot
    from sqlglot import expressions as exp
    from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
    from sqlglot.optimizer.scope import traverse_scope

    trees = [tree for tree in sqlglot.parse(statement, read="snowflake") if tree is not None]
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        return None  # a view's body is one query
    tree = trees[0]
    if sum(1 for _node in tree.walk()) > _MAX_NODES:
        return None
    if sum(1 for _cte in tree.find_all(exp.CTE)) > _MAX_CTES:
        return None
    for table in tree.find_all(exp.Table):  # before the names are folded: as written
        for part in (table.args.get("catalog"), table.args.get("db"), table.this):
            _part(part)  # a part Snowflake cannot resolve unquoted raises: unreadable
    tree = normalize_identifiers(tree, dialect="snowflake")
    names = set()
    placed = set()
    for scope in traverse_scope(tree):
        for source in scope.sources.values():
            if getattr(source, "is_udtf", False) and not _reads_columns_only(source):
                return None  # a table function: what it reads cannot be told
        for table in scope.tables:
            placed.add(id(table))
            catalog = _part(table.args.get("catalog"))
            db = _part(table.args.get("db"))
            name = _part(table.this)
            if not name:
                return None
            if catalog is None and db is None and name in scope.cte_sources:
                continue  # a name this scope's WITH defines
            names.add((catalog or database, db or schema, name))
    if any(id(table) not in placed for table in tree.find_all(exp.Table)):
        return None  # a table no scope accounts for: what it reads cannot be told
    return frozenset(names)


def _literal(resources: Mapping[str, Any], value: Any) -> Optional[str]:
    """The name a ``database`` or ``schema`` attribute gives: the literal, or the ``name`` of
    the module's own resource a reference points at."""
    from fluid_build.iac.naming import TofuExpr

    if isinstance(value, TofuExpr):
        inner = str(value)[2:-1]  # "${kind.key.name}"
        kind, _, rest = inner.partition(".")
        key, _, attribute = rest.rpartition(".")
        body = (resources.get(kind) or {}).get(key)
        if attribute != "name" or not isinstance(body, Mapping):
            return None
        return _literal(resources, body.get("name"))
    return value if isinstance(value, str) and value else None


def _relation(resources: Mapping[str, Any], body: Mapping[str, Any]) -> Optional[Name]:
    """The name the module gives a table or view resource, as Snowflake holds it (the provider
    creates each name as written)."""
    parts = (
        _literal(resources, body.get("database")),
        _literal(resources, body.get("schema")),
        _literal(resources, body.get("name")),
    )
    return parts if all(parts) else None  # type: ignore[return-value]


def _relations(resources: Mapping[str, Any]) -> Iterator[Tuple[str, Name, Mapping[str, Any]]]:
    for kind in (*_TABLES, _VIEW):
        for key, body in (resources.get(kind) or {}).items():
            if isinstance(body, Mapping):
                name = _relation(resources, body)
                if name is not None:
                    yield f"{kind}.{key}", name, body


def read_relations(resources: Mapping[str, Any]) -> Dict[str, List[str]]:
    """For each view of the module, the addresses of the module's tables and views its body
    reads (every resource of a name, when two share one): every table of the module when the
    body cannot be read, and then no view, so an unreadable body never waits on a view that
    might read it."""
    relations = list(_relations(resources))
    named: Dict[Name, List[str]] = {}
    for address, name, _body in relations:
        named.setdefault(name, []).append(address)
    tables = sorted(address for address, _name, _body in relations if not address.startswith(_VIEW))
    found: Dict[str, List[str]] = {}
    for address, own, body in relations:
        if not address.startswith(_VIEW + "."):
            continue
        read = read_names(body.get("statement"), own[0], own[1])
        if read is None:
            found[address] = [table for table in tables if table != address]
        else:
            found[address] = sorted(
                {target for name in read for target in named.get(name, []) if target != address}
            )
    return found


def depend_on_read_relations(resources: Dict[str, Any]) -> Dict[str, List[str]]:
    """Give each ``snowflake_view`` of ``resources`` a ``depends_on`` the module's relations
    its body reads (:func:`read_relations`), beside what it already depends on; the reads, for
    :func:`order_grants`."""
    views = resources.get(_VIEW) or {}
    reads = read_relations(resources)
    for address, read in reads.items():
        if not read:
            continue
        body = views[address.split(".", 1)[1]]
        held = list(body.get("depends_on") or [])
        body["depends_on"] = held + [target for target in read if target not in held]
    return reads


def _refers(value: Any, address: str) -> bool:
    """Whether ``value`` is a reference to an attribute of the resource at ``address``."""
    return isinstance(value, str) and value.startswith("${" + address + ".")


def _referenced(value: Any) -> Optional[str]:
    """The address of the resource a ``${kind.key.attribute}`` reference points at."""
    if not (isinstance(value, str) and value.startswith("${") and value.endswith("}")):
        return None
    kind, _, rest = value[2:-1].partition(".")
    key, _, _attribute = rest.rpartition(".")
    return f"{kind}.{key}" if kind and key else None


def _governed_tables(resources: Mapping[str, Any]) -> Dict[str, List[str]]:
    """Each table of the module with a row access policy or a column mask, to the addresses that
    put them there: the table itself (its ``row_access_policy``) and its mask applications."""
    masks: Dict[str, List[str]] = {}
    for key, attached in (resources.get(_MASK) or {}).items():
        table = _referenced(attached.get("table")) if isinstance(attached, Mapping) else None
        if table is not None:
            masks.setdefault(table, []).append(f"{_MASK}.{key}")
    found: Dict[str, List[str]] = {}
    for kind in _TABLES:
        for key, body in (resources.get(kind) or {}).items():
            address = f"{kind}.{key}"
            applied = sorted(masks.get(address, []))
            if applied or (isinstance(body, Mapping) and body.get("row_access_policy")):
                found[address] = [address, *applied]
    return found


def governed_views(
    resources: Mapping[str, Any], reads: Optional[Mapping[str, List[str]]] = None
) -> Dict[str, List[str]]:
    """Each view of the module that reads a governed table, directly or through another view of
    the module, to the governed tables it reads (sorted). Worked out without recursion: views in
    the order their reads allow (each after the views it reads), and those that read each other
    in turn until nothing changes."""
    governed = _governed_tables(resources)
    reads = read_relations(resources) if reads is None else reads
    views = list(reads)
    direct = {view: {r for r in reads[view] if r in governed} for view in views}
    through = {view: [r for r in reads[view] if r in reads and r != view] for view in views}
    found: Dict[str, Set[str]] = {view: set(direct[view]) for view in views}
    waiting = {view: len(set(through[view])) for view in views}
    readers: Dict[str, List[str]] = {}
    for view in views:
        for read in set(through[view]):
            readers.setdefault(read, []).append(view)
    ready = [view for view in views if waiting[view] == 0]
    done: Set[str] = set()
    while ready:
        view = ready.pop()
        done.add(view)
        for read in through[view]:
            found[view] |= found[read]
        for reader in readers.get(view, []):
            waiting[reader] -= 1
            if waiting[reader] == 0:
                ready.append(reader)
    left = [view for view in views if view not in done]  # views that read each other
    changed = True
    while changed:
        changed = False
        for view in left:
            grown = found[view].union(*(found[read] for read in through[view]))
            if grown != found[view]:
                found[view] = grown
                changed = True
    return {view: sorted(tables) for view, tables in found.items() if tables}


def _names_view(target: Mapping[str, Any], view: str, name: Optional[Name]) -> bool:
    """Whether a grant's ``on_schema_object`` is the view at ``view``: a reference to it, or a
    literal name of a relation type (``snowflake._RELATION_TYPES``: a table and a view share one
    namespace in a schema) whose parts, read as the provider reads them (each as written, its
    quotes taken off: ``snowflake._object_parts``), are the view's name."""
    from .snowflake import _RELATION_TYPES, _object_parts  # here: snowflake imports this module

    object_name = target.get("object_name")
    if _refers(object_name, view):
        return True
    if name is None or str(target.get("object_type") or "").strip().upper() not in _RELATION_TYPES:
        return False
    if not isinstance(object_name, str) or object_name.startswith("${"):
        return False
    return _object_parts(object_name) == name


def order_grants(
    resources: Dict[str, Any], reads: Optional[Mapping[str, List[str]]] = None
) -> None:
    """Make every grant on a view over a governed table wait for that table and its mask
    applications (:func:`governed_views`), beside what it already waits for. ``reads`` is
    :func:`depend_on_read_relations`'s result, read again when not given."""
    grants = resources.get(_GRANT) or {}
    if not grants:
        return
    governed = _governed_tables(resources)
    views = resources.get(_VIEW) or {}
    for view, tables in governed_views(resources, reads).items():
        waits = sorted({address for table in tables for address in governed[table]})
        name = _relation(resources, views.get(view.split(".", 1)[1]) or {})
        for body in grants.values():
            target = (body.get("on_schema_object") or {}) if isinstance(body, Mapping) else {}
            if not _names_view(target, view, name):
                continue
            held = list(body.get("depends_on") or [])
            body["depends_on"] = held + [address for address in waits if address not in held]
