#!/usr/bin/env python3
# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which tests one shard of a CI test leg runs.

Each Python version of the test matrix runs the suite as three shards in three jobs:
``first`` runs the directories listed in ``FIRST_SHARD_DIRS``, ``second`` those in
``SECOND_SHARD_DIRS``, and ``rest`` runs everything else under ``tests/``. ``rest`` is written
as "all of ``tests/`` except the directories the other two run", so a test directory added
later lands in ``rest`` without anyone editing a list, and a test cannot fall out of every
shard or run in two. ``tests/test_ci_test_shards.py`` checks that by collecting the shards and
the whole tree and comparing the node ids.

    python scripts/ci_test_shard.py first|second|rest

prints the path and ``--ignore`` arguments for pytest, one per line, for the workflow to
read into an array. The workflow adds the runner options (``-n auto --dist loadscope`` and
the junit file) itself.

Why directories and not a duration file or a hash of the file name: the suite spends its
time evenly (no file is above 4.5% of the total, and the top ten are under a quarter), so
fixed lists of directories split it evenly enough, need no
stored timings that go stale, collects only its own tests in a shard that lists directories,
and does not depend on test order, which pytest-randomly shuffles on every run. The list was
drawn from per-file test durations of a full run; when one shard has grown well past the
other (a run lists each shard job's duration), move a directory between them here.
The method is that of pytest-split and pytest-shard (a partition of the collected tests by a
stable rule) with the rule reduced to the directory a test lives in.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent

#: The shards, in the order the workflow's matrix lists them.
SHARDS = ("first", "second", "rest")

#: The directories of ``tests/`` the ``first`` shard runs.
FIRST_SHARD_DIRS = (
    "fluid_sql",
    "fragments",
    "iac",
    "profiler",
    "streaming",
)

#: The directories the ``second`` shard runs. Everything that neither list names is ``rest``.
SECOND_SHARD_DIRS = (
    "build_runners",
    "cli",
    "output_ports",
    "providers",
)

#: What no shard of the parallel run takes: the perf budgets run on their own, serially, and
#: the import-cycle check starts one interpreter per module.
NEVER_IN_A_SHARD = ("tests/perf", "tests/test_import_cycles.py")


def pytest_args(shard: str) -> List[str]:
    """The paths and ``--ignore`` options that select ``shard``'s tests."""
    ignores = [f"--ignore={path}" for path in NEVER_IN_A_SHARD]
    if shard == "first":
        return [f"tests/{name}" for name in FIRST_SHARD_DIRS] + ignores
    if shard == "second":
        return [f"tests/{name}" for name in SECOND_SHARD_DIRS] + ignores
    if shard == "rest":
        listed = FIRST_SHARD_DIRS + SECOND_SHARD_DIRS
        return ["tests"] + [f"--ignore=tests/{name}" for name in listed] + ignores
    raise ValueError(f"unknown shard {shard!r}: expected one of {', '.join(SHARDS)}")


def missing_dirs(root: Path = REPO_ROOT) -> List[str]:
    """The listed directories that are not in ``tests/``. A rename that leaves a name here
    would make ``rest`` quietly run what ``first`` no longer does, so it is an error."""
    return [
        name
        for name in FIRST_SHARD_DIRS + SECOND_SHARD_DIRS
        if not (root / "tests" / name).is_dir()
    ]


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2 or argv[1] not in SHARDS:
        print(f"usage: ci_test_shard.py {'|'.join(SHARDS)}", file=sys.stderr)
        return 2
    gone = missing_dirs()
    if gone:
        print(
            "::error::scripts/ci_test_shard.py lists test directories that do not exist: "
            + ", ".join(gone),
            file=sys.stderr,
        )
        return 2
    print("\n".join(pytest_args(argv[1])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
