# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
FLUID Test Command — Live Data Contract Testing

Connects to actual deployed resources and validates that they match the FLUID
contract specification.  Inspired by the Data Contract CLI's ``test`` command
but integrated with Fluid's multi-provider ecosystem.

Checks performed:
- Contract schema syntax validation
- Provider connectivity
- Schema comparison (fields, types, nullability)
- Row-count / SLA thresholds
- Quality tests declared in the contract
- Metadata / governance completeness
- Drift detection (optional)

Output formats:
- Rich terminal table (default)
- Plain text
- JSON
- JUnit XML (for CI/CD integration)
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.cli.console import cprint, cprint_literal, literal_text, success, warning
from fluid_build.cli.console import error as console_error

from ._common import CLIError, write_report
from .core import FluidCLIError

# Rich imports (optional)
try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

from fluid_build.severity import is_error as _is_error_severity
from fluid_build.severity import is_warning as _is_warning_severity
from fluid_build.util.masked_values import mask_printed
from fluid_build.util.xml_text import make_readable

LOG = logging.getLogger("fluid.cli.test")
COMMAND = "test"

# Row outcomes for the results table. ``SKIP`` exists because a check
# that never ran must not render as a green tick — ``--no-data`` used to
# print "✅ Resource exists" for a table that does not exist.
_PASS, _WARN, _FAIL, _SKIP = "pass", "warn", "fail", "skip"

_ROW_ICON = {
    _PASS: "[green]✅[/green]",
    _WARN: "[yellow]⚠️[/yellow]",
    _FAIL: "[red]❌[/red]",
    _SKIP: "[dim]—[/dim]",
}


# ======================================================================
# Registration
# ======================================================================


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``fluid test`` command."""
    p = subparsers.add_parser(
        COMMAND,
        help="Test a FLUID contract against live data (schema, quality, SLAs)",
        description="""
        Connects to actual deployed resources and validates that they match
        the FLUID contract specification.

        Performs comprehensive checks:
        - Schema comparison (fields, types, nullability)
        - Row-count / SLA thresholds (freshness, completeness)
        - Quality tests declared in the contract
        - Metadata and governance completeness
        - Optional drift detection against historical results

        Supports all FLUID providers: aws, databricks, gcp, local, snowflake.
        """,
        epilog="""
Examples:
  # Test contract against live resources
  fluid test contract.fluid.yaml

  # Test with a specific environment overlay
  fluid test contract.fluid.yaml --env prod

  # Override detected provider
  fluid test contract.fluid.yaml --provider snowflake

  # Output JUnit XML for CI/CD
  fluid test contract.fluid.yaml --output junit --output-file results.xml

  # JSON output piped to jq
  fluid test contract.fluid.yaml --output json | jq '.summary'

  # Strict mode — warnings fail the build
  fluid test contract.fluid.yaml --strict

  # Enable drift detection
  fluid test contract.fluid.yaml --check-drift

  # Databricks: JUnit for Jenkins, plus one row per check in a Unity Catalog
  # table and an AI/BI dashboard over it
  fluid test contract.fluid.yaml --env databricks --output junit \
      --output-file results.xml --results-table ops.dq.fluid_test_results \
      --results-dashboard "/Workspace/Shared/fluid/Data quality" \
      --results-alert "/Workspace/Users/<ci identity>/fluid alerts"
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # --- positional ---
    p.add_argument(
        "contract",
        help="Path to contract.fluid.(yaml|json)",
    )

    # --- optional ---
    p.add_argument("--env", help="Environment overlay (dev/test/prod)")
    p.add_argument(
        "--provider", help="Override provider platform (aws, databricks, gcp, local, snowflake)"
    )
    p.add_argument("--project", help="Override project/account ID")
    p.add_argument("--region", help="Override region/location")

    p.add_argument(
        "--server",
        help="Provider connection string or identifier (e.g. Snowflake account locator)",
    )

    p.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Treat warnings as errors (exit 1 on any warning)",
    )

    p.add_argument(
        "--no-data",
        action="store_true",
        default=False,
        help="Skip live data validation (structure-only checks)",
    )

    # --- quality engine ---
    p.add_argument(
        "--engine",
        choices=["native", "soda"],
        default="native",
        help=(
            "Quality-check engine. The native and Soda engines read "
            "exposes[].contract.dq.rules[]; the native engine also runs "
            "contract.quality[] and contract.invariants[]. 'native' (default) runs "
            "forge's built-in quality gates. 'soda' renders the dq rules as SodaCL and "
            "shells out to a locally-installed `soda scan`; it exits non-zero "
            "if any declared rule has no SodaCL equivalent (quality[] and "
            "invariants[] included), so a gate it cannot run never reports green."
        ),
    )
    p.add_argument(
        "--datasource",
        help=(
            "Soda data-source name (required when --engine soda is set). "
            "Must match a datasource configured in your Soda configuration.yml."
        ),
    )
    p.add_argument(
        "--soda-config",
        help="Path to Soda configuration.yml (defaults to Soda's auto-discovery)",
    )

    # --- output ---
    p.add_argument(
        "--output",
        choices=["text", "json", "junit"],
        default="text",
        help="Output format (default: text)",
    )
    p.add_argument(
        "--output-file",
        help="Write report to file instead of stdout",
    )

    # --- caching: a table's schema is read live unless --cache is given ---
    p.add_argument(
        "--cache",
        action="store_true",
        help="Reuse a table schema read in the last --cache-ttl seconds; the report says so",
    )
    p.add_argument("--no-cache", dest="cache", action="store_false", help="Read live (the default)")
    p.add_argument("--cache-ttl", type=int, default=3600, help="With --cache, max age in seconds")
    p.add_argument("--cache-clear", action="store_true", help="Clear cache before running")
    p.set_defaults(cache=False)

    # --- drift ---
    p.add_argument(
        "--check-drift", action="store_true", help="Detect validation drift vs. historical results"
    )

    # --- publish test results ---
    p.add_argument(
        "--publish",
        metavar="URL",
        help=(
            "Publish test results to Data Mesh Manager / Entropy Data. "
            "URL should be the test-results endpoint, e.g. "
            "https://api.entropy-data.com/api/test-results"
        ),
    )

    # --- results table + dashboard (Databricks Unity Catalog) ---
    p.add_argument(
        "--results-table",
        metavar="CATALOG.SCHEMA.TABLE",
        help=(
            "Append this run's results to a Unity Catalog table, one row per check: each "
            "data-quality rule plus the schema, row-count and metadata checks (the same "
            "cases as --output junit, which still works beside it). The table is created "
            "if missing, in a schema you already have: forge never creates the catalog or "
            "the schema, and refuses the product's own schema. Signs in like `fluid apply` "
            "(DATABRICKS_HOST and a token or an OAuth client) and writes on "
            "DATABRICKS_WAREHOUSE_ID."
        ),
    )
    p.add_argument(
        "--results-dashboard",
        metavar="WORKSPACE_PATH",
        help=(
            "With --results-table: keep an AI/BI dashboard over that table at this "
            "workspace path, e.g. '/Workspace/Shared/fluid/Data quality' (the last part is "
            "its name). It shows each product's pass rate, the failing rules and the trend. "
            "Created on first use, found by its path afterwards and updated only when its "
            "definition changed (an edit made in the dashboard editor is replaced then); "
            "published without embedded credentials, so viewers need SELECT on the table."
        ),
    )
    p.add_argument(
        "--results-alert",
        metavar="WORKSPACE_FOLDER",
        help=(
            "With --results-table: keep one SQL alert per product and results table in this "
            "workspace folder, e.g. '/Workspace/Users/<ci identity>/fluid alerts'. It emails "
            "metadata.owner.email when the product's latest run has failed checks. Created on "
            "first use and updated when its definition changed (edits made in the workspace are "
            "replaced); an alert you paused stays paused. The owner must be a user of the "
            "workspace. The alert runs as the identity that runs fluid test, so use a folder only "
            "trusted identities can edit: forge refuses /Workspace/Shared and any folder every "
            "workspace user can edit or manage."
        ),
    )

    p.set_defaults(cmd=COMMAND, func=run)


