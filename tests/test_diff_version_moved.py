# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid diff --baseline``: a breaking change released at a version that does not say so.

The line stands beside a breaking change the report holds already, so no comparison that passed
``--fail-on-breaking`` fails for its version.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from fluid_build.api.changelog import compare_contracts
from tests.test_diff_changelog import _cli_diff_baseline
from tests.test_diff_expose_fields import _loans

pytestmark = pytest.mark.unit

PATH = "exposes[0].version"
KINDS = ("version_not_bumped", "version_not_stated")


def _put(holder: Dict[str, Any], version: Optional[str]) -> None:
    holder.pop("version", None)
    if version is not None:
        holder["version"] = version


def _break(contract: Dict[str, Any]) -> None:
    contract["exposes"][0]["qos"]["availability"] = "95%"


def _pair(before: Optional[str], after: Optional[str], edit: Callable[[Dict[str, Any]], None]):
    old = _loans()
    new = copy.deepcopy(old)
    _put(old["exposes"][0], before)
    _put(new["exposes"][0], after)
    edit(new)
    return old, new


def _lines(old: Dict[str, Any], new: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    report = compare_contracts(old, new)
    found = [*report.breaking, *report.non_breaking, *report.info]
    return [(c.severity, c.kind, c.path) for c in found if c.kind in KINDS]


NOT_BUMPED = [("breaking", "version_not_bumped", PATH)]


@pytest.mark.parametrize(
    "before, after, expected",
    [
        ("1.4.0", "1.4.0", NOT_BUMPED),
        ("1.4.0", "1.5.0", NOT_BUMPED),
        ("1.4.0", "1.4.1", NOT_BUMPED),
        ("2.0.0", "1.9.0", NOT_BUMPED),
        ("1.4.0", None, NOT_BUMPED),
        ("1.4.0", "2.0.0", []),
        ("9.0.0", "10.0.0", []),
        ("1.4.0", "2.0.0-rc.1", []),
        # Below 1.0.0 a higher minor version says it.
        ("0.3.0", "0.4.0", []),
        ("0.9.0", "0.10.0", []),
        ("0.3.0", "1.0.0", []),
        ("0.3.0", "0.3.1", NOT_BUMPED),
        ("0.3.0", "0.2.0", NOT_BUMPED),
        # Nothing to compare with.
        (None, "1.0.0", []),
        (None, None, [("info", "version_not_stated", PATH)]),
    ],
)
def test_a_breaking_change_needs_a_version_that_says_so(before, after, expected) -> None:
    assert _lines(*_pair(before, after, _break)) == expected


@pytest.mark.parametrize("version", ["1.4.0", None])
@pytest.mark.parametrize(
    "edit",
    [
        lambda c: None,
        lambda c: c["exposes"][0].update(description="One row per loan."),
        lambda c: c["exposes"][0]["qos"].update(availability="99.99%"),
    ],
    ids=["nothing", "prose", "a stronger promise"],
)
def test_what_does_not_break_needs_no_version(tmp_path, version, edit) -> None:
    old, new = _pair(version, version, edit)

    assert _lines(old, new) == []
    assert _cli_diff_baseline(tmp_path, old, new, fail_on_breaking=True)[0] == 0


def test_the_line_says_both_versions_and_what_to_do() -> None:
    old, new = _pair("1.4.0", "1.5.0", _break)
    (line,) = [c for c in compare_contracts(old, new).breaking if c.kind == KINDS[0]]

    assert (line.before, line.after) == ("1.4.0", "1.5.0")
    assert "from 1.4.0 to 1.5.0" in line.description and "major version" in line.description


def test_only_the_expose_that_broke_is_asked() -> None:
    old = _loans()
    other = {**copy.deepcopy(old["exposes"][0]), "exposeId": "members"}
    old["exposes"].append(other)
    new = copy.deepcopy(old)
    new["exposes"][1]["qos"]["availability"] = "95%"

    assert _lines(old, new) == [("breaking", "version_not_bumped", "exposes[1].version")]


def test_an_expose_taken_out_does_not_blame_the_one_in_its_place() -> None:
    old = _loans()
    old["exposes"].insert(0, {**copy.deepcopy(old["exposes"][0]), "exposeId": "members"})
    new = copy.deepcopy(old)
    del new["exposes"][0]

    assert [c.kind for c in compare_contracts(old, new).breaking] == ["expose_removed"]
    assert _lines(old, new) == []


# ── the contract's own version, from 0.7.7 ───────────────────────────────────


def _root(before: Optional[str], after: Optional[str], edit=_break):
    old, new = _pair("1.4.0", "2.0.0", edit)
    for contract, version in ((old, before), (new, after)):
        contract["fluidVersion"] = "0.7.7"
        _put(contract, version)
    return old, new


@pytest.mark.parametrize(
    "before, after, expected",
    [
        ("3.1.0", "3.2.0", [("breaking", "version_not_bumped", "version")]),
        ("3.1.0", "4.0.0", []),
        ("0.1.0", "0.2.0", []),
        # Only where both contracts state one.
        (None, None, []),
        ("3.1.0", None, []),
        (None, "3.1.0", []),
    ],
)
def test_the_contracts_own_version(before, after, expected) -> None:
    assert _lines(*_root(before, after)) == expected


def test_a_break_outside_every_expose_asks_the_contracts_version() -> None:
    old, new = _root("3.1.0", "3.1.0", edit=lambda c: None)
    old["sovereignty"] = {"jurisdiction": "EU"}

    assert _lines(old, new) == [("breaking", "version_not_bumped", "version")]


def test_another_product_is_not_the_next_version_of_this_one() -> None:
    old, new = _root("3.1.0", "3.1.0", edit=lambda c: c.update(id="library.returns"))

    assert _lines(old, new) == []
