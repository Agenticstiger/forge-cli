#!/usr/bin/env python3
# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Changelog fragments: a pull request adds a file under ``changes/``, and the release
pull request folds every file into ``CHANGELOG.md``.

Pull requests that each append a line under ``## [Unreleased]`` in CHANGELOG.md all
edit the same place, so every merge puts the next pull request in the queue in
conflict. A fragment is a file of its own: two pull requests never touch the same
lines.

A fragment is Markdown: one or more ``### <Section>`` headings, each followed by the
bullets of that section, written as they will read in CHANGELOG.md. The sections are
CHANGELOG.md's own, ``SECTIONS`` below, in the order a release lists them.
``changes/README.md`` shows one.

    check --base REF [--opt-out | --event FILE]
        What a pull request must carry, compared with REF (CI passes HEAD^1, the main
        the pull request merges into): a fragment when it changes ``fluid_build/``,
        no new line under ``## [Unreleased]``, and well-formed fragments.
    fold VERSION [--date YYYY-MM-DD] [--draft]
        For the release pull request: move what ``[Unreleased]`` holds and every
        fragment, oldest first, into ``## [VERSION] - DATE``, and delete the fragments.

The format is scriv's Markdown fragment (a fragment names its own sections); ``check``
and ``fold`` do what towncrier's ``check`` and ``build`` do. Neither tool fits as it
is: towncrier's check passes any change that edits the news file and cannot ask for a
fragment only when ``fluid_build/`` changes, and scriv has no check. Both render a
release from their own templates. This script is stdlib only and writes the release
section in the form CHANGELOG.md has always had, so the release notes job and the
docs site read it as before.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

CHANGELOG = "CHANGELOG.md"
FRAGMENT_DIR = "changes"
README = "README.md"
#: The sections of a release, in the order CHANGELOG.md lists them.
SECTIONS = (
    "Added",
    "Changed",
    "Deprecated",
    "Removed",
    "Fixed",
    "Security",
    "Upgrade notes",
    "Known issues",
)
#: A pull request that changes a path under one of these needs a fragment.
NEEDS_FRAGMENT = ("fluid_build/",)
#: The label that says a pull request needs no fragment: nothing a user sees changes.
OPT_OUT_LABEL = "skip-changelog"

_FRAGMENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.md")
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_RELEASE_HEADING = re.compile(r"^## \[(\d+\.\d+\.\d+)\]", re.M)
_UNRELEASED_HEADING = re.compile(r"^## \[Unreleased\][^\n]*\n?", re.M)
_ANY_RELEASE_HEADING = re.compile(r"^## \[", re.M)
_SECTION_HEADING = re.compile(r"### (\S.*?)\s*")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
#: A Markdown heading at the start of a line, and a code fence (CommonMark).
_ATX = re.compile(r"(#{1,6})(?:[ \t]|$)")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def _lines(text: str) -> List[str]:
    """``text`` split at its line breaks only, unlike ``str.splitlines``, which also
    splits at characters such as U+2028 that may sit inside a bullet."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


class FragmentError(ValueError):
    """A fragment, or an ``[Unreleased]`` section, that cannot be folded as it is."""


def _flush_left(where: str, number: int, line: str) -> FragmentError:
    return FragmentError(
        f"{where}:{number}: only '### <section>' headings belong here, not {line.strip()!r}. "
        "A line that starts with '#' or '##' reads as a heading: to keep it in the bullet "
        "above, indent it by two spaces"
    )


def _heading(line: str, where: str, number: int, *, fragment: bool) -> str:
    """The section a ``### <Section>`` line opens."""
    match = _SECTION_HEADING.fullmatch(line)
    if not match:
        raise _flush_left(where, number, line)
    title = match.group(1)
    if fragment and title not in SECTIONS:
        raise FragmentError(
            f"{where}:{number}: '### {title}' is not a section of CHANGELOG.md; "
            f"use one of: {', '.join(SECTIONS)}"
        )
    return title


