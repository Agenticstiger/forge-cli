# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A private release and ``fluid privacy-audit`` hold a JSON-lines number to its column's scale.

``fluid profile`` reads a JSON-lines table at the scale each column's type states, and refuses a
number with a fraction digit past it. The private release (three reads: a table of its own, the
tables a unit follows, and the public tables a tracked key may follow) and the audit read the
same tables through their own calls, so each must pass the contract's scales to the reader. A
read with no scales takes ``1.234`` as the decimal it spells, in a column that holds two places.

Each test puts one such number in a table and asks the command to refuse it, naming the column
and the line and never the value. Deleting ``scales=`` at any of the four sites turns one red.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.profiler import _stats
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _garden_data as garden
from tests.test_offline_profile_and_audit import (
    CONTRACT as LIBRARY_CONTRACT,
)
from tests.test_offline_profile_and_audit import (
    HEADER,
    REQUEST,
    audit_argv,
    need_current_statistics,
    release_argv,
    write_members,
)

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")

#: The number no column of two places holds; written as a number, never as a string.
PAST_THE_SCALE = 1.234
REFUSED = "more fraction digits than the scale"


def _write_lines(
    path: Path, names: Sequence[str], rows: Sequence[Mapping[str, Any]], *, bad: Optional[str]
) -> None:
    """*rows* as JSON lines, every value as text but the first row's *bad* column, a number."""
    lines: List[str] = []
    for number, row in enumerate(rows):
        record: Dict[str, Any] = {name: row[name] for name in names}
        if bad is not None and number == 0:
            record[bad] = PAST_THE_SCALE
        lines.append(json.dumps(record))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _said(capsys: pytest.CaptureFixture[str]) -> str:
    seen = capsys.readouterr()
    return " ".join((seen.out + seen.err).split())


def _is_the_scale_refusal(text: str, column: str) -> None:
    assert REFUSED in text, text
    assert f"column '{column}'" in text and " line 1" in text, text
    assert "1.234" not in text, "the refusal echoed the value"


# ---- a table of its own: the private release and the audit of a library ------------------------


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "library.fluid.yaml").write_text(LIBRARY_CONTRACT, encoding="utf-8")
    write_members(tmp_path / "memberships.csv", 40, 1, seed=1)
    write_members(tmp_path / "synthetic.csv", 120, 10_000, seed=2)
    write_members(tmp_path / "holdout.csv", 30, 20_000, seed=3)
    with (tmp_path / "memberships.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    _write_lines(tmp_path / "memberships.jsonl", HEADER, rows, bad="monthly_fee")
    return tmp_path


def test_a_private_release_refuses_a_json_lines_number_past_its_columns_scale(
    library: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    need_current_statistics()
    digest = _stats.load_backend().contract_digest(LIBRARY_CONTRACT, name="library.fluid.yaml")
    (library / "library.profile-request.yml").write_text(
        REQUEST.replace("{digest}", digest), encoding="utf-8"
    )
    argv = [
        "memberships.jsonl" if part == "memberships.csv" else part
        for part in release_argv("library.profile-request.yml")
    ]

    assert main(argv) != 0

    _is_the_scale_refusal(_said(capsys), "monthly_fee")
    assert not (library / "release.profile.json").exists()


def test_the_privacy_audit_refuses_a_json_lines_number_past_its_columns_scale(
    library: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["memberships.jsonl" if part == "memberships.csv" else part for part in audit_argv()]

    assert main(argv) != 0

    _is_the_scale_refusal(_said(capsys), "monthly_fee")


# ---- a unit that follows its child tables: the garden -------------------------------------------


def _garden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    contract: Mapping[str, Any],
    request: Mapping[str, Any],
    held: Mapping[str, Sequence[Mapping[str, Optional[str]]]],
    columns: Mapping[str, Sequence[str]],
    bad: Mapping[str, str],
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "garden.fluid.yaml").write_text(
        yaml.safe_dump(dict(contract), sort_keys=False), encoding="utf-8"
    )
    (tmp_path / "garden.profile-request.yml").write_text(
        yaml.safe_dump(dict(request), sort_keys=False), encoding="utf-8"
    )
    for table, rows in held.items():
        _write_lines(tmp_path / f"{table}.jsonl", columns[table], rows, bad=bad.get(table))
    backend = FakeBackend()
    monkeypatch.setattr(_stats, "load_backend", lambda: backend)


def _follow_argv() -> List[str]:
    return [
        "profile",
        "garden.fluid.yaml",
        "--request",
        "garden.profile-request.yml",
        "--source",
        "plot=plot.jsonl",
        "--source",
        f"{garden.LEASE}={garden.LEASE}.jsonl",
        "--source",
        "plant=plant.jsonl",
        "--privacy-unit",
        "plot",
        "--follow",
        garden.FOLLOW,
        "--rho",
        "1",
        "--release-record",
        "rec.json",
    ]


PRICED_CATALOGUE = (
    {"name": "plant_id", "type": "INT", "required": True},
    {"name": "common_name", "type": "STRING", "required": True},
    {"name": "price", "type": "decimal(10,2)"},
)

COLUMNS = {
    "plot": garden.PLOT_COLUMNS,
    garden.LEASE: garden.LEASE_COLUMNS,
    "plant": garden.PLANT_COLUMNS,
}


def test_a_follow_release_refuses_a_json_lines_number_past_the_scale_of_a_table_it_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _garden(
        tmp_path,
        monkeypatch,
        contract=garden.CONTRACT,
        request=garden.request(history={}),
        held=garden.tables(),
        columns=COLUMNS,
        bad={"plot": "plot_id"},
    )

    assert main(_follow_argv()) != 0

    _is_the_scale_refusal(_said(capsys), "plot_id")
    assert not (tmp_path / "rec.json").exists()


def test_a_follow_release_refuses_a_json_lines_number_past_the_scale_of_a_public_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # the price is declared and not asked for, so only the read of the whole catalogue meets it
    priced_plants = [
        {**row, "price": "2.50"} for row in garden.plants(("11", "12", "13", "14", "15"))
    ]
    _garden(
        tmp_path,
        monkeypatch,
        contract=garden.contract(key_type="INT", plant_schema=PRICED_CATALOGUE),
        request=garden.request(history={}, key_domain="number"),
        held=garden.tables(garden.WHOLE_KEYS, priced_plants),
        columns={**COLUMNS, "plant": ("plant_id", "common_name", "price")},
        bad={"plant": "price"},
    )

    assert main(_follow_argv()) != 0

    _is_the_scale_refusal(_said(capsys), "price")
    assert not (tmp_path / "rec.json").exists()
