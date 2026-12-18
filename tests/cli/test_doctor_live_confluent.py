# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid doctor --contract ... --live`` checks the Confluent Cloud API key, read-only.

It lists one environment (``GET /org/v2/environments``), the read the Confluent provider's
organization data source makes, with the key ``fluid apply`` hands ``tofu``
(``CONFLUENT_CLOUD_API_KEY`` and ``CONFLUENT_CLOUD_API_SECRET``), over HTTPS with the
operator's proxy settings, capped at the live check timeout. It says ok, failed or skipped
without naming the key, the organization or the API's message. A contract whose Confluent
resources are only Schema Registry subjects, or none, makes no Cloud API call, so its check
is skipped.

Most tests keep the check's real client and swap only its transport
(``httpx.MockTransport``); one runs the CLI against a local stub server, and two opt-in tests
(``FLUID_IAC_LIVE_CONFLUENT=1``) ask the real API.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List

import httpx
import pytest

from fluid_build.cli import _preflight as pf
from tests._infrastructure import doctor_live

pytestmark = [pytest.mark.unit]

CONTRACT = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "preflight"
    / "confluent_tableflow.fluid.yaml"
)
# Built at runtime so no credential-shaped literal is committed.
KEY = "".join(["LIBRARY", "CARD", "0042"])
SECRET = "".join(["shelf", "-", "mark", "-", "dewey", "-", "decimal"])
ORG = "1111aaaa-11aa-11aa-11aa-111111aaaaaa"
ENVIRONMENTS = {
    "api_version": "org/v2",
    "kind": "EnvironmentList",
    "metadata": {"first": "https://api.confluent.cloud/org/v2/environments", "next": ""},
    "data": [
        {
            "api_version": "org/v2",
            "kind": "Environment",
            "id": "env-a1b2c3",
            "display_name": "library",
            "metadata": {
                "resource_name": f"crn://confluent.cloud/organization={ORG}/environment=env-a1b2c3"
            },
        }
    ],
}
SUBJECTS = {
    "id": "demo.loan_events",
    "name": "Loan events",
    "exposes": [
        {
            "exposeId": "events",
            "kind": "stream",
            "binding": {
                "platform": "confluent",
                "format": "kafka_topic",
                "location": {"topic": "loans.v1"},
                "serialization": {"value": "json"},
                "properties": {
                    "registry": {"kind": "confluent", "url": "https://registry.library.example"}
                },
            },
            "contract": {"schema": [{"name": "loan_id", "type": "string", "required": True}]},
        }
    ],
}
NO_RESOURCE = {
    "id": "demo.loan_topic",
    "exposes": [
        {
            "exposeId": "events",
            "kind": "stream",
            "binding": {
                "platform": "confluent",
                "format": "kafka_topic",
                "location": {"topic": "loans.v1"},
            },
        }
    ],
}
AUTHORIZATION = "Basic " + base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()
_ENV_FAMILIES = (
    "CONFLUENT_",
    "TABLEFLOW_",
    "SCHEMA_REGISTRY_",
    "FLUID_CREDENTIAL",
    "FLUID_STATE_BACKEND",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)


@pytest.fixture
def clean_env(monkeypatch, tmp_path) -> Path:
    """No Confluent setting and no proxy from this machine."""
    for name in list(os.environ):
        if name.upper().startswith(_ENV_FAMILIES):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def api(monkeypatch, clean_env) -> Dict[str, Any]:
    """The Confluent Cloud API replaced by a stand-in transport behind the check's real client.

    Nothing leaves this machine; every request is recorded, and ``respond`` decides the
    answer."""
    seen: Dict[str, Any] = {
        "requests": [],
        "respond": lambda request: httpx.Response(200, json=ENVIRONMENTS),
    }

    def handle(request: httpx.Request) -> httpx.Response:
        seen["requests"].append(request)
        return seen["respond"](request)

    class _Client(httpx.Client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handle)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _Client)
    monkeypatch.setenv("CONFLUENT_CLOUD_API_KEY", KEY)
    monkeypatch.setenv("CONFLUENT_CLOUD_API_SECRET", SECRET)
    return seen


def _confluent(contract: Any = None) -> Dict[str, str]:
    rows = pf.run_live_checks(["confluent"], {}, None, contract=contract)
    assert [row["check"] for row in rows] == ["confluent-identity"]
    return rows[0]


