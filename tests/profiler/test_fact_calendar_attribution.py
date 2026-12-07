# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The block lists a fact, a calendar, a date pair and a history by the columns they name.

A fact is attributed by the columns its rule reads, a calendar entry by its ``column``, a date
pair by its ``start`` and ``end`` (and its statistics' ``groupBy``), a history by the columns its
entity, start, end and tracked columns name: never by a string or a key of the entry that happens
to equal a column name. A sensitive column the profile does not hold is listed for none of them,
and the profile written passes the reader's own check, in the full tier and the coarse tier.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler._stats import load_backend
from tests.profiler import _gym

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")

URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)
FULL = conf.Release(("full",))
COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)
COLUMNS = {
    "region": {"domain": "category", "statistics": ["levelHistogram/1"]},
    "amount": {"domain": "number", "metrics": ["sum"]},
    "visited_at": {"domain": "timestamp"},
}


def _contract(*, amount: Any, status: Any) -> Dict[str, Any]:
    built = _gym.contract(amount=amount, club=None)
    schema = built["exposes"][0]["contract"]["schema"]
    schema.append({"name": "visited_at", "type": "timestamp"})
    status_column: Dict[str, Any] = {"name": "status", "type": "enum('F', 'T')"}
    if status is not None:
        status_column["sensitivity"] = status
    schema.append(status_column)
    built["exposes"][0]["contract"]["invariants"] = [
        {"id": "large", "check": "amount > 500"},
        {"id": "settled", "check": "status = 'T'"},
    ]
    return built


def _rows() -> List[Dict[str, Any]]:
    return [
        {
            **each,
            "visited_at": f"2026-01-{1 + n % 27:02d}T10:{n % 60:02d}:00Z",
            "status": "FT"[n % 2],
        }
        for n, each in enumerate(_gym.rows())
    ]


def _request(*, status: bool, facts: List[str], calendar: bool = False):
    columns = dict(COLUMNS)
    if status:
        columns["status"] = {"domain": "category", "statistics": ["levelHistogram/1"]}
    table: Dict[str, Any] = {"rowCount": True, "columns": columns}
    if calendar:
        table["calendar"] = ["visited_at"]
    built = {
        "_schemaURL": URL,
        "tables": {"dues": table},
        "facts": [{"name": f"dues.{each}", "table": "dues", "rule": each} for each in facts],
    }
    return load_backend().read_request(json.dumps(built), name="dues.yml")


def _listed(result, section: str) -> Dict[str, List[str]]:
    """The columns the block lists for each entry of *section*, by the entry's position."""
    found: Dict[str, List[str]] = {}
    for entry in result.document["confidentiality"].get("sensitiveStatistics", []):
        parts = entry["at"].split("/")
        if parts[1] == section:
            found[entry["at"]] = [each["column"] for each in entry["columns"]]
    return found


def _profile(tmp_path, built, request, release):
    return _gym.profile(built, _gym.write(tmp_path, _rows()), request=request, release=release)


def test_a_fact_over_a_held_sensitive_column_is_listed_with_it(tmp_path):
    result = _profile(
        tmp_path,
        _contract(amount="confidential", status=None),
        _request(status=False, facts=["large"]),
        FULL,
    )
    assert [each["name"] for each in result.document["invariants"]] == ["dues.large"]
    assert list(_listed(result, "invariants").values()) == [["amount"]]


def test_a_held_sensitive_column_lists_only_the_facts_that_read_it(tmp_path):
    result = _profile(
        tmp_path,
        _contract(amount=None, status="confidential"),
        _request(status=True, facts=["large", "settled"]),
        FULL,
    )
    names = [each["name"] for each in result.document["invariants"]]
    assert sorted(names) == ["dues.large", "dues.settled"]
    at = f"/invariants/{names.index('dues.settled')}/statistics/0"
    assert _listed(result, "invariants") == {at: ["status"]}


@pytest.mark.parametrize("release", [FULL, COARSE], ids=["full", "coarse"])
def test_a_sensitive_column_the_profile_does_not_hold_is_listed_for_no_fact(tmp_path, release):
    result = _profile(
        tmp_path,
        _contract(amount=None, status="confidential"),
        _request(status=False, facts=["large"]),
        release,
    )
    assert [each["name"] for each in result.document["invariants"]] == ["dues.large"]
    assert _listed(result, "invariants") == {}


