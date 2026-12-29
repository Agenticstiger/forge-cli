# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate transformation`` subcommand.

Generates transformation engine artifacts (dbt project, SQL scripts, etc.)
from a FLUID contract.  The engine is auto-detected from ``builds[].engine``.

Usage:
    fluid generate transformation                              # discover contract + engine
    fluid generate transformation contract.fluid.yaml          # specify contract
    fluid generate transformation contract.fluid.yaml -o ./out # specify output dir
    fluid generate transformation --list                       # show available engines
"""

from __future__ import annotations

import argparse
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.cli.console import cprint, cprint_literal
from fluid_build.cli.forge_banner import print_v2_banner

from ._common import CLIError, load_contract_with_overlay
from ._logging import error, info

SUBCOMMAND = "speed-transformation"
PUBLIC_SUBCOMMAND = "transformation"


def register_subcommand(subparsers: argparse._SubParsersAction):
    """Register the speed-transformation subcommand under ``fluid generate``."""
    p = subparsers.add_parser(
        PUBLIC_SUBCOMMAND,
        aliases=[SUBCOMMAND, "dbt"],
        help="Generate transformation artifacts (dbt, SQL, etc.) from FLUID contract",
        description="""
        Generate transformation engine artifacts (dbt project, SQL scripts, etc.)
        from a FLUID contract. The engine is auto-detected from builds[].engine.

        Works best when a data model is supplied (upstream contracts or an
        explicit modeling technique from ``fluid forge``).

        Supports dbt (generates full project), sql (generates SQL scripts),
        and is extensible to new engines.
        """,
        epilog="""
Examples:
  # Auto-discover contract and engine
  fluid generate transformation

  # Specify contract path
  fluid generate transformation contract.fluid.yaml

  # Specify output directory
  fluid generate transformation contract.fluid.yaml -o ./dbt_project

  # List available engines
  fluid generate transformation --list
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    p.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress the v2-preview banner (also honours $FLUID_QUIET / $FLUID_NONINTERACTIVE).",
    )
    p.add_argument(
        "contract",
        nargs="?",
        default=None,
        help="Path to FLUID contract file (default: discover contract.fluid.yaml in CWD)",
    )
    p.add_argument(
        "--output",
        "-o",
        help="Output directory (default: from builds[].repository or ./<engine>_project)",
    )
    p.add_argument(
        "--build-index", type=int, default=0, help="Which build to generate for (default: 0)"
    )
    p.add_argument("--model", help="Path to a forged logical sidecar (*.model.json)")
    p.add_argument(
        "--all-builds",
        action="store_true",
        help="Generate artifacts for every build in the contract",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Max parallel build generations when using --all-builds (default: 4)",
    )
    p.add_argument("--overwrite", action="store_true", help="Overwrite existing output directory")
    p.add_argument("--env", help="Environment overlay to apply (dev/test/prod)")
    p.add_argument(
        "--list", dest="list_engines", action="store_true", help="List available engines and exit"
    )
    p.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    p.add_argument(
        "--mesh-hub",
        default=None,
        metavar="HUB_PROJECT_NAME",
        help=(
            "dbt Mesh hub project this data product participates in. "
            "When set, emits a ``dependencies.yml`` declaring the hub "
            "so ``dbt deps`` pulls it in. Every model in ``exposes[]`` "
            "also gets ``access: public`` on its emitted schema.yml "
            "entry regardless of this flag — the --mesh-hub addition is "
            "only for products that reference a central hub. Requires "
            "dbt-core >= 1.6."
        ),
    )
    p.add_argument(
        "--model-contracts",
        action="store_true",
        help=(
            "Emit dbt model contracts on every expose model: "
            "``config: {contract: {enforced: true}}`` plus per-column "
            "``data_type`` and ``constraints`` derived from "
            "``exposes[].contract.schema[]``. ``dbt build`` then fails in "
            "producer CI whenever the model's output diverges from the "
            "contract schema (dbt-core >= 1.5). Opt-in because enforcement "
            "fails builds for already-drifted user SQL, except on a model that "
            "builds a BigQuery table the contract governs with row filters or "
            "column restrictions, which gets one without the flag so its "
            "rebuild keeps the required columns REQUIRED. dbt-only; ignored "
            "with a warning for other engines."
        ),
    )
    p.add_argument(
        "--dbt-tests-key",
        choices=["auto", "tests", "data_tests"],
        default=None,
        help=(
            "Which YAML key generated dbt data tests attach under. "
            "dbt-core 1.8 renamed ``tests:`` to ``data_tests:`` (both work "
            "on core 1.8+); the Fusion engine strict-parses and requires "
            "``data_tests:``, while dbt-core <1.8 only understands the "
            "legacy ``tests:``. Default ('auto', also via "
            "$FLUID_DBT_TESTS_KEY) detects the dbt binary you would "
            "actually run: Fusion or core>=1.8 emit data_tests:, core<1.8 "
            "or no dbt found emit the legacy tests:. Pass an explicit "
            "value in CI generators that have no local dbt binary. "
            "dbt-only; ignored with a warning for other engines."
        ),
    )
    p.add_argument(
        "--dbt-validate",
        action="store_true",
        help=(
            "After generating a dbt project, run ``dbt parse`` against it "
            "to catch Jinja / ref / config issues before handing off to a "
            "user. Requires dbt-core on PATH. Silently skipped when the "
            "engine is not dbt."
        ),
    )

    p.set_defaults(generate_sub=SUBCOMMAND, func=run)


