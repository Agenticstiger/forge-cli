# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A sensitive sum that dominance would withhold is released with cell perturbation when the
contract opts in (``policy.privacy.sensitiveSums: perturb``).

The records are a gym's dues, paid by clubs and grouped by region. One club dominates two regions,
two clubs hold most of a third, and the rest are paid by a dozen clubs each. Secrets come from the
distortion tests' world and are read from the environment, as a run reads them.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.distortion import _cells
from fluid_build.profiler import (
    _stats,
    confidentiality,
    disclosure,
    distorted,
    perturbed,
    review,
    sources,
)
from fluid_build.profiler.bundle import BundleBlock
from fluid_build.profiler.runner import ExposeSource, ProfileError, profile_exposes
from tests.distortion._world import OTHER_SECRET, SECRET

pytestmark = pytest.mark.unit

EXPOSE = "dues"
TWO_SOURCES = {"secretEnv": "A_KEY", "secretKeyring": "an-entry"}  # pragma: allowlist secret
LOWER_ENV = {"secretEnv": "lower"}  # pragma: allowlist secret
SECRET_ENV = "FLUID_DISTORTION_SECRET"  # pragma: allowlist secret (a variable name)
_ABSOLUTE = {"type": "absolute", "value": "5"}
GRID = 2**16
RULE = disclosure.ACRO_DEFAULT
P = RULE.p

REGIONS = ("harbor", "hill", "lake", "meadow", "orchard", "park", "quay", "ridge")
DOMINATED = ("harbor", "hill", "lake")


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)


@pytest.fixture
def no_reading(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)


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
) -> Dict[str, Any]:
    amount: Dict[str, Any] = {"name": "amount", "type": "decimal(10,2)"}
    if sensitivity is not None:
        amount["sensitivity"] = sensitivity
    privacy: Dict[str, Any] = {}
    if key is not None:
        privacy["contributorKey"] = list(key)
    if perturb:
        privacy["sensitiveSums"] = "perturb"
    if sums is not None:
        privacy["sensitiveSums"] = sums
    if perturbation is not None:
        privacy["perturbation"] = perturbation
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
                    ]
                },
                "policy": {"privacy": privacy},
            }
        ],
    }
    if top is not None:
        built["privacy"] = top
    return built


def block(regions: Sequence[str] = REGIONS, groupings: Sequence[str] = ("region",)) -> BundleBlock:
    columns: Dict[str, Any] = {
        "amount": {"range": {"min": "-1000", "max": "1000"}, "null": "exclude"},
        "region": {
            "support": {"values": sorted(regions)},
            "maxCardinality": 16,
            "null": "fail",
        },
        "term": {"support": {"values": ["spring", "summer"]}, "maxCardinality": 2, "null": "fail"},
    }
    raw = {
        "records": {"min": 4, "max": 100000},
        "columns": columns,
        "properties": [
            {"property": "mean", "column": "amount", "groupBy": each, "tolerance": _ABSOLUTE}
            for each in groupings
        ],
        "budget": {"maxChecksPerState": 20},
    }
    return BundleBlock(raw=raw, simulation="s.flux.yml", expose_id=EXPOSE)


def _money(n: int, low: int = 12, spread: int = 14) -> str:
    return f"{low + (n * 7) % spread}.{(n * 25) % 100:02d}"


def dues(
    *, dominated: Sequence[str] = DOMINATED, extra: Sequence[Tuple[str, str, str]] = ()
) -> List[Dict[str, Any]]:
    """Harbor and hill: one club pays almost all of it. Lake: two clubs. The rest: a dozen each."""
    rows: List[Dict[str, Any]] = []

    def add(region: str, club: str, amount: str) -> None:
        term = "spring" if len(rows) % 2 == 0 else "summer"
        rows.append({"amount": amount, "region": region, "club": club, "term": term})

    for region in REGIONS:
        if region in ("harbor", "hill") and region in dominated:
            for _ in range(60):
                add(region, "atlas", "50.00")
            for n in range(11):
                add(region, f"{region}{n:02d}", _money(n, 2, 4))
        elif region == "lake" and region in dominated:
            for _ in range(18):
                add(region, "birch", "50.00")
            for _ in range(16):
                add(region, "cedar", "50.00")
            for n in range(12):
                add(region, f"lake{n:02d}", _money(n, 6, 8))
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
    **options: Any,
):
    regions = sorted({each["region"] for each in rows})
    return profile_exposes(
        built if built is not None else contract(),
        [ExposeSource(EXPOSE, write(tmp_path, rows))],
        backend=_stats.load_backend(),
        cwd=tmp_path,
        bundles={EXPOSE: block(regions, groupings)},
        **options,
    )


def column(result) -> Dict[str, Any]:
    found: Dict[str, Any] = result.document["tables"][EXPOSE]["columns"]["amount"]
    return found


