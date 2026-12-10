# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile``, its private release and ``fluid privacy-audit`` need no network.

A library's membership table is profiled, released under differential privacy and audited with
every socket path of the process blocked. The commands are the real ones, run through the real
entry point, on the real statistics backend. Each run must exit as it should, write its files and
leave the guard with no connection attempt.

The control tests plant a network call on each command's path and show that the guard sees it,
so a pass above means the commands stayed local and not that the guard was asleep.

What the guard cannot see: it patches Python's ``socket`` module, so a native library that opens
its own socket, or a child process, is outside it. The private release and the audit start no
child process here (the consumer queries do, and this test asks for none).
"""

from __future__ import annotations

import csv
import importlib.metadata
import json
import random
import socket
from pathlib import Path
from typing import Any, Callable, Iterator, List

import pytest

from fluid_build.cli import main
from fluid_build.profiler import sources
from fluid_build.profiler.audit import checks

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")
pytest.importorskip("duckdb")

CONTRACT = """\
fluidVersion: "0.7.7"
kind: DataProduct
id: library.memberships
name: Library memberships
exposes:
  - exposeId: memberships
    kind: table
    binding: {platform: local, format: csv, location: {path: out/memberships.csv}}
    contract:
      schema:
        - {name: member_id, type: INT, required: true}
        - {name: plan, type: "enum('adult','child','senior')", required: true}
        - name: monthly_fee
          type: "decimal(6,2)"
          required: true
          validationRules:
            - {type: range, constraint: "between 0 and 50"}
        - {name: branch, type: string}
"""

# The request of a private release: one level histogram and one fee histogram. Two categorical
# columns would ask for a choice of marginals, which needs the optional privacy extra.
REQUEST = """\
"_schemaURL": "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-0-0/FluxProfileRequest.json"
"contract":
  "digest": "{digest}"
"encoding":
  "fractionalBits": 16
  "rounding": "floor"
"tables":
  "memberships":
    "columns":
      "member_id":
        "domain": "number"
        "metrics": ["count", "distinctCount", "max", "min", "nullCount"]
      "monthly_fee":
        "domain": "number"
        "metrics": ["count", "max", "min", "nullCount", "sum"]
        "statistics": ["mean/1", "marginalHistogram/1"]
      "plan":
        "domain": "category"
        "metrics": ["count", "distinctCount", "nullCount"]
        "statistics": ["levelHistogram/1", "support/1"]
    "rowCount": true
"""

HEADER = ["member_id", "plan", "monthly_fee", "branch"]
BASE_FEE = {"adult": 10, "child": 3, "senior": 5}
MEMBERS = 300
SYNTHETIC_MEMBERS = 1200
HOLDOUT_MEMBERS = 100

BAD_ADDRESS = ("198.51.100.7", 9)


class NetworkAttempted(AssertionError):
    """A command reached for the network."""


class Guard:
    """Every connection attempt, by the name of the socket call that made it."""

    def __init__(self) -> None:
        self.attempts: List[str] = []

    def refuse(self, name: str) -> Callable[..., Any]:
        def blocked(*_args: Any, **_kwargs: Any) -> Any:
            self.attempts.append(name)
            raise NetworkAttempted(f"network access attempted: socket {name}")

        return blocked


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[Guard]:
    """Block every way a process opens a connection; nothing is allowed, loopback included."""
    seen = Guard()
    for owner, name in (
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket.socket, "sendto"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
        (socket, "gethostbyname"),
        (socket, "gethostbyname_ex"),
    ):
        monkeypatch.setattr(owner, name, seen.refuse(name))
    yield seen


def no_attempts(seen: Guard) -> None:
    assert seen.attempts == [], f"the command reached for the network: {seen.attempts}"


def write_members(path: Path, count: int, first: int, seed: int) -> None:
    rng = random.Random(seed)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        for number in range(first, first + count):
            plan = rng.choice(sorted(BASE_FEE))
            fee = BASE_FEE[plan] + rng.random()
            writer.writerow([number, plan, f"{fee:.2f}", rng.choice(["north", "south", "east"])])


def need_current_statistics() -> None:
    """The request digest is formed as the pinned statistics release forms it."""
    found = tuple(int(part) for part in importlib.metadata.version("flux-stats").split(".")[:2])
    if found < (0, 16):
        pytest.skip("needs flux-stats 0.16 or later")


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "library.fluid.yaml").write_text(CONTRACT, encoding="utf-8")
    write_members(tmp_path / "memberships.csv", MEMBERS, 1, seed=1)
    write_members(tmp_path / "synthetic.csv", SYNTHETIC_MEMBERS, 10_000, seed=2)
    write_members(tmp_path / "holdout.csv", HOLDOUT_MEMBERS, 20_000, seed=3)
    return tmp_path


@pytest.fixture
def request_file(workspace: Path) -> str:
    need_current_statistics()
    from fluid_build.profiler import _stats

    digest = _stats.load_backend().contract_digest(CONTRACT, name="library.fluid.yaml")
    (workspace / "library.profile-request.yml").write_text(
        REQUEST.replace("{digest}", digest), encoding="utf-8"
    )
    return "library.profile-request.yml"


def profile_argv() -> List[str]:
    return [
        "profile",
        "library.fluid.yaml",
        "--source",
        "memberships.csv",
        "--allow-non-dp-release",
    ]


def release_argv(request: str) -> List[str]:
    return [
        "profile",
        "library.fluid.yaml",
        "--request",
        request,
        "--source",
        "memberships.csv",
        "--privacy-unit",
        "memberships",
        "--unit-key",
        "member_id",
        "--max-rows-per-unit",
        "1",
        "--rho",
        "1",
        "--release-record",
        "release.record.json",
        "--out",
        "release.profile.json",
    ]


def audit_argv(*more: str) -> List[str]:
    return [
        "privacy-audit",
        "library.fluid.yaml",
        "--source",
        "memberships.csv",
        "--synthetic",
        "synthetic.csv",
        "--holdout",
        "holdout.csv",
        *more,
    ]


def plant_in(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
    """Make *owner.name* open a connection first, as a stray call on the command's path would."""
    real = getattr(owner, name)

    def reaching_out(*args: Any, **kwargs: Any) -> Any:
        try:
            socket.create_connection(BAD_ADDRESS, timeout=1)
        except NetworkAttempted:
            pass  # a command may swallow the refusal; the guard has still recorded it
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, reaching_out)


