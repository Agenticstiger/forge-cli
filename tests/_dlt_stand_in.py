# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A stand-in for dlt that leaves the real one usable for the tests after it."""

from __future__ import annotations

import sys
from types import ModuleType
from typing import Any

import pytest


def stand_in_for_dlt(monkeypatch: pytest.MonkeyPatch, **parts: Any) -> None:
    """Until the test ends, ``dlt`` is a module that holds ``parts`` and nothing else.

    Where dlt is installed, its own modules (``dlt.common`` and so on) are out of reach as well.
    With only the name ``dlt`` replaced, ``from dlt.common... import`` still found them, and dlt
    then loaded its plugins below the stand-in. That fails with no more than a warning, and dlt
    keeps the empty list for the rest of the process.
    """
    for name in [name for name in sys.modules if name.startswith("dlt.")]:
        monkeypatch.delitem(sys.modules, name)
    stand_in = ModuleType("dlt")
    vars(stand_in).update(parts)
    monkeypatch.setitem(sys.modules, "dlt", stand_in)
