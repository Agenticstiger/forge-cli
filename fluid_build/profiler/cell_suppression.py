# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table of counts released count by count, with an audit of what a reader can work out.

A profile publishes some counts of a table of records and withholds others. The counts are tied
together: a row's cells add up to the row's total, two tables share a margin, a level's records
split into the cells of several statistics. This module releases such a table one count at a time,
in an order fixed in advance, and decides for each count whether to publish it.

**What a reader knows.** A reader holds the document and knows how it was made: this module and
the order. So a decision tells a reader something, and a decision that read a count the document
withholds would tell a reader about that count. Each decision here reads only the model as it
stands (what was known before the first count, the counts already published, and what each
withheld one tells) and the count being decided. This is the idea of simulatable auditing
(Kenthapadi, Mishra and Nissim, "Simulatable auditing", PODS 2005): a refusal must be one the
reader could have worked out alone, so that it says nothing new.

**The decision.** A count the rule protects (fewer than ``minimumCell`` records, or none where
zeros are disclosive) is never published. Before a count is read, the audit asks whether
withholding it, which tells a reader that it may be one the rule protects, pins a count the rule
protects (gives it a single value a reader can tell). If it does, the count is withheld whatever it
holds, which tells a reader nothing. Otherwise the audit asks whether publishing it would pin
nothing whatever value the rule leaves unprotected it holds: each interval a reader could be told
is tried (at most :data:`MOST_VALUES` of them). Only then is the count read, and its own value
decides alone: it is published when the rule does not protect it, and withheld when it does, which
says no more than that. Where some unprotected value would pin a count, the count is withheld
whatever it holds. So a withheld count is either one the rule protects or one whose withholding
says nothing, and every table the model holds decides as the true one does. A count the model
already holds, unprotected, is published: it tells nothing. A table every count of which passes
the rule is published whole (:func:`failing`); a release of any other holds how it fails, so that
it says nothing of the tables published whole: it is released from every table of its model that
fails, a union of models. What a reader learns beyond the published counts is the residual of any
cell suppression: that a count withheld by its own value is one the rule protects (below
``minimumCell``), never which value it holds.

**A reader of the published counts.** A release is also kept against a reader who holds only the
counts published (no withheld count and no decision): no publication may let that reader bound a
count below ``minimumCell`` where it could not before. This is the upper protection level of the
threshold rule in the Handbook (section 4.2.2) and in GaussSuppression's protection intervals.

