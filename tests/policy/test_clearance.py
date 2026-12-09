# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The clearance rules, one cell at a time: audience, clearance, classification and tier."""

from __future__ import annotations

import copy
import itertools
from typing import Any, Dict, Optional, Tuple

import pytest

from fluid_build.policy import clearance
from tests.policy import _consumers

pytestmark = pytest.mark.unit

FULL = ("full",)
COARSE = ("coarse",)
DISTORTED = ("distorted",)
BOTH = ("coarse", "distorted")
LEVELS = ("public", "internal", "confidential", "restricted")


def _one_table(classification: str, *, sensitive_column: bool) -> Dict[str, Any]:
    built = _consumers.contract([])
    built["exposes"] = [
        {
            "exposeId": "table",
            "kind": "table",
            "policy": {"classification": classification},
            "contract": {
                "schema": [
                    {"name": "a", "type": "string"},
                    {
                        "name": "b",
                        "type": "string",
                        **({"sensitivity": "confidential"} if sensitive_column else {}),
                    },
                ]
            },
        }
    ]
    return built


def _expected(
    audience: Optional[str],
    level: Optional[str],
    classification: str,
    sensitive_column: bool,
    tier: Optional[Tuple[str, ...]],
) -> Optional[str]:
    """The event the cell is refused with, or ``None`` when it is served (written out apart
    from the module, with numbers for levels)."""
    if audience is None and level is None:
        return None
    rank = {name: n for n, name in enumerate(LEVELS)}
    holds = sensitive_column or rank[classification] >= 2
    # no masking rule moves a column here, so a distorted tier alone moves none of the sensitive
    # ones: it protects a table only when the table holds none
    protected = tier is not None and ("coarse" in tier or ("distorted" in tier and not holds))
    if audience == "external" and classification == "restricted":
        return "consumer_restricted_never_leaves"
    peak = max(rank[classification], 2 if sensitive_column else 0)
    if protected:
        # a tier that lowers the table serves its most sensitive level one lower
        served = peak - 1 if peak >= 2 else rank[classification]
    else:
        # the tier serves the columns as measured: the most sensitive of them counts too
        served = peak
    if level is not None and served > rank[level]:
        return "consumer_above_clearance"
    if audience == "external" and not protected and holds:
        return "consumer_external_sensitive_full"
    return None


CELLS = list(
    itertools.product(
        (None, "internal", "external"),
        (None, *LEVELS),
        LEVELS,
        (False, True),
        (None, FULL, COARSE, DISTORTED, BOTH),
    )
)


@pytest.mark.parametrize(("audience", "level", "classification", "sensitive", "tier"), CELLS)
def test_every_cell_of_the_matrix(audience, level, classification, sensitive, tier):
    who = clearance.Consumer("someone", audience, level)
    decision = clearance.decide(
        _one_table(classification, sensitive_column=sensitive), who, ["table"], tier
    )
    event = _expected(audience, level, classification, sensitive, tier)
    assert decision.allowed is (event is None)
    assert decision.event == (event or "")


def _decide(name: str, expose_id: str, tier: Optional[Tuple[str, ...]]):
    built = _consumers.contract()
    return clearance.decide(built, clearance.consumer(built, name), [expose_id], tier)


def test_an_external_consumer_cleared_internal_is_refused_a_confidential_table_at_full():
    refused = _decide("partner_portal", "dues", FULL)
    assert not refused.allowed
    assert refused.event == "consumer_above_clearance"


def test_the_same_consumer_is_served_the_table_coarse():
    for tier in (COARSE, BOTH):
        assert _decide("partner_portal", "dues", tier).allowed


def test_a_refusal_names_the_tiers_that_would_be_served():
    assert _decide("partner_portal", "dues", FULL).allowed_tiers == ("coarse", "coarse,distorted")
    assert _decide("partner_portal", "members", FULL).allowed_tiers == ()


def test_a_refusal_holds_names_and_levels_only():
    text = _decide("partner_portal", "dues", FULL).reason
    assert "partner_portal" in text and "dues" in text and "internal" in text


