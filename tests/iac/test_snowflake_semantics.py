# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake semantic views from ``exposes[].semantics`` (``iac/providers/snowflake_semantics.py``).

Pinned offline: what a garden-shaped semantics block compiles to (entities, categorical and time
dimensions, measures, filtered simple metrics, a ratio, a derived metric, a relationship to
another table of the product), the expression guard (a closed list of parsed node types, the SQL
printed from the tree), what is refused and what is left out with a notice, who reads the view,
the module the plugin writes (the view, its definition digest, its grants), and the data-loss
gate's reading of its removals.

Not proven here: what Snowflake accepts and answers (``test_snowflake_semantics_live.py``).
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli._apply_opentofu_engine import _stop_for_refused_removals
from fluid_build.cli._common import CLIError
from fluid_build.iac import build_module
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_semantics as sem
from fluid_build.iac.providers.snowflake import (
    SnowflakeIacPlugin,
    validate_snowflake_column_types,
)

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]

DB, SC = "GARDEN", "CORE"


def _sites() -> Dict[str, Any]:
    return {
        "exposeId": "sites",
        "description": "Garden sites.",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": DB, "schema": SC, "table": "SITES"},
            "principals": {"group:gardeners": "GARDENER", "group:visitors": "VISITOR"},
        },
        "contract": {
            "schema": [
                {
                    "name": "site_id",
                    "type": "string",
                    "description": "Site key",
                    "labels": {"synonyms": "site code; plot id; site code"},
                },
                {"name": "country_code", "type": "string"},
                {"name": "visits", "type": "integer"},
                {"name": "status", "type": "string"},
                {"name": "opened", "type": "date"},
                {"name": "seen_at", "type": "timestamp"},
            ]
        },
        "semantics": {
            "description": "Visits to garden sites.",
            "labels": {
                "ai-synonyms": "plots; beds",
                "ai-instructions": "One row per site.",
                "ai-example-questions": "Which plots are busiest?",
            },
            "entities": [
                {"name": "site", "type": "primary", "expr": "site_id"},
                {"name": "country", "type": "foreign", "expr": "country_code"},
            ],
            "dimensions": [
                {"name": "status", "type": "categorical", "description": "Open or closed"},
                {
                    "name": "opened_month",
                    "type": "time",
                    "expr": "opened",
                    "typeParams": {"timeGranularity": "month"},
                },
                {
                    "name": "opened_day",
                    "type": "time",
                    "expr": "opened",
                    "typeParams": {"timeGranularity": "day"},
                },
                {
                    "name": "seen_hour",
                    "type": "time",
                    "expr": "seen_at",
                    "typeParams": {"timeGranularity": "hour"},
                },
            ],
            "measures": [
                {
                    "name": "visit_total",
                    "agg": "sum",
                    "expr": "visits",
                    "description": "All visits",
                },
                {"name": "site_count", "agg": "count_distinct", "expr": "site_id"},
                {
                    "name": "visits_p90",
                    "agg": "percentile",
                    "expr": "visits",
                    "aggParams": {"percentile": 0.9},
                },
            ],
            "metrics": [
                {
                    "name": "open_visits",
                    "type": "simple",
                    "measure": "visit_total",
                    "filter": "status = 'open'",
                },
                {
                    "name": "open_share",
                    "type": "ratio",
                    "numerator": "open_visits",
                    "denominator": "visit_total",
                },
                {
                    "name": "closed_visits",
                    "type": "derived",
                    "expr": "visit_total - open_visits",
                    "inputMetrics": ["visit_total", "open_visits"],
                },
                {"name": "visit_total", "type": "simple", "measure": "visit_total"},
            ],
            "relationships": [
                {
                    "name": "site_country",
                    "to": "countries",
                    "fromColumns": ["country_code"],
                    "toColumns": ["code"],
                    "cardinality": "many_to_one",
                }
            ],
        },
    }


def _countries() -> Dict[str, Any]:
    return {
        "exposeId": "countries",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": DB, "schema": SC, "table": "COUNTRIES"},
            "principals": {"group:gardeners": "GARDENER", "group:visitors": "VISITOR"},
        },
        "contract": {
            "schema": [{"name": "code", "type": "string"}, {"name": "name", "type": "string"}]
        },
        "semantics": {
            "entities": [{"name": "code", "type": "primary"}],
            "dimensions": [{"name": "country_name", "type": "categorical", "expr": "name"}],
        },
    }


def _contract(**changes: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "id": "garden.visits",
        "accessPolicy": {
            "grants": [
                {
                    "principal": "group:gardeners",
                    "permissions": ["read"],
                    "resources": [
                        "$.exposes[?(@.exposeId=='sites')]",
                        "$.exposes[?(@.exposeId=='countries')]",
                    ],
                },
                {
                    "principal": "group:visitors",
                    "permissions": ["read"],
                    "resources": ["$.exposes[?(@.exposeId=='sites')]"],
                },
            ]
        },
        "exposes": [_sites(), _countries()],
    }
    contract.update(changes)
    return contract


def _view(contract: Dict[str, Any], expose_id: str = "sites") -> sem.SemanticView:
    plan = sem.plan_semantic_views(contract)
    assert not plan.refusals, [str(r) for r in plan.refusals]
    return next(v for v in plan.views if v.expose_id == expose_id)


def _refusals(contract: Dict[str, Any]) -> List[str]:
    return [str(r) for r in sem.plan_semantic_views(contract).refusals]


