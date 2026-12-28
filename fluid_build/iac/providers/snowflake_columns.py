# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How the Snowflake module names the columns of a table it writes.

A build that creates a table without quoting (dbt, plain SQL) names its plain columns in upper
case, so the module writes them the same way (:func:`snowflake_column_name`): a mask, a row
access policy and a column tag name a column by its exact name, and a table a build recreates
must still hold it. Two declared columns that become one name this way cannot both exist, so
the module refuses them. And a mask's attachment used to be addressed by the declared spelling;
:func:`forgotten_applications` lists those old addresses, which a module forgets (without
destroying anything) so a state written before the change converges.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ...policy.column_selection import ColumnSelectionError, selected_columns
from ..base import UnsupportedBindingError
from ..naming import safe_ident, tofu_ref, unique_ident
from ..provider_match import is_cloud
from .snowflake_bindings import snowflake_column_name
from .snowflake_public import PUBLIC
from .snowflake_tags import _COLUMN_RELATIONS, _expose_object

_APPLICATION = "snowflake_table_column_masking_policy_application"


def application_address(cid: str, key: str, column: str) -> str:
    """The resource name of the attachment of a masking policy to ``column`` of the table
    resource ``key``: the name the module writes for the column, so it is the same whichever way
    the contract spells it."""
    return unique_ident(f"{cid}_{key}_mask_{snowflake_column_name(column)}")


def _restricted_columns(exposure: Mapping[str, Any]) -> List[str]:
    """Every column a ``policy.authz.columnRestrictions`` entry covers, any access: the names in
    its ``columns`` and the columns its ``tag`` selects. An entry whose columns cannot be told
    adds only the names its ``columns`` writes: the emitter refuses such an entry, so no module
    is written for it."""
    policy = exposure.get("policy")
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    rules = authz.get("columnRestrictions") if isinstance(authz, Mapping) else None
    out: List[str] = []
    for rule in rules if isinstance(rules, (list, tuple)) else []:
        try:
            out.extend(selected_columns(exposure, rule))
            continue
        except ColumnSelectionError:
            # The emitter refuses this entry (column_access.restrictions_for), so no module is
            # written for it: only the names its ``columns`` writes are read here.
            pass
        columns = rule.get("columns") if isinstance(rule, Mapping) else None
        if isinstance(columns, (list, tuple)):
            out.extend(c for c in columns if isinstance(c, str))
    return out


def forgotten_applications(contract: Mapping[str, Any]) -> List[str]:
    """The addresses (``<type>.<name>``) mask attachments had before columns were named in
    upper case, as a superset: for each Snowflake table or Iceberg table the module writes, each
    column a restriction names is matched to the schema column it names (case-insensitively) and
    ``unique_ident(f"{cid}_{key}_mask_{declared schema spelling}")`` is listed when it differs
    from the current address. An address never in state is harmless to list; an address the
    module writes now is never listed."""
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    out = set()
    exposes = contract.get("exposes")
    written = []
    current: set = set()
    for exposure in exposes if isinstance(exposes, (list, tuple)) else []:
        if not isinstance(exposure, Mapping) or not _writes_columns(exposure):
            continue
        located = _expose_object(exposure, cid)
        if located is None:
            continue
        key = located[1]
        names = _schema_names(exposure)
        written.append((exposure, key, names))
        current.update(application_address(cid, key, name) for name in names)
    # An old address that another expose writes now is never forgotten: tofu refuses a
    # ``removed`` block for an address that still has a resource.
    for exposure, key, names in written:
        by_lower = {name.lower(): name for name in names}
        for column in _restricted_columns(exposure):
            declared = by_lower.get(column.lower())
            if declared is None:
                continue
            old = unique_ident(f"{cid}_{key}_mask_{declared}")
            if old not in current:
                out.add(f"{_APPLICATION}.{old}")
    return sorted(out)


def _schema_names(exposure: Mapping[str, Any]) -> List[str]:
    inner = exposure.get("contract")
    schema = inner.get("schema") if isinstance(inner, Mapping) else None
    if not isinstance(schema, (list, tuple)):
        return []
    return [c["name"] for c in schema if isinstance(c, Mapping) and isinstance(c.get("name"), str)]


def _writes_columns(exposure: Mapping[str, Any]) -> bool:
    binding = exposure.get("binding")
    if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
        return False
    located = _expose_object(exposure, "x")
    return located is not None and located[0] in _COLUMN_RELATIONS


