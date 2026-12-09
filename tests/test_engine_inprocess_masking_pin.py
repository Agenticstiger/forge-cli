# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Pins the in-process engine path for a contract that masks a column in its own SQL.

An embedder calls ``fluid_build.engine.validate`` and ``fluid_build.engine.plan`` in-process, on
contracts that declare ``policy.privacy.masking`` AND treat the column in the build's SQL
(``sha256(CAST(email AS VARCHAR)) AS email``), usually with an expose that carries no
``binding``. The local provider checks the masked columns of the file a SQL build writes
(``planner.local_masking``); this file exists so a later change to that check cannot start
refusing the contracts those callers rely on: they stay valid, they plan, and their default
apply writes the treated file.
"""

from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build import engine

pytestmark = pytest.mark.unit

VALUE = "alice＠example.org"  # a made-up address with a fullwidth at sign
SQL = "SELECT member_id, sha256(CAST(email AS VARCHAR)) AS email FROM members_raw\n"


def _contract(binding: Any) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": "members",
        "kind": "table",
        "contract": {
            "schema": [
                {"name": "member_id", "type": "integer"},
                {"name": "email", "type": "string"},
            ]
        },
        "policy": {"privacy": {"masking": [{"column": "email", "strategy": "hash"}]}},
    }
    if binding is not None:
        expose["binding"] = binding
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.members_v1",
        "name": "Library members",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "library-team"}},
        "builds": [
            {
                "id": "members_build",
                "pattern": "embedded-logic",
                "engine": "duckdb",
                "properties": {
                    "sql": SQL,
                    "parameters": {
                        "inputs": [{"name": "members_raw", "path": "members.csv", "format": "csv"}]
                    },
                },
                "outputs": ["members"],
            }
        ],
        "exposes": [expose],
    }


def _write(root: Path, binding: Any) -> Path:
    (root / "members.csv").write_text(
        f"member_id,email\n1,{VALUE}\n2,bo＠example.org\n", encoding="utf-8"
    )
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(binding), allow_unicode=True), encoding="utf-8")
    return path


BINDING = {"platform": "local", "format": "csv", "location": {"path": "runtime/out/members.csv"}}


@pytest.mark.asyncio
async def test_the_engine_validates_and_plans_a_contract_that_masks_in_its_sql(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path, BINDING)

    validated = await engine.validate(path, strict=False, output_format="json")
    assert validated.success, validated.stdout + validated.stderr
    report = validated.artifacts["report"]
    assert report["valid"] is True, report
    assert not report.get("errors"), report
    # What the apply checks is a note, not a warning: ``--strict`` counts warnings.
    assert not [w for w in report.get("warnings") or [] if "privacy.masking" in w], report
    notes = [n for n in report.get("notes") or [] if "privacy.masking" in n]
    assert len(notes) == 1 and "email (hash)" in notes[0], report

    strict = await engine.validate(path, strict=True, output_format="json")
    assert strict.success, strict.stdout + strict.stderr

    planned = await engine.plan(path)
    assert planned.success, planned.stdout + planned.stderr
    assert planned.artifacts["plan"]["actions"]


@pytest.mark.asyncio
async def test_an_expose_with_no_binding_fails_the_schema_alone(tmp_path: Path) -> None:
    """The schema requires a ``binding`` on every expose in every bundled version, with or
    without a masking rule: the masking rule adds no error to that contract."""
    path = _write(tmp_path, None)

    validated = await engine.validate(path, strict=False, output_format="json")

    assert validated.artifacts["report"]["errors"] == [
        "exposes[0]: 'binding' is a required property"
    ]


def test_strict_validate_exits_zero_for_a_contract_that_masks_in_its_sql(tmp_path: Path) -> None:
    """``fluid ship`` validates with ``--strict``: the note of what the apply checks must not
    fail it."""
    path = _write(tmp_path, BINDING)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}

    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "validate", path.name, "--offline", "--strict"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        env=env,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert "email (hash)" in " ".join((run.stdout + run.stderr).split())


def test_the_default_apply_writes_the_treated_file(tmp_path: Path) -> None:
    path = _write(tmp_path, BINDING)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}

    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "apply", path.name, "--yes"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        env=env,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    with (tmp_path / "runtime" / "out" / "members.csv").open(encoding="utf-8", newline="") as f:
        values = [row["email"] for row in csv.DictReader(f)]
    assert len(values) == 2 and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in values), values
