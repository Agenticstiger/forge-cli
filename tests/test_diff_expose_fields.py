# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid diff --baseline``: an expose's version, its ``qos`` and its quality rules.

A new version that bumps an expose's major version, loosens its service levels
and deletes a quality rule was reported as "No changes detected", and the
impact report agreed. Each of those changes is now classified, a value that
cannot be compared is reported as changed rather than dropped, and every other
expose field is either compared or named as not compared: the last test walks
the bundled schemas so a new field cannot go unreported.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.api.changelog import compare_contracts
from fluid_build.api.changelog_types import Change, ChangelogReport
from tests.test_diff_changelog import _cli_diff_baseline

pytestmark = pytest.mark.unit

SCHEMAS = Path(__file__).resolve().parents[1] / "fluid_build" / "schemas"


def _loans() -> Dict[str, Any]:
    """A library's loans product: one expose with a version, service levels and a rule."""
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library Loans",
        "domain": "Library",
        "metadata": {"owner": {"team": "library-team"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "version": "1.4.0",
                "qos": {"availability": "99.9%", "freshnessSLO": "PT1H"},
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "data/loans.parquet"},
                },
                "contract": {
                    "schema": [{"name": "loan_id", "type": "VARCHAR", "required": True}],
                    "dq": {
                        "rules": [
                            {
                                "id": "loan_id_unique",
                                "type": "uniqueness",
                                "selector": "loan_id",
                                "severity": "error",
                            }
                        ]
                    },
                },
            }
        ],
    }


def _expose(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["exposes"][0]


def _changes(report: ChangelogReport) -> List[Change]:
    """Every change but the line on the version beside a breaking one, which
    ``tests/test_diff_version_moved.py`` holds."""
    found = [*report.breaking, *report.non_breaking, *report.info]
    return [c for c in found if c.kind != "version_not_bumped"]


def _only(report: ChangelogReport) -> Change:
    changes = _changes(report)
    assert len(changes) == 1, [(c.kind, c.path) for c in changes]
    return changes[0]


def _diff(edit, *, base_edit=None, validate: bool = True) -> ChangelogReport:
    old = _loans()
    if base_edit is not None:
        base_edit(old)
    new = copy.deepcopy(old)
    edit(new)
    return compare_contracts(old, new, validate=validate)


# ── the reported case ─────────────────────────────────────────────────────────


def _the_reported_change(contract: Dict[str, Any]) -> None:
    expose = _expose(contract)
    expose["version"] = "2.0.0"
    expose["qos"] = {"availability": "95%", "freshnessSLO": "P1D"}
    del expose["contract"]["dq"]


def test_the_reported_change_is_no_longer_empty() -> None:
    report = _diff(_the_reported_change)
    found = sorted((c.severity, c.kind, c.path) for c in _changes(report))
    assert found == [
        ("breaking", "qos_weakened", "exposes[0].qos.availability"),
        ("breaking", "qos_weakened", "exposes[0].qos.freshnessSLO"),
        ("breaking", "quality_rule_removed", "exposes[0].contract.dq.rules.loan_id_unique"),
        ("info", "expose_major_version_bumped", "exposes[0].version"),
    ]


def test_the_gate_fails_on_the_reported_change(tmp_path) -> None:
    old = _loans()
    new = copy.deepcopy(old)
    _the_reported_change(new)
    rc, document = _cli_diff_baseline(tmp_path, old, new, fail_on_breaking=True)
    assert rc == 1
    assert document["summary"] == {"breaking": 3, "non_breaking": 0, "info": 1, "total": 4}


def test_the_impact_report_sees_the_reported_change() -> None:
    from fluid_build.api.impact import build_impact

    old = _loans()
    new = copy.deepcopy(old)
    _the_reported_change(new)
    impact = build_impact(old, new, compare_contracts(old, new), consumers={"items": []})
    interface = impact["consumer_interface"]
    assert interface["status"] == "breaking"
    assert {c["path"] for c in interface["changes"]} == {
        "exposes[0].qos.availability",
        "exposes[0].qos.freshnessSLO",
        "exposes[0].contract.dq.rules.loan_id_unique",
        "exposes[0].version",
    }
    assert all(c["expose_id"] == "loans" for c in interface["changes"])
    assert impact["documentation_only"] is False


# ── version ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "before, after, kind",
    [
        ("1.4.0", "1.5.0", "expose_version_changed"),
        ("1.4.0", "1.4.1", "expose_version_changed"),
        ("1.4.0", "2.0.0", "expose_major_version_bumped"),
        ("0.9.0", "1.0.0", "expose_major_version_bumped"),
        ("1.4.0", "2.0.0-rc.1", "expose_major_version_bumped"),
        ("2.0.0", "1.9.0", "expose_version_changed"),
        ("1.4.0", "1.4.0+build.7", "expose_version_changed"),
        (None, "1.0.0", "expose_version_changed"),
        ("1.0.0", None, "expose_version_changed"),
    ],
)
def test_a_version_change_is_info_and_a_major_bump_has_its_own_kind(before, after, kind) -> None:
    def put(contract: Dict[str, Any], value: Optional[str]) -> None:
        _expose(contract).pop("version", None)
        if value is not None:
            _expose(contract)["version"] = value

    change = _only(_diff(lambda c: put(c, after), base_edit=lambda c: put(c, before)))
    assert (change.kind, change.severity, change.path) == (kind, "info", "exposes[0].version")
    assert (change.before, change.after) == (before, after)
    assert "'loans'" in change.description


