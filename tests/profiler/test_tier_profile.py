# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --tier``: the confidentiality block and the coarse tier, end to end.

The records are a gym's dues (``tests/profiler/_gym.py``), profiled with the flux-stats registry,
which also reads the written document back before it is returned.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fluid_build.cli import main
from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler import document
from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parent / "fixtures" / "gym"
FULL = conf.Release(("full",))
COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)


def _columns(result, name):
    return result.document["tables"]["dues"]["columns"][name]


def _resolve(node, at):
    for step in at.split("/")[1:]:
        step = step.replace("~1", "/").replace("~0", "~")
        node = node[int(step)] if isinstance(node, list) else node[step]
    return node


# -- no flag, no block -------------------------------------------------------------------------


def test_a_profile_without_a_tier_holds_no_block_and_keeps_the_bytes_it_had(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path))
    assert "confidentiality" not in result.document
    assert result.canonical == (FIXTURES / "dues.no-tier.profile.json").read_bytes()


def test_a_profile_without_a_tier_keeps_its_format_though_the_contract_states_sensitivities(
    tmp_path,
):
    result = _gym.profile(_gym.contract(classification="Restricted"), _gym.write(tmp_path))
    assert result.document["_schemaURL"] != document.SCHEMA_URL_1_7_0


# -- tier full ---------------------------------------------------------------------------------


def test_tier_full_writes_the_block_in_format_1_7_0_and_changes_no_statistic(tmp_path):
    source = _gym.write(tmp_path)
    plain = _gym.profile(_gym.contract(), source)
    full = _gym.profile(_gym.contract(), source, release=FULL)
    assert full.document["_schemaURL"] == document.SCHEMA_URL_1_7_0
    assert full.document["tables"] == plain.document["tables"]
    block = full.document["confidentiality"]
    assert list(block) == ["classification", "tier", "tables", "sensitiveStatistics"]
    assert block["classification"] == "internal"
    assert block["tier"] == ["full"]
    assert block["tables"] == {
        "dues": {"columns": {"amount": "confidential", "club": "confidential"}}
    }


def _count_definitions(node):
    if isinstance(node, dict):
        if "definition" in node:
            return 1
        return sum(_count_definitions(each) for each in node.values())
    if isinstance(node, list):
        return sum(_count_definitions(each) for each in node)
    return 0


def test_the_block_states_the_highest_classification_and_every_sensitive_statistic(tmp_path):
    built = _gym.contract(classification="Confidential", amount=None, club=None)
    result = _gym.profile(built, _gym.write(tmp_path), release=FULL)
    block = result.document["confidentiality"]
    assert block["classification"] == "confidential"
    ats = [entry["at"] for entry in block["sensitiveStatistics"]]
    assert ats == sorted(ats)
    for entry in block["sensitiveStatistics"]:
        assert "definition" in _resolve(result.document, entry["at"])
    # every column is sensitive with the table, so each object that holds a definition has an
    # entry: the columns' own, and the calendar's
    rest = {key: value for key, value in result.document.items() if key != "confidentiality"}
    assert len(ats) == _count_definitions(rest)
    assert any(at.startswith("/tables/dues/calendar/") for at in ats)


def test_a_statistic_grouped_by_a_sensitive_column_is_listed_for_that_column(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), release=FULL)
    entries = {
        each["at"]: each["columns"]
        for each in result.document["confidentiality"]["sensitiveStatistics"]
    }
    grouped = [
        at
        for at, columns in entries.items()
        if at.startswith("/tables/dues/columns/region/statistics/")
    ]
    assert grouped, "region by club is grouped by a sensitive column"
    for at in grouped:
        assert _resolve(result.document, at).get("groupBy") == "club"
        assert entries[at] == [{"table": "dues", "column": "club"}]


def test_pii_is_listed_in_the_tables_but_is_no_sensitive_column(tmp_path):
    built = _gym.contract(amount=None, club=None, region="pii")
    result = _gym.profile(built, _gym.write(tmp_path), release=FULL)
    block = result.document["confidentiality"]
    assert block["tables"]["dues"]["columns"] == {"region": "pii"}
    assert "sensitiveStatistics" not in block


# -- tier coarse -------------------------------------------------------------------------------