def _body(lines: List[str], title: str, where: str, *, fragment: bool) -> str:
    """A section's lines without the blank lines at its edges; '' when none is left.

    In a fragment the section starts with a bullet, after any ``####`` subheading.
    """
    filled = [i for i, line in enumerate(lines) if line.strip()]
    kept = lines[filled[0] : filled[-1] + 1] if filled else []
    lead = next((line for line in kept if line.strip() and not _ATX.match(line)), "")
    if fragment and not lead.startswith("- "):
        raise FragmentError(
            f"{where}: the '### {title}' section holds no bullet; "
            "write each change as a '- ' bullet under its heading"
        )
    return "\n".join(kept)


def _level(line: str) -> int:
    """The level of the Markdown heading ``line`` opens at its start; 0 for none."""
    atx = _ATX.match(line)
    return len(atx.group(1)) if atx else 0


def _closes(line: str, fence: str) -> bool:
    """Whether ``line`` closes the code block ``fence`` opened."""
    closing = line.strip()
    return bool(closing) and set(closing) == {fence[0]} and len(closing) >= len(fence)


def _tighten(body: List[str]) -> None:
    """Drop the blank lines a bullet would follow, unless a heading comes before them:
    bullets sit one under another, as in every release."""
    previous = next((line for line in reversed(body) if line.strip()), "")
    if previous and not _ATX.match(previous):
        while not body[-1].strip():
            body.pop()


class _SectionReader:
    """Reads ``### <Section>`` bodies one line at a time (see ``_sections``)."""

    def __init__(self, where: str, *, fragment: bool) -> None:
        self.where = where
        self.fragment = fragment
        self.opened: List[Tuple[str, List[str]]] = []
        self.fence = ""

    def feed(self, number: int, line: str) -> None:
        level = _level(line)
        if (line.startswith("##") and not line.startswith("###")) or (
            level == 1 and not self.fence
        ):
            raise _flush_left(self.where, number, line)
        if level == 3 and not self.fence:
            title = _heading(line, self.where, number, fragment=self.fragment)
            self.opened.append((title, []))
        elif self.opened:
            self._append(line)
        elif line.strip():
            raise FragmentError(
                f"{self.where}:{number}: text before the first '### <section>' heading"
            )

    def _append(self, line: str) -> None:
        body = self.opened[-1][1]
        marker = _FENCE.match(line)
        if self.fence:
            if _closes(line, self.fence):
                self.fence = ""
        elif marker:
            self.fence = marker.group(1)
        elif line.startswith("- "):
            _tighten(body)
        body.append(line)


def _sections(text: str, where: str, *, fragment: bool) -> Dict[str, List[str]]:
    """The ``### <Section>`` bodies of ``text`` in the order they appear.

    A body keeps its lines as written, without the blank lines at its edges or between
    two bullets: bullets sit one under another, as in every release. A fenced code block
    and a ``####`` subheading are part of the body. A line that starts with ``#`` or
    ``##`` is refused, and one that starts with ``##`` inside a fence too: in
    CHANGELOG.md it would read as a heading, and ``## [`` ends a release's notes. In a
    fragment a section must be one of ``SECTIONS`` and start with a bullet; the
    ``[Unreleased]`` section of CHANGELOG.md keeps any heading it has.
    """
    reader = _SectionReader(where, fragment=fragment)
    for number, line in enumerate(_lines(text), start=1):
        reader.feed(number, line)
    found: Dict[str, List[str]] = {}
    for title, lines in reader.opened:
        body = _body(lines, title, where, fragment=fragment)
        if body:
            found.setdefault(title, []).append(body)
    if fragment and not found:
        raise FragmentError(f"{where}: no '### <section>' heading with a bullet under it")
    return found


def parse_fragment(text: str, name: str) -> Dict[str, List[str]]:
    """A fragment's bullets by section; ``FragmentError`` names what is wrong."""
    return _sections(text, name, fragment=True)


