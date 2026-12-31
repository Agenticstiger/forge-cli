#!/usr/bin/env python3
# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The nightly rehearsal of FLUID 0.7.7 as the default contract version.

``.github/workflows/default-version-rehearsal.yml`` changes one line of the checkout
(``flip``), runs the test shards of ``scripts/ci_test_shard.py`` and hands their junit
files to ``verdict``. The tests known to fail that way are listed in
``tests/default_version_known_red.txt``; the run is green when exactly those fail.

    python scripts/ci/rehearse_default_version.py flip
    python scripts/ci/rehearse_default_version.py verdict RESULTS [--proposed FILE]
    python scripts/ci/rehearse_default_version.py list RESULTS

``verdict`` and ``list`` take ``--known FILE``, the list of another nightly run: the preview
rehearsal (``.github/workflows/preview-rehearsal.yml``) has its own.

``list`` prints the file as it should be after that run: the reasons of the entries that
are still red are kept, and a new one gets ``TODO``, which the tests of the list refuse,
so somebody has to say why. Standard library only: the verdict job installs nothing.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import runpy
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSION_FILE = Path("fluid_build") / "_schema_versions.py"
KNOWN_RED = Path("tests") / "default_version_known_red.txt"

#: The version rehearsed, and the one line that makes it the default.
REHEARSED = "0.7.7"
TITLE = f"## Rehearsal: FLUID {REHEARSED} as the default"
LINE_NOW = 'PREVIEW_VERSIONS: FrozenSet[str] = frozenset({"0.7.7"})\n'
LINE_REHEARSED = "PREVIEW_VERSIONS: FrozenSet[str] = frozenset()\n"

_REASON = "# reason:"
NO_REASON = "TODO: say why this is red with the other default"
#: How many names one section of the summary shows.
_SHOWN = 300


class Problem(Exception):
    """The run cannot be judged; the message says why."""


def flip(root: Path = REPO_ROOT) -> None:
    """Make ``REHEARSED`` the default version in the checkout at ``root``: one line."""
    path = root / VERSION_FILE
    text = path.read_text(encoding="utf-8")
    if text.count(LINE_NOW) != 1:
        raise Problem(
            f"{VERSION_FILE} no longer holds the line {LINE_NOW.strip()!r} exactly once. "
            f"If {REHEARSED} is the default now, remove the rehearsal; else update the line here."
        )
    path.write_text(text.replace(LINE_NOW, LINE_REHEARSED), encoding="utf-8")
    latest = runpy.run_path(str(path))["latest_bundled_version"]()
    if latest != REHEARSED:
        raise Problem(f"the default is {latest} after the change, not {REHEARSED}")


# ── the results ─────────────────────────────────────────────────────────────


def expected_results() -> List[str]:
    """The junit files a whole run leaves: one per shard, and the serial perf budgets."""
    spec = importlib.util.spec_from_file_location(
        "ci_test_shard", REPO_ROOT / "scripts" / "ci_test_shard.py"
    )
    assert spec is not None and spec.loader is not None
    shards = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shards)
    return [f"{shard}.xml" for shard in shards.SHARDS] + ["perf.xml"]


def node_id(classname: str, name: str, root: Path = REPO_ROOT) -> str:
    """The id pytest takes on its command line, from a junit testcase.

    junit writes ``classname`` as the dotted module path followed by the classes, and a
    module that could not be collected as ``name`` alone, dotted.
    """
    parts = (classname or name).split(".")
    for end in range(len(parts), 0, -1):
        module = "/".join(parts[:end]) + ".py"
        if (root / module).is_file():
            return "::".join([module, *parts[end:], *([name] if classname else [])])
    return f"{classname}::{name}" if classname else name


def read_results(results: Path, root: Path = REPO_ROOT) -> Dict[str, str]:
    """test id -> ``red``, ``skipped`` or ``passed``, from every expected junit file."""
    outcomes: Dict[str, str] = {}
    for filename in expected_results():
        path = results / filename
        try:
            suite = ElementTree.parse(path).getroot()  # nosec B314 - written by this run
        except (OSError, ElementTree.ParseError) as exc:
            raise Problem(f"{filename} is missing or unreadable, so the run is not whole: {exc}")
        cases = list(suite.iter("testcase"))
        if not cases:
            raise Problem(f"{filename} holds no test, so the run is not whole")
        for case in cases:
            test = node_id(case.get("classname", ""), case.get("name", ""), root)
            tags = {child.tag for child in case}
            if tags & {"failure", "error"}:
                outcomes[test] = "red"
            elif outcomes.get(test) != "red":  # a teardown error is a second testcase
                outcomes[test] = "skipped" if "skipped" in tags else "passed"
    return outcomes


