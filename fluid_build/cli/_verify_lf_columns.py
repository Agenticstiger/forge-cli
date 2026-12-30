# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify``: Lake Formation lets no principal read a column the contract restricts from it.

The ``columnRestrictions`` dimension of the S3 + Glue verifier, present only when
the expose declares ``policy.authz.columnRestrictions``. What is expected comes
from ``iac/column_access.py`` (``lf_expected_exclusions``), the derivation the
emitter writes each grant's excluded columns from: for every read grantee, every
principal a ``deny`` names, and ``IAM_ALLOWED_PRINCIPALS``, the columns it must not
read. ``lakeformation:ListPermissions`` on tables then fails the check when any of
that principal's ``SELECT`` (or ``ALL``) permissions on this table reaches one of
them: a table-level grant (every column), a column list naming it, or a column
wildcard that does not exclude it. So a grant made outside the contract is caught
too. A permission held only with the grant option counts, as its holder can grant itself the rest.
So does one of a set that may hold a denied or masked principal (its account, a SAML group),
whoever made it: Lake Formation unions grants. What cannot be judged from here is a note, the
status then ``warn``: a holder the contract cannot name, a grant with a condition, and two
principals that one person can come in as. Grants by Lake Formation tag are not looked at. A
mismatch is CRITICAL; a check that could not run is an error.

A grant on a data cells filter (how a contract's ``policy.authz.rowFilters`` reach
Lake Formation) counts too: ``ListPermissions`` with ``ResourceType: TABLE`` does not
return those, so they are listed apart, and each filter's own columns
(``GetDataCellsFilter``: its column list, or its column wildcard and exclusions)
are what the grant reaches. A filter that cannot be read reaches every column, so a
check that cannot see it fails rather than passes.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Collection, Dict, List, Mapping, Optional, Set, Tuple

LOG = logging.getLogger("fluid.cli.verify.lf_columns")

ClientFactory = Callable[[str, str], Any]


def _column_spec(spec: Mapping[str, Any]) -> Set[str]:
    """A grant's or filter's ``ColumnNames``, or its ``ColumnWildcard`` as ``{"*", "-excluded"}``.

    Neither is every column (``{"*"}``).
    """
    if spec.get("ColumnNames"):
        return set(spec["ColumnNames"])
    wildcard = spec.get("ColumnWildcard") or {}
    return {"*", *(f"-{c}" for c in (wildcard.get("ExcludedColumnNames") or ()))}


def _filter_columns(
    lf: Any, ref: Mapping[str, Any], cache: Dict[tuple, Optional[Set[str]]]
) -> Set[str]:
    """The columns a data cells filter reaches, read once per filter; every column if unreadable."""
    key = (
        ref.get("TableCatalogId"),
        ref.get("DatabaseName"),
        ref.get("TableName"),
        ref.get("Name"),
    )
    if key not in cache:
        try:
            got = (
                lf.get_data_cells_filter(
                    TableCatalogId=ref.get("TableCatalogId"),
                    DatabaseName=ref.get("DatabaseName"),
                    TableName=ref.get("TableName"),
                    Name=ref.get("Name"),
                ).get("DataCellsFilter")
                or {}
            )
        except Exception as exc:  # noqa: BLE001 — fail closed below
            LOG.warning("verify_lf_columns could not read data cells filter %s: %s", key, exc)
            got = None
        cache[key] = None if got is None else _column_spec(got)
    found = cache[key]
    return {"*"} if found is None else found


def _readable(
    resource: Mapping[str, Any],
    database: str,
    table: str,
    lf: Any = None,
    filters: Optional[Dict[tuple, Optional[Set[str]]]] = None,
) -> Optional[Set[str]]:
    """Columns of ``database.table`` this permission's resource reaches; ``None`` for none.

    The empty set with the ``"*"`` member means every column.
    """
    whole = {"*"}
    if "DataCellsFilter" in resource:
        ref = resource.get("DataCellsFilter") or {}
        if ref.get("DatabaseName") != database or ref.get("TableName") != table:
            return None
        if lf is None:
            return whole
        return _filter_columns(lf, ref, filters if filters is not None else {})
    if "Table" in resource:
        ref = resource.get("Table") or {}
        if ref.get("DatabaseName") != database:
            return None
        if ref.get("Name") == table or "TableWildcard" in ref:
            return whole
        return None
    if "TableWithColumns" in resource:
        ref = resource.get("TableWithColumns") or {}
        if ref.get("DatabaseName") != database or ref.get("Name") != table:
            return None
        return _column_spec(ref)
    return None


def _leaks(readable: Set[str], forbidden: List[str]) -> List[str]:
    if "*" in readable:
        return [c for c in forbidden if f"-{c}" not in readable]
    return [c for c in forbidden if c in readable]


