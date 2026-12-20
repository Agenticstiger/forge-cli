# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify``: the live Snowflake table carries the governance the contract declares.

Four dimensions of the Snowflake verifier (``verify.verify_snowflake_table``), each present
only when the contract declares what it checks, read on the verify connection:

* ``grants``: ``accessPolicy.grants[]``, compiled for this expose the way
  ``fluid policy compile`` compiles them (``policy/compiler.py``, which maps each permission to
  its Snowflake privileges), each principal resolved to a Snowflake role through
  ``binding.principals`` or written ``role:<NAME>``. Every role must hold every privilege
  (``SHOW GRANTS ON TABLE``); a role that owns the table holds them all. A grant the contract
  does not declare is listed, not failed: the contract says who must have access, and a role
  the platform team grants is not drift in it.
* ``masking_policies``: every column ``policy.authz.columnRestrictions`` names carries an
  active masking policy, set on the column or through a tag. A ``deny`` or ``allow`` column may
  carry a projection policy instead (its readers may not see it at all); a ``mask`` column needs
  a masking policy, which shows the masked value.
* ``row_access_policy``: an expose with ``policy.authz.rowFilters`` carries an active row
  access policy.
* ``tags``: the attribution tags ``fluid apply`` sets on every object it creates
  (``attribution.keys.tags_for``, the call the emitter makes), with their values. The contract
  declares no tag, so this row is checked only on an expose that declares governance (one of
  the three above): a product that declares none is verified as it was before these rows
  existed. Not checked when the product owns no schema (apply then creates no tag), on a view
  apply does not create (one without a body, which its build, such as dbt, creates), or when
  the tags cannot be read.

A fifth row, ``covered_roles``, is a notice and never fails ``fluid verify``: for each role a
column restriction or row filter covers, ``IS_ROLE_IN_SESSION`` tells whether the identity
running verify holds it (directly, through the role hierarchy or as a secondary role). One that
does reads the masked values and the filtered rows, and so does a build or a table owner that
runs as it: what such a build writes downstream is masked or filtered too, and readers of the
new table get no exemption back. The row warns; it is not checked when a principal names no
role or the session cannot be read.

Policies are checked by kind and state (``INFORMATION_SCHEMA.POLICY_REFERENCES``), not by
name: the contract declares that a column is masked or a table filtered, not what the policy
is called. Reads follow terraform-provider-snowflake and SnowDDL, which read the same
``SHOW GRANTS ON``, ``POLICY_REFERENCES`` and ``TAG_REFERENCES`` to compare a declaration with
the account.

A missing grant, policy or tag is CRITICAL (``fluid verify --strict`` fails), with the
statement or the apply that restores it. A grant or policy dimension that could not be read is
an error, which fails ``fluid verify`` with or without ``--strict``: Snowflake shows a table's
policies only to a role that owns it or may apply policies, so an empty read by any other role
proves nothing. A tag read that fails leaves the row not checked: attribution tags are cost
keys, not access control. Errors name the Snowflake error number, never the server's message.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..policy.column_selection import (
    ColumnSelectionError,
    restriction_selections,
    selected_columns,
)

LOG = logging.getLogger("fluid.cli.verify.snowflake_governance")

#: The privileges the grants dimension compares. OWNERSHIP is read apart: it holds them all.
_COMPARED_PRIVILEGES = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES"})

#: Unicode categories no role name in a suggested statement may hold.
_NOT_IN_A_ROLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})

MASKING = "MASKING_POLICY"
PROJECTION = "PROJECTION_POLICY"
ROW_ACCESS = "ROW_ACCESS_POLICY"
ACTIVE = "ACTIVE"

Query = Callable[..., Any]


class GovernanceReadError(RuntimeError):
    """A governance read Snowflake refused. ``errno`` is its error number, if it had one."""

    def __init__(self, what: str, errno: Optional[int] = None) -> None:
        self.what = what
        self.errno = errno
        number = f" (Snowflake error {errno})" if errno else ""
        super().__init__(f"could not read {what}{number}")


class UnresolvedPrincipal(ValueError):
    """A contract principal with no Snowflake role."""


@dataclass
class _Policies:
    """The policy references of one table: ``(kind, name, status)`` per column, and the
    table's row access policies."""

    by_column: Dict[str, List[Tuple[str, str, str]]] = field(default_factory=dict)
    row_access: List[Tuple[str, str]] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.by_column and not self.row_access


def _norm_column(name: Any) -> str:
    from fluid_build.providers.snowflake.util.typefamily import normalize_snowflake_field_name

    return normalize_snowflake_field_name(str(name))


