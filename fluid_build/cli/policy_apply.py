# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import argparse
import json
import logging
import os
import traceback

from ..observability.tracing import traced_stage as _traced_stage
from ._common import CLIError, build_provider
from ._logging import info, warn
from .console import cprint

COMMAND = "policy-apply"


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    """Populate a pre-created parser with the policy-apply args.

    Shared between the legacy ``fluid policy-apply`` top-level command
    and the new ``fluid policy apply`` subcommand so the argument
    surface stays single-sourced.
    """
    parser.add_argument("bindings", help="runtime/policy/bindings.json")
    parser.add_argument(
        "--mode", choices=["check", "enforce"], default="check", help="dry-run or enforce"
    )
    parser.set_defaults(cmd=COMMAND, func=run)


def register(subparsers: argparse._SubParsersAction):
    """Register the legacy top-level ``fluid policy-apply`` command.

    New code should prefer ``fluid policy apply``. This surface is
    kept as a deprecation alias for one release window so existing
    CI templates that call ``fluid policy-apply`` continue to work.
    """
    p = subparsers.add_parser(COMMAND, help="Apply compiled IAM bindings")
    _add_arguments(p)


def _resolve_from_bindings(data: dict) -> tuple[str, str]:
    """Read provider and project from bindings.json metadata.

    The policy compiler embeds 'provider' on each binding and 'project'
    where applicable — both derived from the contract's binding.platform
    and binding.location.  This means policy-apply never needs --provider
    or --project flags.
    """
    provider = ""
    project = ""
    for b in data.get("bindings", []):
        if not provider:
            provider = b.get("provider", "")
        if not project:
            project = b.get("project", "")
        if provider and project:
            break
    from fluid_build.providers import resolve_retired_platform

    # A platform the contract named, so a retired one resolves to its successor.
    return resolve_retired_platform(provider) if provider else provider, project


@_traced_stage("policy_apply")
def run(args, logger: logging.Logger) -> int:
    try:
        # F1 / F6: validate the operator-supplied bindings path
        # (traversal, forbidden system paths, symlink) before the raw
        # ``open()`` below.
        from fluid_build.cli.security import validate_cli_path

        bindings_path = validate_cli_path(args.bindings, mode="read", file_type="policy bindings")
        args.bindings = str(bindings_path)

        with open(bindings_path, encoding="utf-8") as f:
            data = json.load(f)

        # The compiler's warnings, echoed here too: a grant that compiled to
        # no binding (see ``fluid policy compile``) is not enforced by this
        # step either, and apply can run in a different job from compile. A
        # contract with no grants leaves nothing unenforced.
        from fluid_build.policy.compiler import NO_GRANTS

        stored = data.get("warnings") if isinstance(data, dict) else None
        for warning in stored if isinstance(stored, list) else ():
            if warning != NO_GRANTS:
                warn(logger, "policy_bindings_warning", warning=warning, bindings=args.bindings)

        # An empty bindings file is a legitimate no-op, not an error: a
        # contract with no ``accessPolicy`` grants — every raw bronze / SDP
        # acquisition product — compiles to zero bindings. There is nothing
        # to apply and no provider to resolve, so succeed cleanly rather than
        # failing ``provider_not_specified`` in ``build_provider`` below.
        if not (data.get("bindings") or []):
            info(logger, "policy_apply_result", status="noop", note="no bindings to apply")
            return 0

        # A table cataloged in Lakekeeper is granted in Lakekeeper itself, through
        # its management API; every other binding goes to the provider, as before.
        # The provider first: when it cannot be built it raises, as before, and
        # nothing has been changed in Lakekeeper yet.
        lakekeeper, others = _split_lakekeeper(data["bindings"])
        results = []
        if others:
            results.append(_apply_with_provider(args, {**data, "bindings": others}, logger))
        if lakekeeper:
            from fluid_build.policy.lakekeeper_apply import apply_lakekeeper_bindings

            lakekeeper_result = apply_lakekeeper_bindings(lakekeeper, mode=args.mode)
            info(logger, "policy_apply_lakekeeper_result", **lakekeeper_result)
            results.append(lakekeeper_result)

        _register_acquisition_policies(data, logger)

        return 0 if all(r.get("status") in ("ok", "noop") for r in results) else 1
    except CLIError:
        raise
    except Exception as e:
        logger.error(f"Policy apply error: {str(e)}")
        logger.error(traceback.format_exc())
        raise CLIError(1, "policy_apply_failed", {"error": str(e)})


