# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The statistics a profile measures across related tables, where the records are held.

Every world of :mod:`tests.profiler._duck_world` is profiled twice, every read held in DuckDB and
none, and the two documents must be byte-identical: whatever DuckDB counts is what the registry
forms from the values in Python, and whatever it cannot count exactly is formed in Python as
before. The tests also check that the held profile did count in DuckDB where it can, so the
equality says something about the counting.
"""

from __future__ import annotations

import itertools
import random
from collections import Counter
from typing import Any, List

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("flux_stats.rank_correlation")

from flux_stats.rank_correlation import kendall_s, spearman_a4  # noqa: E402

from fluid_build.profiler import _duck_declared, _duck_ranks, _duck_related, sources  # noqa: E402
from tests.profiler import _duck_world as world  # noqa: E402

pytestmark = pytest.mark.unit


def _cells(pairs):
    return [(x, y, count) for (x, y), count in Counter(pairs).items()]


def test_s_and_a4_from_cells_equal_the_registrys_over_every_small_data_set():
    for size in range(0, 5):
        for pairs in itertools.product(itertools.product(range(3), repeat=2), repeat=size):
            pairs = list(pairs)
            assert _duck_ranks.kendall_s_cells(_cells(pairs)) == kendall_s(pairs)
            assert _duck_ranks.spearman_a4_cells(_cells(pairs)) == spearman_a4(pairs)


def test_s_and_a4_from_cells_equal_the_registrys_over_random_data_sets():
    rng = random.Random(7)
    for _ in range(400):
        spread = rng.choice((1, 2, 5, 40, 10**6))
        pairs = [
            (rng.randint(-spread, spread), rng.randint(-spread, spread))
            for _ in range(rng.randint(0, 120))
        ]
        assert _duck_ranks.kendall_s_cells(_cells(pairs)) == kendall_s(pairs)
        assert _duck_ranks.spearman_a4_cells(_cells(pairs)) == spearman_a4(pairs)


#: What a held profile counts in DuckDB, each by the function that counts it.
_COUNTED = (
    (_duck_ranks, "pair_cells"),
    (_duck_related, "level_group"),
    (_duck_related, "bin_group"),
    (_duck_related, "link_group"),
    (_duck_related, "children"),
    (_duck_declared, "measure_grouped"),
    (_duck_declared, "_mean_groups"),
)


class _Spy:
    """What the held profile counted in DuckDB, and what it formed in Python instead."""

    def __init__(self, monkeypatch: Any) -> None:
        self.counted: Counter = Counter()
        self.listed: List[tuple] = []
        for module, name in _COUNTED:
            monkeypatch.setattr(module, name, self._spying(name, getattr(module, name)))

    def _spying(self, name: str, real: Any) -> Any:
        def spying(*args: Any, **kwargs: Any) -> Any:
            found = real(*args, **kwargs)
            if found is None:
                self.listed.append((name, args[1:3]))
            else:
                self.counted[name] += 1
            return found

        return spying


@pytest.mark.parametrize("shape", world.SHAPES)
def test_a_held_profile_writes_the_bytes_of_one_read_in_python(tmp_path, monkeypatch, shape):
    world.write_tables(tmp_path, members=240, seed=3, shape=shape)
    world.write_contract(tmp_path)
    listed = world.profile(monkeypatch, tmp_path, held=False)
    spy = _Spy(monkeypatch)
    held = world.profile(monkeypatch, tmp_path, held=True)
    assert not listed.startswith("exit"), listed
    assert held == listed
    # a request's means are a column's metrics, not a fidelity block's: no grid sum here
    assert set(spy.counted) == {name for _, name in _COUNTED} - {"_mean_groups"}, spy.counted
    if shape == "huge":
        # grid points past 128-bit integers: formed in Python, with the same bytes
        assert spy.listed and all(
            name == "pair_cells" and "big" in pair for name, pair in spy.listed
        ), spy.listed
    else:
        assert not spy.listed


def test_the_pair_counts_leave_nothing_in_the_working_directory(tmp_path, monkeypatch):
    work = tmp_path / "w"
    world.write_tables(work, members=40, seed=1)
    world.write_contract(work)
    before = sorted(path.name for path in work.iterdir())
    world.profile(monkeypatch, work, held=True)
    assert sorted(path.name for path in work.iterdir()) == before


def test_keys_read_alike_only_in_python_are_counted_there(tmp_path, monkeypatch):
    """A child key typed decimal(10,2) reaches a parent key typed INT where the registry reads the
    two equal; DuckDB compares them at different scales, so they are counted in Python."""
    world.write_tables(tmp_path, members=120, seed=4, shape=world.DECIMAL_KEYS)
    world.write_contract(tmp_path, {"locker": {"member_id": "decimal(10,2)"}})
    listed = world.profile(monkeypatch, tmp_path, held=False)
    spy = _Spy(monkeypatch)
    held = world.profile(monkeypatch, tmp_path, held=True)
    assert not listed.startswith("exit"), listed
    assert held == listed
    assert ("children", ("locker",)) not in spy.counted
    assert any(name in ("children", "link_group") for name, _ in spy.listed), spy.listed


def test_a_record_the_contract_refuses_is_refused_alike(tmp_path, monkeypatch, capsys):
    world.write_tables(tmp_path, members=120, seed=2, shape=world.REFUSED)
    world.write_contract(tmp_path)
    capsys.readouterr()
    listed = world.profile(monkeypatch, tmp_path, held=False)
    said_listed = capsys.readouterr()
    held = world.profile(monkeypatch, tmp_path, held=True)
    said_held = capsys.readouterr()
    assert listed.startswith("exit") and held == listed
    # what the profile says; stderr also carries a once-a-process note about the DuckDB release
    assert said_held.out == said_listed.out


@pytest.mark.parametrize("shape", ["plain", "nulls", "hall-nulls", "huge"])
def test_a_fidelity_block_held_writes_the_bytes_of_one_read_in_python(tmp_path, monkeypatch, shape):
    """A Simulation's block: means (their grid sums), histograms and quantiles, ungrouped and
    grouped by a column of the block, counted where the records are held."""
    world.write_bundle(tmp_path, rows=360, seed=6, shape=shape)
    listed = world.bundle_profile(monkeypatch, tmp_path, held=False)
    spy = _Spy(monkeypatch)
    held = world.bundle_profile(monkeypatch, tmp_path, held=True)
    assert not listed.startswith("exit"), listed
    assert held == listed
    assert spy.counted["_mean_groups"] and spy.counted["measure_grouped"], spy.counted
    if shape == "huge":
        # the grid sums of 'weight' would leave 128-bit integers: formed in Python
        assert {name for name, _ in spy.listed} == {"_mean_groups", "measure_grouped"}


@pytest.mark.parametrize("shape", ["plain", "nulls", "orphans", "ties"])
def test_a_small_read_beside_a_held_one_is_held_with_it(tmp_path, monkeypatch, shape):
    """Only the visits are many enough to be held; the members and lockers a relationship joins
    to them are held beside them, so their statistics are counted in DuckDB, with the bytes of a
    profile read in Python."""
    world.write_tables(tmp_path, members=240, seed=8, shape=shape)
    world.write_contract(tmp_path)
    listed = world.profile(monkeypatch, tmp_path, held=False)
    held_beside = []
    real = sources.held_beside

    def holding(read):
        found = real(read)
        held_beside.append(isinstance(found.values, sources.HeldColumns))
        return found

    monkeypatch.setattr(sources, "held_beside", holding)
    spy = _Spy(monkeypatch)
    held = world.profile(monkeypatch, tmp_path, held=True, hold_from=300)
    assert held == listed
    assert held_beside and all(held_beside)
    assert spy.counted["children"] == 2 and spy.counted["link_group"] == 2, spy.counted


def test_the_residues_of_a_mean_bound_its_sums_as_well():
    """A residue is below 10^s, whatever the value: twenty negative values of scale 37 leave
    residues near 10^37 each, whose sum passes 2^126 though every value is tiny."""
    from fluid_build.profiler import _duck_measure

    assert _duck_measure.sums_fit(20, 1, 0, 16, True)
    assert not _duck_measure.sums_fit(20, 1, 37, 16, True)
    assert _duck_measure.sums_fit(20, 1, 37, 16, False)  # no mean: no residue is summed
    assert not _duck_measure.sums_fit(2, 2**126, 0, 0, False)


def test_a_mean_whose_residues_would_leave_128_bit_integers_is_measured_in_python(
    tmp_path, monkeypatch
):
    """DuckDB 1.5 wraps a HUGEINT sum past its range without a word: such a mean must not be
    formed in DuckDB, or its check would read a wrapped total."""
    import duckdb

    from fluid_build.profiler import _duck_measure, disclosure, runner

    path = tmp_path / "tiny.parquet"
    con = duckdb.connect()
    try:
        # -0.000...00k, the digit k (1 to 9) the 37th after the point
        con.execute(
            "COPY (SELECT range AS a, ('-0.' || repeat('0', 36) || (1 + range % 9)::VARCHAR)"
            f"::DECIMAL(38,37) AS b FROM range(30)) TO '{path}'"
        )
    finally:
        con.close()
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", 0)
    read = sources.read_columns(str(path), ["a", "b"])
    assert isinstance(read.values, sources.HeldColumns)
    found = _duck_measure.summarise(
        read.values,
        [("a", "number"), ("b", "number")],
        levels=runner.DEFAULT_QUANTILE_LEVELS,
        fractional_bits=16,
        rule=disclosure.ACRO_DEFAULT,
        means=["b"],
    )
    assert "a" in found and "b" not in found


def _empty_held():
    """A held read of no column, on a sandboxed connection, to move relations beside."""
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    con.execute("CREATE TEMP TABLE fluid_profile_read AS SELECT 1 AS c0")
    return sources.HeldColumns(con, ["one"], {"one": "INTEGER"}, "test")


def test_a_relation_moved_beside_a_held_read_comes_back_exactly_and_in_order():
    held = _empty_held()
    rng = random.Random(3)
    size = 50_000
    numbers = [
        rng.choice([None, 0, -1, 2**63 - 1, -(2**63), rng.randint(-9, 9)]) for _ in range(size)
    ]
    texts = [rng.choice([None, "", "a", "trail ", "x\x00y", "\u00e9"]) for _ in range(size)]
    flags = [rng.choice([None, True, False]) for _ in range(size)]
    name = sources.hold_rows(held, ["HUGEINT", "VARCHAR", "BOOLEAN"], [numbers, texts, flags])
    rows = held.query(f"SELECT m0, m1, m2 FROM {name} ORDER BY rowid")
    assert rows == list(zip(numbers, texts, flags, strict=True))


@pytest.mark.parametrize(
    "kind, values",
    [
        ("HUGEINT", [2**64]),
        ("BIGINT", [True]),
        ("VARCHAR", [1]),
        ("VARCHAR", ["a\ud800b"]),  # a lone surrogate: no UTF-8 holds it
        ("BOOLEAN", [1]),
    ],
)
def test_a_value_that_does_not_fit_its_type_is_not_moved(kind, values):
    with pytest.raises(sources.NotMoved):
        sources.hold_rows(_empty_held(), [kind], [values])


def test_a_small_read_held_beside_keeps_its_records_in_order():
    rng = random.Random(4)
    size = 30_000
    read = sources.SourceColumns(
        "t",
        size,
        {
            "n": [rng.choice([None, 1, -(2**63), 2**63 - 1]) for _ in range(size)],
            "s": [rng.choice([None, "", "b", "\u00e9"]) for _ in range(size)],
            "f": [rng.choice([None, True, False]) for _ in range(size)],
        },
    )
    held = sources.held_beside(read).values
    assert isinstance(held, sources.HeldColumns)
    for name in ("n", "s", "f"):
        stored = held.query(f"SELECT {held.sql(name)} FROM fluid_profile_read ORDER BY rowid")
        assert [value for (value,) in stored] == read.values[name]


#: The most a move of :data:`MOVED_VALUES` key and count pairs may take. Measured at 0.06 s on
#: DuckDB 2.0 and 0.8 s on DuckDB 1.5; a list parameter of as many values took 116 s on 1.5.
MOVE_BUDGET_S = 10.0
MOVED_VALUES = 300_000


def test_moving_a_relation_of_300k_keys_stays_within_its_budget():
    """A relationship's keys and counts moved between two held reads: a regression to binding
    them as list parameters fails here on DuckDB 1.5, whichever DuckDB the test runs on."""
    import time

    held = _empty_held()
    keys = list(range(MOVED_VALUES))
    counts = [key % 7 for key in keys]
    started = time.perf_counter()
    name = sources.hold_rows(held, ["HUGEINT", "BIGINT"], [keys, counts])
    took = time.perf_counter() - started
    assert held.query(f"SELECT count(*), sum(m1) FROM {name}") == [(MOVED_VALUES, sum(counts))]
    assert took < MOVE_BUDGET_S, f"moved {MOVED_VALUES} pairs in {took:.1f} s"
