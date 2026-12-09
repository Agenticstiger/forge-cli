# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` names a consumer that no tier can serve, and an exposeIds that names no expose."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli.validate import _consumer_check, _consumer_findings
from fluid_build.data_rules import Finding
from fluid_build.policy import clearance
from fluid_build.schema_manager import ValidationResult
from tests.policy import _consumers

pytestmark = pytest.mark.unit


def consumer_findings(contract: Dict[str, Any]) -> List[Finding]:
    """The findings ``fluid validate`` draws for the consumers of *contract*: none below 0.7.7."""
    return _consumer_findings(contract)


def _findings(consumers: List[Dict[str, Any]]) -> List[Finding]:
    return [
        each
        for each in consumer_findings(_consumers.contract(consumers))
        if each.label.startswith("consumers[") and "distort" not in each.message
    ]


def test_the_gym_consumers_draw_one_finding_for_the_external_consumer_that_names_members():
    found = _findings(copy.deepcopy(_consumers.CONSUMERS))
    assert [(each.label, each.pointer) for each in found] == [
        ("consumers[partner_portal]", "/consumers/0/exposeIds/4")
    ]


def test_an_exposeIds_that_names_no_expose_is_an_error_at_the_entry():
    found = _findings([{"name": "front_desk", "type": "application", "exposeIds": ["dues", "dus"]}])
    assert [(each.severity, each.label, each.pointer) for each in found] == [
        ("error", "consumers[front_desk]", "/consumers/0/exposeIds/1")
    ]
    assert "'dus'" in found[0].message and "no expose of the contract" in found[0].message


def test_an_external_consumer_that_names_a_restricted_expose_is_an_error():
    found = _findings(
        [
            {
                "name": "partner_portal",
                "type": "application",
                "audience": "external",
                "clearance": "restricted",
                "exposeIds": ["clubs", "members"],
            }
        ]
    )
    assert [(each.severity, each.pointer) for each in found] == [
        ("error", "/consumers/0/exposeIds/1")
    ]
    assert "members" in found[0].message and "restricted" in found[0].message
    assert "no tier" in found[0].message


def test_an_internal_consumer_may_name_a_restricted_expose():
    assert (
        _findings(
            [
                {
                    "name": "audit_team",
                    "type": "analysis",
                    "audience": "internal",
                    "clearance": "restricted",
                    "exposeIds": ["members"],
                }
            ]
        )
        == []
    )


def test_a_consumer_that_names_no_exposes_is_not_an_error_for_a_restricted_one():
    found = _findings([{"name": "outsider", "type": "application", "audience": "external"}])
    assert [each.severity for each in found] == ["warning"]


def test_the_finding_reaches_the_validation_result_as_an_error():
    result = ValidationResult(True, [], [])
    built = _consumers.contract(
        [
            {
                "name": "partner_portal",
                "type": "application",
                "audience": "external",
                "exposeIds": ["members"],
            }
        ]
    )
    _consumer_check(result, built)
    assert any("members" in str(each) and "restricted" in str(each) for each in result.errors)


def test_a_contract_below_0_7_7_is_not_linted():
    built = _consumers.contract(
        [{"name": "front_desk", "type": "application", "exposeIds": ["nowhere"]}]
    )
    built["fluidVersion"] = "0.7.6"
    assert [each for each in consumer_findings(built) if each.label.startswith("consumers[")] == []


def test_a_name_two_consumers_carry_is_an_error_at_each_later_entry():
    found = _findings(
        [
            {"name": "partner_portal", "type": "application"},
            {"name": "front_desk", "type": "application"},
            {
                "name": "partner_portal",
                "type": "application",
                "audience": "external",
                "clearance": "internal",
            },
            {"name": "partner_portal", "type": "application"},
        ]
    )
    found = [each for each in found if each.severity == "error"]
    assert [(each.severity, each.label, each.pointer) for each in found] == [
        ("error", "consumers[partner_portal]", "/consumers/2/name"),
        ("error", "consumers[partner_portal]", "/consumers/3/name"),
    ]
    assert "more than one" in found[0].message and "partner_portal" in found[0].message