def _semantics(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["exposes"][0]["semantics"]


# ── the compiled view ──────────────────────────────────────────────────


class TestCompile:
    def test_the_view_is_named_after_its_table_beside_it(self) -> None:
        view = _view(_contract())
        assert (view.database, view.schema, view.name) == (DB, SC, "SITES_SEMANTIC_MODEL")

    def test_dimensions_are_the_entities_and_dimensions_qualified_and_quoted(self) -> None:
        dims = {(f.table, f.name): f.sql for f in _view(_contract()).dimensions}
        assert dims == {
            ("SITES", "SITE_ID"): '"SITES"."SITE_ID"',
            ("SITES", "COUNTRY_CODE"): '"SITES"."COUNTRY_CODE"',
            ("SITES", "STATUS"): '"SITES"."STATUS"',
            ("SITES", "OPENED_MONTH"): 'DATE_TRUNC(\'MONTH\', "SITES"."OPENED")',
            ("SITES", "OPENED_DAY"): '"SITES"."OPENED"',
            ("SITES", "SEEN_HOUR"): 'DATE_TRUNC(\'HOUR\', "SITES"."SEEN_AT")',
            ("COUNTRIES", "CODE"): '"COUNTRIES"."CODE"',
            ("COUNTRIES", "COUNTRY_NAME"): '"COUNTRIES"."NAME"',
        }

    def test_metrics_are_the_measures_and_the_metrics_in_reading_order(self) -> None:
        metrics = [(f.name, f.sql) for f in _view(_contract()).metrics]
        assert metrics == [
            ("VISIT_TOTAL", 'SUM("SITES"."VISITS")'),
            ("SITE_COUNT", 'COUNT(DISTINCT "SITES"."SITE_ID")'),
            ("VISITS_P90", 'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "SITES"."VISITS")'),
            (
                "OPEN_VISITS",
                'SUM(CASE WHEN "SITES"."STATUS" = \'open\' THEN "SITES"."VISITS" END)',
            ),
            ("OPEN_SHARE", '"SITES"."OPEN_VISITS" / NULLIF("SITES"."VISIT_TOTAL", 0)'),
            ("CLOSED_VISITS", '"SITES"."VISIT_TOTAL" - "SITES"."OPEN_VISITS"'),
        ]

    def test_a_filter_goes_inside_every_aggregate(self) -> None:
        contract = _contract()
        measures = _semantics(contract)["measures"]
        measures.append({"name": "median_visits", "agg": "median", "expr": "visits"})
        _semantics(contract)["metrics"] = [
            {"name": "open_sites", "type": "simple", "measure": "site_count", "filter": "status = 'open'"},
            {"name": "open_p90", "type": "simple", "measure": "visits_p90", "filter": "status = 'open'"},
            {"name": "open_median", "type": "simple", "measure": "median_visits", "filter": "status = 'open'"},
        ]  # fmt: skip
        sql = {f.name: f.sql for f in _view(contract).metrics}
        case = 'CASE WHEN "SITES"."STATUS" = \'open\' THEN'
        assert sql["OPEN_SITES"] == f'COUNT(DISTINCT {case} "SITES"."SITE_ID" END)'
        assert (
            sql["OPEN_P90"]
            == f'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY {case} "SITES"."VISITS" END)'
        )
        assert sql["OPEN_MEDIAN"] == f'MEDIAN({case} "SITES"."VISITS" END)'

    def test_an_entity_and_a_dimension_over_one_column_are_one_dimension(self) -> None:
        contract = _contract()
        _semantics(contract)["dimensions"].append(
            {"name": "site_id", "type": "categorical", "description": "The plot"}
        )
        dims = [f for f in _view(contract).dimensions if f.name == "SITE_ID"]
        assert len(dims) == 1 and dims[0].comment == "The plot"

    def test_a_derived_metric_may_read_one_declared_after_it(self) -> None:
        contract = _contract()
        _semantics(contract)["metrics"].insert(
            0,
            {"name": "twice_open", "type": "derived", "expr": "open_share * 2", "inputMetrics": []},
        )
        sql = {f.name: f.sql for f in _view(contract).metrics}
        assert sql["TWICE_OPEN"] == '"SITES"."OPEN_SHARE" * 2'

    def test_the_digest_does_not_move_when_lists_are_reordered(self) -> None:
        base = _view(_contract()).digest
        reordered = _contract()
        semantics = _semantics(reordered)
        semantics["dimensions"].reverse()
        semantics["measures"].reverse()
        reordered["exposes"][0]["contract"]["schema"][0]["labels"][
            "synonyms"
        ] = "plot id; site code"
        semantics["labels"]["ai-synonyms"] = "beds; plots"
        assert _view(reordered).digest == base

    def test_a_ratio_read_before_its_parts_is_placed_after_them(self) -> None:
        contract = _contract()
        metrics = _semantics(contract)["metrics"]
        metrics.insert(0, metrics.pop(1))  # the ratio first
        names = [f.name for f in _view(contract).metrics]
        assert names.index("OPEN_SHARE") > names.index("OPEN_VISITS")

    def test_keys_text_and_synonyms(self) -> None:
        view = _view(_contract())
        sites, countries = view.tables
        assert (sites.alias, sites.primary_key, sites.synonyms) == (
            "SITES",
            ("SITE_ID",),
            ("plots", "beds"),
        )
        assert (countries.alias, countries.primary_key) == ("COUNTRIES", ("CODE",))
        site_id = next(f for f in view.dimensions if f.name == "SITE_ID")
        assert (site_id.comment, site_id.synonyms) == ("Site key", ("site code", "plot id"))
        status = next(f for f in view.dimensions if f.name == "STATUS")
        assert status.comment == "Open or closed"
        assert view.comment == "Visits to garden sites.\n\nInstructions: One row per site."
        assert next(f for f in view.metrics if f.name == "VISIT_TOTAL").comment == "All visits"

    def test_the_relationship_joins_from_the_foreign_key(self) -> None:
        (rel,) = _view(_contract()).relationships
        assert (rel.name, rel.table, rel.columns, rel.target, rel.target_columns) == (
            "SITE_COUNTRY",
            "SITES",
            ("COUNTRY_CODE",),
            "COUNTRIES",
            ("CODE",),
        )

    def test_a_relationship_to_another_key_adds_it_as_unique(self) -> None:
        contract = _contract()
        contract["exposes"][1]["contract"]["schema"].append({"name": "iso3", "type": "string"})
        contract["exposes"][0]["contract"]["schema"].append(
            {"name": "country_iso3", "type": "string"}
        )
        rel = _semantics(contract)["relationships"][0]
        rel.update(fromColumns=["country_iso3"], toColumns=["iso3"])
        countries = _view(contract).tables[1]
        assert countries.primary_key == ("CODE",)
        assert countries.unique == [("ISO3",)]

    def test_a_target_without_a_primary_entity_is_keyed_by_the_relationship(self) -> None:
        contract = _contract()
        contract["exposes"][1]["semantics"]["entities"] = []
        assert _view(contract).tables[1].primary_key == ("CODE",)

    def test_a_target_whose_table_name_is_taken_gets_its_own_alias(self) -> None:
        contract = _contract()
        contract["exposes"][1]["binding"]["location"].update(schema="OTHER", table="SITES")
        view = _view(contract)
        assert [t.alias for t in view.tables] == ["SITES", "SITES_2"]
        assert view.relationships[0].target == "SITES_2"

    def test_a_target_with_no_semantics_joins_with_its_key_only(self) -> None:
        contract = _contract()
        contract["exposes"][1].pop("semantics")
        view = _view(contract)
        assert view.tables[1].primary_key == ("CODE",)
        assert not [f for f in view.dimensions if f.table == "COUNTRIES"]
        assert [v.expose_id for v in sem.plan_semantic_views(contract).views] == ["sites"]


class TestReaders:
    def test_select_goes_to_the_roles_that_read_every_table_it_names(self) -> None:
        plan = sem.plan_semantic_views(_contract())
        readers = {v.expose_id: v.readers for v in plan.views}
        # VISITOR reads SITES but not COUNTRIES, which the sites view joins.
        assert readers == {"sites": ("GARDENER",), "countries": ("GARDENER",)}

    def test_a_legacy_select_grant_on_every_table_reads(self) -> None:
        contract = _contract()
        contract["security"] = {
            "access_control": {
                "grants": [
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES"},
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f'"{DB}"."{SC}"."COUNTRIES"'},
                    {"role": "LOADER", "privilege": "INSERT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES"},
                ]
            }
        }  # fmt: skip
        assert _view(contract).readers == ("AUDIT", "GARDENER")

    @pytest.mark.parametrize(
        "object_name, counts",
        [
            ('"GARDEN"."CORE"."COUNTRIES"', True),
            ("GARDEN.CORE.COUNTRIES", True),
            ('"garden"."CORE"."countries"', False),
            ("garden.core.countries", False),
            ("GARDEN.CORE", False),
            ("GARDEN.CORE.COUNTRIES.EXTRA", False),
            ('"GARDEN"."CORE"."COUNTRIES', False),
            ("", False),
        ],
    )
    def test_a_legacy_grant_counts_only_on_the_object_it_lands_on(
        self, object_name: str, counts: bool
    ) -> None:
        # The provider quotes every part it is given: lib.s1.loans is granted on "lib"."s1"."loans".
        contract = _contract()
        contract["security"] = {
            "access_control": {
                "grants": [
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES"},
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": object_name},
                ]
            }
        }  # fmt: skip
        assert ("AUDIT" in _view(contract).readers) is counts

    def test_a_legacy_grant_of_all_is_not_read_as_select_and_the_plan_says_so(self) -> None:
        contract = _contract()
        contract["security"] = {
            "access_control": {
                "grants": [
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES"},
                    {"role": "AUDIT", "privilege": "ALL", "object_type": "TABLE", "object_name": f"{DB}.{SC}.COUNTRIES"},
                ]
            }
        }  # fmt: skip
        assert _view(contract).readers == ("GARDENER",)
        assert any(
            n.startswith("exposes[sites]: AUDIT holds COUNTRIES through ALL in security.access_control.grants")
            for n in sem.notices(contract)
        )  # fmt: skip

    def test_a_role_that_reads_one_table_only_is_named_in_the_plan(self) -> None:
        assert any(
            n == "exposes[sites]: VISITOR read SITES but not every table the semantic view "
            "GARDEN.CORE.SITES_SEMANTIC_MODEL joins (COUNTRIES), so they get no SELECT on it"
            for n in sem.notices(_contract())
        )

    def test_write_reads_too(self) -> None:
        contract = _contract()
        contract["accessPolicy"]["grants"].append(
            {"principal": "group:visitors", "permissions": ["write"], "resources": ["$.exposes[?(@.exposeId=='countries')]"]}
        )  # fmt: skip
        assert _view(contract).readers == ("GARDENER", "VISITOR")

    def test_no_reader_means_only_the_owner(self) -> None:
        contract = _contract()
        contract.pop("accessPolicy")
        assert _view(contract).readers == ()
        assert any("only its owner can query it" in n for n in sem.notices(contract))


# ── the expression guard ───────────────────────────────────────────────


COLUMNS = {"visits": "VISITS", "status": "STATUS", "opened": "OPENED", "order date": "order date"}


def _guard(text: str) -> str:
    return sem.guard_scalar(text, "x", columns=COLUMNS, alias="SITES")


class TestGuard:
    @pytest.mark.parametrize(
        "text, printed",
        [
            ("visits * 2", '"SITES"."VISITS" * 2'),
            ("COALESCE(visits, 0)", 'COALESCE("SITES"."VISITS", 0)'),
            ("IFF(status = 'open', 1, 0)", 'IFF("SITES"."STATUS" = \'open\', 1, 0)'),
            ("status ILIKE 'o%'", '"SITES"."STATUS" ILIKE \'o%\''),
            ("status IN ('a', 'b')", "\"SITES\".\"STATUS\" IN ('a', 'b')"),
            ("CAST(visits AS NUMBER(10, 2))", 'CAST("SITES"."VISITS" AS DECIMAL(10, 2))'),
            (
                "DATEDIFF('day', opened, CURRENT_DATE)",
                'DATEDIFF(DAY, "SITES"."OPENED", CURRENT_DATE)',
            ),
            ("status = 'O''Brien'", '"SITES"."STATUS" = \'O\\\'Brien\''),
            ("status = '$$ x'", '"SITES"."STATUS" = \'$$ x\''),
            ("status = 'a -- b'", '"SITES"."STATUS" = \'a -- b\''),
            ('"order date"', '"SITES"."order date"'),
            ("VISITS", '"SITES"."VISITS"'),
            ("TO_DATE(status)", 'TO_DATE("SITES"."STATUS")'),
            ("visits IS NULL", '"SITES"."VISITS" IS NULL'),
        ],
    )
    def test_accepted_and_printed_from_the_tree(self, text: str, printed: str) -> None:
        assert _guard(text) == printed

    @pytest.mark.parametrize(
        "text, said",
        [
            ("SUM(visits)", "calls"),
            ("ROW_NUMBER() OVER (ORDER BY visits)", "window"),
            ("(SELECT 1)", "not one expression"),
            ("CURRENT_ROLE()", "calls"),
            ("CURRENT_USER()", "calls"),
            ("IS_ROLE_IN_SESSION('X')", "calls"),
            ("SYSTEM$CLUSTERING_DEPTH('t')", "calls"),
            ("my_udf(visits)", "calls"),
            ("other.visits", "qualified"),
            ("unknown_col + 1", "does not declare"),
            ("visits + $var", "holds"),
            ("visits + :1", "holds"),
            ("visits + ?", "holds"),
            ("visits -- note", "comment"),
            ("visits /* note */", "comment"),
            ("visits // note", "comment"),
            ("visits; DROP TABLE t", "';'"),
            ("visits AS v", "AS"),
            ("visits, status", "not one expression"),
            ("status:path", "calls"),
            ("visits IN (SELECT 1)", "not one expression"),
            ("CAST(visits AS VARIANT)", "plain type"),
            ("DATEADD(fortnight, 1, opened)", "time unit"),
            ("visits FROM t2", "parse"),
            ("DATE_TRUNC(opened, 'month')", "time unit"),
            ("visits IS TRUE", "IS TRUE"),
            ("visits IS NOT FALSE", "IS TRUE"),
            ("status = 'a' 'b'", "side by side"),
            ("TO_DATE(status, 'YYYY-MM-DD\"T\"HH24')", "format string"),
            ("CAST(status AS DATE FORMAT 'YYYY')", "STR_TO_DATE"),
            ("x" * 2001, "characters long"),
            ("", "empty"),
            ("'unterminated", "parse"),
        ],
    )
    def test_refused(self, text: str, said: str) -> None:
        with pytest.raises(sem.ExpressionRefused) as caught:
            _guard(text)
        assert said in caught.value.reason

    def test_quoted_names_that_differ_only_by_case_stay_apart(self) -> None:
        exposure = {
            "contract": {
                "schema": [{"name": "home addr"}, {"name": "HOME ADDR"}, {"name": "postcode"}]
            }
        }
        folded, exact = sem._stored(exposure), sem._exact(exposure)
        assert (
            sem.guard_scalar('"home addr"', "x", columns=folded, alias="T", exact=exact)
            == '"T"."home addr"'
        )
        assert (
            sem.guard_scalar('"HOME ADDR"', "x", columns=folded, alias="T", exact=exact)
            == '"T"."HOME ADDR"'
        )
        assert (
            sem.guard_scalar("POSTCODE", "x", columns=folded, alias="T", exact=exact)
            == '"T"."POSTCODE"'
        )

    def test_a_derived_expression_reads_metrics_only(self) -> None:
        metrics = {"a": "A", "b": "B"}
        assert sem.guard_over_metrics("a - b * 2", "x", metrics=metrics, alias="T") == (
            '"T"."A" - "T"."B" * 2'
        )
        for text in ("a + visits", "UPPER(a)", "SUM(a)", "a > b"):
            with pytest.raises(sem.ExpressionRefused):
                sem.guard_over_metrics(text, "x", metrics=metrics, alias="T")


