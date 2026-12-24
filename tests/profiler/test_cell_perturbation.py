# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A sensitive sum that dominance would withhold is released with cell perturbation when the
contract opts in (``policy.privacy.sensitiveSums: perturb``).

The records are a gym's dues, paid by clubs and grouped by region. One club dominates two regions,
two clubs hold most of a third, and the rest are paid by a dozen clubs each. Secrets come from the
distortion tests' world and are read from the environment, as a run reads them.
"""

from __future__ import annotations

import copy
import decimal
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.distortion import _cells
from fluid_build.distortion._keys import SecretSource, read_key
from fluid_build.profiler import (
    _stats,
    calendars,
    confidentiality,
    disclosure,
    distorted,
    perturbed,
    review,
    runner,
    sources,
)
from fluid_build.profiler.bundle import BundleBlock
from fluid_build.profiler.runner import ExposeSource, ProfileError, profile_exposes
from tests._growth_support import assert_linear_growth
from tests.distortion._world import OTHER_SECRET, SECRET

pytestmark = pytest.mark.unit

EXPOSE = "dues"
TWO_SOURCES = {
    "secretEnv": "FLUID_DISTORTION_A_KEY",  # pragma: allowlist secret
    "secretKeyring": "distortion.an-entry",  # pragma: allowlist secret
}
LOWER_ENV = {"secretEnv": "lower"}  # pragma: allowlist secret
OTHER_ENV = "FLUID_DISTORTION_OTHER_SUMS"  # pragma: allowlist secret
SECRET_ENV = "FLUID_DISTORTION_SECRET"  # pragma: allowlist secret (a variable name)
_ABSOLUTE = {"type": "absolute", "value": "5"}
GRID = 2**16
RULE = disclosure.ACRO_DEFAULT
P = RULE.p

REGIONS = ("harbor", "hill", "grove", "meadow", "orchard", "park", "quay", "ridge")
DOMINATED = ("harbor", "hill", "grove")


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)


def _refuse_to_read(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("a record was read")


@pytest.fixture
def no_reading(monkeypatch):
    monkeypatch.setattr(sources, "read_columns", _refuse_to_read)


# -- the world ---------------------------------------------------------------------------------


def contract(
    *,
    perturb: bool = True,
    key: Optional[Sequence[str]] = ("club",),
    perturbation: Optional[Dict[str, Any]] = None,
    sums: Optional[str] = None,
    masking: Optional[List[Dict[str, Any]]] = None,
    sensitivity: Optional[str] = "confidential",
    top: Optional[Dict[str, Any]] = None,
    group_by: Optional[Sequence[str]] = ("region",),
    amount_type: str = "decimal(10,2)",
    amount_rules: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    amount: Dict[str, Any] = {"name": "amount", "type": amount_type}
    if amount_rules is not None:
        amount["validationRules"] = amount_rules
    if sensitivity is not None:
        amount["sensitivity"] = sensitivity
    privacy: Dict[str, Any] = {}
    if key is not None:
        privacy["contributorKey"] = list(key)
    if perturb:
        privacy["sensitiveSums"] = "perturb"
    if sums is not None:
        privacy["sensitiveSums"] = sums
    if perturbation is not None or privacy.get("sensitiveSums") == "perturb":
        named: Dict[str, Any] = {}
        if privacy.get("sensitiveSums") == "perturb" and group_by is not None:
            named["groupBy"] = list(group_by)
        named.update(perturbation or {})
        privacy["perturbation"] = named
    if masking is not None:
        privacy["masking"] = masking
    built: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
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
                        amount,
                        {"name": "region", "type": "string"},
                        {"name": "club", "type": "string"},
                        {"name": "term", "type": "string"},
                        {"name": "zone", "type": "string"},
                    ]
                },
                "policy": {"privacy": privacy},
            }
        ],
    }
    if top is not None:
        built["privacy"] = top
    return built


ZONES = {
    "harbor": "z1",
    "meadow": "z1",
    "hill": "z2",
    "orchard": "z2",
    "grove": "z3",
    "park": "z3",
    "quay": "z4",
    "ridge": "z4",
}
_TOLERANCE = {"type": "distance", "measure": "totalVariation", "max": "0.1"}


def block(
    levels: Optional[Dict[str, Sequence[str]]] = None,
    groupings: Sequence[str] = ("region",),
    histogram: Optional[str] = None,
) -> BundleBlock:
    declared = {
        "region": REGIONS,
        "zone": sorted(set(ZONES.values())),
        "term": ("spring", "summer"),
        **(levels or {}),
    }
    columns: Dict[str, Any] = {
        "amount": {"range": {"min": "-1000", "max": "1000"}, "null": "exclude"},
        "region": {
            "support": {"values": sorted(declared["region"])},
            "maxCardinality": 16,
            "null": "fail",
        },
        "zone": {
            "support": {"values": sorted(declared["zone"])},
            "maxCardinality": 8,
            "null": "fail",
        },
        "term": {"support": {"values": ["spring", "summer"]}, "maxCardinality": 2, "null": "fail"},
    }
    properties: List[Dict[str, Any]] = [
        {"property": "mean", "column": "amount", "groupBy": each, "tolerance": _ABSOLUTE}
        for each in groupings
    ]
    if histogram is not None:
        properties.append(
            {"property": "levelHistogram", "column": histogram, "tolerance": _TOLERANCE}
        )
    raw = {
        "records": {"min": 4, "max": 100000},
        "columns": columns,
        "properties": properties,
        "budget": {"maxChecksPerState": 20},
    }
    return BundleBlock(raw=raw, simulation="s.flux.yml", expose_id=EXPOSE)


def _money(n: int, low: int = 12, spread: int = 14) -> str:
    return f"{low + (n * 7) % spread}.{(n * 25) % 100:02d}"


def _adder(rows: List[Dict[str, Any]], zones: Optional[Dict[str, str]] = None):
    """A function that adds one payment (its term in turn, its zone as *zones* has it) to *rows*."""

    def add(region: str, club: str, amount: str) -> None:
        term = "spring" if len(rows) % 2 == 0 else "summer"
        zone = (zones or {}).get(region, "z9")
        rows.append({"amount": amount, "region": region, "club": club, "term": term, "zone": zone})

    return add


def dues(
    *, dominated: Sequence[str] = DOMINATED, extra: Sequence[Tuple[str, str, str]] = ()
) -> List[Dict[str, Any]]:
    """Harbor and hill: one club pays almost all of it. Grove: two clubs. The rest: a dozen each."""
    rows: List[Dict[str, Any]] = []
    add = _adder(rows, ZONES)

    for region in REGIONS:
        if region in ("harbor", "hill") and region in dominated:
            for _ in range(60):
                add(region, "atlas", "50.00")
            for n in range(11):
                add(region, f"{region}{n:02d}", _money(n, 2, 4))
        elif region == "grove" and region in dominated:
            for _ in range(18):
                add(region, "birch", "50.00")
            for _ in range(16):
                add(region, "cedar", "50.00")
            for n in range(12):
                add(region, f"grove{n:02d}", _money(n, 6, 8))
        else:
            for n in range(36):
                add(region, f"{region}{n % 12:02d}", _money(n * 3 + len(region), 15, 40))
    add("meadow", "atlas", "20.00")
    for region, club, amount in extra:
        add(region, club, amount)
    return rows


def write(tmp_path: Path, rows: Sequence[Dict[str, Any]]) -> str:
    path = tmp_path / "d.ndjson"
    path.write_text("\n".join(json.dumps(each) for each in rows) + "\n", encoding="utf-8")
    return str(path)


def profile(
    tmp_path: Path,
    rows: Sequence[Dict[str, Any]],
    built: Optional[Dict[str, Any]] = None,
    *,
    groupings: Sequence[str] = ("region",),
    levels: Optional[Dict[str, Sequence[str]]] = None,
    histogram: Optional[str] = None,
    bundle: bool = True,
    **options: Any,
):
    found = {
        each: sorted({row[each] for row in rows if row[each] is not None})
        for each in ("region", "zone")
    }
    found.update(levels or {})
    return profile_exposes(
        built if built is not None else contract(),
        [ExposeSource(EXPOSE, write(tmp_path, rows))],
        backend=_stats.load_backend(),
        cwd=tmp_path,
        bundles={EXPOSE: block(found, groupings, histogram)} if bundle else None,
        **options,
    )


def column(result, expose: str = EXPOSE) -> Dict[str, Any]:
    found: Dict[str, Any] = result.document["tables"][expose]["columns"]["amount"]
    return found


def grouped(result, by: Optional[str] = "region", expose: str = EXPOSE) -> Dict[str, Any]:
    """The mean of the amount by the column *by* (the ungrouped one when ``None``)."""
    (found,) = [
        each
        for each in column(result, expose)["statistics"]
        if each["definition"] == "mean/1" and each.get("groupBy") == by
    ]
    return found


def group(entry: Dict[str, Any], key: str) -> Dict[str, Any]:
    (found,) = [each for each in entry["groups"] if each["group"] == key]
    return found


# -- refused before any record is read ---------------------------------------------------------


def _refused(tmp_path, built) -> ProfileError:
    with pytest.raises(ProfileError) as caught:
        profile(tmp_path, dues(), built)
    return caught.value


def test_a_missing_secret_is_refused_before_reading_and_names_where(
    tmp_path, no_reading, monkeypatch
):
    monkeypatch.delenv(SECRET_ENV)
    refused = _refused(tmp_path, contract())
    assert refused.event == "profile_perturbation_secret_missing"
    assert SECRET_ENV in str(refused)
    assert refused.context["read"].startswith("nothing")


def test_a_short_secret_is_refused_before_reading_without_its_value(
    tmp_path, no_reading, monkeypatch
):
    monkeypatch.setenv(SECRET_ENV, "tiny-secret-xyz")
    refused = _refused(tmp_path, contract())
    assert refused.event == "profile_perturbation_secret_missing"
    assert "tiny-secret-xyz" not in str(refused)


def test_a_named_variable_is_the_one_read(tmp_path, no_reading, monkeypatch):
    monkeypatch.delenv(SECRET_ENV)
    refused = _refused(tmp_path, contract(perturbation={"secretEnv": "FLUID_DISTORTION_GYM_SUMS"}))
    assert refused.event == "profile_perturbation_secret_missing"
    assert "FLUID_DISTORTION_GYM_SUMS" in str(refused)


def test_an_unset_an_empty_and_a_short_secret_are_refused_with_one_text(
    tmp_path, no_reading, monkeypatch
):
    # a contract may be someone else's, so the refusal must not tell its author which case it met
    seen = []
    for value in (None, "", "tiny-secret-xyz", "a" * 31):
        if value is None:
            monkeypatch.delenv(SECRET_ENV)
        else:
            monkeypatch.setenv(SECRET_ENV, value)
        refused = _refused(tmp_path, contract())
        assert refused.event == "profile_perturbation_secret_missing"
        seen.append((refused.event, str(refused), refused.context))
        monkeypatch.setenv(SECRET_ENV, SECRET)
    assert all(each == seen[0] for each in seen)


@pytest.mark.parametrize(
    ("member", "name"),
    [
        ("secretEnv", "AWS_SECRET_ACCESS_KEY"),  # pragma: allowlist secret
        ("secretEnv", "PATH"),
        ("secretKeyring", "snowflake.password"),  # pragma: allowlist secret
    ],
)
def test_a_secret_outside_the_distortion_namespace_is_refused_by_field_and_never_read(
    tmp_path, no_reading, monkeypatch, member, name
):
    held = "operator-credential-0123456789abcdefghijklmnop"  # pragma: allowlist secret
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", held)

    def looked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a secret outside the namespace was read")

    monkeypatch.setattr(perturbed, "read_key", looked)
    built = contract(perturbation={member: name})
    refused = _refused(tmp_path, built)
    assert refused.event == "profile_perturbation_invalid"
    assert member in str(refused)
    assert name not in str(refused) and held not in str(refused)
    # a run and `fluid validate` say the same words
    assert perturbed.contract_refusals(built) == [(EXPOSE, str(refused))]
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    assert str(_refused(tmp_path, built)) == str(refused)  # set or not, the same text


def test_a_formal_guarantee_requirement_refuses_a_perturbed_release(tmp_path, no_reading):
    refused = _refused(tmp_path, contract(top={"formalDpRequired": True}))
    assert refused.event == "profile_policy_needs_formal_privacy"


def test_perturbation_without_a_contributor_key_is_refused(tmp_path, no_reading):
    refused = _refused(tmp_path, contract(key=None))
    assert refused.event == "profile_perturbation_needs_contributor_key"
    assert "contributorKey" in str(refused)


@pytest.mark.parametrize("strategy", ["scale", "shift", "permute"])
def test_a_sensitive_column_that_a_rule_distorts_is_not_also_perturbed(
    tmp_path, no_reading, strategy
):
    refused = _refused(tmp_path, contract(masking=[{"column": "amount", "strategy": strategy}]))
    assert refused.event == "profile_perturbation_scaled_column"
    assert "amount" in str(refused)


@pytest.mark.parametrize("sums", [None, "suppress"])
def test_perturbation_settings_without_the_opt_in_are_refused(tmp_path, no_reading, sums):
    built = contract(perturb=False, sums=sums, perturbation={"basePercent": 20})
    refused = _refused(tmp_path, built)
    assert refused.event == "profile_perturbation_not_opted_in"


@pytest.mark.parametrize(
    "perturbation",
    [
        {"basePercent": 5},
        {"basePercent": 101},
        {"basePercent": "ten"},
        TWO_SOURCES,
        LOWER_ENV,
        {"unknown": 1},
    ],
)
def test_a_perturbation_block_the_schema_refuses_is_refused_before_reading(
    tmp_path, no_reading, perturbation
):
    refused = _refused(tmp_path, contract(perturbation=perturbation))
    assert refused.event == "profile_perturbation_invalid"


def test_an_unknown_opt_in_value_is_refused(tmp_path, no_reading):
    refused = _refused(tmp_path, contract(perturb=False, sums="noise"))
    assert refused.event == "profile_perturbation_invalid"


# -- what the records measure ------------------------------------------------------------------


def contributor_totals(
    rows: Sequence[Dict[str, Any]], region: Optional[str] = None
) -> List[Fraction]:
    found: Dict[str, Fraction] = defaultdict(Fraction)
    for each in rows:
        if region is None or each["region"] == region:
            found[each["club"]] += Fraction(each["amount"])
    return list(found.values())


def measured_sum(rows: Sequence[Dict[str, Any]], region: Optional[str] = None) -> Fraction:
    return sum(contributor_totals(rows, region), Fraction(0))


def measured_sx(rows: Sequence[Dict[str, Any]], region: str) -> int:
    return sum(
        (Fraction(each["amount"]) * GRID).__floor__() for each in rows if each["region"] == region
    )


def released_sum(result) -> Fraction:
    return Fraction(column(result)["metrics"]["sum"]["value"])


def released_cell(result, region: str) -> Fraction:
    return Fraction(int(group(grouped(result), region)["Sx"]), GRID)


def ungrouped(result) -> Dict[str, Any]:
    return grouped(result, None)


def leaves(node: Any) -> List[Any]:
    if isinstance(node, dict):
        return [leaf for each in node.values() for leaf in leaves(each)]
    if isinstance(node, list):
        return [leaf for each in node for leaf in leaves(each)]
    return [node]


def perturbed_entries(result) -> List[Dict[str, Any]]:
    block = result.document["confidentiality"]
    return [each for each in block.get("sensitiveStatistics", ()) if each.get("perturbed")]


def without_sums(plain, name: str = "amount") -> Tuple[Dict[str, Any], int]:
    """The tables of a run that left a column as the checks wrote it, with every figure of it that
    states a sum withheld as a secondary suppression: what a fallback writes. And how many figures
    that moved from published to withheld."""
    tables: Dict[str, Any] = json.loads(json.dumps(plain.document["tables"]))
    moved = 0
    for table in tables.values():
        entry = table["columns"][name]
        written = entry.get("metrics", {}).get("sum")
        if written is not None and written["status"] == "F":
            entry["metrics"]["sum"] = {
                each: written[each] for each in ("definition", "status", "sampleSize", "disclosure")
            }
            entry["metrics"]["sum"]["status"] = "D"
            moved += 1
        found = list(entry.get("statistics", ()))
        found += [
            statistic
            for period in table.get("periods", ())
            for statistic in period.get("statistics", ())
            if statistic.get("of") == name
        ]
        for statistic in found:
            if statistic.get("definition") != "mean/1":
                continue
            for at, each in enumerate(statistic["groups"]):
                if each["status"] == "F":
                    statistic["groups"][at] = {"group": each["group"], "status": "D"}
                    moved += 1
    return tables, moved


def assert_falls_back_with_sums_withheld(result, plain) -> None:
    """*result* is *plain* with the column's sums withheld, and its tallies say so."""
    expected, moved = without_sums(plain)
    assert result.document["tables"] == expected
    assert result.published == plain.published - moved
    assert result.withheld.get("D", 0) == plain.withheld.get("D", 0) + moved


def stated_sums(result, name: str = "amount") -> List[Fraction]:
    """Every figure of the column that a profile states as a sum, each as the number it is."""
    table = result.document["tables"][EXPOSE]
    entry = table["columns"][name]
    found: List[Fraction] = []
    written = entry.get("metrics", {}).get("sum", {})
    if "value" in written:
        found.append(Fraction(written["value"]))
    statistics = list(entry.get("statistics", ()))
    statistics += [
        statistic
        for period in table.get("periods", ())
        for statistic in period.get("statistics", ())
        if statistic.get("of") == name
    ]
    for statistic in statistics:
        if statistic.get("definition") == "mean/1":
            found.extend(
                Fraction(int(each["Sx"]), GRID) for each in statistic["groups"] if "Sx" in each
            )
    return found


def suppressed(tmp_path, rows, **options):
    return profile(tmp_path, rows, contract(perturb=False), **options)


# -- off by default ----------------------------------------------------------------------------


