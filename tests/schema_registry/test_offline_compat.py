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

from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.schema_registry.offline_compat import check_plan, errors_of, plan_against_state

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


def _state_of(plan: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The ``tofu show -json`` resources a state holds, from a plan's ``before`` sides."""
    return [
        {"type": change["type"], "values": change["change"]["before"]}
        for change in plan["resource_changes"]
        if change["change"]["before"] is not None
    ]


def _emitted_of(plan: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for change in plan["resource_changes"]:
        out.setdefault(change["type"], {})[change["change"]["after"]["subject_name"]] = change[
            "change"
        ]["after"]
    return out


class TestAgainstState:
    """What ``fluid plan`` builds: the state's resources against the emitted module's."""

    def test_the_state_and_the_module_make_the_same_plan_document(self) -> None:
        built = _plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            compatibility="BACKWARD",
        )
        document = plan_against_state(_state_of(built), _emitted_of(built))
        assert [v.result for v in check_plan(document)] == ["incompatible"]

    def test_an_empty_state_has_nothing_to_compare(self) -> None:
        built = _plan(None, COLUMNS)
        assert check_plan(plan_against_state([], _emitted_of(built))) == []

    def test_the_same_columns_spelled_differently_are_not_a_change(self) -> None:
        built = _plan(COLUMNS, COLUMNS)
        state = _state_of(built)
        for resource in state:
            if resource["type"] == "confluent_schema":
                import json

                resource["values"] = dict(
                    resource["values"],
                    schema=json.dumps(json.loads(resource["values"]["schema"]), indent=2),
                )
        assert check_plan(plan_against_state(state, _emitted_of(built))) == []


class TestPlanCommand:
    """``fluid plan`` reads the state with ``tofu show`` and the module it emits; no registry."""

    def _args(self, tmp_path: Any) -> Any:
        return SimpleNamespace(
            provider="kafka",
            state_backend=None,
            workspace_dir=str(tmp_path),
            env=None,
            contract=str(tmp_path / "contract.fluid.yaml"),
        )

    def _state(self, monkeypatch: pytest.MonkeyPatch, state: List[Dict[str, Any]]) -> List[str]:
        reads: List[str] = []

        def shown(workdir: str, *, env: Any) -> List[Dict[str, Any]]:
            reads.append(workdir)
            return state

        monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
        monkeypatch.setattr(runner, "tofu_state_resources", shown)
        return reads

    def _contract(self, columns: List[Dict[str, Any]]) -> Dict[str, Any]:
        return _contract(columns, compatibility="BACKWARD")

    def _workdir(self, tmp_path: Any, contract: Dict[str, Any]) -> None:
        from fluid_build.cli._apply_opentofu_engine import resolve_state_target

        target = resolve_state_target(self._args(tmp_path), contract, "kafka")
        target.workdir.mkdir(parents=True, exist_ok=True)

    def test_a_break_against_the_state_refuses_the_plan_naming_the_column(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import _plan_schema_compat

        broken = _with(COLUMNS, {"name": "severity", "type": "string", "required": True})
        built = _plan(COLUMNS, broken, compatibility="BACKWARD")
        self._workdir(tmp_path, self._contract(broken))
        self._state(monkeypatch, _state_of(built))
        with pytest.raises(CLIError) as raised:
            _plan_schema_compat.check(
                self._contract(broken), self._args(tmp_path), logging.getLogger("t")
            )
        assert raised.value.event == "plan_schema_registry_failed"
        assert "severity" in str(raised.value.context["errors"])

    def test_a_compatible_change_says_what_was_checked(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import _plan_schema_compat

        wider = _with(COLUMNS, {"name": "severity", "type": "string", "required": False})
        built = _plan(COLUMNS, wider, compatibility="BACKWARD")
        self._workdir(tmp_path, self._contract(wider))
        self._state(monkeypatch, _state_of(built))
        lines = _plan_schema_compat.check(
            self._contract(wider), self._args(tmp_path), logging.getLogger("t")
        )
        assert "compatible" in lines[0] and SUBJECT in lines[0]
        assert len(lines) == 2 and lines[1].startswith("Warning:")  # a JSON property added

    def test_no_working_directory_means_no_state_and_the_plan_goes_on(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import _plan_schema_compat

        reads = self._state(monkeypatch, [])
        broken = _with(COLUMNS, {"name": "severity", "type": "string", "required": True})
        assert (
            _plan_schema_compat.check(
                self._contract(broken), self._args(tmp_path), logging.getLogger("t")
            )
            == []
        )
        assert reads == []

    def test_a_contract_another_cloud_applies_is_not_read(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import _plan_schema_compat

        reads = self._state(monkeypatch, [])
        args = self._args(tmp_path)
        args.provider = "local"
        assert (
            _plan_schema_compat.check(self._contract(COLUMNS), args, logging.getLogger("t")) == []
        )
        assert reads == []

    def test_a_state_that_cannot_be_read_does_not_stop_the_plan(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import _plan_schema_compat

        self._workdir(tmp_path, self._contract(COLUMNS))
        monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")

        def boom(*_a: Any, **_k: Any) -> Any:
            raise OSError("state is locked")

        monkeypatch.setattr(runner, "tofu_state_resources", boom)
        assert (
            _plan_schema_compat.check(
                self._contract(COLUMNS), self._args(tmp_path), logging.getLogger("t")
            )
            == []
        )


class TestOpenObjectWarning:
    """forge's reader rules pass some JSON changes the registry's open-object rules refuse."""

    def _json_plan(self, old: Any, new: Any, mode: str) -> Dict[str, Any]:
        plan = _plan(old, new, compatibility=mode)
        for change in plan["resource_changes"]:
            if change["type"] == "confluent_schema":
                assert change["change"]["after"]["format"] == "JSON"
        return plan

    def test_a_property_added_under_backward_is_passed_with_a_warning(self) -> None:
        plan = self._json_plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": False}),
            "BACKWARD",
        )
        (verdict,) = check_plan(plan)
        assert verdict.result == "compatible"
        assert "'severity'" in verdict.warning and "open" in verdict.warning
        assert "tofu plan" in verdict.warning

    def test_a_property_removed_under_forward_is_passed_with_a_warning(self) -> None:
        plan = self._json_plan(COLUMNS, _without(COLUMNS, "note"), "FORWARD")
        (verdict,) = check_plan(plan)
        assert verdict.result == "compatible"
        assert "removed 'note'" in verdict.warning

    def test_full_warns_for_either_direction(self) -> None:
        added = self._json_plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": False}),
            "FULL",
        )
        removed = self._json_plan(COLUMNS, _without(COLUMNS, "note"), "FULL")
        assert check_plan(added)[0].warning and check_plan(removed)[0].warning

    def test_a_removal_under_backward_and_an_addition_under_forward_need_no_warning(self) -> None:
        removed = self._json_plan(COLUMNS, _without(COLUMNS, "note"), "BACKWARD")
        added = self._json_plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": False}),
            "FORWARD",
        )
        assert check_plan(removed)[0].warning == ""
        assert check_plan(added)[0].warning == ""

    def test_a_refusal_carries_no_warning(self) -> None:
        plan = self._json_plan(
            COLUMNS,
            _with(COLUMNS, {"name": "severity", "type": "string", "required": True}),
            "BACKWARD",
        )
        (verdict,) = check_plan(plan)
        assert verdict.result == "incompatible" and verdict.warning == ""

    def test_fluid_plan_prints_the_warning_beside_the_pass(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import _plan_schema_compat

        wider = _with(COLUMNS, {"name": "severity", "type": "string", "required": False})
        built = _plan(COLUMNS, wider, compatibility="BACKWARD")
        harness = TestPlanCommand()
        harness._workdir(tmp_path, harness._contract(wider))
        harness._state(monkeypatch, _state_of(built))
        lines = _plan_schema_compat.check(
            harness._contract(wider), harness._args(tmp_path), logging.getLogger("t")
        )
        assert any(line.startswith("Warning:") and "open" in line for line in lines)


class TestPlanWithoutABroker:
    """The check compares schemas: a shell with no brokers, or a refused broker setting, still runs it."""

    @pytest.mark.parametrize(
        "variable,value",
        [
            ("KAFKA_BOOTSTRAP_SERVERS", None),
            ("KAFKA_SKIP_VERIFY", "true"),
            ("KAFKA_SASL_MECHANISM", "gssapi"),
        ],
    )
    def test_the_environment_does_not_switch_the_check_off(
        self,
        variable: str,
        value: Any,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from fluid_build.cli import _plan_schema_compat

        harness = TestPlanCommand()
        broken = _with(COLUMNS, {"name": "severity", "type": "string", "required": True})
        built = _plan(COLUMNS, broken, compatibility="BACKWARD")
        harness._workdir(tmp_path, harness._contract(broken))
        harness._state(monkeypatch, _state_of(built))
        if value is None:
            monkeypatch.delenv(variable, raising=False)
        else:
            monkeypatch.setenv(variable, value)
        with pytest.raises(CLIError) as raised:
            _plan_schema_compat.check(
                harness._contract(broken), harness._args(tmp_path), logging.getLogger("t")
            )
        assert raised.value.event == "plan_schema_registry_failed"