def _write_results(
    report, contract, results_table: str, results_dashboard, results_alert=None
) -> None:
    """Append the run to the results table, then keep the dashboard and the alert over it.

    The two steps are independent: both run, the first failure is raised, and a later one
    is named on stderr."""
    from ._test_results_databricks import parse_results_table, write_results

    write_results(report, contract, results_table)
    failures = []
    if results_dashboard:
        from ._test_dashboard_databricks import ensure_dashboard

        try:
            ensure_dashboard(results_dashboard, parse_results_table(results_table))
        except CLIError as exc:
            failures.append(exc)
    if results_alert:
        from ._test_alert_databricks import ensure_alert

        try:
            ensure_alert(
                results_alert,
                parse_results_table(results_table),
                contract,
                product_id=report.contract_id,
            )
        except CLIError as exc:
            failures.append(exc)
    for later in failures[1:]:
        sys.stderr.write(f"Also failed: {later.event}\n")
    if failures:
        raise failures[0]


def _results_options(args: argparse.Namespace, contract_path: Path):
    """``(table, dashboard path, alert folder)`` of the results flags, checked before any test runs."""
    table = getattr(args, "results_table", None)
    dashboard = getattr(args, "results_dashboard", None)
    alert = getattr(args, "results_alert", None)
    _refuse_results_flag_combinations(args, table, dashboard, alert)
    if table:
        _check_results_table(table, contract_path)
    if dashboard:
        from ._test_dashboard_databricks import parse_dashboard_path

        parse_dashboard_path(dashboard)
    if alert:
        _check_results_alert(alert, contract_path, getattr(args, "env", None))
    return table, dashboard, alert


def _refuse_results_flag_combinations(
    args: argparse.Namespace, table: Optional[str], dashboard: Optional[str], alert: Optional[str]
) -> None:
    """Refuse a results flag that needs --results-table, or a table the run would leave empty."""
    for flag, value, event in (
        ("results_alert", alert, "test_results_alert_needs_table"),
        ("results_dashboard", dashboard, "test_results_dashboard_needs_table"),
    ):
        if value and not table:
            raise CLIError(
                2, event, {flag: value, "fix": "add --results-table CATALOG.SCHEMA.TABLE"}
            )
    if table and getattr(args, "engine", "native") == "soda":
        raise CLIError(
            2,
            "test_results_table_needs_native_engine",
            {
                "results_table": table,
                "why": "--results-table records the native engine's per-rule results",
                "fix": "drop --engine soda, or drop --results-table",
            },
        )
    if table and getattr(args, "no_data", False):
        raise CLIError(
            2,
            "test_results_table_needs_live_checks",
            {
                "results_table": table,
                "why": "--no-data runs no live check, so there would be no result to record",
                "fix": "drop --no-data, or drop --results-table",
            },
        )


def _check_results_table(table: str, contract_path: Path) -> None:
    """Parse the table name and refuse the product's own schema."""
    from ._test_results_databricks import parse_results_table, refuse_product_schema

    parsed = parse_results_table(table)
    # The product's own schema is refused here, before any statement runs, from
    # the contract as written; write_results checks again with the overlay applied.
    try:
        from fluid_build.loader import load_contract

        written = load_contract(contract_path)
    except Exception:  # noqa: BLE001 - an unreadable contract is the run's to report
        written = None
    if isinstance(written, dict):
        refuse_product_schema(parsed, written)


def _check_results_alert(alert: str, contract_path: Path, env: Optional[str]) -> None:
    """Check the alert folder, then the recipient and product id of the contract the run sees."""
    from ._common import load_contract_with_overlay
    from ._test_alert_databricks import parse_alert_folder, require_owner, require_product_id

    parse_alert_folder(alert)
    # The recipient and the product id are checked here, from the contract with the
    # --env overlay applied, so a missing address fails before any test runs; the
    # write step checks the run's own. A contract that does not load is the run's
    # to report.
    try:
        effective = load_contract_with_overlay(str(contract_path), env, logging.getLogger(__name__))
    except Exception:  # noqa: BLE001
        effective = None
    if not isinstance(effective, dict):
        return
    from .._contract_loader import resolve_contract_env_templates

    # The validator resolves {{ env.X }} the same way, so the address is the one
    # the run sees; an unset variable stays as written and is refused here.
    effective = resolve_contract_env_templates(effective)
    require_owner(effective, alert)
    require_product_id(effective, alert)


# ======================================================================
# Entry point
# ======================================================================


