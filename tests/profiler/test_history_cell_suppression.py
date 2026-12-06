# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A tracked column's ``initial`` and ``transitions`` written cell by cell, with an audit.

The records are a gym's accounts, one row per version of an account's plan, and a library's
memberships. A table every count of which passes is written whole; any other is released count by
count, and an audit over everything the document publishes finds that no withheld cell can be
worked out.

The audit here is the test's own: it reads the document as a reader would, sets up the integer
programs of the version table from what is published, and solves them with scipy directly. It
shares no code with :mod:`fluid_build.profiler.cell_suppression`. The unit tests of that module
check its bounds against every table a small universe holds, by enumeration.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.profiler import cell_suppression, disclosure, document, history
from fluid_build.profiler._stats import (
    Request,
    RequestColumn,
    RequestHistory,
    RequestTable,
    load_backend,
)
from fluid_build.profiler.runner import ExposeSource, profile_exposes
from tests.profiler._audits import needs_audits, square

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.profile")
scipy_optimize = pytest.importorskip("scipy.optimize")
np = pytest.importorskip("numpy")

RULE = disclosure.ACRO_DEFAULT
#: The default rule with counts published exactly, so that the test's reader knows them exactly.
EXACT = replace(RULE, name="exact", rounding_base=1)
TABLE = "plan_version"
PLANS = ("basic", "plus", "premium")
STATUSES = ("ACTIVE", "SUSPENDED", "CLOSED")


def _contract(
    column: str, levels: Sequence[str], *, lifecycle: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    entity: Dict[str, Any] = {"name": "account", "type": "natural", "expr": "account_id"}
    if lifecycle is not None:
        entity["lifecycle"] = lifecycle
    spelled = ",".join(f"'{level}'" for level in levels)
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym",
        "exposes": [
            {
                "exposeId": TABLE,
                "kind": "table",
                "semantics": {
                    "entities": [entity],
                    "dimensions": [
                        {
                            "name": "valid_from",
                            "type": "time",
                            "typeParams": {
                                "timeGranularity": "day",
                                "validityParams": {"isStart": True},
                            },
                        },
                        {
                            "name": "valid_to",
                            "type": "time",
                            "typeParams": {
                                "timeGranularity": "day",
                                "validityParams": {"isEnd": True, "chain": "nextStart"},
                            },
                        },
                    ],
                },
                "contract": {
                    "schema": [
                        {"name": "account_id", "type": "integer", "required": True},
                        {"name": "valid_from", "type": "date", "required": True},
                        {"name": "valid_to", "type": "date"},
                        {"name": column, "type": f"enum({spelled})", "required": True},
                    ]
                },
            }
        ],
    }


def _rows(column: str, chains: Sequence[Tuple[Tuple[str, ...], int]]) -> List[Dict[str, Any]]:
    """Each account's versions: *chains* holds each sequence of levels and how many accounts hold it."""
    rows: List[Dict[str, Any]] = []
    number = 0
    for chain, accounts in chains:
        for _ in range(accounts):
            begins = date(2020, 1, 1) + timedelta(days=number % 200)
            for at, level in enumerate(chain):
                last = at == len(chain) - 1
                ends = begins + timedelta(days=30 + 7 * ((number + at) % 5))
                rows.append(
                    {
                        "account_id": number,
                        "valid_from": begins.isoformat(),
                        "valid_to": None if last else ends.isoformat(),
                        column: level,
                    }
                )
                begins = ends
            number += 1
    return rows


def _profile(
    tmp_path: Path,
    contract: Dict[str, Any],
    rows: Sequence[Dict[str, Any]],
    rule: disclosure.DisclosureRule = RULE,
) -> Any:
    path = tmp_path / "plans.ndjson"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return profile_exposes(
        contract, [ExposeSource(TABLE, str(path))], backend=load_backend(), rule=rule
    )


def _shown(group: Dict[str, Any]) -> List[Optional[int]]:
    statuses = group.get("cellStatus", ["F"] * len(group["levelCounts"]))
    return [c if s == "F" else None for c, s in zip(group["levelCounts"], statuses, strict=True)]


#: The gym's chains: most accounts move basic to plus, or plus to basic; three move plus to
#: premium, a rare change of plan. A version that keeps its plan follows a change elsewhere in
#: the row (a new card, a new address).
GYM = (
    (("basic", "basic"), 20),
    (("plus", "plus"), 20),
    (("premium", "premium"), 20),
    (("basic", "basic", "plus"), 15),
    (("basic",), 40),
    (("plus",), 30),
    (("premium",), 25),
    (("basic", "plus"), 30),
    (("plus", "basic"), 25),
    (("basic", "premium"), 20),
    (("premium", "basic"), 15),
    (("plus", "premium"), 3),
    (("premium", "plus"), 20),
    (("basic", "plus", "basic"), 15),
)


