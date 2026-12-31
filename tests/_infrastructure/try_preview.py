# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A pytest plugin that makes every suite a test of a preview: each contract of FLUID 0.7 that
a test reads from YAML or JSON is read as the version in ``FLUID_TRY_AS``.

    FLUID_TRY_AS=0.8.0-preview.1 pytest -p tests._infrastructure.try_preview tests/...

It changes the reading in this process only, never the package: a command a test starts in a
process of its own, and a contract a test writes as a Python mapping, keep their version.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Callable

ENV = "FLUID_TRY_AS"


def as_version(value: Any, version: str) -> Any:
    """``value``, its ``fluidVersion`` set to ``version`` when it is a contract of 0.7."""
    if (
        isinstance(value, dict)
        and str(value.get("fluidVersion", "")).startswith("0.7")
        and ("exposes" in value or "id" in value)
    ):
        value["fluidVersion"] = version
    return value


def _reading_as(read: Callable[..., Any], version: str) -> Callable[..., Any]:
    def reads(*args: Any, **kwargs: Any) -> Any:
        return as_version(read(*args, **kwargs), version)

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


def pytest_report_header(config: Any) -> str:
    version = os.environ.get(ENV)
    return f"contracts of FLUID 0.7 are read as {version}" if version else f"{ENV} is not set"
