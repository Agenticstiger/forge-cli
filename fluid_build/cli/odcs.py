# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/cli/odcs.py
"""
ODCS (Open Data Contract Standard) CLI Commands

Commands for bidirectional conversion between FLUID and ODCS formats.
"""

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import click

from fluid_build._console import _redact_error_str
from fluid_build._contract_loader import contract_for_engines
from fluid_build._extension_content import leave_out_extensions
from fluid_build.cli import _odcs_version
from fluid_build.cli._common import CLIError, write_report
from fluid_build.cli._errors import FluidUserError
from fluid_build.cli._export_env import resolve_for_export
from fluid_build.cli.console import cprint, cprint_literal
from fluid_build.cli.console import error as console_error
from fluid_build.loader import load_contract
from fluid_build.providers.odcs import OdcsProvider
from fluid_build.providers.odcs.versions import SUPPORTED_VERSIONS
from fluid_build.util.masked_values import mask_emitted

_DOC = "https://agenticstiger.github.io/forge_docs/cli/odcs.html"


@click.group(name="odcs")
def odcs_cli():
    """
    ODCS (Open Data Contract Standard) commands.

    Bidirectional conversion between FLUID and ODCS v3.1.0 format.
    """
    pass


@odcs_cli.command(name="export")
@click.argument("contract", type=click.Path(exists=True))
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output file path (default: <contract-name>-odcs.yaml). Ignored when --per-port is used.",
)
@click.option(
    "--format",
    "-f",
    type=click.Choice(["yaml", "json"], case_sensitive=False),
    default="yaml",
    help="Output format (default: yaml)",
)
@click.option("--quality/--no-quality", default=True, help="Include quality checks (default: true)")
@click.option("--sla/--no-sla", default=True, help="Include SLA properties (default: true)")
@click.option(
    "--expose-id",
    "-e",
    default=None,
    metavar="EXPOSE_ID",
    help=(
        "Export a single output port by its exposeId. "
        "Produces one ODCS contract scoped to that port with id "
        "'<product-id>.<exposeId>'. Mutually exclusive with --per-port."
    ),
)
@click.option(
    "--per-port",
    is_flag=True,
    default=False,
    help=(
        "Export every output port as a separate ODCS file "
        "(product.odcs.<exposeId>.<format> written to the same directory "
        "as --output, or the current directory if --output is omitted). "
        "Mutually exclusive with --expose-id."
    ),
)
@click.option("--odcs-version", default=None, metavar="VERSION", help=_odcs_version.HELP)
def export_command(
    contract: str,
    output: Optional[str],
    format: str,
    quality: bool,
    sla: bool,
    expose_id: Optional[str],
    per_port: bool,
    odcs_version: Optional[str],
):
    """
    Export FLUID contract to ODCS format.

    Example:
        fluid odcs export my-contract.yaml
        fluid odcs export my-contract.yaml -o contract.json -f json
        fluid odcs export my-contract.yaml --expose-id bitcoin_prices_table
        fluid odcs export my-contract.yaml --per-port -o standards/product.odcs.yaml
        fluid odcs export my-contract.yaml --no-quality
    """
    logger = logging.getLogger(__name__)

    if expose_id and per_port:
        raise click.UsageError("--expose-id and --per-port are mutually exclusive.")
    try:
        version = _odcs_version.requested(argparse.Namespace(odcs_version=odcs_version))
    except CLIError as exc:
        raise click.BadParameter(exc.context["message"], param_hint="--odcs-version") from exc

    try:
        # Load FLUID contract
        click.echo(f"Loading FLUID contract: {contract}")
        fluid_contract = resolve_for_export(
            leave_out_extensions(
                contract_for_engines(load_contract(contract), names=False), "The ODCS export"
            )
        )

        # Configure provider
        provider = OdcsProvider(version=version)
        provider.include_quality_checks = quality
        provider.include_sla = sla

        click.echo(f"Exporting to ODCS {provider.odcs_version}...")

        # ── Per-port mode ────────────────────────────────────────────────────
        if per_port:
            out_dir = Path(output).parent if output else Path(".")
            # Not created up front: ``write_output`` makes the parent as it
            # writes, so a refused export (a contract-id collision, say) leaves
            # no empty directory behind — matching ``fluid odps export``.
            results = provider.render_all_ports(fluid_contract, out_dir=out_dir, fmt=format)
            if not results:
                click.echo("WARNING: No exposes found in contract — nothing exported.", err=True)
                return
            for eid, odcs in results:
                out_path = out_dir / f"product.odcs.{eid}.{format}"
                click.echo(f"✓ Exported {eid} → {out_path}")
                click.echo(
                    f"  ID: {odcs.get('id')}  status: {odcs.get('status')}  version: {odcs.get('version')}"
                )
            return

        # ── Single-expose mode ───────────────────────────────────────────────
        if expose_id:
            if not output:
                contract_path = Path(contract)
                output = contract_path.stem + f"-odcs-{expose_id}.{format}"
            odcs_contract = provider.render(
                fluid_contract, out=output, fmt=format, expose_id=expose_id
            )
            click.echo(f"✓ Successfully exported expose '{expose_id}' to {output}")
        else:
            # ── Legacy mode: all exposes merged into one file ────────────────
            if not output:
                contract_path = Path(contract)
                output = contract_path.stem + f"-odcs.{format}"
            odcs_contract = provider.render(fluid_contract, out=output, fmt=format)
            click.echo(f"✓ Successfully exported to {output}")

        # Show summary
        schema = odcs_contract.get("schema", [])
        servers = odcs_contract.get("servers", [])

        click.echo(f"\nData Contract: {odcs_contract.get('name', odcs_contract.get('id'))}")
        click.echo(f"ID: {odcs_contract.get('id')}")
        click.echo(f"Version: {odcs_contract.get('version')}")
        click.echo(f"Status: {odcs_contract.get('status')}")
        click.echo(f"Schema Fields: {len(schema)}")
        click.echo(f"Servers: {len(servers)}")

        if servers:
            click.echo("\nServers:")
            for server in servers:
                click.echo(f"  - {server.get('name')} ({server.get('type')})")

    except Exception as e:
        logger.error(f"Export failed: {e}", exc_info=True)
        click.echo(f"✗ Export failed: {_redact_error_str(e)}", err=True)
        raise click.Abort()