def _reader_bounds(
    entry: Dict[str, Any],
    levels: Sequence[str],
    rows: Sequence[Dict[str, Any]],
    column: str,
    ruled: Sequence[Tuple[int, int]] = (),
) -> Dict[Tuple[str, int, int], Tuple[int, int, int]]:
    """Every withheld cell of the members: its least and largest value to a reader, and its truth.

    The reader is the strongest: its unknowns are how many accounts follow each sequence of
    levels, up to the longest one, and it knows exactly each level's records, the accounts that
    hold each number of versions (more than ``versionsPerEntity`` publishes), every published
    cell of the members, and that no account makes a move of *ruled*, which the contract rules
    out. A cell is keyed ``("initial", k, k)`` or ``("transitions", j, k)``.
    """
    size = len(levels)
    by_account: Dict[int, List[int]] = {}
    for row in rows:  # the rows of an account are written in version order
        by_account.setdefault(row["account_id"], []).append(levels.index(row[column]))
    walks = list(by_account.values())
    longest = max(len(walk) for walk in walks)
    shapes = [
        shape
        for length in range(1, longest + 1)
        for shape in itertools.product(range(size), repeat=length)
    ]
    truth = {shape: 0 for shape in shapes}
    for walk in walks:
        truth[tuple(walk)] += 1

    def initial(k: int) -> List[int]:
        return [1 if shape[0] == k else 0 for shape in shapes]

    def change(j: int, k: int) -> List[int]:
        return [
            sum(1 for a, b in zip(shape, shape[1:], strict=False) if (a, b) == (j, k))
            for shape in shapes
        ]

    def records(k: int) -> List[int]:
        return [shape.count(k) for shape in shapes]

    def of(row: List[int]) -> int:
        return sum(weight * truth[shape] for weight, shape in zip(row, shapes, strict=True))

    equalities: List[List[int]] = []
    for length in range(1, longest + 1):
        equalities.append([1 if len(shape) == length else 0 for shape in shapes])
    for k in range(size):
        equalities.append(records(k))
    for j, k in ruled:
        equalities.append(change(j, k))
    withheld: Dict[Tuple[str, int, int], List[int]] = {}
    (first,) = entry["initial"]["groups"]
    shown = _shown(first) if first["status"] == "F" else [None] * size
    for k, value in enumerate(shown):
        (equalities.append if value is not None else (lambda r: None))(initial(k))
        if value is None:
            withheld[("initial", k, k)] = initial(k)
    for group in entry["transitions"]["groups"]:
        j = levels.index(group["group"])
        published = group["status"] == "F"
        if published:
            equalities.append(
                [sum(change(j, k)[at] for k in range(size) if k != j) for at in range(len(shapes))]
            )
        shown = _shown(group) if published else [None] * size
        for k, value in enumerate(shown):
            if k == j:
                continue
            if value is None:
                withheld[("transitions", j, k)] = change(j, k)
            else:
                equalities.append(change(j, k))
    matrix = np.array(equalities, dtype=float)
    totals = np.array([of(row) for row in equalities], dtype=float)
    constraint = scipy_optimize.LinearConstraint(matrix, totals, totals)
    bounds: Dict[Tuple[str, int, int], Tuple[int, int, int]] = {}
    for key, row in withheld.items():
        found = []
        for sign in (1.0, -1.0):
            result = scipy_optimize.milp(
                sign * np.array(row, dtype=float),
                integrality=np.ones(len(shapes)),
                bounds=scipy_optimize.Bounds(0, np.inf),
                constraints=[constraint],
            )
            assert result.status == 0
            found.append(int(round(sign * result.fun)))
        bounds[key] = (found[0], found[1], of(row))
    return bounds


def _assert_safe(bounds: Dict[Tuple[str, int, int], Tuple[int, int, int]]) -> None:
    for key, (least, largest, truth) in bounds.items():
        assert least < largest, key
        if not disclosure.check_count(truth, RULE).published:
            assert largest >= RULE.minimum_cell, key


@needs_audits
def test_a_rare_change_among_large_counts_withholds_both_members_whole(tmp_path):
    # Each count of the gym's table could take values that would give the rare change away, so
    # whether a count is withheld may not depend on its value: every count is withheld whatever it
    # holds, and both members are withheld whole, as a table with a small count always was.
    rows = _rows("plan", GYM)
    result = _profile(tmp_path, _contract("plan", PLANS), rows, EXACT)
    entry = result.document["tables"][TABLE]["history"]["columns"]["plan"]
    assert [group["status"] for group in entry["initial"]["groups"]] == ["C"]
    assert {group["status"] for group in entry["transitions"]["groups"]} == {"C"}
    _assert_safe(_reader_bounds(entry, PLANS, rows, "plan"))


@pytest.mark.parametrize(
    "chains",
    [
        # every account holds one or two versions: the pairs are each account's first and last
        (
            (("basic", "basic"), 25),
            (("premium", "premium"), 60),
            (("basic", "plus"), 50),
            (("plus", "basic"), 40),
            (("plus", "premium"), 40),
            (("premium", "plus"), 200),
            (("premium",), 3),
        ),
        (
            (("basic",), 12),
            (("basic", "plus"), 10),
            (("basic", "premium"), 3),
            (("premium", "basic"), 10),
            (("premium",), 40),
            (("premium", "premium"), 60),
        ),
    ],
)
@pytest.mark.parametrize("zeros", [True, False])
@needs_audits
def test_short_histories_give_no_withheld_cell_away(tmp_path, chains, zeros):
    rule = replace(EXACT, zeros_disclosive=zeros)
    rows = _rows("plan", chains)
    result = _profile(tmp_path, _contract("plan", PLANS), rows, rule)
    entry = result.document["tables"][TABLE]["history"]["columns"]["plan"]
    for key, (least, largest, truth) in _reader_bounds(entry, PLANS, rows, "plan").items():
        assert least < largest, key
        if not disclosure.check_count(truth, rule).published:
            assert largest >= rule.minimum_cell, key


def test_a_column_whose_cells_all_pass_is_written_in_full_as_before(tmp_path):
    chains = [chain for chain in GYM if chain[0] != ("plus", "premium")]
    chains.append((("plus", "premium"), 30))
    result = _profile(tmp_path, _contract("plan", PLANS), _rows("plan", chains))
    entry = result.document["tables"][TABLE]["history"]["columns"]["plan"]
    for member in ("initial", "transitions"):
        for group in entry[member]["groups"]:
            assert group["status"] == "F"
            assert set(group.get("cellStatus", ["F"])) == {"F"}


#: A library's memberships: CLOSED ends a membership, and no version follows it.
LIBRARY = (
    (("ACTIVE",), 60),
    (("CLOSED",), 12),
    (("ACTIVE", "ACTIVE"), 20),
    (("SUSPENDED", "SUSPENDED", "ACTIVE"), 15),
    (("ACTIVE", "SUSPENDED"), 30),
    (("ACTIVE", "CLOSED"), 40),
    (("ACTIVE", "SUSPENDED", "ACTIVE"), 25),
    (("ACTIVE", "SUSPENDED", "CLOSED"), 20),
    (("SUSPENDED", "ACTIVE"), 20),
)

MARKED = {"endMarker": {"column": "status", "value": "CLOSED"}}


def _passing_gym() -> List[Dict[str, Any]]:
    chains = [chain for chain in GYM if chain[0] != ("plus", "premium")]
    chains.append((("plus", "premium"), 30))
    return _rows("plan", chains)


def _withheld_whole(entry: Dict[str, Any]) -> bool:
    groups = [*entry["initial"]["groups"], *entry["transitions"]["groups"]]
    return all(group["status"] != "F" for group in groups)


def test_audits_used_up_before_the_first_count_withhold_both_members_whole(tmp_path, monkeypatch):
    # A table every count of which passes, so that only the budget decides: with none, the audits
    # stop before the first count and both members are withheld whole.
    monkeypatch.setattr(cell_suppression, "MOST_WORK", 0)
    result = _profile(tmp_path, _contract("plan", PLANS), _passing_gym())
    assert _withheld_whole(result.document["tables"][TABLE]["history"]["columns"]["plan"])


