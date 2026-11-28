# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Choosing the cliques of a release: the float rule, the refusals and the junction tree."""

from __future__ import annotations

import itertools
import math
import random
import sys
from fractions import Fraction
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement

from fluid_build.profiler.dp import selection
from fluid_build.profiler.dp.selection import (
    MBI_REQUIREMENT,
    MOST_RELEASE_CELLS,
    MOST_SELECTION_COLUMNS,
    MOST_SELECTION_ROUNDS,
    OPENDP_REQUIREMENT,
    PRIVACY_INSTALL_COMMAND,
    SelectionUnavailable,
    largest_float_not_above,
    release_structure,
    select_cliques,
)
from tests.ci_guards import extras_alongside_base as g
from tests.profiler.dp._privacy import need

pytestmark = pytest.mark.unit

F = Fraction


# ---- the pins -------------------------------------------------------------------------------


def test_the_privacy_extra_names_the_pins_the_module_repeats():
    requirements = g.load()["optional-dependencies"]["privacy"]
    assert OPENDP_REQUIREMENT in requirements
    assert MBI_REQUIREMENT in requirements
    assert "data-product-forge[profile]" in requirements


def test_both_pins_are_exact_releases():
    for text in (OPENDP_REQUIREMENT, MBI_REQUIREMENT):
        requirement = Requirement(text)
        assert [s.operator for s in requirement.specifier] == ["=="]
        assert requirement.url is None
    assert Requirement(OPENDP_REQUIREMENT).extras == {"mbi"}


def test_the_install_command_installs_the_privacy_extra():
    assert PRIVACY_INSTALL_COMMAND == "pip install 'data-product-forge[privacy]'"
    assert MOST_RELEASE_CELLS == 65_536


# ---- largest_float_not_above -----------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [F(1, 10), F(1, 3), F(1, 2), F(3), F(10) ** -30, F(10) ** 300, F(2) ** 2000],
)
def test_the_float_is_the_largest_not_above(value):
    f = largest_float_not_above(value)
    assert F(f) <= value
    if f < sys.float_info.max:
        assert F(math.nextafter(f, math.inf)) > value


def test_a_value_that_a_float_holds_exactly_is_returned_as_it_is():
    assert largest_float_not_above(F(1, 2)) == 0.5
    assert largest_float_not_above(F(3)) == 3.0


@pytest.mark.parametrize("value", [F(0), F(-1, 10), F(10) ** -400, 0.5, 1, "1/2"])
def test_a_value_that_is_not_a_positive_fraction_is_refused(value):
    with pytest.raises(ValueError):
        largest_float_not_above(value)


# ---- select_cliques: refusals before OpenDP ---------------------------------------------------

COLUMNS = ("a", "b", "c")
LEVELS = {"a": ("x", "y"), "b": ("x", "y"), "c": ("p", "q", "r")}
WEIGHTS = {("a", "b"): 1, ("a", "c"): 1, ("b", "c"): 2}
ROWS = [("x", "x", "p"), ("y", "y", "q")]


@pytest.fixture
def opendp_is_never_touched(monkeypatch):
    def boom():
        raise AssertionError("OpenDP was imported before the inputs were checked")

    monkeypatch.setattr(selection, "_import_selection_packages", boom)


def _call(**changes):
    arguments = dict(
        rows=ROWS,
        columns=COLUMNS,
        levels=LEVELS,
        weights=WEIGHTS,
        rho=F(1, 10),
        contributions=1,
    )
    arguments.update(changes)
    return select_cliques(**arguments)


@pytest.mark.parametrize(
    "changes",
    [
        dict(columns=("a",), levels={"a": ("x",)}, weights={}, rows=[("x",)]),
        dict(rows=[("x", "x", "z")]),
        dict(rows=[("x", "x")]),
        dict(weights={("a", "b"): 1, ("a", "c"): 1}),
        dict(weights={**WEIGHTS, ("a", "z"): 1}),
        dict(weights={**WEIGHTS, ("a", "b"): 0}),
        dict(rho=F(0)),
        dict(rho=F(-1, 10)),
        dict(rho=0.1),
        dict(contributions=0),
        dict(contributions=True),
        dict(levels={"a": ("x", "y"), "b": ("x", "y")}),
        dict(levels={**LEVELS, "c": ()}),
        dict(levels={**LEVELS, "c": ("p", "p")}),
        dict(columns=("a", "a", "c")),
        dict(max_cells=0),
    ],
)
def test_inputs_that_break_the_rules_are_refused_first(opendp_is_never_touched, changes):
    with pytest.raises(ValueError):
        _call(**changes)