def test_an_internal_table_without_a_sensitive_column_goes_to_an_external_consumer_at_full():
    assert _decide("partner_portal", "rooms", FULL).allowed
    assert _decide("partner_portal", "rooms", None).allowed


def test_an_internal_table_with_one_confidential_column_is_refused_at_full_to_an_external_one():
    refused = _decide("partner_portal", "lessons", FULL)
    assert not refused.allowed
    assert refused.event == "consumer_above_clearance"
    assert _decide("partner_portal", "lessons", COARSE).allowed


def test_a_confidential_table_is_refused_at_full_to_an_external_consumer_cleared_confidential():
    built = _consumers.contract(
        [{"name": "auditor", "type": "analysis", "audience": "external", "clearance": "restricted"}]
    )
    refused = clearance.decide(built, clearance.consumer(built, "auditor"), ["dues"], FULL)
    assert refused.event == "consumer_external_sensitive_full"


def test_a_restricted_table_never_goes_to_an_external_consumer():
    for tier in (None, FULL, COARSE, DISTORTED, BOTH):
        refused = _decide("partner_portal", "members", tier)
        assert refused.event == "consumer_restricted_never_leaves"


def test_a_restricted_table_goes_to_an_internal_consumer_cleared_restricted():
    assert _decide("audit_team", "members", FULL).allowed
    assert not _decide("front_desk", "members", FULL).allowed


def test_a_protected_tier_lowers_restricted_to_confidential_only():
    assert _decide("front_desk", "members", COARSE).allowed
    built = _consumers.contract(
        [{"name": "intern", "type": "analysis", "audience": "internal", "clearance": "internal"}]
    )
    assert not clearance.decide(
        built, clearance.consumer(built, "intern"), ["members"], BOTH
    ).allowed


# -- a distorted tier lowers a table only when it moves every sensitive column of it ---------------


def _served(built, name, expose_id, tier):
    return clearance.decide(built, clearance.consumer(built, name), [expose_id], tier)


def test_a_distorted_tier_that_leaves_a_sensitive_column_unmoved_does_not_lower_the_table():
    refused = _decide("partner_portal", "dues", DISTORTED)
    assert not refused.allowed
    assert refused.event == "consumer_above_clearance"
    assert "dues" in refused.reason and "region" in refused.reason
    assert refused.allowed_tiers == ("coarse", "coarse,distorted")
    for moved in ("amount", "paid_on", "club"):
        assert moved not in refused.reason.split("unmoved")[-1]


def test_the_refusal_for_an_internal_table_names_the_unmoved_column_and_no_value():
    built = _consumers.with_invoices(_consumers.contract(), total_from="fee")
    refused = _served(built, "partner_portal", "invoices", DISTORTED)
    assert refused.event == "consumer_above_clearance"
    assert "fee" in refused.reason and "total" in refused.reason
    assert "amount" not in refused.reason.split("unmoved")[-1]
    assert refused.allowed_tiers == ("coarse", "coarse,distorted")


def test_a_distorted_tier_that_moves_every_sensitive_column_lowers_the_table():
    built = _consumers.without_region(_consumers.contract())
    assert _served(built, "partner_portal", "dues", DISTORTED).allowed
    assert _served(built, "partner_portal", "dues", FULL).event == "consumer_above_clearance"


def test_a_derived_column_counts_as_moved_when_the_column_it_comes_from_is():
    built = _consumers.with_invoices(_consumers.contract(), total_from="amount")
    assert _served(built, "partner_portal", "invoices", DISTORTED).allowed


def test_a_derived_column_does_not_count_when_the_column_it_comes_from_is_not_moved():
    built = _consumers.with_invoices(_consumers.contract(), total_from="fee")
    assert not _served(built, "partner_portal", "invoices", DISTORTED).allowed
    assert _served(built, "partner_portal", "invoices", COARSE).allowed
    assert _served(built, "partner_portal", "invoices", BOTH).allowed


