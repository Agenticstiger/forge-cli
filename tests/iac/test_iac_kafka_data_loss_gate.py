# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Kafka topic changed in place can lose records, and the data-loss gate holds that apply.

OpenTofu plans a lowered or removed retention, or a cleanup policy that gains ``compact``, as a
plain in-place update (``~``), so the engine's count of destroyed resources never sees it, yet
the broker deletes the records older than the new limit, or all but the last record of each
key. The plugin reads what the saved plan updates (``plan_data_changes``, as the AWS and
Databricks plugins do) and every line it returns needs ``--allow-data-loss``.

The plans here are ``tofu show -json`` documents of the shape the Mongey/kafka provider
gives a ``kafka_topic``: ``config`` is a map of strings, ``before`` holds the state and
``after`` the plan.
"""

from __future__ import annotations

import logging
import types
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin, runner

pytestmark = pytest.mark.unit

DAY_MS = 86_400_000
MONTH_MS = 30 * DAY_MS
PLUGIN = get_iac_plugin("kafka")


def _topic(
    before: Dict[str, str],
    after: Optional[Dict[str, str]],
    *,
    name: str = "demo.alarms.v1",
    actions: Any = ("update",),
    kind: str = "kafka_topic",
    unknown: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One resource change as ``tofu show -json`` prints it."""
    address = f"{kind}.{name.replace('.', '_')}"
    attributes = {"id": name, "name": name, "partitions": 3, "replication_factor": 2}
    return {
        "address": address,
        "mode": "managed",
        "type": kind,
        "name": name.replace(".", "_"),
        "provider_name": "registry.opentofu.org/mongey/kafka",
        "change": {
            "actions": list(actions),
            "before": {**attributes, "config": before},
            "after": {**attributes, **({} if after is None else {"config": after})},
            "after_unknown": unknown or {},
            "before_sensitive": {"config": {}},
            "after_sensitive": {"config": {}},
        },
    }


def _plan(*changes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "format_version": "1.2",
        "terraform_version": "1.13.1",
        "resource_changes": list(changes),
    }


def _lost(before: Dict[str, str], after: Optional[Dict[str, str]]) -> List[str]:
    return PLUGIN.plan_data_changes(_plan(_topic(before, after)))


# ── what is gated ────────────────────────────────────────────────────────


def test_a_retention_lowered_from_30_days_to_1_day_is_gated() -> None:
    (line,) = _lost({"retention.ms": str(MONTH_MS)}, {"retention.ms": str(DAY_MS)})

    assert line == (
        "Kafka topic demo.alarms.v1: retention.ms is lowered from 2592000000 to 86400000, so "
        "the broker deletes the records older than the new limit"
    )


def test_a_retention_removed_is_gated_since_the_brokers_default_then_applies() -> None:
    (line,) = _lost(
        {"retention.ms": str(MONTH_MS), "cleanup.policy": "delete"}, {"cleanup.policy": "delete"}
    )

    assert line == (
        "Kafka topic demo.alarms.v1: retention.ms 2592000000 is removed, so the broker's own "
        "default applies, which may delete records the old limit kept"
    )


def test_a_cleanup_policy_that_gains_compact_is_gated() -> None:
    (line,) = _lost({"cleanup.policy": "delete"}, {"cleanup.policy": "compact"})

    assert line == (
        "Kafka topic demo.alarms.v1: cleanup.policy gains compact (delete -> compact), so the "
        "broker keeps only the latest record of each key"
    )


@pytest.mark.parametrize("key", ["retention.ms", "retention.bytes", "delete.retention.ms"])
def test_each_retention_setting_is_gated_when_it_is_lowered_or_removed(key: str) -> None:
    assert len(_lost({key: "5000"}, {key: "1000"})) == 1
    assert len(_lost({key: "5000"}, {})) == 1
    assert len(_lost({key: "5000"}, None)) == 1