def test_a_selection_over_too_many_columns_is_refused_before_opendp(opendp_is_never_touched):
    names = tuple(f"c{i}" for i in range(MOST_SELECTION_COLUMNS + 1))
    levels = {name: ("x", "y") for name in names}
    weights = {pair: 1 for pair in itertools.combinations(names, 2)}
    with pytest.raises(ValueError, match="at most 32 columns"):
        select_cliques([], names, levels, weights, F(1, 10), 1)


class _Stop(Exception):
    pass


def _fake_packages(seen):
    """Stand-ins for opendp, polars and mbi that stop at AIM and keep what it was given."""

    def aim(**arguments):
        seen.update(arguments)
        raise _Stop

    frame = SimpleNamespace(lazy=lambda: None)
    dp = SimpleNamespace(
        enable_features=lambda *_: None,
        unit_of=lambda **_: None,
        loss_of=lambda **_: None,
        mbi=SimpleNamespace(Count=lambda pair, weight: (pair, weight), AIM=aim),
        Context=SimpleNamespace(
            compositor=lambda **_: SimpleNamespace(
                query=lambda: SimpleNamespace(contingency_table=lambda **kw: kw["algorithm"])
            )
        ),
    )
    pl = SimpleNamespace(DataFrame=lambda *_, **__: frame, String=str)
    return dp, pl, None


@pytest.mark.parametrize("width, rounds", [(3, 48), (8, 128), (32, 128)])
def test_the_selection_runs_at_most_the_rounds_the_columns_allow(monkeypatch, width, rounds):
    names = tuple(f"c{i}" for i in range(width))
    levels = {name: ("x", "y") for name in names}
    weights = {pair: 1 for pair in itertools.combinations(names, 2)}
    seen = {}
    monkeypatch.setattr(selection, "_import_selection_packages", lambda: _fake_packages(seen))
    with pytest.raises(_Stop):
        select_cliques([], names, levels, weights, F(1, 10), 1)
    assert seen["rounds"] == rounds == min(16 * width, MOST_SELECTION_ROUNDS)
    assert MOST_SELECTION_ROUNDS == 128


# ---- select_cliques: the packages are missing -------------------------------------------------


@pytest.mark.parametrize("package", ["opendp", "polars", "mbi"])
def test_a_package_that_cannot_be_imported_is_named_with_the_install_command(monkeypatch, package):
    monkeypatch.setitem(sys.modules, package, None)
    if package == "opendp":
        monkeypatch.setitem(sys.modules, "opendp.prelude", None)
    if package == "polars":
        # opendp itself needs polars, so the failure shows at whichever import comes first
        monkeypatch.setitem(sys.modules, "opendp", None)
        monkeypatch.setitem(sys.modules, "opendp.prelude", None)
    with pytest.raises(SelectionUnavailable) as caught:
        _call()
    message = str(caught.value)
    assert PRIVACY_INSTALL_COMMAND in message
    assert OPENDP_REQUIREMENT in message
    assert MBI_REQUIREMENT in message


def test_the_structure_names_the_install_command_when_mbi_cannot_be_imported(monkeypatch):
    monkeypatch.setitem(sys.modules, "mbi", None)
    monkeypatch.setitem(sys.modules, "mbi.junction_tree", None)
    with pytest.raises(SelectionUnavailable) as caught:
        selection.release_structure(("a", "b"), (2, 2), [("a", "b")])
    assert PRIVACY_INSTALL_COMMAND in str(caught.value)


def test_the_message_says_when_a_package_is_installed_at_another_version(monkeypatch):
    from importlib import metadata

    monkeypatch.setattr(metadata, "version", lambda name: "9.9.9")
    message = str(selection._unavailable("opendp", ImportError("x")))
    assert "9.9.9 is installed but cannot be imported" in message


