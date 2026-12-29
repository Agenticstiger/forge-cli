# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid diff --impact`` on a grant's ``conditions``: that they came, went or changed.

What they say is never in the report: they are free text.
"""

from __future__ import annotations

import copy
import datetime
import json
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.api.changelog import compare_contracts
from fluid_build.api.impact import (
    CONDITIONS_GONE,
    build_impact,
    render_impact_markdown,
    render_impact_text,
)
from fluid_build.iac.access import access_grants_as_written, normalize_access_grants

pytestmark = pytest.mark.unit

DESK = "group:desk@library.example"
OFFICE = {"network": "reading-room", "until": "closing-time"}


def _grant(conditions: Any = None, **extra: Any) -> Dict[str, Any]:
    grant: Dict[str, Any] = {"principal": DESK, "permissions": ["read"], **extra}
    return grant if conditions is None else {**grant, "conditions": conditions}


def _on(expose: str) -> List[str]:
    return [f"$.exposes[?(@.exposeId=='{expose}')]"]


def _contract(*grants: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "lending"}},
        "exposes": [
            {
                "exposeId": name,
                "kind": "table",
                "binding": {"platform": "gcp", "format": "bigquery_table", "location": {}},
                "contract": {"schema": [{"name": "book_id", "type": "string"}]},
            }
            for name in ("loans", "books")
        ],
        "accessPolicy": {"grants": list(copy.deepcopy(grants))},
    }


def _impact(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> Dict[str, Any]:
    old, new = _contract(*before), _contract(*after)
    return build_impact(
        old,
        new,
        compare_contracts(old, new),
        consumers={"status": "known", "items": [], "reason": "none"},
        plan=None,
        plan_reason="no plan",
    )


def _governance(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> Dict[str, Any]:
    return _impact(before, after)["governance_and_target"]


def _grant_lines(impact: Dict[str, Any]) -> List[str]:
    return [li for li in render_impact_text(impact).splitlines() if li.startswith("- Grant ")]


def _says_gone(grant: Dict[str, Any]) -> bool:
    return CONDITIONS_GONE in grant["broad_because"]


def test_conditions_that_went_are_a_broad_grant() -> None:
    impact = _impact([_grant(OFFICE)], [_grant()])
    governance = impact["governance_and_target"]

    (added,), (removed,) = governance["grants"]["added"], governance["grants"]["removed"]
    assert added["broad"] is True and _says_gone(added)
    assert "conditional" not in added
    assert removed["conditional"] is True
    assert governance["broad_grant_added"] is True and governance["status"] == "changed"
    assert _grant_lines(impact) == [
        f"- Grant added: {DESK} read broad: every expose (2), {CONDITIONS_GONE}",
        f"- Grant removed: {DESK} read under conditions broad: every expose (2)",
    ]


@pytest.mark.parametrize("none", [None, {}])
def test_conditions_that_came_are_no_broader(none: Any) -> None:
    before = [_grant(none, resources=_on("loans"))]
    impact = _impact(before, [_grant(OFFICE, resources=_on("loans"))])
    governance = impact["governance_and_target"]

    (added,) = governance["grants"]["added"]
    assert added["conditional"] is True and "conditions_changed" not in added
    assert governance["broad_grant_added"] is False and governance["status"] == "changed"
    assert _grant_lines(impact)[0] == f"- Grant added: {DESK} read under conditions"


def test_conditions_that_changed_are_not_judged() -> None:
    scoped = {"resources": _on("loans")}
    impact = _impact([_grant(OFFICE, **scoped)], [_grant({"network": "any"}, **scoped)])
    governance = impact["governance_and_target"]

    (added,) = governance["grants"]["added"]
    assert added["conditions_changed"] is True and added["broad"] is False
    assert governance["broad_grant_added"] is False
    assert _grant_lines(impact) == [
        f"- Grant added: {DESK} read under conditions "
        "(they changed; this report does not judge them)",
        f"- Grant removed: {DESK} read under conditions",
    ]


@pytest.mark.parametrize(
    ("extra", "noted"),
    [
        ({"permissions": ["read", "write"]}, True),
        ({"resources": ["$.exposes[*]"]}, True),
        ({"permissions": ["create"]}, False),
    ],
)
def test_conditions_that_changed_with_something_else_are_named(extra: Any, noted: bool) -> None:
    grants = _governance([_grant(OFFICE)], [_grant({"network": "any"}, **extra)])["grants"]
    assert grants["added"][0].get("conditions_changed", False) is noted

    # The same conditions on more access have not changed.
    grants = _governance([_grant(OFFICE)], [_grant(OFFICE, **extra)])["grants"]
    assert "conditions_changed" not in grants["added"][0]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (({}, {}), ({"resources": ["$.exposes[*]"]}, {"resources": ["$.exposes[*]"]})),
        (
            ({"permissions": ["admin"]}, {"permissions": ["read"]}),
            ({"permissions": ["admin", "manage"]}, {"permissions": ["read", "create"]}),
        ),
    ],
)
def test_two_conditions_that_both_stayed_have_not_changed(before: Any, after: Any) -> None:
    both = (OFFICE, {"network": "garden-house"})
    old = [_grant(conditions, **extra) for conditions, extra in zip(both, before, strict=True)]
    new = [_grant(conditions, **extra) for conditions, extra in zip(both, after, strict=True)]

    added = _governance(old, new)["grants"]["added"]

    assert len(added) == 2 and not any("conditions_changed" in grant for grant in added)


def test_conditions_that_two_exposes_swapped_have_changed() -> None:
    garden = {"network": "garden-house"}
    before = [_grant(OFFICE, resources=_on("loans")), _grant(garden, resources=_on("books"))]
    after = [_grant(garden, resources=_on("loans")), _grant(OFFICE, resources=_on("books"))]

    added = _governance(before, after)["grants"]["added"]

    assert [grant["conditions_changed"] for grant in added] == [True, True]


def test_grants_written_twice_are_shown_as_before() -> None:
    twice = [
        _grant(permissions=p) for p in (["read", "write"], ["write", "read"], ["read", "write"])
    ]
    (added,) = _governance([], twice)["grants"]["added"]
    assert added["permissions"] == ["write", "read"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (OFFICE, dict(reversed(OFFICE.items()))),
        ({"a": {"x": 1, "y": 2}}, {"a": {"y": 2, "x": 1}}),
        ({}, None),
    ],
    ids=["order of the keys", "order further down", "an empty block"],
)
def test_the_same_conditions_are_no_change(before: Any, after: Any) -> None:
    governance = _governance([_grant(before)], [_grant(after)])

    assert governance["grants"] == {"added": [], "removed": []}
    assert governance["status"] == "unchanged"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"until": datetime.date(2027, 1, 1)}, {"until": datetime.date(2028, 1, 1)}),
        ({"until": datetime.datetime(2027, 1, 1)}, {"until": datetime.datetime(2027, 1, 2)}),
        ({1: "mon", "x": "y"}, {2: "mon", "x": "y"}),
        ({1: "mon"}, {"1": "mon"}),
        ({"days": ["mon", "tue"]}, {"days": ["mon"]}),
        ({"at": None}, {"at": "None"}),
        ({"days": {"mon", "tue", "wed"}}, {"days": {"mon", "tue"}}),
        ({"days": 16**5000}, {"days": 16**5000 + 1}),
        ({"a": ["b"], "c": []}, {"a": [], "c": ["b"]}),
    ],
    ids=["date", "time", "number as a key", "its text", "list", "null", "set", "long", "place"],
)
def test_whatever_yaml_can_hold_is_compared(before: Any, after: Any) -> None:
    changed = _governance([_grant(before)], [_grant(after)])["grants"]
    same = _governance([_grant(before)], [_grant(before)])["grants"]

    assert len(changed["added"]) == len(changed["removed"]) == 1
    assert same == {"added": [], "removed": []}


class TestWhenTheConditionsAreSaidToBeGone:
    """Only where the same access was there before, under conditions alone."""

    def test_with_a_permission_added_too(self) -> None:
        after = [_grant(permissions=["read", "write"])]
        (added,) = _governance([_grant(OFFICE)], after)["grants"]["added"]
        assert _says_gone(added)

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            (_grant(OFFICE, resources=_on("loans")), _grant(resources=_on("books"))),
            (_grant(OFFICE), _grant(permissions=["write"])),
            (_grant(OFFICE), _grant(principal="group:garden@library.example")),
            (_grant(OFFICE), _grant(principal="user:desk@library.example")),
        ],
        ids=["another expose", "another permission", "another group", "another type"],
    )
    def test_not_on_a_grant_that_is_new(self, before: Any, after: Any) -> None:
        (added,) = _governance([before], [after])["grants"]["added"]
        assert not _says_gone(added)

    def test_not_where_the_access_was_there_without_them(self) -> None:
        before = [_grant(OFFICE), _grant(resources=_on("loans"))]
        after = [_grant(resources=_on("loans")), _grant(permissions=["read", "write"])]
        both = _governance(before, after)["grants"]["added"]
        # On ``books`` it was there only under conditions.
        assert [_says_gone(g) for g in both] == [True]

        after = [_grant(resources=_on("loans"), permissions=["read", "write"])]
        (added,) = _governance(before, after)["grants"]["added"]
        assert not _says_gone(added)

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            ("read", "select"),
            ("query", "read"),
            ("insert", "write"),
            ("write", "create"),
            ("admin", "read"),
            ("manage", "read"),
            ("manage", "write"),
        ],
    )
    def test_whatever_word_the_access_is_given_in(self, before: str, after: str) -> None:
        governance = _governance(
            [_grant(OFFICE, permissions=[before])], [_grant(permissions=[after])]
        )
        assert _says_gone(governance["grants"]["added"][0])
        assert governance["broad_grant_added"] is True

    @pytest.mark.parametrize(
        ("beside", "word"),
        [
            (["admin"], "read"),
            (["manage"], "read"),
            (["select"], "read"),
            (["insert", "update", "delete", "create"], "write"),
            (["admin"], "manage"),
        ],
    )
    def test_not_where_another_word_gave_it_without_them(self, beside: Any, word: str) -> None:
        scope = {"resources": _on("loans")}
        other = _grant(permissions=beside, **scope)
        limited = _grant(OFFICE, permissions=[word], **scope)
        after = _grant(permissions=[word], **scope)
        grants = _governance([other, limited], [other, after])["grants"]
        assert len(grants["added"]) == 1 and not _says_gone(grants["added"][0])

    def test_not_on_a_resource_nobody_can_read(self) -> None:
        odd = {"resources": ["$.exposes[?(@.kind=='table')]"]}
        grants = _governance([_grant(OFFICE, **odd)], [_grant(**odd)])["grants"]
        assert len(grants["added"]) == len(grants["removed"]) == 1
        assert not _says_gone(grants["added"][0])


@pytest.mark.parametrize("odd", [["reading-room"], "reading-room", 7])
def test_conditions_the_schema_refuses_do_not_stop_the_reading(odd: Any) -> None:
    (grant,) = access_grants_as_written(_contract(_grant(odd)))
    assert grant.conditional and grant.conditions_digest


def test_conditions_may_nest_deeper_than_python_calls() -> None:
    def nested(last: str) -> Any:
        value: Any = last
        for _ in range(5000):
            value = {"a": [value]}
        return value

    grants = [{"principal": DESK, "permissions": ["read"], "conditions": nested(x)} for x in "xxy"]
    digests = [
        access_grants_as_written({"accessPolicy": {"grants": [grant]}})[0].conditions_digest
        for grant in grants
    ]
    assert digests[0] == digests[1] != digests[2]


def test_a_set_has_no_order() -> None:
    days = [f"day-{n}" for n in range(40)]
    digests = {
        access_grants_as_written(_contract(_grant({"days": set(order)})))[0].conditions_digest
        for order in (days, days[::-1], sorted(days, key=lambda day: day[::-1]))
    }
    assert len(digests) == 1


def test_each_of_two_grants_with_other_conditions_is_seen() -> None:
    other = {"network": "garden-house"}
    grants = _governance([_grant(OFFICE), _grant(other)], [_grant(OFFICE)])["grants"]

    assert grants["added"] == [] and len(grants["removed"]) == 1


def test_the_providers_still_read_one_grant() -> None:
    contract = _contract(_grant(OFFICE), _grant({"network": "garden-house"}), _grant())

    assert [g.conditional for g in normalize_access_grants(contract)] == [True, False]


@pytest.mark.parametrize("after", [None, {"network": "garden-house"}])
def test_what_the_conditions_say_is_nowhere(after: Optional[Dict[str, Any]]) -> None:
    impact = _impact([_grant(OFFICE)], [_grant(after)])
    grants = normalize_access_grants(_contract(_grant(OFFICE)))

    shown = "\n".join(
        [json.dumps(impact), render_impact_markdown(impact), render_impact_text(impact)]
        + [repr(grants)]
    )
    for text in ("reading-room", "closing-time", "garden-house", "network", "until"):
        assert text not in shown
    assert grants[0].conditions_digest and grants[0].conditions_digest not in shown


def test_a_grant_without_conditions_has_no_new_key() -> None:
    (added,) = _governance([], [_grant()])["grants"]["added"]
    assert set(added) == {
        "principal",
        "principal_type",
        "permissions",
        "resources",
        "writes",
        "broad",
        "broad_because",
    }
