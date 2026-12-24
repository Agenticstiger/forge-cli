# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The mark of the tests that need ``fluid_provider_sdk``.

Only the package ``fluid-provider-sdk`` holds that module. No extra installs it: ``[sdk]`` brings
``data-product-forge-sdk``, whose module is ``fluid_sdk``. So these tests skip in the test matrix.
The job "Provider SDK tests" of ``ci.yml`` installs the package and sets
``FLUID_REQUIRE_PROVIDER_SDK=1``: there nothing skips, and a missing package fails the job.
``tests/test_ci_provider_sdk.py`` checks that the job names every file that uses the mark.
"""

from __future__ import annotations

import importlib.util
import os

import pytest

REQUIRED = os.environ.get("FLUID_REQUIRE_PROVIDER_SDK") == "1"
HAS_SDK = importlib.util.find_spec("fluid_provider_sdk") is not None

needs_provider_sdk = pytest.mark.skipif(
    not (HAS_SDK or REQUIRED), reason="fluid-provider-sdk not installed"
)