def test_the_message_says_when_a_package_is_not_installed(monkeypatch):
    from importlib import metadata

    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    assert "opendp is not installed" in str(selection._unavailable("opendp", ImportError("x")))


# ---- release_structure ------------------------------------------------------------------------


def _has_running_intersection(cliques):
    """True when some order lets each clique meet the ones before it inside one of them."""
    sets = [frozenset(c) for c in cliques]
    for order in itertools.permutations(sets):
        seen: set = set()
        for index, clique in enumerate(order):
            shared = clique & seen
            if shared and not any(shared <= earlier for earlier in order[:index]):
                break
            seen |= clique
        else:
            return True
    return False


def _structure(columns, cliques, sizes=None, **kwargs):
    need("mbi")
    sizes = sizes or [2] * len(columns)
    result = release_structure(tuple(columns), sizes, cliques, **kwargs)
    assert _has_running_intersection(result)
    return result


def test_a_chain_comes_back_as_its_pairs():
    result = _structure("abcd", [("a", "b"), ("b", "c"), ("c", "d")])
    assert result == (("a", "b"), ("b", "c"), ("c", "d"))


def test_a_star_comes_back_as_its_pairs():
    result = _structure("abcd", [("a", "b"), ("a", "c"), ("a", "d")])
    assert result == (("a", "b"), ("a", "c"), ("a", "d"))


def test_a_cycle_of_pairs_comes_back_as_one_clique_of_three():
    assert _structure("abc", [("a", "b"), ("b", "c"), ("c", "a")]) == (("a", "b", "c"),)


def test_a_cycle_of_four_is_triangulated():
    result = _structure("abcd", [("a", "b"), ("b", "c"), ("c", "d"), ("d", "a")])
    assert len(result) == 2
    assert all(len(clique) == 3 for clique in result)


def test_two_separate_trees_stay_separate():
    result = _structure("abcdef", [("a", "b"), ("b", "c"), ("d", "e")])
    assert result == (("a", "b"), ("b", "c"), ("d", "e"))


def test_no_cliques_give_nothing():
    assert release_structure(("a", "b"), (2, 2), []) == ()
    assert release_structure(("a", "b"), (2, 2), [("a",)]) == ()


def test_a_clique_inside_another_is_not_maximal():
    result = _structure("abc", [("a", "b", "c"), ("a", "b")])
    assert result == (("a", "b", "c"),)


def test_each_clique_is_in_column_order_and_the_cliques_are_sorted_by_position():
    result = _structure("abcd", [("d", "c"), ("b", "a"), ("c", "b")])
    assert result == (("a", "b"), ("b", "c"), ("c", "d"))
    result = _structure("zyx", [("x", "y"), ("z", "y")])
    assert result == (("z", "y"), ("y", "x"))


def test_the_cells_are_the_product_of_sizes_added_up():
    columns, sizes = ("a", "b", "c"), (4, 8, 16)
    cliques = [("a", "b"), ("b", "c")]
    need("mbi")
    assert release_structure(columns, sizes, cliques, max_cells=32 + 128) == (
        ("a", "b"),
        ("b", "c"),
    )
    with pytest.raises(ValueError, match="160 cells"):
        release_structure(columns, sizes, cliques, max_cells=159)


def test_the_cap_applies_to_the_triangulated_cliques():
    need("mbi")
    cycle = [("a", "b"), ("b", "c"), ("c", "a")]
    with pytest.raises(ValueError):
        release_structure(("a", "b", "c"), (10, 10, 10), cycle, max_cells=999)
    assert release_structure(("a", "b", "c"), (10, 10, 10), cycle, max_cells=1000) == (
        ("a", "b", "c"),
    )


def test_structure_inputs_that_break_the_rules_are_refused():
    with pytest.raises(ValueError):
        release_structure(("a", "b"), (2,), [])
    with pytest.raises(ValueError):
        release_structure(("a", "b"), (2, 2), [("a", "z")])
    with pytest.raises(ValueError):
        release_structure(("a", "b"), (2, 0), [])