def test_the_duplicate_name_reaches_the_validation_result_as_an_error():
    result = ValidationResult(True, [], [])
    built = _consumers.contract(
        [{"name": "front_desk", "type": "application"}] * 2,
    )
    _consumer_check(result, built)
    assert any("front_desk" in str(each) and "more than one" in str(each) for each in result.errors)


def test_a_duplicate_name_below_0_7_7_is_not_linted():
    built = _consumers.contract([{"name": "front_desk", "type": "application"}] * 2)
    built["fluidVersion"] = "0.7.6"
    assert [each for each in consumer_findings(built) if each.label.startswith("consumers[")] == []


# -- a distorted tier of an expose that does not move every sensitive column -------------------


def _unmoved(consumers: List[Dict[str, Any]], built=None) -> List[Finding]:
    built = built if built is not None else _consumers.contract(consumers)
    return [each for each in consumer_findings(built) if "distort" in each.message]


def test_an_expose_with_unmoved_sensitive_columns_draws_a_warning_when_no_external_is_in_scope():
    found = _unmoved([{"name": "front_desk", "type": "application", "audience": "internal"}])
    assert [(each.severity, each.label) for each in found] == [("warning", "exposes[dues]")]
    assert "region" in found[0].message
    for moved in ("amount", "paid_on", "club"):
        assert moved not in found[0].message


def test_the_same_expose_draws_a_warning_naming_the_consumer_when_an_external_one_is_in_scope():
    found = _unmoved([{"name": "partner_portal", "type": "application", "audience": "external"}])
    assert [(each.severity, each.label) for each in found] == [
        ("warning", "consumers[partner_portal]")
    ]
    assert "partner_portal" in found[0].message
    assert "dues" in found[0].message and "region" in found[0].message
    assert "a distorted tier is refused for this consumer" in found[0].message
    assert "the coarse tier serves it" in found[0].message
    for moved in ("amount", "paid_on", "club"):
        assert moved not in found[0].message
    listed = _unmoved(
        [
            {
                "name": "partner_portal",
                "type": "application",
                "audience": "external",
                "exposeIds": ["dues"],
            }
        ]
    )
    assert [each.severity for each in listed] == ["warning"]


def test_an_external_consumer_that_does_not_list_the_expose_is_not_in_scope():
    found = _unmoved(
        [
            {
                "name": "newsletter",
                "type": "application",
                "audience": "external",
                "exposeIds": ["clubs"],
            }
        ]
    )
    assert [each.severity for each in found] == ["warning"]


def test_an_expose_whose_every_sensitive_column_is_moved_draws_no_finding():
    built = _consumers.without_region(_consumers.contract(copy.deepcopy(_consumers.CONSUMERS)))
    assert _unmoved([], built) == []


def test_an_expose_that_declares_no_distortion_rule_draws_no_finding():
    assert [
        each for each in _unmoved([]) if "members" in each.message or "lessons" in each.message
    ] == []


def test_both_findings_reach_the_validation_result_as_warnings():
    warned = ValidationResult(True, [], [])
    _consumer_check(warned, _consumers.contract([{"name": "front_desk", "type": "application"}]))
    assert any("dues" in str(each) and "region" in str(each) for each in warned.warnings)
    assert warned.is_valid
    refused = ValidationResult(True, [], [])
    _consumer_check(
        refused,
        _consumers.contract(
            [{"name": "partner_portal", "type": "application", "audience": "external"}]
        ),
    )
    assert refused.is_valid
    assert any("dues" in str(each) and "region" in str(each) for each in refused.warnings)


# -- the trigger is the distorted tier, not the consumers key ----------------------------------


def _without_consumers(built):
    built = copy.deepcopy(built)
    built.pop("consumers", None)
    return built


def test_an_expose_that_offers_a_distorted_tier_is_checked_whatever_the_consumers_key_holds():
    base = _consumers.contract([])
    for built in (
        base,
        _without_consumers(base),
        _consumers.contract([{"name": "x", "type": "ml"}]),
    ):
        found = _unmoved([], built)
        assert [(each.severity, each.label) for each in found] == [("warning", "exposes[dues]")]
        assert "region" in found[0].message


def _declares_no_distortion(built):
    built = copy.deepcopy(built)
    for expose in built["exposes"]:
        expose.get("policy", {}).pop("privacy", None)
    return built


