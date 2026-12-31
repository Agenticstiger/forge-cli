# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Governance a target never applies: one refusal, and notes for the rest.

``fluid validate``, ``fluid plan`` and ``fluid apply`` accept a governance field that
nothing on the target holds, and say nothing:

* ``policy.privacy.rowLevelPolicy`` on AWS and GCP is read by no emitter. Databricks refuses
  it, so AWS and GCP refuse it too (:func:`row_level_policy_refusals`), at validate, plan,
  ``generate iac`` and apply, naming ``policy.authz.rowFilters``, which both clouds enforce.
* A local file has no principals, so a local apply holds none of ``accessPolicy``,
  ``policy.authz`` or ``policy.privacy.rowLevelPolicy``, and ``lifecycle.expire`` deletes
  nothing. Only the MCP output port enforces some of it, when it serves the file.
* AWS writes no table access from ``policy.authz.readers`` or ``writers``, and GCP reads
  ``readers`` only to narrow a column restriction or a row filter; ``writers`` grant nothing
  on either cloud.

* On AWS a person of a filtered SAML group who also comes in as a role reads that role's rows.
* On AWS ``registerLocation: false``, written out, says that somebody else registers the files of
  a restricted table with Lake Formation, which nothing here checks.

All but the first are NOTES (:func:`governance_findings`), never warnings: the contract is
right as written, and ``fluid validate --strict``, which ``fluid ship`` runs, does not fail on
a note. They are the shape of ``iac/masking_gate.py``'s notes, printed by ``fluid plan`` and
``fluid apply`` too, and recorded in no plan, so no digest moves.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Tuple

from ..util.excerpt import excerpt
from .base import UnsupportedBindingError

#: What the enforced row-level control is called, and where it holds. Named in the refusal so
#: the fix is something that works today.
_ROW_FILTER_FIX = (
    "Remove policy.privacy.rowLevelPolicy from this expose and write the rule as "
    "policy.authz.rowFilters, which are enforced on BigQuery tables (row access policies) "
    "and on AWS Glue tables (Lake Formation data cells filters, which need "
    "governance.lakeFormation grants)."
)

#: The notes for a local expose, by field, in the order they are named.
_LOCAL_PORT_FIELDS = ("columnRestrictions", "rowFilters", "readers")
_LOCAL_BARE_FIELDS = ("writers",)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _declared(value: Any) -> bool:
    """A field the contract sets to something: not absent, null, empty or false."""
    return bool(value)


def _expose_id(exposure: Mapping[str, Any], index: int) -> str:
    """The expose's id as a message quotes it: contract text, so each character that is not
    printable is spelled out and a long one is cut (``fluid_build.util.excerpt``)."""
    return excerpt(str(exposure.get("exposeId") or index))


def _cloud(binding: Any) -> Optional[str]:
    """``aws`` or ``gcp`` for a binding one of those emitters writes, ``local`` for the
    in-process runner, else ``None`` (the same split ``masking_gate`` uses for the clouds)."""
    from .masking_gate import _noted_cloud
    from .provider_match import is_cloud

    cloud = _noted_cloud(binding)
    if cloud is not None:
        return cloud
    return "local" if is_cloud(binding, "local") else None


def row_level_policy_refusals(
    contract: Mapping[str, Any],
) -> List[Tuple[int, UnsupportedBindingError]]:
    """``(index, refusal)`` for each AWS or GCP expose that declares ``policy.privacy.rowLevelPolicy``.

    Neither emitter reads it, so the module would be applied with exit 0 and the table readable
    without the row-level restriction the contract promises.
    """
    found: List[Tuple[int, UnsupportedBindingError]] = []
    for index, exposure in enumerate(contract.get("exposes") or []):
        if not isinstance(exposure, Mapping):
            continue
        refusal = row_level_policy_refusal(exposure, index)
        if refusal is not None:
            found.append((index, refusal))
    return found


