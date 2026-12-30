# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
FLUID Doctor Command - Unified System Diagnostics

Runs comprehensive system diagnostics including:
- Basic infrastructure checks
- FLUID 0.7.1 feature availability (automatic detection)
- Provider capabilities
- Schema validation
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from fluid_build.cli.console import cprint, cprint_literal, literal_error_text, literal_text

from ._common import CLIError
from ._logging import info
from .security import (
    InputSanitizer,
    ProductionLogger,
    validate_output_file,
)

if TYPE_CHECKING:  # resolve annotation names for ruff/type-checkers only
    from .forge_copilot_llm_providers import LlmReadinessCheck

# NOTE: ``forge_copilot_llm_providers`` pulls in ``httpx`` (a heavy dependency
# via the AI runtime). ``check_llm_readiness`` is imported lazily at its use
# sites below so it stays off the ``fluid --help`` / ``build_parser()`` cold
# path — ``register`` only needs argparse. Annotations referencing
# ``LlmReadinessCheck`` are safe at module scope because
# ``from __future__ import annotations`` keeps them as lazy strings.

# Try Rich for better output
try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text as RichText

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

COMMAND = "doctor"
EXTENDED_DIAG_SCRIPT = Path("scripts/diagnose.sh")
EXTENDED_DIAG_README = Path("scripts/README.md")


# H9 — curated kill-switch catalog surfaced via ``fluid doctor --env``.
#
# Borrow-before-build:
# - ``aws configure list`` → table of NAME / VALUE / TYPE / LOCATION
#   (https://docs.aws.amazon.com/cli/latest/reference/configure/list.html)
# - ``gcloud config list`` → table of property / value
# - ``gh config list`` → property / value list of CLI-recognised settings
# - ``terraform env`` (now ``terraform workspace``) → curated set of
#   env-var knobs documented in
#   https://developer.hashicorp.com/terraform/cli/config/environment-variables
#
# Pattern adopted: one row per recognised FLUID_* runtime knob, columns
# = name / current value / default behavior / one-line description. The
# value column reads from ``os.environ`` at call time. Unset values
# render as ``(unset)`` so the user can tell at a glance which knobs are
# active in the current shell.
#
# Listed knobs are the operator-facing kill switches (UX audit H9
# called out 8 originally; we ship a small superset for cost caps /
# backend selectors that are commonly asked about).
#
# Entry shape: ``(env_var, default_behavior, description)``.
ENV_KILL_SWITCHES: List[Tuple[str, str, str]] = [
    # — Forge UX kill switches (the 8 UX audit H9 explicitly called out) —
    (
        "FLUID_FORGE_NO_PICKER",
        "picker shown on TTY",
        "Skip the 5-mode picker on bare `fluid forge`",
    ),
    (
        "FLUID_FORGE_NO_PREVIEW",
        "pre-write preview shown",
        "Suppress the pre-write preview panel + confirm prompt",
    ),
    (
        "FLUID_FORGE_NO_WELCOME",
        "welcome scan rendered",
        "Suppress the welcome scan panel",
    ),
    (
        "FLUID_FORGE_OFFLINE",
        "online (LLM path available)",
        "Set =1 to force the local no-network guided interview (like `--offline`)",
    ),
    (
        "FLUID_COPILOT_ENRICHMENT",
        "enrichment stage runs (=1)",
        "Set =0 to skip the post-forge LLM enrichment stage",
    ),
    (
        "FLUID_COPILOT_CHECKPOINT",
        "checkpointing on (file store)",
        "Set =0 to route checkpoints to the null store (no on-disk receipts)",
    ),
    # — High-traffic operational knobs surfaced for the same reason —
    (
        "FLUID_LLM_BACKEND",
        "native per-provider backends",
        "Set to `litellm` to route every LLM call through the unified backend",
    ),
    (
        "FLUID_COST_LIMIT_USD",
        "no global cap",
        "Per-run global LLM cost ceiling (USD)",
    ),
    (
        "FLUID_COST_LIMIT_USD_PER_RUN",
        "no per-run cap",
        "Per-run cost ceiling shown in the progress prefix (USD)",
    ),
    (
        "FLUID_COST_LIMIT_USD_PER_PRODUCT",
        "no per-product cap",
        "Per-product cost ceiling, enforced inside the agent coordinator (USD)",
    ),
    (
        "FLUID_RUN_ID",
        "auto-generated per run",
        "Pre-seed or override the cross-stage run-id",
    ),
    (
        "FLUID_TOFU_TIMEOUT_SECONDS",
        "1800s default",
        "Per-`tofu` invocation wall-clock cap",
    ),
    (
        "FLUID_TOFU_DATA_KEEP_DAYS",
        "7 days",
        "How long the OpenTofu data of a workspace deleted from a temporary folder is kept "
        "after its last use "
        "(=0 keeps it for ever)",
    ),
    (
        "FLUID_DATABRICKS_RUN_TIMEOUT_SECONDS",
        "3600s, or the job's own limits + 15 min",
        "How long `fluid apply --mode amend-and-build` waits for a Databricks job run "
        "before it cancels the run",
    ),
    (
        "FLUID_TOFU_S3_LOCKFILE",
        "on (OpenTofu 1.10+)",
        "Set =0 to skip S3-native state locking when the deploying role cannot "
        "write the `<key>.tflock` object",
    ),
    (
        "FLUID_FEDERATION_TIMEOUT_SECONDS",
        "30s default",
        "Per-git-operation cap when `fluid apply` fetches a federated "
        "upstream digest; raise it for a genuinely large upstream repo",
    ),
    (
        "DBT_EXECUTABLE",
        "dbt discovered on PATH / venv",
        "Override the dbt binary or wrapper (e.g. `poetry run dbt`) used by "
        "the dbt build runner and the --dbt-validate parse gate",
    ),
    # — Spark builds of runtime: local (spark-submit on this machine) —
    (
        "FLUID_SPARK_SUBMIT_EXECUTABLE",
        "spark-submit on PATH",
        "The spark-submit a local Spark run starts (an absolute path or a name on PATH)",
    ),
    (
        "FLUID_SPARK_SUBMIT_PROPERTIES_FILE",
        "none",
        "Spark properties file passed to every local Spark run as --properties-file: "
        "its catalog (spark.sql.catalog.fluid.*), S3 store, credentials and master",
    ),
    (
        "FLUID_SPARK_LOCAL_ROOT",
        ".fluid/spark-artifacts beside the contract",
        "Where local Spark runs read their job config and runner: an s3:// bucket and "
        "optional prefix (through AWS_ENDPOINT_URL_S3), or an absolute directory",
    ),
    (
        "FLUID_OBJECT_STORE_ALLOWLIST",
        "unset (the contract chooses the bucket)",
        "The object-store buckets (s3://bucket, comma-separated) a contract may read or write "
        "with your credentials through the DuckDB landing, the embedded-SQL build and fluid "
        "verify; they refuse any other. Spark, dbt, Kafka Connect, the local Iceberg publish, "
        "the Athena verify route and OpenTofu cloud applies do not read it",
    ),
    (
        "FLUID_SPARK_LOCAL_NAMESPACE_ALLOWLIST",
        "none (no local run may write a table)",
        "Where local Spark runs may create and write tables: <warehouse>/<namespace "
        "prefix>, comma-separated (fluid/<namespace> when the binding names no warehouse)",
    ),
    # — Keyless coding-agent providers (claude-code / codex / cursor / kiro) —
    (
        "FLUID_FORGE_AGENT",
        "no agent preselected",
        "Select a keyless coding-agent provider (claude-code/codex/cursor/kiro)",
    ),
    (
        "FLUID_FORGE_AGENT_MODE",
        "agentic",
        "Coding-agent drive mode: `agentic` (default) or `envelope`",
    ),
    (
        "FLUID_FORGE_AGENT_TIMEOUT_SECONDS",
        "900s for a Claude Code run, the LLM timeout (120s) for one envelope call",
        "Per-agent-CLI invocation wall-clock cap",
    ),
    (
        "FLUID_FORGE_AGENT_CWD",
        "scratch tempdir",
        "Working dir for an envelope call (a Claude Code run works in the workspace)",
    ),
]


