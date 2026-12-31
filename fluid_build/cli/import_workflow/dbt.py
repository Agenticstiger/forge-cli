# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt ``target/manifest.json`` → FLUID contract importer.

Faithful brownfield conversion of a real dbt project. ``dbt parse`` (no
warehouse access needed) produces ``target/manifest.json``; this importer
reads it with **plain stdlib JSON — no dbt-core dependency** — and emits
ONE DataProduct per dbt project by default, or one per top-level models/
subfolder (``--split-by folder``) / per dbt group (``--split-by group``)
for multi-product monorepos, with cross-split ``ref()``s recorded as
cross-product ``consumes[]``:

* nodes + ``depends_on``     → one expose per model/seed/snapshot, with the
  ref-derived intra-project DAG recorded per-expose (``dbt-depends-on``
  label) and per-step ``builds[].transformations``
* sources                    → ``consumes[]`` (source freshness →
  ``qosExpectations.freshnessMax``)
* generic tests              → ``dq.rules[]`` via the SHARED reverse table
  in :mod:`fluid_build.engines.dbt._test_mapping` (NOT a 4th divergent
  mapper); ``relationships`` / range tests → column ``validationRules``
* ``config.materialized``    → expose kind + build materialization hints
* folder/layer               → ``metadata.layer`` + ``metadata.productType``
  via :func:`fluid_build.forge.product_types.normalize_metadata_in_place`
  (staging→Bronze/SDP, marts→Gold/CDP, mirroring
  ``engines/dbt/models.py::_infer_layer``)
* ``catalog.json`` / schema.yml ``data_type`` → column types

Design borrowed from ``datacontract-cli``'s ``dbt_importer.py`` (MIT):
zero-dbt-dependency manifest parse, the ``/v(\\d+).json`` minimum-schema-
version gate (>= v9, dbt 1.5+), the PK-inference precedence that reimplements
dbt's ``ModelNode.infer_primary_key``, FK recovery from ``relationships``
tests, and ``materialized`` → physical-type mapping.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build.util.quality_rule_readers import valid_values_share
from fluid_build.util.source_names import holds_placeholder, usable_table, without_env_reference

from ._held_version import keep_versions
from .registry import Importer, ImportReport

# Manifest schema v9 (dbt 1.5, May 2023) is where column constraints
# stabilised — same floor datacontract-cli enforces. v12 (dbt 1.8+) is the
# primary target and has been stable since mid-2024.
MIN_MANIFEST_SCHEMA_VERSION = 9
_SCHEMA_VERSION_RE = re.compile(r"/v(\d+)\.json")

# ``ref('model')`` / ``ref("pkg", "model")`` — last quoted arg is the model.
_REF_RE = re.compile(r"ref\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?['\"]([^'\"]+)['\"]\s*\)")

# FLUID identifier pattern (schema `$defs.identifier`).
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*[A-Za-z0-9_]\Z|^[A-Za-z0-9_]\Z")

# dbt folder layer → medallion layer (mirrors engines/dbt/models.py).
_LAYER_TO_MEDALLION = {"staging": "Bronze", "intermediate": "Silver", "marts": "Gold"}
_LAYER_ORDER = ("staging", "intermediate", "marts")

# adapter_type → (binding.platform, binding.format) for the v0.7.3 enums.
_ADAPTER_BINDINGS: Dict[str, Tuple[str, str]] = {
    "bigquery": ("gcp", "bigquery_table"),
    "snowflake": ("snowflake", "snowflake_table"),
    "redshift": ("aws", "redshift_table"),
    "databricks": ("databricks", "delta_table"),
    "duckdb": ("local", "other"),
}

# Canonical bare column types accepted by the v0.7.3 `$defs.column.type` enum
# (parameterised forms like decimal(18,4) are validated by base-token here and
# by the schema's case-insensitive pattern downstream).
_CANONICAL_TYPES = frozenset(
    {
        "array", "bigint", "bignumeric", "bigserial", "binary", "bit", "blob", "bool",
        "boolean", "bytea", "bytes", "char", "character", "clob", "date", "datetime",
        "datetime2", "dec", "decimal", "double", "enum", "float", "float32", "float4",
        "float64", "float8", "geography", "geom", "geometry", "guid", "hll", "int",
        "int16", "int2", "int32", "int4", "int64", "int8", "integer", "interval",
        "json", "jsonb", "long", "longint", "map", "mediumint", "money", "nchar",
        "number", "numeric", "nvarchar", "object", "point", "raw", "real", "record",
        "row", "serial", "smalldatetime", "smallint", "string", "struct", "super",
        "text", "time", "timestamp", "timestamp_ltz", "timestamp_ntz", "timestamp_tz",
        "timestampntz", "timestamptz", "tinyint", "uniqueidentifier", "uuid",
        "varbinary", "varchar", "varchar2", "variant", "year",
    }
)  # fmt: skip

# Multi-word / warehouse-native spellings → canonical FLUID types
# (case-insensitive prefix matching, same approach as datacontract-cli's
# ``map_dbt_type_to_odcs``).
_TYPE_ALIASES = {
    "character varying": "varchar",
    "double precision": "double",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
    "time without time zone": "time",
    "time with time zone": "time",
}

_DEFAULT_OWNER = {"team": "imported"}


@dataclass
class DbtManifestImporter(Importer):
    """``fluid import dbt <project-dir | manifest.json>``."""

    name: str = "dbt"

    def can_import(self, source: str) -> bool:
        return (
            locate_manifest(Path(source)) is not None or (Path(source) / "dbt_project.yml").exists()
        )

    def import_to_contract(
        self, source: str, *, options: Optional[Dict[str, Any]] = None
    ) -> tuple[Dict[str, Any], ImportReport]:
        """Single-contract API (registry Protocol) — always project-boundary."""
        merged = dict(options or {})
        merged["split_by"] = "project"
        contracts, report = self.import_to_contracts(source, options=merged)
        return (contracts[0] if contracts else {}), report

    def import_to_contracts(
        self, source: str, *, options: Optional[Dict[str, Any]] = None
    ) -> tuple[List[Dict[str, Any]], ImportReport]:
        """Split-aware API: one or more contracts per ``options["split_by"]``.

        ``split_by``: ``project`` (default, one contract), ``folder`` (one per
        top-level models/ subfolder), ``group`` (one per dbt ``group:`` —
        the dbt-mesh-native boundary; fails loudly when the manifest has no
        groups at all).
        """
        options = options or {}
        manifest_path = locate_manifest(Path(source))
        if manifest_path is None:
            raise FileNotFoundError(
                f"No target/manifest.json found under {source}. "
                "Run `dbt parse` in the project (no warehouse access needed) "
                "to produce it, then re-run the import."
            )

        with manifest_path.open(encoding="utf-8") as f:
            manifest = json.load(f)

        report = ImportReport()
        version = _manifest_schema_version(manifest)
        if version is not None and version < MIN_MANIFEST_SCHEMA_VERSION:
            raise ValueError(
                f"manifest schema v{version} is older than the supported minimum "
                f"v{MIN_MANIFEST_SCHEMA_VERSION} (dbt 1.5+). Re-run `dbt parse` "
                "with a current dbt to regenerate target/manifest.json."
            )
        if version is None:
            report.notes.append(
                "manifest metadata.dbt_schema_version missing/unparseable — proceeding best-effort"
            )

        split_by = str(options.get("split_by") or "project").strip().lower()
        if split_by not in ("project", "folder", "group"):
            raise ValueError(f"unknown split-by mode {split_by!r} — use project, folder, or group")

        catalog = _load_catalog(manifest_path, options, report)
        manifest = _with_usable_names(manifest, catalog, report)
        contracts = _build_contracts(manifest, manifest_path, version, catalog, report, split_by)
        # After the move to the version that holds relationships: an older one is not taken
        keep_versions(contracts, options)
        return contracts, report


# ---------------------------------------------------------------------------
# Location / version helpers (also used by the legacy-scan router)
# ---------------------------------------------------------------------------


def locate_manifest(source: Path) -> Optional[Path]:
    """Resolve *source* (project dir or direct path) to a manifest.json."""
    if source.is_file() and source.suffix == ".json":
        return source
    if source.is_dir():
        for candidate in (source / "target" / "manifest.json", source / "manifest.json"):
            if candidate.is_file():
                return candidate
    return None


def _manifest_schema_version(manifest: Dict[str, Any]) -> Optional[int]:
    raw = str((manifest.get("metadata") or {}).get("dbt_schema_version") or "")
    match = _SCHEMA_VERSION_RE.search(raw)
    return int(match.group(1)) if match else None


def _load_catalog(
    manifest_path: Path, options: Dict[str, Any], report: ImportReport
) -> Dict[str, Any]:
    """Load catalog.json (warehouse column types) if present next to the manifest."""
    catalog_path = (
        Path(options["catalog"])
        if options.get("catalog")
        else (manifest_path.parent / "catalog.json")
    )
    if not catalog_path.is_file():
        report.required_defaults.append(
            "catalog.json not found — column types come from schema.yml data_type only "
            "(run `dbt docs generate` for warehouse-accurate types)"
        )
        return {}
    try:
        with catalog_path.open(encoding="utf-8") as f:
            return json.load(f) or {}
    except (json.JSONDecodeError, OSError) as exc:
        report.notes.append(f"catalog.json unreadable ({exc}) — ignored")
        return {}