def test_a_major_bump_says_what_it_tells_consumers() -> None:
    change = _only(_diff(lambda c: _expose(c).update(version="2.0.0")))
    assert "major" in change.description
    assert "1.4.0" in change.description and "2.0.0" in change.description


def test_a_version_that_is_not_semantic_is_reported_as_not_compared() -> None:
    change = _only(_diff(lambda c: _expose(c).update(version="v2"), validate=False))
    assert (change.kind, change.severity) == ("expose_version_changed", "info")
    assert "not compared" in change.description


# ── qos ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "field, before, after, kind, severity",
    [
        ("availability", "99.9%", "95%", "qos_weakened", "breaking"),
        ("availability", "95%", "99.9%", "qos_strengthened", "non_breaking"),
        ("freshnessSLO", "PT1H", "P1D", "qos_weakened", "breaking"),
        ("freshnessSLO", "P1D", "PT15M", "qos_strengthened", "non_breaking"),
        ("latencyP95", "PT1S", "PT5S", "qos_weakened", "breaking"),
        ("latencyP95", "PT5S", "PT2S", "qos_strengthened", "non_breaking"),
        ("completenessTarget", 0.99, 0.9, "qos_weakened", "breaking"),
        ("completenessTarget", 0.9, 1, "qos_strengthened", "non_breaking"),
        ("errorBudget", 0.01, 0.05, "qos_weakened", "breaking"),
        ("errorBudget", 0.05, 0, "qos_strengthened", "non_breaking"),
        ("errorBudget", None, 0.01, "qos_added", "non_breaking"),
        ("latencyP95", "PT1S", None, "qos_removed", "breaking"),
        ("dataLossSLO", "0 rows", "10 rows", "qos_changed_not_compared", "info"),
        ("dataLossSLO", None, "0 rows", "qos_added", "non_breaking"),
        ("dataLossSLO", "0 rows", None, "qos_removed", "breaking"),
        # Weeks, months and years are valid durations the parser does not take.
        ("freshnessSLO", "PT1H", "P1W", "qos_changed_not_compared", "info"),
        ("freshnessSLO", "P1M", "PT1H", "qos_changed_not_compared", "info"),
    ],
)
def test_a_service_level_is_compared_by_direction(field, before, after, kind, severity) -> None:
    def put(contract: Dict[str, Any], value: Any) -> None:
        qos = _expose(contract)["qos"]
        qos.pop(field, None)
        if value is not None:
            qos[field] = value

    change = _only(_diff(lambda c: put(c, after), base_edit=lambda c: put(c, before)))
    assert (change.kind, change.severity, change.path) == (
        kind,
        severity,
        f"exposes[0].qos.{field}",
    )
    assert (change.before, change.after) == (before, after)
    assert "'loans'" in change.description


