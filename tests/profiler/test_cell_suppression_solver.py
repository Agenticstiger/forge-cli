# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The integer programs of the cell-level audit, as the audit solves them.

The audit asks HiGHS (``highspy``) for a table of a model at the least or largest value of a count,
first through the model's linear relaxation and then by branch and bound
(``fluid_build.profiler.cell_suppression._Program``). These tests hold that route to the integer
program's own answers: against branch and bound alone, against ``scipy.optimize.milp`` (an
independent route to HiGHS), and, for whole releases, against the audit run with a solver that
calls ``milp`` for every program, as the audit did before. A release's decisions read only which
tables a model holds and the least and largest values of its counts, so the routes must decide
alike wherever a release stays inside its budget.
"""

from __future__ import annotations

import itertools
import random
from collections import OrderedDict
from dataclasses import replace
from typing import Any, List, Optional, Sequence, Tuple

import pytest

from fluid_build.profiler import cell_suppression, disclosure
from tests.profiler._audits import square

pytestmark = pytest.mark.unit

pytest.importorskip("highspy")
scipy_optimize = pytest.importorskip("scipy.optimize")
scipy_sparse = pytest.importorskip("scipy.sparse")
np = pytest.importorskip("numpy")

Fact, Sum, Model = cell_suppression.Fact, cell_suppression.Sum, cell_suppression.Model
EXACT = replace(disclosure.ACRO_DEFAULT, name="exact", rounding_base=1)


def _fresh_programs(monkeypatch: Any) -> None:
    """Start with no program loaded, as a fresh process does."""
    monkeypatch.setattr(cell_suppression, "_PROGRAMS", OrderedDict())
    monkeypatch.setattr(cell_suppression, "_PROGRAMS_HELD", 0)


class _MilpSolver:
    """A solver that answers each program with ``scipy.optimize.milp``, a fresh HiGHS each time:
    the audit's solver before it loaded each model once (kept here as the reference)."""

    def __init__(self, model: Model, left: Optional[List[int]] = None) -> None:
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
        matrix = scipy_sparse.coo_array(
            (entries, (row_at, column_at)), shape=(len(rows), model.size)
        ).tocsr()
        self._constraints = [scipy_optimize.LinearConstraint(matrix, low, high)] if rows else []
        self._bounds = scipy_optimize.Bounds(np.zeros(model.size), np.full(model.size, np.inf))
        self._size = model.size
        self._left = left
        self._weight = model.weight
        self.solves = 0
        self.unbounded = False

    def table(
        self, objective: Optional[Sum] = None, largest: bool = False
    ) -> Optional[Tuple[int, ...]]:
        weights = _weights(self._size, objective, largest)
        if self._left is not None:
            if self._left[0] < self._weight:
                raise cell_suppression.Exhausted("the release has no programs left")
            self._left[0] -= self._weight
        self.solves += self._weight
        status, cells = _milp(self._size, self._constraints, self._bounds, weights)
        self.unbounded = status == "unbounded"
        return None if cells is None else tuple(cells)


def _weights(size: int, objective: Optional[Sum], largest: bool) -> List[float]:
    weights = [0.0] * size
    if objective is not None:
        sign = -1.0 if largest else 1.0
        for cell in objective.cells:
            weights[cell] += sign
        for cell in objective.less:
            weights[cell] -= sign
    return weights


def _milp(
    size: int, constraints: Any, bounds: Any, weights: Sequence[float], presolve: bool = True
) -> Tuple[str, Any]:
    """``milp``'s answer as the audit reads one: a status scipy reports as 4 ("unbounded or
    infeasible") is told apart by a program with no objective.

    An answer of no table is asked again without presolve: the HiGHS that SciPy 1.15 ships (the
    last SciPy for Python 3.10) reads some programs that hold a table as holding none when it
    presolves them, and a table found the second time settles it."""
    result = scipy_optimize.milp(
        np.array(weights),
        integrality=np.ones(size),
        bounds=bounds,
        constraints=constraints,
        options={"mip_rel_gap": 0.0, "presolve": presolve},
    )
    if result.status == 0:
        return "table", [int(round(value)) for value in result.x]
    if result.status == 2:
        if presolve:
            return _milp(size, constraints, bounds, weights, presolve=False)
        return "none", None
    if result.status == 3:
        return "unbounded", None
    assert result.status == 4, result.message
    told, _ = _milp(size, constraints, bounds, [0.0] * size)
    return ("unbounded" if told == "table" else "none"), None


