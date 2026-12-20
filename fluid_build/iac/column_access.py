# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Column restrictions: who may read which column, one derivation for every cloud.

``exposes[].policy.authz.columnRestrictions[]`` (``{principal, columns, access:
allow|deny}``, in every bundled schema since 0.7.1) was read only by the MCP output
port, so no cloud enforced it. This module turns it into one answer, "the set of
identities that may read column c", which each emitter writes in its own terms and
``fluid verify`` checks against the live platform:

* GCP (``iac/providers/gcp_governance.py``): each restricted column gets a Data
  Catalog policy tag, and the fine-grained reader role on the tag goes to exactly
  that set.
* AWS (:func:`lf_exclusions`): each Lake Formation grant's ``excludedColumns`` are the
  restricted columns its principal is not in the set for.

The semantics, the same on both clouds:

* A restriction names its columns, or selects them by tag: ``tag: pii`` covers every column
  of the expose's schema whose ``tags`` hold ``pii``
  (:mod:`fluid_build.policy.column_selection`). The tag is expanded here, once, so every
  cloud protects exactly the columns a written-out list would.
* A column named in any restriction is restricted.
* ``deny``: the principal may not read the columns.
* ``allow``: the columns are readable only by the principals an ``allow`` names
  (an allow list per column); a column with no ``allow`` is readable by every reader
  of the expose.
* ``mask`` (with ``mask: last_four | first_four | nullify``): the principal reads the
  columns masked by the platform, never their raw values. For the raw read it is
  denied, so it is in no column's reader set; :func:`column_masks` says which
  columns it reads masked, and by which rule (GCP: a data policy on the columns'
  policy tag and ``roles/bigquerydatapolicy.maskedReader``; AWS: Lake Formation cannot
  mask, so a protected Glue Data Catalog view returns them masked). A deny beats a
  mask, and a mask beats an allow for the principal it names; one column has one rule.
* A deny beats an allow. A restriction never grants access: the readers are
  intersected with the expose's readers (on GCP the ``accessPolicy`` read grants and
  the expose's own ``policy.authz.readers``; on AWS the Lake Formation ``SELECT``
  grants), and an allowed principal that is not a reader is reported, not added.
  With no reader at all a restriction is refused on both clouds: it would lock the
  columns for everyone, not only for the principals it names.

Principals are logical and resolve through ``binding.principals``
(:mod:`fluid_build.iac.principals`), so the same restriction names the analyst role
on AWS and the analysts' group on GCP. A restriction the platform cannot enforce is
refused, never dropped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from ..policy.column_selection import ColumnSelectionError, selected_columns
from .base import UnsupportedBindingError
from .principals import AWS, aws_principal_key, principal_map, resolve_principal

LOG = logging.getLogger(__name__)

ALLOW = "allow"
DENY = "deny"
MASK = "mask"

#: The masking rules ``access: mask`` takes, cloud-neutral: ``last_four`` returns
#: ``XXXXX`` and the value's last four characters, ``first_four`` its first four and
#: ``XXXXX``, and ``nullify`` NULL (BigQuery's LAST_FOUR_CHARACTERS,
#: FIRST_FOUR_CHARACTERS and ALWAYS_NULL; a value of four characters or fewer is
#: hashed by the first two, on each platform in its own encoding).
MASK_RULES = ("last_four", "first_four", "nullify")

#: Lake Formation permissions that let a principal read a table's rows.
LF_READ_PERMISSIONS = frozenset({"SELECT", "ALL"})


def lf_grant_reads(grant: Any) -> bool:
    """Whether a ``governance.lakeFormation.grants[]`` entry lets its principal read rows.

    ``SELECT`` (or ``ALL``) in either list counts: one held only with the grant option
    still lets the principal grant the table to itself, or to anyone, so it is a read.
    This covers a grant the emitter skips (no ``permissions``) on purpose: the policy
    derivations refuse it rather than reason about whether it will be written.
    """
    if not isinstance(grant, Mapping) or not grant.get("principal"):
        return False
    held = [*(grant.get("permissions") or ()), *(grant.get("permissionsWithGrantOption") or ())]
    return bool(LF_READ_PERMISSIONS & {str(p).upper() for p in held})


def lf_readers(grants: Sequence[Any]) -> FrozenSet[str]:
    """The :func:`~fluid_build.iac.principals.aws_principal_key` of every read grantee."""
    return frozenset(aws_principal_key(g.get("principal")) for g in grants if lf_grant_reads(g))