def run(args: Any, logger: logging.Logger) -> int:
    """Execute speed-transformation artifact generation."""
    try:
        print_v2_banner("speed_transformation", quiet=getattr(args, "quiet", False))
        # --- List mode ---
        if getattr(args, "list_engines", False):
            return _list_engines()

        # --- Load contract ---
        contract_path = _resolve_contract_path(args)
        if args.verbose:
            info(logger, f"Loading contract from {contract_path}")

        contract = load_contract_with_overlay(
            str(contract_path), getattr(args, "env", None), logger
        )

        # --- Speed-transformation banner ---
        # Reads the modeling technique stamped by ``fluid forge`` and
        # tells the user whether the LLM / engine has the grounding it
        # needs to avoid skeleton-only output.
        _print_speed_transformation_banner(contract)

        # --- Resolve build ---
        from fluid_build.util.contract import get_builds

        builds = get_builds(contract)
        build_index = getattr(args, "build_index", 0)
        logical_model = _load_logical_model(args, contract_path, contract)

        if not builds:
            raise CLIError(1, "no_builds", {"path": str(contract_path)})

        if not getattr(args, "all_builds", False) and build_index >= len(builds):
            raise CLIError(
                1,
                "build_index_out_of_range",
                {
                    "index": build_index,
                    "count": len(builds),
                },
            )

        selected_builds = (
            list(enumerate(builds))
            if getattr(args, "all_builds", False)
            else [(build_index, builds[build_index])]
        )
        selected_builds = _drop_externally_run_builds(selected_builds)
        if not selected_builds:
            return 0
        if logical_model is not None:
            _refuse_model_names(logical_model, contract, [b for _, b in selected_builds])
        if getattr(args, "all_builds", False):
            results = _generate_all_builds(
                args,
                logger,
                contract,
                contract_path,
                selected_builds,
                logical_model=logical_model,
            )
            gate_failures = 0
            by_folder = {str(b.get("id") or f"build_{i}"): b for i, b in selected_builds}
            for output_dir, files, engine_name in results:
                if files:
                    _print_summary(output_dir, files, engine_name)
                    if engine_name == "dbt":
                        _name_left_over_files(
                            contract, by_folder[output_dir.name], output_dir, files, own_folder=True
                        )
                    if _should_run_dbt_gate(args, engine_name):
                        if not _run_dbt_parse_gate(output_dir, logger):
                            gate_failures += 1
            if gate_failures:
                return 1
            return 0

        current_index, build = selected_builds[0]
        output_dir, files, engine_name = _generate_single_build(
            args,
            logger,
            contract,
            contract_path,
            build=build,
            build_index=current_index,
            logical_model=logical_model,
        )
        if not files:
            cprint("No files generated.")
            return 0
        _print_summary(output_dir, files, engine_name)
        if engine_name == "dbt":
            _name_left_over_files(contract, build, output_dir, files, own_folder=False)
        if _should_run_dbt_gate(args, engine_name):
            if not _run_dbt_parse_gate(output_dir, logger):
                return 1
        return 0

    except CLIError as e:
        error(logger, f"{e.event}: {e.context}")
        return e.exit_code
    except Exception as e:
        error(logger, f"Error generating artifacts: {e}")
        if getattr(args, "verbose", False):
            from fluid_build._console import print_masked_traceback

            print_masked_traceback()
        return 1


def _print_speed_transformation_banner(contract: Dict[str, Any]) -> None:
    """Surface the modeling technique + user-data-model signal to the user.

    ``fluid forge`` stamps the chosen technique onto
    ``contract["labels"]["dataModelingTechnique"]``. FLUID 0.7.2's
    ``metadata`` block is closed to additional properties; ``labels``
    is the open string map where such annotations live.  The banner
    has three modes:

    * technique + model sidecar -> green (best case)
    * technique only -> yellow (the deterministic builder can emit a
      compile-safe skeleton, but it is not grounded on a logical model)
    * nothing to say → silent
    """
    labels = contract.get("labels") or {}
    metadata = contract.get("metadata") or {}
    technique = labels.get("dataModelingTechnique") or metadata.get("dataModelingTechnique")
    if not technique:
        return

    has_data_model = bool(
        metadata.get("user_data_model")
        or metadata.get("userDataModel")
        or labels.get("dataModel")
        or labels.get("modelSidecar")
    )

    display = _display_technique(technique)
    if has_data_model:
        cprint(
            f"[green]Generating {display} transformation artifacts grounded on your "
            f"supplied data model.[/green]"
        )
    else:
        cprint(
            f"[yellow]{display} transformation generation works best when a data model "
            f"is supplied. Continuing without one — consider adding one via "
            f"`fluid forge` or labels.dataModel.[/yellow]"
        )


def _display_technique(technique: str) -> str:
    return {
        "data_vault_2": "Data Vault 2.0",
        "dimensional": "dimensional (Kimball)",
    }.get(technique, technique)


def _resolve_contract_path(args: Any) -> Path:
    """Find the contract file."""
    if args.contract:
        path = Path(args.contract)
        if not path.exists():
            raise CLIError(1, "contract_not_found", {"path": str(path)})
        return path

    # Auto-discover in CWD
    for name in ("contract.fluid.yaml", "contract.fluid.json"):
        candidate = Path.cwd() / name
        if candidate.exists():
            return candidate

    raise CLIError(
        1,
        "no_contract_found",
        {
            "cwd": str(Path.cwd()),
            "hint": "Specify a contract path or run from a directory with contract.fluid.yaml",
        },
    )


