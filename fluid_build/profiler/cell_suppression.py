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
the rule is published whole; a release of any other holds how it fails, so that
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
integer programs (HiGHS, through its Python interface ``highspy``, MIT licence; see
:class:`_Program`). The model holds at least what a reader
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

highspy is imported only when a release runs, so ``fluid --help`` and a profile that releases no
such table never load it. It is part of the ``profile`` extra, and a profile that may form a
history looks for it before it reads a record (:func:`available`).
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from fluid_build._optional import is_available, require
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
    "available",
    "fails",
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

#: What the solver is for, in the message that asks for the ``profile`` extra.
_FEATURE = "the cell-level audit of fluid profile"


def _kept(self: object, name: str, value: Any) -> Any:
    """Keep *value* on the immutable object *self* under *name*, and return it."""
    object.__setattr__(self, name, value)
    return value


@dataclass(frozen=True)
class Sum:
    """A count of the table: the cells at *cells* less those at *less*."""

    cells: Tuple[int, ...]
    less: Tuple[int, ...] = ()

    def __hash__(self) -> int:
        return hash(self.key)

    @property
    def key(self) -> bytes:
        """The sum written out: the same bytes for equal sums, and for no others."""
        found = self.__dict__.get("_key")
        if found is None:
            found = _kept(self, "_key", _numbers(self.cells) + b";" + _numbers(self.less))
        return found  # type: ignore[no-any-return]

    def of(self, values: Sequence[int]) -> int:
        return sum(values[at] for at in self.cells) - sum(values[at] for at in self.less)

    @property
    def row(self) -> Tuple[Tuple[int, ...], Tuple[float, ...]]:
        """The positions the sum reads, in order, and how many times each counts (a position
        listed twice counts twice; one listed in *cells* and in *less* cancels)."""
        found = self.__dict__.get("_row")
        if found is None:
            counts: Dict[int, int] = {}
            for cell in self.cells:
                counts[cell] = counts.get(cell, 0) + 1
            for cell in self.less:
                counts[cell] = counts.get(cell, 0) - 1
            places = tuple(cell for cell in sorted(counts) if counts[cell])
            found = _kept(self, "_row", (places, tuple(float(counts[at]) for at in places)))
        return found  # type: ignore[no-any-return]


def _numbers(numbers: Sequence[int]) -> bytes:
    return ",".join(map(str, numbers)).encode("ascii")


@dataclass(frozen=True)
class Fact:
    """What a reader knows of a count: it lies from *low* to *high* (``None``: no upper bound)."""

    sum: Sum
    low: int
    high: Optional[int]

    def __hash__(self) -> int:
        return hash(self.key)

    @property
    def key(self) -> bytes:
        """The fact written out on one line: the same bytes for equal facts, and no others."""
        found = self.__dict__.get("_key")
        if found is None:
            high = b"-" if self.high is None else str(self.high).encode("ascii")
            found = _kept(self, "_key", b"%s|%d|%s\n" % (self.sum.key, self.low, high))
        return found  # type: ignore[no-any-return]


@dataclass(frozen=True, eq=False)
class Model:
    """*size* nonnegative whole-number cells and the *facts* a reader knows of them.

    Two models are equal when their size, facts (in order) and weight are: compared by a digest of
    them (:attr:`digest`), so an audit that meets a model it has met before finds it at once,
    however large the model.
    """

    size: int
    facts: Tuple[Fact, ...]
    #: What one integer program over the model takes of a release's budget, set by the caller
    #: from what a reader knows of the model's size (:func:`weight_of`), never from the records.
    weight: int = 1

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Model):
            return NotImplemented
        return self is other or self.digest == other.digest

    def __hash__(self) -> int:
        return hash(self.digest)

    def _hasher(self) -> Any:
        """The digest's state after the size, the weight and every fact, kept for the models
        :meth:`holding` builds on this one."""
        found = self.__dict__.get("_state")
        if found is None:
            found = hashlib.blake2b(b"%d|%d\n" % (self.size, self.weight), digest_size=16)
            for fact in self.facts:
                found.update(fact.key)
            _kept(self, "_state", found)
        return found

    @property
    def digest(self) -> bytes:
        """A BLAKE2b digest of the size, the weight and the facts in order (each fact on a line
        of its own, so the bytes read back one way only)."""
        found = self.__dict__.get("_digest")
        if found is None:
            found = _kept(self, "_digest", self._hasher().digest())
        return found  # type: ignore[no-any-return]

    def __reduce__(self) -> Tuple[Any, ...]:
        return (Model, (self.size, self.facts, self.weight))

    def holding(self, *more: Fact) -> "Model":
        held = Model(self.size, self.facts + tuple(more), self.weight)
        state = self._hasher().copy()
        for fact in more:
            state.update(fact.key)
        _kept(held, "_state", state)
        return held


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


