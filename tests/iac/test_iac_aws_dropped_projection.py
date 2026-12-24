# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract that drops its partition keys: the projection forge wrote is removed by a
second plan, one set by hand stays (``dropped_projections``,
``cli/_apply_dropped_projection.py``), read from plan JSON.

``tests/iac/test_iac_aws_dropped_projection_moto.py`` runs it with the real ``tofu``.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.cli import _apply_dropped_projection as dropped_projection
from fluid_build.cli._apply_table_hold import Held
from fluid_build.cli._common import CLIError
from fluid_build.iac.providers.aws_table_parameters import (
    dropped_projections,
    parameter_reference,
    projection_changes,
)
from tests.iac.test_iac_aws_table_parameters import ADDRESS, TRIGGER, _enum

pytestmark = pytest.mark.unit

HAND = {"owner_team": "library"}
WRITTEN = {"classification": "parquet", "managed_by": "fluid"}
NAMES = sorted(_enum("eu,us"))


def _plan(
    live: Dict[str, str],
    *,
    recorded: Dict[str, str],
    trigger: str = "delete",
    after: Any = None,
    actions: str = "update",
) -> Dict[str, Any]:
    keys = [{"name": "region", "type": "string"}]
    table = {"database_name": "library", "name": "loans"}
    before = {**table, "partition_keys": keys, "parameters": live}
    planned = {**table, "partition_keys": [], "parameters": live if after is None else after}
    held = {"input": {"partition_keys": [], "projection": recorded}}
    return {
        "resource_changes": [
            {
                "address": TRIGGER,
                "type": "terraform_data",
                "change": {"actions": [trigger], "before": held, "after": None},
            },
            {
                "address": ADDRESS,
                "type": "aws_glue_catalog_table",
                "change": {"actions": [actions], "before": before, "after": planned},
            },
        ]
    }


def _declared() -> Dict[str, Any]:
    return {ADDRESS: {"parameters": {**WRITTEN, "forge.pii.a$${b}": "x"}}}


class TestDroppedProjections:
    def test_forges_own_projection_goes_and_everything_else_is_ignored_by_key(self) -> None:
        live = {**WRITTEN, **HAND, **_enum("eu,us")}

        hold = dropped_projections(_plan(live, recorded=_enum("eu")), _declared())[ADDRESS]

        assert list(hold.drift) == NAMES
        assert set(hold.attributes) == {
            parameter_reference(key) for key in [*WRITTEN, *HAND, "forge.pii.a${b}"]
        }
        assert hold.table == "library.loans"

    def test_one_set_by_hand_stays_and_is_named(self) -> None:
        hold = dropped_projections(_plan(_enum("eu"), recorded={}), {})[ADDRESS]

        assert hold.attributes == ()
        assert list(hold.drift) == NAMES

    @pytest.mark.parametrize("change", [{"actions": "no-op"}, {"actions": "delete"}])
    def test_only_a_table_that_stays_and_is_updated(self, change) -> None:
        plan = _plan(_enum("eu"), recorded=_enum("eu"), **change)

        assert dropped_projections(plan, {}) == {}

    def test_a_table_that_keeps_its_keys_is_left_alone(self) -> None:
        plan = _plan(_enum("eu"), recorded=_enum("eu"))
        change = plan["resource_changes"][1]["change"]
        change["after"]["partition_keys"] = change["before"]["partition_keys"]

        assert dropped_projections(plan, {}) == {}

    def test_with_no_trigger_in_the_plan_it_stays(self) -> None:
        plan = _plan(_enum("eu"), recorded=_enum("eu"))
        del plan["resource_changes"][0]

        hold = dropped_projections(plan, {})[ADDRESS]

        assert hold.attributes == ()
        assert list(hold.drift) == NAMES

    def test_a_table_with_no_projection_is_left_alone(self) -> None:
        assert dropped_projections(_plan(dict(WRITTEN), recorded={}), {}) == {}