def test_a_derived_column_the_distortion_would_refuse_is_not_moved():
    built = _consumers.with_invoices(_consumers.contract(), total_from="amount")
    built["exposes"][-1]["contract"]["invariants"][0]["expr"] = "ROUND(amount * amount, 2)"
    assert not _served(built, "partner_portal", "invoices", DISTORTED).allowed


def test_deciding_needs_no_distortion_secret(monkeypatch):
    monkeypatch.delenv("FLUID_DISTORTION_SECRET", raising=False)
    built = _consumers.without_region(_consumers.contract())
    assert _served(built, "partner_portal", "dues", DISTORTED).allowed


def test_a_listed_exposeIds_bounds_the_consumer_and_an_absent_one_does_not():
    refused = _decide("newsletter", "dues", DISTORTED)
    assert refused.event == "consumer_expose_not_declared"
    assert _decide("newsletter", "clubs", None).allowed
    assert _decide("front_desk", "lessons", FULL).allowed


def test_a_consumer_that_states_neither_field_is_allowed_whatever_it_asks():
    for expose_id in ("dues", "clubs", "rooms", "lessons", "members"):
        assert _decide("legacy_board", expose_id, FULL).allowed


def test_labels_are_read_as_the_schema_spells_them():
    built = _consumers.contract(
        [{"name": "x", "type": "ml", "audience": "external", "clearance": "internal"}]
    )
    who = clearance.consumer(built, "x")
    assert (who.audience, who.clearance) == ("external", "internal")


def test_an_unknown_consumer_is_named_by_event():
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(_consumers.contract(), "nobody")
    assert raised.value.event == "consumer_unknown"


@pytest.mark.parametrize("name", ["", "Partner_Portal", "partner_portal ", "partner­portal"])
def test_a_name_is_matched_exactly(name):
    with pytest.raises(clearance.ClearanceError):
        clearance.consumer(_consumers.contract(), name)


def test_a_clearance_that_is_not_a_label_is_refused_by_consumer():
    built = _consumers.contract([{"name": "x", "type": "ml", "clearance": ["secret"]}])
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(built, "x")
    assert raised.value.event == "consumer_declaration_invalid"
    assert "secret" not in str(raised.value)


def test_a_classification_that_is_not_a_label_is_refused_by_event():
    built = _consumers.contract()
    built["exposes"][0]["policy"]["classification"] = "secret"
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.decide(built, clearance.consumer(built, "front_desk"), ["dues"], FULL)
    assert raised.value.event == "profile_classification_invalid"


# -- a name two entries carry, an id the contract does not hold once, an exposeIds not stated well --


def _gym_with_consumers(*entries: Dict[str, Any]) -> Dict[str, Any]:
    return _consumers.contract(list(entries))


def test_a_name_two_entries_carry_is_refused_by_event_whatever_their_order():
    bare = {"name": "partner_portal", "type": "application"}
    stated = {
        "name": "partner_portal",
        "type": "application",
        "audience": "external",
        "clearance": "internal",
    }
    for entries in ([bare, stated], [stated, bare], [stated, stated]):
        built = _gym_with_consumers(*entries)
        with pytest.raises(clearance.ClearanceError) as raised:
            clearance.consumer(built, "partner_portal")
        assert raised.value.event == "consumer_ambiguous"
        assert "partner_portal" in str(raised.value)
        assert "internal" not in str(raised.value) and "external" not in str(raised.value)


def test_a_name_one_entry_carries_is_still_found_beside_the_others():
    built = _gym_with_consumers(
        {"name": "a", "type": "ml"}, {"name": "b", "type": "ml", "clearance": "public"}
    )
    assert clearance.consumer(built, "b").clearance == "public"


def test_an_expose_id_the_contract_does_not_hold_is_refused_and_not_skipped():
    built = _consumers.contract()
    who = clearance.consumer(built, "front_desk")
    for asked in (["ghost"], ["dues", "ghost"], ["ghost", "dues"]):
        refused = clearance.decide(built, who, asked, FULL)
        assert not refused.allowed
        assert refused.event == "consumer_expose_unknown"
        assert "ghost" in refused.reason and "front_desk" in refused.reason


