# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Fanout orchestrator for ``fluid generate artifacts`` — pipeline stage 3.

Takes a Phase-2 bundle (.tgz) and emits a directory of catalog-ready
artifacts plus a unified MANIFEST.json hashed over every output file.
Dispatches to existing emitters (``generate standard``, ``policy-compile``,
``generate schedule``) without duplicating their logic.

Three data-product standards, kept unambiguous (see below)::

    OPDS        LF/ODPI Open Data Product SPECIFICATION 4.1, 4.2       → opds/*.opds.json
    ODPS-Bitol  Bitol Open Data Product STANDARD v1.0.0, v1.1.0        → odps-bitol/*.odps.yaml
    ODCS        Bitol Open Data CONTRACT Standard v3.1.0, v3.2.0       → odcs/*.odcs.yaml

Each is written at its newest version unless ``--odps-lf-version``, ``--odps-bitol-version`` or
``--odcs-version`` names another (see :mod:`fluid_build.forge.core.standards_versions`).

Output layout (full default emit set)::

    <out>/
    ├── MANIFEST.json                       # SHA-256 per file + merkle root
    ├── odcs/product.odcs.<exposeId>.yaml   # ODCS (bitol-io), one per exposed port
    ├── odps-bitol/<product>.odps.yaml      # ODPS-Bitol (bitol-io)
    ├── opds/<product>.opds.json            # OPDS (LF/ODPI), schema-validated
    ├── schedule/<product-id>[__<env>]/    # one directory per product, so
    │   └── <build-id>_dag.py               #   schedule-sync never deletes
    │                                       #   another product's DAGs (Path A)
    ├── policy/bindings.json                # compiled IAM/GRANT bindings
    ├── spark/<build-id>/job.json           # forge Spark job config, as OpenTofu uploads it
    ├── pyspark-schema/<port>_schema.py     # --emit pyspark-schema: StructType per port
    └── custom-scaffold/...                 # extensions.customScaffold, through its engine

Note on terminology: **OPDS** is fluid's name for the Linux Foundation / ODPI
Open Data Product *Specification*. Upstream abbreviates it *ODPS*, but that
collides with Bitol's Open Data Product *Standard* (emitted here as
``odps-bitol``); fluid uses **OPDS** (subdir ``opds/``, emit key ``opds``,
files ``*.opds.json``) so the two never blur. The bare ``odps`` emit key is a
deprecated alias of ``opds`` — it warns and resolves to ``opds`` — kept only so
pre-rename ``--emit odps`` callers keep working. The OPDS emitter now produces
conformant ``{schema, version, product}`` documents that validate against
the vendored ``providers/opds/opds-schema-v<version>.0.json`` of the version they declare
(stage-4 ``validate artifacts`` runs the check), so ``opds`` is back in the default set.

dbt is NOT emitted here. Per plan decision D4, dbt project files are
execution artifacts, not catalog artifacts — they stay in the product's
own repo. ``--emit dbt`` is an explicit error.

The build *pattern* (``builds[].pattern``, e.g. ``hybrid-reference``)
governs only HOW the transformation logic runs — it does NOT gate any
emit key here. ODCS/ODPS describe the output *schema*, ``policy``
describes *access control*, and ``schedule`` describes *orchestration*;
all three are independent of where the transformation code lives (B6).
``schedule`` is gated on the genuine signal: an ``orchestration.engine``
(other than ``none``), or a build that declares
``execution.trigger.schedule``, which defaults to Airflow and renders a DAG
per build that runs ``fluid apply --mode amend-and-build --build-id <id>``
(:mod:`fluid_build.schedulers.airflow.fluid_apply`). ``policies`` emits an
(empty, warned) bindings file when the contract declares no access policy.

Upstream specs:

- ODCS v3.1.0, v3.2.0:       bitol-io/open-data-contract-standard
- ODPS-Bitol v1.0.0, v1.1.0: bitol-io/open-data-product-standard
- OPDS 4.1, 4.2 (LF/ODPI):   Open-Data-Product-Initiative/v4.1 and v4.2 (schema-validated)
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from fluid_build._extension_content import leave_out_extensions
from fluid_build.forge.core.bundle import _slug, build_manifest, validate_manifest
from fluid_build.forge.core.standards_versions import StandardsVersions
from fluid_build.util.contract import REFERENCE_PATTERNS, build_pattern
from fluid_build.util.own_files import write_bytes, write_text
from fluid_build.util.safe_yaml import DuplicateKeyError

if TYPE_CHECKING:
    from fluid_build.spark.compiler import SparkJob

LOG = logging.getLogger("fluid.forge.core.artifact_fanout")

# Canonical emit keys. ``dbt`` is deliberately absent — it's an execution
# artifact per plan D4, owned by the product's code repo, not emitted by
# generate-artifacts. Users asking for ``--emit dbt`` get a clear error
# steering them to ``fluid generate speed-transformation``.
# Canonical emit keys. The bare ``odps`` key is intentionally ABSENT — it is a
# deprecated alias of ``opds`` (handled in ``parse_emit_set``), not a distinct
# emitter. Keeping it out of ``EMIT_KEYS`` removes the old ``odps``-vs-``opds``
# duplication and the cross-surface ambiguity with ``odps-bitol``.
EMIT_KEYS: Tuple[str, ...] = (
    "odps-bitol",
    "odcs",
    "opds",
    "schedule",
    "policies",
    "spark",
    "pyspark-schema",
    "custom-scaffold",
)

# Default emit set. Every schema-pinned emitter validates against its vendored
# upstream schema; the schema-free emitters (schedule/policies) are structural.
#
# - odcs         → bitol-io/open-data-contract-standard v3.1.0 or v3.2.0, conformant ✅
# - odps-bitol   → bitol-io/open-data-product-standard v1.0.0 or v1.1.0, conformant ✅
# - opds         → Open-Data-Product-Initiative/v4.1 or v4.2 (LF/ODPI OPDS). The
#                  emitter produces the conformant ``{schema, version, product}``
#                  shape of the version and validates against the vendored
#                  ``providers/opds/opds-schema-v<version>.0.json``, restored to the
#                  default set once that validation went green.
# - schedule     → DAG/flow files; shape is scheduler-specific not schema-pinned
# - policies     → compiled IAM bindings; shape is internal
# - spark        → each forge Spark build's job.json, the bytes OpenTofu uploads
#                  (nothing for a contract without one)
#
# Six of the eight emit keys are on by default; two are requested by name:
# - ``pyspark-schema`` (a PySpark ``StructType`` module per output port, ``fluid generate
#   pyspark-schema``'s): on by default it would fail stage 3 for every contract with a
#   column Spark has no type for, whether or not a Spark job reads the product;
# - ``custom-scaffold`` (the files the contract's ``extensions.customScaffold`` block
#   generates, through the optional custom-scaffold engine): the engine renders the
#   bundles' templates in this process, so it runs only where a pipeline names it, never
#   on a build (a pull request's, say) that never asked for the contract's bundles to run.
# Order matches ``EMIT_KEYS`` because ``parse_emit_set`` canonicalises every resolved set
# into ``EMIT_KEYS`` order — so ``parse_emit_set(None) == DEFAULT_EMIT``.
DEFAULT_EMIT: Tuple[str, ...] = (
    "odps-bitol",
    "odcs",
    "opds",
    "schedule",
    "policies",
    "spark",
)

# Emit keys auto-skipped purely on the basis of the build *pattern*.
#
# B6: this set is intentionally EMPTY. A reference-only build pattern
# (hybrid-reference / reference / external-reference) means the
# transformation *logic* is owned externally — it says nothing about the
# product's catalog schema, access policy, or orchestration. ``schedule``
# is gated separately (``orchestration.engine`` or a build trigger);
# ``policies`` emits a warned, empty bindings file when no access policy
# is declared. Previously this set was ``("schedule", "policies")``,
# which dropped both even when the contract explicitly requested them and
# genuinely declared an orchestration engine / access policy.
#
# Kept as a (now-empty) public name so callers / tests that import it
# still resolve, and so a future genuinely-pattern-dependent emit key has
# an obvious home.
REFERENCE_ONLY_SKIP: Tuple[str, ...] = ()


class FanoutError(Exception):
    """Raised when an emit step fails. ``key`` carries the responsible emit key.

    ``code`` is the stable error code ``fluid generate artifacts`` reports for it (the
    ``_error_catalog`` event), when the failure has one of its own; ``None`` reports the
    generic ``generate_artifacts_failed``. ``context`` adds fields to the report.
    """

    def __init__(
        self,
        message: str,
        *,
        key: Optional[str] = None,
        code: Optional[str] = None,
        context: Optional[Mapping[str, Any]] = None,
    ):
        super().__init__(message)
        self.key = key
        self.code = code
        self.context: Dict[str, Any] = dict(context or {})


# ---------------------------------------------------------------------------
# Bundle input handling
# ---------------------------------------------------------------------------


def _is_tgz_input(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".tgz") or name.endswith(".tar.gz")


def _safe_tar_members(tar: tarfile.TarFile, dest: Path):
    """Filter tar members to prevent path-traversal via ``../`` entries
    or absolute paths, even though ``validate_manifest`` has already
    attested the content.

    Bandit B202 flags unconditional ``tar.extractall`` on the grounds
    that tar entries can escape the destination via ``../`` or
    absolute paths. We trust bundle bytes post-``validate_manifest``
    (SHA-256 merkle root match), but defence-in-depth is cheap:
    reject any member whose resolved path is outside ``dest``.

    Yields the subset of ``tar.getmembers()`` safe to extract.
    """
    dest_resolved = dest.resolve()
    for member in tar.getmembers():
        # Reject absolute paths + parent refs before resolution —
        # ``Path.resolve()`` itself won't catch symlink-based traversal.
        if member.name.startswith("/") or ".." in Path(member.name).parts:
            raise FanoutError(
                f"bundle tar entry escapes destination: {member.name!r} "
                f"(absolute path or ``..`` parent reference rejected)",
                key=None,
            )
        # Reject symlink / hardlink / device members outright. A link whose
        # ``linkname`` escapes ``dest`` is a traversal primitive the
        # name-based checks above do not catch. PEP 706's ``data`` filter
        # rejects these too; we do it explicitly so the guarantee holds on
        # every supported Python regardless of the tarfile filter default.
        if member.issym() or member.islnk():
            raise FanoutError(
                f"bundle tar entry is a link, which is not permitted: "
                f"{member.name!r} -> {member.linkname!r}",
                key=None,
            )
        if member.ischr() or member.isblk() or member.isfifo():
            raise FanoutError(
                f"bundle tar entry is a special device file, not permitted: {member.name!r}",
                key=None,
            )
        target = (dest / member.name).resolve()
        if not str(target).startswith(str(dest_resolved) + os.sep) and target != dest_resolved:
            raise FanoutError(
                f"bundle tar entry resolves outside destination: {member.name!r} → {target}",
                key=None,
            )
        yield member


def _extract_bundle(tgz_path: Path, dest: Path) -> Path:
    """Extract ``contract.resolved.yaml`` + any ``sources/`` from a Phase-2
    bundle into ``dest``. Re-verifies the MANIFEST first so stage 3 can't
    be fed a tampered bundle, AND filters tar members to reject any
    path that escapes ``dest`` (defence-in-depth — bundle contents are
    already content-attested by ``validate_manifest``, but rejecting
    ``../`` / absolute-path members costs ~5 lines and eliminates
    Bandit B202 as a standing HIGH finding).

    Returns the path to ``contract.resolved.yaml`` within ``dest``.
    """
    validate_manifest(tgz_path)  # tamper gate — raises on mismatch
    with tarfile.open(tgz_path, "r:gz") as tar:
        # ``_safe_tar_members`` filters out any member that would
        # land outside ``dest`` after resolution. Combined with the
        # MANIFEST SHA-256 attestation, this covers both tampered-
        # bytes and legitimate-bytes-with-malicious-paths threats.
        tar.extractall(dest, members=_safe_tar_members(tar, dest))
    contract_path = dest / "contract.resolved.yaml"
    if not contract_path.exists():
        raise FanoutError(
            f"bundle missing contract.resolved.yaml: {tgz_path}",
            key=None,
        )
    return contract_path


# ---------------------------------------------------------------------------
# Reference-only detection (honors Phase 0's _contract_is_reference_only)
# ---------------------------------------------------------------------------


def _contract_is_reference_only(contract_path: Path) -> bool:
    """Parse the contract; True if any build is a reference build
    (``util.contract.build_pattern``)."""
    try:
        # Composed, so a build that lives in a fragment counts too.
        contract = _load_contract(contract_path)
    except FanoutError:
        return False
    builds = contract.get("builds")
    if not isinstance(builds, list):
        return False
    for build in builds:
        if isinstance(build, dict) and build_pattern(build) in REFERENCE_PATTERNS:
            return True
    return False


def _load_schedule_contract(
    contract_path: Path, overlay_env: Optional[str], logger: logging.Logger
) -> Optional[Dict[str, Any]]:
    """The contract as ``fluid generate schedule`` will see it, or ``None``.

    Loaded through the same loader (overlay, ``$ref`` resolution and alias
    normalisation included) so the gate below and the renderer agree on
    which builds carry a trigger. ``None`` only when the contract file itself
    cannot be read; ``run_fanout`` then reports the unreadable file, as every
    other emitter does. A contract that reads
    but will not load, a malformed overlay above all, raises: skipping would
    drop the schedule while stage 3 reported success, and ``fluid apply
    --env`` fails on the same overlay.
    """
    from fluid_build._contract_loader import load_contract_with_overlay

    try:
        contract = load_contract_with_overlay(str(contract_path), overlay_env, logger)
    except Exception as exc:  # noqa: BLE001 - any loader failure fails the schedule emit
        if _file_fault(_root_error(contract_path)) in (_UNREADABLE, _UNPARSED):
            return None
        with_env = f" with --env {overlay_env}" if overlay_env else ""
        raise FanoutError(
            f"cannot load the contract for schedule artifacts{with_env}: {exc}",
            key="schedule",
        ) from exc
    return contract if isinstance(contract, dict) else None


def _orchestration_engine(contract: Dict[str, Any]) -> str:
    orchestration = contract.get("orchestration")
    if not isinstance(orchestration, dict):
        return ""
    engine = orchestration.get("engine")
    return str(engine).strip() if engine else ""


_SCHEDULE_SKIP_HINTS = {
    "generate_artifacts_skip_schedule_engine_none": "orchestration.engine is none",
    "generate_artifacts_skip_schedule_no_engine": (
        "contract has no orchestration.engine and no build declares "
        "execution.trigger.schedule; add either to emit DAG/flow artifacts"
    ),
    "generate_artifacts_skip_schedule_unreadable": "the contract file could not be read",
}


def _declares_overlays(contract_path: Path) -> bool:
    """True when overlay files sit where the loader looks for them without
    knowing the env: ``overlays/`` beside the contract, or
    ``<contract stem>.<env>.yaml`` siblings."""
    suffixes = (".yaml", ".yml", ".json")
    overlays = contract_path.parent / "overlays"
    try:
        if overlays.is_dir() and any(p.suffix in suffixes for p in overlays.iterdir()):
            return True
        prefix = contract_path.stem + "."
        return any(
            p.name.startswith(prefix) and p.suffix in suffixes and p.name != contract_path.name
            for p in contract_path.parent.iterdir()
        )
    except OSError:
        return False


def _schedule_skip_reason(contract: Optional[Dict[str, Any]]) -> Optional[str]:
    """``None`` when the contract gets schedule artifacts, else the skip event.

    The rule: an ``orchestration.engine`` emits (``none`` opts out), and so
    does a contract with no engine whose builds declare
    ``execution.trigger.schedule``; Airflow renders those. Anything else has
    nothing to schedule, and hard-failing on it would block stage 3 for the
    hello-world / local-dev majority of products.
    """
    if contract is None:
        return "generate_artifacts_skip_schedule_unreadable"
    engine = _orchestration_engine(contract)
    if engine == "none":
        return "generate_artifacts_skip_schedule_engine_none"
    if engine:
        return None
    from fluid_build.schedulers.airflow.fluid_apply import has_scheduled_builds

    if has_scheduled_builds(contract, maintenance=True):
        return None
    return "generate_artifacts_skip_schedule_no_engine"


# ---------------------------------------------------------------------------
# Emit-set parsing
# ---------------------------------------------------------------------------


def parse_emit_set(
    raw: Optional[str],
    *,
    reference_only: bool,
    logger: logging.Logger,
) -> List[str]:
    """Parse ``--emit`` csv and validate keys.

    Returns the resolved emit list in canonical order.

    B6: the build pattern (``reference_only``) no longer strips any emit
    key — ``REFERENCE_ONLY_SKIP`` is empty. ODCS/ODPS (schema),
    ``policy`` (access control) and ``schedule`` (orchestration) are all
    independent of where the transformation logic lives. ``schedule`` is
    gated separately inside ``run_fanout`` (``_schedule_skip_reason``).
    The ``reference_only`` parameter is retained for API stability and to
    give a future genuinely-pattern-dependent emit key a place to hook.
    """
    if raw is None or raw.strip() == "":
        requested: List[str] = list(DEFAULT_EMIT)
    else:
        requested = [part.strip() for part in raw.split(",") if part.strip()]

    # ``odps`` is a DEPRECATED letter-swap alias of the canonical ``opds`` key —
    # both target the LF/ODPI Open Data Product Specification v4.1. Rewrite it to
    # ``opds`` (with a one-time warning) BEFORE the unknown-key check so pre-rename
    # ``--emit odps`` callers keep working and never emit to a separate subdir.
    # ``odps-bitol`` is a distinct key (Bitol's Open Data Product Standard) and is
    # deliberately left untouched.
    if "odps" in requested:
        logger.warning(
            "deprecated_emit_key",
            extra={
                "alias": "odps",
                "canonical": "opds",
                "note": (
                    "--emit odps is a deprecated alias of --emit opds (the "
                    "Open Data Product Specification v4.1); resolving to opds. "
                    "Bitol's Open Data Product Standard is --emit odps-bitol."
                ),
            },
        )
        requested = ["opds" if k == "odps" else k for k in requested]

    # dbt check — fail loud with actionable fix.
    if "dbt" in requested:
        raise FanoutError(
            "--emit dbt is not a catalog artifact: dbt projects are execution "
            "artifacts and stay in the product's own repo. Use "
            "`fluid generate speed-transformation` to emit a dbt project into "
            "your code repo, then reference it from the contract via "
            "transformation.dbt.project_dir.",
            key="dbt",
        )

    # Unknown-key check.
    unknown = [k for k in requested if k not in EMIT_KEYS]
    if unknown:
        raise FanoutError(
            f"unknown --emit keys: {sorted(unknown)}. Valid: {sorted(EMIT_KEYS)}",
            key=unknown[0],
        )

    # Auto-skip for reference-only.
    if reference_only:
        dropped = [k for k in requested if k in REFERENCE_ONLY_SKIP]
        if dropped:
            logger.info(
                "generate_artifacts_skip_reference_only",
                extra={"dropped": dropped},
            )
            requested = [k for k in requested if k not in REFERENCE_ONLY_SKIP]

    # De-dup while preserving canonical order (EMIT_KEYS).
    requested_set = set(requested)
    return [k for k in EMIT_KEYS if k in requested_set]


# ---------------------------------------------------------------------------
# Per-emit-key helpers — all delegate to existing emitters
# ---------------------------------------------------------------------------


def _slug_from_contract(contract: Dict[str, Any]) -> str:
    """Derive a filesystem-safe product slug from the contract for file names.

    Matches the Phase-2 bundle's default-filename convention so artifact
    files line up with the bundle they came from.
    """
    raw = contract.get("id") or contract.get("name") or "contract"
    return _slug(str(raw))


def _bundle_env(bundle: Path) -> Optional[str]:
    """The environment a bundle was built for, or ``None`` for a contract or an unreadable one."""
    from fluid_build.forge.core.bundle import read_bundle_source

    try:
        source = read_bundle_source(bundle) or {}
    except Exception:  # noqa: BLE001 - the environment only labels the attribution block
        return None
    return str(source["env"]) if source.get("env") else None


_UNREADABLE, _UNPARSED, _DUPLICATE_KEY, _NOT_A_MAPPING = range(1, 5)


def _root_error(contract_path: Path) -> Optional[Exception]:
    """Why the contract file itself does not load, its refs aside; ``None`` when it does."""
    from fluid_build.loader import load_contract_fields

    try:
        load_contract_fields(contract_path)  # no fields: the file alone, nothing composed
    except Exception as exc:  # noqa: BLE001 - classified by the caller
        return exc
    return None


def _file_fault(exc: Optional[Exception]) -> Optional[int]:
    """What kind of :func:`_root_error` ``exc`` is, by the error the loader wraps."""
    if exc is None:
        return None
    cause = exc.__cause__ or exc
    if isinstance(cause, OSError):
        return _UNREADABLE
    if isinstance(cause, DuplicateKeyError):
        return _DUPLICATE_KEY
    if "root must be an object" in str(cause):  # the loader's own refusal
        return _NOT_A_MAPPING
    return _UNPARSED


def _load_contract(contract_path: Path) -> Dict[str, Any]:
    """The contract every emitter exports, read as the composition reads it.

    A key written twice is refused, as ``validate``, ``plan`` and ``bundle``
    refuse it: read with PyYAML's last-wins, a second ``accessPolicy`` would be
    the one exported while every other command refused the file. The error is a
    :class:`FanoutError` naming the line. A contract this Forge does not know is
    refused as every command that acts refuses it.
    """
    from fluid_build._contract_loader import refuse_unknown_contract
    from fluid_build.loader import compose_contract

    try:
        document = compose_contract(contract_path).document
    except Exception as exc:  # noqa: BLE001 - every emitter reports a FanoutError
        # FanoutError is what `fluid generate artifacts` reports; anything else
        # ends as an unhandled exception.
        fault = _file_fault(_root_error(contract_path))
        if fault == _NOT_A_MAPPING:
            said = "did not parse as a mapping"
        elif fault == _UNREADABLE:
            said = f"could not be read: {exc}"
        elif fault is not None:
            said = f"did not parse: {exc}"
        else:
            said = f"could not be composed: {exc}"
        raise FanoutError(f"contract at {contract_path} {said}", key=None) from exc
    if not document:  # an empty file is an empty mapping to the loader
        raise FanoutError(
            f"contract at {contract_path} did not parse as a mapping: it is empty", key=None
        )
    refuse_unknown_contract(document)
    return document


def _emit_opds(
    contract_path: Path,
    out_dir: Path,
    logger: logging.Logger,
    version: Optional[str] = None,
    odcs_version: Optional[str] = None,
) -> List[Path]:
    """Emit the LF/ODPI OPDS document (``opds/<slug>.opds.json``), ``version`` 4.1 or 4.2.

    Routes through ``generate_standard._write_odps_document`` (the LF/ODPI Open Data
    Product Specification exporter). The on-disk file is the bare
    ``{schema, version, product}`` document, which stage-4 ``validate artifacts``
    checks against the vendored OPDS schema of the version it declares. A 4.2 document
    names the ODCS version (``odcs_version``) of the contract of each data access profile.
    """
    from fluid_build.cli.generate_standard import _write_odps_document
    from fluid_build.providers.opds.opds import OdpsProvider

    contract = _load_contract(contract_path)
    slug = _slug_from_contract(contract)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{slug}.opds.json"
    provider = OdpsProvider(version=version, odcs_version=odcs_version)
    _write_odps_document(provider, str(contract_path), None, str(out), logger)
    return [out]


def _emit_odps_bitol(
    contract_path: Path,
    out_dir: Path,
    logger: logging.Logger,
    api_version: Optional[str] = None,
    odcs_version: Optional[str] = None,
) -> List[Path]:
    """Emit a complete Bitol ODPS bundle (``api_version`` v1.0.0 or v1.1.0): 1 product + N
    sibling ODCS, written at ``odcs_version``.

    Uses ``BitolOdpsProvider.render(out_dir=...)`` directly so the bundle
    is self-contained inside ``odps-bitol/`` — every ``contractId`` in the
    product file resolves to a sibling ``<contractId>.odcs.yaml`` in the
    same directory. This means ``--emit odps-bitol`` alone produces a
    usable Bitol bundle; you no longer need ``--emit odps-bitol,odcs``
    just to avoid dangling ``contractId`` references.

    ``_emit_odcs`` still emits per-port ODCS to ``odcs/`` for the
    catalog-fanout consumer that prefers one-format-per-subdir layout.
    """
    from fluid_build.providers.odps_standard import BitolOdpsProvider

    contract = leave_out_extensions(_load_contract(contract_path), "The ODPS export")

    # No ``mkdir`` here: the provider's own bundle writer creates ``out_dir``
    # when it has something to write into it. Creating it first left an empty
    # ``<out>/odps-bitol/`` behind whenever the render refused — a
    # contract-id collision, say — while ``fluid odps export --out-dir``
    # leaves nothing at all, and the two should agree on what a refused export
    # looks like on disk. Cleaning up afterwards would have to tell an empty
    # directory we made from one the caller already had.
    provider = BitolOdpsProvider(api_version=api_version, odcs_version=odcs_version)
    bundle = provider.render(contract, out_dir=out_dir, fmt="yaml")

    # Filenames must be derived through the SAME helper the provider writes
    # with, or a sanitised stem (from a hostile or foreign id) makes these
    # paths miss the real files: the .exists() guards would then silently
    # drop them from the manifest and skip the integrity gate.
    from fluid_build.providers._path_safety import safe_filename_stem

    written: List[Path] = []
    product = bundle.get("product") or {}
    product_stem = safe_filename_stem(product.get("id") or product.get("name"), "product")
    product_path = out_dir / f"{product_stem}.odps.yaml"
    if product_path.exists():
        written.append(product_path)
    for contract_id in bundle.get("contracts") or {}:
        sibling = out_dir / f"{safe_filename_stem(contract_id, 'contract')}.odcs.yaml"
        if sibling.exists():
            written.append(sibling)
    return written


def _emit_odcs(
    contract_path: Path,
    out_dir: Path,
    logger: logging.Logger,
    odcs_version: Optional[str] = None,
) -> List[Path]:
    """ODCS is per-port: one file per ``exposes[]`` entry, written at ``odcs_version``. Use
    the provider directly rather than the CLI shim so we control output paths exactly."""
    from fluid_build.providers.odcs.odcs import OdcsProvider

    contract = leave_out_extensions(_load_contract(contract_path), "The ODCS export")
    # No ``mkdir`` here either, for the reason given in ``_emit_odps_bitol``:
    # the per-port writer creates the directory as it writes the first file,
    # so a refused render leaves nothing behind.
    # Same shared-helper derivation as the writer, so a sanitised exposeId
    # still yields the real path rather than a phantom one the manifest
    # would later fail to hash.
    from fluid_build.providers._path_safety import safe_filename_stem

    provider = OdcsProvider(version=odcs_version)
    results = provider.render_all_ports(contract, out_dir=out_dir, fmt="yaml")
    return [
        out_dir / f"{safe_filename_stem(f'product.odcs.{eid}', 'product.odcs')}.yaml"
        for eid, _odcs in results
    ]


def _emit_schedule(
    contract_path: Path,
    out_dir: Path,
    logger: logging.Logger,
    *,
    contract: Optional[Dict[str, Any]] = None,
    overlay_env: Optional[str] = None,
    env: Optional[str] = None,
    dag_contract_path: Optional[str] = None,
    warn_no_env: bool = False,
    task_flags: Optional[Any] = None,
    task_plan: Optional[Any] = None,
) -> List[Path]:
    """DAG/flow emission via ``generate schedule`` into ``<out>/schedule/<product-id>[__<env>]/``.

    ``env`` is the ``--env`` a ``fluid apply`` DAG passes on every run.
    ``overlay_env`` is the overlay applied while rendering: the same env for a
    raw contract, ``None`` for a bundle, which stage 1 already overlaid.
    ``dag_contract_path`` is the contract's path relative to
    ``$FLUID_PROJECT_DIR`` on the worker. ``contract`` is the already-loaded
    contract (:func:`_load_schedule_contract`), when the caller has it.
    ``warn_no_env`` asks for a warning when ``fluid apply`` DAGs are rendered
    with no ``--env`` although the input may have been meant for one.
    ``task_flags`` are the raw ``--task-*`` flags and ``task_plan`` the plan made from them and
    the contract's ``taskRunner`` blocks (:func:`generate_schedule.task_plan_or_exit`), which makes
    each ``fluid apply`` task a container or a pod; without a plan ``generate schedule`` makes
    it, from the same flags. A schedule that is not made of those DAGs refuses a plan with a
    runner.
    """
    from fluid_build.cli import generate_schedule
    from fluid_build.schedulers.airflow import fluid_apply

    if contract is None:
        contract = _load_schedule_contract(contract_path, overlay_env, logger)
    if contract is None:
        raise FanoutError(f"cannot read the contract at {contract_path}", key="schedule")
    raw_id: Any = contract.get("id")
    try:
        product_id = fluid_apply.validate_id(raw_id, kind="contract.id")
    except fluid_apply.ScheduleRenderError as exc:
        raise FanoutError(f"cannot scope schedule artifacts: {exc}", key="schedule") from exc

    apply_dags = fluid_apply.uses_fluid_apply_dags(contract, engine=_orchestration_engine(contract))
    if task_plan is not None and task_plan.active and not apply_dags:
        raise FanoutError(
            f"{task_plan.describe()} sets how the Airflow fluid apply DAGs run their "
            "builds, and this contract's schedule is not made of them (it names another "
            "scheduler or declares orchestration.tasks): drop the --task-* flags",
            key="schedule",
        )
    if apply_dags and warn_no_env and env is None:
        logger.warning(
            "generate_artifacts_schedule_env_defaulted",
            extra={
                "hint": (
                    "no --env and no FLUID_ENV: every scheduled run applies the base "
                    "contract with no overlay. Pass --env (or set FLUID_ENV) to the env "
                    "the pipeline applies with, or --env '' to confirm none"
                ),
            },
        )
    if dag_contract_path is None:
        if apply_dags:
            logger.warning(
                "generate_artifacts_schedule_contract_path_defaulted",
                extra={
                    "contract_path": fluid_apply.DEFAULT_CONTRACT_PATH,
                    "hint": (
                        "the input does not say where the contract lives in the project; "
                        "pass --contract-path with its path relative to the project directory"
                    ),
                },
            )
        dag_contract_path = fluid_apply.DEFAULT_CONTRACT_PATH

    # One directory per product and env: stage 11 (``schedule-sync``, default
    # ``--delete-scope product``) mirrors it into the same-named directory of
    # the scheduler's DAG root, so deleting stale DAGs never reaches another
    # product's files there, nor the same product's DAGs for another env (an
    # aws and a gcp pipeline syncing to one Airflow). ``<product>`` with no
    # env, ``<product>__<env>`` with one.
    scope_dir = out_dir / fluid_apply.schedule_scope_for(product_id, env or None)
    scope_dir.mkdir(parents=True, exist_ok=True)
    raw_flags = {
        k: v
        for k, v in (vars(task_flags) if task_flags is not None else {}).items()
        if k.startswith("task_") and k not in ("task_runner", "task_plan")
    }
    args = argparse.Namespace(
        contract=str(contract_path),
        env=overlay_env,
        dag_env=env,
        dag_contract_path=dag_contract_path,
        **raw_flags,
        task_plan=task_plan,
        scheduler=None,
        output=str(scope_dir),
        overwrite=True,
        list_schedulers=False,
        verbose=False,
    )
    rc = generate_schedule.run(args, logger)
    if rc != 0:
        raise FanoutError(
            f"generate schedule failed (exit {rc})",
            key="schedule",
        )
    files = sorted(p for p in out_dir.rglob("*") if p.is_file())
    if not files:
        # Nothing to schedule after all: leave no empty product directory
        # for stage 11 to mirror (and so empty) at the scheduler.
        shutil.rmtree(out_dir)
    return files


def _refuse_unkept_rules(contract_path: Path) -> None:
    """A Lakekeeper grant past a rule on rows or columns is refused before anything under
    ``--out`` changes (:mod:`fluid_build.policy.unkept_rules`). Every other error is the
    emitters' to report."""
    from fluid_build.policy import unkept_rules

    contract = _load_contract(contract_path)
    if not unkept_rules.may_refuse(contract):
        return
    from fluid_build.policy.compiler import compile_policy

    try:
        compile_policy(contract)
    except unkept_rules.UnkeptRuleError as exc:
        raise FanoutError(str(exc), key="policies") from exc


def _restrictions_out(expose: Mapping[str, Any], expose_id: Any) -> List[Any]:
    """The expose's column restrictions as ``bindings.json`` carries them, which holds no
    schema: an entry that selects its columns by tag (``tag: pii``) is written with the
    columns the tag selects beside it, so a reader of ``columns`` sees the columns it covers.
    An entry whose columns cannot be told fails the step (:class:`FanoutError`): written as it
    is, a reader would take it to restrict no column."""
    from fluid_build.policy.column_selection import ColumnSelectionError, restriction_selections

    try:
        selections = restriction_selections(expose)
    except ColumnSelectionError as exc:
        raise FanoutError(
            f"exposes[{expose_id}].policy.authz.{exc.reason}. {exc.fix}", key="policies"
        ) from None
    out: List[Any] = []
    for written, columns in selections:
        restriction = dict(written)
        if "tag" in restriction:
            restriction["columns"] = list(columns)
        out.append(restriction)
    return out


def _expose_level_policies(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Harvest per-expose governance policy from the contract (B7).

    ``policy-compile`` only compiles the contract-level ``accessPolicy``
    into provider IAM bindings — it never looks at the *expose-level*
    ``exposes[].policy`` block. As a result the emitted ``bindings.json``
    silently dropped authorization (``authz.readers/writers/
    columnRestrictions``), column-level access control, privacy masking
    (``privacy.masking``) and row-level security (``privacy.rowLevelPolicy``).

    Downstream policy enforcement (catalog publish, ``policy-apply``)
    needs these. This collects them, per expose, into a structure that is
    attached alongside the IAM ``bindings`` array.

    Returns one entry per expose that declares a non-empty ``policy``;
    exposes without a policy block are skipped.
    """
    out: List[Dict[str, Any]] = []
    exposes = contract.get("exposes")
    if not isinstance(exposes, list):
        return out

    for expose in exposes:
        if not isinstance(expose, dict):
            continue
        policy = expose.get("policy")
        if not isinstance(policy, dict) or not policy:
            continue

        expose_id = expose.get("exposeId") or expose.get("id")
        entry: Dict[str, Any] = {"exposeId": expose_id}

        # Physical resource the policy applies to — lets policy-apply bind
        # the masking / row-level rules to a concrete table.
        binding = expose.get("binding")
        if isinstance(binding, dict):
            entry["platform"] = binding.get("platform")
            location = binding.get("location")
            if isinstance(location, dict):
                entry["location"] = location

        if policy.get("classification") is not None:
            entry["classification"] = policy["classification"]

        # Authorization: readers / writers / column restrictions.
        authz = policy.get("authz")
        if isinstance(authz, dict) and authz:
            authz_out: Dict[str, Any] = {}
            for key in ("readers", "writers"):
                val = authz.get(key)
                if val:
                    authz_out[key] = val
            if authz.get("columnRestrictions"):
                authz_out["columnRestrictions"] = _restrictions_out(expose, expose_id)
            if authz_out:
                entry["authz"] = authz_out

        # Privacy: column masking + row-level security predicate.
        privacy = policy.get("privacy")
        if isinstance(privacy, dict) and privacy:
            privacy_out: Dict[str, Any] = {}
            masking = privacy.get("masking")
            if masking:
                privacy_out["masking"] = masking
            row_level = privacy.get("rowLevelPolicy")
            if row_level:
                privacy_out["rowLevelPolicy"] = row_level
            if privacy_out:
                entry["privacy"] = privacy_out

        # Only emit when something governance-relevant was actually found
        # (an entry with just exposeId + location carries no policy).
        if any(k in entry for k in ("classification", "authz", "privacy")):
            out.append(entry)

    return out


def _emit_policies(contract_path: Path, out_dir: Path, logger: logging.Logger) -> List[Path]:
    from fluid_build.cli import policy_compile

    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "bindings.json"
    args = argparse.Namespace(
        contract=str(contract_path),
        env=None,
        out=str(out),
    )
    rc = policy_compile.run(args, logger)
    if rc != 0:
        raise FanoutError(
            f"policy-compile failed (exit {rc})",
            key="policies",
        )

    # B7: policy-compile emits only contract-level accessPolicy → IAM
    # bindings. Augment the file in place with the expose-level
    # governance policy (authz / columnRestrictions / masking /
    # rowLevelPolicy) so downstream policy enforcement sees the full
    # picture. Read-modify-write keeps the file a single JSON document
    # the MANIFEST hashes over.
    try:
        with open(out, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, dict):
            payload = {"bindings": [], "warnings": []}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("generate_artifacts_policy_reread_failed: %s", exc)
        payload = {"bindings": [], "warnings": []}

    contract = _load_contract(contract_path)
    expose_policies = _expose_level_policies(contract)
    payload["exposePolicies"] = expose_policies
    logger.info(
        "generate_artifacts_policy_expose_level",
        extra={"count": len(expose_policies)},
    )

    # Re-write deterministically (sorted keys, trailing newline) so two
    # runs produce byte-identical output for the stage-4 SHA-256 gate.
    write_text(out, json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    return [out]


#: What a job.json holds where its bucket is the account's shared one
#: (``<account>-fluid-data``): OpenTofu writes the deploying account's id there at
#: apply, as it writes the MSK broker list over the compiler's
#: ``MSK_BROKERS_PLACEHOLDER``. The IaC emitter shows the account the same way.
SPARK_ACCOUNT_PLACEHOLDER = "<account>"


def _emit_spark(
    source: Path, out_dir: Path, logger: logging.Logger, *, overlay_env: Optional[str] = None
) -> List[Path]:
    """Each forge Spark build's ``job.json`` at ``spark/<build id>/job.json``.

    The bytes are the compiler's (``spark/compiler.py::compile_job_config``,
    ``SparkJob.text``) for the contract as ``fluid generate iac`` and ``fluid
    apply`` read it (aliases normalised, ``{{ env.* }}`` resolved): the object
    OpenTofu uploads to ``_fluid/spark/<product>/<build>/job.json``
    (``iac/providers/aws_ingest.py``), so the MANIFEST hash is the hash of the
    deployed config. Two values only ``tofu apply`` knows stay placeholders:
    :data:`SPARK_ACCOUNT_PLACEHOLDER` for an account-bucket warehouse and the
    compiler's MSK broker placeholder for a source named by its cluster ARN; each
    such build is logged. ``source`` is the fanout's input (a bundle or a
    contract). What the OpenTofu module refuses to upload is refused here too: two
    builds writing one file, and a config holding ``${``. The operator's upload
    policies (contract SQL, hosts) are not applied: ``fluid validate`` reports
    them and ``fluid apply`` enforces them.
    """
    from fluid_build.spark.compiler import MSK_BROKERS_PLACEHOLDER

    written: List[Path] = []
    for bid, job in _spark_jobs(source, overlay_env, logger):
        # compile_job_config accepts only an id of letters, digits, _ and -.
        path = out_dir / bid / "job.json"
        write_bytes(path, job.text.encode("utf-8"))
        written.append(path)
        deferred = [
            label
            for token, label in (
                (SPARK_ACCOUNT_PLACEHOLDER, "the deploying account"),
                (MSK_BROKERS_PLACEHOLDER, "the MSK broker list"),
            )
            if token in job.text
        ]
        if deferred:
            logger.info(
                "generate_artifacts_spark_apply_time_values",
                extra={"build": bid, "values": deferred, "digest": job.digest},
            )
    return written


def _spark_jobs(
    source: Path, overlay_env: Optional[str], logger: logging.Logger
) -> List[Tuple[str, SparkJob]]:
    """``(build id, SparkJob)`` for each forge Spark build, all checked before any is written."""
    # The pair ``fluid generate iac`` loads its contract with, so the bytes are its own.
    from fluid_build.cli._common import (
        load_contract_with_overlay,
        resolve_env_templates_in_contract,
    )
    from fluid_build.spark.compiler import (
        MSK_BROKERS_PLACEHOLDER,
        spark_builds,
        text_column_warnings,
    )
    from fluid_build.streaming.compiler import managed_lane_enabled

    try:
        # ``generate artifacts`` runs where the bundle is built, which may not hold the
        # variables the deploy environment does (a Spark job's values known only at apply
        # time are deferred below); and it reads every contract's builds to find the Spark
        # ones. So an unset variable is left as written here (``unset="defer"``), not an error:
        # ``fluid apply`` renders the same contract strictly.
        contract = resolve_env_templates_in_contract(
            load_contract_with_overlay(str(source), overlay_env, logger), unset="defer"
        )
        if not managed_lane_enabled(contract):
            return []
        builds = spark_builds(contract)
    except Exception as exc:  # noqa: BLE001 - every emitter reports a FanoutError
        raise FanoutError(f"Spark builds of {source} could not be read: {exc}", key="spark")
    jobs = []
    seen: Dict[str, str] = {}
    for build in builds:
        bid = str(build.get("id"))
        job = _compile_spark_build(contract, build, bid)
        for line in text_column_warnings(contract, build):
            logger.warning(line)
        # One file per build on any file system, as the module keys one object per build.
        key = bid.casefold().replace("-", "_")
        if key in seen:
            raise FanoutError(
                f"Spark builds {seen[key]!r} and {bid!r} would write one job.json (ids that "
                "differ only in case or in '-' and '_' name one file); give each its own id",
                key="spark",
            )
        seen[key] = bid
        if "${" in _text_tofu_checks(job.config, MSK_BROKERS_PLACEHOLDER):
            raise FanoutError(
                f"Spark build {bid}: the job config holds '${{' from the contract, which the "
                "forge Spark runner refuses as an unresolved interpolation, so fluid apply "
                "uploads no config for it",
                key="spark",
            )
        jobs.append((bid, job))
    return jobs


def _compile_spark_build(
    contract: Mapping[str, Any], build: Mapping[str, Any], bid: str
) -> SparkJob:
    """The build's job as ``fluid apply`` compiles it, a compiler refusal as a FanoutError."""
    from fluid_build.spark.compiler import compile_job_config
    from fluid_build.spark.policy import SparkPolicyError

    try:
        return compile_job_config(
            contract,
            build,
            account_ref=SPARK_ACCOUNT_PLACEHOLDER,
            contract_sql_gate=False,
            host_gate=False,
        )
    except (ValueError, KeyError, TypeError, SparkPolicyError) as exc:
        message = str(exc)
        if not message.startswith(f"Spark build {bid}"):
            message = f"Spark build {bid}: {message}"
        raise FanoutError(message, key="spark") from exc


def _text_tofu_checks(config: Mapping[str, Any], brokers_placeholder: str) -> str:
    """The config text as the OpenTofu module checks it for ``${`` before the upload.

    The module fills the MSK broker list only where it belongs, an MSK cluster
    source's ``bootstrapServers`` (``aws_ingest.py::_job_content``): the
    placeholder anywhere else is a ``${`` it refuses.
    """
    checked = copy.deepcopy(dict(config))
    source = checked.get("source")
    if (
        isinstance(source, dict)
        and source.get("mskClusterArn")
        and source.get("bootstrapServers") == brokers_placeholder
    ):
        source["bootstrapServers"] = ""
    return json.dumps(checked, sort_keys=True, ensure_ascii=False)


def _clear_spark(directory: Path) -> None:
    """Remove the ``<build id>/job.json`` files an earlier fanout wrote, and nothing else.

    ``--out`` may name a directory that holds a ``spark/`` folder of its own (a
    project's Spark sources): only files of the shape this key writes are removed,
    then the directories left empty.
    """
    if not directory.is_dir() or directory.is_symlink():
        return
    for job in sorted(directory.glob("*/job.json")):
        if job.is_file() and not job.is_symlink() and not job.parent.is_symlink():
            job.unlink()
            if not any(job.parent.iterdir()):
                job.parent.rmdir()
    if not any(directory.iterdir()):
        directory.rmdir()


