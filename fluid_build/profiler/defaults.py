# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The statistics a profile carries without ``--bundle``, declared from the contract alone.

Without a Simulation to answer, the profiler declares, from the contract and never
from the records, the statistics ``fluxsim init`` reads, and writes them as a fidelity
block (SEAM-FIDELITY-SPEC §2). The registry's own grammar parses that block exactly as
it parses a Simulation's under ``--bundle``, so there is no second parser, and every
statistic passes the same output checks: ``check_edge_counts`` for the counts at a
column's edges (FLUX ADR 0012) and the ACRO rules for the rest.

- **A column typed** ``enum(...)``: ``levelHistogram/1`` over every level the type
  declares. A level no record holds is a cell of none, which the check withholds as
  ``C``, so the levels listed never depend on the records.
- **A column typed** ``boolean``, ``bool`` or ``bit``: the same, over the two levels
  ``false`` and ``true``, which flux-stats reads a boolean as. The grammar takes a
  ``support`` of written-out values on any column, so a boolean is declared as an enum of
  those two levels, and a level no record holds is a withheld cell as for an enum.
- **A number whose** ``validationRules`` **declare both ends of a range** inside its
  type: ``marginalHistogram/1`` over about ten bins of one width, exact at both ends: the
  first edge is the declared minimum and the last the declared maximum, which the last bin,
  closed at the top, holds. A side at or past the type's own bound declares
  nothing the type does not, and a range of one side is not closed: ten bins over the rest
  of the type would hold every record in one of them, so such a number takes the ladder.
- **A date or a timestamp whose** ``validationRules`` **declare both ends of a range**:
  ``quantile/2`` at the lower quartile, the median and the upper quartile, over about ten
  bins cut from that range, whose first edge is the declared minimum and last the declared
  maximum (:func:`timestamp_bins`). The bins come from the contract, never from the records.
  A range whose ends are not whole seconds, or not both declared, takes the ladder.
- **Any other number of a bounded type, a date or a timestamp**: ``quantile/2`` at the
  lower quartile, the median and the upper quartile, on a ladder fixed by the type: 0,
  ±1, ±2, ±5, ±10, ±20, ±50 ... within the type's bounds for a number, one bin per year
  from 1900 to 2100 for a date or a timestamp. No histogram is declared on a ladder: its
  end bins hold no record, so the check can tie no published cell to an end of the range,
  and it withholds a quantile beside the histogram first. Measured on ages, amounts, ids
  and counts, a histogram on the ladder published nothing, and the quantiles beside it
  nothing.
- **A grouping the contract declares**, a categorical ``semantics.dimensions`` entry on
  an ``enum`` or boolean column: each other ``enum`` or boolean column's level histogram
  per level of the grouping. Every declared level is a group, one that no record holds
  included, so the groups listed never depend on the records either; such a group
  withholds its siblings.
  One column's groupings hold at most :data:`MOST_GROUPED_CELLS` cells together: one past
  that is left out, and named.

A column gets a histogram or quantiles, never both on one set of bins: checked together,
the two let a reader who knows the check's choices tell worlds apart, as
``tests/profiler/test_disclosure_oracle.py`` found. For the same reason the runner
withholds a column's ``distinctCount`` beside a level histogram, and a number's ``sum``,
``min``, ``max``, ``quantiles`` and ``distinctCount`` beside a histogram over its declared
range, where it forms no ``mean/1``.

A number with neither a range of two ends nor a bounded type (a ``decimal`` without
``(p,s)``) gets none, and the owner is told. A record outside what the contract
declares, a level its type does not list or a value outside its type or the range,
refuses the profile, as one outside a Simulation's block does. The bins of a range are
rounded outward to the grid, which can be coarser than the column's own scale, so each
value is checked against the range itself first (:class:`DeclaredRange`).

The tolerances and the ``records`` and ``budget`` sections are fields the grammar
requires of any block; a profile reads none of them.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

__all__ = [
    "DeclaredRange",
    "DefaultPlan",
    "MOST_GROUPED_CELLS",
    "QUANTILE_LEVELS",
    "default_plan",
    "declared_range",
    "range_bins",
    "number_ladder",
    "with_key_histograms",
    "timestamp_bins",
    "declared_instants",
    "declared_instant_sides",
]

#: The quantile levels declared on every number, date and timestamp: the quartiles and
#: the median, as the ``quantiles`` metric is measured.
QUANTILE_LEVELS: Tuple[str, ...] = ("0.25", "0.5", "0.75")

