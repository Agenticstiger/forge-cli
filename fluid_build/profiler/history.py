# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The history of a table with a validity window (PROFILE-SPEC format 1-3-0, ``history``).

A FLUID contract declares a slowly changing dimension in ``exposes[].semantics``: one ``natural``
entity, two time dimensions that bound a version (``validityParams.isStart`` and ``isEnd``) and,
on the end dimension, ``openEnd`` and ``chain`` (RFC-versioned-relationships section 1). A default
profile (one without a request) writes the table's ``history`` when the profile reads the entity
column, the start and the end, and the start and the end are DATE columns, or timestamp columns, of
one type. ``fluxsim init`` reads it to write the bundle's history. A request of format 1-3-0
writes the history of the tables that ask for one (``history: {}``, or ``history: {columns: [...]}``
to name the candidate tracked columns), and no other: the entity, start, end and candidate columns
are read for it and profiled only if the request lists them too, and an ask the history does not
form is named with why. A private release publishes nothing outside its noise, which PROFILE-SPEC
refuses on a history outside the account, so it writes none.

**Versions.** The rows used are those whose entity column and start are known. The versions of an
entity are ordered by start, then end (an open end last), then row position. An end is open when
it is NULL, or when it equals the ``openEnd`` literal the contract declares, read as the column's
own values are read.

A table whose entity is the foreign key of a relationship the profile counts forms no history:
that relationship's children per parent are the entities by their versions with one more bin, the
parents with none, and its parents beside the history's entities (every member gives their number,
as a ``k`` or as the versions less the chain's pairs) would give that bin back, as a distinct count
of the key would (:func:`fluid_build.profiler.runner._key_columns`).

**Members.** Each is a statistic of the document, checked by the disclosure rule cell by cell, and
withheld a cell at a time. The three histograms are counted on public ladders trimmed to the bins
that hold records. An end bin of fewer than ``minimumCell`` records is joined to the bins beside it
until the run holds that many, and the run then reaches out to a public bound: the ladder's own end,
or for the first starts and the version lengths the start column's published extremes
(:func:`fluid_build.profiler.dates.coded_span`, top and bottom coding). So no outer edge is placed
by fewer than ``minimumCell`` records. Such a member is written on its whole ladder,
withheld whole, only when its records together are fewer than ``minimumCell``, or when the check
withholds its group: its bins then say nothing of where records lie.

* ``versionsPerEntity``: the entities by their number of versions, on the bins ``1, 2, 3, 5, 10,
  20`` and up, coded. It is checked as children per parent are, and then audited the way they are
  (:func:`fluid_build.profiler.disclosure.pinned_children_cells`): a reader knows the entities and
  the versions exactly (the chain's size is their difference), a first bin that starts at one
  because every entity has a version, and a trimmed top edge as a bound.
* ``firstStart``: the entities' first starts, on the public year ladder, coded. Each end that is
  not an entity's last is the next version's start, so the start column's records below an edge,
  less the first starts', are the later versions' starts (L), and the end column's less those are
  the closed last ends (C). A reader who knows the start and end columns' published counts at an
  edge (a histogram's published cells, a quantile's bin, the extremes) and the first starts there
  forms L and C: any two of the start column, the first starts and L give the third, and any two
  of the end column, L and C. So the first starts are also checked beside the two columns
  (:func:`_linked_cells`), every one of those cells as a cell of any statistic: a small cell they
  let a reader form withholds the two cells of the first starts beside the edge that sets it
  apart, until none is left; where only an outer edge sets one apart, that end is coded out to
  its public bound and the check runs again, and the member is withheld whole only when an end
  already coded out still does. The ladder's own ends are the ends of the line, where every
  count is known to every reader.
  L is 0 at every edge, known without the first starts, where the published versions per entity
  show every entity with one version. A calendar's cells are not intervals of the year ladder,
  and are not held beside them.
* ``versionLength``: the whole days from a version's start to the next version's start, on the
  ladder of days from day 0, coded.
* ``chain``: each pair of consecutive versions as ``dayBefore``, ``gap``, ``nextStart`` or
  ``overlap``. An open end, or an end after the next start, is an overlap. The contract declares
  zeros: versions of one entity never overlap, and the declared chain says how an end meets the
  next start. A level the contract empties that the records leave empty is out of the check and is
  written 0, status ``F``, after it, as a date pair's order writes a level a rule empties
  (:mod:`fluid_build.profiler.dates`). A level the contract empties that holds records is checked
  like any cell.
* ``lastVersion``: the entities by how their last version ends, ``closed`` or ``open``. A declared
  ``endMarker`` ends an entity with a marked version, so ``closed`` is a level the contract empties,
  written 0 as the chain's are. Beside the end column's NULLs it gives the rows with no entity and
  a NULL end; when those are few, both levels are withheld.
* ``columns``: each categorical column the contract declares levels for (at most 32 columns of at
  most 64 levels each): ``initial``, the value on each entity's first version, and
  ``transitions``, grouped by the column itself. Group ``a`` counts, over the levels ``b``, each
  change from ``a`` to ``b`` between consecutive versions. The diagonal (``a`` to ``a``) is zero by
  definition: it is written 0, status ``F``, and is not one of the counts decided. A reader
  holding both members beside the column's own statistics and the table's counts forms every count
  of the column's version table: the versions at a level by the level before them (the unchanged
  ones, on the diagonal, included, or the entity's start) and by the level after them (or the
  entity's end), and the sums of those. So the members are written only where no value of the
  column is NULL and the plan or the document shows it (the contract declares it ``required``, or
  its published ``count`` is ``F`` and equals the table's published ``rowCount``). At a rounding
  base above 1 the published counts do not show a few NULLs, so a published history also tells a
  reader that the column holds none: under a rule that holds zeros disclosive that is a count the
  column's own ``nullCount`` withholds, and the only one. The counts the members publish (each
  level's first versions, each change, each group's size, each member's ``sampleSize``) are then
  released one at a time, in a fixed order (:func:`_released_entries`,
  :mod:`fluid_build.profiler.cell_suppression`): a count is published only when the rule does not
  protect it and no count of the version table that the rule protects can then be worked out, and
  every decision reads only what the document publishes by then and the count it decides, so a
  withheld count tells a reader nothing it could not work out alone. A group none of whose changes
  is published is withheld whole; when no count is published, both members are written withheld
  whole, and no note says why: the release decides, not the plan. A column that a declared
  ``endMarker`` names has the marked value on a last version alone, so no change leaves it: its
  group of changes out of that level is written as zeros the contract states and not decided. The
  marker's value is matched to a level by its text, as a number or as a boolean; records that hold
  a change out of the marked level withhold the column whole. A marker that holds no level of the
  column, and a ``currentFlag``, withhold both members whole whatever the records hold, a decision
  of the plan, and one note names the column and the reason, with no count. A column the
  lifecycle's ``transitions`` name moves only along a pair they list: every other change from one
  of its levels to another is a zero the contract states, held as such by every reader's model,
  left out of the check and written 0, status ``F``, so a column whose only failing counts are
  those is published, and a group whose every change is ruled out is written as zeros. Records
  that hold a ruled-out change refuse the profile, which names the table and the column and no
  level, move or count.
  A column that a counted relationship keys on its own (a foreign key) is tracked too, where
  the profile releases the table it references whole
  (:mod:`fluid_build.profiler.references`): its levels are that table's keys, in the order it
  publishes them. The keys are text or whole numbers (an integer type, or a decimal of scale 0),
  spelled as that table spells them, and a table of fewer than three keys is not followed. A
  followed key the contract types as a number is written in the category domain, as a text key is,
  from its values' decimal text, and its number metrics are not formed (:func:`read_as_text`): the
  reader of a history tracks categorical columns only. That is decided by the plan
  (:func:`followed_columns`), before the table is measured, so no record changes it: a key that is
  then found to hold a value that is no key of its table is written as a category and named, and
  its history is not written, and so is a key whose table's history does not form. A table that
  is not published, a key that is neither text nor a whole number and a whole number key that a
  statistic the contract declares reads are named and the column is not tracked, and keeps the
  domain and the metrics it has. A published cell of
  ``initial``, a group's size and a published change into or out of a key are each a floor on the
  children of that key's parent, so the relationship that keys the column publishes no children
  per parent: its statistics are written withheld whole, a decision of the plan that reads no
  count (:func:`followed_columns`). The key's two members are then published by the same rule as
  any categorical column's, over the key's non-null values.
* ``reasons`` (with at least two tracked columns): the changes by the one tracked column that moves,
  or ``several``. Its cells and the transitions' group totals are linked: with two tracked columns
  ``several = M_a + M_b - k``, with ``M_a`` the changes of ``a`` (the sum of its transitions' group
  totals) and ``k`` the changes that move a column. The version pairs where no tracked column moves
  are the pairs less ``k``, one more cell of the same count. So ``reasons`` is published only
  when every tracked column's two members are published in full, no tracked column holds a NULL on
  a version used, and one call of the output check over its cells and that one (checked and never
  written) publishes every one. Otherwise it is written withheld whole.

A member withheld whole by these rules is ``D`` with the open band other ``D`` statistics carry.

The closed last versions in total are the end column's count less the start column's plus the
entities, where every row holds an entity and the versions chain. Those are published rounded,
each, and no check here holds the three together.

Nothing here names a value: a note names a table, columns and a reason.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from fluid_build.profiler import dates, defaults, disclosure, references, sources
from fluid_build.profiler._stats import (
    DeclaredBlock,
    DeclaredStatistic,
    EdgeDecision,
    MeasuredGroup,
    MeasuredStatistic,
    ReadRefused,
    StatisticsBackend,
)

if TYPE_CHECKING:  # the runner imports this module; its names are read inside functions
    from fluid_build.profiler.runner import ColumnPlan, ExposePlan, StageTimings

__all__ = [
    "HistoryStage",
    "MOST_COLUMNS",
    "MOST_LEVELS",
    "Prepared",
    "asked_plan",
    "chain_level",
    "form_histories",
    "length_ladder",
    "order_versions",
    "prepare_histories",
    "read_as_text",
]

#: The most tracked columns a history holds, and the most levels one of them has (public caps).
MOST_COLUMNS = 32
MOST_LEVELS = 64
#: The most versions an entity may hold for a tracked column to be released count by count where
#: the history's ``versionsPerEntity`` bounds none (its top bin coded to the ladder's end, or
#: withheld): a public cap, never read from the records. Past it the column is withheld whole. A
#: release tells a reader that no entity holds more; at the top finite edge of the ladder of
#: ``versionsPerEntity`` (20), that pins no bin of it, so the cap is never below that edge.
MOST_VERSIONS = 20

_MS_PER_DAY = 86_400_000
_FREE = disclosure.FREE
_CHAIN_LEVELS: Tuple[str, ...] = ("dayBefore", "gap", "nextStart", "overlap")
_LAST_LEVELS: Tuple[str, ...] = ("closed", "open")
_SEVERAL = "several"
#: Internal names of what the check is given beside a tracked column's versions; never written.
_NONE_MOVES = "\x00none"
_EMPTIED: Mapping[str, FrozenSet[str]] = {
    "nextStart": frozenset({"dayBefore", "gap", "overlap"}),
    "dayBefore": frozenset({"nextStart", "gap", "overlap"}),
    "none": frozenset({"nextStart", "overlap"}),
}
_PINNED = "the entities' and the versions' counts would give a withheld cell back"
_NO_WINDOW = "its semantics declare no validity window that is well formed"
_NOT_READ = "is not a column fluid profile reads"
_NAMED_BY_LIFECYCLE = (
    "a declared currentFlag names it, or an endMarker that holds none of its levels, so its "
    "history is withheld whatever the records hold"
)
_NOT_DATES = "its start and end are not DATE columns, or timestamp columns, of one type"
#: Why a table whose entity is a counted relationship's foreign key forms no history.
_COUNTED_KEY = (
    "its entity is the foreign key of a relationship this profile counts, and the history's "
    "entities beside that relationship's parents would give the parents with no version back"
)
_NO_ROWS = "no row holds both an entity and a start"
_NOT_DAYS = "a value of its start or end is not a whole day"
_NO_LEVELS = "the contract declares no levels for it"
#: Why a foreign key typed as numbers is not followed: a level histogram over it, or any other
#: statistic that reads it, would count the children of each parent, which the guard of the
#: history does not hold beside it.
_READ_BY_STATISTIC = "a statistic the contract declares reads it, and a history follows it as text"

# A row of a history: its start, whether its end is open, its end (0 when open) and its position.
_Key = Tuple[int, int, int, int]


@dataclass(frozen=True)
class HistoryStage:
    """What forming the histories of one profile reads."""

    exposes: Mapping[str, Mapping[str, Any]]
    plans: Sequence["ExposePlan"]
    reads: Sequence[sources.SourceColumns]
    declared: Sequence[Optional[DeclaredBlock]]
    #: The tables a bundle's fidelity block answers, which are left alone.
    blocks: Mapping[str, Any]
    tables_doc: Dict[str, Dict[str, Any]]
    backend: StatisticsBackend
    rule: disclosure.DisclosureRule
    tallies: Tuple["Counter[str]", "Counter[str]"]
    bits: int
    timings: Optional["StageTimings"]
    #: The ``(child table, child columns)`` of every relationship the profile counts.
    counted_keys: FrozenSet[Tuple[str, Tuple[str, ...]]] = frozenset()
    #: The tables the profile releases whole, whose keys a foreign key of a history follows.
    released: Optional[references.References] = None
    #: The tables whose history a request asks for, each with the candidate columns it names (or
    #: ``None`` for the contract's categorical columns). ``None`` as a whole: every table that
    #: declares a window is formed, as a default profile does.
    asked: Optional[Mapping[str, Optional[Tuple[str, ...]]]] = None
    #: The blocks the tables' own statistics were formed from, where those are not ``declared``
    #: (a request answers the statistics it lists, and no others). ``None``: ``declared``.
    measured: Optional[Sequence[Optional[DeclaredBlock]]] = None


@dataclass(frozen=True)
class _Version:
    start: int
    end: Optional[int]  # ``None``: open
    position: int


@dataclass(frozen=True)
class _Tracked:
    """A categorical column a history follows: its declared levels and each row's level."""

    name: str
    levels: Tuple[str, ...]
    values: Sequence[Optional[int]]  # the index of the row's level; ``None`` where null
    #: The column is a foreign key whose levels are the keys of the table it references.
    followed: bool = False


class _Unformed(Exception):
    """A history that is not formed; the message is the reason, free of any count."""


@dataclass(frozen=True)
class Prepared:
    """What a history reads of the records before any member is formed: its window, its versions
    in order and the columns it tracks, with each column left out and why."""

    window: Any
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]]
    used: Sequence[int]
    tracked: Sequence[_Tracked]
    unfollowed: Sequence[Tuple[str, str]]


