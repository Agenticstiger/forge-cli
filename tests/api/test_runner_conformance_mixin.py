# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``RunnerConformance`` runs on its own: a subclass that sets ``runner`` is enough.

Its tests take a ``conformance_ctx`` fixture. The mixin did not define one, so every
subclass, the documented way to use it, stopped at "fixture 'conformance_ctx' not found"
unless it wrote the fixture itself. The mixin now builds the context from the fixture
module named by ``fixtures``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fluid_build.api.conformance import RunnerConformance
from fluid_build.build_runners.duckdb.runner import DuckdbRunner

pytestmark = pytest.mark.unit


class TestDuckdbRunnerConformance(RunnerConformance):
    """The built-in DuckDB runner passes the suite it ships."""

    runner = DuckdbRunner()


class TestTheContextTheMixinBuilds:
    def test_context_has_input_in_a_scratch_folder(self, tmp_path) -> None:
        ctx = TestDuckdbRunnerConformance().build_conformance_ctx(tmp_path)
        assert ctx.workdir == str(tmp_path)
        assert list((tmp_path / "in").glob("*.csv"))
        assert ctx.build_id == "ingest"

    def test_a_fixture_module_without_a_contract_builder_names_what_is_missing(
        self, tmp_path
    ) -> None:
        class Broken(RunnerConformance):
            runner = DuckdbRunner()
            fixtures = "fluid_build.api.conformance.fixtures"

        with pytest.raises(AttributeError, match="minimal_acquisition_contract"):
            Broken().conformance_contract(str(tmp_path))

    def test_the_suite_still_fails_a_runner_that_breaks_the_contract(self, tmp_path) -> None:
        class Drifting:
            name = "drifting"
            calls = 0

            def plan(self, ctx):
                Drifting.calls += 1
                return SimpleNamespace(streams_planned=Drifting.calls)

        class Suite(RunnerConformance):
            runner = Drifting()

        ctx = Suite().build_conformance_ctx(tmp_path)
        with pytest.raises(AssertionError):
            Suite().test_plan_idempotent(ctx)


def test_the_context_does_not_send_lineage_even_with_a_collector_configured(
    tmp_path, monkeypatch
) -> None:
    from fluid_build.build_runners._lineage import NullLineageEmitter

    monkeypatch.setenv("OPENLINEAGE_URL", "http://127.0.0.1:9")
    ctx = TestDuckdbRunnerConformance().build_conformance_ctx(tmp_path)
    assert isinstance(ctx.lineage, NullLineageEmitter)
