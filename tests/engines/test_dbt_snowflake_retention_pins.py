# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt model forge generates for a Snowflake table that keeps more than a day of Time Travel
builds a permanent table (``transient: false``).

dbt-snowflake builds a ``table`` model as a transient table unless the model says otherwise,
and a transient table keeps 1 day of Time Travel at most: Snowflake refuses a longer retention
on one. So the model of an expose that declares ``binding.properties.data_retention_time_in_days``
above 1 is pinned permanent, and one that declares 0 or 1, or nothing, keeps dbt's default.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest
import yaml

from fluid_build.engines.dbt._capabilities import MODERN
from tests.engines.test_dbt_snowflake_model_builds_declared_table import (
    _contract,
    _layout_files,
    _model,
)

pytestmark = pytest.mark.unit


def _with_retention(days: Any, **options: Any) -> Dict[str, Any]:
    contract = _contract(**options)
    contract["exposes"][0]["binding"]["properties"] = {"data_retention_time_in_days": days}
    return contract


@pytest.mark.parametrize("days", [2, 7, 90])
def test_a_model_for_a_table_that_keeps_more_than_a_day_is_permanent(days: int) -> None:
    config = _model(_with_retention(days))["config"]
    assert config["transient"] is False
    assert config["alias"] == "LOAN_EVENTS"


@pytest.mark.parametrize("days", [0, 1, None])
def test_a_model_for_a_table_that_keeps_a_day_or_less_keeps_dbts_default(days: Any) -> None:
    assert "transient" not in _model(_with_retention(days))["config"]


def test_a_model_without_a_retention_keeps_dbts_default() -> None:
    assert "transient" not in _model(_contract())["config"]


def test_a_value_validate_refuses_pins_nothing() -> None:
    for bad in (True, "7", 7.5):
        assert "transient" not in _model(_with_retention(bad))["config"]


def test_a_versioned_model_is_permanent_on_its_latest_version() -> None:
    model = _model(_with_retention(7, version="1"), capabilities=MODERN)
    assert model["versions"][-1]["config"]["transient"] is False


def test_a_layout_model_is_pinned_permanent_through_the_project_file() -> None:
    files = _layout_files(_with_retention(7))
    project = yaml.safe_load(files["dbt_project.yml"])
    pins = project["models"][project["name"]]["marts"]["loan_events"]
    assert pins["+transient"] is False
    assert pins["+alias"] == "LOAN_EVENTS"


def test_a_layout_model_for_a_short_retention_is_not_pinned_permanent() -> None:
    files = _layout_files(_with_retention(1))
    project = yaml.safe_load(files["dbt_project.yml"])
    assert "+transient" not in project["models"][project["name"]]["marts"]["loan_events"]
