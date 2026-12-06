#!/usr/bin/env python3
# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Fail a pull request that makes a timed ``fluid`` command slower than its base revision.

The ``CLI timing`` workflow times each command on a base tree and on the head tree, alternating
them, and keeps one pyperf suite file per tree; it also times ``fluid profile`` a few rounds per
tree (wall seconds and peak memory in ``time-<tree>-<round>.txt``, "<wall> <KiB>"). This script
reads those files and holds the head to the base.

The allowance is a share of what was measured on the base, never a machine constant: a case may
be at most ``--max-slowdown`` (10 %) slower than the base, or as much as the base's own spread
(its 10th to 90th percentile range over its median), whichever is larger, so a noisy case on a
shared runner does not fail on noise. The comparison is of medians, so one slow outlier cannot
fail a pull request. A case with too few samples, or present on the base and missing on the
head, fails: a gate that reads nothing must not pass.

Exit status: 0 every case within its allowance, 1 a case slower than its allowance or missing.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import statistics
import sys
from typing import Dict, List, Optional, Sequence, Tuple

MAX_SLOWDOWN = 0.10
MIN_COMMAND_SAMPLES = 5
MIN_ROUNDS = 2


def load_suite(path: str) -> Dict[str, List[float]]:
    """``{benchmark name: every measured value in seconds}`` of a pyperf suite file."""
    with open(path, encoding="utf-8") as handle:
        suite = json.load(handle)
    out: Dict[str, List[float]] = {}
    for bench in suite.get("benchmarks", []):
        name = (bench.get("metadata") or {}).get("name") or (suite.get("metadata") or {}).get(
            "name"
        )
        if not name:
            continue
        for run in bench.get("runs", []):
            out.setdefault(name, []).extend(float(v) for v in run.get("values", []))
    return out


def load_rounds(folder: str, tree: str) -> Tuple[List[float], List[float]]:
    """``(wall seconds, peak KiB)`` of each ``time-<tree>-<round>.txt`` in ``folder``."""
    walls: List[float] = []
    peaks: List[float] = []
    for path in sorted(glob.glob(os.path.join(folder, f"time-{tree}-*.txt"))):
        with open(path, encoding="utf-8") as handle:
            fields = handle.read().split()
        if len(fields) >= 2:
            walls.append(float(fields[0]))
            peaks.append(float(fields[1]))
    return walls, peaks


def _percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def judge(
    name: str,
    base: Sequence[float],
    head: Sequence[float],
    *,
    max_slowdown: float = MAX_SLOWDOWN,
    min_samples: int = MIN_COMMAND_SAMPLES,
    unit: str = "ms",
    scale: float = 1000.0,
) -> Tuple[bool, str]:
    """``(passed, table row)`` for one case."""
    if any(not (math.isfinite(v) and v > 0) for v in (*base, *head)):
        return (
            False,
            f"| {name} | {len(base)} | {len(head)} | | | | FAIL: a sample is not a positive number |",
        )
    if len(base) < min_samples or len(head) < min_samples:
        row = f"| {name} | {len(base)} | {len(head)} | | | | FAIL: too few samples |"
        return False, row
    base_median = statistics.median(base)
    head_median = statistics.median(head)
    if base_median <= 0:
        return (
            False,
            f"| {name} | {len(base)} | {len(head)} | | | | FAIL: the base measured nothing |",
        )
    slowdown = head_median / base_median - 1.0
    noise = (_percentile(base, 0.9) - _percentile(base, 0.1)) / base_median
    allowed = max(max_slowdown, min(noise, 2 * max_slowdown))  # a few rounds cannot excuse more
    slower = slowdown > allowed
    verdict = "FAIL" if slower else "ok"
    row = (
        f"| {name} | {base_median * scale:.1f} {unit} | {head_median * scale:.1f} {unit} "
        f"| {slowdown:+.1%} | {allowed:.1%} | {len(head)} | {verdict} |"
    )
    return not slower, row


def gate(
    base_suite: Optional[str],
    head_suite: Optional[str],
    profile_dir: Optional[str],
    max_slowdown: float = MAX_SLOWDOWN,
) -> Tuple[bool, List[str]]:
    """Judge every case; return ``(all passed, markdown lines)``."""
    header = [
        "| case | base | head | change | allowed | samples | verdict |",
        "|---|--:|--:|--:|--:|--:|---|",
    ]
    rows: List[str] = []
    passed = True
    if base_suite and head_suite:
        base, head = load_suite(base_suite), load_suite(head_suite)
        for name in sorted(base):
            if name not in head:
                rows.append(
                    f"| {name} | {len(base[name])} | 0 | | | | FAIL: not measured on the head |"
                )
                passed = False
                continue
            ok, row = judge(name, base[name], head[name], max_slowdown=max_slowdown)
            rows.append(row)
            passed &= ok
        if not base:
            rows.append("| (no command measured on the base) | | | | | | FAIL |")
            passed = False
    if profile_dir:
        base_wall, base_peak = load_rounds(profile_dir, "base")
        head_wall, head_peak = load_rounds(profile_dir, "head")
        for name, b, h, unit, scale in (
            ("profile wall", base_wall, head_wall, "s", 1.0),
            ("profile peak memory", base_peak, head_peak, "MiB", 1 / 1024),
        ):
            ok, row = judge(
                name,
                b,
                h,
                max_slowdown=max_slowdown,
                min_samples=MIN_ROUNDS,
                unit=unit,
                scale=scale,
            )
            rows.append(row)
            passed &= ok
    return passed, header + rows


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="pyperf suite file of the base tree")
    parser.add_argument("--head", help="pyperf suite file of the head tree")
    parser.add_argument("--profile-dir", help="folder with time-base-N.txt and time-head-N.txt")
    parser.add_argument("--max-slowdown", type=float, default=MAX_SLOWDOWN)
    parser.add_argument("--summary", help="append the table to this file (GITHUB_STEP_SUMMARY)")
    args = parser.parse_args(argv)
    if bool(args.base) != bool(args.head) or not (args.base or args.profile_dir):
        parser.error(
            "give --base and --head together, and or --profile-dir: nothing to read must not pass"
        )
    passed, lines = gate(args.base, args.head, args.profile_dir, args.max_slowdown)
    title = "## CLI timing gate: " + (
        "within the allowance" if passed else "a command is slower than its allowance"
    )
    note = (
        f"A case may be {args.max_slowdown:.0%} slower than the base, or as slow as the base's own "
        "spread when that is larger."
    )
    text = "\n".join([title, "", note, "", *lines, ""])
    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
