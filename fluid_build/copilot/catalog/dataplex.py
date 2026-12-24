# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Google Cloud Dataplex metadata-source catalog adapter.

Reads aspect-types, business glossary, and column-level lineage from
Dataplex — Google's governance/discovery service that sits over
BigQuery + GCS + Pub/Sub. Where the BigQuery adapter handles raw
schema reads, Dataplex provides the *governance* layer: data quality
scores, freshness SLAs, sensitivity classifications, lineage chains,
business glossary terms.

This adapter is the dual to :class:`BigQueryCatalogAdapter` —
typically operators install both, point them at the same project,
and let the V1.5 staged pipeline pick up structure (BQ) +
governance (Dataplex) in one forge.

Required Dataplex roles:

* ``roles/dataplex.metadataReader`` for entry-group + entry reads.
* ``roles/dataplex.dataLineageViewer`` for lineage chains.
* ``roles/dataplex.glossaryViewer`` for business-glossary entries.

Lazy SDK import: ``google.cloud.dataplex_v1`` lives inside
:meth:`_client` so the adapter module loads without the
``[gcp]`` extra installed.

This adapter applies all 9 patterns documented in
:mod:`fluid_build.copilot.catalog._patterns`.
"""

from __future__ import annotations

import importlib
import logging
import re
from collections.abc import Mapping
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.copilot.catalog._patterns import (
    safe_metadata_call,
    translate_permission_or_connection_error,
)
from fluid_build.copilot.catalog.base import (
    CatalogAdapter,
    CatalogConfigError,
    CatalogConnectionError,
    CatalogError,
)
from fluid_build.copilot.catalog.credentials import (
    CredentialResolver,
    DataplexCredentials,
)
from fluid_build.copilot.catalog.models import (
    CatalogColumn,
    CatalogLineage,
    CatalogScope,
    CatalogTable,
    GlossaryTerm,
    LineageRef,
)

_log = logging.getLogger(__name__)


#: Service -> module, client class, the package that has them, what to install.
_SERVICES: Dict[str, Tuple[str, str, str, str]] = {
    "catalog": (
        "google.cloud.dataplex_v1",
        "CatalogServiceClient",
        "google-cloud-dataplex",
        "data-product-forge[gcp]",
    ),
    "glossary": (
        "google.cloud.dataplex_v1",
        "BusinessGlossaryServiceClient",
        "google-cloud-dataplex",
        "data-product-forge[gcp]",
    ),
    "lineage": (
        "google.cloud.datacatalog_lineage_v1",
        "LineageClient",
        "google-cloud-datacatalog-lineage",
        "google-cloud-datacatalog-lineage",
    ),
}

#: The end of the key of the system aspect that holds a table's columns. The project before it
#: is ``dataplex-types`` or its number.
_SCHEMA_ASPECT = ".global.schema"


def _is_tabular(entry: Any) -> bool:
    """Whether an entry is a table or a view. One that names no type is not left out."""
    entry_type = str(getattr(entry, "entry_type", None) or "table").rsplit("/", 1)[-1].lower()
    return bool(re.search(r"(^|-)(table|view)(-|$)", entry_type))


def _table_place(entry: Any) -> Dict[str, Optional[str]]:
    """``name``, ``schema_name`` and ``database`` of an entry, from its fully qualified name
    (``bigquery:project.dataset.table``), else the last part of its resource name."""
    qualified = getattr(entry, "fully_qualified_name", None)
    if not qualified:
        return {"name": entry.name.split("/")[-1], "schema_name": None, "database": None}
    # A part that holds a dot itself is quoted with backticks.
    parts = [part.strip("`") for part in re.findall(r"`[^`]*`|[^.`]+", qualified.split(":", 1)[-1])]
    padded = [None, None, *parts]
    return {"name": padded[-1], "schema_name": padded[-2], "database": padded[-3]}


def _description(entry: Any) -> Optional[str]:
    """What the source system says about the entry: an entry has no description of its own."""
    return getattr(getattr(entry, "entry_source", None), "description", None) or None


def _columns(aspects: Mapping[str, Any]) -> List[CatalogColumn]:
    """The columns the schema aspect lists, or none when the entry has no such aspect."""
    schema = next((a for key, a in aspects.items() if key.endswith(_SCHEMA_ASPECT)), None)
    fields = (getattr(schema, "data", None) or {}).get("fields") or []

    def data_type(field: Mapping[str, Any]) -> str:
        name = field.get("dataType") or field.get("metadataType") or "STRING"
        return f"ARRAY<{name}>" if field.get("mode") == "REPEATED" else name

    return [
        CatalogColumn(
            name=field["name"],
            data_type=data_type(field),
            nullable=field.get("mode") != "REQUIRED",
            description=field.get("description") or None,
        )
        for field in fields
        if field.get("name")
    ]


class DataplexCatalogAdapter(CatalogAdapter):
    """Read governance metadata from Google Cloud Dataplex.

    Construction takes a typed :class:`DataplexCredentials`; use
    :meth:`from_resolver` for the canonical MCP / CLI dispatch path.
    """

    name = "dataplex"

    def __init__(self, credentials: DataplexCredentials) -> None:
        self._credentials = credentials
        self._cached_clients: Dict[str, Any] = {}

    @classmethod
    def from_resolver(
        cls,
        resolver: CredentialResolver,
        *,
        credential_id: Optional[str] = None,
        inline_credentials: Optional[Dict[str, Any]] = None,
    ) -> "DataplexCatalogAdapter":
        creds = resolver.resolve(
            catalog_name="dataplex",
            credential_type=DataplexCredentials,
            credential_id=credential_id,
            inline_credentials=inline_credentials,
        )
        return cls(credentials=creds)

    # -----------------------------------------------------------------
    # Lazy SDK import + per-call client lifecycle
    # -----------------------------------------------------------------

    def _client(self, service: str) -> Any:
        """The SDK client of one service, made on first use and kept.

        Google splits this surface over three services in two packages: the catalog
        (entries and aspects) and the business glossary in ``google-cloud-dataplex``,
        lineage in ``google-cloud-datacatalog-lineage``. Each is made only by the call
        that needs it, so reading tables never fails over the other two.
        """
        if service in self._cached_clients:
            return self._cached_clients[service]
        module, class_name, package, install = _SERVICES[service]
        try:
            sdk = importlib.import_module(module)
        except ImportError as exc:
            raise CatalogConfigError(
                message=(
                    f"{package} is not installed. The Dataplex catalog adapter needs it "
                    f"to read {service} metadata."
                ),
                suggestions=[f'Install via: pip install "{install}"'],
            ) from exc
        client_class = getattr(sdk, class_name, None)
        if client_class is None:
            raise CatalogConfigError(
                message=f"The installed {package} has no {class_name}.",
                suggestions=[f'Upgrade it: pip install --upgrade "{install}"'],
            )

        kwargs = self._credentials.to_connection_kwargs()
        sa_path = kwargs.get("credentials_path")
        try:
            if sa_path:
                from google.oauth2 import service_account  # type: ignore

                client = client_class(
                    credentials=service_account.Credentials.from_service_account_file(sa_path)
                )
            else:
                client = client_class()
        except Exception as exc:
            raise CatalogConnectionError(
                message=f"Dataplex client construction failed: {exc}",
                suggestions=[
                    "Verify GOOGLE_APPLICATION_CREDENTIALS env var or run "
                    "`gcloud auth application-default login`.",
                    "Confirm Dataplex API is enabled: "
                    "`gcloud services enable dataplex.googleapis.com`.",
                ],
                original_error=exc,
            ) from exc
        self._cached_clients[service] = client
        return client

    # -----------------------------------------------------------------
    # CatalogAdapter ABC
    # -----------------------------------------------------------------

    def list_tables(self, scope: CatalogScope) -> List[CatalogTable]:
        """List Dataplex entries (the closest analog of "tables")
        under the configured project + location.

        Dataplex entries are richer than tables — they cover BQ
        tables, GCS files, Spanner tables, etc. This adapter
        filters to entries whose entry-type indicates a tabular
        resource so the modeler-agent prompt sees a familiar shape,
        and to the scope's schema (a BigQuery dataset) when it names one.
        """
        catalog = self._client("catalog")
        parent = (
            f"projects/{self._credentials.project}/"
            f"locations/{self._credentials.location}/"
            f"entryGroups/{scope.catalog or '@bigquery'}"
        )
        try:
            entries = list(catalog.list_entries(parent=parent))
        except Exception as exc:
            raise self._translate_query_error(exc, scope=scope) from exc

        results: List[CatalogTable] = []
        for entry in entries:
            place = _table_place(entry)
            if not _is_tabular(entry) or (
                scope.schema_name and place["schema_name"] not in (None, scope.schema_name)
            ):
                continue
            if scope.tables and place["name"] not in scope.tables:
                continue
            results.append(
                CatalogTable(
                    fqn=entry.name,  # full Dataplex resource name
                    description=_description(entry),
                    catalog_specific={
                        "entry_type": getattr(entry, "entry_type", None),
                        "fully_qualified_name": getattr(entry, "fully_qualified_name", None)
                        or entry.name,
                    },
                    **place,
                )
            )
        return results

    def get_table(self, fqn: str) -> CatalogTable:
        """Fetch full entry metadata + every aspect attached.

        Aspects carry data-quality scores, freshness SLAs,
        sensitivity classifications — exactly the governance signal
        the BuilderAgent and TransformationAgent want for the
        Fluid contract's ``dataQuality`` / ``agentPolicy`` blocks
        (Sprint D wires this through).
        """
        self._client("catalog")  # outside the block below: its errors are typed already
        try:
            entry = self._entry(fqn)
        except Exception as exc:
            raise self._translate_query_error(exc, fqn=fqn) from exc

        # Extract aspect metadata into our typed shape. Aspects with
        # well-known names get hoisted to top-level fields; the rest
        # land in catalog_specific for the modeler to inspect.
        aspects = dict(getattr(entry, "aspects", {}) or {})
        quality_score = safe_metadata_call(
            lambda: (
                float(
                    aspects.get("dataplex.googleapis.com/data-quality/score", {})
                    .get("data", {})
                    .get("score", 0.0)
                )
                or None
            ),
            fallback=None,
            description="dataplex quality-score extraction",
            log_target=fqn,
        )
        freshness_sla = safe_metadata_call(
            lambda: aspects.get("dataplex.googleapis.com/freshness", {}).get("data", {}).get("sla"),
            fallback=None,
            description="dataplex freshness-sla extraction",
            log_target=fqn,
        )

        return CatalogTable(
            fqn=fqn,
            **_table_place(entry),
            description=_description(entry),
            columns=_columns(aspects),
            data_quality_score=quality_score,
            freshness_sla=freshness_sla,
            catalog_specific={"aspects_count": len(aspects)},
        )

    def _entry(self, fqn: str) -> Any:
        """One entry with its aspects. ``view`` has no keyword of its own in the SDK, and
        ``FULL`` gives only the keys of an aspect its entry type does not require."""
        return self._client("catalog").get_entry(request={"name": fqn, "view": "ALL"})

    def get_lineage(self, fqn: str) -> CatalogLineage:
        """Fetch upstream + downstream lineage for ``fqn`` from
        Dataplex's data-lineage API.

        Returns an empty :class:`CatalogLineage` (not None) when the
        resource has no lineage data — keeps consumers from
        defensively checking.
        """
        lineage_client = self._client("lineage")

        upstream: List[LineageRef] = []
        downstream: List[LineageRef] = []
        try:
            parent = f"projects/{self._credentials.project}/locations/{self._credentials.location}"
            # Lineage knows a table by its fully qualified name (``bigquery:p.d.t``), the
            # catalog by the resource name of its entry.
            if fqn.startswith("projects/"):
                fqn = self._entry(fqn).fully_qualified_name
            up = lineage_client.search_links(
                request={"parent": parent, "target": {"fully_qualified_name": fqn}}
            )
            for link in up:
                src_fqn = link.source.fully_qualified_name
                if src_fqn:
                    upstream.append(LineageRef(fqn=src_fqn, kind="upstream"))
            down = lineage_client.search_links(
                request={"parent": parent, "source": {"fully_qualified_name": fqn}}
            )
            for link in down:
                tgt_fqn = link.target.fully_qualified_name
                if tgt_fqn:
                    downstream.append(LineageRef(fqn=tgt_fqn, kind="downstream"))
        except Exception as exc:
            # Lineage is optional governance metadata; missing
            # roles on the lineage API shouldn't block ``get_table``
            # from returning useful data. Pattern 1 — soft-fail.
            _log.debug(
                "fluid.copilot.catalog.dataplex.lineage.skipped: %s — %s",
                fqn,
                exc,
            )
            return CatalogLineage()
        return CatalogLineage(upstream=upstream, downstream=downstream)

    def list_glossary_terms(self, scope: CatalogScope) -> List[GlossaryTerm]:
        """List business-glossary entries for the configured
        project/location."""
        glossary = self._client("glossary")
        parent = f"projects/{self._credentials.project}/locations/{self._credentials.location}"
        try:
            terms_list = [
                term
                for found in glossary.list_glossaries(parent=parent)
                for term in glossary.list_glossary_terms(parent=found.name)
            ]
        except Exception as exc:
            # Soft-fail — glossary may simply not be set up.
            _log.debug(
                "fluid.copilot.catalog.dataplex.glossary.skipped: %s",
                exc,
            )
            return []

        results: List[GlossaryTerm] = []
        for term in terms_list:
            results.append(
                GlossaryTerm(
                    term=getattr(term, "display_name", None) or term.name.split("/")[-1],
                    definition=getattr(term, "description", "") or "",
                    synonyms=list(getattr(term, "synonyms", []) or []),
                    domain=scope.catalog,
                )
            )
        return results

    # -----------------------------------------------------------------
    # Audit context
    # -----------------------------------------------------------------

    def audit_context(self) -> Dict[str, Any]:
        ctx = super().audit_context()
        ctx["project"] = self._credentials.project
        ctx["location"] = self._credentials.location
        ctx["auth_method"] = self._credentials.auth_method
        return ctx

    # -----------------------------------------------------------------
    # Error translation
    # -----------------------------------------------------------------

    def _translate_query_error(
        self,
        exc: Exception,
        *,
        fqn: Optional[str] = None,
        scope: Optional[CatalogScope] = None,
    ) -> CatalogError:
        target = fqn or (
            f"projects/{self._credentials.project}/locations/{self._credentials.location}"
        )
        return translate_permission_or_connection_error(
            exc,
            target=target,
            permission_grant_hint=(
                f"gcloud projects add-iam-policy-binding {self._credentials.project} "
                '--member="user:<email>" --role="roles/dataplex.metadataReader"'
            ),
            privilege_label="roles/dataplex.metadataReader (and dataLineageViewer / glossaryViewer)",
            connection_suggestions=[
                "Verify GOOGLE_APPLICATION_CREDENTIALS env var.",
                "Confirm Dataplex API is enabled: gcloud services enable dataplex.googleapis.com.",
            ],
        )


__all__ = ["DataplexCatalogAdapter"]