@odcs_cli.command(name="import")
@click.argument("odcs_file", type=click.Path(exists=True))
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output file path (default: <contract-name>-fluid.yaml)",
)
@click.option(
    "--format",
    "-f",
    type=click.Choice(["yaml", "json"], case_sensitive=False),
    default="yaml",
    help="Output format (default: yaml)",
)
@click.option("--force", is_flag=True, help="Overwrite an output file that holds something else")
def import_command(odcs_file: str, output: Optional[str], format: str, force: bool):
    """
    Import ODCS contract to FLUID format.

    Example:
        fluid odcs import contract.yaml
        fluid odcs import contract.json -o my-contract.yaml
    """
    logger = logging.getLogger(__name__)

    try:
        # Import ODCS contract
        click.echo(f"Loading ODCS contract: {odcs_file}")
        provider = OdcsProvider()

        # Generate output path if not specified
        if not output:
            odcs_path = Path(odcs_file)
            output = odcs_path.stem + f"-fluid.{format}"

        note, fluid_contract = _imported(provider, odcs_file, output)

        # Write FLUID contract
        text = _contract_text(fluid_contract, format)
        written = fluid_contract.get("fluidVersion")
        _write_import(output, text, force=force, written=written, note=note)

        click.echo(f"✓ Successfully imported to {output}")

        # Show summary
        exposes = fluid_contract.get("exposes", [])
        expects = fluid_contract.get("expects", [])

        click.echo(f"\nFLUID Contract: {fluid_contract['metadata']['name']}")
        click.echo(f"ID: {fluid_contract['contract']['id']}")
        click.echo(f"Version: {fluid_contract['metadata']['version']}")
        click.echo(f"Status: {fluid_contract['metadata']['status']}")
        click.echo(f"Exposes: {len(exposes)}")
        click.echo(f"Expects: {len(expects)}")

    except FluidUserError as e:  # a file that is there and holds something else
        click.echo(f"✗ Import failed: {_redact_error_str(f'{e.what}: {e.why} {e.fix}')}", err=True)
        raise click.Abort()
    except CLIError as e:  # a folder link that leads outside the working folder
        click.echo(f"✗ Import failed: {_redact_error_str(e.message)}", err=True)
        raise click.Abort()
    except Exception as e:
        logger.error(f"Import failed: {e}", exc_info=True)
        click.echo(f"✗ Import failed: {_redact_error_str(e)}", err=True)
        raise click.Abort()


