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


def _suite(**attributes):
    """A subclass of the mixin for the DuckDB runner, with the given class attributes."""
    return type("Suite", (RunnerConformance,), {"runner": DuckdbRunner(), **attributes})


class TestTheContextTheMixinBuilds:
    def test_context_has_input_in_a_scratch_folder(self, tmp_path) -> None:
        ctx = TestDuckdbRunnerConformance().build_conformance_ctx(tmp_path)
        assert ctx.workdir == str(tmp_path)
        assert list((tmp_path / "in").glob("*.csv"))
        assert ctx.build_id == "ingest"

    @pytest.mark.parametrize(
        ("attributes", "error", "text"),
        [
            (
                {"fixtures": "fluid_build.api.conformance.fixtures"},
                AttributeError,
                "minimal_acquisition_contract",
            ),
            ({"conformance_contract": lambda self, workdir: {}}, AssertionError, "no builds"),
            (
                {"conformance_contract": lambda self, workdir: {"builds": []}},
                AssertionError,
                "no builds",
            ),
        ],
        ids=["no-builder", "no-builds-key", "empty-builds"],
    )
    def test_a_contract_that_cannot_be_built_names_what_is_missing(
        self, tmp_path, attributes, error, text
    ) -> None:
        suite = _suite(**attributes)()
        outcome = pytest.raises(error, suite.build_conformance_ctx, tmp_path)
        assert text in str(outcome.value)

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
    emitter = _suite()().build_conformance_ctx(tmp_path).lineage
    assert type(emitter) is NullLineageEmitter