def test_a_contract_that_offers_no_distorted_tier_draws_no_new_finding():
    for consumers in (None, [], [{"name": "x", "type": "ml"}]):
        built = _declares_no_distortion(_consumers.contract(consumers))
        if consumers is None:
            built = _declares_no_distortion(_without_consumers(_consumers.contract()))
        assert _unmoved([], built) == []


def test_strict_validation_is_unchanged_for_a_contract_that_offers_no_distorted_tier():
    for consumers in ([], [{"name": "x", "type": "ml", "audience": "internal"}]):
        built = _declares_no_distortion(_consumers.contract(consumers))
        result = ValidationResult(True, [], [])
        _consumer_check(result, built)
        assert not [each for each in result.warnings if "distort" in str(each)]
        assert result.is_valid


# -- the text names where it points and does not repeat its label ------------------------------


def test_no_finding_repeats_its_label_in_its_text():
    found = consumer_findings(_consumers.contract(copy.deepcopy(_consumers.CONSUMERS)))
    assert found
    for each in found:
        assert not each.message.startswith(each.label)
        assert each.text.count(each.label) == 1


# -- a derived column under a when, and a plan that cannot be built ----------------------------


def _invoices_with_when():
    built = _consumers.with_invoices(_consumers.contract([]), total_from="amount")
    invoices = built["exposes"][-1]["contract"]
    invoices["schema"].append({"name": "status", "type": "enum('paid', 'open')"})
    invoices["invariants"][0]["when"] = "status = 'paid'"
    built["exposes"][-1]["policy"]["classification"] = "Confidential"
    return built


def test_a_derived_column_recomputed_only_under_a_when_is_named_as_unmoved():
    found = [
        each for each in _unmoved([], _invoices_with_when()) if each.label == "exposes[invoices]"
    ]
    assert [each.severity for each in found] == ["warning"]
    assert "total" in found[0].message
    assert "recomputed only where a condition holds" in found[0].message


def test_a_plan_that_cannot_be_built_is_said_and_no_ruled_column_is_listed_as_unmoved():
    built = _consumers.contract([])
    built["exposes"][0]["policy"]["privacy"]["masking"][0]["params"] = {"factor": "x"}
    found = _unmoved([], built)
    assert [(each.severity, each.label) for each in found] == [("warning", "exposes[dues]")]
    assert "the distortion plan cannot be built" in found[0].message
    assert "no distorted tier" in found[0].message
    for ruled in ("amount", "paid_on", "club", "region"):
        assert ruled not in found[0].message


# -- an external consumer with no exposeIds beside a restricted expose -------------------------


def _shut_out(consumers):
    return [
        each
        for each in consumer_findings(_consumers.contract(consumers))
        if each.label.startswith("consumers[") and "never served" in each.message
    ]


def test_an_external_consumer_without_exposeIds_beside_a_restricted_expose_draws_a_warning():
    found = _shut_out([{"name": "partner_portal", "type": "application", "audience": "external"}])
    assert [(each.severity, each.label) for each in found] == [
        ("warning", "consumers[partner_portal]")
    ]
    assert "members" in found[0].message


def test_that_warning_is_not_drawn_for_a_listed_internal_or_unstated_consumer():
    assert (
        _shut_out([{"name": "p", "type": "ml", "audience": "external", "exposeIds": ["clubs"]}])
        == []
    )
    assert _shut_out([{"name": "p", "type": "ml", "audience": "internal"}]) == []
    assert _shut_out([{"name": "p", "type": "ml"}]) == []


# -- a restricted expose is never served by a coarse tier to an external consumer --------------


@pytest.mark.parametrize(
    "consumers",
    [
        [{"name": "partner_portal", "type": "application", "audience": "external"}],
        [
            {
                "name": "partner_portal",
                "type": "application",
                "audience": "external",
                "exposeIds": ["dues"],
            }
        ],
    ],
)
def test_no_tier_is_said_to_serve_an_external_consumer_a_restricted_expose(consumers):
    built = _consumers.contract(consumers)
    built["exposes"][0]["policy"]["classification"] = "Restricted"
    found = [
        each for each in consumer_findings(built) if "dues" in each.message or "dues" in each.label
    ]
    assert found
    for each in found:
        assert "the coarse tier serves it" not in each.message
        assert "coarse tier only" not in each.fix
    assert [each.label for each in found if "distort" in each.message] == ["exposes[dues]"]