def test_without_the_opt_in_the_bytes_do_not_change(tmp_path):
    rows = dues()
    bare = suppressed(tmp_path, rows)
    explicit = profile(tmp_path, rows, contract(perturb=False, sums="suppress"))
    assert explicit.canonical == bare.canonical
    assert "confidentiality" not in bare.document
    assert b"perturbed" not in bare.canonical
    for each in (bare, explicit):
        for status in ("O", "T"):
            assert status in {each_group["status"] for each_group in grouped(each)["groups"]}


def test_a_full_release_without_the_opt_in_holds_no_perturbed_entry(tmp_path):
    result = suppressed(tmp_path, dues(), release=confidentiality.Release(("full",)))
    assert result.document["confidentiality"]["tier"] == ["full"]
    assert "perturbed" not in result.canonical.decode("utf-8")


# -- on ---------------------------------------------------------------------------------------


def test_no_dominated_region_is_withheld_and_every_region_carries_noise(tmp_path):
    rows = dues()
    plain = suppressed(tmp_path, rows)
    held = {each["group"]: each["status"] for each in grouped(plain)["groups"]}
    assert {held[name] for name in DOMINATED} <= {"O", "T", "M"}
    result = profile(tmp_path, rows)
    entry = grouped(result)
    assert entry["disclosure"] == "acro-default-by-contributor"
    assert [each["group"] for each in entry["groups"]] == [
        each["group"] for each in grouped(plain)["groups"]
    ]
    for each in entry["groups"]:
        assert each["status"] == "F"
        assert int(each["Sx"]) != measured_sx(rows, each["group"])
        assert each["k"] == disclosure.round_count(
            sum(1 for row in rows if row["region"] == each["group"]), RULE
        )
    assert result.not_measured == ()
    assert result.document["confidentiality"]["tier"] == ["distorted"]


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ([("tiny", f"t{n % 3}", f"{5 + n}.00") for n in range(5)], _cells._COUNT_CELL),
        ([("flat", f"f{n:02d}", "25.00") for n in range(12)], _cells._COUNT_CELL),
        (
            [("owed", f"o{n:02d}", f"{4 + n}.00") for n in range(12)] + [("owed", "o00", "-80.00")],
            _cells.NEGATIVE_UNIT,
        ),
    ],
    ids=["small-region", "two-value-region", "negative-total"],
)
def test_a_cell_that_cannot_be_perturbed_sends_the_grouping_back_whole(tmp_path, extra, reason):
    rows = dues(extra=extra)
    plain = suppressed(tmp_path, rows)
    result = profile(tmp_path, rows)
    assert_falls_back_with_sums_withheld(result, plain)
    assert not perturbed_entries(result)
    assert result.document["confidentiality"]["tier"] == ["full"]
    ((what, why),) = [each for each in result.not_measured if "perturbation" in each[0]]
    assert what == "dues.amount cell perturbation"
    assert why == reason
    assert not re.search(r"\d", why)


def test_a_withheld_cell_is_named_without_a_value(tmp_path):
    rows = dues(extra=[("tiny", f"t{n % 3}", f"{5 + n}.00") for n in range(5)])
    result = profile(tmp_path, rows)
    assert result.not_measured == (("dues.amount cell perturbation", _cells._COUNT_CELL),)