def test_an_empty_list_of_exposes_is_refused():
    built = _consumers.contract()
    refused = clearance.decide(built, clearance.consumer(built, "front_desk"), [], FULL)
    assert not refused.allowed and refused.event == "consumer_no_expose"


def test_an_expose_id_the_contract_holds_twice_is_refused():
    built = _consumers.contract()
    copy_of_members = copy.deepcopy(built["exposes"][-1])
    copy_of_members["policy"]["classification"] = "Public"
    built["exposes"].append(copy_of_members)
    for name in ("audit_team", "partner_portal", "front_desk"):
        refused = clearance.decide(built, clearance.consumer(built, name), ["members"], FULL)
        assert not refused.allowed
        assert refused.event == "consumer_expose_ambiguous"
        assert "members" in refused.reason and name in refused.reason


def test_a_consumer_that_states_neither_field_is_not_asked_about_the_ids():
    built = _consumers.contract()
    who = clearance.consumer(built, "legacy_board")
    assert clearance.decide(built, who, ["ghost"], FULL).allowed


@pytest.mark.parametrize("ids", ["clubs", {"clubs": 1}, ["clubs", 3], [None], 7, None])
def test_an_exposeIds_that_is_not_a_list_of_names_is_refused_like_a_bad_audience(ids):
    built = _gym_with_consumers(
        {"name": "x", "type": "ml", "audience": "internal", "exposeIds": ids}
    )
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(built, "x")
    assert raised.value.event == "consumer_declaration_invalid"
    assert "exposeIds" in str(raised.value)


def test_an_absent_exposeIds_means_every_expose_and_an_empty_one_means_none():
    built = _gym_with_consumers(
        {"name": "all", "type": "ml", "audience": "internal", "clearance": "restricted"},
        {
            "name": "none",
            "type": "ml",
            "audience": "internal",
            "clearance": "restricted",
            "exposeIds": [],
        },
    )
    every = clearance.consumer(built, "all")
    assert every.expose_ids is None
    nothing = clearance.consumer(built, "none")
    assert nothing.expose_ids == ()
    for expose_id in ("dues", "clubs", "rooms", "lessons", "members"):
        assert clearance.decide(built, every, [expose_id], FULL).allowed
        refused = clearance.decide(built, nothing, [expose_id], FULL)
        assert refused.event == "consumer_expose_not_declared"


# -- a derived column recomputed only where a condition holds is not moved in every row ------------


def _invoices(*arms: Dict[str, Any]) -> Dict[str, Any]:
    """The gym plus ``invoices`` with a ``status`` column and *arms* as the derives of ``total``."""
    built = _consumers.with_invoices(_consumers.contract(), total_from="amount")
    invoices = built["exposes"][-1]["contract"]
    invoices["schema"].append({"name": "status", "type": "enum('paid', 'open')"})
    invoices["invariants"] = [
        {"id": f"total_{n}", "derive": "total", "expr": "ROUND(amount * 12, 2)", **arm}
        for n, arm in enumerate(arms)
    ]
    return built


@pytest.mark.parametrize("when", ["status = 'paid'", "total > 1000", "1 = 2"])
def test_a_derived_column_under_a_when_is_not_moved_in_every_row(when):
    from fluid_build.profiler import distorted

    built = _invoices({"when": when})
    assert "total" not in distorted.reach(built, ["invoices"]).moved["invoices"]
    refused = _served(built, "partner_portal", "invoices", DISTORTED)
    assert not refused.allowed
    assert "total is recomputed only where a condition holds" in refused.reason
    assert "rows outside it keep their measured value" in refused.reason
    assert refused.allowed_tiers == ("coarse", "coarse,distorted")


