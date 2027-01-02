# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The warehouse each Snowflake build of a run uses.

First that applies: ``--warehouse``; the build's ``computeClass``; the warehouse the contract
names (:func:`fluid_build.compute_policy.contract_warehouse`); the policy's default class;
``COMPUTE_WH``. That order is the policy's: without a policy file the settings are resolved as
they were before (``providers/snowflake/util/config.py``), and only ``--warehouse`` changes them.

The policy is the workspace's for a contract file and the bundle's own for a bundle. A saved plan
reads no policy: it runs on what ``attribution.compute`` records.

Only the builds a runner applies a class to take part (:func:`runner_kind`): inline SQL on
Snowflake and dbt.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from fluid_build import compute_policy as cp
from fluid_build._errors import spell

__all__ = ["DBT", "SQL", "BuildCompute", "prepare_run", "runner_kind"]

SQL = "sql"
DBT = "dbt"

_WAREHOUSE_VARIABLES = ("SNOWFLAKE_WAREHOUSE", "SF_WAREHOUSE")
_FALLBACK = "COMPUTE_WH"


def runner_kind(build: Mapping[str, Any]) -> Optional[str]:
    """:data:`SQL` or :data:`DBT` for a build whose runner applies a compute class, else
    ``None``. The order of the tests is the order ``run_builds_from_args`` dispatches in."""
    from fluid_build.build_runners import base

    if not cp.runs_on_snowflake(build):
        return None
    if (
        base.is_externally_run_build(build)
        or base._runs_outside_forge_continuously(build)
        or base.is_acquisition_build(build)
        or base.is_spark_job_build(build)
    ):
        return None
    if base.is_embedded_sql_build(build):
        return SQL if base.embedded_sql_platform(build) == "snowflake" else None
    return DBT if base.is_dbt_build(build) else None


@dataclass(frozen=True)
class BuildCompute:
    """What one build of this run runs on, when a policy, a plan's record or ``--warehouse``
    decided it."""

    build: str
    runner: str
    warehouse: str
    #: Where the warehouse came from, as a message says it.
    source: str
    #: A policy or a plan's record decided, so the session takes the tag and the timeouts.
    session: bool = False
    query_tag: Optional[str] = None
    class_name: Optional[str] = None
    statement_timeout: Optional[int] = None
    queued_timeout: Optional[int] = None
    #: What to say when the build runs, about the warehouse it runs on.
    warnings: Tuple[str, ...] = ()
    #: The line ``--warehouse`` prints.
    line: Optional[str] = None
    #: What to say when the build runs, whatever warehouse it lands on.
    notes: Tuple[str, ...] = ()

    def session_params(self) -> Dict[str, Any]:
        if not self.session:
            return {}
        params: Dict[str, Any] = {"QUERY_TAG": self.query_tag}
        if self.statement_timeout is not None:
            params["STATEMENT_TIMEOUT_IN_SECONDS"] = self.statement_timeout
        if self.queued_timeout is not None:
            params["STATEMENT_QUEUED_TIMEOUT_IN_SECONDS"] = self.queued_timeout
        return params

    def dbt_profile(self) -> Dict[str, str]:
        """What the generated dbt profile takes. A dbt profile has no session parameters, so
        dbt gets the warehouse and the query tag only."""
        fields = {"warehouse": self.warehouse}
        if self.session and self.query_tag:
            fields["query_tag"] = self.query_tag
        return fields

    def environment(self) -> Dict[str, str]:
        return {"SNOWFLAKE_WAREHOUSE": self.warehouse}


def _resources(build: Mapping[str, Any]) -> Mapping[str, Any]:
    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    resources = runtime.get("resources") if isinstance(runtime, Mapping) else None
    return resources if isinstance(resources, Mapping) else {}


def _build_id(contract: Mapping[str, Any], build: Mapping[str, Any]) -> str:
    """The id a decision and a plan record know a build by (its position without one)."""
    builds = contract.get("builds")
    position = next((i for i, b in enumerate(builds or []) if b is build), 0)
    return str(build.get("id") or position)


def _text(value: Any) -> str:
    from fluid_build.providers.snowflake.util.config import _normalize_value

    return str(_normalize_value("warehouse", value) or "")


def _warn_deprecated(
    contract: Mapping[str, Any], builds: Sequence[Mapping[str, Any]], log: logging.Logger
) -> None:
    named = any(_resources(build).get("warehouse") for build in builds) or any(
        isinstance(binding.get("properties"), Mapping) and binding["properties"].get("warehouse")
        for binding, _location in cp.snowflake_bindings(contract)
    )
    if named:
        from fluid_build import _written_places

        log.warning(
            "%s",
            _written_places.text(
                "compute: builds[].execution.runtime.resources.warehouse and "
                "binding.properties.warehouse are deprecated. Name a compute class in "
                "builds[].execution.runtime.resources.computeClass instead.",
                contract,
            ),
        )