@dataclass
class _Context:
    stage: HistoryStage
    plan: "ExposePlan"
    read: sources.SourceColumns
    expose_id: str
    #: The band of the entities the history's ``versionsPerEntity`` publishes, once it is
    #: written; ``None`` while it is not, or where it is withheld.
    entities: Optional[Dict[str, int]] = None
    #: The most versions an entity may hold, as the history's ``versionsPerEntity`` bounds it
    #: (:func:`_published_longest`); ``None`` while it is not written, or where it tells none.
    longest: Optional[int] = None

    @property
    def timed(self) -> Tuple[Optional["StageTimings"], str]:
        return self.stage.timings, self.expose_id

    def check(
        self,
        statistic: DeclaredStatistic,
        measured: MeasuredStatistic,
        *,
        name: str,
        total: int,
        withheld: Optional[Mapping[str, Sequence[bool]]] = None,
    ) -> EdgeDecision:
        (decision,) = dates.checked(
            [(statistic, measured)],
            name=name,
            total=total,
            rule=self.stage.rule,
            backend=self.stage.backend,
            timed=self.timed,
            what="the history of",
            withheld=(withheld,) if withheld else (),
        )
        return decision

    def entry(
        self,
        statistic: DeclaredStatistic,
        measured: MeasuredStatistic,
        decision: EdgeDecision,
    ) -> Dict[str, Any]:
        from fluid_build.profiler import runner

        stage = self.stage
        entry: Dict[str, Any] = runner._declared_entry(
            statistic, measured, stage.rule, stage.tallies, stage.bits, decision
        )
        return entry

    def withheld(
        self,
        definition: str,
        shape: Mapping[str, Any],
        keys: Sequence[str],
    ) -> Dict[str, Any]:
        """A statistic withheld whole by a rule of the history: ``D``, with the open band."""
        entry: Dict[str, Any] = {
            "definition": definition,
            "sampleSize": {"min": 0},
            "disclosure": self.stage.rule.name,
            **shape,
            "groups": [{"group": key, "status": disclosure.WITHHELD} for key in keys],
        }
        self.stage.tallies[0][disclosure.SECONDARY] += len(keys)
        return entry


# ---------------------------------------------------------------------------
# What a decision over some of the cells says of all of them
# ---------------------------------------------------------------------------


def _expanded(decision: EdgeDecision, kept: Mapping[str, Sequence[int]], full: int) -> EdgeDecision:
    """*decision* of statistics over some of the cells, as one over all *full* cells.

    *kept* holds, by group key, the positions of the cells the check saw. Every other cell is one
    the contract or the definition makes zero: published, as ``F``. A group whose kept cells are
    all withheld says nothing but its size, and is withheld whole, as it is without the zeros.
    """
    group_status = dict(decision.group_status)
    group_reason = dict(decision.group_reason)
    cell_status: Dict[str, Tuple[str, ...]] = {}
    cell_reason: Dict[str, Tuple[str, ...]] = {}
    for key, statuses in decision.cell_status.items():
        reasons = decision.cell_reason[key]
        if all(status != _FREE for status in statuses):
            group_status[key] = disclosure.WITHHELD
            small = any(reason in ("small", "rounding") for reason in reasons)
            group_reason[key] = "small" if small else "differencing"
            continue
        shown = [_FREE] * full
        why = [""] * full
        for position, status, reason in zip(kept[key], statuses, reasons, strict=True):
            shown[position], why[position] = status, reason
        cell_status[key], cell_reason[key] = tuple(shown), tuple(why)
    for key, positions in kept.items():
        if not positions:  # every cell of the group is one the contract empties: all published
            group_status[key], group_reason[key] = _FREE, ""
            cell_status[key], cell_reason[key] = (_FREE,) * full, ("",) * full
    return EdgeDecision(
        group_status=group_status,
        cell_status=cell_status,
        group_reason=group_reason,
        cell_reason=cell_reason,
        rounded={},
    )


def _level_statistic(
    name: str, levels: Sequence[str], group_by: Optional[str] = None
) -> DeclaredStatistic:
    return DeclaredStatistic(
        identifier="levelHistogram/1",
        kind="levelHistogram",
        column=name,
        group_by=group_by,
        shape={"levels": list(levels)},
        columns=(),
        read_as={},
    )


def _levels_entry(
    context: _Context,
    name: str,
    levels: Sequence[str],
    counts: Sequence[int],
    *,
    empty: FrozenSet[int] = frozenset(),
    withheld: FrozenSet[int] = frozenset(),
) -> Dict[str, Any]:
    """An ungrouped level histogram; the cells at *empty* are zero by the contract and unchecked.

    The cells at *withheld* are withheld before the output check, which withholds what they would
    otherwise give back.
    """
    backend = context.stage.backend
    statistic = _level_statistic(name, levels)
    measured = MeasuredStatistic(groups=(backend.count_levels(counts, levels),))
    kept = [position for position in range(len(levels)) if position not in empty]
    marks = {"": [position in withheld for position in kept]}
    if not empty:
        decision = context.check(statistic, measured, name=name, total=sum(counts), withheld=marks)
        return context.entry(statistic, measured, decision)
    seen_levels = [levels[position] for position in kept]
    seen = MeasuredStatistic(
        groups=(backend.count_levels([counts[position] for position in kept], seen_levels),)
    )
    decision = context.check(
        _level_statistic(name, seen_levels), seen, name=name, total=sum(counts), withheld=marks
    )
    return context.entry(statistic, measured, _expanded(decision, {"": kept}, len(levels)))


@dataclass(frozen=True)
class _Coded:
    """A member counted on a coded ladder (:func:`dates.coded_span`), checked and not yet written."""

    edges: List[int]
    statistic: DeclaredStatistic
    measured: MeasuredStatistic
    decision: EdgeDecision


def _checked_histogram(
    context: _Context,
    name: str,
    edges: Sequence[int],
    group: MeasuredGroup,
    *,
    total: int,
    audit: Optional[int] = None,
    withheld: FrozenSet[int] = frozenset(),
) -> _Coded:
    """A histogram over whole-number *edges*, checked; nothing is written or counted yet.

    With *audit*, the versions behind its entities; the cells at *withheld* are withheld before
    the output check, which withholds what they would otherwise give back.
    """
    encode = context.stage.backend.encoder(context.stage.bits)
    statistic = dates.histogram(name, edges, encode)
    measured = MeasuredStatistic(groups=(group,))
    marks = {group.key: [cell in withheld for cell in range(len(edges) - 1)]}
    decision = context.check(statistic, measured, name=name, total=total, withheld=marks)
    if audit is not None:
        decision = _audited(decision, group, audit, context.stage.rule, edges)
    return _Coded(list(edges), statistic, measured, decision)


def _audited(
    decision: EdgeDecision,
    group: MeasuredGroup,
    versions: int,
    rule: disclosure.DisclosureRule,
    edges: Sequence[int],
) -> EdgeDecision:
    """*decision* of the versions per entity, with more cells withheld until none can be worked out.

    ``check_edge_counts`` sees the entities' cells and their total. A reader can know more: the
    versions held together, which each entity holds at least one of, bound the cells as the
    children of a parent bound a count of children per parent. So the audit reads the entities'
    number and the versions' number as known exactly, every entity as holding a version, and while
    a withheld cell can be pinned it withholds the published cell of the highest lower edge too
    (:func:`disclosure.pinned_children_cells`). A trimmed top edge bounds the last bin, which the
    ladder's own top does not. It reads counts the profiler formed.
    """
    if decision.group_status[group.key] != _FREE:
        return decision
    lower = list(edges[:-1])
    upper = None if edges[-1] == _version_edges()[-1] else edges[-1]
    statuses = list(decision.cell_status[group.key])
    reasons = list(decision.cell_reason[group.key])
    while any(status == _FREE for status in statuses):
        published = [status == _FREE for status in statuses]
        if not disclosure.pinned_children_cells(
            lower, group.cells, published, versions, rule, 0, upper
        ):
            break
        heaviest = max(
            (index for index, shown in enumerate(published) if shown),
            key=lambda index: lower[index],
        )
        statuses[heaviest] = disclosure.WITHHELD
        reasons[heaviest] = _PINNED
    return EdgeDecision(
        group_status=decision.group_status,
        cell_status={**decision.cell_status, group.key: tuple(statuses)},
        group_reason=decision.group_reason,
        cell_reason={**decision.cell_reason, group.key: tuple(reasons)},
        rounded=decision.rounded,
    )


def _binned(values: Sequence[int], ladder: Sequence[int]) -> List[int]:
    """The records of *values* in each bin of *ladder*; a value outside it in the nearest end bin."""
    inner = ladder[1:-1]
    cells = [0] * (len(ladder) - 1)
    for value in values:
        cells[bisect_right(inner, value)] += 1
    return cells


def _coded(
    context: _Context,
    name: str,
    ladder: Sequence[int],
    values: Sequence[int],
    *,
    total: int,
    audit: Optional[int] = None,
    withheld: FrozenSet[int] = frozenset(),
    bounds: Tuple[Optional[int], Optional[int]] = (None, None),
    forced: FrozenSet[str] = frozenset(),
) -> Optional[_Coded]:
    """A member counted on *ladder* trimmed and coded at its ends (:func:`dates.coded_span`).

    *bounds* are the public values a coded end reaches out to, on the ladder's scale (``None``:
    the ladder's own end). *forced* names the ends (``"low"``, ``"high"``) coded out to that bound
    whatever their end bin holds, so that the edge there is a public one. ``None`` when no bins
    can stand: the records are fewer than the least cell in all.
    """
    cells = _binned(values, ladder)
    inner = ladder[1:-1]
    low, high = (None if bound is None else bisect_right(inner, bound) for bound in bounds)
    runs = dates.coded_span(cells, context.stage.rule.minimum_cell, low, high)
    if runs is None:
        return None
    held = [at for at, count in enumerate(cells) if count]
    if "low" in forced:
        bottom = 0 if low is None else min(low, held[0])
        runs[0] = (min(runs[0][0], bottom), runs[0][1])
    if "high" in forced:
        top = len(cells) - 1 if high is None else max(high, held[-1])
        runs[-1] = (runs[-1][0], max(runs[-1][1], top))
    edges = dates.coded_edges(ladder, runs)
    group = context.stage.backend.count_cells(
        dates.coded_cells(cells, runs), edges, context.stage.bits
    )
    return _checked_histogram(
        context, name, edges, group, total=total, audit=audit, withheld=withheld
    )


def _written(context: _Context, coded: Optional[_Coded], ladder: Sequence[int]) -> Dict[str, Any]:
    """The entry of a coded member, or, with none, the member on *ladder* withheld whole."""
    statuses = () if coded is None else coded.decision.cell_status.get("", ())
    if coded is None or coded.decision.group_status.get("") != _FREE or _FREE not in statuses:
        # a coded ladder's outer edges are the records' own: with no group published, the
        # member is written on the whole ladder, so its bins say nothing of where records lie
        return context.withheld("marginalHistogram/1", {"bins": [str(e) for e in ladder]}, [""])
    return context.entry(coded.statistic, coded.measured, coded.decision)


def _version_edges() -> Tuple[int, ...]:
    """The bins of versions per entity: the children per parent's, from one."""
    from fluid_build.profiler import runner

    return runner.CHILDREN_EDGES[1:]