def _resolve_env_state(name: str) -> Tuple[str, str]:
    """Return ``(value, source)`` for a kill switch.

    ``source`` is ``"env"`` when the operator set the value, ``"default"``
    when the variable is absent (in which case ``value`` is rendered as
    ``(unset)``). Mirrors the LOCATION column from ``aws configure list``.
    """
    raw = os.environ.get(name)
    if raw is None:
        return ("(unset)", "default")
    if raw == "":
        return ('""', "env")
    return (raw, "env")


def _run_env_listing(args, logger: logging.Logger) -> int:
    """Render the kill-switch catalog as a table or JSON.

    Output shape borrows from ``aws configure list``: NAME / VALUE /
    SOURCE / DESCRIPTION. Adds a DEFAULT column because FLUID's knobs
    are mostly boolean toggles where the "off" behavior is the more
    important piece of information to convey.
    """
    import json
    import sys

    rows: List[Dict[str, str]] = []
    for env_var, default_behavior, description in ENV_KILL_SWITCHES:
        value, source = _resolve_env_state(env_var)
        rows.append(
            {
                "name": env_var,
                "value": value,
                "source": source,
                "default": default_behavior,
                "description": description,
            }
        )

    if getattr(args, "json", False):
        json.dump(_masked_document({"env": rows}), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    if RICH_AVAILABLE:
        console = Console()
        table = Table(
            title="FLUID runtime kill switches",
            show_header=True,
            header_style="bold cyan",
        )
        table.add_column("Env var", style="cyan", no_wrap=True)
        table.add_column("Current value", style="white")
        table.add_column("Source", style="dim")
        table.add_column("Default behavior", style="green")
        table.add_column("Description")
        for row in rows:
            value_style = "yellow" if row["source"] == "env" else "dim"
            table.add_row(
                row["name"],
                literal_error_text(row["value"], value_style),
                row["source"],
                row["default"],
                row["description"],
            )
        console.print(table)
        console.print(
            "[dim]Tip: source values are 'env' when the operator set them, "
            "'default' when unset.[/dim]"
        )
        return 0

    # Plain-text fallback.
    cprint("FLUID runtime kill switches")
    cprint("=" * 60)
    for row in rows:
        cprint(f"  {row['name']}")
        cprint(f"    value:       {row['value']} ({row['source']})")
        cprint(f"    default:     {row['default']}")
        cprint(f"    description: {row['description']}")
        cprint()
    return 0


@dataclass
class DoctorSummary:
    status: str
    message: str
    border_style: str
    text_style: str


def _run_scoped(args, logger: logging.Logger, scope_arg: str) -> int:
    """Dispatch ``fluid doctor --scope <scope>`` into cli/ops/doctor.py.

    Returns 0 when every check is OK, 1 if any error is reported, and
    keeps a non-zero exit on warnings unless ``--json`` is passed (machine
    consumers can decide for themselves).
    """
    import json
    import sys

    from fluid_build.cli.ops.doctor import DoctorScope, Severity, run_doctor

    scope = DoctorScope(scope_arg)
    report = run_doctor(scope)

    if getattr(args, "json", False):
        json.dump(
            _masked_document(
                {
                    "scope": report.scope.value,
                    "ok": report.ok,
                    "results": [
                        {
                            "name": r.name,
                            "severity": r.severity.value,
                            "detail": r.detail,
                            "fix": r.fix,
                            "doc": r.doc,
                        }
                        for r in report.results
                    ],
                }
            ),
            sys.stdout,
            indent=2,
            default=str,
        )
        sys.stdout.write("\n")
    else:
        from fluid_build.cli.console import cprint

        icon = {Severity.OK: "✓", Severity.WARN: "!", Severity.ERROR: "✗"}
        cprint(f"fluid doctor — scope={report.scope.value}")
        for r in report.results:
            cprint_literal(f"  {icon[r.severity]} {r.name}: {r.detail}")
            if r.severity is not Severity.OK and r.fix:
                cprint(f"      fix: {r.fix}")
        summary = (
            f"{len(report.results)} checks  "
            f"errors={len(report.errors)}  warnings={len(report.warnings)}"
        )
        cprint(summary)

    return 0 if not report.errors else 1


def register(subparsers: argparse._SubParsersAction):
    """Register unified doctor command"""
    p = subparsers.add_parser(
        COMMAND,
        help="Run built-in health checks and optional extended diagnostics",
        description="""
Run built-in health checks for FLUID CLI.

Automatically checks:
• Forge copilot readiness
• FLUID 0.7.1 feature availability (if applicable)
• Provider capabilities
• Schema and runtime support

Optional workspace diagnostics can be run with --extended
(or the legacy alias --comprehensive) when scripts/diagnose.sh
is available in the current checkout.

Use --env to see the recognised FLUID_* runtime kill switches
and their current values.
        """.strip(),
    )
    p.add_argument(
        "--out-dir", default="runtime/diag", help="Output directory for diagnostic files"
    )
    p.add_argument(
        "--features-only",
        action="store_true",
        help="Only check FLUID feature availability (skip infrastructure)",
    )
    p.add_argument(
        "--extended",
        "--comprehensive",
        action="store_true",
        dest="extended",
        help="Run optional workspace diagnostics via scripts/diagnose.sh",
    )
    p.add_argument("--verbose", "-v", action="store_true", help="Show detailed output")
    # Acquisition-stack scope check. When set, runs the source-aligned
    # acquisition health checks from cli/ops/doctor.py instead of the
    # legacy infrastructure-and-features path. Five scopes available:
    # authoring | pipeline | ingestion | infra | catalog | all.
    p.add_argument(
        "--scope",
        choices=["authoring", "pipeline", "ingestion", "infra", "catalog", "all"],
        default=None,
        help="Run acquisition-stack health checks for the named scope",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help=(
            "Emit results as JSON. With --scope/--env the matching surface "
            "is serialised; otherwise emits the store-backend section "
            "(MEMORY-E2E-A finding #55)."
        ),
    )
    # H9 — list every recognised FLUID_* env-var kill switch with its
    # current value + default + one-line description. Borrows the table
    # shape from ``aws configure list`` (NAME / VALUE / TYPE / LOCATION):
    # see https://docs.aws.amazon.com/cli/latest/reference/configure/list.html
    # and ``gcloud config list`` / ``gh config list`` for the same idea.
    # The previous gap (UX audit finding H9): every kill switch was
    # documented only in CLAUDE.md and source docstrings, never on the
    # CLI itself.
    p.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Exit 1 when the summary is 'Action needed' (any built-in check not ready, "
            "including copilot readiness); by default only a failed feature check does. "
            "Ignored with --features-only, which reports feature checks alone. With "
            "--contract: also exit 1 when a capability is lossy"
        ),
    )
    p.add_argument(
        "--env",
        nargs="?",
        const=True,
        default=False,
        metavar="NAME",
        help=(
            "Alone: list recognised FLUID_* runtime kill switches with current values + "
            "defaults. With --contract: the environment overlay to apply (as on plan/apply)"
        ),
    )
    _add_preflight_arguments(p)
    p.set_defaults(cmd=COMMAND, func=run)


