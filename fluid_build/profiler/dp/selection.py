# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Choose which clique marginals a release under differential privacy measures.

AIM (McKenna, Mullins, Sheldon and Miklau, "AIM: an adaptive and iterative mechanism for
differentially private synthetic data", VLDB 2022) or MST (McKenna, Miklau and Sheldon, "Winning
the NIST contest", 2021), run through OpenDP 0.16.0 (MIT), chooses the cliques. It spends the
selection share of the release's budget. OpenDP's own noisy measurements are not released: only
which cliques it chose, and that choice is part of the release. The released counts are measured
again, with the seeded sampler of this package.

On OpenDP 0.16.0, the release ``[privacy]`` pins, MST runs through :func:`_mst_class`, OpenDP's MST
with one change: the budget of its selection step is fitted to that step's share. OpenDP 0.16.0
gives each of the step's rounds an equal part of the share, and the loss it then composes for those
rounds is rounded up, so on six or more columns it can exceed the share and OpenDP refuses its own
query (opendp/opendp#2789, fixed after 0.16.0 by opendp/opendp#3132). Another OpenDP release runs
its own MST. MST is also asked to measure every column's one-way marginal first (``oneway="all"``,
half the selection share). Without them it scores each pair against a model of independent uniform
columns, so the most skewed column is paired with nearly every other one and the tree comes out as
a star around it.

A column that is a number or a timestamp takes part as a categorical column whose levels are its
bins' indices: the release maps each value to its bin before OpenDP sees it, because OpenDP's
cuts are open on the left and FLUX's bins are closed on the left (clique-selection-for-profilers,
section 3). The bins come from the contract's declared range, so they are public.

The junction tree comes from mbi 1.1.0 (Private-PGM, Apache-2.0), so that flux-engine can draw
the cliques through one (its ADR 0021): :func:`release_structure` returns the maximal cliques of
the chosen ones, which is what the release measures.

``contrib`` is the OpenDP feature flag its mbi module needs; :func:`select_cliques` enables it.

AIM scores every candidate clique against a model that it re-fits after each measurement. A fit
that starts from the previous round's potentials can come back with non-finite marginals, and
OpenDP then stops with "f64 cannot not be null when clamping" at the next selection step, with
nothing released. AIM runs with :func:`_guarded_estimator`: a fit whose marginals or potentials
are not all finite is repeated from scratch, then once more with mbi's stable message passing,
and the first finite one is used. The guard is post-processing: it reads only the noisy
measurements OpenDP has already released into the model and the public domain, never the
records, and it makes no query, so the budget, the selection share and the noise scales are
OpenDP's own. A fit that is finite is returned as OpenDP's default estimator made it.

