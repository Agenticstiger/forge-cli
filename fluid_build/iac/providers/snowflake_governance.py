# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake access governance: grants, column masks and row filters from the portable contract.

Three parts of a contract's access intent reach Snowflake here, each as OpenTofu resources the
provider owns, so a later ``fluid apply`` finds nothing to do and removes what the contract no
longer declares:

* ``accessPolicy.grants[]`` and the expose's ``policy.authz.readers`` and ``writers``: a
  ``snowflake_grant_privileges_to_account_role`` per role on the expose's table or view, with
  the privileges ``fluid policy compile`` gives its permissions
  (:func:`~fluid_build.policy.compiler.snowflake_table_privileges`; a reader reads, a writer
  writes), and ``USAGE`` on the database and schema this module creates, which a role needs to
  reach the table at all. A container the product only references belongs to the platform
  team: its ``USAGE`` is theirs.
* ``policy.authz.columnRestrictions[]``: a masking policy per restricted column, applied
  through ``snowflake_table_column_masking_policy_application``. ``deny`` shows the column as
  NULL; ``mask`` shows it masked (``last_four``, ``first_four`` or ``nullify``). ``allow``
  is refused: a policy names the roles it covers, never the ones it does not know. A
  restriction that selects its columns by tag (``tag: pii``) covers the expose's columns whose
  ``tags`` hold the word, each with its own column policy as if listed; the policy is not
  attached to the Snowflake tag, which every expose of the product shares and which would also
  cover a column the tag reaches outside this expose.
* ``policy.authz.rowFilters[]``: one row access policy per table, attached through the table's
  ``row_access_policy`` block. A reader no filter names reads every row, and a role that is
  in several filtered principals reads the union of their predicates.

The rules are the ones the other clouds follow (:mod:`fluid_build.iac.column_access`,
:mod:`fluid_build.iac.row_access`, and Databricks' column masks and row filter in
``databricks_access``): a restriction names the roles it covers and touches no other, so the
role that owns the table and the build that writes it keep reading what they wrote (unless
they hold a covered role), and a restriction never grants access.

Every role a grant, mask or row filter names must exist: the module reads it with
``data.snowflake_account_roles`` (:func:`role_checks`), and the plan fails, before any change,
when ``SHOW ROLES`` does not return that exact name. A grant to a missing role would fail half
way through an apply, and a mask or filter naming one would cover nobody, so the column or the
rows would stay readable to the readers the contract meant to restrict.

Principals are logical and resolve to roles through ``binding.principals``; a binding with none
takes a principal written ``role:<NAME>`` as that role (:func:`~fluid_build.iac.principals.resolve_principal`), the reading
``fluid verify`` uses to check the result. Membership is ``IS_ROLE_IN_SESSION``: a role that
holds a covered role through the role hierarchy, and is active in the session, is covered too.

A predicate is contract text that becomes a policy body, so it is parsed (sqlglot, Snowflake
dialect), checked against the allowlist of ``databricks_access.render_predicate``, which this
module shares, and written back from the tree with each column replaced by the policy's
argument, never spliced.

Refused, never emitted as written: a customer-managed key on a binding (``binding.encryption``;
Snowflake keys are an account setting, Tri-Secret Secure on Business Critical or higher), a
declared ``policy.privacy.masking`` (nothing applies it on Snowflake), a restriction or filter on
a view or an Iceberg table, and a grant Snowflake would apply wider than written or not at all:
one with ``conditions`` (a Snowflake grant has none), one whose permissions name no table
privilege (``admin``, ``manage``, ``create``, an unknown word, or none), and one scoped to an
expose the contract does not have.
"""

from __future__ import annotations

import hashlib
import json
import platform as py_platform
import re
import struct
import unicodedata
import zlib
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Collection,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from ...policy.compiler import SnowflakePermissionError, snowflake_table_privileges
from ...providers._access_grants import read_grant_scope
from ..access import expose_id_of, grants_covering, normalize_access_grants
from ..base import UnsupportedBindingError
from ..column_access import ALLOW, DENY, MASK, MASK_RULES, authz_principals, restrictions_for
from ..masking_gate import declared_masking_columns
from ..naming import safe_ident, tofu_ref, unique_ident
from ..principals import SNOWFLAKE, grant_key, principal_map, resolve_principal
from ..provider_match import is_cloud
from ..row_access import row_filters_for
from .databricks_access import MASK_STRICTNESS, render_predicate
from .snowflake_bindings import snowflake_column_name

#: Text a mask leaves in front of (or after) the last (or first) four characters.
_MASK_TEXT = "XXXXX"

#: The argument every masking policy takes, and the prefix of a row access policy's. Written
#: upper case: Snowflake stores an unquoted name upper case, so the body finds it either way.
_VALUE_ARG = "VAL"
_COLUMN_ARG = "COL_"

#: Policy names this module creates start with these, so a policy a person made is never one of
#: ours.
MASK_PREFIX = "FLUID_MASK_"
ROW_FILTER_PREFIX = "FLUID_RF_"

_STRING_TYPES = ("VARCHAR", "STRING", "TEXT", "CHAR", "CHARACTER", "NVARCHAR")

#: The order Snowflake lists a grant's privileges in: changes first, then the read.
_PRIVILEGE_ORDER = ("INSERT", "UPDATE", "DELETE", "SELECT")


def _refusal(kind: str, message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(f"snowflake-{kind}", message, tuple(remediation))


# ── results ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GrantSpec:
    """The privileges one role holds on one table or view."""

    role: str
    privileges: Tuple[str, ...]


@dataclass(frozen=True)
class MaskSpec:
    """A masking policy and the column it protects."""

    column: str
    policy: str
    column_type: str
    body: str
    #: The roles the policy covers.
    roles: Tuple[str, ...] = ()


@dataclass(frozen=True)
class RowPolicySpec:
    """A row access policy: its arguments (name, type) and the table columns they bind to."""

    policy: str
    arguments: Tuple[Tuple[str, str], ...]
    columns: Tuple[str, ...]
    body: str
    #: The roles a filter names.
    roles: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ExposeGovernance:
    grants: Tuple[GrantSpec, ...] = ()
    masks: Tuple[MaskSpec, ...] = ()
    row_policy: Optional[RowPolicySpec] = None

    @property
    def empty(self) -> bool:
        return not (self.grants or self.masks or self.row_policy)

    @property
    def roles(self) -> Tuple[str, ...]:
        """Every role a grant, mask or row filter of the expose names."""
        named = {grant.role for grant in self.grants}
        for mask in self.masks:
            named.update(mask.roles)
        if self.row_policy is not None:
            named.update(self.row_policy.roles)
        return tuple(sorted(named))


# ── names and SQL text ─────────────────────────────────────────────────


def _literal(text: str) -> str:
    """A Snowflake string literal: backslash and quote are the two characters it escapes."""
    return "'" + text.replace("\\", "\\\\").replace("'", "''") + "'"


def _member(role: str) -> str:
    """Whether the session holds ``role``. Snowflake reads the argument as an identifier, so the
    role is quoted: it keeps the stored case, as the grant to the role does. Unquoted, a role
    named ``Analysts`` is looked up as ``ANALYSTS``, never found, and the policy covers nobody."""
    return f"IS_ROLE_IN_SESSION({_literal(chr(34) + role + chr(34))})"


def _any_member(roles: Sequence[str]) -> str:
    return "(" + " OR ".join(sorted({_member(role) for role in roles})) + ")"


def _policy_name(prefix: str, table: str, column: Optional[str], seed: str) -> str:
    """``<prefix><TABLE>[_<COLUMN>]_<hash8>``: stable for one definition's shape.

    The hash is of the table, the column and the policy's argument signature: a changed
    signature is a new name, so the new policy exists before the old one, which the table or
    column still uses, is dropped.
    """
    stem = re.sub(r"[^A-Za-z0-9_]", "_", f"{table}_{column}" if column else table).upper()
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8].upper()
    return f"{prefix}{stem[:96]}_{digest}"


def _mask_value(rule: str) -> str:
    """The masked value of the policy's ``VAL``, for a rule."""
    if rule == "nullify":
        return "NULL"
    shown = (
        f"CONCAT('{_MASK_TEXT}', RIGHT({_VALUE_ARG}, 4))"
        if rule == "last_four"
        else f"CONCAT(LEFT({_VALUE_ARG}, 4), '{_MASK_TEXT}')"
    )
    return (
        f"CASE WHEN {_VALUE_ARG} IS NULL THEN NULL "
        f"WHEN LENGTH({_VALUE_ARG}) <= 4 THEN '{_MASK_TEXT}' ELSE {shown} END"
    )