def _spy_on(monkeypatch, owner: Any, name: str, keep: Any) -> None:
    """Call *owner*.*name* as it is, and pass *keep* its arguments and what it returned."""
    real = getattr(owner, name)

    def spy(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        keep(args, kwargs, found)
        return found

    monkeypatch.setattr(owner, name, spy)


@pytest.fixture
def releases(monkeypatch):
    """Every grouping the core releases while a profile runs, as the core returns it."""
    seen: List[_cells.GroupingRelease] = []
    _spy_on(monkeypatch, _cells, "release_grouping", lambda _a, _k, found: seen.append(found))
    return seen


def test_the_totals_add_up_exactly(tmp_path, releases):
    rows = dues()
    result = profile(tmp_path, rows)
    (internal,) = releases
    assert not internal.withheld
    # exactly, in the release itself: the total is the sum of the cells, none of them rounded again
    assert internal.total == sum(internal.values, type(internal.total)(0))
    assert Fraction(internal.total) == sum((c.released for c in internal.cells), Fraction(0))
    # and what is written is that total: the sum metric spells it, the ungrouped mean holds it
    total = released_sum(result)
    assert total == Fraction(internal.total)
    assert total != measured_sum(rows)
    assert int(ungrouped(result)["groups"][0]["Sx"]) == (total * GRID).__floor__()
    # each written mean is its cell on the grid, at most one grid step below it
    written = [Fraction(int(each["Sx"]), GRID) for each in grouped(result)["groups"]]
    assert len(written) == len(internal.values) == len(REGIONS)
    assert sorted(written) == sorted(
        Fraction(value) - (Fraction(value) % Fraction(1, GRID)) for value in internal.values
    )
    assert ungrouped(result)["groups"][0]["k"] == disclosure.round_count(len(rows), RULE)


@pytest.mark.parametrize("region", DOMINATED)
def test_no_dominated_region_lets_the_second_largest_club_estimate_the_top_club(tmp_path, region):
    rows = dues()
    result = profile(tmp_path, rows)
    ranked = sorted(contributor_totals(rows, region), reverse=True)
    x1, x2 = ranked[0], ranked[1]
    cell = released_cell(result, region)
    slack = Fraction(2, GRID)
    assert abs(cell - x2 - x1) >= P * x1 - slack
    rest = sum((released_cell(result, name) for name in REGIONS if name != region), Fraction(0))
    differenced = released_sum(result) - rest
    assert abs(differenced - x2 - x1) >= P * x1 - 8 * slack
    # the total of a run with no bundle is the same figure, so it gives no other estimate
    bare = released_sum(profile(tmp_path, rows, bundle=False))
    assert abs(bare - rest - x2 - x1) >= P * x1 - 8 * slack


def test_two_secrets_give_two_tables_and_one_secret_gives_one(tmp_path, monkeypatch):
    rows = dues()
    first = profile(tmp_path, rows)
    again = profile(tmp_path, rows)
    assert first.canonical == again.canonical
    monkeypatch.setenv(SECRET_ENV, OTHER_SECRET)
    other = profile(tmp_path, rows)
    assert other.canonical != first.canonical
    assert [each["Sx"] for each in grouped(other)["groups"]] != [
        each["Sx"] for each in grouped(first)["groups"]
    ]


def test_means_are_written_from_the_released_sum_and_no_measured_figure_appears(tmp_path):
    rows = dues()
    result = profile(tmp_path, rows)
    for region in REGIONS:
        sx = int(group(grouped(result), region)["Sx"])
        cell = Fraction(sx, GRID)
        nearest = Fraction(-((-cell * 100).__floor__()), 100)
        assert (nearest * GRID).__floor__() == sx
    seen = {str(leaf) for leaf in leaves(result.document["tables"])}
    for region in DOMINATED:
        figures = {str(measured_sx(rows, region)), str(measured_sum(rows, region).__float__())}
        assert not figures & seen
        assert f"{float(measured_sum(rows, region)):.2f}" not in seen
        assert str(plain_text(measured_sum(rows, region))) not in seen
    assert str(plain_text(measured_sum(rows))) not in seen


def plain_text(value: Fraction) -> str:
    text = f"{float(value):.2f}".rstrip("0").rstrip(".")
    return text


def test_another_grouped_mean_that_publishes_a_cell_sends_the_grouping_back_whole(
    tmp_path, monkeypatch
):
    rows = dues(dominated=("harbor",))
    alone = profile(tmp_path, rows)
    assert all(each["status"] == "F" for each in grouped(alone)["groups"])
    plain = suppressed(tmp_path, rows, groupings=("region", "zone"))
    assert any(each["status"] == "F" for each in grouped(plain, "zone")["groups"])
    for number in range(12):
        monkeypatch.setenv(SECRET_ENV, f"another-secret-{number:02d}-" + "z" * 32)
        both = profile(tmp_path, rows, groupings=("region", "zone"))
        assert_falls_back_with_sums_withheld(both, plain)
        assert both.not_measured == (("dues.amount cell perturbation", perturbed._OTHER_GROUPING),)
        assert not perturbed_entries(both)
        assert group(grouped(both), "harbor")["status"] == "O"
        assert stated_sums(both) == []


def test_the_ungrouped_total_is_perturbed_when_no_bundle_declares_a_grouping(tmp_path):
    rows = dues()
    result = profile(tmp_path, rows, bundle=False)
    total = released_sum(result)
    assert total != measured_sum(rows)
    assert abs(total - measured_sum(rows)) <= measured_sum(rows) / 4
    assert int(ungrouped(result)["groups"][0]["Sx"]) == (total * GRID).__floor__()
    assert len(perturbed_entries(result)) == 2
    assert result.document["confidentiality"]["tier"] == ["distorted"]


def test_a_run_without_a_bundle_releases_the_total_a_run_with_one_does(tmp_path):
    rows = dues()
    with_bundle = profile(tmp_path, rows)
    without = profile(tmp_path, rows, bundle=False)
    assert released_sum(without) == released_sum(with_bundle) != measured_sum(rows)
    assert ungrouped(without)["groups"] == ungrouped(with_bundle)["groups"]


def test_a_grouping_of_two_columns_is_formed_from_the_records_with_no_bundle(tmp_path, releases):
    rows = dues()
    result = profile(tmp_path, rows, contract(group_by=["region", "zone"]), bundle=False)
    (internal,) = releases
    assert len(internal.values) == len(REGIONS)
    assert released_sum(result) == Fraction(internal.total) != measured_sum(rows)
    assert len(perturbed_entries(result)) == 2


def test_a_group_whose_key_holds_a_null_is_one_more_cell_that_is_never_written(tmp_path, releases):
    rows = dues(extra=[(None, f"n{n:02d}", f"{8 + 2 * n}.00") for n in range(14)])
    result = profile(tmp_path, rows, bundle=False)
    (internal,) = releases
    assert len(internal.values) == len(REGIONS) + 1
    assert released_sum(result) == Fraction(internal.total)
    assert len(perturbed_entries(result)) == 2


def test_a_null_group_too_small_to_perturb_sends_the_column_back_whole(tmp_path):
    rows = dues(extra=[(None, "n0", "9.00"), (None, "n1", "8.00")])
    result = profile(tmp_path, rows, bundle=False)
    assert result.not_measured == (("dues.amount cell perturbation", _cells._COUNT_CELL),)
    assert not perturbed_entries(result)


# -- what the profile states ------------------------------------------------------------------


def _pointed(result) -> List[str]:
    return sorted(each["at"] for each in perturbed_entries(result))


def test_every_perturbed_statistic_is_marked_and_the_tier_names_distorted(tmp_path):
    result = profile(tmp_path, dues())
    block = result.document["confidentiality"]
    base = "/tables/dues/columns/amount"
    assert _pointed(result) == [
        f"{base}/metrics/sum",
        f"{base}/statistics/0",
        f"{base}/statistics/1",
    ]
    for entry in perturbed_entries(result):
        assert entry["perturbed"] is True
        assert "distortion" not in entry
        node = review.resolve(result.document, entry["at"])
        assert node is not None and review.is_released(node)
    assert block["tier"] == ["distorted"]
    assert "transforms" not in block
    marked = {each["at"] for each in perturbed_entries(result)}
    other = [e for e in block["sensitiveStatistics"] if e["at"] not in marked]
    assert other and not any("perturbed" in each for each in other)


def _refused_shapes(document: Dict[str, Any]) -> List[str]:
    block = document.get("confidentiality")
    if block is None:
        return []
    found = []
    entries = block.get("sensitiveStatistics", ())
    marked = [each for each in entries if each.get("perturbed")]
    if any("distortion" in each for each in marked):
        found.append("perturbed with a distortion")
    if marked and "distorted" not in block["tier"]:
        found.append("perturbed without the distorted tier")
    if "distorted" in block["tier"] and not marked and not block.get("transforms"):
        found.append("distorted with neither transforms nor a perturbed entry")
    return found


def test_the_profile_passes_the_reader_and_none_of_the_refused_shapes_occurs(tmp_path):
    rows = dues()
    result = profile(tmp_path, rows)
    _stats.load_backend().check_document(result.canonical.decode("utf-8"))
    assert _refused_shapes(result.document) == []
    fallback = profile(tmp_path, dues(extra=[("tiny", "t0", "5.00")] * 3))
    _stats.load_backend().check_document(fallback.canonical.decode("utf-8"))
    assert _refused_shapes(fallback.document) == []
    coarse = profile_exposes(
        contract(),
        [ExposeSource(EXPOSE, write(tmp_path, rows))],
        backend=_stats.load_backend(),
        cwd=tmp_path,
        release=confidentiality.Release(("coarse",), confidentiality.DEFAULT_COARSENING),
    )
    _stats.load_backend().check_document(coarse.canonical.decode("utf-8"))
    assert coarse.document["confidentiality"]["tier"] == ["coarse", "distorted"]
    assert _refused_shapes(coarse.document) == []


def test_a_band_is_never_placed_on_a_perturbed_entry():
    document = {
        "confidentiality": {
            "sensitiveStatistics": [
                {"at": "/a", "perturbed": True},
                {"at": "/b"},
            ]
        }
    }
    distorted.place(document, distorted.Distances(by_at={}, bands={"/a": "wide", "/b": "wide"}))
    first, second = document["confidentiality"]["sensitiveStatistics"]
    assert "distortion" not in first
    assert second["distortion"] == "wide"


def test_the_review_file_lists_how_far_each_perturbed_statistic_lies(tmp_path):
    rows = dues()
    result = profile(tmp_path, rows, review=True)
    distances = result.distances.by_at
    base = "/tables/dues/columns/amount"
    expected = review.relative_distance(released_sum(result), measured_sum(rows))
    assert expected > 0
    assert distances[f"{base}/metrics/sum"] == expected
    assert distances[f"{base}/statistics/0"] == expected
    assert distances[f"{base}/statistics/1"] > 0
    body = json.loads(review.build(result.digest, distances))
    listed = {each["at"]: each["relativeDistance"] for each in body["distances"]}
    assert listed[f"{base}/metrics/sum"] == review.format_distance(expected)
    assert set(body) == {"insideOnly", "profileDigest", "distances"}


def test_a_perturbed_means_review_distance_is_at_least_its_count_distance(tmp_path):
    result = profile(tmp_path, dues(), review=True)
    pointers = [at for each in result.tables for at, _ in each.perturbed]
    assert pointers
    own = {at: distance for each in result.tables for at, distance in each.perturbed}
    count = max(own.values()) + 1
    with_counts = replace(
        result, distances=distorted.Distances(by_at={at: count for at in pointers}, bands={})
    )
    merged = runner._with_perturbed(with_counts).distances.by_at
    assert all(merged[at] >= count for at in pointers)
    # and a pointer only the perturbation holds still gets its own distance
    alone = replace(result, distances=distorted.Distances(by_at={}, bands={}))
    assert runner._with_perturbed(alone).distances.by_at == own


# -- nothing secret is written ----------------------------------------------------------------


def test_no_secret_noise_or_row_is_written_or_logged(tmp_path, caplog):
    rows = dues()
    with caplog.at_level(logging.DEBUG):
        result = profile(tmp_path, rows, review=True)
    text = result.canonical.decode("utf-8")
    review_bytes = review.build(result.digest, result.distances.by_at).decode("utf-8")
    for secret in (SECRET, OTHER_SECRET):
        assert secret not in text and secret not in review_bytes and secret not in caplog.text
    assert "noise" not in text.lower() and "noise" not in review_bytes.lower()
    assert set(json.loads(review_bytes)["distances"][0]) == {"at", "relativeDistance"}
    assert "atlas" not in text and "atlas" not in review_bytes


def test_the_secret_is_not_in_the_text_of_a_refusal(tmp_path, monkeypatch, no_reading):
    monkeypatch.setenv(SECRET_ENV, "tiny-secret-xyz")
    with pytest.raises(ProfileError) as caught:
        profile(tmp_path, dues())
    assert "tiny-secret-xyz" not in str(caught.value) + repr(caught.value.context)


# -- the words the module and its messages use -------------------------------------------------

_BANNED = re.compile(
    "differ" + "ential|" + r"\b" + "D" + "P" + r"\b|free" + "ze|" + r"\b" + "la" + "ke" + r"\b",
    re.IGNORECASE,
)


def test_the_wording_of_the_code_the_schema_and_the_refusals_is_neutral():
    for module in (perturbed, _cells):
        text = Path(module.__file__).read_text(encoding="utf-8")
        assert not _BANNED.search(text), module.__name__
        assert chr(0x2013) not in text and chr(0x2014) not in text
    schema = json.loads(
        (Path(perturbed.__file__).parents[1] / "schemas" / "fluid-schema-0.7.7.json").read_text(
            encoding="utf-8"
        )
    )
    privacy = schema["$defs"]["exposePolicy"]["properties"]["privacy"]["properties"]
    described = json.dumps([privacy["sensitiveSums"], privacy["perturbation"]])
    assert not _BANNED.search(described)


@pytest.mark.parametrize(
    "built",
    [
        contract(key=None),
        contract(group_by=None),
        contract(masking=[{"column": "amount", "strategy": "scale"}]),
        contract(perturb=False, perturbation={}),
        contract(perturbation={"basePercent": 5}),
        contract(perturbation=TWO_SOURCES),
        contract(perturb=False, sums="noise"),
    ],
)
def test_every_refusal_message_is_neutral(tmp_path, no_reading, built):
    with pytest.raises(ProfileError) as caught:
        profile(tmp_path, dues(), built)
    assert not _BANNED.search(str(caught.value))
    assert chr(0x2013) not in str(caught.value) and chr(0x2014) not in str(caught.value)


def test_missing_secret_message_is_neutral(tmp_path, no_reading, monkeypatch):
    monkeypatch.delenv(SECRET_ENV)
    with pytest.raises(ProfileError) as caught:
        profile(tmp_path, dues())
    assert not _BANNED.search(str(caught.value))


@pytest.mark.parametrize(
    ("type_name", "scale"),
    [("decimal(10,2)", 2), ("int", 0), ("bigint", 0), ("decimal(10)", 0), ("numeric(8, 3)", 3)]
    + [("decimal", None), ("money", None), ("string", None)]
    # the parser the contract's expressions use: a decimal it gives no type has no scale here
    # (the contract refuses it by name, below), and it reads digits and spaces as they are
    + [("decimal(1,3000000)", None), ("decimal(0012, 02)", 2), ("DECIMAL (10 , 2)", 2)]
    + [("bignumeric", None), ("double precision", None), ("float64", None)],
)
def test_the_scale_of_a_column_type(type_name, scale):
    assert perturbed.scale_of(type_name) == scale


# -- the grouping the contract names, the scale, and the other channels ---------------------------


@pytest.mark.parametrize(
    "group_by",
    [
        None,
        [],
        "region",
        [3],
        [""],
        ["region", "region"],
        ["nowhere"],
        ["amount", "region", "club", "term", "zone", "a", "b", "c", "d"],
    ],
    ids=["missing", "empty", "text", "number", "blank", "twice", "undeclared", "nine"],
)
def test_a_grouping_the_contract_does_not_name_well_is_refused_before_reading(
    tmp_path, no_reading, group_by
):
    built = contract(
        group_by=None, perturbation=None if group_by is None else {"groupBy": group_by}
    )
    refused = _refused(tmp_path, built)
    assert refused.event == "profile_perturbation_invalid"
    assert "groupBy" in str(refused)
    assert refused.context["read"].startswith("nothing")


@pytest.mark.parametrize(
    "type_name",
    [
        "decimal(10,50)",
        "decimal(5,6)",
        "decimal(40,39)",
        "decimal(1,3000000)",
        "decimal(1," + "9" * 6000 + ")",
    ],
)
def test_a_scale_past_the_cap_is_refused_before_reading_and_at_once(
    tmp_path, no_reading, monkeypatch, type_name
):
    # "At once" is that the scale is refused as a number and never used: rounding to it builds
    # ten to that power, and every cell that is released is rounded. None of that runs, and a
    # count says so where a time cannot, whatever else the machine is doing.
    rounded: List[Any] = []
    for name in ("round_half_away", "perturb_cell", "release_grouping"):
        real = getattr(_cells, name)

        def spy(*args, _real=real, _name=name, **kwargs):
            rounded.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(_cells, name, spy)
    refused = _refused(tmp_path, contract(amount_type=type_name))
    assert refused.event == "profile_perturbation_invalid"
    assert "amount" in str(refused)
    assert rounded == []


@pytest.mark.parametrize("type_name", ["decimal", "numeric", "double", "float", "real"])
def test_a_sensitive_number_with_no_stated_scale_is_refused_before_reading(
    tmp_path, no_reading, type_name
):
    refused = _refused(tmp_path, contract(amount_type=type_name))
    assert refused.event == "profile_perturbation_invalid"
    assert "amount" in str(refused) and "scale" in str(refused)
    assert refused.context["read"].startswith("nothing")
    assert not re.search(r"\d", str(refused)) and not _BANNED.search(str(refused))


def test_a_sensitive_column_that_is_not_a_number_needs_no_scale():
    built = contract()
    built["exposes"][0]["contract"]["schema"][2]["sensitivity"] = "confidential"
    found = perturbed.prepare(
        built,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount", "club"})},
        sources={EXPOSE: ("d.ndjson", None)},
    )
    assert found[EXPOSE].scales == {"amount": 2}


def test_a_binned_sum_the_checks_withheld_is_not_replaced_by_a_noisy_one(tmp_path):
    rules = [{"type": "range", "constraint": ">= -1000 AND <= 1000"}]
    rows = dues()
    plain = profile(tmp_path, rows, contract(perturb=False, amount_rules=rules), bundle=False)
    assert column(plain)["metrics"]["sum"]["status"] == "D"
    result = profile(tmp_path, rows, contract(amount_rules=rules), bundle=False)
    assert_falls_back_with_sums_withheld(result, plain)
    assert column(result)["metrics"]["sum"]["status"] == "D"
    assert result.not_measured == (("dues.amount cell perturbation", perturbed._NOT_LIFTED),)


def test_a_group_the_level_histogram_holds_back_sends_the_grouping_back_whole(tmp_path):
    rows = dues()
    options: Dict[str, Any] = {
        "levels": {"region": [*REGIONS, "zeta"]},
        "histogram": "region",
    }
    plain = suppressed(tmp_path, rows, **options)
    held = {each["group"] for each in grouped(plain)["groups"] if each["status"] == "D"}
    assert held
    result = profile(tmp_path, rows, **options)
    assert_falls_back_with_sums_withheld(result, plain)
    assert result.not_measured == (("dues.amount cell perturbation", perturbed._HELD_LEVEL),)
    assert not perturbed_entries(result)


# -- a run that falls back is differenced against a run that releases ----------------------------

_SECRETS = [f"fallback-secret-{number:02d}-" + "k" * 32 for number in range(5)]
_HELD = {"levels": {"region": [*REGIONS, "zeta"]}, "histogram": "region"}
_ZONE = {"groupings": ("region", "zone")}


def recovered(released, fallback, rows, region: str = "harbor") -> Optional[float]:
    """How far, in p times the largest club's dues, a fallback run's figures give that club's dues
    when taken against a released run of the same records and secret; ``None`` when the fallback
    states no total to take them from.

    The total less every cell the run states exactly leaves the cells it holds back; those are
    taken from the released run, bar the region's own, and what is left is the second club and
    the largest.
    """
    written = column(fallback)["metrics"]["sum"]
    if "value" not in written:
        return None
    exact = {
        each["group"]: Fraction(int(each["Sx"]), GRID)
        for each in grouped(fallback)["groups"]
        if each["status"] == "F"
    }
    hidden = [each["group"] for each in grouped(fallback)["groups"] if each["status"] != "F"]
    union = Fraction(written["value"]) - sum(exact.values(), Fraction(0))
    estimate = union - sum(
        (released_cell(released, name) for name in hidden if name != region), Fraction(0)
    )
    ranked = sorted(contributor_totals(rows, region), reverse=True)
    return float(abs(estimate - ranked[1] - ranked[0]) / (P * ranked[0]))


@pytest.mark.parametrize("options", [_HELD, _ZONE], ids=["held-level", "zone"])
def test_a_fallback_run_set_against_a_released_run_gives_back_no_club(
    tmp_path, monkeypatch, options
):
    rows = dues(dominated=("harbor",))
    live = 0
    for secret_text in _SECRETS:
        monkeypatch.setenv(SECRET_ENV, secret_text)
        released = profile(tmp_path, rows)
        fallback = profile(tmp_path, rows, **options)
        assert perturbed_entries(released) and not perturbed_entries(fallback)
        assert fallback.not_measured
        # the same run with the checks' own figures (what a fallback wrote before) is the attack
        plain = suppressed(tmp_path, rows, **options)
        known = recovered(released, plain, rows)
        assert known is not None
        live += known < 1
        # now: the fallback states no sum of the column, so there is nothing to take
        assert recovered(released, fallback, rows) is None
        assert stated_sums(fallback) == []
        assert column(fallback)["metrics"]["sum"]["status"] == "D"
    assert live == len(_SECRETS)


@pytest.mark.parametrize("options", [_HELD, _ZONE], ids=["held-level", "zone"])
def test_no_exact_sum_of_the_column_is_in_a_fallback_run(tmp_path, options):
    rows = dues(dominated=("harbor",))
    fallback = profile(tmp_path, rows, **options)
    exact = {measured_sum(rows), *(measured_sum(rows, name) for name in REGIONS)}
    assert not exact & set(stated_sums(fallback))
    seen = {str(leaf) for leaf in leaves(fallback.document["tables"][EXPOSE]["columns"]["amount"])}
    assert str(plain_text(measured_sum(rows))) not in seen
    for entry in column(fallback)["statistics"]:
        if entry["definition"] == "mean/1":
            for each in entry["groups"]:
                assert each["status"] != "F" and "Sx" not in each and "k" not in each
    # counts and every figure that states no sum are written as the checks write them
    plain = suppressed(tmp_path, rows, **options)
    assert column(fallback)["metrics"]["count"] == column(plain)["metrics"]["count"]
    assert column(fallback)["metrics"]["min"] == column(plain)["metrics"]["min"]
    _stats.load_backend().check_document(fallback.canonical.decode("utf-8"))


def test_a_fallback_withholds_the_sums_of_every_grouping_and_of_the_periods():
    tally: "Counter[str]" = Counter({"F": 9})
    free = {"group": "a", "k": 20, "Sx": "1", "status": "F"}
    doc: Dict[str, Any] = {
        "metrics": {
            "sum": {
                "definition": "sum/1",
                "status": "F",
                "sampleSize": {"min": 1},
                "disclosure": "x",
                "value": "5",
            }
        },
        "statistics": [
            {"definition": "mean/1", "groups": [dict(free), {"group": "b", "status": "O"}]},
            {"definition": "mean/1", "groupByBins": {"column": "z"}, "groups": [dict(free)]},
            {"definition": "mean/1", "groupByLink": {"relationship": "r"}, "groups": [dict(free)]},
            {"definition": "levelHistogram/1", "groups": [dict(free)]},
        ],
    }
    table = {
        "columns": {"amount": doc},
        "periods": [
            {
                "column": "paid",
                "statistics": [
                    {"of": "amount", "definition": "mean/1", "groups": [dict(free)]},
                    {"of": "other", "definition": "mean/1", "groups": [dict(free)]},
                ],
            }
        ],
    }
    perturbed._withhold_sums(doc, table, "amount", tally)
    assert doc["metrics"]["sum"] == {
        "definition": "sum/1",
        "status": "D",
        "sampleSize": {"min": 1},
        "disclosure": "x",
    }
    first, binned, linked, histogram = doc["statistics"]
    assert first["groups"] == [{"group": "a", "status": "D"}, {"group": "b", "status": "O"}]
    assert binned["groups"] == [{"group": "a", "status": "D"}]
    assert linked["groups"] == [{"group": "a", "status": "D"}]
    assert histogram["groups"] == [free]
    mine, other = table["periods"][0]["statistics"]
    assert mine["groups"] == [{"group": "a", "status": "D"}]
    assert other["groups"] == [free]
    assert tally == {"F": 9 - 5, "D": 5}


def _dated(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each record paid in one of six months, in turn."""
    return [{**each, "paid": f"2026-0{1 + at % 6}-15"} for at, each in enumerate(rows)]


def _with_dates(built: Dict[str, Any]) -> Dict[str, Any]:
    expose = built["exposes"][0]
    expose["contract"]["schema"].append(
        {
            "name": "paid",
            "type": "date",
            "validationRules": [
                {"type": "range", "constraint": ">= '2026-01-01' and <= '2026-06-30'"}
            ],
        }
    )
    expose["semantics"] = {"defaultAggTimeDimension": "paid"}
    return built


def _published_periods(monkeypatch) -> None:
    """Make the table's monthly periods publish a month of the column, as a profile without the
    opt-in does when no month is dominated."""
    real = calendars.table_periods

    def publish(table):
        found, notes = real(table)
        for period in found:
            for statistic in period["statistics"]:
                statistic["groups"] = [
                    {"group": "2026-01", "k": 50, "Sx": "65536", "status": "F"},
                    *[{"group": f"2026-0{n}", "status": "D"} for n in range(2, 7)],
                ]
        return found, notes

    monkeypatch.setattr(calendars, "table_periods", publish)


def test_monthly_periods_that_publish_a_sum_of_the_column_send_the_grouping_back_whole(
    tmp_path, monkeypatch
):
    rows = _dated(dues())
    _published_periods(monkeypatch)
    plain = profile(tmp_path, rows, _with_dates(contract(perturb=False)), bundle=False)
    periods = plain.document["tables"][EXPOSE]["periods"][0]["statistics"]
    assert any(each["of"] == "amount" and _publishes(each) for each in periods)
    result = profile(tmp_path, rows, _with_dates(contract()), bundle=False)
    assert_falls_back_with_sums_withheld(result, plain)
    assert stated_sums(result) == []
    assert result.not_measured[-1] == ("dues.amount cell perturbation", perturbed._PERIODS)
    assert not perturbed_entries(result)


def _publishes(statistic: Dict[str, Any]) -> bool:
    return "F" in {each["status"] for each in statistic["groups"]}


def _interval_of_x1(cell: _cells.AuditCell, table: _cells.NoiseTable) -> Tuple[Fraction, Fraction]:
    """The values of the largest club's dues that agree with a released cell, knowing the
    mechanism, the sign, the second club and the rest, over every magnitude the table holds."""
    constant = _cells.negative_constant(RULE) if cell.sign < 0 else _cells.C_POS
    divisors = [
        1 + cell.sign * P * (constant + _cells.DOMINATED_SPREAD * magnitude)
        for magnitude in {abs(each) for each in table.rows}
    ]
    observed = cell.released - cell.x2 - cell.rest
    candidates = [observed / each for each in divisors]
    return min(candidates), max(candidates)


def test_knowing_the_sign_and_the_rest_leaves_the_top_club_in_an_interval_of_p_x1_or_more(
    tmp_path, monkeypatch, releases
):
    rows = dues()
    seen: Dict[int, int] = defaultdict(int)
    for number in range(40):
        monkeypatch.setenv(SECRET_ENV, f"inversion-secret-{number:03d}-" + "x" * 32)
        profile(tmp_path, rows)
        table = _cells.NoiseTable(perturbed.read_key(perturbed.SecretSource(SECRET_ENV, None)))
        for cell in releases[-1].cells:
            if not cell.dominated:
                continue
            low, high = _interval_of_x1(cell, table)
            # the whole bound, with no factor taken off it, and the true club inside
            assert high - low >= P * cell.x1
            assert low - Fraction(1, 100) <= cell.x1 <= high + Fraction(1, 100)
            seen[cell.sign] += 1
    assert seen[1] > 10 and seen[-1] > 10


def _spanning_world() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    add = _adder(rows)
    for region in ("harbor", "hill", "grove"):
        for _ in range(8):
            add(region, "atlas", "50.00")
        for n in range(11):
            add(region, f"{region}{n:02d}", _money(n, 2, 4))
    return rows


def test_a_club_in_three_regions_counts_once_in_the_total_the_audit_checks(tmp_path, monkeypatch):
    rows = _spanning_world()
    refused = 0
    for number in range(30):
        monkeypatch.setenv(SECRET_ENV, f"spanning-secret-{number:03d}-" + "q" * 32)
        result = profile(tmp_path, rows)
        if result.not_measured:
            assert result.not_measured == (("dues.amount cell perturbation", _cells.AUDIT_FAILED),)
            refused += 1
    # the club is a dominant contributor of the whole only when its three parts are one: a run
    # that took its largest part as its total would never ask this of the total
    assert refused >= 1


def test_the_key_is_read_once_for_each_place_it_is_named(monkeypatch):
    built = contract()
    second = json.loads(json.dumps(built["exposes"][0]))
    second["exposeId"] = "dues_two"
    built["exposes"].append(second)
    _own_bindings(built)
    counted: List[Any] = []
    real = perturbed.read_key

    def counting(source: Any, **kwargs: Any):
        counted.append(source)
        return real(source, **kwargs)

    monkeypatch.setattr(perturbed, "read_key", counting)
    sensitive = {each: frozenset({"amount"}) for each in (EXPOSE, "dues_two")}
    keys = {each: ("club",) for each in (EXPOSE, "dues_two")}
    apart = {each: (f"{each}.ndjson", None) for each in (EXPOSE, "dues_two", "dues_three")}
    found = perturbed.prepare(built, [EXPOSE, "dues_two"], keys, sensitive, sources=apart)
    assert len(found) == 2 and len(counted) == 1
    assert found[EXPOSE].key is found["dues_two"].key
    other = json.loads(json.dumps(built["exposes"][1]))
    other["exposeId"] = "dues_three"
    other["policy"]["privacy"]["perturbation"]["secretEnv"] = OTHER_ENV
    built["exposes"].append(other)
    _own_bindings(built)
    monkeypatch.setenv(OTHER_ENV, OTHER_SECRET)
    counted.clear()
    perturbed.prepare(
        built,
        [EXPOSE, "dues_two", "dues_three"],
        {**keys, "dues_three": ("club",)},
        {**sensitive, "dues_three": frozenset({"amount"})},
        sources=apart,
    )
    assert len(counted) == 2


def test_a_number_key_part_has_one_text_whatever_it_is_read_as():
    from decimal import Decimal

    assert (
        perturbed._text(1)
        == perturbed._text(1.0)
        == perturbed._text(Decimal("1.00"))
        == perturbed._text(Fraction(1))
        == "1"
    )
    assert perturbed._text(1.5) == perturbed._text(Decimal("1.50")) == "1.5"
    assert perturbed._text(True) == "true"
    assert perturbed._text("a") == "a"


# -- one source, one secret: the same cell has the same noise ---------------------------------------


def test_two_contracts_that_differ_only_in_their_id_give_the_same_noise(tmp_path, releases):
    rows = dues()
    first_contract, second_contract = contract(), contract()
    second_contract["id"] = "gym.fees"
    first = profile(tmp_path, rows, first_contract)
    other = profile(tmp_path, rows, second_contract)
    one, two = releases
    assert [c.released for c in one.cells] == [c.released for c in two.cells]
    assert one.total == two.total
    assert released_sum(first) == released_sum(other)
    assert [each["Sx"] for each in grouped(first)["groups"]] == [
        each["Sx"] for each in grouped(other)["groups"]
    ]


# -- a dominated cell is keyed on its group and its largest club ------------------------------------


def _share(result, rows, region: str) -> Fraction:
    """How far a region's released cell lies from its measured sum, in its largest club's dues."""
    top = max(contributor_totals(rows, region))
    return (released_cell(result, region) - measured_sum(rows, region)) / top


def test_a_second_club_that_takes_a_new_id_each_run_does_not_redraw_the_cell(tmp_path, monkeypatch):
    rows = dues(dominated=("harbor",), extra=[("harbor", "bolt", "40.00")])
    monkeypatch.setenv(SECRET_ENV, "churn-secret-00-" + "c" * 32)
    shares = set()
    for number in range(6):
        renamed = [
            {**row, "club": f"visitor{number}"} if row["club"] == "bolt" else row for row in rows
        ]
        result = profile(tmp_path, renamed)
        assert perturbed_entries(result)
        shares.add(round(_share(result, renamed, "harbor"), 4))
    assert len(shares) == 1


def test_two_regions_that_share_their_two_largest_clubs_draw_independently(tmp_path, monkeypatch):
    rows = dues(
        dominated=("harbor", "hill"),
        extra=[("harbor", "bolt", "40.00"), ("hill", "bolt", "40.00")],
    )
    different = 0
    for number in range(4):
        monkeypatch.setenv(SECRET_ENV, f"pair-secret-{number:02d}-" + "p" * 32)
        result = profile(tmp_path, rows)
        if not perturbed_entries(result):
            continue
        # with one draw for both, the noise is the same multiple of each region's largest club
        different += abs(_share(result, rows, "harbor") - _share(result, rows, "hill")) > 0.001
    assert different >= 2


@pytest.mark.parametrize(("k", "p"), [("0", "0.1"), ("0.9", "0")])
def test_a_rule_that_leaves_no_room_is_refused_before_reading(tmp_path, no_reading, k, p):
    built = contract()
    with pytest.raises(ProfileError) as caught:
        profile(tmp_path, dues(), built, rule=replace(RULE, dominance_k=k, p_ratio=p))
    refused = caught.value
    assert refused.event == "profile_perturbation_invalid"
    assert refused.context["read"].startswith("nothing")
    assert not _BANNED.search(str(refused)) and not re.search(r"\d", str(refused))


# -- every gate that sends a column back is pinned ---------------------------------------------------


def _mean(*, queried=False, statuses=("F",), left_out=False, shown=None):
    return perturbed.DeclaredMean(
        statistic=SimpleNamespace(group_by="region", grouping=None, column="amount"),
        measured=SimpleNamespace(left_out_unread=left_out, groups=[]),
        entry={"groupBy": "region", "groups": [{"status": each} for each in statuses]},
        shown=shown,
        queried=queried,
    )


def _gate(named, doc=None):
    column_doc = doc if doc is not None else {"metrics": {}, "statistics": []}
    return perturbed._gates(column_doc, {"columns": {"amount": column_doc}}, "amount", named, named)


def test_a_query_that_groups_by_the_named_column_holds_back_a_group_that_is_not_published():
    assert _gate([_mean(queried=True, statuses=("F", "O"))]) == perturbed._HELD_LEVEL
    assert _gate([_mean(queried=True, statuses=("F", "F"))]) is None
    assert _gate([_mean(queried=False, statuses=("F", "O"))]) is None


def test_an_ungrouped_mean_withheld_for_a_reason_other_than_dominance_keeps_the_column_back():
    def with_mean(status):
        return {
            "metrics": {},
            "statistics": [{"definition": "mean/1", "groups": [{"status": status}]}],
        }

    assert _gate([_mean()], with_mean("A")) == perturbed._NOT_LIFTED
    assert _gate([_mean()], with_mean("D")) == perturbed._NOT_LIFTED
    for lifted in ("F", "O", "T", "M"):
        assert _gate([_mean()], with_mean(lifted)) is None


def test_rows_no_group_holds_that_cannot_be_read_keep_the_column_back():
    assert _gate([_mean(left_out=True)]) == perturbed._LEFT_OUT_UNREAD
    assert _gate([_mean(left_out=False)]) is None


def test_a_named_group_withheld_for_a_reason_other_than_dominance_cannot_be_stated():
    for status in ("A", "C", "R"):
        assert _gate([_mean(statuses=("F", status))]) == perturbed._CANNOT_STATE
    for lifted in ("F", "O", "T", "M", "D"):
        assert _gate([_mean(statuses=("F", lifted))]) is None


def test_every_decline_note_says_the_sums_of_the_column_are_withheld():
    for note in (
        perturbed._LEFT_OUT_UNREAD,
        perturbed._NOT_FORMED,
        perturbed._NO_OWNERS,
        perturbed._CANNOT_STATE,
        perturbed._OTHER_GROUPING,
        perturbed._PERIODS,
        perturbed._HELD_LEVEL,
        perturbed._NOT_LIFTED,
        _cells.NEGATIVE_UNIT,
        _cells.AUDIT_FAILED,
        _cells._COUNT_CELL,
    ):
        assert "every sum of the column is withheld" in note
        assert not re.search(r"\d", note) and not _BANNED.search(note)


# -- one unit in two exposes, and two releases of one source -------------------------------------------


def _with_twin(change: Any) -> Dict[str, Any]:
    """The contract with a second expose, a copy named ``dues_two`` that *change* alters."""
    built = contract()
    second = json.loads(json.dumps(built["exposes"][0]))
    second["exposeId"] = "dues_two"
    change(second)
    built["exposes"].append(second)
    return built


def _own_bindings(built: Dict[str, Any]) -> Dict[str, Any]:
    """Each expose bound to a dataset of its own: only a run's source can make them one."""
    for each in built["exposes"]:
        each["binding"]["location"] = {"path": f"{each['exposeId']}.csv"}
    return built


def _two_exposes(group_by_two: Sequence[str] = ("region",)) -> Dict[str, Any]:
    def name(expose: Dict[str, Any]) -> None:
        expose["policy"]["privacy"]["perturbation"]["groupBy"] = list(group_by_two)

    return _with_twin(name)


def _cell_in(result, expose: str, region: str) -> Fraction:
    return Fraction(int(group(grouped(result, expose=expose), region)["Sx"]), GRID)


def _grove_after(tmp_path, rows) -> Fraction:
    return Fraction(int(group(grouped(profile(tmp_path, rows)), "grove")["Sx"]), GRID)


def test_the_largest_contributor_cannot_recover_a_cell_from_two_releases(tmp_path):
    """Birch is grove's largest club (900). It books one more 50.00 and reads both releases."""
    first_dir, second_dir, again_dir = (tmp_path / each for each in ("one", "two", "again"))
    for each in (first_dir, second_dir, again_dir):
        each.mkdir()
    rows = dues()
    changed = dues()
    _adder(changed, ZONES)("grove", "birch", "50.00")
    before = _grove_after(first_dir, rows)
    after = _grove_after(second_dir, changed)
    # the same data, released again, gives the same figure
    assert _grove_after(again_dir, dues()) == before
    x1 = Fraction(900)
    factor = (after - before) / 50
    inferred = before - x1 * factor
    others = sum(
        (
            Fraction(each["amount"])
            for each in rows
            if each["region"] == "grove" and each["club"] != "birch"
        ),
        Fraction(0),
    )
    # before the redraw this came back as the exact total of the other clubs, to the cent
    assert abs(inferred - others) > Fraction(1, 2)


def test_one_club_in_two_exposes_over_different_sources_gets_one_draw(tmp_path, monkeypatch):
    rows = dues(dominated=("harbor", "hill"))
    other = [{**row, "club": row["club"] + "x"} if row["club"] != "atlas" else row for row in rows]
    first_dir, second_dir = tmp_path / "one", tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()
    ones = block({"region": sorted(REGIONS), "zone": ["z1", "z2", "z3", "z4"]})
    twos = replace(ones, expose_id="dues_two")
    matched = 0
    for number in range(4):
        monkeypatch.setenv(SECRET_ENV, f"two-expose-secret-{number:02d}-" + "t" * 32)
        result = profile_exposes(
            _two_exposes(),
            [
                ExposeSource(EXPOSE, write(first_dir, rows)),
                ExposeSource("dues_two", write(second_dir, other)),
            ],
            backend=_stats.load_backend(),
            cwd=tmp_path,
            bundles={EXPOSE: ones, "dues_two": twos},
        )
        if len(perturbed_entries(result)) < 6:
            continue
        for region in ("harbor", "hill"):
            top = max(contributor_totals(rows, region))
            one = (_cell_in(result, EXPOSE, region) - measured_sum(rows, region)) / top
            two = (_cell_in(result, "dues_two", region) - measured_sum(other, region)) / top
            assert abs(one - two) < Fraction(1, 500)
            matched += 1
    assert matched >= 4


@pytest.mark.parametrize(
    "second",
    [("term",), ("region", "zone")],
    ids=["another-column", "another-columns"],
)
def test_two_exposes_over_one_source_that_name_different_groupings_are_refused(
    tmp_path, no_reading, second
):
    path = write(tmp_path, dues())
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            _two_exposes(second),
            [ExposeSource(EXPOSE, path), ExposeSource("dues_two", path)],
            backend=_stats.load_backend(),
            cwd=tmp_path,
        )
    assert caught.value.event == "profile_perturbation_invalid"
    assert caught.value.context["read"].startswith("nothing")
    assert "groupBy" in str(caught.value) and not _BANNED.search(str(caught.value))
    assert not re.search(r"\d", str(caught.value))


def test_two_exposes_over_one_source_that_differ_in_the_key_or_the_secret_are_refused(
    monkeypatch,
):
    sensitive = {each: frozenset({"amount"}) for each in (EXPOSE, "dues_two")}
    keys = {EXPOSE: ("club",), "dues_two": ("club",)}
    sources = {each: ("d.ndjson", None) for each in (EXPOSE, "dues_two")}
    perturbed.prepare(_two_exposes(), [EXPOSE, "dues_two"], keys, sensitive, sources=sources)
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        perturbed.prepare(
            _two_exposes(),
            [EXPOSE, "dues_two"],
            {**keys, "dues_two": ("club", "term")},
            sensitive,
            sources=sources,
        )
    assert caught.value.event == "profile_perturbation_invalid"
    built = _two_exposes()
    built["exposes"][1]["policy"]["privacy"]["perturbation"]["secretEnv"] = OTHER_ENV
    monkeypatch.setenv(OTHER_ENV, OTHER_SECRET)
    with pytest.raises(perturbed.PerturbationRefused):
        perturbed.prepare(built, [EXPOSE, "dues_two"], keys, sensitive, sources=sources)
    # another source is another release: nothing to compare
    apart = {EXPOSE: ("d.ndjson", None), "dues_two": ("e.ndjson", None)}
    perturbed.prepare(
        _own_bindings(_two_exposes(("term",))), [EXPOSE, "dues_two"], keys, sensitive, sources=apart
    )


# -- one source, one treatment ---------------------------------------------------------------------


def _absent(expose: Dict[str, Any]) -> None:
    for member in ("perturbation", "sensitiveSums"):
        expose["policy"]["privacy"].pop(member)


def _suppress(expose: Dict[str, Any]) -> None:
    _absent(expose)
    expose["policy"]["privacy"]["sensitiveSums"] = "suppress"


def _not_sensitive(expose: Dict[str, Any]) -> None:
    expose["contract"]["schema"][0].pop("sensitivity")


def _other_scale(expose: Dict[str, Any]) -> None:
    expose["contract"]["schema"][0]["type"] = "decimal(12,4)"


def _other_base(expose: Dict[str, Any]) -> None:
    expose["policy"]["privacy"]["perturbation"]["basePercent"] = 20


def _unscaled(expose: Dict[str, Any]) -> None:
    expose["contract"]["schema"][0]["type"] = "decimal"


_TWINS = [
    pytest.param(_suppress, id="suppress"),
    pytest.param(_absent, id="no-opt-in"),
    pytest.param(_not_sensitive, id="not-sensitive"),
    pytest.param(_other_scale, id="other-scale"),
    pytest.param(_unscaled, id="unscaled"),
    pytest.param(_other_base, id="other-base"),
]


def _refuses_one_source_two_ways(refused: ProfileError) -> None:
    assert refused.event == "profile_perturbation_invalid"
    assert refused.context["read"].startswith("nothing")
    assert "dues_two" in str(refused)
    assert not re.search(r"\d", str(refused)) and not _BANNED.search(str(refused))


@pytest.mark.parametrize("change", _TWINS)
def test_a_second_expose_of_one_source_that_is_treated_otherwise_is_refused(
    tmp_path, no_reading, change
):
    path = write(tmp_path, dues())
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            _with_twin(change),
            [ExposeSource(EXPOSE, path), ExposeSource("dues_two", path)],
            backend=_stats.load_backend(),
            cwd=tmp_path,
        )
    _refuses_one_source_two_ways(caught.value)


