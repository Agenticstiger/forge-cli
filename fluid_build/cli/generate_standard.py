# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate standard`` subcommand.

Exports FLUID contracts to industry-standard data product formats.

Two standards share the initials ODPS: Bitol's Open Data Product Standard
v1.0.0 and the Open Data Product Specification v4.1 (Linux Foundation). They are
different documents with different schemas, and each has its own format name
here.

Supported formats:
    odps        Bitol's Open Data Product Standard v1.0.0 (bare product YAML);
                the short name for ``odps-bitol``
    odps-bitol  Bitol's Open Data Product Standard v1.0.0, same output as ``odps``
    odcs        Open Data Contract Standard v3.1 (Bitol.io) — per-port
    odps-v4.1   Open Data Product Specification v4.1 (Linux Foundation), JSON
    opds        Deprecated alias of ``odps-v4.1``

Usage:
    fluid generate standard contract.fluid.yaml --format odps-bitol
    fluid generate standard contract.fluid.yaml --format odps-v4.1
    fluid generate standard --list
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from fluid_build._extension_content import leave_out_extensions
from fluid_build.cli.console import cprint
from fluid_build.cli.console import error as console_error

from . import _odcs_version
from ._common import CLIError, load_contract_with_overlay, write_json
from ._export_env import resolve_for_export
from ._logging import info


def _write_text(path: str, text: str) -> None:
    """Write an export at ``path``, never through a link (``util/own_files``, imported when
    used so the CLI's start stays light)."""
    from fluid_build.util.own_files import write_text

    write_text(path, text)


# ``odps`` and ``odps-bitol`` write Bitol's standard, ``odps-v4.1`` writes the
# Specification, and ``opds`` is a deprecated alias of ``odps-v4.1``.
SUPPORTED_FORMATS = ["odps", "odps-bitol", "odcs", "odps-v4.1", "opds"]

# Format aliases that resolve to a key the dispatcher knows. ``opds`` is the
# historical letter-swap of ``odps``; it has always written the Open Data Product
# Specification v4.1, so it resolves to ``odps-v4.1`` and not to ``odps``, which
# is Bitol's standard. ``odps-bitol`` is the long spelling of ``odps``.
FORMAT_ALIASES = {
    "odps-bitol": "odps",  # explicit, no deprecation warning
}
DEPRECATED_FORMAT_ALIASES = {
    "opds": "odps-v4.1",  # historical default of this letter-swap, kept stable
}

DEFAULT_OUTPUTS = {
    "odps": "runtime/exports/product.odps.yaml",
    "odps-bitol": "runtime/exports/product.odps-bitol.yaml",
    "odcs": "runtime/exports/product.odcs.yaml",
    "odps-v4.1": "runtime/exports/product.odps-v4.1.json",
}