@odcs_cli.command(name="validate")
@click.argument("odcs_file", type=click.Path(exists=True))
def validate_command(odcs_file: str):
    """
    Validate ODCS contract file against JSON Schema.

    Example:
        fluid odcs validate contract.yaml
    """
    logger = logging.getLogger(__name__)

    try:
        # Load ODCS file
        click.echo(f"Loading ODCS file: {odcs_file}")

        from fluid_build.cli._common import load_yaml_json

        file_path = Path(odcs_file)
        odcs_data = load_yaml_json(file_path)

        # Validate using provider
        provider = OdcsProvider()
        provider.validate_contract(odcs_data)

        click.echo("✓ Validation passed")

        # Show summary
        schema = odcs_data.get("schema", [])
        servers = odcs_data.get("servers", [])

        click.echo(f"\nData Contract: {odcs_data.get('name', odcs_data.get('id'))}")
        click.echo(f"ID: {odcs_data.get('id')}")
        click.echo(f"Version: {odcs_data.get('version')}")
        click.echo(f"API Version: {odcs_data.get('apiVersion')}")
        click.echo(f"Status: {odcs_data.get('status')}")
        click.echo(f"Schema Fields: {len(schema)}")
        click.echo(f"Servers: {len(servers)}")

    except Exception as e:
        logger.error(f"Validation failed: {e}", exc_info=True)
        click.echo(f"✗ Validation failed: {_redact_error_str(e)}", err=True)
        raise click.Abort()


@odcs_cli.command(name="info")
def info_command():
    """
    Show ODCS provider information.
    """
    provider = OdcsProvider()

    click.echo("ODCS (Open Data Contract Standard) Provider")
    click.echo("=" * 50)
    click.echo(f"Version: {provider.odcs_version} (default)")
    click.echo("Writes: " + ", ".join(SUPPORTED_VERSIONS) + " (--odcs-version)")
    click.echo(f"Specification: {provider.odcs_spec_url}")
    click.echo("\nCapabilities:")

    caps = provider.capabilities()
    for cap, enabled in caps.items():
        status = "✓" if enabled else "✗"
        click.echo(f"  {status} {cap}")

    click.echo("\nSupported Formats:")
    click.echo("  - YAML (import/export)")
    click.echo("  - JSON (import/export)")

    click.echo("\nJSON Schema:")
    if provider.schema:
        click.echo(f"  ✓ Loaded ({provider.odcs_version})")
    else:
        click.echo("  ✗ Not found")

    click.echo("\nUsage:")
    click.echo("  fluid odcs export <contract.yaml>      # FLUID → ODCS")
    click.echo("  fluid odcs import <contract.yaml>      # ODCS → FLUID")
    click.echo("  fluid odcs validate <contract.yaml>    # Validate ODCS")


if __name__ == "__main__":
    odcs_cli()


