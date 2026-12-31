# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every change-data-capture connector reads its own changes.

A PostgreSQL replication slot serves one reader, and a MySQL server throws out one of two
readers with one server id. A new connector gets its own, one that exists keeps what it has,
and two that would share a slot are refused before anything is written.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.api.runner import RunState
from fluid_build.build_runners._acquisition_common import build_acquisition_run_context
from fluid_build.build_runners.debezium import runner as dbz
from fluid_build.build_runners.kafka_connect import runner as kc
from fluid_build.schema_manager import FluidSchemaManager
from fluid_build.util.connector_names import own_server_id, own_slot_name

pytestmark = pytest.mark.unit

ENGINES = ["debezium", "kafka-connect"]
VERSIONS = ["0.7.6", "0.7.7", "0.8.0-preview.1"]
CONNECT = "http://kafka-connect.test:8083"
POSTGRES_CLASS = "io.debezium.connector.postgresql.PostgresConnector"
MYSQL_CLASS = "io.debezium.connector.mysql.MySqlConnector"
PASSWORD = "garden-only-pw"  # pragma: allowlist secret
OTHER_PASSWORD = "library-only-pw"  # pragma: allowlist secret
#: The slot a new connector of the plants gets.
OWN = own_slot_name("bronze.shop.plants", "ingest")


def _build(
    engine: str,
    *,
    build_id: str = "ingest",
    kind: str = "postgres",
    connection: Optional[Dict[str, Any]] = None,
    **props: Any,
) -> Dict[str, Any]:
    settings = {"deployment": {"mode": "bring-your-own", "server_url": CONNECT}, **props}
    if engine == "kafka-connect":
        settings.setdefault("connector_class", MYSQL_CLASS if kind == "mysql" else POSTGRES_CLASS)
    return {
        "id": build_id,
        "pattern": "acquisition",
        "engine": engine,
        "capabilities": ["cdc"],
        "outputs": [build_id],
        "properties": {
            "source": {
                "kind": kind,
                "mode": "cdc",
                "streams": ["public.plants"],
                "connection": {
                    "host": "db.shop.example",
                    "port": 3306 if kind == "mysql" else 5432,
                    "database": "shop",
                    "user": "reader",
                    "password": PASSWORD,
                    **(connection or {}),
                },
            },
            "sink": {"format": "parquet"},
            engine: settings,
        },
    }


def _contract(
    *builds: Dict[str, Any], product: str = "bronze.shop.plants", version: str = "0.7.7"
) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": product,
        "name": "Plants",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "productType": "SDP", "owner": {"team": "shop"}},
        "builds": list(builds),
        "exposes": [
            {
                "exposeId": build["id"],
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": f"out/{build['id']}.parquet"},
                },
                "contract": {"schema": [{"name": "plant_id", "type": "integer"}]},
            }
            for build in builds
        ],
    }


def _run(contract: Dict[str, Any], tmp_path: Path, position: int = 0):
    build = contract["builds"][position]
    context = build_acquisition_run_context(build, contract, tmp_path)
    runner = dbz.DebeziumRunner if build["engine"] == "debezium" else kc.KafkaConnectRunner
    return runner().run(context)


def _name(engine: str, product: str = "bronze.shop.plants") -> str:
    prefix = "forge-debezium-" if engine == "debezium" else "forge-"
    return prefix + product.replace(".", "-")


def _deployed(server, engine: str, product: str = "bronze.shop.plants") -> Dict[str, Any]:
    return server.connectors[_name(engine, product)]["config"]


def _there(server, name: str, **config: Any) -> None:
    """A connector that is on the Connect cluster before the run."""
    base = {
        "connector.class": POSTGRES_CLASS,
        "database.hostname": "db.shop.example",
        "database.port": "5432",
        "database.dbname": "shop",
        "database.password": OTHER_PASSWORD,
    }
    server.connectors[name] = {"name": name, "config": {**base, **config}, "type": "source"}


def _writes(server):
    return [call for call in server.calls if call in ("create", "update_config")]


