# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: the tags the emitter writes are on the objects Snowflake reports, and stay there.

Opt in with ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and the ``SNOWFLAKE_*`` sign-in variables
(``tests/iac/_live_snowflake.py``); the run skips itself without them. Every object is
named by the run's live prefix, so the sweep that closes the session finds what a failed
test leaves.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
from typing import Any, Dict, List

import pytest

from fluid_build.attribution import keys
from fluid_build.iac import runner

from .conftest import (
    LIVE_NAMES,
    sf_rows,
    snowflake_plugin,
    stream_action,
    task_action,
)
from .test_snowflake_tags import _applied, _of_type

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "S1"
_QUOTED = 'it\'s a "quoted" \\ value'


def _contract(database: str, warehouse: str, **extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.livetest",
        "name": "Library Loans",
        "version": "1.4.0",
        "domain": "lending",
        "metadata": {"layer": "Silver", "productType": "ADP", "owner": {"team": "catalog-team"}},
        "labels": {"cost-center": "cc-100", "quote-test": _QUOTED},
        "tags": ["circulation"],
        "sovereignty": {"jurisdiction": "CH", "regulatoryFramework": ["GDPR"]},
        "packaging": {"mode": "isolated", "pool": "library-pool"},
        "exposes": [
            {
                "exposeId": "loans",
                "version": "2.1.0",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": database,
                        "schema": _SCHEMA,
                        "table": "LOANS",
                        "warehouse": warehouse,
                    },
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
                "labels": {"retention-class": "long"},
                "policy": {"classification": "Internal"},
            },
            {
                "exposeId": "loans_open",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_view",
                    "location": {
                        "database": database,
                        "schema": _SCHEMA,
                        "view": "LOANS_OPEN",
                        "query": "SELECT 1 AS LOAN_ID",
                    },
                },
            },
        ],
    }
    contract.update(extra)
    return contract


def _actions(database: str) -> List[Dict[str, Any]]:
    return [
        stream_action(database, _SCHEMA, "LOANS", name="LOANS_STREAM"),
        task_action(database, _SCHEMA, os.environ["SNOWFLAKE_WAREHOUSE"], name="ROLLUP_TASK"),
    ]


def _live_tags(conn: Any, database: str, name: str, domain: str) -> Dict[str, str]:
    """The tags set directly on one object, by ``INFORMATION_SCHEMA.TAG_REFERENCES``."""
    rows = sf_rows(
        conn,
        f'SELECT TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("{database}".INFORMATION_SCHEMA.'
        f"TAG_REFERENCES('{name}', '{domain}'))",
    )
    inherited = {"ACCOUNT", "DATABASE", "SCHEMA"}
    return {str(t).upper(): v for t, v, level in rows if str(level).upper() not in inherited}


@pytest.fixture
def warehouse(sf_connection: Any) -> Any:
    name = LIVE_NAMES.snowflake_database("TAGWH")
    try:
        yield name
    finally:
        with contextlib.suppress(Exception):
            sf_rows(sf_connection, f'DROP WAREHOUSE IF EXISTS "{name}"')


def _objects(database: str, warehouse: str) -> Dict[str, Any]:
    q = f'"{database}"."{_SCHEMA}"'
    return {
        "snowflake_table": (f'{q}."LOANS"', "table"),
        # TAG_REFERENCES takes the type "table" for every table-like object, a view included.
        "snowflake_view": (f'{q}."LOANS_OPEN"', "table"),
        "snowflake_stream_on_table": (f'{q}."LOANS_STREAM"', "stream"),
        "snowflake_task": (f'{q}."ROLLUP_TASK"', "task"),
        "snowflake_warehouse": (f'"{warehouse}"', "warehouse"),
    }


def _expected(contract: Dict[str, Any], database: str) -> Dict[str, Dict[str, str]]:
    with keys.use_environment("prod"):
        resources = snowflake_plugin().emit(copy.deepcopy(contract), _actions(database))
    applied = _applied(resources)
    return {rtype: _of_type(applied, rtype) for rtype in _objects(database, "x")}


def _summary(result: Any) -> Dict[str, int]:
    for line in (result.stdout or "").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("type") == "change_summary":
                return obj["changes"]
    return {}


def _why(result: Any) -> str:
    """The errors of a failed OpenTofu command, not its whole JSON stream."""
    found = []
    for line in ((result.stdout or "") + "\n" + (result.stderr or "")).splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("@level") == "error":
                diagnostic = obj.get("diagnostic") or {}
                found.append(f"{diagnostic.get('summary')}: {diagnostic.get('detail')}")
    return " | ".join(found) or (result.stderr or "")[-400:]


def _planned(result: Any) -> List[tuple]:
    """``(resource type, action)`` of every change a plan makes."""
    found = []
    for line in (result.stdout or "").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("type") == "planned_change":
                change = obj["change"]
                found.append((change["resource"]["resource_type"], change["action"]))
    return found


def _apply(project: Any, contract: Dict[str, Any], database: str) -> None:
    with keys.use_environment("prod"):
        project.apply_ok(contract, actions=_actions(database))


