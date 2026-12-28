# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake previews: a private copy of a product's schemas for one pull request.

``fluid preview create`` makes ``<SOURCE>__PR_<number>`` for every source database the
contract binds: an empty TRANSIENT database with retention 0, tagged in the statement that
creates it, then a zero-copy clone of each schema the contract binds
(``CREATE SCHEMA ... CLONE``). Cloning schemas, not the database, keeps the source's
database roles out: the new database and schemas carry only their owner's grants, so no role
but the running one can read the preview from the moment it exists.

The clone copies the grants on tables, views and other objects to the roles that hold them on
the source. The privacy step revokes every privilege on the preview's tables and views from
every role, every grant on the preview database and its schemas, and every grant any reviewer
role (or a role it holds, a database role it holds, or PUBLIC) holds on any preview object. It
then reads all three again and stops unless none is left and the running role sees the
ownership of everything. Then it revokes every grant on the functions, procedures, stages and
other objects of the preview (:data:`_OTHER_KINDS`) and reads each of them again. Where one
cannot be read or revoked, no reviewer gets USAGE on that schema. A reviewer role
(``--reviewer-role``) then gets USAGE on the database and its schemas and SELECT on the
objects whose source it can already read, when the copy carries the policies of its source, no
policy or view of it may answer differently there (:mod:`.preview_policies`), the running role
owns both, and nothing says that it does not see every policy (:func:`parity_of`). A column
restriction masks or filters only the roles it names, so SELECT on an object whose source a
role cannot read would show it the clear values. Once create has made its first change, any
failure revokes again what the preview carries, USAGE on its databases and schemas first,
reads it back, and leaves a record that says the privacy step failed. The error says that only
the running role can read the preview when that read finds no grant, and otherwise which
preview a role may still read.

Masking and row access policies, and the tags forge sets, are cloned with their schema and
stay enforced; a policy in another database stays a reference to the original. Tasks are
cloned suspended. A cloned view or task keeps the text it was written with, so one that names
the source database reads (or writes) the source: create lists the views that do. A cloned
semantic view stays over the tables of the source: create and list name it.

Every SQL session here runs ``USE SECONDARY ROLES NONE``: the privileges checked and used are
the running role's own, and no policy that names another role of the user applies.

A preview database is dropped only when all four parts of the guard hold, read live right
before the ``DROP``: its ``FLUID_PREVIEW`` tag (in the product's tag home) is ``true`` and its
``FLUID_PREVIEW_PR`` and ``FLUID_PREVIEW_SOURCE`` tags name it; its name is
``<SOURCE>__PR_<number>`` for a source of this contract; it is TRANSIENT; and it is no source
database. ``DROP DATABASE`` of such a database is the only drop this module issues. When a tag of
the preview carries a masking policy of another database, Snowflake refuses that drop: every grant
on the preview database goes first, then the policy comes off the preview's own tag, and the guard is read
again (:func:`_free_tags`).
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NoReturn,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
)

from fluid_build import preview_env as pe
from fluid_build.providers._sql_safety import quote_string_literal

from .preview_policies import container_hides

PREVIEW_TAG = "FLUID_PREVIEW"
PR_TAG = "FLUID_PREVIEW_PR"
SOURCE_TAG = "FLUID_PREVIEW_SOURCE"
EXPIRES_TAG = "FLUID_PREVIEW_EXPIRES_AT"
PREVIEW_TAGS = (PREVIEW_TAG, PR_TAG, SOURCE_TAG, EXPIRES_TAG)

#: Roles a preview is never made by, held directly or through the role hierarchy.
REFUSED_ROLES = ("ACCOUNTADMIN", "ORGADMIN", "SECURITYADMIN")

#: Account privileges that show a role every masking and row access policy.
POLICY_PRIVILEGES = ("APPLY MASKING POLICY", "APPLY ROW ACCESS POLICY")
#: Account privileges that let a role unset a policy, or a tag a tag-based policy hangs on, on a
#: table it cannot read: refused unless ``--allow-governance-role``.
GOVERNANCE_PRIVILEGES = (*POLICY_PRIVILEGES, "APPLY TAG")

#: The most roles the role-hierarchy walk visits before it stops (and fails closed).
_MAX_ROLES = 500

_REF = re.compile(r"\$\{snowflake_database\.([A-Za-z0-9_]+)\.name\}")
_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


class PreviewRefusal(Exception):
    """A preview step that stops: ``event`` is the stable key, the message says what happened
    and ``suggestions`` what to do next."""

    def __init__(self, event: str, message: str, suggestions: Sequence[str] = ()):
        super().__init__(message)
        self.event = event
        self.message = message
        self.suggestions = list(suggestions)


class Session(Protocol):
    """One Snowflake session: ``query`` returns rows keyed by lower-case column name."""

    def query(self, sql: str) -> List[Dict[str, Any]]: ...

    def execute(self, sql: str) -> None: ...


#: A name ``SHOW GRANTS`` prints for an object forge may revoke from: up to three unquoted
#: upper-case parts, a function's argument types after it. Anything else is refused, never spliced.
_GRANT_NAME = re.compile(r"[A-Z_][A-Z0-9_$]*(\.[A-Z_][A-Z0-9_$]*){0,2}(\([A-Z0-9_, ()]*\))?")


#: The schemas every database has, which ``create`` does not make.
_NOT_CLONES = frozenset({"PUBLIC", "INFORMATION_SCHEMA"})

#: A database role of Snowflake's own ``SNOWFLAKE`` database, as ``SHOW GRANTS`` prints its name:
#: exactly that database, then one part. A database named ``"SNOWFLAKE.X"`` does not match.
_SNOWFLAKE_DATABASE_ROLE = re.compile(r'(?:SNOWFLAKE|"SNOWFLAKE")\.(?:"[^".]+"|[^".]+)')


def begin(session: "Session") -> None:
    """Every preview session: the running role's own privileges (secondary roles off), and one
    statement per call (multi-statement text is refused by Snowflake)."""
    session.execute("USE SECONDARY ROLES NONE")
    session.execute("ALTER SESSION SET MULTI_STATEMENT_COUNT = 1")


def q(name: str) -> str:
    """A quoted identifier. Every name here passed :func:`pe.check_unquoted` (or is a role
    name read back from Snowflake), so quoting keeps it exactly as Snowflake folds it."""
    return '"' + str(name).replace('"', '""') + '"'


def lit(text: str) -> str:
    """A single-quoted string literal."""
    return quote_string_literal(str(text))


def spell_name(text: str) -> str:
    """``text`` read back from Snowflake, spelled for a message."""
    from fluid_build._errors import spell

    return spell(text)


def _fqn(*parts: str) -> str:
    return ".".join(q(part) for part in parts)


# --------------------------------------------------------------------------------------------
# What a contract previews
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSchema:
    """One schema the contract binds, and the tables and views it names there."""

    database: str
    schema: str
    objects: Tuple[str, ...]


#: A policy ``fluid apply`` attaches to a table for the contract's ``policy.authz``: its
#: ``POLICY_KIND``, the column of a masking policy (empty for a row access policy) and its name.
Declared = Tuple[str, str, str]


def _lacking(declared: Iterable[Declared], rows: Iterable[Mapping[str, Any]]) -> Optional[str]:
    """Which of ``declared`` is not in force in ``rows`` (``POLICY_REFERENCES`` of the table)."""
    there = {
        tuple(str(r.get(k) or "") for k in ("policy_kind", "ref_column_name", "policy_name"))
        for r in rows
        if str(r.get("policy_status") or "").upper() == "ACTIVE"
    }
    missing = sorted(d for d in declared if d not in there)
    masked = [column for kind, column, _name in missing if kind == "MASKING_POLICY"]
    out = [f"the masking policy on {', '.join(masked)}"] if masked else []
    if len(masked) < len(missing):
        out.append("the row access policy")
    return " and ".join(out) or None


@dataclass(frozen=True)
class Target:
    """The schemas a preview of this contract clones, and its tag home."""

    contract_id: str
    schemas: Tuple[SourceSchema, ...]
    tag_home: Tuple[str, str]
    #: By (database, schema, table), the policies the contract declares there.
    declared: Mapping[Tuple[str, str, str], FrozenSet[Declared]] = field(default_factory=dict)

    @property
    def databases(self) -> Tuple[str, ...]:
        return tuple(sorted({s.database for s in self.schemas}))

    def schemas_of(self, database: str) -> Tuple[str, ...]:
        return tuple(sorted(s.schema for s in self.schemas if s.database == database))


def _refuse_target(message: str, *suggestions: str) -> PreviewRefusal:
    return PreviewRefusal("preview_contract_unsupported", message, suggestions)


def _declared_policies(
    resources: Mapping[str, Any], schemas: Mapping[str, Tuple[str, str]]
) -> Dict[Tuple[str, str, str], FrozenSet[Declared]]:
    """The :data:`Declared` policies of each table of the module ``resources``; ``schemas`` holds
    the database and name of each schema by its reference. Refuses a policy whose table is not
    found: a copy it is not asked about would be open."""

    def named(kind: str, reference: Any) -> str:
        key = str(reference).removeprefix(f"${{{kind}.").removesuffix(".fully_qualified_name}")
        return str(resources[kind][key]["name"])

    found: Dict[str, Set[Declared]] = {}
    for body in resources.get("snowflake_table_column_masking_policy_application", {}).values():
        policy = named("snowflake_masking_policy", body["masking_policy"])
        found.setdefault(str(body["table"]), set()).add(
            ("MASKING_POLICY", str(body["column"]), policy)
        )
    places: Dict[str, Tuple[str, str, str]] = {}
    for key, body in resources.get("snowflake_table", {}).items():
        table = f"${{snowflake_table.{key}.fully_qualified_name}}"
        for row in body.get("row_access_policy") or []:
            policy = named("snowflake_row_access_policy", row["policy_name"])
            found.setdefault(table, set()).add(("ROW_ACCESS_POLICY", "", policy))
        if str(body.get("schema")) in schemas:
            places[table] = (*schemas[str(body["schema"])], str(body["name"]))
    lost = sorted(set(found) - set(places))
    if lost:
        raise _refuse_target(f"The table of a mask or row filter is not found: {', '.join(lost)}.")
    return {places[table]: frozenset(policies) for table, policies in found.items()}