#: About how many bins a declared range is cut into.
RANGE_BINS = 10

#: The bounds an integer column is read within: FLUX writes every integer as int64.
_INT64 = (-(2**63), 2**63 - 1)

#: The widest number a bin edge spells: 10^38, the widest SQL ``DECIMAL``. A wider type or
#: declared bound gets no statistic: its edges could pass the 1,000 digits flux-stats
#: writes out, which would refuse the whole profile for one column.
_WIDEST = Fraction(10) ** 38

#: The bounds a date or a timestamp is read within, and the years its ladder steps by.
_FIRST_INSTANT = "0001-01-01T00:00:00Z"
_LAST_INSTANT = "9999-12-31T23:59:59.999Z"
_LADDER_YEARS = range(1900, 2101)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

#: The first and the last whole second of the years 1 to 9999 in UTC, since the epoch: the
#: instants a bin edge can be spelled at.
_FIRST_SECOND = (datetime(1, 1, 1, tzinfo=timezone.utc) - _EPOCH).days * 86_400
_LAST_SECOND = (datetime(9999, 12, 31, tzinfo=timezone.utc) - _EPOCH).days * 86_400 + 86_399

#: The widths, in seconds, a declared timestamp range is cut by: seconds, minutes, hours,
#: days, weeks, then years by 1, 2, 5, 10 ... (:func:`timestamp_bins`).
_YEAR_SECONDS = 365 * 86_400
_INSTANT_WIDTHS: Tuple[int, ...] = (
    1, 2, 5, 10, 15, 30,
    60, 120, 300, 600, 900, 1_800,
    3_600, 7_200, 10_800, 21_600, 43_200,
    86_400, 172_800, 604_800, 1_209_600, 2_592_000, 5_184_000, 7_776_000, 15_552_000,
    _YEAR_SECONDS,
)  # fmt: skip

#: The smallest sub-unit edge a decimal's ladder takes: 2^-10, and never below the grid.
_FINEST_SUB_UNIT = 10

#: The types flux-engine reads as a boolean, and the two levels flux-stats reads one as.
BOOLEAN_TYPES = frozenset({"boolean", "bool", "bit"})
BOOLEAN_LEVELS: Tuple[str, str] = ("false", "true")

#: The most cells one column's grouped level histograms hold together, every declared level
#: of each grouping a group. Checking them together costs about the cube of the levels, so
#: a grouping past this is left out, and named: the contract alone decides, never a record.
MOST_GROUPED_CELLS = 10_000

_DISTANCE = {"type": "distance", "measure": "totalVariation", "max": "1"}
_ABSOLUTE = {"type": "absolute", "value": "1"}


@dataclass(frozen=True)
class DeclaredRange:
    """The range a number's ``validationRules`` declare, read exactly as they state it.

    The bins of a histogram over it are rounded outward to the grid, which can be coarser
    than the column's own scale, so the runner checks every value against this range
    before the value is counted: :meth:`holds` is exact, and a strict bound (``>``,
    ``<``) is not reached.
    """

    low: Fraction
    high: Fraction
    low_strict: bool = False
    high_strict: bool = False

    def holds(self, value: Fraction) -> bool:
        """Whether *value* lies in the range, each bound as strict as its rule."""
        above = value > self.low if self.low_strict else value >= self.low
        below = value < self.high if self.high_strict else value <= self.high
        return above and below


@dataclass(frozen=True)
class DefaultPlan:
    """The block a profile answers without ``--bundle``, and the columns it cannot cover.

    ``block`` is ``None`` when the contract declares nothing to answer. ``uncovered``
    names each number, date or timestamp column with no statistic, with why. ``ranges``
    holds the declared range of each column the block gives a histogram over one.
    """

    block: Optional[Dict[str, Any]]
    uncovered: Tuple[Tuple[str, str], ...] = ()
    ranges: Mapping[str, DeclaredRange] = field(default_factory=dict)
    #: The date and timestamp columns the block holds, whose bins are a ladder or a span.
    timestamps: Tuple[str, ...] = ()
    #: The columns of ``timestamps`` that hold a histogram on a span of the records' months
    #: or years (:func:`date_span`) instead of the ladder's quantiles.
    spanned: Tuple[str, ...] = ()


