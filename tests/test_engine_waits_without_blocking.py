# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Engine calls run one at a time, and one that waits stops nothing that the running one needs."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Iterator, List

import pytest

from fluid_build import engine
from fluid_build.cli import publish

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def lock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A lock of its own: a test that fails must not hold the engine's for the others."""
    own = threading.Lock()
    monkeypatch.setattr(engine, "_STAGE_LOCK", own)
    yield own


def _finishes(main: Callable[[], Awaitable[Any]]) -> Any:
    """What ``main`` returns, or a failure when the loop it runs in is blocked."""
    outcome: List[Any] = []

    def run() -> None:
        try:
            outcome.append(asyncio.run(main()))  # type: ignore[arg-type]
        except BaseException as exc:  # noqa: BLE001 - shown by the test
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(15)
    assert outcome, "the event loop is blocked"
    if isinstance(outcome[0], BaseException):
        raise outcome[0]
    return outcome[0]


class _Calls:
    """Stages and publishes that say when two of them run at once.

    A publish ends only once ``go_on`` is set, which it is unless a test clears it: a check that
    needs one still running must not depend on how fast the machine is. ``begun`` waits for the
    start of one for the same reason."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.running = 0
        self.overlaps = 0
        self.order: List[str] = []
        self.go_on = threading.Event()
        self.go_on.set()
        monkeypatch.setattr(publish, "publish_contract", self._publish)

    def _begin(self, name: str) -> None:
        self.running += 1
        self.overlaps += self.running > 1
        self.order.append(name)

    async def _publish(self, **options: Any) -> Any:
        self._begin(str(options["contract_path"]))
        try:
            await asyncio.sleep(0.03)
            while not self.go_on.is_set():
                await asyncio.sleep(0.001)
            await asyncio.to_thread(str)  # as the catalog registrars do
        finally:
            self.running -= 1
        return SimpleNamespace(success=True)

    async def begun(self, name: str) -> None:
        while name not in self.order:
            await asyncio.sleep(0.001)

    def publish(self, name: str, **options: Any) -> Awaitable[Any]:
        return engine.publish(name, config=object(), **options)

    def stage(self, name: str, body: Callable[[], int] = lambda: 0, **options: Any) -> Any:
        def run(_ns: Any, _log: Any) -> int:
            self._begin(name)
            try:
                return body()
            finally:
                self.running -= 1

        module = SimpleNamespace(__name__="fluid_build.cli.test_stage", run=run)
        return engine._run_sync_stage(name, module, None, **options)


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    return _Calls(monkeypatch)


def test_publishes_at_the_same_time_all_finish(calls: _Calls, lock: Any) -> None:
    async def main() -> List[Any]:
        return list(await asyncio.gather(*(calls.publish(f"c{n}.yaml") for n in range(3))))

    assert [result.exit_code for result in _finishes(main)] == [0, 0, 0]
    assert (len(calls.order), calls.overlaps, lock.locked()) == (3, 0, False)


def test_waiting_stages_leave_a_publish_its_workers(calls: _Calls) -> None:
    async def main() -> List[Any]:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
        calls.go_on.clear()
        first = asyncio.ensure_future(calls.publish("c.yaml"))
        await calls.begun("c.yaml")
        stages = [asyncio.ensure_future(calls.stage(f"s{n}")) for n in range(4)]
        await asyncio.sleep(0.05)  # their workers wait for the lock
        assert calls.order == ["c.yaml"]
        calls.go_on.set()
        return list(await asyncio.gather(first, *stages))

    assert [result.exit_code for result in _finishes(main)] == [0] * 5
    assert calls.order[0] == "c.yaml" and calls.overlaps == 0


def test_the_loop_goes_on_while_a_publish_waits(calls: _Calls) -> None:
    async def main() -> int:
        go_on = threading.Event()
        stage = asyncio.ensure_future(calls.stage("slow", lambda: int(not go_on.wait(10))))
        await calls.begun("slow")
        waiting = asyncio.ensure_future(calls.publish("c.yaml"))
        ticks = 0
        for _ in range(10):
            await asyncio.sleep(0.005)
            ticks += 1
        assert calls.order == ["slow"]
        go_on.set()
        assert (await stage).exit_code == (await waiting).exit_code == 0
        return ticks

    assert _finishes(main) == 10
    assert calls.overlaps == 0


@pytest.mark.parametrize("which", ["running", "waiting"])
def test_a_cancelled_publish_leaves_the_lock_free(calls: _Calls, lock: Any, which: str) -> None:
    async def main() -> Any:
        calls.go_on.clear()
        first = asyncio.ensure_future(calls.publish("first.yaml"))
        await calls.begun("first.yaml")
        second = asyncio.ensure_future(calls.publish("second.yaml"))
        await asyncio.sleep(0.01)
        gone, stays = (first, second) if which == "running" else (second, first)
        gone.cancel()
        with pytest.raises(asyncio.CancelledError):
            await gone
        calls.go_on.set()
        assert (await stays).exit_code == 0
        await asyncio.sleep(0.05)
        return await calls.publish("third.yaml")

    assert _finishes(main).exit_code == 0
    assert calls.overlaps == 0 and not lock.locked()
    assert calls.order[-1] == "third.yaml"
    assert ("second.yaml" in calls.order) == (which == "running")


def test_a_publish_that_times_out_while_it_waits_never_runs(calls: _Calls, lock: Any) -> None:
    async def main() -> Any:
        go_on = threading.Event()
        stage = asyncio.ensure_future(calls.stage("slow", lambda: int(not go_on.wait(10))))
        await calls.begun("slow")
        late = await calls.publish("late.yaml", timeout=0.05)
        go_on.set()
        await stage
        return late

    assert _finishes(main).exit_code == 2
    assert calls.order == ["slow"] and not lock.locked()


def test_a_stage_that_timed_out_holds_the_lock_until_it_ends(calls: _Calls, lock: Any) -> None:
    async def main() -> Any:
        go_on = threading.Event()
        with pytest.raises(asyncio.TimeoutError):
            # Long enough to begin on a busy machine: one that has not is only given up.
            await calls.stage("slow", lambda: int(not go_on.wait(10)), timeout=1)
        assert lock.locked()
        waiting = asyncio.ensure_future(calls.publish("c.yaml"))
        await asyncio.sleep(0.05)
        assert calls.order == ["slow"]
        go_on.set()
        return await waiting

    assert _finishes(main).exit_code == 0
    assert calls.overlaps == 0 and not lock.locked()


@pytest.mark.parametrize("how", ["cancelled", "timed out"])
def test_a_stage_given_up_while_it_waits_never_runs(calls: _Calls, lock: Any, how: str) -> None:
    """Also the one that is next, whose worker waits for the lock already: it may be an apply."""

    async def main() -> Any:
        calls.go_on.clear()
        first = asyncio.ensure_future(calls.publish("c.yaml"))
        await calls.begun("c.yaml")
        options = {"timeout": 0.05} if how == "timed out" else {}
        gone = [asyncio.ensure_future(calls.stage(name, **options)) for name in ("next", "later")]
        await asyncio.sleep(0.05)  # the worker has the next one, which waits for the lock
        if how == "cancelled":
            for one in gone:
                one.cancel()
        outcomes = await asyncio.gather(*gone, return_exceptions=True)
        assert not first.done() and all(isinstance(one, BaseException) for one in outcomes)
        calls.go_on.set()
        await first
        return await calls.stage("last")

    assert _finishes(main).exit_code == 0
    assert calls.order == ["c.yaml", "last"]
    assert calls.overlaps == 0 and not lock.locked()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_child_forked_during_a_call_can_run_one(calls: _Calls) -> None:
    def forks() -> int:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            child = os.fork()
        if child == 0:
            free = engine._STAGE_LOCK.acquire(timeout=5)
            ran = engine._turns.submit(int, 7).result(5) if free else 0
            os._exit(ran)
        return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])

    async def main() -> Any:
        return await calls.stage("forks", forks)

    assert _finishes(main).exit_code == 7


def test_the_loop_ends_after_a_stage_that_timed_out(calls: _Calls, lock: Any) -> None:
    """``asyncio.run`` waits for it: until then the output and the environment are the stage's."""

    async def main() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await calls.stage("slow", lambda: time.sleep(0.5) or 0, timeout=0.05)

    _finishes(main)
    assert calls.running == 0 and not lock.locked()


