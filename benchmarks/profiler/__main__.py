# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``python -m benchmarks.profiler``: time ``fluid profile`` on generated tables.

Run it from the repository root, so the checkout is the only source of code on the path.

    python -m benchmarks.profiler run --work WORK --out head.json [--preset audit|smoke]
        [--repeat N] [--case REGEX ...] [--fluid PATH] [--no-floor]
    python -m benchmarks.profiler compare --base base.json [--base ...] --head head.json [--head ...]
        [--summary FILE]
    python -m benchmarks.profiler reference --head head.json
    python -m benchmarks.profiler data --work WORK [--preset audit|smoke]

``run`` writes the preset's tables under WORK once (deterministic, DuckDB, in a child process so
this one stays small: on Linux a spawned child's peak memory starts at its parent's) and reuses
them, runs
every case REPEAT times, each in a fresh ``fluid`` process, then the DuckDB floor. ``--fluid``
times another install, such as a base revision's environment, on the same tables.

``data`` writes the tables only. ``compare`` needs at least two runs of a case on each side; it
holds each case of the head to the base, by the rule of
``scripts/cli_timing_gate.py``: the head's median wall time and peak memory may be 10 % above the
base's, or as much as the base's own spread when that is larger. A case the base ran and the
head did not, or that failed on the head, fails. Exit 0 every case within its allowance, 1 not.

``reference`` prints the head beside the numbers in ``reference.json``, taken on one machine:
a ratio there reads only on similar hardware.

Exit 2: an input this command cannot read.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import signal
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from benchmarks.profiler import run as bench

MIN_RUNS = 2