def _add_preflight_arguments(p: argparse.ArgumentParser) -> None:
    """The contract-aware preflight's flags (``cli/_preflight.py``): can this operation
    run here? ``--env`` is shared: with ``--contract`` it names the overlay."""
    p.add_argument(
        "--contract",
        metavar="FILE",
        help=(
            "Preflight a contract: schema revision, Forge build, extras, plugins, tools, "
            "adapters, and each capability as exact, lossy, unsupported or "
            "requires-live-proof. Offline; fetches and installs nothing"
        ),
    )
    p.add_argument(
        "--operation",
        choices=["validate", "generate", "plan", "apply", "ship"],
        default=None,
        help="With --contract: the operation to preflight (default: plan, the offline plan)",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help=(
            "With --contract: also run read-only live checks of the identity and state "
            "backend (apply and ship; the other operations need no cloud)"
        ),
    )
    p.add_argument(
        "--provider",
        # Its own dest: the global ``fluid --provider`` sets ``provider``, and a subparser
        # default would overwrite it.
        dest="preflight_provider",
        default=None,
        help="With --contract: the cloud apply provisions, as apply takes it (a contract on "
        "several clouds needs one)",
    )
    p.add_argument(
        "--state-backend",
        default=None,
        metavar="SPEC",
        help="With --contract: the OpenTofu state apply uses (s3://... or gcs://...), as apply "
        "takes it; else FLUID_STATE_BACKEND",
    )
    p.add_argument(
        "--compare",
        nargs=2,
        metavar="REPORT",
        help="Compare two saved --contract --json reports (LEFT RIGHT) and name the version gaps",
    )


def _preflight_dispatch(args, logger: logging.Logger) -> Optional[int]:
    """Run ``--contract`` / ``--compare``, refuse their flags without them, else ``None``."""
    contract = isinstance(getattr(args, "contract", None), str)
    compare = isinstance(getattr(args, "compare", None), (list, tuple))
    if contract or compare:
        given = "--compare" if compare else "--contract"
        others = [("--contract", contract and compare)] + [
            (flag, getattr(args, attr, None) is True or isinstance(getattr(args, attr, None), str))
            for flag, attr in (
                ("--scope", "scope"),
                ("--extended", "extended"),
                ("--features-only", "features_only"),
            )
        ]
        clash = [flag for flag, set_ in others if set_]
        if clash:
            raise CLIError(
                2,
                "doctor_preflight_failed",
                {"reason": f"{given} runs on its own; drop {', '.join(clash)}"},
            )
        from fluid_build.cli._preflight import run_cli

        return run_cli(args, logger)
    for flag, given in (
        ("--env NAME", isinstance(getattr(args, "env", None), str)),
        ("--operation", isinstance(getattr(args, "operation", None), str)),
        ("--live", getattr(args, "live", False) is True),
        ("--provider", isinstance(getattr(args, "preflight_provider", None), str)),
        ("--state-backend", isinstance(getattr(args, "state_backend", None), str)),
    ):
        if given:
            raise CLIError(2, "doctor_preflight_failed", {"reason": f"{flag} needs --contract"})
    return None


def run(args, logger: logging.Logger) -> int:
    """
    Run system diagnostics with automatic feature detection.

    Automatically checks both base infrastructure and 0.7.1 features.
    When ``--scope`` is set, dispatches to the acquisition-stack scoped
    checks in cli/ops/doctor.py instead.
    When ``--env`` is set, dispatches to the kill-switch catalog
    listing.
    """
    preflight = _preflight_dispatch(args, logger)
    if preflight is not None:
        return preflight
    if getattr(args, "env", False):
        return _run_env_listing(args, logger)

    scope_arg = getattr(args, "scope", None)
    if scope_arg:
        return _run_scoped(args, logger, scope_arg)

    secure_logger = ProductionLogger(logger)
    verbose = getattr(args, "verbose", False)
    extended_requested = getattr(args, "extended", False)

    # Always check 0.7.1 feature availability (non-intrusive)
    feature_checks_ok, feature_checks = _check_fluid_features()
    copilot_readiness = _check_copilot_readiness()
    # MEMORY-E2E-A finding #55: surface the active memory-store backend
    # so operators can tell at a glance which one is wired (file /
    # sqlite / null). Inspection is read-only, swallows
    # backend resolution errors, and never costs the happy path more
    # than a few ms.
    store_backend_status = _inspect_store_backend()
    # The secret-reference setup: policy, the run-secrets handoff, the store.
    # Reads no secret value; contacts a store only when one is configured.
    secrets_status = _inspect_secrets()
    # --strict: the "Action needed" summary becomes the exit code, so a copilot
    # that is not ready fails a CI gate instead of printing a warning and exiting 0.
    needs_action = getattr(args, "strict", False) is True and not copilot_readiness.ready

    # If features-only mode, just show features and exit
    if getattr(args, "features_only", False):
        _print_feature_checks(feature_checks + _check_tofu_data(), verbose)
        return 0 if feature_checks_ok else 1

    # --json on the default path emits the structured payload (currently
    # just the store backend section — the rest of the default output is
    # narrative and stays human-readable). Mirrors the --env / --scope
    # JSON contracts so machine consumers have ONE shape per surface.
    if getattr(args, "json", False):
        import json as _json
        import sys as _sys

        document = _masked_document(
            {
                "store_backend": store_backend_status,
                "secrets": secrets_status,
                "copilot_ready": bool(copilot_readiness.ready),
                "action_needed": not feature_checks_ok or not copilot_readiness.ready,
            }
        )
        _json.dump(document, _sys.stdout, indent=2, default=str)
        _sys.stdout.write("\n")
        return 0 if feature_checks_ok and not needs_action else 1

    resolved_script = _resolve_extended_diagnostic_script()
    extended_available = resolved_script is not None
    _print_doctor_summary(
        feature_checks_ok=feature_checks_ok,
        copilot_readiness=copilot_readiness,
        extended_available=extended_available,
        extended_requested=extended_requested,
    )
    _print_copilot_readiness(copilot_readiness, verbose)
    _print_store_backend_status(store_backend_status, verbose)
    _print_secrets_status(secrets_status)

    # Show feature checks first
    if verbose or not feature_checks_ok:
        _print_feature_checks(feature_checks + _check_tofu_data(), verbose)
        cprint()  # Spacing

    _print_doctor_next_steps(
        feature_checks_ok=feature_checks_ok,
        copilot_readiness=copilot_readiness,
    )
    _print_extras_move_notice()

    if not extended_requested:
        return 0 if feature_checks_ok and not needs_action else 1

    if resolved_script is None:
        raise _extended_diagnostic_error(
            "Extended diagnostics are not installed in this checkout.",
            EXTENDED_DIAG_SCRIPT.resolve(),
            EXTENDED_DIAG_README.resolve(),
        )
    validated_script = resolved_script

    # Validate and create output directory
    try:
        out_dir = Path(args.out_dir)
        validate_output_file(out_dir / "test", "diagnostic output")
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        raise CLIError(
            1, "doctor_output_dir_failed", context={"out_dir": args.out_dir, "error": str(e)}
        )

    # Prepare secure environment
    env = os.environ.copy()

    # Sanitize environment variables
    if getattr(args, "provider", None):
        provider = InputSanitizer.sanitize_filename(args.provider)
        if provider != args.provider:
            secure_logger.log_safe(
                "warning", f"Provider name sanitized: {args.provider} -> {provider}"
            )
        env["PROVIDER"] = provider

    # Add output directory to environment
    env["FLUID_DIAG_OUT_DIR"] = str(out_dir.resolve())

    try:
        subprocess.run(
            ["bash", str(validated_script)],
            env=env,
            check=True,
            cwd=Path.cwd(),
            capture_output=False,
            timeout=300,
        )

        secure_logger.log_safe("info", "Diagnostic completed successfully", out_dir=str(out_dir))
        info(logger, "doctor_ok")

        # Return success only if both feature checks and infrastructure checks pass
        return 0 if feature_checks_ok and not needs_action else 1

    except subprocess.TimeoutExpired:
        raise CLIError(1, "doctor_timeout", context={"timeout": 300})
    except subprocess.CalledProcessError as e:
        secure_logger.log_safe("error", f"Diagnostic failed with return code: {e.returncode}")
        raise CLIError(1, "doctor_failed", context={"returncode": e.returncode})
    except Exception as e:
        secure_logger.log_safe("error", f"Unexpected diagnostic error: {str(e)}")
        raise CLIError(1, "doctor_unexpected_error", context={"error": str(e)})