def test_a_publish_whose_loop_was_closed_does_not_keep_the_lock(calls: _Calls, lock: Any) -> None:
    lock.acquire()
    loop = asyncio.new_event_loop()
    waiting = loop.create_task(calls.publish("c.yaml"))  # type: ignore[arg-type]
    loop.run_until_complete(asyncio.sleep(0.05))
    loop.close()
    lock.release()

    async def main() -> Any:
        return await calls.stage("next")

    assert _finishes(main).exit_code == 0
    assert calls.order == ["next"] and not lock.locked()
    waiting._log_destroy_pending = False  # type: ignore[attr-defined]


def test_a_publish_that_times_out_writes_nothing_into_the_running_call(
    calls: _Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a handler, logging writes to ``sys.stderr``, which the running call captures."""
    log = logging.getLogger("fluid.engine.publish")
    monkeypatch.setattr(log, "propagate", False)
    monkeypatch.setattr(log, "handlers", [])

    async def main() -> List[Any]:
        go_on = threading.Event()
        stage = asyncio.ensure_future(calls.stage("slow", lambda: int(not go_on.wait(10))))
        await calls.begun("slow")
        late = await calls.publish("late.yaml", timeout=0.05)
        go_on.set()
        return [await stage, late]

    running, late = _finishes(main)
    assert (running.exit_code, running.stderr) == (0, "")
    assert late.exit_code == 2 and "TimeoutError" in late.stderr


def test_calls_from_two_loops_run_one_at_a_time(calls: _Calls, lock: Any) -> None:
    async def one(name: str) -> int:
        results = await asyncio.gather(calls.publish(f"{name}.yaml"), calls.stage(name))
        return sum(result.exit_code for result in results)

    async def main() -> int:
        other: List[int] = []
        thread = threading.Thread(target=lambda: other.append(asyncio.run(one("b"))))
        thread.start()
        here = await one("a")
        while thread.is_alive():
            await asyncio.sleep(0.01)
        return here + other[0]

    assert _finishes(main) == 0
    assert (len(calls.order), calls.overlaps, lock.locked()) == (4, 0, False)