def _warn_unwired_consumes(
    contract: Dict[str, Any],
    engine: Any,
    engine_name: str,
    *,
    build_id: Optional[str] = None,
) -> List[str]:
    """Say so when a declared upstream will not appear in the output.

    ``consumes[]`` is the mesh edge -- the contract's statement of which
    upstream data products this one is built from. Only the dbt engine
    acts on it (emitting ``models/sources.yml``). Every other engine
    generates from the build's own SQL and never looks at ``consumes[]``,
    so a contract can declare three upstreams, generate cleanly, exit 0,
    and produce artifacts that read from somewhere else entirely. The
    shipped ``customer-360`` template is exactly that shape: three
    ``consumes[]`` entries, ``engine: sql``, and not one of them in the
    generated SQL.

    Silence there is the worst available answer, because the contract
    looks authoritative about lineage while nothing downstream consumes
    it. This does not invent a wiring -- how a SQL or Spark job should
    address a federated upstream is a real design decision, not
    something to guess inside a warning -- it just refuses to let the
    gap be invisible.

    The warning claims only what this function can know: that the engine
    never reads ``consumes[]``. It deliberately does NOT claim the
    upstreams are absent from the emitted files, because it does not look
    at them -- a build's hand-written SQL may well name the same table by
    coincidence or by hand-wiring, and asserting otherwise would be a
    statement this code has not checked.

    Emitted once per build (with the build id), not once per contract:
    under ``--all-builds`` different builds can use different engines, so
    per-build really is the right granularity -- but each line names its
    build so repeats are attributable rather than identical noise.

    Returns the unwired product ids (for tests and callers); emits
    nothing when the engine wires them or the contract declares none.
    """
    if getattr(engine, "wires_consumes", False):
        return []
    consumes = contract.get("consumes")
    if not isinstance(consumes, list):
        return []

    unwired: List[str] = []
    for entry in consumes:
        if not isinstance(entry, dict):
            continue
        product_id = entry.get("productId")
        if not product_id:
            continue
        expose_id = entry.get("exposeId")
        unwired.append(f"{product_id}.{expose_id}" if expose_id else str(product_id))

    if not unwired:
        return []

    logger = logging.getLogger("fluid.cli")
    logger.warning(
        "consumes_not_wired: build %s uses the %r engine, which never reads "
        "consumes[], so nothing it generates is derived from the %d declared "
        "upstream(s): %s. Whether the emitted code happens to reference them "
        "depends entirely on what the build's own SQL names. Point the build at "
        "them by hand, or use the dbt engine, which emits them as sources.",
        build_id or "<unnamed>",
        engine_name,
        len(unwired),
        ", ".join(unwired),
    )
    return unwired


def _refuse_unmapped_contract_types(
    logger: logging.Logger, contract: Dict[str, Any], build: Dict[str, Any], build_index: int
) -> None:
    """Refuse a build whose dbt model contract would type a column with the adapter's
    catch-all. A model contract types every column (``data_type``), an embedded-logic or
    multi-stage build's too, which the engine's own validation does not judge."""
    from fluid_build.engines.dbt import _types as _dbt_types

    refusals = _dbt_types.unmapped_column_types(build, contract, model_contracts=True)
    for message in refusals:
        error(logger, message)
    if refusals:
        raise CLIError(1, "engine_validation_failed", {"build_index": build_index})


def _resolve_output_dir(args: Any, build: Dict[str, Any], engine_name: str) -> Path:
    """Determine the output directory."""
    if getattr(args, "output", None):
        return Path(args.output)

    # Use builds[].repository if set
    repository = build.get("repository")
    if repository:
        return Path(repository)

    # Default: ./<engine>_project
    return Path.cwd() / f"{engine_name}_project"


def _load_logical_model(args: Any, contract_path: Path, contract: Dict[str, Any]):
    model_path = _resolve_model_path(args, contract_path, contract)
    if not model_path:
        return None
    from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
    from fluid_build.forge_datamodel.logical_canonicalizer import canonicalize_logical_draft

    return canonicalize_logical_draft(
        LogicalDraft.model_validate_json(model_path.read_text(encoding="utf-8"))
    )


def _resolve_model_path(args: Any, contract_path: Path, contract: Dict[str, Any]) -> Optional[Path]:
    if getattr(args, "model", None):
        path = Path(args.model)
        if not path.exists():
            raise CLIError(1, "model_not_found", {"path": str(path)})
        return path
    labels = contract.get("labels") or {}
    label_candidate = labels.get("modelSidecar")
    if isinstance(label_candidate, str):
        candidate = contract_path.parent / label_candidate
        if candidate.exists():
            return candidate
    sibling = contract_path.with_name(f"{contract_path.name}.model.json")
    if sibling.exists():
        return sibling
    return None


def _generate_all_builds(
    args: Any,
    logger: logging.Logger,
    contract: Dict[str, Any],
    contract_path: Path,
    selected_builds: List[Tuple[int, Dict[str, Any]]],
    *,
    logical_model: Any = None,
) -> List[Tuple[Path, Dict[str, str], str]]:
    results: List[Tuple[Path, Dict[str, str], str]] = []
    max_workers = max(1, min(getattr(args, "concurrency", 4), len(selected_builds)))
    for wave in _topological_build_waves(selected_builds):
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    _generate_single_build,
                    args,
                    logger,
                    contract,
                    contract_path,
                    build=build,
                    build_index=index,
                    logical_model=logical_model,
                    all_builds=True,
                ): (index, build)
                for index, build in wave
            }
            for future in as_completed(futures):
                results.append(future.result())
    return sorted(results, key=lambda item: str(item[0]))