def _emit_pyspark_schema(source: Path, out_dir: Path, logger: logging.Logger) -> List[Path]:
    """A PySpark ``StructType`` module per output port at ``pyspark-schema/<port>_schema.py``.

    The modules ``fluid generate pyspark-schema`` writes, byte for byte: the contract is
    loaded as that command loads it (``source`` is the fanout's input, a bundle or a
    contract) and rendered, planned and written by the same functions
    (:mod:`fluid_build.spark.pyspark_schema`). The input already carries an ``--env``
    overlay (a raw contract with ``--env`` fans out through a bundle); ``$FLUID_ENV``, which
    the DAGs and Spark job configs follow, is not applied, so the modules describe the
    contract the run's ODCS describes. A file at a module's path that the emitter did not
    write, or a link, is left alone and refused, as the command refuses it. A port without
    ``contract.schema`` columns gets no module.
    """
    from fluid_build.cli._common import load_contract_with_overlay
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.spark import pyspark_schema

    key = "pyspark-schema"
    if out_dir.is_symlink():  # cleared when the run started; one planted since is refused
        raise FanoutError(f"{out_dir} is a link, so no module is written through it", key=key)
    try:
        contract = load_contract_with_overlay(str(source), None, logger)
        rendered = pyspark_schema.render_contract(contract)
    except UnsupportedBindingError as exc:
        raise FanoutError(
            str(exc),
            key=key,
            code="unsupported_binding",
            context={"kind": exc.kind, "remediation": list(exc.remediation)},
        ) from None
    except Exception as exc:  # noqa: BLE001 - every emitter reports a FanoutError
        raise FanoutError(
            f"the PySpark schema of {source} could not be rendered: {exc}", key=key
        ) from None
    planned = pyspark_schema.plan(rendered.modules, out_dir)
    _refuse_unowned_modules(planned)
    for module in rendered.modules:
        for warning in module.warnings:
            logger.warning("generate_artifacts_pyspark_schema_lossy: %s", warning)
    if rendered.skipped:
        logger.info(
            "generate_artifacts_pyspark_schema_no_columns: no module for the output port(s) "
            "without contract.schema columns: %s",
            ", ".join(rendered.skipped),
        )
    try:
        pyspark_schema.write(planned)
    except Exception as exc:  # noqa: BLE001 - every emitter reports a FanoutError
        raise FanoutError(
            f"the PySpark schema modules could not be written: {exc}", key=key
        ) from None
    return [item.path for item in planned]


