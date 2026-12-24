# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dependabot gives ``requirements/`` one pull request a week, and one for the release tools.

Its pull requests rewrite the compiled files, so one per package would give several that need
each other. The release tools are what build and check what is published: they move apart.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Set

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _uv_entry() -> Dict[str, Any]:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    (entry,) = [u for u in config["updates"] if u["package-ecosystem"] == "uv"]
    return entry


def _named_in(name: str) -> Set[str]:
    lines = (ROOT / "requirements" / name).read_text(encoding="utf-8").splitlines()
    return {
        re.match(r"[A-Za-z0-9._-]+", line)[0]
        for line in lines
        if line.strip() and not line.startswith(("#", "-"))
    }


class TestTheUvEntry:
    def test_a_week_gives_one_pull_request_and_one_for_the_release_tools(self) -> None:
        groups = _uv_entry()["groups"]
        assert set(groups) == {"release-tools", "requirements"}
        tools = _named_in("release-tools.in")
        assert set(groups["release-tools"]["patterns"]) == tools
        assert groups["requirements"]["patterns"] == ["*"]
        assert set(groups["requirements"]["exclude-patterns"]) == tools

    def test_a_lower_bound_is_not_raised_for_its_own_sake(self) -> None:
        assert _uv_entry()["versioning-strategy"] == "increase-if-necessary"
