# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Logical-stage facade delegating to the composed ModelerAgent.

The coordinator (``copilot/agents/coordinator.py``) calls
``LogicalAgent.from_intent`` / ``from_tables`` / ``from_catalog`` as the
public Logical-stage entry points.

V1.5 added :meth:`from_catalog`: pull a ``CatalogTable[]`` list from a
configured metadata-source catalog (Snowflake / Unity / …), translate
each catalog table into the existing ``TableDefinition`` shape the
modeler already understands, then route to :meth:`from_tables`. This
keeps the modeler-agent prompt, repair loop, and Pydantic outputs
identical regardless of how the user supplied input — a intent, raw
DDL, or a metadata-source catalog all converge on the same staged
pipeline.

Catalog-aware ground truth: when the source catalog supplies rich
metadata (column descriptions, primary/foreign keys, classifications,
glossary terms), :meth:`from_catalog` converts that metadata into
the modeler's input so the LLM transcribes more and synthesizes less.
The catalog adapter is consulted *during* the Logical stage, NOT at
construction time — which keeps the per-MCP-call credential lifecycle
intact and means the catalog's data isn't re-fetched on every
``from_tables`` retry.

V1.5 design principles enforced here:

* **World-class.** ``from_catalog`` returns the same ``LogicalDraft``
  shape as the other entry points — no special-case code paths
  downstream.
* **Lightweight CLI.** The catalog adapter import is lazy (inside
  the method) so callers that don't use ``from_catalog`` pay no
  catalog-SDK import cost.
* **Best UX.** Failures from the adapter (network, auth) propagate
  as the typed catalog exceptions defined in
  ``copilot/catalog/base.py`` — not swallowed and re-raised as a
  generic agent error.
* **Open-community adoption.** Adding a new catalog adapter requires
  only a ``CatalogAdapter`` implementation; ``from_catalog`` is
  catalog-agnostic and dispatches on the adapter type.