def _refuse_unowned_modules(planned: Sequence[Any]) -> None:
    """Refuse the run when a module's path holds a file the emitter did not write.

    Another product's generated module never reaches this check: the fanout clears every
    generated module in ``pyspark-schema/`` first (see ``_clear_pyspark_schema``), so what
    is left at a module's path is a file the emitter did not write."""
    refused = [str(item.path) for item in planned if item.status == "foreign"]
    if refused:
        raise FanoutError(
            f"{', '.join(refused)}: a file at a module's path is not written by this emitter, "
            "so it is left alone",
            key="pyspark-schema",
            code="generate_pyspark_schema_foreign_file",
            context={"files": ", ".join(refused)},
        )


def _clear_pyspark_schema(directory: Path) -> None:
    """Remove the modules an earlier fanout wrote (files that start with the emitter's
    header line), and nothing else: not a link, not a file of the project's own.

    A link at the directory's own name is removed, never followed: the modules are written
    into ``<out>/pyspark-schema`` itself, so a link planted there would otherwise send them
    (and the replacement of a module it finds there) to wherever it points. Like every
    subdirectory of ``<out>``, it is one product's: another product's modules there are
    removed too, as its ``odcs/`` or ``schedule/`` would be."""
    from fluid_build.spark import pyspark_schema

    if directory.is_symlink():
        directory.unlink()
        return
    if not directory.is_dir():
        return
    for module in sorted(directory.glob(f"*{pyspark_schema.SUFFIX}.py")):
        if pyspark_schema.is_generated_module(module):
            module.unlink()
    if not any(directory.iterdir()):
        directory.rmdir()


