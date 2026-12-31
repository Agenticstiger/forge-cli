# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two builds of one contract never take over each other's Kafka Connect connectors."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.schema_manager import FluidSchemaManager
from fluid_build.util.connector_names import (
    _has_sink,
    debezium_names,
    kafka_connect_names,
    name_clashes,
)

pytestmark = pytest.mark.unit

CONNECT = "http://connect.library.example:8083"
SINK = {"connector.class": "org.example.Sink", "topics": "loans"}


def _build(build_id: str, engine: str = "kafka-connect", **props: Any) -> Dict[str, Any]:
    settings = {"deployment": {"mode": "bring-your-own", "server_url": CONNECT}, **props}
    return {
        "id": build_id,
        "pattern": "acquisition",
        "engine": engine,
        "capabilities": ["streaming", "at_least_once"],
        "outputs": [build_id],
        "properties": {
            "source": {
                "kind": "postgres",
                "connection": {"host": "db.library.example", "database": "library"},
                "streams": [f"public.{build_id}"],
                "mode": "cdc" if engine == "debezium" else "incremental_append",
            },
            "sink": {"format": "parquet"},
            engine: settings,
        },
    }


def _contract(*builds: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "bronze.library.desk",
        "name": "Library desk",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "builds": copy.deepcopy(list(builds)),
        "exposes": [
            {
                "exposeId": build["id"],
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": f"out/{build['id']}.parquet"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
            for build in builds
        ],
    }


def _messages(*builds: Dict[str, Any]) -> List[str]:
    return [message for _, message in name_clashes(_contract(*builds))]


@pytest.mark.parametrize("engine", ["kafka-connect", "debezium"])
def test_two_builds_with_the_default_name_are_refused(engine):
    first, *_ = _messages(_build("loans", engine), _build("fines", engine))
    assert first.startswith("builds[1]: its connector 'forge-")
    assert "builds[0]" in first
    # Which one to leave alone: renaming the running one would leave it behind.
    assert "the build that ran last: leave that build as it is" in first
    assert f"set properties.{engine}.connector_name on the other" in first


def test_one_build_keeps_its_name():
    assert _messages(_build("loans")) == []
    assert kafka_connect_names({}, "bronze.library.desk", has_sink=True) == (
        "forge-bronze-library-desk",
        "forge-bronze-library-desk-sink",
        None,
    )
    assert debezium_names({}, "bronze.library.desk") == (
        "forge-debezium-bronze-library-desk",
        None,
        "bronze_library_desk",
    )


def test_a_name_of_its_own_parts_them():
    assert _messages(_build("loans"), _build("fines", connector_name="desk-fines")) == []


def test_a_sink_named_like_another_builds_source_is_refused():
    loans = _build("loans", connector_name="desk", sink_connector_config=SINK)
    (message,) = _messages(loans, _build("fines", connector_name="desk-sink"))
    assert "'desk-sink'" in message
    assert (
        _messages(_build("loans", connector_name="desk"), _build("f", connector_name="desk-sink"))
        == []
    )


def test_two_debezium_builds_with_one_server_name_are_refused():
    """It is the prefix of the topics and of the schema history, whatever the connector's name."""
    fines = _build("fines", "debezium", connector_name="desk-fines")
    (message,) = _messages(_build("loans", "debezium"), fines)
    assert "server name 'bronze_library_desk'" in message
    assert "set properties.debezium.server_name (or topic.prefix" in message
    # With a connector name each, both can be running: the new name is not free for its readers.
    assert "If both run" in message and "move its readers" in message
    fines["properties"]["debezium"]["server_name"] = "desk_fines"
    assert _messages(_build("loans", "debezium"), fines) == []


def test_the_same_name_on_two_connect_addresses_is_fine():
    fines = _build("fines")
    fines["properties"]["kafka-connect"]["deployment"]["server_url"] = "http://other.example:8083"
    assert _messages(_build("loans"), fines) == []


@pytest.mark.parametrize(
    "url",
    [
        f"{CONNECT}/",
        "HTTP://Connect.Library.example:8083",
        "http://desk@connect.library.example:8083",
    ],
)
def test_another_spelling_of_the_address_is_the_same_cluster(url):
    fines = _build("fines")
    fines["properties"]["kafka-connect"]["deployment"]["server_url"] = url
    (message,) = _messages(_build("loans"), fines)
    assert "desk@" not in message and "8083" not in message


def test_the_default_port_is_the_same_address():
    loans, fines = _build("loans"), _build("fines")
    loans["properties"]["kafka-connect"]["deployment"]["server_url"] = "https://connect.example"
    fines["properties"]["kafka-connect"]["deployment"]["server_url"] = "https://connect.example:443"
    assert len(_messages(loans, fines)) == 1
    fines["properties"]["kafka-connect"]["deployment"]["server_url"] = "http://connect.example:443"
    assert _messages(loans, fines) == []


def test_a_template_is_compared_as_what_it_stands_for(monkeypatch):
    monkeypatch.setenv("LIBRARY_CONNECT", CONNECT)
    monkeypatch.setenv("LIBRARY_NAME", "desk")
    loans = _build("loans", connector_name="desk")
    fines = _build("fines", connector_name="{{ env.LIBRARY_NAME }}")
    fines["properties"]["kafka-connect"]["deployment"]["server_url"] = "{{ env.LIBRARY_CONNECT }}"
    (message,) = _messages(loans, fines)
    # As the contract writes it: what a variable holds is not repeated.
    assert "its connector '{{ env.LIBRARY_NAME }}' has the name" in message
    monkeypatch.setenv("LIBRARY_NAME", "counter")
    assert _messages(loans, fines) == []


def test_a_template_that_is_not_set_is_left_alone(monkeypatch, caplog):
    monkeypatch.delenv("LIBRARY_NAME", raising=False)
    fines = _build("fines", connector_name="{{ env.LIBRARY_NAME }}")
    assert _messages(_build("loans", connector_name="desk"), fines) == []
    assert caplog.records == []


def test_the_topic_prefix_of_extra_config_is_the_one_that_counts():
    """The runner merges it last."""

    def build(name: str, **more: Any) -> Dict[str, Any]:
        return _build(name, "debezium", connector_name=f"desk-{name}", **more)

    a, b = {"topic.prefix": "a"}, {"topic.prefix": "b"}
    assert _messages(build("loans", extra_config=a), build("fines", extra_config=b)) == []
    (message,) = _messages(
        build("loans", extra_config=a, server_name="x"),
        build("fines", extra_config=a, server_name="y"),
    )
    assert "server name 'a'" in message and "topic.prefix, where extra_config sets it" in message


def test_the_message_names_what_two_debezium_builds_share_in_the_database():
    first, *_ = _messages(_build("loans", "debezium"), _build("fines", "debezium"))
    assert "source.connection.slot_name on PostgreSQL" in first
    assert "source.connection.server_id on MySQL" in first
    assert "slot_name" not in _messages(_build("loans"), _build("fines"))[0]


@pytest.mark.parametrize("sink", ["parquet", 3, ["iceberg"]])
def test_a_sink_of_another_shape_is_left_to_the_schema(sink):
    fines = _build("fines", connector_name="desk-fines")
    fines["properties"]["sink"] = sink
    assert _messages(_build("loans"), fines) == []


@pytest.mark.parametrize("written", [None, {}, SINK], ids=["absent", "empty", "written"])
@pytest.mark.parametrize("enabled", [None, True, False])
@pytest.mark.parametrize("sink", [None, {}, {"format": "parquet"}, {"format": "Iceberg"}])
def test_the_sink_it_counts_is_the_one_the_runner_deploys(sink, enabled, written):
    from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import iceberg_sink_plan

    build = _build("loans")
    props = build["properties"]["kafka-connect"]
    build["properties"]["sink"] = sink
    if enabled is not None:
        props["iceberg_sink_enabled"] = enabled
    if written is not None:
        props["sink_connector_config"] = written
    plan = iceberg_sink_plan(build)
    assert _has_sink(build, props) is (bool(written) or bool(plan and plan.derives))


def test_the_change_that_parts_them_can_be_diffed_against_the_contract_with_the_clash():
    from fluid_build.api.changelog import _BASELINE_MAY_REPEAT, _schema_errors

    clash = _contract(_build("loans"), _build("fines"))
    assert len(_schema_errors(FluidSchemaManager(), clash)) == 1
    assert _schema_errors(FluidSchemaManager(), clash, tolerated=_BASELINE_MAY_REPEAT) == []


def test_a_build_without_a_connect_cluster_is_not_looked_at():
    embedded = _build("fines", "debezium")
    embedded["properties"]["debezium"]["deployment"] = {"mode": "embedded", "server_url": CONNECT}
    assert _messages(_build("loans", "debezium"), embedded) == []
    unset = _build("fines")
    del unset["properties"]["kafka-connect"]["deployment"]["server_url"]
    assert _messages(_build("loans"), unset) == []


@pytest.mark.parametrize("shape", [None, 3, "x", [], {"properties": 3}, {"engine": "debezium"}])
def test_a_build_of_another_shape_is_left_to_the_schema(shape):
    assert name_clashes({"id": "a", "builds": [_build("loans"), shape]}) == []
    assert name_clashes({"builds": shape}) == []


def test_three_builds_name_the_first_each_time():
    clashes = name_clashes(_contract(_build("a"), _build("b"), _build("c")))
    assert [position for position, _ in clashes] == [1, 2]
    assert all("builds[0]" in message for _, message in clashes)


def test_validate_plan_and_apply_give_the_same_refusal(tmp_path: Path):
    from fluid_build.cli._common import CLIError
    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply

    contract = _contract(_build("loans"), _build("fines"))
    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    assert len(result.errors) == 1, result.errors
    message = result.errors[0]
    event, pointer, fix = result.issue_meta[message]
    assert (event, pointer) == ("contract_connector_name_clash", "/builds/1/properties")
    for command in ("plan", "apply"):
        with pytest.raises(CLIError) as refused:
            _gate_contract_for_plan_or_apply(contract, logging.getLogger("t"), command=command)
        assert message in json.dumps(refused.value.context, default=str).replace('\\"', '"')


@pytest.mark.parametrize("named, clashes", [(False, 1), (True, 0)])
def test_builds_without_an_id_and_with_one_name_are_told_both_once(named, clashes):
    """Two faults, one line each: an id tells the runs apart, a name the connectors."""
    from fluid_build.cli.validate import validate_loaded_contract

    more = {"connector_name": "desk-fines"} if named else {}
    contract = _contract(_build("loans"), _build("fines", **more))
    for build in contract["builds"]:
        del build["id"]
    errors = validate_loaded_contract(contract).errors
    assert len([e for e in errors if "Give each build an id of its own" in e]) == 1
    assert len([e for e in errors if "its connector 'forge-bronze-library-desk'" in e]) == clashes


class _Connect:
    """The Connect REST API of a runner: which connector got which config."""

    def __init__(self) -> None:
        self.connectors: Dict[str, Dict[str, Any]] = {}

    def __call__(self, *_a: Any, **_k: Any) -> "_Connect":
        return self

    def get_connector(self, name: str) -> Any:
        return self.connectors.get(name)

    def create_connector(self, name: str, config: Dict[str, Any]) -> None:
        self.connectors[name] = config

    update_config = create_connector

    def get_status(self, _name: str) -> Dict[str, Any]:
        return {"connector": {"state": "RUNNING"}, "tasks": [{"id": 0, "state": "RUNNING"}]}

    def close(self) -> None:
        pass


@pytest.mark.parametrize("engine", ["kafka-connect", "debezium"])
def test_the_runner_and_the_check_use_one_name(engine, monkeypatch, tmp_path):
    from fluid_build.build_runners._acquisition_common import build_acquisition_run_context
    from fluid_build.build_runners.debezium import runner as debezium
    from fluid_build.build_runners.kafka_connect import runner as kafka_connect
    from fluid_build.util.connector_names import _deployed

    module, runner = {
        "kafka-connect": (kafka_connect, kafka_connect.KafkaConnectRunner),
        "debezium": (debezium, debezium.DebeziumRunner),
    }[engine]
    connect = _Connect()
    monkeypatch.setattr(module, "KafkaConnectRestClient", connect)
    monkeypatch.setattr(module, "refuse_unless_host_allowed", lambda *a, **k: None)
    more = {"sink_connector_config": SINK} if engine == "kafka-connect" else {}
    contract = _contract(_build("loans", engine, **more))
    context = build_acquisition_run_context(contract["builds"][0], contract, tmp_path)
    runner().run(context)
    (deployed,) = _deployed(contract)
    names = deployed.names
    assert set(connect.connectors) == {name for name in (names.source, names.sink) if name}
    if engine == "debezium":
        assert connect.connectors[names.source]["topic.prefix"] == names.server