def row_level_policy_refusal(
    exposure: Mapping[str, Any], index: int, only: Optional[str] = None
) -> Optional[UnsupportedBindingError]:
    """The refusal for one expose, or ``None`` when it is not an AWS or GCP one that declares it.

    ``only`` limits it to one cloud, for an emitter that writes that cloud's exposes alone. An
    Iceberg table cataloged in Lakekeeper is left out: a query engine enforces the policy
    there, and ``fluid policy compile`` says so (``policy/lakekeeper.py``).
    """
    from ..policy.lakekeeper import is_lakekeeper_binding

    binding = exposure.get("binding")
    cloud = _cloud(binding)
    if cloud not in ("aws", "gcp") or (only is not None and cloud != only):
        return None
    if is_lakekeeper_binding(binding):
        return None
    privacy = _mapping(_mapping(exposure.get("policy")).get("privacy"))
    if not _declared(privacy.get("rowLevelPolicy")):
        return None
    label = "AWS" if cloud == "aws" else "GCP"
    return UnsupportedBindingError(
        f"{cloud}-governance-unmapped",
        f"exposes[{_expose_id(exposure, index)}] declares policy.privacy.rowLevelPolicy, which "
        f"the {label} emitter does not map yet. Applied anyway, the table would be readable "
        "without the row-level restriction the contract promises.",
        (_ROW_FILTER_FIX,),
    )


def refuse_row_level_policy(exposure: Mapping[str, Any], index: int, cloud: str) -> None:
    """Raise :func:`row_level_policy_refusal`'s refusal for ``cloud``'s expose, as its emitter does."""
    if (refusal := row_level_policy_refusal(exposure, index, cloud)) is not None:
        raise refusal


def _names(exposure: Mapping[str, Any], grants: bool) -> Tuple[List[str], List[str], List[str]]:
    """``(served, bare, expire)`` field names a local expose declares: those the MCP output
    port enforces when it serves the file, those nothing enforces, and ``lifecycle.expire``."""
    policy = _mapping(exposure.get("policy"))
    authz = _mapping(policy.get("authz"))
    privacy = _mapping(policy.get("privacy"))
    served = [f"policy.authz.{k}" for k in _LOCAL_PORT_FIELDS if _declared(authz.get(k))]
    bare = [f"policy.authz.{k}" for k in _LOCAL_BARE_FIELDS if _declared(authz.get(k))]
    if _declared(privacy.get("rowLevelPolicy")):
        bare.append("policy.privacy.rowLevelPolicy")
    if grants:
        bare.insert(0, "accessPolicy.grants")
    expire = (
        ["lifecycle.expire"] if _mapping(exposure.get("lifecycle")).get("expire") is True else []
    )
    return served, bare, expire


def _local_findings(exposure: Mapping[str, Any], index: int, grants: bool) -> List[Tuple[str, str]]:
    served, bare, expire = _names(exposure, grants)
    where = f"exposes[{_expose_id(exposure, index)}]"
    out: List[Tuple[str, str]] = []
    if served or bare:
        parts: List[str] = []
        if bare:
            parts.append(f"nothing enforces {', '.join(bare)} on a local file")
        if served:
            parts.append(
                f"{', '.join(served)} {'is' if len(served) == 1 else 'are'} enforced only when "
                "the MCP output port serves the file"
            )
        out.append(
            (
                f"{where}: a local apply holds no access control, because a local file has no "
                f"principals: {'; '.join(parts)}.",
                "Serve the file through fluid mcp output-port serve for the policy.authz rules, "
                "or bind the expose to a cloud that enforces the rest.",
            )
        )
    if expire:
        out.append(
            (
                f"{where}: lifecycle.expire does not apply to a local file, so nothing deletes "
                "it after the retention. Remove old files with your own job.",
                "Use an S3 or BigQuery binding for lifecycle.expire.",
            )
        )
    return out


