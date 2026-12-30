# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which builds apply an expose's ``policy.privacy.masking``.

One source of truth for the question every cloud asks of a masked expose. Only forge-cli's
DuckDB acquisition runner masks, at landing, before the rows leave the machine
(``build_runners/_masking.py``); a dbt model, another engine, or no build at all writes rows
nothing masked. The Databricks and Snowflake emitters refuse an expose that declares masking nothing applies
(``iac/providers/databricks.py``, ``iac/providers/snowflake_governance.py``); Databricks reads its
reason from here, and Snowflake has no build that applies masking at all. AWS and GCP accept it,
so ``fluid validate`` and ``fluid plan`` warn instead (:func:`masking_notes`): nothing breaks,
and ``fluid verify`` checks the landed values. A local output is refused when it is certain that
the build that writes it applies nothing (:func:`masking_errors`), and noted when the build may.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ..util.contract import (
    BuildOutputsError,
    build_output_exposes,
    builds_writing_expose,
    declares_external_producer,
    get_build_engine,
    get_expose_producer,
    is_duckdb_acquisition_build,
)
from ..util.excerpt import excerpt

#: The way on for :func:`masking_errors`.
MASKING_ERROR_FIX = "Give each masked output an acquisition build on DuckDB of its own."


def describe_writer(build: Mapping[str, Any]) -> str:
    engine = build.get("engine")
    parts = [f"engine {engine!r}" if engine else "no engine"]
    if build.get("pattern"):
        parts.append(f"pattern {build.get('pattern')!r}")
    return f"build {build.get('id')!r} ({', '.join(parts)})"


def _landed_by(build: Mapping[str, Any], contract: Any) -> List[Mapping[str, Any]]:
    """The exposes ``build`` lands, read as its runner reads them; none for a build that its
    runner refuses because the contract does not say which."""
    if not isinstance(contract, Mapping):
        return []
    try:
        if str(build.get("pattern") or "").strip().lower() == "acquisition":
            from ..build_runners._acquisition_common import landed_exposes

            engine = str(get_build_engine(build) or "").strip().lower().replace("_", "-")
            run = SimpleNamespace(contract=contract, build_id=build.get("id") or "unknown")
            return list(landed_exposes(run, engine))
        return list(build_output_exposes(contract, build))
    except BuildOutputsError:
        return []


def _rules_not_applied(build: Mapping[str, Any], contract: Any) -> str:
    """:func:`~fluid_build.build_runners._masking.rules_not_applied` of a DuckDB acquisition
    build, or why one of its rules cannot be read."""
    from ..build_runners._masking import MaskingPolicyError, rules_not_applied

    if not is_duckdb_acquisition_build(build):
        return ""
    try:
        return rules_not_applied(_landed_by(build, contract))
    except MaskingPolicyError as exc:
        return str(exc)


#: The loaders whose rows reach a local output as the source has them, when forge configures the
#: source: nothing in the build treats a column.
_PLAIN_LOADERS = ("dlt", "meltano", "airbyte")

#: Whether a local output with masking that such a loader writes is refused. ``False`` makes it a
#: note, as on AWS and GCP.
REFUSE_PLAIN_LOADERS = True


def _may_treat(build: Mapping[str, Any]) -> bool:
    """Whether something in ``build`` can treat a column before it lands: anything but a plain
    loader, a dlt source module of the author's own, and stream maps in the settings of a Singer
    tap."""
    if str(build.get("pattern") or "").strip().lower() != "acquisition":
        return True
    engine = str(get_build_engine(build) or "").strip().lower()
    if engine not in _PLAIN_LOADERS:
        return True
    properties = build.get("properties")
    properties = properties if isinstance(properties, Mapping) else {}
    settings = properties.get(engine)
    if engine == "dlt" and isinstance(settings, Mapping) and settings.get("source_module"):
        return True
    source = properties.get("source")
    connection = source.get("connection") if isinstance(source, Mapping) else None
    return (
        engine == "meltano"
        and isinstance(connection, Mapping)
        and bool(connection.get("stream_maps"))
    )


def _loads_locally(build: Mapping[str, Any], exposure: Mapping[str, Any]) -> bool:
    """Whether ``exposure`` is a local output and ``build`` one that neither masks at landing nor
    is run by the local provider, which checks what it writes (``planner.local_masking``)."""
    from ..providers.local.planner import _binding_is_local, _writes_locally

    return (
        _binding_is_local(exposure)
        and not is_duckdb_acquisition_build(build)
        and not _writes_locally(build)
    )


