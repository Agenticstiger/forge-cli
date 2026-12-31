# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` restarts what failed on Kafka Connect, once, and says why it had failed.

Kafka Connect does not restart the task of a connector whose settings did not change, so a
second apply after the cause was repaired found the same failed task.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

import httpx
import pytest

from fluid_build.api.runner import RunState
from fluid_build.build_runners._deployment_host_policy import DeploymentHostError
from fluid_build.build_runners.debezium import runner as dbz
from fluid_build.build_runners.kafka_connect import runner as kc
from tests.build_runners.test_one_slot_per_product import (
    ENGINES,
    PASSWORD,
    _build,
    _Clock,
    _contract,
    _name,
    _run,
)

pytestmark = pytest.mark.unit

SLOTS_TAKEN = (
    "io.debezium.DebeziumException: Creation of replication slot failed\n"
    "\tat io.debezium.connector.postgresql.PostgresConnectorTask.start(Task.java:1)\n"
    "Caused by: org.postgresql.util.PSQLException: ERROR: all replication slots are in use\n"
    "  Hint: Free one or increase max_replication_slots.\n"
    "\tat org.postgresql.core.v3.QueryExecutorImpl.receive(QueryExecutorImpl.java:2)\n"
    "\t... 12 more\n"
)
SLOTS_REASON = (
    "Creation of replication slot failed (ERROR: all replication slots are in use "
    "Hint: Free one or increase max_replication_slots)"
)
NO_TABLE = "org.apache.kafka.connect.errors.ConnectException: the table is gone\n\tat X.y(X.java:1)"
_RUNNING = {"id": 0, "state": "RUNNING"}


def _failed(trace: str, task: int = 0) -> Dict[str, Any]:
    return {"id": task, "state": "FAILED", "trace": trace}


def _status(*tasks: Dict[str, Any], connector: str = "RUNNING") -> Dict[str, Any]:
    return {"connector": {"state": connector}, "tasks": list(tasks)}


def _broken(
    server: Any,
    *,
    until_restarted: bool = True,
    trace: str = SLOTS_TAKEN,
    after: Optional[str] = None,
    only: Optional[str] = None,
) -> None:
    """Every connector (or ``only`` that one) has a failed task, until a restart of it when
    ``until_restarted``; ``after`` is the trace it fails with from then on."""

    def status_of(name: str) -> Dict[str, Any]:
        restarted = any(part.split("/")[0] == name for part in server.restarts)
        if only not in (None, name) or (restarted and until_restarted and after is None):
            return _status(_RUNNING)
        return _status(_failed(after if restarted and after else trace))

    server.status_of = status_of


def _engine_build(engine: str, **props: Any) -> Dict[str, Any]:
    return _build(engine, poll_interval_seconds=0.01, status_timeout_seconds=5, **props)


