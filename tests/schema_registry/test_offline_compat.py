# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The plan-time compatibility check: a saved plan's old and new schema, no registry, no socket."""

from __future__ import annotations

import copy
import logging
import socket
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.schema_registry.offline_compat import check_plan, errors_of

pytestmark = pytest.mark.unit

COLUMNS: List[Dict[str, Any]] = [
    {"name": "alarm_id", "type": "string", "required": True},
    {"name": "site_id", "type": "string", "required": True},
    {"name": "note", "type": "string", "required": False},
]
SUBJECT = "demo.alarms.v1-value"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check reads a plan, never a registry: any connection attempt fails the test."""

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the offline check opened a socket")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka-1.example.net:9093")


def _contract(columns: List[Dict[str, Any]], **registry: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.alarms",
        "name": "Alarms",
        "domain": "demo",
        "metadata": {"layer": "Bronze", "owner": {"team": "demo-team"}},
        "exposes": [
            {
                "exposeId": "alarms_stream",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "demo.alarms.v1"},
                    "serialization": {"value": "json"},
                    "properties": {
                        "topic": {"partitions": 3},
                        "registry": {
                            "kind": "confluent",
                            "url": "https://registry.example.net",
                            "subject": SUBJECT,
                            **registry,
                        },
                    },
                },
                "contract": {"schema": copy.deepcopy(columns)},
            }
        ],
    }


def _plan(
    old: Optional[List[Dict[str, Any]]],
    new: List[Dict[str, Any]],
    **registry: Any,
) -> Dict[str, Any]:
    """The ``tofu show -json`` of a plan that moves the subject from ``old`` to ``new``."""
    plugin = get_iac_plugin("kafka")
    after = plugin.emit(_contract(new, **registry))
    (name,) = after["confluent_schema"]
    new_schema = after["confluent_schema"][name]
    new_config = after["confluent_subject_config"][name]
    before_schema = before_config = None
    if old is not None:
        previous = plugin.emit(_contract(old, **registry))
        before_schema = previous["confluent_schema"][name]
        before_config = previous["confluent_subject_config"][name]
    return {
        "resource_changes": [
            {
                "type": "confluent_subject_config",
                "change": {
                    "actions": ["no-op" if before_config == new_config else "update"],
                    "before": before_config,
                    "after": new_config,
                },
            },
            {
                "type": "confluent_schema",
                "change": {
                    "actions": ["create"] if before_schema is None else ["update"],
                    "before": before_schema,
                    "after": new_schema,
                },
            },
        ]
    }


def _with(columns: List[Dict[str, Any]], *extra: Dict[str, Any]) -> List[Dict[str, Any]]:
    return copy.deepcopy(columns) + list(extra)


def _without(columns: List[Dict[str, Any]], name: str) -> List[Dict[str, Any]]:
    return [c for c in copy.deepcopy(columns) if c["name"] != name]


class TestModes:
    def test_backward_refuses_a_required_column_added_and_names_it(self) -> None:
        plan = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            compatibility="BACKWARD",
        )
        (verdict,) = check_plan(plan)
        assert verdict.result == "incompatible"
        (message,) = errors_of([verdict])
        assert "severity" in message and "BACKWARD" in message and SUBJECT in message

    def test_backward_allows_a_nullable_column_added(self) -> None:
        plan = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": False}),
            compatibility="BACKWARD",
        )
        (verdict,) = check_plan(plan)
        assert verdict.result == "compatible"
        assert errors_of([verdict]) == []

    def test_backward_allows_a_column_removed(self) -> None:
        plan = _plan(COLUMNS, _without(COLUMNS, "site_id"), compatibility="BACKWARD")
        (verdict,) = check_plan(plan)
        assert verdict.result == "compatible"

    def test_forward_refuses_a_required_column_removed_and_names_it(self) -> None:
        plan = _plan(COLUMNS, _without(COLUMNS, "site_id"), compatibility="FORWARD")
        (verdict,) = check_plan(plan)
        assert verdict.result == "incompatible"
        (message,) = errors_of([verdict])
        assert "site_id" in message and "FORWARD" in message

    def test_forward_allows_a_required_column_added(self) -> None:
        plan = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            compatibility="FORWARD",
        )
        assert check_plan(plan)[0].result == "compatible"

    def test_full_refuses_both_directions(self) -> None:
        added = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            compatibility="FULL",
        )
        removed = _plan(COLUMNS, _without(COLUMNS, "site_id"), compatibility="FULL")
        assert check_plan(added)[0].result == "incompatible"
        assert check_plan(removed)[0].result == "incompatible"

    def test_none_checks_nothing(self) -> None:
        plan = _plan(COLUMNS, _without(COLUMNS, "site_id"), compatibility="NONE")
        (verdict,) = check_plan(plan)
        assert verdict.result == "not-checked"
        assert "NONE" in verdict.detail

    def test_a_type_the_reader_cannot_read_is_refused(self) -> None:
        widened = _with(COLUMNS)
        widened[0] = {"name": "alarm_id", "type": "integer", "required": True}
        plan = _plan(COLUMNS, widened, compatibility="BACKWARD")
        (verdict,) = check_plan(plan)
        assert verdict.result == "incompatible"
        assert "alarm_id" in errors_of([verdict])[0]


class TestTransitive:
    """State holds one earlier version, so the older ones are the registry's to judge."""

    def test_a_break_against_the_previous_version_is_still_refused(self) -> None:
        plan = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
        )  # the kafka plugin's default mode is BACKWARD_TRANSITIVE
        (verdict,) = check_plan(plan)
        assert verdict.mode == "BACKWARD_TRANSITIVE"
        assert verdict.result == "incompatible"

    def test_a_pass_says_the_registry_checks_the_older_versions(self) -> None:
        plan = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": False}),
        )
        (verdict,) = check_plan(plan)
        assert verdict.result == "compatible"
        assert "registry checks the earlier ones" in verdict.detail