# ---------------------------------------------------------------------------
# Reading the table
# ---------------------------------------------------------------------------


def _instants(context: _Context, name: str, date_column: bool) -> List[Optional[int]]:
    """Each value of a start or end column in epoch milliseconds; ``None`` where null."""
    try:
        values = dates.read_milliseconds(context.read, name, context.stage.backend)
    except ReadRefused:
        raise _Unformed(
            f"a value of {context.expose_id}.{name} is not one the column reads"
        ) from None
    if date_column and any(value is not None and value % _MS_PER_DAY for value in values):
        raise _Unformed(_NOT_DAYS)
    return values


def _open_literal(
    context: _Context, name: str, date_column: bool, literal: Optional[str]
) -> Optional[int]:
    """The instant the ``openEnd`` literal is, read as the column's own values are."""
    if literal is None:
        return None
    from fluid_build.profiler import runner

    value: Any = runner._as_day(literal) if date_column else literal
    try:
        found = context.stage.backend.read_value("timestamp", value, column=name, row_index=0)
    except ReadRefused:
        raise _Unformed(f"its openEnd is not a value {context.expose_id}.{name} can hold") from None
    if date_column and found % _MS_PER_DAY:
        raise _Unformed(_NOT_DAYS)
    return int(found)


def _window(context: _Context, expose: Mapping[str, Any]) -> Any:
    """The expose's well formed window, and which columns it names: or why there is none."""
    from fluid_build.forge_datamodel.semantics_builder import version_window

    semantics = expose.get("semantics")
    window = version_window(semantics if isinstance(semantics, Mapping) else {})
    if window is None:
        raise _Unformed(_NO_WINDOW)
    columns = {column.name: column for column in context.plan.columns}
    for name in (window.key, window.start_column, window.end_column):
        if name not in columns:
            raise _Unformed(f"{context.expose_id}.{name} {_NOT_READ}")
    start, end = columns[window.start_column], columns[window.end_column]
    if start.domain != "timestamp" or end.domain != "timestamp" or start.date != end.date:
        raise _Unformed(_NOT_DATES)
    if len({window.key, window.start_column, window.end_column}) != 3:
        raise _Unformed("its entity, start and end are not three different columns")
    return window


def order_versions(
    keys: Sequence[Optional[Any]],
    starts: Sequence[Optional[int]],
    ends: Sequence[Optional[int]],
    literal: Optional[int],
) -> Tuple[Dict[Any, List[_Version]], List[int]]:
    """Each entity's versions in order, and the position of each row used.

    A row is used when its entity (*keys*, ``None`` where it holds none) and its start are known.
    The versions of an entity are ordered by start, then end (an open end last), then row position.
    An end is open when it is ``None`` or equals the ``openEnd`` *literal* of the contract.
    """
    held: Dict[Any, List[Tuple[_Key, _Version]]] = {}
    used: List[int] = []
    for position, (key, start, end) in enumerate(zip(keys, starts, ends, strict=True)):
        if key is None or start is None:
            continue
        used.append(position)
        closed = end is not None and end != literal
        version = _Version(start, end if closed else None, position)
        order = (start, 0 if closed else 1, end if closed and end is not None else 0, position)
        held.setdefault(key, []).append((order, version))
    return {
        key: [version for _, version in sorted(versions, key=lambda each: each[0])]
        for key, versions in held.items()
    }, used


def _ordered(
    context: _Context, window: Any
) -> Tuple[Dict[Tuple[Any, ...], List[_Version]], List[int]]:
    """Each entity's versions in order, and the position of each row used."""
    from fluid_build.profiler import runner

    date_column = next(
        column.date for column in context.plan.columns if column.name == window.start_column
    )
    keys = runner._keys((context.plan, context.read), (window.key,), context.stage.backend)
    starts = _instants(context, window.start_column, date_column)
    ends = _instants(context, window.end_column, date_column)
    literal = _open_literal(context, window.end_column, date_column, window.open_end)
    held, used = order_versions(
        [None if None in key else key for key in keys], starts, ends, literal
    )
    if not held:
        raise _Unformed(_NO_ROWS)
    return held, used


# ---------------------------------------------------------------------------
# The members
# ---------------------------------------------------------------------------


def _published_longest(entry: Mapping[str, Any]) -> Optional[int]:
    """The most versions an entity may hold, as a written ``versionsPerEntity`` bounds it.

    One below the top edge it writes, its bins being half open; ``None`` where it writes no edges
    or its top bin runs to the ladder's end, which bounds nothing.
    """
    bins = entry.get("bins") if isinstance(entry, Mapping) else None
    if not bins:
        return None
    top = int(bins[-1])
    return None if top >= _version_edges()[-1] else top - 1


def _versions_per_entity(
    context: _Context, stations: Mapping[Tuple[Any, ...], Sequence[_Version]], versions: int
) -> Dict[str, Any]:
    counts = [len(held) for held in stations.values()]
    ladder = _version_edges()
    name = f"{context.expose_id} versions per entity"
    return _written(
        context, _coded(context, name, ladder, counts, total=len(counts), audit=versions), ladder
    )


def _year_ladder() -> List[int]:
    """The public ladder of the years ``defaults`` cuts a date on, in epoch milliseconds.

    From the first instant a timestamp holds, the start of each year from 1900 to 2100, to the
    last millisecond of year 9999.
    """
    return [
        defaults._FIRST_SECOND * 1000,
        *(defaults._year_start(year) * 1000 for year in defaults._LADDER_YEARS),
        defaults._LAST_SECOND * 1000 + 999,
    ]


# ---------------------------------------------------------------------------
# First starts beside the start and end columns
# ---------------------------------------------------------------------------

#: The series a reader holds beside the first starts, S = F + L and N = L + C: any two of each three
#: give the third.
_TRIOS = (("S", "F", "L"), ("N", "L", "C"))


@dataclass(frozen=True)
class _Published:
    """Where a reader knows a date column's records below an edge, from what the column publishes.

    *edges* are the edges of every published count of the column (a histogram's published cells,
    a ``quantile/2`` group's two edges), read as known outright, which errs toward the reader;
    *below* and *above* the published minimum and maximum, below and beyond which every record
    is known to lie. The column's total is read as known.
    """

    edges: FrozenSet[int]
    below: Optional[int]
    above: Optional[int]

    def knows(self, edge: Optional[int]) -> bool:
        if edge is None:  # the ends of the line: no record below the first, all below the last
            return True
        return (
            edge in self.edges
            or (self.below is not None and edge <= self.below)
            or (self.above is not None and edge > self.above)
        )


#: A number as a level or a document spells it: a decimal, its exponent at most
#: :data:`_MOST_EXPONENT` either way, or a ratio of two integers, in at most :data:`_MOST_DIGITS`
#: characters. Anything else is no number: reading ``1e12345678`` exactly builds an integer of
#: twelve million digits.
_NUMBER_TEXT = re.compile(
    r"\s*[+-]?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE](?P<exponent>[+-]?\d+))?|\d+\s*/\s*\d+)\s*"
)
_MOST_DIGITS = 64
_MOST_EXPONENT = 64


def _fraction(text: str) -> Optional[Fraction]:
    """*text* read exactly as a number (:data:`_NUMBER_TEXT`), or ``None``."""
    found = _NUMBER_TEXT.fullmatch(text) if len(text) <= _MOST_DIGITS else None
    if found is None:
        return None
    exponent = found.group("exponent")
    if exponent is not None and abs(int(exponent)) > _MOST_EXPONENT:
        return None
    try:
        return Fraction(text)
    except (ValueError, ZeroDivisionError):
        return None


def _number(text: Any) -> Optional[int]:
    value = _fraction(str(text))
    if value is None:
        return None
    return int(value) if value.denominator == 1 else None


def _published(context: _Context, name: str) -> _Published:
    """What the column *name* publishes of its records' places (:class:`_Published`)."""
    entry = context.stage.tables_doc.get(context.expose_id, {}).get("columns", {}).get(name, {})
    edges: Set[Optional[int]] = set()
    for statistic in entry.get("statistics") or ():
        bins = [_number(each) for each in statistic.get("bins") or ()]
        if statistic.get("groupBy") is not None or None in bins:
            continue
        for group in statistic.get("groups") or ():
            if group.get("status") != _FREE:
                continue
            if statistic.get("definition") == "quantile/2":
                place = group.get("quantileBin")
                if isinstance(place, int) and 0 <= place < len(bins) - 1:
                    edges.update((bins[place], bins[place + 1]))
                continue
            statuses = group.get("cellStatus") or [_FREE] * (len(bins) - 1)
            for cell, status in enumerate(statuses):
                if status == _FREE and cell + 1 < len(bins):
                    edges.update((bins[cell], bins[cell + 1]))
    metrics = entry.get("metrics") or {}

    def extreme(key: str) -> Optional[int]:
        metric = metrics.get(key)
        if isinstance(metric, Mapping) and metric.get("status") == _FREE:
            return _number(metric.get("value"))
        return None

    return _Published(frozenset(e for e in edges if e is not None), extreme("min"), extreme("max"))


def _below(ordered: Sequence[int], edge: Optional[int], last: bool = False) -> int:
    """The values of *ordered* (sorted) below *edge*; all of them at the line's last end."""
    if edge is None:
        return len(ordered) if last else 0
    return bisect_left(ordered, edge)


def _formed_cells(
    places: Sequence[Optional[int]],
    series: Mapping[str, Sequence[int]],
    knows: Mapping[str, Sequence[bool]],
) -> Dict[Tuple[str, int, int], int]:
    """Every cell a reader forms: for each series, between consecutive places it knows.

    *places* are the edges in order, the first and last being the ends of the line. A series'
    counts below each place are *series*, and *knows* says where the reader knows them. The series
    are the start column (S), the end column (N), the first starts (F), the later versions' starts
    L = S - F and the closed last ends C = N - L. At a place where two of S, F and L are known the
    third is too (S = F + L), and where two of N, L and C are (N = L + C); and where S is 0 or its
    total, F is 0 or its total, since a first start is a start.
    """
    known = {name: list(flags) for name, flags in knows.items()}
    totals = {name: values[-1] for name, values in series.items()}
    changed = True
    while changed:
        changed = False
        for at in range(len(places)):
            if known["S"][at] and not known["F"][at] and series["S"][at] in (0, totals["S"]):
                if series["F"][at] in (0, totals["F"]):
                    known["F"][at] = changed = True
            for trio in _TRIOS:
                if sum(known[name][at] for name in trio) == 2:
                    for name in trio:
                        known[name][at] = True
                    changed = True
    formed: Dict[Tuple[str, int, int], int] = {}
    for name, values in series.items():
        held = [at for at in range(len(places)) if known[name][at]]
        for low, high in zip(held, held[1:], strict=False):
            formed[(name, low, high)] = values[high] - values[low]
    return formed


