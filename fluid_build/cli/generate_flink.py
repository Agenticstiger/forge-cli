# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Generate reviewable, deterministic Flink SQL and the resources or scripts that run it."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

import yaml


def register_subcommand(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "flink", help="Compile managed Flink SQL and the resources or scripts of its target"
    )
    parser.add_argument("contract")
    parser.add_argument("--out", "-o", default="runtime/flink")
    parser.add_argument("--env")
    parser.set_defaults(generate_sub="flink", func=run)


def _write_session(output: Path, artifact: Any) -> dict[str, Any]:
    """A session build as one file per statement and one script for ``sql-client.sh -f``.

    The build id is a safe path part (the compiler refuses any other), and the script holds
    the job's name and settings, never a token: the gateway's own is not in the statements.
    """
    directory = output / "session" / artifact.build_id
    directory.mkdir(parents=True, exist_ok=True)
    names = []
    for index, statement in enumerate(artifact.statements):
        head = statement.lstrip().upper()
        kind = "insert" if head.startswith(("INSERT", "EXECUTE STATEMENT SET")) else "setup"
        name = f"{index:02d}-{kind}.sql"
        (directory / name).write_text(statement + ";\n", encoding="utf-8")
        names.append(name)
    job_name = artifact.extra["jobName"]
    lines = [f"SET {_quote('pipeline.name')} = {_quote(job_name)};"]
    lines += [f"SET {_quote(key)} = {_quote(value)};" for key, value in artifact.settings]
    (directory / "submit.sql").write_text(
        "\n".join(lines) + "\n\n" + artifact.sql, encoding="utf-8"
    )
    return {
        "build": artifact.build_id,
        "digest": artifact.digest,
        "target": "session",
        "jobName": job_name,
        "gateway": artifact.extra["gateway"],
        "statements": [f"session/{artifact.build_id}/{name}" for name in names],
        "script": f"session/{artifact.build_id}/submit.sql",
    }


def _quote(value: str) -> str:
    from fluid_build.providers._sql_safety import quote_ansi_string_literal

    return quote_ansi_string_literal(value)


def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    from fluid_build._contract_loader import CLIError, load_contract_with_overlay
    from fluid_build.cli.console import cprint
    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply
    from fluid_build.cli.security import validate_cli_path
    from fluid_build.streaming.compiler import compile_contract, validation_warnings

    source = validate_cli_path(args.contract, mode="read", file_type="contract")
    output = validate_cli_path(args.out, mode="write", must_exist=False, file_type="output")
    contract = load_contract_with_overlay(str(source), getattr(args, "env", None), logger)
    _gate_contract_for_plan_or_apply(contract, logger, command="plan")
    artifacts = compile_contract(contract)
    if not artifacts:
        # An older contract that already set parameters.flink.management is told
        # why its schema keeps the job external, not to opt in again.
        reasons = validation_warnings(contract)
        raise CLIError(
            1,
            "generate_flink_external",
            {
                "error": (
                    reasons[0]
                    if reasons
                    else "No managed Flink build; opt in with properties.parameters.flink"
                ),
            },
        )
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    manifest = []
    for artifact in artifacts:
        if artifact.target == "session":
            manifest.append(_write_session(output, artifact))
            continue
        # Resource names are validated DNS labels, unlike arbitrary build IDs.
        metadata = artifact.resources[1]["metadata"]
        (output / metadata["namespace"]).mkdir(exist_ok=True)
        name = f"{metadata['namespace']}/{metadata['name']}"
        (output / f"{name}.sql").write_text(artifact.sql, encoding="utf-8")
        (output / f"{name}.yaml").write_text(
            yaml.safe_dump_all(artifact.resources, sort_keys=False),
            encoding="utf-8",
        )
        manifest.append(
            {
                "build": artifact.build_id,
                "digest": artifact.digest,
                "sql": f"{name}.sql",
                "resources": f"{name}.yaml",
            }
        )
    (output / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    cprint(f"Generated {len(artifacts)} managed Flink application(s) in {output}", markup=False)
    return 0
