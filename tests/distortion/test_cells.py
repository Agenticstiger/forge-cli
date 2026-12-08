# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cell perturbation: unit keys, the cell key, the noise table, the noise and the audit."""

from __future__ import annotations

import decimal
import random
import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import List, Sequence

import pytest

from fluid_build.distortion import _cells
from fluid_build.distortion._cells import (
    AUDIT_FAILED,
    C_POS,
    DEFAULT_BASE,
    DOMINATED_SPREAD,
    NEGATIVE_UNIT,
    TABLE_ROWS,
    AuditCell,
    NoiseTable,
    audit,
    cell_key,
    has_room,
    negative_constant,
    negative_share,
    perturb_cell,
    reach,
    release_grouping,
    round_half_away,
    unit_key,
    validate_base,
)
from fluid_build.distortion._keys import DistortionKey
from fluid_build.profiler.disclosure import (
    ACRO_DEFAULT,
    CONCENTRATION,
    DOMINANCE_BY_ONE,
    DOMINANCE_BY_TWO,
    DisclosureRule,
    check_sum,
)

SECRET_A = b"club-secret-aaaaaaaaaaaaaaaaaaaaaaaaaaaa-01"
SECRET_B = b"club-secret-bbbbbbbbbbbbbbbbbbbbbbbbbbbb-02"
RULE = ACRO_DEFAULT
P = RULE.p


@pytest.fixture(scope="module")
def key_a() -> DistortionKey:
    return DistortionKey(SECRET_A)


@pytest.fixture(scope="module")
def key_b() -> DistortionKey:
    return DistortionKey(SECRET_B)


@pytest.fixture(scope="module")
def table_a(key_a: DistortionKey) -> NoiseTable:
    return NoiseTable(key_a)


@pytest.fixture(scope="module")
def table_b(key_b: DistortionKey) -> NoiseTable:
    return NoiseTable(key_b)


def _ck_with_sign(table: NoiseTable, positive: bool) -> int:
    for index in range(TABLE_ROWS):
        if (table.row(index << 52) > 0) == positive:
            return index << 52
    raise AssertionError("no row of that sign")


def _sign_of(table: NoiseTable, keys: Sequence[int]) -> int:
    """The sign of the cell ``""`` whose largest unit (950, in every test that uses this) is first."""
    uniform, _ = table.top_draw("", keys[0], 950, _cells.rule_text(RULE))
    return -1 if Fraction(uniform, 2**64) < negative_share(RULE, table) else 1


def _keys_with_sign(table: NoiseTable, sign: int, count: int, seed: int = 0) -> List[int]:
    """Unit keys whose first unit (the largest in the tests) draws ``sign`` in the cell ``""``."""
    rng = random.Random(seed)
    while True:
        keys = [rng.getrandbits(64) for _ in range(count)]
        if _sign_of(table, keys) == sign:
            return keys


def _keys(count: int, seed: int = 0) -> List[int]:
    rng = random.Random(seed)
    return [rng.getrandbits(64) for _ in range(count)]


def _ck_with_small_row(table: NoiseTable, skip: int = 0) -> int:
    order = sorted(range(TABLE_ROWS), key=lambda i: abs(table.rows[i]))
    return order[skip] << 52


# 1. unit keys


def test_unit_key_is_stable_per_secret_and_unit(key_a: DistortionKey, key_b: DistortionKey) -> None:
    first = unit_key(key_a, ("7",))
    assert first == unit_key(DistortionKey(SECRET_A), ("7",))
    assert 0 <= first < 2**64
    assert first != unit_key(key_b, ("7",))
    assert first != unit_key(key_a, ("8",))
    assert first != unit_key(key_a, ("7", "x"))


def test_a_unit_has_one_key_whatever_table_it_is_read_from(key_a: DistortionKey) -> None:
    import inspect

    assert list(inspect.signature(unit_key).parameters) == ["key", "unit_parts"]
    assert unit_key(key_a, ["7"]) == unit_key(key_a, ("7",))


# 2. cell key


def test_cell_key_ignores_order_and_sharding() -> None:
    rng = random.Random(5)
    keys = [rng.getrandbits(64) for _ in range(50)]
    whole = cell_key(keys)
    shuffled = keys[:]
    rng.shuffle(shuffled)
    assert cell_key(shuffled) == whole
    shards = [keys[:13], keys[13:30], keys[30:]]
    assert cell_key([cell_key(s) for s in shards]) == whole
    assert 0 <= whole < 2**64
    assert cell_key([2**64 - 1, 2]) == 1


# 3. the noise table


def test_table_has_exact_zero_sum_symmetry_and_a_hole(table_a: NoiseTable) -> None:
    rows = table_a.rows
    assert len(rows) == TABLE_ROWS == 4096
    assert sum(rows) == 0
    assert sorted(rows) == sorted(-v for v in rows)
    assert all(isinstance(v, Fraction) for v in rows)
    assert all(table_a.hole <= abs(v) <= 1 for v in rows)


def test_table_order_is_keyed(
    table_a: NoiseTable, table_b: NoiseTable, key_a: DistortionKey
) -> None:
    assert NoiseTable(key_a).rows == table_a.rows
    assert table_a.rows != table_b.rows
    assert sorted(table_a.rows) == sorted(table_b.rows)


