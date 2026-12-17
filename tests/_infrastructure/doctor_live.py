# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Run ``fluid doctor --contract ... --operation apply --live --json`` and read its identity.

The live identity checks' CLI tests run the real CLI in a child process, then look at one
cloud's live check row and the class its identity capability ended in.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple


def run(contract: Path, cwd: Path, env: Mapping[str, str]) -> subprocess.CompletedProcess:
    """The doctor's live report on ``contract``, run from ``cwd`` with ``env`` only."""
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "doctor", "--contract", str(contract)]
        + ["--operation", "apply", "--live", "--json"],
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=180,
    )


def identity(report: Mapping[str, Any], cloud: str) -> Tuple[List[Dict[str, str]], List[str]]:
    """``cloud``'s identity check rows and the classes of its identity capabilities."""
    rows = [r for r in report["live_checks"] if r["check"] == f"{cloud}-identity"]
    classes = [
        c["class"]
        for c in report["capabilities"]
        if c["area"] == "identity" and c["target"] == cloud
    ]
    return rows, classes
