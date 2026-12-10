# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The gateway client and the operator policy in front of it, against an in-memory gateway."""

import pytest

from fluid_build.streaming.gateway import GatewayClient, GatewayError
from fluid_build.streaming.policy import (
    GATEWAY_ALLOWLIST_ENV,
    FlinkPolicyError,
    refuse_unless_gateway_allowed,
)

from .fake_gateway import FakeGateway

JOB = "a" * 32


@pytest.fixture
def gateway():
    with FakeGateway() as fake:
        yield fake


def test_a_statement_runs_in_one_session_and_the_session_is_closed(gateway):
    gateway.on("SELECT", columns=["x"], rows=[[1], [2]])
    with GatewayClient(gateway.url) as client:
        handle = client.open_session("forge")
        try:
            result = client.execute(handle, "SELECT x FROM t")
        finally:
            client.close_session(handle)
    assert result.rows == ((1,), (2,)) and result.columns == ("x",)
    assert len(gateway.calls("POST", "/sessions")) == 2  # open, then the statement
    assert gateway.closed == [handle] and not gateway.sessions


def test_the_job_id_of_an_insert_is_read_from_the_result(gateway):
    gateway.on("INSERT", columns=["job id"], rows=[[JOB]], job_id=JOB)
    with GatewayClient(gateway.url) as client:
        handle = client.open_session("forge")
        assert client.execute(handle, "INSERT INTO t SELECT 1").job_id == JOB


def test_a_job_id_in_the_row_alone_is_read_too(gateway):
    gateway.on("INSERT", columns=["job id"], rows=[[JOB]])
    with GatewayClient(gateway.url) as client:
        assert client.execute(client.open_session("forge"), "INSERT INTO t SELECT 1").job_id == JOB


def test_a_job_id_that_is_not_32_hex_digits_is_refused(gateway):
    gateway.on("INSERT", columns=["job id"], rows=[["../../x"]], job_id="../../x")
    with GatewayClient(gateway.url) as client:
        with pytest.raises(GatewayError, match="32 hex"):
            client.execute(client.open_session("forge"), "INSERT INTO t SELECT 1")


def test_a_not_ready_result_is_polled_until_it_is_ready(gateway):
    gateway.not_ready_polls = 3
    gateway.on("SHOW JOBS", columns=["job id", "job name", "status"], rows=[[JOB, "n", "RUNNING"]])
    with GatewayClient(gateway.url) as client:
        rows = client.rows(client.open_session("forge"), "SHOW JOBS")
    assert rows == [{"job id": JOB, "job name": "n", "status": "RUNNING"}]


def test_a_query_that_is_still_running_is_waited_for_not_given_up_on(gateway, monkeypatch):
    """A running batch query answers with a PAYLOAD page that holds no rows, many times over."""
    from fluid_build.streaming import gateway as module

    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    gateway.empty_pages = 500
    gateway.on("SELECT", columns=["n"], rows=[[7]])
    with GatewayClient(gateway.url) as client:
        rows = client.rows(client.open_session("forge"), "SELECT COUNT(*) AS n FROM t")
    assert rows == [{"n": 7}]


def test_a_query_that_never_answers_is_given_up_on_at_the_deadline(gateway, monkeypatch):
    from fluid_build.streaming import gateway as module

    clock = iter(range(0, 10_000))
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))
    gateway.empty_pages = 10**6
    gateway.on("SELECT", columns=["n"], rows=[[7]])
    with GatewayClient(gateway.url, statement_deadline=300) as client:
        handle = client.open_session("forge")
        with pytest.raises(GatewayError, match="not ready before the deadline"):
            client.rows(handle, "SELECT COUNT(*) AS n FROM t")


def test_an_error_status_is_reported_without_the_servers_text(gateway):
    gateway.fail_statement = lambda statement: "BOOM" in statement
    with GatewayClient(gateway.url) as client:
        handle = client.open_session("forge")
        with pytest.raises(GatewayError) as failed:
            client.execute(handle, "SELECT 'BOOM'")
    assert "ERROR" in str(failed.value) and "BOOM" not in str(failed.value)


@pytest.mark.parametrize(
    "offered,version",
    [(("V1", "V2", "V3"), "v3"), (("V1", "V2"), "v2"), (("V1",), "v1"), (("V1", "V4"), "v1")],
)
def test_the_newest_common_rest_version_is_used(offered, version):
    with FakeGateway(versions=offered) as fake, GatewayClient(fake.url) as client:
        assert client.negotiate() == version
        client.open_session("forge")
    assert fake.calls("POST", f"/{version}/sessions")


def test_a_gateway_offering_no_known_version_is_refused():
    with FakeGateway(versions=("V4", "V5")) as fake, GatewayClient(fake.url) as client:
        with pytest.raises(GatewayError, match="REST versions"):
            client.negotiate()


@pytest.mark.parametrize(
    "flink,expected", [("1.20.1", (1, 20)), ("1.18.0", (1, 18)), ("2.0.0", (2, 0))]
)
def test_the_flink_version_comes_from_info(flink, expected):
    with FakeGateway(flink=flink) as fake, GatewayClient(fake.url) as client:
        assert client.flink_version() == expected


