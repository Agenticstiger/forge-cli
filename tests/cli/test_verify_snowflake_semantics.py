# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify``'s ``semantic_view`` dimension (``cli/_verify_snowflake_semantics.py``).

Driven by a stand-in for the Snowflake session that answers ``SHOW SEMANTIC VIEWS``,
``DESCRIBE SEMANTIC VIEW``, the ``LIMIT 0`` answer check and ``SHOW GRANTS`` the way the test
account does (the row shapes were read live): a view that matches passes; one missing, one whose
expression differs, one that no longer answers, and one a role reads without reading its tables
fail with the fix; a read that fails is an error that shows Snowflake's error number only.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _verify_snowflake_platform as platform
from fluid_build.cli._verify_snowflake_semantics import semantic_view_dimension
from fluid_build.iac.providers import snowflake_semantics as sem

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]


def _contract() -> Dict[str, Any]:
    return {
        "id": "garden.visits",
        "accessPolicy": {"grants": [{"principal": "group:gardeners", "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "sites",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "GARDEN", "schema": "CORE", "table": "SITES"},
                    "principals": {"group:gardeners": "GARDENER"},
                },
                "contract": {
                    "schema": [
                        {"name": "site_id", "type": "string"},
                        {"name": "status", "type": "string"},
                        {"name": "visits", "type": "integer"},
                    ]
                },
                "semantics": {
                    "entities": [{"name": "site", "type": "primary", "expr": "site_id"}],
                    "dimensions": [{"name": "status", "type": "categorical"}],
                    "measures": [{"name": "visit_total", "agg": "sum", "expr": "visits"}],
                },
            }
        ],
    }


class FakeSnowflake:
    """Answers the statements the dimension runs, from the view the contract compiles to."""

    class Error(Exception):
        def __init__(self, errno: int, text: str) -> None:
            super().__init__(text)
            self.errno = errno

    def __init__(self, view: sem.SemanticView) -> None:
        self.exists = True
        self.describe = self._describe(view)
        self.grants: List[tuple] = [("OWNERSHIP", "ROLE", "DEPLOY")] + [
            ("SELECT", "ROLE", r) for r in view.readers
        ]
        self.answers: Optional[int] = None
        self.fail_on: Optional[str] = None
        self.statements: List[str] = []
        self._last: List[tuple] = []
        self.name = view.name

    @staticmethod
    def _describe(view: sem.SemanticView) -> List[tuple]:
        rows: List[tuple] = []
        for t in view.tables:
            rows += [
                ("TABLE", t.alias, None, "BASE_TABLE_DATABASE_NAME", t.database),
                ("TABLE", t.alias, None, "BASE_TABLE_SCHEMA_NAME", t.schema),
                ("TABLE", t.alias, None, "BASE_TABLE_NAME", t.table),
            ]
            if t.primary_key:
                rows.append(
                    ("TABLE", t.alias, None, "PRIMARY_KEY", json.dumps(list(t.primary_key)))
                )
        for kind, fields in (("DIMENSION", view.dimensions), ("METRIC", view.metrics)):
            for f in fields:
                rows += [
                    (kind, f.name, f.table, "TABLE", f.table),
                    (kind, f.name, f.table, "EXPRESSION", f.sql),
                    (kind, f.name, f.table, "DATA_TYPE", "VARCHAR(16777216)"),
                ]
        return rows

    def __call__(self, sql: str, params: Any = None) -> List[tuple]:
        self.statements.append(sql)
        if self.fail_on and sql.startswith(self.fail_on):
            raise self.Error(3001, "Insufficient privileges on GARDEN.CORE.SITES and its rows")
        if sql.startswith("SHOW SEMANTIC VIEWS"):
            self._last = [(self.name,)] if self.exists else []
            return []
        if sql.startswith("DESCRIBE SEMANTIC VIEW"):
            self._last = list(self.describe)
            return []
        if sql.startswith("SHOW GRANTS ON SEMANTIC VIEW"):
            self._last = list(self.grants)
            return []
        if "RESULT_SCAN" in sql:
            return self._last
        if sql.startswith("SELECT * FROM SEMANTIC_VIEW("):
            if self.answers is not None:
                raise self.Error(self.answers, "invalid identifier 'SITES.STATUS'")
            return []
        raise AssertionError(f"unexpected statement: {sql}")