**The audit.** A count is pinned when every table of a *model* gives it one value. A model is a
set of linear facts over nonnegative whole numbers (cells), and the audit solves it exactly, as
integer programs (scipy's ``milp``, HiGHS, BSD licence). The model holds at least what a reader
knows, never less: where a reader's knowledge cannot be written as such facts, the model holds
more (the caller fixes what the counts do not concern, and a withheld count is taken to be one the
rule protects, which is one of the things it may be). So every table of the model is one a reader
cannot rule out, and a count that takes two values in the model takes two values for every
reader. This is the minimum and maximum of each suppressed cell over the published table of the
Handbook on Statistical Disclosure Control (2nd edition, section 4.3), asked of a reader who knows
how the table was released. Withholding a published count beside a small one follows the idea of
Statistics Norway's GaussSuppression (R package, MIT licence,
https://github.com/statisticsnorway/ssb-gausssuppression): a withheld count is safe only if what
is published does not determine it. The code here is this module's own; it copies nothing from
that package or from any other suppression tool.

The caller names the counts (*targets*) a reader may try to work out, and those a reader pins
before anything is released (*exempt*: no release gives those away).

scipy is imported only when a release runs, so ``fluid --help`` and a profile that releases no
such table never load it. It is part of the ``profile`` extra.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import FrozenSet, List, Optional, Sequence, Set, Tuple

from fluid_build.profiler import disclosure

__all__ = [
    "Fact",
    "SolverFailure",
    "State",
    "Item",
    "MOST_CELLS",
    "MOST_SOLVES",
    "MOST_WORK",
    "SOLVE_SIZE",
    "Model",
    "Sum",
    "Budget",
    "Exhausted",
    "fresh_budget",
    "fails",
    "failing",
    "is_protected",
    "protected_range",
    "pinned",
    "release",
    "watched",
    "weight_of",
]

#: The most integer programs one release reads, the audits before its first count included; the
#: most work they may take, each program counting its model's weight (:func:`weight_of`); and the
#: most cells a model holds. Past the first two, every count still to be decided is withheld (and
#: the table whole, when the audits before the first count use them up); past the third, the caller
#: withholds the table whole. All are counts, so the outcome never depends on the machine.
MOST_SOLVES = 4000
MOST_WORK = 24_000
MOST_CELLS = 2500
#: The square of the cells of a model whose program weighs one: a program's cost grows with its
#: cells and with its facts, which grow with its cells.
SOLVE_SIZE = 40_000
#: The most branch-and-bound nodes one integer program reads. Past it the program ends unsolved
#: and the table is withheld whole: a count of nodes, not a time, so the machine decides nothing.
MOST_NODES = 20000
#: The most published values a count that cannot be small is tried at (see :func:`release`).
MOST_VALUES = 64

_INSTALL = (
    "the cell-level audit of fluid profile needs scipy; install the profile extra: "
    "pip install 'data-product-forge[profile]'"
)


@dataclass(frozen=True)
class Sum:
    """A count of the table: the cells at *cells* less those at *less*."""

    cells: Tuple[int, ...]
    less: Tuple[int, ...] = ()

    def of(self, values: Sequence[int]) -> int:
        return sum(values[at] for at in self.cells) - sum(values[at] for at in self.less)


@dataclass(frozen=True)
class Fact:
    """What a reader knows of a count: it lies from *low* to *high* (``None``: no upper bound)."""

    sum: Sum
    low: int
    high: Optional[int]


@dataclass(frozen=True)
class Model:
    """*size* nonnegative whole-number cells and the *facts* a reader knows of them."""

    size: int
    facts: Tuple[Fact, ...]
    #: What one integer program over the model takes of a release's budget, set by the caller
    #: from what a reader knows of the model's size (:func:`weight_of`), never from the records.
    weight: int = 1

    def holding(self, *more: Fact) -> "Model":
        return Model(self.size, self.facts + tuple(more), self.weight)


@dataclass(frozen=True)
class Item:
    """One count to decide: *shown*, which holds *value*, and what publishing it tells.

    *told* are the facts a reader learns when it is published: its own value, as the document
    writes it (a rounded count tells an interval). *group* names the counts that tell
    *with_group* too when the first of them is published: a histogram group's size, written beside
    its first published cell.
    """

    shown: Sum
    value: int
    told: Tuple[Fact, ...]
    group: str = ""
    with_group: Tuple[Fact, ...] = ()
    base: int = 1
    band: Optional[disclosure.DisclosureRule] = None

    def told_at(self, value: int) -> Tuple[int, int]:
        """The interval a reader would be told were the count *value*: a rounded count's, or
        the ``sampleSize`` band of *band*'s rule."""
        if self.band is not None:
            found = disclosure.sample_size(value, self.band)
            return found["min"], found["max"]
        return _told(value, self.base)


class SolverFailure(RuntimeError):
    """An integer program that ended neither solved, infeasible nor unbounded."""


class Exhausted(SolverFailure):
    """The audits of a release used up :data:`MOST_SOLVES`."""


#: The solves a release has left, shared by the audits before its first count and the release.
Budget = List[int]


def weight_of(cells: int) -> int:
    """The weight of a program over a model of *cells* cells: one up to :data:`SOLVE_SIZE`."""
    return max(1, -(-cells * cells // SOLVE_SIZE))


def fresh_budget(weight: int = 1) -> Budget:
    """A fresh budget for programs of *weight*: :data:`MOST_SOLVES` of them, within
    :data:`MOST_WORK`."""
    return [min(MOST_SOLVES * weight, MOST_WORK)]


def _allowance(spent: Optional[Budget]) -> Optional[int]:
    return None if spent is None else spent[0]


def _charge(spent: Optional[Budget], solves: int) -> None:
    """Take *solves* from *spent*; raise :class:`Exhausted` once it holds none."""
    if spent is None:
        return
    spent[0] -= solves
    if spent[0] <= 0:
        raise Exhausted("the audit of the table needs more integer programs than a release reads")


def protected_range(rule: disclosure.DisclosureRule) -> Optional[Tuple[int, int]]:
    """The counts the rule protects, as one interval; ``None``: none.

    A count below ``minimumCell`` (a zero too, where zeros are disclosive), and a positive count
    that rounds to zero, which a document would write as a zero (:func:`disclosure.check_rounding`).
    Both start at the least count, so together they are one interval.
    """
    low = 0 if rule.zeros_disclosive else 1
    rounds_to_zero = disclosure._rounding_interval(0, rule.rounding_base)[1]
    high = max(rule.minimum_cell - 1, rounds_to_zero)
    return (low, high) if high >= low else None


def is_protected(value: int, rule: disclosure.DisclosureRule) -> bool:
    """Whether the rule protects *value*: its size or its rounding withholds it."""
    return (
        not disclosure.check_count(value, rule).published
        or not disclosure.check_rounding(value, rule).published
    )


_protected_range, _is_protected = protected_range, is_protected


class _Solver:
    """Tables of one model, each the one at the least or the largest value of a count."""

    def __init__(self, model: Model, left: Optional[Budget] = None) -> None:
        try:
            import numpy as np
            from scipy.optimize import Bounds, LinearConstraint, milp
            from scipy.sparse import coo_array
        except ImportError as error:  # pragma: no cover - the profile extra brings both
            raise RuntimeError(_INSTALL) from error
        self._np, self._milp = np, milp
        rows = [fact for fact in model.facts if fact.sum.cells or fact.sum.less]
        entries: List[float] = []
        row_at: List[int] = []
        column_at: List[int] = []
        low = np.zeros(len(rows))
        high = np.full(len(rows), np.inf)
        for at, fact in enumerate(rows):
            for weight, members in ((1.0, fact.sum.cells), (-1.0, fact.sum.less)):
                for cell in members:
                    entries.append(weight)
                    row_at.append(at)
                    column_at.append(cell)
            low[at] = fact.low
            if fact.high is not None:
                high[at] = fact.high
        # Repeated positions add up, as a cell listed twice in a sum counts twice.
        matrix = coo_array((entries, (row_at, column_at)), shape=(len(rows), model.size)).tocsr()
        self._constraints = [LinearConstraint(matrix, low, high)] if rows else []
        self._bounds = Bounds(np.zeros(model.size), np.full(model.size, np.inf))
        self._size = model.size
        self._left = left
        self._weight = model.weight
        self.solves = 0
        self.unbounded = False

    def table(self, objective: Optional[Sum] = None, largest: bool = False) -> Optional[List[int]]:
        """A table of the model, one at the least (or *largest*) *objective*; ``None``: none.

        A count with no upper bound has no largest value: no table is returned, and
        :attr:`unbounded` says so.
        """
        np = self._np
        weights = np.zeros(self._size)
        if objective is not None:
            sign = -1.0 if largest else 1.0
            for cell in objective.cells:
                weights[cell] += sign
            for cell in objective.less:
                weights[cell] -= sign
        if self._left is not None:
            if self._left[0] < self._weight:
                raise Exhausted("the audit needs more integer programs than the release has left")
            self._left[0] -= self._weight
        self.solves += self._weight
        result = self._milp(
            weights,
            integrality=np.ones(self._size),
            bounds=self._bounds,
            constraints=self._constraints,
            options={"mip_rel_gap": 0.0, "presolve": True, "node_limit": MOST_NODES},
        )
        self.unbounded = result.status == 3
        if result.status not in (0, 2, 3) or (result.status == 0 and result.x is None):
            # A limit or a numerical failure is not "no table": the release cannot read the
            # model, and the caller withholds the table whole.
            raise SolverFailure(f"the integer program ended with status {result.status}")
        if result.status != 0:
            return None
        return [int(round(value)) for value in result.x]


#: Audits already made, by their whole input: an audit is a function of its input alone, so a
#: profile that meets one model twice reads it once. Each entry keeps the solves it took, so the
#: budget of a release never depends on what was asked before it.
_MEMO: "OrderedDict[object, Tuple[Optional[Tuple[int, ...]], int]]" = OrderedDict()
_MEMO_SIZE = 20000


def _recalled(key: object, allowance: Optional[int]) -> bool:
    """Whether *key* was audited before, within *allowance* solves.

    An audit remembered with more solves than *allowance* raises :class:`Exhausted`, as running it
    again would: the outcome never depends on what was asked before.
    """
    if key not in _MEMO:
        return False
    _MEMO.move_to_end(key)
    if allowance is not None and _MEMO[key][1] > allowance:
        raise Exhausted("the audit needs more integer programs than the release has left")
    return True


def _left(allowance: Optional[int]) -> Optional[Budget]:
    return None if allowance is None else [allowance]


def _remember(key: object, found: Optional[Tuple[int, ...]], solves: int) -> None:
    _MEMO[key] = (found, solves)
    if len(_MEMO) > _MEMO_SIZE:
        _MEMO.popitem(last=False)


#: What a release reads: a union of models. A table is one a reader cannot rule out when some model
#: of the union holds it.
State = Tuple[Model, ...]


def _state(model: "Model | Sequence[Model]") -> State:
    return (model,) if isinstance(model, Model) else tuple(model)


def _hold(state: State, *facts: Fact) -> State:
    return tuple(model.holding(*facts) for model in state)


def _pins(
    state: State,
    targets: Sequence[Sum],
    exempt: FrozenSet[int],
    rule: disclosure.DisclosureRule,
    allowance: Optional[int] = None,
) -> Tuple[Optional[Tuple[int, ...]], int]:
    """The targets *state* pins to a value the rule protects, and the solves that took.

    Past *allowance* solves the audit stops and raises :class:`Exhausted`; a stopped audit is not
    remembered.

    ``None`` when no model of the state holds a table. A target is pinned when every table of every
    model gives it one value: it is read only while every table found so far gives it one value
    that the rule protects, and then each model is asked for its largest and least value of it. A
    target with no largest value takes many.
    """
    key = (state, tuple(targets), exempt, rule)
    if _recalled(key, allowance):
        return _MEMO[key]
    left = _left(allowance)
    solvers = [_Solver(model, left) for model in state]
    seen: List[List[int]] = []
    held: List[_Solver] = []
    for solver in solvers:
        first = solver.table()
        if first is not None:
            seen.append(first)
            held.append(solver)
    found: Optional[Tuple[int, ...]] = None
    if held:
        pinned_at: List[int] = []
        for at, target in enumerate(targets):
            if at in exempt:
                continue
            values = {target.of(each) for each in seen}
            if len(values) > 1:
                continue
            (value,) = values
            if not _is_protected(value, rule):
                continue
            if not any(_moves(solver, target, value, seen) for solver in held):
                pinned_at.append(at)
        found = tuple(pinned_at)
    solves = sum(solver.solves for solver in solvers)
    _remember(key, found, solves)
    return found, solves


def _moves(solver: _Solver, target: Sum, value: int, seen: List[List[int]]) -> bool:
    """Whether a table of the solver's model gives *target* a value other than *value*."""
    for largest in (True, False):
        other = solver.table(target, largest=largest)
        if other is None:
            if solver.unbounded:  # no largest value: the target takes many
                return True
            return False  # no answer: read as pinned, the safe side

        seen.append(other)
        if target.of(other) != value:
            return True
    return False


def _bounds(
    state: State, shown: Sum, allowance: Optional[int] = None
) -> Tuple[Optional[Tuple[int, int]], int]:
    """The least and the largest value of *shown* over *state*, and the solves that took.

    ``None`` when no model holds a table, or when a model gives *shown* no largest value.
    """
    key = ("bounds", state, shown)
    if not _recalled(key, allowance):
        left = _left(allowance)
        least: Optional[int] = None
        largest: Optional[int] = None
        solves = 0
        found: Optional[Tuple[int, ...]] = None
        open_ended = False
        for model in state:
            solver = _Solver(model, left)
            low = solver.table(shown)
            if low is not None:
                high = solver.table(shown, largest=True)
                if high is None:
                    open_ended = True
                else:
                    value = shown.of(low)
                    least = value if least is None else min(least, value)
                    top = shown.of(high)
                    largest = top if largest is None else max(largest, top)
            solves += solver.solves
            if open_ended:
                break
        if not open_ended and least is not None and largest is not None:
            found = (least, largest)
        _remember(key, found, solves)
    held, solves = _MEMO[key]
    return (None if held is None else (held[0], held[1])), solves


def _small(
    state: State,
    targets: Sequence[Sum],
    watch: Tuple[int, ...],
    rule: disclosure.DisclosureRule,
    allowance: Optional[int] = None,
    empty: bool = False,
) -> Tuple[bool, int]:
    """Whether *state* bounds a target of *watch* below ``minimumCell``, and the solves that took.

    A target is bounded so when its largest value over the state is one the rule protects (below
    ``minimumCell``, or a positive count that rounds to zero). A state that holds no table bounds
    nothing, or, with *empty*, every target: a reader whose model holds no table is one the release
    cannot vouch for.
    """
    key = ("small", state, tuple(targets), watch, rule, empty)
    protected = _protected_range(rule)
    clear = rule.minimum_cell if protected is None else protected[1] + 1
    if not _recalled(key, allowance):
        left = _left(allowance)
        solvers = [_Solver(model, left) for model in state]
        seen: List[List[int]] = []
        held: List[_Solver] = []
        for solver in solvers:
            first = solver.table()
            if first is not None:
                seen.append(first)
                held.append(solver)
        found = empty and not held
        for at in watch if held else ():
            target = targets[at]
            if any(target.of(each) >= clear for each in seen):
                continue
            largest = -1
            for solver in held:
                top = solver.table(target, largest=True)
                if top is None:
                    largest = -1 if not solver.unbounded else clear
                    if not solver.unbounded:
                        found = True  # no answer: read as bounded, the safe side
                    break
                seen.append(top)
                largest = max(largest, target.of(top))
                if largest >= clear:
                    break
            if found or _is_protected(largest, rule):
                found = True
                break
        _remember(key, (1,) if found else (), sum(solver.solves for solver in solvers))
    held_found, solves = _MEMO[key]
    return bool(held_found), solves


def watched(
    model: "Model | Sequence[Model]",
    targets: Sequence[Sum],
    exempt: FrozenSet[int],
    rule: disclosure.DisclosureRule,
    spent: Optional[Budget] = None,
) -> Tuple[int, ...]:
    """The targets *model* does not bound below ``minimumCell``: those a release must keep so."""
    state = _state(model)
    kept: List[int] = []
    for at in range(len(targets)):
        if at in exempt:
            continue
        found, solves = _small(state, targets, (at,), rule, _allowance(spent))
        _charge(spent, solves)
        if not found:
            kept.append(at)
    return tuple(kept)


def pinned(
    model: "Model | Sequence[Model]",
    targets: Sequence[Sum],
    rule: disclosure.DisclosureRule,
    spent: Optional[Budget] = None,
) -> Optional[FrozenSet[int]]:
    """The targets every table of *model* (or of a union of models) gives one value the rule
    protects; ``None``: no table."""
    found, solves = _pins(_state(model), targets, frozenset(), rule, _allowance(spent))
    _charge(spent, solves)
    return None if found is None else frozenset(found)


def _feasible(model: Model, allowance: Optional[int] = None) -> Tuple[bool, int]:
    """Whether *model* holds a table, and the solves that took (remembered, as an audit is)."""
    key = ("feasible", model)
    if not _recalled(key, allowance):
        solver = _Solver(model, _left(allowance))
        found = solver.table()
        _remember(key, () if found is not None else None, solver.solves)
    held, solves = _MEMO[key]
    return held is not None, solves


def _unprotected(
    low: int, high: int, protected: Optional[Tuple[int, int]]
) -> List[Tuple[int, int]]:
    """The parts of ``low .. high`` the rule does not protect: at most two intervals."""
    if protected is None:
        return [(low, high)]
    parts = [(low, min(high, protected[0] - 1)), (max(low, protected[1] + 1), high)]
    return [(first, last) for first, last in parts if first <= last]


def _told(value: int, base: int) -> Tuple[int, int]:
    """The interval a count rounded to *base* is told as: every count that rounds as it does."""
    quotient, remainder = divmod(value, base)
    if 2 * remainder > base or (2 * remainder == base and quotient % 2 == 1):
        quotient += 1  # as disclosure.round_count: a tie goes to the even multiple
    return disclosure._rounding_interval(quotient * base, base)


def failing(
    model: Model,
    targets: Sequence[Sum],
    values: Sequence[int],
    rule: disclosure.DisclosureRule,
    spent: Optional[Budget] = None,
) -> Optional[State]:
    """The tables of *model* that fail the rule, when the table *values* does; ``None`` otherwise.

    *values* are the table's cells. A table every target of which passes is published whole, and a
    reader learns only that no count of it is one the rule protects. Any other is released from
    the union, over the targets, of *model* with that target one the rule protects (the models that
    hold no table left out): every table of *model* that fails, and no other. Every one of them is
    released alike, and none is published whole.
    """
    if not any(_is_protected(each.of(values), rule) for each in targets):
        return None
    return fails(model, targets, rule, spent)


def fails(
    model: Model,
    targets: Sequence[Sum],
    rule: disclosure.DisclosureRule,
    spent: Optional[Budget] = None,
) -> Optional[State]:
    """Every table of *model* that fails the rule, whichever table the records hold.

    The union, over the targets, of *model* with that target one the rule protects (the models
    that hold no table left out); empty when every table of *model* passes. ``None`` when the rule
    protects no count. It reads no count of the records, so a decision taken from it alone tells
    a reader nothing of whether the records pass.
    """
    protected = _protected_range(rule)
    if protected is None:
        return None
    pieces: List[Model] = []
    for target in dict.fromkeys(targets):
        piece = model.holding(Fact(target, *protected))
        held, solves = _feasible(piece, _allowance(spent))
        _charge(spent, solves)
        if held:
            pieces.append(piece)
    return tuple(pieces)


def release(
    model: "Model | Sequence[Model]",
    items: Sequence[Item],
    targets: Sequence[Sum],
    exempt: FrozenSet[int],
    rule: disclosure.DisclosureRule,
    told: "Model | Sequence[Model] | None" = None,
    watch: Tuple[int, ...] = (),
    spent: Optional[Budget] = None,
) -> List[bool]:
    """Whether each of *items* is published, decided in their order.

    *told* models a reader who holds only what is published (no withheld count, no decision):
    each item published is added to it, and no publication may let it bound a target of *watch*
    below ``minimumCell``.

    *model* holds what a reader knows before the first item; *exempt* are the targets a reader
    pins already. Each decision reads the model as it stands and, only where every value the
    rule leaves unprotected is safe to publish, the item's own value (see the module's
    docstring), and no decision lets the model pin another target to a value the rule protects.
    Past :data:`MOST_SOLVES` or :data:`MOST_WORK` (with *spent*: once *spent*, which the audits
    before the first item share, holds none), every item left is withheld.
    """
    protected = _protected_range(rule)
    published: List[bool] = []
    groups: Set[str] = set()
    state = _state(model)
    if not state:
        return [False] * len(items)  # no model of the table: nothing is read, every item withheld
    budget = spent if spent is not None else fresh_budget(max(each.weight for each in state))
    reader = None if told is None else _state(told)

    def bounded(candidate: Optional[State]) -> bool:
        """Whether publishing leaves *candidate*, the reader of what is published, bounding a
        watched target below ``minimumCell``."""
        if candidate is None or not watch:
            return False
        if budget[0] <= 0:
            return True
        try:
            found, solves = _small(candidate, targets, watch, rule, budget[0], empty=True)
        except Exhausted:
            budget[0] = 0
            return True
        budget[0] -= solves
        return found

    def reading(*facts: Fact) -> Optional[State]:
        return None if reader is None else _hold(reader, *facts)

    def told_facts(item: Item) -> Tuple[Fact, ...]:
        return item.told + (item.with_group if group_of(item) is not None else ())

    def pins(candidate: State) -> Optional[Tuple[int, ...]]:
        if budget[0] <= 0:
            return (-1,)
        try:
            found, solves = _pins(candidate, targets, exempt, rule, budget[0])
        except Exhausted:
            budget[0] = 0
            return (-1,)
        budget[0] -= solves
        return found

    def bounds(candidate: State, shown: Sum) -> Optional[Tuple[int, int]]:
        if budget[0] <= 0:
            return None
        try:
            found, solves = _bounds(candidate, shown, budget[0])
        except Exhausted:
            budget[0] = 0
            return None
        budget[0] -= solves
        return found

    def group_of(item: Item) -> Optional[Sum]:
        """The group size told beside *item*, when it is not told yet."""
        if item.group in groups or not item.with_group:
            return None
        return item.with_group[0].sum

    def held(candidate: State, shown: Sum, low: int, high: Optional[int]) -> bool:
        """Whether every table of *candidate* gives *shown* a value from *low* to *high*."""
        found = bounds(candidate, shown)
        return found is not None and found[0] >= low and (high is None or found[1] <= high)

    def piece_of(item: Item) -> Fact:
        """What publishing *item* tells: its told interval, less the values the rule protects.

        Every table whose count lies there publishes it, and tells the same.
        """
        low, high = item.told_at(item.value)
        for first, last in _unprotected(low, high, protected):
            if first <= item.value <= last:
                return Fact(item.shown, first, last)
        raise AssertionError("a protected count is never published")  # pragma: no cover

    def tells(item: Item) -> Tuple[Fact, ...]:
        return (piece_of(item),) + (item.with_group if group_of(item) is not None else ())

    def known(item: Item) -> bool:
        """Whether the model holds what publishing *item* tells, and that it is unprotected.

        Read from the model alone: the item's reach must lie in one unprotected piece of one told
        interval, so every table of the model holds it there, and the true one with them.
        """
        reach = bounds(state, item.shown)
        if reach is None:
            return False
        if not any(
            first <= reach[0] and reach[1] <= last
            for first, last in _unprotected(*item.told_at(reach[0]), protected)
        ):
            return False
        group = group_of(item)
        return group is None or all(
            held(state, fact.sum, fact.low, fact.high) for fact in item.with_group
        )

    def every_value_safe(item: Item) -> bool:
        """Whether publishing *item* pins nothing, whatever unprotected value it holds.

        Each told interval the model lets the item reach is tried, less the values the rule
        protects (those are withheld), and beside it each interval the group's size, told with
        the group's first published count, may be told as: at most :data:`MOST_VALUES` in all.
        """
        reach = bounds(state, item.shown)
        if reach is None:
            return False
        group = group_of(item)
        tried = 0
        value = reach[0]
        while value <= reach[1]:
            low, high = item.told_at(value)
            for first, last in _unprotected(low, high, protected):
                piece = _hold(state, Fact(item.shown, first, last))
                spans: List[Optional[Fact]] = [None]
                if group is not None:
                    width = bounds(piece, group)
                    if width is None:
                        if budget[0] <= 0:
                            return False
                        continue  # no table holds the item here
                    spans = []
                    size = width[0]
                    while size <= width[1]:
                        told = _told(size, item.base)
                        spans.append(Fact(group, *told))
                        size = told[1] + 1
                        if len(spans) > MOST_VALUES:
                            return False
                for span in spans:
                    tried += 1
                    if tried > MOST_VALUES:
                        return False
                    found = pins(piece if span is None else _hold(piece, span))
                    if found not in ((), None):
                        return False
                    if found == () and bounded(
                        reading(Fact(item.shown, low, high), *(() if span is None else (span,)))
                    ):
                        return False
            value = high + 1
        return True

    for item in items:
        if protected is None:  # the rule protects no count: each is published
            published.append(True)
            state = _hold(state, *item.told, *(() if item.group in groups else item.with_group))
            groups.add(item.group)
            continue
        withheld = _hold(state, Fact(item.shown, *protected))
        found = pins(withheld)
        if found is not None and found != ():
            published.append(False)  # whatever it holds: this tells a reader nothing
            continue
        # Withholding the item as one the rule protects pins nothing (or no table of the model
        # makes it one). Its own value decides only when every value the rule leaves unprotected
        # is safe to publish: then a withheld item is one the rule protects, and a published one
        # tells only its own interval. Otherwise it is withheld whatever it holds.
        if found is None and known(item) and not bounded(reading(*told_facts(item))):
            decided = True
        elif every_value_safe(item):
            decided = not _is_protected(item.value, rule)
        else:
            published.append(False)
            continue
        published.append(decided)
        if decided:
            reader = reading(*told_facts(item))
            state = _hold(state, *tells(item))
            groups.add(item.group)
        else:
            state = withheld
    # A count withheld that a reader can now work out, and that the rule does not protect, is
    # published: it tells nothing more.
    for at, item in enumerate(items):
        if published[at] or protected is None:
            continue
        if known(item) and not bounded(reading(*told_facts(item))):
            published[at] = True
            reader = reading(*told_facts(item))
            groups.add(item.group)
    return published