def _random_model(chooser: random.Random) -> Model:
    """A model of up to 7 cells and up to 6 facts over sums of up to 3 cells, some open above."""
    size = chooser.randint(1, 7)
    facts = []
    for _ in range(chooser.randint(0, 6)):
        cells = tuple(chooser.randrange(size) for _ in range(chooser.randint(1, 3)))
        less = tuple(chooser.randrange(size) for _ in range(chooser.randint(0, 1)))
        low = chooser.randint(-2, 6)
        high = None if chooser.random() < 0.3 else low + chooser.randint(0, 4)
        facts.append(Fact(Sum(cells, less), low, high))
    return Model(size, tuple(facts))


def _objectives(model: Model) -> List[Tuple[Optional[Sum], bool]]:
    found: List[Tuple[Optional[Sum], bool]] = [(None, False)]
    for at in range(model.size):
        for largest in (False, True):
            found.append((Sum((at,)), largest))
    if model.size > 1:
        found.append((Sum((0, model.size - 1)), True))
        found.append((Sum((0,), (model.size - 1,)), False))
    return found


def _answer(model: Model, objective: Optional[Sum], largest: bool) -> Tuple[str, Optional[int]]:
    """The audit's answer: whether a table exists, has no bound, or the objective's value at it."""
    solver = cell_suppression._Solver(model)
    cells = solver.table(objective, largest)
    if cells is None:
        return ("unbounded" if solver.unbounded else "none"), None
    _assert_a_table(model, cells)
    return "table", 0 if objective is None else objective.of(cells)


def _assert_a_table(model: Model, cells: Sequence[int]) -> None:
    assert all(cell >= 0 for cell in cells)
    for fact in model.facts:
        if fact.sum.cells or fact.sum.less:
            value = fact.sum.of(cells)
            assert fact.low <= value and (fact.high is None or value <= fact.high), (fact, cells)


def test_a_count_with_no_upper_bound_has_no_largest_value():
    # HiGHS may say only "unbounded or infeasible" after presolve: a model that holds a table and
    # leaves a count open above is read as having no largest value, never as a failed program
    model = Model(2, (Fact(Sum((0, 1)), 1, None),))
    solver = cell_suppression._Solver(model)
    assert solver.table() is not None
    assert solver.table(Sum((0,)), largest=True) is None
    assert solver.unbounded
    assert solver.table(Sum((0,))) == (0, 1)
    assert not solver.unbounded


def test_a_model_that_holds_no_table_has_none_and_no_largest_value_either():
    model = Model(1, (Fact(Sum((0,)), 5, 5), Fact(Sum((0,)), 6, 6)))
    solver = cell_suppression._Solver(model)
    for objective, largest in ((None, False), (Sum((0,)), True), (Sum((0,)), False)):
        assert solver.table(objective, largest) is None
        assert not solver.unbounded


class _Undecided:
    """A HiGHS answer that says only "unbounded or infeasible", as its presolve may."""

    def getModelStatus(self) -> Any:  # noqa: N802 (highspy's name)
        return cell_suppression._highspy().HighsModelStatus.kUnboundedOrInfeasible


def _answering_with_an_objective(answer: Any) -> Any:
    """A ``_Program._run`` that answers each program that has an objective with ``answer()``,
    and solves a program with no objective as it is."""
    run = cell_suppression._Program._run

    def answered(program: Any, kind: str, weights: List[float]) -> Any:
        return answer() if any(weights) else run(program, kind, weights)

    return answered


def _undecided_with_an_objective(monkeypatch: Any) -> None:
    """HiGHS answers each program that has an objective with "unbounded or infeasible"."""
    monkeypatch.setattr(cell_suppression._Program, "_run", _answering_with_an_objective(_Undecided))