def _quoted(name: str) -> str:
    from fluid_build.providers._sql_safety import quote_identifier_for

    return quote_identifier_for("snowflake", name)


def _read(query: Query, what: str, sql: str, params: Optional[Sequence[Any]] = None) -> List[Any]:
    try:
        rows = query(sql, list(params)) if params is not None else query(sql)
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        errno = getattr(exc, "errno", None)
        raise GovernanceReadError(
            what, errno if isinstance(errno, int) and errno > 0 else None
        ) from None
    return list(rows or [])


# -- grants -----------------------------------------------------------------------------


def role_name(identity: Any) -> str:
    """The Snowflake role an identity names: ``ANALYST``, ``role:ANALYST`` or ``"Mixed"``.

    An unquoted name is upper case, as Snowflake stores it; a quoted one keeps its case.
    """
    text = str(identity or "").strip()
    if text.lower().startswith("role:"):
        text = text[len("role:") :].strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        inner = text[1:-1].replace('""', '"')
        # No control, format (a bidi override among them) or line separator character: a
        # quoted name holding one could make a suggested GRANT read as another role.
        if inner and not any(unicodedata.category(c) in _NOT_IN_A_ROLE for c in inner):
            return inner
    elif (
        text
        and all(c.isascii() and (c.isalnum() or c in "_$") for c in text)
        and (text[0].isalpha() or text[0] == "_")
    ):
        return text.upper()
    raise UnresolvedPrincipal(f"{identity!r} is not a Snowflake role name")


def _roles(principal: str, binding: Mapping[str, Any]) -> Tuple[str, ...]:
    """The Snowflake roles logical ``principal`` stands for on this binding."""
    from fluid_build.iac.principals import principal_map
    from fluid_build.providers._access_grants import logical_key

    mapping = principal_map(binding)
    if mapping is not None:
        identities = mapping.get(logical_key(principal))
        if identities is None:
            raise UnresolvedPrincipal(
                f"principal {principal!r} is not mapped in this binding's binding.principals"
            )
        return tuple(role_name(identity) for identity in identities)
    if str(principal).strip().lower().startswith("role:"):
        return (role_name(principal),)
    raise UnresolvedPrincipal(
        f"principal {principal!r} names no Snowflake role: map it in binding.principals "
        f"({{'{principal}': 'ANALYST'}}) or write it as role:<NAME>"
    )


def _apply_key(principal: str) -> str:
    """The key ``fluid apply`` resolves an ``accessPolicy`` principal by: as written when it
    says ``role:``, else its declared or inferred type and name (``analysts`` is
    ``group:analysts`` there), so verify looks the role up where apply found it."""
    from fluid_build.iac.access import normalize_access_grants
    from fluid_build.iac.principals import grant_key

    if str(principal).strip().lower().startswith("role:"):
        return principal
    grants = normalize_access_grants(
        {"accessPolicy": {"grants": [{"principal": principal, "permissions": ["read"]}]}}
    )
    return grant_key(grants[0]) if grants else principal


def _declared_privileges(
    contract: Mapping[str, Any], expose: Mapping[str, Any]
) -> List[Tuple[str, str, List[str]]]:
    """``(principal as written, key apply resolves it by, privileges)`` for each grant on
    ``expose``: ``accessPolicy`` as ``fluid policy compile`` compiles it, then the expose's
    ``policy.authz.readers`` (read) and ``writers`` (write)."""
    from fluid_build.iac.column_access import authz_principals
    from fluid_build.iac.providers.snowflake_governance import AUTHZ_GRANTS
    from fluid_build.policy.compiler import compile_policy, snowflake_table_privileges

    bindings, _warnings = compile_policy({**contract, "exposes": [expose]})
    named = [
        (str(binding.get("principal") or ""), list(binding.get("grants") or []))
        for binding in bindings
        if binding.get("provider") == "snowflake"
    ]
    out = [(principal, _apply_key(principal), privileges) for principal, privileges in named]
    for key, permission in AUTHZ_GRANTS:
        for principal in authz_principals(expose, key):
            out.append((principal, principal, snowflake_table_privileges([permission])))
    return out