"""

from __future__ import annotations

import logging
from typing import Any

from fluid_build.copilot.agents._modeler_helpers import GUESSED_KEY, put_declared_relationships
from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.agents.modeler_agent import ModelerAgent
from fluid_build.copilot.schemas.intent import BusinessIntent
from fluid_build.copilot.schemas.osi import named
from fluid_build.forge_datamodel.emit.own_tables import leave_source_names
from fluid_build.forge_datamodel.from_ddl.parser import (
    ColumnDefinition,
    ForeignKeyDefinition,
    TableDefinition,
)
from fluid_build.forge_datamodel.semantics_builder import _listed_names
from fluid_build.util.source_names import holds_placeholder, usable_table

LOG = logging.getLogger(__name__)


def _with_usable_names(table: Any) -> Any:
    """``table`` less the columns, keys and upstream tables whose name a contract cannot use, or
    ``None`` when its own is one (``util/source_names.py``). Each is named in a warning."""
    say = LOG.warning
    names = [table.name, table.fqn, table.schema_name, table.database]
    kept = usable_table(names, [(c.name, c.data_type) for c in table.columns], say)
    if kept is None:
        return None
    lineage = table.lineage
    if lineage is not None:
        upstream = [ref for ref in lineage.upstream if not holds_placeholder(ref.fqn)]
        lineage = lineage.model_copy(update={"upstream": upstream})
    return table.model_copy(
        update={
            "columns": [column for column in table.columns if column.name in kept],
            "foreign_keys": [
                key
                for key in table.foreign_keys
                if not holds_placeholder(*key.from_columns, *key.to_columns, key.to_table)
            ],
            **{
                part: [name for name in getattr(table, part) if not holds_placeholder(name)]
                for part in ("primary_key_columns", "partition_keys", "clustering_keys")
            },
            "lineage": lineage,
        }
    )


class LogicalAgent:
    def __init__(self) -> None:
        self._modeler = ModelerAgent()

    def from_tables(
        self,
        session: StageSession,
        *,
        name: str,
        tables: list[TableDefinition],
        technique: str,
        source_type: str | None = None,
    ):
        return self._modeler.from_tables(
            session,
            name=name,
            tables=tables,
            technique=technique,
            source_type=source_type,
        )

    def from_intent(self, session: StageSession, *, intent: BusinessIntent, technique: str):
        return self._modeler.from_intent(session, intent=intent, technique=technique)

    def from_catalog(
        self,
        session: StageSession,
        *,
        name: str,
        adapter: Any,
        scope: Any,
        technique: str,
    ):
        """Forge a logical model from a metadata-source catalog scope.

        Three-stage catalog metadata flow (Sprint D / Gap 3):

        1. **Logical** — catalog ``CatalogTable[]`` is translated
           into :class:`TableDefinition` for the modeler. Column
           descriptions / classifications / sensitivity tags /
           glossary terms / mask expressions land verbatim on
           ``ColumnDefinition.qualifiers``.
        2. **Contract / Builder** — aggregate catalog signal lands
           on :attr:`LogicalDraft.source_summary` so
           :func:`build_contract_from_logical` can promote owner /
           domain / sensitivity-tag union / lineage upstream chain
           into the Fluid contract's ``metadata.*`` and
           ``agentPolicy.*`` blocks.
        3. **Transformation** — per-column partition/clustering keys
           survive on ``ColumnDefinition.qualifiers`` so the dbt
           emitter (``cli/generate_speed_transformation.py``) can
           pick them up via ``logical.dimensional.facts[*].columns``
           / DV2 equivalents in Sprint D.

        ``adapter`` must implement :class:`CatalogAdapter`; ``scope``
        is a :class:`CatalogScope`. Adapter exceptions
        (:class:`CatalogConnectionError` /
        :class:`CatalogPermissionError`) propagate verbatim so the
        operator sees actionable suggestions.
        """
        # Gap 9 — wrap the catalog round-trip in wall-clock timing
        # so the cost-summary footer can show "Catalog fetch:
        # snowflake took 4.2s (read-only metadata)." Helps operators
        # see whether their forge runtime is dominated by the LLM
        # stage or by catalog latency.
        import time as _time

        from fluid_build.copilot.cost import get_run_tracker

        catalog_start = _time.perf_counter()

        catalog_tables = adapter.list_tables(scope)
        if not catalog_tables:
            # Empty scope — record the (small) catalog latency
            # before bailing so even empty-scope runs surface in
            # the summary footer.
            elapsed_ms = int((_time.perf_counter() - catalog_start) * 1000)
            try:
                get_run_tracker().record_catalog_fetch(adapter.name, elapsed_ms)
            except Exception:  # pragma: no cover — defensive
                pass
            # Empty scope — let the caller decide whether to forge
            # against an empty input or treat as an error. Same
            # behaviour as ``from_tables(tables=[])``.
            return self._modeler.from_tables(
                session,
                name=name,
                tables=[],
                technique=technique,
                source_type=adapter.name,
            )

        # Pull full per-table detail (columns, descriptions, FKs)
        # for every listed table. The list-then-detail two-pass
        # pattern is what every catalog ABC supports.
        tables: list[TableDefinition] = []
        full_catalog_tables = []
        for catalog_table in catalog_tables:
            full = _with_usable_names(adapter.get_table(catalog_table.fqn))
            if full is None:
                continue
            full_catalog_tables.append(full)
            tables.append(_translate_catalog_table(full))

        # Done with catalog round-trip — record total ms.
        elapsed_ms = int((_time.perf_counter() - catalog_start) * 1000)
        try:
            get_run_tracker().record_catalog_fetch(adapter.name, elapsed_ms)
        except Exception:  # pragma: no cover — defensive
            pass

        _refuse_tables_without_columns(adapter.name, full_catalog_tables)
        outside = _declare_foreign_keys(tables, full_catalog_tables)

        logical = self._modeler.from_tables(
            session,
            name=name,
            tables=tables,
            technique=technique,
            source_type=adapter.name,
        )

        # Step 2 of the three-stage flow: enrich source_summary
        # with aggregate catalog signal so the Builder and
        # Transformation stages can promote it into the contract /
        # dbt project. Mutating in place is fine — source_summary
        # is a Dict[str, Any] field on LogicalDraft.
        catalog_summary = _aggregate_catalog_summary(
            adapter_name=adapter.name,
            catalog_tables=full_catalog_tables,
            scope=scope,
        )
        # Merge — the modeler already populated ``source_kind`` /
        # ``table_count`` so we extend rather than replace.
        logical.source_summary.update(catalog_summary)
        left_out = put_declared_relationships(
            logical.osi.relationships, logical.osi.datasets, tables
        )
        _say_what_was_guessed_or_not_read(adapter, full_catalog_tables, logical, outside, left_out)

        # Note: dialect back-fill USED to fire here (Gap 10's
        # initial wiring) AND again at coordinator pre-emit. That
        # was double work for catalog forges. The pre-emit hook is
        # the canonical firing point because it covers intent / DDL
        # / catalog forges uniformly. This early firing was
        # removed in the post-V1.5 simplification pass.

        # Gap 6 — lineage-driven DV2 link inference.
        #
        # Catalogs surface upstream → downstream lineage edges
        # (Snowflake OBJECT_DEPENDENCIES, Unity system.access.lineage,
        # DataHub upstream, Dataplex lineage entries). The modeler
        # infers DV2 links primarily from FK constraints; lineage
        # edges add a *deterministic* second signal. We append any
        # link the lineage implies that the modeler missed — never
        # remove or modify what the modeler decided.
        lineage_map = catalog_summary.get("lineage_by_table") or {}
        if technique == "data_vault_2" and lineage_map and logical.dv2:
            inferred = infer_dv2_links_from_lineage(logical.dv2, lineage_map)
            if inferred:
                logical.dv2.links.extend(inferred)
                logical.source_summary["lineage_inferred_link_count"] = len(inferred)

        renamed = leave_source_names(logical, [table.name for table in full_catalog_tables])
        if renamed:
            LOG.warning(
                "from-source: %d new table(s) had the name of a source table and have another one "
                "now: %s.",
                len(renamed),
                _listed_names([f"{old} is {new}" for old, new in renamed.items()], 5),
            )
        return logical


def _refuse_tables_without_columns(catalog: str, tables: list) -> None:
    """Stop before a model is made from a table the catalog gave no columns for."""
    from fluid_build.copilot.catalog.base import CatalogConfigError

    empty = [table.fqn for table in tables if not table.columns]
    if not empty:
        return
    shown = ", ".join(empty[:5]) + (f" and {len(empty) - 5} more" if len(empty) > 5 else "")
    raise CatalogConfigError(
        message=f"The {catalog} catalog lists no columns for {shown}, so there is nothing to model.",
        suggestions=[
            "Name the tables that have columns with --tables.",
            "Or add the missing schema in the catalog and run the command again.",
        ],
    )


def _declare_foreign_keys(tables: list[TableDefinition], catalog_tables: list[Any]) -> list[str]:
    """Put the foreign keys each of ``catalog_tables`` declares on its one of ``tables``, and return
    those that point at a table that is not among them, as ``loans.reader to ...readers``."""
    names = {name: table.name for table in catalog_tables for name in (table.name, table.fqn)}
    outside = []
    for table, catalog_table in zip(tables, catalog_tables, strict=True):
        for key in catalog_table.foreign_keys:
            if not key.from_columns or len(key.from_columns) != len(key.to_columns):
                catalog_table.not_read.append("foreign keys")
                continue
            target = names.get(named(key.to_table, names) or "")
            if target is None:
                columns = ", ".join(key.from_columns)
                outside.append(f"{table.name}.{columns} to {key.to_table}")
            table.foreign_keys.append(
                ForeignKeyDefinition(
                    columns=list(key.from_columns),
                    to_columns=list(key.to_columns),
                    to_table=target,
                    name=key.constraint_name,
                )
            )
    return outside


def _say_what_was_guessed_or_not_read(
    adapter: Any, catalog_tables: list[Any], logical: Any, outside: list[str], left_out: list[str]
) -> None:
    """Say in one line each which relationships are guesses, which declared keys lead out of the
    model, and what of the catalog was not read."""
    guessed = [
        f"{relationship.from_}.{', '.join(relationship.from_columns)}"
        for relationship in logical.osi.relationships
        if (relationship.description or "").startswith(GUESSED_KEY)
    ]
    if guessed:
        LOG.warning(
            "from-source: %d relationship(s) are guessed from the names of the columns, as no "
            "declared key holds them: %s. Check them before you rely on them.",
            len(guessed),
            _listed_names(guessed, 5),
        )
    if outside:
        LOG.warning(
            "from-source: %d declared foreign key(s) point at tables that are not part of this "
            "model, so it has no relationship for them: %s. Add the tables with --tables.",
            len(outside),
            _listed_names(outside, 5),
        )
    if left_out:
        LOG.warning(
            "from-source: %d declared foreign key(s) are not in this model, because it leaves out "
            "their table or a column of them: %s.",
            len(left_out),
            _listed_names(left_out, 5),
        )
    not_read = ["lineage", "glossary terms"]
    if not getattr(adapter, "reads_foreign_keys", False):
        not_read.append("foreign keys")
    for what in ("primary keys", "foreign keys"):
        missing = [table.name for table in catalog_tables if what in table.not_read]
        if missing:
            not_read.append(
                f"some or all {what} of {_listed_names(missing, 5)} "
                "(a role may lack the right to see them)"
            )
    logical.source_summary["catalog_not_read"] = not_read
    LOG.warning("from-source: not read from the %s catalog: %s.", adapter.name, "; ".join(not_read))


def _translate_catalog_table(catalog_table: Any) -> TableDefinition:
    """Translate a :class:`CatalogTable` into a :class:`TableDefinition`.

    The modeler-agent prompt today accepts :class:`TableDefinition`
    (the DDL-parser output). Catalog tables carry strictly MORE
    metadata (descriptions, classifications, glossary terms,
    sensitivity tags) — we surface what the existing
    ``TableDefinition`` shape supports verbatim and stash the rest
    in :attr:`ColumnDefinition.qualifiers` so future modeler-prompt
    enhancements (Sprint D) can pick them up without a fresh
    translation pass.

    RETEST-6 fix — name-based PII pre-classifier runs here so that
    catalog-driven forges (Snowflake / BigQuery / DataHub / Glue —
    every adapter funnels through this single helper per RETEST-9)
    pick up the same ``pii-<class>`` / ``sensitivity`` / ``semanticType``
    signal the JDBC + AI-enrichment paths already carry. Without this
    wiring, columns like ``EMAIL`` in the ``sat_individual_details``
    Snowflake sample landed with zero PII metadata even though the
    classifier was available (RETEST-6: 0/309 columns tagged).

    The classifier output is stashed into ``qualifiers`` (parallel
    to ``catalog_sensitivity_tags`` / ``catalog_classifications`` —
    the existing pattern for catalog-derived signal that flows
    through the modeler into the v0.7.3 contract). Kill-switch:
    ``FLUID_COPILOT_PII_CLASSIFIER=0`` — same env var the JDBC and
    enrichment paths honour. Idempotent: if the catalog already
    pre-classified the column (``catalog_sensitivity_tags`` set to
    ``pii``/``phi`` or ``pii_tags`` already present in qualifiers),
    we skip the column to avoid double-tagging.
    """
    # Lazy import — keeps the ``classifier_enabled`` env check
    # cheap and avoids pulling the regex table when this helper is
    # imported by tools that never call it.
    from fluid_build.copilot.pii import (
        PII_SENSITIVITY_MAP,
        classifier_enabled,
        classify_column,
    )

    pii_enabled = classifier_enabled()
    sens_priority = {"phi": 3, "restricted": 2, "pii": 1}

    columns = []
    for cat_col in catalog_table.columns:
        qualifiers = dict(cat_col.catalog_specific or {})
        if cat_col.classifications:
            qualifiers["catalog_classifications"] = list(cat_col.classifications)
        if cat_col.sensitivity_tags:
            # Use ``.value`` so the qualifier is the canonical
            # string ("pii" / "phi" / …), not the Python repr
            # (``"SensitivityTag.PII"``). Downstream prompt
            # fragments and validators key off the string value
            # — the enum repr would look like a typo to the LLM.
            qualifiers["catalog_sensitivity_tags"] = [t.value for t in cat_col.sensitivity_tags]
        if cat_col.business_glossary_terms:
            qualifiers["catalog_glossary_terms"] = list(cat_col.business_glossary_terms)
        if cat_col.mask_expression:
            qualifiers["catalog_column_mask"] = cat_col.mask_expression
        if cat_col.partition_key:
            qualifiers["catalog_partition_key"] = True
        if cat_col.clustering_key:
            qualifiers["catalog_clustering_key"] = True

        # RETEST-6 — name-based PII pre-classifier. Mirror the
        # JDBC integration's tag/sensitivity/semanticType triplet
        # but stash on qualifiers so the modeler + contract emitter
        # can pick it up (the v0.7.3 column dict doesn't exist yet
        # at this layer — that's the modeler's output).
        if pii_enabled and "pii_tags" not in qualifiers:
            # Idempotent — skip when the catalog already declared
            # PII / PHI via the typed ``sensitivity_tags`` field.
            # The existing catalog signal is authoritative; we
            # only fill gaps the catalog left.
            existing_sens = qualifiers.get("catalog_sensitivity_tags") or []
            already_classified = any(str(s).lower() in {"pii", "phi"} for s in existing_sens)
            if not already_classified:
                classes = classify_column(cat_col.name or "")
                if classes:
                    # Tags — kebab-case ``pii-<class>``, matches
                    # the JDBC + apply_pii_tags shape.
                    qualifiers["pii_tags"] = [f"pii-{c}".replace("_", "-") for c in classes]
                    # Strongest sensitivity wins. phi > restricted > pii.
                    candidate_levels = sorted(
                        (PII_SENSITIVITY_MAP[c] for c in classes),
                        key=lambda s: sens_priority.get(s, 0),
                        reverse=True,
                    )
                    qualifiers["pii_sensitivity"] = candidate_levels[0]
                    # Semantic type — first alphabetic class
                    # (classify_column already returns sorted).
                    qualifiers["pii_semantic_type"] = classes[0]

        columns.append(
            ColumnDefinition(
                name=cat_col.name,
                logical_type=cat_col.data_type,
                qualifiers=qualifiers,
                nullable=cat_col.nullable,
                primary_key=cat_col.primary_key,
                comment=cat_col.description,
            )
        )
    return TableDefinition(
        name=catalog_table.name,
        columns=columns,
        primary_keys=list(catalog_table.primary_key_columns),
        comment=catalog_table.description,
    )


# Snowflake / Unity / Glue system roles that are NOT meaningful as
# a "team owner" — a Fluid contract showing ``owner.team:
# ACCOUNTADMIN`` is misleading because it just identifies the
# privilege escalation that created the table, not the human team
# responsible. We capture these separately as ``creating_role``
# (audit info) and never promote them to ``metadata.owner.team``.
_SYSTEM_ROLE_NAMES: frozenset[str] = frozenset(
    {
        # Snowflake
        "ACCOUNTADMIN",
        "SYSADMIN",
        "SECURITYADMIN",
        "USERADMIN",
        "ORGADMIN",
        "PUBLIC",
        # Unity / Databricks
        "ADMIN",
        "ADMINS",
        # AWS Glue
        "ROOT",
        # Generic
        "DBO",
        "POSTGRES",
    }
)

# Tag-key candidates for team / owner ownership intent. Matched
# case-insensitively. The first hit wins (sorted by priority).
_OWNER_TAG_KEYS: tuple[str, ...] = (
    "team",
    "owner",
    "owner_team",
    "data_team",
    "owning_team",
    "data_product_owner",
    "steward",
)
# Tag-key candidates for business domain.
_DOMAIN_TAG_KEYS: tuple[str, ...] = (
    "domain",
    "business_domain",
    "data_domain",
    "subject_area",
)


def _find_tag_value(tags: dict, candidates: tuple[str, ...]) -> str | None:
    """Case-insensitive lookup over ``candidates`` against ``tags``.

    Returns the first non-empty match. Used to pull team / domain
    out of catalog tags without forcing a single canonical key —
    different organisations use different conventions ("team" vs
    "owner_team" vs "data_team") and we want to honour all of them
    without making the user normalise upstream.
    """
    if not tags:
        return None
    lower_tags = {str(k).lower(): str(v).strip() for k, v in tags.items() if v}
    for cand in candidates:
        value = lower_tags.get(cand.lower())
        if value:
            return value
    return None


def _aggregate_catalog_summary(
    *,
    adapter_name: str,
    catalog_tables: list,
    scope: Any = None,
) -> dict:
    """Aggregate :class:`CatalogTable` list into a flat summary dict.

    Owner / domain priority (V1.5):

    1. **Catalog tags first.** Tags like ``team`` / ``owner`` /
       ``data_team`` are explicit metadata the data team set
       intentionally — these are the authoritative source for
       ``metadata.owner.team``.
    2. **Non-system table owner.** If no tag matches, fall back to
       :attr:`CatalogTable.owner` BUT skip system roles
       (``ACCOUNTADMIN`` / ``SYSADMIN`` / etc.) — those are
       privilege artefacts, not team identities.
    3. **None** → contract emitter falls back to its hardcoded
       default (``"data-team"``), which is an obvious signal that
       no real owner was found.

    Other aggregations (sensitivity tags, lineage, classifications,
    quality score, freshness SLAs) are union / min / set
    operations across the table list — non-destructive, O(N) once.
    """
    from collections import Counter

    sensitivity_set: set[str] = set()
    classifications_set: set[str] = set()
    glossary_set: set[str] = set()
    lineage_upstream: set[str] = set()
    # Per-table lineage map — drives Gap 6 DV2 link inference.
    # Key is the downstream table's FQN; value is the list of
    # upstream FQNs the catalog reported. Preserving this as a map
    # (instead of just the flat ``lineage_upstream`` set) lets the
    # post-processor know which DOWNSTREAM hub each upstream is
    # connected to.
    lineage_by_table: dict[str, list[str]] = {}
    quality_scores: list[float] = []
    freshness_set: set[str] = set()
    creating_roles: Counter = Counter()
    tag_owners: Counter = Counter()
    tag_domains: Counter = Counter()
    raw_owners: Counter = Counter()
    table_domains: Counter = Counter()

    for t in catalog_tables:
        # Tag-based owner / domain (priority 1).
        tag_owner = _find_tag_value(t.tags or {}, _OWNER_TAG_KEYS)
        if tag_owner:
            tag_owners[tag_owner] += 1
        tag_domain = _find_tag_value(t.tags or {}, _DOMAIN_TAG_KEYS)
        if tag_domain:
            tag_domains[tag_domain] += 1

        # Catalog-table.owner — useful as audit info when it's a
        # role (record under creating_roles) and as a fallback team
        # name when it's clearly NOT a system role.
        if t.owner:
            owner_str = t.owner.strip()
            if owner_str.upper() in _SYSTEM_ROLE_NAMES:
                creating_roles[owner_str] += 1
            elif owner_str:
                raw_owners[owner_str] += 1
        if t.domain:
            table_domains[t.domain] += 1

        # Sensitivity / classification / glossary unions.
        sensitivity_set.update(tag.value for tag in t.sensitivity_tags or [])
        classifications_set.update(t.classifications or [])
        glossary_set.update(t.glossary_terms or [])
        if t.data_quality_score is not None:
            quality_scores.append(float(t.data_quality_score))
        if t.freshness_sla:
            freshness_set.add(t.freshness_sla)
        for col in t.columns or []:
            sensitivity_set.update(tag.value for tag in col.sensitivity_tags or [])
            classifications_set.update(col.classifications or [])
            glossary_set.update(col.business_glossary_terms or [])
        if t.lineage and t.lineage.upstream:
            upstream_fqns = [ref.fqn for ref in t.lineage.upstream]
            lineage_upstream.update(upstream_fqns)
            # Use the catalog's FQN if present; fall back to the bare
            # name. Either is fine — the link inferer keys both
            # source_table sets the same way.
            downstream_key = t.fqn or t.name
            lineage_by_table[downstream_key] = upstream_fqns

    summary: dict = {
        "source_kind": "catalog",
        "source_catalog_name": adapter_name,
    }

    # H7 fix (Snowflake e2e finding 06-snowflake-e2e.md): when the
    # source is a warehouse catalog, surface the (database, schema,
    # catalog) triple AND a per-table FQN/name index on the summary
    # so :func:`build_contract_from_logical` can emit
    # ``binding.platform: snowflake`` with proper
    # ``database`` / ``schema`` / ``table`` location fields instead
    # of the previous ``local/parquet/runtime/X.parquet`` default
    # (which is a worst-case interop failure for a Snowflake source).
    if scope is not None:
        if getattr(scope, "database", None):
            summary["source_database"] = scope.database
        if getattr(scope, "schema_name", None):
            summary["source_schema"] = scope.schema_name
        if getattr(scope, "catalog", None):
            summary["source_catalog"] = scope.catalog

    # Per-table binding hints keyed by table NAME (bare, case-folded).
    # The contract emitter looks these up when emitting one expose
    # per DV2 hub / link / sat. ``database`` and ``schema_name`` may
    # vary across tables for cross-schema scopes (e.g. an explicit
    # ``--tables DB1.SCH1.T1,DB2.SCH2.T2``), so we record per-table
    # rather than assuming the scope's defaults.
    table_bindings: dict[str, dict] = {}
    for t in catalog_tables:
        bare = (t.name or "").strip().lower()
        if not bare:
            continue
        entry: dict = {}
        if t.database:
            entry["database"] = t.database
        if getattr(t, "schema_name", None):
            entry["schema"] = t.schema_name
        if t.name:
            entry["table"] = t.name
        if entry:
            table_bindings[bare] = entry
    if table_bindings:
        summary["source_table_bindings"] = table_bindings

    # Owner: tag-based wins; fall back to non-system raw owner;
    # else leave unset so the contract emitter uses its default.
    if tag_owners:
        summary["dominant_owner"] = tag_owners.most_common(1)[0][0]
        summary["dominant_owner_source"] = "tag"
    elif raw_owners:
        summary["dominant_owner"] = raw_owners.most_common(1)[0][0]
        summary["dominant_owner_source"] = "table_owner"

    # Domain: tag-based wins; fall back to typed CatalogTable.domain.
    if tag_domains:
        summary["dominant_domain"] = tag_domains.most_common(1)[0][0]
    elif table_domains:
        summary["dominant_domain"] = table_domains.most_common(1)[0][0]

    # Creating role(s) — pure audit info; surfaces in the contract's
    # provenance block but never as team owner.
    if creating_roles:
        summary["creating_roles"] = sorted(creating_roles)

    if sensitivity_set:
        summary["sensitivity_tags"] = sorted(sensitivity_set)
    if classifications_set:
        summary["classifications"] = sorted(classifications_set)
    if glossary_set:
        summary["glossary_terms"] = sorted(glossary_set)
    by_column = {
        t.name: {c.name: sorted(set(c.classifications)) for c in t.columns if c.classifications}
        for t in catalog_tables
    }
    if any(by_column.values()):
        # Also the tables without one, so that ``dim_x`` is known as itself and not taken for ``x``.
        summary["column_classifications"] = by_column
    if lineage_upstream:
        summary["lineage_upstream"] = sorted(lineage_upstream)
    if lineage_by_table:
        # Sort each value list for stable ordering — matters for
        # deterministic forge runs and for the test pin in
        # ``test_lineage_to_dv2_links.py``.
        summary["lineage_by_table"] = {k: sorted(v) for k, v in sorted(lineage_by_table.items())}
    if quality_scores:
        summary["data_quality_score_min"] = min(quality_scores)
    if freshness_set:
        summary["freshness_sla_set"] = sorted(freshness_set)
    return summary


# ---------------------------------------------------------------------
# Gap 6 — lineage → DV2 link inference (deterministic post-processor)
# ---------------------------------------------------------------------


def _table_token(fqn: str) -> str:
    """Return the bare table name from a fully-qualified catalog
    identifier. ``DB.SCHEMA.ORDERS`` → ``orders`` (case-folded).

    Used to match catalog FQNs against
    :attr:`HubDefinition.mapped_source_tables` which the modeler
    populates with bare names. Case-folded so SF's uppercase FQNs
    match the modeler's typical lowercase table tokens.
    """
    base = fqn.rsplit(".", 1)[-1] if "." in fqn else fqn
    return base.strip().strip('`"[]').lower()


def _build_table_to_hub_map(dv2: Any) -> dict[str, str]:
    """Index ``hub.entity_name`` keyed by every source-table token
    each hub maps to. Two hubs claiming the same source-table are
    rare; when it happens, the later one wins (deterministic since
    we iterate in declaration order)."""
    out: dict[str, str] = {}
    for hub in dv2.hubs or []:
        for src in hub.mapped_source_tables or []:
            out[_table_token(src)] = hub.entity_name
        # Also index by the entity name itself — some catalogs
        # report lineage with cleaned-up entity names rather than
        # raw table names.
        out[_table_token(hub.entity_name)] = hub.entity_name
    return out


def infer_dv2_links_from_lineage(
    dv2: Any,
    lineage_by_table: dict[str, list[str]],
) -> list:
    """Infer DV2 link definitions from catalog lineage edges.

    Algorithm:

    1. Index every hub by every (mapped_source_table, entity_name)
       token the modeler populated.
    2. For each ``downstream → [upstream...]`` lineage edge:
       a. Resolve the downstream hub via the index. Skip if no
          hub maps to that table (it's a non-modeled raw table).
       b. For each upstream FQN, resolve to a hub. Skip
          self-edges.
       c. If a link with the same ``hubs_involved`` set already
          exists in ``dv2.links``, skip — never duplicate the
          modeler's work.
       d. Append a new ``LinkDefinition`` named via the existing
          ``link_name(...)`` helper, marked
          ``relationships=[]`` and ``join_keys=[]`` so the
          downstream contract emitter knows this link came from
          lineage signal alone (no FK confirmed).

    The function is **deterministic** — same lineage map in, same
    link list out, regardless of dict iteration order. Sorted
    iteration over both downstream tables and upstream lists
    guarantees stable output for cache-keying.
    """
    from fluid_build.copilot.schemas.data_model import LinkDefinition
    from fluid_build.forge_datamodel.dv2 import link_name

    if not dv2 or not lineage_by_table:
        return []

    table_to_hub = _build_table_to_hub_map(dv2)
    if not table_to_hub:
        return []

    # Existing links keyed by frozenset(hubs_involved) so we can
    # de-duplicate against modeler-emitted links.
    existing_pairs: set[frozenset[str]] = set()
    for link in dv2.links or []:
        if link.hubs_involved:
            existing_pairs.add(frozenset(link.hubs_involved))

    inferred: list = []
    seen_new: set[frozenset[str]] = set()
    # Sorted iteration → deterministic output.
    for downstream, upstreams in sorted(lineage_by_table.items()):
        downstream_hub = table_to_hub.get(_table_token(downstream))
        if not downstream_hub:
            continue
        for upstream in sorted(upstreams):
            upstream_hub = table_to_hub.get(_table_token(upstream))
            if not upstream_hub or upstream_hub == downstream_hub:
                continue
            pair = frozenset({upstream_hub, downstream_hub})
            if pair in existing_pairs or pair in seen_new:
                continue
            seen_new.add(pair)
            inferred.append(
                LinkDefinition(
                    link_name=link_name(upstream_hub, downstream_hub),
                    link_table_name=link_name(upstream_hub, downstream_hub),
                    hubs_involved=[upstream_hub, downstream_hub],
                    join_keys=[],
                    relationships=[],
                )
            )
    return inferred


def _compose_retrieval_query(
    *,
    name: str,
    technique: str,
    tables: list[TableDefinition],
) -> str:
    """Build a free-text retrieval query from a from_tables call.

    Includes the model name + technique + first ~10 table names
    (cap to bound the query token count). This is the string the
    semantic search engine sees, so it should be specific to THIS
    forge — not so generic that every prior model matches.
    """
    table_names = [t.name for t in tables[:10] if getattr(t, "name", None)]
    parts = [name or "", f"technique={technique}", ", ".join(table_names)]
    return " ".join(p for p in parts if p).strip()


__all__ = [
    "LogicalAgent",
    "infer_dv2_links_from_lineage",
    "_compose_retrieval_query",
]