def _scaffold_contract_dir(
    bundle_or_contract: Path,
    source_path: Optional[Path],
    contract_path: Optional[str],
) -> Tuple[Optional[Path], str]:
    """The directory the engine anchors a relative ``path:`` source at, or ``(None, why)``.

    The contract's own directory: a raw contract's, the raw contract a temporary ``--env``
    bundle was made from, a bundle's recorded source contract (``fluid bundle`` records
    it), else the ``--contract-path`` file when it exists here. ``None`` leaves the
    engine's default, the current directory.
    """
    if source_path is not None:
        return Path(source_path).resolve().parent, ""
    if not _is_tgz_input(bundle_or_contract):
        return Path(bundle_or_contract).resolve().parent, ""
    from fluid_build._contract_loader import resolve_source_contract

    recorded, why = resolve_source_contract(bundle_or_contract)
    if recorded is not None:
        return recorded.parent, ""
    if contract_path and Path(contract_path).is_file():
        return Path(contract_path).resolve().parent, ""
    return None, f"{bundle_or_contract} {why}" if why else str(bundle_or_contract)


def _emit_custom_scaffold(run: "_Inputs", out_dir: Path, logger: logging.Logger) -> List[Path]:
    """The files ``extensions.customScaffold`` generates, under ``custom-scaffold/``.

    Delegates to :mod:`fluid_build.forge.core.custom_scaffold_artifacts`, which runs the
    optional engine; this module only decides where the output and the contract are.
    """
    from fluid_build.forge.core import custom_scaffold_artifacts

    anchor = custom_scaffold_artifacts.ContractAnchor(
        *_scaffold_contract_dir(run.source, run.source_path, run.contract_path)
    )
    return custom_scaffold_artifacts.emit(
        _load_contract(run.resolved_contract),
        out_dir,
        logger,
        anchor=anchor,
        allow_change_request=run.allow_scaffold_on_change_request,
    )


