# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/cli/verify.py
"""
FLUID Verify Command - Multi-Dimensional Contract Validation

Verifies that deployed infrastructure matches the contract specification.
Performs dimensional analysis across:
  1. Schema Structure (column names, counts)
  2. Data Types (field types)
  3. Constraints (nullable/required modes)
  4. Location (region/location)

Provides severity-based drift assessment with clear remediation guidance.
"""

import argparse
import contextvars
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build._errors import spell
from fluid_build.attribution.keys import command_environment, environment_scoped
from fluid_build.cli.console import cprint, cprint_literal, success, warning
from fluid_build.cli.console import error as console_error
from fluid_build.observability.tracing import traced_stage as _traced_stage
from fluid_build.providers._sql_safety import quote_ansi_string_literal, validate_ident
from fluid_build.providers.snowflake.util.config import resolve_env_templates
from fluid_build.providers.snowflake.util.typefamily import (
    SNOWFLAKE_TYPE_FAMILIES,
    normalize_snowflake_field_name,
    normalize_snowflake_type,
)
from fluid_build.util.contract import REFERENCE_PATTERNS, build_pattern, builds_writing_expose
from fluid_build.util.masked_values import REDACTED, mask_emitted

from ._common import CLIError, load_contract_with_overlay, write_report

LOG = logging.getLogger("fluid.cli.verify")

# Snowflake binding formats that address a *relation* — a table or a view.
# Both are verified the same way: INFORMATION_SCHEMA.COLUMNS and
# ``SELECT COUNT(*)`` are relation-agnostic in Snowflake. ``snowflake_view``
# is the format the dbt importer emits for every view-materialized model —
# the dominant materialization in any staging layer — so rejecting it made
# `fluid verify` unusable on the importer's own output.
_SNOWFLAKE_RELATION_FORMATS = frozenset({"snowflake_table", "snowflake_view"})


def _is_snowflake_relation(format_type: Any, expose: Mapping[str, Any]) -> bool:
    """An expose verified as a Snowflake table: a ``snowflake_table`` or ``snowflake_view``, or
    an Iceberg table in Snowflake's own catalog (read like a table, plus its ``iceberg``
    dimension). An Iceberg table in a Glue or REST catalog is not checked here: the build writes
    it into the catalog-linked database, under names this location does not give."""
    from fluid_build.iac.providers.snowflake_platform import is_snowflake_cataloged

    return format_type in _SNOWFLAKE_RELATION_FORMATS or is_snowflake_cataloged(
        expose.get("binding") or {}
    )


COMMAND = "verify"


def _hydrate_dotenv_into_environ(project_root: Path, environment: Optional[str]) -> None:
    """Hydrate ``os.environ`` from ``.env`` files and ``FLUID_SECRETS_FILE``.

    Thin shim over ``_common.hydrate_dotenv`` — kept in this module so tests
    and legacy callers that import it from ``fluid_build.cli.verify`` keep
    working. See the shared helper's docstring for load order and error
    semantics.
    """
    from ._common import hydrate_dotenv

    hydrate_dotenv(project_root, environment=environment)


def _written_pattern(build: Mapping[str, Any]) -> Optional[str]:
    """``build_pattern`` for a build that names a ``pattern``, ``None`` for one that has the
    default."""
    return build_pattern(build) if build.get("pattern") else None


def _is_reference_only(
    contract: Mapping[str, Any],
    expose_id: Any,
    expose: Any,
    pattern_of: Callable[[Mapping[str, Any]], Optional[str]] = build_pattern,
) -> bool:
    """Whether a pipeline outside forge-cli writes the expose, so that a missing table is not a
    failure: no build of the contract writes it, or reference builds alone do
    (``builds_writing_expose``: a build that names no ``outputs`` may write every expose).

    Per expose, not per contract: one reference build says nothing of the table another build
    writes. A topic no build writes is not one: ``fluid apply`` creates the topic itself. Nor is
    an expose no build names beside a forge-cli build that does not say what it writes
    (:func:`_misplaced`), nor any expose of a contract whose ``builds`` cannot be read.
    A build without a ``pattern`` has the default one (``util.contract.build_pattern``). forge-cli
    may run that build all the same, so a table that is there and empty is excused only with
    ``pattern_of=_written_pattern``: for a reference pattern that the contract writes down.
    """
    builds = contract.get("builds") or []
    if not isinstance(builds, list) or not all(isinstance(build, Mapping) for build in builds):
        return False
    writers = builds_writing_expose(expose_id, builds)
    if any(pattern_of(build) not in REFERENCE_PATTERNS for build in writers):
        return False
    if any(isinstance(build.get("outputs"), list) for build in writers):
        return True  # a reference build names the expose
    if not writers and isinstance(expose, Mapping) and _is_kafka_topic(expose.get("binding")):
        return False
    return not any(_misplaced(contract, build, pattern_of) for build in builds)


def _misplaced(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    pattern_of: Callable[[Mapping[str, Any]], Optional[str]] = build_pattern,
) -> bool:
    """Whether a forge-cli build's ``outputs`` leave open which expose it writes: the list is
    empty, or names something the contract does not expose (a misspelled id)."""
    if pattern_of(build) in REFERENCE_PATTERNS:
        return False
    outputs = build.get("outputs")
    exposed = [
        expose.get("exposeId") or expose.get("id")
        for expose in contract.get("exposes") or []
        if isinstance(expose, Mapping)
    ]
    return isinstance(outputs, list) and (
        not outputs or any(output not in exposed for output in outputs)
    )


def _print_reference_only(exposes: Sequence[Any], total: int) -> None:
    """Say which exposes are not held to a table that is there."""
    if not exposes:
        return
    names = "every expose" if len(exposes) == total else _named([str(e) for e in exposes])
    cprint_literal(
        f"   (reference-only: {names}; no build of forge-cli's own writes it, so a missing "
        "table is reported as INFO, not treated as a verification failure)"
    )


# Re-exported from the shared Snowflake type-folding module so ``fluid
# verify`` and the OpenTofu apply engine compare a contract against a live
# table with one table of aliases, not two hand-mirrored copies.
_SNOWFLAKE_TYPE_FAMILIES = SNOWFLAKE_TYPE_FAMILIES
_normalize_snowflake_type = normalize_snowflake_type
_normalize_snowflake_field_name = normalize_snowflake_field_name


