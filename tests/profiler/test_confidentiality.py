# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The confidentiality block's pure parts: the sensitive set, the pointers, the coarse limits.

The records are a gym's dues; the contract and the documents here are small and written by hand.
"""

from __future__ import annotations

from fractions import Fraction

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler import document
from fluid_build.profiler.runner import ProfileError
from fluid_build.util.ref_confinement import format_pointer
from tests.profiler import _gym

pytestmark = pytest.mark.unit


# -- the sensitive set -------------------------------------------------------------------------


def _sensitive(**kwargs):
    return conf.sensitive_columns(_gym.contract(**kwargs), ["dues"])["dues"]


def test_a_column_is_sensitive_when_its_sensitivity_is_confidential_or_restricted():
    found = _sensitive(amount="restricted", club="confidential", region="internal", paid_on="none")
    assert found == frozenset({"amount", "club"})


@pytest.mark.parametrize("level", ["pii", "phi", "pseudonymized", "internal", "tokenized"])
def test_pii_phi_and_pseudonymized_are_not_sensitive_in_this_sense(level):
    assert _sensitive(amount=None, club=None, region=level) == frozenset()


@pytest.mark.parametrize("classification", ["Confidential", "Restricted"])
def test_every_column_of_a_confidential_or_restricted_table_is_sensitive(classification):
    found = _sensitive(classification=classification, amount=None, club=None)
    assert found == frozenset({"amount", "paid_on", "club", "region"})


@pytest.mark.parametrize("classification", ["Public", "Internal"])
def test_a_public_or_internal_table_makes_no_column_sensitive(classification):
    assert _sensitive(classification=classification, amount=None, club=None) == frozenset()


def test_a_sensitivity_fluid_does_not_know_is_refused_naming_the_expose_and_no_value():
    with pytest.raises(conf.ConfidentialityError) as raised:
        _sensitive(amount="top-secret-ish")
    assert "dues" in str(raised.value) and "top-secret-ish" not in str(raised.value)


def test_the_block_classification_is_the_highest_stated_and_internal_when_none_is():
    built = _gym.contract(classification="Confidential")
    assert conf.table_classifications(built, ["dues"]) == ("confidential", {"dues": "confidential"})
    assert conf.table_classifications(_gym.contract(), ["dues"]) == (
        "internal",
        {"dues": "internal"},
    )


def test_a_contract_wide_classification_is_every_table_s_own_when_it_states_none():
    built = _gym.contract()
    built["metadata"] = {"classification": "restricted"}
    assert conf.table_classifications(built, ["dues"])[0] == "restricted"


# -- the pointers and the entries --------------------------------------------------------------


def test_a_pointer_escapes_the_tilde_and_the_slash():
    assert format_pointer(("tables", "a/b", "c~d", 3)) == "/tables/a~1b/c~0d/3"


def _statistic(**more):
    return {"definition": "levelHistogram/1", "groups": [], **more}


def _document():
    return {
        "tables": {
            "dues": {
                "columns": {
                    "amount": {
                        "domain": "number",
                        "metrics": {
                            "sum": {"definition": "sum/1"},
                            "count": {"definition": "count/1"},
                        },
                        "statistics": [{"definition": "mean/1"}],
                    },
                    "club": {
                        "domain": "category",
                        "metrics": {"count": {"definition": "count/1"}},
                        "statistics": [_statistic(), _statistic(groupBy="region")],
                    },
                    "region": {
                        "domain": "category",
                        "statistics": [_statistic(), _statistic(groupBy="club")],
                    },
                    "paid_on": {"domain": "timestamp", "metrics": {"min": {"definition": "min/1"}}},
                },
                "columnPairs": [
                    {
                        "columns": ["amount", "paid_on"],
                        "statistics": [{"definition": "correlation/1"}],
                    }
                ],
            }
        }
    }


def _resolve(document_, at):
    node = document_
    for step in at.split("/")[1:]:
        step = step.replace("~1", "/").replace("~0", "~")
        node = node[int(step)] if isinstance(node, list) else node[step]
    return node


def test_each_entry_points_at_an_object_that_holds_a_definition():
    document_ = _document()
    entries = conf.sensitive_statistics(document_, {"dues": frozenset({"amount", "club"})})
    assert entries
    for entry in entries:
        assert "definition" in _resolve(document_, entry["at"])


def test_the_entries_involve_the_own_list_the_group_by_and_the_other_column_of_a_pair():
    entries = conf.sensitive_statistics(_document(), {"dues": frozenset({"amount", "club"})})
    by_at = {entry["at"]: [each["column"] for each in entry["columns"]] for entry in entries}
    assert by_at["/tables/dues/columns/amount/metrics/sum"] == ["amount"]
    assert by_at["/tables/dues/columns/club/statistics/1"] == ["club"]
    # region is not sensitive, but its statistic grouped by a sensitive column involves it
    assert by_at["/tables/dues/columns/region/statistics/1"] == ["club"]
    assert "/tables/dues/columns/region/statistics/0" not in by_at
    assert by_at["/tables/dues/columnPairs/0/statistics/0"] == ["amount"]
    assert "/tables/dues/columns/paid_on/metrics/min" not in by_at


def test_the_entries_are_sorted_by_pointer_and_the_columns_by_table_then_column():
    both = _document()
    both["tables"]["dues"]["columns"]["amount"]["statistics"][0]["groupBy"] = "club"
    entries = conf.sensitive_statistics(both, {"dues": frozenset({"amount", "club"})})
    assert [entry["at"] for entry in entries] == sorted(entry["at"] for entry in entries)
    joint = next(each for each in entries if each["at"].endswith("amount/statistics/0"))
    assert [each["column"] for each in joint["columns"]] == ["amount", "club"]
    assert all(set(each) == {"at", "columns"} for each in entries)


def test_a_column_named_with_a_slash_or_tilde_has_an_escaped_pointer_that_resolves():
    odd = {
        "tables": {
            "a/b": {
                "columns": {
                    "c~d": {"domain": "number", "metrics": {"sum": {"definition": "sum/1"}}}
                }
            }
        }
    }
    (entry,) = conf.sensitive_statistics(odd, {"a/b": frozenset({"c~d"})})
    assert entry["at"] == "/tables/a~1b/columns/c~0d/metrics/sum"
    assert _resolve(odd, entry["at"]) == {"definition": "sum/1"}


def test_a_statistic_grouped_through_a_link_involves_the_parent_column():
    linked = _document()
    linked["tables"]["dues"]["columns"]["region"]["statistics"][0]["groupByLink"] = {
        "parent": {"table": "clubs", "columns": ["id"]},
        "columns": ["club"],
        "column": "tier",
    }
    entries = conf.sensitive_statistics(linked, {"clubs": frozenset({"tier"})})
    (entry,) = entries
    assert entry["columns"] == [{"table": "clubs", "column": "tier"}]


# -- the block ---------------------------------------------------------------------------------


def test_the_block_holds_the_spec_s_keys_in_order_and_only_what_the_tier_calls_for():
    built = _gym.contract(
        classification="Internal", amount="confidential", club=None, paid_on="internal"
    )
    sensitive = conf.sensitive_columns(built, ["dues"])
    full = conf.build_block(
        document=_document(),
        contract=built,
        expose_ids=["dues"],
        sensitive=sensitive,
        release=conf.Release(("full",)),
    )
    assert list(full) == ["classification", "tier", "tables", "sensitiveStatistics"]
    assert full["classification"] == "internal" and full["tier"] == ["full"]
    assert full["tables"] == {
        "dues": {"columns": {"amount": "confidential", "paid_on": "internal"}}
    }
    coarse = conf.build_block(
        document=_document(),
        contract=built,
        expose_ids=["dues"],
        sensitive=sensitive,
        release=conf.Release(("coarse",), conf.DEFAULT_COARSENING),
    )
    assert list(coarse) == [
        "classification",
        "tier",
        "tables",
        "coarsening",
        "sensitiveStatistics",
    ]
    assert coarse["coarsening"] == {"maxBins": 5, "maxLevels": 10, "shareStep": "0.05"}


def test_a_column_the_document_does_not_hold_is_not_named_in_the_block():
    built = _gym.contract(club="confidential")
    spare = _document()
    del spare["tables"]["dues"]["columns"]["club"]
    block = conf.build_block(
        document=spare,
        contract=built,
        expose_ids=["dues"],
        sensitive=conf.sensitive_columns(built, ["dues"]),
        release=conf.Release(("full",)),
    )
    assert block["tables"]["dues"]["columns"] == {"amount": "confidential"}


def test_a_table_below_the_block_classification_is_listed_with_its_own():
    built = _gym.contract(classification="Public")
    built["exposes"].append(
        {**_gym.contract(classification="Restricted")["exposes"][0], "exposeId": "members"}
    )
    both = _document()
    both["tables"]["members"] = {"columns": {}}
    block = conf.build_block(
        document=both,
        contract=built,
        expose_ids=["dues", "members"],
        sensitive=conf.sensitive_columns(built, ["dues", "members"]),
        release=conf.Release(("full",)),
    )
    assert block["classification"] == "restricted"
    assert block["tables"]["dues"]["classification"] == "public"
    assert "classification" not in block["tables"].get("members", {})


def test_the_format_is_1_7_0_only_when_a_block_is_present():
    tables = {"dues": {"columns": {}}}
    assert document.schema_url_for(tables) == document.SCHEMA_URL
    assert document.schema_url_for(tables, confidential=True) == document.SCHEMA_URL_1_7_0
    assert document.format_name(document.SCHEMA_URL_1_7_0) == "1-7-0"


@pytest.mark.parametrize(
    "text, tiers",
    [
        ("full", ("full",)),
        ("coarse", ("coarse",)),
        ("distorted", ("distorted",)),
        ("coarse,distorted", ("coarse", "distorted")),
    ],
)
def test_the_tier_flag_names_the_four_forms(text, tiers):
    assert conf.parse_tier(text) == tiers


@pytest.mark.parametrize("text", ["", "fine", "full,coarse", "distorted,coarse"])
def test_any_other_tier_is_refused(text):
    with pytest.raises(conf.ConfidentialityError):
        conf.parse_tier(text)


# -- the coarse limits -------------------------------------------------------------------------


def test_bins_are_merged_to_at_most_the_limit_keeping_both_ends():
    edges = [str(each) for each in range(0, 1001, 100)]  # ten bins
    merged = conf.merge_edges(edges, 5)
    assert len(merged) - 1 <= 5
    assert merged[0] == "0" and merged[-1] == "1000"
    assert set(merged) <= set(edges)


@pytest.mark.parametrize("bins", [1, 2, 3, 4, 5])
def test_bins_already_few_enough_are_unchanged(bins):
    edges = [str(each) for each in range(bins + 1)]
    assert conf.merge_edges(edges, 5) == edges


@pytest.mark.parametrize("count", [6, 7, 11, 24, 201])
def test_a_long_ladder_of_edges_is_cut_to_the_limit_with_the_last_edge_kept(count):
    edges = [str(each) for each in range(count + 1)]
    merged = conf.merge_edges(edges, 5)
    assert 1 <= len(merged) - 1 <= 5 and merged[-1] == edges[-1]


def test_the_most_frequent_levels_stay_with_ties_by_code_point_and_the_rest_are_other():
    counts = {"b": 5, "a": 5, "c": 5, "d": 9, "e": 1}
    listed, where = conf.coarse_levels(counts, 3)
    assert listed == ["a", "b", "d", "other"]
    assert where == {"a": "a", "b": "b", "c": "other", "d": "d", "e": "other"}


def test_other_sorts_among_the_levels_by_code_point():
    listed, _ = conf.coarse_levels({"zeta": 9, "alpha": 8, "pi": 7, "mu": 1}, 3)
    assert listed == ["alpha", "other", "pi", "zeta"]


def test_levels_within_the_limit_are_left_as_they_are():
    assert conf.coarse_levels({"a": 1, "b": 2}, 2) is None


def test_a_declared_level_named_other_is_refused_before_reading():
    with pytest.raises(conf.ConfidentialityError) as raised:
        conf.refuse_declared_other({"club": ["downtown", "other"]})
    assert raised.value.event == "profile_coarse_declares_other"
    conf.refuse_declared_other({"club": ["downtown", "uptown"]})


@pytest.mark.parametrize(
    "base, k, step, expected",
    [
        (5, 100, "0.05", 5),
        (5, 200, "0.05", 10),
        (5, 1200, "0.05", 60),
        (5, 1201, "0.05", 61),
        (5, 1200, "0.5", 600),
        (20, 100, "0.05", 20),
    ],
)
def test_a_share_step_is_the_larger_of_the_rounding_base_and_a_share_of_the_group(
    base, k, step, expected
):
    assert conf.share_base(base, Fraction(step), k) == expected


def test_the_stricter_of_two_asks_takes_fewer_bins_fewer_levels_and_a_larger_step():
    first = conf.Coarsening(5, 10, "0.05")
    second = conf.Coarsening(8, 4, "0.1")
    assert conf.stricter(first, second) == conf.Coarsening(5, 4, "0.1")
    assert conf.stricter(second, first) == conf.Coarsening(5, 4, "0.1")
    assert conf.stricter(first, first) == first


@pytest.mark.parametrize(
    "bins, levels, step",
    [
        (0, 10, "0.05"),
        (1001, 10, "0.05"),
        (5, 0, "0.05"),
        (5, 10, "0"),
        (5, 10, "1.5"),
        (5, 10, "x"),
    ],
)
def test_a_limit_outside_the_spec_s_bounds_is_refused(bins, levels, step):
    with pytest.raises(conf.ConfidentialityError):
        conf.Coarsening(bins, levels, step)


def _block():
    return {
        "columns": {"club": {"support": "declared"}},
        "properties": [
            {
                "property": "marginalHistogram",
                "column": "amount",
                "bins": [str(n) for n in range(11)],
            },
            {
                "property": "marginalHistogram",
                "column": "visits",
                "bins": [str(n) for n in range(11)],
            },
            {"property": "levelHistogram", "column": "club"},
            {"property": "levelHistogram", "column": "region", "groupBy": "club"},
            {"property": "levelHistogram", "column": "tier", "groupBy": "club"},
        ],
    }


def test_the_block_is_coarsened_for_the_sensitive_columns_only():
    block = conf.coarsen_block(
        _block(),
        frozenset({"amount", "club", "region"}),
        conf.DEFAULT_COARSENING,
        {"club": ["a", "b", "other"]},
    )
    amount, visits = block["properties"][:2]
    assert len(amount["bins"]) - 1 <= 5 and len(visits["bins"]) - 1 == 10
    assert block["columns"]["club"] == {
        "support": {"values": ["a", "b", "other"]},
        "maxCardinality": 3,
    }


def test_no_statistic_of_the_block_is_grouped_by_a_sensitive_column():
    block = conf.coarsen_block(_block(), frozenset({"club", "region"}), conf.DEFAULT_COARSENING, {})
    grouped = [(each["column"], each.get("groupBy")) for each in block["properties"]]
    assert ("region", "club") not in grouped
    assert ("tier", "club") not in grouped and ("club", None) in grouped


# -- reading a finished document ---------------------------------------------------------------


def _held(**more):
    base = {
        "tables": {
            "dues": {
                "columns": {
                    "amount": {
                        "domain": "number",
                        "metrics": {"count": {"definition": "count/1"}},
                        "statistics": [
                            {
                                "definition": "marginalHistogram/1",
                                "bins": [str(n) for n in range(6)],
                            },
                            {"definition": "quantile/2", "bins": [str(n) for n in range(6)]},
                        ],
                    },
                    "club": {
                        "domain": "category",
                        "statistics": [
                            {"definition": "levelHistogram/1", "levels": [*"abcdefghij", "other"]}
                        ],
                    },
                    "region": {"domain": "category", "statistics": []},
                }
            }
        }
    }
    base["tables"]["dues"]["columns"].update(more)
    return base


SENSITIVE = {"dues": frozenset({"amount", "club"})}


def test_a_document_that_keeps_every_limit_passes():
    conf.check_coarse(_held(), SENSITIVE, conf.DEFAULT_COARSENING)


@pytest.mark.parametrize(
    "mutate, rule",
    [
        (
            lambda d: d["tables"]["dues"]["columns"]["amount"]["metrics"].update(
                {"quantiles": {"definition": "quantiles/1"}}
            ),
            "metric",
        ),
        (
            lambda d: d["tables"]["dues"]["columns"]["amount"]["metrics"].update(
                {"distinctCount": {"definition": "distinctCount/1"}}
            ),
            "metric",
        ),
        (
            lambda d: d["tables"]["dues"]["columns"]["amount"]["statistics"].append(
                {"definition": "quantile/1"}
            ),
            "quantile/1",
        ),
        (
            lambda d: d["tables"]["dues"]["columns"]["amount"]["statistics"].append(
                {"definition": "marginalHistogram/1", "bins": [str(n) for n in range(7)]}
            ),
            "bins",
        ),
        (
            lambda d: d["tables"]["dues"]["columns"]["club"]["statistics"].append(
                {"definition": "levelHistogram/1", "levels": [str(n) for n in range(12)]}
            ),
            "levels",
        ),
        (
            lambda d: d["tables"]["dues"]["columns"]["amount"]["statistics"].append(
                {"definition": "mean/1", "groupBy": "club", "groups": []}
            ),
            "two sensitive",
        ),
        (
            lambda d: d["tables"]["dues"]["columns"]["region"]["statistics"].append(
                {
                    "definition": "levelHistogram/1",
                    "groupBy": "club",
                    "groups": [{"group": str(n)} for n in range(12)],
                }
            ),
            "grouped by a sensitive column",
        ),
        (
            lambda d: d["tables"]["dues"].update(
                {"columnPairs": [{"columns": ["amount", "club"], "statistics": []}]}
            ),
            "two sensitive",
        ),
    ],
)
def test_a_document_that_breaks_a_limit_is_refused_by_name(mutate, rule):
    broken = _held()
    mutate(broken)
    with pytest.raises(conf.ConfidentialityError) as raised:
        conf.check_coarse(broken, SENSITIVE, conf.DEFAULT_COARSENING)
    assert rule in str(raised.value)
    assert raised.value.event == "profile_coarse_limit_broken"


def test_a_calendar_of_a_sensitive_column_and_a_date_pair_that_names_one_are_left_out():
    tables = {
        "dues": {
            "columns": {},
            "calendar": [{"column": "paid_on"}, {"column": "other_on"}],
            "datePairs": [
                {"start": "paid_on", "end": "other_on"},
                {"start": "a_on", "end": "b_on"},
            ],
        }
    }
    conf.drop_uncoarsenable(tables, {"dues": frozenset({"paid_on"})})
    assert tables["dues"]["calendar"] == [{"column": "other_on"}]
    assert tables["dues"]["datePairs"] == [{"start": "a_on", "end": "b_on"}]
    conf.drop_uncoarsenable(tables, {"dues": frozenset({"other_on", "a_on"})})
    assert "calendar" not in tables["dues"]


@pytest.mark.parametrize("declared", [["confidential"], {"level": "confidential"}, 3, True])
def test_a_sensitivity_that_is_not_a_word_is_a_named_refusal_before_any_record_is_read(
    tmp_path, declared
):
    built = _gym.contract()
    built["exposes"][0]["contract"]["schema"][0]["sensitivity"] = declared
    for release in (conf.Release(("full",)), conf.Release(("coarse",), conf.DEFAULT_COARSENING)):
        with pytest.raises(ProfileError) as refused:
            _gym.profile(built, str(tmp_path / "missing.ndjson"), release=release)
        assert refused.value.event == "profile_sensitivity_invalid"
        assert "dues.amount" in str(refused.value)
        assert "confidential" not in str(refused.value)
