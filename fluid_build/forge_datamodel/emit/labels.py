# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Label values that fit in a tag.

A contract's label becomes a tag on Snowflake and on Databricks, where a value holds at most
256 characters and a longer one is refused.
"""

from __future__ import annotations

from typing import Sequence

MAX_LABEL_VALUE = 256


def joined(names: Sequence[str]) -> str:
    """``names`` as one label value: with commas between them, or as many whole names as a tag
    value holds "and N more". The model file has them all, under ``source_summary``."""
    value = ",".join(names)
    kept = len(names)
    while len(value) > MAX_LABEL_VALUE:
        kept -= 1
        more = f"{len(names) - kept} more"
        value = f"{','.join(names[:kept])} and {more}" if kept else more
    return value


def shortened(text: str) -> str:
    """``text``, or its beginning and "..." where it is longer than a label value."""
    return text if len(text) <= MAX_LABEL_VALUE else text[: MAX_LABEL_VALUE - 3] + "..."