def _note_unrequested_scaffold(
    resolved_contract: Path, emits: List[str], logger: logging.Logger
) -> None:
    """Say, in a run that did not name ``custom-scaffold``, that the contract declares a
    scaffold and how to generate it."""
    if "custom-scaffold" in emits:
        return
    from fluid_build.forge.core import custom_scaffold_artifacts

    try:
        declared = custom_scaffold_artifacts.scaffold_block(_load_contract(resolved_contract))
    except FanoutError:  # an unreadable contract is reported by the emitters that read it
        return
    if declared is not None:
        logger.info(
            "generate_artifacts_custom_scaffold_not_requested: the contract declares "
            "extensions.customScaffold; name custom-scaffold in --emit to generate it (its "
            "bundles' templates run in this process: name it where they are trusted)"
        )


_DISPATCH = {
    "odps-bitol": ("odps-bitol", _emit_odps_bitol),
    "odcs": ("odcs", _emit_odcs),
    "opds": ("opds", _emit_opds),
    "schedule": ("schedule", _emit_schedule),
    "policies": ("policy", _emit_policies),
    "spark": ("spark", _emit_spark),
    "pyspark-schema": ("pyspark-schema", _emit_pyspark_schema),
    "custom-scaffold": ("custom-scaffold", _emit_custom_scaffold),
}


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Inputs:
    """What one fanout run's emitters read besides their output directory."""

    #: The fanout's input, a bundle or a raw contract: what ``generate iac`` and
    #: ``generate pyspark-schema`` would be given.
    source: Path
    #: The contract file the catalog emitters read (a bundle's ``contract.resolved.yaml``).
    resolved_contract: Path
    overlay_env: Optional[str]
    env: Optional[str]
    dag_contract_path: Optional[str]
    schedule_contract: Optional[Dict[str, Any]]
    source_path: Optional[Path]
    contract_path: Optional[str]
    #: ``--allow-scaffold-on-change-request``: custom-scaffold runs on a change-request build.
    allow_scaffold_on_change_request: bool = False
    #: The raw ``--task-*`` flags, and the plan made from them and the contract's blocks: the
    #: schedule DAGs' tasks that run in an image.
    task_flags: Optional[Any] = None
    task_plan: Optional[Any] = None
    #: The version of each standard the catalog emitters write (:class:`StandardsVersions`).
    standards: Any = None


