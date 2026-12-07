# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A private release that splits its budget by the weights of a request or of the data owner.

The weights name classes of statistics (PROFILE-REQUEST-SPEC section 9). Each class of the noisy
statistics a release plans receives its weight's share of rho, floored to 12 places, and divides
it among its statistics and the selection that serves it as a total without weights is divided.
The parts and the selections never add up to more than rho.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from fractions import Fraction
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import pytest

from fluid_build.profiler.dp import follow_release as fr
from fluid_build.profiler.dp import release
from fluid_build.profiler.dp.release import ReleaseRefused
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _follow_data as fd
from tests.profiler.dp import _gym_data as gym
from tests.profiler.dp import _release_run as run

pytestmark = pytest.mark.unit

F = Fraction
REQUEST_URL_1_4_0 = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-4-0/FluxProfileRequest.json"
)
#: The classes the rich request of the accounts asks something of.
ASKED = ("cliques", "columns", "linked", "rankCorrelations", "relationships")


def _event(call: Any) -> ReleaseRefused:
    with pytest.raises(ReleaseRefused) as info:
        call()
    return info.value


def _weighted(document: Mapping[str, Any], weights: Mapping[str, int]) -> Dict[str, Any]:
    found = json.loads(json.dumps(document))
    found["_schemaURL"] = REQUEST_URL_1_4_0
    found["weights"] = dict(weights)
    return found


def _accounts_request(
    weights: Optional[Mapping[str, int]] = None, *, account_cliques: bool = False
) -> Any:
    document = fd.request_document(rich=True)
    if account_cliques:
        document["tables"]["account"]["cliqueColumns"] = ["segment", "age"]
    if weights is not None:
        document = _weighted(document, weights)
    return FakeBackend().read_request(json.dumps(document), name="follows.request")


def _accounts_plan(
    weights: Optional[release.Weights] = None, *, rho: str = "1", account_cliques: bool = False
) -> fr.FollowReleasePlan:
    backend = FakeBackend()
    return fd.plan(
        backend,
        asked=_accounts_request(account_cliques=account_cliques),
        rho=rho,
        weights=weights,
    )


def _owner(pairs: Mapping[str, int]) -> release.Weights:
    return release.Weights("owner", tuple(sorted(pairs.items())))


def _follow_shares(
    plan: fr.FollowReleasePlan, cliques: Mapping[str, Sequence[Sequence[str]]]
) -> Tuple[Dict[str, Fraction], Fraction]:
    """The parts' shares added up by class, and the selections added up."""
    _, tables = fr.describe(plan, cliques)
    kept, _ = fr.admit(plan, cliques)
    by_class: Dict[str, Fraction] = Counter()
    parts = {each.part.label: each for each in fr.follow_parts(kept, cliques)}
    for table in tables:
        owner = parts[table.label]
        inner = {each.table: each.plan for each in kept.tables}.get(owner.table)
        by_class[release.part_class(inner, owner.part)] += F(table.share)
    selections = sum((release.selection_share(each.plan) for each in kept.tables), F(0))
    return dict(by_class), selections


# ---- the classes --------------------------------------------------------------------------------


def test_the_classes_are_the_ones_flux_stats_reads():
    from flux_stats.request import WEIGHT_CLASSES

    assert release.WEIGHT_CLASSES == WEIGHT_CLASSES


def test_a_request_with_weights_is_read_through_flux_stats_with_the_classes_it_asks():
    asked = _accounts_request({name: 1 + place for place, name in enumerate(ASKED)})
    assert asked.asked_classes == ASKED
    assert asked.weights == tuple((name, 1 + place) for place, name in enumerate(ASKED))
    plain = _accounts_request()
    assert plain.weights == () and plain.asked_classes == ASKED


