# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Canonical publication payload.

Every catalog backend (DataHub / OpenMetadata / Unity / Glue /
Snowflake Horizon / future) consumes the same
:class:`CatalogPublicationPayload`. The payload is built **once per
publish** from the source FLUID contract and threaded to every backend
in the active plan; each backend's translator then projects whatever
slice of the canonical model its target catalog actually persists.

Why this layer exists:

* Before, each registrar re-parsed the raw FLUID dict. Adding a new
  field to the contract required touching every backend.
* Spec renderings (fluid YAML, ODPS, per-asset ODCS) were
  DataHub-only — even though Glue's ``Parameters`` map, Unity's
  ``properties`` map, OpenMetadata's ``extension`` field, and
  Snowflake Horizon's ``comment`` can all carry them. Centralising
  the renderers means *every* backend gets the same provenance trail
  for free.
* Lineage (``contract.consumes[]``) was DataHub-only too. With a
  canonical :class:`LineageEdge` list, any backend that knows how to
  express "this asset reads from upstream X" can wire it.
* Capabilities (declared on :class:`CatalogBackendSpec`) explicitly
  describe what each backend supports — DATA_PRODUCT, DOMAIN,
  LINEAGE, etc. — so the framework / docs can answer "which backends
  surface my domain?" without spelunking through each
  ``register_payload`` implementation.

The payload is **immutable** (``frozen=True`` dataclasses) so backends
running in parallel can share an instance without defensive copies.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Tuple

from fluid_build._extension_content import leave_out_extensions
from fluid_build.util.contract import description_text, without_masked_text

LOG = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Leaf payloads
# ---------------------------------------------------------------------------


class StandardVersions(NamedTuple):
    """The standard versions a payload's documents are written in; ``None`` is the
    exporter's default for that standard."""

    odcs: Optional[str] = None
    odps: Optional[str] = None


@dataclass(frozen=True)
class OwnerPayload:
    """Canonical product / asset ownership."""

    team: str
    email: str = ""


@dataclass(frozen=True)
class ColumnPayload:
    """One column of an asset's schema. ``native_type`` preserves the
    SQL / Avro / Parquet type literally as the contract author wrote
    it (for display + round-trip); semantic typing is the backend
    translator's job — it maps ``native_type`` to e.g. DataHub's
    ``SchemaFieldDataType`` union or Glue's column type."""

    name: str
    native_type: str
    description: str = ""
    required: bool = False
    classifications: Tuple[str, ...] = ()  # e.g. ("pii", "email")


@dataclass(frozen=True)
class LineageEdge:
    """One upstream edge: ``this_asset`` is built from
    ``upstream_product_id.upstream_expose_id``. Each backend translates
    this into its native lineage shape (DataHub UpstreamLineage, Unity
    table lineage, OpenLineage events, …).

    ``upstream_platform`` is optional because cross-platform consumes
    are rare; when absent, the translator typically defaults to the
    consuming asset's own platform (matches the DataHub registrar's
    historical behaviour).
    """

    upstream_product_id: str
    upstream_expose_id: str
    upstream_platform: Optional[str] = None
    transformation_type: str = "TRANSFORMED"


@dataclass(frozen=True)
class AssetPayload:
    """One expose of a data product — the physical asset that backs it.

    ``odcs_yaml`` is the pre-rendered Open Data Contract Standard v3.1
    document scoped to *this* asset (i.e. what
    ``DataMeshManagerProvider`` would PUT to
    ``/api/datacontracts/{product_id}.{expose_id}``). Done once at
    payload build time so backends don't each re-import the heavy
    ``OdcsProvider``.
    """

    asset_id: str
    platform: str
    location: Mapping[str, Any] = field(default_factory=dict)
    schema: Tuple[ColumnPayload, ...] = ()
    odcs_yaml: Optional[str] = None
    upstreams: Tuple[LineageEdge, ...] = ()


@dataclass(frozen=True)
class SpecBundle:
    """Pre-rendered standards-bearing specs that travel with the
    product. Both fields are optional — rendering failures degrade
    to ``None`` rather than aborting publish, and absence is honest
    about "this backend has no spec to attach"."""

    fluid_yaml: Optional[str] = None
    odps_yaml: Optional[str] = None


