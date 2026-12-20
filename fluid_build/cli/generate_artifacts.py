# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate artifacts`` — pipeline stage 3.

Fanout wrapper that takes a stage-1 bundle (.tgz) and emits catalog-ready
artifacts (ODCS, ODPS-Bitol, ODPS (Linux Foundation), schedule DAGs, policy
bindings, Spark job configs, PySpark schema modules, the contract's custom
scaffold) into a single directory with a unified MANIFEST.json. ``opds`` is
the Open Data Product Specification (Linux Foundation) key; the bare ``odps``
emit key is a deprecated alias that resolves to ``opds``. Each standard is written at its
newest version unless ``--odps-lf-version``, ``--odps-bitol-version`` or
``--odcs-version`` says another. Delegates all
emission to existing per-format commands; orchestration lives in
``fluid_build.forge.core.artifact_fanout``.

Registered as a subcommand of ``fluid generate``:

    fluid generate artifacts <bundle.tgz> [--out dir] [--emit csv] [--manifest path]
"""

from __future__ import annotations

import argparse
import logging
import os
import tempfile
from pathlib import Path
from typing import Optional

from fluid_build.attribution.keys import environment_from_args
from fluid_build.cli import _standards_versions
from fluid_build.cli._common import CLIError, check_output_folders
from fluid_build.cli.console import cprint
from fluid_build.observability.tracing import traced_stage as _traced_stage

#: The examples and notes ``fluid generate artifacts --help`` ends with.
_EPILOG = (
    "Examples:\n"
    "  fluid generate artifacts dist/product.fluid.bundle.tgz \\\n"
    "      --out dist/artifacts/\n"
    "  fluid generate artifacts bundle.tgz --emit odps-bitol,odcs\n"
    "  fluid generate artifacts contract.fluid.yaml --out /tmp/art  # dev shortcut\n"
    "  # schedule DAGs that run `fluid apply --env aws` on the Airflow worker\n"
    "  fluid generate artifacts runtime/bundle.tgz --env aws \\\n"
    "      --contract-path contracts/orders/contract.fluid.yaml\n\n"
    "  # PySpark StructType modules too (pyspark-schema/<port>_schema.py)\n"
    "  fluid generate artifacts bundle.tgz --emit odcs,pyspark-schema\n\n"
    "  # the contract's custom scaffold too (custom-scaffold/)\n"
    "  fluid generate artifacts bundle.tgz \\\n"
    "      --emit odps-bitol,odcs,opds,schedule,policies,spark,custom-scaffold\n\n"
    "custom-scaffold runs the custom-scaffold engine, an optional extra:\n"
    "  pip install 'data-product-forge[custom-scaffold]'\n"
    "It renders the bundles' templates in this process, so name it only where the\n"
    "contract's bundles are trusted (not on a build of an untrusted pull request).\n"
    "A git bundle that authenticates needs its host in\n"
    "FLUID_CUSTOM_SCAFFOLD_AUTH_HOSTS and a secret_ref that starts with\n"
    "the prefix FLUID_SCAFFOLD_, both set where the command runs, never in the\n"
    "contract.\n\n"
    "Note: --emit dbt is NOT supported. dbt projects are execution artifacts;\n"
    "use `fluid generate speed-transformation` instead.\n"
)


def register_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Register as a subcommand of ``fluid generate``."""
    p = subparsers.add_parser(
        "artifacts",
        help=(
            "Fanout bundle → catalog artifacts (ODCS, ODPS as opds, ODPS-Bitol, schedule, "
            "policies, Spark job configs, PySpark schemas, custom scaffold)"
        ),
        description=(
            "Stage-3 of the 11-stage pipeline. Reads a Phase-2 bundle and emits "
            "ODCS per-port, ODPS-Bitol, ODPS (Linux Foundation), schedule DAGs, "
            "compiled policy bindings, each forge Spark build's job.json (the "
            "bytes OpenTofu uploads) and the files the contract's "
            "extensions.customScaffold block generates into <out>/, with a unified "
            "MANIFEST.json hashed over every emitted file. ``opds`` is the "
            "Open Data Product Specification (Linux Foundation) key; the bare ``odps`` emit key is a "
            "deprecated alias that resolves to ``opds``. Each standard is written at its newest "
            "version unless --odps-lf-version, --odps-bitol-version or --odcs-version says "
            "another."
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "bundle",
        help=(
            "Path to a Phase-2 bundle (.tgz) OR a raw resolved contract "
            "(.yaml/.yml). Bundle input is the CI path (MANIFEST re-verified); "
            "contract input is a local-dev shortcut."
        ),
    )
    p.add_argument(
        "--out",
        default="dist/artifacts",
        help=(
            "Output directory for emitted artifacts. Default: dist/artifacts. Stage 3 owns its "
            "subdirectories there (odcs/, odps-bitol/, opds/, schedule/, policy/, spark/, "
            "pyspark-schema/, custom-scaffold/) and replaces what an earlier run wrote in them "
            "on every run, whatever --emit names. An unknown key, a change-request build or a "
            "scaffold bundle in custom-scaffold/ (fluid-scaffold.yaml) refuses the run before "
            "anything there changes."
        ),
    )
    p.add_argument(
        "--emit",
        default=None,
        help=(
            "Comma-separated emit selector. Valid: opds, odps-bitol, odcs, schedule, "
            "policies, spark, pyspark-schema, custom-scaffold. ``spark`` writes "
            "spark/<build id>/job.json for each forge Spark build; ``pyspark-schema`` "
            "writes pyspark-schema/<port>_schema.py, the module `fluid generate "
            "pyspark-schema` writes, for each output port with columns; "
            "``custom-scaffold`` writes custom-scaffold/, the files the contract's "
            "extensions.customScaffold block generates (needs "
            "data-product-forge[custom-scaffold]; it runs the bundles' templates, so name "
            "it where they are trusted). ``odps`` is accepted as a deprecated "
            "alias of ``opds`` (the Open Data Product Specification target). "
            "Default: every key but pyspark-schema and custom-scaffold. "
            "``dbt`` is NOT a valid emit key — dbt projects are execution artifacts "
            "(see `fluid generate speed-transformation`)."
        ),
    )
    p.add_argument(
        "--manifest",
        default=None,
        help=(
            "Path to write MANIFEST.json. Default: <out>/MANIFEST.json. "
            "The manifest carries SHA-256 per emitted file plus a merkle root "
            "that stage-4 ``fluid validate artifacts`` re-verifies."
        ),
    )
    p.add_argument(
        "--env",
        default=None,
        help=(
            "Environment the artifacts are for. A bundle must have been built for "
            "it (``fluid bundle --env <env>``); a bundle built for another env is "
            "refused, because a bundle is never re-overlaid. A raw contract gets the "
            "overlay applied, exactly as ``fluid bundle --env <env>`` would. Every "
            "schedule DAG runs ``fluid apply --env <env>``; for the DAGs the default "
            "is $FLUID_ENV, the variable the generated pipelines apply with; when "
            "that is unset too, no --env (with a warning if the contract has "
            "overlays). An empty --env '' means no --env."
        ),
    )
    p.add_argument(
        "--contract-path",
        default=None,
        help=(
            "The contract's path relative to the project directory, which schedule "
            "DAGs append to $FLUID_PROJECT_DIR on the Airflow worker. Default: the "
            "input's path relative to the current directory for a raw contract; "
            "contract.fluid.yaml (with a warning) for a bundle."
        ),
    )
    from fluid_build.util.airflow_task_flags import add_task_flags

    add_task_flags(p)
    _standards_versions.add_arguments(p)
    p.add_argument(
        "--allow-scaffold-on-change-request",
        action="store_true",
        default=False,
        help=(
            "Run custom-scaffold on a change-request build too. By default stage 3 refuses it "
            "when the CI marks the build as a pull or merge request (CHANGE_ID, "
            "GITHUB_EVENT_NAME=pull_request, CI_MERGE_REQUEST_IID, ...): the bundles' "
            "templates would run the change's code with the job's credentials. Only this "
            "flag overrides it, never a variable."
        ),
    )
    p.set_defaults(generate_sub="artifacts", func=_run_from_generate)


def _fanout_input_for_env(
    input_path: Path, env: Optional[str], tmpdir: Path, logger: logging.Logger
) -> Path:
    """The file ``run_fanout`` should read so the artifacts describe ``env``.

    * No ``env``: ``input_path`` unchanged (historical behaviour).
    * A bundle: unchanged, after :func:`check_bundle_env` proves it was built
      for ``env``. The bundle already carries the overlay-applied contract.
    * A raw contract: the document ``fluid bundle <contract> --env <env>``
      freezes (:func:`fluid_build.cli.bundle.materialize_contract`, the same
      code), written as a deterministic bundle under ``tmpdir``. So stage 3
      on a contract emits the artifacts stage 3 on that bundle would (the
      policy bindings of a cloud overlay, for one, only exist there).
    """
    if not env:
        return input_path
    # ``run_fanout`` refuses a bad env before anything is written; the overlay
    # search below turns ``env`` into a file name, so refuse it first here.
    from fluid_build.schedulers.airflow import fluid_apply

    try:
        fluid_apply.validate_env_name(env)
    except fluid_apply.ScheduleRenderError as exc:
        raise CLIError(1, "generate_artifacts_failed", {"error": str(exc), "emit_key": "schedule"})
    from fluid_build._contract_loader import _is_bundle_path, check_bundle_env

    if _is_bundle_path(str(input_path)):
        check_bundle_env(str(input_path), env, logger)
        return input_path
    from fluid_build.cli.bundle import bundle_contract_id, materialize_contract
    from fluid_build.forge.core.bundle import build_bundle_tgz

    try:
        merged, _overlay = materialize_contract(input_path, env, logger)
    except CLIError:
        raise
    except Exception as exc:  # noqa: BLE001 — compile/overlay raise several types
        raise CLIError(
            1, "contract_load_failed", {"path": str(input_path), "env": env, "error": str(exc)}
        )
    materialised = tmpdir / "contract.bundle.tgz"
    build_bundle_tgz(merged, materialised, contract_id=bundle_contract_id(merged))
    return materialised


def _run_from_generate(args: argparse.Namespace, logger: logging.Logger) -> int:
    """Entry point when called via ``fluid generate artifacts``."""
    return run(args, logger)


@_traced_stage("generate_artifacts")
@environment_from_args
def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    from fluid_build.forge.core.artifact_fanout import FanoutError, run_fanout

    bundle_path = Path(args.bundle)
    out_dir = Path(args.out)
    manifest_path = Path(args.manifest) if args.manifest else None
    # A version no exporter writes is refused before anything is read, cleared or written.
    standards = _standards_versions.requested(args)

    if not bundle_path.exists():
        raise CLIError(2, "generate_artifacts_input_missing", {"path": str(bundle_path)})
    # Before anything is cleared or made: a folder link on the way to --out (or --manifest),
    # below the working folder, that leads outside it is refused (``util/own_files``).
    check_output_folders(
        str(out_dir / "MANIFEST.json"), str(manifest_path) if manifest_path else None
    )

    env = getattr(args, "env", None)
    try:
        with tempfile.TemporaryDirectory(prefix="fluid-artifacts-env-") as tmpdir:
            fanout_input = _fanout_input_for_env(bundle_path, env, Path(tmpdir), logger)
            manifest = run_fanout(
                fanout_input,
                out_dir,
                emit_raw=args.emit,
                manifest_path=manifest_path,
                logger=logger,
                env=_schedule_env(args, logger),
                contract_path=getattr(args, "contract_path", None),
                # The fanout plans the --task-* flags with the contract's taskRunner blocks, as
                # ``generate schedule`` does, before it writes or clears anything.
                task_flags=args,
                standards=standards,
                # A temporary --env bundle records no location; the DAGs still
                # run the contract that was given.
                source_path=None if fanout_input == bundle_path else bundle_path,
                allow_scaffold_on_change_request=bool(
                    getattr(args, "allow_scaffold_on_change_request", False)
                ),
            )
    except FanoutError as exc:
        # Surface emit-key context so the operator knows which generator failed; an
        # emitter's own code (a column Spark cannot hold, say) replaces the generic one.
        meta = {"error": str(exc)}
        if exc.key:
            meta["emit_key"] = exc.key
        meta.update(exc.context)
        raise CLIError(1, exc.code or "generate_artifacts_failed", meta)

    if env:
        cprint(f"   env: {env}")
    cprint(f"✅ Artifacts written to {out_dir}")
    cprint(f"   MANIFEST digest: {manifest['digest']}")
    cprint(f"   files: {len(manifest.get('files', {}))}")
    return 0


def _schedule_env(args: argparse.Namespace, logger: logging.Logger) -> Optional[str]:
    """The ``--env`` baked into schedule DAGs: the flag, else ``$FLUID_ENV``.

    The generated pipelines apply with ``--env "${FLUID_ENV:-dev}"`` (stage
    7), so reading the same variable keeps a scheduled run on the target the
    pipeline applied to when stage 3 is not given ``--env``. An empty
    ``FLUID_ENV`` counts as unset, as it does in ``${FLUID_ENV:-dev}``. An
    empty ``--env ''`` is returned as ``""``: no ``--env``, on purpose, so the
    fanout does not warn about it.
    """
    explicit = getattr(args, "env", None)
    if explicit is not None:
        return str(explicit)
    from_env = os.environ.get("FLUID_ENV") or None
    if from_env is not None:
        logger.info("generate_artifacts_schedule_env_from_fluid_env", extra={"env": from_env})
    return from_env