def _is_text(column_type: str) -> bool:
    return column_type.strip().upper().split("(", 1)[0].strip() in _STRING_TYPES


# ── refusals that hold before anything is compiled ─────────────────────


def _where(exposure: Mapping[str, Any], index: int) -> str:
    return f"exposes[{exposure.get('exposeId') or index}]"


def _declared(value: Any) -> bool:
    """A field the contract really declares (not absent, empty or false)."""
    return value not in (None, "", [], {}, False)


def _unmapped_governance(where: str, exposure: Mapping[str, Any]) -> List[UnsupportedBindingError]:
    """``policy.privacy.rowLevelPolicy`` and ``binding.governance``: nothing applies either on
    Snowflake. Worded as the other emitters refuse them (the Databricks one refuses both)."""
    policy = exposure.get("policy")
    privacy = policy.get("privacy") if isinstance(policy, Mapping) else None
    binding = exposure.get("binding")
    out: List[UnsupportedBindingError] = []
    if isinstance(privacy, Mapping) and _declared(privacy.get("rowLevelPolicy")):
        out.append(
            _refusal(
                "governance-unmapped",
                f"{where} declares policy.privacy.rowLevelPolicy, which the Snowflake emitter "
                "does not map yet. Applied anyway, the table would be readable without the "
                "row-level restriction the contract promises.",
                "Remove policy.privacy.rowLevelPolicy from this expose and write the rule as "
                "policy.authz.rowFilters, which are enforced on Snowflake tables (row access "
                "policies).",
            )
        )
    if isinstance(binding, Mapping) and _declared(binding.get("governance")):
        out.append(
            _refusal(
                "governance-unmapped",
                f"{where} declares binding.governance, which the Snowflake emitter does not "
                "map: its keys (Lake Formation and the like) are another platform's. Applied "
                "anyway, the table would be readable without the restriction the contract "
                "promises.",
                "Remove binding.governance from this Snowflake binding, and enforce access with "
                "accessPolicy grants and policy.authz (column restrictions and row filters).",
            )
        )
    return out


def binding_refusals(exposure: Mapping[str, Any], index: int) -> List[UnsupportedBindingError]:
    """What a Snowflake binding declares that nothing here applies: a key, masking, a row-level
    policy and another platform's governance block."""
    out: List[UnsupportedBindingError] = []
    where = _where(exposure, index)
    binding = exposure.get("binding") or {}
    encryption = binding.get("encryption") if isinstance(binding, Mapping) else None
    # The schema defaults an encryption block's ``kms`` to ``product``, so a block that names
    # no ``kms`` declares a key too.
    kms = encryption.get("kms", "product") if isinstance(encryption, Mapping) else encryption
    if kms not in (None, "", "none"):
        out.append(
            _refusal(
                "customer-key-unmapped",
                f"{where} declares binding.encryption, a customer-managed key. Snowflake "
                "encrypts a table with keys it manages. A key of the customer's own is "
                "Tri-Secret Secure, which needs the Business Critical edition or higher and is "
                "set up for the whole account with Snowflake, not on a table, so nothing here "
                "can apply it.",
                "Remove binding.encryption from this Snowflake binding.",
                "Enable Tri-Secret Secure for the account (Business Critical edition) "
                "through Snowflake support; every table in the account then uses it.",
            )
        )
    columns = declared_masking_columns(exposure)
    if columns is not None:
        named = f" ({', '.join(columns)})" if columns else ""
        out.append(
            _refusal(
                "masking-unapplied",
                f"{where} declares policy.privacy.masking{named}, and nothing applies it on "
                "Snowflake: forge-cli's acquisition runner masks only while it lands rows from "
                "DuckDB, and it does not write Snowflake tables. Applied anyway, the table "
                "would hold the values the contract promises to mask.",
                "Declare policy.authz.columnRestrictions with access: mask instead; each "
                "becomes a Snowflake masking policy on the column.",
                "Or remove policy.privacy.masking, and treat the columns in the build that "
                "writes the table.",
            )
        )
    return out + _unmapped_governance(where, exposure)