def test_a_coarse_profile_states_its_limits_and_its_tier(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), release=COARSE)
    block = result.document["confidentiality"]
    assert block["tier"] == ["coarse"]
    assert block["coarsening"] == {"maxBins": 5, "maxLevels": 10, "shareStep": "0.05"}


def test_a_sensitive_number_is_binned_in_at_most_the_limit_and_another_keeps_its_bins(tmp_path):
    built = _gym.contract(paid_on=None)
    result = _gym.profile(built, _gym.write(tmp_path), release=COARSE)
    plain = _gym.profile(built, _gym.write(tmp_path))
    (own,) = [
        each
        for each in _columns(result, "amount")["statistics"]
        if each["definition"] == "marginalHistogram/1"
    ]
    (before,) = [
        each
        for each in _columns(plain, "amount")["statistics"]
        if each["definition"] == "marginalHistogram/1"
    ]
    assert len(before["bins"]) - 1 > 5
    assert 1 <= len(own["bins"]) - 1 <= 5
    assert own["bins"][0] == before["bins"][0] and own["bins"][-1] == before["bins"][-1]
    assert len(own["groups"][0]["binCounts"]) == len(own["bins"]) - 1


def test_a_sensitive_category_lists_at_most_the_limit_of_levels_and_other(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), release=COARSE)
    ungrouped = [
        each
        for each in _columns(result, "club")["statistics"]
        if each["definition"] == "levelHistogram/1" and "groupBy" not in each
    ]
    (own,) = ungrouped
    assert len(own["levels"]) == 11 and "other" in own["levels"]
    assert own["levels"] == sorted(own["levels"])
    grouped = [
        each for each in _columns(result, "region")["statistics"] if each.get("groupBy") == "club"
    ]
    for each in grouped:
        assert len(each["groups"]) <= 11


def test_the_levels_that_stay_are_the_most_frequent_and_the_rest_are_other(tmp_path):
    data = _gym.rows(1200, skew=True)
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path, data), release=COARSE)
    (own,) = [
        each
        for each in _columns(result, "club")["statistics"]
        if each["definition"] == "levelHistogram/1" and "groupBy" not in each
    ]
    assert "club00" in own["levels"] and "club01" in own["levels"]
    counts = {
        name: n for name, n in zip(own["levels"], own["groups"][0]["levelCounts"], strict=True)
    }
    assert counts["other"] is not None and counts["other"] > 0


def test_a_level_within_the_limit_is_listed_as_it_is_without_other(tmp_path):
    built = _gym.contract(club_levels=_gym.CLUBS[:4])
    data = [{**each, "club": _gym.CLUBS[n % 4]} for n, each in enumerate(_gym.rows())]
    result = _gym.profile(built, _gym.write(tmp_path, data), release=COARSE)
    (own,) = [
        each
        for each in _columns(result, "club")["statistics"]
        if each["definition"] == "levelHistogram/1" and "groupBy" not in each
    ]
    assert own["levels"] == list(_gym.CLUBS[:4])


def test_every_published_count_of_a_sensitive_histogram_is_a_multiple_of_the_share_step(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), release=COARSE)
    checked = 0
    for name, field in (("amount", "binCounts"), ("club", "levelCounts")):
        for statistic in _columns(result, name)["statistics"]:
            for group in statistic.get("groups", ()):
                if group["status"] != "F":
                    continue
                import math

                base = max(5, math.ceil(0.05 * group["k"]))
                for count in group.get(field, ()):
                    if count is not None:
                        assert count % base == 0, (name, count, base)
                        checked += 1
    assert checked >= 10


def test_a_sensitive_column_holds_no_unbinned_statistic_or_metric(tmp_path):
    built = _gym.contract(paid_on="confidential")
    result = _gym.profile(built, _gym.write(tmp_path), release=COARSE)
    for name in ("amount", "club", "paid_on"):
        column = _columns(result, name)
        assert not {"quantiles", "distinctCount"} & set(column.get("metrics", {}))
        assert all(each["definition"] != "quantile/1" for each in column.get("statistics", ()))
    # a column that is not sensitive keeps them
    assert (
        "distinctCount" in _columns(_gym.profile(built, _gym.write(tmp_path)), "paid_on")["metrics"]
    )
    plain = _gym.profile(_gym.contract(), _gym.write(tmp_path))
    assert "distinctCount" in _columns(plain, "paid_on")["metrics"]
    assert (
        "distinctCount"
        in _columns(_gym.profile(_gym.contract(), _gym.write(tmp_path), release=COARSE), "paid_on")[
            "metrics"
        ]
    )


