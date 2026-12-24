# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A run of OpenTofu that is cut short leaves no provider process behind.

``tofu`` here is a script that starts one child, as OpenTofu starts its providers: the child
ignores an interrupt and does not notice when its parent is gone."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, List, Tuple

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs process groups"),
]

_PROVIDER = (
    "import signal, sys, time; signal.signal(signal.SIGINT, signal.SIG_IGN); "
    "open(sys.argv[1], 'w').close(); time.sleep(120)"
)

#: ``sys.argv[1]``: what the interrupt does to it. ``ends``: it stops its provider, writes that it
#: gave the lock back and exits, after eight seconds when ``slow``; ``leaves``: it exits and leaves
#: its provider; ``ignores``: nothing.
_TOFU = f"""#!{sys.executable}
import os, signal, subprocess, sys, time
how, here = sys.argv[1], os.path.dirname(os.path.abspath(__file__))
def end(*_):
    if how in ("ends", "slow"):
        time.sleep(8 if how == "slow" else 0.3)
        provider.kill()
        provider.wait()
        open(os.path.join(here, "lock-given-back"), "w").close()
    os._exit(1)
ready = os.path.join(here, "ready")
provider = subprocess.Popen(
    [sys.executable, "-c", {_PROVIDER!r}, ready],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
while not os.path.exists(ready):
    time.sleep(0.02)
signal.signal(signal.SIGINT, signal.SIG_IGN if how == "ignores" else end)
with open(os.path.join(here, "pids.tmp"), "w") as out:
    out.write(f"{{os.getpid()}} {{provider.pid}}")
os.replace(os.path.join(here, "pids.tmp"), os.path.join(here, "pids"))
if how == "dies":
    time.sleep(0.5)
    os.kill(os.getpid(), signal.SIGKILL)
time.sleep(120)
"""

_FORGE = """
import signal, sys, threading
from fluid_build.iac import runner
signal.signal(signal.SIGINT, signal.default_int_handler)  # whatever started this test
for name in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(name, signal.SIG_DFL)
runner._require_tofu = lambda: sys.argv[1]
runner._TIMEOUT_GRACE_SECONDS = float(sys.argv[3])
def run():
    env = {"TF_DATA_DIR": sys.argv[4] + "/data"}
    print(runner._run([sys.argv[2]], workdir=sys.argv[4], env=env, command="apply").returncode)
try:
    if sys.argv[5:]:
        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
    else:
        run()
except KeyboardInterrupt:
    sys.exit("interrupted")
"""


def _stand_in(where: Path) -> Path:
    tofu = where / "tofu"
    tofu.write_text(_TOFU, encoding="utf-8")
    tofu.chmod(0o755)
    return tofu


def _start(where: Path, how: str, *, grace: float = 20, timeout: int = 60) -> "subprocess.Popen":
    return _forge(_stand_in(where), how, where, grace=grace, timeout=timeout)