def test_the_whole_qos_block_removed_is_each_level_removed() -> None:
    report = _diff(lambda c: _expose(c).pop("qos"))
    assert sorted((c.kind, c.path) for c in _changes(report)) == [
        ("qos_removed", "exposes[0].qos.availability"),
        ("qos_removed", "exposes[0].qos.freshnessSLO"),
    ]


def test_the_same_duration_written_another_way_is_no_change() -> None:
    assert _diff(lambda c: _expose(c)["qos"].update(freshnessSLO="PT60M")).total == 0


@pytest.mark.parametrize(
    "field, value",
    [
        ("availability", "high"),
        ("availability", 99.9),
        ("availability", True),
        ("availability", ["99%"]),
        ("completenessTarget", float("nan")),
        ("completenessTarget", True),
        ("freshnessSLO", 3600),
    ],
)
def test_a_service_level_that_cannot_be_read_is_changed_not_compared(field, value) -> None:
    def put(contract: Dict[str, Any], v: Any) -> None:
        _expose(contract)["qos"][field] = v

    before = {"availability": "99.9%", "completenessTarget": 0.99, "freshnessSLO": "PT1H"}[field]
    change = _only(
        _diff(lambda c: put(c, value), base_edit=lambda c: put(c, before), validate=False)
    )
    assert (change.kind, change.severity) == ("qos_changed_not_compared", "info")
    assert "not compared" in change.description


# ── quality rules ─────────────────────────────────────────────────────────────


def _dq_rule(rule_id: str = "loan_id_unique", severity: str = "error") -> Dict[str, Any]:
    return {"id": rule_id, "type": "uniqueness", "selector": "loan_id", "severity": severity}


def test_a_rule_added_is_non_breaking() -> None:
    def add(contract: Dict[str, Any]) -> None:
        _expose(contract)["contract"]["dq"]["rules"].append(
            {
                "id": "loan_id_present",
                "type": "completeness",
                "selector": "loan_id",
                "severity": "warn",
            }
        )

    change = _only(_diff(add))
    assert (change.kind, change.severity) == ("quality_rule_added", "non_breaking")
    assert change.path == "exposes[0].contract.dq.rules.loan_id_present"
    assert change.before is None and change.after["id"] == "loan_id_present"


def test_a_renamed_rule_is_one_removed_and_one_added() -> None:
    report = _diff(lambda c: _expose(c)["contract"]["dq"].update(rules=[_dq_rule("loan_id_once")]))
    assert sorted((c.kind, c.path) for c in _changes(report)) == [
        ("quality_rule_added", "exposes[0].contract.dq.rules.loan_id_once"),
        ("quality_rule_removed", "exposes[0].contract.dq.rules.loan_id_unique"),
    ]


def test_reordered_rules_are_no_change() -> None:
    def two(contract: Dict[str, Any]) -> None:
        _expose(contract)["contract"]["dq"]["rules"] = [_dq_rule("a"), _dq_rule("b")]

    def swapped(contract: Dict[str, Any]) -> None:
        _expose(contract)["contract"]["dq"]["rules"] = [_dq_rule("b"), _dq_rule("a")]

    assert _diff(swapped, base_edit=two).total == 0


def test_an_escalated_rule_is_reported_once_as_before() -> None:
    report = _diff(
        lambda c: _expose(c)["contract"]["dq"].update(rules=[_dq_rule(severity="critical")]),
        base_edit=lambda c: _expose(c)["contract"]["dq"].update(rules=[_dq_rule(severity="warn")]),
    )
    assert [c.kind for c in _changes(report)] == ["quality_severity_escalated"]


def test_an_inline_quality_rule_removed_and_added() -> None:
    def inline(name: str):
        def put(contract: Dict[str, Any]) -> None:
            _expose(contract)["contract"]["quality"] = [
                {"rule": name, "expression": "loan_id IS NOT NULL", "severity": "error"}
            ]

        return put

    report = _diff(inline("has_id"), base_edit=inline("loan_present"))
    assert sorted((c.kind, c.severity, c.path) for c in _changes(report)) == [
        ("quality_rule_added", "non_breaking", "exposes[0].contract.quality.has_id"),
        ("quality_rule_removed", "breaking", "exposes[0].contract.quality.loan_present"),
    ]


