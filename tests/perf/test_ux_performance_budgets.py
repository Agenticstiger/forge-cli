# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Performance budgets — assert key UX-felt operations stay snappy.

These bounds are deliberately generous (CI machines vary). The goal is to
catch regressions, not to police absolute speed. A 5x degradation surfaces
loudly; a 10% slowdown is allowed to pass.

LIVES IN ``tests/perf/`` FOR A REASON, and moving it back out will make it
flaky again. ci.yml runs the main suite under ``-n auto`` and ``--ignore``s
this directory, then runs it serially in its own step, because a wall-clock
budget measured while N xdist workers contend for the same CPU is not a
measurement of the code. This file spent its life in ``tests/ux/`` and so ran
parallel: the state-store round trip, ~0.05s serially, was measured at 0.727s
against its 0.5s budget on a loaded runner and failed a pull request that had
touched nothing near it. That is a 14x inflation from contention alone, which
no threshold can be tuned around — the budget was never wrong, its neighbours
were.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from fluid_build.api.schema import SchemaColumn, SchemaPolicy
from fluid_build.api.state import Cursor
from fluid_build.build_runners._acquisition_common import utc_now_iso
from fluid_build.build_runners._fingerprint import fingerprint_from_columns
from fluid_build.build_runners._schema_evolution import resolve
from fluid_build.build_runners._state import FileStateStore
from fluid_build.cli.ops.doctor import DoctorScope, run_doctor
from tests._growth_support import cost_of


class TestPerformanceBudgets:
    def test_validate_only_under_3s(self):
        from fluid_build.schema_manager import FluidSchemaManager

        contract = {
            "fluidVersion": "0.7.3",
            "kind": "DataProduct",
            "id": "bronze.perf",
            "name": "Perf",
            "metadata": {"layer": "Bronze", "owner": {"team": "t", "email": "x@y.z"}},
            "builds": [
                {
                    "id": "ingest",
                    "pattern": "acquisition",
                    "engine": "duckdb",
                    "capabilities": ["full_refresh"],
                    "properties": {
                        "source": {
                            "kind": "filesystem",
                            "connection": {"uri": "/tmp/x"},
                            "mode": "full_refresh",
                            "reader": {"format": "csv", "options": {"header": True}},
                        },
                        "sink": {"format": "parquet"},
                    },
                    "outputs": ["d"],
                }
            ],
            "exposes": [
                {
                    "exposeId": "d",
                    "kind": "table",
                    "binding": {"platform": "local", "format": "parquet"},
                    "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
                }
            ],
        }
        mgr = FluidSchemaManager()
        t0 = time.perf_counter()
        mgr.validate_contract(contract, "0.7.3", offline_only=True)
        elapsed = time.perf_counter() - t0
        # Generous 3s ceiling; typical run is under 50ms.
        assert elapsed < 3.0, f"validate took {elapsed:.3f}s (>3s budget)"

    def test_state_store_round_trip_under_500ms(self, tmp_path: Path):
        # CPU time of this process, the least of three runs: the writes wait on the disk, which
        # another process on a shared runner can keep busy, and that wait is not the store's own.
        store = FileStateStore(tmp_path)

        def round_trips(_: object) -> None:
            for i in range(100):
                cursor = Cursor(stream=f"s{i}", value={"i": i}, updated_at=utc_now_iso())
                store.set_cursor("p", "b", cursor)
                store.get_cursor("p", "b", f"s{i}")

        cost = cost_of(lambda _size: None, round_trips, 0, rounds=3)
        assert cost < 0.5, f"100 cursor round-trips cost {cost:.3f} CPU seconds"

    # The two budgets below are work on values in memory: they count this process's CPU time,
    # the least of three runs, so another process on a shared runner cannot spend them.

    def test_fingerprint_under_100ms_for_50_columns(self):
        cols = [{"name": f"c{i}", "type": "varchar"} for i in range(50)]

        def fingerprints(_: object) -> None:
            for _ in range(100):
                fingerprint_from_columns(cols)

        cost = cost_of(lambda _size: None, fingerprints, 0, rounds=3)
        assert cost < 0.5, f"100 fingerprint calls cost {cost:.3f} CPU seconds"

    def test_schema_evolution_decision_under_50ms(self):
        baseline = [SchemaColumn(name=f"c{i}", type="int") for i in range(50)]
        current = baseline + [SchemaColumn(name="extra", type="varchar")]

        def resolves(_: object) -> None:
            for _ in range(100):
                resolve(baseline, current, SchemaPolicy.EVOLVE_SAFE)

        cost = cost_of(lambda _size: None, resolves, 0, rounds=3)
        assert cost < 0.5, f"100 schema-evolution resolves cost {cost:.3f} CPU seconds"

    def test_doctor_all_scope_under_3s(self):
        t0 = time.perf_counter()
        report = run_doctor(DoctorScope.ALL)
        elapsed = time.perf_counter() - t0
        assert elapsed < 3.0, f"doctor all took {elapsed:.3f}s"
        assert report.results, "doctor returned no results"