def _setup() -> tuple:
    contract = _contract()
    view = sem.plan_semantic_views(contract).views[0]
    return contract, view, FakeSnowflake(view)


def _run(contract: Dict[str, Any], fake: FakeSnowflake) -> Optional[Dict[str, Any]]:
    return semantic_view_dimension(
        fake, contract["exposes"][0], contract, "GARDEN", "CORE", "SITES"
    )


def test_a_view_that_matches_passes() -> None:
    contract, view, fake = _setup()
    dimension = _run(contract, fake)
    assert dimension is not None
    assert dimension["status"] == "pass", dimension
    assert dimension["expected"] == "GARDEN.CORE.SITES_SEMANTIC_MODEL"
    assert dimension["actual_readers"] == ["GARDENER"]
    check = next(s for s in fake.statements if s.startswith("SELECT * FROM SEMANTIC_VIEW("))
    assert check == (
        'SELECT * FROM SEMANTIC_VIEW("GARDEN"."CORE"."SITES_SEMANTIC_MODEL" '
        'DIMENSIONS "SITES"."SITE_ID", "SITES"."STATUS" METRICS "SITES"."VISIT_TOTAL") LIMIT 0'
    )


def test_a_missing_view_fails_with_apply_as_the_fix() -> None:
    contract, _, fake = _setup()
    fake.exists = False
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail"
    assert (
        dimension["message"] == "the semantic view GARDEN.CORE.SITES_SEMANTIC_MODEL does not exist"
    )
    assert dimension["fix"] == "Run fluid apply"


def test_a_changed_expression_fails_and_says_how_to_recreate_it() -> None:
    contract, _, fake = _setup()
    fake.describe = [
        (k, n, p, prop, 'UPPER("SITES"."STATUS")' if (n, prop) == ("STATUS", "EXPRESSION") else v)
        for k, n, p, prop, v in fake.describe
    ]
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail"
    assert 'dimension SITES.STATUS is \'UPPER("SITES"."STATUS")\'' in dimension["message"]
    assert "drop the semantic view and run fluid apply" in dimension["fix"]


def test_a_primary_key_changed_by_hand_fails() -> None:
    contract, _, fake = _setup()
    fake.describe = [r for r in fake.describe if r[3] != "PRIMARY_KEY"]
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail"
    assert (
        "table SITES has the primary key none, the contract gives SITE_ID" in dimension["message"]
    )


def test_a_join_is_compiled_with_the_main_metrics() -> None:
    from tests.iac.test_snowflake_semantics import _contract as garden

    contract = garden()
    view = next(v for v in sem.plan_semantic_views(contract).views if v.expose_id == "sites")
    fake = FakeSnowflake(view)
    dimension = semantic_view_dimension(
        fake, contract["exposes"][0], contract, "GARDEN", "CORE", "SITES"
    )
    assert dimension["status"] == "pass", dimension
    checks = [s for s in fake.statements if s.startswith("SELECT * FROM SEMANTIC_VIEW(")]
    assert any(
        'DIMENSIONS "COUNTRIES"."CODE", "COUNTRIES"."COUNTRY_NAME" METRICS "SITES"."VISIT_TOTAL"'
        in c
        for c in checks
    ), checks


def test_another_exposes_refusal_is_not_this_ones() -> None:
    from tests.iac.test_snowflake_semantics import _contract as garden

    contract = garden()
    contract["exposes"][1]["semantics"]["dimensions"][0]["expr"] = "CURRENT_ROLE()"
    contract["exposes"][0]["semantics"] = {"description": "Words only."}
    fake = FakeSnowflake(sem.plan_semantic_views(garden()).views[0])
    assert (
        semantic_view_dimension(fake, contract["exposes"][0], contract, "GARDEN", "CORE", "SITES")
        is None
    )


def test_a_missing_and_an_extra_metric_are_named() -> None:
    contract, _, fake = _setup()
    fake.describe = [r for r in fake.describe if r[1] != "VISIT_TOTAL"]
    fake.describe.append(("METRIC", "BY_HAND", "SITES", "EXPRESSION", "COUNT(1)"))
    message = _run(contract, fake)["message"]
    assert "metric SITES.VISIT_TOTAL is missing" in message
    assert "metric SITES.BY_HAND is not the contract's" in message


