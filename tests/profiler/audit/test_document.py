# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The audit entries: decimal text, rounding in the strict direction, and the file."""

from __future__ import annotations

import json
from decimal import Decimal
from fractions import Fraction

import pytest

from fluid_build.profiler.audit import document

pytestmark = pytest.mark.unit

TOOL = {"name": "data-product-forge", "version": "1.2.3"}


def _entry(value, threshold="0.5", passes_when=document.AT_MOST):
    return document.entry(
        "exact-match",
        tool=TOOL,
        metric="exactMatchShare",
        value=value,
        threshold=Decimal(threshold),
        passes_when=passes_when,
    )


def test_an_at_most_value_rounds_up():
    assert _entry(Fraction(1, 3))["value"] == "0.334"
    assert _entry(Fraction(1, 1000))["value"] == "0.001"
    assert _entry(Fraction(1, 10000))["value"] == "0.001"


def test_an_at_least_value_rounds_down():
    entry = _entry(Fraction(2, 3), passes_when=document.AT_LEAST)
    assert entry["value"] == "0.666"


def test_a_value_that_is_exact_is_not_moved():
    assert _entry(Fraction(1, 2))["value"] == "0.5"
    assert _entry(Fraction(0))["value"] == "0"
    assert _entry(Fraction(1))["value"] == "1"


def test_rounding_up_can_fail_a_check_the_raw_value_passes():
    # 0.5004 is above 0.5 only once rounded up; the stated value and its result agree.
    entry = _entry(Fraction(5004, 10000), threshold="0.5")
    assert entry["value"] == "0.501"
    assert entry["result"] == "failed"


@pytest.mark.parametrize("passes_when", [document.AT_MOST, document.AT_LEAST])
@pytest.mark.parametrize("numerator", range(0, 1001, 37))
def test_the_result_agrees_with_a_recompute_from_the_stated_value(numerator, passes_when):
    entry = _entry(Fraction(numerator, 997), threshold="0.5", passes_when=passes_when)
    value, threshold = Decimal(entry["value"]), Decimal(entry["threshold"])
    holds = value <= threshold if passes_when == document.AT_MOST else value >= threshold
    assert entry["result"] == ("passed" if holds else "failed")


@pytest.mark.parametrize("numerator", range(0, 1001, 7))
def test_every_stated_decimal_matches_the_schema_pattern(numerator):
    entry = _entry(Fraction(numerator, 1000), threshold="0.050")
    for key in ("value", "threshold"):
        assert document.DECIMAL_PATTERN.fullmatch(entry[key]), entry[key]


def test_a_threshold_is_stated_as_the_shortest_exact_decimal():
    assert _entry(Fraction(0), threshold="0.050")["threshold"] == "0.05"
    assert _entry(Fraction(0), threshold="1.0")["threshold"] == "1"
    assert _entry(Fraction(0), threshold="0")["threshold"] == "0"


def test_an_entry_holds_exactly_the_statement_keys():
    assert set(_entry(Fraction(0))) == {
        "name",
        "tool",
        "metric",
        "value",
        "threshold",
        "passesWhen",
        "result",
    }
    assert _entry(Fraction(0))["tool"] == TOOL


@pytest.mark.parametrize("text", ["0", "1", "0.5", "0.010", "1.000"])
def test_a_threshold_in_range_is_read(text):
    assert document.parse_threshold(text) == Decimal(text)


@pytest.mark.parametrize(
    "text, why",
    [
        ("abc", "decimal"),
        ("", "decimal"),
        (".5", "decimal"),
        ("+0.5", "decimal"),
        ("0.5e0", "decimal"),
        ("01", "decimal"),
        ("1.5", "outside"),
        ("-0.1", "outside"),
        ("2", "outside"),
    ],
)
def test_a_threshold_that_is_no_decimal_or_out_of_range_is_refused(text, why):
    with pytest.raises(ValueError, match=why):
        document.parse_threshold(text)


def test_the_file_is_sorted_by_name_and_sorted_by_key():
    a = _entry(Fraction(0))
    b = dict(a, name="nearest-record")
    c = dict(a, name="membership-inference")
    text = document.render([b, a, c]).decode("utf-8")
    assert [each["name"] for each in json.loads(text)] == [
        "exact-match",
        "membership-inference",
        "nearest-record",
    ]
    assert text.endswith("\n")


def test_every_default_threshold_is_a_decimal_in_range():
    assert set(document.DEFAULT_THRESHOLDS) == set(document.CHECKS)
    for text in document.DEFAULT_THRESHOLDS.values():
        document.parse_threshold(text)


@pytest.mark.parametrize("text", ["0.0005", "0.1234", "0.5001"])
def test_a_threshold_with_more_than_three_places_is_refused(text):
    with pytest.raises(ValueError, match="3 decimal places"):
        document.parse_threshold(text)


@pytest.mark.parametrize("text", ["0.001", "0.5000", "0.010", "1.000"])
def test_a_threshold_of_three_places_or_trailing_zeros_is_read(text):
    assert document.parse_threshold(text) == Decimal(text)


# ---- intervals ---------------------------------------------------------------------------------


def test_an_interval_adds_two_keys_and_changes_none():
    base = _entry(Fraction(1, 10))
    wide = document.with_interval(base, low=0.04, high=0.1621, method="clopper-pearson")
    assert {key: wide[key] for key in base} == base
    assert set(wide) - set(base) == {"interval", "verdict"}
    assert wide["interval"] == {
        "level": "0.95",
        "method": "clopper-pearson",
        "low": "0.04",
        "high": "0.163",
    }


def test_an_interval_never_excludes_the_stated_value():
    entry = document.with_interval(_entry(Fraction(1, 3)), low=0.4, high=0.5, method="m")
    assert entry["value"] == "0.334"
    assert entry["interval"]["low"] == "0.334"


def test_a_verdict_is_inconclusive_when_the_interval_straddles_the_threshold():
    straddling = document.with_interval(
        _entry(Fraction(1, 100), threshold="0.01"), low=0.0, high=0.03, method="m"
    )
    assert straddling["result"] == "passed" and straddling["verdict"] == "inconclusive"
    clear = document.with_interval(
        _entry(Fraction(1, 1000), threshold="0.01"), low=0.0, high=0.004, method="m"
    )
    assert clear["verdict"] == "passed"
    failing = document.with_interval(
        _entry(Fraction(1, 5), threshold="0.1"), low=0.15, high=0.25, method="m"
    )
    assert failing["result"] == "failed" and failing["verdict"] == "failed"
