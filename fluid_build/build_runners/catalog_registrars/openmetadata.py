# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""OpenMetadata catalog registrar (REST).

Translates :class:`~fluid_build.api.catalog_publication.CatalogPublicationPayload`
into OpenMetadata's Tables API shape (``PUT /api/v1/tables`` per asset),
then registers the per-asset ODCS contract against OpenMetadata's
first-class Data Contracts entity.

Two-step publish, because OpenMetadata models these separately:

1. ``PUT /api/v1/tables`` creates the table entity in the database schema the
   operator names (``database_schema``: ``service.database.schema``). A table
   that is there already is only added to, with a JSON Patch
   (:func:`._openmetadata_model.additions`). Either way it carries the FLUID-native attachments (``fluid_layer``,
   ``fluid_product_type``, the ODPS spec) in ``extension``. The server takes
   only custom properties somebody defined for tables and tags that exist, so
   both are read first; what it does not know is left out and named.
2. ``PUT /api/v1/dataContracts/odcs/yaml`` registers the asset's ODCS
   v3.1.0 document as a real ``DataContract``, resolved onto the table
   from step 1.

Step 2 matters because OpenMetadata made Data Contracts a first-class
entity in 1.10. Writing the contract only into ``extension`` (which is
what this registrar used to do) leaves it as an opaque blob: invisible to
the contracts UI, to contract search, and to validation runs. The blob is
still written as a fallback so the integration degrades cleanly against
pre-1.10 servers, where the Data Contracts route 404s.

The ODCS route needs OpenMetadata's internal entity UUID rather than an
FQN, so :meth:`_resolve_entity_id` looks the table up by name first. The
whole of step 2 is best-effort: a failure there is logged and leaves the
table publish intact, because losing the catalog entry entirely would be
a worse outcome than losing the first-class contract link.

Endpoints verified against ``DataContractResource.java`` on
open-metadata/OpenMetadata ``main`` (class ``@Path("/v1/dataContracts")``;
ODCS import at ``PUT /odcs/yaml`` with query params ``entityId``,
``entityType``, ``mode`` and ``objectName``).

The legacy ``register(product_id, expose_id, contract, classifications)``
entry point builds a payload from its args and delegates to
:meth:`register_payload` so historical callers (test fixtures,
``register_all`` per-expose iteration) keep working.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Set, Tuple

from fluid_build.api.catalog import CatalogRegistrar, RegistrationResult
from fluid_build.api.catalog_publication import (
    AssetPayload,
    CatalogPublicationPayload,
)

from ._openmetadata_model import (
    CONTRACT_PROPERTY,
    FLUID_PROPERTIES,
    PRODUCT_ID_PROPERTY,
    Refused,
    additions,
    contract_mark,
    database_schema_problem,
    in_path,
    keep_known,
    product_of,
    quoted_name,
    spellings,
    table_request,
    tables_of,
    wanted_tags,
)
from ._request_plan import (
    PlannedPublish,
    PlannedRequest,
    RequestRecorder,
    empty_catalog_answer,
    from_step,
)

LOG = logging.getLogger("fluid.acquire.catalog.openmetadata")


