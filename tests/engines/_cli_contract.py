# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A minimal contract file for the tests that run ``fluid generate transformation``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_BARE_PRODUCT = yaml.safe_load(
    "fluidVersion: 0.7.2\n"
    "kind: DataProduct\n"
    "id: sales.orders\n"
    "name: Orders\n"
    "metadata: {layer: Gold, owner: {team: sales}}\n"
    "exposes: []\n"
)


def write_contract(folder: Path, **fields: Any) -> Path:
    """``contract.fluid.yaml`` in ``folder``: a bare data product with ``fields`` on top."""
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump({**_BARE_PRODUCT, **fields}, sort_keys=False), "utf-8")
    return path