def test_no_statistic_involves_two_sensitive_columns(tmp_path):
    built = _gym.contract(region="confidential")
    result = _gym.profile(built, _gym.write(tmp_path), release=COARSE)
    for entry in result.document["confidentiality"]["sensitiveStatistics"]:
        assert len(entry["columns"]) == 1
    for name in ("club", "region"):
        for statistic in _columns(result, name)["statistics"]:
            assert "groupBy" not in statistic


def test_a_calendar_and_a_date_pair_of_a_sensitive_date_are_left_out(tmp_path):
    built = _gym.contract(paid_on="confidential")
    result = _gym.profile(built, _gym.write(tmp_path), release=COARSE)
    table = result.document["tables"]["dues"]
    assert all(each["column"] != "paid_on" for each in table.get("calendar", ()))


def test_the_contract_s_withholding_wins_over_the_tier(tmp_path):
    built = _gym.contract(
        privacy={
            "formalDpRequired": False,
            "minimumCell": 300,
            "sensitiveColumns": [{"expose": "dues", "column": "region"}],
        },
        region="confidential",
    )
    source = _gym.write(tmp_path, _gym.rows(1200, skew=True))
    result = _gym.profile(built, source, release=COARSE)
    columns = result.document["tables"]["dues"]["columns"]
    assert "region" not in columns
    assert "region" not in result.document["confidentiality"].get("tables", {}).get("dues", {}).get(
        "columns", {}
    )
    (own,) = [
        each
        for each in columns["club"]["statistics"]
        if each["definition"] == "levelHistogram/1" and "groupBy" not in each
    ]
    counts = own["groups"][0]["levelCounts"]
    # a cell of fewer than 300 records is withheld whatever the tier does to its level
    assert any(count is None for count in counts)
    assert own["groups"][0]["cellStatus"].count("F") == sum(
        1 for count in counts if count is not None
    )


def test_a_declared_level_named_other_is_refused_before_any_record_is_read(tmp_path):
    built = _gym.contract(club_levels=(*_gym.CLUBS[:3], "other"))
    with pytest.raises(ProfileError) as raised:
        _gym.profile(built, str(tmp_path / "missing.ndjson"), release=COARSE)
    assert raised.value.event == "profile_coarse_declares_other"
    # without the tier the same contract profiles
    _gym.profile(built, _gym.write(tmp_path, [{**r, "club": "other"} for r in _gym.rows()]))


def test_a_coarse_profile_beside_a_bundle_is_refused_before_any_record_is_read(tmp_path):
    with pytest.raises(ProfileError) as raised:
        _gym.profile(
            _gym.contract(),
            str(tmp_path / "missing.ndjson"),
            release=COARSE,
            bundles={"dues": object()},
        )
    assert raised.value.event == "profile_coarse_with_bundle_not_in_build"


# -- the command -------------------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    import yaml

    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_gym.contract()), encoding="utf-8")
    _gym.write(tmp_path)
    return tmp_path


def _run(*args):
    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--source",
            "dues.ndjson",
            *args,
        ]
    )


def test_the_command_writes_the_block_with_tier_full_and_none_without(workspace):
    assert _run("--out", "plain.json") == 0
    assert "confidentiality" not in json.loads((workspace / "plain.json").read_text())
    assert _run("--tier", "full", "--out", "full.json") == 0
    written = json.loads((workspace / "full.json").read_text())
    assert written["confidentiality"]["tier"] == ["full"]
    assert written["_schemaURL"] == document.SCHEMA_URL_1_7_0


def test_the_command_writes_a_coarse_profile(workspace):
    assert _run("--tier", "coarse", "--out", "coarse.json") == 0
    written = json.loads((workspace / "coarse.json").read_text())
    assert written["confidentiality"]["coarsening"]["maxBins"] == 5


