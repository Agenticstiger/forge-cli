# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""AIM's model fit: a fit with a non-finite number is repeated, and nothing else changes.

OpenDP's AIM scores each candidate clique against a model it re-fits after every measurement.
A warm-started fit can come back with finite potentials and non-finite marginals; OpenDP then
stops at its next selection step. The estimator AIM is given repeats such a fit. It reads the
noisy measurements and the public domain only, so the budget and the noise scales are OpenDP's.
"""

from __future__ import annotations

import itertools
import random
from fractions import Fraction
from types import SimpleNamespace
from typing import Any, List

import pytest

from fluid_build.profiler.dp import selection
from tests.profiler.dp._privacy import need

pytestmark = pytest.mark.unit

F = Fraction


def model(potentials: float = 1.0, marginals: float = 1.0) -> Any:
    np = need("numpy")
    return SimpleNamespace(
        potentials={"ab": np.array([potentials, 0.5])},
        marginals={"ab": np.array([marginals, 0.5])},
    )


def scripted(monkeypatch, answers: List[Any]):
    """Replace mbi's mirror descent with one that answers from *answers*, recording its calls."""
    need("mbi")
    calls: List[dict] = []

    def fake(domain, loss_fn, **options):
        calls.append({"domain": domain, "loss_fn": loss_fn, **options})
        return answers[len(calls) - 1]

    monkeypatch.setattr("mbi.estimation.mirror_descent", fake)
    return calls


def test_a_finite_fit_is_returned_as_it_is_after_one_call(monkeypatch):
    fit = model()
    calls = scripted(monkeypatch, [fit])
    estimate = selection._guarded_estimator(need("mbi"))
    assert estimate("domain", ["m"], potentials="warm", iters=7) is fit
    assert calls == [{"domain": "domain", "loss_fn": ["m"], "potentials": "warm", "iters": 7}]


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(dict(marginals=float("nan")), id="nan marginals, finite potentials"),
        pytest.param(dict(potentials=float("inf")), id="infinite potentials"),
        pytest.param(dict(marginals=float("-inf")), id="infinite marginals"),
    ],
)
def test_a_fit_with_a_non_finite_number_is_repeated_without_the_warm_start(monkeypatch, bad):
    again = model(2.0)
    calls = scripted(monkeypatch, [model(**bad), again])
    estimate = selection._guarded_estimator(need("mbi"))
    assert estimate("domain", ["m"], potentials="warm") is again
    assert [c.get("potentials", "none") for c in calls] == ["warm", "none"]
    assert calls[1]["loss_fn"] is calls[0]["loss_fn"]  # the same measurements, nothing new read


def test_a_second_bad_fit_is_repeated_with_the_stable_message_passing(monkeypatch):
    stable = model(3.0)
    calls = scripted(
        monkeypatch, [model(marginals=float("nan")), model(potentials=float("nan")), stable]
    )
    estimate = selection._guarded_estimator(need("mbi"))
    assert estimate("domain", ["m"], potentials="warm") is stable
    assert "marginal_oracle" not in calls[1]
    assert calls[2]["marginal_oracle"] is need("mbi").marginal_oracles.message_passing_stable
    assert "potentials" not in calls[2]


def test_when_no_fit_is_finite_the_last_one_is_returned_as_the_default_would(monkeypatch):
    last = model(marginals=float("nan"))
    scripted(monkeypatch, [model(marginals=float("nan")), model(marginals=float("nan")), last])
    estimate = selection._guarded_estimator(need("mbi"))
    assert estimate("domain", ["m"], potentials="warm") is last


def test_a_marginal_oracle_the_caller_chose_is_kept(monkeypatch):
    calls = scripted(monkeypatch, [model(marginals=float("nan")), model(2.0)])
    estimate = selection._guarded_estimator(need("mbi"))
    estimate("domain", ["m"], potentials="warm", marginal_oracle="theirs")
    assert [c["marginal_oracle"] for c in calls] == ["theirs", "theirs"]


# ---- the guard is post-processing -------------------------------------------------------------


def _tiny():
    rng = random.Random(7)
    columns = ("a", "b", "c")
    levels = {"a": ("x", "y"), "b": ("x", "y"), "c": ("p", "q", "r")}
    rows = []
    for _ in range(400):
        a = rng.choice(levels["a"])
        rows.append((a, a, rng.choice(levels["c"])))
    weights = {pair: 1 for pair in itertools.combinations(columns, 2)}
    return rows, columns, levels, weights