def collision_refusal(exposure: Mapping[str, Any]) -> Optional[UnsupportedBindingError]:
    """The refusal for an expose that declares two columns the module would write under one
    name (``loan_id`` and ``LOAN_ID``), or ``None``. Only a table or an Iceberg table the
    module writes has its columns written."""
    if not _writes_columns(exposure):
        return None
    seen: Dict[str, str] = {}
    for name in _schema_names(exposure):
        folded = snowflake_column_name(name)
        if folded in seen:
            expose = exposure.get("exposeId") or exposure.get("id") or "?"
            first = seen[folded]
            spelled = f"{first} and {name}" if first != name else f"{name} (declared twice)"
            return UnsupportedBindingError(
                "snowflake-column-names-collide",
                f"expose {expose} declares the columns {spelled}, which are one column in "
                f"Snowflake: it writes a plain column name in upper case ({folded}), as a "
                "build does, so a table cannot hold both.",
                ("Keep one of the two columns and remove or rename the other.",),
            )
        seen[folded] = name
    return None


def validate_snowflake_columns(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` for the column names of the contract's Snowflake exposes: the
    refusal :func:`collision_refusal` gives. ``fluid validate`` runs this, so ``generate iac``
    finds nothing new."""
    errors: List[str] = []
    exposes = contract.get("exposes")
    for exposure in exposes if isinstance(exposes, (list, tuple)) else []:
        if not isinstance(exposure, Mapping):
            continue
        refusal = collision_refusal(exposure)
        if refusal is not None:
            errors.append(f"{refusal} {' '.join(refusal.remediation)}".strip())
    return errors, []


# ---------------------------------------------------------------------------- the plan-time guard
#
# A table the module created earlier holds its columns in lower case, quoted. Applying the module
# as it is now to such a table fails half way: the row access policy update, like the mask
# attachment, names an upper case column the table does not have. The module never renames a
# column (that is the owner's decision), so it reads the table at plan time and, when it finds a
# declared lower case column without its upper case form, refuses the plan with the statements
# that rename the columns. The check lives in the module, so a hand-run ``tofu plan`` stops too.
#
# Measured: one SHOW TABLES and one DESCRIBE per guarded table, 0.2 to 0.5 s of plan time; none
# for a contract whose names are all upper case or quoted-only. A table or a schema that does not
# exist yet passes (a read deferred to apply finds nothing). A referenced (literal) schema or
# database that does not exist makes the data source fail the plan with the provider's own
# ``object does not exist``; the plan would fail at the table create anyway.

_GUARD_DATA = "snowflake_tables"

#: Words of the guard's refusal, written by :func:`_guard_body` and recognised by
#: :func:`explain_guard_failure` in the text of a failed plan.
_GUARD_LEAD = "holds columns the module now writes in upper case, as a build does:"
_GUARD_NEVER = "The module never renames a column."


def _hcl_string(text: str) -> str:
    """``text`` as an OpenTofu string literal of an expression: JSON-quoted, with ``${`` and
    ``%{`` escaped (a table or column name is contract text, never a template)."""
    return json.dumps(text, ensure_ascii=False).replace("${", "$${").replace("%{", "%%{")


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _like_pattern(name: str) -> str:
    """``name`` as a LIKE pattern that matches only itself: ``\\``, ``_`` and ``%`` escaped."""
    return "".join("\\" + c if c in "\\_%" else c for c in name)


@dataclass(frozen=True)
class _Guard:
    name: str  # the data source's name
    relation: str  # snowflake_table or snowflake_iceberg_table
    key: str  # the table resource's name
    database: str
    schema: str
    table: str
    declared: Tuple[str, ...]  # the plain column names that are not written as declared
    in_schema: Any  # a reference to the schema, or its quoted literal
    depends_on: Tuple[str, ...]


def _refuse_unprintable(exposure: Mapping[str, Any], **names: str) -> None:
    """A guarded table's database, schema or table name with a control or line-break character
    would reach tofu's error text and the module's expressions as it is: refused."""
    for what, name in names.items():
        if not name.isprintable():
            expose = exposure.get("exposeId") or exposure.get("id") or "?"
            raise UnsupportedBindingError(
                "snowflake-name-invalid",
                f"expose {expose} has a {what} name with a control or line-break character "
                f"({name!r}), which the plan-time column guard cannot carry.",
                (f"Change the {what} name in location.{what} to printable characters only.",),
            )


def _guard_list(contract: Mapping[str, Any]) -> List[_Guard]:
    """One :class:`_Guard` per table or Iceberg table the module writes that declares a plain
    column whose upper case form differs from its spelling, in contract order."""
    from ..packaging import resolve_packaging
    from .snowflake import _literal_ident, _placement

    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    packaging = resolve_packaging(contract)
    out: Dict[str, _Guard] = {}
    exposes = contract.get("exposes")
    for exposure in exposes if isinstance(exposes, (list, tuple)) else []:
        if not isinstance(exposure, Mapping) or not _writes_columns(exposure):
            continue
        located = _expose_object(exposure, cid)
        if located is None:
            continue
        relation, key = located
        declared = tuple(
            dict.fromkeys(n for n in _schema_names(exposure) if snowflake_column_name(n) != n)
        )
        if not declared:
            continue
        loc = exposure["binding"]["location"]
        database, schema = str(loc["database"]), str(loc["schema"])
        table = str(loc.get("table") or loc.get("view"))
        _refuse_unprintable(exposure, database=database, schema=schema, table=table)
        placement = _placement(packaging, exposure)
        db_res = safe_ident(f"{cid}_{database}")
        sc_res = safe_ident(f"{cid}_{database}_{schema}")
        depends: List[str] = []
        if not placement.database_referenced:
            depends.append(f"snowflake_database.{db_res}")
        if not placement.schema_referenced and schema != PUBLIC:
            depends.append(f"snowflake_schema.{sc_res}")
            in_schema: Any = tofu_ref(f"snowflake_schema.{sc_res}.fully_qualified_name")
        else:
            db_literal = _literal_ident(database) if placement.database_referenced else database
            in_schema = f"{_quoted(db_literal)}.{_quoted(_literal_ident(schema))}"
        out.setdefault(
            key,
            _Guard(
                f"{key}_columns_guard",
                relation,
                key,
                database,
                schema,
                table,
                declared,
                in_schema,
                tuple(depends),
            ),
        )
    return list(out.values())


def _statements(guard: _Guard) -> List[str]:
    kind = "ICEBERG TABLE" if guard.relation == "snowflake_iceberg_table" else "TABLE"
    fqn = ".".join(_quoted(part) for part in (guard.database, guard.schema, guard.table))
    return [
        f"ALTER {kind} {fqn} RENAME COLUMN {_quoted(name)} TO "
        f"{_quoted(snowflake_column_name(name))};"
        for name in guard.declared
    ]


def _guard_body(guard: _Guard) -> Dict[str, Any]:
    names = "[for d in t.describe_output : d.name]"
    listed = ", ".join(_hcl_string(name) for name in guard.declared)
    missing = f"[for c in [{listed}] : c if contains({names}, c) && !contains({names}, upper(c))]"
    condition = (
        f"length([for t in self.tables : t if t.show_output[0].name == "
        f"{_hcl_string(guard.table)} && length({missing}) > 0]) == 0"
    )
    fqn = ".".join(_quoted(part) for part in (guard.database, guard.schema, guard.table))
    message = (
        f"{fqn} {_GUARD_LEAD} {', '.join(guard.declared)}. {_GUARD_NEVER} Rename them once with "
        "the statements below, then run the apply again:\n" + "\n".join(_statements(guard))
    )
    body: Dict[str, Any] = {
        # The LIKE can match more than the table (another case, a longer name): the condition
        # compares the exact name.
        "like": _like_pattern(guard.table),
        "in": [{"schema": guard.in_schema}],
        "with_parameters": False,
    }
    if guard.depends_on:
        # A read deferred to apply (the schema is new) runs after the schema exists.
        body["depends_on"] = list(guard.depends_on)
    body["lifecycle"] = {
        "postcondition": [{"condition": tofu_ref(condition), "error_message": message}]
    }
    return body


def guards(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``data`` sub-tree of the plan-time guards (``{"snowflake_tables": {name: body}}``), or
    ``{}`` when no table of the contract has a plain column written in another case."""
    found = _guard_list(contract)
    if not found:
        return {}
    return {_GUARD_DATA: {guard.name: _guard_body(guard) for guard in found}}


def attach_guards(resources: Dict[str, Any], contract: Mapping[str, Any]) -> None:
    """Make each guarded table, and the mask attachments on it, wait for its guard: a read
    deferred to apply still finishes before anything it protects changes. A ``depends_on`` adds
    no attribute to the plan."""
    for guard in _guard_list(contract):
        address = f"data.{_GUARD_DATA}.{guard.name}"
        table = resources.get(guard.relation, {}).get(guard.key)
        if not isinstance(table, dict):
            continue
        _wait_for(table, address)
        relation = tofu_ref(f"{guard.relation}.{guard.key}.fully_qualified_name")
        for body in resources.get(_APPLICATION, {}).values():
            if isinstance(body, dict) and body.get("table") == relation:
                _wait_for(body, address)


def _wait_for(body: Dict[str, Any], address: str) -> None:
    depends = body.setdefault("depends_on", [])
    if address not in depends:
        depends.append(address)


# ---------------------------------------------------------------------------- the failed plan

#: One quoted name as the message writes it (a quote inside it doubled), and the table's three.
_QUOTED_RE = r'"(?:[^"\n]|"")+"'
_GUARD_RE = re.compile(
    rf"(?m)^(?P<table>{_QUOTED_RE}\.{_QUOTED_RE}\.{_QUOTED_RE}) "
    + re.escape(_GUARD_LEAD)
    + r" (?P<names>[^\n]+?)\. "
    + re.escape(_GUARD_NEVER)
)
#: Where a human ``tofu plan`` starts an error, and the frame characters it draws at line starts.
#: The blanks and frame characters before ``Error:`` stay on their line: a run that could cross
#: line ends made each line start of a long stretch of blank or frame-only lines read on to the
#: end of the stretch, so the cost grew with the square of the number of lines.
_HUMAN_ERROR_RE = re.compile(r"(?m)^(?:[^\S\n]|[│|╷╵])*Error:\s")
_FRAME_RE = re.compile(r"(?m)^[\s│|╷╵]+")


def _plan_errors(output: str) -> List[str]:
    """The text of each error ``tofu plan`` reported: the ``detail`` of each error diagnostic of
    ``-json`` output (what forge runs), else each ``Error:`` block of human output with its frame
    characters removed."""
    found: List[str] = []
    plain: List[str] = []
    for line in (output or "").splitlines():
        if not line.strip().startswith("{"):
            plain.append(line)
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        diagnostic = event.get("diagnostic") if isinstance(event, dict) else None
        if isinstance(diagnostic, dict) and diagnostic.get("severity") == "error":
            found.append(f"{diagnostic.get('summary', '')}\n{diagnostic.get('detail', '')}")
    # An error printed as human text next to the JSON ones (the engine reads stdout and stderr
    # together) counts too: the guard answers only when every error of the plan is its own.
    blocks = _HUMAN_ERROR_RE.split("\n".join(plain))[1:]
    return found + [_FRAME_RE.sub("", block) for block in blocks]


def _parse_guard(text: str) -> Optional[Tuple[str, List[str], List[str]]]:
    """``(table, column names, rename statements)`` of one guard's error text, or ``None`` when
    it is not a guard's or its statements cannot all be read back (a wrapped line)."""
    if _GUARD_LEAD not in text:
        return None
    found = _GUARD_RE.search(text)
    if found is None:
        return None
    names = [name.strip() for name in found.group("names").split(",")]
    statements = [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("ALTER ") and line.strip().endswith(";")
    ]
    if len(statements) != len(names) or any(" RENAME COLUMN " not in s for s in statements):
        return None
    return found.group("table").strip(), names, statements


def explain_guard_failure(output: str) -> Optional[UnsupportedBindingError]:
    """One clean refusal for a plan that stopped at the column guard and at nothing else: the
    tables, their columns and the statements that rename them. ``None`` for any other output,
    and when the plan reported an error that is not a guard's: the whole output is shown then,
    the guard's error with it."""
    errors = _plan_errors(output)
    guards = [_parse_guard(text) for text in errors]
    if not errors or any(g is None for g in guards):
        return None
    parsed = [g for g in guards if g is not None]
    statements = [statement for _table, _names, group in parsed for statement in group]
    if len(parsed) == 1:
        table, names, _group = parsed[0]
        head = f"{table} {_GUARD_LEAD} {', '.join(names)}."
    else:
        listed = "; ".join(f"{table} ({', '.join(names)})" for table, names, _g in parsed)
        head = f"{len(parsed)} tables hold columns the module now writes in upper case, as a build does: {listed}."
    return UnsupportedBindingError(
        "snowflake-column-guard",
        f"{head} {_GUARD_NEVER} Nothing was applied.",
        ("Rename the columns once with these statements, then run the apply again:", *statements),
    )
