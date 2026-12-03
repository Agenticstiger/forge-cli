# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The audit tests build small tables; the synthetic-row minimum is lowered for them and
pinned on its own in ``test_checks.py``."""

from __future__ import annotations

import pytest

from fluid_build.profiler.audit import checks

#: The real minimum, read before any fixture lowers it.
REAL_MIN_SYNTHETIC_ROWS = checks.MIN_SYNTHETIC_ROWS


@pytest.fixture(autouse=True)
def _few_synthetic_rows_are_enough(monkeypatch):
    monkeypatch.setattr(checks, "MIN_SYNTHETIC_ROWS", 1)