def _topological_build_waves(
    selected_builds: List[Tuple[int, Dict[str, Any]]],
) -> List[List[Tuple[int, Dict[str, Any]]]]:
    remaining = {str(build.get("id") or index): (index, build) for index, build in selected_builds}
    dependency_map: Dict[str, set[str]] = {}
    for index, build in selected_builds:
        build_id = str(build.get("id") or index)
        raw_deps = build.get("dependsOn") or build.get("depends_on") or []
        dependency_map[build_id] = {str(dep) for dep in raw_deps if str(dep)}

    waves: List[List[Tuple[int, Dict[str, Any]]]] = []
    resolved: set[str] = set()
    while remaining:
        ready_ids = [
            build_id
            for build_id, deps in dependency_map.items()
            if build_id in remaining and deps.issubset(resolved)
        ]
        if not ready_ids:
            ready_ids = sorted(remaining.keys())
        wave = [remaining.pop(build_id) for build_id in ready_ids]
        waves.append(wave)
        resolved.update(ready_ids)
    return waves


def _drop_externally_run_builds(
    selected: List[Tuple[int, Dict[str, Any]]],
) -> List[Tuple[int, Dict[str, Any]]]:
    """Leave out builds whose job runs outside forge-cli, saying so for each.

    A Flink job's SQL is inline and runs on Flink: there is no transformation
    code for forge-cli to generate.
    """
    from fluid_build.util.contract import describe_externally_run_build, is_externally_run_build

    kept = []
    for index, build in selected:
        if is_externally_run_build(build):
            cprint(
                f"Build '{build.get('id', index)}' runs outside forge-cli "
                f"({describe_externally_run_build(build)}); there is no transformation "
                "code to generate for it."
            )
        else:
            kept.append((index, build))
    return kept


def _engine_name(build: Dict[str, Any]) -> str:
    """The engine that generates ``build``."""
    from fluid_build.engines import has_engine
    from fluid_build.util.contract import get_build_engine
    from fluid_build.util.dbt_engine import is_dbt_engine

    name = get_build_engine(build) or "dbt"
    # Every dbt-<adapter> generates through the dbt engine, which reads the
    # adapter from the build itself (util/dbt_engine.py::adapter_for_build).
    return "dbt" if not has_engine(name) and is_dbt_engine(name) else name


def _writes_model_sql(build: Dict[str, Any]) -> bool:
    """Whether the files of ``build`` hold the SQL the builder makes of a logical model. True for
    an engine nobody listed here."""
    from fluid_build.util.contract import build_pattern

    engine, pattern = _engine_name(build), build_pattern(build)
    if engine in ("glue", "dataflow"):
        return False
    if engine in ("dataform", "spark"):
        return pattern == "multi-stage"
    return engine != "dbt" or pattern not in ("multi-stage", "embedded-logic")


def _refuse_model_names(
    logical_model: Any, contract: Dict[str, Any], builds: List[Dict[str, Any]]
) -> None:
    """Before the first file: no build may write a name of the model that would be code."""
    from fluid_build.copilot.agents._sql_names import refuse_unwritable_names
    from fluid_build.engines.dbt._glue_text import contract_targets_glue

    writing = [_engine_name(build) for build in builds if _writes_model_sql(build)]
    if writing:
        # Two builds of a contract can share one dbt project, so one Glue build is enough.
        for_glue = "dbt" in writing and contract_targets_glue(contract)
        refuse_unwritable_names(logical_model, for_glue=for_glue)


