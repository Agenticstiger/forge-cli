# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds apply an expose's ``policy.privacy.masking``.

One source of truth for the question every cloud asks of a masked expose. Only forge-cli's
DuckDB acquisition runner masks, at landing, before the rows leave the machine
(``build_runners/_masking.py``); a dbt model, another engine, or no build at all writes rows
nothing masked. The Databricks emitter refuses an expose that declares masking nothing
applies (``iac/providers/databricks.py``), reading its reason from here. AWS, GCP and Snowflake
accept it, so ``fluid validate`` and ``fluid plan`` warn instead (:func:`masking_notes`):
nothing breaks, and ``fluid verify`` checks the landed values.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ..util.contract import builds_writing_expose, is_duckdb_acquisition_build


def describe_writer(build: Mapping[str, Any]) -> str:
    engine = build.get("engine")
    parts = [f"engine {engine!r}" if engine else "no engine"]
    if build.get("pattern"):
        parts.append(f"pattern {build.get('pattern')!r}")
    return f"build {build.get('id')!r} ({', '.join(parts)})"


def masking_unapplied_reason(exposure: Mapping[str, Any], builds: Any) -> Optional[str]:
    """Why no mask would be applied to this expose's rows, or ``None`` when one is.

    ``policy.privacy.masking`` is applied by the DuckDB acquisition runner at landing, before
    the rows leave the machine (``build_runners/_masking.py``), so it holds on a table only
    when every build that writes the table is such a build (``is_duckdb_acquisition_build``).
    A dbt model, another engine, or no build at all writes rows nothing masked.
    """
    writers = builds_writing_expose(exposure.get("exposeId"), builds)
    if not writers:
        return "no build writes it, so nothing would apply the mask."
    unmasked = [build for build in writers if not is_duckdb_acquisition_build(build)]
    if not unmasked:
        return None
    return (
        f"{', '.join(describe_writer(build) for build in unmasked)} "
        f"{'writes' if len(unmasked) == 1 else 'write'} it and applies no mask."
    )


#: Where a DuckDB acquisition build lands masked rows: S3 on AWS, a BigQuery load on GCP.
#: Snowflake has no acquisition loader, so no build applies masking there.
_ACQUISITION_HINT = " An acquisition build on DuckDB applies it at landing."


def declared_masking_columns(exposure: Mapping[str, Any]) -> Optional[List[str]]:
    """The columns ``policy.privacy.masking`` names, or ``None`` when it declares nothing.

    Names only, never values. A declaration that names no column (a malformed one) comes back
    as an empty list: it is declared, so it is not nothing.
    """
    policy = exposure.get("policy")
    privacy = policy.get("privacy") if isinstance(policy, Mapping) else None
    masking = privacy.get("masking") if isinstance(privacy, Mapping) else None
    if not masking:
        return None
    columns: List[str] = []
    for rule in masking if isinstance(masking, list) else []:
        name = rule.get("column") if isinstance(rule, Mapping) else None
        if isinstance(name, str) and name and name not in columns:
            columns.append(name)
    return columns


def _noted_cloud(binding: Any) -> Optional[str]:
    """``aws``, ``gcp`` or ``snowflake`` for a binding one of those emitters writes, else ``None``.

    The tests the emitters filter ``exposes[]`` with: ``is_cloud`` for AWS and Snowflake, and
    the GCP ownership helper (platform gcp, or no cloud named) for GCP, which also needs a
    target the GCP emitter writes, so an expose naming no cloud at all (a local file, say) is
    not taken for a GCP one. Function-local imports keep the emitters off the cold path.
    """
    from .provider_match import is_cloud

    if not isinstance(binding, Mapping):
        return None
    if is_cloud(binding, "aws"):
        return "aws"
    if is_cloud(binding, "snowflake"):
        return "snowflake"
    from .providers import gcp as _gcp
    from .providers import gcp_governance as _gov

    if _gov.gcp_owned(binding) and (
        is_cloud(binding, "gcp") or _gcp.resolve_gcp_target(binding) is not None
    ):
        return "gcp"
    return None


def _is_applied(
    exposure: Mapping[str, Any], cloud: str, writers: Sequence[Any], builds: Any
) -> bool:
    """Whether a build that writes the expose applies its masking: some build writes it, the
    platform has a loader that can apply it (not Snowflake), and every writer is one that does."""
    return (
        bool(writers)
        and cloud != "snowflake"
        and masking_unapplied_reason(exposure, builds) is None
    )


def _unapplied_text(
    index: int,
    exposure: Mapping[str, Any],
    cloud: str,
    columns: Sequence[str],
    writers: Sequence[Any],
) -> Tuple[str, str]:
    """``(note, fix)`` for one expose whose declared masking nothing applies."""
    named = f" ({', '.join(columns)})" if columns else ""
    who = (
        "The build that writes this expose must treat these columns"
        if writers
        else "No build in this contract writes this expose: whatever lands its rows must "
        "treat these columns"
    )
    where = "the build that writes this expose" if writers else "whatever lands its rows"
    fix = f"Treat these columns in {where}"
    fix += (
        "; fluid verify checks the landed values."
        if cloud == "snowflake"
        else ", or land it with an acquisition build on DuckDB where the platform has one; "
        "fluid verify checks the landed values."
    )
    note = (
        f"exposes[{exposure.get('exposeId') or index}]: {cloud} does not apply the declared "
        f"policy.privacy.masking{named}. {who}; fluid verify checks the landed values."
        + (_ACQUISITION_HINT if cloud != "snowflake" else "")
    )
    return note, fix


def _expose_finding(index: int, exposure: Any, builds: Any) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` when ``exposure`` is a cloud table that declares masking nothing applies."""
    if not isinstance(exposure, Mapping):
        return None
    columns = declared_masking_columns(exposure)
    if columns is None:
        return None
    cloud = _noted_cloud(exposure.get("binding"))
    if cloud is None:
        return None
    writers = builds_writing_expose(exposure.get("exposeId"), builds)
    if _is_applied(exposure, cloud, writers, builds):
        return None
    return _unapplied_text(index, exposure, cloud, columns, writers)


def masking_findings(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(note, fix)`` for each AWS, GCP or Snowflake expose whose declared masking nothing applies.

    One entry per AWS, GCP or Snowflake expose whose declared masking nothing applies.

    ``policy.privacy.masking`` holds on a cloud table only when forge-cli's DuckDB acquisition
    runner lands it. So an expose is reported when no build in the contract writes it, when
    (AWS and GCP) any build writing it is not such a build (:func:`masking_unapplied_reason`),
    and on Snowflake whenever a build writes it, since no acquisition loader writes a Snowflake
    table. Databricks is not here: it refuses the declaration.

    A note, not a warning: the contract is accepted and the module is emitted as before, and
    ``fluid validate --strict`` (which ``fluid ship`` runs) does not fail on a note.
    """
    builds = contract.get("builds")
    found = (
        _expose_finding(index, exposure, builds)
        for index, exposure in enumerate(contract.get("exposes") or [])
    )
    return [finding for finding in found if finding is not None]


def masking_notes(contract: Mapping[str, Any]) -> List[str]:
    """The note text of each :func:`masking_findings` entry."""
    return [note for note, _fix in masking_findings(contract)]