def plain_loader_problem(build: Mapping[str, Any], contract: Any) -> Optional[str]:
    """Why ``build`` may not write its local outputs, or ``None``: it is a plain loader and one
    of them declares masking, which nothing would apply. ``fluid validate``, the gate of the
    commands that plan or apply, and the dispatcher of the acquisition runners ask here."""
    if not REFUSE_PLAIN_LOADERS or _may_treat(build):
        return None
    named = []
    for exposure in _landed_by(build, contract):
        columns = declared_masking_columns(exposure)
        if columns is not None and _loads_locally(build, exposure):
            named.append(f"{exposure.get('exposeId')} ({', '.join(columns)})")
    if not named:
        return None
    return (
        f"{describe_writer(build)} lands its rows as the source has them, and nothing would apply "
        f"policy.privacy.masking of {', '.join(named)}. Land each masked output with an "
        "acquisition build on DuckDB of its own, which masks at landing."
    )


def masking_errors(contract: Any) -> List[str]:
    """One line for each build that would drop a masking rule of one of its outputs, which its
    runner refuses: ``fluid validate`` and every command that plans or applies say it before."""
    builds = contract.get("builds") if isinstance(contract, Mapping) else None
    found: List[str] = []
    for position, build in enumerate(builds if isinstance(builds, list) else []):
        if not isinstance(build, Mapping):
            continue
        reason = _rules_not_applied(build, contract)
        if reason:
            found.append(f"builds[{position}]: build {str(build.get('id'))!r}: {reason}")
        problem = plain_loader_problem(build, contract)
        if problem:
            found.append(f"builds[{position}]: {problem}")
    return found


def masking_unapplied_reason(
    exposure: Mapping[str, Any], builds: Any, contract: Any = None
) -> Optional[str]:
    """Why no mask would be applied to this expose's rows, or ``None`` when one is.

    ``policy.privacy.masking`` is applied by the DuckDB acquisition runner at landing, before
    the rows leave the machine (``build_runners/_masking.py``), so it holds on a table only
    when every build that writes the table is such a build (``is_duckdb_acquisition_build``).
    A dbt model, another engine, or no build at all writes rows nothing masked. Such a build
    treats the rows of all its outputs with the rules of the first: with the ``contract``
    given, one that would drop a rule is a reason too.
    """
    writers = builds_writing_expose(exposure.get("exposeId"), builds)
    if not writers:
        return "no build writes it, so nothing would apply the mask."
    unmasked = [build for build in writers if not is_duckdb_acquisition_build(build)]
    if not unmasked:
        dropped = [reason for build in writers if (reason := _rules_not_applied(build, contract))]
        return dropped[0] if dropped else None
    return (
        f"{', '.join(describe_writer(build) for build in unmasked)} "
        f"{'writes' if len(unmasked) == 1 else 'write'} it and applies no mask."
    )


#: Where a DuckDB acquisition build lands masked rows: S3 on AWS, a BigQuery load on GCP.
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
    """``aws`` or ``gcp`` for a binding one of those emitters writes, else ``None``.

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
    """Whether a build that writes the expose applies its masking: some build writes it, and
    every writer is one that does."""
    return bool(writers) and masking_unapplied_reason(exposure, builds) is None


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
        ", or land it with an acquisition build on DuckDB where the platform has one; "
        "fluid verify checks the landed values."
    )
    note = (
        f"exposes[{exposure.get('exposeId') or index}]: {cloud} does not apply the declared "
        f"policy.privacy.masking{named}. {who}; fluid verify checks the landed values."
        + _ACQUISITION_HINT
    )
    return note, fix


def _local_finding(
    index: int, exposure: Mapping[str, Any], columns: Sequence[str], contract: Mapping[str, Any]
) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` for a local expose whose masking the build that writes it may apply, which
    forge-cli cannot know. One that certainly does not is refused (:func:`masking_errors`)."""
    builds = contract.get("builds")
    noted = [
        build
        for build in (builds if isinstance(builds, list) else [])
        if isinstance(build, Mapping)
        and (_may_treat(build) or not REFUSE_PLAIN_LOADERS)
        and _loads_locally(build, exposure)
        and any(landed is exposure for landed in _landed_by(build, contract))
    ]
    if not noted:
        return None
    return _unapplied_text(index, exposure, "the local target", columns, noted)


#: The ids of the hook that sounds as if it changed values; ``tokenize`` is its old name.
_TOKENIZE_HOOKS = ("tokenize_pii", "tokenize")


