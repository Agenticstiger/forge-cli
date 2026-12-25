# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Standalone helpers for the modeler agent.

Physical extraction from ``modeler_agent.py`` — the ``ModelerAgent``
class itself stays in the original module (its methods carry shared
``self`` state that doesn't extract cleanly), but the ~680 LOC of
free-function helpers (DV2 / dimensional skeleton merging,
relationship inference, scratchpad annotation, tool-research phase,
operator correction injection) live here so the class file is
focused on the agent's main flow.

``modeler_agent.py`` re-imports every public symbol at module top so
existing test patches that target
``fluid_build.copilot.agents.modeler_agent._merge_dv2_skeleton`` (etc.)
still resolve via the module's namespace.
"""

from __future__ import annotations

# Stdlib
import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Set

# Re-import every type / helper the original file imported. The
# helpers below reference these — keep them at top-level so the
# extracted bodies see the same identifiers they did inline.
from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.schemas.data_model import (
    DimensionalModel,
    DV2Model,
    EntityRelationship,
    JoinKeyDetail,
    LinkDefinition,
    recommend_dimensional_variant,
)
from fluid_build.copilot.schemas.intent import BusinessIntent
from fluid_build.copilot.schemas.osi import (
    DECLARED_KEY,
    OSIDataset,
    OSIRelationship,
)
from fluid_build.copilot.schemas.stage_outputs import (
    LogicalDraft,
)
from fluid_build.forge_datamodel.from_ddl.parser import TableDefinition

LOG = logging.getLogger("fluid.copilot.modeler")


def _slug(text: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip().lower()).strip("_")
    return value or "model"


def _business_keys_for_table(table: TableDefinition) -> List[str]:
    """Choose stable DV2 business keys from real source columns."""

    if table.primary_keys:
        return list(table.primary_keys)
    id_like = [
        column.name
        for column in table.columns
        if column.name.strip().lower().endswith(("_id", "_key"))
    ]
    if id_like:
        return id_like[:1]
    if table.columns:
        return [table.columns[0].name]
    return [f"{_slug(table.name)}_id"]


# ── H2: Dimensional classification helpers ─────────────────────────────
#
# Borrow-before-build receipts:
# - Kimball Group / dbt blog "Building a Kimball dimensional model with
#   dbt" — fact tables carry many FKs + numeric measures, dimensions have
#   single PK + descriptive attrs + no outgoing FKs.
#   (https://docs.getdbt.com/blog/kimball-dimensional-model,
#    https://github.com/Data-Engineer-Camp/dbt-dimensional-modelling)
# - Kimball "Calendar Date Dimension" — every date column on a fact
#   table should reference a calendar dim_date.
#   (https://www.kimballgroup.com/data-warehouse-business-intelligence-resources/kimball-techniques/dimensional-modeling-techniques/calendar-date-dimension/)
# - Kimball Design Tip #95 / forum thread on "Order Header/Line Item"
#   — the line-item table is the fact (lowest grain), not the header.
#   (https://www.kimballgroup.com/2007/10/design-tip-95-patterns-to-avoid-when-modeling-headerline-item-transactions/)
#
# Reuse strategy: adapt-the-pattern. We don't bring in a dbt-utils
# dependency for a pure heuristic — but we mirror its rules exactly:
# * Fact: has FKs to other tables AND has numeric non-key columns
# * Dimension: pointed-AT by other tables' FKs OR has descriptive
#   attributes + a single PK
# * Measures: numeric NON-PK, NON-FK columns only — never IDs.
# * Dates: any date/timestamp column on a fact → emit a shared
#   ``dim_date`` and tag the column as a degenerate timestamp FK.


_NUMERIC_TYPE_TOKENS = ("INT", "DECIMAL", "NUMERIC", "FLOAT", "DOUBLE", "REAL")
_DATE_TYPE_TOKENS = ("DATE", "TIMESTAMP", "DATETIME", "TIME")
_ID_NAME_SUFFIXES = ("_id", "_key", "_sk", "_fk")
_ID_EXACT_NAMES = frozenset({"id", "key", "uuid", "guid"})


def _is_id_column(column_name: str) -> bool:
    """True when the column name pattern indicates it's an identifier.

    Adapted from dbt-utils / dbt-dimensional-modelling tutorial:
    "IDs that end in _id, _key, _sk, _fk, or are exactly 'id', 'key',
    'uuid', 'guid' are never measures."
    """
    lower = column_name.strip().lower()
    if lower in _ID_EXACT_NAMES:
        return True
    return lower.endswith(_ID_NAME_SUFFIXES)


def _is_numeric_type(logical_type: str) -> bool:
    upper = logical_type.upper()
    return any(token in upper for token in _NUMERIC_TYPE_TOKENS)


def _is_date_type(logical_type: str) -> bool:
    upper = logical_type.upper()
    return any(token in upper for token in _DATE_TYPE_TOKENS)


#: How the description of a relationship begins that was guessed from the name of a column.
GUESSED_KEY = "Foreign-key style column"


def declared_key_columns(table: TableDefinition) -> Dict[str, str]:
    """The columns that a declared foreign key of ``table`` holds, by their names in lower case.
    Nothing is guessed about them, also when the key points at a table that is not modelled."""
    return {name.lower(): name for key in table.foreign_keys for name in key.columns}


def _infer_foreign_keys(table: TableDefinition, all_table_names: Sequence[str]) -> List[str]:
    """The FK columns of ``table``: those of the keys its source declares, then those that look
    like one by name pattern + cross-reference with siblings.

    A source that declares none (the DDL parser today only
    extracts PRIMARY KEYs) leaves the names, which approximate FKs by:
    1. Column name ends in ``_id`` AND its stem matches another table
       name (e.g. ``customer_id`` ↔ ``customers``).
    2. Column name ends in ``_id`` AND is not the table's own PK.
       (Heuristic: ``order_items.order_id`` is an FK even when there's
       no explicit ``orders`` sibling visible to this batch.)

    This is the same shape dbt-utils' ``generate_surrogate_key`` helper
    leans on for FK columns, just at parser-time rather than at SQL
    compile time.
    """
    declared = declared_key_columns(table)
    settled = {key.lower() for key in table.primary_keys} | set(declared)
    sibling_stems = {_slug(other).lower() for other in all_table_names if other != table.name}
    fks: List[str] = list(declared.values())
    for column in table.columns:
        name_lower = column.name.lower()
        if not _is_id_column(column.name):
            continue
        if name_lower in settled:
            # The table's own PK is not an FK (degenerate dim, not FK), and a
            # declared one is on the list already.
            continue
        # Strip trailing _id/_key/_sk/_fk → match against sibling names.
        stem = name_lower
        for suffix in _ID_NAME_SUFFIXES:
            if stem.endswith(suffix):
                stem = stem[: -len(suffix)]
                break
        # Stem matches a sibling table name (with/without trailing 's').
        if stem in sibling_stems or f"{stem}s" in sibling_stems:
            fks.append(column.name)
            continue
        # Even without a sibling match, an `_id` column that isn't
        # the PK is most likely an FK (the table points-TO something
        # not in this DDL batch).
        fks.append(column.name)
    return fks


def _classify_fact_or_dim(
    table: TableDefinition,
    all_table_names: Sequence[str],
    referenced_by: Dict[str, int],
) -> str:
    """Return ``"fact"`` or ``"dim"`` for a single table.

    Rules (Kimball / dbt-dimensional-modelling):
    * If the table is REFERENCED-AT by ≥1 other table's FK → it's a
      dimension (a thing being described).
    * If the table CARRIES ≥1 FK AND has ≥1 numeric non-key column → fact
      (it records measurements about other things).
    * If the table carries ≥1 FK but has no numeric measures → fact
      with degenerate measures (still a fact — events without amounts,
      e.g. clickstream, are common).
    * Else → dimension (a reference table with descriptive attrs).
    """
    ref_count = referenced_by.get(table.name, 0)
    fks = _infer_foreign_keys(table, all_table_names)
    has_outgoing_fks = bool(fks)
    # Tables pointed-at by other FKs are dimensions even if they
    # themselves carry FKs (rare: snowflake-schema sub-dimension).
    # We bias toward fact when the table is at the leaf (no inbound
    # references) AND has outgoing FKs.
    if has_outgoing_fks and ref_count == 0:
        return "fact"
    if ref_count >= 1:
        return "dim"
    if has_outgoing_fks:
        return "fact"
    return "dim"


def _count_declared_references(tables: Sequence[TableDefinition]) -> Dict[str, int]:
    """How many of the other ``tables`` declare a foreign key to each table."""
    counts = {table.name: 0 for table in tables}
    for table in tables:
        for target in {key.to_table for key in table.foreign_keys if key.to_table}:
            if target != table.name:
                counts[target] += 1
    return counts


def _build_referenced_by_counts(tables: Sequence[TableDefinition]) -> Dict[str, int]:
    """Count how many sibling tables reference each table, by a declared key or by name pattern.

    Mirrors the name-pattern inference in ``_infer_foreign_keys`` but
    flipped: for every table T, count how many other tables have a
    column matching T's name (with/without trailing 's') + ``_id``.
    """
    names = [t.name for t in tables]
    name_stems_to_table: Dict[str, str] = {}
    for name in names:
        stem = _slug(name).lower()
        name_stems_to_table[stem] = name
        # Also map without trailing 's' so ``customers`` and ``customer``
        # both catch ``customer_id``.
        if stem.endswith("s"):
            name_stems_to_table[stem[:-1]] = name

    counts = _count_declared_references(tables)
    for table in tables:
        pk_set = {key.lower() for key in table.primary_keys} | set(declared_key_columns(table))
        for column in table.columns:
            name_lower = column.name.lower()
            if not _is_id_column(column.name) or name_lower in pk_set:
                continue
            stem = name_lower
            for suffix in _ID_NAME_SUFFIXES:
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            referenced = name_stems_to_table.get(stem)
            if referenced is not None and referenced != table.name:
                counts[referenced] = counts.get(referenced, 0) + 1
    return counts


def _extract_measure_columns(table: TableDefinition) -> List[Any]:
    """Return numeric NON-key columns from a fact table.

    The bug we're fixing (UX audit H2): the previous heuristic listed
    every numeric column as a measure, including ``id`` (PK) and
    ``customer_id`` (FK). dbt-dimensional-modelling explicitly excludes
    these — IDs are never measures, only revenue/quantity/price-style
    columns are.
    """
    return [
        column
        for column in table.columns
        if _is_numeric_type(column.logical_type) and not _is_id_column(column.name)
    ]


def _extract_date_columns(table: TableDefinition) -> List[Any]:
    """Return date/timestamp columns from a fact table.

    Used to drive ``dim_date`` extraction: every fact-table date column
    should reference a shared calendar dimension, per Kimball.
    """
    return [column for column in table.columns if _is_date_type(column.logical_type)]


def _build_dim_date() -> Any:
    """Build a canonical ``dim_date`` (calendar) dimension.

    Borrows the standard Kimball calendar attribute set (year / quarter /
    month / day / day_of_week / is_weekend / fiscal_period) — the same
    columns dbt-date and dbt-utils' ``date_spine`` produce. Surrogate
    key is ``date_sk`` (YYYYMMDD pattern, standard in Kimball).
    """
    from fluid_build.copilot.schemas.data_model import DimensionTable, FieldDefinition

    return DimensionTable(
        name="dim_date",
        description=(
            "Calendar dimension (Kimball). Attached to fact-table date "
            "columns for time-based slicing."
        ),
        surrogate_key="date_sk",
        natural_keys=["date_day"],
        attributes=[
            FieldDefinition(name="date_day", data_type="DATE"),
            FieldDefinition(name="year", data_type="INT"),
            FieldDefinition(name="quarter", data_type="INT"),
            FieldDefinition(name="month", data_type="INT"),
            FieldDefinition(name="day", data_type="INT"),
            FieldDefinition(name="day_of_week", data_type="INT"),
            FieldDefinition(name="is_weekend", data_type="BOOLEAN"),
            FieldDefinition(name="fiscal_period", data_type="STRING", nullable=True),
        ],
    )


def _merge_dv2_skeleton(emitted: DV2Model, skeleton: DV2Model) -> DV2Model:
    repaired = emitted.model_copy(deep=True)
    existing_hubs = {hub.hub_table_name for hub in repaired.hubs}
    existing_links = {link.link_table_name for link in repaired.links}
    existing_satellites = {sat.satellite_table_name for sat in repaired.satellites}

    for hub in skeleton.hubs:
        if hub.hub_table_name not in existing_hubs:
            repaired.hubs.append(hub.model_copy(deep=True))
            existing_hubs.add(hub.hub_table_name)
    for link in skeleton.links:
        if link.link_table_name not in existing_links:
            repaired.links.append(link.model_copy(deep=True))
            existing_links.add(link.link_table_name)
    for satellite in skeleton.satellites:
        if satellite.satellite_table_name not in existing_satellites:
            repaired.satellites.append(satellite.model_copy(deep=True))
            existing_satellites.add(satellite.satellite_table_name)
    return repaired


def _merge_dimensional_skeleton(
    emitted: DimensionalModel, skeleton: DimensionalModel
) -> DimensionalModel:
    repaired = emitted.model_copy(deep=True)
    existing_facts = {fact.name for fact in repaired.facts}
    existing_dimensions = {dimension.name for dimension in repaired.dimensions}

    for fact in skeleton.facts:
        if fact.name not in existing_facts:
            repaired.facts.append(fact.model_copy(deep=True))
            existing_facts.add(fact.name)
    for dimension in skeleton.dimensions:
        if dimension.name not in existing_dimensions:
            repaired.dimensions.append(dimension.model_copy(deep=True))
            existing_dimensions.add(dimension.name)

    repaired.conformed_dimensions = list(
        dict.fromkeys(
            repaired.conformed_dimensions + [name for name in skeleton.conformed_dimensions if name]
        )
    )
    repaired.degenerate_dims = list(
        dict.fromkeys(
            repaired.degenerate_dims + [name for name in skeleton.degenerate_dims if name]
        )
    )
    repaired.slowly_changing = {**skeleton.slowly_changing, **repaired.slowly_changing}
    if not repaired.grain_statement and skeleton.grain_statement:
        repaired.grain_statement = skeleton.grain_statement
    repaired.variant = recommend_dimensional_variant(repaired)
    return repaired


def _split_join_columns(join_condition: str) -> tuple[str, str]:
    left, _, right = join_condition.partition("=")
    return (
        left.split(".")[-1].strip().strip('"'),
        right.split(".")[-1].strip().strip('"'),
    )


def _append_unique(values: List[str], value: str) -> None:
    if value and value not in values:
        values.append(value)


def _merge_relationship_into_link(link: LinkDefinition, rel: Dict[str, Any]) -> None:
    for left_col, right_col in rel.get("pairs") or [_split_join_columns(rel["join_condition"])]:
        join_key = JoinKeyDetail(
            table1=rel["source_entity"],
            column1=left_col,
            table2=rel["target_entity"],
            column2=right_col,
            reasoning=rel["reasoning"],
        )
        join_signature = (
            join_key.table1,
            join_key.column1,
            join_key.table2,
            join_key.column2,
        )
        if not any(
            (existing.table1, existing.column1, existing.table2, existing.column2) == join_signature
            for existing in link.join_keys
        ):
            link.join_keys.append(join_key)

    relationship = EntityRelationship(
        source_entity=rel["source_entity"],
        target_entity=rel["target_entity"],
        relationship_type=rel["relationship_type"],
        join_condition=rel["join_condition"],
        reasoning=rel["reasoning"],
    )
    relationship_signature = (
        relationship.source_entity,
        relationship.target_entity,
        relationship.join_condition,
    )
    if not any(
        (
            existing.source_entity,
            existing.target_entity,
            existing.join_condition,
        )
        == relationship_signature
        for existing in link.relationships
    ):
        link.relationships.append(relationship)


def _merge_relationship_into_osi(
    relationships: List[OSIRelationship],
    rel: Dict[str, Any],
) -> None:
    if rel.get("pairs"):
        # Whole and by itself: two keys between the same two tables are two relationships.
        relationships.append(_declared_osi(rel, rel["source_entity"], rel["target_entity"]))
        return
    left_col, right_col = _split_join_columns(rel["join_condition"])
    osi_name = f"{rel['source_entity']}_to_{rel['target_entity']}"
    declared = {_slug(existing.name) for existing in relationships if existing.declared}
    while _slug(osi_name) in declared:
        # A guess never joins a declared key, nor takes its name.
        osi_name = f"{osi_name}_{left_col}"
    for existing in relationships:
        if existing.name != osi_name:
            continue
        _append_unique(existing.from_columns, left_col)
        _append_unique(existing.to_columns, right_col)
        if not existing.description:
            existing.description = rel["reasoning"]
        return
    relationships.append(
        OSIRelationship(
            name=osi_name,
            from_=rel["source_entity"],
            to=rel["target_entity"],
            from_columns=[left_col],
            to_columns=[right_col],
            description=rel["reasoning"],
        )
    )


#: The names Snowflake and BigQuery give a foreign key that was declared without one.
_MADE_UP_NAME = re.compile(r"(?i)SYS_CONSTRAINT|fk\$\d+\Z")


def declared_relationships(tables: Sequence[TableDefinition]) -> List[Dict[str, Any]]:
    """One relationship for each foreign key the source declares between two of ``tables``, with
    its columns as ``pairs``. It bears the name of its constraint, unless the warehouse made that
    name up."""
    found: List[Dict[str, Any]] = []
    names: Set[str] = set()
    for table in tables:
        for key in table.foreign_keys:
            if key.to_table is None:
                continue
            given = (key.name or "").rpartition(".")[2]
            if not given or _MADE_UP_NAME.match(given):
                given = f"{table.name}_to_{key.to_table}"
            name = _slug(given)
            if name in names:
                name = _slug("_".join([table.name, given, *key.columns]))
            while name in names:
                # Tables or columns that differ in letter case only.
                name = f"{name}_again"
            names.add(name)
            pairs = list(zip(key.columns, key.to_columns, strict=True))
            found.append(
                {
                    "name": name,
                    "source_entity": table.name,
                    "target_entity": key.to_table,
                    "relationship_type": "many_to_one",
                    "join_condition": " AND ".join(
                        f"{table.name}.{left} = {key.to_table}.{right}" for left, right in pairs
                    ),
                    "reasoning": (
                        f"{DECLARED_KEY}: {table.name} ({', '.join(key.columns)}) "
                        f"references {key.to_table} ({', '.join(key.to_columns)})."
                    ),
                    "pairs": pairs,
                }
            )
    return found


def put_declared_relationships(
    relationships: List[OSIRelationship],
    datasets: Sequence[OSIDataset],
    tables: Sequence[TableDefinition],
) -> List[str]:
    """Put the declared keys of ``tables`` on ``relationships``, whoever wrote them, in place of
    what was guessed about the same columns. Returns the keys that ``datasets`` have no place for,
    as ``loans.reader to readers``: a model can leave a table or a column out."""
    at: Dict[str, OSIDataset] = {}
    for dataset in datasets:
        table = dataset.made_of([table.name for table in tables])
        if table is not None and (table not in at or dataset.name == table):
            at[table] = dataset
    placed: List[OSIRelationship] = []
    left_out: List[str] = []
    for rel in declared_relationships(tables):
        source, target = at.get(rel["source_entity"]), at.get(rel["target_entity"])
        if source and target and _hold_the_columns(source, target, rel["pairs"]):
            placed.append(_declared_osi(rel, source.name, target.name))
        else:
            columns = ", ".join(pair[0] for pair in rel["pairs"])
            left_out.append(f"{rel['source_entity']}.{columns} to {rel['target_entity']}")
    names = {_slug(key.name) for key in placed}
    kept = [
        existing
        for existing in relationships
        if not existing.declared
        and _slug(existing.name) not in names
        and not _is_settled(existing, placed)
    ]
    relationships[:] = [*placed, *kept]
    return left_out


def _hold_the_columns(
    source: OSIDataset, target: OSIDataset, pairs: Sequence[Sequence[str]]
) -> bool:
    left = {field.name for field in source.fields}
    right = {field.name for field in target.fields}
    return all(pair[0] in left and pair[1] in right for pair in pairs)


def _declared_osi(rel: Dict[str, Any], source: str, target: str) -> OSIRelationship:
    return OSIRelationship(
        name=rel["name"],
        from_=source,
        to=target,
        from_columns=[pair[0] for pair in rel["pairs"]],
        to_columns=[pair[1] for pair in rel["pairs"]],
        description=rel["reasoning"],
    )


def _is_settled(guess: OSIRelationship, keys: Sequence[OSIRelationship]) -> bool:
    """Whether the declared ``keys`` answer what ``guess`` says: each of its columns is one of
    theirs, or it leads to the same table and holds a whole key and more, or names no column."""
    columns = {column.lower() for column in guess.from_columns}
    own = [
        (key.to, {column.lower() for column in key.from_columns})
        for key in keys
        if key.from_ == guess.from_
    ]
    if any(to == guess.to and (held <= columns or not columns) for to, held in own):
        return True
    return bool(columns) and columns <= {column for _, held in own for column in held}


# ── Helpers below the class ────────────────────────────────────────


def _run_tool_research_phase(
    session: StageSession,
    *,
    name: str,
    tables: Optional[Sequence[TableDefinition]] = None,
    intent: Optional[BusinessIntent] = None,
) -> List[Dict[str, Any]]:
    """Item 1 — deterministically dispatch tools from
    ``session.tool_registry`` to gather context BEFORE the LLM
    call.

    For every modeler invocation:

    * When tables are provided and ``inspect_table`` is
      registered, call it for the first 5 tables to enrich the
      prompt with deeper per-table metadata than what the
      modeler's input already carried.

    Returns a list of invocation summaries for inclusion in
    ``user_prompt_payload["prior_research"]``. The full
    :class:`ToolInvocation` records also accumulate on
    ``registry.invocations`` so the audit trail captures every
    tool call.

    LLM-driven tool dispatch (where the model decides which tool
    to call mid-draft) is v1.6+ work. This helper fires the
    deterministic baseline so the registry is genuinely invoked
    on every modeler run.
    """
    registry = getattr(session, "tool_registry", None)
    if registry is None:
        return []

    summaries: List[Dict[str, Any]] = []

    # Per-table inspection (when adapter + tool registered).
    if "inspect_table" in getattr(registry, "tools", {}) and tables:
        for table in list(tables)[:5]:
            try:
                registry.invoke("inspect_table", {"fqn": table.name})
                inv = registry.invocations[-1]
                summaries.append(
                    {
                        "tool": "inspect_table",
                        "table": table.name,
                        "success": inv.success,
                    }
                )
            except Exception:  # pragma: no cover — defensive
                pass

    return summaries


def _ensure_tool_registry(session: StageSession) -> None:
    """Item 1 — attach a default :class:`ToolRegistry` to the
    session so the v1.6+ LLM modeler's tool-use loop has tools
    to pick from.

    Best-effort: missing inputs (no catalog adapter on the
    session, no store) just produce a smaller registry. Already-
    set ``session.tool_registry`` is preserved so callers can
    inject custom registries before invoking the modeler.
    """
    if getattr(session, "tool_registry", None) is not None:
        return
    try:
        from fluid_build.copilot.agent_tools import (
            build_default_tool_registry,
        )

        registry = build_default_tool_registry(
            catalog_adapter=getattr(session, "catalog_adapter", None),
        )
        # Attribute set lazily to avoid bloating the dataclass; a
        # future v1.6 ``StageSession`` field will make this
        # first-class.
        session.tool_registry = registry  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover — defensive
        pass


def _annotate_logical_from_tables(
    *,
    session: StageSession,
    logical: LogicalDraft,
    tables: Sequence[TableDefinition],
    source_type: Optional[str],
) -> None:
    """Item 4 — attach :class:`Confidence` + :class:`ClaimProvenance`
    to every entity / relationship the modeler emitted.

    Trust calibration:

    * Hub / Fact / Dimension whose ``mapped_source_tables`` matches
      a real input table → ``confidence=0.90`` (strong DDL-backed).
    * Hub whose business_key_columns came from a primary_key on
      the input → ``confidence=0.95``.
    * Synthesised entities (no input table match) →
      ``confidence=0.40`` so the critic / operator sees them as
      "modeler invention, verify."

    Provenance kinds:

    * ``ddl_constraint`` — DDL primary / foreign key.
    * ``catalog_description`` — catalog metadata when source_type
      indicates catalog origin.
    * ``modeler_synthesis`` — the modeler invented this without a
      direct source.
    """
    try:
        from fluid_build.copilot.confidence import (
            ClaimProvenance,
            Confidence,
        )

        annotations = session.get_scratchpad().get_annotations()
        table_pk_index = {t.name.lower(): tuple(t.primary_keys or []) for t in tables}

        # DV2 hubs.
        dv2 = getattr(logical, "dv2", None)
        if dv2 is not None:
            for hub in getattr(dv2, "hubs", None) or []:
                claim_path = f"dv2.hubs.{hub.entity_name}.business_key_columns"
                # Score by how well the hub matches an input table.
                bks = tuple(hub.business_key_columns or [])
                for src in hub.mapped_source_tables or []:
                    pks = table_pk_index.get(src.lower(), ())
                    if pks and tuple(pks) == bks:
                        annotations.annotate(
                            claim_path,
                            confidence=Confidence(
                                score=0.95,
                                rationale="exact PK match on input table",
                            ),
                            provenance=ClaimProvenance(
                                kind="ddl_constraint",
                                ref=f"input:{src}#PK",
                                snippet=", ".join(pks),
                            ),
                        )
                        break
                else:
                    if hub.mapped_source_tables:
                        annotations.annotate(
                            claim_path,
                            confidence=Confidence(
                                score=0.70,
                                rationale="mapped to input table; PK overlap unclear",
                            ),
                            provenance=ClaimProvenance(
                                kind="ddl_constraint",
                                ref=f"input:{','.join(hub.mapped_source_tables or [])}",
                            ),
                        )
                    else:
                        annotations.annotate(
                            claim_path,
                            confidence=Confidence(
                                score=0.40,
                                rationale="modeler synthesis with no input mapping",
                            ),
                            provenance=ClaimProvenance(
                                kind="modeler_synthesis",
                                ref=hub.entity_name,
                            ),
                        )

        # Dimensional facts / dimensions.
        dimensional = getattr(logical, "dimensional", None)
        if dimensional is not None:
            for fact in getattr(dimensional, "facts", None) or []:
                claim_path = f"dimensional.facts.{fact.name}.measures"
                annotations.annotate(
                    claim_path,
                    confidence=Confidence(
                        score=0.80 if fact.measures else 0.40,
                        rationale=(
                            "fact has measures from input"
                            if fact.measures
                            else "fact emitted with no measures (synthesis)"
                        ),
                    ),
                    provenance=ClaimProvenance(
                        kind=("ddl_constraint" if fact.measures else "modeler_synthesis"),
                        ref=fact.name,
                    ),
                )
            for dim in getattr(dimensional, "dimensions", None) or []:
                claim_path = f"dimensional.dimensions.{dim.name}.attributes"
                annotations.annotate(
                    claim_path,
                    confidence=Confidence(
                        score=0.80 if getattr(dim, "attributes", None) else 0.40,
                        rationale=(
                            "dim has attributes"
                            if getattr(dim, "attributes", None)
                            else "dim emitted with no attributes"
                        ),
                    ),
                    provenance=ClaimProvenance(
                        kind=(
                            "ddl_constraint"
                            if getattr(dim, "attributes", None)
                            else "modeler_synthesis"
                        ),
                        ref=dim.name,
                    ),
                )

        # OSI metadata claims (domain / owner) carry source_type
        # so we know whether the catalog or the intent was the
        # provenance.
        prov_kind = (
            "catalog_description" if source_type and source_type != "ddl" else "ddl_constraint"
        )
        annotations.annotate(
            "metadata.source_kind",
            confidence=Confidence(score=1.0, rationale="known from input type"),
            provenance=ClaimProvenance(
                kind=prov_kind,
                ref=source_type or "ddl",
            ),
        )
    except Exception:  # pragma: no cover — defensive
        pass


def _record_logical_plan_from_tables(
    *,
    session: StageSession,
    name: str,
    tables: Sequence[TableDefinition],
    technique: str,
) -> None:
    """Item 3 — synthesize a :class:`StagePlan` from the table list
    and write it to the scratchpad.

    The plan is HEURISTIC — one ``create_hub`` step per table,
    one ``create_link`` step per pair of tables that share an FK
    column. The LLM modeler may produce a different shape; the
    plan exists so the critic can review the intent BEFORE the
    full Pydantic output is committed."""
    try:
        from fluid_build.copilot.planning import (
            PlanStep,
            StagePlan,
            record_plan,
        )

        steps: List[Any] = []
        for table in tables:
            steps.append(
                PlanStep(
                    kind=("create_hub" if technique == "data_vault_2" else "create_fact"),
                    target=(
                        f"hub_{table.name}" if technique == "data_vault_2" else f"fact_{table.name}"
                    ),
                    rationale=f"derived from input table {table.name!r}",
                    inputs=[table.name],
                )
            )
        # Cross-table inferred links: any two tables that mention
        # the same column name in their column lists.
        if technique == "data_vault_2":
            seen_pairs: set = set()
            for i, ta in enumerate(tables):
                for tb in tables[i + 1 :]:
                    common = {c.name.lower() for c in (ta.columns or [])} & {
                        c.name.lower() for c in (tb.columns or [])
                    }
                    if not common or (ta.name, tb.name) in seen_pairs:
                        continue
                    seen_pairs.add((ta.name, tb.name))
                    steps.append(
                        PlanStep(
                            kind="create_link",
                            target=f"lnk_{ta.name}_{tb.name}",
                            rationale=(
                                f"inferred FK overlap on column(s) "
                                f"{sorted(common)} between {ta.name!r} and "
                                f"{tb.name!r}"
                            ),
                            inputs=[ta.name, tb.name],
                        )
                    )
        plan = StagePlan(
            stage="logical",
            summary=(
                f"Forge {len(tables)} input table(s) into a {technique} model named {name!r}."
            ),
            steps=steps,
            inputs_used=[t.name for t in tables],
        )
        record_plan(plan, scratchpad=session.get_scratchpad())
    except Exception:  # pragma: no cover — defensive
        pass


def _record_logical_plan_from_intent(
    *,
    session: StageSession,
    intent: BusinessIntent,
    technique: str,
) -> None:
    """Item 3 — synthesize a plan from the intent's headline fields."""
    try:
        from fluid_build.copilot.planning import (
            PlanStep,
            StagePlan,
            record_plan,
        )

        product_name = getattr(intent, "name", "model")
        domain = getattr(intent, "domain", "") or ""
        # Step 1 — create the central entity from the intent.
        steps: List[Any] = [
            PlanStep(
                kind=("create_hub" if technique == "data_vault_2" else "create_fact"),
                target=(
                    f"hub_{product_name}" if technique == "data_vault_2" else f"fact_{product_name}"
                ),
                rationale=f"central entity for the {product_name!r} data product",
                inputs=["intent.name"],
            ),
        ]
        # Steps from declared dimensions / metrics.
        dims = getattr(intent, "dimensions", None)
        if dims is not None:
            for entity in getattr(dims, "entities", []) or []:
                ent_name = getattr(entity, "name", "")
                if not ent_name:
                    continue
                steps.append(
                    PlanStep(
                        kind=("create_hub" if technique == "data_vault_2" else "create_dimension"),
                        target=(
                            f"hub_{ent_name}" if technique == "data_vault_2" else f"dim_{ent_name}"
                        ),
                        rationale=f"declared dimension {ent_name!r} from the intent",
                        inputs=[f"intent.dimensions.entities.{ent_name}"],
                    )
                )
        metrics = getattr(intent, "metrics", None)
        if metrics is not None:
            for metric in getattr(metrics, "list", []) or []:
                metric_name = getattr(metric, "name", "")
                if not metric_name:
                    continue
                steps.append(
                    PlanStep(
                        kind="add_metric",
                        target=metric_name,
                        rationale=f"declared metric {metric_name!r} from the intent",
                        inputs=[f"intent.metrics.{metric_name}"],
                    )
                )
        plan = StagePlan(
            stage="logical",
            summary=(
                f"Forge data product {product_name!r}"
                + (f" in domain {domain!r}" if domain else "")
                + f" using technique={technique}."
            ),
            steps=steps,
            inputs_used=["intent.name", "intent.domain", "intent.dimensions", "intent.metrics"],
        )
        record_plan(plan, scratchpad=session.get_scratchpad())
    except Exception:  # pragma: no cover — defensive
        pass


def _inject_operator_corrections(
    session: StageSession,
    *,
    payload: Dict[str, Any],
    contract_name: str,
) -> None:
    """Item 4 — pull operator edits captured by ``fluid forge
    data-model learn`` and inject the top-3 corrections per record
    into the modeler prompt as ``operator_corrections``.

    The corrections take the form::

        [
          {"summary": "Previously, the operator changed
                       metadata.domain from 'commerce' to 'retail'.",
           "kind": "modified"},
          ...
        ]

    Best-effort: any error in the store path returns without
    populating the field. The LLM modeler treats this as a "soft
    bias" — the absence of guidance never breaks the forge.
    """
    if not contract_name:
        return
    try:
        from fluid_build.copilot.learning import fetch_recent_edits

        records = fetch_recent_edits(
            store=session.store,
            contract_name=contract_name,
            limit=5,
        )
        corrections: List[Dict[str, Any]] = []
        for record in records or []:
            for edit in (record.get("edits") or [])[:3]:
                corrections.append(
                    {
                        "summary": (
                            f"Previously, the operator {edit.get('kind')} "
                            f"{edit.get('path')!r}"
                            + (
                                f" from {edit.get('before')!r} to {edit.get('after')!r}"
                                if edit.get("kind") == "modified"
                                else ""
                            )
                        ),
                        "kind": edit.get("kind", ""),
                        "path": edit.get("path", ""),
                    }
                )
        if corrections:
            payload["operator_corrections"] = corrections
    except Exception:  # pragma: no cover — defensive
        pass


def _inject_scratchpad_signals(
    session: StageSession,
    *,
    payload: Dict[str, Any],
    target_stages: tuple[str, ...],
) -> None:
    """Append scratchpad signals (critic findings + validator
    feedback) to a modeler-prompt payload IN PLACE.

    Reads ``CriticFinding`` rows whose ``stage`` is in
    ``target_stages`` and ``StageFeedback`` rows whose
    ``target_stage`` is in ``target_stages``, then writes them
    into ``payload["critic_findings"]`` and
    ``payload["validator_feedback"]`` so the LLM sees them in the
    next call.

    The injection is **safe to call from a fresh session** —
    ``get_scratchpad`` lazy-creates the scratchpad if it doesn't
    yet exist and returns an empty pad on the first run, so
    nothing lands in the payload. On a repair retry, the previous
    validator's findings are already on the scratchpad and DO
    land — exactly the path that was missing before this wiring.
    """
    try:
        scratchpad = session.get_scratchpad()
    except Exception:  # pragma: no cover — defensive
        return

    critic_payload: List[Dict[str, Any]] = []
    for stage in target_stages:
        for finding in scratchpad.critic_findings_for_stage(stage):
            critic_payload.append(
                {
                    "stage": finding.stage,
                    "severity": finding.severity,
                    "message": finding.message,
                    "suggestion": finding.suggestion,
                    "target": finding.target,
                }
            )
    if critic_payload:
        payload["critic_findings"] = critic_payload

    feedback_payload: List[Dict[str, Any]] = []
    for stage in target_stages:
        for feedback in scratchpad.feedback_for_stage(stage):
            feedback_payload.append(
                {
                    "source_stage": feedback.source_stage,
                    "summary": feedback.summary,
                    "structured": feedback.structured,
                }
            )
    if feedback_payload:
        payload["validator_feedback"] = feedback_payload