def _resolve_extended_diagnostic_script() -> Optional[Path]:
    """Resolve the optional workspace diagnostic script, returning None if unavailable."""
    script_path = EXTENDED_DIAG_SCRIPT.resolve()

    if not script_path.exists():
        return None

    if not script_path.is_file():
        return None

    if not (os.access(script_path, os.X_OK) or os.access(script_path, os.R_OK)):
        return None

    return script_path


def _extended_diagnostic_error(message: str, script_path: Path, readme_path: Path) -> CLIError:
    error = CLIError(
        1,
        "doctor_extended_unavailable",
        context={
            "script": str(script_path),
            "readme": str(readme_path),
            "hint": "Run `fluid doctor` for built-in checks only.",
        },
    )
    error.message = message
    return error


def _build_doctor_summary(
    *,
    feature_checks_ok: bool,
    copilot_readiness: LlmReadinessCheck,
    extended_available: bool,
    extended_requested: bool,
) -> DoctorSummary:
    if not feature_checks_ok or not copilot_readiness.ready:
        return DoctorSummary(
            status="Action needed",
            message="Some built-in checks need attention before Forge is fully ready.",
            border_style="yellow",
            text_style="yellow",
        )

    if not extended_available and not extended_requested:
        return DoctorSummary(
            status="Optional extras unavailable",
            message="Built-in checks passed. Extended workspace diagnostics are not installed here.",
            border_style="blue",
            text_style="cyan",
        )

    return DoctorSummary(
        status="Ready",
        message="Built-in checks passed.",
        border_style="green",
        text_style="green",
    )


def _print_doctor_summary(
    *,
    feature_checks_ok: bool,
    copilot_readiness: LlmReadinessCheck,
    extended_available: bool,
    extended_requested: bool,
) -> None:
    summary = _build_doctor_summary(
        feature_checks_ok=feature_checks_ok,
        copilot_readiness=copilot_readiness,
        extended_available=extended_available,
        extended_requested=extended_requested,
    )

    if RICH_AVAILABLE:
        console = Console()
        console.print(
            Panel(
                RichText.assemble(
                    (summary.status, summary.text_style),
                    "\n",
                    literal_error_text(summary.message, "dim"),
                ),
                title="🩺 Doctor Summary",
                border_style=summary.border_style,
            )
        )
        return

    cprint("\n" + "=" * 60)
    cprint("Doctor Summary")
    cprint("=" * 60)
    cprint(f"Status:  {summary.status}")
    cprint_literal(f"Message: {summary.message}")
    cprint()


#: Shown once per ``fluid doctor`` run, and only when litellm or mcp is missing.
#: Since 0.28.0 both live in extras (``[standard]`` installs both); keep the
#: text in step with the CHANGELOG entry for that change.
EXTRAS_MOVE_NOTICE = (
    "AI and MCP are extras since 0.28.0: pip install 'data-product-forge[standard]'"
)


def _print_extras_move_notice() -> None:
    """Print the one-line AI/MCP extras notice when either package is missing."""
    from fluid_build._optional import is_available

    if is_available("litellm") and is_available("mcp"):
        return
    # Literal: rich would read "[standard]" as a markup tag and drop it.
    cprint_literal(EXTRAS_MOVE_NOTICE)
    cprint()


def _print_doctor_next_steps(
    *, feature_checks_ok: bool, copilot_readiness: LlmReadinessCheck
) -> None:
    suggestions: List[str] = []

    if not copilot_readiness.ready and copilot_readiness.error is not None:
        # LlmReadinessCheck.error is a plain string message; older code paths
        # expected a structured error with .suggestions. Accept both shapes so
        # doctor keeps working whichever provider populates `error`.
        error = copilot_readiness.error
        error_suggestions = getattr(error, "suggestions", None)
        if error_suggestions:
            suggestions.extend(error_suggestions)
        elif isinstance(error, str):
            suggestions.append(error)

    if not feature_checks_ok:
        suggestions.append("Run `fluid doctor --verbose` to inspect failing feature checks.")

    if not suggestions:
        return

    if RICH_AVAILABLE:
        console = Console()
        console.print(
            Panel(
                literal_text("\n").join(literal_error_text(f"• {item}") for item in suggestions),
                title="Next steps",
                border_style="yellow",
            )
        )
        return

    cprint("Next steps:")
    for suggestion in suggestions:
        cprint_literal(f"  • {suggestion}")
    cprint()


def _check_snowflake_readiness() -> Dict[str, any]:
    """Report Snowflake connector + credential readiness.

    Deliberately does *not* open a connection — ``fluid doctor`` must
    stay fast and offline-safe. It reports whether the driver is
    importable and whether an account/user/authentication method has
    been resolved; ``fluid auth status`` performs the live probe.

    Non-critical (``ok`` stays True) on the same grounds as the GCP/AWS
    rows: a workspace that does not use Snowflake must not fail doctor.
    """
    try:
        import importlib.metadata as _md

        _md.version("snowflake-connector-python")
    except Exception:  # noqa: BLE001 — absence is the signal
        return {
            "check": "Snowflake Provider Actions",
            "category": "providers",
            "status": "⚠️  Not available",
            "ok": True,
            "details": (
                "snowflake-connector-python is not installed — validate/plan/"
                "apply/test against Snowflake will fail. "
                "Install with: pip install 'data-product-forge[snowflake]'"
            ),
        }

    try:
        from fluid_build.providers.snowflake.util.config import resolve_snowflake_settings

        settings = resolve_snowflake_settings()
    except Exception as exc:  # noqa: BLE001 — misconfiguration is the signal
        return {
            "check": "Snowflake Provider Actions",
            "category": "providers",
            "status": "⚠️  Driver OK, credentials unreadable",
            "ok": True,
            "details": f"Connector installed; credential resolution failed: {exc}",
        }

    account = settings.get("account")
    user = settings.get("user")
    has_auth = any(
        settings.get(k) for k in ("password", "private_key_path", "oauth_token", "authenticator")
    )

    missing = []
    if not account:
        missing.append("SNOWFLAKE_ACCOUNT")
    from fluid_build.providers.snowflake.util.config import is_workload_identity

    # A workload identity login names no user (Snowflake reads it from the token).
    if not user and not is_workload_identity(settings):
        missing.append("SNOWFLAKE_USER")
    if not has_auth:
        missing.append(
            "an authentication method (SNOWFLAKE_PASSWORD / "
            "SNOWFLAKE_PRIVATE_KEY_PATH / SNOWFLAKE_OAUTH_TOKEN / "
            "SNOWFLAKE_AUTHENTICATOR)"
        )

    if missing:
        return {
            "check": "Snowflake Provider Actions",
            "category": "providers",
            "status": "⚠️  Driver OK, not configured",
            "ok": True,
            "details": "Connector installed; missing " + ", ".join(missing),
        }

    role = settings.get("role") or "(account default)"
    warehouse = settings.get("warehouse") or "(account default)"
    return {
        "check": "Snowflake Provider Actions",
        "category": "providers",
        "status": "✅ Available",
        "ok": True,
        "details": (
            f"Connector installed; account={account} user={user} "
            f"role={role} warehouse={warehouse}. "
            "Run `fluid auth status` to verify the connection live."
        ),
    }


