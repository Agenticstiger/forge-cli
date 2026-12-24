# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Type-aware framework for FLUID data products.

Single source of truth for the **Data Mesh productType ↔ medallion layer**
equivalence axiom and for the per-type behaviour every authoring path
shares (forge --ai, forge --blank, init --template, forge --refine,
from_data_products).

Adding a new product type is one row in ``PRODUCT_TYPES``. Adding a new
acquisition engine is one row in ``ACQUISITION_ENGINES``. The
``shape_contract`` builder is pure so every authoring path that lands
on the same ``ProductTypeAnswer`` produces a byte-identical contract
(invariant **I2**).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

LOG = logging.getLogger("fluid.forge.product_types")

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def _latest_stable_schema() -> str:
    """The newest STABLE bundled schema version."""
    from fluid_build.schema_manager import FluidSchemaManager

    return FluidSchemaManager.latest_bundled_version()


@dataclass(frozen=True)
class ProductType:
    """One row in the canonical Data Mesh / medallion registry.

    A ``ProductType`` carries every facet the authoring stack needs for
    one type:

    * naming (``code`` / ``layer`` / ``aliases``) — accept whatever the
      user types, normalise to the canonical pair;
    * engine selection (``engine_class`` / ``default_engine``) — pick
      the right runner family without hand-rolled if/elif;
    * AI behaviour (``interview_question_keys`` / ``prompt_hint``) —
      shape what the copilot asks and how it reasons;
    * composition (``allowed_upstream_types``) — enforce the data-mesh
      composition rules at validation time.
    """

    code: str  # SDP / ADP / CDP
    layer: str  # Bronze / Silver / Gold
    engine_class: str  # acquisition | transformation
    default_engine: str
    description: str
    aliases: FrozenSet[str] = frozenset()
    interview_question_keys: Tuple[str, ...] = ()
    prompt_hint: str = ""
    allowed_upstream_types: FrozenSet[str] = frozenset()
    #: Bitol ODPS v1.1.0 top-level ``type`` value (approved RFC 0029:
    #: sourceAligned / aggregate / consumerAligned). Empty for any future
    #: row with no ODPS analogue.
    odps_type: str = ""

    @property
    def canonical_names(self) -> Tuple[str, str]:
        """Both canonical aliases (``code``, ``layer``)."""
        return (self.code, self.layer)


PRODUCT_TYPES: Tuple[ProductType, ...] = (
    ProductType(
        code="SDP",
        layer="Bronze",
        engine_class="acquisition",
        default_engine="duckdb",
        description="Source-aligned data product (raw acquisition from an upstream system)",
        aliases=frozenset({"source-aligned", "source_aligned", "raw", "ingest"}),
        interview_question_keys=("source_kind", "source_uri", "schedule"),
        prompt_hint=(
            "This is a Source-Aligned Data Product (SDP / Bronze). "
            "Goal: faithful, auditable acquisition of raw data from one upstream "
            "system. Prefer schema preservation over transformation. The build "
            "section uses pattern='acquisition' and an acquisition engine; do "
            "NOT add joins, derived columns, or business logic."
        ),
        allowed_upstream_types=frozenset(),
        odps_type="sourceAligned",
    ),
    ProductType(
        code="ADP",
        layer="Silver",
        engine_class="transformation",
        default_engine="dbt",
        description="Aggregated data product (joined / cleaned / conformed across SDPs)",
        aliases=frozenset({"aggregated", "conformed", "cleaned", "integrated"}),
        interview_question_keys=("upstream_products", "join_keys", "grain"),
        prompt_hint=(
            "This is an Aggregated Data Product (ADP / Silver). "
            "Goal: clean, conformed, joined views over upstream Source-Aligned "
            "Products (and optionally other ADPs). Emphasise grain, join keys, "
            "and data quality. Use pattern='declarative' or 'embedded-logic' "
            "with a transformation engine."
        ),
        allowed_upstream_types=frozenset({"SDP", "ADP"}),
        odps_type="aggregate",
    ),
    ProductType(
        code="CDP",
        layer="Gold",
        engine_class="transformation",
        default_engine="dbt",
        description="Consumption-aligned data product (analytics / serving / metrics)",
        aliases=frozenset({"consumption-aligned", "consumption", "serving", "marts", "metrics"}),
        interview_question_keys=("consumers", "metrics", "sla"),
        prompt_hint=(
            "This is a Consumption-Aligned Data Product (CDP / Gold). "
            "Goal: fit-for-purpose marts shaped for known consumers (BI, ML "
            "training, application APIs). Emphasise consumption shape, metric "
            "definitions, semantics, and SLA. Compose from ADPs (and SDPs only "
            "when an ADP would be ceremony). CDP-from-CDP is also allowed "
            "— executive dashboards routinely build on top of mart CDPs."
        ),
        # CDP accepts SDP, ADP, AND CDP. The earlier ``frozenset({"SDP",
        # "ADP"})`` rejected CDP-from-CDP, but in practice gold-on-gold
        # composition is common: a customer-360 CDP feeds an
        # executive-dashboard CDP, a metrics-mart CDP feeds an
        # ML-feature CDP, etc. Only SDP rejects upstreams (it's the
        # raw-acquisition tier and has no upstream by definition).
        allowed_upstream_types=frozenset({"SDP", "ADP", "CDP"}),
        odps_type="consumerAligned",
    ),
)


