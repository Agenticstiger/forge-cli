# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Profile one expose: read its columns, form the metrics, check them, write the document.

The order is fixed, and nothing is written until every step has passed:

1. :func:`plan_expose` reads the contract: the expose, and the domain each of its
   columns is read in (``category``, ``number`` or ``timestamp``). A column whose
   FLUID type has no domain is left out and named, never guessed at.
2. :func:`fluid_build.profiler.sources.read_columns` reads every record of the
   table, once.
3. The statistic registry reads each value and forms each of the seven
   OpenLineage column metrics (``count`` ... ``quantiles``), through the one seam
   in :mod:`fluid_build.profiler._stats`. For a number column it also forms
   ``mean/1``, the statistic the fidelity check compares a ``mean`` property
   with, over the values placed on the document's grid (``fractionalBits``).
   With a bundle (:mod:`fluid_build.profiler.bundle`) it forms, besides, each
   statistic the Simulation's fidelity block declares (a histogram, a support, a
   quantile, a grouped mean), from the same one read of the table.
4. :mod:`fluid_build.profiler.disclosure` decides what each metric, mean and support
   may publish, group by group, and the registry's ``check_edge_counts`` (FLUX ADR
   0012) what the histograms and quantiles of one column may publish together.
5. :mod:`fluid_build.profiler.document` writes the canonical document, the
   registry reads it back, and its digest is taken.

The domains follow flux-engine's FLUID type table (``flux_engine/seam/contract.py``):
the types FLUX refuses (binary floats, a bare time, an interval, geospatial
values, sketches) and those with no profile domain (nested values, bytes) are
not profiled. A boolean (``boolean``, ``bool``, ``bit``) is read in the ``category``
domain, as the levels ``false`` and ``true``, which is how flux-stats reads one.
"""

from __future__ import annotations

import bisect
import re
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date
from fractions import Fraction
from functools import partial
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from fluid_build.policy._common import iter_exposes
from fluid_build.profiler import (
    _duck_declared,
    _duck_measure,
    _duck_related,
    calendars,
    confidentiality,
    dates,
    defaults,
    disclosure,
    distorted,
    document,
    facts,
    grouped,
    history,
    holding,
    perturbed,
    query_rates,
    ranks,
    references,
    sources,
)
from fluid_build.profiler import review as review_file
from fluid_build.profiler._stats import (
    WITHHELD_ROUNDING,
    BlockRefused,
    DeclaredBlock,
    DeclaredStatistic,
    EdgeDecision,
    EdgeStatistic,
    Grouping,
    MeasuredGroup,
    MeasuredStatistic,
    MeasureRefused,
    MetricDefinition,
    ReadRefused,
    Request,
    RequestColumn,
    RequestTable,
    StatisticDefinition,
    StatisticsBackend,
    quantile_bin_shown,
)
from fluid_build.profiler.bundle import BundleBlock
from fluid_build.profiler.document import DEFAULT_FRACTIONAL_BITS
from fluid_build.profiler.query_rates import QueryResult

__all__ = [
    "DEFAULT_QUANTILE_LEVELS",
    "ColumnPlan",
    "ExposePlan",
    "FactResult",
    "CHILDREN_EDGES",
    "ExposeSource",
    "ProfileError",
    "ProfileResult",
    "QueryResult",
    "Relationship",
    "RelationshipResult",
    "TableResult",
    "column_domain",
    "expose_ids",
    "plan_expose",
    "profile_expose",
    "profile_exposes",
    "resolve_expose_id",
]

CATEGORY, NUMBER, TIMESTAMP = "category", "number", "timestamp"

_CATEGORY_TYPES = (
    frozenset(
        "string text varchar varchar2 nvarchar char nchar character clob enum uuid "
        "uniqueidentifier guid".split()
    )
    | defaults.BOOLEAN_TYPES
)
_NUMBER_TYPES = frozenset(
    "int integer int2 int4 int8 int16 int32 int64 tinyint smallint mediumint bigint long "
    "longint serial bigserial year decimal dec numeric number bignumeric money".split()
)
_INTEGER_TYPES = frozenset(
    "int integer int2 int4 int8 int16 int32 int64 tinyint smallint mediumint bigint long "
    "longint serial bigserial".split()
)
_SCALED_TYPES = frozenset("decimal dec numeric number".split())
_TIMESTAMP_TYPES = frozenset(
    "date timestamp timestamptz timestamp_tz timestamp_ntz timestamp_ltz timestampntz "
    "datetime datetime2 smalldatetime".split()
) | {"timestamp with time zone", "timestamp without time zone"}

_BINARY_FLOAT = "binary floating point has no exact reading (KERNEL-SPEC §2.1)"
_NESTED = "a nested value has no profile domain"
_NOT_PROFILED: Mapping[str, str] = {
    **{name: _BINARY_FLOAT for name in "float float4 float8 float32 float64 double real".split()},
    "double precision": _BINARY_FLOAT,
    "time": "a bare time of day has no profile domain",
    "interval": "a duration has no profile domain",
    **{
        name: _NESTED
        for name in "json jsonb super variant object array struct map record row".split()
    },
    **{
        name: "bytes have no profile domain"
        for name in "binary varbinary bytes blob bytea raw".split()
    },
    **{
        name: "a geospatial value has no profile domain"
        for name in "geography geometry geom point".split()
    },
    "hll": "a sketch has no profile domain",
}

#: The quantile levels ``quantiles`` is measured at.
DEFAULT_QUANTILE_LEVELS: Tuple[Fraction, ...] = (Fraction(1, 4), Fraction(1, 2), Fraction(3, 4))

#: The metrics published, by their OpenLineage name, in this order. A metric the
#: registry adds that is not named here is not published: nothing leaves before a
#: disclosure rule for it is written.
_METRICS = ("count", "nullCount", "distinctCount", "sum", "min", "max", "quantiles")
#: Counts of records: checked as cells, and read over every row of the table.
_RECORD_COUNTS = frozenset({"count", "nullCount"})

#: The fidelity statistics published, each with the domains it is formed for. As
#: with :data:`_METRICS`, a statistic not named here is not published. ``mean/1``
#: is formed ungrouped, over a number column only: there it publishes where the
#: column's ``count`` and ``sum`` do, and what it adds, the values' residues below
#: the grid, passes the sum checks (:func:`disclosure.check_mean`). Over a
#: timestamp it would publish a sum that no metric publishes. The rest
#: are formed only from a Simulation's fidelity block, which names the column each
#: one reads. A histogram's bin edges, a quantile's level and a ``groupBy`` are
#: shapes only that block holds, while a ``support`` needs the column and nothing
#: more. A correlation is not answered at all (its moments need the exact record
#: count, which the output checks round).
_STATISTICS: Tuple[Tuple[str, FrozenSet[str]], ...] = (("mean/1", frozenset({NUMBER})),)


class ProfileError(Exception):
    """A profile that cannot be formed. ``event`` is a stable code, ``context`` its details."""

    def __init__(self, event: str, message: str, context: Optional[Dict[str, str]] = None):
        super().__init__(message)
        self.event = event
        self.context = dict(context or {})


@dataclass
class StageTimings:
    """Seconds each stage took, per table, for ``fluid profile --timings``.

    Nothing here depends on a record's value: a duration follows the row count, so a
    private release never fills one (the command refuses the pair). ``measure`` leaves out
    the time a ``check`` inside it took, so the two never count a second twice.
    """

    read: Dict[str, float] = field(default_factory=dict)
    measure: Dict[str, float] = field(default_factory=dict)
    check: Dict[str, float] = field(default_factory=dict)
    write: float = 0.0
    total: float = 0.0

    def add(self, stage: str, expose_id: str, seconds: float) -> None:
        held = getattr(self, stage)
        held[expose_id] = held.get(expose_id, 0.0) + seconds

    def spread(self, stage: str, expose_ids: Sequence[str], seconds: float) -> None:
        """Share *seconds* of work that spans several tables equally among them."""
        for expose_id in expose_ids:
            self.add(stage, expose_id, seconds / len(expose_ids))

    @contextmanager
    def stage(self, stage: str, expose_id: str) -> Iterator[None]:
        """Time the block as *stage* of a table; a ``measure`` block drops the checks in it."""
        checked = self.check.get(expose_id, 0.0)
        started = time.perf_counter()
        try:
            yield
        finally:
            took = time.perf_counter() - started
            if stage == "measure":
                took -= self.check.get(expose_id, 0.0) - checked
            self.add(stage, expose_id, max(took, 0.0))


def _timed(timings: Optional[StageTimings], stage: str, expose_id: str) -> Any:
    """The timing block of a stage, or one that does nothing when nothing is timed."""
    return nullcontext() if timings is None else timings.stage(stage, expose_id)


@contextmanager
def _shared(
    timings: Optional[StageTimings],
    stage: str,
    tables: Optional[Callable[[], Sequence[str]]] = None,
) -> Iterator[None]:
    """Time work that spans tables: spread over the tables *tables* names once the block ends.

    *tables* is a callable because the block can decide them; with none, the block is the
    document's write. Nothing is timed without *timings*, and nothing is added if the block
    raises.
    """
    if timings is None:
        yield
        return
    started = time.perf_counter()
    yield
    took = time.perf_counter() - started
    if tables is None:
        timings.write += took
    else:
        timings.spread(stage, tables(), took)


@dataclass(frozen=True)
class ColumnPlan:
    name: str
    domain: str
    #: The contract types the column ``date``: a ``YYYY-MM-DD`` text in it is that day.
    date: bool = False
    #: A date or timestamp's ``(floor, ceiling)`` in milliseconds since the epoch, from the
    #: contract's range rules: ``None`` for a bound it does not declare. ``None`` as a whole
    #: when the contract states a range this does not read, and the ends are then not rounded.
    extreme_bounds: Optional[Tuple[Optional[int], Optional[int]]] = None
    #: The contract types the column as a whole number: an integer type, or a decimal of scale 0.
    whole: bool = False


@dataclass(frozen=True)
class ExposePlan:
    expose_id: str
    columns: Tuple[ColumnPlan, ...]
    #: Columns left out, each with the reason.
    skipped: Tuple[Tuple[str, str], ...] = ()
    #: The columns the contract's privacy block withholds, each with the reason; kept when a
    #: request narrows the plan, so an ask over one names why it is withheld.
    withheld: Tuple[Tuple[str, str], ...] = ()


#: A fidelity statistic as the report names it: column, definition, groupBy and shape
#: (a quantile's level or a histogram's bins, which tell two of one column apart).
NamedStatistic = Tuple[str, str, Optional[str], Optional[str]]
#: One with some groups withheld: also the number of groups published, and of groups.
PartlyNamedStatistic = Tuple[str, str, Optional[str], Optional[str], int, int]


@dataclass(frozen=True)
class ExposeSource:
    """One expose a profile reads, and where its records live (``--source``, ``--table``, and
    the ``--offsets`` of a Kafka topic)."""

    expose_id: str
    source: str
    table: Optional[str] = None
    offsets: Optional[str] = None


_PendingPerturbation = perturbed.Pending


@dataclass(frozen=True)
class _Perturbing:
    """How a profile treats cell perturbation: released or not, and the opt-in prepared for it.

    The default releases it, preparing the opt-in itself. A profile read only to be compared
    releases none (``enabled`` off), and a release that reads its records twice is handed what
    was prepared before the first read, so that both passes read the same columns.
    """

    enabled: bool = True
    prepared: Optional[Dict[str, perturbed.ExposeOptIn]] = None


@dataclass(frozen=True)
class _Hidden:
    """The columns a table is read for beyond what it publishes: its contributors and grouping.

    *released* is the part of *prepared* the profile releases: empty for a profile that releases
    no perturbation (:class:`_Perturbing`).
    """

    keys: Mapping[str, Tuple[str, ...]]
    prepared: Mapping[str, perturbed.ExposeOptIn]
    released: Mapping[str, perturbed.ExposeOptIn]

    def reads(self, names: Sequence[str], expose_id: str) -> List[str]:
        """The columns read only for the contributors and the named grouping, in that order."""
        found = self.prepared.get(expose_id)
        wanted = [*self.keys.get(expose_id, ()), *(() if found is None else found.group_by)]
        return [name for name in dict.fromkeys(wanted) if name not in names]

    def held(
        self, read: sources.SourceColumns, expose_id: str, extra: Sequence[str]
    ) -> sources.SourceColumns:
        """*read* held by the table's contributor key and the grouping its perturbation names."""
        found = self.prepared.get(expose_id)
        grouping = () if found is None else found.group_by
        return _held(read, expose_id, self.keys.get(expose_id, ()), extra, grouping)


@dataclass(frozen=True)
class TableResult:
    """What the profile says about one expose, for the owner's summary."""

    plan: ExposePlan
    #: Each published fidelity statistic (:data:`NamedStatistic`).
    statistics: Tuple[NamedStatistic, ...] = ()
    #: Each fidelity statistic written with every group withheld: a run that checks
    #: it scores it censored.
    withheld_statistics: Tuple[NamedStatistic, ...] = ()
    #: Each fidelity statistic with some groups published and some withheld: a run
    #: that checks it scores only the published groups.
    partly_withheld_statistics: Tuple[PartlyNamedStatistic, ...] = ()
    #: Each declared property the document does not answer, with the reason.
    left_out: Tuple[Tuple[str, str], ...] = ()
    #: Each number, date or timestamp column the contract gives no default statistic,
    #: with why (:mod:`fluid_build.profiler.defaults`).
    uncovered: Tuple[Tuple[str, str], ...] = ()
    #: Each date or timestamp column with no declared range that has no date span, with why:
    #: it keeps the ladder's quantiles (:func:`_date_spans`).
    no_span: Tuple[Tuple[str, str], ...] = ()
    #: Each end of a date or timestamp column published rounded to a calendar unit:
    #: ``(column, "min" or "max", unit)``.
    rounded_extremes: Tuple[Tuple[str, str, str], ...] = ()
    #: Each statistic released with cell perturbation, by pointer, with the relative distance
    #: of its figures from the measured ones (:mod:`fluid_build.profiler.perturbed`).
    perturbed: Tuple[Tuple[str, Fraction], ...] = ()
    #: What the release of an expose that opts in keeps until its table is formed whole.
    pending: Optional[_PendingPerturbation] = field(default=None, repr=False, compare=False)
    #: How many records were read. Never part of the document, and never shown.
    records: int = field(default=0, repr=False, compare=False)


#: The bins a parent's number of children is counted in: 0, 1, 2, 3 to 4, 5 to 9, 10 to 19,
#: and 20 or more. The last bin ends at the largest count a profile holds, 2^53 - 1, so it
#: holds every parent with 20 children or more and no count is cut to fit.
CHILDREN_EDGES: Tuple[int, ...] = (0, 1, 2, 3, 5, 10, 20, disclosure.MAX_COUNT)


@dataclass(frozen=True)
class Relationship:
    """A declared relationship whose two exposes one profile reads: a child's foreign key."""

    child: str
    name: str
    parent: str
    child_columns: Tuple[str, ...]
    parent_columns: Tuple[str, ...]
    #: Answering a request (format 1-2-0): whether its children per parent are published, the
    #: parent columns they are grouped by, and the ``(child column, parent column)`` pairs
    #: whose child histogram is grouped by the parent column through the relationship.
    counted: bool = True
    group_by: Tuple[str, ...] = ()
    linked: Tuple[Tuple[str, str], ...] = ()
    #: The relationship reaches an entity of a table with a validity window: its parents are the
    #: distinct entity keys of the target, one per entity and not one per version
    #: (RFC-versioned-relationships section 2). ``stable`` are the target's columns that every
    #: version of an entity agrees on, which a grouping by a parent column needs.
    entity: bool = False
    stable: FrozenSet[str] = frozenset()


@dataclass(frozen=True)
class RelationshipResult:
    """What the profile says about one relationship's children per parent, for the summary."""

    relationship: Relationship
    #: The cells published, of the histogram's cells; 0 when it is withheld whole.
    published: int
    cells: int
    #: Which bins of the histogram publish their cell (all ``False`` when it is withheld whole).
    shown: Tuple[bool, ...] = ()


@dataclass(frozen=True)
class FactResult:
    """What the profile says about one measured fact, for the summary: never a count."""

    name: str
    #: Whether the share is published (as rounded counts); else the group is withheld whole.
    published: bool
    #: The ``CL_CONF_STATUS`` code of the check that withheld it; ``None`` when published.
    code: Optional[str] = None


@dataclass(frozen=True)
class ProfileResult:
    document: Dict[str, Any]
    canonical: bytes
    digest: str
    #: One result per expose, in the order they were profiled.
    tables: Tuple[TableResult, ...]
    published: int
    #: Withheld values per ``CL_CONF_STATUS`` code of the check that withheld them: a
    #: histogram's or a quantile's withheld groups are written ``C`` whatever the check, and
    #: counted here by the check (:func:`_code`).
    withheld: Mapping[str, int] = field(default_factory=dict)
    #: The histogram cells withheld inside published groups, per code of the check
    #: that withheld them; the document writes each ``C``.
    withheld_cells: Mapping[str, int] = field(default_factory=dict)
    #: The grid the document declares and its on-grid statistics were formed on.
    fractional_bits: int = DEFAULT_FRACTIONAL_BITS
    #: Each relationship counted, children per parent.
    relationships: Tuple[RelationshipResult, ...] = ()
    #: Each declared relationship not counted: the child, the relationship, and why.
    relationships_left_out: Tuple[Tuple[str, str, str], ...] = ()
    #: Answering a request: each listed item the profile does not hold, and why.
    not_measured: Tuple[Tuple[str, str], ...] = ()
    #: Answering a request: each fact measured, published or withheld.
    facts: Tuple[FactResult, ...] = ()
    #: Answering a request: each consumer query measured, and what became of it.
    queries: Tuple[QueryResult, ...] = ()
    #: A distorted profile: how far each figure of a scaled column lies from the measured one, in
    #: memory. It is the owner's, for the review file, and never part of the document.
    distances: Optional[distorted.Distances] = None


def _base_type(type_name: Any) -> str:
    """A FLUID column type in lower case, without its parameters: ``decimal(10,2)`` is ``decimal``."""
    text = re.sub(r"\s+", " ", str(type_name or "").strip().lower())
    return re.sub(r"\s*\(.*\)$", "", text)


def column_domain(type_name: Any) -> Tuple[Optional[str], Optional[str]]:
    """The profile domain a FLUID column type is read in, or ``None`` and the reason."""
    base = _base_type(type_name)
    if base in _CATEGORY_TYPES:
        return CATEGORY, None
    if base in _NUMBER_TYPES:
        return NUMBER, None
    if base in _TIMESTAMP_TYPES:
        return TIMESTAMP, None
    if base in _NOT_PROFILED:
        return None, _NOT_PROFILED[base]
    return None, "the type is not one fluid profile reads"


def _number(digits: str) -> int:
    """The integer *digits* spell, with a run of more than nine digits read as a billion: past
    every bound a caller holds, and never a conversion of a very long string."""
    return int(digits) if len(digits) <= 9 else 10**9


def stated_scale(type_name: Any) -> Optional[int]:
    """The scale a FLUID column type states: 0 for an integer type, the scale of a decimal,
    numeric or number type (``decimal(10,2)`` is 2; ``decimal(10)`` is 0), else ``None``.

    A decimal with no stated scale, ``money`` and every other type state none.
    """
    text = re.sub(r"\s+", "", str(type_name or "").lower())
    base = _base_type(type_name)
    if base in _INTEGER_TYPES:
        return 0
    if base not in _SCALED_TYPES:
        return None
    stated = re.fullmatch(r"[a-z]+\((\d+)(?:,(\d+))?\)", text)
    return None if stated is None else _number(stated.group(2) or "0")


def is_whole_number(type_name: Any) -> bool:
    """Whether a FLUID column type holds whole numbers only: an integer type, or a decimal, numeric
    or number type that states a scale of 0 (``decimal(10)`` and ``decimal(10, 0)``).

    A decimal with no stated scale, ``money`` and a scale above 0 are not: their values may carry
    a fraction.
    """
    return stated_scale(type_name) == 0


#: The largest scale a file's numbers are held at, which is the widest any database holds:
#: 38 for Snowflake, Spark, Databricks and BigQuery, 76 for ClickHouse's Decimal256. A type that
#: states more is refused. The reader's own bound (sources._MOST_DIGITS) stays as a backstop.
_MOST_SCALE = 76


def _precision_of(type_name: Any) -> Optional[int]:
    """The precision a decimal, numeric or number type states, else ``None``."""
    text = re.sub(r"\s+", "", str(type_name or "").lower())
    stated = re.fullmatch(r"[a-z]+\((\d+)(?:,\d+)?\)", text)
    return None if stated is None else _number(stated.group(1))


def _refuse_unholdable_scale(expose_id: str, entry: Mapping[str, Any], scale: int) -> None:
    """Refuse a scale above the precision, or above what a database holds: it is no scale a
    file's numbers are held at, and a read would pad every whole number with that many zeros."""
    precision = _precision_of(entry.get("type"))
    if scale > _MOST_SCALE or (precision is not None and scale > precision):
        limit = _MOST_SCALE if precision is None else min(precision, _MOST_SCALE)
        reason = (
            "whose scale is above its precision"
            if precision is not None and scale > precision
            else f"whose scale is more than a database holds (at most {_MOST_SCALE})"
        )
        raise ProfileError(
            "profile_column_scale_refused",
            f"exposes[{expose_id}] column {entry['name']!r} is typed "
            f"{str(entry.get('type'))[:48]!r}, {reason} (at most {limit} here)",
            {
                "read": "nothing: no record was read",
                "next": "declare a scale no larger than the precision and at most "
                f"{_MOST_SCALE}",
            },
        )


def column_scales(contract: Mapping[str, Any], expose_id: str) -> Dict[str, int]:
    """The scale each column of *expose_id* states, for the columns whose type states one.

    Every declared column is listed, profiled or not: a column read for a fact, a query or a
    history is read at its scale too (:func:`fluid_build.profiler.sources.read_columns`).
    """
    expose = next(
        (item for item in iter_exposes(dict(contract)) if item.get("exposeId") == expose_id), None
    )
    body = expose.get("contract") if expose is not None else None
    schema = body.get("schema") if isinstance(body, Mapping) else None
    scales: Dict[str, int] = {}
    for entry in schema if isinstance(schema, list) else ():
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str):
            scale = stated_scale(entry.get("type"))
            if scale is None:
                continue
            _refuse_unholdable_scale(expose_id, entry, scale)
            scales[entry["name"]] = scale
    return scales


def _check_scales(contract: Mapping[str, Any], exposes: Sequence[Any]) -> None:
    """Refuse a scale no database holds in any of *exposes* before the first one is read."""
    for each in exposes:
        column_scales(contract, each.expose_id)


def expose_ids(contract: Mapping[str, Any]) -> List[str]:
    """The contract's exposeIds, in the order it declares them."""
    return [str(item["exposeId"]) for item in iter_exposes(dict(contract)) if item.get("exposeId")]


def resolve_expose_id(contract: Mapping[str, Any], requested: Optional[str]) -> str:
    """The expose to profile: *requested*, or the contract's only expose."""
    ids = expose_ids(contract)
    if requested:
        if requested in ids:
            return requested
        raise ProfileError(
            "profile_expose_not_found",
            f"the contract has no expose {requested!r}",
            {"exposes": ", ".join(ids) or "(none)", "next": "pass --expose with one of them"},
        )
    if len(ids) == 1:
        return ids[0]
    raise ProfileError(
        "profile_expose_required",
        "the contract has more than one expose" if ids else "the contract has no expose",
        {"exposes": ", ".join(ids) or "(none)", "next": "name one with --expose"},
    )


def plan_expose(contract: Mapping[str, Any], expose_id: str) -> ExposePlan:
    """The columns of *expose_id* that are profiled, and those left out with why."""
    exposes = iter_exposes(dict(contract))
    expose = next((item for item in exposes if item.get("exposeId") == expose_id), None)
    if expose is None:
        raise ProfileError("profile_expose_not_found", f"the contract has no expose {expose_id!r}")
    body = expose.get("contract")
    schema = body.get("schema") if isinstance(body, Mapping) else None
    if not isinstance(schema, list) or not schema:
        raise ProfileError(
            "profile_expose_has_no_schema",
            f"exposes[{expose_id}] declares no contract.schema columns",
            {"next": "declare the expose's columns, then profile it"},
        )
    columns: List[ColumnPlan] = []
    skipped: List[Tuple[str, str]] = []
    seen = set()
    for entry in schema:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str):
            raise ProfileError(
                "profile_expose_has_no_schema",
                f"exposes[{expose_id}].contract.schema holds an entry with no name",
            )
        name = entry["name"]
        if name in seen:
            raise ProfileError(
                "profile_column_declared_twice",
                f"exposes[{expose_id}] declares column {name!r} twice",
            )
        seen.add(name)
        domain, reason = column_domain(entry.get("type"))
        if domain is None:
            skipped.append((name, reason or ""))
        else:
            is_date = _base_type(entry.get("type")) == "date"
            columns.append(
                ColumnPlan(
                    name=name,
                    domain=domain,
                    date=is_date,
                    whole=is_whole_number(entry.get("type")),
                    extreme_bounds=_extreme_bounds(entry, is_date) if domain == TIMESTAMP else None,
                )
            )
    return ExposePlan(expose_id=expose_id, columns=tuple(columns), skipped=tuple(skipped))


_MS_PER_DAY = 86_400_000


def _extreme_bounds(
    entry: Mapping[str, Any], date: bool
) -> Optional[Tuple[Optional[int], Optional[int]]]:
    """The floor and ceiling in milliseconds a rounded end of the column is clipped to.

    From the ``range`` rules, as :func:`defaults.declared_instant_sides` reads them: a strict
    bound is one step inside (a day for a DATE, a millisecond for a timestamp), and a DATE's
    bounds are taken to whole days inside the range. ``None`` when a range rule is not read.
    """
    sides = defaults.declared_instant_sides(entry)
    if sides is None:
        return None
    step = _MS_PER_DAY if date else 1
    low, high = sides
    floor = ceiling = None
    if low is not None:
        floor = low[0] * 1000 + (step if low[1] else 0)
        if date:
            floor = -(-floor // _MS_PER_DAY) * _MS_PER_DAY
    if high is not None:
        ceiling = high[0] * 1000 - (step if high[1] else 0)
        if date:
            ceiling = ceiling // _MS_PER_DAY * _MS_PER_DAY
    return floor, ceiling


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, Mapping) and not value)


def _present_owners(
    read: Sequence[Any], owners: Optional[holding.Owners]
) -> Optional[List[holding.Key]]:
    """The contributors of the records of *read* that hold a value, or ``None`` with no key."""
    if owners is None:
        return None
    if len(owners.keys) != len(read):
        raise AssertionError("each record of a keyed table has one contributor")
    return [key for key, value in zip(owners.keys, read, strict=True) if value is not None]


def _column(
    column: ColumnPlan,
    raw: Union[Sequence[Any], Callable[[], Sequence[Any]]],
    row_count: int,
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
    declares_mean: bool = False,
    withhold: FrozenSet[str] = frozenset(),
    asked: Optional[RequestColumn] = None,
    rounded: Optional[List[Tuple[str, str, str]]] = None,
    drop: FrozenSet[str] = frozenset(),
    owners: Optional[holding.Owners] = None,
    summary: Optional[_duck_measure.ColumnSummary] = None,
) -> Dict[str, Any]:
    """One column of the table: its domain, then its checked metrics and statistics.

    With *summary*, what DuckDB measured of the column where its records are held
    (:mod:`fluid_build.profiler._duck_measure`), the metrics and ``mean/1`` are formed from it
    and *raw* is not read (an end rounded to a calendar unit counts its records in DuckDB too),
    unless DuckDB lacks the shapes ``mean/1`` needs: the column is then formed from *raw* as
    without one. Either way the entry is the same.

    With *owners*, the table's records' contributors, a sum and the ungrouped ``mean/1`` are
    checked by contributor (:mod:`fluid_build.profiler.holding`).

    The metrics *drop* names are not formed at all (a coarse profile's sensitive columns).

    *rounded* collects each end of the column published rounded to a calendar unit, as
    ``(column, "min" or "max", unit)`` (:func:`_check_described`).

    *asked* is the request's entry for the column: only the metrics and the ``mean/1`` it lists.

    *declares_mean* says the fidelity block declares an ungrouped ``mean`` of this
    column: that statistic replaces the fixed ``mean/1``, which is not formed.
    *withhold* names the metrics withheld whatever their value (:func:`_counted_levels`).
    """
    if summary is not None and owners is None:
        summarised = _summarised_column(
            column,
            summary,
            row_count,
            backend,
            rule,
            tally,
            declares_mean,
            withhold,
            asked,
            rounded,
            drop,
        )
        if summarised is not None:
            return summarised
    if callable(raw):
        raw = raw()
    read = [
        backend.read_value(column.domain, value, column=column.name, row_index=index)
        for index, value in enumerate(raw)
    ]
    entry: Dict[str, Any] = {
        "domain": column.domain,
        "metrics": _column_metrics(
            column,
            read,
            row_count,
            backend,
            rule,
            tally,
            withhold,
            None if asked is None else frozenset(asked.metrics),
            rounded,
            drop,
            owners,
        ),
    }
    statistics = (
        []
        if declares_mean or (asked is not None and "mean/1" not in asked.statistics)
        else _column_statistics(column, read, backend, rule, tally, fractional_bits, owners)
    )
    if statistics:
        entry["statistics"] = statistics
    return entry


