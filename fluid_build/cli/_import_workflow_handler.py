# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Handler for ``fluid import <tool> <source>``.

Dispatches to the matching importer in :mod:`fluid_build.cli.import_workflow` (a built-in, or a
plugin of the ``fluid_build.importers`` group), writes the resulting contract YAML to disk, and
prints the translation report so the user knows exactly what mapped 1:1, what got defaulted, and
what's unsupported.

``--dry-run`` prints the proposal and the report and writes nothing. No importer replaces a file
that already exists and differs from what it would write, unless ``--force`` is given: the rule is
in :mod:`fluid_build.cli._existing_files`. A file that is written is written whole to a temporary
file next to it and renamed over the target, so a failed write leaves the old file as it was.

``--check`` (``airflow``, ``pyspark``) is the other way to run the same import: it reads the code
again, compares what it proposes with the contracts already written where the import would write
them, and writes nothing (``--out-report`` names the one file it may). The report and the exit
codes are in :mod:`fluid_build.cli.import_workflow._drift`.
"""

from __future__ import annotations

import logging
import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import yaml

from fluid_build.cli import _existing_files
from fluid_build.cli._errors import FluidUserError, SchemaValidationError
from fluid_build.cli.console import cprint, cprint_json, cprint_literal
from fluid_build.cli.import_workflow import coerce_report, get_importer, importer_names
from fluid_build.cli.import_workflow._held_version import OPTION, held_version, version_line
from fluid_build.cli.import_workflow._pysource import clean_chars
from fluid_build.cli.import_workflow.airbyte import SERVER_URL_ENV as AIRBYTE_SERVER_URL_ENV
from fluid_build.util.atomic_write import atomic_write_bytes
from fluid_build.util.source_names import as_plain_text

if TYPE_CHECKING:
    from fluid_build.cli.import_workflow._drift import DriftReport

#: The importers that propose products from code (one per output by default).
PROPOSING_TOOLS = ("airflow", "pyspark")
#: The ``--split-by`` values that are about code, and so for those importers only.
CODE_SPLITS = ("table", "job", "dag", "task")


def _flag_refusal(what: str, why: str, fix: str, **extras) -> Exception:
    return SchemaValidationError(
        what=what,
        why=why,
        fix=fix,
        doc="https://agenticstiger.github.io/forge_docs/cli/import.html",
        extras=extras,
    )


def check_import_flags(args, tool: Optional[str]) -> None:
    """Refuse the flags of ``fluid import`` that do not apply to ``tool``.

    ``--conventions`` and ``--dags`` belong to the importers that read code (and to an importer
    plugin, which receives them); ``--dry-run`` belongs to ``fluid import <tool>`` and means
    nothing to the directory scan.
    """
    from fluid_build.cli.import_workflow import BUILTIN_IMPORTERS

    split = getattr(args, "split_by", None)
    if split in CODE_SPLITS and (
        tool is None or (tool in BUILTIN_IMPORTERS and tool not in PROPOSING_TOOLS)
    ):
        raise _flag_refusal(
            f"--split-by {split} applies to `fluid import airflow` and `fluid import pyspark`",
            f"{split} splits by what code writes (a table, a job file, a DAG, a DAG task); "
            + (
                "the directory scan has no such thing."
                if tool is None
                else f"`fluid import {tool}` reads a configuration, not code."
            ),
            "Use --split-by project or folder"
            + (" or group (dbt)" if tool in (None, "dbt") else "")
            + ", or name airflow or pyspark.",
            flag="--split-by",
        )
    if tool is None:
        for dest, flag in (
            ("conventions", "--conventions"),
            ("dags", "--dags"),
            ("dry_run", "--dry-run"),
        ):
            if getattr(args, dest, None):
                raise _flag_refusal(
                    f"{flag} applies to `fluid import <tool> <source>`",
                    "The directory scan (`fluid import` with no tool) asks before it writes, "
                    "and has no conventions or DAGs.",
                    f"Remove {flag}, or name an importer: "
                    "`fluid import pyspark <jobs-dir> --dry-run`.",
                    flag=flag,
                )
        return
    if tool in BUILTIN_IMPORTERS and tool not in PROPOSING_TOOLS:
        for dest, flag in (("conventions", "--conventions"), ("dags", "--dags")):
            if getattr(args, dest, None) is not None:
                raise _flag_refusal(
                    f"{flag} does not apply to `fluid import {tool}`",
                    f"{flag} belongs to the importers that read code (airflow, pyspark).",
                    f"Remove {flag}.",
                    flag=flag,
                )
    if tool == "airflow" and getattr(args, "dags", None) is not None:
        raise _flag_refusal(
            "--dags does not apply to `fluid import airflow`",
            "`fluid import airflow` reads the DAGs directory it is given as its source.",
            "Remove --dags, or use `fluid import pyspark <jobs-dir> --dags <dags-dir>`.",
            flag="--dags",
        )


def refuse_report_flags_without_check(args: Any) -> None:
    """``--format``, ``--strict`` and ``--out-report`` shape the drift report of ``--check``."""
    for dest, flag in (
        ("check_format", "--format"),
        ("strict", "--strict"),
        ("out_report", "--out-report"),
    ):
        if getattr(args, dest, None):
            raise _flag_refusal(
                f"{flag} applies to `fluid import <tool> <source> --check`",
                "It shapes the drift report, and there is none without --check.",
                f"Add --check, or remove {flag}.",
                flag=flag,
            )


def _require_source(tool: str, source: Optional[str]) -> str:
    if source:
        return source
    raise SchemaValidationError(
        what=f"`fluid import {tool}` requires a positional source argument",
        why=(
            f"The {tool} importer needs to know what to convert "
            f"(project dir / workspace id / pipeline name / tap config / "
            f"dbt manifest)."
        ),
        fix=(
            f"`fluid import {tool} <project-dir | workspace-id | "
            f"pipeline-name | tap-config.json | manifest.json>`"
        ),
        doc="https://agenticstiger.github.io/forge_docs/cli/import.html",
        extras={"tool": tool},
    )


def _importer_for(tool: str):
    importer = get_importer(tool)
    if importer is not None:
        return importer
    known = importer_names()
    raise SchemaValidationError(
        what=f"unknown importer tool: {tool}",
        why=f"`{tool}` is not in the registered importer set.",
        fix=f"Use one of: {' | '.join(known)}.",
        doc="https://agenticstiger.github.io/forge_docs/cli/import.html",
        extras={"tool": tool, "supported": known},
    )


def _held_at(out_arg: Optional[str]):
    """The version of the contract that is where this import writes, by a contract's id and the
    number of contracts."""
    return lambda contract_id, count: held_version(_path_of(contract_id, count, out_arg))


def _importer_options(args, tool: str) -> dict:
    """What the importer is given: the boundary, the conventions and DAGs directory when the
    user named them, the Airbyte endpoint, and the registry flags for the tools that read one."""
    # The boundary: the importers that propose products choose their own default (one product
    # per output); every other tool keeps `project`, the default it always had.
    chosen_split = getattr(args, "split_by", None)
    options = {"split_by": chosen_split if tool in PROPOSING_TOOLS else chosen_split or "project"}
    from fluid_build.cli.import_workflow import BUILTIN_IMPORTERS

    if tool in BUILTIN_IMPORTERS:  # a plugin is given strings only
        options[OPTION] = _held_at(getattr(args, "out_path", None))
    for dest in ("conventions", "dags"):
        if getattr(args, dest, None) is not None:
            options[dest] = getattr(args, dest)
    # Endpoint precedence for `fluid import airbyte`: the flag first, then the
    # environment. Resolved in the CLI layer because that is where both sources
    # live. The importer keeps a refusal of its own for callers that never come
    # through here, so neither layer can be the only thing standing between an
    # unset setting and a socket.
    server_url = getattr(args, "server_url", None) or os.environ.get(AIRBYTE_SERVER_URL_ENV)
    if server_url:
        options["server_url"] = server_url
    if tool == "schema-registry" or tool in PROPOSING_TOOLS:
        from fluid_build.cli.import_workflow.schema_registry import REGISTRY_FLAGS

        for dest in REGISTRY_FLAGS:
            # `--version` pins one subject's version: it means nothing for many topics.
            if dest == "registry_version" and tool != "schema-registry":
                continue
            if getattr(args, dest, None) is not None:
                options[dest] = getattr(args, dest)
    return options


def _run_importer(importer, tool: str, source: str, options: dict) -> tuple:
    """``(contracts, report)`` from the importer, or a typed refusal."""
    try:
        # Split-capable importers (dbt) expose a plural API; the rest keep the
        # single-contract Protocol shape.
        if callable(getattr(importer, "import_to_contracts", None)):
            contracts, report = importer.import_to_contracts(source, options=options)
        else:
            contract, report = importer.import_to_contract(source, options=options)
            contracts = [contract] if contract else []
        # A plugin's own shapes: the contracts are a list of mappings, and the report is
        # any object with the report's four lists.
        if not isinstance(contracts, list) or not all(isinstance(c, dict) for c in contracts):
            raise TypeError("an importer returns a contract mapping, or a list of them")
        return [as_plain_text(contract) for contract in contracts], coerce_report(report)
    except FluidUserError:
        # Already a typed refusal in the house shape, and its `fix` is the
        # specific one — "set --server-url or FLUID_IMPORT_AIRBYTE_URL", say.
        # Re-wrapping would overwrite that with the generic "check the source
        # path" line below, sending the reader to inspect a workspace id that
        # was never the problem.
        raise
    except Exception as exc:  # noqa: BLE001
        raise SchemaValidationError(
            what=f"{tool} import failed for {source}",
            why=str(exc),
            fix=(
                "Check the source path/identifier and that the foreign tool's "
                "config is well-formed."
            ),
            doc="https://agenticstiger.github.io/forge_docs/cli/import.html",
            extras={"tool": tool, "source": source},
        ) from exc


def _write_planned(planned: List[_existing_files.Planned]) -> list[Path]:
    """Write every planned file that is not already what it should be; the paths written."""

    def say(file: _existing_files.Planned) -> None:
        mark = "=" if file.state == "unchanged" else "✓"
        _line(f"{mark} {_existing_files.done(file.state)} {file.path}")

    return _existing_files.write(planned, lambda f: _write_file(f.path, f.text, f.state), say)


def _version_lines(
    planned: List[_existing_files.Planned], contracts: list, *, proposed: bool
) -> List[str]:
    """For each file that is replaced, what becomes of the version it names."""
    lines = (
        version_line(file.path, contract.get("fluidVersion"), proposed=proposed)
        for file, contract in zip(planned, contracts, strict=True)
        if file.state in _existing_files.REPLACEABLE
    )
    return [line for line in lines if line]


def run_import_from_tool(args, logger: logging.Logger, *, tool: str, source: Optional[str]) -> int:
    source = _require_source(tool, source)
    importer = _importer_for(tool)
    options = _importer_options(args, tool)
    cprint(f"📥 Importing {tool} configuration from {source}…")
    contracts, report = _run_importer(importer, tool, source, options)

    force = bool(getattr(args, "force", False))
    planned = _plan_writes(contracts, getattr(args, "out_path", None))
    dry = bool(getattr(args, "dry_run", False))
    # read before the files are replaced; a plugin is not told the version, so says nothing of it
    said = _version_lines(planned, contracts, proposed=dry) if OPTION in options else []
    if dry:
        _print_proposal(contracts, planned, force=force)
        for line in said:
            _line(line)
        _print_report(report)
        _print_dry_run_summary(planned, force=force)
        return 0
    also = "`--dry-run` shows what would be written."
    if tool in PROPOSING_TOOLS:
        also += " To learn only whether the code has changed, use `--check`: it writes nothing."
    out_path = getattr(args, "out_path", None)
    named = Path(out_path) if out_path else None
    _existing_files.refuse(planned, force=force, also=also, named=named)

    written = _write_planned(planned)
    for line in said:
        _line(line)
    _print_report(report)
    if written:
        cprint("")
        target = written[0] if len(written) == 1 else "<each written contract>"
        _line(f"Next: `fluid validate {target}` and review before applying.")
    return 0


def _check_mode_flags(args: Any, tool: Optional[str]) -> None:
    """The flags ``--check`` refuses: a tool that reads no code, and ``--force`` (``--check``
    writes nothing, so there is nothing for it to replace)."""
    if tool not in PROPOSING_TOOLS:
        raise _flag_refusal(
            "--check applies to `fluid import airflow` and `fluid import pyspark`",
            "It reads the code again and compares what it proposes with the contracts already "
            "written; "
            + (
                "the directory scan has no such thing."
                if tool is None
                else f"`fluid import {tool}` reads a configuration, not code."
            ),
            "Name airflow or pyspark.",
            flag="--check",
        )
    if getattr(args, "force", False):
        raise _flag_refusal(
            "--check cannot be used with --force",
            "--force replaces contract files; --check only reads them and writes nothing.",
            "Remove --force.",
            flag="--force",
        )
    check_import_flags(args, tool)


def _emit(text: str, *, stderr: bool = False) -> None:
    """A report or a refusal, as it is: no markup, no wrapping (a workflow command or a JSON
    string cut at the terminal's width is a different command or no JSON)."""
    if stderr:
        sys.stderr.write(text if text.endswith("\n") else text + "\n")
    else:
        cprint_json(text)


#: How a report of ``--check`` begins, in each format (and an error in each): the only kind of
#: existing file ``--out-report`` replaces, besides an empty one.
_REPORT_STARTS = (
    '{\n  "schema": ',
    "Import drift check:",
    "::error ",
    "::warning ",
    "╭",
    "\x1b[",
    "✗ ",
)


def _is_an_earlier_report(path: Path) -> bool:
    """Whether the regular file at ``path`` is empty or begins as a report of ``--check`` does,
    so the second run of a pipeline replaces the first run's report and nothing else (not a
    contract, the conventions, or a source file named by mistake)."""
    try:
        fd = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
    except OSError:
        return False
    try:
        head = os.read(fd, 64).decode("utf-8", errors="replace")
    except OSError:
        return False
    finally:
        os.close(fd)
    return head == "" or head.startswith(_REPORT_STARTS)


def _write_report(path_arg: str, text: str, *, protected: List[Path]) -> None:
    """``--out-report``: the report as printed, in a file. The one file ``--check`` writes. It
    replaces a file only when that is an earlier report, and never writes through a link, into a
    directory or over a device."""
    path = Path(path_arg)
    shown = clean_chars(path_arg)
    if any(path.resolve() == other.resolve() for other in protected):
        raise _flag_refusal(
            f"--out-report {shown} is a contract this check reads",
            "The report would replace the file it was compared with.",
            "Choose another path for the report.",
            flag="--out-report",
        )
    state = _existing_files.file_state(path, b"", guarded=False)
    if state in ("special", "inaccessible"):
        raise _flag_refusal(
            f"cannot write the report to {shown}",
            "It is a link, a directory or a device, or a folder above it cannot be entered; "
            "none is written through.",
            "Choose another path for the report.",
            flag="--out-report",
        )
    if state == "overwrite" and not _is_an_earlier_report(path):
        raise _flag_refusal(
            f"--out-report {shown} is a file that is not a report of this check",
            "A contract, the conventions or a source file named by mistake would be replaced. "
            "Only an empty file or an earlier report is.",
            "Choose another path for the report.",
            flag="--out-report",
        )
    _write_file(path, text if text.endswith("\n") else text + "\n", state)


def run_import_check(
    args: Any, logger: logging.Logger, *, tool: Optional[str], source: Optional[str]
) -> int:
    """``fluid import <tool> <source> --check``: does the code still match the contracts that were
    written from it? Reads the code and the committed contracts; writes nothing, bar the one
    file ``--out-report`` names.

    Exit 0: in sync. 1: drift. 2: it cannot decide (a refusal, an unreadable source, no contract
    written yet). Only a decided difference exits 1: a typed refusal and an error nobody foresaw
    are both 2, whatever the CLI's own handler returns for them (1), so a broken run cannot pass
    for drift, or a crash for a clean tree.
    """
    from fluid_build.cli.import_workflow import _drift

    fmt = getattr(args, "check_format", None) or "text"
    out_report = getattr(args, "out_report", None)
    paths: List[Path] = []
    try:
        _check_mode_flags(args, tool)
        report = _drift_report(args, tool or "", _require_source(tool or "", source), paths)
        text = _drift.render(report, fmt)
        if out_report is not None:  # first: a path that cannot be written is said once
            _write_report(out_report, text, protected=paths)
        _emit(text)
        return report.exit_code
    except Exception as exc:  # noqa: BLE001 - see above: nothing but drift may exit 1
        logger.debug("fluid import --check stopped", exc_info=True)
        refused = _drift.as_refusal(exc, tool)
        # colour only for a person at a terminal: a CI log or a pipe gets plain text
        color = sys.stderr.isatty() and not getattr(args, "no_color", False)
        text, to_stderr = _drift.render_error(refused, fmt, color=color)
        _emit(text, stderr=to_stderr)
        if out_report is not None:
            try:
                _write_report(out_report, text, protected=paths)
            except Exception:  # noqa: BLE001 - the refusal above is the one to act on
                logger.debug("the report could not be written either", exc_info=True)
        return _drift.EXIT_ERROR


def _drift_report(args: Any, tool: str, source: str, paths: List[Path]) -> "DriftReport":
    """The code read again, and compared with the contracts at the paths this import writes
    (``paths`` is filled in, for ``--out-report`` to keep clear of them)."""
    from fluid_build.cli.import_workflow import _drift
    from fluid_build.cli.import_workflow._pipeline import run_import_traced
    from fluid_build.cli.import_workflow.schema_registry import REGISTRY_FLAGS

    options = _importer_options(args, tool)
    options["verify_syntax"] = True
    # The columns of a topic are never compared, so the registry is never asked for them: a gate
    # that needed the network for nothing it reports would fail for the wrong reason.
    for dest in REGISTRY_FLAGS:
        options.pop(dest, None)
    trace = run_import_traced(tool, source, options)
    contracts = [as_plain_text(contract) for contract in trace.contracts]  # as they are written
    _drift.require_readable(trace.unreadable)
    paths.extend(_planned_paths(contracts, getattr(args, "out_path", None)))
    report = _drift.DriftReport(tool, source, strict=bool(getattr(args, "strict", False)))
    return _drift.check(contracts, trace.sources, paths, report, trace.roots)


def _planned_paths(contracts: List[Dict[str, Any]], out_arg: Optional[str]) -> List[Path]:
    """Where each contract goes (:func:`_path_of`). What ``--check`` reads, too: the files the
    import writes, never a glob."""
    several = len(contracts) > 1
    if several and out_arg and os.path.lexists(out_arg) and not Path(out_arg).is_dir():
        raise _flag_refusal(
            f"--out names a file, but this import writes {len(contracts)} files",
            f"With several products --out is the directory they are written to, and "
            f"{clean_chars(out_arg)} is an existing file.",
            "Pass a directory as --out (it is created when it is missing).",
            out=clean_chars(out_arg),
        )
    return [_path_of(contract.get("id"), len(contracts), out_arg) for contract in contracts]


def _path_of(contract_id: Optional[str], count: int, out_arg: Optional[str]) -> Path:
    """Where one of ``count`` contracts goes: with one contract ``--out`` names the file, with
    several it names the directory. An ``--out`` that is a directory is the directory of one
    contract as well."""
    name = _default_out_path({"id": contract_id})
    if count == 1 and not (out_arg and os.path.isdir(out_arg)):
        return Path(out_arg or name)
    return (Path(out_arg) if out_arg else Path(".")) / name


def _plan_writes(contracts: list, out_arg: Optional[str]) -> List[_existing_files.Planned]:
    """Where each contract goes, its YAML, and what is there now."""
    texts = [yaml.safe_dump(contract, sort_keys=False) for contract in contracts]
    return _existing_files.look_at(zip(_planned_paths(contracts, out_arg), texts, strict=True))


def _write_file(path: Path, text: str, state: str) -> None:
    """Write ``text`` to ``path``: whole, to a temporary file beside it, renamed over the target.
    A file that is replaced keeps its permission bits; a new one gets what the umask allows."""
    try:
        replaces = state in ("overwrite", *_existing_files.REPLACEABLE)
        if replaces:
            # the permission bits, not setuid, setgid or sticky, and readable by its owner
            mode = (stat.S_IMODE(os.lstat(path).st_mode) & 0o777) | 0o400
        else:
            current = os.umask(0)
            os.umask(current)
            mode = 0o666 & ~current
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, text.encode("utf-8"), mode=mode)
        if replaces:
            os.chmod(path, mode)  # the umask had narrowed the mode the temporary file was made with
    except OSError as exc:
        raise SchemaValidationError(
            what=f"cannot write {clean_chars(str(path))}",
            why=f"{type(exc).__name__}: {exc.strerror or exc}",
            fix="Check that the directory can be written to, or choose another --out.",
            doc="https://agenticstiger.github.io/forge_docs/cli/import.html",
            extras={"file": clean_chars(str(path))},
        ) from exc