def test_the_identity_check_lists_one_environment(api: Dict[str, Any]) -> None:
    assert _confluent() == {
        "check": "confluent-identity",
        "status": "ok",
        "detail": "org/v2 environments answered",
    }
    [request] = api["requests"]
    assert request.method == "GET"
    assert request.url.scheme == "https"
    assert request.url.host == "api.confluent.cloud"
    assert request.url.path == "/org/v2/environments"
    assert dict(request.url.params) == {"page_size": "1"}
    assert request.headers["Authorization"] == AUTHORIZATION
    assert request.headers["Accept"] == "application/json"


def test_the_client_is_bounded_and_follows_no_redirect(api: Dict[str, Any]) -> None:
    with pf._confluent_client((KEY, SECRET)) as client:
        assert str(client.base_url).rstrip("/") == "https://api.confluent.cloud"
        assert client.timeout.connect == pf._LIVE_TIMEOUT_S
        assert client.timeout.read == pf._LIVE_TIMEOUT_S
        assert client.follow_redirects is False
        assert isinstance(client.auth, httpx.BasicAuth)


@pytest.mark.parametrize(
    "settings, proxied",
    [
        ({"HTTPS_PROXY": "http://proxy.library.example:3128"}, True),
        (
            {
                "HTTPS_PROXY": "http://proxy.library.example:3128",
                "NO_PROXY": "api.confluent.cloud",
            },
            False,
        ),
        ({}, False),
    ],
)
def test_the_api_is_reached_the_way_tofu_reaches_it(
    monkeypatch, clean_env, settings: Dict[str, str], proxied: bool
) -> None:
    """``tofu`` goes through ``HTTPS_PROXY`` unless ``NO_PROXY`` names the host; the check's
    client picks its route by the same name (it is not pinned to a resolved address)."""
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    url = httpx.URL(pf._CONFLUENT_CLOUD_API + "/org/v2/environments")
    with pf._confluent_client((KEY, SECRET)) as client:
        assert (client._transport_for_url(url) is not client._transport) is proxied


def test_a_refused_key_shows_the_status_never_the_body(api: Dict[str, Any]) -> None:
    api["respond"] = lambda request: httpx.Response(
        401,
        json={
            "status": "401",
            "error": {"code": "UNAUTHENTICATED", "message": f"API key {KEY} is not valid"},
        },
    )
    row = _confluent()
    assert row == {
        "check": "confluent-identity",
        "status": "failed",
        "detail": "ConfluentApiError 401",
    }


@pytest.mark.parametrize("status", [307, 403, 429, 500, 503])
def test_any_other_answer_fails_with_its_status_after_one_request(
    api: Dict[str, Any], status: int
) -> None:
    api["respond"] = lambda request: httpx.Response(
        status, headers={"Location": "https://elsewhere.example/", "Retry-After": "30"}
    )
    assert _confluent()["detail"] == f"ConfluentApiError {status}"
    assert len(api["requests"]) == 1


@pytest.mark.parametrize(
    "unset, kind",
    [
        (("CONFLUENT_CLOUD_API_KEY",), "confluent-cloud-api-key-unset"),
        (("CONFLUENT_CLOUD_API_SECRET",), "confluent-cloud-api-secret-unset"),
        (
            ("CONFLUENT_CLOUD_API_KEY", "CONFLUENT_CLOUD_API_SECRET"),
            "confluent-cloud-api-key-unset",
        ),
    ],
)
def test_a_missing_half_of_the_key_is_named_by_its_kind(
    monkeypatch, api: Dict[str, Any], unset: tuple, kind: str
) -> None:
    for name in unset:
        monkeypatch.delenv(name)
    assert _confluent() == {
        "check": "confluent-identity",
        "status": "failed",
        "detail": f"ConfluentCheckFailed {kind}",
    }
    assert api["requests"] == []


@pytest.mark.parametrize(
    "body",
    [
        b"<html><body>Sign in to the library network</body></html>",
        b"",
        b"[]",
        b'{"data": {}}',
        b'{"kind": "EnvironmentList"}',
    ],
)
def test_an_answer_that_is_no_environment_list_fails(api: Dict[str, Any], body: bytes) -> None:
    api["respond"] = lambda request: httpx.Response(200, content=body)
    assert _confluent()["detail"] == "ConfluentCheckFailed confluent-api-unexpected-answer"