def _unreleased_span(changelog: str) -> Tuple[int, int]:
    """Where the body of ``## [Unreleased]`` starts and ends in ``changelog``."""
    match = _UNRELEASED_HEADING.search(changelog)
    if not match:
        raise FragmentError(f"{CHANGELOG} has no '## [Unreleased]' heading")
    following = _ANY_RELEASE_HEADING.search(changelog, match.end())
    return match.end(), following.start() if following else len(changelog)


def fold_text(
    changelog: str, version: str, date: str, fragments: Sequence[Tuple[str, str]]
) -> Tuple[str, str]:
    """CHANGELOG.md with ``[Unreleased]`` and ``fragments`` folded into a release.

    ``fragments`` are ``(name, text)`` pairs, oldest first. Returns the new text and
    the new release section. What ``[Unreleased]`` holds comes first in each section,
    then each fragment's bullets in order; the sections follow ``SECTIONS``, and a
    heading ``[Unreleased]`` had that is not among them follows those.
    """
    if not _VERSION.fullmatch(version):
        raise FragmentError(f"{version!r} is not a release version (X.Y.Z)")
    if version in _RELEASE_HEADING.findall(changelog):
        raise FragmentError(f"{CHANGELOG} already has a [{version}] section")
    try:
        if not _DATE.fullmatch(date):
            raise ValueError(date)
        _dt.date.fromisoformat(date)
    except ValueError:
        raise FragmentError(f"{date!r} is not a date (YYYY-MM-DD)") from None
    start, end = _unreleased_span(changelog)
    merged = _sections(changelog[start:end], f"{CHANGELOG} [Unreleased]", fragment=False)
    for name, text in fragments:
        for title, bodies in parse_fragment(text, name).items():
            merged.setdefault(title, []).extend(bodies)
    if not merged:
        raise FragmentError(
            f"nothing to fold: [Unreleased] is empty and {FRAGMENT_DIR}/ holds no fragment"
        )
    order = [s for s in SECTIONS if s in merged] + [s for s in merged if s not in SECTIONS]
    section = f"## [{version}] - {date}\n" + "".join(
        f"\n### {title}\n\n" + "\n".join(merged[title]) + "\n" for title in order
    )
    tail = changelog[end:]
    return changelog[:start] + "\n" + section + ("\n" + tail if tail else ""), section


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    ).stdout