class TestNothingToCompare:
    def test_a_first_version_is_not_compared(self) -> None:
        assert check_plan(_plan(None, COLUMNS)) == []

    def test_an_unchanged_schema_is_not_compared(self) -> None:
        assert check_plan(_plan(COLUMNS, COLUMNS)) == []

    def test_a_plan_with_no_registry_resources_is_empty(self) -> None:
        assert check_plan({"resource_changes": [{"type": "kafka_topic", "change": {}}]}) == []
        assert check_plan({}) == []

    def test_a_mode_read_from_the_prior_state_when_the_plan_leaves_it_alone(self) -> None:
        plan = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            compatibility="BACKWARD",
        )
        config = plan["resource_changes"].pop(0)["change"]["after"]
        plan["prior_state"] = {
            "values": {
                "root_module": {
                    "resources": [{"type": "confluent_subject_config", "values": config}]
                }
            }
        }
        assert check_plan(plan)[0].result == "incompatible"

    def test_a_subject_with_no_known_mode_is_left_to_the_registry(self) -> None:
        plan = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            compatibility="BACKWARD",
        )
        plan["resource_changes"].pop(0)
        (verdict,) = check_plan(plan)
        assert verdict.result == "not-checked"

    def test_an_unreadable_schema_is_left_to_the_registry(self) -> None:
        plan = _plan(COLUMNS, _with(COLUMNS), compatibility="BACKWARD")
        plan["resource_changes"][1]["change"]["after"]["schema"] = "{not json"
        (verdict,) = check_plan(plan)
        assert verdict.result == "not-checked"
        assert "registry decides" in verdict.detail


class TestEngineGate:
    """``fluid apply`` and ``fluid plan --tofu`` refuse before ``tofu apply``."""

    def _engine(self) -> Any:
        return SimpleNamespace(plugin=get_iac_plugin("kafka"), workdir="w", env={})

    def _break(self) -> Dict[str, Any]:
        return _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            compatibility="BACKWARD",
        )

    def test_the_gate_refuses_with_the_plan_error_code(self) -> None:
        with pytest.raises(CLIError) as raised:
            engine._review_registry_schemas(
                self._engine(),
                {"add": 0, "change": 1, "remove": 0},
                self._break(),
                logging.getLogger("t"),
            )
        assert raised.value.event == "plan_schema_registry_failed"
        assert "severity" in str(raised.value.context["errors"])

    def test_the_plan_is_read_once_when_no_earlier_review_read_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: List[str] = []

        def show(workdir: str, *, plan_file: str, env: Any) -> Dict[str, Any]:
            reads.append(plan_file)
            return _plan(
                COLUMNS,
                _with(COLUMNS, {"name": "severity", "type": "string", "required": False}),
            )

        monkeypatch.setattr(runner, "tofu_show_plan", show)
        shown = engine._review_registry_schemas(
            self._engine(),
            {"add": 0, "change": 1, "remove": 0},
            engine._UNREAD,
            logging.getLogger("t"),
        )
        assert len(reads) == 1 and isinstance(shown, dict)

    def test_a_plan_that_changes_nothing_reads_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            runner, "tofu_show_plan", lambda *a, **k: pytest.fail("the plan was read")
        )
        engine._review_registry_schemas(
            self._engine(),
            {"add": 1, "change": 0, "remove": 0},
            engine._UNREAD,
            logging.getLogger("t"),
        )

    def test_another_plugin_is_not_checked(self) -> None:
        eng = SimpleNamespace(plugin=get_iac_plugin("confluent"), workdir="w", env={})
        plan = self._break()
        shown = engine._review_registry_schemas(
            eng, {"add": 0, "change": 1, "remove": 0}, plan, logging.getLogger("t")
        )
        assert shown is plan