class TestANewConnectorGetsItsOwnReader:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("engine", ENGINES)
    def test_two_products_on_one_database_get_two_slots(
        self, engine, version, kafka_connect_mock, tmp_path
    ):
        for product in ("bronze.shop.plants", "bronze.shop.pots"):
            contract = _contract(_build(engine), product=product, version=version)
            assert _run(contract, tmp_path).state == RunState.SUCCEEDED
        plants = _deployed(kafka_connect_mock, engine)
        pots = _deployed(kafka_connect_mock, engine, "bronze.shop.pots")
        assert plants["slot.name"] == OWN
        assert pots["slot.name"] == own_slot_name("bronze.shop.pots", "ingest")
        # The publication of all tables is shared: it is what was there before.
        expected = "fluid_pub" if engine == "debezium" else None
        assert plants.get("publication.name") == pots.get("publication.name") == expected

    @pytest.mark.parametrize("engine", ENGINES)
    def test_mysql_gets_a_server_id_of_its_own(self, engine, kafka_connect_mock, tmp_path):
        ids = []
        for product in ("bronze.shop.plants", "bronze.shop.pots", "bronze.shop.plants"):
            _run(_contract(_build(engine, kind="mysql"), product=product), tmp_path)
            ids.append(int(_deployed(kafka_connect_mock, engine, product)["database.server.id"]))
        plants, pots, again = ids
        assert plants != pots
        assert plants == again == own_server_id("bronze.shop.plants", "ingest")
        assert 184054 not in ids
        assert all(0 < value < 2**32 for value in ids)

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_second_apply_keeps_it(self, engine, kafka_connect_mock, tmp_path):
        contract = _contract(_build(engine))
        _run(contract, tmp_path)
        first = dict(_deployed(kafka_connect_mock, engine))
        assert _run(contract, tmp_path).state == RunState.SUCCEEDED
        assert _deployed(kafka_connect_mock, engine) == first

    def test_a_filtered_publication_is_not_shared(self, kafka_connect_mock, tmp_path):
        """Debezium rewrites the table list of a filtered publication: two readers of one
        would take each other's tables out of it."""
        filtered = {"publication.autocreate.mode": "filtered"}
        _run(_contract(_build("debezium", extra_config=filtered)), tmp_path)
        config = _deployed(kafka_connect_mock, "debezium")
        assert config["publication.name"] == OWN


class TestWhatTheContractNames:
    @pytest.mark.parametrize("engine", ENGINES)
    def test_postgres(self, engine, kafka_connect_mock, tmp_path):
        named = {"slot_name": "plants_slot", "publication_name": "plants_pub"}
        _run(_contract(_build(engine, connection=named)), tmp_path)
        config = _deployed(kafka_connect_mock, engine)
        assert (config["slot.name"], config["publication.name"]) == ("plants_slot", "plants_pub")

    @pytest.mark.parametrize("engine", ENGINES)
    def test_mysql(self, engine, kafka_connect_mock, tmp_path):
        _run(_contract(_build(engine, kind="mysql", connection={"server_id": 7001})), tmp_path)
        assert _deployed(kafka_connect_mock, engine)["database.server.id"] == "7001"

    def test_extra_config(self, kafka_connect_mock, tmp_path):
        extra = {"slot.name": "extra_slot", "publication.name": "extra_pub"}
        _run(_contract(_build("debezium", extra_config=extra)), tmp_path)
        config = _deployed(kafka_connect_mock, "debezium")
        assert (config["slot.name"], config["publication.name"]) == ("extra_slot", "extra_pub")

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_named_slot_counts_for_a_connector_that_exists(
        self, engine, kafka_connect_mock, tmp_path
    ):
        _there(kafka_connect_mock, _name(engine), **{"slot.name": "fluid_slot"})
        _run(_contract(_build(engine, connection={"slot_name": "plants_slot"})), tmp_path)
        assert _deployed(kafka_connect_mock, engine)["slot.name"] == "plants_slot"