# Bronze↔SDP, Silver↔ADP, Gold↔CDP — derived from PRODUCT_TYPES so a new
# row in the registry extends every consumer automatically. ``Platinum``
# and ``Logical`` are valid layer labels with no Data Mesh productType
# analogue — Platinum carries the legacy "platinum/curated" semantic;
# Logical is the modeling-only contract emitted by forge data-model.
LAYER_TO_PRODUCT_TYPE: Dict[str, str] = {pt.layer: pt.code for pt in PRODUCT_TYPES}
PRODUCT_TYPE_TO_LAYER: Dict[str, str] = {pt.code: pt.layer for pt in PRODUCT_TYPES}
VALID_LAYERS: FrozenSet[str] = frozenset(
    {pt.layer for pt in PRODUCT_TYPES} | {"Platinum", "Logical"}
)
VALID_PRODUCT_TYPES: FrozenSet[str] = frozenset({pt.code for pt in PRODUCT_TYPES})

# Bitol ODPS v1.1.0 ``type`` (approved RFC 0029) in both directions, derived
# from the registry rows so a new product type extends the ODPS mapping
# automatically. Consumed by providers/odps_standard/mappers/product.py.
PRODUCT_TYPE_TO_ODPS_TYPE: Dict[str, str] = {
    pt.code: pt.odps_type for pt in PRODUCT_TYPES if pt.odps_type
}
ODPS_TYPE_TO_PRODUCT_TYPE: Dict[str, str] = {
    pt.odps_type: pt.code for pt in PRODUCT_TYPES if pt.odps_type
}


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------


def get_product_type(name: str) -> Optional[ProductType]:
    """Look up a :class:`ProductType` by code, layer, or alias.

    Case-insensitive. Returns ``None`` if no match. Layer ``Platinum``
    has no Data Mesh code so it returns ``None`` here even though it is
    a valid layer for ``metadata.layer``.
    """
    if not isinstance(name, str):
        return None
    needle = name.strip().lower()
    if not needle:
        return None
    for pt in PRODUCT_TYPES:
        if needle == pt.code.lower() or needle == pt.layer.lower():
            return pt
        if any(needle == alias.lower() for alias in pt.aliases):
            return pt
    return None


# ---------------------------------------------------------------------------
# Normalisation — the equivalence axiom in one place
# ---------------------------------------------------------------------------


class ProductTypeError(ValueError):
    """Raised when ``metadata.layer`` and ``metadata.productType`` disagree.

    Carries the offending pair so callers can render specific guidance.
    """

    def __init__(
        self, message: str, *, layer: Optional[str] = None, product_type: Optional[str] = None
    ):
        super().__init__(message)
        self.layer = layer
        self.product_type = product_type


