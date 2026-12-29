# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A federated digest is fetched from the address that was checked.

The names are looked up in a table of this file, one answer per lookup, and every connection goes
to a server on this machine, whichever address was asked for. ``net.reached`` holds the address
each connection asked for.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import httpx
import pytest

from fluid_build.forge import federation
from fluid_build.forge.federation import FederatedWorkspace, _fetch_digest_via_http

PUBLIC = "93.184.216.34"
HERE = "127.0.0.1"
INSIDE = "10.0.0.7"
DIGEST = "sha256:" + "a" * 64
ALLOWLIST = "FLUID_FEDERATION_HOST_ALLOWLIST"


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    found = SimpleNamespace(answers={}, reached=[], redirects={}, asked=[], got=[], cookies=[])
    found.several, found.silent = {}, set()

    class Answer(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
            host = self.headers["Host"].partition(":")[0]
            found.asked.append(host)
            found.got.append(self.path)
            found.cookies.append(self.headers.get("Cookie"))
            target = found.redirects.get(host)
            self.send_response(302 if target else 200)
            if target:
                self.send_header("Location", target)
                self.send_header("Set-Cookie", "session=x; Path=/")
            self.end_headers()
            self.wfile.write(b"" if target else DIGEST.encode())

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer((HERE, 0), Answer)
    found.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    connect = socket.create_connection

    def look_up(name: Any, *args: Any, **kwargs: Any) -> List[Any]:
        if name in found.several:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in found.several[name]
            ]
        try:
            address = str(ipaddress.ip_address(name))
        except ValueError:
            if name not in found.answers:
                raise socket.gaierror(8, "no such name") from None
            answers = found.answers[name]
            address = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    def create_connection(to: Any, *args: Any, **kwargs: Any) -> socket.socket:
        found.reached.append(look_up(to[0])[0][4][0])
        if found.reached[-1] in found.silent:
            raise ConnectionRefusedError(61, "nobody answers")
        monkeypatch.setattr(socket, "getaddrinfo", real_look_up)
        try:
            return connect((HERE, found.port), *args, **kwargs)
        finally:
            monkeypatch.setattr(socket, "getaddrinfo", look_up)

    real_look_up = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", look_up)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", ALLOWLIST):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    yield found
    server.shutdown()
    server.server_close()


def _fetch(net: SimpleNamespace, host: str, **answers: List[str]) -> Optional[str]:
    net.answers.update({f"{name}.test": list(given) for name, given in answers.items()})
    row: Dict[str, Any] = {"id": "beds", "kind": "http_registry"}
    ws = FederatedWorkspace.from_dict({**row, "endpoint": f"http://{host}.test:{net.port}/api"})
    return _fetch_digest_via_http(ws, "garden.beds", "1")


def test_a_public_host_is_fetched_from_the_address_that_was_checked(net) -> None:
    assert _fetch(net, "garden", garden=[PUBLIC, PUBLIC, HERE]) == DIGEST
    assert net.reached == [PUBLIC]
    assert net.asked == ["garden.test"], "the server is still asked by its name"


@pytest.mark.parametrize("then", [HERE, INSIDE, "169.254.169.254"])
def test_a_name_that_changes_after_the_check_is_not_fetched(net, caplog, then: str) -> None:
    """The name was looked up for the check, and once more for the connection."""
    assert _fetch(net, "garden", garden=[PUBLIC, then]) is None
    assert net.reached == []
    assert "federation_http_fetch_ssrf_blocked: workspace=beds" in caplog.text


def test_a_redirect_to_a_name_that_changes_is_not_followed(net) -> None:
    net.redirects["garden.test"] = f"http://shed.test:{net.port}/x"
    assert _fetch(net, "garden", garden=[PUBLIC], shed=[PUBLIC, HERE]) is None
    assert net.reached == [PUBLIC] and net.asked == ["garden.test"]


def test_a_listed_host_is_reached_at_a_private_address(net, monkeypatch) -> None:
    monkeypatch.setenv(ALLOWLIST, "garden.test")
    assert _fetch(net, "garden", garden=[INSIDE]) == DIGEST
    assert net.reached == [INSIDE]