def test_an_integer_program_that_ends_unsolved_withholds_both_members_whole(tmp_path, monkeypatch):
    def unsolved(*args: Any, **kwargs: Any) -> Any:
        raise cell_suppression.SolverFailure("the program ended unsolved")

    monkeypatch.setattr(cell_suppression._Solver, "table", unsolved)
    monkeypatch.setattr(cell_suppression, "_MEMO", type(cell_suppression._MEMO)())  # solve afresh
    result = _profile(tmp_path, _contract("plan", PLANS), _passing_gym())
    assert _withheld_whole(result.document["tables"][TABLE]["history"]["columns"]["plan"])


def test_an_integer_program_that_ends_unsolved_mid_release_withholds_both_members_whole(
    tmp_path, monkeypatch
):
    # The audits before the first count are answered and the gym's table is released count by
    # count, publishing one; when a program of the release itself ends unsolved, both members are
    # withheld whole instead, not the counts left only.
    rule = replace(RULE, zeros_disclosive=False)
    rows = _rows("plan", GYM)
    published: List[List[bool]] = []
    release = cell_suppression.release

    def release_seen(*args: Any, **kwargs: Any) -> Any:
        published.append(release(*args, **kwargs))
        return published[-1]

    monkeypatch.setattr(cell_suppression, "release", release_seen)
    shown = _profile(tmp_path, _contract("plan", PLANS), rows, rule)
    assert any(published[0])
    before = shown.document["tables"][TABLE]["history"]["columns"]["plan"]

    def unsolved(*args: Any, **kwargs: Any) -> Any:
        raise cell_suppression.SolverFailure("the program ended unsolved")

    entered: List[bool] = []

    def release_unsolved(*args: Any, **kwargs: Any) -> Any:
        entered.append(True)
        monkeypatch.setattr(cell_suppression._Solver, "table", unsolved)
        return release(*args, **kwargs)

    monkeypatch.setattr(cell_suppression, "release", release_unsolved)
    monkeypatch.setattr(cell_suppression, "_MEMO", type(cell_suppression._MEMO)())  # solve afresh
    result = _profile(tmp_path, _contract("plan", PLANS), rows, rule)
    assert entered
    after = result.document["tables"][TABLE]["history"]["columns"]["plan"]
    assert _withheld_whole(after) and after != before


def test_a_profile_that_may_form_a_history_looks_for_the_solver_before_it_reads_a_record(
    tmp_path, monkeypatch
):
    from fluid_build.profiler import runner

    monkeypatch.setattr(cell_suppression, "available", lambda: False)

    def unread(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a record was read")

    monkeypatch.setattr(runner.sources, "read_columns", unread)
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, _contract("plan", PLANS), _passing_gym())
    assert refused.value.event == "profile_audit_solver_missing"
    assert "pip install 'data-product-forge[profile]'" in refused.value.context["next"]


def test_a_profile_that_forms_no_history_does_not_need_the_solver(tmp_path, monkeypatch):
    monkeypatch.setattr(cell_suppression, "available", lambda: False)
    contract = _contract("plan", PLANS)
    expose = contract["exposes"][0]
    expose["semantics"]["dimensions"] = []  # no validity window: no history, no audit
    result = _profile(tmp_path, contract, _passing_gym())
    assert "history" not in result.document["tables"][TABLE]


def _asked(history: Optional[RequestHistory]) -> Request:
    return Request(
        contract_digest=None,
        fractional_bits=16,
        tables=(RequestTable(TABLE, True, (RequestColumn("plan", "category"),), history=history),),
    )


def _profile_asked(tmp_path: Path, contract: Dict[str, Any], asked: Request) -> Any:
    path = tmp_path / "plans.ndjson"
    path.write_text("".join(json.dumps(row) + "\n" for row in _passing_gym()), encoding="utf-8")
    return profile_exposes(
        contract, [ExposeSource(TABLE, str(path))], backend=load_backend(), request=asked
    )


def test_a_request_that_asks_no_history_does_not_need_the_solver(tmp_path, monkeypatch):
    # with a request, a history forms only for a table that asks for one, whatever the contract
    # declares, so a table with a validity window and no ask runs no audit
    monkeypatch.setattr(cell_suppression, "available", lambda: False)
    result = _profile_asked(tmp_path, _contract("plan", PLANS), _asked(None))
    assert "history" not in result.document["tables"][TABLE]


def test_a_history_asked_of_a_table_with_no_window_does_not_need_the_solver(tmp_path, monkeypatch):
    # the ask is named as not answered, and no audit runs
    monkeypatch.setattr(cell_suppression, "available", lambda: False)
    contract = _contract("plan", PLANS)
    contract["exposes"][0]["semantics"]["dimensions"] = []
    result = _profile_asked(tmp_path, contract, _asked(RequestHistory()))
    assert "history" not in result.document["tables"][TABLE]