# ── refused and left out ───────────────────────────────────────────────


class TestRefused:
    def test_an_expression_outside_the_allowlist_is_refused_with_its_place(self) -> None:
        contract = _contract()
        _semantics(contract)["dimensions"][1]["expr"] = "CURRENT_ROLE()"
        (refusal,) = _refusals(contract)
        assert refusal.startswith(
            "exposes[sites] semantics.dimensions[1].expr calls 'CURRENT_ROLE'"
        )

    def test_a_name_that_is_not_a_plain_identifier(self) -> None:
        contract = _contract()
        _semantics(contract)["measures"][0]["name"] = "visit total"
        assert any("not a plain identifier" in r for r in _refusals(contract))

    def test_a_dimension_and_a_metric_with_one_name(self) -> None:
        contract = _contract()
        _semantics(contract)["measures"][0]["name"] = "STATUS"
        assert any("share one namespace" in r for r in _refusals(contract))

    def test_a_dimension_named_like_another_column_another_expression_reads(self) -> None:
        contract = _contract()
        _semantics(contract)["dimensions"][0].update(name="visits", expr="UPPER(status)")
        assert any(
            "is named 'VISITS', a column of the table that exposes[sites] semantics.measures[0] "
            "reads" in r
            for r in _refusals(contract)
        )

    def test_the_silent_case_a_dimension_over_its_column_rewritten_and_a_filter_on_it(self) -> None:
        # Measured: STATUS AS UPPER(STATUS) made the filter STATUS = 'open' read the dimension, and
        # the metric answered NULL with no error.
        contract = _contract()
        _semantics(contract)["dimensions"][0]["expr"] = "UPPER(status)"
        refusals = _refusals(contract)
        assert any(
            r.startswith(
                "exposes[sites] semantics.dimensions[0] is named 'STATUS', a column of the table "
                "that exposes[sites] semantics.metrics[0] reads"
            )
            for r in refusals
        ), refusals

    def test_a_rewritten_dimension_nothing_else_reads_is_held(self) -> None:
        contract = _contract()
        _semantics(contract)["dimensions"][0]["expr"] = "UPPER(status)"
        _semantics(contract)["metrics"] = []
        dims = {f.name: f.sql for f in _view(contract).dimensions}
        assert dims["STATUS"] == 'UPPER("SITES"."STATUS")'

    def test_names_compare_as_the_emitter_writes_columns(self) -> None:
        # A plain column folds to upper case and meets a plain name; a quoted-only column does not.
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"].append(
            {"name": "order status", "type": "string"}
        )
        _semantics(contract)["dimensions"].append(
            {"name": "order_status", "type": "categorical", "expr": '"order status"'}
        )
        _semantics(contract)["metrics"].append(
            {"name": "ordered", "type": "simple", "measure": "visit_total", "filter": "\"order status\" = 'x'"}
        )  # fmt: skip
        dims = {f.name: f.sql for f in _view(contract).dimensions}
        assert dims["ORDER_STATUS"] == '"SITES"."order status"'

    def test_an_aggregate_in_a_measure_expr(self) -> None:
        contract = _contract()
        _semantics(contract)["measures"][0]["expr"] = "SUM(visits)"
        assert any("measures[0].expr calls" in r for r in _refusals(contract))

    def test_hour_on_a_date(self) -> None:
        contract = _contract()
        _semantics(contract)["dimensions"][1]["typeParams"]["timeGranularity"] = "hour"
        assert any("which a date does not have" in r for r in _refusals(contract))

    def test_a_control_character_in_text(self) -> None:
        contract = _contract()
        _semantics(contract)["description"] = "bad\x07bell"
        assert any("control character" in r for r in _refusals(contract))

    @pytest.mark.parametrize("where", ["description", "synonyms"])
    def test_a_backslash_in_text(self, where: str) -> None:
        contract = _contract()
        if where == "description":
            _semantics(contract)["description"] = "ends in a backslash \\"
        else:
            contract["exposes"][0]["contract"]["schema"][0]["labels"]["synonyms"] = "x\\'y"
        assert any("or a backslash" in r for r in _refusals(contract))

    def test_a_key_column_the_provider_could_not_name(self) -> None:
        contract = _contract()
        bad = 'cc") REFERENCES X ("y'
        contract["exposes"][0]["contract"]["schema"].append({"name": bad, "type": "string"})
        _semantics(contract)["relationships"][0]["fromColumns"] = [bad]
        assert any("semantic view cannot name" in r for r in _refusals(contract))

    def test_a_column_named_like_a_keyword_is_read_as_the_column_only_quoted(self) -> None:
        columns = {"current_date": "CURRENT_DATE", "visits": "VISITS"}
        with pytest.raises(sem.ExpressionRefused) as caught:
            sem.guard_scalar("current_date", "x", columns=columns, alias="T")
        assert "reads it as something else" in caught.value.reason
        assert sem.guard_scalar('"current_date"', "x", columns=columns, alias="T") == (
            '"T"."CURRENT_DATE"'
        )

    @pytest.mark.parametrize(
        "change",
        [{"fromColumns": ["nope"]}, {"toColumns": ["nope"]}, {"toColumns": ["code", "name"]}],
    )
    def test_a_relationship_on_columns_that_are_not_declared_or_paired(
        self, change: Dict[str, Any]
    ) -> None:
        contract = _contract()
        _semantics(contract)["relationships"][0].update(change)
        assert any("not columns its two exposes declare" in r for r in _refusals(contract))

    def test_semantics_of_a_shape_the_schema_does_not_allow(self) -> None:
        contract = _contract()
        _semantics(contract)["entities"] = 5
        errors, _ = validate_snowflake_column_types(contract)
        assert any("semantics could not be read" in e for e in errors)
        with pytest.raises(UnsupportedBindingError) as caught:
            SnowflakeIacPlugin().emit(contract)
        assert caught.value.kind == "snowflake-semantic-view-invalid"

    def test_a_simple_metric_over_an_undeclared_measure(self) -> None:
        contract = _contract()
        _semantics(contract)["metrics"][0]["measure"] = "nope"
        assert any("does not declare" in r for r in _refusals(contract))

    def test_a_view_name_another_table_takes(self) -> None:
        contract = _contract()
        clash = _countries()
        clash.update(exposeId="clash")
        clash.pop("semantics")
        clash["binding"]["location"]["table"] = "SITES_SEMANTIC_MODEL"
        contract["exposes"].append(clash)
        assert any("a name exposes[clash] already takes" in r for r in _refusals(contract))

    def test_a_metric_named_like_a_column_another_expression_reads(self) -> None:
        # Measured: inside a semantic view the name hides the column, so the filtered metric
        # would aggregate the metric and be refused by Snowflake.
        contract = _contract()
        _semantics(contract)["measures"][0]["name"] = "visits"
        _semantics(contract)["metrics"] = [
            {"name": "open_visits", "type": "simple", "measure": "visits", "filter": "status = 'open'"}
        ]  # fmt: skip
        (refusal,) = _refusals(contract)
        assert refusal.startswith(
            "exposes[sites] semantics.measures[0] is named 'VISITS', a column of the table that "
            "exposes[sites] semantics.measures[2] reads"
        )
        assert "hides the column from every other expression" in refusal

    def test_a_lone_metric_named_like_its_column_is_held(self) -> None:
        contract = _contract()
        _semantics(contract)["measures"] = [{"name": "visits", "agg": "sum"}]
        _semantics(contract)["metrics"] = []
        assert [(f.name, f.sql) for f in _view(contract).metrics] == [
            ("VISITS", 'SUM("SITES"."VISITS")')
        ]

    def test_a_dimension_that_is_its_column_may_be_read(self) -> None:
        # STATUS is a dimension over the column STATUS, which the filtered metric reads.
        assert any(f.name == "OPEN_VISITS" for f in _view(_contract()).metrics)

    def test_a_metric_named_like_a_relationship_column(self) -> None:
        contract = _contract()
        _semantics(contract)["entities"].pop()  # no dimension over country_code
        _semantics(contract)["measures"].append(
            {"name": "country_code", "agg": "count_distinct", "expr": "country_code"}
        )
        refusals = _refusals(contract)
        assert any("a key or relationship of the view reads" in r for r in refusals), refusals

    def test_a_table_whose_semantics_do_not_fit_gets_no_view_and_stops_nothing(self) -> None:
        contract = _contract()
        _semantics(contract)["dimensions"][1]["expr"] = "CURRENT_ROLE()"
        assert validate_snowflake_column_types(contract) == ([], [])
        views = _module(contract)["snowflake_semantic_view"]
        assert [v["name"] for v in views.values()] == ["COUNTRIES_SEMANTIC_MODEL"]
        (line,) = [n for n in sem.notices(contract) if "no semantic view is written" in n]
        assert (
            line.startswith("exposes[sites] (table SITES)")
            and "semantics.dimensions[1].expr calls" in line
        )
        ((note, _fix),) = sem.note_findings(contract)
        assert note == line and "(table SITES)" in line