@dataclass(frozen=True)
class Restriction:
    """One ``columnRestrictions[]`` entry, validated."""

    principal: str
    columns: Tuple[str, ...]
    access: str
    #: The rule's ``tags`` and ``labels``: descriptive, carried to the cloud object
    #: that holds the restriction where it has room for them (GCP's policy tag).
    tags: Tuple[str, ...] = ()
    labels: Tuple[Tuple[str, str], ...] = ()
    #: The masking rule of an ``access: mask`` restriction (one of :data:`MASK_RULES`).
    mask: Optional[str] = None


def policy_where(exposure: Mapping[str, Any], index: int, field: str) -> str:
    """``exposes[<id>].policy.authz.<field>``, where a refusal points in the contract."""
    expose_id = exposure.get("exposeId") or exposure.get("id") or index
    return f"exposes[{expose_id}].policy.authz.{field}"


def _where(exposure: Mapping[str, Any], index: int) -> str:
    return policy_where(exposure, index, "columnRestrictions")


def restrictions_for(
    exposure: Mapping[str, Any], index: int = 0, *, rule_per_principal: bool = False
) -> Tuple[Restriction, ...]:
    """The expose's column restrictions, or ``()``; a malformed one is refused.

    A column has one masking rule on GCP (its policy tag's data policy) and AWS (its view),
    so two rules for one column are refused. ``rule_per_principal`` lifts that for a platform
    whose mask is a function that tests each principal itself (Databricks).

    Every column must be one the expose's schema declares: a restriction on a column
    the table does not have protects nothing, and on GCP it cannot be attached.
    """
    policy = exposure.get("policy") if isinstance(exposure, Mapping) else None
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    raw = authz.get("columnRestrictions") if isinstance(authz, Mapping) else None
    if not raw:
        return ()
    where = _where(exposure, index)
    if not isinstance(raw, list):
        raise UnsupportedBindingError(
            "column-restriction", f"{where} must be a list of restrictions.", ()
        )
    schema = (exposure.get("contract") or {}).get("schema") or []
    declared = {col.get("name") for col in schema if isinstance(col, Mapping)}
    out: List[Restriction] = []
    for i, entry in enumerate(raw):
        at = f"{where}[{i}]"
        if not isinstance(entry, Mapping):
            raise UnsupportedBindingError("column-restriction", f"{at} must be a mapping.", ())
        principal = entry.get("principal")
        access = str(entry.get("access") or "").strip().lower()
        if not isinstance(principal, str) or not principal.strip():
            raise UnsupportedBindingError(
                "column-restriction",
                f"{at} names no principal, so there is no one to restrict.",
                ("Set principal to the logical principal the restriction applies to.",),
            )
        columns = _selected_columns(exposure, entry, at)
        if access not in (ALLOW, DENY, MASK):
            raise UnsupportedBindingError(
                "column-restriction",
                f"{at}.access is {entry.get('access')!r}; it must be 'allow', 'deny' or "
                "'mask', so the cloud can be told which way the restriction goes.",
                (
                    "Set access: deny to hide the columns from the principal, allow to make "
                    "the principal one of the columns' only readers, or mask (with a mask "
                    "rule) to let it read them masked.",
                ),
            )
        mask = _mask_rule(entry, access, at)
        unknown = [c for c in columns if c not in declared]
        if unknown:
            raise UnsupportedBindingError(
                "column-restriction",
                f"{at} restricts {unknown}, which the expose's schema does not declare, so "
                "nothing would be protected.",
                ("Name columns of exposes[].contract.schema, or add the columns to it.",),
            )
        tags = entry.get("tags") or ()
        labels = entry.get("labels") or {}
        out.append(
            Restriction(
                principal=principal.strip(),
                columns=tuple(columns),
                access=access,
                tags=tuple(str(t) for t in tags) if isinstance(tags, (list, tuple)) else (),
                labels=(
                    tuple(sorted((str(k), str(v)) for k, v in labels.items()))
                    if isinstance(labels, Mapping)
                    else ()
                ),
                mask=mask,
            )
        )
    if not rule_per_principal:
        _refuse_two_rules_for_a_column(out, where)
    return tuple(out)