# ---- select_cliques with OpenDP ---------------------------------------------------------------


def test_aim_chooses_a_column_that_copies_another():
    """``b`` always equals ``a``; ``c`` and ``d`` are independent noise.

    With 4,000 records and a selection share of 1 the signal is so strong that a miss of
    ``("a", "b")`` would be a defect, not chance.
    """
    need("opendp")
    need("mbi")
    need("polars")
    rng = random.Random(20260101)
    columns = ("a", "b", "c", "d")
    levels = {"a": ("x", "y", "z"), "b": ("x", "y", "z"), "c": ("p", "q"), "d": ("p", "q")}
    rows = []
    for _ in range(4000):
        a = rng.choice(levels["a"])
        rows.append((a, a, rng.choice(levels["c"]), rng.choice(levels["d"])))
    weights = {pair: 1 for pair in itertools.combinations(columns, 2)}

    chosen = select_cliques(rows, columns, levels, weights, F(1), 1)

    assert ("a", "b") in chosen
    assert len(set(chosen)) == len(chosen)
    for clique in chosen:
        assert len(clique) >= 2
        assert set(clique) <= set(columns)
        assert clique == tuple(sorted(clique, key=columns.index))
    assert list(chosen) == sorted(chosen, key=lambda c: [columns.index(n) for n in c])
    sizes = [len(levels[c]) for c in columns]
    structure = release_structure(columns, sizes, chosen)
    assert any({"a", "b"} <= set(clique) for clique in structure)


# ---- MST: the budget of its selection step, and its one-way marginals --------------------------


def _is_spanning_tree(columns, chosen):
    """True when *chosen* is ``len(columns) - 1`` pairs that join every column."""
    if len(chosen) != len(columns) - 1 or any(len(clique) != 2 for clique in chosen):
        return False
    reached = {columns[0]}
    grew = True
    while grew:
        grew = False
        for a, b in chosen:
            if (a in reached) != (b in reached):
                reached |= {a, b}
                grew = True
    return reached == set(columns)


def _fits(monkeypatch):
    """Record each fit of MST's selection step: its share, the budgets tried and the loss."""
    fits = []
    fit = selection._fit_to_share

    def recording(make, d_in, share):
        tried = []

        def tracked(budget):
            tried.append(budget)
            return make(budget)

        fitted = fit(tracked, d_in, share)
        fits.append((Fraction(float(share)), tuple(tried), Fraction(float(fitted.map(d_in)))))
        return fitted

    monkeypatch.setattr(selection, "_fit_to_share", recording)
    return fits


def _wide(width, seed, count=60):
    rng = random.Random(seed)
    columns = tuple(f"c{i:02d}" for i in range(width))
    levels = {name: ("x", "y", "z") for name in columns}
    rows = [tuple(rng.choice(levels[name]) for name in columns) for _ in range(count)]
    weights = {pair: 1 for pair in itertools.combinations(columns, 2)}
    return rows, columns, levels, weights


@pytest.mark.parametrize(
    "width, rho",
    [
        (15, F(1, 10)),
        (15, F(30557, 10**7)),
        (15, F(1, 40)),
        (15, F(1, 1000)),
        (17, F(1, 10)),
        (17, F(3, 1000)),
        (17, F(1, 4)),
    ],
)
def test_mst_chooses_a_spanning_tree_on_a_wide_table(monkeypatch, width, rho):
    """OpenDP 0.16.0's own MST refuses its selection step at each of these widths and shares.

    It splits the step's share over the step's rounds, and the rounds' composed loss is rounded
    up past the share ("insufficient budget for query"). At 17 columns it does so at every share.
    The fitted step's loss, by OpenDP's own privacy map, is at most the share MST gives the step:
    a tenth of the half of ``rho`` the one-way marginals leave.
    """
    need("opendp")
    need("mbi")
    need("polars")
    rows, columns, levels, weights = _wide(width, 20261128 + width)
    fits = _fits(monkeypatch)

    chosen = select_cliques(rows, columns, levels, weights, rho, 1, method="mst")

    assert _is_spanning_tree(columns, chosen)
    assert list(chosen) == sorted(chosen, key=lambda c: [columns.index(n) for n in c])
    [(share, tried, loss)] = fits
    assert loss <= share <= rho / 20
    assert len(tried) > 1  # OpenDP's own budget for the step does not fit
    assert all(Fraction(float(budget)) <= share for budget in tried)