def test_live_every_object_carries_the_tags_the_emitter_wrote(
    tofu_project, live_db, warehouse, sf_connection
):
    contract = _contract(live_db, warehouse)
    _apply(tofu_project, contract, live_db)
    expected = _expected(contract, live_db)
    for rtype, (name, domain) in _objects(live_db, warehouse).items():
        live = _live_tags(sf_connection, live_db, name, domain)
        assert live == expected[rtype], rtype
    table = _live_tags(sf_connection, live_db, f'"{live_db}"."{_SCHEMA}"."LOANS"', "table")
    assert table["FLUID_CLASSIFICATION"] == "Internal"
    assert table["QUOTE_TEST"] == _QUOTED
    assert table["FLUID_PRODUCT_ID"] == "library.loans.livetest"
    assert "RETENTION_CLASS" not in _live_tags(
        sf_connection, live_db, f'"{live_db}"."{_SCHEMA}"."LOANS_OPEN"', "table"
    )


def test_live_a_changed_value_is_one_in_place_change_that_loses_no_tag(
    tofu_project, live_db, warehouse, sf_connection
):
    contract = _contract(live_db, warehouse)
    _apply(tofu_project, contract, live_db)
    edited = copy.deepcopy(contract)
    edited["exposes"][0]["policy"]["classification"] = "Public"
    with keys.use_environment("prod"):
        tofu_project.emit(edited, actions=_actions(live_db))
    plan = tofu_project.plan()
    assert plan.ok, _why(plan)
    changes = _summary(plan)
    assert (changes["add"], changes["remove"]) == (0, 0)
    assert [c for c in _planned(plan) if c[0] == "snowflake_tag_association"] == [
        ("snowflake_tag_association", "update")
    ]
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    expected = _expected(edited, live_db)
    for rtype, (name, domain) in _objects(live_db, warehouse).items():
        assert _live_tags(sf_connection, live_db, name, domain) == expected[rtype], rtype
    table = expected["snowflake_table"]
    assert table["FLUID_CLASSIFICATION"] == "Public"


def test_live_a_removed_label_leaves_every_object_and_its_tag(
    tofu_project, live_db, warehouse, sf_connection
):
    contract = _contract(live_db, warehouse)
    _apply(tofu_project, contract, live_db)
    edited = copy.deepcopy(contract)
    del edited["labels"]["cost-center"]
    with keys.use_environment("prod"):
        tofu_project.emit(edited, actions=_actions(live_db))
    assert tofu_project.plan().ok
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    for rtype, (name, domain) in _objects(live_db, warehouse).items():
        assert "COST_CENTER" not in _live_tags(sf_connection, live_db, name, domain), rtype
    assert not sf_rows(
        sf_connection, f'SHOW TAGS LIKE \'COST_CENTER\' IN SCHEMA "{live_db}"."{_SCHEMA}"'
    )


def test_live_a_lost_state_adopts_the_tags_and_keeps_what_a_person_set_on_one(
    tofu_project, live_db, sf_connection
):
    """A table and a view whose state is lost: the tags that exist are adopted, not recreated.

    A task, stream or warehouse is not adopted yet, so this product has none.
    """
    from fluid_build.cli._apply_opentofu_engine import _adopt_existing

    contract = _contract(live_db, "UNUSED_WH")
    contract.pop("packaging")
    contract["exposes"][0]["binding"]["location"].pop("warehouse")
    with keys.use_environment("prod"):
        tofu_project.apply_ok(contract)
    tag = f'"{live_db}"."{_SCHEMA}"."FLUID_LAYER"'
    sf_rows(sf_connection, f"ALTER TAG {tag} ADD ALLOWED_VALUES 'Silver', 'Gold'")
    sf_rows(sf_connection, f"ALTER TAG {tag} SET COMMENT = 'kept by a person'")

    workdir = str(tofu_project.workdir)
    state = runner.tofu_state_list(workdir, env=tofu_project.env)
    assert runner.tofu_state_rm(workdir, state, env=tofu_project.env).ok
    assert not runner.tofu_state_list(workdir, env=tofu_project.env)

    with keys.use_environment("prod"):
        adopted = _adopt_existing(
            snowflake_plugin(),
            contract,
            [],
            workdir,
            tofu_project.env,
            logging.getLogger(__name__),
        )
        tofu_project.emit(contract)
        wanted = {
            f"snowflake_tag.{k}" for k in snowflake_plugin().emit(contract, [])["snowflake_tag"]
        }
    assert wanted <= {block.to for block in adopted}

    plan = tofu_project.plan()
    assert plan.ok, _why(plan)
    assert not [c for c in _planned(plan) if c[0] == "snowflake_tag"]
    final = tofu_project.apply()
    assert final.ok, _why(final)
    shown = sf_rows(
        sf_connection, f'SHOW TAGS LIKE \'FLUID_LAYER\' IN SCHEMA "{live_db}"."{_SCHEMA}"'
    )
    assert "kept by a person" in str(shown[0])
    assert "Silver" in str(shown[0])