def test_a_column_rule_removed_is_breaking_and_added_is_not() -> None:
    def column_rules(*rules: Dict[str, Any]):
        def put(contract: Dict[str, Any]) -> None:
            _expose(contract)["contract"]["schema"][0]["quality"] = list(rules)

        return put

    named = {"id": "no_nulls", "metric": "nullValues", "mustBe": 0, "severity": "error"}
    unnamed = {"type": "library", "metric": "duplicateValues", "mustBe": 0}
    report = _diff(column_rules(unnamed), base_edit=column_rules(named))
    assert sorted((c.kind, c.severity, c.path) for c in _changes(report)) == [
        (
            "quality_rule_added",
            "non_breaking",
            "exposes[0].contract.schema.loan_id.quality.library duplicateValues",
        ),
        ("quality_rule_removed", "breaking", "exposes[0].contract.schema.loan_id.quality.no_nulls"),
    ]


def test_an_unnamed_rule_kept_as_it_was_is_no_change() -> None:
    def put(contract: Dict[str, Any]) -> None:
        _expose(contract)["contract"]["schema"][0]["quality"] = [
            {"type": "sql", "query": "SELECT COUNT(*) FROM loans", "mustBeGreaterThan": 0}
        ]

    assert _diff(put, base_edit=put).total == 0


def test_a_removed_column_takes_its_rules_without_a_second_report() -> None:
    def two_columns(contract: Dict[str, Any]) -> None:
        _expose(contract)["contract"]["schema"].append(
            {"name": "due", "type": "DATE", "quality": [{"id": "due_set", "metric": "nullValues"}]}
        )

    def one_column(contract: Dict[str, Any]) -> None:
        _expose(contract)["contract"]["schema"] = _expose(contract)["contract"]["schema"][:1]

    two = _loans()
    two_columns(two)
    one = copy.deepcopy(two)
    one_column(one)
    kinds = [c.kind for c in _changes(compare_contracts(two, one))]
    assert "quality_rule_removed" not in kinds and "column_removed" in kinds


# ── a name is not unique, and a rule is more than its name ────────────────────


def _dq(*rules: Dict[str, Any]):
    def put(contract: Dict[str, Any]) -> None:
        _expose(contract)["contract"]["dq"]["rules"] = list(rules)

    return put


def test_one_of_two_rules_with_the_same_id_removed_is_not_dropped() -> None:
    two = _dq(_dq_rule("r") | {"selector": "a"}, _dq_rule("r") | {"selector": "b"})
    one = _dq(_dq_rule("r") | {"selector": "a"})
    change = _only(_diff(one, base_edit=two))
    assert (change.kind, change.severity) == ("quality_rule_removed", "breaking")
    assert change.before["selector"] == "b"


def test_one_of_two_unnamed_column_rules_of_one_kind_removed_is_not_dropped() -> None:
    def rules(*queries: str):
        def put(contract: Dict[str, Any]) -> None:
            _expose(contract)["contract"]["schema"][0]["quality"] = [
                {"type": "sql", "query": q} for q in queries
            ]

        return put

    change = _only(_diff(rules("select 1"), base_edit=rules("select 1", "select 2")))
    assert (change.kind, change.severity) == ("quality_rule_removed", "breaking")
    assert change.before["query"] == "select 2"
    added = _only(_diff(rules("select 1", "select 2"), base_edit=rules("select 1")))
    assert (added.kind, added.severity) == ("quality_rule_added", "non_breaking")


@pytest.mark.parametrize(
    "before, after",
    [
        ({"threshold": 0.99}, {"threshold": 0.1}),
        ({"selector": "loan_id"}, {"selector": "due_date"}),
    ],
)
def test_a_rule_that_says_something_else_under_the_same_id_is_changed_not_compared(
    before, after
) -> None:
    change = _only(_diff(_dq(_dq_rule() | after), base_edit=_dq(_dq_rule() | before)))
    assert (change.kind, change.severity) == ("quality_rule_changed", "info")
    assert "not compared" in change.description
    assert change.path == "exposes[0].contract.dq.rules.loan_id_unique"


