# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Databricks stand-in's own server: it must take a burst of connections at once."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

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


# -- Alert names: one live alert of a name per folder, as a workspace keeps them ---------------
def _call(fake: FakeDatabricks, method: str, path: str, body=None):
    request = urllib.request.Request(
        fake.endpoint + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def _alert(name: str, parent=None) -> dict:
    body = {
        "display_name": name,
        "query_text": "SELECT 1 AS unhealthy",
        "warehouse_id": "warehouse",
        "evaluation": {"source": {"name": "unhealthy"}, "comparison_operator": "GREATER_THAN"},
        "schedule": {"quartz_cron_schedule": "0 0 * * * ?", "timezone_id": "UTC"},
    }
    return {**body, "parent_path": parent} if parent else body


def test_a_second_live_alert_of_one_name_in_one_folder_is_refused_with_409():
    fake = FakeDatabricks().start()
    try:
        assert _call(fake, "POST", "/api/2.0/alerts", _alert("fluid main.sales.orders"))[0] == 200
        status, error = _call(fake, "POST", "/api/2.0/alerts", _alert("fluid main.sales.orders"))
        assert status == 409 and error["error_code"] == "RESOURCE_ALREADY_EXISTS"
        assert error["message"].startswith(
            "A node of same type ALERT_V2 with name 'fluid main.sales.orders.dbalert.json' "
            "already exists under parent "
        )
        assert len(fake.alerts) == 1
        # Another folder, and another name, are free.
        assert (
            _call(fake, "POST", "/api/2.0/alerts", _alert("fluid main.sales.orders", "/x"))[0]
            == 200
        )
        assert _call(fake, "POST", "/api/2.0/alerts", _alert("fluid main.sales.other"))[0] == 200
    finally:
        fake.stop()


def test_a_rename_to_a_taken_name_is_refused_and_a_trashed_alert_frees_its_name():
    fake = FakeDatabricks().start()
    try:
        _, first = _call(fake, "POST", "/api/2.0/alerts", _alert("a"))
        _, second = _call(fake, "POST", "/api/2.0/alerts", _alert("b"))
        rename = {"display_name": "a"}
        path = f"/api/2.0/alerts/{second['id']}?update_mask=display_name"
        status, error = _call(fake, "PATCH", path, rename)
        assert status == 409 and "name 'a.dbalert.json' already exists" in error["message"]
        # Updating an alert without changing its name does not meet itself.
        same = {"display_name": "b"}
        assert _call(fake, "PATCH", path, same)[0] == 200
        fake.trash_alert(first["id"])
        assert _call(fake, "PATCH", path, rename)[0] == 200
        assert fake.alerts[second["id"]]["display_name"] == "a"
    finally:
        fake.stop()