def register(sp: argparse._SubParsersAction) -> None:
    """Register the verify command with the CLI"""
    p = sp.add_parser(
        "verify",
        help="Verify deployed resources match contract schema",
        description="""
Verify that deployed infrastructure matches the FLUID contract specification.

Multi-Dimensional Analysis:
  • Schema Structure: Column names and counts
  • Data Types: Field type validation
  • Constraints: nullable/required enforcement
  • Location: Region/location compliance

Severity Levels:
  🔴 CRITICAL - Data loss or system break potential (manual intervention required)
  🟡 WARNING - Non-breaking but should be addressed (manual recommended)
  🔵 INFO - Informational only (auto-fixable or acceptable)
  🟢 SUCCESS - Perfect match (no action needed)

Examples:
  # Verify all exposed data products with dimensional analysis
  fluid verify contract.fluid.yaml

  # Show detailed field-by-field differences
  fluid verify contract.fluid.yaml --show-diffs

  # Exit with error code on CRITICAL drift or verification errors (CI/CD)
  fluid verify contract.fluid.yaml --strict

  # Exit with error code on ANY mismatch, including the non-critical drift
  # --strict downgrades (e.g. a required column that went nullable)
  fluid verify contract.fluid.yaml --strict --fail-on-warning

  # Output machine-readable report
  fluid verify contract.fluid.yaml --out verification-report.json

Use Cases:
  - CI/CD pipelines: Ensure deployment succeeded correctly
  - Production monitoring: Detect configuration drift  
  - Contract compliance: Validate schema enforcement
  - Pre-deployment checks: Verify before apply

        """,
        epilog="""Object stores:
  An s3:// location is opened with YOUR credentials, and the contract names the bucket:
  verify prints the row count, column names and masked-column shapes of that object.
  Set FLUID_OBJECT_STORE_ALLOWLIST (for example s3://garden-lake,s3://orchard) in the
  environment to refuse any other bucket before a request is made. Unset, the
  contract chooses the bucket. The same setting covers the DuckDB landing and the
  embedded-SQL build of fluid apply; Spark, dbt, Kafka Connect, the local Iceberg
  publish, the Athena verify route and OpenTofu cloud applies do not read it.
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    p.add_argument(
        "contract",
        help=(
            "Path to FLUID contract YAML file, or a stage-1 bundle (.tgz). Relative "
            "local output paths resolve against the source contract's directory."
        ),
    )

    p.add_argument(
        "--expose",
        "--expose-id",
        dest="expose_id",
        help="Verify specific expose by ID (default: all exposes)",
    )
    p.add_argument(
        "--streaming-timeout",
        type=float,
        default=120,
        help="Seconds to wait for fresh managed Flink checkpoint/commit evidence (default: 120)",
    )

    p.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Exit non-zero on CRITICAL drift (missing fields, type mismatches, "
            "region drift, an Iceberg table older than its qos.freshnessSLO, a "
            "local csv/parquet output whose columns differ from "
            "the declared schema) and on verification errors. Non-critical drift "
            "(nullable-vs-required constraints, extra columns) is reported and "
            "downgraded to a warning — add --fail-on-warning to gate on those too. "
            "Also exits non-zero when nothing was verified: every expose was "
            "skipped (no verifier for its binding, or a reference-only table not "
            "built yet) and no build's post-apply probe read a run record. A run "
            "that verified anything only reports its skips. --warn-only "
            "downgrades the nothing-verified failure. Also fails when the last run of an "
            "acquisition build failed, or passed its dead-letter limit or its row budget "
            "(--warn-only downgrades it). "
            "Also fails when a scale, shift or "
            "permute rule cannot be checked from the data, unless the run record of the "
            "landing says the rule was applied to this very file. The record counts only if "
            "this machine's own apply wrote it (a record from another machine or an older "
            "release is not used) and it holds the file's SHA-256 and size (a replaced file "
            "or a copy fails); --warn-only downgrades that too, and VERIFY_STRICT=false does "
            "in a generated pipeline."
        ),
    )

    p.add_argument(
        "--fail-on-warning",
        dest="fail_on_warning",
        action="store_true",
        help=(
            "Exit non-zero on ANY mismatch, including the non-critical drift "
            "--strict downgrades. Use for a CI gate that must not let a "
            "required→nullable change through. Like --strict, also fails a run "
            "that verified nothing, and a run with a scale, shift or permute rule "
            "that cannot be checked from the data and has no matching run record of the "
            "landing (--warn-only, or VERIFY_STRICT=false in a generated pipeline, "
            "downgrades both)."
        ),
    )
    p.add_argument(
        "--require-every-port",
        dest="require_every_port",
        action="store_true",
        help=(
            "Exit non-zero unless every expose was verified: one that was skipped (no "
            "verifier for its binding, or a reference-only table not built yet) fails "
            "the run and is named, so one verified port never stands for all. "
            "--warn-only does not downgrade it. Not with --expose."
        ),
    )

    p.add_argument("--out", help="Output verification report to JSON file")
    p.add_argument(
        "--release",
        metavar="SRC",
        help=(
            "The sealed release this checks (a directory or s3://): verified first, and named "
            "in the --out report, for fluid runs receipt record"
        ),
    )

    p.add_argument(
        "--show-diffs", action="store_true", help="Show detailed field-by-field differences"
    )

    p.add_argument(
        "--reconcile-dbt",
        action="store_true",
        help=(
            "Cross-check the contract schema against the build's dbt project "
            "(models/**/schema.yml) and flag drift. Static, warehouse-free. "
            "Drift exits non-zero unless --warn-only is set."
        ),
    )

    p.add_argument(
        "--reconcile-lineage",
        action="store_true",
        help=(
            "Cross-check the contract's declared lineage (consumes[]/exposes[]) "
            "against local run evidence (.fluid run records + cursors) and the "
            "catalog publish payload. Local-only, no network. Critical drift "
            "(an undeclared read or a publish-payload mismatch) fails under "
            "--strict unless --warn-only is set; soft drift never fails."
        ),
    )

    # Opt-in, not automatic like ``fluid diff``'s: verify is the post-apply
    # data check (schema, masking, row counts) and runs as the last stage of
    # every generated pipeline, so an implicit init + refresh of every managed
    # resource would change its runtime and its failure surface everywhere.
    p.add_argument(
        "--state-drift",
        dest="state_drift",
        action="store_true",
        help=(
            "Also refresh the state `fluid apply` keeps for a cloud contract and "
            "fail on resources changed outside the apply (as `fluid diff` does; "
            "--warn-only downgrades). Skipped, with a note, when no state is reachable."
        ),
    )
    p.add_argument(
        "--state-backend",
        default=None,
        help=(
            "With --state-drift: the remote state `fluid apply` used (default "
            '$FLUID_STATE_BACKEND, else local; "" forces local)'
        ),
    )
    p.add_argument(
        "--workspace-dir",
        metavar="DIR",
        default=None,
        help="With --state-drift: the directory `fluid apply` ran in (default: .)",
    )

    p.add_argument(
        "--warn-only",
        action="store_true",
        help=(
            "Downgrade --reconcile-dbt / --reconcile-lineage / --state-drift drift, "
            "a missed freshness objective (qos.freshnessSLO), a masking rule (scale, "
            "shift or permute) the data cannot show, a failed acquisition probe, and the "
            "failure of a --strict run that "
            "verified nothing, to a warning (exit 0). It downgrades all of these "
            "together. Reports it but does not fail the build."
        ),
    )

    # AWS S3+Glue bindings are verified through Glue and an Athena COUNT(*);
    # see fluid_build/cli/_verify_athena.py and docs/verify-aws-athena.md (IAM).
    # Each flag falls back to its env var.
    p.add_argument(
        "--athena-output-location",
        dest="athena_output_location",
        metavar="S3_URI",
        help=(
            "Where Athena writes its query results (the row count, and an Iceberg "
            "table's snapshots; env "
            "FLUID_ATHENA_OUTPUT_LOCATION). Default: the workgroup's configured "
            "location, else s3://<binding bucket>/.fluid/athena-results/. A "
            "workgroup that enforces its own location always wins."
        ),
    )
    p.add_argument(
        "--athena-workgroup",
        dest="athena_workgroup",
        metavar="NAME",
        help="Athena workgroup for the queries (env FLUID_ATHENA_WORKGROUP; default primary)",
    )
    p.add_argument(
        "--athena-timeout",
        dest="athena_timeout",
        type=float,
        metavar="SECONDS",
        help=(
            "Stop an Athena query (the row count, an Iceberg table's snapshots) and fail "
            "after this long "
            "(env FLUID_ATHENA_TIMEOUT_SECONDS; default 300)"
        ),
    )

    p.add_argument("--env", help="Environment overlay file")

    p.set_defaults(func=run)


def _bundle_env_matches(contract_path: str, env: Optional[str]) -> None:
    """For a stage-1 bundle, the loader's own check that ``env`` is the one it was built for
    (``check_bundle_env``); nothing for a contract file.

    Raises:
        ValueError: the bundle was built for another environment.
    """
    from fluid_build._contract_loader import _is_bundle_path, check_bundle_env

    if not _is_bundle_path(contract_path):
        return
    try:
        check_bundle_env(contract_path, env, logging.getLogger("fluid.verify.bundle"))
    except CLIError as exc:
        built = exc.context.get("bundle_env")
        raise ValueError(
            f"--env {env}: the bundle was built for "
            + (f"--env {built}" if built else "no --env (the base contract)")
        ) from None


def _contract_bundle_digest(
    contract_path: str, env: Optional[str], *, with_policy: bool = True
) -> str:
    """The bundle digest of ``contract_path`` under ``env``: what ``fluid ship --env`` seals as
    the release's ``identity["bundle"]["manifest_digest"]``. Rebuilt with the functions
    ``fluid bundle --format tgz`` uses (the composed contract, its dbt projects, the bundle's
    merkle root), into a scratch directory that is removed.

    With ``with_policy=False``, the digest of the bundle without its compute policy, as a release
    sealed before bundles carried one has it: the policy file is not read.

    Raises:
        ValueError: the contract cannot be bundled.
        ComputePolicyError: a ``ValueError``; with the policy only, when it cannot be packed.
    """
    import tempfile

    from fluid_build import compute_snapshot
    from fluid_build._contract_loader import _normalize_singular_build_key
    from fluid_build.cli import bundle
    from fluid_build.forge.core.bundle import build_bundle_tgz

    path = Path(contract_path)
    log = logging.getLogger("fluid.verify.bundle")
    from fluid_build._contract_loader import _is_bundle_path

    if _is_bundle_path(contract_path):
        # A stage-1 bundle is the sealed bytes themselves: its own MANIFEST digest, verified
        # against its members, is the digest to compare, for the --env it was built for.
        from fluid_build.forge.core.plan_digest import read_bundle_digest

        _bundle_env_matches(contract_path, env)
        try:
            return read_bundle_digest(path) if with_policy else ""
        except Exception as exc:  # noqa: BLE001 - an unreadable bundle is a refusal
            raise ValueError(f"{type(exc).__name__}: {exc}") from None
    try:
        compiled, _overlay = bundle.materialize_contract(path, env, log)
        packed = bundle._dbt_projects(compiled, path)
        if packed is None:
            raise ValueError("its dbt projects cannot be packed")
        policy = None
        if with_policy:
            policy, warnings = compute_snapshot.take(
                _normalize_singular_build_key(compiled), path, env
            )
            for warning in warnings:
                log.warning(warning)
        with tempfile.TemporaryDirectory(prefix="fluid-verify-") as scratch:
            return str(
                build_bundle_tgz(
                    compiled,
                    Path(scratch) / "bundle.tgz",
                    contract_id=bundle.bundle_contract_id(compiled),
                    dbt_projects=packed[0],
                    compute_policy=policy,
                )
            )
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - any load failure is a refusal, not a crash
        raise ValueError(f"{type(exc).__name__}: {exc}") from None


def _release_block(args: argparse.Namespace, contract_id: Any) -> Optional[Dict[str, Any]]:
    """``--release SRC``: the release this run checks, verified before anything else, as the
    ``--out`` report names it. Refused without ``--out`` (nothing would name it) and on a
    managed streaming contract (its report is checkpoint evidence, not a verify report)."""
    source = getattr(args, "release", None)
    if source is None:
        return None
    if not source.strip():
        raise CLIError(2, "verify_release_blank", {"message": "--release needs a release"})
    if not getattr(args, "out", None):
        raise CLIError(
            2,
            "verify_release_without_out",
            {"message": "--release names the release in the --out report: add --out REPORT"},
        )
    from fluid_build.cli import _release_receipt
    from fluid_build.compute_policy import ComputePolicyError

    env = getattr(args, "env", None)
    unusable = None
    try:
        digest = _contract_bundle_digest(args.contract, env)
    except ComputePolicyError as exc:
        # Today's policy cannot be packed. A release sealed with none is still comparable.
        digest = ""
        unusable = (
            "the contract was not compared with the release, because fluid.compute.yaml cannot "
            f"be used for it: {exc}"
        )
    except ValueError as exc:
        raise CLIError(
            2,
            "verify_release_refused",
            {"message": f"the contract cannot be bundled to compare it with the release: {exc}"},
        ) from None
    try:
        block = _release_receipt.report_release_block(
            source,
            str(contract_id),
            environment=env or None,
            contract_digest=digest,
            without_policy=lambda: _contract_bundle_digest(args.contract, env, with_policy=False),
            mismatch=unusable,
        )
    except _release_receipt.ReceiptError as exc:
        raise CLIError(exc.exit_code, "verify_release_refused", {"message": str(exc)}) from None
    # a report on one expose is no check of the release: receipt record fails it
    block["expose"] = getattr(args, "expose_id", None)
    cprint(f"Release: {block['identity_digest']} ({block['environment']})", markup=False)
    if block["contract_digest"] != digest:
        cprint(
            "Release: its bundle carries no compute policy, so the contract was compared "
            "without fluid.compute.yaml.",
            markup=False,
        )
    return block


def assess_drift_severity(
    missing_fields: List,
    extra_fields: List,
    type_mismatches: List,
    mode_mismatches: List,
    region_match: bool,
) -> Dict[str, Any]:
    """
    Assess the severity of detected drift and recommend action.

    Returns severity level, impact assessment, and remediation guidance.
    """
    # Critical: Data loss or system break potential
    if missing_fields or type_mismatches or not region_match:
        actions = []
        if missing_fields:
            actions.append("Review missing fields - queries may fail")
        if type_mismatches:
            actions.append("Type mismatches require table recreation")
        if not region_match:
            actions.append("Region mismatches require resource migration")

        return {
            "level": "CRITICAL",
            "impact": "HIGH",
            "symbol": "🔴",
            "remediation": "MANUAL_INTERVENTION_REQUIRED",
            "reason": "Missing fields, type mismatches, or region mismatch detected",
            "actions": actions,
        }

    # Warning: Non-breaking but should be addressed
    if mode_mismatches:
        return {
            "level": "WARNING",
            "impact": "MEDIUM",
            "symbol": "🟡",
            "remediation": "MANUAL_RECOMMENDED",
            "reason": "Constraint mismatches detected (nullable vs required)",
            "actions": [
                "Mode changes are breaking - requires table recreation or ALTER TABLE",
                "Consider updating contract to match reality if acceptable",
                "Validate no NULL values exist before enforcing REQUIRED",
            ],
        }

    # Info: Informational only
    if extra_fields:
        return {
            "level": "INFO",
            "impact": "LOW",
            "symbol": "🔵",
            "remediation": "AUTO_FIXABLE",
            "reason": "Extra fields found in table (not in contract)",
            "actions": [
                "Extra fields are informational only",
                "Update contract to include if intentional",
                "No immediate action required",
            ],
        }

    # Success: Perfect match
    return {
        "level": "SUCCESS",
        "impact": "NONE",
        "symbol": "🟢",
        "remediation": "NONE",
        "reason": "All checks passed",
        "actions": [],
    }


# BigQuery answers ``get_table`` with legacy names (INTEGER, FLOAT, BOOLEAN,
# RECORD) and accepts the standard ones (INT64, FLOAT64, BOOL, STRUCT) on
# create, so one column has two spellings. Compare on one of them: a BOOL the
# IaC declared came back BOOLEAN and was reported as drift.
_BQ_TYPE_SYNONYMS = {"int64": "integer", "float64": "float", "bool": "boolean", "struct": "record"}


def _bq_canonical_type(bq_type: Any) -> str:
    name = str(bq_type or "").strip().lower()
    return _BQ_TYPE_SYNONYMS.get(name, name)


def _bigquery_binding_location(
    expose_config: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(binding, location)`` of a BigQuery expose, named as the build's load names it.

    ``{{ env.* }}`` is resolved as ``fluid apply`` resolves it
    (``_verify_athena._resolved_binding``), and a location with no project
    takes the environment's (``_bigquery_load.bigquery_load_target``), so
    verify reads the table the build loaded rather than a literal template.
    """
    from fluid_build.build_runners._bigquery_load import bigquery_load_target
    from fluid_build.cli._verify_athena import _resolved_binding

    binding = _resolved_binding(expose_config.get("binding", {}))
    location = dict(binding.get("location", {}) or {})
    load_target = bigquery_load_target(binding, expose_config)
    if load_target is not None and not location.get("project"):
        location["project"] = load_target.get("project") or ""
    return binding, location


def _render_table_rows(metadata: Dict[str, Any]) -> None:
    """The row count line; ``num_rows`` is None when the table reports none
    (the goccy emulator, a table whose metadata has no count) and nothing
    counted it."""
    num_rows = metadata.get("num_rows")
    if isinstance(num_rows, int):
        cprint(f"   📊 Table Rows: {num_rows:,}")
    else:
        cprint("   📊 Table Rows: unknown (the table reports no row count)")
    if metadata.get("row_count_detail"):
        cprint(f"      {metadata['row_count_detail']}", markup=False)


def _bigquery_verify_client(bigquery: Any, project: str) -> Tuple[Any, str]:
    """``(client, project)``: the binding's project, else the client's own.

    A binding with no project (and no ``GOOGLE_PROJECT`` & co.) is read in the
    client's own project, ADC's. A load refuses there
    (``_bigquery_load.no_project_reason``); reading changes nothing. ``Client(project="")`` keeps the empty
    string rather than resolving one, so ``None`` is passed and the project
    read back.
    """
    from fluid_build.build_runners._bigquery_load import bigquery_client

    client = bigquery_client(bigquery, project or None)
    return client, project or str(getattr(client, "project", "") or "")


def _no_bigquery_project(dataset: str, table: str) -> Dict[str, Any]:
    return {
        "status": "error",
        "error": (
            f"No project for {dataset}.{table}: the binding names none, and neither "
            "GOOGLE_PROJECT / GOOGLE_CLOUD_PROJECT nor the credentials supply one"
        ),
        "exists": None,
    }


def _bigquery_not_found(exc: BaseException) -> bool:
    """Whether BigQuery answered that the table is not there (HTTP 404), and nothing else."""
    return getattr(exc, "code", None) == 404 or type(exc).__name__ == "NotFound"


def verify_bigquery_table(
    project: str,
    dataset: str,
    table: str,
    expected_schema: List[Dict[str, Any]],
    expected_region: Optional[str] = None,
    *,
    expose: Optional[Dict[str, Any]] = None,
    contract: Optional[Dict[str, Any]] = None,
    workdir: Optional[Path] = None,
    reference_only: bool = False,
    catalog_session_factory: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Verify BigQuery table with multi-dimensional analysis.

    Dimensions:
      1. Schema Structure (column names, counts)
      2. Data Types (field types)
      3. Constraints (nullable/required modes)
      4. Location (region/location)
      5. Retention, encryption and column restrictions, when ``expose`` declares
         them (``_verify_bigquery_governance.py``)

    With ``expose`` (what ``fluid verify`` passes), two more from one count
    query (``_verify_bigquery``): ``row_count`` held to the build's run
    records, and ``masking`` for each ``policy.privacy.masking`` rule.

    The client is ``_bigquery_load.bigquery_client``'s: ADC, or anonymous
    against ``BIGQUERY_EMULATOR_HOST``.
    """
    try:
        from fluid_build.build_runners._bigquery_load import _bigquery_module

        bigquery = _bigquery_module()
        client, project = _bigquery_verify_client(bigquery, project)
        if not project:
            return _no_bigquery_project(dataset, table)
        table_id = f"{project}.{dataset}.{table}"

        # Check if table exists
        try:
            bq_table = client.get_table(table_id)
        except Exception as exc:  # noqa: BLE001 - the reason is the result
            if _bigquery_not_found(exc):
                return {"status": "error", "error": f"Table not found: {table_id}", "exists": False}
            return {
                "status": "error",
                "error": f"Table {table_id} could not be read: {exc}",
                "exists": None,
            }

        # Check dataset region
        bq_dataset = client.get_dataset(f"{project}.{dataset}")
        region_match = True
        region_message = None

        if expected_region:
            if bq_dataset.location.lower() != expected_region.lower():
                region_match = False
                region_message = f"Expected {expected_region}, found {bq_dataset.location}"

        # Convert BigQuery schema to comparable format
        actual_fields = {}
        for field in bq_table.schema:
            actual_fields[field.name] = {
                "type": _bq_canonical_type(field.field_type),
                "mode": field.mode.lower() if field.mode else "nullable",
            }

        # Convert contract schema to comparable format
        expected_fields = {}
        for field in expected_schema:
            field_name = field.get("name")

            # The field the IaC emitted for this column, so verify checks the
            # table against what apply created: its type, and REPEATED for an
            # array or a map, which BigQuery reports by its element's type. The
            # old local table had no varchar, so a Postgres-sourced contract
            # always "mismatched".
            from fluid_build.iac.providers.gcp import _bq_field

            emitted = _bq_field(field)
            expected_fields[field_name] = {
                "type": _bq_canonical_type(emitted["type"]),
                "mode": str(emitted["mode"]).lower(),
            }

        # Dimension 1: Schema Structure (column names and counts)
        matching_fields = []
        missing_fields = []
        extra_fields = []

        for field_name in expected_fields:
            if field_name in actual_fields:
                matching_fields.append(field_name)
            else:
                missing_fields.append(
                    {"field": field_name, "expected": expected_fields[field_name]}
                )

        for field_name in actual_fields:
            if field_name not in expected_fields:
                extra_fields.append({"field": field_name, "actual": actual_fields[field_name]})

        # Dimension 2: Data Types
        type_mismatches = []
        for field_name in matching_fields:
            expected_props = expected_fields[field_name]
            actual_props = actual_fields[field_name]

            if actual_props["type"] != expected_props["type"]:
                type_mismatches.append(
                    {
                        "field": field_name,
                        "expected": expected_props["type"],
                        "actual": actual_props["type"],
                    }
                )

        # Dimension 3: Constraints (nullable/required)
        mode_mismatches = []
        for field_name in matching_fields:
            expected_props = expected_fields[field_name]
            actual_props = actual_fields[field_name]

            if actual_props["mode"] != expected_props["mode"]:
                mode_mismatches.append(
                    {
                        "field": field_name,
                        "expected": expected_props["mode"],
                        "actual": actual_props["mode"],
                    }
                )

        # Assess severity
        severity = assess_drift_severity(
            missing_fields=missing_fields,
            extra_fields=extra_fields,
            type_mismatches=type_mismatches,
            mode_mismatches=mode_mismatches,
            region_match=region_match,
        )

        # Determine overall status
        has_issues = bool(
            missing_fields or extra_fields or type_mismatches or mode_mismatches or not region_match
        )

        # Retention, encryption and column access, when the expose declares them.
        governance: Dict[str, Dict[str, Any]] = {}
        # #674 runs these only for an expose with a binding; the row count and
        # masking dimensions below (#673) run for every expose.
        if expose is not None and expose.get("binding"):
            from fluid_build.cli import _verify_bigquery_governance as _bq_gov

            governance = _bq_gov.governance_dimensions(
                expose,
                contract=contract or {},
                bq_dataset=bq_dataset,
                bq_table=bq_table,
                project=project,
                session_factory=catalog_session_factory,
            )
            severity = _bq_gov.with_governance_severity(severity, governance)
            has_issues = has_issues or any(d["status"] == "fail" for d in governance.values())

        result: Dict[str, Any] = {
            "status": "mismatch" if has_issues else "match",
            "exists": True,
            "table_id": table_id,
            "severity": severity,
            "dimensions": {
                "structure": {
                    "status": "pass" if not (missing_fields or extra_fields) else "fail",
                    "matching_fields": matching_fields,
                    "missing_fields": missing_fields,
                    "extra_fields": extra_fields,
                    "total_expected": len(expected_fields),
                    "total_actual": len(actual_fields),
                },
                "types": {
                    "status": "pass" if not type_mismatches else "fail",
                    "mismatches": type_mismatches,
                },
                "constraints": {
                    "status": "pass" if not mode_mismatches else "fail",
                    "mismatches": mode_mismatches,
                },
                "location": {
                    "status": "pass" if region_match else "fail",
                    "expected": expected_region,
                    "actual": bq_dataset.location,
                    "message": region_message,
                },
            },
            "metadata": {
                "num_rows": bq_table.num_rows,
                "created": bq_table.created.isoformat() if bq_table.created else None,
                "modified": bq_table.modified.isoformat() if bq_table.modified else None,
            },
        }
        if expose is not None:
            from fluid_build.cli._verify_bigquery import add_data_dimensions

            add_data_dimensions(
                result,
                client=client,
                bigquery=bigquery,
                bq_table=bq_table,
                expose=expose,
                contract=contract or {},
                workdir=workdir or Path.cwd(),
                reference_only=reference_only,
                location=bq_dataset.location,
            )
        if governance:
            result["dimensions"].update(governance)
            unchecked = _bq_gov.governance_errors(governance)
            if unchecked:
                # A declared policy that could not be checked is unproven, not passed.
                result["status"] = "error"
                result["error"] = "; ".join([e for e in (result.get("error"), *unchecked) if e])
        return result

    except Exception as e:
        LOG.error(f"Error verifying table {table}: {e}")
        return {"status": "error", "error": str(e), "exists": None}


def _quote_qualified_snowflake_name(database: str, schema: str, table: str) -> str:
    """
    Build a fully-qualified, quoted Snowflake object name from validated parts.

    Identifier positions in SQL cannot be bound with parameters, so we must
    validate each component before interpolation. `validate_ident` restricts
    inputs to ``[A-Za-z_][A-Za-z0-9_]*``, which eliminates every character
    that could break out of a double-quoted identifier.
    """
    return f'"{validate_ident(database)}"."{validate_ident(schema)}"."{validate_ident(table)}"'


def _fetch_snowflake_columns(
    conn, database: str, schema: str, table: str
) -> Dict[str, Dict[str, Any]]:
    """Return ``{col_name: {type, mode}}`` for the live table, using bind params for values."""
    # `database` is validated by the caller, so interpolating it into the FROM
    # clause is safe. `schema` and `table` flow through as bind parameters.
    rows = conn.execute(
        f"SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE "
        f'FROM "{validate_ident(database)}".INFORMATION_SCHEMA.COLUMNS '
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
        "ORDER BY ORDINAL_POSITION",
        [schema, table],
    )
    if not rows:
        return {}
    return {
        _normalize_snowflake_field_name(str(row[0])): {
            "name": str(row[0]),
            "type": _normalize_snowflake_type(row[1]),
            "mode": "required" if str(row[2]).upper() == "NO" else "nullable",
        }
        for row in rows
    }


def _expected_snowflake_fields(expected_schema: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    # A declared type is compared as the Snowflake type forge writes for it, so a dialect
    # spelling (``int64``, ``uuid``, ``datetime2``) matches the column it made.
    from fluid_build.iac.providers.snowflake import _sf_type

    expected_fields: Dict[str, Dict[str, Any]] = {}
    for field in expected_schema:
        field_name = field.get("name")
        if not field_name:
            continue
        expected_fields[_normalize_snowflake_field_name(str(field_name))] = {
            "name": str(field_name),
            "type": _normalize_snowflake_type(_sf_type(field.get("type", "STRING"))),
            "mode": (
                "required"
                if field.get("required", False) or field.get("nullable") is False
                else "nullable"
            ),
        }
    return expected_fields


def _compare_snowflake_shapes(
    actual: Dict[str, Dict[str, Any]],
    expected: Dict[str, Dict[str, Any]],
) -> Dict[str, List[Any]]:
    matching, missing, extra, type_mismatches, mode_mismatches = [], [], [], [], []
    for name, props in expected.items():
        if name in actual:
            matching.append(props["name"])
        else:
            missing.append(
                {
                    "field": props["name"],
                    "expected": {
                        "type": props["type"],
                        "mode": props["mode"],
                    },
                }
            )
    for name, props in actual.items():
        if name not in expected:
            extra.append(
                {
                    "field": props["name"],
                    "actual": {
                        "type": props["type"],
                        "mode": props["mode"],
                    },
                }
            )
    for name in matching:
        normalized = _normalize_snowflake_field_name(name)
        exp, act = expected[normalized], actual[normalized]
        if act["type"] != exp["type"]:
            type_mismatches.append(
                {"field": exp["name"], "expected": exp["type"], "actual": act["type"]}
            )
        if act["mode"] != exp["mode"]:
            mode_mismatches.append(
                {"field": exp["name"], "expected": exp["mode"], "actual": act["mode"]}
            )
    return {
        "matching": matching,
        "missing": missing,
        "extra": extra,
        "type_mismatches": type_mismatches,
        "mode_mismatches": mode_mismatches,
    }


def verify_snowflake_table(
    *,
    account: str,
    warehouse: str,
    database: str,
    schema: str,
    table: str,
    expected_schema: List[Dict[str, Any]],
    user: Optional[str] = None,
    role: Optional[str] = None,
    authenticator: Optional[str] = None,
    password: Optional[str] = None,
    private_key_path: Optional[str] = None,
    private_key_passphrase: Optional[str] = None,
    oauth_token: Optional[str] = None,
    pin_to_project: bool = False,
    expose: Optional[Dict[str, Any]] = None,
    contract: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Verify a Snowflake table's shape and constraints, and, given its ``expose`` and
    ``contract``, the grants, masking and row access policies and tags the contract declares
    for it (``_verify_snowflake_governance.py``).

    ``pin_to_project`` is set when ``account`` is one the contract named and the
    operator did not choose: a credential not passed in is then read from the
    environment and the project's files only (``resolve_snowflake_settings``).

    All SQL identifiers are validated via ``validate_ident`` before any
    statement is issued, so a malicious database/schema/table value (for
    example from an expanded ``{{ env.VAR }}`` template) is rejected before
    it reaches Snowflake.
    """
    # Validate identifiers up front so an injection attempt fails fast,
    # before we open a connection or spend a warehouse credit.
    try:
        qualified = _quote_qualified_snowflake_name(database, schema, table)
    except ValueError as exc:
        LOG.error("Rejected invalid Snowflake identifier for verify: %s", exc)
        return {"status": "error", "error": str(exc), "exists": None}

    try:
        from fluid_build.cli import _verify_snowflake_governance as _sf_gov
        from fluid_build.cli import _verify_snowflake_platform as _sf_platform
        from fluid_build.providers.snowflake.connection import SnowflakeConnection
        from fluid_build.providers.snowflake.util.config import get_connection_params

        params = get_connection_params(
            account=account,
            warehouse=warehouse,
            database=database,
            schema=schema,
            user=user,
            role=role,
            authenticator=authenticator,
            password=password,
            private_key_path=private_key_path,
            private_key_passphrase=private_key_passphrase,
            oauth_token=oauth_token,
            pin_to_project=pin_to_project,
        )

        with SnowflakeConnection(**params) as conn:
            actual_fields = _fetch_snowflake_columns(conn, database, schema, table)
            if not actual_fields:
                return {
                    "status": "error",
                    "error": f"Table not found: {qualified} (Snowflake says the same of a "
                    "table the role has no privilege on)",
                    "exists": False,
                }

            expected_fields = _expected_snowflake_fields(expected_schema)
            diff = _compare_snowflake_shapes(actual_fields, expected_fields)

            count_rows = conn.execute(f"SELECT COUNT(*) FROM {qualified}")
            num_rows = count_rows[0][0] if count_rows else 0

            # Grants, masking and row access policies and tags, when the expose declares them.
            governance = _sf_gov.for_expose(conn.execute, expose, contract, database, qualified)
            # Whether an Iceberg expose is an Iceberg table, on the volume the contract names.
            platform = _sf_platform.for_expose(
                conn.execute, expose, contract, database, schema, table
            )

        missing_fields = diff["missing"]
        extra_fields = diff["extra"]
        type_mismatches = diff["type_mismatches"]
        mode_mismatches = diff["mode_mismatches"]
        severity = assess_drift_severity(
            missing_fields=missing_fields,
            extra_fields=extra_fields,
            type_mismatches=type_mismatches,
            mode_mismatches=mode_mismatches,
            region_match=True,
        )
        has_issues = bool(missing_fields or extra_fields or type_mismatches or mode_mismatches)

        result: Dict[str, Any] = {
            "status": "mismatch" if has_issues else "match",
            "exists": True,
            "table_id": qualified,
            "severity": severity,
            "dimensions": {
                "structure": {
                    "status": "pass" if not (missing_fields or extra_fields) else "fail",
                    "matching_fields": diff["matching"],
                    "missing_fields": missing_fields,
                    "extra_fields": extra_fields,
                    "total_expected": len(expected_fields),
                    "total_actual": len(actual_fields),
                },
                "types": {
                    "status": "pass" if not type_mismatches else "fail",
                    "mismatches": type_mismatches,
                },
                "constraints": {
                    "status": "pass" if not mode_mismatches else "fail",
                    "mismatches": mode_mismatches,
                },
                "location": {
                    "status": "pass",
                    "expected": f"{database}.{schema}",
                    "actual": f"{database}.{schema}",
                    "message": None,
                },
            },
            "metadata": {
                "num_rows": num_rows,
                "created": None,
                "modified": None,
            },
        }
        _sf_gov.merge_into(result, governance)
        _sf_platform.merge_into(result, platform)
        return result
    except Exception as exc:
        LOG.error("Error verifying Snowflake table %s.%s.%s: %s", database, schema, table, exc)
        return {"status": "error", "error": str(exc), "exists": None}


def _connect_object(uri: str, region: Any) -> Any:
    """A DuckDB connection that may read ``uri`` and nothing else, set up as the landing is.

    The extensions and the credential secret (the ambient AWS chain, and an
    ``AWS_ENDPOINT_URL[_S3]`` override for an S3-compatible store) come from
    :func:`fluid_build.build_runners.duckdb.runner.attach_object_store`, the helper the
    landing uses, scoped to the prefix the object sits in.
    """
    from fluid_build.build_runners.duckdb.runner import attach_object_store
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect
    from fluid_build.providers._object_store_policy import check_object_store_location
    from fluid_build.util.location_scheme import lower_scheme

    # DuckDB matches the scheme in lower case only: ``S3://`` is a file pattern to it.
    uri = lower_scheme(uri)
    # The contract names the bucket and the operator's credentials open it: refuse one the
    # operator's allow list does not hold before a connection, an extension or a secret exists.
    check_object_store_location(uri)
    allow = DuckDBAllowlist.none().with_locations(uri)
    # The credential covers the object's own prefix, not the whole bucket: what the sandbox
    # grants is the directory the object (or the glob) sits in. A DuckDB secret's SCOPE is a path
    # prefix (duckdb.org, configuration/secrets_manager).
    bucket = uri.split("://", 1)[1].split("/", 1)[0]
    scope = allow.remote_prefixes[0].rstrip("/") if allow.remote_prefixes else f"s3://{bucket}"
    return secure_duckdb_connect(
        allow=allow,
        before_lock=lambda con: attach_object_store(
            con, uri, region=str(region) if region else None, scope=scope
        ),
    )


def _object_error_text(exc: BaseException, declared: str = "") -> str:
    """What a failed read of the object ``declared`` says, without a credential or the store's
    endpoint."""
    import os

    from fluid_build.observability.secret_redactor import redact_secret_text

    # Before the text is cut below: a password that is cut in two is found by no rule.
    text = " ".join(_without_login(str(exc), declared).split())
    for var in ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL"):
        endpoint = os.environ.get(var, "").strip()
        if endpoint:
            text = text.replace(endpoint, "<endpoint>")
    # As every printed text: a short registered value is not blanked out of ordinary words.
    text = redact_secret_text(text, short_values=False)
    return f"{type(exc).__name__}: {text[:300]}"


def _without_login(text: str, declared: str) -> str:
    """``text`` with the password of the path ``declared`` masked, when that is a URL with one,
    wherever the text holds its ``user:password@``.

    The segment goes whole, never the bare password, so a short one cannot blank other words of
    the text. It is looked for as declared and as ``Path`` folds it.
    """
    from fluid_build.providers._export_safety import declared_login

    login = declared_login(declared)
    if login is None:
        return text
    masked = f"{login.split(':', 1)[0]}:{REDACTED}@"
    for written in dict.fromkeys((login, str(Path(login)))):
        text = text.replace(f"{written}@", masked)
    return text


def _shown_location(declared: str) -> str:
    """A declared location that is a URL, as a message names it: with no credential in it."""
    return mask_emitted(_without_login(declared, declared))


def _read_error_text(shown: str, text: str, file_path: Path, declared: str) -> str:
    """The message for a failed read of a local file, with a URL password in the path masked.

    A path declared as a URL is read by ``Path`` folded (``scheme:/user:password@host``), which no
    mask reads as a URL, and the reader quotes it so: the declared spelling takes its place, and
    wherever the text holds it, it reads as the masked path does. The declared ``user:password@``
    segment is masked wherever else the text holds it (:func:`_without_login`). The rest of the
    reader's text, and any path that is not a URL, is left as it is.
    """
    if "://" not in declared:
        return f"DuckDB could not read {shown}: {text}"
    from fluid_build.util.masked_values import mask_printed

    masked = mask_printed(shown)
    folded = str(file_path)
    if folded != declared:
        text = text.replace(folded, declared)
    text = _without_login(text.replace(declared, masked), declared)
    return f"DuckDB could not read {masked}: {text}"


def _unpublished_table(
    expose_config: Dict[str, Any], anchor_dir: Optional[Path], *, needs_build: bool = False
) -> Optional[Dict[str, Any]]:
    """The failure of an Iceberg expose whose landed file the contract may not declare, or is
    not what the table holds (its last publish failed, or sent another file, or none is
    recorded), else ``None``.

    ``needs_build``: a build runner lands the file, so only a build mode publishes it."""
    from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

    if not asks_local_provider_for_iceberg(expose_config.get("binding")):
        return None
    from fluid_build.providers.local.iceberg_publish import landing_file, publish_state
    from fluid_build.util.binding_paths import resolve_binding_path

    source = str(resolve_binding_path(landing_file(expose_config), anchor_dir))
    from fluid_build.providers._duckdb_sandbox import declared_output

    file, refused = declared_output(source, within=_declaration_roots(anchor_dir))
    if file is None:
        shown = _shown_location(source) if "://" in source else source
        return {"status": "error", "error": _without_login(refused or "", source), "path": shown}
    if not Path(file).is_file():
        return None  # the file check says it is missing
    state = publish_state(expose_config, anchor_dir or Path.cwd(), file)
    if state is None:
        return None
    return {
        "status": "error",
        "error": (
            f"{state[1]}. Run fluid apply{' --mode amend-and-build' if needs_build else ''}, "
            "then verify again."
        ),
        # Not published yet, against a publish that failed or that cannot be told.
        "exists": False if state[0] == "no_record" else None,
    }


def _is_local_iceberg(expose_config: Dict[str, Any]) -> bool:
    from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

    return bool(asks_local_provider_for_iceberg(expose_config.get("binding")))


def _local_iceberg_table(expose_config: Dict[str, Any]) -> str:
    """``namespace.table`` as the local Iceberg publish names it, else ``no table``."""
    from fluid_build.providers.local.iceberg_publish import published_table_label

    return published_table_label(expose_config)


def _unpublishable_reason(contract: Dict[str, Any], expose_config: Dict[str, Any]) -> str:
    """Why a local Iceberg expose this provider writes cannot be published, else ``""``."""
    from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

    if not asks_local_provider_for_iceberg(expose_config.get("binding")):
        return ""
    from fluid_build.providers.local.iceberg_publish import local_refusal
    from fluid_build.providers.local.planner import local_iceberg_exposes, runner_landing_refusals

    if not any(expose_config is e for _, e in local_iceberg_exposes(contract)):
        return ""
    refusal = local_refusal(expose_config)
    if refusal:
        return f"{refusal[0]} {refusal[1]}"
    for _position, expose, _build, (why, fix) in runner_landing_refusals(contract):
        if expose is expose_config:
            return f"{why} {fix}"
    return ""


def _no_verifier(
    contract: Dict[str, Any], expose_config: Dict[str, Any], expose_name: str, format_type: str
) -> Dict[str, Any]:
    """The skipped result for an expose forge has no verifier for: a local Iceberg table another
    engine writes (a Spark build, through its catalog) says why, any other names its format."""
    from fluid_build.providers.local.planner import local_iceberg_written_elsewhere

    why = local_iceberg_written_elsewhere(contract, expose_config)
    return {
        "status": "unsupported",
        "error": (
            f"Not checked: {expose_name} is {why}" if why else f"Unsupported format: {format_type}"
        ),
    }


def _landed_by_a_runner(contract: Dict[str, Any], expose_config: Dict[str, Any]) -> bool:
    """Whether a build runner lands the file of this local Iceberg expose, so that it is
    published by a build mode of ``fluid apply`` and not by the default one."""
    from fluid_build.providers.local.planner import runner_landed_exposes

    return any(
        expose_config is expose
        for build in contract.get("builds") or []
        if isinstance(build, dict)
        for expose in runner_landed_exposes(contract, build)
    )


def _published_locally(contract: Dict[str, Any], expose_config: Dict[str, Any]) -> bool:
    """Whether the local engine lands this Iceberg expose and publishes it, so that the
    landed file is what there is to check here. One it cannot publish stays unchecked:
    a file left at its path says nothing about the table."""
    from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

    if not asks_local_provider_for_iceberg(expose_config.get("binding")):
        return False
    from fluid_build.providers.local.iceberg_publish import local_refusal
    from fluid_build.providers.local.planner import local_iceberg_exposes

    written = any(expose_config is e for _, e in local_iceberg_exposes(contract))
    return written and local_refusal(expose_config) is None


def _verify_local_file(
    expose_name: str,
    expose_config: Dict[str, Any],
    format_type: str,
    anchor_dir: Optional[Path] = None,
    product_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify a local CSV or Parquet output file using DuckDB.

    Bug A4-1 fix: the format dispatch ``else`` branch previously returned an
    error for every format that is not BigQuery or Snowflake.  This function
    mirrors the BigQuery/Snowflake approach: confirm the file exists and is
    readable, report row count and column names, and surface basic checks.

    A relative ``location.path`` is resolved against ``anchor_dir``, the
    directory of the SOURCE contract (``fluid_build.util.binding_paths``), the
    same rule the build runner and the local provider write with. It used to
    be resolved against the working directory, so ``fluid verify`` run from
    the repo root reported "Output file not found" for a file the build had
    just written next to the contract. ``anchor_dir=None`` keeps the
    working-directory semantics.

    The result carries ``kind: "local_file"`` and a ``severity`` block. Any
    ``schema_structure`` mismatch is CRITICAL: the file IS the product, so a
    declared column absent from it (or a column the contract does not
    declare) is a broken output, the rule dbt applies to an enforced model
    contract. That is what lets ``--strict`` fail on the one-column
    placeholder an ``amend`` apply lands, which it used to downgrade.
    """
    binding = expose_config.get("binding") or {}
    loc = binding.get("location") or expose_config.get("location") or {}
    file_path_str, iceberg = _declared_output_path(expose_config, anchor_dir)

    if not file_path_str:
        return {
            "status": "error",
            "error": (
                f"local/csv/parquet expose '{expose_name}' has no location.path declared; "
                "cannot verify"
            ),
            "exists": None,
        }

    from fluid_build.providers.local.local import _is_s3_uri

    # An ``s3://`` location is an object, not a file on this machine: ``Path`` would fold
    # ``s3://`` into ``s3:/`` and the existence check would look for it on disk. It is
    # read through DuckDB with the object-store set-up the landing uses.
    remote = isinstance(file_path_str, str) and _is_s3_uri(file_path_str)
    file_path = Path(file_path_str)
    # As declared, for an object and for any other URL: ``Path`` folds ``://`` into ``:/``,
    # which no mask reads as a URL, so a password in it would print.
    is_url = remote or "://" in file_path_str
    shown = _shown_location(file_path_str) if is_url else str(file_path)
    within = [] if remote else _declaration_roots(anchor_dir)
    # The path the roots were asked about, and the only one that is opened.
    opened, problem = file_path, None
    if not remote:
        opened, problem = _checked_output(file_path_str, shown, within)
    if problem is not None:
        error = _without_login(problem["error"], file_path_str)
        return {**problem, "error": error, "path": shown}

    # Determine actual format from the file extension when the declared
    # format_type is ambiguous ("local" or "").
    suffix = file_path.suffix.lower()
    if suffix in {".parquet", ".pq"} or format_type in {"parquet", "pq"}:
        actual_fmt = "parquet"
    else:
        actual_fmt = "csv"

    try:
        row_count, actual_columns, masking = _read_output(
            file_path_str if remote else opened,
            remote=remote,
            actual_fmt=actual_fmt,
            region=loc.get("region"),
            expose_config=expose_config,
            within=within,
            compression=_compression_of(file_path, opened),
        )
    except Exception as exc:
        return {
            "status": "error",
            "error": (
                f"DuckDB could not read {shown}: " + _object_error_text(exc, file_path_str)
                if remote
                else _read_error_text(
                    shown, str(exc).replace(str(opened), str(file_path)), file_path, file_path_str
                )
            ),
            # An object read that failed does not say whether the object exists.
            "exists": None if remote else True,
            "path": shown,
        }

    dimensions: Dict[str, Any] = {
        "schema_structure": _local_structure_dimension(expose_config, actual_columns)
    }
    if not remote:
        masking = _masking_with_run_record(
            masking,
            product_id,
            str(expose_config.get("exposeId") or expose_name),
            opened,
            anchor_dir,
        )
    if masking is not None:
        dimensions["masking"] = masking

    overall_status = (
        "match"
        if all(d.get("status") in ("match", "skip") for d in dimensions.values())
        else "mismatch"
    )

    note = (
        {
            "note": "an Iceberg expose: this is the Parquet file published into the table, "
            "and the Iceberg table itself is not read"
        }
        if iceberg
        else {}
    )
    return {
        **note,
        "kind": "local_file",
        "status": overall_status,
        "exists": True,
        "format": actual_fmt,
        "path": shown,
        "row_count": row_count,
        "actual_columns": actual_columns,
        "dimensions": dimensions,
        "severity": _local_file_severity(dimensions["schema_structure"], masking),
    }


def _declared_output_path(
    expose_config: Dict[str, Any], anchor_dir: Optional[Path]
) -> Tuple[Any, bool]:
    """``(path, is_local_iceberg)``: the file a local expose's binding names, anchored at the
    contract's directory; for a local Iceberg expose, the Parquet file its publish sent."""
    from fluid_build.util.binding_paths import (
        asks_local_provider_for_iceberg,
        local_provider_landing,
        resolve_binding_path,
    )

    binding = expose_config.get("binding") or {}
    loc = binding.get("location") or expose_config.get("location") or {}
    path = loc.get("path") or expose_config.get("path") or ""
    iceberg = asks_local_provider_for_iceberg(binding)
    if iceberg and not path:
        from fluid_build.providers.local.iceberg_publish import landing_file

        path = landing_file(expose_config)
    path = resolve_binding_path(path, anchor_dir)
    if iceberg and path:
        path = local_provider_landing(path, binding.get("format"))[0]
    return path, bool(iceberg)


def _masking_with_run_record(
    masking: Optional[Dict[str, Any]],
    product_id: Optional[str],
    expose_id: str,
    file_path: Path,
    anchor_dir: Optional[Path],
) -> Optional[Dict[str, Any]]:
    """The masking dimension of a local file with each scale, shift or permute that the run record
    of the landing vouches for marked as applied: they leave nothing to see in the data, so the
    record counts when it holds this file's digest (``_verify_masking.apply_run_record``)."""
    if masking is None:
        return None
    from fluid_build.cli._verify_masking import LandedFile, apply_run_record

    workdir = anchor_dir if anchor_dir is not None else Path.cwd()
    untrusted: List[Tuple[str, bool]] = []
    applied = apply_run_record(
        masking, LandedFile(product_id, expose_id, file_path, workdir), untrusted
    )
    if untrusted:
        _note_untrusted_run_record(untrusted)
    return applied


#: Whether this verify run has said that a run record was found and not used (once per run):
#: a list made by :func:`run`, holding ``True`` once said. Two runs in one process each get their
#: own, and a call made outside a run gets one that lasts for its context.
_UNTRUSTED_RECORD_NOTED: contextvars.ContextVar[Optional[List[bool]]] = contextvars.ContextVar(
    "fluid_verify_untrusted_record_noted", default=None
)


def _note_untrusted_run_record(found: List[Tuple[str, bool]]) -> None:
    """Say once per verify run that a run record was found and is not used as evidence.

    ``found`` is ``(file name, carries a check)`` of each such record. One that carries no check
    (an older release's, or one written where no key could be kept) is said to carry none; one
    whose check does not hold is said to be one this machine did not write. Only a file name is
    named, and only when it is a plain one: it comes from a folder the operator may not have
    made, so no path, no digest and nothing else of the record.
    """
    state = _UNTRUSTED_RECORD_NOTED.get()
    if state is None:
        state = []
        _UNTRUSTED_RECORD_NOTED.set(state)
    if state:
        return
    state.append(True)
    checked = [name for name, has_check in found if has_check]
    name = (checked or [n for n, _ in found])[0]
    from fluid_build.build_runners._state import shown_record_name

    shown = shown_record_name(name)
    if checked:
        warning(
            f"A run record{shown} was found that this machine did not write; it is not used as "
            "evidence that a masking rule was applied."
        )
    else:
        warning(
            f"A run record{shown} was found that carries no check from this machine; it is not "
            "used as evidence that a masking rule was applied. Apply again on this machine to "
            "write one."
        )


def _declaration_roots(anchor_dir: Optional[Path]) -> List[Any]:
    """Where the contract may declare a local output: where the local provider writes it.

    The contract's directory and workspace (:func:`declaration_roots`), the working
    directory standing in for the directory when the contract has none.
    """
    from fluid_build.providers._duckdb_sandbox import declaration_roots

    return declaration_roots(anchor_dir if anchor_dir is not None else Path.cwd())


def _checked_output(
    declared: str, shown: str, within: Sequence[Any]
) -> Tuple[Path, Optional[Dict[str, Any]]]:
    """``(file, problem)``: the file to open for a declared output, and the error result when it
    may not be read or is not a file.

    The roots are asked first, before anything asks the file system about the file: one the
    contract may not declare is neither opened nor reported as present or absent. ``file`` is
    the path they were asked about, so a spelling that leads elsewhere is not opened.
    """
    from fluid_build.providers._duckdb_sandbox import declared_output

    file, refused = declared_output(declared, within=within)
    if file is None:
        return Path(declared), {"status": "error", "error": refused}
    return Path(file), _output_file_problem(Path(file), shown)


def _output_file_problem(file_path: Path, shown: str) -> Optional[Dict[str, Any]]:
    """The error result for an output that is not a readable regular file, else ``None``.

    ``shown`` is the path as the messages name it."""
    if not file_path.exists():
        return {
            "status": "error",
            "error": f"Output file not found: {shown}",
            "exists": False,
        }
    if not file_path.is_file():
        return {
            "status": "error",
            "error": f"Path exists but is not a regular file: {shown}",
            "exists": True,
        }
    return None


def _compression_of(declared: Path, opened: Path) -> str:
    """The compression the declared name of a CSV file says, or ``""`` when the name of the
    opened file says the same: a link and the file it leads to can end differently, and DuckDB
    goes by the name it opens."""
    by_suffix = {".gz": "gzip", ".zst": "zstd"}
    said = by_suffix.get(declared.suffix.lower(), "none")
    return "" if said == by_suffix.get(opened.suffix.lower(), "none") else said


def _read_output(
    target: Any,
    *,
    remote: bool,
    actual_fmt: str,
    region: Any,
    expose_config: Dict[str, Any],
    within: Sequence[Any] = (),
    compression: str = "",
) -> Tuple[int, List[str], Optional[Dict[str, Any]]]:
    """``(row count, column names, masking dimension)`` of the output, read with DuckDB.

    ``target`` is the ``s3://`` URI as written when ``remote``, else the file's path, which
    is granted only inside ``within`` (:func:`_declaration_roots`) and the operator's directories.
    ``compression`` is a CSV file's, when its name does not say it (:func:`_compression_of`).
    """
    from fluid_build.providers._duckdb_compat import one_row
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    # The masking check below runs SQL built from the contract: it reads
    # the one file being verified and nothing else.
    if remote:
        con = _connect_object(target, region)
    else:
        con = secure_duckdb_connect(
            allow=DuckDBAllowlist.none().with_one_file(target, within=within)
        )
    try:
        # A SQL string literal, not Python ``repr``: the path now carries the
        # contract's directory, and ``repr`` switches to double quotes (a
        # DuckDB identifier) or backslash escapes (literal in DuckDB) the
        # moment a directory name holds a quote.
        literal = quote_ansi_string_literal(target if remote else target.as_posix())
        if actual_fmt == "parquet":
            reader, options = "read_parquet", ""
        else:
            reader = "read_csv_auto"
            options = f", compression = '{compression}'" if compression else ""
        relation_sql = f"SELECT * FROM {reader}({literal}{options})"
        rel = con.sql(relation_sql)

        row_count = one_row(rel.aggregate("count(*)"))[0]
        actual_columns = [col for col in rel.columns]
        # Did the columns policy.privacy.masking names land treated? Counts
        # only: a value that fails the check is cleartext and stays out of
        # the report.
        from fluid_build.cli._verify_masking import local_dimension

        masking = local_dimension(con, relation_sql, actual_columns, expose_config)
    finally:
        con.close()
    return row_count, actual_columns, masking


def _local_structure_dimension(
    expose_config: Dict[str, Any], actual_columns: List[str]
) -> Dict[str, Any]:
    """The ``schema_structure`` dimension: the declared column names against the file's.

    Compared against the declared schema (best-effort: we report drift but do not hard-fail
    the verify run; schema drift detection mirrors what the BigQuery verifier does for
    column name / count checks).
    """
    contract_block = expose_config.get("contract") or {}
    raw_schema = contract_block.get("schema") or expose_config.get("schema") or []
    if isinstance(raw_schema, dict):
        expected_fields = raw_schema.get("fields", [])
    else:
        expected_fields = raw_schema

    expected_names = [f["name"] for f in expected_fields if isinstance(f, dict) and "name" in f]
    if not expected_names:
        return {
            "status": "match",
            "note": "no expected schema declared; structure not checked",
            "actual_count": len(actual_columns),
        }
    actual_set = set(n.lower() for n in actual_columns)
    missing = [n for n in expected_names if n.lower() not in actual_set]
    extra = [n for n in actual_columns if n.lower() not in {e.lower() for e in expected_names}]
    return {
        "status": "match" if not missing and not extra else "mismatch",
        "expected_count": len(expected_names),
        "actual_count": len(actual_columns),
        "missing_fields": missing,
        "extra_fields": extra,
        "column_count_match": len(actual_columns) == len(expected_names),
    }


def _local_file_severity(
    structure: Dict[str, Any], masking: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Severity for a local file's ``schema_structure`` and ``masking`` dimensions.

    CRITICAL for any mismatch (see :func:`_verify_local_file`), SUCCESS
    otherwise. Same keys as :func:`assess_drift_severity`, so the summary
    and the ``--strict`` exit code treat it like every other verifier.
    """
    from fluid_build.cli._verify_masking import note_unchecked, severity_problem

    masking_problem = severity_problem(masking)
    if structure.get("status") != "mismatch" and masking_problem is None:
        return note_unchecked(assess_drift_severity([], [], [], [], True), masking)
    missing = list(structure.get("missing_fields") or [])
    extra = list(structure.get("extra_fields") or [])
    reasons = []
    actions = []
    if masking_problem is not None:
        reasons.append(masking_problem[0])
        actions.append(masking_problem[1])
    if missing:
        reasons.append(f"declared column(s) missing from the file: {', '.join(missing)}")
        actions.append("Rebuild the output: the file does not carry the declared schema")
    if extra:
        reasons.append(f"column(s) in the file the contract does not declare: {', '.join(extra)}")
        actions.append("Declare the extra columns in the contract, or drop them from the build")
    return {
        "level": "CRITICAL",
        "impact": "HIGH",
        "symbol": "🔴",
        "remediation": "MANUAL_INTERVENTION_REQUIRED",
        "reason": "; ".join(reasons) or "schema structure mismatch",
        "actions": actions,
    }


def _count_verify_result(
    expose_name: str,
    status: str,
    severity: Dict[str, Any],
    downgraded_drift: List[str],
) -> Tuple[int, int, int]:
    """``(match, mismatch, critical)`` increments for one verified expose.

    ``critical`` only ticks when the per-expose severity is CRITICAL (missing
    fields, type mismatches, region drift, a local file whose columns do not
    match the contract). WARNING / INFO drift still counts as a mismatch so
    the summary stays accurate, and is appended to ``downgraded_drift`` for
    the ``--strict`` downgrade message; ``--strict`` consults the critical
    counter.
    """
    if status == "match":
        return (1, 0, 0)
    if severity.get("level") == "CRITICAL":
        return (0, 1, 1)
    downgraded_drift.append(
        f"{expose_name}: {severity.get('reason', 'drift detected')} "
        f"[{severity.get('level', 'UNKNOWN')}]"
    )
    return (0, 1, 0)


def _masking_not_checkable(result: Dict[str, Any]) -> bool:
    """Whether the only masking rules of a verified expose are ones the data cannot show."""
    masking = (result.get("dimensions") or {}).get("masking")
    return isinstance(masking, dict) and masking.get("status") == "skip"


def _masking_unchecked_rules(expose_name: str, result: Dict[str, Any]) -> List[str]:
    """``expose.column (strategy)`` for each masking rule the data cannot show.

    A ``scale`` or ``shift`` keeps the column's type and leaves no value shape, so a file that
    was never masked reads like a masked one; the dimension reports such a rule as ``info``.
    A ``permute`` column that passes its level check is the same: a file that was never masked
    holds only declared levels too.
    """
    masking = (result.get("dimensions") or {}).get("masking")
    if not isinstance(masking, dict):
        return []
    return [
        f"{expose_name}.{entry.get('column')} ({entry.get('strategy')})"
        for entry in masking.get("columns") or []
        if isinstance(entry, dict)
        and not entry.get("evidence")
        and (
            entry.get("status") == "info"
            or (entry.get("strategy") == "permute" and entry.get("status") == "pass")
        )
    ]


def _local_masking_not_read(expose_name: str, expose: Mapping[str, Any]) -> List[str]:
    """``expose.column`` for each column a local expose declares masking on, for one verify has no
    reader for: nothing says whether its values are treated."""
    from fluid_build.iac.masking_gate import declared_masking_columns
    from fluid_build.providers.local.planner import _binding_is_local

    if not _binding_is_local(expose):
        return []
    return [f"{expose_name}.{column}" for column in declared_masking_columns(expose) or []]


def _render_local_file_result(result: Dict[str, Any], show_diffs: bool) -> None:
    """Console view of a :func:`_verify_local_file` result.

    Local files carry one checked dimension (``schema_structure``) plus a row
    count. The warehouse view below reads ``metadata.num_rows`` and the
    ``structure`` / ``types`` / ``constraints`` / ``location`` dimensions,
    none of which a local result has, so it printed "Table Rows: 0" and three
    FAIL lines for a file whose JSON report said match.
    """
    severity = result.get("severity") or {}
    structure = (result.get("dimensions") or {}).get("schema_structure") or {}
    cprint(
        f"\n   {severity.get('symbol', '⚪')} Severity: {severity.get('level', 'UNKNOWN')} "
        f"(Impact: {severity.get('impact', 'UNKNOWN')})"
    )
    cprint(f"   📁 File: {result.get('path', '?')} ({result.get('format', '?')})")
    cprint(f"   📊 Rows: {int(result.get('row_count') or 0):,}")
    if result.get("note"):
        cprint(f"   ℹ️  {result['note']}", markup=False)

    cprint("\n   🔍 Dimension 1: Schema Structure")
    actual_count = structure.get("actual_count", 0)
    if "expected_count" not in structure:
        cprint(
            f"      ⚪ NOT CHECKED - {structure.get('note', 'no expected schema declared')} "
            f"({actual_count} column(s) in the file)"
        )
    elif structure.get("status") == "match":
        cprint(f"      ✅ PASS - All {structure['expected_count']} declared columns present")
        if show_diffs:
            cprint(f"         Columns: {', '.join(result.get('actual_columns') or [])}")
    else:
        missing = structure.get("missing_fields") or []
        extra = structure.get("extra_fields") or []
        expected = structure.get("expected_count", 0)
        cprint("      ❌ FAIL - Schema structure mismatch")
        cprint(f"         ✅ Matching: {expected - len(missing)}/{expected}")
        if missing:
            cprint(f"         ❌ Missing in file: {', '.join(missing)}")
        if extra:
            cprint(f"         ⚠️  Not declared in the contract: {', '.join(extra)}")
    masking = (result.get("dimensions") or {}).get("masking")
    if masking is not None:
        _render_masking_dimension(masking, "match", "\n   🔍 Dimension 2: Masking")
    from fluid_build.providers.local.local import _is_s3_uri

    cprint(
        "\n   ⚪ Data types, constraints: not checked (column names, row count and "
        "masked-value shapes of the object read through the store only)"
        if _is_s3_uri(str(result.get("path") or ""))
        else "\n   ⚪ Data types, constraints, location: not checked for local files "
        "(column names, row count and masked-value shapes only)"
    )
    cprint(f"\n   💡 Remediation: {severity.get('remediation', 'UNKNOWN')}")
    cprint(f"      {severity.get('reason', '')}")
    if show_diffs and severity.get("actions"):
        for action in severity["actions"]:
            # Plain text: an action can quote contract text (a dbt model name).
            cprint(f"      • {action}", markup=False)


def _render_constraints_hint(constraints: Dict[str, Any]) -> None:
    """The fix a dbt-written Databricks table's constraints finding carries
    (``_verify_databricks._dbt_not_null_hint``), as plain text: it quotes contract text."""
    if not constraints.get("hint"):
        return
    cprint(f"         Fix: {constraints['hint']}:", markup=False)
    for line in str(constraints.get("dbt_model_yaml") or "").splitlines():
        cprint(f"           {line}", markup=False)


def _render_masking_dimension(masking: Dict[str, Any], ok: str, heading: str) -> None:
    """Console view of the masking dimension (``_verify_masking``): counts, never values."""
    cprint(heading)
    if masking.get("status") == "skip":
        cprint(f"      ⚪ {masking.get('message', 'not checkable from the data')}", markup=False)
        return
    if masking.get("status") == ok:
        cprint(f"      ✅ PASS - {masking.get('message', '')}", markup=False)
        # A rule the data cannot show (scale, shift) is in the report as "info": say so for
        # each one, as the report does, so a pass never reads as covering it.
        for entry in masking.get("columns") or []:
            if entry.get("status") == "info":
                cprint(
                    f"         ⚪ {entry.get('column')} ({entry.get('strategy')}): "
                    f"{entry.get('message', '')}",
                    markup=False,
                )
        return
    cprint("      ❌ FAIL - masked column(s) did not land treated")
    columns = masking.get("columns") or []
    if not columns:
        cprint(f"         {masking.get('message', '')}", markup=False)
    for entry in columns:
        icon = {"pass": "✅", "info": "⚪"}.get(entry.get("status"), "❌")
        cprint(
            f"         {icon} {entry.get('column')} ({entry.get('strategy')}): "
            f"{entry.get('message', '')}",
            markup=False,
        )


#: Dimensions that list findings (``_verify_databricks``), and their headings.
_FINDINGS_DIMENSIONS = (
    ("catalog_access", "\n   🔍 Catalog access (USE CATALOG)"),
    ("residency", "\n   🔍 Residency (workspace region)"),
    ("governance_tags", "\n   🔍 Governance tags (Unity Catalog)"),
    ("row_filter_masks", "\n   🔍 Row filter and column masks (Unity Catalog)"),
    ("retention", "\n   🔍 Retention (Delta history)"),
    ("jobs", "\n   🔍 Jobs"),
    ("owner_alerts", "\n   🔍 Owner breach alerts (Databricks SQL alerts)"),
    ("contract_record", "\n   🔍 Recorded contract (Glue table parameter)"),
    ("freshness", "\n   🔍 Freshness (Iceberg snapshots)"),
    ("partition_folders", "\n   🔍 Partition folders"),
    ("grants", "\n   🔍 Grants (Snowflake accessPolicy)"),
    ("masking_policies", "\n   🔍 Masking policies (Snowflake columnRestrictions)"),
    ("row_access_policy", "\n   🔍 Row access policy (Snowflake rowFilters)"),
    ("tags", "\n   🔍 Attribution tags (Snowflake)"),
    ("covered_roles", "\n   🔍 Roles the masks and row filters cover (Snowflake session)"),
    ("data_metric_functions", "\n   🔍 Data metric functions (Snowflake quality rules)"),
    ("time_travel", "\n   🔍 Time Travel retention (Snowflake)"),
    ("semantic_view", "\n   🔍 Semantic view (Snowflake semantics)"),
    ("storage_lifecycle", "\n   🔍 Storage lifecycle policy (Snowflake)"),
)


def _render_findings_dimensions(dimensions: Dict[str, Any]) -> None:
    """Console view of each dimension that lists findings, when a verifier reported it."""
    for key, heading in _FINDINGS_DIMENSIONS:
        dimension = dimensions.get(key)
        if dimension is None:
            continue
        cprint(heading)
        if dimension.get("status") == "pass":
            cprint(f"      ✅ PASS - {dimension.get('message', '')}", markup=False)
            continue
        if dimension.get("status") == "skip":
            cprint(f"      ⚪ SKIPPED - {dimension.get('message', '')}", markup=False)
            continue
        if dimension.get("status") == "error":
            cprint(f"      ❌ NOT CHECKED - {dimension.get('message', '')}", markup=False)
            continue
        if dimension.get("status") == "warn":
            cprint(f"      ⚠️  WARN - {dimension.get('message', '')}", markup=False)
            for warning in dimension.get("warnings") or []:
                cprint(f"         Fix: {warning}", markup=False)
            continue
        _render_failed_dimension(dimension)


def _render_restriction_notes(dimension: Any, what: str = "Column restrictions") -> None:
    """What a restriction check of a Lake Formation table could not judge, or holds only as far
    as the contract can say: printed, and no finding of its own."""
    if isinstance(dimension, dict) and dimension.get("status") == "warn":
        cprint(f"\n   🔍 {what} (Lake Formation)")
        cprint(f"      ⚠️  WARN - {dimension.get('message', '')}", markup=False)


def _render_failed_dimension(dimension: Dict[str, Any]) -> None:
    """The FAIL view of a findings dimension: its fix, each finding with its fix or action,
    then its warnings."""
    cprint(f"      ❌ FAIL - {dimension.get('message', '')}", markup=False)
    if dimension.get("fix"):
        cprint(f"         Fix: {dimension['fix']}", markup=False)
    for finding in dimension.get("findings") or []:
        cprint(f"         ❌ {finding.get('message', '')}", markup=False)
        if finding.get("fix"):
            cprint(
                f"            Fix (run by an admin of the catalog): {finding['fix']}",
                markup=False,
            )
        if finding.get("action"):
            cprint(f"            Fix: {finding['action']}", markup=False)
    for warning in dimension.get("warnings") or []:
        cprint(f"         ⚠️  {warning}", markup=False)


#: What ``fluid apply`` provisions for a GCP-bound expose, as far as stage 9
#: cares. Two coarse outcomes, because verify only needs to know "is there a
#: verifier for this?" — the fine-grained resource kind is the emitter's
#: business, and re-deriving it here would be the second dispatch table PR
#: #475's post-mortem warns about.
_GCP_BIGQUERY = "bigquery"
_GCP_NO_VERIFIER = "no-verifier"


_OBJECT_STORE_PLATFORMS = {"aws", "azure"}


def _is_kafka_topic(binding: Any) -> bool:
    """A ``platform: kafka`` topic: read through its registry subject (``_verify_kafka``)."""
    from fluid_build.cli._verify_kafka import is_kafka_topic_binding

    return is_kafka_topic_binding(binding)


def _is_object_store_binding(binding: Optional[Dict[str, Any]]) -> bool:
    """True when the binding writes to object storage rather than to disk.

    Keyed on the binding naming a bucket, not on ``format``: ``parquet`` says
    what the bytes are, never where they are. GCP is handled separately by
    ``_gcp_provisioned_kind`` above and is deliberately not repeated here.
    """
    if not isinstance(binding, dict):
        return False
    platform = str(binding.get("platform") or "").lower()
    if platform not in _OBJECT_STORE_PLATFORMS:
        return False
    location = binding.get("location")
    return isinstance(location, dict) and bool(location.get("bucket"))


def _is_glue_table_binding(binding: Any) -> bool:
    """True for an AWS binding ``fluid apply`` provisions as S3 files + a Glue table.

    Imported lazily for the same reason as ``_gcp_provisioned_kind``.
    """
    from fluid_build.cli._verify_athena import is_athena_verifiable

    return is_athena_verifiable(binding)


def _gcp_provisioned_kind(binding: Any) -> str:
    """Classify a GCP binding by what the IaC emitter provisions for it.

    Returns :data:`_GCP_BIGQUERY`, :data:`_GCP_NO_VERIFIER`, or ``""`` when the
    binding is not GCP-bound at all (leave it to the format chain).

    Verify must check what ``fluid apply`` actually created, and since the
    emitter stopped keying on ``binding.format`` alone, the format string no
    longer identifies the resource: ``{platform: gcp, format: csv, location:
    {project, dataset}}`` is provisioned as a BigQuery table. Reading it as a
    format here sent that expose to the local-file verifier, which failed the
    whole run with "no location.path declared" — diagnosing a missing file for
    a table that exists.

    Resolved through the emitter's OWN resolver so the two cannot disagree.
    Imported lazily: ``fluid --help`` must not pull in the ``iac`` package
    (``tests/perf/test_startup_budget.py`` enforces the ceiling).
    """
    if not isinstance(binding, dict) or not binding:
        return ""
    from fluid_build.iac.provider_match import is_cloud
    from fluid_build.iac.providers.gcp import (
        BIGQUERY_TABLE,
        BIGQUERY_VIEW,
        resolve_gcp_target,
    )

    if not is_cloud(binding, "gcp"):
        return ""
    target = resolve_gcp_target(binding)
    if target in (BIGQUERY_TABLE, BIGQUERY_VIEW):
        return _GCP_BIGQUERY
    return _GCP_NO_VERIFIER if target else ""


def _state_drift_section(
    contract: Dict[str, Any], args: argparse.Namespace, logger: logging.Logger
) -> Optional[Any]:
    """``--state-drift``: the pass ``fluid diff`` runs over the apply's state.

    ``None`` when the flag is not given. Printed as plain text: resource
    addresses and attribute paths come from the cloud, never Rich markup.
    """
    if not getattr(args, "state_drift", False):
        return None
    from fluid_build.cli import _diff_state
    from fluid_build.util.excerpt import printable

    cprint("\n" + "=" * 80)
    cprint("🧭 Apply State Drift")
    cprint("=" * 80)
    report = _diff_state.check_state_drift(contract, args, logger)
    _diff_state.render(report, lambda text: cprint(printable(text), markup=False, soft_wrap=True))
    _diff_state.log(report, logger, out=getattr(args, "out", None))
    return report


def _state_drift_fails(report: Optional[Any], args: argparse.Namespace) -> bool:
    """Does the ``--state-drift`` result fail the run?

    Opt-in like ``--reconcile-dbt``: the operator asked for the check, so its
    drift fails on its own and ``--warn-only`` downgrades it. A state that is
    there but could not be refreshed fails as every other "could not check"
    does; no reachable state is the note the section printed.
    """
    if report is None:
        return False
    if report.has_errors:
        console_error(
            "The apply's state could not be refreshed, so --state-drift cannot say "
            "there is no drift (the Apply State Drift section above says why)."
        )
        return True
    if not report.has_drift:
        return False
    from fluid_build.iac.drift import DRIFT

    n_drifted = len(report.with_status(DRIFT))
    if getattr(args, "warn_only", False):
        warning(
            f"--warn-only: {n_drifted} resource(s) changed outside the apply — "
            "not failing the build."
        )
        return False
    console_error(
        f"{n_drifted} resource(s) changed outside the apply. Re-apply the "
        "contract to put them back, or change the contract, or pass --warn-only."
    )
    return True


def _probe_checked(check: Any) -> int:
    """1 when a post-apply probe check read evidence, 0 when there was none.

    A failed ``run_record_present`` (acquisition and dbt probes alike) means the
    build has not run yet: like a reference-only table not built yet, nothing
    was checked.
    """
    return 0 if (check.name == "run_record_present" and not check.passed) else 1


def _named(names: List[str], limit: int = 5) -> str:
    """``a, b, c`` — at most ``limit`` names, then how many more."""
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def _unverified_ports(
    unsupported: List[str], not_built: List[str], uncheckable: Sequence[str] = ()
) -> List[str]:
    """Each expose that was not verified, with why: those verify could not tell
    apart first, then the skipped ones in the order they were checked."""
    return (
        list(uncheckable)
        + [f"{name} (no verifier for the binding)" for name in unsupported]
        + [f"{name} (reference-only, not built yet)" for name in not_built]
    )


def _unverified_ports_fail(
    args: argparse.Namespace,
    unsupported: List[str],
    not_built: List[str],
    uncheckable: Sequence[str] = (),
    *,
    verified: int,
) -> bool:
    """Does ``--require-every-port`` fail? Every expose has to be verified: a
    skipped one fails the run, however many others passed, and a contract with
    no expose verified none. ``--warn-only`` does not downgrade it, as it
    downgrades no check a caller asked for by name."""
    if not getattr(args, "require_every_port", False):
        return False
    missing = _unverified_ports(unsupported, not_built, uncheckable)
    if not missing and verified == 0:
        console_error(
            "--require-every-port: the contract declares no expose, so no port was verified."
        )
        return True
    if not missing:
        return False
    console_error(
        f"--require-every-port: {len(missing)} expose(s) were not verified: "
        f"{'; '.join(missing)}. Every expose has to be verified for this run to pass."
    )
    return True


def _nothing_verified_fails(
    args: argparse.Namespace, checked: int, unsupported: List[str], not_built: List[str]
) -> bool:
    """Does a ``--strict`` run that verified nothing fail?

    ``--strict`` is the flag a CI gate keys on, so its exit 0 has to mean
    something was checked. When every expose was skipped (``unsupported``: no
    verifier for its binding; ``not_built``: a reference-only table its
    external pipeline has not built yet) and no build's post-apply probe read
    a run record, the run used to exit 0 on "Match: 0, Mismatch: 0, Error: 0".
    ``checked`` counts the exposes that were verified plus those probe checks.
    A run that checked anything only reports its skips, as before.
    ``--fail-on-warning``, the stricter gate, fails the same way, and
    ``--warn-only`` downgrades the failure to a warning. The ``--reconcile-*``
    and ``--state-drift`` sections are not expose checks: they gate on their
    own.
    """
    strict = bool(getattr(args, "strict", False))
    if not (strict or getattr(args, "fail_on_warning", False)):
        return False
    skipped = len(unsupported) + len(not_built)
    if checked > 0 or skipped == 0:
        return False
    parts = []
    if unsupported:
        parts.append(f"{len(unsupported)} with no verifier for the binding: {_named(unsupported)}")
    if not_built:
        parts.append(f"{len(not_built)} reference-only, not built yet: {_named(not_built)}")
    what = f"nothing was verified: all {skipped} expose(s) were skipped ({'; '.join(parts)})"
    if getattr(args, "warn_only", False):
        warning(f"--warn-only: {what}. Not failing the build.")
        return False
    # Worded like ``fluid apply``'s every-build-skipped refusal
    # (build_runners/base.py), which ``--allow-skipped-builds`` waives.
    waive = (
        "pass --warn-only (in a generated Jenkins pipeline, set VERIFY_STRICT=false) "
        "if the skip is expected"
    )
    if not_built:
        # "Not built" is a reference-only table the verifier looked for and did not find
        # (``exists: False``); a check that could not look is an error (``exists: None``).
        next_step = (
            f"Re-run once the external pipeline has built {_named(not_built)} (the INFO "
            f"line above each gives its error), or {waive}."
        )
    else:
        next_step = f"forge-cli has no verifier for these bindings yet; {waive}."
    console_error(f"{'--strict' if strict else '--fail-on-warning'}: {what}. {next_step}")
    return True


def _acquisition_probes_fail(args: argparse.Namespace, problems: Sequence[str]) -> bool:
    """Does a ``--strict`` (or ``--fail-on-warning``) run fail on its acquisition probes?

    ``problems`` names each probe that failed (``_acquisition_stage_ext.blocking_problems``), or
    says that the probes did not run. A failed last load used to be printed and
    counted as non-critical drift, which ``--strict`` downgrades, so the run exited 0.
    ``--warn-only`` downgrades it, but not under ``--fail-on-warning``, which fails on any
    mismatch.
    """
    strict = bool(getattr(args, "strict", False))
    if not problems or not (strict or getattr(args, "fail_on_warning", False)):
        return False
    what = f"{len(problems)} acquisition probe(s) failed: {'; '.join(problems)}"
    if getattr(args, "warn_only", False) and not _fails_on_warning(args):
        warning(f"--warn-only: {what}. Not failing the build.")
        return False
    console_error(
        f"{'--strict' if strict else '--fail-on-warning'}: {what}. Run the build again with "
        "fluid apply on this machine, or pass --warn-only (in a generated pipeline, which "
        "passes no --warn-only, set VERIFY_STRICT=false) if this is expected."
    )
    return True


def _fails_on_warning(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "fail_on_warning", False))


def _attach_rule_findings(evidence: List[Dict[str, Any]], contract: Dict[str, Any]) -> int:
    """Add each build's unenforced rules to its evidence, and count them.

    A rule the job does not enforce is reported as not passed, at the severity it was
    declared with: it is never left out and never read as satisfied. A build with none
    keeps its evidence as it was.
    """
    from fluid_build.streaming.rules import rule_findings

    findings = rule_findings(contract)
    for item in evidence:
        if item.get("build") in findings:
            item["rules"] = findings[item["build"]]
    return sum(len(found) for found in findings.values())


def _print_streaming_evidence(evidence: List[Dict[str, Any]], unenforced: int) -> None:
    for item in evidence:
        checkpoint = (
            f"checkpoint {item['checkpointId']}"
            if item.get("checkpointId") is not None
            else "checkpoint not checked"
        )
        cprint(
            f"Flink {item['build']}: {item['status']}; snapshot {item['snapshotId']}; "
            f"{checkpoint}; row-level read-back not checked",
            markup=False,
        )
        for rule in item.get("rules") or []:
            cprint(
                f"Flink {item['build']}: rule {rule['rule']} ({rule['severity']}): "
                "not executed, the job does not enforce it",
                markup=False,
            )
    if unenforced:
        cprint(
            f"{unenforced} rule(s) are not enforced by the job; --fail-on-warning fails on them",
            markup=False,
        )


def _report_streaming_evidence(evidence: List[Dict[str, Any]], contract: Dict[str, Any]) -> int:
    unenforced = _attach_rule_findings(evidence, contract)
    _print_streaming_evidence(evidence, unenforced)
    return unenforced


def _verify_managed_half(
    args: argparse.Namespace, contract: Dict[str, Any], streaming: Any
) -> Dict[str, Any]:
    """Verify the managed builds of a mixed contract: their evidence, and the exit code it earns.

    ``--expose`` of a managed output is refused, since that table is verified with its
    build; ``--expose`` of any other expose leaves the managed half unselected. A managed
    half that could not be checked is an error entry and exit 1, never a pass.
    """
    selected = getattr(args, "expose_id", None)
    if selected:
        owners = {a.expose_id: a.build_id for a in streaming}
        if selected in owners:
            raise CLIError(
                1,
                "verify_streaming_selection",
                {
                    "error": (
                        f"Expose {selected} is written by managed Flink build {owners[selected]}, "
                        "which is verified as a build, not as an expose. Drop --expose, or name "
                        "another expose"
                    ),
                },
            )
        return {
            "evidence": [
                {
                    "build": artifact.build_id,
                    "status": "not selected",
                    "reason": "--expose names another expose",
                }
                for artifact in streaming
            ],
            "rc": 0,
        }
    from fluid_build.streaming.runtime import verify as verify_streaming

    try:
        evidence = verify_streaming(
            contract, timeout_seconds=getattr(args, "streaming_timeout", 120)
        )
    except (ValueError, OSError) as exc:
        console_error(f"Managed Flink could not be verified: {exc}")
        return {
            "evidence": [
                {"build": artifact.build_id, "status": "error", "error": str(exc)}
                for artifact in streaming
            ],
            "rc": 1,
        }
    unenforced = _report_streaming_evidence(evidence, contract)
    return {"evidence": evidence, "rc": 1 if unenforced and _fails_on_warning(args) else 0}


@_traced_stage("verify")
@environment_scoped(command_environment)
def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    """Main verify command execution"""
    # A contract with managed Flink builds beside other work is verified in two halves; the
    # managed half's result is kept here and the run ends with the worse of the two.
    managed_half: Dict[str, Any] = {}
    token = _UNTRUSTED_RECORD_NOTED.set([])
    try:
        rc = _run(args, logger, managed_half)
    finally:
        _UNTRUSTED_RECORD_NOTED.reset(token)
    return max(rc, int(managed_half.get("rc", 0)))


def _run(args: argparse.Namespace, logger: logging.Logger, managed_half: Dict[str, Any]) -> int:

    cprint("=" * 80)
    cprint("🔍 FLUID Verify - Multi-Dimensional Contract Validation")
    cprint("=" * 80)

    # Load contract using shared infrastructure (overlays now work!)
    # F1 / F6: validate the operator-supplied contract path (traversal,
    # forbidden system paths, symlink) before it reaches the loader.
    from fluid_build.cli.core import FluidCLIError as _FluidCLIError
    from fluid_build.cli.security import validate_cli_path

    try:
        contract_path = str(validate_cli_path(args.contract, mode="read", file_type="contract"))
    except _FluidCLIError as exc:
        if exc.event in ("file_not_found", "contract_file_not_found"):
            raise CLIError(1, "contract_file_not_found", {"path": args.contract})
        raise
    args.contract = contract_path

    # F1: validate the ``--out`` report write target when set.
    if getattr(args, "out", None):
        args.out = str(
            validate_cli_path(args.out, mode="write", must_exist=False, file_type="report")
        )

    cprint(f"Contract: {contract_path}")
    if getattr(args, "release", None):
        # before the loader, whose own env check of a bundle is exit 1: under --release a
        # bundle built for another --env is a release this run does not check (exit 2)
        try:
            _bundle_env_matches(contract_path, getattr(args, "env", None))
        except ValueError as exc:
            raise CLIError(2, "verify_release_refused", {"message": str(exc)}) from None
    try:
        contract = load_contract_with_overlay(contract_path, getattr(args, "env", None), logger)
    except CLIError:
        raise
    except Exception as e:
        raise CLIError(1, "contract_load_failed", {"path": contract_path, "error": str(e)})

    contract_id = contract.get("id", "unknown")
    cprint(f"Contract ID: {contract_id}")
    release_block = _release_block(args, contract_id)

    # Relative local paths and the run records the build wrote are anchored
    # at the SOURCE contract's directory: the contract itself, or the one a
    # bundle's MANIFEST records. One rule with the build runner and the
    # local provider, so verify reads where apply wrote regardless of the
    # directory either was launched from.
    from fluid_build._contract_loader import source_contract_dir

    anchor_dir = source_contract_dir(contract_path, logger)

    # Hydrate .env files into os.environ so subsequent {{ env.VAR }}
    # resolution (and the Snowflake identifier allowlist) sees values
    # the user already staged in .env. Matches the apply path, which hits
    # the credential resolver chain with project_root defaulted to Path.cwd()
    # (see provider -> resolve_snowflake_settings fallback). The
    # contract file itself lives deeper in the tree (e.g. fluid/contracts/*)
    # so its parent is NOT the project root.
    _hydrate_dotenv_into_environ(Path.cwd(), getattr(args, "env", None))

    if args.expose_id and getattr(args, "require_every_port", False):
        raise CLIError(
            2,
            "verify_require_every_port_with_expose",
            {
                "message": (
                    "--require-every-port checks every expose; --expose verifies one. "
                    "Drop one of them."
                ),
            },
        )

    from fluid_build.cli.plan import compile_managed_streaming

    streaming = compile_managed_streaming(contract, logger, command="verify")
    from fluid_build.streaming.compiler import has_unmanaged_work, without_managed

    if streaming and has_unmanaged_work(contract):
        # Mixed: the managed builds are verified from their evidence, every other expose
        # as usual. The managed outputs are verified with their build, so the exposes the
        # rest of this run sees are the other ones.
        managed_half.update(_verify_managed_half(args, contract, streaming))
        contract = without_managed(contract)
    elif streaming:
        from fluid_build.streaming.runtime import verify as verify_streaming

        if getattr(args, "expose_id", None):
            raise CLIError(
                1,
                "verify_streaming_selection",
                {
                    "error": "Verify the whole managed streaming contract; partial expose selection is not supported",
                },
            )
        try:
            evidence = verify_streaming(
                contract, timeout_seconds=getattr(args, "streaming_timeout", 120)
            )
        except (ValueError, OSError) as exc:
            raise CLIError(1, "verify_streaming_failed", {"error": str(exc)}) from exc
        if getattr(args, "require_every_port", False):
            # A managed streaming contract is verified as a whole, from each
            # build's checkpoint evidence; it has no per-expose result to gate.
            cprint(
                "--require-every-port: a managed streaming contract is verified as a whole "
                "from checkpoint evidence, not port by port",
                markup=False,
            )
        if release_block is not None:
            raise CLIError(
                2,
                "verify_release_streaming",
                {
                    "message": "--release takes a verify report; a managed streaming contract's is checkpoint evidence"
                },
            )
        unenforced = _attach_rule_findings(evidence, contract)
        if getattr(args, "out", None):
            write_report(args.out, json.dumps(evidence, indent=2) + "\n")
        _print_streaming_evidence(evidence, unenforced)
        return 1 if unenforced and _fails_on_warning(args) else 0

    # Get exposes to verify
    exposes = contract.get("exposes", [])

    # Convert list to dict for easier processing. An entry with no id, or a
    # second entry with an id already seen, is never checked on its own: it is
    # listed, so --require-every-port can name it (the last of a duplicate
    # id is the one checked, as before).
    exposes_dict = {}
    uncheckable: List[str] = []
    if isinstance(exposes, list):
        positions: Dict[Any, List[int]] = {}
        for index, expose in enumerate(exposes):
            expose_id = expose.get("exposeId") or expose.get("id")
            if not expose_id:
                uncheckable.append(f"exposes[{index}] (no exposeId, so it is never checked)")
                continue
            positions.setdefault(expose_id, []).append(index)
            exposes_dict[expose_id] = expose
        uncheckable += [
            f"{expose_id} (declared {len(at)} times: only exposes[{at[-1]}] is checked)"
            for expose_id, at in positions.items()
            if len(at) > 1
        ]
    elif isinstance(exposes, dict):
        exposes_dict = exposes

    if args.expose_id:
        if args.expose_id not in exposes_dict:
            raise CLIError(
                1,
                "expose_not_found",
                {"expose_id": args.expose_id, "available": list(exposes_dict.keys())},
            )
        exposes_to_verify = {args.expose_id: exposes_dict[args.expose_id]}
    else:
        exposes_to_verify = exposes_dict

    cprint(f"Exposes to verify: {len(exposes_to_verify)}")
    # Bug 6: the pipeline that owns such a table may not have run yet, so a missing one is an
    # INFO line below, not an error.
    reference_only_ids = {
        expose_id
        for expose_id, expose in exposes_to_verify.items()
        if _is_reference_only(contract, expose_id, expose)
    }
    # One that is there without rows is excused for fewer builds: the row count and the freshness.
    may_be_empty_ids = {
        expose_id
        for expose_id, expose in exposes_to_verify.items()
        if _is_reference_only(contract, expose_id, expose, _written_pattern)
    }
    _print_reference_only(
        [e for e in exposes_to_verify if e in reference_only_ids], len(exposes_to_verify)
    )
    cprint("=" * 80)

    from fluid_build.providers.snowflake.util.config import resolve_snowflake_settings

    # Resolved on the first Snowflake expose, not up front. Resolving walks the
    # credential chain for every Snowflake key (keyring, the operator's secret
    # store), so doing it eagerly made a contract with no Snowflake expose at
    # all walk it for nothing (it once issued 22 AWS Secrets Manager lookups
    # whenever AWS_REGION was set).
    snowflake_settings: Optional[Dict[str, Any]] = None

    # Verify each expose
    results = {}
    for expose_name, expose_config in exposes_to_verify.items():
        # A variable the expose names that is unset or empty here is that expose's result, as any
        # other failure to look is: the strict resolver would otherwise end the whole run, and
        # lose the other exposes' results and the --out report.
        from fluid_build.util.env_templates import (
            SENSITIVE_RENDER,
            EnvTemplateError,
            render_contract,
        )

        try:
            # The keys verify reads, rendered as the readers render them (a credential-shaped
            # name too), only to see whether one of them names a variable nobody set.
            render_contract(
                {
                    key: expose_config.get(key)
                    for key in ("binding", "location", "properties", "path")
                },
                sensitive=SENSITIVE_RENDER,
                strip=False,
            )
        except EnvTemplateError as exc:
            results[expose_name] = {
                "status": "error",
                "error": (
                    "the expose names {{ env.NAME }} variables that are unset or empty here: "
                    + ", ".join(spell(name) for name in exc.extras.get("missing", []))
                    + ". Export them where fluid verify runs, as fluid apply needs them"
                ),
                "exists": None,
            }
            continue

        from fluid_build.util.contract import declares_external_producer

        if declares_external_producer(expose_config) and not _is_kafka_topic(
            expose_config.get("binding")
        ):
            # ``producer: {kind: external}``: apply lands nothing for it, so there is nothing
            # of forge-cli's to read. A Kafka topic still has its subject, read below.
            results[expose_name] = {
                "status": "unsupported",
                "error": "Written outside forge-cli by its producer (producer: external)",
            }
            continue

        # Get format from either 'format' or 'binding.format'
        format_type = expose_config.get("format", "")
        if not format_type:
            binding = expose_config.get("binding", {})
            format_type = binding.get("format", "")

        # What the emitter provisions for this binding, when it is GCP-bound.
        # Empty for the legacy dialect (no ``binding``) and every other
        # platform, so those fall through to the format chain unchanged.
        gcp_kind = _gcp_provisioned_kind(expose_config.get("binding"))

        from fluid_build.iac.provider_match import is_cloud as _is_cloud

        if _is_cloud(expose_config.get("binding"), "databricks"):
            # A Unity Catalog table, its readers' catalog access and its dbt
            # jobs, read through databricks-sdk. See _verify_databricks.py.
            from fluid_build.cli._verify_databricks import verify_databricks_expose
            from fluid_build.iac.source import contract_source, source_contract_file

            # Compiled from the contract file, as fluid apply compiles it
            # (``iac/source.py``): a Lakeflow reference check resolves the
            # referenced product from the workspace around that file.
            with contract_source(source_contract_file(args.contract)):
                results[expose_name] = verify_databricks_expose(
                    expose_name,
                    expose_config,
                    contract=contract,
                    reference_only=expose_name in reference_only_ids,
                )
        elif _is_kafka_topic(expose_config.get("binding")):
            # The schema the topic's registry subject holds, read over the registry's REST
            # API: forge has no Kafka client, and the broker is compared by --state-drift.
            from fluid_build.cli._verify_kafka import verify_kafka_expose

            results[expose_name] = verify_kafka_expose(
                expose_name, expose_config, contract=contract
            )
        elif format_type == "bigquery_table" or gcp_kind == _GCP_BIGQUERY:
            # Get properties from either 'properties' or 'binding.location'
            properties = expose_config.get("properties", {})
            if not properties:
                binding, location = _bigquery_binding_location(expose_config)
                # Build target from binding
                project = location.get("project", "")
                dataset = location.get("dataset", "")
                # The emitter names the table for the exposure when
                # ``location.table`` is absent, so reading the key directly
                # built ``project.dataset.`` — three parts, so it passed the
                # shape check below and then verified a table named "".
                from fluid_build.iac.providers.gcp import _bq_table_name

                table = _bq_table_name(expose_config, location)
                target = f"{project}.{dataset}.{table}"
                properties = {
                    "target": target,
                    "region": location.get("region") or binding.get("region"),
                    "schema": expose_config.get("schema", {}),
                }
            else:
                target = properties.get("target", "")

            # Parse target: project.dataset.table
            parts = target.split(".")
            if len(parts) != 3:
                results[expose_name] = {
                    "status": "error",
                    "error": f"Invalid target format: {target}",
                }
                continue

            project, dataset, table = parts

            # Get schema - can be in multiple places
            schema = properties.get("schema", expose_config.get("schema", {}))
            if not schema:
                contract_section = expose_config.get("contract", {})
                schema = contract_section.get("schema", {})

            # Fields can be directly in schema (list) or under schema.fields
            if isinstance(schema, list):
                fields = schema
            else:
                fields = schema.get("fields", schema) if isinstance(schema, dict) else []

            region = properties.get("region") or properties.get("location")
            if not region:
                binding = expose_config.get("binding", {})
                location = binding.get("location", {})
                region = location.get("region") or binding.get("region")

            result = verify_bigquery_table(
                project=project,
                dataset=dataset,
                table=table,
                expected_schema=fields,
                expected_region=region,
                expose=expose_config,
                contract=contract,
                workdir=anchor_dir,
                reference_only=expose_name in may_be_empty_ids,
            )

            results[expose_name] = result
        elif _is_snowflake_relation(format_type, expose_config):
            if snowflake_settings is None:
                snowflake_settings = resolve_snowflake_settings(
                    contract=contract,
                    project_root=Path(contract_path).parent,
                    environment=getattr(args, "env", None),
                )
            binding = expose_config.get("binding", {})
            location = binding.get("location", expose_config.get("location", {}))
            properties = binding.get("properties", {})

            database = resolve_env_templates(location.get("database")) or snowflake_settings.get(
                "database"
            )
            schema = resolve_env_templates(location.get("schema")) or snowflake_settings.get(
                "schema"
            )
            table = (
                resolve_env_templates(location.get("table"))
                or resolve_env_templates(location.get("view"))
                or properties.get("table")
                or expose_name
            )

            schema_config = expose_config.get(
                "schema", expose_config.get("contract", {}).get("schema", [])
            )
            fields = (
                schema_config
                if isinstance(schema_config, list)
                else schema_config.get("fields", [])
            )

            if not database or not schema or not table:
                results[expose_name] = {
                    "status": "error",
                    "error": "Snowflake verify requires database, schema, and table to be resolved",
                }
                continue

            result = verify_snowflake_table(
                account=snowflake_settings.get("account"),
                warehouse=snowflake_settings.get("warehouse"),
                database=database,
                schema=schema,
                table=table,
                expected_schema=fields,
                user=snowflake_settings.get("user"),
                role=snowflake_settings.get("role"),
                authenticator=snowflake_settings.get("authenticator"),
                password=snowflake_settings.get("password"),
                private_key_path=snowflake_settings.get("private_key_path"),
                private_key_passphrase=snowflake_settings.get("private_key_passphrase"),
                oauth_token=snowflake_settings.get("oauth_token"),
                pin_to_project=bool(snowflake_settings.get("_pinned_to_project")),
                expose=expose_config,
                contract=contract,
            )
            results[expose_name] = result
        elif gcp_kind == _GCP_NO_VERIFIER:
            # A GCS bucket / Pub-Sub topic / Iceberg warehouse. Forge ships no
            # verifier for these, which is "not checked", NOT "check failed" —
            # same distinction the ``else`` branch below documents. Caught here
            # so a GCP expose whose format happens to be ``csv``/``parquet``
            # does not fall into the local-file branch and fail the run looking
            # for a file on disk.
            results[expose_name] = {
                "status": "unsupported",
                "error": (
                    f"No verifier for this GCP binding (format: {format_type or 'unset'}); "
                    "`fluid apply` provisions it, stage 9 does not reconcile it"
                ),
            }
        elif _is_glue_table_binding(expose_config.get("binding")):
            # S3 files behind a Glue table: Glue says what the table is, an
            # Athena COUNT(*) says what it serves. See _verify_athena.py.
            from fluid_build.cli._verify_athena import options_from_args, verify_athena_expose

            results[expose_name] = verify_athena_expose(
                expose_name,
                expose_config,
                contract=contract,
                workdir=Path(contract_path).resolve().parent,
                options=options_from_args(args),
                reference_only=expose_name in may_be_empty_ids,
                freshness_critical=not getattr(args, "warn_only", False),
            )
        elif _is_object_store_binding(expose_config.get("binding")):
            # An AWS/Azure binding that names a bucket writes to object storage,
            # so there is no file on this machine to open. Forge ships no
            # verifier for it, which is "not checked", NOT "check failed" — the
            # same distinction the GCP branch above draws, and for the same
            # reason: a format of ``parquet`` says nothing about WHERE the
            # object lives. Without this, an expose with
            # ``platform: aws, format: parquet`` fell into the local-file branch
            # and failed the run looking for ``bronze/orders/`` on disk.
            binding = expose_config.get("binding") or {}
            results[expose_name] = {
                "status": "unsupported",
                "error": (
                    f"No verifier for this {binding.get('platform')} binding "
                    f"(format: {format_type or 'unset'}); the object lives in "
                    "the bucket the binding names, not on this machine"
                ),
            }
        elif reason := _unpublishable_reason(contract, expose_config):
            results[expose_name] = {"status": "unsupported", "error": reason}
        elif format_type in {"csv", "parquet", "pq", "local", ""} or _published_locally(
            contract, expose_config
        ):
            # Bug A4-1: verify local csv/parquet output files using duckdb.
            # Mirrors what BigQuery/Snowflake branches do: report row count,
            # column presence, and basic readability without requiring cloud
            # credentials.
            try:
                results[expose_name] = _unpublished_table(
                    expose_config,
                    anchor_dir,
                    needs_build=_landed_by_a_runner(contract, expose_config),
                ) or _verify_local_file(
                    expose_name=expose_name,
                    expose_config=expose_config,
                    format_type=format_type,
                    anchor_dir=anchor_dir,
                    product_id=str(contract.get("id") or "") or None,
                )
            except EnvTemplateError as exc:
                # A path that names a credential-shaped variable: this expose's result too.
                results[expose_name] = {
                    "status": "error",
                    "error": f"{spell(exc.what)}. {spell(exc.fix)}",
                    "exists": None,
                }
        else:
            # NOT an ``error``: nothing failed, forge simply ships no verifier
            # for this binding format. Conflating the two mattered once
            # ``error`` became fatal — a contract with, say, a kafka_topic
            # expose would have started failing `fluid verify` for a check that
            # was never attempted.
            results[expose_name] = _no_verifier(contract, expose_config, expose_name, format_type)

    # A result quotes what a client library or the contract says. Masked here, once for every
    # verifier, before anything prints, counts or writes it.
    results = {name: mask_emitted(result) for name, result in results.items()}

    # Display results with dimensional analysis
    match_count = 0
    not_checkable_count = 0
    mismatch_count = 0
    error_count = 0
    # Exposes forge has no verifier for. Reported, never counted as a failure —
    # "we did not check" is not "the check failed". A run that skipped every
    # expose verified nothing, though, and fails ``--strict`` on that
    # (``_nothing_verified_fails``).
    unsupported_count = 0
    unsupported_exposes: List[str] = []
    # Reference-only tables the external pipeline has not built yet: reported as
    # INFO, not an error, and not a check either.
    not_built_count = 0
    not_built_exposes: List[str] = []
    # Post-apply probe checks (acquisition / dbt run records) that read a run
    # record: checks too, for ``_nothing_verified_fails``.
    probe_check_count = 0
    # Track critical-severity mismatches separately so ``--strict``
    # can differentiate breaking drift (missing fields, type mismatches,
    # region mismatches) from non-breaking constraint drift
    # (nullable vs required). Without this split, ``verify --strict``
    # red-flagged dbt-built tables for every demo (dbt creates nullable
    # cols by default; contracts often declare ``required: true``) —
    # which conflated a known modelling tension with real schema breaks.
    critical_mismatch_count = 0
    # One entry per non-critical mismatch, carrying the severity assessment
    # that produced it. The ``--strict`` downgrade message used to assert
    # "constraint-only drift" for every non-critical class, which is
    # factually wrong for an extra column (a schema-structure mismatch
    # graded INFO) — name what is actually being downgraded instead.
    downgraded_drift: List[str] = []
    # Masking rules the data cannot show (``scale``, ``shift``): an unmasked file passes them,
    # so a ``--strict`` gate may not.
    unchecked_masking: List[str] = []

    for expose_name, result in results.items():
        expose_config = exposes_to_verify.get(expose_name, {})

        # Get format from either 'format' or 'binding.format'
        format_type = expose_config.get("format", "unknown")
        if not format_type or format_type == "unknown":
            binding = expose_config.get("binding", {})
            format_type = binding.get("format", "unknown")

        # Get properties
        properties = expose_config.get("properties", {})
        if not properties:
            binding = expose_config.get("binding", {})
            location = binding.get("location", {})
            if _is_snowflake_relation(format_type, expose_config):
                target = ".".join(
                    part
                    for part in [
                        resolve_env_templates(location.get("database", "")) or "",
                        resolve_env_templates(location.get("schema", "")) or "",
                        resolve_env_templates(location.get("table", ""))
                        or resolve_env_templates(location.get("view", ""))
                        or "",
                    ]
                    if part
                )
            elif _is_local_iceberg(expose_config):
                target = _local_iceberg_table(expose_config)
            else:
                project = location.get("project", "")
                dataset = location.get("dataset", "")
                table = location.get("table", "")
                target = f"{project}.{dataset}.{table}"
        else:
            target = properties.get("target", "N/A")
        # A verifier that knows its own target better (Glue + Athena) says so.
        target = result.get("target") or target

        if result.get("kind") == "local_file" or (
            result.get("status") == "error" and result.get("path")
        ):
            target = result.get("path") or target
        cprint(f"\n📋 Verifying: {expose_name}")
        cprint(f"   Format: {format_type}")
        cprint(f"   Target: {target}")

        if result["status"] == "unsupported":
            cprint_literal(f"   ⏭️  Skipped: {result.get('error', 'no verifier for this format')}")
            unsupported_count += 1
            unsupported_exposes.append(expose_name)
            unread = _local_masking_not_read(expose_name, expose_config)
            if unread:
                cprint_literal(f"   ⚪ Masking was not checked: {', '.join(unread)}")
                unchecked_masking.extend(unread)
            continue

        if result["status"] == "error":
            # Bug 6: downgrade "table missing" to INFO for a
            # reference-only expose. The external dbt project hasn't
            # run yet, so the absence of the target table is expected
            # state — not a verification failure. Other errors
            # (auth, bad config, SQL syntax) still fail hard because
            # they indicate real problems regardless of materialization
            # source.
            if expose_name in reference_only_ids and result.get("exists") is False:
                cprint_literal(
                    f"   🔵 INFO: {result.get('error', 'Table not materialized yet')} "
                    "(reference-only — external pipeline owns creation)"
                )
                # Don't count as error or mismatch: the shape cannot
                # be compared, so we report nothing either way. This
                # mirrors how ``fluid diff`` treats a missing baseline.
                not_built_count += 1
                not_built_exposes.append(expose_name)
                continue
            # Not markup: a message such as "pip install 'data-product-forge[aws]'"
            # lost its ``[aws]`` to Rich, which read it as a style tag.
            cprint_literal(f"   ❌ Error: {result.get('error', 'Unknown error')}", markup=False)
            # A verifier that read some dimensions before one could not be read (the Snowflake
            # governance ones) still shows what it found.
            _render_findings_dimensions(result.get("dimensions") or {})
            error_count += 1
            continue

        # Get dimensional results
        status = result["status"]
        severity = result.get("severity", {})
        dimensions = result.get("dimensions", {})
        metadata = result.get("metadata", {})
        unchecked_masking.extend(_masking_unchecked_rules(expose_name, result))

        if result.get("kind") == "kafka_topic":
            from fluid_build.cli._verify_kafka import render as _render_kafka

            _render_kafka(result)
            _tally = _count_verify_result(expose_name, status, severity, downgraded_drift)
            match_count += _tally[0]
            mismatch_count += _tally[1]
            critical_mismatch_count += _tally[2]
            continue

        if result.get("kind") == "local_file":
            _render_local_file_result(result, bool(getattr(args, "show_diffs", False)))
            _tally = _count_verify_result(expose_name, status, severity, downgraded_drift)
            if _tally[0] and _masking_not_checkable(result):
                not_checkable_count += 1
            else:
                match_count += _tally[0]
            mismatch_count += _tally[1]
            critical_mismatch_count += _tally[2]
            continue

        structure = dimensions.get("structure", {})
        types = dimensions.get("types", {})
        constraints = dimensions.get("constraints", {})
        location = dimensions.get("location", {})

        # Display severity assessment
        severity_symbol = severity.get("symbol", "⚪")
        severity_level = severity.get("level", "UNKNOWN")
        severity_impact = severity.get("impact", "UNKNOWN")

        cprint(f"\n   {severity_symbol} Severity: {severity_level} (Impact: {severity_impact})")
        _render_table_rows(metadata)

        # Dimension 1: Schema Structure
        cprint("\n   🔍 Dimension 1: Schema Structure")
        if structure.get("status") == "pass":
            matching = structure.get("matching_fields", [])
            cprint(f"      ✅ PASS - All {len(matching)} column names match specification")
            if args.show_diffs:
                cprint(f"         Columns: {', '.join(matching)}")
        else:
            missing = [f["field"] for f in structure.get("missing_fields", [])]
            extra = [f["field"] for f in structure.get("extra_fields", [])]
            matching = structure.get("matching_fields", [])
            cprint("      ❌ FAIL - Schema structure mismatch")
            cprint(f"         ✅ Matching: {len(matching)}/{structure.get('total_expected', 0)}")
            if missing:
                cprint(f"         ❌ Missing in table: {', '.join(missing)}")
            if extra:
                cprint(f"         ⚠️  Extra in table: {', '.join(extra)}")

        # Dimension 2: Data Types
        cprint("\n   🔍 Dimension 2: Data Types")
        type_mismatches = types.get("mismatches", [])
        if types.get("status") == "pass":
            cprint("      ✅ PASS - All field types match specification")
        else:
            cprint(f"      ❌ FAIL - Type mismatches detected ({len(type_mismatches)})")
            if args.show_diffs:
                for mismatch in type_mismatches:
                    cprint(
                        f"         ≠ {mismatch['field']}: expected {mismatch['expected']}, found {mismatch['actual']}"
                    )

        # Dimension 3: Constraints
        cprint("\n   🔍 Dimension 3: Constraints (nullable/required)")
        mode_mismatches = constraints.get("mismatches", [])
        if constraints.get("status") == "pass":
            cprint("      ✅ PASS - All field constraints match specification")
        else:
            cprint(f"      ⚠️  FAIL - Constraint mismatches detected ({len(mode_mismatches)})")
            if args.show_diffs:
                for mismatch in mode_mismatches:
                    cprint(
                        f"         ≠ {mismatch['field']}: expected {mismatch['expected']}, found {mismatch['actual']}"
                    )
            _render_constraints_hint(constraints)

        # Dimension 4: Location
        cprint("\n   🔍 Dimension 4: Location")
        if location.get("status") == "pass":
            cprint(f"      ✅ PASS - Location: {location.get('actual', 'N/A')}")
        else:
            cprint(f"      ❌ FAIL - {location.get('message', 'Location mismatch')}")

        # Dimension 5: Masking, when the expose declares policy.privacy.masking
        # and the verifier checked it (the Glue + Athena and BigQuery ones do).
        if dimensions.get("masking") is not None:
            _render_masking_dimension(dimensions["masking"], "pass", "\n   🔍 Dimension 5: Masking")

        # Databricks: reader access to the catalog, and the dbt jobs. An Iceberg
        # table on AWS: its freshness against qos.freshnessSLO.
        _render_findings_dimensions(dimensions)
        _render_restriction_notes(dimensions.get("columnRestrictions"))
        _render_restriction_notes(dimensions.get("restrictedFiles"), "Files of restricted readers")

        # Remediation guidance
        cprint(f"\n   💡 Remediation: {severity.get('remediation', 'UNKNOWN')}")
        cprint(f"      {severity.get('reason', '')}")
        if args.show_diffs and severity.get("actions"):
            for action in severity["actions"]:
                # Plain text: an action can quote contract text (a dbt model name).
                cprint(f"      • {action}", markup=False)

        _tally = _count_verify_result(expose_name, status, severity, downgraded_drift)
        if _tally[0] and _masking_not_checkable(result):
            not_checkable_count += 1
        else:
            match_count += _tally[0]
        mismatch_count += _tally[1]
        critical_mismatch_count += _tally[2]

    # ── Acquisition pattern: post-apply probes ─────────────────────────
    # When the contract has any ``pattern: acquisition`` builds, run the
    # acquisition stage extension against the current workdir. The
    # extension checks: a run record exists, records landed, run state
    # is SUCCEEDED or PARTIAL, no DLQ overflow, and cost is within
    # budget. ``--strict`` fails on those ``blocking_problems`` names
    # (``_acquisition_probes_fail``), and on probes that did not run.
    acquisition_problems: List[str] = []
    try:
        from fluid_build.cli._acquisition_stage_ext import (
            blocking_problems,
            is_acquisition_contract,
            verify_acquisition,
        )

        if is_acquisition_contract(contract):
            cprint("\n" + "=" * 80)
            cprint("🔄 Acquisition Post-Apply Probes")
            cprint("=" * 80)
            # Bug A4-3: use the contract file's parent directory, not cwd(),
            # so run-record lookup works when ``fluid verify`` is called with
            # an absolute contract path from a different working directory.
            acq_results = verify_acquisition(contract, anchor_dir)
            acquisition_problems = blocking_problems(acq_results)
            for r in acq_results:
                cprint(f"\n   Build: {r.product_id}/{r.build_id}")
                for c in r.checks:
                    icon = "✅" if c.passed else "❌"
                    cprint_literal(f"      {icon} {c.name}: {c.detail}")
                    probe_check_count += _probe_checked(c)
                    if not c.passed:
                        mismatch_count += 1
                for note in r.notes:
                    cprint_literal(f"      ℹ️  {note}")
    except Exception as exc:  # noqa: BLE001 — verify must not crash the CLI
        warning(f"Acquisition probes skipped: {exc}")
        acquisition_problems = [f"the probes did not run ({exc})"]
        mismatch_count += 1  # so the --out report does not read as a pass

    # ── Transformation pattern: dbt run_results probes ─────────────────────
    # When the contract has any dbt build, read the run record the dbt runner
    # writes from ``target/run_results.json`` and gate on failing contract
    # tests. A failed ``dbt_tests_passed`` / ``no_error_severity_failures``
    # check is CRITICAL (bumps ``critical_mismatch_count`` so ``--strict``
    # fails the exit code); "no run record yet" only counts toward the
    # summary ``mismatch_count`` (verify may run before amend-and-build).
    try:
        from fluid_build.cli._transformation_stage_ext import (
            CRITICAL_TRANSFORMATION_CHECK_NAMES,
            is_transformation_contract,
            verify_transformation,
        )

        if is_transformation_contract(contract):
            cprint("\n" + "=" * 80)
            cprint("🔧 Transformation Post-Apply Probes (dbt)")
            cprint("=" * 80)
            txf_results = verify_transformation(contract, anchor_dir)
            for r in txf_results:
                cprint(f"\n   Build: {r.product_id}/{r.build_id}")
                for c in r.checks:
                    icon = "✅" if c.passed else "❌"
                    cprint_literal(f"      {icon} {c.name}: {c.detail}")
                    probe_check_count += _probe_checked(c)
                    if not c.passed:
                        mismatch_count += 1
                        if c.name in CRITICAL_TRANSFORMATION_CHECK_NAMES:
                            critical_mismatch_count += 1
    except Exception as exc:  # noqa: BLE001 — verify must not crash the CLI
        warning(f"Transformation probes skipped: {exc}")

    # ── Contract ↔ dbt reconciliation (opt-in via --reconcile-dbt) ─────────
    # Static, warehouse-free cross-check that the contract schema agrees with
    # the columns the build's dbt project declares. Surfaces DRIFT (contract
    # column absent from dbt, dbt column absent from the contract, type
    # disagreement, missing model). ``getattr`` defaults keep every existing
    # caller (and test Namespace lacking the new attrs) behaving exactly as
    # before — the check only runs when the operator opts in.
    reconcile_report = None
    if getattr(args, "reconcile_dbt", False):
        try:
            from fluid_build.cli._verify_reconcile import (
                reconcile_contract_dbt,
                render_report,
            )

            reconcile_report = reconcile_contract_dbt(contract, contract_path)
            render_report(reconcile_report, show_diffs=getattr(args, "show_diffs", False))
        except Exception as exc:  # noqa: BLE001 — reconcile must not crash verify
            warning(f"Contract↔dbt reconciliation skipped: {exc}")
            reconcile_report = None

    # ── Contract ↔ published-lineage reconciliation (--reconcile-lineage) ──
    # Sibling to --reconcile-dbt: compares the contract's declared lineage
    # (consumes[]/exposes[]) against the run evidence the build runners
    # persisted locally (.fluid run records + cursor state) and the lineage
    # payload the catalog registrar WOULD publish (rebuilt locally — no
    # network). Same posture: opt-in, getattr defaults, never crashes verify.
    lineage_report = None
    if getattr(args, "reconcile_lineage", False):
        try:
            from fluid_build.cli._verify_reconcile_lineage import (
                reconcile_contract_lineage,
                render_lineage_report,
            )

            lineage_report = reconcile_contract_lineage(contract, contract_path)
            render_lineage_report(lineage_report, show_diffs=getattr(args, "show_diffs", False))
        except Exception as exc:  # noqa: BLE001 — reconcile must not crash verify
            warning(f"Contract↔published-lineage reconciliation skipped: {exc}")
            lineage_report = None

    # ── Apply-state drift (opt-in via --state-drift) ───────────────────────
    # The same pass ``fluid diff`` runs: refresh the OpenTofu state the apply
    # keeps and report what changed outside it. Opt-in (see the flag).
    state_report = _state_drift_section(contract, args, logger)

    # Summary
    cprint("\n" + "=" * 80)
    cprint("📊 Verification Summary")
    cprint("=" * 80)
    # Exposes, not checks: a skipped expose is counted here and verified nothing.
    cprint(f"Total exposes: {len(results)}")
    success(f"Match: {match_count}")
    if not_checkable_count:
        cprint(f"⚪ Not checkable from the data: {not_checkable_count}")
    warning(f"Mismatch: {mismatch_count}")
    console_error(f"Error: {error_count}")
    if unsupported_count:
        cprint(f"⏭️  Skipped (no verifier for the format): {unsupported_count}")
    if not_built_count:
        cprint(f"🔵 Not built yet (reference-only): {not_built_count}")

    if mismatch_count > 0 or error_count > 0:
        cprint("\n💡 Next Steps:")
        cprint("   • For additive changes (new fields): Run 'fluid apply contract.fluid.yaml'")
        cprint("   • For breaking changes (type/mode): Recreate table or use 'ALTER TABLE'")
        cprint("   • For region mismatches: Recreate resources in correct region")

    cprint("=" * 80)

    # Output JSON report if requested
    if args.out:
        report = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "contract": contract_path,
            "contract_id": contract_id,
            "summary": {
                "total": len(results),
                "match": match_count,
                "mismatch": mismatch_count,
                "error": error_count,
                "unsupported": unsupported_count,
                "not_built": not_built_count,
            },
            "results": results,
        }
        if not_checkable_count:
            report["summary"]["not_checkable"] = not_checkable_count
        if release_block is not None:
            report["release"] = release_block
        if getattr(args, "require_every_port", False):
            report["require_every_port"] = {
                "unverified": _unverified_ports(unsupported_exposes, not_built_exposes, uncheckable)
            }
        if managed_half:
            report["summary"]["streaming_builds"] = len(managed_half["evidence"])
            report["streaming"] = managed_half["evidence"]
        if reconcile_report is not None:
            report["reconcile"] = reconcile_report.to_dict()
        if lineage_report is not None:
            report["reconcile_lineage"] = lineage_report.to_dict()
        if state_report is not None:
            report["state_drift"] = state_report.to_dict()

        output_path = Path(args.out)
        # The report quotes the contract's paths and ids: written as a stored record is.
        write_report(args.out, json.dumps(mask_emitted(report), indent=2))

        cprint(f"\n📄 Report saved: {output_path}")

    # Contract↔dbt drift gate (opt-in). When --reconcile-dbt found drift and
    # the operator did NOT pass --warn-only, fail the run so CI catches a
    # contract that no longer matches its dbt project. This is independent of
    # --strict: the operator explicitly asked for the reconcile check, so its
    # drift gates on its own. --warn-only downgrades to a non-fatal warning.
    if reconcile_report is not None and reconcile_report.has_drift:
        if getattr(args, "warn_only", False):
            warning(
                "--warn-only: contract↔dbt drift detected "
                f"({len(reconcile_report.column_drifts)} column, "
                f"{len(reconcile_report.model_drifts)} model) — not failing the build."
            )
        else:
            console_error(
                "Contract↔dbt drift detected "
                f"({len(reconcile_report.column_drifts)} column, "
                f"{len(reconcile_report.model_drifts)} model). "
                "Fix the contract or dbt schema, or pass --warn-only."
            )
            return 1

    # Contract↔published-lineage drift gate (opt-in). Only CRITICAL lineage
    # drift (read-but-undeclared / publish-payload-mismatch) can fail the
    # run, and only under --strict — soft drift (declared-but-never-read)
    # is informational: the consuming build may simply not have run yet.
    # --warn-only downgrades criticals to a warning, mirroring the dbt gate.
    if lineage_report is not None and lineage_report.has_critical_drift:
        n_critical = len(lineage_report.critical_drifts)
        if getattr(args, "warn_only", False):
            warning(
                f"--warn-only: {n_critical} critical lineage drift(s) detected — "
                "not failing the build."
            )
        elif args.strict:
            console_error(
                f"Contract↔published-lineage critical drift ({n_critical}). "
                "Declare the missing consumes[] entries or fix the publish "
                "payload, or pass --warn-only."
            )
            return 1
        else:
            warning(
                f"{n_critical} critical lineage drift(s) detected — "
                "add --strict to gate CI on this."
            )

    if _state_drift_fails(state_report, args):
        return 1

    # ``error_count`` ALWAYS fails, --strict or not. An error is not "we
    # checked and found drift" — it is "we could not check at all" (auth
    # failure, unreachable container, a table the contract claims exists).
    # This used to be gated on --strict, contradicting the comment right
    # here, so a run printing "❌ Error: 1" exited 0 and CI keying on the
    # exit code treated an unreachable pool as a successful verification.
    if error_count > 0:
        console_error(
            f"{error_count} target(s) could not be verified. This is not drift — "
            "the check itself failed (unreachable container, missing object, or "
            "insufficient privileges). If the target lives in a shared pool, the "
            "platform team may still owe this product USAGE on it."
        )
        return 1

    # The per-port gate first: when it is asked for, its message names every port.
    verified_ports = len(results) - unsupported_count - not_built_count
    if _unverified_ports_fail(
        args, unsupported_exposes, not_built_exposes, uncheckable, verified=verified_ports
    ):
        return 1
    checked_count = verified_ports + probe_check_count
    if _nothing_verified_fails(args, checked_count, unsupported_exposes, not_built_exposes):
        return 1
    if unchecked_masking and (args.strict or getattr(args, "fail_on_warning", False)):
        what = (
            f"{len(unchecked_masking)} masking rule(s) cannot be checked from the data "
            f"({', '.join(unchecked_masking)}); a file that was never masked would pass them"
        )
        if getattr(args, "warn_only", False):
            warning(f"--warn-only: {what}. Not failing the build.")
        else:
            flag = "--strict" if args.strict else "--fail-on-warning"
            console_error(
                f"{flag}: {what}. Check the run record of the landing, or pass --warn-only "
                "if the rule is expected to stay unchecked (in a generated pipeline, which "
                "passes no --warn-only, set VERIFY_STRICT=false)."
            )
            return 1

    if _acquisition_probes_fail(args, acquisition_problems):
        return 1

    # Exit with error code if strict mode and CRITICAL issues found.
    # Non-critical mismatches (e.g. nullable-vs-required constraint
    # drift) emit warnings to stderr but do NOT fail the build under
    # ``--strict`` — operators tighten the contract incrementally, and
    # dbt creates nullable columns by default so every dbt-built table
    # would otherwise red-flag. ``--fail-on-warning`` is the opt-in that
    # makes the exit code cover the downgraded classes too, which is what
    # a CI gate that must not let a required→nullable change through needs.
    #
    # ``error_count`` is deliberately NOT part of this condition: it fails
    # unconditionally in its own block below, --strict or not. An error is
    # not "we checked and found drift", it is "we could not check at all",
    # and gating that on --strict is what let a run printing "❌ Error: 1"
    # exit 0.
    if args.strict and critical_mismatch_count > 0:
        return 1
    fail_on_warning = bool(getattr(args, "fail_on_warning", False))
    if error_count > 0 and fail_on_warning:
        return 1
    if mismatch_count > 0 and (args.strict or fail_on_warning):
        detail = "; ".join(downgraded_drift) if downgraded_drift else "see the report above"
        if fail_on_warning:
            console_error(
                f"--fail-on-warning: {mismatch_count} non-critical mismatch(es) "
                f"({detail}). Tighten the contract or fix the warehouse to clear them."
            )
            return 1
        warning(
            f"--strict: {mismatch_count} non-critical mismatch(es) downgraded to "
            f"warning ({detail}). Pass --fail-on-warning to gate CI on these too."
        )

    return 0
