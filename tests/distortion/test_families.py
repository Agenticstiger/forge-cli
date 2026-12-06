# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Families: the columns a contract's rules relate share one parameter."""

from __future__ import annotations

import pytest

from fluid_build.distortion import _families as fam
from tests.distortion import _gym


def _req(expose, column, kind, named=None):
    return fam.Request(expose=expose, column=column, kind=kind, named=named)


class TestDerivedFamilies:
    def test_scale_family_follows_derives_and_summaries_across_exposes(self):
        got = fam.resolve(_gym.CONTRACT, [_req("dues", "amount", fam.SCALE)])
        family = got[("dues", "amount")]
        assert family.kind == fam.SCALE
        assert {m.label for m in family.members} == {
            "dues.amount",
            "dues.months",
            "dues.total",
            "club.dues_total",
        }
        assert family.label == "club.dues_total"
        assert family.named is None

    def test_shift_family_follows_checks_through_links(self):
        got = fam.resolve(_gym.CONTRACT, [_req("dues", "paid_on", fam.SHIFT)])
        family = got[("dues", "paid_on")]
        assert {m.label for m in family.members} == {
            "dues.paid_on",
            "dues.period_start",
            "account.joined_on",
            "club.opened_on",
        }
        assert family.label == "account.joined_on"

    def test_a_column_no_rule_relates_is_its_own_family(self):
        got = fam.resolve(_gym.CONTRACT, [_req("account", "plan_tier", fam.PERMUTE)])
        family = got[("account", "plan_tier")]
        assert {m.label for m in family.members} == {"account.plan_tier"}
        assert family.label == "account.plan_tier"

    def test_relationship_columns_join_one_family(self):
        doc = _gym.contract()
        account = _gym.expose(doc, "account")
        dues = _gym.expose(doc, "dues")
        dues["contract"]["schema"].append({"name": "tier", "type": "enum('basic','plus')"})
        account["semantics"]["relationships"].append(
            {"name": "tiers", "to": "dues", "fromColumns": ["plan_tier"], "toColumns": ["tier"]}
        )
        got = fam.resolve(doc, [_req("account", "plan_tier", fam.PERMUTE)])
        assert {m.label for m in got[("account", "plan_tier")].members} == {
            "account.plan_tier",
            "dues.tier",
        }

    def test_types_do_not_mix_in_one_family(self):
        doc = _gym.contract()
        _gym.expose(doc, "dues")["contract"]["invariants"].append(
            {"id": "mixed", "check": "amount > 0 OR paid_on > period_start"}
        )
        got = fam.resolve(
            doc, [_req("dues", "amount", fam.SCALE), _req("dues", "paid_on", fam.SHIFT)]
        )
        assert "dues.paid_on" not in {m.label for m in got[("dues", "amount")].members}
        assert "dues.amount" not in {m.label for m in got[("dues", "paid_on")].members}


class TestNamedFamilies:
    def test_a_name_labels_the_family(self):
        got = fam.resolve(_gym.CONTRACT, [_req("dues", "amount", fam.SCALE, "money")])
        assert got[("dues", "amount")].label == "money"
        assert got[("dues", "amount")].named == "money"

    def test_one_name_ties_unrelated_columns(self):
        got = fam.resolve(
            _gym.CONTRACT,
            [
                _req("dues", "paid_on", fam.SHIFT, "calendar"),
                _req("club", "opened_on", fam.SHIFT, "calendar"),
                _req("account", "plan_tier", fam.PERMUTE, "calendar"),
            ],
        )
        assert got[("dues", "paid_on")].key == got[("club", "opened_on")].key
        # the same name under another kind is another family
        assert got[("account", "plan_tier")].key != got[("dues", "paid_on")].key

    def test_two_names_in_one_family_are_refused(self):
        with pytest.raises(fam.FamilyConflict) as err:
            fam.resolve(
                _gym.CONTRACT,
                [
                    _req("dues", "amount", fam.SCALE, "money"),
                    _req("club", "dues_total", fam.SCALE, "totals"),
                ],
            )
        text = str(err.value)
        assert "money" in text and "totals" in text and "dues_total_from_dues" in text

    def test_named_and_derived_keys_never_collide(self):
        got = fam.resolve(
            _gym.CONTRACT,
            [
                _req("dues", "amount", fam.SCALE),
                _req("account", "plan_tier", fam.PERMUTE, "club_dues_total"),
            ],
        )
        assert got[("dues", "amount")].key != got[("account", "plan_tier")].key


class TestRefusals:
    def test_kind_must_fit_the_column_type(self):
        with pytest.raises(fam.FamilyConflict):
            fam.resolve(_gym.CONTRACT, [_req("dues", "paid_on", fam.SCALE)])

    def test_unknown_column_is_refused(self):
        with pytest.raises(fam.FamilyConflict):
            fam.resolve(_gym.CONTRACT, [_req("dues", "no_such_column", fam.SCALE)])