@pytest.mark.parametrize(
    "edit",
    [
        {"severity": "info"},
        {"description": "Each loan id appears once."},
    ],
)
def test_a_severity_fall_or_a_prose_edit_of_a_rule_is_no_change(edit) -> None:
    assert _diff(_dq(_dq_rule() | edit), base_edit=_dq(_dq_rule())).total == 0


# ── values nothing can order, write or hold ───────────────────────────────────


def test_a_major_version_of_thousands_of_digits_is_compared() -> None:
    huge = "1" * 5000 + ".0.0"
    change = _only(_diff(lambda c: _expose(c).update(version=huge)))
    assert change.kind == "expose_major_version_bumped"
    assert _only(
        _diff(
            lambda c: _expose(c).update(version="2" + "0" * 5000 + ".0.0"),
            base_edit=lambda c: _expose(c).update(version=huge),
        )
    ).kind == ("expose_major_version_bumped")
    assert (
        _only(
            _diff(
                lambda c: _expose(c).update(version=huge + ".1".replace(".1", "")),
                base_edit=lambda c: _expose(c).update(version="1" * 5001 + ".0.0"),
            )
        ).kind
        == "expose_version_changed"
    )


@pytest.mark.parametrize(
    "rule",
    [
        {1: "a", "b": 2},
        {None: 1, "a": 2},
        {__import__("datetime").date(2020, 1, 1): "a"},
        {b"ab": 1},
    ],
)
def test_an_unnamed_rule_whose_keys_cannot_be_sorted_is_still_reported(rule) -> None:
    def put(contract: Dict[str, Any], value: Any) -> None:
        _expose(contract)["contract"]["schema"][0]["quality"] = value

    change = _only(_diff(lambda c: put(c, [rule]), base_edit=lambda c: put(c, []), validate=False))
    assert (change.kind, change.severity) == ("quality_rule_added", "non_breaking")


def test_a_rule_nested_past_the_recursion_limit_does_not_raise() -> None:
    deep: Any = "x"
    for _ in range(3000):
        deep = {"k": deep}

    def put(contract: Dict[str, Any], value: Any) -> None:
        _expose(contract)["contract"]["schema"][0]["quality"] = value

    report = _diff(
        lambda c: put(c, [{"metric": deep}]), base_edit=lambda c: put(c, []), validate=False
    )
    assert [c.kind for c in _changes(report)] == ["quality_rule_added"]


def test_an_integer_beyond_any_float_is_changed_not_compared() -> None:
    change = _only(
        _diff(
            lambda c: _expose(c)["qos"].update(errorBudget=10**400),
            base_edit=lambda c: _expose(c)["qos"].update(errorBudget=1),
            validate=False,
        )
    )
    assert change.kind == "qos_changed_not_compared"


@pytest.mark.parametrize("field", ["completenessTarget", "errorBudget"])
def test_a_boolean_is_not_the_number_it_equals(field) -> None:
    change = _only(
        _diff(
            lambda c: _expose(c)["qos"].update({field: True}),
            base_edit=lambda c: _expose(c)["qos"].update({field: 1}),
            validate=False,
        )
    )
    assert change.kind == "qos_changed_not_compared"


@pytest.mark.parametrize(
    "edit",
    [
        lambda e: e.update(title="Loans, renamed"),
        lambda e: e.update(docs={"homepage": "https://library.example/loans-v2"}),
    ],
)
def test_a_changed_title_or_docs_is_documentation_only_in_the_impact_report(edit) -> None:
    from fluid_build.api.impact import build_impact

    old = _loans()
    _expose(old).update(title="Loans", docs={"homepage": "https://library.example/loans"})
    new = copy.deepcopy(old)
    edit(_expose(new))
    impact = build_impact(old, new, compare_contracts(old, new), consumers={"items": []})
    assert impact["consumer_interface"]["status"] == "unchanged"
    assert impact["documentation_only"] is True


# ── fields the diff does not compare ──────────────────────────────────────────


