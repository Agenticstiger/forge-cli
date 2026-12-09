# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``util/dq_checks.py``: a contract's DQ rules read once, as checks or refusals.

The module docstring is the spec. Shapes follow the industry packs' contracts (FLUID 0.7.6):
pipe-separated enums, comma-separated completeness selectors, ``labels.references`` keys.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.providers.quality_engine import value_domain
from fluid_build.util.dq_checks import (
    Reference,
    read_rules,
)

pytestmark = [pytest.mark.unit]

COLUMNS: List[Dict[str, Any]] = [
    {"name": "tenancy_id", "type": "STRING", "required": True},
    {
        "name": "site_id",
        "type": "STRING",
        "labels": {"references": "bronze.asset.site_master_v1.site_id"},
    },
    {
        "name": "tenant_operator",
        "type": "STRING",
        "validationRules": [{"type": "enum", "constraint": "ZAIN | OOREDOO | ISP"}],
    },
    {
        "name": "country_code",
        "type": "STRING",
        "validationRules": [{"type": "regex", "constraint": "^[A-Z]{2}$"}],
    },
    {
        "name": "grid_kwh",
        "type": "DECIMAL(12,3)",
        "validationRules": [{"type": "range", "constraint": ">= 0"}],
    },
    {"name": "antenna_count", "type": "INTEGER"},
    {"name": "_ingested_at", "type": "TIMESTAMP"},
    {"name": "snapshot_date", "type": "DATE"},
]
CONSUMES = [{"productId": "bronze.asset.site_master_v1", "exposeId": "site_master"}]


def _contract(*rules: Dict[str, Any], consumes: Optional[list] = None) -> Dict[str, Any]:
    return {
        "id": "silver.commercial.active_tenancy_v1",
        "consumes": CONSUMES if consumes is None else consumes,
        "exposes": [
            {
                "exposeId": "active_tenancy",
                "contract": {"schema": COLUMNS, "dq": {"rules": list(rules)}},
            }
        ],
    }


def _read(*rules: Dict[str, Any], **kwargs: Any):
    contract = _contract(*rules, **kwargs)
    return read_rules(contract, contract["exposes"])


def _rule(type_: str, selector: str = "tenancy_id", **fields: Any) -> Dict[str, Any]:
    return {"id": f"r_{type_}", "type": type_, "selector": selector, "severity": "error", **fields}


def _with_column(column: Dict[str, Any], **fields: Any):
    """The checks of one valid_values rule on a product whose only column is ``column``."""
    rule = _rule("valid_values", column["name"], **fields)
    contract = {
        "id": "p",
        "exposes": [{"exposeId": "t", "contract": {"schema": [column], "dq": {"rules": [rule]}}}],
    }
    return read_rules(contract, contract["exposes"])


def _one(*rules: Dict[str, Any], **kwargs: Any):
    read = _read(*rules, **kwargs)
    assert not read.refusals, [r.message for r in read.refusals]
    (check,) = read.checks
    return check


def _refused(*rules: Dict[str, Any], **kwargs: Any) -> str:
    read = _read(*rules, **kwargs)
    assert not read.checks
    assert read.refusals
    return " ".join(f"{r.message} {r.fix}" for r in read.refusals)


