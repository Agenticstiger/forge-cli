# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Run a coroutine from synchronous code."""

from __future__ import annotations

import asyncio
import concurrent.futures
from typing import Any, Coroutine, TypeVar

T = TypeVar("T")


def run_blocking(coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` to its end and return its result, also where an event loop is running.

    ``asyncio.run`` refuses to start inside a running loop, so the coroutine then gets a loop of
    its own in another thread. The running loop is asked for with ``get_running_loop``:
    ``get_event_loop`` raises on Python 3.14 where no loop was set.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()