@pytest.mark.parametrize(
    "edit, field",
    [
        (lambda e: e.update(kind="view"), "kind"),
        (lambda e: e.update(title="Loans"), "title"),
        (lambda e: e["binding"]["location"].update(path="data/loans_v2.parquet"), "binding"),
        (
            lambda e: e["contract"].update(guarantees={"compatibility": "backward"}),
            "contract.guarantees",
        ),
        (
            lambda e: e["contract"]["dq"].update(monitoring={"enabled": False}),
            "contract.dq.monitoring",
        ),
        (lambda e: e["qos"].update(tags=["gold"]), "qos.tags"),
    ],
)
def test_a_field_that_is_not_compared_is_still_reported_as_changed(edit, field) -> None:
    change = _only(_diff(lambda c: edit(_expose(c))))
    assert (change.kind, change.severity) == ("expose_field_not_compared", "info")
    assert change.path == f"exposes[0].{field}"
    assert "not compared" in change.description and "'loans'" in change.description


def test_a_binding_note_is_governance_in_the_impact_report() -> None:
    from fluid_build.api.impact import build_impact

    old = _loans()
    new = copy.deepcopy(old)
    _expose(new)["binding"]["location"]["path"] = "data/loans_v2.parquet"
    impact = build_impact(old, new, compare_contracts(old, new), consumers={"items": []})
    assert impact["consumer_interface"]["status"] == "unchanged"
    assert [c["path"] for c in impact["governance_and_target"]["policy"]] == ["exposes[0].binding"]


def test_an_expose_description_note_is_documentation_in_the_impact_report() -> None:
    from fluid_build.api.impact import build_impact

    old = _loans()
    new = copy.deepcopy(old)
    _expose(new)["description"] = "One row per loan."
    report = compare_contracts(old, new)
    assert [c.path for c in _changes(report)] == ["exposes[0].description"]
    impact = build_impact(old, new, report, consumers={"items": []})
    assert impact["consumer_interface"]["status"] == "unchanged"
    assert impact["documentation_only"] is True


def test_an_unchanged_contract_reports_nothing() -> None:
    assert _diff(lambda c: None).total == 0


# ── every field the schema allows is compared or named ────────────────────────


def _resolve(node: Dict[str, Any], defs: Dict[str, Any]) -> Dict[str, Any]:
    ref = node.get("$ref", "")
    return defs[ref.rsplit("/", 1)[1]] if ref.startswith("#/$defs/") else node


def _field_paths(schema_file: Path) -> List[str]:
    """Every expose field path the registry must name, for one bundled schema version.

    Descends into a field the registry lists key by key (``EachKey``), and stops at
    any other: its keys are the business of the comparator, or of nobody.
    """
    from fluid_build.api.changelog_expose_rules import EXPOSE_FIELDS, EachKey

    defs = json.loads(schema_file.read_text(encoding="utf-8"))["$defs"]
    paths: List[str] = []

    def walk(node: Dict[str, Any], prefix: str) -> None:
        for key, child in sorted(_resolve(node, defs).get("properties", {}).items()):
            path = f"{prefix}{key}"
            paths.append(path)
            if isinstance(EXPOSE_FIELDS.get(path), EachKey):
                walk(child, f"{path}.")

    walk(defs["expose"], "")
    return paths


_SCHEMA_FILES = sorted(SCHEMAS.glob("fluid-schema-*.json"))


def test_the_bundled_schemas_are_found() -> None:
    assert len(_SCHEMA_FILES) >= 7, _SCHEMA_FILES


@pytest.mark.parametrize("schema_file", _SCHEMA_FILES, ids=lambda p: p.name)
def test_every_expose_field_is_compared_or_named_as_not_compared(schema_file: Path) -> None:
    from fluid_build.api.changelog_expose_rules import EXPOSE_FIELDS

    missing = [path for path in _field_paths(schema_file) if path not in EXPOSE_FIELDS]
    assert not missing, (
        f"{schema_file.name} allows expose fields the version diff neither compares nor "
        f"names: {missing}. Add a comparator, or a NotCompared entry saying why, to "
        "EXPOSE_FIELDS in fluid_build/api/changelog_expose_rules.py"
    )


def test_every_entry_names_a_field_some_schema_allows() -> None:
    from fluid_build.api.changelog_expose_rules import EXPOSE_FIELDS

    allowed = {path for schema_file in _SCHEMA_FILES for path in _field_paths(schema_file)}
    assert sorted(set(EXPOSE_FIELDS) - allowed) == []


