# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Databricks stand-in's own server: it must take a burst of connections at once."""

from __future__ import annotations

import socket

from ._fake_databricks import FakeDatabricks


def test_the_listen_backlog_takes_a_parallel_refresh():
    # tofu refreshes about ten resources at once. The stdlib backlog of 5 overflows, and
    # macOS resets the connections past it, which the provider reports as a broken pipe.
    fake = FakeDatabricks().start()
    try:
        assert fake._server is not None
        assert fake._server.request_queue_size >= 128
    finally:
        fake.stop()


def test_a_burst_waits_in_the_backlog_while_the_accept_loop_is_busy():
    fake = FakeDatabricks().start()
    clients, refused = [], []
    try:
        assert fake._server is not None
        # Stop accepting but keep listening: every connection now waits in the backlog.
        fake._server.shutdown()
        host, port = fake._server.server_address[:2]
        for _ in range(32):
            try:
                client = socket.create_connection((host, port), timeout=2)
                clients.append(client)
                client.sendall(b"GET /api/2.0/preview/scim/v2/Me HTTP/1.1\r\nHost: x\r\n\r\n")
            except OSError as exc:  # the burst outran the backlog
                refused.append(type(exc).__name__)
    finally:
        for client in clients:
            client.close()
        fake.stop()
    assert refused == []