def declared_range(column: Mapping[str, Any]) -> Tuple[Optional[Fraction], Optional[Fraction]]:
    """The exact bounds a column's ``range`` validationRules declare: ``(low, high)``.

    The grammar is the one ``fluid test`` reads (``quality_engine.parse_range``), read
    without rounding (``parse_range_exact``). Several rules hold together, so the
    tightest bound of each side is kept. A rule the grammar does not read declares
    nothing, and so does a ``validationRules`` that is not a list.
    """
    (low, _), (high, _) = _declared_sides(column)
    return low, high


_Side = Tuple[Optional[Fraction], bool]


def _declared_sides(column: Mapping[str, Any]) -> Tuple[_Side, _Side]:
    """:func:`declared_range`'s two bounds, each with whether its rule is strict."""
    from fluid_build.providers.quality_engine import parse_range_exact

    low: _Side = (None, False)
    high: _Side = (None, False)
    rules = column.get("validationRules")
    for rule in rules if isinstance(rules, list) else ():
        if not isinstance(rule, Mapping) or str(rule.get("type") or "").lower() != "range":
            continue
        for operator, value in parse_range_exact(rule.get("constraint")):
            strict = operator in (">", "<")
            if operator in (">", ">="):
                if low[0] is None or value > low[0] or (value == low[0] and strict):
                    low = (value, strict)
            elif high[0] is None or value < high[0] or (value == high[0] and strict):
                high = (value, strict)
    return low, high


def _type_bounds(declared: Any) -> Tuple[Optional[Tuple[Fraction, Fraction]], bool]:
    """The bounds a number type holds every value within, and whether its scale is above 0.

    An integer type is read as int64. ``decimal(p,s)`` holds less than ``10^(p-s)`` either
    way. A decimal without ``(p,s)`` has no bound. The decimal is read as FLUID SQL/1
    reads one (``fluid_sql._types.column_type``), so ``decimal(0012, 02)`` is ``(12, 2)``.
    """
    from fluid_build.fluid_sql._types import NUMBER, column_type

    read = column_type(declared)
    if read is None or read.type.kind != NUMBER or read.is_float or read.type.scale is None:
        return None, False
    scale = read.type.scale
    if read.precision is None:  # an integer type
        return (Fraction(_INT64[0]), Fraction(_INT64[1])), False
    bound = Fraction(10) ** (read.precision - scale)
    if bound > _WIDEST:  # wider than any edge is spelled: no bound a bin can use
        return None, False
    return (-bound, bound), scale > 0


def _scale(declared: Any) -> Optional[int]:
    """A number type's static scale as FLUID SQL/1 reads it: 0 for an integer type."""
    from fluid_build.fluid_sql._types import column_type

    read = column_type(declared)
    return None if read is None or read.is_float else read.type.scale


def number_ladder(
    low: Fraction, high: Fraction, *, sub_unit: bool, fractional_bits: int
) -> Tuple[Fraction, ...]:
    """The edges 0, ±1, ±2, ±5, ±10, ... strictly inside ``(low, high)``, and both bounds.

    With *sub_unit*, also ±1/2, ±1/4 ... down to 2^-10 or the grid's step, whichever is
    coarser, so that a column of rates or shares has bins below 1. Every edge is a grid
    point: an integer, or a power of two the grid holds.
    """
    edges = {low, high}
    if low < 0 < high:
        edges.add(Fraction(0))
    magnitude = Fraction(1)
    while magnitude < max(-low, high):
        for step in (1, 2, 5):
            for edge in (magnitude * step, -magnitude * step):
                if low < edge < high:
                    edges.add(edge)
        magnitude *= 10
    if sub_unit:
        for power in range(1, min(_FINEST_SUB_UNIT, fractional_bits) + 1):
            for edge in (Fraction(1, 2**power), -Fraction(1, 2**power)):
                if low < edge < high:
                    edges.add(edge)
    return tuple(sorted(edges))