def normalize_metadata_in_place(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Fill the missing twin (layer ↔ productType) from the registry.

    After this call, both fields are populated and consistent — or the
    function raised :class:`ProductTypeError` because the user-supplied
    pair disagrees with the canonical mapping.

    Pass-through for ``Platinum`` (no productType analogue) and for
    metadata that has neither field set.
    """
    if not isinstance(metadata, dict):
        return metadata

    layer = metadata.get("layer")
    product_type = metadata.get("productType")

    if layer is not None and not isinstance(layer, str):
        raise ProductTypeError(
            f"metadata.layer must be a string, got {type(layer).__name__}",
            layer=str(layer),
            product_type=product_type,
        )
    if product_type is not None and not isinstance(product_type, str):
        raise ProductTypeError(
            f"metadata.productType must be a string, got {type(product_type).__name__}",
            layer=layer,
            product_type=str(product_type),
        )

    if layer and layer not in VALID_LAYERS:
        raise ProductTypeError(
            f"metadata.layer={layer!r} is not one of {sorted(VALID_LAYERS)}",
            layer=layer,
            product_type=product_type,
        )
    if product_type and product_type not in VALID_PRODUCT_TYPES:
        raise ProductTypeError(
            f"metadata.productType={product_type!r} is not one of "
            f"{sorted(VALID_PRODUCT_TYPES)} (SDP=Source-Aligned, "
            "ADP=Aggregated, CDP=Consumption-Aligned)",
            layer=layer,
            product_type=product_type,
        )

    if layer and product_type:
        expected = LAYER_TO_PRODUCT_TYPE.get(layer)
        if expected is None:
            raise ProductTypeError(
                f"metadata.layer={layer!r} has no Data Mesh productType "
                "analogue; either omit metadata.productType or use "
                "Bronze/Silver/Gold.",
                layer=layer,
                product_type=product_type,
            )
        if expected != product_type:
            raise ProductTypeError(
                f"metadata.layer={layer!r} and metadata.productType={product_type!r} "
                "are inconsistent. Canonical mapping: Bronze↔SDP, Silver↔ADP, Gold↔CDP.",
                layer=layer,
                product_type=product_type,
            )
        return metadata

    if layer and not product_type:
        twin = LAYER_TO_PRODUCT_TYPE.get(layer)
        if twin is not None:  # Platinum has no twin → no-op
            metadata["productType"] = twin
        return metadata

    if product_type and not layer:
        metadata["layer"] = PRODUCT_TYPE_TO_LAYER[product_type]
        return metadata

    return metadata


# ---------------------------------------------------------------------------
# Acquisition engine selection (capability-catalog query, not if/elif)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AcquisitionEngine:
    """One row in the acquisition-engine capability catalog.

    Used by :func:`select_acquisition_engine` to answer questions like
    *"engines that handle CDC + streaming"*. Adding a new engine is one
    row here, no edits to consumers.
    """

    name: str
    capabilities: FrozenSet[str]
    schemes: FrozenSet[str]
    kinds: FrozenSet[str]
    description: str = ""


# Order matters only as a tiebreaker — first match wins when multiple
# engines satisfy the same capability set.
ACQUISITION_ENGINES: Tuple[AcquisitionEngine, ...] = (
    AcquisitionEngine(
        name="duckdb",
        capabilities=frozenset({"batch", "file", "embedded"}),
        schemes=frozenset({"file", "s3", "gs", "az"}),
        kinds=frozenset({"file", "csv", "parquet", "json", "duckdb"}),
        description="Local / embedded batch acquisition (default for SDP).",
    ),
    AcquisitionEngine(
        name="dlt",
        capabilities=frozenset({"batch", "rest", "api", "incremental"}),
        schemes=frozenset({"http", "https"}),
        kinds=frozenset({"rest", "api", "graphql", "custom"}),
        description="LLM-native Python source generator (great for custom REST/GraphQL).",
    ),
    AcquisitionEngine(
        name="airbyte",
        capabilities=frozenset({"batch", "managed_connectors", "saas"}),
        schemes=frozenset({"airbyte"}),
        kinds=frozenset({"airbyte", "saas", "salesforce", "stripe", "hubspot"}),
        description="Managed connector catalog for SaaS sources.",
    ),
    AcquisitionEngine(
        name="meltano",
        capabilities=frozenset({"batch", "singer", "open_source_connectors"}),
        schemes=frozenset({"meltano", "singer"}),
        kinds=frozenset({"singer", "tap", "meltano"}),
        description="Singer/tap-based open-source acquisition.",
    ),
    AcquisitionEngine(
        name="kafka_connect",
        capabilities=frozenset({"streaming", "kafka"}),
        schemes=frozenset({"kafka"}),
        kinds=frozenset({"kafka", "kafka_connect"}),
        description="Streaming acquisition via Kafka Connect.",
    ),
    AcquisitionEngine(
        name="debezium",
        capabilities=frozenset({"streaming", "cdc", "kafka"}),
        schemes=frozenset({"debezium"}),
        kinds=frozenset({"debezium", "cdc", "postgres-cdc", "mysql-cdc"}),
        description="Change-data-capture from transactional databases.",
    ),
)


def list_acquisition_engines(
    *, capabilities: Optional[FrozenSet[str]] = None
) -> List[AcquisitionEngine]:
    """Query the acquisition catalog by capability set.

    Returns engines whose ``capabilities`` superset *capabilities*.
    With no filter, returns every engine in registration order.
    """
    if not capabilities:
        return list(ACQUISITION_ENGINES)
    return [e for e in ACQUISITION_ENGINES if capabilities <= e.capabilities]


def select_acquisition_engine(
    *,
    source_kind: Optional[str] = None,
    source_uri: Optional[str] = None,
    capabilities: Optional[FrozenSet[str]] = None,
) -> AcquisitionEngine:
    """Pick the canonical acquisition engine for an SDP source.

    Resolution order (each step short-circuits if it produces a unique match):

    1. **Capabilities filter** — if the caller asked for ``cdc`` + ``streaming``,
       only engines exposing both stay in the running.
    2. **Kind exact match** — e.g. ``salesforce`` → airbyte.
    3. **URI scheme match** — e.g. ``kafka://...`` → kafka_connect.
    4. **Fallback** — first engine in the filtered list, defaulting to ``duckdb``.

    The return is always one engine; never raises so the AI path can
    proceed and the user can override later.
    """
    candidates = list_acquisition_engines(capabilities=capabilities)
    if not candidates:
        candidates = list(ACQUISITION_ENGINES)

    if source_kind:
        kind_l = source_kind.strip().lower()
        for engine in candidates:
            if kind_l in engine.kinds:
                return engine

    if source_uri:
        try:
            scheme = (urlparse(source_uri).scheme or "").lower()
        except Exception:
            scheme = ""
        if scheme:
            for engine in candidates:
                if scheme in engine.schemes:
                    return engine

    for engine in candidates:
        if engine.name == "duckdb":
            return engine
    return candidates[0]


# ---------------------------------------------------------------------------
# Composition rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompositionViolation:
    """One illegal upstream reference."""

    upstream_id: str
    upstream_type: Optional[str]
    target_type: str
    reason: str


# Directory names that never hold sibling FLUID contracts. Skipping them
# keeps the workspace scan from descending into version-control internals,
# dependency caches, and virtualenvs — the trees that make ``rglob`` slow
# without ever yielding a ``*.fluid.yaml`` worth parsing.
_SCAN_SKIP_DIRS: FrozenSet[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "site-packages",
        ".idea",
        ".vscode",
        "dist",
        "build",
        ".eggs",
    }
)

# Marker files/dirs that identify a project/workspace root. The ancestor
# walk stops once it finds one of these — a contract that lives inside a
# real project never needs to look above the project boundary, and
# stopping there prevents the scan from escaping into ``/tmp``, ``/var``,
# or ``/`` when the contract sits in a shallow path.
_WORKSPACE_BOUNDARY_MARKERS: Tuple[str, ...] = (
    ".git",
    ".fluid",
    "fluid.yaml",
    "pyproject.toml",
    ".hg",
    ".svn",
)

# Hard cap on ancestor levels — a backstop for the (rare) case where no
# boundary marker exists anywhere above the contract.
_MAX_ANCESTOR_LEVELS = 3


def _is_workspace_boundary(directory: Path) -> bool:
    """True if *directory* contains a project-root marker."""
    for marker in _WORKSPACE_BOUNDARY_MARKERS:
        try:
            if (directory / marker).exists():
                return True
        except OSError:  # pragma: no cover — defensive (permissions, etc.)
            continue
    return False


def _resolve_scan_roots(
    workspace_root: Optional[Path],
    contract_path: Optional[Path],
) -> List[Path]:
    """Resolve the workspace search roots for composition scanning.

    Explicit ``workspace_root`` wins. Otherwise walk up from the
    contract directory, **stopping at the first workspace boundary**
    (a dir with ``.git`` / ``.fluid`` / ``pyproject.toml`` / …) so the
    scan can never escape into ``/tmp`` or ``/``. Falls back to cwd.
    """
    if workspace_root is not None:
        return [Path(workspace_root)]
    if contract_path is None:
        return [Path.cwd()]

    base = Path(contract_path).parent
    roots: List[Path] = [base]
    # If the contract directory itself is a workspace root, don't walk up
    # at all — the contract's own directory is the bounded scan root.
    if _is_workspace_boundary(base):
        return roots
    cur = base
    for _ in range(_MAX_ANCESTOR_LEVELS):
        parent = cur.parent
        if parent == cur:  # reached filesystem root
            break
        cur = parent
        roots.append(cur)
        if _is_workspace_boundary(cur):
            # This ancestor is the workspace boundary — include it and
            # stop. Everything above it is out of scope.
            break
    return roots


class _ProductTypeIndex(Dict[str, Optional[str]]):
    """``{product id: productType code}`` (:func:`_build_product_type_index`), and
    ``unreadable``: how many ``*.fluid.yaml`` files the scan could not read."""

    unreadable: int = 0


def _build_product_type_index(
    roots: List[Path],
    self_path: Optional[Path],
) -> _ProductTypeIndex:
    """Scan ``roots`` ONCE and index ``{product id: productType code}``.

    Each root is walked a single time and each ``*.fluid.yaml`` file is
    composed at most once, regardless of how many ``consumes[]`` entries
    will be looked up against the result. Dot-dirs, VCS internals, and
    dependency caches are skipped so the walk stays bounded even when a
    root sits high in the tree.

    A contract is read as every command reads it, composed where the values
    the index needs (``id``, ``metadata.productType``, ``metadata.layer``)
    come from a ``$ref`` (:func:`fluid_build.loader.load_contract_fields`), so
    an upstream whose ``metadata`` is kept in a fragment has its productType,
    and the loader's billion-laughs and ref-root protections apply. A file
    that cannot be read contributes nothing, and one broken neighbour must not
    stop the walk: it is counted in ``unreadable`` and logged at DEBUG
    (:func:`_note_unreadable`). Whether a consumer needs to hear of it is for
    :func:`validate_composition_for_contract`, which knows what it consumes.

    What the scan parses is kept between calls (:mod:`fluid_build.forge._composition_cache`),
    so a later call parses only the files whose bytes changed; the walk and its order are the same.
    """
    from fluid_build.forge._composition_cache import ScanCache
    from fluid_build.loader import noting_composed

    index = _ProductTypeIndex()
    cache = ScanCache.for_roots(roots, _is_workspace_boundary)
    with noting_composed() as composed:
        for candidate, resolved in _scan_candidates(roots):
            if self_path is not None and resolved == self_path:
                cache.carry(candidate)
                continue
            try:
                fields = cache.fields(candidate, _index_fields, composed)
            except Exception as exc:  # noqa: BLE001 - one broken contract must not stop the walk
                index.unreadable += 1
                _note_unreadable(candidate, exc)
                continue
            entry = _product_type_entry(fields)
            if entry is not None:
                # First-writer-wins keeps the result deterministic.
                index.setdefault(*entry)
    cache.save()
    return index


def _scan_candidates(roots: List[Path]) -> Iterator[Tuple[Path, Path]]:
    """``(file, its resolved path)`` for each ``*.fluid.yaml`` under ``roots``, in walk order:
    each root walked once and each file yielded once, however the roots overlap."""
    seen_files: set[Path] = set()
    seen_roots: set[Path] = set()
    for root in roots:
        try:
            resolved_root = root.resolve()
        except OSError:  # pragma: no cover - defensive
            resolved_root = root
        if resolved_root in seen_roots:
            continue
        seen_roots.add(resolved_root)
        if not root.exists():
            continue
        for candidate in _iter_fluid_yaml(root):
            try:
                resolved = candidate.resolve()
            except OSError:  # pragma: no cover - defensive
                resolved = candidate
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            yield candidate, resolved


def _product_type_entry(
    fields: Optional[Tuple[str, Optional[str]]],
) -> Optional[Tuple[str, Optional[str]]]:
    """``(product id, productType code)`` from :func:`_index_fields`' ``(id, as written)``."""
    if fields is None:
        return None
    pid, written = fields
    pt = get_product_type(written) if written else None
    return pid, pt.code if pt else None


def _index_fields(candidate: Path) -> Optional[Tuple[str, Optional[str]]]:
    """``(product id, productType as written)`` of the contract at ``candidate``: its
    ``metadata.productType``, else its ``metadata.layer``, else ``None``.

    ``None`` when the contract names no ``id``; raises when it does not
    compose. What the scan keeps between calls (:mod:`fluid_build.forge._composition_cache`):
    it depends on the contract alone, and the mapping to a code is applied each time. A change
    to what it returns for the same bytes must raise ``_composition_cache.FORMAT``.

    The contract is another product's, read for two values: its ref warnings
    (a ``$ref`` pointer without its ``/``, a target suffix a ``$ref`` does not
    know) are DEBUG lines here, left for its own author to see when composing
    it (:func:`fluid_build.contract_refs.quiet_ref_warnings`). As WARNINGs they
    named that product's files to this run, which a service hands back to its
    caller, another tenant.
    """
    from fluid_build.contract_refs import quiet_ref_warnings
    from fluid_build.loader import load_contract_fields

    with quiet_ref_warnings(
        "the composition rule read this contract only for its id and productType"
    ):
        data = load_contract_fields(candidate, "id", "metadata.productType", "metadata.layer")
    pid = data.get("id")
    if not pid:
        return None
    metadata = data.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    raw = metadata.get("productType") or metadata.get("layer")
    return str(pid), str(raw) if raw else None


def _note_unreadable(candidate: Path, exc: Exception) -> None:
    """DEBUG: the scan could not read ``candidate``, and why (``composition_index_skip``).

    Not a WARNING: the scan reads every ``*.fluid.yaml`` under its roots, which
    climb above the consumer's project when no workspace marker stops them, so
    a WARNING per file fired on every run for files the run has nothing to do
    with (a Jinja template of a contract is one), and named them, with their
    errors, to whoever reads the log. :func:`validate_composition_for_contract`
    warns instead, once, when the file may be the one a consumed product needs.

    The file is named whole, its control characters spelled: a path is bounded,
    and its end is the file's name. The reason is :func:`_skip_reason`, quoted
    as written, up to :data:`_SKIP_REASON_CHARS` characters.
    """
    from fluid_build.util.excerpt import excerpt, spelled

    LOG.debug(
        "composition_index_skip: %s could not be read: %s",
        spelled(str(candidate)),
        excerpt(_skip_reason(exc), _SKIP_REASON_CHARS),
        extra={"event": "composition_index_skip", "path": str(candidate)},
    )


#: How many characters of a reason :func:`_note_unreadable` quotes. A reason names
#: files, so the 200 characters of an excerpt could end inside a path, before the key
#: and the line it is about; and it may quote a ``$ref`` as written, of any size,
#: which this bounds.
_SKIP_REASON_CHARS = 4096


def _skip_reason(exc: Exception) -> str:
    """Why a contract could not be read: the deepest error of ``exc``'s ``raise ... from``
    chain that still names the file it is about, else ``exc``.

    A key written twice in a fragment the contract refs is a ``DuplicateKeyError``
    (naming the fragment, the line and the key) under the ref error that led to it,
    whose message names the ref and the contract first; a file that cannot be read
    is an ``OSError`` with its ``filename``. An error further down that names no
    file is not quoted: PyYAML calls its input ``<unicode string>``, and the error
    around it says which file that was. Quoted as written: shortening a path inside
    it (``str.replace``) turned another path holding it into a file that does not
    exist.
    """
    from fluid_build.util.safe_yaml import DuplicateKeyError

    chosen: BaseException = exc
    seen = {id(exc)}
    cause = exc.__cause__
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if (isinstance(cause, DuplicateKeyError) and cause.name) or (
            isinstance(cause, OSError) and cause.filename
        ):
            chosen = cause
        cause = cause.__cause__
    return str(chosen).strip() or type(chosen).__name__


#: How many of the products it could not check the composition warning names.
_UNCHECKED_NAMED = 5


def _warn_unchecked_upstreams(product_ids: List[str], unreadable: int) -> None:
    """WARN, once for the contract being validated, that the composition rule cannot
    check the products in ``product_ids`` it consumes (``composition_upstream_unchecked``).

    No contract the scan read defines them, and it could not read ``unreadable``
    files, any of which may: a key written twice is one way (SG-18), where
    0.25.0 read the last value and the rule applied. The warning quotes only
    the consumer's own values, the first :data:`_UNCHECKED_NAMED` product ids,
    and counts the files; each file and why it could not be read is at DEBUG
    (:func:`_note_unreadable`). The scan's roots can climb above the consumer's
    project, and a service hands the log back to its caller
    (:func:`fluid_build.engine.validate` returns it as ``stderr``), so naming a
    file or quoting its error would show one caller another's files.
    """
    from fluid_build.util.excerpt import excerpt

    event = "composition_upstream_unchecked"
    named = [f"'{excerpt(pid)}'" for pid in product_ids[:_UNCHECKED_NAMED]]
    rest = len(product_ids) - len(named)
    if rest:
        products = f"products {', '.join(named)} and {rest} more"
    elif len(named) > 1:
        products = f"products {', '.join(named[:-1])} and {named[-1]}"
    else:
        products = f"product {named[0]}"
    LOG.warning(
        "%s: the composition rule cannot check the consumed %s: no contract the workspace "
        "scan read defines %s, and the scan could not read %d contract file%s. The DEBUG log "
        "(fluid --log-level DEBUG) names each file it could not read, and why.",
        event,
        products,
        "it" if len(product_ids) == 1 else "them",
        unreadable,
        "" if unreadable == 1 else "s",
        extra={"event": event, "product_ids": list(product_ids), "unreadable_files": unreadable},
    )


def _iter_fluid_yaml(root: Path):
    """Yield every ``*.fluid.yaml`` under *root*, skipping noise dirs.

    A bounded replacement for ``root.rglob("*.fluid.yaml")``: it prunes
    ``_SCAN_SKIP_DIRS`` and any other dot-directory so the traversal
    never descends into VCS internals, virtualenvs, or dependency
    caches — the trees that make an unbounded ``rglob`` pathological.
    """
    stack: List[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:  # pragma: no cover — unreadable dir
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    name = entry.name
                    if name in _SCAN_SKIP_DIRS or name.startswith("."):
                        continue
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".fluid.yaml"):
                    yield Path(entry.path)
            except OSError:  # pragma: no cover — defensive
                continue


def validate_composition_for_contract(
    contract: Dict,
    *,
    workspace_root: Optional[Path] = None,
    contract_path: Optional[Path] = None,
    scan: bool = True,
) -> List[CompositionViolation]:
    """Validate ``consumes[]`` composition for a hand-authored contract.

    Resolves this contract's ``metadata.productType`` (or the
    equivalent layer mapping) and looks up each upstream's productType
    by walking ``workspace_root`` for matching ``*.fluid.yaml`` files.

    The workspace is scanned **exactly once** per call — every
    ``*.fluid.yaml`` is parsed at most once and the result is indexed
    by ``id``, so a contract with N ``consumes[]`` entries does N dict
    lookups rather than N full-filesystem walks. The ancestor walk that
    resolves the scan root stops at the first workspace boundary
    (``.git`` / ``.fluid`` / ``pyproject.toml`` / …) so it can never
    escape into ``/tmp`` or ``/``.

    ``scan=False`` reads no other contract, so every upstream's type is unknown.

    Returns the list of :class:`CompositionViolation`s — empty when
    every consume is consistent OR when the upstream's productType
    couldn't be resolved (best-effort: we don't fail closed on missing
    catalog data because that would over-block legitimate
    cross-workspace consumes).

    Used by ``cli/validate.py::_validate_contract_for_version`` so
    ``fluid validate`` surfaces composition violations the same way it
    surfaces sovereignty / agent-policy violations. The previously
    standalone :func:`validate_composition` keeps its callers (the
    ``forge_datamodel.from_data_products`` pipeline) but now shares
    the rule definition with ``fluid validate``.
    """
    metadata = contract.get("metadata") or {}
    target_raw = metadata.get("productType") or metadata.get("layer")
    if not target_raw:
        return []
    target_pt = get_product_type(str(target_raw))
    if target_pt is None:
        return []

    consumes = contract.get("consumes") or []
    if not consumes:
        return []

    roots = _resolve_scan_roots(workspace_root, contract_path) if scan else []
    self_path: Optional[Path] = None
    if contract_path is not None:
        try:
            self_path = Path(contract_path).resolve()
        except OSError:  # pragma: no cover - defensive
            self_path = None

    # One scan, one index — reused for every ``consumes[]`` entry below.
    type_index = _build_product_type_index(roots, self_path) if roots else _ProductTypeIndex()

    upstream_types: Dict[str, Optional[str]] = {}
    for c in consumes:
        ref = c.get("productId") or c.get("ref") or c.get("provider")
        if not ref:
            continue
        upstream_types[str(ref)] = type_index.get(str(ref))

    # A consumed product missing from the index is checked against nothing.
    # When a file the scan could not read may be the one defining it, say so.
    if type_index.unreadable:
        unchecked = [ref for ref in upstream_types if ref not in type_index]
        if unchecked:
            _warn_unchecked_upstreams(unchecked, type_index.unreadable)

    return validate_composition(target_type=target_pt.code, upstream_types=upstream_types)


def validate_composition(
    *, target_type: str, upstream_types: Mapping[str, Optional[str]]
) -> List[CompositionViolation]:
    """Validate composition rules against ``allowed_upstream_types``.

    *target_type*: the product type being authored (SDP / ADP / CDP).

    *upstream_types*: mapping of upstream contract id → its product type
    (or ``None`` if unknown — treated as a violation only when the
    target type accepts a non-empty set; SDP rejects all upstreams).
    """
    target = get_product_type(target_type)
    if target is None:
        return []

    violations: List[CompositionViolation] = []
    allowed = target.allowed_upstream_types

    if not allowed:
        for uid, _utype in upstream_types.items():
            violations.append(
                CompositionViolation(
                    upstream_id=uid,
                    upstream_type=_utype,
                    target_type=target.code,
                    reason=(
                        f"{target.code} ({target.description}) does not accept upstream products."
                    ),
                )
            )
        return violations

    for uid, utype in upstream_types.items():
        if utype is None:
            violations.append(
                CompositionViolation(
                    upstream_id=uid,
                    upstream_type=None,
                    target_type=target.code,
                    reason="Upstream productType is unknown — cannot verify composition.",
                )
            )
            continue
        utype_norm_pt = get_product_type(utype)
        utype_code = utype_norm_pt.code if utype_norm_pt else utype
        if utype_code not in allowed:
            violations.append(
                CompositionViolation(
                    upstream_id=uid,
                    upstream_type=utype_code,
                    target_type=target.code,
                    reason=(
                        f"{target.code} accepts upstreams of type "
                        f"{sorted(allowed)} but {uid!r} is {utype_code}."
                    ),
                )
            )
    return violations


# ---------------------------------------------------------------------------
# The pure builder — every authoring path goes through here
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProductTypeAnswer:
    """Frozen, hashable record of every decision an authoring path made.

    Two ProductTypeAnswers that compare equal MUST produce byte-equivalent
    contracts via :func:`shape_contract`. This is the I2 invariant.
    """

    product_type: str  # SDP / ADP / CDP — must resolve via get_product_type
    name: str
    domain: str = "analytics"
    owner_team: str = "data-team"
    owner_email: str = ""  # blank: left out of the contract
    description: Optional[str] = None
    # default_factory, not a literal: a dataclass default is evaluated once at
    # class-creation time, so a literal here freezes the version at whatever was
    # current when it was typed. Lazily imported inside the factory to keep
    # jsonschema off the --help path.
    fluid_version: str = field(default_factory=_latest_stable_schema)

    # SDP-specific
    source_kind: Optional[str] = None
    source_uri: Optional[str] = None
    transform_engine: Optional[str] = None  # CLI override; None ⇒ default_engine
    used_dlt_generation: bool = False
    dlt_source_module: Optional[str] = None

    # ADP/CDP-specific — composition
    upstream_products: Tuple[Tuple[str, str], ...] = ()  # ((id, ref), …)

    # Optional governance / sovereignty pass-through
    jurisdiction: Optional[str] = None
    regulatory_framework: Tuple[str, ...] = ()
    data_sensitivity: Optional[str] = None

    # Schema seed for the single exposes[] entry
    columns: Tuple[Tuple[str, str, bool], ...] = (("id", "integer", True),)


def _sanitize_id_segment(s: str) -> str:
    """Lowercase, collapse non-id chars to underscore, strip edges."""
    out: List[str] = []
    for ch in (s or "").strip().lower():
        if ch.isalnum() or ch in "-_":
            out.append(ch)
        else:
            out.append("_")
    cleaned = "".join(out).strip("_-.") or "product"
    return cleaned


def _engine_block(answer: ProductTypeAnswer, pt: ProductType) -> Dict[str, Any]:
    """Build the single ``builds[]`` entry for the contract.

    Schema-driven: every property here is exactly what fluid-schema-0.7.3
    expects. ``trigger.type`` is ``schedule`` (NOT ``scheduled``);
    ``acquisition`` source carries ``kind`` + ``mode`` per ``acquisitionSource``;
    transformation properties carry ``sql`` per ``embedded-logic``.
    """
    if pt.engine_class == "acquisition":
        engine = (
            answer.transform_engine
            or select_acquisition_engine(
                source_kind=answer.source_kind, source_uri=answer.source_uri
            ).name
        )
        # ``acquisitionSource`` requires ``kind`` + ``mode``. The schema
        # enumerates mode ∈ {full_refresh, incremental_append,
        # incremental_dedup, incremental_merge, cdc, streaming}. Default
        # to ``full_refresh`` (snapshot semantics) — universally
        # supported by every engine in the catalog.
        source: Dict[str, Any] = {
            "kind": (answer.source_kind or "filesystem").lower(),
            "mode": "full_refresh",
        }
        if answer.source_uri:
            source["connection"] = {"uri": answer.source_uri}
        properties: Dict[str, Any] = {"source": source}
        if answer.used_dlt_generation and answer.dlt_source_module:
            engine = "dlt"
            # dlt-specific marker rides alongside acquisitionSource as a
            # connection extension; the engine reads source_module from
            # connection.uri-style paths.
            source["connection"] = source.get("connection") or {}
            source["connection"]["module"] = answer.dlt_source_module
        return {
            "id": "main_acquisition",
            "pattern": "acquisition",
            "engine": engine,
            "properties": properties,
            "execution": {
                "trigger": {"type": "schedule", "cron": "0 * * * *"},
                "runtime": {"platform": "local", "resources": {"cpu": "1", "memory": "2Gi"}},
            },
        }

    # Transformation: ADP / CDP — embedded-logic SQL is the most
    # broadly compatible default. The LLM later replaces the seed SQL
    # with the real transformation; the seed only needs to validate.
    engine = answer.transform_engine or pt.default_engine
    properties = {"sql": "SELECT 1 AS id"}
    return {
        "id": "main_transform",
        "pattern": "embedded-logic",
        "engine": engine,
        "properties": properties,
        "execution": {
            "trigger": {"type": "manual"},
            "runtime": {"platform": "local", "resources": {"cpu": "1", "memory": "2Gi"}},
        },
    }


def _consumes_block(answer: ProductTypeAnswer) -> List[Dict[str, str]]:
    """Build the ``consumes[]`` array per fluid-schema-0.7.3.

    Schema requires ``productId`` + ``exposeId`` per consumeRef. The
    answer's ``upstream_products`` carries ``(product_id, expose_id)``
    tuples — second element is the *exposeId* of that product, not a
    file ref.
    """
    consumes: List[Dict[str, str]] = []
    for product_id, expose_id in answer.upstream_products:
        consumes.append({"productId": product_id, "exposeId": expose_id})
    return consumes


def shape_contract(answer: ProductTypeAnswer) -> Dict[str, Any]:
    """Pure: ProductTypeAnswer → FLUID contract dict.

    Same answer produces a byte-identical contract every time. This is
    the function every authoring path (forge --ai, forge --blank,
    init --template, forge --refine, from_data_products) MUST funnel
    through.
    """
    pt = get_product_type(answer.product_type)
    if pt is None:
        raise ProductTypeError(
            f"Unknown product type {answer.product_type!r}; expected one of "
            f"{sorted(VALID_PRODUCT_TYPES)} or a layer name.",
            product_type=answer.product_type,
        )

    name = _sanitize_id_segment(answer.name)
    expose_name = f"{name}_output"
    columns = [
        {"name": col_name, "type": col_type, "required": required}
        for (col_name, col_type, required) in answer.columns
    ]

    metadata: Dict[str, Any] = {
        "layer": pt.layer,
        "productType": pt.code,
        "owner": {
            "team": answer.owner_team,
            **({"email": answer.owner_email} if answer.owner_email else {}),
        },
    }
    normalize_metadata_in_place(metadata)

    contract: Dict[str, Any] = {
        "fluidVersion": answer.fluid_version,
        "kind": "DataProduct",
        "id": f"{pt.layer.lower()}.{answer.domain}.{name}_v1",
        "name": answer.name,
        "description": answer.description or f"FLUID {pt.code} ({pt.layer}) — {answer.name}",
        "domain": answer.domain,
        "metadata": metadata,
        "consumes": _consumes_block(answer),
        "builds": [_engine_block(answer, pt)],
        "exposes": [
            {
                "exposeId": expose_name,
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": f"runtime/out/{expose_name}.csv"},
                },
                "contract": {"schema": columns},
            }
        ],
    }

    if answer.jurisdiction or answer.regulatory_framework:
        sov: Dict[str, Any] = {"enforcementMode": "strict"}
        if answer.jurisdiction:
            sov["jurisdiction"] = answer.jurisdiction
        if answer.regulatory_framework:
            sov["regulatoryFramework"] = list(answer.regulatory_framework)
        contract["sovereignty"] = sov

    if answer.data_sensitivity in ("confidential", "restricted"):
        contract["exposes"][0]["policy"] = {
            "agentPolicy": {
                "deniedUseCases": ["training", "fine_tuning"],
                "canStore": False,
                "canReason": False,
                "auditRequired": True,
            }
        }

    return contract