def _selected_columns(exposure: Mapping[str, Any], entry: Mapping[str, Any], at: str) -> List[str]:
    """The columns a restriction covers: its ``columns``, or the ones its ``tag`` selects.

    Exactly one of the two, read by :func:`~fluid_build.policy.column_selection.selected_columns`
    (a tag must be a column tag word and select at least one column); anything else is refused.
    """
    if "columns" in entry and "tag" in entry:
        raise UnsupportedBindingError(
            "column-restriction",
            f"{at} sets both columns and tag; a restriction selects its columns by either "
            "columns or tag, so which columns it covers is never in doubt.",
            ("Keep columns to name the columns, or tag to select every column carrying it.",),
        )
    try:
        return list(selected_columns(exposure, entry))
    except ColumnSelectionError as exc:
        raise UnsupportedBindingError(
            "column-restriction", f"{at} {exc.reason}.", (exc.fix,)
        ) from None


def _mask_rule(entry: Mapping[str, Any], access: str, at: str) -> Optional[str]:
    """An ``access: mask`` restriction's rule; ``None`` for any other access.

    A mask needs its rule, and a rule on a restriction that does not mask is refused,
    since it would mask nothing.
    """
    mask = entry.get("mask")
    if access == MASK and mask not in MASK_RULES:
        raise UnsupportedBindingError(
            "column-restriction",
            f"{at} masks its columns with {mask!r}; access: mask needs a mask rule, one "
            f"of {', '.join(MASK_RULES)}, so the platform knows what to return.",
            ("Set mask: last_four (or first_four, or nullify).",),
        )
    if access != MASK and mask is not None:
        raise UnsupportedBindingError(
            "column-restriction",
            f"{at} sets mask: {mask!r} on an access: {access} restriction, which masks "
            "nothing: only access: mask reads columns masked.",
            ("Set access: mask, or remove mask.",),
        )
    return mask if access == MASK else None


def _refuse_two_rules_for_a_column(restrictions: Sequence[Restriction], where: str) -> None:
    """A column has one masking rule: the one its policy tag (GCP) or view (AWS) applies."""
    rules: Dict[str, str] = {}
    for restriction in restrictions:
        if restriction.mask is None:
            continue
        for column in restriction.columns:
            if rules.setdefault(column, restriction.mask) != restriction.mask:
                raise UnsupportedBindingError(
                    "column-restriction",
                    f"{where} masks {column} by {rules[column]!r} and by "
                    f"{restriction.mask!r}; a column has one masking rule, the one its "
                    "policy tag (GCP) or view (AWS) applies.",
                    ("Mask the column by one rule for every principal that reads it masked.",),
                )


def authz_principals(exposure: Mapping[str, Any], key: str) -> Tuple[str, ...]:
    """``exposes[].policy.authz.<key>`` (``readers`` or ``writers``), logical principals."""
    policy = exposure.get("policy") if isinstance(exposure, Mapping) else None
    authz = policy.get("authz") if isinstance(policy, Mapping) else None
    raw = authz.get(key) if isinstance(authz, Mapping) else None
    if not isinstance(raw, list):
        return ()
    return tuple(r.strip() for r in raw if isinstance(r, str) and r.strip())


def authz_readers(exposure: Mapping[str, Any]) -> Tuple[str, ...]:
    """``exposes[].policy.authz.readers``: the expose's own readers, logical principals.

    Readers a column restriction narrows, alongside the ``accessPolicy`` read grants.
    The Snowflake and Databricks emitters grant them read on the table; elsewhere their
    access is managed apart (on a Lakekeeper table, by ``fluid policy apply``). A
    restriction must not take a column away from them unless it names them.
    """
    return authz_principals(exposure, "readers")


def restricted_columns(
    exposure: Mapping[str, Any], restrictions: Sequence[Restriction]
) -> Tuple[str, ...]:
    """The restricted columns, in the schema's order."""
    named = {c for r in restrictions for c in r.columns}
    schema = (exposure.get("contract") or {}).get("schema") or []
    return tuple(
        col["name"] for col in schema if isinstance(col, Mapping) and col.get("name") in named
    )