def test_a_tier_beside_a_private_release_flag_is_refused_before_any_record_is_read(
    workspace, capsys
):
    (workspace / "dues.ndjson").unlink()
    rc = main(
        [
            "profile",
            "contract.fluid.yaml",
            "--source",
            "dues.ndjson",
            "--tier",
            "coarse",
            "--privacy-unit",
            "member",
        ]
    )
    out = " ".join(capsys.readouterr().out.split())
    assert rc == 1 and "profile_tier_with_release" in out


def test_an_unknown_tier_is_refused_by_the_parser(workspace, capsys):
    with pytest.raises(SystemExit):
        _run("--tier", "fine")
    assert "not a tier" in capsys.readouterr().err


# -- what a coarse profile leaves out is named --------------------------------------------------


def _two_dates(tmp_path, *, sensitive):
    built = _gym.contract(paid_on="confidential" if sensitive else None)
    built["exposes"][0]["contract"]["schema"].append({"name": "joined_on", "type": "date"})
    data = [
        {**each, "joined_on": f"2025-0{1 + n % 9}-0{1 + n % 7}"}
        for n, each in enumerate(_gym.rows())
    ]
    return built, _gym.write(tmp_path, data)


def test_a_calendar_and_a_date_pair_left_out_of_a_coarse_profile_are_named(tmp_path):
    built, source = _two_dates(tmp_path, sensitive=True)
    result = _gym.profile(built, source, release=COARSE)
    named = dict(result.not_measured)
    assert "calendar of dues.paid_on" in named
    assert "date pair paid_on to joined_on of dues" in named
    assert "calendar of dues.joined_on" not in named
    assert [each["column"] for each in result.document["tables"]["dues"]["calendar"]] == [
        "joined_on"
    ]
    assert "datePairs" not in result.document["tables"]["dues"]


def test_a_calendar_and_a_date_pair_left_out_of_a_coarse_profile_are_not_counted(
    tmp_path, monkeypatch
):
    from fluid_build.profiler import calendars, dates

    formed = []
    real_counts, real_pairs = calendars.calendar_counts, dates.pair_entries
    monkeypatch.setattr(
        calendars,
        "calendar_counts",
        lambda *a, **k: formed.append("calendar") or real_counts(*a, **k),
    )
    monkeypatch.setattr(
        dates, "pair_entries", lambda *a, **k: formed.append(k.get("name")) or real_pairs(*a, **k)
    )
    built, source = _two_dates(tmp_path, sensitive=True)
    _gym.profile(built, source, release=COARSE)
    assert formed == ["calendar"]  # joined_on's calendar alone: no pair, not paid_on's calendar


def test_a_profile_that_is_not_coarse_still_forms_the_calendar_and_the_date_pair(tmp_path):
    built, source = _two_dates(tmp_path, sensitive=True)
    result = _gym.profile(built, source, release=FULL)
    table = result.document["tables"]["dues"]
    assert {each["column"] for each in table["calendar"]} == {"paid_on", "joined_on"}
    assert table["datePairs"]


# -- a table with no date span ------------------------------------------------------------------


def test_a_coarse_profile_of_a_table_with_no_date_column_lists_the_levels_it_relabelled(tmp_path):
    built = _gym.contract()
    schema = built["exposes"][0]["contract"]["schema"]
    schema[:] = [each for each in schema if each["name"] != "paid_on"]
    data = [{key: value for key, value in each.items() if key != "paid_on"} for each in _gym.rows()]
    result = _gym.profile(built, _gym.write(tmp_path, data), release=COARSE)
    (club,) = [
        each
        for each in _columns(result, "club")["statistics"]
        if each["definition"] == "levelHistogram/1" and "groupBy" not in each
    ]
    assert len(club["levels"]) == 11 and conf.OTHER in club["levels"]


