# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A request of format 1-5-0 asks a tier, limits and transforms, and the profile answers it.

The records are a gym's dues (``tests/profiler/_gym.py``). A request that names ``tier: coarse``
makes the release coarse, one that names ``transforms`` makes it distorted, ``--tier`` may only
be as strict as the request or stricter, and an ask the limits stop is named under Not measured
with its reason.
"""

from __future__ import annotations

import copy
import json
import stat
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.cli import main
from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler import document, sources
from fluid_build.profiler import request as asked_for
from fluid_build.profiler._stats import Request, RequestFact, load_backend
from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import contract as distorted_contract
from tests.profiler.test_tier_distorted import rows as distorted_rows

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")

URL_1_5_0 = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)
URL_1_4_0 = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-4-0/FluxProfileRequest.json"
)
SECRET = "gym-request-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret
FULL = conf.Release(("full",))
COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)
DISTORTED = conf.Release(("distorted",))

COLUMNS: Dict[str, Any] = {
    "amount": {
        "domain": "number",
        "metrics": ["sum"],
        "statistics": ["marginalHistogram/1"],
    },
    "paid_on": {"domain": "timestamp", "metrics": ["min", "max"]},
    "club": {"domain": "category", "statistics": ["levelHistogram/1"]},
    "region": {"domain": "category", "statistics": ["levelHistogram/1"]},
}


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", SECRET)


@pytest.fixture
def no_reading(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)


def request_document(url: str = URL_1_5_0, **more: Any) -> Dict[str, Any]:
    return {
        "_schemaURL": url,
        "tables": {"dues": {"rowCount": True, "columns": copy.deepcopy(COLUMNS)}},
        **more,
    }


def asked(built: Optional[Dict[str, Any]] = None, **more: Any) -> Request:
    return load_backend().read_request(
        json.dumps(built if built is not None else request_document(**more)), name="dues.yml"
    )


def columns(result, name):
    return result.document["tables"]["dues"]["columns"][name]


def histogram(result, name, definition="marginalHistogram/1"):
    (found,) = [
        each for each in columns(result, name)["statistics"] if each["definition"] == definition
    ]
    return found


# -- the parsed request ------------------------------------------------------------------------


def test_the_request_wrapper_holds_the_tier_limits_and_transforms():
    found = asked(
        tier="coarse",
        coarsening={"maxBins": 4, "shareStep": "0.1"},
        transforms=[{"table": "dues", "column": "amount", "kind": "scale"}],
    )
    assert found.tier == "coarse" and found.names_tier
    assert (found.coarsening.max_bins, found.coarsening.max_levels) == (4, None)
    assert found.coarsening.share_step == "0.1"
    assert [(t.table, t.column, t.kind) for t in found.transforms] == [("dues", "amount", "scale")]


def test_a_request_names_the_tier_even_as_full_and_a_1_4_0_request_names_none():
    explicit = asked(tier="full")
    assert explicit.tier == "full" and explicit.names_tier and explicit.names_confidentiality
    absent = asked(request_document())
    assert absent.tier == "full" and not absent.names_tier and not absent.names_confidentiality
    old = asked(request_document(URL_1_4_0))
    assert not old.names_confidentiality


# -- the release a request and --tier make together ----------------------------------------------


def test_no_request_key_and_no_flag_leave_no_release():
    assert conf.effective_release(None, asked(request_document())) is None
    assert conf.effective_release(None, None) is None
    assert conf.effective_release(FULL, asked(request_document())) == FULL


def test_a_request_coarse_tier_makes_the_release_coarse_with_the_default_limits():
    release = conf.effective_release(None, asked(tier="coarse"))
    assert release == conf.Release(("coarse",), conf.DEFAULT_COARSENING)


def test_a_request_limit_tightens_the_default_and_a_looser_one_is_ignored():
    tight = conf.effective_release(
        None, asked(tier="coarse", coarsening={"maxBins": 3, "maxLevels": 4, "shareStep": "0.1"})
    )
    assert tight.coarsening == conf.Coarsening(3, 4, "0.1")
    loose = conf.effective_release(
        None, asked(tier="coarse", coarsening={"maxBins": 8, "maxLevels": 20, "shareStep": "0.01"})
    )
    assert loose.coarsening == conf.DEFAULT_COARSENING
    mixed = conf.effective_release(None, asked(tier="coarse", coarsening={"maxLevels": 6}))
    assert mixed.coarsening == conf.Coarsening(5, 6, "0.05")


def test_transforms_make_the_release_distorted_and_both_make_it_both():
    transform = [{"table": "dues", "column": "amount", "kind": "scale"}]
    assert conf.effective_release(None, asked(transforms=transform)).tiers == ("distorted",)
    both = conf.effective_release(None, asked(tier="coarse", transforms=transform))
    assert both.tiers == ("coarse", "distorted")
    assert both.coarsening == conf.DEFAULT_COARSENING


def test_a_flag_as_strict_as_the_request_or_stricter_is_kept_with_the_stricter_limits():
    coarse_request = asked(tier="coarse", coarsening={"maxBins": 3})
    assert conf.effective_release(COARSE, coarse_request).coarsening == conf.Coarsening(
        3, 10, "0.05"
    )
    transform = [{"table": "dues", "column": "amount", "kind": "scale"}]
    both = conf.effective_release(
        conf.Release(("coarse", "distorted"), conf.DEFAULT_COARSENING), asked(transforms=transform)
    )
    assert both.tiers == ("coarse", "distorted")


@pytest.mark.parametrize(
    "flag, doc",
    [
        (FULL, {"tier": "coarse"}),
        (DISTORTED, {"tier": "coarse"}),
        (COARSE, {"transforms": [{"table": "dues", "column": "amount", "kind": "scale"}]}),
        (FULL, {"transforms": [{"table": "dues", "column": "amount", "kind": "scale"}]}),
    ],
)
def test_a_flag_weaker_than_the_request_is_refused(flag, doc):
    with pytest.raises(conf.ConfidentialityError) as refused:
        conf.effective_release(flag, asked(**doc))
    assert refused.value.event == "profile_tier_weaker_than_request"
    assert "weaker than the request" in str(refused.value)


def test_a_flag_weaker_than_the_request_is_refused_before_any_record_is_read(tmp_path, no_reading):
    with pytest.raises(ProfileError) as refused:
        _gym.profile(
            _gym.contract(), _gym.write(tmp_path), release=FULL, request=asked(tier="coarse")
        )
    assert refused.value.event == "profile_tier_weaker_than_request"
    assert "--tier full" in str(refused.value)


# -- a coarse request ----------------------------------------------------------------------------


def test_a_coarse_request_gets_a_coarse_profile_with_the_default_limits(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), request=asked(tier="coarse"))
    block = result.document["confidentiality"]
    assert block["tier"] == ["coarse"]
    assert block["coarsening"] == {"maxBins": 5, "maxLevels": 10, "shareStep": "0.05"}
    assert result.document["_schemaURL"] == document.SCHEMA_URL_1_7_0
    assert len(histogram(result, "amount")["bins"]) - 1 <= 5
    levels = histogram(result, "club", "levelHistogram/1")["levels"]
    assert len(levels) == 11 and levels[-1] == "other"
    # what the request lists is what the profile holds, and nothing else
    assert set(columns(result, "amount")["metrics"]) == {"sum"}


def test_a_request_tighter_than_the_defaults_holds_the_profile_to_its_limits(tmp_path):
    built = asked(tier="coarse", coarsening={"maxBins": 3, "maxLevels": 4, "shareStep": "0.1"})
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), request=built)
    block = result.document["confidentiality"]
    assert block["coarsening"] == {"maxBins": 3, "maxLevels": 4, "shareStep": "0.1"}
    assert len(histogram(result, "amount")["bins"]) - 1 <= 3
    levels = histogram(result, "club", "levelHistogram/1")["levels"]
    assert len(levels) == 5 and levels[-1] == "other"
    (group,) = histogram(result, "amount")["groups"]
    assert group["k"] == 1200
    assert all(count % 120 == 0 for count in group["binCounts"])
    conf.check_coarse(
        result.document, {"dues": frozenset({"amount", "club"})}, conf.Coarsening(3, 4, "0.1")
    )


def test_a_request_looser_than_the_defaults_is_ignored_in_favour_of_the_defaults(tmp_path):
    built = asked(tier="coarse", coarsening={"maxBins": 20, "maxLevels": 50, "shareStep": "0.01"})
    loose = _gym.profile(_gym.contract(), _gym.write(tmp_path), request=built)
    plain = _gym.profile(_gym.contract(), _gym.write(tmp_path), request=asked(tier="coarse"))
    assert loose.document["confidentiality"]["coarsening"] == {
        "maxBins": 5,
        "maxLevels": 10,
        "shareStep": "0.05",
    }
    assert loose.canonical == plain.canonical


def test_a_listed_histogram_with_more_bins_than_allowed_is_merged_not_left_out(tmp_path):
    result = _gym.profile(
        _gym.contract(),
        _gym.write(tmp_path),
        request=asked(tier="coarse", coarsening={"maxBins": 2}),
    )
    assert len(histogram(result, "amount")["bins"]) - 1 <= 2
    assert "marginalHistogram/1 of dues.amount" not in dict(result.not_measured)


def test_the_flag_coarse_beside_a_request_with_tighter_limits_takes_the_request_s(tmp_path):
    result = _gym.profile(
        _gym.contract(),
        _gym.write(tmp_path),
        release=COARSE,
        request=asked(tier="coarse", coarsening={"maxBins": 3}),
    )
    assert result.document["confidentiality"]["coarsening"]["maxBins"] == 3
    assert len(histogram(result, "amount")["bins"]) - 1 <= 3


# -- a request that names the tier, and one that names nothing ---------------------------------


def test_a_request_naming_tier_full_writes_the_block_with_the_tier_full(tmp_path):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), request=asked(tier="full"))
    block = result.document["confidentiality"]
    assert block["tier"] == ["full"] and "coarsening" not in block and "transforms" not in block
    assert block["tables"] == {
        "dues": {"columns": {"amount": "confidential", "club": "confidential"}}
    }
    assert result.document["_schemaURL"] == document.SCHEMA_URL_1_7_0


def test_a_1_4_0_request_writes_no_block_and_its_bytes_are_the_ones_of_a_request_without_the_keys(
    tmp_path,
):
    source = _gym.write(tmp_path)
    old = _gym.profile(_gym.contract(), source, request=asked(request_document(URL_1_4_0)))
    bare = _gym.profile(_gym.contract(), source, request=asked(request_document()))
    assert "confidentiality" not in old.document
    assert old.document["_schemaURL"] != document.SCHEMA_URL_1_7_0
    assert old.canonical == bare.canonical


# -- transforms ----------------------------------------------------------------------------------

TRANSFORMS = [
    {"table": "dues", "column": "amount", "kind": "scale"},
    {"table": "dues", "column": "paid_on", "kind": "shift"},
]


def test_request_transforms_make_a_distorted_profile_that_states_every_rule_of_the_contract(
    tmp_path,
):
    result = _gym.profile(
        distorted_contract(),
        _gym.write(tmp_path, distorted_rows()),
        request=asked(transforms=TRANSFORMS),
    )
    block = result.document["confidentiality"]
    assert block["tier"] == ["distorted"]
    stated = {(each["column"], each["kind"]) for each in block["transforms"]}
    # the request names two; the profile states each of them and the contract's third as well
    assert {("amount", "scale"), ("paid_on", "shift")} <= stated
    assert stated == {("amount", "scale"), ("paid_on", "shift"), ("club", "permute")}
    assert result.distances is not None


def test_a_transform_with_no_covering_rule_is_refused_before_reading_naming_the_column(
    tmp_path, no_reading
):
    built = distorted_contract(rules=("amount",))
    with pytest.raises(ProfileError) as refused:
        _gym.profile(
            built, _gym.write(tmp_path, distorted_rows()), request=asked(transforms=TRANSFORMS)
        )
    assert refused.value.event == "profile_request_transform_not_covered"
    assert "'paid_on'" in str(refused.value) and "'dues'" in str(refused.value)
    assert "'amount'" not in str(refused.value)


def test_a_transform_over_a_contract_with_no_rule_is_refused_before_reading(tmp_path, no_reading):
    built = _gym.contract(amount="confidential")
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path), request=asked(transforms=TRANSFORMS[:1]))
    assert refused.value.event == "profile_request_transform_not_covered"


def test_a_transform_of_a_column_the_privacy_block_withholds_is_refused_before_reading(
    tmp_path, no_reading
):
    built = distorted_contract()
    built["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [{"expose": "dues", "column": "amount"}],
    }
    with pytest.raises(ProfileError) as refused:
        _gym.profile(
            built, _gym.write(tmp_path, distorted_rows()), request=asked(transforms=TRANSFORMS)
        )
    assert refused.value.event == "profile_request_transform_withheld"
    assert "'amount'" in str(refused.value)


def test_a_distorted_request_profile_of_json_lines_equals_the_one_of_parquet(tmp_path):
    import duckdb

    data = distorted_rows()
    lines = _gym.write(tmp_path, data)
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE dues (amount DECIMAL(10,2), paid_on DATE, club VARCHAR, region VARCHAR)"
    )
    con.executemany(
        "INSERT INTO dues VALUES (?, ?, ?, ?)",
        [(each["amount"], each["paid_on"], each["club"], each["region"]) for each in data],
    )
    parquet = tmp_path / "dues.parquet"
    con.execute(f"COPY dues TO '{parquet}' (FORMAT PARQUET)")
    con.close()
    built = asked(transforms=TRANSFORMS)
    from_lines = _gym.profile(distorted_contract(), lines, request=built)
    from_parquet = _gym.profile(distorted_contract(), str(parquet), request=built)
    assert from_lines.canonical == from_parquet.canonical


def test_a_coarse_and_distorted_request_holds_the_limits_over_the_distorted_values(tmp_path):
    result = _gym.profile(
        distorted_contract(),
        _gym.write(tmp_path, distorted_rows()),
        request=asked(tier="coarse", transforms=TRANSFORMS),
    )
    block = result.document["confidentiality"]
    assert block["tier"] == ["coarse", "distorted"]
    assert len(histogram(result, "amount")["bins"]) - 1 <= 5


# -- what the limits stop is named ---------------------------------------------------------------


def _wide_request(**more):
    built = request_document(tier="coarse", **more)
    built["tables"]["dues"]["columns"]["amount"] = {
        "domain": "number",
        "metrics": ["sum", "quantiles", "distinctCount"],
        "statistics": ["marginalHistogram/1", "quantile/1"],
    }
    built["tables"]["dues"]["columns"]["club"] = {
        "domain": "category",
        "metrics": ["distinctCount"],
        "statistics": ["levelHistogram/1"],
    }
    built["tables"]["dues"]["rankCorrelations"] = [
        {"definition": "kendallTau/1", "columns": ["amount", "paid_on"]}
    ]
    built["tables"]["dues"]["cliqueColumns"] = ["club", "region", "amount"]
    built["tables"]["dues"]["calendar"] = ["paid_on"]
    return built


def _sensitive_dates():
    return _gym.contract(paid_on="confidential")


def test_each_ask_the_limits_stop_is_named_with_its_reason(tmp_path):
    result = _gym.profile(_sensitive_dates(), _gym.write(tmp_path), request=asked(_wide_request()))
    named = dict(result.not_measured)
    for what in (
        "quantiles of dues.amount",
        "distinctCount of dues.amount",
        "quantile/1 of dues.amount",
        "distinctCount of dues.club",
    ):
        assert named[what] == asked_for.COARSE_UNBINNED, what
    joint = "a coarse profile states no statistic over two sensitive columns"
    assert named["kendallTau/1 of dues.amount and paid_on"] == joint
    assert named["club grouped by amount of dues"] == joint
    assert named["calendar of dues.paid_on"].startswith("a sensitive column of a coarse profile")
    table = result.document["tables"]["dues"]
    assert "columnPairs" not in table and "calendar" not in table
    assert set(columns(result, "amount")["metrics"]) == {"sum"}
    # the one pair with a single sensitive column is still formed
    assert any(each.get("groupBy") == "region" for each in columns(result, "club")["statistics"])
    conf.check_coarse(
        result.document,
        {"dues": frozenset({"amount", "club", "paid_on"})},
        conf.DEFAULT_COARSENING,
    )


def test_a_fact_over_a_sensitive_column_is_named_and_one_over_none_is_measured(tmp_path):
    base = asked(request_document(tier="coarse"))
    facts = (
        RequestFact("dues.amount_positive", "dues", "amount_positive"),
        RequestFact("dues.region_named", "dues", "region_named"),
    )
    built = _gym.contract()
    built["exposes"][0]["contract"]["invariants"] = [
        {"id": "amount_positive", "check": "amount >= 0"},
        {"id": "region_named", "check": "region IS NOT NULL"},
    ]
    result = _gym.profile(
        built, _gym.write(tmp_path), request=Request(**{**base.__dict__, "facts": facts})
    )
    named = dict(result.not_measured)
    assert asked_for.COARSE_FACT in named["fact dues.amount_positive"]
    assert "fact dues.region_named" not in named
    assert [each["name"] for each in result.document["invariants"]] == ["dues.region_named"]


def test_a_history_ask_of_a_table_with_a_sensitive_column_is_named_and_dropped():
    from fluid_build.profiler._stats import RequestHistory

    base = asked(request_document(tier="coarse"))
    (table,) = base.tables
    with_history = Request(
        **{
            **base.__dict__,
            "tables": (table.__class__(**{**table.__dict__, "history": RequestHistory()}),),
        }
    )
    changed, notes = asked_for.coarse_request(with_history, {"dues": frozenset({"amount"})})
    assert notes == [("history of dues", asked_for.COARSE_HISTORY)]
    assert changed.tables[0].history is None
    unchanged, none = asked_for.coarse_request(with_history, {"dues": frozenset()})
    assert none == [] and unchanged.tables[0].history is not None


# -- --strict ------------------------------------------------------------------------------------


def test_strict_refuses_the_asks_the_limits_stop_before_any_record_is_read(tmp_path, no_reading):
    with pytest.raises(ProfileError) as refused:
        _gym.profile(
            _sensitive_dates(),
            _gym.write(tmp_path),
            request=asked(_wide_request()),
            strict=True,
        )
    assert refused.value.event == "profile_request_not_formed"
    named = "; ".join(str(value) for value in refused.value.context.values())
    assert "quantiles of dues.amount" in named
    assert "kendallTau/1 of dues.amount and paid_on" in named
    assert "calendar of dues.paid_on" in named


def test_every_ask_a_run_names_for_a_reason_the_records_do_not_decide_is_one_strict_refuses(
    tmp_path,
):
    source = _gym.write(tmp_path)
    request = asked(_wide_request())
    ran = _gym.profile(_sensitive_dates(), source, request=request)
    expected = {
        what for what, reason in ran.not_measured if not asked_for.decided_by_records(reason)
    }
    with pytest.raises(ProfileError) as refused:
        _gym.profile(_sensitive_dates(), source, request=request, strict=True)
    named = "; ".join(str(value) for value in refused.value.context.values())
    for what in expected:
        assert what in named, what


def test_strict_runs_a_coarse_request_that_asks_nothing_the_limits_stop(tmp_path):
    result = _gym.profile(
        _gym.contract(), _gym.write(tmp_path), request=asked(tier="coarse"), strict=True
    )
    assert result.document["confidentiality"]["tier"] == ["coarse"]


# -- the private release -------------------------------------------------------------------------


def test_a_private_release_refuses_a_request_that_names_a_tier():
    with pytest.raises(ProfileError) as refused:
        asked_for.refuse_confidentiality_asks(asked(tier="full"))
    assert refused.value.event == "profile_request_tier_with_release"
    asked_for.refuse_confidentiality_asks(asked(request_document()))


# -- the command ---------------------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    import yaml

    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(distorted_contract()), encoding="utf-8"
    )
    _gym.write(tmp_path, distorted_rows())
    return tmp_path


def _run(request_file, *args):
    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--request",
            request_file,
            "--source",
            "dues.ndjson",
            *args,
        ]
    )


def _write_request(workspace, **more):
    (workspace / "r.yml").write_text(json.dumps(request_document(**more)), encoding="utf-8")
    return "r.yml"


def test_the_command_answers_a_coarse_request(workspace):
    assert _run(_write_request(workspace, tier="coarse"), "--out", "p.json") == 0
    written = json.loads((workspace / "p.json").read_text())
    assert written["confidentiality"]["tier"] == ["coarse"]


def test_the_command_refuses_a_flag_weaker_than_the_request_before_reading(workspace, capsys):
    (workspace / "dues.ndjson").unlink()
    request = _write_request(workspace, tier="coarse")
    assert _run(request, "--tier", "full", "--out", "p.json") == 1
    text = " ".join(capsys.readouterr().out.split())
    assert "profile_tier_weaker_than_request" in text
    assert not (workspace / "p.json").exists()


def test_the_command_writes_the_review_file_of_a_distorted_request(workspace):
    request = _write_request(workspace, transforms=TRANSFORMS)
    assert _run(request, "--out", "p.json") == 0
    written = json.loads((workspace / "p.json").read_text())
    assert written["confidentiality"]["tier"] == ["distorted"]
    review = workspace / "p.inside-review.json"
    assert review.is_file() and stat.S_IMODE(review.stat().st_mode) == 0o600


def test_a_review_out_beside_a_request_that_asks_no_transform_is_refused(workspace, capsys):
    request = _write_request(workspace, tier="coarse")
    assert _run(request, "--out", "p.json", "--review-out", "r.json") == 1
    assert "profile_review_needs_distorted" in " ".join(capsys.readouterr().out.split())