def test_a_history_a_request_asks_of_a_windowed_table_looks_for_the_solver_first(
    tmp_path, monkeypatch
):
    from fluid_build.profiler import runner

    monkeypatch.setattr(cell_suppression, "available", lambda: False)

    def unread(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a record was read")

    monkeypatch.setattr(runner.sources, "read_columns", unread)
    with pytest.raises(runner.ProfileError) as refused:
        _profile_asked(tmp_path, _contract("plan", PLANS), _asked(RequestHistory()))
    assert refused.value.event == "profile_audit_solver_missing"


def test_an_end_marker_column_publishes_its_moves_with_none_out_of_the_marked_level(tmp_path):
    rows = _rows("status", LIBRARY)
    result = _profile(tmp_path, _contract("status", STATUSES, lifecycle=MARKED), rows)
    entry = result.document["tables"][TABLE]["history"]["columns"]["status"]
    groups = {group["group"]: group for group in entry["transitions"]["groups"]}
    assert entry["initial"]["groups"][0]["status"] == "F"
    closed = groups["CLOSED"]
    assert closed["status"] == "F"
    assert closed["levelCounts"] == [0, 0, 0]
    assert set(closed.get("cellStatus", ["F"])) == {"F"}
    assert groups["ACTIVE"]["status"] == "F"
    assert _shown(groups["ACTIVE"])[STATUSES.index("CLOSED")] is not None
    assert f"history of {TABLE}.status" not in dict(result.not_measured)


def test_records_that_break_the_end_marker_withhold_the_column_whole(tmp_path):
    rows = _rows("status", (*LIBRARY, (("ACTIVE", "CLOSED", "ACTIVE"), 15)))
    result = _profile(tmp_path, _contract("status", STATUSES, lifecycle=MARKED), rows)
    entry = result.document["tables"][TABLE]["history"]["columns"]["status"]
    assert [group["status"] for group in entry["initial"]["groups"]] == ["C"]
    assert {group["status"] for group in entry["transitions"]["groups"]} == {"C"}


def test_whether_a_column_is_withheld_whole_does_not_tell_a_passing_table_from_a_failing_one(
    tmp_path,
):
    # Two tables of the same entities, versions and level counts, with the marked level on a last
    # version alone: one passes the rule and one fails it. Every table that fails pins its small
    # counts among them, so the profile must not publish the one that passes whole either.
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=False)
    levels = ("ACTIVE", "CLOSED")
    marked = {"endMarker": {"column": "status", "value": "CLOSED"}}
    a, c = levels
    fails = (((c,), 1), ((a, a), 2), ((a, c), 2), ((a, a, a), 1))
    passes = (((a,), 1), ((a, a), 1), ((a, c), 3), ((a, a, a), 1))
    found = []
    for at, chains in enumerate((fails, passes)):
        place = tmp_path / str(at)
        place.mkdir()
        result = _profile(
            place, _contract("status", levels, lifecycle=marked), _rows("status", chains), rule
        )
        entry = result.document["tables"][TABLE]["history"]["columns"]["status"]
        found.append(
            (
                [group["status"] for group in entry["initial"]["groups"]],
                [group["status"] for group in entry["transitions"]["groups"]],
            )
        )
    assert found[0] == found[1] == (["C"], ["C", "C"])


def test_a_column_too_large_to_model_is_withheld_whole_whether_its_table_passes_or_not(
    tmp_path, monkeypatch
):
    # Where the release cannot build its model, nothing tells what a reader learns from a table
    # published whole, so a table that passes is withheld whole like one that fails.
    monkeypatch.setattr(cell_suppression, "MOST_CELLS", 0)
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=False)
    levels = ("ACTIVE", "CLOSED")
    a, c = levels
    fails = (((c,), 1), ((a, a), 2), ((a, c), 2), ((a, a, a), 1))
    passes = (((a,), 3), ((a, a), 3), ((a, c), 3), ((c, a), 3))
    found = []
    for at, chains in enumerate((fails, passes)):
        place = tmp_path / str(at)
        place.mkdir()
        result = _profile(place, _contract("status", levels), _rows("status", chains), rule)
        entry = result.document["tables"][TABLE]["history"]["columns"]["status"]
        found.append(
            (
                [group["status"] for group in entry["initial"]["groups"]],
                [group["status"] for group in entry["transitions"]["groups"]],
            )
        )
    assert found[0] == found[1] == (["C"], ["C", "C"])


def test_withheld_level_cells_none_of_which_the_rule_protects_withhold_the_column_whole(
    tmp_path, monkeypatch
):
    # The release reads a withheld level cell as one the rule protects, or one beside it. Where a
    # document withholds level cells and none of them is protected, that reading does not hold
    # the records, so the column is withheld whole rather than released against it.
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=False)
    levels = ("ACTIVE", "CLOSED")
    a, c = levels
    chains = (((a,), 3), ((a, a), 3), ((a, c), 3), ((c, a), 3))

    def statuses(place: Path) -> Tuple[List[str], List[str]]:
        place.mkdir()
        result = _profile(place, _contract("status", levels), _rows("status", chains), rule)
        entry = result.document["tables"][TABLE]["history"]["columns"]["status"]
        return (
            [group["status"] for group in entry["initial"]["groups"]],
            [group["status"] for group in entry["transitions"]["groups"]],
        )

    assert statuses(tmp_path / "read")[0] == ["F"]
    real = history._published_facts

    def large_level_withheld(context: Any, column: Any, size: int) -> Dict[str, Any]:
        found = real(context, column, size)
        found["levels"] = [None, *found["levels"][1:]]
        return found

    monkeypatch.setattr(history, "_published_facts", large_level_withheld)
    assert statuses(tmp_path / "withheld") == (["C"], ["C", "C"])


def test_a_current_flag_still_withholds_its_column_whole(tmp_path):
    rows = _rows("status", LIBRARY)
    flagged = {"currentFlag": {"column": "status", "value": "ACTIVE"}}
    result = _profile(tmp_path, _contract("status", STATUSES, lifecycle=flagged), rows)
    entry = result.document["tables"][TABLE]["history"]["columns"]["status"]
    assert [group["status"] for group in entry["initial"]["groups"]] == ["C"]
    assert "currentFlag" in dict(result.not_measured)[f"history of {TABLE}.status"]


# -- moves the lifecycle's transitions rule out ----------------------------------------------------

#: A closed membership never moves back: every move but CLOSED to ACTIVE and to SUSPENDED is listed.
NEVER_REOPENED = {
    "transitions": [
        {"column": "status", "from": "ACTIVE", "to": "SUSPENDED"},
        {"column": "status", "from": "ACTIVE", "to": "CLOSED"},
        {"column": "status", "from": "SUSPENDED", "to": "ACTIVE"},
        {"column": "status", "from": "SUSPENDED", "to": "CLOSED"},
    ]
}
#: The moves NEVER_REOPENED rules out.
RULED_OUT = (("CLOSED", "ACTIVE"), ("CLOSED", "SUSPENDED"))
#: The library's memberships, with closed memberships that change later (a new address) and stay
#: closed: every count of the version table passes but the two moves no membership makes.
CLOSED_STAY = (*LIBRARY, (("CLOSED", "CLOSED"), 10))


def _status(result: Any) -> Dict[str, Any]:
    found: Dict[str, Any] = result.document["tables"][TABLE]["history"]["columns"]["status"]
    return found