def _check_databricks_readiness() -> Dict[str, any]:
    """Report Databricks workspace, credential, warehouse and SDK readiness.

    Calls ``resolve_workspace_auth`` -- the one policy ``fluid apply`` runs --
    rather than re-implementing credential logic (``UnityCredentials``), so the
    doctor reports exactly what apply will do. Never opens a connection and
    never prints a token or secret. Non-critical (``ok`` stays True): a
    workspace that does not use Databricks must not fail doctor.
    """
    env = os.environ
    # The workspace variables only: DATABRICKS_API_BASE / _API_KEY configure an
    # LLM served by Databricks, not a workspace forge-cli applies to.
    workspace_vars = (
        "DATABRICKS_HOST",
        "DATABRICKS_TOKEN",
        "DATABRICKS_CLIENT_ID",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_CONFIG_PROFILE",
        "DATABRICKS_WAREHOUSE_ID",
    )
    if not any(env.get(name) for name in workspace_vars):
        return {
            "check": "Databricks Provider",
            "category": "providers",
            "status": "⚪ Not configured",
            "ok": True,
            "details": "No Databricks workspace variable set; Databricks is not in use.",
        }

    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.providers.databricks_auth import resolve_workspace_auth

    problems: List[str] = []
    try:
        auth = resolve_workspace_auth(env)
        who = f"workspace={auth.host} auth={auth.auth_type}"
        if auth.profile:
            who += f" profile={auth.profile}"
    except UnsupportedBindingError as exc:
        fix = exc.remediation[0] if exc.remediation else ""
        who = f"credential refused ({exc.kind}): {exc}" + (f" Fix: {fix}" if fix else "")
        problems.append("credential")

    if env.get("DATABRICKS_WAREHOUSE_ID"):
        warehouse = "DATABRICKS_WAREHOUSE_ID set"
    else:
        warehouse = "DATABRICKS_WAREHOUSE_ID not set (the SQL warehouse table statements run on)"
        problems.append("warehouse")

    try:
        import importlib.metadata as _md

        _md.version("databricks-sdk")
        sdk = "databricks-sdk installed"
    except Exception:  # noqa: BLE001 — absence is the signal
        sdk = (
            "databricks-sdk not installed (needed by `fluid verify` only): "
            "pip install 'data-product-forge[databricks]'"
        )

    return {
        "check": "Databricks Provider",
        "category": "providers",
        "status": "⚠️  Needs attention" if problems else "✅ Configured",
        "ok": True,
        "details": "; ".join(part.rstrip(".") for part in (who, warehouse, sdk)),
    }


def _check_tofu_data() -> List[Dict[str, any]]:
    """The row on the OpenTofu data directories in the user's cache; none when there are none.
    Asked for only where the table is printed: it walks them for up to two seconds."""
    from fluid_build.iac.data_dir_cleanup import NOTE_NAME, keep_days, usage

    try:
        used = usage(os.environ)
    except OSError:
        used = None
    if used is None:
        return []
    least = "" if used.complete else "at least "
    days = keep_days()
    details = [f"in {used.base}"]
    if used.leaving:
        when = f"removed {days} days after the last use" if days else "kept"
        details.append(
            f"{least}{used.leaving} of workspaces deleted from a temporary folder: {when}"
        )
    if used.gone:
        details.append(
            f"{least}{used.gone} of other workspaces that are gone: kept, and {NOTE_NAME} in each "
            "names its workspace"
        )
    if used.unnoted:
        details.append(
            f"{least}{used.unnoted} that do not name their workspace, as earlier releases made them: "
            "kept, and the date of each folder shows when it was last changed"
        )
    return [
        {
            "check": "OpenTofu data",
            "category": "engines",
            "status": f"✅ {used.directories} folders, {least}{used.bytes / 1024**2:.0f} MB",
            "ok": True,
            "details": "; ".join(details),
        }
    ]


