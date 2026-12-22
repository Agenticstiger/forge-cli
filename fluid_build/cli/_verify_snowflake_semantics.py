# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` for a Snowflake expose's semantic view: is it there, as the contract says.

The view is compiled from the contract as ``fluid apply`` compiles it
(:func:`fluid_build.iac.providers.snowflake_semantics.plan_semantic_views`), with the names
verify reads, and compared with what Snowflake holds:

* it exists (``SHOW SEMANTIC VIEWS``);
* its tables, dimensions and metrics are the contract's (``DESCRIBE SEMANTIC VIEW``): the
  provider cannot see a change made to them outside ``fluid apply``, so this is where one shows;
* it answers: ``SELECT * FROM SEMANTIC_VIEW(... DIMENSIONS ... METRICS ...) LIMIT 0`` compiles
  every expression, so a column its table no longer has is found here, not by its first
  reader;
* ``SELECT`` on it is held by exactly the roles that read every table it names
  (``SHOW GRANTS ON SEMANTIC VIEW``): one more would read the tables through the view.

The result is one ``semantic_view`` dimension, merged as the other platform dimensions are. A
read that fails is an ``error`` dimension; Snowflake's own error text is never shown, only its
number.
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from fluid_build._errors import spell
from fluid_build.cli._verify_snowflake_platform import _error_number, _like_pattern
from fluid_build.providers._sql_safety import quote_string_literal
from fluid_build.util.excerpt import printable

LOG = logging.getLogger("fluid.cli.verify.snowflake_semantics")

Query = Callable[..., Any]

#: The dimension this module adds.
SEMANTIC_VIEW_DIMENSION = "semantic_view"

#: How many differences a message lists before it says how many more there are.
_SHOWN = 5

_FIX_DEFINITION = (
    "Run fluid apply. If it plans no change, the semantic view was changed outside it, which it "
    "cannot see: drop the semantic view and run fluid apply, which creates it again from the "
    "contract"
)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _rendered(
    contract: Mapping[str, Any], expose: Mapping[str, Any], database: str, schema: str, table: str
) -> Dict[str, Any]:
    """``contract`` as ``fluid apply`` compiles it, the expose under check at the names verify
    was given: every ``{{ env.NAME }}`` placeholder filled, as apply fills them before it emits
    (roles, legacy grants and locations alike), and each location at least, when a placeholder
    cannot be filled here."""
    from fluid_build.cli._common import resolve_env_templates_in_contract
    from fluid_build.providers.snowflake.util.config import resolve_env_templates

    try:
        out = copy.deepcopy(dict(resolve_env_templates_in_contract(copy.deepcopy(dict(contract)))))
    except Exception:  # noqa: BLE001 - an unset variable: the locations are filled one by one
        out = copy.deepcopy(dict(contract))
    found = out.get("exposes")
    exposes: List[Any] = found if isinstance(found, list) else []
    for position, entry in enumerate(exposes):
        if not isinstance(entry, dict):
            continue
        binding = entry.get("binding")
        loc = binding.get("location") if isinstance(binding, dict) else None
        if not isinstance(loc, dict):
            continue
        original = (contract.get("exposes") or [])[position]
        if original is expose or original == expose:
            loc.update(database=database, schema=schema)
            loc["view" if "view" in loc and "table" not in loc else "table"] = table
            continue
        for key in ("database", "schema", "table", "view"):
            if isinstance(loc.get(key), str):
                loc[key] = resolve_env_templates(loc[key])
    return out


def _scan(query: Query, statement: str, columns: Tuple[str, ...]) -> List[Dict[str, Any]]:
    """Run ``statement`` (a SHOW or DESCRIBE) and read ``columns`` of its result by name."""
    query(statement)
    names = ", ".join(_quoted(c) for c in columns)
    rows = query(f"SELECT {names} FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))")
    return [dict(zip(columns, tuple(r), strict=False)) for r in rows or []]


def _key_list(value: Any) -> List[str]:
    """A ``PRIMARY_KEY`` row's value (``["SITE_ID"]``) as its columns; none when it is absent."""
    if not value:
        return []
    try:
        parsed = json.loads(str(value))
    except ValueError:
        return [str(value)]
    return [str(c) for c in parsed] if isinstance(parsed, list) else [str(parsed)]