def register(subparsers) -> None:
    """Register ODCS commands with the main CLI."""

    odcs = subparsers.add_parser(
        "odcs",
        help="ODCS (Open Data Contract Standard - Bitol.io) commands",
        description="""
        Work with ODCS (Open Data Contract Standard) format from Bitol.io.
        
        ODCS provides bidirectional conversion between FLUID and ODCS formats,
        supporting data contract schema, quality, and SLA specifications.
        
        Official Specification: https://github.com/bitol-io/open-data-contract-standard
        """,
    )

    odcs_sub = odcs.add_subparsers(dest="odcs_command", help="ODCS operations")

    # odcs export
    export = odcs_sub.add_parser("export", help="Export FLUID contract to ODCS format")
    export.add_argument("contract", help="Path to FLUID contract file")
    export.add_argument("--output", "-o", help="Output file path")
    export.add_argument(
        "--format", "-f", choices=["yaml", "json"], default="yaml", help="Output format"
    )
    export.add_argument("--no-quality", action="store_true", help="Exclude quality checks")
    export.add_argument("--no-sla", action="store_true", help="Exclude SLA properties")
    export.add_argument("--env", help="Environment name for overlay application")
    _odcs_version.add_argument(export)
    export.set_defaults(func=lambda args, logger=None: _run_odcs_export(args))

    # odcs import
    import_cmd = odcs_sub.add_parser("import", help="Import ODCS contract to FLUID format")
    import_cmd.add_argument("odcs_file", help="Path to ODCS contract file")
    import_cmd.add_argument("--output", "-o", help="Output file path")
    import_cmd.add_argument(
        "--format", "-f", choices=["yaml", "json"], default="yaml", help="Output format"
    )
    import_cmd.add_argument(
        "--force", action="store_true", help="Overwrite an output file that holds something else"
    )
    import_cmd.set_defaults(func=lambda args, logger=None: _run_odcs_import(args))

    # odcs validate
    validate = odcs_sub.add_parser(
        "validate",
        help="Validate ODCS contract file",
        description=(
            "Validate an ODCS YAML/JSON file. Default: jsonschema first-pass + "
            "vowl second-pass (when installed via `pip install 'data-product-forge[odcs-strict]'`). "
            "All violations are collected — exit code is 1 if any check fails."
        ),
    )
    validate.add_argument("odcs_file", help="Path to ODCS file")
    validate.add_argument(
        "--report",
        dest="report",
        default=None,
        help="Write structured JSON validation report to this path (for CI gates).",
    )
    validate.add_argument(
        "--roundtrip",
        action="store_true",
        help="Also verify the contract round-trips losslessly through "
        "OdcsProvider.import_contract → render and report any diff.",
    )
    validate.add_argument(
        "--no-vowl",
        dest="vowl",
        action="store_false",
        default=True,
        help="Skip the vowl second-pass even if installed.",
    )
    validate.set_defaults(func=lambda args, logger=None: _run_odcs_validate(args))

    # odcs info
    info = odcs_sub.add_parser("info", help="Show ODCS provider information")
    info.set_defaults(func=lambda args, logger=None: _run_odcs_info(args))


def _run_odcs_export(args):
    """Run ODCS export command."""
    import logging

    from fluid_build.cli.bootstrap import load_contract_with_overlay

    logger = logging.getLogger(__name__)

    # Load contract
    fluid_contract = resolve_for_export(
        leave_out_extensions(
            load_contract_with_overlay(
                args.contract, getattr(args, "env", None), logger, names=False
            ),
            "The ODCS export",
        )
    )

    # Configure provider
    provider = OdcsProvider(version=_odcs_version.requested(args))
    if args.no_quality:
        provider.include_quality_checks = False
    if args.no_sla:
        provider.include_sla = False

    # Generate output path if not specified
    if not args.output:
        from pathlib import Path

        contract_path = Path(args.contract)
        args.output = contract_path.stem + f"-odcs.{args.format}"

    # Export
    from fluid_build.util.own_files import OwnFileRefused

    try:
        provider.render(fluid_contract, out=args.output, fmt=args.format)
    except OwnFileRefused as refused:
        from fluid_build.cli.security import output_path_leads_outside

        raise output_path_leads_outside(refused, args.output) from None
    cprint(f"✓ Exported to {args.output}")
    return 0


