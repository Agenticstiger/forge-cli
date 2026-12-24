# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``models/semantic_models.yml`` — MetricFlow bridge for the contract semantics block.

The contract schema's ``exposes[*].semantics`` block is deliberately
MetricFlow-shaped (entities / measures / dimensions / metrics — the schema
description literally says "Compatible with dbt MetricFlow"), and forge
populates it on every expose. This module closes the loop: ``fluid generate
transformation`` emits a ``models/semantic_models.yml`` carrying
``semantic_models:`` + ``metrics:`` so the generated dbt project ships a
queryable semantic layer, validated by the same ``dbt parse`` gate as the
rest of the project.

The mapping is near-mechanical (camelCase → snake_case, wrap with
``model: ref('<expose model>')``); the value-add is the defaulting layer
that satisfies MetricFlow's parse-time strictness (verified against
dbt-core 1.11 + dbt-semantic-interfaces):

* **Primary entity is mandatory.** When the semantics block declares no
  ``type: primary`` entity, derive one from the expose's declared key
  column (``_test_mapping.column_is_key`` — same key detection the
  schema.yml/model-contract emitters use); failing that, promote the
  first ``unique`` entity; failing that, fall back to the first schema
  column. A model where no primary entity can be derived is skipped
  (with a log warning) rather than emitting YAML dbt rejects.
* **Measures need an aggregation time dimension.** ``defaults.
  agg_time_dimension`` maps from ``defaultAggTimeDimension`` when it
  resolves to a time dimension; otherwise the first time dimension is
  used. When the referenced name is a real schema column that simply
  wasn't declared as a dimension, a day-grain time dimension is
  synthesized for it. If no time dimension can be resolved at all,
  measures + metrics are dropped (entities/dimensions still emit).
* **Time dimensions need ``type_params.time_granularity``** — defaulted
  to ``day`` when the contract omits ``typeParams.timeGranularity``.
* **Element names share one namespace per model** (entities, dimensions,
  measures) — duplicates are dropped first-wins in entity → dimension →
  measure precedence order.
* **Metrics referencing missing inputs are skipped** (simple → measure
  must exist; ratio → numerator + denominator; derived → expr +
  inputMetrics), as are duplicate metric names across exposes.
  ``label`` (required by dbt >= 1.7) defaults to the metric name.
* ``agg: percentile`` maps the contract's ``aggParams``
  (``{percentile, useDiscretePercentile}``, 0.7.6+) into MetricFlow's
  ``agg_params``; when the contract omits the value it defaults to the
  shared ``DEFAULT_PERCENTILE`` (0.5 == median — identical to the MCP
  query compiler's default so both consumers answer the same number,
  and MetricFlow refuses percentile measures without agg_params).
* **A validity window maps field for field** (0.7.7): the two time
  dimensions with ``typeParams.validityParams`` carry
  ``type_params.validity_params`` (``is_start`` / ``is_end``), and the
  model takes dbt's SCD type II shape: ``primary_entity:`` names the
  natural entity, the only key MetricFlow joins a window on. dbt rejects a
  primary or unique entity, and measures, beside a window, so those are
  dropped with a warning; a natural entity without a window is dropped too
  (dbt accepts natural entities only with one), as is a window
  ``fluid validate`` reports as malformed. The window's conventions ride in
  ``config.meta.snapshot_config`` in dbt's own snapshot key names (dbt-core
  1.9+): ``unique_key`` the natural key column, ``snapshot_meta_column_names``
  the start and end columns (plus ``dbt_is_deleted`` for a boolean
  ``lifecycle.endMarker``), ``dbt_valid_to_current`` the ``openEnd`` literal cast
  to the end column's date or timestamp type (only a literal that fully matches
  an ISO date or timestamp is written, any other is dropped with a warning, so
  contract text never reaches the YAML unvalidated), and ``hard_deletes:
  new_record`` with that marker. MetricFlow joins a window on ``[start, end)``,
  so a ``chain`` of ``dayBefore`` or ``none`` (a version valid on ``[start, end]``)
  logs a warning: the end day of such a version reads no version there.
* **Relationships are not exported** (0.7.7): MetricFlow joins by entity
  name, so ``semantics.relationships`` is informational here and
  ``fluid validate`` warns when one has no matching entity pair.
