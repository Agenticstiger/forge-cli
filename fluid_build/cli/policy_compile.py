# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import argparse
import logging
import os
import re
from typing import Any, List

from ._common import CLIError, load_contract_with_overlay, write_json
from ._logging import info, warn

COMMAND = "policy-compile"


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    """Populate a pre-created parser with the policy-compile args.

    Shared between the legacy ``fluid policy-compile`` top-level
    command and the new ``fluid policy compile`` subcommand so the
    argument surface stays single-sourced.
    """
    parser.add_argument("contract", help="contract.fluid.yaml")
    parser.add_argument("--env", help="overlay env")
    parser.add_argument("--out", default="runtime/policy/bindings.json", help="bindings path")
    parser.set_defaults(cmd=COMMAND, func=run)


def register(subparsers: argparse._SubParsersAction):
    """Register the legacy top-level ``fluid policy-compile`` command.

    New code should prefer ``fluid policy compile``; this is a
    deprecation-aliased surface kept for one release.
    """
    p = subparsers.add_parser(COMMAND, help="Compile accessPolicy → provider IAM bindings")
    _add_arguments(p)


#: The values ``compile_policy`` reads as a mapping or a list. A wrong type at
#: one of these paths is one the compiler can fail on. Any other schema
#: error (an extra key on a grant, a wrong type under ``metadata``) is not
#: named: it did not make the compiler fail.
_COMPILER_READ_PATHS = re.compile(
    r"accessPolicy(?:\.grants(?:\[\d+\](?:\.permissions)?)?)?"
    r"|exposes\[\d+\](?:\.binding(?:\.location)?|\.contract(?:\.schema(?:\[\d+\])?)?)?|metadata"
)


def _compiler_schema_errors(contract: Any) -> List[str]:
    """The schema type errors where the compiler reads, as ``<path> is not of type <type>``.

    ``policy compile`` does not schema-validate, so a grant or binding of the
    wrong type reaches the compiler and fails there as a Python error that
    names neither the value nor the fix. Read only after the compiler failed;
    ``[]`` when the schema finds no such error or cannot be run.
    """
    try:
        from fluid_build.schema_manager import FluidSchemaManager

        result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    except Exception:  # the compiler's own error is reported instead
        return []
    # An error starts with its path: ``accessPolicy.grants[0]: ...``,
    # ``exposes[0].binding: ...``.
    found = []
    for error in result.errors:
        path, _, message = error.partition(": ")
        if _COMPILER_READ_PATHS.fullmatch(path) and " is not of type " in message:
            # The path and the expected type, never the value: a value of the
            # wrong type can be a connection URL with a password in it.
            expected = message.rsplit(" is not of type ", 1)[1]
            found.append(f"{path} is not of type {expected}")
    return found


def _compile_failed(contract: Any, exc: Exception) -> CLIError:
    """The error for an exception inside ``compile_policy``: ``policy_compile_refused`` for a
    grant the compiler refuses (a rule it cannot keep among them), reported as itself (its message names the grant and the fix),
    else ``policy_compiler_crashed``."""
    from fluid_build.policy.compiler import SnowflakePermissionError
    from fluid_build.policy.unkept_rules import UnkeptRuleError

    if isinstance(exc, (SnowflakePermissionError, UnkeptRuleError)):
        return CLIError(
            1, "policy_compile_refused", {"error": f"policy compile refused a grant: {exc}"}
        )
    schema_errors = _compiler_schema_errors(contract)
    if schema_errors:
        error = "policy compile failed on contract values of the wrong type: " + "; ".join(
            schema_errors
        )
    else:
        error = f"policy compiler failed: {type(exc).__name__}: {exc}"
    return CLIError(1, "policy_compiler_crashed", {"error": error})


def run(args, logger: logging.Logger) -> int:
    import traceback

    try:
        c = load_contract_with_overlay(args.contract, getattr(args, "env", None), logger)
        try:
            from fluid_build.policy.compiler import NO_GRANTS, compile_policy

            bindings, warnings = compile_policy(c)
        except Exception as e:
            # Fail closed. This used to write an empty bindings list and exit
            # 0, so a crash read as "no grants to enforce" to the next stage.
            # Nothing is written: a bindings file from an earlier run stays as
            # it was, and the non-zero exit stops the pipeline before apply.
            logger.debug(traceback.format_exc())
            raise _compile_failed(c, e) from e
        out_dir = os.path.dirname(args.out)
        if out_dir:  # Only create dir if path has a directory component
            os.makedirs(out_dir, exist_ok=True)
        write_json(args.out, {"bindings": bindings, "warnings": warnings})
        # A warning can be the only sign that a grant compiled to nothing (an
        # Iceberg table in a catalog the compiler cannot grant on), so it goes
        # to the console, not only into the file. Warnings keep exit 0. A
        # contract with no grants leaves nothing unenforced: not a WARNING.
        for warning in warnings:
            if warning != NO_GRANTS:
                warn(logger, "policy_compile_warning", warning=warning, out=args.out)
        info(logger, "policy_compiled", out=args.out, warnings=len(warnings))
        return 0
    except CLIError:
        raise
    except Exception as e:
        logger.error(f"Outer exception: {e}")
        logger.error(traceback.format_exc())
        raise CLIError(1, "policy_compile_failed", {"error": str(e)})
