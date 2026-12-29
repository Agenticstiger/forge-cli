# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Answer the made-up host names of a test with a public address, so that no test asks a DNS server.

An inline catalog login names a server, and the MCP server looks that name up before it builds the
adapter. Every other name is looked up as always.
"""

from __future__ import annotations

import socket
from typing import Any

import pytest

PUBLIC_ADDRESS = "93.184.215.14"
_MADE_UP = (".example.com", ".example.invalid", "x.cloud.databricks.com")


def answer_made_up_names(monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.getaddrinfo

    def lookup(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if str(host).lower().endswith(_MADE_UP):
            found = (PUBLIC_ADDRESS, int(port or 0))
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", found)]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


__all__ = ["PUBLIC_ADDRESS", "answer_made_up_names"]
