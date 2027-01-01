# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A garden shop's product with every part that the data-rules extension holds, in FLUID 0.7.7
and as ``into_extensions`` moves it to 0.8.0, and the files it describes.

Each part says something that can be searched for (:data:`MARKS`), so that a test can tell where
it went.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import yaml

from fluid_build import _forge_extensions as ext

PREVIEW = "0.8.0-preview.1"
RULES = "io.github.agenticstiger.forge.data-rules"

#: One text of each of the six parts: condition, invariants, lifecycle, identifierFormat,
#: sharedAttribute. ``minChildren`` is a number, looked for by its name.
MARKS = (
    "MARKERcondition",
    "MARKERinvariant",
    "MARKERlifecycle",
    "MKFMT",
    "MARKERattribute",
    "minChildren",
    "identifierFormat",
    "sharedAttribute",
)


def _column(name: str, kind: str, **more: Any) -> Dict[str, Any]:
    return {"name": name, "type": kind, **more}


def _expose(name: str, columns: List[Dict[str, Any]], **more: Any) -> Dict[str, Any]:
    shape = {"schema": columns, **more.pop("contract", {})}
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": "local", "format": "csv", "location": {"path": f"data/{name}.csv"}},
        "contract": shape,
        **more,
    }


def old_product() -> Dict[str, Any]:
    """The product in FLUID 0.7.7."""
    stores = _expose(
        "stores",
        [
            _column("store_id", "string", required=True),
            _column("area", "string", sharedAttribute="MARKERattribute"),
        ],
        semantics={
            "name": "stores",
            "entities": [{"name": "store", "type": "primary", "expr": "store_id"}],
        },
    )
    sales = _expose(
        "sales",
        [
            _column(
                "sale_id",
                "string",
                required=True,
                identifierFormat=[{"prefixes": ["MKFMT-"], "mask": "9999"}],
            ),
            _column("store_id", "string"),
            _column("area", "string", sharedAttribute="MARKERattribute"),
            _column("amount", "integer"),
            _column("tax", "integer"),
            _column("total", "integer"),
        ],
        contract={
            "invariants": [
                {"id": "amount_positive", "description": "MARKERinvariant", "check": "amount > 0"}
            ],
            "dq": {
                "rules": [
                    {
                        "id": "total_adds_up",
                        "type": "condition",
                        "severity": "error",
                        "description": "MARKERcondition",
                        "check": "total = amount + tax",
                    },
                    {
                        "id": "sale_has_id",
                        "type": "completeness",
                        "selector": "sale_id",
                        "severity": "error",
                    },
                ]
            },
        },
        semantics={
            "name": "sales",
            "entities": [
                {"name": "sale", "type": "primary", "expr": "sale_id"},
                {"name": "store", "type": "foreign", "expr": "store_id"},
            ],
            "relationships": [
                {
                    "name": "store",
                    "to": "stores",
                    "fromColumns": ["store_id"],
                    "toColumns": ["store_id"],
                    "cardinality": "many_to_one",
                    "minChildren": 1,
                }
            ],
        },
    )
    members = _expose(
        "members",
        [
            _column("member_id", "string", required=True),
            _column("valid_from", "date"),
            _column("valid_to", "date"),
            _column("status", "string"),
            _column("joined", "date"),
        ],
        semantics={
            "name": "members",
            "entities": [
                {
                    "name": "member",
                    "type": "natural",
                    "expr": "member_id",
                    "lifecycle": {
                        "activation": "joined",
                        "currentFlag": {"column": "status", "value": "MARKERlifecycle"},
                    },
                }
            ],
            "dimensions": [
                {
                    "name": name,
                    "type": "time",
                    "typeParams": {"timeGranularity": "day", "validityParams": {edge: True}},
                }
                for name, edge in (("valid_from", "isStart"), ("valid_to", "isEnd"))
            ],
        },
    )
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.shop.sales",
        "name": "Garden shop sales",
        "domain": "retail",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden-shop"}},
        "exposes": [stores, sales, members],
    }


def new_product() -> Dict[str, Any]:
    """The same product in FLUID 0.8.0, each part in the extension."""
    moved, left = ext.into_extensions(old_product())
    assert left == [], left
    return {**moved, "fluidVersion": PREVIEW}


#: The files of the product: ``good`` keeps every rule, ``bad`` breaks the condition, the
#: invariant and the identifier format.
ROWS = {
    "stores": "store_id,area\nS1,north\n",
    "members": "member_id,valid_from,valid_to,status,joined\nM1,2026-01-01,9999-12-31,MARKERlifecycle,2026-01-01\n",
}
SALES = {
    "good": "sale_id,store_id,area,amount,tax,total\nMKFMT-0001,S1,north,10,2,12\n",
    "bad": (
        "sale_id,store_id,area,amount,tax,total\n"
        "MKFMT-0001,S1,north,10,2,12\n"
        "other-2,S1,south,-1,2,7\n"
    ),
}


def write_product(folder: Path, product: Dict[str, Any], rows: str = "good") -> Path:
    """``product`` and its files in ``folder``; the path of the contract."""
    (folder / "data").mkdir(parents=True, exist_ok=True)
    for name, text in {**ROWS, "sales": SALES[rows]}.items():
        (folder / "data" / f"{name}.csv").write_text(text, encoding="utf-8")
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(product, sort_keys=False), encoding="utf-8")
    return path