def _column_metrics(
    column: ColumnPlan,
    read: Sequence[Any],
    row_count: int,
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    withhold: FrozenSet[str] = frozenset(),
    listed: Optional[FrozenSet[str]] = None,
    rounded: Optional[List[Tuple[str, str, str]]] = None,
    drop: FrozenSet[str] = frozenset(),
    owners: Optional[holding.Owners] = None,
) -> Dict[str, Any]:
    """The checked ``metrics`` object of one column, from its values as read.

    With *owners*, a ``sum`` is checked by contributor and names the rule so.

    A request's *listed* metrics are the only ones formed.

    A metric *withhold* names is withheld under ``D`` whatever its value and its own
    check, so its status says nothing about the records either.
    """
    present = [value for value in read if value is not None]
    held_by = _present_owners(read, owners)
    holders = Counter(present)
    counted = disclosure.check_count(len(present), rule)
    available: Dict[str, MetricDefinition] = {
        metric.name: metric for metric in backend.metrics() if column.domain in metric.domains
    }
    metrics: Dict[str, Any] = {}
    for name in _METRICS:
        metric = available.get(name)
        if metric is None or (listed is not None and name not in listed) or name in drop:
            continue
        levels = DEFAULT_QUANTILE_LEVELS if name == "quantiles" else ()
        value = metric.measure(read, levels)
        if name in _RECORD_COUNTS:
            verdict = disclosure.check_count(value, rule)
            if verdict.published:
                verdict = disclosure.check_rounding(value, rule)
            band = disclosure.sample_size(row_count, rule)
            shown = disclosure.round_count(value, rule)
        elif counted.published and _empty(value):
            continue  # no such value: the column holds no non-null record
        else:
            band = disclosure.sample_size(len(present), rule)
            verdict, shown = counted, value
            if counted.published:
                verdict, shown = _check_described(name, value, present, holders, rule, held_by)
                _note_negative_sum(name, column.name, verdict, held_by, owners)
                if name in ("min", "max") and not verdict.published and name not in withhold:
                    verdict, shown = _round_end(
                        column, name, verdict, shown, holders, rule, rounded
                    )
        if name in withhold:
            verdict = disclosure.Verdict(disclosure.SECONDARY, "counts what a histogram withholds")
        entry: Dict[str, Any] = {
            "definition": metric.identifier,
            "status": verdict.status,
            "sampleSize": band,
            "disclosure": _metric_rule_name(name, rule, held_by),
        }
        if verdict.published:
            entry.update(metric.spell(shown))
            tally[disclosure.FREE] += 1
        else:
            tally[verdict.status] += 1
        metrics[name] = entry
    return metrics


def _note_negative_sum(
    name: str,
    column: str,
    verdict: disclosure.Verdict,
    held_by: Optional[Sequence[holding.Key]],
    owners: Optional[holding.Owners],
) -> None:
    """Note a sum a contributor's negative total withholds, for the Not measured list."""
    if name == "sum" and held_by is not None and owners is not None:
        if verdict.reason == holding.NEGATIVE:
            owners.note(f"{column} sum")


def _metric_rule_name(
    name: str, rule: disclosure.DisclosureRule, held_by: Optional[Sequence[holding.Key]]
) -> str:
    """The rule a metric names: a sum checked by contributor says so."""
    return holding.rule_name(rule.name) if name == "sum" and held_by is not None else rule.name


def _check_described(
    name: str,
    value: Any,
    present: Sequence[Any],
    holders: "Counter[Any]",
    rule: disclosure.DisclosureRule,
    owners: Optional[Sequence[holding.Key]] = None,
) -> Tuple[disclosure.Verdict, Any]:
    """Check a metric of the non-null records, once their count has passed.

    *owners* are those records' contributors, when the table declares a key: a sum is then
    checked as one contribution per contributor."""
    if name == "distinctCount":
        return disclosure.check_rounding(value, rule), disclosure.round_count(value, rule)
    if name == "sum":
        if owners is not None:
            return disclosure.check_sum_held(owners, present, rule), value
        return disclosure.check_sum(present, rule), value
    if name in ("min", "max"):
        return disclosure.check_order_statistic(holders[value], rule), value
    if name == "quantiles":
        for found in value.values():
            verdict = disclosure.check_order_statistic(holders[found], rule)
            if not verdict.published:
                # One level's value too few records hold withholds the whole metric:
                # a document cannot say which level was left out (PROFILE-SPEC §4).
                return verdict, value
        return disclosure.PUBLISHED, value
    raise AssertionError(f"no disclosure rule for metric {name!r}")


def _round_end(
    column: ColumnPlan,
    name: str,
    verdict: disclosure.Verdict,
    value: Any,
    holders: "Counter[Any]",
    rule: disclosure.DisclosureRule,
    rounded: Optional[List[Tuple[str, str, str]]],
) -> Tuple[disclosure.Verdict, Any]:
    """A date or timestamp end too few records hold, rounded to the finest unit enough share.

    :func:`disclosure.round_extreme` decides; an end it cannot round keeps its verdict.
    """
    if column.extreme_bounds is None or verdict.status != disclosure.SMALL_COUNT:
        return verdict, value
    floor, ceiling = column.extreme_bounds
    found = disclosure.round_extreme(
        name, holders, rule, date=column.date, floor=floor, ceiling=ceiling
    )
    if found is None:
        return verdict, value
    if rounded is not None:
        rounded.append((column.name, name, found[1]))
    return disclosure.PUBLISHED, found[0]


#: PROFILE-SPEC §3: an ungrouped statistic has one group, keyed by the empty string.
_UNGROUPED = ""


def _column_statistics(
    column: ColumnPlan,
    read: Sequence[Any],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
    owners: Optional[holding.Owners] = None,
) -> List[Dict[str, Any]]:
    """The checked fidelity ``statistics`` of one column, each with its one group.

    With *owners*, the ``mean/1`` is checked by contributor and names the rule so.

    A group the rule withholds keeps its status and nothing else, which the
    fidelity check reads as censored, never as a zero (PROFILE-SPEC §7).
    """
    available: Dict[str, StatisticDefinition] = {
        definition.identifier: definition for definition in backend.statistics()
    }
    present = [value for value in read if value is not None]
    held_by = _present_owners(read, owners)
    statistics: List[Dict[str, Any]] = []
    for identifier, domains in _STATISTICS:
        definition = available.get(identifier)
        if definition is None or column.domain not in domains:
            continue
        encode = backend.encoder(fractional_bits)
        encoded = [encode(value) for value in present]
        verdict = _check_statistic(identifier, present, encoded, fractional_bits, rule, held_by)
        if verdict.reason == holding.NEGATIVE and owners is not None:
            owners.note(f"{column.name} {identifier}")
        if verdict.published and not present:
            continue  # no record to form it over, and the rule publishes a zero
        if verdict.published:
            group = definition.measure(_UNGROUPED, encoded)
            # k is a count of records: published rounded, as the column's count is.
            group["k"] = disclosure.round_count(len(present), rule)
            group["status"] = disclosure.FREE
        else:
            group = {"group": _UNGROUPED, "status": verdict.status}
        tally[verdict.status] += 1
        statistics.append(
            {
                "definition": identifier,
                "sampleSize": disclosure.sample_size(len(present), rule),
                "disclosure": rule.name if held_by is None else holding.rule_name(rule.name),
                "groups": [group],
            }
        )
    return statistics


class _Summed(Sequence[int]):
    """*count* grid points that add up to *total*: all a ``mean/1`` group reads of its values."""

    def __init__(self, count: int, total: int) -> None:
        self._count, self._total = count, total

    def __len__(self) -> int:
        return self._count

    def __iter__(self) -> Iterator[int]:
        yield self._total

    def __getitem__(self, index: Any) -> Any:
        raise TypeError("only the count and the total of the grid points are known")


def _summarised_column(
    column: ColumnPlan,
    summary: _duck_measure.ColumnSummary,
    row_count: int,
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    declares_mean: bool,
    withhold: FrozenSet[str],
    asked: Optional[RequestColumn],
    rounded: Optional[List[Tuple[str, str, str]]],
    drop: FrozenSet[str],
) -> Optional[Dict[str, Any]]:
    """:func:`_column` from what DuckDB measured, or ``None`` when ``mean/1`` lacks its grid
    shapes (the column is then formed in Python).

    It forms each metric and ``mean/1`` in the order and under the checks
    :func:`_column_metrics` and :func:`_column_statistics` do, on the same values; the tally is
    added to only once the entry is whole.
    """
    counted_here: "Counter[str]" = Counter()
    listed = None if asked is None else frozenset(asked.metrics)
    counted = disclosure.check_count(summary.count, rule)
    available: Dict[str, MetricDefinition] = {
        metric.name: metric for metric in backend.metrics() if column.domain in metric.domains
    }
    measured: Dict[str, Any] = {
        "count": summary.count,
        "nullCount": row_count - summary.count,
        "distinctCount": summary.distinct,
        "sum": summary.total if summary.total is not None else Fraction(0),
        "min": summary.minimum,
        "max": summary.maximum,
        "quantiles": dict(summary.quantiles),
    }
    metrics: Dict[str, Any] = {}
    for name in _METRICS:
        metric = available.get(name)
        if metric is None or (listed is not None and name not in listed) or name in drop:
            continue
        value = measured[name]
        if name in _RECORD_COUNTS:
            verdict = disclosure.check_count(value, rule)
            if verdict.published:
                verdict = disclosure.check_rounding(value, rule)
            band = disclosure.sample_size(row_count, rule)
            shown = disclosure.round_count(value, rule)
        elif counted.published and _empty(value):
            continue  # no such value: the column holds no non-null record
        else:
            band = disclosure.sample_size(summary.count, rule)
            verdict, shown = counted, value
            if counted.published:
                verdict, shown = _check_summarised(name, value, summary, rule)
                if name in ("min", "max") and not verdict.published and name not in withhold:
                    verdict, shown = _round_summarised_end(
                        column, name, verdict, shown, summary, rule, rounded
                    )
        if name in withhold:
            verdict = disclosure.Verdict(disclosure.SECONDARY, "counts what a histogram withholds")
        entry: Dict[str, Any] = {
            "definition": metric.identifier,
            "status": verdict.status,
            "sampleSize": band,
            "disclosure": rule.name,
        }
        if verdict.published:
            entry.update(metric.spell(shown))
            counted_here[disclosure.FREE] += 1
        else:
            counted_here[verdict.status] += 1
        metrics[name] = entry
    column_entry: Dict[str, Any] = {"domain": column.domain, "metrics": metrics}
    if not (declares_mean or (asked is not None and "mean/1" not in asked.statistics)):
        statistics = _summarised_statistics(column, summary, backend, rule, counted_here)
        if statistics is None:
            return None
        if statistics:
            column_entry["statistics"] = statistics
    tally.update(counted_here)
    return column_entry


def _round_summarised_end(
    column: ColumnPlan,
    name: str,
    verdict: disclosure.Verdict,
    value: Any,
    summary: _duck_measure.ColumnSummary,
    rule: disclosure.DisclosureRule,
    rounded: Optional[List[Tuple[str, str, str]]],
) -> Tuple[disclosure.Verdict, Any]:
    """:func:`_round_end` on what DuckDB measured: the end's buckets are counted where held."""
    if column.extreme_bounds is None or verdict.status != disclosure.SMALL_COUNT:
        return verdict, value
    if summary.count_between is None or value is None:
        raise AssertionError("a summarised date or timestamp end carries its counter")
    floor, ceiling = column.extreme_bounds
    found = disclosure.round_extreme_at(
        name, value, summary.count_between, rule, date=column.date, floor=floor, ceiling=ceiling
    )
    if found is None:
        return verdict, value
    if rounded is not None:
        rounded.append((column.name, name, found[1]))
    return disclosure.PUBLISHED, found[0]


def _check_summarised(
    name: str, value: Any, summary: _duck_measure.ColumnSummary, rule: disclosure.DisclosureRule
) -> Tuple[disclosure.Verdict, Any]:
    """:func:`_check_described` on what DuckDB measured."""
    if name == "distinctCount":
        return disclosure.check_rounding(value, rule), disclosure.round_count(value, rule)
    if name == "sum":
        if summary.shape is None:
            raise AssertionError("a summarised sum carries its shape")
        return disclosure.check_sum_shape(summary.shape, rule), value
    if name in ("min", "max"):
        return disclosure.check_order_statistic(summary.holders[value], rule), value
    if name == "quantiles":
        for found in value.values():
            verdict = disclosure.check_order_statistic(summary.holders[found], rule)
            if not verdict.published:
                return verdict, value
        return disclosure.PUBLISHED, value
    raise AssertionError(f"no disclosure rule for metric {name!r}")


def _summarised_statistics(
    column: ColumnPlan,
    summary: _duck_measure.ColumnSummary,
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
) -> Optional[List[Dict[str, Any]]]:
    """:func:`_column_statistics` from what DuckDB measured, or ``None`` if it lacks the grid."""
    available: Dict[str, StatisticDefinition] = {
        definition.identifier: definition for definition in backend.statistics()
    }
    statistics: List[Dict[str, Any]] = []
    for identifier, domains in _STATISTICS:
        definition = available.get(identifier)
        if definition is None or column.domain not in domains:
            continue
        if identifier != "mean/1":
            raise AssertionError(f"no disclosure rule for statistic {identifier!r}")
        if summary.count:
            shape, encoded, residues = summary.shape, summary.encoded, summary.residues
            if shape is None or encoded is None or residues is None:
                return None
            verdict = disclosure.check_mean_shapes(summary.count, shape, encoded, residues, rule)
        else:
            verdict = disclosure.check_mean([], [], 0, rule)
        if verdict.published and not summary.count:
            continue
        if verdict.published:
            group = definition.measure(_UNGROUPED, _Summed(summary.count, summary.grid_sum or 0))
            group["k"] = disclosure.round_count(summary.count, rule)
            group["status"] = disclosure.FREE
        else:
            group = {"group": _UNGROUPED, "status": verdict.status}
        tally[verdict.status] += 1
        statistics.append(
            {
                "definition": identifier,
                "sampleSize": disclosure.sample_size(summary.count, rule),
                "disclosure": rule.name,
                "groups": [group],
            }
        )
    return statistics


def _check_statistic(
    identifier: str,
    present: Sequence[Any],
    encoded: Sequence[int],
    fractional_bits: int,
    rule: disclosure.DisclosureRule,
    owners: Optional[Sequence[holding.Key]] = None,
) -> disclosure.Verdict:
    """Check one ungrouped statistic of a column's non-null values and their grid points."""
    if identifier == "mean/1":
        return disclosure.check_mean(present, encoded, fractional_bits, rule, owners)
    raise AssertionError(f"no disclosure rule for statistic {identifier!r}")


def profile_expose(
    contract: Mapping[str, Any],
    expose_id: str,
    *,
    source: str,
    backend: StatisticsBackend,
    table: Optional[str] = None,
    cwd: Optional[Path] = None,
    rule: disclosure.DisclosureRule = disclosure.ACRO_DEFAULT,
    producer: Optional[str] = None,
    fractional_bits: Optional[int] = None,
    bundle: Optional[BundleBlock] = None,
) -> ProfileResult:
    """Profile *expose_id* of *contract* from the records *source* names.

    :func:`profile_exposes` of this one expose: *bundle* is the fidelity block it answers.
    """
    return profile_exposes(
        contract,
        [ExposeSource(expose_id, source, table)],
        backend=backend,
        cwd=cwd,
        rule=rule,
        producer=producer,
        fractional_bits=fractional_bits,
        bundles=None if bundle is None else {expose_id: bundle},
    )


@dataclass(frozen=True)
class _Planned:
    """What a profile settles before it reads a record: its plans, blocks and relationships."""

    fact_plans: List["facts.FactPlan"]
    query_plans: "query_rates.QueryPlans"
    plans: List[ExposePlan]
    asked: Dict[str, RequestTable]
    blocks: Mapping[str, BundleBlock]
    declared: List[Optional[DeclaredBlock]]
    uncovered: List[Tuple[Tuple[str, str], ...]]
    matched: Set[int]
    relationships: List[Relationship]
    relationships_left_out: List[Tuple[str, str, str]]
    held: Dict[str, FrozenSet[str]]
    unfiltered: Dict[str, Optional[DeclaredBlock]]
    keys: Dict[str, FrozenSet[str]]
    fractional_bits: int
    #: The tables whose history a request asks for, by expose: the candidate columns it names, or
    #: ``None`` for the contract's categorical columns.
    history_asks: Dict[str, Optional[Tuple[str, ...]]] = field(default_factory=dict)
    #: Each such table's plan with the columns its history reads (read, and profiled only where
    #: the request lists them), and the default block that gives those columns' levels.
    history_plans: Dict[str, ExposePlan] = field(default_factory=dict)
    history_blocks: Dict[str, Optional[DeclaredBlock]] = field(default_factory=dict)


def _plan_history_asks(
    contract: Mapping[str, Any],
    request: Request,
    full: Mapping[str, ExposePlan],
    held: Mapping[str, FrozenSet[str]],
    *,
    backend: StatisticsBackend,
    fractional_bits: int,
) -> Tuple[
    Dict[str, Optional[Tuple[str, ...]]],
    Dict[str, ExposePlan],
    Dict[str, Optional[DeclaredBlock]],
]:
    """What a request's history asks read: the tables, their plans and the levels they declare.

    Settled from the contract before a record is read. A table that declares no window reads
    nothing for it; the history names why it forms none.
    """
    exposes = {
        str(item.get("exposeId")): item
        for item in iter_exposes(dict(contract))
        if item.get("exposeId")
    }
    asks: Dict[str, Optional[Tuple[str, ...]]] = {}
    plans: Dict[str, ExposePlan] = {}
    blocks: Dict[str, Optional[DeclaredBlock]] = {}
    for table in request.tables:
        if table.history is None:
            continue
        asks[table.expose_id] = table.history.columns
        plan = history.asked_plan(
            exposes[table.expose_id], full[table.expose_id], table.history.columns
        )
        plans[table.expose_id] = plan
        blocks[table.expose_id] = (
            _default_block(
                contract, plan, backend, fractional_bits, held.get(table.expose_id, frozenset())
            )[0]
            if plan.columns
            else None
        )
    return asks, plans, blocks


@dataclass(frozen=True)
class _TierAsks:
    """What a coarse or a distorted profile holds a request to, known before any record is read.

    *joint* are a coarse profile's sensitive columns by table, *notes* what it cannot hold of the
    request (named, not read) and *shifted* a distorted profile's shifted ``(table, column)`` to
    the shift family.
    """

    joint: Mapping[str, FrozenSet[str]] = field(default_factory=dict)
    notes: Sequence[Tuple[str, str]] = ()
    shifted: Mapping[Tuple[str, str], str] = field(default_factory=dict)


_NO_TIER_ASKS = _TierAsks()


def _plan_asks(
    contract: Mapping[str, Any],
    declared_contract: Mapping[str, Any],
    request: Request,
    backend: StatisticsBackend,
    withheld: Mapping[str, FrozenSet[str]],
    why: Optional[Mapping[Tuple[str, str], str]],
    joint: Optional[Mapping[str, FrozenSet[str]]],
) -> Tuple[List[facts.FactPlan], "query_rates.QueryPlans"]:
    """What each fact and each query of *request* needs, planned before any record is read.

    A coarse profile forms no fact and no query over a sensitive column: each is named as one the
    privacy block's own withholding is, with the coarse reason. The queries are planned over the
    schema without those columns, so a query that reads, filters on or groups by one is refused
    by the check and then named.
    """
    held_back, held_why = _with_coarse_reasons(withheld, why, joint)
    fact_plans = _withheld_facts(_plan_facts(declared_contract, request), held_back, held_why)
    if joint:
        from fluid_build.profiler import policy as privacy

        queried = privacy.without_columns(contract, held_back)
    else:
        queried = contract
    query_plans = query_rates.plan_queries(
        queried,
        request,
        backend.enum_levels,
        declared=declared_contract,
        withheld=_withheld_pairs(held_back, held_why),
    )
    return fact_plans, query_plans


def _check_reads_from(
    reads_from: "_ReadsFrom",
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    withheld: Mapping[str, FrozenSet[str]],
) -> None:
    """:meth:`_ReadsFrom.check`, a refusal of it as the profile's own, before any record is read."""
    try:
        reads_from.check(contract, [each.expose_id for each in exposes], withheld)
    except distorted.DistortedRefused as exc:
        raise ProfileError(exc.event, str(exc), _NO_READ) from None


def _shifted_by(reads_from: "_ReadsFrom") -> Dict[Tuple[str, str], str]:
    """The ``(table, column)`` the records are shifted in, to the shift family."""
    return {
        (each["table"], each["column"]): each["family"]
        for each in reads_from.shifts()
        if each["kind"] == "shift"
    }


def _plan_profile(
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    *,
    backend: StatisticsBackend,
    request: Optional[Request],
    bundles: Optional[Mapping[str, BundleBlock]],
    fractional_bits: Optional[int],
    row_floor: Optional[int],
    strict: bool,
    declared_contract: Optional[Mapping[str, Any]] = None,
    withheld: Optional[Mapping[str, FrozenSet[str]]] = None,
    why: Optional[Mapping[Tuple[str, str], str]] = None,
    tier: "_TierAsks" = _NO_TIER_ASKS,
) -> _Planned:
    """Check the call and plan every table, relationship and request ask before a record is read.

    Refuses what cannot be profiled (a bad row floor, a request with a bundle, an unformable
    ask under *strict*) with nothing read.

    *contract* is the one the profile reads, with its *withheld* columns taken out;
    *declared_contract* is the one as written, which a profile request is checked against: one
    may list a withheld column, which is then named as not profiled, and a fact that reads one
    is not measured.
    """
    declared_contract = contract if declared_contract is None else declared_contract
    withheld = withheld or {}
    if row_floor is not None and (
        isinstance(row_floor, bool) or not 2 <= row_floor <= disclosure.MAX_COUNT
    ):
        raise ProfileError(
            "profile_row_floor_invalid",
            f"a row floor is a count from 2 to {disclosure.MAX_COUNT}",
            {
                "read": "nothing: no record was read",
                "next": "give --row-floor a count of 2 or more",
            },
        )
    from fluid_build.profiler import request as asked_for

    fact_plans: List[facts.FactPlan] = []
    query_plans = query_rates.QueryPlans()
    if request is not None:
        if bundles:
            raise ProfileError(
                "profile_request_with_bundle",
                "a request and a bundle both say what the profile answers",
                {"read": "nothing: no record was read", "next": "give one of them"},
            )
        if fractional_bits is not None and fractional_bits != request.fractional_bits:
            raise ProfileError(
                "profile_request_fractional_bits_conflict",
                f"--fractional-bits {fractional_bits} differs from the request's "
                f"encoding.fractionalBits {request.fractional_bits}",
                {
                    "read": "nothing: no record was read",
                    "next": "drop --fractional-bits: the request's grid is the profile's",
                },
            )
        fractional_bits = request.fractional_bits
        asked_for.check_tables(request, declared_contract)
        asked_for.check_sources(request, [each.expose_id for each in exposes])
        fact_plans, query_plans = _plan_asks(
            contract, declared_contract, request, backend, withheld, why, tier.joint
        )
    if fractional_bits is not None:
        document.check_fractional_bits(fractional_bits)
    if not exposes:
        raise ProfileError(
            "profile_expose_required", "no expose to profile", {"next": "name one with --expose"}
        )
    _refuse_repeated(exposes)
    plans = [
        _with_withheld(_plan_with_columns(contract, each.expose_id, withheld, why), withheld, why)
        for each in exposes
    ]
    full = {plan.expose_id: plan for plan in plans}
    asked: Dict[str, RequestTable] = {}
    if request is not None:
        for each in request.tables:
            asked[each.expose_id] = each
        plans = [asked_for.restrict_plan(plan, asked[plan.expose_id]) for plan in plans]
    blocks = bundles or {}
    declared: List[Optional[DeclaredBlock]] = []
    grids: Dict[str, int] = {}
    for plan in plans:
        found, grid = _declared_block(
            blocks.get(plan.expose_id), contract, plan.expose_id, plan, backend, fractional_bits
        )
        declared.append(found)
        if found is not None:
            grids[plan.expose_id] = grid
    fractional_bits = _one_grid(grids, blocks, fractional_bits)
    uncovered: List[Tuple[Tuple[str, str], ...]] = [() for _ in plans]
    matched: Set[int] = set()
    wanted = None
    if request is not None:
        wanted, matched = asked_for.relationship_filter(request)
    relationships, relationships_left_out = _declared_relationships(contract, plans, blocks, wanted)
    held = _relationship_keys(relationships)
    unfiltered: Dict[str, Optional[DeclaredBlock]] = {}
    for position, plan in enumerate(plans):
        if plan.expose_id not in blocks:
            declared[position], uncovered[position] = _default_block(
                contract, plan, backend, fractional_bits, held.get(plan.expose_id, frozenset())
            )
            if request is not None:
                unfiltered[plan.expose_id] = declared[position]
                declared[position] = asked_for.filter_block(
                    declared[position], asked[plan.expose_id]
                )
    edges = {
        plan.expose_id: _edge_counted(found) for plan, found in zip(plans, declared, strict=True)
    }
    relationships, relationships_left_out = _keys_not_counted_at_edges(
        relationships, relationships_left_out, edges
    )
    relationships, relationships_left_out = _entities_beside_counted_keys(
        relationships, relationships_left_out
    )
    if request is not None:
        relationships = [_with_asks(each, request) for each in relationships]
    keys = _key_columns(relationships)
    if strict and request is not None:
        _refuse_unformable(
            contract,
            request,
            plans,
            full,
            declared,
            unfiltered,
            uncovered,
            relationships,
            relationships_left_out,
            held,
            keys,
            matched,
            fact_plans,
            query_plans,
            backend,
            fractional_bits,
            tier,
        )
    history_asks: Dict[str, Optional[Tuple[str, ...]]] = {}
    history_plans: Dict[str, ExposePlan] = {}
    history_blocks: Dict[str, Optional[DeclaredBlock]] = {}
    if request is not None:
        history_asks, history_plans, history_blocks = _plan_history_asks(
            contract, request, full, held, backend=backend, fractional_bits=fractional_bits
        )
    return _Planned(
        fact_plans=fact_plans,
        query_plans=query_plans,
        plans=plans,
        asked=asked,
        blocks=blocks,
        declared=declared,
        uncovered=uncovered,
        matched=matched,
        relationships=relationships,
        relationships_left_out=relationships_left_out,
        held=held,
        unfiltered=unfiltered,
        keys=keys,
        fractional_bits=fractional_bits,
        history_asks=history_asks,
        history_plans=history_plans,
        history_blocks=history_blocks,
    )


def _refuse_without_audit_solver(
    contract: Mapping[str, Any],
    plans: Sequence["ExposePlan"],
    blocks: Mapping[str, Any],
    history_asks: Optional[Mapping[str, Any]],
) -> None:
    """Refuse, before a record is read, a profile that may form a history without the solver.

    A history's tracked columns are released count by count under an audit of integer programs
    (:mod:`fluid_build.profiler.cell_suppression`), which needs the ``profile`` extra. Whether an
    audit runs depends on the records, so the solver is looked for whenever a table may form a
    history: its contract declares a validity window, and, with a request (*history_asks* not
    ``None``), that request asks for its history. A missing extra then stops every such profile
    alike, before anything is read.
    """
    from fluid_build.data_rules._model import declares_validity_window
    from fluid_build.profiler import cell_suppression

    exposes = {
        str(item.get("exposeId")): item
        for item in iter_exposes(dict(contract))
        if item.get("exposeId")
    }
    histories = any(
        plan.expose_id not in blocks
        and (history_asks is None or plan.expose_id in history_asks)
        and plan.expose_id in exposes
        and declares_validity_window(exposes[plan.expose_id])
        for plan in plans
    )
    if histories and not cell_suppression.available():
        raise ProfileError(
            "profile_audit_solver_missing",
            "a history's counts are released under an audit that needs the HiGHS solver, "
            "and highspy is not installed",
            {"next": "pip install 'data-product-forge[profile]'"},
        )


