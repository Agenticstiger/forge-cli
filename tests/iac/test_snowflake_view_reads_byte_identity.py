# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The view and grant ordering moves no byte of the module for a contract the schema accepts.

``fluid apply`` refuses a contract the schema does not accept, and no schema version gives a
Snowflake view a body (``bindingLocation`` takes no ``query``, ``view`` or ``statement``, and
there is no top-level ``views``): only ``fluid generate iac`` emits such views. So for every
Snowflake contract in the repository's examples and test fixtures that the schema accepts, the
module emitted with the ordering is byte for byte the module emitted without it.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Tuple

import pytest
import yaml

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.module import build_module
from fluid_build.iac.providers import snowflake_view_reads

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_LOG = logging.getLogger("test.view.reads.bytes")


def _documents(path: Path) -> Iterator[Mapping[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
        loaded = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - a file that is not one contract is not one to compare
        return
    if isinstance(loaded, Mapping) and isinstance(loaded.get("contract"), Mapping):
        loaded = loaded["contract"]  # a plan.json fixture
    if isinstance(loaded, Mapping):
        yield loaded


def _on_snowflake(contract: Mapping[str, Any]) -> bool:
    return any(
        isinstance(expose, Mapping)
        and str((expose.get("binding") or {}).get("platform") or "").lower() == "snowflake"
        for expose in contract.get("exposes") or []
    )


def _schema_valid(contract: Mapping[str, Any]) -> bool:
    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply

    try:
        _gate_contract_for_plan_or_apply(dict(contract), _LOG, command="apply")
    except Exception:  # noqa: BLE001 - refused at apply's gate: not a contract apply emits
        return False
    return True


def _contracts() -> List[Tuple[str, Mapping[str, Any]]]:
    found = []
    for folder in ("examples", "tests"):
        for path in sorted((_ROOT / folder).rglob("*")):
            if path.suffix not in (".yaml", ".yml", ".json") or not path.is_file():
                continue
            for contract in _documents(path):
                if _on_snowflake(contract) and _schema_valid(contract):
                    found.append((str(path.relative_to(_ROOT)), contract))
    return found


def _governed(name: str, *, readers: bool) -> Dict[str, Any]:
    """A schema-valid contract whose module has every resource the ordering reads: a governed
    table (a mask and a row filter), grants on it, and a second table."""
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "LIBRARY", "schema": "LENDING", "table": "LOANS"},
        },
        "contract": {
            "schema": [
                {"name": "LOAN_ID", "type": "integer", "required": True},
                {"name": "MEMBER_EMAIL", "type": "string"},
                {"name": "BRANCH", "type": "string"},
            ]
        },
        "policy": {
            "authz": {
                "columnRestrictions": [
                    {
                        "principal": "role:ANALYST",
                        "columns": ["MEMBER_EMAIL"],
                        "access": "mask",
                        "mask": "last_four",
                    }
                ],
                "rowFilters": [{"principal": "role:ANALYST", "where": "BRANCH = 'NORTH'"}],
                **({"readers": ["role:ANALYST"]} if readers else {}),
            }
        },
    }
    branches = {
        "exposeId": "branches",
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "LIBRARY", "schema": "LENDING", "table": "BRANCHES"},
        },
        "contract": {"schema": [{"name": "BRANCH", "type": "string", "required": True}]},
    }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": f"library.lending.{name}",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "accessPolicy": {"grants": [{"principal": "role:CATALOG", "permissions": ["read"]}]},
        "exposes": [expose, branches],
    }


_GOVERNED = [
    ("governed with readers", _governed("readers", readers=True)),
    ("governed with grants only", _governed("grants", readers=False)),
]
_CONTRACTS = _contracts() + _GOVERNED


def _emitted(contract: Mapping[str, Any]) -> str:
    try:
        return build_module(get_iac_plugin("snowflake"), dict(contract), actions=[])
    except Exception as exc:  # noqa: BLE001 - one the emitter refuses is refused both ways
        return f"refused: {type(exc).__name__}: {exc}"


def test_the_repository_has_schema_valid_snowflake_contracts_to_compare() -> None:
    """Enough of them emit a module (a refusal on both sides would compare equal), and the
    governed ones are schema-valid and have grants and policies for the ordering to read."""
    emitted = [
        name for name, contract in _CONTRACTS if not _emitted(contract).startswith("refused")
    ]
    assert len(emitted) >= 5, emitted
    for name, contract in _GOVERNED:
        assert _schema_valid(contract), name
        module = json.loads(_emitted(contract))["resource"]
        assert module["snowflake_grant_privileges_to_account_role"], name
        assert module["snowflake_table_column_masking_policy_application"], name


@pytest.mark.parametrize("name, contract", _CONTRACTS, ids=[name for name, _ in _CONTRACTS])
def test_the_module_is_byte_identical_without_the_ordering(
    name: str, contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    with_ordering = _emitted(contract)
    monkeypatch.setattr(snowflake_view_reads, "depend_on_read_relations", lambda resources: {})
    monkeypatch.setattr(snowflake_view_reads, "order_grants", lambda resources, reads=None: None)
    assert _emitted(contract) == with_ordering, name