@dataclass
class OpenMetadataRegistrar(PlannedPublish, CatalogRegistrar):
    # Required, and first in the field order so it can have no default.
    # It used to default to ``https://openmetadata.test`` — a hostname
    # that exists only in this module's respx-mocked tests, because RFC
    # 2606 reserves ``.test`` precisely so it never resolves. A registrar
    # built without an endpoint therefore looked configured and failed on
    # first publish with a DNS error, where the operator needed "you have
    # not set FLUID_CATALOG_OPENMETADATA_URL". ``_build_openmetadata_registrar``
    # already refuses to build one (``CatalogNotConfiguredError``); dropping
    # the default closes the direct-construction path too, so a bare
    # ``OpenMetadataRegistrar()`` is a TypeError rather than an object
    # quietly aimed at a hostname. Every construction site passes
    # ``base_url=`` by keyword, so the reorder is source-compatible.
    base_url: str
    target: str = "openmetadata"
    api_token: Optional[str] = field(default=None, repr=False)
    timeout_seconds: int = 30
    #: The fully qualified name of the database schema the tables go to.
    database_schema: Optional[str] = None
    # Set only on the copy a dry run plans with (``PlannedPublish.plan``).
    _recorder: Optional[RequestRecorder] = field(default=None, repr=False, compare=False)

    def _plan_base_url(self) -> str:
        return self.base_url

    def _plan_answer(self, request: PlannedRequest, step: int) -> tuple:
        """An OpenMetadata with no such table yet, that knows FLUID's custom properties and
        every tag. The table the plan just wrote has an id, which the contract import takes
        from the read that asks for it."""
        if request.method == "GET":
            if request.path.startswith("/api/v1/metadata/types/"):
                return 200, {"customProperties": [{"name": name} for name in FLUID_PROPERTIES]}
            if request.path.startswith("/api/v1/tags/name/"):
                return 200, {}
            if request.path.startswith("/api/v1/tables/name/") and not request.params:
                return 200, {"id": from_step(step)}
        return empty_catalog_answer(request, step)

    def plan_notes(self) -> List[str]:
        return [
            "The plan assumes that OpenMetadata has the tags and, for tables, the custom "
            f"properties {', '.join(FLUID_PROPERTIES)}. A publish leaves out those it does not "
            "find and names them."
        ]

    def register_payload(self, payload: CatalogPublicationPayload) -> RegistrationResult:
        return self._publish(payload)

    def _publish(
        self, payload: CatalogPublicationPayload, only: Optional[str] = None
    ) -> RegistrationResult:
        """Publish every asset of ``payload`` that is a table, or the one named ``only``."""
        product_urn = f"forge://{payload.product.product_id}"
        misplaced = database_schema_problem(self.database_schema)
        if misplaced:
            return RegistrationResult(
                target="openmetadata", urn=product_urn, succeeded=False, error=misplaced
            )
        try:
            targets, skipped = tables_of(payload, self.database_schema)
            if only is not None:
                targets = {asset: name for asset, name in targets.items() if asset == only}
                skipped = {asset: why for asset, why in skipped.items() if asset == only}
            if not targets:
                why = "; ".join(f"{asset}: {reason}" for asset, reason in skipped.items())
                raise Refused(f"No expose of this product is a table to publish ({why}).")
            known = self._known_custom_properties()
            tags = self._known_tags(payload)
        except Exception as exc:  # noqa: BLE001
            return RegistrationResult(
                target="openmetadata", urn=product_urn, succeeded=False, error=str(exc)
            )
        last_err: Optional[str] = None
        published: List[str] = []
        # Assets whose table publish landed but whose ODCS Data Contract did
        # not — a partially-applied result the caller must be able to see.
        contract_degraded: Dict[str, str] = {}
        left_out: Set[str] = {CONTRACT_PROPERTY} - known
        kept: Dict[str, List[str]] = {}
        for asset in payload.assets:
            if asset.asset_id not in targets:
                continue
            try:
                name = self._name_there(spellings(targets[asset.asset_id], asset.platform))
                fqn = self._table_fqn(name)
                body = table_request(payload, asset, name, self.database_schema, tags)
                left_out |= keep_known(body, known)
                before, kept_there = self._write(body, fqn, payload.product.product_id)
                if kept_there:
                    kept[fqn] = kept_there
                extension = {**before, **body.get("extension", {})}
                degraded = self._publish_odcs_contract(fqn, asset, extension, known)
                if degraded:
                    contract_degraded[asset.asset_id] = degraded
                published.append(f"forge://{payload.product.product_id}/{asset.asset_id}")
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
                break
        unknown_tags = sorted(wanted_tags(payload) - tags)
        if published:
            _report_left_out(sorted(left_out), unknown_tags, skipped, kept)
        notes: Dict[str, Any] = {
            "custom_properties_left_out": sorted(left_out),
            "tags_left_out": unknown_tags,
            "exposes_skipped": skipped,
            "kept_in_catalog": kept,
        }
        metadata: Dict[str, Any] = {
            "published_assets": published,
            **{key: value for key, value in notes.items() if value},
        }
        if contract_degraded:
            metadata["odcs_contract_degraded"] = contract_degraded
            metadata["partial"] = True
        return RegistrationResult(
            target="openmetadata",
            urn=product_urn,
            succeeded=last_err is None,
            error=last_err,
            metadata=metadata,
        )

    def register(
        self,
        product_id: str,
        expose_id: str,
        contract: Dict[str, Any],
        classifications: Dict[str, List[str]],
    ) -> RegistrationResult:
        """Legacy per-expose entry point — build a single-asset payload
        and delegate to :meth:`register_payload`."""
        payload = CatalogPublicationPayload.from_contract(contract, classifications)
        urn = f"forge://{product_id}/{expose_id}"
        if not any(asset.asset_id == expose_id for asset in payload.assets):
            return RegistrationResult(
                target="openmetadata",
                urn=urn,
                succeeded=False,
                error=f"expose_id {expose_id!r} not found in contract {product_id!r}",
            )
        result = self._publish(payload, only=expose_id)
        # Surface the single-asset URN as the result's primary URN so
        # legacy callers (orchestrator iteration, mocks) keep getting
        # the per-expose URN they expect.
        return replace(result, urn=urn)

    def unregister(self, product_id: str, expose_id: str) -> RegistrationResult:
        """Refused, always, and no request is sent: whether forge made the table or only added
        to it is recorded nowhere."""
        return RegistrationResult(
            target="openmetadata",
            urn=f"forge://{product_id}/{expose_id}",
            succeeded=False,
            error=(
                f"forge does not delete the OpenMetadata table of {product_id}/{expose_id}, since "
                "it cannot tell a table it made from one it only added to: delete the table in "
                "OpenMetadata."
            ),
        )

    # ── helpers ──────────────────────────────────────────────────────

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        return headers

    def _table_fqn(self, name: str) -> str:
        return f"{self.database_schema}.{quoted_name(name)}"

    def _get(self, path: str, **params: str) -> Optional[Dict[str, Any]]:
        """The JSON object at ``path``, or ``None`` when the server has none (404)."""
        with self._http_client() as c:
            r = c.get(path, params=params, headers=self._headers())
            if r.status_code == 404:
                return None
            r.raise_for_status()
            found = r.json()
        return found if isinstance(found, dict) else {}

    def _read_table(self, fqn: str) -> Optional[Dict[str, Any]]:
        """The table with this name, one that was deleted and can be restored included."""
        return self._get(
            f"/api/v1/tables/name/{in_path(fqn)}",
            fields="columns,tags,extension",
            include="all",
        )

    def _name_there(self, names: Tuple[str, ...]) -> str:
        """The one of ``names`` OpenMetadata has, else the first: a warehouse that folds names is
        ingested in upper or in lower case, and a second table beside the real one would help
        nobody."""
        there = {
            spelling: found
            for spelling in names
            if (found := self._read_table(self._table_fqn(spelling))) is not None
        }
        live = [spelling for spelling, found in there.items() if not found.get("deleted")]
        return next(iter([*live, *there, *names]))

    def _contract_there(self, entity_id: str) -> Optional[str]:
        """The name of the table's own data contract. One it only inherits from an OpenMetadata
        data product is not its own."""
        found = self._get("/api/v1/dataContracts/entity", entityId=entity_id, entityType="table")
        return str(found.get("name")) if found and not found.get("inherited") else None

    def _known_custom_properties(self) -> Set[str]:
        """The custom properties somebody defined for tables. The server refuses a table that
        carries any other."""
        found = self._get("/api/v1/metadata/types/name/table", fields="customProperties") or {}
        return {str(item.get("name")) for item in found.get("customProperties") or []}

    def _known_tags(self, payload: CatalogPublicationPayload) -> Set[str]:
        """The tags of ``payload`` that exist. A tag's name is ``classification.tag``; the
        server refuses a table that carries one it does not have."""
        return {
            tag
            for tag in sorted(wanted_tags(payload))
            if "." in tag and self._get(f"/api/v1/tags/name/{in_path(tag)}") is not None
        }

    def _write(
        self, body: Dict[str, Any], fqn: str, product_id: str
    ) -> Tuple[Dict[str, Any], List[str]]:
        """Create the table, or add to the one that is there; the custom properties that one had,
        and what was kept of it.

        A table without a product id is the normal case: OpenMetadata's own ingestion made it.
        """
        existing = self._read_table(fqn)
        if existing is None:
            self._put(body)
            return {}, []
        owner = product_of(existing)
        if owner and owner != product_id:
            raise Refused(
                f"The OpenMetadata table {fqn} was published by the data product {owner}, and "
                f"this is {product_id}. Give one of the two another table name in "
                "binding.location.table, or another database schema."
            )
        if existing.get("deleted"):
            raise Refused(
                f"The table {fqn} was deleted in OpenMetadata and can still be restored there. "
                "Restore it, or delete it for good, and publish again."
            )
        patch, kept = additions(existing, body)
        if patch:
            self._patch(fqn, patch)
        return existing.get("extension") or {}, kept

    def _patch(self, fqn: str, patch: List[Dict[str, Any]]) -> None:
        with self._http_client() as c:
            r = c.patch(
                f"/api/v1/tables/name/{in_path(fqn)}",
                content=json.dumps(patch),
                headers={**self._headers(), "Content-Type": "application/json-patch+json"},
            )
            r.raise_for_status()

    def _put(self, body: Dict[str, Any]) -> None:

        with self._http_client() as c:
            r = c.put("/api/v1/tables", json=body, headers=self._headers())
            r.raise_for_status()

    def fetch_odcs_contract(self, fqn: str) -> Optional[str]:
        """Read an asset's ODCS contract back out of OpenMetadata.

        The read half of the loop: with this, an OpenMetadata-held contract
        can drive ``fluid plan`` / ``fluid apply``, which is what makes
        "OpenMetadata is the registry, FLUID provisions" mechanically true
        rather than aspirational.

        Two sources, in this order, and the order is the whole point:

        1. ``extension.odcs_contract`` on the Table entity, which
           :func:`._openmetadata_model.table_request` wrote verbatim. ``extension`` is a
           free-form JSON object OpenMetadata preserves byte-for-byte, so
           what was written comes back as written. That is the contract as a
           published document carries it: each build keeps only its allow-listed
           fields (its connection, SQL and runtime settings stay in the bundle),
           so a contract read back needs them from the bundle to be run.
        2. ``GET /api/v1/dataContracts/name/{fqn}/odcs/yaml``, the native
           export. Correct to prefer as a concept, but lossy today:
           ``ODCSConverter`` never reads or writes ``servers``,
           ``customProperties``, ``authoritativeDefinitions``, ``price``,
           ``support``, ``tenant`` or ``slaDefaultElement``, so a contract
           fetched this way comes back without its physical binding.
           Reported upstream as open-metadata/OpenMetadata#30493.

        Preferring the extension is therefore not a hack around the API, it
        is the only source that survives a round trip until that lands.
        Returns ``None`` when neither yields a contract.
        """
        contract = self._fetch_extension_contract(fqn)
        if contract:
            return contract
        return self._fetch_native_odcs(fqn)

    def _fetch_extension_contract(self, fqn: str) -> Optional[str]:
        """``extension.odcs_contract`` from the Table entity, if present."""

        try:
            with self._http_client() as c:
                r = c.get(
                    f"/api/v1/tables/name/{in_path(fqn)}",
                    params={"fields": "extension"},
                    headers=self._headers(),
                )
                r.raise_for_status()
                extension = (r.json() or {}).get("extension") or {}
            value = extension.get("odcs_contract")
            return value if isinstance(value, str) and value.strip() else None
        except Exception as exc:  # noqa: BLE001
            # Class-only: OpenMetadata error bodies can echo the token-bearing URL.
            LOG.debug("extension contract read failed for %s: %s", fqn, type(exc).__name__)
            return None

    def _fetch_native_odcs(self, fqn: str) -> Optional[str]:
        """OpenMetadata's own ODCS export. Lossy; see :meth:`fetch_odcs_contract`."""

        try:
            with self._http_client() as c:
                r = c.get(
                    f"/api/v1/dataContracts/name/{in_path(fqn)}/odcs/yaml",
                    headers=self._headers(),
                )
                r.raise_for_status()
                text = r.text
            return text if text and text.strip() else None
        except Exception as exc:  # noqa: BLE001
            LOG.debug("native ODCS read failed for %s: %s", fqn, type(exc).__name__)
            return None

    def _resolve_entity_id(self, fqn: str) -> Optional[str]:
        """Look up OpenMetadata's internal UUID for a table by FQN.

        The ODCS import route keys on ``entityId``, not on the FQN, so the
        contract cannot be attached without this hop. Returns ``None`` when
        the table cannot be resolved, which the caller treats as "skip the
        contract publish" rather than as a failure.
        """

        with self._http_client() as c:
            r = c.get(f"/api/v1/tables/name/{in_path(fqn)}", headers=self._headers())
            r.raise_for_status()
            entity_id = r.json().get("id")
        return str(entity_id) if entity_id else None

    def _publish_odcs_contract(
        self, fqn: str, asset: AssetPayload, extension: Dict[str, Any], known: Set[str]
    ) -> Optional[str]:
        """Register the asset's ODCS document as a first-class DataContract.

        Non-fatal by design. OpenMetadata only grew the Data Contracts entity
        in 1.10, so older servers 404 this route; the contract is still present
        in the table's ``extension`` blob either way, and the table publish has
        already succeeded by the time this runs.

        But "non-fatal" is not "invisible". The stated motivation for the Data
        Contracts route is that the extension blob is invisible to the
        contracts UI, to contract search and to validation runs — so falling
        back to exactly that state is a *partially applied* publish. It was
        logged at DEBUG and the result still said ok=True / err=None, which
        reads as full success. The degrade is now a WARNING and the reason is
        returned so :meth:`register_payload` can mark the result partial.

        A data contract somebody else wrote is not imported into: ``extension`` (the table's
        custom properties) says which one forge registered.

        Returns ``None`` on success (or when there is nothing to publish), and
        a short reason string when the contract did not land.
        """
        if not asset.odcs_yaml:
            return None
        import yaml

        try:
            entity_id = self._resolve_entity_id(fqn)
            if not entity_id:
                reason = "no resolvable entity id"
                LOG.warning(
                    "ODCS Data Contract NOT registered for %s (%s). The contract is still "
                    "in the table's extension blob, but it is invisible to the contracts "
                    "UI, contract search and validation runs.",
                    fqn,
                    reason,
                )
                return reason
            there = self._contract_there(entity_id)
            if there and there != extension.get(CONTRACT_PROPERTY):
                LOG.warning(
                    "The OpenMetadata table %s has the data contract %r, and nothing there says "
                    "that forge registered it (the custom property %s would). It is kept, and "
                    "this one is not registered. Delete it there to replace it.",
                    fqn,
                    there,
                    CONTRACT_PROPERTY,
                )
                return f"the table has the data contract {there!r}, which is kept"
            self._put_odcs_yaml(entity_id, asset.odcs_yaml)
            if CONTRACT_PROPERTY in known and not there:
                # The server names it after the ODCS document and keeps that name for good.
                name = str(yaml.safe_load(asset.odcs_yaml).get("name"))
                self._patch(fqn, contract_mark(name, extension))
            LOG.debug("Registered ODCS contract for %s", fqn)
            return None
        except Exception as exc:  # noqa: BLE001
            # Class-only: OpenMetadata error bodies can echo the token-bearing URL.
            reason = type(exc).__name__
            LOG.warning(
                "ODCS Data Contract NOT registered for %s (%s — a pre-1.10 OpenMetadata "
                "server does not serve /api/v1/dataContracts). The contract is still in "
                "the table's extension blob, but it is invisible to the contracts UI, "
                "contract search and validation runs.",
                fqn,
                reason,
            )
            return reason

    def _put_odcs_yaml(self, entity_id: str, odcs_yaml: str) -> None:
        """``PUT /api/v1/dataContracts/odcs/yaml`` with the raw ODCS document.

        ``mode=merge`` is OpenMetadata's own default and preserves fields
        that exist on the server but not in the imported document, which is
        the right semantics for a registrar that owns only part of the
        contract surface.
        """

        headers = dict(self._headers())
        headers["Content-Type"] = "application/yaml"
        with self._http_client() as c:
            r = c.put(
                "/api/v1/dataContracts/odcs/yaml",
                params={"entityId": entity_id, "entityType": "table", "mode": "merge"},
                content=odcs_yaml.encode("utf-8"),
                headers=headers,
            )
            r.raise_for_status()