@pytest.mark.parametrize(
    "key, before, after",
    [
        ("retention.ms", str(DAY_MS), str(MONTH_MS)),
        ("retention.ms", str(MONTH_MS), "-1"),
        ("retention.ms", str(MONTH_MS), str(MONTH_MS)),
        ("retention.bytes", "1000", "2000"),
        ("retention.bytes", "1000", "-1"),
        ("delete.retention.ms", "1000", "2000"),
    ],
)
def test_a_retention_that_is_raised_or_left_alone_is_not_gated(
    key: str, before: str, after: str
) -> None:
    assert _lost({key: before}, {key: after}) == []


@pytest.mark.parametrize("key", ["retention.ms", "retention.bytes"])
def test_a_limit_set_where_there_was_none_is_a_cut_when_unlimited_becomes_finite(key: str) -> None:
    """-1 is no limit: a finite one where there was none deletes what it passes."""
    assert len(_lost({key: "-1"}, {key: "1000"})) == 1


@pytest.mark.parametrize(
    "after, gated",
    [
        ({"retention.ms": str(DAY_MS)}, True),
        ({"retention.ms": str(MONTH_MS)}, True),  # a broker may keep records for longer than 7 days
        ({"retention.ms": "-1"}, False),  # no limit deletes nothing
        ({"retention.bytes": "1000000"}, True),
        ({"retention.bytes": "-1"}, False),
        ({"delete.retention.ms": "3600000"}, True),
        ({"delete.retention.ms": str(2 * DAY_MS)}, True),
    ],
)
def test_a_limit_set_where_the_topic_had_none_is_gated_unless_it_is_no_limit(
    after: Dict[str, str], gated: bool
) -> None:
    """The state holds only what the topic itself sets. Where it names no value the broker's own
    default applies, which a plan cannot read: a broker with ``log.retention.hours=-1`` keeps
    what a limit of 14 days deletes, so a limit above Kafka's own 7 days is gated too."""
    assert bool(_lost({}, after)) is gated


def test_a_retention_set_where_the_topic_had_none_says_why() -> None:
    (line,) = _lost({}, {"retention.ms": str(14 * DAY_MS)})

    assert line == (
        "Kafka topic demo.alarms.v1: retention.ms is set to 1209600000 where the broker's own "
        "default applied, which this plan cannot read, so records older than that may be deleted"
    )


@pytest.mark.parametrize(
    "before, after, gained",
    [
        ("delete", "compact", "compact"),
        ("delete", "compact,delete", "compact"),
        ("compact", "compact,delete", "delete"),
        ("compact", "delete", "delete"),
    ],
)
def test_a_cleanup_policy_that_gains_a_way_to_delete_is_gated(
    before: str, after: str, gained: str
) -> None:
    (line,) = _lost({"cleanup.policy": before}, {"cleanup.policy": after})

    assert f"gains {gained}" in line


@pytest.mark.parametrize("before, after", [("delete", "COMPACT"), ("compact", "Delete")])
def test_a_cleanup_policy_in_upper_case_is_read_as_the_policy_it_names(
    before: str, after: str
) -> None:
    """Kafka lower-cases the values of ``cleanup.policy`` when it applies them."""
    (line,) = _lost({"cleanup.policy": before}, {"cleanup.policy": after})

    assert "gains" in line


@pytest.mark.parametrize("after", ["compact", "delete", "compact,delete"])
def test_a_cleanup_policy_set_where_the_topic_had_none_is_gated(after: str) -> None:
    """Where the state holds no policy the broker's own default applies, which a plan cannot
    read: a broker with ``log.cleanup.policy=compact`` starts to delete on ``delete``."""
    (line,) = _lost({}, {"cleanup.policy": after})

    assert f"cleanup.policy is set to {after} where the broker's own default applied" in line


@pytest.mark.parametrize("before", ["delete", "compact", "compact,delete"])
def test_a_cleanup_policy_removed_is_gated_whatever_it_was(before: str) -> None:
    (line,) = _lost({"cleanup.policy": before}, {})

    assert f"cleanup.policy {before} is removed, so the broker's own default applies" in line