def test_table_lookups_use_the_top_twelve_bits(table_a: NoiseTable) -> None:
    ck = (5 << 52) | 12345
    assert table_a.row(ck) == table_a.rows[5]
    uniform, magnitude = table_a.top_draw("harbor", 9, 950)
    assert 0 <= uniform < 2**64
    assert magnitude in {abs(each) for each in table_a.rows}
    assert table_a.top_draw("harbor", 9, 950) == (uniform, magnitude)
    assert table_a.top_draw("hill", 9, 950) != (uniform, magnitude)
    assert table_a.top_draw("harbor", 3, 950) != (uniform, magnitude)
    assert table_a.top_draw("harbor", 9, 1000) != (uniform, magnitude)
    assert table_a.top_draw("harbor", 9, Fraction(950)) == (uniform, magnitude)
    assert table_a.mean_magnitude == sum(abs(each) for each in table_a.rows) / TABLE_ROWS


def test_a_dominated_cell_draws_afresh_when_its_largest_units_total_changes(
    table_a: NoiseTable,
) -> None:
    """The largest unit knows its own change: one more booking of 50 must not keep the draw."""
    before = [Fraction(950), Fraction(14)] + [Fraction(9)] * 9
    after = [Fraction(1000), *before[1:]]
    moved = 0
    for seed in range(64):
        keys = _keys(11, seed)
        one = perturb_cell(before, table_a, 0, RULE, DEFAULT_BASE, 2, keys, "g")
        again = perturb_cell(before, table_a, 0, RULE, DEFAULT_BASE, 2, keys, "g")
        two = perturb_cell(after, table_a, 0, RULE, DEFAULT_BASE, 2, keys, "g")
        assert one == again
        factor_one = (Fraction(one.value) - sum(before)) / (950 * P)
        factor_two = (Fraction(two.value) - sum(after)) / (1000 * P)
        moved += factor_one != factor_two
    assert moved >= 60


def test_a_dominated_cell_keeps_its_draw_when_another_unit_changes(table_a: NoiseTable) -> None:
    keys = _keys(11, 3)
    before = [Fraction(950), Fraction(14)] + [Fraction(9)] * 9
    after = [Fraction(950), Fraction(14), Fraction(20)] + [Fraction(9)] * 8
    one = perturb_cell(before, table_a, 0, RULE, DEFAULT_BASE, 2, keys, "g")
    two = perturb_cell(after, table_a, 0, RULE, DEFAULT_BASE, 2, keys, "g")
    assert Fraction(one.value) - sum(before) == Fraction(two.value) - sum(after)


def test_a_dominated_cells_draw_is_keyed_on_the_rule(table_a: NoiseTable) -> None:
    other = DisclosureRule(**{**RULE.__dict__, "p_ratio": "0.11"})
    assert _cells.rule_text(RULE) != _cells.rule_text(other)
    assert table_a.top_draw("g", 9, 950, _cells.rule_text(RULE)) != table_a.top_draw(
        "g", 9, 950, _cells.rule_text(other)
    )
    totals = [Fraction(950), Fraction(14)] + [Fraction(9)] * 9
    agree = 0
    for seed in range(64):
        keys = _keys(11, seed)
        one = perturb_cell(totals, table_a, 0, RULE, DEFAULT_BASE, 2, keys, "g")
        again = perturb_cell(totals, table_a, 0, RULE, DEFAULT_BASE, 2, keys, "g")
        two = perturb_cell(totals, table_a, 0, other, DEFAULT_BASE, 2, keys, "g")
        assert one.sign != 0 and one == again
        agree += one.sign == two.sign
    # the signs of two releases under two rules are two draws, not one
    assert 0 < agree < 64


def _with(p: str, k: str, n: int) -> DisclosureRule:
    return DisclosureRule(**{**RULE.__dict__, "p_ratio": p, "dominance_k": k, "dominance_n": n})


def test_each_part_of_the_rule_text_moves_the_text_and_the_draw(table_a: NoiseTable) -> None:
    base = _with("0.1", "0.8", 2)
    others = {
        "the dominance share only": _with("0.1", "0.7", 2),
        "the dominance count only": _with("0.1", "0.8", 3),
        "the p-ratio only": _with("0.2", "0.8", 2),
        # run together without separators, these two would be one text
        "a split that reads alike": _with("0.01", "1", 2),
    }
    swapped = (_with("0.1", "0", 12), _with("0.01", "1", 2))
    assert _cells.rule_text(swapped[0]) != _cells.rule_text(swapped[1])
    assert table_a.top_draw("g", 9, 950, _cells.rule_text(swapped[0])) != table_a.top_draw(
        "g", 9, 950, _cells.rule_text(swapped[1])
    )
    for name, other in others.items():
        assert _cells.rule_text(base) != _cells.rule_text(other), name
        assert table_a.top_draw("g", 9, 950, _cells.rule_text(base)) != table_a.top_draw(
            "g", 9, 950, _cells.rule_text(other)
        ), name


def test_distinct_rules_give_distinct_texts_and_draws(table_a: NoiseTable) -> None:
    ratios = ["0", "0.01", "0.1", "0.12", "0.5", "1"]
    counts = [1, 2, 3, 12, 21]
    rules = {(p, k, n): _with(p, k, n) for p in ratios for k in ratios for n in counts}
    texts = {each: _cells.rule_text(rule) for each, rule in rules.items()}
    assert len(set(texts.values())) == len(rules)
    draws = {table_a.top_draw("g", 9, 950, text) for text in texts.values()}
    assert len(draws) == len(rules)


def test_a_plain_cell_is_perturbed_by_the_contracts_base_share(table_a: NoiseTable) -> None:
    totals = [Fraction(10 + n) for n in range(12)]
    x1, total = max(totals), sum(totals, Fraction(0))
    assert check_sum(totals, RULE).published
    for index in (0, 100, 3000):
        ck = index << 52
        for base in ("0.5", "0.1", "0.25"):
            found = perturb_cell(totals, table_a, ck, RULE, base, 2)
            expected = round_half_away(total + x1 * Fraction(base) * table_a.row(ck), 2)
            assert found.value == expected and not found.withheld
    # a wider base moves the same cell further than the narrower one does
    ck = _ck_with_sign(table_a, True)
    narrow = perturb_cell(totals, table_a, ck, RULE, "0.1", 2).value
    wide = perturb_cell(totals, table_a, ck, RULE, "0.5", 2).value
    assert wide is not None and narrow is not None
    assert abs(Fraction(str(wide)) - total) > abs(Fraction(str(narrow)) - total)