# ---------------------------------------------------------------------------
# Scaffold (filesystem layout for the contract)
# ---------------------------------------------------------------------------


def scaffold_files(contract: Mapping[str, Any], target_dir: str) -> Dict[str, str]:
    """Pure mapping of relative-path → file contents for the contract.

    Returned map is suitable for round-tripping through any writer. The
    SDP-with-dlt path adds a ``sources/<name>.py`` entry (caller fills
    in the LLM-generated body); other paths get the contract YAML only.
    """
    import yaml  # local import — keeps top-level light for tests

    name = _sanitize_id_segment(contract.get("name") or "product")
    files: Dict[str, str] = {
        "contract.fluid.yaml": yaml.safe_dump(dict(contract), sort_keys=False),
    }

    pt_code = (contract.get("metadata") or {}).get("productType")
    pt = get_product_type(pt_code) if pt_code else None
    if pt and pt.engine_class == "acquisition":
        builds = contract.get("builds") or []
        if builds and (builds[0].get("engine") == "dlt"):
            module_path = (
                builds[0].get("properties", {}).get("dlt", {}).get("source_module")
                or f"./sources/{name}.py"
            )
            relpath = module_path.lstrip("./")
            files[relpath] = (
                "# Placeholder dlt source — overwritten by generate_dlt_source.\n"
                "import dlt\n\n\n"
                "@dlt.source\n"
                f"def {name}_source():\n"
                "    return ()\n"
            )

    _ = target_dir  # reserved for future absolute-path emission
    return files


__all__ = [
    "ACQUISITION_ENGINES",
    "AcquisitionEngine",
    "CompositionViolation",
    "LAYER_TO_PRODUCT_TYPE",
    "PRODUCT_TYPES",
    "PRODUCT_TYPE_TO_LAYER",
    "ProductType",
    "ProductTypeAnswer",
    "ProductTypeError",
    "VALID_LAYERS",
    "VALID_PRODUCT_TYPES",
    "get_product_type",
    "list_acquisition_engines",
    "normalize_metadata_in_place",
    "scaffold_files",
    "select_acquisition_engine",
    "shape_contract",
    "validate_composition",
    "validate_composition_for_contract",
]