class TestAConnectorThatExistsKeepsWhatItHas:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("engine", ENGINES)
    def test_its_slot_and_publication(self, engine, version, kafka_connect_mock, tmp_path):
        has = {"slot.name": "fluid_slot", "publication.name": "fluid_pub"}
        _there(kafka_connect_mock, _name(engine), **has)
        result = _run(_contract(_build(engine), version=version), tmp_path)
        assert result.state == RunState.SUCCEEDED
        config = _deployed(kafka_connect_mock, engine)
        assert {key: config.get(key) for key in has} == has

    @pytest.mark.parametrize("engine", ENGINES)
    def test_none_stays_none(self, engine, kafka_connect_mock, tmp_path):
        _there(kafka_connect_mock, _name(engine))
        _run(_contract(_build(engine)), tmp_path)
        config = _deployed(kafka_connect_mock, engine)
        assert "slot.name" not in config and "publication.name" not in config

    @pytest.mark.parametrize("has", [{"database.server.id": "184054"}, {}], ids=["one", "none"])
    @pytest.mark.parametrize("engine", ENGINES)
    def test_mysql(self, engine, has, kafka_connect_mock, tmp_path):
        _there(kafka_connect_mock, _name(engine), **{"connector.class": MYSQL_CLASS, **has})
        _run(_contract(_build(engine, kind="mysql")), tmp_path)
        config = _deployed(kafka_connect_mock, engine)
        assert config.get("database.server.id") == has.get("database.server.id")

    def test_a_connector_of_another_kind_is_no_reader_yet(self, kafka_connect_mock, tmp_path):
        jdbc = "io.confluent.connect.jdbc.JdbcSourceConnector"
        _there(kafka_connect_mock, _name("kafka-connect"), **{"connector.class": jdbc})
        _run(_contract(_build("kafka-connect")), tmp_path)
        config = _deployed(kafka_connect_mock, "kafka-connect")
        assert config["slot.name"] == OWN


class TestASlotThatAnotherConnectorReads:
    @pytest.mark.parametrize("engine", ENGINES)
    def test_is_refused_before_anything_is_written(
        self, engine, kafka_connect_mock, tmp_path, caplog
    ):
        _there(kafka_connect_mock, _name(engine), **{"slot.name": "fluid_slot"})
        _there(kafka_connect_mock, "library-loans", **{"slot.name": "fluid_slot"})
        with caplog.at_level(logging.DEBUG):
            result = _run(_contract(_build(engine)), tmp_path)
        assert result.state == RunState.FAILED
        assert _writes(kafka_connect_mock) == []
        for part in (
            f"'{_name(engine)}'",
            "'library-loans'",
            "replication slot 'fluid_slot'",
            "'shop' on db.shop.example:5432",
            "the contract needs no change",
            f"DELETE {CONNECT}/connectors/{_name(engine)}/offsets",
            "first copy",
        ):
            assert part in result.error, part
        for secret in (PASSWORD, OTHER_PASSWORD):
            assert secret not in result.error and secret not in caplog.text

    def test_a_new_connector_that_names_a_slot_in_use(self, kafka_connect_mock, tmp_path):
        _there(kafka_connect_mock, "library-loans", **{"slot.name": "loans"})
        build = _build("debezium", connection={"slot_name": "loans"})
        result = _run(_contract(build), tmp_path)
        assert result.state == RunState.FAILED and _writes(kafka_connect_mock) == []
        assert "Nothing was written" in result.error
        # It has no position yet: nothing to delete, and it copies the tables when it starts.
        assert "DELETE " not in result.error

    def test_no_slot_name_is_debeziums_default(self, kafka_connect_mock, tmp_path):
        """What `kafka-connect` wrote before: two of them read the slot `debezium`."""
        _there(kafka_connect_mock, _name("kafka-connect"))
        _there(kafka_connect_mock, "library-loans")
        result = _run(_contract(_build("kafka-connect")), tmp_path)
        assert result.state == RunState.FAILED
        assert "replication slot 'debezium'" in result.error

    def test_the_command_ends_with_one(self, kafka_connect_mock, tmp_path):
        _there(kafka_connect_mock, "library-loans", **{"slot.name": "loans"})
        contract = _contract(_build("kafka-connect", connection={"slot_name": "loans"}))
        build = contract["builds"][0]
        assert kc.execute_kafka_connect_build(build, contract, tmp_path) == 1

    @pytest.mark.parametrize(
        "other",
        [
            {"database.dbname": "library"},
            {"database.hostname": "db.library.example"},
            {"database.port": "5433"},
            {"slot.name": "another"},
            {"connector.class": "org.example.Source"},
        ],
        ids=["database", "host", "port", "slot", "class"],
    )
    def test_another_database_slot_or_kind_passes(self, other, kafka_connect_mock, tmp_path):
        _there(kafka_connect_mock, "library-loans", **{"slot.name": "loans", **other})
        contract = _contract(_build("debezium", connection={"slot_name": "loans"}))
        assert _run(contract, tmp_path).state == RunState.SUCCEEDED

    @pytest.mark.parametrize("status", [404, 500])
    @pytest.mark.parametrize("engine", ENGINES)
    def test_no_answer_does_not_stop_the_build(
        self, engine, status, kafka_connect_mock, tmp_path, caplog
    ):
        kafka_connect_mock.expand_status = status
        with caplog.at_level(logging.WARNING):
            result = _run(_contract(_build(engine)), tmp_path)
        assert result.state == RunState.SUCCEEDED
        (line,) = [r.getMessage() for r in caplog.records if "slot" in r.getMessage()]
        assert "could not be checked" in line and PASSWORD not in line