def expected_grants(
    contract: Mapping[str, Any], expose: Mapping[str, Any]
) -> List[Tuple[str, str, str]]:
    """``(principal, role, privilege)`` for every grant ``fluid apply`` makes on ``expose``
    (:func:`_declared_privileges`): on its table, or ``SELECT`` only on a view or an Iceberg
    table, as apply grants them. Raises :class:`UnresolvedPrincipal`, and
    :class:`~fluid_build.policy.compiler.SnowflakePermissionError` for a grant apply refuses."""
    from fluid_build.iac.providers.snowflake_governance import grants_select_only

    binding = expose.get("binding") or {}
    select_only = grants_select_only(binding)
    expected: List[Tuple[str, str, str]] = []
    for principal, key, privileges in _declared_privileges(contract, expose):
        for role in _roles(key, binding):
            for privilege in privileges:
                row = (principal, role, str(privilege).upper())
                if (select_only and row[2] != "SELECT") or row in expected:
                    continue
                expected.append(row)
    return expected


def _grants_dimension(
    query: Query, qualified: str, relation: str, expected: List[Tuple[str, str, str]]
) -> Dict[str, Any]:
    rows = _read(query, "the grants on the table", f"SHOW GRANTS ON {relation} {qualified}")
    held: Set[Tuple[str, str]] = set()
    owners: Set[str] = set()
    for row in rows:
        if len(row) < 6 or str(row[4]).upper() != "ROLE":
            continue
        privilege, grantee = str(row[1]).upper(), str(row[5])
        if privilege == "OWNERSHIP":
            owners.add(grantee)
        held.add((grantee, privilege))
    findings = [
        {
            "message": f"role {role} does not hold {privilege} (granted to {principal})",
            "action": f"GRANT {privilege} ON {relation} {qualified} TO ROLE {_quoted(role)}",
        }
        for principal, role, privilege in expected
        if role not in owners and (role, privilege) not in held
    ]
    wanted = {(role, privilege) for _principal, role, privilege in expected}
    extra = sorted(
        f"{grantee} {privilege}"
        for grantee, privilege in held
        if privilege in _COMPARED_PRIVILEGES and grantee not in owners
        if (grantee, privilege) not in wanted
    )
    # The other grantees are counted, not named: the report goes to CI logs.
    dimension: Dict[str, Any] = {
        "expected": [f"{role} {privilege}" for _p, role, privilege in expected],
        "not_in_contract": len(extra),
    }
    if findings:
        dimension.update(
            status="fail",
            message=f"{len(findings)} grant(s) the contract declares are not on the table",
            findings=findings,
            fix="As the table's owner, run each GRANT below",
        )
    else:
        note = (
            f"; {len(extra)} other grant(s) on the table are not in the contract" if extra else ""
        )
        dimension.update(
            status="pass",
            message=f"every role the contract grants holds its privileges ({len(wanted)}){note}",
        )
    return dimension


# -- policies -----------------------------------------------------------------------------


def _policies(query: Query, database: str, qualified: str, domain: str) -> _Policies:
    from fluid_build.providers._sql_safety import validate_ident

    rows = _read(
        query,
        "the table's policy references",
        "SELECT POLICY_KIND, POLICY_NAME, REF_COLUMN_NAME, POLICY_STATUS FROM TABLE("
        f'"{validate_ident(database)}".INFORMATION_SCHEMA.POLICY_REFERENCES('
        "REF_ENTITY_NAME => %s, REF_ENTITY_DOMAIN => %s))",
        [qualified, domain],
    )
    found = _Policies()
    for kind, name, column, status in (tuple(r)[:4] for r in rows):
        kind, status = str(kind or "").upper(), str(status or "").upper()
        if kind == ROW_ACCESS:
            found.row_access.append((str(name), status))
        elif column:
            found.by_column.setdefault(_norm_column(column), []).append((kind, str(name), status))
    return found


def _owner_in_session(query: Query, qualified: str, relation: str) -> bool:
    """Whether this session holds the role that owns the table, so Snowflake shows it every
    policy on the table."""
    rows = _read(query, "the grants on the table", f"SHOW GRANTS ON {relation} {qualified}")
    owners = [str(r[5]) for r in rows if len(r) >= 6 and str(r[1]).upper() == "OWNERSHIP"]
    for owner in owners:
        # Snowflake reads the argument as an identifier: quoted, a stored mixed-case name matches.
        answer = _read(
            query, "the session's roles", "SELECT IS_ROLE_IN_SESSION(%s)", [_quoted(owner)]
        )
        if answer and answer[0] and answer[0][0] is True:
            return True
    return False