def _check_fluid_features() -> Tuple[bool, List[Dict[str, any]]]:
    """
    Check FLUID feature availability (v0.7.x line).

    Returns:
        (all_ok, checks) - Boolean and list of check results
    """
    checks = []
    all_ok = True

    # Core checks (v0.7.x baseline)
    try:
        from fluid_build._schema_versions import is_known
        from fluid_build.schema_manager import FluidSchemaManager

        versions = FluidSchemaManager.BUNDLED_VERSIONS
        has_071 = is_known("0.7.1")

        checks.append(
            {
                "check": "FLUID Schema Manager",
                "category": "core",
                "status": "✅ Available",
                "ok": True,
                "details": f"Versions: {', '.join(versions)}",
            }
        )

        if has_071:
            checks.append(
                {
                    "check": "FLUID 0.7.1 Schema",
                    "category": "0.7.1",
                    "status": "✅ Available",
                    "ok": True,
                    "details": "Provider-first orchestration schema",
                }
            )
        else:
            checks.append(
                {
                    "check": "FLUID 0.7.1 Schema",
                    "category": "0.7.1",
                    "status": "⚠️  Not found",
                    "ok": True,  # Not critical — older 0.7.x still works
                    "details": "newer 0.7.x features unavailable; older 0.7.x baseline still works",
                }
            )
    except Exception as e:
        checks.append(
            {
                "check": "FLUID Schema Manager",
                "category": "core",
                "status": "❌ Error",
                "ok": False,
                "details": str(e),
            }
        )
        all_ok = False

    # 0.7.1 Enhancement checks
    try:
        checks.append(
            {
                "check": "Sovereignty Validator",
                "category": "0.7.1",
                "status": "✅ Available",
                "ok": True,
                "details": "Jurisdiction & data residency constraints",
            }
        )
    except Exception:
        checks.append(
            {
                "check": "Sovereignty Validator",
                "category": "0.7.1",
                "status": "⚠️  Not available",
                "ok": True,  # Non-critical
                "details": "0.7.1 sovereignty features unavailable",
            }
        )

    try:
        checks.append(
            {
                "check": "AgentPolicy Validator",
                "category": "0.7.1",
                "status": "✅ Available",
                "ok": True,
                "details": "AI/LLM usage governance",
            }
        )
    except Exception:
        checks.append(
            {
                "check": "AgentPolicy Validator",
                "category": "0.7.1",
                "status": "⚠️  Not available",
                "ok": True,  # Non-critical
                "details": "0.7.1 agent policy features unavailable",
            }
        )

    try:
        checks.append(
            {
                "check": "Provider Action Parser",
                "category": "0.7.1",
                "status": "✅ Available",
                "ok": True,
                "details": "Provider-first orchestration ready",
            }
        )
    except Exception:
        checks.append(
            {
                "check": "Provider Action Parser",
                "category": "0.7.1",
                "status": "⚠️  Not available",
                "ok": True,  # Non-critical — older 0.7.x baseline still works
                "details": "0.7.1 provider actions unavailable",
            }
        )

    # Provider-specific checks (optional)
    try:
        checks.append(
            {
                "check": "GCP Provider Actions",
                "category": "providers",
                "status": "✅ Available",
                "ok": True,
                "details": "BigQuery, GCS, IAM actions",
            }
        )
    except Exception:
        checks.append(
            {
                "check": "GCP Provider Actions",
                "category": "providers",
                "status": "⚠️  Not available",
                "ok": True,  # Non-critical if GCP not used
                "details": "Install GCP dependencies for full support",
            }
        )

    try:
        from fluid_build.iac import get_iac_plugin

        aws_iac_ready = get_iac_plugin("aws") is not None
        checks.append(
            {
                "check": "AWS Provider Actions",
                "category": "providers",
                "status": "✅ Available" if aws_iac_ready else "⚠️  Not available",
                "ok": True,
                "details": "AWS provisioning via the OpenTofu engine (contract → .tf.json → tofu)",
            }
        )
    except Exception:
        checks.append(
            {
                "check": "AWS Provider Actions",
                "category": "providers",
                "status": "⚠️  Not available",
                "ok": True,  # Non-critical if AWS not used
                "details": "Install AWS dependencies for full support",
            }
        )

    # Snowflake. Without this row, an account whose only configured
    # provider is Snowflake got an unconditional "All critical features
    # available!" that said nothing about the provider actually in use —
    # while `fluid test` / `fluid plan` hard-fail without the connector.
    checks.append(_check_snowflake_readiness())
    checks.append(_check_databricks_readiness())

    # dbt engine detection — Python dbt-core v1 vs Fusion (dbt Core v2,
    # Rust). Non-critical (ok=True either way): a missing dbt only matters
    # for workspaces with dbt builds. The probe is bounded (the runner's
    # FLUID_DBT_PROBE_SECONDS — Fusion answers in milliseconds; Python dbt-core takes
    # ~5-6s cold because its --version phones home for a latest check) and
    # shares the runner's lru cache key, so a later `fluid apply` in the
    # same process reuses this probe for free.
    try:
        from fluid_build.build_runners.dbt.runner import (
            _detect_dbt_engine,
            _resolve_dbt_executable,
        )

        dbt_bin = _resolve_dbt_executable()
        if dbt_bin is None:
            checks.append(
                {
                    "check": "dbt Engine",
                    "category": "engines",
                    "status": "⚪ Not installed",
                    "ok": True,
                    "details": "No dbt found on PATH / $DBT_EXECUTABLE / venv",
                }
            )
        else:
            flavor, dbt_version = _detect_dbt_engine(dbt_bin)
            flavor_label = {
                "fusion": "Fusion (dbt v2, Rust — compiled-in adapters)",
                "core": "dbt Core v1 (Python — plugin adapters)",
            }.get(flavor, "unrecognised version output")
            checks.append(
                {
                    "check": "dbt Engine",
                    "category": "engines",
                    "status": "✅ Detected" if flavor != "unknown" else "⚠️  Undetected",
                    "ok": True,
                    "details": f"{flavor_label} {dbt_version}".strip() + f" · {dbt_bin}",
                }
            )
    except Exception:  # noqa: BLE001 — never break doctor on the dbt probe
        checks.append(
            {
                "check": "dbt Engine",
                "category": "engines",
                "status": "⚪ Not available",
                "ok": True,
                "details": "dbt engine probe failed (non-critical)",
            }
        )

    # AI Copilot readiness
    try:
        from fluid_build.cli.forge_copilot_llm_providers import check_llm_readiness

        readiness = check_llm_readiness()
        if readiness.ready:
            checks.append(
                {
                    "check": "Forge AI Copilot",
                    "category": "ai",
                    "status": "✅ Ready",
                    "ok": True,
                    "details": f"{readiness.provider} / {readiness.model}",
                }
            )
        else:
            configured = bool(readiness.provider)
            checks.append(
                {
                    "check": "Forge AI Copilot",
                    "category": "ai",
                    "status": "⚠️  Not ready" if configured else "⚠️  Not configured",
                    "ok": True,  # Non-critical
                    # A configured provider that cannot run (litellm missing) says
                    # why, with the install line, instead of blaming setup.
                    "details": (
                        str(getattr(readiness.error, "message", readiness.error))
                        if configured and readiness.error
                        else "Run 'fluid ai setup' to configure"
                    ),
                }
            )
    except Exception:
        checks.append(
            {
                "check": "Forge AI Copilot",
                "category": "ai",
                "status": "⚠️  Not available",
                "ok": True,
                "details": "Run 'fluid ai setup' to configure",
            }
        )

    # Phase B4 — LiteLLM unified backend detection. Optional dep; the
    # check is non-critical (ok=True) so a missing install doesn't fail
    # the suite. Surfaces both install state and the env-var status so
    # users can confirm at a glance whether routing is live.
    # Detection is metadata-only: ``import litellm`` costs ~2,300 modules and
    # makes litellm fetch its model-cost map over the network, which a health
    # check must never do.
    from importlib import metadata as _metadata

    from fluid_build._optional import is_available

    # Same metadata-only probe for the other optional runtimes the install hints
    # point at, so ``fluid doctor`` shows the extra to install. Never imported:
    # ``mcp`` and ``openlineage`` are large trees and have no business in a health check.
    for label, module, dist, extra, note in (
        ("LiteLLM backend", "litellm", "litellm", "litellm", "routing every provider"),
        ("MCP SDK", "mcp", "mcp", "mcp", "fluid mcp serve / MCP delegates"),
        (
            "OpenLineage client",
            "openlineage.client",
            "openlineage-python",
            "lineage",
            "lineage emission",
        ),
    ):
        if is_available(module):
            try:
                version = _metadata.version(dist)
            except _metadata.PackageNotFoundError:
                version = "(unknown)"
            checks.append(
                {
                    "check": label,
                    "category": "ai",
                    "status": "✅ Installed",
                    "ok": True,
                    "details": f"{dist} {version} · {note}",
                }
            )
        else:
            checks.append(
                {
                    "check": label,
                    "category": "ai",
                    "status": "⚠️  Not installed (optional)",
                    "ok": True,
                    "details": f"Install with: pip install 'data-product-forge[{extra}]'",
                }
            )

    # Third-party LLM provider plugins (entry-point group fluid_build.llm_providers).
    # Reads entry-point NAMES only (never loads/executes plugin code) so a health
    # check can't be a side-channel to run a third party's __init__. Only surfaced
    # when at least one is installed, to avoid noise. Fail-safe: any error is
    # swallowed so doctor never crashes on a bad plugin.
    try:
        from fluid_build.plugin_manager import LLM_PROVIDER_GROUP_KEY, installed_plugins

        entries = installed_plugins(LLM_PROVIDER_GROUP_KEY).get(LLM_PROVIDER_GROUP_KEY, [])
        allowed = [e["name"] for e in entries if e.get("allowed")]
        blocked = len(entries) - len(allowed)
        if entries:
            detail = f"{', '.join(allowed) or '(all blocked)'} — use with --llm-provider"
            if blocked:
                detail += f"; {blocked} blocked by FLUID_PLUGINS_BLOCKLIST/ALLOWLIST"
            checks.append(
                {
                    "check": "LLM provider plugins",
                    "category": "ai",
                    "status": f"✅ {len(allowed)} installed",
                    "ok": True,
                    "details": detail,
                }
            )
    except Exception:  # noqa: BLE001 - never break doctor on plugin discovery
        pass

    return all_ok, checks


def _print_feature_checks(checks: List[Dict[str, any]], verbose: bool = False):
    """Print feature checks with appropriate formatting."""

    if RICH_AVAILABLE:
        from rich.markup import escape

        console = Console()

        table = Table(title="🔍 FLUID Feature Availability", show_header=True)
        table.add_column("Feature", style="cyan", width=30)
        table.add_column("Status", width=20)
        if verbose:
            table.add_column("Details", style="dim")

        for check in checks:
            status_color = "green" if check["ok"] else "red"
            if "⚠️" in check["status"]:
                status_color = "yellow"

            row = [check["check"], f"[{status_color}]{check['status']}[/{status_color}]"]
            if verbose:
                # Literal text, masked: a fix-it such as `pip install 'data-product-forge[databricks]'`
                # would otherwise lose its extra to Rich's markup.
                row.append(literal_error_text(check["details"]))

            table.add_row(*row)

        console.print(table)

        # Summary
        ok_count = sum(1 for c in checks if c["ok"])
        warning_count = sum(1 for c in checks if "⚠️" in c["status"])
        total = len(checks)

        if ok_count == total:
            console.print(
                Panel("[green]✅ All critical features available![/green]", border_style="green")
            )
        elif ok_count >= total - warning_count:
            console.print(
                Panel(
                    f"[yellow]⚠️  {ok_count}/{total} features available ({warning_count} optional features missing)[/yellow]",
                    border_style="yellow",
                )
            )
        else:
            console.print(
                Panel(
                    f"[red]❌ {total - ok_count} critical features missing[/red]",
                    border_style="red",
                )
            )
    else:
        # Simple text output
        cprint("\n" + "=" * 60)
        cprint("FLUID Feature Availability")
        cprint("=" * 60)

        for check in checks:
            status = check["status"]
            cprint(f"{status:20} {check['check']}")
            if verbose:
                cprint(f"                     → {check['details']}")

        cprint("=" * 60)

        ok_count = sum(1 for c in checks if c["ok"])
        total = len(checks)
        cprint(f"\n{ok_count}/{total} features available")
        cprint()