def test_the_selection_budget_does_not_depend_on_the_records(monkeypatch):
    """Two tables of the same shape fit the step on the same budgets: only public values count."""
    need("opendp")
    need("mbi")
    need("polars")
    fits = _fits(monkeypatch)
    for seed, count in ((1, 40), (2, 90)):
        select_cliques(*_wide(17, seed, count), F(1, 10), 1, method="mst")
    assert len(fits) == 2 and fits[0] == fits[1]


def test_mst_chooses_the_pairs_that_depend_on_each_other_over_a_skewed_column():
    """``b`` copies ``a`` and ``d`` copies ``c``; ``s`` is skewed and independent of them all.

    Scored against independent uniform columns, every pair with ``s`` looks worse represented than
    ``("a", "b")``, so MST without one-way marginals joins every column to ``s``. Scored against
    the columns' own measured distributions, only the copies stand out.
    """
    need("opendp")
    need("mbi")
    need("polars")
    rng = random.Random(20261128)
    columns = ("a", "b", "c", "d", "s")
    three = ("x", "y", "z")
    skewed = tuple(f"s{i}" for i in range(10))
    levels = {"a": three, "b": three, "c": three, "d": three, "s": skewed}
    rows = []
    for _ in range(4000):
        a, c = rng.choice(three), rng.choice(three)
        s = "s0" if rng.random() < 0.995 else rng.choice(skewed[1:])
        rows.append((a, a, c, c, s))
    weights = {pair: 1 for pair in itertools.combinations(columns, 2)}

    chosen = select_cliques(rows, columns, levels, weights, F(1), 1, method="mst")

    assert _is_spanning_tree(columns, chosen)
    assert ("a", "b") in chosen
    assert ("c", "d") in chosen


def _recorded_algorithms(monkeypatch, seen, opendp="0.16.0"):
    """Fake packages that stop at the algorithm; both MSTs record their arguments too."""
    dp, pl, mbi = _fake_packages(seen)

    def recorder(name):
        def build(**arguments):
            seen.update(arguments, algorithm=name)
            raise _Stop

        return build

    dp.mbi.MST = recorder("opendp's mst")
    if opendp is not None:
        dp.__version__ = opendp
    monkeypatch.setattr(selection, "_import_selection_packages", lambda: (dp, pl, mbi))
    monkeypatch.setattr(selection, "_mst_class", lambda: recorder("fitted mst"))


@pytest.mark.parametrize(
    "opendp, algorithm",
    [
        ("0.16.0", "fitted mst"),
        ("0.16.1", "opendp's mst"),
        ("0.17.0", "opendp's mst"),
        ("0.16.0-nightly.20261122.1", "opendp's mst"),
        (None, "opendp's mst"),
    ],
)
def test_mst_measures_every_columns_one_way_marginal(monkeypatch, opendp, algorithm):
    """On OpenDP 0.16.0 through the fitted MST, on any other release through OpenDP's own."""
    seen = {}
    _recorded_algorithms(monkeypatch, seen, opendp=opendp)
    with pytest.raises(_Stop):
        _call(method="mst")
    assert seen == {"oneway": "all", "algorithm": algorithm}


def test_the_opendp_pin_is_the_release_the_fitted_mst_adapts():
    assert OPENDP_REQUIREMENT == f"opendp[mbi]=={selection._MST_ADAPTED_FROM}", (
        "the opendp[mbi] pin moved: revisit _mst_class in fluid_build/profiler/dp/selection.py, "
        "which adapts OpenDP 0.16.0's MST, and drop it once the pinned release carries "
        "opendp/opendp#3132"
    )


def test_aim_keeps_its_one_way_rule(monkeypatch):
    seen = {}
    _recorded_algorithms(monkeypatch, seen)
    with pytest.raises(_Stop):
        _call()
    assert seen["oneway"] == "unkeyed"
    assert "algorithm" not in seen