def _authz_list(expose: Mapping[str, Any], key: str) -> List[Mapping[str, Any]]:
    """``policy.authz.<key>``'s entries that are mappings. A malformed block (which the schema
    refuses) declares nothing here rather than ending the verify run."""
    policy = expose.get("policy")
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    entries = authz.get(key) if isinstance(authz, Mapping) else None
    return [e for e in entries if isinstance(e, Mapping)] if isinstance(entries, list) else []


def _restricted_columns(expose: Mapping[str, Any]) -> Dict[str, Tuple[str, Set[str]]]:
    """``{normalized column: (contract name, access kinds)}`` for the restricted columns, a
    restriction that selects its columns by tag included. Raises
    :class:`~fluid_build.policy.column_selection.ColumnSelectionError` for a restriction whose
    columns cannot be told."""
    out: Dict[str, Tuple[str, Set[str]]] = {}
    for restriction, columns in restriction_selections(expose):
        access = str(restriction.get("access") or "deny")
        for column in columns:
            name, kinds = out.setdefault(_norm_column(column), (str(column), set()))
            kinds.add(access)
    return out


def _masking_dimension(
    policies: _Policies, restricted: Dict[str, Tuple[str, Set[str]]], relation: str, qualified: str
) -> Dict[str, Any]:
    findings = []
    for key, (column, kinds) in sorted(restricted.items()):
        allowed = {MASKING} if "mask" in kinds else {MASKING, PROJECTION}
        attached = [p for p in policies.by_column.get(key, []) if p[0] in allowed]
        wanted = "a masking policy" if allowed == {MASKING} else "a masking or projection policy"
        if not attached:
            findings.append(
                {
                    "message": f"column {column} carries no {wanted.split(' ', 1)[1]} "
                    f"(columnRestrictions: {', '.join(sorted(kinds))})",
                    "action": f"ALTER {relation} {qualified} MODIFY COLUMN {_quoted(key)} "
                    "SET MASKING POLICY <policy>",
                }
            )
            continue
        for kind, name, status in attached:
            if status != ACTIVE:
                findings.append(
                    {
                        "message": f"column {column}: {kind.lower().replace('_', ' ')} {name} "
                        f"is not in force ({status or 'no status'})",
                        "action": "Leave one masking policy on the column, set directly or "
                        "through one tag",
                    }
                )
    if findings:
        return {
            "status": "fail",
            "message": f"{len(findings)} restricted column(s) are readable as written",
            "findings": findings,
            "fix": "As the table's owner, attach a masking policy to each column below (a "
            "projection policy where it is allowed)",
        }
    return {
        "status": "pass",
        "message": f"every restricted column carries an active policy ({len(restricted)})",
    }


def _row_access_dimension(policies: _Policies, filters: int) -> Dict[str, Any]:
    active = [name for name, status in policies.row_access if status == ACTIVE]
    if active:
        return {
            "status": "pass",
            "message": f"row access policy {active[0]} is in force for {filters} row filter(s)",
        }
    shown = ", ".join(f"{n} ({s or 'no status'})" for n, s in policies.row_access)
    return {
        "status": "fail",
        "message": "the table has no row access policy in force" + (f": {shown}" if shown else ""),
        "findings": [
            {
                "message": f"policy.authz.rowFilters declares {filters} filter(s), and every "
                "reader reads every row"
            }
        ],
        "fix": "As the table's owner, add a row access policy (ALTER TABLE ... ADD ROW ACCESS "
        "POLICY <policy> ON (<columns>))",
    }


# -- covered roles ------------------------------------------------------------------------


def covered_entries(expose: Mapping[str, Any]) -> List[Tuple[str, str, Tuple[str, ...]]]:
    """``(key, what, roles)`` for each column restriction and row filter of ``expose``: the
    ``policy.authz`` key, what it restricts (``column EMAIL``, ``columns A, B``, or
    ``policy.authz.rowFilters[0]``) and the Snowflake roles it covers. Raises
    :class:`UnresolvedPrincipal` for a principal that names no role."""
    binding = expose.get("binding")
    binding = binding if isinstance(binding, Mapping) else {}
    entries: List[Tuple[str, str, Tuple[str, ...]]] = []
    policy = expose.get("policy")
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    for key in ("columnRestrictions", "rowFilters"):
        declared = authz.get(key) if isinstance(authz, Mapping) else None
        # Numbered as the contract numbers them, entries that are no mapping included.
        for index, entry in enumerate(declared if isinstance(declared, list) else []):
            if not isinstance(entry, Mapping):
                continue
            principal = entry.get("principal")
            if not principal:
                continue
            columns: Tuple[str, ...] = ()
            if key == "columnRestrictions":
                try:
                    columns = selected_columns(expose, entry)
                except ColumnSelectionError:  # the roles it covers are still named
                    columns = ()
            if columns:
                named = ", ".join(str(column) for column in columns)
                what = f"{'column' if len(columns) == 1 else 'columns'} {named}"
            else:
                what = f"policy.authz.{key}[{index}]"
            entries.append((key, what, _roles(str(principal), binding)))
    return entries


