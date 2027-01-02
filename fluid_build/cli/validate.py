# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ContextManager,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from fluid_build import _column_type_gate, _tool_parts
from fluid_build._open_names import builds_that_run_nothing, findings
from fluid_build._read_once import read_once
from fluid_build._schema_versions import (
    at_least,
    from_08_on,
    is_preview,
    of_a_removed_line,
    older_than,
    why_not_act,
)
from fluid_build.cli.console import cprint, cprint_json, cprint_literal
from fluid_build.cli.console import error as console_error
from fluid_build.observability.tracing import traced_stage as _traced_stage

from ..policy.agent_policy import validate_agent_policy
from ..policy.sovereignty import validate_sovereignty
from ..structured_logging import (
    log_metric,
    log_operation_failure,
    log_operation_start,
    log_operation_success,
)
from ._common import CLIError, load_contract_with_overlay, write_report
from ._logging import error, info, warn
from .core import FluidCLIError

if TYPE_CHECKING:  # resolve annotation names for ruff/type-checkers only
    from ..schema_manager import (
        FluidSchemaManager,
        SchemaVersion,
        ValidationResult,
        VersionConstraint,
    )

# NOTE: ``schema_manager`` pulls in ``jsonschema`` (a heavy dependency). It is
# imported lazily via ``__getattr__`` below so it stays off the ``fluid --help``
# / ``build_parser()`` cold path. ``register`` only needs argparse. Annotations
# referencing these names are safe at module scope because
# ``from __future__ import annotations`` keeps them as lazy strings. Runtime use
# sites resolve via ``import fluid_build.cli.validate as _self; _self.X`` so the
# ``patch("…cli.validate.FluidSchemaManager")`` test seam keeps working.

COMMAND = "validate"

_SCHEMA_MANAGER_EXPORTS = {
    "FluidSchemaManager",
    "SchemaVersion",
    "ValidationResult",
    "VersionConstraint",
}


