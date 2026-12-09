# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --consumer``: a column's sensitivity counts, and an entry is read strictly.

The contract is the gym of ``tests/policy/_consumers.py`` with ``notes`` (public, a restricted
column no rule moves) and ``tips`` (public, a confidential column a rule moves in every row).
A refusal comes before any record is read and before any file is written.
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.profiler import sources
from tests.policy import _consumers
from tests.policy._consumers import COLUMN_CELLS
from tests.policy.test_clearance_strict_entry import BAD_BLOCKS, BAD_ENTRIES
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import rows

pytestmark = pytest.mark.unit

SECRET = "gym-profile-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret
TIER_FLAGS = {
    "full": ["--tier", "full"],
    "coarse": ["--tier", "coarse"],
    "distorted": ["--tier", "distorted"],
    "both": ["--tier", "coarse,distorted"],
}


def _write(path: Any, built: Any) -> None:
    (path / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", SECRET)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, _consumers.with_column_sensitivity())
    _gym.write(tmp_path, rows())
    _gym.write(
        tmp_path,
        [{"lesson": f"l{n % 5}", "fee": f"{10 + n % 7}.50", "visits": n * 3} for n in range(60)],
        "lessons.ndjson",
    )
    _gym.write(
        tmp_path,
        [{"note": f"n{n}", "memo": f"m{n % 4}", "visits": n * 3} for n in range(60)],
        "notes.ndjson",
    )
    _gym.write(
        tmp_path,
        [{"tip_id": n, "amount": f"{10 + n % 90}.50"} for n in range(60)],
        "tips.ndjson",
    )
    _gym.write(
        tmp_path,
        [{"club": f"club{n % 12:02d}", "region": "north"} for n in range(60)],
        "clubs.ndjson",
    )
    _gym.write(
        tmp_path,
        [{"id": n, "ssn": f"s{n % 7}", "score": n * 3} for n in range(60)],
        "pub.ndjson",
    )
    _gym.write(
        tmp_path,
        [{"id": n, "salary": f"{1000 + n * 37}.00"} for n in range(60)],
        "pay.ndjson",
    )
    return tmp_path


@pytest.fixture
def no_reading(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)


def _run(expose: str, *more: str) -> int:
    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--expose",
            expose,
            "--source",
            f"{expose}.ndjson",
            *more,
        ]
    )


def _said(capsys) -> str:
    return " ".join(capsys.readouterr().out.split())


_PROFILE_CELLS = list(COLUMN_CELLS)
_SERVED = [cell for cell in _PROFILE_CELLS if COLUMN_CELLS[cell]]
_REFUSED = [cell for cell in _PROFILE_CELLS if not COLUMN_CELLS[cell]]


@pytest.mark.parametrize(("reader", "table", "tier"), _SERVED)
def test_a_consumer_is_served_what_the_higher_of_class_and_column_allows(
    workspace, reader, table, tier
):
    code = _run(table, "--consumer", reader, *TIER_FLAGS[tier])
    assert code == 0
    assert (workspace / f"{table}.profile.json").exists()


@pytest.mark.parametrize(("reader", "table", "tier"), _REFUSED)
def test_a_consumer_is_refused_what_the_higher_of_class_and_column_is_above(
    workspace, capsys, no_reading, reader, table, tier
):
    code = _run(table, "--consumer", reader, *TIER_FLAGS[tier])
    assert code == 1
    out = _said(capsys)
    assert _consumers.expected_event(reader, table) in out and reader in out and table in out
    assert "nothing: no record was read" in out
    assert not list(workspace.glob("*.profile.json"))


def test_an_external_consumer_cleared_enough_is_still_refused_a_sensitive_column_at_full(
    workspace, capsys, no_reading
):
    code = _run("lessons", "--consumer", "auditor", "--tier", "full")
    assert code == 1
    out = _said(capsys)
    assert "consumer_external_sensitive_full" in out and "nothing: no record was read" in out


def test_the_same_external_consumer_is_served_the_coarse_tier(workspace):
    code = _run("lessons", "--consumer", "auditor", "--tier", "coarse")
    assert code == 0


def test_a_run_without_a_tier_is_full(workspace, capsys, no_reading):
    code = _run("lessons", "--consumer", "desk")
    assert code == 1
    said = _said(capsys)
    assert "consumer_above_clearance" in said


# -- a consumer entry is read strictly ---------------------------------------------------------


def _refused_for(workspace, capsys, entries: Any, event: str = "consumer_declaration_invalid"):
    _write(workspace, _consumers.with_listed(entries))
    code = _run("dues", "--consumer", "c")
    assert code == 1
    out = _said(capsys)
    assert event in out and "consumer_unknown" not in out
    assert "nothing: no record was read" in out
    assert not list(workspace.glob("*.profile.json"))
    return out


@pytest.mark.parametrize(("entry", "named"), BAD_ENTRIES)
def test_an_entry_not_stated_well_is_refused_before_anything_is_read(
    workspace, capsys, no_reading, entry, named
):
    out = _refused_for(workspace, capsys, [entry])
    assert "'c'" in out and named in out


@pytest.mark.parametrize("block", BAD_BLOCKS)
def test_a_malformed_block_is_refused_as_malformed(workspace, capsys, no_reading, block):
    out = _refused_for(workspace, capsys, block)
    assert "malformed" in out


def test_the_misspelt_clearance_no_longer_serves_a_confidential_table_at_full(
    workspace, capsys, no_reading
):
    out = _refused_for(
        workspace, capsys, [{"name": "c", "type": "application", "clearence": "public"}]
    )
    assert "clearence" in out


def test_a_consumer_that_states_neither_field_is_served_as_before(workspace):
    _write(workspace, _consumers.with_listed([{"name": "c", "type": "application"}]))
    code = _run("clubs", "--consumer", "c", "--out", "with.json")
    assert code == 0
    code = _run("clubs", "--out", "without.json")
    assert code == 0
    assert (workspace / "with.json").read_bytes() == (workspace / "without.json").read_bytes()


def test_a_restricted_column_of_a_public_table_does_not_reach_a_public_reader_at_coarse(
    workspace, capsys, no_reading
):
    code = _run("pub", "--consumer", "outsider", "--tier", "coarse")
    assert code == 1
    said = _said(capsys)
    assert "consumer_restricted_never_leaves" in said
    assert not list(workspace.glob("*.profile.json"))
    code = _run("pub", "--consumer", "reader", "--tier", "coarse")
    assert code == 1
    assert not list(workspace.glob("*.profile.json"))


def test_a_summary_with_no_label_is_refused_to_a_reader_below_what_it_sums(
    tmp_path, monkeypatch, capsys, no_reading
):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, _consumers.with_unlabelled_summary())
    for tier in ("full", "coarse"):
        code = _run("club", "--consumer", "desk", "--tier", tier)
        assert code == 1
        out = _said(capsys)
        assert "consumer_above_clearance" in out and "dues_total" in out
    assert not list(tmp_path.glob("*.profile.json"))