def test_a_confidential_table_stays_above_a_clearance_when_its_derived_column_has_a_when():
    built = _consumers.without_region(_consumers.contract())
    dues = built["exposes"][0]["contract"]
    dues["schema"].append({"name": "total", "type": "decimal(12,2)", "sensitivity": "confidential"})
    dues["invariants"] = [
        {"id": "t", "derive": "total", "expr": "ROUND(amount * 12, 2)", "when": "1 = 2"}
    ]
    refused = _served(built, "partner_portal", "dues", DISTORTED)
    assert refused.event == "consumer_above_clearance"
    assert "total" in refused.reason
    dues["invariants"][0].pop("when")
    assert _served(built, "partner_portal", "dues", DISTORTED).allowed


def test_a_derived_column_with_an_arm_that_has_no_when_is_moved_in_every_row():
    from fluid_build.profiler import distorted

    built = _invoices({"when": "status = 'paid'"}, {})
    assert "total" in distorted.reach(built, ["invoices"]).moved["invoices"]
    assert _served(built, "partner_portal", "invoices", DISTORTED).allowed
    built = _invoices({})
    assert _served(built, "partner_portal", "invoices", DISTORTED).allowed


def test_a_column_derived_from_one_that_a_when_leaves_partly_unmoved_is_not_moved_either():
    from fluid_build.profiler import distorted

    built = _invoices({"when": "status = 'paid'"})
    invoices = built["exposes"][-1]["contract"]
    invoices["schema"].append(
        {"name": "grand_total", "type": "decimal(14,2)", "sensitivity": "confidential"}
    )
    invoices["invariants"].append(
        {"id": "grand", "derive": "grand_total", "expr": "ROUND(total * 2, 2)"}
    )
    moved = distorted.reach(built, ["invoices"]).moved["invoices"]
    assert "total" not in moved and "grand_total" not in moved
    refused = _served(built, "partner_portal", "invoices", DISTORTED)
    assert not refused.allowed
    assert "grand_total is derived from total, which is recomputed only where" in refused.reason
    assert "; total is recomputed only where a condition holds" in refused.reason
    assert "grand_total is recomputed" not in refused.reason


# -- moved is a property of the contract, whatever else is asked ------------------------------------


def _reached(built, *ids):
    from fluid_build.profiler import distorted

    return distorted.reach(built, list(ids))


@pytest.mark.parametrize("asked", [["club"], ["club", "dues"], ["dues", "club"]])
def test_a_sum_over_a_column_a_when_limits_is_refused_whatever_else_is_asked(asked):
    built = _consumers.with_dues_totals(when="status = 'paid'")
    refused = clearance.decide(built, clearance.consumer(built, "partner_portal"), asked, DISTORTED)
    assert not refused.allowed
    assert refused.event == "consumer_above_clearance"
    if asked == ["club"]:
        assert "dues_total" in refused.reason


def test_a_sum_over_a_column_with_no_when_is_served_whatever_else_is_asked():
    built = _consumers.with_dues_totals()
    who = clearance.consumer(built, "partner_portal")
    for asked in (["club"], ["club", "dues"], ["dues", "club"]):
        assert clearance.decide(built, who, asked, DISTORTED).allowed


def test_the_answer_for_a_table_does_not_change_with_what_else_is_asked():
    built = _consumers.with_dues_totals(when="status = 'paid'")
    alone = _reached(built, "club")
    together = _reached(built, "club", "dues")
    assert alone.moved["club"] == together.moved["club"] == set()
    assert alone.partial["club"] == together.partial["club"] == {"dues_total"}
    assert _reached(built, "dues").partial["dues"] == together.partial["dues"] == {"total"}


def test_a_sum_over_a_column_a_when_limits_is_partial_not_moved():
    built = _consumers.with_dues_totals(when="status = 'paid'")
    reached = _reached(built, "club", "dues")
    assert reached.partial["club"] == {"dues_total"}
    assert "dues_total" not in reached.moved["club"]
    assert reached.moved["dues"] == {"amount"}