def profile_exposes(
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    *,
    backend: StatisticsBackend,
    cwd: Optional[Path] = None,
    rule: disclosure.DisclosureRule = disclosure.ACRO_DEFAULT,
    producer: Optional[str] = None,
    fractional_bits: Optional[int] = None,
    bundles: Optional[Mapping[str, BundleBlock]] = None,
    request: Optional[Request] = None,
    row_floor: Optional[int] = None,
    timings: Optional[StageTimings] = None,
    strict: bool = False,
    release: Optional[confidentiality.Release] = None,
    review: bool = False,
) -> ProfileResult:
    """Profile each of *exposes* of *contract*, each from its own source, into one document.

    With *review* the result's ``distances`` holds, for each statistic of a sensitive column the
    profile releases, how far it lies from the same records measured exactly (no rounding of a
    count, nothing merged or folded; :mod:`fluid_build.profiler.review`): a full or coarse release
    reads its records once and measures them twice, so a count rounded to the base shows its
    distance on every tier.

    With a *release* the document holds a ``confidentiality`` block (format 1-7-0), a coarse
    release holds the sensitive columns to its limits (:mod:`fluid_build.profiler.confidentiality`)
    and a distorted release measures records the contract's masking rules have moved
    (:mod:`fluid_build.profiler.distorted`). :func:`_profile_once` says the rest.
    """
    try:
        release = confidentiality.effective_release(release, request)
    except confidentiality.ConfidentialityError as exc:
        raise _refused_confidentiality(exc) from None
    # what the second measurement of a review repeats (the exact counts of the same records)
    again: Tuple[Any, ...] = (contract, exposes, backend, cwd, rule, producer)
    again += (fractional_bits, bundles, request, row_floor, strict)
    release = _perturbed_release(contract, exposes, release)
    if release is not None and (release.coarse or release.distorted):
        _refuse_tier_asks(bundles, release)
    if release is None or not release.distorted:
        recorded = _RecordedReads(contract) if review and release is not None else None
        result = _profile_once(
            contract, exposes, backend=backend, cwd=cwd, rule=rule, producer=producer,
            fractional_bits=fractional_bits, bundles=bundles, request=request,
            row_floor=row_floor, timings=timings, strict=strict, release=release,
            reads_from=recorded,
        )  # fmt: skip
        if recorded is None:
            return _with_perturbed(result)
        return _with_perturbed(
            replace(
                result,
                distances=distorted.Distances(
                    by_at=review_file.count_distances(
                        result.document, _measured_counts(recorded, *again)
                    ),
                    bands={},
                ),
            )
        )
    # Records first, then measure: the profile of the distorted records is the one released. The
    # same profile of the records as they were, kept in memory, gives each figure of a scaled
    # column its band; the second run reads nothing again.
    # every refusal of the opt-in is of the contract and the environment: it comes before the first
    # read, and the second pass is handed what this one prepared (one secret read for the run)
    prepared = _prepare_for_release(contract, exposes, rule, cwd)
    exact = _ExactReads(
        () if request is None else tuple((t.table, t.column, t.kind) for t in request.transforms)
    )
    undistorted = _profile_once(
        contract, exposes, backend=backend, cwd=cwd, rule=rule, producer=producer,
        fractional_bits=fractional_bits, bundles=bundles, request=request, row_floor=row_floor,
        timings=timings, strict=strict,
        release=(
            confidentiality.Release(("coarse",), release.coarsening)
            if release.coarse
            else confidentiality.Release(("full",))
        ),
        reads_from=exact, perturbing=_Perturbing(False, prepared),
    )  # fmt: skip
    exact.document = undistorted.document
    moved = _MovedReads(exact)
    result = _profile_once(
        contract, exposes, backend=backend, cwd=cwd, rule=rule, producer=producer,
        fractional_bits=fractional_bits, bundles=bundles, request=request, row_floor=row_floor,
        timings=timings, strict=strict, release=release, reads_from=moved,
        perturbing=_Perturbing(prepared=prepared),
    )  # fmt: skip
    found = moved.distances
    if review and found is not None:
        replay = _RecordedReads(contract)
        replay.records = dict(exact.records)
        counts = review_file.count_distances(result.document, _measured_counts(replay, *again))
        found = _with_counts(found, counts)
    return _with_perturbed(replace(result, distances=found))


def _perturbed_release(
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    release: Optional[confidentiality.Release],
) -> Optional[confidentiality.Release]:
    """*release*, or a full one when none was asked and an expose opts in to perturbation.

    A perturbed sum is stated in the confidentiality block, which a release holds.
    """
    if release is None and perturbed.opted_in(contract, [each.expose_id for each in exposes]):
        return confidentiality.Release(("full",))
    return release


def _with_perturbed(result: ProfileResult) -> ProfileResult:
    """*result* with the distance of each perturbed statistic added to its review distances."""
    found = {at: distance for each in result.tables for at, distance in each.perturbed}
    if not found or result.distances is None:
        return result
    # a pointer both hold keeps the larger distance, as _with_counts does: a perturbed mean
    # must not lose the distance its count already has
    merged = dict(result.distances.by_at)
    for at, distance in found.items():
        merged[at] = max(distance, merged.get(at, Fraction(0)))
    return replace(result, distances=replace(result.distances, by_at=merged))


def _with_counts(
    found: "distorted.Distances", counts: Mapping[str, Fraction]
) -> "distorted.Distances":
    """*found*, with the count of every statistic the release lists, as on every other tier.

    A distorted release (coarse or not) also rounds the counts: each is compared with the count
    of the records as they were, before any limit, rounding or distortion."""
    listed = sorted({*found.by_at, *counts})
    merged = {
        at: max(found.by_at.get(at, Fraction(0)), counts.get(at, Fraction(0))) for at in listed
    }
    return replace(found, by_at=merged)


def _measured_counts(
    recorded: "_RecordedReads",
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    backend: StatisticsBackend,
    cwd: Optional[Path],
    rule: disclosure.DisclosureRule,
    producer: Optional[str],
    fractional_bits: Optional[int],
    bundles: Optional[Mapping[str, BundleBlock]],
    request: Optional[Request],
    row_floor: Optional[int],
    strict: bool,
) -> Dict[str, Any]:
    """The document of the records *recorded*, as measured with no limit on a count.

    A full release, its counts rounded to a base of 1 (a count is exact), read from the records
    a release read: what a review file's distances are measured against. Never written.
    """
    measured = _profile_once(
        contract, exposes, backend=backend, cwd=cwd, rule=replace(rule, rounding_base=1),
        producer=producer, fractional_bits=fractional_bits, bundles=bundles, request=request,
        row_floor=row_floor, strict=strict, release=confidentiality.Release(("full",)),
        reads_from=recorded, perturbing=_Perturbing(False),
    )  # fmt: skip
    return measured.document


def _profile_once(
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    *,
    backend: StatisticsBackend,
    cwd: Optional[Path] = None,
    rule: disclosure.DisclosureRule = disclosure.ACRO_DEFAULT,
    producer: Optional[str] = None,
    fractional_bits: Optional[int] = None,
    bundles: Optional[Mapping[str, BundleBlock]] = None,
    request: Optional[Request] = None,
    row_floor: Optional[int] = None,
    timings: Optional[StageTimings] = None,
    strict: bool = False,
    release: Optional[confidentiality.Release] = None,
    reads_from: Optional["_ReadsFrom"] = None,
    perturbing: _Perturbing = _Perturbing(),
) -> ProfileResult:
    """One profile of *exposes*, its records read from the sources, or from *reads_from*.

    With a *release* the document holds a ``confidentiality`` block (format 1-7-0), and a coarse
    release holds the sensitive columns to its limits (:mod:`fluid_build.profiler.confidentiality`).

    *fractional_bits* is the grid ``mean/1`` is formed on (16 unless given),
    checked before any record is read; the fidelity block must declare the same
    (PROFILE-SPEC §7). An expose *bundles* holds a block for also answers that
    block, on the block's grid (:func:`_declared_block`), and the blocks of one
    document declare one grid. Every expose's plan and block is checked before any
    record is read, and each expose's records are read once.

    With a *request* the profile measures what it lists and nothing else
    (:mod:`fluid_build.profiler.request`); its grid is the profile's. A request of format
    1-2-0 may also ask rank correlations of column pairs (:mod:`fluid_build.profiler.ranks`;
    *row_floor*, a count of at least 2, is then written as each one's ``rowFloor``), the
    columns of a table related in pairs, and a relationship's statistics grouped by a parent
    column or a child column grouped through the link (:mod:`fluid_build.profiler.grouped`).

    With *timings*, each table's read, measure and check seconds, and the document's write,
    are added to it; without, nothing is timed.

    With *strict* and a *request*, the profile is refused before any record is read when the
    contract and the request show an ask cannot be formed (:func:`_refuse_unformable`); an ask
    only the records leave unanswered is still named under Not measured.

    The contract's ``privacy`` block is enforced (:mod:`fluid_build.profiler.policy`) before
    anything else: the profile is refused unless the block opts in to an output-checked
    profile, its ``minimumCell`` raises *rule*, and a sensitive column is taken out of the
    contract the profile is planned from, so no statistic reads it. A contributor key column
    is read all the same, to group the contributors, and none of its values is published.
    """
    from fluid_build.profiler import policy as privacy
    from fluid_build.profiler import request as asked_for

    rules = privacy.policy_of(contract)
    privacy.refuse_output_checked(rules)
    rule = privacy.output_rule(rules, rule)
    withheld = privacy.withheld_columns(rules, contract)
    why = privacy.withheld_reasons(rules, contract)
    privacy.refuse_every_column_withheld(contract, withheld, [each.expose_id for each in exposes])
    declared_contract, contract = contract, privacy.without_columns(contract, withheld)
    prepared_early = reads_from is not None
    if reads_from is not None:
        # the plan is prepared here: the columns it moves in some rows only are withheld as well
        _check_reads_from(reads_from, declared_contract, exposes, withheld)
        for table, name in reads_from.partial():
            withheld = {**withheld, table: withheld.get(table, frozenset()) | {name}}
            why = {**why, (table, name): distorted.PARTIAL_REASON}
        contract = privacy.without_columns(declared_contract, withheld)
    try:
        contributor_keys = holding.declared_keys(
            iter_exposes(dict(declared_contract)), [each.expose_id for each in exposes]
        )
    except holding.HoldingRefused as exc:
        raise ProfileError("profile_contributor_key_refused", str(exc), _NO_READ) from None
    hidden = _perturbation_of(perturbing, declared_contract, exposes, contributor_keys, rule, cwd)
    sensitive: Dict[str, FrozenSet[str]] = {}
    joint: Dict[str, FrozenSet[str]] = {}
    coarse_notes: List[Tuple[str, str]] = []
    if release is not None:
        try:
            sensitive = confidentiality.sensitive_columns(
                declared_contract, [each.expose_id for each in exposes]
            )
        except confidentiality.ConfidentialityError as exc:
            raise _refused_confidentiality(exc) from None
        if release.coarse:
            try:
                confidentiality.refuse_unlabelled_derived(
                    declared_contract, [each.expose_id for each in exposes], sensitive
                )
            except confidentiality.ConfidentialityError as exc:
                raise _refused_confidentiality(exc) from None
            joint = sensitive
            if request is not None:
                # what a coarse profile cannot hold of what the request asks is named, not read
                request, coarse_notes = asked_for.coarse_request(request, sensitive)
    checked = False
    if strict and request is not None and reads_from is not None:
        # the dates a distortion moves apart are known from the contract: the plan is prepared,
        # so that --strict can refuse an ask for them before anything is read
        checked = True
    planned = _plan_profile(
        contract,
        exposes,
        backend=backend,
        request=request,
        bundles=bundles,
        fractional_bits=fractional_bits,
        row_floor=row_floor,
        strict=strict,
        declared_contract=declared_contract,
        withheld=withheld,
        why=why,
        tier=_TierAsks(
            joint,
            coarse_notes,
            _shifted_by(reads_from) if checked and reads_from is not None else {},
        ),
    )
    fact_plans, plans, asked, blocks = (
        planned.fact_plans,
        planned.plans,
        planned.asked,
        planned.blocks,
    )
    query_plans = planned.query_plans
    declared, uncovered, matched = planned.declared, planned.uncovered, planned.matched
    relationships, held, unfiltered = planned.relationships, planned.held, planned.unfiltered
    keys, fractional_bits = planned.keys, planned.fractional_bits
    relationships_left_out = planned.relationships_left_out
    _refuse_without_audit_solver(
        contract, plans, blocks, None if request is None else planned.history_asks
    )
    declared_levels: Dict[str, Dict[str, Tuple[str, ...]]] = {}
    if release is not None:
        try:
            if release.coarse:
                for plan in plans:
                    declared_levels[plan.expose_id] = _declared_levels(
                        contract, plan, backend, sensitive.get(plan.expose_id, frozenset())
                    )
                    confidentiality.refuse_declared_other(declared_levels[plan.expose_id])
        except confidentiality.ConfidentialityError as exc:
            raise _refused_confidentiality(exc) from None
    limits = release.coarsening if release is not None and release.coarse else None
    reads: List[sources.SourceColumns] = []
    if reads_from is None:
        _check_scales(contract, exposes)
        for exposed, plan in zip(exposes, plans, strict=True):
            with _timed(timings, "read", plan.expose_id):
                history_plan = planned.history_plans.get(plan.expose_id)
                names = _read_names(plan, fact_plans, query_plans, history_plan)
                extra = hidden.reads(names, plan.expose_id)
                reads.append(
                    _dates_read(
                        (
                            plan
                            if history_plan is None
                            else replace(plan, columns=_joined(plan, history_plan))
                        ),
                        hidden.held(
                            sources.read_columns(
                                exposed.source,
                                [*names, *extra],
                                table=exposed.table,
                                cwd=cwd,
                                scales=column_scales(contract, exposed.expose_id),
                                offsets=exposed.offsets,
                            ),
                            plan.expose_id,
                            extra,
                        ),
                    )
                )
    else:
        try:
            if not prepared_early:
                reads_from.check(declared_contract, [each.expose_id for each in exposes], withheld)
            names_of = [
                _read_names(
                    plan, fact_plans, query_plans, planned.history_plans.get(plan.expose_id)
                )
                for plan in plans
            ]
            extras = [
                hidden.reads(names, plan.expose_id)
                for plan, names in zip(plans, names_of, strict=True)
            ]
            names_of = [[*names, *extra] for names, extra in zip(names_of, extras, strict=True)]
            with _shared(timings, "read", lambda: [plan.expose_id for plan in plans]):
                got = reads_from.read(exposes, names_of, cwd)
        except distorted.DistortedRefused as exc:
            raise ProfileError(
                exc.event, str(exc), _NO_READ if exc.before_reading else {"written": "nothing"}
            ) from None
        for plan, read, extra in zip(plans, got, extras, strict=True):
            history_plan = planned.history_plans.get(plan.expose_id)
            reads.append(
                _dates_read(
                    (
                        plan
                        if history_plan is None
                        else replace(plan, columns=_joined(plan, history_plan))
                    ),
                    hidden.held(read, plan.expose_id, extra),
                )
            )
    reads = _held_beside_related(reads, plans, relationships)
    spans, no_span = _date_spans(
        contract, plans, reads, blocks, held, _grouping_columns(request, relationships),
        asked, backend, rule, timings,
    )  # fmt: skip
    coarse: Dict[str, _Coarse] = {}
    table_reads = list(reads)
    if limits is not None:
        for position, plan in enumerate(plans):
            held_here = sensitive.get(plan.expose_id, frozenset())
            levels, table_reads[position] = _coarsen_levels(
                plan, reads[position], declared_levels[plan.expose_id], backend, limits
            )
            coarse[plan.expose_id] = _Coarse(held_here, limits, levels)
            if plan.expose_id in spans:
                spans[plan.expose_id] = {
                    name: (
                        tuple(confidentiality.merge_edges(edges, limits.max_bins))
                        if name in held_here
                        else edges
                    )
                    for name, edges in spans[plan.expose_id].items()
                }
    for position, plan in enumerate(plans):
        # A coarse profile's block is formed again for every table: the levels a sensitive column
        # lists are the ones its records were relabelled to, with or without a date span.
        if plan.expose_id not in spans and plan.expose_id not in coarse:
            continue
        declared[position], uncovered[position] = _default_block(
            contract,
            plan,
            backend,
            fractional_bits,
            held.get(plan.expose_id, frozenset()),
            spans.get(plan.expose_id),
            None,
            coarse.get(plan.expose_id),
        )
        if request is not None:
            unfiltered[plan.expose_id] = declared[position]
            declared[position] = asked_for.filter_block(declared[position], asked[plan.expose_id])
    by_expose = {plan.expose_id: (plan, read) for plan, read in zip(plans, reads, strict=True)}
    answered = _Groupings()
    if request is not None:
        # The groupings span tables: their time is shared among the tables they group.
        with _shared(
            timings,
            "measure",
            lambda: [plan.expose_id for plan in plans if plan.expose_id in answered.grouped_by]
            or [plan.expose_id for plan in plans],
        ):
            answered = _answer_groupings(
                request,
                plans,
                reads,
                declared,
                unfiltered,
                relationships,
                held,
                backend,
                fractional_bits,
                joint,
            )
        declared = list(answered.declared)
    tallies: Tuple["Counter[str]", "Counter[str]"] = (Counter(), Counter())
    tables_doc: Dict[str, Dict[str, Any]] = {}
    results: List[TableResult] = []
    raw_exposes = {
        str(item.get("exposeId")): item
        for item in iter_exposes(dict(contract))
        if item.get("exposeId")
    }
    counted_keys = frozenset((each.child, tuple(each.child_columns)) for each in relationships)
    released = references.NONE
    stage: Optional[history.HistoryStage] = None
    followed: FrozenSet[Tuple[str, str]] = frozenset()
    followed_as_text: Dict[str, FrozenSet[str]] = {}
    withheld_keys = followed
    measured, measured_uncovered = list(declared), list(uncovered)
    if request is None:  # a bundle's table has its own history, and a request asks for one
        # Decided before a table is measured, by the plan alone: a foreign key a history follows by
        # the keys of a table released whole is written as the category it is followed as, and the
        # relationship that keys it publishes no children per parent (history.followed_columns).
        released = references.form_references(
            references.Stage(raw_exposes, plans, reads, relationships, backend, blocks)
        )
        stage = history.HistoryStage(
            raw_exposes, plans, reads, declared, blocks, tables_doc, backend, rule,
            tallies, fractional_bits, timings, counted_keys, released,
        )  # fmt: skip
        followed = history.followed_columns(stage)
        # A foreign key no history follows, into a table released whole, is counted by the keys of
        # that table. The relationship it keys publishes no children per parent, whatever the
        # records hold: that too is the plan's decision, as the key a history follows is.
        keyed = references.key_levels(released, plans, followed)
        counted_by_key = frozenset(keyed)
        withheld_keys = followed | counted_by_key
        followed_as_text = history.read_as_text(plans, withheld_keys)
        # The stage's own blocks stay as they were: a history reads those, and follows none of
        # these keys.
        if limits is not None:
            _fold_key_levels(plans, reads, table_reads, keyed, backend, coarse)
        _declare_key_histograms(
            contract, plans, reads, keyed, backend, fractional_bits, held, spans,
            measured, measured_uncovered, coarse,
        )  # fmt: skip
    for plan, read, found, missing in zip(
        plans, table_reads, measured, measured_uncovered, strict=True
    ):
        with _timed(timings, "measure", plan.expose_id):
            table_doc, result = _profile_table(
                plan,
                read,
                found,
                backend,
                rule,
                tallies,
                fractional_bits,
                keys.get(plan.expose_id, frozenset()),
                asked.get(plan.expose_id),
                answered.grouped_by.get(plan.expose_id, frozenset()),
                timings,
                followed_as_text.get(plan.expose_id, frozenset()),
                _query_group_columns(query_plans, plan.expose_id),
                coarse=coarse.get(plan.expose_id),
                perturbation=hidden.released.get(plan.expose_id),
            )
        tables_doc[plan.expose_id] = table_doc
        # A request lists what it asks, so what the defaults leave out is told per listed item.
        spanless = tuple(no_span.get(plan.expose_id, ()))
        results.append(
            replace(result, uncovered=(), left_out=(), no_span=spanless)
            if request is not None
            else replace(result, uncovered=missing, no_span=spanless)
        )
    kept_out = {each: found.sensitive for each, found in coarse.items()}
    shifted = {} if reads_from is None else _shifted_by(reads_from)
    dated = dates.DateStage(
        raw_exposes, by_expose, tables_doc, backend, rule, tallies, fractional_bits, held, timings,
        coarse_kept=kept_out, shifted=shifted,
    )  # fmt: skip
    date_notes = _date_pair_tables(dated, plans, reads, blocks, asked)
    date_notes.extend(
        calendars.form_structure(
            calendars.Structure(
                raw_exposes, plans, reads, declared, blocks, tables_doc, backend, rule, tallies,
                fractional_bits, held, asked, timings, kept_out,
            )  # fmt: skip
        )
    )
    _release_perturbations(results, tables_doc, backend, rule, tallies[0], fractional_bits)
    counted_entries: Dict[int, Tuple[Dict[str, Any], RelationshipResult]] = {
        position: _children_per_parent(
            each,
            by_expose,
            backend,
            rule,
            tallies,
            fractional_bits,
            answered.relationship_groupings.get(position, ()),
            timings,
            withheld_keys,
        )
        for position, each in enumerate(relationships)
        if each.counted
    }
    if request is not None and planned.history_asks:
        # a request forms the history of the tables that ask for one, and no other
        date_notes.extend(
            history.form_histories(
                history.HistoryStage(
                    raw_exposes,
                    [planned.history_plans.get(plan.expose_id, plan) for plan in plans],
                    reads,
                    [planned.history_blocks.get(plan.expose_id) for plan in plans],
                    blocks, tables_doc, backend, rule, tallies, fractional_bits, timings,
                    counted_keys,
                    references.NONE,
                    planned.history_asks,
                    declared,
                )  # fmt: skip
            )
        )
    if stage is not None:
        date_notes.extend(history.form_histories(stage))
        date_notes.extend(released.notes)
        date_notes.extend(_withheld_children_notes(relationships, followed, withheld_keys))
    counted = list(counted_entries.values())
    calendars.withhold_beside_relationships(tables_doc, [entry for entry, _ in counted], tallies)
    relationship_docs, relationship_notes = _relationship_dates(
        dated, relationships, counted_entries, request, withheld_keys
    )
    date_notes.extend(relationship_notes)
    unanswered: Tuple[Tuple[str, str], ...] = ()
    if request is not None:
        unanswered = tuple(
            asked_for.not_measured(
                request,
                coarse=joint,
                tables=tables_doc,
                defaults=unfiltered,
                uncovered={
                    plan.expose_id: dict(missing)
                    for plan, missing in zip(plans, uncovered, strict=True)
                },
                keys=keys,
                matched=matched,
                metric_domains=_metric_domains(backend),
            )
        )
    fact_results: Tuple[FactResult, ...] = ()
    invariants: List[Dict[str, Any]] = []
    queries: List[Dict[str, Any]] = []
    query_results: Tuple[QueryResult, ...] = ()
    if request is not None:
        links = (
            _counted_links(relationships, counted_entries, by_expose, backend)
            if query_plans.needs_links()
            else []
        )
        invariants, fact_results, more, queries, query_results = _measured_for_request(
            contract,
            fact_plans,
            query_plans,
            plans,
            reads,
            asked,
            answered,
            tables_doc,
            links,
            backend=backend,
            rule=rule,
            tallies=tallies,
            fractional_bits=fractional_bits,
            row_floor=row_floor,
            held=held,
            timings=timings,
            joint=joint,
        )
        unanswered = (*unanswered, *more)
    unanswered = (*unanswered, *date_notes, *coarse_notes)
    unanswered = (
        *unanswered,
        *(note for each in reads if each.owners is not None for note in each.owners.notes()),
    )
    if request is not None:
        unanswered = (*unanswered, *_unread_date_asks(request, relationships, matched))
    if producer is None:
        from fluid_build import __version__

        producer = document.producer_uri(__version__)
    with _shared(timings, "write"):
        if limits is not None:
            confidentiality.drop_uncoarsenable(tables_doc, sensitive)
        built = document.build_document(
            producer=producer,
            rule=rule,
            tables=tables_doc,
            fractional_bits=fractional_bits,
            relationships=relationship_docs,
            invariants=invariants,
            queries=queries,
            references=released.tables,
        )
        if release is not None:
            # what each answered query reads, filters on or groups by
            query_reads = {
                plan.name: (
                    *plan.reads,
                    *(((plan.table or "", plan.group_by),) if plan.group_by is not None else ()),
                )
                for plan in query_plans.plans
                if plan.reason is None
            }
            # the columns each answered fact reads
            fact_reads = {
                plan.name: tuple((plan.table, column) for column in plan.columns)
                for plan in fact_plans
                if plan.reason is None
            }
            try:
                if limits is not None:
                    confidentiality.check_coarse(built, sensitive, limits, query_reads, fact_reads)
                block = confidentiality.build_block(
                    document=built,
                    contract=declared_contract,
                    expose_ids=[each.expose_id for each in exposes],
                    sensitive=sensitive,
                    release=release,
                    transforms=() if reads_from is None else reads_from.transforms(),
                    reads=query_reads,
                    facts_read=fact_reads,
                    perturbed=_perturbed_pointers(results),
                )
            except confidentiality.ConfidentialityError as exc:
                raise ProfileError(exc.event, str(exc), {"written": "nothing"}) from None
            built = document.build_document(
                producer=producer,
                rule=rule,
                tables=tables_doc,
                fractional_bits=fractional_bits,
                relationships=relationship_docs,
                invariants=invariants,
                queries=queries,
                references=released.tables,
                confidentiality=block,
            )
            if reads_from is not None:
                reads_from.finish(built)
        canonical = document.canonical_bytes(built)
        backend.check_document(canonical.decode("utf-8"))
    tally, cell_tally = tallies
    published = tally.pop(disclosure.FREE, 0)
    return ProfileResult(
        document=built,
        canonical=canonical,
        digest=document.digest_of(canonical),
        tables=tuple(results),
        published=published,
        withheld=dict(sorted(tally.items())),
        withheld_cells=dict(sorted(cell_tally.items())),
        fractional_bits=fractional_bits,
        relationships=tuple(result for _, result in counted),
        relationships_left_out=tuple(relationships_left_out),
        not_measured=unanswered,
        facts=fact_results,
        queries=query_results,
    )


def _prepare_for_release(
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    rule: disclosure.DisclosureRule,
    cwd: Optional[Path],
) -> Dict[str, perturbed.ExposeOptIn]:
    """The opt-in of a release that reads its records twice, prepared before the first read.

    The same refusals, on the same contract and rule, as :func:`_profile_once` makes when it
    prepares the opt-in itself.
    """
    from fluid_build.profiler import policy as privacy

    rules = privacy.policy_of(contract)
    privacy.refuse_output_checked(rules)
    rule = privacy.output_rule(rules, rule)
    try:
        keys = holding.declared_keys(
            iter_exposes(dict(contract)), [each.expose_id for each in exposes]
        )
    except holding.HoldingRefused as exc:
        raise ProfileError("profile_contributor_key_refused", str(exc), _NO_READ) from None
    return _prepare_perturbation(contract, exposes, keys, rule, cwd, True)


def _perturbation_of(
    perturbing: _Perturbing,
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    contributor_keys: Mapping[str, Tuple[str, ...]],
    rule: disclosure.DisclosureRule,
    cwd: Optional[Path],
) -> "_Hidden":
    """What a profile reads for the opt-in: what was prepared before the first read, or here."""
    prepared = (
        perturbing.prepared
        if perturbing.prepared is not None
        else _prepare_perturbation(
            contract, exposes, contributor_keys, rule, cwd, perturbing.enabled
        )
    )
    return _Hidden(contributor_keys, prepared, prepared if perturbing.enabled else {})


def _prepare_perturbation(
    contract: Mapping[str, Any],
    exposes: Sequence[ExposeSource],
    contributor_keys: Mapping[str, Tuple[str, ...]],
    rule: disclosure.DisclosureRule,
    cwd: Optional[Path],
    perturb: bool,
) -> Dict[str, perturbed.ExposeOptIn]:
    """The exposes that opt in to cell perturbation, each with its key; a refusal names no value.

    Empty when *perturb* is off, as for a profile read only to be compared.
    """
    if not perturb:
        return {}
    ids = [each.expose_id for each in exposes]
    try:
        try:
            sensitive = confidentiality.sensitive_columns(contract, ids)
        except confidentiality.ConfidentialityError:
            sensitive = {}  # the profile refuses it, by name, where it reads the sensitivities
        return perturbed.prepare(
            contract,
            ids,
            contributor_keys,
            sensitive,
            rule,
            {each.expose_id: (each.source, each.table) for each in exposes},
            cwd,
        )
    except perturbed.PerturbationRefused as exc:
        raise ProfileError(exc.event, str(exc), _NO_READ) from None


def _release_perturbations(
    results: List[TableResult],
    tables_doc: Mapping[str, Dict[str, Any]],
    backend: Any,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
) -> None:
    """Release each table's cell perturbation, in place, once its other statistics are formed.

    A cell perturbation is released once every statistic that could publish a figure of the
    same column (the monthly periods among them) is formed: it falls back whole if one does.
    """
    for position, each in enumerate(results):
        if each.pending is None:
            continue
        table = tables_doc[each.pending.expose_id]
        done = perturbed.apply(each.pending, table, backend, rule, tally, fractional_bits)
        every, withheld_whole, withheld_some = _statistic_summaries(table["columns"])
        results[position] = replace(
            each,
            pending=None,
            perturbed=done.perturbed,
            statistics=every,
            withheld_statistics=withheld_whole,
            partly_withheld_statistics=withheld_some,
        )


def _perturbed_pointers(results: Sequence[TableResult]) -> List[str]:
    """The pointer of every statistic a profile released with cell perturbation."""
    return [at for each in results for at, _ in each.perturbed]


