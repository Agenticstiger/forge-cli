# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Audits of the privacy a release states.

A release states its loss as zero-concentrated differential privacy ``rho`` (Bun and Steinke,
2016), spends it on discrete Gaussian noise (Canonne, Kamath and Steinke, "The discrete Gaussian
for differential privacy", NeurIPS 2020) and reports an epsilon at delta 1e-6 by
:func:`~fluid_build.profiler.dp.release.epsilon_at_delta`. The tests here check that claim three
ways, from the strongest evidence to the broadest:

1. **Exact.** The noise has a closed-form pmf, so its privacy loss is computed by summing the pmf,
   with no sampling: the Renyi divergence of the noise against the same noise shifted by a
   neighbour's change is at most ``alpha * rho`` (the definition of ``rho``-zCDP), and the
   hockey-stick divergence at the stated epsilon is at most delta. Each count table of a drawn
   release is checked at its own scale against the worst change one unit can make to it, and the
   parts of a release are added up, as zCDP composes, against the rho its epsilon is stated for.
2. **Against an accountant.** Reference values from dp-accounting 0.7.0 (Apache-2.0,
   https://github.com/google/differential-privacy/tree/main/python/dp_accounting) are pinned
   below: the epsilon of its Renyi accountant for ``ZCDpEvent(rho)`` and the delta of its privacy
   loss distribution for ``from_discrete_gaussian_mechanism``. The package is not a test
   dependency: it pins ``typing-extensions~=4.9.0``, which the pydantic this package needs does
   not allow, so the values were computed once in a separate environment, by the calls named
   beside each table.
3. **Sampled neighbour audits**, in the style of DP-Auditorium (Google, Apache-2.0) and StatDP
   (Ding et al., CCS 2018): the mechanism runs on two neighbouring inputs, the frequency of each
   event ``{x >= t}`` and ``{x < t}`` is bounded at a stated confidence, and a breach is declared
   only when ``P(E) > e^epsilon P'(E) + delta`` holds for the bounds. A pass means no breach was
   found, never a proof; that is what (1) is for. Each audit is also run on a deliberately wrong
   mechanism, which must be caught, so the audit is known to have the power to see a real error.
   The confidence bounds are the Chernoff (relative entropy) bounds of a binomial, in the
   standard library.

Every random draw comes from a fixed seed, so every test gives the same answer on every run.
Floats are used only to compute bounds on the exact pmf; nothing here prints a count.
"""

from __future__ import annotations

import hashlib
import importlib
import math
import os
from decimal import Decimal
from fractions import Fraction
from typing import Callable, Dict, Iterable, List, Sequence, Tuple

import pytest

from fluid_build.profiler.dp import bounding, rank_noise, release
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _rank_run as ranked
from tests.profiler.dp import _release_data as data
from tests.profiler.dp import _release_run as run
from tests.profiler.dp.test_discrete_gaussian import _draw

pytestmark = pytest.mark.unit

#: The long audits run only when asked, as CI's privacy audit job does.
FULL = os.environ.get("FLUID_PRIVACY_AUDIT") == "full"
needs_full = pytest.mark.skipif(not FULL, reason="set FLUID_PRIVACY_AUDIT=full to run it")


def _need_backend() -> None:
    """A drawn release is checked by the statistics backend of the [profile] extra.

    The plain install skips without it; a full audit run fails instead, so it cannot pass by
    skipping.
    """
    if FULL:
        importlib.import_module("flux_stats.noise")
    else:
        pytest.importorskip("flux_stats.noise")


F = Fraction

#: The delta the release states its epsilon at.
STATED_DELTA = 1e-6

#: Renyi orders checked. At 1.5 an odd shift makes ``(alpha - 1) * shift`` a fraction, the case
#: where the discrete Gaussian does strictly better than its bound.
ORDERS = (1.5, 2.0, 4.0, 16.0, 64.0)

#: Float rounding allowed on a sum of the exact pmf.
SLACK = 1e-9

SIGMAS = [F(1, 4), F(9, 4), F(4), F(10), F(100)]


# ---- the exact pmf ------------------------------------------------------------------------------


def _log_pmf(sigma2: float, reach: int) -> Dict[int, float]:
    """``log P(x)`` of the discrete Gaussian with parameter *sigma2*, for ``|x| <= reach``.

    The mass beyond ``60 sigma`` is below ``exp(-1800)``, far under a double's resolution.
    """
    reach = max(reach, int(60 * math.sqrt(sigma2)) + 1)
    # math.fsum, not sum: rounded exactly, so the same on every Python CI runs
    log_total = math.log(
        math.fsum(math.exp(-(x * x) / (2 * sigma2)) for x in range(-reach, reach + 1))
    )
    return {x: -(x * x) / (2 * sigma2) - log_total for x in range(-reach, reach + 1)}


def _log_sum_exp(values: Iterable[float]) -> float:
    found = list(values)
    top = max(found)
    return top + math.log(math.fsum(math.exp(each - top) for each in found))


def renyi_divergence(sigma2: float, shift: int, alpha: float) -> float:
    """``D_alpha(N || N + shift)`` for the discrete Gaussian ``N``, summed over its pmf."""
    reach = int(60 * math.sqrt(sigma2)) + int(2 * alpha * abs(shift)) + 10
    log_p = _log_pmf(sigma2, reach + abs(shift))
    # Q(x) = P(x - shift); alpha log P + (1 - alpha) log Q, summed in the log domain
    terms = (alpha * log_p[x] + (1 - alpha) * log_p[x - shift] for x in range(-reach, reach + 1))
    return _log_sum_exp(terms) / (alpha - 1)


def hockey_stick(sigma2: float, shift: int, epsilon: float) -> float:
    """``max over E of P(E) - e^epsilon Q(E)`` for ``P = N`` and ``Q = N + shift``: the least delta."""
    reach = int(60 * math.sqrt(sigma2)) + abs(shift) + 10
    log_p = _log_pmf(sigma2, reach + abs(shift))
    return math.fsum(
        max(0.0, math.exp(log_p[x]) - math.exp(epsilon + log_p[x - shift]))
        for x in range(-reach, reach + 1)
    )


@pytest.mark.parametrize("sigma2", SIGMAS, ids=str)
@pytest.mark.parametrize("shift", [1, 2, 3])
def test_the_noise_spends_no_more_than_its_rho_at_every_order(sigma2, shift):
    rho = shift * shift / (2 * float(sigma2))
    for alpha in ORDERS:
        divergence = renyi_divergence(float(sigma2), shift, alpha)
        assert divergence <= alpha * rho + SLACK
        # the bound is reached when (alpha - 1) * shift is whole: the check is not slack
        if float((alpha - 1) * shift).is_integer():
            assert divergence >= alpha * rho - SLACK


@pytest.mark.parametrize("sigma2", SIGMAS, ids=str)
def test_the_stated_epsilon_holds_at_the_stated_delta_on_the_exact_pmf(sigma2):
    epsilon = float(release.epsilon_at_delta(F(1) / (2 * sigma2)))
    for shift in (1, -1):
        assert hockey_stick(float(sigma2), shift, epsilon) <= STATED_DELTA
    # a tenth of the stated epsilon does not hold at that delta: the check can fail
    assert hockey_stick(float(sigma2), 1, epsilon / 10) > STATED_DELTA


#: ``(sigma2, epsilon, delta)``: ``dp_accounting.pld.privacy_loss_distribution
#: .from_discrete_gaussian_mechanism(sqrt(sigma2), sensitivity=1).get_delta_for_epsilon(epsilon)``
#: in dp-accounting 0.7.0. The library discretises the loss pessimistically, so each value is an
#: upper bound on the exact one, and close to it.
PLD_DELTAS = (
    (0.25, 1.0, 0.6032048691666063),
    (4.0, 1.0, 0.007248776845952579),
    (2.25, 1.0, 0.032518676725311085),
    (100.0, 0.5, 6.934370347517872e-09),
)


@pytest.mark.parametrize("sigma2, epsilon, pinned", PLD_DELTAS)
def test_the_exact_hockey_stick_agrees_with_a_privacy_loss_accountant(sigma2, epsilon, pinned):
    exact = hockey_stick(sigma2, 1, epsilon)
    assert exact <= pinned * (1 + 1e-6)
    assert exact >= pinned * 0.99


#: ``(rho, epsilon)``: ``RdpAccountant()`` composed with ``ZCDpEvent(rho)``, then
#: ``get_epsilon(target_delta=1e-6)``, in dp-accounting 0.7.0. Its conversion is tighter than Bun
#: and Steinke's, so the epsilon a release states is never below it.
RDP_EPSILONS = (
    ("0.01", 0.6216971849738024),
    ("0.05", 1.4716562679107283),
    ("0.1", 2.143043523753668),
    ("0.25", 3.5423612316217303),
    ("0.5", 5.2215396311544175),
    ("1", 7.766237903487095),
)


@pytest.mark.parametrize("rho, pinned", RDP_EPSILONS)
def test_the_stated_epsilon_is_an_upper_bound_a_renyi_accountant_confirms(rho, pinned):
    stated = release.epsilon_at_delta(F(rho))
    assert stated >= Decimal(repr(pinned))
    # and not loose by much, which would point at a wrong conversion
    assert float(stated) <= 1.25 * pinned


# ---- a drawn release: each table at its own scale, and the parts added up ------------------------


def worst_changes(plan: release.ReleasePlan) -> List[Tuple[int, ...]]:
    """Changes to a count table's cells that one unit can make, the largest first.

    A unit keeps at most ``c`` rows, at most ``k`` of them in one cell: ``c // k`` cells move by
    ``k`` and one by ``c % k``. A swap of one row moves two cells by one, the floor of two. A
    change spread one row to a cell is the case where each cell moves least.
    """
    # a plan with a reach (a table a unit reaches through others) has its own changes
    assert plan.reach is None
    unit = plan.unit
    if unit.mode == bounding.ROWS:
        return [(1,)]
    q, r = divmod(unit.max_rows_per_unit, unit.max_rows_per_cell)
    found: List[Tuple[int, ...]] = []
    for change in (
        tuple([unit.max_rows_per_cell] * q + ([r] if r else [])),
        (1, 1),
        (1,) * unit.max_rows_per_unit,
    ):
        assert sum(each * each for each in change) <= plan.sensitivity
        if change not in found:
            found.append(change)
    return found


PLANS: Dict[str, Callable[[], release.ReleasePlan]] = {
    "keyed-c3": lambda: run.keyed_plan(rho="1", c=3),
    "keyed-c5-k2": lambda: run.keyed_plan(rho="0.25", c=5, k=2),
    "keyed-c1": lambda: run.keyed_plan(rho="1", c=1),
    "related-c2": lambda: run.related_plan(rho="0.5", c=2),
    "rows": lambda: run.rows_plan(rho="0.25"),
}


@pytest.mark.parametrize("name", list(PLANS))
def test_every_count_table_spends_no_more_than_its_share_on_the_worst_unit(name):
    _need_backend()
    plan = PLANS[name]()
    drawn = run.draw(plan, data.orders())
    assert drawn.count_tables
    for table in drawn.count_tables:
        sigma2 = float(F(table.scale_units, 10**rank_noise.SCALE_PLACES) ** 2)
        share = float(F(table.share))
        for change in worst_changes(plan):
            for alpha in ORDERS:
                # independent noise in each cell: the divergences of the cells add up
                spent = math.fsum(renyi_divergence(sigma2, each, alpha) for each in change)
                assert spent <= alpha * share + SLACK, (table.label, change, alpha)


def _counts() -> Tuple[release.ReleasePlan, release.Release]:
    plan = run.keyed_plan(rho="1")
    return plan, run.draw(plan, data.orders())


def _counts_and_ranks() -> Tuple[release.ReleasePlan, release.Release]:
    plan = ranked.plan(rho="0.7")
    return plan, ranked.draw(plan, data.orders())


def _no_selection() -> Tuple[release.ReleasePlan, release.Release]:
    plan = ranked.plan(joining=("status",))
    return plan, ranked.draw(plan, data.orders(), cliques=())


@pytest.mark.parametrize("drawn_of", [_counts, _counts_and_ranks, _no_selection])
def test_the_parts_of_a_release_add_up_to_no_more_than_the_rho_its_epsilon_is_stated_for(
    drawn_of,
):
    _need_backend()
    plan, drawn = drawn_of()
    spent = drawn.selection_rho
    for table in drawn.tables:
        if table.kind == release.RANK:
            charge = rank_noise.spent_rho(F(table.delta), table.scale_units)
        else:
            charge = F(plan.sensitivity) / (2 * F(table.scale_units, 10**6) ** 2)
        # each part's charge, from its own scale and sensitivity, is within its stated share
        assert charge <= F(table.share), table.label
        spent += charge
    # zCDP composes by adding: the whole release is within the rho the epsilon is stated for
    assert spent <= plan.rho


# ---- sampled neighbour audits ------------------------------------------------------------------


def _relative_entropy(p: float, q: float) -> float:
    """``KL(Bernoulli(p) || Bernoulli(q))``; infinite where ``q`` cannot give ``p``."""
    if (q <= 0.0 and p > 0) or (q >= 1.0 and p < 1):
        return math.inf
    total = 0.0
    if p > 0:
        total += p * math.log(p / q)
    if p < 1:
        total += (1 - p) * math.log((1 - p) / (1 - q))
    return total


def chernoff_bound(hits: int, n: int, miss: float, *, upper: bool) -> float:
    """A one-sided bound on a binomial's chance from *hits* of *n*, wrong with chance <= *miss*.

    The greatest (or least) ``q`` with ``n * KL(hits / n || q) <= log(1 / miss)``, by bisection:
    the Chernoff bound ``P(X <= hits) <= exp(-n KL(hits / n || q))`` for ``q`` above ``hits / n``,
    and its mirror below.
    """
    observed = hits / n
    budget = math.log(1 / miss) / n
    if upper and observed >= 1.0:
        return 1.0
    if not upper and observed <= 0.0:
        return 0.0
    inner, outer = observed, (1.0 if upper else 0.0)
    for _ in range(200):
        middle = (inner + outer) / 2
        if _relative_entropy(observed, middle) <= budget:
            inner = middle
        else:
            outer = middle
    return outer


def _at_or_above(ordered: Sequence[int], t: int) -> int:
    low, high = 0, len(ordered)
    while low < high:
        middle = (low + high) // 2
        if ordered[middle] < t:
            low = middle + 1
        else:
            high = middle
    return len(ordered) - low


def breaches(
    first: Sequence[int], second: Sequence[int], epsilon: float, delta: float, miss: float
) -> List[Tuple[str, int]]:
    """The events on which the samples show a breach of ``(epsilon, delta)``, either direction.

    The events are ``{x >= t}`` and ``{x < t}`` for every ``t`` from the least sample to the
    greatest. A breach is ``lower(P(E)) > e^epsilon * upper(P'(E)) + delta``; *miss* is the chance
    that any bound of the audit is wrong, split over them all (Bonferroni).
    """
    first, second = sorted(first), sorted(second)
    thresholds = range(min(first[0], second[0]), max(first[-1], second[-1]) + 2)
    each = miss / (8 * len(thresholds))
    found = []
    for t in thresholds:
        for name, a, b in (("first", first, second), ("second", second, first)):
            hits_a, hits_b = _at_or_above(a, t), _at_or_above(b, t)
            for side, x, y in ((">=", hits_a, hits_b), ("<", len(a) - hits_a, len(b) - hits_b)):
                lower = chernoff_bound(x, len(a), each, upper=False)
                upper = chernoff_bound(y, len(b), each, upper=True)
                if lower > math.exp(epsilon) * upper + delta:
                    found.append((f"{name} {side}", t))
    return found


def test_the_chernoff_bounds_contain_the_observed_rate_and_tighten_with_more_draws():
    for hits, n in ((0, 100), (5, 100), (50, 100), (100, 100), (500, 10_000)):
        lower = chernoff_bound(hits, n, 1e-9, upper=False)
        upper = chernoff_bound(hits, n, 1e-9, upper=True)
        assert 0.0 <= lower <= hits / n <= upper <= 1.0
    assert chernoff_bound(50, 10_000, 1e-9, upper=True) < chernoff_bound(5, 1_000, 1e-9, upper=True)
    # no hits in n draws: (1 - q)**n = miss, the Clopper-Pearson bound exactly
    assert chernoff_bound(0, 1_000, 1e-9, upper=True) == pytest.approx(1 - 1e-9 ** (1 / 1_000))


def _epsilon(rho: float, delta: float) -> float:
    """Bun and Steinke's conversion, the one a release states, at another delta."""
    return rho + 2 * math.sqrt(rho * math.log(1 / delta))


#: The chance, over all the bounds of one audit, that an honest mechanism is called a breach.
MISS = 1e-9


def _neighbours(sigma2: Fraction, label: str, n: int) -> Tuple[List[int], List[int]]:
    """*n* draws of the noise on a value of 0 and *n* on its neighbour 1, from two streams."""
    return _draw(sigma2, f"{label}/first", n), [x + 1 for x in _draw(sigma2, f"{label}/second", n)]


def test_the_sampler_shows_no_breach_between_neighbours_and_a_larger_change_does():
    sigma2, delta = F(4), 0.01
    epsilon = _epsilon(1 / (2 * float(sigma2)), delta)  # a change of one
    first, second = _neighbours(sigma2, "audit", 10_000)
    assert breaches(first, second, epsilon, delta, MISS) == []
    # the same draws moved by three: a sensitivity the stated loss does not cover is caught
    assert breaches(first, [x + 2 for x in second], epsilon, delta, MISS)


@pytest.mark.parametrize("sigma2", [F(9, 4), F(4)], ids=str)
@pytest.mark.slow
@needs_full
def test_the_sampler_shows_no_breach_on_many_draws_and_a_narrower_noise_does(sigma2):
    delta = 1e-3
    epsilon = _epsilon(1 / (2 * float(sigma2)), delta)
    assert (
        breaches(*_neighbours(sigma2, f"audit/many/{sigma2}", 200_000), epsilon, delta, MISS) == []
    )
    # noise with a quarter of the stated variance spends four times the stated rho
    narrow = _neighbours(sigma2 / 4, f"audit/narrow/{sigma2}", 200_000)
    assert breaches(*narrow, epsilon, delta, MISS)


def _run_seed(index: int) -> bytes:
    return hashlib.sha256(b"audit release " + index.to_bytes(4, "big")).digest()


def _released_cells(plan: release.ReleasePlan, rows, seeds: Sequence[bytes]) -> List[List[int]]:
    """For each cell of every count table, its noisy value in each release drawn, in memory."""
    backend = FakeBackend()
    encoded = release.encode_rows(plan, run.columns(rows), backend)
    cells: List[List[int]] = []
    for seed in seeds:
        drawn = release.draw(plan, encoded, seed, backend, cliques=run.CLIQUES)
        values = [value for table in drawn.noisy for value in table]
        if not cells:
            cells = [[] for _ in values]
        for place, value in enumerate(values):
            assert value.denominator == 1
            cells[place].append(int(value))
    return cells


@pytest.mark.slow
@needs_full
def test_a_release_shows_no_breach_when_one_row_is_removed_and_a_narrow_sampler_does(
    monkeypatch,
):
    """The whole release path on the data with and without one row, each row its own unit.

    Row units keep every row, so a cell varies only by its noise and the audit can see the noise:
    a unit's seeded choice of rows would spread each cell further than one unit moves it. Each
    cell of a table is post-processing of the table, so it is within the table's share. A sampler
    that draws a hundredth of the variance it is asked for, under the same stated scale, is then
    caught on the same audit.
    """
    _need_backend()
    plan = run.rows_plan(rho="0.25")
    rows = data.orders()
    neighbour = rows[1:]
    shares = {table.share for table in run.draw(plan, rows).count_tables}
    assert len(shares) == 1
    runs, delta = 2_000, 0.01
    epsilon = _epsilon(float(F(shares.pop())), delta)
    with_row = _released_cells(plan, rows, [_run_seed(i) for i in range(runs)])
    without_row = _released_cells(plan, neighbour, [_run_seed(runs + i) for i in range(runs)])
    miss = MISS / len(with_row)
    for cell, (a, b) in enumerate(zip(with_row, without_row, strict=True)):
        assert breaches(a, b, epsilon, delta, miss) == [], cell
    true_sampler = release.sample_discrete_gaussian
    monkeypatch.setattr(
        release,
        "sample_discrete_gaussian",
        lambda sigma2, source: true_sampler(sigma2 / 100, source),
    )
    few = 1_000
    with_row = _released_cells(plan, rows, [_run_seed(2 * runs + i) for i in range(few)])
    without_row = _released_cells(plan, neighbour, [_run_seed(3 * runs + i) for i in range(few)])
    assert any(
        breaches(a, b, epsilon, delta, miss) for a, b in zip(with_row, without_row, strict=True)
    )
