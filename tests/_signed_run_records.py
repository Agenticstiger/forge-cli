# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Write run records the way an apply on this machine keeps them: bound and signed.

``fluid verify`` reads a run record back only if this machine signed it for the product and
build whose folder holds it, so a test that seeds a record writes it through the state store.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict


def runs_dir(workdir: Path, product_id: str, build_id: str) -> Path:
    return Path(workdir) / ".fluid" / "runs" / product_id / build_id / "runs"


def write_signed(workdir: Path, product_id: str, build_id: str, record: Dict[str, Any]) -> Path:
    """Keep ``record`` through the state store, which binds and signs it; return its file."""
    from fluid_build.build_runners._state import FileStateStore

    FileStateStore(Path(workdir) / ".fluid").write_run_record(product_id, build_id, dict(record))
    return runs_dir(workdir, product_id, build_id) / f"{record['run_id']}.json"


def write_unsigned(
    workdir: Path, product_id: str, build_id: str, record: Dict[str, Any], name: str = ""
) -> Path:
    """Put ``record`` in the build's folder as it is: no binding, no check."""
    folder = runs_dir(workdir, product_id, build_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name or f"{record['run_id']}.json")
    path.write_text(json.dumps(record), encoding="utf-8")
    return path