def test_an_undecided_program_whose_model_holds_a_table_is_unbounded(monkeypatch):
    # "unbounded or infeasible" from a model that holds a table can only be unbounded: the count
    # has no largest value and takes many, as when HiGHS says unbounded outright
    _fresh_programs(monkeypatch)
    _undecided_with_an_objective(monkeypatch)
    model = Model(2, (Fact(Sum((0, 1)), 1, None),))
    solver = cell_suppression._Solver(model)
    assert solver.table(Sum((0,)), largest=True) is None
    assert solver.unbounded
    assert cell_suppression._moves(solver, Sum((0,)), 0, {})


def test_an_undecided_program_whose_model_holds_no_table_is_read_on_the_safe_side(monkeypatch):
    # "unbounded or infeasible" from a model that holds no table is no table: the count is read
    # as pinned, so the release withholds it
    _fresh_programs(monkeypatch)
    _undecided_with_an_objective(monkeypatch)
    model = Model(1, (Fact(Sum((0,)), 5, 5), Fact(Sum((0,)), 6, 6)))
    solver = cell_suppression._Solver(model)
    assert solver.table(Sum((0,)), largest=True) is None
    assert not solver.unbounded
    assert not cell_suppression._moves(solver, Sum((0,)), 5, {})


class _Unbounded:
    """A HiGHS answer that says "unbounded"."""

    def getModelStatus(self) -> Any:  # noqa: N802 (highspy's name)
        return cell_suppression._highspy().HighsModelStatus.kUnbounded


def _assert_the_program_fails(monkeypatch, run: Any) -> None:
    """With ``_Program._run`` replaced by ``run``, the least count of a one-fact model fails the
    program: the release withholds the table whole rather than read the answer."""
    _fresh_programs(monkeypatch)
    monkeypatch.setattr(cell_suppression._Program, "_run", run)
    solver = cell_suppression._Solver(Model(2, (Fact(Sum((0, 1)), 1, None),)))
    with pytest.raises(cell_suppression.SolverFailure):
        solver.table(Sum((0,)))


@pytest.mark.parametrize("answer", [_Unbounded, _Undecided])
def test_a_least_count_read_as_unbounded_fails_the_program(monkeypatch, answer):
    # every cell is at least zero, so a count has a least value: HiGHS saying it has none (outright,
    # or "unbounded or infeasible" of a model that holds a table) contradicts itself, and the
    # program fails, so the release withholds the table whole rather than skip the model
    _assert_the_program_fails(monkeypatch, _answering_with_an_objective(answer))


class _BreaksAFact:
    """An integer program's answer that reads as optimal but whose cells break a fact."""

    class _Solution:
        col_value = [0.0, 0.0]

    def getModelStatus(self) -> Any:  # noqa: N802 (highspy's name)
        return cell_suppression._highspy().HighsModelStatus.kOptimal

    def getSolution(self) -> Any:  # noqa: N802 (highspy's name)
        return self._Solution()


def test_an_integer_answer_that_breaks_a_fact_is_not_read_as_a_table(monkeypatch):
    # the answer is checked against every fact before it is used as a table, as a relaxation's
    # rounded answer is; one that breaks a fact fails the program, so the release withholds the
    # table whole rather than read the answer as a witness

    def run(program: Any, kind: str, weights: List[float]) -> Any:
        return None if kind == "relaxed" else _BreaksAFact()

    _assert_the_program_fails(monkeypatch, run)


def test_a_program_with_no_objective_that_says_unbounded_or_infeasible_holds_no_table(
    monkeypatch,
):
    # with no objective a program cannot be unbounded, so that answer can only mean no table
    _fresh_programs(monkeypatch)
    monkeypatch.setattr(cell_suppression._Program, "_run", lambda *_: _Undecided())
    solver = cell_suppression._Solver(Model(2, (Fact(Sum((0, 1)), 1, None),)))
    assert solver.table() is None
    assert not solver.unbounded


def test_a_relaxation_with_a_fractional_answer_is_settled_by_branch_and_bound():
    # every two of three cells add up to one: the relaxation's answer is a half in each cell, and
    # no table holds the model; the rounded relaxation is no table, so branch and bound decides
    model = Model(
        3,
        (Fact(Sum((0, 1)), 1, 1), Fact(Sum((1, 2)), 1, 1), Fact(Sum((0, 2)), 1, 1)),
    )
    assert _answer(model, None, False) == ("none", None)
    assert _answer(model, Sum((0,)), True) == ("none", None)
    # and with the odd cycle open above, the least of the three cells is two, not one and a half
    open_above = Model(
        3,
        (Fact(Sum((0, 1)), 1, None), Fact(Sum((1, 2)), 1, None), Fact(Sum((0, 2)), 1, None)),
    )
    assert _answer(open_above, Sum((0, 1, 2)), False) == ("table", 2)


