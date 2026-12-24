# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a test does when a DuckDB extension or a database server it needs is missing.

On a laptop it skips. A CI job that provides the thing sets the matching variable to
``1``, and there the test fails instead, so the job cannot pass with every such test
skipped.
"""

from __future__ import annotations

import os

import pytest

#: Set where DuckDB can download its extensions.
EXTENSIONS_VARIABLE = "FLUID_TEST_DUCKDB_EXTENSIONS_REQUIRED"
#: Set where the job starts the Postgres and MySQL servers.
DATABASES_VARIABLE = "FLUID_TEST_LIVE_DATABASES_REQUIRED"


def databases_required() -> bool:
    return os.environ.get(DATABASES_VARIABLE) == "1"


def extension_missing(reason: str) -> BaseException:
    """The exception to raise when an extension is not installable: a failure where the
    job requires them, else a skip."""
    if os.environ.get(EXTENSIONS_VARIABLE) == "1":
        return pytest.fail.Exception(f"{reason}; {EXTENSIONS_VARIABLE}=1", pytrace=False)
    return pytest.skip.Exception(reason)