def _report_left_out(
    properties: List[str], tags: List[str], skipped: Dict[str, str], kept: Dict[str, List[str]]
) -> None:
    for asset, reason in skipped.items():
        LOG.warning("The expose %s is not published to OpenMetadata: %s.", asset, reason)
    for table, what in kept.items():
        LOG.warning(
            "The OpenMetadata table %s differs from the contract. It keeps what it has, so change "
            "it there if the contract is right. It has: %s.",
            table,
            "; ".join(what),
        )
    if properties:
        LOG.warning(
            "OpenMetadata has no custom property %s for tables, so the published tables do not "
            "carry it. Define it under Settings > Custom Properties > Tables (type string) and "
            "publish again.%s",
            ", ".join(properties),
            (
                f" Without {PRODUCT_ID_PROPERTY} forge cannot tell whether a table belongs to "
                "another data product."
                if PRODUCT_ID_PROPERTY in properties
                else ""
            ),
        )
    if tags:
        LOG.warning(
            "OpenMetadata has no tag %s, so the published tables do not carry it. A tag is "
            "named classification.tag there.",
            ", ".join(repr(tag) for tag in tags),
        )


# ── Plugin registration ─────────────────────────────────────────────────

from fluid_build.api.catalog_backend import (  # noqa: E402 — register-on-import is intentional
    CatalogBackendSpec,
    CatalogCapability,
    CatalogNotConfiguredError,
    register_catalog_backend,
)

