# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A pytest plugin that turns a test red when it opens or lists the login below the real ``~/.aws``.

``tests/conftest.py`` keeps every test away from that folder, and loads this plugin when
``FLUID_TESTS_WATCH_AWS`` is ``1`` (the Python 3.12 test shards of ``ci.yml``). It notes the audit
events ``open``, ``os.scandir`` and ``os.listdir`` (PEP 578).

forge and botocore look whether a file is there before they open it, and Python raises no event for
that. So the folder has to exist, with its two files and its two token folders: the run stops where
one is missing, because it would show nothing. ``ci.yml`` makes empty ones.

What it does not see: a child process, native code, and a path that leads there through a link. A
child has the variables of the test that starts it, or the run's own when a fixture of a module
does. A name relative to a folder's descriptor is read as relative to the working folder, so it can
be missed, or reported by mistake.
``~/.aws/models`` is left out: botocore looks there for descriptions of services, for every client,
and it holds no login.

A whole folder, and every test: for a few files in one test there is ``file_read_sink.py``.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import pytest

VARIABLE = "FLUID_TESTS_WATCH_AWS"
_EVENTS = frozenset({"open", "os.scandir", "os.listdir"})
#: As the run started: a test that moves HOME does not move the folder that is watched.
_HOME = os.path.expanduser("~")
FOLDER = os.path.join(_HOME, ".aws")
_FOLDERS = tuple({FOLDER, os.path.join(os.path.realpath(_HOME), ".aws")})
_NEEDED = ("config", "credentials", "sso/cache", "cli/cache")
#: tests/iac has tests that use a real identity on purpose, and its own fixtures.
_NOT_WATCHED = "tests/iac/"

#: Before the name of a file, in the keys below: it was being imported.
_IMPORT = "import of "

#: What was reached, by the test that was running or the file that was being imported (``None``:
#: neither, such as a ``conftest.py``).
_seen: Dict[Optional[str], List[str]] = {}
_running: Optional[str] = None


def is_on() -> bool:
    return os.environ.get(VARIABLE) == "1"


def _audit(event: str, args: Tuple[Any, ...]) -> None:
    if event not in _EVENTS or not args:
        return
    named = "." if args[0] is None and event != "open" else args[0]  # os.listdir(): right here
    if not isinstance(named, (str, bytes, os.PathLike)):
        return
    path = os.fsdecode(named)
    if os.path.isabs(path):
        if ".aws" not in path:  # every open of the run comes by here
            return
        path = os.path.normpath(path)
    else:
        try:
            path = os.path.abspath(path)
        except OSError:  # the working folder is gone: the call itself may still be right
            return
    for folder in _FOLDERS:
        below = path[len(folder) :]
        if path.startswith(folder) and below[:1] in ("", os.sep):
            if below.split(os.sep)[1:2] != ["models"]:
                _seen.setdefault(_running, []).append(f"{event} ~{os.sep}.aws{below}")
            return


def pytest_configure(config: pytest.Config) -> None:
    missing = [name for name in _NEEDED if not os.path.exists(os.path.join(FOLDER, name))]
    if missing:
        raise pytest.UsageError(
            f"{VARIABLE}=1 shows nothing on a machine without ~/.aws/{', ~/.aws/'.join(missing)}: "
            "forge and botocore look whether they are there, and open nothing. Empty ones do."
        )
    sys.addaudithook(_audit)  # it cannot be taken away again: one for the process


def _listed(events: List[str]) -> str:
    return f"the real AWS folder: {', '.join(sorted(set(events)))}"


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Any:
    """A test file is imported while it is collected: what it reaches then is the file's."""
    global _running
    before = _running
    if isinstance(collector, pytest.File):
        _running = _IMPORT + collector.nodeid
    try:
        return (yield)
    finally:
        _running = before


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item) -> Any:
    global _running
    _running = item.nodeid
    try:
        return (yield)
    finally:
        _running = None


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: "pytest.CallInfo[None]") -> Any:
    """In the report of the teardown, so that what every fixture touched counts, a test that is
    expected to fail is red too, and an error of the teardown itself stays readable."""
    report = yield
    if call.when != "teardown":
        return report
    reached = _seen.pop(item.nodeid, [])
    said = [f"{item.nodeid} reached {_listed(reached)}"] if reached else []
    if item.nodeid.startswith(_NOT_WATCHED):
        return report  # what a file touched at its import waits for the next test
    for key in [k for k in _seen if k is None or k.startswith(_IMPORT)]:
        who = key[len(_IMPORT) :] if key else "A conftest.py or a plugin"
        said.append(f"{who}, while it was imported, reached {_listed(_seen.pop(key))}")
    if not said:
        return report
    text = (
        f"{'; '.join(said)}. "
        "tests/conftest.py points the AWS files and the token folders to a place that does not "
        "exist, for the time of a test; set your own under tmp_path. What a file asks AWS at its "
        "import goes into a fixture."
    )
    report.outcome = "failed"
    if hasattr(report, "wasxfail"):
        del report.wasxfail
    if report.longrepr is None or isinstance(report.longrepr, tuple):
        report.longrepr = text
    else:
        report.sections.append(("The real AWS folder", text))
    return report