def _clear_outputs(out_dir: Path) -> None:
    """Remove what an earlier fanout wrote, so a stale file never survives into the MANIFEST.

    The caller owns ``out_dir``: only the subdirectories this module generates into are
    touched, and in ``spark/`` and ``pyspark-schema/`` only the files it writes there.
    """
    from fluid_build.forge.core import custom_scaffold_artifacts

    # First: it refuses a custom-scaffold/ that is a scaffold bundle, and nothing else may
    # have been removed by then.
    custom_scaffold_artifacts.clear(out_dir)
    for sub in ("odps", "odps-bitol", "odcs", "opds", "schedule", "policy"):
        target = out_dir / sub
        if target.exists():
            shutil.rmtree(target)
    _clear_spark(out_dir / "spark")
    _clear_pyspark_schema(out_dir / "pyspark-schema")


def _emit_key(key: str, subdir: Path, run: _Inputs, logger: logging.Logger) -> List[Path]:
    """Run the emitter of ``key`` into ``subdir``, with the inputs that emitter reads."""
    if key == "schedule":
        return _emit_schedule(
            run.resolved_contract,
            subdir,
            logger,
            contract=run.schedule_contract,
            overlay_env=run.overlay_env,
            env=run.env,
            dag_contract_path=run.dag_contract_path,
            task_flags=run.task_flags,
            task_plan=run.task_plan,
            # A bundle does not say whether stage 1 used an overlay.
            warn_no_env=_is_tgz_input(run.source) or _declares_overlays(run.source),
        )
    if key == "spark":
        # The original input: the contract as generate iac and apply load it.
        return _emit_spark(run.source, subdir, logger, overlay_env=run.overlay_env)
    if key == "pyspark-schema":
        # The original input too: the contract as `generate pyspark-schema` loads it.
        return _emit_pyspark_schema(run.source, subdir, logger)
    if key == "custom-scaffold":
        return _emit_custom_scaffold(run, subdir, logger)
    standards = run.standards or StandardsVersions()
    if key == "opds":
        return _emit_opds(
            run.resolved_contract,
            subdir,
            logger,
            version=standards.lf_version(),
            odcs_version=standards.odcs_version(),
        )
    if key == "odps-bitol":
        return _emit_odps_bitol(
            run.resolved_contract,
            subdir,
            logger,
            api_version=standards.bitol_version(),
            odcs_version=standards.odcs_version(),
        )
    if key == "odcs":
        return _emit_odcs(
            run.resolved_contract, subdir, logger, odcs_version=standards.odcs_version()
        )
    emit: Any = _DISPATCH[key][1]
    files: List[Path] = emit(run.resolved_contract, subdir, logger)
    return files