def _table_permissions(lf: Any) -> List[Mapping[str, Any]]:
    """Every table permission the caller can see (``ResourceType: TABLE``, paginated).

    One listing, filtered here by principal and table. ListPermissions takes a
    ``Principal`` only together with a ``Resource`` ("Resource is mandatory if
    Principal is set"), and a ``Table`` resource does not return the column-level
    grants, which are the ones this check is about; ``IAM_ALLOWED_PRINCIPALS`` is
    not an ARN either. The caller must be allowed to list the table's
    permissions (a Lake Formation administrator, or a grantable holder).
    """
    entries: List[Mapping[str, Any]] = []
    kwargs: Dict[str, Any] = {"ResourceType": "TABLE"}
    while True:
        page = lf.list_permissions(**kwargs)
        entries.extend(page.get("PrincipalResourcePermissions") or [])
        token = page.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    # Grants on data cells filters are not TABLE permissions: an unfiltered listing
    # returns them, as ``Resource.DataCellsFilter``.
    kwargs = {}
    try:
        while True:
            page = lf.list_permissions(**kwargs)
            entries.extend(
                e
                for e in page.get("PrincipalResourcePermissions") or []
                if "DataCellsFilter" in (e.get("Resource") or {})
            )
            token = page.get("NextToken")
            if not token:
                break
            kwargs["NextToken"] = token
    except Exception as exc:  # noqa: BLE001 — the TABLE listing still stands
        LOG.warning("verify_lf_columns could not list data cells filter grants: %s", exc)
    return entries


def _reads(entry: Mapping[str, Any]) -> bool:
    """Whether a live permission lets its holder read, in either of its lists."""
    from fluid_build.iac.column_access import LF_READ_PERMISSIONS

    held = {*(entry.get("Permissions") or ()), *(entry.get("PermissionsWithGrantOption") or ())}
    return bool(LF_READ_PERMISSIONS & held)


#: How to take back a grant the contract does not make.
_TAKE_BACK = "to take it back, revoke it (aws lakeformation revoke-permissions)"
#: For a principal of an account that is denied as a whole: it may be a role that builds the
#: table, which a revoked grant would stop.
_NAME_IT = (
    "if it may read the column, name it with access: allow in columnRestrictions; if not, revoke "
    "the grant (aws lakeformation revoke-permissions)"
)
#: The same for the grant that lets IAM alone decide.
_TAKE_BACK_DEFAULT = (
    f"{_TAKE_BACK}; that also cuts off everyone who reads or writes the table through IAM alone, "
    "pipelines included, so grant them in Lake Formation first"
)


def _live_sets(
    rule: Any,
    permissions: List[Mapping[str, Any]],
    reach: Callable[[Mapping[str, Any]], List[str]],
    named: Collection[Tuple[str, str]] = (),
) -> Tuple[List[str], List[str]]:
    """``(problems, notes)`` about the live grants through which someone could read a column the
    contract withholds from them, one line for each holder.

    A problem is a grant to a set that is certain to hold a withheld principal, or may as far as
    the contract can say (its account, a SAML group), or one to a member of an account that is
    denied as a whole. A note is what cannot be judged here: a holder of a form the contract
    cannot name (an organization, an Identity Center or Quick Suite group), a grant with a
    condition, and two principals of an identity provider that one person can come in as.
    ``IAM_ALLOWED_PRINCIPALS`` is judged by name before, and ``named`` are the ``(holder,
    column)`` pairs said already of a holder that reads too much itself.
    """
    from fluid_build.iac.column_access import lf_share_line
    from fluid_build.iac.principals import (
        HOLDS,
        MAY_SHARE,
        MEMBER,
        aws_principal_account,
        aws_principal_key,
    )

    problems: List[str] = []
    notes: List[str] = []

    def add(lines: List[str], line: str) -> None:
        if line not in lines:
            lines.append(line)

    for entry in permissions:
        holder = str((entry.get("Principal") or {}).get("DataLakePrincipalIdentifier") or "")
        if not holder or holder == "IAM_ALLOWED_PRINCIPALS" or not _reads(entry):
            continue
        columns = [c for c in reach(entry) if (aws_principal_key(holder), c) not in named]
        member = rule.reached_through(holder, columns, MEMBER)
        held = {**rule.reached_through(holder, columns, HOLDS), **member}
        if held:
            who = " and ".join(
                f"{one} could still read {', '.join(cs)}" for one, cs in held.items()
            )
            line = f"the grant to {holder} may reach further than the contract: {who}"
            if entry.get("Condition"):
                add(notes, f"{line}; it could not be judged, as it has a condition")
            elif aws_principal_account(holder) is None:
                unnamed = "it is to a principal the contract cannot name"
                add(notes, f"{line}; it could not be judged, as {unnamed}")
            else:
                add(problems, f"{line}; {_NAME_IT if member else _TAKE_BACK}")
        for identity, shared in rule.reached_through(holder, columns, MAY_SHARE).items():
            add(notes, lf_share_line(identity, [holder], shared))
    return problems, notes