def register_subcommand(subparsers: argparse._SubParsersAction):
    """Register as a subcommand of ``fluid generate``."""
    p = subparsers.add_parser(
        "standard",
        help="Export to data product standards (ODPS Bitol v1.0.0, ODPS v4.1, ODCS)",
        description=(
            "Export a FLUID contract to an industry-standard data product format.\n\n"
            "Two standards share the initials ODPS: Bitol's Open Data Product\n"
            "Standard v1.0.0 and the Open Data Product Specification v4.1\n"
            "(Linux Foundation).\n\n"
            "Supported formats:\n"
            "  odps        Short name for odps-bitol (same output)\n"
            "  odps-bitol  Bitol's Open Data Product Standard v1.0.0, bare product YAML\n"
            "  odcs        Open Data Contract Standard v3.1 (Bitol.io), or v3.2 with\n"
            "              --odcs-version 3.2.0; per-port\n"
            "  odps-v4.1   Open Data Product Specification v4.1 (Linux Foundation), JSON\n"
            "  opds        Deprecated alias of odps-v4.1 (same output)\n"
        ),
        epilog="""Examples:
  # Bitol's Open Data Product Standard v1.0.0:
  fluid generate standard contract.fluid.yaml --format odps-bitol

  # The Open Data Product Specification v4.1 (Linux Foundation):
  fluid generate standard contract.fluid.yaml --format odps-v4.1 -o out.json

  fluid generate standard --list
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("contract", nargs="?", help="contract.fluid.yaml")
    p.add_argument(
        "--format",
        "-f",
        dest="standard_format",
        choices=SUPPORTED_FORMATS,
        help="Target standard format",
    )
    p.add_argument("--out", "-o", help="Output file path (auto-detected if not set)")
    p.add_argument("--env", help="Environment overlay")
    _odcs_version.add_argument(p, help_suffix=" (only with --format odcs)")
    p.add_argument(
        "--list", dest="list_formats", action="store_true", help="List supported formats"
    )
    p.set_defaults(generate_sub="standard", func=_run_from_generate)


def _run_from_generate(args, logger: logging.Logger) -> int:
    """Entry point when called via ``fluid generate standard``."""
    return run(args, logger)


def run(args, logger: logging.Logger) -> int:
    if getattr(args, "list_formats", False):
        cprint("Supported data product standard formats:\n")
        for fmt in SUPPORTED_FORMATS:
            cprint(f"  {fmt:<14} {_format_description(fmt)}")
        cprint("\nUsage: fluid generate standard contract.fluid.yaml --format <format>")
        return 0

    fmt = getattr(args, "standard_format", None)
    if not fmt:
        cprint("Error: --format is required. Use --list to see available formats.")
        return 1

    contract_path = getattr(args, "contract", None)
    if not contract_path:
        cprint("Error: contract path is required.")
        return 1

    try:
        return _export_format(fmt, contract_path, args, logger)
    except CLIError:
        raise
    except Exception as e:
        raise CLIError(1, f"generate_standard_{fmt}_failed", {"error": str(e)})


def _format_description(fmt: str) -> str:
    descriptions = {
        "odps": "Short name for 'odps-bitol' (Bitol's Open Data Product Standard v1.0.0)",
        "odps-bitol": "Bitol's Open Data Product Standard v1.0.0",
        "odcs": "Open Data Contract Standard v3.1 (Bitol.io; v3.2 with --odcs-version), per exposed port",
        "odps-v4.1": "Open Data Product Specification v4.1 (Linux Foundation), JSON",
        "opds": "Deprecated alias of 'odps-v4.1'",
    }
    return descriptions.get(fmt, fmt)


def _export_format(fmt: str, contract_path: str, args, logger: logging.Logger) -> int:
    """Delegate to the appropriate exporter.

    Aliases resolve to a canonical key BEFORE dispatch — both ``FORMAT_ALIASES``
    (silent) and ``DEPRECATED_FORMAT_ALIASES`` (with WARNING) collapse here.
    The dispatch table is keyed on the canonical names only.
    """
    env = getattr(args, "env", None)
    if fmt in DEPRECATED_FORMAT_ALIASES:
        canonical = DEPRECATED_FORMAT_ALIASES[fmt]
        logger.warning(
            "deprecated_format_alias",
            extra={"alias": fmt, "canonical": canonical},
        )
        # Banner goes to STDERR so users piping the exporter's stdout to a
        # file (`... > out.json`) get clean JSON without the warning bleed.
        console_error(
            f"WARNING: --format {fmt} is a deprecated alias of --format {canonical} "
            f"(the Open Data Product Specification v4.1, Linux Foundation). "
            f"Bitol's Open Data Product Standard v1.0.0 is --format odps-bitol."
        )
        fmt = canonical
    elif fmt in FORMAT_ALIASES:
        fmt = FORMAT_ALIASES[fmt]

    out = getattr(args, "out", None) or DEFAULT_OUTPUTS.get(
        fmt, f"runtime/exports/product.{fmt}.yaml"
    )
    odcs_version = _odcs_version.requested(args)
    if odcs_version is not None and fmt != "odcs":
        cprint("Error: --odcs-version applies to --format odcs only.")
        return 1

    if fmt == "odps":
        # Bitol ODPS v1.0.0 — the center-stage default.
        return _export_odps_bitol(contract_path, env, out, logger)
    elif fmt == "odcs":
        return _export_odcs(contract_path, env, out, logger, odcs_version=odcs_version)
    elif fmt == "odps-v4.1":
        return _export_odps_v4_1(contract_path, env, out, logger)
    else:
        cprint(f"Unknown format: {fmt}")
        return 1


def _export_odps_v4_1(contract_path: str, env, out: str, logger: logging.Logger) -> int:
    """Export to LF/ODPI Open Data Product Specification v4.1 — JSON.

    Always v4.1, whatever ``ODPS_VERSION`` says: the format is named for the version.
    """
    from fluid_build.providers.opds.opds import OdpsProvider

    return _write_odps_document(OdpsProvider(version="4.1"), contract_path, env, out, logger)


def _write_odps_document(
    provider, contract_path: str, env, out: str, logger: logging.Logger
) -> int:
    """Write the document ``provider`` (an :class:`OdpsProvider`, v4.1 or v4.2) renders from the
    contract at ``contract_path`` to ``out``.

    Unwraps the provider's ``{..., artifacts: {...}}`` envelope so the on-disk file is the
    bare ODPS document (``{schema, version, product}``) per the upstream spec, not
    the FLUID-internal wrapper.
    """
    c = resolve_for_export(
        leave_out_extensions(
            load_contract_with_overlay(contract_path, env, logger, names=False),
            "The export",
        )
    )
    spec_name = f"Open Data Product Specification v{provider.opds_version}"
    rendered = provider.render(c)

    # Unwrap the provider's ``{opds_version, generator, ..., artifacts: {...}}``
    # envelope so the on-disk file is the bare ODPS doc.
    payload = rendered.get("artifacts", rendered) if isinstance(rendered, dict) else rendered

    write_json(out, payload)
    info(logger, "generate_standard_odps_v4_1_ok", out=out)
    print_left_out(rendered, spec_name)
    # Every format confirms what it wrote and where. Three of the five used to
    # write the file and print nothing at all, which is indistinguishable from
    # a no-op — including on the documented default (`--format odps`).
    validation = rendered.get("validation") if isinstance(rendered, dict) else None
    if isinstance(validation, dict) and not validation.get("valid", True):
        _print_stderr(
            f"✗ {out} does not conform to the {spec_name}: "
            f"{_first_error(validation.get('errors') or [])}"
        )
        return 1
    cprint(f"✓ Wrote 1 {spec_name} doc to {out}")
    return 0


def print_left_out(rendered, spec_name: str) -> None:
    """Name on stderr what the export of ``rendered`` did not write, and why, and each required
    value it wrote as a default."""
    if not isinstance(rendered, dict):
        return
    left_out = rendered.get("left_out")
    if left_out:
        _print_stderr(f"⚠ Left out of the {spec_name} document ({len(left_out)}):")
        for entry in left_out:
            _print_entry(entry, f"{entry['from']}: {entry['why']}")
    defaulted = rendered.get("defaulted")
    if defaulted:
        _print_stderr(f"⚠ Written as a default in the {spec_name} document ({len(defaulted)}):")
        for entry in defaulted:
            _print_entry(entry, f"{entry['field']}: {entry['value']}. {entry['why']}")


def _print_entry(entry: dict, text: str) -> None:
    where = f"{entry['contract']}: " if "contract" in entry else ""
    _print_stderr(_on_one_line(f"  - {where}{text}"))


def _on_one_line(line: str) -> str:
    """``line``, redacted, with every character that could start a new line or reorder the
    text spelled out: it quotes the contract."""
    from fluid_build._console import _redact_error_str

    return "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in _redact_error_str(line))


_ODPS_SPEC_NAME = "Open Data Product Specification v4.1"


def _first_error(errors: list) -> str:
    """The first validation error and how many more there are, on one line.

    The validator reports at most ten errors and ends the list with a
    ``... and N more errors`` entry; that count is added to the rest.
    """
    errors = [str(e) for e in errors]
    extra = 0
    if errors and errors[-1].startswith("... and "):
        digits = "".join(ch for ch in errors[-1] if ch.isdigit())
        extra = int(digits) if digits else 0
        errors = errors[:-1]
    if not errors:
        return "see the document"
    more = len(errors) - 1 + extra
    return errors[0] + (f" (and {more} more)" if more else "")


def _print_stderr(text: str) -> None:
    """One redacted line on stderr (``cprint`` writes to stdout)."""
    from fluid_build._console import _redact_error_str, _show_controls

    sys.stderr.write(_show_controls(_redact_error_str(text)) + "\n")


# Back-compat alias — earlier callers / tests may have imported these names.
_export_opds = _export_odps_v4_1
_export_odps = _export_odps_v4_1  # NOTE: when called via --format dispatch, the
# dispatcher remaps fmt before calling, so user-visible ``--format odps`` goes to
# Bitol. This direct symbol is only for callers that imported the function name.


def _export_odcs(
    contract_path: str,
    env,
    out: str,
    logger: logging.Logger,
    odcs_version: "str | None" = None,
) -> int:
    """Export to Open Data Contract Standard (Bitol.io), v3.1.0 unless ``odcs_version`` says
    v3.2.0: one file per port.

    ODCS is **per-exposed-port** by definition — every ``exposes[]`` entry in
    the FLUID contract becomes its own ``DataContract`` document. The CLI
    flag ``--out`` names a single file, so we have two modes:

    * If ``--out`` is a directory (or ends in ``/``) — emit
      ``product.odcs.<exposeId>.yaml`` per port into that directory and
      return the count.
    * If ``--out`` is a single file path — emit a multi-document YAML stream
      (``---``-separated) so the consumer can either slice with ``yq`` or
      load all ports in one read. Single-port contracts collapse to one
      document (no leading ``---``).

    The earlier fallback emitted a hand-rolled
    ``{kind, apiVersion, id, info}`` skeleton that did NOT validate against
    the vendored ODCS v3.1.0 schema; that path is gone — every emission now
    routes through :class:`OdcsProvider.render_all_ports`, which produces
    schema-conformant docs.
    """
    import yaml as _yaml

    from fluid_build.providers.odcs.provider import OdcsProvider

    # ``--env`` is accepted by this command, so it has to be applied here too.
    # Loading without the overlay exported the base contract and said nothing,
    # so `--env prod` silently produced the dev topic / database.
    c = resolve_for_export(
        leave_out_extensions(
            load_contract_with_overlay(contract_path, env, logger, names=False),
            "The export",
        )
    )
    provider = OdcsProvider(version=odcs_version)
    results = provider.render_all_ports(c)  # [(expose_id, odcs_doc), ...]

    if not results:
        cprint("Error: contract has no exposes[] entries to export as ODCS.")
        return 1

    # Directory mode: write one file per port.
    if out.endswith(os.sep) or os.path.isdir(out):
        out_dir = out.rstrip(os.sep)
        # exposeId is document-controlled; gate it through the shared
        # provider path-safety helper so a foreign contract cannot name a
        # file outside out_dir. A schema-valid id is used verbatim.
        from fluid_build.providers._path_safety import safe_filename_stem, safe_output_path

        written: list[str] = []
        for eid, doc in results:
            # Refuses a name that resolves outside out_dir; the file is written at the name in
            # out_dir, not at the place a link there leads to.
            safe_output_path(out_dir, f"product.odcs.{eid}", ".yaml", fallback="product.odcs")
            path = os.path.join(
                out_dir, f"{safe_filename_stem(f'product.odcs.{eid}', 'product.odcs')}.yaml"
            )
            _write_text(path, _yaml.safe_dump(doc, default_flow_style=False, sort_keys=False))
            written.append(path)
        info(logger, "generate_standard_odcs_ok", out=out_dir, ports=len(written))
        cprint(f"✓ Wrote {len(written)} ODCS {provider.odcs_version} doc(s) to {out_dir}/")
        return 0

    # Single-file mode: multi-document YAML stream (one ---block per port).
    docs = [doc for _, doc in results]
    _write_text(out, _yaml.safe_dump_all(docs, default_flow_style=False, sort_keys=False))
    info(
        logger,
        "generate_standard_odcs_ok",
        out=out,
        ports=len(docs),
        mode="multi-doc-yaml" if len(docs) > 1 else "single-doc",
    )
    if len(docs) > 1:
        cprint(
            f"✓ Wrote {len(docs)} ODCS {provider.odcs_version} docs to {out} (multi-document YAML; "
            f"pass a directory path to --out for one file per port)"
        )
    else:
        cprint(f"✓ Wrote 1 ODCS {provider.odcs_version} doc to {out}")
    return 0


def _export_odps_bitol(contract_path: str, env, out: str, logger: logging.Logger) -> int:
    """Export to Bitol ODPS v1.0.0 — bare product file at ``out``.

    Bare product only (no per-port ODCS siblings). For the canonical Bitol
    fragments bundle (1 ODPS + N ``<contractId>.odcs.yaml`` together in
    one directory) call ``BitolOdpsProvider.render(out_dir=...)`` directly
    or use ``fluid generate artifacts --emit odps-bitol`` which routes
    through ``artifact_fanout._emit_odps_bitol``.
    """
    try:
        from fluid_build.providers.odps_standard import BitolOdpsProvider

        # Same as ODCS above: ``--env`` has to reach the loader or the overlay
        # is accepted and ignored.
        c = resolve_for_export(
            leave_out_extensions(
                load_contract_with_overlay(contract_path, env, logger, names=False),
                "The export",
            )
        )
        provider = BitolOdpsProvider()
        provider.strict_validation = False  # bare-product flow shouldn't enforce sibling validation
        bundle = provider.render(c)
        product = bundle["product"]

        import yaml as _yaml

        _write_text(out, _yaml.safe_dump(product, default_flow_style=False))
        info(logger, "generate_standard_odps_bitol_ok", out=out)
        # Print the apiVersion actually written: ODPS_API_VERSION=v1.1.0 emits
        # a v1.1.0 document, and announcing v1.0.0 for it is simply wrong.
        cprint(f"✓ Wrote 1 Bitol ODPS {product.get('apiVersion', 'v1.0.0')} doc to {out}")
        return 0
    except ImportError:
        # Fallback
        c = resolve_for_export(
            leave_out_extensions(
                load_contract_with_overlay(contract_path, env, logger, names=False),
                "The export",
            )
        )
        import yaml as _yaml

        odps_bitol = {
            "dataProductSpecification": "1.0.0",
            "info": {
                "title": c.get("name"),
                "x-fluidId": c.get("id"),
            },
        }
        _write_text(out, _yaml.safe_dump(odps_bitol, default_flow_style=False))
        info(logger, "generate_standard_odps_bitol_ok", out=out, mode="fallback-skeleton")
        cprint(f"✓ Wrote 1 Bitol ODPS v1.0.0 doc to {out} (minimal skeleton)")
        return 0
