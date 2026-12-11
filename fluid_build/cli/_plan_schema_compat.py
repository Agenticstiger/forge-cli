# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid plan``'s check of the schema a Kafka topic's subject is about to get.

For a contract the kafka plugin applies, each value schema the module registers is compared
with the version the apply's state holds, under the subject's BACKWARD, FORWARD or FULL mode
(``schema_registry/offline_compat.py``). The registry is not read and no connection to it is
made: the state is the local file, or the backend ``fluid apply`` keeps it in, read with
``tofu show`` (no refresh). Without OpenTofu, a state or an initialised working directory
there is nothing to compare, and the plan goes on: the registry still judges the schema when
``fluid apply`` registers it (and says no).
"""

from __future__ import annotations

import copy
import logging
from typing import Any, List, Mapping

from fluid_build.cli.console import cprint_literal

from ._common import CLIError, resolve_env_templates_in_contract


def check(contract: Mapping[str, Any], args: Any, logger: logging.Logger) -> List[str]:
    """Refuse a break; return the lines to print for what was checked or left to the registry.

    Raises:
        CLIError: ``plan_schema_registry_failed`` naming each column.
    """
    verdicts = _verdicts(contract, args, logger)
    if not verdicts:
        return []  # a contract this check does not apply to loads nothing of it
    from fluid_build.schema_registry.offline_compat import errors_of

    errors = errors_of(verdicts)
    if errors:
        raise CLIError(
            1,
            "plan_schema_registry_failed",
            {
                "errors": errors,
                "message": (
                    f"{len(errors)} schema compatibility check(s) failed against the version "
                    "the apply's state holds; no plan was written. Make the change one the "
                    "subject's mode allows (add a nullable column, or keep a required one), or "
                    "set binding.properties.registry.compatibility for the subject."
                ),
            },
        )
    lines = []
    for verdict in verdicts:
        what = "compatible" if verdict.result == "compatible" else "not checked here"
        lines.append(f"Schema registry: subject {verdict.subject!r} {what}: {verdict.detail}")
        if verdict.warning:
            lines.append(f"Warning: subject {verdict.subject!r}: {verdict.warning}")
    return lines


def _verdicts(contract: Mapping[str, Any], args: Any, logger: logging.Logger) -> List[Any]:
    from fluid_build.iac import get_iac_plugin, resolve_engine

    from .generate_iac import _resolve_provider

    # Decided on the contract as written, before any variable is read: a contract this check
    # does not apply to must plan as it always did, whatever its placeholders.
    try:
        provider = _resolve_provider(contract, getattr(args, "provider", None) or "auto")
    except CLIError:
        return []
    plugin = get_iac_plugin(provider)
    if (
        plugin is None
        or not getattr(plugin, "checks_schema_compatibility", False)
        or resolve_engine(None, provider) != "opentofu"
    ):
        return []
    # Only for a contract the check applies to: a local contract never loads the OpenTofu engine
    # or the registry rules.
    from fluid_build.iac import runner
    from fluid_build.schema_registry.offline_compat import check_plan, plan_against_state

    from ._apply_opentofu_engine import _tofu_env, resolve_state_target
    from .plan import _PLAN_EMIT_PURPOSE

    # A variable this machine does not hold stays as written: a plan is read where the apply's
    # variables may not be set.
    resolved = resolve_env_templates_in_contract(
        copy.deepcopy(dict(contract)), purpose=_PLAN_EMIT_PURPOSE, unset="defer"
    )
    try:
        # The module's resources without the environment's refusals (no broker is needed).
        emit = getattr(plugin, "emit_offline", plugin.emit)
        emitted = emit(resolved)
        if not emitted.get("confluent_schema"):
            return []
        target = resolve_state_target(args, resolved, provider)
        if not target.workdir.is_dir() or runner.tofu_path() is None:
            return []
        state = runner.tofu_state_resources(str(target.workdir), env=_tofu_env(plugin, target))
    except Exception as exc:  # noqa: BLE001 - a plan that cannot read the state goes on
        logger.debug("schema compatibility check skipped: %s", type(exc).__name__)
        return []
    return check_plan(plan_against_state(state, emitted))


def report(lines: List[str]) -> None:
    for line in lines:
        cprint_literal(f"  {line}")