def _highspy() -> Any:
    """The HiGHS module (the ``profile`` extra), imported when the first audit runs."""
    return require("highspy", "profile", _FEATURE)


def _numpy() -> Any:
    """numpy, which highspy itself needs."""
    import numpy

    return numpy


def available() -> bool:
    """Whether the solver the audit needs is installed, found without importing it.

    A profile asks this before it reads a table, so that a missing extra stops it at once rather
    than once some table's counts call for an audit.
    """
    return is_available("highspy")


class _Program:
    """One model written as HiGHS reads it, solved for one objective at a time.

    A table at the least value of an objective is looked for first among the vertices of the
    model's linear relaxation (its cells read as real numbers): the relaxation is solved by the
    simplex method, and its answer is rounded. When the rounded cells are a table of the model
    (each fact checked in whole numbers) and their objective is less than a unit above the
    relaxation's least value, no table has a lower one (the objective of a table is a whole
    number, and no table is below the relaxation), so the rounded table is one at the least value.
    A relaxation with no solution means the model holds no table. Otherwise the integer program
    is solved by branch and bound. Either way the answer is the integer program's own: which
    tables exist, and the least value, never depend on the route.

    Each solve starts from the model alone (:meth:`highspy.Highs.clearSolver`), so the table found
    depends only on the model and the objective, never on what was asked of the model before.
    """

    def __init__(self, model: Model) -> None:
        highspy = _highspy()
        numpy = _numpy()
        size = model.size
        # A fact whose sum lists a cell is a row, one whose cells cancel too: its bounds alone
        # then say whether a table exists (the sum is zero).
        written = [(fact, fact.sum.row) for fact in model.facts if fact.sum.cells or fact.sum.less]
        starts = numpy.zeros(len(written) + 1, dtype=numpy.int32)
        index: List[int] = []
        value: List[float] = []
        for at, (_, (places, counts)) in enumerate(written):
            index.extend(places)
            value.extend(counts)
            starts[at + 1] = len(index)
        self._starts = starts
        self._index = numpy.array(index, dtype=numpy.int32)
        self._value = numpy.array(value, dtype=float)
        self._low = numpy.array([float(fact.low) for fact, _ in written])
        self._high = numpy.array(
            [highspy.kHighsInf if fact.high is None else float(fact.high) for fact, _ in written]
        )
        self._size = size
        self._columns = numpy.arange(size, dtype=numpy.int32)
        #: Answers already found, by objective and direction: a solve depends on the model and the
        #: objective alone, so asking again gives the same answer.
        self._answers: "OrderedDict[Tuple[bytes, bool], Tuple[str, Optional[Tuple[int, ...]]]]" = (
            OrderedDict()
        )

    def _holds(self, cells: Any) -> bool:
        """Whether *cells* (whole numbers, as an array) are a table of the model: nonnegative,
        and within every fact the program reads."""
        if self._size and cells.min() < 0:
            return False
        # Each fact's sum, read off the rows as written: whole numbers well below 2**53 are exact
        # as floating point numbers, and so are their running sums and the differences of those.
        numpy = _numpy()
        running = numpy.concatenate(([0.0], numpy.cumsum(self._value * cells[self._index])))
        found = running[self._starts[1:]] - running[self._starts[:-1]]
        return bool((found >= self._low).all() and (found <= self._high).all())

    def _run(self, kind: str, weights: List[float]) -> Any:
        """Load the program (*kind* ``relaxed`` or ``integer``) into this thread's HiGHS for it,
        set the objective, solve it from the start, and return the solver."""
        highspy = _highspy()
        numpy = _numpy()
        solver = _solver_here(kind)
        if _HERE.loaded.get(kind) is not self:
            _HERE.loaded[kind] = None
            size = self._size
            # One integrality entry for each cell: highspy reads that many, whatever it is given.
            sort = highspy.HighsVarType.kInteger
            if kind == "relaxed":
                sort = highspy.HighsVarType.kContinuous
            integrality = numpy.full(size, int(sort), numpy.int32)
            loaded = solver.passModel(
                size,
                len(self._low),
                len(self._index),
                int(highspy.MatrixFormat.kRowwise),
                int(highspy.ObjSense.kMinimize),
                0.0,
                numpy.zeros(size),
                numpy.zeros(size),
                numpy.full(size, highspy.kHighsInf),
                self._low,
                self._high,
                self._starts,
                self._index,
                self._value,
                integrality,
            )
            if loaded == highspy.HighsStatus.kError:
                raise SolverFailure("the integer program could not be loaded")
            _HERE.loaded[kind] = self
        solver.clearSolver()
        solver.changeColsCost(self._size, self._columns, weights)
        if solver.run() == highspy.HighsStatus.kError:
            return None
        return solver

    def answer(
        self, objective: Optional[Sum], largest: bool
    ) -> Tuple[str, Optional[Tuple[int, ...]]]:
        """``("table", cells)`` at the least (or *largest*) *objective*, ``("none", None)`` (no
        table) or ``("unbounded", None)``."""
        key = (b"" if objective is None else objective.key, largest)
        found = self._answers.get(key)
        if found is not None:
            self._answers.move_to_end(key)
            return found
        weights = [0.0] * self._size
        if objective is not None:
            sign = -1.0 if largest else 1.0
            for cell in objective.cells:
                weights[cell] += sign
            for cell in objective.less:
                weights[cell] -= sign
        told, cells = self._solve(weights)
        found = self._answers[key] = (told, None if cells is None else tuple(cells))
        if len(self._answers) > _ANSWERS:
            self._answers.popitem(last=False)
        return found

    def _solve(self, weights: List[float]) -> Tuple[str, Optional[List[int]]]:
        status = _highspy().HighsModelStatus
        solver = self._run("relaxed", weights)
        if solver is not None:
            found = solver.getModelStatus()
            if found == status.kInfeasible:
                return "none", None  # no real solution, so no table
            if found == status.kOptimal:
                least = solver.getObjectiveValue()
                cells = self._rounded(solver, weights, least)
                # A relaxation's answer may lie between tables (two cells at a half each). The
                # least value is often reached by a table at a corner of the relaxation nearby,
                # and the relaxation finds one when the objective leans a little towards it.
                for lean in self._leans() if cells is None else ():
                    nudged = self._run("relaxed", [*map(sum, zip(weights, lean, strict=True))])
                    if nudged is not None and nudged.getModelStatus() == status.kOptimal:
                        cells = self._rounded(nudged, weights, least)
                    if cells is not None:
                        break
                if cells is not None:
                    return "table", cells
        return self._branch(weights)

    def _rounded(self, solver: Any, weights: List[float], least: float) -> Optional[List[int]]:
        """The solver's answer rounded, when that is a table at the least value of *weights*: it
        holds every fact in whole numbers, and its objective is within half a unit of *least*, the
        relaxation's least value (an objective of a table is a whole number, never below it)."""
        numpy = _numpy()
        cells = numpy.rint(numpy.asarray(solver.getSolution().col_value, dtype=float))
        if float(numpy.dot(weights, cells)) - least <= 0.5 and self._holds(cells):
            return [int(each) for each in cells.tolist()]
        return None

    def _leans(self) -> List[List[float]]:
        """Small changes to an objective, to choose among the relaxation's answers near its least
        value: one rising with a cell's place, one falling, and one the same for every cell, each
        way. Whatever answer they give is checked against the objective unchanged."""
        size = self._size
        rising = [(at + 1) / (4.0 * size * size) for at in range(size)]
        even = [1.0 / (4.0 * size)] * size
        return [rising, [-each for each in rising], even, [-each for each in even]]

    def _branch(self, weights: List[float]) -> Tuple[str, Optional[List[int]]]:
        status = _highspy().HighsModelStatus
        solver = self._run("integer", weights)
        if solver is None:
            raise SolverFailure("the integer program ended with an error")
        found = solver.getModelStatus()
        if found == status.kOptimal:
            cells = [int(round(each)) for each in solver.getSolution().col_value]
            # The answer is used as a table only when it holds every fact, as a relaxation's is.
            if not self._holds(_numpy().asarray(cells, dtype=float)):
                raise SolverFailure("the integer program's answer breaks a fact of the model")
            return "table", cells
        if found == status.kInfeasible:
            return "none", None
        # Every cell is at least zero, so an objective that weighs no cell below zero has a least
        # value: an answer that it has none contradicts itself, and the program fails.
        bounded = all(each >= 0 for each in weights)
        if found == status.kUnbounded:
            if bounded:
                raise SolverFailure("the integer program read as unbounded where it cannot be")
            return "unbounded", None
        if found == status.kUnboundedOrInfeasible:
            # Presolve can stop here without saying which; a table at no objective tells.
            if not any(weights):
                return "none", None
            told, _ = self._branch([0.0] * self._size)
            if told != "table":
                return "none", None
            if bounded:
                raise SolverFailure("the integer program read as unbounded where it cannot be")
            return "unbounded", None
        # A limit or a numerical failure is not "no table": the release cannot read the model,
        # and the caller withholds the table whole.
        raise SolverFailure(f"the integer program ended with status {int(found)}")


