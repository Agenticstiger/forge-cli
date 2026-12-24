# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""requirements/ci-constraints.txt admits what pyproject.toml asks for.

A pull request that moves a requirement, a Dependabot one that moves an exact pin among
them, has to move the recorded version too. Every job that installs under the file would
otherwise fail with pip's "resolution impossible", which names no command. This check runs
in the lint job, which installs nothing of the project, and names it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, List, Set

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[2]
COMMAND = "scripts/ci/compile_requirements.sh ci-constraints"


def compiled_extras(root: Path = ROOT) -> List[str]:
    """The extras scripts/ci/compile_requirements.sh resolves into the file."""
    script = (root / "scripts" / "ci" / "compile_requirements.sh").read_text(encoding="utf-8")
    block = script.split("    ci-constraints)\n", 1)[1].split(";;", 1)[0]
    return re.findall(r"--extra (\S+)", block)


def recorded(root: Path = ROOT) -> Dict[str, Set[str]]:
    """Each name the file records, with its versions (one per environment marker)."""
    found: Dict[str, Set[str]] = {}
    text = (root / "requirements" / "ci-constraints.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        pin = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)", line)
        if pin:
            found.setdefault(canonicalize_name(pin[1]), set()).add(pin[2])
    return found


def unmet(root: Path = ROOT) -> List[str]:
    """The requirements of pyproject.toml that no recorded version satisfies."""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    own = canonicalize_name(project["name"])
    extras = list(compiled_extras(root))
    lines = list(project["dependencies"])
    for extra in extras:  # grows while it is walked
        for line in project["optional-dependencies"][extra]:
            named = Requirement(line)
            if canonicalize_name(named.name) == own:  # an extra that names other extras
                extras += [e for e in sorted(named.extras) if e not in extras]
            else:
                lines.append(line)
    held = recorded(root)
    found = []
    for line in lines:
        wanted = Requirement(line)
        name = canonicalize_name(wanted.name)
        versions = held.get(name, set())
        if not any(wanted.specifier.contains(v, prereleases=True) for v in versions):
            has = ", ".join(sorted(versions)) or "no version"
            found.append(f"pyproject.toml asks for {line!r}; the file records {has}")
    return sorted(set(found))


def main() -> int:
    found = unmet()
    if not found:
        return 0
    print("requirements/ci-constraints.txt does not meet pyproject.toml:")
    for line in found:
        print(f"  {line}")
    print(
        f"::error file=requirements/ci-constraints.txt::Run `{COMMAND}` and commit the result "
        "(on a Dependabot pull request, on its branch)."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
