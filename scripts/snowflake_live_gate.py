#!/usr/bin/env python3
# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Snowflake release gate: every live tier against a test account, then a sweep.

Run it from a checkout of the commit to release, with the test account's variables in the
environment (the ones ``tests/iac/_live_snowflake.py`` reads, plus ``SNOWFLAKE_ROLE``,
``SNOWFLAKE_WAREHOUSE`` and ``SNOWFLAKE_PRIVATE_KEY_PATH``)::

    make snowflake-live-gate
    python scripts/snowflake_live_gate.py --list
    python scripts/snowflake_live_gate.py --tier policy --tier cli
    python scripts/snowflake_live_gate.py --sweep-only FLUID_GATE_3F9A1C

No workflow runs it and no secret is stored for it: a person runs it on a machine that
holds the account's credentials. What it adds to running the live test files by hand:

* it finds the live tests itself: every test carrying the ``integration`` and ``snowflake``
  marks (and not ``emulated``), grouped by the folder under ``tests/`` they sit in, so a
  new live test is run by the gate as soon as it carries the marks;
* every live harness takes its object names from one run id, so every database, external
  volume, role and warehouse the run makes starts with ``FLUID_GATE_<run>``;
* a skipped test fails the gate, because a live test that skipped proved nothing (a
  registry outage during ``tofu init`` turns a failure into a skip in ``tests/iac``);
* each file of each tier must contribute a passing test;
* the sweep runs last, also after a failure or an interrupt, drops what carries the run's
  family and that the session role owns, then lists the whole family again, whoever owns it:
  anything left fails the gate. Every sweep, the one that ends a run and ``--sweep-only``,
  checks its own session first and refuses an admin role, like the gate itself, before it
  drops anything; it must run as the role that made the objects;
* a report (commit, versions, per-tier counts, sweep) is written under
  ``build/snowflake-live-gate/<run>/``. It holds no credential and no account id.

What the gate prints is read from each tier's JUnit report (the outcome and the exception
class, never its message) and passed through ``scrub``, which hides the account, user, key
path, login name and home directory. The per-tier ``.log`` and ``.xml`` files under
``build/snowflake-live-gate/<run>/`` are unscrubbed pytest output: they stay on the machine
and are not meant to be shared.

A run that is not the whole gate is called ``partial``, not ``passed`` (and still exits 0 when
everything it ran passed): ``--tier`` that leaves a tier out, arguments after ``--``, and
``--allow-skips``, and ``--allow-dirty`` on a tree with uncommitted changes (or one whose git
state could not be read), since the report names a commit the tree does not match. The report
records ``selected_tiers``, ``all_tiers``, ``pytest_args``, ``allow_skips`` and ``allow_dirty``,
and a line starting ``options:`` names them at the start.
The report directory is private to its owner (mode 0700).

Ctrl-C, SIGTERM and a closed terminal (SIGHUP) stop the running tier with its whole process
group (SIGINT first, so pytest runs its fixture teardown, then SIGTERM, then SIGKILL), wait for
statements already sent to the account to commit, and then sweep. While the sweep and the report
run these signals are ignored, so a second Ctrl-C cannot cut them short (``--sweep-only`` too).
A process still running
in the group after pytest has ended by itself is stopped the same way, and fails the tier. A gate
started with ``nohup`` keeps ignoring SIGHUP, so it runs on after the terminal closes. A connection
to the account gives up on a request it has retried for ``NETWORK_TIMEOUT`` seconds, which is what
ends a sweep that hangs while these signals are ignored. Whenever the exit code is 3 or 130 the
last lines say how to run the sweep again.

Exit codes, in the order they win: 2 the gate could not start (settings, tools, sign-in, a
dirty tree, an admin role); 3 the sweep left objects behind or could not run, also after an
interrupt; 130 the run was interrupted (the sweep left nothing); 1 a test failed, skipped or a
file contributed nothing, or a tier stopped with an exception or ran past ``--tier-timeout``;
0 every tier that ran passed and the sweep left nothing (``passed`` or ``partial``).
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import functools
import getpass
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

ROOT = Path(__file__).resolve().parents[1]
REPORT_ROOT = ROOT / "build" / "snowflake-live-gate"

#: Every object of a run starts with its family; nothing else is ever swept.
FAMILY_PREFIX = "FLUID_GATE_"
_FAMILY_RE = re.compile(r"FLUID_GATE_[0-9A-F]{6}")

#: Roles the gate refuses to run as: the live tiers create and drop real objects.
FORBIDDEN_ROLES = frozenset({"ACCOUNTADMIN", "ORGADMIN", "SECURITYADMIN"})

#: Beyond the account, user and a credential (``tests/iac/_live_snowflake.py``): the role
#: and the key file, because the policy and provider tiers sign in with a key file only.
_REQUIRED = ("SNOWFLAKE_ROLE", "SNOWFLAKE_WAREHOUSE", "SNOWFLAKE_PRIVATE_KEY_PATH")

#: How long a stopped tier's process group gets to finish on its own, so pytest can run its
#: fixture teardown and ``tofu`` can finish or destroy: after SIGINT, then after SIGTERM, then
#: after SIGKILL (seconds).
STOP_GRACE_INT = 90.0
STOP_GRACE_TERM = 30.0
STOP_GRACE_KILL = 10.0

#: Seconds the processes of a tier get to wind down after pytest has ended (a provider plugin
#: exits a moment after ``tofu``) before one still running counts as left behind.
LEFTOVER_GRACE = 5.0

#: Seconds a request to the account keeps being retried before the connection gives up. The
#: sweep ignores the stop signals, so this is what ends one that hangs (a drop that takes long
#: still fits: it is not a limit on a statement).
NETWORK_TIMEOUT = 300

#: Seconds to wait after a tier was stopped or the run interrupted, before the sweep lists:
#: a statement already sent to the account can still commit after its client has gone.
SETTLE_SECONDS = 30.0

_THREAD_CAPS = (
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)


#: What a live Snowflake test carries. ``integration`` is what tells it from the unit tests
#: that are marked ``snowflake`` too, and ``emulated`` keeps out the tests that run against
#: an in-process stand-in. The tests also skip unless ``FLUID_IAC_LIVE_SNOWFLAKE`` is set,
#: which the gate sets for them.
MARK_EXPRESSION = "integration and snowflake and not emulated and not emulated_heavy"

#: Folders whose tests run first: the quick ones, so a broken setup fails early.
_TIER_ORDER = ("policy", "providers", "cli", "fluid_sql", "output_ports", "iac")

