# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dates in a profile: a table's date pairs, a relationship's dates, its structural classes and exposure.

PROFILE-SPEC format 1-3-0 (section 5) lets a profile say how far apart two dates of one row, or
of a parent and its child, lie, and how many children a parent lifetime has per day it is active.
``fluxsim init`` reads those to keep generated dates inside their parents' lifetimes.

**Date pairs and relationship dates.** Each pair of DATE columns (a request lists the pairs it
asks) gets two statistics over the rows where both are known: a ``marginalHistogram/1`` of
``DAYS_BETWEEN(start, end)`` and ``order``, a ``levelHistogram/1`` over ``after``, ``before`` and
``same``. The days are counted on one fixed, public ladder of whole days (:data:`DAY_LADDER`),
**trimmed** to the bins from the first one holding a record to the last one holding one
(:func:`trimmed_span`), with the ladder's interior edges kept: the far tails and the days before
a start no record precedes are not bins of zeros the check has to protect. The two outer edges
are then the records' own, so the histogram is published only when each of the two end bins holds
at least ``minimumCell`` records: no single record places an edge, the rule a date span follows.
Otherwise the pair has no day histogram, and is named in the report.

The order is the trimmed ladder cut at day 0 and day 1, on the same outer edges, so the two
statistics count the same rows at edges they share, and **one** ``check_edge_counts`` call holds
both: the order goes in as the 3-cell (or fewer) ``marginalHistogram/1`` on those edges (the check
counts a column over its levels or over its bins, never both) and is written from that decision.
**An order level wholly outside the outer edges** (every level below day 0 when the first bin
starts at 0 or later, "same" when it starts at 1 or later, "after" when the last bin ends at 1 or
earlier) **is implied empty by them and is written as 0, status F, when the order group is
published.** Those edges stand on ``minimumCell`` records in each end bin, as a date span's do,
and that is the one reason a zero is published here. With no day histogram the order is checked
alone on :data:`ORDER_EDGES`.