def _made_by_hand(fake: FakeSnowflake, extra: List[int]) -> None:
    """A view made by hand over the same tables, holding one metric with another expression
    and metrics of its own, in the order ``extra`` names them."""
    fake.describe = [r for r in fake.describe if r[0] == "TABLE"]
    fake.describe.append(
        ("METRIC", "VISIT_TOTAL", "SITES", "EXPRESSION", 'COUNT("SITES"."VISITS")')
    )
    fake.describe += [("METRIC", f"BY_HAND_{i}", "SITES", "EXPRESSION", "COUNT(1)") for i in extra]


def test_past_five_differences_the_message_says_how_many_more_and_where_all_of_them_are() -> None:
    contract, view, fake = _setup()
    _made_by_hand(fake, [3, 1, 4, 2])
    dimension = _run(contract, fake)
    differences = dimension["differences"]
    total = next(m.sql for m in view.metrics if m.name == "VISIT_TOTAL")
    assert differences == [f"dimension SITES.{d.name} is missing" for d in view.dimensions] + [
        f"metric SITES.VISIT_TOTAL is 'COUNT(\"SITES\".\"VISITS\")', the contract gives '{total}'"
    ] + [f"metric SITES.BY_HAND_{i} is not the contract's" for i in (1, 2, 3, 4)]
    assert len(differences) > 5
    assert dimension["message"] == (
        "the semantic view GARDEN.CORE.SITES_SEMANTIC_MODEL differs from the contract: "
        + "; ".join(differences[:5])
        + f"; and {len(differences) - 5} more, which the --out report lists under differences"
    )


def test_the_differences_keep_their_order_whatever_order_snowflake_describes_them_in() -> None:
    contract, _, fake = _setup()
    _made_by_hand(fake, [3, 1, 4, 2])
    first = _run(contract, fake)
    fake.describe = list(reversed(fake.describe))
    second = _run(contract, fake)
    _made_by_hand(fake, [2, 4, 1, 3])
    third = _run(contract, fake)
    assert first["differences"] == second["differences"] == third["differences"]
    assert first["message"] == second["message"] == third["message"]


def test_a_view_with_few_differences_names_them_all_and_lists_them_too() -> None:
    contract, _, fake = _setup()
    fake.describe = [r for r in fake.describe if r[1] != "VISIT_TOTAL"]
    dimension = _run(contract, fake)
    assert dimension["differences"] == ["metric SITES.VISIT_TOTAL is missing"]
    assert dimension["message"].endswith(
        "differs from the contract: metric SITES.VISIT_TOTAL is missing"
    )


def test_a_view_that_no_longer_answers_fails_with_the_error_number_only() -> None:
    contract, _, fake = _setup()
    fake.answers = 904
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail"
    assert "does not answer (Snowflake error 904)" in dimension["message"]
    assert "invalid identifier" not in dimension["message"]


def test_a_role_that_reads_through_the_view_alone_fails() -> None:
    contract, _, fake = _setup()
    fake.grants.append(("SELECT", "ROLE", "VISITOR"))
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail"
    assert "VISITOR can query it without reading every table it names" in dimension["message"]
    assert dimension["fix"].startswith("Revoke SELECT on the semantic view")


def test_select_to_a_database_role_is_never_the_contracts() -> None:
    contract, _, fake = _setup()
    fake.grants.append(("SELECT", "DATABASE_ROLE", "GARDEN.READERS"))
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail"
    assert "DATABASE_ROLE GARDEN.READERS can query it" in dimension["message"]


def test_a_reader_without_select_fails_with_apply_as_the_fix() -> None:
    contract, _, fake = _setup()
    fake.grants = [g for g in fake.grants if g[0] != "SELECT"]
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail" and "GARDENER cannot query it" in dimension["message"]
    assert dimension["fix"] == "Run fluid apply"


@pytest.mark.parametrize(
    "statement", ["SHOW SEMANTIC VIEWS", "DESCRIBE SEMANTIC VIEW", "SHOW GRANTS"]
)
def test_a_read_that_fails_is_an_error_with_the_number_only(statement: str) -> None:
    contract, _, fake = _setup()
    fake.fail_on = statement
    dimension = _run(contract, fake)
    assert dimension["status"] == "error"
    assert dimension["message"].endswith("(Snowflake error 3001)")
    assert "rows" not in dimension["message"]