def column_restrictions_dimension(
    expose_id: str,
    expose: Mapping[str, Any],
    binding: Mapping[str, Any],
    *,
    region: str,
    factory: ClientFactory,
) -> Optional[Dict[str, Any]]:
    """The ``columnRestrictions`` dimension, or ``None`` when the expose declares none."""
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.column_access import lf_expected_exclusions, lf_withheld
    from fluid_build.iac.principals import aws_principal_key

    exposure = {
        "exposeId": expose_id,
        "policy": expose.get("policy"),
        "contract": expose.get("contract"),
    }
    try:
        expected = lf_expected_exclusions(exposure, binding)
        rule = lf_withheld(exposure, binding, expected=expected)
    except UnsupportedBindingError as exc:
        return {"status": "error", "message": f"Column restrictions: {exc}"}
    if not expected:
        return None
    loc = binding.get("location") or {}
    database, table = str(loc.get("database") or ""), str(loc.get("table") or "")
    try:
        lf = factory("lakeformation", region)
    except Exception as exc:  # noqa: BLE001 — e.g. boto3 missing
        return {
            "status": "error",
            "message": f"Column restrictions: could not create the Lake Formation client: {exc}",
        }
    try:
        permissions = _table_permissions(lf)
    except Exception as exc:  # noqa: BLE001 — reported, not raised
        from fluid_build.cli._verify_athena import _error_code

        return {
            "status": "error",
            "message": (
                "Column restrictions: lakeformation:ListPermissions failed "
                f"({_error_code(exc) or type(exc).__name__})"
            ),
        }
    # ListPermissions shows only what the caller may see, so a caller that is not a
    # Lake Formation administrator gets a partial listing, and an absent grant
    # would read as a pass. The grants the contract makes must be visible, or the
    # listing cannot be trusted.
    grantees = {
        str(g.get("principal"))
        for g in ((binding.get("governance") or {}).get("lakeFormation") or {}).get("grants") or ()
        if isinstance(g, Mapping) and g.get("principal")
    }
    filters: Dict[tuple, Optional[Set[str]]] = {}
    visible = {
        (entry.get("Principal") or {}).get("DataLakePrincipalIdentifier")
        for entry in permissions
        if _readable(entry.get("Resource") or {}, database, table, lf, filters) is not None
    }
    unseen = sorted(grantees - visible)
    if unseen:
        return {
            "status": "error",
            "message": (
                f"Column restrictions: lakeformation:ListPermissions shows no permission on "
                f"{database}.{table} for {', '.join(unseen)}, which the contract grants; "
                "either the apply has not run or the verifying identity cannot see every "
                "permission (it must be a Lake Formation administrator), so the check "
                "cannot be trusted"
            ),
        }
    problems: List[str] = []
    named: Set[Tuple[str, str]] = set()
    checked: Dict[str, List[str]] = {}
    for principal, forbidden in expected.items():
        leaked: List[str] = []
        spelled: List[str] = []
        for entry in permissions:
            # By key: the listing has the role's real ARN, and the contract may leave out its path.
            holder = str((entry.get("Principal") or {}).get("DataLakePrincipalIdentifier") or "")
            if aws_principal_key(holder) != aws_principal_key(principal):
                continue
            if not _reads(entry):
                continue
            readable = _readable(entry.get("Resource") or {}, database, table, lf, filters)
            if readable is None:
                continue
            hit = _leaks(readable, list(forbidden))
            leaked.extend(c for c in hit if c not in leaked)
            if hit and holder != principal and holder not in spelled:
                spelled.append(holder)
        checked[principal] = list(forbidden)
        if leaked:
            named.update((aws_principal_key(principal), column) for column in leaked)
            who = f"{principal} ({', '.join(spelled)})" if spelled else principal
            problems.append(
                f"{who} can read "
                f"{', '.join(leaked)} of {database}.{table} through "
                "Lake Formation, which the contract's column restrictions do not allow"
                + (f"; {_TAKE_BACK_DEFAULT}" if principal == "IAM_ALLOWED_PRINCIPALS" else "")
            )
    withheld = sorted({c for columns in expected.values() for c in columns})

    def reach(entry: Mapping[str, Any]) -> List[str]:
        readable = _readable(entry.get("Resource") or {}, database, table, lf, filters)
        return [] if readable is None else _leaks(readable, withheld)

    more, notes = _live_sets(rule, permissions, reach, named)
    problems.extend(more)
    LOG.info(
        "verify_lf_columns expose=%s principals=%d problems=%d",
        expose_id,
        len(checked),
        len(problems),
    )
    clean = "no principal the contract names can read a column restricted from it"
    return {
        "status": "fail" if problems else "warn" if notes else "pass",
        "checked": checked,
        "message": "Column restrictions: " + "; ".join([*(problems or [clean]), *notes]),
    }


__all__ = ["column_restrictions_dimension"]