def project_relative_path(path: Path) -> Optional[str]:
    """``path`` relative to the current directory, as POSIX; ``None`` outside it.

    The default ``--contract-path`` of the schedule DAGs for a raw contract.
    """
    try:
        return Path(path).resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return None


def _plan_task_runners(
    flags: Optional[Any],
    contract: Optional[Dict[str, Any]],
    *,
    engine: str,
    env: Optional[str],
    emits_schedule: bool,
) -> Optional[Any]:
    """The plan of the ``--task-*`` flags and the contract's ``taskRunner`` blocks, made by the
    one planner ``generate schedule`` uses (:func:`generate_schedule.task_plan_or_exit`).

    Every emit set is planned: a flag that no runner of a scheduled build uses exits 2 (event
    ``generate_artifacts_invalid_task_runner``) when the emit set has no schedule, when the
    engine is ``none``, when nothing is scheduled, as it does for ``generate schedule``.
    A kind flag with no schedule to run it is a :class:`FanoutError` (exit 1), as before.
    """
    from fluid_build.cli import generate_schedule
    from fluid_build.cli._common import CLIError
    from fluid_build.schedulers.airflow import _container

    args = flags if flags is not None else argparse.Namespace()
    try:
        return generate_schedule.task_plan_or_exit(
            args,
            contract,
            "generate_artifacts_invalid_task_runner",
            engine=engine,
            env=env,
            emits_schedule=emits_schedule,
        )
    except CLIError as exc:
        no_place = (
            _container.TASK_KIND_NOT_SUPPORTED,
            _container.TASK_KIND_NOTHING_TO_SCHEDULE,
            _container.TASK_FLAGS_WITHOUT_SCHEDULE,
        )
        if exc.event in no_place and getattr(args, "task_kind", None):
            raise FanoutError(str(exc.context.get("error", exc.event)), key="schedule") from exc
        raise