def test_moves_the_transitions_rule_out_are_written_as_zeros_and_the_column_published(tmp_path):
    # Without the rule the two moves are zeros the default rule protects, and the column is not
    # published in full. With it they are zeros the contract states: written 0, status F, and
    # every other count of the version table passes, so both members are published whole.
    rows = _rows("status", CLOSED_STAY)
    plain = _status(_profile(tmp_path, _contract("status", STATUSES), rows))
    assert not all(history._written_in_full(plain[member]) for member in plain)
    ruled = _profile(tmp_path, _contract("status", STATUSES, lifecycle=NEVER_REOPENED), rows)
    entry = _status(ruled)
    assert all(history._written_in_full(entry[member]) for member in ("initial", "transitions"))
    groups = {group["group"]: group for group in entry["transitions"]["groups"]}
    assert groups["CLOSED"]["levelCounts"] == [0, 0, 0]
    levels = entry["transitions"]["levels"]
    assert _shown(groups["ACTIVE"])[levels.index("CLOSED")] == disclosure.round_count(40, RULE)
    assert f"history of {TABLE}.status" not in dict(ruled.not_measured)
    # the pairs are the history's structural moves (format 1-6-0), which a reader reads back
    assert sorted(map(tuple, (each.values() for each in entry["structural"]))) == sorted(RULED_OUT)
    assert ruled.document["_schemaURL"] == document.SCHEMA_URL_1_6_0
    assert _plain_url(tmp_path) != document.SCHEMA_URL_1_6_0
    from flux_stats.profile import load_profile_text

    load_profile_text(ruled.canonical.decode("utf-8"))


def _plain_url(tmp_path: Path) -> str:
    """The format a profile of the library names when its contract declares no transitions."""
    result = _profile(tmp_path, _contract("status", STATUSES), _rows("status", CLOSED_STAY))
    found: str = result.document["_schemaURL"]
    return found


def test_a_group_with_an_allowed_move_beside_a_ruled_out_one_publishes_both(tmp_path):
    # CLOSED to SUSPENDED is listed (a closed membership may be suspended again); CLOSED to
    # ACTIVE is not. The group of changes out of CLOSED holds the one listed move, published, and
    # the one ruled out, written 0.
    allowed = {
        "transitions": [
            *NEVER_REOPENED["transitions"],
            {"column": "status", "from": "CLOSED", "to": "SUSPENDED"},
        ]
    }
    rows = _rows("status", (*CLOSED_STAY, (("CLOSED", "SUSPENDED"), 12)))
    entry = _status(_profile(tmp_path, _contract("status", STATUSES, lifecycle=allowed), rows))
    closed = next(g for g in entry["transitions"]["groups"] if g["group"] == "CLOSED")
    assert closed["status"] == "F" and set(closed.get("cellStatus", ["F"])) == {"F"}
    counts = dict(zip(entry["transitions"]["levels"], closed["levelCounts"], strict=True))
    assert counts == {"ACTIVE": 0, "CLOSED": 0, "SUSPENDED": disclosure.round_count(12, RULE)}


#: Short memberships, some closed once and some closed and changed again; a few active ones close.
SHORT_CLOSING = (
    (("ACTIVE",), 12),
    (("ACTIVE", "SUSPENDED"), 10),
    (("ACTIVE", "CLOSED"), 3),
    (("CLOSED",), 40),
    (("CLOSED", "CLOSED"), 60),
    (("SUSPENDED", "ACTIVE"), 10),
)


@pytest.mark.parametrize("chains", [SHORT_CLOSING, CLOSED_STAY[:-1] + ((("CLOSED",), 3),)])
@pytest.mark.parametrize("zeros", [True, False])
@needs_audits
def test_a_reader_who_knows_the_ruled_out_moves_bounds_no_withheld_cell(tmp_path, chains, zeros):
    # A small count the release withholds with the counts that would give it back. A reader who
    # knows the contract knows the ruled-out moves are zeros; beside them it still pins no other
    # withheld cell and bounds none the rule protects below minimumCell.
    rule = replace(EXACT, zeros_disclosive=zeros)
    rows = _rows("status", chains)
    result = _profile(tmp_path, _contract("status", STATUSES, lifecycle=NEVER_REOPENED), rows, rule)
    entry = _status(result)
    levels = tuple(entry["transitions"]["levels"])  # the order the document counts them in
    ruled = [(levels.index(before), levels.index(after)) for before, after in RULED_OUT]
    bounds = _reader_bounds(entry, levels, rows, "status", ruled)
    for key, (least, largest, truth) in bounds.items():
        if key[0] == "transitions" and key[1:] in ruled:
            assert least == largest == truth == 0  # the contract's zero, known to every reader
            continue
        assert least < largest, key
        if not disclosure.check_count(truth, rule).published:
            assert largest >= rule.minimum_cell, key


def test_records_that_hold_a_move_the_transitions_rule_out_refuse_the_profile(tmp_path):
    # Fifteen memberships reopen after closing, which the contract rules out: the history cannot
    # state that move as a zero, so the profile is refused, naming the table and the column and
    # no level, move or count.
    from fluid_build.profiler import runner

    rows = _rows("status", (*CLOSED_STAY, (("ACTIVE", "CLOSED", "ACTIVE"), 15)))
    contract = _contract("status", STATUSES, lifecycle=NEVER_REOPENED)
    with pytest.raises(runner.ProfileError) as refused:
        _profile(tmp_path, contract, rows)
    assert refused.value.event == "profile_history_move_ruled_out"
    message = str(refused.value)
    assert f"{TABLE}.status" in message
    assert not any(level in message for level in STATUSES)
    assert not any(char.isdigit() for char in message)
    assert refused.value.context["written"] == "nothing"


def test_a_level_spelled_in_another_normal_form_still_names_its_move():
    # The validator reads a transition's levels in NFC; the profile matches them the same way.
    from fluid_build.forge_datamodel.semantics_builder import version_window

    composed, decomposed = "café", "café"
    window = version_window(
        {
            "entities": [
                {
                    "name": "account",
                    "type": "natural",
                    "expr": "account_id",
                    "lifecycle": {
                        "transitions": [
                            {"column": "plan", "from": decomposed, "to": "basic"},
                            {"column": "other", "from": "basic", "to": decomposed},
                        ]
                    },
                }
            ],
            "dimensions": [
                {
                    "name": "valid_from",
                    "type": "time",
                    "typeParams": {"timeGranularity": "day", "validityParams": {"isStart": True}},
                },
                {
                    "name": "valid_to",
                    "type": "time",
                    "typeParams": {"timeGranularity": "day", "validityParams": {"isEnd": True}},
                },
            ],
        }
    )
    assert window is not None
    assert window.transitions == (("plan", composed, "basic"), ("other", "basic", composed))
    column = history._Tracked("plan", (composed, "basic", "plus"), ())
    assert history._ruled_out(window, column) == frozenset({(0, 2), (1, 0), (1, 2), (2, 0), (2, 1)})
    assert history._ruled_out(window, history._Tracked("tier", ("a", "b"), ())) == frozenset()