@pytest.mark.parametrize("release", [FULL, COARSE], ids=["full", "coarse"])
def test_a_sensitive_column_the_profile_does_not_hold_is_listed_for_no_calendar(tmp_path, release):
    result = _profile(
        tmp_path,
        _contract(amount=None, status="confidential"),
        _request(status=False, facts=[], calendar=True),
        release,
    )
    assert result.document["tables"]["dues"]["calendar"]
    assert _listed(result, "tables") == {}


@pytest.mark.parametrize("release", [FULL, COARSE], ids=["full", "coarse"])
def test_a_held_sensitive_column_is_not_listed_for_a_calendar_of_another_column(tmp_path, release):
    result = _profile(
        tmp_path,
        _contract(amount=None, status="confidential"),
        _request(status=True, facts=[], calendar=True),
        release,
    )
    assert result.document["tables"]["dues"]["calendar"]
    assert [at for at in _listed(result, "tables") if "/calendar/" in at] == []


HELD = {"t": frozenset({"status", "name"})}


def _table(**sections: Any) -> Dict[str, Any]:
    columns = {each: {"domain": "category"} for each in ("status", "name", "s", "e", "k", "c")}
    return {"tables": {"t": {"columns": columns, **sections}}}


def _stat(**more: Any) -> Dict[str, Any]:
    return {"definition": "levelHistogram/1", "groups": [{"status": "F", "name": "T"}], **more}


def test_a_history_is_attributed_by_the_columns_it_names_not_by_a_key():
    history = {
        "entity": ["k"],
        "start": "s",
        "end": "e",
        "chain": _stat(),
        "columns": {"c": {"initial": _stat()}},
    }
    assert conf.sensitive_statistics(_table(history=history), HELD) == []
    tracked = {**history, "columns": {"status": {"initial": _stat()}}}
    entries = conf.sensitive_statistics(_table(history=tracked), HELD)
    assert entries
    assert all(each["columns"] == [{"table": "t", "column": "status"}] for each in entries)


def test_a_date_pair_is_attributed_by_its_start_and_end_and_its_group_by():
    pair = {"start": "s", "end": "e", "statistics": [_stat()]}
    assert conf.sensitive_statistics(_table(datePairs=[pair]), HELD) == []
    grouped = {**pair, "statistics": [_stat(groupBy="name")]}
    (entry,) = conf.sensitive_statistics(_table(datePairs=[grouped]), HELD)
    assert entry["columns"] == [{"table": "t", "column": "name"}]


def test_a_calendar_entry_is_attributed_by_its_column():
    assert (
        conf.sensitive_statistics(_table(calendar=[{"column": "s", "stat": _stat()}]), HELD) == []
    )
    (entry,) = conf.sensitive_statistics(
        _table(calendar=[{"column": "status", "stat": _stat()}]), HELD
    )
    assert entry["columns"] == [{"table": "t", "column": "status"}]


def test_a_fact_whose_columns_are_not_given_is_listed_with_the_sensitive_columns_held():
    document = {
        "tables": {"t": {"columns": {"status": {}, "other": {}}}, "u": {"columns": {"name": {}}}},
        "invariants": [{"name": "t.rule", "statistics": [_stat()]}],
    }
    (entry,) = conf.sensitive_statistics(document, HELD)
    assert entry["columns"] == [{"table": "t", "column": "status"}]
    given = conf.sensitive_statistics(document, HELD, facts_read={"t.rule": [("t", "other")]})
    assert given == []


def test_a_fact_of_no_known_table_is_listed_under_every_sensitive_column_held():
    document = {
        "tables": {"t": {"columns": {"status": {}, "other": {}}}, "u": {"columns": {"name": {}}}},
        "invariants": [{"name": "garden.rule", "statistics": [_stat()]}],
    }
    (entry,) = conf.sensitive_statistics(document, HELD)
    assert entry["columns"] == [{"table": "t", "column": "status"}]
    (again,) = conf.sensitive_statistics(document, HELD, facts_read={"library.rule": []})
    assert again["columns"] == [{"table": "t", "column": "status"}]


