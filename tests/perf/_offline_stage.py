# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Offline stage calls for the warm-cache perf tests.

``slow_call_llm`` stands in for ``fluid_build.llm.providers.call_llm``, which a
stage call goes through when streaming is off. ``no_outbound_network`` refuses a
connection to anything but the loopback interface, and fails the test that tried.
"""

from __future__ import annotations

import socket
import time
from typing import Callable

import pytest

#: Session capabilities that keep a stage call on the stubbed ``call_llm``: no
#: streaming, and no token or cost pre-flight (a tokenizer could try to fetch
#: its vocabulary).
OFFLINE_CAPABILITIES = {
    "streaming_enabled": False,
    "disable_token_preflight": True,
    "disable_cost_preflight": True,
}

_LOOPBACK = ("127.0.0.1", "::1", "localhost")


def slow_call_llm(reply: str, sleep_seconds: float) -> Callable[..., str]:
    """A ``call_llm`` stand-in that sleeps ``sleep_seconds``, then returns ``reply``."""

    def _call_llm(*_args: object, **_kwargs: object) -> str:
        time.sleep(sleep_seconds)
        return reply

    return _call_llm


@pytest.fixture
def no_outbound_network(monkeypatch):
    """Fail the test if it opens a connection to anything but loopback."""
    real_connect = socket.socket.connect
    refused: list[str] = []

    def guarded(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if self.family != socket.AF_UNIX and host not in _LOOPBACK:
            refused.append(repr(address))
            raise OSError(f"outbound connection to {address!r} refused in this test")
        return real_connect(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    yield
    # Checked here because the code under test may catch the error above.
    assert not refused, f"unexpected outbound connections: {refused}"