class TestTypes:
    def test_uniqueness_is_unique_on_its_column(self):
        check = _one(_rule("uniqueness", threshold=1.0, operator=">="))
        assert (check.kind, check.column, check.share) == ("unique", "tenancy_id", None)

    def test_completeness_with_several_columns_checks_each(self):
        read = _read(_rule("completeness", "site_id, tenant_operator,antenna_count"))
        assert [(c.kind, c.column) for c in read.checks] == [
            ("not_null", "site_id"),
            ("not_null", "tenant_operator"),
            ("not_null", "antenna_count"),
        ]
        assert [c.name for c in read.checks] == [
            "r_completeness__site_id",
            "r_completeness__tenant_operator",
            "r_completeness__antenna_count",
        ]

    def test_uniqueness_on_several_columns_is_one_composite_key(self):
        # Was refused ("one uniqueness rule per column"): a list is the combination now.
        check = _one(_rule("uniqueness", "tenancy_id,site_id"))
        assert (check.kind, check.column, check.key) == ("unique", None, ("tenancy_id", "site_id"))

    def test_a_key_naming_a_column_twice_is_refused(self):
        assert "twice" in _refused(_rule("uniqueness", "tenancy_id,Tenancy_ID"))

    def test_valid_values_reads_the_columns_enum_split_on_pipes(self):
        check = _one(_rule("valid_values", "tenant_operator"))
        assert (check.kind, check.values) == ("accepted_values", ("ZAIN", "OOREDOO", "ISP"))

    def test_valid_values_reads_the_columns_regex(self):
        check = _one(_rule("valid_values", "country_code"))
        assert (check.kind, check.pattern) == ("regex", "^[A-Z]{2}$")

    def test_valid_values_reads_the_columns_range(self):
        check = _one(_rule("valid_values", "grid_kwh"))
        assert (check.kind, check.bounds) == ("bounds", ((">=", 0.0),))

    def test_valid_values_reads_a_reference_to_a_consumed_product(self):
        check = _one(_rule("valid_values", "site_id", severity="warn"))
        assert check.kind == "reference"
        assert check.reference == Reference("bronze.asset.site_master_v1", "site_master", "site_id")
        assert check.severity == "warn"

    def test_the_values_the_rule_lists_win_over_the_columns_as_fluid_test_reads_them(self):
        # providers/quality_engine.py::value_domain: the rule's own list, else the column
        # (grid_kwh declares a range, which then does not apply).
        rule = _rule("valid_values", "grid_kwh", description="grid_kwh valid values: 1, 2.")
        assert value_domain(rule, COLUMNS) == value_domain(rule)
        check = _one(rule)
        assert (check.kind, check.values) == ("accepted_values", ("1", "2"))

    def test_an_enum_splits_on_pipes_and_commas_alike(self):
        column = {"name": "code", "type": "STRING"}
        column["validationRules"] = [{"type": "enum", "constraint": "A | B, C"}]
        (check,) = _with_column(column).checks
        assert check.values == ("A", "B", "C") == value_domain(_rule("x", "code"), [column]).values

    def test_only_the_first_declaration_of_a_kind_counts_as_in_fluid_test(self):
        column = {"name": "code", "type": "STRING"}
        column["validationRules"] = [
            {"type": "regex", "constraint": "  "},  # no pattern: passed over
            {"type": "regex", "constraint": "^[A-Z]+$"},
            {"type": "regex", "constraint": "^[0-9]+$"},
        ]
        (check,) = _with_column(column).checks
        assert (check.kind, check.pattern) == ("regex", "^[A-Z]+$")

    def test_valid_values_falls_back_to_values_the_description_lists(self):
        check = _one(
            _rule("valid_values", "antenna_count", description="antenna_count valid values: 1, 2.")
        )
        assert check.values == ("1", "2")

    def test_valid_values_without_any_allowed_value_is_refused_with_the_fix(self):
        text = _refused(_rule("valid_values", "antenna_count"))
        assert "declares no allowed values" in text
        assert "validationRules" in text and "labels.references" in text

    def test_a_column_with_two_declarations_gets_a_check_for_each(self):
        columns = [
            {
                "name": "code",
                "type": "STRING",
                "validationRules": [
                    {"type": "enum", "constraint": "AA,BB"},
                    {"type": "regex", "constraint": "^[A-Z]+$"},
                ],
            }
        ]
        contract = {
            "id": "p",
            "exposes": [
                {
                    "exposeId": "t",
                    "contract": {
                        "schema": columns,
                        "dq": {"rules": [_rule("valid_values", "code")]},
                    },
                }
            ],
        }
        read = read_rules(contract, contract["exposes"])
        assert [(c.name, c.kind) for c in read.checks] == [
            ("r_valid_values__accepted_values", "accepted_values"),
            ("r_valid_values__regex", "regex"),
        ]

    def test_accuracy_is_a_bound_on_every_value(self):
        check = _one(_rule("accuracy", "antenna_count", threshold=0, operator=">="))
        assert (check.kind, check.bounds, check.share) == ("bounds", ((">=", 0.0),), None)

    def test_accuracy_without_a_threshold_is_refused(self):
        assert "no finite numeric threshold" in _refused(_rule("accuracy", "antenna_count"))

    def test_freshness_is_the_newest_values_age_in_seconds(self):
        check = _one(
            _rule("freshness", "_ingested_at", window="PT2H", operator="<=", severity="warn")
        )
        assert (check.kind, check.max_age_seconds, check.strict) == ("freshness", 7200, False)
        assert _one(_rule("freshness", "snapshot_date", window="P35D", operator="<")).strict

    @pytest.mark.parametrize(
        "fields, needle",
        [
            ({"window": "P1M"}, "not a fixed ISO 8601 duration"),
            ({"window": "PT1H", "operator": ">="}, "bounds the newest value's age from above"),
            ({"window": "PT1H", "threshold": 1.0}, "does not take"),
        ],
    )
    def test_a_freshness_rule_that_cannot_run_is_refused(self, fields, needle):
        assert needle in _refused(_rule("freshness", "_ingested_at", **fields))

    def test_freshness_on_a_non_temporal_column_is_refused(self):
        assert "needs a date or timestamp column" in _refused(
            _rule("freshness", "antenna_count", window="PT1H")
        )

    def test_schema_checks_every_contract_column_with_its_declared_type(self):
        check = _one({"id": "s", "type": "schema", "selector": "*", "severity": "error"})
        assert check.kind == "schema"
        assert check.columns[0] == ("tenancy_id", "STRING")
        assert len(check.columns) == len(COLUMNS)

    @pytest.mark.parametrize("kind", ["anomaly_detection", "drift_detection"])
    def test_history_rules_are_refused(self, kind):
        assert "the table's history" in _refused(_rule(kind, "*"))
        assert all(refusal.needs_history for refusal in _read(_rule(kind, "*")).refusals)

    def test_a_history_rule_written_wrong_is_refused_for_that(self):
        # An engine that keeps the history (data quality monitoring) still needs a rule it
        # can read: this refusal is not one it takes over.
        (refusal,) = _read(_rule("anomaly_detection", "*", severity="bogus")).refusals
        assert "severity" in refusal.message and not refusal.needs_history