def _generate_single_build(
    args: Any,
    logger: logging.Logger,
    contract: Dict[str, Any],
    contract_path: Path,
    *,
    build: Dict[str, Any],
    build_index: int,
    logical_model: Any = None,
    all_builds: bool = False,
) -> Tuple[Path, Dict[str, str], str]:
    from fluid_build.copilot.agents.base import StageSession
    from fluid_build.copilot.agents.builder_agent import BuilderAgent
    from fluid_build.copilot.store.factory import resolve_store
    from fluid_build.engines import get_engine, has_engine, list_engines
    from fluid_build.engines.base import TransformationIntent
    from fluid_build.util.contract import get_build_engine
    from fluid_build.util.dbt_engine import is_dbt_engine

    engine_name = _engine_name(build)

    engine = get_engine(engine_name)
    if engine is None:
        cprint(
            f"No generator available for engine '{engine_name}'.\n"
            f"Available engines: {', '.join(list_engines())}\n\n"
            f"The contract will still work with 'fluid apply' — you'll need\n"
            f"to write transformation code manually in the repository path."
        )
        raise CLIError(1, "engine_not_found", {"engine": engine_name})

    if args.verbose:
        info(logger, f"Using engine: {engine_name} for build {build.get('id', build_index)}")

    issues = engine.validate(contract, build)
    errors = [issue for issue in issues if issue.severity.value == "error"]
    if errors:
        for issue in errors:
            error(logger, str(issue))
        raise CLIError(1, "engine_validation_failed", {"build_index": build_index})
    for issue in issues:
        if issue.severity.value == "warning":
            cprint(f"Warning: {issue}")

    # --mesh-hub is a dbt-only dbt-Mesh preservation knob. Warn-and-drop
    # for other engines rather than silently ignoring or hard-erroring.
    engine_kwargs: Dict[str, Any] = {}
    mesh_hub = getattr(args, "mesh_hub", None)
    if mesh_hub:
        if engine_name == "dbt":
            engine_kwargs["mesh_hub"] = mesh_hub
        else:
            cprint(
                f"[yellow]Warning: --mesh-hub is only meaningful for "
                f"engine=dbt; ignoring for engine={engine_name}.[/yellow]"
            )

    # --model-contracts mirrors the --mesh-hub plumbing: dbt-only,
    # warn-and-drop for other engines.
    if getattr(args, "model_contracts", False):
        if engine_name == "dbt":
            engine_kwargs["model_contracts"] = True
            _refuse_unmapped_contract_types(logger, contract, build, build_index)
        else:
            cprint(
                f"[yellow]Warning: --model-contracts is only meaningful for "
                f"engine=dbt; ignoring for engine={engine_name}.[/yellow]"
            )

    # --dbt-tests-key: tests:/data_tests: dialect. Resolved here (not in
    # engines/) because the auto default consults the detected dbt binary
    # via build_runners — an edge engines/ must not have.
    if engine_name == "dbt":
        engine_kwargs["tests_key"] = _resolve_dbt_tests_key(args, logger)
        engine_kwargs["capabilities"] = _resolve_dbt_capabilities(logger)
        # A bare decimal type (``number`` / ``decimal``) resolves to scale 0
        # on Snowflake, so cents are silently truncated in the built table.
        # Surface it here — the fix is a contract edit (``number(12,2)``),
        # and after generation it's too late to notice.
        from fluid_build.engines.dbt import _types as _dbt_types

        for warning in _dbt_types.precision_warnings(contract, build):
            cprint(f"[yellow]Warning: {warning}[/yellow]")
    elif getattr(args, "dbt_tests_key", None):
        cprint(
            f"[yellow]Warning: --dbt-tests-key is only meaningful for "
            f"engine=dbt; ignoring for engine={engine_name}.[/yellow]"
        )

    transformation_intent = None
    if logical_model is not None:
        session = StageSession(
            store=resolve_store(workspace_root=contract_path.parent),
            workspace_root=contract_path.parent,
        )
        physical = BuilderAgent().build_physical(
            session,
            logical=logical_model,
            contract=contract,
            engine=engine_name,
        )
        transformation_intent = TransformationIntent(
            stages=[
                {
                    "name": spec.name,
                    "sql": spec.sql,
                    "layer": spec.layer,
                    "depends_on": spec.depends_on,
                    "outputs": spec.outputs,
                    "placeholder": spec.metadata.get("placeholder"),
                }
                for spec in physical.transform_plan.builds
            ],
            user_data_model=logical_model.model_dump(mode="json", by_alias=True),
            data_modeling_technique=logical_model.technique,
        )

    output_dir = _resolve_output_dir(args, build, engine_name)
    if all_builds:
        base_output = (
            Path(args.output)
            if getattr(args, "output", None)
            else (Path.cwd() / "speed_transformation_artifacts")
        )
        build_name = build.get("id") or f"build_{build_index}"
        output_dir = base_output / str(build_name)
    if engine_name == "dbt":
        engine_kwargs["output_dir"] = output_dir
        engine_kwargs["own_folder"] = all_builds

    _warn_unwired_consumes(contract, engine, engine_name, build_id=build.get("id"))

    # An engine models the rows a build writes; a data profile holds statistics a profile
    # run writes, so it gets no model, table or schema entry.
    from fluid_build.data_profile import without_profiles

    files = engine.generate(
        without_profiles(contract),
        build,
        build_index=build_index,
        transformation_intent=transformation_intent,
        workspace_root=contract_path.parent,
        **engine_kwargs,
    )
    if engine_name == "dbt" and not _dbt_sql_model_paths(files):
        raise CLIError(
            1,
            "dbt_models_empty",
            {
                "path": str(output_dir),
                "hint": (
                    "dbt generation produced no models/**/*.sql files. "
                    "Check that the build's outputs name an expose of the contract. For a forged "
                    "model, check labels.modelSidecar or pass --model with a valid sidecar."
                ),
            },
        )

    if engine_name == "dbt" and logical_model is not None:
        _refuse_own_source(files, logical_model.source_summary, contract, build, logger)

    if output_dir.exists() and not getattr(args, "overwrite", False):
        if any(output_dir.iterdir()):
            raise CLIError(
                1,
                "output_not_empty",
                {
                    "path": str(output_dir),
                    "hint": "Use --overwrite to replace existing files.",
                },
            )

    output_dir.mkdir(parents=True, exist_ok=True)
    _confine_generated_paths(files, output_dir)
    for rel_path, content in sorted(files.items()):
        file_path = output_dir / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
    return output_dir, files, engine_name


def _model_names(files: Dict[str, str]) -> List[str]:
    return [Path(path).stem for path in _dbt_sql_model_paths(files)]


def _models_without_sql(files: Dict[str, str]) -> List[str]:
    """The models that hold the placeholder, also as the way out of one that reads its source."""
    from fluid_build.engines.dbt._placeholder import CALL

    return sorted(Path(path).stem for path in _dbt_sql_model_paths(files) if CALL in files[path])


def _models_that_read_their_source(files: Dict[str, str]) -> List[str]:
    """Those of ``_models_without_sql`` that select from a source table when it exists (a layout
    forged from DDL): the placeholder is their ``else``."""
    from fluid_build.engines.dbt._placeholder import CALL

    return sorted(
        Path(path).stem
        for path in _dbt_sql_model_paths(files)
        if "{% else %}" in files[path].partition(CALL)[0] and CALL in files[path]
    )


def _shown(names: Any) -> str:
    names = list(names)
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _refuse_own_source(
    files: Dict[str, str],
    summary: Any,
    contract: Dict[str, Any],
    build: Dict[str, Any],
    logger: logging.Logger,
) -> None:
    """Refuse a project with a model that builds a table the contract was forged from: dbt would
    replace the source, also with a select that reads it."""
    from fluid_build.engines.dbt._relations import full_name, models_of_their_own_source
    from fluid_build.engines.dbt._types import adapter_for_build
    from fluid_build.util.contract import build_pattern

    written = (
        {}
        if build_pattern(build) == "hybrid-reference"
        else set(_model_names(files)) - set(_models_without_sql(files))
    )
    certain, possible = models_of_their_own_source(
        files, summary or {}, contract, adapter_for_build(build, contract), written=written
    )
    if possible:
        logger.warning(
            "dbt_model_may_be_its_source: only dbt fills in where these models build, and with the "
            "place this contract was forged from they would replace their source: %s.",
            _shown(possible),
        )
    if not certain:
        return
    raise CLIError(
        1,
        "dbt_model_is_its_source",
        {
            "error": (
                f"{len(certain)} dbt model(s) would build a table that this contract was forged "
                "from, so dbt would replace the source: "
                f"{_shown([full_name(source) for source in certain.values()])}. "
                "This project is not written."
            ),
            "hint": (
                "Give the exposes a schema of the product's own in binding.location (on BigQuery "
                "the dataset, on Glue the database) and run the command again. If the contract "
                "only describes tables that others fill, it needs no dbt project."
            ),
        },
    )


