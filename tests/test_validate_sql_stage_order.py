# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` notes SQL stages declared before a stage they depend on."""

from __future__ import annotations

from fluid_build.cli.validate import _check_sql_stage_order
from fluid_build.schema_manager import ValidationResult


def _contract(*stages: dict) -> dict:
    build = {"id": "b", "engine": "sql", "pattern": "multi-stage"}
    build["properties"] = {"stages": list(stages)}
    return {"builds": [build]}


class TestStageOrderNote:
    def test_a_stage_declared_before_its_dependency_is_noted_and_stays_valid(self) -> None:
        result = ValidationResult(is_valid=True)
        _check_sql_stage_order(
            result, _contract({"name": "late", "dependsOn": ["early"]}, {"name": "early"})
        )
        assert "stage 'late' is declared before 'early'" in "".join(result.notes)
        assert "A later release numbers the files" in "".join(result.notes)
        assert result.is_valid and not result.warnings

    def test_stages_in_order_draw_no_note(self) -> None:
        result = ValidationResult(is_valid=True)
        _check_sql_stage_order(
            result, _contract({"name": "early"}, {"name": "late", "dependsOn": ["early"]})
        )
        assert not result.notes

    def test_an_unnamed_stage_is_named_as_its_file_is(self) -> None:
        result = ValidationResult(is_valid=True)
        _check_sql_stage_order(result, _contract({"dependsOn": ["early"]}, {"name": "early"}))
        assert "stage 'stage_0' is declared before 'early'" in "".join(result.notes)

    def test_a_shape_the_schema_refuses_does_not_raise(self) -> None:
        result = ValidationResult(is_valid=True)
        _check_sql_stage_order(result, {"builds": 5})
        _check_sql_stage_order(result, _contract({"name": "a", "dependsOn": 5}, {"name": "b"}))
        _check_sql_stage_order(result, _contract({"name": "a", "dependsOn": True}))
        assert not result.notes