class TestRefusedConstructs:
    """What would make the view answer otherwise than the contract says: refused, not left out."""

    def test_a_non_additive_measure(self) -> None:
        contract = _contract()
        _semantics(contract)["measures"].append(
            {"name": "stock", "agg": "sum", "expr": "visits", "nonAdditiveDimension": {"name": "opened_day"}}
        )  # fmt: skip
        (refusal,) = _refusals(contract)
        assert "has a nonAdditiveDimension" in refusal and "NON ADDITIVE BY" in refusal

    @pytest.mark.parametrize("position", [1, 2])
    def test_a_ratio_or_derived_metric_with_a_filter(self, position: int) -> None:
        contract = _contract()
        _semantics(contract)["metrics"][position]["filter"] = "status = 'open'"
        (refusal,) = _refusals(contract)
        assert "metric with a filter" in refusal and "answer it unfiltered" in refusal

    @pytest.mark.parametrize(
        "change, said",
        [
            ({"joinType": "inner"}, "an inner join"),
            ({"asOf": "opened"}, "an asOf join"),
            ({"sharedColumns": ["code"]}, "shared columns"),
            ({"minChildren": 1}, "a minimum number of children"),
            ({"to": "nowhere"}, "not another Snowflake table of this product"),
            ({"to": "sites"}, "not another Snowflake table of this product"),
        ],
    )
    def test_a_relationship_it_would_answer_otherwise(
        self, change: Dict[str, Any], said: str
    ) -> None:
        contract = _contract()
        _semantics(contract)["relationships"][0].update(change)
        (refusal,) = _refusals(contract)
        assert refusal.startswith("exposes[sites] semantics.relationships[0] (site_country) has")
        assert said in refusal

    def test_a_relationship_to_a_table_with_a_validity_window(self) -> None:
        contract = _contract()
        countries = contract["exposes"][1]
        countries["contract"]["schema"] += [
            {"name": "valid_from", "type": "date"},
            {"name": "valid_to", "type": "date"},
        ]
        countries["semantics"]["entities"] = [{"name": "code", "type": "natural"}]
        countries["semantics"]["dimensions"] += [
            {"name": "valid_from", "type": "time", "typeParams": {"timeGranularity": "day", "validityParams": {"isStart": True}}},
            {"name": "valid_to", "type": "time", "typeParams": {"timeGranularity": "day", "validityParams": {"isEnd": True}}},
        ]  # fmt: skip
        refusals = _refusals(contract)
        assert any("a target with a validity window" in r for r in refusals), refusals

    def test_a_target_without_a_view_is_reported_and_so_is_the_view_that_joins_it(self) -> None:
        contract = _contract()
        contract["exposes"][1]["semantics"]["dimensions"][0]["expr"] = "CURRENT_ROLE()"
        own, joining = _refusals(contract)
        assert own.startswith("exposes[countries]")
        assert joining.startswith("exposes[sites] semantics join 'countries'")

    @pytest.mark.parametrize(
        "binding, said",
        [
            ({"format": "iceberg"}, "it is an Iceberg table"),
            ({"format": "snowflake_view", "location": {"database": DB, "schema": SC, "view": "V", "query": "SELECT 1 AS A"}}, "it is a view"),
            ({"location": {"database": DB, "schema": SC}}, "its binding names no database, schema and table"),
        ],
    )  # fmt: skip
    def test_semantics_where_no_view_is_built(self, binding: Dict[str, Any], said: str) -> None:
        contract = _contract()
        contract["exposes"][0]["binding"].update(binding)
        refusals = _refusals(contract)
        assert any(r.startswith(f"exposes[sites] declares semantics, and {said}") for r in refusals)
        notes = [note for note, _fix in sem.note_findings(contract)]
        assert any("no Snowflake semantic view is built over it" in n for n in notes)

    @pytest.mark.parametrize(
        "authz",
        [
            {"columnRestrictions": [{"principal": "group:visitors", "columns": ["status"], "access": "mask", "mask": "nullify"}]},
            {"columnRestrictions": [{"principal": "group:visitors", "tag": "pii", "access": "deny"}]},
            {"rowFilters": [{"principal": "group:visitors", "where": "status = 'open'"}]},
            {"rowFilters": [{"principal": "group:visitors", "where": "status = (SELECT 1)"}]},
        ],
    )  # fmt: skip
    def test_a_semantic_view_over_a_governed_table_is_refused(self, authz: Dict[str, Any]) -> None:
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"][3]["tags"] = ["pii"]
        contract["exposes"][0]["policy"] = {"authz": authz}
        refusals = _refusals(contract)
        assert any(
            r.startswith(
                "exposes[sites] semantics would build a semantic view over SITES, whose expose"
            )
            and "is not supported yet" in r
            for r in refusals
        ), refusals

    def test_a_semantic_view_joining_a_governed_table_is_refused(self) -> None:
        contract = _contract()
        contract["exposes"][1]["policy"] = {
            "authz": {"rowFilters": [{"principal": "group:gardeners", "where": "name = 'x'"}]}
        }
        refusals = _refusals(contract)
        assert any(
            r.startswith(
                "exposes[sites] semantics.relationships[0] (site_country) would build a semantic "
                "view over COUNTRIES"
            )
            for r in refusals
        ), refusals

    def test_an_entity_over_an_expression_is_a_dimension(self) -> None:
        contract = _contract()
        _semantics(contract)["entities"][1]["expr"] = "UPPER(country_code)"
        dims = {f.name: f.sql for f in _view(contract).dimensions}
        assert dims["COUNTRY"] == 'UPPER("SITES"."COUNTRY_CODE")'


class TestDescriptive:
    """What no answer depends on: named in the plan, never a validate warning."""

    def test_the_parts_the_view_does_not_carry_are_named_in_the_plan(self) -> None:
        contract = _contract()
        semantics = _semantics(contract)
        semantics.update(
            name="Garden site model", defaultAggTimeDimension="opened_day", tags=["garden"]
        )
        semantics["measures"][0].update(aggTimeDimension="opened_day", createMetric=False)
        semantics["metrics"][0]["owner"] = "grounds-team"
        view = _view(contract)
        assert view.descriptive == [
            "name (the view is named after its table)",
            "defaultAggTimeDimension",
            "tags",
            "labels.ai-example-questions",
            "measures[0].aggTimeDimension",
            "metrics[0].owner",
            "measures[0].createMetric (every measure is a metric of the view)",
        ]
        lines = [n for n in sem.notices(contract) if "not carried" in n]
        assert lines == [
            "exposes[sites] semantics: " + ", ".join(view.descriptive) + " are not carried into "
            "the semantic view GARDEN.CORE.SITES_SEMANTIC_MODEL (descriptive only: no answer of the "
            "view changes)"
        ]
        assert validate_snowflake_column_types(contract) == ([], [])

    def test_a_name_that_is_the_tables_is_not_named(self) -> None:
        contract = _contract()
        _semantics(contract)["name"] = "sites"
        assert "name (the view is named after its table)" not in _view(contract).descriptive

    def test_semantics_with_no_dimension_or_metric_get_no_view_and_a_notice(self) -> None:
        contract = _contract()
        contract["exposes"][0]["semantics"] = {"description": "Just words.", "tags": ["garden"]}
        plan = sem.plan_semantic_views(contract)
        assert [v.expose_id for v in plan.views] == ["countries"]
        assert plan.descriptive_only == ["exposes[sites]"]
        assert any(
            n == "exposes[sites]: its semantics hold no dimension and no metric, so no semantic view is built for it"
            for n in sem.notices(contract)
        )  # fmt: skip


# ── the module ─────────────────────────────────────────────────────────


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(build_module(SnowflakeIacPlugin(), contract))["resource"]