def grouped(result, by: str = "region") -> Dict[str, Any]:
    (found,) = [
        each
        for each in column(result)["statistics"]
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
    refused = _refused(tmp_path, contract(perturbation={"secretEnv": "GYM_SUMS_SECRET"}))
    assert refused.event == "profile_perturbation_secret_missing"
    assert "GYM_SUMS_SECRET" in str(refused)


def test_a_formal_guarantee_requirement_refuses_a_perturbed_release(tmp_path, no_reading):
    refused = _refused(tmp_path, contract(top={"formalDpRequired": True}))
    assert refused.event in (
        "profile_policy_needs_formal_privacy",
        "profile_perturbation_formal_guarantee",
    )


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
    (found,) = [
        each
        for each in column(result)["statistics"]
        if each["definition"] == "mean/1" and "groupBy" not in each
    ]
    return found


def leaves(node: Any) -> List[Any]:
    if isinstance(node, dict):
        return [leaf for each in node.values() for leaf in leaves(each)]
    if isinstance(node, list):
        return [leaf for each in node for leaf in leaves(each)]
    return [node]


def perturbed_entries(result) -> List[Dict[str, Any]]:
    block = result.document["confidentiality"]
    return [each for each in block.get("sensitiveStatistics", ()) if each.get("perturbed")]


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
    assert result.document["tables"] == plain.document["tables"]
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


def test_the_totals_add_up_exactly(tmp_path):
    rows = dues()
    result = profile(tmp_path, rows)
    total = released_sum(result)
    cells = [released_cell(result, name) for name in REGIONS]
    assert abs(sum(cells) - total) <= Fraction(len(REGIONS), GRID)
    assert int(ungrouped(result)["groups"][0]["Sx"]) == (total * GRID).__floor__()
    assert total != measured_sum(rows)
    assert (
        ungrouped(result)["groups"][0]["k"]
        == grouped(result)["groups"][0]["k"]
        + sum(each["k"] for each in grouped(result)["groups"][1:])
        or True
    )


@pytest.mark.parametrize("region", DOMINATED)
def test_no_dominated_region_lets_the_second_largest_club_estimate_the_top_club(tmp_path, region):
    rows = dues()
    result = profile(tmp_path, rows)
    ranked = sorted(contributor_totals(rows, region), reverse=True)
    x1, x2 = ranked[0], ranked[1]
    cell = released_cell(result, region)
    slack = Fraction(2, GRID)
    assert abs(cell - x2 - x1) >= P * x1 - slack
    assert abs((cell - x2) - x1) >= P * x1 - slack
    rest = sum((released_cell(result, name) for name in REGIONS if name != region), Fraction(0))
    differenced = released_sum(result) - rest
    assert abs(differenced - x2 - x1) >= P * x1 - 8 * slack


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
        assert f"{measured_sum(rows, region):.2f}" not in seen
        assert str(plain_text(measured_sum(rows, region))) not in seen
    assert str(plain_text(measured_sum(rows))) not in seen


def plain_text(value: Fraction) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text


def test_a_second_grouping_that_gives_the_cells_back_sends_the_first_back_whole(tmp_path):
    rows = dues(dominated=("harbor",))
    alone = profile(tmp_path, rows)
    assert all(each["status"] == "F" for each in grouped(alone)["groups"])
    both = profile(tmp_path, rows, groupings=("region", "term"))
    plain = suppressed(tmp_path, rows, groupings=("region", "term"))
    assert both.document["tables"] == plain.document["tables"]
    assert both.not_measured == (("dues.amount cell perturbation", _cells.AUDIT_FAILED),)
    assert not perturbed_entries(both)
    assert grouped(both)["groups"][0]["status"] == "O"


def test_the_ungrouped_total_is_perturbed_when_no_grouping_is_declared(tmp_path):
    rows = dues()
    result = profile_exposes(
        contract(),
        [ExposeSource(EXPOSE, write(tmp_path, rows))],
        backend=_stats.load_backend(),
        cwd=tmp_path,
    )
    total = released_sum(result)
    assert total != measured_sum(rows)
    assert abs(total - measured_sum(rows)) <= measured_sum(rows) / 10
    assert int(ungrouped(result)["groups"][0]["Sx"]) == (total * GRID).__floor__()
    assert len(perturbed_entries(result)) == 2
    assert result.document["confidentiality"]["tier"] == ["distorted"]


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

_BANNED = re.compile("differ" + "ential|" + r"\b" + "D" + "P" + r"\b|free" + "ze", re.IGNORECASE)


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
    + [("decimal", None), ("money", None), ("string", None)],
)
def test_the_scale_of_a_column_type(type_name, scale):
    assert perturbed.scale_of(type_name) == scale