def _composed(rounds):
    """A selection step as MST builds one: ``rounds`` rounds of ``prior(budget / rounds)``."""
    dp = need("opendp.prelude")
    dp.enable_features("contrib")
    domain = dp.vector_domain(dp.atom_domain(T=float, nan=False))
    metric = dp.linf_distance(T=float, monotonic=False)
    tried = []

    def make(budget):
        tried.append(budget)
        part = math.nextafter(budget / rounds, -math.inf)
        return dp.c.make_adaptive_composition(
            domain, metric, dp.zero_concentrated_divergence(), d_in=1.0, d_mids=[part] * rounds
        )

    return make, tried


@pytest.mark.parametrize("share", [0.009999999999999992, 0.0003055699999999997, 0.1, 1e-9])
def test_the_selection_budget_is_the_largest_whose_composed_loss_fits_the_share(share):
    make, tried = _composed(16)
    assert make(share).map(1.0) > share  # the rounding the fit is for
    tried.clear()

    fitted = selection._fit_to_share(make, 1.0, share)

    steps = list(tried)
    budget = steps[-1]
    assert fitted.map(1.0) <= share
    assert budget < share
    assert steps == sorted(steps, reverse=True) and len(steps) <= 32
    assert make(math.nextafter(budget, math.inf)).map(1.0) > share


def test_a_selection_budget_that_fits_is_kept():
    make, tried = _composed(1)
    fitted = selection._fit_to_share(make, 1.0, 0.1)
    assert tried == [0.1]
    assert fitted.map(1.0) <= 0.1


def test_a_selection_budget_that_never_fits_is_refused():
    tried = []

    def make(budget):
        tried.append(budget)
        return SimpleNamespace(map=lambda d_in: 2.0)

    with pytest.raises(ValueError, match="no budget within"):
        selection._fit_to_share(make, 1.0, 1.0)
    assert len(tried) == selection._MOST_STEPS_DOWN + 1


#: SHA-256 of the source of the OpenDP 0.16.0 functions _mst_class follows and calls. The helpers
#: those call are held to the release by the version gate alone.
ADAPTED_SOURCES = {
    "MST.make_marginals": "20c6992fd9522c066dc7445539b753c1ec79b128ba0437a16988a9026e3904ec",  # pragma: allowlist secret
    "_make_mst_select": "5d239be4d40b93b9bf350098ac5d8b2c18f1e779626335ce8fa896759cd7bfd5",  # pragma: allowlist secret
}


def test_the_opendp_code_the_fitted_mst_follows_is_the_code_it_was_adapted_from():
    need("opendp")
    need("mbi")
    import hashlib
    import inspect

    from opendp.extras.mbi import MST
    from opendp.extras.mbi._mst import _make_mst_select

    found = {
        function.__qualname__: hashlib.sha256(
            inspect.getsource(function).encode("utf-8")
        ).hexdigest()
        for function in (MST.make_marginals, _make_mst_select)
    }
    assert found == ADAPTED_SOURCES, (
        "OpenDP's MST.make_marginals or _make_mst_select changed: re-adapt _mst_class in "
        "fluid_build/profiler/dp/selection.py, or drop it if the release carries "
        "opendp/opendp#3132"
    )


def test_the_fitted_mst_is_opendps_mst_with_its_own_selection_step():
    """The adapted ``make_marginals`` leans on OpenDP 0.16.0's private selection step."""
    need("opendp")
    need("mbi")
    import inspect

    import opendp.prelude as dp
    from opendp.extras.mbi._mst import _make_mst_select

    def parameters_of(function):
        return [(p.name, p.kind) for p in inspect.signature(function).parameters.values()]

    fitted = selection._mst_class()
    assert fitted is selection._mst_class()
    assert issubclass(fitted, dp.mbi.MST)
    assert parameters_of(fitted.make_marginals) == parameters_of(dp.mbi.MST.make_marginals)
    assert list(inspect.signature(_make_mst_select).parameters) == [
        "input_domain",
        "input_metric",
        "output_measure",
        "d_in",
        "d_out",
        "edges",
        "model",
        "num_selections",
    ]
