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

``--require`` is satisfied by one passing test in a file. ``--no-skips PATH`` asks more of
a file whose every test is a claim of its own: none of them may be skipped, so a module
cannot stay green on the one test that still runs.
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


def skipped_cases(report: Path, needle: str) -> tuple[int, list[str]]:
    """How many testcases ``needle`` has in the report, and the names of the skipped ones."""
    wanted = normalise(needle)
    cases = [
        case
        for case in ET.parse(report).getroot().iter("testcase")
        if _covers(wanted, normalise(case.get("file") or case.get("classname", "")))
    ]
    return len(cases), [c.get("name", "?") for c in cases if c.find("skipped") is not None]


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
        action="append",
        default=[],
        metavar="PATH",
        help="a test file none of whose tests may be skipped",
    )
    args = parser.parse_args(argv)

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

    for path in args.no_skips:
        total, skipped = skipped_cases(args.report, path)
        if not total or skipped:
            what = ", ".join(skipped) if skipped else "no test of it is in the report"
            print(f"::error::{path}: nothing may be skipped there: {what}")
            return 1
        print(f"  OK   {path}: {total} ran, none skipped")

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

    return 0


if __name__ == "__main__":
    sys.exit(main())