def run_fanout(
    bundle_or_contract: Path,
    out_dir: Path,
    *,
    emit_raw: Optional[str],
    manifest_path: Optional[Path],
    logger: logging.Logger,
    env: Optional[str] = None,
    contract_path: Optional[str] = None,
    source_path: Optional[Path] = None,
    allow_scaffold_on_change_request: bool = False,
    task_flags: Optional[Any] = None,
    standards: Optional[StandardsVersions] = None,
) -> Dict[str, Any]:
    """Top-level orchestrator called from the ``generate-artifacts`` CLI.

    ``standards`` names the version of each standard the catalog emitters write; a version it
    leaves out is the newest this stage writes (see :class:`StandardsVersions`).

    Accepts either a bundle (.tgz) or a raw resolved contract (.yaml/.yml).
    Bundle input is extracted to a tmp dir + MANIFEST re-verified; raw-
    contract input is read directly (useful for iterating without
    re-bundling, but not the CI path).

    ``env`` and ``contract_path`` only shape the schedule emitter: the
    ``--env`` and the project-relative contract path each scheduled
    ``fluid apply`` run uses. ``None`` or ``""`` means no ``--env``; for
    ``None`` ("not given" rather than "none")
    ``generate_artifacts_schedule_env_defaulted`` is logged when the input is
    a bundle or the contract has overlays. ``contract_path`` defaults to the
    input's path relative to the current directory for a raw contract, and to
    ``contract.fluid.yaml`` (with a warning) for a bundle, which does not
    record where its contract lives. For a raw contract the schedule is also
    rendered with the ``env`` overlay applied, as ``fluid apply --env`` will
    see it; a bundle was overlaid by stage 1, so build it with the same env.

    ``source_path`` is the raw contract a ``.tgz`` input was made from
    (``generate artifacts --env`` on a raw contract fans out through a
    temporary bundle). It only supplies the default ``contract_path``, the
    way a raw-contract input does. A path derived like that is not held to
    the explicit ``contract_path`` check up front: only a schedule DAG
    carries it, and rendering one checks it.

    Returns a dict matching the on-disk MANIFEST.json written next to the
    artifacts (same schema Phase-2 bundle MANIFEST uses — callers can
    feed this to ``validate_manifest``-equivalent checks in stage 4).
    """
    bundle_or_contract = Path(bundle_or_contract)
    out_dir = Path(out_dir)
    if not bundle_or_contract.exists():
        raise FanoutError(
            f"input not found: {bundle_or_contract}",
            key=None,
        )

    # Both values end up in every schedule DAG (and ``env`` names an overlay
    # file), so refuse a bad one before anything is removed or written.
    from fluid_build.schedulers.airflow import fluid_apply

    try:
        if env:
            fluid_apply.validate_env_name(env)
        if contract_path is not None:
            contract_path = fluid_apply.validate_contract_path(contract_path)
    except fluid_apply.ScheduleRenderError as exc:
        raise FanoutError(str(exc), key="schedule") from exc

    dag_contract_path = contract_path
    if dag_contract_path is None:
        # A raw contract locates itself, as does the one a temporary --env
        # bundle came from; a bundle records no location. Outside the
        # project: None, defaulted below with a warning.
        source = source_path
        if source is None and not _is_tgz_input(bundle_or_contract):
            source = bundle_or_contract
        if source is not None:
            dag_contract_path = project_relative_path(source)
    overlay_env = None if _is_tgz_input(bundle_or_contract) else env

    # Extract bundle if applicable. ``resolved_contract`` is the file every
    # emitter reads (the extracted ``contract.resolved.yaml`` for a bundle).
    with tempfile.TemporaryDirectory(prefix="fluid-artifacts-") as tmpdir:
        if _is_tgz_input(bundle_or_contract):
            resolved_contract = _extract_bundle(bundle_or_contract, Path(tmpdir))
        else:
            resolved_contract = bundle_or_contract

        reference_only = _contract_is_reference_only(resolved_contract)
        emits = parse_emit_set(emit_raw, reference_only=reference_only, logger=logger)

        schedule_contract: Optional[Dict[str, Any]] = None
        schedule_skip: Optional[str] = None
        if "schedule" in emits:
            schedule_contract = _load_schedule_contract(resolved_contract, overlay_env, logger)
            schedule_skip = _schedule_skip_reason(schedule_contract)
            if schedule_skip == "generate_artifacts_skip_schedule_unreadable":
                # Raises the FanoutError every other emitter would; with
                # `--emit schedule` alone, skipping would report success.
                _load_contract(resolved_contract)
        # The plan comes before anything under out_dir changes, whatever the emit set holds: a
        # flag no runner uses, or a taskRunner block that cannot be honoured, exits 2 with the
        # earlier outputs in place.
        task_plan = _plan_task_runners(
            task_flags,
            schedule_contract,
            engine=_orchestration_engine(schedule_contract) if schedule_contract else "",
            env=env,
            emits_schedule="schedule" in emits,
        )
        if "schedule" in emits and schedule_skip is not None:
            logger.info(schedule_skip, extra={"hint": _SCHEDULE_SKIP_HINTS[schedule_skip]})
            emits = [k for k in emits if k != "schedule"]

        from fluid_build.forge.core import custom_scaffold_artifacts

        if custom_scaffold_artifacts.EMIT_KEY in emits and not allow_scaffold_on_change_request:
            # A change-request build is refused here, before anything under out_dir is
            # removed or written, so an earlier run's artifacts and MANIFEST stay as they
            # were (emit() checks again).
            custom_scaffold_artifacts.refuse_on_change_request(_load_contract(resolved_contract))
        if "schedule" in emits and schedule_contract is not None:
            # A task that asks for an approval: no schedule file waits for one.
            from fluid_build.schedulers._approval import ApprovalNotWaitedError, refuse_unapproved

            try:
                refuse_unapproved(schedule_contract)
            except ApprovalNotWaitedError as exc:
                raise FanoutError(str(exc), key="schedule") from exc
        if "policies" in emits:
            _refuse_unkept_rules(resolved_contract)
        # A version no exporter writes, named by an option or an environment pin, is refused
        # here as well (the CLI refuses it earlier, as a typed error), so an earlier run's
        # artifacts stay as they were.
        (standards or StandardsVersions()).check(emits)
        # The checks that need no engine are behind us: from here on, out_dir changes (a
        # refusal by the engine itself, or a failure while it runs, comes after the clear).
        _clear_outputs(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        run = _Inputs(
            source=bundle_or_contract,
            resolved_contract=resolved_contract,
            overlay_env=overlay_env,
            env=env,
            dag_contract_path=dag_contract_path,
            schedule_contract=schedule_contract,
            source_path=source_path,
            contract_path=contract_path,
            allow_scaffold_on_change_request=allow_scaffold_on_change_request,
            task_flags=task_flags,
            task_plan=task_plan,
            standards=standards,
        )
        written: List[Path] = []
        for key in emits:
            written.extend(_emit_key(key, out_dir / _DISPATCH[key][0], run, logger))
        _note_unrequested_scaffold(resolved_contract, emits, logger)
        # Inside the block: the resolved contract is a temporary file a bundle input removes on
        # exit. Function-local import: the block builds from the IaC emitters.
        from fluid_build.attribution.block import build_attribution_block
        from fluid_build.cli._common import contract_for_attribution
        from fluid_build.cli.bundle import bundle_contract_id

        resolved = _load_contract(resolved_contract)
        # The id ``fluid bundle`` records, read from the contract every emitter exported, so
        # a bundle's stage-3 manifest names the product its own stage-1 manifest names.
        contract_id = bundle_contract_id(resolved)
        attribution_notes: List[str] = []
        attribution = build_attribution_block(
            contract_for_attribution(resolved, stage="generate artifacts"),
            env=env or overlay_env or _bundle_env(source_path or bundle_or_contract),
            source=source_path or bundle_or_contract,
            notes=attribution_notes,
        )
        for note in attribution_notes:
            logger.warning("attribution: %s", note)

    # Build MANIFEST across all emitted files (bytes from disk — matches
    # the bundle's hash-what-you-wrote model).
    manifest_files: Dict[str, bytes] = {}
    for fp in written:
        rel = fp.relative_to(out_dir).as_posix()
        manifest_files[rel] = fp.read_bytes()

    manifest = build_manifest(
        manifest_files,
        contract_id=contract_id,
        generator="fluid generate artifacts",
        attribution=attribution,
    )

    # Write MANIFEST.json last. Include MANIFEST.json in the on-disk
    # artifact set but NOT in its own ``files`` map (can't hash itself).
    resolved_manifest_path = manifest_path or (out_dir / "MANIFEST.json")
    manifest_bytes = (
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode("utf-8")
    write_bytes(resolved_manifest_path, manifest_bytes)

    return manifest


__all__ = [
    "DEFAULT_EMIT",
    "EMIT_KEYS",
    "FanoutError",
    "REFERENCE_ONLY_SKIP",
    "parse_emit_set",
    "run_fanout",
]
