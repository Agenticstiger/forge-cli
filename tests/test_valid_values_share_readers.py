# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The readers that cannot say "a share of the rows with a value" leave such a rule out, with
the reason, and never check it more strictly in silence."""

from __future__ import annotations

from random import Random
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import _verify_snowflake_platform as platform
from fluid_build.exporters.sodacl import _valid_values_checks, render_sodacl_document
from fluid_build.iac.providers.snowflake_quality import plan_quality
from fluid_build.providers.odcs import OdcsProvider
from fluid_build.providers.odcs.mappers.quality import _dq_rule_to_quality
from fluid_build.providers.quality_engine import execute_quality_checks

pytestmark = pytest.mark.unit


def _rule(**fields: Any) -> Dict[str, Any]:
    return {
        "id": "known_status",
        "type": "valid_values",
        "selector": "STATUS",
        "severity": "error",
        "description": "STATUS valid values: OUT, BACK.",
        **fields,
    }


def _contract(*rules: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "loans",
        "metadata": {"owner": {"team": "desk"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {
                    "schema": [{"name": "STATUS", "type": "string"}],
                    "dq": {"rules": list(rules)},
                },
            }
        ],
    }


class TestSodacl:
    @pytest.mark.parametrize(
        "fields, check",
        [
            ({"threshold": 0.99}, "invalid_percent(STATUS) <= 1"),
            # Never "<", also for ">": Soda rounds the value it compares.
            ({"threshold": 0.9, "operator": ">"}, "invalid_percent(STATUS) <= 10"),
            ({"threshold": 0, "operator": ">"}, "invalid_percent(STATUS) <= 100"),
            ({"threshold": 2 / 3}, "invalid_percent(STATUS) <= 33.33"),
            ({"threshold": 1 / 3}, "invalid_percent(STATUS) <= 66.67"),
            ({"threshold": 0.9999999999999, "operator": ">"}, "invalid_percent(STATUS) <= 0"),
        ],
    )
    def test_a_share_is_a_bound_on_the_invalid_percent(
        self, fields: Dict[str, Any], check: str
    ) -> None:
        rendered = render_sodacl_document(_contract(_rule(**fields)))

        assert not rendered.unmapped
        (checks,) = [v for k, v in yaml.safe_load(rendered.text).items() if k.startswith("checks")]
        assert checks == [{check: {"valid values": ["OUT", "BACK"]}}]

    @pytest.mark.parametrize("operator", [">=", ">"])
    def test_soda_passes_whenever_the_rule_does(self, operator: str) -> None:
        cases = 0
        looser = []
        for threshold, invalid, rows in _near_the_boundary():
            if threshold == 0 and operator == ">=":
                continue  # no share: every value has to be allowed
            rule = _rule(threshold=threshold, operator=operator)
            (result,) = execute_quality_checks([rule], "loans", lambda sql: [(invalid, rows)])
            soda = _soda_passes(rule, invalid, rows)
            cases += 1

            assert soda or not result.passed, (threshold, invalid, rows)
            if soda and not result.passed:
                looser.append(invalid * 100 / rows - (1 - threshold) * 100)

        assert cases > 5000
        assert looser and max(looser) < 0.01

    def test_without_a_share_it_is_checked_as_before(self) -> None:
        rendered = render_sodacl_document(_contract(_rule(threshold=1.0)))

        assert "invalid_count(STATUS) = 0" in rendered.text

    def test_the_values_of_the_type_are_checked(self) -> None:
        contract = _contract({"id": "typed", "type": "valid_values", "selector": "STATUS"})
        contract["exposes"][0]["contract"]["schema"][0]["type"] = "enum('OUT','BACK')"

        rendered = render_sodacl_document(contract)

        assert "OUT" in rendered.text and not rendered.unmapped


def _near_the_boundary():
    """``(threshold, invalid rows, rows)`` with no missing value, the share of allowed values
    at and close to the threshold."""
    random = Random(7)
    rows_of = [1, 3, 7, 9, 200, 2000, 3000, 25000, 30000, 1_000_000]
    for _ in range(1500):
        rows = random.choice(rows_of + [random.randint(2, 100_000)])
        invalid = random.choice([0, 1, rows // 3, rows // 10, random.randint(0, rows)])
        share = (rows - invalid) / rows
        for delta in (0, 1e-12, -1e-12, 0.00004, -0.00004):
            if 0 <= share + delta < 1:
                yield share + delta, invalid, rows
    for threshold in (0.9, 1 / 3, 2 / 3, 0.99995, 0.999999999999):
        for invalid in range(0, 25000, 49):
            yield threshold, invalid, 25000
    yield 0.9, 2499, 25000


def _soda_passes(rule: Dict[str, Any], invalid: int, rows: int) -> bool:
    """The exported check as soda-core 3.5.6 judges it: the percentage of all rows, rounded to
    two decimals (``execution/metric/derived_metric.py``), against the bound."""
    checks, reason = _valid_values_checks("STATUS", rule)
    assert not reason
    ((check, _),) = checks[0].items()
    bound = float(check.split("<= ")[1])
    return float(round(invalid * 100 / rows if invalid else 0, 2)) <= bound


class TestOdcs:
    def test_a_share_is_not_exported(self) -> None:
        check, reason = _dq_rule_to_quality(_rule(threshold=0.99))

        assert check is None
        assert "0.99" in reason and "all rows" in reason

    def test_the_export_still_imports_with_the_rule(self) -> None:
        rule = _rule(threshold=0.99, operator=">=")
        odcs = OdcsProvider().render(_contract(rule), expose_id="loans")

        imported = OdcsProvider().import_contract(odcs)

        (expose,) = imported["exposes"]
        assert expose["contract"]["dq"]["rules"] == [rule]
        again = OdcsProvider().render(imported, expose_id="loans")
        assert not [
            q
            for p in again["schema"][0]["properties"]
            for q in p.get("quality") or []
            if q.get("metric") == "invalidValues"
        ]


class TestSnowflake:
    def test_a_rule_with_no_list_does_not_take_the_values_of_the_type(self) -> None:
        typed = {"id": "typed", "type": "valid_values", "selector": "STATUS", "severity": "warn"}
        contract = _contract(typed, _rule(id="listed"))
        contract["exposes"][0]["contract"]["schema"][0]["type"] = "enum('OUT','BACK','LOST')"

        (table,) = plan_quality(contract).tables

        (association,) = table.associations
        assert association.values == ("'OUT'", "'BACK'")
        assert [reason for _, reason in table.unmapped] == ["it lists no values"]

    def test_a_share_gets_no_data_metric_function(self) -> None:
        contract = _contract(_rule(threshold=0.99))

        (table,) = plan_quality(contract).tables

        assert not table.associations
        assert "share" in table.unmapped[0][1]

    def test_verify_does_not_report_it_as_missing(self) -> None:
        expose = _contract(_rule(threshold=0.99))["exposes"][0]

        found = platform.quality_dimension(
            lambda sql, params=None: [], expose, "SHELF_DB", "LENDING", "LOANS"
        )

        assert found is None
