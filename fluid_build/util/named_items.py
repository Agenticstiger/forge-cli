# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The entry of a list that a text names, as ``exposes[orders]`` does. Standard library only."""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

#: The keys a list item of a contract is named by, in the order they are tried.
ITEM_KEYS = ("exposeId", "id", "name", "productId", "ref")


def position_of(items: Sequence[Any], token: str) -> Optional[int]:
    """The position in ``items`` that ``token`` selects: a position, or an item's name."""
    token = token.strip().strip("'\"")
    if token.isascii() and token.isdigit():
        position = int(token)
        return position if position < len(items) else None
    for key in ITEM_KEYS:
        for position, item in enumerate(items):
            if isinstance(item, Mapping) and str(item.get(key)) == token:
                return position
    return None