@dataclass(frozen=True)
class ProductPayload:
    """Canonical data product metadata. Backends that support a
    first-class "data product" entity (DataHub DataProduct, DMM
    /api/dataproducts) hydrate from these fields directly; backends
    that don't (Glue, Unity) still get the metadata as
    customProperties / comments / etc."""

    product_id: str
    name: str
    description: str = ""
    domain: str = ""
    layer: str = ""  # Bronze/Silver/Gold/Platinum
    product_type: str = ""  # SDP/ADP/CDP
    version: str = ""
    owner: Optional[OwnerPayload] = None
    tags: Tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Top-level payload + builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CatalogPublicationPayload:
    """The canonical "publish this data product" shape every backend
    consumes via :meth:`CatalogRegistrar.register_payload`.

    ``contract`` is the source FLUID dict, kept around as an escape
    hatch for backends that need fields we haven't promoted to the
    canonical model yet. Prefer the typed fields — anything frequently
    consumed should graduate out of ``contract``.
    """

    product: ProductPayload
    assets: Tuple[AssetPayload, ...]
    specs: SpecBundle = field(default_factory=SpecBundle)
    classifications: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    contract: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_contract(
        cls,
        contract: Mapping[str, Any],
        classifications: Optional[Mapping[str, List[str]]] = None,
        *,
        versions: Optional[StandardVersions] = None,
    ) -> "CatalogPublicationPayload":
        """Build the canonical payload from a raw FLUID contract dict.

        Renders the FLUID YAML, the Bitol ODPS spec, and one ODCS contract
        per expose, all best-effort: if a renderer explodes (typically
        because the contract is malformed enough that conversion fails), we
        log a warning and leave that spec as ``None`` rather than aborting.

        The standards are written in the exporters' default versions unless
        ``versions`` names others: a registrar whose catalog reads only some
        versions asks for one of those, so a change of default cannot change
        what it sends.
        """
        classifications = classifications or {}
        versions = versions or StandardVersions()
        contract = leave_out_extensions(_without_masked_text(contract), "The catalog entry")
        product = _build_product(contract)
        assets = tuple(
            _build_asset(contract, expose, odcs_version=versions.odcs)
            for expose in contract.get("exposes") or []
        )
        specs = SpecBundle(
            fluid_yaml=_render_fluid_yaml(contract),
            odps_yaml=_render_odps_yaml(contract, api_version=versions.odps),
        )
        # Normalise classifications to immutable tuples so the payload
        # stays hashable / shareable across threads.
        norm_classifications = {str(col): tuple(labels) for col, labels in classifications.items()}
        return cls(
            product=product,
            assets=assets,
            specs=specs,
            classifications=norm_classifications,
            contract=dict(contract),
        )


# ---------------------------------------------------------------------------
# Builders + renderers (module-private)
# ---------------------------------------------------------------------------


def _without_masked_text(contract: Mapping[str, Any]) -> Mapping[str, Any]:
    """``contract`` without the strings a dry run would print masked (see
    :func:`~fluid_build.util.contract.without_masked_text`), so a publish sends what its dry run
    shows. One warning says how many were left out, never which."""
    from fluid_build.providers._export_safety import report_left_out

    dropped = [0]
    kept = without_masked_text(contract, dropped)
    report_left_out("the contract a catalog is sent (text the redactor masks)", dropped[0])
    return kept


def _build_product(contract: Mapping[str, Any]) -> ProductPayload:
    metadata = contract.get("metadata") or {}
    owner_raw = metadata.get("owner") or {}
    owner = None
    if isinstance(owner_raw, Mapping):
        team = str(owner_raw.get("team") or owner_raw.get("name") or "")
        email = str(owner_raw.get("email") or "")
        if team or email:
            owner = OwnerPayload(team=team or "unknown", email=email)
    return ProductPayload(
        product_id=str(contract.get("id") or contract.get("name") or "unknown"),
        name=str(contract.get("name") or contract.get("id") or ""),
        description=description_text(contract.get("description")),
        domain=str(contract.get("domain") or "").strip(),
        layer=str(metadata.get("layer") or ""),
        product_type=str(metadata.get("productType") or ""),
        version=str(contract.get("version") or ""),
        owner=owner,
        tags=tuple(str(t) for t in contract.get("tags") or []),
    )


def _build_asset(
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    *,
    odcs_version: Optional[str] = None,
) -> AssetPayload:
    if not isinstance(expose, Mapping):
        # Defensive — schema validation should catch this earlier, but
        # the canonical layer must never raise on bad input. Return a
        # placeholder so the rest of the payload still builds.
        return AssetPayload(asset_id="<malformed>", platform="forge")
    expose_id = str(expose.get("exposeId") or expose.get("name") or expose.get("id") or "")
    binding = expose.get("binding") or {}
    platform = str((binding.get("platform") if isinstance(binding, Mapping) else None) or "forge")
    location = dict((binding.get("location") or {})) if isinstance(binding, Mapping) else {}
    contract_spec = expose.get("contract") or {}
    schema_cols = (
        contract_spec.get("schema") if isinstance(contract_spec, Mapping) else None
    ) or []
    schema = tuple(_build_column(col) for col in schema_cols if isinstance(col, Mapping))
    upstreams = tuple(
        LineageEdge(
            upstream_product_id=str(ref.get("productId") or ""),
            upstream_expose_id=str(ref.get("exposeId") or ""),
            upstream_platform=ref.get("platform"),
        )
        for ref in (contract.get("consumes") or [])
        if isinstance(ref, Mapping) and ref.get("productId") and ref.get("exposeId")
    )
    return AssetPayload(
        asset_id=expose_id,
        platform=platform,
        location=location,
        schema=schema,
        odcs_yaml=_render_odcs_yaml(contract, expose_id, version=odcs_version),
        upstreams=upstreams,
    )