# 4. consistency


def test_same_units_get_the_same_noise_in_two_statistics(
    key_a: DistortionKey, table_a: NoiseTable
) -> None:
    units = [unit_key(key_a, (str(i),)) for i in range(12)]
    totals = [100, 90, 80, 70, 60, 55, 50, 45, 40, 35, 30, 25]
    one = perturb_cell(totals, table_a, cell_key(units), RULE, DEFAULT_BASE, 0, units)
    two = perturb_cell(totals, table_a, cell_key(reversed(units)), RULE, DEFAULT_BASE, 0, units)
    assert one == two
    other = unit_key(key_a, ("99",))
    assert cell_key([*units, other]) != cell_key(units)


# 5. non-dominated noise is bounded


def test_non_dominated_noise_is_within_the_base_share(table_a: NoiseTable) -> None:
    totals = [Fraction(100 + i) for i in range(15)]
    total = sum(totals)
    x1 = max(totals)
    seen = set()
    for index in range(0, TABLE_ROWS, 64):
        result = perturb_cell(totals, table_a, index << 52, RULE, DEFAULT_BASE, 6)
        assert not result.withheld
        noise = Fraction(result.value) - total
        assert abs(noise) <= Fraction(DEFAULT_BASE) * x1 + Fraction(1, 10**6)
        seen.add(noise > 0)
    assert seen == {True, False}


# 6. dominated cells

BIG = [950, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5]


@pytest.mark.parametrize("sign", [1, -1])
def test_dominated_cell_clears_the_direct_check_for_both_signs(
    table_a: NoiseTable, sign: int
) -> None:
    x1, x2 = 950, 14
    for seed in range(40):
        keys = _keys_with_sign(table_a, sign, len(BIG), seed)
        result = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 0, keys)
        assert not result.withheld and result.sign == sign
        assert abs(Fraction(result.value) - x2 - x1) >= P * x1 - 1
        assert (result.value > sum(BIG)) == (sign > 0)


@pytest.mark.parametrize("sign", [1, -1])
def test_dominated_noise_has_no_rest_term_and_the_stated_magnitude(
    table_a: NoiseTable, sign: int
) -> None:
    assert DOMINATED_SPREAD == Fraction(3, 2) and C_POS == 2
    assert negative_constant(RULE) == Fraction(29, 9)
    x1 = 950
    total = sum(BIG)
    constant = C_POS if sign > 0 else negative_constant(RULE)
    low, high = constant, constant + DOMINATED_SPREAD
    seen = set()
    for seed in range(60):
        keys = _keys_with_sign(table_a, sign, len(BIG), seed)
        res = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 6, keys)
        noise = Fraction(res.value) - total
        assert noise * sign > 0
        share = abs(noise) / (P * x1)
        assert low - Fraction(1, 10**4) <= share <= high + Fraction(1, 10**4)
        seen.add(share)
    assert len(seen) > 20


def test_the_sign_is_unbiased_and_the_noise_has_mean_zero(table_a: NoiseTable) -> None:
    q = negative_share(RULE, table_a)
    assert 0 < q < 1
    spread = DOMINATED_SPREAD * table_a.mean_magnitude
    assert (1 - q) * (C_POS + spread) == q * (negative_constant(RULE) + spread)
    rng = random.Random(11)
    x1 = 950
    scores: List[float] = []
    negatives = 0
    count = 3000
    for _ in range(count):
        keys = [rng.getrandbits(64) for _ in BIG]
        res = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 6, keys)
        noise = Fraction(res.value) - sum(BIG)
        scores.append(float(noise / x1))
        negatives += res.sign < 0
    mean = sum(scores) / count
    spread_of = (sum((each - mean) ** 2 for each in scores) / (count - 1)) ** 0.5
    assert abs(mean) < 4 * spread_of / count**0.5
    assert abs(negatives / count - float(q)) < 0.03


def test_a_dominated_cells_draw_is_keyed_on_its_group_and_its_largest_unit_only(
    table_a: NoiseTable,
) -> None:
    keys = _keys(len(BIG), 3)
    base = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 6, keys, "harbor")
    noise = Fraction(base.value) - sum(BIG)
    # a small unit comes: another cell key and another unit, the same largest unit
    more_keys = [*keys, 12345]
    more = perturb_cell(
        [*BIG, 4], table_a, cell_key(more_keys), RULE, DEFAULT_BASE, 6, more_keys, "harbor"
    )
    assert Fraction(more.value) - (sum(BIG) + 4) == noise
    # a small unit goes, and another key replaces another small unit
    swapped = [*keys[:5], 777, *keys[6:]]
    other = perturb_cell(BIG, table_a, cell_key(swapped), RULE, DEFAULT_BASE, 6, swapped, "harbor")
    assert Fraction(other.value) - sum(BIG) == noise
    # the order the units come in changes nothing
    order = list(range(len(BIG)))
    random.Random(1).shuffle(order)
    shuffled = perturb_cell(
        [BIG[i] for i in order], table_a, cell_key(keys), RULE, DEFAULT_BASE, 6,
        [keys[i] for i in order], "harbor",
    )  # fmt: skip
    assert Fraction(shuffled.value) - sum(BIG) == noise
    # a change of the largest unit draws again
    changed = [777, *keys[1:]]
    moved = perturb_cell(BIG, table_a, cell_key(changed), RULE, DEFAULT_BASE, 6, changed, "harbor")
    assert Fraction(moved.value) - sum(BIG) != noise