class TestARunRestartsWhatFailed:
    @pytest.mark.parametrize("engine", ENGINES)
    def test_an_unchanged_connector_runs_again(self, engine, kafka_connect_mock, tmp_path, capsys):
        contract = _contract(_engine_build(engine))
        assert _run(contract, tmp_path).state == RunState.SUCCEEDED
        assert kafka_connect_mock.restarts == []
        _broken(kafka_connect_mock)
        result = _run(contract, tmp_path)
        assert result.state == RunState.SUCCEEDED and result.error is None
        assert kafka_connect_mock.restarts == [f"{_name(engine)}/0"]
        assert result.facets["restarted"] == [{"connector": _name(engine), "reason": SLOTS_REASON}]
        said = capsys.readouterr()
        assert said.out == ""
        printed = " ".join(said.err.split())
        assert f"{engine}: connector '{_name(engine)}' had failed: {SLOTS_REASON}." in printed
        assert "forge restarted it and it runs." in printed

    @pytest.mark.parametrize("engine", ENGINES)
    def test_it_fails_again_with_the_new_reason(self, engine, kafka_connect_mock, tmp_path, capsys):
        _broken(kafka_connect_mock, after=NO_TABLE)
        result = _run(_contract(_engine_build(engine)), tmp_path)
        assert result.state == RunState.FAILED
        assert kafka_connect_mock.restarts == [f"{_name(engine)}/0"]
        assert result.error == (
            f"{engine}: a task of connector '{_name(engine)}' FAILED: the table is gone. "
            "Repair the cause and run `fluid apply` again: it restarts the task."
        )
        assert "had failed" not in capsys.readouterr().err

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_new_and_a_changed_connector_are_restarted_once(
        self, engine, kafka_connect_mock, tmp_path
    ):
        _broken(kafka_connect_mock, until_restarted=False)
        assert _run(_contract(_engine_build(engine)), tmp_path).state == RunState.FAILED
        assert len(kafka_connect_mock.restarts) == 1
        changed = _engine_build(engine, connection={"slot_name": "another"})
        assert _run(_contract(changed), tmp_path).state == RunState.FAILED
        assert len(kafka_connect_mock.restarts) == 2

    @pytest.mark.parametrize("engine", ENGINES)
    def test_only_the_failed_task_is_restarted(self, engine, kafka_connect_mock, tmp_path):
        def status_of(_name: str) -> Dict[str, Any]:
            second = {"id": 1, "state": "RUNNING"}
            if not kafka_connect_mock.restarts:
                second = _failed(SLOTS_TAKEN, task=1)
            return _status(_RUNNING, second)

        kafka_connect_mock.status_of = status_of
        assert _run(_contract(_engine_build(engine)), tmp_path).state == RunState.SUCCEEDED
        assert kafka_connect_mock.restarts == [f"{_name(engine)}/1"]

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_failed_connector_is_restarted(self, engine, kafka_connect_mock, tmp_path, capsys):
        def status_of(_name: str) -> Dict[str, Any]:
            if kafka_connect_mock.restarts:
                return _status(_RUNNING)
            return {"connector": {"state": "FAILED", "trace": NO_TABLE}, "tasks": []}

        kafka_connect_mock.status_of = status_of
        assert _run(_contract(_engine_build(engine)), tmp_path).state == RunState.SUCCEEDED
        assert kafka_connect_mock.restarts == [_name(engine)]
        assert "had failed: the table is gone." in " ".join(capsys.readouterr().err.split())

    def test_the_sink_alone(self, kafka_connect_mock, tmp_path):
        sink = f"{_name('kafka-connect')}-sink"
        _broken(kafka_connect_mock, only=sink)
        build = _engine_build("kafka-connect", sink_connector_config={"topics": "plants"})
        result = _run(_contract(build), tmp_path)
        assert result.state == RunState.SUCCEEDED
        assert kafka_connect_mock.restarts == [f"{sink}/0"]
        assert result.facets["restarted"][0]["connector"] == sink

    def test_source_and_sink_are_both_named(self, kafka_connect_mock, tmp_path):
        source = _name("kafka-connect")
        _broken(kafka_connect_mock, until_restarted=False)
        build = _engine_build("kafka-connect", sink_connector_config={"topics": "plants"})
        result = _run(_contract(build), tmp_path)
        assert result.error.startswith(f"kafka-connect: a task of connector '{source}' FAILED: ")
        assert f"a task of connector '{source}-sink' FAILED: " in result.error
        assert result.error.count("Repair the cause") == 1
        assert kafka_connect_mock.restarts == [f"{source}/0", f"{source}-sink/0"]

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_healthy_connector_gets_no_restart(self, engine, kafka_connect_mock, tmp_path):
        result = _run(_contract(_engine_build(engine)), tmp_path)
        assert result.state == RunState.SUCCEEDED and result.facets["restarted"] == []
        assert kafka_connect_mock.restarts == []

    def test_a_task_without_an_id_is_left_alone(self, kafka_connect_mock, tmp_path, monkeypatch):
        """``None`` stands for the connector itself: a task without an id is not one of them,
        and with nothing to restart there is nothing to wait for."""
        clock = _Clock()
        monkeypatch.setattr(kc, "time", clock)
        monkeypatch.setattr(kc, "_RESTART_SECONDS", 10.0)
        nameless = {"state": "FAILED", "trace": SLOTS_TAKEN}
        kafka_connect_mock.status_of = lambda _n: _status(nameless)
        result = _run(_contract(_engine_build("debezium")), tmp_path)
        assert result.state == RunState.FAILED and SLOTS_REASON in result.error
        assert kafka_connect_mock.restarts == [] and clock.now == 0

    @pytest.mark.parametrize("state", ["PAUSED", "STOPPED"])
    def test_what_a_person_stopped_is_left_alone(self, state, kafka_connect_mock, tmp_path):
        kafka_connect_mock.status_of = lambda _n: _status(_failed(SLOTS_TAKEN), connector=state)
        build = _build("debezium", poll_interval_seconds=0.01, status_timeout_seconds=0.1)
        assert _run(_contract(build), tmp_path).state == RunState.FAILED
        assert kafka_connect_mock.restarts == []