def target_of(contract: Mapping[str, Any]) -> Target:
    """The schemas ``contract`` (already composed for its environment) would be previewed by.

    Refuses a contract that binds another platform, a binding in a database or schema the
    product does not own (a shared pool: its clone would carry other products' objects) or in
    a schema every new database has (PUBLIC), and a product with no schema of its own for the
    preview tags."""
    from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin, _tag_home

    exposes = [e for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
    bound: List[Tuple[int, str, str, str]] = []
    for index, exposure in enumerate(exposes):
        binding = exposure.get("binding") or {}
        platform = binding.get("platform") if isinstance(binding, Mapping) else None
        if platform != "snowflake":
            raise _refuse_target(
                f"exposes[{index}] is bound to {platform or 'no platform'}: a preview copies "
                "Snowflake schemas only, and every binding of the product must be in one.",
                "Preview a product whose exposes are all bound to Snowflake.",
            )
        loc = binding.get("location") or {}
        if not isinstance(loc, Mapping):
            raise _refuse_target(f"exposes[{index}] binding.location is not a mapping.")
        database, schema = loc.get("database"), loc.get("schema")
        name = loc.get("table") or loc.get("view")
        try:
            pe.check_unquoted(database, f"exposes[{index}] database")
            pe.check_unquoted(schema, f"exposes[{index}] schema")
            if name is not None:
                pe.check_unquoted(name, f"exposes[{index}] table")
        except ValueError as exc:
            raise _refuse_target(
                str(exc), "Name the database, schema and table in upper case."
            ) from None
        if database == "SNOWFLAKE":
            raise _refuse_target(
                f"exposes[{index}] is bound to the SNOWFLAKE database, which Snowflake keeps for "
                "itself.",
                "Bind the expose to a database of the product.",
            )
        if schema in _NOT_CLONES:
            raise _refuse_target(
                f"exposes[{index}] is bound to {database}.{schema}. Every new database has a schema "
                f"{schema} from the start, so a preview cannot clone the product's into it.",
                "Bind the expose to a schema of its own.",
            )
        bound.append((index, str(database), str(schema), str(name) if name is not None else ""))
    if not bound:
        raise _refuse_target(
            "The contract binds no Snowflake table, so there is nothing to preview.",
        )
    try:
        resources = SnowflakeIacPlugin().emit(contract)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise _refuse_target(f"The contract cannot be emitted for Snowflake: {exc}") from None
    databases = {
        key: body.get("name") for key, body in resources.get("snowflake_database", {}).items()
    }
    owned: Dict[Tuple[str, str], str] = {}
    for key, body in resources.get("snowflake_schema", {}).items():
        found = _REF.fullmatch(str(body.get("database") or ""))
        if found and found.group(1) in databases:
            owned[(databases[found.group(1)], body.get("name"))] = key
    objects: Dict[Tuple[str, str], List[str]] = {}
    for index, database, schema, name in bound:
        if (database, schema) not in owned:
            raise _refuse_target(
                f"exposes[{index}] is bound to {database}.{schema}, which this product does not "
                "own (a shared or pooled container). A preview clones the schemas a product "
                "owns, so it cannot copy this one without copying other products' objects.",
                "Preview a product that owns the databases and schemas it binds.",
            )
        objects.setdefault((database, schema), [])
        if name and name not in objects[(database, schema)]:
            objects[(database, schema)].append(name)
    home = _tag_home(resources)
    if home is None:
        raise _refuse_target("The product owns no schema to hold the preview tags.")
    home_body = resources["snowflake_schema"][home[3]]
    home_db = databases[_REF.fullmatch(str(home_body["database"])).group(1)]  # type: ignore[union-attr]
    schemas = tuple(
        SourceSchema(database, schema, tuple(sorted(names)))
        for (database, schema), names in sorted(objects.items())
    )
    named = {f"${{snowflake_schema.{key}.name}}": place for place, key in owned.items()}
    return Target(
        str(contract.get("id") or ""),
        schemas,
        (home_db, home_body["name"]),
        _declared_policies(resources, named),
    )


# --------------------------------------------------------------------------------------------
# Roles
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RoleClosure:
    """A role, every role it holds through the hierarchy (database roles too, and PUBLIC), and
    every grant those roles hold."""

    role: str
    roles: Tuple[str, ...]
    database_roles: Tuple[str, ...]
    grants: Tuple[Dict[str, Any], ...]

    def holds(self, grantee: str, kind: str, database: str = "") -> bool:
        """Whether this closure holds ``grantee``, a role, or a database role of ``database``
        (``SHOW GRANTS ON`` names a database role without its database)."""
        if kind == "DATABASE_ROLE":
            full = grantee if "." in grantee else f"{database}.{grantee}"
            return full in self.database_roles
        # A share or an application role is no role this closure holds, whatever its name.
        return kind == "ROLE" and grantee in self.roles


def _grants_to(session: Session, kind: str, name: str) -> List[Dict[str, Any]]:
    if kind == "DATABASE_ROLE":
        database, _, role = name.partition(".")
        return session.query(f"SHOW GRANTS TO DATABASE ROLE {_fqn(database, role)}")
    return session.query(f"SHOW GRANTS TO ROLE {q(name)}")


def _plain(name: Any) -> str:
    """A name as SHOW GRANTS prints it, without the quotes it adds around some names."""
    return str(name or "").replace('"', "")


def role_closure(session: Session, role: str) -> RoleClosure:
    """Walk ``role``'s hierarchy with ``SHOW GRANTS TO ROLE`` (and ``TO DATABASE ROLE``)."""
    pending: List[Tuple[str, str]] = [("ROLE", role), ("ROLE", "PUBLIC")]
    seen: Set[Tuple[str, str]] = set()
    unread: Set[Tuple[str, str]] = set()  # held, and counted, but their grants are not read
    grants: List[Dict[str, Any]] = []
    while pending:
        kind, name = pending.pop()
        if (kind, name) in seen:
            continue
        seen.add((kind, name))
        if len(seen) > _MAX_ROLES:
            raise PreviewRefusal(
                "preview_role_hierarchy_too_deep",
                f"Role {role} holds more than {_MAX_ROLES} roles, so its privileges cannot be read.",
            )
        # Its privileges stay inside SNOWFLAKE, which is no source and no preview (target_of):
        # docs.snowflake.com/en/sql-reference/sql/grant-privilege, database roles.
        if (kind, name) in unread:
            continue
        for row in _grants_to(session, kind, name):
            grants.append({**row, "holder": name, "holder_kind": kind})
            on = str(row.get("granted_on") or "").upper()
            if on == "ROLE" and str(row.get("privilege") or "").upper() == "USAGE":
                pending.append(("ROLE", _plain(row.get("name"))))
            elif on == "DATABASE_ROLE" and str(row.get("privilege") or "").upper() == "USAGE":
                held = ("DATABASE_ROLE", _plain(row.get("name")))
                if _SNOWFLAKE_DATABASE_ROLE.fullmatch(str(row.get("name") or "")):
                    unread.add(held)
                pending.append(held)
    roles = tuple(sorted(n for k, n in seen if k == "ROLE"))
    database_roles = tuple(sorted(n for k, n in seen if k == "DATABASE_ROLE"))
    return RoleClosure(role, roles, database_roles, tuple(grants))


def check_running_role(closure: RoleClosure, *, allow_governance_role: bool) -> None:
    """Refuse ACCOUNTADMIN, ORGADMIN and SECURITYADMIN, held in any way, and, unless allowed,
    a role that holds an account-level APPLY privilege for masking or row access policies."""
    refused = sorted(set(closure.roles) & set(REFUSED_ROLES))
    if refused:
        raise PreviewRefusal(
            "preview_role_refused",
            f"Role {closure.role} is or holds {', '.join(refused)}. A preview is made by the "
            "role that deploys the product, never by an administrator role.",
            ["Run fluid preview as the role that deploys the product."],
        )
    if allow_governance_role:
        return
    held = sorted(
        {
            str(g.get("privilege") or "").upper()
            for g in closure.grants
            if str(g.get("granted_on") or "").upper() == "ACCOUNT"
            and str(g.get("privilege") or "").upper() in GOVERNANCE_PRIVILEGES
        }
    )
    if held:
        raise PreviewRefusal(
            "preview_governance_role",
            f"Role {closure.role} holds {' and '.join(held)} on the account, so it could unset a "
            "masking or row access policy, or a tag a policy hangs on, in the preview and read the "
            "values the source masks.",
            [
                "Run fluid preview as the role that deploys the product, without account-level "
                "APPLY privileges.",
                "Or pass --allow-governance-role to make the preview with this role anyway.",
            ],
        )


# --------------------------------------------------------------------------------------------
# Create
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CreateOptions:
    pr: int
    ttl: timedelta
    reviewer_roles: Tuple[str, ...] = ()
    at: Optional[str] = None
    from_env: Optional[str] = None
    allow_governance_role: bool = False
    reuse: bool = False


@dataclass
class CreateResult:
    record: pe.PreviewRecord
    warnings: List[str] = field(default_factory=list)
    statements: List[str] = field(default_factory=list)


def tag_lines(home: Tuple[str, str]) -> List[str]:
    """The statements that create the preview tags in the product's tag home, run once."""
    lines = []
    for tag in PREVIEW_TAGS:
        allowed = " ALLOWED_VALUES 'true'" if tag == PREVIEW_TAG else ""
        lines.append(f"CREATE TAG IF NOT EXISTS {_fqn(home[0], home[1], tag)}{allowed};")
    return lines


def _check_tags(session: Session, home: Tuple[str, str]) -> None:
    rows = session.query(f"SHOW TAGS IN SCHEMA {_fqn(*home)}")
    present = {_plain(row.get("name")) for row in rows}
    missing = [tag for tag in PREVIEW_TAGS if tag not in present]
    if missing:
        raise PreviewRefusal(
            "preview_tags_missing",
            f"The preview tags {', '.join(missing)} do not exist in {home[0]}.{home[1]}, the "
            "product's tag home. fluid preview create writes nothing outside the preview, so "
            "they are created once, by the role that owns that schema.",
            ["Run once, as the role that owns the schema:", *tag_lines(home)],
        )


def _exists(session: Session, kind: str, name: str, scope: str = "") -> List[Dict[str, Any]]:
    """The rows of ``SHOW <kind> LIKE`` whose name is exactly ``name``: LIKE treats ``_`` as a
    wildcard and ignores case, so the rows are filtered here."""
    rows = session.query(f"SHOW {kind} LIKE {lit(name)}{scope}")
    return [row for row in rows if _plain(row.get("name")) == name]


def _check_warehouse(session: Session, database: str) -> None:
    """A read that needs a warehouse, before any change: the privacy step reads
    ``INFORMATION_SCHEMA``, which needs one, and ``SHOW`` does not, so a session without a
    warehouse would otherwise stop only once the preview exists."""
    try:
        session.query(f"SELECT SCHEMA_NAME FROM {q(database)}.INFORMATION_SCHEMA.SCHEMATA LIMIT 1")
    except Exception as exc:  # noqa: BLE001 - before any change, a refusal
        raise PreviewRefusal(
            "preview_warehouse_unusable",
            f"{database}.INFORMATION_SCHEMA cannot be read ({exc}). A preview needs a warehouse "
            "that the running role may use with secondary roles off.",
            ["Set a warehouse for the role that runs fluid preview, and grant it USAGE there."],
        ) from None


def _check_sources(session: Session, target: Target) -> None:
    missing: List[str] = []
    for database in target.databases:
        if not _exists(session, "DATABASES", database):
            missing.append(database)
            continue
        for schema in target.schemas_of(database):
            if not _exists(session, "SCHEMAS", schema, f" IN DATABASE {q(database)}"):
                missing.append(f"{database}.{schema}")
    for source in target.schemas:
        if f"{source.database}.{source.schema}" in missing or source.database in missing:
            continue
        scope = f" IN SCHEMA {_fqn(source.database, source.schema)}"
        visible = {_plain(r.get("name")) for r in session.query(f"SHOW TABLES{scope}")}
        visible |= {_plain(r.get("name")) for r in session.query(f"SHOW VIEWS{scope}")}
        missing.extend(
            f"{source.database}.{source.schema}.{n}" for n in source.objects if n not in visible
        )
    if missing:
        raise PreviewRefusal(
            "preview_source_missing",
            f"The contract binds {', '.join(missing)}, which the running role cannot see. A "
            "clone copies only what the role that makes it can see, so the preview would leave "
            "them out.",
            ["Run as the role that deploys the product, after the product has been applied."],
        )


def owned_policy_warnings(
    session: Session, preview: str, schemas: Sequence[str], closure: RoleClosure
) -> List[str]:
    """Masking and row access policies of the preview owned by the running role (directly or
    through a role it holds): that role could change them in the preview and read clear values."""
    out: List[str] = []
    for schema in schemas:
        scope = f" IN SCHEMA {_fqn(preview, schema)}"
        for kind in ("MASKING POLICIES", "ROW ACCESS POLICIES"):
            for row in session.query(f"SHOW {kind}{scope}"):
                if _plain(row.get("owner")) in closure.roles:
                    out.append(
                        f"{preview}.{schema}.{_plain(row.get('name'))} is owned by "
                        f"{_plain(row.get('owner'))}, which the running role holds: it could change "
                        "that policy in the preview and read the values it masks."
                    )
    return out


def _create_statements(
    target: Target, pr: int, expires_at: datetime, at: Optional[str]
) -> List[Tuple[str, Optional[str], str]]:
    """``(preview database, schema or None, statement)`` in the order create runs them."""
    home = target.tag_home
    expires = expires_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    statements: List[Tuple[str, Optional[str], str]] = []
    clause = f" AT (TIMESTAMP => TO_TIMESTAMP_TZ({lit(at)}))" if at else ""
    for database in target.databases:
        preview = pe.preview_database_name(database, pr)
        tags = ", ".join(
            f"{_fqn(home[0], home[1], tag)} = {lit(value)}"
            for tag, value in (
                (PREVIEW_TAG, "true"),
                (PR_TAG, str(pr)),
                (SOURCE_TAG, database),
                (EXPIRES_TAG, expires),
            )
        )
        statements.append(
            (
                preview,
                None,
                f"CREATE TRANSIENT DATABASE {q(preview)} DATA_RETENTION_TIME_IN_DAYS = 0 "
                f"WITH TAG ({tags})",
            )
        )
        for schema in target.schemas_of(database):
            statements.append(
                (
                    preview,
                    schema,
                    f"CREATE SCHEMA {_fqn(preview, schema)} CLONE {_fqn(database, schema)}{clause}",
                )
            )
            statements.append(
                (
                    preview,
                    schema,
                    f"ALTER SCHEMA {_fqn(preview, schema)} SET DATA_RETENTION_TIME_IN_DAYS = 0",
                )
            )
    return statements


def _clone_error(exc: Exception, at: Optional[str]) -> Optional[PreviewRefusal]:
    text = str(exc)
    if at and ("000707" in text or "Time travel data is not available" in text):
        return PreviewRefusal(
            "preview_at_out_of_retention",
            f"--at {at} is older than the source's Time Travel retention, or older than the "
            "source itself, so Snowflake has no data to clone at that time.",
            ["Pick a later time, or leave --at out to clone the source as it is now."],
        )
    return None


# --------------------------------------------------------------------------------------------
# The privacy step
# --------------------------------------------------------------------------------------------

#: ``INFORMATION_SCHEMA.TABLES.TABLE_TYPE`` to the object kind GRANT and REVOKE name.
_KINDS = {
    "BASE TABLE": "TABLE",
    "VIEW": "VIEW",
    "MATERIALIZED VIEW": "MATERIALIZED VIEW",
    "EXTERNAL TABLE": "EXTERNAL TABLE",
    "EVENT TABLE": "EVENT TABLE",
}

#: The kinds a reviewer may be given SELECT on.
_READABLE = ("TABLE", "DYNAMIC TABLE", "VIEW", "MATERIALIZED VIEW")
_VIEWS = ("VIEW", "MATERIALIZED VIEW")
#: What GET_DDL calls a kind it does not call TABLE.
_DEFINED_AS = {
    "VIEW": "VIEW",
    "MATERIALIZED VIEW": "VIEW",
    "EVENT TABLE": "EVENT_TABLE",
    "DYNAMIC TABLE": "DYNAMIC_TABLE",
}


@dataclass(frozen=True)
class Grant:
    """One privilege on a preview object (or the preview itself) held by a role."""

    privilege: str
    on: str
    name: str
    holder: str
    holder_kind: str = "ROLE"

    def revoke(self) -> str:
        """With CASCADE, so that what the holder passed on goes as well."""
        to = (
            f"DATABASE ROLE {_fqn(*self.holder.split('.', 1))}"
            if self.holder_kind == "DATABASE_ROLE"
            else f"ROLE {q(self.holder)}"
        )
        return f"REVOKE {self.privilege} ON {self.on} {self.name} FROM {to} CASCADE"


def _objects(session: Session, database: str, schemas: Sequence[str]) -> List[Tuple[str, str, str]]:
    """``(schema, name, kind)`` of the tables and views in ``schemas`` the running role sees. A
    dynamic table is one by its ``IS_DYNAMIC``: a grant on it must name that kind."""
    if not schemas:
        return []
    listed = ", ".join(lit(s) for s in schemas)
    rows = session.query(
        f"SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, IS_DYNAMIC FROM {q(database)}."
        f"INFORMATION_SCHEMA.TABLES "
        f"WHERE TABLE_SCHEMA IN ({listed})"
    )
    out = []
    for row in rows:
        kind = str(row.get("table_type") or "").upper()
        kind = _KINDS.get(kind, kind)
        if str(row.get("is_dynamic") or "").upper() == "YES":
            kind = "DYNAMIC TABLE"
        out.append((str(row.get("table_schema")), str(row.get("table_name")), kind))
    return sorted(out)


def _on_preview(name: Any, preview: str) -> bool:
    text = _plain(name)
    return text == preview or text.startswith(preview + ".")


def _containers(preview: str, schemas: Sequence[str]) -> List[Tuple[str, str]]:
    """The preview database and its schemas, as ``SHOW GRANTS ON`` and REVOKE name them."""
    return [("DATABASE", q(preview)), *(("SCHEMA", _fqn(preview, s)) for s in schemas)]


def _shown_grants(session: Session, on: str, name: str) -> Tuple[List[Grant], List[str]]:
    """``(every grant on one object but ownership, the object when the running role cannot see
    who owns it)``, from ``SHOW GRANTS ON``: it shows a grant its holder passed on as well."""
    rows = session.query(f"SHOW GRANTS ON {on} {name}")
    owned = any(str(r.get("privilege") or "").upper() == "OWNERSHIP" for r in rows)
    grants: List[Grant] = []
    for row in rows:
        privilege = str(row.get("privilege") or "").upper()
        if privilege != "OWNERSHIP":
            kind = str(row.get("granted_to") or "ROLE").upper()
            grants.append(Grant(privilege, on, name, _plain(row.get("grantee_name")), kind))
    return grants, [] if owned else [f"{on.lower()} {_plain(name)}"]


def _table_grants(
    session: Session, preview: str, schemas: Sequence[str]
) -> Tuple[List[Grant], List[str]]:
    """``(every privilege on the tables and views of ``schemas`` but ownership, those whose
    ownership the running role cannot see)``, read one by one: a list of privileges in
    ``INFORMATION_SCHEMA`` leaves out a grant that its holder passed on."""
    grants: List[Grant] = []
    unseen: List[str] = []
    for schema, name, kind in _objects(session, preview, schemas):
        shown, hidden = _shown_grants(session, kind, _fqn(preview, schema, name))
        grants += shown
        unseen += hidden
    return grants, unseen


#: What a schema clone copies, each with the grants on it, besides tables and views: what GRANT
#: calls the kind, and what SHOW calls all of them.
_OTHER_KINDS = dict(
    (
        ("FUNCTION", "USER FUNCTIONS"),
        ("PROCEDURE", "USER PROCEDURES"),
        ("STAGE", "STAGES"),
        ("SEQUENCE", "SEQUENCES"),
        ("FILE FORMAT", "FILE FORMATS"),
        ("STREAM", "STREAMS"),
        ("TASK", "TASKS"),
        ("ALERT", "ALERTS"),
        ("PIPE", "PIPES"),
        ("SEMANTIC VIEW", "SEMANTIC VIEWS"),
        ("SECRET", "SECRETS"),
        ("TAG", "TAGS"),
        ("MASKING POLICY", "MASKING POLICIES"),
        ("ROW ACCESS POLICY", "ROW ACCESS POLICIES"),
    )
)
#: SHOW lists at most this many objects.
_SHOWN_AT_MOST = 10_000
#: The kinds an account may not have, and Snowflake's errors that say so: an unsupported feature,
#: and a command it does not know.
_NOT_EVERYWHERE = (
    "ALERT",
    "PIPE",
    "SEMANTIC VIEW",
    "SECRET",
    "TAG",
    "MASKING POLICY",
    "ROW ACCESS POLICY",
)
_NO_SUCH_KIND = (2, 1003)


def _account_lacks(kind: str, exc: Exception) -> bool:
    """Whether the ``SHOW`` of ``kind`` failed because the account has no such kind. An error of
    the operating system carries numbers too, of its own."""
    known = getattr(exc, "errno", None) in _NO_SUCH_KIND and not isinstance(exc, OSError)
    return known and kind in _NOT_EVERYWHERE


_ARGUMENT_TYPES = re.compile(r"\([A-Z0-9_, ()]*\)")


def _named(kind: str, row: Mapping[str, Any]) -> str:
    """The name of an object ``SHOW`` lists, quoted; a function's or procedure's with the types
    of its arguments, from ``NAME(NUMBER, DEFAULT VARCHAR) RETURN NUMBER``. Without types that
    can be read it names no object, so reading its grants fails."""
    name = str(row.get("name") or "")
    if kind not in ("FUNCTION", "PROCEDURE"):
        return q(name)
    takes, _, _returns = str(row.get("arguments") or "").partition(") RETURN")
    start = takes.find("(", len(name))
    types = re.sub(r"\bDEFAULT ", "", takes[start:]) + ")" if start >= 0 else ""
    return q(name) + (types if _ARGUMENT_TYPES.fullmatch(types) else "")


def _revoke_all_on(session: Session, kind: str, name: str) -> Tuple[List[str], bool]:
    """``(the REVOKEs that ran, whether a read shows no grant left but ownership)`` for one
    object."""
    done: List[str] = []
    try:
        grants, unseen = _shown_grants(session, kind, name)
        for grant in grants:
            with contextlib.suppress(Exception):  # the read below decides
                session.execute(grant.revoke())
                done.append(grant.revoke())
        if grants:
            grants, unseen = _shown_grants(session, kind, name)
    except Exception:  # noqa: BLE001 - what is not read counts as left
        return done, False
    return done, not grants and not unseen


def _revoke_others(
    session: Session, preview: str, schemas: Sequence[str]
) -> Tuple[List[str], Dict[str, str]]:
    """Revoke every grant but ownership on what the schemas hold besides tables and views, from
    every role, and read each object again. ``(the REVOKEs that ran, schema: why a grant may be
    left there)``: a kind or an object that cannot be read or revoked stops none of the others,
    and no reviewer gets USAGE on its schema."""
    done: List[str] = []
    closed: Dict[str, str] = {}
    for schema in schemas:
        scope = _fqn(preview, schema)
        for kind, plural in _OTHER_KINDS.items():
            unread = f"the grants on the {plural.lower()} of its schema cannot all be read"
            try:
                rows = session.query(f"SHOW {plural} IN SCHEMA {scope}")
            except Exception as exc:  # noqa: BLE001 - told, and the schema stays closed
                if not _account_lacks(kind, exc):
                    closed[schema] = unread
                continue
            if len(rows) >= _SHOWN_AT_MOST:
                closed[schema] = unread
            for name in (f"{scope}.{_named(kind, row)}" for row in rows):
                ran, free = _revoke_all_on(session, kind, name)
                done += ran
                if not free:
                    closed[schema] = (
                        f"a role may still hold a grant on {kind.lower()} {_plain(name)} of its "
                        "schema"
                    )
    return done, closed


def _walked_grants(closure: RoleClosure, preview: str) -> List[Grant]:
    """Every grant but ownership that a role of ``closure`` holds on a preview object, but for
    the kinds :func:`_revoke_others` reads one by one. Refused when one is on an object whose
    name forge does not revoke from."""
    grants: List[Grant] = []
    for row in closure.grants:
        privilege = str(row.get("privilege") or "").upper()
        on = str(row.get("granted_on") or "").upper().replace("_", " ")
        if privilege == "OWNERSHIP" or not _on_preview(row.get("name"), preview):
            continue
        if on in _OTHER_KINDS:
            continue
        raw = str(row.get("name") or "")
        if _GRANT_NAME.fullmatch(raw) is None:
            raise PreviewRefusal(
                "preview_grant_name_unsupported",
                f"{row.get('holder')} holds {privilege} on {spell_name(raw)}, a name forge does "
                "not revoke from (only unquoted upper-case names are), so the preview cannot be "
                "made private.",
                ["Drop the preview, and grant on that object only after renaming it."],
            )
        grants.append(
            Grant(privilege, on, raw, str(row.get("holder")), str(row.get("holder_kind")))
        )
    return grants


def _grants_held(
    session: Session, preview: str, schemas: Sequence[str], closures: Sequence[RoleClosure]
) -> Tuple[List[Grant], List[str]]:
    """``(every grant on the preview but ownership, objects whose ownership the running role
    cannot see)``, read three ways: the grants on the database and each schema
    (:func:`_shown_grants`), every privilege on its tables and views (:func:`_table_grants`),
    and every grant on any preview object held by a role of each closure
    (:func:`_walked_grants`)."""
    grants: List[Grant] = []
    unseen: List[str] = []
    for on, name in _containers(preview, schemas):
        shown, hidden = _shown_grants(session, on, name)
        grants += shown
        unseen += hidden
    shown, hidden = _table_grants(session, preview, schemas)
    grants += shown
    unseen += hidden
    seen = {(g.privilege, g.on, _plain(g.name), g.holder) for g in grants}
    for closure in closures:
        for grant in _walked_grants(closure, preview):
            key = (grant.privilege, grant.on, _plain(grant.name), grant.holder)
            if key not in seen:
                seen.add(key)
                grants.append(grant)
    return grants, unseen


def make_private(
    session: Session, preview: str, schemas: Sequence[str], closures: Sequence[RoleClosure]
) -> Tuple[List[str], Dict[str, str]]:
    """Revoke every grant the preview carries, from every role, then read them all again and
    stop unless none is left and the running role sees the ownership of everything. What the
    schemas hold besides tables and views comes last (:func:`_revoke_others`): ``(the REVOKEs,
    schema: why a grant may be left there)``."""
    done: List[str] = []
    # The closures are read again here: the grants a reviewer (or PUBLIC) holds on the copy
    # exist only since the clone, so a closure read before it names none of them.
    closures = [role_closure(session, c.role) for c in closures]
    grants, _unseen = _grants_held(session, preview, schemas, closures)
    for grant in grants:
        session.execute(grant.revoke())
        done.append(grant.revoke())
    left, unseen = _grants_held(
        session, preview, schemas, [role_closure(session, c.role) for c in closures]
    )
    if left:
        raise PreviewRefusal(
            "preview_privacy_incomplete",
            f"{len(left)} grants are still on {preview} after the privacy step, for example: "
            + left[0].revoke().replace("REVOKE", "", 1).strip(),
        )
    if unseen:
        raise PreviewRefusal(
            "preview_privacy_unverifiable",
            f"The running role cannot see who owns {', '.join(unseen[:5])}, so it cannot check "
            "what the preview carries. A clone keeps its source objects' owners.",
            ["Run as the role that owns the product's objects."],
        )
    others, still_open = _revoke_others(session, preview, schemas)
    return done + others, still_open


#: A policy's signature, return type and body.
PolicyText = Tuple[str, str, str]


def _policy_text(session: Session, database: str, schema: str, name: str, kind: str) -> PolicyText:
    """What a copy of the policy must still say. One that cannot be read has no body, and never
    matches: the object is held back."""
    unreadable = (f"<unreadable {database}.{schema}.{name}>", "", "")
    describe = kind.upper().replace("_", " ")
    try:
        rows = session.query(f"DESCRIBE {describe} {_fqn(database, schema, name)}")
    except Exception:  # noqa: BLE001 - see above
        return unreadable
    if not rows:
        return unreadable
    signature, returns, body = (
        str(rows[0].get(k) or "") for k in ("signature", "return_type", "body")
    )
    return signature, returns, body


#: The kind of policy that deletes expired rows. A clone carries none, and it restricts no reader.
_EXPIRY = "STORAGE_LIFECYCLE_POLICY"


def _policy_rows(
    session: Session, database: str, schema: str, name: str, kind: str
) -> List[Dict[str, Any]]:
    """Every policy ``POLICY_REFERENCES`` lists on table or view ``name``."""
    domain = "view" if kind in _VIEWS else "table"
    return session.query(
        "SELECT POLICY_DB, POLICY_SCHEMA, POLICY_KIND, REF_COLUMN_NAME, REF_ARG_COLUMN_NAMES, "
        "POLICY_NAME, TAG_NAME, POLICY_STATUS "
        f"FROM TABLE({q(database)}.INFORMATION_SCHEMA.POLICY_REFERENCES("
        f"REF_ENTITY_NAME => {lit(_fqn(database, schema, name))}, REF_ENTITY_DOMAIN => {lit(domain)}))"
    )


def _policies(
    session: Session, rows: Iterable[Mapping[str, Any]]
) -> Set[Tuple[str, str, str, str, str, str, PolicyText]]:
    """``(kind, column, argument columns, policy, tag, status, text)`` of every policy in ``rows``
    (:func:`_policy_rows`) that a copy must have too, so not of an :data:`_EXPIRY`: the database
    and schema of a policy are left out (a clone's policies are copies with the same names), its
    text is kept, so a copy whose source policy changed since does not match, nor one whose source
    policy now reads another column."""
    out = set()
    for r in rows:
        if str(r.get("policy_kind") or "").upper() == _EXPIRY:
            continue
        policy = str(r.get("policy_name") or "")
        text = _policy_text(
            session,
            str(r.get("policy_db") or ""),
            str(r.get("policy_schema") or ""),
            policy,
            str(r.get("policy_kind") or ""),
        )
        out.add(
            (
                str(r.get("policy_kind") or ""),
                str(r.get("ref_column_name") or ""),
                str(r.get("ref_arg_column_names") or ""),
                policy,
                str(r.get("tag_name") or ""),
                str(r.get("policy_status") or ""),
                text,
            )
        )
    return out


#: A tag: its database, schema and name, as Snowflake keeps them.
TagName = Tuple[str, str, str]


def _tag_name(row: Mapping[str, Any]) -> TagName:
    database, schema, name = (
        str(row.get(k) or "") for k in ("tag_database", "tag_schema", "tag_name")
    )
    return database, schema, name


def _container_tags(
    session: Session, database: str, name: str, domain: str
) -> Set[Tuple[TagName, str]]:
    """``(tag, value)`` set on database or schema ``name`` itself (forge's preview tags left out)."""
    rows = session.query(
        "SELECT TAG_DATABASE, TAG_SCHEMA, TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("
        f"{q(database)}.INFORMATION_SCHEMA.TAG_REFERENCES({lit(name)}, {lit(domain)}))"
    )
    return {
        (_tag_name(r), str(r.get("tag_value") or ""))
        for r in rows
        if str(r.get("level") or "").upper() == domain.upper()
        and str(r.get("tag_name")) not in PREVIEW_TAGS
    }


def _object_tags(session: Session, database: str, schema: str, name: str) -> Set[TagName]:
    """The tags on a table or view and on its columns, inherited ones included."""
    full, functions = lit(_fqn(database, schema, name)), f"{q(database)}.INFORMATION_SCHEMA"
    rows = session.query(
        " UNION ".join(
            f"SELECT TAG_DATABASE, TAG_SCHEMA, TAG_NAME FROM TABLE({functions}.{read}({full}, 'table'))"
            for read in ("TAG_REFERENCES", "TAG_REFERENCES_ALL_COLUMNS")
        )
    )
    return {_tag_name(r) for r in rows}


def _ddl(session: Session, kind: str, *name: str) -> str:
    """The definition of an object as the running role sees it; empty when it cannot be read."""
    try:
        rows = session.query(f"SELECT GET_DDL({lit(kind)}, {lit(_fqn(*name))}) AS DDL")
    except Exception:  # noqa: BLE001 - no definition holds SELECT back, whatever the cause
        return ""
    return str(rows[0].get("ddl") or "") if rows else ""


def _held_on_account(running: RoleClosure) -> Set[str]:
    return {
        str(g.get("privilege") or "").upper()
        for g in running.grants
        if str(g.get("granted_on") or "").upper() == "ACCOUNT"
    }


def _sees_every_policy(running: RoleClosure) -> bool:
    """Whether POLICY_REFERENCES leaves nothing out for the running role: it lists every masking
    policy to a role with APPLY MASKING POLICY on the account, those that hang on a tag included,
    and every row access policy to one with APPLY ROW ACCESS POLICY."""
    return _held_on_account(running).issuperset(POLICY_PRIVILEGES)


@dataclass(frozen=True)
class _TagCheck:
    """Which tags of a source and its copy the running role can account for.

    A masking policy that hangs on a tag shows itself to no role without the account's APPLY
    privileges: not in POLICY_REFERENCES, nor in the definition of the table or the tag. Such a
    role vouches only for the tags forge sets to say whose an object is, in the product's tag home
    or, on the copy, in the clone of it. ``own`` is ``None`` for a role that sees every policy."""

    own: Optional[Mapping[str, FrozenSet[TagName]]]  #: by database, each source and each preview

    @classmethod
    def of(cls, running: RoleClosure, record: pe.PreviewRecord) -> "_TagCheck":
        from fluid_build.iac.providers.snowflake_tags import attribution_tag_names

        if _sees_every_policy(running):
            return cls(None)
        names = {*attribution_tag_names(), *PREVIEW_TAGS}
        database, schema = record.tag_home
        here = frozenset((database, schema, n) for n in names)
        cloned = frozenset(
            (d.preview, schema, n)
            for d in record.databases
            if d.source == database and schema in d.schemas
            for n in names
        )
        return cls(
            {
                **{d.source: here for d in record.databases},
                **{d.preview: here | cloned for d in record.databases},
            }
        )

    def why(self, database: str, tags: Iterable[TagName]) -> Optional[str]:
        """Why ``tags``, found on something of ``database``, leave its policies open, or ``None``."""
        others = sorted(set(tags) - self.own[database]) if self.own is not None else []
        if not others:
            return None
        return (
            f"it or its source carries the tag {'.'.join(others[0])}, and the running role cannot "
            "tell whether a masking policy hangs on it"
        )

    def why_object(self, session: Session, database: str, schema: str, name: str) -> Optional[str]:
        """:meth:`why` for a table or view of ``database``; ``None`` without a read when the
        running role sees every policy."""
        if self.own is None:
            return None
        try:
            tags = _object_tags(session, database, schema, name)
        except Exception:  # noqa: BLE001 - tags nobody read are not vouched for
            return "its tags, or those of its source, cannot be read by the running role"
        return self.why(database, tags)


@dataclass(frozen=True)
class Parity:
    """What a preview database's copies keep of their sources, read once for every object of
    every cloned schema, whatever a reviewer can read."""

    failing: Mapping[Tuple[str, str], str]  #: (schema, name) of each object held back: why
    schemas: Mapping[str, str]  #: each schema held back as a whole: why
    database: Optional[str]  #: why every object is held back, if it is
    #: Each schema a role may still hold a grant in: why. Its copies may well match.
    closed: Mapping[str, str] = field(default_factory=dict)
    #: (schema, name) of each table that keeps the rows its source deletes when they expire.
    keeps_rows: Tuple[Tuple[str, str], ...] = ()

    @property
    def views_blocked(self) -> bool:
        """A view of the preview gets SELECT only when every copy matches: each object's
        policies, each schema's tags, and a source database that carries no tags of its own."""
        return bool(self.failing) or bool(self.schemas) or self.database is not None


def _not_owned(
    session: Session, database: str, schemas: Sequence[str], running: RoleClosure
) -> Callable[[str, str], bool]:
    """Whether the running role, or a role it holds, does not own an object of ``database``."""
    listed = ", ".join(lit(s) for s in schemas)
    rows = session.query(
        f"SELECT GRANTEE, TABLE_SCHEMA, TABLE_NAME FROM {q(database)}.INFORMATION_SCHEMA."
        f"TABLE_PRIVILEGES WHERE PRIVILEGE_TYPE = 'OWNERSHIP' AND TABLE_SCHEMA IN ({listed})"
    )
    owned = {
        (str(r.get("table_schema")), str(r.get("table_name")))
        for r in rows
        if str(r.get("grantee")) in running.roles
    }
    return lambda schema, name: (schema, name) not in owned


def _view_queries(session: Session, database: str, schema: str) -> Dict[str, str]:
    """The text of each view of a schema, as ``SHOW VIEWS`` gives it to the running role."""
    rows = session.query(f"SHOW VIEWS IN SCHEMA {_fqn(database, schema)}")
    return {_plain(r.get("name")): str(r.get("text") or "") for r in rows}


def _columns(
    session: Session, database: str, schemas: Sequence[str]
) -> Dict[Tuple[str, str], Set[str]]:
    """The columns of each table and view in ``schemas``, by (schema, name)."""
    listed = ", ".join(lit(s) for s in schemas)
    out: Dict[Tuple[str, str], Set[str]] = {}
    for row in session.query(
        f"SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME FROM {q(database)}."
        f"INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA IN ({listed})"
    ):
        place = (str(row.get("table_schema")), str(row.get("table_name")))
        out.setdefault(place, set()).add(str(row.get("column_name")))
    return out


def _why_columns_differ(source: Optional[Set[str]], copy: Optional[Set[str]]) -> Optional[str]:
    """Why the columns of a copy hold it back, or ``None``: it has one its source lost."""
    if not source or not copy:
        return "its columns, or those of its source, cannot be read by the running role"
    lost = sorted(copy - source)
    if not lost:
        return None
    return (
        f"its source no longer has the column {', '.join(lost)}: destroy and create the preview "
        "again"
    )


def _why_policies_differ(
    session: Session,
    declared: Iterable[Declared],
    source_rows: Sequence[Mapping[str, Any]],
    copy_rows: Sequence[Mapping[str, Any]],
) -> Optional[str]:
    """Why the policies on a copy hold it back, or ``None``: its source lacks one the contract
    declares, or the copy does not match its source."""
    from .preview_policies import why_held_back

    lacking = _lacking(declared, source_rows)
    if lacking is not None:
        return (
            f"its source lacks {lacking}, which the contract declares: when fluid apply has put "
            "that on the source, destroy and create the preview again"
        )
    source, copy = _policies(session, source_rows), _policies(session, copy_rows)
    if source != copy:
        return "its policies are not those of its source"
    for *_where, policy, _tag, _status, (_signature, _returns, body) in sorted(copy):
        reason = why_held_back(body)
        if reason is not None:
            return f"its policy {policy} {reason}"
    return None


def _why_database_open(session: Session, database: str) -> Optional[str]:
    """Why nothing of the source ``database`` is given: it carries a tag, seen or hidden, that a
    clone of its schemas does not inherit."""
    if _container_tags(session, database, database, "database"):
        return "the source database carries tags of its own"
    if container_hides(_ddl(session, "DATABASE", database), "DATABASE"):
        return "the running role cannot tell whether the source database carries tags of its own"
    return None


def _why_schema_open(
    session: Session, database: str, preview: str, schema: str, check: _TagCheck
) -> Optional[str]:
    """Why nothing of ``schema`` is given: its tags differ from its source's, or are not all
    accounted for."""
    now, then = (
        _container_tags(session, d, f"{d}.{schema}", "schema") for d in (database, preview)
    )
    if {(tag[2], value) for tag, value in now} != {(tag[2], value) for tag, value in then}:
        return "the tags of its schema differ from the source's"
    if any(
        container_hides(_ddl(session, "SCHEMA", d, schema), "SCHEMA") for d in (database, preview)
    ):
        return "its schema, or that of its source, may carry a tag the running role may not see"
    for side, tags in ((database, now), (preview, then)):
        reason = check.why(side, (tag for tag, _value in tags))
        if reason is not None:
            return f"in its schema, {reason}"
    return None


def parity_of(
    session: Session,
    database: str,
    preview: str,
    schemas: Sequence[str],
    running: RoleClosure,
    check: _TagCheck,
    declared: Optional[Mapping[Tuple[str, str, str], FrozenSet[Declared]]] = None,
) -> Parity:
    """The :class:`Parity` of ``preview`` against ``database``. A copy matches when

    * ``running``, the role that runs create, owns it and its source, so create can confirm the
      policies of both;
    * it has no column that its source lost since;
    * its source carries the policies the contract declares for it (``declared``, :class:`Target`): a
      build that makes a table again leaves it bare until the next apply, and a clone of it is
      as bare;
    * it carries the policies of its source (``POLICY_REFERENCES``) and no other, on the same
      columns, with the same signature, return type and body, so a policy attached, changed or
      removed on the source since the clone does not match. A storage lifecycle policy, which no
      clone carries, does not count: the table is named in ``keeps_rows``;
    * none of them may answer differently there (:mod:`.preview_policies`), for example from a
      mapping table that is as old as the clone;
    * a view has the text its source has now, and does not ask who is reading.

    POLICY_REFERENCES lists only the policies the running role may see and does not say that it
    leaves one out. So an object also matches only when the definition of neither side hides a
    policy or a tag (``GET_DDL``) and, for a role that does not see every policy, neither side
    carries a tag but forge's own (:class:`_TagCheck`)."""
    from .preview_policies import query_of_view, why_hidden, why_view_held_back

    held_schemas = {
        s: reason
        for s in schemas
        if (reason := _why_schema_open(session, database, preview, s, check)) is not None
    }
    objects = _objects(session, preview, schemas)
    not_ours = [_not_owned(session, d, schemas, running) for d in (database, preview)]
    texts = {
        s: (_view_queries(session, database, s), _view_queries(session, preview, s))
        for s in sorted({s for s, _name, kind in objects if kind in _VIEWS})
    }

    source_columns, copy_columns = (_columns(session, d, schemas) for d in (database, preview))
    keeps_rows: List[Tuple[str, str]] = []

    def why(schema: str, name: str, kind: str) -> Optional[str]:
        if any(check(schema, name) for check in not_ours):
            return "create cannot confirm its policies: the running role does not own it and its source"
        for side in (database, preview):
            text = _ddl(session, _DEFINED_AS.get(kind, "TABLE"), side, schema, name)
            reason = why_hidden(text) or check.why_object(session, side, schema, name)
            if reason is not None:
                return reason
        place = (schema, name)
        source, copy = (_policy_rows(session, d, *place, kind) for d in (database, preview))
        if any(str(r.get("policy_kind") or "").upper() == _EXPIRY for r in source):
            keeps_rows.append(place)
        wanted = (declared or {}).get((database, *place), frozenset())
        reason = _why_columns_differ(
            source_columns.get(place), copy_columns.get(place)
        ) or _why_policies_differ(session, wanted, source, copy)
        if reason is not None or kind not in _VIEWS:
            return reason
        now, then = (t.get(name, "") for t in texts[schema])
        if query_of_view(now) != query_of_view(then):
            return "its text is not that of its source"
        reason = why_view_held_back(then)
        return None if reason is None else f"its text {reason}"

    failing = {(s, n): reason for s, n, k in objects if (reason := why(s, n, k)) is not None}
    why_all = _why_database_open(session, database)
    return Parity(failing, held_schemas, why_all, keeps_rows=tuple(keeps_rows))


def reviewer_grants(
    session: Session,
    database: str,
    preview: str,
    schemas: Sequence[str],
    closure: RoleClosure,
    parity: Parity,
) -> Tuple[List[Tuple[str, str, str]], List[str]]:
    """``((statement, object, kind), objects held back)`` for one reviewer. It gets what it can
    read on the source and no more: USAGE on the preview and on each schema whose source
    database and schema it can use, and SELECT on each table and view of those schemas whose
    source it can read (directly, through a role it holds, a database role, or PUBLIC), read
    live from ``SHOW GRANTS ON`` the sources. ``parity`` holds back the rest, each with its
    reason: an object whose copy does not match its source, the objects of a schema whose tags
    differ from its source's, every object when the source database carries tags, and every view
    when any of that holds for any object. So are the objects of a schema in which a role may
    still hold a grant. Nothing at all when the reviewer cannot use the source database."""

    def held(on: str, privileges: Tuple[str, ...]) -> bool:
        return any(
            str(r.get("privilege") or "").upper() in privileges
            and closure.holds(
                _plain(r.get("grantee_name")), str(r.get("granted_to") or "").upper(), database
            )
            for r in session.query(f"SHOW GRANTS ON {on}")
        )

    out: List[Tuple[str, str, str]] = []
    held_back: List[str] = []
    if not held(f"DATABASE {q(database)}", ("USAGE", "OWNERSHIP")):
        return out, held_back
    reachable = [s for s in schemas if held(f"SCHEMA {_fqn(database, s)}", ("USAGE", "OWNERSHIP"))]
    if parity.database is not None:
        held_back.extend(
            f"{preview}.{s}.{n} ({parity.database})"
            for s, n, _k in _objects(session, preview, reachable)
        )
        return out, sorted(set(held_back))
    whole = {**parity.schemas, **parity.closed}
    for schema in [s for s in reachable if s in whole]:
        names = [
            f"{schema}.{n}" for s, n, _k in _objects(session, preview, [schema]) if s == schema
        ]
        held_back.extend(f"{preview}.{n} ({whole[schema]})" for n in names or [schema])
        reachable.remove(schema)
    if not reachable:
        return out, sorted(set(held_back))
    out.append(
        (f"GRANT USAGE ON DATABASE {q(preview)} TO ROLE {q(closure.role)}", preview, "DATABASE")
    )
    for schema in reachable:
        out.append(
            (
                f"GRANT USAGE ON SCHEMA {_fqn(preview, schema)} TO ROLE {q(closure.role)}",
                f"{preview}.{schema}",
                "SCHEMA",
            )
        )
    for schema, name, kind in _objects(session, preview, reachable):
        if not held(f"{kind} {_fqn(database, schema, name)}", ("SELECT", "OWNERSHIP")):
            continue
        shown = f"{preview}.{schema}.{name}"
        if kind not in _READABLE:
            held_back.append(f"{shown} ({kind.lower()}: not given SELECT on a preview)")
            continue
        if (schema, name) in parity.failing:
            held_back.append(f"{shown} ({parity.failing[schema, name]})")
            continue
        if kind in _VIEWS and parity.views_blocked:
            held_back.append(f"{shown} (a view, and another object of the preview is held back)")
            continue
        out.append(
            (
                f"GRANT SELECT ON {kind} {_fqn(preview, schema, name)} TO ROLE {q(closure.role)}",
                shown,
                kind,
            )
        )
    return out, sorted(set(held_back))


def external_calls(session: Session, preview: str, schemas: Sequence[str]) -> List[str]:
    """External functions, and functions and procedures with an external access integration,
    in the preview: a clone of one calls the same endpoint."""
    out: List[str] = []
    for schema in schemas:
        scope = f" IN SCHEMA {_fqn(preview, schema)}"
        for row in session.query(f"SHOW EXTERNAL FUNCTIONS{scope}"):
            out.append(f"external function {preview}.{schema}.{_plain(row.get('name'))}")
        for kind in ("USER FUNCTIONS", "USER PROCEDURES"):
            for row in session.query(f"SHOW {kind}{scope}"):
                if str(row.get("is_external_function") or "").upper() == "Y":
                    out.append(f"external function {preview}.{schema}.{_plain(row.get('name'))}")
                    continue
                integrations = str(row.get("external_access_integrations") or "").strip()
                if integrations and integrations not in ("[]", "null"):
                    noun = "procedure" if kind == "USER PROCEDURES" else "function"
                    out.append(
                        f"{noun} {preview}.{schema}.{_plain(row.get('name'))} "
                        f"(external access {integrations})"
                    )
    return sorted(set(out))


def views_reading_sources(
    session: Session, preview: str, schemas: Sequence[str], sources: Iterable[str]
) -> List[str]:
    """Views of the preview whose text names a source database: they read the source."""
    import sqlglot
    from sqlglot import exp

    names = {s.upper() for s in sources}
    out: List[str] = []
    for schema in schemas:
        for row in session.query(f"SHOW VIEWS IN SCHEMA {_fqn(preview, schema)}"):
            text = str(row.get("text") or "")
            view = f"{preview}.{schema}.{_plain(row.get('name'))}"
            try:
                tree = sqlglot.parse_one(text, read="snowflake")
                catalogs = {t.catalog.upper() for t in tree.find_all(exp.Table) if t.catalog}
            except Exception:  # noqa: BLE001 - an unreadable view text is listed, never skipped
                out.append(view)
                continue
            if catalogs & names:
                out.append(view)
    return sorted(out)


def semantic_views_reading_sources(
    session: Session, preview: str, schemas: Sequence[str], sources: Iterable[str]
) -> List[str]:
    """Semantic views of the preview over a table of a source database: a clone of one keeps
    the tables it was made over. ``SHOW VIEWS`` and ``INFORMATION_SCHEMA.TABLES`` list none."""
    names = {s.upper() for s in sources}
    out: List[str] = []
    for schema in schemas:
        for row in session.query(f"SHOW SEMANTIC VIEWS IN SCHEMA {_fqn(preview, schema)}"):
            name = _plain(row.get("name"))
            try:
                over = {
                    str(r.get("property_value") or "").upper()
                    for r in session.query(f"DESCRIBE SEMANTIC VIEW {_fqn(preview, schema, name)}")
                    if r.get("property") == "BASE_TABLE_DATABASE_NAME"
                }
            except Exception:  # noqa: BLE001 - one that cannot be read is listed, never skipped
                over = names
            if over & names:
                out.append(f"{preview}.{schema}.{name}")
    return sorted(out)


def _not_cloned(session: Session, database: str, preview: str, schemas: Sequence[str]) -> List[str]:
    have = {(s, n) for s, n, _ in _objects(session, preview, schemas)}
    return [
        f"{kind.lower()} {database}.{schema}.{name}"
        for schema, name, kind in _objects(session, database, schemas)
        if (schema, name) not in have
    ]


# --------------------------------------------------------------------------------------------
# Create
# --------------------------------------------------------------------------------------------


class PrivacyFailed(Exception):
    """Create stopped after its first change. ``record`` (privacy ``failed``) is what to write.

    What the preview carries was revoked again and read back. ``not_private`` names the preview
    databases where that read found a grant, or could not be made: a role given access before
    may still read them. When it is empty, only the running role can read the preview.
    ``destroy`` drops it either way. ``unsaved`` is why ``record`` could not be written, if it
    could not."""

    def __init__(
        self,
        record: pe.PreviewRecord,
        cause: BaseException,
        not_private: Sequence[str],
        unsaved: Optional[BaseException] = None,
    ):
        super().__init__(str(cause))
        self.record = record
        self.cause = cause
        self.not_private = tuple(not_private)
        self.unsaved = unsaved


def _check_options(options: CreateOptions, target: Target, moment: datetime) -> List[str]:
    """The preview database names, once ``--at``, the reviewer names and the names' lengths
    are checked. Reads nothing."""
    if options.at is not None:
        try:
            if _AT.fullmatch(options.at) is None:
                raise ValueError(options.at)
            at_time = datetime.strptime(options.at, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            raise PreviewRefusal(
                "preview_at_invalid",
                f"--at {options.at!r} is not a UTC time written YYYY-MM-DDTHH:MM:SSZ.",
            ) from None
        if at_time > moment:
            raise PreviewRefusal(
                "preview_at_invalid",
                f"--at {options.at} is in the future: a clone can only copy the past.",
            )
    for role in options.reviewer_roles:
        pe.check_unquoted(role, "--reviewer-role")
    try:
        return [pe.preview_database_name(d, options.pr) for d in target.databases]
    except ValueError as exc:
        raise PreviewRefusal("preview_name_invalid", str(exc)) from None


@dataclass(frozen=True)
class _Checked:
    """What the checks before the first change read."""

    role: str
    closure: RoleClosure
    reviewers: Tuple[RoleClosure, ...]
    existing: Tuple[str, ...]
    present: Mapping[str, Set[str]]


def left_behind(record: pe.PreviewRecord, target: Target) -> List[str]:
    """The preview databases and schemas ``record`` names whose source ``target`` no longer has.
    Reads nothing."""
    out: List[str] = []
    for database in record.databases:
        if database.source not in target.databases:
            out.append(database.preview)
            continue
        kept = target.schemas_of(database.source)
        out += [f"{database.preview}.{s}" for s in database.schemas if s not in kept]
    return out


def left_behind_refusal(names: Sequence[str], pr: int) -> PreviewRefusal:
    """For a contract that no longer binds what the preview of ``pr`` was made with: a create
    for it would leave ``names`` out of its privacy step and its record."""
    return PreviewRefusal(
        "preview_contract_changed",
        f"The preview of pr-{pr} holds {', '.join(names)}, whose source the contract no longer "
        "binds. This create would leave that part as it is, with every grant on it, and its "
        "record would not name it.",
        [
            f"Run fluid preview destroy --pr {pr} with this contract first: it drops the whole "
            "preview. Then run create again."
        ],
    )


def _policies_on_tag(session: Session, tag: TagName) -> Set[TagName]:
    """The masking policies that hang on ``tag``, as far as the running role may see them."""
    try:
        rows = session.query(
            "SELECT POLICY_DB, POLICY_SCHEMA, POLICY_NAME, POLICY_KIND "
            f"FROM TABLE({q(tag[0])}.INFORMATION_SCHEMA.POLICY_REFERENCES("
            f"REF_ENTITY_NAME => {lit(_fqn(*tag))}, REF_ENTITY_DOMAIN => 'tag'))"
        )
    except Exception:  # noqa: BLE001 - a policy that is not seen
        return set()
    return {
        (str(r.get("policy_db")), str(r.get("policy_schema")), str(r.get("policy_name")))
        for r in rows
        if str(r.get("policy_kind") or "").upper() == "MASKING_POLICY" and r.get("policy_name")
    }


def _check_can_drop(session: Session, target: Target, running: RoleClosure) -> None:
    """Refuse a preview that nobody could drop, as far as the running role can see it coming. A
    cloned tag keeps its masking policy; one from outside the tag's own schema is not cloned with
    it, and Snowflake drops no database whose tag carries a policy of another. The policy comes
    off the copy's tag first (:func:`_free_tags`), which takes a role that owns the tag and holds
    APPLY MASKING POLICY on the account."""
    may_unset = "APPLY MASKING POLICY" in _held_on_account(running)
    for source in target.schemas:
        for row in session.query(f"SHOW TAGS IN SCHEMA {_fqn(source.database, source.schema)}"):
            tag = (source.database, source.schema, str(row.get("name")))
            far = sorted(p for p in _policies_on_tag(session, tag) if p[:2] != tag[:2])
            if far and not (may_unset and _plain(row.get("owner")) in running.roles):
                raise PreviewRefusal(
                    "preview_could_not_be_dropped",
                    f"The tag {'.'.join(tag)} carries the masking policy {'.'.join(far[0])}, which "
                    "is not in the tag's schema. The preview's copy of the tag would carry it too, "
                    "and Snowflake would then refuse to drop the preview.",
                    [
                        "Run as a role that owns the tag and holds APPLY MASKING POLICY on the "
                        "account, with --allow-governance-role: destroy can then take the policy "
                        "off the preview's copy of the tag.",
                        "Or keep that tag in a schema the product does not bind.",
                    ],
                )


def _reviewer_closures(session: Session, names: Sequence[str]) -> Tuple[RoleClosure, ...]:
    out: List[RoleClosure] = []
    for name in names:
        try:
            out.append(role_closure(session, name))
        except PreviewRefusal:
            raise
        except Exception as exc:  # noqa: BLE001 - before any change, a refusal
            raise PreviewRefusal(
                "preview_reviewer_unreadable",
                f"The grants of reviewer role {name} cannot be read ({exc}), so what it may read "
                "cannot be checked.",
                ["Name a role the running role can see, or leave --reviewer-role out."],
            ) from None
    return tuple(out)


def _check_existing(
    session: Session, target: Target, options: CreateOptions, previews: Sequence[str]
) -> Tuple[str, ...]:
    """The previews of ``options.pr`` that exist, refused without ``reuse`` or when one is not
    a preview this contract made."""
    existing = tuple(p for p in previews if _exists(session, "DATABASES", p))
    if existing and not options.reuse:
        raise PreviewRefusal(
            "preview_exists",
            f"{', '.join(existing)} already exists.",
            [
                "Pass --reuse to keep it and run its privacy step again,",
                f"or run: fluid preview destroy --pr {options.pr}",
            ],
        )
    for preview in existing:
        failed = guard_failures(session, target, preview, known_sources=set(target.databases))
        if failed:
            raise PreviewRefusal(
                "preview_exists_unguarded",
                f"{preview} exists but is not a preview this contract made: {'; '.join(failed)}.",
                [
                    "Pick another pull request number, or drop that database by hand after checking it."
                ],
            )
    return existing


def _check_before_change(
    session: Session, target: Target, options: CreateOptions, previews: Sequence[str]
) -> _Checked:
    """Every check that reads Snowflake, in order, before anything is made: the running role,
    every reviewer role's grants, the sources, the tags, and any preview that already exists."""
    begin(session)
    rows = session.query("SELECT CURRENT_ROLE() AS ROLE")
    role = _plain(rows[0].get("role")) if rows else ""
    try:
        pe.check_unquoted(role, "The running role")
    except ValueError as exc:
        raise PreviewRefusal("preview_role_unsupported", str(exc)) from None
    closure = role_closure(session, role)
    check_running_role(closure, allow_governance_role=options.allow_governance_role)
    reviewers = _reviewer_closures(session, options.reviewer_roles)
    _check_sources(session, target)
    for database in target.databases:
        _check_warehouse(session, database)
    _check_tags(session, target.tag_home)
    existing = _check_existing(session, target, options, previews)
    if len(existing) < len(previews):
        _check_can_drop(session, target, closure)
    present = {
        p: {_plain(r.get("name")) for r in session.query(f"SHOW SCHEMAS IN DATABASE {q(p)}")}
        for p in existing
    }
    # A run without the preview's record (a fresh checkout) still sees a schema it left behind.
    extra = [
        f"{preview}.{schema}"
        for source, preview in zip(target.databases, previews, strict=True)
        for schema in sorted(present.get(preview, set()) - _NOT_CLONES)
        if schema not in target.schemas_of(source)
    ]
    if extra:
        raise left_behind_refusal(extra, options.pr)
    return _Checked(role, closure, reviewers, existing, present)


def _new_record(
    target: Target, options: CreateOptions, moment: datetime, expires: datetime, role: str
) -> pe.PreviewRecord:
    return pe.PreviewRecord(
        pr=options.pr,
        from_env=options.from_env,
        contract_id=target.contract_id,
        created_at=moment,
        expires_at=expires,
        at=options.at,
        role=role,
        reviewer_roles=tuple(options.reviewer_roles),
        tag_home=target.tag_home,
        databases=tuple(
            pe.PreviewDatabase(d, pe.preview_database_name(d, options.pr), target.schemas_of(d))
            for d in target.databases
        ),
        privacy="pending",
    ).validate()


@dataclass
class _Progress:
    """The statements create ran, whether any of them changed something yet, and the databases
    (``(preview, None)``) and schemas (``(preview, schema)``) it found or made."""

    statements: List[str] = field(default_factory=list)
    changed: bool = False
    made: Set[Tuple[str, Optional[str]]] = field(default_factory=set)


def _make(
    session: Session,
    target: Target,
    options: CreateOptions,
    checked: _Checked,
    expires: datetime,
    progress: _Progress,
) -> None:
    """The databases (tagged as they are created) and the schema clones; for a reused preview,
    the schemas it lacks and its new expiry."""
    for preview in checked.existing:
        progress.made |= {(preview, None), *((preview, s) for s in checked.present[preview])}
    for preview, schema, statement in _create_statements(target, options.pr, expires, options.at):
        if preview in checked.existing and (schema is None or schema in checked.present[preview]):
            continue
        try:
            session.execute(statement)
        except Exception as exc:  # noqa: BLE001 - every failure stops, named
            refusal = _clone_error(exc, options.at)
            raise refusal if refusal is not None else exc
        progress.statements.append(statement)
        progress.changed = True
        progress.made.add((preview, schema))
    for preview in checked.existing:
        statement = (
            f"ALTER DATABASE {q(preview)} SET TAG "
            f"{_fqn(target.tag_home[0], target.tag_home[1], EXPIRES_TAG)} = "
            f"{lit(expires.strftime('%Y-%m-%dT%H:%M:%SZ'))}"
        )
        session.execute(statement)
        progress.statements.append(statement)
        progress.changed = True


def _make_private_all(
    session: Session,
    record: pe.PreviewRecord,
    reviewers: Sequence[RoleClosure],
    progress: _Progress,
) -> Dict[str, Dict[str, str]]:
    """By preview database: its schemas that stay closed to reviewers, and why."""
    still_open: Dict[str, Dict[str, str]] = {}
    for d in record.databases:
        done, still_open[d.preview] = make_private(session, d.preview, d.schemas, reviewers)
        progress.statements += done
    return still_open


def _check_nothing_else(
    session: Session,
    database: pe.PreviewDatabase,
    given: Sequence[str],
    planned: Set[Tuple[str, str, str]],
) -> None:
    """Refuse a preview that carries a grant create did not make: ``planned`` are those it made,
    ``given`` the schemas reviewers may have USAGE on."""
    held, _unseen = _grants_held(session, database.preview, database.schemas, [])
    extra = [g.revoke() for g in held if (g.privilege, _plain(g.name), g.holder) not in planned]
    others, closed = _revoke_others(session, database.preview, given)
    if extra or others:
        raise PreviewRefusal(
            "preview_grants_unexpected",
            f"{database.preview} carries a grant create did not make: "
            + [*extra, *others][0].replace("REVOKE", "", 1).strip(),
        )
    if closed:
        raise PreviewRefusal(
            "preview_grants_unexpected",
            f"The last check of the grants on {database.preview} could not be finished: "
            + "; ".join(f"{schema}: {why}" for schema, why in closed.items()),
        )


def _grant_reviewers(
    session: Session,
    record: pe.PreviewRecord,
    target: Target,
    running: RoleClosure,
    reviewers: Sequence[RoleClosure],
    progress: _Progress,
    still_open: Mapping[str, Mapping[str, str]],
) -> Tuple[List[Tuple[str, str, str]], List[str], List[str]]:
    """``(SELECT grants made, objects held back, tables that keep expired rows)``: each reviewer's
    grants, then a read that the preview carries no grant but those. An object is named once, with
    its reviewers. A schema in ``still_open`` gets no USAGE, and its objects are held back for the
    reason given there."""
    granted: List[Tuple[str, str, str]] = []
    held_back: Dict[str, List[str]] = {}
    planned: Set[Tuple[str, str, str]] = set()
    check = _TagCheck.of(running, record) if reviewers else _TagCheck(None)
    parities = {
        d.preview: parity_of(
            session, d.source, d.preview, d.schemas, running, check, target.declared
        )
        for d in record.databases
        if reviewers
    }
    for preview, parity in parities.items():
        parities[preview] = replace(parity, closed=still_open[preview])
    for reviewer in reviewers:
        for database in record.databases:
            grants, back = reviewer_grants(
                session,
                database.source,
                database.preview,
                database.schemas,
                reviewer,
                parities[database.preview],
            )
            for name in back:
                held_back.setdefault(name, []).append(reviewer.role)
            for statement, name, kind in grants:
                session.execute(statement)
                progress.statements.append(statement)
                planned.add(
                    (
                        "SELECT" if kind not in ("DATABASE", "SCHEMA") else "USAGE",
                        _plain(name),
                        reviewer.role,
                    )
                )
                if kind not in ("DATABASE", "SCHEMA"):
                    granted.append((reviewer.role, name, kind))
    for database in record.databases:
        given = [s for s in database.schemas if s not in still_open[database.preview]]
        _check_nothing_else(session, database, given if reviewers else [], planned)
    keeps_rows = [f"{p}.{s}.{n}" for p, parity in parities.items() for s, n in parity.keeps_rows]
    back = [f"{name} (for {', '.join(roles)})" for name, roles in held_back.items()]
    return granted, back, keeps_rows


def _inventory(
    session: Session, record: pe.PreviewRecord, target: Target, closure: RoleClosure
) -> Tuple[List[str], List[str], List[str], List[str], List[str]]:
    """``(external calls, views reading a source, semantic views reading one, objects not
    cloned, warnings)``."""
    calls: List[str] = []
    views: List[str] = []
    semantic: List[str] = []
    missing: List[str] = []
    warnings: List[str] = []
    for database in record.databases:
        calls += external_calls(session, database.preview, database.schemas)
        views += views_reading_sources(
            session, database.preview, database.schemas, target.databases
        )
        semantic += semantic_views_reading_sources(
            session, database.preview, database.schemas, target.databases
        )
        missing += _not_cloned(session, database.source, database.preview, database.schemas)
        warnings += owned_policy_warnings(session, database.preview, database.schemas, closure)
    return calls, views, semantic, missing, warnings


def _schemas_made(
    session: Session, database: pe.PreviewDatabase, progress: _Progress
) -> Optional[List[str]]:
    """The schemas a preview database has when create stops, ``None`` when there is no database.
    Snowflake is asked only about what create does not know it made: a clone whose answer was
    lost may be there all the same."""
    preview = database.preview
    unknown = [s for s in database.schemas if (preview, s) not in progress.made]
    if not unknown:
        return list(database.schemas)
    if (preview, None) not in progress.made and not _exists(session, "DATABASES", preview):
        return None
    there = {_plain(r.get("name")) for r in session.query(f"SHOW SCHEMAS IN DATABASE {q(preview)}")}
    return [s for s in database.schemas if s not in unknown or s in there]


def _revoke_again(
    session: Session, preview: str, schemas: Sequence[str], reviewers: Sequence[RoleClosure]
) -> Tuple[List[str], List[str]]:
    """Revoke what a preview database carries, then read it back: ``(the reads and REVOKEs that
    failed, what is still granted or cannot be told)``.

    The grants on the database and its schemas go first, as ``SHOW GRANTS ON`` lists them: no
    role reads anything without USAGE there, and finding them needs no walk of a reviewer's
    roles, which can fail. Then what that walk finds, then each table and view, then every other
    kind (:func:`_revoke_others`: what is left there opens nothing without that USAGE, so it is
    noted as failed only). Each read and each REVOKE stands alone: one that fails stops none of
    the others."""

    def shown(on: str, name: str) -> List[Grant]:
        return _shown_grants(session, on, name)[0]

    def walked(role: str) -> List[Grant]:
        return _walked_grants(role_closure(session, role), preview)

    def on_tables() -> List[Grant]:
        # Listed only now, after the containers: each of them is one more read.
        reads.extend(
            partial(shown, kind, _fqn(preview, s, n))
            for s, n, kind in _objects(session, preview, schemas)
        )
        return []

    reads: List[Callable[[], List[Grant]]] = [
        *(partial(shown, on, name) for on, name in _containers(preview, schemas)),
        *(partial(walked, c.role) for c in reviewers),
        on_tables,
    ]
    failed: List[str] = []
    for read in reads:
        try:
            grants = read()
        except Exception as exc:  # noqa: BLE001 - noted: the read back decides
            failed.append(f"a read of its grants failed: {exc}")
            continue
        for grant in grants:
            try:
                session.execute(grant.revoke())
            except Exception as exc:  # noqa: BLE001 - noted: the others still go
                failed.append(f"{grant.revoke()} failed: {exc}")
    failed += [f"{s}: {why}" for s, why in _revoke_others(session, preview, schemas)[1].items()]
    try:
        fresh = [role_closure(session, c.role) for c in reviewers]
        left, unseen = _grants_held(session, preview, schemas, fresh)
    except Exception as exc:  # noqa: BLE001 - what is left cannot be told
        return failed, [f"its grants cannot be read back: {exc}"]
    return failed, [
        *(f"not revoked: {g.revoke().replace('REVOKE ', '', 1)}" for g in left),
        *(f"the running role cannot see who owns {name}" for name in unseen),
    ]


def _first_five(lines: Sequence[str]) -> List[str]:
    return [*lines[:5], *([f"and {len(lines) - 5} more"] if len(lines) > 5 else [])]


def _undo(
    session: Session,
    record: pe.PreviewRecord,
    reviewers: Sequence[RoleClosure],
    progress: _Progress,
    exc: BaseException,
) -> Tuple[pe.PreviewRecord, List[str], Optional[BaseException]]:
    """After a failure past the first change: revoke again what the preview carries, and read it
    back (:func:`_revoke_again`). ``(the ``failed`` record, which notes what went wrong, the
    preview databases a role given access before may still read, the interrupt to raise)``.

    A database counts as one of those until the read back found no grant on it: a read back that
    fails, or that a second interrupt cuts short, never counts as one that found none."""
    notes = [f"create stopped: {str(exc) or type(exc).__name__}"]
    not_private = [database.preview for database in record.databases]
    interrupt = None if isinstance(exc, Exception) else exc
    try:
        for database in record.databases:
            preview = database.preview
            try:
                schemas = _schemas_made(session, database, progress)
            except Exception as again:  # noqa: BLE001 - they may all be there
                notes.append(f"{preview}: its schemas cannot be listed: {again}")
                schemas = list(database.schemas)
            failed, left = (
                _revoke_again(session, preview, schemas, reviewers)
                if schemas is not None
                else ([], [])  # create stopped before it made this one
            )
            notes += [f"{preview}: {n}" for n in _first_five(failed) + _first_five(left)]
            if not left:
                not_private.remove(preview)
    except BaseException as again:  # noqa: BLE001 - what was not read back counts as readable
        notes.append(f"revoking again stopped: {str(again) or type(again).__name__}")
        interrupt = interrupt if isinstance(again, Exception) else again
    return replace(record, privacy="failed", notes=tuple(notes)), not_private, interrupt


def _stop(
    record: pe.PreviewRecord,
    exc: BaseException,
    not_private: Sequence[str],
    interrupt: Optional[BaseException],
    on_record: Optional[Callable[[Optional[pe.PreviewRecord]], None]],
    on_interrupt: Optional[Callable[[Sequence[str], Optional[BaseException]], None]],
) -> NoReturn:
    """End a create that stopped after its first change (``exc``): write the ``failed`` record,
    then raise the interrupt, or :class:`PrivacyFailed`. A record that cannot be written is told
    with who may still read the preview, never instead of it."""
    unsaved: Optional[BaseException] = None
    if on_record is not None:
        try:
            on_record(record)
        except BaseException as lost:  # noqa: BLE001 - told below
            unsaved = lost
            interrupt = interrupt if isinstance(lost, Exception) else lost
    if interrupt is not None:
        if on_interrupt is not None and (not_private or unsaved is not None):
            on_interrupt(not_private, unsaved)
        raise interrupt
    raise PrivacyFailed(record, exc, not_private, unsaved) from exc


def semantic_views_line(record: pe.PreviewRecord) -> List[str]:
    """The line, if any, that names the preview's semantic views over the source's tables."""
    names = record.semantic_views_reading_source
    if not names:
        return []
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return [
        "Semantic views of the preview still read the source's tables, so a change made in the "
        f"preview does not show in them: {', '.join(names[:5])}{more}"
    ]


#: What the note of an object held back starts with; the object and the reason follow.
_HELD_BACK = "held back: "


def held_back_line(record: pe.PreviewRecord) -> List[str]:
    """The line, if any, that names what no reviewer got SELECT on, and why."""
    held = [n[len(_HELD_BACK) :] for n in record.notes if n.startswith(_HELD_BACK)]
    if not held:
        return []
    more = f"; and {len(held) - 5} more" if len(held) > 5 else ""
    way_out = (
        f". Where the running role is the reason, run create as a role that also holds "
        f"{' and '.join(POLICY_PRIVILEGES)} on the account and may use the schemas of the policies "
        "and tags, with --allow-governance-role, or let reviewers read the source"
        if any("the running role" in reason for reason in held)
        else ""
    )
    return [
        "Reviewers get no SELECT on these objects of the preview: "
        f"{'; '.join(held[:5])}{more}{way_out}"
    ]


#: What the note of a table that keeps the rows its source deletes starts with; its name follows.
_KEEPS_ROWS = "keeps expired rows: "


def kept_rows_line(record: pe.PreviewRecord) -> List[str]:
    """The line, if any, that names the tables whose source deletes expired rows."""
    names = [n[len(_KEEPS_ROWS) :] for n in record.notes if n.startswith(_KEEPS_ROWS)]
    if not names:
        return []
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return [
        "These tables of the preview keep the rows that their source deletes when they expire, "
        f"because a clone carries no storage lifecycle policy: {', '.join(names[:5])}{more}"
    ]


def _closing_warnings(views: Sequence[str]) -> List[str]:
    out: List[str] = []
    if views:
        out.append(
            f"{len(views)} views of the preview name a source database in their text, so they "
            f"read the source, not the preview: {', '.join(views[:5])}"
        )
    return out


def create(
    session: Session,
    contract: Mapping[str, Any],
    target: Target,
    options: CreateOptions,
    *,
    now: Optional[datetime] = None,
    on_record: Optional[Callable[[Optional[pe.PreviewRecord]], None]] = None,
    on_interrupt: Optional[Callable[[Sequence[str], Optional[BaseException]], None]] = None,
) -> CreateResult:
    """Make (or, with ``reuse``, refresh) the preview of ``target`` for ``options.pr``.

    In this order: the options (:func:`_check_options`, no reads), every check that reads
    Snowflake (:func:`_check_before_change`), then the changes: the databases and schema clones
    (:func:`_make`), the privacy step (:func:`_make_private_all`), the reviewer grants and the
    check that nothing else was granted (:func:`_grant_reviewers`), and the inventory
    (:func:`_inventory`). A failure after the first change revokes again (:func:`_undo`) and
    raises :class:`PrivacyFailed` with a ``failed`` record and the databases that may still be
    read.

    ``on_record`` is called with the ``pending`` record before the first change of a new
    preview, with the ``failed`` record when a later step fails, and with ``None`` when the
    first change itself failed (nothing was made: the pending record goes). An interrupt after
    the first change is raised as it is: ``on_interrupt`` is called before, with the databases
    that may still be read and why the ``failed`` record could not be written, when there is
    either. A record that cannot be written never hides who may read the preview."""
    started = time.monotonic()
    moment = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    previews = _check_options(options, target, moment)
    checked = _check_before_change(session, target, options, previews)
    expires = moment + options.ttl
    record = _new_record(target, options, moment, expires, checked.role)

    progress = _Progress()
    wrote_pending = False
    if on_record is not None and not checked.existing:
        # Written before the first change, so a run stopped half way (a CI job cancelled) still
        # leaves a record of what it was making. A reused preview keeps the record it has.
        on_record(record)
        wrote_pending = True
    try:
        _make(session, target, options, checked, expires, progress)
        still_open = _make_private_all(session, record, checked.reviewers, progress)
        granted, held_back, keeps_rows = _grant_reviewers(
            session, record, target, checked.closure, checked.reviewers, progress, still_open
        )
        calls, views, semantic, missing, warnings = _inventory(
            session, record, target, checked.closure
        )
    except BaseException as exc:  # noqa: BLE001 - what the preview carries is revoked again
        if not progress.changed:
            # The first CREATE failed, so nothing was made: the pending record goes and the
            # cause is raised as is. An interrupt there keeps it: the CREATE may have finished
            # on the server, and the record (or destroy, through the tags) finds what it left.
            if on_record is not None and wrote_pending and isinstance(exc, Exception):
                on_record(None)
            raise
        failed_record, not_private, interrupt = _undo(
            session, record, checked.reviewers, progress, exc
        )
        _stop(failed_record, exc, not_private, interrupt, on_record, on_interrupt)

    record = replace(
        record,
        privacy="done",
        reviewer_grants=tuple(granted),
        external_calls=tuple(calls),
        views_reading_source=tuple(views),
        semantic_views_reading_source=tuple(semantic),
        not_cloned=tuple(missing),
        seconds=round(time.monotonic() - started, 2),
        notes=(
            *(f"{_HELD_BACK}{name}" for name in held_back),
            *(f"{_KEEPS_ROWS}{name}" for name in keeps_rows),
        ),
    ).validate()
    warnings += (
        held_back_line(record)
        + kept_rows_line(record)
        + _closing_warnings(views)
        + semantic_views_line(record)
    )
    return CreateResult(record, warnings, progress.statements)


# --------------------------------------------------------------------------------------------
# Guard, destroy, sweep
# --------------------------------------------------------------------------------------------


def _tag_value(session: Session, home: Tuple[str, str], tag: str, database: str) -> Optional[str]:
    rows = session.query(
        f"SELECT SYSTEM$GET_TAG({lit('.'.join(home + (tag,)))}, {lit(database)}, 'database') AS VALUE"
    )
    value = rows[0].get("value") if rows else None
    return None if value is None else str(value)


def guard_failures(
    session: Session, target: Target, database: str, *, known_sources: Set[str]
) -> List[str]:
    """Which parts of the guard ``database`` fails, read live; empty when it may be dropped."""
    failed: List[str] = []
    parsed = pe.parse_preview_database_name(database)
    if parsed is None or parsed[0] not in target.databases:
        failed.append("its name is not <SOURCE>__PR_<number> for a source of this contract")
    if database in known_sources or database in target.databases:
        failed.append("it is a source database")
    if failed:
        return failed
    source, pr = parsed  # type: ignore[misc]
    if _tag_value(session, target.tag_home, PREVIEW_TAG, database) != "true":
        failed.append(f"it has no {PREVIEW_TAG} tag of true from {'.'.join(target.tag_home)}")
    if _tag_value(session, target.tag_home, PR_TAG, database) != str(pr):
        failed.append(f"its {PR_TAG} tag is not {pr}")
    if _tag_value(session, target.tag_home, SOURCE_TAG, database) != source:
        failed.append(f"its {SOURCE_TAG} tag is not {source}")
    rows = _exists(session, "DATABASES", database)
    if not rows:
        failed.append("it does not exist")
    elif "TRANSIENT" not in str(rows[0].get("options") or "").upper():
        failed.append("it is not TRANSIENT")
    return failed


#: Snowflake's error for a drop of a database whose tag carries a policy of another database.
_TAG_IN_USE = "391847"


def _drop_blocked(preview: str, why: str, then: str) -> PreviewRefusal:
    named = re.search(r"\bTag '([^']+)'", why)
    shown = f"its tag {named.group(1)}" if named else "one of its tags"
    return PreviewRefusal(
        "preview_drop_blocked",
        f"{preview} was not dropped: a masking policy of another database hangs on {shown}"
        + then.replace("<tag>", named.group(1) if named else f"<tag of {preview}>"),
    )


def _run_as_owner(statements: str) -> str:
    """What follows the tag's name when the running role cannot take the policy off."""
    return (
        ", and the running role cannot take it off. No role but the owner can read the preview now. "
        "As a role that owns the tag and holds APPLY MASKING POLICY on the account, run: "
        f"{statements}; then drop the preview again"
    )


_UNSET_BY_HAND = "ALTER TAG <tag> UNSET MASKING POLICY <policy>"


def _free_tags(session: Session, preview: str, why: str) -> None:
    """Take the masking policies of other databases off the tags of ``preview`` itself, so that it
    can be dropped (``why`` is Snowflake's refusal). Every grant on the database goes first and is
    read back: without the policy its tables show clear values, and no role but the owner reads
    anything there without USAGE. A grant that stays, or a read that does not show who owns the
    database and so may leave one out, keeps the policy on."""
    on = ("DATABASE", q(preview))
    left: List[str] = []
    for grant in _shown_grants(session, *on)[0]:
        try:
            session.execute(grant.revoke())
        except Exception:  # noqa: BLE001 - it counts as one that stays
            left.append(grant.revoke())
    still, unseen = _shown_grants(session, *on)
    left += [grant.revoke() for grant in still]
    if left or unseen:
        why_on = f"run {left[0]} first" if left else "run as the role that owns the preview"
        raise _drop_blocked(
            preview, why, f". It stays on, because a role may still read the preview: {why_on}"
        )
    tags = [
        (preview, str(r.get("schema_name")), str(r.get("name")))
        for r in session.query(f"SHOW TAGS IN DATABASE {q(preview)}")
        if str(r.get("database_name")) == preview
    ]
    unset = [
        f"ALTER TAG {_fqn(*tag)} UNSET MASKING POLICY {_fqn(*policy)}"
        for tag in sorted(tags)
        for policy in sorted(_policies_on_tag(session, tag))
        if policy[0] != preview
    ]
    refused = []
    for statement in unset:
        try:
            session.execute(statement)
        except Exception:  # noqa: BLE001 - told below, with the statement
            refused.append(statement)
    if refused or not unset:
        raise _drop_blocked(preview, why, _run_as_owner("; ".join(refused) or _UNSET_BY_HAND))


def drop_preview(
    session: Session, target: Target, database: str, *, known_sources: Set[str]
) -> str:
    """Check the guard, live, and drop ``database``. Returns the statement run. A drop that a
    policy on one of its tags stops is tried once more after :func:`_free_tags`, behind the guard
    again."""
    statement = f"DROP DATABASE {q(database)}"

    def drop() -> Optional[str]:
        """``None``, or Snowflake's refusal when a tag of the database stops the drop."""
        failed = guard_failures(session, target, database, known_sources=known_sources)
        if failed:
            raise PreviewRefusal(
                "preview_guard_refused",
                f"Refusing to drop {database}: {'; '.join(failed)}. fluid preview drops only the "
                "previews it made.",
            )
        try:
            session.execute(statement)
        except Exception as exc:  # noqa: BLE001 - every other error goes on as it is
            if _TAG_IN_USE not in str(exc):
                raise
            return str(exc)
        return None

    why = drop()
    if why is not None:
        _free_tags(session, database, why)
        why = drop()
        if why is not None:  # another one, which the running role does not see
            raise _drop_blocked(database, why, _run_as_owner(_UNSET_BY_HAND))
    return statement


@dataclass
class DestroyResult:
    dropped: List[str] = field(default_factory=list)
    absent: List[str] = field(default_factory=list)
    failed: Dict[str, str] = field(default_factory=dict)


def destroy(session: Session, target: Target, pr: int, *, known_sources: Set[str]) -> DestroyResult:
    """Drop every preview database of ``pr``, each after the guard; one that fails is reported
    and the others still go."""
    begin(session)
    result = DestroyResult()
    for database in target.databases:
        preview = pe.preview_database_name(database, pr)
        try:
            if not _exists(session, "DATABASES", preview):
                result.absent.append(preview)
                continue
            drop_preview(session, target, preview, known_sources=known_sources)
            result.dropped.append(preview)
        except PreviewRefusal as exc:
            result.failed[preview] = exc.message
        except Exception as exc:  # noqa: BLE001 - reported per database
            result.failed[preview] = str(exc)
    return result


@dataclass(frozen=True)
class Found:
    database: str
    pr: int
    expires_at: Optional[datetime]
    failures: Tuple[str, ...]


def find_previews(session: Session, target: Target, *, known_sources: Set[str]) -> List[Found]:
    """Every database named like a preview of a source of this contract, with its expiry and
    the guard parts it fails."""
    begin(session)
    out: List[Found] = []
    for database in target.databases:
        for row in session.query(f"SHOW DATABASES LIKE {lit(database + '__PR_%')}"):
            name = _plain(row.get("name"))
            parsed = pe.parse_preview_database_name(name)
            if parsed is None or parsed[0] != database:
                continue
            raw = _tag_value(session, target.tag_home, EXPIRES_TAG, name)
            try:
                expires = datetime.strptime(raw or "", "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                expires = None
            failures = tuple(guard_failures(session, target, name, known_sources=known_sources))
            out.append(Found(name, parsed[1], expires, failures))
    return sorted(out, key=lambda f: f.database)


def sweep(
    session: Session,
    target: Target,
    *,
    known_sources: Set[str],
    now: Optional[datetime] = None,
    dry_run: bool = False,
) -> Tuple[List[Found], DestroyResult]:
    """``(expired previews found, what was dropped)``. A preview with no readable expiry, or
    one that fails the guard, is listed and never dropped; one drop that fails does not stop
    the others."""
    moment = now or datetime.now(timezone.utc)
    expired = [
        f
        for f in find_previews(session, target, known_sources=known_sources)
        if f.expires_at is not None and f.expires_at <= moment
    ]
    result = DestroyResult()
    if dry_run:
        result.failed.update({f.database: "; ".join(f.failures) for f in expired if f.failures})
        return expired, result
    for found in expired:
        if found.failures:
            result.failed[found.database] = "; ".join(found.failures)
            continue
        try:
            drop_preview(session, target, found.database, known_sources=known_sources)
            result.dropped.append(found.database)
        except PreviewRefusal as exc:
            result.failed[found.database] = exc.message
        except Exception as exc:  # noqa: BLE001 - reported per database
            result.failed[found.database] = str(exc)
    return expired, result


def target_of_record(record: pe.PreviewRecord) -> Target:
    """The target a preview record names: its sources, schemas and tag home."""
    return Target(
        record.contract_id,
        tuple(SourceSchema(d.source, s, ()) for d in record.databases for s in d.schemas),
        record.tag_home,
    )


def document_of(result: CreateResult) -> Dict[str, Any]:
    """The JSON ``fluid preview create --json`` prints."""
    return {**result.record.to_document(), "warnings": list(result.warnings)}


def dumps(document: Mapping[str, Any]) -> str:
    return json.dumps(document, indent=2, sort_keys=True, default=str)