# -- the release, against every table of a small universe ----------------------------------------


def _release(
    cells: Sequence[int], rule: disclosure.DisclosureRule, model: Any, items: Any, targets: Any
) -> List[bool]:
    """Each item as a profile releases it: whole when every count passes, else count by count."""
    if not any(cell_suppression.is_protected(each.of(cells), rule) for each in targets):
        return [True] * len(items)
    state = cell_suppression.fails(model, targets, rule)
    exempt = cell_suppression.pinned(model, targets, rule)
    assert exempt is not None
    known = cell_suppression.pinned(state, targets, rule)
    if known is None or known - exempt:  # that the table fails gives a count away: withheld whole
        return [False] * len(items)
    return cell_suppression.release(state, items, targets, exempt, rule)


def _released(cells: Sequence[int], rule: disclosure.DisclosureRule) -> Tuple[Any, ...]:
    """What a reader holds after the release of *cells*: the sums, and each item as published."""
    model, items, targets = square(cells)
    shown = _release(cells, rule, model, items, targets)
    sums = tuple(fact.low for fact in model.facts)
    return sums + tuple(cells[at] if published else None for at, published in enumerate(shown))


@pytest.mark.slow
@pytest.mark.parametrize(
    "rule",
    [
        replace(EXACT, name="threshold", minimum_cell=3, zeros_disclosive=False),
        replace(EXACT, name="zeros", minimum_cell=2, zeros_disclosive=True),
    ],
    ids=["threshold", "zeros"],
)
@needs_audits
def test_a_reader_who_knows_the_release_pins_no_protected_cell(rule):
    """Every 2 by 2 table of cells up to 5, released; the tables a document cannot tell apart.

    A reader holds the document and knows how the release decides. The tables that give one
    document are exactly those such a reader cannot tell apart: a cell they all give one value
    the rule protects is one the document gives away, unless the sums alone already did.
    """
    tables = list(itertools.product(range(6), repeat=4))
    by_document: Dict[Tuple[Any, ...], List[Tuple[int, ...]]] = {}
    for cells in tables:
        by_document.setdefault(_released(cells, rule), []).append(cells)
    published = 0
    for document, group in by_document.items():
        published += sum(value is not None for value in document[4:]) * len(group)
        if max(document[:4]) > 5:
            continue  # a table with a cell above 5, outside the universe, may give it too
        model, _, targets = square(group[0])
        exempt = cell_suppression.pinned(model, targets, rule)
        for at in range(4):
            values = {cells[at] for cells in group}
            if len(values) == 1 and not disclosure.check_count(values.pop(), rule).published:
                assert exempt is not None and at in exempt, (document, group)
    assert published > len(tables) // 2  # the release publishes cells, not only whole tables


def test_a_table_of_large_counts_is_published_whole():
    cells = (12, 15, 14, 11)
    model, items, targets = square(cells)
    assert not any(cell_suppression.is_protected(each.of(cells), RULE) for each in targets)
    assert _release(cells, RULE, model, items, targets) == [True] * 4


def test_a_release_with_no_model_of_the_table_withholds_every_item():
    _, items, targets = square((12, 15, 14, 11))
    assert cell_suppression.release((), items, targets, frozenset(), RULE) == [False] * 4


def test_a_small_cell_takes_the_cells_that_would_give_it_back():
    rule = replace(RULE, minimum_cell=10)
    model, items, targets = square((3, 12, 15, 14))
    exempt = cell_suppression.pinned(model, targets, rule)
    shown = cell_suppression.release(model, items, targets, exempt or frozenset(), rule)
    assert shown == [False, False, False, False]


def test_a_count_the_reader_knows_is_never_needed_to_hide_one():
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=False)
    Fact, Sum, Item = cell_suppression.Fact, cell_suppression.Sum, cell_suppression.Item
    # a b with a + b known to be 7: a = 2 is protected, and b = 5 would give it back
    model = cell_suppression.Model(2, (Fact(Sum((0, 1)), 7, 7),))
    items = [
        Item(Sum((at,)), value, (Fact(Sum((at,)), value, value),))
        for at, value in enumerate((2, 5))
    ]
    targets = [Sum((0,)), Sum((1,))]
    assert cell_suppression.release(model, items, targets, frozenset(), rule) == [False, False]


def test_a_count_whose_withholding_would_give_it_away_is_withheld_whatever_it_holds():
    # where one record is the only count the rule protects, a count withheld for being small
    # would be known to be 1: each count is withheld, whatever it holds
    rule = replace(EXACT, minimum_cell=2, zeros_disclosive=False)
    Fact, Sum, Item = cell_suppression.Fact, cell_suppression.Sum, cell_suppression.Item
    model = cell_suppression.Model(2, (Fact(Sum((0, 1)), 3, 3),))
    targets = [Sum((0,)), Sum((1,))]
    for a in range(4):
        values = (a, 3 - a)
        items = [
            Item(Sum((at,)), value, (Fact(Sum((at,)), value, value),))
            for at, value in enumerate(values)
        ]
        assert cell_suppression.release(model, items, targets, frozenset(), rule) == [False] * 2


def test_a_rule_that_protects_no_count_publishes_each():
    rule = replace(EXACT, minimum_cell=1, zeros_disclosive=False)
    model, items, targets = square((0, 1, 2, 3))
    assert cell_suppression.release(model, items, targets, frozenset(), rule) == [True] * 4


def test_a_count_that_rounds_to_zero_is_one_the_rule_protects():
    # under base 5 a count of 2 passes a threshold of 2 but would be written as 0
    rule = replace(RULE, name="coarse", minimum_cell=2, zeros_disclosive=False, rounding_base=5)
    Fact, Sum, Item = cell_suppression.Fact, cell_suppression.Sum, cell_suppression.Item
    assert cell_suppression.protected_range(rule) == (1, 2)
    assert cell_suppression.is_protected(2, rule) and not cell_suppression.is_protected(0, rule)
    model = cell_suppression.Model(2, (Fact(Sum((0,)), 0, 20), Fact(Sum((1,)), 0, 20)))
    targets = [Sum((0,)), Sum((1,))]
    items = []
    for at, value in enumerate((2, 12)):
        low, high = disclosure._rounding_interval(disclosure.round_count(value, rule), 5)
        items.append(Item(Sum((at,)), value, (Fact(Sum((at,)), low, high),), base=5))
    assert cell_suppression.release(model, items, targets, frozenset(), rule)[0] is False
    assert not history._passes_whole(targets, [2, 12], rule)