# ── compile ────────────────────────────────────────────────────────────


def _resolver(binding: Mapping[str, Any], where: str):
    """Logical principal to roles. ``binding.principals`` is read when the first principal
    needs it, so a contract that names no principal is never refused for the field."""
    loaded: List[Any] = []

    def resolve(principal: str, at: str) -> Tuple[str, ...]:
        if not loaded:
            loaded.append(principal_map(binding))
        return resolve_principal(principal, loaded[0], platform=SNOWFLAKE, where=at or where)

    return resolve


def shared_table_refusal(where: str, other: str) -> UnsupportedBindingError:
    """Two exposes write one Snowflake table and one of them declares access."""
    return _refusal(
        "shared-table-governance",
        f"{where} and {other} write the same Snowflake table, and one of them declares "
        "accessPolicy grants, column restrictions or row filters. Each expose builds its own "
        "table, so one would replace the policies the other declares and the table would be "
        "readable without them.",
        "Declare the access once, on a single expose of the table, or write the exposes to "
        "different tables.",
    )


def is_governed(held: Any) -> bool:
    """Whether ``held`` (a resource body already emitted) is one this module wrote: a policy
    named with its prefixes, or a grant on a table or view the module references."""
    if not isinstance(held, Mapping):
        return False
    name = str(held.get("name") or "")
    if name.startswith((MASK_PREFIX, ROW_FILTER_PREFIX)):
        return True
    target = held.get("on_schema_object")
    return isinstance(target, Mapping) and str(target.get("object_name", "")).startswith("${")


def governed_clash(key: str) -> UnsupportedBindingError:
    """Another emitter's resource would take the name of one this module wrote."""
    return _refusal(
        "governance-key-clash",
        f"a security.policies or security.access_control entry resolves to the resource {key!r}, "
        "which holds a grant, mask or row filter derived from accessPolicy or policy.authz. "
        "Written as it is, it would replace that one and leave the declared restriction unapplied.",
        "Rename the policy or give the contract a different id.",
    )


def _put(section: Dict[str, Any], key: str, body: Dict[str, Any]) -> None:
    """Set ``section[key]``. A key already holding something else is two resources sharing a
    name: one would silently replace the other, so refuse."""
    held = section.get(key)
    if held is not None and held != body:
        raise _refusal(
            "governance-key-clash",
            f"two Snowflake policies or grants of this product resolve to the resource {key!r} "
            "and differ, so one would replace the other.",
            "Rename a column, role or table so the two no longer share a name.",
        )
    section[key] = body


def _grant_principal(grant: Any) -> str:
    """The key a grant's principal is resolved by: the principal as written when it says
    ``role:`` (``fluid verify`` reads it so), else its type and name."""
    return grant.principal if grant.principal.lower().startswith("role:") else grant_key(grant)


#: ``policy.authz`` lists that grant on their expose, and the permission each stands for.
AUTHZ_GRANTS = (("readers", "read"), ("writers", "write"))


def _permission_refusal(at: str, principal: str, exc: SnowflakePermissionError):
    """A grant whose permissions name no Snowflake table privilege; the message says which
    to use instead."""
    return _refusal("permission-unmapped", f"{at} ({principal}) {exc}.")


def _select_only_refusal(where: str, declared: str) -> UnsupportedBindingError:
    """A grant that names only changes on a relation that takes ``SELECT`` only."""
    return _refusal(
        "grant-select-only",
        f"{where} is a Snowflake view or an Iceberg table, which this module grants SELECT "
        f"only, and {declared} names only insert, so it would grant nothing there.",
        "Scope the grant with resources to the table exposes, or add read to its permissions.",
    )


def external_catalog_authz_refusals(
    exposure: Mapping[str, Any], where: str
) -> List[UnsupportedBindingError]:
    """``policy.authz.readers`` and ``writers`` of an Iceberg expose in a Glue or REST catalog:
    the module creates no table for it (its build creates it through the catalog-linked
    database), so they could not be granted. Refused, as its ``accessPolicy`` grants are
    (``snowflake_bindings.external_catalog_access_refusal``)."""
    from fluid_build.providers._iceberg_catalog import binding_catalog_kind, catalog_kind_info

    from .snowflake_platform import is_snowflake_cataloged, is_snowflake_iceberg

    binding = exposure.get("binding")
    if not isinstance(binding, Mapping):
        return []
    if not is_snowflake_iceberg(binding) or is_snowflake_cataloged(binding):
        return []
    named = [f"policy.authz.{key}" for key, _ in AUTHZ_GRANTS if authz_principals(exposure, key)]
    if not named:
        return []
    catalog = catalog_kind_info(binding_catalog_kind(binding)).name
    return [
        _refusal(
            "iceberg-external-catalog-access",
            f"{where} is an Iceberg table in a {catalog} catalog: the module creates no table "
            f"for it, so its {' and '.join(named)} cannot be granted.",
            "Grant on the table after the build, or remove them.",
        )
    ]


def unprovisioned_refusal(
    exposure: Mapping[str, Any], index: int, spec: "ExposeGovernance"
) -> UnsupportedBindingError:
    """Grants on an expose ``fluid apply`` creates no relation for: a view with no body is its
    build's (a dbt model), so the module has nothing to grant on. They used to be skipped with
    a log line, and ``fluid verify`` then found them missing."""
    where = _where(exposure, index)
    roles = ", ".join(grant.role for grant in spec.grants)
    binding = exposure.get("binding")
    view = isinstance(binding, Mapping) and binding.get("format") == "snowflake_view"
    what = (
        "is a view with no body: fluid apply does not create it (the build that materialises "
        "it does)"
        if view
        else "names no relation fluid apply can create"
    )
    return _refusal(
        "relation-unprovisioned",
        f"{where} {what}, so the grants that cover it (to {roles}) cannot be applied.",
        "Scope those grants with resources to the exposes fluid apply creates, and grant on "
        "this one where it is made (for a dbt model, its grants config).",
    )


def has_snowflake_expose(contract: Mapping[str, Any]) -> bool:
    """Whether any expose of ``contract`` is bound to Snowflake."""
    return any(
        isinstance(e, Mapping)
        and isinstance(e.get("binding"), Mapping)
        and is_cloud(e["binding"], "snowflake")
        for e in contract.get("exposes") or []
    )