@pytest.mark.parametrize("change", _TWINS[:3] + _TWINS[5:])
def test_a_second_expose_the_run_does_not_profile_is_held_to_the_same_treatment(
    tmp_path, no_reading, change
):
    path = write(tmp_path, dues())
    built = _with_twin(change)
    built["exposes"][1]["binding"]["location"] = {"path": path}
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            built,
            [ExposeSource(EXPOSE, path)],
            backend=_stats.load_backend(),
            cwd=tmp_path,
        )
    _refuses_one_source_two_ways(caught.value)


def _prepare_two(built: Dict[str, Any], one: Any, two: Any, cwd: Optional[Path] = None) -> None:
    ids = [EXPOSE, "dues_two"]
    perturbed.prepare(
        built,
        ids,
        {each: ("club",) for each in ids},
        {each: frozenset({"amount"}) for each in ids},
        sources={EXPOSE: one, "dues_two": two},
        cwd=cwd,
    )


def _apart(change: Any) -> Dict[str, Any]:
    """A twin of another binding: the contract does not name one dataset for both."""

    def moved(expose: Dict[str, Any]) -> None:
        change(expose)
        expose["binding"]["location"] = {"path": "elsewhere.csv"}

    return _with_twin(moved)


def test_exposes_over_different_bindings_and_sources_may_be_treated_otherwise():
    for change in (_suppress, _absent, _not_sensitive, _other_scale, _other_base):
        _prepare_two(_apart(change), ("a.ndjson", None), ("b.ndjson", None))
    built = _with_twin(_suppress)
    built["exposes"][1]["binding"]["location"] = {"path": "elsewhere.csv"}
    perturbed.prepare(
        built,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount"})},
        sources={EXPOSE: ("a.ndjson", None)},
    )


def _alike(built: Dict[str, Any], one: Any, two: Any, cwd: Optional[Path] = None) -> bool:
    """Whether two spellings of a source are held to one treatment (the twin names a grouping)."""
    try:
        _prepare_two(built, one, two, cwd)
    except perturbed.PerturbationRefused as refused:
        assert "not treated alike" in str(refused) and "groupBy" in str(refused)
        return True
    return False


def _differing() -> Dict[str, Any]:
    """Two exposes of two bindings that name different groupings: alike only if one source."""

    def name(expose: Dict[str, Any]) -> None:
        expose["policy"]["privacy"]["perturbation"]["groupBy"] = ["term"]
        expose["binding"]["location"] = {"path": "elsewhere.csv"}

    return _with_twin(name)


def test_one_file_in_every_spelling_is_one_source(tmp_path, monkeypatch):
    path = tmp_path / "d.ndjson"
    path.write_text("{}\n", encoding="utf-8")
    (tmp_path / "link.ndjson").symlink_to(path)
    (tmp_path / "hard.ndjson").hardlink_to(path)
    monkeypatch.setenv("HOME", str(tmp_path))
    spellings = [
        f"file://{path}",
        str(tmp_path / "link.ndjson"),
        str(tmp_path / "hard.ndjson"),
        "~/d.ndjson",
        f"{tmp_path}/./sub/../d.ndjson",
        f"{tmp_path}//d.ndjson",
    ]
    for each in spellings:
        assert _alike(_differing(), (str(path), None), (each, None), tmp_path), each
    assert _alike(_differing(), ("d.ndjson", None), (str(path), None), tmp_path)
    assert _alike(_differing(), (str(path), None), ("d.ndjson", None), tmp_path)
    (tmp_path / "e.ndjson").write_text("{}\n", encoding="utf-8")
    assert not _alike(_differing(), (str(path), None), (str(tmp_path / "e.ndjson"), None), tmp_path)


def test_a_file_that_is_not_there_is_one_source_by_its_normal_path(tmp_path):
    ghost = str(tmp_path / "ghost.ndjson")
    assert _alike(_differing(), (ghost, None), (f"file://{tmp_path}/x/../ghost.ndjson", None))
    assert not _alike(_differing(), (ghost, None), (str(tmp_path / "other.ndjson"), None))


def test_a_file_in_another_case_is_one_source_where_the_file_system_says_so(tmp_path):
    path = tmp_path / "d.ndjson"
    path.write_text("{}\n", encoding="utf-8")
    upper = tmp_path / "D.NDJSON"
    # a file system that folds the case says one file; one that does not says two
    assert _alike(_differing(), (str(path), None), (str(upper), None), tmp_path) == upper.exists()


def test_one_database_table_in_every_spelling_is_one_source():
    one = ("postgres://user:pw@Db.Example:5432/gym", "Public.Dues")  # pragma: allowlist secret
    assert _alike(_differing(), one, ("postgres://other@db.example/gym", "public.dues"))
    assert _alike(_differing(), one, ("POSTGRES://db.example:5432/gym", "PUBLIC.DUES"))
    assert not _alike(_differing(), one, ("postgres://db.example/gym", "public.fees"))
    assert not _alike(_differing(), one, ("postgres://db.example/other", "public.dues"))
    assert not _alike(_differing(), one, ("postgres://db.example:5433/gym", "public.dues"))
    assert not _alike(_differing(), one, ("mysql://db.example/gym", "public.dues"))


def test_a_table_named_without_its_schema_is_in_the_engines_default_schema():
    one = ("postgres://db.example/gym", "dues")
    assert _alike(_differing(), one, ("postgres://db.example/gym", "public.dues"))
    assert _alike(_differing(), ("postgres://db.example/gym", "Public.Dues"), one)
    assert not _alike(_differing(), one, ("postgres://db.example/gym", "billing.dues"))
    # the other engine's default schema is not guessed
    mysql = ("mysql://db.example/gym", "dues")
    assert not _alike(_differing(), mysql, ("mysql://db.example/gym", "public.dues"))