def __getattr__(name: str):
    """Lazily resolve schema_manager exports (PEP 562).

    Keeps ``jsonschema`` off the ``fluid --help`` path while exposing the
    symbols as module attributes so the ``patch("…cli.validate.<Symbol>")``
    test seams keep working.
    """
    if name in _SCHEMA_MANAGER_EXPORTS:
        import fluid_build.schema_manager as _sm

        return getattr(_sm, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def register(subparsers: argparse._SubParsersAction):
    p = subparsers.add_parser(
        COMMAND,
        help="Validate a FLUID contract against official schemas",
        description="""
        Enhanced FLUID contract validation with dynamic schema fetching,
        version detection, and comprehensive error reporting.
        
        This command automatically detects the FLUID version in your contract
        and validates against the appropriate schema from the official repository.
        Schemas are cached locally for offline use.
        """,
        epilog="""
Examples:
  # Basic validation
  fluid validate contract.fluid.yaml

  # Validate with environment overlay
  fluid validate contract.fluid.yaml --env prod

  # Verbose validation with schema info
  fluid validate contract.fluid.yaml --verbose --show-schema

  # Validate against specific schema version
  fluid validate contract.fluid.yaml --schema-version 0.7.3

  # Strict validation (warnings as errors)
  fluid validate contract.fluid.yaml --strict

  # Strict: also fail when an overlay patch lands on another entry
  fluid validate contract.fluid.yaml --env prod --strict

  # One fragment on its own, as the expose it stands for
  fluid validate --fragment expose fragments/exposes/orders.yaml

  # Only the rules of the FLUID specification, none of forge-cli's own
  fluid validate contract.fluid.yaml --spec-only
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Required arguments
    p.add_argument("contract", nargs="?", help="Path to contract.fluid.(yaml|json)")

    # Optional arguments
    p.add_argument("--env", help="Overlay environment (dev/test/prod)")
    p.add_argument(
        "--fragment",
        metavar="KIND",
        help=(
            "Validate the file as one fragment of a contract: KIND is a $defs name of the "
            "schema (expose, build, column, sovereignty, accessPolicy, ...), or quality / "
            "schema for an expose's lists. The version is --schema-version, else the "
            "fluidVersion of the nearest contract.fluid.yaml above the file."
        ),
    )

    # Version control
    p.add_argument(
        "--schema-version",
        help="Specific schema version to validate against (e.g., '0.7.3').",
    )
    p.add_argument("--min-version", help="Minimum acceptable schema version (e.g., '>=0.7.0').")
    p.add_argument("--max-version", help="Maximum acceptable schema version (e.g., '<0.6.0')")

    # Validation options
    p.add_argument("--strict", action="store_true", default=False, help="Treat warnings as errors")
    p.add_argument(
        "--spec-only",
        action="store_true",
        default=False,
        help=(
            "Check only the rules of FLUID: the contract against the schema of the version it "
            "names, with no rule of forge-cli's own and no network. --strict changes nothing"
        ),
    )
    p.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Only use cached/bundled schemas (no network access)",
    )
    p.add_argument(
        "--force-refresh",
        action="store_true",
        default=False,
        help="Force refresh of cached schemas",
    )

    # Cache management
    p.add_argument(
        "--clear-cache",
        action="store_true",
        default=False,
        help="Clear schema cache before validation",
    )
    p.add_argument("--cache-dir", type=Path, help="Custom cache directory for schemas")

    # Output options
    p.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=False,
        help="Verbose output with detailed validation info",
    )
    p.add_argument(
        "--quiet", "-q", action="store_true", default=False, help="Minimal output (errors only)"
    )
    p.add_argument(
        "--format",
        choices=["text", "json", "sarif"],
        default="text",
        help=(
            "Output format. sarif writes a SARIF 2.1.0 log for code scanning, "
            "each finding at its file, line and column (implies --diagnostics)"
        ),
    )
    p.add_argument(
        "--diagnostics",
        action="store_true",
        default=False,
        help=(
            "Report each finding at the file, line and column it was written, after "
            "$ref fragments and the --env overlay are composed, with the related place "
            "in the root contract. Text prints file:line:col: lines; --format json adds "
            "a versioned 'diagnostics' block. One contract or fragment file at a time"
        ),
    )

    # Schema information
    p.add_argument(
        "--list-versions",
        action="store_true",
        default=False,
        help="List available schema versions and exit",
    )
    p.add_argument(
        "--show-schema",
        action="store_true",
        default=False,
        help="Show the schema being used for validation",
    )

    # Bundle-mode options (stage-2 of the 11-stage pipeline)
    p.add_argument(
        "--report",
        metavar="PATH",
        default=None,
        help=(
            "Write a JSON report to PATH: {input, strict, status, summary, issues[]}, with "
            "bundleDigest for a .tgz bundle, and for a contract or a workspace also what "
            "--format json prints."
        ),
    )
    p.add_argument(
        "--fail-fast",
        action="store_true",
        default=False,
        help=(
            "Stop traversal at the first error-severity issue. Default is "
            "collect-all so one bad file doesn't hide issues in others."
        ),
    )
    p.add_argument(
        "--probe",
        action="store_true",
        default=False,
        help="Refused: no probe ever ran. The error names the commands that check live.",
    )

    p.set_defaults(cmd=COMMAND, func=run)


@_traced_stage("validate")
def run(args, logger: logging.Logger) -> int:
    """Enhanced validation command with comprehensive schema management."""
    start_time = time.time()
    # --spec-only: the specification has no warning, so --strict has nothing to fail on.
    if _spec_only(args):
        args.strict = False

    try:
        # Log operation start
        log_operation_start(
            logger,
            "validate_contract",
            contract=str(args.contract) if args.contract else None,
            env=getattr(args, "env", None),
            strict=args.strict,
        )

        # F1: validate the operator-supplied ``--cache-dir`` (a write
        # target — schema files are written into it) before it reaches
        # the schema manager.
        if getattr(args, "cache_dir", None):
            from fluid_build.cli.security import validate_cli_path

            args.cache_dir = validate_cli_path(
                args.cache_dir, mode="write", must_exist=False, file_type="cache directory"
            )

        # Initialize schema manager (lazy import keeps jsonschema off the
        # --help path; resolved via module-self so test patches flow through).
        import fluid_build.cli.validate as _self

        schema_manager = _self.FluidSchemaManager(cache_dir=args.cache_dir, logger=logger)

        # --format sarif: stdout holds the SARIF log and nothing else.
        _refuse_sarif_with_schema_listing(args)
        _refuse_probe(args)

        # Handle cache clearing
        if args.clear_cache:
            removed = schema_manager.clear_cache()
            if not args.quiet and args.format != "sarif":
                cprint(f"Cleared {removed} cached schema files")
            log_metric(logger, "schemas_cleared", removed, unit="files")

        # Handle list versions
        if args.list_versions:
            return _handle_list_versions(schema_manager, args, logger)

        # Handle case where no contract is provided — try workspace discovery
        # first (multi-product workspace), then fall back to a single
        # ``contract.fluid.yaml`` in CWD (the common single-product case).
        if not args.contract:
            _refuse_fragment_run_without_file(args)
            workspace_result = _try_workspace_validate(args, schema_manager, logger)
            if workspace_result is not None:
                return workspace_result
            # ``_try_workspace_validate`` sets ``args.contract`` when it
            # finds a single contract in CWD; re-check here so the user
            # doesn't have to type ``contract.fluid.yaml`` every time.
            if not args.contract:
                raise CLIError(
                    1,
                    "contract_required",
                    {"message": "Contract file is required unless using --list-versions"},
                )

        # Validate contract file existence + path security.
        # F1 / F6: route the operator-supplied contract path through the
        # platform-aware validator (traversal, forbidden system paths,
        # symlink) before it reaches the loader. ``.tgz`` bundles are
        # accepted — ``validate_cli_path`` widens the extension allowlist
        # for pipeline bundles.
        from fluid_build.cli.security import validate_cli_path

        try:
            contract_path = validate_cli_path(args.contract, mode="read", file_type="contract")
        except FluidCLIError as exc:
            # ``validate_cli_path`` names a missing contract either way, with no path.
            if exc.event in ("file_not_found", "contract_file_not_found"):
                raise CLIError(1, "contract_file_not_found", {"path": str(args.contract)})
            raise
        args.contract = str(contract_path)

        # F1: validate the ``--report`` write target when set.
        if getattr(args, "report", None):
            args.report = _checked_report_path(args.report, args.contract)

        # ── Bundle (.tgz) validation — 11-stage pipeline stage 2 ─────────
        # Detect a .tgz / .tar.gz input and dispatch to the extension-routed
        # validator. Raw .fluid.yaml contracts continue through the legacy
        # JSON-Schema path below (back-compat preserved).
        # A fragment run first: it refuses a bundle itself, never validates one in its place.
        if _fragment_kind(args) is not None:
            return _run_fragment_validation(Path(contract_path), args, schema_manager, logger)

        contract_lower = str(contract_path).lower()
        if contract_lower.endswith(".tgz") or contract_lower.endswith(".tar.gz"):
            _refuse_spec_only_bundle(args)
            _refuse_diagnostics_scope(args, "a .tgz bundle")
            return _run_bundle_validation(contract_path, args, schema_manager, logger, start_time)

        if _spec_only(args):
            return _run_spec_only(args, schema_manager, logger)

        # Load contract with overlay
        try:
            contract, overlay_warnings, locate, origins = _load_with_overlay_warnings(
                args.contract, getattr(args, "env", None), logger, acts=False
            )
        except Exception as e:
            raise CLIError(1, "contract_load_failed", {"error": str(e)})

        target_version, validation_result = _check_contract(
            contract, overlay_warnings, locate, args, schema_manager, logger
        )

        # Show schema if requested
        if args.show_schema:
            _show_schema_info(target_version, schema_manager, args, logger)

        # Log metrics
        duration = time.time() - start_time
        log_metric(logger, "validation_duration", duration, unit="seconds")
        log_metric(logger, "validation_errors", len(validation_result.errors), unit="count")
        log_metric(logger, "validation_warnings", len(validation_result.warnings), unit="count")

        # Output results
        _print_quiet_overlay_warnings(args, overlay_warnings)
        exit_code = _output_results(
            validation_result, args, logger, diagnostics=(contract, origins, contract.get("id"))
        )

        # Log operation result
        if exit_code == 0:
            log_operation_success(
                logger,
                "validate_contract",
                duration=duration,
                schema_version=str(target_version),
                valid=validation_result.is_valid,
            )
        else:
            log_operation_failure(
                logger,
                "validate_contract",
                error=f"Validation failed with {len(validation_result.errors)} errors",
                duration=duration,
            )

        return exit_code

    except CLIError as e:
        duration = time.time() - start_time
        log_operation_failure(logger, "validate_contract", error=e.event, duration=duration)
        _report_stopped_run(e, args)
        if getattr(args, "format", None) == "sarif":
            return _sarif_failure(e, args)

        # Specific CLI errors have a sentence of their own. ``console_error`` prints its
        # text literally, so no value needs escaping first. ``--quiet`` is "errors only":
        # the error prints, on one line, and the guidance below does not.
        said = _stopped_sentence(e)
        if args.quiet:
            console_error(" ".join((said or _stopped_details(e)).split()), soft_wrap=True)
            return e.exit_code
        console_error(said or f"Validation error: {e.event}")
        if said is None:
            for key, value in (e.context or {}).items():
                _cprint_literal(f"   {key}: {value}")

        # Stable slug + catalog-driven guidance (Error-UX card). ``e`` is
        # auto-enriched at construction, so catalogued events (contract_*,
        # provider_*, …) surface actionable hints + a docs link on this
        # bespoke local render path too, not only when an error reaches main().
        slug = getattr(e, "error_slug", None)
        if slug:
            _cprint_literal(f"   [{slug}]")
        for suggestion in getattr(e, "suggestions", None) or []:
            _cprint_literal(f"   💡 {suggestion}")
        docs_url = getattr(e, "docs_url", None)
        if docs_url:
            # soft_wrap: a docs link is a URL, and Rich word-wraps at the terminal
            # width, which puts a real newline INSIDE it. `_console.cprint_json`
            # already exists for exactly this reason ("for prose that is what you
            # want; for a serialized document it is a correctness bug"), and a URL
            # is the same category. The dead `forge.fluid.dev/ref/...` links this
            # replaced were short enough to fit in 80 columns; the real ones are
            # not, so fixing the destination without this would trade a link that
            # went nowhere for a link you cannot click.
            cprint(f"   📖 {docs_url}", soft_wrap=True)

        return e.exit_code
    except Exception as e:
        error = CLIError(1, "cli_unhandled_exception", {"error": str(e)})
        _report_stopped_run(error, args)
        if getattr(args, "format", None) == "sarif":
            return _sarif_failure(error, args)
        raise error


def _stopped_sentence(error: CLIError) -> Optional[str]:
    """What the error of a run that stopped says, for the errors with a sentence of their own."""
    context = error.context or {}
    if error.event == "version_below_minimum":
        return (
            f"Contract version {context.get('version')} does not meet minimum requirement "
            f"{context.get('constraint')}"
        )
    if error.event == "version_above_maximum":
        return (
            f"Contract version {context.get('version')} exceeds maximum allowed "
            f"{context.get('constraint')}"
        )
    if error.event == "contract_file_not_found":
        return f"Contract file not found: {context.get('path')}"
    if error.event == "contract_version_unsupported":
        return str(
            context.get("message", f"Unsupported contract version: {context.get('version')}")
        )
    if error.event == "contract_required":
        return str(context.get("message", "Contract file is required"))
    return None


def _stopped_details(error: CLIError) -> str:
    """The event of any other error, and its details: its own words when it has some, with the
    file when they do not name it."""
    context = error.context or {}
    own = error.message if error.message != error.event else ""
    said = context.get("error") or context.get("message") or own
    details = str(said) if said else ", ".join(f"{k}: {v}" for k, v in context.items())
    path = str(context.get("path") or "")
    if path and path not in details:
        details = f"{details} ({path})"
    return f"Validation error: {error.event}" + (f": {details}" if details else "")


def _check_contract(
    contract: dict,
    overlay_warnings: Sequence[str],
    locate: Optional[Callable[..., Optional[str]]],
    args: Any,
    schema_manager: FluidSchemaManager,
    logger: logging.Logger,
) -> Tuple[Optional[SchemaVersion], ValidationResult]:
    """Every check of one loaded contract, for a contract that was named and for each product
    of a workspace: ``(the schema version it was checked against, the result)``.

    A check added here, or in what this calls, runs for both."""
    # 0.7-only gate: pre-0.7 schemas (0.4.x / 0.5.x / 0.6.x) are no
    # longer supported anywhere in the pipeline. Reject them with an
    # explicit, actionable error rather than letting the contract
    # fall through to a confusing schema-not-found / validation
    # failure deeper in the stack.
    _reject_pre_07_contract(contract)

    target_version, auto_selected = _determine_target_version(
        contract, args, schema_manager, logger
    )
    _validate_version_constraints(target_version, args, logger)

    # With one-step fallback for auto-selected latest versions
    target_version, result = _validate_with_version_fallback(
        contract=contract,
        target_version=target_version,
        auto_selected=auto_selected,
        args=args,
        schema_manager=schema_manager,
        logger=logger,
        locate=locate,
    )
    _add_overlay_warnings(result, contract, overlay_warnings)
    # The checks of installed packages, appended as if the core had found them.
    _run_plugin_checks(contract, result, logger, locate=locate)
    return target_version, result


def _spec_only(args: Any) -> bool:
    return getattr(args, "spec_only", False) is True


#: What the summary of a --spec-only run calls what it validated.
_SPEC_ONLY_SUBJECT = "FLUID contract, only the rules of FLUID checked"


def _refuse_spec_only_bundle(args: Any) -> None:
    """A bundle's validation is its manifest and Forge's own checks of its contract."""
    if _spec_only(args):
        raise CLIError(
            1,
            "validate_spec_only_scope",
            {
                "error": (
                    "--spec-only checks a contract file, not a .tgz bundle: run it on the "
                    "contract the bundle was made from"
                )
            },
        )


def _refuse_unknown_spec_version(version: str) -> None:
    """Refuse a version whose schema this package does not ship, in the words of ``fluid
    plan``, before anything looks for it in the cache or on the network."""
    from fluid_build._contract_loader import refuse_unknown_contract
    from fluid_build._schema_versions import is_known

    if not is_known(version):
        # Only the version: what else a contract may hold is the schema's to say.
        refuse_unknown_contract({"fluidVersion": version})
        # A version before 0.4, which plan reports as a schema it does not have.
        message = f"Schema not available for version {version}"
        raise CLIError(1, "schema_not_available", {"message": message})


def _spec_only_result(
    contract: Any,
    args: Any,
    schema_manager: FluidSchemaManager,
    logger: logging.Logger,
    locate: Optional[Callable[..., Optional[str]]] = None,
) -> ValidationResult:
    """``--spec-only``: ``contract`` against the schema of the version it names, for 0.8 with
    its rules of consistency and its advice, and nothing else. No check of forge-cli's own,
    lint, plugin, file beside it or variable."""
    from fluid_build.schema_manager import SchemaVersion, ValidationResult

    start = time.time()
    _reject_pre_07_contract(contract)
    result = ValidationResult(is_valid=True, subject=_SPEC_ONLY_SUBJECT)
    version = str(args.schema_version or contract.get("fluidVersion") or "").strip()
    if not version:
        result.add_error(
            "No fluidVersion specified in contract",
            event="contract_schema_required",
            pointer="/fluidVersion",
        )
        return result
    _refuse_unknown_spec_version(version)
    result.schema_version = SchemaVersion.parse(version)
    try:
        _validate_version_constraints(result.schema_version, args, logger)
    except CLIError as exc:  # this run ends with 0 or 1
        raise CLIError(1, exc.event, exc.context)
    schema = schema_manager.get_schema(result.schema_version, offline_only=True)
    schema_manager._validate_with_jsonschema(contract, schema, result, locate, as_written=True)
    if not result.errors:  # for 0.8 the rules of consistency and the advice are FLUID's too
        from fluid_build._spec_results import add_advice, add_consistency

        add_consistency(result, contract)
        add_advice(result, contract)
    result.validation_time = time.time() - start
    return result


def _run_spec_only(args: Any, schema_manager: FluidSchemaManager, logger: logging.Logger) -> int:
    """``fluid validate --spec-only`` of one contract file."""
    try:
        contract, overlay_warnings, locate, origins = _load_with_overlay_warnings(
            args.contract, getattr(args, "env", None), logger, as_written=True
        )
    except Exception as e:
        raise CLIError(1, "contract_load_failed", {"error": str(e)})
    result = _spec_only_result(contract, args, schema_manager, logger, locate)
    # An --env that names nothing is the user's slip, not a rule: said, and no failure.
    _add_overlay_warnings(result, contract, overlay_warnings)
    if args.show_schema:
        _show_schema_info(result.schema_version, schema_manager, args, logger)
    _print_quiet_overlay_warnings(args, overlay_warnings)
    return _output_results(
        result, args, logger, diagnostics=(contract, origins, contract.get("id"))
    )


def _checked_report_path(path: str, contract: Any = None) -> str:
    """The ``--report`` target, as a path this command may write: never ``contract``, the file
    the run reads, nor another contract that is there."""
    from fluid_build.cli.security import validate_cli_path

    target = Path(validate_cli_path(path, mode="write", must_exist=False, file_type="report"))
    if target.exists() and (
        (contract and Path(contract).exists() and target.samefile(contract))
        or target.name.lower().endswith((".fluid.yaml", ".fluid.yml", ".fluid.json"))
    ):
        raise CLIError(
            1,
            "validate_report_is_contract",
            {"error": f"--report {path} is a contract, and the report would replace it"},
        )
    return str(target)


def _load_with_overlay_warnings(
    contract_path: str,
    env: Optional[str],
    logger: logging.Logger,
    *,
    acts: bool = True,
    as_written: bool = False,
) -> tuple[dict, list[str], Optional[Callable[..., Optional[str]]], Any]:
    """Load a contract with its ``--env`` overlay, the overlay warnings to report,
    and where each part of it was written.

    A positional overlay patch that lands on another entry, and an ``--env`` that is
    none of the contract's environments, are only logged by the loader, and
    ``--strict`` reads the validation result, never the log.
    :func:`fluid_build.loader.collect_overlay_warnings` hands it to validate
    instead, so it is reported as a warning and ``--strict`` fails on it.
    :func:`fluid_build.loader.collect_origins` hands over the composition's
    origins, so an error in a fragment or the overlay names that file and line;
    the last value is those origins themselves (``None`` when none were recorded),
    which ``--diagnostics`` reads for the line and column of every finding.

    ``as_written`` composes the files and nothing more: none of the rewrites of
    :func:`load_contract_with_overlay` (value aliases, the legacy ``build:``), which would
    let ``--spec-only`` pass a value the schema refuses.
    """
    from fluid_build.loader import collect_origins, collect_overlay_warnings, load_with_overlay

    with collect_overlay_warnings() as overlay_warnings, collect_origins() as origins:
        if as_written:
            contract = load_with_overlay(contract_path, env, logger)
        else:
            contract = load_contract_with_overlay(contract_path, env, logger, acts=acts)
    last = origins[-1] if origins else None
    locate = last.describe if last is not None else None
    return contract, [warning.message for warning in overlay_warnings], locate, last


def _add_overlay_warnings(
    result: ValidationResult, contract: Mapping[str, Any], overlay_warnings: Sequence[str]
) -> None:
    """The overlay warnings of the load, as findings. An ``--env`` that is none of the
    contract's environments has an event of its own: it asks for another fix than a patch that
    landed on the wrong entry."""
    from fluid_build._validation_issues import message_pointer
    from fluid_build.loader import OVERLAY_NOT_FOUND

    for warning in overlay_warnings:
        pointer = message_pointer(warning, contract)
        if warning.startswith(f"{OVERLAY_NOT_FOUND}:"):
            result.add_warning(warning, event="contract_overlay_missing", pointer=pointer)
        else:
            result.add_warning(warning, event="contract_overlay", pointer=pointer)


def _fragment_kind(args: Any) -> Optional[str]:
    """The kind ``--fragment`` was given, ``""`` too; ``None`` when the flag was not used.

    An empty kind is an unknown kind to refuse, never the flag left out. Anything
    that is not text is not a kind, so an ``args`` object without the attribute
    (a bare mock, an older caller's namespace) is a whole-contract run.
    """
    kind = getattr(args, "fragment", None)
    return kind if isinstance(kind, str) else None


def _parse_version(parse: Callable[[str], Any], text: str, event: str) -> Any:
    """``parse(text)``: a version, or a version constraint, with a bad one as the typed ``event``.

    ``SchemaVersion.parse`` and ``VersionConstraint.parse`` raise the CLI's
    ``ValidationError``, a ``FluidError`` and not a ``ValueError``, so each
    ``except ValueError`` this replaces let ``--schema-version bogus`` end as
    ``cli_unhandled_exception`` instead of the event it names.
    """
    from fluid_build.errors import FluidError

    try:
        return parse(text)
    except (ValueError, FluidError) as exc:
        raise CLIError(1, event, {"version": text, "error": str(exc)})


def _refuse_fragment_run_without_file(args: Any) -> None:
    """A fragment run names its file. Without one, workspace discovery would fill in the
    contract of the working directory, which would be validated as if it were the fragment."""
    kind = _fragment_kind(args)
    if kind is None:
        return
    if "/" in kind or "\\" in kind or kind.lower().endswith((".yaml", ".yml", ".json")):
        # The likeliest slip: the KIND left out, so the file was read as the KIND.
        why = (
            f"--fragment takes a KIND, then the file, and {kind!r} reads as the file: "
            f"fluid validate --fragment KIND {kind}"
        )
    else:
        why = (
            "--fragment checks one fragment file, and the file is required: "
            f"fluid validate --fragment {kind or 'KIND'} <file>"
        )
    raise CLIError(1, "fragment_file_required", {"error": why})


#: ``--fragment`` kinds that are not a ``$defs`` name: an expose's lists.
_FRAGMENT_POINTERS = {
    "quality": "#/$defs/exposeContract/properties/quality",
    "schema": "#/$defs/exposeContract/properties/schema",
}

#: The file names a root contract has, nearest first.
_CONTRACT_FILE_NAMES = ("contract.fluid.yaml", "contract.fluid.yml", "contract.fluid.json")


def _run_fragment_validation(
    fragment: Path, args: Any, schema_manager: FluidSchemaManager, logger: logging.Logger
) -> int:
    """``fluid validate --fragment KIND FILE``: one fragment, against the schema of what it stands for.

    The fragment's own file refs are resolved, confined as the contract it
    belongs to would confine them (the nearest ``contract.fluid.yaml`` above
    it; without one, the fragment's directory). Its errors name it and the
    line, as validating the whole contract does. Only the schema is checked:
    the contract-wide rules (sovereignty against regions, overlays) need the
    whole contract.
    """
    from fluid_build import contract_refs, loader
    from fluid_build.schema_manager import SchemaVersion, ValidationResult
    from fluid_build.util.ref_confinement import RefResolutionError, is_within

    kind = _fragment_kind(args)
    if getattr(args, "env", None):
        raise CLIError(
            1,
            "fragment_env_unsupported",
            {"error": "--env applies to a whole contract; validate the contract with it"},
        )
    if fragment.name.lower().endswith((".tgz", ".tar.gz")):
        raise CLIError(
            1,
            "fragment_bundle_unsupported",
            {"error": "a bundle holds a whole contract: validate it without --fragment"},
        )
    contract = _nearest_contract(fragment)

    origins = loader.ContractOrigins(None)
    origins.add((), loader.Origin(fragment.resolve(), ()))
    try:
        raw = contract_refs._parse_target(fragment.resolve())
        root = (
            loader._effective_ref_root(contract, [raw], None)
            if contract is not None
            else loader._RefRoot(fragment.resolve().parent)
        )
        if not is_within(fragment.resolve(), root.ref_root):
            raise RefResolutionError(
                f"fragment {fragment} is outside the ref root of its contract {contract} "
                f"({root.ref_root}): a fragment is checked under the root its contract has"
            )
        document = contract_refs.resolve_file_refs(
            raw,
            fragment.resolve().parent,
            ref_root=root.ref_root,
            root_hint=root.root_hint,
            ignored_ref_root_env=root.ignored_ref_root_env,
            source=fragment.resolve(),
            trace=contract_refs.ComposeTrace(origins),
        )
    except Exception as exc:  # noqa: BLE001 - reported as a load failure, as for a contract
        raise CLIError(1, "contract_load_failed", {"error": str(exc)})
    if contract_refs.find_ref_node(document) is not None:
        raise CLIError(
            1,
            "fragment_has_pointers",
            {
                "error": (
                    "the fragment holds same-document pointers (#/...), which name places "
                    "in the whole contract: validate the contract that uses it"
                )
            },
        )
    # Checked as it composes: a payload's ``$$ref`` key is its literal ``$ref``.
    document = contract_refs.unescape_ref_keys(document)

    # The fragment is composed before a schema version is asked for: what is wrong with the file
    # itself (it cannot be read, its refs escape the root) is reported first.
    version = _fragment_schema_version(args.schema_version, fragment, contract)
    if _spec_only(args):
        _refuse_unknown_spec_version(version)
    schema_version = _parse_version(SchemaVersion.parse, version, "invalid_schema_version")
    schema = schema_manager.get_schema(schema_version, offline_only=True)
    if not schema:
        raise CLIError(1, "schema_not_available", {"version": version})
    defs = schema.get("$defs") or {}
    pointer = _FRAGMENT_POINTERS.get(kind) or (f"#/$defs/{kind}" if kind in defs else None)
    if pointer is None:
        kinds = ", ".join(sorted([*defs, *_FRAGMENT_POINTERS]))
        raise CLIError(
            1,
            "fragment_kind_unknown",
            {"error": f"{kind!r} is not a kind of fragment in schema {version}; kinds: {kinds}"},
        )

    def locate(path: Sequence[Any], definition: bool = False) -> Optional[str]:
        found = origins.locate(path, definition=definition)
        if found is None:
            return None
        try:
            shown = os.path.relpath(found[0])
        except ValueError:  # another drive, on Windows
            shown = str(found[0])
        return f"{shown}:{found[1]}" if found[1] else shown

    subject = f"{kind} fragment"
    if _spec_only(args):
        subject += ", only the rules of FLUID checked"
    result = ValidationResult(is_valid=True, schema_version=schema_version, subject=subject)
    wrapper = {"$schema": schema.get("$schema"), "$defs": defs, "$ref": pointer}
    if not schema_manager._validate_with_jsonschema(document, wrapper, result, locate):
        result.is_valid = False
    # A fragment's own ``id`` (a dqRule's, an invariant's) names no product.
    return _output_results(result, args, logger, diagnostics=(document, origins, None))


def _nearest_contract(fragment: Path) -> Optional[Path]:
    """The root contract nearest above ``fragment``, the one it most likely belongs to.

    It chooses the fragment's ref root, so a symlink is never taken for it (the
    CLI refuses a symlinked contract path for the same reason: a planted link
    would point the root anywhere), and the walk stops at the fragment's
    repository or workspace (a directory holding ``.git``, ``.hg``, ``.svn`` or
    ``fluid.workspace.yaml``), and before a home directory, a temp root or
    ``/`` (the vetting a workspace ``ref_root`` gets), so an unrelated contract
    higher up cannot widen it.
    """
    from fluid_build.providers._duckdb_sandbox import broad_root_reason

    start = fragment.resolve()
    for directory in start.parents:
        if broad_root_reason(directory) is not None:
            return None
        for name in _CONTRACT_FILE_NAMES:
            candidate = directory / name
            if candidate != start and not candidate.is_symlink() and candidate.is_file():
                return candidate
        if any((directory / marker).exists() for marker in _REPOSITORY_MARKERS):
            return None
    return None


#: A directory holding one of these is the top of a fragment's repository or workspace.
_REPOSITORY_MARKERS = (".git", ".hg", ".svn", "fluid.workspace.yaml")


def _fragment_schema_version(flag: Optional[str], fragment: Path, contract: Optional[Path]) -> str:
    """The schema version a fragment is checked against.

    ``--schema-version``, else the ``fluidVersion`` of the nearest root contract
    above the fragment. With neither the run asks for ``--schema-version``: a
    fragment checked against a version nobody named is judged by the wrong
    schema (a valid 0.7.6 fragment fails on a field 0.7.5 does not have).
    """
    if flag:
        return flag
    if contract is None:
        why = (
            f"no contract.fluid.yaml above {fragment.name} could be taken (a symlinked one is "
            "not, and the search stops at the top of its repository or workspace, and before "
            "a home or temp directory)"
        )
    else:
        try:
            version = _contract_version(contract)
        except Exception as exc:  # noqa: BLE001 - said below, with the file it is about
            problem = " ".join(str(exc).split()).rstrip(".")
            why = f"{contract}, the nearest contract above it, does not load: {problem}"
        else:
            if version is not None:
                return version
            why = f"{contract}, the nearest contract above it, declares no fluidVersion"
    raise CLIError(
        1,
        "schema_version_required",
        {
            "error": (
                f"cannot tell which schema version to check the fragment against: {why}. "
                "Pass --schema-version <version>; fluid validate --list-versions lists them."
            )
        },
    )


def _contract_version(contract: Path) -> Optional[str]:
    """The ``fluidVersion`` a root contract declares, read as the loader reads it.

    :func:`fluid_build.loader.load_contract_fields` parses the root as every
    contract is parsed (bounded, a regular file only, an object at the top), and
    composes the contract only when the version, or the root itself, is a
    ``$ref``: a version kept in a fragment, a root that is a ``$ref`` to its base
    and a ``#/`` pointer are all followed, under the ref root the contract has.
    A contract whose version is written out gives it even when another part of
    it does not compose yet (the fragment under check may be the reason).
    ``None`` when it declares none.
    """
    from fluid_build.loader import load_contract_fields

    version = load_contract_fields(contract, "fluidVersion").get("fluidVersion")
    return None if version is None or version == "" else str(version)


def _handle_list_versions(schema_manager: FluidSchemaManager, args, logger: logging.Logger) -> int:
    """Handle --list-versions flag."""
    try:
        versions = schema_manager.list_available_versions(include_remote=not args.offline)

        if args.format == "json":
            import json

            cprint(json.dumps({"available_versions": versions}, indent=2))
        else:
            cprint("Available FLUID Schema Versions:")
            cprint("==================================")

            bundled = schema_manager.BUNDLED_VERSIONS
            cached = schema_manager.cache.list_cached_versions()

            for version in versions:
                status_indicators = []
                if version in bundled:
                    status_indicators.append("bundled")
                if version in cached:
                    status_indicators.append("cached")

                status = f" ({', '.join(status_indicators)})" if status_indicators else ""
                cprint(f"  {version}{status}")

            if not args.offline:
                cprint("\nNote: Additional versions may be available remotely.")
                cprint("Use --offline to see only local versions.")

        return 0

    except Exception as e:
        error(logger, "list_versions_failed", {"error": str(e)})
        return 1


def _determine_target_version(
    contract: dict, args, schema_manager: FluidSchemaManager, logger: logging.Logger
) -> Tuple[Optional[SchemaVersion], bool]:
    """Determine which schema version to validate against."""
    import fluid_build.cli.validate as _self

    # Explicit version specified
    if args.schema_version:
        parse = _self.SchemaVersion.parse
        return _parse_version(parse, args.schema_version, "invalid_schema_version"), False

    # Auto-detect from contract
    detected = schema_manager.detect_version(contract)
    if detected:
        if args.verbose:
            info(logger, f"Detected FLUID version: {detected}")
        return detected, False

    default_version = _find_latest_compatible_version(args, schema_manager)
    warn(
        logger,
        f"No fluidVersion detected, defaulting to latest compatible version: {default_version}",
    )
    return default_version, True


def _reject_pre_07_contract(contract: Mapping[str, Any]) -> None:
    """Reject contracts declaring a pre-0.7 ``fluidVersion``.

    Pre-0.7 support is being removed project-wide. A 0.4 / 0.5 / 0.6
    contract validated against the bundled 0.7.x schemas produces a
    cascade of misleading errors; failing fast with a clear upgrade
    message is far kinder to the operator.

    Raises:
        CLIError: ``contract_version_unsupported`` when the contract's
            ``fluidVersion`` starts with ``0.4``, ``0.5``, or ``0.6``.
    """
    if not isinstance(contract, Mapping):
        return
    raw_version = str(contract.get("fluidVersion", "")).strip()
    if not raw_version:
        return
    if of_a_removed_line(raw_version):
        raise CLIError(
            1,
            "contract_version_unsupported",
            {
                "version": raw_version,
                "message": (
                    f"FLUID contract schema version {raw_version!r} is no "
                    "longer supported. Pre-0.7 schemas (0.4.x / 0.5.x / "
                    "0.6.x) have been removed; upgrade the contract to "
                    "fluidVersion 0.7.x or later."
                ),
            },
        )


def _available_schema_versions(schema_manager: FluidSchemaManager, args) -> list[SchemaVersion]:
    import fluid_build.cli.validate as _self

    versions = schema_manager.list_available_versions(include_remote=not args.offline)
    return [_self.SchemaVersion.parse(version) for version in versions]


def _filter_compatible_versions(versions: list[SchemaVersion], args) -> list[SchemaVersion]:
    import fluid_build.cli.validate as _self

    compatible = versions

    if args.min_version:
        parse = _self.VersionConstraint.parse
        min_constraint = _parse_version(parse, args.min_version, "invalid_min_version")
        compatible = [version for version in compatible if min_constraint.matches(version)]

    if args.max_version:
        parse = _self.VersionConstraint.parse
        max_constraint = _parse_version(parse, args.max_version, "invalid_max_version")
        compatible = [version for version in compatible if max_constraint.matches(version)]

    return compatible


def _drop_preview_versions(versions: list[SchemaVersion]) -> list[SchemaVersion]:
    """Strip opt-in preview schema versions from an auto-selection candidate list.

    Mirrors ``FluidSchemaManager.latest_bundled_version``: a preview version is
    fully validatable when a contract *declares* it, but must never become the
    silent default for an untagged contract.
    """
    import fluid_build.cli.validate as _self

    preview = _self.FluidSchemaManager.PREVIEW_VERSIONS
    return [v for v in versions if not is_preview(str(v), preview)]


def _find_latest_compatible_version(args, schema_manager: FluidSchemaManager) -> SchemaVersion:
    import fluid_build.cli.validate as _self

    versions = _available_schema_versions(schema_manager, args)
    compatible_versions = _filter_compatible_versions(versions, args)
    # Prefer the newest STABLE candidate. Only fall back to a preview when the
    # caller's own --min-version/--max-version constraints leave nothing else,
    # i.e. the operator asked for it explicitly.
    stable_versions = _self._drop_preview_versions(compatible_versions)
    if stable_versions:
        return stable_versions[-1]
    if compatible_versions:
        return compatible_versions[-1]

    if versions:
        stable_all = _self._drop_preview_versions(versions)
        return stable_all[-1] if stable_all else versions[-1]

    # Degenerate case: no schema versions discoverable at all (e.g. an empty
    # schemas dir). Fall back to the latest bundled schema rather than a
    # hardcoded number that goes stale every release.
    return _self.SchemaVersion.parse(_self.FluidSchemaManager.latest_bundled_version())


def _find_previous_compatible_version(
    current_version: SchemaVersion, args, schema_manager: FluidSchemaManager
) -> Optional[SchemaVersion]:
    versions = _available_schema_versions(schema_manager, args)
    compatible_versions = _filter_compatible_versions(versions, args)
    previous_versions = [version for version in compatible_versions if version < current_version]
    return previous_versions[-1] if previous_versions else None


def _validate_contract_for_version(
    contract: dict,
    target_version: Optional[SchemaVersion],
    args,
    schema_manager: FluidSchemaManager,
    logger: logging.Logger,
    locate: Optional[Callable[..., Optional[str]]] = None,
) -> ValidationResult:
    validation_result = schema_manager.validate_contract(
        contract,
        schema_version=target_version,
        offline_only=args.offline,
        locate=locate,
    )
    _run_contract_rules(contract, target_version, validation_result, args, logger, locate=locate)
    return validation_result


def _add_governance_notes(
    validation_result: Any, contract: Dict[str, Any], args: Any, logger: Any
) -> None:
    """Add, as notes and never warnings, the governance the target does not apply.

    A local file holds no access control, and AWS and GCP read some of ``policy.authz`` only
    to narrow a restriction. The contract is right as written, so a note: ``--strict``, which
    ``fluid ship`` passes, does not fail on it.
    """
    try:
        from fluid_build._validation_issues import anchor as _anchor
        from fluid_build._validation_issues import message_pointer
        from fluid_build.iac.governance_notes import governance_findings

        default = _anchor(contract, "exposes")
        for note, fix in governance_findings(contract):
            validation_result.add_note(
                note,
                event="contract_governance",
                pointer=message_pointer(note, contract, default),
                fix=fix,
            )
    except Exception as exc:  # pragma: no cover - defensive
        if args.verbose:
            info(logger, f"Governance note skipped: {exc}")


def _add_experimental_part_notes(
    validation_result: ValidationResult, contract: Mapping[str, Any], args, logger: logging.Logger
) -> None:
    """One note that names the experimental parts of its schema version the contract uses
    (``fluid_build.experimental_parts``), with their places for ``--verbose`` and the JSON
    output. A note: ``--strict`` does not fail on it."""
    try:
        from fluid_build.experimental_parts import experimental_note

        note = experimental_note(contract)
        if note is not None:
            validation_result.add_note(
                note.message,
                event="contract_experimental_part",
                pointer="",
                parts=[use._asdict() for use in note.parts],
            )
    except Exception as exc:  # noqa: BLE001 - a note never decides the result
        if args.verbose:
            info(logger, f"Experimental part notes skipped: {type(exc).__name__}")


def _add_semantic_view_notes(
    validation_result: Any, contract: Dict[str, Any], args: Any, logger: Any
) -> None:
    """Add a note, never a warning, for each Snowflake expose whose semantics do not fit a
    semantic view, so it gets none: ``--strict`` does not fail on it. ``fluid plan --tofu`` and
    ``fluid apply`` print the same lines among the plugin's plan notices."""
    exposes = contract.get("exposes")
    if not any(
        isinstance(e, Mapping) and isinstance(e.get("semantics"), Mapping) for e in exposes or []
    ):
        return
    try:
        from fluid_build._validation_issues import anchor, message_pointer
        from fluid_build.iac.providers.snowflake_semantics import note_findings

        default = anchor(contract, "exposes")
        for note, fix in note_findings(contract):
            validation_result.add_note(
                note,
                event="contract_semantic_view",
                pointer=message_pointer(note, contract, default),
                fix=fix,
            )
    except Exception as exc:  # pragma: no cover - defensive
        if args.verbose:
            info(logger, f"Semantic view note skipped: {exc}")


def _check_aws_plan(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """What the AWS planner plans and the OpenTofu engine does not create.

    The planner itself runs, offline and with a placeholder account, so neither credentials
    nor boto3 decide the result: ``fluid plan`` and ``fluid apply`` refuse the same ops.
    """
    try:
        from fluid_build.iac.governance_validation import aws_plan_errors

        errors = aws_plan_errors(contract)
    except Exception as exc:  # noqa: BLE001 - reported below, never skipped
        # As for the governance check: a check that could not run checked nothing. A contract
        # with schema errors is not valid already, and those errors are the fix.
        if not _has_schema_errors(validation_result):
            _add_findings(
                validation_result,
                contract,
                "contract_check_failed",
                [
                    f"The AWS plan check stopped with {type(exc).__name__}, so whether `fluid "
                    "apply` would refuse a resource of this contract was not checked, and the "
                    "contract is not reported valid."
                ],
                anchor="exposes",
                fix="Report it as a forge-cli bug, with the contract if you can share it.",
            )
        return
    _add_findings(validation_result, contract, "contract_governance", errors, anchor="exposes")


def _check_other_planners(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """Whether the GCP or the Snowflake planner can plan the contract, offline: ``fluid generate
    iac`` and ``fluid apply`` stop where it cannot (``generate_iac.native_actions``). Asked only of
    a contract without an error so far: such an error names its field, and may be the cause."""
    if validation_result.errors:
        return
    from fluid_build.iac.governance_validation import check_planner

    for cloud, name in (("gcp", "GCP"), ("snowflake", "Snowflake")):
        try:
            check_planner(contract, cloud)
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            _add_findings(
                validation_result,
                contract,
                "contract_check_failed",
                [
                    f"The {name} planner stopped with {type(exc).__name__}, so `fluid generate iac` "
                    f"and `fluid apply` would stop for {name}, and the contract is not reported "
                    "valid."
                ],
                anchor="exposes",
                fix="Report it as a forge-cli bug, with the contract if you can share it.",
            )


def _warn_unplaced_buckets(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """Say which local exposes ``fluid apply`` may refuse for a bucket whose region the contract
    does not name: a warning where an apply from here would refuse it, else a note, which
    ``--strict`` does not count. A location written as ``{{ env.NAME }}`` is read where the
    variable is set."""
    from fluid_build.iac.placement import refuses_an_unplaced_bucket
    from fluid_build.policy.sovereignty import unplaced_bucket_warnings

    from .plan import filled_placement_view

    if not isinstance(contract, Mapping) or not contract.get("sovereignty"):
        return
    try:
        view = filled_placement_view(contract)
        found = unplaced_bucket_warnings(view)
        refused = bool(found) and refuses_an_unplaced_bucket(view["sovereignty"])
    except Exception:  # noqa: BLE001 - the policy check above reports a shape it cannot read
        return
    if found:
        _add_findings(
            validation_result,
            contract,
            "contract_sovereignty",
            warnings=found if refused else (),
            notes=() if refused else [text.replace("⚠️", "ℹ️", 1) for text in found],
            anchor="sovereignty",
        )


def _governance_messages(
    validation_result: ValidationResult,
    contract: Mapping[str, Any],
    check: Callable[[Any], Tuple[bool, List[str]]],
    name: str,
) -> Tuple[bool, List[str]]:
    """``check(contract)``, or no messages and an error when it stops on a shape the schema
    refuses too, so that the schema errors are still reported."""
    try:
        return check(contract)
    except Exception as exc:  # noqa: BLE001 - reported, never skipped
        _add_stopped_check(
            validation_result, contract, exc, f"{name} check", f"the {name} of this contract"
        )
        return False, []


def _reporting_a_stop(what: str, *, result_at: int) -> Callable[..., Callable[..., None]]:
    """``checks(contract, ...)`` with an error in its result, the argument at ``result_at``, when
    one of the checks stops.

    They read shapes the schema may have refused. One that stops on such a shape must not take
    away the schema errors, which say what to fix."""

    def guard(checks: Callable[..., None]) -> Callable[..., None]:
        @functools.wraps(checks)
        def reporting(*args: Any, **kwargs: Any) -> None:
            try:
                checks(*args, **kwargs)
            except CLIError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported, never skipped
                _add_stopped_check(
                    args[result_at], args[0], exc, f"run of the {what}", "the rest of this contract"
                )

        return reporting

    return guard


@_reporting_a_stop("contract rules", result_at=2)
def _run_contract_rules(
    contract: dict,
    target_version: Optional[SchemaVersion],
    validation_result: ValidationResult,
    args,
    logger: logging.Logger,
    locate: Optional[Callable[..., Optional[str]]] = None,
    compute_bundle: Optional[str] = None,
) -> None:
    """The contract-level rules ``fluid validate`` runs after JSON-Schema.

    Governance (sovereignty, agent policy), metadata consistency, binding
    prerequisites, packaging, semantics and composition. Split out of
    :func:`_validate_contract_for_version` so the bundle path runs exactly
    the same rules on the resolved contract a bundle carries: it used to run
    JSON-Schema only, so a bundle whose overlay pinned a denied region
    validated clean while the same contract validated with ``--env`` failed.
    Findings are appended to ``validation_result``. ``compute_bundle`` is the bundle being
    validated: its compute classes are judged by the policy snapshot it carries.
    """
    import fluid_build.cli.validate as _self
    from fluid_build import _written_places

    if from_08_on(contract.get("fluidVersion")):
        from fluid_build._forge_extensions import as_written

        contract = as_written(contract)
    _note_that_no_command_acts(validation_result, contract)
    _refuse_advised_tool_part(validation_result, contract)
    _column_type_gate.report(validation_result, contract)
    for unknown in findings(contract):
        validation_result.add_error(
            str(unknown), event="contract_name_unknown", pointer=unknown.pointer
        )
    for idle in builds_that_run_nothing(contract):
        validation_result.add_note(
            idle.note, event="contract_build_runs_nothing", pointer=idle.pointer
        )
    contract = _tool_parts.without_tool_parts(contract)  # the rules below judge the rest
    # They read the data rules of Forge's extension at their places of 0.7.7, and their
    # findings name the places of the file. The schema manager reports what cannot be read.
    contract, since = _for_the_rules(contract, validation_result)
    # A type DuckDB has none of, on a local file: the cloud checks below say it for theirs.
    from fluid_build.providers.local.column_types import local_type_refusals

    _add_findings(
        validation_result,
        contract,
        "contract_governance",
        local_type_refusals(contract),
        anchor="exposes",
    )

    # FLUID 0.7.1+ governance validation
    if target_version and target_version >= _self.SchemaVersion.parse("0.7.1"):
        if not args.quiet and args.verbose:
            info(logger, "Running FLUID 0.7.1 governance validation...")

        sovereignty_valid, sovereignty_messages = _governance_messages(
            validation_result, contract, validate_sovereignty, "sovereignty"
        )
        for msg in sovereignty_messages:
            if "❌" in msg:
                _add_findings(
                    validation_result, contract, "contract_sovereignty", [msg], anchor="sovereignty"
                )
            elif "⚠️" in msg:
                _add_findings(
                    validation_result,
                    contract,
                    "contract_sovereignty",
                    warnings=[msg],
                    anchor="sovereignty",
                )
            else:
                if args.verbose:
                    info(logger, msg)

        if not sovereignty_valid:
            validation_result.is_valid = False
        _warn_unplaced_buckets(validation_result, contract)

        agent_policy_valid, agent_messages = _governance_messages(
            validation_result, contract, validate_agent_policy, "agent policy"
        )
        for msg in agent_messages:
            if "❌" in msg:
                _add_findings(validation_result, contract, "contract_agent_policy", [msg])
            elif "⚠️" in msg:
                _add_findings(validation_result, contract, "contract_agent_policy", warnings=[msg])
            else:
                if args.verbose:
                    info(logger, msg)

        if not agent_policy_valid:
            validation_result.is_valid = False

    # Composition rules and the authoring lint run last
    # (:func:`_composition_check`, :func:`_authoring_lint_check`).
    #
    # Gate by major version 0, from 0.7 on. The rule's output enum
    # (SDP/ADP/CDP) was formalised on ``metadata.productType`` in
    # v0.7.3, but the rule itself works on every 0.7.x contract via
    # the ``metadata.layer`` fallback in ``product_types.py``. Future
    # schema majors must opt in here explicitly so we don't silently
    # apply the rule to contract surfaces that don't model it.
    declared = contract.get("fluidVersion")
    if at_least(declared, "0.7.0") and older_than(declared, "1.0.0"):
        # --- Metadata self-consistency (layer ↔ productType) -------------
        # ``normalize_metadata_in_place`` raises ``ProductTypeError`` when
        # ``metadata.layer`` and ``metadata.productType`` disagree with the
        # canonical Bronze↔SDP / Silver↔ADP / Gold↔CDP mapping (or when
        # either field carries an unknown value / non-string type). Run it
        # on a COPY so validate never mutates the caller's contract, and
        # route any violation to the error collector so ``fluid validate``
        # rejects e.g. ``Silver`` + ``CDP``.
        try:
            import copy as _copy

            from fluid_build.forge.product_types import (
                ProductTypeError,
                normalize_metadata_in_place,
            )

            metadata = contract.get("metadata")
            if isinstance(metadata, dict):
                try:
                    normalize_metadata_in_place(_copy.deepcopy(metadata))
                except ProductTypeError as pte:
                    validation_result.add_error(
                        f"metadata consistency: {pte}",
                        event="contract_product_type_inconsistent",
                        pointer="/metadata",
                    )
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            _add_stopped_check(
                validation_result,
                contract,
                exc,
                "metadata consistency check",
                "whether metadata.layer and metadata.productType agree",
                anchor="metadata",
            )

        # --- One contract id per expose (0.7.6) --------------------------
        # ``exposes[].contract.id`` is exported verbatim as the ODCS ``id``
        # and the ODPS output port ``contractId``, so two exposes claiming
        # one id publish two different contracts under a single identity.
        # JSON Schema cannot express uniqueness across a nested key, which
        # is why this is a code check. Resolved through module-self so the
        # test seam on the helper keeps working.
        _add_findings(
            validation_result,
            contract,
            "contract_duplicate_id",
            _self._duplicate_contract_id_errors(contract),
            anchor="exposes",
        )

        # Secret references against the grammar and the operator's policy.
        _check_secret_refs(validation_result, read_once(contract))

        # The DAGs' alert routes (alerts.routes): kinds, Airflow connections, no secret.
        _check_alerts(validation_result, contract)

        # Iceberg table maintenance (exposes[].iceberg.maintenance): the build whose runtime
        # runs it, the retention floors and each backend's limits.
        _check_maintenance(validation_result, contract)

        # A '.' or '..' segment in a table's binding.location.path, for every table.
        _check_location_dot_segments(validation_result, contract)
        # Airflow pools per output table (orchestration.airflow.poolPerOutputTable): a build
        # that writes several tables cannot be serialized with one pool.
        _check_table_pools(validation_result, contract)
        # SQL stages declared before a stage they depend on: the numbered scripts run wrong.
        _check_sql_stage_order(validation_result, contract)
        _check_build_dependencies(validation_result, contract)
        # A hand-declared orchestration.tasks entry the named scheduler refuses to render
        # (``fluid generate schedule`` stops on it): a warning here, before the DAG is made.
        _check_orchestration_tasks(validation_result, contract)

        # forge Spark builds, compiled to their job config under the operator's broker,
        # registry and secrets policy (an unlisted host warns here, refuses at run time).
        from fluid_build.spark import compiler as _spark

        _add_findings(
            validation_result,
            contract,
            "contract_spark",
            _spark.validation_errors(contract),
            _spark.validation_warnings(contract),
            anchor="builds",
        )
        # Their execution role and sparkConf under the operator's allowlists: a missing
        # entry warns here and is refused when the IaC is generated or applied (#818).
        from fluid_build.iac.providers import aws_identity as _spark_identity

        _add_findings(
            validation_result,
            contract,
            "contract_spark_identity",
            _spark_identity.validation_errors(contract),
            _spark_identity.validation_warnings(contract),
            anchor="builds",
        )

        # --- Iceberg streaming-sink checks (RFC-streaming-extension §6.8) --
        # Catch the connector's silent-fail-at-first-record traps at validate
        # time: a sink with no Iceberg expose, the v1-deferred upsert mode,
        # dynamic routing without a route field, a catalog kind the shared
        # table does not know or whose required location keys are missing, a
        # sink.catalog that disagrees with the expose, or an operator override
        # that moves the warehouse or sets both catalog selectors.
        #
        # This gate and the two below fail CLOSED: a crash inside one is an
        # error, not a --verbose-only note. It used to be the latter, so a
        # validator that raised on some contract shape passed that contract
        # as valid with the gate silently switched off.
        try:
            from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
                validate_iceberg_sink,
            )

            ice_errors, ice_warnings = validate_iceberg_sink(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_iceberg_sink",
                ice_errors,
                ice_warnings,
                anchor="exposes",
            )
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            validation_result.add_error(
                f"Iceberg sink check could not run ({type(exc).__name__}: {exc}); "
                "the contract was NOT checked for streaming-sink defects",
                event="contract_check_failed",
                pointer="",
            )
            validation_result.is_valid = False

        # --- Confluent Tableflow binding checks (RFC-streaming-extension §15) --
        # A confluent-bound Iceberg expose carries hard Tableflow inputs
        # (environment_id / kafka_cluster_id / bucket / role ARN) that have no
        # other home — surface a clean error at validate time (anti-no-op gate)
        # instead of emitting an incomplete module that fails at apply.
        try:
            from fluid_build.iac.providers.confluent import validate_confluent_binding

            cf_errors, cf_warnings = validate_confluent_binding(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_confluent_binding",
                cf_errors,
                cf_warnings,
                anchor="exposes",
            )
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            validation_result.add_error(
                f"Confluent binding check could not run ({type(exc).__name__}: {exc}); "
                "the contract was NOT checked for Tableflow binding defects",
                event="contract_check_failed",
                pointer="",
            )
            validation_result.is_valid = False

        # --- Databricks: everything its emitter refuses, from the same pass ---
        from fluid_build.iac.source import checked_alone, contract_source, source_contract_file

        with contract_source(source_contract_file(getattr(args, "contract", None))):
            _databricks_binding_check(validation_result, contract)

        # --- dbt builds: column types the build's adapter has no mapping for ---
        _dbt_column_type_check(validation_result, contract)

        # --- A bucket written as an address (s3://lake, lake/) ---------------
        # plan, apply and generate iac refuse it too, a variable's value included.
        from fluid_build.iac.bucket_names import bucket_addresses

        for address in bucket_addresses(contract, fill_in=False):
            _add_findings(
                validation_result,
                contract,
                "contract_bucket_is_an_address",
                [f"{address.problem}. {address.fix}."],
                anchor="exposes",
                fix=address.fix,
            )

        # --- Iceberg prerequisite checks (anti-no-op gate) ------------------
        # The Snowflake and GCP IaC emitters are emit-when-derivable: an
        # Iceberg expose missing a required input yields no EXTERNAL VOLUME /
        # catalog integration / GCS bucket rather than a broken one. Right for
        # a pure emitter, but silent on its own, so the user would only find
        # out at `dbt run`. Surface it here instead.
        try:
            from fluid_build.iac.iceberg_validation import validate_iceberg_bindings

            ice_errors, ice_warnings = validate_iceberg_bindings(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_iceberg_binding",
                ice_errors,
                ice_warnings,
                anchor="exposes",
            )
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            validation_result.add_error(
                f"Iceberg binding check could not run ({type(exc).__name__}: {exc}); "
                "the contract was NOT checked for Iceberg prerequisite defects",
                event="contract_check_failed",
                pointer="",
            )
            validation_result.is_valid = False

        # --- policy.privacy.masking that the build of an output would drop ------
        try:
            from fluid_build.iac.masking_gate import masking_error_findings

            for message, fix in masking_error_findings(contract, validating=True):
                _add_findings(
                    validation_result,
                    contract,
                    "contract_privacy",
                    [message],
                    anchor="builds",
                    fix=fix,
                )
        except Exception as exc:  # pragma: no cover - defensive
            _add_findings(
                validation_result,
                contract,
                "contract_privacy",
                [f"The masking of the outputs could not be checked ({type(exc).__name__})"],
                anchor="builds",
                fix="Report it as a forge-cli bug, with the contract if you can share it.",
            )

        # --- policy.privacy.masking on what the local provider writes ------
        # A rule the apply cannot check is an error; one it checks against the written
        # data is a note (the contract is right as written when its SQL treats the column).
        try:
            from fluid_build.iac.iceberg_validation import local_masking_findings
            from fluid_build.providers.local.planner import (
                LOCAL_MASKING_ERROR_FIX,
                LOCAL_MASKING_NOTE_FIX,
            )

            mask_errors, mask_notes = local_masking_findings(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_privacy",
                mask_errors,
                anchor="exposes",
                fix=LOCAL_MASKING_ERROR_FIX,
            )
            _add_findings(
                validation_result,
                contract,
                "contract_privacy",
                notes=mask_notes,
                anchor="exposes",
                fix=LOCAL_MASKING_NOTE_FIX,
            )
        except Exception as exc:  # noqa: BLE001 (reported, never swallowed)
            validation_result.add_error(
                f"Local masking check could not run ({type(exc).__name__}: {exc}); "
                "the contract was NOT checked for masking the local apply cannot check",
                event="contract_check_failed",
                pointer="",
            )
            validation_result.is_valid = False

        # --- GCP binding checks (anti-no-op gate) ---------------------------
        # The GCP IaC emitter resolves each expose to a BigQuery / GCS /
        # Pub-Sub / Iceberg target and emits nothing when it cannot. Surface
        # the unresolvable ones here — through the emitter's OWN resolver, so
        # the gate cannot drift from what `fluid generate iac` will do —
        # rather than letting the user discover an empty module at apply.
        try:
            from fluid_build.iac.providers.gcp import validate_gcp_binding

            gcp_errors, gcp_warnings = validate_gcp_binding(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_gcp_binding",
                gcp_errors,
                gcp_warnings,
                anchor="exposes",
            )
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            _add_stopped_check(
                validation_result,
                contract,
                exc,
                "GCP binding check",
                "whether `fluid generate iac` can resolve each GCP expose",
            )

        # --- Governance a cloud binding cannot apply (refused at apply) ----
        # Unmapped or placeholder principals, column restrictions nothing
        # enforces, a key reference for the wrong cloud: the same derivations
        # `fluid apply` refuses them with, reported here at stage 2.
        try:
            from fluid_build.iac.governance_validation import validate_governance

            gov_errors, gov_warnings = validate_governance(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_governance",
                gov_errors,
                gov_warnings,
                anchor="exposes",
            )
            # A label that needs a held-back variable: plan and apply refuse it whatever the
            # variable holds, so --strict makes this an error.
            from fluid_build.iac.published_texts import unfilled_label_warning, unfilled_labels

            _add_findings(
                validation_result,
                contract,
                "contract_credential_variable_in_a_label",
                warnings=[
                    unfilled_label_warning(*found)
                    + " `fluid plan` and `fluid apply` refuse it. If the value is not a secret, "
                    "rename the variable outside the password/secret/token/key family."
                    for found in unfilled_labels(contract)
                ],
                anchor="labels",
            )
        except Exception as exc:  # noqa: BLE001 - reported below, never skipped
            # A check that could not run checked nothing: the contract is not reported valid.
            # A contract with schema errors is not valid already, and the check reads shapes
            # the schema has not accepted: those errors are the fix, so the crash adds none.
            # Only the exception's class is shown; its message could quote the contract.
            if not _has_schema_errors(validation_result):
                _add_findings(
                    validation_result,
                    contract,
                    "contract_check_failed",
                    [
                        "The governance check stopped with "
                        f"{type(exc).__name__}, so the grants, masks, row filters and other "
                        "governance this contract declares were not checked, and the contract "
                        "is not reported valid."
                    ],
                    anchor="exposes",
                    fix="Report it as a forge-cli bug, with the contract if you can share it.",
                )

        _check_aws_plan(validation_result, contract)
        _check_other_planners(validation_result, contract)

        # --- Compute classes: the policy file a computeClass names -----------
        # A contract that names no class reads no file. A class needs fluid.compute.yaml at
        # the workspace root, which defines it and maps it to a warehouse in each environment.
        try:
            from fluid_build.compute_policy import validation_findings

            bundled = None
            if compute_bundle is not None:
                from fluid_build.compute_snapshot import bundle_findings

                bundled = bundle_findings(contract, compute_bundle, getattr(args, "env", None))
            _add_findings(
                validation_result,
                contract,
                "contract_compute_class",
                (
                    bundled
                    if bundled is not None
                    else (
                        []
                        if checked_alone()
                        else validation_findings(
                            contract, getattr(args, "contract", None), getattr(args, "env", None)
                        )
                    )
                ),
                [],
                anchor="builds",
            )
        except Exception as exc:  # noqa: BLE001 - reported below, never skipped
            if not _has_schema_errors(validation_result):
                _add_findings(
                    validation_result,
                    contract,
                    "contract_check_failed",
                    [
                        "The compute class check stopped with "
                        f"{type(exc).__name__}, so the computeClass this contract names was not "
                        "checked, and the contract is not reported valid."
                    ],
                    anchor="builds",
                    fix="Report it as a forge-cli bug, with the contract if you can share it.",
                )

        # --- Masking a build may apply: a note, never a warning ---------------
        # Only a DuckDB acquisition build is known to apply `policy.privacy.masking`. A dbt
        # or SQL build, or a connector's own setting, may: the contract can be right as
        # written, so a note, and `--strict`, which `fluid ship` passes, does not fail on it.
        # A build that surely applies nothing is refused above.
        try:
            from fluid_build._validation_issues import anchor as _anchor
            from fluid_build._validation_issues import message_pointer
            from fluid_build.iac.masking_gate import masking_findings

            default = _anchor(contract, "exposes")
            for note, fix in masking_findings(contract):
                validation_result.add_note(
                    note,
                    event="contract_governance",
                    pointer=message_pointer(note, contract, default),
                    fix=fix,
                )
        except Exception as exc:  # pragma: no cover - defensive
            if args.verbose:
                info(logger, f"Masking note skipped: {exc}")

        _add_governance_notes(validation_result, contract, args, logger)
        _add_semantic_view_notes(validation_result, contract, args, logger)
        _add_experimental_part_notes(validation_result, contract, args, logger)

        _check_glue_layout(validation_result, contract)

        # --- two exposes on one table, and only one restricts a column (NOTE) -----
        # A note, not a warning: the contract is as valid as before, also under --strict.
        try:
            from fluid_build.output_ports.vector import embedded_columns
            from fluid_build.policy.shared_table import shared_table_warnings

            _add_findings(
                validation_result,
                contract,
                "contract_shared_table_restrictions",
                notes=shared_table_warnings(contract, embedded=embedded_columns),
                anchor="exposes",
            )
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            _add_stopped_check(
                validation_result,
                contract,
                exc,
                "shared table check",
                "whether two exposes of one table restrict the same columns",
            )

        # --- pgvector vector output-port binding checks ---------------------
        # A pgvector-bound expose (binding.platform: pgvector) needs a vector
        # dimension and non-colliding embeddings-table names — surface a clean
        # error at validate time (anti-no-op gate) instead of emitting an
        # incomplete/colliding target. Warnings flag incomplete RAG provenance.
        try:
            from fluid_build.output_ports.vector import validate_vector_binding

            vec_errors, vec_warnings = validate_vector_binding(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_vector_binding",
                vec_errors,
                vec_warnings,
                anchor="exposes",
            )
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            _add_stopped_check(
                validation_result,
                contract,
                exc,
                "vector binding check",
                "the dimension and the table name of each vector output port",
            )

        # --- {{ env.NAME }} naming a variable that is unset or empty (WARNING) --
        # plan, apply, diff and generate iac refuse such a contract before they
        # deploy anything. Validate often runs where the deploy environment is
        # not (a CI job), so it warns, and --strict makes it an error. A crash in
        # the check is reported, never swallowed.
        try:
            from fluid_build.util.env_templates import missing_fields

            for name, places in missing_fields(read_once(contract)).items():
                _add_findings(
                    validation_result,
                    contract,
                    "contract_env_placeholder_unset",
                    warnings=[_env_placeholder_warning(name, places)],
                    anchor=places[0].split(".")[0].split("[")[0],
                )
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            validation_result.add_warning(
                f"Environment-placeholder check could not run ({type(exc).__name__}: {exc}); "
                "the contract was NOT checked for {{ env.NAME }} variables that are unset",
                event="contract_check_failed",
                pointer="",
            )

        # --- A name or a place that needs a credential-shaped variable (WARNING) ---
        # plan, apply and generate iac refuse it whatever the variable holds, and so
        # does a build (iac/unfilled_names.py). A warning like the one above, so
        # --strict makes it an error.
        try:
            from fluid_build.iac.unfilled_names import credential_variables_in_sql, unfilled_names
            from fluid_build.util.acquisition_credentials import credential_variables_elsewhere

            for event, needs, found in (
                (
                    "contract_credential_variable_in_a_name",
                    "one in a name or a location",
                    unfilled_names(contract),
                ),
                (
                    "contract_credential_variable_in_sql",
                    "one in SQL",
                    credential_variables_in_sql(contract),
                ),
                (
                    "contract_credential_variable_in_a_setting",
                    "one in a setting that is no sign-in",
                    credential_variables_elsewhere(contract),
                ),
            ):
                held: Dict[str, List[str]] = {}
                for field, name in found:
                    held.setdefault(name, []).append(field)
                for name, places in held.items():
                    _add_findings(
                        validation_result,
                        contract,
                        event,
                        warnings=[_credential_variable_warning(name, places, needs)],
                        anchor=places[0].split(".")[0].split("[")[0],
                    )
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            validation_result.add_warning(
                f"Credential-variable check could not run ({type(exc).__name__}: {exc}); "
                "the contract was NOT checked for names that need a credential-shaped variable",
                event="contract_check_failed",
                pointer="",
            )

        # --- A continuous trigger on a batch build (WARNING) ---------------
        # trigger.type continuous (0.7.6) says the job's platform keeps it
        # running, so no scheduler starts the build. forge-cli runs dbt,
        # python, inline-SQL and batch-acquisition builds to completion: the
        # dbt and python runners refuse the trigger, and only fluid apply runs
        # the others. A warning, not an error: plain validate passes and
        # --strict fails. A crash in the check is reported, never swallowed.
        try:
            from fluid_build.build_runners.base import continuous_trigger_warnings

            _add_findings(
                validation_result,
                contract,
                "contract_continuous_trigger",
                warnings=continuous_trigger_warnings(contract),
                anchor="builds",
            )
        except Exception as exc:  # noqa: BLE001 — reported, never swallowed
            validation_result.add_warning(
                f"Continuous-trigger check could not run ({type(exc).__name__}: {exc}); "
                "the contract was NOT checked for a continuous trigger on a batch build",
                event="contract_check_failed",
                pointer="",
            )

        _dbt_warehouse_check(validation_result, contract)
        _dbt_runtime_platform_check(validation_result, contract)
        _dbt_table_notes(validation_result, contract)
        _write_mode_check(validation_result, contract)
        _unwritten_model_check(validation_result, contract, getattr(args, "contract", None))

        # --- An id the build phase refuses (WARNING) -----------------------
        _build_id_check(validation_result, contract)

        # --- Packaging checks (RFC-packaging-modes.md file 9) ---------------
        # ``fluid validate`` had NO packaging awareness: a `shared` block with
        # no `pool` validated clean and then failed at `fluid plan` with an
        # error whose own remediation says "Run 'fluid validate <contract>'
        # first to rule out a contract problem". Resolving through the same
        # single chokepoint plan/generate-iac/apply use means validate cannot
        # drift from what those stages will decide.
        #
        # The overlay check needs the base and the override SEPARATELY, so it
        # composes each on its own rather than taking the (already deep-merged)
        # contract: an overlay that flips `mode` while inheriting the base's
        # `containers` map changes nothing for those kinds, because the
        # per-kind entries beat `mode`.
        try:
            from fluid_build.iac.packaging import (
                validate_overlay_packaging,
                validate_packaging_block,
            )

            pkg_errors, pkg_warnings = validate_packaging_block(contract)
            contract_path = getattr(args, "contract", None)
            env = getattr(args, "env", None)
            if contract_path and env:
                from fluid_build.loader import load_contract_fields, load_overlay_fields

                found = load_overlay_fields(contract_path, env, "packaging")
                if found is not None:
                    _overlay_path, overlay_doc = found
                    ov_errors, ov_warnings = validate_overlay_packaging(
                        load_contract_fields(contract_path, "packaging"), overlay_doc
                    )
                    pkg_errors.extend(ov_errors)
                    pkg_warnings.extend(ov_warnings)
            _add_findings(
                validation_result,
                contract,
                "contract_packaging",
                pkg_errors,
                pkg_warnings,
                anchor="packaging",
            )
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            _add_stopped_check(
                validation_result,
                contract,
                exc,
                "packaging check",
                "the packaging of this contract and of its overlay",
                anchor="packaging",
            )

        # --- Semantic-model checks (double aggregation) ---------------------
        # A measure's ``expr`` is the PRE-aggregation input that ``agg`` is
        # applied to, so ``{agg: sum, expr: SUM(amount)}`` compiles to
        # SUM(SUM(amount)) — invalid SQL on every engine, on both the governed
        # MCP query path and the dbt MetricFlow export. The emitters were fixed
        # to stop producing it; nothing caught it in a hand-authored or
        # third-party contract, which validated clean and then failed at query
        # time with an opaque engine error. Also the references a JSON Schema
        # cannot check: a relationship's target expose and columns, and a
        # validity window's bounds and natural entity (0.7.7).
        try:
            from fluid_build.forge_datamodel.semantics_builder import (
                validate_semantics_block,
            )

            sem_errors, sem_warnings = validate_semantics_block(contract)
            _add_findings(
                validation_result,
                contract,
                "contract_semantics",
                sem_errors,
                sem_warnings,
                anchor="exposes",
            )
        except Exception as exc:  # noqa: BLE001 - reported, never skipped
            _add_stopped_check(
                validation_result,
                contract,
                exc,
                "semantic model check",
                "the measures, relationships and validity windows of the semantics blocks",
            )

        # --- The owner's privacy rules for a release (0.7.7) ------------------
        _privacy_check(validation_result, contract, args, logger)
        _distortion_family_check(validation_result, contract)
        _distortion_threat_check(validation_result, contract)
        _distortion_levels_check(validation_result, contract)
        _distortion_rule_check(validation_result, contract)
        _perturbation_twin_check(validation_result, contract)

        # --- Values 0.7.7 takes as 0.7.6 did, and warns about ------------------
        _old_form_check(validation_result, contract, target_version)

        # --- Rules about valid data (RFC-data-rules.md, 0.7.7) ---------------
        _data_rules_check(validation_result, contract)
        _data_profile_check(validation_result, contract)
        _quality_run_check(validation_result, contract)
        _unchecked_gate_notes(validation_result, contract)
        _reader_option_warnings(validation_result, contract)
        _consumer_check(validation_result, contract)

        # --- Composition rules, then the authoring lint (WARNINGS) -----------
        _composition_check(validation_result, contract, args, logger)
        _reference_check(validation_result, contract, args, logger)
        _authoring_lint_check(validation_result, read_once(contract), locate)

    _add_specification_results(validation_result, contract)
    _written_places.as_the_author_wrote(validation_result, contract, since)


def _for_the_rules(contract: Any, validation_result: ValidationResult) -> Tuple[Any, Any]:
    """``contract``, a written one, as the engines read it (without the extensions of Forge when
    one of them cannot be read), and what
    :func:`_written_places.as_the_author_wrote` needs to name the written places afterwards."""
    from fluid_build import _written_places
    from fluid_build._forge_extensions import (
        ExtensionNotRead,
        for_findings,
        without_what_cannot_be_read,
    )

    try:
        contract = for_findings(contract)  # check_whole_contract says what is not listed
    except ExtensionNotRead:  # an error of its own already: the rest is judged without it
        contract = without_what_cannot_be_read(contract)
    return contract, _written_places.so_far(validation_result)


def _add_specification_results(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """For a valid contract of FLUID 0.8, its advice, and each location field that nothing in
    forge-cli reads (``fluid plan`` and ``fluid apply`` refuse those). Its rules of consistency
    are among the checks of the whole contract (``check_whole_contract``)."""
    if _has_schema_errors(validation_result):
        return
    from fluid_build._location_fields import unread
    from fluid_build._spec_results import add_advice

    add_advice(validation_result, contract)
    for where, message in unread(contract):
        validation_result.add_error(
            message, event="contract_location_field_not_read", pointer=where
        )


def _privacy_check(
    validation_result: ValidationResult, contract: Dict[str, Any], args: Any, logger: Any
) -> None:
    """The exposes and columns the ``privacy`` block names (0.7.7), into the result.

    A JSON Schema checks the block's shape and ranges; this checks what it cannot. A block with
    no error also gets a note for each column it withholds by a tie to a listed one (the
    contract is right as written, so a note: ``--strict`` does not fail on it).
    """
    try:
        from fluid_build.forge_datamodel.privacy_policy import validate_privacy_block

        errors, warnings = validate_privacy_block(contract)
        notes: List[str] = []
        if not errors and "privacy" in contract:
            try:
                notes = _privacy_tie_notes(contract)
            except Exception as exc:  # noqa: BLE001 - the block's own findings stay
                notes = [
                    "the privacy block's tied columns could not be listed "
                    f"({type(exc).__name__}); the block itself was checked"
                ]
                if args.verbose:
                    info(logger, f"Privacy tie notes skipped: {type(exc).__name__}")
        _add_findings(
            validation_result,
            contract,
            "contract_privacy",
            errors,
            warnings,
            notes,
            anchor="privacy",
        )
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        # The class only: the exception's text may quote the contract.
        _add_findings(
            validation_result,
            contract,
            "contract_check_failed",
            [
                f"privacy block check could not run ({type(exc).__name__}); "
                + (
                    "the contract was NOT checked for the privacy block's references and ranges"
                    if "privacy" in contract
                    else "the contract was NOT checked for a privacy block"
                )
            ],
            anchor="privacy",
        )
        validation_result.is_valid = False
        if args.verbose:
            info(logger, f"Privacy policy check failed: {type(exc).__name__}")


def _distortion_family_check(validation_result: ValidationResult, contract: Dict[str, Any]) -> None:
    """One warning for each ``scale``, ``shift`` or ``permute`` rule that names no family.

    A family left unnamed takes its key from its smallest distorted column, so a rule added or
    removed elsewhere can re-key the release. Read from the raw contract: no masking import.
    """
    warnings: List[str] = []
    at: Dict[str, str] = {}
    for expose in _dict_exposes(contract):
        for index, rule in enumerate(_masking_rule_list(expose)):
            if not isinstance(rule, dict) or rule.get("strategy") not in _DISTORTIONS:
                continue
            params = rule.get("params")
            if not (isinstance(params, dict) and params.get("family")):
                warnings.append(
                    f"exposes[{expose.get('exposeId')}].{_distortions_at(expose)}: "
                    f"{rule.get('column')} ({rule.get('strategy')}) names no params.family; "
                    "name the family to keep its parameters across edits of the contract"
                )
                at[warnings[-1]] = _mask_pointer(contract, expose, index)
    if warnings:
        _add_findings(
            validation_result,
            contract,
            "contract_privacy",
            [],
            warnings,
            [],
            anchor="exposes",
            fix="Name the family in params.family, so the rule keeps its parameters when the "
            "contract is edited.",
            at=at,
        )


def _distortion_threat_check(validation_result: ValidationResult, contract: Dict[str, Any]) -> None:
    """One note for each expose that carries a ``scale``, ``shift`` or ``permute`` rule.

    These strategies keep one keyed constant per family, so they protect against casual reading
    and not against analysis of structured data. The contract is right as written, so this is a
    note and ``--strict`` does not fail on it. Read from the raw contract: no masking import.
    """
    notes: List[str] = []
    for expose in _dict_exposes(contract):
        strategies = sorted(
            {
                str(rule.get("strategy"))
                for rule in _masking_rule_list(expose)
                if isinstance(rule, dict) and rule.get("strategy") in _DISTORTIONS
            }
        )
        if strategies:
            notes.append(
                f"exposes[{expose.get('exposeId')}].{_distortions_at(expose)}: "
                f"{', '.join(strategies)} protects against casual reading, not against analysis "
                "of structured data: values in whole thousands reveal a scale factor, calendar "
                "patterns reveal a shift, and level frequencies invert a permute; a "
                "contributorKey and a wider band make scale and shift stronger, and permute "
                "has neither"
            )
    if notes:
        _add_findings(
            validation_result,
            contract,
            "contract_privacy",
            [],
            [],
            notes,
            anchor="exposes",
            fix="Set a contributorKey and a wider band on scale and shift rules, or use another "
            "strategy for a column that analysis of the released data could expose.",
        )


def _distortion_levels_check(validation_result: ValidationResult, contract: Dict[str, Any]) -> None:
    """One note for each ``permute`` rule on a column with fewer than three declared levels.

    A landing refuses such a column (two levels have one permutation that moves both), so the
    note names the column and says why. A note, not a warning: ``--strict`` does not fail on
    it. It never names a level.
    """
    notes: List[str] = []
    try:
        from fluid_build.data_rules import _model
        from fluid_build.distortion._apply import declared_levels

        by_id = {e.expose_id: e for e in _model.build(contract) if e.expose_id}
    except Exception:  # noqa: BLE001 - a contract that cannot be read is reported elsewhere
        return
    at: Dict[str, str] = {}
    for expose in _dict_exposes(contract):
        found = by_id.get(expose.get("exposeId"))
        if found is None:
            continue
        for index, rule in enumerate(_masking_rule_list(expose)):
            if not isinstance(rule, dict) or rule.get("strategy") != "permute":
                continue
            column = rule.get("column")
            if not isinstance(column, str):
                continue
            try:
                count = len(declared_levels(found, column))
            except Exception:  # noqa: BLE001 - the landing reports what it cannot read
                continue
            if count < 3:
                notes.append(
                    f"exposes[{expose.get('exposeId')}].{_distortions_at(expose)}: permute on "
                    f"column {column} has fewer than three declared levels, so a landing "
                    "refuses it: a permutation of two levels has one form that moves both, "
                    "known without the secret"
                )
                at[notes[-1]] = _mask_pointer(contract, expose, index)
    if notes:
        _add_findings(
            validation_result,
            contract,
            "contract_privacy",
            [],
            [],
            notes,
            anchor="exposes",
            fix="Declare at least three levels for the column, or use another strategy for it.",
            at=at,
        )


_DISTORTIONS = ("scale", "shift", "permute")
#: The strategies whose salt or key a rule names with ``saltEnv`` or ``keyEnv``: a name outside the
#: ``FLUID_PII_`` namespace is refused by the build whatever the contract's version, so validate
#: reads these rules too (the 0.7.6 schema still takes any upper-case name).
_STRING_SECRET_STRATEGIES = ("hash", "tokenize", "encrypt")


def _dict_exposes(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The contract's exposes that are mappings; a malformed ``exposes`` is a schema error
    reported elsewhere, never a traceback here."""
    exposes = contract.get("exposes")
    return [e for e in exposes if isinstance(e, dict)] if isinstance(exposes, list) else []


def _masking_rule_list(expose: Dict[str, Any]) -> List[Any]:
    """The expose's ``policy.privacy.masking`` list, or ``[]`` when any level is not the shape
    the schema asks for."""
    policy = expose.get("policy")
    privacy = policy.get("privacy") if isinstance(policy, dict) else None
    rules = privacy.get("masking") if isinstance(privacy, dict) else None
    return rules if isinstance(rules, list) else []


def _mask_pointer(contract: Mapping[str, Any], expose: Dict[str, Any], index: int) -> str:
    """The JSON Pointer of the mask at ``index`` of ``expose``, which the message names by its
    column alone. Before FLUID 0.8 none: the place of the message stays as it was."""
    from fluid_build._schema_versions import from_08_on
    from fluid_build._validation_issues import json_pointer

    if not from_08_on(contract.get("fluidVersion")):
        return ""
    position = next(i for i, each in enumerate(contract["exposes"]) if each is expose)
    return json_pointer(["exposes", position, "policy", "privacy", "masking", index])


def _distortions_at(expose: Dict[str, Any]) -> str:
    """Where the author of ``expose`` wrote its distorting masks: in the list of the core, or from
    FLUID 0.8 on in the one of Forge's extension."""
    if not expose.get("extensions"):
        return "policy.privacy.masking"  # without the import: this is on the path of every run
    from fluid_build.build_runners._masking import rules_place

    rules = enumerate(_masking_rule_list(expose))
    ours = (i for i, r in rules if isinstance(r, dict) and r.get("strategy") in _DISTORTIONS)
    return rules_place(expose, next(ours, 0))


def _secret_name_only(rule: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``rule`` cut to its column, strategy and the one param that names its salt or key, or
    ``None`` when it names none (the default name is always in the namespace)."""
    params = rule.get("params")
    if not isinstance(params, dict):
        return None
    field = "saltEnv" if rule.get("strategy") == "hash" else "keyEnv"
    if field not in params:
        return None
    return {
        "column": rule.get("column"),
        "strategy": rule["strategy"],
        "params": {field: params[field]},
    }


def _distortion_rule_check(validation_result: ValidationResult, contract: Dict[str, Any]) -> None:
    """An error for each ``scale``, ``shift``, ``permute``, ``hash``, ``tokenize`` or ``encrypt``
    rule a landing would refuse as written: a band that narrows the default one, a bound out of
    range, a secret named wrongly (outside ``FLUID_DISTORTION_`` or ``FLUID_PII_``). Each rule is
    read by the parser the landing uses, one at a time."""
    from fluid_build.build_runners._masking import (
        MaskingPolicyError,
        masking_rules,
        rules_place,
    )

    errors: List[str] = []
    at: Dict[str, str] = {}
    for expose in _dict_exposes(contract):
        for index, rule in enumerate(_masking_rule_list(expose)):
            if not isinstance(rule, dict) or rule.get("strategy") not in (
                *_DISTORTIONS,
                *_STRING_SECRET_STRATEGIES,
            ):
                continue
            if rule.get("strategy") in _STRING_SECRET_STRATEGIES:
                # Only the secret's name: the landing refuses other params of these rules too,
                # but a contract written for an older version may carry some, and this check is
                # about which variable a contract may name.
                rule = _secret_name_only(rule)
                if rule is None:
                    continue
            single = {**expose, "policy": {"privacy": {"masking": [rule]}}, "extensions": {}}
            try:
                masking_rules(single)
            except MaskingPolicyError as exc:
                place = rules_place(expose, index)  # of the rule in the contract, not in ``single``
                errors.append(str(exc).replace("policy.privacy.masking", place, 1))
                at[errors[-1]] = _mask_pointer(contract, expose, index)
    if errors:
        _add_findings(
            validation_result,
            contract,
            "contract_privacy",
            errors,
            [],
            [],
            anchor="exposes",
            fix="Change the rule's params to what the message names (the band, a bound, the "
            "family or the secret source).",
            at=at,
        )


def _perturbation_twin_check(validation_result: ValidationResult, contract: Dict[str, Any]) -> None:
    """Errors for an opt in to ``sensitiveSums: perturb`` that a run would refuse, and for twins.

    If an expose opts in, or holds a ``perturbation`` block without the opt in (which a run
    refuses), each refusal the profile makes from the contract alone is reported:
    no ``contributorKey``, a ``groupBy`` that names no declared scalar column, a sensitive column
    that a scale, shift or permute rule also moves, a sensitive number whose type states no scale
    (or one above the most or the precision), an invalid ``basePercent`` or secret source. An
    expose that cannot be read as an opt in is named, not skipped. The rule is then held column
    by column: for each sensitive number column it perturbs, every other expose over the same
    binding that declares that column must opt in with the same treatment of it (grouping,
    contributor key, secret, base share, the column's scale and the sensitive columns that are
    not numbers), or it would write the exact sum beside the perturbed one, from whichever run
    or extract. An expose that does not declare the column is not held to it. A message names
    the exposes and the column, no value and no place. Nothing is read, no secret is looked up,
    and the profiler is imported only when an expose opts in.
    """
    from fluid_build._privacy_opt_in import any_perturbation_setting

    if not any_perturbation_setting(contract):
        return
    from fluid_build.profiler import perturbed

    messages = [message for _, message in perturbed.contract_refusals(contract)]
    try:
        perturbed.check_contract(contract)
    except perturbed.PerturbationRefused as exc:
        messages.append(str(exc))
    if messages:
        _add_findings(
            validation_result,
            contract,
            "contract_privacy",
            list(dict.fromkeys(messages)),
            [],
            [],
            anchor="exposes",
            fix="Change the setting the message names (contributorKey, groupBy, basePercent, "
            "the secret source, or the column's type and scale), or give every expose over the "
            "same binding that declares the column the same treatment.",
        )


def _privacy_tie_notes(contract: Dict[str, Any]) -> List[str]:
    """One line for each column the block withholds because the contract ties it to a listed one.

    Read from the contract alone (:mod:`fluid_build.forge_datamodel.privacy_ties`), with no
    profiler import.
    """
    from fluid_build.forge_datamodel.privacy_policy import (
        TIED_REASON_PREFIX,
        PolicyBroken,
        read_policy,
    )
    from fluid_build.forge_datamodel.privacy_ties import withheld_reasons

    try:
        policy = read_policy(contract)
    except PolicyBroken:
        return []
    return [
        f"privacy: {expose_id}.{column} is withheld from an output-checked profile too: {why}"
        for (expose_id, column), why in sorted(withheld_reasons(policy, contract).items())
        if why.startswith(TIED_REASON_PREFIX)
    ]


def _composition_check(
    validation_result: ValidationResult, contract: Dict[str, Any], args: Any, logger: Any
) -> None:
    """The ``consumes[]`` composition rules, into the result.

    Resolves each upstream's productType by walking the workspace and rejects
    SDP-with-upstreams plus any other axiom violation: an error when both this
    product's type and the upstream's are known. An ADP or CDP whose upstream
    the workspace cannot resolve is logged under --verbose only: operators
    legitimately consume across workspaces and catalogs that are not on the
    local filesystem, so a warning would trip ``--strict`` in CI for every
    reference-only contract. An SDP accepts no upstream of any type, so for an
    SDP an unresolved upstream breaks the rule all the same: a warning.
    """
    try:
        from fluid_build.forge.product_types import validate_composition_for_contract
        from fluid_build.iac.source import checked_alone

        contract_path = getattr(args, "contract", None)
        composition_violations = validate_composition_for_contract(
            contract,
            contract_path=Path(contract_path) if contract_path else None,
            scan=not checked_alone(),
        )
        for v in composition_violations:
            msg = f"composition rule: {v.reason} (upstream={v.upstream_id!r})"
            pointer = _consume_pointer(contract, v.upstream_id)
            if v.upstream_type is not None:
                validation_result.add_error(
                    msg, event="contract_composition_violation", pointer=pointer
                )
            elif v.target_type == "SDP":
                what, fix = _sdp_consumes_message(pointer, v.upstream_id)
                validation_result.add_warning(
                    f"{what} {fix}",
                    event="contract_sdp_consumes_products",
                    pointer=pointer,
                    fix=fix,
                )
            elif args.verbose:
                info(logger, msg)
    except Exception as exc:  # noqa: BLE001 - reported, never skipped
        _add_stopped_check(
            validation_result,
            contract,
            exc,
            "composition rule check",
            "whether this product may consume the products it names",
            anchor="consumes",
        )


#: The platforms whose ``fluid test`` runs a ``contract.quality[]`` expression, by name.
_QUALITY_RUNS_ON = {"local": "local DuckDB", "gcp": "BigQuery", "databricks": "Databricks"}


def _quality_run_check(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """Where each ``exposes[].contract.quality[]`` rule runs, one note per rule.

    ``fluid test`` runs the expression on local DuckDB, BigQuery and Databricks, behind a guard
    that accepts one condition over the expose's columns with built-in functions only. On any
    other platform it reports the rule as not executed at its severity, so a rule that can never
    run there is a warning when its severity is error and a note otherwise, as for every rule that
    cannot run. A warning fails only under --strict. A rule of a contract of 0.8.0 is reported as
    not checked there, and is a note.
    """
    from fluid_build._validation_issues import json_pointer

    exposes = contract.get("exposes")
    for i, expose in enumerate(exposes if isinstance(exposes, list) else []):
        contract_block = expose.get("contract") if isinstance(expose, Mapping) else None
        entries = contract_block.get("quality") if isinstance(contract_block, Mapping) else None
        if not isinstance(entries, list):
            continue
        binding = expose.get("binding")
        platform = str(binding.get("platform") or "") if isinstance(binding, Mapping) else ""
        runs_on = _QUALITY_RUNS_ON.get(platform)
        # From 0.8.0 a rule that cannot be checked stops no run: a note, whatever its severity.
        of_0_8 = from_08_on(contract.get("fluidVersion"))
        for j, entry in enumerate(entries):
            entry = entry if isinstance(entry, Mapping) else {}
            rule = entry.get("rule") if isinstance(entry.get("rule"), str) else f"quality[{j}]"
            pointer = json_pointer(["exposes", i, "contract", "quality", j])
            if runs_on is not None:
                validation_result.add_note(
                    f"exposes[{i}].contract.quality[{j}] ({rule}): `fluid test` runs this "
                    f"expression on {runs_on}, as one condition over this expose's columns "
                    "with built-in functions only; a NULL result fails the rule.",
                    event="contract_quality_expression",
                    pointer=pointer,
                )
                continue
            where = platform or "a platform with no live check"
            add = (
                validation_result.add_warning
                if entry.get("severity") == "error" and not of_0_8
                else validation_result.add_note
            )
            said = "not checked" if of_0_8 else "not executed at its severity"
            add(
                f"exposes[{i}].contract.quality[{j}] ({rule}): `fluid test` never runs this "
                f"expression on {where}; it reports the rule as {said}.",
                event="contract_quality_expression",
                pointer=pointer,
                fix="Run the contract on local DuckDB, BigQuery or Databricks, or state the "
                "check as a rule the platform's own tooling runs.",
            )


def _unchecked_gate_notes(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """One note per ``properties.quality.gates[]`` entry that a DuckDB build does not check."""
    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        if not isinstance(build, Mapping) or build.get("pattern") != "acquisition":
            continue
        if str(build.get("engine") or "").strip().lower() != "duckdb":
            continue
        properties = build.get("properties")
        quality = properties.get("quality") if isinstance(properties, Mapping) else None
        gates = quality.get("gates") if isinstance(quality, Mapping) else None
        if not isinstance(gates, list) or not all(isinstance(g, Mapping) for g in gates):
            continue
        from fluid_build._validation_issues import json_pointer
        from fluid_build.build_runners.duckdb.runner import unchecked_gates

        for name in unchecked_gates(gates):
            validation_result.add_note(
                f"builds[{index}] ({build.get('id')}): quality.{name}: a DuckDB build does "
                "not check this gate.",
                event="contract_quality_gate_unchecked",
                pointer=json_pointer(["builds", index, "properties", "quality", "gates"]),
            )


def _reader_option_warnings(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """One warning per acquisition build that names ``source.reader.options`` no read gets, as the
    run says it. A source module of the project (``dlt.source_module``) reads the contract itself.
    """
    from fluid_build._schema_versions import from_08_on
    from fluid_build._validation_issues import json_pointer
    from fluid_build.api.source import SourceSpec
    from fluid_build.build_runners._source_format import OPTIONS_WAY_OUT, options_not_read

    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        if not isinstance(build, Mapping) or build.get("pattern") != "acquisition":
            continue
        engine = str(build.get("engine") or "").strip().lower()
        properties = build.get("properties")
        if engine not in ("duckdb", "dlt") or not isinstance(properties, Mapping):
            continue
        dlt = properties.get("dlt")
        if engine == "dlt" and isinstance(dlt, Mapping) and dlt.get("source_module"):
            continue
        try:
            source = SourceSpec.from_dict(dict(properties["source"]))
            newer = from_08_on(contract.get("fluidVersion"))
            names, why = options_not_read(source, engine, newer)
        except Exception:  # noqa: BLE001 - the schema check says what is wrong with the source
            continue
        if names:
            validation_result.add_warning(
                f"builds[{index}] ({build.get('id')}): source.reader.options {', '.join(names)}: "
                f"not read. {why}",
                event="contract_reader_option_not_read",
                pointer=json_pointer(
                    ["builds", index, "properties", "source", "reader", "options"]
                ),
                fix=OPTIONS_WAY_OUT,
            )


def _reference_check(
    validation_result: ValidationResult, contract: Dict[str, Any], args: Any, logger: Any
) -> None:
    """Each ``labels.references`` a ``valid_values`` rule checks that ``fluid test`` could not
    resolve in this workspace, as a warning.

    ``<product id>.<column>`` names the product's one expose with the column that a local check
    can open, and ``<product id>.<expose id>.<column>`` names the expose; a reference whose
    upstream is declared twice, has no such expose, has two it cannot tell apart, or has none
    it can open reads "not executed" in ``fluid test``. This reads the workspace as ``fluid test``
    does (``fluid.workspace.yaml`` and ``FLUID_UPSTREAM_CONTRACTS``) and looks at no data and no
    file. Quiet without a workspace: validating one contract alone is legitimate, and a
    reference to a product in another repository is not an error. A product outside the
    contract's scope (itself, its ``consumes[]`` and the operator's
    ``FLUID_QUALITY_REFERENCE_ALLOWLIST``), which ``fluid test`` refuses, warns with or without a
    workspace, on the local and the Databricks platform. A warning fails only under --strict.
    """
    try:
        from fluid_build._validation_issues import json_pointer
        from fluid_build.build_runners._reference_files import open_workspace
        from fluid_build.providers.quality_engine import expose_columns, rule_references
        from fluid_build.util.column_reference import ReferenceScope, split_reference

        contract_path = getattr(args, "contract", None)
        if not contract_path or not isinstance(contract.get("exposes"), list):
            return
        workspace = open_workspace(Path(contract_path).resolve().parent)
        scope = ReferenceScope.of(contract)
        for i, expose in enumerate(contract["exposes"]):
            if not isinstance(expose, Mapping):
                continue
            binding = expose.get("binding")
            platform = str(binding.get("platform") or "") if isinstance(binding, Mapping) else ""
            if platform not in ("", "local", "databricks"):
                continue  # no other platform reads another product's table for a rule
            contract_block = expose.get("contract")
            rules = (
                contract_block.get("dq", {}).get("rules")
                if isinstance(contract_block, Mapping)
                and isinstance(contract_block.get("dq"), Mapping)
                else None
            )
            columns = expose_columns(expose)
            version = contract.get("fluidVersion")
            declared = rules if isinstance(rules, list) else []
            wanted = set(rule_references(declared, columns, version))
            for k, column in enumerate(columns):
                labels = column.get("labels")
                text = labels.get("references") if isinstance(labels, Mapping) else None
                parsed = split_reference(text)
                if parsed is None or parsed not in wanted:
                    continue
                pointer = json_pointer(
                    ["exposes", i, "contract", "schema", k, "labels", "references"]
                )
                why, missing = _reference_refused(
                    scope, platform, parsed, workspace, getattr(args, "env", None)
                )
                where = f"exposes[{i}] column {column.get('name')!r}: the reference {text!r}"
                _warn_reference(validation_result, where, pointer, why, missing)
    except Exception as exc:  # noqa: BLE001 - the contract is validated without this check
        if getattr(args, "verbose", False):
            info(logger, f"Reference check skipped: {type(exc).__name__}")


#: ``(what it says, event, fix)`` for a reference ``fluid test`` cannot resolve, and for one
#: outside the contract's scope.
_REFERENCE_WARNINGS = {
    "missing": (
        "cannot be resolved in this workspace",
        "contract_reference_unresolved",
        (
            "Name the expose the column is in, as <product id>.<expose id>.<column>, or correct "
            "the product id and column; keep the upstream contract under the workspace root."
        ),
    ),
    "scope": (
        "reads a product outside this contract's scope",
        "contract_reference_outside_scope",
        "List the product in consumes[], or name it in FLUID_QUALITY_REFERENCE_ALLOWLIST.",
    ),
}


def _warn_reference(
    validation_result: ValidationResult,
    where: str,
    pointer: str,
    why: Optional[str],
    missing: Optional[str],
) -> None:
    """The warning for one reference: unresolved first, else outside the scope, else none."""
    reason, kind = (missing, "missing") if missing is not None else (why, "scope")
    if reason is None:
        return
    says, event, fix = _REFERENCE_WARNINGS[kind]
    validation_result.add_warning(
        f"{where} {says}, so `fluid test` reports its rule as not executed: {reason}",
        event=event,
        pointer=pointer,
        fix=fix,
    )


def _reference_refused(
    scope: Any, platform: str, parsed: Tuple[str, str], workspace: Any, env: Any
) -> Tuple[Optional[str], Optional[str]]:
    """``(why the scope refuses it, why the workspace cannot resolve it)`` for one reference.

    As ``fluid test`` reads it: Databricks takes the whole head as the product id, and the local
    provider refuses a head that cannot name a product in scope, then checks the product the
    workspace chose. Without a workspace, a head in scope is not looked up.
    """
    from fluid_build.build_runners._reference_files import choose_expose

    head, column = parsed
    if platform == "databricks" or not scope.may_name(head):
        return scope.refusal(head), None
    if not workspace.roots:
        return None, None
    try:
        chosen = choose_expose(workspace, head, column, env=env)
    except LookupError as exc:
        return None, str(exc)
    return scope.refusal(chosen.product_id), None


def _note_that_no_command_acts(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """A note, never a warning, for a contract this report reads and no command acts on: one of
    a version whose schema was downloaded, say. From 0.8 on a required extension is an error of
    the report, one at each entry, as a name nobody knows is."""
    unknown = why_not_act(contract)
    # These are errors of this report already.
    said = ("contract_preview_replaced", "contract_tool_part_not_read", _column_type_gate.EVENT)
    if unknown is None or unknown[0] in said:
        return
    event, reason = unknown
    if not from_08_on(contract.get("fluidVersion")):
        validation_result.add_note(
            f"{reason} This is a report on it: no command of this data-product-forge will "
            "act on it.",
            event="contract_not_acted_on",
            pointer="/fluidVersion",
        )
    # A version nobody knows is the schema's error: from 0.8 on no schema is downloaded.
    elif event == "contract_required_extension_unknown":
        from fluid_build._forge_extensions import names

        required = contract.get("requiredExtensions")
        several = isinstance(required, list)
        for pointer in (
            [
                f"/requiredExtensions/{n}"
                for n, name in enumerate(required)
                if not (isinstance(name, str) and name in names())
            ]
            if several
            else ["/requiredExtensions"]
        ):
            validation_result.add_error(
                f"{reason} Upgrade data-product-forge.", event=event, pointer=pointer
            )


def _refuse_advised_tool_part(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """The tool parts the check of a contract accepts (``_tool_parts.advised``): this report
    refuses each, as every command that acts does."""
    for path, name in _tool_parts.tool_parts(contract):
        if _tool_parts.advised(path):
            validation_result.add_error(
                _tool_parts.message(contract, path, name),
                event="contract_tool_part_not_read",
                pointer=_tool_parts.pointer(path),
            )


def _old_form_check(
    validation_result: ValidationResult,
    contract: Mapping[str, Any],
    target_version: Optional[SchemaVersion],
) -> None:
    """The warnings of :mod:`fluid_build.cli._validate_old_forms`. Nothing below 0.7.7."""
    from fluid_build.cli._validate_old_forms import old_forms
    from fluid_build.schema_manager import SchemaVersion as Version

    if target_version is None or target_version < Version.parse("0.7.7"):
        return

    for message, pointer, fix in old_forms(contract):
        validation_result.add_warning(message, event="contract_old_form", pointer=pointer, fix=fix)


def _data_rules_check(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """The data-rules lint (:mod:`fluid_build.data_rules`): errors, warnings and notes.

    Invariants, identifier formats, placeholders and shared attributes, with their
    FLUID SQL/1 texts parsed and type-checked against the exposes they are written
    for. Nothing below 0.7.7, where the schema refuses the fields. Fails closed: a
    crash is an error, so a contract is never passed with the check switched off.
    """

    def produce() -> Sequence[Any]:
        from fluid_build._forge_extensions import ExtensionNotRead
        from fluid_build.data_rules import lint_contract
        from fluid_build.data_rules._lint import lint

        try:
            return lint_contract(contract)
        except ExtensionNotRead:  # an error of its own already; what the core has is checked
            return lint(contract)

    _report_findings(
        validation_result,
        "Data-rules",
        "invariants, identifier formats, placeholders and shared attributes",
        produce,
    )


def _data_profile_check(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """The data profile lint (:mod:`fluid_build.data_profile`): each ``kind: data_profile``
    expose's ``profile`` block against its source's schema and access rules, and the
    combinations ``RFC-data-profile-port.md`` refuses. Nothing below 0.7.7. Fails closed."""

    def produce() -> Sequence[Any]:
        from fluid_build.data_profile import lint_contract

        return lint_contract(contract)

    _report_findings(validation_result, "Data profile", "data_profile declarations", produce)


def _report_findings(
    validation_result: ValidationResult,
    name: str,
    unchecked: str,
    produce: Callable[[], Sequence[Any]],
) -> None:
    """Add what *produce* finds as errors, warnings and notes, as each severity says.

    Fails closed: a crash is an error saying what was NOT checked, never a pass.
    """
    try:
        findings = produce()
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        validation_result.add_error(
            f"{name} check could not run ({type(exc).__name__}: {exc}); the contract's "
            f"{unchecked} were NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    for finding in findings:
        add = {
            "error": validation_result.add_error,
            "warning": validation_result.add_warning,
        }.get(finding.severity, validation_result.add_note)
        add(
            finding.display,
            event=getattr(finding, "event", None) or "contract_data_rules",
            pointer=finding.pointer,
            fix=finding.fix or None,
        )


def _consumer_check(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """What the contract's consumers (0.7.7) are, and are not, served.

    Each ``consumers[]`` entry that repeats an earlier entry's name, each ``exposeIds`` entry
    that names no expose, each that an external consumer names of a restricted expose or one that
    holds a restricted column (no tier of it leaves the organisation), each external consumer
    without ``exposeIds`` beside such an expose, and each expose that offers a distorted tier but holds a sensitive column no
    distortion rule moves in every row. The last runs for any contract that offers a distorted
    tier, whether or not it lists consumers. Errors and warnings print as the data-rules lint's
    do. Nothing below 0.7.7. Fails closed: a crash is an error.
    """
    _report_findings(
        validation_result,
        "Consumer",
        "consumers",
        lambda: _consumer_findings(contract),
    )


def _consumer_findings(contract: Mapping[str, Any]) -> List[Any]:
    """The findings of :func:`_consumer_check`, in contract order; none below 0.7.7."""
    from fluid_build.data_rules import Finding as finding
    from fluid_build.data_rules import rules_apply

    if not rules_apply(contract):
        return []
    from fluid_build.profiler import confidentiality, distorted

    found = contract.get("consumers")
    listed: List[Any] = found if isinstance(found, list) else []
    exposes = contract.get("exposes")
    ids = list(
        dict.fromkeys(
            each["exposeId"]
            for each in (exposes if isinstance(exposes, list) else ())
            if isinstance(each, Mapping)
            and isinstance(each.get("exposeId"), str)
            and each["exposeId"]
        )
    )
    if not listed and not any(distorted.offers_distortion(contract, each) for each in ids):
        return []  # nothing to check
    try:
        _, classes = confidentiality.table_classifications(contract, ids)
    except confidentiality.ConfidentialityError:
        classes = {}  # the schema names a classification that is not one
    classes = _restricted_by_peak(contract, ids, classes)
    out: List[Any] = []
    _consumer_entries(listed, ids, classes, finding, out)
    _unmoved_sensitive(contract, listed, ids, classes, finding, out)
    _label_below_source(contract, listed, finding, out)
    return out


def _label_below_source(
    contract: Mapping[str, Any], listed: List[Any], finding: Any, out: List[Any]
) -> None:
    """A warning for each column whose stated sensitivity sits below the level of a sensitive
    column it derives from. Clearance takes a stated label as written, so the column is served at
    its label; the warning names where the label is lower than its source. Drawn only when a
    consumer states an audience or a clearance, since nothing else reads the label."""
    from fluid_build.policy import clearance

    if not any(
        isinstance(each, Mapping) and ("audience" in each or "clearance" in each) for each in listed
    ):
        return
    try:
        below = clearance.understated(contract)
    except clearance.ClearanceError:
        return  # the runtime refuses a contract whose levels cannot be read, as a whole
    exposes = contract.get("exposes")
    for each in below:
        position = next(
            n
            for n, item in enumerate(exposes if isinstance(exposes, list) else ())
            if isinstance(item, Mapping) and item.get("exposeId") == each.expose_id
        )
        if clearance.states_level(each.label):
            message = (
                f"column {each.column!r} states sensitivity {each.label!r}, below {each.level}, "
                "the level of a sensitive column it derives from: a stated level is taken as "
                f"written, so it is served as {each.label}"
            )
        else:
            message = (
                f"column {each.column!r} states sensitivity {each.label!r}, which states no "
                f"level, and it derives from a sensitive column of level {each.level}: it is "
                f"served as {each.level}"
            )
        out.append(
            finding(
                "warning",
                f"exposes[{each.expose_id}]",
                (
                    "exposes",
                    position,
                    "contract",
                    "schema",
                    *_column_path(exposes, position, each.column),
                ),
                message,
                f"raise its sensitivity to {each.level}, or leave it unstated",
            )
        )


def _column_path(exposes: Any, position: int, column: str) -> Tuple[Any, ...]:
    """``(index, "sensitivity")`` of the column in the expose's schema, ``()`` when not found."""
    import unicodedata

    declared = exposes[position].get("contract") if isinstance(exposes[position], Mapping) else None
    schema = declared.get("schema") if isinstance(declared, Mapping) else None
    for index, entry in enumerate(schema if isinstance(schema, list) else ()):
        if (
            isinstance(entry, Mapping)
            and isinstance(entry.get("name"), str)
            and unicodedata.normalize("NFC", entry["name"]) == unicodedata.normalize("NFC", column)
        ):
            return (index, "sensitivity")
    return ()


def _restricted_by_peak(
    contract: Mapping[str, Any], ids: List[str], classes: Mapping[str, str]
) -> Dict[str, str]:
    """*classes* with each table the runtime serves no tier of to an external consumer, one whose
    peak is restricted (the peak :func:`fluid_build.policy.clearance.peaks` reads, as
    :func:`~fluid_build.policy.clearance.decide` does), taken as restricted. When the peaks
    cannot be read, a table with a restricted column of its own is still taken as restricted:
    the runtime refuses such a contract, and the check keeps what it can read."""
    from fluid_build.policy import clearance

    try:
        peaks = clearance.peaks(contract, ids)
    except clearance.ClearanceError:
        from fluid_build.profiler import confidentiality

        try:
            peaks = {
                each: (
                    "restricted"
                    if "restricted" in confidentiality.column_sensitivities(contract, each).values()
                    else level
                )
                for each, level in classes.items()
            }
        except confidentiality.ConfidentialityError:
            return {}  # the schema names a sensitivity that is not one
    return {
        each: "restricted" if peaks.get(each) == "restricted" else level
        for each, level in classes.items()
    }


def _consumer_entries(
    listed: List[Any],
    ids: List[str],
    classes: Mapping[str, str],
    finding: Any,
    out: List[Any],
) -> None:
    seen: set[str] = set()
    for index, raw in enumerate(listed):
        entry = raw if isinstance(raw, Mapping) else {}
        name = entry.get("name")
        if not isinstance(name, str):
            continue
        label = f"consumers[{name}]"
        if name in seen:
            out.append(
                finding(
                    "error",
                    label,
                    ("consumers", index, "name"),
                    f"more than one consumer is named {name!r}: which entry a run means "
                    "cannot be told, so it is refused",
                    "give each consumer its own name",
                )
            )
        seen.add(name)
        audience = entry.get("audience")
        external = isinstance(audience, str) and audience.lower() == "external"
        if external and "exposeIds" not in entry:
            out.extend(_external_without_ids(label, index, classes, finding))
        listed_ids = entry.get("exposeIds")
        for position, expose_id in enumerate(listed_ids if isinstance(listed_ids, list) else ()):
            if isinstance(expose_id, str):
                out.extend(
                    _expose_id_findings(
                        label,
                        ("consumers", index, "exposeIds", position),
                        expose_id,
                        (expose_id in ids, external and classes.get(expose_id) == "restricted"),
                        finding,
                    )
                )


def _external_without_ids(
    label: str, index: int, classes: Mapping[str, str], finding: Any
) -> List[Any]:
    shut = sorted(each for each, level in classes.items() if level == "restricted")
    if not shut:
        return []
    return [
        finding(
            "warning",
            label,
            ("consumers", index, "audience"),
            "the consumer is external and lists no exposeIds, and the contract "
            f"holds restricted exposes ({', '.join(shut)}): no tier of them leaves "
            "the organisation, so it is never served them",
            "list the exposeIds it reads",
        )
    ]


def _expose_id_findings(
    label: str, path: Tuple[Any, ...], expose_id: str, state: Tuple[bool, bool], finding: Any
) -> List[Any]:
    """The finding for one ``exposeIds`` entry: *state* is (the contract holds the expose, the
    consumer is external and the expose is restricted)."""
    held, shut = state
    if not held:
        return [
            finding(
                "error",
                label,
                path,
                f"exposeIds names {expose_id!r}, which is no expose of the contract",
                "name an exposeId the contract declares",
            )
        ]
    if shut:
        return [
            finding(
                "error",
                label,
                path,
                f"the consumer is external and names exposes[{expose_id}], which is "
                "restricted: no tier of it leaves the organisation",
                "take it out of exposeIds, or make the consumer internal",
            )
        ]
    return []


def _coarse_serves(contract: Mapping[str, Any], name: str, expose_id: str) -> bool:
    """Whether the consumer's clearance allows the expose at the coarse tier."""
    from fluid_build.policy import clearance

    try:
        who = clearance.consumer(contract, name)
        return clearance.decide(contract, who, [expose_id], ("coarse",)).allowed
    except clearance.ClearanceError:
        return False


def _unmoved_what(
    reached: Any, expose_id: str, unmoved: List[str], lowers: bool, nfc: Callable[[str], str]
) -> str:
    """What an expose with sensitive columns no distortion rule moves in every row holds."""
    if reached.plan_failed:
        return (
            "has no distorted tier, because the distortion plan cannot be built from its "
            "masking rules"
        )
    why = list(
        dict.fromkeys(
            reason
            for name in unmoved
            for reason in (
                (
                    reached.why_partial(expose_id, name)
                    if nfc(name) in reached.partial.get(expose_id, ())
                    else reached.why_unstated(expose_id, name)
                ),
            )
            if reason
        )
    )
    if lowers:
        head = (
            f"holds sensitive columns no distortion rule moves ({', '.join(unmoved)}), "
            "so a distorted tier of it does not lower its peak"
        )
    else:
        head = (
            "holds sensitive columns no distortion rule moves in every row "
            f"({', '.join(unmoved)}), so they keep a distorted tier from serving an "
            "external consumer"
        )
    return head + "".join(f"; {each}" for each in why)


def _unmoved_sensitive(
    contract: Mapping[str, Any],
    listed: List[Any],
    ids: List[str],
    classes: Mapping[str, str],
    finding: Any,
    out: List[Any],
) -> None:
    """Each expose that offers a distorted tier (a ``scale``, ``shift`` or ``permute`` masking
    rule on it) and holds a sensitive column the rules do not all move in every row, whatever
    its class. A warning for the expose, and one for each external consumer it is in scope of,
    which is refused a distorted tier of it (and, but for a restricted expose, served the
    coarse tier)."""
    import unicodedata

    from fluid_build.profiler import confidentiality, distorted

    def nfc(text: str) -> str:
        return unicodedata.normalize("NFC", text)

    every = [expose_id for expose_id in classes if expose_id in ids]
    if not any(distorted.offers_distortion(contract, each) for each in every):
        return
    reached = distorted.reach(contract, every)
    # an expose with no rule of its own is checked too when the distortion reaches it: a column
    # it derives from a moved one is moved in some rows only, or cannot be stated
    opted = [
        expose_id
        for expose_id in every
        if distorted.offers_distortion(contract, expose_id)
        or reached.partial.get(expose_id)
        or (reached.unstated or {}).get(expose_id)
    ]
    try:
        sensitive = confidentiality.sensitive_columns(contract, opted)
    except confidentiality.ConfidentialityError:
        return
    entries = [each if isinstance(each, Mapping) else {} for each in listed]
    for expose_id in (each for each in opted if sensitive.get(each)):
        unmoved = sorted(
            name
            for name in sensitive.get(expose_id, ())
            if nfc(name) not in reached.moved.get(expose_id, ())
        )
        if not unmoved:
            continue
        what = _unmoved_what(
            reached,
            expose_id,
            unmoved,
            classes.get(expose_id) in ("confidential", "restricted"),
            nfc,
        )
        out.extend(_unmoved_findings(contract, entries, expose_id, what, classes, finding))


def _unmoved_findings(
    contract: Mapping[str, Any],
    entries: List[Mapping[str, Any]],
    expose_id: str,
    what: str,
    classes: Mapping[str, str],
    finding: Any,
) -> List[Any]:
    """A warning for each external consumer the expose is in scope of (none for a restricted
    expose, which no tier of leaves the organisation), else one for the expose."""
    externals = [
        (index, entry)
        for index, entry in enumerate(entries)
        if classes.get(expose_id) != "restricted"
        and isinstance(entry.get("name"), str)
        and isinstance(entry.get("audience"), str)
        and entry["audience"].lower() == "external"
        and (not isinstance(entry.get("exposeIds"), list) or expose_id in entry["exposeIds"])
    ]
    found: List[Any] = []
    for index, entry in externals:
        coarse = _coarse_serves(contract, entry["name"], expose_id)
        found.append(
            finding(
                "warning",
                f"consumers[{entry['name']}]",
                ("consumers", index, "audience"),
                f"the consumer {entry['name']!r} is external and exposes[{expose_id}] "
                f"{what}: a distorted tier is refused for this consumer, "
                + (
                    "and the coarse tier serves it"
                    if coarse
                    else "and no tier its clearance allows serves it"
                ),
                (
                    "rule every sensitive column, or serve the consumer at a coarse tier only"
                    if coarse
                    else "rule every sensitive column, or raise the consumer's clearance"
                ),
            )
        )
    if not externals:
        exposes = contract.get("exposes")
        position = next(
            (
                n
                for n, each in enumerate(exposes if isinstance(exposes, list) else ())
                if isinstance(each, Mapping) and each.get("exposeId") == expose_id
            ),
            0,
        )
        found.append(
            finding(
                "warning",
                f"exposes[{expose_id}]",
                ("exposes", position, "policy", "privacy", "masking"),
                f"it {what}",
                "add a rule for each unmoved column, or serve it at a coarse tier",
            )
        )
    return found


def _authoring_lint_check(
    validation_result: ValidationResult,
    contract: Mapping[str, Any],
    locate: Optional[Callable[..., Optional[str]]] = None,
) -> None:
    """The authoring lint (:mod:`fluid_build.cli._authoring_lint`), as warnings.

    What an unedited template or an agent's guess leaves in a contract:
    placeholder emails, starter-template values, TODO and ``<...>`` stand-ins,
    an SDP build that joins. Plain validate passes and ``--strict`` fails. A
    crash is reported, never swallowed.
    """
    try:
        from fluid_build.cli._authoring_lint import lint_contract

        for finding in lint_contract(contract, locate):
            validation_result.add_warning(
                finding.message, event=finding.event, pointer=finding.pointer, fix=finding.fix
            )
    except Exception as exc:  # noqa: BLE001 (reported, never swallowed)
        validation_result.add_warning(
            f"Authoring lint could not run ({type(exc).__name__}: {exc}); the contract "
            "was NOT checked for placeholder emails, template values or placeholders",
            event="contract_check_failed",
            pointer="",
        )


def _check_secret_refs(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """Record one error per secretRef the grammar or the operator's policy refuses.

    The policy covers the scheme, the locator prefix and every host each value
    would be sent to, so a contract ``fluid apply`` would refuse fails here
    instead. Nothing is fetched: validate lints references and never reads a
    value. Fails closed like the gates around it: a crash is an error.

    A schema error at the same pointer is dropped for the lint's: a 0.7.7
    ``$defs.secretRef`` only says that no scheme's pattern matched.
    """
    from fluid_build._validation_issues import path_pointer
    from fluid_build.secrets.contract import lint_secret_refs

    try:
        findings = lint_secret_refs(contract)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Secret reference check could not run ({type(exc).__name__}); "
            "the contract's secretRefs were NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    for finding in findings:
        pointer = path_pointer(finding.site.pointer, contract)
        if finding.error is not None:
            _drop_schema_errors_at(validation_result, pointer)
        for problem, add in (
            (finding.error, validation_result.add_error),
            (finding.warning, validation_result.add_warning),
            # a host only fluid apply renders: judged there, named here
            (finding.deferred, validation_result.add_warning),
        ):
            if problem is None:
                continue
            add(
                f"{finding.site.pointer}: {problem.what}. {problem.why} Fix: {problem.fix}",
                event="contract_secret_ref",
                pointer=pointer,
                fix=problem.fix,
            )


def _check_alerts(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """Record what the contract's ``alerts`` block gets wrong (``fluid_build.alerts``).

    The kinds a route names are loaded (a plugin's included); the org packs' default routes
    are :func:`_check_alert_defaults`'s, in the plugin phase. A schema error at a pointer this
    check reports is dropped for its message, which never quotes a value: the schema's own
    quotes it, and a webhook URL pasted into ``connection`` is a secret. Fails closed.
    """
    from fluid_build._validation_issues import message_pointer
    from fluid_build._written_places import pointer as written_pointer
    from fluid_build.alerts import contract_alert_findings

    try:
        errors, warnings = contract_alert_findings(contract)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Alert route check could not run ({type(exc).__name__}); the contract's alert "
            "routes were NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    for message in errors:
        at = written_pointer(message_pointer(message, contract), contract)
        _drop_schema_errors_under(validation_result, at)
    _add_findings(validation_result, contract, "contract_alerts", errors, warnings, anchor="alerts")


def _check_alert_plugins(
    contract: Mapping[str, Any], validation_result: ValidationResult, logger: logging.Logger
) -> None:
    """What needs the alert plugins: the routes whose kind a package ships
    (``fluid_build.alert_notifiers``) and the org packs' default routes this contract takes
    (``fluid_build.alert_defaults``), as its DAGs will get them. Run with the plugin
    validators. Fails closed."""
    from fluid_build import _written_places
    from fluid_build._validation_issues import message_pointer
    from fluid_build.alerts import plugin_alert_findings

    contract, since = _for_the_rules(contract, validation_result)  # this takes the written one
    try:
        errors, warnings = plugin_alert_findings(contract)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Alert plugin check could not run ({type(exc).__name__}); the plugin kinds and "
            "the org packs' default alert routes were NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    for message in errors:
        at = _written_places.pointer(message_pointer(message, contract), contract)
        _drop_schema_errors_under(validation_result, at)
    _add_findings(validation_result, contract, "contract_alert_plugins", errors, warnings)
    _written_places.as_the_author_wrote(validation_result, contract, since)


def _has_schema_errors(validation_result: ValidationResult) -> bool:
    """Whether JSON Schema found an error in the contract (``contract_schema_*``)."""
    return any(
        validation_result.issue_meta.get(message, ("", "", ""))[0].startswith("contract_schema_")
        for message in validation_result.errors
    )


def _drop_schema_errors_under(validation_result: ValidationResult, pointer: str) -> None:
    """Remove the JSON-Schema errors at ``pointer`` and below it: an alert check's message
    covers the field and its items (``/to`` and ``/to/0``) without quoting what was written."""
    if not pointer:
        return
    for message in list(validation_result.errors):
        event, at, _fix = validation_result.issue_meta.get(message, ("", "", ""))
        if event.startswith("contract_schema_") and (at == pointer or at.startswith(pointer + "/")):
            validation_result.errors.remove(message)
            validation_result.issue_meta.pop(message, None)


def _check_maintenance(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """Each ``exposes[].iceberg.maintenance`` against the contract and its backend's limits
    (``fluid_build/maintenance/spec.py``), and a warning for orphan files removed younger than
    three days from a table no forge build writes. Its plugin actions are the plugin phase's
    (:func:`_check_maintenance_plugins`). Fails closed."""
    from fluid_build.maintenance.spec import (
        declares_maintenance,
        maintenance_warnings,
        read_maintenance,
    )

    if not declares_maintenance(contract):
        return
    try:
        tables, errors = read_maintenance(contract)
        warnings = maintenance_warnings(tables)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Iceberg maintenance check could not run ({type(exc).__name__}); "
            "exposes[].iceberg.maintenance was NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    _add_findings(
        validation_result,
        contract,
        "contract_iceberg_maintenance",
        errors,
        warnings,
        anchor="exposes",
    )


def _check_location_dot_segments(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """Refuse a ``.`` or ``..`` segment in any ``exposes[].binding.location.path``: nothing
    resolves it where the table is kept, and a grant, a listing or a write that does reaches
    the neighbouring table. Fails closed."""
    from fluid_build.maintenance.spec import location_dot_segment_errors

    try:
        errors = location_dot_segment_errors(contract)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Table location check could not run ({type(exc).__name__}); "
            "exposes[].binding.location.path was NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    _add_findings(validation_result, contract, "contract_location_path", errors, anchor="exposes")


def _check_table_pools(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """``orchestration.airflow.poolPerOutputTable`` against the builds
    (``schedulers/airflow/fluid_apply.py``): off unless the contract sets it, and nothing is
    imported then. Fails closed."""
    orchestration = contract.get("orchestration")
    airflow = orchestration.get("airflow") if isinstance(orchestration, Mapping) else None
    if not isinstance(airflow, Mapping) or airflow.get("poolPerOutputTable") is None:
        return
    try:
        from fluid_build.schedulers.airflow.fluid_apply import table_pool_errors

        errors = table_pool_errors(dict(contract))
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Airflow table pool check could not run ({type(exc).__name__}); "
            "orchestration.airflow.poolPerOutputTable was NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    _add_findings(
        validation_result, contract, "contract_table_pools", errors, anchor="orchestration"
    )


def _check_orchestration_tasks(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """The work ``fluid generate schedule`` refuses to schedule, as a warning each: an
    ``orchestration.tasks`` entry the named scheduler cannot render, and each ``providerActions``
    entry of a contract whose ``orchestration`` section schedules nothing else. A contract with no
    section asks for no schedule, and ``fluid plan`` reads its ``providerActions``: no warning.

    The contract is valid and the refusal is the author's to settle. The scheduler
    is the contract's ``orchestration.engine``, or Airflow when none is named and a build is
    scheduled, as ``fluid generate schedule`` picks it; with neither there is no scheduler to
    ask, and an engine that is none is ``generate schedule``'s to report. Off when the contract
    declares neither, and nothing is imported then. Fails closed."""
    orchestration = contract.get("orchestration")
    tasks = orchestration.get("tasks") if isinstance(orchestration, Mapping) else None
    unscheduled = bool(orchestration) and bool(contract.get("providerActions"))
    engine = orchestration.get("engine") if isinstance(orchestration, Mapping) else None
    # Dagster and Prefect make nothing of a build, so a section with no tasks leaves it out.
    leaves_out = engine in ("dagster", "prefect") and bool(contract.get("builds"))
    if not tasks and not unscheduled and not leaves_out:
        return
    if engine is not None and not isinstance(engine, str):
        return  # the schema's finding; there is no scheduler to ask
    try:
        messages, actions = _schedule_refusals(dict(contract), engine, bool(tasks), unscheduled)
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        validation_result.add_error(
            f"Orchestration task check could not run ({type(exc).__name__}); "
            "orchestration.tasks was NOT checked for tasks the scheduler refuses to render",
            event="contract_check_failed",
            pointer="",
        )
        return
    _add_findings(
        validation_result,
        contract,
        "contract_unrendered_orchestration_task",
        warnings=messages,
        anchor="orchestration",
    )
    _add_findings(
        validation_result,
        contract,
        "contract_unscheduled_provider_action",
        warnings=actions,
        anchor="orchestration",
    )


def _schedule_refusals(
    contract: Dict[str, Any], engine: Optional[str], has_tasks: bool, unscheduled: bool
) -> Tuple[List[str], List[str]]:
    """What the scheduler ``generate schedule`` would pick refuses of ``contract``: its tasks and
    builds, and, with ``unscheduled``, the ``providerActions`` no schedule holds."""
    from fluid_build.cli._schedule_target import with_schedule_provider
    from fluid_build.schedulers import get_scheduler
    from fluid_build.schedulers.airflow.fluid_apply import DEFAULT_ENGINE, has_scheduled_builds
    from fluid_build.schedulers.synthesis import unscheduled_provider_actions

    name = (engine or "").strip()
    if not name and has_scheduled_builds(contract, maintenance=True):
        name = DEFAULT_ENGINE
    scheduler = get_scheduler(name) if name else None
    refused: List[str] = []
    if scheduler is not None:
        try:  # only tasks run on a cloud: without them there is none to read
            refused = scheduler.render_refusals(
                with_schedule_provider(contract, strict=False) if has_tasks else contract
            )
        except ValueError as exc:  # bound to two clouds: refused by name
            refused = [f"orchestration.tasks: {exc}"]
    # ``engine: none`` asks for no schedule.
    asks = unscheduled and name != "none"
    return refused, unscheduled_provider_actions(contract, name) if asks else []


def _check_maintenance_plugins(
    contract: Mapping[str, Any], validation_result: ValidationResult, logger: logging.Logger
) -> None:
    """The maintenance actions of backend-spark tables: each kind loaded by name
    (``fluid_build.maintenance_actions``), its ``check`` run and the statements it returns
    checked, as ``fluid plan`` compiles them into the job config. Run with the plugin
    validators. Fails closed."""
    from fluid_build import _written_places
    from fluid_build.maintenance.spec import declares_maintenance, read_maintenance

    contract, since = _for_the_rules(contract, validation_result)  # this takes the written one
    if not declares_maintenance(contract):
        return
    problems: List[str] = []
    try:
        from fluid_build.maintenance.job import action_statements
        from fluid_build.maintenance.plugins import MaintenanceActionError
        from fluid_build.spark.compiler import CATALOG

        tables, errors = read_maintenance(contract)
        for table in tables if not errors else []:
            if not table.actions:
                continue
            try:
                action_statements(table, f"{CATALOG}.{table.database}.{table.table}")
            except MaintenanceActionError as exc:
                problems.append(str(exc))
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Maintenance action check could not run ({type(exc).__name__}); the plugin "
            "actions of exposes[].iceberg.maintenance were NOT checked",
            event="contract_check_failed",
            pointer="",
        )
        return
    _add_findings(
        validation_result, contract, "contract_maintenance_actions", problems, anchor="exposes"
    )
    _written_places.as_the_author_wrote(validation_result, contract, since)


def _drop_schema_errors_at(validation_result: ValidationResult, pointer: str) -> None:
    """Remove the JSON-Schema errors recorded at ``pointer`` (``contract_schema_*``)."""
    for message in list(validation_result.errors):
        event, at, _fix = validation_result.issue_meta.get(message, ("", "", ""))
        if at == pointer and event.startswith("contract_schema_"):
            validation_result.errors.remove(message)
            validation_result.issue_meta.pop(message, None)


def _add_stopped_check(
    validation_result: ValidationResult,
    contract: Mapping[str, Any],
    exc: BaseException,
    check: str,
    unchecked: str,
    *,
    anchor: str = "exposes",
) -> None:
    """The error for a check that raised: what it checks was not checked, so the contract is
    not reported valid, and ``fluid apply`` may still refuse it.

    A contract with schema errors is not valid already, and a check reads shapes the schema has
    not accepted: those errors are the fix, so the crash adds none. Only the exception's class
    is shown, because its message could quote the contract."""
    if _has_schema_errors(validation_result):
        return
    _add_findings(
        validation_result,
        contract,
        "contract_check_failed",
        [
            f"The {check} stopped with {type(exc).__name__} and did not check {unchecked}, "
            "so the contract is not reported valid."
        ],
        anchor=anchor,
        fix="Report it as a forge-cli bug, with the contract if you can share it.",
    )


def _exposes_that_stop(check: Callable[[Any], Any], contract: Mapping[str, Any]) -> list[str]:
    """The ids of the exposes ``check`` raises on when each stands alone in ``contract``."""
    from fluid_build.util.contract import get_expose_id

    named = []
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        try:
            check({**contract, "exposes": [expose]})
        except Exception:  # noqa: BLE001 - which expose it is, the caller reports the error
            named.append(str(get_expose_id(expose) or f"exposes[{index}]"))
    return named


def _check_glue_layout(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """The partition keys and projection `fluid generate iac` writes on a Glue table, what
    it refuses, and a note for each partitioned table whose partitions need registering."""
    from fluid_build.iac.providers.aws_layout import validate_aws_layout

    try:
        errors, notes = validate_aws_layout(contract)
        _add_findings(
            validation_result,
            contract,
            "contract_storage_layout",
            errors,
            notes=notes,
            anchor="exposes",
        )
    except Exception as exc:  # noqa: BLE001 - reported, never skipped
        named = _exposes_that_stop(validate_aws_layout, contract)
        _add_stopped_check(
            validation_result,
            contract,
            exc,
            "Glue table layout check",
            "the partition keys and projection of "
            + (f"expose {', '.join(named)}" if named else "this contract's Glue tables"),
        )


def _places(places: Sequence[str]) -> str:
    """The first fields of ``places``, and how many more."""
    return ", ".join(places[:3]) + (f" and {len(places) - 3} more" if len(places) > 3 else "")


def _credential_variable_warning(name: str, places: Sequence[str], needs: str) -> str:
    """What ``fluid validate`` says of a name, a place or a query that needs a held-back
    variable."""
    return (
        f"{{{{ env.{name} }}}} at {_places(places)}: a variable whose name looks like a "
        "credential's is not filled in. `fluid plan`, `fluid apply` and `fluid generate iac` "
        f"refuse a contract that needs {needs}. If the value is not a secret, "
        "rename the variable outside the password/secret/token/key family."
    )


def _env_placeholder_warning(name: str, places: Sequence[str]) -> str:
    """What ``fluid validate`` says of a variable the contract names and this environment lacks."""
    return (
        f"{{{{ env.{name} }}}} at {_places(places)}: the variable is unset or empty here. "
        "`fluid apply`, `fluid diff` and `fluid generate iac` refuse a contract "
        f"that names it. Export {name} where they run, or correct the placeholder."
    )


def _check_sql_stage_order(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """Note each SQL stage declared before a stage it depends on.

    A note and not a warning: ``--strict`` keeps passing a contract it passed before.
    """
    from fluid_build.engines.sql.scripts import STAGE_ORDER_CHANGE, stages_out_of_order

    notes = []
    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        if not isinstance(build, Mapping) or build.get("engine") != "sql":
            continue
        properties = build.get("properties")
        stages = properties.get("stages") if isinstance(properties, Mapping) else None
        if build.get("pattern") != "multi-stage" or not isinstance(stages, list):
            continue
        notes.extend(
            f"builds[{index}]: stage '{name}' is declared before '{dep}', which it depends on, "
            "so the generated SQL files do not run in filename order. Declare stages in "
            f"dependency order. {STAGE_ORDER_CHANGE}"
            for name, dep in stages_out_of_order(stages)
        )
    _add_findings(
        validation_result, contract, "contract_sql_stage_order", notes=notes, anchor="builds"
    )


def _check_build_dependencies(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """Note each ``builds[].dependencies`` entry a run passes over. The exit code stays."""
    from fluid_build.util.build_dependencies import build_graph

    builds = contract.get("builds")
    graph = build_graph(builds if isinstance(builds, list) else [])
    _add_findings(
        validation_result,
        contract,
        "contract_build_dependencies",
        notes=[graph.warning] if graph.warning else [],
        anchor="builds",
    )


def _add_findings(
    validation_result: ValidationResult,
    contract: Mapping[str, Any],
    event: str,
    errors: Sequence[str] = (),
    warnings: Sequence[str] = (),
    notes: Sequence[str] = (),
    *,
    anchor: str = "",
    fix: str = "",
    at: Optional[Mapping[str, str]] = None,
) -> None:
    """Record a check's messages, each tagged with the check (``event``) and its pointer.

    ``fix`` is the advice for every message of the call; without it an issue takes the
    catalog's fix for its ``event``.

    The pointer is the place the message names (``exposes[orders] ...`` is
    ``/exposes/0``), else ``anchor``, the top-level block the check reads, when the
    contract has one. ``at`` holds the pointer of a message whose check knows more than the
    message says. ``fluid validate --format json`` reports both in ``issues[]``.
    """
    from fluid_build._validation_issues import anchor as _anchor
    from fluid_build._validation_issues import message_pointer

    default = _anchor(contract, anchor) if anchor else ""
    for msg in errors:
        validation_result.add_error(
            msg,
            event=event,
            pointer=(at or {}).get(msg) or message_pointer(msg, contract, default),
            fix=fix or None,
        )
    for msg in warnings:
        validation_result.add_warning(
            msg,
            event=event,
            pointer=(at or {}).get(msg) or message_pointer(msg, contract, default),
            fix=fix or None,
        )
    for msg in notes:
        validation_result.add_note(
            msg,
            event=event,
            pointer=(at or {}).get(msg) or message_pointer(msg, contract, default),
            fix=fix or None,
        )


def _consume_pointer(contract: Mapping[str, Any], upstream_id: str) -> str:
    """The pointer to the ``consumes[]`` entry naming ``upstream_id`` (``/consumes`` if none)."""
    from fluid_build._validation_issues import json_pointer

    consumes = contract.get("consumes")
    for index, entry in enumerate(consumes if isinstance(consumes, list) else []):
        if isinstance(entry, Mapping) and upstream_id in (
            str(entry.get("productId")),
            str(entry.get("ref")),
            str(entry.get("provider")),
        ):
            return json_pointer(["consumes", index])
    return "/consumes"


def _sdp_consumes_message(pointer: str, upstream_id: str) -> Tuple[str, str]:
    """What is wrong with an SDP that consumes ``upstream_id``, and the fix."""
    index = pointer.rsplit("/", 1)[-1]
    where = f"consumes[{index}]" if index.isdigit() else "consumes"
    return (
        f"{where}: an SDP (Bronze) reads source systems, never other data products, so "
        f"it cannot consume {upstream_id!r}.",
        f"If this product builds on {upstream_id!r}, set metadata.productType to ADP and "
        "metadata.layer to Silver; otherwise delete the entry.",
    )


def _databricks_binding_check(validation_result, contract: Mapping[str, Any]) -> None:
    """What the Databricks emitter would refuse (a contract-named host, Iceberg,
    governance applied but never enforced), and its warnings and notes, into the result.

    A refusal that only says what this place lacks is a warning: the environment of the
    apply (the plugin's ``environment_refusals``, which ``fluid plan`` reads too), or a
    dbt project that is not beside the contract (``UNREAD_PROJECT_KINDS``).

    Fails closed: a check that cannot be imported or that raises is an error,
    never a gate silently switched off (the Iceberg-sink block above says why).
    """
    try:
        from fluid_build.iac.providers.databricks import (
            UNREAD_PROJECT_KINDS,
            DatabricksIacPlugin,
            validate_databricks_binding,
        )

        notes: List[str] = []
        refused: List[Any] = []
        messages, warnings = validate_databricks_binding(contract, notes=notes, refused=refused)
        errors: List[str] = []
        environment: List[str] = []
        unread: List[str] = []
        for refusal, message in zip(refused, messages, strict=True):
            if refusal.kind in DatabricksIacPlugin.environment_refusals:
                environment.append(
                    f"{message} Not checked here: what the environment of the apply holds. "
                    "`fluid plan` and `fluid apply` need it."
                )
            elif refusal.kind in UNREAD_PROJECT_KINDS:
                unread.append(
                    f"{message} Not checked here: the dbt project, which is not beside the "
                    "contract. `fluid plan` and `fluid apply` need it."
                )
            else:
                errors.append(message)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_error(
            f"Databricks binding check could not run ({type(exc).__name__}: {exc}); "
            "the contract was NOT checked for Databricks binding defects",
            event="contract_check_failed",
            pointer="",
        )
        validation_result.is_valid = False
        return
    _add_findings(
        validation_result,
        contract,
        "contract_databricks_binding",
        errors,
        warnings,
        notes,
        anchor="exposes",
    )
    for event, found in (
        ("contract_databricks_environment", environment),
        ("contract_dbt_project_not_checked", unread),
    ):
        _add_findings(validation_result, contract, event, warnings=found, anchor="exposes")


def _dbt_build_findings(
    validation_result: ValidationResult,
    contract: Mapping[str, Any],
    findings: Callable[[Mapping[str, Any]], List[str]],
    *,
    event: str,
    anchor: str,
    check: str,
    unchecked: str,
) -> None:
    """Record what ``findings`` says of each build, once per message, as errors under
    ``event``. Fails closed like the checks above: a crash in the ``check`` is an error
    saying the contract was NOT checked for ``unchecked``."""
    builds = contract.get("builds")
    if not isinstance(builds, list):
        return
    try:
        errors: List[str] = []
        for build in builds:
            if isinstance(build, Mapping):
                for message in findings(build):
                    if message not in errors:
                        errors.append(message)
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        validation_result.add_error(
            f"{check} check could not run ({type(exc).__name__}: {exc}); "
            f"the contract was NOT checked for {unchecked}",
            event="contract_check_failed",
            pointer="",
        )
        validation_result.is_valid = False
        return
    _add_findings(validation_result, contract, event, errors, anchor=anchor)


def _dbt_column_type_check(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """A dbt build's column whose declared type its adapter does not map (``dbt`` would
    write the adapter's catch-all instead), as errors."""

    def findings(build: Mapping[str, Any]) -> List[str]:
        from fluid_build.engines.dbt import _types as dbt_types
        from fluid_build.util.dbt_engine import is_dbt_engine

        if not is_dbt_engine(build.get("engine")):
            return []
        return dbt_types.unmapped_column_types(build, contract)

    _dbt_build_findings(
        validation_result,
        contract,
        findings,
        event="contract_dbt_column_type",
        anchor="exposes",
        check="dbt column type",
        unchecked="column types dbt cannot map",
    )


def _dbt_warehouse_refusal(build: Mapping[str, Any], contract: Mapping[str, Any]) -> Optional[str]:
    """``warehouse_refusal`` of a build that dbt runs, as ``fluid plan`` and ``apply`` ask it."""
    from fluid_build.build_runners.base import starts_dbt
    from fluid_build.engines.dbt._types import warehouse_refusal

    return warehouse_refusal(build, contract) if starts_dbt(dict(build)) else None


def _dbt_warehouse_check(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """A dbt build that names no warehouse and that forge does not choose one for, as an error:
    its exposes are on two, or on another than the contract's first expose."""

    def findings(build: Mapping[str, Any]) -> List[str]:
        message = _dbt_warehouse_refusal(build, contract)
        return [message] if message else []

    _dbt_build_findings(
        validation_result,
        contract,
        findings,
        event="contract_dbt_warehouse",
        anchor="builds",
        check="dbt warehouse",
        unchecked="a dbt build that names no warehouse",
    )


def _dbt_runtime_platform_check(
    validation_result: ValidationResult, contract: Mapping[str, Any]
) -> None:
    """A dbt build for a Databricks expose with no ``execution.runtime.platform``, as an
    error: it is no Databricks job build, so the local dbt runner runs it (on DuckDB
    without a ``profiles.yml`` of the project's own)."""

    def findings(build: Mapping[str, Any]) -> List[str]:
        from fluid_build.engines.dbt import _types as dbt_types

        if _dbt_warehouse_refusal(build, contract):
            return []  # said by the check above, with the same line to write
        message = dbt_types.runtime_platform_unset_for_databricks(build, contract)
        return [message] if message else []

    _dbt_build_findings(
        validation_result,
        contract,
        findings,
        event="contract_dbt_runtime_platform",
        anchor="builds",
        check="dbt runtime-platform",
        unchecked="a dbt build with no runtime platform",
    )


def _write_mode_check(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """An acquisition build whose mode would lose rows it has landed, as an error: its runner
    refuses it (``_acquisition_common.refused_mode``). Where Meltano's built-in DuckDB writer
    reads the whole source although the mode asks for an increment, a note."""
    try:
        from fluid_build.build_runners._acquisition_common import refused_mode
        from fluid_build.util.contract import build_output_exposes, get_builds

        errors: List[str] = []
        notes: List[str] = []
        for index, build in enumerate(get_builds(contract)):
            if not isinstance(build, Mapping) or build.get("pattern") != "acquisition":
                continue
            engine = str(build.get("engine") or "").strip().lower()
            mode = str(((build.get("properties") or {}).get("source") or {}).get("mode") or "")
            where = f"builds[{index}] ({build.get('id')}): "
            reason = refused_mode(engine, mode)
            if reason:
                errors.append(where + reason)
            if engine == "meltano":
                from fluid_build.build_runners.meltano.runner import _place_of, whole_source_note

                said = whole_source_note(mode)
                exposes = build_output_exposes(contract, build) if said else []
                if exposes and not _place_of(exposes[0].get("binding") or {}):
                    notes.append(where + said)
        _add_findings(
            validation_result,
            contract,
            "contract_write_mode",
            errors,
            anchor="builds",
            fix="Set builds[].properties.source.mode to incremental_append or full_refresh.",
        )
        _add_findings(
            validation_result,
            contract,
            "contract_write_mode",
            notes=notes,
            anchor="builds",
            fix="Set mode full_refresh, or bind the expose to a platform a Singer target writes.",
        )
    except Exception as exc:  # noqa: BLE001 - reported, never skipped
        _add_stopped_check(
            validation_result,
            contract,
            exc,
            "write mode check",
            "whether a build's mode would lose rows",
            anchor="builds",
        )


def _unwritten_model_check(
    validation_result: ValidationResult, contract: Mapping[str, Any], contract_file: Any
) -> None:
    """A model an earlier forge wrote and nobody has filled in, in the dbt project of a build:
    an error where the build certainly builds it, else a note, as only dbt knows its selection
    (``fluid apply`` asks it)."""
    try:
        from fluid_build.build_runners.base import is_dbt_build, is_embedded_sql_build
        from fluid_build.iac.source import checked_alone, source_contract_file
        from fluid_build.util.contract import get_builds

        contract_file = None if checked_alone() else source_contract_file(contract_file)
        if contract_file is None:
            return
        errors: Dict[str, None] = {}
        notes: Dict[str, None] = {}
        for build in get_builds(contract):
            if not isinstance(build, dict) or not is_dbt_build(build):
                continue
            if is_embedded_sql_build(build):
                continue  # forge runs its SQL itself
            from fluid_build.build_runners.dbt.runner import (
                build_selectors,
                resolve_dbt_project_path,
            )
            from fluid_build.engines.dbt._old_project import (
                surely_built,
                unwritten_models,
                unwritten_refusal,
            )

            project = resolve_dbt_project_path(contract_file, build)
            found = unwritten_models(project) if project else []
            if not found:
                continue
            built = surely_built(project, found, build_selectors(build))
            if built:
                errors[unwritten_refusal(project, built)] = None
            else:
                notes[unwritten_refusal(project, found)] = None
        _add_findings(
            validation_result,
            contract,
            "contract_dbt_unwritten_model",
            list(errors),
            notes=list(notes),
            anchor="builds",
            fix="Write the SQL of the model and delete its TODO lines.",
        )
    except Exception as exc:  # noqa: BLE001 - reported, never skipped
        _add_stopped_check(
            validation_result,
            contract,
            exc,
            "unwritten dbt model check",
            "whether dbt would build a model nobody has written",
            anchor="builds",
        )


def _dbt_table_notes(validation_result: ValidationResult, contract: Mapping[str, Any]) -> None:
    """What a dbt model would replace that is not its own alone, in the words of
    ``fluid generate transformation``: a note, never a warning, so ``--strict`` passes."""
    from fluid_build._validation_issues import anchor

    said: Dict[str, str] = {}
    builds = contract.get("builds")
    for build in builds if isinstance(builds, list) else []:
        if not isinstance(build, Mapping):
            continue
        try:
            from fluid_build.engines.dbt._table_writers import contract_lines

            for table, sentence in contract_lines(contract, build).items():
                # Where no build names the expose, one sentence for the table is enough.
                said.setdefault(table if "no build names it" in sentence else sentence, sentence)
        except Exception as exc:  # noqa: BLE001 - said, and nothing it could find is an error
            said[""] = (
                f"dbt table check could not run ({type(exc).__name__}: {exc}); it was not checked "
                "whether a dbt model replaces the table of another build"
            )
    for sentence in said.values():
        validation_result.add_note(
            sentence, event="contract_dbt_table", pointer=anchor(contract, "builds")
        )


def _build_id_check(validation_result, contract: Mapping[str, Any]) -> None:
    """A ``contract.id`` or ``builds[].id`` the build phase refuses, as a warning.

    The schema's ``$defs.identifier`` admits ids the build phase refuses
    (``1orders``, or more than 128 characters), and the two grammars stay
    different by decision. ``fluid apply`` in a build mode refuses such an id
    before it applies anything, with the same rule
    (``build_runners._ids.validate_build_ids``). A warning, not an error: plain
    validate passes and ``--strict`` fails. A crash in the check is reported,
    never swallowed.
    """
    try:
        from fluid_build.build_runners._ids import build_id_warning

        message = build_id_warning(contract)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        validation_result.add_warning(
            f"Build-id check could not run ({type(exc).__name__}: {exc}); "
            "contract.id and builds[].id were NOT checked against the ids the build "
            "phase accepts",
            event="contract_check_failed",
            pointer="",
        )
        return
    if message is not None:
        validation_result.add_warning(
            message, event="contract_build_id", pointer=_build_id_pointer(contract, message)
        )


def _build_id_pointer(contract: Mapping[str, Any], message: str) -> str:
    """``/id`` for a ``contract.id`` warning, ``/builds/N/id`` for a build's id."""
    from fluid_build._validation_issues import json_pointer

    kind, _, rest = message.partition(" ")
    if kind == "contract.id":
        return "/id"
    quoted = rest.split("'")
    value = quoted[1] if len(quoted) > 2 else None
    builds = contract.get("builds")
    for index, build in enumerate(builds if isinstance(builds, list) else []):
        if isinstance(build, Mapping) and value is not None and str(build.get("id")) == value:
            return json_pointer(["builds", index, "id"])
    return "/builds"


def _duplicate_contract_id_errors(contract: Mapping[str, Any]) -> List[str]:
    """Refuse two exposes whose output ports would be published under one
    contract id.

    An expose's contract id (``exposes[].contract.id``, 0.7.6, optional) is
    used verbatim as the ODCS ``id`` and as the ODPS output port
    ``contractId``; an expose that pins none gets the
    ``<product id>.<exposeId>`` the exporters derive. Two ports sharing one id
    publish two different contracts under a single identity, and the ODPS
    exporter keys its per-port contracts by that id, so one of the two schemas
    is simply absent from the bundle — a consumer resolving the losing port
    silently gets the other port's schema.

    Comparing pinned ids against each other is only half the check: a pin can
    equally collide with the id a *sibling* derives, which is the worse case
    because the sibling carries no ``contract.id`` to point the author at.
    Every un-pinned expose is therefore seeded with its derived id first, via
    :func:`~fluid_build.util.contract.expose_contract_id` so the string is the
    one the exporters will actually mint rather than a second copy of the
    convention. A *pinned* expose contributes only its pin: its derived id is
    never published, so a sibling pinning to that derived string collides with
    nothing and must not be rejected.

    ``uniqueItems`` compares whole array items, so JSON Schema cannot express
    uniqueness across a nested key; the rule has to live in code. Shapes the
    schema would have rejected (a non-string id, a non-object expose) are
    skipped rather than reported twice.

    The rule itself lives in :func:`~fluid_build.util.contract.contract_id_collisions`,
    beside the single id resolution point, because every export door enforces
    the same rule and a second copy here would be free to drift from the one the
    exporters apply. This function stays as the name ``_run_contract_rules``
    calls, so the validate surface is unchanged.
    """
    from fluid_build.util.contract import contract_id_collisions

    return contract_id_collisions(contract)


def _validate_with_version_fallback(
    contract: dict,
    target_version: Optional[SchemaVersion],
    auto_selected: bool,
    args,
    schema_manager: FluidSchemaManager,
    logger: logging.Logger,
    locate: Optional[Callable[..., Optional[str]]] = None,
) -> Tuple[Optional[SchemaVersion], ValidationResult]:
    validation_result = _validate_contract_for_version(
        contract=contract,
        target_version=target_version,
        args=args,
        schema_manager=schema_manager,
        logger=logger,
        locate=locate,
    )

    if not auto_selected or validation_result.is_valid or not target_version:
        return target_version, validation_result

    previous_version = _find_previous_compatible_version(target_version, args, schema_manager)
    if not previous_version:
        return target_version, validation_result

    warn(
        logger,
        f"Validation failed for auto-selected version {target_version}; retrying previous compatible version {previous_version}",
    )
    fallback_result = _validate_contract_for_version(
        contract=contract,
        target_version=previous_version,
        args=args,
        schema_manager=schema_manager,
        logger=logger,
        locate=locate,
    )
    return previous_version, fallback_result


def _validate_version_constraints(
    version: Optional[SchemaVersion], args, logger: logging.Logger
) -> None:
    """Validate that the target version meets constraints."""
    if not version:
        return

    import fluid_build.cli.validate as _self

    # Check minimum version constraint
    if args.min_version:
        parse = _self.VersionConstraint.parse
        min_constraint = _parse_version(parse, args.min_version, "invalid_min_version")
        if not min_constraint.matches(version):
            raise CLIError(
                2,
                "version_below_minimum",
                {"version": str(version), "constraint": args.min_version},
            )

    # Check maximum version constraint
    if args.max_version:
        parse = _self.VersionConstraint.parse
        max_constraint = _parse_version(parse, args.max_version, "invalid_max_version")
        if not max_constraint.matches(version):
            raise CLIError(
                2,
                "version_above_maximum",
                {"version": str(version), "constraint": args.max_version},
            )


def _show_schema_info(
    version: Optional[SchemaVersion],
    schema_manager: FluidSchemaManager,
    args,
    logger: logging.Logger,
) -> None:
    """Show information about the schema being used."""
    if not version:
        return

    schema = schema_manager.get_schema(version, offline_only=args.offline)
    if not schema:
        warn(logger, f"Schema not available for version {version}")
        return

    if args.format == "json":
        import json

        # The schema as a JSON document: no header, and not through the Rich console, which
        # wraps a string across lines and reads ``[...]`` in a pattern as markup (the 0.7.7
        # schema holds ``[/?#]``, which ended the run). It is written as it is, without the
        # credential masker: the schema is package data (or the cached or fetched copy of it),
        # its prose and patterns name credential words, and the masker rewrote eight strings
        # of it, two of them into patterns that no longer compile. ``json.dumps`` escapes every
        # control character, so nothing in it reaches the terminal as one.
        sys.stdout.write(json.dumps(schema, indent=2) + "\n")
    else:
        cprint(f"\nSchema Information for v{version}:")
        cprint("=" * 40)
        cprint(f"Version: {version}")
        cprint(f"Schema URL: {version.schema_url}")

        # Show schema metadata if available
        if "$schema" in schema:
            cprint(f"JSON Schema: {schema['$schema']}")
        if "title" in schema:
            cprint(f"Title: {schema['title']}")
        if "description" in schema:
            cprint(f"Description: {schema['description']}")

        cprint()


def _run_extension_validators(
    contract: Dict[str, Any],
    validation_result: ValidationResult,
    logger: logging.Logger,
    *,
    locate: Optional[Callable[..., Optional[str]]] = None,
) -> None:
    """Invoke any plugin-registered ``contract.extensions`` validators.

    External packages can register a validator by declaring an
    entry-point in their ``pyproject.toml``::

        [project.entry-points."fluid_build.extension_validators"]
        myExtensionKey = "my_pkg.validation:validate"

    The referenced callable is invoked as
    ``validator(extensions_block, errors_list) -> None`` and may append
    error strings to ``errors_list``. Each error is folded into the
    ``ValidationResult`` so the rest of ``fluid validate`` (output
    formatting, exit code, strict mode) treats it identically to a
    core schema-validation error.

    Plugin exceptions are caught and reported as a single error so a
    buggy plugin can't crash ``fluid validate`` itself.
    """
    # Shared return-based core (also used by the copilot's pre-emit conformance
    # pass). It performs the importlib.metadata walk, per-plugin isolation, and
    # ``redact_secret_text`` pre-redaction; we just fold each error into the
    # ValidationResult so output formatting / exit code / strict mode are
    # unchanged.
    from fluid_build._validation_issues import anchor, message_pointer
    from fluid_build.extension_schemas import run_extension_validators

    default = anchor(contract, "extensions")
    for err in run_extension_validators(contract, logger):
        validation_result.add_error(
            _in_fragment(err, locate),
            event="contract_extension",
            pointer=message_pointer(err, contract, default),
        )


def _in_fragment(err: str, locate: Optional[Callable[..., Optional[str]]]) -> str:
    """``extensions.<key>: msg`` as ``<fragment>:<line> (extensions.<key>): msg``
    when that block was written in a fragment. A validator's own message is
    plugin text, so only the block it names is located, not the key it means."""
    head, sep, tail = err.partition(": ")
    if locate is None or not sep or not head.startswith("extensions."):
        return err
    key = head[len("extensions.") :]
    where = (locate(["extensions", key]) if key else None) or locate(["extensions"])
    return f"{where} ({head}): {tail}" if where else err


def _run_role_validators(
    contract: Dict[str, Any],
    validation_result: ValidationResult,
    logger: logging.Logger,
) -> None:
    """Invoke plugin-registered ``Validator``-role plugins over the contract.

    External packages register a contract validator via::

        [project.entry-points."fluid_build.validators"]
        my-rule = "my_pkg.rules:MyValidator"

    where ``MyValidator`` is a :class:`fluid_sdk.Validator`. Its findings are
    folded into the ``ValidationResult`` so output formatting, exit code, and
    strict mode treat them like core errors/warnings:

    * ``error`` / ``critical`` findings → :meth:`ValidationResult.add_error`
      (fail the validation);
    * ``warn`` findings → :meth:`ValidationResult.add_warning`;
    * ``info`` findings → debug log only.

    Discovery, the allow/block policy, and per-plugin fail-isolation (a buggy
    validator yields one typed error, never a crash) live in the unified
    :mod:`fluid_build.plugin_manager`.
    """
    from fluid_build._validation_issues import message_pointer
    from fluid_build.plugin_manager import collect_validator_findings

    for f in collect_validator_findings(contract, logger):
        plugin = f.get("plugin", "?")
        code = f.get("code") or ""
        path = f.get("path")
        msg = f"[{plugin}] {code}: {f.get('message', '')}".rstrip()
        if path:
            msg += f" (at {path})"
        pointer = message_pointer(str(path), contract) if path else ""
        severity = f.get("severity", "info")
        if severity in ("error", "critical"):
            validation_result.add_error(msg, event="contract_validator_finding", pointer=pointer)
        elif severity == "warn":
            validation_result.add_warning(msg, event="contract_validator_finding", pointer=pointer)
        else:
            logger.debug("validator info finding: %s", msg)


@_reporting_a_stop("plugin checks", result_at=1)
def _run_plugin_checks(
    contract: Dict[str, Any],
    validation_result: ValidationResult,
    logger: logging.Logger,
    locate: Optional[Callable[..., Optional[str]]] = None,
) -> None:
    """The findings of installed packages, for both reports of ``fluid validate``: a contract
    file's and a bundle's. A check added here reaches both.
    """
    # Plugin-supplied extension validators (entry-point group
    # ``fluid_build.extension_validators``). Each plugin claims a sub-key of
    # ``contract.extensions`` and validates its own shape there.
    _run_extension_validators(contract, validation_result, logger, locate=locate)
    # Plugin-supplied contract validators (entry-point group ``fluid_build.validators``,
    # the fluid_sdk ``Validator`` role): error/critical findings fail validation,
    # warnings surface as warnings.
    _run_role_validators(contract, validation_result, logger)
    # The alert routes that need plugins: a package's route kind, and the org packs'
    # default routes, which the contract's DAGs take unless alerts.defaults is false.
    _check_alert_plugins(contract, validation_result, logger)
    # The maintenance actions a package ships (fluid_build.maintenance_actions): each
    # kind loaded and its statements checked, as fluid plan compiles them.
    _check_maintenance_plugins(contract, validation_result, logger)


def _output_results(
    result: ValidationResult,
    args,
    logger: logging.Logger,
    *,
    diagnostics: Optional[Tuple[Any, Any, Any]] = None,
) -> int:
    """Output validation results in the requested format.

    ``diagnostics`` is the composed document, its origins
    (:class:`fluid_build.contract_refs.ContractOrigins`) and the product id
    (``None`` for a fragment), which ``--diagnostics`` and ``--format sarif``
    read for where each finding was written and what it belongs to.
    """
    report = None
    if _diagnostics_wanted(args):
        from fluid_build.diagnostics.build import build_report

        document, origins, product = diagnostics if diagnostics is not None else ({}, None, None)
        report = build_report(
            result,
            document,
            origins,
            product=product if isinstance(product, str) else None,
            environment=getattr(args, "env", None) or None,
        )
    if isinstance(getattr(args, "report", None), str):
        _write_result_report(args, args.contract, [result], _json_document(result, args, report))
    if args.format == "sarif":
        return _output_sarif_results(result, args, report)
    if args.format == "json":
        return _output_json_results(result, args, report)
    if report is not None:
        return _output_diagnostics_text(result, args, report)
    return _output_text_results(result, args, logger)


def _diagnostics_wanted(args: Any) -> bool:
    """``--diagnostics``, or ``--format sarif``, which is nothing but diagnostics."""
    return getattr(args, "diagnostics", False) is True or getattr(args, "format", None) == "sarif"


def _sarif_failure(error: CLIError, args: Any) -> int:
    """stdout is the SARIF log: the failure goes into it, and the human text to stderr."""
    console_error(f"Validation error: {error.event}")
    _cli_error_sarif(error, args)
    return error.exit_code


def _refuse_probe(args: Any) -> None:
    """``--probe`` was parsed and never read, so a run with it reported a contract valid whose
    secrets and source nobody had looked at."""
    if getattr(args, "probe", False) is not True:
        return
    raise CLIError(
        1,
        "validate_probe_unsupported",
        {
            "error": (
                "--probe is refused, because fluid validate reads the contract only and never "
                "ran a probe. Leave it out, and check live with: fluid secrets check <contract> "
                "--resolve (whether each secret exists), fluid doctor --contract <contract> "
                "--operation apply --live (the identity and the state backend)"
            )
        },
    )


def _refuse_sarif_with_schema_listing(args: Any) -> None:
    """``--list-versions`` and ``--show-schema`` print text, which would end the SARIF log."""
    flags = [
        flag
        for flag, on in (
            ("--list-versions", getattr(args, "list_versions", False)),
            ("--show-schema", getattr(args, "show_schema", False)),
        )
        if on
    ]
    if getattr(args, "format", None) == "sarif" and flags:
        raise CLIError(
            1,
            "diagnostics_scope_unsupported",
            {
                "error": (
                    f"--format sarif writes only the SARIF log: run {' and '.join(flags)} "
                    "without it"
                )
            },
        )


def _refuse_diagnostics_scope(args: Any, what: str) -> None:
    """Diagnostics name files, lines and columns of one composition: one contract or fragment."""
    if _diagnostics_wanted(args):
        flag = "--format sarif" if getattr(args, "format", None) == "sarif" else "--diagnostics"
        raise CLIError(
            1,
            "diagnostics_scope_unsupported",
            {
                "error": (
                    f"{flag} reports one contract file at a time, and this run validates "
                    f"{what}: run fluid validate <contract.fluid.yaml> {flag} for each contract"
                )
            },
        )


def _exit_code(result: ValidationResult, args: Any) -> int:
    """1 for an error, or a warning under ``--strict``; else 0."""
    return 0 if result.is_valid and (not args.strict or not result.warnings) else 1


def _output_sarif_results(result: ValidationResult, args: Any, report: Any) -> int:
    """The findings as one SARIF 2.1.0 log on stdout; the exit code as for text."""
    from fluid_build import __version__
    from fluid_build.diagnostics.render import to_sarif

    _cprint_json(json.dumps(to_sarif(report, version=__version__), indent=2))
    return _exit_code(result, args)


def _output_diagnostics_text(result: ValidationResult, args: Any, report: Any) -> int:
    """``--diagnostics`` text: ``file:line:col: severity CODE: message``, then related places.

    ``--quiet`` keeps errors only, and the summary goes, as for the plain text output.
    """
    from fluid_build.diagnostics.render import text_lines

    if not args.quiet:
        cprint(result.get_summary())
        cprint()
    severities = {"error"} if args.quiet else None
    if args.quiet and args.strict:
        severities = {"error", "warning"}
    for line in text_lines(report, severities=severities):
        _cprint_literal(line)
    if not args.quiet and report.diagnostics:
        cprint()
    code = _exit_code(result, args)
    if code and args.strict and result.warnings and not result.errors and not args.quiet:
        cprint("❌ Validation failed: warnings treated as errors (--strict)")
    return code


def _cli_error_sarif(error: CLIError, args: Any) -> None:
    """A run that ended before validating still writes a SARIF log, with that failure in it.

    So a code-scanning upload step after ``fluid validate --format sarif`` always
    has a document to read. The message is the first line of the error only: a
    YAML parser appends the offending source line, a contract value, below it.
    """
    from fluid_build import __version__
    from fluid_build._error_catalog import docs_url_for, fix_for, is_catalogued, slug_for
    from fluid_build.diagnostics.build import redacted, shown_path
    from fluid_build.diagnostics.model import Diagnostic, DiagnosticReport, SourceLocation
    from fluid_build.diagnostics.render import to_sarif

    detail = str((error.context or {}).get("error") or (error.context or {}).get("message") or "")
    detail = detail.strip().splitlines()[0] if detail.strip() else ""
    contract = getattr(args, "contract", None)
    location = None
    if contract:
        location = SourceLocation(shown_path(Path(contract).resolve(), Path.cwd()))
        # The log is uploaded: name the file as the location does, not by its absolute path.
        for spelled in {str(Path(contract).resolve()), str(contract)}:
            detail = detail.replace(spelled, location.file)
    message = f"{error.event}: {detail}" if detail else error.event
    advice = error.event if is_catalogued(error.event) else "contract_finding"
    item = Diagnostic(
        code=getattr(error, "error_slug", None) or slug_for(error.event),
        severity="error",
        message=redacted(message),
        path="",
        location=location,
        environment=getattr(args, "env", None) or None,
        fix=fix_for(advice) or None,
        docs_url=docs_url_for(advice),
    )
    _cprint_json(json.dumps(to_sarif(DiagnosticReport((item,)), version=__version__), indent=2))


def _cprint_json(payload: str) -> None:
    """Emit a machine-readable JSON document on stdout, each string of it masked on its own.

    The document must not go through ``cprint``, for two reasons. ``cprint`` masks its
    argument as one text, so a ``key=value`` pair or a bearer token that ends a string takes
    that string's closing quote with it and the document no longer parses. And it renders
    through Rich, which WORD-WRAPS at the console width (80 when stdout is a pipe): a message
    longer than that got a newline injected mid-string, a literal control character inside a
    JSON string, and ``json.load`` refused it (``JSONDecodeError: Invalid control character``).
    :func:`cprint_json` masks string by string, so what a match can reach ends at the string,
    and writes the text as it is, with no Rich in the way.
    """
    cprint_json(payload)


def _cprint_literal(line: str) -> None:
    """Print a line that carries a validation message, with its ``[...]`` intact.

    ``cprint`` parses Rich markup, and Rich reads ``[orders]`` in
    ``exposes[orders] declares ...`` as a style tag and drops it, so the CLI
    named no expose at all (``exposes declares ...``) while ``--format json``
    named the right one. Any lowercase ``[word]`` goes the same way: a bundle
    issue's ``[error]`` severity, an extra in ``pip install 'pkg[gcp]'``.
    Messages are data, not markup, so ``markup=False``. The redaction pass in
    ``cprint`` still runs. ``soft_wrap`` leaves wrapping to the terminal, so
    Rich never breaks a line inside an identifier or a copy-pasteable command.
    ``highlight=False``: Rich's highlighter takes time quadratic in a run of
    ``<`` (4 s for 10,000), and a bundle's MANIFEST can carry one.
    Printed through :func:`cprint_literal`, which redacts it and spells each
    control character: a terminal escape in an argument or a contract value
    (``\\x1b]0;...``) shows as text and never reaches the terminal.
    """
    cprint_literal(line, soft_wrap=True, highlight=False)


def _output_json_results(result: ValidationResult, args, report: Any = None) -> int:
    """Output results in JSON format (:func:`_json_document`)."""
    _cprint_json(json.dumps(_json_document(result, args, report), indent=2))
    return _exit_code(result, args)


def _json_document(result: ValidationResult, args: Any, report: Any = None) -> Dict[str, Any]:
    """What ``--format json`` prints of one result; with ``report`` (``--diagnostics``), its
    ``diagnostics`` block too, after everything the document always had."""
    output: Dict[str, Any] = {"valid": result.is_valid}
    fragment = _fragment_kind(args)
    if fragment is not None:
        # Which kind of fragment this verdict is about.
        output["fragment"] = fragment
    output.update(
        {
            "schema_version": str(result.schema_version) if result.schema_version else None,
            "errors": result.errors,
            "warnings": result.warnings,
        }
    )
    if result.notes:
        # Only when there is one: a contract without notes keeps the document it always had.
        output["notes"] = result.notes
    from fluid_build._spec_results import listed
    from fluid_build._validation_issues import build_issues
    from fluid_build.util.masked_values import mask_printed

    # FLUID 0.8 alone: the errors that are "not consistent", and the advice with its ids.
    output.update(mask_printed(listed(result)))
    issues = build_issues(result)
    if issues:
        # Each finding again, with its code, pointer, fix and example: only when there
        # is one, so a clean contract keeps the document it always had. A pointer's keys
        # are masked one by one: a key that is a URL has its "/" written "~1".
        output["issues"] = mask_printed(issues)
    output["validation_time"] = result.validation_time
    if report is not None:
        output["diagnostics"] = report.to_dict()
    return output


def _write_result_report(
    args: Any, checked: Any, results: Sequence[ValidationResult], document: Mapping[str, Any]
) -> None:
    """``--report``: the keys a bundle's report has, then ``document``. A workspace's issues
    are those of its products, each with the product's name."""
    from fluid_build.util.masked_values import mask_emitted

    counts = {
        "error": sum(len(result.errors) for result in results),
        "warning": sum(len(result.warnings) for result in results),
        "info": sum(len(result.notes) for result in results),
    }
    payload = {
        "input": str(checked),
        "strict": bool(args.strict),
        "status": "fail" if any(_exit_code(result, args) for result in results) else "pass",
        "summary": {"total": sum(counts.values()), **counts},
        "issues": [
            {"product": product["name"], **issue}
            for product in document.get("products", [])
            for issue in product.get("issues", [])
        ],
        **document,
    }
    write_report(args.report, json.dumps(mask_emitted(payload), indent=2) + "\n", atomic=True)


def _report_stopped_run(error: CLIError, args: Any) -> None:
    """``--report`` of a run that ended before it had a result: the failure, so that a report
    of an earlier run does not stand for this one."""
    if not isinstance(getattr(args, "report", None), str):
        return
    result = _stopped_result(error)
    try:
        args.report = _checked_report_path(args.report, args.contract)
        checked = args.contract or Path.cwd()
        _write_result_report(args, checked, [result], _json_document(result, args))
    except Exception as exc:  # noqa: BLE001 - the run already fails with the error it stopped on
        warn(logging.getLogger(__name__), f"--report was not written ({type(exc).__name__})")


def _stopped_result(error: Exception) -> ValidationResult:
    """A result whose one error says why a contract was not checked."""
    from fluid_build.schema_manager import ValidationResult

    result = ValidationResult(is_valid=False)
    event = getattr(error, "event", "")
    result.add_error(
        _product_failure(error),
        event=event if event in _STOPPED_EVENTS else "contract_load_failed",
        pointer="",
    )
    return result


#: Why a contract was not checked, for the reasons that are not a failure to load it.
_STOPPED_EVENTS = frozenset({"contract_version_unsupported", "contract_file_not_found"})


def _output_text_results(result: ValidationResult, args, logger: logging.Logger) -> int:
    """Output results in human-readable text format."""

    # Summary
    if not args.quiet:
        cprint(result.get_summary())
        cprint()

    # Errors. FLUID 0.8 has its own list of those that are not consistent.
    from fluid_build._spec_results import ADVICE, INCONSISTENT, of_event

    inconsistent = of_event(result, INCONSISTENT, result.errors)
    advice = of_event(result, ADVICE, result.notes)
    errors = [e for e in result.errors if args.quiet or e not in inconsistent]
    if errors:
        if not args.quiet:
            cprint("Validation Errors:")
            cprint("==================")
        for i, error in enumerate(errors, 1):
            if args.quiet:
                _cprint_literal(f"ERROR: {error}")
            else:
                _cprint_literal(f"{i:2}. {error}")

        if not args.quiet:
            cprint()

    # Warnings, then notes: a note asks nothing of the author, so --strict never counts one.
    if not args.quiet:
        if inconsistent:
            _print_numbered("Not Consistent:", inconsistent)
        if result.warnings:
            _print_numbered("Validation Warnings:", result.warnings)
        notes = [n for n in result.notes if n not in advice]
        if notes:
            _print_numbered("Validation Notes:", notes)
        if advice:
            _print_numbered("Advice:", advice)
        if args.verbose:
            _print_note_places(result)

    # Verbose information
    if args.verbose and not args.quiet:
        cprint("Validation Details:")
        cprint("===================")
        cprint(f"Schema Version: {result.schema_version}")
        cprint(f"Validation Time: {result.validation_time:.3f}s")
        cprint(f"Error Count: {len(result.errors)}")
        cprint(f"Warning Count: {len(result.warnings)}")

    # Determine exit code
    has_errors = bool(result.errors)
    has_warnings = bool(result.warnings)
    treat_warnings_as_errors = args.strict and has_warnings

    if has_errors or treat_warnings_as_errors:
        # Under --quiet the warnings were not listed, errors or not.
        if treat_warnings_as_errors and (args.quiet or not has_errors):
            _explain_strict_failure(result.warnings, args.quiet)
        return 1
    else:
        return 0


def _print_note_places(result: ValidationResult) -> None:
    """For each experimental part a note names, its first place and how many more."""
    for parts in (getattr(result, "note_parts", None) or {}).values():
        cprint("Experimental parts:")
        cprint("===================")
        for part in parts:
            more = part["further_places"]
            others = f" (and {more} more place{'s' if more > 1 else ''})" if more else ""
            _cprint_literal(f" - {part['name']}: {part['place']}{others}")
        cprint()


def _print_numbered(title: str, items: List[str]) -> None:
    """``title``, underlined, each item numbered from 1, then a blank line."""
    cprint(title)
    cprint("=" * len(title))
    for i, item in enumerate(items, 1):
        _cprint_literal(f"{i:2}. {item}")
    cprint()


def _explain_strict_failure(warnings: List[str], quiet: bool) -> None:
    """Say why ``--strict`` exits 1: after a summary that reads valid, or under ``--quiet``.

    ``--quiet`` prints errors only, so there each warning is printed as the
    error ``--strict`` made it: a count alone does not say what to fix.
    """
    if quiet:
        for warning in warnings:
            _cprint_literal(f"ERROR (--strict): {warning}")
    else:
        cprint("❌ Validation failed: warnings treated as errors (--strict)")


def _print_quiet_overlay_warnings(args: Any, overlay_warnings: list[str]) -> None:
    """Under ``--quiet``, still show an overlay patch that landed on another entry.

    ``--quiet`` prints errors only, but the loader always printed this warning,
    whatever the flags. Under ``--strict`` it is printed as an error instead
    (:func:`_explain_strict_failure`).
    """
    if args.quiet and not args.strict and args.format == "text":
        for warning in overlay_warnings:
            _cprint_literal(f"WARNING: {warning}")


# ---------------------------------------------------------------------------
# Public helpers for other CLI commands (publish, apply, …) that need to
# run FLUID schema validation on an already-loaded contract dict.
#
# These exist so callers never have to reach into private ``_*`` helpers
# or duplicate the error-formatting code. Keep this surface small: a
# formatter and a one-shot validator.
# ---------------------------------------------------------------------------


def output_text_results(result: ValidationResult, args: Any, logger: logging.Logger) -> int:
    """Public alias of the native text formatter used by ``fluid validate``.

    Other CLI commands that want the exact same validation UX should call
    this rather than reimplementing error/warning printing. ``args`` may be
    any object (argparse Namespace, ``SimpleNamespace``, dataclass, ...)
    that exposes ``quiet``, ``verbose``, and ``strict`` attributes.
    """
    return _output_text_results(result, args, logger)


def run_on_contract_dict(
    contract: Mapping[str, Any],
    *,
    strict: bool = False,
    logger: Optional[logging.Logger] = None,
    offline_only: bool = True,
    contract_path: Optional[str] = None,
    env: Optional[str] = None,
) -> Tuple[ValidationResult, int]:
    """Validate an already-loaded FLUID contract and emit the native output.

    **The schema version is auto-detected from the contract's own
    ``fluidVersion`` field.** A 0.7.1 contract validates against the
    bundled 0.7.1 schema, a 0.7.2 contract against 0.7.2, a 0.7.3
    contract against 0.7.3 — whichever bundled v0.7.x schema matches.
    Callers that want to force a specific validation target should
    construct a ``FluidSchemaManager`` and call
    ``validate_contract(contract, schema_version=...)`` directly.
    Pre-0.7 contracts (0.4.0, 0.5.x) are no longer supported.

    This is the one-call convenience wrapper for embedding schema validation
    into other CLI commands (publish, apply, …). It:

      1. runs :func:`validate_loaded_contract`: the schema of the contract's
         own ``fluidVersion``, then every contract rule and plugin check
         ``fluid validate`` runs (``contract_path`` and ``env`` as there)
      2. prints errors/warnings via :func:`output_text_results` so the UX
         is identical to ``fluid validate``
      3. returns both the raw ``ValidationResult`` (for callers that want
         to inspect errors programmatically) and the native exit code

    ``strict=True`` upgrades warnings to errors in the returned exit code,
    matching the ``fluid validate --strict`` semantics. Note that schema
    *errors* always produce exit code ``1`` regardless of ``strict``.
    """
    import fluid_build.cli.validate as _self

    log = logger or logging.getLogger(__name__)
    result = _self.validate_loaded_contract(
        contract, logger=log, offline_only=offline_only, contract_path=contract_path, env=env
    )
    output_args = SimpleNamespace(quiet=False, verbose=False, strict=strict)
    rc = output_text_results(result, output_args, log)
    return result, rc


def validate_loaded_contract(
    contract: Mapping[str, Any],
    *,
    logger: Optional[logging.Logger] = None,
    offline_only: bool = True,
    manager: Optional[FluidSchemaManager] = None,
    plugins: bool = True,
    contract_path: Optional[str] = None,
    env: Optional[str] = None,
) -> ValidationResult:
    """What ``fluid validate`` finds in a contract it has loaded, collected and not printed.

    The JSON-Schema check against the contract's own ``fluidVersion``, then every contract rule
    ``fluid validate`` runs after it (governance, metadata, binding prerequisites, packaging,
    semantics): :func:`_run_contract_rules`, the path a bundle takes. For a command that writes
    contracts and must write only ones ``fluid validate`` accepts.

    ``contract_path`` is the file the contract was loaded from (a bundle too) and ``env`` its
    overlay. Some rules read what lies beside the file: the compute policy, the contracts of
    the workspace, the overlay. Without a path they read nothing, never the process's own
    directory, and a warning names what was not checked.

    ``plugins`` also runs the validators plugins register (``contract.extensions`` and
    ``Validator`` roles): finding them costs about 0.1 s a call, so a caller with thousands of
    contracts leaves them out. ``manager`` is a schema manager to reuse.

    A finding is in ``result.errors`` or ``result.warnings``; ``result.is_valid`` is false when
    there is an error.
    """
    import copy

    import fluid_build.cli.validate as _self

    log = logger or logging.getLogger(__name__)
    loaded = copy.deepcopy(dict(contract))  # a rule may normalise what it is given
    manager = manager or _self.FluidSchemaManager()
    version = manager.detect_version(loaded)
    path, env = _rule_source(contract_path, env)
    bundle = _bundle_given(contract_path)
    with _beside(path) as names:
        result = manager.validate_contract(
            loaded, schema_version=version, offline_only=offline_only
        )
        _run_rules_into(result, loaded, version, log, plugins, path, env, bundle)
    if not path:
        _add_unread_workspace(result, loaded, names)
    return result


def _bundle_given(contract_path: Optional[str]) -> Optional[str]:
    """``contract_path`` when it is a bundle, whole: its compute classes are judged by it."""
    from fluid_build._contract_loader import _is_bundle_path

    if contract_path and _is_bundle_path(contract_path):
        return str(Path(contract_path).resolve())
    return None


def _beside(path: Optional[str]) -> ContextManager[List[str]]:
    """Where a contract is checked: beside its file at ``path``, or alone, without one."""
    import contextlib

    from fluid_build.iac.source import contract_alone

    return contextlib.nullcontext([]) if path else contract_alone()


def _rule_source(contract_path: Optional[str], env: Optional[str]) -> Tuple[Optional[str], Any]:
    """The contract file the rules anchor at, and the overlay: for a bundle those it records."""
    from fluid_build._contract_loader import _is_bundle_path, source_contract_path

    if not contract_path:
        return None, env
    if not _is_bundle_path(contract_path):
        return str(Path(contract_path).resolve()), env  # a rule climbs from it
    from fluid_build.forge.core.bundle import read_bundle_source

    source = source_contract_path(contract_path)
    if source is None:
        return None, None
    try:
        return str(source), (read_bundle_source(Path(contract_path)) or {}).get("env")
    except Exception:  # noqa: BLE001 - what a bundle records of its source is advisory here
        return str(source), None


def _add_unread_workspace(
    result: ValidationResult, contract: Mapping[str, Any], names: Sequence[str] = ()
) -> None:
    """A warning for what the rules check in the files beside a contract, when the contract
    has any of it and was checked without its file, and one for the host ``names`` that were
    not looked up."""
    from fluid_build.compute_policy import declared_classes

    if _has_schema_errors(result):
        return
    unread = [
        what
        for what, there in (
            ("the compute classes it names", declared_classes(contract)),
            ("the products it consumes", contract.get("consumes")),
            ("the dbt projects its Databricks builds run", _local_dbt_projects(contract)),
            ("the products its columns reference", _referenced_products(contract)),
        )
        if there
    ]
    if unread:
        result.add_warning(
            f"The files beside the contract were not read, so {', '.join(unread)} were not "
            "checked. Run fluid validate on the contract file.",
            event="contract_workspace_unread",
            pointer="",
        )
    if names:
        result.add_warning(
            "No host name was looked up, so whether one leads to a cloud metadata address was "
            "not checked. Run fluid validate on the contract file.",
            event="contract_workspace_unread",
            pointer="",
        )


def _local_dbt_projects(contract: Mapping[str, Any]) -> List[str]:
    """The ``repository`` of each build that is a directory beside a contract with a Databricks
    expose, whose emitter reads the project."""
    from fluid_build.util.contract import get_builds, get_exposes

    bindings = [expose.get("binding") or {} for expose in get_exposes(contract)]
    if not any(str(binding.get("platform")).lower() == "databricks" for binding in bindings):
        return []
    found = [str(build.get("repository") or "") for build in get_builds(contract)]
    return [each for each in found if each and "://" not in each and not each.startswith("git@")]


def _referenced_products(contract: Mapping[str, Any]) -> List[str]:
    """Each other product a column's ``labels.references`` names."""
    from fluid_build.providers.quality_engine import expose_columns
    from fluid_build.util.column_reference import split_reference
    from fluid_build.util.contract import get_exposes

    own = str(contract.get("id") or "")
    named = [
        split_reference((column.get("labels") or {}).get("references"))
        for expose in get_exposes(contract)
        for column in expose_columns(expose)
    ]
    return [
        each[0] for each in named if each and each[0] != own and not each[0].startswith(f"{own}.")
    ]


def contract_rule_findings(
    contract: Mapping[str, Any],
    *,
    logger: Optional[logging.Logger] = None,
    manager: Optional[FluidSchemaManager] = None,
    plugins: bool = True,
) -> ValidationResult:
    """The contract rules of :func:`validate_loaded_contract` alone: what ``fluid validate`` finds
    after the JSON-Schema check passes, for a caller that treats a schema error and a rule finding
    differently (a rule may ask for what only a person knows: columns, a schema, a warehouse)."""
    import copy

    import fluid_build.cli.validate as _self

    loaded = copy.deepcopy(dict(contract))
    manager = manager or _self.FluidSchemaManager()
    version = manager.detect_version(loaded)
    result = _self.ValidationResult(is_valid=True, schema_version=version)
    with _beside(None) as names:
        _run_rules_into(result, loaded, version, logger or logging.getLogger(__name__), plugins)
    _add_unread_workspace(result, loaded, names)
    return result


def _run_rules_into(
    result: ValidationResult,
    contract: dict,
    version: Optional[SchemaVersion],
    log: logging.Logger,
    plugins: bool,
    path: Optional[str] = None,
    env: Any = None,
    compute_bundle: Optional[str] = None,
) -> None:
    """Run the contract rules (and the plugin validators, when asked) into ``result``, for the
    contract file at ``path`` and its overlay ``env``."""
    rule_args = SimpleNamespace(quiet=True, verbose=False, strict=False, contract=path, env=env)
    _run_contract_rules(contract, version, result, rule_args, log, compute_bundle=compute_bundle)
    if plugins:
        _run_plugin_checks(contract, result, log)
    result.is_valid = result.is_valid and not result.errors


# ---------------------------------------------------------------------------
# Workspace-wide validation
# ---------------------------------------------------------------------------


def _try_workspace_validate(
    args: Any,
    schema_manager: FluidSchemaManager,
    logger: logging.Logger,
) -> Optional[int]:
    """Validate all products in a workspace when no explicit contract is given.

    Returns an exit code (0 = all valid, 1 = at least one failed),
    or ``None`` if no workspace is detected (so the caller can fall through
    to the normal "contract required" error).
    """
    try:
        from fluid_build.cli.workspace_config import (
            discover_workspace_products,
            find_workspace_root,
            load_workspace_config,
        )
    except ImportError:
        return None

    ws_root = find_workspace_root()
    if ws_root is None:
        # Also check if there's a single contract in cwd (legacy single-product).
        cwd_contract = Path.cwd() / "contract.fluid.yaml"
        if cwd_contract.is_file():
            args.contract = str(cwd_contract)
            return None  # Fall through to normal single-contract validation.
        return None

    products = discover_workspace_products(ws_root)
    if not products:
        return None
    _refuse_diagnostics_scope(args, "a workspace of products")
    _refuse_show_schema_scope(args)

    ws = load_workspace_config(ws_root)
    ws_name = ws.name or ws_root.name
    if isinstance(getattr(args, "report", None), str):
        args.report = _checked_report_path(args.report)
    as_json = getattr(args, "format", "text") == "json"
    quiet = getattr(args, "quiet", False) is True
    if not as_json and not quiet:
        cprint(
            f"\nValidating {len(products)} product{'s' if len(products) != 1 else ''} "
            f"in workspace '{ws_name}'...\n"
        )
        if _spec_only(args):
            cprint("Only the rules of FLUID are checked.\n")

    results: list[ValidationResult] = []
    documents: list[Dict[str, Any]] = []
    failed = 0
    for product in products:
        result = _check_workspace_product(product, args, schema_manager, logger)
        failed += _exit_code(result, args)
        if not as_json and (not quiet or _shown_under_quiet(result, args)):
            _report_workspace_product(product, result, args)
        results.append(result)
        documents.append(
            {
                "name": product.name,
                "contract": str(product.contract_path),
                **_json_document(result, args),
            }
        )

    document = {
        "workspace": ws_name,
        "valid": all(result.is_valid for result in results),
        "products": documents,
    }
    if isinstance(getattr(args, "report", None), str):
        _write_result_report(args, ws_root, results, document)
    if as_json:
        _cprint_json(json.dumps(document, indent=2))
    elif not quiet:
        _print_workspace_total(len(products), failed)
    return 1 if failed else 0


def _refuse_show_schema_scope(args: Any) -> None:
    """``--show-schema`` over a workspace, whose products may each have another schema."""
    if getattr(args, "show_schema", False) is not True:
        return
    raise CLIError(
        1,
        "validate_show_schema_scope",
        {
            "error": (
                "--show-schema shows the schema of one contract, and this run validates a "
                "workspace of products: run fluid validate <contract.fluid.yaml> --show-schema"
            )
        },
    )


def _print_workspace_total(products: int, failed: int) -> None:
    passed = products - failed
    cprint("")
    if failed:
        cprint(f"Result: {passed} passed, {failed} failed")
    else:
        cprint(f"All {passed} product{'s' if passed != 1 else ''} valid.")


def _check_workspace_product(
    product: Any, args: Any, schema_manager: FluidSchemaManager, logger: logging.Logger
) -> ValidationResult:
    """One product's result: what ``fluid validate <its contract>`` finds. A contract that
    cannot be loaded, or whose version the flags refuse, is a result with that error."""
    import copy

    product_args = copy.copy(args)
    product_args.contract = str(product.contract_path)
    try:
        contract, overlay_warnings, locate, _ = _load_with_overlay_warnings(
            product_args.contract,
            getattr(args, "env", None),
            logger,
            acts=False,
            as_written=_spec_only(args),
        )
        if _spec_only(args):
            result = _spec_only_result(contract, product_args, schema_manager, logger, locate)
            _add_overlay_warnings(result, contract, overlay_warnings)
            return result
        return _check_contract(
            contract, overlay_warnings, locate, product_args, schema_manager, logger
        )[1]
    except Exception as exc:  # noqa: BLE001 - one product's failure is its result
        return _stopped_result(exc)


def _product_failure(exc: Exception) -> str:
    """Why a product was not checked, in one line."""
    context = getattr(exc, "context", None) or {}
    if getattr(exc, "event", "") == "contract_version_unsupported":
        return str(context["message"])
    flag = {
        "version_below_minimum": "--min-version",
        "version_above_maximum": "--max-version",
    }.get(getattr(exc, "event", ""))
    if flag:
        return f"schema version {context['version']} is not {flag} {context['constraint']}"
    return f"load error: {context.get('error') or context.get('message') or exc}"


def _shown_under_quiet(result: ValidationResult, args: Any) -> bool:
    """A product that fails, and as for one contract (:func:`_print_quiet_overlay_warnings`) one
    with an overlay warning."""
    events = (event for event, _pointer, _fix in result.issue_meta.values())
    return bool(_exit_code(result, args)) or any(e.startswith("contract_overlay") for e in events)


#: How many errors and warnings of one product the workspace listing shows.
_SHOWN_PER_PRODUCT = 3


def _report_workspace_product(product: Any, result: ValidationResult, args: Any) -> None:
    """Print one workspace product's line, with its first errors and warnings."""
    fails = _exit_code(result, args)
    if not result.is_valid:
        cprint(f"  ❌ {product.name:<20} {len(result.errors)} error(s)")
    elif fails:
        cprint(
            f"  ❌ {product.name:<20} {len(result.warnings)} warning(s), "
            "treated as errors (--strict)"
        )
    else:
        cprint(f"  ✅ {product.name:<20} valid ({product.fluid_version or '?'})")
    for mark, findings in (("", result.errors), ("⚠️  ", result.warnings)):
        for finding in findings[:_SHOWN_PER_PRODUCT]:
            _cprint_literal(f"     {mark}{finding}")
        if len(findings) > _SHOWN_PER_PRODUCT:
            _cprint_literal(
                f"     {mark}and {len(findings) - _SHOWN_PER_PRODUCT} more: "
                f"fluid validate {product.contract_path}"
            )


# ---------------------------------------------------------------------------
# Bundle (.tgz) validation — stage 2 of the 11-stage pipeline
# ---------------------------------------------------------------------------


def _run_bundle_validation(
    tgz_path: Path,
    args: argparse.Namespace,
    schema_manager: FluidSchemaManager,
    logger: logging.Logger,
    start_time: float,
) -> int:
    """Dispatch a .tgz bundle through the extension-routed validator.

    Returns 0 pass, 1 validation failures, 2 runtime errors. ``--report``
    writes a structured JSON report regardless of status (useful for CI
    artifact uploads even on pass).
    """
    from fluid_build.forge.core.validators import validate_bundle

    strict = bool(getattr(args, "strict", False))
    fail_fast = bool(getattr(args, "fail_fast", False))
    report_path = getattr(args, "report", None)

    env_issue = _bundle_env_issue(tgz_path, getattr(args, "env", None), logger)

    try:
        report = validate_bundle(
            tgz_path,
            schema_manager=schema_manager,
            strict=strict,
            fail_fast=fail_fast,
        )
    except Exception as exc:
        raise CLIError(2, "bundle_validation_failed", {"path": str(tgz_path), "error": str(exc)})
    if env_issue is not None:
        report.issues.insert(0, env_issue)
        report.status = "fail"

    # The overlay warnings ``fluid bundle --env`` recorded, then every
    # contract-level check the contract path runs, on the resolved contract the
    # bundle carries (:func:`_bundle_contract_rule_issues`).
    # Skipped when the MANIFEST gate already failed: there is no trustworthy
    # contract to run them on, and the tamper finding is the answer.
    manifest_ok = not any(i.code == "MANIFEST-TAMPER" for i in report.issues)
    if manifest_ok and not (fail_fast and report.status == "fail"):
        schema_valid = not any(i.validator == "json-schema" for i in report.issues)
        report.issues.extend(_bundle_overlay_issues(tgz_path))
        report.issues.extend(
            _bundle_contract_rule_issues(
                tgz_path, args, schema_manager, logger, schema_valid=schema_valid
            )
        )
        has_error = any(i.severity == "error" for i in report.issues)
        has_warning = any(i.severity == "warning" for i in report.issues)
        report.status = "fail" if has_error or (strict and has_warning) else "pass"

    # Print a compact summary to stderr (stdout is reserved for --format json).
    out_format = getattr(args, "format", "text")
    quiet = bool(getattr(args, "quiet", False))
    verbose = bool(getattr(args, "verbose", False))

    # The report quotes the contract (a refused value, a pointer to a key): a pipe and a file
    # both read it masked.
    from fluid_build.util.masked_values import mask_emitted

    payload = mask_emitted(report.to_dict()) if out_format == "json" or report_path else None
    if out_format == "json":
        _cprint_json(json.dumps(payload, indent=2))
    elif quiet:
        _print_quiet_bundle_issues(report.issues, strict)
    else:
        status_icon = "✅" if report.status == "pass" else "❌"
        cprint(f"{status_icon} Bundle {report.status}: {tgz_path}")
        cprint(f"   digest: {report.bundle_digest}")
        s = report.summary
        cprint(
            f"   issues: {s['total']} total "
            f"({s.get('error', 0)} error, {s.get('warning', 0)} warning, "
            f"{s.get('info', 0)} info)"
        )
        for issue in report.issues:
            if verbose or report.status == "fail" or _listed_on_pass(issue):
                _cprint_literal(f"   [{issue.severity}] {_bundle_issue_text(issue)}")
        if strict and not any(issue.severity == "error" for issue in report.issues):
            warnings = [_bundle_issue_text(i) for i in report.issues if i.severity == "warning"]
            if warnings:
                _explain_strict_failure(warnings, quiet=False)

    # Structured report file: a new file under a name no one can know in advance, renamed
    # over the report's name.
    if report_path:
        write_report(report_path, json.dumps(payload, indent=2) + "\n", atomic=True)
        if verbose and not quiet:
            cprint(f"   report written: {Path(report_path)}")

    elapsed = time.time() - start_time
    if verbose and not quiet:
        cprint(f"   validation completed in {elapsed:.2f}s")

    return 0 if report.status == "pass" else 1


#: The report code of an overlay warning ``fluid bundle --env`` recorded.
_OVERLAY_WARNING_CODE = "OVERLAY-WARNING"


def _listed_on_pass(issue: Any) -> bool:
    """Whether a bundle that passes lists ``issue``: its warnings and its contract's notes,
    as a contract file does. The bundle validators' own info stays under ``--verbose``."""
    return issue.severity == "warning" or (
        issue.severity == "info" and issue.code == "CONTRACT-RULE"
    )


def _bundle_issue_text(issue: Any) -> str:
    """One bundle finding as the report lists it: ``validator: file (Lline:Ccol): message``."""
    loc = ""
    if issue.line is not None:
        loc = f" (L{issue.line}"
        if issue.column is not None:
            loc += f":C{issue.column}"
        loc += ")"
    return f"{issue.validator}: {issue.file}{loc}: {issue.message}"


def _print_quiet_bundle_issues(issues: List[Any], strict: bool) -> None:
    """``--quiet`` on a bundle: what it prints for a contract file.

    Each error; under ``--strict`` each warning, as the error it made
    (:func:`_explain_strict_failure`); without it, the overlay warnings
    ``fluid bundle --env`` recorded, which ``fluid validate <contract> --env
    --quiet`` shows too (:func:`_print_quiet_overlay_warnings`).
    """
    for issue in issues:
        if issue.severity == "error":
            _cprint_literal(f"ERROR: {_bundle_issue_text(issue)}")
    warnings = [issue for issue in issues if issue.severity == "warning"]
    if strict:
        _explain_strict_failure([_bundle_issue_text(issue) for issue in warnings], quiet=True)
        return
    for issue in warnings:
        if issue.code == _OVERLAY_WARNING_CODE:
            _cprint_literal(f"WARNING: {_bundle_issue_text(issue)}")


def _bundle_overlay_issues(tgz_path: Path) -> list:
    """The overlay warnings ``fluid bundle --env`` recorded, as report findings.

    A bundle is never re-overlaid, so validating it cannot see a positional
    overlay patch the merge landed on another entry: ``fluid bundle`` records
    the warning in the MANIFEST ``source`` block, and it is reported here as a
    warning, as ``fluid validate <contract> --env`` reports it, so
    ``--strict`` (pipeline stage 2) fails on it. A bundle that records none,
    one built before the record existed included, has none to report.
    """
    import tarfile

    from fluid_build.forge.core.bundle import bundle_overlay_warnings, read_bundle_source
    from fluid_build.forge.core.validators import ValidationIssue

    try:
        source = read_bundle_source(tgz_path)
    except (tarfile.TarError, OSError, ValueError):
        # Unreadable: the MANIFEST gate before this reports that bundle.
        return []
    return [
        ValidationIssue(
            file="MANIFEST.json",
            validator="overlay",
            severity="warning",
            message=warning,
            code=_OVERLAY_WARNING_CODE,
        )
        for warning in bundle_overlay_warnings(source)
    ]


def _bundle_env_issue(tgz_path: Path, env: Optional[str], logger: logging.Logger):
    """``--env`` against the env the bundle was built for, as a report finding.

    The bundle is never re-overlaid, so a mismatch would validate a different
    contract than the operator asked about. It is a finding like any other
    (``BUNDLE-ENV-MISMATCH``, error, exit 1), so ``--report`` still records it
    and what else the bundle holds; raising used to leave CI with no report.
    Returns ``None`` when the env matches (or none was asked for).
    """
    from fluid_build._contract_loader import check_bundle_env
    from fluid_build.forge.core.validators import ValidationIssue

    try:
        check_bundle_env(str(tgz_path), env, logger)
    except CLIError as exc:
        if exc.event != "bundle_env_mismatch":
            raise
        return ValidationIssue(
            file="MANIFEST.json",
            validator="bundle-env",
            severity="error",
            message=str(exc.context.get("hint") or exc.event),
            code="BUNDLE-ENV-MISMATCH",
        )
    return None


def _bundle_contract_rule_issues(
    tgz_path: Path,
    args: argparse.Namespace,
    schema_manager: FluidSchemaManager,
    logger: logging.Logger,
    *,
    schema_valid: bool,
) -> list:
    """Run every contract-level check of the contract path on a bundle's contract.

    In its order: the pre-0.7 refusal and the ``--min-version`` /
    ``--max-version`` gates, the whole-contract checks
    (:meth:`FluidSchemaManager.check_whole_contract`; ``schema_valid`` is the
    verdict of the bundle's own JSON Schema step), :func:`_run_contract_rules`
    and :func:`_run_plugin_checks`. A check added to one of those reaches both
    paths.

    Returns ``ValidationIssue`` rows (validator ``contract``) for the bundle
    report. The rules that consult the filesystem (composition's workspace
    walk, the overlay-packaging check) are pointed at the SOURCE contract the
    bundle records, with the env it was built with — so they answer exactly
    as ``fluid validate <contract> --env <env>`` would. When the bundle
    records no source that still exists, those two rules run without it.
    """
    import copy as _copy

    import fluid_build.cli.validate as _self
    from fluid_build._contract_loader import (
        _as_loaded,
        _load_contract_from_bundle,
        source_contract_path,
    )
    from fluid_build.forge.core.bundle import read_bundle_source
    from fluid_build.forge.core.validators import ValidationIssue

    try:
        contract = _as_loaded(_load_contract_from_bundle(str(tgz_path), logger))
    except CLIError as exc:
        return [
            ValidationIssue(
                file="contract.resolved.yaml",
                validator="contract",
                severity="error",
                message=f"could not load the resolved contract: {exc.event} {exc.context}",
                code="CONTRACT-LOAD",
            )
        ]

    result = _self.ValidationResult(is_valid=True)
    try:
        _reject_pre_07_contract(contract)
    except CLIError as exc:
        # The contract path stops here too. A row, not a raise, so ``--report`` records it.
        message = str(exc.context["message"])
        result.add_error(message, event=exc.event, pointer="/fluidVersion")
        return _bundle_rows(result)
    target_version, _auto = _determine_target_version(contract, args, schema_manager, logger)
    # Raises as on the contract path: the same message and exit code.
    _validate_version_constraints(target_version, args, logger)
    result.schema_version = target_version

    rule_args = _copy.copy(args)
    source_contract = source_contract_path(tgz_path)
    try:
        source = read_bundle_source(tgz_path) or {}
    except Exception:  # noqa: BLE001 — provenance is advisory here
        source = {}
    rule_args.contract = str(source_contract) if source_contract is not None else None
    rule_args.env = source.get("env") if source_contract is not None else None

    # What the contract path gets from ``validate_contract`` beyond the JSON Schema.
    schema_manager.check_whole_contract(contract, result, schema_valid=schema_valid)
    _run_contract_rules(
        contract, target_version, result, rule_args, logger, compute_bundle=tgz_path
    )
    _run_plugin_checks(contract, result, logger)
    return _bundle_rows(result)


def _bundle_rows(result: ValidationResult) -> list:
    """``result``'s findings as rows of a bundle report."""
    from fluid_build._validation_issues import build_issues
    from fluid_build.forge.core.validators import ValidationIssue

    # A note is the report's info: counted and listed, never failed on by --strict.
    # build_issues lists the same findings in the same order (errors, warnings, notes),
    # each with the check's code, its pointer, a fix and an example.
    found = (("error", result.errors), ("warning", result.warnings), ("info", result.notes))
    rows = [(severity, msg) for severity, messages in found for msg in messages]
    issues = build_issues(result)
    return [
        ValidationIssue(
            file="contract.resolved.yaml",
            validator="contract",
            severity=severity,
            message=msg,
            code="CONTRACT-RULE",
            **_issue_fields(issues[index] if index < len(issues) else {}),
        )
        for index, (severity, msg) in enumerate(rows)
    ]


def _issue_fields(issue: Mapping[str, Any]) -> Dict[str, Any]:
    """A bundle row's share of an ``issues[]`` entry: its code, pointer, fix and example."""
    return {
        "rule": issue.get("code"),
        "pointer": issue.get("pointer"),
        "fix": issue.get("fix"),
        "example": issue.get("example"),
        "docs_url": issue.get("docs_url"),
    }
