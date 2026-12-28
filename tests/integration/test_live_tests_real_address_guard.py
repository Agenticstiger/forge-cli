# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A live test runs with the address guard that ``fluid`` itself runs with.

``tests/conftest.py`` takes the guard of ``util/safe_http.py`` away from the unit tests, whose
made-up host names no DNS server knows. Without it no request is pinned to an IP address, and
the clients of a registry or of Kafka Connect refuse a request that was not pinned. A test
marked ``emulated_heavy`` talks to a real service, so it keeps the guard. This file carries
that marker and needs no container: the service is a stand-in on 127.0.0.1 that the tests name
as ``localhost``, the way the live jobs name theirs. It runs with the whole suite too, not only
in the weekly job.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator, List, Tuple

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV

pytestmark = [pytest.mark.integration, pytest.mark.emulated_heavy]

_ANSWERS = {
    "/subjects/readings-value/versions/latest": {
        "subject": "readings-value",
        "version": 2,
        "id": 7,
        "schema": '"string"',
    },
    "/connectors": ["readings-sink"],
}


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tuple[str, List[str]]]:
    """The stand-in's URL by name, and the ``Host`` header of each request it got."""
    hosts: List[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
            hosts.append(self.headers["Host"])
            answer = json.dumps(_ANSWERS[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args: object) -> None:
            pass

    # An entry for localhost would let a request pass that was not pinned.
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://localhost:{server.server_port}", hosts
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_a_registry_named_localhost_is_read(service: Tuple[str, List[str]]) -> None:
    from fluid_build.schema_registry.clients import ConfluentRegistry

    url, hosts = service
    with ConfluentRegistry(url) as registry:
        assert registry.get_version("readings-value").version == 2
    assert hosts == [url.removeprefix("http://")]


def test_a_kafka_connect_named_localhost_is_read(service: Tuple[str, List[str]]) -> None:
    from fluid_build.build_runners.kafka_connect.runner import KafkaConnectRestClient

    url, hosts = service
    client = KafkaConnectRestClient(url)
    try:
        assert client.list_connectors() == ["readings-sink"]
    finally:
        client.close()
    assert hosts == [url.removeprefix("http://")]