def test_which_withheld_level_cell_is_the_small_one_decides_nothing(tmp_path):
    # Both level cells are withheld, the small one and the one beside it, and the entities and
    # their versions are alike: a small ACTIVE in one table, a small CLOSED in the other. A reader
    # cannot tell which cell is the small one, so the release decides both alike.
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=False)
    levels = ("ACTIVE", "CLOSED")
    marked = {"endMarker": {"column": "status", "value": "CLOSED"}}
    a, c = levels
    tables = (
        (((c,), 8), ((a, c), 2)),
        (((a,), 6), ((c,), 2), ((a, a), 2)),
    )
    found = []
    for at, chains in enumerate(tables):
        place = tmp_path / str(at)
        place.mkdir()
        contract = _contract("status", levels, lifecycle=marked)
        result = _profile(place, contract, _rows("status", chains), rule)
        entry = result.document["tables"][TABLE]["history"]["columns"]["status"]
        found.append(
            [
                (group["status"], group.get("cellStatus"))
                for member in ("initial", "transitions")
                for group in entry[member]["groups"]
            ]
        )
    assert found[0] == found[1]


def test_a_reader_whose_model_holds_no_table_is_one_the_release_cannot_vouch_for():
    Fact, Sum, Item = cell_suppression.Fact, cell_suppression.Sum, cell_suppression.Item
    rule = replace(EXACT, minimum_cell=3, zeros_disclosive=False)
    model = cell_suppression.Model(2, (Fact(Sum((0,)), 0, 20), Fact(Sum((1,)), 0, 20)))
    impossible = cell_suppression.Model(2, (Fact(Sum((0,)), 5, 5), Fact(Sum((0,)), 6, 6)))
    items = [Item(Sum((at,)), 10, (Fact(Sum((at,)), 10, 10),)) for at in range(2)]
    targets = [Sum((0,)), Sum((1,))]
    assert cell_suppression.release(model, items, targets, frozenset(), rule) == [True, True]
    shown = cell_suppression.release(
        model, items, targets, frozenset(), rule, told=impossible, watch=(0, 1)
    )
    assert shown == [False, False]


def test_an_audit_stops_at_its_allowance_and_is_not_remembered():
    model, _, targets = square((3, 12, 15, 14))
    state = (model.holding(cell_suppression.Fact(cell_suppression.Sum((0,)), 1, 9)),)
    with pytest.raises(cell_suppression.Exhausted):
        cell_suppression._pins(state, targets, frozenset(), RULE, 1)
    key = cell_suppression._key("pins", state, targets, [], RULE)
    assert key not in cell_suppression._MEMO
    found, solves = cell_suppression._pins(state, targets, frozenset(), RULE)
    with pytest.raises(cell_suppression.Exhausted):  # remembered, it still needs its solves
        cell_suppression._pins(state, targets, frozenset(), RULE, solves - 1)
    assert cell_suppression._pins(state, targets, frozenset(), RULE, solves) == (found, solves)


def test_the_audits_before_the_first_count_share_the_release_s_budget():
    model, _, targets = square((3, 12, 15, 14))
    with pytest.raises(cell_suppression.Exhausted):
        cell_suppression.pinned(model, targets, RULE, [1])
    with pytest.raises(cell_suppression.Exhausted):
        cell_suppression.fails(model, targets, RULE, [1])
    with pytest.raises(cell_suppression.Exhausted):
        cell_suppression.watched(model, targets, frozenset(), RULE, [1])
    spent = cell_suppression.fresh_budget()
    cell_suppression.pinned(model, targets, RULE, spent)
    assert 0 < spent[0] < cell_suppression.MOST_SOLVES


def _chain_model(size: int) -> cell_suppression.Model:
    """*size* cells, each fact holding two neighbours to at least one together, weighed by size."""
    return cell_suppression.Model(
        size,
        tuple(
            cell_suppression.Fact(cell_suppression.Sum((at, at + 1)), 1, None)
            for at in range(size - 1)
        ),
        cell_suppression.weight_of(size),
    )


def _solves_within(model: cell_suppression.Model, budget: int) -> int:
    solver = cell_suppression._Solver(model, [budget])
    done = 0
    try:
        while True:
            solver.table(cell_suppression.Sum((0,)))
            done += 1
    except cell_suppression.Exhausted:
        return done


def test_a_solve_of_a_larger_model_takes_more_of_the_budget():
    # the budget is work, not a count of programs: a program over many cells and facts costs more
    # to solve, so a large model fails closed after fewer of them, whatever the machine
    assert cell_suppression.weight_of(4) == 1 < cell_suppression.weight_of(400)
    assert _solves_within(_chain_model(4), 40) == 40
    assert _solves_within(_chain_model(400), 40) == 40 // cell_suppression.weight_of(400)
    # and a release of heavy programs reads at most the work, of light ones at most the programs
    heavy = cell_suppression.MOST_WORK
    assert cell_suppression.fresh_budget(heavy) == [cell_suppression.MOST_WORK]
    assert cell_suppression.fresh_budget(1) == [cell_suppression.MOST_SOLVES]


def test_a_reader_of_the_document_alone_is_modelled_from_what_the_document_says():
    # the counts the release keeps from being bounded small are those a reader of the document
    # alone cannot bound so: that reader's models hold the document's facts and, per withheld
    # level cell, that it is one the rule protects; never what the release's model fixes
    table = history._VersionTable(
        first=[4, 1],
        last=[3, 2],
        pairs=[[2, 1], [0, 3]],
        from_null=[0, 0],
        to_null=[0, 0],
        outside=[2, 0],
    )
    walks = [[0, 0], [0, 0], [0, 1], [0], [1, 1, 1, 1]]
    published = {
        "levels": [(10, 10), None],
        "records": None,
        "support": True,
        "rule": EXACT,
        "longest": 4,
    }
    built = history._version_model(table, walks, frozenset(), published)
    assert built is not None
    reader, _, told, doc = built
    protected = cell_suppression.protected_range(EXACT)
    firsts = cell_suppression.Sum((0, 1))
    assert not any(f.sum == firsts and f.low == f.high == 5 for f in reader.facts)
    for model in doc:
        assert model.size == reader.size
        extra = set(model.facts) - set(reader.facts)
        assert len(extra) == 1 and (next(iter(extra)).low, next(iter(extra)).high) == protected
    assert all(model.size > reader.size for model in told)