class TestTheRuleAsWritten:
    def test_each_check_keeps_the_rules_severity_threshold_and_operator(self):
        check = _one(_rule("completeness", "site_id", severity="critical", threshold=1.0))
        assert (check.severity, check.rule_severity) == ("error", "critical")
        assert (check.rule_threshold, check.rule_operator) == (1.0, None)
        check = _one(_rule("completeness", "site_id", threshold=0.95, operator=">"))
        assert (check.rule_threshold, check.rule_operator, check.share) == (0.95, ">", (">", 0.95))

    def test_a_freshness_check_has_no_threshold(self):
        check = _one(_rule("freshness", "_ingested_at", window="PT1H", severity="info"))
        assert (check.rule_severity, check.rule_threshold) == ("info", None)


class TestShares:
    def test_every_row_when_the_threshold_is_one(self):
        assert _one(_rule("completeness", "site_id", threshold=1.0, operator="==")).share is None

    def test_a_lower_threshold_is_a_share(self):
        check = _one(_rule("completeness", "site_id", threshold=0.95))
        assert check.share == (">=", 0.95)

    def test_a_threshold_above_one_reads_as_a_percentage_and_is_refused(self):
        assert "0.99, not 99" in _refused(_rule("completeness", "site_id", threshold=99))


class TestRefusals:
    @pytest.mark.parametrize("threshold", [10**400, float("inf"), float("nan")])
    def test_a_threshold_no_float_holds_is_refused_not_raised(self, threshold):
        assert "finite" in _refused(_rule("accuracy", "antenna_count", threshold=threshold))
        assert "finite" in _refused(_rule("completeness", "site_id", threshold=threshold))

    def test_a_window_too_long_to_count_is_refused_not_raised(self):
        window = "PT" + "9" * 30 + "S"
        assert "fixed ISO 8601" in _refused(_rule("freshness", "_ingested_at", window=window))

    @pytest.mark.parametrize("constraint", ["between 100 and 0", "> 5 and < 1", "> 3 and <= 3"])
    def test_a_range_no_value_meets_is_refused(self, constraint):
        columns = [
            {
                "name": "x",
                "type": "INTEGER",
                "validationRules": [{"type": "range", "constraint": constraint}],
            }
        ]
        contract = {
            "id": "p",
            "exposes": [
                {
                    "exposeId": "t",
                    "contract": {"schema": columns, "dq": {"rules": [_rule("valid_values", "x")]}},
                }
            ],
        }
        read = read_rules(contract, contract["exposes"])
        assert "no value can meet" in read.refusals[0].message

    def test_an_unknown_column_is_refused(self):
        assert "does not declare" in _refused(_rule("completeness", "nope"))

    def test_a_column_differing_only_in_case_is_the_schemas_column(self):
        assert _one(_rule("completeness", "SITE_ID")).column == "site_id"

    def test_a_reference_to_a_product_not_consumed_has_no_expose(self):
        # A source-aligned product consumes nothing: the engine decides whether it can find
        # the other product's table without an expose (the dbt job cannot, and refuses).
        check = _one(_rule("valid_values", "site_id"), consumes=[])
        assert check.reference == Reference("bronze.asset.site_master_v1", None, "site_id")

    def test_a_reference_consumed_by_two_exposes_is_refused(self):
        consumes = [
            {"productId": "bronze.asset.site_master_v1", "exposeId": "a"},
            {"productId": "bronze.asset.site_master_v1", "exposeId": "b"},
        ]
        assert "ambiguous" in _refused(_rule("valid_values", "site_id"), consumes=consumes)

    def test_a_three_part_reference_names_the_expose_without_consumes_listing_one(self):
        columns = [
            (
                dict(c, labels={"references": "bronze.asset.site_master_v1.site_master.site_id"})
                if c["name"] == "site_id"
                else c
            )
            for c in COLUMNS
        ]
        contract = _contract(_rule("valid_values", "site_id"), consumes=[])
        contract["exposes"][0]["contract"]["schema"] = columns
        # not consumed: the head is read as written, and nothing names an expose here
        read = read_rules(contract, contract["exposes"])
        assert read.checks[0].reference == Reference(
            "bronze.asset.site_master_v1.site_master", None, "site_id"
        )
        # consumed: the product is told from its expose, and the label names the expose
        consumed = [{"productId": "bronze.asset.site_master_v1", "exposeId": "site_master"}]
        contract = _contract(_rule("valid_values", "site_id"), consumes=consumed)
        contract["exposes"][0]["contract"]["schema"] = columns
        read = read_rules(contract, contract["exposes"])
        assert read.checks[0].reference == Reference(
            "bronze.asset.site_master_v1", "site_master", "site_id"
        )

    def test_a_three_part_reference_resolves_what_consumes_listing_two_could_not(self):
        columns = [
            (
                dict(c, labels={"references": "bronze.asset.site_master_v1.b.site_id"})
                if c["name"] == "site_id"
                else c
            )
            for c in COLUMNS
        ]
        consumes = [
            {"productId": "bronze.asset.site_master_v1", "exposeId": "a"},
            {"productId": "bronze.asset.site_master_v1", "exposeId": "b"},
        ]
        contract = _contract(_rule("valid_values", "site_id"), consumes=consumes)
        contract["exposes"][0]["contract"]["schema"] = columns
        read = read_rules(contract, contract["exposes"])
        assert not read.refusals
        assert read.checks[0].reference == Reference("bronze.asset.site_master_v1", "b", "site_id")

    def test_a_three_part_reference_to_an_expose_consumes_does_not_list_is_refused(self):
        columns = [
            (
                dict(c, labels={"references": "bronze.asset.site_master_v1.zzz.site_id"})
                if c["name"] == "site_id"
                else c
            )
            for c in COLUMNS
        ]
        contract = _contract(_rule("valid_values", "site_id"))
        contract["exposes"][0]["contract"]["schema"] = columns
        read = read_rules(contract, contract["exposes"])
        assert "not zzz" in read.refusals[0].message

    def test_an_unknown_severity_is_refused(self):
        assert "severity" in _refused(_rule("completeness", "site_id", severity="fatal"))

    @pytest.mark.parametrize("severity, level", [("critical", "error"), ("info", "warn")])
    def test_severities_map_to_the_two_dbt_levels(self, severity, level):
        assert _one(_rule("completeness", "site_id", severity=severity)).severity == level