def test_a_churning_second_largest_unit_does_not_move_a_dominated_cells_draw(
    table_a: NoiseTable,
) -> None:
    """A club that takes a new id each run and becomes the second largest redraws nothing."""
    keys = _keys(len(BIG), 4)
    base = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 6, keys, "harbor")
    noise = Fraction(base.value) - sum(BIG)
    rng = random.Random(5)
    for second in (9, 40, 400):
        totals = [BIG[0], second, *BIG[2:]]
        for _ in range(20):
            fresh = [keys[0], rng.getrandbits(64), *keys[2:]]
            res = perturb_cell(
                totals, table_a, cell_key(fresh), RULE, DEFAULT_BASE, 6, fresh, "harbor"
            )
            assert not res.withheld
            moved = Fraction(res.value) - sum(totals)
            # the same sign and the same magnitude row: the noise is the same multiple of p * x1
            assert moved == noise


def test_two_cells_that_share_their_two_largest_units_draw_independently(
    table_a: NoiseTable,
) -> None:
    keys = _keys(len(BIG), 6)
    noise = {}
    for name in ("harbor", "hill", "grove", "quay", "park", "ridge", "orchard", "meadow"):
        res = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 9, keys, name)
        noise[name] = Fraction(res.value) - sum(BIG)
    assert len(set(noise.values())) == len(noise)
    # the same group draws the same, whatever the cell is called in another run
    again = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 9, keys, "harbor")
    assert Fraction(again.value) - sum(BIG) == noise["harbor"]
    # and the one cell of the whole records is a group of its own
    whole = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 9, keys)
    assert Fraction(whole.value) - sum(BIG) not in noise.values()


def test_a_dominated_cell_needs_the_keys_of_its_units(table_a: NoiseTable) -> None:
    with pytest.raises(ValueError):
        perturb_cell(BIG, table_a, 5 << 52, RULE, DEFAULT_BASE, 0)
    with pytest.raises(ValueError):
        perturb_cell(BIG, table_a, 5 << 52, RULE, DEFAULT_BASE, 0, [1, 2])


def test_a_rule_without_room_for_the_noise_withholds_a_dominated_cell(
    table_a: NoiseTable,
) -> None:
    from dataclasses import replace

    wide = replace(RULE, p_ratio="0.30")
    assert has_room(RULE) and not has_room(wide)
    keys = _keys(len(BIG), 9)
    res = perturb_cell(BIG, table_a, cell_key(keys), wide, DEFAULT_BASE, 0, keys)
    assert res.withheld and res.reason == AUDIT_FAILED


def _dominated_inversions(rule: DisclosureRule, table: NoiseTable, seeds: int) -> List[bool]:
    """Whether the inversion of each of *seeds* dominated cells under *rule* is ``p * x1`` wide."""
    totals = [Fraction(10**6), Fraction(10**3)] + [Fraction(100)] * 10
    found: List[bool] = []
    for seed in range(seeds):
        keys = _keys(len(totals), seed)
        released = perturb_cell(totals, table, 0, rule, DEFAULT_BASE, 8, keys, f"g{seed}")
        assert not released.withheld and released.sign != 0
        x1, x2, rest, dominated = _cells._measure(totals, rule)
        assert dominated
        cell = AuditCell(Fraction(released.value), x1, x2, True, rest, released.sign)
        found.append(_cells._inversion_clears(cell, rule, table.span))
    return found


def test_a_rule_that_leaves_room_never_fails_the_width_check_for_either_sign(
    table_a: NoiseTable,
) -> None:
    accepted = [
        _with(f"0.{each:02d}", k, n)
        for each in range(1, 31)
        for k in ("0.8", "0.9", "0.99")
        for n in (1, 2, 3)
        if has_room(_with(f"0.{each:02d}", k, n))
    ]
    assert any(rule.p == Fraction(11, 100) for rule in accepted)
    assert not any(rule.p >= Fraction(12, 100) for rule in accepted)
    for rule in accepted:
        assert all(_dominated_inversions(rule, table_a, 120)), rule
    # both signs were drawn
    signs = {
        perturb_cell(
            [Fraction(10**6), Fraction(10**3)] + [Fraction(100)] * 10,
            table_a, 0, accepted[0], DEFAULT_BASE, 8, _keys(12, seed), f"g{seed}",
        ).sign
        for seed in range(40)
    }  # fmt: skip
    assert signs == {1, -1}