class TestARestartThatIsNotTaken:
    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_rebalance_is_asked_again(self, engine, kafka_connect_mock, tmp_path):
        kafka_connect_mock.restart_answers = [409, 409, 204]
        kafka_connect_mock.status_of = lambda _n: _status(
            _failed(SLOTS_TAKEN) if len(kafka_connect_mock.restarts) < 3 else _RUNNING
        )
        result = _run(_contract(_engine_build(engine)), tmp_path)
        assert result.state == RunState.SUCCEEDED
        assert kafka_connect_mock.restarts == [f"{_name(engine)}/0"] * 3

    def test_a_rebalance_that_does_not_end(self, kafka_connect_mock, tmp_path, monkeypatch):
        monkeypatch.setattr(kc, "time", _Clock())
        kafka_connect_mock.restart_answers = [409]
        _broken(kafka_connect_mock, until_restarted=False)
        result = _run(_contract(_engine_build("debezium")), tmp_path)
        assert result.state == RunState.FAILED
        assert SLOTS_REASON.rstrip(".") in result.error
        assert "forge could not restart it (HTTP 409, Kafka Connect is rebalancing)" in result.error
        assert result.facets["restarted"] == []

    @pytest.mark.parametrize("status", [403, 404, 405, 500])
    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_refusal_is_said_without_its_body(
        self, engine, status, kafka_connect_mock, tmp_path, caplog
    ):
        kafka_connect_mock.restart_answers = [status]
        _broken(kafka_connect_mock, until_restarted=False)
        with caplog.at_level(logging.DEBUG):
            result = _run(_contract(_engine_build(engine)), tmp_path)
        assert result.state == RunState.FAILED and len(kafka_connect_mock.restarts) == 1
        assert result.error == (
            f"{engine}: a task of connector '{_name(engine)}' FAILED: {SLOTS_REASON.rstrip('.')}. "
            f"forge could not restart it (HTTP {status}). Repair the cause, restart it in Kafka "
            "Connect and run `fluid apply` again."
        )
        assert "body-of-the-worker" not in result.error + caplog.text

    def test_no_connection(self, kafka_connect_mock, tmp_path, monkeypatch):
        def refused(*_a: Any, **_k: Any) -> int:
            raise httpx.ConnectError("no route to the worker")

        monkeypatch.setattr(kc.KafkaConnectRestClient, "restart", refused)
        _broken(kafka_connect_mock)
        result = _run(_contract(_engine_build("debezium")), tmp_path)
        assert "forge could not restart it (ConnectError)" in result.error

    def test_the_guard_refusal_passes(self):
        class Client:
            def get_status(self, _name: str) -> Dict[str, Any]:
                return _status(_failed(SLOTS_TAKEN))

            def restart(self, _name: str, _task: Optional[int] = None) -> int:
                raise DeploymentHostError(what="refused", why="test", fix="none", doc="")

        with pytest.raises(DeploymentHostError):
            kc._poll_connector_health(Client(), "n", timeout=1.0, interval=0.01)


class TestAfterTheRestart:
    """The runner's clock moves only when it waits."""

    @staticmethod
    def _apply(server, tmp_path, monkeypatch, *, timeout, stale, then):
        """A worker that shows the failed task for ``stale`` seconds after the restart and
        ``then`` from there on. Returns the result and the seconds the run waited."""
        clock = _Clock()
        monkeypatch.setattr(kc, "time", clock)
        monkeypatch.setattr(kc, "_RESTART_SECONDS", 10.0)
        asked: List[float] = []

        def status_of(_name: str) -> Dict[str, Any]:
            if server.restarts and not asked:
                asked.append(clock.now)
            old = not asked or clock.now < asked[0] + stale
            return _status(_failed(SLOTS_TAKEN) if old else then)

        server.status_of = status_of
        build = _build("debezium", poll_interval_seconds=0.5, status_timeout_seconds=timeout)
        return _run(_contract(build), tmp_path), clock.now

    def test_the_old_status_is_not_the_answer(self, kafka_connect_mock, tmp_path, monkeypatch):
        result, waited = self._apply(
            kafka_connect_mock, tmp_path, monkeypatch, timeout=15, stale=4, then=_RUNNING
        )
        assert result.state == RunState.SUCCEEDED and len(kafka_connect_mock.restarts) == 1
        assert 10 <= waited < 15

    def test_a_timeout_smaller_than_the_wait(self, kafka_connect_mock, tmp_path, monkeypatch):
        result, waited = self._apply(
            kafka_connect_mock, tmp_path, monkeypatch, timeout=2, stale=1, then=_RUNNING
        )
        assert result.state == RunState.SUCCEEDED and waited <= 3

    def test_a_task_still_starting_is_not_healed(self, kafka_connect_mock, tmp_path, monkeypatch):
        starting = {"id": 0, "state": "UNASSIGNED"}
        result, _ = self._apply(
            kafka_connect_mock, tmp_path, monkeypatch, timeout=15, stale=0, then=starting
        )
        assert result.state == RunState.FAILED
        assert "is not running (state RUNNING)" in result.error