class TestNames:
    def test_names_are_unique_across_exposes(self):
        rule = _rule("completeness", "site_id")
        contract = _contract(rule)
        second = {**contract["exposes"][0], "exposeId": "other"}
        read = read_rules(contract, [contract["exposes"][0], second])
        assert [c.name for c in read.checks] == ["r_completeness", "r_completeness__other"]

    def test_a_rule_id_folds_to_lower_case_letters_digits_and_underscores(self):
        check = _one({**_rule("completeness", "site_id"), "id": "Site-ID check!"})
        assert check.name == "site_id_check"


@pytest.mark.parametrize(
    "text, bounds",
    [
        (">= 0", ((">=", 0.0),)),
        (">= 0 and < 1.5", ((">=", 0.0), ("<", 1.5))),
        ("between -1 and 10", ((">=", -1.0), ("<=", 10.0))),
        ("0 to 10", None),
        (">= 0 or <= 2", None),
        (">= " + "9" * 400, None),
    ],
)
def test_a_range_reads_as_fluid_test_reads_it_or_is_refused(text, bounds):
    column = {"name": "n", "type": "DOUBLE"}
    column["validationRules"] = [{"type": "range", "constraint": text}]
    read = _with_column(column)
    if bounds is None:  # fluid test passes such a range over; here it is refused, with the fix
        assert not read.checks and "is not '>= 0'" in read.refusals[0].message
    else:
        assert [check.bounds for check in read.checks] == [bounds]
        assert value_domain(_rule("x", "n"), [column]).bounds == bounds


