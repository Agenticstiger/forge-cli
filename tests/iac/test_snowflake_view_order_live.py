# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: one apply from nothing makes a table with a row filter and a column mask, a view that
reads it and a grant on the view, each after what it waits for.

The view waits for its table, and the view's grant for the table and its column mask
(``snowflake_view_reads``). The order is read from the events of the apply itself, and the plan
after it finds nothing to do.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database and the role are named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import data_dir, runner
from fluid_build.iac.module import MODULE_FILE_NAME

from .conftest import (
    LIVE_NAMES,
    _drop_database,
    requires_governance_policies,
    sf_rows,
    table_contract,
    view_contract,
)
from .test_iac_snowflake_apply_engine import _apply_args, _write_plan
from .test_snowflake_identifiers_live import _clean

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_LOG = logging.getLogger("test.iac.snowflake.view_order")
_SCHEMA = "LENDING"
_TABLE = "LOANS"
_VIEW = "LOANS_V"
_CID = "library.view_order"


@pytest.fixture
def reader_role(sf_connection: Any) -> Iterator[str]:
    """The role the mask, the row filter and the view's grant name; dropped after."""
    role = f"{LIVE_NAMES.snowflake}_VIEWORDER_R"
    try:
        sf_rows(sf_connection, f'CREATE ROLE IF NOT EXISTS "{role}"')
        yield role
    finally:
        with contextlib.suppress(Exception):
            sf_rows(sf_connection, f'DROP ROLE IF EXISTS "{role}"')


def _contract(database: str, role: str) -> Dict[str, Any]:
    """The view first, then the table it names without its schema and in lower case."""
    contract = table_contract(
        database,
        _SCHEMA,
        _TABLE,
        columns=[
            {"name": "LOAN_ID", "type": "integer"},
            {"name": "CARD_NUMBER", "type": "string"},
            {"name": "BRANCH", "type": "string"},
        ],
        cid=_CID,
    )
    contract["exposes"][0]["policy"] = {
        "authz": {
            "columnRestrictions": [
                {
                    "principal": f"role:{role}",
                    "columns": ["CARD_NUMBER"],
                    "access": "mask",
                    "mask": "last_four",
                }
            ],
            "rowFilters": [{"principal": f"role:{role}", "where": "BRANCH = 'north'"}],
        }
    }
    query = "SELECT LOAN_ID, CARD_NUMBER, BRANCH FROM loans"
    (view,) = view_contract(database, _SCHEMA, _VIEW, query=query, cid=_CID)["exposes"]
    view["policy"] = {"authz": {"readers": [f"role:{role}"]}}
    contract["exposes"].insert(0, view)
    return contract


def _addresses(module: Path) -> Tuple[str, str, str, str]:
    """The addresses of the table, its column mask, the view and the view's grant."""
    resources = json.loads(module.read_text(encoding="utf-8"))["resource"]
    masks = "snowflake_table_column_masking_policy_application"
    grants = "snowflake_grant_privileges_to_account_role"
    (table,) = resources["snowflake_table"]
    (mask,) = resources[masks]
    (view,) = resources["snowflake_view"]
    on_view = "${snowflake_view." + view + ".fully_qualified_name}"
    (grant,) = [
        key
        for key, body in resources[grants].items()
        if (body.get("on_schema_object") or {}).get("object_name") == on_view
    ]
    return (
        f"snowflake_table.{table}",
        f"{masks}.{mask}",
        f"snowflake_view.{view}",
        f"{grants}.{grant}",
    )


def _record_applies(monkeypatch: pytest.MonkeyPatch) -> List[runner.TofuResult]:
    """The result of each ``tofu apply`` the engine runs from here on."""
    results: List[runner.TofuResult] = []
    tofu_apply = runner.tofu_apply

    def recorded(*args: Any, **kwargs: Any) -> runner.TofuResult:
        results.append(tofu_apply(*args, **kwargs))
        return results[-1]

    monkeypatch.setattr(runner, "tofu_apply", recorded)
    return results


def _steps(result: runner.TofuResult) -> List[Tuple[str, str]]:
    """``(event, address)`` of each resource the apply started or completed, in order."""
    return [
        (event["type"], event["hook"]["resource"]["addr"])
        for event in result.events
        if event.get("type") in ("apply_start", "apply_complete")
    ]


def _policy_kinds(conn: Any, database: str) -> List[str]:
    """The kinds of the policies the table uses."""
    rows = sf_rows(
        conn,
        f'SELECT POLICY_KIND FROM TABLE("{database}".INFORMATION_SCHEMA.POLICY_REFERENCES('
        f"REF_ENTITY_NAME => '{database}.{_SCHEMA}.{_TABLE}', REF_ENTITY_DOMAIN => 'table'))",
    )
    return sorted(str(kind) for (kind,) in rows)


def test_live_one_apply_makes_a_view_after_its_table_and_its_grant_after_the_policies(
    reader_role: str,
    sf_connection: Any,
    tofu_env: Dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requires_governance_policies(sf_connection)
    database = LIVE_NAMES.snowflake_database("VIEWORDER")
    contract = _contract(database, reader_role)
    args = _apply_args(_write_plan(tmp_path / "plan.json", contract), tmp_path)
    applied = _record_applies(monkeypatch)
    try:
        assert engine.apply_via_opentofu(args, _LOG) == 0

        target = engine.resolve_state_target(args, contract, "snowflake")
        table, mask, view, grant = _addresses(target.workdir / MODULE_FILE_NAME)
        (result,) = applied
        steps = _steps(result)
        for first, then in ((table, view), (table, grant), (mask, grant)):
            done = steps.index(("apply_complete", first))
            assert done < steps.index(("apply_start", then)), (first, then, steps)

        assert _policy_kinds(sf_connection, database) == ["MASKING_POLICY", "ROW_ACCESS_POLICY"]
        shown = sf_rows(sf_connection, f'SHOW GRANTS ON VIEW "{database}"."{_SCHEMA}"."{_VIEW}"')
        assert any({"SELECT", reader_role} <= {str(value) for value in row} for row in shown), shown

        env = data_dir.env_for(target.workdir, tofu_env)
        _clean(runner.tofu_plan(str(target.workdir), env=env))
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)