class TestTheReason:
    @pytest.mark.parametrize(
        "trace, reason",
        [
            pytest.param(SLOTS_TAKEN, SLOTS_REASON, id="postgres-with-hint"),
            pytest.param(NO_TABLE, "the table is gone", id="no-cause"),
            pytest.param(
                "java.lang.NullPointerException\n\tat X.y(X.java:1)",
                "java.lang.NullPointerException",
                id="a-class-name-alone",
            ),
            pytest.param(
                "a.b.ConnectException: a.b.RetryException: the sink stopped\n"
                "\tat X.y(X.java:1)\n"
                "\tSuppressed: a.b.CloseException: close\n"
                "\t\tat X.y(X.java:2)\n"
                "\tCaused by: a.b.IOException: not the cause\n"
                "Caused by: a.b.SQLException: relation is missing\n"
                "\t... 3 more\n",
                "the sink stopped (relation is missing)",
                id="suppressed",
            ),
            pytest.param(
                "a.b.ConnectException: gone\n\tat X\nCaused by: a.b.IOException: gone\n\tat Y",
                "gone",
                id="top-is-the-cause",
            ),
            pytest.param(
                "io.debezium.DebeziumException: The connector is trying to read change stream "
                "starting at PostgresOffsetContext [sourceInfoSchema=Schema{Source:STRUCT}, "
                "sourceInfo=source_info[server='shop'db='shop', lsn=LSN{0/1C}, txId=7]], but this "
                "is no longer available on the server. Reconfigure the connector to use a snapshot "
                "when needed.\n\tat X",
                "The connector is trying to read change stream starting at PostgresOffsetContext "
                "[...], but this is no longer available on the server. Reconfigure the connector "
                "to use a snapshot when needed",
                id="a-position-printed-whole",
            ),
            pytest.param(
                "a.b.SQLException: no free slot [SQLState: 53400] [open",
                "no free slot [SQLState: 53400] [open",
                id="short-and-open-brackets-stay",
            ),
            pytest.param(
                "top\n\tat X\nCaused by: first\n\tat Y\nCaused by: last\n\tat Z",
                "top (last)",
                id="the-last-cause",
            ),
            pytest.param(
                "x" * 400 + "\nCaused by: " + "y" * 400,
                f"{'x' * 300} ({'y' * 300})",
                id="each-part-cut",
            ),
        ],
    )
    def test_one_line(self, trace, reason):
        assert kc._reason(trace) == reason

    @pytest.mark.parametrize("engine", ENGINES)
    def test_a_cause_far_down_the_trace(self, engine, kafka_connect_mock, tmp_path):
        frames = "".join(f"\tat org.example.Frame.run(Frame.java:{n})\n" for n in range(130))
        trace = f"a.b.ConnectException: stopped\n{frames}Caused by: a.b.IOException: disk full\n"
        assert len(trace) > 5000
        _broken(kafka_connect_mock, until_restarted=False, trace=trace)
        result = _run(_contract(_engine_build(engine)), tmp_path)
        assert "FAILED: stopped (disk full)." in result.error
        (kept,) = result.facets["failed_task_traces"]
        assert kept.startswith(trace[:1000]) and "disk full" in kept and len(kept) <= 1501


SINK_SECRETS = {
    "iceberg.catalog.credential": "catalog-only-secret",  # pragma: allowlist secret
    "snowflake.private.key": "key-only-secret",  # pragma: allowlist secret
    "iceberg.catalog.s3.secret-access-key": "store-only-secret",  # pragma: allowlist secret
    "connection.url": "jdbc:postgresql://u:address-only-secret@db/x",  # pragma: allowlist secret
    "jdbc.url": "jdbc:mysql://db/x?user=u&password=query-only-secret",  # pragma: allowlist secret
}
HIDDEN = [
    PASSWORD,
    "catalog-only-secret",
    "key-only-secret",
    "store-only-secret",
    "address-only-secret",
    "query-only-secret",
]


