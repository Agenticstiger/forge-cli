# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Fail a CI lane that went green while proving nothing.

Emulator-backed tests skip themselves when their emulator is unreachable —
deliberately, so the suite stays runnable on a laptop without Docker and on a
fork PR with no secrets. The cost of that design is a lane that exits 0 having
skipped everything it advertises.

That is not hypothetical. ``integration-emulated-heavy.yml`` selected 54 tests
by marker, provisioned an emulator for 3 of them, and reported success for
fourteen months. This script closes that hole: each ``--require`` names an area
the lane provisioned, and the lane fails unless that area actually ran.

    python scripts/ci/assert_lane_coverage.py report.xml \\
      --require "GCP emulators=tests/iac/test_iac_gcp_emulator_e2e.py" \\
      --require "BigQuery=tests/providers/test_bigquery_emulated_happy_path.py"

A pass is a testcase with no ``skipped``/``failure``/``error`` child. xfail is
recorded as a skip by pytest's JUnit writer, so an area whose only outcome is a
documented xfail counts as not covered — which is the honest reading.

``--require`` is satisfied by one passing test in a file. ``--no-skips`` asks more: no test
of the report may be skipped, so a lane cannot stay green on the tests that still run. A skip
that is expected is named with ``--allow-skip "WHAT=REASON"``, where WHAT is a test file or
``file::test`` and REASON says what would have to change for the test to run. An entry that
matches no skip fails the lane too, so the list only holds what is still true. An xfail is not
a skip under this rule: the test ran. A skip for an unreachable provider registry fails the
lane whatever the list says.
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def normalise(value: str) -> str:
    """Reduce a path, a needle or a dotted module to one comparable form.

    pytest's JUnit writer does not always set ``@file``; with only
    ``@classname`` the identifier is the dotted module
    (``tests.providers.test_x``, or ``tests.providers.test_x.TestClass``),
    which carries no ``.py``. Comparing that against a ``--require`` needle
    written as a real path missed every time — the guard reported an area as
    uncovered while its tests were passing. Both sides go through here.
    """
    return value.removesuffix(".py").replace(".", "/")


def _covers(needle: str, source: str) -> bool:
    """True when ``source`` is the file ``needle`` names, or a test inside it.

    Deliberately anchored rather than a substring test. A substring test is
    satisfied by any path that merely EXTENDS the needle, so a file named
    ``..._happy_path_stub.py`` would mark ``..._happy_path.py``'s area covered
    while its emulator sat dead — the exact silent-green this script exists to
    prevent. The only legitimate extension is pytest's class suffix, which
    ``normalise`` renders as a ``/``-separated segment.
    """
    return source == needle or source.startswith(needle + "/")


def passed_files(report: Path) -> list[str]:
    """Return a normalised source identifier for every passing testcase."""
    root = ET.parse(report).getroot()
    out: list[str] = []
    for case in root.iter("testcase"):
        if any(case.find(tag) is not None for tag in ("skipped", "failure", "error")):
            continue
        out.append(normalise(case.get("file") or case.get("classname", "")))
    return out


# What tests/_infrastructure/tofu_report.py says when it skips for the registry.
_OUTAGE = "could not reach the provider registry"


def skipped_cases(report: Path) -> list[tuple[str, str, str]]:
    """The skipped testcases, as (normalised source, test name, message). No xfail."""
    out: list[tuple[str, str, str]] = []
    for case in ET.parse(report).getroot().iter("testcase"):
        skip = case.find("skipped")
        if skip is None or skip.get("type") == "pytest.xfail":
            continue
        name = case.get("name", "?")
        # A module that skips while it is collected has no classname, only its name.
        source = normalise(case.get("file") or case.get("classname") or name)
        out.append((source, name, skip.get("message") or ""))
    return out


def _listed(entry: str, source: str, name: str) -> bool:
    """True when the ``--allow-skip`` entry ``file`` or ``file::test`` names this testcase."""
    path, _, test = entry.partition("::")
    if not _covers(normalise(path), source):
        return False
    return not test or name == test or name.startswith(test + "[")


def check_skips(report: Path, allowed: dict[str, str]) -> bool:
    """Print what was skipped and why. False when the lane has to fail for it."""
    used: set[str] = set()
    unlisted: list[str] = []
    outage = False
    for source, name, message in skipped_cases(report):
        hits = [entry for entry in allowed if _listed(entry, source, name)]
        used.update(hits)
        if _OUTAGE in message:
            outage = True
        elif hits:
            continue
        unlisted.append(f"{source}::{name}: {message[:300]}")
    for entry in sorted(used):
        print(f"  SKIP {entry}: {allowed[entry]}")
    for line in unlisted:
        print(f"::error::skipped, so not proven: {line}")
    if outage:
        print(
            "::error::tofu could not reach the provider registry, so the run proved nothing "
            "there. Run the job again."
        )
    stale = sorted(set(allowed) - used)
    for entry in stale:
        print(f"::error::nothing was skipped for --allow-skip {entry!r}: take it off the list")
    return not unlisted and not stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="pytest --junitxml output")
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="LABEL=PATH_SUBSTRING",
        help="an area that must contribute at least one passing test",
    )
    parser.add_argument(
        "--no-skips",
        action="store_true",
        help="fail when any test of the report was skipped and no --allow-skip names it",
    )
    parser.add_argument(
        "--allow-skip",
        action="append",
        default=[],
        metavar="WHAT=REASON",
        help="a test file or file::test that may be skipped, and what it would take to run it",
    )
    args = parser.parse_args(argv)

    allowed: dict[str, str] = {}
    for entry in args.allow_skip:
        what, _, reason = entry.partition("=")
        if not what or not reason.strip() or not args.no_skips:
            print(f"::error::--allow-skip {entry!r}: want WHAT=REASON, together with --no-skips")
            return 2
        allowed[what] = reason

    if not args.report.exists():
        print(f"::error::no JUnit report at {args.report} — did pytest run?")
        return 1

    files = passed_files(args.report)
    print(f"{len(files)} passing tests in {args.report}")

    missing = []
    for requirement in args.require:
        label, _, needle = requirement.partition("=")
        if not needle:
            print(f"::error::malformed --require {requirement!r}; want LABEL=PATH")
            return 2
        hits = sum(1 for f in files if _covers(normalise(needle), f))
        if hits:
            print(f"  OK   {label}: {hits} passing")
        else:
            print(f"  MISS {label}: 0 passing (looked for {needle})")
            missing.append(label)

    skips_ok = not args.no_skips or check_skips(args.report, allowed)

    if missing:
        # Print what was actually seen — a needle that no longer matches any
        # test is a guard bug, and it must be told apart from a dead emulator.
        print("passing tests came from:")
        for source in sorted(set(files)):
            print(f"    {source}")
        print(
            "::error::this lane reported success without exercising: "
            + ", ".join(missing)
            + ". Its emulator did not start, or its tests skipped themselves."
        )
        return 1

    return 0 if skips_ok else 1


if __name__ == "__main__":
    sys.exit(main())
