# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where the tasks of a generated schedule run: the cloud, project, region and defaults.

``fluid generate schedule``, ``fluid export`` and ``fluid validate`` read it here, so that they
agree. It comes from the contract's bindings and the operator's environment, and nothing is filled
in that neither of them names.
"""

from __future__ import annotations

import os
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

from fluid_build._gcp_project import PROJECT_ENV
from fluid_build.cli._common import (
    resolve_env_templates_in_contract,
    resolve_provider_from_contract,
)

#: The clouds whose operations a schedule's tasks name.
_SCHEDULED_CLOUDS = ("aws", "gcp", "snowflake")
#: Settings of a binding that a schedule runs in. Two exposes may sit in two databases, so those
#: are left out when they differ; two projects or regions are two places, and that is refused.
_ONE_PLACE = ("project", "region")
_ONE_DEFAULT = ("database", "warehouse")
#: All of them: skipped by a caller that asks for the cloud alone.
SETTINGS = (*_ONE_PLACE, *_ONE_DEFAULT)


#: The variables a provider reads for a setting, by cloud: what the operator names wins over a
#: default, and, for a contract that writes its ``provider``, over the bindings too.
_NAMED_BY_ENV: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "aws": {"region": ("AWS_DEFAULT_REGION", "AWS_REGION")},
    "gcp": {
        "project": PROJECT_ENV,
        "region": ("FLUID_REGION", "GOOGLE_CLOUD_REGION"),
    },
    "snowflake": {"database": ("SNOWFLAKE_DATABASE",), "warehouse": ("SNOWFLAKE_WAREHOUSE",)},
}


def named_by_the_environment(cloud: str) -> Set[str]:
    """The settings of ``cloud`` that the operator's environment names."""
    return {
        key
        for key, names in _NAMED_BY_ENV.get(cloud, {}).items()
        if any(os.environ.get(name) for name in names)
    }


def schedule_target(
    contract: Dict[str, Any],
    provider: Optional[str] = None,
    *,
    strict: bool = True,
    skip: Collection[str] = (),
) -> Tuple[str, Dict[str, str]]:
    """``(cloud, settings)`` the contract's ``orchestration.tasks`` run in, from its bindings.

    ``provider`` names the cloud when the caller already has it (a flag). Otherwise it is the one
    the exposes are bound to; ``""`` when they name none of aws, gcp and snowflake. ``settings``
    holds the project, region, database and warehouse those bindings agree on, with
    ``{{ env.X }}`` read from the environment. A Snowflake account is never among them: a job
    sends the operator's own login to it, so only the operator names it. Settings in ``skip`` are
    not read, and so cannot disagree.

    Raises ``ValueError`` when the exposes are bound to two clouds, projects or regions: the tasks
    of one file run in one, and picking the first would send them to the wrong place. ``strict``
    off is for ``fluid validate``, which leaves an unset variable to the run.
    """
    from fluid_build.providers import resolve_retired_platform

    bound: Dict[str, List[Tuple[str, Any]]] = {}
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        binding = expose.get("binding") if isinstance(expose, dict) else None
        platform = binding.get("platform") if isinstance(binding, dict) else None
        cloud = str(resolve_retired_platform(platform) or "").strip().lower() if platform else ""
        if binding and cloud in _SCHEDULED_CLOUDS:
            name = str(expose.get("exposeId") or f"#{index + 1}")
            bound.setdefault(cloud, []).append((name, binding.get("location")))
    cloud = str(provider or "").strip().lower()
    if not cloud:
        if len(bound) > 1:
            named = "; ".join(
                f"{found}: {', '.join(name for name, _ in places)}"
                for found, places in sorted(bound.items())
            )
            raise ValueError(
                f"The exposes are bound to {len(bound)} clouds ({named}), and the tasks of one "
                "schedule run on one. Split the contract by cloud, or remove orchestration.tasks "
                "and give each build a cron trigger (execution.trigger): its DAG runs "
                "`fluid apply`, whatever the cloud."
            )
        cloud = next(iter(bound), "")
    return cloud, _agreed_settings(cloud, bound.get(cloud, []), strict, skip)


def _agreed_settings(
    cloud: str, places: List[Tuple[str, Any]], strict: bool, skip: Collection[str]
) -> Dict[str, str]:
    values: Dict[str, Dict[str, List[str]]] = {}
    for name, location in places:
        kept = {
            key: location[key]
            for key in (*_ONE_PLACE, *_ONE_DEFAULT)
            if key not in skip and isinstance(location, dict) and location.get(key)
        }
        kept = resolve_env_templates_in_contract(
            kept, purpose="the generated schedule", unset="error" if strict else "defer"
        )
        for key, value in kept.items():
            if "{{" not in str(value):
                values.setdefault(key, {}).setdefault(str(value), []).append(name)
    for key in _ONE_PLACE:
        if len(values.get(key, {})) > 1:
            named = "; ".join(f"{v}: {', '.join(names)}" for v, names in values[key].items())
            raise ValueError(
                f"The {cloud} exposes are bound to {len(values[key])} {key}s ({named}), and the "
                f"tasks of one schedule run in one. Split the contract by {key}."
            )
    return {key: next(iter(found)) for key, found in values.items() if len(found) == 1}


def with_schedule_provider(contract: Dict[str, Any], *, strict: bool = True) -> Dict[str, Any]:
    """``contract`` with the ``provider`` its ``orchestration.tasks`` run on.

    The schedule engines pick a task's code by ``contract["provider"]``, a key no schema has. One
    that is written wins, and the bindings then only replace a made-up default: what the
    environment names stays in effect, as before. Otherwise the cloud is the one of
    :func:`schedule_target`, and for a contract bound to none what
    :func:`resolve_provider_from_contract` says. The settings stand in for
    ``metadata.gcp_project`` and the like where the contract sets none.
    """
    written = str(contract.get("provider") or "")
    metadata = contract.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    cloud = written.strip().lower()
    skip = {key for key in (*_ONE_PLACE, *_ONE_DEFAULT) if metadata.get(f"{cloud}_{key}")}
    if written:
        skip |= named_by_the_environment(cloud)
    cloud, settings = schedule_target(contract, written, strict=strict, skip=skip)
    if not cloud:
        cloud, _location = resolve_provider_from_contract(contract)
    if not cloud:
        return contract
    found = {f"{cloud}_{key}": value for key, value in settings.items()}
    return {**contract, "provider": written or cloud, "metadata": {**found, **metadata}}


def refuse_an_unnamed_region(cloud: str, contract: Dict[str, Any], named: Any) -> None:
    """``ValueError`` when tasks would make or run something in a region nobody ``named``.

    The providers fill in ``us-east-1`` and ``us-central1``. On GCP only a task that makes a
    dataset or a bucket, and names no ``location`` of its own, depends on it."""
    if named or cloud not in ("aws", "gcp"):
        return
    if cloud == "gcp":
        tasks = (contract.get("orchestration") or {}).get("tasks") or []
        made = [
            str(task.get("taskId"))
            for task in tasks
            if isinstance(task, dict)
            and str(task.get("action") or "").split(".")[-1].startswith(("create_", "ensure_"))
            and str(task.get("action") or "").split(".")[1:2] != ["pubsub"]
            and not (isinstance(task.get("params"), dict) and task["params"].get("location"))
        ]
        if not made:
            return
    variables = " or ".join(_NAMED_BY_ENV[cloud]["region"])
    raise ValueError(
        f"No {cloud.upper()} region is named, so the tasks would run in one nobody chose. Set "
        f"location.region of the bindings, or {variables}."
    )