def _name_left_over_files(
    contract: Any, build: Any, output_dir: Path, files: Dict[str, str], *, own_folder: bool
) -> None:
    """Name the generated models in the project that this run did not write; none is deleted."""
    from fluid_build.engines.dbt._exposes import left_over_files

    for path, writer in left_over_files(contract, build, output_dir, files, own_folder=own_folder):
        if writer is None:
            cprint_literal(
                f"Warning: an earlier run generated {output_dir / path}. This run did not write "
                "it, and dbt still builds it. Delete the file, unless you have put work of your "
                "own into it."
            )
        else:
            cprint_literal(
                f"Note: {output_dir / path} is a model that build '{writer}' writes. If "
                "that build has a dbt project of its own, delete the file and generate again: "
                "else both projects write that table."
            )


def _confine_generated_paths(files: Dict[str, str], output_dir: Path) -> None:
    """Reject any generated path that resolves outside ``output_dir``.

    Engines build their output keys from contract fields -- the sql engine
    names each file ``{NN}_{stages[].name}.sql``, the dbt engine builds
    ``models/{layer}/{model}.sql``. ``stages[].name`` is an unconstrained
    string in the schema, so ``fluid validate`` accepts
    ``../../../../pwned`` and the writer would then land the file outside
    the project entirely. Contracts travel -- federation pulls them from
    other people's registries -- so whoever runs ``fluid generate`` is not
    necessarily whoever wrote the contract.

    Two deliberate choices:

    * **Fail loud, do not skip.** A silently dropped stage yields a project
      that looks generated but is missing a step.
      ``cli/_template_mode.py`` skips-and-warns instead because its entries
      are best-effort LLM output rather than the user's own declared
      pipeline.
    * **Check every key before writing any file.** An offending entry that
      sorts last would otherwise leave the earlier files on disk.

    ``Path.resolve()`` also collapses symlinks, and ``output_dir / key``
    discards ``output_dir`` entirely when ``key`` is absolute -- both are
    covered by comparing the resolved path against the resolved root.

    Escaping is not the only way a path can go wrong. Two DIFFERENT keys can
    resolve to the SAME file while both stay inside the output directory:
    ``02_z/../01_a.sql`` normalises onto ``01_a.sql``, the writer writes in
    sorted order, and the second write silently replaces the first stage's
    SQL. That is the same silent-loss class this function exists to prevent,
    so a collision is rejected here too -- one place covering every engine,
    rather than per-emitter name validation.
    """
    output_root = output_dir.resolve()
    claimed: Dict[str, str] = {}
    for rel_path in sorted(files):
        try:
            resolved = (output_dir / rel_path).resolve()
            resolved.relative_to(output_root)
        except ValueError:
            raise CLIError(
                1,
                "generated_path_outside_output_dir",
                {
                    "path": rel_path,
                    "output_dir": str(output_dir),
                    "hint": (
                        "A generated file path escapes the output directory. "
                        "This normally means a contract field that becomes a "
                        "filename (e.g. builds[].properties.stages[].name) "
                        "contains path separators or '..'."
                    ),
                },
            ) from None

        key = str(resolved)
        if key in claimed:
            raise CLIError(
                1,
                "generated_path_collision",
                {
                    "path": rel_path,
                    "collides_with": claimed[key],
                    "resolves_to": key,
                    "hint": (
                        "Two generated files resolve to the same path, so one "
                        "would silently overwrite the other. This normally "
                        "means two contract fields that become filenames "
                        "(e.g. builds[].properties.stages[].name) are equal, "
                        "or one contains path separators that normalise onto "
                        "the other."
                    ),
                },
            )
        claimed[key] = rel_path


def _resolve_dbt_capabilities(logger: logging.Logger) -> Any:
    """Resolve which v2-corrected YAML shapes the target dbt engine honours.

    Same seam as ``_resolve_dbt_tests_key``: the detection lives in
    ``build_runners`` and the emitters in ``engines``, which may not import it
    (import tiering), so the CLI resolves and passes the result down.

    No dbt on PATH resolves to the legacy shapes, matching the tests-key
    precedent -- they parse on every dbt 1.x, and a consumer actually running
    v2 has a v2 binary for the detector to find.
    """
    from fluid_build.build_runners.dbt.runner import (
        _detect_dbt_engine,
        _resolve_dbt_executable,
    )
    from fluid_build.engines.dbt._capabilities import LEGACY, resolve_dbt_capabilities

    dbt_bin = _resolve_dbt_executable()
    if dbt_bin is None:
        info(logger, "dbt_capabilities_resolved reason=no_dbt_binary shapes=legacy")
        return LEGACY
    flavor, version = _detect_dbt_engine(dbt_bin)
    caps = resolve_dbt_capabilities(flavor, version)
    info(
        logger,
        f"dbt_capabilities_resolved engine={flavor} version={version or '?'} "
        f"nest_test_arguments={caps.nest_test_arguments} "
        f"config_scoped_source_freshness={caps.config_scoped_source_freshness}",
    )
    return caps


