# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where one ``fluid apply`` writes, asked of ``contract.sovereignty`` once, before it starts.

What the policy finds is ``iac/placement.py``'s. This is what a run writes: the module of one
cloud, the exposes of the builds the mode runs, on whatever cloud they are, a region one of those
builds names itself, and the exposes of the Spark jobs that every apply starts.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Collection, FrozenSet, List, Mapping, Optional, Set


def check_run_placement(
    contract: Mapping[str, Any],
    logger: logging.Logger,
    *,
    module: Optional[str],
    written: Optional[FrozenSet[str]],
    job_first: bool = False,
    plan: Optional[Mapping[str, Any]] = None,
    builds: Collection[str] = (),
    own_profile: Collection[str] = (),
) -> None:
    """Refuse a run that writes where the policy does not allow, and log once what does not
    refuse (``iac.placement.refuse_blocked_run``, which has the arguments). ``plan`` is the record
    of the saved OpenTofu plan it applies; what does not refuse there, its apply says.

    Raises:
        SovereigntyViolationError: naming each place, the policy and what to write.
    """
    if not contract.get("sovereignty"):
        return
    from fluid_build.iac.placement import refuse_blocked_run

    from .plan import filled_placement_view

    view = filled_placement_view(contract)
    holds = module == "aws" and registers_schemas(contract)
    if module and plan is not None:
        from ._apply_opentofu_engine import refuse_blocked_record

        refuse_blocked_record(view, module, plan, holds=holds, job_first=job_first)
    for finding in refuse_blocked_run(
        view,
        module=module,
        written=written,
        job_first=job_first,
        holds=holds,
        builds=builds,
        own_profile=own_profile,
    ):
        logger.warning(finding)


def note_maintained_placement(
    contract: Mapping[str, Any], logger: logging.Logger, *, expose_id: Optional[str]
) -> None:
    """``--mode maintain``: log what the policy finds about the tables it maintains, and refuse
    nothing. The table is there already, and its maintenance also removes expired data, which a
    refusal would keep."""
    from fluid_build._console import one_line
    from fluid_build._errors import SovereigntyViolationError, spell
    from fluid_build.maintenance.spec import read_maintenance

    tables, _errors = read_maintenance(contract)
    maintained = frozenset(
        table.expose_id
        for table in tables
        if table.backend == "spark" and expose_id in (None, table.expose_id)
    )
    try:
        check_run_placement(contract, logger, module=None, written=maintained)
    except SovereigntyViolationError as exc:
        logger.warning(one_line(spell(f"{exc.what}. --mode maintain runs all the same.")))


def registers_schemas(contract: Mapping[str, Any]) -> bool:
    """Whether the AWS module holds the Glue registry schemas of a Kafka expose: they go to the
    module's region, whatever expose names one."""
    from fluid_build.schema_registry.kinds import get_kind
    from fluid_build.schema_registry.reference import RegistryShapeError, produced_subjects

    try:
        subjects = produced_subjects(contract)
        return any(get_kind(s.ref.kind).registering_cloud == "aws" for s in subjects)
    except RegistryShapeError:
        return False  # the module's to refuse


def written_by_jobs(
    contract: Mapping[str, Any], *, build_id: Optional[str] = None, streams_only: bool = False
) -> Optional[FrozenSet[str]]:
    """The exposes that the contract's Spark builds write, ``None`` for every one: a build that
    names no output, or builds that cannot be read, which their compile reports."""
    from fluid_build.build_runners.spark._desired import spark_builds
    from fluid_build.spark.compiler import runs_to_completion

    try:
        builds = spark_builds(contract, build_id)
    except ValueError:
        return None
    return _outputs(contract, [b for b in builds if not (streams_only and runs_to_completion(b))])


def written_by_builds(
    contract: Mapping[str, Any], *, build_id: Optional[str] = None
) -> Optional[FrozenSet[str]]:
    """The exposes that the builds and the Spark jobs of a build mode write (``--build-id``: that
    build's). A build that another platform runs is passed over, as the run passes it over."""
    run = _outputs(contract, builds_that_run(contract, build_id=build_id))
    jobs = written_by_jobs(contract, build_id=build_id)
    return None if run is None or jobs is None else run | jobs


def builds_that_run(
    contract: Mapping[str, Any], *, build_id: Optional[str] = None
) -> List[Mapping[str, Any]]:
    """The builds a build mode starts here (``--build-id``: that one)."""
    from fluid_build.build_runners.base import _runs_outside_forge_continuously
    from fluid_build.util.contract import is_externally_run_build

    return [
        build
        for build in contract.get("builds") or []
        if isinstance(build, Mapping)
        and build_id in (None, build.get("id"))
        and not is_externally_run_build(build)
        and not _runs_outside_forge_continuously(dict(build))
    ]


def with_a_profile_of_their_own(
    builds: Collection[Mapping[str, Any]], folder: Path
) -> List[Mapping[str, Any]]:
    """The dbt ones of ``builds`` that read a ``profiles.yml`` forge-cli does not write: the
    operator's (``DBT_PROFILES_DIR``) or one in the dbt project, for a contract in ``folder``. A
    variable that a written profile would take says nothing about where those run."""
    from fluid_build.build_runners.base import is_dbt_build
    from fluid_build.build_runners.dbt.runner import resolve_dbt_project_path

    out: List[Mapping[str, Any]] = []
    for build in builds:
        if not is_dbt_build(dict(build)):
            continue
        project = resolve_dbt_project_path(folder / "contract.fluid.yaml", dict(build))
        folders = (project / "config" / "dbt", project) if project else ()
        if os.getenv("DBT_PROFILES_DIR") or any((f / "profiles.yml").exists() for f in folders):
            out.append(build)
    return out


def written_here(contract: Mapping[str, Any]) -> Optional[FrozenSet[str]]:
    """The exposes that an apply of the local provider writes: the ones it lands, all but those
    that something outside forge-cli, or a profile run, writes (as ``cli/_mixed_providers.py``
    reads them), and the ones of the Spark jobs that it starts."""
    from fluid_build.data_profile import is_profile
    from fluid_build.util.contract import get_expose_id, written_outside_forge

    exposes = [e for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
    landed = frozenset(
        str(get_expose_id(e))
        for e in exposes
        if not is_profile(e) and not written_outside_forge(contract, get_expose_id(e))
    )
    jobs = written_by_jobs(contract)
    return None if jobs is None else landed | jobs


def _outputs(contract: Mapping[str, Any], builds: List[Any]) -> Optional[FrozenSet[str]]:
    from fluid_build.util.contract import BuildOutputsError, build_output_exposes

    out: Set[str] = set()
    for build in builds:
        try:
            out.update(str(e.get("exposeId")) for e in build_output_exposes(contract, build))
        except BuildOutputsError:
            return None  # any of them, for all this contract says
    return frozenset(out)