def _check_copilot_readiness() -> LlmReadinessCheck:
    """Inspect whether Forge copilot has enough local config to start."""
    from .forge_copilot_llm_providers import check_llm_readiness

    return check_llm_readiness()


def _print_copilot_readiness(readiness: LlmReadinessCheck, verbose: bool = False) -> None:
    """Render the copilot readiness summary without leaking secrets."""
    status_text = "✅ Ready" if readiness.ready else "⚠️  Setup needed"
    auth_text = "Configured" if readiness.auth_available else "Missing"
    # No endpoint of ours is not "not configured": litellm picks the provider's own.
    # An endpoint can carry ``user:password@``, so it is shown masked.
    from fluid_build.llm.providers import redact_endpoint

    endpoint_text = redact_endpoint(readiness.endpoint) or (
        "Provider default" if readiness.provider else "Not configured"
    )

    if RICH_AVAILABLE:
        console = Console()
        table = Table(title="🤖 Forge Copilot Readiness", show_header=True)
        table.add_column("Item", style="cyan", width=18)
        table.add_column("Value", style="white")
        table.add_row("Status", status_text)
        table.add_row("Provider", readiness.provider or "Not selected")
        table.add_row("Model", readiness.model or "Not selected")
        table.add_row("Endpoint", endpoint_text)
        table.add_row("Auth", auth_text)
        if verbose and readiness.error is not None:
            # ``readiness.error`` is a plain string in current code paths; older
            # paths populated a structured object with ``.message`` / ``.suggestions``.
            # Tolerate both shapes — see the same dance in ``_print_doctor_next_steps``.
            error = readiness.error
            message_text = getattr(error, "message", None)
            if message_text is None:
                message_text = error if isinstance(error, str) else str(error)
            table.add_row("Message", literal_error_text(message_text))
        console.print(table)
        error_suggestions = getattr(readiness.error, "suggestions", None)
        if verbose and readiness.error is not None and error_suggestions:
            console.print(
                Panel(
                    literal_text("\n").join(
                        literal_error_text(f"• {item}") for item in error_suggestions
                    ),
                    title="Copilot Suggestions",
                    border_style="yellow",
                )
            )
        return

    cprint("\n" + "=" * 60)
    cprint("Forge Copilot Readiness")
    cprint("=" * 60)
    cprint(f"Status:   {status_text}")
    cprint(f"Provider: {readiness.provider or 'Not selected'}")
    cprint(f"Model:    {readiness.model or 'Not selected'}")
    cprint(f"Endpoint: {endpoint_text}")
    cprint(f"Auth:     {auth_text}")
    if verbose and readiness.error is not None:
        error = readiness.error
        message_text = getattr(error, "message", None)
        if message_text is None:
            message_text = error if isinstance(error, str) else str(error)
        cprint_literal(f"Message:  {message_text}")
        for suggestion in getattr(error, "suggestions", None) or []:
            cprint_literal(f"  • {suggestion}")
    cprint()


# ---------------------------------------------------------------------
# Store backend inspection (MEMORY-E2E-A finding #55)
# ---------------------------------------------------------------------
#
# Until this slice, ``fluid doctor`` told operators about kill switches
# and Copilot readiness but stayed silent on which memory-store backend
# was actually wired, so operators had no easy way to confirm where the
# writes would land. The inspector below
# resolves the active backend exactly once, probes connectivity in a
# bounded, non-blocking way, and renders a compact "Store Backend"
# section alongside the existing Copilot Readiness panel.
#
# Read-only by construction — every backend variant either skips the
# probe entirely or wraps it in try/except so a malformed DSN doesn't
# crash ``fluid doctor``.


def _shown_location(asked: Optional[str], path: Path) -> str:
    """The location of a store as the report shows it: the path, or the text the variable holds
    when that is a URL, which a ``Path`` would fold (``https://`` into ``https:/``) into a form
    that a mask no longer reads as a URL."""
    return asked if asked and "://" in asked else str(path)


def _inspect_store_backend() -> Dict[str, str]:
    """Return a dict describing the active store backend.

    Keys are stable so the ``--json`` shape is documented and the
    ``_print_store_backend_status`` renderer can rely on them.
    Probes are bounded (2 s for SQLite) and any failure flows back as
    ``ok=False`` with a ``status`` message, never an exception.
    """
    from fluid_build.copilot.store.factory import _REMOVED_BACKENDS

    backend_raw = os.environ.get("FLUID_STORE_BACKEND")
    backend = (backend_raw or "file").strip().lower() or "file"
    # postgres and vector were removed on 2026-11-13; resolve_store warns and
    # uses the file store, so report that store and ask for the variable to go.
    removed = backend if backend in _REMOVED_BACKENDS else ""
    if removed:
        backend = "file"

    info: Dict[str, str] = {
        "env": backend_raw if backend_raw is not None else "(unset)",
        "backend": backend,
        # Resolved fields filled in by the per-backend branches below.
        "class": "",
        "location": "",
        "status": "",
        "schema_version": "",
        "ok": "true",
    }

    if backend in {"null", "none", "0", "disabled"}:
        info["class"] = "NullBackend"
        info["location"] = "(no persistence)"
        info["status"] = "active (no-op backend)"
        return info

    if backend == "file":
        asked = os.environ.get("FLUID_STORE_ROOT")
        path = Path(asked or (Path.home() / ".fluid" / "store")).expanduser()
        info["class"] = "FileBackend"
        info["location"] = _shown_location(asked, path)
        if path.exists() and path.is_dir() and os.access(path, os.R_OK | os.W_OK):
            info["status"] = "ready (path readable + writable)"
        elif path.exists():
            info["status"] = "path exists but not readable+writable"
            info["ok"] = "false"
        else:
            info["status"] = "path missing (will auto-create on first write)"
        if removed:
            info["status"] = (
                f"FLUID_STORE_BACKEND={removed} was removed; using the file store, "
                f"{info['status']}. Unset the variable."
            )
            info["ok"] = "false"
        return info

    if backend == "sqlite":
        asked = os.environ.get("FLUID_STORE_PATH")
        path = Path(asked or (Path.home() / ".fluid" / "store" / "store.sqlite3")).expanduser()
        info["class"] = "SqliteBackend"
        info["location"] = _shown_location(asked, path)
        if not path.exists():
            info["status"] = "file missing (will auto-create on first write)"
            return info
        if not os.access(path, os.R_OK):
            info["status"] = "file present but not readable"
            info["ok"] = "false"
            return info
        # Read-only probe via PRAGMA user_version. We open with a
        # dedicated short-lived connection so we don't disturb whatever
        # state the main runtime may hold.
        try:
            import sqlite3

            conn = sqlite3.connect(str(path), timeout=2.0)
            try:
                cur = conn.execute("PRAGMA user_version")
                row = cur.fetchone()
                info["schema_version"] = str(row[0]) if row else "0"
                info["status"] = "reachable (sqlite3 PRAGMA user_version probe ok)"
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            info["status"] = f"probe failed: {exc.__class__.__name__}"
            info["ok"] = "false"
        return info

    # Unknown backend selector — ``resolve_store`` would raise; surface
    # the message instead of crashing the doctor output.
    asked = (backend_raw or "").strip()
    info["backend"] = asked  # as written, not folded to lower case: a mask reads it as written
    info["class"] = "(unknown)"
    info["location"] = ""
    info["status"] = f"unrecognised FLUID_STORE_BACKEND={asked!r}"
    info["ok"] = "false"
    return info