class TestAFailedTaskFailsTheRun:
    """A connector says RUNNING while its task has stopped, and names no task at first."""

    UP = [{"id": 0, "state": "RUNNING"}]
    DOWN = [
        {
            "id": 0,
            "state": "FAILED",
            "trace": "io.debezium.DebeziumException: the offset is no longer available "
            f"(password={PASSWORD}, {PASSWORD})\n\tat io.debezium.Task.start(Task.java:1)",
        }
    ]
    STARTING = [{"id": 0, "state": "UNASSIGNED"}]

    @staticmethod
    def _apply(engine, server, tmp_path, answers, timeout=5):
        server.task_answers = list(answers)
        build = _build(engine, status_timeout_seconds=timeout, poll_interval_seconds=0.01)
        result = _run(_contract(build), tmp_path)
        return result, server.calls.count("status")

    @pytest.mark.parametrize("first", [[], STARTING], ids=["none-named", "starting"])
    @pytest.mark.parametrize("engine", ENGINES)
    def test_it_waits_for_the_task_to_run(self, engine, first, kafka_connect_mock, tmp_path):
        result, asked = self._apply(engine, kafka_connect_mock, tmp_path, [first, first, self.UP])
        assert result.state == RunState.SUCCEEDED and asked == 3

    @pytest.mark.parametrize(
        "answers", [[[], DOWN], [DOWN], [STARTING, DOWN]], ids=["late", "at-once", "starting"]
    )
    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_failed_task_fails_it(self, engine, answers, kafka_connect_mock, tmp_path):
        result, _ = self._apply(engine, kafka_connect_mock, tmp_path, answers)
        assert result.state == RunState.FAILED
        assert result.facets["connector_state"] == "RUNNING"
        assert "no longer available" in result.facets["failed_task_traces"][0]

    def test_debezium_says_why_in_one_line(self, kafka_connect_mock, tmp_path, caplog):
        with caplog.at_level(logging.DEBUG):
            result, _ = self._apply("debezium", kafka_connect_mock, tmp_path, [self.DOWN])
        assert result.error.startswith(
            "debezium: a task of connector 'forge-debezium-bronze-shop-plants' FAILED: "
            "the offset is no longer available"
        )
        assert "\n" not in result.error and "Task.java" not in result.error
        for text in (result.error, result.facets["failed_task_traces"][0], caplog.text):
            assert PASSWORD not in text

    def test_the_debezium_command_ends_with_one(self, kafka_connect_mock, tmp_path):
        kafka_connect_mock.task_answers = [[], self.DOWN]
        contract = _contract(_build("debezium", poll_interval_seconds=0.01))
        assert dbz.execute_debezium_build(contract["builds"][0], contract, tmp_path) == 1

    @pytest.mark.parametrize("engine", ENGINES)
    def test_no_task_ever_named_is_judged_as_before(self, engine, kafka_connect_mock, tmp_path):
        result, asked = self._apply(engine, kafka_connect_mock, tmp_path, [[]], timeout=0.2)
        assert result.state == RunState.SUCCEEDED and asked > 1