def contract_refusals(contract: Mapping[str, Any]) -> List[UnsupportedBindingError]:
    """What the contract as a whole declares that a Snowflake grant would not apply as
    written (:func:`grant_scope_refusals`); none when no expose is bound to Snowflake."""
    return grant_scope_refusals(contract) if has_snowflake_expose(contract) else []


#: ``binding.format`` values of an Iceberg table, as the Snowflake emitter reads them.
ICEBERG_FORMATS = ("iceberg", "iceberg_table")


def grants_select_only(binding: Mapping[str, Any]) -> bool:
    """Whether an expose's relation takes ``SELECT`` only here: a view, or an Iceberg table
    (the emitter's ``is_table`` is false for both)."""
    fmt = str(binding.get("format") or "").lower() if isinstance(binding, Mapping) else ""
    return fmt == "snowflake_view" or fmt in ICEBERG_FORMATS


def raw_grant_refusals(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], where: str
) -> List[UnsupportedBindingError]:
    """What the ``accessPolicy.grants`` that cover ``exposure`` declare and a Snowflake grant
    would apply wider than written, or not at all: ``conditions``, which no Snowflake grant
    has (it would be unconditional), and permissions that name no table privilege, or none
    (policy compile used to read either as ``SELECT``, and apply granted nothing for none).
    Read from the contract as written: the normalized grants drop a grant with no
    permissions and keep no conditions."""
    policy = contract.get("accessPolicy")
    entries = policy.get("grants") if isinstance(policy, Mapping) else None
    if not isinstance(entries, list):
        return []
    expose_id = expose_id_of(exposure)
    out: List[UnsupportedBindingError] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, Mapping) or not entry.get("principal"):
            continue
        if not read_grant_scope(entry.get("resources")).covers(expose_id):
            continue
        at = f"accessPolicy.grants[{i}]"
        principal = str(entry.get("principal"))
        if entry.get("conditions"):
            out.append(
                _refusal(
                    "grant-conditions-unmapped",
                    f"{at} ({principal}) has conditions, which a Snowflake grant cannot "
                    f"express: on {where} the grant would be unconditional.",
                    "Remove conditions from grants that cover a Snowflake expose, or scope the "
                    "grant with resources to the exposes that can enforce them.",
                )
            )
        try:
            snowflake_table_privileges(entry.get("permissions"))
        except SnowflakePermissionError as exc:
            out.append(_permission_refusal(at, principal, exc))
    return out


def grant_scope_refusals(contract: Mapping[str, Any]) -> List[UnsupportedBindingError]:
    """``accessPolicy`` grants scoped to an ``exposeId`` no expose of the contract has: on
    Snowflake the grant would apply nowhere, and only ``fluid policy compile`` said so."""
    policy = contract.get("accessPolicy")
    entries = policy.get("grants") if isinstance(policy, Mapping) else None
    if not isinstance(entries, list):
        return []
    known = {
        expose_id_of(exposure)
        for exposure in contract.get("exposes") or ()
        if isinstance(exposure, Mapping)
    }
    out: List[UnsupportedBindingError] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            continue
        unknown = sorted(read_grant_scope(entry.get("resources")).expose_ids - known)
        if unknown:
            out.append(
                _refusal(
                    "grant-scope-unmapped",
                    f"accessPolicy.grants[{i}] ({entry.get('principal')}) is scoped to exposeId "
                    f"{', '.join(repr(u) for u in unknown)}, which no expose of this contract "
                    "has, so it would grant nothing there.",
                    "Correct the exposeId in resources, or remove that resource.",
                )
            )
    return out


def compile_grants(
    contract: Mapping[str, Any],
    exposure: Mapping[str, Any],
    index: int,
    *,
    is_table: bool = True,
) -> Tuple[GrantSpec, ...]:
    """The privileges each role holds on the expose, from ``accessPolicy`` and the expose's
    ``policy.authz.readers`` and ``writers``. A view takes ``SELECT`` only: Snowflake refuses a
    change on it."""
    where = _where(exposure, index)
    binding = exposure.get("binding") or {}
    resolve = _resolver(binding, where)
    held: Dict[str, set] = {}

    def hold(privileges: Sequence[str], roles: Sequence[str], declared: str) -> None:
        if not is_table:
            privileges = [p for p in privileges if p == "SELECT"]
            if not privileges:
                raise _select_only_refusal(where, declared)
        for role in roles:
            held.setdefault(role, set()).update(privileges)

    for grant in grants_covering(normalize_access_grants(contract), exposure):
        try:
            privileges = snowflake_table_privileges(grant.permissions)
        except SnowflakePermissionError as exc:  # a grant only the legacy surface declares
            raise _permission_refusal(f"{where} accessPolicy", grant.principal, exc) from exc
        declared = f"the accessPolicy grant to {grant.principal}"
        hold(privileges, resolve(_grant_principal(grant), f"{where} accessPolicy"), declared)
    for key, permission in AUTHZ_GRANTS:
        for principal in authz_principals(exposure, key):
            at = f"{where}.policy.authz.{key}"
            hold(snowflake_table_privileges([permission]), resolve(principal, at), at)
    return tuple(
        GrantSpec(role, tuple(p for p in _PRIVILEGE_ORDER if p in held[role]))
        for role in sorted(held)
    )