class TestBoundRules:
    @pytest.mark.parametrize("selector", ["grid_kwh", "antenna_count", "grid_kwh,antenna_count"])
    def test_an_accuracy_rule_over_numeric_columns_yields_checks(self, selector):
        read = _read(_rule("accuracy", selector, threshold=1, operator=">="))
        assert not read.refusals, [r.message for r in read.refusals]
        assert read.checks

    def test_an_accuracy_rule_over_a_column_with_no_declared_type_yields_checks(self):
        column = {"name": "mystery"}
        rule = _rule("accuracy", "mystery", threshold=1, operator=">=")
        contract = {
            "id": "p",
            "exposes": [
                {"exposeId": "t", "contract": {"schema": [column], "dq": {"rules": [rule]}}}
            ],
        }
        read = read_rules(contract, contract["exposes"])
        assert not read.refusals, [r.message for r in read.refusals]
        assert read.checks

    @pytest.mark.parametrize("selector", ["tenancy_id", "grid_kwh,tenancy_id"])
    def test_an_accuracy_rule_over_a_text_column_is_refused(self, selector):
        read = _read(_rule("accuracy", selector, threshold=1, operator=">="))
        assert not read.checks
        (refusal,) = read.refusals
        assert refusal.fix == "Select numeric columns only."
        assert "tenancy_id" in refusal.message

    def test_a_declared_name_that_is_not_a_plain_identifier_still_yields_a_check(self):
        # Databricks quotes every name it emits; only the native engine needs plain ones.
        columns = [{"name": "Order Total", "type": "decimal"}, {"name": "größe", "type": "int"}]
        rule = _rule("accuracy", "Order Total,größe", threshold=0, operator=">=")
        contract = {
            "id": "p",
            "exposes": [
                {"exposeId": "t", "contract": {"schema": columns, "dq": {"rules": [rule]}}}
            ],
        }
        read = read_rules(contract, contract["exposes"])
        assert not read.refusals, [r.message for r in read.refusals]
        assert sorted(check.column for check in read.checks) == ["Order Total", "größe"]

    @pytest.mark.parametrize("selector", ["*", "antenna_count", "grid_kwh,antenna_count"])
    def test_an_anomaly_rule_with_any_selector_is_refused_for_its_history(self, selector):
        read = _read(_rule("anomaly_detection", selector))
        assert not read.checks
        assert read.refusals
        assert all(refusal.needs_history for refusal in read.refusals)
