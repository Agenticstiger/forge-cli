# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A timezone-aware value comes back from DuckDB 1.5 with the ``local`` and ``profile`` extras alone.

DuckDB 1.5 returns ``now()`` or a ``TIMESTAMPTZ`` column through ``pytz``, and pandas 3
(the pandas of Python 3.11 and later) no longer installs it, so the extras name it.
"""

from __future__ import annotations

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from ._ci_workflow import REPO_ROOT

try:  # Python 3.11+
    import tomllib
except ImportError:  # pragma: no cover - the 3.10 leg; ``tomli`` is in the [dev] extra there
    import tomli as tomllib  # type: ignore[no-redef]

pytestmark = pytest.mark.unit


def _extra(name: str) -> list:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    extras = tomllib.loads(text)["project"]["optional-dependencies"]
    return [Requirement(spec) for spec in extras[name]]


@pytest.mark.parametrize("extra", ["local", "profile"])
def test_the_extra_names_pytz(extra: str) -> None:
    pytz = [r for r in _extra(extra) if canonicalize_name(r.name) == "pytz"]
    assert pytz, f"the {extra!r} extra does not name pytz"
    assert pytz[0].specifier.contains("2020.1")


def test_a_timezone_aware_value_comes_back_from_duckdb() -> None:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    try:
        value = con.execute("select now()").fetchone()[0]
    finally:
        con.close()
    assert value.tzinfo is not None