#: Each thread's HiGHS instances (one for relaxations, one for integer programs) and the program
#: each holds. HiGHS runs on one thread: these programs are small, and a pool of threads costs
#: more than it gives on them (and would take every core of a shared machine).
_HERE = threading.local()


def _solver_here(kind: str) -> Any:
    solvers = getattr(_HERE, "solvers", None)
    if solvers is None:
        solvers = _HERE.solvers = {}
        _HERE.loaded = {}
    solver = solvers.get(kind)
    if solver is None:
        solver = _highspy().Highs()
        for option, setting in (
            ("output_flag", False),
            ("threads", 1),
            # A relaxation goes straight to the simplex method: presolve costs more than it saves
            # on these programs (a third of the time on a model of 500 cells). Branch and bound
            # keeps it.
            ("presolve", "off" if kind == "relaxed" else "on"),
            ("mip_rel_gap", 0.0),
            ("mip_max_nodes", MOST_NODES),
        ):
            solver.setOptionValue(option, setting)
        solvers[kind] = solver
    return solver


#: Programs already written, by model: an audit meets one model in many questions. At most
#: :data:`_PROGRAMS_CELLS` cells in all, and :data:`_ANSWERS` answers kept for each.
_PROGRAMS: "OrderedDict[bytes, _Program]" = OrderedDict()
_PROGRAMS_CELLS = 40_000
_ANSWERS = 256