def compile_governance(
    contract: Mapping[str, Any],
    exposure: Mapping[str, Any],
    index: int,
    *,
    columns: Sequence[Tuple[str, str]],
    table: str,
    is_table: bool = True,
) -> ExposeGovernance:
    """The expose's grants, column masks and row filter. Raises :class:`UnsupportedBindingError`.

    ``columns`` is the table's ``(name, Snowflake type)`` in order, ``table`` its name, which
    the policy names carry. Nothing a contract declares is dropped: what Snowflake cannot
    express is refused.
    """
    where = _where(exposure, index)
    refusals = (
        binding_refusals(exposure, index)
        + raw_grant_refusals(contract, exposure, where)
        + external_catalog_authz_refusals(exposure, where)
    )
    if refusals:
        raise refusals[0]
    binding = exposure.get("binding") or {}
    resolve = _resolver(binding, where)
    types = {name: str(kind) for name, kind in columns}
    lower = {name.lower(): name for name in types}
    try:
        restrictions = restrictions_for(exposure, index, rule_per_principal=True)
    except UnsupportedBindingError as exc:
        raise _refusal("column-restriction-invalid", f"{where}: {exc}", *exc.remediation) from exc
    try:
        filters = row_filters_for(exposure, index, dialect="snowflake")
    except UnsupportedBindingError as exc:
        raise _refusal("row-filter-invalid", f"{where}: {exc}", *exc.remediation) from exc
    if (restrictions or filters) and len(lower) != len(types):
        twins = sorted(n for n in types if sum(m.lower() == n.lower() for m in types) > 1)
        raise _refusal(
            "column-names-collide",
            f"{where} declares columns that differ only by case ({', '.join(twins)}), and a "
            "restriction or a row filter names a column by its text, which Snowflake would "
            "read as either.",
            "Rename one of the columns, or declare no restriction or filter on this expose.",
        )
    grants = compile_grants(contract, exposure, index, is_table=is_table)
    if (restrictions or filters) and not is_table:
        raise _refusal(
            "governance-unmapped",
            f"{where} declares policy.authz.columnRestrictions or rowFilters on a Snowflake "
            "view or an Iceberg table, or on an expose with no location.database and "
            "location.schema (no table is provisioned for it), which this emitter does not "
            "protect: applied anyway, the relation would be readable without the mask or filter "
            "the contract promises.",
            "Put the restriction on a Snowflake table expose, or remove it from this expose "
            "and grant access with accessPolicy.",
        )
    masks = _compile_masks(where, table, types, lower, restrictions, resolve)
    row_policy = _compile_row_filter(where, table, types, lower, filters, resolve)
    if row_policy is not None:
        clash = [m.column for m in masks if m.column in row_policy.columns]
        if clash:
            column = clash[0]
            restricted_by = next(
                i
                for i, r in enumerate(restrictions)
                if column in {lower[c.lower()] for c in r.columns}
            )
            filtered_by = next(
                i for i, f in enumerate(filters) if column in {lower[c.lower()] for c in f.columns}
            )
            raise _refusal(
                "row-filter-masked-column",
                f"{where}.policy.authz.rowFilters[{filtered_by}] reads {column}, which "
                f"{where}.policy.authz.columnRestrictions[{restricted_by}] restricts with a "
                "masking policy. Snowflake does not let a row access policy read a column "
                "that a masking policy protects, so the table would not apply.",
                f"Filter on a column no restriction names, or remove the restriction on {column}.",
            )
    return ExposeGovernance(grants=grants, masks=masks, row_policy=row_policy)


def _compile_masks(
    where: str,
    table: str,
    types: Mapping[str, str],
    lower: Mapping[str, str],
    restrictions: Sequence[Any],
    resolve,
) -> Tuple[MaskSpec, ...]:
    hidden: Dict[str, set] = {}
    masked: Dict[str, Dict[str, set]] = {}
    for i, restriction in enumerate(restrictions):
        at = f"{where}.policy.authz.columnRestrictions[{i}]"
        if restriction.access == ALLOW:
            raise _refusal(
                "column-allow-unmapped",
                f"{at} is access: allow. An allow list would hide the column from every "
                "role it does not name, the table's owner and its pipelines included, and "
                "Snowflake has no grant that expresses it: a masking policy can only name "
                "the roles it covers, so a role it does not know would read the column.",
                "Use access: deny for the roles that must not read the columns, or "
                "access: mask to let them read them masked.",
            )
        if restriction.access == MASK and restriction.mask not in MASK_RULES:
            raise _refusal(
                "mask-rule",
                f"{at} masks by {restriction.mask!r}, which is not one of {', '.join(MASK_RULES)}.",
                "Use last_four, first_four or nullify.",
            )
        roles = resolve(restriction.principal, at)
        for column in restriction.columns:
            canonical = lower[column.lower()]
            if restriction.access == DENY:
                hidden.setdefault(canonical, set()).update(roles)
            elif restriction.access == MASK:
                masked.setdefault(canonical, {}).setdefault(restriction.mask, set()).update(roles)
    out: List[MaskSpec] = []
    for column, column_type in types.items():  # the table's column order
        by_rule = {rule: roles for rule, roles in masked.get(column, {}).items() if roles}
        deny_roles = hidden.get(column, set())
        if not (deny_roles or by_rule):
            continue
        for rule in by_rule:
            if rule != "nullify" and not _is_text(column_type):
                raise _refusal(
                    "mask-type",
                    f"{where} masks {column} ({column_type}) by {rule}, which masks text.",
                    "Mask a string column, or use mask: nullify.",
                )
        # Strictest first, so a role in several principals gets the strictest rule that
        # matches: the deny (NULL), then nullify (NULL), then first_four, then last_four.
        branches: List[str] = []
        if deny_roles:
            branches.append(f"WHEN {_any_member(sorted(deny_roles))} THEN NULL")
        for rule in MASK_STRICTNESS:
            if rule in by_rule:
                branches.append(
                    f"WHEN {_any_member(sorted(by_rule[rule]))} THEN {_mask_value(rule)}"
                )
        body = f"CASE {' '.join(branches)} ELSE {_VALUE_ARG} END"
        out.append(
            MaskSpec(
                column=column,
                policy=_policy_name(MASK_PREFIX, table, column, f"{table}.{column}.{column_type}"),
                column_type=column_type,
                body=body,
                roles=tuple(sorted(deny_roles.union(*by_rule.values()))),
            )
        )
    return tuple(out)


def provider_set_order_key(name: str) -> str:
    """The sort key that gives the order the provider lists a set of names in.

    The provider reads a table's ``row_access_policy.on`` as a set of strings of its plugin SDK
    and writes it in the order that SDK lists the set in. The SDK hashes a string element as
    ``crc32`` of the value followed by ``;`` (read as a non-negative ``int``), turns each hash
    into decimal text and sorts the texts as text, not as numbers. OpenTofu hands the provider
    every string in Unicode normal form C, so the name is normalised the same way here. The
    rule was measured on a live account and checked against the SDK source of the pinned
    provider release.

    Two assumptions: the provider is a 64-bit build (on a 32-bit build the hash can wrap
    and the order differs), and ``snowflake_table`` stays on the plugin SDK. The provider pin and
    its committed lock are tied to this rule by a test.
    """
    return str(zlib.crc32(f"{unicodedata.normalize('NFC', name)};".encode("utf-8")))