class TestEmit:
    def test_the_view_reads_its_tables_from_the_module(self) -> None:
        resources = _module(_contract())
        key = "garden_visits_GARDEN_CORE_SITES__semantic_view"
        body = resources["snowflake_semantic_view"][key]
        table = "snowflake_table.garden_visits_GARDEN_CORE_SITES"
        assert body["name"] == "SITES_SEMANTIC_MODEL"
        assert body["database"] == f"${{{table}.database}}"
        assert body["schema"] == f"${{{table}.schema}}"
        assert body["tables"][0]["table_name"] == f"${{{table}.fully_qualified_name}}"
        assert body["tables"][0]["primary_key"] == ["SITE_ID"]
        assert body["comment"].startswith("Visits to garden sites.")
        assert body["lifecycle"] == {"replace_triggered_by": [f"terraform_data.{key}_definition"]}
        assert body["metrics"][0] == {
            "semantic_expression": [
                {
                    "qualified_expression_name": '"SITES"."VISIT_TOTAL"',
                    "sql_expression": 'SUM("SITES"."VISITS")',
                    "comment": "All visits",
                }
            ]
        }
        assert body["relationships"][0]["referenced_table_name_or_alias"] == [
            {"table_alias": "COUNTRIES"}
        ]
        digest = resources["terraform_data"][f"{key}_definition"]["input"]
        assert len(digest) == 64

    def test_select_on_the_view_for_each_reader_replaced_with_it(self) -> None:
        resources = _module(_contract())
        key = "garden_visits_GARDEN_CORE_SITES__semantic_view"
        grants = {
            name: body
            for name, body in resources["snowflake_grant_privileges_to_account_role"].items()
            if name.startswith(key)
        }
        (body,) = grants.values()
        assert body["account_role_name"] == "GARDENER"
        assert body["privileges"] == ["SELECT"]
        assert body["on_schema_object"] == {
            "object_type": "SEMANTIC VIEW",
            "object_name": f"${{snowflake_semantic_view.{key}.fully_qualified_name}}",
        }
        assert body["lifecycle"] == {"replace_triggered_by": [f"terraform_data.{key}_definition"]}

    def test_select_on_the_view_waits_for_the_table_grants(self) -> None:
        contract = _contract()
        contract["security"] = {
            "access_control": {
                "grants": [
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES"},
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.COUNTRIES"},
                ]
            }
        }  # fmt: skip
        grants = _module(contract)["snowflake_grant_privileges_to_account_role"]
        key = "garden_visits_GARDEN_CORE_SITES__semantic_view"
        view_grants = {b["account_role_name"]: b for n, b in grants.items() if n.startswith(key)}
        assert view_grants["GARDENER"]["depends_on"] == [
            "snowflake_grant_privileges_to_account_role."
            "garden_visits_garden_visits_GARDEN_CORE_COUNTRIES_access_GARDENER",
            "snowflake_grant_privileges_to_account_role."
            "garden_visits_garden_visits_GARDEN_CORE_SITES_access_GARDENER",
        ]
        assert view_grants["AUDIT"]["depends_on"] == [
            "snowflake_grant_privileges_to_account_role.garden_visits_grant_AUDIT_SELECT_GARDEN_CORE_COUNTRIES",
            "snowflake_grant_privileges_to_account_role.garden_visits_grant_AUDIT_SELECT_GARDEN_CORE_SITES",
        ]

    def test_a_reader_without_a_table_grant_in_the_module_gets_no_view(self) -> None:
        resources = _module(_contract())
        key = "garden_visits_GARDEN_CORE_SITES__semantic_view"
        view = _view(_contract())
        grants = resources["snowflake_grant_privileges_to_account_role"]
        del grants["garden_visits_garden_visits_GARDEN_CORE_COUNTRIES_access_GARDENER"]
        assert sem._table_grants_of(resources, view, "GARDENER") is None
        assert any(n.startswith(key) for n in grants)

    def test_the_digest_moves_with_the_definition_and_not_with_the_comment(self) -> None:
        base = _view(_contract()).digest
        commented = _contract()
        _semantics(commented)["description"] = "Another text."
        assert _view(commented).digest == base
        changed = _contract()
        _semantics(changed)["measures"][0]["expr"] = "visits + 0"
        assert _view(changed).digest != base
        synonym = _contract()
        synonym["exposes"][0]["contract"]["schema"][0]["labels"]["synonyms"] = "other"
        assert _view(synonym).digest != base

    def test_the_provider_flag_and_a_contract_with_no_semantics(self) -> None:
        assert (
            sem.PREVIEW_FEATURE in SnowflakeIacPlugin().provider_block()["preview_features_enabled"]
        )
        contract = _contract()
        for expose in contract["exposes"]:
            expose.pop("semantics")
        resources = _module(contract)
        assert "snowflake_semantic_view" not in resources
        assert not [k for k in resources.get("terraform_data", {}) if sem.ADDRESS_MARK in k]

    def test_the_plan_notice_names_the_view_its_readers_and_the_policies(self) -> None:
        lines = SnowflakeIacPlugin().plan_notices(_contract())
        assert any(
            line.startswith("exposes[sites]: semantics become the semantic view GARDEN.CORE.SITES_SEMANTIC_MODEL")
            and "SELECT on it goes to GARDENER" in line
            and "until the apply has created it again, its queries fail" in line
            and "A change to its comment alone is made in place" in line
            for line in lines
        )  # fmt: skip

    def test_emit_is_stable(self) -> None:
        first = build_module(SnowflakeIacPlugin(), _contract())
        assert build_module(SnowflakeIacPlugin(), copy.deepcopy(_contract())) == first


