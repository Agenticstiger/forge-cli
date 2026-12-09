# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One reading of a column's ``labels.references``: ``<product id>[.<expose id>].<column>``.

The label names the column another product holds, the way a foreign key does. Its two forms:

* ``<product id>.<column>``: the product's one expose that has the column and that the reader
  can open;
* ``<product id>.<expose id>.<column>``: that expose of the product, named.

Product ids and expose ids may both hold dots (``$defs.identifier`` allows them), and so the
label alone cannot say where the product id ends. The column is the text after the **last** dot
(as it always was, so a column holding a dot cannot be referenced), and what stands before it, the
*head*, is read against the products a workspace holds: :func:`interpretations`. A head that two
products could own is refused by the caller, never settled by length, so adding a product
to a workspace never changes what an existing label means. The pattern is dbt's two-argument
``ref(package, model)``: an ambiguous name is an error that names the namespace, and ODCS's
shorthand (``schema.property``) with the contract id in front.

Standard library only: seven readers of the label share this module and some of them
sit on the light command path.
"""

from __future__ import annotations

from typing import Any, Collection, List, Mapping, Optional, Tuple


def split_reference(text: Any) -> Optional[Tuple[str, str]]:
    """``(head, column)`` for a ``labels.references`` value, or ``None`` when it is not one.

    The column is the text after the last dot; the head is everything before it, which the
    workspace reads as a product id or as ``<product id>.<expose id>``
    (:func:`interpretations`).
    """
    if not isinstance(text, str):
        return None
    head, _, column = text.strip().rpartition(".")
    head, column = head.strip(), column.strip()
    return (head, column) if head and column else None


def interpretations(
    head: str, products: Mapping[str, Collection[str]]
) -> List[Tuple[str, Optional[str]]]:
    """Every way ``head`` reads as a product, or as an expose of a product.

    ``products`` maps each product id the workspace holds to the expose ids of its contract. A
    reading is ``(product, None)`` when ``head`` is the product id, and ``(product, expose)``
    when ``head`` is the product id, a dot and one of that product's exposes, compared exactly.
    No reading means no product owns the head; two or more mean it is ambiguous.
    """
    readings: List[Tuple[str, Optional[str]]] = []
    if not isinstance(head, str) or not head:
        return readings
    for product, exposes in products.items():
        if head == product:
            readings.append((product, None))
        elif head.startswith(product + "."):
            expose = head[len(product) + 1 :]
            if expose in exposes:
                readings.append((product, expose))
    return readings


__all__ = ["interpretations", "split_reference"]