# -- one binding, one treatment: a property of the contract, not of a run -----------------------------


def _bound(change: Any, location: Any) -> Dict[str, Any]:
    """A twin of the same binding in a contract that both name *location*."""
    built = _with_twin(change)
    for each in built["exposes"]:
        each["binding"]["location"] = location
    return built


def _copy_elsewhere(tmp_path: Path, path: str) -> str:
    other = tmp_path / "extract"
    other.mkdir()
    target = other / "copy.ndjson"
    target.write_bytes(Path(path).read_bytes())
    return str(target)


def _profile_alone(built: Dict[str, Any], expose: str, source: str, cwd: Path) -> Any:
    return profile_exposes(
        built, [ExposeSource(expose, source)], backend=_stats.load_backend(), cwd=cwd
    )


def _refused_as_twins(refused: ProfileError) -> None:
    _refuses_one_source_two_ways(refused)
    assert "amount" in str(refused)
    assert "/" not in str(refused) and "s3" not in str(refused)


@pytest.mark.parametrize("change", [_suppress, _absent], ids=["suppress", "no-opt-in"])
@pytest.mark.parametrize("alone", [EXPOSE, "dues_two"])
def test_twins_of_one_binding_are_refused_whichever_one_a_run_profiles_from_another_extract(
    tmp_path, no_reading, change, alone
):
    path = write(tmp_path, dues())
    built = _bound(change, {"path": path})
    extract = _copy_elsewhere(tmp_path, path)
    with pytest.raises(ProfileError) as caught:
        _profile_alone(built, alone, extract, tmp_path)
    _refused_as_twins(caught.value)


@pytest.mark.parametrize("change", [_suppress, _absent], ids=["suppress", "no-opt-in"])
@pytest.mark.parametrize("alone", [EXPOSE, "dues_two"])
def test_twins_bound_to_a_cloud_dataset_are_refused_when_a_run_reads_a_local_extract(
    tmp_path, no_reading, change, alone
):
    path = write(tmp_path, dues())
    built = _bound(change, {"path": "s3://depot/gym/dues.parquet"})
    with pytest.raises(ProfileError) as caught:
        _profile_alone(built, alone, path, tmp_path)
    _refused_as_twins(caught.value)


def test_a_twin_added_to_the_contract_later_is_refused_in_a_run_that_does_not_name_it(
    tmp_path, no_reading, monkeypatch
):
    path = write(tmp_path, dues())
    first = contract()
    first["exposes"][0]["binding"]["location"] = {"path": path}
    perturbed.prepare(
        first,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount"})},
        sources={EXPOSE: (path, None)},
    )  # alone, it is fine
    later = _bound(_suppress, {"path": path})
    with pytest.raises(ProfileError) as caught:
        _profile_alone(later, EXPOSE, path, tmp_path)
    _refused_as_twins(caught.value)


_TOPIC_BINDINGS = [
    {"platform": "kafka", "location": {"topic": "gym.dues", "host": "broker.example.com:9093"}},
    {"platform": "confluent", "location": {"topic": "gym.dues", "schema": "club"}},
    {"platform": "aws", "location": {"topic": "gym.dues", "path": "dues/"}},
]


@pytest.mark.parametrize("alone", [EXPOSE, "dues_two"])
@pytest.mark.parametrize("binding", _TOPIC_BINDINGS, ids=lambda each: each["platform"])
def test_a_topic_a_run_reads_is_the_topic_a_binding_names_on_any_brokers(
    tmp_path, no_reading, binding, alone
):
    built = _with_twin(_suppress)
    at = 1 if alone == EXPOSE else 0  # the binding of the one this run does not read
    built["exposes"][at]["binding"] = binding
    with pytest.raises(ProfileError) as caught:
        _profile_alone(built, alone, "kafka:gym.dues", tmp_path)
    _refuses_one_source_two_ways(caught.value)


@pytest.mark.parametrize(
    "binding, topic",
    [
        ({"platform": "kafka", "format": "kafka_topic", "location": {}}, "dues_two"),
        ({"platform": "confluent", "format": "kafka_topic", "location": {}}, "dues_two"),
        ({"platform": "confluent", "location": {"table": "gym.dues"}}, "gym.dues"),
        (
            {"platform": "gcp", "format": "kafka_topic", "location": {"topic": "gym.dues"}},
            "gym.dues",
        ),
    ],
)
def test_a_topic_is_named_as_forge_names_the_one_it_creates(tmp_path, no_reading, binding, topic):
    built = _with_twin(_suppress)
    built["exposes"][1]["binding"] = binding
    with pytest.raises(ProfileError) as caught:
        _profile_alone(built, EXPOSE, f"kafka:{topic}", tmp_path)
    _refuses_one_source_two_ways(caught.value)


def test_a_broker_address_in_a_binding_is_no_topic():
    ours, theirs = (("kafka://b.example.com:9092", table) for table in ("dues", "visits"))
    assert perturbed._identity(*ours, None) != perturbed._identity(*theirs, None)


@pytest.mark.parametrize(
    "binding",
    [
        {"platform": "kafka", "location": {"topic": "gym.visits"}},
        {"platform": "kafka", "location": {"topic": "Gym.dues"}},  # a topic's case counts
        {"platform": "gcp", "location": {"project": "p", "topic": "gym.dues"}},  # Pub/Sub's
        {"platform": "kafka", "format": "kafka_topic", "location": {}},
    ],
)
def test_another_topic_is_another_source(binding):
    built = _with_twin(_suppress)
    built["exposes"][1]["binding"] = binding
    perturbed.prepare(
        built,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount"})},
        sources={EXPOSE: ("kafka:gym.dues", None)},
    )


def test_twins_of_one_binding_are_refused_by_validate_alone():
    from fluid_build.cli.validate import _perturbation_twin_check
    from fluid_build.schema_manager import ValidationResult

    def errors(built: Dict[str, Any]) -> List[str]:
        result = ValidationResult(True, [], [])
        _perturbation_twin_check(result, built)
        return [getattr(each, "message", str(each)) for each in result.errors]

    assert errors(contract()) == []
    assert errors(_apart(_suppress)) == []
    found = errors(_bound(_suppress, {"path": "s3://depot/gym/dues.parquet"}))
    assert len(found) == 1
    assert "dues" in found[0] and "dues_two" in found[0] and "amount" in found[0]
    assert "s3" not in found[0] and "depot" not in found[0] and not re.search(r"\d", found[0])
    assert not _BANNED.search(found[0])
    # no opt-in anywhere: nothing to hold
    plain = _bound(_suppress, {"path": "d.csv"})
    for each in plain["exposes"]:
        each["policy"]["privacy"] = {"sensitiveSums": "suppress"}
    assert errors(plain) == []


def test_a_contract_with_no_opt_in_does_not_look_at_any_binding(tmp_path, monkeypatch):
    def looked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a binding was looked at")

    monkeypatch.setattr(perturbed, "_identity", looked)
    built = _bound(_suppress, {"path": "d.csv"})
    built["exposes"][0]["policy"]["privacy"]["sensitiveSums"] = "suppress"
    built["exposes"][0]["policy"]["privacy"].pop("perturbation")
    perturbed.check_contract(built)
    perturbed.prepare(
        built,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount"})},
        sources={EXPOSE: ("d.ndjson", None)},
    )


def test_a_binding_with_a_nul_byte_does_not_crash_a_profile_and_is_refused_as_a_twin(
    tmp_path, no_reading
):
    path = write(tmp_path, dues())
    odd = {"path": "d\x00.csv"}
    # no opt-in: the second expose's binding is never looked at, and the profile reads normally
    plain = _with_twin(_suppress)
    for each in plain["exposes"]:
        each["policy"]["privacy"] = {"contributorKey": ["club"]}
    plain["exposes"][1]["binding"]["location"] = odd
    perturbed.prepare(
        plain,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount"})},
        sources={EXPOSE: (path, None)},
        cwd=tmp_path,
    )
    # opted in, the same binding on both: one source that is treated otherwise, refused
    built = _bound(_suppress, odd)
    with pytest.raises(ProfileError) as caught:
        _profile_alone(built, EXPOSE, path, tmp_path)
    _refuses_one_source_two_ways(caught.value)
    # opted in, a sibling of another binding: nothing to compare, no crash
    built = _apart(_suppress)
    built["exposes"][1]["binding"]["location"] = odd
    perturbed.prepare(
        built,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount"})},
        sources={EXPOSE: (path, None)},
        cwd=tmp_path,
    )


def _place(location: Any, platform: str = "aws", form: str = "parquet") -> Dict[str, Any]:
    return {"platform": platform, "format": form, "location": location}


def _gcs(location: Any) -> Dict[str, Any]:
    return _place(location, "gcp", "gcs_file")


def _warehouse(location: Any) -> Dict[str, Any]:
    return _place(location, "snowflake", "snowflake_table")


def _postgres(location: Any) -> Dict[str, Any]:
    return _place(location, "postgres", "postgres_table")


def _azure(url: str) -> Dict[str, Any]:
    return _place({"path": url}, "azure", "parquet")