#: Test files the gate does not run, each with the reason. The guard in
#: ``tests/test_snowflake_live_gate.py`` fails for a file that reads the live switch and is in
#: neither the gate's findings nor this table.
EXCLUDED: Dict[str, str] = {}


@dataclass(frozen=True)
class Tier:
    """One pytest process: the live test files of one folder under ``tests/``."""

    name: str
    files: Tuple[str, ...]


def candidate_files(root: Path = ROOT) -> List[str]:
    """Test files that name the ``snowflake`` mark: the only files that can hold a live test."""
    found = []
    for path in sorted((root / "tests").rglob("test_*.py")):
        if "mark.snowflake" in path.read_text(encoding="utf-8", errors="replace"):
            found.append(path.relative_to(root).as_posix())
    return found


def discover(
    root: Path = ROOT, *, env: Optional[Mapping[str, str]] = None
) -> Tuple[List[str], List[str]]:
    """``(files, problems)``: the test files holding a live test, as pytest collects them."""
    candidates = candidate_files(root)
    if not candidates:
        return [], ["no test file carries the snowflake mark"]
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        *candidates,
        "--collect-only",
        "-q",
        "-o",
        "addopts=",
        "-m",
        MARK_EXPRESSION,
        "-p",
        "no:cacheprovider",
    ]
    done = subprocess.run(
        cmd, cwd=root, env=dict(env) if env is not None else None, capture_output=True, text=True
    )
    # 5 is "nothing collected", which is not an error here: it is reported as no live test.
    if done.returncode not in (0, 5):
        return [], [f"pytest could not collect the live tests (exit {done.returncode})"]
    files = sorted(
        {
            line.split("::", 1)[0]
            for line in done.stdout.splitlines()
            if line.startswith("tests/") and "::" in line
        }
    )
    return [path for path in files if path not in EXCLUDED], []


def group_tiers(files: Sequence[str]) -> List[Tier]:
    """One tier per folder under ``tests/``, the quick folders first."""
    areas: Dict[str, List[str]] = {}
    for path in files:
        parts = path.split("/")
        areas.setdefault(parts[1] if len(parts) > 2 else "tests", []).append(path)
    names = sorted(areas, key=lambda n: (_TIER_ORDER.index(n) if n in _TIER_ORDER else 99, n))
    return [Tier(name, tuple(areas[name])) for name in names]


# ---------------------------------------------------------------------------
# The run: its family, its environment
# ---------------------------------------------------------------------------


def new_run() -> str:
    """Six hex digits, upper case: the part of the family that tells runs apart."""
    return secrets.token_hex(3).upper()


def family_for(run: str) -> str:
    family = f"{FAMILY_PREFIX}{run}"
    if not _FAMILY_RE.fullmatch(family):
        raise ValueError(f"{run!r} is not a run id (six upper case hex digits)")
    return family


def run_environment(base: Mapping[str, str], run: str) -> Dict[str, str]:
    """``base`` plus what makes every live harness name its objects from this run.

    The IaC tier folds its prefix to ``fluid-gate-<run>`` (bucket-safe) and names databases
    ``FLUID_GATE_<RUN>_<token>_...``; the shared helper names ``<prefix><hex>`` and the roles
    built on it ``<name>_READER``; the policy test names ``<prefix>_<hex>``.

    This checkout comes first on ``PYTHONPATH``: some live tests start the CLI from another
    folder, where ``import fluid_build`` would find whatever the environment has installed.
    """
    family = family_for(run)
    env = dict(base)
    env.update(
        {
            "FLUID_IAC_LIVE_SNOWFLAKE": "1",
            "FLUID_IAC_LIVE_NAME_PREFIX": family.lower().replace("_", "-"),
            "FLUID_SNOWFLAKE_TEST_PREFIX": f"{family}_LIVE_",
            "FLUID_POLICY_LIVE_DB_PREFIX": f"{family}_POLICY",
            "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH")])),
        }
    )
    # The policy and provider tiers read SNOWFLAKE_ACCOUNT only, so derive it from the
    # provider's two v2 variables when it is not set.
    if not (env.get("SNOWFLAKE_ACCOUNT") or "").strip():
        sys.path.insert(0, str(ROOT))
        from tests.iac._live_snowflake import snowflake_account

        account = snowflake_account(env)
        if account:
            env["SNOWFLAKE_ACCOUNT"] = account
    for name in _THREAD_CAPS:
        env.setdefault(name, "1")
    return env


