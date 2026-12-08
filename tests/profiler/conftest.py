# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the profiler tests."""

from __future__ import annotations

import pytest

from fluid_build.profiler import sources


@pytest.fixture
def no_reading(monkeypatch):
    """Fail the test when a record is read: what a refusal made before reading must hold."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)


@pytest.fixture
def reads(monkeypatch):
    """The sources read from: each call of ``read_columns`` is recorded."""
    found = []
    real = sources.read_columns

    def counting(*args, **kwargs):
        found.append(args[0])
        return real(*args, **kwargs)

    monkeypatch.setattr(sources, "read_columns", counting)
    return found
