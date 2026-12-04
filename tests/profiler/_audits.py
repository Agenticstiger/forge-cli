# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The tests that run the history release's integer-program audits at their full size.

Each reads a whole budget of integer programs, so the default test run skips them; the profiler's
own CI job (``FLUID_PROFILE_AUDITS=1``) and the oracle's (``FLUID_PROFILE_ORACLE=full``) run them.
"""

from __future__ import annotations

import os

import pytest

FULL_AUDITS = (
    os.environ.get("FLUID_PROFILE_AUDITS") == "1"
    or os.environ.get("FLUID_PROFILE_ORACLE") == "full"
)

needs_audits = pytest.mark.skipif(
    not FULL_AUDITS, reason="set FLUID_PROFILE_AUDITS=1 to run the release's full audits"
)