def test_a_relaxation_between_tables_is_settled_by_leaning_the_objective(monkeypatch):
    # the relaxation's least value of the last cell is reached between tables, so its answer
    # rounds to no table at that value; a little lean picks a corner that is one, and branch and
    # bound is not needed
    model = Model(
        4,
        (
            Fact(Sum((1, 2, 3)), 0, 1),
            Fact(Sum((0, 3), (2,)), 2, 3),
            Fact(Sum((0, 1, 2), (3,)), 4, 4),
        ),
    )
    objective = Sum((3,))
    reference = _MilpSolver(model).table(objective)
    assert reference is not None
    branched: List[int] = []
    branch = cell_suppression._Program._branch

    def counted(self: Any, weights: List[float]) -> Any:
        branched.append(1)
        return branch(self, weights)

    monkeypatch.setattr(cell_suppression._Program, "_branch", counted)
    _fresh_programs(monkeypatch)
    cells = cell_suppression._Solver(model).table(objective)
    assert cells is not None and not branched
    _assert_a_table(model, cells)
    assert objective.of(cells) == objective.of(reference)
    # without the lean, the relaxation's own answer is no table at the least value
    monkeypatch.setattr(cell_suppression._Program, "_leans", lambda self: [])
    _fresh_programs(monkeypatch)
    assert cell_suppression._Solver(model).table(objective) is not None and branched


@pytest.mark.parametrize("zeros_disclosive", [True, False])
def test_failing_tables_are_read_from_the_model_as_from_each_piece(zeros_disclosive):
    # each target's piece (the model with that target protected) holds a table exactly when the
    # model reaches the protected range, gaps between its values included
    chooser = random.Random(20261206)
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=zeros_disclosive)
    low, high = cell_suppression.protected_range(rule)  # type: ignore[misc]
    for _ in range(200):
        model = _random_model(chooser)
        targets = [Sum((at,)) for at in range(model.size)]
        # multiples of two and of three: with zeros not protected (1 and 2), the multiples of
        # three skip the range, which only the piece itself can tell
        targets += [Sum((0, 0)), Sum((0, 0, 0))]
        targets.append(Sum(()))  # no cell: no row of the piece's program
        found = cell_suppression.fails(model, targets, rule)
        assert found is not None
        expected = []
        for target in dict.fromkeys(targets):
            piece = model.holding(Fact(target, low, high))
            if _MilpSolver(piece).table() is not None:
                expected.append(piece)
        assert list(found) == expected, model


def test_a_program_a_presolve_reads_as_empty_holds_the_table_both_solvers_find():
    # a table of this piece is (1, 2, 1, 7, 1); the HiGHS of SciPy 1.15, presolving, reads the
    # piece as holding none, and the reference asks again without presolve
    model = Model(
        5,
        (
            Fact(Sum((4, 4), (4,)), 1, 5),
            Fact(Sum((0, 2), (4,)), 1, 4),
            Fact(Sum((4, 3), (0,)), -2, None),
            Fact(Sum((0, 3), (1,)), 5, 7),
        ),
    )
    piece = model.holding(Fact(Sum((0,)), 1, 2))
    _assert_a_table(piece, (1, 2, 1, 7, 1))
    reference = _MilpSolver(piece).table()
    assert reference is not None
    _assert_a_table(piece, reference)
    cells = cell_suppression._Solver(piece).table()
    assert cells is not None
    _assert_a_table(piece, cells)
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=False)
    assert cell_suppression.fails(model, [Sum((0,))], rule) == (piece,)