def range_bins(
    low: Fraction, high: Fraction, fractional_bits: int, *, integral: bool = False
) -> Tuple[Fraction, ...]:
    """About :data:`RANGE_BINS` bins over the declared range ``[low, high]``, and no wider.

    The edges are the range's two ends and the multiples of one width strictly between
    them: the narrowest of 2^-k (on the grid), 1, 2, 5, 10, 20, 50 ... that cuts the range
    into at most :data:`RANGE_BINS` bins. An *integral* column (an integer type, or a
    decimal of scale 0) takes whole widths only. The last edge is ``high``, the column's
    maximum, and the last bin is closed at the top, so it holds the maximum: an edge past
    it would leave the declared range, which flux-engine refuses (``FLX-5032``), and a
    bundle made from such a profile would read a maximum the contract never declared.
    ``between 1 and 5`` gets the edges 1, 2, 3, 4 and 5, the last bin holding 4 and 5. The
    ends are rounded outward to the grid.
    The grid can be coarser than the column's own scale, so an end bin can reach past a
    bound: the runner checks each value against the range itself before it is counted
    (:class:`DeclaredRange`).
    """
    step = Fraction(1, 2**fractional_bits)
    first = math.floor(low / step) * step
    last = math.ceil(high / step) * step
    span = high - low
    widths: List[Fraction] = (
        [] if integral else [Fraction(1, 2**power) for power in range(fractional_bits, 0, -1)]
    )
    magnitude = 1
    while not widths or widths[-1] * RANGE_BINS < span:
        widths.extend(Fraction(magnitude * scale) for scale in (1, 2, 5))
        magnitude *= 10
    width = next(each for each in widths if each * RANGE_BINS >= span)
    inner = []
    edge = (math.floor(first / width) + 1) * width
    while edge < last:
        inner.append(edge)
        edge += width
    return (first, *inner, last)