def _run_recording(monkeypatch, *, guard: bool, spoil: bool):
    """Run AIM on a tiny table; return the AIM arguments, the accountant's spend, the chosen
    cliques and the estimator calls. With *spoil* every warm-started fit has NaN marginals."""
    need("opendp")
    need("mbi")
    need("polars")
    import jax
    import mbi.estimation as estimation

    real = estimation.mirror_descent
    dp, _pl, _mbi = selection._import_selection_packages()
    made: dict = {}
    contexts: list = []
    fits: list = []

    def spoiled(domain, loss_fn, *, potentials=None, **options):
        fit = real(domain, loss_fn, potentials=potentials, **options)
        fits.append(potentials is not None)
        if spoil and potentials is not None:
            nan = jax.tree.map(lambda leaf: leaf * float("nan"), fit.marginals)
            return fit.replace(marginals=nan)
        return fit

    monkeypatch.setattr(estimation, "mirror_descent", spoiled)
    if not guard:
        monkeypatch.setattr(selection, "_guarded_estimator", lambda _mbi: dp.mbi.mirror_descent)

    aim = dp.mbi.AIM
    compositor = dp.Context.compositor

    def aim_spy(**arguments):
        made.update(arguments)
        return aim(**arguments)

    def compositor_spy(**arguments):
        context = compositor(**arguments)
        made["privacy_loss"] = arguments["privacy_loss"]
        contexts.append(context)
        return context

    monkeypatch.setattr(dp.mbi, "AIM", aim_spy)
    monkeypatch.setattr(dp.Context, "compositor", staticmethod(compositor_spy))
    rows, columns, levels, weights = _tiny()
    chosen = selection.select_cliques(rows, columns, levels, weights, F(1, 2), 1)
    return made, contexts[0], chosen, fits


def test_the_guard_changes_no_argument_of_aim_and_none_of_the_budget(monkeypatch):
    with_guard, context, *_ = _run_recording(monkeypatch, guard=True, spoil=False)
    with_guard_spent = context.current_privacy_loss()
    monkeypatch.undo()
    without, context, *_ = _run_recording(monkeypatch, guard=False, spoil=False)
    without_spent = context.current_privacy_loss()
    for name in ("queries", "oneway", "max_size", "rounds", "privacy_loss"):
        assert repr(with_guard[name]) == repr(without[name]), name
    assert with_guard_spent == without_spent == [selection.largest_float_not_above(F(1, 2))]
    assert set(with_guard) - set(without) == set()
    assert with_guard["estimator"] is not without["estimator"]


def test_a_spoiled_fit_stops_the_run_without_the_guard_and_not_with_it(monkeypatch):
    with pytest.raises(Exception, match="clamping|Failed|OpenDP"):
        _run_recording(monkeypatch, guard=False, spoil=True)
    monkeypatch.undo()
    made, context, chosen, fits = _run_recording(monkeypatch, guard=True, spoil=True)
    assert any(fits)  # warm-started fits happened, each one repeated by the guard
    assert chosen  # the run completed
    # the account holds the selection share and nothing more, with or without a repeated fit
    assert context.current_privacy_loss() == [selection.largest_float_not_above(F(1, 2))]


def test_with_a_finite_fit_the_guard_returns_exactly_what_the_default_estimator_returns():
    """Replay recorded measurements through both estimators: the same potentials, bit for bit."""
    np = need("numpy")
    mbi = need("mbi")
    need("jax")
    domain = mbi.Domain(["a", "b"], [3, 2])
    measurements = [
        mbi.LinearMeasurement(np.array([40.0, 30.0, 30.0]), ("a",), stddev=3.0),
        mbi.LinearMeasurement(np.array([55.0, 45.0]), ("b",), stddev=3.0),
        mbi.LinearMeasurement(
            np.array([20.0, 20.0, 15.0, 10.0, 15.0, 20.0]), ("a", "b"), stddev=3.0
        ),
    ]
    plain = mbi.estimation.mirror_descent(domain, measurements)
    guarded = selection._guarded_estimator(mbi)(domain, measurements)
    for left, right in zip(
        plain.potentials.arrays.values(), guarded.potentials.arrays.values(), strict=True
    ):
        assert np.array_equal(np.asarray(left.values), np.asarray(right.values))