def test_a_chain_across_two_tables_is_partial_at_every_step():
    built = _consumers.with_dues_totals(when="status = 'paid'", board=True)
    everything = ("dues", "club", "region_board")
    reached = _reached(built, *everything)
    assert reached.partial == {
        "dues": {"total"},
        "club": {"dues_total"},
        "region_board": {"total"},
    }
    assert reached.moved["club"] == reached.moved["region_board"] == set()
    for each in everything:
        assert _reached(built, each).partial[each] == reached.partial[each]
    who = clearance.consumer(built, "partner_portal")
    for each in everything:
        refused = clearance.decide(built, who, [each], DISTORTED)
        assert refused.event == "consumer_above_clearance", each


def test_a_chain_across_two_tables_with_no_when_anywhere_is_moved_at_every_step():
    built = _consumers.with_dues_totals(board=True)
    reached = _reached(built, "dues", "club", "region_board")
    assert reached.partial == {"dues": set(), "club": set(), "region_board": set()}
    assert reached.moved["club"] == {"dues_total"}
    assert reached.moved["region_board"] == {"total"}
    who = clearance.consumer(built, "partner_portal")
    for each in ("dues", "club", "region_board"):
        assert clearance.decide(built, who, [each], DISTORTED).allowed, each


def test_a_summary_over_a_partial_column_is_partial_even_though_its_own_arm_has_no_when():
    built = _consumers.with_dues_totals(when="status = 'paid'")
    club = built["exposes"][1]["contract"]["invariants"]
    assert "when" not in club[0]
    assert _reached(built, "club", "dues").partial["club"] == {"dues_total"}
    club[0]["aggregate"]["function"] = "max"
    assert _reached(built, "club", "dues").partial["club"] == {"dues_total"}


# -- a plan that cannot be built --------------------------------------------------------------------


def _unbuildable() -> Dict[str, Any]:
    built = _consumers.contract()
    built["exposes"][0]["policy"]["privacy"]["masking"][0]["params"] = {"factor": "x"}
    return built


def test_a_plan_that_cannot_be_built_moves_nothing_and_the_refusal_says_so():
    from fluid_build.profiler import distorted

    built = _unbuildable()
    assert distorted.reach(built, ["dues"]).moved == {"dues": set()}
    refused = _served(built, "partner_portal", "dues", DISTORTED)
    assert not refused.allowed
    assert "distortion plan cannot be built" in refused.reason
    assert "no distorted tier" in refused.reason
    assert "unmoved" not in refused.reason
    for ruled in ("amount", "paid_on", "club"):
        assert ruled not in refused.reason
    assert refused.allowed_tiers == ("coarse", "coarse,distorted")
    assert _served(built, "partner_portal", "dues", COARSE).allowed


# -- only the entry that carries the asked name is read ------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "other", "type": "ml", "audience": "sideways"},
        {"name": "other", "type": "ml", "clearance": 7},
        {"name": "other", "type": "ml", "audience": "internal", "exposeIds": "clubs"},
    ],
)
def test_a_malformed_other_entry_does_not_refuse_the_consumer_asked_for(bad):
    built = _gym_with_consumers({"name": "legacy_board", "type": "dashboard"}, bad)
    who = clearance.consumer(built, "legacy_board")
    assert who == clearance.Consumer("legacy_board")
    assert clearance.decide(built, who, ["dues"], FULL).allowed
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(built, "other")
    assert raised.value.event == "consumer_declaration_invalid"


def test_two_entries_with_the_asked_name_are_still_ambiguous_beside_a_malformed_one():
    built = _gym_with_consumers(
        {"name": "a", "type": "ml"},
        {"name": "a", "type": "ml"},
        {"name": "b", "type": "ml", "audience": "sideways"},
    )
    with pytest.raises(clearance.ClearanceError) as raised:
        clearance.consumer(built, "a")
    assert raised.value.event == "consumer_ambiguous"


# -- a classification or sensitivity that is not a word, on an expose that is not asked --------


def _board_that_is_badly_stated(kind):
    built = _consumers.with_dues_totals(board=True)
    board = built["exposes"][2]
    if kind == "class":
        board["policy"]["classification"] = "Secret"
    else:
        board["contract"]["schema"][-1]["sensitivity"] = "secret"
    return built