**A cell a contract rule empties, with no day histogram.** ``end IS NULL OR end >= start`` says
no row is *before*. A zero cell is disclosive where the rule says so, and the check would
withhold that cell, and with it the cells it cannot tell from it. A cell a declared rule empties
tells a reader nothing the contract does not, so :func:`declared_empty_levels` names the levels a
rule empties **and the records leave empty**. The order is then checked on the ladder without
those cells (the edges inside the rule's range), and they are written afterwards as published
zeros. Never any other zero, and none inferred from the records: a rule the records break (any
level it empties holds a record) changes nothing, and neither does a rule that is not there.

**Structural classes.** ``structural: ["childless"]`` is written only where the contract declares
the parent's aggregate ``count`` of the child through the relationship and checks it ``>= 1``, or
declares ``minChildren`` of 1 or more on the relationship, its short form (and no parent has no
child, which a record counts), so the class of parents with no child is empty by the contract and
not by a count.

**Exposure.** ``children`` (the child rows whose parent's start is known) and ``activeDays``
(the whole days those parents are active inside a window) are ``count/1`` metrics under the
count and sum rules. The window comes from the parent's start column's published span histogram
(its outer edges) or from a range the contract declares for it, never from the records
otherwise; with neither the exposure is not formed. The days follow the engine's own reading
(``flux_engine/concordance/exposure_lines.py``): a DATE start is its midnight and a DATE end the
last millisecond of its day, both ends of the window count their day, and a parent whose end is
missing or before its start is active to the window's last day.

**One lifetime per parent table.** Exposures of one parent table are sums over the same parents,
so a few of them can be added and subtracted to give one parent's date back. A parent table
therefore publishes the exposure of one lifetime, under every relationship into it, and writes the
exposure of every other lifetime withheld whole, ``D``. The lifetime is chosen from the contract,
the request and the published document, never from the records (:func:`choose_lifetimes`).

Nothing here names a value: a reason names a table, columns, a relationship and a rule.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import partial
from itertools import combinations
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    MutableMapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as nodes
from fluid_build.profiler import defaults, disclosure, holding, sources
from fluid_build.profiler._stats import (
    DeclaredStatistic,
    EdgeDecision,
    MeasuredGroup,
    MeasuredStatistic,
    ReadRefused,
    Request,
    RequestTable,
    StatisticsBackend,
)

if TYPE_CHECKING:  # the runner imports this module; its names are read inside functions
    from fluid_build.profiler.runner import ExposePlan, Relationship, StageTimings

__all__ = [
    "DAY_LADDER",
    "MOST_ENTRIES",
    "ORDER_EDGES",
    "ORDER_LEVELS",
    "DateStage",
    "PairContext",
    "RelationshipAsks",
    "checked",
    "coded_cells",
    "coded_edges",
    "coded_span",
    "contract_unformed",
    "choose_lifetimes",
    "declared_empty_levels",
    "histogram",
    "read_milliseconds",
    "relationship_extras",
    "table_date_pairs",
]

#: The whole days a pair is counted in, from 10 000 years before to 10 000 years after: fixed and
#: public. Every date from year 1 to year 9999 lies inside it.
DAY_LADDER: Tuple[int, ...] = (
    -3652060,
    -36525,
    -3653,
    -366,
    -91,
    -31,
    -8,
    -1,
    0,
    1,
    2,
    8,
    31,
    91,
    181,
    366,
    731,
    1461,
    3653,
    36525,
    3652061,
)
#: The ladder cut at day 0 and day 1: before (days below 0), same (0) and after, with the
#: ladder's outer edges.
ORDER_EDGES: Tuple[int, ...] = (DAY_LADDER[0], 0, 1, DAY_LADDER[-1])
#: The levels of ``order``, in the code point order a level histogram counts in.
ORDER_LEVELS: Tuple[str, ...] = ("after", "before", "same")
#: The most entries (pairs, dates, exposures) a table or a relationship holds (PROFILE-SPEC section 5).
MOST_ENTRIES = 1024

_MS_PER_DAY = 86_400_000
_FREE = disclosure.FREE

_TIMESTAMP_PAIR = (
    "its order is on the millisecond and its days are whole, which one check cannot hold together"
)
_KEY_COLUMN = "a key of a counted relationship, which its children per parent describe"
_COARSE_COLUMN = "a sensitive column of a coarse profile, whose dates it does not release"
_SHIFTED_APART = (
    "the masking rules moved its two dates apart (a different shift family, or only one of "
    "them is shifted), so their days would show the offset"
)
_EXPOSURE_DATE = "an exposure is formed over DATE columns, whose days are whole"
_NO_DAY_HISTOGRAM = "its first or last day bin holds fewer than the least cell, so its days have no outer edge to publish"

#: Why a default profile leaves out the date pair of a validity window's own start and end: the
#: table's ``history`` states the days from each version's start to the next version's start, and
#: where a version ends at the next start the pair's days count nearly the same versions, so the
#: difference of two cells would give back a cell either withholds.
_WINDOW_PAIR = (
    "its start and end are the table's validity window, whose history states the days from one "
    "version to the next, and the two would give each other's withheld cells back"
)
_NO_WINDOW = (
    "an exposure states its window, and the parent's start has no published span or declared range"
)
_TOO_MANY = f"a profile holds at most {MOST_ENTRIES} of them"

# ---------------------------------------------------------------------------
# What a contract rule empties
# ---------------------------------------------------------------------------

#: A column as a rule names it: the relationship it is read through (``None``: the row's own) and
#: its name.
Ref = Tuple[Optional[str], str]

#: A parent's lifetime: its start column and its end column (``None``: the start alone).
Lifetime = Tuple[str, Optional[str]]

_EMPTIED = {
    ">=": frozenset({"before"}),
    ">": frozenset({"before", "same"}),
    "<=": frozenset({"after"}),
    "<": frozenset({"after", "same"}),
}
_FLIPPED = {">=": "<=", ">": "<", "<=": ">=", "<": ">"}
_EVERY_LEVEL = frozenset({"before", "same", "after"})


def _ref(node: nodes.Node) -> Optional[Ref]:
    return (node.relationship, node.name) if isinstance(node, nodes.Column) else None


def _guards(node: nodes.Node) -> Optional[Set[Ref]]:
    """The columns an ``IS NULL`` (or an ``OR`` of them) tests; ``None`` for any other text."""
    if isinstance(node, nodes.IsNull) and not node.negated:
        found = _ref(node.operand)
        return {found} if found is not None else None
    if isinstance(node, nodes.Or):
        left, right = _guards(node.left), _guards(node.right)
        return left | right if left is not None and right is not None else None
    return None


def _emptied(node: nodes.Node, start: Ref, end: Ref) -> FrozenSet[str]:
    """The levels of ``order`` that *node*, a rule's ``check``, says no row holds."""
    if isinstance(node, nodes.Or):
        # ``end IS NULL OR end >= start``: a null guard on either column of the pair.
        for guard, test in ((node.left, node.right), (node.right, node.left)):
            guarded = _guards(guard)
            if guarded is not None and guarded <= {start, end}:
                return _emptied(test, start, end)
        return frozenset()
    if isinstance(node, nodes.Compare):
        sides = (_ref(node.left), _ref(node.right))
        if sides == (end, start):
            operator = node.op
        elif sides == (start, end) and node.op in _FLIPPED:
            operator = _FLIPPED[node.op]
        else:
            return frozenset()
        return _EMPTIED.get(operator, frozenset())
    return frozenset()


def declared_empty_levels(
    checks: Sequence[str], start: Ref, end: Ref, counts: Mapping[str, int]
) -> FrozenSet[str]:
    """The levels of ``order`` a contract rule empties and the records leave empty.

    *checks* are the texts of the unconditional ``check`` rules of the table the pair is
    read in; *start* and *end* name its two columns, and *counts* are the measured rows
    ``{"before": ..., "same": ..., "after": ...}`` (days below 0, 0 and above 0). A rule empties a
    level when it is exactly ``end >= start`` (empties ``before``), ``end > start``
    (``before`` and ``same``), ``end <= start`` (``after``) or ``end < start`` (``after`` and
    ``same``), in either order of the two sides and under an ``IS NULL`` guard on either column.
    The levels a rule empties are returned only when **every** one of them holds no record: a rule
    the records break is not a declaration the profile may lean on, so nothing is returned.
    Nothing is returned either without a rule, or for rules that between them empty every level.
    """
    declared: Set[str] = set()
    for text in checks:
        try:
            declared |= _emptied(fs.parse(text), start, end)
        except fs.FluidSqlError:
            continue
    if not declared or declared >= _EVERY_LEVEL:
        return frozenset()
    if any(counts.get(level, 0) != 0 for level in declared):
        return frozenset()
    return frozenset(declared)


def _check_texts(expose: Mapping[str, Any]) -> List[str]:
    """The ``check`` of each unconditional rule of an expose: a rule with a ``when`` empties nothing."""
    contract = expose.get("contract")
    rules = contract.get("invariants") if isinstance(contract, Mapping) else None
    return [
        rule["check"]
        for rule in (rules if isinstance(rules, list) else ())
        if isinstance(rule, Mapping) and isinstance(rule.get("check"), str) and "when" not in rule
    ]


# ---------------------------------------------------------------------------
# One pair: days and order, checked together
# ---------------------------------------------------------------------------


def _kept_range(empty: FrozenSet[str]) -> Tuple[int, int]:
    """The ladder edges that stay in the check once the levels *empty* are taken out of it."""
    low, high = DAY_LADDER[0], DAY_LADDER[-1]
    if "before" in empty:
        low = 1 if "same" in empty else 0
    if "after" in empty:
        high = 0 if "same" in empty else 1
    return low, high


def _histogram(name: str, edges: Sequence[int], encode: Any) -> DeclaredStatistic:
    return DeclaredStatistic(
        identifier="marginalHistogram/1",
        kind="marginalHistogram",
        column=name,
        group_by=None,
        shape={"bins": [str(edge) for edge in edges]},
        columns=(),
        read_as={},
        edges=tuple(encode(Fraction(edge)) for edge in edges),
    )


def _widened(decision: EdgeDecision, offset: int, kept: int, full: int) -> EdgeDecision:
    """*decision* of a statistic with the declared-empty cells taken out, on all *full* cells.

    The *kept* cells starting at *offset* keep what the check decided; each cell outside them is
    one a rule empties and the records leave empty: published, as zero. A group whose kept cells
    are all withheld says nothing but its size, and is withheld whole, as it is without the rule.
    """
    reasons = decision.cell_reason[""]
    statuses = decision.cell_status[""]
    group_status = decision.group_status[""]
    group_reason = decision.group_reason.get("", "")
    if group_status == _FREE and all(status != _FREE for status in statuses):
        group_status = disclosure.WITHHELD
        group_reason = (
            "small"
            if any(reason in ("small", "rounding") for reason in reasons)
            else ("differencing")
        )
    before, after = offset, full - offset - kept
    return EdgeDecision(
        group_status={"": group_status},
        cell_status={"": (_FREE,) * before + tuple(statuses) + (_FREE,) * after},
        group_reason={"": group_reason},
        cell_reason={"": ("",) * before + tuple(reasons) + ("",) * after},
        rounded={},
    )


def _level(left: int) -> str:
    """The level of the order cell whose lower edge is *left*."""
    return "before" if left < 0 else ("same" if left == 0 else "after")


def ladder_cells(days: Counter[int]) -> List[int]:
    """The records of *days* (each day's number of records) in each bin of :data:`DAY_LADDER`.

    A day outside the ladder is placed in the nearest end bin, as ``marginalHistogram/1`` places it.
    """
    inner = DAY_LADDER[1:-1]
    cells = [0] * (len(DAY_LADDER) - 1)
    for day, count in days.items():
        cells[bisect_right(inner, day)] += count
    return cells


def trimmed_span(cells: Sequence[int], minimum_cell: int) -> Optional[Tuple[int, int]]:
    """The ladder bins a pair's histogram runs over, as ``(first, last)`` bin numbers, or ``None``.

    From the first bin of the ladder holding a record to the last one holding a record, so the
    ladder's always-empty bins (the far tails, the days before the start when none is) are not
    zeros the check must protect. The outer edges are the records' own, so they are published
    only when each of the two end bins holds at least *minimum_cell* records: no single record
    then places an edge, the rule a date span follows. With no such bins the pair has no day
    histogram.
    """
    held = [position for position, count in enumerate(cells) if count]
    if not held:
        return None
    first, last = held[0], held[-1]
    if cells[first] < minimum_cell or cells[last] < minimum_cell:
        return None
    return first, last


def coded_span(
    cells: Sequence[int],
    minimum_cell: int,
    low: Optional[int] = None,
    high: Optional[int] = None,
) -> Optional[List[Tuple[int, int]]]:
    """The bins of a ladder a history member is counted on, as ``(first, last)`` runs of its bins.

    The ladder is trimmed as :func:`trimmed_span` trims it, to the bins from the first holding a
    record to the last holding one, and an outer edge stands where its end bin holds at least
    *minimum_cell* records, the rule of a date span. Where an end bin holds fewer, it is joined to
    the bins next to it until the run holds that many, and the run then reaches out to a public
    bound: the bin *low* (at the bottom) or *high* (at the top), the ladder's ends unless the caller
    gives bins that published figures fix. That is top and bottom coding, as sdcMicro's
    ``topBotCoding`` and a global recode of the tails do, with the coded value public: no edge is
    placed by fewer than *minimum_cell* records, and a coded end says only that its bin was small,
    as a withheld cell does. The interior edges stay the ladder's. ``None`` only when the records
    together are fewer than *minimum_cell*.
    """
    held = [position for position, count in enumerate(cells) if count]
    if not held or sum(cells) < minimum_cell:
        return None
    bottom = 0 if low is None else min(low, held[0])
    top = len(cells) - 1 if high is None else max(high, held[-1])
    runs = [[position, position] for position in range(held[0], held[-1] + 1)]

    def holds(run: Sequence[int]) -> int:
        return sum(cells[run[0] : run[1] + 1])

    # each end is coded by its own outermost bin, decided before either end is folded
    fold_low = cells[held[0]] < minimum_cell
    fold_high = cells[held[-1]] < minimum_cell
    while fold_low and len(runs) > 1 and holds(runs[0]) < minimum_cell:
        runs[1][0] = runs[0][0]
        del runs[0]
    while fold_high and len(runs) > 1 and holds(runs[-1]) < minimum_cell:
        runs[-2][1] = runs[-1][1]
        del runs[-1]
    if fold_low:
        runs[0][0] = bottom
    if fold_high:
        runs[-1][1] = top
    return [(run[0], run[1]) for run in runs]


def coded_edges(ladder: Sequence[int], runs: Sequence[Tuple[int, int]]) -> List[int]:
    """The edges of *runs* (from :func:`coded_span`) on *ladder*: each run's lower edge, then the top."""
    return [ladder[first] for first, _ in runs] + [ladder[runs[-1][1] + 1]]


def coded_cells(cells: Sequence[int], runs: Sequence[Tuple[int, int]]) -> List[int]:
    """The records of each run of :func:`coded_span`."""
    return [sum(cells[first : last + 1]) for first, last in runs]


def _order_cells(cells: Sequence[int], edges: Sequence[int]) -> List[int]:
    """The records of each cell between *edges* (ladder edges), from the ladder's *cells*."""
    return [
        sum(
            count
            for count, left in zip(cells, DAY_LADDER, strict=False)
            if edges[position] <= left < edges[position + 1]
        )
        for position in range(len(edges) - 1)
    ]


def _levelled(decision: EdgeDecision, lefts: Sequence[int]) -> EdgeDecision:
    """The decision of an order's cells (lower edges *lefts*) as one of its three levels.

    A level whose cell the edges leave out lies wholly outside the published outer edges, which
    say no record is there, and is published as zero **when the group is**: those edges stand on
    at least ``minimumCell`` records in each end bin, the same rule as a date span.
    """
    if "" not in decision.cell_status:  # the group is withheld whole: it has no cells to order
        return decision
    group_status = decision.group_status[""]
    by_level = {_level(left): position for position, left in enumerate(lefts)}
    statuses, reasons = [], []
    for level in ORDER_LEVELS:
        position = by_level.get(level)
        if position is None:
            statuses.append(_FREE)
            reasons.append("")
        else:
            statuses.append(decision.cell_status[""][position])
            reasons.append(decision.cell_reason[""][position])
    return EdgeDecision(
        group_status={"": group_status},
        cell_status={"": tuple(statuses)},
        group_reason=decision.group_reason,
        cell_reason={"": tuple(reasons)},
        rounded={},
    )


def _checked(
    statistics: Sequence[Tuple[DeclaredStatistic, MeasuredStatistic]],
    *,
    name: str,
    total: int,
    rule: disclosure.DisclosureRule,
    backend: StatisticsBackend,
    timed: Tuple[Optional["StageTimings"], str],
    what: str = "the days of",
    withheld: Sequence[Mapping[str, Sequence[bool]]] = (),
) -> Tuple[EdgeDecision, ...]:
    """One ``check_edge_counts`` call over *statistics*; *withheld* marks, per statistic and group,
    the cells another rule withholds already (``True``), which the check reads as withheld."""
    from fluid_build.profiler import runner

    edged = [runner._edge_statistic(each, measured, rule) for each, measured in statistics]
    for position, marks in enumerate(withheld):
        edged[position] = _marked(edged[position], marks)
    try:
        with runner._timed(timed[0], "check", timed[1]):
            return backend.check_edge_counts(
                edged,
                total=total,
                minimum_cell=rule.minimum_cell,
                zeros_disclosive=rule.zeros_disclosive,
                round_count=lambda count: disclosure.round_count(count, rule),
            )
    except ValueError as exc:
        raise runner.ProfileError(
            "profile_edge_counts_refused",
            f"{what} {name} cannot describe one set of records: {exc}",
            {"written": "nothing", "next": "report this: the output check refused its input"},
        ) from None


def _marked(statistic: Any, marks: Mapping[str, Sequence[bool]]) -> Any:
    """*statistic* with the cells *marks* flags read as withheld by a rule of the caller."""
    cells = dict(statistic.cell_status)
    for key, flags in marks.items():
        if not any(flags):
            continue
        before = cells.get(key, (_FREE,) * len(flags))
        cells[key] = tuple(
            _LINKED if flag and status == _FREE else status
            for status, flag in zip(before, flags, strict=True)
        )
    return replace(statistic, cell_status=cells)


#: Why a cell is withheld that a check of the caller withholds before the output check runs.
_LINKED = "another statistic would give it back"

checked = _checked
histogram = _histogram


@dataclass(frozen=True)
class PairContext:
    """What every pair of one profile is counted, checked and written with."""

    rule: disclosure.DisclosureRule
    backend: StatisticsBackend
    fractional_bits: int
    tallies: Tuple["Counter[str]", "Counter[str]"]
    timed: Tuple[Optional["StageTimings"], str] = (None, "")


@dataclass(frozen=True)
class _Counted:
    """One pair's days counted on the ladder, with its ``order`` statistic and what it counts."""

    name: str
    total: int
    cells: Sequence[int]
    order: DeclaredStatistic
    order_measured: MeasuredStatistic


def _counted(days: "Counter[int]", name: str) -> _Counted:
    """The ladder cells of *days* and the ``order`` statistic they give (before, same, after)."""
    cells = ladder_cells(days)
    order = DeclaredStatistic(
        identifier="levelHistogram/1",
        kind="levelHistogram",
        column=name,
        group_by=None,
        shape={"levels": list(ORDER_LEVELS)},
        columns=(),
        read_as={},
    )
    counted = _order_cells(cells, ORDER_EDGES)
    by_level = {"before": counted[0], "same": counted[1], "after": counted[2]}
    total = sum(days.values())
    order_measured = MeasuredStatistic(
        groups=(
            MeasuredGroup(
                key="",
                document={"group": ""},
                k=total,
                cells=tuple(by_level[level] for level in ORDER_LEVELS),
            ),
        )
    )
    return _Counted(name, total, cells, order, order_measured)


def pair_entries(
    days: Counter[int],
    *,
    name: str,
    empty: FrozenSet[str],
    context: PairContext,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """The ``statistics`` entry of a pair's days (``None`` when it has none) and its ``order`` entry.

    *days* count the records of each whole-day offset from the pair's start to its end over the
    rows where both are known, and *empty* the levels a rule empties that the records leave empty
    (:func:`declared_empty_levels`; none unless the rule holds zeros disclosive).

    The days are on :data:`DAY_LADDER` trimmed to the bins from the first holding a record to the
    last holding one (:func:`trimmed_span`), published only when each of those two bins holds at
    least ``minimumCell`` records. The ladder's interior edges stay. The order is the same
    partition coarsened at day 0 and day 1, on the same outer edges, and both go through **one**
    ``check_edge_counts`` call. A level of the order wholly outside the outer edges is implied
    empty by them (those edges stand on ``minimumCell`` records each, as a date span's do) and is
    published as 0 when the order is. With no day histogram the order is checked alone on
    :data:`ORDER_EDGES`, and a level a rule empties and the records leave empty is published as 0.
    """
    counted = _counted(days, name)
    span = trimmed_span(counted.cells, context.rule.minimum_cell)
    if span is not None:
        return _trimmed_entries(counted, span, context)
    return None, _fallback_entry(counted, empty, context)


def _trimmed_entries(
    counted: _Counted, span: Tuple[int, int], context: PairContext
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """The days and the order on the trimmed outer edges, checked by one call."""
    from fluid_build.profiler import runner

    rule, backend, bits, tallies = (
        context.rule,
        context.backend,
        context.fractional_bits,
        context.tallies,
    )
    encode = backend.encoder(bits)
    first, last = span
    day_edges = DAY_LADDER[first : last + 2]
    lo, hi = day_edges[0], day_edges[-1]
    order_edges = (lo, *(edge for edge in (0, 1) if lo < edge < hi), hi)
    day_stat = _histogram(counted.name, day_edges, encode)
    day_measured = MeasuredStatistic(
        groups=(backend.count_cells(counted.cells[first : last + 1], day_edges, bits),)
    )
    coarse_stat = _histogram(counted.name, order_edges, encode)
    coarse_measured = MeasuredStatistic(
        groups=(backend.count_cells(_order_cells(counted.cells, order_edges), order_edges, bits),)
    )
    day_decision, coarse_decision = _checked(
        [(day_stat, day_measured), (coarse_stat, coarse_measured)],
        name=counted.name,
        total=counted.total,
        rule=rule,
        backend=backend,
        timed=context.timed,
    )
    return (
        runner._declared_entry(day_stat, day_measured, rule, tallies, bits, day_decision),
        runner._declared_entry(
            counted.order,
            counted.order_measured,
            rule,
            tallies,
            bits,
            _levelled(coarse_decision, order_edges[:-1]),
        ),
    )


def _fallback_entry(
    counted: _Counted, empty: FrozenSet[str], context: PairContext
) -> Dict[str, Any]:
    """The order alone, checked on :data:`ORDER_EDGES` without the levels a rule empties."""
    from fluid_build.profiler import runner

    rule, backend, bits = context.rule, context.backend, context.fractional_bits
    low, high = _kept_range(empty)
    kept_order = tuple(edge for edge in ORDER_EDGES if low <= edge <= high)
    kept_stat = _histogram(counted.name, kept_order, backend.encoder(bits))
    kept_measured = MeasuredStatistic(
        groups=(backend.count_cells(_order_cells(counted.cells, kept_order), kept_order, bits),)
    )
    (decision,) = _checked(
        [(kept_stat, kept_measured)],
        name=counted.name,
        total=counted.total,
        rule=rule,
        backend=backend,
        timed=context.timed,
    )
    levelled = decision  # a group withheld whole has no cells to widen or order
    if "" in decision.cell_status:
        widened = _widened(
            decision, ORDER_EDGES.index(kept_order[0]), len(kept_order) - 1, len(ORDER_EDGES) - 1
        )
        # The order is the 3-cell histogram's cells (before, same, after) in the order's levels.
        levelled = EdgeDecision(
            group_status=widened.group_status,
            cell_status={"": _permuted(widened.cell_status[""])},
            group_reason=widened.group_reason,
            cell_reason={"": _permuted(widened.cell_reason[""])},
            rounded={},
        )
    return runner._declared_entry(
        counted.order, counted.order_measured, rule, context.tallies, bits, levelled
    )


def _permuted(values: Sequence[Any]) -> Tuple[Any, ...]:
    """A 3-cell histogram's values (before, same, after) in the order's levels."""
    return (values[2], values[0], values[1])


def _levels(days: "Counter[int]") -> Dict[str, int]:
    return {
        "before": sum(count for day, count in days.items() if day < 0),
        "same": days.get(0, 0),
        "after": sum(count for day, count in days.items() if day > 0),
    }


def _declared_for(
    days: "Counter[int]",
    checks: Sequence[str],
    start: Ref,
    end: Ref,
    rule: disclosure.DisclosureRule,
) -> FrozenSet[str]:
    """The levels a rule of the contract empties, for a rule that holds zeros disclosive."""
    if not rule.zeros_disclosive:
        return frozenset()
    return declared_empty_levels(checks, start, end, _levels(days))


# ---------------------------------------------------------------------------
# Reading a table's dates
# ---------------------------------------------------------------------------


def read_milliseconds(
    read: sources.SourceColumns, name: str, backend: StatisticsBackend
) -> List[Optional[int]]:
    """Each value of a date or timestamp column as the registry reads it; ``None`` where null.

    Read once per table and kept (a date span, every pair and every relationship that holds the
    column share it). Raises :class:`ReadRefused` for a value the registry refuses, naming its row.
    """
    key = ("timestamp", name)
    found: Optional[List[Optional[int]]] = read.decoded.get(key)
    if found is None:
        found = [
            backend.read_value("timestamp", value, column=name, row_index=index)
            for index, value in enumerate(read.values[name])
        ]
        read.decoded[key] = found
    return found


def _milliseconds(
    read: sources.SourceColumns, name: str, backend: StatisticsBackend
) -> Optional[List[Optional[int]]]:
    """Each value of a date column as the registry reads it; ``None`` if one is not a whole day."""
    try:
        values = read_milliseconds(read, name, backend)
    except ReadRefused:
        return None
    if any(value is not None and value % _MS_PER_DAY for value in values):
        return None
    return values


@dataclass
class TableDates:
    """A table's date columns read once: ``None`` for a column with a value that is not a whole day."""

    plan: "ExposePlan"
    read: sources.SourceColumns
    backend: StatisticsBackend
    cache: Dict[str, Optional[List[Optional[int]]]] = field(default_factory=dict)
    whole_days: Dict[str, Optional[List[Optional[int]]]] = field(default_factory=dict)

    def of(self, name: str) -> Optional[List[Optional[int]]]:
        if name not in self.cache:
            self.cache[name] = _milliseconds(self.read, name, self.backend)
        return self.cache[name]

    def days_of(self, name: str) -> Optional[List[Optional[int]]]:
        """Each value of the column as the day number since the epoch (read once)."""
        if name not in self.whole_days:
            milliseconds = self.of(name)
            self.whole_days[name] = (
                None
                if milliseconds is None
                else [None if value is None else value // _MS_PER_DAY for value in milliseconds]
            )
        return self.whole_days[name]

    def records_reason(self, name: str) -> Optional[str]:
        """Why the column takes no date statistic because of its records, or ``None``."""
        if self.of(name) is None:
            return f"a value of {self.plan.expose_id}.{name} is not a whole day"
        return None

    def why_not(
        self, name: str, held: FrozenSet[str], table: str, timestamp: str = _TIMESTAMP_PAIR
    ) -> Optional[str]:
        """Why the column takes no date statistic, or ``None`` when it may.

        *timestamp* is the reason a column that is not a DATE gives.
        """
        return plan_reason(self.plan, name, held, table, timestamp) or self.records_reason(name)


def plan_reason(
    plan: "ExposePlan",
    name: str,
    held: FrozenSet[str],
    table: str,
    timestamp: str = _TIMESTAMP_PAIR,
) -> Optional[str]:
    """Why a column takes no date statistic, from the contract alone, or ``None``.

    The column is not one fluid profile reads, a key of a counted relationship, or not a DATE
    column. Whether a value is a whole day is the records' to say (:meth:`TableDates.records_reason`).
    """
    column = next((each for each in plan.columns if each.name == name), None)
    if column is None:
        return f"{table}.{name} is not a column fluid profile reads"
    if name in held:
        return _KEY_COLUMN
    if not (column.domain == "timestamp" and column.date):
        return timestamp
    return None


#: A column a date statistic reads: its table's dates, the column, the table's key columns held
#: by a counted relationship, and the table's name.
DateColumn = Tuple[TableDates, str, FrozenSet[str], str]


def first_reason(columns: Sequence[DateColumn], timestamp: str = _TIMESTAMP_PAIR) -> Optional[str]:
    """Why the columns take no date statistic together, or ``None``: the contract's reasons first.

    Every column's contract reason is looked at before any column's records, so a reason that
    is the contract's does not depend on what the records hold (:func:`plan_reasons` gives it
    without them).
    """
    plan_first = plan_reasons(
        [(each.plan, name, held, table) for each, name, held, table in columns], timestamp
    )
    if plan_first is not None:
        return plan_first
    for each, name, _, _ in columns:
        reason = each.records_reason(name)
        if reason is not None:
            return reason
    return None


def plan_reasons(
    columns: Sequence[Tuple["ExposePlan", str, FrozenSet[str], str]],
    timestamp: str = _TIMESTAMP_PAIR,
) -> Optional[str]:
    """The first of the columns' contract reasons (:func:`plan_reason`), or ``None``."""
    for plan, name, held, table in columns:
        reason = plan_reason(plan, name, held, table, timestamp)
        if reason is not None:
            return reason
    return None


def table_dates(
    shared: MutableMapping[str, TableDates],
    plan: "ExposePlan",
    read: sources.SourceColumns,
    backend: StatisticsBackend,
) -> TableDates:
    """The one :class:`TableDates` of a table, which a pair, a relationship and an exposure share.

    Each date column is read through the registry once for the whole run, not once per pair.
    """
    if plan.expose_id not in shared:
        shared[plan.expose_id] = TableDates(plan, read, backend)
    return shared[plan.expose_id]


@dataclass(frozen=True)
class DateStage:
    """What the date pairs, relationship dates and exposures of one profile read and share."""

    raw_exposes: Mapping[str, Mapping[str, Any]]
    by_expose: Mapping[str, Tuple["ExposePlan", sources.SourceColumns]]
    tables_doc: Dict[str, Dict[str, Any]]
    backend: StatisticsBackend
    rule: disclosure.DisclosureRule
    tallies: Tuple["Counter[str]", "Counter[str]"]
    fractional_bits: int
    held: Mapping[str, FrozenSet[str]]
    timings: Optional["StageTimings"]
    #: Each table's date columns, read once for the pairs, relationships and exposures.
    shared: Dict[str, TableDates] = field(default_factory=dict)
    #: The one lifetime of each parent table whose exposure is counted (:func:`choose_lifetimes`).
    lifetimes: Dict[str, Lifetime] = field(default_factory=dict)
    #: A coarse profile's sensitive columns by table: a date pair that names one is not formed.
    coarse_kept: Mapping[str, FrozenSet[str]] = field(default_factory=dict)
    #: A distorted profile's shifted columns, ``(table, column)`` to the shift family: a pair of
    #: dates that are not moved together is not formed.
    shifted: Mapping[Tuple[str, str], str] = field(default_factory=dict)

    def pair_context(self, table: str) -> PairContext:
        """What a pair of *table* is counted and written with."""
        return PairContext(
            self.rule,
            self.backend,
            self.fractional_bits,
            self.tallies,
            (self.timings, table),
        )

    def held_of(self, table: str) -> FrozenSet[str]:
        """The columns of *table* a pair, date or exposure leaves to another statistic."""
        return self.held.get(table, frozenset())

    def apart(self, first: Tuple[str, str], second: Tuple[str, str]) -> bool:
        """Whether two ``(table, column)`` dates were moved by different offsets: one shifted
        and the other not, or the two in different shift families."""
        moved = (self.shifted.get(first), self.shifted.get(second))
        return moved[0] != moved[1]


def _bounded(items: Sequence[Any], what: str) -> Tuple[List[Any], List[Tuple[str, str]]]:
    """At most :data:`MOST_ENTRIES` of *items*, and the note naming *what* when some are cut."""
    if len(items) > MOST_ENTRIES:
        return list(items[:MOST_ENTRIES]), [(f"{what} past the first {MOST_ENTRIES}", _TOO_MANY)]
    return list(items), []


def _candidate_pairs(
    plan: "ExposePlan", held: FrozenSet[str], asked: Optional[RequestTable]
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """The pairs a table is asked to form, and what is left out of them before any is read."""
    table = plan.expose_id
    notes: List[Tuple[str, str]] = []
    if asked is None:
        stamped = [
            each for each in plan.columns if each.domain == "timestamp" and each.name not in held
        ]
        names = [each.name for each in stamped if each.date]
        pairs = list(combinations(names, 2))
        notes.extend(
            (f"date pairs of {table}.{each.name}", _TIMESTAMP_PAIR)
            for each in stamped
            if not each.date and len(stamped) > 1
        )
    else:
        pairs = [(each.start, each.end) for each in asked.date_pairs]
    pairs, cut = _bounded(pairs, f"date pairs of {table}")
    notes.extend(cut)
    return pairs, notes


def _same_row_days(table: TableDates, start: str, end: str) -> "Counter[int]":
    """The whole days from *start* to *end* of each row where both are known."""
    starts, ends = table.days_of(start), table.days_of(end)
    assert starts is not None and ends is not None
    return Counter(
        stop - first
        for first, stop in zip(starts, ends, strict=True)
        if first is not None and stop is not None
    )


def table_date_pairs(
    stage: DateStage,
    plan: "ExposePlan",
    read: sources.SourceColumns,
    asked: Optional[RequestTable],
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    """A table's ``datePairs``, and each pair left out with why: ``(what, reason)``.

    Without a request, each pair of DATE columns in the contract's order, the earlier as the
    start; with one, the pairs it lists, in its order and its direction. A pair with a timestamp
    column is named and not formed. Never a value.
    """
    table = plan.expose_id
    held = stage.held_of(table)
    dates = table_dates(stage.shared, plan, read, stage.backend)
    pairs, notes = _candidate_pairs(plan, held, asked)
    kept = stage.coarse_kept.get(table, frozenset())
    if kept:
        notes.extend(
            (f"date pair {start} to {end} of {table}", _COARSE_COLUMN)
            for start, end in pairs
            if start in kept or end in kept
        )
        pairs = [(start, end) for start, end in pairs if start not in kept and end not in kept]
    apart = [(start, end) for start, end in pairs if stage.apart((table, start), (table, end))]
    notes.extend((f"date pair {start} to {end} of {table}", _SHIFTED_APART) for start, end in apart)
    pairs = [each for each in pairs if each not in apart]
    window = _window_pair(stage.raw_exposes[table]) if asked is None else None
    checks = _check_texts(stage.raw_exposes[table])
    context = stage.pair_context(table)
    entries: List[Dict[str, Any]] = []
    for start, end in pairs:
        what = f"date pair {start} to {end} of {table}"
        if window is not None and frozenset((start, end)) == window:
            notes.append((what, _WINDOW_PAIR))
            continue
        reason = first_reason([(dates, start, held, table), (dates, end, held, table)])
        if reason is not None:
            notes.append((what, reason))
            continue
        days = _same_row_days(dates, start, end)
        statistics, order = pair_entries(
            days,
            name=f"{start} to {end}",
            empty=_declared_for(days, checks, (None, start), (None, end), context.rule),
            context=context,
        )
        if statistics is None:
            notes.append((f"days of {what}", _NO_DAY_HISTOGRAM))
        entries.append(
            {
                "start": start,
                "end": end,
                "statistics": [] if statistics is None else [statistics],
                "order": order,
            }
        )
    return entries, notes


def _window_pair(expose: Mapping[str, Any]) -> Optional[FrozenSet[str]]:
    """The start and end columns of the expose's validity window, or ``None`` without one.

    Read from the contract alone, so the pair it names is left out of a default profile whether
    or not the table's history forms: the choice never depends on a record.
    """
    from fluid_build.forge_datamodel.semantics_builder import version_window

    semantics = expose.get("semantics")
    window = version_window(semantics if isinstance(semantics, Mapping) else {})
    return None if window is None else frozenset((window.start_column, window.end_column))


# ---------------------------------------------------------------------------
# A relationship: dates, structural classes, exposure
# ---------------------------------------------------------------------------


def _unique_parents(keys: Sequence[Tuple[Any, ...]]) -> Optional[Dict[Tuple[Any, ...], int]]:
    """The row of each parent key, or ``None`` when a key names two parents."""
    found: Dict[Tuple[Any, ...], int] = {}
    for position, key in enumerate(keys):
        if None in key:
            continue
        if key in found:
            return None
        found[key] = position
    return found


def _numbered(value: Any) -> Optional[Fraction]:
    try:
        return Fraction(value.text) if isinstance(value, nodes.Number) else None
    except ValueError:
        return None


def _is_at_least_one(node: nodes.Node, column: str) -> bool:
    """Whether *node* is ``column >= 1`` (or ``column > 0``, or either with the sides swapped)."""
    if not isinstance(node, nodes.Compare):
        return False
    operator, left, right = node.op, node.left, node.right
    if isinstance(right, nodes.Column) and not isinstance(left, nodes.Column):
        operator, left, right = _FLIPPED.get(operator, operator), right, left
    if _ref(left) != (None, column):
        return False
    bound = _numbered(right)
    return (operator == ">=" and bound == 1) or (operator == ">" and bound == 0)


def least_child_declared(child: Mapping[str, Any], relationship: str) -> bool:
    """Whether the *child* expose declares ``minChildren`` of 1 or more on *relationship*.

    ``minChildren`` (FLUID 0.7.7) is the least number of rows of the declaring expose that each
    row of its target has: from 1 up, every parent has a child. A value that is not a whole number
    of 1 or more (a boolean, a text, a fraction) declares nothing here; the validator names it.
    """
    semantics = child.get("semantics")
    declared = semantics.get("relationships") if isinstance(semantics, Mapping) else None
    for entry in declared if isinstance(declared, list) else ():
        if not isinstance(entry, Mapping) or entry.get("name") != relationship:
            continue
        least = entry.get("minChildren")
        if isinstance(least, bool):
            return False
        if isinstance(least, float) and least.is_integer():
            return least >= 1
        return isinstance(least, int) and least >= 1
    return False


def childless_declared(parent: Mapping[str, Any], child: str, relationship: str) -> bool:
    """Whether the contract declares every parent has a child through *relationship*.

    The parent expose holds an unconditional ``derive`` of an aggregate ``count`` of the *child*
    expose through *relationship* with no ``filter`` (every child row counts), and an
    unconditional ``check`` that the derived column is at least 1. The short form, a
    ``minChildren`` on the relationship itself, is :func:`least_child_declared`.
    """
    contract = parent.get("contract")
    rules = contract.get("invariants") if isinstance(contract, Mapping) else None
    counted: Set[str] = set()
    for rule in rules if isinstance(rules, list) else ():
        aggregate = rule.get("aggregate") if isinstance(rule, Mapping) else None
        if (
            isinstance(aggregate, Mapping)
            and isinstance(rule.get("derive"), str)
            and "when" not in rule
            and aggregate.get("function") == "count"
            and aggregate.get("from") == child
            and aggregate.get("via") == relationship
            and "filter" not in aggregate
        ):
            counted.add(rule["derive"])
    for text in _check_texts(parent):
        try:
            tree = fs.parse(text)
        except fs.FluidSqlError:
            continue
        if any(_is_at_least_one(tree, column) for column in counted):
            return True
    return False


def _window(
    expose: Mapping[str, Any], table_doc: Mapping[str, Any], column: str
) -> Optional[Tuple[int, int]]:
    """The window an exposure over *column* states: its published span's outer edges, else its range."""
    for statistic in table_doc.get("columns", {}).get(column, {}).get("statistics", ()):
        groups = statistic.get("groups", ())
        if (
            statistic.get("definition") == "marginalHistogram/1"
            and "groupBy" not in statistic
            and len(groups) == 1
            and groups[0].get("status") == _FREE
        ):
            low, high = int(statistic["bins"][0]), int(statistic["bins"][-1])
            return (low, high) if low <= high else None
    contract = expose.get("contract")
    schema = contract.get("schema") if isinstance(contract, Mapping) else None
    for entry in schema if isinstance(schema, list) else ():
        if isinstance(entry, Mapping) and entry.get("name") == column:
            declared = defaults.declared_instants(entry)
            return None if declared is None else (declared[0] * 1000, declared[1] * 1000)
    return None


def _active_days(start: int, end: Optional[int], window: Tuple[int, int]) -> int:
    """The whole days a lifetime is active in *window*, both ends' days counted (engine's reading)."""
    low, high = window[0] // _MS_PER_DAY, window[1] // _MS_PER_DAY
    first = max(start // _MS_PER_DAY, low)
    last = high if end is None or end < start else min(end // _MS_PER_DAY, high)
    return max(last - first + 1, 0)


def _count_metric(
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    value: int,
    verdict: disclosure.Verdict,
    shown: int,
    behind: int,
    named: Optional[str] = None,
) -> Dict[str, Any]:
    """A ``count/1`` metric as the document spells it: withheld when *verdict* does not publish.

    *named* is the name of the rule the check was made under, when it is not the rule's own (a
    check by contributor).
    """
    metric = next(each for each in backend.metrics() if each.name == "count")
    entry: Dict[str, Any] = {
        "definition": metric.identifier,
        "status": verdict.status,
        "sampleSize": disclosure.sample_size(behind, rule),
        "disclosure": rule.name if named is None else named,
    }
    if verdict.published:
        entry.update(metric.spell(shown))
    tally[verdict.status] += 1
    return entry


@dataclass(frozen=True)
class RelationshipAsks:
    """What one relationship is asked for: a request's lists (``None``: the defaults) and whether
    its children per parent are published, which ``structural`` describes."""

    dates: Optional[Sequence[Tuple[str, str]]]
    exposure: Optional[Sequence[Tuple[str, Optional[str]]]]
    counted: bool


@dataclass(frozen=True)
class _Sides:
    """A relationship's two tables, read once."""

    relationship: "Relationship"
    parent_dates: TableDates
    child_dates: TableDates
    parent_keys: Sequence[Tuple[Any, ...]]
    child_keys: Sequence[Tuple[Any, ...]]
    link: str

    @property
    def parent(self) -> str:
        return self.relationship.parent

    @property
    def child(self) -> str:
        return self.relationship.child


class _ReadWhenAsked(Sequence[Tuple[Any, ...]]):
    """A table's keys, read by the registry the first time one is asked for."""

    def __init__(self, read: Callable[[], Sequence[Tuple[Any, ...]]]) -> None:
        self._read = read
        self._keys: Optional[Sequence[Tuple[Any, ...]]] = None

    def _found(self) -> Sequence[Tuple[Any, ...]]:
        if self._keys is None:
            self._keys = self._read()
        return self._keys

    def __getitem__(self, at: Any) -> Any:
        return self._found()[at]

    def __iter__(self) -> Iterator[Tuple[Any, ...]]:
        return iter(self._found())

    def __len__(self) -> int:
        return len(self._found())


def _side_keys(
    stage: DateStage, expose_id: str, columns: Sequence[str]
) -> Sequence[Tuple[Any, ...]]:
    """Each row's key over *columns* of one table, as the registry reads it.

    Read now, where a value the registry refuses refuses the profile, unless the records are held
    in DuckDB with every key part of a type and of values it reads exactly
    (:func:`fluid_build.profiler._duck_related.exact_keys`): no part can be refused there, so
    the keys are read only if the dates or the exposure ask for them.
    """
    from fluid_build.profiler import _duck_related, runner

    table = stage.by_expose[expose_id]
    if _duck_related.exact_keys(table[1].values, columns, table[0]):
        return _ReadWhenAsked(partial(runner._keys, table, columns, stage.backend))
    return runner._keys(table, columns, stage.backend)


def _sides(stage: DateStage, relationship: "Relationship") -> _Sides:
    parent_id, child_id = relationship.parent, relationship.child
    parent_plan, parent_read = stage.by_expose[parent_id]
    child_plan, child_read = stage.by_expose[child_id]
    return _Sides(
        relationship,
        table_dates(stage.shared, parent_plan, parent_read, stage.backend),
        table_dates(stage.shared, child_plan, child_read, stage.backend),
        _side_keys(stage, parent_id, relationship.parent_columns),
        _side_keys(stage, child_id, relationship.child_columns),
        f"{child_id}({', '.join(relationship.child_columns)}) to {parent_id}",
    )


def _date_columns(plan: "ExposePlan", held: FrozenSet[str]) -> List[str]:
    return [
        each.name
        for each in plan.columns
        if each.domain == "timestamp" and each.date and each.name not in held
    ]


def _relationship_pairs(
    stage: DateStage, sides: _Sides, asked: Optional[Sequence[Tuple[str, str]]]
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """The parent and child columns a relationship's dates are formed over, and what is left out."""
    if asked is None:
        parents = _date_columns(sides.parent_dates.plan, stage.held_of(sides.parent))
        children = _date_columns(sides.child_dates.plan, stage.held_of(sides.child))
        pairs = [(parent, child) for parent in parents for child in children]
    else:
        pairs = list(asked)
    kept_parent = stage.coarse_kept.get(sides.parent, frozenset())
    kept_child = stage.coarse_kept.get(sides.child, frozenset())
    left_out = [
        (f"dates {sides.parent}.{parent} to {sides.child}.{child} of {sides.link}", _COARSE_COLUMN)
        for parent, child in pairs
        if parent in kept_parent or child in kept_child
    ]
    pairs = [
        (parent, child)
        for parent, child in pairs
        if parent not in kept_parent and child not in kept_child
    ]
    apart = [
        (parent, child)
        for parent, child in pairs
        if stage.apart((sides.parent, parent), (sides.child, child))
    ]
    left_out.extend(
        (f"dates {sides.parent}.{parent} to {sides.child}.{child} of {sides.link}", _SHIFTED_APART)
        for parent, child in apart
    )
    pairs = [each for each in pairs if each not in apart]
    kept, notes = _bounded(pairs, f"dates of {sides.link}")
    return kept, [*left_out, *notes]


def _dates_reason(
    stage: DateStage,
    sides: _Sides,
    columns: Tuple[str, str],
    index: Optional[Mapping[Tuple[Any, ...], int]],
) -> Optional[str]:
    """Why a parent and child date take no pair, or ``None`` when they do."""
    parent_column, child_column = columns
    reason = first_reason(
        [
            (sides.parent_dates, parent_column, stage.held_of(sides.parent), sides.parent),
            (sides.child_dates, child_column, stage.held_of(sides.child), sides.child),
        ]
    )
    if reason is None and index is None:
        reason = f"a key of {sides.parent} names more than one parent, so a child has no one parent"
    return reason


def _joined_days(
    sides: _Sides, columns: Tuple[str, str], joined: Sequence[Tuple[int, int]]
) -> "Counter[int]":
    """The whole days from each child's parent date to its own, over the rows where both are known.

    Counted by child row, so one parent's children can fill an end bin: what that leaves
    readable is :mod:`~fluid_build.profiler.disclosure`'s to say.
    """
    parent_days = sides.parent_dates.days_of(columns[0])
    child_days = sides.child_dates.days_of(columns[1])
    assert parent_days is not None and child_days is not None
    return Counter(
        child_days[row] - parent_days[parent_row]  # type: ignore[operator]
        for row, parent_row in joined
        if child_days[row] is not None and parent_days[parent_row] is not None
    )


def _date_entries(
    stage: DateStage, sides: _Sides, asked: Optional[Sequence[Tuple[str, str]]]
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    """A relationship's ``dates`` entries, and each pair left out with why."""
    pairs, notes = _relationship_pairs(stage, sides, asked)
    index = _unique_parents(sides.parent_keys) if pairs else {}
    checks = _check_texts(stage.raw_exposes[sides.child])
    context = stage.pair_context(sides.child)
    entries: List[Dict[str, Any]] = []
    joined: Optional[List[Tuple[int, int]]] = None  # each child row and its parent's, formed once
    for columns in pairs:
        parent_column, child_column = columns
        what = (
            f"dates {sides.parent}.{parent_column} to {sides.child}.{child_column} of {sides.link}"
        )
        reason = _dates_reason(stage, sides, columns, index)
        if reason is not None:
            notes.append((what, reason))
            continue
        assert index is not None
        if joined is None:
            joined = [
                (row, index[key])
                for row, key in enumerate(sides.child_keys)
                if None not in key and key in index
            ]
        days = _joined_days(sides, columns, joined)
        statistics, order = pair_entries(
            days,
            name=f"{sides.parent}.{parent_column} to {sides.child}.{child_column}",
            empty=_declared_for(
                days,
                checks,
                (sides.relationship.name, parent_column),
                (None, child_column),
                context.rule,
            ),
            context=context,
        )
        if statistics is None:
            notes.append((f"days of {what}", _NO_DAY_HISTOGRAM))
        entries.append(
            {
                "parent": parent_column,
                "child": child_column,
                "statistics": [] if statistics is None else [statistics],
                "order": order,
            }
        )
    return entries, notes


def _is_childless(stage: DateStage, sides: _Sides) -> bool:
    """Whether the class of parents with no child is empty by the contract."""
    name = sides.relationship.name
    if not (
        stage.rule.zeros_disclosive
        and (
            childless_declared(stage.raw_exposes[sides.parent], sides.child, name)
            or least_child_declared(stage.raw_exposes[sides.child], name)
        )
    ):
        return False
    children = Counter(key for key in sides.child_keys if None not in key)
    parents = sides.parent_keys
    if sides.relationship.entity:  # a row with no key names no entity, so it is no parent
        parents = [key for key in parents if None not in key]
    return all(None not in key and children.get(key, 0) > 0 for key in parents)


def relationship_extras(
    stage: DateStage, relationship: "Relationship", asks: RelationshipAsks
) -> Tuple[Dict[str, Any], List[Tuple[str, str]]]:
    """What a relationship adds to its ``relationships[]`` entry: ``dates``, ``structural``, ``exposure``.

    With *asks*' dates and exposure (a request's lists) only those are formed, else every
    parent and child DATE pair and each parent lifetime the contract orders. ``asks.counted`` says
    the relationship's children per parent are published, which ``structural`` describes. The
    second value is each ask left out with why: ``(what, reason)``. Only the lifetime
    ``stage.lifetimes`` names for the parent table is counted (:func:`choose_lifetimes`, which the
    runner calls once before the first relationship); every other lifetime's exposure is written
    withheld.
    """
    sides = _sides(stage, relationship)
    extras: Dict[str, Any] = {}
    entries, notes = _date_entries(stage, sides, asks.dates)
    if entries:
        extras["dates"] = entries
    if asks.counted and _is_childless(stage, sides):
        extras["structural"] = ["childless"]
    exposure, exposure_notes = _exposure(stage, sides, asks.exposure)
    notes.extend(exposure_notes)
    if exposure:
        extras["exposure"] = exposure
    return extras, notes


def _lifetimes(dates: TableDates, held: FrozenSet[str], checks: Sequence[str]) -> List[Lifetime]:
    """The parent lifetimes a profile states without a request: each DATE column alone, and each
    ordered pair of DATE columns a rule says does not end before it starts."""
    names = [
        each.name
        for each in dates.plan.columns
        if each.domain == "timestamp" and each.date and each.name not in held
    ]
    found: List[Lifetime] = [(name, None) for name in names]
    for first, second in combinations(names, 2):
        for start, end in ((first, second), (second, first)):
            says = frozenset().union(
                *(_safe_emptied(text, (None, start), (None, end)) for text in checks)
            )
            if "before" in says and not says >= _EVERY_LEVEL:
                found.append((start, end))
    return found


def _default_lifetimes(stage: DateStage, table: str, dates: TableDates) -> List[Lifetime]:
    """The lifetimes of *table* an exposure is formed over without a request."""
    return _lifetimes(dates, stage.held_of(table), _check_texts(stage.raw_exposes[table]))


def _rank(lifetime: Lifetime, places: Mapping[str, int]) -> Tuple[int, int, int]:
    """Where *lifetime* stands in the fixed order a table's counted lifetime is chosen in: each
    lifetime with an end before each start alone, by the places of their columns in the schema."""
    start, end = lifetime
    return (1, places[start], 0) if end is None else (0, places[start], places[end])


def choose_lifetimes(
    stage: DateStage,
    relationships: Sequence["Relationship"],
    asked: Sequence[Optional[Sequence[Lifetime]]],
) -> None:
    """Choose the one lifetime of each parent table whose exposure is counted, into ``stage.lifetimes``.

    Every exposure of a parent table is a sum over the same parents, so a signed combination of a
    few of them can give one parent's date back. With three dates ``a``, ``b`` and ``c``,
    ``(a) - (a, c) - (b) + (b, c)`` is the days from ``c`` to the window's end of the parents with
    ``a`` and ``c`` and no ``b``: one record's date when one parent is such. A check of each pair
    of exposures does not see that, and a check of a few cannot see every whole-number
    combination. So a parent table publishes the exposure of one lifetime, under every
    relationship into it (the same parents and the same window give the same days), and the
    exposure of every other lifetime is written withheld whole.

    The choice reads the contract, the request and the published document, never the records:
    among the lifetimes the relationships into a table form (*asked* holds each relationship's
    requested lifetimes, ``None`` for the defaults), the first with an end, else the first start
    alone, by the schema's order. (A table that declares a validity window has no relationship
    read into it, since a parent there has a row per version, so it has no exposure.)
    """
    formed: Dict[str, Set[Lifetime]] = {}
    for relationship, lifetimes in zip(relationships, asked, strict=True):
        table = relationship.parent
        plan, read = stage.by_expose[table]
        dates = table_dates(stage.shared, plan, read, stage.backend)
        listed = _default_lifetimes(stage, table, dates) if lifetimes is None else list(lifetimes)
        for start, end in listed[:MOST_ENTRIES]:
            if _exposure_reason(stage, table, dates, start, end)[0] is None:
                formed.setdefault(table, set()).add((start, end))
    for table, candidates in formed.items():
        places = {each.name: place for place, each in enumerate(stage.by_expose[table][0].columns)}
        stage.lifetimes[table] = min(candidates, key=partial(_rank, places=places))


def _safe_emptied(text: str, start: Ref, end: Ref) -> FrozenSet[str]:
    try:
        return _emptied(fs.parse(text), start, end)
    except fs.FluidSqlError:
        return frozenset()


def _exposure_reason(
    stage: DateStage, table: str, dates: TableDates, start: str, end: Optional[str]
) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
    """Why a lifetime of *table* forms no exposure (or its window when it does): ``(reason, window)``."""
    held = stage.held_of(table)
    kept = stage.coarse_kept.get(table, frozenset())
    if start in kept or (end is not None and end in kept):
        return _COARSE_COLUMN, None
    if end is not None and stage.apart((table, start), (table, end)):
        return _SHIFTED_APART, None
    reason = first_reason(
        [(dates, start, held, table)] + ([] if end is None else [(dates, end, held, table)]),
        _EXPOSURE_DATE,
    )
    if reason is not None:
        return reason, None
    window = _window(stage.raw_exposes[table], stage.tables_doc.get(table, {}), start)
    if window is None:
        return _NO_WINDOW, None
    return None, window


def _active_by_parent(
    sides: _Sides, start: str, end: Optional[str], window: Tuple[int, int]
) -> Tuple[Dict[int, int], Set[Tuple[Any, ...]]]:
    """Each parent row's active days in *window*, and the keys of the parents with a start."""
    starts = sides.parent_dates.of(start)
    ends = sides.parent_dates.of(end) if end is not None else None
    assert starts is not None
    days: Dict[int, int] = {}
    known: Set[Tuple[Any, ...]] = set()
    for row, first in enumerate(starts):
        if first is None:
            continue
        # A DATE end is the last millisecond of its day (the engine's reading).
        last = None if ends is None or ends[row] is None else ends[row] + _MS_PER_DAY - 1  # type: ignore[operator]
        days[row] = _active_days(first, last, window)
        if None not in sides.parent_keys[row]:
            known.add(sides.parent_keys[row])
    return days, known


def _exposure_entry(
    stage: DateStage,
    sides: _Sides,
    lifetime: Tuple[str, Optional[str]],
    window: Tuple[int, int],
) -> Dict[str, Any]:
    """One lifetime's exposure: the children and active days inside *window*."""
    start, end = lifetime
    days, known = _active_by_parent(sides, start, end, window)
    children = sum(1 for key in sides.child_keys if None not in key and key in known)
    return {
        "start": start,
        **({"end": end} if end is not None else {}),
        "children": _children_metric(stage.backend, stage.rule, stage.tallies[0], children),
        "activeDays": _days_metric(
            stage.backend,
            stage.rule,
            stage.tallies[0],
            days,
            stage.by_expose[sides.parent][1].owners,
        ),
        "window": {"start": str(window[0]), "end": str(window[1])},
    }


def _exposure(
    stage: DateStage, sides: _Sides, asked: Optional[Sequence[Lifetime]]
) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    """The relationship's ``exposure`` entries and each lifetime left out, with why.

    Only the parent table's lifetime in ``stage.lifetimes`` is counted and checked; every other
    lifetime the relationship forms is written withheld whole (:func:`_withheld_exposure`).
    """
    lifetimes = (
        _default_lifetimes(stage, sides.parent, sides.parent_dates)
        if asked is None
        else list(asked)
    )
    lifetimes, notes = _bounded(lifetimes, f"exposure of {sides.link}")
    counted = stage.lifetimes.get(sides.parent)
    entries: List[Dict[str, Any]] = []
    for start, end in lifetimes:
        span = start if end is None else f"{start} to {end}"
        reason, window = _exposure_reason(stage, sides.parent, sides.parent_dates, start, end)
        if reason is not None:
            notes.append((f"exposure {sides.parent}.{span} of {sides.link}", reason))
            continue
        assert window is not None
        if (start, end) == counted:
            entries.append(_exposure_entry(stage, sides, (start, end), window))
        else:
            entries.append(_withheld_exposure(stage, (start, end), window))
    return entries, notes


def _withheld_exposure(
    stage: DateStage, lifetime: Lifetime, window: Tuple[int, int]
) -> Dict[str, Any]:
    """The exposure of a lifetime other than its table's counted one: withheld whole, ``D``.

    Nothing is counted for it. Both its metrics carry the band every such exposure shares, since
    a count's own band is its rounded value, which withholding it is there to keep.
    """
    start, end = lifetime
    metric = next(each for each in stage.backend.metrics() if each.name == "count")
    entry: Dict[str, Any] = {"start": start, **({"end": end} if end is not None else {})}
    for key in ("children", "activeDays"):
        entry[key] = {
            "definition": metric.identifier,
            "status": disclosure.SECONDARY,
            "sampleSize": {"min": 0},
            "disclosure": stage.rule.name,
        }
        stage.tallies[0][disclosure.SECONDARY] += 1
    entry["window"] = {"start": str(window[0]), "end": str(window[1])}
    return entry


def _children_metric(
    backend: StatisticsBackend, rule: disclosure.DisclosureRule, tally: "Counter[str]", value: int
) -> Dict[str, Any]:
    """``children``: a count of records, so the count rules and the rounding."""
    verdict = disclosure.check_count(value, rule)
    if verdict.published:
        verdict = disclosure.check_rounding(value, rule)
    shown = disclosure.round_count(value, rule) if verdict.published else 0
    return _count_metric(backend, rule, tally, value, verdict, shown, value)


def _days_metric(
    backend: StatisticsBackend,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    days: Mapping[int, int],
    owners: Optional[holding.Owners] = None,
) -> Dict[str, Any]:
    """``activeDays``: a sum over the parents with a start, so the count of them and the sum rule.

    *days* is each such parent's (by row) days active. Published only when those parents pass
    the count rules and the days they are each active do not let one or two of them make up most
    of the sum. No other lifetime of the parent table publishes its days beside it
    (:func:`choose_lifetimes`), so no difference of two of them is left to check. The sum is
    exact, as a ``sum`` metric is.

    With *owners*, the parent table's contributors by row, the days are summed per contributor
    first and the dominance checks and the minimum cell read those totals (the holding step,
    :mod:`fluid_build.profiler.holding`); the rule is then named ``<rule>-by-contributor``.
    """
    parents = len(days)
    held = owners is not None
    if owners is not None and len(owners.keys) <= max(days, default=-1):
        raise AssertionError("each parent row of a keyed table has one contributor")
    verdict = disclosure.check_count(parents, rule)
    if verdict.published:
        verdict = disclosure.check_rounding(parents, rule)
    if verdict.published:
        if held and owners is not None:
            verdict = disclosure.check_sum_held(
                [owners.keys[row] for row in days],
                [Fraction(each) for each in days.values()],
                rule,
            )
        else:
            verdict = disclosure.check_sum([Fraction(each) for each in days.values()], rule)
    total = sum(days.values())
    return _count_metric(
        backend, rule, tally, total, verdict, total, parents,
        holding.rule_name(rule.name) if held else None,
    )  # fmt: skip


# ---------------------------------------------------------------------------
# What the contract alone rules out, before any record is read
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TierDates:
    """What a coarse or a distorted profile rules out of a date ask before any record is read.

    *coarse_kept* are a coarse profile's sensitive columns by table: an ask that names one is
    named as such (:data:`_COARSE_COLUMN`). *shifted* are a distorted profile's shifted columns,
    ``(table, column)`` to the shift family: an ask of two dates the masking rules move apart is
    named as such (:data:`_SHIFTED_APART`).
    """

    coarse_kept: Mapping[str, FrozenSet[str]] = field(default_factory=dict)
    shifted: Mapping[Tuple[str, str], str] = field(default_factory=dict)

    def reason(self, base: Optional[str], columns: Sequence[Tuple[str, str]]) -> Optional[str]:
        """Why the ask of the ``(table, column)`` dates *columns* is not formed: *base*, the
        reason the contract alone gives, unless the tier rules it out first."""
        if any(column in self.coarse_kept.get(table, frozenset()) for table, column in columns):
            return _COARSE_COLUMN
        if (
            base is None
            and len(columns) == 2
            and (self.shifted.get(columns[0]) != self.shifted.get(columns[1]))
        ):
            return _SHIFTED_APART
        return base


_NO_TIER = TierDates()


def _pairs_unformed(
    table: RequestTable,
    plan: "ExposePlan",
    held: Mapping[str, FrozenSet[str]],
    tier: TierDates,
) -> List[Tuple[str, str]]:
    """Each date pair asked of *table* that the contract rules out: ``(what, reason)``."""
    kept, found = _bounded(
        [(each.start, each.end) for each in table.date_pairs],
        f"date pairs of {table.expose_id}",
    )
    held_here = held.get(table.expose_id, frozenset())
    for start, end in kept:
        reason = tier.reason(
            plan_reasons(
                [
                    (plan, start, held_here, table.expose_id),
                    (plan, end, held_here, table.expose_id),
                ]
            ),
            [(table.expose_id, start), (table.expose_id, end)],
        )
        if reason is not None:
            found.append((f"date pair {start} to {end} of {table.expose_id}", reason))
    return found


def _relationship_unformed(
    request: Request,
    relationship: "Relationship",
    plans: Mapping[str, "ExposePlan"],
    held: Mapping[str, FrozenSet[str]],
    tier: TierDates,
) -> List[Tuple[str, str]]:
    """Each date and exposure asked of *relationship* that the contract rules out."""
    from fluid_build.profiler import request as asked_for

    asked_dates, asked_exposure = asked_for.relationship_dates_asks(request, relationship)
    parent, child = relationship.parent, relationship.child
    link = f"{child}({', '.join(relationship.child_columns)}) to {parent}"
    pairs, found = _bounded(asked_dates, f"dates of {link}")
    for parent_column, child_column in pairs:
        reason = tier.reason(
            plan_reasons(
                [
                    (plans[parent], parent_column, held.get(parent, frozenset()), parent),
                    (plans[child], child_column, held.get(child, frozenset()), child),
                ]
            ),
            [(parent, parent_column), (child, child_column)],
        )
        if reason is not None:
            found.append(
                (f"dates {parent}.{parent_column} to {child}.{child_column} of {link}", reason)
            )
    lifetimes, cut = _bounded(asked_exposure, f"exposure of {link}")
    found.extend(cut)
    for start, end in lifetimes:
        columns = [start] if end is None else [start, end]
        reason = tier.reason(
            plan_reasons(
                [(plans[parent], name, held.get(parent, frozenset()), parent) for name in columns],
                _EXPOSURE_DATE,
            ),
            [(parent, name) for name in columns],
        )
        if reason is not None:
            span = start if end is None else f"{start} to {end}"
            found.append((f"exposure {parent}.{span} of {link}", reason))
    return found


def contract_unformed(
    request: Request,
    plans: Mapping[str, "ExposePlan"],
    held: Mapping[str, FrozenSet[str]],
    relationships: Sequence["Relationship"],
    tier: TierDates = _NO_TIER,
) -> List[Tuple[str, str]]:
    """Each date pair, relationship date and exposure the contract rules out: ``(what, reason)``.

    The same asks, in the same words, as :func:`table_date_pairs`, :func:`_date_entries` and
    :func:`_exposure` name once the records are read, for the reasons that need none: a column
    the profile does not read, a key of a counted relationship, a column that is not a DATE, and
    the most entries a profile holds, and what the *tier* rules out (:class:`TierDates`).
    *relationships* are the declared relationships the profile reads, which a request's dates
    and exposure are asked of. Never a value.
    """
    found: List[Tuple[str, str]] = []
    for table in request.tables:
        found.extend(_pairs_unformed(table, plans[table.expose_id], held, tier))
    for relationship in relationships:
        found.extend(_relationship_unformed(request, relationship, plans, held, tier))
    return found