def test_two_tables_a_document_tells_alike_are_decided_alike_whatever_their_longest_walk(
    monkeypatch,
):
    # The same counts of versions, held by entities whose longest walk is three versions or two.
    # The gate on a model's size and the budget its audits read are set by what the document
    # publishes of the entities' versions, never by the records' longest walk, so a reader who
    # cannot tell the two tables apart learns nothing from how either is decided.
    table = history._VersionTable(
        first=[1, 1],
        last=[1, 1],
        pairs=[[0, 1], [1, 0]],
        from_null=[0, 0],
        to_null=[0, 0],
        outside=[0, 0],
    )
    published = {
        "levels": [None, None],
        "records": None,
        "support": False,
        "rule": EXACT,
        "histogram": False,
        "entities": None,
        "longest": 3,
    }
    monkeypatch.setattr(cell_suppression, "MOST_CELLS", 25)

    def decided(walks: List[List[int]], bound: Optional[int]) -> Any:
        built = history._version_model(table, walks, frozenset(), {**published, "longest": bound})
        if built is None:
            return None
        reader, _, told, doc = built
        return {getattr(model, "weight", 1) for model in (reader, *told, *doc)}

    longer, shorter = [[0, 1, 0], [1]], [[0, 1], [1, 0]]
    alike = decided(longer, 3)
    assert alike is not None and alike == decided(shorter, 3)
    assert decided(longer, 7) is None and decided(shorter, 7) is None  # past the document's cap
    assert decided(longer, None) is None and decided(shorter, None) is None  # cap too large here
    # A program's weight is read from the bound too, where it is more than one.
    monkeypatch.setattr(cell_suppression, "SOLVE_SIZE", 100)
    assert decided(longer, 3) == decided(shorter, 3) == {6}


def test_a_walk_past_the_bound_withholds_the_table_whole_and_the_public_cap_bounds_the_rest(
    monkeypatch,
):
    # A document whose versionsPerEntity bounds no walk leaves the bound to the public cap: a
    # table is released count by count under it, and withheld whole with a walk past it, as with
    # a bound the document publishes.
    table = history._VersionTable(
        first=[1, 1],
        last=[1, 1],
        pairs=[[0, 1], [1, 0]],
        from_null=[0, 0],
        to_null=[0, 0],
        outside=[0, 0],
    )
    published = {
        "levels": [None, None],
        "records": None,
        "support": False,
        "rule": EXACT,
        "histogram": False,
        "entities": None,
        "longest": None,
    }
    longer, shorter = [[0, 1, 0], [1]], [[0, 1], [1, 0]]
    assert history._version_model(table, shorter, frozenset(), published) is not None
    assert history._version_model(table, longer, frozenset(), published) is not None
    monkeypatch.setattr(history, "MOST_VERSIONS", 2)
    assert history._version_model(table, shorter, frozenset(), published) is not None
    assert history._version_model(table, longer, frozenset(), published) is None
    bounded = {**published, "longest": 2}
    monkeypatch.setattr(history, "MOST_VERSIONS", 20)
    assert history._version_model(table, longer, frozenset(), bounded) is None


def _table_of(walks: List[List[int]], size: int) -> Any:
    first, last = [0] * size, [0] * size
    pairs = [[0] * size for _ in range(size)]
    for walk in walks:
        first[walk[0]] += 1
        last[walk[-1]] += 1
        for a, b in zip(walk, walk[1:], strict=False):
            pairs[a][b] += 1
    zero = [0] * size
    return history._VersionTable(first, last, pairs, zero, list(zero), list(zero))


def test_one_entity_at_twenty_versions_or_twenty_one_is_what_the_cap_decides():
    # Two tables alike but for one entity's last version, where versionsPerEntity bounds no
    # walk: at 20 versions the column is released count by count, at 21 it is withheld whole. A
    # release so tells a reader that no entity holds more than 20 versions, and nothing else of
    # the walks: 20 is the top finite edge of the ladder of versionsPerEntity, so that pins no bin
    # of it (its top bin, from 20, still holds the entity of 20 versions).
    published = {
        "levels": [None, None],
        "records": None,
        "support": False,
        "rule": EXACT,
        "histogram": False,
        "entities": None,
        "longest": None,
    }
    others = [[0], [1], [0, 1], [1, 0, 1]] * 3
    twenty = [at % 2 for at in range(20)]
    for walk, built in ((twenty, True), ([*twenty, 0], False)):
        walks = [*others, walk]
        found = history._version_model(_table_of(walks, 2), walks, frozenset(), published)
        assert (found is not None) is built


def test_the_public_cap_is_never_below_the_top_finite_edge_of_the_versions_ladder():
    # Below it, a release would tell a reader that the top bin of versionsPerEntity holds none.
    assert history.MOST_VERSIONS >= history._version_edges()[-2]


def test_the_longest_walk_a_document_tells_is_one_below_the_top_edge_it_writes():
    top = history._version_edges()[-1]
    assert history._published_longest({"bins": ["2", "3"]}) == 2
    assert history._published_longest({"bins": ["1", "3", "10"]}) == 9
    assert history._published_longest({"bins": ["1", str(top)]}) is None
    assert history._published_longest({"definition": "marginalHistogram/1"}) is None


def test_a_reader_knows_the_entities_only_as_far_as_the_document_publishes_them():
    # Two levels, three entities: (A), (A, B), (B). A history whose versionsPerEntity is withheld
    # tells a reader nothing of how many entities there are.
    table = history._VersionTable(
        first=[2, 1],
        last=[1, 2],
        pairs=[[0, 1], [0, 0]],
        from_null=[0, 0],
        to_null=[0, 0],
        outside=[0, 0],
    )
    walks = [[0], [0, 1], [1]]
    firsts = cell_suppression.Sum((0, 1))

    def entity_facts(entities: Optional[Dict[str, int]]) -> List[Any]:
        published = {
            "levels": [None, None],
            "records": None,
            "support": False,
            "rule": EXACT,
            "histogram": False,
            "entities": entities,
            "longest": 2,
        }
        built = history._version_model(table, walks, frozenset(), published)
        assert built is not None
        reader = built[0]
        return [fact for fact in reader.facts if fact.sum == firsts]

    assert entity_facts(None) == []
    band = {"min": 10, "max": 14}
    assert [(fact.low, fact.high) for fact in entity_facts(band)] == [(10, 14)]