from ._factory_helpers import pick_endpoint, pick_int, pick_token  # noqa: E402


def _build_openmetadata_registrar(config: dict) -> OpenMetadataRegistrar:
    # No placeholder default. ``https://openmetadata.test`` is a hostname that
    # exists only in this module's HTTP-mocked unit tests; handing it to a real
    # publish made an *unconfigured* target dial it and report
    # "cannot resolve hostname 'openmetadata.test'" — a DNS error where the
    # operator needed "you have not set FLUID_CATALOG_OPENMETADATA_URL".
    # Refusing here is what lets the dispatcher say so; it is also what
    # ``build_registrar``'s own docstring already promised.
    endpoint = pick_endpoint(config)
    if not endpoint:
        raise CatalogNotConfiguredError("openmetadata")
    return OpenMetadataRegistrar(
        base_url=endpoint,
        api_token=pick_token(config),
        timeout_seconds=pick_int(config, "timeout", 30),
        database_schema=config.get("database_schema") or None,
    )


register_catalog_backend(
    CatalogBackendSpec(
        name="openmetadata",
        registrar_factory=_build_openmetadata_registrar,
        env_vars={
            "endpoint": (
                "FLUID_CATALOG_OPENMETADATA_URL",
                "OPENMETADATA_SERVER_URL",
                "OPENMETADATA_HOST",
            ),
            "api_token": (
                "FLUID_CATALOG_OPENMETADATA_TOKEN",
                "OPENMETADATA_JWT_TOKEN",
            ),
            "database_schema": ("FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA",),
        },
        capabilities=frozenset(
            {
                CatalogCapability.CUSTOM_PROPERTIES,
                CatalogCapability.PER_ASSET_CONTRACT,
                CatalogCapability.PRODUCT_SPECS,
                CatalogCapability.GLOSSARY_TERMS,
            }
        ),
        description="OpenMetadata via the v1 REST API",
    )
)