def _covered_roles(expose: Mapping[str, Any]) -> Dict[str, Set[str]]:
    """``{role: the policy.authz keys that cover it}`` for the expose's masks and filters."""
    covered: Dict[str, Set[str]] = {}
    for key, _what, roles in covered_entries(expose):
        for role in roles:
            covered.setdefault(role, set()).add(key)
    return covered


def holds_role(query: Query, role: str) -> bool:
    """Whether the session ``query`` reads with holds ``role``: as its primary or a secondary
    role, or through the role hierarchy. Raises :class:`GovernanceReadError` when it cannot
    be read."""
    answer = _read(query, "the session's roles", "SELECT IS_ROLE_IN_SESSION(%s)", [_quoted(role)])
    return bool(answer and answer[0] and answer[0][0] is True)


def _covered_roles_dimension(query: Query, expose: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Whether this session holds a role the expose's masks or row filters cover: a warning,
    since a build that runs as such an identity reads, and writes on, what the policies hide."""
    covered = _covered_roles(expose)
    if not covered:
        return None
    held = [role for role in sorted(covered) if holds_role(query, role)]
    if not held:
        return {
            "status": "pass",
            "message": f"this session holds none of the {len(covered)} role(s) the masks and "
            "row filters cover",
        }
    shown = ", ".join(f"{role} ({', '.join(sorted(covered[role]))})" for role in held)
    return {
        "status": "warn",
        "message": f"this session holds {shown}, which the masks or row filters cover: it reads "
        "masked values and filtered rows, and a build or table owner that runs as this "
        "identity writes them downstream that way",
        "warnings": [
            "Run builds and own tables as a role that no column restriction or row filter "
            "covers, and grant the covered roles only to the readers the policies are for"
        ],
    }


# -- tags ---------------------------------------------------------------------------------


def _product_owns_a_schema(contract: Mapping[str, Any]) -> bool:
    """Whether ``fluid apply`` creates a schema for the product: the attribution tags live in
    the first schema it creates, and a product that only uses shared schemas gets none."""
    from fluid_build.iac.packaging import ContainerDecision, resolve_packaging
    from fluid_build.iac.provider_match import is_cloud

    resolution = resolve_packaging(contract)
    if resolution.is_legacy:
        return True
    for expose in contract.get("exposes") or []:
        if not isinstance(expose, Mapping):
            continue
        if not is_cloud(expose.get("binding") or {}, "snowflake"):
            continue
        expose_id = expose.get("exposeId") or expose.get("id")
        decision = resolution.decision_for("schema", expose_id if expose_id else None)
        if decision is not ContainerDecision.REFERENCED:
            return True
    return False


def _declares_governance(contract: Mapping[str, Any], expose: Mapping[str, Any]) -> bool:
    """Whether ``expose`` declares a grant, a masking rule, a row filter or a tag (a label, a
    classification and the like). A grant whose principal cannot be resolved is still a
    declaration (the grants row reports it)."""
    try:
        restricts = bool(_restricted_columns(expose))
    except ColumnSelectionError:  # a restriction is declared, whatever it covers
        restricts = True
    if restricts or _authz_list(expose, "rowFilters"):
        return True
    from fluid_build.iac.providers.snowflake_tags import declares_tags

    if declares_tags(contract, expose):  # a label, a classification or the like
        return True
    try:
        return bool(expected_grants(contract, expose))
    except Exception:  # noqa: BLE001 - a grant that cannot be compiled was still declared
        return True


def _apply_creates(expose: Mapping[str, Any]) -> bool:
    """Whether ``fluid apply`` creates the expose's object, and so tags it: every table, and a
    view whose binding carries its body. A view without one is its build's (a dbt model), which
    the emitter leaves alone (``iac/providers/snowflake.py``)."""
    binding = expose.get("binding") or {}
    if not isinstance(binding, Mapping):
        return True
    from fluid_build.iac.providers.snowflake_platform import (
        is_snowflake_cataloged,
        is_snowflake_iceberg,
    )

    if is_snowflake_iceberg(binding):
        # A Glue or REST Iceberg table is the build's, created through the catalog-linked database.
        return is_snowflake_cataloged(binding)
    if binding.get("format") != "snowflake_view":
        return True
    from fluid_build.iac.providers.snowflake import _expose_view_statement

    location = binding.get("location") or {}
    return isinstance(location, Mapping) and _expose_view_statement(location) is not None


def _column_tag_findings(
    query: Query, database: str, qualified: str, expected: Mapping[str, Mapping[str, str]]
) -> List[Dict[str, str]]:
    """What the table's columns lack of ``expected`` (``{column: {TAG: value}}``), read from
    ``TAG_REFERENCES_ALL_COLUMNS``. The column name is compared as written, the tag name
    upper-cased. A column also reads the tags its table, schema and database set (inherited,
    ``LEVEL`` other than ``COLUMN``): apply sets each tag on the column itself, so only those
    count."""
    from fluid_build.iac.providers.snowflake_tags import shown_name
    from fluid_build.providers._sql_safety import validate_ident

    rows = _read(
        query,
        "the columns' tags",
        "SELECT COLUMN_NAME, TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("
        f'"{validate_ident(database)}".INFORMATION_SCHEMA.TAG_REFERENCES_ALL_COLUMNS(%s, %s))',
        [qualified, "table"],
    )
    live: Dict[str, Dict[str, str]] = {}
    for column, name, value, level in (tuple(r)[:4] for r in rows):
        if str(level or "").upper() != "COLUMN":
            continue
        live.setdefault(str(column or ""), {})[str(name or "").upper()] = (
            "" if value is None else str(value)
        )
    findings = []
    for column, tags in expected.items():
        shown = shown_name(column)
        for name, value in sorted(tags.items()):
            got = live.get(column, {}).get(name.upper())
            if got is None:
                findings.append(
                    {
                        "message": f"column {shown}: tag {name} is not on the column (expected {value!r})"
                    }
                )
            elif got != value:
                findings.append(
                    {
                        "message": f"column {shown}: tag {name} is {got!r}, the contract gives {value!r}"
                    }
                )
    return findings


def _table_tag_findings(
    query: Query, database: str, qualified: str, expected: Mapping[str, str]
) -> List[Dict[str, Any]]:
    """The tags the table lacks or carries with another value than the contract gives."""
    from fluid_build.providers._sql_safety import validate_ident

    rows = _read(
        query,
        "the table's tags",
        "SELECT TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("
        f'"{validate_ident(database)}".INFORMATION_SCHEMA.TAG_REFERENCES(%s, %s))',
        [qualified, "table"],
    )
    live: Dict[str, str] = {}
    for name, value, level in (tuple(r)[:3] for r in rows):
        key = str(name or "").upper()
        # A tag set on the table wins over one it inherits from its schema or database.
        if key not in live or str(level or "").upper() == "TABLE":
            live[key] = "" if value is None else str(value)
    findings: List[Dict[str, Any]] = []
    for name, value in sorted(expected.items()):
        got = live.get(name.upper())
        if got is None:
            findings.append({"message": f"tag {name} is not on the table (expected {value!r})"})
        elif got != value:
            findings.append({"message": f"tag {name} is {got!r}, the contract gives {value!r}"})
    return findings


def _with_column_tag_findings(
    query: Query,
    database: str,
    qualified: str,
    columns: Optional[Mapping[str, Mapping[str, str]]],
    findings: List[Dict[str, Any]],
) -> str:
    """Add the columns' tag findings to ``findings``; the note to show when they could not be
    read (``""`` when they were, or there are none to read)."""
    if not columns:
        return ""
    try:
        findings.extend(_column_tag_findings(query, database, qualified, columns))
    except GovernanceReadError as exc:
        if not findings:
            raise  # nothing else to report: the row is skipped as not checked
        return f"the columns' tags were not read ({exc})"
    return ""


def _tags_result(
    findings: List[Dict[str, Any]],
    unread: str,
    expected: Mapping[str, str],
    columns: Optional[Mapping[str, Mapping[str, str]]],
) -> Dict[str, Any]:
    if findings:
        message = f"{len(findings)} tag(s) are missing or differ"
        if unread:
            message += "; the columns' tags were not read"
            findings.append({"message": unread})
        return {
            "status": "fail",
            "message": message,
            "findings": findings,
            "fix": "Run fluid apply after the last build (its default mode runs none), or have "
            "the build replace the table with COPY TAGS: a CREATE OR REPLACE (a dbt table) "
            "drops the tags apply set",
        }
    if columns:
        count = sum(len(tags) for tags in columns.values())
        return {
            "status": "pass",
            "message": f"the table carries every tag ({len(expected)}) and its columns carry "
            f"every column tag ({count})",
        }
    return {"status": "pass", "message": f"the table carries every tag ({len(expected)})"}


def _tags_dimension(
    query: Query,
    database: str,
    qualified: str,
    expected: Mapping[str, str],
    columns: Optional[Mapping[str, Mapping[str, str]]] = None,
) -> Dict[str, Any]:
    findings = _table_tag_findings(query, database, qualified, expected)
    unread = _with_column_tag_findings(query, database, qualified, columns, findings)
    return _tags_result(findings, unread, expected, columns)


def _attribution_tags(
    query: Query,
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    database: str,
    qualified: str,
) -> Optional[Dict[str, Any]]:
    """The ``tags`` row of an expose that declares governance: every tag apply sets on the
    expose's table or view, and on the columns of a table (``iac/providers/snowflake_tags.py``).
    ``None`` when apply sets no tag (the product owns no schema), skipped on a relation apply
    does not create: a view without a body, or an Iceberg table in a Glue or REST catalog (its
    build creates both)."""
    from fluid_build.iac.providers.snowflake_platform import is_snowflake_iceberg
    from fluid_build.iac.providers.snowflake_tags import expose_column_tags, expose_tags

    expected = expose_tags(contract, expose)
    if not expected or not _product_owns_a_schema(contract):
        return None
    if not _apply_creates(expose):
        what = (
            "this Iceberg table (its build creates it through the catalog-linked database)"
            if is_snowflake_iceberg(expose.get("binding") or {})
            else "this view (its build does)"
        )
        return {
            "status": "skip",
            "message": f"fluid apply does not create {what}, so it sets no tag on it",
        }
    # A view, and a table apply does not write, have no column tags to expect.
    columns = expose_column_tags(contract, expose)
    return _tags_dimension(query, database, qualified, expected, columns)


# -- the dimensions -----------------------------------------------------------------------


def _not_checked_on_failure(
    check: Callable[[], Optional[Dict[str, Any]]],
    shown: Tuple[type, ...] = (GovernanceReadError,),
) -> Optional[Dict[str, Any]]:
    """Run a row that never fails ``fluid verify`` on its own (attribution tags are cost keys,
    the covered-role row a notice): a failure leaves it not checked, with the message of an
    exception in ``shown`` (which carry no server text) and the class of any other."""
    try:
        return check()
    except shown as exc:
        return {"status": "skip", "message": f"not checked: {exc}"}
    except Exception as exc:  # noqa: BLE001 - such a row never fails verify on its own
        return {"status": "skip", "message": f"not checked: {type(exc).__name__}"}


def governance_dimensions(
    query: Query,
    *,
    expose: Mapping[str, Any],
    contract: Mapping[str, Any],
    database: str,
    qualified: str,
    relation: str = "TABLE",
) -> Dict[str, Dict[str, Any]]:
    """The ``grants``, ``masking_policies``, ``row_access_policy`` and ``tags`` dimensions
    ``expose`` declares, read with ``query`` (the verify connection's ``execute``). ``qualified``
    is the table's quoted, validated name; ``relation`` is ``TABLE`` or ``VIEW``.

    Never raises for a Snowflake refusal or a declaration that cannot be resolved: the reason
    is the dimension (``status: error``).
    """
    from fluid_build.policy.compiler import SnowflakePermissionError

    dimensions: Dict[str, Dict[str, Any]] = {}
    domain = "view" if relation == "VIEW" else "table"

    def attempt(name: str, check: Callable[[], Optional[Dict[str, Any]]]) -> None:
        try:
            dimension = check()
        except (GovernanceReadError, UnresolvedPrincipal, SnowflakePermissionError) as exc:
            dimension = {"status": "error", "message": f"{name}: {exc}"}
        except Exception as exc:  # noqa: BLE001 - every failure is a result, never a traceback
            dimension = {"status": "error", "message": f"{name}: {type(exc).__name__}"}
        if dimension is not None:
            dimensions[name] = dimension

    def grants() -> Optional[Dict[str, Any]]:
        expected = expected_grants(contract, expose)
        return _grants_dimension(query, qualified, relation, expected) if expected else None

    filters = len(_authz_list(expose, "rowFilters"))
    policies: Dict[str, _Policies] = {}

    def read_policies() -> _Policies:
        if "found" not in policies:
            found = _policies(query, database, qualified, domain)
            if found.empty and not _owner_in_session(query, qualified, relation):
                raise GovernanceReadError(
                    "the table's policies as a role that owns it: Snowflake shows them only to "
                    "the owner or a role with APPLY MASKING POLICY and APPLY ROW ACCESS POLICY"
                )
            policies["found"] = found
        return policies["found"]

    def masking() -> Optional[Dict[str, Any]]:
        try:
            restricted = _restricted_columns(expose)
        except ColumnSelectionError as exc:
            # Which columns must carry a policy cannot be told: never a pass.
            return {
                "status": "fail",
                "message": f"masking_policies: policy.authz.{exc.reason}",
                "fix": exc.fix,
            }
        if not restricted:
            return None
        return _masking_dimension(read_policies(), restricted, relation, qualified)

    def row_access() -> Optional[Dict[str, Any]]:
        return _row_access_dimension(read_policies(), filters) if filters else None

    def tags() -> Optional[Dict[str, Any]]:
        if not _declares_governance(contract, expose):
            return None
        return _not_checked_on_failure(
            lambda: _attribution_tags(query, contract, expose, database, qualified)
        )

    def covered_roles() -> Optional[Dict[str, Any]]:
        return _not_checked_on_failure(
            lambda: _covered_roles_dimension(query, expose),
            shown=(GovernanceReadError, UnresolvedPrincipal),
        )

    attempt("grants", grants)
    attempt("masking_policies", masking)
    attempt("row_access_policy", row_access)
    attempt("tags", tags)
    attempt("covered_roles", covered_roles)
    for name, dimension in dimensions.items():
        LOG.info("verify_snowflake_governance dimension=%s status=%s", name, dimension["status"])
    return dimensions


def governance_problems(dimensions: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(message, fix)`` for every failed governance dimension."""
    return [
        (str(d.get("message")), str(d.get("fix") or "Run fluid apply"))
        for name, d in dimensions.items()
        if name in GOVERNANCE_DIMENSIONS and d.get("status") == "fail"
    ]


def governance_errors(dimensions: Mapping[str, Any]) -> List[str]:
    """The message of every governance dimension that could not be checked."""
    return [
        str(d.get("message"))
        for name, d in dimensions.items()
        if name in GOVERNANCE_DIMENSIONS and d.get("status") == "error"
    ]


def with_governance_severity(
    severity: Dict[str, Any], dimensions: Mapping[str, Any]
) -> Dict[str, Any]:
    """``severity`` raised to CRITICAL with each failed governance dimension's reason."""
    from fluid_build.cli._verify_dimensions import critical_severity

    return critical_severity(severity, governance_problems(dimensions))


def for_expose(
    query: Query,
    expose: Optional[Mapping[str, Any]],
    contract: Optional[Mapping[str, Any]],
    database: str,
    qualified: str,
) -> Dict[str, Dict[str, Any]]:
    """:func:`governance_dimensions` for an expose with a binding; ``{}`` without one (a
    caller that verifies the table's shape only)."""
    binding = (expose or {}).get("binding")
    if not expose or not isinstance(binding, Mapping):
        return {}
    relation = "VIEW" if str(binding.get("format") or "") == "snowflake_view" else "TABLE"
    return governance_dimensions(
        query,
        expose=expose,
        contract=contract or {},
        database=database,
        qualified=qualified,
        relation=relation,
    )


def merge_into(result: Dict[str, Any], dimensions: Mapping[str, Dict[str, Any]]) -> None:
    """Add ``dimensions`` to a verify ``result``: a failed one makes it a CRITICAL mismatch,
    and one that could not be read makes it an error (a declared grant or policy that could
    not be read is unproven, not passed)."""
    if not dimensions:
        return
    result["dimensions"].update(dimensions)
    result["severity"] = with_governance_severity(result["severity"], dimensions)
    if any(d.get("status") == "fail" for d in dimensions.values()):
        result["status"] = "mismatch"
    unchecked = governance_errors(dimensions)
    if unchecked:
        result["status"] = "error"
        result["error"] = "; ".join(unchecked)


#: The dimensions this module adds, in the order verify shows them.
GOVERNANCE_DIMENSIONS = ("grants", "masking_policies", "row_access_policy", "tags")


__all__ = [
    "GOVERNANCE_DIMENSIONS",
    "GovernanceReadError",
    "UnresolvedPrincipal",
    "expected_grants",
    "for_expose",
    "governance_dimensions",
    "governance_errors",
    "governance_problems",
    "covered_entries",
    "holds_role",
    "merge_into",
    "role_name",
    "with_governance_severity",
]