class TestNoPasswordInAReason:
    """A trace quotes a setting on its own: nothing around it says it is a password."""

    @staticmethod
    def _quoting(secrets: List[str]) -> str:
        said = " ".join(f"<{secret}>" for secret in secrets)
        return f"a.b.ConnectException: refused {said}\n\tat X\nCaused by: a.b.E: also {said}\n"

    @staticmethod
    def _build(engine: str) -> Dict[str, Any]:
        if engine == "kafka-connect":
            return _engine_build(engine, sink_connector_config=dict(SINK_SECRETS))
        return _engine_build(engine, extra_config=dict(SINK_SECRETS))

    @pytest.mark.parametrize("healed", [False, True], ids=["failed", "healed"])
    @pytest.mark.parametrize("engine", ENGINES)
    def test_error_facets_output_and_log(
        self, engine, healed, kafka_connect_mock, tmp_path, caplog, capsys
    ):
        _broken(kafka_connect_mock, until_restarted=healed, trace=self._quoting(HIDDEN))
        with caplog.at_level(logging.DEBUG):
            result = _run(_contract(self._build(engine)), tmp_path)
        assert result.state == (RunState.SUCCEEDED if healed else RunState.FAILED)
        out = capsys.readouterr()
        said = json.dumps(result.facets) + str(result.error) + caplog.text + out.out + out.err
        assert "refused <" in said
        for secret in HIDDEN:
            assert secret not in said, secret

    def test_the_host_of_an_address_stays(self):
        secrets = kc._connector_secrets([SINK_SECRETS])
        assert "address-only-secret" in secrets and "query-only-secret" in secrets
        assert not [s for s in secrets if "://" in s]

    def test_a_password_that_looks_like_an_address_is_one(self):
        config = {
            "database.password": "ab://cd-only-secret",  # pragma: allowlist secret
            "iceberg.catalog.uri": "http://rest:8181/catalog",
        }
        assert kc._connector_secrets([config]) == ["ab://cd-only-secret"]

    def test_a_reference_is_no_secret(self):
        config = {
            "iceberg.catalog.credential": "env:LK_CREDENTIAL",
            "database.password": "${file:/x:pw}",  # pragma: allowlist secret
            "iceberg.catalog.rest.auth.type": "oauth2",
        }
        assert kc._connector_secrets([config]) == []


class TestNoPasswordFromTheSettingsAContractWrites:
    """The two free maps: ``debezium.extra_config``, or for ``kafka-connect`` the connection of a
    source that is passed through as written, and the sink's config. Read where a person and the
    run record get it: the whole command."""

    SECRETS = ("ssl-only-secret", "jaas-only-secret")  # pragma: allowlist secret
    SETTINGS = {
        "database.sslpassword": "ssl-only-secret",  # pragma: allowlist secret
        "sasl.jaas.config": "org.apache.kafka.common.security.plain.PlainLoginModule required "
        'username="reader" password="jaas-only-secret";',  # pragma: allowlist secret
    }

    def _trace(self) -> str:
        said = f"{self.SETTINGS['database.sslpassword']} and {self.SETTINGS['sasl.jaas.config']}"
        return f"a.b.ConnectException: refused {said}\n\tat X\nCaused by: a.b.E: also {said}\n"

    def _build(self, where: str) -> Dict[str, Any]:
        if where == "debezium-extra-config":
            return _engine_build("debezium", extra_config=dict(self.SETTINGS))
        if where == "kafka-connect-source":
            build = _engine_build("kafka-connect", connector_class="org.example.HttpSource")
            source = build["properties"]["source"]
            source["kind"] = "http"  # passed through as written
            source["connection"].update(self.SETTINGS)
            return build
        return _engine_build("kafka-connect", sink_connector_config=dict(self.SETTINGS))

    @pytest.mark.parametrize("healed", [False, True], ids=["failed", "healed"])
    @pytest.mark.parametrize(
        "where", ["debezium-extra-config", "kafka-connect-source", "kafka-connect-sink"]
    )
    def test_console_run_record_and_log(
        self, where, healed, kafka_connect_mock, tmp_path, caplog, capsys
    ):
        only = None
        if where == "kafka-connect-sink":
            only = f"{_name('kafka-connect')}-sink"
        _broken(kafka_connect_mock, until_restarted=healed, only=only, trace=self._trace())
        build = self._build(where)
        contract = _contract(build)
        execute = (
            dbz.execute_debezium_build
            if build["engine"] == "debezium"
            else kc.execute_kafka_connect_build
        )
        with caplog.at_level(logging.DEBUG):
            code = execute(build, contract, tmp_path)
        assert code == (0 if healed else 1), caplog.text
        out = capsys.readouterr()
        records = "".join(path.read_text("utf-8") for path in (tmp_path / ".fluid").rglob("*.json"))
        assert "refused" in records and "refused" in out.out + out.err
        for secret in self.SECRETS:
            for place, text in (
                ("console", out.out + out.err),
                ("record", records),
                ("log", caplog.text),
            ):
                assert secret not in text, (secret, place)