def _cloud_findings(exposure: Mapping[str, Any], index: int, cloud: str) -> List[Tuple[str, str]]:
    authz = _mapping(_mapping(exposure.get("policy")).get("authz"))
    where = f"exposes[{_expose_id(exposure, index)}]"
    label = "AWS" if cloud == "aws" else "GCP"
    narrowed = _declared(authz.get("columnRestrictions")) or (
        cloud == "gcp" and _declared(authz.get("rowFilters"))
    )
    unused: List[str] = []
    if _declared(authz.get("readers")) and not (cloud == "gcp" and narrowed):
        unused.append("policy.authz.readers")
    if _declared(authz.get("writers")):
        unused.append("policy.authz.writers")
    if not unused:
        return []
    # The AWS emitter writes no accessPolicy: its access is the binding's Lake Formation grants.
    access = "governance.lakeFormation.grants" if cloud == "aws" else "accessPolicy.grants"
    note = (
        f"{where}: {label} grants no table access from {' or '.join(unused)}. "
        f"{access} {'give' if access.endswith('grants') else 'gives'} access"
    )
    if "policy.authz.readers" in unused and cloud == "gcp":
        note += "; readers only narrow a column restriction or a row filter on this cloud"
    note += "."
    fix = f"Grant access with {access}."
    return [(note, fix)]


def _aws_filtered_group_findings(exposure: Mapping[str, Any], index: int) -> List[Tuple[str, str]]:
    """A row filter on a SAML user or group beside a role that reads every row: its people may
    come in as both, and a role that writes cannot take a filter of its own."""
    from .providers.aws import lf_shared_rows

    binding = exposure.get("binding")
    try:
        notes = lf_shared_rows(exposure, binding, index)[1] if isinstance(binding, Mapping) else []
    except (UnsupportedBindingError, ValueError):
        return []  # refused, which ``fluid validate`` reports as an error
    fix = "Keep the people of the filtered group from signing in with a role that reads every row"
    return [(note, fix) for note in notes]


def _aws_registered_elsewhere_findings(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], index: int
) -> List[Tuple[str, str]]:
    """A restriction on files whose registration the contract leaves to somebody else."""
    from .providers.aws import lf_registration_findings

    binding = exposure.get("binding")
    if not isinstance(binding, Mapping):
        return []
    try:
        notes = lf_registration_findings(contract, exposure, binding, index)[1]
    except (UnsupportedBindingError, ValueError):
        return []  # refused, which ``fluid validate`` reports as an error
    fix = "Look for the location yourself: aws lakeformation list-resources"
    return [(note, fix) for note in notes]


def governance_findings(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(note, fix)`` for each governance field a local, AWS or GCP expose declares that the
    target does not apply, in expose order.

    Databricks and Snowflake are not here: they refuse what they cannot apply.
    """
    from ..schedulers._approval import task_access_findings
    from .access import grants_covering, normalize_access_grants

    all_grants = normalize_access_grants(contract)
    found: List[Tuple[str, str]] = task_access_findings(contract)
    for index, exposure in enumerate(contract.get("exposes") or []):
        if not isinstance(exposure, Mapping):
            continue
        cloud = _cloud(exposure.get("binding"))
        if cloud == "local":
            found.extend(
                _local_findings(exposure, index, bool(grants_covering(all_grants, exposure)))
            )
        elif cloud in ("aws", "gcp"):
            found.extend(_cloud_findings(exposure, index, cloud))
            if cloud == "aws":
                found.extend(_aws_filtered_group_findings(exposure, index))
                found.extend(_aws_registered_elsewhere_findings(contract, exposure, index))
    return found


def governance_notes(contract: Mapping[str, Any]) -> List[str]:
    """The note text of each :func:`governance_findings` entry."""
    return [note for note, _fix in governance_findings(contract)]


__all__ = [
    "governance_findings",
    "governance_notes",
    "refuse_row_level_policy",
    "row_level_policy_refusal",
    "row_level_policy_refusals",
]
