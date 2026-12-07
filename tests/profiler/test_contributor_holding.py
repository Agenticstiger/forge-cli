# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table that declares a contributor key is checked by contributor, not by record.

The records are a gym's dues, paid by clubs: a region's mean is withheld when one club holds most
of its total through many small payments, however evenly the payments themselves are spread.
"""

from __future__ import annotations

import copy
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.profiler import _stats, disclosure
from fluid_build.profiler.bundle import BundleBlock
from fluid_build.profiler.runner import ExposeSource, ProfileError, profile_expose, profile_exposes

pytestmark = pytest.mark.unit

EXPOSE = "dues"
_ABSOLUTE = {"type": "absolute", "value": "5"}
RULE = disclosure.ACRO_DEFAULT
HELD = "acro-default-by-contributor"
#: A fixed producer, so the pinned bytes do not depend on the installed version.
PRODUCER = "https://example.org/gym-profiler"

CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "gym.dues",
    "name": "Dues",
    "exposes": [
        {
            "exposeId": EXPOSE,
            "kind": "table",
            "binding": {"platform": "local", "format": "csv", "location": {"path": "d.csv"}},
            "contract": {
                "schema": [
                    {"name": "amount", "type": "decimal(10,2)"},
                    {"name": "region", "type": "string"},
                    {"name": "club", "type": "string"},
                ]
            },
        }
    ],
}

PROPERTIES: List[Dict[str, Any]] = [
    {"property": "mean", "column": "amount", "groupBy": "region", "tolerance": _ABSOLUTE},
]
BLOCK: Dict[str, Any] = {
    "records": {"min": 4, "max": 100000},
    "columns": {
        "amount": {"range": {"min": "-100", "max": "1000"}, "null": "exclude"},
        "region": {
            "support": {"values": ["north", "south", "west"]},
            "maxCardinality": 8,
            "null": "fail",
        },
    },
    "properties": PROPERTIES,
    "budget": {"maxChecksPerState": 20},
}


def _contract(key: Optional[List[str]] = None) -> Dict[str, Any]:
    built = copy.deepcopy(CONTRACT)
    if key is not None:
        built["exposes"][0]["policy"] = {"privacy": {"contributorKey": key}}
    return built


def _write(tmp_path: Path, rows: List[Dict[str, Any]]) -> str:
    import json

    path = tmp_path / "d.ndjson"
    path.write_text("\n".join(json.dumps(each) for each in rows) + "\n", encoding="utf-8")
    return str(path)


def _profile(tmp_path, rows, key=("club",), block=BLOCK, **options):
    return profile_expose(
        _contract(None if key is None else list(key)),
        EXPOSE,
        source=_write(tmp_path, rows),
        backend=_stats.load_backend(),
        cwd=tmp_path,
        bundle=BundleBlock(raw=block, simulation="s.flux.yml", expose_id=EXPOSE),
        **options,
    )


def _checked(result) -> None:
    _stats.load_backend().check_document(result.canonical.decode("utf-8"))


def _entry(result, column="amount", definition="mean/1", group_by="region"):
    columns = result.document["tables"][EXPOSE]["columns"]
    (found,) = [
        each
        for each in columns[column]["statistics"]
        if each["definition"] == definition and each.get("groupBy") == group_by
    ]
    return found


def _group(entry, key):
    (found,) = [each for each in entry["groups"] if each["group"] == key]
    return found


def _dues(*, dominated: bool = True) -> List[Dict[str, Any]]:
    """North: one club pays 60 small dues (8 to 12) and twelve clubs one due of 1 to 5 each.

    No payment is large, and the payments hold many values, so every per-record check passes;
    one club holds nearly all of the region's total. South and west are paid by twelve clubs, and
    so is north without ``dominated``.
    """
    rows = []
    if dominated:
        for n in range(60):
            rows.append({"amount": str(8 + n % 5), "region": "north", "club": "big"})
        for n in range(12):
            rows.append({"amount": str(1 + n % 5), "region": "north", "club": f"small{n:02d}"})
    else:
        for n in range(48):
            rows.append(
                {"amount": str(4 + (n * 5) % 9), "region": "north", "club": f"club{n % 12:02d}"}
            )
    for region in ("south", "west"):
        for n in range(48):
            rows.append(
                {"amount": str(5 + (n * 7) % 9), "region": region, "club": f"club{n % 12:02d}"}
            )
    return rows


def _totals(rows, region) -> Dict[Any, int]:
    totals: Dict[Any, int] = defaultdict(int)
    for each in rows:
        if each["region"] == region:
            totals[each["club"]] += int(each["amount"])
    return dict(totals)


# -- the gap, and its close --------------------------------------------------------------------


def test_without_a_key_the_dominated_region_is_published(tmp_path):
    result = _profile(tmp_path, _dues(), key=None)
    entry = _entry(result)
    assert entry["disclosure"] == "acro-default"
    assert _group(entry, "north")["status"] == "F"
    _checked(result)


def test_a_region_one_club_holds_most_of_is_withheld_by_contributor(tmp_path):
    result = _profile(tmp_path, _dues())
    entry = _entry(result)
    assert entry["disclosure"] == HELD
    assert _group(entry, "north")["status"] in ("O", "T", "M")
    assert HELD in result.document["disclosureRules"]
    assert result.document["disclosureRules"][HELD] == RULE.to_document()
    _checked(result)


@pytest.mark.parametrize("dominated", [False, True])
def test_every_released_cell_passes_the_checks_on_the_contributors_totals(tmp_path, dominated):
    rows = _dues(dominated=dominated)
    result = _profile(tmp_path, rows)
    entry = _entry(result)
    released = [each for each in entry["groups"] if each["status"] == "F"]
    assert released or dominated, "balanced regions publish"
    assert len(released) == (0 if dominated else 3)
    for group in released:
        totals = list(_totals(rows, group["group"]).values())
        assert all(each >= 0 for each in totals)
        assert len([each for each in totals if each]) >= RULE.minimum_cell
        assert disclosure.check_sum(totals, RULE).published
        assert disclosure.check_magnitude(totals, RULE).published
    _checked(result)


def test_the_minimum_cell_counts_contributors(tmp_path):
    rows = _dues()
    rows = [each for each in rows if each["region"] != "west"]
    for n in range(12):  # twelve records, three clubs
        rows.append({"amount": str(1 + n % 7), "region": "west", "club": f"trio{n % 3}"})
    result = _profile(tmp_path, rows)
    assert _group(_entry(result), "west")["status"] == "A"
    _checked(result)


# -- the ungrouped sum and mean ----------------------------------------------------------------

FEES: Dict[str, Any] = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "gym.fees",
    "name": "Fees",
    "exposes": [
        {
            "exposeId": "fees",
            "kind": "table",
            "binding": {"platform": "local", "format": "csv", "location": {"path": "f.csv"}},
            "contract": {
                "schema": [
                    {"name": "fee", "type": "decimal(10,2)"},
                    {"name": "club", "type": "string"},
                ]
            },
            "policy": {"privacy": {"contributorKey": ["club"]}},
        }
    ],
}


def _fees(rows, key=True, tmp_path=None):
    built = copy.deepcopy(FEES)
    if not key:
        del built["exposes"][0]["policy"]
    return profile_exposes(
        built,
        [ExposeSource("fees", _write(tmp_path, rows))],
        backend=_stats.load_backend(),
        cwd=tmp_path,
    )


def _fee_rows() -> List[Dict[str, Any]]:
    rows = [{"fee": str(8 + n % 5), "club": "big"} for n in range(60)]
    rows += [{"fee": str(1 + n % 5), "club": f"small{n:02d}"} for n in range(12)]
    return rows


def _fee_column(result):
    return result.document["tables"]["fees"]["columns"]["fee"]


def test_the_ungrouped_sum_and_mean_are_checked_by_contributor(tmp_path):
    held = _fees(_fee_rows(), tmp_path=tmp_path)
    column = _fee_column(held)
    assert column["metrics"]["sum"]["disclosure"] == HELD
    assert column["metrics"]["sum"]["status"] in ("O", "T", "M")
    assert column["metrics"]["count"]["disclosure"] == "acro-default"
    (mean,) = [each for each in column["statistics"] if each["definition"] == "mean/1"]
    assert mean["disclosure"] == HELD
    assert mean["groups"][0]["status"] in ("O", "T", "M")
    assert HELD in held.document["disclosureRules"]
    _checked(held)
    plain = _fees(_fee_rows(), key=False, tmp_path=tmp_path)
    assert _fee_column(plain)["metrics"]["sum"]["status"] == "F"
    assert _fee_column(plain)["metrics"]["sum"]["disclosure"] == "acro-default"


def test_a_negative_contributor_total_withholds_the_statistic_and_is_named(tmp_path):
    rows = [{"fee": str(1 + n % 9), "club": f"club{n % 12:02d}"} for n in range(48)]
    rows += [{"fee": "-30", "club": "refunds"}, {"fee": "-20", "club": "refunds"}]
    rows += [{"fee": "-17", "club": "refunds"}]
    result = _fees(rows, tmp_path=tmp_path)
    column = _fee_column(result)
    assert column["metrics"]["sum"]["status"] == "C"
    (mean,) = [each for each in column["statistics"] if each["definition"] == "mean/1"]
    assert mean["groups"][0]["status"] == "C"
    named = [each for each in result.not_measured if "total is negative" in each[1]]
    assert named
    assert any("fees.fee" in what and "sum" in what for what, _ in named)
    text = repr(named)
    assert "-67" not in text and "67" not in text
    _checked(result)


def test_records_with_a_null_key_part_are_one_contributor(tmp_path):
    rows = [{"fee": str(1 + n % 9), "club": None} for n in range(40)]
    result = _fees(rows, tmp_path=tmp_path)
    assert _fee_column(result)["metrics"]["sum"]["status"] == "A"
    rows = [{"fee": str(1 + n % 9), "club": f"c{n:02d}"} for n in range(40)]
    assert _fee_column(_fees(rows, tmp_path=tmp_path))["metrics"]["sum"]["status"] == "F"


# -- a key that is not a column ----------------------------------------------------------------


def test_a_key_naming_an_undeclared_column_is_refused_before_reading_by_name(tmp_path):
    with pytest.raises(ProfileError) as caught:
        profile_expose(
            _contract(["club", "nope"]),
            EXPOSE,
            source=str(tmp_path / "does-not-exist.ndjson"),
            backend=_stats.load_backend(),
            cwd=tmp_path,
        )
    assert "nope" in str(caught.value)
    assert caught.value.event == "profile_contributor_key_refused"


def test_a_key_that_is_not_a_list_of_distinct_names_is_refused(tmp_path):
    for bad in ([], ["club", "club"], "club", [1]):
        built = _contract()
        built["exposes"][0]["policy"] = {"privacy": {"contributorKey": bad}}
        with pytest.raises(ProfileError) as caught:
            profile_expose(
                built,
                EXPOSE,
                source=str(tmp_path / "does-not-exist.ndjson"),
                backend=_stats.load_backend(),
                cwd=tmp_path,
            )
        assert caught.value.event == "profile_contributor_key_refused"


# -- no key, no change -------------------------------------------------------------------------


@pytest.mark.parametrize("version", [None, "0.0.1"])
def test_a_table_without_a_key_keeps_the_bytes_it_had(tmp_path, monkeypatch, version):
    import fluid_build

    if version is not None:
        monkeypatch.setattr(fluid_build, "__version__", version)
    fixture = Path(__file__).parent / "fixtures" / "gym" / "dues.no-key.profile.json"
    result = _profile(tmp_path, _dues(), key=None, producer=PRODUCER)
    assert result.canonical == fixture.read_bytes()


def test_a_key_column_read_only_for_the_key_is_dropped_from_the_read():
    from fluid_build.profiler import runner, sources

    read = sources.SourceColumns("t", 3, {"amount": [1, 2, 3], "club": ["a", "a", None]})
    held = runner._held(read, "dues", ["club"], ["club"])
    assert set(held.values) == {"amount"}
    assert held.owners is not None and held.owners.keys == (("a",), ("a",), None)
    assert runner._held(read, "dues", [], []) is read


# -- the minimum cell names what it counts -----------------------------------------------------


def test_a_minimum_cell_checked_by_contributor_says_contributors_not_records():
    totals = [1, 2, 3]
    plain = disclosure.check_sum(totals, RULE)
    assert plain.reason == f"fewer than {RULE.minimum_cell} records contribute to the sum"
    # too few records: the record-level check fires first, as without a key
    few = disclosure.check_sum_held([("a",), ("b",), ("c",)], totals, RULE)
    assert few.status == disclosure.SMALL_COUNT and few.reason == plain.reason
    # enough records, too few contributors: the contributor-level check says contributors
    many = [1, 2, 3, 4] * 3
    held = disclosure.check_sum_held([("a",), ("b",), ("c",), ("d",)] * 3, many, RULE)
    assert held.status == disclosure.SMALL_COUNT
    assert held.reason == f"fewer than {RULE.minimum_cell} contributors contribute to the sum"
    values = [1, 2, 3] * 5
    owners = [("a",), ("b",), ("c",)] * 5
    mean = disclosure.check_mean(values, values, 16, RULE, owners)
    assert mean.status == disclosure.SMALL_COUNT
    assert "contributors" in mean.reason and "records" not in mean.reason
    sparse = [1, 2, 3, *([0] * 12)]
    unkeyed = disclosure.check_mean(sparse, sparse, 16, RULE)
    assert "records" in unkeyed.reason and "contributors" not in unkeyed.reason


def test_the_reason_a_grouped_cell_is_small_names_contributors_when_keyed(tmp_path):
    rows = [each for each in _dues() if each["region"] != "west"]
    for n in range(12):  # twelve records, three clubs
        rows.append({"amount": str(1 + n % 7), "region": "west", "club": f"trio{n % 3}"})
    reasons = []
    real = disclosure.check_sum

    def spy(*args, **kwargs):
        verdict = real(*args, **kwargs)
        reasons.append(verdict.reason)
        return verdict

    import unittest.mock as mock

    with mock.patch.object(disclosure, "check_sum", spy):
        _profile(tmp_path, rows)
    small = [each for each in reasons if each and each.startswith("fewer than")]
    assert small and all("contributors contribute" in each for each in small)


# -- a key beside the distorted tier -------------------------------------------------------------


def test_the_holding_step_runs_on_the_distorted_records_and_the_key_is_never_published(
    tmp_path, monkeypatch
):
    import unittest.mock as mock

    # the distortion's own secret, set here: the test does not lean on another module's fixture
    secret = "gym-profile-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", secret)

    from fluid_build.profiler import confidentiality as conf
    from tests.profiler import _gym
    from tests.profiler.test_tier_distorted import contract, rows

    built = contract(rules=("amount", "paid_on"), contributor=True)
    # the key column is one the privacy block withholds: it is read, for the distortion and the
    # holding step, and never published
    built["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [{"expose": "dues", "column": "club"}],
    }
    source = _gym.write(tmp_path, rows())
    for tier in (("distorted",), ("coarse", "distorted")):
        seen = []
        real = disclosure.check_sum_held

        def spy(owners, values, rule, _real=real, _seen=seen):
            _seen.append((len(set(owners)), sum(values)))
            return _real(owners, values, rule)

        release = conf.Release(tier, conf.DEFAULT_COARSENING if "coarse" in tier else None)
        with mock.patch.object(disclosure, "check_sum_held", spy):
            result = _gym.profile(built, source, release=release)
        _checked(result)
        column = result.document["tables"]["dues"]["columns"]["amount"]
        assert column["metrics"]["sum"]["disclosure"] == HELD
        assert HELD in result.document["disclosureRules"]
        assert b"club" not in result.canonical
        # the undistorted records are checked first (the band), the distorted ones are released
        assert len(seen) == 2 and seen[0][1] != seen[1][1]
        assert seen[0][0] == seen[1][0] == 12


# -- a key only ever makes the checks stricter ----------------------------------------------------


def _late_rows() -> List[Dict[str, Any]]:
    """A 0/1 column: 40 clubs, club n pays n % 7 + 3 dues, the first (n % 4) of them late."""
    rows = []
    for n in range(40):
        for m in range(n % 7 + 3):
            rows.append({"fee": "1" if m < n % 4 else "0", "club": f"c{n:02d}"})
    rows.append({"fee": "1", "club": "c00"})
    rows.append({"fee": "0", "club": "c01"})
    return rows


def test_a_two_valued_column_is_withheld_with_a_key_as_without_one(tmp_path):
    rows = _late_rows()
    plain = _fee_column(_fees(rows, key=False, tmp_path=tmp_path))
    held = _fee_column(_fees(rows, tmp_path=tmp_path))
    assert plain["metrics"]["sum"]["status"] == "C"
    assert held["metrics"]["sum"]["status"] == "C"
    (mean,) = [each for each in held["statistics"] if each["definition"] == "mean/1"]
    assert mean["groups"][0]["status"] == "C"
    assert "value" not in held["metrics"]["sum"]


def test_a_grouped_mean_of_a_two_valued_column_is_withheld_with_a_key(tmp_path):
    rows = []
    for region in ("north", "south", "west"):
        for club in range(16):
            for due in range(club % 5 + 3):
                rows.append(
                    {
                        "amount": "1" if due < club % 4 else "0",
                        "region": region,
                        "club": f"club{club:02d}",
                    }
                )
    plain = _profile(tmp_path, rows, key=None)
    held = _profile(tmp_path, rows)
    for region in ("north", "south", "west"):
        assert _group(_entry(plain, "amount"), region)["status"] == "C"
        assert _group(_entry(held, "amount"), region)["status"] == "C"
    _checked(held)


# -- the review of the groups a negative total names ----------------------------------------------


def test_a_negative_total_in_a_group_the_profile_withholds_is_not_named(tmp_path):
    rows = _dues(dominated=False)
    rows = [each for each in rows if each["region"] != "south"]
    rows += [{"amount": "-5", "region": "south", "club": "club00"} for _ in range(3)]
    result = _profile(tmp_path, rows)
    assert _group(_entry(result, "amount"), "south")["status"] == "A"
    assert not [each for each in result.not_measured if "total is negative" in each[1]]


# -- a mismatch between the owners and the read is an internal error ------------------------------


def test_owners_that_do_not_pair_with_the_read_are_an_internal_error():
    from fluid_build.profiler import holding, runner

    owners = holding.Owners("dues", (("a",), ("b",)))
    with pytest.raises(AssertionError):
        runner._present_owners([1, 2, 3], owners)
    assert runner._present_owners([1, None], owners) == [("a",)]


def test_active_days_owners_shorter_than_the_rows_are_an_internal_error():
    from collections import Counter

    from fluid_build.profiler import dates, holding

    owners = holding.Owners("members", (("a",), ("b",)))
    with pytest.raises(AssertionError):
        dates._days_metric(_stats.load_backend(), RULE, Counter(), {0: 3, 5: 4}, owners)


# -- the reasons say what the check reads ---------------------------------------------------------


def test_a_dominance_reason_under_a_key_says_contributors():
    owners = [("big",)] * 30 + [(f"small{n}",) for n in range(12)]
    values = [8 + n % 5 for n in range(30)] + [1 + n % 5 for n in range(12)]
    verdict = disclosure.check_sum_held(owners, values, RULE)
    assert not verdict.published
    assert "contributor" in verdict.reason and "record" not in verdict.reason


# -- a key only adds strictness: netting inside a contributor relaxes no record-level check ---------


def _refund_owners_and_values():
    # club00 holds +3000 and -2990 (net +10) beside twenty clubs with one payment each: per
    # record, two payments make up nearly all of the absolute total; per contributor, none does
    owners = [("club00",), ("club00",)] + [(f"club{n:02d}",) for n in range(1, 21)]
    values = [3000, -2990] + [10 + n for n in range(1, 21)]
    return owners, values


def test_offsetting_records_in_one_contributor_do_not_relax_the_record_level_check():
    owners, values = _refund_owners_and_values()
    plain = disclosure.check_sum(values, RULE)
    held = disclosure.check_sum_held(owners, values, RULE)
    assert plain.status == "T"
    assert (held.status, held.reason) == (plain.status, plain.reason)
    encoded = [value << 16 for value in values]
    for given in (None, owners):
        assert disclosure.check_mean(values, encoded, 16, RULE, given).status == "T"


def test_a_cancelled_total_counts_as_no_contributor_when_zeros_are_not_disclosive():
    import dataclasses

    rule = dataclasses.replace(RULE, zeros_disclosive=False)
    owners = [("a",), ("a",)] + [(f"z{n}",) for n in range(30)]
    values = [5, -5] + [0] * 30
    assert disclosure.check_sum(values, rule).status == "A"
    assert disclosure.check_sum_held(owners, values, rule).status == "A"


def test_offsetting_records_in_one_club_are_withheld_with_a_key_as_without_one(tmp_path):
    rows = [{"amount": "3000", "region": "north", "club": "club00"}]
    rows += [{"amount": "-2990", "region": "north", "club": "club00"}]
    rows += [
        {"amount": str(10 + n), "region": "north", "club": f"club{n:02d}"} for n in range(1, 21)
    ]
    block = copy.deepcopy(BLOCK)
    block["columns"]["amount"]["range"] = {"min": "-5000", "max": "5000"}
    block["columns"]["region"]["support"] = {"values": ["north"]}
    plain = _profile(tmp_path, rows, key=None, block=block)
    held = _profile(tmp_path, rows, block=block)
    assert _group(_entry(plain), "north")["status"] == "T"
    assert _group(_entry(held), "north")["status"] == "T"
    _checked(held)
    for key in (None, ("club",)):
        built = _contract(None if key is None else list(key))
        result = profile_exposes(
            built,
            [ExposeSource(EXPOSE, _write(tmp_path, rows))],
            backend=_stats.load_backend(),
            cwd=tmp_path,
        )
        column = result.document["tables"][EXPOSE]["columns"]["amount"]
        assert column["metrics"]["sum"]["status"] == "T"
        (mean,) = [each for each in column["statistics"] if each["definition"] == "mean/1"]
        assert mean["groups"][0]["status"] == "T"