#: The architectures (Go's ``GOARCH``) whose ``int`` is 32 bits wide. The plugin SDK's hash code
#: wraps there, so the provider lists a set in another order than :func:`provider_set_order_key`.
_NARROW_ARCHITECTURES = frozenset({"386", "arm", "mips", "mipsle"})

#: ``platform.machine()`` values of the 64-bit machines forge knows: all that a ``tofu`` whose
#: platform cannot be read is taken to be built for.
_KNOWN_64_BIT_MACHINES = frozenset({"x86_64", "amd64", "arm64", "aarch64", "ppc64le", "s390x"})


def _host_machine() -> str:
    return py_platform.machine().lower()


def _host_pointer_bytes() -> int:
    return struct.calcsize("P")


def _host_is_64_bit() -> bool:
    """Whether this machine is a known 64-bit one and this process uses 64-bit pointers."""
    return _host_machine() in _KNOWN_64_BIT_MACHINES and _host_pointer_bytes() == 8


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _widest_row_filter(module: Mapping[str, Any]) -> int:
    """The most columns one ``row_access_policy`` block of the module lists in its ``on`` set."""
    widest = 0
    for bodies in _mapping(module.get("resource")).values():
        for body in _mapping(bodies).values():
            attached = _mapping(body).get("row_access_policy")
            for block in attached if isinstance(attached, list) else (attached,):
                on = _mapping(block).get("on")
                widest = max(widest, len(on) if isinstance(on, list) else 0)
    return widest


def check_row_filter_host(module: str, tofu_platform: Callable[[], Optional[str]]) -> None:
    """Refuse a ``tofu`` built for a 32-bit platform when the module has a row filter over two
    or more columns.

    The columns are bound to the policy's arguments by position, in the order
    :func:`provider_set_order_key` gives, and that order holds for a 64-bit provider build only.
    ``module`` is the emitted module's text. ``tofu_platform`` reads the platform of ``tofu``
    (``linux_386``) and is called only when the module needs it. When the platform cannot be
    read, the machine this runs on decides: a known 64-bit one is let through, any other
    (32-bit or unrecognised) is refused. A module applied by hand, with no forge run, is not
    checked.
    """
    try:
        document = json.loads(module)
    except ValueError:
        return
    if _widest_row_filter(_mapping(document)) < 2:
        return
    found = tofu_platform()
    if found is not None:
        if found.rsplit("_", 1)[-1] not in _NARROW_ARCHITECTURES:
            return
        detail = f"This tofu is built for {found}."
    elif _host_is_64_bit():
        return
    else:
        detail = (
            "The OpenTofu platform could not be read, and this machine is not a known 64-bit "
            f"one ({_host_machine() or 'unknown'}, {_host_pointer_bytes() * 8}-bit pointers)."
        )
    raise UnsupportedBindingError(
        "snowflake-row-filter-narrow-host",
        "A row filter over two or more columns needs a 64-bit OpenTofu and provider build: the "
        "provider lists the filter's columns in an order that depends on the build, and the "
        f"policy binds its arguments to them by position. {detail}",
        (
            "Run forge with a 64-bit OpenTofu (`tofu version -json` names the platform).",
            "Or write the row filter over one column.",
        ),
    )


def _compile_row_filter(
    where: str,
    table: str,
    types: Mapping[str, str],
    lower: Mapping[str, str],
    filters: Sequence[Any],
    resolve,
) -> Optional[RowPolicySpec]:
    if not filters:
        return None
    active = []
    for i, entry in enumerate(filters):
        at = f"{where}.policy.authz.rowFilters[{i}]"
        roles = resolve(entry.principal, at)
        if roles:
            active.append((entry, at, roles))
        else:
            # Mapped to no role on Snowflake: nothing to restrict there, but the predicate is
            # still judged, so a refusal does not depend on the environment's mapping.
            render_predicate(
                entry.where, lower, at, types, dialect="snowflake", column_name=lambda c: "X"
            )
    if not active:
        return None
    # The table's ``row_access_policy.on`` is a set, which the provider writes in the order of
    # ``provider_set_order_key`` of the names as the module writes them (a plain name in upper
    # case, ``snowflake_column_name``) whatever order it is given. The arguments must follow
    # that order, so they are numbered in it.
    columns = tuple(
        sorted(
            {lower[c.lower()] for entry, _at, _roles in active for c in entry.columns},
            key=lambda c: provider_set_order_key(snowflake_column_name(c)),
        )
    )
    argument_of: Dict[str, str] = {c: f"{_COLUMN_ARG}{i}" for i, c in enumerate(columns, 1)}
    parts: List[Tuple[str, str]] = []
    everyone: List[str] = []
    for entry, at, roles in active:
        sql, _used = render_predicate(
            entry.where, lower, at, types, dialect="snowflake", column_name=argument_of.__getitem__
        )
        everyone.extend(roles)
        parts.append((_any_member(sorted(roles)), sql))
    arguments = tuple((argument_of[c], types[c]) for c in columns)
    body = " OR ".join(
        [f"NOT {_any_member(everyone)}"]
        + [f"({member} AND ({predicate}))" for member, predicate in sorted(parts)]
    )
    signature = ",".join(f"{column}:{types[column]}" for column in columns)
    return RowPolicySpec(
        policy=_policy_name(ROW_FILTER_PREFIX, table, None, f"{table}|{signature}"),
        arguments=arguments,
        columns=columns,
        body=body,
        roles=tuple(sorted(set(everyone))),
    )


# ── emit ───────────────────────────────────────────────────────────────