def test_a_coarse_check_refuses_a_date_pair_grouped_by_a_sensitive_column():
    pair = {"start": "s", "end": "e", "statistics": [_stat(groupBy="status")]}
    with pytest.raises(conf.ConfidentialityError):
        conf.check_coarse(_table(datePairs=[pair]), HELD, conf.DEFAULT_COARSENING)
    plain = {"start": "s", "end": "e", "statistics": [_stat()]}
    conf.check_coarse(_table(datePairs=[plain]), HELD, conf.DEFAULT_COARSENING)


@pytest.mark.parametrize("release", [FULL, COARSE], ids=["full", "coarse"])
def test_a_column_named_definition_does_not_stop_a_release_tier(tmp_path, release):
    built = _contract(amount="confidential", status=None)
    built["exposes"][0]["contract"]["schema"].append({"name": "definition", "type": "string"})
    columns = dict(COLUMNS)
    columns["definition"] = {"domain": "category"}
    request = load_backend().read_request(
        json.dumps({"_schemaURL": URL, "tables": {"dues": {"rowCount": True, "columns": columns}}}),
        name="dues.yml",
    )
    rows = [{**each, "definition": "abc"[n % 3]} for n, each in enumerate(_rows())]
    result = _gym.profile(built, _gym.write(tmp_path, rows), request=request, release=release)
    assert "definition" in result.document["tables"]["dues"]["columns"]
    assert result.document["confidentiality"]["tier"] == list(release.tiers)


def test_a_statistic_is_found_by_its_definition_field_not_by_a_key_named_definition():
    document = _table()
    document["tables"]["t"]["columns"]["definition"] = {
        "domain": "category",
        "statistics": [_stat()],
    }
    entries = conf.sensitive_statistics(document, HELD)
    assert entries == []
    document["tables"]["t"]["columns"]["status"]["statistics"] = [_stat()]
    (entry,) = conf.sensitive_statistics(document, HELD)
    assert entry["at"] == "/tables/t/columns/status/statistics/0"


def test_the_held_sensitive_columns_are_computed_once_for_each_query(monkeypatch):
    columns = {f"c{n}": {"domain": "category"} for n in range(30)}
    held = {"t": frozenset(columns)}
    reads = [("t", name) for name in columns]
    document = {
        "tables": {"t": {"columns": columns}},
        "queries": [{"name": f"q{n}", "statistics": [_stat()]} for n in range(4)],
    }
    queried = {f"q{n}": reads for n in range(4)}
    calls = []
    original = conf._held

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(conf, "_held", counting)
    entries = conf.sensitive_statistics(document, held, reads=queried)
    assert len(entries) == 4
    assert all(len(each["columns"]) == 30 for each in entries)
    # one call for the query's unknown set and one for its reads: not one per column read
    assert len(calls) <= 2 * 4


def test_a_coarse_check_refuses_a_fact_that_reads_a_sensitive_column():
    document = {
        **_table(),
        "invariants": [{"name": "t.rule", "statistics": [_stat()]}],
    }
    limits = conf.DEFAULT_COARSENING
    with pytest.raises(conf.ConfidentialityError, match=r"invariants\[0\]"):
        conf.check_coarse(document, HELD, limits, facts_read={"t.rule": [("t", "status")]})
    with pytest.raises(conf.ConfidentialityError, match="not known"):
        conf.check_coarse(document, HELD, limits)
    with pytest.raises(conf.ConfidentialityError, match=r"invariants\[0\]"):
        conf.check_coarse(document, HELD, limits, facts_read={})
    conf.check_coarse(document, HELD, limits, facts_read={"t.rule": [("t", "s")]})
    conf.check_coarse(document, {"t": frozenset()}, limits)


@pytest.mark.parametrize(
    "statistic", ["not an object", None, 3, _stat(groupBy=["status"]), _stat(groupBy={"a": 1})]
)
def test_a_coarse_check_refuses_a_malformed_date_pair_statistic_by_name(statistic):
    pair = {"start": "s", "end": "e", "statistics": [statistic]}
    with pytest.raises(conf.ConfidentialityError, match=r"datePairs.*malformed"):
        conf.check_coarse(_table(datePairs=[pair]), HELD, conf.DEFAULT_COARSENING)