def test_the_list_is_for_the_hosts_it_names(net, monkeypatch) -> None:
    monkeypatch.setenv(ALLOWLIST, "garden.test")
    assert _fetch(net, "shed", shed=[INSIDE]) is None
    assert _fetch(net, "shed", shed=[PUBLIC, INSIDE]) is None
    assert net.reached == []


def test_a_listed_host_opens_no_other_one_along_a_redirect(net, monkeypatch) -> None:
    monkeypatch.setenv(ALLOWLIST, "garden.test")
    net.redirects["garden.test"] = f"http://shed.test:{net.port}/x"
    assert _fetch(net, "garden", garden=[INSIDE], shed=[PUBLIC, INSIDE]) is None
    assert net.reached == [INSIDE]


def test_an_unlisted_host_may_lead_to_a_listed_one(net, monkeypatch) -> None:
    monkeypatch.setenv(ALLOWLIST, "shed.test")
    net.redirects["garden.test"] = f"http://shed.test:{net.port}/x"
    assert _fetch(net, "garden", garden=[PUBLIC], shed=[INSIDE]) == DIGEST
    assert net.reached == [PUBLIC, INSIDE]


def test_no_cookie_goes_from_one_hop_to_the_next(net) -> None:
    net.redirects["garden.test"] = f"http://shed.garden.test:{net.port}/x"
    net.answers["shed.garden.test"] = [PUBLIC]
    assert _fetch(net, "garden", garden=[PUBLIC]) == DIGEST
    assert net.cookies == [None, None]


def test_a_proxy_may_know_a_listed_name_that_this_machine_does_not(net, monkeypatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", f"http://{HERE}:{net.port}")
    assert _fetch(net, "garden") is None, "not listed: nobody can check its address"
    assert net.got == []
    monkeypatch.setenv(ALLOWLIST, "garden.test")
    assert _fetch(net, "garden") == DIGEST
    assert net.got == [f"http://garden.test:{net.port}/api/garden.beds/1/digest"]


def test_a_proxy_is_asked_for_the_checked_address_with_the_name_beside_it(net, monkeypatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", f"http://{HERE}:{net.port}")
    assert _fetch(net, "garden", garden=[PUBLIC]) == DIGEST
    assert net.got == [f"http://{PUBLIC}:{net.port}/api/garden.beds/1/digest"]
    assert net.asked == ["garden.test"]


def test_of_several_addresses_only_the_first_ipv4_one_is_tried(net, tmp_path: Path) -> None:
    """The upstream is reported unreachable when that one does not answer."""
    net.several["garden.test"] = ["2606:4700::1", PUBLIC, "93.184.216.35"]
    assert _fetch(net, "garden") == DIGEST
    assert net.reached == [PUBLIC]
    net.silent.add(PUBLIC)
    row = {"id": "beds", "kind": "http_registry", "endpoint": f"http://garden.test:{net.port}/api"}
    manifest = federation.FederationManifest([FederatedWorkspace.from_dict(row)])
    consumed = {"productId": "garden.beds", "upstreamWorkspace": "beds", "upstreamDigest": DIGEST}
    (finding,) = federation.validate_federated_consumes(
        {"consumes": [consumed]}, workspace_root=tmp_path, manifest=manifest
    )
    assert finding.kind == "unreachable" and net.reached == [PUBLIC, PUBLIC]


@pytest.mark.parametrize("listed", ["", "garden.test"])
def test_every_client_checks_certificates_and_gives_up(monkeypatch, listed: str) -> None:
    monkeypatch.setenv(ALLOWLIST, listed)
    made: List[Dict[str, Any]] = []
    real = httpx.Client

    def client(**settings: Any) -> httpx.Client:
        made.append(settings)
        return real(**settings)

    monkeypatch.setattr(httpx, "Client", client)
    federation._client_for_hop("https://garden.test/api").close()
    (settings,) = made
    assert settings["verify"] is True and settings["follow_redirects"] is False
    assert settings["timeout"] == federation._FEDERATION_HTTP_TIMEOUT