def _imported(provider: Any, odcs_file: str, output: str) -> Tuple[Optional[str], Dict[str, Any]]:
    """The contract imported from ``odcs_file``, for the version of the one at ``output`` when
    the document says as much in it as in the version the import writes by itself; a version the
    document records stands before both. With it, the line that says what had no place in the
    version held there, when that is why it was not kept."""
    from fluid_build.cli.import_workflow._held_version import (
        held_version,
        not_kept_line,
        schema_takes,
    )

    held = held_version(Path(output))
    contract = provider.import_contract(odcs_file)
    if held is None or held == contract.get("fluidVersion"):
        return None, contract
    written = contract["fluidVersion"]
    aside = provider.import_contract(odcs_file, fallback_version=held)
    if aside == contract:  # the document records its version
        return None, contract
    lost = _lost(contract, aside)
    if aside["fluidVersion"] == held and not lost and schema_takes(aside):
        return None, aside
    return not_kept_line(output, held, lost, written), contract


def _lost(written: Mapping[str, Any], kept: Mapping[str, Any]) -> List[str]:
    """What ``written`` says in its own fields that ``kept``, the same document imported for
    another version, does not: each field by its path.

    ``extensions`` is where a version keeps what it has no field for, so it is not counted, and
    neither is the contract's own ``version``, which a version without a root field for it keeps
    there and repeats on the expose."""
    found: Dict[str, None] = {}

    def walk(ours: Any, theirs: Any, path: str) -> None:
        if isinstance(ours, Mapping) and isinstance(theirs, Mapping):
            for key, value in ours.items():
                below = f"{path}.{key}" if path else str(key)
                if key in theirs:
                    walk(value, theirs[key], below)
                else:
                    found[below] = None
        elif isinstance(ours, list) and isinstance(theirs, list) and len(ours) == len(theirs):
            for one, other in zip(ours, theirs, strict=True):
                walk(one, other, path)
        elif ours != theirs:
            found[path] = None

    apart = {"fluidVersion", "extensions"}
    bucket = (kept.get("extensions") or {}).get("odcs") or {}
    if "version" not in kept and bucket.get("version") == written.get("version"):
        apart.add("version")
    walk({k: v for k, v in written.items() if k not in apart}, kept, "")
    return ["column quality rules" if p == "exposes.contract.schema.quality" else p for p in found]


def _write_import(
    output: str, text: str, *, force: bool, written: Any = None, note: Optional[str] = None
) -> None:
    """Write the imported contract, over no file that holds something else."""
    from fluid_build.cli._existing_files import REPLACEABLE, write_one
    from fluid_build.cli.import_workflow._held_version import version_line

    # read before the file is replaced
    said = note or (version_line(Path(output), written, recorded=True) if written else None)
    state = write_one(
        Path(output),
        text,
        lambda content: write_report(output, content),
        force=force,
        out="--output",
        doc=_DOC,
    )
    if said and state in REPLACEABLE:
        click.echo(said)