def column_readers(
    exposure: Mapping[str, Any],
    restrictions: Sequence[Restriction],
    resolve: Callable[[str], Tuple[str, ...]],
    readers: FrozenSet[str],
    *,
    where: str,
) -> Dict[str, FrozenSet[str]]:
    """``{restricted column: identities that may read it}`` (see the module docstring).

    ``resolve`` turns a logical principal into its identities on the platform, and
    ``readers`` is every identity that reads the expose there.
    """
    allowed: Dict[str, set[str]] = {}
    denied: Dict[str, set[str]] = {}
    for restriction in restrictions:
        identities = set(resolve(restriction.principal))
        # A masked principal never reads the raw column: for this set it is denied.
        target = allowed if restriction.access == ALLOW else denied
        for column in restriction.columns:
            target.setdefault(column, set()).update(identities)
    out: Dict[str, FrozenSet[str]] = {}
    for column in restricted_columns(exposure, restrictions):
        if column in allowed:
            not_readers = sorted(allowed[column] - readers)
            if not_readers:
                LOG.warning(
                    "column_restriction_allow_not_a_reader %s column=%s identities=%s: a "
                    "restriction never grants access, so these identities, which have no "
                    "read grant on the expose, still cannot read it",
                    where,
                    column,
                    not_readers,
                )
            base = allowed[column] & readers
        else:
            base = set(readers)
        out[column] = frozenset(base - denied.get(column, set()))
    return out


def column_masks(
    exposure: Mapping[str, Any],
    restrictions: Sequence[Restriction],
    resolve: Callable[[str], Tuple[str, ...]],
    readers: FrozenSet[str],
    *,
    where: str,
) -> Dict[str, Tuple[str, FrozenSet[str]]]:
    """``{masked column: (rule, identities that read it masked)}``, in schema order.

    The identities are the readers an ``access: mask`` names, less any a ``deny`` on the
    same column names (a deny beats a mask). A masked principal that is not a reader
    is reported, not added: a restriction never grants access. A column whose masked
    identities are all denied, or none of them readers, is left out.
    """
    masked: Dict[str, set[str]] = {}
    rule: Dict[str, str] = {}
    denied: Dict[str, set[str]] = {}
    for restriction in restrictions:
        identities = set(resolve(restriction.principal))
        for column in restriction.columns:
            if restriction.access == MASK and restriction.mask:
                masked.setdefault(column, set()).update(identities)
                rule[column] = restriction.mask
            elif restriction.access == DENY:
                denied.setdefault(column, set()).update(identities)
    out: Dict[str, Tuple[str, FrozenSet[str]]] = {}
    for column in restricted_columns(exposure, restrictions):
        if column not in masked:
            continue
        not_readers = sorted(masked[column] - readers)
        if not_readers:
            LOG.warning(
                "column_mask_not_a_reader %s column=%s identities=%s: a restriction never "
                "grants access, so these identities, which have no read grant on the expose, "
                "still cannot read the column, masked or not",
                where,
                column,
                not_readers,
            )
        identities = frozenset((masked[column] & readers) - denied.get(column, set()))
        if identities:
            out[column] = (rule[column], identities)
    return out


# ── AWS: Lake Formation excluded columns ────────────────────────────────


def _lf_grant_where(where: str, index: int) -> str:
    return f"{where}: governance.lakeFormation.grants[{index}]"