@pytest.mark.parametrize("kind", ["class", "sens"])
@pytest.mark.parametrize("tier", [None, COARSE, DISTORTED, BOTH])
def test_a_badly_stated_expose_that_is_not_asked_never_raises_out_of_decide(kind, tier):
    built = _board_that_is_badly_stated(kind)
    who = clearance.consumer(built, "partner_portal")
    answered = clearance.decide(built, who, ["dues"], tier)
    assert isinstance(answered, clearance.Decision)
    if tier == DISTORTED:
        assert not answered.allowed
        assert answered.event == "consumer_above_clearance"
    if tier in (COARSE, BOTH):
        assert answered.allowed


@pytest.mark.parametrize("kind", ["class", "sens"])
def test_a_badly_stated_expose_that_is_not_asked_leaves_the_answer_for_the_asked_one(kind):
    from fluid_build.profiler import distorted

    built = _board_that_is_badly_stated(kind)
    reached = distorted.reach(built, ["dues"])
    assert reached.moved["dues"] == {"amount"}


# -- the reason a column is only partly moved says what it is derived from ---------------------

_CONDITION = "which is recomputed only where a condition holds"
_KEPT = "so rows outside it keep their measured value"


def test_the_second_step_of_a_chain_says_it_is_derived_from_the_partial_column():
    built = _consumers.with_dues_totals(when="status = 'paid'", board=True)
    reached = _reached(built, "dues", "club", "region_board")
    assert (
        reached.why_partial("dues", "total")
        == f"total is recomputed only where a condition holds, {_KEPT}"
    )
    assert reached.why_partial("club", "dues_total") == (
        f"dues_total is derived from dues.total, {_CONDITION}, {_KEPT}"
    )
    assert reached.why_partial("region_board", "total") == (
        "total is derived from club.dues_total, which is derived from dues.total, "
        f"{_CONDITION}, {_KEPT}"
    )
    refused = _served(built, "partner_portal", "region_board", DISTORTED)
    assert not refused.allowed
    assert "; total is derived from club.dues_total, which is derived from dues.total" in (
        refused.reason
    )
    assert "total is recomputed only where" not in refused.reason


def test_an_arm_with_no_when_over_a_partial_column_says_it_is_derived_from_that_column():
    built = _consumers.with_dues_totals(when="status = 'paid'")
    club = built["exposes"][1]["contract"]
    club["schema"].append({"name": "open", "type": "boolean"})
    other = copy.deepcopy(club["invariants"][0])
    other["id"] = "dues_total_when_open"
    other["when"] = "open"
    club["invariants"].insert(0, other)
    reached = _reached(built, "club")
    assert reached.partial["club"] == {"dues_total"}
    assert reached.why_partial("club", "dues_total") == (
        f"dues_total is derived from dues.total, {_CONDITION}, {_KEPT}"
    )


# -- a derivation that cannot be stated is named, wherever it is --------------------------------


@pytest.mark.parametrize("kind", ["not_plain", "not_sensitive"])
def test_a_derivation_that_cannot_be_stated_is_named_where_no_derived_column_counts_as_moved(
    kind,
):
    built = _consumers.with_ledger(kind)
    refused = _served(built, "partner_portal", "dues", DISTORTED)
    assert not refused.allowed
    assert refused.reason.endswith(
        "(unmoved: total); the derivation of ledger.net cannot be stated, "
        "so no derived column counts as moved"
    )


def test_the_reason_is_not_given_for_a_column_that_is_not_derived():
    built = _consumers.with_ledger("not_plain")
    reached = _reached(built, "dues")
    assert reached.why_unstated("dues", "total") == (
        "the derivation of ledger.net cannot be stated, so no derived column counts as moved"
    )
    assert reached.why_unstated("dues", "amount") is None
    assert _reached(_consumers.with_dues_totals(), "dues").why_unstated("dues", "total") is None