def _line(text: str) -> None:
    """One line of what the import found, printed as data: no markup, no control or
    bidirectional characters, and never wrapped by the console (a long path stays one line)."""
    cprint_literal(clean_chars(text), soft_wrap=True)


def _print_proposal(contracts: list, planned: list, *, force: bool = False) -> None:
    """What the import would write, one product per block."""
    cprint(f"\n  Proposal ({len(contracts)} product(s)):")
    for (path, _text, state), contract in zip(planned, contracts, strict=True):
        owner = (contract.get("metadata") or {}).get("owner") or {}
        who = owner.get("team") or owner.get("email") or "-"
        _line(
            f"    {contract.get('id')}  (owner {who}) → {path} [{_existing_files.label(state, force)}]"
        )
        for build in contract.get("builds") or []:
            model = (build.get("properties") or {}).get("model")
            if model:
                _line(f"        build {build.get('id')}: {model}")
        exposes = ", ".join(
            f"{e.get('exposeId')} ({e.get('kind')})" for e in contract.get("exposes") or []
        )
        if exposes:
            _line(f"        exposes: {exposes}")
        consumes = ", ".join(
            f"{c.get('productId')}.{c.get('exposeId')}" for c in contract.get("consumes") or []
        )
        if consumes:
            _line(f"        consumes: {consumes}")