def _build_column(col: Mapping[str, Any]) -> ColumnPayload:
    return ColumnPayload(
        name=str(col.get("name") or ""),
        native_type=str(col.get("type") or "string"),
        description=description_text(col.get("description")),
        required=bool(col.get("required") or False),
    )


def _published_contract(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """The contract as a catalog may hold it: builds by allow-list, every other block without
    what names or holds a credential or a connection (``providers/_export_safety``).

    A catalog is a metadata store. A build's connection (host, user, password, a URL with
    userinfo) is how the pipeline reaches its source, not metadata about the product, and the
    contract may hold a resolved value there.
    """
    from fluid_build.providers._export_safety import (
        DROP,
        carried_builds,
        report_left_out,
        strip_internal,
    )

    dropped = [0]
    out: Dict[str, Any] = {}
    for key, value in dict(contract).items():
        if key in ("builds", "build"):
            # ``build`` is the singular form older contracts write; it is held to the same list.
            kept_builds = carried_builds(value, dropped)
            if kept_builds:
                out[key] = (
                    kept_builds[0] if key == "build" and isinstance(value, Mapping) else kept_builds
                )
            continue
        # The block is read under its own key, as a nested one is: a ``location`` in it is no
        # binding's, and the key itself is held to the rule too.
        reduced = strip_internal({key: value}, dropped)
        if reduced is not DROP and key in reduced:
            out[key] = reduced[key]
    report_left_out("the FLUID spec a catalog holds", dropped[0])
    return out


def _render_fluid_yaml(contract: Mapping[str, Any]) -> Optional[str]:
    try:
        import yaml as _yaml

        return _yaml.safe_dump(_published_contract(contract), sort_keys=False)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("Failed to render FLUID YAML for canonical payload: %s", exc)
        return None


def _render_odps_yaml(
    contract: Mapping[str, Any], *, api_version: Optional[str] = None
) -> Optional[str]:
    try:
        import yaml as _yaml

        from fluid_build.providers.odps_standard import OdpsStandardProvider
        from fluid_build.providers.odps_standard.mappers.ports import (
            with_expose_ids_as_port_names,
        )

        provider = OdpsStandardProvider()
        if api_version and api_version != provider.api_version:
            from fluid_build.providers.odps_standard.validation import load_schema

            # The provider's documented per-instance override of its version.
            provider.api_version = api_version
            provider.schema = load_schema(api_version)
        odps_dict = provider.render(dict(with_expose_ids_as_port_names(contract)))
        return _yaml.safe_dump(odps_dict, sort_keys=False)
    except Exception as exc:  # noqa: BLE001
        LOG.warning(
            "Failed to render ODPS spec for canonical payload (continuing): %s",
            exc,
        )
        return None


def _render_odcs_yaml(
    contract: Mapping[str, Any], expose_id: str, *, version: Optional[str] = None
) -> Optional[str]:
    if not expose_id:
        return None

    # Two exposes resolving to one contract id would publish two different
    # schemas under a single identity. The provider refuses such an export, and
    # the broad ``except`` below would turn that refusal into an ordinary
    # "continuing without it" warning — indistinguishable from a mapper hiccup.
    # Checked here so the reason is named, and at ERROR because a catalog that
    # publishes this product will carry no ODCS for ANY of its ports.
    #
    # Deliberately not raised: this layer must never raise on bad input (see
    # ``_build_asset``), so a caller that needs the export to fail should run
    # ``fluid validate``, which rejects the same contract with the same message.
    from fluid_build.util.contract import contract_id_collision

    collision = contract_id_collision(contract)
    if collision:
        LOG.error("Refusing to render ODCS for expose %s: %s", expose_id, collision)
        return None

    try:
        import yaml as _yaml

        from fluid_build.providers.odcs import OdcsProvider

        odcs_dict = OdcsProvider(version=version).render(dict(contract), expose_id=expose_id)
        return _yaml.safe_dump(odcs_dict, sort_keys=False)
    except Exception as exc:  # noqa: BLE001
        LOG.warning(
            "Failed to render ODCS for expose %s (continuing without it): %s",
            expose_id,
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# Convenience constructors for callers that only have a CatalogAsset
# ---------------------------------------------------------------------------


def payload_from_single_asset(
    contract: Mapping[str, Any],
    classifications: Optional[Mapping[str, List[str]]] = None,
) -> CatalogPublicationPayload:
    """Alias of :meth:`CatalogPublicationPayload.from_contract` for
    clarity at call sites that wrap a single
    :class:`~fluid_build.providers.catalogs.base.CatalogAsset` (the
    legacy publish.py path)."""
    return CatalogPublicationPayload.from_contract(contract, classifications)


__all__ = [
    "StandardVersions",
    "OwnerPayload",
    "ColumnPayload",
    "LineageEdge",
    "AssetPayload",
    "SpecBundle",
    "ProductPayload",
    "CatalogPublicationPayload",
    "payload_from_single_asset",
]