def _split_lakekeeper(bindings: list) -> tuple[list, list]:
    """``(Lakekeeper grants, every other binding)``, each in file order."""
    from fluid_build.policy.lakekeeper import PROVIDER

    lakekeeper = [b for b in bindings if isinstance(b, dict) and b.get("provider") == PROVIDER]
    others = [b for b in bindings if not (isinstance(b, dict) and b.get("provider") == PROVIDER)]
    return lakekeeper, others


def _apply_with_provider(args, data: dict, logger: logging.Logger) -> dict:
    """Hand the bindings to the provider the file names; the provider's result."""
    # Provider and project come from the bindings file (set by policy-compile
    # from the contract schema).  CLI flags and env vars are overrides only.
    bindings_provider, bindings_project = _resolve_from_bindings(data)

    provider_name = (
        getattr(args, "provider", None) or bindings_provider or os.getenv("FLUID_PROVIDER") or ""
    )
    project_name = getattr(args, "project", None) or bindings_project or None

    if provider_name:
        source = "contract" if provider_name == bindings_provider else "flag/env"
        logger.info(f"Provider: {provider_name} (from {source})")

    provider = build_provider(
        provider_name or None, project_name, getattr(args, "region", None), logger
    )

    if hasattr(provider, "apply_policy"):
        res = provider.apply_policy(data, mode=args.mode)
        # A provider that applies nothing here says why in its result; said on the terminal
        # too, or exit 0 reads as the bindings having been enforced.
        if res.get("status") == "ok" and not res.get("applied") and res.get("message"):
            cprint(f"\nNote: no bindings were applied by this command. {res['message']}")
    else:
        res = {"status": "noop", "note": "provider has no policy applier"}
        # Make the no-op visible: otherwise the operator sees exit 0 and
        # assumes the GRANT/IAM bindings were enforced.
        cprint(_no_applier_text(provider_name or "configured"))
    info(logger, "policy_apply_result", **res)
    return res


def _no_applier_text(provider_name: str) -> str:
    """What a provider with no standalone policy applier tells the operator, by provider."""
    from fluid_build.iac.provider_match import canonical_cloud

    if canonical_cloud(provider_name) == "aws":
        return (
            "\n⚠️  No policy bindings were enforced: the 'aws' provider has no standalone "
            "policy applier. `fluid apply` (stage 7) writes access on AWS only as the binding's "
            "governance.lakeFormation grants (and the column restrictions and row filters "
            "that narrow them); accessPolicy grants on a binding with no Lake Formation "
            "grants are applied by neither command."
        )
    if canonical_cloud(provider_name) == "snowflake":
        return (
            "\n⚠️  No policy bindings were enforced: the 'snowflake' provider has no "
            "standalone policy applier. `fluid apply` (stage 7) writes access on Snowflake: "
            "accessPolicy grants and policy.authz readers and writers become grants, column "
            "restrictions become masking policies and row filters a row access policy. Run "
            "`fluid apply` to apply or change them, and `fluid verify --strict` to check them."
        )
    return (
        f"\n⚠️  No policy bindings were enforced: the '{provider_name}' provider has no "
        "standalone policy applier. For cloud providers, IAM/GRANT, masking and "
        "row-access policies are emitted and applied during `fluid apply` (stage 7), so "
        "`fluid policy-apply` is a no-op for this provider."
    )


def _register_acquisition_policies(data: dict, logger: logging.Logger) -> None:
    """Acquisition pattern: write a contract's policy files, when ``data`` carries the contract.

    For a Bronze acquisition contract that is the ``retention`` block (as
    ``retention.json``), the alert channels, the PII-masking actions of
    classified columns and the cost budgets, under ``.fluid/policies/<contract-id>/``.
    Only ``retention.json`` is read back, by ``fluid retention sweep``, which reads
    the contract too and needs the two to agree; this command does not run the sweep.

    The bindings files ``fluid generate artifacts`` and ``fluid policy compile`` write
    carry no contract, so ``fluid policy-apply`` of either registers nothing here.
    """
    try:
        contract = data.get("contract") or {}
        if contract:
            from pathlib import Path as _Path

            from fluid_build.cli._acquisition_stage_ext import (
                is_acquisition_contract,
                policy_apply_acquisition,
            )

            if is_acquisition_contract(contract):
                acq_results = policy_apply_acquisition(contract, _Path.cwd())
                for r in acq_results:
                    info(
                        logger,
                        "policy_apply_acquisition",
                        product_id=r.product_id,
                        build_id=r.build_id,
                        actions_applied=r.actions_applied,
                        skipped=r.skipped,
                    )
    except Exception as acq_exc:  # noqa: BLE001
        logger.warning(f"acquisition policy registration skipped: {acq_exc}")
