# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A live table a plan replaces for its layout: what a plugin says of one.

A provider that cannot change a table's layout in place is told to replace the table by a
``terraform_data`` that holds the layout (the OpenTofu documentation's
``replace_triggered_by`` pattern for a plain value). The plan's summary then counts one
removal and names no reason, and the only word of the data-loss gate was its flag. So a
plugin names each such table, what the replacement takes away and how to keep the table
(:class:`ReplacedLayout`), and the engine puts that into the gate's message
(``cli/_apply_table_layout.py``).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ReplacedLayout:
    """One live table the plan deletes and makes again for its layout."""

    address: str
    #: The table, as the plugin names it (AWS: ``<database>.<table>``).
    table: str
    #: Why, with both layouts, and what goes with the table: one sentence or two.
    why: str
    #: How to keep the table by a change of the contract, ``""`` when the contract already
    #: declares the layout the table has.
    keep: str = ""
    #: The ``terraform_data`` whose record in the state is all that is wrong, ``""`` when the
    #: layouts differ.
    record: str = ""