def _hook_finding(index: int, build: Any) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` for a build whose ``preLand`` names ``tokenize_pii``, which only looks."""
    properties = build.get("properties") if isinstance(build, Mapping) else None
    names = properties.get("preLand") if isinstance(properties, Mapping) else None
    named = [n for n in names if n in _TOKENIZE_HOOKS] if isinstance(names, list) else []
    if not named:
        return None
    fix = "Declare policy.privacy.masking with the strategy tokenize for each column to change."
    return (
        f"builds[{index}].properties.preLand: {named[0]} names the columns that look like personal "
        f"data, in a sample of the landed rows. It changes no value. {fix}",
        fix,
    )


#: The targets that refuse a declared mask nothing applies, so a note would say it twice.
_REFUSING_CLOUDS = ("snowflake", "databricks")


def _outside_producer(exposure: Mapping[str, Any]) -> Optional[str]:
    """Who writes the records of an expose marked ``producer: {kind: external}``, for a message;
    ``None`` without the marker. No build writes such an expose, whatever its ``outputs`` leave
    open: the schema refuses the marker beside a build that names it."""
    if not declares_external_producer(exposure):
        return None
    system = (get_expose_producer(exposure) or {}).get("system")
    named = f" ({excerpt(system)})" if isinstance(system, str) and system else ""
    return f"the producer outside forge-cli that writes this expose{named}"


def _elsewhere_finding(
    index: int, exposure: Mapping[str, Any], columns: Sequence[str], builds: Any
) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` for an expose on a target that forge-cli never masks for: a topic, a
    pgvector or Postgres table, Azure, or ``other``, and one on any target whose records a
    producer outside forge-cli writes. A DuckDB acquisition build that names one lands its file
    only, and another stage delivers the port from it."""
    from .provider_match import is_cloud

    binding = exposure.get("binding")
    platform = binding.get("platform") if isinstance(binding, Mapping) else None
    if not isinstance(platform, str) or any(is_cloud(binding, c) for c in _REFUSING_CLOUDS):
        return None
    writers = [
        build
        for build in builds_writing_expose(exposure.get("exposeId"), builds)
        if not is_duckdb_acquisition_build(build)
    ]
    who = _outside_producer(exposure) or (
        "the build that writes this expose" if writers else "whatever delivers its rows"
    )
    named = f" ({', '.join(columns)})" if columns else ""
    fix = f"Treat these columns in {who}, and look at the delivered values."
    return (
        f"exposes[{exposure.get('exposeId') or index}]: nothing in forge-cli applies the declared "
        f"policy.privacy.masking{named} on {platform.strip().lower()}. {fix}",
        fix,
    )


def _expose_finding(
    index: int, exposure: Any, contract: Mapping[str, Any]
) -> Optional[Tuple[str, str]]:
    """``(note, fix)`` when ``exposure`` declares masking that nothing applies: a cloud table, or
    a local output of a build that may treat the columns itself."""
    if not isinstance(exposure, Mapping):
        return None
    columns = declared_masking_columns(exposure)
    if columns is None:
        return None
    if declares_external_producer(exposure):
        return _elsewhere_finding(index, exposure, columns, contract.get("builds"))
    cloud = _noted_cloud(exposure.get("binding"))
    if cloud is None:
        from ..providers.local.planner import _binding_is_local

        if _binding_is_local(exposure):
            return _local_finding(index, exposure, columns, contract)
        return _elsewhere_finding(index, exposure, columns, contract.get("builds"))
    builds = contract.get("builds")
    writers = builds_writing_expose(exposure.get("exposeId"), builds)
    if _is_applied(exposure, cloud, writers, builds):
        return None
    return _unapplied_text(index, exposure, cloud, columns, writers)


def masking_findings(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(note, fix)`` for each AWS or GCP expose whose declared masking nothing applies, and for
    each local one whose build may apply it itself. One on any other target gets a note too
    (:func:`_elsewhere_finding`).

    ``policy.privacy.masking`` holds on a cloud table only when forge-cli's DuckDB acquisition
    runner lands it. So an expose is reported when no build in the contract writes it, or when
    any build writing it is not such a build (:func:`masking_unapplied_reason`). Databricks and
    Snowflake are not here: they refuse the declaration.

    A note, not a warning: the contract is accepted and the module is emitted as before, and
    ``fluid validate --strict`` (which ``fluid ship`` runs) does not fail on a note. A build
    whose ``preLand`` names ``tokenize_pii`` gets one too: the hook changes no value.
    """
    builds = contract.get("builds")
    found = [
        _expose_finding(index, exposure, contract)
        for index, exposure in enumerate(contract.get("exposes") or [])
    ]
    found += [_hook_finding(index, build) for index, build in enumerate(builds or [])]
    return [finding for finding in found if finding is not None]


def masking_notes(contract: Mapping[str, Any]) -> List[str]:
    """The note text of each :func:`masking_findings` entry."""
    return [note for note, _fix in masking_findings(contract)]
