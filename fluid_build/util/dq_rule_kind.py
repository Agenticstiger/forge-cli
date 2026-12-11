# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which kind a ``contract.dq.rules[]`` entry is, with no import beyond the standard library.

The commands that only need to tell a condition rule from the other kinds (``fluid plan``, the
typed dq engine, the dbt and ODCS mappers) ask here, so they do not load the ``data_rules``
package, and the SQL and lint code under it, just to read one field.
"""

from __future__ import annotations

from typing import Any, Mapping

#: The ``type`` of a condition rule (``$defs.dqRule``).
CONDITION = "condition"


def is_condition(rule: Any) -> bool:
    """Whether ``rule`` is a ``contract.dq.rules[]`` entry of type condition."""
    if not isinstance(rule, Mapping):
        return False
    kind = rule.get("type")
    return isinstance(kind, str) and kind.strip().lower() == CONDITION