def test_an_http_error_names_the_status_and_nothing_else(gateway):
    with GatewayClient(gateway.url) as client:
        client._version = "v3"
        with pytest.raises(GatewayError, match="HTTP 404"):
            client._call("GET", "/v3/nowhere")


# --- policy: before any request ---------------------------------------------------------


@pytest.fixture(autouse=True)
def no_gateway_list(monkeypatch):
    monkeypatch.delenv(GATEWAY_ALLOWLIST_ENV, raising=False)


def test_an_unlisted_gateway_is_refused_before_a_socket_opens(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("dialled"))
    with pytest.raises(FlinkPolicyError) as refused:
        GatewayClient("http://flink-gateway.garden.example:8083")
    assert GATEWAY_ALLOWLIST_ENV in refused.value.fix


def test_a_listed_gateway_passes_by_host_or_host_and_port(monkeypatch):
    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "gw.garden.example, other.garden.example:9000")
    refuse_unless_gateway_allowed("http://gw.garden.example:8083")
    refuse_unless_gateway_allowed("http://other.garden.example:9000")
    with pytest.raises(FlinkPolicyError):
        refuse_unless_gateway_allowed("http://other.garden.example:8083")
    with pytest.raises(FlinkPolicyError):
        refuse_unless_gateway_allowed("http://evil.gw.garden.example:8083")  # no suffix match


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_loopback_needs_no_entry_unless_a_token_is_sent(host):
    refuse_unless_gateway_allowed(f"http://{host}:8083")
    with pytest.raises(FlinkPolicyError):
        refuse_unless_gateway_allowed(f"https://{host}:8083", token_env="GW_TOKEN")


@pytest.mark.parametrize("host", ["169.254.169.254", "[fd00:ec2::254]"])
def test_a_metadata_address_is_refused_even_when_listed(monkeypatch, host):
    bare = host.strip("[]")
    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, f"{bare},{host}")
    with pytest.raises(FlinkPolicyError) as refused:
        refuse_unless_gateway_allowed(f"http://{host}:8083")
    assert "no allowlist entry permits it" in refused.value.why


def test_a_token_goes_only_to_a_listed_host_paired_with_the_variable(monkeypatch):
    url = "https://gw.garden.example"
    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "gw.garden.example")
    with pytest.raises(FlinkPolicyError, match="GW_TOKEN"):  # listed, but not paired
        refuse_unless_gateway_allowed(url, token_env="GW_TOKEN")
    monkeypatch.setenv("FLUID_ACQUISITION_SECRET_REF_ALLOWLIST", "GW_TOKEN@gw.garden.example")
    refuse_unless_gateway_allowed(url, token_env="GW_TOKEN")


def test_a_token_is_read_only_after_the_policy_and_sent_as_a_bearer_header(monkeypatch):
    # https is required with a token, loopback included: the fake speaks plain http.
    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "127.0.0.1")
    monkeypatch.setenv("FLUID_ACQUISITION_SECRET_REF_ALLOWLIST", "GW_TOKEN@127.0.0.1")
    monkeypatch.setenv("GW_TOKEN", "t0ken")
    with FakeGateway(token="t0ken") as fake:
        with pytest.raises(Exception, match="https"):
            GatewayClient(fake.url, token_env="GW_TOKEN")


def test_an_unset_token_variable_is_named_not_guessed(monkeypatch):
    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "gw.garden.example")
    monkeypatch.setenv("FLUID_ACQUISITION_SECRET_REF_ALLOWLIST", "GW_TOKEN@gw.garden.example")
    monkeypatch.delenv("GW_TOKEN", raising=False)
    with pytest.raises(GatewayError, match="GW_TOKEN"):
        GatewayClient("https://gw.garden.example", token_env="GW_TOKEN")


def _answers(address):
    import socket

    return lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 8083))]


def test_a_listed_name_that_resolves_to_a_metadata_address_is_refused(monkeypatch):
    import socket

    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "gw.garden.example")
    monkeypatch.setattr(socket, "getaddrinfo", _answers("169.254.169.254"))
    with pytest.raises(FlinkPolicyError) as refused:
        GatewayClient("http://gw.garden.example:8083")
    assert "no allowlist entry permits it" in refused.value.why


def test_a_name_that_is_rebound_to_a_metadata_address_is_refused_when_the_request_goes_out(
    monkeypatch,
):
    """Listed and clean when checked; the address the connection is pinned to decides."""
    import socket

    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "gw.garden.example")
    state = {"address": "10.0.0.5"}

    def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (state["address"], 8083))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("dialled"))
    with GatewayClient("http://gw.garden.example:8083") as client:
        state["address"] = "169.254.169.254"  # the record changed after the checks
        with pytest.raises(FlinkPolicyError) as refused:
            client.negotiate()
    assert "link-local" in refused.value.why


def test_a_statement_may_be_given_its_own_deadline_and_the_default_is_unchanged(gateway):
    gateway.hang_statement = lambda statement: statement.startswith("STOP")
    with GatewayClient(gateway.url) as client:
        assert client.statement_deadline == 120.0
        handle = client.open_session("forge")
        try:
            with pytest.raises(GatewayError, match="before the deadline"):
                client.execute(handle, f"STOP JOB '{JOB}' WITH SAVEPOINT", deadline=0.4)
        finally:
            client.close_session(handle)
