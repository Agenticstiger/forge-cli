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
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.profiler import _stats, sources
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
        "amount": {"range": {"min": "0", "max": "1000"}, "null": "exclude"},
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


def dues(*, extra: Sequence[Tuple[str, str, str]] = ()) -> List[Dict[str, Any]]:
    """Harbor and hill: one club pays almost all of it. Lake: two clubs. The rest: a dozen each."""
    rows: List[Dict[str, Any]] = []

    def add(region: str, club: str, amount: str) -> None:
        term = "spring" if len(rows) % 2 == 0 else "summer"
        rows.append({"amount": amount, "region": region, "club": club, "term": term})

    for n in range(45):
        add("harbor", "atlas", "50.00")
    for n in range(11):
        add("harbor", f"harbor{n:02d}", _money(n))
    for n in range(30):
        add("hill", "atlas", "50.00")
    for n in range(11):
        add("hill", f"hill{n:02d}", _money(n))
    for n in range(18):
        add("lake", "birch", "50.00")
    for n in range(16):
        add("lake", "cedar", "50.00")
    for n in range(12):
        add("lake", f"lake{n:02d}", _money(n))
    for region in ("meadow", "orchard", "park", "quay", "ridge"):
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
