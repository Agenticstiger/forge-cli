# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``run_blocking`` runs a coroutine from synchronous code, loop or no loop."""

from __future__ import annotations

import asyncio

import pytest

from fluid_build.util.run_coroutine import run_blocking

pytestmark = pytest.mark.unit


async def _answer(value: int) -> int:
    await asyncio.sleep(0)
    return value


async def _broken() -> None:
    raise LookupError("no such shelf")


def test_where_no_event_loop_was_set():
    asyncio.set_event_loop(None)  # as on Python 3.14, where ``get_event_loop`` then raises
    assert run_blocking(_answer(3)) == 3


def test_inside_a_running_loop():
    async def caller() -> int:
        return run_blocking(_answer(4))

    assert asyncio.run(caller()) == 4


@pytest.mark.parametrize("inside", [False, True], ids=["no-loop", "running-loop"])
def test_the_error_of_the_coroutine_is_raised(inside):
    async def caller() -> None:
        run_blocking(_broken())

    with pytest.raises(LookupError, match="no such shelf"):
        if inside:
            asyncio.run(caller())
        else:
            run_blocking(_broken())
