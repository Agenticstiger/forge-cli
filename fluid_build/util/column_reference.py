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

import os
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


#: The operator's comma-separated product ids whose tables a reference rule may read besides the
#: contract itself and the products its ``consumes[]`` lists. A project's dotenv files cannot set
#: it: every ``*_ALLOWLIST`` name is protected (``credentials/protected_env.py``).
REFERENCE_ALLOWLIST_ENV = "FLUID_QUALITY_REFERENCE_ALLOWLIST"


class ReferenceScope:
    """The products whose tables a contract's reference rules may read.

    They are the contract itself, each ``consumes[].productId``, and the products the operator
    lists in :data:`REFERENCE_ALLOWLIST_ENV`. The label is written by the contract's author and
    ``fluid test`` runs it with the operator's credentials, so the label alone never widens what
    a rule reads. A resolver asks :meth:`refusal` about the product it is about to read, as it
    reads the head, before any query or file grant: Databricks takes the whole head as the
    product id, and the local provider the product the workspace chose. dbt bounds its
    ``relationships`` test the same way: ``to:`` is a ``ref()`` or ``source()``, a node the
    project declares.
    """

    __slots__ = ("own", "consumed", "operator")

    def __init__(
        self, own: Any = "", consumed: Collection[str] = (), operator: Collection[str] = ()
    ) -> None:
        self.own = own if isinstance(own, str) else ""
        self.consumed = tuple(sorted({p for p in consumed if isinstance(p, str) and p}))
        self.operator = tuple(sorted({p for p in operator if isinstance(p, str) and p}))

    @classmethod
    def of(cls, contract: Any, environ: Optional[Mapping[str, str]] = None) -> "ReferenceScope":
        """The scope of ``contract``, with the operator's list from ``environ`` (this process's
        environment by default)."""
        env = os.environ if environ is None else environ
        doc = contract if isinstance(contract, Mapping) else {}
        entries = doc.get("consumes")
        consumed = [
            str(entry.get("productId")).strip()
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, Mapping) and entry.get("productId")
        ]
        own = doc.get("id")
        operator = [part.strip() for part in env.get(REFERENCE_ALLOWLIST_ENV, "").split(",")]
        return cls(own.strip() if isinstance(own, str) else "", consumed, operator)

    def allows(self, product: str) -> bool:
        """Whether a reference rule may read a table of ``product``."""
        return bool(product) and (
            product == self.own or product in self.consumed or product in self.operator
        )

    def may_name(self, head: str) -> bool:
        """Whether ``head`` can read as an allowed product or one of its exposes (no I/O): a
        head that cannot is refused before the workspace is read at all."""
        products = ([self.own] if self.own else []) + list(self.consumed) + list(self.operator)
        return any(head == p or head.startswith(p + ".") for p in products)

    def refusal(self, product: str) -> Optional[str]:
        """Why a rule may not read ``product``, with the fix, or ``None`` when it may."""
        if self.allows(product):
            return None
        return (
            f"{product} is not this product and consumes[] does not list it (list it in "
            f"consumes[], or, as the operator, in {REFERENCE_ALLOWLIST_ENV})"
        )


def reference_refusal(scope: Optional[ReferenceScope], product: str) -> Optional[str]:
    """:meth:`ReferenceScope.refusal`, or the refusal of every product when no scope was given:
    a resolver that does not know whose contract it checks reads no other product."""
    if scope is None:
        return (
            f"{product} cannot be checked: this check was given no contract to scope its "
            "references to"
        )
    return scope.refusal(product)


__all__ = [
    "REFERENCE_ALLOWLIST_ENV",
    "ReferenceScope",
    "interpretations",
    "reference_refusal",
    "split_reference",
]