def _print_dry_run_summary(planned: list, *, force: bool) -> None:
    states = [state for _path, _text, state in planned]
    replaceable = sum(1 for s in states if s in _existing_files.REPLACEABLE)
    writes = states.count("new") + (replaceable if force else 0)
    same = states.count("unchanged")
    refused = states.count("special") + states.count("inaccessible")
    refused += 0 if force else replaceable
    parts = [f"{writes} file(s) would be written"]
    if same:
        parts.append(f"{same} unchanged")
    if refused:
        parts.append(f"{refused} refused (see the labels above)")
    cprint("")
    _line(f"Dry run: nothing was written. {', '.join(parts)}.")


def _default_out_path(contract: dict) -> str:
    cid = (contract.get("id") or "imported").replace("/", "_")
    return f"contract.{cid}.fluid.yaml"


def _print_report(report) -> None:
    # Each item quotes the imported project (model, entity and expose names, as in
    # ``exposes[orders].semantics``), so it prints literally: Rich markup would
    # swallow the brackets.
    if report.mapped_one_to_one:
        cprint(f"\n  Mapped 1:1 ({len(report.mapped_one_to_one)}):")
        for x in report.mapped_one_to_one:
            _line(f"    • {x}")
    if report.required_defaults:
        cprint(f"\n  Used defaults ({len(report.required_defaults)}):")
        for x in report.required_defaults:
            _line(f"    • {x}")
    if report.unsupported:
        cprint(f"\n  Unsupported (must be re-authored, {len(report.unsupported)}):")
        for x in report.unsupported:
            _line(f"    ⚠ {x}")
    if report.notes:
        cprint("\n  Notes:")
        for x in report.notes:
            _line(f"    • {x}")