def test_an_oversized_answer_is_not_read_whole(monkeypatch, api: Dict[str, Any]) -> None:
    monkeypatch.setattr(pf, "_CONFLUENT_MAX_ANSWER", 64)
    api["respond"] = lambda request: httpx.Response(
        200, content=json.dumps({"data": [{"id": "env-" + "x" * 200}]}).encode()
    )
    assert _confluent()["detail"] == "ConfluentCheckFailed confluent-api-answer-too-large"


def test_a_timeout_is_named_by_its_class(api: Dict[str, Any]) -> None:
    def time_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out connecting to api.confluent.cloud", request=request)

    api["respond"] = time_out
    assert _confluent()["detail"] == "ConnectTimeout"


def test_an_unresolvable_api_host_is_named_by_its_kind(monkeypatch, clean_env) -> None:
    """The real client and transport, with name resolution failing as on a runner with no
    DNS: nothing leaves this machine."""

    def no_answer(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror(8, "nodename nor servname provided, or not known")

    monkeypatch.setattr(socket, "getaddrinfo", no_answer)
    monkeypatch.setenv("CONFLUENT_CLOUD_API_KEY", KEY)
    monkeypatch.setenv("CONFLUENT_CLOUD_API_SECRET", SECRET)
    assert _confluent()["detail"] == "ConfluentCheckFailed confluent-api-unresolved"


def test_a_refused_connection_is_named_by_its_class(api: Dict[str, Any]) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 61] Connection refused", request=request)

    api["respond"] = refuse
    assert _confluent()["detail"] == "ConnectError"


def test_registry_subjects_alone_need_no_cloud_key(monkeypatch, api: Dict[str, Any]) -> None:
    monkeypatch.delenv("CONFLUENT_CLOUD_API_KEY")
    row = _confluent(SUBJECTS)
    assert row["status"] == "skipped"
    assert "Schema Registry" in row["detail"]
    assert api["requests"] == []


def test_a_contract_with_no_confluent_resource_is_skipped(monkeypatch, api: Dict[str, Any]) -> None:
    monkeypatch.delenv("CONFLUENT_CLOUD_API_KEY")
    row = _confluent(NO_RESOURCE)
    assert row == {
        "check": "confluent-identity",
        "status": "skipped",
        "detail": "apply creates no Confluent resource for this contract",
    }
    assert api["requests"] == []


def test_a_tableflow_table_needs_the_cloud_key(monkeypatch, api: Dict[str, Any]) -> None:
    import yaml

    contract = yaml.safe_load(CONTRACT.read_text())
    assert _confluent(contract)["status"] == "ok"
    monkeypatch.delenv("CONFLUENT_CLOUD_API_KEY")
    assert _confluent(contract)["detail"] == "ConfluentCheckFailed confluent-cloud-api-key-unset"


def test_a_contract_the_emitter_cannot_read_still_checks_the_key(api: Dict[str, Any]) -> None:
    assert _confluent({"id": "demo.broken", "exposes": "not a list"})["status"] == "ok"
    assert len(api["requests"]) == 1


def test_the_identity_capability_offers_the_live_check() -> None:
    assert "confluent" in pf._LIVE_IDENTITY


def _doctor_env(tmp_path: Path, **extra: str) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(_ENV_FAMILIES)}
    env.update(NO_COLOR="1", HOME=str(tmp_path), **extra)
    return env


def test_doctor_live_without_a_key_reports_the_kind(tmp_path: Path) -> None:
    env = _doctor_env(tmp_path, CONFLUENT_CLOUD_API_SECRET=SECRET)
    result = doctor_live.run(CONTRACT, tmp_path, env)
    assert SECRET not in result.stdout + result.stderr
    rows, caps = doctor_live.identity(json.loads(result.stdout), "confluent")
    assert rows == [
        {
            "check": "confluent-identity",
            "status": "failed",
            "detail": "ConfluentCheckFailed confluent-cloud-api-key-unset",
        }
    ]
    assert caps == [pf.UNSUPPORTED]