def test_a_restricted_expose_still_draws_its_unmoved_columns_when_no_external_is_in_scope():
    built = _consumers.contract([{"name": "front_desk", "type": "application"}])
    built["exposes"][0]["policy"]["classification"] = "Restricted"
    found = _unmoved([], built)
    assert [(each.severity, each.label) for each in found] == [("warning", "exposes[dues]")]
    assert "region" in found[0].message


# -- an expose of any class that opts into a distorted tier ------------------------------------


def _internal_invoices(consumers):
    built = _invoices_with_when()
    built["exposes"][-1]["policy"]["classification"] = "Internal"
    built["consumers"] = consumers
    return built


def test_an_internal_expose_with_a_partly_moved_sensitive_column_draws_a_warning():
    built = _internal_invoices([{"name": "front_desk", "type": "application"}])
    found = [each for each in _unmoved([], built) if each.label == "exposes[invoices]"]
    assert [each.severity for each in found] == ["warning"]
    message = found[0].message
    assert "total is recomputed only where a condition holds" in message
    assert "external consumer" in message
    assert "lower" not in message and "class" not in message


def test_an_external_consumer_of_an_internal_expose_is_named_without_talk_of_lowering():
    built = _internal_invoices(
        [{"name": "partner_portal", "type": "application", "audience": "external"}]
    )
    found = [each for each in _unmoved([], built) if "invoices" in each.message]
    assert [(each.severity, each.label) for each in found] == [
        ("warning", "consumers[partner_portal]")
    ]
    assert "total" in found[0].message
    assert "lower" not in found[0].message and "class" not in found[0].message


def test_an_internal_expose_whose_sensitive_columns_all_move_draws_no_finding():
    built = _internal_invoices([{"name": "front_desk", "type": "application"}])
    built["exposes"][-1]["contract"]["invariants"][0].pop("when")
    assert [each for each in _unmoved([], built) if "invoices" in each.message] == []


def test_an_internal_expose_with_no_sensitive_column_draws_no_finding():
    built = _internal_invoices([])
    for each in built["exposes"][-1]["contract"]["schema"]:
        each.pop("sensitivity", None)
    assert [each for each in _unmoved([], built) if "invoices" in each.message] == []


# -- the coarse tier is claimed only for a consumer whose clearance it meets -------------------


def _consumer_of_totals(clearance):
    built = _consumers.with_dues_totals(when="status = 'paid'")
    built["consumers"] = [
        {
            "name": "partner_portal",
            "type": "application",
            "audience": "external",
            "clearance": clearance,
        }
    ]
    return built


def test_the_coarse_tier_is_not_said_to_serve_a_consumer_cleared_below_the_expose():
    found = [
        each
        for each in consumer_findings(_consumer_of_totals("public"))
        if each.label == "consumers[partner_portal]"
        and "distort" in each.message
        and "exposes[dues]" in each.message
    ]
    assert [each.severity for each in found] == ["warning"]
    assert "coarse" not in found[0].message
    assert "coarse" not in found[0].fix
    assert "no tier its clearance allows serves it" in found[0].message


def test_the_coarse_tier_is_still_said_to_serve_a_consumer_cleared_for_the_expose():
    found = [
        each
        for each in consumer_findings(_consumer_of_totals("internal"))
        if each.label == "consumers[partner_portal]"
        and "distort" in each.message
        and "exposes[dues]" in each.message
    ]
    assert [each.severity for each in found] == ["warning"]
    assert "the coarse tier serves it" in found[0].message


# -- a derivation that cannot be stated is named in the finding --------------------------------


@pytest.mark.parametrize("kind", ["not_plain", "not_sensitive"])
def test_a_derivation_that_cannot_be_stated_is_named_in_the_finding(kind):
    built = _consumers.with_ledger(kind)
    built["consumers"] = [{"name": "front_desk", "type": "application"}]
    findings = consumer_findings(built)
    found = [each for each in findings if each.label == "exposes[dues]"]
    assert [each.severity for each in found] == ["warning"]
    assert found[0].message.endswith(
        "; the derivation of ledger.net cannot be stated, so no derived column counts as moved"
    )
    # club and region_board hold no masking rule of their own: they warn because a derivation
    # elsewhere cannot be stated, so their summaries are not moved
    labels = {each.label for each in findings}
    assert {"exposes[club]", "exposes[region_board]"} <= labels