class _Clock:
    """Stands in for the module ``time`` of a runner: nobody waits, and the time still passes."""

    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class TestAfterAChange:
    """Connect answers a PUT before it restarts anything, so what ``/status`` says right after
    one is about the tasks from before."""

    UP = [{"id": 0, "state": "RUNNING"}]
    DOWN = [{"id": 0, "state": "FAILED", "trace": "io.debezium.DebeziumException: no position"}]

    def _apply_twice(self, engine, second, server, tmp_path, monkeypatch):
        """A first apply, then ``second`` on a worker whose tasks fail 2 s after it. The runner's
        clock moves only when it waits, so a slow machine sees the same."""
        first = _build(engine, poll_interval_seconds=0.5)
        assert _run(_contract(first), tmp_path).state == RunState.SUCCEEDED
        clock = _Clock()
        monkeypatch.setattr(kc, "time", clock)
        monkeypatch.setattr(kc, "_RESTART_SECONDS", 10.0)
        server._tasks = lambda: self.UP if clock.now < 2.0 else self.DOWN
        asked = server.calls.count("status")
        result = _run(_contract(second), tmp_path)
        return result, server.calls.count("status") - asked

    @pytest.mark.parametrize("engine", ENGINES)
    def test_the_tasks_from_before_are_not_the_answer(
        self, engine, kafka_connect_mock, tmp_path, monkeypatch
    ):
        changed = _build(engine, poll_interval_seconds=0.5, connection={"slot_name": "other"})
        result, _ = self._apply_twice(engine, changed, kafka_connect_mock, tmp_path, monkeypatch)
        assert result.state == RunState.FAILED

    @pytest.mark.parametrize("engine", ENGINES)
    def test_an_unchanged_connector_is_not_waited_for(
        self, engine, kafka_connect_mock, tmp_path, monkeypatch
    ):
        same = _build(engine, poll_interval_seconds=0.5)
        result, asked = self._apply_twice(engine, same, kafka_connect_mock, tmp_path, monkeypatch)
        assert result.state == RunState.SUCCEEDED and asked == 1

    def test_the_wait_stays_inside_the_timeout(self, kafka_connect_mock, tmp_path, monkeypatch):
        monkeypatch.setattr(kc, "_RESTART_SECONDS", 60.0)
        _there(kafka_connect_mock, _name("debezium"))
        build = _build("debezium", status_timeout_seconds=0.2, poll_interval_seconds=0.01)
        started = time.monotonic()
        assert _run(_contract(build), tmp_path).state == RunState.SUCCEEDED
        assert time.monotonic() - started < 10

    def test_what_connect_stores_is_compared(self):
        """Connect adds ``name`` and holds every value as text."""
        stored = {"config": {"name": "a", "tasks.max": "1", "tombstones.on.delete": "false"}}
        assert not kc._changes(stored, {"tasks.max": 1, "tombstones.on.delete": False})
        assert kc._changes(stored, {"tasks.max": "1"})
        assert not kc._changes(None, {"tasks.max": "1"})


class TestDebeziumServer:
    """No Kafka Connect: the offsets file says that it ran, its own config file what it read."""

    @pytest.fixture(autouse=True)
    def _server(self, monkeypatch, tmp_path):
        def booted(argv, **_kwargs):
            raise subprocess.TimeoutExpired(argv, 1)

        monkeypatch.setattr(dbz.subprocess, "run", booted)
        script = tmp_path / "install" / "run.sh"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        self.binary = str(script)
        self.project = tmp_path / "project"
        self.project.mkdir()
        self.state = self.project / ".fluid" / "debezium" / "bronze.shop.plants" / "ingest"

    def _apply(self, **source: Any) -> Dict[str, str]:
        build = _build(
            "debezium",
            deployment={"mode": "embedded"},
            server={"sink": {"type": "http", "config": {"url": "http://recorder.example/"}}},
            server_binary=self.binary,
            **source,
        )
        assert _run(_contract(build), self.project).state == RunState.SUCCEEDED
        lines = (self.state / "application.properties").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)

    def test_a_new_one_gets_its_own_and_keeps_it(self):
        first = self._apply()
        assert first["debezium.source.slot.name"] == OWN
        assert first["debezium.source.publication.name"] == "fluid_pub"
        (self.state / "offsets.dat").write_bytes(b"offsets")
        assert self._apply()["debezium.source.slot.name"] == OWN

    def test_offsets_of_an_earlier_release_keep_fluid_slot(self):
        self.state.mkdir(parents=True)
        (self.state / "offsets.dat").write_bytes(b"offsets")
        assert self._apply()["debezium.source.slot.name"] == "fluid_slot"

    def test_offsets_in_the_project_keep_fluid_slot(self):
        (self.project / "data").mkdir()
        (self.project / "data" / "offsets.dat").write_bytes(b"offsets")
        assert self._apply()["debezium.source.slot.name"] == "fluid_slot"

    def test_a_config_file_without_offsets_says_nothing(self):
        self.state.mkdir(parents=True)
        (self.state / "application.properties").write_text("debezium.source.slot.name=fluid_slot")
        props = self._apply()
        assert props["debezium.source.slot.name"] == OWN

    @pytest.mark.parametrize("ran", [False, True])
    def test_mysql(self, ran):
        if ran:
            self.state.mkdir(parents=True)
            (self.state / "offsets.dat").write_bytes(b"offsets")
        expected = "184054" if ran else str(own_server_id("bronze.shop.plants", "ingest"))
        assert self._apply(kind="mysql")["debezium.source.database.server.id"] == expected

    def test_a_named_slot_counts(self):
        self.state.mkdir(parents=True)
        (self.state / "offsets.dat").write_bytes(b"offsets")
        props = self._apply(connection={"slot_name": "plants_slot"})
        assert props["debezium.source.slot.name"] == "plants_slot"