class TestWords:
    def test_a_kept_one_is_not_called_the_contracts(self, capsys) -> None:
        hold = dropped_projections(_plan(_enum("eu"), recorded={}), {})[ADDRESS]

        dropped_projection.say(logging.getLogger("t"), {ADDRESS: Held(ADDRESS, hold)})

        said = " ".join(capsys.readouterr().out.split())
        assert "kept: forge cannot tell who wrote it" in said
        assert "delete these parameters from the table" in said
        assert "not written by the contract" not in said

    def test_a_plan_that_cannot_be_read_stops_when_keys_may_go(self) -> None:
        removals = [("terraform_data.t_partitioning", "terraform_data")]

        class Plugin:
            dropped_projections = staticmethod(dropped_projections)

        with pytest.raises(CLIError) as raised:
            dropped_projection.readable(Plugin(), removals, None)

        assert raised.value.event == "table_projection_not_removed"
        dropped_projection.readable(Plugin(), [("terraform_data.other", "terraform_data")], None)

    def test_the_gate_prints_no_projection_line_when_every_key_goes(self) -> None:
        plan = _plan(_enum("eu"), recorded=_enum("eu"), after={})

        assert projection_changes(plan) == []


class TestPlanMadeAgain:
    def _entries(self, live: Dict[str, str], recorded: Dict[str, str]):
        plan = _plan(live, recorded=recorded)

        class Plugin:
            dropped_projections = staticmethod(dropped_projections)

        return plan, Plugin()

    def _module(self, tmp_path: Path) -> Path:
        path = tmp_path / "main.tf.json"
        body = {"parameters": WRITTEN, "lifecycle": {"ignore_changes": ["parameters"]}}
        path.write_text(json.dumps({"resource": {"aws_glue_catalog_table": {"t": body}}}))
        return path

    def test_the_whole_map_is_ignored_by_key_and_the_next_plan_is_checked(
        self, tmp_path: Path
    ) -> None:
        live = {**WRITTEN, **HAND, **_enum("eu")}
        plan, plugin = self._entries(live, _enum("eu"))
        module = self._module(tmp_path)
        entries = dropped_projection.found(plugin, module, plan)

        assert dropped_projection.follow(module, entries)

        ignored = json.loads(module.read_text())["resource"]["aws_glue_catalog_table"]["t"]
        assert "parameters" not in ignored["lifecycle"]["ignore_changes"]
        assert parameter_reference("owner_team") in ignored["lifecycle"]["ignore_changes"]
        again = _plan(live, recorded=_enum("eu"), after={**WRITTEN, **HAND})
        dropped_projection.check(again, entries)

    @pytest.mark.parametrize(
        "after",
        [
            {**WRITTEN, **HAND, **_enum("eu")},
            {**WRITTEN},
            {**WRITTEN, **HAND, "new": "x"},
            {**HAND, "classification": "csv", "managed_by": "fluid"},
        ],
    )
    def test_any_other_change_of_the_parameters_stops_the_run(self, tmp_path: Path, after) -> None:
        live = {**WRITTEN, **HAND, **_enum("eu")}
        plan, plugin = self._entries(live, _enum("eu"))
        entries = dropped_projection.found(plugin, self._module(tmp_path), plan)
        again = _plan(live, recorded=_enum("eu"), after=copy.deepcopy(after))

        with pytest.raises(CLIError) as raised:
            dropped_projection.check(again, entries)

        assert raised.value.event == "table_projection_not_removed"
        assert "nothing was applied" in raised.value.context["error"]

    def test_one_set_by_hand_changes_no_module(self, tmp_path: Path) -> None:
        plan, plugin = self._entries(_enum("eu"), {})
        module = self._module(tmp_path)
        before = module.read_bytes()

        assert not dropped_projection.follow(module, dropped_projection.found(plugin, module, plan))
        assert module.read_bytes() == before