def emit_governance(
    resources: Dict[str, Any],
    spec: ExposeGovernance,
    *,
    cid: str,
    kind: str,
    key: str,
    database: Any,
    schema: Any,
    db_key: Optional[str],
    sc_key: Optional[str],
) -> None:
    """Write ``spec`` into ``resources``: policies, their attachment and the grants.

    ``kind`` and ``key`` name the table or view resource (``snowflake_table``,
    ``snowflake_view``); ``database`` and ``schema`` are what the module's other resources use
    for them (a reference, or a literal name for a container the product only references).
    ``db_key`` and ``sc_key`` name the database and schema resources the module creates, ``None``
    for a referenced one.
    """
    relation = tofu_ref(f"{kind}.{key}.fully_qualified_name")
    #: The relation's column mask attachments. Its grants wait for them: the apply after a
    #: build that recreated the table attaches both again, and a mask that fails must leave its
    #: readers without access, not reading the column unmasked.
    applications: List[str] = []
    for mask in spec.masks:
        policy_key = safe_ident(f"{cid}_{key}_{mask.policy}")
        _put(
            resources.setdefault("snowflake_masking_policy", {}),
            policy_key,
            {
                "name": mask.policy,
                "database": database,
                "schema": schema,
                "argument": [{"name": _VALUE_ARG, "type": mask.column_type}],
                "return_data_type": mask.column_type,
                "body": mask.body,
                # A changed signature is a new name: the new policy exists before the old one,
                # which the column still uses, is dropped.
                "lifecycle": {"create_before_destroy": True},
            },
        )
        column = snowflake_column_name(mask.column)
        application = unique_ident(f"{cid}_{key}_mask_{column}")
        applications.append(f"snowflake_table_column_masking_policy_application.{application}")
        _put(
            resources.setdefault("snowflake_table_column_masking_policy_application", {}),
            application,
            {
                "table": relation,
                "column": column,
                "masking_policy": tofu_ref(
                    f"snowflake_masking_policy.{policy_key}.fully_qualified_name"
                ),
            },
        )
    row = spec.row_policy
    if row is not None:
        policy_key = safe_ident(f"{cid}_{key}_{row.policy}")
        _put(
            resources.setdefault("snowflake_row_access_policy", {}),
            policy_key,
            {
                "name": row.policy,
                "database": database,
                "schema": schema,
                "argument": [{"name": name, "type": kind_} for name, kind_ in row.arguments],
                "body": row.body,
                "lifecycle": {"create_before_destroy": True},
            },
        )
        resources[kind][key]["row_access_policy"] = [
            {
                "policy_name": tofu_ref(
                    f"snowflake_row_access_policy.{policy_key}.fully_qualified_name"
                ),
                "on": [snowflake_column_name(name) for name in row.columns],
            }
        ]
    object_type = {"snowflake_view": "VIEW", "snowflake_iceberg_table": "ICEBERG TABLE"}.get(
        kind, "TABLE"
    )
    for grant in spec.grants:
        role = grant.role
        grants = resources.setdefault("snowflake_grant_privileges_to_account_role", {})
        body: Dict[str, Any] = {
            "account_role_name": role,
            "privileges": list(grant.privileges),
            "on_schema_object": {"object_type": object_type, "object_name": relation},
        }
        if applications:
            body["depends_on"] = list(applications)
        _put(grants, unique_ident(f"{cid}_{key}_access_{role}"), body)
        # A role reaches the table only through USAGE on its database and schema. Those the
        # product only references belong to the platform team, whose grants they are.
        if db_key is not None:
            grants[unique_ident(f"{cid}_usage_db_{role}_{db_key}")] = {
                "account_role_name": role,
                "privileges": ["USAGE"],
                "on_account_object": {
                    "object_type": "DATABASE",
                    "object_name": tofu_ref(f"snowflake_database.{db_key}.name"),
                },
            }
        if sc_key is not None:
            grants[unique_ident(f"{cid}_usage_schema_{role}_{sc_key}")] = {
                "account_role_name": role,
                "privileges": ["USAGE"],
                "on_schema": {
                    "schema_name": tofu_ref(f"snowflake_schema.{sc_key}.fully_qualified_name")
                },
            }


#: The role a ``snowflake_account_roles`` data source looks for is among the rows it read. Its
#: ``like`` pattern is the role's name with each backslash doubled (Snowflake's LIKE reads a
#: backslash as its escape character), so the name is the pattern with them undoubled. ``%``
#: and ``_`` in a name match other roles too, and the pattern is not case sensitive: the
#: condition compares exact names. It holds no contract text.
_ROLE_FOUND = (
    "contains(flatten([for row in self.account_roles : row.show_output[*].name]), "
    r'replace(self.like, "\\\\", "\\"))'
)


#: The words every role check's message carries, by which :func:`missing_role_failure` tells a
#: failed check from any other error on the data source (a refused sign-in, a network error).
ROLE_NOT_FOUND = "SHOW ROLES returns no role of that exact name"


def _role_check_key(cid: str, role: str) -> str:
    """The data source's name: the role folded to what an OpenTofu name holds (ASCII letters,
    digits and ``_``; a character such as ``²`` is a letter or digit to Python, not to OpenTofu),
    with a digest of the role whenever folding changed it. A name taken all the same (a role
    written as another's folded name and digest) is numbered on by :func:`role_checks`."""
    text = f"{cid}_role_{role}"
    folded = safe_ident("".join(c if c.isascii() else "_" for c in text))
    if folded == text:
        return folded
    return f"{folded}_{hashlib.sha256(role.encode('utf-8')).hexdigest()[:8]}"


def role_checks(cid: str, roles: Collection[str]) -> Dict[str, Any]:
    """The ``data`` sub-tree that checks every role in ``roles`` exists: one
    ``snowflake_account_roles`` per role, whose postcondition fails the plan when ``SHOW ROLES``
    returns no role of that exact name. ``SHOW ROLES`` lists the roles the role running the plan
    may see, so a role hidden from it fails the same way, with a message that says both."""
    checks: Dict[str, Any] = {}
    for role in sorted(set(roles)):
        key = taken = _role_check_key(cid, role)
        # A role can be named like another's folded name and digest: number it on.
        number = 2
        while key in checks:
            key, number = f"{taken}_{number}", number + 1
        checks[key] = {
            "like": role.replace("\\", "\\\\"),
            "lifecycle": {
                "postcondition": [
                    {
                        "condition": tofu_ref(_ROLE_FOUND),
                        "error_message": (
                            "A grant, column restriction or row filter in the contract names "
                            f"the Snowflake role {role}, and {ROLE_NOT_FOUND}: "
                            "the role does not exist, or the role running fluid apply cannot "
                            "see it. Create the role, or correct its name in the contract (an "
                            "unquoted name is stored upper case; a quoted one keeps its case), "
                            "and run fluid apply again."
                        ),
                    }
                ]
            },
        }
    return {"snowflake_account_roles": checks} if checks else {}


