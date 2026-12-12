# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A base install has no DuckDB: it is in the optional ``local`` extra.

The local judge says what to install, as a RuntimeError, before the sandbox imports it: the
sandbox's own ``import duckdb`` would raise a bare ModuleNotFoundError.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist
from fluid_build.providers.local_validation import LocalValidationProvider

pytestmark = pytest.mark.unit


def test_a_connection_without_duckdb_says_what_to_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "duckdb", None)  # `import duckdb` now fails
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})

    with pytest.raises(RuntimeError, match=r"pip install 'duckdb>=1\.5,<3'"):
        provider._connect(allow=DuckDBAllowlist.none())