def _program(model: Model) -> _Program:
    global _PROGRAMS_HELD
    key = model.digest
    found = _PROGRAMS.get(key)
    if found is None:
        found = _PROGRAMS[key] = _Program(model)
        _PROGRAMS_HELD += model.size
        while _PROGRAMS_HELD > _PROGRAMS_CELLS and len(_PROGRAMS) > 1:
            _PROGRAMS_HELD -= _PROGRAMS.popitem(last=False)[1]._size
    else:
        _PROGRAMS.move_to_end(key)
    return found


_PROGRAMS_HELD = 0


class _Solver:
    """Tables of one model, each the one at the least or the largest value of a count."""

    def __init__(self, model: Model, left: Optional[Budget] = None) -> None:
        self._model = model
        self._size = model.size
        self._left = left
        self._weight = model.weight
        self.solves = 0
        self.unbounded = False
        self._program: Optional[_Program] = None

    def table(
        self, objective: Optional[Sum] = None, largest: bool = False
    ) -> Optional[Tuple[int, ...]]:
        """A table of the model, one at the least (or *largest*) *objective*; ``None``: none.

        A count with no upper bound has no largest value: no table is returned, and
        :attr:`unbounded` says so.
        """
        if self._left is not None:
            if self._left[0] < self._weight:
                raise Exhausted("the audit needs more integer programs than the release has left")
            self._left[0] -= self._weight
        self.solves += self._weight
        if self._program is None:
            self._program = _program(self._model)
        told, found = self._program.answer(objective, largest)
        self.unbounded = told == "unbounded"
        return found