def _text(data: bytes, name: str) -> str:
    """A fragment's bytes as text: UTF-8, a byte order mark dropped; anything else refused,
    so the check refuses what the fold could not read."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise FragmentError(f"{name} is not UTF-8 text") from None


def _is_fragment(path: str) -> bool:
    """``changes/<name>.md`` directly in the folder, its README left out."""
    head, _, name = path.partition("/")
    return (
        head == FRAGMENT_DIR
        and name != README
        and "/" not in name
        and bool(_FRAGMENT_NAME.fullmatch(name))
    )


def fragment_paths(root: Path) -> List[Path]:
    """The fragments under ``root/changes``, oldest first.

    Oldest is the order in which the commits of the first-parent line (main's squash or
    merge commits) added them, so a release lists the changes in the order they merged.
    A fragment no commit has added yet comes last; ties go by name.
    """
    folder = root / FRAGMENT_DIR
    if not folder.is_dir():
        return []
    paths: List[Path] = []
    for path in sorted(folder.iterdir()):
        if path.name == README or path.name.startswith("."):
            continue  # a hidden file is the desktop's (.DS_Store); the check refuses one in git
        if not (path.is_file() and _is_fragment(f"{FRAGMENT_DIR}/{path.name}")):
            raise FragmentError(
                f"{FRAGMENT_DIR}/{path.name} is not a fragment: a fragment is a file named "
                "with letters, digits, '.', '_' or '-' that ends in .md"
            )
        paths.append(path)
    added: Dict[str, int] = {}
    try:
        log = _git(
            root,
            "log",
            "--reverse",
            "--first-parent",
            "--diff-merges=first-parent",
            "--no-renames",
            "--diff-filter=A",
            "--name-only",
            "--format=%x00",
            "--",
            FRAGMENT_DIR,
        )
    except (OSError, subprocess.CalledProcessError):
        log = ""
    for position, commit in enumerate(log.split("\x00")):
        for line in commit.splitlines():
            if line.strip():
                added[line.strip()] = position  # a later add of the same name wins
    last = max(added.values(), default=0) + 1
    return sorted(paths, key=lambda p: (added.get(f"{FRAGMENT_DIR}/{p.name}", last), p.name))


def fold(root: Path, version: str, date: str, *, draft: bool = False) -> str:
    """Fold ``root``'s fragments into its CHANGELOG.md; returns the release section.

    With ``draft`` nothing is written and no fragment is deleted.
    """
    paths = fragment_paths(root)
    fragments = [
        (f"{FRAGMENT_DIR}/{p.name}", _text(p.read_bytes(), f"{FRAGMENT_DIR}/{p.name}"))
        for p in paths
    ]
    changelog_path = root / CHANGELOG
    text, section = fold_text(changelog_path.read_text(encoding="utf-8"), version, date, fragments)
    if not draft:
        changelog_path.write_text(text, encoding="utf-8", newline="\n")
        for path in paths:
            path.unlink()
    return section


def _unreleased_lines(changelog: Optional[str]) -> List[str]:
    if not changelog:
        return []
    try:
        start, end = _unreleased_span(changelog)
    except FragmentError:
        return []
    return [line for line in _lines(changelog[start:end]) if line.strip()]


def _show(root: Path, rev: str, path: str) -> Optional[str]:
    try:
        return _git(root, "show", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return None


def _show_bytes(root: Path, rev: str, path: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), "show", f"{rev}:{path}"], check=True, capture_output=True
    ).stdout


def _changed(root: Path, base: str, head: str) -> List[Tuple[str, str]]:
    """``(status, path)`` for each file ``git diff base...head`` changes."""
    status = _git(root, "diff", "--name-status", "--no-renames", "-z", f"{base}...{head}")
    fields = status.split("\x00")
    return [(fields[i], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]


def _fragment_problems(
    root: Path, head: str, changes: List[Tuple[str, str]]
) -> Tuple[List[str], List[str]]:
    """The fragments a change adds or updates, and what is wrong with them."""
    fragments: List[str] = []
    problems: List[str] = []
    for kind, path in changes:
        if kind == "D" or not path.startswith(FRAGMENT_DIR + "/"):
            continue
        if path == f"{FRAGMENT_DIR}/{README}":
            continue
        if not _is_fragment(path):
            problems.append(
                f"{path} is not a fragment: a fragment is a file directly in {FRAGMENT_DIR}/ "
                "named with letters, digits, '.', '_' or '-' that ends in .md"
            )
            continue
        fragments.append(path)
        try:
            parse_fragment(_text(_show_bytes(root, head, path), path), path)
        except FragmentError as error:
            problems.append(str(error))
    return fragments, problems


def _unreleased_problem(root: Path, base: str, head: str) -> Optional[str]:
    """What is wrong when the change adds lines under ``## [Unreleased]``."""
    base_commit = _git(root, "merge-base", base, head).strip()
    gained = Counter(_unreleased_lines(_show(root, head, CHANGELOG))) - Counter(
        _unreleased_lines(_show(root, base_commit, CHANGELOG))
    )
    if not gained:
        return None
    first = next(iter(gained))
    return (
        f"{CHANGELOG} gains lines under '## [Unreleased]' (the first: {first.strip()!r}). "
        f"Put them in a fragment under {FRAGMENT_DIR}/ instead "
        f"({FRAGMENT_DIR}/{README}); the release pull request folds it in."
    )


