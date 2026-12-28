# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid odps export --spec odps-4.3-draft``: its options, its document and its report.

The Open Data Product Specification 4.3 is a development draft, not released. ``cli/odps.py``
adds the flags and branches here; everything heavy is imported inside the functions, so
``fluid --help`` stays light.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

from fluid_build.cli._common import CLIError, print_cli_error_to_stderr, write_report
from fluid_build.cli.console import cprint, cprint_json
from fluid_build.cli.console import error as console_error

SPEC = "odps-4.3-draft"
NAME = "Open Data Product Specification 4.3 development draft (not released)"

#: ``dest`` of each flag only the draft takes, and how it is spelled.
_FLAGS = {
    "contract_url": "--contract-url",
    "odcs_url": "--odcs-url",
    "build": "--build",
    "build_url": "--build-url",
    "visibility": "--visibility",
    "product_status": "--product-status",
    "product_type": "--product-type",
    "odcs_version": "--odcs-version",
    "report": "--report",
    "language": "--language",
}


def add_arguments(export: argparse.ArgumentParser) -> None:
    """The flags of ``fluid odps export`` that only the draft takes."""
    helps = {
        "contract_url": ("URL", "the address the FLUID contract is published at"),
        "build": ("FILE", "the .tgz of the build; its SHA-256 is written. Needs --build-url"),
        "build_url": ("URL", "the address the build archive is published at"),
        "visibility": ("WORD", "who can see the product, such as private or organisation"),
        "product_status": ("WORD", "the status of the product, such as draft or production"),
        "product_type": ("WORD", "the type of the product, such as 'derived data'"),
        "odcs_version": ("VERSION", "the ODCS version an ODCS profile names"),
        "report": ("FILE", "write where each value comes from and what was left out"),
        "language": ("XX", "the language of names and descriptions, en when not given"),
    }
    export.add_argument(
        _FLAGS["odcs_url"],
        dest="odcs_url",
        action="append",
        metavar="EXPOSE=URL",
        help=(
            f"({SPEC}) the address of one output's ODCS contract (repeatable). An output not "
            "named points at the FLUID contract"
        ),
    )
    for dest, (metavar, text) in helps.items():
        export.add_argument(
            _FLAGS[dest], dest=dest, metavar=metavar, default=None, help=f"({SPEC}) {text}"
        )


def refuse_for_other_specs(args: argparse.Namespace, spec: str) -> int:
    """``2`` when a flag only the draft takes was given for another ``--spec``, else ``0``."""
    values = {flag: getattr(args, dest, None) for dest, flag in _FLAGS.items()}
    given = [flag for flag, value in values.items() if isinstance(value, (str, list)) and value]
    if not given:
        return 0
    console_error(f"{', '.join(given)}: only --spec {SPEC} takes it, not --spec {spec}.")
    return 2


def _odcs_urls(pairs: List[str]) -> Dict[str, str]:
    urls: Dict[str, str] = {}
    for pair in pairs:
        name, sep, url = pair.partition("=")
        if not (sep and name and url):
            raise ValueError("--odcs-url takes EXPOSE=URL")
        if name in urls:
            raise ValueError(f"--odcs-url names the output {name[:80]!r} twice")
        urls[name] = url
    return urls


def _refuse_empty(args: argparse.Namespace) -> None:
    """An empty value is an unset variable: the export would leave out what it was meant to
    carry, such as the checksum of an archive whose address it still writes."""
    for dest in ("contract_url", "build", "build_url", "report"):
        value = getattr(args, dest)
        if value is not None and not value.strip():
            raise ValueError(f"{_FLAGS[dest]} is empty.")


def _refuse_overwrite(args: argparse.Namespace) -> None:
    """Neither ``--out`` nor ``--report`` may name the contract, the archive, the other one or
    a folder: writing there would destroy what the document is about."""
    taken = {"the contract": args.contract, "the --build archive": args.build}
    written = {"--out": args.out if args.out != "-" else None, "--report": args.report}
    for flag, path in written.items():
        if not path:
            continue
        target = Path(path).resolve()
        if target.is_dir():
            raise ValueError(f"{flag} names a folder")
        for what, other in taken.items():
            if other and (
                target == Path(other).resolve()
                or (target.exists() and Path(other).exists() and target.samefile(other))
            ):
                raise ValueError(f"{flag} names the same file as {what}")
        taken[f"{flag}"] = path


def export(args: argparse.Namespace, contract: Dict[str, Any], logger: logging.Logger) -> int:
    """Write the draft document of ``contract``, and its mapping report when asked for."""
    from fluid_build.cli.generate_standard import print_left_out
    from fluid_build.cli.security import validate_cli_path
    from fluid_build.providers.base import ProviderError
    from fluid_build.providers.opds.draft import DraftOptions
    from fluid_build.providers.opds.opds import OdpsProvider
    from fluid_build.providers.opds.versions import DRAFT_VERSION

    try:
        _refuse_empty(args)
        _refuse_overwrite(args)
        build = None
        if args.build:
            build = Path(
                validate_cli_path(
                    args.build, mode="read", file_type="build archive", any_extension=True
                )
            )
        options = DraftOptions(
            contract_url=args.contract_url,
            odcs_urls=_odcs_urls(args.odcs_url or []),
            build=build,
            build_url=args.build_url,
            visibility=args.visibility,
            status=args.product_status,
            product_type=args.product_type,
            language=args.language,
        )
        provider = OdpsProvider(
            version=DRAFT_VERSION, odcs_version=args.odcs_version, draft=options
        )
        rendered = provider.render(contract)
    except CLIError as refused:
        return print_cli_error_to_stderr(refused)
    except (ProviderError, ValueError) as refused:
        console_error(f"Error exporting to the {NAME}: {refused}")
        return 2
    except Exception as e:
        logger.error("opds_export_failed", extra={"error": type(e).__name__, "spec": SPEC})
        console_error(f"Error exporting to the {NAME}: {e}")
        return 1

    document = rendered["artifacts"]
    text = json.dumps(document, indent=2 if args.pretty else None, ensure_ascii=False)
    print_left_out(rendered, NAME)
    try:
        if args.report:
            _write_mapping_report(args.report, args.out, rendered)
        if args.out == "-":
            cprint_json(text)
        else:
            write_report(args.out, text + "\n")
    except CLIError as refused:
        return print_cli_error_to_stderr(refused)
    validation = rendered.get("validation")
    if validation and not validation.get("valid", True):
        console_error(f"✗ The document does not conform to the {NAME}:")
        for error in validation.get("errors") or []:
            console_error(f"  - {error}")
        return 1
    if args.out != "-":
        cprint(f"✓ Exported to the {NAME}: {args.out}")
    return 0


def _write_mapping_report(path: str, out: str, rendered: Dict[str, Any]) -> None:
    """``{document, values, leftOut}``: each written value with its mark, and what was not."""
    report = {
        "document": Path(out).name if out != "-" else "-",
        "values": rendered.get("values", []),
        "leftOut": rendered.get("left_out", []),
    }
    if path.endswith(".json"):
        write_report(path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        return
    import yaml

    write_report(path, yaml.safe_dump(report, sort_keys=False, allow_unicode=True, width=100))