def _linked_cells(
    context: _Context,
    window: Any,
    firsts: Sequence[int],
    edges: Sequence[int],
    decision: EdgeDecision,
    single: bool = False,
) -> Union[FrozenSet[int], str, None]:
    """The cells of the first starts to withhold so that no small cell is formed beside the columns.

    Each end a version holds that is not its entity's last is the next version's start, so the
    start column's records below an edge, less the first starts', are the later versions' starts,
    and the end column's less those are the closed last ends (and, where the chain leaves a gap, a
    difference of the two). A reader who knows two of the start column, the first starts and the
    later versions' starts at one edge knows the third, and two of the end column, the later
    versions' starts and the closed last ends likewise (:func:`_formed_cells`). Every cell they
    form with the first starts that they could not form without them, and that is small (1 to
    ``minimumCell - 1``, or 0 where zeros are disclosive), is protected by withholding the two
    cells of the first starts beside the edge that sets it apart. Empty when nothing more is
    withheld. Where only an outer edge of the first starts sets it apart, which no cell's
    withholding hides, the end it sits at, ``"low"`` or ``"high"``, to be coded out to a public
    bound (:func:`_first_start`); ``None`` when nothing the first starts publish sets it apart.

    The ladder's own ends are the ends of the line: no timestamp lies before the first instant a
    timestamp holds, and every one lies at or before the last, so each series is known there
    without any statistic.

    With *single*, the versions per entity as published show every entity with one version: the
    later versions' starts are then 0 at every edge, known without the first starts.
    """
    stage = context.stage
    statuses = decision.cell_status.get("", ())
    if decision.group_status.get("") != _FREE or not statuses:
        return frozenset()
    starts = sorted(
        value
        for value in dates.read_milliseconds(context.read, window.start_column, stage.backend)
        if value is not None
    )
    ends = sorted(
        value
        for value in dates.read_milliseconds(context.read, window.end_column, stage.backend)
        if value is not None
    )
    ordered = sorted(firsts)
    start_known, end_known = (
        _published(context, window.start_column),
        _published(context, window.end_column),
    )
    # the edges a first start's count is known at: from below and from above through published cells
    outright = {0}
    while max(outright) < len(statuses) and statuses[max(outright)] == _FREE:
        outright.add(max(outright) + 1)
    top = {len(statuses)}
    while min(top) > 0 and statuses[min(top) - 1] == _FREE:
        top.add(min(top) - 1)
    first_known = {edges[at] for at in outright | top}
    line = _year_ladder()
    inner = sorted({*start_known.edges, *end_known.edges, *edges} - {line[0], line[-1]})
    places: List[Optional[int]] = [None, *inner, None]
    last = len(places) - 1
    series = {
        "S": [_below(starts, edge, at == last) for at, edge in enumerate(places)],
        "N": [_below(ends, edge, at == last) for at, edge in enumerate(places)],
        "F": [_below(ordered, edge, at == last) for at, edge in enumerate(places)],
    }
    series["L"] = [s - f for s, f in zip(series["S"], series["F"], strict=True)]
    series["C"] = [n - later for n, later in zip(series["N"], series["L"], strict=True)]

    def f_known(at: int, edge: Optional[int]) -> bool:
        return edge is None or edge <= edges[0] or edge >= edges[-1] or edge in first_known

    ends_known = [at in (0, last) for at in range(len(places))]
    # Where no closed last version ends (C is 0 at every edge), a reader who takes the chain at its
    # word knows C everywhere, without the first starts.
    linked_zero = not any(series["C"])
    # Likewise where the published versions per entity show one version each, and no row with a
    # start lacks an entity: L is 0 at every edge.
    single_known = single and not any(series["L"])
    base = {
        "S": [start_known.knows(edge) for edge in places],
        "N": [end_known.knows(edge) for edge in places],
        "F": list(ends_known),
        "L": [single_known or flag for flag in ends_known],
        "C": [linked_zero or flag for flag in ends_known],
    }
    without = _formed_cells(places, series, base)
    with_first = _formed_cells(
        places, series, {**base, "F": [f_known(at, edge) for at, edge in enumerate(places)]}
    )
    rule = stage.rule
    for key, count in sorted(
        with_first.items(), key=lambda item: (item[0][1], item[0][2], item[0][0])
    ):
        if key in without or (key[0] == "F" and _own_cell(places, key, edges)):
            continue  # formed without the first starts, or their own cells, which the check saw
        if count >= 0 and disclosure.check_count(count, rule).published:
            continue
        apart = [places[at] for at in key[1:] if not base["F"][at] and f_known(at, places[at])]
        inner_edges = [edge for edge in apart if edge in edges[1:-1]]
        if not inner_edges:
            # set apart by an outer edge, which coding that end out to a public bound moves; or
            # by nothing a cell's withholding hides
            if any(edge is not None and edge <= edges[0] for edge in apart):
                return "low"
            if any(edge is not None and edge >= edges[-1] for edge in apart):
                return "high"
            return None
        found = {
            each
            for edge in inner_edges
            for each in (edges.index(edge) - 1, edges.index(edge))
            if statuses[each] == _FREE
        }
        return frozenset(found) if found else None
    return frozenset()


def _own_cell(
    places: Sequence[Optional[int]], key: Tuple[str, int, int], edges: Sequence[int]
) -> bool:
    """Whether a formed cell of the first starts is one they publish, or lies outside their edges.

    The line's ends stand for the ladder's own, which an edge coded out to them is.
    """
    line = _year_ladder()
    low = line[0] if key[1] == 0 else places[key[1]]
    high = line[-1] if key[2] == len(places) - 1 else places[key[2]]
    if low is not None and high is not None and low in edges and high in edges:
        return True
    below = high is not None and high <= edges[0]
    beyond = low is not None and low >= edges[-1]
    return below or beyond


def _shows_one_version_each(versions_per_entity: Mapping[str, Any]) -> bool:
    """Whether the published versions per entity show every entity with one version.

    A group published on bins that end at 2: no entity holds two versions, and each holds one.
    """
    groups = versions_per_entity.get("groups") or ()
    bins = [_number(each) for each in versions_per_entity.get("bins") or ()]
    top = bins[-1] if bins else None
    return (
        bool(groups)
        and all(group.get("status") == _FREE for group in groups)
        and None not in bins
        and len(bins) >= 2
        and bins[0] == 1
        and top is not None
        and top <= 2
    )


def _first_start(
    context: _Context,
    window: Any,
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
    versions_per_entity: Mapping[str, Any],
) -> Dict[str, Any]:
    """The first starts, on the public year ladder trimmed and coded at its ends.

    Checked cell by cell, and beside the start and end columns (:func:`_linked_cells`) until they
    form no small cell with them. Where only an outer edge of the first starts sets such a cell
    apart, that end is coded out to its public bound (the start column's published extreme, else
    the ladder's own end), as a small end bin is, and the check runs again; the member is withheld
    whole only when an end already coded out still sets one apart, or nothing the first starts
    publish does. *versions_per_entity* is the entry already written.
    """
    single = _shows_one_version_each(versions_per_entity)
    firsts = [held[0].start for held in stations.values()]
    name = f"{context.expose_id} first start"
    ladder = _year_ladder()
    bounds = _start_extremes(context, window)
    withheld: FrozenSet[int] = frozenset()
    forced: FrozenSet[str] = frozenset()
    while True:
        coded = _coded(
            context,
            name,
            ladder,
            firsts,
            total=len(firsts),
            withheld=withheld,
            bounds=bounds,
            forced=forced,
        )
        if coded is None:
            return _written(context, None, ladder)
        more = _linked_cells(context, window, firsts, coded.edges, coded.decision, single)
        if isinstance(more, str):
            if more in forced:
                return _written(context, None, ladder)  # coded out already: no bound is left
            forced |= {more}  # the coded runs keep their places, so the withheld cells do too
            continue
        if more is None:
            return _written(context, None, ladder)
        if not more - withheld:
            return _written(context, coded, ladder)
        withheld |= more


def _start_extremes(context: _Context, window: Any) -> Tuple[Optional[int], Optional[int]]:
    """Public bounds of the start column, in epoch milliseconds: what it publishes, else ``None``.

    Its published minimum and maximum, else the outer edges of a histogram of it whose group is
    published (no record lies outside them, as a date span's edges say).
    """
    found = _published(context, window.start_column)
    low, high = found.below, found.above
    columns = context.stage.tables_doc.get(context.expose_id, {}).get("columns", {})
    for statistic in columns.get(window.start_column, {}).get("statistics") or ():
        groups = statistic.get("groups") or ()
        if (
            statistic.get("definition") != "marginalHistogram/1"
            or statistic.get("groupBy") is not None
            or not groups
            or groups[0].get("status") != _FREE
        ):
            continue
        bins = [_number(each) for each in statistic.get("bins") or ()]
        if len(bins) >= 2 and None not in bins:
            low = bins[0] if low is None else low
            high = bins[-1] if high is None else high
    return low, high


def length_ladder() -> Tuple[int, ...]:
    """The public ladder of the whole days from a version's start to the next version's start."""
    return dates.DAY_LADDER[dates.DAY_LADDER.index(0) :]


def _version_length(context: _Context, window: Any, lengths: "Counter[int]") -> Dict[str, Any]:
    ladder = length_ladder()
    name = f"{context.expose_id} version length"
    days = list(lengths.elements())
    low, high = _start_extremes(context, window)
    # no version lasts longer than the published starts lie apart: a public bound for the top
    longest = None if low is None or high is None else (high - low) // _MS_PER_DAY
    coded = _coded(context, name, ladder, days, total=len(days), bounds=(None, longest))
    return _written(context, coded, ladder)


def chain_level(current: _Version, following: _Version) -> str:
    """How *current* ends where *following*, the next version of its entity, begins.

    The end is the next start (``nextStart``), the day before it (``dayBefore``), earlier than that
    (``gap``), or later, or open (``overlap``).
    """
    if current.end is None or current.end > following.start:
        return "overlap"
    if current.end == following.start:
        return "nextStart"
    if following.start - current.end == _MS_PER_DAY:
        return "dayBefore"
    return "gap"


def _chain(
    context: _Context, window: Any, stations: Mapping[Tuple[Any, ...], Sequence[_Version]]
) -> Dict[str, Any]:
    levels: Counter[str] = Counter()
    for held in stations.values():
        for current, following in zip(held, held[1:], strict=False):
            levels[chain_level(current, following)] += 1
    counts = [levels[each] for each in _CHAIN_LEVELS]
    emptied = _EMPTIED.get(window.chain, frozenset())
    empty = frozenset(
        position
        for position, level in enumerate(_CHAIN_LEVELS)
        if level in emptied and counts[position] == 0
    )
    return _levels_entry(context, f"{context.expose_id} chain", _CHAIN_LEVELS, counts, empty=empty)


def _last_version(
    context: _Context, window: Any, stations: Mapping[Tuple[Any, ...], Sequence[_Version]]
) -> Dict[str, Any]:
    """The entities by how their last version ends.

    A declared ``endMarker`` ends an entity with a marked version, never by closing its last one,
    so ``closed`` is zero by the contract: published 0 when the records leave it empty, and
    checked like any cell when they do not. The end column's NULL ends less the open last
    versions that hold one is a count a reader forms beside the column's ``nullCount`` (or its
    ``count`` and the table's rows): the other rows with a NULL end (rows with no entity or no
    start, and any version before the last that has one). When that count
    is small, both levels are withheld, since the entities' number beside ``closed`` gives
    ``open``. A zero is the window's own rule (only a version's last end is open), as a declared
    zero is.
    """
    open_ = sum(1 for held in stations.values() if held[-1].end is None)
    counts = [len(stations) - open_, open_]
    empty = frozenset({0}) if window.end_marker is not None and counts[0] == 0 else frozenset()
    ends = dates.read_milliseconds(context.read, window.end_column, context.stage.backend)
    nulls = sum(1 for value in ends if value is None)
    open_null = sum(
        1 for held in stations.values() if held[-1].end is None and ends[held[-1].position] is None
    )
    apart = nulls - open_null
    small = apart != 0 and not disclosure.check_count(apart, context.stage.rule).published
    return _levels_entry(
        context,
        f"{context.expose_id} last version",
        _LAST_LEVELS,
        counts,
        empty=empty,
        withheld=frozenset(range(len(_LAST_LEVELS))) if small else frozenset(),
    )


# ---------------------------------------------------------------------------
# Tracked columns
# ---------------------------------------------------------------------------


def _declared_levels(declared: Optional[DeclaredBlock], name: str) -> Optional[Tuple[str, ...]]:
    """The levels the contract declares for a column: those of its default level histogram."""
    for each in declared.statistics if declared is not None else ():
        if each.kind == "levelHistogram" and each.column == name and each.group_by is None:
            return tuple(each.shape["levels"])
    return None


def _reads(declared: Optional[DeclaredBlock], name: str) -> bool:
    """Whether any statistic of the block, written or not, reads the column *name*."""
    if declared is None:
        return False
    return any(name in each.columns for each in (*declared.statistics, *declared.structure))


def _place(index: Mapping[str, int], level: str) -> int:
    """The position of *level* among a column's levels; ``KeyError`` for a value outside them."""
    return index[level]


def asked_plan(
    expose: Mapping[str, Any], plan: "ExposePlan", columns: Optional[Sequence[str]]
) -> "ExposePlan":
    """*plan* of a table a request asks the history of, with only the columns that history reads.

    Those are the entity, start and end of the contract's window and the candidate columns
    (*columns*, or every categorical column of the table when the request names none). A table
    that declares no well formed window reads none, and the history names why it forms none.
    """
    from fluid_build.forge_datamodel.semantics_builder import version_window

    semantics = expose.get("semantics")
    window = version_window(semantics if isinstance(semantics, Mapping) else {})
    if window is None:
        return replace(plan, columns=())
    named = {window.key, window.start_column, window.end_column}
    named |= (
        set(columns)
        if columns is not None
        else {column.name for column in plan.columns if column.domain == "category"}
    )
    return replace(plan, columns=tuple(each for each in plan.columns if each.name in named))


@dataclass(frozen=True)
class _Candidate:
    """A column a history may follow, from the plan alone: the column, its key and its levels."""

    column: "ColumnPlan"
    #: The foreign key the column is, as the profile releases the table it references; ``None``
    #: for a column that declares its own levels.
    key: Optional[references.Followed]
    levels: Tuple[str, ...]