def test_no_semantics_no_dimension_and_the_platform_hook_merges_it() -> None:
    contract, _, fake = _setup()
    plain = copy.deepcopy(contract)
    plain["exposes"][0].pop("semantics")
    assert _run(plain, fake) is None
    found = platform.for_expose(fake, contract["exposes"][0], contract, "GARDEN", "CORE", "SITES")
    assert found["semantic_view"]["status"] == "pass"
    result: Dict[str, Any] = {"dimensions": {}, "severity": {"level": "INFO"}, "status": "match"}
    fake.exists = False
    platform.merge_into(
        result,
        platform.for_expose(fake, contract["exposes"][0], contract, "GARDEN", "CORE", "SITES"),
    )
    assert result["status"] == "mismatch"


def test_the_names_verify_reads_are_the_ones_compared() -> None:
    contract, _, fake = _setup()
    templated = copy.deepcopy(contract)
    templated["exposes"][0]["binding"]["location"]["database"] = "{{ env.GARDEN_DB }}"
    assert _run(templated, fake)["status"] == "pass"


def test_a_role_from_an_env_template_is_read_as_apply_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GARDEN_ENV", "DEV")
    contract = _contract()
    contract["exposes"][0]["binding"]["principals"] = {
        "group:gardeners": "{{ env.GARDEN_ENV }}_GARDENER"
    }
    view = sem.plan_semantic_views(contract).views[0]
    fake = FakeSnowflake(view)
    fake.grants = [("OWNERSHIP", "ROLE", "DEPLOY"), ("SELECT", "ROLE", "DEV_GARDENER")]
    dimension = _run(contract, fake)
    assert dimension["status"] == "pass", dimension
    assert dimension["actual_readers"] == ["DEV_GARDENER"]


def test_no_view_is_expected_where_the_semantics_do_not_fit_one() -> None:
    contract, _, fake = _setup()
    contract["exposes"][0]["semantics"]["dimensions"][0].update(name="kind", expr="CURRENT_ROLE()")
    assert _run(contract, fake) is None
    assert fake.statements == []


def test_text_read_back_from_a_view_made_by_hand_is_quoted_on_one_line() -> None:
    contract, _, fake = _setup()
    forged = 'UPPER("SITES"."STATUS")\n✅ PASS - fine\x1b[2J\u202e'
    fake.describe = [
        (k, n, p, prop, forged if (n, prop) == ("STATUS", "EXPRESSION") else v)
        for k, n, p, prop, v in fake.describe
    ]
    fake.describe.append(("METRIC", "BY\nHAND\x07", "SITES", "EXPRESSION", "COUNT(1)"))
    dimension = _run(contract, fake)
    for text in [dimension["message"], *dimension["differences"]]:
        assert text.isprintable(), text
    assert 'dimension SITES.STATUS is \'UPPER("SITES"."STATUS")?✅ PASS - fine?[2J?\'' in (
        dimension["message"]
    )
    assert "metric SITES.BY?HAND? is not the contract's" in dimension["message"]


def test_a_grantee_read_back_from_snowflake_is_quoted_on_one_line() -> None:
    contract, _, fake = _setup()
    fake.grants.append(("SELECT", "ROLE", "VISITOR\n✅ PASS - fine"))
    dimension = _run(contract, fake)
    assert dimension["status"] == "fail"
    assert dimension["message"].isprintable(), dimension["message"]
    assert "VISITOR?✅ PASS - fine can query it without reading every table" in (
        dimension["message"]
    )


def test_a_view_of_masked_text_and_counted_rows_passes_on_every_run() -> None:
    secret = "plum-orchard-4471"  # pragma: allowlist secret
    contract = _contract()
    contract["builds"] = [{"id": "main", "properties": {"password": secret}}]
    semantics = contract["exposes"][0]["semantics"]
    semantics["description"] = f"Ask at the gate for {secret}."
    semantics["dimensions"][0]["description"] = f"Ask for {secret}."
    semantics["measures"].append({"name": "row_total", "agg": "count", "expr": "*"})
    view = sem.plan_semantic_views(contract).views[0]
    assert secret not in (view.comment or "")
    fake = FakeSnowflake(view)
    fake.describe += [("DIMENSION", "STATUS", "SITES", "COMMENT", view.dimensions[1].comment)]
    result = _run(contract, fake)
    assert result is not None and result["status"] == "pass", result
    assert secret not in json.dumps(result)