class TestTheDerivedName:
    def test_it_is_readable_and_fits_postgres(self):
        name = own_slot_name("Bronze.Shop-Plants", "Ingest 1")
        assert re.fullmatch(r"fluid_bronze_shop_plants_ingest_1_[0-9a-f]{8}", name)

    @pytest.mark.parametrize(
        "one, other",
        [
            (("orders", "eu_cdc"), ("orders_eu", "cdc")),
            (("sales.eu", "cdc"), ("sales-eu", "cdc")),
        ],
        ids=["where-the-build-starts", "a-dot-and-a-dash"],
    )
    def test_two_that_read_alike_get_two(self, one, other):
        names = [own_slot_name(*one), own_slot_name(*other)]
        assert names[0] != names[1] and names[0][:-9] == names[1][:-9]
        for name in names:
            assert len(name) <= 63 and re.fullmatch(r"[a-z0-9_]+", name)

    def test_a_long_one_is_cut_with_a_digest(self):
        product = "bronze.shop." + "plants_" * 12
        names = {own_slot_name(product, build) for build in ("ingest", "ingest_again")}
        assert len(names) == 2
        for name in names:
            assert len(name) == 63 and re.fullmatch(r"[a-z0-9_]+", name)
        assert own_slot_name(product, "ingest") == own_slot_name(product, "ingest")


class TestTwoBuildsOfOneContract:
    @staticmethod
    def _errors(*builds: Dict[str, Any], version: str = "0.7.7"):
        contract = _contract(*builds, version=version)
        result = FluidSchemaManager().validate_contract(contract, offline_only=True)
        return [e for e in result.errors if "replication slot" in e], result

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("engine", ENGINES)
    def test_one_slot_of_one_database_is_refused(self, engine, version):
        named = {"slot_name": "plants_slot"}
        errors, result = self._errors(
            _build(engine, build_id="a", connection=named, connector_name="a", server_name="a"),
            _build(engine, build_id="b", connection=named, connector_name="b", server_name="b"),
            version=version,
        )
        (message,) = errors
        assert message.startswith("builds[1]: it would read replication slot 'plants_slot'")
        assert "builds[0]" in message and "source.connection.slot_name" in message
        assert PASSWORD not in message
        assert result.issue_meta[message][0] == "contract_connector_name_clash"

    def test_both_engines_and_extra_config(self):
        errors, _ = self._errors(
            _build("kafka-connect", build_id="a", connection={"slot_name": "one"}),
            _build("debezium", build_id="b", extra_config={"slot.name": "one"}),
        )
        assert len(errors) == 1

    @pytest.mark.parametrize(
        "second",
        [{"slot_name": "other"}, {"slot_name": "one", "database": "library"}, {}],
        ids=["slot", "database", "none"],
    )
    def test_another_slot_or_database_passes(self, second):
        errors, _ = self._errors(
            _build("debezium", build_id="a", connection={"slot_name": "one"}, server_name="a"),
            _build(
                "debezium", build_id="b", connection=second, connector_name="b", server_name="b"
            ),
        )
        assert errors == []