def _workspace_policy(
    contract: Mapping[str, Any], source: Any, log: logging.Logger
) -> Optional[cp.ComputePolicy]:
    try:
        path = cp.locate(source)[1]
        return cp.load_policy(path) if path is not None else None
    except cp.ComputePolicyError as exc:
        # A file above the trusted root is not this workspace's.
        if exc.kind == "compute-policy-outside-repository" and not cp.declared_classes(contract):
            log.warning("compute: %s %s", exc, exc.remediation)
            return None
        raise


def _class_of(build: Mapping[str, Any], build_id: str) -> Optional[str]:
    resources = _resources(build)
    if "computeClass" not in resources:
        return None
    value = resources["computeClass"]
    problem = cp._class_name_problem(value)
    if problem is not None:
        raise cp.ComputePolicyError(
            "compute-class-invalid", f"Build {spell(build_id)}: computeClass {problem}."
        )
    return str(value)


def _listed_or_refused(
    policy: cp.ComputePolicy, environment: Optional[str], build_id: str, where: str, name: str
) -> None:
    env = environment or policy.default_environment
    if env is None or env not in policy.environments:
        raise cp.ComputePolicyError(
            "compute-environment-unmapped",
            f"Build {spell(build_id)}: {where} can be checked against {policy.source} only in "
            "an environment it lists.",
            f"Run with --env {' or --env '.join(policy.environments)}.",
        )
    listed = {k.warehouses.get(env, "").upper() for k in policy.snowflake_classes.values()}
    if name.upper() not in listed:
        raise cp.ComputePolicyError(
            "compute-warehouse-unlisted",
            f"Build {spell(build_id)}: warehouse {spell(name)} ({where}) is not one "
            f"{policy.source} lists for '{env}'.",
            "Name a compute class instead, or a warehouse the policy lists.",
        )


def _from_contract(
    contract: Mapping[str, Any], build: Mapping[str, Any], made: BuildCompute, flagged: bool = False
) -> Tuple[Optional[BuildCompute], bool]:
    """``(the decision or None, whether the field is a deprecated one)``. A value that is no
    warehouse name is refused, unless ``--warehouse`` decides (``flagged``); the message holds
    the field, never the value."""
    own = cp.contract_warehouse(contract, build)
    if own is None:
        return None, False
    warehouse = _text(own.value)
    if not cp._WAREHOUSE_NAME.fullmatch(warehouse):
        if flagged:
            return made, own.deprecated
        raise cp.ComputePolicyError(
            "compute-warehouse-unusable",
            f"Build {spell(made.build)}: what {own.where} holds is not a warehouse name "
            "(letters, digits, _ and $, starting with a letter or _).",
            "Write a warehouse name there, or name a compute class instead.",
        )
    return replace(made, warehouse=warehouse, source=own.where), own.deprecated


def _fallback(made: BuildCompute, why: str) -> BuildCompute:
    return replace(
        made,
        warehouse=_FALLBACK,
        source="no class and no default",
        warnings=(f"Build {spell(made.build)}: running on {_FALLBACK}, because {why}",),
    )


def _by_policy(
    policy: cp.ComputePolicy,
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    made: BuildCompute,
    environment: Optional[str],
    flagged: bool,
) -> BuildCompute:
    named = _class_of(build, made.build)
    if named is None:
        own, deprecated = _from_contract(contract, build, made, flagged)
        if own is not None:
            if deprecated and not flagged:
                _listed_or_refused(policy, environment, made.build, own.source, own.warehouse)
            return own
        if policy.snowflake_default_class is None:
            return _fallback(
                made,
                f"it names no computeClass and {policy.source} has no defaultClass. Set "
                "snowflake.defaultClass there.",
            )
    if named is None and flagged:
        # --warehouse decides, so an environment the policy does not list stops nothing. The
        # timeouts are the default class's in every environment.
        klass = policy.snowflake_classes[str(policy.snowflake_default_class)]
        warehouse = klass.warehouses.get(environment or policy.default_environment or "", "")
    else:
        klass, env = cp.resolve(policy, named, environment)
        warehouse = klass.warehouses[env]
    return replace(
        made,
        warehouse=warehouse,
        source=f"{'compute class' if named else 'default class'} {klass.name}",
        class_name=klass.name,
        statement_timeout=klass.statement_timeout_seconds,
        queued_timeout=klass.statement_queued_timeout_seconds,
    )