def _resolve_dbt_tests_key(args: Any, logger: logging.Logger) -> str:
    """Resolve the tests:/data_tests: dialect for generated dbt YAML.

    Precedence: ``--dbt-tests-key`` flag > ``$FLUID_DBT_TESTS_KEY`` env >
    ``auto``. Auto detects the dbt binary the user would actually run
    (same resolution as the ``--dbt-validate`` gate — ``$DBT_EXECUTABLE``,
    PATH, venv-sibling) and picks per the verified support matrix:

    * Fusion (dbt v2, strict parser — deprecated keys are errors) →
      ``data_tests``
    * dbt-core >= 1.8 (rename landed in 1.8; both keys accepted, legacy
      deprecated) → ``data_tests``
    * dbt-core < 1.8, undetectable engine, or no dbt binary found →
      legacy ``tests`` (the only universally-parsed spelling — safest
      when we know nothing about the runtime that will parse the YAML)

    Ref: docs.getdbt.com/docs/dbt-versions/core-upgrade/upgrading-to-v1.8
    and .../upgrading-to-fusion.
    """
    import os

    choice = getattr(args, "dbt_tests_key", None) or os.getenv("FLUID_DBT_TESTS_KEY") or "auto"
    if choice in ("tests", "data_tests"):
        return choice
    if choice != "auto":
        # Env var can carry garbage the argparse choices never see.
        cprint(
            f"[yellow]Warning: FLUID_DBT_TESTS_KEY={choice!r} is not one of "
            f"auto|tests|data_tests; falling back to auto detection.[/yellow]"
        )

    # Mirrors _run_dbt_parse_gate: delegate dbt discovery to the build
    # runner's resolvers (cli → build_runners is an allowed edge; the
    # reverse is forbidden by the import-linter contracts).
    from fluid_build.build_runners.dbt.runner import (
        _detect_dbt_engine,
        _resolve_dbt_executable,
    )

    dbt_bin = _resolve_dbt_executable()
    if dbt_bin is None:
        info(logger, "dbt_tests_key_resolved key=tests reason=no_dbt_binary")
        return "tests"

    flavor, version = _detect_dbt_engine(dbt_bin)
    if flavor == "fusion":
        resolved = "data_tests"
    elif flavor == "core" and _dbt_core_version_at_least(version, (1, 8)):
        resolved = "data_tests"
    else:
        resolved = "tests"
    info(
        logger,
        f"dbt_tests_key_resolved key={resolved} engine={flavor} "
        f"version={version or '?'} dbt={dbt_bin}",
    )
    return resolved


def _dbt_core_version_at_least(version: str, floor: Tuple[int, int]) -> bool:
    """True when a detected dbt-core version string is ``>= floor``.

    Tolerates pre-release suffixes (``1.8.0b1``) by reading only the
    leading integers of the first two dotted components. Unparseable or
    empty versions return False — the caller then falls back to the
    legacy ``tests:`` key, which every dbt version parses.
    """
    parts = version.split(".")
    numbers: List[int] = []
    for part in parts[:2]:
        match = re.match(r"\d+", part)
        if match is None:
            return False
        numbers.append(int(match.group()))
    if len(numbers) < 2:
        return False
    return (numbers[0], numbers[1]) >= floor


def _dbt_sql_model_paths(files: Dict[str, str]) -> List[str]:
    """Return dbt SQL model paths, excluding project config and YAML files."""
    return [
        path
        for path in files
        if path.startswith("models/") and path.endswith(".sql") and "/." not in path
    ]


def _list_engines() -> int:
    """List available transformation engines."""
    from fluid_build.engines import list_engines

    engines = list_engines()
    if not engines:
        cprint("No transformation engines registered.")
        return 0

    cprint("Available transformation engines:\n")
    for name in engines:
        from fluid_build.engines import get_engine

        engine = get_engine(name)
        patterns = ", ".join(engine.supported_patterns) if engine else ""
        cprint(f"  {name:12s} patterns: {patterns}")

    cprint("\nUsage: fluid generate transformation (optional CONTRACT.fluid.yaml)")
    cprint("Engine is auto-detected from builds[].engine in the contract.")
    return 0


def _print_summary(output_dir: Path, files: Dict[str, str], engine_name: str) -> None:
    """Print a clean summary of generated files."""
    cprint(f"\nGenerated {len(files)} files ({engine_name} engine):\n")

    # Group by directory
    dirs: Dict[str, list] = {}
    for rel_path in sorted(files.keys()):
        parts = rel_path.split("/")
        if len(parts) > 1:
            dir_name = "/".join(parts[:-1])
        else:
            dir_name = "."
        dirs.setdefault(dir_name, []).append(parts[-1])

    for dir_name, file_names in sorted(dirs.items()):
        if dir_name == ".":
            for f in file_names:
                cprint(f"  {output_dir / f}")
        else:
            cprint(f"  {output_dir / dir_name}/")
            for f in file_names:
                cprint(f"    {f}")

    reading = _models_that_read_their_source(files) if engine_name == "dbt" else []
    if reading:
        cprint_literal(
            f"\n{len(reading)} model(s) select from their source table, and build an empty table or "
            f"view where it does not exist: {', '.join(reading)}"
        )
    empty = sorted(set(_models_without_sql(files)) - set(reading)) if engine_name == "dbt" else []
    if empty:
        cprint_literal(
            f"\n{len(empty)} model(s) have no SQL yet and build an empty table or view: "
            f"{', '.join(empty)}"
        )
    cprint("\nTip: To regenerate after editing the contract: fluid generate transformation")