def test_the_audit_s_programs_answer_as_branch_and_bound_and_milp_do():
    chooser = random.Random(20261205)
    seen = set()
    for _ in range(250):
        model = _random_model(chooser)
        program = cell_suppression._Program(model)
        reference = _MilpSolver(model)
        for objective, largest in _objectives(model):
            weights = _weights(model.size, objective, largest)
            told = _answer(model, objective, largest)
            seen.add(told[0])
            kind, cells = program._branch(list(weights))
            alone = (
                kind,
                None if cells is None else (0 if objective is None else objective.of(cells)),
            )
            assert told == alone, (model, objective, largest)
            kind, cells = _milp(model.size, reference._constraints, reference._bounds, weights)
            through_milp = (
                kind,
                None if cells is None else (0 if objective is None else objective.of(cells)),
            )
            assert told == through_milp, (model, objective, largest)
    assert seen == {"table", "none", "unbounded"}


def test_a_table_found_does_not_depend_on_what_was_asked_before(monkeypatch):
    model = Model(4, (Fact(Sum((0, 1)), 3, 3), Fact(Sum((2, 3)), 3, 3), Fact(Sum((0, 2)), 2, 4)))
    questions = _objectives(model)
    _fresh_programs(monkeypatch)
    first = [cell_suppression._Solver(model).table(*each) for each in questions]
    _fresh_programs(monkeypatch)  # the answers kept for the model go, so each is solved again
    solver = cell_suppression._Solver(model)
    again = [solver.table(*each) for each in reversed(questions)]
    assert first == list(reversed(again))


def test_an_audit_is_remembered_by_a_digest_of_its_input_not_its_models():
    # the memory an entry takes does not grow with the model it read
    cell_suppression._MEMO.clear()
    model = Model(6, tuple(Fact(Sum((at, at + 1)), 2, 9) for at in range(5)))
    cell_suppression.pinned(model, [Sum((at,)) for at in range(6)], EXACT)
    assert cell_suppression._MEMO
    assert all(isinstance(key, bytes) and len(key) == 16 for key in cell_suppression._MEMO)


def test_models_equal_in_size_facts_and_weight_are_one_model_however_built():
    facts = (Fact(Sum((0, 1)), 2, 2), Fact(Sum((1,)), 0, None), Fact(Sum((0,), (1,)), -1, 1))
    built = Model(2, facts[:1]).holding(*facts[1:])
    assert built == Model(2, facts) and hash(built) == hash(Model(2, facts))
    assert built != Model(2, facts, weight=2)
    assert built != Model(2, facts[:2])
    assert built != Model(3, facts)


def _decisions(cells: Sequence[int], rule: disclosure.DisclosureRule) -> Tuple[Any, ...]:
    """Every audit a release of *cells* runs, and what each decides."""
    model, items, targets = square(cells)
    failing = cell_suppression.fails(model, targets, rule)
    exempt = cell_suppression.pinned(model, targets, rule)
    known = cell_suppression.pinned(failing, targets, rule) if failing else frozenset()
    watch = cell_suppression.watched(model, targets, frozenset(), rule)
    released = (
        cell_suppression.release(failing, items, targets, exempt or frozenset(), rule)
        if failing
        else None
    )
    told = cell_suppression.release(
        model, items, targets, frozenset(), rule, told=model, watch=watch
    )
    return failing, exempt, known, watch, released, told


@pytest.mark.parametrize(
    "rule",
    [
        replace(EXACT, name="threshold", minimum_cell=3, zeros_disclosive=False),
        replace(EXACT, name="zeros", minimum_cell=2, zeros_disclosive=True),
        replace(disclosure.ACRO_DEFAULT, name="rounded", minimum_cell=3, rounding_base=2),
    ],
    ids=["threshold", "zeros", "rounded"],
)
def test_a_release_decides_as_it_did_when_each_program_was_solved_by_milp(monkeypatch, rule):
    # every 2 by 2 table of cells up to 3: the same models, audited by the route the audit takes
    # and by milp for every program, decide every count alike
    tables = list(itertools.product(range(4), repeat=4))
    cell_suppression._MEMO.clear()
    now = [_decisions(cells, rule) for cells in tables]
    cell_suppression._MEMO.clear()
    monkeypatch.setattr(cell_suppression, "_Solver", _MilpSolver)
    before = [_decisions(cells, rule) for cells in tables]
    cell_suppression._MEMO.clear()
    assert now == before