def _plan_rows(plan_data: Mapping[str, Any]) -> Optional[Dict[str, Mapping[str, Any]]]:
    attribution = plan_data.get("attribution")
    rows = attribution.get("compute") if isinstance(attribution, Mapping) else None
    if not isinstance(rows, list):
        return None
    return {str(row.get("build")): row for row in rows if isinstance(row, Mapping)}


def _is_older_plan(plan_data: Mapping[str, Any]) -> bool:
    """A plan of fluid 0.55.0 or earlier, which knew no warehouse to record. Later ones have a
    ``contentDigest``, under the ``planDigest`` too, and record what a policy answered."""
    from fluid_build.forge.core.plan_digest import CONTENT_DIGEST_FIELD

    return CONTENT_DIGEST_FIELD not in plan_data and _plan_rows(plan_data) is None


#: What ``--warehouse`` answers for, where a build names no class: the policy is sound, and has no
#: warehouse for this environment. :func:`_by_plan` refuses a build that names one.
_NO_ENVIRONMENT = ("compute-environment-none", "compute-environment-unmapped")


def _refuse_unresolved(plan_data: Mapping[str, Any], flagged: bool) -> None:
    attribution = plan_data.get("attribution")
    kind = attribution.get("computeUnresolved") if isinstance(attribution, Mapping) else None
    if kind is not None and not (flagged and kind in _NO_ENVIRONMENT):
        raise cp.ComputePolicyError(
            "compute-plan-unrecorded",
            "The plan records no warehouse, because the compute policy could not answer when it "
            f"was made ({spell(str(kind))}).",
            "Plan again where the compute policy answers for this environment.",
        )


def _by_plan(
    rows: Optional[Dict[str, Mapping[str, Any]]],
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    made: BuildCompute,
    environment: Optional[str],
    flagged: bool,
) -> Optional[BuildCompute]:
    named = _class_of(build, made.build)
    row = (rows or {}).get(made.build)
    if row is None:
        if named is not None:
            raise cp.ComputePolicyError(
                "compute-plan-unrecorded",
                f"Build {spell(made.build)}: the plan records no warehouse for compute class "
                f"{spell(named)}.",
                "Plan again where the compute policy answers for this environment.",
            )
        if rows is None:
            return None
        own, _deprecated = _from_contract(contract, build, made, flagged)
        return own or _fallback(made, "the plan records no default class for it.")
    warehouse, timeout = row.get("warehouse"), row.get("statementTimeoutSeconds")
    queued = row.get("statementQueuedTimeoutSeconds")
    class_name = row.get("class")
    if (
        not isinstance(warehouse, str)
        or not cp._WAREHOUSE_NAME.fullmatch(warehouse)
        or not isinstance(class_name, str)
        or (named is not None and class_name != named)
        or not all(value is None or type(value) is int for value in (timeout, queued))
    ):
        raise cp.ComputePolicyError(
            "compute-plan-unusable",
            f"Build {spell(made.build)}: the plan's compute record cannot be used.",
            "Plan again.",
        )
    if environment and row.get("environment") != environment:
        raise cp.ComputePolicyError(
            "compute-plan-environment",
            f"Build {spell(made.build)}: the plan records its warehouse for environment "
            f"{spell(str(row.get('environment')))}, and this run is for {spell(environment)}.",
            f"Plan again with --env {environment}.",
        )
    return replace(
        made,
        warehouse=warehouse,
        source=f"the plan's record of class {spell(class_name)}",
        class_name=class_name,
        statement_timeout=timeout,
        queued_timeout=queued,
    )


def _timeout_note(chosen: BuildCompute, recorded: bool) -> Tuple[str, ...]:
    """What a dbt build's run says about its class's timeouts, which dbt cannot apply."""
    if chosen.runner != DBT or chosen.class_name is None:
        return ()
    timeouts = [t for t in (chosen.statement_timeout, chosen.queued_timeout) if t is not None]
    # A plan records no timeout for a dbt build, so what the class sets is not known from it.
    if not timeouts and not recorded:
        return ()
    return (
        f"Build {spell(chosen.build)}: dbt does not apply the statement timeout of compute class "
        f"{spell(chosen.class_name)}. A timeout set on the warehouse or the user does.",
    )


def _ignored_variable(chosen: BuildCompute, policy: cp.ComputePolicy) -> Tuple[str, ...]:
    for name in _WAREHOUSE_VARIABLES:
        value = (os.environ.get(name) or "").strip()
        if value and value.upper() != chosen.warehouse.upper():
            return (
                f"Build {spell(chosen.build)}: {name} is not used, because {policy.source} "
                f"decides the warehouse: running on {spell(chosen.warehouse)} "
                f"({chosen.source}).",
            )
    return ()


