# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Shared primitives for building ``exposes[].semantics`` blocks.

The contract semantics block has two independent producers — the
data-model pipeline (``forge_datamodel/emit/fluid_contract.py``) and the
copilot interview path (``cli/forge_copilot_contract_helpers.py``) —
which historically shared no code and drifted (different agg inference,
different grain handling, neither populating
``defaultAggTimeDimension``). The assembly idioms that must agree across
producers live here; per-path naming conventions (pinned by each path's
tests) stay with the paths.

The headline fix carried by this module: OSI metric expressions are
whole aggregate calls (``SUM(amount)``), and the previous translation
copied them verbatim into ``measures[].expr`` next to an inferred
``agg`` — so both consumers double-aggregated (the MCP query compiler
rendered ``SUM(SUM(amount))``, invalid SQL on every engine, and the dbt
MetricFlow bridge exported the same double wrap).
:func:`measure_from_aggregate_expression` strips the outer aggregate
when the expression is a single aggregate call, and
:func:`infer_measure_agg` classifies ``COUNT(DISTINCT …)`` as
``count_distinct`` (previously misfiled as plain ``count``).
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build.forge_datamodel import time_grains as _time_grains

# Single top-level aggregate call, e.g. ``SUM(amount)`` / ``count( * )``.
# The inner expression is validated for balanced parens separately so
# ``SUM(a) / COUNT(b)`` (which this regex also matches end-to-end with
# inner ``a) / COUNT(b``) is rejected as "not a single aggregate".
_AGGREGATE_CALL_RE = re.compile(
    r"(?is)^\s*(sum|avg|min|max|median|count)\s*\((.*)\)\s*$",
)
_DISTINCT_PREFIX_RE = re.compile(r"(?is)^\s*distinct\s+(.+)$")

# ANY aggregate function call anywhere in an expression — broader than
# :data:`_AGGREGATE_CALL_RE`, which only matches an expression that is
# EXACTLY one aggregate call. Used by the contract validator to reject
# the double-aggregation shape, including the compound forms the
# single-call parser deliberately skips (``SUM(a) / COUNT(b)``). The
# trailing ``\s*\(`` is what keeps a column named ``count_of_orders``
# from matching.
#: What a dbt MetricFlow element name may not hold (``metricflow_name``).
_METRICFLOW_NAME_RE = re.compile(r"[^A-Za-z0-9_]+")

_ANY_AGGREGATE_CALL_RE = re.compile(
    r"(?i)\b("
    r"sum|avg|mean|min|max|median|count|"
    r"stddev|stddev_pop|stddev_samp|variance|var_pop|var_samp|"
    r"percentile_cont|percentile_disc|approx_percentile|approx_count_distinct|"
    r"array_agg|string_agg|listagg|group_concat|bool_and|bool_or|any_value"
    r")\s*\(",
)


def first_aggregate_call(expr: str) -> Optional[str]:
    """Return the name of the first aggregate function ``expr`` calls, or
    ``None`` when it calls none.

    A ``measures[].expr`` is the PRE-aggregation input — the declared
    ``agg`` is applied to it — so an aggregate call inside it means the
    contract double-aggregates (``{agg: sum, expr: SUM(amount)}`` →
    ``SUM(SUM(amount))``). A ``dimensions[].expr`` lands in the GROUP BY,
    where an aggregate is equally invalid. Both are rejected by
    ``cli/contract_validation.ContractValidator._validate_semantics``.
    """
    match = _ANY_AGGREGATE_CALL_RE.search(expr or "")
    return match.group(1).lower() if match is not None else None


def parse_aggregate_expression(expr: str) -> Optional[Tuple[str, str]]:
    """Split a single-aggregate SQL expression into (agg, inner expr).

    Returns ``None`` when ``expr`` is not exactly one aggregate call
    (complex expressions like ``SUM(a) / COUNT(b)`` belong in derived /
    ratio metrics, not measures). ``COUNT(DISTINCT x)`` maps to
    ``("count_distinct", "x")``; ``COUNT(*)`` maps to ``("count", "1")``
    — the dbt convention for a row count, and valid SQL either way.
    """
    match = _AGGREGATE_CALL_RE.match(expr or "")
    if match is None:
        return None
    func = match.group(1).lower()
    inner = match.group(2).strip()
    if not _parens_balanced(inner):
        return None
    if func == "count":
        distinct = _DISTINCT_PREFIX_RE.match(inner)
        if distinct is not None:
            return "count_distinct", distinct.group(1).strip()
        if inner == "*":
            return "count", "1"
        return "count", inner
    return func, inner


def infer_measure_agg(expr: str) -> str:
    """Best-effort agg classification for an aggregate expression.

    Falls back to ``sum`` for anything unrecognized — the historical
    default, kept so complex expressions degrade the same way they
    always have."""
    parsed = parse_aggregate_expression(expr)
    return parsed[0] if parsed is not None else "sum"