def test_each_kind_of_part_has_its_class():
    plan = _accounts_plan()
    invoice = plan.table("invoice").plan
    account = plan.table("account").plan
    inner = {each.table: each.plan for each in plan.tables}
    found = {
        (each.table, each.part.kind, each.part.columns): release.part_class(
            inner.get(each.table), each.part
        )
        for each in fr.follow_parts(plan, {"invoice": (("status", "channel"),)})
    }
    assert found[("invoice", release.CLIQUE, ("status", "channel"))] == "cliques"
    assert found[("invoice", release.BINS, ("qty",))] == "columns"
    assert found[("account", release.LEVELS, ("segment",))] == "columns"
    assert {kind for (_, kind, _), name in found.items() if name == "rankCorrelations"} == {
        release.RANK
    }
    assert {kind for (_, kind, _), name in found.items() if name == "relationships"} == {
        release.RELATION
    }
    assert {kind for (_, kind, _), name in found.items() if name == "linked"} == {release.LINK}
    # a histogram of a clique column of a table that lists cliqueColumns measures the cliques
    levels = release.Part(release.LEVELS, "status", ("status",), (2,))
    assert release.part_class(invoice, levels) == "cliques"
    segment = release.Part(release.LEVELS, "segment", ("segment",))
    assert release.part_class(account, segment) == "columns"
    assert release.selection_class(invoice) == "cliques"
    assert release.selection_class(run.keyed_plan()) == "columns"
    assert release.part_class(None, release.Part(release.QUERY, "query/q", ())) == "queries"
    assert release.part_class(None, release.Part(release.HISTORY, "history/chain", ())) == (
        "history"
    )
    assert release.part_class(None, release.Part(release.NULLCOUNT, "null/a", ("a",))) == (
        "nullCounts"
    )
    for kind in release.PAIRS:
        assert release.part_class(None, release.Part(kind, "pair", ("a", "b"))) == "dates"


def test_a_clique_of_a_table_that_lists_no_clique_columns_measures_the_columns():
    plan = run.keyed_plan()
    clique = release.Part(release.CLIQUE, "status,channel", ("status", "channel"), (3, 3))
    assert release.part_class(plan, clique) == "columns"


# ---- the split ----------------------------------------------------------------------------------