#: An error ``tofu`` printed as text, not as a JSON line (as ``tofu plan`` without ``-json``).
#: The blanks and frame characters before ``Error:`` stay on their line, so a long stretch of
#: blank lines is read once and not again from each of its line starts.
_HUMAN_ERROR_RE = re.compile(r"(?m)^(?:[^\S\n]|[│|])*Error:\s")


def _errors(output: str) -> Iterator[Optional[Mapping[str, Any]]]:
    """Each error in ``tofu -json`` output: its diagnostic, or ``None`` for an error that has
    none (an error event without a diagnostic, or an error printed as text)."""
    for _match in _HUMAN_ERROR_RE.finditer(output or ""):
        yield None
    for line in (output or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        diagnostic = event.get("diagnostic")
        if isinstance(diagnostic, dict) and diagnostic.get("severity") == "error":
            yield diagnostic
        elif event.get("@level") == "error":
            yield None


def _role_not_found(diagnostic: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The detail of a failed role check (:func:`role_checks`), or ``None`` for any other
    error."""
    if diagnostic is None:
        return None
    snippet = diagnostic.get("snippet")
    context = str(snippet.get("context") or "") if isinstance(snippet, dict) else ""
    detail = str(diagnostic.get("detail") or "").strip()
    if context.startswith("data.snowflake_account_roles.") and ROLE_NOT_FOUND in detail:
        return detail
    return None


def missing_role_failure(output: str) -> Optional[UnsupportedBindingError]:
    """The refusal for a plan that stopped on :func:`role_checks` and on nothing else, or
    ``None``. ``output`` is what ``tofu plan -json`` printed: each diagnostic is one JSON line,
    and a failed role check is one whose context is a ``snowflake_account_roles`` data source.
    Its detail is the message :func:`role_checks` wrote, which names the role and the fix.
    When the plan reported any other error too (Snowflake refused a read, another check
    failed), an explanation that named only the roles would hide it: the caller shows the
    whole output, redacted."""
    found: List[str] = []
    for error in _errors(output):
        detail = _role_not_found(error)
        if detail is None:
            return None
        found.append(detail)
    if not found:
        return None
    return _refusal(
        "role-missing",
        " ".join(dict.fromkeys(found)),
        "Nothing was changed. Create each role named above, or correct its name in the "
        "contract, then run fluid apply again.",
    )


# ── validate ───────────────────────────────────────────────────────────


def _expose_findings(
    contract: Mapping[str, Any],
    exposure: Mapping[str, Any],
    index: int,
    table: Optional[Tuple[str, Sequence[Tuple[str, str]]]],
    *,
    placed: bool,
    provisioned: bool,
) -> Tuple[List[UnsupportedBindingError], bool]:
    """``(refusals, declares access)`` of one Snowflake expose, as the emitter would meet them.
    An expose the binding-shape check refuses for its location (``placed`` false) draws no
    refusal for having no table: that check names the missing part."""
    found = binding_refusals(exposure, index)
    if found:
        return found, True
    expose_id = str(exposure.get("exposeId") or exposure.get("id") or "?")
    try:
        spec = compile_governance(
            contract,
            exposure,
            index,
            columns=table[1] if table else (),
            table=table[0] if table else expose_id,
            is_table=table is not None,
        )
    except UnsupportedBindingError as exc:
        if not placed and exc.kind == "snowflake-governance-unmapped":
            return [], True
        return [exc], True
    if not provisioned and spec.grants:
        return [unprovisioned_refusal(exposure, index, spec)], True
    return [], not spec.empty


def validate_snowflake_governance(
    contract: Mapping[str, Any],
    tables: Mapping[int, Tuple[str, Sequence[Tuple[str, str]]]],
    relations: Optional[Mapping[int, str]] = None,
    *,
    unplaced: Collection[int] = (),
    unprovisioned: Collection[int] = (),
) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)``: what the emitter would refuse about the contract's Snowflake
    exposes: every refusal of a binding, the first of each expose's compile, and two exposes
    that write one table when either declares access. ``tables`` is
    ``{index in exposes: (table name, columns)}`` for the exposes written as tables;
    ``relations`` is ``{index: identity of the relation it writes}``; ``unplaced`` the exposes
    whose location the binding-shape check refuses, ``unprovisioned`` the views ``fluid apply``
    does not create (no body)."""
    errors: List[str] = [
        f"{exc} {' '.join(exc.remediation)}".strip() for exc in contract_refusals(contract)
    ]
    declared: Dict[int, bool] = {}
    for index, exposure in enumerate(contract.get("exposes") or []):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        found, declared[index] = _expose_findings(
            contract,
            exposure,
            index,
            tables.get(index),
            placed=index not in unplaced,
            provisioned=index not in unprovisioned,
        )
        for exc in found:
            errors.append(f"{exc} {' '.join(exc.remediation)}".strip())
    first: Dict[str, int] = {}
    for index, identity in sorted((relations or {}).items()):
        if index not in declared:
            continue
        if identity not in first:
            first[identity] = index
            continue
        earlier = first[identity]
        if declared[index] or declared[earlier]:
            exposes = contract.get("exposes") or []
            exc = shared_table_refusal(
                _where(exposes[index], index), _where(exposes[earlier], earlier)
            )
            errors.append(f"{exc} {' '.join(exc.remediation)}".strip())
    return errors, []


__all__ = [
    "AUTHZ_GRANTS",
    "ExposeGovernance",
    "ICEBERG_FORMATS",
    "GrantSpec",
    "MASK_PREFIX",
    "MaskSpec",
    "ROLE_NOT_FOUND",
    "ROW_FILTER_PREFIX",
    "RowPolicySpec",
    "binding_refusals",
    "compile_governance",
    "compile_grants",
    "contract_refusals",
    "external_catalog_authz_refusals",
    "grant_scope_refusals",
    "grants_select_only",
    "has_snowflake_expose",
    "raw_grant_refusals",
    "role_checks",
    "emit_governance",
    "governed_clash",
    "is_governed",
    "missing_role_failure",
    "shared_table_refusal",
    "unprovisioned_refusal",
    "validate_snowflake_governance",
]