def test_a_coarse_profile_of_a_table_whose_date_column_declares_a_range_is_written(tmp_path):
    built = _gym.contract(paid_on="confidential")
    for column in built["exposes"][0]["contract"]["schema"]:
        if column["name"] == "paid_on":
            column["validationRules"] = [
                {"type": "range", "constraint": ">= '2026-01-01' and <= '2026-12-31'"}
            ]
    result = _gym.profile(built, _gym.write(tmp_path), release=COARSE)
    (club,) = [
        each
        for each in _columns(result, "club")["statistics"]
        if each["definition"] == "levelHistogram/1" and "groupBy" not in each
    ]
    assert len(club["levels"]) == 11 and conf.OTHER in club["levels"]
    held = {"dues": frozenset({"amount", "club", "paid_on"})}
    conf.check_coarse(result.document, held, conf.DEFAULT_COARSENING)


# -- the share step of a group of 1205 ------------------------------------------------------------


def test_each_cell_of_a_group_of_1205_is_a_multiple_of_the_share_base_of_its_published_count(
    tmp_path,
):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path, _gym.rows(1205)), release=COARSE)
    (amount,) = [
        each
        for each in _columns(result, "amount")["statistics"]
        if each["definition"] == "marginalHistogram/1"
    ]
    (group,) = amount["groups"]
    # the group's published count is its count at the rule's base; the share step is taken of it
    assert group["k"] == 1205
    base = conf.share_base(5, conf.DEFAULT_COARSENING.step, group["k"])
    assert base == 61
    assert all(count % base == 0 for count in group["binCounts"] if count is not None)
    assert group["binCounts"] == [244, 244, 244, 244, 244]


# -- the monthly means of a sensitive date -------------------------------------------------------


def _monthly_dues(tmp_path):
    built = _gym.contract(paid_on="confidential")
    expose = built["exposes"][0]
    expose["contract"]["schema"].append({"name": "visits", "type": "int"})
    expose["semantics"]["defaultAggTimeDimension"] = "paid_on"
    for column in expose["contract"]["schema"]:
        if column["name"] == "paid_on":
            column["validationRules"] = [
                {"type": "range", "constraint": ">= '2026-01-01' and <= '2026-12-31'"}
            ]
        if column["name"] == "amount":
            column.pop("validationRules", None)
    data = _gym.rows()
    for number, each in enumerate(data):
        each["visits"] = 1 + number % 13
    return built, _gym.write(tmp_path, data)


def test_a_coarse_profile_leaves_out_the_monthly_means_over_a_sensitive_date_and_names_them(
    tmp_path,
):
    built, source = _monthly_dues(tmp_path)
    result = _gym.profile(built, source, release=COARSE)
    assert "periods" not in result.document["tables"]["dues"]
    text = " | ".join(f"{what} {why}" for what, why in result.not_measured)
    assert "periods of dues" in text and "coarse profile" in text


def test_a_full_profile_lists_the_monthly_means_over_a_sensitive_date(tmp_path):
    built, source = _monthly_dues(tmp_path)
    result = _gym.profile(built, source, release=FULL)
    (period,) = result.document["tables"]["dues"]["periods"]
    assert period["column"] == "paid_on"
    entries = {
        each["at"]: each["columns"]
        for each in result.document["confidentiality"]["sensitiveStatistics"]
    }
    listed = [at for at in entries if at.startswith("/tables/dues/periods/0/statistics/")]
    assert len(listed) == len(period["statistics"])
    # the months of paid_on, and the number column the mean is of when that is sensitive
    for at in listed:
        names = {each["column"] for each in entries[at]}
        assert "paid_on" in names
        assert names <= {"paid_on", "amount"}


# -- the share step of a group whose true count and published count differ ----------------------


def _amount_histogram(result):
    (found,) = [
        each
        for each in _columns(result, "amount")["statistics"]
        if each["definition"] == "marginalHistogram/1"
    ]
    return found


def test_the_share_base_of_a_group_of_1202_is_taken_of_its_published_count_of_1200(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path, _gym.rows(1202)), release=COARSE)
    group = _amount_histogram(result)["groups"][0]
    # the published count is the true one at the rule's base of 5
    assert group["k"] == 1200
    assert conf.share_base(5, conf.DEFAULT_COARSENING.step, 1200) == 60
    assert conf.share_base(5, conf.DEFAULT_COARSENING.step, 1202) == 61
    counts = [count for count in group["binCounts"] if count is not None]
    assert all(count % 60 == 0 for count in counts)
    # read as the true count's 61, the same cells would not all be multiples of it
    assert any(count % 61 != 0 for count in counts)