# -- an expose with no rule of its own whose summary reads a partly moved column ---------------


def _club_summary_under_a_condition(consumers):
    built = _consumers.with_dues_totals(board=True)
    club = built["exposes"][1]["contract"]
    club["schema"].append({"name": "open", "type": "boolean"})
    club["invariants"][0]["when"] = "open"
    built["consumers"] = consumers
    return built


def test_an_expose_with_no_rule_of_its_own_is_checked_when_its_summary_is_partly_moved():
    built = _club_summary_under_a_condition([{"name": "front_desk", "type": "application"}])
    found = [each for each in _unmoved([], built) if each.label.startswith("exposes[")]
    assert [(each.severity, each.label) for each in found] == [
        ("warning", "exposes[club]"),
        ("warning", "exposes[region_board]"),
    ]
    assert "dues_total is recomputed only where a condition holds" in found[0].message
    assert "total is derived from club.dues_total" in found[1].message


def test_an_external_consumer_is_named_for_such_an_expose():
    built = _club_summary_under_a_condition(
        [{"name": "partner_portal", "type": "application", "audience": "external"}]
    )
    found = _unmoved([], built)
    assert [each.label for each in found] == ["consumers[partner_portal]"] * 2
    assert ["exposes[club]" in each.message for each in found] == [True, False]
    assert ["exposes[region_board]" in each.message for each in found] == [False, True]


def test_a_contract_that_opts_into_no_distortion_draws_nothing_for_such_a_summary():
    built = _club_summary_under_a_condition([{"name": "front_desk", "type": "application"}])
    built["exposes"][0]["policy"]["privacy"].pop("masking")
    assert _unmoved([], built) == []


# -- the rules API does not reach the profiler, the clearance policy or the command line --------


def test_the_data_rules_lint_draws_no_consumer_finding_and_loads_no_heavy_module():
    import json
    import subprocess
    import sys

    probe = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import fluid_build.data_rules as rules\n"
        "contract = json.loads(sys.stdin.read())\n"
        "found = rules.lint_contract(contract)\n"
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('duckdb', 'cryptography')"
        " or m.startswith(('fluid_build.cli', 'fluid_build.profiler', 'fluid_build.policy',"
        " 'fluid_build.distortion')))\n"
        "print(json.dumps({'bad': bad, 'labels': [f.label for f in found]}))\n"
    )
    import fluid_build

    root = str(Path(fluid_build.__file__).resolve().parents[1])
    built = _consumers.contract(copy.deepcopy(_consumers.CONSUMERS) + [{"name": "dup"}] * 2)
    run = subprocess.run(
        [sys.executable, "-I", "-c", probe, root],
        input=json.dumps(built),
        capture_output=True,
        text=True,
        check=True,
    )
    seen = json.loads(run.stdout.strip().splitlines()[-1])
    assert seen["bad"] == []
    assert [each for each in seen["labels"] if each.startswith("consumers[")] == []


def test_an_external_consumer_that_names_an_expose_holding_a_restricted_column_is_an_error():
    built = _consumers.with_column_sensitivity()
    built["consumers"] = [
        {
            "name": "partner_portal",
            "type": "application",
            "audience": "external",
            "clearance": "restricted",
            "exposeIds": ["clubs", "pub"],
        }
    ]
    found = [each for each in consumer_findings(built) if each.label.startswith("consumers[")]
    errors = [each for each in found if each.severity == "error"]
    assert [each.pointer for each in errors] == ["/consumers/0/exposeIds/1"]
    assert "pub" in errors[0].message and "no tier" in errors[0].message


# -- the peak an unlabelled column inherits, read as the runtime reads it ---------------------