def test_every_entry_says_what_compares_it_or_why_nothing_does() -> None:
    import importlib

    from fluid_build.api.changelog_expose_rules import (
        EXPOSE_FIELDS,
        Compared,
        EachKey,
        NotCompared,
    )

    for path, entry in EXPOSE_FIELDS.items():
        if isinstance(entry, NotCompared):
            assert entry.why.strip(), path
        elif isinstance(entry, Compared):
            assert entry.by, path
            for dotted in entry.by:
                module, name = dotted.rsplit(".", 1)
                found = getattr(importlib.import_module(f"fluid_build.api.{module}"), name, None)
                assert callable(found), f"{path}: {dotted} is not a function"
        else:
            assert isinstance(entry, EachKey), (path, entry)


def test_the_completeness_check_fails_on_a_field_nobody_named(monkeypatch) -> None:
    """The guard itself: a field missing from the registry is caught, not passed over."""
    import fluid_build.api.changelog_expose_rules as rules

    trimmed = {k: v for k, v in rules.EXPOSE_FIELDS.items() if k != "qos.errorBudget"}
    monkeypatch.setattr(rules, "EXPOSE_FIELDS", trimmed)
    with pytest.raises(AssertionError, match="qos.errorBudget"):
        test_every_expose_field_is_compared_or_named_as_not_compared(_SCHEMA_FILES[-1])


@pytest.mark.parametrize("schema_file", _SCHEMA_FILES, ids=lambda p: p.name)
def test_the_version_pattern_is_the_schemas_own(schema_file: Path) -> None:
    from fluid_build.api.changelog_expose_rules import SEMVER_PATTERN

    defs = json.loads(schema_file.read_text(encoding="utf-8"))["$defs"]
    # 0.8.0 writes the same pattern with ASCII classes and plain groups.
    spelled = defs["semver"]["pattern"].replace("[1-9][0-9]*", r"[1-9]\d*")
    assert spelled.replace("(-", "(?:-").replace(r"(\+", r"(?:\+") == SEMVER_PATTERN


def test_title_and_docs_deeper_in_a_contract_are_not_prose() -> None:
    from fluid_build.api.impact import build_impact

    old = _loans()
    old["builds"] = [{"id": "b1", "properties": {"title": "nightly"}}]
    new = copy.deepcopy(old)
    _expose(new)["description"] = "One row per loan."
    new["builds"][0]["properties"]["title"] = "hourly"
    impact = build_impact(
        old, new, compare_contracts(old, new, validate=False), consumers={"items": []}
    )
    assert impact["documentation_only"] is False


def test_a_changed_tag_is_governance_in_the_impact_report() -> None:
    from fluid_build.api.impact import build_impact

    old = _loans()
    new = copy.deepcopy(old)
    _expose(new)["qos"]["tags"] = ["gold"]
    _expose(new)["tags"] = ["loans"]
    impact = build_impact(old, new, compare_contracts(old, new), consumers={"items": []})
    assert impact["consumer_interface"]["status"] == "unchanged"
    assert sorted(c["path"] for c in impact["governance_and_target"]["policy"]) == [
        "exposes[0].qos.tags",
        "exposes[0].tags",
    ]


def test_a_version_with_non_ascii_digits_is_not_a_semantic_version() -> None:
    change = _only(_diff(lambda c: _expose(c).update(version="1\u0665.0.0"), validate=False))
    assert change.kind == "expose_version_changed"
    assert "not compared" in change.description


def test_a_version_with_a_final_newline_is_not_a_semantic_version() -> None:
    # A block scalar in YAML ends in a newline; the schema's pattern ends in ``$``, which
    # matches before one, so the version must be read as a whole.
    change = _only(_diff(lambda c: _expose(c).update(version="2.0.0\n"), validate=False))
    assert change.kind == "expose_version_changed"
    assert "not compared" in change.description


def test_one_and_one_point_zero_are_the_same_service_level() -> None:
    def put(value: Any):
        return lambda c: _expose(c)["qos"].update(completenessTarget=value, dataLossSLO="0 rows")

    assert _diff(put(1.0), base_edit=put(1), validate=False).total == 0
