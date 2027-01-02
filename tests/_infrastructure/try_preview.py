# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A pytest plugin that makes every suite a test of a preview: each contract of FLUID 0.7 that
a test reads from YAML or JSON is read as the version in ``FLUID_TRY_AS``.

    FLUID_TRY_AS=0.8.0-preview.1 pytest -p tests._infrastructure.try_preview tests/...

It changes the reading in this process only, never the package: a command a test starts in a
process of its own, and a contract a test writes as a Python mapping, keep their version. So do
a version that this package does not know, and every contract of a test with the marker
``own_version``: one that holds two versions against each other, or says what an older one does.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Callable, Generator

import pytest

ENV = "FLUID_TRY_AS"
MARKER = "own_version"

#: Whether the test that runs now has :data:`MARKER`.
_as_written = False


def as_version(value: Any, version: str) -> Any:
    """``value``, its ``fluidVersion`` set to ``version`` when it is a contract of a 0.7 that
    the package knows."""
    from fluid_build._schema_versions import is_known

    if (
        isinstance(value, dict)
        and str(value.get("fluidVersion", "")).startswith("0.7")
        and is_known(value["fluidVersion"])
        and ("exposes" in value or "id" in value)
    ):
        value["fluidVersion"] = version
    return value


def _reading_as(read: Callable[..., Any], version: str) -> Callable[..., Any]:
    def reads(*args: Any, **kwargs: Any) -> Any:
        value = read(*args, **kwargs)
        return value if _as_written else as_version(value, version)

    return reads


def install(version: str) -> None:
    """Every contract the two readers of the package hand out names ``version``."""
    from fluid_build import loader
    from fluid_build.util import safe_yaml

    for module, name in ((safe_yaml, "load_yaml_safe"), (loader, "_json_load")):
        read = getattr(module, name)
        reads = _reading_as(read, version)
        # A module that imported the name before now holds the reader itself.
        for holder in list(sys.modules.values()):
            if getattr(holder, "__dict__", {}).get(name) is read:
                setattr(holder, name, reads)


def pytest_configure(config: Any) -> None:
    version = os.environ.get(ENV)
    if version:
        install(version)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Generator[None, object, object]:
    global _as_written
    _as_written = item.get_closest_marker(MARKER) is not None
    try:
        return (yield)
    finally:
        _as_written = False


def pytest_report_header(config: Any) -> str:
    version = os.environ.get(ENV)
    return f"contracts of FLUID 0.7 are read as {version}" if version else f"{ENV} is not set"