def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    """Execute ``fluid test``."""
    contract_path = Path(args.contract)
    if not contract_path.exists():
        # Same stable slug ``fluid validate`` raises for the identical
        # condition, so a CI log parser sees one identity for "the contract
        # file isn't there" rather than one slug per command.
        raise CLIError(1, "contract_file_not_found", {"path": str(contract_path)})

    # A malformed results flag fails before any check runs (or any compute starts).
    results_table, results_dashboard, results_alert = _results_options(args, contract_path)

    # Soda engine dispatch — generates SodaCL from the contract's quality
    # block and shells out to the user's installed `soda` binary. Skipped
    # when --engine native (the default).
    if getattr(args, "engine", "native") == "soda":
        return _run_soda_engine(args, contract_path, logger)

    # Import ContractValidator lazily to avoid circular deps
    from .contract_validation import ContractValidator

    validator = ContractValidator(
        contract_path=contract_path,
        env=getattr(args, "env", None),
        provider_name=getattr(args, "provider", None),
        project=getattr(args, "project", None),
        region=getattr(args, "region", None),
        strict=getattr(args, "strict", False),
        check_data=not getattr(args, "no_data", False),
        use_cache=getattr(args, "cache", False),
        cache_ttl=getattr(args, "cache_ttl", 3600),
        cache_clear=getattr(args, "cache_clear", False),
        track_history=True,
        check_drift=getattr(args, "check_drift", False),
        server=getattr(args, "server", None),
        logger=logger,
    )

    try:
        # Masked once, here: every renderer, file, publish and results table below reads
        # this copy, so none of them can print what the console would mask.
        report = mask_printed(validator.validate())
    except FluidCLIError as e:
        # A typed contract error (malformed YAML, missing file, unsupported
        # version) is an ordinary user error. Re-raise as a CLIError so the
        # entry point renders the five-field panel `fluid validate` already
        # renders for the same input, instead of the raw traceback
        # ``LOG.exception`` used to print unconditionally.
        LOG.debug("test_error", exc_info=True)
        context = dict(getattr(e, "context", None) or {})
        raise CLIError(1, e.event, context or {"error": str(e)})
    except CLIError:
        LOG.debug("test_error", exc_info=True)
        raise
    except Exception as e:
        # ``_errors.py``: "No raw stack traces in user-facing output unless
        # --debug is set." ``LOG.exception`` ignored that — it emits at ERROR
        # regardless of verbosity, so a malformed contract printed 73 lines
        # ending in a traceback with and without --debug alike.
        LOG.debug("test_error", exc_info=True)
        raise CLIError(1, "test_failed", {"error": str(e)})

    # --- output ---
    output_format = getattr(args, "output", "text")
    output_file = getattr(args, "output_file", None)

    if output_format == "json":
        _output_json(report, output_file)
    elif output_format == "junit":
        _output_junit(report, output_file)
    else:
        _output_rich(report, output_file)

    # --- publish test results to Data Mesh Manager ---
    publish_url = getattr(args, "publish", None)
    if publish_url:
        _publish_results(report, publish_url, logger)

    # --- results table + dashboard (Unity Catalog). After the report is out,
    # so a JUnit file exists even when the write fails. ---
    if results_table:
        _write_results(
            report, validator.contract or {}, results_table, results_dashboard, results_alert
        )

    # --- exit code ---
    if not report.is_valid():
        return 1
    if getattr(args, "strict", False) and report.get_warnings():
        console_error("Test failed: warnings treated as errors (--strict)")
        return 1
    return 0


# ======================================================================
# Output – Rich table (inspired by DCCLI)
# ======================================================================