# ── the list ────────────────────────────────────────────────────────────────


def read_known(path: Path) -> Dict[str, str]:
    """test id -> reason. A ``# reason:`` line holds for the ids below it, up to the next
    blank line; any other line that starts with ``#`` is a comment."""
    known: Dict[str, str] = {}
    reason = ""
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            reason = ""
        elif line.startswith(_REASON):
            reason = line[len(_REASON) :].strip()
        elif not line.startswith("#"):
            if not reason:
                raise Problem(f"{path.name}:{number}: {line} has no `{_REASON}` line above it")
            if line in known:
                raise Problem(f"{path.name}:{number}: {line} is listed twice")
            known[line] = reason
    return known


def proposed_list(path: Path, red: Sequence[str]) -> str:
    """The text of the list as it should be when ``red`` is what failed."""
    known = read_known(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    header: List[str] = []
    for line in lines:
        if not line.startswith("#") or line.startswith(_REASON):
            break
        header.append(line)
    groups: Dict[str, List[str]] = {}
    for reason in known.values():  # the reasons stay in the file's order
        groups.setdefault(reason, [])
    for test in sorted(set(red)):
        groups.setdefault(known.get(test, NO_REASON), []).append(test)
    blocks = ["\n".join([f"{_REASON} {r}", *tests]) for r, tests in groups.items() if tests]
    return "\n\n".join(["\n".join(header), *blocks] if header else blocks) + "\n"


def differences(
    outcomes: Dict[str, str], known: Dict[str, str]
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """The red tests the list does not name, and the listed ones that are not red."""
    more = sorted(test for test, what in outcomes.items() if what == "red" and test not in known)
    fewer = sorted(
        (test, outcomes.get(test, "did not run")) for test in known if outcomes.get(test) != "red"
    )
    return more, fewer


def summary(outcomes: Dict[str, str], known: Dict[str, str], listed: Path = KNOWN_RED) -> str:
    """The markdown of the run's summary."""
    more, fewer = differences(outcomes, known)
    red = sum(what == "red" for what in outcomes.values())
    lines = [
        TITLE if listed == KNOWN_RED else f"## Rehearsal listed in `{listed.as_posix()}`",
        "",
        f"{len(outcomes)} tests, {red} red, {len(known)} listed in `{listed.as_posix()}`.",
    ]
    if not more and not fewer:
        lines += ["", "Exactly the listed tests are red."]
    for title, names in (
        ("Red and not on the list", more),
        ("On the list and not red", [f"{test} ({what})" for test, what in fewer]),
    ):
        if names:
            lines += ["", f"### {title} ({len(names)})", ""]
            lines += [f"- `{name}`" for name in names[:_SHOWN]]
            if len(names) > _SHOWN:
                lines.append(f"- and {len(names) - _SHOWN} more, in the log")
    return "\n".join(lines) + "\n"


def _tell(text: str) -> None:
    print(text)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: Optional[Sequence[str]] = None, root: Path = REPO_ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("flip")
    for name in ("verdict", "list"):
        command = commands.add_parser(name)
        command.add_argument("results", type=Path, help="the folder with the junit files")
        command.add_argument("--known", type=Path, default=KNOWN_RED, help="the list of the known")
        if name == "verdict":
            command.add_argument("--proposed", type=Path, help="write the list as it should be")
    args = parser.parse_args(argv)
    try:
        if args.command == "flip":
            flip(root)
            return 0
        outcomes = read_results(args.results, root)
        red = [test for test, what in outcomes.items() if what == "red"]
        path = root / args.known
        if args.command == "list":
            print(proposed_list(path, red), end="")
            return 0
        known = read_known(path)
        more, fewer = differences(outcomes, known)
        _tell(summary(outcomes, known, args.known))
        if not more and not fewer:
            return 0
        for test in more:
            print(f"::error::red and not on the list: {test}")
        for test, what in fewer:
            print(f"::error::on the list and not red ({what}): {test}")
        if args.proposed:
            args.proposed.write_text(proposed_list(path, red), encoding="utf-8")
        return 1
    except Problem as exc:
        print(f"::error::{exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