def _with_usable_names(
    manifest: Dict[str, Any], catalog: Dict[str, Any], report: ImportReport
) -> Dict[str, Any]:
    """``manifest`` less what has a name a contract cannot use (``util/source_names.py``).

    ``catalog`` loses the same columns, in place: it names them a second time."""
    say = report.unsupported.append

    def usable(uid: str, node: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        entry = (catalog.get("nodes") or {}).get(uid) or (catalog.get("sources") or {}).get(uid)
        known = entry.get("columns") if isinstance(entry, dict) else None
        known = known if isinstance(known, dict) else {}
        documented = node.get("columns") or {}
        columns = {**known, **documented}
        names = [node.get(key) for key in ("name", "alias", "identifier", "schema", "database")]
        types = [
            (name, f"{(known.get(name) or {}).get('type')} {(col or {}).get('data_type')}")
            for name, col in columns.items()
        ]
        kept = usable_table([*names, _catalog_identifier(catalog, uid)], types, say)
        if kept is None:
            return None
        for name in set(known) - set(kept):
            del known[name]
        own = {name: col for name, col in documented.items() if name in kept}
        return {**node, "columns": own}

    out = dict(manifest)
    for section in ("nodes", "sources"):
        out[section] = {}
        for uid, node in (manifest.get(section) or {}).items():
            if isinstance(node, dict):
                if section == "sources" or node.get("resource_type") in _TABLE_NODES:
                    node = usable(uid, node)
                elif holds_placeholder(node.get("column_name")):  # a test of a column left out
                    node = None
            if node is not None:
                out[section][uid] = node
    return out


# ---------------------------------------------------------------------------
# Contract assembly
# ---------------------------------------------------------------------------


_ROOT_BUCKET = "root"
_TABLE_NODES = ("model", "seed", "snapshot")


def _build_contracts(
    manifest: Dict[str, Any],
    manifest_path: Path,
    version: Optional[int],
    catalog: Dict[str, Any],
    report: ImportReport,
    split_by: str = "project",
) -> List[Dict[str, Any]]:
    meta = manifest.get("metadata") or {}
    project_name = str(meta.get("project_name") or "dbt-project")
    adapter = str(meta.get("adapter_type") or "").lower()
    nodes: Dict[str, Any] = manifest.get("nodes") or {}
    sources: Dict[str, Any] = manifest.get("sources") or {}

    models = _select_project_nodes(nodes, project_name, report)
    if not models:
        report.unsupported.append(f"no enabled models found for project {project_name!r}")
        return []

    buckets = _bucket_models(models, split_by, report)
    tests_by_model = _collect_generic_tests(nodes, project_name, set(models), report)

    # Pre-pass: every bucket's product id + per-model expose ids, so any bucket
    # can reference a sibling in cross-product consumes[] before it's built.
    uid_to_bucket: Dict[str, str] = {}
    bucket_product_id: Dict[str, str] = {}
    for key, bucket_models in buckets.items():
        layers = {_infer_model_layer(n) for n in bucket_models.values()}
        bucket_product_id[key] = _contract_id(project_name, _product_layer(layers), key, split_by)
        for uid in bucket_models:
            uid_to_bucket[uid] = key

    multi = len(buckets) > 1
    contracts: List[Dict[str, Any]] = []
    union_expose_by_uid: Dict[str, Dict[str, Any]] = {}
    for key, bucket_models in buckets.items():
        # Split mode assembles against a fresh sub-report merged back with a
        # per-product prefix, so the printed report reads per-product.
        sub_report = ImportReport() if multi else report
        contract = _assemble_bucket_contract(
            bucket_models,
            bucket_key=key,
            split_by=split_by,
            product_id=bucket_product_id[key],
            bucket_product_id=bucket_product_id,
            uid_to_bucket=uid_to_bucket,
            all_models=models,
            tests_by_model=tests_by_model,
            sources=sources,
            catalog=catalog,
            adapter=adapter,
            project_name=project_name,
            manifest_name=manifest_path.name,
            version=version,
            dbt_version=meta.get("dbt_version", "?"),
            report=sub_report,
            union_expose_by_uid=union_expose_by_uid,
        )
        if multi:
            _merge_report(report, sub_report, prefix=f"[{bucket_product_id[key]}] ")
        if contract:
            contracts.append(contract)

    # Semantics attach once over the union so a semantic model lands on its
    # own bucket's expose without cross-bucket "dropped" noise.
    _attach_semantic_models(manifest, union_expose_by_uid, report)
    _attach_relationships(contracts, report)
    _pin_relationships_version(contracts, report)

    if multi:
        report.notes.append(
            f"split-by {split_by}: {len(contracts)} products from dbt project {project_name!r}"
        )
    else:
        report.notes.append(
            "product boundary: ONE DataProduct per dbt project "
            "(use --split-by folder|group for multi-product monorepos)"
        )
    return contracts


def _bucket_models(
    models: Dict[str, Any], split_by: str, report: ImportReport
) -> Dict[str, Dict[str, Any]]:
    """Assign every selected node to a product bucket, deterministically.

    ``project`` → single bucket. ``folder`` → the top-level subfolder under
    models/ (or seeds/ / snapshots/); nodes directly under the resource root
    land in the ``root`` bucket. ``group`` → the node's dbt ``group``; a
    manifest with no groups at all is an error (folder mode is the fallback),
    partially-grouped projects put groupless nodes in an ``ungrouped`` bucket.
    """
    if split_by == "project":
        return {_ROOT_BUCKET: dict(models)}

    buckets: Dict[str, Dict[str, Any]] = {}
    if split_by == "folder":
        rooted: List[str] = []
        for uid, node in models.items():
            path = str(node.get("original_file_path") or node.get("path") or "")
            parts = [p for p in path.replace("\\", "/").split("/") if p]
            key = parts[1] if len(parts) > 2 else _ROOT_BUCKET
            if key == _ROOT_BUCKET:
                rooted.append(str(node.get("name")))
            buckets.setdefault(key, {})[uid] = node
        if rooted:
            report.notes.append(
                "models with no models/ subfolder went to the 'root' product: "
                + ", ".join(sorted(rooted))
            )
    else:  # group
        grouped_any = False
        ungrouped: List[str] = []
        for uid, node in models.items():
            group = str(node.get("group") or "").strip()
            if group:
                grouped_any = True
                buckets.setdefault(group, {})[uid] = node
            else:
                ungrouped.append(str(node.get("name")))
                buckets.setdefault("ungrouped", {})[uid] = node
        if not grouped_any:
            raise ValueError(
                "--split-by group: no dbt groups defined in this manifest "
                "(no node carries a group:). Assign groups in dbt, or use "
                "--split-by folder."
            )
        if ungrouped:
            report.notes.append(
                "models without a dbt group went to the 'ungrouped' product: "
                + ", ".join(sorted(ungrouped))
            )
    # Deterministic product order regardless of manifest dict order.
    return {key: buckets[key] for key in sorted(buckets)}


def _contract_id(project_name: str, product_layer: str, bucket_key: str, split_by: str) -> str:
    project_slug = _safe_identifier(project_name)
    if split_by == "project":
        return f"{product_layer.lower()}.{project_slug}"
    return f"{product_layer.lower()}.{project_slug}.{_safe_identifier(bucket_key)}"


def _assemble_bucket_contract(
    bucket_models: Dict[str, Any],
    *,
    bucket_key: str,
    split_by: str,
    product_id: str,
    bucket_product_id: Dict[str, str],
    uid_to_bucket: Dict[str, str],
    all_models: Dict[str, Any],
    tests_by_model: Dict[str, List[Dict[str, Any]]],
    sources: Dict[str, Any],
    catalog: Dict[str, Any],
    adapter: str,
    project_name: str,
    manifest_name: str,
    version: Optional[int],
    dbt_version: Any,
    report: ImportReport,
    union_expose_by_uid: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    exposes: List[Dict[str, Any]] = []
    transformations: List[Dict[str, Any]] = []
    materializations: Dict[str, str] = {}
    layers_present: set[str] = set()
    referenced_sources: List[str] = []
    cross_refs: List[str] = []

    for uid, node in bucket_models.items():
        layer = _infer_model_layer(node)
        layers_present.add(layer)
        materialized = str((node.get("config") or {}).get("materialized") or "view").lower()

        for dep in (node.get("depends_on") or {}).get("nodes") or []:
            if not isinstance(dep, str):
                continue
            if dep.startswith("source.") and dep in sources:
                referenced_sources.append(dep)
            elif dep in uid_to_bucket and uid_to_bucket[dep] != bucket_key:
                cross_refs.append(dep)

        if materialized == "ephemeral":
            report.notes.append(
                f"model {node.get('name')} is ephemeral (no physical relation) — "
                "kept in lineage labels, no expose emitted"
            )
            continue

        expose = _build_expose(
            uid, node, layer, materialized, adapter, catalog, tests_by_model.get(uid, []), report
        )
        exposes.append(expose)
        union_expose_by_uid[uid] = expose
        report.mapped_one_to_one.append(f"model.{node.get('name')}")
        transformations.append(
            {
                "name": str(node.get("name")),
                "model": str(node.get("original_file_path") or node.get("path") or ""),
                "outputs": [expose["exposeId"]],
            }
        )
        if materialized in ("table", "view", "incremental"):
            materializations[expose["exposeId"]] = materialized

    consumes = _build_consumes(referenced_sources, sources, report)
    consumes.extend(
        _cross_product_consumes(
            cross_refs, all_models, uid_to_bucket, bucket_product_id, split_by, report
        )
    )

    product_layer = _product_layer(layers_present)
    metadata: Dict[str, Any] = {"layer": product_layer, "owner": dict(_DEFAULT_OWNER)}
    from fluid_build.forge.product_types import normalize_metadata_in_place

    normalize_metadata_in_place(metadata)  # fills the productType twin (Bronze↔SDP … Gold↔CDP)
    report.required_defaults.append("metadata.owner defaulted — set the real owning team")

    display = project_name if split_by == "project" else f"{project_name} ({bucket_key})"
    model_root = (
        f"models/{bucket_key}/"
        if split_by == "folder" and bucket_key != _ROOT_BUCKET
        else "models/"
    )
    # The newest stable bundled schema, never a literal: one goes stale every release.
    from fluid_build._schema_versions import latest_bundled_version

    contract: Dict[str, Any] = {
        "fluidVersion": latest_bundled_version(),
        "kind": "DataProduct",
        "id": product_id,
        "name": f"Imported from dbt: {display}",
        "domain": "imported",
        "description": (
            f"Auto-converted from dbt manifest {manifest_name} "
            f"(schema v{version if version is not None else '?'}, "
            f"dbt {dbt_version}, adapter {adapter or '?'})"
        ),
        "metadata": metadata,
        "builds": [
            {
                "id": "dbt_run",
                "pattern": "hybrid-reference",
                "engine": "dbt",
                "properties": {"model": model_root, "materializations": materializations},
                "outputs": [e["exposeId"] for e in exposes],
                "transformations": transformations,
            }
        ],
        "exposes": exposes,
    }
    if consumes:
        contract["consumes"] = consumes
    if adapter == "databricks" and exposes:
        # A dbt build that writes a Databricks table has to say where it runs, or fluid validate
        # refuses it. "local" is what it did before: dbt on this machine, with the project's
        # own profile. "databricks" would run it as a Databricks job instead.
        contract["builds"][0]["execution"] = {"runtime": {"platform": "local"}}
        report.notes.append(
            "builds[0].execution.runtime.platform is local: dbt runs on this machine, with "
            "the project's own profile; set it to databricks to run the build as a Databricks job"
        )
    return contract


def _cross_product_consumes(
    cross_refs: List[str],
    all_models: Dict[str, Any],
    uid_to_bucket: Dict[str, str],
    bucket_product_id: Dict[str, str],
    split_by: str,
    report: ImportReport,
) -> List[Dict[str, Any]]:
    """Cross-split ``ref()``s → consumes[] entries against the sibling product."""
    consumes: List[Dict[str, Any]] = []
    seen: set = set()
    for uid in cross_refs:
        node = all_models.get(uid) or {}
        name = str(node.get("name") or uid.rsplit(".", 1)[-1])
        if str((node.get("config") or {}).get("materialized") or "").lower() == "ephemeral":
            report.notes.append(
                f"cross-product ref to ephemeral model {name} — no expose to consume, "
                "recorded in lineage labels only"
            )
            continue
        sibling = bucket_product_id[uid_to_bucket[uid]]
        expose_id = _expose_id(node, name)
        if (sibling, expose_id) in seen:
            continue
        seen.add((sibling, expose_id))
        consumes.append(
            {
                "productId": sibling,
                "exposeId": expose_id,
                "purpose": f"cross-product dbt ref {name} (split-by {split_by})",
            }
        )
        report.mapped_one_to_one.append(f"cross-product ref {name} → consumes[{sibling}]")
    return consumes


def _merge_report(target: ImportReport, sub: ImportReport, *, prefix: str) -> None:
    """Fold a per-product sub-report into the main one, per-product-prefixed."""
    target.mapped_one_to_one.extend(prefix + x for x in sub.mapped_one_to_one)
    target.required_defaults.extend(prefix + x for x in sub.required_defaults)
    target.unsupported.extend(prefix + x for x in sub.unsupported)
    target.notes.extend(prefix + x for x in sub.notes)


def _select_project_nodes(
    nodes: Dict[str, Any], project_name: str, report: ImportReport
) -> Dict[str, Any]:
    """Enabled models/seeds/snapshots owned by the project package. No model cap."""
    selected: Dict[str, Any] = {}
    foreign_packages: set[str] = set()
    for uid, node in nodes.items():
        if not isinstance(node, dict):
            continue
        if node.get("resource_type") not in _TABLE_NODES:
            continue
        package = str(node.get("package_name") or "")
        if package and package != project_name:
            foreign_packages.add(package)
            continue
        if (node.get("config") or {}).get("enabled") is False:
            report.unsupported.append(f"model {node.get('name')} is disabled — skipped")
            continue
        selected[uid] = node
    for package in sorted(foreign_packages):
        report.notes.append(
            f"skipped models from installed package {package!r} (not project-owned)"
        )
    return selected


# ---------------------------------------------------------------------------
# Layer inference (mirrors engines/dbt/models.py::_infer_layer)
# ---------------------------------------------------------------------------


def _infer_model_layer(node: Dict[str, Any]) -> str:
    """staging | intermediate | marts, from folder path first, then name."""
    path = str(node.get("original_file_path") or node.get("path") or "").lower()
    name = str(node.get("name") or "").lower()
    haystack = f"{path}/{name}"
    if any(token in haystack for token in ("stg_", "staging", "extract", "raw")):
        return "staging"
    if any(token in haystack for token in ("int_", "intermediate", "prep")):
        return "intermediate"
    return "marts"


def _product_layer(layers_present: set[str]) -> str:
    """Most-downstream layer present wins (what the product exposes)."""
    for layer in reversed(_LAYER_ORDER):
        if layer in layers_present:
            return _LAYER_TO_MEDALLION[layer]
    return "Bronze"


# ---------------------------------------------------------------------------
# Exposes (models → output ports)
# ---------------------------------------------------------------------------


def _expose_id(node: Dict[str, Any], name: str) -> str:
    """A model's expose id: its name, with ``_v<version>`` when dbt versions the model.

    The versions of one dbt model (``model.shop.orders.v1``, ``.v2``) all carry the name
    ``orders``, and one expose id names one output: the same id twice fails ``fluid validate``.
    """
    version = node.get("version")
    if version is None or str(version).strip() == "":
        return _safe_identifier(name)
    return _safe_identifier(f"{name}_v{version}")


def _build_expose(
    uid: str,
    node: Dict[str, Any],
    layer: str,
    materialized: str,
    adapter: str,
    catalog: Dict[str, Any],
    tests: List[Dict[str, Any]],
    report: ImportReport,
) -> Dict[str, Any]:
    name = str(node.get("name") or uid.rsplit(".", 1)[-1])
    expose_id = _expose_id(node, name)
    kind = "view" if materialized == "view" else "table"

    columns = _build_columns(uid, node, catalog, tests, report)
    dq_rules = _build_dq_rules(name, tests, report)

    contract_block: Dict[str, Any] = {}
    if columns:
        contract_block["schema"] = columns
    else:
        # exposeContract requires a schema (or openapiRef); an empty declared
        # schema + discover_and_freeze is the honest "capture on first run"
        # shape — schemaPolicy alone fails jsonschema validation.
        contract_block["schema"] = []
        contract_block["schemaPolicy"] = "discover_and_freeze"
        report.required_defaults.append(
            f"model {name}: no columns in manifest/catalog — schemaPolicy=discover_and_freeze"
        )
    if dq_rules:
        contract_block["dq"] = {"rules": dq_rules}

    labels: Dict[str, str] = {
        "dbt-unique-id": uid,
        "dbt-layer": layer,
        "dbt-materialized": materialized,
    }
    upstream_models = _upstream_model_names(node)
    if upstream_models:
        labels["dbt-depends-on"] = ",".join(upstream_models)

    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": kind,
        "labels": labels,
        "binding": _build_binding(node, materialized, adapter, catalog=catalog, uid=uid),
        "contract": contract_block,
    }
    description = node.get("description")
    if description:
        # Scrubbed like column/semantic descriptions: this string round-trips
        # into generated schema.yml, which dbt Jinja-renders at parse time —
        # a hostile manifest must not smuggle {{ env_var(...) }} through it.
        scrubbed = _scrub_display_text(
            description, field_desc=f"model {name} description", report=report
        )
        if scrubbed:
            expose["description"] = scrubbed
    tags = _safe_tags(node.get("tags"))
    if tags:
        expose["tags"] = tags
    return expose


def _upstream_model_names(node: Dict[str, Any]) -> List[str]:
    """Intra-project ref() lineage: upstream model names from depends_on."""
    upstream: List[str] = []
    for dep in (node.get("depends_on") or {}).get("nodes") or []:
        if isinstance(dep, str) and dep.split(".", 1)[0] in ("model", "seed", "snapshot"):
            upstream.append(dep.rsplit(".", 1)[-1])
    return list(dict.fromkeys(upstream))


def _build_binding(
    node: Dict[str, Any],
    materialized: str,
    adapter: str,
    *,
    catalog: Optional[Dict[str, Any]] = None,
    uid: str = "",
) -> Dict[str, Any]:
    """Build ``exposes[].binding`` for one dbt model.

    The identifier comes from ``catalog.json`` (``metadata.name``) when the
    project has been through ``dbt docs generate``, because that is the name
    the warehouse actually resolved. The manifest's ``alias`` is the *source*
    spelling: dbt emits unquoted SQL, so a lowercase alias lands in Snowflake
    as an uppercase object. Binding to the alias made ``fluid apply`` create a
    second, case-sensitive, quoted-lowercase object beside the real one, and
    ``fluid verify`` then greened against that empty shadow table while dbt's
    output sat untouched in the uppercase one.
    """
    platform, fmt = _ADAPTER_BINDINGS.get(adapter, ("other", "other"))
    if adapter == "snowflake" and materialized == "view":
        fmt = "snowflake_view"
    location: Dict[str, str] = {}
    database = node.get("database")
    schema = node.get("schema")
    table = _catalog_identifier(catalog, uid) or node.get("alias") or node.get("name")
    if platform == "gcp":
        if database:
            location["project"] = str(database)
        if schema:
            location["dataset"] = str(schema)
    else:
        if database:
            location["database"] = str(database)
        if schema:
            location["schema"] = str(schema)
    if table:
        location["table"] = str(table)
    return {"platform": platform, "format": fmt, "location": location}


# ---------------------------------------------------------------------------
# Columns (manifest data_type + catalog.json overlay) and PK/FK inference
# ---------------------------------------------------------------------------


def _build_columns(
    uid: str,
    node: Dict[str, Any],
    catalog: Dict[str, Any],
    tests: List[Dict[str, Any]],
    report: ImportReport,
) -> List[Dict[str, Any]]:
    model_name = str(node.get("name"))
    manifest_cols: Dict[str, Any] = node.get("columns") or {}
    catalog_types = _catalog_types(catalog, uid)

    # Documented columns first (schema.yml order), then catalog-only columns.
    ordered: List[str] = list(manifest_cols)
    for cat_name in catalog_types.get("__order__", []):
        if cat_name.lower() not in {c.lower() for c in ordered}:
            ordered.append(cat_name)

    # A test that does not fail the run on every row that breaks it lets the source hold such
    # rows, so its column is not required, and not a key.
    not_null_any, not_null_cols = _tested_columns(tests, "not_null")
    unique_any, unique_cols = _tested_columns(tests, "unique")
    loose = (not_null_any - not_null_cols) | (unique_any - unique_cols)
    pk_columns = _infer_primary_key(node, manifest_cols, not_null_any, unique_any, loose)
    tests = [t for t in tests if not t.get("partial")]

    columns: List[Dict[str, Any]] = []
    for col_name in ordered:
        manifest_col = manifest_cols.get(col_name) or {}
        raw_type = catalog_types.get(col_name.lower()) or manifest_col.get("data_type")
        col_type, defaulted = _normalize_column_type(raw_type)
        if defaulted:
            report.required_defaults.append(
                f"column {model_name}.{col_name}: type {raw_type!r} not mappable — "
                "defaulted to string"
            )
        entry: Dict[str, Any] = {"name": col_name, "type": col_type}
        if manifest_col.get("description"):
            entry["description"] = _scrub_display_text(
                manifest_col["description"],
                field_desc=f"column {model_name}.{col_name} description",
                report=report,
            )
        if col_name in not_null_cols or _column_has_not_null_constraint(manifest_col):
            entry["required"] = True
        if col_name in pk_columns:
            entry["semanticType"] = "identifier"
        validation_rules = _column_validation_rules(col_name, tests, report, model_name)
        if validation_rules:
            entry["validationRules"] = validation_rules
        columns.append(entry)
    return columns


def _catalog_identifier(catalog: Optional[Dict[str, Any]], uid: str) -> Optional[str]:
    """The warehouse-resolved object name for a node, from ``catalog.json``.

    ``catalog.json`` is produced by ``dbt docs generate`` against the live
    warehouse, so ``metadata.name`` is the identifier the warehouse reports
    (``CUSTOMER_ORDERS``) rather than the source spelling in the manifest
    (``customer_orders``). Returns ``None`` when no catalog was loaded, so the
    caller falls back to the alias.
    """
    if not catalog or not uid:
        return None
    entry = (catalog.get("nodes") or {}).get(uid) or (catalog.get("sources") or {}).get(uid) or {}
    metadata = entry.get("metadata") if isinstance(entry, dict) else None
    if isinstance(metadata, dict):
        name = metadata.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _catalog_types(catalog: Dict[str, Any], uid: str) -> Dict[str, Any]:
    """{lowercased column name → type} + insertion order, from catalog.json."""
    entry = (catalog.get("nodes") or {}).get(uid) or (catalog.get("sources") or {}).get(uid) or {}
    out: Dict[str, Any] = {"__order__": []}
    for col_name, col in (entry.get("columns") or {}).items():
        if isinstance(col, dict) and col.get("type"):
            out[col_name.lower()] = str(col["type"])
            out["__order__"].append(col_name)
    return out


def _normalize_column_type(raw: Any) -> Tuple[str, bool]:
    """Map a dbt/warehouse type spelling onto the FLUID column-type surface.

    Returns ``(type, defaulted)`` — *defaulted* True when the input could not
    be mapped and ``string`` was substituted (reported by the caller).
    """
    if raw is None or not str(raw).strip():
        return "string", True
    lowered = str(raw).strip().lower()
    for alias, canonical in _TYPE_ALIASES.items():
        if lowered.startswith(alias):
            return canonical, False
    base = lowered.split("(", 1)[0].strip()
    if base in _CANONICAL_TYPES:
        return lowered, False
    return "string", True


def _column_has_not_null_constraint(manifest_col: Dict[str, Any]) -> bool:
    return any(
        isinstance(c, dict) and str(c.get("type", "")).lower() == "not_null"
        for c in manifest_col.get("constraints") or []
    )


def _tested_columns(tests: List[Dict[str, Any]], name: str) -> Tuple[Set[str], Set[str]]:
    """``(columns with a test called name, those where one fails the run on any row)``."""
    found = [t for t in tests if t["name"] == name and t.get("column")]
    enforced = [t for t in found if not t.get("partial") and t["severity"] == "error"]
    return {t["column"] for t in found}, {t["column"] for t in enforced}


def _infer_primary_key(
    node: Dict[str, Any],
    manifest_cols: Dict[str, Any],
    not_null_cols: set,
    unique_cols: set,
    loose: set,
) -> set:
    """PK inference precedence (reimplements dbt's ModelNode.infer_primary_key,
    per the datacontract-cli borrow):

    1. model-level ``constraints`` with type primary_key
    2. column-level ``constraints`` with type primary_key
    3. columns with both ``unique`` AND ``not_null`` tests
    4. columns with ``unique`` tests

    ``loose`` holds the columns with a ``unique`` or ``not_null`` test that does not fail the
    run. The tests choose the key with them, and then leave them out: the contract would
    enforce what the project does not, and no other column takes the place of the key it means.
    """
    model_pk = {
        str(col)
        for constraint in node.get("constraints") or []
        if isinstance(constraint, dict) and str(constraint.get("type", "")).lower() == "primary_key"
        for col in constraint.get("columns") or []
    }
    if model_pk:
        return model_pk
    column_pk = {
        name
        for name, col in manifest_cols.items()
        if any(
            isinstance(c, dict) and str(c.get("type", "")).lower() == "primary_key"
            for c in (col or {}).get("constraints") or []
        )
    }
    if column_pk:
        return column_pk
    return ((unique_cols & not_null_cols) or unique_cols) - loose


def _column_validation_rules(
    col_name: str, tests: List[Dict[str, Any]], report: ImportReport, model_name: str
) -> List[Dict[str, str]]:
    """Constraint-shaped tests that have NO faithful dqRule.type (relationships,
    numeric range — intentionally outside the _test_mapping bijection) are
    recovered as column validationRules instead of being dropped."""
    rules: List[Dict[str, str]] = []
    for test in tests:
        if test.get("column") != col_name:
            continue
        before = len(rules)
        if test["name"] == "relationships":
            to_model, field = test.get("to") or "?", test.get("field") or "?"
            rules.append(
                {
                    "type": "custom",
                    "constraint": f"references {to_model}.{field}",
                    "message": f"{col_name} must exist in {to_model}.{field}",
                }
            )
            report.notes.append(
                f"FK recovered from relationships test: {model_name}.{col_name} → "
                f"{to_model}.{field}"
            )
        elif test["name"] == "dbt_expectations.expect_column_values_to_be_between":
            bounds = []
            if test.get("min_value") is not None:
                bounds.append(f">= {test['min_value']}")
            if test.get("max_value") is not None:
                bounds.append(f"<= {test['max_value']}")
            if bounds:
                rules.append({"type": "range", "constraint": " and ".join(bounds)})
        if len(rules) > before and test["severity"] == "warn":
            report.unsupported.append(
                f"dbt test {test['name']} on {model_name}.{col_name} only warns, and the "
                "validation rule written for it has no severity, so the warning is lost"
            )
    return rules


# ---------------------------------------------------------------------------
# Generic tests → dq.rules[] via the SHARED reverse table
# ---------------------------------------------------------------------------


def _collect_generic_tests(
    nodes: Dict[str, Any],
    project_name: str,
    model_uids: set,
    report: ImportReport,
) -> Dict[str, List[Dict[str, Any]]]:
    """Normalize every generic test node into {model_uid: [test-descriptor]}."""
    by_model: Dict[str, List[Dict[str, Any]]] = {}
    for uid, node in nodes.items():
        if not isinstance(node, dict) or node.get("resource_type") != "test":
            continue
        package = str(node.get("package_name") or "")
        if package and package != project_name:
            continue
        test_meta = node.get("test_metadata")
        if not isinstance(test_meta, dict):
            report.unsupported.append(
                f"singular test {node.get('name')} (bespoke SQL) — re-author as a dq rule"
            )
            continue
        model_uid = _test_target_model(node, model_uids)
        if model_uid is None:
            continue
        kwargs = _test_kwargs(test_meta)
        namespace = test_meta.get("namespace")
        short_name = str(test_meta.get("name") or "")
        full_name = f"{namespace}.{short_name}" if namespace else short_name
        column = node.get("column_name") or kwargs.get("column_name")
        partial = _judges_only_part(node, kwargs)
        if partial:
            # No statement about every row, so not a rule, a required column or a validation
            # rule. Its name and column stay, for the key inference alone.
            model_name = str((nodes.get(model_uid) or {}).get("name"))
            report.unsupported.append(
                f"dbt test {full_name} on {model_name}"
                + (f".{column}" if column else "")
                + f" {partial}, and a rule holds for every row: nothing is written for it, "
                "re-author it as a dq rule"
            )
            by_model.setdefault(model_uid, []).append(
                {"name": full_name, "column": column, "partial": True}
            )
            continue
        descriptor: Dict[str, Any] = {
            "name": full_name,
            "column": column,
            "severity": _test_severity(node),
            "values": kwargs.get("values"),
            "expression": kwargs.get("expression"),
            "field": kwargs.get("field"),
            "datepart": kwargs.get("datepart"),
            "interval": kwargs.get("interval"),
            "fluid_window": kwargs.get("_fluid_window"),
            "min_value": kwargs.get("min_value"),
            "max_value": kwargs.get("max_value"),
            "at_least": kwargs.get("at_least"),
            "at_most": kwargs.get("at_most"),
            "strictly": kwargs.get("strictly"),
            "group_by_columns": kwargs.get("group_by_columns"),
            "to": _parse_ref(kwargs.get("to")),
        }
        by_model.setdefault(model_uid, []).append(descriptor)
    return by_model


def _test_kwargs(test_meta: Dict[str, Any]) -> Dict[str, Any]:
    """Test parameters across the dbt YAML-authoring generations.

    dbt <=1.9 manifests carry test params flat in ``test_metadata.kwargs``;
    dbt >=1.10 (and Fusion) support the ``arguments:`` authoring key, which
    surfaces as a nested ``arguments`` mapping (inside ``kwargs`` or beside
    it). Accept BOTH so imported manifests keep round-tripping when projects
    migrate — the nested params are the payload, flat siblings (like
    ``column_name``) still apply on top.
    """
    kwargs = dict(test_meta.get("kwargs") or {})
    nested = kwargs.pop("arguments", None)
    if not isinstance(nested, dict):
        nested = test_meta.get("arguments")
    if isinstance(nested, dict) and nested:
        merged = dict(nested)
        merged.update(kwargs)
        return merged
    return kwargs


def _test_target_model(node: Dict[str, Any], model_uids: set) -> Optional[str]:
    attached = node.get("attached_node")
    if isinstance(attached, str) and attached in model_uids:
        return attached
    for dep in (node.get("depends_on") or {}).get("nodes") or []:
        if isinstance(dep, str) and dep in model_uids:
            return dep
    return None


#: The ``error_if`` and ``warn_if`` that let no failing row through (``!= 0`` is dbt's default).
_NO_ROW_ALLOWED = frozenset({"!=0", "<>0", ">0", ">=1"})


def _judges_only_part(node: Dict[str, Any], kwargs: Dict[str, Any]) -> str:
    """How a dbt test passes although a row of the model breaks its check, or ``""``: it reads
    some rows only, or it allows a number of failing ones."""
    config = node.get("config") or {}
    if config.get("where"):
        return "judges only the rows of its where"
    if kwargs.get("row_condition"):
        return "judges only the rows of its row_condition"
    key = "warn_if" if _test_severity(node) == "warn" else "error_if"
    allowed = config.get(key)
    if allowed and re.sub(r"\s+", "", str(allowed)) not in _NO_ROW_ALLOWED:
        return f"allows failing rows ({key}: {allowed})"
    return ""


def _test_severity(node: Dict[str, Any]) -> str:
    severity = str((node.get("config") or {}).get("severity") or "error").lower()
    return "warn" if severity == "warn" else "error"


def _parse_ref(raw: Any) -> Optional[str]:
    """``"ref('stg_customers')"`` (optionally jinja-wrapped) → ``stg_customers``."""
    if not isinstance(raw, str):
        return None
    match = _REF_RE.search(raw)
    return match.group(1) if match else raw.strip() or None


def _build_dq_rules(
    model_name: str, tests: List[Dict[str, Any]], report: ImportReport
) -> List[Dict[str, Any]]:
    """dbt generic tests → dq.rules[] through REVERSE_TEST_TO_RULE — the shared
    reverse table in engines/dbt/_test_mapping (NOT a 4th divergent mapper)."""
    import fluid_build.engines.dbt._test_mapping as _tm

    rules: List[Dict[str, Any]] = []
    taken: Set[str] = set()
    for test in tests:
        if test.get("partial"):
            continue
        rule_type = _tm.test_to_rule_type(test["name"])
        if rule_type is None:
            # relationships / range are recovered as column validationRules;
            # everything else is honestly unsupported.
            if test["name"] not in (
                "relationships",
                "dbt_expectations.expect_column_values_to_be_between",
            ):
                report.unsupported.append(
                    f"dbt test {test['name']} on {model_name}"
                    + (f".{test['column']}" if test.get("column") else "")
                    + " — no FLUID dq-rule mapping"
                )
            continue

        column = test.get("column")
        if test["name"] == _tm.NOT_NULL_SHARE_TEST_NAME:
            rules.extend(_completeness_share_rules(model_name, test, taken, report))
            continue
        rule: Dict[str, Any] = {
            "id": _dq_rule_id(model_name, rule_type, column, taken),
            "type": rule_type,
            "severity": test["severity"],
        }
        if column:
            rule["selector"] = str(column)

        if rule_type == "valid_values":
            values = test.get("values") or []
            if values:
                # Round-trips through _test_mapping.valid_values(): it parses
                # "<col> valid values: a, b, c." back out of the description.
                joined = ", ".join(str(v) for v in values)
                rule["description"] = f"{column or model_name} valid values: {joined}."
            if test["name"] == _tm.ACCEPTED_SHARE_TEST_NAME:
                rule["threshold"] = test.get("at_least")
                rule["operator"] = ">" if test.get("strictly") else ">="
                if not values or valid_values_share(rule) is None:
                    report.unsupported.append(
                        f"dbt test {test['name']} on {model_name}.{column} has no values or "
                        "no share that fluid test reads; re-author it as a dq rule"
                    )
                    continue
        elif rule_type == "accuracy":
            if test.get("expression"):
                rule["description"] = f"expression_is_true: {test['expression']}"
        elif rule_type == "freshness":
            selector = test.get("field") or column
            if selector:
                rule["selector"] = str(selector)
            window = _recency_window(test)
            if window:
                rule["window"] = window

        rules.append(rule)
        report.mapped_one_to_one.append(
            f"test.{test['name']} → dq.{rule_type} ({model_name}"
            + (f".{column}" if column else "")
            + ")"
        )
    return rules


def _completeness_share_rules(
    model_name: str, test: Dict[str, Any], taken: Set[str], report: ImportReport
) -> List[Dict[str, Any]]:
    """The completeness rules of one ``dbt_utils.not_null_proportion`` test: its ``at_least`` and
    ``at_most`` as thresholds, one rule per bound. A test no rule can say is reported."""
    import fluid_build.engines.dbt._test_mapping as _tm

    column = test.get("column")
    where = f"{model_name}.{column}" if column else model_name
    bounds = _tm.completeness_bounds(test.get("at_least"), test.get("at_most"))
    why = ""
    if not column:
        why = "names no column"
    elif test.get("group_by_columns"):
        why = "is judged per group"
    elif not bounds:
        why = "has a bound that is not a number from 0 to 1"
    if why:
        report.unsupported.append(
            f"dbt test {test['name']} on {where} {why}, which a completeness rule cannot say; "
            "re-author it as a dq rule"
        )
        return []
    rules = []
    for operator, threshold in bounds or []:
        rules.append(
            {
                "id": _dq_rule_id(model_name, "completeness", column, taken),
                "type": "completeness",
                "severity": test["severity"],
                "selector": str(column),
                "threshold": threshold,
                "operator": operator,
            }
        )
        report.mapped_one_to_one.append(
            f"test.{test['name']} → dq.completeness ({where} {operator} {threshold})"
        )
    return rules


def _dq_rule_id(model_name: str, rule_type: str, column: Optional[str], taken: Set[str]) -> str:
    """``<model>_<type>_<column>``, numbered from the second one on: a model may hold two tests
    of one type on one column, and a rule's results are reported under its id. ``taken`` holds
    the ids given so far, compared without case as a dbt test name is."""
    base = rule_id = f"{model_name}_{rule_type}" + (f"_{column}" if column else "")
    number = 1
    while rule_id.lower() in taken:
        number += 1
        rule_id = f"{base}_{number}"
    taken.add(rule_id.lower())
    return rule_id


_ISO_DURATION_RE = re.compile(r"^P(?!$)(\d+Y)?(\d+M)?(\d+W)?(\d+D)?(T(\d+H)?(\d+M)?(\d+S)?)?$")

_DATEPART_TO_ISO = {
    "minute": "PT{n}M",
    "hour": "PT{n}H",
    "day": "P{n}D",
    "week": "P{n}W",
    "month": "P{n}M",
    "year": "P{n}Y",
}


def _recency_window(test: Dict[str, Any]) -> Optional[str]:
    """dbt_utils.recency datepart/interval → ISO-8601 duration for dqRule.window."""
    fluid_window = test.get("fluid_window")
    if isinstance(fluid_window, str) and _ISO_DURATION_RE.match(fluid_window):
        return fluid_window  # forward mapping preserved the original verbatim
    datepart = str(test.get("datepart") or "").lower()
    interval = test.get("interval")
    template = _DATEPART_TO_ISO.get(datepart)
    if template and isinstance(interval, int) and interval > 0:
        return template.format(n=interval)
    return None


# ---------------------------------------------------------------------------
# Sources → consumes[]
# ---------------------------------------------------------------------------


def _build_consumes(
    referenced_sources: List[str],
    sources: Dict[str, Any],
    report: ImportReport,
) -> List[Dict[str, Any]]:
    consumes: List[Dict[str, Any]] = []
    seen: set = set()
    for uid in referenced_sources:
        src = sources.get(uid) or {}
        source_name = str(src.get("source_name") or "unknown")
        table_name = str(src.get("name") or uid.rsplit(".", 1)[-1])
        product_id = _safe_identifier(f"source.{source_name}")
        expose_id = _safe_identifier(table_name)
        if (product_id, expose_id) in seen:
            continue
        seen.add((product_id, expose_id))
        entry: Dict[str, Any] = {
            "productId": product_id,
            "exposeId": expose_id,
            "purpose": f"dbt source {source_name}.{table_name}",
        }
        freshness_max = _source_freshness(src)
        if freshness_max:
            entry["qosExpectations"] = {"freshnessMax": freshness_max}
        consumes.append(entry)
        report.mapped_one_to_one.append(f"source.{source_name}.{table_name} → consumes[]")
    return consumes


def _source_freshness(src: Dict[str, Any]) -> Optional[str]:
    # dbt accepts ``freshness`` on the table (legacy) or under ``config:``
    # (required by dbt v2, and what forge emits on engines that honour it).
    # Reading only the legacy spot silently dropped the freshness promise
    # when importing any modern project, including forge's own output.
    freshness = src.get("freshness") or (src.get("config") or {}).get("freshness") or {}
    for key in ("error_after", "warn_after"):
        spec = freshness.get(key) or {}
        count = spec.get("count")
        period = str(spec.get("period") or "").lower()
        template = _DATEPART_TO_ISO.get(period)
        if template and isinstance(count, int) and count > 0:
            return template.format(n=count)
    return None


# ---------------------------------------------------------------------------
# Semantic layer: manifest semantic_models / metrics → exposes[].semantics
# ---------------------------------------------------------------------------

# MetricFlow ``AggregationType`` → the FLUID ``measures[].agg`` enum. The
# inverse of ``engines/dbt/semantic_models.AGG_TO_METRICFLOW`` (round-trip
# pinned in the tests): only ``average``/``avg`` differ in spelling, and
# ``sum_boolean`` has no FLUID equivalent so it is reported, not guessed.
# Without the fold, ``fluid import dbt`` rejected dbt's own ``average``
# ("unsupported agg 'average' — dropped") and every metric built on that
# measure was dropped behind it, so an avg measure could not survive the
# round trip in either direction.
METRICFLOW_TO_AGG = {
    "sum": "sum",
    "average": "avg",
    "avg": "avg",
    "count": "count",
    "count_distinct": "count_distinct",
    "min": "min",
    "max": "max",
    "median": "median",
    "percentile": "percentile",
}

_VALID_SEMANTIC_AGGS = frozenset(METRICFLOW_TO_AGG)

#: The dbt ``agg_params`` a contract's ``aggParams`` (schema 0.7.6) holds, and one it need not:
#: an approximate percentile estimates the exact one a contract measure states.
_AGG_PARAMS = frozenset({"percentile", "use_discrete_percentile", "use_approximate_percentile"})


def _percentile_agg_params(raw: Any) -> Tuple[Dict[str, Any], str]:
    """``(aggParams, "")`` for a percentile measure's dbt ``agg_params``, or ``({}, why)`` for
    parameters the contract cannot hold: the measure would keep its name and answer another
    number, so the caller drops it and says why.

    The inverse of ``engines/dbt/semantic_models._percentile_agg_params``. No parameters are no
    ``aggParams``, which every reader takes as the median. A parameter dbt writes as unset
    (``null`` or ``false``) says nothing.
    """
    if not raw:
        return {}, ""
    if not isinstance(raw, dict):
        return {}, "are not a mapping"
    params = {key: value for key, value in raw.items() if value is not None and value is not False}
    unknown = sorted(str(key) for key in set(params) - _AGG_PARAMS)
    if unknown:
        return {}, f"set {', '.join(unknown)}, which aggParams has no field for"
    out: Dict[str, Any] = {}
    if "percentile" in params:
        percentile = params["percentile"]
        number = isinstance(percentile, (int, float)) and not isinstance(percentile, bool)
        if not number or not 0 <= percentile <= 1:
            return {}, "hold a percentile that is not a number from 0 to 1"
        out["percentile"] = percentile
    if params.get("use_discrete_percentile"):
        out["useDiscretePercentile"] = True
    return out, ""


def _measure_agg_params(
    raw: Dict[str, Any], agg: str, sm_name: str, report: ImportReport
) -> Optional[Dict[str, Any]]:
    """The contract's ``aggParams`` for one dbt measure, empty when it needs none, and in the
    report what they leave out. ``None`` drops the measure: a percentile the contract cannot
    state."""
    given = raw.get("agg_params")
    label = f"semantic model {sm_name}: measure {raw['name']!r}"
    if agg != "percentile":
        # They carry no numeric meaning for another aggregation: record the loss, keep the measure.
        if given and (not isinstance(given, dict) or any(given.values())):
            report.unsupported.append(
                f"{label} agg_params dropped: aggParams holds the parameters of a percentile "
                "measure only"
            )
        return {}
    params, why = _percentile_agg_params(given)
    if why:
        report.unsupported.append(
            f"{label} dropped: it is a percentile whose agg_params ({given!r}) {why}. Without "
            "them it would answer the median under the same name."
        )
        return None
    if isinstance(given, dict) and given.get("use_approximate_percentile"):
        report.unsupported.append(
            f"{label} is imported as an exact percentile: the contract has no field for "
            "use_approximate_percentile"
        )
    return params


_VALID_ENTITY_TYPES = {"primary", "foreign", "unique", "natural"}

# Jinja delimiters. dbt renders Jinja in YAML property values (descriptions,
# meta, expr, filter, …) when the operator runs ``dbt parse`` on a generated
# project. A hostile third-party manifest carrying e.g.
# ``{{ env_var('AWS_SECRET_ACCESS_KEY') }}`` in an imported free-text field
# would therefore have that value rendered into the operator's own manifest
# artifact after the import → generate → parse round trip — an indirect
# info-disclosure chain. Every recovered free-text field routes through the
# two guards below.
_JINJA_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.DOTALL)
# Bare two-char Jinja delimiters (for stray-fragment cleanup after the
# span-removal loop). Single ``{`` / ``}`` are legitimate display text.
_JINJA_DELIMITER_RE = re.compile(r"\{\{|\}\}|\{%|%\}|\{#|#\}")
# MetricFlow's legitimate templated object references inside metric filters.
_METRICFLOW_TEMPLATE_RE = re.compile(
    r"^\{\{\s*(?:Dimension|TimeDimension|Entity|Metric)\s*\(", re.IGNORECASE
)


