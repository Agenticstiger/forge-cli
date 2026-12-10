# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid doctor`` names the DuckDB range forge supports."""

from __future__ import annotations

import importlib
import types

import pytest

from fluid_build.cli.ops import doctor
from fluid_build.cli.ops.doctor import DoctorScope, Severity

pytestmark = pytest.mark.unit


def _check(monkeypatch: pytest.MonkeyPatch, module: object) -> doctor.DoctorCheckResult:
    monkeypatch.setattr(importlib, "import_module", lambda name: module)
    return doctor._check_python_module("duckdb", DoctorScope.INGESTION)


def test_a_supported_duckdb_is_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _check(monkeypatch, types.SimpleNamespace(__version__="1.5.6"))

    assert result.severity is Severity.OK


def test_duckdb_2_is_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _check(monkeypatch, types.SimpleNamespace(__version__="2.0.1"))

    assert result.severity is Severity.OK


def test_a_missing_duckdb_is_told_the_supported_range(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(name: str) -> object:
        raise ModuleNotFoundError("No module named 'duckdb'")

    monkeypatch.setattr(importlib, "import_module", refuse)

    result = doctor._check_python_module("duckdb", DoctorScope.INGESTION)

    assert "duckdb>=1.5,<3" in result.fix


def test_a_duckdb_newer_than_the_sandbox_supports_is_told_the_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _check(monkeypatch, types.SimpleNamespace(__version__="3.0.0"))

    assert result.severity is not Severity.OK
    assert "duckdb>=1.5,<3" in result.fix


def test_a_duckdb_older_than_the_sandbox_supports_is_told_the_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _check(monkeypatch, types.SimpleNamespace(__version__="1.4.3"))

    assert result.severity is not Severity.OK
    assert "duckdb>=1.5,<3" in result.fix