def _gate_module():
    """``scripts/cli_timing_gate.py``, loaded from the checkout (``scripts`` is no package)."""
    path = bench.REPO / "scripts" / "cli_timing_gate.py"
    spec = importlib.util.spec_from_file_location("_cli_timing_gate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"cannot read {path}: {exc}\n")
        raise SystemExit(2)
    if document.get("format") != bench.FORMAT:
        sys.stderr.write(f"{path} is not a {bench.FORMAT} document\n")
        raise SystemExit(2)
    return document


def merge(documents: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """One results document holding every run of every case of *documents*, cases in first order.

    Rounds run alternately (base, head, head, base) land in separate files; their runs pool here.
    """
    cases: Dict[str, Dict[str, Any]] = {}
    for document in documents:
        for case in document["cases"]:
            held = cases.setdefault(case["name"], {**case, "runs": []})
            held["runs"] = held["runs"] + list(case["runs"])
    return {"format": bench.FORMAT, "cases": list(cases.values())}


def compare(
    base: Dict[str, Any], head: Dict[str, Any], *, max_slowdown: float
) -> Tuple[bool, List[str]]:
    """``(passed, markdown lines)``: every case's wall time and peak memory, head against base."""
    gate = _gate_module()
    heads = {c["name"]: c for c in head["cases"]}
    lines = [
        "| case | base | head | change | allowed | runs | verdict |",
        "|---|--:|--:|--:|--:|--:|---|",
    ]
    if not base["cases"]:
        return False, lines + ["| | | | | | | FAIL: the base holds no case |"]
    passed = True
    judged = 0
    for case in base["cases"]:
        name = case["name"]
        base_ok = [r for r in case["runs"] if bench.passed(r)]
        other = heads.get(name)
        head_ok = [r for r in (other or {}).get("runs", []) if bench.passed(r)]
        if not base_ok:
            lines.append(f"| {name} | | | | | | skipped: the base failed every run |")
            continue
        if not head_ok:
            passed = False
            lines.append(f"| {name} | | | | | 0 | FAIL: no run of the head exited 0 |")
            continue
        for what, key, unit, scale in (
            ("wall", "wall_s", "s", 1.0),
            ("peak", "peak_mib", "MiB", 1.0),
        ):
            ok, row = gate.judge(
                f"{name} {what}",
                [r[key] for r in base_ok],
                [r[key] for r in head_ok],
                max_slowdown=max_slowdown,
                min_samples=MIN_RUNS,
                unit=unit,
                scale=scale,
            )
            passed = passed and ok
            lines.append(row)
            judged += 1
    if not judged:
        passed = False
        lines.append("| | | | | | | FAIL: no case of the base ran, so nothing was compared |")
    return passed, lines


def reference(head: Dict[str, Any]) -> List[str]:
    """The head's medians beside ``reference.json``: base over head, so 20x reads as faster."""
    ref = json.loads((bench.HERE / "reference.json").read_text(encoding="utf-8"))
    lines = [
        f"Reference: {ref['taken_on']}",
        "",
        "| case | metric | reference | head | reference / head |",
        "|---|---|--:|--:|--:|",
    ]
    for case in head["cases"]:
        known = ref["cases"].get(case["name"])
        summary = case.get("summary", {})
        if not known:
            continue
        for key, value in known.items():
            mine = summary.get(key)
            if mine:
                lines.append(f"| {case['name']} | {key} | {value} | {mine} | {value / mine:.1f}x |")
    for row in head.get("floor", {}).get("runs", []):
        lines.append(
            f"| floor {head['floor']['table']} | {row['what']}, {row['threads']} threads | | "
            f"{row['best_s']} | |"
        )
    return lines


def _terminated(signum: int, frame: Any) -> None:
    raise SystemExit(128 + signum)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m benchmarks.profiler")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="generate the tables once and time every case")
    p_run.add_argument("--work", required=True, help="folder for the tables and the profiles")
    p_run.add_argument("--out", required=True, help="the results document to write")
    p_run.add_argument("--preset", choices=sorted(bench.PRESETS), default="audit")
    p_run.add_argument("--repeat", type=int, default=1)
    p_run.add_argument("--case", action="append", help="run only cases matching this regex")
    p_run.add_argument("--fluid", help="the fluid executable to time (default: this install's)")
    p_run.add_argument("--no-floor", action="store_true", help="skip the DuckDB floor")
    p_run.add_argument("--timeout", type=float, default=1800.0, help="seconds per run")
    p_data = sub.add_parser("data", help="write the preset's tables under --work, and nothing else")
    p_data.add_argument("--work", required=True)
    p_data.add_argument("--preset", choices=sorted(bench.PRESETS), default="audit")
    p_cmp = sub.add_parser("compare", help="hold the head's cases to the base's")
    p_cmp.add_argument("--base", required=True, action="append", help="repeatable: runs pool")
    p_cmp.add_argument("--head", required=True, action="append", help="repeatable: runs pool")
    p_cmp.add_argument("--max-slowdown", type=float, default=0.10)
    p_cmp.add_argument("--summary", help="append the table to this file (GITHUB_STEP_SUMMARY)")
    p_ref = sub.add_parser("reference", help="the head beside reference.json")
    p_ref.add_argument("--head", required=True)
    args = parser.parse_args(argv)

    if args.command == "run":
        # SIGTERM as an interrupt, so a run stopped by it stops its fluid child too.
        signal.signal(signal.SIGTERM, _terminated)
        if args.repeat < 1:
            parser.error("--repeat must be 1 or more")
        results = bench.run(
            work=Path(args.work),
            preset=args.preset,
            repeat=args.repeat,
            fluid=[args.fluid] if args.fluid else None,
            only=args.case,
            with_floor=not args.no_floor,
            timeout=args.timeout,
        )
        Path(args.out).write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
        failed = [c["name"] for c in results["cases"] if c["summary"].get("ok", 0) < len(c["runs"])]
        if failed:
            sys.stderr.write("failed runs: " + ", ".join(failed) + "\n")
            return 1
        return 0
    if args.command == "data":
        bench.prepare(Path(args.work), args.preset)
        return 0
    if args.command == "compare":
        passed, lines = compare(
            merge([_load(p) for p in args.base]),
            merge([_load(p) for p in args.head]),
            max_slowdown=args.max_slowdown,
        )
        text = "\n".join(lines) + "\n"
        sys.stdout.write(text)
        if args.summary:
            with open(args.summary, "a", encoding="utf-8") as handle:
                handle.write("## fluid profile benchmark, head against base\n\n" + text + "\n")
        return 0 if passed else 1
    sys.stdout.write("\n".join(reference(_load(args.head))) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
