# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The environments an overlay beside a contract may stand for, for the commands that rewrite a
contract and check that no environment of it changes (``fluid split``, ``fluid contract
upgrade``)."""

from __future__ import annotations

from pathlib import Path
from typing import Collection, List

__all__ = ["files_that_name"]


def files_that_name(root: Path, named: Collection[str]) -> List[str]:
    """The environments, not in ``named``, whose overlay may be a file beside ``root`` that names
    it: ``--env dev`` reads a ``dev.yaml`` too. Most files there are no overlay, and one that does
    not name the root cannot refer to a part that moves, so only those that do are looked at."""
    from fluid_build.loader import _OVERLAY_SUFFIXES

    found: List[str] = []
    for file in sorted(root.parent.iterdir()):
        if file.name == root.name or file.suffix.lower() not in _OVERLAY_SUFFIXES:
            continue
        env = file.stem
        if env.startswith(f"{root.stem}."):
            env = env[len(root.stem) + 1 :]
        if env in named or env in found or not file.is_file():
            continue
        try:
            names_it = root.name.encode("utf-8") in file.read_bytes()
        except OSError:
            continue  # --env could not read it either
        if names_it:
            found.append(env)
    return found
