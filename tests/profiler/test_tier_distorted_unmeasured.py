# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A scaled column with no figure to compare is not banded as if it had been measured.

A column whose value statistics the release withholds publishes no quantity that the measured
side publishes too, so its own distance says nothing. It takes the band of the largest distance
in its family (columns scaled by one factor), and of the farthest band when no column of the
family has a figure to compare. The owner's review file says which.
"""

from __future__ import annotations

import json
from fractions import Fraction
from typing import Any, Dict, Optional

import pytest

from fluid_build.profiler import distorted, review

pytestmark = pytest.mark.unit

_AT = "/tables/fees/columns/{}/metrics/{}"


def _column(sum_value: Optional[str], withheld: bool = False) -> Dict[str, Any]:
    metrics: Dict[str, Any] = {"count": {"definition": "count/1", "value": 40}}
    if withheld:
        metrics["sum"] = {"definition": "sum/1", "status": "A"}
    elif sum_value is not None:
        metrics["sum"] = {"definition": "sum/1", "value": sum_value}
    return {"metrics": metrics}


def _document(room: Optional[str], tax: Optional[str], *, room_withheld: bool = False):
    return {
        "tables": {"fees": {"columns": {"room": _column(room, room_withheld), "tax": _column(tax)}}}
    }


def _released(document: Dict[str, Any]) -> Dict[str, Any]:
    ats = sorted(
        _AT.format(name, key)
        for name, column in document["tables"]["fees"]["columns"].items()
        for key in column["metrics"]
    )
    document["confidentiality"] = {
        "sensitiveStatistics": [
            {"at": at, "columns": [{"table": "fees", "column": at.split("/")[4]}]} for at in ats
        ]
    }
    return document


def _prepared(*, family: bool = True) -> distorted.Prepared:
    labels = ("rooms", "rooms") if family else ("rooms", "taxes")
    return distorted.Prepared(
        plan=None,
        order=(),
        reads={},
        transforms=(
            {"table": "fees", "column": "room", "kind": "scale", "family": labels[0]},
            {"table": "fees", "column": "tax", "kind": "scale", "family": labels[1]},
        ),
        scaled=frozenset({("fees", "room"), ("fees", "tax")}),
    )


def _bands(released, measured, prepared=None):
    return distorted.bands(_released(released), measured, prepared or _prepared())


def test_a_withheld_column_takes_the_band_of_its_familys_largest_distance():
    # room's sum is withheld; tax, scaled by the same factor, is 9.7 percent off
    found = _bands(
        _document(None, "109.7", room_withheld=True),
        _document("1000.00", "100.00"),
    )
    assert found.bands[_AT.format("tax", "sum")] == "5andOver"
    assert found.bands[_AT.format("room", "count")] == "5andOver"
    assert found.bands[_AT.format("room", "sum")] == "5andOver"
    # the owner is told where the band came from, and the family's own largest distance
    assert found.basis[_AT.format("room", "count")] == Fraction(97, 1000)
    assert _AT.format("tax", "sum") not in found.basis


def test_a_withheld_column_never_reads_under2_beside_a_family_that_is_near():
    found = _bands(
        _document(None, "100.50", room_withheld=True),
        _document("1000.00", "100.00"),
    )
    # the family is 0.5 percent off, so the band is a measured one and says so
    assert found.bands[_AT.format("room", "count")] == "under2"
    assert found.basis[_AT.format("room", "count")] == Fraction(1, 200)


def test_a_column_with_no_figure_in_its_whole_family_takes_the_farthest_band():
    found = _bands(
        _document(None, None, room_withheld=True),
        _document("1000.00", "100.00"),
    )
    assert found.bands[_AT.format("room", "count")] == "5andOver"
    assert found.basis[_AT.format("room", "count")] is None


def test_a_column_of_another_family_does_not_lend_its_distance():
    found = _bands(
        _document(None, "109.7", room_withheld=True),
        _document("1000.00", "100.00"),
        _prepared(family=False),
    )
    assert found.bands[_AT.format("tax", "sum")] == "5andOver"
    assert found.bands[_AT.format("room", "count")] == "5andOver"
    assert found.basis[_AT.format("room", "count")] is None


def test_a_column_with_comparable_figures_is_banded_as_before():
    found = _bands(_document("1001.00", "100.50"), _document("1000.00", "100.00"))
    assert set(found.bands.values()) == {"under2"}
    assert found.basis == {}


def test_a_figure_equal_to_its_measured_one_is_a_distance_of_zero_and_under2():
    found = _bands(_document("0", "0"), _document("0", "0"))
    assert set(found.bands.values()) == {"under2"}
    assert found.basis == {}


def test_the_review_file_says_which_entries_were_banded_from_their_family():
    found = _bands(
        _document(None, "109.7", room_withheld=True),
        _document("1000.00", "100.00"),
    )
    body = json.loads(review.build("sha256:x", found.by_at, found.basis))
    entries = {each["at"]: each for each in body["distances"]}
    room = entries[_AT.format("room", "count")]
    assert room["relativeDistance"] == "0.000000"
    assert room["columnDistance"] == "0.097000" and room["columnDistanceFrom"] == "family"
    tax = entries[_AT.format("tax", "sum")]
    assert "columnDistance" not in tax and "columnDistanceFrom" not in tax


def test_the_review_file_marks_an_entry_with_nothing_to_compare_as_not_measured():
    found = _bands(
        _document(None, None, room_withheld=True),
        _document("1000.00", "100.00"),
    )
    body = json.loads(review.build("sha256:x", found.by_at, found.basis))
    room = {each["at"]: each for each in body["distances"]}[_AT.format("room", "count")]
    assert room["columnDistanceFrom"] == "none" and "columnDistance" not in room


def test_a_review_file_without_a_basis_keeps_its_layout():
    body = json.loads(review.build("sha256:x", {"/a": Fraction(1, 4)}))
    assert body["distances"] == [{"at": "/a", "relativeDistance": "0.250000"}]