def _scrub_display_text(value: Any, *, field_desc: str, report: ImportReport) -> str:
    """Strip Jinja markup from an imported display / governance string.

    Descriptions, tags, labels, and owners never legitimately carry a
    template, so the braced spans are removed outright (dbt would otherwise
    render them on parse) and the redaction is surfaced. Returns the cleaned
    text.

    Removal loops to a fixpoint: a single ``re.sub`` pass can *reform* a
    delimiter at a gap junction (e.g. ``{{%%}%set x=env_var('S')%}`` →
    ``{%set x=env_var('S')%}``), which would then execute on ``dbt parse``.
    Iterating until the string stops changing guarantees no delimiter
    survives via reformation. Bounded by ``len(text)`` — each pass removes
    at least one delimiter pair, so it always terminates.
    """
    text = str(value)
    if not _JINJA_RE.search(text):
        return text
    cleaned = text
    for _ in range(len(text) + 1):
        stripped = _JINJA_RE.sub("", cleaned)
        if stripped == cleaned:
            break
        cleaned = stripped
    # Remove any stray delimiter fragments left after the loop (e.g.
    # ``{{{{ x }}}}`` → dangling ``}}``). A bare closer never renders, but
    # this keeps the invariant "no Jinja delimiter survives" literally true.
    # Only the two-char delimiters are removed — single ``{`` / ``}`` are
    # legitimate display text (e.g. ``{value}``) and left intact.
    # Removing one can join its neighbours into another, so this loops as well.
    while _JINJA_DELIMITER_RE.search(cleaned):
        cleaned = _JINJA_DELIMITER_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    report.unsupported.append(
        f"{field_desc}: Jinja template markup stripped from imported text — "
        "display/governance fields must not carry templates (dbt renders them "
        "on parse; e.g. env-var/secret exfiltration)"
    )
    return cleaned