# ---- the commands, with the network blocked -----------------------------------------------------


def test_the_profile_of_a_library_needs_no_network(workspace: Path, guard: Guard) -> None:
    assert main(profile_argv()) == 0
    document = json.loads((workspace / "memberships.profile.json").read_text(encoding="utf-8"))
    assert document
    no_attempts(guard)


def test_the_private_release_of_a_library_needs_no_network(
    workspace: Path, request_file: str, guard: Guard
) -> None:
    assert main(release_argv(request_file)) == 0
    assert json.loads((workspace / "release.profile.json").read_text(encoding="utf-8"))
    assert json.loads((workspace / "release.record.json").read_text(encoding="utf-8"))
    no_attempts(guard)


def test_the_privacy_audit_of_a_library_needs_no_network(workspace: Path, guard: Guard) -> None:
    assert main(audit_argv()) in (0, 3)  # 3: a small table leaves the verdict inconclusive
    entries = json.loads((workspace / "memberships.privacy-audit.json").read_text(encoding="utf-8"))
    assert {each["name"] for each in entries} == {"exact-match", "nearest-record"}
    no_attempts(guard)


def test_the_membership_check_of_the_audit_needs_no_network(workspace: Path, guard: Guard) -> None:
    pytest.importorskip("syntheval")
    pytest.importorskip("lightgbm")
    # The holdout is larger than the training table, as the check expects.
    write_members(workspace / "holdout.csv", 3 * MEMBERS, 20_000, seed=3)
    assert main(audit_argv("--membership")) in (0, 2)
    assert (workspace / "memberships.privacy-audit.json").exists()
    no_attempts(guard)


# ---- the guard bites ----------------------------------------------------------------------------


def test_the_guard_sees_a_connection_planted_in_the_profile(
    workspace: Path, guard: Guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant_in(monkeypatch, sources, "read_columns")
    main(profile_argv())
    assert guard.attempts
    with pytest.raises(AssertionError, match="reached for the network"):
        no_attempts(guard)


def test_the_guard_sees_a_connection_planted_in_the_private_release(
    workspace: Path, request_file: str, guard: Guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant_in(monkeypatch, sources, "read_columns")
    main(release_argv(request_file))
    assert guard.attempts
    with pytest.raises(AssertionError, match="reached for the network"):
        no_attempts(guard)


def test_the_guard_sees_a_connection_planted_in_the_audit(
    workspace: Path, guard: Guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant_in(monkeypatch, checks, "prepare_table")
    main(audit_argv())
    assert guard.attempts
    with pytest.raises(AssertionError, match="reached for the network"):
        no_attempts(guard)


def test_the_guard_stops_every_way_of_opening_a_connection(guard: Guard) -> None:
    probe = socket.socket()
    try:
        for attempt in (
            lambda: probe.connect(("127.0.0.1", 9)),
            lambda: probe.connect_ex(("127.0.0.1", 9)),
            lambda: probe.sendto(b"x", ("127.0.0.1", 9)),
            lambda: socket.create_connection(("127.0.0.1", 9)),
            lambda: socket.getaddrinfo("localhost", 80),
            lambda: socket.gethostbyname("localhost"),
        ):
            with pytest.raises(NetworkAttempted):
                attempt()
    finally:
        probe.close()
    assert len(guard.attempts) == 6