def _flagged(
    made: BuildCompute, chosen: Optional[BuildCompute], flag: str, recorded: bool
) -> BuildCompute:
    """``chosen`` with the warehouse of ``--warehouse``: the class's timeouts stay. What a plan
    or a release records is named beside it when it is another warehouse."""
    base = chosen or made
    line = f"Build {spell(made.build)}: running on {spell(flag)}, from --warehouse"
    known = chosen.warehouse.upper() if chosen is not None else ""
    if recorded and chosen is not None and known not in ("", flag.upper()):
        line += f", not on {spell(chosen.warehouse)} from {chosen.source}"
    return replace(
        base, warehouse=flag, source="--warehouse", warnings=(line + ".",), line=line + "."
    )


def prepare_run(
    *,
    contract: Mapping[str, Any],
    builds: Sequence[Mapping[str, Any]],
    source: Any,
    plan_data: Optional[Mapping[str, Any]],
    environment: Optional[str],
    flag: Optional[str],
    log: logging.Logger,
) -> Dict[int, BuildCompute]:
    """The decision for each build of ``builds`` that a policy, a plan's record or
    ``--warehouse`` decides, by ``id(build)``; a build that is not in it runs as it did before.

    ``source`` is the input of the run: a contract file or a bundle. ``plan_data`` is the plan
    when the input is one. ``environment`` is the run's (its overlay, and the query tag); the
    class is looked up in it, else in the policy's default environment.

    Raises :class:`~fluid_build.compute_policy.ComputePolicyError`, before any build runs, when
    a warehouse cannot be told, and :class:`ValueError` for a bundle that fails its check."""
    wanted = [(build, kind) for build in builds for kind in [runner_kind(build)] if kind]
    if flag is not None and not flag.strip():
        raise cp.ComputePolicyError("compute-warehouse-empty", "--warehouse names no warehouse.")
    if not wanted:
        if flag is not None:
            log.warning(
                "compute: --warehouse was not used: no build of this run takes a warehouse "
                "from it."
            )
        return {}
    _warn_deprecated(contract, [build for build, _ in wanted], log)

    rows: Optional[Dict[str, Mapping[str, Any]]] = None
    policy: Optional[cp.ComputePolicy] = None
    is_plan = plan_data is not None
    is_bundle = not is_plan and str(source).lower().endswith((".tgz", ".tar.gz"))
    if is_plan:
        _refuse_unresolved(plan_data, flag is not None)
        rows = _plan_rows(plan_data)
    elif is_bundle:
        from fluid_build.compute_snapshot import read_bundle_policy

        policy = read_bundle_policy(source)
    else:
        policy = _workspace_policy(contract, source, log)

    from fluid_build.providers.snowflake.util.config import query_tag

    older = is_plan and _is_older_plan(plan_data)
    tag = query_tag(contract, environment)
    lookup_environment = environment
    decided: Dict[int, BuildCompute] = {}
    for build, kind in wanted:
        made = BuildCompute(
            build=_build_id(contract, build), runner=kind, warehouse="", source="", query_tag=tag
        )
        chosen: Optional[BuildCompute] = None
        named = _class_of(build, made.build) if older else None
        if named is not None:
            log.warning(
                "compute: Build %s: compute class %s is not applied, because the plan was made by "
                "an older fluid, which records no warehouse. Plan again to apply it.",
                spell(made.build),
                spell(named),
            )
        elif is_plan:
            chosen = _by_plan(rows, contract, build, made, lookup_environment, flag is not None)
        elif policy is not None:
            chosen = _by_policy(policy, contract, build, made, lookup_environment, flag is not None)
        elif not is_bundle and _class_of(build, made.build) is not None:
            raise cp.ComputePolicyError(
                "compute-policy-missing",
                f"Build {spell(made.build)}: computeClass needs {cp.POLICY_FILENAME} at the "
                "workspace root, and none was found.",
                "Add one, or remove computeClass.",
            )
        elif is_bundle and policy is None and _class_of(build, made.build) is not None:
            log.warning(
                "compute: Build %s: compute class %s is not applied, because the bundle "
                "carries no compute policy. Build it again with fluid bundle.",
                spell(made.build),
                spell(str(_class_of(build, made.build))),
            )
        if chosen is not None:
            chosen = replace(chosen, session=True)
            chosen = replace(chosen, notes=_timeout_note(chosen, is_plan))
        if flag is not None:
            chosen = _flagged(made, chosen, flag.strip(), is_plan or is_bundle)
        elif chosen is not None and policy is not None:
            chosen = replace(chosen, warnings=chosen.warnings + _ignored_variable(chosen, policy))
        if chosen is not None:
            decided[id(build)] = chosen
    return decided