def _flag_sql_jinja(value: Any, *, field_desc: str, report: ImportReport) -> str:
    """Preserve an imported SQL-bearing string (expr / filter) but flag Jinja.

    expr/filter are deliberately SQL-bearing and MetricFlow filters
    legitimately template object references (``{{ Dimension('...') }}``), so
    the value is kept, but for forge's own ``{{ env.NAME }}``, which is no dbt
    and is written apart (``util/source_names.py``). MetricFlow-shaped templating is noted as
    expected; any OTHER Jinja (``env_var``, arbitrary calls) is surfaced as a
    review-before-generate risk so the operator scrutinises the regenerated
    project before running dbt.
    """
    text = without_env_reference(str(value))
    spans = _JINJA_RE.findall(text)
    if not spans:
        return text
    non_metricflow = [s for s in spans if not _METRICFLOW_TEMPLATE_RE.match(s)]
    if non_metricflow:
        report.unsupported.append(
            f"{field_desc}: imported expression contains non-MetricFlow Jinja "
            f"({non_metricflow[0][:60]!r}) — REVIEW before generating; dbt "
            "renders it on parse (env-var/secret exfiltration risk)"
        )
    else:
        report.notes.append(
            f"{field_desc}: imported expression uses MetricFlow object "
            "templating (Dimension/TimeDimension/Entity/Metric) — preserved"
        )
    return text