def _club_summing(level: str, consumers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The totals gym whose unlabelled ``club.dues_total`` sums a column labelled *level*."""
    built = _consumers.with_unlabelled_summary()
    for each in built["exposes"]:
        if each["exposeId"] == "dues":
            for column in each["contract"]["schema"]:
                if column["name"] in ("amount", "total"):
                    column["sensitivity"] = level
    built["consumers"] = consumers
    return built


_OUTSIDE_CLUB = [
    {
        "name": "partner_portal",
        "type": "application",
        "audience": "external",
        "clearance": "restricted",
        "exposeIds": ["club"],
    }
]


def test_an_external_consumer_naming_an_expose_whose_unlabelled_column_inherits_restricted_is_an_error():
    built = _club_summing("restricted", copy.deepcopy(_OUTSIDE_CLUB))
    decision = clearance.decide(built, clearance.consumer(built, "partner_portal"), ["club"], None)
    assert decision.event == "consumer_restricted_never_leaves"
    errors = [each for each in consumer_findings(built) if each.severity == "error"]
    assert [(each.label, each.pointer) for each in errors] == [
        ("consumers[partner_portal]", "/consumers/0/exposeIds/0")
    ]
    assert "club" in errors[0].message and "no tier" in errors[0].message


def test_the_same_contract_passes_when_the_source_is_not_restricted():
    built = _club_summing("confidential", copy.deepcopy(_OUTSIDE_CLUB))
    assert [each for each in consumer_findings(built) if each.severity == "error"] == []


def test_an_external_consumer_that_lists_no_exposeIds_is_warned_of_such_an_expose():
    built = _club_summing("restricted", [{**_OUTSIDE_CLUB[0]}])
    built["consumers"][0].pop("exposeIds")
    found = [each for each in consumer_findings(built) if each.label == "consumers[partner_portal]"]
    assert [each.severity for each in found] == ["warning"]
    assert "club" in found[0].message


def test_an_internal_consumer_may_name_such_an_expose():
    built = _club_summing("restricted", [{**_OUTSIDE_CLUB[0], "audience": "internal"}])
    assert [each for each in consumer_findings(built) if each.severity == "error"] == []


# -- a peak that cannot be read keeps the table's own restricted column -----------------------


def _peaks_unreadable(monkeypatch):
    def refuse(contract, expose_ids):
        raise clearance.ClearanceError(
            "consumer_derivation_unreadable", "the contract's model cannot be built"
        )

    monkeypatch.setattr(clearance, "peaks", refuse)


def _outside_notes():
    built = _consumers.with_column_sensitivity()
    built["consumers"] = [
        {
            "name": "partner_portal",
            "type": "application",
            "audience": "external",
            "clearance": "restricted",
            "exposeIds": ["notes"],
        }
    ]
    return built


def test_a_table_with_a_restricted_column_of_its_own_is_still_named_when_peaks_cannot_be_read(
    monkeypatch,
):
    # the contract's model cannot be built, so the peaks cannot be read; the table's own
    # restricted column is still read, as it was before peaks existed
    # (a model that cannot be built is not reachable from a contract: build() holds for every
    # mutation of the gym tried, so peaks is made to refuse instead)
    _peaks_unreadable(monkeypatch)
    errors = [each for each in consumer_findings(_outside_notes()) if each.severity == "error"]
    assert [(each.label, each.pointer) for each in errors] == [
        ("consumers[partner_portal]", "/consumers/0/exposeIds/0")
    ]
    assert "notes" in errors[0].message and "no tier" in errors[0].message


def test_a_table_with_no_restricted_column_is_not_named_when_peaks_cannot_be_read(monkeypatch):
    _peaks_unreadable(monkeypatch)
    built = _outside_notes()
    built["consumers"][0]["exposeIds"] = ["clubs"]
    assert [each for each in consumer_findings(built) if each.severity == "error"] == []


def test_a_sensitivity_that_cannot_be_read_does_not_stop_the_check_when_peaks_cannot_be_read(
    monkeypatch,
):
    _peaks_unreadable(monkeypatch)
    built = _outside_notes()
    built["exposes"][0]["contract"]["schema"][0]["sensitivity"] = "bogus"
    consumer_findings(built)


def test_the_warning_for_a_table_a_distorted_tier_does_not_lower_speaks_of_its_peak():
    found = [
        each for each in _unmoved([], _invoices_with_when()) if each.label == "exposes[invoices]"
    ]
    assert [each.severity for each in found] == ["warning"]
    message = found[0].message
    assert "so a distorted tier of it does not lower its peak" in message
    assert "its class" not in message