def lf_exclusions(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int = 0
) -> Optional[Dict[int, Tuple[str, ...]]]:
    """``{grant index: excluded columns}`` for an AWS binding's Lake Formation grants.

    ``None`` when the expose declares no column restriction: every existing overlay
    then emits what it did, its hand-written ``excludedColumns`` included. With
    restrictions, each read grant's excluded columns are the restricted ones its
    principal may not read, and a grant that already declares ``excludedColumns``
    (or a ``columns`` projection) must agree, or the emit is refused rather than
    left with two policies that disagree.
    """
    restrictions = restrictions_for(exposure, index)
    if not restrictions:
        return None
    where = _where(exposure, index)
    gov = (binding.get("governance") or {}).get("lakeFormation") or {}
    grants = gov.get("grants") if isinstance(gov, Mapping) else None
    if not grants:
        raise UnsupportedBindingError(
            "column-restriction-unenforceable",
            f"{where} restricts columns, but this aws binding declares no "
            "governance.lakeFormation.grants, the only column-level control the AWS emitter "
            "writes. Nothing would enforce the restriction.",
            (
                "Add governance.lakeFormation to the aws overlay's binding: registerLocation: "
                "true and a grant for each reader; forge-cli then writes the restricted "
                "columns into each grant's excluded columns.",
            ),
        )
    mapping = principal_map(binding)

    def resolve(principal: str) -> Tuple[str, ...]:
        # Compared by key: a grant may spell the role another way (its path, its case).
        identities = resolve_principal(principal, mapping, platform=AWS, where=where)
        return tuple(aws_principal_key(identity) for identity in identities)

    readers = lf_readers(grants)
    by_column = column_readers(exposure, restrictions, resolve, readers, where=where)
    out: Dict[int, Tuple[str, ...]] = {}
    for i, grant in enumerate(grants):
        if not lf_grant_reads(grant):
            continue
        principal = str(grant.get("principal"))
        key = aws_principal_key(principal)
        excluded = tuple(c for c, allowed in by_column.items() if key not in allowed)
        declared_excluded = grant.get("excludedColumns")
        declared_columns = grant.get("columns")
        if declared_columns:
            leaked = [c for c in declared_columns if c in excluded]
            if leaked:
                raise UnsupportedBindingError(
                    "column-restriction-conflict",
                    f"{_lf_grant_where(where, i)} grants {principal} the columns {leaked}, "
                    "which the contract's column restrictions do not let it read.",
                    ("Drop those columns from the grant's columns, or change the restriction.",),
                )
            continue
        if declared_excluded is not None and set(declared_excluded) != set(excluded):
            raise UnsupportedBindingError(
                "column-restriction-conflict",
                f"{_lf_grant_where(where, i)} excludes {sorted(declared_excluded)} for "
                f"{principal}, but the contract's column restrictions exclude "
                f"{sorted(excluded)}. The two must agree.",
                (
                    "Remove excludedColumns from the grant (forge-cli writes it from the "
                    "restrictions), or change it or the restrictions until they match.",
                ),
            )
        regrant = {str(p).upper() for p in grant.get("permissionsWithGrantOption") or ()}
        if excluded and LF_READ_PERMISSIONS & regrant:
            # Refused here, not first at emit, so `fluid validate` says it too.
            raise UnsupportedBindingError(
                "column-restriction-unenforceable",
                f"{_lf_grant_where(where, i)} gives {principal} SELECT in "
                f"permissionsWithGrantOption, and the contract's column restrictions withhold "
                f"{list(excluded)} from it. Lake Formation takes the grant option on a "
                "column-limited SELECT only with an include list, and on the table it would "
                "let the principal grant itself the withheld columns.",
                (
                    "Remove SELECT (and ALL) from permissionsWithGrantOption; keep SELECT in "
                    "permissions.",
                    "Or name the columns it may read in the grant's columns, which keeps the "
                    "grant option.",
                ),
            )
        if excluded:
            out[i] = excluded
    return out


def lf_expected_exclusions(
    exposure: Mapping[str, Any], binding: Mapping[str, Any], index: int = 0
) -> Dict[str, Tuple[str, ...]]:
    """``{principal ARN: columns it must not be able to read}``, for ``fluid verify``.

    Every read grantee whose restricted columns are not all readable, and every
    identity a ``deny`` names, whether or not the contract grants it anything: a
    grant made outside the contract must not reach a denied column either.
    ``IAM_ALLOWED_PRINCIPALS`` is held to every restricted column, since a table that
    still grants it (Lake Formation's default for a new table) lets any IAM principal
    with S3 access read every column.
    """
    restrictions = restrictions_for(exposure, index)
    if not restrictions:
        return {}
    exclusions = lf_exclusions(exposure, binding, index) or {}
    grants = ((binding.get("governance") or {}).get("lakeFormation") or {}).get("grants") or []
    where = _where(exposure, index)
    mapping = principal_map(binding)
    expected: Dict[str, set[str]] = {}
    for i, columns in exclusions.items():
        expected.setdefault(str(grants[i].get("principal")), set()).update(columns)
    for restriction in restrictions:
        # A masked principal must not read the raw column either: it reads the view.
        if restriction.access not in (DENY, MASK):
            continue
        for identity in resolve_principal(
            restriction.principal, mapping, platform=AWS, where=where
        ):
            expected.setdefault(identity, set()).update(restriction.columns)
    expected.setdefault("IAM_ALLOWED_PRINCIPALS", set()).update(
        restricted_columns(exposure, restrictions)
    )
    order = restricted_columns(exposure, restrictions)
    return {
        principal: tuple(c for c in order if c in columns)
        for principal, columns in sorted(expected.items())
        if columns
    }


__all__ = [
    "ALLOW",
    "DENY",
    "LF_READ_PERMISSIONS",
    "MASK",
    "MASK_RULES",
    "Restriction",
    "authz_readers",
    "column_masks",
    "column_readers",
    "lf_exclusions",
    "lf_grant_reads",
    "lf_readers",
    "lf_expected_exclusions",
    "restricted_columns",
    "restrictions_for",
]