def _should_run_dbt_gate(args: Any, engine_name: str) -> bool:
    """Gate predicate: true when the user opted in *and* engine is dbt.

    Any other engine is silently skipped — ``dbt parse`` is only
    meaningful for dbt projects. This keeps the flag generic enough to
    stay on in multi-build CI pipelines that mix dbt with SQL scripts.
    """
    if not getattr(args, "dbt_validate", False):
        return False
    return engine_name == "dbt"


def _run_dbt_parse_gate(output_dir: Path, logger: logging.Logger) -> bool:
    """Run ``dbt parse`` in ``output_dir`` and surface any failures.

    Returns True on success (parse clean) or when dbt isn't installed —
    we warn in the latter case rather than hard-failing so CI pipelines
    without dbt can opt in without breaking. Returns False only on an
    actual parse error so the caller can bump the exit code.

    Honours the project-local ``profiles.yml`` that the generator just
    emitted by passing ``--profiles-dir <output_dir>`` when that file
    exists. Without this, a fresh user with no ``~/.dbt/profiles.yml``
    would see the gate fail out of the box even though the project it
    just generated is self-contained.

    dbt discovery is delegated to the build runner's resolvers so the
    gate honours ``$DBT_EXECUTABLE`` (path, bare name, or multi-token
    wrapper like ``poetry run dbt``) plus the venv-sibling fallback —
    previously this was a hard ``shutil.which("dbt")``, inconsistent
    with how ``fluid apply`` resolves dbt.

    When the generator emitted a ``packages.yml`` — which it does for any
    contract using a namespaced test (``dbt_utils.recency``,
    ``dbt_expectations.*``), i.e. most non-trivial contracts — ``dbt
    parse`` refuses to run at all until the packages are installed
    ("dbt expects 1 package(s) ... Run `dbt deps`"). That short-circuits
    the gate on a chore instead of on the user's contract, so we run
    ``dbt deps`` first.
    """
    import os
    import subprocess

    from fluid_build.build_runners.dbt._profile_hosts import (
        DbtProfileHostError,
        check_profile_hosts,
    )
    from fluid_build.build_runners.dbt.profiles import (
        _load_dbt_project_config,
        _resolve_dbt_profile_name,
    )
    from fluid_build.build_runners.dbt.runner import (
        _configured_dbt_command_prefix,
        _resolve_dbt_executable,
    )

    command_prefix = _configured_dbt_command_prefix()
    if command_prefix is None:
        dbt_bin = _resolve_dbt_executable()
        if dbt_bin is None:
            cprint(
                "[yellow]--dbt-validate set but no usable dbt was found "
                "(checked $DBT_EXECUTABLE, PATH, and the active venv). "
                "Install dbt (e.g. `pip install dbt-core dbt-postgres`) "
                "or set DBT_EXECUTABLE to enable this gate. Skipping.[/yellow]"
            )
            return True
        command_prefix = [dbt_bin]

    # Only inject --profiles-dir when the generator emitted a local
    # profiles.yml. If the project ships without one (e.g. user already
    # manages ~/.dbt/profiles.yml), let dbt use its default resolution.
    profiles_args: List[str] = []
    if (output_dir / "profiles.yml").exists():
        profiles_args = ["--profiles-dir", str(output_dir)]
        if (output_dir / "dbt_project.yml").is_file():
            try:
                check_profile_hosts(
                    {"id": output_dir.name},
                    output_dir / "profiles.yml",
                    _resolve_dbt_profile_name({}, _load_dbt_project_config(output_dir)),
                    os.getenv("DBT_TARGET"),
                )
            except DbtProfileHostError as exc:
                cprint_literal(f"✗ {exc.what}. {exc.why} {exc.fix}")
                return False

    # ``--mesh-hub`` folds the package pins into ``dependencies.yml`` instead
    # (dbt forbids both files coexisting -- see ``engines/dbt/packages_yml``),
    # so gating on ``packages.yml`` alone silently skipped ``dbt deps`` for
    # exactly the mesh projects that need it, and ``dbt parse`` then failed
    # with "found N package(s) ... but only 0 package(s) installed".
    _pins_declared = (output_dir / "packages.yml").exists() or (
        output_dir / "dependencies.yml"
    ).exists()
    if _pins_declared and not (output_dir / "dbt_packages").is_dir():
        deps_command = [*command_prefix, "deps", "--project-dir", str(output_dir), *profiles_args]
        cprint(f"\n[cyan]Running `dbt deps` against {output_dir}[/cyan]")
        try:
            deps = subprocess.run(deps_command, capture_output=True, text=True, check=False)
        except Exception as exc:  # noqa: BLE001
            error(logger, f"dbt_deps_gate_failed_to_spawn: {exc}")
            return False
        if deps.returncode != 0:
            cprint(
                "[red]✗ dbt deps failed — the packages the generated tests "
                "reference could not be installed:[/red]"
            )
            for stream in ((deps.stderr or "").strip(), (deps.stdout or "").strip()):
                if stream:
                    cprint(stream)
            return False

    command = [*command_prefix, "parse", "--project-dir", str(output_dir), *profiles_args]

    cprint(f"\n[cyan]Running `dbt parse` against {output_dir}[/cyan]")
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception as exc:  # noqa: BLE001
        error(logger, f"dbt_parse_gate_failed_to_spawn: {exc}")
        return False

    if completed.returncode == 0:
        cprint("[green]✓ dbt parse succeeded.[/green]")
        return True

    cprint("[red]✗ dbt parse failed — surfacing output:[/red]")
    stderr = (completed.stderr or "").strip()
    stdout = (completed.stdout or "").strip()
    if stderr:
        cprint(stderr)
    if stdout:
        cprint(stdout)
    return False