class _Stub(BaseHTTPRequestHandler):
    """The environments list, for the right Basic credential only."""

    seen: List[Dict[str, str]] = []

    def do_GET(self) -> None:  # noqa: N802 - the http.server hook's name
        type(self).seen.append({"path": self.path, "auth": self.headers.get("Authorization", "")})
        ok = self.headers.get("Authorization") == AUTHORIZATION
        body = json.dumps(ENVIRONMENTS if ok else {"status": "401"}).encode()
        self.send_response(200 if ok else 401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        return None


@pytest.fixture
def stub() -> Iterator[str]:
    _Stub.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_doctor_live_turns_the_identity_exact_when_the_api_answers(
    monkeypatch, clean_env, capsys, stub: str
) -> None:
    """The CLI end to end against a local stub server: forge's client is swapped for a plain
    one aimed at the stub (the SSRF guard refuses a loopback address), everything else runs."""
    from fluid_build.cli import main

    def plain_client(auth: Any) -> httpx.Client:
        return httpx.Client(
            base_url=stub,
            auth=auth,
            timeout=pf._LIVE_TIMEOUT_S,
            headers={"Accept": "application/json"},
            trust_env=False,
        )

    monkeypatch.setattr(pf, "_confluent_client", plain_client)
    monkeypatch.setenv("CONFLUENT_CLOUD_API_KEY", KEY)
    monkeypatch.setenv("CONFLUENT_CLOUD_API_SECRET", SECRET)
    code = main(["doctor", "--contract", str(CONTRACT), "--operation", "apply", "--live", "--json"])
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    assert ORG not in out.out
    report = json.loads(out.out)
    rows, caps = doctor_live.identity(report, "confluent")
    assert rows == [
        {"check": "confluent-identity", "status": "ok", "detail": "org/v2 environments answered"}
    ]
    assert caps == [pf.EXACT]
    assert _Stub.seen == [{"path": "/org/v2/environments?page_size=1", "auth": AUTHORIZATION}]
    assert code in (0, 1)


def _live_reason() -> str:
    if os.environ.get("FLUID_IAC_LIVE_CONFLUENT") != "1":
        return "set FLUID_IAC_LIVE_CONFLUENT=1 to ask the real Confluent Cloud API"
    return ""


@pytest.mark.integration
def test_a_made_up_key_is_refused_by_the_real_api(tmp_path: Path) -> None:
    """Opt-in: the real ``api.confluent.cloud`` refuses a key it never issued, with 401."""
    reason = _live_reason()
    if reason:
        pytest.skip(reason)
    env = _doctor_env(tmp_path, CONFLUENT_CLOUD_API_KEY=KEY, CONFLUENT_CLOUD_API_SECRET=SECRET)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        for spelling in (name, name.lower()):
            if os.environ.get(spelling):
                env[spelling] = os.environ[spelling]
    result = doctor_live.run(CONTRACT, tmp_path, env)
    assert SECRET not in result.stdout + result.stderr
    rows, caps = doctor_live.identity(json.loads(result.stdout), "confluent")
    assert rows == [
        {"check": "confluent-identity", "status": "failed", "detail": "ConfluentApiError 401"}
    ]
    assert caps == [pf.UNSUPPORTED]


@pytest.mark.integration
def test_doctor_live_on_a_real_key(tmp_path: Path) -> None:
    """Opt-in: ``FLUID_IAC_LIVE_CONFLUENT=1`` and a Cloud API key in the environment."""
    reason = _live_reason()
    if not reason and not (
        os.environ.get("CONFLUENT_CLOUD_API_KEY") and os.environ.get("CONFLUENT_CLOUD_API_SECRET")
    ):
        reason = "set CONFLUENT_CLOUD_API_KEY and CONFLUENT_CLOUD_API_SECRET"
    if reason:
        pytest.skip(reason)
    env = {**os.environ, "NO_COLOR": "1", "HOME": str(tmp_path)}
    result = doctor_live.run(CONTRACT, tmp_path, env)
    for name in ("CONFLUENT_CLOUD_API_KEY", "CONFLUENT_CLOUD_API_SECRET"):
        assert os.environ[name] not in result.stdout + result.stderr
    rows, caps = doctor_live.identity(json.loads(result.stdout), "confluent")
    assert rows == [
        {"check": "confluent-identity", "status": "ok", "detail": "org/v2 environments answered"}
    ]
    assert caps == [pf.EXACT]