def _differences(view: Any, described: List[Dict[str, Any]]) -> List[str]:
    """What Snowflake's view holds otherwise than the contract's, in the contract's order: its
    tables, then its dimensions, then its metrics, each followed by what Snowflake holds and the
    contract does not, sorted by name. The order Snowflake describes the view in changes none of
    it. A view made by hand can hold any text, so every name and expression is quoted on one
    line, each character that is not printable as ``?``, as the console and the report show it."""
    actual_tables: Dict[str, Dict[str, str]] = {}
    actual: Dict[str, Dict[Tuple[str, str], str]] = {"DIMENSION": {}, "METRIC": {}}
    for row in described:
        kind = str(row.get("object_kind") or "")
        name = str(row.get("object_name") or "")
        prop = str(row.get("property") or "")
        value = row.get("property_value")
        if kind == "TABLE":
            actual_tables.setdefault(name, {})[prop] = "" if value is None else str(value)
        elif kind in actual and prop == "EXPRESSION":
            actual[kind][(str(row.get("parent_entity") or ""), name)] = str(value or "")
    out: List[str] = []
    for table in view.tables:
        held = actual_tables.pop(table.alias, None)
        if held is None:
            out.append(f"table {printable(table.alias)} is missing")
            continue
        base = (
            held.get("BASE_TABLE_DATABASE_NAME"),
            held.get("BASE_TABLE_SCHEMA_NAME"),
            held.get("BASE_TABLE_NAME"),
        )
        if base != (table.database, table.schema, table.table):
            out.append(
                f"table {printable(table.alias)} reads {'.'.join(printable(p) for p in base)}"
            )
        key = _key_list(held.get("PRIMARY_KEY"))
        if key != list(table.primary_key):
            out.append(
                f"table {printable(table.alias)} has the primary key "
                f"{', '.join(printable(c) for c in key) or 'none'}, the contract gives "
                f"{', '.join(printable(c) for c in table.primary_key) or 'none'}"
            )
    out.extend(f"table {printable(alias)} is not the contract's" for alias in sorted(actual_tables))
    for kind, fields in (("DIMENSION", view.dimensions), ("METRIC", view.metrics)):
        remaining: Dict[Tuple[str, str], str] = dict(actual[kind])
        for item in fields:
            found = remaining.pop((item.table, item.name), None)
            label = f"{kind.lower()} {printable(item.table)}.{printable(item.name)}"
            if found is None:
                out.append(f"{label} is missing")
            elif found.strip() != item.sql.strip():
                out.append(
                    f"{label} is '{printable(found)}', the contract gives '{printable(item.sql)}'"
                )
        out.extend(
            f"{kind.lower()} {printable(t)}.{printable(n)} is not the contract's"
            for t, n in sorted(remaining)
        )
    return out


def _answers(query: Query, fqn: str, view: Any) -> Optional[str]:
    """``None`` when every expression compiles, else the Snowflake error number."""
    main = view.tables[0].alias
    groups: List[Tuple[List[str], List[str]]] = [
        (
            [f.qualified for f in view.dimensions if f.table == main],
            [f.qualified for f in view.metrics],
        )
    ]
    for table in view.tables[1:]:
        joined = [f.qualified for f in view.dimensions if f.table == table.alias]
        groups.append((joined, []))
        if joined and view.metrics:
            # A joined table's dimension with the main table's metrics compiles the join: a
            # relationship dropped or broken outside fluid apply fails here.
            groups.append((joined, [f.qualified for f in view.metrics]))
    for dimensions, metrics in groups:
        if not dimensions and not metrics:
            continue
        parts = [f"SEMANTIC_VIEW({fqn}"]
        if dimensions:
            parts.append("DIMENSIONS " + ", ".join(dimensions))
        if metrics:
            parts.append("METRICS " + ", ".join(metrics))
        try:
            query(f"SELECT * FROM {' '.join(parts)}) LIMIT 0")
        except Exception as exc:  # noqa: BLE001 - its number is the result
            return _error_number(exc) or " (no error number)"
    return None