def _run_odcs_import(args):
    """Run ODCS import command."""
    from pathlib import Path

    import yaml

    from fluid_build.util.safe_yaml import UnsafeYamlError

    # Import ODCS
    provider = OdcsProvider()

    # Generate output path if not specified
    if not args.output:
        odcs_path = Path(args.odcs_file)
        args.output = odcs_path.stem + f"-fluid.{args.format}"

    try:
        note, fluid_contract = _imported(provider, args.odcs_file, args.output)
    except (UnsafeYamlError, yaml.YAMLError) as exc:
        console_error(f"Error importing: {exc}")
        return 1

    # Write FLUID contract
    _write_import(
        args.output,
        _contract_text(fluid_contract, args.format),
        force=bool(getattr(args, "force", False)),
        written=fluid_contract.get("fluidVersion"),
        note=note,
    )

    from fluid_build.cli._import_runs import note_what_runs

    note_what_runs(fluid_contract)

    # Check our own work before claiming success. The importer used to print
    # "✓ Imported" for a file `fluid validate` then rejected — an ODCS document
    # with `slaProperties` or property-level `classification` produced a
    # contract that failed FLUID's own schema, and nothing said so until the
    # user ran a separate command. The mappers are fixed, but a *silent* pass is
    # the part that made those bugs expensive, so the guarantee is enforced here
    # rather than assumed: whatever we write, we validate, and a bad import
    # exits non-zero with the reasons.
    errors = _validate_imported_contract(fluid_contract)
    if errors:
        console_error("Not a valid FLUID contract")
        console_error(f"  wrote {args.output} ({len(errors)} schema error(s))")
        for line in errors[:20]:
            console_error(f"    - {line}")
        if len(errors) > 20:
            console_error(f"    (+{len(errors) - 20} more)")
        console_error("  Kept the file so you can inspect it.")
        console_error("  This is a FLUID importer bug; please report it with the ODCS source.")
        return 1

    cprint(f"✓ Imported to {args.output}")
    return 0


def _contract_text(contract: dict, fmt: str) -> str:
    """An imported FLUID contract as the text written for it, YAML or JSON."""
    if fmt == "yaml":
        import yaml

        return yaml.dump(contract, default_flow_style=False, sort_keys=False)
    return json.dumps(contract, indent=2)


def _validate_imported_contract(contract: dict) -> list:
    """Validate the freshly-imported contract against its own declared schema.

    Returns a list of human-readable violations; empty means valid. Offline
    only — an import must not depend on network reachability, and a schema we
    cannot load is reported as such rather than treated as a pass.
    """
    from fluid_build.schema_manager import FluidSchemaManager

    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    return [] if result.is_valid else list(result.errors)


def _brief(message: str, limit: int = 120) -> str:
    """``message`` cut to ``limit`` characters, keeping a line-break hint whole: cut,
    ``... block keeps and |`` reads as advice to use ``|``."""
    from fluid_build.schema_manager import LINE_BREAK_HINT

    head = message.removesuffix(LINE_BREAK_HINT)
    return head[:limit] + message[len(head) :]