def _candidates(
    context: _Context,
    window: Any,
    declared: Optional[DeclaredBlock],
) -> List[Tuple[str, Union[str, _Candidate]]]:
    """Each column of the plan a history may follow, or the reason it does not, in column order.

    Nothing here reads a value: the answer is the contract's, the public keys of the tables the
    profile releases whole, and the plan's columns. A column that a counted relationship keys on
    its own is a foreign key: it is followed by the keys of the table it references, where the
    profile releases that table whole (:mod:`fluid_build.profiler.references`), and whatever levels
    the contract declares for it. A history follows at most :data:`MOST_COLUMNS` columns, the
    first of these in the plan's order. A candidate whose values then prove not to be levels
    (:func:`_tracked`) keeps its place and is not replaced by a later column, so which columns a
    history may follow never depends on a record.
    """
    stage = context.stage
    taken = {window.key, window.start_column, window.end_column}
    found: List[Tuple[str, Union[str, _Candidate]]] = []
    wanted = 0
    for column in context.plan.columns:
        key = (
            stage.released.follow(context.expose_id, column.name)
            if stage.released is not None
            else None
        )
        if column.name in taken or (column.domain != "category" and key is None):
            continue
        what = f"history of {context.expose_id}.{column.name}"
        levels = key.levels if key is not None else _declared_levels(declared, column.name)
        if key is not None and key.why is not None:
            found.append((what, key.why))
        # Defence in depth: a declared statistic may read a key in a future block shape.
        elif key is not None and column.domain != "category" and _reads(declared, column.name):
            found.append((what, _READ_BY_STATISTIC))
        elif levels is None:
            found.append((what, _NO_LEVELS))
        elif len(levels) < 2:
            found.append((what, "it declares fewer than two levels"))
        elif len(levels) > MOST_LEVELS:
            found.append((what, f"it declares more than {MOST_LEVELS} levels"))
        elif wanted >= MOST_COLUMNS:
            found.append((what, f"a history follows at most {MOST_COLUMNS} columns"))
        else:
            wanted += 1
            found.append((what, _Candidate(column, key, levels)))
    return found


def _tracked(
    context: _Context,
    window: Any,
    declared: Optional[DeclaredBlock],
) -> Tuple[List[_Tracked], List[Tuple[str, str]]]:
    """The categorical columns a history follows, and each one left out with why.

    Each candidate (:func:`_candidates`) is read: a column with a value outside its levels, or
    that is no key of the table it references, is named and left out.
    """
    stage, read = context.stage, context.read
    found: List[_Tracked] = []
    notes: List[Tuple[str, str]] = []
    for what, held in _candidates(context, window, declared):
        if isinstance(held, str):
            notes.append((what, held))
            continue
        column, key, levels = held.column, held.key, held.levels
        index = {level: place for place, level in enumerate(levels)}
        try:
            values: List[Optional[int]] = []
            for position, raw in enumerate(read.values[column.name]):
                value = stage.backend.read_value(
                    column.domain, raw, column=column.name, row_index=position
                )
                if value is not None and key is not None:
                    value = references.spell(value, domain=column.domain)
                values.append(None if value is None else _place(index, value))
        except (ReadRefused, KeyError, ValueError):
            notes.append(
                (
                    what,
                    (
                        "a value of it is not a key of the table it references"
                        if key is not None
                        else "a value of it is outside its declared levels"
                    ),
                )
            )
            continue
        found.append(_Tracked(column.name, levels, values, followed=key is not None))
    return found, notes


def followed_columns(stage: HistoryStage) -> FrozenSet[Tuple[str, str]]:
    """The ``(table, column)`` of each foreign key a history of the profile follows.

    Decided by the plan alone: the contract, the tables the profile releases whole and their
    public keys. No value and no count is read, so the answer is the same for any records of the
    same shape (the tables it reads are those the profile releases whole, whose rows are public).
    It holds every key a history may track (:func:`_tracked` drops only those whose
    values prove not to be keys), and it is what the profile reads to withhold the relationship the
    key follows (:mod:`fluid_build.profiler.runner`): a published cell of the key's history is a
    floor on its parent's children, so the children per parent of that relationship are not
    published beside it, whatever the counts.
    """
    found: Set[Tuple[str, str]] = set()
    for plan, read, block, expose_id in _windowed(stage):
        context = _Context(stage, plan, read, expose_id)
        try:
            window = _window(context, stage.exposes[expose_id])
        except _Unformed:
            continue
        if _counts_the_entity(context, window):
            continue
        for _, held in _candidates(context, window, block):
            if isinstance(held, _Candidate) and held.key is not None:
                found.add((expose_id, held.column.name))
    return frozenset(found)


def _counts_the_entity(context: _Context, window: Any) -> bool:
    """Whether a counted relationship keys the table's entity: its history is then not formed."""
    from fluid_build.profiler import runner

    return runner.counts_the_entity(context.stage.counted_keys, context.expose_id, (window.key,))


def _initial_counts(
    column: _Tracked, stations: Mapping[Tuple[Any, ...], Sequence[_Version]]
) -> List[int]:
    counts = [0] * len(column.levels)
    for held in stations.values():
        value = column.values[held[0].position]
        if value is not None:
            counts[value] += 1
    return counts


def _initial(
    context: _Context,
    column: _Tracked,
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
) -> Dict[str, Any]:
    """The first level of each entity."""
    return _levels_entry(
        context,
        f"{context.expose_id}.{column.name} initial",
        column.levels,
        _initial_counts(column, stations),
    )


def _moved(
    column: _Tracked, current: _Version, following: _Version
) -> Optional[Tuple[Optional[int], int]]:
    """``(the current level or None, the next level)`` when the column moves, else ``None``."""
    after = column.values[following.position]
    before = column.values[current.position]
    if after is None or after == before:
        return None
    return before, after


def _move_counts(
    column: _Tracked, stations: Mapping[Tuple[Any, ...], Sequence[_Version]]
) -> Tuple[List[List[int]], int]:
    """The changes from each level to each other, and the changes from a NULL."""
    size = len(column.levels)
    moves = [[0] * size for _ in range(size)]
    from_null = 0
    for held in stations.values():
        for current, following in zip(held, held[1:], strict=False):
            moved = _moved(column, current, following)
            if moved is None:
                continue
            if moved[0] is None:
                from_null += 1
            else:
                moves[moved[0]][moved[1]] += 1
    return moves, from_null


def _transitions(
    context: _Context,
    window: Any,
    column: _Tracked,
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
) -> Dict[str, Any]:
    """The changes of *column*, grouped by the column."""
    backend = context.stage.backend
    levels, size = column.levels, len(column.levels)
    moves, from_null = _move_counts(column, stations)
    total = from_null + sum(sum(each) for each in moves)
    name = f"{context.expose_id}.{column.name} transitions"
    # The check sees each group on the levels but its own: one cell fewer, in a placeholder order.
    slots = [str(place) for place in range(size - 1)]
    kept = {
        level: [place for place in range(size) if place != at] for at, level in enumerate(levels)
    }
    seen = MeasuredStatistic(
        groups=tuple(
            backend.count_levels([moves[at][place] for place in kept[level]], slots, level)
            for at, level in enumerate(levels)
        ),
        left_out=(
            backend.count_levels([from_null, *([0] * (size - 2))], slots) if from_null else None
        ),
    )
    decision = context.check(
        _level_statistic(name, slots, column.name), seen, name=name, total=total
    )
    statistic = _level_statistic(name, levels, column.name)
    measured = MeasuredStatistic(
        groups=tuple(
            backend.count_levels(moves[at], levels, level) for at, level in enumerate(levels)
        )
    )
    return context.entry(statistic, measured, _expanded(decision, kept, size))


def _reasons(
    context: _Context,
    tracked: Sequence[_Tracked],
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
    columns: Mapping[str, Mapping[str, Any]],
    used: Sequence[int],
) -> Dict[str, Any]:
    names = sorted([*(column.name for column in tracked), _SEVERAL])
    shape = {"levels": names}
    counts: Counter[str] = Counter()
    pairs = 0
    for held in stations.values():
        for current, following in zip(held, held[1:], strict=False):
            pairs += 1
            moving = [
                column.name for column in tracked if _moved(column, current, following) is not None
            ]
            if moving:
                counts[moving[0] if len(moving) == 1 else _SEVERAL] += 1
    holds_null = any(column.values[position] is None for column in tracked for position in used)
    unpublished = any(
        not _written_in_full(entry[member])
        for entry in columns.values()
        for member in ("initial", "transitions")
    )
    if not holds_null and not unpublished:
        values = [counts[each] for each in names]
        name = f"{context.expose_id} reasons"
        statistic = _level_statistic(name, names)
        measured = MeasuredStatistic(groups=(context.stage.backend.count_levels(values, names),))
        decision = context.check(statistic, measured, name=name, total=sum(values))
        group_status = decision.group_status[""]
        if (
            group_status == _FREE
            and all(status == _FREE for status in decision.cell_status.get("", ("C",)))
            and _none_moves_passes(context, names, values, pairs - sum(values))
        ):
            return context.entry(statistic, measured, decision)
    return context.withheld("levelHistogram/1", shape, [""])


def _none_moves_passes(
    context: _Context, names: Sequence[str], values: Sequence[int], none: int
) -> bool:
    """Whether the changes by column, and the version pairs no tracked column moves, all pass.

    The pairs of consecutive versions are public beside the versions and the entities, so the
    pairs where no tracked column moves are the pairs less the changes the cells give: one more
    cell of the same count, checked with them. It is checked and never written.
    """
    seen = [*names, _NONE_MOVES]
    name = f"{context.expose_id} reasons"
    statistic = _level_statistic(name, seen)
    backend = context.stage.backend
    measured = MeasuredStatistic(groups=(backend.count_levels([*values, none], seen),))
    decision = context.check(statistic, measured, name=name, total=sum(values) + none)
    return decision.group_status[""] == _FREE and all(
        status == _FREE for status in decision.cell_status.get("", ("C",))
    )


# ---------------------------------------------------------------------------
# A tracked column's version table
# ---------------------------------------------------------------------------


def _written_in_full(entry: Mapping[str, Any]) -> bool:
    """Whether every group of a written member is published, with every cell published."""
    return all(
        group["status"] == _FREE and all(status == _FREE for status in group.get("cellStatus", ()))
        for group in entry["groups"]
    )


@dataclass(frozen=True)
class _VersionTable:
    """The versions of a tracked column counted by the level before and after them.

    ``pairs[j][k]`` holds the pairs of consecutive versions at level ``j`` then ``k`` (the diagonal
    included): the versions at ``k`` by the level before them, and read the other way, the versions
    at ``j`` by the level after them. ``first`` and ``last`` hold the entities' first and last
    versions by level. ``from_null`` holds the versions after a NULL, ``to_null`` those followed by
    one, and ``outside`` the values of rows no entity's version holds (no entity, or no start).
    """

    first: List[int]
    last: List[int]
    pairs: List[List[int]]
    from_null: List[int]
    to_null: List[int]
    outside: List[int]

    @property
    def records(self) -> int:
        """The column's non-null values: each is a version in one of the groups, or outside."""
        return sum(self.first) + sum(map(sum, self.pairs)) + sum(self.from_null) + sum(self.outside)


def _version_table(
    column: _Tracked, stations: Mapping[Tuple[Any, ...], Sequence[_Version]]
) -> _VersionTable:
    size = len(column.levels)
    first, last = [0] * size, [0] * size
    pairs = [[0] * size for _ in range(size)]
    from_null, to_null, outside = [0] * size, [0] * size, [0] * size
    values = column.values
    held_rows: Set[int] = set()
    for held in stations.values():
        held_rows.update(version.position for version in held)
        first_level, last_level = values[held[0].position], values[held[-1].position]
        if first_level is not None:
            first[first_level] += 1
        if last_level is not None:
            last[last_level] += 1
        for current, following in zip(held, held[1:], strict=False):
            before, after = values[current.position], values[following.position]
            if before is not None and after is not None:
                pairs[before][after] += 1
            elif after is not None:
                from_null[after] += 1
            elif before is not None:
                to_null[before] += 1
    for position, value in enumerate(values):
        if value is not None and position not in held_rows:
            outside[value] += 1
    return _VersionTable(first, last, pairs, from_null, to_null, outside)


def _required(context: _Context, name: str) -> bool:
    """Whether the contract declares the column ``required``."""
    body = context.stage.exposes[context.expose_id].get("contract")
    schema = body.get("schema") if isinstance(body, Mapping) else None
    return any(
        isinstance(entry, Mapping) and entry.get("name") == name and entry.get("required") is True
        for entry in (schema if isinstance(schema, list) else ())
    )


def _holds_no_null(context: _Context, column: _Tracked) -> bool:
    """Whether the column holds no NULL, as the records show and as the plan or document shows.

    No value of the column is NULL, as the records show, and the plan or the document says so too:
    the column is ``required``, or its published ``count`` equals the table's published
    ``rowCount``. The contract's word alone is not taken over the records; at a rounding base above
    1 whether a NULL is there is the one bit this adds.
    """
    if None in column.values:
        return False
    if _required(context, column.name):
        return True
    table = context.stage.tables_doc[context.expose_id]
    count = table.get("columns", {}).get(column.name, {}).get("metrics", {}).get("count", {})
    return (
        count.get("status") == _FREE
        and count.get("value") is not None
        and count.get("value") == table.get("rowCount")
    )


def _formed_block(context: _Context) -> Optional[DeclaredBlock]:
    """The block the table's own statistics were formed from."""
    stage = context.stage
    blocks = stage.declared if stage.measured is None else stage.measured
    for plan, block in zip(stage.plans, blocks, strict=True):
        if plan is context.plan:
            return block
    return None


