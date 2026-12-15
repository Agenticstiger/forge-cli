# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Shared fixtures for the copilot tests."""

import pytest


@pytest.fixture(autouse=True)
def _run_in_a_scratch_directory(tmp_path, monkeypatch):
    """Run every copilot test in its own directory, with no run id from the environment.

    The coordinator writes its checkpoints and the enrichment files to ``.fluid/agents/<run-id>/``
    relative to the working directory. A test that does not move away from the checkout leaves
    those files in it, where the next run reads them back (the run id file there decides the
    folder). The directory is ``tmp_path``, so a test that wants its own place still uses it.
    """
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)
    monkeypatch.chdir(tmp_path)
