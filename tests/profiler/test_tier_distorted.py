# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --tier distorted``: records moved by the contract's masking rules, then measured.

The records are a gym's dues (``tests/profiler/_gym.py``): ``amount`` is scaled, ``paid_on``
shifted and ``club`` permuted, and the profile is read back by the flux-stats registry, which
checks the confidentiality block it holds.
"""

from __future__ import annotations

import contextlib
import json
import logging
import stat
import tarfile
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import main
from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler import distorted, document, sources
from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym

pytestmark = pytest.mark.unit

SECRET = "gym-profile-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret
OTHER_SECRET = "gym-other-secret-fedcba9876543210-fedcba98765"  # pragma: allowlist secret
SECRET_ENV = "FLUID_DISTORTION_SECRET"  # pragma: allowlist secret
DISTORTED = conf.Release(("distorted",))
BOTH = conf.Release(("coarse", "distorted"), conf.DEFAULT_COARSENING)


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)


def contract(
    *,
    rules=("amount", "paid_on", "club"),
    paid_on="confidential",
    total=False,
    total_sensitivity="confidential",
    total_expr="ROUND(amount * months, 2)",
    total_when=None,
    contributor=False,
    family=None,
) -> Dict[str, Any]:
    built = _gym.contract(amount="confidential", club="confidential", paid_on=paid_on)
    expose = built["exposes"][0]
    # a scaled amount stays inside the range its contract declares
    expose["contract"]["schema"][0]["validationRules"][0]["constraint"] = ">= 0 and <= 5000"
    masking: List[Dict[str, Any]] = []
    for column, strategy in (("amount", "scale"), ("paid_on", "shift"), ("club", "permute")):
        if column in rules:
            rule: Dict[str, Any] = {"column": column, "strategy": strategy}
            if family is not None and column == "amount":
                rule["params"] = {"family": family}
            masking.append(rule)
    privacy: Dict[str, Any] = {"masking": masking}
    if contributor:
        privacy["contributorKey"] = ["club"]
    expose.setdefault("policy", {})["privacy"] = privacy
    if total:
        expose["contract"]["schema"].append(
            {"name": "months", "type": "int", "sensitivity": "confidential"}
        )
        column = {"name": "total", "type": "decimal(12,2)"}
        if total_sensitivity:
            column["sensitivity"] = total_sensitivity
        expose["contract"]["schema"].append(column)
        expose["contract"]["invariants"] = [
            {"id": "total_from_amount", "derive": "total", "expr": total_expr}
        ]
        if total_when is not None:
            expose["contract"]["schema"].append({"name": "status", "type": "string"})
            expose["contract"]["invariants"][0]["when"] = total_when
    return built


def rows(
    count: int = 1200, *, total: bool = False, skew: bool = True, status: bool = False
) -> List[Dict[str, Any]]:
    found = _gym.rows(count, skew=skew)
    for n, each in enumerate(found):
        if status:
            each["status"] = "open" if n % 40 == 0 else "paid"
        each["amount"] = f"{(n * 37) % 4000 + 1}.{n % 100:02d}"
        if total:
            months = 1 + n % 3
            each["months"] = months
            each["total"] = f"{round(float(each['amount']) * months, 2):.2f}"
    return found


def resolve(node, at):
    for step in at.split("/")[1:]:
        step = step.replace("~1", "/").replace("~0", "~")
        node = node[int(step)] if isinstance(node, list) else node[step]
    return node


# -- refused before any record is read -----------------------------------------------------------


def test_a_contract_without_a_distorting_rule_is_refused_before_reading(tmp_path, no_reading):
    built = _gym.contract(amount="confidential")
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path), release=DISTORTED)
    assert refused.value.event == "profile_distorted_no_rule"


def test_a_missing_secret_is_refused_before_reading_and_the_message_names_no_value(
    tmp_path, no_reading, monkeypatch
):
    monkeypatch.delenv(SECRET_ENV)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(contract(), _gym.write(tmp_path), release=DISTORTED)
    assert refused.value.event == "profile_distorted_secret_missing"
    assert SECRET_ENV in str(refused.value)


def test_a_short_secret_is_refused_before_reading(tmp_path, no_reading, monkeypatch):
    monkeypatch.setenv(SECRET_ENV, "short")
    with pytest.raises(ProfileError) as refused:
        _gym.profile(contract(), _gym.write(tmp_path), release=DISTORTED)
    assert refused.value.event == "profile_distorted_secret_missing"
    assert "short" not in str(refused.value).replace("shorter", "")


def test_a_family_member_that_is_not_sensitive_is_refused_naming_the_column(tmp_path, no_reading):
    built = contract(total=True, total_sensitivity=None)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=DISTORTED)
    assert refused.value.event == "profile_distorted_member_not_sensitive"
    assert "dues.total" in str(refused.value)


def test_a_family_member_that_is_sensitive_through_its_table_is_accepted(tmp_path):
    built = contract(total=True, total_sensitivity=None)
    built["exposes"][0]["policy"]["classification"] = "Confidential"
    result = _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=DISTORTED)
    assert result.document["confidentiality"]["classification"] == "confidential"


def test_a_family_named_in_a_rule_that_is_not_an_id_is_refused_before_reading(tmp_path, no_reading):
    built = contract(rules=("amount",), family="has space")
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path), release=DISTORTED)
    assert refused.value.event.startswith("profile_distorted_")


@pytest.mark.parametrize("label", ["9lives", "has space", "a" * 65, "caf\u00e9", ""])
def test_a_family_label_that_is_not_an_id_is_refused(label):
    from types import SimpleNamespace

    family = SimpleNamespace(key="k", label=label, members=frozenset())
    target = SimpleNamespace(expose="dues", column="amount", family=family)
    with pytest.raises(distorted.DistortedRefused) as refused:
        distorted._check_families(contract(), [target])
    assert refused.value.event == "profile_distorted_family_label"
    assert refused.value.before_reading


@pytest.mark.parametrize("label", ["dues.amount", "a", "A1_b-c.d", "a" * 64])
def test_a_family_label_that_is_an_id_is_accepted(label):
    from types import SimpleNamespace

    family = SimpleNamespace(key="k", label=label, members=frozenset())
    target = SimpleNamespace(expose="dues", column="amount", family=family)
    distorted._check_families(contract(), [target])


def test_a_rule_the_plan_refuses_is_refused_before_reading(tmp_path, no_reading):
    built = contract(rules=("amount",))
    masking = built["exposes"][0]["policy"]["privacy"]["masking"]
    masking[0]["params"] = {"secretEnv": "lower_case"}  # pragma: allowlist secret
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path), release=DISTORTED)
    assert refused.value.event == "profile_distorted_rule_refused"


@pytest.mark.parametrize("release", [DISTORTED, BOTH])
def test_a_bundle_beside_a_distorted_tier_is_refused_before_reading(tmp_path, no_reading, release):
    from fluid_build.profiler._stats import load_backend
    from fluid_build.profiler.runner import ExposeSource, profile_exposes

    with pytest.raises(ProfileError) as refused:
        profile_exposes(
            contract(),
            [ExposeSource("dues", _gym.write(tmp_path))],
            backend=load_backend(),
            release=release,
            bundles={"dues": object()},
        )
    assert refused.value.event.endswith("bundle_not_in_build")


# -- the profile of the moved records -------------------------------------------------------------


def test_a_distorted_profile_holds_the_block_the_spec_gives(tmp_path):
    result = _gym.profile(contract(), _gym.write(tmp_path, rows()), release=DISTORTED)
    assert result.document["_schemaURL"] == document.SCHEMA_URL_1_7_0
    block = result.document["confidentiality"]
    assert block["tier"] == ["distorted"]
    assert "coarsening" not in block
    assert block["transforms"] == [
        {"table": "dues", "column": "amount", "kind": "scale", "family": "dues.amount"},
        {"table": "dues", "column": "club", "kind": "permute", "family": "dues.club"},
        {"table": "dues", "column": "paid_on", "kind": "shift", "family": "dues.paid_on"},
    ]
    assert all(set(each) == {"table", "column", "kind", "family"} for each in block["transforms"])
    for each in block["transforms"]:
        assert each["column"] in result.document["tables"]["dues"]["columns"]
        assert block["tables"]["dues"]["columns"][each["column"]] == "confidential"
    assert list(block)[:4] == ["classification", "tier", "tables", "transforms"]


def test_a_transforms_family_id_does_not_depend_on_the_secret(tmp_path, monkeypatch):
    source = _gym.write(tmp_path, rows())
    found = []
    for secret_value in (SECRET, OTHER_SECRET):
        monkeypatch.setenv(SECRET_ENV, secret_value)
        found.append(_gym.profile(contract(family="dues_size"), source, release=DISTORTED))
    ids = [
        [(each["column"], each["family"]) for each in one.document["confidentiality"]["transforms"]]
        for one in found
    ]
    assert ids[0] == ids[1]
    assert ("amount", "dues_size") in ids[0]
    # control: the secret does move the released values
    assert found[0].canonical != found[1].canonical
    assert found[0].document["tables"] != found[1].document["tables"]


def test_the_same_secret_gives_identical_bytes_and_another_gives_another_profile(
    tmp_path, monkeypatch
):
    source = _gym.write(tmp_path, rows())
    first = _gym.profile(contract(), source, release=DISTORTED)
    again = _gym.profile(contract(), source, release=DISTORTED)
    assert first.canonical == again.canonical
    monkeypatch.setenv(SECRET_ENV, OTHER_SECRET)
    other = _gym.profile(contract(), source, release=DISTORTED)
    assert other.canonical != first.canonical
    plain = _gym.profile(contract(), source)
    assert first.canonical != plain.canonical


def _bins(result, column):
    (own,) = [
        each
        for each in result.document["tables"]["dues"]["columns"][column]["statistics"]
        if each["definition"] in ("marginalHistogram/1", "levelHistogram/1")
        and "groupBy" not in each
    ]
    return own["groups"][0]


def test_the_profile_measures_the_moved_records_not_the_ones_read(tmp_path):
    source = _gym.write(tmp_path, rows())
    moved = _gym.profile(contract(), source, release=DISTORTED)
    measured = _gym.profile(contract(), source, release=conf.Release(("full",)))
    assert _bins(moved, "amount")["binCounts"] != _bins(measured, "amount")["binCounts"]
    assert _bins(moved, "club")["levelCounts"] != _bins(measured, "club")["levelCounts"]
    assert moved.document["tables"] != measured.document["tables"]
    assert (
        moved.document["tables"]["dues"]["rowCount"]
        == measured.document["tables"]["dues"]["rowCount"]
    )


def test_a_json_lines_source_and_a_parquet_source_give_the_same_bytes(tmp_path):
    import duckdb

    data = rows()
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
    from_lines = _gym.profile(contract(), lines, release=DISTORTED)
    from_parquet = _gym.profile(contract(), str(parquet), release=DISTORTED)
    assert from_lines.canonical == from_parquet.canonical


# -- what moved: the records ----------------------------------------------------------------------


def _moved_records(tmp_path, built, data):
    """The exact records and the moved ones, as the profile reads them."""
    from fluid_build.profiler.runner import ExposeSource, _ExactReads, _MovedReads

    source = _gym.write(tmp_path, data)
    exact = _ExactReads()
    exact.check(built, ["dues"], {})
    names = [
        ["amount", "paid_on", "club", "region"]
        + (["months", "total"] if "total" in data[0] else [])
        + (["status"] if "status" in data[0] else [])
    ]
    exposes = [ExposeSource("dues", source)]
    read = exact.read(exposes, names, tmp_path)
    moved = _MovedReads(exact).read(exposes, names, tmp_path)
    return read[0], moved[0]


def _plan_closes(tmp_path, monkeypatch, *, break_a_value):
    """Run the move of the dues and say how many tables the plan held when it was closed."""
    from fluid_build.profiler.runner import ExposeSource, _ExactReads, _MovedReads

    exact = _ExactReads()
    exact.check(contract(), ["dues"], {})
    names = [["amount", "paid_on", "club", "region"]]
    exposes = [ExposeSource("dues", _gym.write(tmp_path, rows()))]
    exact.read(exposes, names, tmp_path)
    if break_a_value:
        exact.records["dues"].values["amount"][3] = "not a number"
    plan = exact.prepared.plan
    held = []
    real = plan.close

    def close(con):
        held.append(len(plan._created))
        real(con)

    monkeypatch.setattr(plan, "close", close)
    # the read may refuse or fail; only the plan's close behaviour is checked here
    with contextlib.suppress(ProfileError, distorted.DistortedRefused):
        _MovedReads(exact).read(exposes, names, tmp_path)
    return held, plan


def test_the_plan_is_closed_after_a_move_and_leaves_no_table_on_the_connection(
    tmp_path, monkeypatch
):
    held, plan = _plan_closes(tmp_path, monkeypatch, break_a_value=False)
    assert held and held[0] > 0
    assert plan._created == []


def test_the_plan_is_closed_when_a_record_cannot_be_read(tmp_path, monkeypatch):
    held, plan = _plan_closes(tmp_path, monkeypatch, break_a_value=True)
    assert len(held) == 1
    assert plan._created == []


def test_a_scaled_amount_never_equals_its_measured_one_except_zero(tmp_path):
    data = rows()
    data[5]["amount"] = "0.00"
    exact, moved = _moved_records(tmp_path, contract(rules=("amount",)), data)
    pairs = list(zip(exact.values["amount"], moved.values["amount"], strict=True))
    assert len(pairs) == len(data)
    assert all(str(a) != str(b) for a, b in pairs if Fraction(str(a)) != 0)
    assert str(pairs[5][0]) == str(pairs[5][1]) == "0.00"
    # the other columns came back as they were
    assert exact.values["region"] == moved.values["region"]


def test_a_derived_total_is_recomputed_from_the_moved_amount(tmp_path):
    data = rows(total=True)
    built = contract(rules=("amount",), total=True)
    exact, moved = _moved_records(tmp_path, built, data)
    from decimal import Decimal

    for amount, months, total in zip(
        moved.values["amount"], moved.values["months"], moved.values["total"], strict=True
    ):
        assert Decimal(str(total)) == (Decimal(str(amount)) * int(months)).quantize(Decimal("0.01"))
    assert moved.values["total"] != exact.values["total"]
    result = _gym.profile(built, _gym.write(tmp_path, data), release=DISTORTED)
    assert "total" in result.document["tables"]["dues"]["columns"]
    assert {each["column"] for each in result.document["confidentiality"]["transforms"]} == {
        "amount",
        "total",
    }


def test_a_recomputed_total_is_a_scale_of_the_family_of_its_amount_and_carries_a_band(tmp_path):
    data = rows(total=True)
    built = contract(rules=("amount",), total=True)
    result = _gym.profile(built, _gym.write(tmp_path, data), release=DISTORTED)
    transforms = {each["column"]: each for each in result.document["confidentiality"]["transforms"]}
    assert transforms["total"]["kind"] == "scale"
    assert transforms["total"]["family"] == transforms["amount"]["family"]
    entries = result.document["confidentiality"]["sensitiveStatistics"]
    banded = [each for each in entries if each["at"].startswith("/tables/dues/columns/total/")]
    assert banded and all(each["distortion"] in distorted.BANDS for each in banded)
    assert list(transforms) == sorted(transforms)


PAID_ONLY = "status = 'paid'"


def test_a_total_recomputed_only_where_a_condition_holds_is_withheld_not_stated_as_moved(tmp_path):
    data = rows(total=True, status=True)
    built = contract(rules=("amount",), total=True, total_when=PAID_ONLY)
    exact, moved = _moved_records(tmp_path, built, data)
    open_rows = [n for n, each in enumerate(data) if each["status"] == "open"]
    paid_rows = [n for n, each in enumerate(data) if each["status"] == "paid"]
    assert open_rows and paid_rows
    # the rows outside the condition keep their measured total, the others move
    total = {
        n: (str(exact.values["total"][n]), str(moved.values["total"][n])) for n in range(len(data))
    }
    assert len(open_rows) == 30
    assert all(total[n][0] == total[n][1] for n in open_rows)
    assert any(total[n][0] != total[n][1] for n in paid_rows)
    result = _gym.profile(built, _gym.write(tmp_path, data), release=DISTORTED)
    block = result.document["confidentiality"]
    assert {each["column"] for each in block["transforms"]} == {"amount"}
    # moved in some rows only: nothing of it is published, and it is named as not profiled
    assert "total" not in result.document["tables"]["dues"]["columns"]
    assert not [
        each
        for each in block["sensitiveStatistics"]
        if each["at"].startswith("/tables/dues/columns/total/")
    ]
    (table,) = result.tables
    reasons = dict(table.plan.skipped)
    assert "some rows only" in reasons["total"] and "factor" in reasons["total"]


def test_a_total_moved_in_some_rows_only_publishes_nothing_that_estimates_the_factor(tmp_path):
    # the open rows keep their total, so the sum of the totals beside the sum of the amounts would
    # give the factor that scales the amounts: nothing of the total is written to compare
    data = rows(total=True, status=True)
    built = contract(rules=("amount",), total=True, total_when=PAID_ONLY)
    result = _gym.profile(built, _gym.write(tmp_path, data), release=DISTORTED)
    columns = result.document["tables"]["dues"]["columns"]
    assert "total" not in columns
    assert "total" not in json.dumps(result.document["confidentiality"])
    assert "sum" in json.dumps(columns["amount"])


def test_a_total_recomputed_where_a_condition_holds_and_otherwise_is_a_scale(tmp_path):
    built = contract(rules=("amount",), total=True)
    invariants = built["exposes"][0]["contract"]["invariants"]
    built["exposes"][0]["contract"]["schema"].append({"name": "status", "type": "string"})
    invariants[0]["when"] = PAID_ONLY
    invariants.append(
        {"id": "total_otherwise", "derive": "total", "expr": "ROUND(amount * months, 2)"}
    )
    data = rows(total=True, status=True)
    result = _gym.profile(built, _gym.write(tmp_path, data), release=DISTORTED)
    transforms = {each["column"]: each for each in result.document["confidentiality"]["transforms"]}
    assert transforms["total"]["kind"] == "scale"


def test_a_column_derived_from_a_partly_recomputed_one_is_refused_before_reading(
    tmp_path, no_reading
):
    built = contract(rules=("amount",), total=True, total_when=PAID_ONLY)
    expose = built["exposes"][0]["contract"]
    expose["schema"].append(
        {"name": "total_with_fee", "type": "decimal(12,2)", "sensitivity": "confidential"}
    )
    expose["invariants"].append(
        {"id": "with_fee", "derive": "total_with_fee", "expr": "ROUND(total * 2, 2)"}
    )
    data = rows(total=True, status=True)
    for each in data:
        each["total_with_fee"] = "0.00"
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, data), release=DISTORTED)
    assert refused.value.event == "profile_distorted_derived_not_plain"
    assert "dues.total_with_fee" in str(refused.value)


@pytest.mark.parametrize(
    "expr",
    ["ROUND(amount + months, 2)", "ROUND(amount * amount, 2)", "ROUND(months / amount, 2)"],
)
def test_a_derived_column_that_is_not_a_plain_multiple_is_refused_before_reading(
    tmp_path, no_reading, expr
):
    built = contract(rules=("amount",), total=True, total_expr=expr)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=DISTORTED)
    assert refused.value.event == "profile_distorted_derived_not_plain"
    assert "dues.total" in str(refused.value)


def test_a_derived_column_that_is_not_sensitive_is_refused_before_reading(tmp_path, no_reading):
    built = contract(rules=("amount",), total=True, total_sensitivity=None)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=DISTORTED)
    assert refused.value.event == "profile_distorted_member_not_sensitive"
    assert "dues.total" in str(refused.value)


def test_shift_and_permute_columns_move_and_keep_their_type(tmp_path):
    data = rows()
    exact, moved = _moved_records(tmp_path, contract(), data)
    assert moved.values["paid_on"] != exact.values["paid_on"]
    assert sorted(set(moved.values["club"])) == sorted(set(exact.values["club"]))
    assert moved.values["club"] != exact.values["club"]


def test_a_column_name_with_a_quote_is_loaded_and_read_back_whole():
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    odd = 'amount "gross"'
    built = {
        "exposes": [
            {
                "exposeId": "dues",
                "contract": {
                    "schema": [{"name": odd, "type": "int"}, {"name": "x", "type": "int"}]
                },
            }
        ]
    }
    prepared = distorted.Prepared(plan=None, order=(), reads={}, transforms=(), scaled=frozenset())
    mover = distorted.Distorter(built, prepared)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        read = sources.SourceColumns("dues", 2, {odd: [1, 2], "x": [3, 4]})
        mover._load(con, "t", "dues", read)
        con.execute("CREATE TEMP VIEW v AS SELECT * FROM t")
        found = mover._fetch(con, "v", "dues", [odd, "x"])
    finally:
        con.close()
    assert found.values[odd] == [1, 2]
    assert found.values["x"] == [3, 4]


def test_a_column_name_with_a_control_character_is_refused_by_name_not_by_value():
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    built = {
        "exposes": [{"exposeId": "dues", "contract": {"schema": [{"name": "a\nb", "type": "int"}]}}]
    }
    prepared = distorted.Prepared(plan=None, order=(), reads={}, transforms=(), scaled=frozenset())
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        with pytest.raises(sources.SourceError):
            distorted.Distorter(built, prepared)._load(
                con, "t", "dues", sources.SourceColumns("dues", 1, {"a\nb": [1]})
            )
    finally:
        con.close()


# -- the bands -----------------------------------------------------------------------------------


def _document(sum_value=None, bins=None, count=1200):
    column: Dict[str, Any] = {"metrics": {"count": {"definition": "count/1", "value": count}}}
    if sum_value is not None:
        column["metrics"]["sum"] = {"definition": "sum/1", "value": sum_value}
    if bins is not None:
        column["metrics"]["quantiles"] = {
            "definition": "quantiles/1",
            "values": dict(zip(("0.25", "0.5", "0.75"), bins, strict=False)),
        }
    return {"tables": {"dues": {"columns": {"amount": column}}}}


def _prepared():
    return distorted.Prepared(
        plan=None,
        order=(),
        reads={},
        transforms=(),
        scaled=frozenset({("dues", "amount")}),
    )


def _released(measured_doc, released_doc):
    ats = [
        f"/tables/dues/columns/amount/metrics/{key}"
        for key in sorted(released_doc["tables"]["dues"]["columns"]["amount"]["metrics"])
    ]
    released_doc["confidentiality"] = {
        "sensitiveStatistics": [
            {"at": at, "columns": [{"table": "dues", "column": "amount"}]} for at in ats
        ]
    }
    return released_doc


@pytest.mark.parametrize(
    ("released", "measured", "band", "distance"),
    [
        ("101.00", "100.00", "under2", Fraction(1, 100)),
        ("102.00", "100.00", "2to5", Fraction(2, 100)),
        ("104.99", "100.00", "2to5", Fraction(499, 10000)),
        ("105.00", "100.00", "5andOver", Fraction(5, 100)),
        ("95.00", "100.00", "5andOver", Fraction(5, 100)),
        ("0", "0", "under2", Fraction(0)),
        ("3", "0", "5andOver", Fraction(1)),
    ],
)
def test_a_band_is_the_distance_of_a_released_quantity_to_the_measured_one(
    released, measured, band, distance
):
    here = _released(None, _document(sum_value=released))
    found = distorted.bands(here, _document(sum_value=measured), _prepared())
    at = "/tables/dues/columns/amount/metrics/sum"
    assert found.bands[at] == band
    assert found.by_at[at] == distance
    # one band for the column: a count carries the same
    assert found.bands["/tables/dues/columns/amount/metrics/count"] == band


def test_a_band_takes_the_largest_distance_over_a_statistics_quantities():
    here = _released(None, _document(bins=["10", "20", "30"]))
    found = distorted.bands(here, _document(bins=["10", "20", "29"]), _prepared())
    # 30 against 29 is the farthest: 1/29
    assert found.bands["/tables/dues/columns/amount/metrics/quantiles"] == "2to5"
    assert found.by_at["/tables/dues/columns/amount/metrics/quantiles"] == Fraction(1, 29)


def test_a_statistic_the_measured_profile_lacks_is_the_farthest_band():
    here = _released(None, _document(sum_value="5"))
    found = distorted.bands(here, {"tables": {"dues": {"columns": {"amount": {}}}}}, _prepared())
    assert found.bands["/tables/dues/columns/amount/metrics/sum"] == "5andOver"


def test_a_quantity_withheld_on_either_side_adds_no_distance():
    here = _released(None, _document(sum_value="150", bins=["10", "20", "30"]))
    measured = _document(sum_value="150", bins=["10", "20"])
    found = distorted.bands(here, measured, _prepared())
    assert found.by_at["/tables/dues/columns/amount/metrics/quantiles"] == Fraction(0)
    # a statistic withheld on the released side is not listed, and still carries its band
    withheld = _document(sum_value="150")
    withheld["tables"]["dues"]["columns"]["amount"]["metrics"]["quantiles"] = {
        "definition": "quantiles/1",
        "status": "A",
    }
    found = distorted.bands(
        _released(None, withheld), _document(sum_value="150", bins=["1", "2"]), _prepared()
    )
    at = "/tables/dues/columns/amount/metrics/quantiles"
    assert at not in found.by_at
    assert found.bands[at] in distorted.BANDS


def test_the_quantiles_of_a_metric_are_compared_by_level():
    here = _released(None, _document(bins=["450", "900"]))
    measured = _document(bins=["500", "900"])
    found = distorted.bands(here, measured, _prepared())
    # 450 against 500 at level 0.25: 1/10, the farthest
    assert found.by_at["/tables/dues/columns/amount/metrics/quantiles"] == Fraction(1, 10)


def test_a_mean_is_compared_through_the_sum_of_each_published_group():
    def mean(*sums):
        return {
            "tables": {
                "dues": {
                    "columns": {
                        "amount": {
                            "statistics": [
                                {
                                    "definition": "mean/1",
                                    "groups": [
                                        {"group": name, "k": 10, "status": "F", "Sx": value}
                                        for name, value in zip("ab", sums, strict=False)
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        }

    here = mean("1100", "2000")
    here["confidentiality"] = {
        "sensitiveStatistics": [{"at": "/tables/dues/columns/amount/statistics/0", "columns": []}]
    }
    found = distorted.bands(here, mean("1000", "2000"), _prepared())
    assert found.by_at["/tables/dues/columns/amount/statistics/0"] == Fraction(1, 10)
    assert found.bands["/tables/dues/columns/amount/statistics/0"] == "5andOver"


def test_a_scaled_column_has_one_band_on_every_entry():
    here = _released(None, _document(sum_value="150", bins=["10", "20"]))
    measured = _document(sum_value="100", bins=["10", "20"])
    found = distorted.bands(here, measured, _prepared())
    assert set(found.bands.values()) == {"5andOver"}
    assert found.bands["/tables/dues/columns/amount/metrics/count"] == "5andOver"
    # the owner's distances stay each entry's own
    assert found.by_at["/tables/dues/columns/amount/metrics/count"] == Fraction(0)
    assert found.by_at["/tables/dues/columns/amount/metrics/sum"] == Fraction(1, 2)


def _open_amount_contract():
    """Dues whose amount is scaled and declares no range, so a mean of it is formed."""
    built = contract(rules=("amount",))
    built["exposes"][0]["contract"]["schema"][0].pop("validationRules")
    return built


def test_the_mean_of_a_scaled_column_has_the_distance_of_its_released_sum(tmp_path):
    data = rows()
    source = _gym.write(tmp_path, data)
    moved = _gym.profile(_open_amount_contract(), source, release=DISTORTED)
    plain = _gym.profile(_open_amount_contract(), source, release=conf.Release(("full",)))
    at = "/tables/dues/columns/amount/statistics/0"
    released = resolve(moved.document, at)
    measured = resolve(plain.document, at)
    assert released["definition"] == "mean/1"
    # the hand-computed distance: the sums of the published group
    here, there = released["groups"][0]["Sx"], measured["groups"][0]["Sx"]
    expected = abs(Fraction(here) - Fraction(there)) / Fraction(there)
    assert expected > 0
    assert moved.distances.by_at[at] == expected
    entries = {
        each["at"]: each for each in moved.document["confidentiality"]["sensitiveStatistics"]
    }
    assert entries[at]["distortion"] == distorted._band(expected)


def test_every_entry_of_a_scaled_column_holds_the_band_of_its_farthest_figure(tmp_path):
    source = _gym.write(tmp_path, rows())
    moved = _gym.profile(_open_amount_contract(), source, release=DISTORTED)
    entries = [
        each
        for each in moved.document["confidentiality"]["sensitiveStatistics"]
        if each["at"].startswith("/tables/dues/columns/amount/")
    ]
    farthest = max(moved.distances.by_at.values())
    assert farthest >= Fraction(5, 100)
    assert {each["distortion"] for each in entries} == {"5andOver"}


def test_a_figure_of_a_small_integer_column_that_rounds_back_does_not_show_it_in_its_band(
    tmp_path,
):
    built = contract(rules=("amount",))
    column = built["exposes"][0]["contract"]["schema"][0]
    column["type"] = "int"
    column.pop("validationRules")
    data = rows()
    for n, each in enumerate(data):
        each["amount"] = 1 + (n * 7) % 40
    source = _gym.write(tmp_path, data)
    moved = _gym.profile(built, source, release=DISTORTED)
    plain = _gym.profile(built, source, release=conf.Release(("full",)))
    entries = [
        each
        for each in moved.document["confidentiality"]["sensitiveStatistics"]
        if each["at"].startswith("/tables/dues/columns/amount/")
    ]
    # some figure is published as it was measured, and none says so by a nearer band
    same = [
        each["at"]
        for each in entries
        if resolve(moved.document, each["at"]) == resolve(plain.document, each["at"])
    ]
    assert same
    assert len({each["distortion"] for each in entries}) == 1


def test_a_distance_is_written_as_an_exact_decimal_rounded_to_six_places():
    assert distorted.format_distance(Fraction(0)) == "0.000000"
    assert distorted.format_distance(Fraction(1)) == "1.000000"
    assert distorted.format_distance(Fraction(1, 3)) == "0.333333"
    assert distorted.format_distance(Fraction(2, 3)) == "0.666667"
    assert distorted.format_distance(Fraction(1234567, 100000000)) == "0.012346"


def test_only_the_entries_of_a_scaled_column_hold_a_band(tmp_path):
    result = _gym.profile(contract(), _gym.write(tmp_path, rows()), release=DISTORTED)
    for entry in result.document["confidentiality"]["sensitiveStatistics"]:
        scaled = entry["at"].startswith("/tables/dues/columns/amount/")
        assert ("distortion" in entry) == scaled
        assert "perturbed" not in entry
    bands = {
        entry["distortion"]
        for entry in result.document["confidentiality"]["sensitiveStatistics"]
        if "distortion" in entry
    }
    assert bands <= set(distorted.BANDS)


def test_a_profile_of_a_per_contributor_column_holds_one_band(tmp_path):
    result = _gym.profile(
        contract(contributor=True), _gym.write(tmp_path, rows()), release=DISTORTED
    )
    banded = {
        entry["distortion"]
        for entry in result.document["confidentiality"]["sensitiveStatistics"]
        if "distortion" in entry
    }
    assert len(banded) == 1


# -- coarse and distorted -------------------------------------------------------------------------


def test_the_coarse_limits_hold_the_distorted_values(tmp_path):
    result = _gym.profile(contract(), _gym.write(tmp_path, rows()), release=BOTH)
    block = result.document["confidentiality"]
    assert block["tier"] == ["coarse", "distorted"]
    assert block["coarsening"] == {"maxBins": 5, "maxLevels": 10, "shareStep": "0.05"}
    assert len(block["transforms"]) == 3
    (own,) = [
        each
        for each in result.document["tables"]["dues"]["columns"]["amount"]["statistics"]
        if each["definition"] == "marginalHistogram/1"
    ]
    assert len(own["bins"]) - 1 <= 5
    columns = result.document["tables"]["dues"]["columns"]
    assert "distinctCount" not in columns["amount"]["metrics"]
    # twelve clubs: ten levels and other, of the permuted levels
    (club,) = [
        each
        for each in columns["club"]["statistics"]
        if each["definition"] == "levelHistogram/1" and "groupBy" not in each
    ]
    assert len(club["levels"]) == 11 and conf.OTHER in club["levels"]
    conf.check_coarse(
        result.document, {"dues": frozenset({"amount", "club", "paid_on"})}, conf.DEFAULT_COARSENING
    )
    assert "distortion" in json.dumps(block)


def test_a_privacy_block_withholding_wins_over_the_distorted_tier(tmp_path):
    built = contract()
    built["privacy"] = {
        "formalDpRequired": False,
        "minimumCell": 300,
        "sensitiveColumns": [{"expose": "dues", "column": "region"}],
    }
    built["exposes"][0]["contract"]["schema"][3]["sensitivity"] = "confidential"
    result = _gym.profile(built, _gym.write(tmp_path, rows(1200)), release=DISTORTED)
    assert "region" not in result.document["tables"]["dues"]["columns"]
    held = {each["column"] for each in result.document["confidentiality"]["transforms"]}
    assert held == {"amount", "club", "paid_on"}
    assert result.withheld  # a cell below the minimum stays withheld


def test_a_shift_of_a_timestamp_with_a_time_zone_is_refused_before_reading(tmp_path, no_reading):
    built = contract(rules=("paid_on",))
    built["exposes"][0]["contract"]["schema"][1]["type"] = "TIMESTAMP WITH TIME ZONE"
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows()), release=DISTORTED)
    assert refused.value.event == "profile_distorted_shift_zoned"
    assert "dues.paid_on" in str(refused.value)
    assert "no record was read" in refused.value.context["read"]


def test_a_profile_whose_every_distorted_column_is_withheld_is_refused_before_reading(
    tmp_path, no_reading
):
    built = contract()
    built["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [
            {"expose": "dues", "column": each} for each in ("amount", "paid_on", "club")
        ],
    }
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows()), release=DISTORTED)
    assert refused.value.event == "profile_distorted_no_transform"
    assert "no record was read" in refused.value.context["read"]


def test_a_transformed_column_the_privacy_block_withholds_is_not_stated(tmp_path):
    built = contract()
    built["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [{"expose": "dues", "column": "paid_on"}],
    }
    result = _gym.profile(built, _gym.write(tmp_path, rows()), release=DISTORTED)
    assert "paid_on" not in result.document["tables"]["dues"]["columns"]
    assert {each["column"] for each in result.document["confidentiality"]["transforms"]} == {
        "amount",
        "club",
    }


# -- nothing of the move is written ---------------------------------------------------------------


def test_no_secret_or_parameter_is_logged_or_named_in_a_message(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    source = _gym.write(tmp_path, rows())
    _gym.profile(contract(), source, release=DISTORTED)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(contract(rules=("amount",), family="9bad"), source, release=DISTORTED)
    text = caplog.text + str(refused.value)
    assert SECRET not in text
    assert SECRET[:16] not in text


# -- the command and the review file ---------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return _gym.workspace(tmp_path, monkeypatch, contract(), rows())


_run = _gym.run_profile


def test_the_command_writes_the_profile_and_a_review_file_beside_it(workspace):
    assert _run("--tier", "distorted", "--out", "sub-dues.profile.json") == 0
    profile = (workspace / "sub-dues.profile.json").read_bytes()
    review = workspace / "sub-dues.profile.inside-review.json"
    assert review.is_file()
    assert stat.S_IMODE(review.stat().st_mode) == 0o600
    body = json.loads(review.read_text())
    assert body["insideOnly"] is True
    assert body["profileDigest"] == document.digest_of(profile)
    assert body["distances"]
    for entry in body["distances"]:
        assert set(entry) == {"at", "relativeDistance"}
        assert entry["at"].startswith("/tables/dues/")
        assert len(entry["relativeDistance"].split(".")[1]) == 6
    assert any(each["at"].startswith("/tables/dues/columns/amount/") for each in body["distances"])
    assert set(body) == {"insideOnly", "profileDigest", "distances"}


def test_the_review_file_goes_where_review_out_says(workspace):
    assert (
        _run(
            "--tier",
            "coarse,distorted",
            "--out",
            "p.json",
            "--review-out",
            "mine.inside-review.json",
        )
        == 0
    )
    assert (workspace / "mine.inside-review.json").is_file()
    assert not (workspace / "p.inside-review.json").exists()


def test_no_review_file_is_written_for_a_full_tier_without_review_out(workspace):
    code = _run("--tier", "full", "--out", "p.json")
    assert code == 0
    assert not list(workspace.glob("*.inside-review.json"))


def test_a_review_out_without_a_tier_is_refused_before_reading(workspace, capsys):
    (workspace / "dues.ndjson").unlink()
    code = _run("--out", "p.json", "--review-out", "r.inside-review.json")
    assert code == 1
    said = " ".join(capsys.readouterr().out.split())
    assert "profile_review_needs_tier" in said


def test_a_review_file_that_is_a_link_is_refused_before_reading(workspace, capsys):
    (workspace / "elsewhere.json").write_text("{}")
    (workspace / "r.json").symlink_to(workspace / "elsewhere.json")
    (workspace / "dues.ndjson").unlink()
    assert _run("--tier", "distorted", "--out", "p.json", "--review-out", "r.json") == 1
    assert "profile_review_is_a_link" in " ".join(capsys.readouterr().out.split())
    assert (workspace / "elsewhere.json").read_text() == "{}"


def test_the_review_file_cannot_be_the_profile(workspace, capsys):
    (workspace / "dues.ndjson").unlink()
    assert _run("--tier", "distorted", "--out", "p.json", "--review-out", "p.json") == 1
    assert "profile_review_is_the_profile" in " ".join(capsys.readouterr().out.split())


def test_the_review_file_cannot_be_the_profile_under_another_case(workspace, capsys):
    (workspace / "dues.ndjson").unlink()
    assert _run("--tier", "distorted", "--out", "p.json", "--review-out", "P.json") == 1
    assert "profile_review_is_the_profile" in " ".join(capsys.readouterr().out.split())
    assert not (workspace / "p.json").exists()


def test_the_review_file_cannot_be_the_profile_through_a_directory_of_another_case(
    workspace, capsys
):
    (workspace / "Out").mkdir()
    (workspace / "dues.ndjson").unlink()
    assert _run("--tier", "distorted", "--out", "Out/p.json", "--review-out", "out/p.json") == 1
    assert "profile_review_is_the_profile" in " ".join(capsys.readouterr().out.split())


def test_two_paths_name_one_file_by_case_and_by_identity(tmp_path):
    from fluid_build.cli.profile_cmd import _one_file

    (tmp_path / "a.json").write_text("{}")
    (tmp_path / "b.json").hardlink_to(tmp_path / "a.json")
    assert _one_file(tmp_path / "a.json", tmp_path / "A.JSON")
    assert _one_file(tmp_path / "a.json", tmp_path / "b.json")
    assert not _one_file(tmp_path / "a.json", tmp_path / "c.json")


def test_a_review_path_that_cannot_be_resolved_is_a_named_refusal(workspace, capsys, monkeypatch):
    from fluid_build.cli import profile_cmd

    (workspace / "dues.ndjson").unlink()

    def broken(first, second):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(profile_cmd, "_one_file", broken)
    assert _run("--tier", "distorted", "--out", "p.json", "--review-out", "r.json") == 1
    text = " ".join(capsys.readouterr().out.split())
    assert "profile_review_unusable" in text
    assert "Traceback" not in text


def test_the_review_file_holds_no_byte_of_the_profile_and_the_profile_none_of_the_review(
    workspace,
):
    assert _run("--tier", "distorted", "--out", "p.json") == 0
    profile = (workspace / "p.json").read_text()
    review = json.loads((workspace / "p.inside-review.json").read_text())
    assert "insideOnly" not in profile and "inside-review" not in profile
    for entry in review["distances"]:
        distance = Fraction(entry["relativeDistance"])
        assert entry["relativeDistance"] not in profile
        assert f"{float(1 + distance):.6f}" not in profile


def test_a_distorted_profile_holds_no_factor_and_the_secret_is_never_written(workspace, capsys):
    assert _run("--tier", "distorted", "--out", "p.json") == 0
    shown = capsys.readouterr().out
    written = (workspace / "p.json").read_text() + (workspace / "p.inside-review.json").read_text()
    assert SECRET not in written + shown
    assert "factor" not in written.lower() and "offset" not in written.lower()


def test_a_tier_beside_a_private_release_flag_is_still_refused(workspace, capsys):
    (workspace / "dues.ndjson").unlink()
    rc = main(
        [
            "profile",
            "contract.fluid.yaml",
            "--source",
            "dues.ndjson",
            "--tier",
            "distorted",
            "--privacy-unit",
            "member",
        ]
    )
    assert rc == 1 and "profile_tier_with_release" in " ".join(capsys.readouterr().out.split())


# -- the review file is never packed ----------------------------------------------------------------


def _review_file(directory: Path, name="p.inside-review.json") -> Path:
    path = directory / name
    path.write_text(json.dumps({"insideOnly": True, "distances": []}), encoding="utf-8")
    return path


def test_a_bundle_refuses_a_review_file_by_name_and_by_mark(tmp_path):
    from fluid_build.forge.core.bundle import write_tgz
    from fluid_build.util.inside_only import InsideOnlyRefused

    body = json.dumps({"insideOnly": True}).encode()
    with pytest.raises(InsideOnlyRefused):
        write_tgz(tmp_path / "a.tgz", {"x/p.inside-review.json": b"{}"})
    with pytest.raises(InsideOnlyRefused):
        write_tgz(tmp_path / "b.tgz", {"x/notes.json": body})
    write_tgz(tmp_path / "c.tgz", {"x/notes.json": json.dumps({"insideOnly": False}).encode()})
    with tarfile.open(tmp_path / "c.tgz") as tar:
        assert "x/notes.json" in tar.getnames()


def test_a_sealed_release_archive_refuses_a_review_file(tmp_path):
    from fluid_build.cli import _release_archive

    release = tmp_path / "release"
    release.mkdir()
    (release / "release.json").write_text("{}", encoding="utf-8")
    _review_file(release, "kept.json")
    with pytest.raises(_release_archive.ArchiveError, match="inside-only"):
        _release_archive.write_archive(release, str(tmp_path / "out.tgz"))
    assert not (tmp_path / "out.tgz").exists()


def test_a_release_copy_refuses_a_review_file(tmp_path):
    from fluid_build.cli import _ship_release

    source = _review_file(tmp_path)
    for copy in (
        lambda: _ship_release._copy(source, tmp_path / "staging" / "x.json"),
        lambda: _ship_release._copy_hashed(source, tmp_path / "staging" / "y.json"),
    ):
        with pytest.raises(_ship_release.ReleaseError, match="inside-only"):
            copy()
    assert not (tmp_path / "staging" / "x.json").exists()
    assert not (tmp_path / "staging" / "y.json").exists()


def test_a_review_file_renamed_with_another_extension_is_refused_by_its_mark(tmp_path):
    from fluid_build.cli import _ship_release
    from fluid_build.forge.core.bundle import write_tgz
    from fluid_build.util import inside_only

    renamed = _review_file(tmp_path, "notes.txt")
    with pytest.raises(inside_only.InsideOnlyRefused):
        inside_only.check_file(renamed)
    with pytest.raises(inside_only.InsideOnlyRefused):
        inside_only.check_entry("x/notes.txt", renamed.stat().st_size, lambda: renamed.open("rb"))
    with pytest.raises(inside_only.InsideOnlyRefused):
        write_tgz(tmp_path / "t.tgz", {"x/notes.txt": renamed.read_bytes()})
    for copy in (
        lambda: _ship_release._copy(renamed, tmp_path / "staging" / "x.txt"),
        lambda: _ship_release._copy_hashed(renamed, tmp_path / "staging" / "y.txt"),
    ):
        with pytest.raises(_ship_release.ReleaseError, match="inside-only"):
            copy()
    assert not (tmp_path / "staging" / "x.txt").exists()
    assert not (tmp_path / "staging" / "y.txt").exists()


def test_a_text_file_that_is_not_a_marked_json_object_is_still_copied(tmp_path):
    from fluid_build.cli import _ship_release
    from fluid_build.util import inside_only

    for number, body in enumerate(
        (b"insideOnly: true\n", b'["insideOnly", true]', b'{"insideOnly": false}', b"\x00\xff{")
    ):
        plain = tmp_path / f"note{number}.txt"
        plain.write_bytes(body)
        inside_only.check_file(plain)
        _ship_release._copy(plain, tmp_path / "staging" / plain.name)
        assert (tmp_path / "staging" / plain.name).is_file()


def test_a_file_that_is_not_a_review_file_is_still_copied(tmp_path):
    from fluid_build.cli import _ship_release

    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps({"insideOnly": False}), encoding="utf-8")
    _ship_release._copy(plain, tmp_path / "staging" / "plain.json")
    assert (tmp_path / "staging" / "plain.json").is_file()


# -- the review file is checked again before it is written -------------------------------------


def test_the_review_path_is_checked_again_just_before_the_profile_is_written_after_the_review(
    workspace, capsys, monkeypatch
):
    from fluid_build.cli import profile_cmd

    real = profile_cmd._write

    def racing(path, data):
        real(path, data)
        # the profile path now names the review just written, as a link made in between would
        if Path(path).name.endswith(".pending") and not (workspace / "p.json").exists():
            (workspace / "p.json").hardlink_to(path)

    monkeypatch.setattr(profile_cmd, "_write", racing)
    rc = _run("--tier", "distorted", "--out", "p.json", "--review-out", "r.inside-review.json")
    assert rc == 1
    assert "profile_review_is_the_profile" in " ".join(capsys.readouterr().out.split())
    # the profile was never written over the file the link made: it is still the review's bytes
    assert "confidentiality" not in json.loads((workspace / "p.json").read_bytes())
    # and the review never reached its own path, nor is a temporary file left
    assert not (workspace / "r.inside-review.json").exists()
    assert not [each for each in workspace.iterdir() if each.name.endswith(".pending")]


def test_the_review_path_is_checked_again_just_before_the_profile_is_written(
    workspace, capsys, monkeypatch
):
    from fluid_build.profiler import runner

    real = runner.profile_exposes

    def linking(*args, **kwargs):
        result = real(*args, **kwargs)
        # a link made after the paths were checked and before anything is written: the review
        # path now names a file the profile would be written into
        (workspace / "p.json").write_bytes(b"kept")
        (workspace / "r.inside-review.json").hardlink_to(workspace / "p.json")
        return result

    monkeypatch.setattr(runner, "profile_exposes", linking)
    rc = _run("--tier", "distorted", "--out", "p.json", "--review-out", "r.inside-review.json")
    assert rc == 1
    assert "profile_review_is_the_profile" in " ".join(capsys.readouterr().out.split())
    # nothing was written into the linked file
    assert (workspace / "p.json").read_bytes() == b"kept"


# -- the band quantities of a mean and a quantile are those of the published groups -----------


def test_the_band_quantities_of_a_mean_hold_the_published_groups_only():
    from fractions import Fraction

    from fluid_build.profiler import distorted

    node = {
        "definition": "mean/1",
        "groups": [
            {"group": "a", "status": "F", "Sx": "100"},
            {"group": "b", "status": "D", "Sx": "5000"},
        ],
    }
    assert distorted._quantities(node) == {("group", "a", "Sx"): Fraction(100)}
    quantile = {
        "definition": "quantile/1",
        "groups": [
            {"group": "", "status": "F", "quantileWitness": "7"},
            {"group": "x", "status": "D", "quantileWitness": "9"},
        ],
    }
    assert distorted._quantities(quantile) == {("group", "", "quantileWitness"): Fraction(7)}