def _withheld_entries(context: _Context, column: _Tracked) -> Dict[str, Any]:
    """``initial`` and ``transitions`` of *column*, withheld whole: ``D`` with the open band."""
    levels = list(column.levels)
    return {
        "initial": context.withheld("levelHistogram/1", {"levels": levels}, [""]),
        "transitions": context.withheld(
            "levelHistogram/1", {"levels": levels, "groupBy": column.name}, levels
        ),
    }


def _checked_entries(
    context: _Context,
    window: Any,
    column: _Tracked,
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
) -> Dict[str, Any]:
    """The ``initial`` and the ``transitions`` of one tracked column, cell by cell or withheld.

    A column that holds no NULL, as the records and the plan or the document show, is released
    count by count (:func:`_released_entries`); a column that a declared ``endMarker`` names has
    the moves out of the marked level published as the zeros the contract states, and so has a
    column the lifecycle's ``transitions`` name, each move they do not list
    (:func:`_ruled_out`). When the release publishes no count, or the column holds a NULL, both
    members are withheld whole. The release decides, not the plan, so no note says why.
    """
    tallies = tuple(Counter(each) for each in context.stage.tallies)
    found = _released_entries(
        context,
        column,
        stations,
        _marker_level(window, column),
        ruled=_ruled_out(window, column),
    )
    if found is not None:
        return found
    for kept, held in zip(tallies, context.stage.tallies, strict=True):
        held.clear()
        held.update(kept)
    return _withheld_entries(context, column)


def _marker_level(window: Any, column: _Tracked) -> Optional[int]:
    """The level of *column* a declared ``endMarker`` holds, when the marker names the column.

    The marker's value is matched to a level as a value of the column reads: by its text, as a
    number (``2.0`` is the level ``'2'``), or as a boolean. ``None`` when the marker names another
    column or holds no level of this one.
    """
    declared = window.end_marker
    if declared is None or declared[0] != column.name:
        return None
    value = declared[1]
    for at, level in enumerate(column.levels):
        if _same_value(value, level):
            return at
    return None


def _same_value(value: Any, level: str) -> bool:
    if isinstance(value, bool):
        return level.lower() == ("true" if value else "false")
    if str(value) == level:
        return True
    if isinstance(value, (int, float, Fraction)):
        read = _fraction(level)
        try:
            return read is not None and read == Fraction(value)
        except (ValueError, OverflowError):  # a float that is not finite
            return False
    return False


def _ruled_out(window: Any, column: _Tracked) -> FrozenSet[Tuple[int, int]]:
    """The moves of *column* the lifecycle's ``transitions`` rule out, as ``(from, to)`` levels.

    A column the transitions name moves only along a pair they list, and staying at its value is
    always allowed: every other change from one of its levels to another is ruled out, a zero the
    contract states. A level is matched by its text in NFC, as the validator reads it. Empty for
    a column no transition names.
    """
    allowed = {
        (before, after) for named, before, after in window.transitions if named == column.name
    }
    if not allowed:
        return frozenset()
    from fluid_build.forge_datamodel.semantics_builder import nfc

    levels = [nfc(level) for level in column.levels]
    return frozenset(
        (j, k)
        for j, before in enumerate(levels)
        for k, after in enumerate(levels)
        if j != k and (before, after) not in allowed
    )


def _refuse_ruled_out_moves(
    context: _Context,
    column: _Tracked,
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
    ruled: FrozenSet[Tuple[int, int]],
) -> None:
    """Refuse the profile when the records hold a move the lifecycle's ``transitions`` rule out.

    The history would state those moves as zeros the contract declares, which the records then
    contradict. The refusal names the table and the column, never a move, a level or a count.
    """
    moves, _ = _move_counts(column, stations)
    if not any(moves[j][k] for j, k in ruled):
        return
    from fluid_build.profiler.runner import ProfileError

    raise ProfileError(
        "profile_history_move_ruled_out",
        f"the records of {context.expose_id}.{column.name} hold a change between consecutive "
        f"versions that the contract's lifecycle.transitions do not list, so the history "
        f"cannot state the moves they rule out as zeros",
        {
            "written": "nothing",
            "next": (
                f"list the move in the lifecycle.transitions of {context.expose_id}, or correct "
                f"the records"
            ),
        },
    )


def _withheld_by_lifecycle(window: Any, column: _Tracked) -> bool:
    """Whether the plan withholds *column* whole for the lifecycle that names it.

    A declared ``currentFlag`` names it, or an ``endMarker`` names it and holds no level of it.
    Neither reads a count.
    """
    if window.current_flag is not None and window.current_flag[0] == column.name:
        return True
    return (
        window.end_marker is not None
        and window.end_marker[0] == column.name
        and _marker_level(window, column) is None
    )


#: Why the release of a version table withholds a cell of a member.
_COMPLEMENT = "a reader could work out a withheld count of the version table from it"


def _released_entries(
    context: _Context,
    column: _Tracked,
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
    marker: Optional[int],
    *,
    ruled: FrozenSet[Tuple[int, int]] = frozenset(),
) -> Optional[Dict[str, Any]]:
    """``initial`` and ``transitions`` of *column* released count by count, or ``None``.

    When every count of the column's version table passes the rule, each is published, as before,
    unless the model is not built (a level cell withheld beside another statistic of the column, an
    entity past the versions ``versionsPerEntity`` bounds or past :data:`MOST_VERSIONS` where it
    bounds none, or a model past :data:`cell_suppression.MOST_CELLS`): then both members are
    withheld whole.
    Otherwise the counts the members publish (each level's first versions, each change from one
    level to another, each group's size and each member's ``sampleSize``) are decided one at a
    time, in a fixed order, by :func:`cell_suppression.release` over the column's version table
    (:func:`_version_model`), whose model holds how the table fails the rule: a count is published
    only when the rule does not protect it and no count of the table the rule protects can then be
    worked out, and a count's own value decides only where every value the rule leaves unprotected
    could be published, so a withheld count says no more than that the rule protects it. With *marker*, no version follows the marked level,
    which the contract says: those changes are zeros a reader knows, published as such. So are
    the moves in *ruled*, which the lifecycle's ``transitions`` rule out (:func:`_ruled_out`): each
    is a zero the reader's model holds, left out of the check and of the release, and written as
    0. A group whose every change is ruled out is published whole, as zeros. ``None``
    when the column holds a NULL, when the records break the marker's rule, when a count of the
    table the rule protects can be worked out before any count is published, or when no count is
    published. A count that a reader could work out from knowing that the table fails the rule
    withholds the column whole whether the records pass or not, so that publishing a table whole
    does not tell it from one that fails.

    Each of those is decided by the plan, the model and whether the table passes, never by which
    count fails: a table withheld whole tells a reader that some count of it may fail, as the
    members told before they were released count by count, and the exhaustive audit of
    ``tests/profiler/test_history_column_oracle.py`` reads every world of its universes, these
    included. The audits read at most :data:`cell_suppression.MOST_SOLVES` integer programs in
    all, before the first count and after it, a program over a large model counting as several
    (:data:`cell_suppression.SOLVE_SIZE`); one that uses them up before the first count, or an
    integer program that ends unsolved, withholds both members whole.
    """
    from fluid_build.profiler import cell_suppression, runner

    stage = context.stage
    if not _holds_no_null(context, column):
        return None
    formed = runner.column_edge_statistics(
        _formed_block(context), context.read, stage.backend, column.name
    )
    if any(measured.left_out_unread for _, measured in formed):
        return None
    # With another statistic between the column's edges, the joint check may withhold a level
    # cell that the rule does not protect, for that statistic's sake; what a withheld level cell
    # tells is then not read here, and a column with one is withheld whole. Which cells are
    # withheld is in the document, and which statistics are formed is in the plan.
    levels_formed = sum(
        1
        for statistic, _ in formed
        if statistic.kind == "levelHistogram" and not statistic.group_by
    )
    alone = len(formed) == levels_formed
    table = _version_table(column, stations)
    size = len(column.levels)
    if marker is not None and any(table.pairs[marker]):
        return None
    walks: List[List[int]] = []
    for held in stations.values():
        walk = [column.values[version.position] for version in held]
        walks.append([level for level in walk if level is not None])
    structural = frozenset() if marker is None else frozenset({marker})
    if any(table.pairs[j][k] for j, k in ruled):
        return None  # refused before any member is formed (:func:`_refuse_ruled_out_moves`)
    rule = stage.rule
    items, keys = _release_items(table, size, structural, rule, ruled)
    cells = [
        *table.first,
        *table.last,
        *(count for row in table.pairs for count in row),
        *table.outside,
    ]
    zeros = {_pair_cell(size, j, k) for j in structural for k in range(size)}
    zeros |= {_pair_cell(size, j, k) for j, k in ruled}
    checked = [each for each in _version_targets(size) if not set(each.cells) <= zeros]
    try:
        passes = _passes_whole(checked, cells, rule)
        published = _published_facts(context, column, size)
        published["histogram"] = levels_formed > 0
        unread = published["histogram"] and not alone and None in published["levels"]
        if published["histogram"] and not _withheld_levels_protect(table, published, rule):
            return None  # the model would not hold the records: withheld whole
        built = None if unread else _version_model(table, walks, structural, published, ruled)
        if built is None:
            # No model to audit what a reader learns from a table published whole: both members
            # are withheld whole, whether the table passes or not.
            return None
        else:
            reader, targets, told, doc = built
            spent = cell_suppression.fresh_budget(reader.weight)
            # Every table of the model that fails the rule, read from the model alone (a union,
            # one model for each withheld level cell that may be the one the rule protects). A
            # table that passes is published whole and one that fails is not, so a reader of
            # either learns which; where the tables that fail pin a count the rule protects,
            # every table of the model is withheld whole, the one that passes too.
            state = tuple(
                piece
                for each in told
                for piece in (cell_suppression.fails(each, checked, rule, spent) or ())
            )
            exempt = cell_suppression.pinned(reader, targets, rule, spent)
            if exempt is None:
                return None
            known = cell_suppression.pinned(state, targets, rule, spent) if state else frozenset()
            if known is None or known - exempt:
                return None
            if passes:
                shown = {key: True for key in keys}  # every count passes: published whole
            else:
                if not state:
                    # The withheld level cells hold one the rule protects
                    # (:func:`_withheld_levels_protect`), so the model holds the table.
                    return None  # pragma: no cover
                # The counts a reader of the document alone cannot bound below minimumCell, read
                # from what the document says (never from what the release's model fixes beyond
                # it); the release keeps each of them so against a reader that knows more.
                watch = cell_suppression.watched(doc, targets, exempt, rule, spent)
                if set(watch) - set(cell_suppression.watched(told, targets, exempt, rule, spent)):
                    return None
                # Released from every table of the model that fails the rule, so that each of
                # them is released alike and none is published whole.
                released = cell_suppression.release(
                    state, items, targets, exempt, rule, told=told, watch=watch, spent=spent
                )
                shown = dict(zip(keys, released, strict=True))
    except cell_suppression.SolverFailure:
        return None  # the model could not be read: withheld whole
    if not any(shown.values()):
        return None
    moves = [[table.pairs[j][k] if j != k else 0 for k in range(size)] for j in range(size)]
    initial_statistic = _level_statistic(
        f"{context.expose_id}.{column.name} initial", column.levels, None
    )
    initial = context.entry(
        initial_statistic,
        MeasuredStatistic(groups=(stage.backend.count_levels(table.first, column.levels),)),
        _with_cells(column.levels, [""], lambda _key, k: not shown[("first", k)], frozenset()),
    )
    transitions_statistic = _level_statistic(
        f"{context.expose_id}.{column.name} transitions", column.levels, column.name
    )
    transitions = context.entry(
        transitions_statistic,
        MeasuredStatistic(
            groups=tuple(
                stage.backend.count_levels(moves[at], column.levels, level)
                for at, level in enumerate(column.levels)
            )
        ),
        _with_cells(
            column.levels,
            list(column.levels),
            lambda key, k: (
                column.levels.index(key) != k
                and not shown.get(("pair", column.levels.index(key), k), False)
            ),
            frozenset(column.levels[at] for at in structural),
            diagonal=True,
            zeros=frozenset((column.levels[j], k) for j, k in ruled),
        ),
    )
    for entry, key in ((initial, ("size", 0)), (transitions, ("size", 1))):
        if not shown[key]:
            entry["sampleSize"] = {"min": 0}
    return {"initial": initial, "transitions": transitions}


def _passes_whole(
    targets: Sequence[Any], cells: Sequence[int], rule: disclosure.DisclosureRule
) -> bool:
    """Whether every count of a version table passes the rule: the members are then published.

    A count passes when neither its size nor its rounding withholds it (a positive count that
    rounds to zero would be written as a zero).
    """
    from fluid_build.profiler import cell_suppression

    return not any(cell_suppression.is_protected(each.of(cells), rule) for each in targets)


def _pair_cell(size: int, before: int, after: int) -> int:
    """The cell of the version model that counts the pairs of versions at *before* then *after*."""
    return 2 * size + before * size + after