@pytest.mark.parametrize(
    "rule", [_with("0.25", "0.99", 1), _with("0.15", "0.99", 1), _with("0.12", "0.9", 2)]
)
def test_a_rule_the_width_check_would_send_back_is_refused_before_a_read(
    table_a: NoiseTable, rule: DisclosureRule, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not has_room(rule)
    assert has_room(RULE)
    # the noise itself fits under the cell for such a rule (the room the check used to ask for)
    assert 1 - rule.p * (negative_constant(rule) + DOMINATED_SPREAD) > 0
    # and the refusal is for a reason: with the gate open, some of its cells fail the width check
    monkeypatch.setattr(_cells, "has_room", lambda *_args, **_kwargs: True)
    assert not all(_dominated_inversions(rule, table_a, 120))


def test_the_room_of_a_rule_is_the_same_for_every_secret(
    table_a: NoiseTable, table_b: NoiseTable
) -> None:
    assert table_a.span == table_b.span == _cells.table_span()
    for rule in (RULE, _with("0.11", "0.9", 2), _with("0.12", "0.9", 2)):
        assert has_room(rule) == has_room(rule, table_a.span) == has_room(rule, table_b.span)


def _inversion_intervals(table: NoiseTable, count: int = 6000) -> dict:
    """What an attacker who knows the mechanism, the sign, ``rest`` and ``x2`` gets, by sign.

    The attacker's range of ``(released - x2 - rest) / x1`` for a sign is the range the
    mechanism itself reaches; it is read off many draws. Each draw's interval is the set of
    ``x1`` that agree with its released figure somewhere in that range.
    """
    x1, x2 = 950, 14
    rest = sum(BIG) - x1 - x2
    rng = random.Random(77)
    drawn: dict = {1: [], -1: []}
    for _ in range(count):
        keys = [rng.getrandbits(64) for _ in BIG]
        res = perturb_cell(BIG, table, cell_key(keys), RULE, DEFAULT_BASE, 9, keys)
        sign = 1 if Fraction(res.value) > sum(BIG) else -1
        drawn[sign].append(Fraction(res.value) - x2 - rest)
    found = {}
    for sign, observed in drawn.items():
        low, high = min(observed) / x1, max(observed) / x1
        found[sign] = [(y / high, y / low) for y in observed]
    return found


def test_knowing_the_sign_and_the_rest_leaves_x1_within_an_interval_of_p_x1_or_more(
    table_a: NoiseTable,
) -> None:
    found = _inversion_intervals(table_a)
    assert len(found[1]) > 1000 and len(found[-1]) > 1000
    for intervals in found.values():
        for lo, hi in intervals:
            assert lo <= 950 <= hi
            assert hi - lo >= P * 950 * Fraction(97, 100)


# 7. empty, zero, negative, small, two-value


def test_empty_and_all_zero_cells_get_no_noise(table_a: NoiseTable) -> None:
    for totals in ([], [0, 0, 0]):
        result = perturb_cell(totals, table_a, 123 << 52, RULE, DEFAULT_BASE, 2)
        assert not result.withheld
        assert result.value == 0


def test_negative_unit_is_withheld_with_a_named_reason(table_a: NoiseTable) -> None:
    result = perturb_cell([10, 20, -1] + [30] * 10, table_a, 1 << 52, RULE, DEFAULT_BASE, 0)
    assert result.withheld
    assert result.value is None
    assert result.reason == NEGATIVE_UNIT


def test_small_and_two_value_cells_stay_withheld(table_a: NoiseTable) -> None:
    small = perturb_cell([10, 20, 30], table_a, 1 << 52, RULE, DEFAULT_BASE, 0)
    assert small.withheld and small.value is None
    two_valued = perturb_cell([5] * 6 + [9] * 6, table_a, 1 << 52, RULE, DEFAULT_BASE, 0)
    assert two_valued.withheld and two_valued.value is None


# 8. rounding


def test_rounding_is_half_away_from_zero_on_the_scale() -> None:
    assert round_half_away(Fraction(5, 2), 0) == 3
    assert round_half_away(Fraction(-5, 2), 0) == -3
    assert round_half_away(Fraction(125, 1000), 2) == Decimal("0.13")
    assert round_half_away(Fraction(-125, 1000), 2) == Decimal("-0.13")
    assert round_half_away(Fraction(7, 3), 2) == Decimal("2.33")
    assert isinstance(round_half_away(Fraction(7, 3), 0), int)


def _expected(value: Fraction, scale: int) -> Fraction:
    """``value`` rounded half away from zero to ``scale`` places, by integer arithmetic alone."""
    scaled = abs(value) * 10**scale
    whole = (2 * scaled.numerator + scaled.denominator) // (2 * scaled.denominator)
    return Fraction(-whole if value < 0 else whole, 10**scale)


@pytest.mark.parametrize("prec", [None, 5, 28, 100])
@pytest.mark.parametrize(
    ("scale", "digits"),
    [(2, 36), (18, 12), (18, 19), (30, 7), (38, 0), (38, 1), (6, 31), (0, 38)],
)
@pytest.mark.parametrize("sign", [1, -1])
def test_rounding_is_exact_at_every_scale_and_magnitude_whatever_the_callers_context(
    scale: int, digits: int, sign: int, prec: int | None
) -> None:
    value = sign * (Fraction(10) ** digits + Fraction(12345, 7) + Fraction(1, 3))
    with decimal.localcontext() as ctx:
        if prec is not None:
            ctx.prec = prec
        got = round_half_away(value, scale)
    assert Fraction(got) == _expected(value, scale)
    if scale:
        assert isinstance(got, Decimal) and got.as_tuple().exponent == -scale


def _scaled_regions(shift: int) -> list:
    factor = Fraction(10) ** shift
    return [(ck, [t * factor for t in totals], keys, name) for ck, totals, keys, name in _regions()]


@pytest.mark.parametrize("prec", [None, 6])
@pytest.mark.parametrize(("scale", "shift"), [(18, 9), (18, 16), (30, 4), (38, -2)])
def test_a_grouping_at_a_large_scale_adds_up_exactly_whatever_the_callers_context(
    table_a: NoiseTable, scale: int, shift: int, prec: int | None
) -> None:
    cells = _regions() if shift == 0 else _scaled_regions(max(shift, 0))
    if shift < 0:
        cells = [
            (ck, [Fraction(t, 10**-shift) for t in totals], keys, name)
            for ck, totals, keys, name in _regions()
        ]
    with decimal.localcontext() as ctx:
        if prec is not None:
            ctx.prec = prec
        out = release_grouping(cells, table_a, RULE, DEFAULT_BASE, scale)
    assert not out.withheld and out.total is not None
    on_scale = Fraction(1, 10**scale)
    for value in out.values:
        assert Fraction(value) % on_scale == 0
        assert isinstance(value, Decimal) and value.as_tuple().exponent == -scale
    assert Fraction(out.total) == sum((Fraction(v) for v in out.values), Fraction(0))
    assert out.total_audit is not None and out.total_audit.released == Fraction(out.total)
    assert audit(out.cells, out.total_audit, RULE, (), table_a.span) is None


def test_result_is_an_int_on_scale_zero_and_a_decimal_otherwise(table_a: NoiseTable) -> None:
    totals = [Decimal("100.10") + i for i in range(14)]
    whole = perturb_cell(totals, table_a, 9 << 52, RULE, DEFAULT_BASE, 0)
    cents = perturb_cell(totals, table_a, 9 << 52, RULE, DEFAULT_BASE, 2)
    assert type(whole.value) is int
    assert isinstance(cents.value, Decimal)
    assert cents.value == cents.value.quantize(Decimal("0.01"))


# 9. the audit


def _cell(released: str, x1: int, x2: int, dominated: bool = True) -> AuditCell:
    return AuditCell(Fraction(released), Fraction(x1), Fraction(x2), dominated)


def test_audit_direct_check_passes_and_fails() -> None:
    cells = [_cell("1100", 950, 5), _cell("400", 40, 30, dominated=False)]
    total = AuditCell(Fraction(1500), Fraction(0), Fraction(0), False)
    assert audit(cells, total, RULE) is None
    too_close = [_cell("960", 950, 5), cells[1]]
    total = AuditCell(Fraction(1360), Fraction(0), Fraction(0), False)
    assert audit(too_close, total, RULE) == AUDIT_FAILED


def test_audit_differencing_failure_falls_back_with_the_reason() -> None:
    cells = [_cell("1100", 950, 5), _cell("400", 40, 30, dominated=False)]
    # The cell passes on its own, but the total minus the other cell sits on x1 + x2.
    total = AuditCell(Fraction(955 + 400), Fraction(0), Fraction(0), False)
    assert audit(cells, total, RULE) == AUDIT_FAILED
    assert AUDIT_FAILED.startswith("perturbation did not clear the audit")
    assert "every sum of the column is withheld" in AUDIT_FAILED


def test_audit_additivity_is_exact() -> None:
    cells = [_cell("1100", 500, 20), _cell("1100", 500, 20)]
    exact = AuditCell(Fraction(2200), Fraction(0), Fraction(0), False)
    assert audit(cells, exact, RULE) is None
    for off in (1, -1):
        total = AuditCell(Fraction(2200 + off), Fraction(0), Fraction(0), False)
        assert audit(cells, total, RULE) == AUDIT_FAILED


def test_audit_differences_against_another_grouping_total() -> None:
    cells = [_cell("1100", 950, 5), _cell("400", 40, 30, dominated=False)]
    total = AuditCell(Fraction(1500), Fraction(0), Fraction(0), False)
    # An accurate second grouping: its sum is the true total, 950 + 5 + 400 = 1355 here.
    assert audit(cells, total, RULE, other_totals=[Fraction(1355)]) == AUDIT_FAILED
    assert audit(cells, total, RULE, other_totals=[Fraction(1500)]) is None
    assert audit(cells, total, RULE, other_totals=[Fraction(1500), Fraction(1355)]) == AUDIT_FAILED


def _dominated(released: str, sign: int) -> AuditCell:
    return AuditCell(Fraction(released), Fraction(950), Fraction(14), True, Fraction(81), sign)


def test_audit_refuses_a_cell_whose_inversion_interval_is_narrower_than_p_x1() -> None:
    total = AuditCell(Fraction(0), Fraction(0), Fraction(0), False)
    # released - x2 - rest = 100: far from x1 for the direct check, yet x1 is pinned to within
    # a few units by knowing the sign, which the width check refuses.
    narrow = _dominated("195", 1)
    assert abs(narrow.released - narrow.x2 - narrow.x1) >= P * narrow.x1
    total = AuditCell(narrow.released, Fraction(0), Fraction(0), False)
    assert audit([narrow], total, RULE) == AUDIT_FAILED
    # the same figure with no sign known is not checked for width
    unsigned = AuditCell(narrow.released, narrow.x1, narrow.x2, True, narrow.rest)
    assert audit([unsigned], total, RULE) is None


@pytest.mark.parametrize("sign", [1, -1])
def test_audit_passes_every_released_dominated_cell_of_either_sign(
    table_a: NoiseTable, sign: int
) -> None:
    for seed in range(60):
        keys = _keys_with_sign(table_a, sign, len(BIG), 500 + seed)
        out = release_grouping([(cell_key(keys), BIG, keys, "")], table_a, RULE, DEFAULT_BASE, 2)
        assert not out.withheld and out.total_audit is not None
        assert out.cells[0].sign == sign
        assert out.cells[0].rest == sum(BIG) - 950 - 14
        assert audit(out.cells, out.total_audit, RULE, span=table_a.span) is None


def test_the_sign_is_not_in_the_text_of_a_cell(table_a: NoiseTable) -> None:
    keys = _keys(len(BIG), 2)
    res = perturb_cell(BIG, table_a, cell_key(keys), RULE, DEFAULT_BASE, 0, keys)
    assert "sign" not in repr(res)
    assert "sign" not in repr(_dominated("195", -1))


def test_parameters_may_widen_never_narrow() -> None:
    assert validate_base(DEFAULT_BASE) == Fraction(DEFAULT_BASE)
    assert validate_base("0.2") == Fraction(1, 5)
    with pytest.raises(ValueError):
        validate_base("0.05")
    with pytest.raises(ValueError):
        validate_base("1.5")
    assert not hasattr(_cells, "validate_tolerance")
    assert not hasattr(_cells, "DEFAULT_TOLERANCE")


# 10. a grouping released as one


def _regions() -> list:
    mid = [100 + 3 * i for i in range(14)]
    low = [60 + i for i in range(12)]
    return [
        (2 << 52, BIG, _keys(len(BIG), 1), "harbor"),
        (9 << 52, mid, _keys(len(mid), 2), "hill"),
        (40 << 52, low, _keys(len(low), 3), "grove"),
    ]


def test_grouping_total_is_the_exact_sum_of_the_released_cells(table_a: NoiseTable) -> None:
    out = release_grouping(_regions(), table_a, RULE, DEFAULT_BASE, 2)
    assert not out.withheld and out.reason == ""
    assert len(out.cells) == len(out.values) == 3
    assert out.total == sum(out.values, Decimal(0))
    assert isinstance(out.total, Decimal)
    assert out.total_audit is not None and out.total_audit.released == Fraction(out.total)
    assert [c.released for c in out.cells] == [Fraction(v) for v in out.values]
    assert out.cells[0].dominated and out.cells[0].x1 == 950 and out.cells[0].x2 == 14
    assert not out.cells[1].dominated
    every = [t for _, ts, _, _ in _regions() for t in ts]
    assert out.total_audit.x1 == max(every)
    assert out.total_audit.x2 == sorted(every)[-2]


def test_grouping_differencing_equals_the_direct_check(table_a: NoiseTable) -> None:
    out = release_grouping(_regions(), table_a, RULE, DEFAULT_BASE, 0)
    assert not out.withheld
    assert audit(out.cells, out.total_audit, RULE) is None
    cell_sum = sum((c.released for c in out.cells), Fraction(0))
    for cell in out.cells:
        if not cell.dominated:
            continue
        direct = abs(cell.released - cell.x2 - cell.x1)
        diff = abs(out.total_audit.released - (cell_sum - cell.released) - cell.x2 - cell.x1)
        assert direct == diff
        assert direct >= P * cell.x1 - 1


def test_grouping_with_a_small_cell_falls_back_whole(table_a: NoiseTable) -> None:
    cells = [*_regions(), (77 << 52, [10, 20, 30], _keys(3, 4), "quay")]
    out = release_grouping(cells, table_a, RULE, DEFAULT_BASE, 0)
    assert out.withheld
    assert out.reason == _cells._COUNT_CELL
    assert out.values == () and out.cells == ()
    assert out.total is None and out.total_audit is None


def test_grouping_with_a_negative_unit_names_that_reason(table_a: NoiseTable) -> None:
    cells = [*_regions(), (5 << 52, [10, -1] + [30] * 10, _keys(12, 5), "park")]
    out = release_grouping(cells, table_a, RULE, DEFAULT_BASE, 0)
    assert out.withheld and out.reason == NEGATIVE_UNIT and out.total is None


def test_an_accurate_size_band_grouping_sends_the_regions_back_to_suppression(
    table_a: NoiseTable,
) -> None:
    top = 950
    north_small = [14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4]
    south = [800 + 15 * i for i in range(12)]
    east = [100 + 2 * i for i in range(12)]
    west = [40 + i for i in range(12)]
    regions = [
        (1 << 52, [top, *north_small], _keys_with_sign(table_a, 1, 12), ""),
        (_ck_with_small_row(table_a, 0), south, _keys(12, 1), "south"),
        (_ck_with_small_row(table_a, 1), east, _keys(12, 2), "east"),
        (_ck_with_small_row(table_a, 2), west, _keys(12, 3), "west"),
    ]
    bands = [
        (_ck_with_small_row(table_a, 3), [top, *south]),
        (_ck_with_small_row(table_a, 4), east),
        (_ck_with_small_row(table_a, 5), west),
        (_ck_with_small_row(table_a, 6), north_small),
    ]
    grouped = release_grouping(regions, table_a, RULE, DEFAULT_BASE, 0)
    assert not grouped.withheld and grouped.cells[0].dominated
    assert grouped.total_audit is not None
    assert audit(grouped.cells, grouped.total_audit, RULE) is None
    released = []
    for ck, units in bands:
        band = perturb_cell(units, table_a, ck, RULE, DEFAULT_BASE, 0, _keys(len(units), ck))
        assert not band.withheld and band.value is not None
        released.append(band.value)
    band_sum = sum(released)
    true_total = sum(sum(u) for _, u, _, _ in regions)
    assert abs(band_sum - true_total) < P * top
    failed = audit(grouped.cells, grouped.total_audit, RULE, other_totals=[Fraction(band_sum)])
    assert failed == AUDIT_FAILED


# nothing secret in text


def test_no_secret_or_table_value_in_repr_or_errors(
    key_a: DistortionKey, table_a: NoiseTable
) -> None:
    result = perturb_cell([10] * 11, table_a, 3 << 52, RULE, DEFAULT_BASE, 0)
    shown = " ".join([repr(table_a), str(table_a), repr(result), repr(AuditCell(1, 1, 1, True))])
    assert SECRET_A.decode() not in shown
    assert not re.search(r"\d\.\d{6,}", shown)
    for sample in (table_a.rows[0], table_a.rows[1]):
        assert str(sample) not in shown
    with pytest.raises(ValueError) as caught:
        validate_base("0.01")
    assert SECRET_A.decode() not in str(caught.value)


def test_module_text_avoids_the_banned_wording() -> None:
    text = Path(_cells.__file__).read_text(encoding="utf-8")
    lowered = text.lower()
    assert "differential" not in lowered
    assert "privacy budget" not in lowered
    assert not re.search(r"\bDP\b", text)
    assert "free" + "ze" not in lowered
    assert chr(0x2013) not in text and chr(0x2014) not in text


def test_audit_checks_a_dominated_total_directly() -> None:
    cells = [_cell("500", 40, 30, dominated=False), _cell("470", 45, 35, dominated=False)]
    # One club holds most of the whole: the total is dominated even when no region is.
    near = AuditCell(Fraction(970), Fraction(900), Fraction(70), True)
    assert audit(cells, near, RULE) == AUDIT_FAILED
    cells = [_cell("600", 40, 30, dominated=False), _cell("470", 45, 35, dominated=False)]
    far = AuditCell(Fraction(1070), Fraction(900), Fraction(70), True)
    assert audit(cells, far, RULE) is None


# a unit that spans two cells counts once in the total


def test_a_unit_spanning_two_cells_counts_once_in_the_total(table_a: NoiseTable) -> None:
    others = [10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]
    first = (1 << 52, [60, *others], _keys(13, 6), "harbor")
    second = (9 << 52, [60, *others], _keys(13, 7), "hill")
    merged = [120, *[2 * each for each in others]]
    joined = release_grouping([first, second], table_a, RULE, DEFAULT_BASE, 0, total_units=merged)
    assert not joined.withheld and joined.total_audit is not None
    assert joined.total_audit.x1 == 120
    assert joined.total_audit.x2 == 42
    apart = release_grouping([first, second], table_a, RULE, DEFAULT_BASE, 0)
    assert apart.total_audit is not None
    assert apart.total_audit.x1 == 60
    assert joined.values == apart.values
    assert joined.total == apart.total


# the bound on what a dominated cell holds below its two largest units


def _rule(n: int, k: str, p: str) -> DisclosureRule:
    return DisclosureRule("r", 3, True, 1, n, k, p)


def _cell_of_units(rng: random.Random, n: int) -> List[int]:
    """Units of every shape: heavy tailed, ``n`` of one size over a tail, a few near ties."""
    shape = rng.randrange(3)
    count = rng.randint(3, 9)
    if shape == 0:
        return [int(10 ** rng.uniform(0, 4)) + 1 for _ in range(count)]
    if shape == 1:
        big = rng.randint(50, 1000)
        tail = [rng.randint(1, max(2, big // rng.randint(2, 40))) for _ in range(count)]
        return [big] * min(n, count) + tail
    base = rng.randint(100, 1000)
    return [base - rng.randint(0, 30) for _ in range(min(n, count))] + [
        rng.randint(1, 8) for _ in range(rng.randint(1, 4))
    ]


@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_reach_bounds_rest_over_x1_in_every_cell_the_rule_flags(n: int) -> None:
    rng = random.Random(1000 + n)
    flagged = 0
    for k in ("0.3", "0.5", "0.7", "0.9", "0.99"):
        for p in ("0.01", "0.1", "0.3", "0.9"):
            rule = _rule(n, k, p)
            bound = reach(rule)
            for _ in range(400):
                totals = _cell_of_units(rng, n)
                if check_sum(totals, rule).status not in (
                    DOMINANCE_BY_ONE,
                    DOMINANCE_BY_TWO,
                    CONCENTRATION,
                ):
                    continue
                ranked = sorted(totals, reverse=True)
                flagged += 1
                assert Fraction(sum(ranked) - ranked[0] - ranked[1], ranked[0]) <= bound, (
                    totals,
                    n,
                    k,
                    p,
                )
    assert flagged > 500


def test_reach_is_nearly_reached_by_units_of_one_size() -> None:
    rule = _rule(4, "0.5", "0.1")
    assert reach(rule) == 6
    cell = [100, 100, 100, 100, 99, 98, 97, 96]
    assert check_sum(cell, rule).status == CONCENTRATION
    ratio = Fraction(sum(cell) - 200, 100)
    assert Fraction(58, 10) <= ratio <= reach(rule)


@pytest.mark.parametrize(("k", "p"), [("0", "0.1"), ("0.9", "0"), ("0", "0")])
def test_a_rule_with_a_share_or_ratio_of_zero_has_no_room_and_no_bound(k: str, p: str) -> None:
    rule = _rule(2, k, p)
    assert not has_room(rule)
    with pytest.raises(ValueError):
        reach(rule)


# the width of the inversion on the table's own range


def _brute_width_per_unit(table: NoiseTable, sign: int) -> Fraction:
    """The width of the interval of x1 for a figure Y of 1, over every magnitude the table holds."""
    constant = negative_constant(RULE) if sign < 0 else C_POS
    divisors = [
        1 + sign * P * (constant + DOMINATED_SPREAD * magnitude)
        for magnitude in {abs(each) for each in table.rows}
    ]
    return max(1 / each for each in divisors) - min(1 / each for each in divisors)


@pytest.mark.parametrize("sign", [1, -1])
def test_the_inversion_check_flips_where_a_brute_force_interval_reaches_p_x1(
    table_a: NoiseTable, sign: int
) -> None:
    x1, x2, rest = Fraction(950), Fraction(14), Fraction(81)
    boundary = P * x1 / _brute_width_per_unit(table_a, sign)
    for factor, clears in ((Fraction(1001, 1000), True), (Fraction(999, 1000), False)):
        released = boundary * factor + x2 + rest
        cell = AuditCell(released, x1, x2, True, rest, sign)
        assert _cells._inversion_clears(cell, RULE, table_a.span) is clears
    assert table_a.span == (
        min(abs(each) for each in table_a.rows),
        max(abs(each) for each in table_a.rows),
    )