def semantic_view_dimension(
    query: Query,
    expose: Mapping[str, Any],
    contract: Mapping[str, Any],
    database: str,
    schema: str,
    table: str,
) -> Optional[Dict[str, Any]]:
    """The ``semantic_view`` dimension of a Snowflake expose that declares ``semantics`` and
    gets a view, else ``None``."""
    from fluid_build.iac.providers.snowflake_semantics import (
        _expose_id,
        _where,
        plan_semantic_views,
    )

    if not isinstance(expose.get("semantics"), Mapping):
        return None
    try:
        plan = plan_semantic_views(_rendered(contract, expose, database, schema, table))
    except Exception:  # noqa: BLE001 - a contract the module refuses is reported as such
        return {"status": "error", "message": "could not compile the expose's semantics"}
    listed = contract.get("exposes")
    exposes: List[Any] = listed if isinstance(listed, list) else []
    index = next((i for i, e in enumerate(exposes) if e is expose), None)
    if index is None:
        index = next((i for i, e in enumerate(exposes) if e == expose), 0)
    expose_id = _expose_id(expose, index)
    view = next((v for v in plan.views if v.expose_id == expose_id), None)
    if view is None:
        own = [r for r in plan.refusals if str(r).startswith(f"{_where(expose, index)} ")]
        if own:
            return {
                "status": "error",
                "message": f"the semantics are refused, so no semantic view is checked: {own[0]}",
            }
        return None
    fqn = ".".join(_quoted(p) for p in (view.database, view.schema, view.name))
    shown = ".".join(spell(p) for p in (view.database, view.schema, view.name))
    dimension: Dict[str, Any] = {
        "expected": shown,
        "dimensions": len(view.dimensions),
        "metrics": len(view.metrics),
    }
    try:
        listed = _scan(
            query,
            f"SHOW SEMANTIC VIEWS LIKE {quote_string_literal(_like_pattern(view.name))} IN SCHEMA "
            f"{_quoted(view.database)}.{_quoted(view.schema)}",
            ("name",),
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "message": f"could not list the semantic views{_error_number(exc)}",
        }
    if not any(str(row.get("name")) == view.name for row in listed):
        dimension.update(
            status="fail",
            message=f"the semantic view {shown} does not exist",
            fix="Run fluid apply",
        )
        return dimension
    try:
        described = _scan(
            query,
            f"DESCRIBE SEMANTIC VIEW {fqn}",
            ("object_kind", "object_name", "parent_entity", "property", "property_value"),
        )
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "message": f"could not describe {shown}{_error_number(exc)}"}
    problems = _differences(view, described)
    if problems:
        more = (
            f"; and {len(problems) - _SHOWN} more, which the --out report lists under differences"
            if len(problems) > _SHOWN
            else ""
        )
        dimension.update(
            status="fail",
            message=f"the semantic view {shown} differs from the contract: "
            + "; ".join(problems[:_SHOWN])
            + more,
            fix=_FIX_DEFINITION,
            differences=problems,
        )
        return dimension
    failed = _answers(query, fqn, view)
    if failed is not None:
        dimension.update(
            status="fail",
            message=f"the semantic view {shown} does not answer{failed}: a column it reads may be "
            "gone from its table",
            fix="Build the table with the columns the semantics read, or change the semantics; "
            "then run fluid apply",
        )
        return dimension
    try:
        grants = _scan(
            query,
            f"SHOW GRANTS ON SEMANTIC VIEW {fqn}",
            ("privilege", "granted_to", "grantee_name"),
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "message": f"could not read the grants on {shown}{_error_number(exc)}",
        }
    selects = [g for g in grants if str(g.get("privilege")) == "SELECT"]
    held = sorted(str(g.get("grantee_name")) for g in selects if str(g.get("granted_to")) == "ROLE")
    # SELECT to anything but an account role (a database role, an application role, a share)
    # is never the contract's: forge grants the view to account roles only.
    others = sorted(
        f"{g.get('granted_to')} {g.get('grantee_name')}"
        for g in selects
        if str(g.get("granted_to")) != "ROLE"
    )
    expected = list(view.readers)
    dimension.update(expected_readers=expected, actual_readers=held + others)
    missing = [r for r in expected if r not in held]
    extra = [r for r in held if r not in expected] + others
    if missing or extra:
        said = []
        if missing:
            said.append(
                f"{', '.join(spell(r) for r in missing)} cannot query it (fluid apply grants it "
                "SELECT on the view once the module grants it SELECT on every table it names)"
            )
        if extra:
            said.append(
                f"{', '.join(printable(r) for r in extra)} can query it without reading every table "
                "it names"
            )
        dimension.update(
            status="fail",
            message=f"the semantic view {shown} matches the contract, but " + "; ".join(said),
            fix=(
                "Run fluid apply"
                if missing and not extra
                else "Revoke SELECT on the semantic "
                "view from the roles the contract does not name as readers of every table it names, "
                "then run fluid apply"
            ),
        )
        return dimension
    dimension.update(
        status="pass",
        message=f"the semantic view {shown} matches the contract and answers",
    )
    return dimension


__all__ = ["SEMANTIC_VIEW_DIMENSION", "semantic_view_dimension"]