_SPELLINGS = {
    "s3 and s3a": (
        _place({"path": "s3://depot/gym/dues.parquet"}),
        _place({"path": "s3a://depot/gym/dues.parquet"}),
    ),
    "s3 and s3n": (
        _place({"path": "s3://depot/gym/dues.parquet"}),
        _place({"path": "s3n://depot/gym/dues.parquet"}),
    ),
    "scheme case": (
        _place({"path": "s3://depot/gym/dues.parquet"}),
        _place({"path": "S3://depot/gym/dues.parquet"}),
    ),
    "host case": (
        _place({"path": "s3://depot/gym/dues.parquet"}),
        _place({"path": "s3://DEPOT/gym/dues.parquet"}),
    ),
    "trailing slash": (
        _place({"path": "s3://depot/gym/dues/"}),
        _place({"path": "s3://depot/gym/dues"}),
    ),
    "doubled slash": (
        _place({"path": "s3://depot/gym/dues.parquet"}),
        _place({"path": "s3://depot/gym//dues.parquet"}),
    ),
    "bucket and path, and the url": (
        _place({"bucket": "depot", "path": "gym/dues.parquet"}),
        _place({"path": "s3://depot/gym/dues.parquet"}),
    ),
    "text and mapping": (
        _place("s3://depot/gym/dues.parquet"),
        _place({"path": "s3://depot/gym/dues.parquet"}),
    ),
    "gs and https": (
        _gcs({"path": "gs://depot/dues.parquet"}),
        _gcs({"path": "https://storage.googleapis.com/depot/dues.parquet"}),
    ),
    "gs, bucket and path": (
        _gcs({"bucket": "depot", "path": "dues.parquet"}),
        _gcs({"path": "gs://depot/dues.parquet"}),
    ),
    "the format label": (
        _place({"path": "s3://depot/gym/dues.parquet"}, form="parquet"),
        _place({"path": "s3://depot/gym/dues.parquet"}, form="other"),
    ),
    "the platform label": (
        _place({"path": "s3://depot/gym/dues.parquet"}, "aws"),
        _place({"path": "s3://depot/gym/dues.parquet"}, "other"),
    ),
    "bigquery format": (
        _place({"project": "p", "dataset": "gym", "table": "dues"}, "gcp", "bigquery_table"),
        _place({"project": "p", "dataset": "gym", "table": "dues"}, "gcp", "other"),
    ),
    "snowflake case": (
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
        _warehouse({"database": "gym", "schema": "public", "table": "dues"}),
    ),
    "snowflake quotes": (
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": '"DUES"'}),
    ),
    "snowflake dotted": (
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
        _warehouse({"table": "gym.public.dues"}),
    ),
    "postgres default schema": (
        _postgres({"host": "db", "database": "gym", "schema": "public", "table": "dues"}),
        _postgres({"host": "db", "database": "gym", "table": "dues"}),
    ),
    "postgres quotes": (
        _postgres({"path": "postgres://db/gym", "table": "public.dues"}),
        _postgres({"path": "postgres://db/gym", "table": '"public"."dues"'}),
    ),
    "postgres mapping and url": (
        _postgres({"host": "db", "database": "gym", "table": "dues"}),
        _postgres({"path": "postgres://user@DB:5432/gym", "table": "public.dues"}),
    ),
    "postgresql label, mapping and url": (
        _place({"host": "db", "database": "gym", "table": "dues"}, "postgresql"),
        _postgres({"path": "postgres://db/gym", "table": "public.dues"}),
    ),
    "mapping host case": (
        _postgres({"host": "DB", "database": "gym", "table": "dues"}),
        _postgres({"host": "db", "database": "gym", "table": "dues"}),
    ),
    "pgvector and postgres": (
        _place({"host": "db", "database": "gym", "table": "dues"}, "pgvector", "postgres_table"),
        _postgres({"host": "db", "database": "gym", "table": "dues"}),
    ),
    "postgres text and mapping": (
        _postgres("gym.public.dues"),
        _postgres({"database": "gym", "schema": "public", "table": "dues"}),
    ),
    "snowflake under another platform": (
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
        _place({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}, "aws", "table"),
    ),
    "snowflake text and mapping": (
        _warehouse("GYM.PUBLIC.DUES"),
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
    ),
    "snowflake account case": (
        _warehouse({"account": "ACME", "database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
        _warehouse({"account": "acme", "database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
    ),
    "snowflake account on one side": (
        _warehouse({"account": "xy123", "database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
    ),
    "snowflake account with a region": (
        _warehouse({"account": "xy123.eu-west-1", "database": "GYM", "schema": "S", "table": "T"}),
        _warehouse({"account": "xy123", "database": "GYM", "schema": "S", "table": "T"}),
    ),
    "bigquery keys under gcp": (
        _gcs({"project": "p", "dataset": "gym", "table": "dues"}),
        _gcs({"database": "p", "schema": "gym", "table": "dues"}),
    ),
    "bigquery dotted table": (
        _gcs({"project": "p", "dataset": "gym", "table": "dues"}),
        _gcs({"table": "p.gym.dues"}),
    ),
    "bigquery text and mapping": (
        _gcs({"project": "p", "dataset": "gym", "table": "dues"}),
        _gcs("p.gym.dues"),
    ),
    "bigquery whole path in backticks as text": (
        _gcs({"project": "p", "dataset": "gym", "table": "dues"}),
        _gcs("`p.gym.dues`"),
    ),
    "bigquery whole path in backticks as a table": (
        _gcs({"project": "p", "dataset": "gym", "table": "dues"}),
        _gcs({"table": "`p.gym.dues`"}),
    ),
    "s3 dualstack host": (
        _place({"path": "s3://depot/dues.parquet"}),
        _place({"path": "https://s3.dualstack.eu-west-1.amazonaws.com/depot/dues.parquet"}),
    ),
    "s3 fips host": (
        _place({"path": "s3://depot/dues.parquet"}),
        _place({"path": "https://s3-fips.us-east-1.amazonaws.com/depot/dues.parquet"}),
    ),
    "s3 regional host": (
        _place({"path": "s3://depot/dues.parquet"}),
        _place({"path": "https://s3.eu-west-1.amazonaws.com/depot/dues.parquet"}),
    ),
    "s3 dualstack bucket host": (
        _place({"path": "s3://depot/dues.parquet"}),
        _place({"path": "https://depot.s3.dualstack.eu-west-1.amazonaws.com/dues.parquet"}),
    ),
    "gcs and gs": (
        _gcs({"path": "gcs://depot/dues.parquet"}),
        _gcs({"path": "gs://depot/dues.parquet"}),
    ),
    "a table beside an object path": (
        _place({"path": "s3://depot/gym/dues.parquet", "table": "dues"}),
        _place({"path": "s3://depot/gym/dues.parquet"}),
    ),
    "https path style bucket case": (
        _gcs({"path": "https://storage.googleapis.com/Depot/dues.parquet"}),
        _gcs({"path": "gs://depot/dues.parquet"}),
    ),
    "bucket and path under bigquery": (
        _place({"bucket": "depot", "path": "dues.parquet"}, "bigquery"),
        _gcs({"path": "gs://depot/dues.parquet"}),
    ),
    "azure abfss and abfs": (
        _azure("abfss://data@acct.dfs.core.windows.net/gym/dues.parquet"),
        _azure("abfs://data@acct.dfs.core.windows.net/gym/dues.parquet"),
    ),
    "azure wasbs and abfss": (
        _azure("wasbs://data@acct.blob.core.windows.net/gym/dues.parquet"),
        _azure("abfss://data@acct.dfs.core.windows.net/gym/dues.parquet"),
    ),
    "azure https blob and dfs": (
        _azure("https://acct.blob.core.windows.net/data/gym/dues.parquet"),
        _azure("https://acct.dfs.core.windows.net/data/gym/dues.parquet"),
    ),
    "azure https and wasb": (
        _azure("https://ACCT.blob.core.windows.net/data/gym/dues.parquet"),
        _azure("wasb://data@acct.blob.core.windows.net/gym/dues.parquet"),
    ),
    "azure trailing slash": (
        _azure("abfss://data@acct.dfs.core.windows.net/gym/dues/"),
        _azure("abfss://data@acct.dfs.core.windows.net/gym/dues"),
    ),
}

_DIFFERENT = {
    "buckets": (
        _place({"bucket": "gym-prod", "path": "dues.parquet"}),
        _place({"bucket": "gym-archive", "path": "dues.parquet"}),
    ),
    "buckets in the url": (
        _place({"path": "s3://gym-prod/dues.parquet"}),
        _place({"path": "s3://gym-archive/dues.parquet"}),
    ),
    "keys": (
        _place({"path": "s3://depot/gym/dues.parquet"}),
        _place({"path": "s3://depot/gym/fees.parquet"}),
    ),
    "stores": (
        _place({"path": "s3://depot/dues.parquet"}),
        _gcs({"path": "gs://depot/dues.parquet"}),
    ),
    "key case": (_place({"path": "s3://depot/Dues"}), _place({"path": "s3://depot/dues"})),
    "bigquery datasets": (
        _gcs({"project": "p", "dataset": "gym", "table": "dues"}),
        _gcs({"project": "p", "dataset": "club", "table": "dues"}),
    ),
    "snowflake quoted case": (
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": "DUES"}),
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": '"dues"'}),
    ),
    "postgres schemas": (
        _postgres({"host": "db", "database": "gym", "table": "dues"}),
        _postgres({"host": "db", "database": "gym", "schema": "billing", "table": "dues"}),
    ),
    "postgres quoted case": (
        _postgres({"path": "postgres://db/gym", "table": "public.dues"}),
        _postgres({"path": "postgres://db/gym", "table": '"public"."Dues"'}),
    ),
    "bigquery case": (
        _gcs({"project": "p", "dataset": "GYM", "table": "dues"}),
        _gcs({"project": "p", "dataset": "gym", "table": "dues"}),
    ),
    "bigquery case in a dotted table": (
        _gcs({"table": "p.GYM.dues"}),
        _gcs({"table": "p.gym.dues"}),
    ),
    "quoted case on another platform label": (
        _warehouse({"database": "GYM", "schema": "PUBLIC", "table": '"dues"'}),
        _place({"database": "GYM", "schema": "PUBLIC", "table": '"DUES"'}, "aws", "table"),
    ),
    "bigquery case in a backticked path": (
        _gcs("`p.GYM.dues`"),
        _gcs("`p.gym.dues`"),
    ),
    "a host that is not amazon's": (
        _place({"path": "s3://depot/dues.parquet"}),
        _place({"path": "https://s3.dualstack.eu-west-1.amazonaws.example.com/depot/dues.parquet"}),
    ),
    "gs buckets": (
        _gcs({"path": "gcs://depot/dues.parquet"}),
        _gcs({"path": "gs://other/dues.parquet"}),
    ),
    "azure containers": (
        _azure("abfss://data@acct.dfs.core.windows.net/dues.parquet"),
        _azure("abfss://archive@acct.dfs.core.windows.net/dues.parquet"),
    ),
    "azure accounts": (
        _azure("abfss://data@acct.dfs.core.windows.net/dues.parquet"),
        _azure("abfss://data@other.dfs.core.windows.net/dues.parquet"),
    ),
    "azure keys": (
        _azure("abfss://data@acct.dfs.core.windows.net/Dues.parquet"),
        _azure("abfss://data@acct.dfs.core.windows.net/dues.parquet"),
    ),
    "snowflake databases": (
        _warehouse("GYM.PUBLIC.DUES"),
        _warehouse({"database": "CLUB", "schema": "PUBLIC", "table": "DUES"}),
    ),
}


def _bound_twice(one: Any, other: Any) -> Dict[str, Any]:
    """An opted-in expose bound as *one*, and a plain twin of it bound as *other*."""
    built = _with_twin(_suppress)
    built["exposes"][0]["binding"] = json.loads(json.dumps(one))
    built["exposes"][1]["binding"] = json.loads(json.dumps(other))
    return built


@pytest.mark.parametrize("spelling", _SPELLINGS)
def test_one_dataset_in_two_spellings_is_refused_as_twins_by_validate(spelling):
    one, other = _SPELLINGS[spelling]
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        perturbed.check_contract(_bound_twice(one, other))
    assert "not treated alike" in str(caught.value)
    assert "dues" in str(caught.value) and "dues_two" in str(caught.value)
    with pytest.raises(perturbed.PerturbationRefused):
        perturbed.check_contract(_bound_twice(other, one))


def test_a_binding_whose_keys_cannot_be_sorted_is_one_binding_in_any_order():
    built = _with_twin(_suppress)
    built["exposes"][0]["binding"] = {"platform": "local", "location": {1: "a", "b": 2}}
    built["exposes"][1]["binding"] = {"platform": "local", "location": {"b": 2, 1: "a"}}
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        perturbed.check_contract(built)
    assert "not treated alike" in str(caught.value)


@pytest.mark.parametrize("alone", [EXPOSE, "dues_two"])
@pytest.mark.parametrize("spelling", _SPELLINGS)
def test_one_dataset_in_two_spellings_is_refused_as_twins_before_a_write_in_a_run(
    tmp_path, no_reading, spelling, alone
):
    path = write(tmp_path, dues())
    one, other = _SPELLINGS[spelling]
    with pytest.raises(ProfileError) as caught:
        _profile_alone(_bound_twice(one, other), alone, path, tmp_path)
    _refuses_one_source_two_ways(caught.value)
    assert "amount" in str(caught.value) and "/" not in str(caught.value)


@pytest.mark.parametrize("different", _DIFFERENT)
def test_two_datasets_are_not_twins_and_each_profiles_alone(tmp_path, different):
    one, other = _DIFFERENT[different]
    built = _bound_twice(one, other)
    perturbed.check_contract(built)
    path = write(tmp_path, dues())
    for each in (EXPOSE, "dues_two"):
        _profile_alone(built, each, path, tmp_path)


def _validated(built: Any) -> List[str]:
    """The errors ``fluid validate`` reports for a contract: its schema, then its rules."""
    from types import SimpleNamespace as Args

    from fluid_build.cli.validate import _validate_contract_for_version
    from fluid_build.schema_manager import FluidSchemaManager, SchemaVersion

    result = _validate_contract_for_version(
        built,
        SchemaVersion.parse("0.7.7"),
        Args(offline=True, quiet=True, verbose=False, strict=False, schema_version=None),
        FluidSchemaManager(),
        logging.getLogger("validate-twins"),
    )
    return [getattr(each, "message", str(each)) for each in result.errors]


def _twin_errors(found: List[str]) -> List[str]:
    return [each for each in found if "read one source" in each]


def test_validate_reports_twins_of_one_binding_and_names_the_exposes():
    found = _twin_errors(_validated(_bound(_suppress, {"path": "s3://depot/gym/dues.parquet"})))
    assert len(found) == 1
    assert "exposes[dues]" in found[0] and "exposes[dues_two]" in found[0]
    assert "amount" in found[0] and "depot" not in found[0] and "s3" not in found[0]


def test_validate_does_not_look_for_twins_when_no_expose_opts_in(monkeypatch):
    def looked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the twin check ran")

    monkeypatch.setattr(perturbed, "check_contract", looked)
    plain = _bound(_suppress, {"path": "d.csv"})
    for each in plain["exposes"]:
        each["policy"]["privacy"] = {"sensitiveSums": "suppress"}
    assert _twin_errors(_validated(plain)) == []


_VALIDATE_IN_A_FRESH_PROCESS = """
import json, logging, sys
from types import SimpleNamespace
from fluid_build.cli.validate import _validate_contract_for_version
from fluid_build.schema_manager import FluidSchemaManager, SchemaVersion

built = json.loads(sys.argv[1])
args = SimpleNamespace(offline=True, quiet=True, verbose=False, strict=False, schema_version=None)
result = _validate_contract_for_version(
    built, SchemaVersion.parse("0.7.7"), args, FluidSchemaManager(), logging.getLogger("fresh")
)
messages = [getattr(each, "message", str(each)) for each in result.errors]
print(json.dumps({
    "loaded": "fluid_build.profiler.perturbed" in sys.modules,
    "twins": [each for each in messages if "read one source" in each],
}))
"""


def _validate_in_a_fresh_process(built: Dict[str, Any]) -> Dict[str, Any]:
    import os
    import subprocess
    import sys

    root = Path(perturbed.__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(root)}
    done = subprocess.run(
        [sys.executable, "-c", _VALIDATE_IN_A_FRESH_PROCESS, json.dumps(built)],
        capture_output=True,
        text=True,
        env=env,
        check=True,
        timeout=240,
    )
    found: Dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return found


def test_validating_a_contract_that_opts_in_to_nothing_does_not_import_the_profiler():
    plain = _bound(_suppress, {"path": "d.csv"})
    plain["exposes"][0]["policy"]["privacy"] = {"sensitiveSums": "suppress"}
    found = _validate_in_a_fresh_process(plain)
    assert found["loaded"] is False and found["twins"] == []


def test_validating_a_contract_that_opts_in_still_refuses_twins():
    found = _validate_in_a_fresh_process(_bound(_suppress, {"path": "d.csv"}))
    assert found["loaded"] is True and len(found["twins"]) == 1


@pytest.mark.parametrize("privacy", ["x", ["x"], 7, None], ids=["text", "list", "number", "null"])
def test_validate_of_a_malformed_privacy_block_reports_the_schema_error_and_does_not_crash(
    privacy,
):
    built = contract()
    built["exposes"][0]["policy"]["privacy"] = privacy
    found = _validated(built)
    assert any(each.startswith("exposes[0].policy.privacy:") for each in found)
    assert _twin_errors(found) == []


def test_the_twin_check_of_a_malformed_policy_does_not_crash():
    from fluid_build.cli.validate import _perturbation_twin_check
    from fluid_build.schema_manager import ValidationResult

    for policy in ("strict", ["x"], 7, {"privacy": "on"}):
        built = _with_twin(_suppress)
        built["exposes"][0]["policy"] = policy
        result = ValidationResult(True, [], [])
        _perturbation_twin_check(result, built)
        assert result.errors == []
    built = _with_twin(_suppress)
    built["exposes"].append("junk")
    result = ValidationResult(True, [], [])
    _perturbation_twin_check(result, built)


def test_a_twin_whose_schema_is_not_a_list_crashes_nothing(tmp_path):
    def broken(expose: Dict[str, Any]) -> None:
        _suppress(expose)
        expose["contract"]["schema"] = 7

    built = _bound(broken, {"path": "d.ndjson"})
    # it declares no column, so it writes no sum of one: nothing to hold it to, and no crash
    perturbed.check_contract(built)
    assert _twin_errors(_validated(built)) == []
    assert any("schema" in each for each in _validated(built))
    path = write(tmp_path, dues())
    profiled = _profile_alone(built, EXPOSE, path, tmp_path)
    assert profiled.document
    # the treatment of such an expose is one no other expose shares
    one = perturbed._treatment_of(built, built["exposes"][1], RULE)
    again = perturbed._treatment_of(built, built["exposes"][1], RULE)
    assert one is not None and one != again


def _fee(expose: Dict[str, Any]) -> None:
    """The expose declares a second sensitive number column, ``fee``."""
    expose["contract"]["schema"].append(
        {"name": "fee", "type": "decimal(10,2)", "sensitivity": "confidential"}
    )


def _only_fee(expose: Dict[str, Any]) -> None:
    """The expose declares ``fee`` and no ``amount``, and groups by another column."""
    _fee(expose)
    expose["contract"]["schema"] = [
        each for each in expose["contract"]["schema"] if each["name"] != "amount"
    ]
    expose["policy"]["privacy"]["perturbation"]["groupBy"] = ["term"]


def _prepared(built: Dict[str, Any], path: str, cwd: Path) -> Dict[str, Any]:
    """Prepare both exposes of *built* over one source, as a run that profiles both does."""
    ids = [each["exposeId"] for each in built["exposes"]]
    return perturbed.prepare(
        built,
        ids,
        {each: ("club",) for each in ids},
        {
            each["exposeId"]: frozenset(
                column["name"] for column in each["contract"]["schema"] if column.get("sensitivity")
            )
            for each in built["exposes"]
        },
        sources={each: (path, None) for each in ids},
        cwd=cwd,
    )


def test_an_opted_in_twin_that_adds_a_column_is_held_on_the_columns_they_share(tmp_path):
    path = write(tmp_path, dues())
    built = _bound(_fee, {"path": path})
    perturbed.check_contract(built)
    found = _prepared(built, path, tmp_path)
    assert set(found[EXPOSE].scales) == {"amount"}
    assert set(found["dues_two"].scales) == {"amount", "fee"}
    assert _twin_errors(_validated(built)) == []
    profile_exposes(
        built, [ExposeSource(EXPOSE, path)], backend=_stats.load_backend(), cwd=tmp_path
    )


def test_opted_in_exposes_over_one_binding_with_no_sensitive_column_in_common_are_not_twins(
    tmp_path,
):
    path = write(tmp_path, dues())
    built = _bound(_only_fee, {"path": path})
    perturbed.check_contract(built)
    found = _prepared(built, path, tmp_path)
    assert set(found[EXPOSE].scales) == {"amount"} and set(found["dues_two"].scales) == {"fee"}
    assert found[EXPOSE].group_by == ("region",) and found["dues_two"].group_by == ("term",)
    assert _twin_errors(_validated(built)) == []


def _fee_grouped_by_term(expose: Dict[str, Any]) -> None:
    _fee(expose)
    expose["policy"]["privacy"]["perturbation"]["groupBy"] = ["term"]


def _fee_plain(expose: Dict[str, Any]) -> None:
    _fee(expose)
    _suppress(expose)


def _fee_in_both(change: Any) -> Dict[str, Any]:
    """Both exposes declare ``fee``, the second altered by *change* (``amount`` is alike)."""
    built = _with_twin(lambda each: None)
    for each in built["exposes"]:
        _fee(each)
    change(built["exposes"][1])
    return built


@pytest.mark.parametrize(
    "change, column",
    [
        pytest.param(_fee_grouped_by_term, "amount", id="the-shared-column-grouped-otherwise"),
        pytest.param(_fee_plain, "amount", id="the-shared-column-written-plainly"),
        pytest.param(_other_base, "amount", id="the-shared-column-with-another-base"),
        pytest.param(_other_scale, "amount", id="the-shared-column-with-another-scale"),
    ],
)
def test_an_opted_in_twin_that_adds_a_column_is_still_refused_where_it_differs_on_a_shared_one(
    tmp_path, change, column
):
    path = write(tmp_path, dues())

    def altered(expose: Dict[str, Any]) -> None:
        _fee(expose)
        change(expose)

    built = _bound(altered, {"path": path})
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        perturbed.check_contract(built)
    assert "not treated alike" in str(caught.value) and column in str(caught.value)
    with pytest.raises(perturbed.PerturbationRefused):
        _prepared(built, path, tmp_path)


@pytest.mark.parametrize("change", [_fee_grouped_by_term, _fee_plain, _other_base])
def test_two_exposes_that_both_declare_a_column_are_held_to_it_whatever_else_they_add(
    tmp_path, change
):
    path = write(tmp_path, dues())
    built = _fee_in_both(change)
    for each in built["exposes"]:
        each["binding"]["location"] = {"path": path}
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        perturbed.check_contract(built)
    assert "not treated alike" in str(caught.value)


def _reversed(built: Dict[str, Any]) -> Dict[str, Any]:
    """The same contract with its exposes in the other order (the opted-in one last)."""
    built["exposes"].reverse()
    return built


def test_twins_are_refused_by_validate_and_the_contract_check_whichever_expose_comes_first():
    for place in ({"path": "s3://depot/gym/dues.parquet"}, {"path": "d.csv"}):
        for built in (_bound(_suppress, place), _reversed(_bound(_suppress, place))):
            with pytest.raises(perturbed.PerturbationRefused):
                perturbed.check_contract(built)
            found = _twin_errors(_validated(built))
            assert len(found) == 1 and "dues_two" in found[0] and "amount" in found[0]


def test_a_contract_whose_only_opt_in_is_not_its_first_expose_is_held_to_it(tmp_path, no_reading):
    path = write(tmp_path, dues())
    built = _reversed(_bound(_suppress, {"path": path}))
    assert built["exposes"][0]["exposeId"] == "dues_two"
    for alone in (EXPOSE, "dues_two"):
        with pytest.raises(ProfileError) as caught:
            _profile_alone(built, alone, path, tmp_path)
        _refused_as_twins(caught.value)
    with pytest.raises(perturbed.PerturbationRefused):
        perturbed.prepare(
            built,
            [EXPOSE],
            {EXPOSE: ("club",)},
            {EXPOSE: frozenset({"amount"})},
            sources={EXPOSE: (path, None)},
            cwd=tmp_path,
        )
    assert perturbed._any_opt_in(built)


def test_by_choice_of_the_spec_an_expose_with_only_a_sensitive_text_column_is_not_a_twin(tmp_path):
    def text_only(expose: Dict[str, Any]) -> None:
        _absent(expose)
        expose["contract"]["schema"] = [
            {"name": "note", "type": "string", "sensitivity": "confidential"},
            {"name": "club", "type": "string"},
        ]

    path = write(tmp_path, dues())
    built = _bound(text_only, {"path": path})
    perturbed.check_contract(built)
    assert _twin_errors(_validated(built)) == []
    _prepare_two(built, (path, None), (path, None), tmp_path)


def test_a_file_name_with_a_nul_byte_is_identified_without_a_crash_at_every_step(monkeypatch):
    name = "d\x00.csv"
    found = perturbed._file_identity(Path(name))
    assert found[0] == "path"
    assert perturbed._identity(name, None, None)[0] == "file"
    # the step after the real path is looked up, and the lookup of the source, each stand alone
    monkeypatch.setattr(perturbed.os.path, "realpath", lambda _path: "/some/where")
    monkeypatch.setattr(perturbed.os, "stat", _raising(ValueError("embedded null byte")))
    assert perturbed._file_identity(Path(name)) == ("path", "/some/where")
    monkeypatch.setattr(perturbed.os, "stat", _raising(OSError("no such file")))
    assert perturbed._file_identity(Path(name)) == ("path", "/some/where")
    monkeypatch.setattr(perturbed, "_file_identity", _raising(ValueError("embedded null byte")))
    assert perturbed._identity(name, None, None) == ("text", name, "")
    monkeypatch.setattr(perturbed, "_file_identity", _raising(OSError("no such file")))
    assert perturbed._identity(name, "Fees", None) == ("text", name, "fees")


def _raising(error: BaseException) -> Any:
    def raiser(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    return raiser


def _projecting(expose: Dict[str, Any]) -> None:
    _absent(expose)
    expose["contract"]["schema"] = [
        each for each in expose["contract"]["schema"] if each["name"] != "amount"
    ]


def test_an_expose_over_the_same_file_that_does_not_declare_the_column_is_not_a_twin(tmp_path):
    path = write(tmp_path, dues())
    _prepare_two(_with_twin(_projecting), (path, None), (path, None), tmp_path)
    built = _bound(_projecting, {"path": path})
    perturbed.check_contract(built)


@pytest.mark.parametrize("change", [_other_scale, _other_base, _suppress])
def test_an_expose_that_declares_the_column_and_treats_it_otherwise_is_still_a_twin(
    tmp_path, change
):
    path = write(tmp_path, dues())
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        _prepare_two(_with_twin(change), (path, None), (path, None), tmp_path)
    assert "not treated alike" in str(caught.value) and "amount" in str(caught.value)


def test_a_sensitive_column_that_is_not_a_number_is_part_of_the_treatment(tmp_path):
    def fee(sensitive: bool) -> Any:
        def add(expose: Dict[str, Any]) -> None:
            column: Dict[str, Any] = {"name": "fee", "type": "money"}
            if sensitive:
                column["sensitivity"] = "confidential"
            expose["contract"]["schema"].append(column)

        return add

    built = contract()
    fee(True)(built["exposes"][0])
    second = json.loads(json.dumps(built["exposes"][0]))
    second["exposeId"] = "dues_two"
    second["contract"]["schema"][-1].pop("sensitivity")
    built["exposes"].append(second)
    ids = [EXPOSE, "dues_two"]
    sensitive = {EXPOSE: frozenset({"amount", "fee"}), "dues_two": frozenset({"amount"})}
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        perturbed.prepare(
            built,
            ids,
            {each: ("club",) for each in ids},
            sensitive,
            sources={each: ("d.ndjson", None) for each in ids},
        )
    assert "not treated alike" in str(caught.value)
    # the same on both is fine
    fee(True)(built["exposes"][1])
    built["exposes"][1]["contract"]["schema"].pop(-2)
    sensitive["dues_two"] = frozenset({"amount", "fee"})
    perturbed.prepare(
        built,
        ids,
        {each: ("club",) for each in ids},
        sensitive,
        sources={each: ("d.ndjson", None) for each in ids},
    )


# -- the audit is held to the table's own span ----------------------------------------------------


def test_the_audit_receives_the_noise_tables_own_span(tmp_path, monkeypatch):
    seen: List[Any] = []
    _spy_on(
        monkeypatch,
        _cells,
        "audit",
        lambda args, kwargs, _found: seen.append(args[4] if len(args) > 4 else kwargs["span"]),
    )
    result = profile(tmp_path, dues())
    assert perturbed_entries(result)
    own = _cells.NoiseTable(read_key(SecretSource(SECRET_ENV, None))).span
    assert seen and all(each == own for each in seen)
    assert own != (Fraction(_cells.DEFAULT_HOLE), Fraction(1))


# -- what each of these tests pins -----------------------------------------------------------------


def test_a_plain_cell_moves_by_the_contracts_base_share(tmp_path, monkeypatch):
    rows = dues()
    plain = [name for name in REGIONS if name not in DOMINATED]
    widest = 0.0
    for number in range(4):
        monkeypatch.setenv(SECRET_ENV, f"base-share-secret-{number:02d}-" + "b" * 32)
        wide = profile(tmp_path, rows, contract(perturbation={"basePercent": 50}))
        narrow = profile(tmp_path, rows)
        for name in plain:
            top = max(contributor_totals(rows, name))
            far = abs(_cell_in(wide, EXPOSE, name) - measured_sum(rows, name)) / top
            near = abs(_cell_in(narrow, EXPOSE, name) - measured_sum(rows, name)) / top
            assert far <= Fraction(1, 2) + Fraction(1, 100) and near <= Fraction(11, 100)
            widest = max(widest, float(far))
    # no cell of the default share lies further than a tenth; a share of half lies further
    assert widest > 0.11


def test_a_sensitive_column_of_a_type_that_states_no_scale_has_no_exact_sum(tmp_path):
    rows = [dict(row, fee=str(row["amount"])) for row in dues()]
    built = contract()
    built["exposes"][0]["contract"]["schema"].append(
        {"name": "fee", "type": "money", "sensitivity": "confidential"}
    )
    result = profile(tmp_path, rows, built)
    fee = result.document["tables"][EXPOSE]["columns"]["fee"]
    assert fee["domain"] == "number"
    assert "value" not in fee["metrics"]["sum"] and fee["metrics"]["sum"]["status"] != "F"
    for each in fee.get("statistics", ()):
        assert all("Sx" not in cell for cell in each["groups"])
    assert ("dues.fee cell perturbation", perturbed._NO_SCALE) in result.not_measured
    assert not re.search(r"\d\.\d\d", json.dumps(fee))


def test_a_grouping_column_no_other_statistic_reads_still_releases_the_sum(tmp_path):
    rows = dues()
    # zone is withheld from the profile, so only the grouping reads it
    built = contract(
        group_by=("zone",),
        top={
            "formalDpRequired": False,
            "sensitiveColumns": [{"expose": EXPOSE, "column": "zone"}],
        },
    )
    result = profile(tmp_path, rows, built, bundle=False)
    assert "zone" not in result.document["tables"][EXPOSE]["columns"]
    assert result.not_measured == ()
    assert perturbed_entries(result)
    assert "value" in column(result)["metrics"]["sum"]
    assert released_sum(result) != measured_sum(rows)


def test_the_run_looks_for_the_binding_against_the_runs_directory(
    tmp_path, no_reading, monkeypatch
):
    write(tmp_path, dues())
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    built = _own_bindings(_two_exposes(("term",)))
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            built,
            [
                ExposeSource(EXPOSE, "d.ndjson"),
                ExposeSource("dues_two", str(tmp_path / "d.ndjson")),
            ],
            backend=_stats.load_backend(),
            cwd=tmp_path,
        )
    _refuses_one_source_two_ways(caught.value)


def test_a_release_reads_the_secret_and_prepares_the_opt_in_once(tmp_path, monkeypatch):
    prepared: List[Any] = []
    keys: List[Any] = []
    real_prepare, real_key = perturbed.prepare, perturbed.read_key

    def counting_prepare(*args: Any, **kwargs: Any) -> Any:
        prepared.append(args)
        return real_prepare(*args, **kwargs)

    def counting_key(source: Any, **kwargs: Any) -> Any:
        keys.append(source)
        return real_key(source, **kwargs)

    monkeypatch.setattr(perturbed, "prepare", counting_prepare)
    monkeypatch.setattr(perturbed, "read_key", counting_key)
    # a distorted release reads the records as they were as well: that run perturbs nothing
    built = contract(masking=[{"column": "paid_on", "strategy": "shift"}])
    built["exposes"][0]["contract"]["schema"].append(
        {"name": "paid_on", "type": "date", "sensitivity": "confidential"}
    )
    rows = [
        {**row, "paid_on": f"2026-0{1 + number % 5}-1{number % 9}"}
        for number, row in enumerate(dues())
    ]
    result = profile(
        tmp_path,
        rows,
        built,
        bundle=False,
        release=confidentiality.Release(("distorted",)),
        review=True,
    )
    assert perturbed_entries(result)
    assert len(prepared) == 1 and len(keys) == 1


def _distorted(built: Dict[str, Any]) -> Dict[str, Any]:
    """The contract, each expose with a masking rule that shifts a date (a distorted release)."""
    for each in built["exposes"]:
        each["policy"]["privacy"]["masking"] = [{"column": "paid_on", "strategy": "shift"}]
        each["contract"]["schema"].append(
            {"name": "paid_on", "type": "date", "sensitivity": "confidential"}
        )
    return built


def _dated_file(tmp_path: Path) -> str:
    rows = [
        {**row, "paid_on": f"2026-0{1 + number % 5}-1{number % 9}"}
        for number, row in enumerate(dues())
    ]
    return write(tmp_path, rows)


def _dropping_the_key(built: Dict[str, Any]) -> Dict[str, Any]:
    _drop_key(built["exposes"][0])
    return built


@pytest.mark.parametrize(
    "build, event",
    [
        pytest.param(
            lambda: _distorted(_bound(_suppress, {"path": "d.ndjson"})),
            "profile_perturbation_invalid",
            id="a-twin",
        ),
        pytest.param(
            lambda: _dropping_the_key(_distorted(contract())),
            "profile_perturbation_needs_contributor_key",
            id="no-contributor-key",
        ),
    ],
)
@pytest.mark.parametrize("tier", [("distorted",), ("coarse", "distorted")])
def test_a_distorted_release_is_refused_before_any_record_is_read(
    tmp_path, no_reading, build, event, tier
):
    path = _dated_file(tmp_path)
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            build(),
            [ExposeSource(EXPOSE, path)],
            backend=_stats.load_backend(),
            cwd=tmp_path,
            release=confidentiality.Release(tier, confidentiality.DEFAULT_COARSENING),
        )
    assert caught.value.event == event
    assert caught.value.context["read"].startswith("nothing")


def test_the_summaries_of_a_table_match_the_document_after_a_release_and_a_fallback(tmp_path):
    rules = [{"type": "range", "constraint": ">= -1000 AND <= 1000"}]
    released = profile(tmp_path, dues())
    fallen = profile(tmp_path, dues(), contract(amount_rules=rules), bundle=False)
    assert fallen.not_measured and perturbed_entries(released)
    for result in (released, fallen):
        table = result.tables[0]
        written = runner._statistic_summaries(result.document["tables"][EXPOSE]["columns"])
        assert (
            table.statistics,
            table.withheld_statistics,
            table.partly_withheld_statistics,
        ) == written
    # a release publishes every group of its grouping; a fallback writes the sums withheld
    assert any(
        name[1] == "mean/1" and name[2] == "region" for name in released.tables[0].statistics
    )


def test_an_opted_in_twin_a_run_does_not_profile_is_accepted_when_it_is_treated_alike(tmp_path):
    path = write(tmp_path, dues())
    built = _bound(lambda expose: None, {"path": path})
    found = perturbed.prepare(
        built,
        [EXPOSE],
        {EXPOSE: ("club",)},
        {EXPOSE: frozenset({"amount"})},
        sources={EXPOSE: (path, None)},
        cwd=tmp_path,
    )
    assert set(found) == {EXPOSE}
    perturbed.check_contract(built)

    def regroup(expose: Dict[str, Any]) -> None:
        expose["policy"]["privacy"]["perturbation"]["groupBy"] = ["term"]

    with pytest.raises(perturbed.PerturbationRefused):
        perturbed.prepare(
            _bound(regroup, {"path": path}),
            [EXPOSE],
            {EXPOSE: ("club",)},
            {EXPOSE: frozenset({"amount"})},
            sources={EXPOSE: (path, None)},
            cwd=tmp_path,
        )


# -- what each of these tests pins, one group at a time ----------------------------------------


def _copy_of(built: Dict[str, Any], expose_id: str, path: str, change: Any) -> None:
    """Append a copy of the first expose, named *expose_id* and bound to *path*, altered."""
    copied = json.loads(json.dumps(built["exposes"][0]))
    copied["exposeId"] = expose_id
    copied["binding"]["location"] = {"path": path}
    change(copied)
    built["exposes"].append(copied)


def test_a_run_is_refused_only_for_the_groups_of_sources_it_profiles(tmp_path):
    built = contract()
    built["exposes"][0]["binding"]["location"] = {"path": "a.csv"}
    _copy_of(built, "b_one", "b.csv", lambda expose: None)
    _copy_of(built, "b_two", "b.csv", _suppress)
    with pytest.raises(perturbed.PerturbationRefused):
        perturbed.check_contract(built)
    path = write(tmp_path, dues())
    # the group the contract holds unalike is not one this run profiles: it reads the other
    profiled = _profile_alone(built, EXPOSE, path, tmp_path)
    assert profiled.document
    with pytest.raises(ProfileError) as caught:
        _profile_alone(built, "b_one", path, tmp_path)
    assert caught.value.event == "profile_perturbation_invalid"
    assert "b_one" in str(caught.value) and "b_two" in str(caught.value)


def test_a_distorted_release_looks_for_the_binding_against_the_runs_directory(
    tmp_path, no_reading, monkeypatch
):
    path = _dated_file(tmp_path)
    (tmp_path / "link.ndjson").symlink_to(path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    built = _distorted(_with_twin(_suppress))
    built["exposes"][0]["binding"]["location"] = {"path": "d.ndjson"}
    built["exposes"][1]["binding"]["location"] = {"path": "link.ndjson"}
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            built,
            [ExposeSource(EXPOSE, path)],
            backend=_stats.load_backend(),
            cwd=tmp_path,
            release=confidentiality.Release(("distorted",), confidentiality.DEFAULT_COARSENING),
        )
    assert caught.value.event == "profile_perturbation_invalid"
    assert caught.value.context["read"].startswith("nothing")


def test_a_contributor_key_naming_no_column_is_refused_before_a_distorted_release_reads(
    tmp_path, no_reading
):
    built = _distorted(contract(key=("nobody",)))
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            built,
            [ExposeSource(EXPOSE, _dated_file(tmp_path))],
            backend=_stats.load_backend(),
            cwd=tmp_path,
            release=confidentiality.Release(("distorted",), confidentiality.DEFAULT_COARSENING),
        )
    assert caught.value.event == "profile_contributor_key_refused"
    assert "nobody" in str(caught.value)
    assert caught.value.context["read"].startswith("nothing")


def test_a_formal_guarantee_requirement_refuses_a_distorted_release_before_any_read(
    tmp_path, no_reading, monkeypatch
):
    # the secret is missing too: the contract's requirement is the first refusal, as in any release
    monkeypatch.delenv(SECRET_ENV)
    built = _distorted(contract(top={"formalDpRequired": True}))
    with pytest.raises(ProfileError) as caught:
        profile_exposes(
            built,
            [ExposeSource(EXPOSE, _dated_file(tmp_path))],
            backend=_stats.load_backend(),
            cwd=tmp_path,
            release=confidentiality.Release(("distorted",), confidentiality.DEFAULT_COARSENING),
        )
    assert caught.value.event == "profile_policy_needs_formal_privacy"
    assert caught.value.context["read"].startswith("nothing")


def test_an_expose_without_a_usable_id_is_not_part_of_any_group(tmp_path):
    built = contract()
    for name in ("none", 3):
        _copy_of(built, "x", "d.csv", lambda expose: None)
        if name == "none":
            del built["exposes"][-1]["exposeId"]
        else:
            built["exposes"][-1]["exposeId"] = name
    # both declare the sensitive column over the opted-in expose's binding, and name no expose
    perturbed.check_contract(built)
    assert _twin_errors(_validated(built)) == []
    path = write(tmp_path, dues())
    profiled = _profile_alone(built, EXPOSE, path, tmp_path)
    assert profiled.document


def test_an_expose_whose_sensitive_columns_cannot_be_read_is_held_unreadable(monkeypatch):
    built = _bound(lambda expose: None, {"path": "d.csv"})
    perturbed.check_contract(built)
    real = confidentiality.sensitive_columns

    def broken(contract_: Any, ids: Sequence[str]) -> Any:
        if list(ids) == ["dues_two"]:
            raise TypeError("a shape nobody planned for")
        return real(contract_, ids)

    monkeypatch.setattr(confidentiality, "sensitive_columns", broken)
    with pytest.raises(perturbed.PerturbationRefused) as caught:
        perturbed.check_contract(built)
    assert "not treated alike" in str(caught.value)


# -- validate reports every refusal the contract makes alone ------------------------------------


def _drop_key(expose: Dict[str, Any]) -> None:
    expose["policy"]["privacy"].pop("contributorKey")


def _group_by_nothing(expose: Dict[str, Any]) -> None:
    expose["policy"]["privacy"]["perturbation"]["groupBy"] = ["nowhere"]


def _type_of_amount(type_name: str) -> Any:
    def change(expose: Dict[str, Any]) -> None:
        expose["contract"]["schema"][0]["type"] = type_name

    return change


def _moved_by(strategy: str) -> Any:
    def change(expose: Dict[str, Any]) -> None:
        expose["policy"]["privacy"]["masking"] = [{"column": "amount", "strategy": strategy}]

    return change


def _perturbation_member(name: str, value: Any) -> Any:
    def change(expose: Dict[str, Any]) -> None:
        expose["policy"]["privacy"]["perturbation"][name] = value

    return change


_CONTRACT_REFUSALS = [
    pytest.param(_drop_key, "contributorKey", id="no-contributor-key"),
    pytest.param(_group_by_nothing, "nowhere", id="group-by-an-undeclared-column"),
    pytest.param(_type_of_amount("double"), "amount", id="double"),
    pytest.param(_type_of_amount("decimal"), "amount", id="plain-decimal"),
    pytest.param(_type_of_amount("decimal(40,39)"), "amount", id="scale-above-the-most"),
    pytest.param(_type_of_amount("decimal(5,6)"), "amount", id="scale-above-the-precision"),
    pytest.param(_moved_by("scale"), "amount", id="scale-rule"),
    pytest.param(_moved_by("shift"), "amount", id="shift-rule"),
    pytest.param(_moved_by("permute"), "amount", id="permute-rule"),
    pytest.param(_perturbation_member("basePercent", 5), "basePercent", id="base-below-default"),
    pytest.param(_perturbation_member("basePercent", "ten"), "basePercent", id="base-not-a-number"),
    pytest.param(_perturbation_member("secretEnv", 7), "perturbation", id="secret-source-shape"),
    pytest.param(_perturbation_member("groupBy", []), "groupBy", id="group-by-empty"),
]


def _own_messages(found: List[str], expose: str = EXPOSE) -> List[str]:
    return [each for each in found if each.startswith(f"exposes[{expose}].policy.privacy")]


@pytest.mark.parametrize(("change", "named"), _CONTRACT_REFUSALS)
def test_validate_reports_what_every_run_refuses_from_the_contract_alone(change, named):
    built = contract()
    change(built["exposes"][0])
    found = _own_messages(_validated(built))
    assert found, "validate passed a contract every run refuses"
    assert any(named in each for each in found)
    assert not any(_BANNED.search(each) for each in found)
    assert chr(0x2013) not in "".join(found) and chr(0x2014) not in "".join(found)


@pytest.mark.parametrize(("change", "named"), _CONTRACT_REFUSALS)
def test_validate_and_a_run_refuse_the_same_contracts_with_the_same_words(
    tmp_path, no_reading, change, named
):
    built = contract()
    change(built["exposes"][0])
    reported = perturbed.contract_refusals(built)
    assert [each for each, _ in reported] == [EXPOSE]
    refused = _refused(tmp_path, built)
    assert reported[0][1] == str(refused)


def test_a_contract_that_is_held_alike_has_no_refusal():
    assert perturbed.contract_refusals(contract()) == []
    assert _own_messages(_validated(contract())) == []


def test_validate_names_each_unreadable_twin_and_not_only_a_twin_that_differs():
    built = _bound(lambda expose: None, {"path": "d.csv"})
    for each in built["exposes"]:
        _drop_key(each)
    found = _validated(built)
    assert len(_own_messages(found, EXPOSE)) == 1
    assert len(_own_messages(found, "dues_two")) == 1


def test_validate_refuses_a_perturbation_block_without_the_opt_in(tmp_path, no_reading):
    built = contract(perturb=False, perturbation={"groupBy": ["region"]})
    found = _own_messages(_validated(built))
    assert found, "validate passed a contract every run refuses"
    assert any("sensitiveSums" in each and "perturbation" in each for each in found)
    assert [each for each, _ in perturbed.contract_refusals(built)] == [EXPOSE]
    assert perturbed.contract_refusals(built)[0][1] == str(_refused(tmp_path, built))


def test_validate_gives_no_message_when_nothing_opts_in(monkeypatch):
    def looked(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the contract was read as an opt in")

    monkeypatch.setattr(perturbed, "contract_refusals", looked)
    plain = contract(perturb=False, key=None)
    assert _own_messages(_validated(plain)) == []


def test_a_message_of_the_contract_names_no_secret_and_no_place(monkeypatch):
    monkeypatch.setenv("FLUID_DISTORTION_GYM_SUMS", "kept-out-of-messages-0123456789abcdef-01")
    built = contract(perturbation={"secretEnv": "FLUID_DISTORTION_GYM_SUMS"})
    _drop_key(built["exposes"][0])
    found = "".join(_validated(built))
    assert "kept-out-of-messages" not in found


# -- a wide decimal column is released exactly, whatever context the caller's decimals run under ---


@pytest.mark.parametrize(
    ("type_name", "factor"),
    [
        ("decimal(38,18)", "1000000000"),
        ("decimal(38,18)", "10000000000000000"),
        ("decimal(38,30)", "1000"),
        ("decimal(38,38)", "0.001"),
    ],
)
def test_a_wide_decimal_column_is_released_whatever_the_callers_decimal_context(
    tmp_path, type_name, factor
):
    rows = [
        {**each, "amount": format(Decimal(each["amount"]) * Decimal(factor), "f")}
        for each in dues()
    ]
    with decimal.localcontext() as ctx:
        ctx.prec = 5
        result = profile(tmp_path, rows, contract(amount_type=type_name), bundle=False)
    assert perturbed_entries(result)
    assert column(result)["metrics"]["sum"]["status"] == disclosure.FREE
    assert result.document["tables"][EXPOSE]["columns"]["amount"]["metrics"]["sum"]["value"]


# -- the output rule must leave the noise room for either sign of a dominated cell ----------------


def test_a_rule_whose_noise_the_audit_would_send_back_is_refused_before_reading(
    tmp_path, no_reading
):
    wide = replace(RULE, dominance_k="0.99", p_ratio="0.25", dominance_n=1)
    with pytest.raises(ProfileError) as caught:
        profile(tmp_path, dues(), rule=wide)
    assert caught.value.event == "profile_perturbation_invalid"
    assert "no room" in str(caught.value)
    assert caught.value.context["read"].startswith("nothing")


def test_a_rule_that_leaves_room_is_released_under_any_secret(tmp_path, monkeypatch):
    tight = replace(RULE, dominance_k="0.99", p_ratio="0.11", dominance_n=1)
    for number in range(8):
        monkeypatch.setenv(SECRET_ENV, f"another-secret-{number}-0123456789abcdefghijklmn")
        result = profile(tmp_path, dues(), rule=tight)
        assert perturbed_entries(result), number
        assert column(result)["metrics"]["sum"]["status"] == disclosure.FREE


# -- a grouping column the profile does not otherwise read, in a distorted release ------------------


def _shifted_dates(group_type: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    built = contract(masking=[{"column": "paid_on", "strategy": "shift"}], group_by=["zone"])
    schema = built["exposes"][0]["contract"]["schema"]
    schema.append({"name": "paid_on", "type": "date", "sensitivity": "confidential"})
    for each in schema:
        if each["name"] == "zone":
            each["type"] = group_type
    rows = [{**row, "paid_on": f"2026-0{1 + n % 5}-1{n % 9}"} for n, row in enumerate(dues())]
    return built, rows


_DISTORTED_TIERS = [("distorted",), ("coarse", "distorted")]


def _tier(names: Tuple[str, ...]) -> confidentiality.Release:
    return confidentiality.Release(
        names, confidentiality.DEFAULT_COARSENING if "coarse" in names else None
    )


@pytest.mark.parametrize("tier", _DISTORTED_TIERS)
@pytest.mark.parametrize("group_type", ["bytes", "binary", "time", "interval"])
def test_a_grouping_column_the_distortion_cannot_load_is_refused_before_reading(
    tmp_path, no_reading, tier, group_type
):
    built, rows = _shifted_dates(group_type)
    with pytest.raises(ProfileError) as caught:
        profile(tmp_path, rows, built, bundle=False, release=_tier(tier), review=True)
    assert caught.value.event == "profile_distorted_type"
    assert "dues.zone" in str(caught.value)


@pytest.mark.parametrize("tier", _DISTORTED_TIERS)
def test_a_grouping_column_is_read_for_the_distorted_pass_too(tmp_path, tier):
    built, rows = _shifted_dates("string")
    result = profile(tmp_path, rows, built, bundle=False, release=_tier(tier), review=True)
    assert perturbed_entries(result)


# -- a grouping column holds single values ---------------------------------------------------------


def _group_typed(type_name: str) -> Dict[str, Any]:
    built = contract(group_by=["zone"])
    for each in built["exposes"][0]["contract"]["schema"]:
        if each["name"] == "zone":
            each["type"] = type_name
    return built


_STRUCTURED = [
    "array<string>",
    "ARRAY",
    "string[]",
    "json",
    "jsonb",
    "object",
    "map<string,string>",
    "struct<a:int>",
    "variant",
    "list<int>",
]


@pytest.mark.parametrize("type_name", _STRUCTURED)
def test_a_grouping_column_of_a_structured_type_is_refused_before_reading(
    tmp_path, no_reading, type_name
):
    built = _group_typed(type_name)
    refused = _refused(tmp_path, built)
    assert refused.event == "profile_perturbation_invalid"
    assert "zone" in str(refused) and "groupBy" in str(refused)
    reported = [message for _, message in perturbed.contract_refusals(built)]
    assert reported == [str(refused)]


@pytest.mark.parametrize("type_name", ["string", "integer", "date", "uuid", "decimal(10,2)"])
def test_a_grouping_column_of_a_single_valued_type_is_accepted(type_name):
    assert perturbed.contract_refusals(_group_typed(type_name)) == []


def test_a_group_that_cannot_name_a_cell_falls_back_with_a_reason_and_no_value(tmp_path):
    # a type the profile does not plan, so the lists reach the grouping unread
    built = _group_typed("geography")
    rows = [{**each, "zone": ["secret-place", str(n % 3)]} for n, each in enumerate(dues())]
    result = profile_exposes(
        built,
        [ExposeSource(EXPOSE, write(tmp_path, rows))],
        backend=_stats.load_backend(),
        cwd=tmp_path,
    )
    ((what, why),) = [each for each in result.not_measured if "perturbation" in each[0]]
    assert what == "dues.amount cell perturbation" and why == perturbed._NOT_SCALAR
    assert "secret-place" not in json.dumps(result.document)
    assert column(result)["metrics"]["sum"]["status"] != disclosure.FREE


# -- an exposeId that is not text names no expose -------------------------------------------------


def _with_odd_sibling(built: Dict[str, Any], odd: Any) -> Dict[str, Any]:
    _copy_of(built, odd, "elsewhere.csv", lambda expose: None)
    return built


@pytest.mark.parametrize("odd", [["x"], {"a": 1}, 7, None, 1.5, True])
def test_a_contract_that_does_not_opt_in_profiles_as_it_does_without_an_odd_sibling(tmp_path, odd):
    plain = contract(perturb=False, key=None)
    alone = profile(tmp_path, dues(), copy.deepcopy(plain), bundle=False)
    beside = profile(tmp_path, dues(), _with_odd_sibling(copy.deepcopy(plain), odd), bundle=False)
    assert beside.document == alone.document
    assert beside.not_measured == alone.not_measured


@pytest.mark.parametrize("odd", [["x"], {"a": 1}, 7, None])
def test_an_odd_exposeid_is_not_looked_up_anywhere_in_the_opt_in(odd):
    built = _with_odd_sibling(contract(), odd)
    assert perturbed.opted_in(built, [EXPOSE])
    assert not perturbed.opted_in(built, [])
    assert perturbed.contract_refusals(built) == []
    perturbed.check_contract(built)
    keys = {EXPOSE: ("club",)}
    sensitive = {EXPOSE: frozenset({"amount"})}
    assert set(perturbed.prepare(built, [EXPOSE], keys, sensitive)) == {EXPOSE}


# -- a contract the schema refuses is unreadable to the opt-in, never a crash ---------------------

_INFINITY = float("inf")


def _postgres_port(port: Any) -> Any:
    def change(built: Dict[str, Any]) -> None:
        built["exposes"][0]["binding"] = {
            "platform": "postgres",
            "format": "postgres_table",
            "location": {"table": "dues", "host": "db.example", "port": port, "database": "gym"},
        }

    return change


def _mixed_binding_keys(built: Dict[str, Any]) -> None:
    built["exposes"][0]["binding"] = {
        "platform": "local",
        "format": "csv",
        "location": {1: "a", "b": 2},
    }


def _strategy_list(built: Dict[str, Any]) -> None:
    built["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "amount", "strategy": ["scale"]}
    ]


def _column_list(built: Dict[str, Any]) -> None:
    built["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": ["amount"], "strategy": "scale"}
    ]


@pytest.mark.parametrize(
    "change",
    [
        _postgres_port(_INFINITY),
        _postgres_port(-_INFINITY),
        _postgres_port(float("nan")),
        _mixed_binding_keys,
        _strategy_list,
        _column_list,
    ],
    ids=["port-inf", "port-minus-inf", "port-nan", "mixed-keys", "strategy-list", "column-list"],
)
def test_a_contract_the_schema_refuses_does_not_crash_validate_or_the_opt_in(change):
    built = contract()
    change(built)
    twin = copy.deepcopy(built["exposes"][0])
    twin["exposeId"] = "dues_two"
    built["exposes"].append(twin)
    found = _validated(built)
    assert any("exposes[0]" in each or "is not" in each for each in found), found
    assert not any("cli_unhandled_exception" in each for each in found)
    try:
        perturbed.check_contract(built)
    except perturbed.PerturbationRefused:
        pass
    perturbed.contract_refusals(built)
    keys = {EXPOSE: ("club",), "dues_two": ("club",)}
    sensitive = {EXPOSE: frozenset({"amount"}), "dues_two": frozenset({"amount"})}
    try:
        perturbed.prepare(built, [EXPOSE, "dues_two"], keys, sensitive)
    except perturbed.PerturbationRefused:
        pass


_ODD_VALUES: List[Any] = [
    None, True, False, 0, -1, 7, 2**70, 1.5, _INFINITY, -_INFINITY, float("nan"), "", "x",
    "decimal(", "(" * 50, [], ["a"], [[1]], {}, {"a": 1}, {1: "a", "b": 2}, "x\udc00y", 10**30,
]  # fmt: skip


def _every_node(node: Any, path: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
    found: List[Tuple[Any, ...]] = []
    if isinstance(node, dict):
        children = list(node.items())
    elif isinstance(node, list):
        children = list(enumerate(node))
    else:
        return found
    for key, child in children:
        found.append((*path, key))
        found.extend(_every_node(child, (*path, key)))
    return found


def _mutated(seed: int) -> Dict[str, Any]:
    """The twins' contract with a few of its members swapped for values of the wrong kind."""
    import random

    rng = random.Random(seed)
    built = _bound(lambda expose: None, {"path": "d.csv"})
    postgres = copy.deepcopy(built["exposes"][1])
    postgres["exposeId"] = "pg"
    postgres["binding"] = {
        "platform": "postgres",
        "format": "postgres_table",
        "location": {"table": "dues", "host": "h", "port": 5432, "database": "d"},
    }
    built["exposes"].append(postgres)
    stored = copy.deepcopy(built["exposes"][1])
    stored["exposeId"] = "stored"
    stored["binding"] = {
        "platform": "aws",
        "format": "parquet",
        "location": {"bucket": "depot", "path": "gym/dues.parquet"},
    }
    built["exposes"].append(stored)
    for _ in range(rng.randint(1, 4)):
        path = rng.choice(_every_node(built))
        holder: Any = built
        for step in path[:-1]:
            holder = holder[step]
        if rng.random() < 0.15 and isinstance(holder, dict):
            holder[rng.choice([1, 2.5])] = copy.deepcopy(rng.choice(_ODD_VALUES))
        else:
            holder[path[-1]] = copy.deepcopy(rng.choice(_ODD_VALUES))
    return built


def test_no_exception_escapes_the_opt_in_for_a_contract_of_the_wrong_shape():
    from fluid_build.policy._common import iter_exposes
    from fluid_build.profiler import holding

    refused = (perturbed.PerturbationRefused, holding.HoldingRefused)
    for seed in range(300):
        built = _mutated(seed)
        try:
            perturbed.opted_in(built, [EXPOSE])
            perturbed.contract_refusals(built)
            try:
                perturbed.check_contract(built)
            except perturbed.PerturbationRefused:
                pass
            for each in iter_exposes(built):
                perturbed._binding_identities(each, None)
            try:
                sensitive = confidentiality.sensitive_columns(built, [EXPOSE])
            except confidentiality.ConfidentialityError:
                sensitive = {}
            try:
                keys = holding.declared_keys(iter_exposes(built), [EXPOSE])
                perturbed.prepare(built, [EXPOSE], keys, sensitive)
            except refused:
                pass
        except Exception as exc:  # noqa: BLE001 - the test is that none escapes
            raise AssertionError(f"seed {seed}: {type(exc).__name__}: {exc}") from exc


# -- a contributor value that cannot be encoded ---------------------------------------------------


def test_a_contributor_that_cannot_be_encoded_falls_back_with_a_reason_and_no_value(tmp_path):
    rows = dues()
    rows[3] = {**rows[3], "club": "pa\udc00ss"}
    result = profile(tmp_path, rows, bundle=False)
    ((what, why),) = [each for each in result.not_measured if "perturbation" in each[0]]
    assert what == "dues.amount cell perturbation" and why == perturbed._UNENCODABLE
    shown = json.dumps(result.document) + repr(result.not_measured)
    assert "pa" + "ss" not in shown and "udc00" not in shown
    assert column(result)["metrics"]["sum"]["status"] != disclosure.FREE
    assert not perturbed_entries(result)


def test_a_group_that_cannot_be_encoded_does_not_stop_the_profile(tmp_path):
    rows = dues()
    rows[3] = {**rows[3], "region": "ha\udc00rbor"}
    profiled = profile(tmp_path, rows, bundle=False)
    assert profiled.document


# -- the type of a sensitive column is read by the parser the contract's expressions use ------------


@pytest.mark.parametrize(
    ("type_name", "named"),
    [
        ("decimal(1,3000000)", "scale above"),
        ("decimal(5,6)", "scale above"),
        ("decimal(39,39)", "scale above"),
        ("decimal(99999999999999999999999,2)", "scale above"),
        ("decimal(abc)", "no scale"),
        ("decimal", "no scale"),
        ("bignumeric", "no scale"),
        ("double", "no scale"),
        ("double precision", "no scale"),
        ("float64", "no scale"),
        ("real", "no scale"),
    ],
)
def test_a_sensitive_number_the_shared_parser_gives_no_scale_is_refused_by_name(type_name, named):
    built = contract(amount_type=type_name)
    ((expose, message),) = perturbed.contract_refusals(built)
    assert expose == EXPOSE and "amount" in message and named in message


@pytest.mark.parametrize(
    ("type_name", "scale"),
    [("decimal(38,38)", 38), ("numeric(1000,38)", 38), ("bigint", 0), ("decimal(0012, 02)", 2)],
)
def test_a_sensitive_number_with_a_stated_scale_up_to_the_most_is_accepted(type_name, scale):
    assert perturbed.contract_refusals(contract(amount_type=type_name)) == []
    assert perturbed.scale_of(type_name) == scale


@pytest.mark.parametrize("type_name", ["string", "boolean", "date", "money", "float16", "json"])
def test_a_sensitive_column_that_is_not_a_number_to_the_parser_is_withheld_not_refused(type_name):
    assert perturbed.contract_refusals(contract(amount_type=type_name)) == []


@pytest.mark.parametrize(
    "text",
    [
        lambda n: "(" * n,
        lambda n: "decimal(" + "(" * n,
        lambda n: "decimal(" + "1" * n + ")",
    ],
    ids=["open-parentheses", "decimal-open-parentheses", "decimal-long-digits"],
)
def test_a_type_written_with_a_very_long_parameter_list_is_read_in_linear_time(text):
    # The cost may grow with the length of the type, not faster. A ratio, not a time, so a busy
    # machine that slows both runs alike does not fail it.
    assert_linear_growth(
        lambda size: contract(amount_type=text(size)),
        perturbed.contract_refusals,
        small=5_000,
        rounds=2,
    )