def _instant(year: int) -> str:
    return datetime(year, 1, 1, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_INSTANT_BOUND = re.compile(
    r"""^\s*(>=|<=|>|<)\s*(?:'([^']*)'|"([^"]*)"|(\S+))\s*$""",
)
_INSTANT_BETWEEN = re.compile(
    r"""^\s*between\s+(?:'([^']*)'|"([^"]*)"|(\S+))\s+and\s+(?:'([^']*)'|"([^"]*)"|(\S+))\s*$""",
    re.IGNORECASE,
)


def _read_instant(text: str) -> Optional[int]:
    """Whole seconds since the epoch of an ISO date or timestamp; ``None`` if it is not one.

    A date is midnight UTC, and a timestamp without an offset is UTC. A text with a
    fraction of a second, or past the years 1 to 9999, is not read.
    """
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00").replace("z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if moment.microsecond:
            return None
        delta = moment - _EPOCH
    except (ValueError, OverflowError):
        return None
    seconds = delta.days * 86_400 + delta.seconds
    # An offset can carry a bound past the years 1 to 9999 in UTC, where no edge is spelled:
    # "9999-12-31T23:59:59-14:00" is 10000-01-01 in UTC.
    if not _FIRST_SECOND <= seconds <= _LAST_SECOND:
        return None
    return seconds


def declared_instants(column: Mapping[str, Any]) -> Optional[Tuple[int, int]]:
    """The ``(low, high)`` seconds a date or timestamp's ``range`` validationRules declare.

    The grammar is the number range's, over quoted ISO dates and timestamps: ``">= '2024-01-01'
    and <= '2024-12-31'"`` or ``"between '2024-01-01' and '2024-12-31'"``. Several rules hold
    together, so the tightest bound of each side is kept. ``None`` unless both ends are declared,
    each a whole second, and ``low < high``: such a column takes the ladder.
    """
    bounds = _instant_bounds(column)
    if bounds is None:
        return None
    low: Optional[int] = None
    high: Optional[int] = None
    for operator, seconds in bounds:
        if operator in (">", ">="):
            low = seconds if low is None or seconds > low else low
        else:
            high = seconds if high is None or seconds < high else high
    if low is None or high is None or low >= high:
        return None
    return low, high


#: One side of a declared instant range: its seconds since the epoch and whether it is strict.
InstantSide = Optional[Tuple[int, bool]]


def declared_instant_sides(column: Mapping[str, Any]) -> Optional[Tuple[InstantSide, InstantSide]]:
    """The ``(low, high)`` a date or timestamp's ``range`` rules declare, each side on its own.

    As :func:`declared_instants` reads them, but a side no rule declares is ``None`` instead of
    voiding the pair, and each side says whether its rule is strict (``>``, ``<``). ``None`` for
    the whole range when a ``range`` rule is not one this reads (the column then declares what
    cannot be told, and a caller that clips to it does not round).
    """
    bounds = _instant_bounds(column)
    if bounds is None:
        return None
    low: InstantSide = None
    high: InstantSide = None
    for operator, seconds in bounds:
        strict = operator in (">", "<")
        if operator in (">", ">="):
            if low is None or seconds > low[0] or (seconds == low[0] and strict):
                low = (seconds, strict)
        elif high is None or seconds < high[0] or (seconds == high[0] and strict):
            high = (seconds, strict)
    return low, high


def _instant_bounds(column: Mapping[str, Any]) -> Optional[List[Tuple[str, int]]]:
    """Every bound the column's ``range`` rules state as ``(operator, seconds)``, or ``None``."""
    found: List[Tuple[str, int]] = []
    rules = column.get("validationRules")
    for rule in rules if isinstance(rules, list) else ():
        if not isinstance(rule, Mapping) or str(rule.get("type") or "").lower() != "range":
            continue
        constraint = rule.get("constraint")
        if not isinstance(constraint, str):
            continue
        between = _INSTANT_BETWEEN.match(constraint)
        pairs: List[Tuple[str, Optional[int]]] = []
        if between:
            first = next(t for t in between.groups()[:3] if t is not None)
            second = next(t for t in between.groups()[3:] if t is not None)
            pairs = [(">=", _read_instant(first)), ("<=", _read_instant(second))]
        else:
            for part in re.split(r"\s+and\s+", constraint.strip(), flags=re.IGNORECASE):
                bound = _INSTANT_BOUND.match(part)
                if not bound:
                    return None
                text = next(t for t in bound.groups()[1:] if t is not None)
                pairs.append((bound.group(1), _read_instant(text)))
        for operator, seconds in pairs:
            if seconds is None:
                return None
            found.append((operator, seconds))
    return found


def _spell(seconds: int) -> str:
    # isoformat, not strftime: strftime("%Y") leaves a year before 1000 unpadded on some
    # platforms (glibc under Python 3.11 and older), and "500-01-01T00:00:00Z" is no instant.
    return (_EPOCH + timedelta(seconds=seconds)).replace(tzinfo=None).isoformat() + "Z"


def timestamp_bins(low: int, high: int) -> Tuple[str, ...]:
    """About :data:`RANGE_BINS` bins over the declared range, as instants, and no wider.

    *low* and *high* are the declared range's ends in seconds since the epoch. The edges are
    the two ends and the multiples of one width strictly between them: the narrowest of the
    widths in :data:`_INSTANT_WIDTHS` (then years by 2, 5, 10 ...) that cuts the range into at
    most :data:`RANGE_BINS` bins. No edge lies outside ``[low, high]``.
    """
    widths = iter(_INSTANT_WIDTHS)
    magnitude = 1
    while True:
        width = next(widths, None)
        if width is None:  # past the years, by 2, 5, 10 ...
            # A tuple, not a generator: a generator would read the magnitude only once the
            # line below had already raised it, and step by 20, 50, 100 years instead.
            years = _YEAR_SECONDS * magnitude
            widths = iter((2 * years, 5 * years, 10 * years))
            magnitude *= 10
            continue
        first = (low // width + 1) * width
        # Count the multiples before listing them: a decade cut by the second is 3 * 10**8 of
        # them, and a list of that many integers is gigabytes. N inner edges cut N + 1 bins.
        if max(0, -((first - high) // width)) < RANGE_BINS:
            break
    inner = range(first, high, width)
    return tuple(_spell(each) for each in (low, *inner, high))


def _decimal(value: Fraction) -> str:
    """An exact edge as a decimal string: every edge here is a terminating decimal."""
    if value.denominator == 1:
        return str(value.numerator)
    places = 0
    while (value * 10**places).denominator != 1:
        places += 1
    scaled = value * 10**places
    digits = str(abs(scaled.numerator)).rjust(places + 1, "0")
    sign = "-" if scaled < 0 else ""
    return f"{sign}{digits[:-places]}.{digits[-places:]}"


def _dimension_columns(expose: Mapping[str, Any], names: Sequence[str]) -> List[str]:
    """The columns a categorical ``semantics.dimensions`` entry groups by, in order, once.

    A dimension names its column by ``expr`` or, without one, by its ``name``; an
    ``expr`` that is not a bare column name is a computed grouping, not a column's.
    """
    semantics = expose.get("semantics")
    dimensions = semantics.get("dimensions") if isinstance(semantics, Mapping) else None
    found: List[str] = []
    for dimension in dimensions if isinstance(dimensions, list) else ():
        if not isinstance(dimension, Mapping) or dimension.get("type") != "categorical":
            continue
        column = dimension.get("expr") or dimension.get("name")
        if isinstance(column, str) and column in names and column not in found:
            found.append(column)
    return found


#: The most bins a date span has, in months or in years.
MOST_SPAN_BINS = 240

_MS_PER_DAY = 86_400_000


def _month_start(index: int) -> int:
    """Seconds since the epoch of the first instant of month *index* (``year * 12 + month - 1``)."""
    year, month = divmod(index, 12)
    return (datetime(year, month + 1, 1, tzinfo=timezone.utc) - _EPOCH).days * 86_400


def _year_start(year: int) -> int:
    return (datetime(year, 1, 1, tzinfo=timezone.utc) - _EPOCH).days * 86_400


def date_span(
    milliseconds: Iterable[int], minimum_cell: int
) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    """The calendar bins that span a date or timestamp column's records: ``(edges, reason)``.

    *milliseconds* are the column's non-null values as the registry reads a timestamp. The
    span runs from the start of the month (UTC) holding the earliest to the start of the month
    after the one holding the latest, in calendar months when both end months each hold at
    least *minimum_cell* records and there are at most :data:`MOST_SPAN_BINS` of them; else in
    calendar years on the same two rules. Every edge is a month or a year start, spelled as
    :func:`timestamp_bins` spells one. With no such span the edges are ``None`` and the
    reason says why, in words that hold no count of the records.
    """
    return date_span_of_days(Counter(value // _MS_PER_DAY for value in milliseconds), minimum_cell)


def date_span_of_days(
    days: Mapping[int, int], minimum_cell: int
) -> Tuple[Optional[Tuple[str, ...]], Optional[str]]:
    """:func:`date_span` from the records on each epoch day (``value // 86_400_000``)."""
    held = f"its first or last month and year hold fewer than {minimum_cell} records"
    if not days:
        return None, "no record holds a value"
    months: Counter[int] = Counter()
    years: Counter[int] = Counter()
    try:
        for day, count in days.items():
            moment = _EPOCH + timedelta(days=day)
            months[moment.year * 12 + moment.month - 1] += count
            years[moment.year] += count
    except OverflowError:
        return None, f"its span is longer than {MOST_SPAN_BINS} years"
    first, last = min(months), max(months)
    if (
        months[first] >= minimum_cell
        and months[last] >= minimum_cell
        and last - first + 1 <= MOST_SPAN_BINS
        and last < 9999 * 12 + 11  # the month after December 9999 is no instant
    ):
        return tuple(_spell(_month_start(index)) for index in range(first, last + 2)), None
    first, last = min(years), max(years)
    if years[first] < minimum_cell or years[last] < minimum_cell:
        return None, held
    if last - first + 1 > MOST_SPAN_BINS:
        return None, f"its span is longer than {MOST_SPAN_BINS} years"
    if last >= 9999:  # the year after it is no instant a bin edge can be spelled at
        return None, "its last year is the last the calendar spells"
    return tuple(_spell(_year_start(year)) for year in range(first, last + 2)), None


def ladder_timestamps(
    expose: Mapping[str, Any], columns: Sequence[Any], keep: Optional[Set[str]] = None
) -> List[str]:
    """The date and timestamp columns of *columns* whose bins are the type's ladder.

    That is each whose ``validationRules`` do not declare both ends of a range
    (:func:`declared_instants`). With *keep*, only those it names.
    """
    contract = expose.get("contract")
    entries = contract.get("schema") if isinstance(contract, Mapping) else None
    schema = {
        entry["name"]: entry
        for entry in (entries if isinstance(entries, list) else ())
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
    }
    return [
        column.name
        for column in columns
        if column.domain == "timestamp"
        and declared_instants(schema.get(column.name, {})) is None
        and (keep is None or column.name in keep)
    ]


def default_plan(
    expose: Mapping[str, Any],
    columns: Sequence[Any],
    enum_levels: Callable[[str], Sequence[str]],
    fractional_bits: int,
    spans: Optional[Mapping[str, Sequence[str]]] = None,
) -> DefaultPlan:
    """The fidelity block the contract's declarations give *expose*, on the profile's grid.

    *columns* are the expose's profiled columns (``runner.ColumnPlan``: name and domain)
    and *enum_levels* reads the levels a FLUID ``enum(...)`` type declares, as the
    registry reads them (:meth:`StatisticsBackend.enum_levels`). A date or timestamp column
    with no declared range that *spans* names gets a histogram on those bins (:func:`date_span`)
    in place of the ladder's quantiles: a column has a histogram or quantiles, never both on
    one set of bins.
    """
    contract = expose.get("contract")
    entries = contract.get("schema") if isinstance(contract, Mapping) else None
    schema = {
        entry["name"]: entry
        for entry in (entries if isinstance(entries, list) else ())
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
    }
    declared: Dict[str, Any] = {}
    ranges: Dict[str, DeclaredRange] = {}
    properties: List[Dict[str, Any]] = []
    uncovered: List[Tuple[str, str]] = []
    levels: Dict[str, int] = {}
    timestamps: List[str] = []
    spanned: List[str] = []
    for column in columns:
        entry = schema.get(column.name, {})
        declared_type = entry.get("type")
        if column.domain == "category":
            if _is_boolean(declared_type):
                levels[column.name] = len(BOOLEAN_LEVELS)
                declared[column.name] = {
                    "support": {"values": list(BOOLEAN_LEVELS)},
                    "maxCardinality": len(BOOLEAN_LEVELS),
                }
                continue
            try:
                found = _levels(enum_levels, declared_type)
            except ValueError as refused:  # the registry's FLX-3001: a list it cannot read
                uncovered.append((column.name, f"its enum(...) type does not read ({refused})"))
                continue
            if found:
                levels[column.name] = found
                declared[column.name] = {"support": "declared", "maxCardinality": found}
            continue
        if column.domain == "timestamp":
            stamped = declared_instants(entry)
            if stamped is not None:  # the contract's own range, public, never the records'
                edges = list(timestamp_bins(*stamped))
            elif spans is not None and column.name in spans:
                edges = list(spans[column.name])
                declared[column.name] = {"range": {"min": edges[0], "max": edges[-1]}}
                properties.append(
                    {
                        "property": "marginalHistogram",
                        "column": column.name,
                        "bins": edges,
                        "tolerance": dict(_DISTANCE),
                    }
                )
                timestamps.append(column.name)
                spanned.append(column.name)
                continue
            else:
                edges = [_FIRST_INSTANT, *(_instant(year) for year in _LADDER_YEARS), _LAST_INSTANT]
            declared[column.name] = {"range": {"min": edges[0], "max": edges[-1]}}
            properties.extend(_quantiles(column.name, edges))
            timestamps.append(column.name)
            continue
        bounds, sub_unit = _type_bounds(declared_type)
        (low, low_strict), (high, high_strict) = _declared_sides(entry)
        if bounds is not None:
            # A side at or past the type's own bound narrows nothing: bins over the rest
            # of the type would hold every record in one of them, and publish none.
            low = low if low is not None and low > bounds[0] else None
            high = high if high is not None and high < bounds[1] else None
        if low is not None and high is not None and max(-low, high) > _WIDEST:
            uncovered.append((column.name, "its validationRules range is wider than 10^38"))
        elif low is not None and high is not None and low < high:
            integral = _scale(declared_type) == 0
            edges = [
                _decimal(edge) for edge in range_bins(low, high, fractional_bits, integral=integral)
            ]
            declared[column.name] = {"range": {"min": edges[0], "max": edges[-1]}}
            ranges[column.name] = DeclaredRange(low, high, low_strict, high_strict)
            properties.append(
                {
                    "property": "marginalHistogram",
                    "column": column.name,
                    "bins": edges,
                    "tolerance": dict(_DISTANCE),
                }
            )
        elif low is not None and high is not None:
            uncovered.append((column.name, "its validationRules range is empty or inverted"))
        elif bounds is not None:  # no range, or one of one side: the type's own ladder
            steps = number_ladder(
                bounds[0], bounds[1], sub_unit=sub_unit, fractional_bits=fractional_bits
            )
            edges = [_decimal(edge) for edge in steps]
            declared[column.name] = {"range": {"min": edges[0], "max": edges[-1]}}
            properties.extend(_quantiles(column.name, edges))
        elif low is not None or high is not None:
            uncovered.append(
                (column.name, "its validationRules range bounds one side, and its type no side")
            )
        else:
            uncovered.append(
                (column.name, "neither its type nor a validationRules range bounds it within 10^38")
            )
    for name in levels:
        properties.append(
            {"property": "levelHistogram", "column": name, "tolerance": dict(_DISTANCE)}
        )
    grouped_cells: Dict[str, int] = {}
    for by in _dimension_columns(expose, list(levels)):
        for name in levels:
            if name == by:
                continue
            cells = grouped_cells.get(name, 0) + levels[by] * levels[name]
            if cells > MOST_GROUPED_CELLS:
                uncovered.append(
                    (
                        name,
                        f"its level histogram per level of {by!r}, past the "
                        f"{MOST_GROUPED_CELLS:,} cells one column's groupings may hold",
                    )
                )
                continue
            grouped_cells[name] = cells
            properties.append(
                {
                    "property": "levelHistogram",
                    "column": name,
                    "groupBy": by,
                    "tolerance": dict(_DISTANCE),
                }
            )
    if not properties:
        return DefaultPlan(block=None, uncovered=tuple(uncovered))
    block = {
        "encoding": {"fractionalBits": fractional_bits},
        "records": {"min": 1, "max": 1},
        "budget": {"maxChecksPerState": 1},
        "columns": declared,
        "properties": properties,
    }
    return DefaultPlan(
        block=block,
        uncovered=tuple(uncovered),
        ranges=ranges,
        timestamps=tuple(timestamps),
        spanned=tuple(spanned),
    )


def with_key_histograms(
    plan: DefaultPlan, keys: Mapping[str, Sequence[str]], fractional_bits: int
) -> DefaultPlan:
    """*plan* with a level histogram on each foreign key of *keys*, over the levels it names.

    *keys* are columns the plan leaves out, each with the keys of the table released whole that
    it references, as text and in the order that table publishes them. They are public, so the
    levels are declared from the plan, as a boolean's two are, and a level no record holds is a
    cell of none, which the output check withholds. A record whose key is none of the levels is
    no cell of them: the profiler counts those as one more cell that is never written
    (:attr:`fluid_build.profiler._stats.DeclaredStatistic.outside`). A plan with no block of its
    own gets one.
    """
    if not keys:
        return plan
    block = plan.block
    if block is None:
        block = {
            "encoding": {"fractionalBits": fractional_bits},
            "records": {"min": 1, "max": 1},
            "budget": {"maxChecksPerState": 1},
            "columns": {},
            "properties": [],
        }
    declared = dict(block["columns"])
    properties = list(block["properties"])
    for name, levels in keys.items():
        declared[name] = {"support": {"values": list(levels)}, "maxCardinality": len(levels)}
        properties.append(
            {"property": "levelHistogram", "column": name, "tolerance": dict(_DISTANCE)}
        )
    return replace(plan, block={**block, "columns": declared, "properties": properties})


def public_bins(block: Optional[Mapping[str, Any]]) -> Dict[str, List[str]]:
    """The bin edges, as spelled, the contract gives each column of the declared *block*.

    A column has the edges of its first property that holds bins: its histogram when it has
    one, else the ladder of its quantiles. Every part of the profiler that cuts a number, a
    date or a timestamp into public bins takes them from here.
    """
    found: Dict[str, List[str]] = {}
    for each in block["properties"] if block is not None else ():
        if "bins" in each and each["column"] not in found:
            found[each["column"]] = list(each["bins"])
    return found


def with_timestamp_histograms(plan: DefaultPlan) -> Dict[str, Any]:
    """The block of *plan* with a histogram on the public bins of each timestamp column.

    The block the profile writes declares no histogram of a timestamp, only the quantiles on
    its ladder. The histograms added here are never written: they give a grouping by a
    timestamp, or of one, the same public bins the release uses (:func:`public_bins`). The
    block the profile writes holds none of its own, so they are the histograms of these columns.
    """
    assert plan.block is not None
    properties = list(plan.block["properties"])
    bins = public_bins(plan.block)
    for name in plan.timestamps:
        if name not in bins or name in plan.spanned:  # a span is the column's own histogram
            continue
        properties.append(
            {
                "property": "marginalHistogram",
                "column": name,
                "bins": list(bins[name]),
                "tolerance": dict(_DISTANCE),
            }
        )
    return {**plan.block, "properties": properties}


def _is_boolean(declared_type: Any) -> bool:
    """Whether a column's declared type is one of flux-engine's BOOL types."""
    text = re.sub(r"\s+", " ", str(declared_type or "").strip().lower())
    return re.sub(r"\s*\(.*\)$", "", text) in BOOLEAN_TYPES


def _levels(enum_levels: Callable[[str], Sequence[str]], declared_type: Any) -> int:
    """How many levels a column's ``enum(...)`` type declares; 0 for any other type."""
    text = str(declared_type or "")
    if not re.match(r"\s*enum\s*\(", text, re.IGNORECASE):
        return 0
    return len(enum_levels(text))


def _quantiles(column: str, edges: Sequence[str]) -> List[Dict[str, Any]]:
    return [
        {
            "property": "quantile",
            "column": column,
            "level": level,
            "bins": list(edges),
            "tolerance": dict(_ABSOLUTE),
        }
        for level in QUANTILE_LEVELS
    ]