#: Audits already made, by a digest of their whole input: an audit is a function of its input
#: alone, so a profile that meets one model twice reads it once. Each entry keeps the solves it
#: took, so the budget of a release never depends on what was asked before it. An entry holds a
#: digest and the answer, never the models, so the memory it takes does not grow with them.
_MEMO: "OrderedDict[bytes, Tuple[Optional[Tuple[int, ...]], int]]" = OrderedDict()
_MEMO_SIZE = 20000


def _key(kind: str, state: Sequence[Model], sums: Sequence[Sum], *more: object) -> bytes:
    """A BLAKE2b digest of an audit's input: its kind, its models, its sums and the rest (whole
    numbers, a rule and flags, written as Python writes them)."""
    found = hashlib.blake2b(kind.encode("ascii") + b"\n", digest_size=16)
    for model in state:
        found.update(model.digest)
    found.update(b"\n")
    for each in sums:
        found.update(each.key + b"\n")
    found.update(repr(more).encode("utf-8"))
    return found.digest()


def _recalled(key: bytes, allowance: Optional[int]) -> bool:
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


def _remember(key: bytes, found: Optional[Tuple[int, ...]], solves: int) -> None:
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


#: The tables an audit has found so far, each once (a dict keeps them in the order found).
Witnesses = Dict[Tuple[int, ...], None]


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
    key = _key("pins", state, targets, sorted(exempt), rule)
    if _recalled(key, allowance):
        return _MEMO[key]
    left = _left(allowance)
    solvers = [_Solver(model, left) for model in state]
    seen: Witnesses = {}
    held: List[_Solver] = []
    for solver in solvers:
        first = solver.table()
        if first is not None:
            seen[first] = None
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


def _moves(solver: _Solver, target: Sum, value: int, seen: Witnesses) -> bool:
    """Whether a table of the solver's model gives *target* a value other than *value*."""
    for largest in (True, False):
        other = solver.table(target, largest=largest)
        if other is None:
            if solver.unbounded:  # no largest value: the target takes many
                return True
            return False  # no answer: read as pinned, the safe side

        seen[other] = None
        if target.of(other) != value:
            return True
    return False


def _bounds(
    state: State, shown: Sum, allowance: Optional[int] = None
) -> Tuple[Optional[Tuple[int, int]], int]:
    """The least and the largest value of *shown* over *state*, and the solves that took.

    ``None`` when no model holds a table, or when a model gives *shown* no largest value.
    """
    key = _key("bounds", state, (shown,))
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
    key = _key("small", state, targets, watch, rule, empty)
    protected = _protected_range(rule)
    clear = rule.minimum_cell if protected is None else protected[1] + 1
    if not _recalled(key, allowance):
        left = _left(allowance)
        solvers = [_Solver(model, left) for model in state]
        seen: Witnesses = {}
        held: List[_Solver] = []
        for solver in solvers:
            first = solver.table()
            if first is not None:
                seen[first] = None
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
                seen[top] = None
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
    key = _key("feasible", (model,), ())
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
    whole = _Solver(model)
    for target in dict.fromkeys(targets):
        piece = model.holding(Fact(target, *protected))
        allowance = _allowance(spent)
        # A target with no cell is no row of the piece's program, so only the piece tells
        held = _reaches(whole, target, *protected) if target.cells or target.less else None
        if held is None:
            held, solves = _feasible(piece, allowance)
        elif allowance is not None and allowance < piece.weight:
            raise Exhausted("the audit needs more integer programs than the release has left")
        else:
            solves = piece.weight  # what asking the piece itself costs, as the answer is its own
        _charge(spent, solves)
        if held:
            pieces.append(piece)
    return tuple(pieces)


def _reaches(whole: _Solver, target: Sum, low: int, high: int) -> Optional[bool]:
    """Whether a table of the solver's model gives *target* a value from *low* to *high*, read from
    the model itself: ``None`` when that does not tell.

    A table found is a witness; the least and the largest value of the target bound every other.
    Only a range strictly between them, which a gap in the target's values might skip, is left to
    the model that holds the range.
    """
    try:
        first = whole.table()
        if first is None:
            return False  # no table at all
        if low <= target.of(first) <= high:
            return True
        least = whole.table(target)
        if least is None:
            return None
        if target.of(least) > high:
            return False
        if target.of(least) >= low:
            return True
        top = whole.table(target, largest=True)
        if top is None:
            return None
        if target.of(top) < low:
            return False
        return True if target.of(top) <= high else None
    except SolverFailure:
        return None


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