def _output_rich(report, output_file: Optional[str] = None) -> None:
    """Render a Data-Contract-CLI-style test results table.

    Everything the contract supplies (its id, version and provider, every
    issue message) goes in through ``literal_text``, never as markup.
    Messages quote the contract verbatim: a JSON Schema ``pattern``
    (``^[a-z0-9][a-z0-9-]*[a-z0-9]$`` reached the operator as ``^*$``), an
    ``exposes[orders]`` path, an id. An id holding ``[/]`` raised
    ``MarkupError`` and the command died with a traceback.
    """
    if not RICH_AVAILABLE:
        _output_plain(report, output_file)
        return

    # A report file is written whole once it is rendered (``write_report``).
    rendered = io.StringIO()
    console = Console(file=rendered if output_file else sys.stdout)

    # ── header panel ──
    passed = report.is_valid()
    icon = "\u2705" if passed else "\u274c"
    border = "green" if passed else "red"

    header = Text.assemble(
        literal_text(f"{icon} Data Contract Test: {report.contract_id}", "bold"),
        literal_text(
            f"\nVersion {report.contract_version}  |  Provider: {_detect_provider_label(report)}"
        ),
        "\nDuration: {dur:.2f}s  |  {dt}".format(
            dur=report.duration,
            dt=report.validation_time.strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    console.print(Panel(header, border_style=border, title="fluid test"))

    # ── check-by-check table ──
    rows = _build_check_rows(report)

    table = Table(show_header=True, header_style="bold")
    table.add_column("#", style="dim", width=4)
    table.add_column("Result", width=6)
    table.add_column("Check", min_width=22)
    table.add_column("Details", overflow="fold")

    for idx, (status, name, detail) in enumerate(rows, 1):
        table.add_row(str(idx), _ROW_ICON[status], name, literal_text(detail))

    console.print(table)

    # ── summary line ──
    # Counted from what the table actually shows. The old footer printed
    # "N check(s) passed" for every row that was not a hard error, so a
    # run whose CRITICAL data-quality rule failed still announced
    # "✅ 8 check(s) passed".
    n_passed = sum(1 for status, _, _ in rows if status == _PASS)
    n_warned = sum(1 for status, _, _ in rows if status == _WARN)
    n_failed = sum(1 for status, _, _ in rows if status == _FAIL)
    n_skipped = sum(1 for status, _, _ in rows if status == _SKIP)

    total_errors = len(report.get_errors())
    total_warnings = len(report.get_warnings())

    parts = [f"{n_passed} passed"]
    if n_warned:
        parts.append(f"{n_warned} warned")
    if n_failed:
        parts.append(f"{n_failed} failed")
    if n_skipped:
        parts.append(f"{n_skipped} skipped")
    parts.append(f"{total_errors} error(s)")
    parts.append(f"{total_warnings} warning(s)")
    parts.append(f"{report.duration:.2f}s")
    body = "  |  ".join(parts)

    if passed:
        console.print(f"\n[bold green]\u2705 {body}[/bold green]")
    else:
        console.print(f"\n[bold red]\u274c {body}[/bold red]")

    if getattr(report, "checks", None):
        console.print(f"[dim]Data-quality rules: {_rules_line(report.checks)}[/dim]")

    if output_file:
        write_report(output_file, rendered.getvalue())
        cprint(f"Report saved to: {output_file}")


def _not_checked(checks: List[Any]) -> List[Any]:
    """The rules that are neither passed nor failed (``CheckOutcome.not_checked``)."""
    return [c for c in checks if c.not_checked]


def _nothing_to_measure(checks: List[Any]) -> List[Any]:
    """The rules whose data held nothing to measure (``CheckOutcome.nothing_to_measure``)."""
    return [c for c in checks if c.nothing_to_measure]


def _neither(checks: List[Any]) -> str:
    """``, n not checked, m nothing to measure``, each part only when there is one."""
    out = ""
    if _not_checked(checks):
        out += f", {len(_not_checked(checks))} not checked"
    if _nothing_to_measure(checks):
        out += f", {len(_nothing_to_measure(checks))} nothing to measure"
    return out


def _not_passed(checks: List[Any]) -> List[Any]:
    """The rules that failed or did not run: neither passed nor one of the other two results."""
    return [c for c in checks if not (c.passed or c.not_checked or c.nothing_to_measure)]


def _rules_line(checks: List[Any]) -> str:
    """The count of rules under the table: ``k/n passed``, and, when some were not checked,
    each result on its own."""
    passed = sum(1 for c in checks if c.passed)
    skipped = _neither(checks)
    if not skipped:
        return f"{passed}/{len(checks)} passed"
    other = len(_not_passed(checks))
    return f"{passed} passed{skipped}" + (f", {other} not passed" if other else "")


def _ids(checks: List[Any]) -> str:
    """The first five rule ids of ``checks``."""
    return ", ".join(str(c.rule_id) for c in checks[:5]) + (", ..." if len(checks) > 5 else "")


def _unpassed_quality_row(executed: List) -> tuple:
    """The "Quality tests" row when every failure is below warning severity: a rule that did not
    run (or an info-severity failure) is never a pass."""
    left = _not_passed(executed)
    detail = (
        f"{len(left)} rule(s) not passed or not executed ({_ids(left)}); "
        f"{sum(1 for c in executed if c.passed)} passed"
    )
    return (_WARN, "Quality tests", detail + _neither(executed))


def _passed_quality_row(executed: List[Any]) -> Tuple[str, str, str]:
    """The "Quality tests" row when no rule failed. Nothing passed is no green row."""
    skipped, empty = _not_checked(executed), _nothing_to_measure(executed)
    passed = len(executed) - len(skipped) - len(empty)
    detail = f"{passed} rule(s) passed"
    if skipped:
        detail += f", {len(skipped)} not checked ({_ids(skipped)})"
    if empty:
        detail += f", {len(empty)} nothing to measure ({_ids(empty)})"
    return (_PASS if passed else _SKIP, "Quality tests", detail)


#: How many columns the Schema fields row names when types are accepted with a note.
_NOTED_COLUMNS_SHOWN = 6


def _noted_column(issue) -> str:
    """The column a type issue is about, from its ``fields.<column>.type`` path."""
    path = issue.path or ""
    if path.startswith("fields.") and path.endswith(".type"):
        return path[len("fields.") : -len(".type")]
    return path


def _schema_fields_detail(infos) -> str:
    """The detail of a passing Schema fields row that has notes: the extra columns in the
    table and, apart from them, the columns whose type was accepted with a note."""
    extra = [i for i in infos if i.category == "extra_field"]
    noted = [_noted_column(i) for i in infos if i.category == "type_mismatch"]
    parts = []
    if extra:
        parts.append(f"{len(extra)} extra column(s) in the table")
    if noted:
        shown = ", ".join(noted[:_NOTED_COLUMNS_SHOWN])
        if len(noted) > _NOTED_COLUMNS_SHOWN:
            shown += f", and {len(noted) - _NOTED_COLUMNS_SHOWN} more"
        parts.append(f"{len(noted)} type note(s): {shown}")
    return f"All contract fields match ({'; '.join(parts)})" if parts else "All fields match"


#: The rows a resource's schema answers, so the rows a cached one (``--cache``) answered.
_SCHEMA_ROWS = ("Resource exists", "Schema fields", "Row count / SLA")


def _note_cached_schemas(rows: List[tuple], report) -> List[tuple]:
    """Say on each row a schema answered that the schema came from the cache, and how old the
    oldest was: a cached schema can predate a change to the table, so its pass is no live one.
    A ``schema`` data-quality rule is decided from the same columns, so the Quality tests row
    says so too when one ran."""
    cached = [i for i in report.issues if i.category == "cache"]
    if not cached:
        return rows
    noted = set(_SCHEMA_ROWS)
    if any(getattr(c, "rule_type", None) == "schema" for c in getattr(report, "checks", [])):
        noted.add("Quality tests")
    ages = [i.actual for i in cached if isinstance(i.actual, (int, float))]
    note = f"schema read from the cache for {len(cached)} resource(s)"
    if ages:
        note += f", written up to {max(ages):.0f}s ago"
    note += " (--cache)"
    return [
        (status, name, f"{detail}; {note}" if name in noted and status != _SKIP else detail)
        for status, name, detail in rows
    ]


def _build_check_rows(report) -> List[tuple]:
    """Build ``(status, name, details)`` rows for the results table.

    Split out of the renderer so each row's outcome is a value that can
    be counted (and unit-tested) rather than a decision made inline
    while printing. ``details`` is plain text, not markup; the renderer
    keeps it literal.
    """
    issues = report.issues
    data_checked = getattr(report, "data_checks_performed", True)
    rows: List[tuple] = []

    def _errs(*categories: str) -> List:
        return [i for i in issues if i.category in categories and _is_error_severity(i.severity)]

    def _warns(*categories: str) -> List:
        return [i for i in issues if i.category in categories and _is_warning_severity(i.severity)]

    # Schema syntax
    schema_errors = _errs("schema")
    if schema_errors:
        rows.append((_FAIL, "Schema syntax", "; ".join(e.message for e in schema_errors)))
    else:
        rows.append((_PASS, "Schema syntax", "Valid"))

    # Environment overlay (only rendered when the --env overlay patched an
    # entry it does not name): --strict fails on it, so it must show.
    overlay_issues = [i for i in issues if i.category == "overlay"]
    if overlay_issues:
        rows.append((_WARN, "Environment overlay", "; ".join(e.message for e in overlay_issues)))

    # Provider connectivity
    # The connection probe runs in provider detection, so it happens
    # under --no-data too.
    conn_issues = [i for i in issues if i.category == "connection"]
    if conn_issues:
        rows.append((_FAIL, "Provider connection", "; ".join(e.message for e in conn_issues)))
    else:
        rows.append((_PASS, "Provider connection", "OK"))

    # Binding / platform
    bind_errors = _errs("binding")
    bind_warns = _warns("binding")
    if bind_errors:
        rows.append((_FAIL, "Binding configuration", "; ".join(e.message for e in bind_errors)))
    elif bind_warns:
        rows.append((_WARN, "Binding configuration", "; ".join(e.message for e in bind_warns)))
    else:
        rows.append((_PASS, "Binding configuration", "OK"))

    # Live-resource checks. Under --no-data none of these ran, so they
    # are reported as skipped instead of asserted to have passed — a
    # green "Resource exists" for a table nobody queried is a false claim.
    missing = [i for i in issues if i.category == "missing_resource"]
    # The live checks ran, yet no table was reached (an incomplete location, a failed
    # connection): nothing was compared, so nothing below is green.
    unreached = getattr(report, "resources_compared", None) == 0
    not_reached = "not checked (no live table was reached)"
    if missing:
        rows.append((_FAIL, "Resource exists", "; ".join(e.message for e in missing)))
    elif not data_checked:
        rows.append((_SKIP, "Resource exists", "not checked (--no-data)"))
    elif unreached:
        rows.append((_SKIP, "Resource exists", not_reached))
    else:
        rows.append(
            (
                _PASS,
                "Resource exists",
                f"{max(report.exposes_validated, 1)} exposed resource(s) found",
            )
        )

    field_cats = ("missing_field", "type_mismatch", "mode_mismatch", "extra_field")
    field_errors = _errs(*field_cats)
    field_warns = _warns(*field_cats)
    # Columns present in the table but absent from the contract are
    # reported at ``info`` — the contract's own fields all matched, so
    # this row is a pass. Counting them as "N warning(s)" contradicted
    # the footer, which (correctly) counted zero warnings.
    field_infos = [
        i
        for i in issues
        if i.category in field_cats
        and not _is_error_severity(i.severity)
        and not _is_warning_severity(i.severity)
    ]
    if field_errors:
        rows.append(
            (
                _FAIL,
                "Schema fields",
                "{n} error(s): {msgs}".format(
                    n=len(field_errors),
                    msgs="; ".join(e.message for e in field_errors[:3]),
                ),
            )
        )
    elif not data_checked:
        rows.append((_SKIP, "Schema fields", "not checked (--no-data)"))
    elif missing:
        # No table, no columns to compare — "All fields match" here would
        # assert a comparison that never happened.
        rows.append((_SKIP, "Schema fields", "not checked (resource missing)"))
    elif unreached:
        rows.append((_SKIP, "Schema fields", not_reached))
    elif field_warns:
        rows.append((_WARN, "Schema fields", f"{len(field_warns)} warning(s)"))
    elif field_infos:
        rows.append((_PASS, "Schema fields", _schema_fields_detail(field_infos)))
    else:
        rows.append((_PASS, "Schema fields", "All fields match"))

    row_cats = ("empty_table", "row_count_below_threshold")
    row_errors = _errs(*row_cats)
    row_warns = _warns(*row_cats)
    if row_errors:
        rows.append((_FAIL, "Row count / SLA", "; ".join(e.message for e in row_errors)))
    elif row_warns:
        rows.append((_WARN, "Row count / SLA", "; ".join(e.message for e in row_warns)))
    elif not data_checked:
        rows.append((_SKIP, "Row count / SLA", "not checked (--no-data)"))
    elif missing:
        rows.append((_SKIP, "Row count / SLA", "not checked (resource missing)"))
    elif unreached:
        rows.append((_SKIP, "Row count / SLA", not_reached))
    else:
        rows.append((_PASS, "Row count / SLA", "OK"))

    # Quality tests
    quality_issues = [i for i in issues if i.category == "quality"]
    q_errors = _errs("quality")
    q_warns = _warns("quality")
    q_infos = [
        i
        for i in quality_issues
        if not _is_error_severity(i.severity) and not _is_warning_severity(i.severity)
    ]
    executed = [c for c in getattr(report, "checks", []) if c.category == "quality"]
    if q_errors:
        detail = "; ".join(e.message for e in q_errors)
        if q_warns:
            # Don't let a hard failure hide the non-gating rules that
            # also failed — they are still failed rules.
            detail += f"  (+{len(q_warns)} non-gating rule failure(s))"
        rows.append((_FAIL, "Quality tests", detail))
    elif q_warns:
        rows.append((_WARN, "Quality tests", "; ".join(e.message for e in q_warns)))
    elif _not_passed(executed):
        rows.append(_unpassed_quality_row(executed))
    elif executed:
        rows.append(_passed_quality_row(executed))
    elif not data_checked:
        rows.append((_SKIP, "Quality tests", "not checked (--no-data)"))
    elif q_infos:
        rows.append((_SKIP, "Quality tests", "; ".join(i.message for i in q_infos)))
    else:
        rows.append((_SKIP, "Quality tests", "no data-quality rules declared"))

    # Metadata / governance
    meta_issues = [i for i in issues if i.category == "metadata"]
    m_errors = _errs("metadata")
    if m_errors:
        rows.append((_FAIL, "Metadata / governance", "; ".join(e.message for e in m_errors)))
    elif meta_issues:
        rows.append((_WARN, "Metadata / governance", f"{len(meta_issues)} info/warning(s)"))
    else:
        rows.append((_PASS, "Metadata / governance", "Complete"))

    # Drift (only rendered when drift detection actually reported)
    drift_issues = [i for i in issues if i.category == "drift"]
    if drift_issues:
        rows.append((_WARN, "Drift detection", "; ".join(e.message for e in drift_issues)))

    return _note_cached_schemas(rows, report)


def _output_plain(report, output_file: Optional[str] = None) -> None:
    """Fallback plain-text output when Rich is not installed."""
    lines: List[str] = []
    passed = report.is_valid()
    icon = "PASS" if passed else "FAIL"

    lines.append("=" * 60)
    lines.append(f"fluid test  |  {icon}  |  {report.contract_id}")
    lines.append(f"Version {report.contract_version}  |  Duration: {report.duration:.2f}s")
    lines.append("=" * 60)

    for idx, issue in enumerate(report.issues, 1):
        sev = issue.severity.upper()
        lines.append(f"  [{sev}] {issue.category}: {issue.message}")
        if issue.suggestion:
            lines.append(f"         -> {issue.suggestion}")

    lines.append("-" * 60)
    if _neither(getattr(report, "checks", [])):
        lines.append(f"Data-quality rules: {_rules_line(report.checks)}")
    lines.append(
        f"{len(report.get_errors())} error(s), {len(report.get_warnings())} warning(s), {report.duration:.2f}s"
    )

    text = "\n".join(lines)
    if output_file:
        write_report(output_file, text)
        cprint(f"Report saved to: {output_file}")
    else:
        # The report quotes contract text; as markup, the console's Rich-less
        # fallback strips an ``exposes[orders]``-style ``[word]`` as a style tag.
        cprint_literal(text)


# ======================================================================
# Output – JSON
# ======================================================================


def _output_json(report, output_file: Optional[str] = None) -> None:
    """Emit machine-readable JSON report."""
    data = {
        "contract_path": report.contract_path,
        "contract_id": report.contract_id,
        "contract_version": report.contract_version,
        "validation_time": report.validation_time.isoformat(),
        "duration": round(report.duration, 3),
        "is_valid": report.is_valid(),
        "summary": {
            "exposes_validated": report.exposes_validated,
            "consumes_validated": report.consumes_validated,
            "checks_passed": report.checks_passed,
            "checks_failed": report.checks_failed,
            "errors": len(report.get_errors()),
            "warnings": len(report.get_warnings()),
        },
        "issues": [
            {
                "severity": i.severity,
                "category": i.category,
                "message": i.message,
                "path": i.path,
                "expected": i.expected,
                "actual": i.actual,
                "suggestion": i.suggestion,
            }
            for i in report.issues
        ],
        # Per-check outcomes — the passing checks too. ``issues`` only
        # ever describes failures, so a consumer reading it alone cannot
        # tell "ran and passed" from "never ran".
        "checks": [
            {
                "name": c.name,
                "category": c.category,
                "passed": c.passed,
                "severity": c.severity,
                "message": c.message,
                "expected": c.expected,
                "actual": c.actual,
                "rule_id": getattr(c, "rule_id", None),
                "rule_type": getattr(c, "rule_type", None),
                "expose_id": getattr(c, "expose_id", None),
                # Only on a rule that is neither passed nor failed.
                **({"not_checked": True} if c.not_checked else {}),
                **({"nothing_to_measure": True} if c.nothing_to_measure else {}),
            }
            for c in getattr(report, "checks", [])
        ],
    }
    skipped = _not_checked(getattr(report, "checks", []))
    if skipped:
        data["summary"]["checks_not_checked"] = len(skipped)
    empty = _nothing_to_measure(getattr(report, "checks", []))
    if empty:
        data["summary"]["checks_nothing_to_measure"] = len(empty)
    text = json.dumps(data, indent=2)
    if output_file:
        write_report(output_file, text)
        cprint(f"Report saved to: {output_file}")
    else:
        # Print raw so it's pipe-friendly
        sys.stdout.write(text + "\n")


# ======================================================================
# Output – JUnit XML
# ======================================================================


def _output_junit(report, output_file: Optional[str] = None) -> None:
    """Emit JUnit XML for CI/CD systems (Jenkins, GitHub Actions, etc.).

    Granularity matters here: folding every failing data-quality rule
    into a single ``<testcase name="quality">`` (and omitting the
    passing rules entirely) meant a CI dashboard showed one red test
    however many rules failed, and no evidence at all of the rules that
    passed. Each executed DQ rule now gets its own test case.
    """
    ts = ET.Element("testsuite")
    ts.set("name", f"fluid-test:{report.contract_id}")
    ts.set("errors", "0")
    ts.set("time", f"{report.duration:.3f}")
    ts.set("timestamp", report.validation_time.isoformat())

    from ._test_cases import rule_checks as _rule_checks
    from ._test_cases import structural_categories as _structural_categories

    classname = f"fluid.test.{report.contract_id}"
    total = 0
    failures = 0

    # ── one testcase per executed data-quality rule ──
    rule_checks = _rule_checks(report)
    for check in rule_checks:
        total += 1
        tc = ET.SubElement(ts, "testcase")
        tc.set("classname", f"{classname}.quality")
        tc.set("name", check.name)
        tc.set("time", "0.000")
        if check.passed:
            continue
        if check.not_checked or check.nothing_to_measure:
            ET.SubElement(tc, "skipped").set("message", check.message)
            continue
        failures += 1
        fail = ET.SubElement(tc, "failure")
        fail.set("message", check.message)
        fail.set("type", f"DataQualityFailure[{check.severity}]")
        body = [f"[{check.severity.upper()}] {check.message}"]
        if check.expected is not None:
            body.append(f"  expected: {check.expected}")
        if check.actual is not None:
            body.append(f"  actual:   {check.actual}")
        fail.text = "\n".join(body)

    # ── one testcase per structural check category ──
    structural_categories, extra_categories, categories_seen = _structural_categories(report)

    for cat in structural_categories + extra_categories:
        total += 1
        tc = ET.SubElement(ts, "testcase")
        tc.set("classname", classname)
        tc.set("name", cat)
        tc.set("time", f"{report.duration / max(len(structural_categories), 1):.3f}")

        issues_in_cat = categories_seen.get(cat, [])
        errors_in_cat = [i for i in issues_in_cat if _is_error_severity(i.severity)]
        warns_in_cat = [i for i in issues_in_cat if _is_warning_severity(i.severity)]

        if errors_in_cat:
            failures += 1
            fail = ET.SubElement(tc, "failure")
            fail.set("message", "; ".join(i.message for i in errors_in_cat))
            fail.set("type", "AssertionError")
            body_lines = []
            for i in errors_in_cat:
                body_lines.append(f"[{i.severity.upper()}] {i.message}")
                if i.expected is not None:
                    body_lines.append(f"  expected: {i.expected}")
                if i.actual is not None:
                    body_lines.append(f"  actual:   {i.actual}")
                if i.suggestion:
                    body_lines.append(f"  hint:     {i.suggestion}")
            fail.text = "\n".join(body_lines)
        elif warns_in_cat:
            # JUnit doesn't have "warning" — emit as system-out
            so = ET.SubElement(tc, "system-out")
            so.text = "\n".join(f"[WARN] {i.message}" for i in warns_in_cat)
        elif cat == "cache":
            # A schema --cache supplied answered this run: the case says so, and how old it was.
            so = ET.SubElement(tc, "system-out")
            so.text = "\n".join(f"[INFO] {i.message}" for i in issues_in_cat)

    ts.set("tests", str(total))
    ts.set("failures", str(failures))
    neither = len(_not_checked(rule_checks)) + len(_nothing_to_measure(rule_checks))
    if neither:
        ts.set("skipped", str(neither))
    make_readable(ts)

    tree = ET.ElementTree(ts)

    if output_file:
        write_report(output_file, _xml_document(tree))
        cprint(f"JUnit XML saved to: {output_file}")
    else:
        ET.indent(ts)
        xml_str = ET.tostring(ts, encoding="unicode")
        sys.stdout.write('<?xml version="1.0" ?>\n' + xml_str + "\n")


# ======================================================================
# Helpers
# ======================================================================


def _xml_document(tree: ET.ElementTree) -> str:
    """The document ``tree.write(path, encoding="unicode", xml_declaration=True)`` wrote to a
    file it opened itself: a character UTF-8 cannot hold, such as a lone surrogate, is kept as a
    character reference."""
    out = io.StringIO()
    tree.write(out, encoding="unicode", xml_declaration=True)
    return out.getvalue().encode("utf-8", "xmlcharrefreplace").decode("utf-8")


def _detect_provider_label(report) -> str:
    """Best-effort provider label from report metadata."""
    _LABELS = {
        "gcp": "gcp (BigQuery)",
        "snowflake": "snowflake",
        "aws": "aws (Glue/Athena)",
        "local": "local (DuckDB)",
    }
    name = getattr(report, "provider_name", None)
    if name:
        return _LABELS.get(name, name)
    return "auto-detected"


# ======================================================================
# Publish – Data Mesh Manager / Entropy Data
# ======================================================================


def _publish_results(
    report,
    publish_url: str,
    logger: logging.Logger,
) -> None:
    """POST test results to a Data Mesh Manager / Entropy Data endpoint.

    Compatible with ``POST /api/test-results`` as used by DCCLI's
    ``--publish`` flag.
    """
    from fluid_build.providers.datamesh_manager.datamesh_manager import (
        DataMeshManagerProvider,
    )

    api_key = os.getenv("DMM_API_KEY", "")
    if not api_key:
        warning(f"DMM_API_KEY not set — skipping publish to {publish_url}")
        return

    try:
        provider = DataMeshManagerProvider(api_key=api_key, logger=logger)
        result = provider.publish_test_results(report, publish_url=publish_url)
        success(
            "Test results published to {} (HTTP {})".format(
                publish_url, result.get("status_code", "?")
            )
        )
    except Exception as exc:
        console_error(f"Failed to publish test results: {exc}")
        LOG.exception("publish_test_results_error")


# ======================================================================
# Soda engine
# ======================================================================


def _run_soda_engine(
    args: argparse.Namespace,
    contract_path: Path,
    logger: logging.Logger,
) -> int:
    """Render SodaCL from the contract and run ``soda scan``.

    Required user inputs:
        --datasource <name>   Soda datasource configured in their configuration.yml
        --soda-config <path>  Optional path to that configuration.yml

    The function:
      1. Loads the contract (with --env overlay if set).
      2. Renders SodaCL from exposes[].contract.dq.rules[].
      3. Writes the SodaCL to a temp file.
      4. Resolves the `soda` binary (env var → $PATH → fail loud).
      5. Shells out to `soda scan`.
      6. Parses results and prints a summary in the requested format.

    Returns 0 only when every declared rule was mapped to a SodaCL check
    *and* every check passed. Any rule the exporter could not express, and
    any scan whose outcome we cannot account for, exits 1 — a quality gate
    that did not run must never read as green.
    """
    import tempfile

    datasource = getattr(args, "datasource", None)
    if not datasource:
        console_error(
            "--datasource is required when --engine soda is set. "
            "Use the name of a datasource defined in your Soda configuration.yml."
        )
        return 1

    from ..build_runners.soda import SodaNotInstalled, resolve_soda_executable, run_soda_scan
    from ..exporters.sodacl import render_sodacl_document
    from ._common import load_contract_with_overlay

    try:
        contract = load_contract_with_overlay(
            str(contract_path), getattr(args, "env", None), logger
        )
    except Exception as exc:
        console_error(f"Failed to load contract: {exc}")
        return 1

    rendering = render_sodacl_document(contract)
    # The Soda engine judges no invariant: each is listed as not checked, never skipped.
    rendering.unmapped.extend(_invariant_rules_unmapped(contract))

    if rendering.declared == 0:
        # Genuinely nothing declared. Matches what `--engine native` does with
        # a rule-less contract; the message names the exact keys so "nothing
        # to check" is actionable rather than mysterious.
        warning(
            "No data-quality rules declared on any expose "
            "(looked in exposes[].contract.dq.rules[] and "
            "exposes[].contract.quality[]) — nothing to check via Soda."
        )
        return 0

    if rendering.unmapped and _fatal(rendering.unmapped):
        # Loud, itemised, and always fatal. Silently dropping a declared gate
        # is the failure this engine used to ship: it rendered an empty
        # document for every schema-valid contract and exited 0.
        _report_unmapped(_fatal(rendering.unmapped))
    unchecked = [u for u in rendering.unmapped if u.not_checked]
    if unchecked:
        warning(
            f"{len(unchecked)} data-quality rule(s) were not checked, which stops no run:\n"
            + "\n".join(f"   - {rule.describe()}" for rule in unchecked)
        )

    if not rendering.has_checks and not _fatal(rendering.unmapped):
        warning("No data-quality rule could be checked via Soda, so no scan was run.")
        return 0

    if not rendering.has_checks:
        console_error(
            f"None of the {rendering.declared} declared data-quality rule(s) "
            "could be expressed as SodaCL — no scan was run and nothing was "
            "checked."
        )
        return 1

    # Soda needs the YAML on disk — write to a temp file so the scan
    # invocation is self-contained.
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".sodacl.yml", delete=False, encoding="utf-8"
    ) as f:
        f.write(rendering.text)
        sodacl_path = f.name

    try:
        soda_bin = resolve_soda_executable()
    except SodaNotInstalled as exc:
        console_error(str(exc))
        os.unlink(sodacl_path)
        return 1

    try:
        result = run_soda_scan(
            sodacl_path,
            datasource=datasource,
            config_path=getattr(args, "soda_config", None),
            executable=soda_bin,
        )
    finally:
        # Always clean up the temp SodaCL file. The Soda binary has already
        # consumed it by this point.
        try:
            os.unlink(sodacl_path)
        except OSError:
            pass

    # We emitted N checks; if the runner could not account for a single one,
    # we do not know what happened and must not print PASS. `soda scan`
    # exiting 0 with unparseable stdout would otherwise render as
    # "PASS | passed: 0, failed: 0" — checks that never ran, reported green.
    accounted = (
        result.checks_passed
        + result.checks_failed
        + result.checks_warned
        + result.checks_not_evaluated
    )
    unaccounted = result.ok and accounted == 0
    if unaccounted:
        console_error(
            f"soda scan returned {result.return_code} but reported no check "
            f"outcomes for the {rendering.emitted_checks} check(s) we sent — "
            "refusing to report a pass we cannot substantiate. Run `soda scan "
            "-d <datasource> <file>` directly to see its output."
        )
        if result.raw_stderr:
            from fluid_build.observability.secret_redactor import redact_secret_text

            cprint_literal(
                f"   soda stderr: {redact_secret_text(result.raw_stderr.strip(), short_values=False)[:500]}"
            )

    # Render in the requested format (re-use the existing --output flag). The report quotes
    # the contract's rules, so it is masked once before any renderer reads it.
    output_format = getattr(args, "output", "text")
    output_file = getattr(args, "output_file", None)
    result, shown = mask_printed(result), mask_printed(rendering)

    if output_format == "json":
        _emit_soda_json(result, datasource, output_file, shown)
    elif output_format == "junit":
        _emit_soda_junit(result, datasource, output_file, shown)
    else:
        _emit_soda_text(result, datasource, shown)

    if _fatal(rendering.unmapped) or unaccounted:
        return 1
    return 0 if result.ok else 1


def _fatal(unmapped: List[Any]) -> List[Any]:
    """The rules the Soda engine did not run that fail the scan: every one but those a 0.8.0
    contract leaves as not checked."""
    return [rule for rule in unmapped if not rule.not_checked]


def _invariant_rules_unmapped(contract: Dict[str, Any]) -> list:
    """Every rule about valid data the contract declares (``contract.invariants[]`` and the
    column rules beside them), as a rule the Soda engine does not check."""
    from ..data_rules._judge import rule_keys
    from ..exporters.sodacl import UnmappedRule
    from ..providers.quality_invariants import declared_rules

    rules = declared_rules(contract)
    seen: set = set()
    out = []
    for key, rule in zip(rule_keys(rules), rules, strict=True):
        if key in seen or rule.kind == "condition":
            continue  # a condition is listed by the SodaCL exporter, as a dq rule
        seen.add(key)
        out.append(
            UnmappedRule(
                expose=rule.expose,
                rule_id=key,
                rule_type="invariant",
                reason=(
                    "the Soda engine does not judge invariants; run `fluid test` without "
                    "--engine soda"
                ),
            )
        )
    return out


def _report_unmapped(unmapped) -> None:
    """Print every declared-but-unrun rule, with the reason, to stderr."""
    console_error(
        f"{len(unmapped)} declared data-quality rule(s) have no SodaCL "
        "equivalent and were NOT checked:"
    )
    for rule in unmapped:
        console_error(f"   - {rule.describe()}")


def _emit_soda_json(result, datasource: str, output_file: Optional[str], rendering=None) -> None:
    """Write the soda result as the canonical JSON envelope.

    ``unmapped_rules`` is part of the envelope, not a terminal-only nicety:
    a consumer reading ``ok: true`` alone must still be able to see that
    rules were declared and never executed.
    """
    unmapped = list(getattr(rendering, "unmapped", []) or [])
    data = {
        "engine": "soda",
        "datasource": datasource,
        "return_code": result.return_code,
        "checks_passed": result.checks_passed,
        "checks_failed": result.checks_failed,
        "checks_warned": result.checks_warned,
        "checks_not_evaluated": result.checks_not_evaluated,
        "failed_check_names": result.failed_check_names,
        "rules_declared": getattr(rendering, "declared", None),
        "rules_mapped": list(getattr(rendering, "mapped", []) or []),
        "unmapped_rules": [
            {
                "expose": u.expose,
                "rule_id": u.rule_id,
                "rule_type": u.rule_type,
                "reason": u.reason,
                **({"not_checked": True} if u.not_checked else {}),
            }
            for u in unmapped
        ],
        # A scan whose checks all passed is still not a pass overall when a
        # declared rule never ran.
        "ok": result.ok and not _fatal(unmapped),
    }
    text = json.dumps(data, indent=2)
    if output_file:
        write_report(output_file, text + "\n")
        cprint(f"Report saved to: {output_file}")
    else:
        sys.stdout.write(text + "\n")


def _emit_soda_junit(result, datasource: str, output_file: Optional[str], rendering=None) -> None:
    """Write the soda result as JUnit XML for CI/CD systems.

    One ``<testsuite>`` containing one ``<testcase>`` per check.
    Passed checks emit an empty case; failed checks emit a ``<failure>``
    with the check expression and any captured stderr (secret-redacted).

    Declared rules with no SodaCL equivalent get their own failing test case
    — a CI dashboard must not show all-green for a gate that never ran.
    """
    from fluid_build.observability.secret_redactor import redact_secret_text

    unmapped = list(getattr(rendering, "unmapped", []) or [])
    total = (
        result.checks_passed
        + result.checks_failed
        + result.checks_warned
        + result.checks_not_evaluated
        + len(unmapped)
    )
    ts = ET.Element("testsuite")
    ts.set("name", f"fluid-test-soda:{datasource}")
    ts.set("tests", str(total))
    ts.set("failures", str(result.checks_failed + len(_fatal(unmapped))))
    ts.set("errors", "0")
    # Soda's "not evaluated" is a check that never ran; JUnit's closest
    # honest label is "skipped", not a silent omission from the suite.
    ts.set("skipped", str(result.checks_not_evaluated + len(unmapped) - len(_fatal(unmapped))))

    for rule in unmapped:
        tc = ET.SubElement(ts, "testcase")
        tc.set("classname", f"soda.{datasource}.unmapped")
        tc.set("name", f"{rule.expose}.{rule.rule_id}")
        if rule.not_checked:
            ET.SubElement(tc, "skipped").set("message", f"not checked: {rule.reason}")
            continue
        fail = ET.SubElement(tc, "failure")
        fail.set("type", "UnmappedQualityRule")
        fail.set("message", f"rule not executed: {rule.reason}")
        fail.text = rule.describe()

    # Emit a passed test case for the suite overall when we have no
    # per-check granularity from Soda's stdout (older Soda versions don't
    # surface individual passed-check names).
    if result.checks_passed and not result.failed_check_names:
        tc = ET.SubElement(ts, "testcase")
        tc.set("classname", f"soda.{datasource}")
        tc.set("name", f"{result.checks_passed} check(s) passed")

    for name in result.failed_check_names:
        tc = ET.SubElement(ts, "testcase")
        tc.set("classname", f"soda.{datasource}")
        tc.set("name", name)
        fail = ET.SubElement(tc, "failure")
        fail.set("type", "SodaCheckFailure")
        fail.set("message", name)
        if result.raw_stderr:
            fail.text = redact_secret_text(result.raw_stderr.strip(), short_values=False)[:2000]

    if not result.ok and not result.failed_check_names:
        # The runner couldn't pull per-check names but the suite failed —
        # emit a single failure case so CI dashboards still surface it.
        tc = ET.SubElement(ts, "testcase")
        tc.set("classname", f"soda.{datasource}")
        tc.set("name", "soda scan failed")
        fail = ET.SubElement(tc, "failure")
        fail.set("type", "SodaScanFailure")
        fail.set("message", f"return_code={result.return_code}")
        if result.raw_stderr:
            fail.text = redact_secret_text(result.raw_stderr.strip(), short_values=False)[:2000]

    make_readable(ts)
    if output_file:
        write_report(output_file, _xml_document(ET.ElementTree(ts)))
        cprint(f"JUnit XML saved to: {output_file}")
    else:
        ET.indent(ts)
        sys.stdout.write('<?xml version="1.0" ?>\n' + ET.tostring(ts, encoding="unicode") + "\n")


def _emit_soda_text(result, datasource: str, rendering=None) -> None:
    """Human-readable terminal output for the soda engine."""
    unmapped = list(getattr(rendering, "unmapped", []) or [])
    # An all-green scan is still not a PASS when a declared rule never ran.
    icon = "PASS" if (result.ok and not _fatal(unmapped)) else "FAIL"
    cprint(f"{icon}  fluid test --engine soda  |  datasource: {datasource}")
    counts = (
        f"   passed: {result.checks_passed}, "
        f"failed: {result.checks_failed}, "
        f"warned: {result.checks_warned}"
    )
    if result.checks_not_evaluated:
        counts += f", not evaluated by soda: {result.checks_not_evaluated}"
    if _fatal(unmapped):
        counts += f", not executed: {len(_fatal(unmapped))}"
    if len(unmapped) > len(_fatal(unmapped)):
        counts += f", not checked: {len(unmapped) - len(_fatal(unmapped))}"
    cprint(counts)
    if result.failed_check_names:
        cprint("   failed checks:")
        # A check name quotes the contract's rule (a ``valid regex`` reads
        # ``[a-z]``), and Soda's stderr quotes the SodaCL and the hosts it reached
        # (``fe80::a:b:c`` holds the ``:b:`` emoji code). Both are data.
        for name in result.failed_check_names:
            cprint_literal(f"     - {name}")
    if not result.ok and result.raw_stderr:
        # Soda's stderr can include credential-bearing connection
        # strings (DSNs with embedded passwords, BigQuery service-
        # account JSON). Route through the project-wide redactor
        # before showing it to the operator.
        from fluid_build.observability.secret_redactor import redact_secret_text

        redacted = redact_secret_text(result.raw_stderr.strip(), short_values=False)[:500]
        cprint_literal(f"   soda stderr: {redacted}")