def _forge_files(env: Mapping[str, str]) -> Dict[str, str]:
    """The file ``fluid_build`` is imported from, in the gate and in a process a test starts from
    another folder; ``""`` for one that cannot import it."""
    if sys.path[:1] != [str(ROOT)]:
        sys.path.insert(0, str(ROOT))
    import fluid_build

    show = "import fluid_build; print(fluid_build.__file__)"
    with tempfile.TemporaryDirectory() as elsewhere:
        started = subprocess.run(
            [sys.executable, "-c", show],
            cwd=elsewhere,
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    return {"the gate": fluid_build.__file__ or "", "a subprocess": started.stdout.strip()}


def forge_from_elsewhere(env: Mapping[str, str]) -> List[str]:
    """Who imports ``fluid_build`` from outside this checkout: a run would test other code."""
    package = ROOT / "fluid_build"
    return [
        who
        for who, file in _forge_files(env).items()
        if not file or Path(file).resolve().parent != package
    ]


# ---------------------------------------------------------------------------
# Keeping identifying values out of what is printed
# ---------------------------------------------------------------------------

_REDACTED = "<redacted>"


#: Shorter values are not hidden: they would garble every line they match.
_MIN_SCRUB_LENGTH = 4

#: Credentials the gate never prints; their values are hidden anyway, in case one reaches a line.
_CREDENTIAL_SETTINGS = (
    "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
    "PRIVATE_KEY_PASSPHRASE",
    "SNOWFLAKE_PASSWORD",
    "SNOWFLAKE_OAUTH_TOKEN",
    "SNOWFLAKE_PRIVATE_KEY",
    "SNOWFLAKE_JWT",
    "SNOWFLAKE_TOKEN",
    "SNOWFLAKE_PAT",
    "SNOWFLAKE_PASSCODE",
    "SNOWFLAKE_OAUTH_CLIENT_SECRET",
)


def _sensitive_values(environ: Mapping[str, str]) -> List[str]:
    """The values of the account, user, key path, login name, home directory and credentials.

    An account is hidden with its underscores and with its hyphens, since Snowflake spells one
    as the other in a host name.
    """

    def _get(name: str) -> str:
        return (environ.get(name) or "").strip()

    org, name = _get("SNOWFLAKE_ORGANIZATION_NAME"), _get("SNOWFLAKE_ACCOUNT_NAME")
    account_like = [
        _get("SNOWFLAKE_ACCOUNT"),
        org,
        name,
        f"{org}-{name}" if org and name else "",
    ]
    values = [_get("SNOWFLAKE_USER"), _get("SNOWFLAKE_PRIVATE_KEY_PATH")]
    values += [_get(setting) for setting in _CREDENTIAL_SETTINGS]
    for value in account_like:
        values += [value, value.replace("_", "-"), value.replace("-", "_")]
    try:
        values.append(getpass.getuser())
    except Exception:  # noqa: BLE001 - no login name on this machine
        pass
    try:
        home = str(Path.home())
    except RuntimeError:
        home = ""
    if home not in ("", "/"):
        values.append(home)
    return sorted({v for v in values if len(v) >= _MIN_SCRUB_LENGTH}, key=len, reverse=True)


def scrub(text: str, environ: Mapping[str, str]) -> str:
    """``text`` with the account, user, key path, login name, home directory and credentials
    hidden, whatever the case."""
    for value in _sensitive_values(environ):
        text = re.sub(re.escape(value), _REDACTED, text, flags=re.IGNORECASE)
    return text


def _mute(stream: Any) -> None:
    """Point a dead stream at ``/dev/null``, so that the interpreter's own flush at exit stays
    quiet and the exit code is the gate's (the note on SIGPIPE in the ``signal`` docs)."""
    try:
        sink = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(sink, stream.fileno())
        finally:
            os.close(sink)
    except (OSError, ValueError, AttributeError):
        # A stream with no descriptor (a closed file, a test double) has nothing to point at
        # /dev/null: the lines it cannot take are dropped, which is all that is asked of it.
        pass


#: Write errors that mean nobody is reading any more: a closed terminal or pipe.
_READER_GONE = (errno.EPIPE, errno.EIO, errno.EBADF)


def _say(*args: Any, file: Any = None) -> None:
    """``print`` that a dead terminal cannot turn into an exception.

    A closed terminal (SIGHUP) or a reader that has gone away makes the next write fail with
    EIO or EPIPE. The settle wait, the sweep and the report must still run then, so a failed
    write is dropped and what follows goes nowhere. Every line is flushed, so that a reader
    that goes away is noticed here and not by the interpreter at exit, which would replace the
    gate's exit code with 120. A line the stream's encoding cannot hold is said in ASCII, and a
    failure that is not a gone reader (a full non-blocking pipe) costs that line only.
    """
    stream = file if file is not None else sys.stdout
    try:
        try:
            print(*args, file=stream, flush=True)
        except UnicodeEncodeError:
            plain = [str(arg).encode("ascii", "backslashreplace").decode("ascii") for arg in args]
            print(*plain, file=stream, flush=True)
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError) or exc.errno in _READER_GONE:
            _mute(stream)


def _display_path(path: Path) -> str:
    """``path`` relative to the repository when it is inside it."""
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def _private_dir(path: Path) -> Path:
    """Create ``path`` readable by its owner only: it holds unscrubbed pytest output."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


def _connect_kwargs(environ: Mapping[str, str]) -> Dict[str, Any]:
    sys.path.insert(0, str(ROOT))
    from tests.iac._live_snowflake import connect_kwargs

    kwargs = connect_kwargs(environ)
    kwargs.setdefault("login_timeout", 60)
    kwargs.setdefault("network_timeout", NETWORK_TIMEOUT)
    return kwargs


def open_connection(environ: Mapping[str, str]) -> Any:
    import snowflake.connector

    return snowflake.connector.connect(**_connect_kwargs(environ))


def git_state() -> Dict[str, Any]:
    """The commit under test and whether the tree differs from it."""

    def _git(*args: str) -> Optional[str]:
        try:
            done = subprocess.run(
                ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip()

    head = _git("rev-parse", "HEAD")
    status = _git("status", "--porcelain")
    return {"commit": head, "dirty": None if status is None else bool(status)}


def preflight(
    environ: Mapping[str, str],
    *,
    allow_dirty: bool,
    connect: Callable[[Mapping[str, str]], Any] = open_connection,
) -> Tuple[List[str], Dict[str, Any]]:
    """What stops the gate from starting (names and classes only), and what it learned."""
    problems: List[str] = []
    facts: Dict[str, Any] = {}
    sys.path.insert(0, str(ROOT))
    from tests.iac._live_snowflake import missing_settings

    missing = missing_settings(environ)
    missing += [name for name in _REQUIRED if not (environ.get(name) or "").strip()]
    if missing:
        problems.append("missing settings: " + "; ".join(missing))
    if shutil.which("tofu") is None:
        problems.append("the `tofu` (OpenTofu) binary is not on PATH")
    try:
        import snowflake.connector  # noqa: F401
    except ImportError:
        problems.append("snowflake-connector-python is not installed (pip install '.[snowflake]')")
    facts.update(git_state())
    if facts["dirty"] and not allow_dirty:
        problems.append(
            "the working tree has uncommitted changes, so the report would not name what ran; "
            "commit them or pass --allow-dirty"
        )
    elif facts["dirty"] is None and not allow_dirty:
        problems.append(
            "git cannot say whether the working tree is clean (is this a git checkout?), so the "
            "report would not name what ran; fix git or pass --allow-dirty"
        )
    if problems:
        return problems, facts
    try:
        conn = connect(environ)
    except Exception as exc:  # noqa: BLE001 - the class only: a message can name the account
        problems.append(f"sign-in failed ({type(exc).__name__}); check the SNOWFLAKE_* settings")
        return problems, facts
    try:
        role, role_problems = check_session_role(conn)
    finally:
        conn.close()
    facts["role"] = role
    problems.extend(role_problems)
    return problems, facts


def check_session_role(conn: Any) -> Tuple[str, List[str]]:
    """``(role, problems)``: the session role, and why the gate must not run as it."""
    cur = conn.cursor()
    try:
        cur.execute("SELECT CURRENT_ROLE()")
        role = str(cur.fetchall()[0][0])
    finally:
        cur.close()
    problems: List[str] = []
    if role.upper() in FORBIDDEN_ROLES:
        problems.append(f"the session role is {role}; the gate never runs as an admin role")
    # A role granted an admin role, or a user whose default secondary roles include one, passes
    # the check above and still runs every statement with that authority.
    ordered = sorted(FORBIDDEN_ROLES)
    cur = conn.cursor()
    try:
        cur.execute("SELECT " + ", ".join(f"IS_ROLE_IN_SESSION('{name}')" for name in ordered))
        flags = cur.fetchall()[0]
    finally:
        cur.close()
    reached = [name for name, flag in zip(ordered, flags, strict=True) if flag]
    if reached:
        problems.append(
            f"the admin role(s) {', '.join(reached)} reach the session through a grant or a "
            "default secondary role; use a test user that holds none of the admin roles, or turn off "
            "the user's default secondary roles"
        )
    return role, problems


def refuse_unsafe_session(
    environ: Mapping[str, str],
    *,
    connect: Optional[Callable[[Mapping[str, str]], Any]] = None,
) -> List[str]:
    """What stops a sweep on its own (``--sweep-only``): the same role check as ``preflight``."""
    try:
        conn = (connect or open_connection)(environ)
    except Exception as exc:  # noqa: BLE001 - the class only: a message can name the account
        return [f"sign-in failed ({type(exc).__name__}); check the SNOWFLAKE_* settings"]
    try:
        return check_session_role(conn)[1]
    except Exception as exc:  # noqa: BLE001
        return [f"the role check failed ({type(exc).__name__})"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Running a tier and reading what it did
# ---------------------------------------------------------------------------


@dataclass
class Case:
    source: str
    name: str
    status: str  # passed, skipped, failed
    detail: str = ""
    node: str = ""
    error_type: str = ""


@functools.lru_cache(maxsize=1)
def _load_lane_coverage() -> Any:
    path = ROOT / "scripts" / "ci" / "assert_lane_coverage.py"
    spec = importlib.util.spec_from_file_location("assert_lane_coverage", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_EXCEPTION_NAME = re.compile(r"([A-Za-z_][\w.]*)(?::|$)")
_SETUP_EXCEPTION = re.compile(r'failed on (?:setup|teardown) with "([A-Za-z_][\w.]*)(?::|")')


def _node_id(case: "ET.Element") -> str:
    """A pytest-style node id from the report's ``file`` or dotted ``classname``."""
    name = case.get("name", "")
    classname = case.get("classname", "")
    parts = classname.split(".")
    for index, part in enumerate(parts):
        if part.startswith("test_"):
            path = "/".join(parts[: index + 1]) + ".py"
            return "::".join([path, *parts[index + 1 :], name])
    return f"{classname}::{name}" if classname else name