@pytest.mark.parametrize(
    "before, after",
    [
        ("compact,delete", "delete"),
        ("compact,delete", "compact"),
        ("delete", "delete"),
        ("compact", "compact"),
        ("delete,compact", "compact,delete"),
    ],
)
def test_a_cleanup_policy_that_loses_a_way_to_delete_or_keeps_it_is_not_gated(
    before: Optional[str], after: Optional[str]
) -> None:
    old = {} if before is None else {"cleanup.policy": before}
    new = {} if after is None else {"cleanup.policy": after}

    assert _lost(old, new) == []


def test_one_line_names_every_cut_of_a_topic_and_each_topic_has_its_own_line() -> None:
    plan = _plan(
        _topic(
            {"retention.ms": str(MONTH_MS), "retention.bytes": "9000", "cleanup.policy": "delete"},
            {"retention.ms": str(DAY_MS), "retention.bytes": "1000", "cleanup.policy": "compact"},
            name="demo.a",
        ),
        _topic({"retention.ms": str(DAY_MS)}, {"retention.ms": str(MONTH_MS)}, name="demo.b"),
        _topic({"retention.ms": str(MONTH_MS)}, {"retention.ms": "1"}, name="demo.c"),
    )

    first, third = PLUGIN.plan_data_changes(plan)

    assert first.startswith("Kafka topic demo.a: ") and third.startswith("Kafka topic demo.c: ")
    assert first.count(";") == 2
    assert "retention.ms" in first and "retention.bytes" in first and "cleanup.policy" in first


# ── what is not gated ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "before, after",
    [
        ({"segment.ms": "1000"}, {"segment.ms": "10"}),
        ({"min.insync.replicas": "2"}, {"min.insync.replicas": "1"}),
        ({"max.message.bytes": "1000"}, {"max.message.bytes": "100"}),
        ({}, {}),
    ],
)
def test_a_setting_that_deletes_nothing_is_not_gated(
    before: Dict[str, str], after: Dict[str, str]
) -> None:
    assert _lost(before, after) == []


def test_partitions_and_replication_changes_are_not_gated() -> None:
    change = _topic({"retention.ms": str(DAY_MS)}, {"retention.ms": str(DAY_MS)})
    change["change"]["after"]["partitions"] = 12
    change["change"]["after"]["replication_factor"] = 3

    assert PLUGIN.plan_data_changes(_plan(change)) == []


@pytest.mark.parametrize(
    "actions",
    [["create"], ["delete"], ["delete", "create"], ["create", "delete"], ["no-op"], ["read"]],
)
def test_only_an_update_in_place_is_read_here(actions: List[str]) -> None:
    """A create has nothing to lose, and a delete or a replace is counted as a destroy by the
    engine (``--allow-data-loss`` is asked for it already)."""
    change = _topic({"retention.ms": str(MONTH_MS)}, {"retention.ms": "1"}, actions=actions)

    assert PLUGIN.plan_data_changes(_plan(change)) == []


def test_other_resources_of_the_module_are_not_read() -> None:
    subject = _topic(
        {"retention.ms": str(MONTH_MS)}, {"retention.ms": "1"}, kind="confluent_schema"
    )

    assert PLUGIN.plan_data_changes(_plan(subject)) == []


@pytest.mark.parametrize("plan", [{}, {"resource_changes": None}, {"resource_changes": [None, 3]}])
def test_a_plan_with_nothing_to_read_gives_nothing(plan: Dict[str, Any]) -> None:
    assert PLUGIN.plan_data_changes(plan) == []


# ── what cannot be read fails closed ─────────────────────────────────────


def test_a_config_the_plan_cannot_show_yet_counts() -> None:
    change = _topic({"retention.ms": str(MONTH_MS)}, {}, unknown={"config": True})

    (line,) = PLUGIN.plan_data_changes(_plan(change))

    assert line == (
        "Kafka topic demo.alarms.v1: the planned config is not known yet, so a cut of "
        "retention or a compaction cannot be ruled out"
    )


