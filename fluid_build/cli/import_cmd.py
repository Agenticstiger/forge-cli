# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""`fluid import` — migrate an existing dbt / Terraform / SQL project to FLUID.

Finds out what a directory holds. A dbt project goes to the manifest importer
(``fluid import dbt``); for Terraform and bare SQL files the scan asks for
confirmation, then writes a starter contract, if it passes ``fluid validate``.  Previously exposed as
``fluid init --scan``; extracted into its own top-level command so that
``fluid init`` stays focused on "create a new project" and this migration
path has a clear, discoverable home.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from fluid_build._console import literal_error_text
from fluid_build.cli._errors import FluidUserError, SchemaValidationError
from fluid_build.cli.console import cprint, cprint_literal
from fluid_build.util.contract import slugify_identifier

from ._logging import error
from .init_scan import (
    generate_contracts_from_scan,
    show_migration_summary,
)

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.prompt import Confirm

    RICH_AVAILABLE = True
    console = Console()
except ImportError:  # pragma: no cover
    Console = None  # type: ignore[assignment]
    Panel = None  # type: ignore[assignment]
    Confirm = None  # type: ignore[assignment]
    RICH_AVAILABLE = False
    console = None


COMMAND = "import"


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a version number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("a version number is 1 or more")
    return value


def _add_code_importer_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``fluid import airflow|pyspark``, ``--dry-run``, which every importer takes,
    and ``--force``, which the directory scan takes too."""
    parser.add_argument(
        "--split-by",
        dest="split_by",
        choices=["project", "folder", "group", "table", "job", "dag", "task"],
        default=None,
        help=(
            "Product boundary. dbt: one contract per project (default), per top-level "
            "models/ subfolder (folder), or per dbt group (group; cross-split refs become "
            "cross-product consumes[]). airflow and pyspark: one product per output table or "
            "topic (table, the default), per job file (job), per Airflow DAG (dag), per DAG "
            "task (task: the outputs of every job one task runs, a driver's job list included), "
            "per top-level folder (folder) or one for everything (project)"
        ),
    )
    parser.add_argument(
        "--dags",
        dest="dags",
        default=None,
        metavar="DIR",
        help=(
            "DAGs directory for `fluid import pyspark`: each DAG task is joined to the script "
            "it submits, which adds the schedule, the owner and the dependencies"
        ),
    )
    parser.add_argument(
        "--conventions",
        dest="conventions",
        default=None,
        metavar="FILE",
        help=(
            "The organisation's layout as data, for `fluid import airflow|pyspark`: where "
            "scripts and data live (S3 prefixes), helper function names, config modules, "
            "environment names, owners, layers and what to ignore"
        ),
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Print the proposal and the report; write nothing",
    )
    parser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        help=(
            "Overwrite a contract file that already exists and differs from what the import "
            "writes. Without it the import stops and writes nothing"
        ),
    )


def _add_check_arguments(parser: argparse.ArgumentParser) -> None:
    """``--check``, the drift gate of ``fluid import airflow|pyspark``, and the flags that shape its
    report."""
    parser.add_argument(
        "--check",
        dest="check",
        action="store_true",
        help=(
            "A drift gate for `fluid import airflow|pyspark`: read the code again, compare it "
            "with the contracts written where this import would write them, and write nothing. "
            "Exit 0: they match. Exit 1: drift, a job or an output no contract holds yet "
            "included. Exit 2: it cannot decide (no contract written yet, a source file it "
            "cannot read, a refusal). What a person completed (descriptions, owners, columns) "
            "is never drift"
        ),
    )
    parser.add_argument(
        "--strict",
        dest="strict",
        action="store_true",
        help=(
            "With --check: a job that is gone from the code, and a link to a DAG, a task or a "
            "read that the import no longer finds, are drift too (otherwise warnings)"
        ),
    )
    parser.add_argument(
        "--format",
        dest="check_format",
        choices=["text", "json", "github"],
        default=None,
        help=(
            "With --check: how the report is printed. text (the default), json, or github "
            "(workflow annotations, `::error file=...::message`)"
        ),
    )
    parser.add_argument(
        "--out-report",
        dest="out_report",
        default=None,
        metavar="PATH",
        help=(
            "With --check: also write the report to PATH, the one file --check writes. It "
            "replaces a file only when that is empty or an earlier report. The path is used as "
            "given: `../` and a symbolic link in a parent directory are followed, as with --out"
        ),
    )


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``fluid import`` command.

    Two-mode positional contract:
      - ``fluid import meltano|airbyte|dlt|singer|dbt <source>`` — convert a
        foreign tool config (Meltano project / Airbyte workspace / dlt
        pipeline / Singer tap config / dbt manifest) into FLUID contracts via
        :mod:`fluid_build.cli.import_workflow`.
      - ``fluid import [--dir <path>]`` — legacy directory scan for
        dbt / Terraform / SQL projects. A dbt project goes to the manifest
        importer, and is refused while it has no ``target/manifest.json``.
    """
    parser = subparsers.add_parser(
        COMMAND,
        help="📥 Import an existing project into FLUID (dbt/Terraform/SQL or Meltano/Airbyte/dlt/Singer)",
        description=(
            "Two modes:\n"
            "  fluid import meltano <project-dir>       — convert meltano.yml\n"
            "  fluid import airbyte <workspace-id>      — convert an Airbyte workspace\n"
            "  fluid import dlt <pipeline-name>         — convert a dlt pipeline\n"
            "  fluid import singer <tap-config.json>    — convert a Singer tap+target\n"
            "  fluid import dbt <project-dir|manifest>  — convert target/manifest.json\n"
            "  fluid import schema-registry <subject> --registry confluent --url <https URL>\n"
            "  fluid import schema-registry <subject> --registry glue [--registry-name N]\n"
            "                                           — a registry subject -> a consumer contract\n"
            "  fluid import pyspark <jobs-dir> [--dags <dags-dir>] [--conventions FILE]\n"
            "                                           : PySpark jobs, one product per output (static)\n"
            "  fluid import airflow <dags-dir> [--conventions FILE]\n"
            "                                           : Airflow DAGs to products (never imports Airflow)\n"
            "  Any importer plugin installed adds `fluid import <name> <source>`.\n"
            "  Add --dry-run to print the proposal and the report and write nothing.\n"
            "  Add --check (airflow, pyspark) to exit 1 when the written contracts no longer\n"
            "  match the code: a CI drift gate that writes nothing.\n"
            "  fluid import [--dir <path>]              — legacy dbt/Terraform/SQL scan"
        ),
    )
    # Optional first positional: tool name. When present, dispatches to the
    # foreign-config importer; when absent, falls through to the legacy
    # directory scanner. The names come from the importer registry: the built-ins,
    # and the installed ``fluid_build.importers`` plugins (read by name when the
    # value is not a built-in; nothing is scanned or loaded to build the parser).
    from fluid_build.cli.import_workflow.registry import ImporterChoices

    parser.add_argument(
        "tool",
        nargs="?",
        metavar="tool",
        choices=ImporterChoices(),
        default=None,
        # No ``%(choices)s``: the CLI's own help formatter prints the help text as it is and
        # then lists the choices (the built-ins and the installed plugins) itself.
        help="Foreign tool to import from (omit for a dbt/Terraform/SQL directory scan)",
    )
    parser.add_argument(
        "source",
        nargs="?",
        default=None,
        help=(
            "Project dir / workspace id / pipeline name / tap config / registry subject "
            "(required for tool-mode)"
        ),
    )
    parser.add_argument(
        "--out",
        dest="out_path",
        default=None,
        help=(
            "Output contract path (default: contract.<id>.fluid.yaml in cwd); "
            "with --split-by producing multiple products, the output DIRECTORY"
        ),
    )
    _add_code_importer_arguments(parser)
    _add_check_arguments(parser)
    parser.add_argument(
        "--server-url",
        dest="server_url",
        default=None,
        help=(
            "Airbyte API base URL for `fluid import airbyte` (no default; "
            "falls back to $FLUID_IMPORT_AIRBYTE_URL)"
        ),
    )
    parser.add_argument(
        "--registry",
        dest="registry",
        choices=["confluent", "glue"],
        default=None,
        help="Registry kind for `fluid import schema-registry` (required there)",
    )
    parser.add_argument(
        "--url",
        dest="url",
        default=None,
        help="Confluent registry https URL (with --registry confluent)",
    )
    parser.add_argument(
        "--registry-name",
        dest="registry_name",
        default=None,
        help=(
            "Glue registry name (with --registry glue; default: Glue's default registry). "
            "A Glue import takes its region from the AWS SDK (AWS_REGION, then "
            "AWS_DEFAULT_REGION, then the profile)"
        ),
    )
    parser.add_argument(
        "--version",
        dest="registry_version",
        type=_positive_int,
        default=None,
        metavar="N",
        help="Subject version to read (default: latest; N pins it)",
    )
    parser.add_argument(
        "--provider",
        # No argparse ``choices``: checked against the live provider registry after
        # the parse (cli/__init__.py), so a retired name gets its hint.
        default="local",
        help=(
            "Infrastructure provider for the generated contracts "
            "(default: local; see `fluid providers`)"
        ),
    )
    parser.add_argument(
        "--dir",
        "-C",
        dest="target_dir",
        default=None,
        help="Directory to scan in legacy mode (default: current directory)",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip the interactive confirmation prompt",
    )
    parser.set_defaults(cmd=COMMAND, func=run)