def _run_odcs_validate(args):
    """Run ODCS validate command — multi-pass with structured report.

    Passes:
      1. jsonschema against the vendored ODCS schema of the version the document
         declares (v3.1.0 or v3.2.0). ALL violations collected via
         collect_errors().
      2. vowl second-pass (when installed via the ``odcs-strict`` extra).
         Catches semantic issues jsonschema misses (format validation,
         unevaluated-properties enforcement, …).
      3. (opt-in) round-trip: import → render → diff. Catches mapper
         regressions that don't break the spec but lose data.

    Exit code is 1 iff any pass surfaces a violation. With ``--report PATH``
    every result is also serialised to a JSON file for CI gates.
    """
    from pathlib import Path

    import yaml

    from fluid_build.cli._common import load_yaml_json
    from fluid_build.providers.odcs.validation import (
        collect_errors,
        load_schema_for,
        roundtrip_check,
        validate_via_vowl,
    )
    from fluid_build.providers.odcs.versions import DEFAULT_VERSION, version_of
    from fluid_build.util.safe_yaml import UnsafeYamlError

    file_path = Path(args.odcs_file)
    report: dict = {
        "file": str(file_path),
        "passes": {},
        "ok": True,
    }
    try:
        odcs_data = load_yaml_json(file_path)
    except (UnsafeYamlError, yaml.YAMLError) as exc:
        cprint_literal(f"✗ Validation failed: {exc}")
        report["passes"]["parse"] = {"ok": False, "error": str(exc)[:300]}
        report["ok"] = False
        _write_validate_report(args, report)
        return 1

    # Pass 1: jsonschema (multi-error), against the schema of the version the
    # document declares in apiVersion (v3.1.0 when it declares none, or one with
    # no vendored schema).
    schema = load_schema_for(odcs_data)
    if schema:
        errors = collect_errors(odcs_data, schema)
        report["passes"]["jsonschema"] = {
            "ok": not errors,
            "errors": errors,
        }
        if errors:
            report["ok"] = False
            cprint(f"✗ jsonschema: {len(errors)} error(s)")
            for e in errors[:10]:
                # markup=False: the message quotes the value, and "[/]" in it is a Rich tag.
                cprint(f"   {e['path'] or '<root>'}: {_brief(e['message'])}", markup=False)
            if len(errors) > 10:
                cprint(f"   ... +{len(errors) - 10} more")
        else:
            cprint("✓ jsonschema: clean")
    else:
        report["passes"]["jsonschema"] = {
            "ok": False,
            "errors": [],
            "skipped": "schema not vendored",
        }

    # Pass 2 — vowl (opt-in; defaults on when installed)
    vowl_enabled = getattr(args, "vowl", True)
    if vowl_enabled:
        try:
            diag = validate_via_vowl(odcs_data)
        except Exception as exc:  # noqa: BLE001 — vowl bundles its own errors
            report["passes"]["vowl"] = {"ok": False, "error": str(exc)[:300]}
            report["ok"] = False
            cprint_literal(f"✗ vowl: {type(exc).__name__}: {str(exc)[:200]}")
        else:
            if diag is None:
                report["passes"]["vowl"] = {"ok": True, "skipped": "vowl not installed"}
                # markup=False: Rich would read ``[odcs-strict]`` as a tag and drop it.
                cprint(
                    "○ vowl: not installed (pip install 'data-product-forge[odcs-strict]')",
                    markup=False,
                )
            elif "skipped" in diag:
                report["passes"]["vowl"] = {"ok": True, "skipped": diag["skipped"]}
                cprint(f"○ vowl: skipped, {diag['skipped']}", markup=False)
            else:
                report["passes"]["vowl"] = {"ok": True, "diagnostics": diag}
                cprint(
                    f"✓ vowl: api={diag.get('api_version')} "
                    f"schemas={len(diag.get('schemas', []))} "
                    f"checks={diag.get('total_checks')}"
                )

    # Pass 3 — round-trip (opt-in)
    if getattr(args, "roundtrip", False):
        try:
            rt = OdcsProvider(version=version_of(odcs_data) or DEFAULT_VERSION).roundtrip_check(
                odcs_data
            )
        except Exception as exc:  # noqa: BLE001
            report["passes"]["roundtrip"] = {"ok": False, "error": str(exc)[:300]}
            report["ok"] = False
            cprint_literal(f"✗ roundtrip: {type(exc).__name__}: {str(exc)[:200]}")
        else:
            report["passes"]["roundtrip"] = rt
            if rt["equal"]:
                cprint("✓ roundtrip: lossless")
            else:
                report["ok"] = False
                cprint(
                    f"✗ roundtrip: missing={len(rt['missing'])} "
                    f"extra={len(rt['extra'])} changed={len(rt['changed'])}"
                )

    _write_validate_report(args, report)
    return 0 if report["ok"] else 1


def _write_validate_report(args, report: dict) -> None:
    """Write the optional structured report (CI gate) for ``--report``."""
    if getattr(args, "report", None):
        report_path = Path(args.report)
        # The report quotes the document's values: masked as emitted output is (``mask_emitted``).
        write_report(args.report, json.dumps(mask_emitted(report), indent=2, default=str))
        cprint(f"📄 Report: {report_path}")


def _run_odcs_info(args):
    """Run ODCS info command."""
    from fluid_build.providers.odcs.versions import SUPPORTED_VERSIONS

    provider = OdcsProvider()
    cprint("ODCS (Open Data Contract Standard) Provider")
    cprint("=" * 50)
    cprint(f"Version: {provider.odcs_version} (default)")
    cprint("Writes: " + ", ".join(SUPPORTED_VERSIONS) + " (--odcs-version)")
    cprint(f"Specification: {provider.odcs_spec_url}")
    cprint(f"Schema: {'Loaded' if provider.schema else 'Not found'}")
    return 0
