# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid compute``: what the compute policy says.

``fluid compute classes`` lists the classes ``fluid.compute.yaml`` defines and the warehouse each
is in an environment. ``fluid compute resolve <contract>`` says, for each build that runs on
Snowflake, which class it names (else the policy's default) and what that class is in the
environment. Both read the policy file and the contract and change nothing; ``--json`` prints the
same answer as a document.
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from fluid_build import compute_policy as cp
from fluid_build.cli.console import cprint_json, cprint_literal
from fluid_build.compute_run import DBT

COMMAND = "compute"


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        COMMAND,
        help="Compute classes: which warehouse a computeClass is in each environment",
        description=(
            "Show the compute policy (fluid.compute.yaml at the workspace root): the classes it\n"
            "defines, and which class a contract's builds name and what that class is."
        ),
        epilog=(
            "Examples:\n"
            "  fluid compute classes                       # every class, every environment\n"
            "  fluid compute classes --env prod --json     # the warehouses of prod, as JSON\n"
            "  fluid compute resolve contract.fluid.yaml --env prod\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="compute_command", required=True, metavar="{classes,resolve}")

    classes = sub.add_parser("classes", help="List the classes the policy defines")
    classes.add_argument(
        "contract",
        nargs="?",
        default=None,
        help="A contract in the workspace (the policy is found from it); default: this directory.",
    )
    _common(classes)
    classes.set_defaults(func=run_classes)

    resolve = sub.add_parser(
        "resolve", help="Say which class each Snowflake build of a contract uses, and what it is"
    )
    resolve.add_argument("contract", help="Path to the contract (or its bundle).")
    _common(resolve)
    resolve.set_defaults(func=run_resolve)


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--env", default=None, help="The environment (default: the policy's).")
    parser.add_argument("--json", action="store_true", help="Print a JSON document.")


def _error(event: str, message: str, remediation: str = "") -> Any:
    from fluid_build.cli._common import CLIError

    context: Dict[str, Any] = {"error": message}
    if remediation:
        context["remediation"] = remediation
    return CLIError(1, event, context)


def _policy(contract_or_dir: Optional[str]) -> cp.ComputePolicy:
    """The policy found from a contract (or this directory), or a typed CLI error."""
    start = Path(contract_or_dir) if contract_or_dir else Path.cwd()
    try:
        root, path = cp.locate(start)
        if path is None:
            raise _error(
                "compute_policy_missing",
                f"No {cp.POLICY_FILENAME} at the workspace root ({root}).",
                f"Add {cp.POLICY_FILENAME} there; the policy maps compute classes to warehouses.",
            )
        return cp.load_policy(path)
    except cp.ComputePolicyError as exc:
        raise _error(exc.kind.replace("-", "_"), str(exc), exc.remediation)


def _policy_document(policy: cp.ComputePolicy) -> Dict[str, Any]:
    return {
        "file": policy.source,
        "digest": policy.digest,
        "environments": list(policy.environments),
        "defaultEnvironment": policy.default_environment,
    }


def _class_document(klass: cp.ComputeClass, environment: Optional[str]) -> Dict[str, Any]:
    document: Dict[str, Any] = {
        "name": klass.name,
        "description": klass.description,
        "statementTimeoutSeconds": klass.statement_timeout_seconds,
        "statementQueuedTimeoutSeconds": klass.statement_queued_timeout_seconds,
        "limits": dict(klass.limits),
    }
    if environment is None:
        document["warehouses"] = dict(klass.warehouses)
    else:
        document["warehouse"] = klass.warehouses.get(environment)
    return document


def run_classes(args: argparse.Namespace, logger: logging.Logger) -> int:
    policy = _policy(getattr(args, "contract", None))
    environment: Optional[str] = args.env
    if environment is not None and environment not in policy.environments:
        raise _error(
            "compute_environment_unknown",
            f"The environment {environment!r} is not one {policy.source} maps "
            f"({', '.join(policy.environments)}).",
            "Run with --env " + " or --env ".join(policy.environments) + ".",
        )
    document: Dict[str, Any] = {
        "policy": _policy_document(policy),
        "environment": environment,
        "snowflake": {
            "defaultClass": policy.snowflake_default_class,
            "classes": [_class_document(k, environment) for k in policy.snowflake_classes.values()],
        },
    }
    if args.json:
        cprint_json(json.dumps(document, indent=2, sort_keys=True))
        return 0
    cprint_literal(
        f"{policy.source} {policy.digest[:19]}: environments {', '.join(policy.environments)}"
        + (f" (default {policy.default_environment})" if policy.default_environment else "")
    )
    default = policy.snowflake_default_class
    cprint_literal(f"snowflake classes{f' (default: {default})' if default else ''}:")
    for klass in policy.snowflake_classes.values():
        cprint_literal("  " + _class_line(klass, environment))
    return 0


def _class_line(klass: cp.ComputeClass, environment: Optional[str]) -> str:
    where = (
        klass.warehouses.get(environment, "(none)")
        if environment is not None
        else "  ".join(f"{env}: {name}" for env, name in klass.warehouses.items())
    )
    parts = [f"{klass.name}  {where}"]
    if klass.statement_timeout_seconds is not None:
        parts.append(f"timeout {klass.statement_timeout_seconds}s")
    if klass.limits:
        parts.append("limits " + " ".join(f"{k}={v}" for k, v in sorted(klass.limits.items())))
    return "  ".join(parts)


def run_resolve(args: argparse.Namespace, logger: logging.Logger) -> int:
    from fluid_build._contract_loader import load_contract_with_overlay
    from fluid_build.cli._common import CLIError, auto_find_contract

    if not auto_find_contract(args):
        raise _error("contract_required", "No contract path supplied.")
    if args.contract.lower().endswith((".tgz", ".tar.gz")):
        raise _error(
            "compute_bundle_unsupported",
            "This command does not read a bundle.",
            "Resolve the contract file the bundle was made from.",
        )
    if not Path(args.contract).is_file():
        raise CLIError(1, "contract_file_not_found", {"path": str(args.contract)})
    policy = _policy(args.contract)
    # One environment for the overlay and for the warehouses, so `--env dev` and the policy's
    # default of dev answer alike.
    environment = args.env or policy.default_environment
    contract = load_contract_with_overlay(args.contract, environment, logger)
    findings = cp.contract_findings(
        contract,
        policy=policy,
        policy_problem=None,
        where=str(cp.policy_root(args.contract)),
        environment=environment,
    )
    if findings:
        raise _error("compute_class_invalid", " ".join(findings))
    try:
        decisions = cp.build_decisions(contract, policy, environment)
    except cp.ComputePolicyError as exc:
        raise _error(exc.kind.replace("-", "_"), str(exc), exc.remediation)
    decisions = [_in_the_file(d, contract) for d in decisions]
    document = {
        "contract": str(args.contract),
        "policy": _policy_document(policy),
        "decisions": [_decision_document(d) for d in decisions],
    }
    if args.json:
        cprint_json(json.dumps(document, indent=2, sort_keys=True))
        return 0
    if not decisions:
        cprint_literal("No build of this contract runs on Snowflake, so no class applies.")
        return 0
    for line in _decision_lines(decisions):
        cprint_literal(line)
    return 0


def _in_the_file(decision: cp.Decision, contract: Mapping[str, Any]) -> cp.Decision:
    """``decision`` with the place where the file of ``contract`` has the build's class, or
    would have it: from FLUID 0.8.0 on in Forge's Snowflake extension. A warehouse that the
    contract names stands where it did."""
    from fluid_build._forge_extensions import SNOWFLAKE
    from fluid_build._schema_versions import from_08_on

    if decision.source == "contract warehouse" or not from_08_on(contract.get("fluidVersion")):
        return decision
    build = decision.where.removesuffix(".execution.runtime.resources")
    return replace(decision, where=f"{build}.extensions.{SNOWFLAKE}.computeClass")


def _decision_document(decision: cp.Decision) -> Dict[str, Any]:
    document = {
        "build": decision.build,
        "field": decision.where,
        "class": decision.class_name,
        "source": decision.source,
        "environment": decision.environment,
        "warehouse": decision.warehouse,
        "statementTimeoutSeconds": (
            None if decision.runner == DBT else decision.statement_timeout_seconds
        ),
    }
    if decision.runner is None:
        document["applied"] = False
    return document


def _decision_lines(decisions: List[cp.Decision]) -> List[str]:
    lines: List[str] = []
    for d in decisions:
        if d.source == "contract warehouse":
            lines.append(f"{d.where}: {d.warehouse}, the warehouse the contract names (no class).")
            continue
        if d.class_name is None:
            lines.append(
                f"{d.where}: no computeClass, and the policy has no snowflake.defaultClass."
            )
            continue
        timeout = (
            f", statement timeout {d.statement_timeout_seconds}s"
            if d.statement_timeout_seconds is not None
            else ""
        )
        if timeout and d.runner == DBT:
            timeout = (
                ". dbt does not apply the class's statement timeout: a timeout set on the "
                "warehouse or the user does"
            )
        applied = "" if d.runner else ". Not applied: this build's runner applies no compute class"
        lines.append(
            f"{d.where}: {d.class_name} ({d.source}) -> {d.warehouse} in {d.environment}"
            f"{timeout}{applied}"
        )
    return lines