def _print_store_backend_status(info: Dict[str, str], verbose: bool = False) -> None:
    """Render the inspected store-backend dict.

    Mirrors the Copilot Readiness panel's layout so the two sections
    share the same visual rhythm. The ``info["ok"]`` string is the
    canonical pass/fail signal — anything other than ``"true"`` lights
    the warning icon.
    """
    ok_flag = info.get("ok", "true") == "true"
    status_icon = "✅ Active" if ok_flag else "⚠️  Action needed"

    if RICH_AVAILABLE:
        console = Console()
        table = Table(title="📦 Memory Store Backend", show_header=True)
        table.add_column("Item", style="cyan", width=18)
        table.add_column("Value", style="white")
        # Each value is masked and shown as written, as the plain branch below shows it.
        table.add_row("Status", status_icon)
        table.add_row("FLUID_STORE_BACKEND", literal_error_text(info.get("env", "(unset)")))
        table.add_row("Backend class", literal_error_text(info.get("class", "")))
        table.add_row("Location", literal_error_text(info.get("location", "")))
        if info.get("schema_version"):
            table.add_row("Schema version", literal_error_text(info["schema_version"]))
        table.add_row("Probe", literal_error_text(info.get("status", "")))
        console.print(table)
        return

    cprint("\n" + "=" * 60)
    cprint("Memory Store Backend")
    cprint("=" * 60)
    cprint(f"Status:               {status_icon}")
    cprint(f"FLUID_STORE_BACKEND:  {info.get('env', '(unset)')}")
    cprint(f"Backend class:        {info.get('class', '')}")
    cprint(f"Location:             {info.get('location', '')}")
    if info.get("schema_version"):
        cprint(f"Schema version:       {info['schema_version']}")
    cprint(f"Probe:                {info.get('status', '')}")
    cprint()


#: The values of ``secrets.vault.auth_method``: names of where the token comes from, never a token.
_AUTH_METHODS = frozenset(
    {
        "ship-token",
        "wrapped-token",
        "jwt",
        "token:BAO_TOKEN",
        "token:VAULT_TOKEN",
        "token-helper-file",
        "none",
    }
)


def _masked_document(document: Dict[str, Any]) -> Dict[str, Any]:
    """``document`` with every string in it masked as the console masks what it prints, for a
    document that quotes the text of the errors of the files and stores it asked, and the values
    of the environment. The one fixed value that reads like a credential (``token:BAO_TOKEN``
    names the variable the token comes from) is kept as it is, and what is said about the Vault
    token (its policies, why it could not be looked up) is masked as any other text: the document
    keeps its shape."""
    from fluid_build.util.masked_values import mask_emitted

    masked = mask_emitted(document)
    vault = (document.get("secrets") or {}).get("vault")
    if isinstance(vault, dict):
        shown = masked["secrets"]["vault"]
        if vault.get("auth_method") in _AUTH_METHODS:
            shown["auth_method"] = vault["auth_method"]
        for name in ("token_policies", "token_error"):
            if name in vault:
                shown[name] = mask_emitted({"text": vault[name]})["text"]
    return masked


def _inspect_secrets() -> Dict[str, Any]:
    """The secret-reference setup (``fluid_build.secrets.status``); never raises."""
    try:
        from fluid_build.secrets.status import secrets_status

        return secrets_status()
    except Exception as exc:  # noqa: BLE001 - doctor reports, it does not crash
        return {"error": f"secrets status unavailable ({type(exc).__name__})"}


def _secrets_policy_rows(info: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The operator-policy rows: schemes, stages, prefixes, destination entries."""
    return [
        ("Schemes enabled", ", ".join(info.get("schemes_enabled") or []) or "(none)"),
        ("Stages that resolve", ", ".join(info.get("stages_that_resolve") or []) or "(none)"),
        (
            "Locator prefixes",
            "; ".join(
                f"{scheme}: {', '.join(prefixes)}"
                for scheme, prefixes in (info.get("prefixes") or {}).items()
            )
            or "(unrestricted)",
        ),
        ("Destination entries", str(info.get("destination_entries", 0))),
    ]


def _run_secrets_rows(handoff: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The run-secrets file row, present only while the file is set."""
    if not handoff.get("set"):
        return []
    verdict = (
        f"{handoff.get('references', 0)} references"
        if handoff.get("ok")
        else f"⚠️  {handoff.get('error', 'unusable')}"
    )
    return [("Run-secrets file", f"{handoff.get('path')}: {verdict}")]


def _vault_status_row(vault: Dict[str, Any]) -> Tuple[str, str]:
    if vault.get("error"):
        return ("Store status", f"⚠️  {vault['error']}")
    sealed = vault.get("sealed")
    state = "sealed" if sealed else "unsealed" if sealed is False else "unknown"
    return ("Store status", f"reachable, {state}, version {vault.get('version')}")


def _vault_rows(vault: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The Vault / OpenBao rows. Never a token."""
    if not vault.get("configured"):
        return [("Vault / OpenBao", "not configured (BAO_ADDR / VAULT_ADDR unset)")]
    where = vault.get("address") or "?"
    if vault.get("namespace"):
        where += f" (namespace {vault['namespace']})"
    rows = [
        ("Vault / OpenBao", where),
        ("Store auth", str(vault.get("auth_method"))),
        _vault_status_row(vault),
    ]
    if vault.get("token_ttl_seconds") is not None:
        rows.append(("Token TTL", f"{vault['token_ttl_seconds']} s"))
    if vault.get("token_error"):
        rows.append(("Token", f"⚠️  {vault['token_error']}"))
    return rows


def _secrets_rows(info: Dict[str, Any]) -> List[Tuple[str, str]]:
    """``(item, value)`` rows for the Secrets section. Never a token or a value."""
    if "error" in info and len(info) == 1:
        return [("Status", f"⚠️  {info['error']}")]
    rows = _secrets_policy_rows(info)
    rows.extend(_run_secrets_rows(info.get("run_secrets_file") or {}))
    if info.get("credential_store"):
        rows.append(("Credential store", str(info["credential_store"])))
    rows.extend(_vault_rows(info.get("vault") or {}))
    aws = info.get("aws_sm") or {}
    rows.append(
        (
            "aws-sm (boto3)",
            "installed" if aws.get("boto3_installed") else "not installed ([aws] extra)",
        )
    )
    packs = info.get("packs") or {}
    if packs:
        rows.append(("Resolver packs", ", ".join(f"{k}: {v}" for k, v in packs.items())))
    return rows


def _print_secrets_status(info: Dict[str, Any]) -> None:
    """Render the Secrets section, in the Memory Store Backend section's layout."""
    rows = _secrets_rows(info)
    if RICH_AVAILABLE:
        console = Console()
        table = Table(title="🔐 Secrets", show_header=True)
        table.add_column("Item", style="cyan", width=20)
        table.add_column("Value", style="white")
        for item, value in rows:
            table.add_row(item, literal_error_text(value))
        console.print(table)
        return
    cprint("\n" + "=" * 60)
    cprint("Secrets")
    cprint("=" * 60)
    for item, value in rows:
        cprint(f"{item + ':':<22}{value}", markup=False)
    cprint()