def _held(
    read: sources.SourceColumns,
    expose_id: str,
    key: Sequence[str],
    extra: Sequence[str],
    grouping: Sequence[str] = (),
) -> sources.SourceColumns:
    """*read* with each record's contributor, and without the columns read only for it.

    A table that declares no contributor key is returned as it is. The key columns, and the
    columns of the grouping a cell perturbation names, are read and never published: the ones no
    profile of the table reads are dropped here. With such a grouping each record's group is kept
    beside its contributor.
    """
    if not key:
        return read
    for name in key:
        for row_index, part in enumerate(read.values[name]):
            if not holding.is_scalar(part):
                # worded as the same value in a column without a key is refused, never the value
                raise ReadRefused(
                    f"column {name!r} row {row_index}: value class "
                    f"'{type(part).__name__}' (FLX-5005)"
                )
    owners = holding.Owners(
        expose_id,
        tuple(holding.owners_of([read.values[name] for name in key])),
        groups=(
            tuple(holding.owners_of([read.values[name] for name in grouping])) if grouping else None
        ),
    )
    values = {name: column for name, column in read.values.items() if name not in extra}
    return replace(read, values=values, owners=owners)


def _held_beside_related(
    reads: Sequence[sources.SourceColumns],
    plans: Sequence[ExposePlan],
    relationships: Sequence[Relationship],
) -> List[sources.SourceColumns]:
    """*reads*, with each small read that a relationship joins to a read held in DuckDB held
    there too (:func:`fluid_build.profiler.sources.held_beside`), so that the relationship's
    statistics are counted where both tables are held. A read is small below the line a file's
    read is held from (:data:`fluid_build.profiler.sources.HOLD_FROM_ROWS`): a larger one that
    stays in Python (a CSV file's, a database table's) is not copied into DuckDB. A small read
    held for one relationship is held for the next as well, so which small reads are held follows
    the order of the relationships; the profile is the same either way."""
    line = sources.HOLD_FROM_ROWS
    at = {plan.expose_id: position for position, plan in enumerate(plans)}
    found = list(reads)
    for each in relationships:
        sides = (at.get(each.parent), at.get(each.child))
        if None in sides or line is None:
            continue
        for one, other in (sides, sides[::-1]):
            assert one is not None and other is not None
            small = found[one].row_count < line
            if small and isinstance(found[other].values, sources.HeldColumns):
                found[one] = sources.held_beside(found[one])
    return found


def _refuse_tier_asks(
    bundles: Optional[Mapping[str, Any]],
    release: confidentiality.Release,
) -> None:
    """Refuse, before any record is read, a coarse or distorted profile beside a bundle: the
    statistics a bundle's block declares are not held to the tier."""
    tier = "coarse" if release.coarse and not release.distorted else "distorted"
    shown = "a coarse" if tier == "coarse" else "a distorted"
    if bundles:
        raise ProfileError(
            f"profile_{tier}_with_bundle_not_in_build",
            f"{shown} profile does not answer a --bundle in this build",
            {"read": "nothing: no record was read", "next": f"leave out --bundle or --tier {tier}"},
        )


_NO_READ = {"read": "nothing: no record was read"}


class _ReadsFrom:
    """Where a profile's records come from when they are not simply read from the sources."""

    def check(
        self,
        contract: Mapping[str, Any],
        expose_ids: Sequence[str],
        withheld: Optional[Mapping[str, FrozenSet[str]]] = None,
    ) -> None:
        """Refuse, before any record is read, what cannot be profiled. *withheld* are the columns
        the contract's privacy block takes out of the profile, by table."""

    def read(
        self,
        exposes: Sequence[ExposeSource],
        names: Sequence[Sequence[str]],
        cwd: Optional[Path],
    ) -> List[sources.SourceColumns]:
        raise NotImplementedError

    def transforms(self) -> Sequence[Mapping[str, str]]:
        """The columns the records had moved, for the block."""
        return ()

    def partial(self) -> Sequence[Tuple[str, str]]:
        """The ``(table, column)`` the profile withholds for being moved in some rows only."""
        return ()

    def shifts(self) -> Sequence[Mapping[str, str]]:
        """The columns the records are moved in, which a statistic pairing two dates reads."""
        return self.transforms()

    def finish(self, built: Dict[str, Any]) -> None:
        """Last say on the built document, before its bytes are formed."""


def _only(read: sources.SourceColumns, names: Sequence[str]) -> sources.SourceColumns:
    return replace(read, values={name: read.values[name] for name in names}, decoded={})


class _RecordedReads(_ReadsFrom):
    """Reads each source once and serves the same records to every profile that asks.

    A profile that needs a column an earlier one did not read gets it read, and kept.
    """

    def __init__(self, contract: Mapping[str, Any]) -> None:
        self.records: Dict[str, sources.SourceColumns] = {}
        #: Whose scales the reads hold a number to.
        self.contract = contract

    def read(
        self,
        exposes: Sequence[ExposeSource],
        names: Sequence[Sequence[str]],
        cwd: Optional[Path],
    ) -> List[sources.SourceColumns]:
        found: List[sources.SourceColumns] = []
        _check_scales(self.contract, exposes)
        for exposed, asked in zip(exposes, names, strict=True):
            have = self.records.get(exposed.expose_id)
            if have is None or not set(asked) <= set(have.values):
                wanted = list(dict.fromkeys([*(have.values if have is not None else ()), *asked]))
                have = sources.read_columns(
                    exposed.source,
                    wanted,
                    table=exposed.table,
                    cwd=cwd,
                    scales=column_scales(self.contract, exposed.expose_id),
                    offsets=exposed.offsets,
                )
                self.records[exposed.expose_id] = have
            found.append(_only(have, asked))
        return found


class _ExactReads(_ReadsFrom):
    """Reads each source whole, exactly as a profile does, and keeps what it read in memory.

    A column the distortion plan reads is read too. The profile of these reads is the one the
    bands compare the released figures to; its document is :attr:`document`.
    """

    def __init__(self, asked: Sequence[Tuple[str, str, str]] = ()) -> None:
        #: The ``(table, column, kind)`` a request asks to be transformed.
        self.asked = tuple(asked)
        self.contract: Mapping[str, Any] = {}
        self.prepared: Optional[distorted.Prepared] = None
        self.records: Dict[str, sources.SourceColumns] = {}
        self.names: Dict[str, Sequence[str]] = {}
        self.document: Dict[str, Any] = {}

    def check(
        self,
        contract: Mapping[str, Any],
        expose_ids: Sequence[str],
        withheld: Optional[Mapping[str, FrozenSet[str]]] = None,
    ) -> None:
        self.contract = contract
        for table, column, _ in self.asked:
            if column in (withheld or {}).get(table, frozenset()):
                raise distorted.DistortedRefused(
                    "profile_request_transform_withheld",
                    f"the request asks column {column!r} of {table!r} to be transformed, and "
                    "the contract's privacy block withholds it, so the profile could not state "
                    "the transform",
                )
        self.prepared = distorted.prepare(contract, expose_ids, asked=self.asked)
        if all(
            each["column"] in (withheld or {}).get(each["table"], frozenset())
            for each in self.prepared.transforms
        ):
            raise distorted.DistortedRefused(
                "profile_distorted_no_transform",
                "every column a rule distorts is one the privacy block withholds, so the "
                "profile has nothing to state as distorted",
            )

    def read(
        self,
        exposes: Sequence[ExposeSource],
        names: Sequence[Sequence[str]],
        cwd: Optional[Path],
    ) -> List[sources.SourceColumns]:
        assert self.prepared is not None
        distorted.check_loadable(
            self.contract,
            {exposed.expose_id: asked for exposed, asked in zip(exposes, names, strict=True)},
            self.prepared,
        )
        found: List[sources.SourceColumns] = []
        _check_scales(self.contract, exposes)
        for exposed, asked in zip(exposes, names, strict=True):
            extra = sorted(self.prepared.reads.get(exposed.expose_id, frozenset()) - set(asked))
            self.records[exposed.expose_id] = sources.read_columns(
                exposed.source,
                [*asked, *extra],
                table=exposed.table,
                cwd=cwd,
                scales=column_scales(self.contract, exposed.expose_id),
                offsets=exposed.offsets,
            )
            self.names[exposed.expose_id] = list(asked)
            found.append(_only(self.records[exposed.expose_id], asked))
        return found

    def shifts(self) -> Sequence[Mapping[str, str]]:
        return () if self.prepared is None else self.prepared.transforms

    def partial(self) -> Sequence[Tuple[str, str]]:
        return () if self.prepared is None else self.prepared.partial


class _MovedReads(_ReadsFrom):
    """The records :class:`_ExactReads` read, moved by the contract's distortion plan."""

    def __init__(self, exact: _ExactReads) -> None:
        self.exact = exact
        self.distances: Optional[distorted.Distances] = None

    def read(
        self,
        exposes: Sequence[ExposeSource],
        names: Sequence[Sequence[str]],
        cwd: Optional[Path],
    ) -> List[sources.SourceColumns]:
        prepared = self.exact.prepared
        assert prepared is not None
        moved = distorted.Distorter(self.exact.contract, prepared).distort(
            {each: self.exact.records[each] for each in prepared.order},
            {each: self.exact.names[each] for each in prepared.order},
        )
        return [
            (
                moved[exposed.expose_id]
                if exposed.expose_id in moved
                else _only(self.exact.records[exposed.expose_id], asked)
            )
            for exposed, asked in zip(exposes, names, strict=True)
        ]

    def transforms(self) -> Sequence[Mapping[str, str]]:
        assert self.exact.prepared is not None
        return self.exact.prepared.transforms

    def partial(self) -> Sequence[Tuple[str, str]]:
        return self.exact.partial()

    def finish(self, built: Dict[str, Any]) -> None:
        assert self.exact.prepared is not None
        self.distances = distorted.bands(built, self.exact.document, self.exact.prepared)
        distorted.place(built, self.distances)


def _query_group_columns(query_plans: "query_rates.QueryPlans", expose_id: str) -> FrozenSet[str]:
    """The columns the formed queries of a table group by (or of any table, where one names none)."""
    return frozenset(
        each.group_by
        for each in query_plans.plans
        if each.group_by is not None and each.reason is None and each.table in (None, expose_id)
    )


def _withheld_children_notes(
    relationships: Sequence[Relationship],
    followed: FrozenSet[Tuple[str, str]],
    withheld_keys: FrozenSet[Tuple[str, str]],
) -> List[Tuple[str, str]]:
    """Why each counted relationship keyed by a withheld key publishes no children per parent.

    *followed* are the keys a history follows, and *withheld_keys* those and the keys counted by
    the keys of a table released whole (:func:`_declare_key_histograms`).
    """
    return [
        (
            f"children per parent of {each.child}({', '.join(each.child_columns)}) to {each.parent}",
            _FOLLOWED_KEY if follows_key(each, followed) else _KEY_COUNTED_BY_TABLE,
        )
        for each in relationships
        if each.counted and follows_key(each, withheld_keys)
    ]


def _fold_key_levels(
    plans: Sequence[ExposePlan],
    reads: Sequence[sources.SourceColumns],
    table_reads: List[sources.SourceColumns],
    keyed: Mapping[Tuple[str, str], Tuple[str, ...]],
    backend: StatisticsBackend,
    coarse: Mapping[str, "_Coarse"],
) -> None:
    """Fold, in place, the keys of a sensitive foreign key past ``maxLevels`` into ``other``.

    The same rule as the levels of a category column (:func:`confidentiality.coarse_levels`): the
    most frequent keys stay, ties by code point, and the records at the others are relabelled.
    A record whose key is none of the published keys is left as it is, and is counted outside.
    """
    for position, (plan, read) in enumerate(zip(plans, reads, strict=True)):
        here = coarse[plan.expose_id]
        values = dict(table_reads[position].values)
        for column in plan.columns:
            levels = keyed.get((plan.expose_id, column.name))
            if levels is None or column.name not in here.sensitive:
                continue
            spelled = [
                _key_spelling(column, raw, row, backend)
                for row, raw in enumerate(read.values[column.name])
            ]
            counts = Counter({level: 0 for level in levels})
            counts.update(text for text in spelled if text is not None and text in counts)
            merged = confidentiality.coarse_levels(counts, here.limits.max_levels)
            if merged is None:
                continue
            names, where = merged
            here.levels[column.name] = tuple(names)
            folded = _FOLDED_KEY if column.domain == NUMBER else confidentiality.OTHER
            values[column.name] = [
                folded if text is not None and where.get(text) == confidentiality.OTHER else raw
                for text, raw in zip(spelled, values[column.name], strict=True)
            ]
        table_reads[position] = replace(table_reads[position], values=values, decoded={})


#: A whole-number key folded into ``other``: no number reads as it, so it is spelled as the level.
_FOLDED_KEY = object()


def _key_spelling(
    column: ColumnPlan, raw: Any, row: int, backend: StatisticsBackend
) -> Optional[str]:
    """The key *raw* of *column* as the referenced table spells it, or ``None`` when unreadable."""
    try:
        value = backend.read_value(column.domain, raw, column=column.name, row_index=row)
    except (ReadRefused, ValueError):
        return None
    return None if value is None else references.spell(value, domain=column.domain)


def _declare_key_histograms(
    contract: Mapping[str, Any],
    plans: Sequence[ExposePlan],
    reads: Sequence[sources.SourceColumns],
    keyed: Mapping[Tuple[str, str], Tuple[str, ...]],
    backend: StatisticsBackend,
    fractional_bits: int,
    held: Mapping[str, FrozenSet[str]],
    spans: Mapping[str, Mapping[str, Sequence[str]]],
    measured: List[Optional[DeclaredBlock]],
    measured_uncovered: List[Tuple[Tuple[str, str], ...]],
    coarse: Optional[Mapping[str, "_Coarse"]] = None,
) -> None:
    """Replace, in place, the block of each table that holds a key histogram.

    The histogram of a key is in the block whatever the records hold, and carries the rows
    outside the keys it counts (:func:`_key_histograms`).
    """
    key_histograms, outside = _key_histograms(plans, reads, keyed, backend)
    for position, plan in enumerate(plans):
        if key_histograms.get(plan.expose_id):
            block, measured_uncovered[position] = _default_block(
                contract,
                plan,
                backend,
                fractional_bits,
                held.get(plan.expose_id, frozenset()),
                spans.get(plan.expose_id),
                key_histograms[plan.expose_id],
                (coarse or {}).get(plan.expose_id),
            )
            if block is not None:
                block = replace(
                    block,
                    statistics=tuple(
                        (
                            replace(each, outside=outside[(plan.expose_id, each.column)])
                            if each.kind == "levelHistogram"
                            and each.group_by is None
                            and each.column in key_histograms[plan.expose_id]
                            else each
                        )
                        for each in block.statistics
                    ),
                )
            measured[position] = block


def _hold_published_cells(
    rates: "query_rates.Measured",
    query_plans: "query_rates.QueryPlans",
    fact_plans: Sequence["facts.FactPlan"],
    tables_doc: Mapping[str, Mapping[str, Any]],
    by_table: Mapping[str, sources.SourceColumns],
    backend: StatisticsBackend,
    fractional_bits: int,
) -> None:
    """Hold each queried table's published column cells beside the facts and queries reading them.

    A column's cells join its table's set check only beside the parts whose texts read it
    (:func:`fluid_build.profiler.query_rates.published_cells`).
    """
    for table in rates.tables:
        named = set(query_plans.columns_of(table)) | {
            column
            for each in fact_plans
            if each.reason is None and each.table == table
            for column in each.columns
        }
        cells = query_rates.published_cells(
            tables_doc.get(table, {}), by_table[table], backend, named, fractional_bits
        )
        rates.fold(table, cells)


def _measured_for_request(
    contract: Mapping[str, Any],
    fact_plans: Sequence["facts.FactPlan"],
    query_plans: "query_rates.QueryPlans",
    plans: Sequence[ExposePlan],
    reads: Sequence[sources.SourceColumns],
    asked: Mapping[str, RequestTable],
    answered: "_Groupings",
    tables_doc: Dict[str, Dict[str, Any]],
    links: Sequence["query_rates.CountedLink"],
    *,
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
    fractional_bits: int,
    row_floor: Optional[int],
    held: Mapping[str, FrozenSet[str]],
    timings: Optional[StageTimings],
    joint: Optional[Mapping[str, FrozenSet[str]]] = None,
) -> Tuple[
    List[Dict[str, Any]],
    Tuple[FactResult, ...],
    Tuple[Tuple[str, str], ...],
    List[Dict[str, Any]],
    Tuple[QueryResult, ...],
]:
    """What only a request measures once the tables are: its facts, queries and column pairs.

    The keyword arguments are what the tables were measured with. Writes each table's ``columnPairs`` into *tables_doc*;
    returns the invariants, the fact results, the lines this adds under Not measured, the
    ``queries`` entries and what became of each query.

    The consumer queries run once, over the one read of each table; a table's queries and facts
    are then checked as one set (:func:`_fact_entries`).
    """
    by_table = {plan.expose_id: read for plan, read in zip(plans, reads, strict=True)}
    with _shared(
        timings,
        "measure",
        lambda: list(
            dict.fromkeys(
                [
                    *(each.table for each in fact_plans if each.reason is None),
                    *(table for table in by_table if query_plans.columns_of(table)),
                ]
            )
        ),
    ):
        rates = query_rates.measure(query_plans, by_table, backend, rule, links)
        _hold_published_cells(
            rates, query_plans, fact_plans, tables_doc, by_table, backend, fractional_bits
        )
        invariants, fact_results, unmeasured = _fact_entries(
            contract, fact_plans, by_table, rule, tallies[0], rates
        )
        query_docs, query_results, query_left = rates.entries(rule, tallies[0])
    left: Tuple[Tuple[str, str], ...] = (*unmeasured, *query_left, *answered.not_measured)
    for plan, read in zip(plans, reads, strict=True):
        table = asked[plan.expose_id]
        with _timed(timings, "measure", plan.expose_id):
            pairs, missing_pairs = ranks.column_pairs(
                table,
                {column.name: column.domain for column in plan.columns},
                read,
                backend,
                rule,
                tallies[0],
                fractional_bits,
                row_floor=row_floor,
                held=held.get(plan.expose_id, frozenset()),
                withheld=dict(plan.withheld),
                sensitive=(joint or {}).get(plan.expose_id, frozenset()),
            )
        if pairs:
            tables_doc[plan.expose_id]["columnPairs"] = pairs
        left = (*left, *missing_pairs)
    return invariants, fact_results, left, query_docs, query_results


def _metric_domains(backend: StatisticsBackend) -> Dict[str, FrozenSet[str]]:
    """The domains each metric the profile forms is defined for."""
    return {
        metric.name: frozenset(metric.domains)
        for metric in backend.metrics()
        if metric.name in _METRICS
    }


def _no_fixed_mean(
    plan: ExposePlan,
    declared: Optional[DeclaredBlock],
    keys: FrozenSet[str],
    grouped_by: FrozenSet[str],
) -> FrozenSet[str]:
    """The number columns of *plan* that take no ``mean/1`` of their own: :func:`_profile_table`'s."""
    domains = {column.name: column.domain for column in plan.columns}
    return (
        _binned_numbers(declared, plan)
        | keys
        | {name for name in grouped_by if domains.get(name) == NUMBER}
    )


def _unread_reasons(
    contract: Mapping[str, Any],
    request: Request,
    relationships: Sequence[Relationship],
    left_out: Sequence[Tuple[str, str, str]],
    matched: Set[int],
) -> Dict[int, str]:
    """Why each listed relationship that names a declared one is not read, by its position."""
    read = {
        (each.child, each.parent, each.child_columns, each.parent_columns) for each in relationships
    }
    names = {(child, name): why for child, name, why in left_out}
    exposes = {
        str(item.get("exposeId")): item
        for item in iter_exposes(dict(contract))
        if item.get("exposeId")
    }
    found: Dict[int, str] = {}
    for position, link in enumerate(request.relationships):
        key = (link.child.table, link.parent.table, link.child.columns, link.parent.columns)
        if position not in matched or key in read:
            continue
        semantics = exposes.get(link.child.table, {}).get("semantics")
        declared = semantics.get("relationships") if isinstance(semantics, Mapping) else None
        reason = "the relationship is not one whose two tables and keys the profile reads"
        for raw in declared if isinstance(declared, list) else ():
            if (
                isinstance(raw, Mapping)
                and raw.get("to") == link.parent.table
                and _column_names(raw.get("fromColumns")) == link.child.columns
                and _column_names(raw.get("toColumns")) == link.parent.columns
            ):
                reason = names.get((link.child.table, str(raw.get("name") or "?")), reason)
                break
        found[position] = reason
    return found


def _refuse_unformable(
    contract: Mapping[str, Any],
    request: Request,
    plans: Sequence[ExposePlan],
    full: Mapping[str, ExposePlan],
    declared: Sequence[Optional[DeclaredBlock]],
    unfiltered: Mapping[str, Optional[DeclaredBlock]],
    uncovered: Sequence[Tuple[Tuple[str, str], ...]],
    relationships: Sequence[Relationship],
    relationships_left_out: Sequence[Tuple[str, str, str]],
    held: Mapping[str, FrozenSet[str]],
    keys: Mapping[str, FrozenSet[str]],
    matched: Set[int],
    fact_plans: Sequence["facts.FactPlan"],
    query_plans: "query_rates.QueryPlans",
    backend: StatisticsBackend,
    fractional_bits: int,
    tier: _TierAsks = _NO_TIER_ASKS,
) -> None:
    """``--strict``: refuse the request when the contract shows an ask of it cannot be formed.

    Nothing is read. Every reason is the one the profile names the ask with once the records
    are read, from the same function, less the reasons only the records decide
    (:func:`~fluid_build.profiler.request.decided_by_records`): a small cell, a column with no
    published span, a value that is not a whole day, a key that names more than one parent, a
    column with no non-null record. The groupings are chosen over tables with no record, which
    changes none of their reasons (a group is a level or a bin the contract fixes).
    """
    from fluid_build.profiler import request as asked_for

    by_plan = {plan.expose_id: plan for plan in plans}
    empty = [
        sources.SourceColumns("", 0, {column.name: [] for column in plan.columns}) for plan in plans
    ]
    answered = _answer_groupings(
        request, plans, empty, declared, unfiltered, relationships, held, backend, fractional_bits,
        tier.joint,
    )  # fmt: skip
    no_mean = {
        plan.expose_id: _no_fixed_mean(
            plan,
            block,
            keys.get(plan.expose_id, frozenset()),
            answered.grouped_by.get(plan.expose_id, frozenset()),
        )
        for plan, block in zip(plans, answered.declared, strict=True)
    }
    found: List[Tuple[str, str]] = list(asked_for.unformed(request))
    found.extend(
        asked_for.contract_unformed(
            request,
            plans=by_plan,
            defaults=unfiltered,
            uncovered={
                plan.expose_id: dict(missing)
                for plan, missing in zip(plans, uncovered, strict=True)
            },
            keys=keys,
            no_mean=no_mean,
            matched=matched,
            unread=_unread_reasons(
                contract, request, relationships, relationships_left_out, matched
            ),
            metric_domains=_metric_domains(backend),
            queries=query_plans,
            coarse=tier.joint,
        )
    )
    found.extend(tier.notes)
    found.extend(answered.not_measured)
    found.extend(_unformed_dates(request, by_plan, held, relationships, tier))
    for table in request.tables:
        domains = {column.name: column.domain for column in by_plan[table.expose_id].columns}
        found.extend(
            ranks.contract_unformed(
                table,
                domains,
                held.get(table.expose_id, frozenset()),
                dict(by_plan[table.expose_id].withheld),
                tier.joint.get(table.expose_id, frozenset()),
            )
        )
    found.extend((f"fact {each.name}", each.reason) for each in fact_plans if each.reason)
    found.extend(_unread_history_asks(request, full))
    found.extend(_unread_date_asks(request, relationships, matched))
    refused = [item for item in dict.fromkeys(found) if not asked_for.decided_by_records(item[1])]
    if refused:
        raise asked_for.refuse_asks(refused)


def _unformed_dates(
    request: Request,
    by_plan: Mapping[str, ExposePlan],
    held: Mapping[str, FrozenSet[str]],
    relationships: Sequence[Relationship],
    tier: _TierAsks,
) -> List[Tuple[str, str]]:
    """Each date and calendar ask the contract rules out: ``(what, reason)``."""
    from fluid_build.profiler import request as asked_for

    found = dates.contract_unformed(
        request,
        by_plan,
        held,
        [each for each in relationships if not each.entity],
        dates.TierDates(tier.joint, tier.shifted),
    )
    for each in relationships:
        if each.entity:
            found.extend(_entity_date_notes(each, asked_for.relationship_dates_asks(request, each)))
    found.extend(calendars.contract_unformed(request, by_plan, held, tier.joint))
    return found


def _unread_history_asks(request: Request, full: Mapping[str, ExposePlan]) -> List[Tuple[str, str]]:
    """Each history ask of a column the privacy block withholds, with the block's reason.

    The same reason the history names the ask with once the records are read.
    """
    found: List[Tuple[str, str]] = []
    for table in request.tables:
        if table.history is None or not table.history.columns:
            continue
        plan = full.get(table.expose_id)
        withheld = dict(plan.withheld) if plan is not None else {}
        found.extend(
            (f"history of {table.expose_id}.{name}", withheld[name])
            for name in table.history.columns
            if name in withheld
        )
    return found


def _date_pair_tables(
    stage: dates.DateStage,
    plans: Sequence[ExposePlan],
    reads: Sequence[sources.SourceColumns],
    blocks: Mapping[str, BundleBlock],
    asked: Mapping[str, RequestTable],
) -> List[Tuple[str, str]]:
    """Write each table's ``datePairs`` into its document; the asks left out, with why."""
    notes: List[Tuple[str, str]] = []
    for plan, read in zip(plans, reads, strict=True):
        if plan.expose_id in blocks:
            continue  # a bundle's profile answers its fidelity block alone
        with _timed(stage.timings, "measure", plan.expose_id):
            pairs, pair_notes = dates.table_date_pairs(stage, plan, read, asked.get(plan.expose_id))
        if pairs:
            stage.tables_doc[plan.expose_id]["datePairs"] = pairs
        notes.extend(pair_notes)
    return notes