def _published_facts(context: _Context, column: _Tracked, size: int) -> Dict[str, Any]:
    """What the document already says of the column's records and the table's entities.

    ``levels``: per level, the interval its published level histogram cell holds (``None`` where
    the cell or its group is withheld); ``records``: the interval of the column's published
    ``count``; ``entities``: the ``sampleSize`` band of the entities the history's
    ``versionsPerEntity`` publishes (``None`` where it is withheld); ``longest``: the most
    versions an entity may hold, as ``versionsPerEntity`` bounds it (``None``: it tells none);
    ``support``: whether the column's ``distinctCount`` is published.
    """
    rule = context.stage.rule
    table = context.stage.tables_doc.get(context.expose_id, {})
    entry = table.get("columns", {}).get(column.name, {})

    def interval(count: Any) -> Optional[Tuple[int, int]]:
        if not isinstance(count, int) or isinstance(count, bool):
            return None
        return disclosure._rounding_interval(count, rule.rounding_base)

    levels: List[Optional[Tuple[int, int]]] = [None] * size
    for statistic in entry.get("statistics", ()):
        if statistic.get("definition") != "levelHistogram/1" or statistic.get("groupBy"):
            continue
        if list(statistic.get("levels", ())) != list(column.levels):
            continue
        for group in statistic.get("groups", ()):
            if group.get("group") != "" or group.get("status") != _FREE:
                continue
            statuses = group.get("cellStatus") or [_FREE] * size
            for at, (count, status) in enumerate(
                zip(group.get("levelCounts", ()), statuses, strict=False)
            ):
                if status == _FREE:
                    levels[at] = interval(count)
    metrics = entry.get("metrics", {})
    count = metrics.get("count", {})
    records = interval(count.get("value")) if count.get("status") == _FREE else None
    support = metrics.get("distinctCount", {}).get("status") == _FREE
    return {
        "levels": levels,
        "records": records,
        "support": support,
        "rule": rule,
        "entities": context.entities,
        "longest": context.longest,
    }


def _withheld_levels_protect(
    table: _VersionTable, published: Mapping[str, Any], rule: disclosure.DisclosureRule
) -> bool:
    """Whether the withheld cells of the column's level histogram, where it withholds any, hold one
    the rule protects.

    The release's model reads a withheld level cell as one the rule protects or one withheld
    beside it (one model for each, :func:`_version_model`), which holds the records only where
    one of them is protected. Where none is, the column is withheld whole, and no note says why:
    that the withheld cells are not protected is the records', not the plan's.
    """
    from fluid_build.profiler import cell_suppression

    size = len(table.first)
    withheld = [at for at in range(size) if published["levels"][at] is None]
    return not withheld or any(
        cell_suppression.is_protected(
            table.first[at] + sum(table.pairs[j][at] for j in range(size)) + table.outside[at],
            rule,
        )
        for at in withheld
    )


def _version_model(
    table: _VersionTable,
    walks: Sequence[Sequence[int]],
    structural: FrozenSet[int],
    published: Mapping[str, Any],
    ruled: FrozenSet[Tuple[int, int]] = frozenset(),
) -> Optional[Tuple[Any, List[Any], Any, Any]]:
    """The model of what a reader knows outright, the targets, the models a release reads (a
    reader of what is published beside what the release's model fixes), and those of a reader of
    the document alone. ``None`` when an entity holds more versions than the document bounds
    (``versionsPerEntity``'s top edge, or :data:`MOST_VERSIONS` where it bounds none), or when the
    model at that bound would exceed :data:`cell_suppression.MOST_CELLS`.

    The cells are the entities' first versions by level (``0 .. L-1``), their last versions by
    level (``L .. 2L-1``), the pairs of consecutive versions by level before and after
    (:func:`_pair_cell`), the unchanged pairs included, and the records of each level that no
    entity's version holds. Beside them, cells that no count names follow the versions position
    by position: the pairs from each version to the next by level, and the entities that end at
    each version by level.

    The release's model fixes what no count of the members concerns: how many entities hold each
    number of versions, the records outside the history, and, where the column's ``distinctCount``
    is published, which levels hold a record. Every table of it is one a reader cannot tell from
    the records (the same entities and versions, levels moved between them), and it holds what the
    document publishes of the column's levels: of a withheld level cell, only that one of the
    withheld cells is one the rule protects, never which (one model for each, a union). The
    reader's model holds only what the document
    publishes: a reader with it pins a count before anything is released, and no release gives
    such a count away.

    The targets are every cell of the version table and the sums a reader may form of them: a
    level's records, its changes in and out, its versions after the first, the changes between
    two levels either way, two levels' first versions and records, and the changes and the
    unchanged pairs in all.
    """
    from fluid_build.profiler import cell_suppression

    Fact, Sum = cell_suppression.Fact, cell_suppression.Sum
    size = len(table.first)
    longest = max((len(walk) for walk in walks), default=1)
    named = 2 * size + size * size
    # The model's size and the weight of its programs are read from what the document tells of the
    # longest walk, never from the walks: a reader who cannot tell two tables apart learns nothing
    # from how either is decided. (The release's own model still follows each walk to its end, so
    # how long a program runs is the records'.) Where the document bounds no walk, the public cap
    # does, and a table with a walk past it is withheld whole: a reader of a release learns only
    # that no walk passes the cap. A bound the document publishes holds every walk, as
    # ``versionsPerEntity`` and the walks read the same stations.
    bound = published.get("longest")
    if bound is None:
        bound = MOST_VERSIONS
    if longest > bound:
        return None
    most = named + size + (bound - 1) * size * size + bound * size
    if most > cell_suppression.MOST_CELLS:
        return None
    weight = cell_suppression.weight_of(most)
    outside_at = list(range(named, named + size))
    into = [Sum((at, *(_pair_cell(size, j, at) for j in range(size)))) for at in range(size)]
    out_of = [
        Sum((size + at, *(_pair_cell(size, at, k) for k in range(size)))) for at in range(size)
    ]
    entities = len(walks)
    versions = sum(len(walk) for walk in walks)
    firsts, lasts = tuple(range(size)), tuple(range(size, 2 * size))
    # The document tells the entities as a band (the sampleSize of versionsPerEntity, where it is
    # published), and that each has one first and one last version; the release's model holds
    # them exactly.
    band = published.get("entities")
    common: List[Any] = [Fact(Sum(firsts, lasts), 0, 0)]
    exact: List[Any] = [
        Fact(Sum(firsts), entities, entities),
        Fact(Sum(tuple(range(2 * size, named))), versions - entities, versions - entities),
    ]
    if band is not None:
        common.append(Fact(Sum(firsts), band["min"], None if band["max"] == 0 else band["max"]))
    for at in range(size):
        common.append(Fact(Sum(into[at].cells, out_of[at].cells), 0, 0))
        records = Sum((*into[at].cells, outside_at[at]))
        if published["levels"][at] is not None:
            low, high = published["levels"][at]
            common.append(Fact(records, low, high))
    for j in structural:
        common.append(Fact(Sum(tuple(_pair_cell(size, j, k) for k in range(size))), 0, 0))
    for j, k in sorted(ruled):  # a move the contract rules out: a zero every reader knows
        common.append(Fact(Sum((_pair_cell(size, j, k),)), 0, 0))
    if published["records"] is not None:
        low, high = published["records"]
        common.append(Fact(Sum((*range(size), *range(2 * size, named), *outside_at)), low, high))
    reader = cell_suppression.Model(named + size, tuple(common), weight)
    fixed = list(common) + exact
    held = [
        table.first[at] + sum(table.pairs[j][at] for j in range(size)) + table.outside[at]
        for at in range(size)
    ]
    withheld: List[Any] = []
    for at in range(size):
        fixed.append(Fact(Sum((outside_at[at],)), table.outside[at], table.outside[at]))
        if published["levels"][at] is None and published.get("histogram", True):
            # A withheld cell of the level histogram tells a reader its check failed, or that it
            # was withheld beside one that did, never which.
            withheld.append(Sum((*into[at].cells, outside_at[at])))
        if published["support"]:
            records = Sum((*into[at].cells, outside_at[at]))
            fixed.append(Fact(records, 0, 0) if not held[at] else Fact(records, 1, None))
    cells = named + size
    cells = _by_position(fixed, cells, walks, size)
    # A reader of what is published knows of the withheld level cells only that one of them is
    # one the rule protects: one model for each. ``told`` holds that beside what the release's
    # model fixes; ``doc`` beside what the document says alone.
    rule = published["rule"]
    protected = cell_suppression.protected_range(rule)
    pieces = [Fact(each, *protected) for each in withheld] if protected is not None else []
    bare = cell_suppression.Model(cells, tuple(fixed), weight)
    told = tuple(bare.holding(piece) for piece in pieces) or (bare,)
    doc = tuple(reader.holding(piece) for piece in pieces) or (reader,)
    return reader, _version_targets(size), told, doc


def _version_targets(size: int) -> List[Any]:
    """The counts of a version table a reader may try to work out, over its named cells.

    Every cell (first and last versions by level, pairs of versions by level before and after),
    and the sums a reader may form of them: a level's versions, its changes in and out, its
    versions after the first, the changes between two levels either way, two levels' first
    versions and versions, and the changes and the unchanged pairs in all; and a level's records
    and two levels' records, with the rows no entity's version holds (the cells after the named).
    """
    from fluid_build.profiler import cell_suppression

    Sum = cell_suppression.Sum
    named = 2 * size + size * size
    into = [Sum((at, *(_pair_cell(size, j, at) for j in range(size)))) for at in range(size)]
    changes = [
        Sum(tuple(_pair_cell(size, at, k) for k in range(size) if k != at)) for at in range(size)
    ]
    targets: List[Any] = [Sum((at,)) for at in range(named)]
    records = [Sum((*into[at].cells, named + at)) for at in range(size)]
    for at in range(size):
        targets += [
            into[at],
            records[at],
            changes[at],
            Sum(tuple(_pair_cell(size, j, at) for j in range(size) if j != at)),
            Sum(tuple(_pair_cell(size, j, at) for j in range(size))),
        ]
    for a in range(size):
        for b in range(a + 1, size):
            targets += [
                Sum((_pair_cell(size, a, b), _pair_cell(size, b, a))),
                Sum((a, b)),
                Sum((*into[a].cells, *into[b].cells)),
                Sum((*records[a].cells, *records[b].cells)),
            ]
    targets += [
        Sum(tuple(cell for each in changes for cell in each.cells)),
        Sum(tuple(_pair_cell(size, at, at) for at in range(size))),
    ]
    return targets


def _by_position(facts: List[Any], cells: int, walks: Sequence[Sequence[int]], size: int) -> int:
    """Add the cells that follow the versions position by position, and their facts.

    For a longest walk of ``M`` versions: ``step[t][j][k]``, the entities whose version ``t`` is at
    ``j`` and version ``t + 1`` at ``k`` (``t`` from 1 to ``M - 1``), and ``stop[t][j]``, the
    entities whose last version is version ``t``, at ``j``. Version 1 holds the first versions,
    each version's entities go on or stop, the steps add up to the pairs and the stops to the last
    versions, and the stops at ``t`` add up to the entities of ``t`` versions, which the model
    fixes. Every table of these is a set of walks: the model holds no pair that no entity makes.
    Returns the number of cells with them.
    """
    from fluid_build.profiler import cell_suppression

    Fact, Sum = cell_suppression.Fact, cell_suppression.Sum
    longest = max((len(walk) for walk in walks), default=1)
    lengths: Counter[int] = Counter(len(walk) for walk in walks)
    step_at: Dict[Tuple[int, int, int], int] = {}
    stop_at: Dict[Tuple[int, int], int] = {}
    for t in range(1, longest):
        for j in range(size):
            for k in range(size):
                step_at[(t, j, k)] = cells
                cells += 1
    for t in range(1, longest + 1):
        for j in range(size):
            stop_at[(t, j)] = cells
            cells += 1
    for t in range(1, longest + 1):
        for j in range(size):
            arriving = (j,) if t == 1 else tuple(step_at[(t - 1, i, j)] for i in range(size))
            leaving = (
                *(step_at[(t, j, k)] for k in range(size) if t < longest),
                stop_at[(t, j)],
            )
            facts.append(Fact(Sum(arriving, leaving), 0, 0))
        stops = Sum(tuple(stop_at[(t, j)] for j in range(size)))
        facts.append(Fact(stops, lengths[t], lengths[t]))
    for j in range(size):
        for k in range(size):
            steps = tuple(step_at[(t, j, k)] for t in range(1, longest))
            facts.append(Fact(Sum((_pair_cell(size, j, k),), steps), 0, 0))
        ends = tuple(stop_at[(t, j)] for t in range(1, longest + 1))
        facts.append(Fact(Sum((size + j,), ends), 0, 0))
    return cells


