# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a lost-state re-apply over an object of a type forge does not adopt fails with the
provider's "already exists", and the failure carries the hint that names the object.

Opt in with ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and the ``SNOWFLAKE_*`` sign-in variables
(``tests/iac/_live_snowflake.py``). Each database is named by the run's live prefix
(``LIVE_NAMES``) and dropped at the end.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError

from .conftest import (
    LIVE_NAMES,
    _drop_database,
    requires_governance_policies,
    sf_rows,
    table_contract,
)
from .test_iac_snowflake_apply_engine import _apply_args, _write_plan

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_LOG = logging.getLogger("test.iac.snowflake.brownfield")


def _forget_state(root: Path) -> None:
    """Delete the local state, as a run on a new machine finds it."""
    for path in root.rglob("terraform.tfstate*"):
        if path.is_file():
            path.unlink()
    assert not [p for p in root.rglob("terraform.tfstate*") if p.is_file()]


#: case -> (the word the hint uses for the type, what the contract adds)
_CASES = {
    "warehouse": "warehouse",
    "stream": "stream",
    "masking-policy": "masking policy",
    "procedure": "procedure",
    "function": "function",
    "view": "view",
}


def _contract(case: str, database: str, warehouse: str = "") -> Dict[str, Any]:
    contract = table_contract(database, "S1", "LOANS", cid="library.brownfield")
    if case == "warehouse":
        contract["packaging"] = {"mode": "isolated", "pool": "civic-pool"}
        contract["exposes"][0]["binding"]["location"]["warehouse"] = warehouse
    elif case == "stream":
        contract["streams"] = [{"name": "LOANS_STREAM", "source_table": "LOANS"}]
    elif case == "masking-policy":
        # A mask the access declarations derive: the policy gets a name of the module's making.
        contract["exposes"][0]["binding"]["principals"] = {"group:volunteers": "PUBLIC"}
        contract["exposes"][0]["policy"] = {
            "authz": {
                "columnRestrictions": [
                    {
                        "principal": "group:volunteers",
                        "columns": ["LABEL"],
                        "access": "mask",
                        "mask": "last_four",
                    }
                ]
            }
        }
    elif case == "view":
        contract["views"] = [{"name": "RECENT_V", "query": "SELECT 1 AS ONE"}]
    elif case == "procedure":
        contract["build"] = {
            "procedures": [
                {
                    "name": "PING_PROC",
                    "language": "SQL",
                    "parameters": [{"name": "N", "type": "NUMBER"}],
                    "body": "BEGIN RETURN 'ok'; END;",
                }
            ]
        }
    elif case == "function":
        contract["build"] = {
            "udfs": [
                {
                    "name": "DOUBLE_FN",
                    "language": "SQL",
                    "return_type": "NUMBER",
                    "parameters": [{"name": "N", "type": "NUMBER"}],
                    "body": "N * 2",
                }
            ]
        }
    return contract


@pytest.mark.parametrize("case", sorted(_CASES))
def test_live_a_lost_state_reapply_fails_with_a_hint_that_names_the_object(
    case: str, sf_connection: Any, tmp_path: Path
) -> None:
    if case == "masking-policy":
        requires_governance_policies(sf_connection)
    database = LIVE_NAMES.snowflake_database("BROWN")
    warehouse = f"{LIVE_NAMES.snowflake}_WH_{uuid.uuid4().hex[:8].upper()}"
    contract = _contract(case, database, warehouse)
    args = _apply_args(_write_plan(tmp_path / "plan.json", contract), tmp_path)
    try:
        assert engine.apply_via_opentofu(args, _LOG) == 0
        _forget_state(tmp_path)
        with pytest.raises(CLIError) as failed:
            engine.apply_via_opentofu(args, _LOG)
        assert failed.value.event == "opentofu_apply_failed"
        word = _CASES[case]
        hints = [x for x in failed.value.suggestions if f"forge does not adopt a {word}" in x]
        assert hints, failed.value.suggestions
        # A warehouse lives at account level: its name stands alone, the others sit in the database.
        named = f"The {word} {warehouse} " if case == "warehouse" else f"The {word} {database}."
        assert named in hints[0]
        assert "Forge changes nothing itself." in hints[0]
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)
        with contextlib.suppress(Exception):
            sf_rows(sf_connection, f'DROP WAREHOUSE IF EXISTS "{warehouse}"')