def _attach_semantic_models(
    manifest: Dict[str, Any],
    expose_by_model_uid: Dict[str, Dict[str, Any]],
    report: ImportReport,
) -> None:
    """Map manifest ``semantic_models`` + ``metrics`` (dbt-semantic-interfaces,
    manifest v10+) into ``exposes[].semantics``.

    Round-trip closure: ``fluid generate transformation`` exports the
    semantics block to MetricFlow YAML; without this importer leg a
    brownfield dbt project lost its semantic layer on the way IN. The
    posture matches the rest of the importer — map faithfully what the
    contract schema can hold, degrade loudly (report notes) for what it
    can't (window_groupings, an aggregation parameter ``aggParams`` has no field for,
    cumulative/conversion metric types).
    """
    semantic_models = manifest.get("semantic_models") or {}
    if not isinstance(semantic_models, dict) or not semantic_models:
        return

    blocks_by_sm_name: Dict[str, Dict[str, Any]] = {}
    measure_home: Dict[str, Dict[str, Any]] = {}

    for uid, sm in semantic_models.items():
        if not isinstance(sm, dict):
            continue
        expose = _semantic_model_expose(sm, expose_by_model_uid)
        if expose is None:
            report.unsupported.append(
                f"semantic model {sm.get('name') or uid}: target model has no expose "
                "(ephemeral / foreign package?) — dropped"
            )
            continue
        block = _semantics_block_from_semantic_model(sm, report)
        expose["semantics"] = block
        blocks_by_sm_name[str(sm.get("name") or "")] = block
        for measure in block.get("measures", []):
            measure_home[measure["name"]] = block
        report.mapped_one_to_one.append(
            f"semantic_model.{sm.get('name')} → exposes[{expose['exposeId']}].semantics"
        )

    for uid, metric in (manifest.get("metrics") or {}).items():
        if not isinstance(metric, dict):
            continue
        _attach_metric(metric, uid, measure_home, blocks_by_sm_name, report)
    declared = {
        str(metric.get("name") or uid.rsplit(".", 1)[-1])
        for uid, metric in (manifest.get("metrics") or {}).items()
        if isinstance(metric, dict)
    }
    _leave_out_metrics_without_inputs(blocks_by_sm_name, declared, report)