def _exception_type(element: "ET.Element") -> str:
    """The exception class a failure names: a name only, never the message."""
    declared = element.get("type") or ""
    if re.fullmatch(r"[A-Za-z_][\w.]*", declared):
        return declared
    message = (element.get("message") or "").strip().splitlines()
    first = message[0] if message else ""
    match = _SETUP_EXCEPTION.search(first) or _EXCEPTION_NAME.match(first)
    return match.group(1) if match else element.tag


def read_junit(report: Path, environ: Optional[Mapping[str, str]] = None) -> List[Case]:
    """The test cases of a pytest JUnit report, by outcome.

    A skip reason is scrubbed (with ``environ``) and only then cut to 200 characters, so a
    value that the cut would split is hidden whole.
    """
    coverage = _load_lane_coverage()
    cases: List[Case] = []
    for case in ET.parse(report).getroot().iter("testcase"):
        source = coverage.normalise(case.get("file") or case.get("classname", ""))
        name = case.get("name", "")
        node = _node_id(case)
        skipped = case.find("skipped")
        failure = case.find("failure")
        if failure is None:
            failure = case.find("error")
        # A test that skipped and then failed in its teardown has both: the failure wins.
        if failure is not None:
            cases.append(
                Case(source, name, "failed", node=node, error_type=_exception_type(failure))
            )
        elif skipped is not None:
            reason = scrub(skipped.get("message") or "", environ or {})[:200]
            cases.append(Case(source, name, "skipped", reason, node=node))
        else:
            cases.append(Case(source, name, "passed", node=node))
    return cases


def evaluate(tier: Tier, cases: Sequence[Case], *, allow_skips: bool) -> List[str]:
    """Why a tier does not count as proven (empty when it does)."""
    coverage = _load_lane_coverage()
    problems: List[str] = []
    failed = [c for c in cases if c.status == "failed"]
    if failed:
        problems.append(f"{len(failed)} test(s) failed")
    skipped = [c for c in cases if c.status == "skipped"]
    if skipped and not allow_skips:
        reasons = sorted({c.detail or "no reason given" for c in skipped})
        problems.append(
            f"{len(skipped)} test(s) skipped, and a skipped live test proves nothing: {reasons}"
        )
    passing = [c.source for c in cases if c.status == "passed"]
    for path in tier.files:
        needle = coverage.normalise(path)
        # The file itself, or a test class inside it (``module/Class``), never a longer name.
        if not any(source == needle or source.startswith(needle + "/") for source in passing):
            problems.append(f"{path} contributed no passing test")
    return problems


@dataclass
class TierResult:
    name: str
    files: Tuple[str, ...]
    returncode: int
    seconds: float
    passed: int = 0
    skipped: int = 0
    failed: int = 0
    problems: List[str] = field(default_factory=list)
    log: str = ""
    #: The tier ran past its time and its process group was stopped.
    stopped: bool = False

    @property
    def ok(self) -> bool:
        return not self.problems and self.returncode == 0


def _pytest_command(tier: Tier, report: Path, pytest_args: Sequence[str]) -> List[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        *tier.files,
        "-p",
        "no:cacheprovider",
        "-q",
        "--no-header",
        "-rsfE",
        "-m",
        MARK_EXPRESSION,
        f"--junitxml={report}",
        *pytest_args,
    ]


#: What ends a run early: Ctrl-C, ``kill`` and a closed terminal.
_STOP_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)
)