def _forge(
    tofu: Path, how: str, where: Path, *, grace: float = 20, timeout: int = 60, thread: bool = False
) -> "subprocess.Popen":
    return subprocess.Popen(
        [sys.executable, "-c", _FORGE, str(tofu), how, str(grace), str(where), *["t"] * thread],
        env={**os.environ, "FLUID_TOFU_TIMEOUT_SECONDS": str(timeout)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,  # a signal of this test reaches forge alone
    )


def _pids(where: Path) -> Tuple[int, int]:
    """``(tofu, its provider)`` once both run."""
    deadline = time.monotonic() + 60
    while not (where / "pids").exists():
        assert time.monotonic() < deadline, "the stand-in for tofu did not start"
        time.sleep(0.05)
    tofu, provider = (where / "pids").read_text().split()
    return int(tofu), int(provider)


def _there(pid: int) -> bool:
    """Whether ``pid`` still runs. In a container whose first process waits for nobody, one that
    has ended stays in the table."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return not Path("/proc/self").exists()


def _gone(pids: Tuple[int, int]) -> List[int]:
    """The processes that are still there after a moment."""
    deadline = time.monotonic() + 10
    left = list(pids)
    while left and time.monotonic() < deadline:
        left = [pid for pid in left if _there(pid)]
        time.sleep(0.05)
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    return left


@pytest.mark.parametrize(
    "signum, code", [(signal.SIGINT, 1), (signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
@pytest.mark.parametrize("how, grace", [("ends", 20), ("leaves", 1), ("ignores", 1)])
def test_a_signal_to_forge_ends_tofu_and_its_provider(
    tmp_path: Path, signum: int, code: int, how: str, grace: float
) -> None:
    forge = _start(tmp_path, how, grace=grace)
    pids = _pids(tmp_path)
    forge.send_signal(signum)
    _out, err = forge.communicate(timeout=60)
    assert _gone(pids) == []
    assert forge.returncode == code, err
    assert "give its state lock back" in err
    # A tofu that answers is waited for: that is when it gives its lock back.
    assert (tmp_path / "lock-given-back").exists() is (how == "ends")


def test_a_second_interrupt_does_not_wait(tmp_path: Path) -> None:
    forge = _start(tmp_path, "ignores", grace=60)
    pids = _pids(tmp_path)
    started = time.monotonic()
    forge.send_signal(signal.SIGINT)
    time.sleep(4)
    forge.send_signal(signal.SIGINT)
    forge.communicate(timeout=60)
    assert _gone(pids) == [] and time.monotonic() - started < 30


@pytest.mark.parametrize("how, grace", [("ends", 20), ("leaves", 1), ("ignores", 1)])
def test_a_timeout_ends_both_too(tmp_path: Path, how: str, grace: float) -> None:
    forge = _start(tmp_path, how, grace=grace, timeout=8)
    pids = _pids(tmp_path)
    out, err = forge.communicate(timeout=60)
    assert _gone(pids) == []
    assert (forge.returncode, out.strip()) == (0, "124"), err


@pytest.mark.parametrize(
    "first, second, code",
    [
        (signal.SIGINT, signal.SIGTERM, 1),
        (signal.SIGTERM, signal.SIGINT, 143),
        (signal.SIGHUP, signal.SIGTERM, 129),
    ],
)
def test_another_signal_leaves_tofu_its_time(
    tmp_path: Path, first: int, second: int, code: int
) -> None:
    """Only a second Ctrl-C cuts it short."""
    forge = _start(tmp_path, "slow")
    pids = _pids(tmp_path)
    forge.send_signal(first)
    time.sleep(4)
    forge.send_signal(second)
    _out, err = forge.communicate(timeout=60)
    assert _gone(pids) == [] and (tmp_path / "lock-given-back").exists()
    assert forge.returncode == code, err


def test_in_another_thread_tofu_stays_in_the_terminal_s_group(tmp_path: Path) -> None:
    """A host runs the engine in a worker thread, which no signal reaches: the terminal's Ctrl-C
    goes to the whole group, and tofu has to be in it."""
    forge = _forge(_stand_in(tmp_path), "ends", tmp_path, thread=True)
    pids = _pids(tmp_path)
    assert os.getpgid(pids[0]) == os.getpgid(forge.pid)
    os.killpg(forge.pid, signal.SIGINT)
    forge.communicate(timeout=60)
    assert _gone(pids) == [] and (tmp_path / "lock-given-back").exists()


def test_the_provider_of_a_tofu_that_was_killed_is_ended(tmp_path: Path) -> None:
    forge = _start(tmp_path, "dies")
    pids = _pids(tmp_path)
    out, err = forge.communicate(timeout=60)
    assert _gone(pids) == []
    assert out.strip() == "-9", err


def test_a_wrapper_that_ends_first_does_not_cost_tofu_its_time(tmp_path: Path) -> None:
    """The tofu on PATH can be a script that runs the real one and dies of the interrupt."""
    real = tmp_path / "real"
    real.mkdir()
    tofu = _stand_in(real)
    wrapper = tmp_path / "tofu"
    wrapper.write_text(
        f"#!{sys.executable}\nimport signal, subprocess, sys\n"
        "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
        f"subprocess.run([{str(tofu)!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    forge = _forge(wrapper, "ends", tmp_path)
    pids = _pids(real)
    forge.send_signal(signal.SIGINT)
    forge.communicate(timeout=60)
    assert _gone(pids) == [] and (real / "lock-given-back").exists()


@pytest.mark.parametrize(
    "handler, alone",
    [
        (signal.default_int_handler, True),
        (signal.SIG_IGN, True),  # this process goes on, and so does tofu
        (signal.SIG_DFL, False),  # it would end this process and leave tofu
        (print, False),
    ],
)
def test_tofu_leaves_the_terminal_only_where_ctrl_c_is_passed_on(
    monkeypatch: pytest.MonkeyPatch, handler: Any, alone: bool
) -> None:
    from fluid_build.iac import runner

    seen: List[bool] = []

    class Done:
        args, returncode = ["tofu"], 0

        def __init__(self, *_a: Any, **how: Any) -> None:
            seen.append(how["start_new_session"])

        def communicate(self, timeout: Any = None) -> Tuple[str, str]:
            return "", ""

    monkeypatch.setattr(runner, "_require_tofu", lambda: "tofu")
    monkeypatch.setattr(runner.data_dir, "env_for", lambda _workdir, env: dict(env))
    monkeypatch.setattr(runner.subprocess, "Popen", Done)
    before = signal.signal(signal.SIGINT, handler)
    try:
        assert runner._run(["plan"], workdir=".", env={}, command="plan").ok
    finally:
        signal.signal(signal.SIGINT, before)
    assert seen == [alone]


def test_a_handler_of_the_host_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.iac import runner

    seen: List[int] = []
    before = signal.signal(signal.SIGTERM, lambda signum, _frame: seen.append(signum))
    try:
        mine = signal.getsignal(signal.SIGTERM)
        with runner._signals_raise():
            assert signal.getsignal(signal.SIGTERM) is mine
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        with runner._signals_raise():
            assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    finally:
        signal.signal(signal.SIGTERM, before)