def check(root: Path, base: str, head: str = "HEAD", *, opt_out: bool = False) -> List[str]:
    """What the change from ``base`` to ``head`` lacks; an empty list when nothing.

    ``base`` is compared as ``git diff base...head`` does: from where ``head`` left it.
    """
    changes = _changed(root, base, head)
    fragments, problems = _fragment_problems(root, head, changes)
    if ("D", CHANGELOG) in changes:
        problems.append(f"This pull request deletes {CHANGELOG}, the record of every release.")
    elif any(path == CHANGELOG for _, path in changes):
        unreleased = _unreleased_problem(root, base, head)
        if unreleased:
            problems.append(unreleased)
    if opt_out:
        return problems  # the label waives the fragment, nothing else
    if not fragments and any(path.startswith(NEEDS_FRAGMENT) for _, path in changes):
        problems.append(
            f"This pull request changes {', '.join(NEEDS_FRAGMENT)} and adds no changelog "
            f"fragment. Add one under {FRAGMENT_DIR}/ ({FRAGMENT_DIR}/{README} shows the "
            f"format), or label the pull request '{OPT_OUT_LABEL}' when nothing a user "
            "sees changes."
        )
    return problems


def _labels(event_path: str) -> List[str]:
    """The label names, in lower case, of the pull request a GitHub Actions event file
    describes; ``ValueError`` or ``OSError`` when the file cannot be read as one."""
    with open(event_path, encoding="utf-8") as handle:
        event = json.load(handle)
    if not isinstance(event, dict):
        raise ValueError("not a JSON object")
    labels = (event.get("pull_request") or {}).get("labels") or []
    return [str(label.get("name", "")).lower() for label in labels if isinstance(label, dict)]


def _is_shallow(root: Path) -> bool:
    try:
        return _git(root, "rev-parse", "--is-shallow-repository").strip() == "true"
    except (OSError, subprocess.CalledProcessError):
        return False


def _report(message: str, *, annotate: bool) -> None:
    """Print one problem; under GitHub Actions as an error annotation.

    The text is escaped as workflow commands require, so a file name a pull request
    chose cannot end the annotation and start a command of its own.
    """
    if annotate:
        text = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::error::{text}")
    else:
        print(f"error: {message}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root")
    commands = parser.add_subparsers(dest="command", required=True)

    check_parser = commands.add_parser("check", help="what a pull request must carry")
    check_parser.add_argument("--base", required=True, help="the ref the change is made on")
    check_parser.add_argument("--head", default="HEAD")
    opting = check_parser.add_mutually_exclusive_group()
    opting.add_argument("--opt-out", action="store_true", help="no fragment is needed")
    opting.add_argument(
        "--event", help=f"a GitHub event file: the '{OPT_OUT_LABEL}' label opts out"
    )

    fold_parser = commands.add_parser("fold", help="fold the fragments into a release")
    fold_parser.add_argument("version", help="X.Y.Z")
    fold_parser.add_argument(
        "--date", default=_dt.datetime.now(_dt.timezone.utc).date().isoformat()
    )
    fold_parser.add_argument("--draft", action="store_true", help="print it; change nothing")

    args = parser.parse_args(argv)
    root: Path = args.root
    annotate = os.environ.get("GITHUB_ACTIONS") == "true"
    try:
        if args.command == "fold":
            if _is_shallow(root):
                print(
                    "warning: a shallow clone does not hold the commits that added every "
                    "fragment, so some are ordered by name; fold in a full clone to list "
                    "them in the order they merged",
                    file=sys.stderr,
                )
            section = fold(root, args.version, args.date, draft=args.draft)
            print(section, end="")
            return 0
        opt_out = args.opt_out
        if args.event is not None:
            try:
                opt_out = OPT_OUT_LABEL in _labels(args.event)
            except (OSError, ValueError) as error:
                _report(f"cannot read the event file {args.event}: {error}", annotate=annotate)
                return 2
        problems = check(root, args.base, args.head, opt_out=opt_out)
    except FragmentError as error:
        _report(str(error), annotate=annotate)
        return 1
    except subprocess.CalledProcessError as error:
        failed = f"git {' '.join(error.cmd[3:])} failed: {error.stderr.strip()}"
        _report(failed, annotate=annotate)
        return 2
    for problem in problems:
        _report(problem, annotate=annotate)
    if not problems:
        note = f" (labelled '{OPT_OUT_LABEL}')" if opt_out else ""
        print(f"The changelog fragments are in order{note}.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
