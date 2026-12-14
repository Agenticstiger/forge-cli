# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The GCP emulator images run by digest, never by a tag that can move.

A tag such as ``:latest`` can point at new bytes at any time, so a test run would change
without a commit. Every reference to floci-gcp, goccy/bigquery-emulator or fake-gcs-server
in the tests and the workflows carries ``@sha256:<digest>``, and one image has one digest
everywhere, so the fixtures and the compose files cannot drift apart.

A reference is a name with a tag or a digest, or a bare name on an ``image:`` line, on a
``docker ... run`` / ``pull`` / ``create`` line, after ``docker://``, or as a whole quoted
string (all of them mean ``:latest``). A name in prose is not a reference. A reference is on
one line: an image alone on a continuation line of a multi-line command is not seen.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]

_REF = re.compile(
    r"(?P<repo>floci/floci-gcp|goccy/bigquery-emulator|fsouza/fake-gcs-server)"
    r"(?P<tag>:\w[\w.-]*)?"
    r"(?P<digest>@sha256:[0-9a-f]{64})?"
)
_IMAGE_KEY = re.compile(r"^\s*-?\s*image:\s")
_DOCKER_CMD = re.compile(r"\bdocker\b[^#\n]*?\b(?:run|pull|create)\b|docker://")
_OPEN_QUOTE = re.compile(r"[\"'](?:[\w.-]+/)?$")
_NAMES = (b"floci/floci-gcp", b"goccy/bigquery-emulator", b"fsouza/fake-gcs-server")

#: Files that still name an image by tag. The list only shrinks: pin the file, then delete
#: its entry here (the last test fails while a pinned file is still listed).
_AWAITING_PIN: Set[str] = {
    "tests/iac/_gcp_emulator/docker-compose.yml",
    "tests/iac/test_iac_cross_project_gcp_emulator.py",
}


def _scanned() -> List[Path]:
    files = [
        *ROOT.joinpath("tests").rglob("*.py"),
        *ROOT.joinpath("tests").rglob("*.yml"),
        *ROOT.joinpath("tests").rglob("*.yaml"),
        *ROOT.joinpath(".github", "workflows").glob("*.yml"),
        *ROOT.joinpath(".github", "workflows").glob("*.yaml"),
    ]
    return sorted(p for p in files if p.resolve() != Path(__file__).resolve())


def _bare_reference(line: str, match: "re.Match[str]") -> bool:
    """Whether a name with no tag and no digest still names an image (it then means latest)."""
    quoted = bool(_OPEN_QUOTE.search(line[: match.start()])) and line[match.end() :][:1] in "\"'"
    return bool(_IMAGE_KEY.match(line) or _DOCKER_CMD.search(line) or quoted)


@functools.lru_cache(maxsize=1)
def _references() -> Tuple[Tuple[str, int, "re.Match[str]"], ...]:
    """Every image reference: ``(path, line number, match)``. A reference is on one line."""
    found = []
    for path in _scanned():
        data = path.read_bytes()
        if not any(name in data for name in _NAMES):
            continue
        rel = path.relative_to(ROOT).as_posix()
        text = data.decode("utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), start=1):
            for match in _REF.finditer(line):
                if match["tag"] or match["digest"] or _bare_reference(line, match):
                    found.append((rel, number, match))
    return tuple(found)


def test_every_gcp_emulator_image_is_pinned_by_digest() -> None:
    unpinned = [
        f"{rel}:{number}: {match[0]}"
        for rel, number, match in _references()
        if not match["digest"] and rel not in _AWAITING_PIN
    ]
    assert unpinned == [], "pin these as <image>:<tag>@sha256:<digest>:\n" + "\n".join(unpinned)


def test_one_gcp_emulator_image_has_one_digest_everywhere() -> None:
    digests: Dict[str, Set[str]] = {}
    for _, _, match in _references():
        if match["digest"]:
            digests.setdefault(match["repo"], set()).add(match["digest"])
    drifted = {repo: sorted(found) for repo, found in digests.items() if len(found) > 1}
    assert drifted == {}


def test_the_awaiting_list_names_only_files_that_still_need_a_pin() -> None:
    still_unpinned = {rel for rel, _, match in _references() if not match["digest"]}
    assert sorted(_AWAITING_PIN - still_unpinned) == []