# ---------------------------------------------------------------------------
# Detectors — one class per supported source project type.
# ---------------------------------------------------------------------------


class ProjectDetector:
    """Base class for project detectors"""

    def can_detect(self, path: Path) -> bool:
        """Returns True if this detector can handle the project"""
        raise NotImplementedError

    def scan(self, path: Path, logger: logging.Logger) -> Dict[str, Any]:
        """Scan the project at *path* and return results"""
        raise NotImplementedError


class DbtDetector(ProjectDetector):
    """Detect dbt projects. :mod:`fluid_build.cli.import_workflow.dbt` reads them."""

    def can_detect(self, path: Path) -> bool:
        return (path / "dbt_project.yml").exists()


class TerraformDetector(ProjectDetector):
    """Detect and parse Terraform / OpenTofu configurations"""

    def can_detect(self, path: Path) -> bool:
        return bool(list(path.glob("*.tf")) or list(path.glob("*.tf.json")))

    def scan(self, path: Path, logger: logging.Logger) -> Dict[str, Any]:
        """Scan Terraform / OpenTofu (.tf and .tf.json) files"""

        results = {
            "project_type": "terraform",
            "resources": [],
            "sensitive_columns": [],
            "metadata": {},
        }

        tf_files = list(path.glob("*.tf"))
        tf_json_files = list(path.glob("*.tf.json"))

        if RICH_AVAILABLE:
            console.print(
                f"\n🔍 Found {len(tf_files) + len(tf_json_files)} Terraform/OpenTofu files"
            )

        # Parse HCL files (simplified — a real implementation would use an HCL parser).
        for tf_file in tf_files:
            content = tf_file.read_text(encoding="utf-8")
            if 'resource "google_bigquery_dataset"' in content:
                results["metadata"]["target_platform"] = "gcp"
            elif 'resource "snowflake_database"' in content:
                results["metadata"]["target_platform"] = "snowflake"

        # Parse .tf.json files structurally — the HCL substring checks above
        # never match JSON syntax.
        for tf_file in tf_json_files:
            try:
                doc = json.loads(tf_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(doc, dict):
                continue
            resource_types = (doc.get("resource") or {}).keys()
            if "google_bigquery_dataset" in resource_types:
                results["metadata"]["target_platform"] = "gcp"
            elif "snowflake_database" in resource_types:
                results["metadata"]["target_platform"] = "snowflake"

        results["metadata"]["files_count"] = len(tf_files) + len(tf_json_files)

        return results


class SqlFileDetector(ProjectDetector):
    """Detect standalone SQL files"""

    def can_detect(self, path: Path) -> bool:
        sql_files = list(path.glob("*.sql"))
        return len(sql_files) > 0 and not (path / "dbt_project.yml").exists()

    def scan(self, path: Path, logger: logging.Logger) -> Dict[str, Any]:
        """Scan SQL files"""

        results = {"project_type": "sql", "files": [], "sensitive_columns": [], "metadata": {}}

        sql_files = list(path.glob("*.sql"))

        if RICH_AVAILABLE:
            console.print(f"\n📄 Found {len(sql_files)} SQL files")

        for sql_file in sql_files:
            results["files"].append({"name": sql_file.name, "path": str(sql_file)})

        results["metadata"]["files_count"] = len(sql_files)

        return results


def detect_project_type(path: Path) -> Optional[ProjectDetector]:
    """Auto-detect project type"""

    detectors = [DbtDetector(), TerraformDetector(), SqlFileDetector()]

    for detector in detectors:
        if detector.can_detect(path):
            return detector

    return None


def show_scan_results(results: Dict[str, Any]):
    """Display scan results with rich formatting"""

    if not RICH_AVAILABLE:
        cprint(f"\nProject Type: {results['project_type']}")
        return

    console.print("\n" + "━" * 70)
    console.print("📊 [bold]Scan Results[/bold]")
    console.print("━" * 70 + "\n")

    # Project info
    project_type = results["project_type"]
    console.print(f"Project Type: [bold cyan]{project_type.upper()}[/bold cyan]")

    if project_type == "terraform":
        console.print(f"Files Found: [bold]{results['metadata'].get('files_count', 0)}[/bold]")
        target = results["metadata"].get("target_platform")
        if target:
            console.print(f"Target Platform: [bold]{target.upper()}[/bold]")

    elif project_type == "sql":
        console.print(f"SQL Files: [bold]{results['metadata'].get('files_count', 0)}[/bold]")

    console.print()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _safe_contract_filename(raw_name: str, index: int) -> str:
    """Return a path-traversal-safe contract filename for *raw_name*.

    Defends against malicious source projects (e.g. a dbt model named
    ``../../evil``) by:

    1. Stripping any directory components via ``Path(...).name``
    2. Passing the result through ``slugify_identifier`` to strip
       remaining unsafe characters
    3. Falling back to ``contract-<index>`` if the result is empty
    """
    basename = Path(str(raw_name)).name
    slug = slugify_identifier(basename, fallback=f"contract-{index}")
    return slug


def run(args: Any, logger: logging.Logger) -> int:
    """Entry point for ``fluid import``.

    If ``args.tool`` is set, dispatches to a foreign-tool importer
    (``meltano|airbyte|dlt|singer``). Otherwise scans the target directory
    for a recognizable dbt / Terraform / SQL project.
    """
    tool = getattr(args, "tool", None)
    if getattr(args, "check", False):
        # The drift gate: its own exit codes (0, 1, 2), so its refusals are answered there, not
        # by the typed-error handler that exits 1 for them.
        from fluid_build.cli._import_workflow_handler import run_import_check

        return run_import_check(args, logger, tool=tool, source=getattr(args, "source", None))
    from fluid_build.cli._import_workflow_handler import (
        check_import_flags,
        refuse_report_flags_without_check,
    )
    from fluid_build.cli.import_workflow.schema_registry import check_flags

    check_flags(args, tool)
    check_import_flags(args, tool)
    refuse_report_flags_without_check(args)
    if tool:
        from fluid_build.cli._import_workflow_handler import run_import_from_tool

        return run_import_from_tool(args, logger, tool=tool, source=getattr(args, "source", None))
    return _run_directory_scan_import(args, logger)


def _import_dbt_project(args: Any, logger: logging.Logger, project: Path) -> int:
    """Import a dbt project from its manifest, or refuse it when it has none.

    The project's SQL alone names no column type, test, group or owner, so a contract made from
    it would be guesses, and ``fluid validate`` refused what the guesses gave."""
    from fluid_build.cli.import_workflow.dbt import locate_manifest

    if locate_manifest(project) is None:
        raise SchemaValidationError(
            what="this dbt project has no target/manifest.json, so no contract was written",
            why=(
                "The manifest holds the column types, tests, groups, owners and ref() lineage "
                "the contract is made from. The SQL files alone do not say them."
            ),
            fix=(
                "Run `dbt parse` in the project (it needs no connection to the warehouse), "
                f"then `fluid import dbt {shlex.quote(str(project))}`. If dbt writes its target "
                "folder elsewhere (target-path), name the manifest.json there instead of the "
                "project."
            ),
            doc="https://agenticstiger.github.io/forge_docs/cli/import.html",
            extras={"tool": "dbt", "project": str(project)},
        )
    if RICH_AVAILABLE:
        console.print(
            "📦 Found [bold]target/manifest.json[/bold]: using the faithful dbt manifest importer."
        )
    else:
        cprint("Found target/manifest.json: using the dbt manifest importer.")
    from fluid_build.cli._import_workflow_handler import run_import_from_tool

    return run_import_from_tool(args, logger, tool="dbt", source=str(project))


def _pass_validation(
    contracts: List[Dict[str, Any]], project_type: str, logger: logging.Logger
) -> bool:
    """Whether ``fluid validate`` accepts every generated contract; names what it refuses."""
    from fluid_build.cli.validate import validate_loaded_contract

    problems = [
        str(problem)
        for contract in contracts
        for problem in validate_loaded_contract(contract, logger=logger).errors
    ]
    if not problems:
        return True
    lines = [
        f"❌ No contract written: the one generated from this {project_type} project does not "
        "pass `fluid validate`:",
        *(f"  - {problem}" for problem in problems),
        "Write one by hand from `fluid init my-project --blank`.",
    ]
    for line in lines:
        if RICH_AVAILABLE:
            console.print(literal_error_text(line, "red"))
        else:
            cprint_literal(line)
    return False


def _write_scanned(contracts: List[Dict[str, Any]], folder: Path, *, force: bool) -> None:
    """Write the contracts of a scan to the scanned directory, over no file that holds something
    else (:mod:`fluid_build.cli._existing_files`).

    Filenames are sanitized to prevent path-traversal from maliciously named source models (e.g.
    a dbt model called ``../../evil``)."""
    from fluid_build.cli import _existing_files
    from fluid_build.cli.import_workflow._held_version import (
        held_version,
        schema_takes,
        version_line,
    )
    from fluid_build.util.own_files import write_text

    files = []
    for i, contract in enumerate(contracts):
        name = _safe_contract_filename(contract.get("name", f"contract-{i}"), i)
        path = folder / f"{name}.fluid.yaml"
        there = held_version(path)  # the version of the contract that is there stays
        if there is not None and schema_takes({**contract, "fluidVersion": there}):
            contract["fluidVersion"] = there
        text = yaml.dump(contract, default_flow_style=False, sort_keys=False)
        files.append((path, text))
    planned = _existing_files.look_at(files)
    _existing_files.refuse(planned, force=force, out=None)
    said = [  # read before the files are replaced
        version_line(file.path, contract.get("fluidVersion"))
        for file, contract in zip(planned, contracts, strict=True)
        if file.state in _existing_files.REPLACEABLE
    ]

    def say(file: _existing_files.Planned) -> None:
        verb = {"new": "✅ Generated"}.get(file.state, _existing_files.done(file.state))
        if RICH_AVAILABLE:
            console.print(f"{verb}: [cyan]{file.path.name}[/cyan]")

    _existing_files.write(planned, lambda f: write_text(f.path, f.text), say)
    for line in filter(None, said):
        cprint_literal(line, soft_wrap=True)


def _run_directory_scan_import(args: Any, logger: logging.Logger) -> int:
    """Directory-scan import (dbt through its manifest / Terraform / SQL)."""
    # Resolve the directory to scan — default is cwd.  We temporarily
    # chdir into it so any helpers that read ``Path.cwd()`` see the
    # expected working directory, and we restore the original cwd on
    # exit so we don't leak process state to callers.
    original_cwd = Path.cwd()
    target_dir = getattr(args, "target_dir", None)
    if target_dir:
        target_path = Path(target_dir).resolve()
        if not target_path.is_dir():
            if RICH_AVAILABLE:
                console.print(f"[red]❌ Not a directory: {target_dir}[/red]")
            else:
                cprint(f"Not a directory: {target_dir}")
            return 1
    else:
        target_path = original_cwd

    os.chdir(target_path)
    logger.debug("Scanning directory %s", target_path)

    try:
        if RICH_AVAILABLE:
            console.print(
                Panel(
                    "📥 [bold]Import Existing Project[/bold]\n\n"
                    "I'll analyze your existing code and generate FLUID contracts.\n"
                    "Supported: dbt projects, Terraform, SQL files",
                    title="FLUID Import",
                    border_style="yellow",
                )
            )
        else:
            cprint("📥 FLUID Import")
            cprint("Scanning for an existing project...")

        # Detect project type
        detector = detect_project_type(target_path)

        if not detector:
            if RICH_AVAILABLE:
                console.print(
                    "\n[yellow]❌ No recognized project found in current directory[/yellow]\n"
                )
                console.print("Supported project types:")
                console.print("  • dbt projects (dbt_project.yml)")
                console.print("  • Terraform (*.tf files)")
                console.print("  • SQL files (*.sql)")
                console.print("\n💡 Starting fresh? Try instead:")
                console.print("  [cyan]$ fluid demo[/cyan]                      ← zero-setup demo")
                console.print(
                    "  [cyan]$ fluid init my-project --quickstart[/cyan]  ← customer-360 scaffold"
                )
            else:
                cprint("\n❌ No recognized project found")
                cprint("Try: fluid demo  or  fluid init my-project --quickstart")
            return 1

        # A dbt project has one importer, the one that reads its manifest.
        if isinstance(detector, DbtDetector):
            return _import_dbt_project(args, logger, target_path)

        # Scan the project
        scan_results = detector.scan(target_path, logger)

        # Show scan results
        show_scan_results(scan_results)

        # Ask for confirmation (unless --yes)
        if RICH_AVAILABLE and not getattr(args, "yes", False):
            if not Confirm.ask("\n📝 Generate FLUID contracts from this project?", default=True):
                console.print("Cancelled.")
                return 0

        # Generate contracts
        try:
            contracts = generate_contracts_from_scan(scan_results, args.provider, logger)
        except ValueError as exc:
            if RICH_AVAILABLE:
                console.print(literal_error_text(f"❌ {exc}", "red"))
            else:
                cprint_literal(f"\n❌ {exc}")
            return 1

        # Nothing is written, and no success is reported, for a contract that the
        # next command would refuse.
        if not _pass_validation(contracts, scan_results["project_type"], logger):
            return 1

        _write_scanned(contracts, target_path, force=bool(getattr(args, "force", False)))

        # NOTE: CI/CD scaffolding intentionally not generated here.  Users
        # who want Jenkinsfile / GitHub Actions / GitLab CI / Cloud Build
        # configs should run ``fluid generate ci`` explicitly: import
        # should produce predictable artifacts, not interactively prompt
        # for cloud-platform-specific files.

        # Show migration summary
        show_migration_summary(contracts, scan_results, logger)

        # Hint about the complementary CI/CD command
        if RICH_AVAILABLE:
            console.print(
                "\n[dim]Want CI/CD? Run [bold]fluid generate ci --system <system>[/bold] "
                "to generate Jenkins/GitHub Actions/GitLab CI configs.[/dim]"
            )

        return 0

    except FluidUserError:
        # A typed refusal already says what, why and what to do next.
        raise
    except Exception as e:
        error(logger, "import_failed", error=str(e))
        if RICH_AVAILABLE:
            console.print(literal_error_text(f"❌ Import failed: {e}", "red"))
        return 1

    finally:
        # Restore the original working directory so we don't leak state
        # to callers (long-running processes, test runners, etc.).
        try:
            os.chdir(original_cwd)
        except OSError:
            logger.debug("Could not restore original cwd %s", original_cwd)