def test_each_class_of_the_plan_receives_its_weight_and_a_class_outside_it_nothing():
    weights = _owner({"cliques": 1, "columns": 2, "dates": 7})
    split = release.weighted_split(F(1, 2), weights, ("cliques", "columns"))
    assert split.source == "owner"
    assert split.classes == (("cliques", 1, F(1, 6) // F(1, 10**12) * F(1, 10**12)),) + (
        ("columns", 2, F(1, 3) // F(1, 10**12) * F(1, 10**12)),
    )
    assert split.share("cliques") == F(166666666666, 10**12)
    assert split.share("columns") == F(333333333333, 10**12)
    with pytest.raises(KeyError):
        split.share("dates")


def test_only_the_ratios_of_the_weights_matter():
    one = release.weighted_split(F(1), _owner({"columns": 1, "history": 3}), ("columns", "history"))
    two = release.weighted_split(F(1), _owner({"columns": 2, "history": 6}), ("columns", "history"))
    assert [c[2] for c in one.classes] == [c[2] for c in two.classes] == [F(1, 4), F(3, 4)]


def test_a_class_of_the_plan_the_weights_do_not_weigh_is_refused_naming_it():
    refused = _event(
        lambda: release.weighted_split(F(1), _owner({"columns": 1}), ("columns", "linked"))
    )
    assert refused.event == "profile_release_class_weights"
    assert "linked" in str(refused)


def test_a_part_of_a_class_gets_the_class_share_less_its_selection_over_its_parts():
    split = release.weighted_split(
        F(1), _owner({"cliques": 1, "columns": 3}), ("cliques", "columns")
    )
    shares = release.class_part_shares(split, {"cliques"}, Counter({"cliques": 3, "columns": 4}))
    assert shares == {"cliques": F(75, 1000), "columns": F(1875, 10000)}
    assert release.class_selection(split, "cliques") == F(25, 1000)


def test_a_class_share_that_floors_to_zero_is_refused_naming_the_class_and_rho_only():
    split = release.weighted_split(
        F(1, 10**11),
        _owner({"columns": 1, "relationships": 1_000_000}),
        ("columns", "relationships"),
    )
    refused = _event(
        lambda: release.class_part_shares(split, set(), Counter({"columns": 3, "relationships": 1}))
    )
    assert refused.event == "profile_release_rho_too_small"
    text = str(refused)
    assert "columns" in text and "0.00000000001" in text
    assert " 3 " not in f" {text} "


def test_a_weighted_plan_refuses_a_class_whose_part_share_is_zero_before_reading():
    weights = _owner({name: 1_000_000 for name in ASKED} | {"columns": 1})
    refused = _event(lambda: _accounts_plan(weights, rho="0.00000001"))
    assert refused.event == "profile_release_rho_too_small"
    assert "columns" in str(refused)


def test_the_follow_plan_takes_each_class_share_and_each_selection_from_the_class_it_serves():
    weights = _owner(
        {"cliques": 2, "columns": 3, "linked": 1, "rankCorrelations": 1, "relationships": 3}
    )
    plan = _accounts_plan(weights)
    assert plan.split is not None and plan.split.source == "owner"
    shares = dict((name, rho) for name, _, rho in plan.split.classes)
    assert sum(shares.values()) <= 1
    assert shares["cliques"] == F(2, 10)
    invoice = plan.table("invoice").plan
    assert release.selection_share(invoice) == F(2, 100)
    by_class, selections = _follow_shares(plan, {"invoice": (("status", "channel"),)})
    assert selections == F(2, 100)
    assert by_class["cliques"] + selections <= shares["cliques"]
    for name, total in by_class.items():
        assert total <= shares[name]


def test_two_tables_whose_selections_serve_one_class_split_its_tenth():
    weights = _owner({name: 1 for name in ASKED})
    plan = _accounts_plan(weights, account_cliques=True)
    chooses = [each for each in plan.tables if each.plan.selects]
    assert {each.table for each in chooses} == {"account", "invoice"}
    cliques = dict((name, rho) for name, _, rho in plan.split.classes)["cliques"]
    for each in chooses:
        assert release.selection_share(each.plan) == release._floor_places(cliques / 10 / 2, 12)


def test_the_parts_and_the_selections_never_add_up_to_more_than_rho():
    rng = random.Random(41)
    cliques = {"invoice": (("status", "channel"),), "account": (("segment", "age"),)}
    for _ in range(60):
        rho = F(rng.randint(1, 10**6), 10 ** rng.randint(1, 7))
        if rho > 1:
            rho = F(1)
        weights = _owner({name: rng.randint(1, 1_000_000) for name in ASKED})
        try:
            plan = _accounts_plan(weights, rho=release.decimal_text(rho), account_cliques=True)
            by_class, selections = _follow_shares(plan, cliques)
        except ReleaseRefused as refused:
            assert refused.event == "profile_release_rho_too_small"
            continue
        assert sum(by_class.values()) + selections <= rho
        shares = dict((name, share) for name, _, share in plan.split.classes)
        assert sum(shares.values()) <= rho
        for name, total in by_class.items():
            assert total <= shares[name]


def test_a_single_table_split_spends_the_selection_of_the_class_it_serves():
    weights = _owner({"columns": 1})
    plan = release.plan_release(
        run.contract("orders"),
        run.request("orders"),
        FakeBackend(),
        unit="orders",
        rho=F(1),
        unit_key=("customer_id",),
        max_rows_per_unit=3,
        weights=weights,
    )
    assert plan.split is not None and plan.split.classes == (("columns", 1, F(1)),)
    assert release.selection_share(plan) == F(1, 10)
    drawn = run.draw(plan, run.data.orders())
    plain = run.draw(run.keyed_plan(), run.data.orders())
    # one class holds every part, so the split is the one without weights
    assert [each.share for each in drawn.tables] == [each.share for each in plain.tables]
    assert drawn.measurement_rho == plain.measurement_rho
    assert drawn.share is None and plain.share is not None


def test_a_history_and_its_tables_split_by_weight():
    asked = gym.request(history={}, null_counts=("access",))
    weights = _owner({"columns": 1, "history": 6, "nullCounts": 1})
    backend = FakeBackend()
    built = backend.read_request(json.dumps(asked), name="gym.profile-request.yml")
    from fluid_build.profiler.dp.follows import parse_follow

    plan = fr.plan_follow_release(
        gym.CONTRACT,
        built,
        backend,
        unit="member",
        rho=F(1),
        follows=(parse_follow(gym.FOLLOW),),
        weights=weights,
    )
    drawn, _ = gym.draw(plan)
    shares = dict((name, rho) for name, _, rho in plan.split.classes)
    assert shares == {"columns": F(1, 8), "history": F(6, 8), "nullCounts": F(1, 8)}
    history = [each for each in drawn.tables if each.kind == release.HISTORY]
    assert {each.share for each in history} == {
        release.decimal_text(release._floor_places(F(6, 8) / len(history), 12))
    }
    held = gym.history_of(drawn)
    assert held["chain"]["noise"]["privacyLoss"] == {"rho": history[0].share}
    assert drawn.measurement_rho == sum((F(each.share) for each in drawn.tables), F(0))
    assert drawn.measurement_rho <= 1


# ---- the record ---------------------------------------------------------------------------------


def _single_weighted(source: str = "owner") -> Tuple[release.ReleasePlan, release.Release]:
    weights = (
        release.Weights("none") if source == "none" else release.Weights(source, (("columns", 4),))
    )
    plan = release.plan_release(
        run.contract("orders"),
        run.request("orders"),
        FakeBackend(),
        unit="orders",
        rho=F(1, 2),
        unit_key=("customer_id",),
        max_rows_per_unit=3,
        weights=weights,
    )
    drawn = run.draw(plan, run.data.orders(), cliques=None, select=run.choose, structure=run.keep)
    return plan, drawn


def _record(plan: release.ReleasePlan, drawn: release.Release) -> Any:
    return release.build_record(plan, drawn, run.SEED, request_bytes=b"r", contract_digest=None)


def test_the_record_states_the_source_and_each_class_with_its_weight_and_share():
    plan, drawn = _single_weighted("owner")
    record = _record(plan, drawn)
    assert record.weights == {
        "source": "owner",
        "classes": [{"class": "columns", "weight": 4, "rho": "0.5"}],
    }
    assert record.to_document()["weights"] == record.weights
    from fluid_build.profiler.dp.record import ReleaseRecord

    assert ReleaseRecord.from_document(record.to_document()) == record
    plan, drawn = _single_weighted("none")
    assert _record(plan, drawn).weights == {"source": "none"}


def test_a_record_without_weights_holds_no_weights_key():
    plan = run.keyed_plan()
    record = _record(plan, run.draw(plan, run.data.orders()))
    assert record.weights is None and "weights" not in record.to_document()


def test_the_record_check_accepts_its_own_weights_and_refuses_a_changed_share_weight_or_source():
    from dataclasses import replace

    plan, drawn = _single_weighted("owner")
    record = _record(plan, drawn)
    assert release.check_record(plan, record) == ((("status", "channel"),))
    changed = [
        {"source": "owner", "classes": [{"class": "columns", "weight": 4, "rho": "0.4"}]},
        {"source": "owner", "classes": [{"class": "columns", "weight": 5, "rho": "0.5"}]},
        {"source": "none"},
        None,
        {"source": "request", "classes": [{"class": "columns", "weight": 4, "rho": "0.5"}]},
    ]
    for weights in changed:
        refused = _event(lambda w=weights: release.check_record(plan, replace(record, weights=w)))
        assert refused.event == "profile_release_record_mismatch"


def test_the_follow_record_states_the_weights_and_its_check_refuses_a_changed_class():
    from dataclasses import replace

    weights = _owner({name: 1 for name in ASKED})
    plan = _accounts_plan(weights)
    drawn = fd.draw(plan, fd.tables(), select=run.choose, structure=run.keep)
    record = fr.build_follow_record(plan, drawn, fd.SEED, request_bytes=b"r", contract_digest=None)
    assert record.weights["source"] == "owner"
    assert [each["class"] for each in record.weights["classes"]] == list(ASKED)
    assert fr.check_follow_record(plan, record)
    tampered = json.loads(json.dumps(record.weights))
    tampered["classes"][0]["rho"] = "0.3"
    refused = _event(lambda: fr.check_follow_record(plan, replace(record, weights=tampered)))
    assert refused.event == "profile_release_record_mismatch"


# ---- what the records withhold keeps its share unspent ------------------------------------------


def _loans_plan(weights: Optional[release.Weights]) -> release.ReleasePlan:
    from tests.profiler import test_release_dates_nulls as loans

    backend = FakeBackend()
    return release.plan_release(
        loans.CONTRACT,
        loans._asked(None, backend),
        backend,
        unit="loan",
        rho=F(1),
        weights=weights,
    )


def _loans_draw(plan: release.ReleasePlan) -> release.Release:
    from tests.profiler import test_release_dates_nulls as loans

    backend = FakeBackend()
    encoded = release.encode_rows(plan, loans._columns(loans.loans(), loans.LOAN_COLUMNS), backend)
    return release.draw(plan, encoded, run.SEED, backend, cliques=())


def test_a_part_the_cap_leaves_out_keeps_its_share_and_the_others_do_not_grow(monkeypatch):
    from fluid_build.profiler.dp import selection

    weights = _owner({"columns": 1, "dates": 1})
    whole = _loans_draw(_loans_plan(weights))
    assert whole.left_out == ()
    gone = next(each for each in whole.tables if each.label == "noise/returned_on")
    monkeypatch.setattr(
        selection, "MOST_RELEASE_CELLS", sum(each.cells for each in whole.tables) - gone.cells
    )
    cut = _loans_draw(_loans_plan(weights))
    assert [label for label, _ in cut.left_out] == ["noise/returned_on"]
    before = {each.label: each.share for each in whole.tables}
    assert {each.label: each.share for each in cut.tables} == {
        label: share for label, share in before.items() if label != "noise/returned_on"
    }
    assert cut.measurement_rho + cut.selection_rho <= 1 - F(gone.share)


def test_without_weights_a_part_left_out_still_gives_its_share_to_the_others(monkeypatch):
    from fluid_build.profiler.dp import selection

    whole = _loans_draw(_loans_plan(None))
    gone = next(each for each in whole.tables if each.label == "noise/returned_on")
    monkeypatch.setattr(
        selection, "MOST_RELEASE_CELLS", sum(each.cells for each in whole.tables) - gone.cells
    )
    cut = _loans_draw(_loans_plan(None))
    assert cut.share == release.split_budget(F(1), False, len(cut.tables))[1] > whole.share


def _gym_plan(asked: Mapping[str, Any], weights: release.Weights) -> fr.FollowReleasePlan:
    from fluid_build.profiler.dp.follows import parse_follow

    backend = FakeBackend()
    return fr.plan_follow_release(
        gym.CONTRACT,
        backend.read_request(json.dumps(asked), name="gym.profile-request.yml"),
        backend,
        unit="member",
        rho=F(1),
        follows=(parse_follow(gym.FOLLOW),),
        weights=weights,
    )


def test_a_follow_part_the_cap_leaves_out_keeps_its_share(monkeypatch):
    from fluid_build.profiler.dp import selection

    weights = _owner({"columns": 1, "history": 2, "nullCounts": 1})
    asked = gym.request(history={}, null_counts=("access",))
    whole, _ = gym.draw(_gym_plan(asked, weights))
    assert whole.left_out == ()
    monkeypatch.setattr(
        selection, "MOST_RELEASE_CELLS", sum(each.cells for each in whole.tables) - 1
    )
    cut, _ = gym.draw(_gym_plan(asked, weights))
    assert cut.left_out
    before = {each.label: each.share for each in whole.tables}
    for each in cut.tables:
        assert each.share == before[each.label]
    left = sum((F(before[label]) for label, _ in cut.left_out), F(0))
    assert left > 0
    assert cut.measurement_rho + cut.selection_rho <= 1 - left


# ---- refusals after the read --------------------------------------------------------------------


def test_a_zero_class_share_after_the_read_does_not_say_nothing_was_read():
    split = release.weighted_split(
        F(1, 10**11), _owner({"columns": 1, "relationships": 1_000_000}), ("columns",)
    )
    counts = Counter({"columns": 10**6})
    after = _event(lambda: release.class_part_shares(split, set(), counts))
    assert after.event == "profile_release_rho_too_small"
    assert "read" not in after.context
    before = _event(lambda: release.class_part_shares(split, set(), counts, read=True))
    assert before.context["read"] == "nothing: no record was read"


def test_a_class_the_weights_do_not_weigh_names_a_next_step_that_fits_a_rederivation():
    refused = _event(
        lambda: release.weighted_split(F(1), _owner({"columns": 1}), ("columns", "linked"))
    )
    assert "--ignore-request-weights" not in refused.context["next"]


# ---- clique columns that choose no cliques ------------------------------------------------------


def test_clique_columns_that_choose_no_cliques_leave_their_histograms_in_columns():
    from tests.profiler import test_release_dates_nulls as loans

    asked = loans._request()
    asked["tables"]["loan"]["cliqueColumns"] = ["kind", "shelf"]  # shelf may hold a null
    backend = FakeBackend()
    plan = release.plan_release(
        loans.CONTRACT,
        loans._asked(asked, backend),
        backend,
        unit="loan",
        rho=F(1),
        weights=_owner({"cliques": 1, "columns": 9, "dates": 10}),
    )
    assert plan.clique_listed and not plan.selects
    kind = release.Part(release.LEVELS, "noise/kind", ("kind",), (2,))
    assert release.part_class(plan, kind) == "columns"
    assert [name for name, _, _ in plan.split.classes] == ["columns", "dates"]
    assert dict((name, rho) for name, _, rho in plan.split.classes) == {
        "columns": F(9, 19) // F(1, 10**12) * F(1, 10**12),
        "dates": F(10, 19) // F(1, 10**12) * F(1, 10**12),
    }


# ---- exact shares -------------------------------------------------------------------------------


def _expected_shares(plan: fr.FollowReleasePlan, drawn: fr.FollowRelease) -> Dict[str, Fraction]:
    """Each part's share computed from the class shares the plan states: floor((S - spent) / N)."""
    parts = {each.part.label: each for each in fr.follow_parts(plan, drawn.cliques)}
    classes = {label: fr._class_of(plan, each) for label, each in parts.items()}
    counts = Counter(classes.values())
    served = {release.selection_class(each.plan) for each in plan.tables if each.plan.selects}
    found: Dict[str, Fraction] = {}
    for label, name in classes.items():
        share = plan.split.share(name)
        spent = share / 10 if name in served else F(0)
        found[label] = release._floor_places((share - spent) / counts[name], 12)
    return found


def _all_together(
    rows: Any, names: Sequence[str], *_: Any, **__: Any
) -> Tuple[Tuple[str, ...], ...]:
    """A selection that joins every column that may join cliques into one clique."""
    return (tuple(names),)


def test_each_follow_part_states_exactly_its_class_share_over_its_parts():
    weights = _owner(
        {"cliques": 2, "columns": 3, "linked": 1, "rankCorrelations": 1, "relationships": 3}
    )
    plan = _accounts_plan(weights, account_cliques=True)
    drawn = fd.draw(plan, fd.tables(), select=_all_together, structure=run.keep)
    assert set(drawn.cliques) == {"account", "invoice"}
    expected = _expected_shares(plan, drawn)
    assert {each.label: F(each.share) for each in drawn.tables} == expected
    cliques = plan.split.share("cliques")
    for each in plan.tables:
        if each.plan.selects:
            assert release.selection_share(each.plan) == release._floor_places(cliques / 10 / 2, 12)


def test_each_history_part_states_exactly_its_class_share_over_its_parts():
    asked = gym.request(history={}, null_counts=("access",))
    plan = _gym_plan(asked, _owner({"columns": 1, "history": 6, "nullCounts": 1}))
    drawn, _ = gym.draw(plan)
    assert {each.label: F(each.share) for each in drawn.tables} == _expected_shares(plan, drawn)


# ---- the selection's share ----------------------------------------------------------------------


def test_a_single_table_selection_share_is_floored_to_12_places():
    split = release.weighted_split(
        F(1), _owner({"cliques": 1, "columns": 2}), ("cliques", "columns")
    )
    assert split.share("cliques") == F(333333333333, 10**12)
    assert release.class_selection(split, "cliques") == F(33333333333, 10**12)
    plan = release.plan_release(
        run.contract("orders"),
        run.request("orders"),
        FakeBackend(),
        unit="orders",
        rho=F(1, 3) // F(1, 10**12) * F(1, 10**12),
        unit_key=("customer_id",),
        max_rows_per_unit=3,
        weights=_owner({"columns": 1}),
    )
    assert release.selection_share(plan) == F(33333333333, 10**12)


def test_weights_with_no_class_planned_are_set_aside():
    weights = _owner({"columns": 1})
    split = release.weighted_split(F(1), weights, ())
    assert split.source == "none" and split.classes == ()
    assert release.weights_block(weights, split) == {"source": "none"}