def _relationship_dates(
    stage: dates.DateStage,
    relationships: Sequence[Relationship],
    counted_entries: Mapping[int, Tuple[Dict[str, Any], "RelationshipResult"]],
    request: Optional[Request],
    followed: FrozenSet[Tuple[str, str]] = frozenset(),
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    """The ``relationships[]`` entries, each with its dates, structural classes and exposure.

    A relationship the profile counts keeps its counted entry; one only a request asks dates or
    exposure of gets an entry of its own. The asks left out come back with why. Each parent
    table's one counted lifetime is chosen first, over every relationship into it.
    """
    from fluid_build.profiler import request as asked_for

    asks = [
        asked_for.relationship_dates_asks(request, rel) if request is not None else (None, None)
        for rel in relationships
    ]
    # A relationship that reaches an entity forms no dates and no exposure: what it was asked is
    # named, and what is left of it is its children per entity.
    notes = _drop_entity_asks(relationships, asks)
    dates.choose_lifetimes(stage, relationships, [exposure for _, exposure in asks])
    docs: List[Dict[str, Any]] = []
    for position, rel in enumerate(relationships):
        entry = counted_entries[position][0] if position in counted_entries else None
        asked_dates, asked_exposure = asks[position]
        if request is not None and not (asked_dates or asked_exposure or entry is not None):
            continue
        with _timed(stage.timings, "measure", rel.child):
            extras, extra_notes = dates.relationship_extras(
                stage,
                rel,
                dates.RelationshipAsks(
                    asked_dates,
                    asked_exposure,
                    # a relationship withheld whole for the key a history follows says no more of
                    # its parents' children (a structural class does) than its histogram does
                    counted=entry is not None and not follows_key(rel, followed),
                ),
            )
        notes.extend(extra_notes)
        if entry is None and extras:
            entry = _bare_entry(rel)
        if entry is not None:
            docs.append({**entry, **extras})
    return docs, notes


def _drop_entity_asks(
    relationships: Sequence[Relationship], asks: List[Any]
) -> List[Tuple[str, str]]:
    """Name what each relationship that reaches an entity was asked, and leave it nothing to form.

    *asks* holds each relationship's (dates, exposure) asks, and is changed in place.
    """
    notes: List[Tuple[str, str]] = []
    for position, rel in enumerate(relationships):
        if rel.entity:
            notes.extend(_entity_date_notes(rel, asks[position]))
            asks[position] = ((), ())
    return notes


def _bare_entry(rel: Relationship) -> Dict[str, Any]:
    """The ``relationships[]`` entry of a relationship the profile does not count."""
    return {
        "parent": {"table": rel.parent, "columns": list(rel.parent_columns)},
        "child": {"table": rel.child, "columns": list(rel.child_columns)},
        "statistics": [],
    }


#: Why a relationship that reaches an entity forms no dates and no exposure.
_ENTITY_DATES = (
    "a parent here is an entity with a row per version, so a date of a parent is not one date"
)


def _entity_date_notes(
    relationship: Relationship,
    asked: Tuple[
        Optional[Sequence[Tuple[str, str]]], Optional[Sequence[Tuple[str, Optional[str]]]]
    ],
) -> List[Tuple[str, str]]:
    """What a relationship that reaches an entity is asked of dates and exposure, each with why not.

    Without a request (*asked* is ``None, None``) one line says the relationship forms neither.
    The reason is the contract's, so ``--strict`` refuses the same asks with the same words.
    """
    parent, child = relationship.parent, relationship.child
    link = f"{child}({', '.join(relationship.child_columns)}) to {parent}"
    dates_asked, exposure_asked = asked
    if dates_asked is None and exposure_asked is None:
        return [(f"dates and exposure of {link}", _ENTITY_DATES)]
    found = [
        (f"dates {parent}.{first} to {child}.{second} of {link}", _ENTITY_DATES)
        for first, second in dates_asked or ()
    ]
    for start, end in exposure_asked or ():
        span = start if end is None else f"{start} to {end}"
        found.append((f"exposure {parent}.{span} of {link}", _ENTITY_DATES))
    return found


def _unread_date_asks(
    request: Request, relationships: Sequence[Relationship], matched: Set[int]
) -> List[Tuple[str, str]]:
    """The dates and exposure a request asks of a declared relationship the profile does not read.

    A relationship the contract declares and the profile cannot read both sides of (its parent
    is not profiled, its keys are in different domains) has no entry to hold them, and its
    own line (``No children per parent for ...``) says why; each ask is named here.
    """
    read = {
        (each.child, each.parent, each.child_columns, each.parent_columns) for each in relationships
    }
    found: List[Tuple[str, str]] = []
    for position, link in enumerate(request.relationships):
        if position not in matched:
            continue  # not declared: the request's own line says so
        if (link.child.table, link.parent.table, link.child.columns, link.parent.columns) in read:
            continue
        where = (
            f"{link.child.table}({', '.join(link.child.columns)}) to "
            f"{link.parent.table}({', '.join(link.parent.columns)})"
        )
        reason = "the relationship is not one whose two tables and keys the profile reads"
        for pair in link.dates:
            found.append(
                (
                    f"dates {link.parent.table}.{pair.parent} to {link.child.table}.{pair.child} "
                    f"of {where}",
                    reason,
                )
            )
        for lifetime in link.exposure:
            span = lifetime.start if lifetime.end is None else f"{lifetime.start} to {lifetime.end}"
            found.append((f"exposure {link.parent.table}.{span} of {where}", reason))
    return found


def _with_asks(relationship: Relationship, request: Request) -> Relationship:
    """*relationship* with what the request asks of it (:func:`request.relationship_asks`)."""
    from fluid_build.profiler import request as asked_for

    counted, group_by, linked = asked_for.relationship_asks(request, relationship)
    return replace(relationship, counted=counted, group_by=group_by, linked=linked)


@dataclass
class _Groupings:
    """The grouped statistics a request asks for, formed before any table is measured.

    ``declared`` are the tables' blocks with the two-way statistics of ``cliqueColumns`` and
    the child histograms grouped through a link added, ``relationship_groupings`` each counted
    relationship's parent groupings (by its position), ``grouped_by`` the columns of each
    table a grouping uses, and ``not_measured`` each grouping the profile does not hold, with
    why.
    """

    declared: Sequence[Optional[DeclaredBlock]] = ()
    relationship_groupings: Dict[int, List[Tuple[str, Grouping]]] = field(default_factory=dict)
    grouped_by: Dict[str, FrozenSet[str]] = field(default_factory=dict)
    not_measured: List[Tuple[str, str]] = field(default_factory=list)


def _answer_groupings(
    request: Request,
    plans: Sequence[ExposePlan],
    reads: Sequence[sources.SourceColumns],
    declared: Sequence[Optional[DeclaredBlock]],
    structures: Mapping[str, Optional[DeclaredBlock]],
    relationships: Sequence[Relationship],
    held: Mapping[str, FrozenSet[str]],
    backend: StatisticsBackend,
    fractional_bits: int,
    sensitive: Optional[Mapping[str, FrozenSet[str]]] = None,
) -> _Groupings:
    """Form the groupings a request asks for, from the one read of each table.

    *structures* are the tables' default blocks, which hold each column's public levels and
    bins. Everything here is chosen from them and from the contract; the records only say
    which group each row is in. A grouping a column's structure does not allow is named in
    ``not_measured`` with the reason.
    """
    sensitive = sensitive or {}
    by_expose = {plan.expose_id: (plan, read) for plan, read in zip(plans, reads, strict=True)}
    domains = {
        plan.expose_id: {column.name: column.domain for column in plan.columns} for plan in plans
    }
    added: Dict[str, List[DeclaredStatistic]] = {}
    grouped_by: Dict[str, Set[str]] = {}
    result = _Groupings()
    for plan, read in zip(plans, reads, strict=True):
        table = request.table(plan.expose_id)
        if table is None or not table.clique_columns:
            continue
        found, missing = grouped.pair_statistics(
            table,
            domains[plan.expose_id],
            read,
            structures.get(plan.expose_id),
            backend=backend,
            fractional_bits=fractional_bits,
            held=held.get(plan.expose_id, frozenset()),
            withheld=dict(plan.withheld),
            sensitive=sensitive.get(plan.expose_id, frozenset()),
        )
        added.setdefault(plan.expose_id, []).extend(found)
        result.not_measured.extend(missing)
    for position, each in enumerate(relationships):
        spelled = f"{each.child}({', '.join(each.child_columns)}) to {each.parent}"
        if each.counted and each.group_by:
            wanted_by, unstable = _without_sensitive(
                each,
                *_stable_names(each, each.group_by),
                sensitive.get(each.parent, frozenset()),
                domains[each.parent],
            )
            chosen, missing = grouped.parent_groupings(
                wanted_by,
                parent=each.parent,
                domains=domains[each.parent],
                read=by_expose[each.parent][1],
                structures=structures.get(each.parent),
                backend=backend,
                fractional_bits=fractional_bits,
                withheld=dict(by_expose[each.parent][0].withheld),
            )
            result.relationship_groupings[position] = chosen
            grouped_by.setdefault(each.parent, set()).update(name for name, _ in chosen)
            result.not_measured.extend(
                (f"children per parent of {spelled} {what}", why)
                for what, why in [*missing, *unstable]
            )
        for column, parent_column in each.linked:
            made = _linked_statistic(
                each,
                column,
                parent_column,
                by_expose,
                domains,
                structures,
                backend,
                fractional_bits,
                sensitive,
            )
            what = f"{column} of {each.child} grouped by {each.parent}.{parent_column}"
            if isinstance(made, str):
                result.not_measured.append((what, made))
                continue
            added.setdefault(each.child, []).append(made)
            grouped_by.setdefault(each.parent, set()).add(parent_column)
    result.declared = [
        (
            replace(found, statistics=(*found.statistics, *added.get(plan.expose_id, ())))
            if found is not None
            else None
        )
        for plan, found in zip(plans, declared, strict=True)
    ]
    result.grouped_by = {expose: frozenset(names) for expose, names in grouped_by.items()}
    return result


#: Why a parent column is no grouping through a relationship that reaches an entity.
_UNSTABLE = (
    "an entity's versions may disagree on it: the contract declares no dependency from the "
    "natural entity that makes it stable per entity"
)


def _stable_names(
    relationship: Relationship, names: Sequence[str]
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """The parent columns in *names* a grouping may use, and each one that may not, with why.

    A parent is an entity where the relationship reaches one, and its versions are in one group
    only when they agree on the column, which the contract says for the columns a dependency from
    the natural entity makes stable. Any other column of a parent that is a row is a grouping.
    """
    if not relationship.entity:
        return list(names), []
    kept = [name for name in names if name in relationship.stable]
    return kept, [
        (f"grouped by {relationship.parent}.{name}", f"{name}: {_UNSTABLE}")
        for name in names
        if name not in relationship.stable
    ]


def _without_sensitive(
    relationship: Relationship,
    names: List[str],
    unstable: List[Tuple[str, str]],
    sensitive: FrozenSet[str],
    domains: Mapping[str, str],
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """The parent columns in *names* a coarse profile may group by, and each one it may not.

    A parent column the profile holds that is sensitive is no grouping: the size of each group is
    a count of that column. It is added, with why, to the *unstable* columns already left out.
    """
    coarse = [name for name in names if name in sensitive and name in domains]
    return (
        [name for name in names if name not in coarse],
        [
            *unstable,
            *(
                (f"grouped by {relationship.parent}.{name}", grouped.COARSE_GROUPED)
                for name in coarse
            ),
        ],
    )


def _coarse_link(
    relationship: Relationship,
    column: str,
    parent_column: str,
    by_expose: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    domains: Mapping[str, Mapping[str, str]],
    sensitive: Mapping[str, FrozenSet[str]],
) -> Optional[str]:
    """Why a coarse profile forms no histogram of *column* grouped by a sensitive *parent_column*.

    ``None`` when the parent column is not sensitive. The privacy block's reason for a column it
    withholds is the one named.
    """
    child, parent = relationship.child, relationship.parent
    if parent_column not in sensitive.get(parent, frozenset()):
        return None
    for name, table in ((column, child), (parent_column, parent)):
        if name not in domains[table]:
            return f"{name}: {grouped.not_read(name, dict(by_expose[table][0].withheld))}"
    return (
        grouped.COARSE_JOINT
        if column in sensitive.get(child, frozenset())
        else grouped.COARSE_GROUPED
    )


def _linked_statistic(
    relationship: Relationship,
    column: str,
    parent_column: str,
    by_expose: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    domains: Mapping[str, Mapping[str, str]],
    structures: Mapping[str, Optional[DeclaredBlock]],
    backend: StatisticsBackend,
    fractional_bits: int,
    sensitive: Mapping[str, FrozenSet[str]],
) -> Union[DeclaredStatistic, str]:
    """The histogram of a child column grouped by a parent column through *relationship*.

    The groups are the parent column's levels, which the contract declares: a parent column
    whose values are not public levels is not a grouping, and the reason is returned instead.
    A child row is in the group of the parent row its key reaches, and in none when it reaches
    none (:func:`grouped.link_assignment`).
    """
    child, parent = relationship.child, relationship.parent
    coarse = _coarse_link(relationship, column, parent_column, by_expose, domains, sensitive)
    if coarse is not None:
        return coarse
    if relationship.entity and parent_column not in relationship.stable:
        return f"{parent_column}: {_UNSTABLE}"
    base = grouped.histogram_of(structures.get(child), column)
    by = grouped.histogram_of(structures.get(parent), parent_column)
    if column not in domains[child]:
        return f"{column}: {grouped.not_read(column, dict(by_expose[child][0].withheld))}"
    if base is None:
        return (
            f"{column}: it has no public levels or bins: it is neither an enum(...) or a "
            "boolean column nor a number whose validationRules declare both ends of a range, nor "
            "a date or a timestamp"
        )
    if parent_column not in domains[parent]:
        withheld = dict(by_expose[parent][0].withheld)
        return f"{parent_column}: {grouped.not_read(parent_column, withheld)}"
    if by is None or by.kind != "levelHistogram":
        return (
            f"{parent_column}: a group is keyed by the parent column's value, and only the "
            "levels an enum(...) or a boolean column declares are public"
        )
    if not set(relationship.child_columns) <= set(domains[child]) or not set(
        relationship.parent_columns
    ) <= set(domains[parent]):
        return "a key column of the relationship is not a column the profile holds"
    parent_read = by_expose[parent][1]
    held = _held_link(relationship, parent_column, by, by_expose, domains, fractional_bits)
    if held is not None:
        assigned: Sequence[Optional[str]] = held.assigned()
    else:
        parent_groups = grouped.assignment(
            by,
            domains[parent][parent_column],
            parent_read.values[parent_column],
            name=parent_column,
            backend=backend,
            fractional_bits=fractional_bits,
        )
        assigned = grouped.link_assignment(
            _keys(by_expose[child], relationship.child_columns, backend),
            _keys(by_expose[parent], relationship.parent_columns, backend),
            parent_groups,
        )
    return grouped.child_groupings(
        base,
        by,
        parent=parent,
        parent_column=parent_column,
        parent_columns=relationship.parent_columns,
        child_columns=relationship.child_columns,
        assigned=assigned,
        held=held,
    )


def _held_link(
    relationship: Relationship,
    parent_column: str,
    by: DeclaredStatistic,
    by_expose: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    domains: Mapping[str, Mapping[str, str]],
    fractional_bits: int,
) -> Optional["_duck_related.HeldGroup"]:
    """The groups of a link as SQL over the child's held read, or ``None`` to form them in
    Python (:func:`fluid_build.profiler._duck_related.link_group`)."""
    child_read, parent_read = by_expose[relationship.child][1], by_expose[relationship.parent][1]
    if not (
        isinstance(child_read.values, sources.HeldColumns)
        and isinstance(parent_read.values, sources.HeldColumns)
    ):
        return None
    parent_group = grouped.held_assignment(
        by,
        domains[relationship.parent][parent_column],
        parent_read,
        name=parent_column,
        fractional_bits=fractional_bits,
    )
    if parent_group is None:
        return None
    return _duck_related.link_group(
        child_read.values,
        relationship.child_columns,
        domains[relationship.child],
        parent_read.values,
        relationship.parent_columns,
        domains[relationship.parent],
        parent_group,
    )


def _plan_facts(contract: Mapping[str, Any], request: Request) -> List[facts.FactPlan]:
    """What each requested fact needs, decided from the contract before any record is read.

    A fact whose table or rule the contract does not hold refuses the profile; one that
    cannot be measured on a table's records comes back with its reason.
    """
    planned: List[facts.FactPlan] = []
    for each in request.facts:
        try:
            planned.append(facts.plan_fact(contract, each.name, each.table, each.rule))
        except facts.FactRefused as exc:
            raise _fact_refusal(exc) from None
    return planned


def _fact_refusal(exc: "facts.FactRefused") -> ProfileError:
    return ProfileError(
        "profile_request_" + exc.event.replace("-", "_"),
        str(exc),
        (
            {
                "written": "nothing",
                "next": "write the request again with `fluxsim init` for this contract",
            }
            if exc.event.startswith(("fact-table", "fact-rule", "fact-name"))
            else {
                "written": "nothing",
                "next": "the records and the contract disagree: fix either, then profile",
            }
        ),
    )


def _joined(plan: ExposePlan, more: ExposePlan) -> Tuple[ColumnPlan, ...]:
    """The columns of *plan*, then those of *more* it does not hold."""
    held = {column.name for column in plan.columns}
    return (*plan.columns, *(column for column in more.columns if column.name not in held))


def _read_names(
    plan: ExposePlan,
    fact_plans: Sequence["facts.FactPlan"],
    query_plans: "query_rates.QueryPlans",
    history_plan: Optional[ExposePlan] = None,
) -> List[str]:
    """The columns of a table to read: those profiled, then those only a fact, a query or a
    history reads.

    A column read for a fact, a query or a history alone is read and never profiled: reading is
    not publishing.
    """
    names = [column.name for column in _joined(plan, history_plan or plan)]
    for each in fact_plans:
        if each.table == plan.expose_id:
            names.extend(name for name in each.columns if name not in names)
    names.extend(name for name in query_plans.columns_of(plan.expose_id) if name not in names)
    if not names and plan.expose_id in query_plans.schema:
        # a table listed with no column and no answerable query is still read for its records'
        # number: one column, never profiled
        names = [name for name, _ in query_plans.schema[plan.expose_id].columns[:1]]
    return names


#: The levels of a fact's histogram: the rows that do not satisfy it, then those that do.
_FACT_LEVELS = ["false", "true"]


def _fact_entries(
    contract: Mapping[str, Any],
    fact_plans: Sequence["facts.FactPlan"],
    reads: Mapping[str, sources.SourceColumns],
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    rates: Optional["query_rates.Measured"] = None,
) -> Tuple[List[Dict[str, Any]], Tuple[FactResult, ...], List[Tuple[str, str]]]:
    """The ``invariants`` entries of the facts measured, how each fared, and those not measured.

    A fact's two counts, the covered rows that do not and do satisfy its rule, are two
    cells of one histogram and pass the output checks as cells do: a cell of fewer than the
    minimum or a zero where zeros are disclosive is withheld, and either cell withheld
    withholds the whole group, since the other cell and the table's published row count would
    give it back. Published counts are rounded as other counts are.

    The facts of one table are then checked together, on the exact counts of every
    combination of their states (:func:`disclosure.suppress_differencing`): a fact whose
    counts, with the other facts' and the table's row count, would give back a small or a
    disclosive zero cell is withheld too, under ``D``. A withheld fact whose rule has a
    ``when`` writes the band of a statistic of unknown size, ``min`` 0 and no ``max``: the
    band of the rows it covers would give their number back, for another fact's ``when``
    to difference against.
    """
    unmeasured: List[Tuple[str, str]] = []
    measured: List[facts.FactPlan] = []
    states: Dict[str, bytes] = {}
    for each in fact_plans:
        if each.reason is not None:
            unmeasured.append((f"fact {each.name}", each.reason))
            continue
        read = reads[each.table]
        try:
            states[each.name] = facts.fact_states(
                contract, each, {name: read.values[name] for name in each.columns}
            )
        except facts.FactRefused as exc:
            raise _fact_refusal(exc) from None
        measured.append(each)
    cells = {
        each.name: [states[each.name].count(facts.FAILS), states[each.name].count(facts.HOLDS)]
        for each in measured
    }
    refused: Dict[str, Optional[disclosure.Verdict]] = {}
    for each in measured:
        verdicts = [_checked_cell(count, rule) for count in cells[each.name]]
        refused[each.name] = next((verdict for verdict in verdicts if not verdict.published), None)
    covers_all: Dict[str, bool] = {}
    queried = list(rates.tables) if rates is not None else []
    for table in dict.fromkeys([*(each.table for each in measured), *queried]):
        on_table = [each for each in measured if each.table == table]
        together = facts.states_together(contract, on_table) if on_table else None
        for each in on_table:
            assert together is not None
            covers_all[each.name] = not together({each.name: facts.NOT_COVERED})
        withheld: Iterable[str]
        if rates is not None and rates.has_table(table):
            # the table's queries are members of the same set as its facts
            names = [each.name for each in on_table]
            passed = {name for name in names if refused[name] is None}
            columns = {each.name: frozenset(each.columns) for each in on_table}
            withheld = rates.check_table(table, names, states, passed, together, rule, columns)
        elif on_table:
            assert together is not None
            withheld = _differenced(on_table, states, refused, rule, together)
        else:
            withheld = []
        for name in withheld:
            refused[name] = disclosure.Verdict(
                disclosure.SECONDARY,
                "with the other facts of its table it would give back a small cell",
            )
    entries: List[Dict[str, Any]] = []
    results: List[FactResult] = []
    for each in measured:
        counts = cells[each.name]
        total = sum(counts)
        verdict = refused[each.name]
        group: Dict[str, Any]
        band = disclosure.sample_size(total, rule)
        if verdict is None:
            tally[disclosure.FREE] += 1
            group = {
                "group": "",
                "status": disclosure.FREE,
                "k": disclosure.round_count(total, rule),
                "levelCounts": [disclosure.round_count(count, rule) for count in counts],
            }
            results.append(FactResult(each.name, True))
        else:
            tally[verdict.status] += 1
            group = {"group": "", "status": disclosure.WITHHELD}
            results.append(FactResult(each.name, False, verdict.status))
            if not covers_all[each.name]:
                band = {"min": 0}
        entries.append(
            {
                "name": each.name,
                "statistics": [
                    {
                        "definition": "levelHistogram/1",
                        "sampleSize": band,
                        "disclosure": rule.name,
                        "levels": list(_FACT_LEVELS),
                        "groups": [group],
                    }
                ],
            }
        )
    return entries, tuple(results), unmeasured


def _differenced(
    plans: Sequence["facts.FactPlan"],
    states: Mapping[str, bytes],
    refused: Mapping[str, Optional[disclosure.Verdict]],
    rule: disclosure.DisclosureRule,
    together: "facts.StatesTogether",
) -> List[str]:
    """The facts of one table that passed their own checks and are withheld against differencing.

    One pass over the rows counts every combination of the facts' states, which is the
    grouped count ``GROUP BY`` the facts' states would give, whatever the number of facts.
    """
    names = [each.name for each in plans]
    passed = [at for at, name in enumerate(names) if refused[name] is None]
    if not passed:
        return []
    combinations: "Counter[Tuple[int, ...]]" = Counter(
        zip(*(states[name] for name in names), strict=True)
    )
    position = {name: at for at, name in enumerate(names)}

    def factors(order: Sequence[int]) -> disclosure.Factors:
        return [
            (tuple(position[name] for name in members), allowed)
            for members, allowed in together.factors([names[at] for at in order])
        ]

    withheld = disclosure.suppress_differencing(combinations, passed, rule, factors, facts.STATES)
    return [names[at] for at in sorted(withheld)]


def _checked_cell(count: int, rule: disclosure.DisclosureRule) -> disclosure.Verdict:
    """One cell of a fact's counts: its size, then the rounding."""
    verdict = disclosure.check_count(count, rule)
    return disclosure.check_rounding(count, rule) if verdict.published else verdict


#: A date as a CSV, a JSON slice or a text column writes one: exactly ``YYYY-MM-DD``.
_DATE_TEXT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")


def _dates_read(plan: ExposePlan, read: sources.SourceColumns) -> sources.SourceColumns:
    """*read*, with each ``YYYY-MM-DD`` text of a column the contract types ``date`` as that day.

    A CSV holds every value as text, and the registry reads a timestamp only from
    RFC 3339 with an offset (FLX-5022), so a ``date`` column read from a CSV was refused
    where Parquet's, which arrives as a date, was read. The text is read strictly, as
    the contract's type says: exactly ``YYYY-MM-DD`` and a real calendar day becomes that
    day's midnight in UTC, as a date from a Parquet file or a database does
    (:func:`sources.midnight_utc`). Any other value goes on as it came, for the reader to
    read or refuse: DuckDB's own date reader is not used, because it reads ``infinity``
    and ``epoch`` as dates and drops a time of day.
    """
    days = [column.name for column in plan.columns if column.date]
    if not days:
        return read
    if isinstance(read.values, sources.HeldColumns):
        # A DATE or TIMESTAMP column arrives as RFC 3339 already, and stays where it is held;
        # a column of any other type can hold a YYYY-MM-DD text, so it is converted as before.
        texts = [
            name for name in days if read.values.types.get(name) not in sources.HELD_AS_INSTANTS
        ]
        if not texts:
            return read
        return replace(read, values=read.values.converting({name: _as_day for name in texts}))
    values = dict(read.values)
    for name in days:
        values[name] = [_as_day(value) for value in read.values[name]]
    return replace(read, values=values)


def _as_day(value: Any) -> Any:
    if isinstance(value, str) and _DATE_TEXT.match(value):
        try:
            return sources.midnight_utc(date.fromisoformat(value))
        except ValueError:  # not a calendar day: the reader refuses it as written
            return value
    return value


def _declared_relationships(
    contract: Mapping[str, Any],
    plans: Sequence[ExposePlan],
    blocks: Mapping[str, BundleBlock],
    wanted: Optional[Callable[[str, str, Tuple[str, ...], Tuple[str, ...]], bool]] = None,
) -> Tuple[List[Relationship], List[Tuple[str, str, str]]]:
    """The ``semantics.relationships`` this profile counts children per parent for.

    With *wanted* (a request's test) only the declared relationships it accepts are considered.

    A relationship is counted when the profile reads both its exposes, without a bundle
    (a bundle's profile answers its block alone), and both keys are columns it reads in
    one domain each, pair by pair. One whose target declares a validity window is counted
    only when it reaches an entity (:func:`_entity_stable`), one parent per entity and not
    one per version; any other into a window is not, a parent there having a row per
    version. Every other is returned with why, never guessed at. Both come in the contract's order, whatever order the call names the
    exposes in, so the document's bytes do not depend on it.
    """
    from fluid_build.data_rules._model import declares_validity_window

    exposes = {
        str(item.get("exposeId")): item
        for item in iter_exposes(dict(contract))
        if item.get("exposeId")
    }
    planned = {plan.expose_id: plan for plan in plans}
    counted: List[Relationship] = []
    left_out: List[Tuple[str, str, str]] = []
    for plan in (planned[expose_id] for expose_id in exposes if expose_id in planned):
        semantics = exposes[plan.expose_id].get("semantics")
        declared = semantics.get("relationships") if isinstance(semantics, Mapping) else None
        for raw in declared if isinstance(declared, list) else ():
            if not isinstance(raw, Mapping):
                continue
            name, target = str(raw.get("name") or "?"), raw.get("to")
            child_columns = _column_names(raw.get("fromColumns"))
            parent_columns = _column_names(raw.get("toColumns"))
            if wanted is not None and not wanted(
                plan.expose_id, str(target), child_columns, parent_columns
            ):
                continue
            reason: Optional[str] = None
            stable: Optional[FrozenSet[str]] = None
            if not isinstance(target, str) or target not in planned:
                reason = "its target is not profiled in this call: profile both exposes together"
            elif plan.expose_id in blocks or target in blocks:
                reason = "a profile that answers a bundle answers its fidelity block alone"
            elif (
                declares_validity_window(exposes[target])
                and (stable := _entity_stable(exposes[target], parent_columns)) is None
            ):
                reason = (
                    "its target declares a validity window and its toColumns are not the "
                    "target's natural entity, so a parent has a row per version"
                )
            elif not child_columns or len(child_columns) != len(parent_columns):
                reason = "its fromColumns and toColumns are not two lists of one length"
            else:
                reason = _keys_unread(plan, planned[target], child_columns, parent_columns)
            if reason is not None:
                left_out.append((plan.expose_id, name, reason))
            else:
                counted.append(
                    Relationship(
                        plan.expose_id,
                        name,
                        str(target),
                        child_columns,
                        parent_columns,
                        entity=stable is not None,
                        stable=stable or frozenset(),
                    )
                )
    return counted, left_out


def _entity_stable(
    expose: Mapping[str, Any], parent_columns: Sequence[str]
) -> Optional[FrozenSet[str]]:
    """The columns stable per entity, when *parent_columns* are exactly the natural entity of *expose*.

    ``None`` when the table's validity window is not well formed, or its natural entity is not
    the columns named (a relationship that does not reach an entity,
    RFC-versioned-relationships section 2). The columns are those a ``dependency`` from the
    entity makes stable (every version of an entity agrees on them), and the entity's own.
    """
    from fluid_build.data_rules._model import stable_columns
    from fluid_build.forge_datamodel.semantics_builder import version_window

    semantics = expose.get("semantics")
    window = version_window(semantics) if isinstance(semantics, Mapping) else None
    if window is None or tuple(parent_columns) != (window.key,):
        return None
    return stable_columns(expose, (window.key,)) | {window.key}


def _column_names(value: Any) -> Tuple[str, ...]:
    """The column names a relationship lists; none unless *value* is a list."""
    return tuple(str(each) for each in value) if isinstance(value, list) else ()


def _keys_unread(
    child: ExposePlan,
    parent: ExposePlan,
    child_columns: Sequence[str],
    parent_columns: Sequence[str],
) -> Optional[str]:
    """Why two keys cannot be matched as read, or ``None`` when every pair can be."""
    child_domains = {column.name: column.domain for column in child.columns}
    parent_domains = {column.name: column.domain for column in parent.columns}
    for mine, theirs in zip(child_columns, parent_columns, strict=True):
        if mine not in child_domains or theirs not in parent_domains:
            return f"key column {mine!r} or {theirs!r} is not one fluid profile reads"
        if child_domains[mine] != parent_domains[theirs]:
            return f"key columns {mine!r} and {theirs!r} are read in different domains"
    return None


def _key_columns(relationships: Sequence[Relationship]) -> Dict[str, FrozenSet[str]]:
    """The foreign-key columns of each child: their ``distinctCount`` is withheld.

    A foreign key's distinct values are the parents that have a child, so beside the
    parent's row count it would give the parents with none, a cell of the histogram.
    """
    found: Dict[str, Set[str]] = {}
    for each in relationships:
        found.setdefault(each.child, set()).update(each.child_columns)
    return {child: frozenset(columns) for child, columns in found.items()}


def _relationship_keys(relationships: Sequence[Relationship]) -> Dict[str, FrozenSet[str]]:
    """The key columns of every counted relationship, both sides, by expose.

    They take no default statistic: a key's own histogram or quantile counts each key's
    rows, and the child key's rows are each parent's children, so beside children per
    parent it would give a parent's count back. Their children per parent describe them.
    """
    found: Dict[str, Set[str]] = {}
    for each in relationships:
        found.setdefault(each.child, set()).update(each.child_columns)
        found.setdefault(each.parent, set()).update(each.parent_columns)
    return {expose: frozenset(columns) for expose, columns in found.items()}


def _edge_counted(declared: Optional[DeclaredBlock]) -> FrozenSet[str]:
    """The columns a statistic counts records at the edges of, or groups by."""
    if declared is None:
        return frozenset()
    found = set()
    for statistic in declared.statistics:
        if statistic.kind in _EDGE_KINDS:
            found.add(statistic.column)
        if statistic.group_by is not None:
            found.add(statistic.group_by)
    return frozenset(found)


def _keys_not_counted_at_edges(
    relationships: Sequence[Relationship],
    left_out: Sequence[Tuple[str, str, str]],
    edges: Mapping[str, FrozenSet[str]],
) -> Tuple[List[Relationship], List[Tuple[str, str, str]]]:
    """*relationships* less any whose key a statistic still counts at its edges.

    The default blocks leave every key out, so none should be; one that is would give
    each parent's children beside the histogram, and is named and left out instead.
    """
    kept: List[Relationship] = []
    out = list(left_out)
    for each in relationships:
        if set(each.child_columns) & edges.get(each.child, frozenset()) or set(
            each.parent_columns
        ) & edges.get(each.parent, frozenset()):
            out.append((each.child, each.name, "a key column is counted at its edges"))
        else:
            kept.append(each)
    return kept, out


#: Why children per entity are not counted where the entity is also a counted foreign key.
_ENTITY_IS_A_COUNTED_KEY = (
    "its target's natural entity is the foreign key of a relationship this profile counts, and "
    "the entities it counts beside that relationship's parents would give the parents with no "
    "version back"
)


def counts_the_entity(
    counted_keys: Iterable[Tuple[str, Sequence[str]]], table: str, entity: Sequence[str]
) -> bool:
    """Whether a counted relationship's key on *table* holds every column of *entity*.

    Its distinct tuples are then at least the entities, each version of an entity holding one
    tuple when the other columns are stable, so its children per parent and the entity count
    together give its childless bin back, whatever other columns the key also holds.
    """
    wanted = set(entity)
    return any(child == table and wanted <= set(columns) for child, columns in counted_keys)


def _entities_beside_counted_keys(
    relationships: Sequence[Relationship],
    left_out: Sequence[Tuple[str, str, str]],
) -> Tuple[List[Relationship], List[Tuple[str, str, str]]]:
    """*relationships* less any that counts the entities of a table whose entity is a counted key.

    Children per entity count one parent per entity of the target, so they state the number of
    entities. Where the target's entity is itself the foreign key of a counted relationship, that
    number is the distinct count of the key :func:`_key_columns` withholds: beside that
    relationship's parents it gives back the parents with no version, a cell of its histogram.
    Such a relationship is named and left out; the choice reads the contract alone. A counted
    key that holds the entity among more columns counts no fewer distinct tuples than there are
    entities, so it is a counted key of the entity too (:func:`counts_the_entity`).
    """
    counted_keys = {(each.child, tuple(each.child_columns)) for each in relationships}
    kept: List[Relationship] = []
    out = list(left_out)
    for each in relationships:
        if each.entity and counts_the_entity(counted_keys, each.parent, each.parent_columns):
            out.append((each.child, each.name, _ENTITY_IS_A_COUNTED_KEY))
        else:
            kept.append(each)
    return kept, out


def _children_per_parent(
    relationship: Relationship,
    tables: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
    fractional_bits: int,
    groupings: Sequence[Tuple[str, Grouping]] = (),
    timings: Optional[StageTimings] = None,
    followed: FrozenSet[Tuple[str, str]] = frozenset(),
) -> Tuple[Dict[str, Any], RelationshipResult]:
    """The ``relationships[]`` entry of one relationship, its time counted for its child."""
    with _timed(timings, "measure", relationship.child):
        return _children_counted(
            relationship, tables, backend, rule, tallies, fractional_bits, groupings, timings,
            followed,
        )  # fmt: skip


def _children_counted(
    relationship: Relationship,
    tables: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
    fractional_bits: int,
    groupings: Sequence[Tuple[str, Grouping]],
    timings: Optional[StageTimings],
    followed: FrozenSet[Tuple[str, str]] = frozenset(),
) -> Tuple[Dict[str, Any], RelationshipResult]:
    """The ``relationships[]`` entry of one relationship: a histogram with the parent as unit.

    Each parent row counts once, by the child rows whose key equals its own, compared as
    the registry reads both (a parent whose key is null, like a child's null key, matches
    none). Where the relationship reaches an entity of a versioned table, each entity counts
    once, not each version: the parents are the table's distinct non-null keys. The counts go through the output check for counts at edges in a call of their
    own, as ``check_edge_counts`` documents for a relationship's count of children, and
    are spelled as a column's histogram is.

    A request's *groupings* (request format 1-2-0, PROFILE-SPEC format 1-4-0) are the parent
    columns the same histogram is asked grouped by: each parent counts in the group of its
    value, and a parent whose value is null in none. Every statistic of the relationship goes
    through the one call, so the output check sees the partition the groups share, and the
    audit of withheld cells runs group by group, on the parents and children of each.

    A relationship whose key a history follows (*followed*, which the plan decides: see
    :func:`fluid_build.profiler.history.followed_columns`) is written withheld whole before any
    count is read: the cells of that history are floors on the children of each parent, which the
    cells of this histogram would give back, so none of its statistics is published, whatever the
    counts. So is one whose key a level histogram counts by the keys of a table released whole
    (:func:`fluid_build.profiler.references.key_levels`): *followed* holds both kinds of key.
    """
    if follows_key(relationship, followed):
        return _children_withheld(relationship, groupings, rule, tallies)
    encode = backend.encoder(fractional_bits)
    statistic = DeclaredStatistic(
        identifier="marginalHistogram/1",
        kind="marginalHistogram",
        column=f"{relationship.child}.{relationship.name}",
        group_by=None,
        shape={"bins": [str(edge) for edge in CHILDREN_EDGES]},
        columns=(),
        read_as={},
        edges=tuple(encode(Fraction(edge)) for edge in CHILDREN_EDGES),
    )
    found = _children_held(relationship, tables, backend, fractional_bits, groupings, statistic)
    if found is None:
        found = _children_listed(
            relationship, tables, backend, fractional_bits, groupings, statistic
        )
    formed, audits, records = found
    try:
        with _timed(timings, "check", relationship.child):
            decisions = backend.check_edge_counts(
                [_edge_statistic(each, measured, rule) for each, measured in formed],
                total=_column_total(*formed[0]),
                minimum_cell=rule.minimum_cell,
                zeros_disclosive=rule.zeros_disclosive,
                round_count=lambda count: disclosure.round_count(count, rule),
            )
    except ValueError as exc:
        raise ProfileError(
            "profile_edge_counts_refused",
            f"the children per parent of {statistic.column} cannot describe one set of "
            f"parents: {exc}",
            {"written": "nothing", "next": "report this: the output check refused its input"},
        ) from None
    entries: List[Dict[str, Any]] = []
    for (each, measured), decision, audit in zip(formed, decisions, audits, strict=True):
        for group in measured.groups:
            children, unkeyed = audit[group.key]
            decision = _audited_children(decision, group, children, unkeyed, rule)
        entries.append(
            _declared_entry(
                each, measured, rule, tallies, fractional_bits, decision, records=records
            )
        )
    (group,) = entries[0]["groups"]
    if group["status"] == disclosure.FREE:
        shown = tuple(count is not None for count in group["binCounts"])
    else:
        shown = (False,) * (len(CHILDREN_EDGES) - 1)
    published = sum(shown)
    document_entry = {
        "parent": {"table": relationship.parent, "columns": list(relationship.parent_columns)},
        "child": {"table": relationship.child, "columns": list(relationship.child_columns)},
        "statistics": entries,
    }
    return document_entry, RelationshipResult(
        relationship, published=published, cells=len(CHILDREN_EDGES) - 1, shown=shown
    )


#: A relationship's statistics as measured, each group's children and parents with a null key
#: part (by group key), and the number of parents.
_ChildrenMeasured = Tuple[
    List[Tuple[DeclaredStatistic, MeasuredStatistic]], List[Dict[str, Tuple[int, int]]], int
]


def _children_listed(
    relationship: Relationship,
    tables: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    backend: StatisticsBackend,
    fractional_bits: int,
    groupings: Sequence[Tuple[str, Grouping]],
    statistic: DeclaredStatistic,
) -> _ChildrenMeasured:
    """The children per parent, counted from each parent's and each child's key in Python."""
    parents, counts = _parent_counts(relationship, tables, backend)
    if relationship.entity:
        # A grouping by a parent column is placed by the entity's versions: a group when they
        # all agree, none when they do not.
        rows = _keys(tables[relationship.parent], relationship.parent_columns, backend)
        groupings = [
            (
                name,
                replace(
                    grouping,
                    assigned=grouped.link_assignment(parents, rows, grouping.assigned),
                    held=None,
                ),
            )
            for name, grouping in groupings
        ]
    formed: List[Tuple[DeclaredStatistic, MeasuredStatistic]] = [
        (
            statistic,
            MeasuredStatistic(
                groups=(backend.count_histogram(counts, CHILDREN_EDGES, fractional_bits),)
            ),
        )
    ]
    unkeyed = [None in key for key in parents]
    audits: List[Dict[str, Tuple[int, int]]] = [{"": (sum(counts), sum(unkeyed))}]
    for name, grouping in groupings:
        formed.append(
            _grouped_children(statistic, name, grouping, counts, backend, fractional_bits)
        )
        audits.append(
            {
                key: (sum(counts[at] for at in held), sum(1 for at in held if unkeyed[at]))
                for key, held in _members(grouping).items()
            }
        )
    return formed, audits, len(parents)


def _children_held(
    relationship: Relationship,
    tables: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    backend: StatisticsBackend,
    fractional_bits: int,
    groupings: Sequence[Tuple[str, Grouping]],
    statistic: DeclaredStatistic,
) -> Optional[_ChildrenMeasured]:
    """The children per parent, counted where both tables' records are held, or ``None``.

    Not for a relationship that reaches an entity (whose parents are its distinct keys), and
    not when a grouping is formed in Python: those are counted by :func:`_children_listed`.
    """
    (parent_plan, parent_read), (child_plan, child_read) = (
        tables[relationship.parent],
        tables[relationship.child],
    )
    held_groups = [grouping.held for _, grouping in groupings if grouping.held is not None]
    if (
        relationship.entity
        or not isinstance(parent_read.values, sources.HeldColumns)
        or not isinstance(child_read.values, sources.HeldColumns)
        or len(held_groups) != len(groupings)
    ):
        return None
    counted = _duck_related.children(
        parent_read.values,
        relationship.parent_columns,
        {column.name: column.domain for column in parent_plan.columns},
        child_read.values,
        relationship.child_columns,
        {column.name: column.domain for column in child_plan.columns},
        CHILDREN_EDGES,
        held_groups,
    )
    if counted is None:
        return None
    edges = statistic.edges
    formed: List[Tuple[DeclaredStatistic, MeasuredStatistic]] = [
        (
            statistic,
            MeasuredStatistic(
                groups=(backend.count_cells(counted.whole.cells, edges, fractional_bits),)
            ),
        )
    ]
    audits: List[Dict[str, Tuple[int, int]]] = [
        {"": (counted.whole.children, counted.whole.unkeyed)}
    ]
    for (name, grouping), (labelled, outside) in zip(groupings, counted.groups, strict=True):
        groups = tuple(
            backend.count_cells(labelled[key].cells, edges, fractional_bits, key)
            for key in grouping.keys
        )
        left_out = (
            backend.count_cells(outside.cells, edges, fractional_bits)
            if outside is not None and outside.parents
            else None
        )
        formed.append(
            (
                replace(statistic, group_by=name, grouping=grouping),
                MeasuredStatistic(groups, left_out),
            )
        )
        audits.append(
            {key: (labelled[key].children, labelled[key].unkeyed) for key in grouping.keys}
        )
    return formed, audits, counted.whole.parents


def follows_key(relationship: Relationship, followed: FrozenSet[Tuple[str, str]]) -> bool:
    """Whether the one column that keys *relationship* is a foreign key a history follows."""
    return len(relationship.child_columns) == 1 and (
        (relationship.child, relationship.child_columns[0]) in followed
    )


#: Why a relationship whose key a history follows publishes no children per parent.
_FOLLOWED_KEY = (
    "its key is one a history may follow by the keys of a table published whole, "
    "so it is withheld whatever the records hold"
)


#: Why a relationship whose key is one of a table released whole publishes no children per parent:
#: the plan decides it, before the records are read, so the note holds whether or not a histogram
#: of the key is published.
_KEY_COUNTED_BY_TABLE = (
    "its key is a key of a table published whole, so its rows may be counted per key; "
    "it is withheld whatever the records hold"
)


def _children_withheld(
    relationship: Relationship,
    groupings: Sequence[Tuple[str, Grouping]],
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
) -> Tuple[Dict[str, Any], RelationshipResult]:
    """The ``relationships[]`` entry of a relationship written withheld whole: no count is read.

    Each statistic (the histogram, and each grouping asked of it) holds its groups, one for each
    group key, as ``D`` with the open band, the way a member of a history is withheld whole.

    The groupings branch cannot be reached today: groupings exist only in a request, and a request
    follows nothing. It is kept as defence in depth, so that a grouping added later cannot publish
    what the plan has withheld.
    """
    shape = {"bins": [str(edge) for edge in CHILDREN_EDGES]}
    entries: List[Dict[str, Any]] = []
    for document, keys in (
        ({}, ("",)),
        *((grouping.document, grouping.keys) for _, grouping in groupings),
    ):
        entries.append(
            {
                "definition": "marginalHistogram/1",
                "sampleSize": {"min": 0},
                "disclosure": rule.name,
                **shape,
                **document,
                "groups": [{"group": key, "status": disclosure.WITHHELD} for key in keys],
            }
        )
        tallies[0][disclosure.SECONDARY] += len(keys)
    document_entry = {
        "parent": {"table": relationship.parent, "columns": list(relationship.parent_columns)},
        "child": {"table": relationship.child, "columns": list(relationship.child_columns)},
        "statistics": entries,
    }
    cells = len(CHILDREN_EDGES) - 1
    return document_entry, RelationshipResult(
        relationship, published=0, cells=cells, shown=(False,) * cells
    )


def _parent_counts(
    relationship: Relationship,
    tables: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    backend: StatisticsBackend,
) -> Tuple[List[Tuple[Any, ...]], List[int]]:
    """Each parent's key and its number of children, in the order the parent's rows were read.

    A parent is a row, or, where the relationship reaches an entity of a versioned table, an
    entity: each distinct key the table holds, in the order first read (a row with a null key
    names no entity).
    """
    rows = _keys(tables[relationship.parent], relationship.parent_columns, backend)
    parents = (
        list(dict.fromkeys(key for key in rows if None not in key)) if relationship.entity else rows
    )
    children = Counter(
        key
        for key in _keys(tables[relationship.child], relationship.child_columns, backend)
        if None not in key
    )
    return parents, [0 if None in key else children.get(key, 0) for key in parents]


def _counted_links(
    relationships: Sequence[Relationship],
    counted: Mapping[int, Tuple[Dict[str, Any], RelationshipResult]],
    tables: Mapping[str, Tuple[ExposePlan, sources.SourceColumns]],
    backend: StatisticsBackend,
) -> List["query_rates.CountedLink"]:
    """The counted relationships of one key column each, with each parent's bin of its histogram.

    A consumer query whose unit groups the child's rows by that column counts the parents, so it
    is checked with the bin each parent is in and with which bins the histogram publishes. Held
    for the run's checks, never written.
    """
    found: List["query_rates.CountedLink"] = []
    for position, (_, result) in counted.items():
        each = relationships[position]
        if each.entity or len(each.child_columns) != 1 or len(each.parent_columns) != 1:
            continue
        _, counts = _parent_counts(each, tables, backend)
        bins = tuple(
            min(bisect.bisect_right(CHILDREN_EDGES, count) - 1, len(CHILDREN_EDGES) - 2)
            for count in counts
        )
        found.append(
            query_rates.CountedLink(
                each.child,
                each.parent,
                each.child_columns[0],
                each.parent_columns[0],
                bins,
                result.shown,
            )
        )
    return found


def _members(grouping: Grouping) -> Dict[str, List[int]]:
    """The positions of the units in each group of *grouping*."""
    held: Dict[str, List[int]] = {key: [] for key in grouping.keys}
    for position, key in enumerate(grouping.assigned):
        if key is not None:
            held[key].append(position)
    return held


def _grouped_children(
    base: DeclaredStatistic,
    name: str,
    grouping: Grouping,
    counts: Sequence[int],
    backend: StatisticsBackend,
    fractional_bits: int,
) -> Tuple[DeclaredStatistic, MeasuredStatistic]:
    """Children per parent grouped by the parent column *name*, one group for each public key.

    The parents whose value is null are measured as one more group, never written.
    """
    held = _members(grouping)
    groups = tuple(
        backend.count_histogram(
            [counts[at] for at in held[key]], CHILDREN_EDGES, fractional_bits, key
        )
        for key in grouping.keys
    )
    outside = [counts[position] for position, key in enumerate(grouping.assigned) if key is None]
    left_out = (
        backend.count_histogram(outside, CHILDREN_EDGES, fractional_bits) if outside else None
    )
    return replace(base, group_by=name, grouping=grouping), MeasuredStatistic(groups, left_out)


#: Why the audit of children per parent withholds a cell the output check let through.
_CHILDREN_PINNED = "the parents' and the children's counts would give a withheld cell back"


def _audited_children(
    decision: EdgeDecision,
    group: MeasuredGroup,
    children: int,
    childless: int,
    rule: disclosure.DisclosureRule,
) -> EdgeDecision:
    """*decision*, with more cells withheld until no withheld cell can be worked out.

    ``check_edge_counts`` sees the parents' cells and their total. A reader can know more:
    the other tables over the same parents (an enum's level histogram, another
    relationship's cells) bound their number, and the children's own counts bound the
    children they hold, each child row having at most one parent. So the audit takes the
    strongest reader, who knows the parents' number, their *children* and the *childless*
    ones whose key is null exactly (:func:`disclosure.pinned_children_cells`). While it
    can pin a withheld cell, the published cell of the highest lower edge is withheld
    too, down to every cell, which withholds the histogram whole. It reads counts the
    profiler formed, never a record's value, and writes only which cells are withheld.
    """
    if decision.group_status[group.key] != disclosure.FREE:
        return decision
    lower = CHILDREN_EDGES[:-1]
    statuses = list(decision.cell_status[group.key])
    reasons = list(decision.cell_reason[group.key])
    while any(status == disclosure.FREE for status in statuses):
        published = [status == disclosure.FREE for status in statuses]
        if not disclosure.pinned_children_cells(
            lower, group.cells, published, children, rule, childless
        ):
            break
        heaviest = max(
            (index for index, shown in enumerate(published) if shown),
            key=lambda index: lower[index],
        )
        statuses[heaviest] = disclosure.WITHHELD
        reasons[heaviest] = _CHILDREN_PINNED
    return replace(
        decision,
        cell_status={**decision.cell_status, group.key: tuple(statuses)},
        cell_reason={**decision.cell_reason, group.key: tuple(reasons)},
    )


def _keys(
    table: Tuple[ExposePlan, sources.SourceColumns],
    names: Sequence[str],
    backend: StatisticsBackend,
) -> List[Tuple[Any, ...]]:
    """Each row's key over *names*, every part read as the registry reads its column."""
    plan, read = table
    kept = ("keys", tuple(names))
    found: Optional[List[Tuple[Any, ...]]] = read.decoded.get(kept)
    if found is None:
        domains = {column.name: column.domain for column in plan.columns}
        columns = [
            [
                backend.read_value(domains[name], value, column=name, row_index=index)
                for index, value in enumerate(read.values[name])
            ]
            for name in names
        ]
        found = list(zip(*columns, strict=True)) if columns else []
        read.decoded[kept] = found
    return found


def _keys_typed_as_text(
    contract: Mapping[str, Any], expose_id: str, names: FrozenSet[str]
) -> Mapping[str, Any]:
    """A copy of *contract* in which the columns *names* of one expose are typed ``string``."""
    copied = deepcopy(dict(contract))
    for item in iter_exposes(copied):
        if item.get("exposeId") != expose_id:
            continue
        declared = item.get("contract")
        schema = declared.get("schema") if isinstance(declared, dict) else None
        for entry in schema if isinstance(schema, list) else ():
            if isinstance(entry, dict) and entry.get("name") in names:
                entry["type"] = "string"
    return copied


def _outside_keys(
    column: ColumnPlan, values: Sequence[Any], published: FrozenSet[str], backend: StatisticsBackend
) -> FrozenSet[int]:
    """The positions of the values of *column* that are none of the *published* keys, as spelled.

    A none is no value, and a value the registry refuses to read is outside as well.
    """
    found: Set[int] = set()
    for position, raw in enumerate(values):
        try:
            value = backend.read_value(column.domain, raw, column=column.name, row_index=position)
            if value is not None and (
                references.spell(value, domain=column.domain) not in published
            ):
                found.add(position)
        except (ReadRefused, ValueError):
            found.add(position)
    return frozenset(found)


def _key_histograms(
    plans: Sequence[ExposePlan],
    reads: Sequence[sources.SourceColumns],
    keyed: Mapping[Tuple[str, str], Tuple[str, ...]],
    backend: StatisticsBackend,
) -> Tuple[Dict[str, Dict[str, Tuple[str, ...]]], Dict[Tuple[str, str], FrozenSet[int]]]:
    """The foreign keys that get a level histogram, by table, and the rows outside their keys.

    A key in *keyed* (:func:`fluid_build.profiler.references.key_levels`) is counted by the keys
    of the table it references, whatever the records hold: the plan decides that, so the document
    never says whether a record holds a value that is none of those keys. Those records, which
    the registry cannot count in a cell of a level, are counted as one more cell that is never
    written, and the output check holds it as it holds any other
    (:attr:`fluid_build.profiler._stats.DeclaredStatistic.outside`). A whole number is read as
    text, spelled as the table spells its keys. The second mapping gives, for each key, the
    positions of the rows outside.
    """
    found: Dict[str, Dict[str, Tuple[str, ...]]] = {}
    outside: Dict[Tuple[str, str], FrozenSet[int]] = {}
    for plan, read in zip(plans, reads, strict=True):
        for column in plan.columns:
            levels = keyed.get((plan.expose_id, column.name))
            if levels is None:
                continue
            outside[(plan.expose_id, column.name)] = _outside_keys(
                column, read.values[column.name], frozenset(levels), backend
            )
            found.setdefault(plan.expose_id, {})[column.name] = levels
    return found, outside


@dataclass(frozen=True)
class _Coarse:
    """What a coarse profile holds one expose's sensitive columns to."""

    sensitive: FrozenSet[str]
    limits: confidentiality.Coarsening
    #: Each sensitive level column whose levels pass the limit: the levels it lists, ``other`` too.
    levels: Dict[str, Tuple[str, ...]] = field(default_factory=dict)


def _refused_confidentiality(exc: confidentiality.ConfidentialityError) -> ProfileError:
    context = {"read": "nothing: no record was read"}
    if exc.next_step is not None:
        context["next"] = exc.next_step
    return ProfileError(exc.event, str(exc), context)


def _declared_levels(
    contract: Mapping[str, Any],
    plan: ExposePlan,
    backend: StatisticsBackend,
    sensitive: FrozenSet[str],
) -> Dict[str, Tuple[str, ...]]:
    """The levels the contract declares for each sensitive category column of *plan*."""
    expose = next(
        item for item in iter_exposes(dict(contract)) if item.get("exposeId") == plan.expose_id
    )
    declared = expose.get("contract")
    schema = declared.get("schema") if isinstance(declared, Mapping) else None
    types = {
        entry["name"]: entry.get("type")
        for entry in (schema if isinstance(schema, list) else ())
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
    }
    found: Dict[str, Tuple[str, ...]] = {}
    for column in plan.columns:
        if column.domain != CATEGORY or column.name not in sensitive:
            continue
        type_name = types.get(column.name)
        if defaults._is_boolean(type_name):
            found[column.name] = defaults.BOOLEAN_LEVELS
        elif re.match(r"\s*enum\s*\(", str(type_name or ""), re.IGNORECASE):
            try:
                found[column.name] = tuple(backend.enum_levels(str(type_name)))
            except ValueError:
                continue
    return found


def _level_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _coarsen_levels(
    plan: ExposePlan,
    read: sources.SourceColumns,
    declared: Mapping[str, Tuple[str, ...]],
    backend: StatisticsBackend,
    limits: confidentiality.Coarsening,
) -> Tuple[Dict[str, Tuple[str, ...]], sources.SourceColumns]:
    """The levels each sensitive column lists, and the read with the rest named ``other``.

    A column whose declared levels pass ``maxLevels`` keeps the most frequent ones (ties by code
    point); a record at a level the contract does not declare is left as it is, so that the
    profile is refused for it as it is without a tier.
    """
    listed: Dict[str, Tuple[str, ...]] = {}
    values = dict(read.values)
    for name, levels in declared.items():
        if name not in values:
            continue
        texts = [
            _level_text(backend.read_value(CATEGORY, value, column=name, row_index=index))
            for index, value in enumerate(values[name])
        ]
        counts = Counter({level: 0 for level in levels})
        counts.update(text for text in texts if text is not None and text in counts)
        merged = confidentiality.coarse_levels(counts, limits.max_levels)
        if merged is None:
            continue
        names, where = merged
        listed[name] = tuple(names)
        values[name] = [
            (
                confidentiality.OTHER
                if text is not None and where.get(text) == confidentiality.OTHER
                else value
            )
            for text, value in zip(texts, values[name], strict=True)
        ]
    return listed, replace(read, values=values, decoded={})


def _coarsened_plan(
    planned: defaults.DefaultPlan, coarse: "_Coarse"
) -> Tuple[defaults.DefaultPlan, Tuple[Tuple[str, str], ...], FrozenSet[str]]:
    """*planned* with a coarse profile's limits applied to the block's sensitive columns.

    Also the histograms the block drops for being grouped by a sensitive column, with why, and
    the columns whose levels the records were relabelled to.
    """
    block = planned.block
    assert block is not None  # the caller returned for a plan that declares nothing
    refused = tuple(
        (
            each["column"],
            f"its level histogram per level of {each['groupBy']!r}: {grouped.COARSE_GROUPED}",
        )
        for each in block["properties"]
        if each.get("groupBy") in coarse.sensitive
    )
    levels_of = {name: each for name, each in coarse.levels.items() if name in block["columns"]}
    coarsened = confidentiality.coarsen_block(block, coarse.sensitive, coarse.limits, levels_of)
    return replace(planned, block=coarsened), refused, frozenset(levels_of)


def _default_block(
    contract: Mapping[str, Any],
    plan: ExposePlan,
    backend: StatisticsBackend,
    fractional_bits: int,
    keys: FrozenSet[str] = frozenset(),
    spans: Optional[Mapping[str, Sequence[str]]] = None,
    key_levels: Optional[Mapping[str, Sequence[str]]] = None,
    coarse: Optional["_Coarse"] = None,
) -> Tuple[Optional[DeclaredBlock], Tuple[Tuple[str, str], ...]]:
    """The block the profiler declares for *plan* from the contract alone, read by the registry.

    ``(None, ...)`` when the contract declares nothing to answer. The block is the
    profiler's own, so a grammar refusal of it is a defect, and says so. The *keys* of
    counted relationships take no statistic in it (:func:`_relationship_keys`), but for those
    *key_levels* names: each is a foreign key into a table released whole, and its level
    histogram counts the keys that table publishes (:func:`defaults.with_key_histograms`).
    *spans* are the bins of the date spans the records gave (:func:`_date_spans`), which the
    block holds only once they have been read. With *coarse* the limits of a coarse profile are
    applied to the sensitive columns before the registry reads the block, so the output checks
    run on the cells that are released.
    """
    levelled = key_levels or {}
    expose = next(
        item for item in iter_exposes(dict(contract)) if item.get("exposeId") == plan.expose_id
    )
    columns = [column for column in plan.columns if column.name not in keys]
    held = tuple(
        (column.name, "a key of a counted relationship, which its children per parent describe")
        for column in plan.columns
        if column.name in keys and column.name not in levelled
    )
    planned = defaults.default_plan(expose, columns, backend.enum_levels, fractional_bits, spans)
    planned = defaults.with_key_histograms(planned, levelled, fractional_bits)
    if planned.block is None:
        return None, planned.uncovered + held
    retyped = frozenset(levelled)
    refused_grouping: Tuple[Tuple[str, str], ...] = ()
    if coarse is not None:
        planned, refused_grouping, relabelled = _coarsened_plan(planned, coarse)
        retyped |= relabelled
    extended = defaults.with_timestamp_histograms(planned)
    if retyped:
        # A key is counted by the keys of the table it references, which are text: the registry
        # reads its column as the category those levels are, whatever type the contract gives it.
        contract = _keys_typed_as_text(contract, plan.expose_id, retyped)
        plan = replace(
            plan,
            columns=tuple(
                replace(column, domain=CATEGORY) if column.name in retyped else column
                for column in plan.columns
            ),
        )
    try:
        declared = backend.read_block(extended, contract, plan.expose_id)
    except BlockRefused as exc:
        raise ProfileError(
            "profile_default_block_refused",
            f"the statistics fluid profile declares for exposes[{plan.expose_id}] are refused "
            f"by flux-stats' fidelity grammar: {exc}",
            {
                "read": "nothing: no record was read",
                "next": "report this with your forge-cli and flux-stats versions",
            },
        ) from None
    _check_declared_columns(declared, plan)
    # The histograms of the timestamp columns are the public bins of a grouping, not statistics
    # the profile writes.
    stamps = frozenset(planned.timestamps) - frozenset(planned.spanned)
    own = [
        each
        for each in declared.statistics
        if not (each.kind == "marginalHistogram" and each.column in stamps)
    ]
    block = replace(
        declared,
        statistics=tuple(own),
        structure=tuple(each for each in declared.statistics if each not in own),
        every_declared_group=True,
        declared_ranges=planned.ranges,
    )
    return block, planned.uncovered + held + refused_grouping


def _grouping_columns(
    request: Optional[Request], relationships: Sequence[Relationship]
) -> Dict[str, Set[str]]:
    """The columns of each table another statistic of a request groups by or groups.

    A pair statistic of ``cliqueColumns`` groups each of its two columns by the other, a
    relationship's ``groupBy`` groups its parent's column, and a ``linked`` column is grouped
    by a parent column. Their groups are counted on the column's ladder bins.
    """
    found: Dict[str, Set[str]] = {}
    if request is None:
        return found
    for table in request.tables:
        if table.clique_columns:
            found.setdefault(table.expose_id, set()).update(table.clique_columns)
    for each in relationships:
        found.setdefault(each.parent, set()).update(each.group_by)
        for column, parent_column in each.linked:
            found.setdefault(each.child, set()).add(column)
            found.setdefault(each.parent, set()).add(parent_column)
    return found


_SPAN_GROUPED = "a statistic of the profile groups by it or is grouped by it"
_LADDER_STAYS = "; its quartiles stay on the type's ladder"


def _date_spans(
    contract: Mapping[str, Any],
    plans: Sequence[ExposePlan],
    reads: Sequence[sources.SourceColumns],
    blocks: Mapping[str, BundleBlock],
    keys: Mapping[str, FrozenSet[str]],
    grouping: Mapping[str, Set[str]],
    asked: Mapping[str, RequestTable],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    timings: Optional[StageTimings] = None,
) -> Tuple[Dict[str, Dict[str, Tuple[str, ...]]], Dict[str, List[Tuple[str, str]]]]:
    """The date spans of each table's records, and why a column has none.

    A date or timestamp column with no declared range gets a histogram on the calendar
    months or years its records span (:func:`defaults.date_span`) in place of the ladder's
    quartiles. The span depends on the records, so it is decided from the one read of each
    table, before anything is measured. A column another statistic groups by or groups keeps
    the ladder: its groups on ladder bins beside month cells would difference. A key column of
    a counted relationship holds no default statistic at all. With a request, only a column
    whose ask lists ``marginalHistogram/1`` is considered: a quantile alone stays on the ladder.
    """
    spans: Dict[str, Dict[str, Tuple[str, ...]]] = {}
    no_span: Dict[str, List[Tuple[str, str]]] = {}
    for plan, read in zip(plans, reads, strict=True):
        if plan.expose_id in blocks:
            continue
        with _timed(timings, "measure", plan.expose_id):
            _span_table(contract, plan, read, keys, grouping, asked, backend, rule, spans, no_span)
    return spans, no_span


def _span_table(
    contract: Mapping[str, Any],
    plan: ExposePlan,
    read: sources.SourceColumns,
    keys: Mapping[str, FrozenSet[str]],
    grouping: Mapping[str, Set[str]],
    asked: Mapping[str, RequestTable],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    spans: Dict[str, Dict[str, Tuple[str, ...]]],
    no_span: Dict[str, List[Tuple[str, str]]],
) -> None:
    """The date spans of one table, added to *spans* and *no_span*."""
    expose = next(
        item for item in iter_exposes(dict(contract)) if item.get("exposeId") == plan.expose_id
    )
    held = keys.get(plan.expose_id, frozenset())
    columns = [column for column in plan.columns if column.name not in held]
    table = asked.get(plan.expose_id)
    for name in defaults.ladder_timestamps(expose, columns):
        # The quartiles stay on the ladder; a request that did not ask them has none to name.
        tail = _LADDER_STAYS
        if table is not None:
            ask = table.column(name)
            if ask is None or "marginalHistogram/1" not in ask.statistics:
                continue  # a quantile alone stays on the type's ladder, as without a span
            tail = _LADDER_STAYS if "quantile/2" in ask.statistics else ""
        if name in grouping.get(plan.expose_id, ()):
            no_span.setdefault(plan.expose_id, []).append((name, _SPAN_GROUPED + tail))
            continue
        days = (
            _duck_measure.day_counts(read.values, name)
            if isinstance(read.values, sources.HeldColumns)
            else None
        )
        if days is not None:
            edges, reason = defaults.date_span_of_days(days, rule.minimum_cell)
        else:
            try:
                milliseconds = [
                    value
                    for value in dates.read_milliseconds(read, name, backend)
                    if value is not None
                ]
            except ReadRefused:  # measuring the column refuses it, naming the row
                continue
            edges, reason = defaults.date_span(milliseconds, rule.minimum_cell)
        if edges is not None:
            spans.setdefault(plan.expose_id, {})[name] = edges
        elif reason is not None:
            no_span.setdefault(plan.expose_id, []).append((name, reason + tail))


def _refuse_repeated(exposes: Sequence[ExposeSource]) -> None:
    """Refuse an expose named twice: one document holds each table once."""
    seen = set()
    for each in exposes:
        if each.expose_id in seen:
            raise ProfileError(
                "profile_expose_repeated",
                f"exposes[{each.expose_id}] is named more than once",
                {"read": "nothing: no record was read", "next": "name each expose once"},
            )
        seen.add(each.expose_id)


def _with_coarse_reasons(
    withheld: Mapping[str, FrozenSet[str]],
    why: Optional[Mapping[Tuple[str, str], str]],
    sensitive: Optional[Mapping[str, FrozenSet[str]]],
) -> Tuple[Dict[str, FrozenSet[str]], Dict[Tuple[str, str], str]]:
    """The withheld columns, and why, with a coarse profile's sensitive columns added.

    The privacy block's own reason for a column it withholds is kept.
    """
    from fluid_build.profiler import request as asked_for

    columns = {expose: frozenset(names) for expose, names in withheld.items()}
    reasons: Dict[Tuple[str, str], str] = {}
    for expose, names in (sensitive or {}).items():
        columns[expose] = columns.get(expose, frozenset()) | names
        reasons.update({(expose, name): asked_for.COARSE_FACT for name in names})
    reasons.update(why or {})
    return columns, reasons


def _withheld_pairs(
    withheld: Optional[Mapping[str, FrozenSet[str]]],
    why: Optional[Mapping[Tuple[str, str], str]] = None,
) -> Dict[Tuple[str, str], str]:
    """Each ``(exposeId, column)`` the privacy block withholds, with why."""
    from fluid_build.profiler.policy import SENSITIVE_REASON

    reasons = why or {}
    return {
        (expose_id, name): reasons.get((expose_id, name), SENSITIVE_REASON)
        for expose_id, names in (withheld or {}).items()
        for name in names
    }


def _with_withheld(
    plan: ExposePlan,
    withheld: Mapping[str, FrozenSet[str]],
    why: Optional[Mapping[Tuple[str, str], str]] = None,
) -> ExposePlan:
    """*plan* naming each column the privacy block withholds as not profiled, with why.

    *why* gives the reason of each ``(exposeId, column)``: listed in ``sensitiveColumns``, or
    tied by the contract to a column that is.
    """
    held = withheld.get(plan.expose_id)
    if not held:
        return plan
    from fluid_build.profiler.policy import SENSITIVE_REASON

    reasons = why or {}
    named = tuple(
        (name, reasons.get((plan.expose_id, name), SENSITIVE_REASON)) for name in sorted(held)
    )
    return replace(plan, skipped=plan.skipped + named, withheld=named)


def _withheld_facts(
    planned: List[facts.FactPlan],
    withheld: Mapping[str, FrozenSet[str]],
    why: Optional[Mapping[Tuple[str, str], str]] = None,
) -> List[facts.FactPlan]:
    """Each fact whose rule reads a column the privacy block withholds, as not measured."""
    if not withheld:
        return planned
    from fluid_build.profiler.policy import SENSITIVE_REASON

    found: List[facts.FactPlan] = []
    for each in planned:
        # A rule's model names its columns in NFC; the block names them as the schema does.
        held = sorted(
            name
            for name in withheld.get(each.table, frozenset())
            if unicodedata.normalize("NFC", name)
            in {unicodedata.normalize("NFC", column) for column in each.columns}
        )
        if held:
            each = replace(
                each,
                columns=(),
                reason=f"the rule reads {held[0]!r}, and "
                f"{(why or {}).get((each.table, held[0]), SENSITIVE_REASON)}",
            )
        found.append(each)
    return found


def _plan_with_columns(
    contract: Mapping[str, Any],
    expose_id: str,
    withheld: Optional[Mapping[str, FrozenSet[str]]] = None,
    why: Optional[Mapping[Tuple[str, str], str]] = None,
) -> ExposePlan:
    """:func:`plan_expose`, refused when it leaves no column to profile.

    *contract* is the one the privacy block's columns are taken out of, so a refusal names the
    block when it withholds columns of the expose.
    """
    plan = plan_expose(contract, expose_id)
    if not plan.columns:
        shown = _with_withheld(plan, withheld or {}, why)
        from fluid_build.forge_datamodel.privacy_policy import is_withheld_reason

        held = any(is_withheld_reason(reason) for _, reason in shown.skipped)
        raise ProfileError(
            "profile_no_column_to_profile",
            f"no column of exposes[{expose_id}] has a type fluid profile reads"
            + (
                ", once the contract's privacy block withholds the columns it lists or ties"
                if held
                else ""
            ),
            {"not profiled": "; ".join(f"{name}: {reason}" for name, reason in shown.skipped)},
        )
    return plan


def _one_grid(
    grids: Mapping[str, int], blocks: Mapping[str, BundleBlock], requested: Optional[int]
) -> int:
    """The one grid of the document: the blocks' (they must agree), else *requested* or 16.

    :func:`_declared_block` has already refused a *requested* grid a block disagrees with.
    """
    if not grids:
        return DEFAULT_FRACTIONAL_BITS if requested is None else requested
    first, *others = grids.items()
    for expose_id, grid in others:
        if grid != first[1]:
            raise ProfileError(
                "profile_fractional_bits_conflict",
                f"the fidelity blocks of exposes[{first[0]}] ({blocks[first[0]].simulation}) "
                f"and exposes[{expose_id}] ({blocks[expose_id].simulation}) declare "
                f"encoding.fractionalBits {first[1]} and {grid}",
                {
                    "read": "nothing: no record was read",
                    "next": "one profile document has one grid: declare the same in both blocks",
                },
            )
    return first[1]


def _profile_table(
    plan: ExposePlan,
    read: sources.SourceColumns,
    declared: Optional[DeclaredBlock],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
    fractional_bits: int,
    keys: FrozenSet[str] = frozenset(),
    asked: Optional[RequestTable] = None,
    grouped_by: FrozenSet[str] = frozenset(),
    timings: Optional[StageTimings] = None,
    as_text: FrozenSet[str] = frozenset(),
    queried: FrozenSet[str] = frozenset(),
    coarse: Optional["_Coarse"] = None,
    perturbation: Optional[perturbed.ExposeOptIn] = None,
) -> Tuple[Dict[str, Any], TableResult]:
    """One table of the document, from one read of its records, and its summary.

    *keys* are the table's foreign-key columns whose children per parent are counted, and
    *grouped_by* its columns a relationship's statistics are grouped by: the sizes of their
    groups are published, so each is withheld what a level or a binned number is.

    The *as_text* columns are numbers a history follows by the keys of a table released whole:
    each is written in the category domain, from its values' decimal text, as a text key is, and
    its number metrics are not formed (:func:`fluid_build.profiler.history.read_as_text`). The
    *queried* columns are those a consumer query of the table groups by: a grouped mean or
    support by one is withheld whole when any of its groups is, since the query chooses its own
    complements.
    """
    tally, cell_tally = tallies
    domains = {column.name: column.domain for column in plan.columns}
    sensitive = frozenset() if coarse is None else coarse.sensitive
    # A foreign key's own values are each parent's children, key by key: its sum, extremes
    # and quantiles describe them as a binned number's do its bins, so it withholds them too.
    binned = (
        _binned_numbers(declared, plan)
        | keys
        | {name for name in grouped_by if domains.get(name) == NUMBER}
    )
    replaced = _ungrouped_means(declared) | binned
    counted = (
        _counted_levels(declared)
        | keys
        | {name for name in grouped_by if domains.get(name) != NUMBER}
    )
    rounded: List[Tuple[str, str, str]] = []
    texts = {
        column.name: _decimal_texts(column, read.values[column.name], backend)
        for column in plan.columns
        if column.name in as_text
    }
    summaries = _summaries(plan, read, as_text, replaced, fractional_bits, rule)
    columns_doc = {
        column.name: _column(
            replace(column, domain=CATEGORY) if column.name in as_text else column,
            texts[column.name] if column.name in as_text else _values_of(read, column.name),
            read.row_count,
            backend,
            rule,
            tally,
            fractional_bits,
            column.name in replaced,
            (frozenset({"distinctCount"}) if column.name in counted else frozenset())
            | (_BINNED_WITHHELD if column.name in binned else frozenset()),
            None if asked is None else asked.column(column.name),
            rounded,
            confidentiality.COARSE_UNBINNED_METRICS if column.name in sensitive else frozenset(),
            read.owners,
            summaries.get(column.name),
        )
        for column in plan.columns
    }
    left_out: List[Tuple[str, str]] = list(declared.left_out) if declared is not None else []
    means: List[perturbed.DeclaredMean] = []
    if declared is not None:
        left_out.extend(
            _declare_statistics(
                declared,
                replace(read, values={**read.values, **texts}, decoded={}) if texts else read,
                columns_doc,
                backend,
                rule,
                (tally, cell_tally),
                fractional_bits,
                (timings, plan.expose_id),
                queried,
                coarse,
                means,
            )
        )
    table_doc: Dict[str, Any] = {"columns": columns_doc}
    row_count = (
        _row_count(read.row_count, rule, tally) if asked is None or asked.row_count else None
    )
    if row_count is not None:
        table_doc["rowCount"] = row_count
    all_published, none_published, some_published = _statistic_summaries(columns_doc)
    return table_doc, TableResult(
        plan=plan,
        statistics=all_published,
        withheld_statistics=none_published,
        partly_withheld_statistics=some_published,
        left_out=tuple(left_out),
        rounded_extremes=tuple(rounded),
        pending=perturbed.pending(perturbation, plan.expose_id, read, means),
        records=read.row_count,
    )


def _values_of(read: sources.SourceColumns, name: str) -> Callable[[], Sequence[Any]]:
    """Column *name* of *read*, brought into Python only if it is asked for."""
    return lambda: read.values[name]


def _summaries(
    plan: ExposePlan,
    read: sources.SourceColumns,
    as_text: FrozenSet[str],
    replaced: FrozenSet[str],
    fractional_bits: int,
    rule: disclosure.DisclosureRule,
) -> Dict[str, _duck_measure.ColumnSummary]:
    """What DuckDB measures of the table's columns where its records are held, by column.

    Only for a read held in DuckDB and with no contributor key; a column written as text
    (*as_text*) is formed from its decimal texts. ``mean/1`` is measured for the number
    columns whose ungrouped mean is not *replaced*.
    """
    if not isinstance(read.values, sources.HeldColumns) or read.owners is not None:
        return {}
    columns = [(c.name, c.domain) for c in plan.columns if c.name not in as_text]
    means = [c.name for c in plan.columns if c.domain == NUMBER and c.name not in replaced]
    return _duck_measure.summarise(
        read.values,
        columns,
        levels=DEFAULT_QUANTILE_LEVELS,
        fractional_bits=fractional_bits,
        rule=rule,
        means=means,
    )


def _decimal_texts(
    column: ColumnPlan, raw: Sequence[Any], backend: StatisticsBackend
) -> List[Optional[str]]:
    """A number column's values as the decimal text a reference table spells its keys in."""
    found: List[Optional[str]] = []
    for index, value in enumerate(raw):
        if value is _FOLDED_KEY:
            found.append(confidentiality.OTHER)
            continue
        read = backend.read_value(column.domain, value, column=column.name, row_index=index)
        found.append(None if read is None else references.spell(read, domain=column.domain))
    return found


def _declared_block(
    bundle: Optional[BundleBlock],
    contract: Mapping[str, Any],
    expose_id: str,
    plan: ExposePlan,
    backend: StatisticsBackend,
    fractional_bits: Optional[int],
) -> Tuple[Optional[DeclaredBlock], int]:
    """The fidelity block *bundle* holds for the expose, and the grid the profile is formed on.

    Without a bundle there is no block, and the grid is *fractional_bits*, 16 unless
    given. With one, the registry's grammar reads the block and the grid is the
    block's: a *fractional_bits* that differs is refused
    (``profile_fractional_bits_conflict``), and so is a block the grammar refuses or
    one that reads a column this profile cannot, before any record is read.
    """
    if bundle is None:
        return None, DEFAULT_FRACTIONAL_BITS if fractional_bits is None else fractional_bits
    try:
        declared = backend.read_block(bundle.raw, contract, expose_id)
    except BlockRefused as exc:
        from fluid_build.forge_datamodel.privacy_policy import is_withheld_reason

        withheld = [name for name, why in plan.skipped if is_withheld_reason(why)]
        raise ProfileError(
            "profile_bundle_block_refused",
            f"the fidelity block in {bundle.simulation} is refused: {exc}",
            {
                "read": "nothing: no record was read",
                "next": (
                    "the contract's privacy block withholds column "
                    + ", ".join(repr(name) for name in withheld)
                    + " from an output-checked profile, and a fidelity block that names it "
                    "cannot be answered: profile without --bundle, or release the expose under "
                    "differential privacy"
                    if withheld
                    else "fix the block as FLUX's fidelity grammar spells it, then profile"
                ),
            },
        ) from None
    if fractional_bits is not None and fractional_bits != declared.fractional_bits:
        raise ProfileError(
            "profile_fractional_bits_conflict",
            f"--fractional-bits {fractional_bits} differs from the {bundle.simulation} "
            f"fidelity block's encoding.fractionalBits {declared.fractional_bits}",
            {
                "read": "nothing: no record was read",
                "next": "drop --fractional-bits, or declare the same grid in the block",
            },
        )
    _check_declared_columns(declared, plan)
    return declared, declared.fractional_bits


#: The metrics withheld beside a histogram the contract's own block declares on a number
#: column's declared range (``_binned_numbers``), whatever their values.
_BINNED_WITHHELD = frozenset({"sum", "min", "max", "quantiles", "distinctCount"})


def _binned_numbers(declared: Optional[DeclaredBlock], plan: ExposePlan) -> FrozenSet[str]:
    """The number columns the contract's own block gives a histogram over a declared range.

    The bins of a declared range are narrow, often one value each, so an exact ``sum`` is
    the bins' counts weighed by their values, and a published ``min``, ``max``,
    ``quantiles`` value or ``distinctCount`` places records in them: beside the cells the
    check publishes, each gives a withheld one back. So those metrics are withheld under
    ``D`` and no ``mean/1`` (the sum on the grid) is formed. ``tests/profiler/
    test_disclosure_oracle.py`` found it, and a quantile on a type's ladder, whose bins are
    wide, keeps them all.
    """
    if declared is None or not declared.every_declared_group:
        return frozenset()
    numbers = {column.name for column in plan.columns if column.domain == NUMBER}
    found = {
        each.column
        for each in declared.statistics
        if each.column in numbers and each.kind == "marginalHistogram"
    }
    # A number the statistics are grouped by the bins of has its bins' counts published too.
    found.update(
        each.group_by
        for each in declared.statistics
        if each.grouping is not None
        and each.grouping.form == "groupByBins"
        and each.group_by is not None
        and each.group_by in numbers
    )
    return frozenset(found)


def _counted_levels(declared: Optional[DeclaredBlock]) -> FrozenSet[str]:
    """The columns whose levels a level histogram counts, or a grouped statistic groups by.

    Their ``distinctCount`` is withheld: the number of levels that hold a record says how
    many of the histogram's withheld cells, or of its groups, hold none, and beside the
    cells the check lets through it can pin a cell of one record or of none (found by
    ``tests/profiler/test_disclosure_oracle.py``).
    """
    if declared is None:
        return frozenset()
    found = set()
    for statistic in declared.statistics:
        if statistic.kind == "levelHistogram":
            found.add(statistic.column)
        if statistic.group_by is not None:
            found.add(statistic.group_by)
    return frozenset(found)


def _ungrouped_means(declared: Optional[DeclaredBlock]) -> FrozenSet[str]:
    """The columns whose ungrouped mean the block declares: their fixed ``mean/1`` is the block's."""
    if declared is None:
        return frozenset()
    return frozenset(
        each.column for each in declared.statistics if each.kind == "mean" and each.group_by is None
    )


def _check_declared_columns(declared: DeclaredBlock, plan: ExposePlan) -> None:
    """Refuse a declared column this profile cannot read as the declaration reads it.

    A column the contract types with no profile domain, or in a domain other than
    the one the declaration reads it in (``support`` and ``levelHistogram`` read
    a category, a ``mean``, ``marginalHistogram`` and ``quantile`` a number or a
    timestamp, as the block's ``range`` says), would be formed over values the
    check reads another way.
    """
    domains = {column.name: column.domain for column in plan.columns}
    skipped = dict(plan.skipped)
    for statistic in declared.statistics:
        for name in statistic.columns:
            if name not in domains:
                reason = skipped.get(name, "the contract does not declare it")
                raise ProfileError(
                    "profile_bundle_column_not_profiled",
                    f"the fidelity block reads column {name!r} ({statistic.description}), "
                    f"which fluid profile cannot read: {reason}",
                    {"next": "declare the statistic on a column of a type fluid profile reads"},
                )
            if domains[name] != statistic.read_as[name]:
                raise ProfileError(
                    "profile_bundle_column_domain",
                    f"{statistic.description} reads column {name!r} as a "
                    f"{statistic.read_as[name]}, and the contract types it as a {domains[name]}",
                    {"next": "make the block and the contract agree on the column"},
                )


def _share_step(coarse: Optional["_Coarse"], statistic: DeclaredStatistic) -> Optional[Fraction]:
    """The step a coarse profile rounds each cell of *statistic* to a share of its group in.

    ``None`` unless the statistic reads, or is grouped by, a sensitive column.
    """
    if coarse is None:
        return None
    if statistic.column in coarse.sensitive or statistic.group_by in coarse.sensitive:
        return coarse.limits.step
    return None


def _declare_statistics(
    declared: DeclaredBlock,
    read: sources.SourceColumns,
    columns_doc: Dict[str, Dict[str, Any]],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
    fractional_bits: int,
    timed: Tuple[Optional[StageTimings], str] = (None, ""),
    queried: FrozenSet[str] = frozenset(),
    coarse: Optional["_Coarse"] = None,
    means: Optional[List[perturbed.DeclaredMean]] = None,
) -> List[Tuple[str, str]]:
    """Form every declared statistic and add it to its column; return those left out.

    The rows of each statistic are built from the one read of the table. A
    statistic no record forms a group of (a grouped one over an empty table) has
    nothing to write, and is returned with the reason. Every statistic is measured
    before any is checked, since what a histogram or a quantile may publish depends on
    the column's other statistics (:func:`_edge_decisions`). *tallies*
    count the values and the histogram cells the checks withhold, by the check.
    """
    _check_declared_ranges(declared, read, backend)
    rows: Dict[Tuple[Tuple[str, ...], bool], List[Dict[str, Any]]] = {}
    left_out: List[Tuple[str, str]] = []
    formed: List[Tuple[DeclaredStatistic, MeasuredStatistic]] = []
    # What DuckDB counts where the records are held; the rest is measured from rows.
    listed = partial(_listed_declared, declared, read, backend, [])
    held = (
        _duck_declared.measure_declared(read.values, declared, backend, rule, listed)
        if isinstance(read.values, sources.HeldColumns) and read.owners is None
        else {}
    )
    for position, statistic in enumerate(declared.statistics):
        measured = held.get(position) or _measured_where_held(
            declared, statistic, read, backend, rule, listed
        )
        if measured is None:
            which = (statistic.columns, statistic.outside is not None)
            if which not in rows:
                rows[which] = _statistic_rows(read, statistic)
            measured = _measured_from_rows(declared, statistic, rows[which], backend)
        if not measured.groups:
            left_out.append((statistic.description, "no record forms a group of it"))
            continue
        formed.append((statistic, measured))
    with _timed(timed[0], "check", timed[1]):
        decided = _edge_decisions(formed, backend, rule)
    level_cells = _published_level_cells(formed, decided)
    for position, (statistic, measured) in enumerate(formed):
        shown = _group_cells_shown(statistic, level_cells, queried)
        entry = _declared_entry(
            statistic,
            measured,
            rule,
            tallies,
            fractional_bits,
            decided.get(position),
            records=_records_grouped(statistic, read),
            cells=shown,
            share_step=_share_step(coarse, statistic),
        )
        columns_doc[statistic.column].setdefault("statistics", []).append(entry)
        perturbed.note_mean(means, statistic, measured, entry, shown, queried)
        if (
            read.owners is not None
            and statistic.kind == "mean"
            and _held_negative(statistic, measured, rule, fractional_bits)
        ):
            read.owners.note(statistic.description)
    return left_out


def _measured_from_rows(
    declared: DeclaredBlock,
    statistic: DeclaredStatistic,
    rows: Sequence[Mapping[str, Any]],
    backend: StatisticsBackend,
) -> MeasuredStatistic:
    """*statistic* measured from *rows*; a record the block refuses refuses the profile."""
    try:
        return _measure_declared(declared, statistic, rows, backend)
    except MeasureRefused as exc:
        if declared.every_declared_group:  # the block the contract's declarations give
            raise ProfileError(
                "profile_record_outside_declared_domain",
                f"{statistic.description}: {exc}",
                {"written": "nothing", "next": _OUTSIDE_DECLARED_DOMAIN},
            ) from None
        raise ProfileError(
            "profile_bundle_record_refused",
            f"{statistic.description}: {exc}",
            {
                "written": "nothing",
                "next": "the data and the fidelity block disagree: fix either, then profile",
            },
        ) from None


def _measured_where_held(
    declared: DeclaredBlock,
    statistic: DeclaredStatistic,
    read: sources.SourceColumns,
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    listed: Callable[[DeclaredStatistic], MeasuredStatistic],
) -> Optional[MeasuredStatistic]:
    """A statistic the profiler groups, measured where its records are held, or ``None`` to
    measure it from rows (:func:`fluid_build.profiler._duck_declared.measure_grouped`).
    *listed* measures a statistic from rows, once."""
    if read.owners is not None or not isinstance(read.values, sources.HeldColumns):
        return None
    by: Optional[Tuple[Any, Sequence[str]]] = None
    if statistic.grouping is None:
        by = _registry_groups(declared, statistic, read.values, backend, read.decoded)
        if by is None:
            return None
    elif statistic.grouping.held is None:
        return None
    measured: Optional[MeasuredStatistic] = _duck_declared.measure_grouped(
        read.values,
        declared,
        statistic,
        backend,
        rule,
        partial(listed, statistic),
        by,
    )
    return measured


def _held_levels(
    held: sources.HeldColumns, name: str, levels: Sequence[str], refuse_null: bool
) -> Optional[Tuple[Any, List[str]]]:
    """The held groups of the levels of column *name*, and the levels some record holds, or
    ``None`` wherever the registry would refuse a record of the column (a null it refuses, a
    value none of its levels) or DuckDB cannot answer."""
    try:
        if refuse_null and _duck_measure.non_null(held, name) != _duck_measure.row_count(held):
            return None
        group = _duck_related.level_group(held, name, "category", levels)
        if group is None:
            return None
        return group, group.present()
    except Exception:  # noqa: BLE001 - anything DuckDB cannot answer is measured from rows
        return None


def _registry_groups(
    declared: DeclaredBlock,
    statistic: DeclaredStatistic,
    held: sources.HeldColumns,
    backend: StatisticsBackend,
    decoded: Dict[Any, Any],
) -> Optional[Tuple[Any, Sequence[str]]]:
    """The held groups of a statistic the registry groups by a column of the block, and their
    keys as the registry lists them: the levels some record holds (every declared level when the
    block lists them all), sorted; ``None`` to measure it from rows.

    ``None`` too wherever the registry would refuse a record of the column: a null it refuses,
    a value that is none of its levels.
    """
    groups_of = getattr(backend, "declared_groups", None)
    found = groups_of(declared, statistic) if groups_of is not None else None
    if found is None:
        return None
    name, levels, refuse_null, every = found
    kept = ("held groups", name, tuple(levels), refuse_null)
    if kept not in decoded:
        decoded[kept] = _held_levels(held, name, levels, refuse_null)
    if decoded[kept] is None:
        return None
    group, present = decoded[kept]
    keys = sorted(set(present) | set(levels)) if every else sorted(present)
    return group, keys


def _listed_declared(
    declared: DeclaredBlock,
    read: sources.SourceColumns,
    backend: StatisticsBackend,
    kept: List[Tuple[DeclaredStatistic, MeasuredStatistic]],
    statistic: DeclaredStatistic,
) -> MeasuredStatistic:
    """*statistic* measured from rows, once (*kept* holds each one measured): what a mean
    counted where it is held gives when something reads its values or grid points, which the
    counts do not hold."""
    for each, found in kept:
        if each is statistic:
            return found
    measured = _measured_from_rows(declared, statistic, _statistic_rows(read, statistic), backend)
    kept.append((statistic, measured))
    return measured


def _records_grouped(statistic: DeclaredStatistic, read: sources.SourceColumns) -> Optional[int]:
    """The records a grouped *statistic*'s column holds a value in, or ``None`` if not grouped."""
    if statistic.group_by is None:
        return None
    values = read.values
    if isinstance(values, sources.HeldColumns) and not values.in_python(statistic.column):
        counted = _duck_measure.non_null(values, statistic.column)
        if counted is not None:
            return counted
    return sum(1 for value in values[statistic.column] if value is not None)


def _group_cells_shown(
    statistic: DeclaredStatistic,
    level_cells: Mapping[str, "_LevelCells"],
    queried: FrozenSet[str],
) -> Optional["_LevelCells"]:
    """The level histogram a grouped *statistic*'s groups are held to, unless a query groups by it."""
    if statistic.group_by and statistic.group_by not in queried:
        return level_cells.get(statistic.group_by)
    return None


@dataclass(frozen=True)
class _LevelCells:
    """A column's ungrouped level histogram as the document writes it: the records at each level.

    ``counts`` holds the exact records of each level and ``published`` the levels whose cell the
    document publishes. Nothing is held for a column whose histogram is withheld whole.
    """

    counts: Mapping[str, int]
    published: FrozenSet[str]


def _published_level_cells(
    formed: Sequence[Tuple[DeclaredStatistic, MeasuredStatistic]],
    decided: Mapping[int, EdgeDecision],
) -> Dict[str, _LevelCells]:
    """The published level histogram of each column that one is written for, by column.

    A grouped mean or support publishes only groups whose ``k`` such a histogram publishes too
    (:func:`_suppressed`), so what it holds is what the histogram holds and no more.
    """
    found: Dict[str, _LevelCells] = {}
    for position, (statistic, measured) in enumerate(formed):
        decision = decided.get(position)
        if (
            statistic.kind != "levelHistogram"
            or statistic.group_by is not None
            or statistic.grouping is not None
            or decision is None
            or statistic.column in found
            or len(measured.groups) != 1
        ):
            continue
        (group,) = measured.groups
        levels = tuple(statistic.shape.get("levels", ()))
        if (
            decision.group_status.get(group.key) != disclosure.FREE
            or len(group.cells) != len(levels)
            or group.key not in decision.cell_status
        ):
            continue
        statuses = decision.cell_status[group.key]
        shown = frozenset(
            level
            for level, status in zip(levels, statuses, strict=True)
            if status == disclosure.FREE
        )
        if not shown:
            continue  # written whole as withheld: it publishes nothing for a group to share
        found[statistic.column] = _LevelCells(dict(zip(levels, group.cells, strict=True)), shown)
    return found


def _statistic_rows(
    read: sources.SourceColumns, statistic: DeclaredStatistic
) -> List[Dict[str, Any]]:
    """The records a declared statistic reads: one mapping of its columns' values per row.

    A key histogram reads its rows outside its levels as none (:attr:`DeclaredStatistic.outside`).
    """
    names = statistic.columns
    found = [
        dict(zip(names, record, strict=True))
        for record in zip(*(read.values[name] for name in names), strict=True)
    ]
    for position in statistic.outside or ():
        found[position][statistic.column] = None
    if read.owners is not None:
        if len(read.owners.keys) != len(found):
            raise AssertionError("each record of a keyed table has one contributor")
        for row, owner in zip(found, read.owners.keys, strict=True):
            row[holding.ROW_KEY] = owner
    return found


def _measure_declared(
    declared: DeclaredBlock,
    statistic: DeclaredStatistic,
    rows: Sequence[Mapping[str, Any]],
    backend: StatisticsBackend,
) -> MeasuredStatistic:
    """One declared statistic over its *rows*, grouped as the block groups it."""
    if statistic.grouping is not None:
        return backend.measure_keyed(
            declared, statistic, rows, statistic.grouping.assigned, statistic.grouping.keys
        )
    return backend.measure(declared, statistic, rows)


def column_edge_statistics(
    declared: Optional[DeclaredBlock],
    read: sources.SourceColumns,
    backend: StatisticsBackend,
    column: str,
) -> List[Tuple[DeclaredStatistic, MeasuredStatistic]]:
    """The histograms and quantiles of *column* the table's statistics are formed with, measured.

    Each is measured as :func:`_declare_statistics` measures it, in the block's order, and one
    that no record forms a group of is left out as it is there. Their decisions together are the
    ones the table's statistics were written with (:func:`_edge_decisions`).
    """
    found: List[Tuple[DeclaredStatistic, MeasuredStatistic]] = []
    if declared is None:
        return found
    for statistic in declared.statistics:
        if statistic.column != column or statistic.kind not in _EDGE_KINDS:
            continue
        measured = _measure_declared(declared, statistic, _statistic_rows(read, statistic), backend)
        if measured.groups:
            found.append((statistic, measured))
    return found


#: What to do about a record outside what the contract declares for its column.
_OUTSIDE_DECLARED_DOMAIN = (
    "the records and the contract disagree: fix the records, or the contract's column "
    "type, enum levels or validationRules range, then profile"
)


def _check_declared_ranges(
    declared: DeclaredBlock, read: sources.SourceColumns, backend: StatisticsBackend
) -> None:
    """Refuse a value outside the range its column's validationRules declare, exactly.

    A histogram's bins over the range are rounded outward to the grid, which can be
    coarser than the column's own scale, so the registry, which checks a value against
    the bins, would count one just past a bound in an end bin. The value is never shown.
    """
    for name, declared_range in declared.declared_ranges.items():
        if isinstance(read.values, sources.HeldColumns):
            # A range holds every value when it holds the two ends: those are asked of DuckDB,
            # and the values are read one by one only to name the first one outside.
            ends = _duck_measure.number_ends(read.values, name)
            if ends is not None and all(end is None or declared_range.holds(end) for end in ends):
                continue
        for index, value in enumerate(read.values[name]):
            exact = backend.read_value("number", value, column=name, row_index=index)
            if exact is not None and not declared_range.holds(exact):
                raise ProfileError(
                    "profile_record_outside_declared_domain",
                    f"column {name!r} row {index}: value outside the range its "
                    "validationRules declare",
                    {"written": "nothing", "next": _OUTSIDE_DECLARED_DOMAIN},
                )


#: The declared statistics that count records between edges of their column (FLUX ADR
#: 0012), in the order a column's call to the output check lists them.
_EDGE_KINDS = ("marginalHistogram", "levelHistogram", "quantile")


def _code(reason: str) -> str:
    """The ``CL_CONF_STATUS`` code the summary tallies a withheld edge count under.

    ``A`` for a small group or cell and for one the rounding withholds, ``D`` for one
    withheld so that another cannot be recovered: off the partition, by differencing,
    or beside rows no group holds.
    """
    return disclosure.SMALL_COUNT if reason in _TALLIED_AS_SMALL else disclosure.SECONDARY


_TALLIED_AS_SMALL = frozenset({"small", WITHHELD_ROUNDING})


def _edge_decisions(
    formed: Sequence[Tuple[DeclaredStatistic, MeasuredStatistic]],
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
) -> Dict[int, EdgeDecision]:
    """What each histogram and quantile may publish, by its position in *formed*.

    The statistics that count at the edges of one column are checked in one call, in
    declaration order (FLUX ADR 0012): a statistic checked on its own is judged alone, so
    a quantile would pass beside a histogram and no count would be checked against
    another. Where a grouped one has rows no group holds that cannot be read as the block
    reads them, the check cannot see what its groups give back, and every group of every
    such statistic of the column is withheld instead.
    """
    columns: Dict[str, List[int]] = {}
    for position, (statistic, _) in enumerate(formed):
        if statistic.kind in _EDGE_KINDS:
            columns.setdefault(statistic.column, []).append(position)
    decided: Dict[int, EdgeDecision] = {}
    for column, positions in columns.items():
        if any(formed[each][1].left_out_unread for each in positions):
            for each in positions:
                decided[each] = _withheld_whole(formed[each][1], "rows no group holds are unread")
            continue
        statistics = [_edge_statistic(*formed[each], rule) for each in positions]
        try:
            decisions = backend.check_edge_counts(
                statistics,
                total=_column_total(*formed[positions[0]]),
                minimum_cell=rule.minimum_cell,
                zeros_disclosive=rule.zeros_disclosive,
                round_count=lambda count: disclosure.round_count(count, rule),
            )
        except ValueError as exc:
            raise ProfileError(
                "profile_edge_counts_refused",
                f"the counts of column {column!r} at its edges cannot describe one set of "
                f"records: {exc}",
                {"written": "nothing", "next": "report this: the output check refused its input"},
            ) from None
        decided.update(zip(positions, decisions, strict=True))
    return decided


def _column_total(statistic: DeclaredStatistic, measured: MeasuredStatistic) -> int:
    """The records a column's statistics count: its non-null values.

    An ungrouped statistic counts them in its one group, and a grouped one in its groups
    and the rows a null ``groupBy`` key leaves out. A key histogram counts the rows outside its
    levels too.
    """
    held = sum(group.k for group in measured.groups) + (statistic.outside_count or 0)
    if statistic.group_by is not None and measured.left_out is not None:
        held += measured.left_out.k
    return held


def _edge_statistic(
    statistic: DeclaredStatistic, measured: MeasuredStatistic, rule: disclosure.DisclosureRule
) -> EdgeStatistic:
    """One histogram or quantile as the output check reads it, unrounded.

    What the profiler's own rounding check already withholds (a positive count that
    rounds to zero) is passed as withheld; the check decides every other withholding.
    """
    outside = statistic.outside_count
    group_status = {
        group.key: WITHHELD_ROUNDING
        for group in measured.groups
        if not disclosure.check_rounding(group.k + (outside or 0), rule).published
    }
    cell_status: Dict[str, Tuple[str, ...]] = {}
    if statistic.kind != "quantile":
        for group in measured.groups:
            statuses = tuple(
                (
                    disclosure.FREE
                    if disclosure.check_rounding(count, rule).published
                    else WITHHELD_ROUNDING
                )
                for count in group.cells
            )
            if any(status != disclosure.FREE for status in statuses):
                cell_status[group.key] = statuses
    return EdgeStatistic(
        identifier=statistic.identifier,
        edges=statistic.edges,
        levels=tuple(statistic.shape.get("levels", ())),
        groups=tuple(group.statistic for group in measured.groups),
        group_by=statistic.group_by,
        level=Fraction(statistic.shape["level"]) if statistic.kind == "quantile" else None,
        left_out=measured.left_out.statistic if measured.left_out is not None else None,
        group_status=group_status,
        cell_status=cell_status,
        outside=outside,
    )


def _withheld_whole(measured: MeasuredStatistic, reason: str) -> EdgeDecision:
    """Every group withheld, for a reason the output check was not asked about."""
    keys = [group.key for group in measured.groups]
    return EdgeDecision(
        group_status={key: disclosure.WITHHELD for key in keys},
        cell_status={},
        group_reason={key: reason for key in keys},
        cell_reason={},
        rounded={},
    )


def _declared_entry(
    statistic: DeclaredStatistic,
    measured: MeasuredStatistic,
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
    fractional_bits: int,
    decision: Optional[EdgeDecision],
    records: Optional[int] = None,
    cells: Optional[_LevelCells] = None,
    share_step: Optional[Fraction] = None,
) -> Dict[str, Any]:
    """One declared statistic as the document writes it: every group checked, none guessed at.

    A histogram's or a quantile's groups come from the *decision* of the output check on
    its column, and a mean's and a support's from their own checks. *tallies* count the
    groups and the histogram cells that are withheld, by the check. The ``sampleSize``
    band is of *records* where given, else of the records the groups hold. A grouped
    statistic is given its column's non-null records, as its column's ungrouped figures
    count them: its groups leave out each record whose ``groupBy`` key is null, so their
    band, beside the column's own counts, would give the number of those back. *cells* are the
    published level cells of the ``groupBy`` column's own histogram, for a mean or support
    that is grouped by it.
    """
    groups = measured.groups
    if decision is not None:
        written = _edge_checked_groups(statistic, measured, rule, tallies, decision, share_step)
    else:
        written = _own_checked_groups(statistic, measured, rule, tallies[0], fractional_bits, cells)
    held = sum(group.k for group in groups) if records is None else records
    held += statistic.outside_count or 0
    entry: Dict[str, Any] = {
        "definition": statistic.identifier,
        "sampleSize": disclosure.sample_size(held, rule),
        "disclosure": (
            holding.rule_name(rule.name)
            if statistic.kind == "mean" and any(group.owners for group in groups)
            else rule.name
        ),
        **statistic.shape,
        "groups": written,
    }
    if statistic.grouping is not None:
        entry.update(statistic.grouping.document)
    elif statistic.group_by is not None:
        entry["groupBy"] = statistic.group_by
    return entry


def _edge_checked_groups(
    statistic: DeclaredStatistic,
    measured: MeasuredStatistic,
    rule: disclosure.DisclosureRule,
    tallies: Tuple["Counter[str]", "Counter[str]"],
    decision: EdgeDecision,
    share_step: Optional[Fraction] = None,
) -> List[Dict[str, Any]]:
    """A histogram's or a quantile's groups, as the output check on its column decided them."""
    tally, cell_tally = tallies
    written: List[Dict[str, Any]] = []
    for group in measured.groups:
        if decision.group_status[group.key] == disclosure.FREE and not _every_cell_withheld(
            statistic, decision, group.key
        ):
            published = _published_edge_group(
                statistic, group, decision, rule, cell_tally, share_step
            )
            if published is None:
                tally[_code(WITHHELD_ROUNDING)] += 1
                written.append({"group": group.key, "status": disclosure.WITHHELD})
                continue
            tally[disclosure.FREE] += 1
            written.append({**published, "status": disclosure.FREE})
        else:
            tally[_withheld_code(statistic, decision, group.key)] += 1
            written.append({"group": group.key, "status": disclosure.WITHHELD})
    return written


def _quantile_at_share_step(
    statistic: DeclaredStatistic,
    group: MeasuredGroup,
    decision: EdgeDecision,
    rule: disclosure.DisclosureRule,
    share_step: Optional[Fraction],
) -> Optional[Dict[str, Any]]:
    """A published ``quantile/2`` group, its three counts at the share step when one is held.

    A coarse profile of a sensitive column rounds a histogram's cells to a multiple of
    ``max(roundingBase, ceil(step * k))``, ``k`` being the group's published count. The counts of
    a ``quantile/2`` group (``k``, ``binBelow`` and ``binThrough``) are differences of such
    cells, so they are rounded to the same base, from the exact counts. The group is withheld
    (``None``) when a positive count would round to zero or the rounded counts no longer place the
    order statistic in its bin, as the output check withholds a group its rounding spoils.
    """
    published = dict(decision.rounded[group.key])
    if share_step is None:
        return published
    base = confidentiality.share_base(rule.rounding_base, share_step, published["k"])
    if base <= rule.rounding_base:
        return published
    held = replace(rule, rounding_base=base)
    exact = group.statistic
    counts = (exact.k, exact.bin_below, exact.bin_through)
    k, below, through = (disclosure.round_count(count, held) for count in counts)
    shown = (k, below, through)
    if any(count > 0 and now == 0 for count, now in zip(counts, shown, strict=True)):
        return None
    shape = statistic.shape
    if not quantile_bin_shown(
        Fraction(shape["level"]), len(statistic.edges) - 1, exact.quantile_bin, k, below, through
    ):
        return None
    return {**published, "k": k, "binBelow": below, "binThrough": through}


def _every_cell_withheld(statistic: DeclaredStatistic, decision: EdgeDecision, key: str) -> bool:
    """Whether a histogram group the check lets through holds no published cell.

    Such a group says nothing but its size, so it is withheld whole, as a group whose
    every cell is withheld always was. A quantile's group has no cells.
    """
    if statistic.kind == "quantile":
        return False
    return all(status != disclosure.FREE for status in decision.cell_status[key])


def _withheld_code(statistic: DeclaredStatistic, decision: EdgeDecision, key: str) -> str:
    """The code a withheld edge group is tallied under: its own reason, else its cells'.

    A group withheld whole because every cell is withheld counts as small (``A``) where
    one of its cells was withheld for its own size, and as secondary (``D``) otherwise.
    """
    if decision.group_status[key] != disclosure.FREE:
        return _code(decision.group_reason[key])
    codes = {
        _code(reason)
        for reason, status in zip(decision.cell_reason[key], decision.cell_status[key], strict=True)
        if status != disclosure.FREE
    }
    return disclosure.SMALL_COUNT if disclosure.SMALL_COUNT in codes else disclosure.SECONDARY


def _own_checked_groups(
    statistic: DeclaredStatistic,
    measured: MeasuredStatistic,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
    cells: Optional[_LevelCells] = None,
) -> List[Dict[str, Any]]:
    """A mean's or a support's groups, each by its own check, with the complements a failure needs."""
    groups = measured.groups
    checked = [_check_group(statistic, group, rule, fractional_bits) for group in groups]
    verdicts = [verdict for verdict, _ in checked]
    if statistic.group_by is not None:
        seed = None
        if statistic.kind == "mean" and any(group.owners for group in groups):
            seed = _keyless_withheld(statistic, measured, rule, fractional_bits, cells)
        verdicts = _suppressed(
            statistic, verdicts, measured, rule, fractional_bits, cells, _Keyed(seed=seed)
        )
    written: List[Dict[str, Any]] = []
    for group, verdict, (_, published) in zip(groups, verdicts, checked, strict=True):
        tally[verdict.status] += 1
        if verdict.published:
            written.append({**published, "status": disclosure.FREE})
        else:
            written.append({"group": group.key, "status": verdict.status})
    return written


def _published_edge_group(
    statistic: DeclaredStatistic,
    group: MeasuredGroup,
    decision: EdgeDecision,
    rule: disclosure.DisclosureRule,
    cell_tally: "Counter[str]",
    share_step: Optional[Fraction] = None,
) -> Optional[Dict[str, Any]]:
    """A published group of a histogram or a quantile, its counts rounded.

    With a *share_step* (a coarse profile's sensitive column) each cell is rounded to a multiple
    of ``max(roundingBase, ceil(step * k))``, ``k`` the group's published count; a positive cell
    that rounds to zero at that base is withheld.

    A quantile's group is spelled by the registry with its counts already rounded, and with a
    *share_step* those counts are rounded again to the same base (:func:`_quantile_at_share_step`),
    ``None`` when they can no longer place the order statistic in its bin. A
    histogram's cells are rounded here, and a cell the check withholds is ``null`` with
    status ``C`` in ``cellStatus``, which is written only when some cell is withheld.
    """
    if statistic.kind == "quantile":
        return _quantile_at_share_step(statistic, group, decision, rule, share_step)
    published = dict(group.document)
    published["k"] = disclosure.round_count(group.k + (statistic.outside_count or 0), rule)
    statuses = decision.cell_status[group.key]
    reasons = decision.cell_reason[group.key]
    field_name = "binCounts" if statistic.kind == "marginalHistogram" else "levelCounts"
    cell_rule = rule
    if share_step is not None:
        base = confidentiality.share_base(rule.rounding_base, share_step, published["k"])
        cell_rule = replace(rule, rounding_base=base)
        if base > rule.rounding_base:
            statuses = tuple(
                (
                    disclosure.WITHHELD
                    if status == disclosure.FREE
                    and not disclosure.check_rounding(count, cell_rule).published
                    else status
                )
                for count, status in zip(group.cells, statuses, strict=True)
            )
            reasons = tuple(
                "small" if status != old else reason
                for reason, status, old in zip(
                    reasons, statuses, decision.cell_status[group.key], strict=True
                )
            )
    published[field_name] = [
        disclosure.round_count(count, cell_rule) if status == disclosure.FREE else None
        for count, status in zip(group.cells, statuses, strict=True)
    ]
    if any(status != disclosure.FREE for status in statuses):
        published["cellStatus"] = list(statuses)
        cell_tally.update(
            _code(reason)
            for reason, status in zip(reasons, statuses, strict=True)
            if status != disclosure.FREE
        )
    return published


def _keyless_withheld(
    statistic: DeclaredStatistic,
    measured: MeasuredStatistic,
    rule: disclosure.DisclosureRule,
    fractional_bits: int,
    cells: Optional[_LevelCells],
) -> List[bool]:
    """Which groups of a keyed mean the same records withhold without a key.

    A key only adds strictness, cell by cell: the complements are chosen on the verdicts of the
    records alone, and the groups they withhold start withheld in the keyed choice. That choice
    then adds complements until the whole withheld set passes the keyed checks, so a keyed and
    an unkeyed profile of the same records never differ by a published figure, and the groups
    left out are never the difference of a withheld set that fails.
    """
    plain = [
        _check_group(statistic, group, rule, fractional_bits, keyless=True)[0]
        for group in measured.groups
    ]
    plain = _suppressed(statistic, plain, measured, rule, fractional_bits, cells, _KEYLESS)
    return [not verdict.published for verdict in plain]


@dataclass(frozen=True)
class _Keyed:
    """How a keyed mean's complements are chosen: on the records alone (*keyless*), or from a
    *seed* of groups that start withheld (the groups the records alone withhold)."""

    keyless: bool = False
    seed: Optional[Sequence[bool]] = None


_KEYLESS = _Keyed(keyless=True)


def _seeded(verdicts: List[disclosure.Verdict], seed: Sequence[bool]) -> List[disclosure.Verdict]:
    """*verdicts*, with each published group the *seed* marks withheld under ``D``."""
    seeded = disclosure.Verdict(disclosure.SECONDARY, "another group of the statistic is withheld")
    return [
        seeded if verdict.published and seed[at] else verdict for at, verdict in enumerate(verdicts)
    ]


def _suppressed(
    statistic: DeclaredStatistic,
    verdicts: List[disclosure.Verdict],
    measured: MeasuredStatistic,
    rule: disclosure.DisclosureRule,
    fractional_bits: int,
    cells: Optional[_LevelCells] = None,
    keyed: _Keyed = _Keyed(),
) -> List[disclosure.Verdict]:
    """A grouped mean's or support's verdicts after secondary suppression.

    A *keyed* seed marks groups that start withheld (under ``D`` where their own check passed),
    as a keyed mean's groups the records alone withhold are.

    The rows a ``groupBy`` null leaves out of every group are still in the column's
    ungrouped figures, so the published groups would give them back with the withheld
    ones: they count as one more group, checked and never written. When they cannot be
    read as the block reads them, every group that passed is withheld with ``D``.

    Groups are published beside withheld ones only where *cells*, the published level
    histogram of the ``groupBy`` column, counts the records of every group (the group's
    ``k`` is its cell): then each group's ``k`` is a count the histogram publishes, and a
    level the histogram withholds is withheld here too. The groups that failed and those
    levels are withheld with as few complements as keep what the published figures give back
    publishable (:func:`disclosure.suppress_complements`): the withheld groups, at least two,
    must pass the record-count check as one group without the hidden rows (the ``groupBy``
    column's own ``count`` leaves them out), and the check of the statistic with them.
    Without such a histogram (or where a consumer query groups by the same column, which
    chooses its own complements), every group that passed is withheld when any fails.
    """
    keyless, seed = keyed.keyless, keyed.seed
    hidden: Optional[disclosure.Verdict] = None
    left_out = measured.left_out
    if measured.left_out_unread:
        hidden = disclosure.Verdict(disclosure.SMALL_COUNT, "rows no group holds")
    elif left_out is not None:
        hidden = _check_group(statistic, left_out, rule, fractional_bits, keyless)[0]
    groups = measured.groups
    counted = (
        cells is not None
        and not measured.left_out_unread
        and all(cells.counts.get(group.key) == group.k for group in groups)
    )
    if not counted or cells is None:
        if seed is not None:
            verdicts = _seeded(verdicts, seed)
        pooled = [*verdicts, *([hidden] if hidden is not None else [])]
        return list(disclosure.suppress_secondary(pooled))[: len(verdicts)]
    held = [
        group.key not in cells.published or (seed is not None and seed[at])
        for at, group in enumerate(groups)
    ]

    def merged(positions: Sequence[int], with_hidden: bool) -> Optional[MeasuredGroup]:
        chosen = [groups[at] for at in positions]
        return _merged_group(
            statistic, [*chosen, left_out] if with_hidden and left_out is not None else chosen
        )

    def together(positions: Sequence[int]) -> disclosure.Verdict:
        found = merged(positions, True)
        if found is None:
            return disclosure.Verdict(disclosure.SMALL_COUNT, "groups that cannot be merged")
        return _check_group(statistic, found, rule, fractional_bits, keyless)[0]

    def counted_alone(positions: Sequence[int]) -> disclosure.Verdict:
        return disclosure.check_group_count(sum(groups[at].k for at in positions), rule)

    return list(disclosure.suppress_complements(verdicts, together, counted_alone, hidden, held))


def _merged_group(
    statistic: DeclaredStatistic, groups: Sequence[MeasuredGroup]
) -> Optional[MeasuredGroup]:
    """The *groups* as one group, as a reader who differences published figures forms it.

    Records are summed, the values of a mean and their grid points are joined, and the
    records each member of a support is held by are added member by member. ``None`` when
    a support's members are not known for a group, so that its holders cannot be matched.
    """
    holders: Dict[str, int] = {}
    if statistic.kind == "support":
        for group in groups:
            members = tuple(getattr(group.statistic, "support", ()))
            if len(members) != len(group.member_holders):
                return None
            for member, count in zip(members, group.member_holders, strict=True):
                holders[member] = holders.get(member, 0) + count
    return MeasuredGroup(
        key="",
        document={},
        k=sum(group.k for group in groups),
        member_holders=tuple(holders[member] for member in sorted(holders)),
        values=tuple(value for group in groups for value in group.values),
        encoded=tuple(point for group in groups for point in group.encoded),
        owners=tuple(owner for group in groups for owner in group.owners),
    )


def _check_group(
    statistic: DeclaredStatistic,
    group: MeasuredGroup,
    rule: disclosure.DisclosureRule,
    fractional_bits: int,
    keyless: bool = False,
) -> Tuple[disclosure.Verdict, Dict[str, Any]]:
    """A mean's or a support's group: its verdict, and its document as published when it allows.

    With *keyless* the group is checked on its records alone, as without a contributor key.

    Every group first passes as a count of records (``k``), which is published
    rounded; then what its statistic adds is checked as that statistic's rule says.
    """
    kind = statistic.kind
    published = dict(group.document)
    published["k"] = disclosure.round_count(group.k, rule)
    if kind == "mean":
        by = None if keyless else group.owners or None
        if by is None and group.sums is not None:
            # counted where the records are held: the same check, on the shapes of its sums
            return disclosure.check_mean_shapes(group.k, *group.sums, rule), published
        return (
            disclosure.check_mean(group.values, group.encoded, fractional_bits, rule, by),
            published,
        )
    verdict = disclosure.check_group_count(group.k, rule)
    if not verdict.published:
        return verdict, published
    if kind == "support":
        return disclosure.check_support(group.member_holders, rule), published
    raise AssertionError(f"no disclosure rule for declared statistic {statistic.identifier!r}")


def _held_negative(
    statistic: DeclaredStatistic,
    measured: MeasuredStatistic,
    rule: disclosure.DisclosureRule,
    fractional_bits: int,
) -> bool:
    """Whether a contributor's total withholds a group of a mean the profile would release.

    A group a count rule withholds first (too few records) and the rows no group holds are not
    asked: only a group whose own check reaches the totals can be withheld for a negative one.
    """
    return any(
        _check_group(statistic, group, rule, fractional_bits)[0].reason == holding.NEGATIVE
        for group in measured.groups
    )


def _row_count(rows: int, rule: disclosure.DisclosureRule, tally: "Counter[str]") -> Optional[int]:
    """The table's ``rowCount`` as published, or ``None`` when the rule withholds it."""
    verdict = disclosure.check_count(rows, rule)
    if verdict.published:
        verdict = disclosure.check_rounding(rows, rule)
    tally[verdict.status] += 1
    return disclosure.round_count(rows, rule) if verdict.published else None


def _grouped_by(statistic: Mapping[str, Any]) -> Optional[str]:
    """What a statistic is grouped by, as the report names it: a column, its bins, or a link."""
    if "groupByBins" in statistic:
        return f"{statistic['groupByBins']['column']} bins"
    if "groupByLink" in statistic:
        link = statistic["groupByLink"]
        return f"{link['parent']['table']}.{link['column']} through its link"
    group: Optional[str] = statistic.get("groupBy")
    return group


def _shape(statistic: Mapping[str, Any]) -> Optional[str]:
    """What tells two statistics of one column and definition apart in the report."""
    parts = []
    if "level" in statistic:
        parts.append(f"at level {statistic['level']}")
    if "bins" in statistic:
        bins = statistic["bins"]
        # A ladder has scores of edges: their number says which statistic it is.
        shown = ", ".join(bins) if len(bins) <= 12 else f"{len(bins) - 1} bins"
        parts.append(f"over bins {shown}" if len(bins) <= 12 else f"over {shown}")
    return " ".join(parts) or None


def _statistic_summaries(
    columns: Mapping[str, Mapping[str, Any]],
) -> Tuple[
    Tuple[NamedStatistic, ...], Tuple[NamedStatistic, ...], Tuple[PartlyNamedStatistic, ...]
]:
    """The fidelity statistics by how many of their groups were published.

    Each is named by its column, definition, groupBy and shape: first those whose every
    group was published, then those with no published group, then those with some, which
    also carry the number of groups published and the number of groups.
    """
    counted: List[PartlyNamedStatistic] = [
        (
            name,
            statistic["definition"],
            _grouped_by(statistic),
            _shape(statistic),
            sum(1 for group in statistic["groups"] if group["status"] == disclosure.FREE),
            len(statistic["groups"]),
        )
        for name, column in columns.items()
        for statistic in column.get("statistics", ())
    ]
    return (
        tuple(each[:4] for each in counted if each[4] == each[5]),
        tuple(each[:4] for each in counted if each[4] == 0),
        tuple(each for each in counted if 0 < each[4] < each[5]),
    )