def _semantic_model_expose(
    sm: Dict[str, Any], expose_by_model_uid: Dict[str, Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    for dep in (sm.get("depends_on") or {}).get("nodes") or []:
        if isinstance(dep, str) and dep in expose_by_model_uid:
            return expose_by_model_uid[dep]
    # Fallback: parse the ref('model') string and match by node name.
    model_name = _parse_ref(sm.get("model"))
    if model_name:
        for uid, expose in expose_by_model_uid.items():
            if uid.rsplit(".", 1)[-1] == model_name:
                return expose
    return None


def _semantics_block_from_semantic_model(
    sm: Dict[str, Any], report: ImportReport
) -> Dict[str, Any]:
    sm_name = str(sm.get("name") or "semantic_model")
    block: Dict[str, Any] = {"name": sm_name}
    if sm.get("description"):
        block["description"] = _scrub_display_text(
            sm["description"], field_desc=f"semantic model {sm_name} description", report=report
        )

    default_time = ((sm.get("defaults") or {}).get("agg_time_dimension") or "").strip()
    if default_time:
        block["defaultAggTimeDimension"] = default_time

    # Round-trip recovery of the governance surface the MetricFlow bridge
    # exports as namespaced config.meta keys (contract → dbt → contract).
    sm_meta = (sm.get("config") or {}).get("meta") or {}
    fluid_tags = sm_meta.get("fluid_tags")
    if isinstance(fluid_tags, list) and fluid_tags:
        # Drop tags that scrub to empty (a fully-templated tag) — an empty
        # tag fails the schema tag pattern.
        clean_tags = [
            scrubbed
            for t in fluid_tags
            if (
                scrubbed := _scrub_display_text(
                    t, field_desc=f"semantic model {sm_name} tag", report=report
                )
            )
        ]
        if clean_tags:
            block["tags"] = clean_tags
    fluid_labels = sm_meta.get("fluid_labels")
    if isinstance(fluid_labels, dict) and fluid_labels:
        clean_labels = {}
        for k, v in fluid_labels.items():
            key = _scrub_display_text(
                k, field_desc=f"semantic model {sm_name} label key", report=report
            )
            val = _scrub_display_text(
                v, field_desc=f"semantic model {sm_name} label value", report=report
            )
            if key and val:  # both must survive the scrub to stay a valid label
                clean_labels[key] = val
        if clean_labels:
            block["labels"] = clean_labels

    entities: List[Dict[str, Any]] = []
    for raw in sm.get("entities") or []:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        entity_type = str(raw.get("type") or "").lower()
        if entity_type not in _VALID_ENTITY_TYPES:
            report.unsupported.append(
                f"semantic model {sm_name}: entity {raw.get('name')!r} has "
                f"unsupported type {raw.get('type')!r} — dropped"
            )
            continue
        entity: Dict[str, Any] = {"name": str(raw["name"]), "type": entity_type}
        if raw.get("expr"):
            entity["expr"] = _flag_sql_jinja(
                raw["expr"], field_desc=f"entity {raw['name']} expr", report=report
            )
        if raw.get("description"):
            entity["description"] = _scrub_display_text(
                raw["description"], field_desc=f"entity {raw['name']} description", report=report
            )
        entities.append(entity)
    if entities:
        block["entities"] = entities

    dimensions: List[Dict[str, Any]] = []
    for raw in sm.get("dimensions") or []:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        dim_type = str(raw.get("type") or "categorical").lower()
        dimension: Dict[str, Any] = {"name": str(raw["name"])}
        if raw.get("expr"):
            dimension["expr"] = _flag_sql_jinja(
                raw["expr"], field_desc=f"dimension {raw['name']} expr", report=report
            )
        if raw.get("description"):
            dimension["description"] = _scrub_display_text(
                raw["description"], field_desc=f"dimension {raw['name']} description", report=report
            )
        if dim_type == "time":
            dimension["type"] = "time"
            type_params = raw.get("type_params") or {}
            granularity = str(type_params.get("time_granularity") or "").strip()
            if granularity:
                from fluid_build.forge_datamodel import time_grains as _time_grains

                canonical = _time_grains.normalize_time_grain(granularity)
                if canonical is not None:
                    dimension["typeParams"] = {"timeGranularity": canonical}
                else:
                    report.unsupported.append(
                        f"semantic model {sm_name}: dimension {raw['name']!r} "
                        f"granularity {granularity!r} has no contract equivalent — "
                        "granularity omitted"
                    )
            validity = _validity_params(type_params.get("validity_params"))
            if validity:
                # The bound of an SCD type II validity window (schema 0.7.7).
                dimension.setdefault("typeParams", {})["validityParams"] = validity
        else:
            dimension["type"] = "categorical"
        dimensions.append(dimension)
    if dimensions:
        block["dimensions"] = dimensions

    measures: List[Dict[str, Any]] = []
    for raw in sm.get("measures") or []:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        agg = METRICFLOW_TO_AGG.get(str(raw.get("agg") or "").lower())
        if agg is None:
            report.unsupported.append(
                f"semantic model {sm_name}: measure {raw.get('name')!r} has "
                f"unsupported agg {raw.get('agg')!r} — dropped"
            )
            continue
        agg_params = _measure_agg_params(raw, agg, sm_name, report)
        if agg_params is None:
            continue
        measure: Dict[str, Any] = {"name": str(raw["name"]), "agg": agg}
        if agg_params:
            measure["aggParams"] = agg_params
        if raw.get("expr"):
            measure["expr"] = _flag_sql_jinja(
                raw["expr"], field_desc=f"measure {raw['name']} expr", report=report
            )
        if raw.get("description"):
            measure["description"] = _scrub_display_text(
                raw["description"], field_desc=f"measure {raw['name']} description", report=report
            )
        if raw.get("agg_time_dimension"):
            measure["aggTimeDimension"] = str(raw["agg_time_dimension"])
        if raw.get("create_metric"):
            measure["createMetric"] = True
        nad = raw.get("non_additive_dimension")
        if isinstance(nad, dict) and nad.get("name"):
            entry: Dict[str, Any] = {"name": str(nad["name"])}
            window_choice = str(nad.get("window_choice") or "").lower()
            if window_choice in ("min", "max"):
                entry["windowChoice"] = window_choice
            measure["nonAdditiveDimension"] = entry
            if nad.get("window_groupings"):
                report.unsupported.append(
                    f"semantic model {sm_name}: measure {raw['name']!r} "
                    "non_additive_dimension.window_groupings has no contract "
                    "slot yet — dropped"
                )
        measures.append(measure)
    if measures:
        block["measures"] = measures
    return block


def _validity_params(raw: Any) -> Dict[str, bool]:
    """dbt ``validity_params`` as the contract's ``validityParams``: the flags that are set."""
    if not isinstance(raw, dict):
        return {}
    return {
        key: True
        for dbt_key, key in (("is_start", "isStart"), ("is_end", "isEnd"))
        if raw.get(dbt_key) is True
    }


#: The entity types a foreign entity joins in MetricFlow: the key of another model.
_KEY_ENTITY_TYPES = ("primary", "unique", "natural")


def _attach_relationships(contracts: List[Dict[str, Any]], report: ImportReport) -> None:
    """Write the dbt entity graph's joins as ``semantics.relationships`` (schema 0.7.7).

    MetricFlow joins a foreign entity to every primary, unique or natural entity of the
    same name in another semantic model (an SCD model's natural key included), so each
    expose of the same contract that holds one becomes a relationship target: many_to_one,
    on the two entities' columns, when both are columns their exposes declare. A target in
    another product (``--split-by``) and a key that is an expression are reported and not
    written: a relationship names an expose of its own contract and real columns
    (RFC-semantics-tier1 §4).
    """
    targets: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for index, contract in enumerate(contracts):
        for expose in contract.get("exposes") or []:
            semantics = expose.get("semantics") or {}
            for entity in semantics.get("entities") or []:
                if entity.get("type") in _KEY_ENTITY_TYPES:
                    targets.setdefault(str(entity["name"]), []).append((index, expose))

    for index, contract in enumerate(contracts):
        for expose in contract.get("exposes") or []:
            semantics = expose.get("semantics")
            if not isinstance(semantics, dict):
                continue
            for entity in semantics.get("entities") or []:
                if entity.get("type") != "foreign":
                    continue
                label = f"semantic model {semantics.get('name')}: foreign entity {entity['name']!r}"
                matches = [
                    (where, target)
                    for where, target in targets.get(str(entity["name"]), [])
                    if target is not expose
                ]
                others = sorted(str(t["exposeId"]) for where, t in matches if where != index)
                if others:
                    report.unsupported.append(
                        f"{label} joins {', '.join(others)} in another product, so no relationship "
                        "is written for that join (a relationship names an expose of its own "
                        "contract)"
                    )
                for where, target in matches:
                    if where == index:
                        _write_relationship(expose, entity, target, label, report)


def _write_relationship(
    expose: Dict[str, Any],
    entity: Dict[str, Any],
    target: Dict[str, Any],
    label: str,
    report: ImportReport,
) -> None:
    """Record ``expose``'s foreign ``entity`` joining ``target`` as one relationship."""
    from fluid_build.forge_datamodel.semantics_builder import declared_columns, entity_column

    target_entity = next(
        e
        for e in target["semantics"]["entities"]
        if str(e.get("name")) == str(entity["name"]) and e.get("type") in _KEY_ENTITY_TYPES
    )
    from_column = entity_column(entity)
    to_column = entity_column(target_entity)
    if from_column not in declared_columns(expose) or to_column not in declared_columns(target):
        report.unsupported.append(
            f"{label}: its key {from_column!r} -> {target['exposeId']}.{to_column!r} is not a "
            "column both exposes declare, so no relationship is written"
        )
        return
    relationships = expose["semantics"].setdefault("relationships", [])
    taken = {str(r.get("name")) for r in relationships}
    name = f"{expose['exposeId']}_to_{target['exposeId']}"
    if name in taken:
        name = f"{expose['exposeId']}_{entity['name']}_to_{target['exposeId']}"
    relationships.append(
        {
            "name": name,
            "to": target["exposeId"],
            "fromColumns": [from_column],
            "toColumns": [to_column],
            "cardinality": "many_to_one",
        }
    )
    report.mapped_one_to_one.append(
        f"{label} → exposes[{expose['exposeId']}].semantics.relationships[{name}] "
        f"(to {target['exposeId']})"
    )


def _pin_relationships_version(contracts: List[Dict[str, Any]], report: ImportReport) -> None:
    """Move a contract that carries relationships or validity params to the schema that holds them.

    Every other contract keeps the newest stable version, and its digest.
    """
    from fluid_build._schema_versions import marked_if_preview
    from fluid_build.forge_datamodel.semantics_builder import version_for_relationship_keys

    for contract in contracts:
        needed = version_for_relationship_keys(contract)
        if needed is None:
            continue
        report.notes.append(
            f"{contract['id']}: fluidVersion {marked_if_preview(needed)}, because the "
            f"contract carries "
            f"relationships or an SCD validity window, which only the {needed} schema holds"
        )
        contract["fluidVersion"] = needed


def _is_set(input_ref: Mapping[str, Any], setting: str) -> bool:
    if setting == "filter":
        return bool(_metric_filter_sql(dict(input_ref)))
    if setting == "alias":  # one that repeats the name changes nothing
        return bool(input_ref.get("alias")) and input_ref["alias"] != input_ref.get("name")
    return bool(input_ref.get(setting))


def _changed_inputs(inputs: Sequence[Any], *settings: str) -> List[str]:
    """What ``inputs``, a dbt metric's, say beside a name that the contract has no place for:
    ``'rev' with offset_window``. Imported by its name alone such an input is another number,
    such as this month's revenue for last month's."""
    found = []
    for each in inputs:
        if isinstance(each, Mapping):
            named = [setting for setting in settings if _is_set(each, setting)]
            if named:
                found.append(f"{str(each.get('name'))!r} with {', '.join(named)}")
    return found


def _leave_out_metrics_without_inputs(
    blocks_by_sm_name: Dict[str, Dict[str, Any]], declared: Set[str], report: ImportReport
) -> None:
    """Take out each metric with an input that was not imported, and then those that read it: the
    contract would name a metric that it does not define. ``declared`` are the metrics of the
    manifest. A ratio may read a measure too, but not one that stands in for a metric of that
    name: it would be another number."""
    blocks = list(blocks_by_sm_name.values())
    while True:
        known = {str(metric["name"]) for block in blocks for metric in block.get("metrics", [])}
        left_out = False
        for block in blocks:
            for metric in list(block.get("metrics", [])):
                missing = [m for m in metric.get("inputMetrics") or [] if m not in known]
                missing += [
                    metric[part]
                    for part in ("numerator", "denominator")
                    if metric.get(part) in declared - known
                ]
                if not missing:
                    continue
                left_out = True
                block["metrics"].remove(metric)
                report.mapped_one_to_one.remove(_metric_mapped(metric["name"]))
                report.unsupported.append(
                    f"metric {metric['name']}: its input {', '.join(map(repr, missing))} was not "
                    "imported, so it is left out"
                )
        if not left_out:
            break
    for block in blocks:
        if block.get("metrics") == []:
            del block["metrics"]


def _metric_mapped(name: str) -> str:
    return f"metric.{name} → semantics.metrics"


def _attach_metric(
    metric: Dict[str, Any],
    uid: str,
    measure_home: Dict[str, Dict[str, Any]],
    blocks_by_sm_name: Dict[str, Dict[str, Any]],
    report: ImportReport,
) -> None:
    name = str(metric.get("name") or uid.rsplit(".", 1)[-1])
    metric_type = str(metric.get("type") or "simple").lower()
    type_params = metric.get("type_params") or {}

    if metric_type not in ("simple", "ratio", "derived"):
        report.unsupported.append(
            f"metric {name}: type {metric_type!r} has no contract equivalent "
            "(cumulative/conversion land with the Tier-1 schema work) — dropped"
        )
        return

    offsets = ("offset_window", "offset_to_grain", "filter")
    if metric_type == "simple":
        changed = _changed_inputs([type_params.get("measure")], "filter")
    elif metric_type == "ratio":
        parts = [type_params.get("numerator"), type_params.get("denominator")]
        changed = _changed_inputs(parts, *offsets)
    else:
        changed = _changed_inputs(type_params.get("metrics") or [], *offsets, "alias")
    if changed:
        report.unsupported.append(
            f"metric {name}: the contract has no place for its input {'; '.join(changed)}, so it "
            "is left out"
        )
        return

    measure = type_params.get("measure")
    unsaid = [
        setting
        for setting in ("join_to_timespine", "fill_nulls_with")
        for holder in (measure if isinstance(measure, dict) else {}, type_params)
        if holder.get(setting) is not None and holder[setting] is not False  # 0 is a value
    ]
    if metric.get("time_granularity"):
        unsaid.append("time_granularity")
    if unsaid:
        report.notes.append(
            f"metric {name}: {', '.join(dict.fromkeys(unsaid))} is not in the contract, which has "
            "no place for it; it says how days without rows are shown, or the default time grain"
        )

    entry: Dict[str, Any] = {"name": name, "type": metric_type}
    if metric.get("description"):
        entry["description"] = _scrub_display_text(
            metric["description"], field_desc=f"metric {name} description", report=report
        )
    metric_owner = ((metric.get("config") or {}).get("meta") or {}).get("owner")
    if metric_owner:
        entry["owner"] = _scrub_display_text(
            metric_owner, field_desc=f"metric {name} owner", report=report
        )
    filter_sql = _metric_filter_sql(metric)
    if filter_sql:
        entry["filter"] = _flag_sql_jinja(
            filter_sql, field_desc=f"metric {name} filter", report=report
        )

    home: Optional[Dict[str, Any]] = None
    if metric_type == "simple":
        measure_name = str(((type_params.get("measure") or {}).get("name")) or "")
        if not measure_name:
            report.unsupported.append(f"metric {name}: no measure reference — dropped")
            return
        entry["measure"] = measure_name
        home = measure_home.get(measure_name)
    elif metric_type == "ratio":
        numerator = str(((type_params.get("numerator") or {}).get("name")) or "")
        denominator = str(((type_params.get("denominator") or {}).get("name")) or "")
        if not numerator or not denominator:
            report.unsupported.append(f"metric {name}: incomplete ratio inputs — dropped")
            return
        entry["numerator"] = numerator
        entry["denominator"] = denominator
        home = measure_home.get(numerator) or measure_home.get(denominator)
    else:  # derived
        expr = str(type_params.get("expr") or "")
        input_metrics = [
            str(m.get("name"))
            for m in type_params.get("metrics") or []
            if isinstance(m, dict) and m.get("name")
        ]
        if not expr or not input_metrics:
            report.unsupported.append(f"metric {name}: incomplete derived inputs — dropped")
            return
        entry["expr"] = _flag_sql_jinja(expr, field_desc=f"metric {name} expr", report=report)
        entry["inputMetrics"] = input_metrics
        for existing in blocks_by_sm_name.values():
            if any(m.get("name") in input_metrics for m in existing.get("metrics", [])):
                home = existing
                break

    if home is None:
        report.unsupported.append(
            f"metric {name}: could not resolve a home semantic model — dropped"
        )
        return
    home.setdefault("metrics", []).append(entry)
    report.mapped_one_to_one.append(_metric_mapped(name))


def _metric_filter_sql(metric: Dict[str, Any]) -> Optional[str]:
    """dbt metric filter → contract filter string. Multiple where-filters
    AND together; Jinja-templated filters pass through verbatim (the
    governed MCP query path fails closed on them; the MetricFlow export
    round-trips them untouched)."""
    filter_obj = metric.get("filter")
    if isinstance(filter_obj, str):
        return filter_obj.strip() or None
    if isinstance(filter_obj, dict):
        clauses = [
            str(f.get("where_sql_template") or "").strip()
            for f in filter_obj.get("where_filters") or []
            if isinstance(f, dict)
        ]
        clauses = [c for c in clauses if c]
        if clauses:
            return " AND ".join(f"({c})" for c in clauses) if len(clauses) > 1 else clauses[0]
    return None


# ---------------------------------------------------------------------------
# Identifier / tag sanitisation
# ---------------------------------------------------------------------------


def _safe_identifier(raw: str) -> str:
    """Keep already-valid FLUID identifiers verbatim; slugify the rest."""
    if _IDENTIFIER_RE.match(raw or ""):
        return raw
    from fluid_build.util.contract import slugify_identifier

    return slugify_identifier(raw or "", fallback="imported")


_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$|^[a-z0-9]$")


def _safe_tags(raw: Any) -> List[str]:
    """dbt tags → FLUID tag grammar (lowercase alnum + hyphens), dropping empties."""
    tags: List[str] = []
    for tag in raw or []:
        cleaned = re.sub(r"[^a-z0-9]+", "-", str(tag).lower()).strip("-")
        if cleaned and _TAG_RE.match(cleaned) and cleaned not in tags:
            tags.append(cleaned)
    return tags
