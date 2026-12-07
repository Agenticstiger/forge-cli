# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Plan-time refusals, dates that move together, bands that never narrow, stable family keys,
and no ratio of two columns that shows a factor."""

from __future__ import annotations

from decimal import Decimal

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners._masking import MaskingPolicyError, masking_rules  # noqa: E402
from fluid_build.distortion import _apply, _draws, _families, _keys  # noqa: E402
from tests.distortion import _gym, _world  # noqa: E402

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}


@pytest.fixture
def con():
    c = duckdb.connect()
    _world.load(c)
    yield c
    c.close()


def _plan(doc=None, **kw):
    return _apply.DistortionPlan.build(doc or _world.contract(), environ=ENV, **kw)


class TestStaticRefusals:
    def test_a_check_that_relates_a_distorted_date_to_an_undistorted_one_refuses(self):
        with pytest.raises(_apply.DistortionRefused, match="paid_after_joining|joined_after"):
            _plan(_world.contract(shift_all=False))

    def test_the_refusal_names_the_invariant_and_the_column_to_distort(self):
        with pytest.raises(_apply.DistortionRefused) as raised:
            _plan(_world.contract(shift_all=False))
        text = str(raised.value)
        assert "invariant " in text and "shift rule" in text and "params.family" in text

    def test_a_derive_is_recomputed_so_an_unscaled_rate_feeding_a_total_is_fine(self, con):
        # dues.months is an input of the derived total and is itself in the amount's family
        assert _plan() is not None

    def test_permute_refuses_a_column_a_rule_compares_with_a_text_literal(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["contract"]["invariants"].append(
            {"id": "basic_is_cheap", "check": "plan_tier = 'basic'"}
        )
        with pytest.raises(_apply.DistortionRefused, match="basic_is_cheap"):
            _plan(doc)

    def test_permute_refuses_a_column_a_rule_compares_by_order(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["contract"]["invariants"].append(
            {"id": "tier_order", "check": "plan_tier < 'plus'"}
        )
        with pytest.raises(_apply.DistortionRefused, match="tier_order"):
            _plan(doc)

    def test_permute_refuses_an_in_list_of_literals(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["contract"]["invariants"].append(
            {"id": "tier_list", "check": "plan_tier IN ('basic', 'plus')"}
        )
        with pytest.raises(_apply.DistortionRefused, match="tier_list"):
            _plan(doc)

    def test_columns_of_one_permute_family_must_declare_the_same_levels(self):
        doc = _world.contract()
        account = _gym.expose(doc, "account")
        account["contract"]["schema"].append(
            {"name": "other_tier", "type": "enum('basic','plus')", "required": False}
        )
        account["policy"]["privacy"]["masking"].append(
            {"column": "other_tier", "strategy": "permute", "params": {"family": "tiers"}}
        )
        account["policy"]["privacy"]["masking"][0]["params"] = {"family": "tiers"}
        with pytest.raises(_apply.DistortionRefused, match="account.other_tier"):
            _plan(doc)


class TestDatesMoveTogether:
    def test_every_date_of_an_expose_moves_by_the_same_offset(self, con):
        out = _world.distort(con, _plan())
        source = {d[0]: d for d in _world.DUES}
        for row in out["dues"]:
            before = source[row[0]]
            assert (row[4] - before[4]).days == (row[3] - before[3]).days != 0

    def test_a_contributor_has_one_offset_for_all_its_dates_and_tables(self, con):
        out = _world.distort(con, _plan())
        offsets = {}
        for row in out["dues"]:
            before = next(d for d in _world.DUES if d[0] == row[0])
            offsets.setdefault(row[2], set()).add((row[4] - before[4]).days)
        assert all(len(days) == 1 for days in offsets.values())
        for row in out["club"]:
            club = next(c for c in _world.CLUBS if c[0] == row[0])
            assert {(row[2] - club[2]).days} == offsets[row[0]]
        for row in out["account"]:
            account = next(a for a in _world.ACCOUNTS if a[0] == row[0])
            assert {(row[2] - account[2]).days} == offsets[row[1]]

    def test_a_shift_family_spanning_exposes_with_and_without_a_contributor_refuses(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["policy"]["privacy"].pop("contributorKey")
        with pytest.raises(_apply.DistortionRefused, match="contributorKey"):
            _plan(doc)

    def test_a_non_shifted_date_expose_is_listed_among_the_columns_the_plan_moved(self):
        plan = _plan()
        moved = plan.columns("dues")
        assert moved["period_start"][0] == "shift" and moved["paid_on"][0] == "shift"


class TestBandsNeverNarrow:
    @pytest.mark.parametrize(
        "strategy, params, ok",
        [
            ("scale", {"minPercent": 14, "maxPercent": 15}, False),
            ("scale", {"minPercent": 14.99, "maxPercent": 25}, True),
            ("scale", {"minPercent": 5, "maxPercent": 14}, False),
            ("scale", {"minPercent": 5, "maxPercent": 15}, True),
            ("scale", {"minPercent": 10, "maxPercent": 20}, True),
            ("scale", {"minPercent": 10, "maxPercent": 19}, False),
            ("shift", {"minDays": 59, "maxDays": 60}, False),
            ("shift", {"minDays": 3, "maxDays": 59}, False),
            ("shift", {"minDays": 3, "maxDays": 60}, True),
            ("shift", {"minDays": 10, "maxDays": 67}, True),
            ("shift", {"minDays": 10, "maxDays": 66}, False),
        ],
    )
    def test_the_spread_stays_at_least_the_default(self, strategy, params, ok):
        expose = {
            "policy": {
                "privacy": {"masking": [{"column": "x", "strategy": strategy, "params": params}]}
            }
        }
        if ok:
            (rule,) = masking_rules(expose)
            assert rule.band[1] - rule.band[0] >= (10 if strategy == "scale" else 57)
        else:
            with pytest.raises(MaskingPolicyError, match="never narrow"):
                masking_rules(expose)


class TestFamilyKeys:
    def test_a_rule_elsewhere_does_not_re_key_a_family(self):
        base = _families.resolve(
            _gym.CONTRACT, [_families.Request("dues", "amount", _families.SCALE)]
        )[("dues", "amount")]
        more = _families.resolve(
            _gym.CONTRACT,
            [
                _families.Request("dues", "amount", _families.SCALE),
                _families.Request("account", "plan_tier", _families.PERMUTE),
            ],
        )[("dues", "amount")]
        assert more.key == base.key and more.label == base.label == "dues.amount"

    def test_an_undistorted_member_that_sorts_first_does_not_re_key_it(self):
        # club.dues_total sorts before dues.amount and is a member, but carries no rule
        got = _families.resolve(
            _gym.CONTRACT, [_families.Request("dues", "amount", _families.SCALE)]
        )
        family = got[("dues", "amount")]
        assert "club.dues_total" in {m.label for m in family.members}
        assert family.label == "dues.amount"


class TestNoRatioShowsAFactor:
    def test_no_pair_of_numeric_columns_divides_to_a_scale_factor(self, con):
        plan = _plan()
        out = _world.distort(con, plan)
        target = plan.targets[("dues", "amount")]
        key = _keys.read_key(_keys.SecretSource(), environ=ENV)
        factors = {
            _draws.scale_factor(
                key,
                target.family.key,
                contributor=plan.contributor_parts((club,)),
                band=target.scale_band(),
            )
            for club, _r, _d in _world.CLUBS
        } | {_draws.scale_factor(key, target.family.key, band=target.scale_band())}
        names = {
            "club": ["club_id", None, None, "dues_total"],
            "dues": ["dues_id", "account_id", "club_id", None, None, "amount", "months", "total"],
            "account": ["account_id", "club_id", None, None],
        }
        for expose, rows in out.items():
            columns = [i for i, name in enumerate(names[expose]) if name is not None]
            for a in columns:
                for b in columns:
                    if a == b:
                        continue
                    pairs = [(r[a], r[b]) for r in rows if r[b] not in (0, None)]
                    if len(pairs) < 2:
                        continue
                    ratios = [Decimal(x) / Decimal(y) for x, y in pairs]
                    for f in factors:
                        for candidate in (Decimal(f), 1 / Decimal(f)):
                            assert not all(abs(q - candidate) < Decimal("0.002") for q in ratios), (
                                expose,
                                names[expose][a],
                                names[expose][b],
                            )

    def test_a_scaled_column_and_the_one_a_check_ties_to_it_do_not_keep_a_true_value(self):
        doc = _world.contract()
        dues = _gym.expose(doc, "dues")
        dues["contract"]["schema"].append({"name": "cap", "type": "DECIMAL(10,2)"})
        dues["contract"]["invariants"].append({"id": "within_cap", "check": "amount <= cap"})
        with pytest.raises(_apply.DistortionRefused, match="within_cap"):
            _plan(doc)


class TestCompanions:
    def test_a_summary_and_its_rows_travel_together(self):
        plan = _plan()
        assert "club" in plan.companions("dues") and "dues" in plan.companions("club")

    def test_an_exposes_date_family_pulls_in_the_exposes_it_spans(self):
        assert {"club", "account"} <= _plan().companions("dues")


class TestSafeMessage:
    def test_an_engine_message_keeps_the_column_and_reason_only(self):
        exc = Exception(
            "Invalid Input Error: dues.amount: the distorted value does not fit the column's type"
            "\nLINE 1: SELECT 9999999999 * 1072345678"
        )
        assert _apply.safe_message(exc) == (
            "dues.amount: the distorted value does not fit the column's type"
        )

    def test_any_other_engine_message_shows_its_class_only(self):
        text = _apply.safe_message(
            ValueError("Overflow in multiplication of INT64 (9 * 1072345678)")
        )
        assert "1072345678" not in text and "ValueError" in text

    def test_a_refusal_of_this_package_is_kept(self):
        assert _apply.safe_message(_apply.DistortionRefused("a rule of dues")) == "a rule of dues"


class TestBandDecimalPlaces:
    @staticmethod
    def _rules(params):
        expose = {
            "policy": {
                "privacy": {"masking": [{"column": "x", "strategy": "scale", "params": params}]}
            }
        }
        return masking_rules(expose)

    @pytest.mark.parametrize(
        "params",
        [
            {"minPercent": 12.3456789012, "maxPercent": 40},
            {"minPercent": 5, "maxPercent": 99.99999999999},
            {"minPercent": 5, "maxPercent": 99.99999999},
        ],
    )
    def test_a_bound_finer_than_a_factor_can_hold_is_refused_by_name(self, params):
        with pytest.raises(MaskingPolicyError, match="decimal places"):
            self._rules(params)

    def test_a_bound_a_factor_can_hold_is_accepted(self):
        (rule,) = self._rules({"minPercent": 12.3456789, "maxPercent": 99.9999999})
        assert rule.band[1] < 100