def _release_items(
    table: _VersionTable,
    size: int,
    structural: FrozenSet[int],
    rule: disclosure.DisclosureRule,
    ruled: FrozenSet[Tuple[int, int]] = frozenset(),
) -> Tuple[List[Any], List[Tuple[Any, ...]]]:
    """The counts the members publish, in the order they are released, and a key for each.

    Each level's first versions (``initial``), then each change from one level to another
    (``transitions``, level by level), each told with its group's size beside the first of the
    group that is published, and last each member's ``sampleSize`` band. A count published is
    told as the document writes it: rounded, an interval. A change the contract rules out, in a
    group of *structural* or in *ruled*, is a zero a reader knows and is not one of them.
    """
    from fluid_build.profiler import cell_suppression

    Fact, Sum, Item = cell_suppression.Fact, cell_suppression.Sum, cell_suppression.Item

    def told(shown: Any, value: int) -> Tuple[Any, ...]:
        low, high = disclosure._rounding_interval(
            disclosure.round_count(value, rule), rule.rounding_base
        )
        return (Fact(shown, low, high),)

    def band(shown: Any, value: int) -> Tuple[Any, ...]:
        found = disclosure.sample_size(value, rule)
        return (Fact(shown, found["min"], found["max"]),)

    items: List[Any] = []
    keys: List[Tuple[Any, ...]] = []
    firsts = Sum(tuple(range(size)))
    entities = sum(table.first)
    for k in range(size):
        shown = Sum((k,))
        items.append(
            Item(
                shown,
                table.first[k],
                told(shown, table.first[k]),
                "",
                told(firsts, entities),
                rule.rounding_base,
            )
        )
        keys.append(("first", k))
    for j in range(size):
        if j in structural:
            continue
        group = Sum(tuple(_pair_cell(size, j, k) for k in range(size) if k != j))
        out = sum(table.pairs[j][k] for k in range(size) if k != j)
        for k in range(size):
            if k == j or (j, k) in ruled:
                continue
            shown = Sum((_pair_cell(size, j, k),))
            value = table.pairs[j][k]
            items.append(
                Item(
                    shown,
                    value,
                    told(shown, value),
                    f"from {j}",
                    told(group, out),
                    rule.rounding_base,
                )
            )
            keys.append(("pair", j, k))
    items.append(Item(firsts, entities, band(firsts, entities), band=rule))
    keys.append(("size", 0))
    moved = Sum(tuple(_pair_cell(size, j, k) for j in range(size) for k in range(size) if j != k))
    total = sum(table.pairs[j][k] for j in range(size) for k in range(size) if j != k)
    items.append(Item(moved, total, band(moved, total), band=rule))
    keys.append(("size", 1))
    return items, keys


def _with_cells(
    levels: Sequence[str],
    keys: Sequence[str],
    withheld: Callable[[str, int], bool],
    structural: FrozenSet[str],
    *,
    diagonal: bool = False,
    zeros: FrozenSet[Tuple[str, int]] = frozenset(),
) -> EdgeDecision:
    """A decision that withholds the cells *withheld* names, and a group none of whose cells is shown.

    A group of *structural* is published whole. With *diagonal*, a group's cell at its own level
    counts no change: it is zero by the definition, published, and not one of the group's cells
    that decide whether the group is shown. So is a cell of *zeros* (``(group, cell)``), a zero
    the contract states; a group every other cell of which is one is published whole.
    """
    group_status: Dict[str, str] = {}
    group_reason: Dict[str, str] = {}
    cell_status: Dict[str, Tuple[str, ...]] = {}
    cell_reason: Dict[str, Tuple[str, ...]] = {}
    size = len(levels)
    for key in keys:
        own = levels.index(key) if diagonal else -1
        decided = [k for k in range(size) if k != own and (key, k) not in zeros]
        if key in structural or not decided:
            group_status[key], group_reason[key] = _FREE, ""
            cell_status[key], cell_reason[key] = (_FREE,) * size, ("",) * size
            continue
        shown = [
            disclosure.WITHHELD if (k in decided and withheld(key, k)) else _FREE
            for k in range(size)
        ]
        if all(shown[k] != _FREE for k in decided):
            group_status[key], group_reason[key] = disclosure.WITHHELD, "differencing"
            continue
        group_status[key], group_reason[key] = _FREE, ""
        cell_status[key] = tuple(shown)
        cell_reason[key] = tuple(_COMPLEMENT if each != _FREE else "" for each in shown)
    return EdgeDecision(
        group_status=group_status,
        cell_status=cell_status,
        group_reason=group_reason,
        cell_reason=cell_reason,
        rounded={},
    )


def _entries(
    context: _Context,
    window: Any,
    column: _Tracked,
    stations: Mapping[Tuple[Any, ...], Sequence[_Version]],
) -> Dict[str, Any]:
    """The ``initial`` and the ``transitions`` of one tracked column, both or neither.

    A column that a declared ``currentFlag`` names, or an ``endMarker`` that holds no level of it,
    is withheld whole, a decision of the plan that reads no count (:func:`_withheld_by_lifecycle`);
    any other is written by the output check (:func:`_checked_entries`). Records that hold a move
    the lifecycle's ``transitions`` rule out refuse the profile first
    (:func:`_refuse_ruled_out_moves`).
    """
    ruled = _ruled_out(window, column)
    if ruled:
        _refuse_ruled_out_moves(context, column, stations, ruled)
    if _withheld_by_lifecycle(window, column):
        return _withheld_entries(context, column)
    found = _checked_entries(context, window, column, stations)
    structural = _ruled_out(window, column)
    if structural:
        found["structural"] = [
            {"from": column.levels[j], "to": column.levels[k]} for j, k in sorted(structural)
        ]
    return found


# ---------------------------------------------------------------------------
# A table, and every table
# ---------------------------------------------------------------------------


def _unfollowed_candidates(context: _Context, window: Any) -> List[Tuple[str, str]]:
    """Each candidate column a request names that a history cannot follow, with why."""
    asked = context.stage.asked
    named = None if asked is None else asked.get(context.expose_id)
    if not named:
        return []
    columns = {column.name for column in context.plan.columns}
    withheld = dict(context.plan.withheld)
    taken = {window.key, window.start_column, window.end_column}
    found: List[Tuple[str, str]] = []
    for name in named:
        what = f"history of {context.expose_id}.{name}"
        if name in taken:
            found.append((what, "it is the entity, the start or the end of the window"))
        elif name not in columns:
            found.append((what, withheld.get(name) or f"it {_NOT_READ}"))
    return found


def _prepared(
    context: _Context, expose: Mapping[str, Any], declared: Optional[DeclaredBlock]
) -> Prepared:
    """The window, the versions and the tracked columns of a table's history, or why it has none."""
    window = _window(context, expose)
    if _counts_the_entity(context, window):
        raise _Unformed(_COUNTED_KEY)
    stations, used = _ordered(context, window)
    tracked, unfollowed = _tracked(context, window, declared)
    return Prepared(window, stations, used, tracked, unfollowed)


def _history(
    context: _Context,
    prepared: Prepared,
    notes: List[Tuple[str, str]],
) -> Dict[str, Any]:
    window, stations, used, tracked = (
        prepared.window,
        prepared.stations,
        prepared.used,
        prepared.tracked,
    )
    versions = sum(len(held) for held in stations.values())
    lengths: Counter[int] = Counter(
        (following.start - current.start) // _MS_PER_DAY
        for held in stations.values()
        for current, following in zip(held, held[1:], strict=False)
    )
    found: Dict[str, Any] = {
        "entity": [window.key],
        "start": window.start_column,
        "end": window.end_column,
        "versionsPerEntity": _versions_per_entity(context, stations, versions),
    }
    band = found["versionsPerEntity"].get("sampleSize")
    context.entities = dict(band) if isinstance(band, dict) and "max" in band else None
    context.longest = _published_longest(found["versionsPerEntity"])
    found["firstStart"] = _first_start(context, window, stations, found["versionsPerEntity"])
    found["versionLength"] = _version_length(context, window, lengths)
    found["chain"] = _chain(context, window, stations)
    found["lastVersion"] = _last_version(context, window, stations)
    notes.extend(prepared.unfollowed)
    notes.extend(_unfollowed_candidates(context, window))
    if tracked:
        notes.extend(
            (f"history of {context.expose_id}.{column.name}", _NAMED_BY_LIFECYCLE)
            for column in tracked
            if _withheld_by_lifecycle(window, column)
        )
        columns = {column.name: _entries(context, window, column, stations) for column in tracked}
        found["columns"] = columns
        if len(tracked) >= 2:
            found["reasons"] = _reasons(context, tracked, stations, columns, used)
    return found


def _state_columns(table: Dict[str, Any], plan: "ExposePlan", formed: Mapping[str, Any]) -> None:
    """Name each column *formed* history refers to in the table's ``columns``, as its domain alone.

    The profile reader takes a history only when its entity, start, end and tracked columns are
    columns of the table. A profile that lists every column has them all; one that answers a
    request lists only the asked, so the others are stated by name and domain, which the contract
    declares, and nothing is measured of them.
    """
    named = [*formed["entity"], formed["start"], formed["end"], *formed.get("columns", {})]
    domains = {column.name: column.domain for column in plan.columns}
    columns = table.setdefault("columns", {})
    for name in named:
        columns.setdefault(name, {"domain": domains[name]})


def _windowed(inputs: HistoryStage) -> List[Tuple["ExposePlan", sources.SourceColumns, Any, str]]:
    """The tables whose history is formed: each with its reads, its block and its exposeId."""
    from fluid_build.data_rules._model import declares_validity_window

    found = []
    for plan, read, block in zip(inputs.plans, inputs.reads, inputs.declared, strict=True):
        expose = inputs.exposes.get(plan.expose_id)
        if inputs.asked is not None and plan.expose_id not in inputs.asked:
            continue
        if plan.expose_id in inputs.blocks or expose is None:
            continue
        if declares_validity_window(expose):
            found.append((plan, read, block, plan.expose_id))
    return found


def prepare_histories(inputs: HistoryStage) -> Dict[str, Union[Prepared, str]]:
    """Read what each table's history needs of its records: its tracked columns, or why none forms.

    Nothing is written to the document. :func:`form_histories` asks it when it is not given the
    answer. Which keys a history follows is not read from it: that is the plan's
    (:func:`followed_columns`).
    """
    from fluid_build.profiler import runner

    prepared: Dict[str, Union[Prepared, str]] = {}
    for plan, read, block, expose_id in _windowed(inputs):
        context = _Context(inputs, plan, read, expose_id)
        with runner._timed(inputs.timings, "measure", expose_id):
            try:
                prepared[expose_id] = _prepared(context, inputs.exposes[expose_id], block)
            except _Unformed as why:
                prepared[expose_id] = str(why)
    return prepared


def read_as_text(
    plans: Sequence["ExposePlan"], followed: FrozenSet[Tuple[str, str]]
) -> Dict[str, FrozenSet[str]]:
    """The columns of each table the contract types as numbers that its history follows as text.

    Each is a foreign key into a table the profile releases whole, whose keys are its levels
    (:func:`followed_columns`). The profile writes such a column in the category domain, as a text
    key is, since the reader of a history tracks categorical columns only: and no other column is
    written otherwise. The plan decides it, as it decides the relationship the key follows: a
    key a record then proves is no key of its table is written as a category all the same, and
    only its history is left out.
    """
    held: Dict[str, Set[str]] = {}
    for plan in plans:
        for column in plan.columns:
            if column.domain == "number" and (plan.expose_id, column.name) in followed:
                held.setdefault(plan.expose_id, set()).add(column.name)
    return {expose_id: frozenset(names) for expose_id, names in held.items()}


def form_histories(
    inputs: HistoryStage, prepared: Optional[Mapping[str, Union[Prepared, str]]] = None
) -> List[Tuple[str, str]]:
    """Write the ``history`` of each table that declares a validity window; the asks left out.

    A table a bundle's fidelity block answers is left alone, and so is a table whose contract
    declares no window, unless a request asks for its history: that ask is named with why it is
    not answered. A table whose window the profile cannot form is named with why. The time is
    counted as the table's own measure and check time. With a request (``asked``) only the tables
    it names are formed. *prepared* is what :func:`prepare_histories` read of the same stage.
    """
    from fluid_build.data_rules._model import declares_validity_window
    from fluid_build.profiler import runner

    if prepared is None:
        prepared = prepare_histories(inputs)
    notes: List[Tuple[str, str]] = []
    for plan, read in zip(inputs.plans, inputs.reads, strict=True):
        expose_id = plan.expose_id
        expose = inputs.exposes.get(expose_id)
        if inputs.asked is not None and expose_id not in inputs.asked:
            continue
        if expose_id in inputs.blocks or expose is None:
            continue
        if not declares_validity_window(expose):
            if inputs.asked is not None:
                notes.append((f"history of {expose_id}", _NO_WINDOW))
            continue
        context = _Context(inputs, plan, read, expose_id)
        held = prepared[expose_id]
        if isinstance(held, str):
            notes.append((f"history of {expose_id}", held))
            continue
        with runner._timed(inputs.timings, "measure", expose_id):
            formed = _history(context, held, notes)
            inputs.tables_doc[expose_id]["history"] = formed
            _state_columns(inputs.tables_doc[expose_id], context.plan, formed)
    return notes
