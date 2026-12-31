# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The standard-type check reads a column type's name, not its arguments: ``decimal(12,2)``
and ``varchar(255)`` are standard types, and ``fluid test --strict`` does not fail on them."""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest
import yaml

from fluid_build.cli.contract_validation import ContractValidator

pytestmark = pytest.mark.unit


def _warnings(tmp_path: Path, *types: str) -> List[str]:
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.shelves",
        "name": "Library shelves",
        "metadata": {"owner": {"team": "library-data"}},
        "exposes": [
            {
                "exposeId": "books",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "./data/books.csv"},
                },
                "contract": {"schema": [{"name": f"c{n}", "type": t} for n, t in enumerate(types)]},
            }
        ],
    }
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    report = ContractValidator(
        path, use_cache=False, track_history=False, check_data=False
    ).validate()
    return [w.message for w in report.get_warnings() if "Non-standard column type" in w.message]


@pytest.mark.parametrize(
    "declared",
    [
        "decimal(12,2)",
        "DECIMAL(12,2)",
        "numeric(18,4)",
        "Decimal ( 12 , 2 )",
        "varchar(255)",
        "string(10)",
        "float(53)",
        "timestamp(3)",
        "enum('seed', 'tool')",
    ],
)
def test_a_standard_type_with_arguments_is_not_non_standard(tmp_path: Path, declared: str):
    assert _warnings(tmp_path, declared) == []


@pytest.mark.parametrize(
    "declared, shown",
    [
        ("WEIRD_TYPE", "WEIRD_TYPE"),
        ("weird_type(3)", "WEIRD_TYPE(3)"),
        ("mystery(12,2)", "MYSTERY(12,2)"),
    ],
)
def test_an_unknown_type_still_warns_and_shows_what_was_written(
    tmp_path: Path, declared: str, shown: str
):
    assert _warnings(tmp_path, declared) == [f"Non-standard column type '{shown}' in books"]