def test_one_setting_the_plan_cannot_show_yet_counts_and_the_others_do_not() -> None:
    change = _topic(
        {"retention.ms": str(MONTH_MS), "segment.ms": "5"},
        {"segment.ms": "1"},
        unknown={"config": {"retention.ms": True}},
    )

    (line,) = PLUGIN.plan_data_changes(_plan(change))

    assert "retention.ms is not known yet" in line and "segment.ms" not in line


@pytest.mark.parametrize("value", ["abc", "", "1.5", "7 days"])
def test_a_limit_that_is_not_a_whole_number_counts(value: str) -> None:
    (line,) = _lost({"retention.ms": value}, {"retention.ms": str(DAY_MS)})
    assert "is not a whole number, so a cut cannot be ruled out" in line

    (line,) = _lost({"retention.ms": str(DAY_MS)}, {"retention.ms": value})
    assert "is not a whole number, so a cut cannot be ruled out" in line


# ── through the engine's gate ────────────────────────────────────────────


def _gate(plan: Dict[str, Any], *, allow: bool) -> List[str]:
    """``fluid apply`` of ``plan``: the lines the gate reads, and whether it lets the apply by."""
    changes = runner.saved_plan_changes(plan)
    removals = runner.saved_plan_removals(plan)
    data, _revoked = engine._data_bearing_changes(changes, removals, PLUGIN)
    lost = engine._in_place_changes(PLUGIN, changes, "", {}, shown=plan)
    engine._enforce_data_loss_gate(
        types.SimpleNamespace(allow_data_loss=allow),
        logging.getLogger("t"),
        "kafka",
        changes,
        data,
        lost,
    )
    return lost


@pytest.mark.parametrize(
    "before, after",
    [
        ({"retention.ms": str(MONTH_MS)}, {"retention.ms": str(DAY_MS)}),
        ({"retention.ms": str(MONTH_MS)}, {}),
        ({"cleanup.policy": "delete"}, {"cleanup.policy": "compact"}),
    ],
    ids=["retention 30d to 1d", "retention removed", "delete to compact"],
)
def test_the_apply_is_stopped_without_the_flag_and_goes_on_with_it(
    before: Dict[str, str], after: Dict[str, str]
) -> None:
    plan = _plan(_topic(before, after))

    with pytest.raises(CLIError) as stopped:
        _gate(plan, allow=False)
    assert stopped.value.event == "opentofu_data_loss_gate"
    assert "plan changes existing data in place (Kafka topic demo.alarms.v1: " in str(
        stopped.value.context["error"]
    )
    assert "--allow-data-loss" in str(stopped.value.context["error"])

    assert len(_gate(plan, allow=True)) == 1


@pytest.mark.parametrize(
    "actions",
    [["delete", "create"], ["create", "delete"], ["delete"]],
    ids=["replaced", "replaced, new first", "destroyed"],
)
def test_a_topic_that_is_replaced_or_destroyed_is_stopped_by_the_engine_itself(
    actions: List[str],
) -> None:
    """The plugin reads an update in place only: a replacement or a destroy of a topic is a loss
    of data that the engine's own count already holds."""
    plan = _plan(
        _topic({"retention.ms": str(DAY_MS)}, {"retention.ms": str(DAY_MS)}, actions=actions)
    )

    assert PLUGIN.plan_data_changes(plan) == []
    with pytest.raises(CLIError) as stopped:
        _gate(plan, allow=False)
    assert stopped.value.event == "opentofu_data_loss_gate"
    assert _gate(plan, allow=True) == []


def test_a_raised_retention_goes_through_the_gate_without_the_flag() -> None:
    plan = _plan(_topic({"retention.ms": str(DAY_MS)}, {"retention.ms": str(MONTH_MS)}))

    assert _gate(plan, allow=False) == []