@contextlib.contextmanager
def _signals_ignored() -> Any:
    """Ignore the signals that end a run early, then put the handlers back.

    Used while a tier is stopped and while the sweep and the report run, so a second Ctrl-C or a
    closed terminal cannot leave an orphaned process or an object behind. Only the main thread
    can change a handler; elsewhere this does nothing.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {number: signal.signal(number, signal.SIG_IGN) for number in _STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _signal_group(pgid: int, number: int) -> None:
    try:
        os.killpg(pgid, number)
    except (ProcessLookupError, PermissionError):
        # A group that is already gone needs no signal, and one this user does not own is not
        # one the gate started: either way there is nothing to stop.
        pass


def _wait_group_gone(proc: "subprocess.Popen[Any]", pgid: int, seconds: float) -> bool:
    """Whether no process of the group is left within ``seconds``; reaps the leader."""
    deadline = time.monotonic() + seconds
    while True:
        proc.poll()  # a leader that has exited stays in the group until it is reaped
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            # The group exists but a member cannot be signalled: it still counts as present,
            # so the wait goes on until the deadline.
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _stop_group(proc: "subprocess.Popen[Any]") -> None:
    """Stop a tier and everything it started: SIGINT, then SIGTERM, then SIGKILL.

    The tier runs in its own session, so its process group is its pid. Pytest gets the chance
    to run its fixture teardown, and ``tofu`` and any provider process die with it.
    """
    pgid = proc.pid
    with _signals_ignored():
        for number, grace in ((signal.SIGINT, STOP_GRACE_INT), (signal.SIGTERM, STOP_GRACE_TERM)):
            _signal_group(pgid, number)
            if _wait_group_gone(proc, pgid, grace):
                break
        else:
            _signal_group(pgid, signal.SIGKILL)
            _wait_group_gone(proc, pgid, STOP_GRACE_KILL)
        proc.wait()


def run_tier(
    tier: Tier,
    env: Mapping[str, str],
    out_dir: Path,
    *,
    allow_skips: bool,
    pytest_args: Sequence[str] = (),
    timeout: Optional[float] = None,
) -> TierResult:
    """Run one tier in its own pytest process; read its JUnit report.

    ``timeout`` (seconds) bounds the process: past it the tier's whole process group is stopped
    (see ``_stop_group``) and the tier fails. An interrupt stops the group the same way and is
    raised again, and so does a process still running in the group after pytest has ended.
    The child gets a fixed terminal width and no colour, so its output is the
    same everywhere.
    """
    _private_dir(out_dir)
    report = out_dir / f"{tier.name}.xml"
    log = out_dir / f"{tier.name}.log"
    cmd = _pytest_command(tier, report, pytest_args)
    child_env = {**env, "COLUMNS": "120", "NO_COLOR": "1"}
    started = time.monotonic()
    with log.open("w", encoding="utf-8") as sink:
        proc = subprocess.Popen(
            cmd,
            cwd=ROOT,
            env=child_env,
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        leaked = False
        try:
            returncode = proc.wait(timeout=timeout)
            # pytest can end by itself while ``tofu`` or a provider process lives on in its
            # group (pytest-timeout ends a run with os._exit, and an out-of-memory kill is
            # SIGKILL). Nothing may still be working on the account when the sweep lists.
            leaked = not _wait_group_gone(proc, proc.pid, LEFTOVER_GRACE)
            if leaked:
                _stop_group(proc)
        except subprocess.TimeoutExpired:
            _stop_group(proc)
            seconds = time.monotonic() - started
            result = TierResult(tier.name, tier.files, 1, round(seconds, 1), log=log.name)
            result.stopped = True
            result.problems.append(
                f"timed out after {round(seconds / 60, 1)} minute(s) and was stopped"
            )
            return result
        except BaseException:
            _stop_group(proc)
            raise
    seconds = time.monotonic() - started
    result = TierResult(tier.name, tier.files, returncode, round(seconds, 1), log=log.name)
    if leaked:
        result.stopped = True
        result.problems.append("a process of the tier was still running after pytest ended")
    if not report.exists():
        # A report directory outside the repository puts the home directory in this path.
        result.problems.append(
            scrub(f"pytest wrote no report (exit {returncode}); see {_display_path(log)}", env)
        )
        return result
    cases = read_junit(report, env)
    result.passed = sum(c.status == "passed" for c in cases)
    result.skipped = sum(c.status == "skipped" for c in cases)
    result.failed = sum(c.status == "failed" for c in cases)
    found = evaluate(tier, cases, allow_skips=allow_skips)
    if returncode not in (0, 1) and not found:
        found.append(f"pytest exited {returncode}")
    result.problems = [scrub(problem, env) for problem in result.problems + found]
    return result


def _settle(seconds: float) -> None:
    time.sleep(seconds)


def _stopped_tier(tier: Tier, exc: BaseException) -> TierResult:
    """A failed result for a tier that raised: the class only, a message can name the account."""
    result = TierResult(tier.name, tier.files, 1, 0.0)
    result.problems.append(f"the tier stopped with {type(exc).__name__}")
    return result


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Kind:
    """One kind of object the sweep lists and drops."""

    label: str
    show: str
    drop: str
    #: ``SHOW`` has no owner column for this kind: ownership is read from its grants.
    owner_from_grants: bool = False


#: Databases first: a role may hold grants on them. External volumes before roles, for the
#: same reason.
_KINDS = (
    _Kind("database", "SHOW DATABASES LIKE '{like}'", "DROP DATABASE IF EXISTS {name}"),
    _Kind(
        "external volume",
        "SHOW EXTERNAL VOLUMES LIKE '{like}'",
        "DROP EXTERNAL VOLUME IF EXISTS {name}",
        owner_from_grants=True,
    ),
    _Kind("role", "SHOW ROLES LIKE '{like}'", "DROP ROLE IF EXISTS {name}"),
    _Kind("warehouse", "SHOW WAREHOUSES LIKE '{like}'", "DROP WAREHOUSE IF EXISTS {name}"),
)


#: Said after the name of a family object the session role does not own.
_NOT_OWNED = "(owned by another role, not dropped)"


@dataclass
class SweepResult:
    family: str
    dropped: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    left: List[str] = field(default_factory=list)
    error: str = ""

    @property
    def clean(self) -> bool:
        return not self.error and not self.left and not self.failed


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _rows(conn: Any, sql: str) -> List[Dict[str, Any]]:
    """The rows of a statement, as dicts keyed by lower-case column name."""
    cur = conn.cursor()
    try:
        cur.execute(sql)
        columns = [str(entry[0]).lower() for entry in cur.description or ()]
        return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
    finally:
        cur.close()


def _owns_by_grant(conn: Any, kind: _Kind, name: str, role: str) -> bool:
    """Whether ``role`` holds OWNERSHIP of the named object, read from its grants."""
    grants = _rows(conn, f"SHOW GRANTS ON {kind.label.upper()} {_quoted(name)}")
    return any(
        str(row.get("privilege") or "").upper() == "OWNERSHIP"
        and str(row.get("grantee_name") or "") == role
        for row in grants
    )


def _family_listing(conn: Any, family: str, role: str, kind: _Kind) -> List[Tuple[str, bool]]:
    """``(name, owned)`` of every object of one kind that carries the family.

    ``owned`` is whether ``role`` owns it.
    """
    rows = _rows(conn, kind.show.format(like=f"{family}%"))
    # ``_`` is a one-character wildcard in LIKE, and LIKE ignores case: the exact prefix, in
    # the exact case, is decided here, so a quoted look-alike in another case is never dropped.
    names = [str(row["name"]) for row in rows if str(row.get("name", "")).startswith(f"{family}_")]
    if kind.owner_from_grants:
        return [(name, _owns_by_grant(conn, kind, name, role)) for name in names]
    owners = {str(row["name"]): str(row.get("owner") or "") for row in rows}
    return [(name, owners[name] == role) for name in names]


def _listing(conn: Any, family: str, role: str, kind: _Kind) -> List[str]:
    """The names of one kind that carry the family and that ``role`` owns: what is dropped."""
    return [name for name, owned in _family_listing(conn, family, role, kind) if owned]


def _session_role(conn: Any) -> str:
    cur = conn.cursor()
    try:
        cur.execute("SELECT CURRENT_ROLE()")
        return str(cur.fetchall()[0][0])
    finally:
        cur.close()


def _drop(conn: Any, kind: _Kind, name: str, result: SweepResult) -> None:
    cur = conn.cursor()
    try:
        cur.execute(kind.drop.format(name=_quoted(name)))
    # An interrupt that reaches a drop is a failed drop: the rest still goes.
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001
        result.failed.append((name, type(exc).__name__))
    else:
        result.dropped.append(name)
    finally:
        cur.close()


def _note(problems: List[str], text: str) -> None:
    if text not in problems:
        problems.append(text)


def _drop_owned(
    conn: Any, family: str, role: str, kind: _Kind, result: SweepResult, problems: List[str]
) -> None:
    """Drop what ``role`` owns of one kind. A kind that cannot be listed is noted, and the
    kinds after it are still swept."""
    try:
        names = _listing(conn, family, role, kind)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - the class only
        _note(problems, f"could not list {kind.label}s ({type(exc).__name__})")
        return
    for name in names:
        _drop(conn, kind, name, result)


def _list_family(
    conn: Any, family: str, role: str, kind: _Kind, result: SweepResult, problems: List[str]
) -> None:
    """Add what is left of one kind to ``result.left``, whoever owns it."""
    try:
        listed = _family_listing(conn, family, role, kind)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - the class only
        _note(problems, f"could not list {kind.label}s ({type(exc).__name__})")
        return
    for name, owned in listed:
        result.left.append(name if owned else f"{kind.label.upper()} {name} {_NOT_OWNED}")


def sweep_family(
    environ: Mapping[str, str],
    family: str,
    *,
    connect: Callable[[Mapping[str, str]], Any] = open_connection,
) -> SweepResult:
    """Drop what carries ``family`` and the session role owns, then list the whole family again.

    A kind that cannot be listed does not stop the others: the sweep does what it can and says
    what it could not, so a rerun is needed only for that kind.
    """
    if not _FAMILY_RE.fullmatch(family):
        raise ValueError(f"refusing to sweep {family!r}: not a gate family")
    result = SweepResult(family)
    try:
        conn = connect(environ)
    except Exception as exc:  # noqa: BLE001 - the class only
        result.error = f"could not sign in to sweep ({type(exc).__name__})"
        return result
    problems: List[str] = []
    try:
        # The sweep drops with this session's authority, whatever the gate checked at its start.
        role, unsafe = check_session_role(conn)
        if unsafe:
            result.error = "; ".join(unsafe) + "; nothing was dropped"
            return result
        for kind in _KINDS:
            _drop_owned(conn, family, role, kind, result, problems)
        # What is left counts the whole family, whoever owns it: an object this role may not
        # drop is still an object the run left behind.
        for kind in _KINDS:
            _list_family(conn, family, role, kind, result, problems)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - the class only
        problems.append(f"the sweep stopped ({type(exc).__name__})")
    finally:
        conn.close()
    result.error = "; ".join(problems)
    return result


# ---------------------------------------------------------------------------
# Report and command line
# ---------------------------------------------------------------------------


def _versions() -> Dict[str, str]:
    versions: Dict[str, str] = {"python": sys.version.split()[0]}
    try:
        from fluid_build import __version__ as forge

        versions["forge"] = str(forge)
    except Exception:  # noqa: BLE001
        # Versions are best effort: one that cannot be read is left out of the report.
        pass
    try:
        import snowflake.connector as connector

        versions["connector"] = str(getattr(connector, "__version__", "unknown"))
    except ImportError:
        # Without the connector the gate stops at preflight; the report just omits it.
        pass
    tofu = shutil.which("tofu")
    if tofu:
        try:
            done = subprocess.run(
                [tofu, "version"], capture_output=True, text=True, timeout=30, check=False
            )
            versions["tofu"] = (done.stdout.splitlines() or ["unknown"])[0]
        except (OSError, subprocess.SubprocessError):
            # A tofu that will not print its version was already found on PATH: leave it out.
            pass
    return versions


def write_report(
    out_dir: Path,
    *,
    run: str,
    facts: Mapping[str, Any],
    results: Sequence[TierResult],
    sweep: Optional[SweepResult],
    allow_skips: bool,
    allow_dirty: bool,
    selected_tiers: Sequence[str],
    all_tiers: Sequence[str],
    pytest_args: Sequence[str],
    verdict: str,
) -> Path:
    _private_dir(out_dir)
    document = {
        "run": run,
        "family": family_for(run),
        "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": facts.get("commit"),
        "dirty": facts.get("dirty"),
        "role": facts.get("role"),
        "versions": _versions(),
        "forge_from_this_checkout": True,  # the gate does not start otherwise
        "selected_tiers": list(selected_tiers),
        "all_tiers": list(all_tiers),
        "pytest_args": [scrub(arg, os.environ) for arg in pytest_args],
        "allow_skips": allow_skips,
        "allow_dirty": allow_dirty,
        "tiers": [asdict(r) for r in results],
        "sweep": asdict(sweep) if sweep else None,
        "verdict": verdict,
    }
    path = out_dir / "report.json"
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _print_failures(out_dir: Path, result: TierResult, environ: Mapping[str, str]) -> None:
    """The failed and skipped tests of a tier, from its JUnit report.

    Only the outcome, the node id, the exception class (for a failure) and the skip reason
    are shown, each passed through ``scrub``; an exception message is never printed.
    """
    try:
        cases = read_junit(out_dir / f"{result.name}.xml", environ)
    except (OSError, ET.ParseError):
        return
    lines = []
    for case in cases:
        if case.status == "failed":
            lines.append(f"FAILED {case.node} ({case.error_type})")
        elif case.status == "skipped":
            lines.append(f"SKIPPED {case.node}: {case.detail or 'no reason given'}")
    for line in lines[:30]:
        _say(f"      {scrub(line, environ)[:300]}")


_DEFAULT_TIER_TIMEOUT = 60.0


def _split_argv(argv: Sequence[str]) -> Tuple[List[str], List[str]]:
    if "--" in argv:
        index = list(argv).index("--")
        return list(argv[:index]), list(argv[index + 1 :])
    return list(argv), []


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        epilog=(
            "Arguments after -- go to pytest for every tier; the run is then reported as partial."
        ),
    )
    parser.add_argument("--list", action="store_true", help="print the tiers and exit")
    parser.add_argument(
        "--tier",
        action="append",
        default=[],
        metavar="NAME",
        help="run only this tier (repeatable); the run is then reported as partial",
    )
    parser.add_argument(
        "--sweep-only",
        metavar="FAMILY",
        help="drop the objects of an earlier run (FLUID_GATE_<six hex digits>) and exit",
    )
    parser.add_argument("--allow-dirty", action="store_true", help="run with uncommitted changes")
    parser.add_argument(
        "--allow-skips",
        action="store_true",
        help="a skipped test does not fail the gate; the run is then reported as partial",
    )
    parser.add_argument("--report-dir", type=Path, help="where the report goes (default: build/)")
    parser.add_argument(
        "--tier-timeout",
        type=float,
        default=_DEFAULT_TIER_TIMEOUT,
        metavar="MINUTES",
        help="stop a tier that runs longer than this and fail it (default: 60)",
    )
    return parser


def _print_tiers(tiers: Sequence[Tier]) -> None:
    _say(f'found by -m "{MARK_EXPRESSION}":')
    for tier in tiers:
        _say(f"{tier.name}:")
        for path in tier.files:
            _say(f"    {path}")
    if EXCLUDED:
        _say("not run:")
        for path, reason in EXCLUDED.items():
            _say(f"    {path}: {reason}")


def _sweep_only(args: argparse.Namespace) -> int:
    """``--sweep-only``: drop the objects of an earlier run, as the role that made them."""
    try:
        family = family_for(args.sweep_only.upper().removeprefix(FAMILY_PREFIX))
    except ValueError as exc:
        _say(exc, file=sys.stderr)
        return 2
    refused = refuse_unsafe_session(os.environ)
    if refused:
        _say("The sweep cannot start:", file=sys.stderr)
        for problem in refused:
            _say(f"  - {scrub(problem, os.environ)}", file=sys.stderr)
        return 2
    # The recovery sweep is not cut short by a closed terminal or a second Ctrl-C either.
    with _signals_ignored():
        swept = sweep_family(os.environ, family)
    _say(_sweep_line(swept))
    if not swept.clean:
        _say(f"rerun the sweep: python scripts/snowflake_live_gate.py --sweep-only {family}")
    return 0 if swept.clean else 3


def _terminate(_signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt


def _install_stop_handlers() -> Dict[int, Any]:
    """Make SIGTERM and SIGHUP (a closed terminal) end the run the way Ctrl-C does: the tier is
    stopped, the sweep runs, the report is written. Returns the handlers to put back.

    A SIGHUP that was ignored when the gate started (``nohup``) stays ignored: that run is meant
    to outlive its terminal.
    """
    installed: Dict[int, Any] = {}
    for number in _STOP_SIGNALS:
        if number == signal.SIGINT:
            continue
        if number == signal.SIGHUP and signal.getsignal(number) == signal.SIG_IGN:
            continue
        installed[number] = signal.signal(number, _terminate)
    return installed


def main(argv: Optional[Sequence[str]] = None) -> int:
    own, pytest_args = _split_argv(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(own)

    if args.sweep_only is not None:
        return _sweep_only(args)

    files, problems = discover()
    if problems or not files:
        _say("The gate found no live test to run:", file=sys.stderr)
        for problem in problems or ["no test carries the integration and snowflake marks"]:
            _say(f"  - {problem}", file=sys.stderr)
        return 2
    tiers = group_tiers(files)
    if args.list:
        _print_tiers(tiers)
        return 0
    known = {tier.name: tier for tier in tiers}
    unknown = [name for name in args.tier if name not in known]
    if unknown:
        _say(f"unknown tier: {', '.join(unknown)} (see --list)", file=sys.stderr)
        return 2
    selected = [known[name] for name in args.tier] if args.tier else tiers

    previous = _install_stop_handlers()
    try:
        return _run_gate(args, tiers, selected, pytest_args)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _partial_reasons(
    args: argparse.Namespace,
    tiers: Sequence[Tier],
    selected: Sequence[Tier],
    pytest_args: Sequence[str],
    facts: Mapping[str, Any],
) -> List[str]:
    """Why this run proves less than the whole gate (empty for a full default run)."""
    reasons = []
    if {t.name for t in selected} != {t.name for t in tiers}:
        reasons.append("tiers " + ", ".join(t.name for t in selected))
    if pytest_args:
        reasons.append("extra pytest arguments")
    if args.allow_skips:
        reasons.append("skips allowed")
    # The report names a commit; a tree that differs from it (or whose state could not be read)
    # proves nothing about that commit, so a run that was let through is never a pass.
    if facts.get("dirty") is not False and args.allow_dirty:
        reasons.append("uncommitted changes" if facts.get("dirty") else "git state unknown")
    return reasons


def _options_line(
    args: argparse.Namespace,
    tiers: Sequence[Tier],
    selected: Sequence[Tier],
    pytest_args: Sequence[str],
) -> str:
    """The non-default options of this run, or an empty string."""
    options = []
    if {t.name for t in selected} != {t.name for t in tiers}:
        options.append("tiers " + ", ".join(t.name for t in selected))
    if pytest_args:
        options.append("pytest arguments " + " ".join(pytest_args))
    if args.allow_skips:
        options.append("skips allowed")
    if args.allow_dirty:
        options.append("dirty tree allowed")
    if args.tier_timeout != _DEFAULT_TIER_TIMEOUT:
        options.append(f"tier timeout {args.tier_timeout:g} minute(s)")
    return "options: " + "; ".join(options) if options else ""


@dataclass
class _Run:
    """What one run of the gate carries from its start to its verdict."""

    args: argparse.Namespace
    tiers: Sequence[Tier]
    selected: Sequence[Tier]
    pytest_args: List[str]
    facts: Mapping[str, Any]
    run: str
    env: Mapping[str, str]
    out_dir: Path

    @property
    def family(self) -> str:
        return family_for(self.run)


@dataclass
class _Outcome:
    """What the tiers did, filled in as they run so that an interrupt cannot lose it."""

    results: List[TierResult] = field(default_factory=list)
    interrupted: bool = False
    #: A tier was stopped: work may still be in flight on the account.
    cut_short: bool = False


@dataclass
class _Verdict:
    sweep: SweepResult
    verdict: str
    reasons: List[str]
    tests_ok: bool


def _begin(
    args: argparse.Namespace,
    tiers: Sequence[Tier],
    selected: Sequence[Tier],
    pytest_args: List[str],
) -> Union[int, _Run]:
    """Check that the run may start and announce it; the exit code when it may not."""
    try:
        problems, facts = preflight(os.environ, allow_dirty=args.allow_dirty)
    except KeyboardInterrupt:
        _say("interrupted before any tier ran", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - the class only: a message can name the account
        problems, facts = [f"the checks before the run failed ({type(exc).__name__})"], {}
    if problems:
        _say("The gate cannot start:", file=sys.stderr)
        for problem in problems:
            _say(f"  - {scrub(problem, os.environ)}", file=sys.stderr)
        return 2

    run = new_run()
    # Resolved here: the tiers run with the repository as their working directory.
    out_dir = (args.report_dir.resolve() if args.report_dir else REPORT_ROOT) / run
    env = run_environment(os.environ, run)
    elsewhere = forge_from_elsewhere(env)
    if elsewhere:
        _say(
            f"The gate cannot start: {' and '.join(elsewhere)} would import fluid_build from "
            "outside this checkout, so the run would test other code",
            file=sys.stderr,
        )
        return 2
    _say(f"Snowflake live gate {run}: {len(selected)} tier(s) as role {facts['role']}")
    _say(f"commit {facts['commit']}{' (dirty)' if facts['dirty'] else ''}")
    options = _options_line(args, tiers, selected, pytest_args)
    if options:
        _say(scrub(options, os.environ))
    _private_dir(out_dir)
    return _Run(args, tiers, selected, pytest_args, facts, run, env, out_dir)


def _print_result(ctx: _Run, result: TierResult) -> None:
    mark = "ok" if result.ok else "FAILED"
    _say(
        f"  {result.name}: {mark}: {result.passed} passed, {result.skipped} skipped, "
        f"{result.failed} failed in {result.seconds:.0f}s"
    )
    for problem in result.problems:
        _say(f"    - {scrub(problem, ctx.env)}")
    if not result.ok:
        _print_failures(ctx.out_dir, result, ctx.env)


def _run_tiers(ctx: _Run, outcome: _Outcome) -> None:
    for tier in ctx.selected:
        _say(f"  {tier.name}: running {len(tier.files)} file(s) ...")
        try:
            result = run_tier(
                tier,
                ctx.env,
                ctx.out_dir,
                allow_skips=ctx.args.allow_skips,
                pytest_args=ctx.pytest_args,
                timeout=ctx.args.tier_timeout * 60,
            )
        except Exception as exc:  # noqa: BLE001 - one tier must not end the run
            result = _stopped_tier(tier, exc)
            outcome.cut_short = True
        outcome.cut_short = outcome.cut_short or result.stopped
        outcome.results.append(result)
        _print_result(ctx, result)


def _conclude(ctx: _Run, outcome: _Outcome) -> _Verdict:
    """Wait for the account to settle, sweep, decide the verdict and write the report."""
    if outcome.interrupted or outcome.cut_short:
        _say(f"waiting {SETTLE_SECONDS:g}s for statements already sent to finish")
        _settle(SETTLE_SECONDS)
    sweep = sweep_family(os.environ, ctx.family)
    _say(_sweep_line(sweep))
    # A run cut short is never a pass: the tiers that did not run count against it.
    tests_ok = (
        bool(outcome.results)
        and all(r.ok for r in outcome.results)
        and len(outcome.results) == len(ctx.selected)
    )
    reasons = _partial_reasons(ctx.args, ctx.tiers, ctx.selected, ctx.pytest_args, ctx.facts)
    if not (tests_ok and sweep.clean):
        verdict = "failed"
    else:
        verdict = "partial" if reasons else "passed"
    report = write_report(
        ctx.out_dir,
        run=ctx.run,
        facts=ctx.facts,
        results=outcome.results,
        sweep=sweep,
        allow_skips=ctx.args.allow_skips,
        allow_dirty=ctx.args.allow_dirty,
        selected_tiers=[t.name for t in ctx.selected],
        all_tiers=[t.name for t in ctx.tiers],
        pytest_args=ctx.pytest_args,
        verdict=verdict,
    )
    _say(f"report: {scrub(_display_path(report), os.environ)}")
    return _Verdict(sweep, verdict, reasons, tests_ok)


def _finish(ctx: _Run, outcome: _Outcome, done: _Verdict) -> int:
    """Say how the run ended and return its exit code."""
    if outcome.interrupted:
        _say(f"Snowflake live gate {ctx.run}: interrupted, {done.verdict}")
    else:
        detail = f" ({'; '.join(done.reasons)})" if done.verdict == "partial" else ""
        _say(f"Snowflake live gate {ctx.run}: {done.verdict}{detail}")
    if outcome.interrupted or not done.sweep.clean:
        _say(f"rerun the sweep: python scripts/snowflake_live_gate.py --sweep-only {ctx.family}")
    # Objects left behind come first: they need an action whatever else happened.
    if not done.sweep.clean:
        return 3
    if outcome.interrupted:
        return 130
    return 0 if done.tests_ok else 1


def _run_gate(
    args: argparse.Namespace,
    tiers: Sequence[Tier],
    selected: Sequence[Tier],
    pytest_args: List[str],
) -> int:
    begun = _begin(args, tiers, selected, pytest_args)
    if isinstance(begun, int):
        return begun
    outcome = _Outcome()
    try:
        _run_tiers(begun, outcome)
    except KeyboardInterrupt:
        outcome.interrupted = True
    finally:
        # Nothing ends the sweep and the report early: a second Ctrl-C or a closed terminal
        # would leave objects behind that nobody listed.
        with _signals_ignored():
            done = _conclude(begun, outcome)
    return _finish(begun, outcome, done)


def _sweep_line(sweep: SweepResult) -> str:
    parts = [f"sweep of {sweep.family}: dropped {len(sweep.dropped)}"]
    if sweep.failed:
        parts.append(
            "could not drop " + ", ".join(f"{name} ({error})" for name, error in sweep.failed)
        )
    if sweep.left:
        parts.append(f"{len(sweep.left)} left: " + ", ".join(sweep.left))
    if any(entry.endswith(_NOT_OWNED) for entry in sweep.left):
        parts.append(
            f"run --sweep-only {sweep.family} as the role that made the objects to drop them"
        )
    if sweep.error:
        parts.append(sweep.error)
    if sweep.clean:
        parts.append("nothing left")
    return "; ".join(parts)


if __name__ == "__main__":
    sys.exit(main())
