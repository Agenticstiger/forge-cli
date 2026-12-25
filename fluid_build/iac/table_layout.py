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

The ``terraform_data`` also fires when it is created, though the table has the layout it
holds: the state was lost, and with it the record. Such a table is kept
(:class:`KnownLayout`): the plan is made again without the reference to the trigger, which is
then only created.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple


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
    #: The ``terraform_data`` (with a space between two) whose record in the state is all that is
    #: wrong, ``""`` when the layouts differ.
    record: str = ""
    #: Whether ``--allow-data-loss`` deletes the table: not where the provider refuses to.
    by_flag: bool = True
    #: Where the flag does not, the command that deletes the table by hand, ``""`` for none.
    delete: str = ""


@dataclass(frozen=True)
class KnownLayout:
    """One live table that has the layout its new trigger is about to record."""

    address: str
    #: The table, as the plugin names it (AWS: ``<database>.<table>``).
    table: str
    #: The table's own ``terraform_data`` that the plan creates, ``""`` for none.
    trigger: str
    #: The layout: ``(column, type)`` of each partition key, in order.
    keys: Tuple[Tuple[str, str], ...]
    #: Triggers the plan creates that other tables name too: this table's reference alone goes.
    shared: Tuple[str, ...] = ()
    #: What the triggers record, as a message names it.
    what: str = "partition keys"
    #: ``(column, type)`` of the live columns whose size a trigger records.
    sizes: Tuple[Tuple[str, str], ...] = ()

    @property
    def triggers(self) -> Tuple[str, ...]:
        """Every ``terraform_data`` the plan creates for the table."""
        return tuple(one for one in (self.trigger, *self.shared) if one)