Every heavy package (``opendp``, ``polars``, ``mbi``, ``numpy``) is imported inside the function
that needs it, so ``fluid --help`` and a profile without the flag never load them. They come from
the ``[privacy]`` extra; without them :class:`SelectionUnavailable` says what to install.
"""

from __future__ import annotations

import functools
import itertools
import math
import sys
from fractions import Fraction
from typing import Any, Callable, Dict, Mapping, Sequence, Tuple

from . import compile_cache

__all__ = [
    "MBI_REQUIREMENT",
    "METHODS",
    "MOST_RELEASE_CELLS",
    "MOST_SELECTION_COLUMNS",
    "MOST_SELECTION_ROUNDS",
    "OPENDP_REQUIREMENT",
    "PRIVACY_INSTALL_COMMAND",
    "SelectionUnavailable",
    "largest_float_not_above",
    "release_structure",
    "select_cliques",
]

#: The most cells the measured cliques of one release may hold in all.
MOST_RELEASE_CELLS = 65_536

#: The most rounds AIM may run, whatever the number of columns. AIM's default is the number of
#: columns, and each round measures and re-fits a model; a select over many columns would run
#: for as long as the data owner is willing to wait. The rounds are ``min(16 * columns, 128)``,
#: which bounds the time the selection takes on a wide table.
MOST_SELECTION_ROUNDS = 128

#: The most categorical columns one selection is offered: AIM is given every pair of them as a
#: query, so the queries grow with the square of the columns.
MOST_SELECTION_COLUMNS = 32

#: The pins ``[privacy]`` names in ``pyproject.toml``. The CLI cannot read that file once
#: installed, so the install message repeats them; ``tests/profiler/dp/test_selection.py``
#: keeps them equal. mbi 1.1.0 is the version OpenDP's own ``mbi`` extra names.
OPENDP_REQUIREMENT = "opendp[mbi]==0.16.0"
MBI_REQUIREMENT = "mbi==1.1.0"
PRIVACY_INSTALL_COMMAND = "pip install 'data-product-forge[privacy]'"

#: The methods ``--clique-method`` names, the first being the default.
METHODS = ("aim", "mst")

#: The most floats by which the budget of MST's selection step is lowered to fit that step's
#: share. The widest selection, 32 columns and so 31 rounds, has needed fewer than 20.
_MOST_STEPS_DOWN = 1024

#: The OpenDP release whose MST :func:`_mst_class` adapts, the one :data:`OPENDP_REQUIREMENT`
#: pins. MST runs through :func:`_mst_class` only when OpenDP reports this version (its
#: ``__version__``), and through OpenDP's own MST otherwise. When the pin moves, revisit :func:`_mst_class`; drop it once the
#: pinned release carries opendp/opendp#3132.
_MST_ADAPTED_FROM = "0.16.0"

Clique = Tuple[str, ...]


class SelectionUnavailable(Exception):
    """OpenDP, Polars or mbi cannot be imported, so no clique can be chosen."""


def _unavailable(distribution: str, error: ImportError) -> SelectionUnavailable:
    """Say whether ``distribution`` is missing, or installed and not importable."""
    from importlib import metadata

    try:
        version = metadata.version(distribution)
    except metadata.PackageNotFoundError:
        state = "is not installed"
    else:
        state = f"{version} is installed but cannot be imported ({type(error).__name__})"
    return SelectionUnavailable(
        "choosing the cliques of a release under differential privacy needs "
        f"{OPENDP_REQUIREMENT} and {MBI_REQUIREMENT}, and {distribution} {state}. "
        f"Install them with: {PRIVACY_INSTALL_COMMAND}"
    )


def _import_selection_packages() -> Tuple[Any, Any, Any]:
    """Import ``opendp.prelude``, ``polars`` and ``mbi``, or raise :class:`SelectionUnavailable`."""
    try:
        import opendp.prelude as dp
    except ImportError as error:
        raise _unavailable("opendp", error) from None
    try:
        import polars as pl
    except ImportError as error:
        raise _unavailable("polars", error) from None
    try:
        import mbi
    except ImportError as error:
        raise _unavailable("mbi", error) from None
    return dp, pl, mbi


def _is_finite(model: Any) -> bool:
    """Whether every potential and marginal of an mbi model is a finite number."""
    import jax
    import numpy as np

    return all(
        bool(np.all(np.isfinite(np.asarray(leaf))))
        for tree in (model.potentials, model.marginals)
        for leaf in jax.tree.leaves(tree)
    )


def _guarded_estimator(mbi_module: Any) -> Callable[..., Any]:
    """mbi's mirror descent as AIM's ``estimator``, repeated while its model is not finite.

    The same signature and result as OpenDP's default estimator. When the fit has a non-finite
    number in its potentials or marginals, which a warm start from the previous round's
    potentials can cause, it is repeated without the warm start and then with the stable message
    passing; the first finite model is returned. When none is finite the last repeat is
    returned, and OpenDP refuses as before. The estimator sees the
    noisy measurements and the public domain only: it is post-processing, so nothing it does
    changes what AIM has spent or the scale of any noise.
    """

    def estimate(domain: Any, loss_fn: Any, *, potentials: Any = None, **options: Any) -> Any:
        from mbi.estimation import mirror_descent

        model = mirror_descent(domain, loss_fn, potentials=potentials, **options)
        if _is_finite(model):
            return model
        repeats: list[dict[str, Any]] = [{}]
        stable = getattr(mbi_module.marginal_oracles, "message_passing_stable", None)
        if stable is not None and "marginal_oracle" not in options:
            repeats.append({"marginal_oracle": stable})
        for extra in repeats:
            model = mirror_descent(domain, loss_fn, **{**options, **extra})
            if _is_finite(model):
                return model
        return model

    return estimate


def largest_float_not_above(value: Fraction) -> float:
    """The largest float ``f`` with ``Fraction(f) <= value``.

    OpenDP takes a float privacy loss; a float above the share would spend more than the
    account states. ``value`` must be a :class:`~fractions.Fraction` above zero, and not so small
    that no positive float is at most it.
    """
    if not isinstance(value, Fraction):
        raise ValueError("the value must be a Fraction")
    if value <= 0:
        raise ValueError("the value must be above zero")
    if value >= Fraction(sys.float_info.max):
        return sys.float_info.max
    candidate = float(value)
    if Fraction(candidate) > value:
        candidate = math.nextafter(candidate, 0.0)
    if candidate <= 0.0:
        raise ValueError("the value is too small to state as a positive float")
    return candidate


def _check_count(name: str, value: object, least: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise ValueError(f"{name} must be an integer of at least {least}")
    return value


def _check_columns(columns: Sequence[str]) -> Tuple[str, ...]:
    names = tuple(columns)
    if len(names) < 2:
        raise ValueError("choosing cliques needs two or more columns")
    if not all(isinstance(name, str) for name in names):
        raise ValueError("every column name must be a string")
    if len(set(names)) != len(names):
        raise ValueError("a column name appears twice")
    return names


def _pair_weights(
    columns: Tuple[str, ...], weights: Mapping[Tuple[str, str], int]
) -> Dict[Tuple[str, str], int]:
    """The weight of each pair in ``columns`` order; a key may name its pair in either order."""
    pairs = list(itertools.combinations(columns, 2))
    known = set(pairs) | {(b, a) for a, b in pairs}
    unknown = [key for key in weights if key not in known]
    if unknown:
        raise ValueError(f"a weight names a pair that is not of two given columns: {unknown[0]!r}")
    found: Dict[Tuple[str, str], int] = {}
    for a, b in pairs:
        given = [key for key in ((a, b), (b, a)) if key in weights]
        if not given:
            raise ValueError(f"no weight for the pair {(a, b)!r}")
        if len(given) > 1:
            raise ValueError(f"the pair {(a, b)!r} has a weight in both orders")
        found[(a, b)] = _check_count("a pair weight", weights[given[0]], 1)
    return found


def _fit_to_share(make: Callable[[float], Any], d_in: Any, share: float) -> Any:
    """``make(budget)`` for the largest float budget not above ``share`` whose loss fits ``share``.

    ``make`` builds an OpenDP measurement from a budget, and its loss must not fall as the budget
    rises. The loss is the measurement's own privacy map at ``d_in``, the number OpenDP's
    compositor compares with ``share`` when the measurement is run. The budget starts at
    ``share`` and is lowered one float at a time, at most :data:`_MOST_STEPS_DOWN`
    times; :class:`ValueError` when no budget fits by then.
    """
    share = float(share)
    budget = share
    for _ in range(_MOST_STEPS_DOWN + 1):
        measurement = make(budget)
        if measurement.map(d_in) <= share:
            return measurement
        budget = math.nextafter(budget, 0.0)
    raise ValueError(f"no budget within {_MOST_STEPS_DOWN} floats of the share fits it")


# :func:`_mst_class` adapts ``MST.make_marginals`` of OpenDP v0.16.0
# (python/src/opendp/extras/mbi/_mst/__init__.py at tag v0.16.0). Its selection step is built
# differently, on a budget fitted to the step's share; opendp/opendp#3132 fixes the same step
# upstream after v0.16.0. OpenDP is distributed under the MIT license:
#
#   Copyright (c) 2021-2025 President and Fellows of Harvard College
#
#   Permission is hereby granted, free of charge, to any person obtaining a copy of this
#   software and associated documentation files (the "Software"), to deal in the Software
#   without restriction, including without limitation the rights to use, copy, modify, merge,
#   publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons
#   to whom the Software is furnished to do so, subject to the following conditions:
#
#   The above copyright notice and this permission notice shall be included in all copies or
#   substantial portions of the Software.
#
#   THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
#   INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR
#   PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE
#   FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
#   OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
#   DEALINGS IN THE SOFTWARE.
@functools.lru_cache(maxsize=1)
def _mst_class() -> Any:
    """OpenDP 0.16.0's MST, with the budget of its selection step fitted to that step's share.

    ``make_marginals`` is OpenDP's own, step for step: the stable pairwise marginals, then an
    adaptive composition of a selection step and a measuring step, then the model fitted to the
    measurements. Only the selection step is built through :func:`_fit_to_share`. OpenDP builds it
    on the step's share and gives each of its rounds ``prior(share / rounds)``; the rounds'
    composed loss is rounded up and can exceed the share, and the composition then refuses the
    step. Here the budget the step is built on is lowered until its composed loss fits. Every
    share is still enforced by OpenDP's compositors, so the selection never spends more than
    its share of the release's budget. The measuring step keeps 0.16.0's ``binary_search_chain``,
    whose measurement already fits its share; opendp/opendp#3132 changes that search upstream too.
    """
    from mbi import MarkovRandomField
    from opendp._internal import _new_pure_function
    from opendp.combinators import then_adaptive_composition
    from opendp.extras.mbi import MST, _mst, _utilities
    from opendp.mod import binary_search_chain

    # OpenDP's MST and its private helpers, held as Any like every other OpenDP object here.
    opendp_mst: Any = MST
    private: Any = _mst
    helpers: Any = _utilities

    class FittedMST(opendp_mst):  # type: ignore[misc]
        def make_marginals(
            self: Any,
            input_domain: Any,
            input_metric: Any,
            output_measure: Any,
            d_in: Any,
            d_out: float,
            *,
            marginals: Any,
            model: Any,
        ) -> Any:
            if not isinstance(model, MarkovRandomField):
                raise ValueError("model must be a MarkovRandomField")

            d_measure = d_out * self.measure_split
            d_select = helpers.prior(helpers.prior(d_out - d_measure))
            lp_metric = helpers.get_associated_metric(output_measure)
            edges = list(itertools.combinations(input_domain.columns, 2))
            t_marginals = helpers.make_stable_marginals(
                input_domain, input_metric, lp_metric, edges
            )
            d_marginals = t_marginals.map(d_in)

            def selection_step(budget: float) -> Any:
                return private._make_mst_select(
                    *t_marginals.output_space,
                    output_measure,
                    d_in=d_marginals,
                    d_out=budget,
                    edges=edges,
                    model=model,
                    num_selections=self.num_selections,
                )

            def function(qbl: Any) -> Any:
                selected_cliques = qbl(_fit_to_share(selection_step, d_marginals, d_select))
                m_measure = binary_search_chain(
                    lambda s: helpers.make_noise_marginals(
                        *t_marginals.output_space,
                        output_measure,
                        selected_cliques,
                        scale=s,
                    ),
                    d_in=d_marginals,
                    d_out=d_measure,
                    T=float,
                )
                all_marginals = marginals.add(*qbl(m_measure))
                new_model = self.estimator(
                    model.domain,
                    all_marginals.flatten(),
                    potentials=model.potentials,
                )
                return all_marginals, new_model

            return (
                t_marginals
                >> then_adaptive_composition(
                    output_measure=output_measure,
                    d_in=d_marginals,
                    d_mids=[d_select, d_measure],
                )
                >> _new_pure_function(function)
            )

    return FittedMST


def select_cliques(
    rows: Sequence[Tuple[str, ...]],
    columns: Sequence[str],
    levels: Mapping[str, Sequence[str]],
    weights: Mapping[Tuple[str, str], int],
    rho: Fraction,
    contributions: int,
    *,
    max_cells: int = MOST_RELEASE_CELLS,
    method: str = "aim",
) -> Tuple[Clique, ...]:
    """Run AIM (or MST, with ``method="mst"``) and return the cliques of two or more columns it measured.

    MST measures a tree of pairs and ignores ``weights`` and ``max_cells``; the cells of the
    cliques it leads to are checked by :func:`release_structure`. On OpenDP 0.16.0 it runs
    through :func:`_mst_class`. It measures every column's one-way marginal first, with half of
    ``rho``, so that it picks the pairs that depend on each other most.

    ``rows`` holds one tuple of strings per record, one value per column, each one of that
    column's ``levels`` (public, so OpenDP's delta is 0). ``weights`` gives an integer weight to
    each unordered pair of ``columns``: AIM is offered every pair as a query. ``rho`` is the
    selection share of the release's budget, a :class:`~fractions.Fraction`; OpenDP is given the
    largest float not above it. ``contributions`` is the symmetric distance one privacy unit can
    make to ``rows``. The model AIM fits must fit ``max_cells`` cells (OpenDP sizes it in
    megabytes of 8-byte cells).

    Each clique is in ``columns`` order and the cliques are sorted by their column positions,
    without duplicates. OpenDP's noisy measurements are discarded. Inputs that break the rules
    are refused with :class:`ValueError` before OpenDP is called; missing packages raise
    :class:`SelectionUnavailable`.
    """
    if method not in METHODS:
        raise ValueError(f"the method is one of {', '.join(METHODS)}")
    names = _check_columns(columns)
    if len(names) > MOST_SELECTION_COLUMNS:
        raise ValueError(
            f"choosing cliques is offered at most {MOST_SELECTION_COLUMNS} columns; release "
            "fewer categorical columns (list fewer in the request)"
        )
    pair_weights = _pair_weights(names, weights)
    loss = largest_float_not_above(rho)
    _check_count("contributions", contributions, 1)
    _check_count("max_cells", max_cells, 1)
    keys: Dict[str, Tuple[str, ...]] = {}
    for name in names:
        if name not in levels:
            raise ValueError(f"no levels for column {name!r}")
        column_levels = tuple(levels[name])
        if not column_levels:
            raise ValueError(f"column {name!r} has no levels")
        if not all(isinstance(level, str) for level in column_levels):
            raise ValueError(f"every level of column {name!r} must be a string")
        if len(set(column_levels)) != len(column_levels):
            raise ValueError(f"column {name!r} lists a level twice")
        keys[name] = column_levels
    allowed = {name: set(keys[name]) for name in names}
    for index, row in enumerate(rows):
        if len(row) != len(names):
            raise ValueError(f"row {index} does not hold one value per column")
        for name, value in zip(names, row, strict=True):
            if value not in allowed[name]:
                raise ValueError(
                    f"row {index}: a value of column {name!r} is not one of its levels"
                )

    compile_cache.configure()  # before the first compile: a repeat selection reuses the programs
    dp, pl, mbi_module = _import_selection_packages()
    dp.enable_features("contrib")
    frame = pl.DataFrame(
        {name: [row[i] for row in rows] for i, name in enumerate(names)},
        schema={name: pl.String for name in names},
    )
    if method == "aim":
        queries = [dp.mbi.Count(pair, weight) for pair, weight in pair_weights.items()]
        algorithm = dp.mbi.AIM(
            queries=queries,
            oneway="unkeyed",
            max_size=max_cells * 8 / 2**20,
            rounds=min(16 * len(names), MOST_SELECTION_ROUNDS),
            estimator=_guarded_estimator(mbi_module),
        )
    else:
        adapted = getattr(dp, "__version__", None) == _MST_ADAPTED_FROM
        mst = _mst_class() if adapted else dp.mbi.MST
        algorithm = mst(oneway="all")
    context = dp.Context.compositor(
        data=frame.lazy(),
        privacy_unit=dp.unit_of(contributions=contributions),
        privacy_loss=dp.loss_of(rho=loss),
        split_evenly_over=1,
    )
    table = (
        context.query()
        .contingency_table(
            keys=keys,
            algorithm=algorithm,
        )
        .release()
    )
    position = {name: i for i, name in enumerate(names)}
    chosen = set()
    for marginal in table.marginals.flatten():
        clique = tuple(marginal.clique)
        if len(clique) < 2:
            continue
        if not all(name in position for name in clique):
            raise RuntimeError("OpenDP measured a column that was not given")
        chosen.add(tuple(sorted(clique, key=position.__getitem__)))
    return tuple(sorted(chosen, key=lambda c: tuple(position[n] for n in c)))


def release_structure(
    columns: Sequence[str],
    sizes: Sequence[int],
    cliques: Sequence[Sequence[str]],
    *,
    max_cells: int = MOST_RELEASE_CELLS,
) -> Tuple[Clique, ...]:
    """The maximal cliques, of two or more columns, of the junction tree over ``cliques``.

    ``sizes`` gives each column's number of levels. mbi triangulates the graph of ``cliques``
    and joins the maximal cliques of the triangulated graph by a maximum-weight spanning tree
    over the columns they share. A triangulated graph has no chordless cycle of four or more
    columns, and the maximal cliques of one, so joined, have the running intersection property:
    the cliques holding any one column form a connected part of the tree. That is what lets
    flux-engine draw the cliques through a junction tree. The result therefore always has it,
    even when ``cliques`` do not (three pairs round a cycle come back as one clique of three).

    Each clique is in ``columns`` order and the cliques are sorted by their column positions.
    Refused with :class:`ValueError` when the cells (the product of the sizes of a clique's
    columns, added up over the cliques) exceed ``max_cells``.
    """
    names = _check_columns(columns)
    _check_count("max_cells", max_cells, 1)
    if len(sizes) != len(names):
        raise ValueError("there must be one size per column")
    for size in sizes:
        _check_count("a size", size, 1)
    position = {name: i for i, name in enumerate(names)}
    wanted = []
    for clique in cliques:
        members = tuple(clique)
        if not all(name in position for name in members):
            raise ValueError(f"a clique names a column that was not given: {members!r}")
        if len(set(members)) != len(members):
            raise ValueError(f"a clique names a column twice: {members!r}")
        if len(members) >= 2:
            wanted.append(tuple(sorted(members, key=position.__getitem__)))
    if not wanted:
        return ()

    try:
        import mbi
        from mbi.junction_tree import make_junction_tree, maximal_cliques
    except ImportError as error:
        raise _unavailable("mbi", error) from None

    domain = mbi.Domain(names, tuple(sizes))
    tree, _ = make_junction_tree(domain, wanted)
    found = {
        tuple(sorted(clique, key=position.__getitem__))
        for clique in maximal_cliques(tree)
        if len(clique) >= 2
    }
    result = tuple(sorted(found, key=lambda c: tuple(position[n] for n in c)))
    cells = sum(math.prod(sizes[position[n]] for n in clique) for clique in result)
    if cells > max_cells:
        raise ValueError(
            f"the maximal cliques hold {cells} cells, more than the {max_cells} a release may measure"
        )
    return result
