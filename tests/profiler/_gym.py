# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A gym's dues: fixtures for the confidentiality block and the coarse tier.

``dues`` is one row per payment: an ``amount`` (a decimal between 0 and 1000), the day it was
``paid_on``, the ``club`` it was paid to (twelve levels) and the ``region`` of that club.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ExposeSource, ProfileResult, profile_exposes

CLUBS = tuple(f"club{n:02d}" for n in range(12))
REGIONS = ("north", "south", "west")
PRODUCER = "https://example.org/gym-profiler"


def contract(
    *,
    classification: Optional[str] = None,
    amount: Optional[str] = "confidential",
    club: Optional[str] = "confidential",
    region: Optional[str] = None,
    paid_on: Optional[str] = None,
    privacy: Optional[Dict[str, Any]] = None,
    club_levels: tuple = CLUBS,
) -> Dict[str, Any]:
    def column(name: str, type_name: str, level: Optional[str], **more: Any) -> Dict[str, Any]:
        entry: Dict[str, Any] = {"name": name, "type": type_name, **more}
        if level is not None:
            entry["sensitivity"] = level
        return entry

    levels = ", ".join(f"'{each}'" for each in club_levels)
    expose: Dict[str, Any] = {
        "exposeId": "dues",
        "kind": "table",
        "semantics": {
            "dimensions": [
                {"name": "region", "type": "categorical"},
                {"name": "club", "type": "categorical"},
            ]
        },
        "contract": {
            "schema": [
                column(
                    "amount",
                    "decimal(10,2)",
                    amount,
                    validationRules=[{"type": "range", "constraint": ">= 0 and <= 1000"}],
                ),
                column("paid_on", "date", paid_on),
                column("club", f"enum({levels})", club),
                column("region", "enum('north', 'south', 'west')", region),
            ]
        },
    }
    if classification is not None:
        expose["policy"] = {"classification": classification}
    built: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gym.dues",
        "exposes": [expose],
    }
    if privacy is not None:
        built["privacy"] = copy.deepcopy(privacy)
    return built


def rows(count: int = 1200, *, skew: bool = False) -> List[Dict[str, Any]]:
    found = []
    for n in range(count):
        # club00 and club01 hold most payments with skew, the rest share the others: the levels
        # that stay are known
        club = CLUBS[n % 2] if skew and n % 3 else CLUBS[(n // 3) % 12 if skew else n % 12]
        found.append(
            {
                "amount": f"{(n * 7) % 1000}.00",
                "paid_on": f"2026-0{1 + n % 9}-1{n % 9}",
                "club": club,
                "region": REGIONS[n % 3],
            }
        )
    return found


def write(
    tmp_path: Path, data: Optional[List[Dict[str, Any]]] = None, name: str = "dues.ndjson"
) -> str:
    path = tmp_path / name
    path.write_text(
        "\n".join(json.dumps(each) for each in (rows() if data is None else data)) + "\n",
        encoding="utf-8",
    )
    return str(path)


def workspace(
    directory: Path,
    monkeypatch: Any,
    built: Dict[str, Any],
    data: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """*directory* made the working directory, holding the contract *built* and the dues."""
    import yaml

    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(directory)
    (directory / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")
    write(directory, data)
    return directory


def run_profile(*args: str, request: Optional[str] = None) -> Any:
    """``fluid profile`` of the contract and the dues of :func:`workspace`: its exit code."""
    from fluid_build.cli import main

    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            *(() if request is None else ("--request", request)),
            "--source",
            "dues.ndjson",
            *args,
        ]
    )


def profile(
    built: Dict[str, Any], source: str, *, release: Any = None, **options: Any
) -> ProfileResult:
    return profile_exposes(
        built,
        [ExposeSource("dues", source)],
        backend=load_backend(),
        producer=PRODUCER,
        release=release,
        **options,
    )