class TestScanFixes:
    def test_a_view_no_role_reads_writes_no_empty_grant_map(self) -> None:
        contract = _contract()
        contract.pop("accessPolicy")
        resources = _module(contract)
        assert "snowflake_semantic_view" in resources
        assert resources.get("snowflake_grant_privileges_to_account_role", {"x": 1}) != {}

    @pytest.mark.parametrize("privilege", ["select", " SELECT ", "Select"])
    def test_a_legacy_select_in_any_case_reads_and_is_granted(self, privilege: str) -> None:
        contract = _contract()
        contract["security"] = {
            "access_control": {
                "grants": [
                    {"role": "AUDIT", "privilege": privilege, "object_type": "TABLE", "object_name": f"{DB}.{SC}.{t}"}
                    for t in ("SITES", "COUNTRIES")
                ]
            }
        }  # fmt: skip
        assert "AUDIT" in _view(contract).readers
        grants = _module(contract)["snowflake_grant_privileges_to_account_role"]
        key = "garden_visits_GARDEN_CORE_SITES__semantic_view"
        assert any(
            n.startswith(key) and b["account_role_name"] == "AUDIT" for n, b in grants.items()
        )

    def test_a_quoted_and_an_unquoted_legacy_role_are_one_role(self) -> None:
        contract = _contract()
        contract["security"] = {
            "access_control": {
                "grants": [
                    {"role": '"Analyst"', "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES"},
                    {"role": "Analyst", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.COUNTRIES"},
                ]
            }
        }  # fmt: skip
        assert "Analyst" in _view(contract).readers

    def test_reordered_relationships_keep_the_digest(self) -> None:
        def with_regions() -> Dict[str, Any]:
            contract = _contract()
            regions = _countries()
            regions.update(exposeId="regions")
            regions.pop("semantics")
            regions["binding"]["location"]["table"] = "REGIONS"
            contract["exposes"].append(regions)
            contract["exposes"][0]["contract"]["schema"].append(
                {"name": "region_code", "type": "string"}
            )
            _semantics(contract)["relationships"].append(
                {"name": "site_region", "to": "regions", "fromColumns": ["region_code"], "toColumns": ["code"], "cardinality": "many_to_one"}
            )  # fmt: skip
            return contract

        base = with_regions()
        reordered = with_regions()
        _semantics(reordered)["relationships"].reverse()
        assert _view(reordered).digest == _view(base).digest

    def test_two_unique_entities_on_one_column_are_one_key(self) -> None:
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"].append({"name": "plot_no", "type": "string"})
        _semantics(contract)["entities"] += [
            {"name": "plot", "type": "unique", "expr": "plot_no"},
            {"name": "plot_again", "type": "unique", "expr": "plot_no"},
        ]
        assert _view(contract).tables[0].unique == [("PLOT_NO",)]

    def test_an_error_inside_the_parser_is_a_refusal_naming_the_expression(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sqlglot

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise AttributeError("'NoneType' object has no attribute 'is_type'")

        monkeypatch.setattr(sqlglot, "parse_one", broken)
        with pytest.raises(sem.ExpressionRefused) as caught:
            sem.guard_scalar("DATE_TRUNC(visits)", "x", columns=COLUMNS, alias="SITES")
        assert "does not parse" in caught.value.reason


class TestKeyCollision:
    def test_two_tables_whose_names_fold_to_one_module_name_get_no_view(self) -> None:
        contract = _contract()
        contract.pop("accessPolicy")
        contract["exposes"][0]["binding"]["location"]["table"] = "SITES-EU"
        _semantics(contract).pop("relationships")
        other = _countries()
        other.update(exposeId="secret")
        other.pop("semantics")
        other["binding"]["location"]["table"] = "SITES_EU"
        contract["exposes"].append(other)
        contract["security"] = {
            "access_control": {
                "grants": [{"role": "LEG", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES-EU"}]
            }
        }  # fmt: skip
        refusals = _refusals(contract)
        assert any(
            r.startswith("exposes[sites] semantics would build a semantic view over GARDEN.CORE.SITES-EU")
            and "GARDEN.CORE.SITES_EU" in r
            for r in refusals
        ), refusals  # fmt: skip

    def test_a_legacy_grant_on_another_object_never_grants_the_view(self) -> None:
        contract = _contract()
        contract["security"] = {
            "access_control": {
                "grants": [
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.SITES"},
                    {"role": "AUDIT", "privilege": "SELECT", "object_type": "TABLE", "object_name": f"{DB}.{SC}.COUNTRIES"},
                ]
            }
        }  # fmt: skip
        resources = _module(contract)
        view = _view(contract)
        grants = resources["snowflake_grant_privileges_to_account_role"]
        legacy = "garden_visits_grant_AUDIT_SELECT_GARDEN_CORE_COUNTRIES"
        # The same grant pointed at another object (its depends_on still names the table):
        grants[legacy]["on_schema_object"]["object_name"] = f"{DB}.{SC}.OTHER"
        assert sem._table_grants_of(resources, view, "AUDIT") is None


class TestAttribution:
    def test_every_resource_the_view_adds_is_classified(self) -> None:
        from fluid_build.attribution import keys
        from fluid_build.attribution.block import classify_resources

        contract = _contract()
        with keys.use_environment("prod"):
            lines = classify_resources(
                "snowflake", SnowflakeIacPlugin().emit(contract), keys.attribution_values(contract)
            )
        assert lines["unclassified"] == []
        assert {"snowflake_semantic_view", "terraform_data"} <= {
            u["type"] for u in lines["uncarried"]
        }


class TestDataLossGate:
    _VIEW = "snowflake_semantic_view.garden_visits_GARDEN_CORE_SITES__semantic_view"
    _DIGEST = "terraform_data.garden_visits_GARDEN_CORE_SITES__semantic_view_definition"
    _STEP = "snowflake_execute.garden_visits_GARDEN_CORE_SITES_dmf_schedule"

    def test_a_replaced_view_does_not_reach_the_data_loss_gate(self) -> None:
        from fluid_build.cli._apply_opentofu_engine import (
            _data_bearing_changes,
            _data_loss_blocked,
        )

        removals = [
            (self._VIEW, "snowflake_semantic_view"),
            (self._DIGEST, "terraform_data"),
            ("snowflake_grant_privileges_to_account_role.g", "snowflake_grant_privileges_to_account_role"),
        ]  # fmt: skip
        changes = {"add": 3, "change": 0, "remove": 3}
        counted, _revoked = _data_bearing_changes(changes, removals, SnowflakeIacPlugin())
        assert counted["remove"] == 0
        assert not _data_loss_blocked(counted, False)
        table = [("snowflake_table.garden_visits_GARDEN_CORE_SITES", "snowflake_table")]
        counted, _revoked = _data_bearing_changes(
            {"add": 0, "change": 0, "remove": 1}, table, SnowflakeIacPlugin()
        )
        assert counted["remove"] == 1  # a table still holds data

    @pytest.mark.parametrize(
        "addresses, label",
        [
            ([_STEP], "Snowflake data metric function steps that a rebuilt table replaces"),
            ([_VIEW, _DIGEST], "Snowflake semantic views and their definitions, which the contract creates again"),
            (
                [_STEP, _VIEW],
                "Snowflake data metric function steps that a rebuilt table replaces, and semantic "
                "views and their definitions, which the contract creates again",
            ),
            (["aws_glue_job.loans_build"], ""),
        ],
    )  # fmt: skip
    def test_the_label_names_only_the_kinds_present(self, addresses: List[str], label: str) -> None:
        assert SnowflakeIacPlugin().retired_definitions_label(addresses) == label

    @pytest.mark.parametrize(
        "label, shown",
        [
            ("Some kind", "Some kind"),
            (lambda addresses: f"{len(addresses)} things", "2 things"),
            (lambda addresses: 3, "what a removed build ran with (its artifacts, role, log group and job)"),
            (lambda addresses: 1 / 0, "what a removed build ran with (its artifacts, role, log group and job)"),
        ],
    )  # fmt: skip
    def test_the_gate_takes_a_text_or_a_callable_label(self, label: Any, shown: str) -> None:
        from fluid_build.cli._apply_opentofu_engine import _no_data_line

        class Plugin:
            retired_definitions_label = label

        if callable(label):
            plugin: Any = type("P", (), {"retired_definitions_label": staticmethod(label)})()
        else:
            plugin = Plugin()
        line = _no_data_line(plugin, [self._VIEW, self._DIGEST])
        assert line == (
            f"  Not gated: 2 resource(s) that hold no data: {shown}: {self._VIEW}, {self._DIGEST}"
        )

    def test_its_own_removals_hold_no_data(self) -> None:
        key = "garden_visits_GARDEN_CORE_SITES__semantic_view"
        removals = [
            (f"snowflake_semantic_view.{key}", "snowflake_semantic_view"),
            (f"terraform_data.{key}_definition", "terraform_data"),
            ("snowflake_table.garden_visits_GARDEN_CORE_SITES", "snowflake_table"),
            (f"snowflake_table.{key}", "snowflake_table"),
            ("terraform_data.x__semantic_view_definition_more", "terraform_data"),
            ("terraform_data.other_dmf_table", "terraform_data"),
            ("snowflake_semantic_view.someone_elses_view", "snowflake_semantic_view"),
        ]
        assert sem.semantic_view_definitions(removals) == [
            f"snowflake_semantic_view.{key}",
            f"terraform_data.{key}_definition",
        ]


# ── count over "*" ─────────────────────────────────────────────────────


def _counting(agg: str) -> Dict[str, Any]:
    contract = _contract()
    semantics = _semantics(contract)
    semantics["measures"].append({"name": "row_total", "agg": agg, "expr": "*"})
    semantics["metrics"].append(
        {"name": "open_rows", "type": "simple", "measure": "row_total", "filter": "status = 'open'"}
    )
    return contract


def test_count_over_a_star_counts_rows() -> None:
    fields = {f.name: f.sql for f in _view(_counting("count")).metrics}
    assert fields["ROW_TOTAL"] == "COUNT(1)"
    assert fields["OPEN_ROWS"] == 'COUNT(CASE WHEN "SITES"."STATUS" = \'open\' THEN 1 END)'


@pytest.mark.parametrize("agg", ["count_distinct", "sum", "average", "min", "max", "median"])
def test_every_other_aggregate_over_a_star_is_refused(agg: str) -> None:
    assert any("only count takes '*'" in r for r in _refusals(_counting(agg)))


# ── a grain only over a date, a timestamp or a time ────────────────────


def _no_view(contract: Dict[str, Any], expose_id: str = "sites") -> str:
    """The one line the plan prints for the expose that gets no view."""
    plan = sem.plan_semantic_views(contract)
    assert expose_id not in {v.expose_id for v in plan.views}
    (line,) = [
        n
        for n in sem.notices(contract)
        if n.startswith(f"exposes[{expose_id}]") and "no semantic view is written" in n
    ]
    return line


@pytest.mark.parametrize(
    "column_type",
    ["string", "VARCHAR(10)", "text", "CHAR", "NUMBER(8,0)", "integer", "boolean", "variant"],
)
@pytest.mark.parametrize("grain", ["day", "month", "hour"])
def test_a_grain_over_another_type_means_no_view(column_type: str, grain: str) -> None:
    line = _no_view(_with_grain(column_type, grain))
    assert "not known to be a date, timestamp or time" in line and grain in line


def _with_grain(column_type: str, grain: str) -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"].append({"name": "held_at", "type": column_type})
    _semantics(contract)["dimensions"].append(
        {
            "name": "held",
            "type": "time",
            "expr": "held_at",
            "typeParams": {"timeGranularity": grain},
        }
    )
    return contract


@pytest.mark.parametrize(
    "column_type", ["timestamp", "TIMESTAMP_NTZ(9)", "timestamp_tz", "TIMESTAMP_LTZ", "datetime"]
)
def test_a_grain_over_a_timestamp_column_is_written(column_type: str) -> None:
    fields = {f.name: f.sql for f in _view(_with_grain(column_type, "day")).dimensions}
    assert fields["HELD"] == 'DATE_TRUNC(\'DAY\', "SITES"."HELD_AT")'


@pytest.mark.parametrize("grain", ["hour", "minute"])
def test_a_time_column_takes_the_grains_of_a_day(grain: str) -> None:
    fields = {f.name: f.sql for f in _view(_with_grain("time", grain)).dimensions}
    assert fields["HELD"] == f'DATE_TRUNC(\'{grain.upper()}\', "SITES"."HELD_AT")'


@pytest.mark.parametrize("grain", ["day", "month"])
def test_a_time_column_takes_no_grain_of_a_date(grain: str) -> None:
    assert "takes that grain" in _no_view(_with_grain("time", grain))


def _over(expr: str, grain: str) -> Dict[str, Any]:
    contract = _with_grain("date", grain)
    columns = contract["exposes"][0]["contract"]["schema"]
    columns.append({"name": "noted", "type": "string"})
    columns.append({"name": "logged", "type": "timestamp"})
    _semantics(contract)["dimensions"][-1]["expr"] = expr
    return contract


@pytest.mark.parametrize(
    "expr",
    [
        "(held_at)",
        "CAST(noted AS DATE)",
        "TRY_CAST(noted AS TIMESTAMP)",
        "noted::date",
        "TO_DATE(noted)",
        "DATE_TRUNC('month', held_at)",
        "DATEADD(day, 1, held_at)",
        "DATEADD(hour, 1, held_at)",
        "LAST_DAY(logged)",
        "CURRENT_DATE",
        "CURRENT_TIMESTAMP",
        "NULLIF(held_at, noted)",
        "COALESCE(held_at, CAST(noted AS DATE))",
        "CASE WHEN status = 'open' THEN held_at ELSE NULL END",
        "IFF(status = 'open', held_at, held_at)",
        "GREATEST(held_at, held_at)",
        "LEAST(logged, logged)",
        "NULLIF(held_at, held_at)",
    ],
)
def test_a_grain_is_written_over_what_is_known_to_be_in_time(expr: str) -> None:
    fields = {f.name: f.sql for f in _view(_over(expr, "month")).dimensions}
    assert fields["HELD"].startswith("DATE_TRUNC('MONTH', ")


@pytest.mark.parametrize(
    "expr",
    [
        "noted",
        "SUBSTRING(noted, 1, 10)",
        "COALESCE(held_at, noted)",
        "COALESCE(held_at, logged)",
        "CASE WHEN status = 'open' THEN held_at ELSE noted END",
        "IFF(status = 'open', held_at, noted)",
        "DATEADD(day, 1, noted)",
        "CAST(held_at AS VARCHAR)",
    ],
)
def test_a_grain_over_an_expression_of_no_known_kind_means_no_view(expr: str) -> None:
    assert "not known to be a date" in _no_view(_over(expr, "month"))


@pytest.mark.parametrize("expr", ["CAST(logged AS DATE)", "TO_DATE(logged)", "(held_at)"])
def test_an_hour_over_a_date_means_no_view_also_through_a_cast(expr: str) -> None:
    assert "which a date does not have" in _no_view(_over(expr, "hour"))


def test_a_date_at_day_is_written_as_it_is() -> None:
    fields = {f.name: f.sql for f in _view(_with_grain("date", "day")).dimensions}
    assert fields["HELD"] == '"SITES"."HELD_AT"'


# ── an aggregate that takes numbers ────────────────────────────────────


def _aggregated(agg: str, expr: str, column_type: str = "string") -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"].append({"name": "held", "type": column_type})
    measure = {"name": "held_total", "agg": agg, "expr": expr}
    _semantics(contract)["measures"].append(measure)
    return contract


@pytest.mark.parametrize("agg", ["sum", "avg", "median", "percentile"])
@pytest.mark.parametrize("column_type", ["string", "boolean", "date", "timestamp", "time"])
def test_a_number_aggregate_over_another_column_means_no_view(agg: str, column_type: str) -> None:
    assert "takes numbers only" in _no_view(_aggregated(agg, "(held)", column_type))


@pytest.mark.parametrize("agg", ["sum", "avg", "median", "percentile"])
@pytest.mark.parametrize("column_type", ["integer", "float", "decimal(10,2)", "number"])
def test_a_number_aggregate_over_a_number_is_written(agg: str, column_type: str) -> None:
    assert _refusals(_aggregated(agg, "held", column_type)) == []


@pytest.mark.parametrize("agg", ["min", "max", "count", "count_distinct"])
@pytest.mark.parametrize("column_type", ["string", "boolean", "date"])
def test_the_other_aggregates_take_any_type(agg: str, column_type: str) -> None:
    assert _refusals(_aggregated(agg, "held", column_type)) == []


@pytest.mark.parametrize(
    "expr",
    [
        "CAST(held AS DATE)",
        "COALESCE(held = 'yes', FALSE)",
        "held = 'yes'",
        "CASE WHEN held = 'yes' THEN 1 ELSE held END",
    ],
)
def test_a_number_aggregate_over_what_is_no_number_means_no_view(expr: str) -> None:
    assert "takes numbers only" in _no_view(_aggregated("sum", expr))


def test_the_filter_of_a_metric_is_not_read_as_what_is_aggregated() -> None:
    contract = _aggregated("sum", "CASE WHEN held = 'yes' THEN 1 ELSE 0 END")
    _semantics(contract)["metrics"].append(
        {"name": "kept", "type": "simple", "measure": "held_total", "filter": "held = 'no'"}
    )
    assert _refusals(contract) == []


#: What Snowflake answers, measured: the kind of each expression over these columns.
_COLUMNS = {
    "N": "number",
    "F": "number",
    "TX": "text",
    "B": "boolean",
    "D": "date",
    "TS": "timestamp",
    "TM": "time",
}
_MEASURED = {
    "number": [
        "N", "1", "-N", "N + 1", "N - F", "N * 2", "N / 2", "MOD(N, 2)", "N % 2", "D - D",
        "ABS(N)", "ROUND(F, 1)", "FLOOR(F)", "CEIL(F)", "SQRT(N)", "POWER(N, 2)", "EXP(F)",
        "LN(N)", "LOG(10, N)", "SIGN(N)", "LENGTH(TX)", "POSITION('a' IN TX)",
        "CHARINDEX('a', TX)", "EXTRACT(YEAR FROM D)", "EXTRACT(EPOCH_SECOND FROM TS)",
        "YEAR(D)", "MONTH(D)", "DAY(D)", "QUARTER(D)", "WEEK(D)", "HOUR(TS)", "MINUTE(TS)",
        "SECOND(TS)", "DAYOFWEEK(D)", "DAYOFYEAR(D)", "DATEDIFF('day', D, TS)",
        "TIMESTAMPDIFF('hour', TS, TS)", "CAST(TX AS DECIMAL(10, 2))", "CAST(TX AS INT)",
        "CAST(TX AS DOUBLE)", "TRY_CAST(TX AS DECIMAL)", "CAST(B AS INT)",
        "CASE WHEN TX = 'open' THEN 1 ELSE 0 END", "CASE WHEN B THEN N END", "IFF(B, 1, 0)",
        "COALESCE(N, 0)", "NULLIF(N, 0)", "NVL2(TX, 1, 0)", "DECODE(TX, 'a', 1, 0)",
        "DECODE(TX, 'a', 1)", "GREATEST(N, 1)", "LEAST(N, 1)",
    ],
    "boolean": [
        "COALESCE(B, FALSE)", "TX = 'open'", "B", "B AND B", "B OR B", "NOT B", "TX IS NULL",
        "N > 1", "N IN (1, 2)", "N BETWEEN 1 AND 2", "TX LIKE 'a%'", "STARTSWITH(TX, 'a')",
        "ENDSWITH(TX, 'a')", "CONTAINS(TX, 'a')", "EQUAL_NULL(N, N)",
    ],
    "date": [
        "D + 1", "CURRENT_DATE", "LAST_DAY(D)", "LAST_DAY(TS)", "DATEADD(day, 1, D)",
        "DATE_TRUNC('month', D)", "NULLIF(D, TS)", "TO_DATE(TX)",
    ],
    "timestamp": [
        "CURRENT_TIMESTAMP", "DATEADD(hour, 1, D)", "DATEADD(month, 1, TS)", "COALESCE(TS, TS)",
    ],
    "time": ["DATEADD(hour, 1, TM)"],
    None: [
        "N + TX", "TX + 1", "ABS(TX)", "CASE WHEN B THEN N ELSE TX END", "COALESCE(D, TS)",
        "GREATEST(D, TS)", "TS - TS", "DECODE(TX, 'a', 1, TX)", "NVL2(TX, 1, TX)",
    ],
}  # fmt: skip


@pytest.mark.parametrize(
    ("expr", "kind"), [(expr, kind) for kind, listed in _MEASURED.items() for expr in listed]
)
def test_the_kind_of_an_expression(expr: str, kind: str) -> None:
    printed = sem.guard_scalar(expr, "x", columns={c.lower(): c for c in _COLUMNS}, alias="T")
    assert sem._kind(sem._expression(printed), _COLUMNS) == kind


# ── the text of a view is masked ─────────────────────────────────────────

_SECRET = "plum-orchard-4471"  # pragma: allowlist secret


def _with_secret(place: str) -> Dict[str, Any]:
    contract = _contract()
    contract["builds"] = [{"id": "main", "properties": {"password": _SECRET}}]
    semantics = _semantics(contract)
    columns = contract["exposes"][0]["contract"]["schema"]
    text = f"Ask at the gate for {_SECRET}."
    if place == "description":
        semantics["description"] = text
    elif place == "ai-instructions":
        semantics["labels"]["ai-instructions"] = text
    elif place == "table synonym":
        semantics["labels"]["ai-synonyms"] = text
    elif place == "column synonym":
        columns[3]["labels"] = {"synonyms": text}
    elif place == "dimension description":
        semantics["dimensions"][0]["description"] = text
    else:
        semantics["measures"][0]["description"] = text
    return contract


@pytest.mark.parametrize("place", ["ai-instructions", "table synonym", "column synonym"])
def test_a_secret_of_the_contract_is_refused_in_a_label_that_a_view_shows(place: str) -> None:
    with pytest.raises(UnsupportedBindingError, match="holds a credential") as refused:
        _module(_with_secret(place))
    assert _SECRET not in f"{refused.value} {refused.value.remediation}"


@pytest.mark.parametrize("place", ["description", "dimension description", "metric description"])
def test_a_secret_of_the_contract_is_masked_in_the_text_of_a_view(place: str) -> None:
    contract = _with_secret(place)
    resources = _module(contract)
    written = json.dumps(
        [resources["snowflake_semantic_view"], resources.get("terraform_data", {})]
    )
    assert _SECRET not in written
    assert "Ask at the gate for " in written


@pytest.mark.parametrize("place", ["dimensions", "filter", "measures"])
def test_a_secret_written_as_a_literal_of_an_expression_is_refused_and_not_shown(
    place: str,
) -> None:
    contract = _with_secret("description")
    semantics = _semantics(contract)
    expr = f"CASE WHEN status = '{_SECRET}' THEN 'a' ELSE status END"
    if place == "dimensions":
        semantics["dimensions"].append({"name": "gate", "type": "categorical", "expr": expr})
    elif place == "measures":
        semantics["measures"].append({"name": "gates", "agg": "count", "expr": expr})
    else:
        semantics["metrics"][0]["filter"] = f"status = '{_SECRET}'"
    refusals = _refusals(contract)
    assert any(
        "looks like a secret" in r and f"semantics.{'metrics' if place == 'filter' else place}" in r
        for r in refusals
    ), refusals
    assert not any(_SECRET in r for r in refusals)


def _with_literal(literal: str) -> Dict[str, Any]:
    contract = _with_secret("description")
    _semantics(contract)["dimensions"].append(
        {
            "name": "gate",
            "type": "categorical",
            "expr": f"CASE WHEN status = '{literal}' THEN 'a' ELSE status END",
        }
    )
    return contract


@pytest.mark.parametrize("literal", ["open", "2024-01-01", "EU-WEST-1", "key", "a.b.c"])
def test_an_ordinary_literal_is_written(literal: str) -> None:
    assert _refusals(_with_literal(literal)) == []


def test_a_url_password_written_as_a_literal_is_refused() -> None:
    refusals = _refusals(_with_literal("https://user:x1y2z3@h.test/"))
    assert any("looks like a secret" in r and "x1y2z3" not in r for r in refusals), refusals


#: Made-up values in the shapes of credentials, put together from parts.
_TOKENS = (
    "gh" + "p_" + "a1B2c3D4e5F6g7H8i9J0" + "k1L2m3N4o5P6",
    "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "AK" + "IA" + "QWERTYUIOP123456",
    "Bear" + "er " + "abc123DEF456" + "ghi789JKL012mno345",  # pragma: allowlist secret
    "pass" + "word=" + "Tr0ub4dor-made-up",
)


@pytest.mark.parametrize("literal", _TOKENS, ids=["github", "stripe", "aws", "bearer", "pair"])
def test_a_literal_in_the_shape_of_a_credential_means_no_view(literal: str) -> None:
    line = _no_view(_with_literal(literal))
    assert "looks like a secret" in line and literal not in line
    views = _module(_with_literal(literal)).get("snowflake_semantic_view", {})
    # The countries keep theirs.
    assert "SITES_SEMANTIC_MODEL" not in {view["name"] for view in views.values()}
    assert literal not in json.dumps(views)


@pytest.mark.parametrize(
    "written, held",
    [
        ("plum''orchard-4471", "plum'orchard-4471"),
        ("plum\\\\orchard-4471", "plum\\orchard-4471"),
        ("plum\\norchard-4471", "plum\norchard-4471"),
        ("plum\\torchard-4471", "plum\torchard-4471"),
    ],
    ids=["quote", "backslash", "newline", "tab"],
)
def test_a_held_secret_is_found_as_it_reads_not_as_sql_writes_it(written: str, held: str) -> None:
    contract = _with_literal(written)
    contract["labels"] = {"service_password": held}
    line = _no_view(contract)
    assert "matches a credential of the contract" in line and "orchard" not in line


def test_a_secret_of_the_contract_written_as_a_number_means_no_view() -> None:
    contract = _contract()
    contract["labels"] = {"service_password": "4815" + "1623"}
    _semantics(contract)["dimensions"].append(
        {"name": "gate", "type": "categorical", "expr": "visits = 4815" + "1623"}
    )
    line = _no_view(contract)
    assert "matches a credential of the contract" in line and "4815" not in line


def test_a_secret_is_masked_in_a_name_written_in_upper_case() -> None:
    contract = _contract()
    contract["builds"] = [{"id": "main", "properties": {"password": _SECRET}}]
    name = _SECRET.replace("-", "_")
    contract["builds"][0]["properties"]["token"] = name
    _semantics(contract)["dimensions"].append(
        {"name": name, "type": "categorical", "expr": "CURRENT_ROLE()"}
    )
    _semantics(contract)["dimensions"].append(
        {"name": name, "type": "categorical", "expr": "status"}
    )
    said = " ".join(
        [*sem.notices(contract), *(n + f for n, f in sem.note_findings(contract))]
        + [str(sem.removal_refusal(contract, _removals(contract)))]
    )
    assert name.upper() not in said and name not in said


def test_synonyms_that_are_equal_once_masked_are_written_once() -> None:
    contract = _with_secret("description")
    contract["builds"][0]["properties"]["token"] = "quince-hedge-9002"
    columns = contract["exposes"][0]["contract"]["schema"]
    columns[3]["labels"] = {"synonyms": f"{_SECRET}; quince-hedge-9002"}
    (status,) = [f for f in _view(contract).dimensions if f.name == "STATUS"]
    assert len(status.synonyms) == 1 and _SECRET not in status.synonyms[0]


def test_a_joined_table_brings_its_text_along_masked() -> None:
    contract = _with_secret("description")
    countries = contract["exposes"][1]["semantics"]["dimensions"][0]
    countries["description"] = f"Ask at the gate for {_SECRET}."
    assert _SECRET not in json.dumps([f.body() for f in _view(contract).dimensions])


# ── quotes in the text ─────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["the site's plot", "the '' two quotes ''", "'; --"])
def test_quotes_in_a_text_reach_the_module_as_written(text: str) -> None:
    """The provider writes the comment and each synonym as a Snowflake string and escapes the
    quotes (``test_snowflake_semantics_live.py`` reads them back)."""
    contract = _contract()
    _semantics(contract)["description"] = text
    _semantics(contract)["labels"] = {}
    contract["exposes"][0]["contract"]["schema"][3]["labels"] = {"synonyms": text}
    body = _module(contract)["snowflake_semantic_view"][
        "garden_visits_GARDEN_CORE_SITES__semantic_view"
    ]
    assert body["comment"] == text
    (synonyms,) = [
        d["synonym"]
        for d in body["dimensions"]
        if d["qualified_expression_name"] == '"SITES"."STATUS"'
    ]
    assert synonyms == [part.strip() for part in text.split(";")]


# ── a view is written whole, or not at all ─────────────────────────────


def _twins() -> Dict[str, Any]:
    contract = _contract()
    twin = copy.deepcopy(contract["exposes"][1])
    twin["exposeId"] = "nations"
    contract["exposes"].append(twin)
    return contract


@pytest.mark.parametrize("reverse", [False, True])
def test_two_exposes_with_semantics_on_one_table_get_no_view(reverse: bool) -> None:
    contract = _twins()
    if reverse:
        contract["exposes"].reverse()
    plan = sem.plan_semantic_views(contract)
    assert plan.views == []  # the sites view joins the countries
    assert {u.expose_id for u in plan.unwritten} == {"sites", "countries", "nations"}
    for expose in ("countries", "nations"):
        assert "exposes[countries] and exposes[nations]" in _no_view(contract, expose)
    held = _module(_contract())["snowflake_semantic_view"]
    removals = [(f"snowflake_semantic_view.{k}", "snowflake_semantic_view") for k in held]
    assert sem.removal_refusal(contract, removals) is not None


def test_two_exposes_of_one_id_do_not_break_the_join_check() -> None:
    contract = _countries_that_do_not_fit()
    twin = copy.deepcopy(contract["exposes"][0])
    twin.pop("semantics")
    contract["exposes"].append(twin)
    assert sem.plan_semantic_views(contract).views == []


def test_a_table_with_a_letter_outside_ascii_is_read_as_this_modules() -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["location"]["table"] = "CAF\u00c9"
    contract["exposes"][0]["semantics"].pop("relationships")
    key = next(k for k in _module(contract)["snowflake_semantic_view"] if "CAF" in k)
    assert "CAF\u00c9" in key
    removals = [(f"snowflake_semantic_view.{key}", "snowflake_semantic_view")]
    assert sem.semantic_view_definitions(removals) == [removals[0][0]]
    _semantics(contract)["dimensions"][1]["expr"] = "CURRENT_ROLE()"
    assert sem.removal_refusal(contract, removals) is not None


def test_another_expose_without_a_table_does_not_stop_the_removal_of_a_view() -> None:
    contract = _contract()
    contract["exposes"][0]["semantics"].pop("relationships")
    contract["exposes"][1]["binding"]["location"].pop("table")
    contract["exposes"][0].pop("semantics")
    held = _view(_contract()).key
    removals = [(f"snowflake_semantic_view.{held}", "snowflake_semantic_view")]
    assert sem.removal_refusal(contract, removals) is None


def test_the_stop_names_the_view_and_the_ways_out() -> None:
    contract = _contract()
    _semantics(contract)["dimensions"][1]["expr"] = "CURRENT_ROLE()"
    refused = sem.removal_refusal(contract, _removals(contract))
    assert refused is not None and refused.kind.startswith("snowflake-semantic-view-")
    assert (
        f"would drop the semantic view {DB}.{SC}.SITES_SEMANTIC_MODEL, which an earlier apply "
        "created: the view and the grants on it would go. Nothing was changed." in str(refused)
    )
    assert refused.remediation[-1] == (
        "Or take the semantics out of exposes[sites], which drops the view."
    )


def _countries_that_do_not_fit() -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][1]["semantics"]["dimensions"][0]["expr"] = "CURRENT_ROLE()"
    return contract


def test_a_view_that_joins_a_table_without_a_view_is_dropped_whole() -> None:
    contract = _countries_that_do_not_fit()
    plan = sem.plan_semantic_views(contract)
    assert plan.views == []
    assert {u.expose_id for u in plan.unwritten} == {"sites", "countries"}
    assert any("semantics join 'countries'" in n for n in sem.notices(contract))
    assert "snowflake_semantic_view" not in _module(contract)


def _removals(contract: Dict[str, Any]) -> List[Any]:
    """What a plan removes when ``contract`` writes no view and the state holds the old ones."""
    held = _module(_contract())["snowflake_semantic_view"]
    kept = _module(contract).get("snowflake_semantic_view", {})
    return [
        (f"snowflake_semantic_view.{key}", "snowflake_semantic_view")
        for key in held
        if key not in kept
    ]


def test_an_apply_that_would_drop_a_held_view_for_such_a_reason_stops() -> None:
    contract = _contract()
    _semantics(contract)["dimensions"][1]["expr"] = "CURRENT_ROLE()"
    refused = sem.removal_refusal(contract, _removals(contract))
    assert refused is not None and "dimensions[1].expr calls" in str(refused)


def test_an_apply_that_would_drop_the_view_of_a_newly_governed_table_stops() -> None:
    contract = _contract()
    contract["exposes"][0]["policy"] = {
        "authz": {"rowFilters": [{"principal": "group:visitors", "where": "status = 'open'"}]}
    }
    refused = sem.removal_refusal(contract, _removals(contract))
    assert refused is not None and "row filters" in str(refused)


def test_taking_the_semantics_out_stops_nothing() -> None:
    contract = _contract()
    for expose in contract["exposes"]:
        expose.pop("semantics")
    removals = _removals(contract)
    assert removals and sem.removal_refusal(contract, removals) is None


def test_a_table_without_a_view_the_state_never_held_stops_nothing() -> None:
    contract = _contract()
    _semantics(contract)["dimensions"][1]["expr"] = "CURRENT_ROLE()"
    assert sem.removal_refusal(contract, []) is None


def test_the_engine_stops_on_the_refusal_and_plan_says_that_it_will(
    capsys: pytest.CaptureFixture,
) -> None:
    contract = _contract()
    _semantics(contract)["dimensions"][1]["expr"] = "CURRENT_ROLE()"
    removals = _removals(contract)
    plugin = SnowflakeIacPlugin()
    with pytest.raises(CLIError):
        _stop_for_refused_removals(plugin, contract, removals, enforce=True)
    _stop_for_refused_removals(plugin, contract, removals, enforce=False)
    assert "the apply will stop" in capsys.readouterr().out


@pytest.mark.parametrize("strict", [[], ["--strict"]])
def test_fluid_validate_passes_and_says_which_table_gets_no_view(
    strict: List[str], tmp_path: Path
) -> None:
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plots",
        "name": "Plots",
        "domain": "garden",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "plots",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": DB, "schema": SC, "table": "PLOTS"},
                },
                "contract": {"schema": [{"name": "plot_id", "type": "string"}]},
                "semantics": {
                    "entities": [{"name": "plot", "type": "primary", "expr": "plot_id"}],
                    "dimensions": [
                        {"name": "who", "type": "categorical", "expr": "CURRENT_ROLE()"}
                    ],
                },
            }
        ],
    }
    (tmp_path / "contract.fluid.yaml").write_text(json.dumps(contract), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "validate", "contract.fluid.yaml", *strict],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, "COLUMNS": "400"},
    )
    said = " ".join((done.stdout + done.stderr).split())
    assert done.returncode == 0, said[-3000:]
    assert "no semantic view is written for it" in said


def test_a_replaced_view_stops_nothing_where_another_table_has_no_table_name() -> None:
    contract = _contract()
    contract["exposes"][1]["binding"]["location"].pop("table")
    contract["exposes"][0]["semantics"].pop("relationships")
    assert sem.plan_semantic_views(contract).unwritten[0].key is None
    held = _view(_contract()).key
    removals = [(f"snowflake_semantic_view.{held}", "snowflake_semantic_view")]
    assert sem.removal_refusal(contract, removals) is None