def measure_from_aggregate_expression(
    name: str,
    expr: str,
    *,
    description: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a ``measures[]`` entry from an aggregate expression.

    Single aggregate calls are split into ``agg`` + inner ``expr`` so
    consumers apply the aggregation exactly once. Expressions that are
    not a single aggregate keep the legacy verbatim shape (``agg: sum``
    + full expr) — still wrong for consumers, but that class needs
    derived/ratio metric emission, not a measure, and silently mangling
    it here would hide the modeling gap.
    """
    parsed = parse_aggregate_expression(expr)
    if parsed is not None:
        agg, inner = parsed
        measure: Dict[str, Any] = {"name": name, "agg": agg, "expr": inner}
    else:
        measure = {"name": name, "agg": "sum", "expr": expr}
    if description:
        measure["description"] = description
    return measure


def validate_semantics_block(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """Validate-time gate for ``exposes[].semantics`` (anti-no-op, mirrors
    ``output_ports.vector.validate_vector_binding``). Returns
    ``(errors, warnings)``.

    Catches the DOUBLE-AGGREGATION shape. A ``measures[]`` entry declares
    its aggregation in ``agg`` and its PRE-aggregation input in ``expr``,
    so an ``expr`` that is itself an aggregate call double-wraps:
    ``{agg: sum, expr: SUM(TOTAL_PRICE)}`` compiles to
    ``SUM(SUM(TOTAL_PRICE))`` on the governed MCP ``query`` path and
    exports the same double wrap through the dbt MetricFlow bridge —
    invalid SQL on every engine. ``dimensions[].expr`` has the same
    problem: it lands in the GROUP BY.

    The forge emitters stopped producing that shape (see
    :func:`measure_from_aggregate_expression`), but nothing caught it in
    a HAND-AUTHORED or third-party contract: ``fluid validate`` reported
    "✅ Valid" with zero warnings and ``fluid policy-check --strict``
    scored 100/100, and the only feedback was an opaque engine error on
    the first query. Hard errors, because the shape cannot produce a
    working query on any engine.

    Also WARNS on a NAME COLLISION between a dimension and a metric or
    measure in the same expose. Every mainstream semantic layer treats
    those as one namespace and rejects the duplicate at model-build time
    (dbt MetricFlow registers entities / dimensions / measures / metrics
    in a single global namespace; Cube requires ``name`` to be unique
    among all dimensions, measures and segments —
    https://cube.dev/docs/dimensions/). Snowflake Semantic Views tolerate
    it and then emit two output columns with the same name, which the
    docs tell you to fix by renaming through a table alias
    (https://docs.snowflake.com/en/user-guide/views-semantic/querying).
    Our governed ``query`` path does that rename automatically where it
    can, and rejects the request where it can't — either way the contract
    is ambiguous and the author should know. A WARNING, not an error:
    contracts carrying the collision still answer queries correctly, so
    failing them outright would break working models.

    WARNS too on the dbt MetricFlow name clashes the export drops a dimension
    for or ``dbt parse`` rejects (:func:`_shared_name_warnings`,
    :func:`_element_type_warnings`).

    Checks the references of ``relationships`` (schema 0.7.7,
    RFC-semantics-tier1 §4) that a JSON Schema cannot: ``to`` is an expose
    of this contract, ``fromColumns`` and ``toColumns`` have the same length
    (they pair up by position, as Apache Ossie's ``from_columns`` and
    ``to_columns`` do), and every column is one its own expose's
    ``contract.schema`` declares. Errors: a consumer that follows the
    relationship, a join or a generator writing keys, would read columns
    that do not exist. That the arrays are not empty is the schema's rule
    (``minItems: 1``). It WARNS when a one-column relationship has no
    matching entity pair, because the dbt MetricFlow export joins by entity
    name and would not follow the relationship: entity/relationship drift.

    And the validity window of a type II slowly changing dimension (§5),
    with the rules dbt-semantic-interfaces' ``SemanticModelValidityWindowRule``
    applies: exactly two time dimensions carry ``typeParams.validityParams``,
    one ``isStart`` and the other ``isEnd``, and the model declares one
    ``natural`` entity, the key whose versions the window separates. Errors:
    without them no consumer can tell which version applies at a time.

    Checks the versioned members of 0.7.7 (RFC-versioned-relationships §2.4): an
    ``openEnd`` literal and a ``chain`` on the ``isEnd`` dimension only, ``openEnd`` of
    the end column's type, ``chain: dayBefore`` on date columns; an entity ``lifecycle``
    on the natural entity of a model with a window, its columns declared and typed
    alike; a relationship's ``asOf`` a declared date or time column of the window's
    type, toward a target with a window, joined on its natural key. Errors.
    """
    errors: List[str] = []
    warnings: List[str] = []
    exposes = contract.get("exposes")
    if not isinstance(exposes, list):
        return errors, warnings
    for position, expose in enumerate(exposes):
        if not isinstance(expose, Mapping):
            continue
        semantics = expose.get("semantics")
        if not isinstance(semantics, Mapping):
            continue
        expose_id = str(expose.get("exposeId") or expose.get("id") or "?")
        for entry in _as_list(semantics.get("measures")):
            if not isinstance(entry, Mapping):
                continue
            agg = entry.get("agg")
            expr = entry.get("expr")
            if not agg or not isinstance(expr, str):
                continue
            nested = first_aggregate_call(expr)
            if nested is None:
                continue
            errors.append(
                f"expose '{expose_id}': measure "
                f"'{entry.get('name') or '?'}' declares agg '{agg}' over an expr "
                f"that is itself an aggregate ({expr!r}). Consumers apply 'agg' "
                f"to 'expr', so this compiles to "
                f"{str(agg).upper()}({nested.upper()}(...)) — invalid SQL on "
                f"every engine. Split them: 'expr: SUM(amount)' + 'agg: sum' "
                f"becomes 'expr: amount' + 'agg: sum'; "
                f"'expr: COUNT(DISTINCT id)' becomes 'expr: id' + "
                f"'agg: count_distinct'."
            )
        for entry in _as_list(semantics.get("dimensions")):
            if not isinstance(entry, Mapping):
                continue
            expr = entry.get("expr")
            if not isinstance(expr, str):
                continue
            nested = first_aggregate_call(expr)
            if nested is None:
                continue
            errors.append(
                f"expose '{expose_id}': dimension "
                f"'{entry.get('name') or '?'}' has an aggregate expr ({expr!r}). "
                f"Dimensions land in the GROUP BY, where {nested.upper()}(...) "
                f"is invalid on every engine. Model it as a measure, or group "
                f"by the underlying column."
            )
        warnings.extend(_name_collision_warnings(semantics, expose_id))
        warnings.extend(_shared_name_warnings(semantics, _expose_path(expose, position)))
        errors.extend(_validity_window_errors(semantics, _expose_path(expose, position)))
        errors.extend(_versioned_window_errors(expose, semantics, _expose_path(expose, position)))
    warnings.extend(_element_type_warnings(exposes))
    relationship_errors, relationship_warnings = _relationship_findings(exposes)
    errors.extend(relationship_errors)
    errors.extend(_as_of_findings(exposes))
    warnings.extend(relationship_warnings)
    return errors, warnings


#: The entity types that can hold a relationship's target key. dbt MetricFlow joins
#: an entity to a primary or unique entity of the same name
#: (https://docs.getdbt.com/docs/build/join-logic), and to the natural entity of a
#: model with a validity window.
_TARGET_KEY_ENTITY_TYPES = frozenset({"primary", "unique", "natural"})


def _exported_entity_types(semantics: Any) -> FrozenSet[str]:
    """The entity types the dbt MetricFlow export keeps for a model.

    Beside a validity window it keeps the natural entity and foreign ones; otherwise every
    type but natural (``engines/dbt/semantic_models._entity_fits_window``, after the
    dbt-semantic-interfaces window rules), so the drift check counts only what dbt will see.
    """
    if isinstance(semantics, Mapping) and validity_window(semantics) is not None:
        return frozenset({"natural", "foreign"})
    return frozenset({"primary", "unique", "foreign"})


def metricflow_name(raw: Any) -> str:
    """A contract name as the dbt MetricFlow element name the bridge writes for it.

    MetricFlow element names are word-character identifiers that don't start with a
    digit: everything else collapses to ``_``. Two contract names that map to one
    MetricFlow name are one element there, and the bridge keeps the first.
    """
    name = _METRICFLOW_NAME_RE.sub("_", str(raw).strip()).strip("_")
    if name and name[0].isdigit():
        name = f"_{name}"
    return name


def _as_list(value: Any) -> List[Any]:
    """``value`` when it is a list, else ``[]``: these checks run on contracts the schema refused."""
    return value if isinstance(value, list) else []


def _expose_path(expose: Mapping[str, Any], position: int) -> str:
    """``exposes[<exposeId>]``, or the position: the prefix ``fluid validate`` points at."""
    expose_id = expose.get("exposeId")
    return f"exposes[{expose_id if isinstance(expose_id, str) and expose_id else position}]"


def _schema_columns(expose: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The ``contract.schema`` entries of ``expose`` that name a column, in order."""
    contract = expose.get("contract")
    schema = contract.get("schema") if isinstance(contract, Mapping) else None
    if not isinstance(schema, list):
        return []
    return [c for c in schema if isinstance(c, Mapping) and isinstance(c.get("name"), str)]


def declared_columns(expose: Mapping[str, Any]) -> List[str]:
    """The column names ``expose``'s ``contract.schema`` declares, in order."""
    return [column["name"] for column in _schema_columns(expose)]


def _column_list(value: Any) -> List[str]:
    """A ``fromColumns`` / ``toColumns`` value as a list, or ``[]`` when the schema refuses it."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return []
    return list(value)


def _column_errors(
    where: str, columns: Sequence[str], expose_path: str, declared: Sequence[str]
) -> List[str]:
    """One error per column of ``columns`` that ``declared`` (its expose's schema) lacks."""
    if not declared:
        named = ", ".join(repr(column) for column in columns)
        return [
            f"{where}: {expose_path} declares no contract.schema columns, so {named} "
            f"cannot be checked. Declare the expose's columns."
        ]
    known = set(declared)
    folded = {column.casefold(): column for column in declared}
    errors: List[str] = []
    for column in columns:
        if column in known:
            continue
        near = folded.get(column.casefold())
        hint = f" (did you mean {echoed(near)}?)" if near else ""
        errors.append(
            f"{where}: {echoed(column)} is not a column of {expose_path}{hint}. "
            f"Name a column its contract.schema declares."
        )
    return errors


def entity_column(entity: Mapping[str, Any]) -> Optional[str]:
    """The column an entity keys on: its ``expr``, else its name (the schema's default)."""
    value = entity.get("expr") or entity.get("name")
    return value if isinstance(value, str) else None


def _entity_names(
    expose: Mapping[str, Any], column: str, types: Optional[FrozenSet[str]] = None
) -> Set[str]:
    """Case-folded names of the entities of ``expose`` keyed on ``column`` (of ``types``)."""
    semantics = expose.get("semantics")
    entities = semantics.get("entities") if isinstance(semantics, Mapping) else None
    names: Set[str] = set()
    for entity in entities if isinstance(entities, list) else []:
        if not isinstance(entity, Mapping) or not isinstance(entity.get("name"), str):
            continue
        if types is not None and str(entity.get("type") or "").lower() not in types:
            continue
        if entity_column(entity) == column:
            names.add(entity["name"].casefold())
    return names


def _exposes_by_id(exposes: Sequence[Any]) -> Dict[str, Tuple[Mapping[str, Any], str]]:
    """Each expose by its ``exposeId`` (the first of a name), with its path."""
    named = [
        (expose["exposeId"], (expose, _expose_path(expose, position)))
        for position, expose in enumerate(exposes)
        if isinstance(expose, Mapping) and isinstance(expose.get("exposeId"), str)
    ]
    return dict(reversed(named))


def _relationships_of(
    exposes: Sequence[Any],
) -> Iterator[Tuple[Mapping[str, Any], str, int, Mapping[str, Any]]]:
    """``(expose, path, index, relationship)`` for each relationship entry of each expose."""
    for position, expose in enumerate(exposes):
        semantics = expose.get("semantics") if isinstance(expose, Mapping) else None
        relationships = semantics.get("relationships") if isinstance(semantics, Mapping) else None
        if not isinstance(expose, Mapping) or not isinstance(relationships, list):
            continue
        for index, relationship in enumerate(relationships):
            if isinstance(relationship, Mapping):
                yield expose, _expose_path(expose, position), index, relationship


def _as_of_findings(exposes: Sequence[Any]) -> List[str]:
    """The errors of every relationship's ``asOf`` (RFC-versioned-relationships §2.4), in a
    pass of their own over the relationships."""
    by_id = _exposes_by_id(exposes)
    errors: List[str] = []
    for expose, path, index, relationship in _relationships_of(exposes):
        if "asOf" not in relationship:
            continue
        to = relationship.get("to")
        target = by_id.get(to) if isinstance(to, str) else None
        where = f"{path}.semantics.relationships[{index}]"
        errors.extend(
            _as_of_errors(where, relationship, expose, path, target[0] if target else None)
        )
    return errors


def _min_children_errors(where: str, relationship: Mapping[str, Any]) -> List[str]:
    """``minChildren`` is a count, and a one-to-one relationship takes at most one."""
    if "minChildren" not in relationship:
        return []
    value = relationship["minChildren"]
    whole = isinstance(value, int) or (isinstance(value, float) and value.is_integer())
    if isinstance(value, bool) or not whole or value < 0:
        return [
            f"{where}.minChildren: {echoed(value)} is not a count. Write a whole number of 0 "
            "or more."
        ]
    if relationship.get("cardinality") == "one_to_one" and value > 1:
        return [
            f"{where}.minChildren: {value} is more than one, but a one-to-one relationship "
            f"links each target row to at most one row. Write 0 or 1, or make the "
            f"relationship many_to_one."
        ]
    return []


def _relationship_findings(exposes: Sequence[Any]) -> Tuple[List[str], List[str]]:
    """Referential errors and entity-drift warnings for every ``semantics.relationships``."""
    errors: List[str] = []
    warnings: List[str] = []
    by_id = _exposes_by_id(exposes)
    for position, expose in enumerate(exposes):
        if not isinstance(expose, Mapping):
            continue
        semantics = expose.get("semantics")
        relationships = semantics.get("relationships") if isinstance(semantics, Mapping) else None
        if not isinstance(relationships, list):
            continue
        path = _expose_path(expose, position)
        first_with_name: Dict[str, int] = {}
        for index, relationship in enumerate(relationships):
            if not isinstance(relationship, Mapping):
                continue
            where = f"{path}.semantics.relationships[{index}]"
            name = relationship.get("name")
            if isinstance(name, str):
                if name in first_with_name:
                    errors.append(
                        f"{where}: the name {echoed(name)} is relationships[{first_with_name[name]}]'s "
                        f"too. A relationship is referred to by its name, so the names in one "
                        f"expose must differ."
                    )
                else:
                    first_with_name[name] = index
            found: List[str] = []
            target_id = relationship.get("to")
            target = by_id.get(target_id) if isinstance(target_id, str) else None
            if isinstance(target_id, str) and target is None:
                found.append(
                    f"{where}.to: {echoed(target_id)} is not an exposeId of this contract "
                    f"({_listed_names(sorted(by_id)) or 'none'}). A relationship joins two exposes "
                    f"of one contract."
                )
            from_columns = _column_list(relationship.get("fromColumns"))
            to_columns = _column_list(relationship.get("toColumns"))
            if from_columns and to_columns and len(from_columns) != len(to_columns):
                found.append(
                    f"{where}: fromColumns has {len(from_columns)} columns and toColumns "
                    f"{len(to_columns)}. They pair up by position, so they must be the same "
                    f"length."
                )
            if from_columns:
                found.extend(
                    _column_errors(
                        f"{where}.fromColumns", from_columns, path, declared_columns(expose)
                    )
                )
            if to_columns and target is not None:
                target_expose, target_path = target
                found.extend(
                    _column_errors(
                        f"{where}.toColumns",
                        to_columns,
                        target_path,
                        declared_columns(target_expose),
                    )
                )
            errors.extend(found)
            # A wrong count says nothing about the keys, so the drift check still runs.
            errors.extend(_min_children_errors(where, relationship))
            if found or target is None or len(from_columns) != 1 or len(to_columns) != 1:
                continue
            target_expose, target_path = target
            if target_expose is expose:
                # A self-join: one model cannot hold two entities of one name, so
                # MetricFlow has no entity pair to declare. Nothing to drift from.
                continue
            from_names = _entity_names(expose, from_columns[0], _exported_entity_types(semantics))
            target_types = (
                _exported_entity_types(target_expose.get("semantics")) & _TARGET_KEY_ENTITY_TYPES
            )
            target_names = _entity_names(target_expose, to_columns[0], target_types)
            if from_names & target_names:
                continue
            warnings.append(
                f"{where}: no entity pair matches this relationship, and the dbt MetricFlow "
                f"export joins by entity name, so it will not follow the relationship. Declare "
                f"an entity with expr {echoed(from_columns[0])} on {path} (type foreign) and one of "
                f"the same name with expr {echoed(to_columns[0])} on {target_path} (type "
                f"{' or '.join(sorted(target_types))})."
            )
    return errors, warnings


def _validity_params(dimension: Any) -> Optional[Mapping[str, Any]]:
    """A dimension's ``typeParams.validityParams``, or ``None``."""
    if not isinstance(dimension, Mapping):
        return None
    type_params = dimension.get("typeParams")
    validity = type_params.get("validityParams") if isinstance(type_params, Mapping) else None
    return validity if isinstance(validity, Mapping) else None


def declares_validity_params(semantics: Mapping[str, Any]) -> bool:
    """True when any dimension of ``semantics`` carries ``typeParams.validityParams``."""
    return any(_validity_params(d) is not None for d in _as_list(semantics.get("dimensions")))


def validity_window(semantics: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    """``(start dimension, end dimension, natural entity)`` of the model's validity window.

    ``None`` when the model declares none, and when its window breaks a rule
    :func:`validate_semantics_block` reports: a consumer acts on a well-formed
    window only, so the dbt bridge and the validator share one definition of it.
    """
    if not declares_validity_params(semantics) or _validity_window_errors(semantics, ""):
        return None
    start = end = None
    for dimension in _as_list(semantics.get("dimensions")):
        validity = _validity_params(dimension)
        if validity is None:
            continue
        if validity.get("isStart") is True:
            start = str(dimension.get("name"))
        elif validity.get("isEnd") is True:
            end = str(dimension.get("name"))
    natural = next(
        str(entity.get("name"))
        for entity in _as_list(semantics.get("entities"))
        if isinstance(entity, Mapping) and str(entity.get("type") or "").lower() == "natural"
    )
    if start is None or end is None:
        return None
    return start, end, natural


#: How a closed version's end meets the same entity's next start (``validityParams.chain``):
#: ``nextStart`` (an end equals the next start, as dbt snapshots write it; a version is valid on
#: ``[start, end)``), ``dayBefore`` (an end is the day before, as Kimball's type 2 writes it) and
#: ``none`` (versions may leave gaps); under the last two a version is valid on ``[start, end]``.
WINDOW_CHAINS = ("nextStart", "dayBefore", "none")


@dataclass(frozen=True)
class VersionWindow:
    """A well-formed validity window and the conventions its model declares
    (RFC-versioned-relationships §1).

    ``start`` and ``end`` name the bounding dimensions and ``start_column`` and ``end_column``
    the columns they read (a dimension's ``expr``, else its name, as for an entity); ``entity``
    names the natural entity and ``key`` its column. ``open_end`` is the literal an open
    version's end holds, ``None`` for NULL; ``chain`` is one of :data:`WINDOW_CHAINS`. The
    ``lifecycle`` members are ``None`` when not declared: ``activation`` a column, ``end_marker``
    and ``current_flag`` a ``(column, value)`` pair. ``transitions`` holds each allowed move a
    lifecycle lists as ``(column, from, to)``, in its order, the levels in NFC; empty when none is
    listed. A consumer checks that each column is one the expose declares: the validator reports
    one that is not.
    """

    start: str
    end: str
    entity: str
    start_column: str
    end_column: str
    key: str
    open_end: Optional[str] = None
    chain: str = "nextStart"
    activation: Optional[str] = None
    end_marker: Optional[Tuple[str, Any]] = None
    current_flag: Optional[Tuple[str, Any]] = None
    transitions: Tuple[Tuple[str, str, str], ...] = ()

    @property
    def closed(self) -> bool:
        """Whether a closed version is valid on its end too: ``[start, end]``, not ``[start, end)``."""
        return self.chain != "nextStart"


def _column_value(raw: Any) -> Optional[Tuple[str, Any]]:
    """A ``$defs.columnValue`` as ``(column, value)``, or ``None`` when it is not one."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("column"), str) or not raw["column"]:
        return None
    value = raw.get("value")
    if value is None or not isinstance(value, (str, int, float, bool)):
        return None
    return raw["column"], value


def _allowed_moves(raw: Any) -> Tuple[Tuple[str, str, str], ...]:
    """A lifecycle's ``transitions`` as ``(column, from, to)``: each entry whose three members are
    text, the levels in NFC as the validator reads them; any other entry is left out."""
    moves: List[Tuple[str, str, str]] = []
    for entry in raw if isinstance(raw, list) else ():
        if not isinstance(entry, Mapping):
            continue
        column, before, after = entry.get("column"), entry.get("from"), entry.get("to")
        if (
            isinstance(column, str)
            and column
            and isinstance(before, str)
            and isinstance(after, str)
        ):
            moves.append((column, nfc(before), nfc(after)))
    return tuple(moves)


def version_window(semantics: Mapping[str, Any]) -> Optional[VersionWindow]:
    """The model's validity window with its conventions, or ``None``.

    ``None`` where :func:`validity_window` gives none (no window, or one that breaks a rule
    :func:`validate_semantics_block` reports). A member the schema refuses reads as undeclared:
    a ``chain`` outside :data:`WINDOW_CHAINS` as ``nextStart``, an ``openEnd`` that is not a
    string as NULL, and so 0.7.7's meaning holds, ``openEnd: null`` and ``chain: nextStart``.
    """
    bounds = validity_window(semantics)
    if bounds is None:
        return None
    start, end, natural = bounds
    dimensions = {
        str(d.get("name")): d
        for d in _as_list(semantics.get("dimensions"))
        if isinstance(d, Mapping)
    }
    entity = next(
        e
        for e in _as_list(semantics.get("entities"))
        if isinstance(e, Mapping) and str(e.get("type") or "").lower() == "natural"
    )
    start_column = entity_column(dimensions[start])
    end_column = entity_column(dimensions[end])
    key = entity_column(entity)
    if start_column is None or end_column is None or key is None:
        return None
    validity = _validity_params(dimensions[end]) or {}
    open_end = validity.get("openEnd")
    chain = validity.get("chain")
    lifecycle = entity.get("lifecycle")
    lifecycle = lifecycle if isinstance(lifecycle, Mapping) else {}
    activation = lifecycle.get("activation")
    return VersionWindow(
        start=start,
        end=end,
        entity=natural,
        start_column=start_column,
        end_column=end_column,
        key=key,
        open_end=open_end if isinstance(open_end, str) else None,
        chain=chain if chain in WINDOW_CHAINS else "nextStart",
        activation=activation if isinstance(activation, str) and activation else None,
        end_marker=_column_value(lifecycle.get("endMarker")),
        current_flag=_column_value(lifecycle.get("currentFlag")),
        transitions=_allowed_moves(lifecycle.get("transitions")),
    )


def _bound_flags(validity: Mapping[str, Any]) -> str:
    """Which ends of the window a ``validityParams`` marks, for a message."""
    flags = [key for key in ("isStart", "isEnd") if validity.get(key) is True]
    return " and ".join(flags) if flags else "neither isStart nor isEnd"


def _validity_window_errors(semantics: Mapping[str, Any], expose_path: str) -> List[str]:
    """The validity window rules (dbt-semantic-interfaces ``SemanticModelValidityWindowRule``)."""
    errors: List[str] = []
    bounds: List[Tuple[str, Mapping[str, Any]]] = []
    for index, dimension in enumerate(_as_list(semantics.get("dimensions"))):
        validity = _validity_params(dimension)
        if validity is None:
            continue
        name = str(dimension.get("name") or index)
        bounds.append((name, validity))
        if str(dimension.get("type") or "").lower() != "time":
            errors.append(
                f"{expose_path}.semantics.dimensions[{index}].typeParams.validityParams: "
                f"dimension {name!r} is {dimension.get('type')!r}, but a validity window is "
                f"bounded by times. Make it type: time, or remove validityParams."
            )
    if not bounds:
        return errors
    names = [
        metricflow_name(element["name"])
        for kind in ("entities", "dimensions")
        for element in _as_list(semantics.get(kind))
        if isinstance(element, Mapping) and element.get("name")
    ]
    for name, _ in bounds:
        if names.count(metricflow_name(name)) > 1:
            errors.append(
                f"{expose_path}.semantics: the validity window bound {name!r} shares its name "
                f"with another entity or dimension of the model. They share one namespace in "
                f"dbt MetricFlow, so the window would lose that bound: rename one of them."
            )
    starts = [name for name, validity in bounds if validity.get("isStart") is True]
    ends = [name for name, validity in bounds if validity.get("isEnd") is True]
    both = [n for n, v in bounds if v.get("isStart") is True and v.get("isEnd") is True]
    if len(bounds) != 2 or len(starts) != 1 or len(ends) != 1 or both:
        found = ", ".join(f"{name} ({_bound_flags(validity)})" for name, validity in bounds)
        errors.append(
            f"{expose_path}.semantics: a validity window is exactly two time dimensions, one "
            f"with validityParams.isStart and the other with validityParams.isEnd; this model "
            f"has {found}."
        )
    naturals = [
        str(entity.get("name"))
        for entity in _as_list(semantics.get("entities"))
        if isinstance(entity, Mapping) and str(entity.get("type") or "").lower() == "natural"
    ]
    window = ", ".join(name for name, _ in bounds)
    if not naturals:
        errors.append(
            f"{expose_path}.semantics: {window} declare a validity window, but the model "
            f"declares no natural entity. The window separates the versions of one natural "
            f"key: declare it, e.g. {{name: customer, type: natural, expr: customer_id}}."
        )
    elif len(naturals) > 1:
        errors.append(
            f"{expose_path}.semantics: a validity window separates the versions of one natural "
            f"key, but the model declares {len(naturals)} natural entities "
            f"({', '.join(naturals)}). Keep one."
        )
    return errors


_TEMPORAL_KINDS = ("date", "timestamp", "timestamptz")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d")


def _type_kind(declared: Any) -> Optional[str]:
    """The FLUID SQL/1 kind of a declared column type, or ``None`` (imported late: ``--help``)."""
    from fluid_build.fluid_sql import column_type

    parsed = column_type(declared)
    return parsed.type.kind if parsed is not None else None


def _column_kinds(expose: Mapping[str, Any]) -> Dict[str, Optional[str]]:
    """Declared column name -> the kind of its declared type (``None`` when it has none)."""
    return {c["name"]: _type_kind(c.get("type")) for c in _schema_columns(expose)}


def _window_type(window: VersionWindow, kinds: Mapping[str, Optional[str]]) -> Optional[str]:
    """The kind both window columns share, when it is a date or a time; else ``None``."""
    start = kinds.get(window.start_column)
    return start if start in _TEMPORAL_KINDS and start == kinds.get(window.end_column) else None


def _is_date(value: Any) -> bool:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_timestamp(value: Any, with_zone: bool) -> bool:
    if not isinstance(value, str) or not _DATE_TIME_RE.match(value):
        return False
    try:
        parsed = datetime.datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith("Z") else value
        )
    except ValueError:
        return False
    return (parsed.tzinfo is not None) == with_zone


_KIND_EXPECTS = {
    "string": "a string",
    "number": "a number",
    "bool": "true or false",
    "date": "a YYYY-MM-DD date",
    "timestamp": "an ISO date-time without an offset (2024-01-31T23:59:59)",
    "timestamptz": "an ISO date-time with an offset or Z (2024-01-31T23:59:59Z)",
}


def _value_fits(kind: str, value: Any) -> bool:
    """Whether the literal ``value`` is one a column of ``kind`` can hold."""
    if kind == "string":
        return isinstance(value, str)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "date":
        return _is_date(value)
    return _is_timestamp(value, kind == "timestamptz")


def _literal_error(where: str, column: str, kind: Optional[str], value: Any) -> Optional[str]:
    """The error for a literal that its ``column`` of ``kind`` cannot hold, or ``None``."""
    if kind is None or _value_fits(kind, value):
        return None
    return (
        f"{where}: {value!r} is not a {kind} literal, the type of {column!r}. "
        f"Write {_KIND_EXPECTS[kind]}."
    )


def _member_path(path: str, index: int, member: str) -> str:
    """The pointer to ``member`` of dimension ``index``'s ``validityParams``."""
    return f"{path}.semantics.dimensions[{index}].typeParams.validityParams.{member}"


def _window_member_errors(semantics: Mapping[str, Any], path: str) -> List[str]:
    """``openEnd`` and ``chain`` sit on the ``isEnd`` dimension only (RFC-versioned-relationships)."""
    errors: List[str] = []
    for index, dimension in enumerate(_as_list(semantics.get("dimensions"))):
        validity = _validity_params(dimension)
        if validity is None or validity.get("isEnd") is True:
            continue
        for member in ("openEnd", "chain"):
            if member in validity:
                errors.append(
                    f"{_member_path(path, index, member)}: "
                    f"{member} describes how a version ends, so it belongs on the isEnd "
                    f"dimension. Move it there, or remove it."
                )
    return errors


def _end_validity(semantics: Mapping[str, Any], window: VersionWindow) -> Tuple[int, Any]:
    """``(index, validityParams)`` of the window's ``isEnd`` dimension."""
    for index, dimension in enumerate(_as_list(semantics.get("dimensions"))):
        if isinstance(dimension, Mapping) and str(dimension.get("name")) == window.end:
            return index, _validity_params(dimension) or {}
    return -1, {}


def _open_end_errors(
    semantics: Mapping[str, Any],
    window: VersionWindow,
    kinds: Mapping[str, Optional[str]],
    path: str,
) -> List[str]:
    """The ``openEnd`` literal must be one the end column can hold."""
    index, validity = _end_validity(semantics, window)
    literal = validity.get("openEnd")
    if not isinstance(literal, str):
        return []
    where = _member_path(path, index, "openEnd")
    kind = kinds.get(window.end_column)
    if kind not in _TEMPORAL_KINDS:
        return [
            f"{where}: {literal!r} has no column type to match: the end column "
            f"{window.end_column!r} is not a declared date or timestamp column of the expose. "
            f"Declare it with one of those types, or remove openEnd."
        ]
    error = _literal_error(where, window.end_column, kind, literal)
    return [error] if error else []


def _chain_errors(
    semantics: Mapping[str, Any], window: VersionWindow, wtype: Optional[str], path: str
) -> List[str]:
    """``chain: dayBefore`` takes DATE window columns only."""
    if window.chain != "dayBefore" or wtype == "date":
        return []
    index, _ = _end_validity(semantics, window)
    found = f"are {wtype}" if wtype else "are not both declared columns of one date type"
    return [
        f"{_member_path(path, index, 'chain')}: dayBefore "
        f"ends a version the day before the next starts, which takes date columns, but "
        f"{window.start_column!r} and {window.end_column!r} {found}. Use chain: nextStart "
        f"or none, or declare the columns as date."
    ]


def _lifecycle_value_errors(
    where: str, raw: Any, kinds: Mapping[str, Optional[str]], path: str, declared: Sequence[str]
) -> List[str]:
    """A ``{column, value}`` member of a lifecycle: a declared column, a value it can hold."""
    if not isinstance(raw, Mapping):
        return []
    column = raw.get("column")
    if not isinstance(column, str):
        return []
    errors = _column_errors(f"{where}.column", [column], path, declared)
    if errors or "value" not in raw:
        return errors
    error = _literal_error(f"{where}.value", column, kinds.get(column), raw["value"])
    return [error] if error else []


def _lifecycle_errors(
    where: str,
    lifecycle: Mapping[str, Any],
    expose: Mapping[str, Any],
    window: Optional[VersionWindow],
    path: str,
) -> List[str]:
    """The columns of one entity's ``lifecycle`` are declared and typed like the window."""
    kinds = _column_kinds(expose)
    declared = declared_columns(expose)
    errors: List[str] = []
    activation = lifecycle.get("activation")
    if isinstance(activation, str):
        found = _column_errors(f"{where}.activation", [activation], path, declared)
        errors.extend(found)
        wtype = _window_type(window, kinds) if window is not None else None
        kind = kinds.get(activation)
        if not found and wtype is not None and kind != wtype:
            errors.append(
                f"{where}.activation: {activation!r} is {kind or 'untyped'}, but the window's "
                f"columns are {wtype}. Name a {wtype} column: an activation meets the window "
                f"on one type."
            )
    for member in ("endMarker", "currentFlag"):
        errors.extend(
            _lifecycle_value_errors(
                f"{where}.{member}", lifecycle.get(member), kinds, path, declared
            )
        )
    errors.extend(_transition_errors(where, lifecycle, expose, path))
    return errors


#: The most characters of a value a message echoes.
_MOST_ECHOED = 80
#: One character of ``repr`` text: an escape whole, or one plain character.
_REPR_TOKEN = re.compile(r"\\(?:x[0-9a-f]{2}|u[0-9a-f]{4}|U[0-9a-f]{8}|.)|.", re.DOTALL)


def echoed(value: Any) -> str:
    """``value`` as a message shows it: escaped, and cut after a few dozen characters.

    A contract is input, so a value it holds can be as long as the file. A message names
    the value only to say which one is wrong; the rest of it adds nothing.
    """
    text = repr(value)
    if len(text) <= _MOST_ECHOED:
        return text
    # Cut between whole escapes, so no lone backslash is left.
    end = 0
    for token in _REPR_TOKEN.finditer(text):
        if token.end() > _MOST_ECHOED:
            break
        end = token.end()
    return f"{text[:end]}... ({len(text)} characters)"


def _listed_names(names: Sequence[str], limit: int = 10) -> str:
    """The first *limit* names, each as written when short and printable, else escaped and cut."""
    shown = ", ".join(
        name if name.isprintable() and len(name) <= _MOST_ECHOED else echoed(name)
        for name in names[:limit]
    )
    rest = len(names) - limit
    return f"{shown} and {rest} more" if rest > 0 else shown


def _shown_levels(levels: Sequence[str], limit: int = 10) -> str:
    """The first *limit* levels of an enum, each escaped, and how many more there are."""
    shown = ", ".join(echoed(level) for level in levels[:limit])
    rest = len(levels) - limit
    return f"{shown} and {rest} more" if rest > 0 else shown


class _TransitionScope:
    """What the transitions of one lifecycle are checked against, each enum read once."""

    def __init__(self, lifecycle: Mapping[str, Any], expose: Mapping[str, Any], path: str):
        self.path = path
        self.declared = declared_columns(expose)
        self.columns: Dict[str, Mapping[str, Any]] = {}
        for entry in _schema_columns(expose):
            self.columns.setdefault(entry["name"], entry)
        self.marked: Dict[str, str] = {}
        for member in ("endMarker", "currentFlag"):
            pair = _column_value(lifecycle.get(member))
            if pair is not None:
                self.marked.setdefault(pair[0], member)
        self._levels: Dict[str, Tuple[List[str], FrozenSet[str]]] = {}
        self.first_with_move: Dict[Tuple[str, str, str], int] = {}

    def levels(self, column: str) -> Tuple[List[str], FrozenSet[str]]:
        """The values of *column*'s enum, in order and as a set."""
        from fluid_build.data_rules._model import enum_values

        if column not in self._levels:
            listed = list(enum_values(self.columns[column]))
            self._levels[column] = (listed, frozenset(listed))
        return self._levels[column]


def _transition_column_errors(at: str, column: str, scope: _TransitionScope) -> List[str]:
    """The column of a transition is declared, is no marker's, and declares an enum."""
    found = _column_errors(f"{at}.column", [column], scope.path, scope.declared)
    if found:
        return found
    if column in scope.marked:
        return [
            f"{at}.column: {echoed(column)} is the column {scope.marked[column]} names, which holds its "
            f"value on one version alone, so a move rule for it contradicts the marker. "
            f"Remove the transition, or name another column."
        ]
    if not scope.levels(column)[0]:
        return [
            f"{at}.column: {echoed(column)} declares no enum, so the levels of a transition "
            f"cannot be checked. Declare the column's enum in its validationRules."
        ]
    return []


def _transition_ends(
    at: str, transition: Mapping[str, Any], column: str, scope: _TransitionScope
) -> Tuple[List[str], List[str]]:
    """The levels of a transition that are values of the column's enum, and an error per other."""
    levels, known = scope.levels(column)
    ends: List[str] = []
    errors: List[str] = []
    for member in ("from", "to"):
        if member not in transition:
            continue
        level = transition[member]
        if isinstance(level, str) and nfc(level) in known:
            ends.append(nfc(level))
        else:
            errors.append(
                f"{at}.{member}: {echoed(level)} is not a value of the enum of {echoed(column)} "
                f"({_shown_levels(levels)}). Name one of its values."
            )
    return ends, errors


def _transition_move_errors(
    at: str, index: int, column: str, ends: List[str], scope: _TransitionScope
) -> List[str]:
    """A move changes the value, and each move is listed once."""
    if ends[0] == ends[1]:
        return [
            f"{at}: from and to are both {echoed(ends[0])}, and staying at its value is "
            f"always allowed. List only the moves that change the value."
        ]
    key = (column, ends[0], ends[1])
    first = scope.first_with_move.setdefault(key, index)
    if first == index:
        return []
    return [
        f"{at}: the move {echoed(ends[0])} to {echoed(ends[1])} of {echoed(column)} is "
        f"transitions[{first}]'s too. List each move once."
    ]


def _transition_errors(
    where: str, lifecycle: Mapping[str, Any], expose: Mapping[str, Any], path: str
) -> List[str]:
    """The ``transitions`` of a lifecycle: declared enum columns, levels they list, real moves."""
    transitions = lifecycle.get("transitions")
    if not isinstance(transitions, list):
        return []
    scope = _TransitionScope(lifecycle, expose, path)
    errors: List[str] = []
    for index, transition in enumerate(transitions):
        column = transition.get("column") if isinstance(transition, Mapping) else None
        if not isinstance(column, str):
            continue
        at = f"{where}.transitions[{index}]"
        found = _transition_column_errors(at, column, scope)
        if not found:
            ends, found = _transition_ends(at, transition, column, scope)
            if len(ends) == 2:
                found.extend(_transition_move_errors(at, index, column, ends, scope))
        errors.extend(found)
    return errors


def _entity_lifecycle_errors(
    expose: Mapping[str, Any], semantics: Mapping[str, Any], path: str
) -> List[str]:
    """``lifecycle`` belongs on the natural entity of a model that declares a validity window."""
    errors: List[str] = []
    declares = declares_validity_params(semantics)
    window = version_window(semantics)
    for index, entity in enumerate(_as_list(semantics.get("entities"))):
        if not isinstance(entity, Mapping) or "lifecycle" not in entity:
            continue
        where = f"{path}.semantics.entities[{index}].lifecycle"
        if str(entity.get("type") or "").lower() != "natural":
            errors.append(
                f"{where}: the entity is {entity.get('type')!r}, but a life cycle describes the "
                f"versions of a natural key. Make it type: natural, or remove lifecycle."
            )
        if not declares:
            errors.append(
                f"{where}: the model declares no validityParams, so there are no versions for "
                f"a life cycle to describe. Declare the validity window, or remove lifecycle."
            )
        lifecycle = entity["lifecycle"]
        if isinstance(lifecycle, Mapping):
            errors.extend(_lifecycle_errors(where, lifecycle, expose, window, path))
    return errors


def _versioned_window_errors(
    expose: Mapping[str, Any], semantics: Mapping[str, Any], path: str
) -> List[str]:
    """The checks of the 0.7.7 members ``openEnd``, ``chain`` and ``lifecycle`` (§2.4)."""
    errors = _window_member_errors(semantics, path)
    window = version_window(semantics)
    if window is not None:
        kinds = _column_kinds(expose)
        errors.extend(_open_end_errors(semantics, window, kinds, path))
        errors.extend(_chain_errors(semantics, window, _window_type(window, kinds), path))
    errors.extend(_entity_lifecycle_errors(expose, semantics, path))
    return errors


def nfc(value: Any) -> Any:
    """``value`` NFC-normalized when it is a string: the contract's own texts (names,
    enum values, placeholders) are compared in NFC, as FLUID SQL/1 texts are (RFC 2.3)."""
    return unicodedata.normalize("NFC", value) if isinstance(value, str) else value


def _as_of_target_errors(
    where: str, to_columns: Sequence[str], target: Mapping[str, Any]
) -> Tuple[List[str], Optional[VersionWindow]]:
    """``asOf`` needs a target with a validity window, joined on that window's natural key."""
    semantics = target.get("semantics")
    semantics = semantics if isinstance(semantics, Mapping) else {}
    if not declares_validity_params(semantics):
        return [
            f"{where}: the target expose declares no validity window, so there is no version "
            f"to pick. Declare validityParams on its time dimensions, or remove asOf."
        ], None
    window = version_window(semantics)
    if window is not None and [nfc(c) for c in to_columns] != [nfc(window.key)]:
        return [
            f"{where}: toColumns must be exactly [{window.key!r}], the column of the natural "
            f"entity {window.entity!r}, since asOf picks one version of one natural key."
        ], window
    return [], window


def _as_of_column_errors(
    where: str,
    as_of: str,
    expose: Mapping[str, Any],
    path: str,
    target_type: Optional[str],
    has_window: bool,
) -> List[str]:
    """The ``asOf`` column is a declared date or time of the same type as the target's window."""
    declared = declared_columns(expose)
    errors = _column_errors(where, [as_of], path, declared)
    if errors:
        return errors
    kind = _column_kinds(expose).get(as_of)
    if kind not in _TEMPORAL_KINDS:
        return [
            f"{where}: {as_of!r} is {kind or 'untyped'}, but asOf names the date or time to "
            f"pick the version at. Name a date, timestamp or timestamptz column."
        ]
    if has_window and kind != target_type:
        meets = (
            f"the target's window columns are {target_type}"
            if target_type
            else (
                "the target's window columns are not both declared columns of one date or time type"
            )
        )
        return [
            f"{where}: {as_of!r} is {kind}, but {meets}. A date never meets a timestamp: "
            f"name a column of the window's type."
        ]
    return []


def _as_of_errors(
    where: str,
    relationship: Mapping[str, Any],
    expose: Mapping[str, Any],
    path: str,
    target: Optional[Mapping[str, Any]],
) -> List[str]:
    """The checks of a relationship's ``asOf`` (RFC-versioned-relationships §2.4)."""
    as_of = relationship.get("asOf")
    if not isinstance(as_of, str):
        return []
    errors: List[str] = []
    window = None
    if target is not None:
        errors, window = _as_of_target_errors(
            f"{where}.asOf", _column_list(relationship.get("toColumns")), target
        )
    target_type = (
        _window_type(window, _column_kinds(target)) if window is not None and target else None
    )
    errors.extend(
        _as_of_column_errors(f"{where}.asOf", as_of, expose, path, target_type, window is not None)
    )
    return errors


def _semantic_names(semantics: Mapping[str, Any], kind: str) -> Dict[str, str]:
    """Case-folded name → as-authored name for one semantics collection.

    Case-folded because the collision that matters is the one an ENGINE
    sees: unquoted identifiers fold, so ``Order_Status`` and
    ``order_status`` are the same output column name.
    """
    found: Dict[str, str] = {}
    for entry in _as_list(semantics.get(kind)):
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        if isinstance(name, str) and name:
            found.setdefault(name.casefold(), name)
    return found


def _name_collision_warnings(semantics: Mapping[str, Any], expose_id: str) -> List[str]:
    """Warn when a metric or measure shares a dimension's name.

    A ``query`` that selects the metric/measure AND groups by the
    identically-named dimension would project two columns with one name;
    the drivers key rows with ``dict(zip(columns, values))``, so one of
    the two values would be silently dropped. ``compile_semantic_query``
    now renames or rejects instead — this warning names the underlying
    modelling problem at validate time rather than leaving it to be
    discovered on the first query.
    """
    messages: List[str] = []
    dimensions = _semantic_names(semantics, "dimensions")
    if not dimensions:
        return messages
    measures = _semantic_names(semantics, "measures")
    metric_measure: Dict[str, Any] = {}
    for entry in _as_list(semantics.get("metrics")):
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str):
            metric_measure.setdefault(str(entry["name"]).casefold(), entry.get("measure"))
    for folded, metric_name in _semantic_names(semantics, "metrics").items():
        if folded not in dimensions:
            continue
        measure_ref = metric_measure.get(folded)
        fallback_taken = isinstance(measure_ref, str) and measure_ref.casefold() in dimensions
        messages.append(
            f"expose '{expose_id}': metric '{metric_name}' has the same name as "
            f"dimension '{dimensions[folded]}'. Metric, measure and dimension "
            f"names share one namespace (dbt MetricFlow, Cube), so a query for "
            f"this metric grouped by that dimension would project two columns "
            f"with one name. The governed query path "
            + (
                f"REJECTS that request — measure '{measure_ref}' collides too, so "
                f"there is no distinct name left to fall back to."
                if fallback_taken
                else f"falls back to the measure name ('{measure_ref}') for the "
                f"aggregate column."
            )
            + " Rename one of them."
        )
    for folded, measure_name in measures.items():
        if folded not in dimensions:
            continue
        messages.append(
            f"expose '{expose_id}': measure '{measure_name}' has the same name as "
            f"dimension '{dimensions[folded]}'. Metric, measure and dimension "
            f"names share one namespace (dbt MetricFlow, Cube); a query for this "
            f"measure grouped by that dimension is rejected because both columns "
            f"would be projected under one name and one value would be silently "
            f"dropped from every row. Rename one of them."
        )
    return messages


#: The collections the dbt export writes into one MetricFlow namespace per semantic model, in
#: the order it fills it: of two elements with one name, the first wins and the other is dropped
#: (``engines/dbt/semantic_models``: ``_build_entities``, then ``_build_dimensions``).
_NAMESPACE_COLLECTIONS = (("entities", "entity"), ("dimensions", "dimension"))

#: The entity types the dbt export knows (``engines/dbt/semantic_models._build_entities``).
_EXPORT_ENTITY_TYPES = frozenset({"primary", "unique", "foreign", "natural"})


class _Element(NamedTuple):
    """An entity or dimension of one model, where the contract declares it."""

    kind: str
    collection: str
    index: int
    entry: Mapping[str, Any]

    @property
    def name(self) -> str:
        return str(self.entry["name"])


def _is_exported(kind: str, entry: Any, exported_types: FrozenSet[str]) -> bool:
    """True when the dbt export writes ``entry``, a named entity or dimension.

    It reads an entity of no type, or of a type it does not know, as ``foreign``.
    """
    if not isinstance(entry, Mapping) or not entry.get("name"):
        return False
    if kind != "entity":
        return True
    entity_type = str(entry.get("type") or "foreign").strip().lower()
    return (entity_type if entity_type in _EXPORT_ENTITY_TYPES else "foreign") in exported_types


def _exported_elements(
    semantics: Mapping[str, Any],
) -> Tuple[Dict[str, _Element], List[Tuple[str, _Element, _Element]]]:
    """The entities and dimensions of a model as the dbt export writes them.

    Returns ``(kept, dropped)``: ``kept`` maps each MetricFlow name to the element that holds
    it, and ``dropped`` lists ``(name, element, holder)`` for each element whose name an
    earlier one holds. An entity of a type the export leaves out (natural without a validity
    window; primary or unique beside one) holds no name.
    """
    exported_types = _exported_entity_types(semantics)
    kept: Dict[str, _Element] = {}
    dropped: List[Tuple[str, _Element, _Element]] = []
    for collection, kind in _NAMESPACE_COLLECTIONS:
        for index, entry in enumerate(_as_list(semantics.get(collection))):
            if not _is_exported(kind, entry, exported_types):
                continue
            name = metricflow_name(entry["name"])
            if not name:
                continue
            element = _Element(kind, collection, index, entry)
            if name in kept:
                dropped.append((name, element, kept[name]))
            else:
                kept[name] = element
    return kept, dropped


def _shared_name_warnings(semantics: Mapping[str, Any], expose_path: str) -> List[str]:
    """Warn for each dimension the dbt export drops because an entity or dimension has its name.

    MetricFlow holds one element per name in a semantic model (dbt-semantic-interfaces'
    ``UniqueAndValidNameRule`` and ``ElementConsistencyRule``), so the export keeps the first and
    drops the other without a word. A clash with a validity window bound is already an error
    (:func:`_validity_window_errors`). Two entities of one name are not reported: the one-expose
    shape of ``fluid forge data-model`` writes a foreign entity per relationship, named after its
    target, so two relationships to one target repeat a name.
    """
    _, dropped = _exported_elements(semantics)
    messages: List[str] = []
    for name, element, holder in dropped:
        if (
            element.kind == "entity"
            or _validity_params(element.entry) is not None
            or _validity_params(holder.entry) is not None
        ):
            continue
        messages.append(
            f"{expose_path}.semantics.{element.collection}[{element.index}]: {element.kind} "
            f"{element.name!r} and {holder.kind} {holder.name!r} are one dbt MetricFlow name, "
            f"{name!r}. Entities and dimensions share one namespace in a semantic model, so the "
            f"dbt export keeps {holder.kind} {holder.name!r} and drops this {element.kind}. "
            f"Rename one of them."
        )
    return messages


def _modelled_exposes(exposes: Sequence[Any]) -> List[Tuple[str, Mapping[str, Any]]]:
    """``(path, semantics)`` of each expose the dbt export writes a semantic model for.

    As in the export, an expose with no semantics has none, and the first expose of each model
    name (its exposeId as a MetricFlow name) has the model.
    """
    found: List[Tuple[str, Mapping[str, Any]]] = []
    models: Set[str] = set()
    for position, expose in enumerate(exposes):
        semantics = expose.get("semantics") if isinstance(expose, Mapping) else None
        if not isinstance(semantics, Mapping) or not semantics:
            continue
        model = metricflow_name(expose.get("exposeId") or expose.get("id") or "")
        if model and model not in models:
            models.add(model)
            found.append((_expose_path(expose, position), semantics))
    return found


def _element_type_warnings(exposes: Sequence[Any]) -> List[str]:
    """Warn when one MetricFlow name is a dimension of one expose and an entity of another.

    dbt gives a name one element type across the semantic models of a project
    (dbt-semantic-interfaces' ``ElementConsistencyRule``), and checks it whenever the project
    declares a metric: ``dbt parse`` then rejects the export. Entities of one name in several
    models are how MetricFlow joins them, so only the mix of types warns. Each model counts
    the elements the export keeps (:func:`_exported_elements`) in the models it writes
    (:func:`_modelled_exposes`).
    """
    dimensions: Dict[str, List[Tuple[str, _Element]]] = {}
    entities: Dict[str, List[str]] = {}
    for path, semantics in _modelled_exposes(exposes):
        kept, _ = _exported_elements(semantics)
        for name, element in kept.items():
            if element.kind == "entity":
                entities.setdefault(name, []).append(path)
            else:
                dimensions.setdefault(name, []).append((path, element))
    messages: List[str] = []
    for name, held in dimensions.items():
        if name not in entities:
            continue
        path, element = held[0]
        messages.append(
            f"{path}.semantics.dimensions[{element.index}]: the dbt MetricFlow name {name!r} is "
            f"a dimension of {', '.join(where for where, _ in held)} and an entity of "
            f"{', '.join(entities[name])}. dbt MetricFlow gives a name one element type across "
            f"the semantic models of a project, so `dbt parse` rejects the export whenever the "
            f"project declares a metric. Rename one of them."
        )
    return messages


#: The first schema version with ``semantics.relationships`` and
#: ``dimensions[].typeParams.validityParams`` (opened as the 0.7.7 preview).
RELATIONSHIPS_VERSION = "0.7.7"


def _version_key(version: Any) -> Tuple[int, ...]:
    """``"0.7.6"`` as ``(0, 7, 6)``; ``()`` for a value that is not a dotted version."""
    parts = str(version or "").split(".")
    return tuple(int(part) for part in parts) if all(p.isdigit() for p in parts) else ()


def carries_relationship_keys(contract: Mapping[str, Any]) -> bool:
    """True when an expose of ``contract`` declares a relationship or a validity window bound."""
    for expose in contract.get("exposes") or []:
        semantics = expose.get("semantics") if isinstance(expose, Mapping) else None
        if not isinstance(semantics, Mapping):
            continue
        if semantics.get("relationships") or declares_validity_params(semantics):
            return True
    return False


def version_for_relationship_keys(contract: Mapping[str, Any]) -> Optional[str]:
    """The ``fluidVersion`` a generated ``contract`` needs for its relationships and validity
    params, when its own predates them; ``None`` when it carries neither or already has it.

    For a producer (the dbt importer, the data-model emitter) that writes the newest stable
    version and only sometimes one of these fields: the contract moves to the version that
    holds them only when it uses them, so every other contract keeps its version and digest.
    """
    if not carries_relationship_keys(contract):
        return None
    if _version_key(contract.get("fluidVersion")) >= _version_key(RELATIONSHIPS_VERSION):
        return None
    return RELATIONSHIPS_VERSION


def simple_metric(name: str, measure: str, *, description: Optional[str] = None) -> Dict[str, Any]:
    metric: Dict[str, Any] = {"name": name, "type": "simple", "measure": measure}
    if description:
        metric["description"] = description
    return metric


def normalized_time_type_params(grain: Optional[str]) -> Optional[Dict[str, str]]:
    """``typeParams`` for a time dimension, or ``None`` when the grain
    doesn't normalize — emitters must omit rather than write an
    enum-invalid contract."""
    canonical = _time_grains.normalize_time_grain(grain)
    if canonical is None:
        return None
    return {"timeGranularity": canonical}


#: ``measures[].agg`` (the schema's enum) → the SQL aggregate it compiles to. Shared by the
#: consumers that render a measure as SQL (the MCP query compiler and the Databricks metric
#: view), so one contract aggregates the same way on every path. ``count_distinct`` renders
#: ``COUNT(DISTINCT …)`` and ``percentile`` the ordered-set ``PERCENTILE_CONT`` (see
#: :func:`aggregate_call`).
AGGREGATE_FUNCTIONS: Dict[str, str] = {
    "sum": "SUM",
    "avg": "AVG",
    "count": "COUNT",
    "count_distinct": "COUNT",
    "min": "MIN",
    "max": "MAX",
    "median": "MEDIAN",
    "percentile": "PERCENTILE_CONT",
}

#: ``aggParams.percentile`` when an ``agg: percentile`` measure gives none: 0.5, the median.
#: The dbt MetricFlow bridge keeps its own copy, pinned equal by tests, so every consumer
#: answers the same number for one contract.
DEFAULT_PERCENTILE = 0.5


def percentile_params(measure_name: str, measure: Mapping[str, Any]) -> Tuple[float, bool]:
    """``(percentile, use_discrete)`` from ``measure.aggParams``; :class:`ValueError` if bad.

    The percentile is interpolated into SQL as a literal (an aggregate's argument must be a
    constant), so this check is the safety boundary: a real number in [0, 1], never a bool.
    """
    params = measure.get("aggParams") or {}
    if not isinstance(params, Mapping):
        raise ValueError(f"Measure {measure_name!r} has non-object aggParams")
    raw = params.get("percentile", DEFAULT_PERCENTILE)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0 <= float(raw) <= 1:
        raise ValueError(
            f"Measure {measure_name!r} has invalid aggParams.percentile "
            f"{raw!r}; expected a number in [0, 1]"
        )
    return float(raw), bool(params.get("useDiscretePercentile"))


def aggregate_call(measure_name: str, measure: Mapping[str, Any], expr: str) -> str:
    """``AGG(expr)`` for one ``measures[]`` entry; :class:`ValueError` on an unknown ``agg``.

    ``expr`` is the caller's: already validated, and rewritten where its target needs it.
    ``count_distinct`` is ``COUNT(DISTINCT expr)``; ``percentile`` is the ANSI ordered-set
    ``PERCENTILE_CONT(p) WITHIN GROUP (ORDER BY expr)`` (``p`` from ``aggParams.percentile``,
    default :data:`DEFAULT_PERCENTILE`; ``useDiscretePercentile`` selects ``PERCENTILE_DISC``).
    A target without that aggregate refuses ``percentile`` before calling this.
    """
    agg = measure.get("agg")
    if not isinstance(agg, str) or agg not in AGGREGATE_FUNCTIONS:
        raise ValueError(
            f"Measure {measure_name!r} has unsupported agg "
            f"{agg!r}; supported: {sorted(AGGREGATE_FUNCTIONS)}"
        )
    if agg == "count_distinct":
        return f"COUNT(DISTINCT {expr})"
    if agg == "percentile":
        percentile, use_discrete = percentile_params(measure_name, measure)
        fn = "PERCENTILE_DISC" if use_discrete else "PERCENTILE_CONT"
        return f"{fn}({percentile:g}) WITHIN GROUP (ORDER BY {expr})"
    return f"{AGGREGATE_FUNCTIONS[agg]}({expr})"


def parens_balanced(expr: str) -> bool:
    """Every ``(`` closes in order and none closes early: a contract expression is spliced
    into a larger statement, and an unbalanced one would escape its place in it."""
    return _parens_balanced(expr)


def default_agg_time_dimension(dimensions: List[Mapping[str, Any]]) -> Optional[str]:
    """The model-level default aggregation time dimension: the first
    declared time dimension. Populating it (instead of leaving the
    schema field write-never) lets consumers skip their fallback
    heuristics and makes the choice visible in the contract."""
    for dimension in dimensions:
        if dimension.get("type") == "time" and dimension.get("name"):
            return str(dimension["name"])
    return None


def _parens_balanced(expr: str) -> bool:
    depth = 0
    for ch in expr:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0