* **A day-grain time spine model ships alongside** — real ``dbt parse``
  (1.11) rejects any project with semantic models but no time spine
  ("The semantic layer requires a time spine model with granularity DAY
  or smaller"). We emit ``models/metricflow_time_spine.sql`` (built on
  dbt-core's cross-database ``dbt.date_spine`` macro — no package
  dependency) plus the modern ``time_spine:`` YAML config (dbt >= 1.9
  shape; the venv's parse gate runs 1.11).

No-op guarantee: contracts without any ``exposes[*].semantics`` produce
no file — byte-identical output to the pre-semantics generator.
"""

from __future__ import annotations

import datetime
import logging
import re
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Set, Tuple

import yaml

from fluid_build.forge_datamodel.semantics_builder import (
    declares_validity_params,
    metricflow_name,
    validity_window,
    version_window,
)
from fluid_build.util.dbt_jinja import GeneratedJinja, dbt_name, inert

from ..base import GenerationResult
from . import _test_mapping as _tm

logger = logging.getLogger(__name__)

_HEADER = (
    "# Generated by fluid generate — do not edit manually.\n# Regenerate with: fluid generate\n\n"
)

# MetricFlow accepts these grains (dbt-semantic-interfaces TimeGranularity).
_VALID_GRAINS = {"nanosecond", "microsecond", "millisecond", "second", "minute", "hour"} | {
    "day",
    "week",
    "month",
    "quarter",
    "year",
}
_DEFAULT_GRAIN = "day"

try:
    from fluid_build.util.contract import get_expose_contract, get_expose_id, get_exposes
except ImportError:  # pragma: no cover

    def get_exposes(contract):
        return contract.get("exposes", [])

    def get_expose_id(expose):
        return expose.get("exposeId") or expose.get("id")

    def get_expose_contract(expose):
        return expose.get("contract")


def _sanitize_name(raw: str) -> str:
    """Coerce a contract name into a MetricFlow-legal identifier.

    MetricFlow element names must be word-character identifiers that
    don't start with a digit. Collapse everything else to ``_``. One rule,
    shared with ``fluid validate`` (``semantics_builder.metricflow_name``).
    """
    return metricflow_name(raw)


#: The semantics collections the bridge maps. The schema requires each to be a list.
_COLLECTIONS = ("entities", "dimensions", "measures", "metrics")


def _listed_collections(semantics: Mapping[str, Any], expose_id: Any) -> Mapping[str, Any]:
    """``semantics`` with each collection that is not a list read as empty, with a warning.

    ``fluid generate`` also runs on contracts nobody validated. ``fluid validate`` reads such a
    collection as empty too, and leaves the error to the schema.
    """
    malformed = [
        key for key in _COLLECTIONS if key in semantics and not isinstance(semantics[key], list)
    ]
    if not malformed:
        return semantics
    for key in malformed:
        logger.warning(
            "semantic_models: expose %r: semantics.%s is %s, not a list, so it is read as empty "
            "(fluid validate reports the schema error)",
            expose_id,
            key,
            _yaml_kind(semantics[key]),
        )
    return {**semantics, **{key: [] for key in malformed}}


def _yaml_kind(value: Any) -> str:
    """What ``value`` is, in the words of the YAML a contract is written in."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, Mapping):
        return "a mapping"
    return f"a {type(value).__name__}"


def _input_metrics(raw: Mapping[str, Any]) -> List[str]:
    """A metric's ``inputMetrics`` as MetricFlow names; empty when it is not a list."""
    names = raw.get("inputMetrics")
    return (
        [_sanitize_name(m) for m in names if _sanitize_name(m)] if isinstance(names, list) else []
    )


def _schema_columns(expose: Mapping[str, Any]) -> List[Dict[str, Any]]:
    contract_section = get_expose_contract(expose) or {}
    cols = contract_section.get("schema", [])
    if not isinstance(cols, list):
        return []
    return [c for c in cols if isinstance(c, dict) and c.get("name")]


# ---------------------------------------------------------------------------
# Entities
# ---------------------------------------------------------------------------


def _build_entities(
    semantics: Mapping[str, Any],
    expose: Mapping[str, Any],
    model_name: str,
    window: Optional[Tuple[str, str, str]] = None,
) -> List[Dict[str, Any]]:
    """Map contract entities, guaranteeing exactly one primary entity.

    With a validity ``window`` the model takes dbt's SCD type II shape instead:
    the natural entity plus foreign ones, and no primary entity (the caller
    sets ``primary_entity:`` to the natural one), because dbt rejects a primary
    or unique entity beside a window.
    """
    entities: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    have_primary = False

    for raw in semantics.get("entities") or []:
        if not isinstance(raw, Mapping) or not raw.get("name"):
            continue
        name = _sanitize_name(raw["name"])
        if not name or name in seen:
            continue
        etype = str(raw.get("type") or "foreign").strip().lower()
        if etype not in ("primary", "foreign", "unique", "natural"):
            etype = "foreign"
        if not _entity_fits_window(etype, window, raw.get("name"), model_name):
            continue
        if etype == "primary":
            if have_primary:
                # MetricFlow allows at most one primary entity.
                etype = "unique"
            else:
                have_primary = True
        entity: Dict[str, Any] = {"name": name, "type": etype}
        if raw.get("expr"):
            entity["expr"] = str(raw["expr"])
        if raw.get("description"):
            entity["description"] = str(raw["description"])
        entities.append(entity)
        seen.add(name)

    if window is not None:
        return entities
    if not have_primary:
        derived = _derive_primary_entity(expose, model_name, seen)
        if derived is None:
            # Last resort: promote the first unique entity to primary.
            for entity in entities:
                if entity["type"] == "unique":
                    entity["type"] = "primary"
                    have_primary = True
                    break
        else:
            entities.insert(0, derived)
            have_primary = True

    if not have_primary:
        return []
    return entities


def _entity_fits_window(
    etype: str, window: Optional[Tuple[str, str, str]], name: Any, model_name: str
) -> bool:
    """False, with a warning, for an entity dbt rejects given the model's validity window.

    dbt accepts no primary or unique entity beside a window, and a natural entity
    only with one (dbt-semantic-interfaces ``SemanticModelValidityWindowRule`` and
    ``NaturalEntityConfigurationRule``).
    """
    if window is not None and etype in ("primary", "unique"):
        logger.warning(
            "semantic_models: dropping %s entity %r on %s (dbt MetricFlow accepts no "
            "primary or unique entity beside a validity window)",
            etype,
            name,
            model_name,
        )
        return False
    if window is None and etype == "natural":
        logger.warning(
            "semantic_models: dropping natural entity %r on %s (dbt MetricFlow accepts a "
            "natural entity only with a validity window: two time dimensions with "
            "typeParams.validityParams)",
            name,
            model_name,
        )
        return False
    return True


def _derive_primary_entity(
    expose: Mapping[str, Any],
    model_name: str,
    taken: Set[str],
) -> Optional[Dict[str, Any]]:
    """Derive a primary entity from the expose's declared key column.

    Mirrors the forge semantics emitter's naming (``order_id`` → entity
    ``order`` with ``expr: order_id``). Falls back to the first schema
    column when no column is declared a key.
    """
    columns = _schema_columns(expose)
    key_col: Optional[str] = None
    for col in columns:
        if _tm.column_is_key(col):
            key_col = str(col["name"])
            break
    if key_col is None and columns:
        key_col = str(columns[0]["name"])
    if key_col is None:
        return None

    base = _sanitize_name(re.sub(r"_id$", "", key_col) or key_col)
    if not base:
        base = _sanitize_name(key_col)
    if not base:
        return None
    if base in taken:
        base = _sanitize_name(f"{model_name}_{base}")
        if not base or base in taken:
            return None
    return {"name": base, "type": "primary", "expr": key_col}


# ---------------------------------------------------------------------------
# Dimensions + aggregation time dimension
# ---------------------------------------------------------------------------


def _build_dimensions(
    semantics: Mapping[str, Any],
    used_names: Set[str],
    window: Optional[Tuple[str, str, str]] = None,
) -> List[Dict[str, Any]]:
    """Map contract dimensions; time dims always get a granularity.

    The bounds of a validity ``window`` also get ``validity_params``.
    """
    dimensions: List[Dict[str, Any]] = []
    for raw in semantics.get("dimensions") or []:
        if not isinstance(raw, Mapping) or not raw.get("name"):
            continue
        name = _sanitize_name(raw["name"])
        if not name or name in used_names:
            continue
        dtype = str(raw.get("type") or "categorical").strip().lower()
        if dtype not in ("categorical", "time"):
            dtype = "categorical"
        dim: Dict[str, Any] = {"name": name, "type": dtype}
        if raw.get("expr"):
            dim["expr"] = str(raw["expr"])
        if raw.get("description"):
            dim["description"] = str(raw["description"])
        if dtype == "time":
            grain = None
            type_params = raw.get("typeParams")
            if isinstance(type_params, Mapping):
                grain = str(type_params.get("timeGranularity") or "").strip().lower() or None
            if grain not in _VALID_GRAINS:
                # MetricFlow refuses time dimensions without a granularity.
                grain = _DEFAULT_GRAIN
            dim["type_params"] = {"time_granularity": grain}
            bound = _window_bound(raw["name"], window)
            if bound:
                dim["type_params"]["validity_params"] = bound
        dimensions.append(dim)
        used_names.add(name)
    return dimensions


def _window_bound(name: Any, window: Optional[Tuple[str, str, str]]) -> Optional[Dict[str, bool]]:
    """``validity_params`` for a dimension that bounds the validity ``window``, else ``None``."""
    if window is not None and name == window[0]:
        return {"is_start": True}
    if window is not None and name == window[1]:
        return {"is_end": True}
    return None


def _resolve_agg_time_dimension(
    semantics: Mapping[str, Any],
    dimensions: List[Dict[str, Any]],
    expose: Mapping[str, Any],
    used_names: Set[str],
) -> Optional[str]:
    """Resolve the model-level default aggregation time dimension.

    Resolution order (each step must yield a *time* dimension in this
    model — MetricFlow rejects agg_time_dimension references that
    aren't):

    1. ``defaultAggTimeDimension`` when it names an emitted time
       dimension.
    2. ``defaultAggTimeDimension`` when it names a schema column not
       declared as a dimension — synthesize a day-grain time dimension
       for it (appended to ``dimensions`` in place).
    3. The first emitted time dimension.
    4. ``None`` — the caller drops measures + metrics.
    """
    time_dims = {d["name"] for d in dimensions if d.get("type") == "time"}
    declared = _sanitize_name(semantics.get("defaultAggTimeDimension") or "")

    if declared and declared in time_dims:
        return declared

    if declared and declared not in used_names:
        column_names = {str(c["name"]) for c in _schema_columns(expose)}
        if declared in column_names:
            dimensions.append(
                {
                    "name": declared,
                    "type": "time",
                    "type_params": {"time_granularity": _DEFAULT_GRAIN},
                }
            )
            used_names.add(declared)
            return declared

    if time_dims:
        # Deterministic: first time dimension in emitted order.
        for dim in dimensions:
            if dim.get("type") == "time":
                return dim["name"]
    return None


# ---------------------------------------------------------------------------
# Measures
# ---------------------------------------------------------------------------

# FLUID ``measures[].agg`` (the 0.7.x schema enum) → the MetricFlow
# ``AggregationType`` spelling dbt parses. Every token but ``avg`` is shared;
# dbt's enum is
# ['sum','min','max','count_distinct','sum_boolean','average','percentile',
#  'median','count'] and has no ``avg``, so passing the FLUID token straight
# through made ``dbt parse`` abort on the generated project with
# "ValueError: Invalid enum value: `avg` in enum AggregationType" — i.e. any
# contract using a first-class FLUID agg produced an unparseable dbt project.
# The inverse map lives in ``cli/import_workflow/dbt.py`` so the round trip
# closes in both directions.
AGG_TO_METRICFLOW: Dict[str, str] = {
    "sum": "sum",
    "avg": "average",
    "count": "count",
    "count_distinct": "count_distinct",
    "min": "min",
    "max": "max",
    "median": "median",
    "percentile": "percentile",
}

_VALID_AGGS = frozenset(AGG_TO_METRICFLOW)

# Default when a percentile measure carries no ``aggParams.percentile``.
# MUST stay equal to ``output_ports/mcp/query_compiler.DEFAULT_PERCENTILE``
# (pinned by tests) so the governed query path and the exported dbt
# project answer the same number for the same contract. 0.5 == median.
DEFAULT_PERCENTILE = 0.5


def _semantic_model_meta(semantics: Mapping[str, Any]) -> Dict[str, Any]:
    """Contract ``tags`` / ``labels`` → dbt ``config.meta`` payload.

    Namespaced keys (``fluid_tags`` / ``fluid_labels``) so they never
    collide with a user's own dbt meta conventions and the manifest
    importer can recover them losslessly."""
    meta: Dict[str, Any] = {}
    tags = semantics.get("tags")
    if isinstance(tags, list) and tags:
        meta["fluid_tags"] = [str(t) for t in tags]
    labels = semantics.get("labels")
    if isinstance(labels, Mapping) and labels:
        meta["fluid_labels"] = {str(k): str(v) for k, v in labels.items()}
    return meta


def _percentile_agg_params(raw: Any) -> Dict[str, Any]:
    """Map the contract's ``aggParams`` into MetricFlow ``agg_params``.

    Out-of-range / malformed values fall back to the default rather than
    emitting YAML ``dbt parse`` rejects — consistent with this module's
    degrade-don't-fail posture (the strict path is the MCP compiler).
    """
    params = raw if isinstance(raw, Mapping) else {}
    percentile = params.get("percentile", DEFAULT_PERCENTILE)
    if (
        isinstance(percentile, bool)
        or not isinstance(percentile, (int, float))
        or not 0 <= float(percentile) <= 1
    ):
        percentile = DEFAULT_PERCENTILE
    agg_params: Dict[str, Any] = {"percentile": float(percentile)}
    if _tm.is_truthy(params.get("useDiscretePercentile")):
        agg_params["use_discrete_percentile"] = True
    return agg_params


def _build_measures(
    semantics: Mapping[str, Any],
    used_names: Set[str],
    time_dims: Set[str],
    model_label: str,
) -> List[Dict[str, Any]]:
    """Map contract measures. Caller guarantees a default agg time dim exists."""
    measures: List[Dict[str, Any]] = []
    for raw in semantics.get("measures") or []:
        if not isinstance(raw, Mapping) or not raw.get("name"):
            continue
        name = _sanitize_name(raw["name"])
        if not name or name in used_names:
            logger.warning(
                "semantic_models: dropping measure %r on %s (duplicate element name)",
                raw.get("name"),
                model_label,
            )
            continue
        agg = str(raw.get("agg") or "").strip().lower()
        if agg not in _VALID_AGGS:
            logger.warning(
                "semantic_models: dropping measure %r on %s (unsupported agg %r)",
                name,
                model_label,
                raw.get("agg"),
            )
            continue
        measure: Dict[str, Any] = {"name": name, "agg": AGG_TO_METRICFLOW[agg]}
        if raw.get("description"):
            measure["description"] = str(raw["description"])
        if raw.get("expr"):
            measure["expr"] = str(raw["expr"])
        if agg == "percentile":
            # MetricFlow refuses percentile measures without agg_params.
            # Map the contract's aggParams (0.7.6+); default matches the
            # MCP query compiler (DEFAULT_PERCENTILE) so the governed
            # query path and the exported dbt project agree.
            measure["agg_params"] = _percentile_agg_params(raw.get("aggParams"))
        override = _sanitize_name(raw.get("aggTimeDimension") or "")
        if override and override in time_dims:
            measure["agg_time_dimension"] = override
        nad = raw.get("nonAdditiveDimension")
        if isinstance(nad, Mapping) and nad.get("name"):
            nad_name = _sanitize_name(nad["name"])
            if nad_name in time_dims:
                window_choice = str(nad.get("windowChoice") or "min").strip().lower()
                if window_choice not in ("min", "max"):
                    window_choice = "min"
                measure["non_additive_dimension"] = {
                    "name": nad_name,
                    "window_choice": window_choice,
                }
        if _tm.is_truthy(raw.get("createMetric")):
            measure["create_metric"] = True
        measures.append(measure)
        used_names.add(name)
    return measures


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _build_metrics(
    semantics: Mapping[str, Any],
    measure_names: Set[str],
    metric_names_taken: Set[str],
    model_label: str,
    deferred: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Map contract metrics → dbt metrics (simple / derived / ratio).

    Metrics whose inputs can't be satisfied are skipped with a warning —
    an emitted metric that fails ``dbt parse`` is worse than an honest
    omission. Simple metrics are checked against this model's emitted
    measures right here; ratio/derived metrics reference OTHER metrics
    (a project-global namespace, possibly defined by a later expose), so
    they are appended to ``deferred`` as ``{"metric": doc, "inputs":
    [names]}`` and resolved by :func:`_resolve_deferred_metrics` once
    every expose has contributed its metric names.
    """
    metrics: List[Dict[str, Any]] = []
    for raw in semantics.get("metrics") or []:
        if not isinstance(raw, Mapping) or not raw.get("name"):
            continue
        name = _sanitize_name(raw["name"])
        if not name:
            continue
        if name in metric_names_taken:
            logger.warning(
                "semantic_models: dropping metric %r on %s (duplicate metric name)",
                name,
                model_label,
            )
            continue
        mtype = str(raw.get("type") or "").strip().lower()

        type_params: Optional[Dict[str, Any]] = None
        if mtype == "simple":
            measure = _sanitize_name(raw.get("measure") or "")
            if measure not in measure_names:
                logger.warning(
                    "semantic_models: dropping simple metric %r on %s " "(measure %r not emitted)",
                    name,
                    model_label,
                    raw.get("measure"),
                )
                continue
            type_params = {"measure": measure}
        elif mtype == "ratio":
            input_metrics = _input_metrics(raw)
            numerator = _sanitize_name(raw.get("numerator") or "") or (
                input_metrics[0] if len(input_metrics) >= 1 else ""
            )
            denominator = _sanitize_name(raw.get("denominator") or "") or (
                input_metrics[1] if len(input_metrics) >= 2 else ""
            )
            if not numerator or not denominator:
                logger.warning(
                    "semantic_models: dropping ratio metric %r on %s "
                    "(needs numerator + denominator)",
                    name,
                    model_label,
                )
                continue
            type_params = {"numerator": numerator, "denominator": denominator}
        elif mtype == "derived":
            expr = str(raw.get("expr") or "").strip()
            input_metrics = _input_metrics(raw)
            if not expr or not input_metrics:
                logger.warning(
                    "semantic_models: dropping derived metric %r on %s "
                    "(needs expr + inputMetrics)",
                    name,
                    model_label,
                )
                continue
            type_params = {"expr": expr, "metrics": [{"name": m} for m in input_metrics]}
        else:
            logger.warning(
                "semantic_models: dropping metric %r on %s (unsupported type %r)",
                name,
                model_label,
                raw.get("type"),
            )
            continue

        metric: Dict[str, Any] = {
            "name": name,
            # dbt >= 1.7 requires a label on every metric.
            "label": str(raw.get("name")),
            "type": mtype,
        }
        if raw.get("description"):
            metric["description"] = str(raw["description"])
        metric["type_params"] = type_params
        if raw.get("filter"):
            # dbt never renders a metric's filter (SchemaYamlRenderer skips it): MetricFlow
            # reads its {{ Dimension(...) }} template itself, in a sandbox.
            metric["filter"] = GeneratedJinja(str(raw["filter"]))
        if raw.get("owner"):
            # Contract governance surfaces in dbt as config.meta — accepted
            # by dbt parse (verified 1.11) and round-tripped by the manifest
            # importer, so `owner` survives contract → dbt → contract.
            metric["config"] = {"meta": {"owner": str(raw["owner"])}}

        if mtype == "simple":
            metrics.append(metric)
        else:
            # ratio / derived: inputs are metric names — resolve globally
            # once all exposes have emitted (a reference to a dropped
            # metric would fail dbt parse).
            inputs = (
                [type_params["numerator"], type_params["denominator"]]
                if mtype == "ratio"
                else [m["name"] for m in type_params["metrics"]]
            )
            deferred.append({"metric": metric, "inputs": inputs, "model": model_label})
        metric_names_taken.add(name)
    return metrics


def _resolve_deferred_metrics(
    deferred: List[Dict[str, Any]],
    emitted_names: Set[str],
) -> List[Dict[str, Any]]:
    """Fixpoint-resolve ratio/derived metrics against emitted metric names.

    A deferred metric emits only when every input metric it references
    actually exists in the project (simple metrics, ``create_metric``
    measures, or other deferred metrics resolved in an earlier pass —
    hence the fixpoint loop: a ratio may reference a derived metric).
    Whatever cannot be satisfied is dropped with a warning.
    """
    resolved: List[Dict[str, Any]] = []
    pending = list(deferred)
    progress = True
    while progress and pending:
        progress = False
        still_pending: List[Dict[str, Any]] = []
        for item in pending:
            if all(name in emitted_names for name in item["inputs"]):
                resolved.append(item["metric"])
                emitted_names.add(item["metric"]["name"])
                progress = True
            else:
                still_pending.append(item)
        pending = still_pending
    for item in pending:
        missing = [name for name in item["inputs"] if name not in emitted_names]
        logger.warning(
            "semantic_models: dropping %s metric %r on %s (input metrics %s not emitted)",
            item["metric"]["type"],
            item["metric"]["name"],
            item["model"],
            missing,
        )
    return resolved


# ---------------------------------------------------------------------------
# Time spine (mandatory companion of any semantic model)
# ---------------------------------------------------------------------------

# dbt-core's cross-database date_spine macro — portable across adapters,
# no dbt_utils dependency. Fixed range keeps the emit deterministic.
_TIME_SPINE_SQL = """{{ config(materialized='table') }}

-- Generated by fluid generate — do not edit manually.
-- MetricFlow requires a day-grain time spine in any project with
-- semantic models. Range is fixed so the emit stays deterministic.

with days as (
    {{ dbt.date_spine('day', "cast('2020-01-01' as date)", "cast('2035-01-01' as date)") }}
)

select cast(date_day as date) as date_day
from days
"""

_TIME_SPINE_MODEL_DEF: Dict[str, Any] = {
    "name": "metricflow_time_spine",
    "description": "Day-grain time spine required by the MetricFlow semantic layer.",
    "time_spine": {"standard_granularity_column": "date_day"},
    "columns": [{"name": "date_day", "granularity": "day"}],
}


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _model_window(semantics: Mapping[str, Any], expose_id: Any) -> Optional[Tuple[str, str, str]]:
    """The expose's validity window, or ``None``; a malformed one is dropped with a warning.

    ``validity_window`` holds the rules ``fluid validate`` reports, a bound whose
    MetricFlow name another entity or dimension also takes among them, so the bridge
    never writes a window with one bound (dbt rejects it).
    """
    window = validity_window(semantics)
    if window is None and declares_validity_params(semantics):
        logger.warning(
            "semantic_models: expose %r declares validityParams that do not form a validity "
            "window (fluid validate names the problem), so its validity params are dropped",
            expose_id,
        )
    return window


# ASCII digits only (``\d`` also matches every other script's digits); the calendar is checked
# by :func:`_is_calendar_date`, the clock by the ranges here.
_DATE_LITERAL = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CLOCK = r"([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9](\.[0-9]{1,6})?)?"
_TIMESTAMP_LITERAL = re.compile(rf"[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}[T ]{_CLOCK}")
# A timestamp with a zone designator: ``Z`` or a ``+hh:mm`` / ``-hh:mm`` offset.
_TIMESTAMP_TZ_LITERAL = re.compile(
    rf"[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}[T ]{_CLOCK}(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])?"
)
_TIMESTAMP_TZ_TYPES = ("timestamptz", "timestamp_tz", "timestamp with time zone")


def _declared_type(expose: Mapping[str, Any], column: str) -> str:
    """The lower-cased declared type of a schema column, ``""`` when it declares none."""
    for col in _schema_columns(expose):
        if col.get("name") == column:
            return str(col.get("type") or "").strip().lower()
    return ""


def _is_calendar_date(literal: str) -> bool:
    """Whether the first ten characters of ``literal`` are a real calendar date."""
    try:
        datetime.date.fromisoformat(literal[:10])
    except ValueError:
        return False
    return True


def _open_end_expression(
    literal: str, column_type: str, expose_id: Any
) -> Optional[GeneratedJinja]:
    """``dbt_valid_to_current`` for an ``openEnd`` literal, ``None`` (warned) when unsafe.

    Only a literal that fully matches an ISO date (date column) or timestamp (timestamp
    column) is written, so what reaches the YAML holds digits and ``-:.T +Z`` only. A
    zoned timestamp column (``timestamptz``) also takes a ``Z`` or ``+hh:mm`` offset; a
    naive timestamp column does not.
    """
    sql_type: Optional[str] = None
    if column_type == "date" and _DATE_LITERAL.fullmatch(literal) and _is_calendar_date(literal):
        sql_type = "date"
    elif column_type.startswith(("timestamp", "datetime")):
        pattern = (
            _TIMESTAMP_TZ_LITERAL if column_type in _TIMESTAMP_TZ_TYPES else _TIMESTAMP_LITERAL
        )
        if pattern.fullmatch(literal) and _is_calendar_date(literal):
            sql_type = "timestamp"
    if sql_type is None:
        logger.warning(
            "semantic_models: expose %r: openEnd is not an ISO date or timestamp that matches "
            "its end column's declared type (%s), so dbt_valid_to_current is left out",
            expose_id,
            column_type or "undeclared",
        )
        return None
    return GeneratedJinja(f"cast('{literal}' as {sql_type})")


def _semantic_model_meta_with_window(
    semantics: Mapping[str, Any],
    expose: Mapping[str, Any],
    expose_id: Any,
    window: Optional[Tuple[str, str, str]],
) -> Dict[str, Any]:
    """The model's ``config.meta``: tags and labels, then the window's ``snapshot_config``."""
    meta = _semantic_model_meta(semantics)
    snapshot = _snapshot_config(semantics, expose, expose_id) if window is not None else None
    if snapshot is not None:
        meta = {**meta, "snapshot_config": snapshot}
    return meta


def _snapshot_config(
    semantics: Mapping[str, Any], expose: Mapping[str, Any], expose_id: Any
) -> Optional[Dict[str, Any]]:
    """The dbt snapshot configuration that writes the expose's validity window, or ``None``."""
    win = version_window(semantics)
    if win is None:
        return None
    config: Dict[str, Any] = {"unique_key": win.key}
    names: Dict[str, str] = {
        "dbt_valid_from": win.start_column,
        "dbt_valid_to": win.end_column,
    }
    boolean_marker = (
        win.end_marker is not None
        and win.end_marker[1] is True
        and _declared_type(expose, win.end_marker[0]) in ("boolean", "bool")
    )
    if boolean_marker and win.end_marker is not None:
        names["dbt_is_deleted"] = win.end_marker[0]
    config["snapshot_meta_column_names"] = names
    if win.open_end is not None:
        expression = _open_end_expression(
            win.open_end, _declared_type(expose, win.end_column), expose_id
        )
        if expression is not None:
            config["dbt_valid_to_current"] = expression
    if boolean_marker:
        config["hard_deletes"] = "new_record"
    if win.chain in ("dayBefore", "none"):
        logger.warning(
            "semantic_models: expose %r declares chain %r, so a closed version is valid on "
            "[start, end]; MetricFlow joins a window on [start, end), so the end day of a "
            "version reads no version there",
            expose_id,
            win.chain,
        )
    return config


def _model_measures(
    semantics: Mapping[str, Any],
    expose: Mapping[str, Any],
    dimensions: List[Dict[str, Any]],
    used_names: Set[str],
    window: Optional[Tuple[str, str, str]],
    model_name: str,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """``(agg_time_dimension, measures)`` for one model; ``(None, [])`` when dbt would reject them.

    Measures need an aggregation time dimension, and dbt accepts none beside a
    validity window.
    """
    if window is not None:
        if semantics.get("measures"):
            logger.warning(
                "semantic_models: expose %r has measures beside a validity window, which "
                "dbt MetricFlow does not accept: measures + metrics dropped",
                get_expose_id(expose),
            )
        return None, []
    agg_time_dim = _resolve_agg_time_dimension(semantics, dimensions, expose, used_names)
    if agg_time_dim is None:
        if semantics.get("measures"):
            logger.warning(
                "semantic_models: expose %r has measures but no resolvable "
                "time dimension: measures + metrics dropped",
                get_expose_id(expose),
            )
        return None, []
    time_dims = {d["name"] for d in dimensions if d.get("type") == "time"}
    return agg_time_dim, _build_measures(semantics, used_names, time_dims, model_name)


def generate_semantic_models(
    contract: Dict[str, Any],
    emitted_models: Optional[Set[str]] = None,
    elsewhere: AbstractSet[str] = frozenset(),
) -> GenerationResult:
    """Emit ``models/semantic_models.yml`` from ``exposes[*].semantics``.

    Returns ``{}`` (graceful no-op) when no expose carries a semantics
    block — hand-authored contracts often lack one, and the generated
    project must stay byte-identical for them.

    ``emitted_models`` is the set of model names this generation actually
    wrote (basenames, no ``.sql``). A semantic model's ``model:`` key is
    ``ref('<exposeId>')``, but the intent / multi-stage / embedded-logic
    model emitters name their files from *stage* names, so on those paths
    the ref points at a node that does not exist and ``dbt parse`` fails
    the whole project::

        Semantic_Model 'semantic_model.x.orders' depends on a node named
        'orders' which was not found

    When the caller supplies the emitted set, a semantic model whose ref
    target is missing is dropped with a loud warning rather than poisoning
    the project. Callers that pass nothing keep the previous behaviour.
    An expose in ``elsewhere`` (``_exposes.not_of``) is left out without
    a warning: this project is not meant to have a model of it.
    """
    semantic_models: List[Dict[str, Any]] = []
    all_metrics: List[Dict[str, Any]] = []
    deferred_metrics: List[Dict[str, Any]] = []
    metric_names_taken: Set[str] = set()
    emitted_metric_names: Set[str] = set()
    model_names_taken: Set[str] = set()

    for expose in get_exposes(contract):
        if not isinstance(expose, dict):
            continue
        semantics = expose.get("semantics")
        if not isinstance(semantics, Mapping) or not semantics:
            continue
        expose_id = get_expose_id(expose)
        if not expose_id or expose_id in elsewhere:
            continue
        model_name = _sanitize_name(expose_id)
        if not model_name or model_name in model_names_taken:
            continue

        semantics = _listed_collections(semantics, expose_id)
        window = _model_window(semantics, expose_id)
        entities = _build_entities(semantics, expose, model_name, window)
        if not entities:
            logger.warning(
                "semantic_models: skipping expose %r (no primary entity could be derived)",
                expose_id,
            )
            continue

        used_names: Set[str] = {e["name"] for e in entities}
        dimensions = _build_dimensions(semantics, used_names, window)
        agg_time_dim, measures = _model_measures(
            semantics, expose, dimensions, used_names, window, model_name
        )

        if emitted_models is not None and expose_id not in emitted_models:
            logger.warning(
                "semantic_models: skipping expose %r — its ref('%s') target is not "
                "among the emitted models (%s). Emitting it would make `dbt parse` "
                "fail for the whole project.",
                expose_id,
                expose_id,
                ", ".join(sorted(emitted_models)) or "none",
            )
            continue

        model_def: Dict[str, Any] = {
            "name": model_name,
            # dbt renders ``{{ <model> }}``, so the exposeId must not be able to end the
            # quoted name (fluid_build/util/dbt_jinja.py).
            "model": GeneratedJinja(f"ref('{dbt_name(expose_id, 'exposeId')}')"),
        }
        description = semantics.get("description") or expose.get("description")
        if description:
            model_def["description"] = str(description)
        meta = _semantic_model_meta_with_window(semantics, expose, expose_id, window)
        if meta:
            # tags/labels ride in config.meta (dbt-parse-verified on 1.11;
            # round-tripped by the manifest importer via fluid_tags /
            # fluid_labels keys).
            model_def["config"] = {"meta": meta}
        if agg_time_dim is not None and measures:
            model_def["defaults"] = {"agg_time_dimension": agg_time_dim}
        if window is not None:
            # dbt's SCD type II shape: the natural entity stands in as the
            # primary entity a model with dimensions must have.
            model_def["primary_entity"] = _sanitize_name(window[2])
        model_def["entities"] = entities
        if dimensions:
            model_def["dimensions"] = dimensions
        if measures:
            model_def["measures"] = measures

        semantic_models.append(model_def)
        model_names_taken.add(model_name)

        measure_names = {m["name"] for m in measures}
        # A ``create_metric`` measure auto-creates a metric bearing its
        # name — that name is claimed (an explicit same-named metric
        # would collide at parse) and counts as resolvable input for
        # ratio/derived metrics.
        create_metric_names = {m["name"] for m in measures if m.get("create_metric")}
        metric_names_taken.update(create_metric_names)
        emitted_metric_names.update(create_metric_names)

        simple_metrics = _build_metrics(
            semantics, measure_names, metric_names_taken, model_name, deferred_metrics
        )
        emitted_metric_names.update(m["name"] for m in simple_metrics)
        all_metrics.extend(simple_metrics)

    if not semantic_models:
        return {}

    all_metrics.extend(_resolve_deferred_metrics(deferred_metrics, emitted_metric_names))

    # Contract text is written as text dbt never runs (fluid_build/util/dbt_jinja.py).
    data: Dict[str, Any] = {"semantic_models": inert(semantic_models)}
    if all_metrics:
        data["metrics"] = inert(all_metrics)
    # MetricFlow refuses to parse a project with semantic models but no
    # day-grain (or smaller) time spine. Ship one + its YAML config.
    data["models"] = [_TIME_SPINE_MODEL_DEF]
    content = _HEADER + yaml.dump(
        data, default_flow_style=False, sort_keys=False, allow_unicode=True
    )
    return {
        "models/semantic_models.yml": content,
        "models/metricflow_time_spine.sql": _TIME_SPINE_SQL,
    }
