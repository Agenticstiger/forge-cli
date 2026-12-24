# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a contract's certification is the tag ``FLUID_CERTIFICATION`` on the table Snowflake
reports, follows the declaration, and leaves the plan clean.

Opt in with ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and the ``SNOWFLAKE_*`` sign-in variables
(``tests/iac/_live_snowflake.py``); the run skips itself without them. The database comes from
the ``live_db`` fixture, named by the run's live prefix (``tests/iac/_live_names.py``) and
dropped with it, so the sweep that closes the session finds what a failed test leaves.
"""

from __future__ import annotations

import contextlib
import copy
import json
from typing import Any, Dict, Optional

import pytest

from fluid_build.attribution import keys
from fluid_build.iac import runner
from fluid_build.iac.providers import snowflake_tags

from .conftest import sf_exists, sf_rows, snowflake_plugin

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "S1"
_TAG = "FLUID_CERTIFICATION"


def _contract(database: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.members.certlive",
        "name": "Gym Members",
        "version": "1.0.0",
        "domain": "fitness",
        "metadata": {"layer": "Silver", "owner": {"team": "front-desk"}},
        "labels": {},
        "exposes": [
            {
                "exposeId": "members",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": "MEMBERS"},
                },
                "contract": {"schema": [{"name": "MEMBER_ID", "type": "integer"}]},
            }
        ],
    }


def _certified(database: str) -> Dict[str, Any]:
    contract = _contract(database)
    contract["exposes"][0]["labels"] = {"certification": "certified"}
    return contract


def _deprecated(database: str) -> Dict[str, Any]:
    contract = _certified(database)
    contract["exposes"][0]["lifecycle"] = {"state": "deprecated"}
    return contract


def _live_tag(conn: Any, database: str, tag: str = _TAG) -> Optional[str]:
    """The value of the tag (``FLUID_CERTIFICATION``) set on the members table itself, or
    ``None``."""
    rows = sf_rows(
        conn,
        "SELECT TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("
        f'"{database}".INFORMATION_SCHEMA.TAG_REFERENCES(\'"{database}"."{_SCHEMA}"."MEMBERS"\', '
        "'table'))",
    )
    for name, value, level in rows:
        if str(name).upper() == tag and str(level).upper() == "TABLE":
            return None if value is None else str(value)
    return None


def _summary(result: Any) -> Dict[str, int]:
    for line in (result.stdout or "").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("type") == "change_summary":
                return obj["changes"]
    return {}


def _why(result: Any) -> str:
    found = []
    for line in ((result.stdout or "") + "\n" + (result.stderr or "")).splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("@level") == "error":
                diagnostic = obj.get("diagnostic") or {}
                found.append(f"{diagnostic.get('summary')}: {diagnostic.get('detail')}")
    return " | ".join(found) or (result.stderr or "")[-400:]


def _apply(project: Any, contract: Dict[str, Any]) -> None:
    with keys.use_environment("prod"):
        project.apply_ok(contract)


def _reapply(project: Any, contract: Dict[str, Any]) -> None:
    with keys.use_environment("prod"):
        project.emit(contract)
    plan = project.plan()
    assert plan.ok, _why(plan)
    applied = project.apply()
    assert applied.ok, _why(applied)


def _assert_replan_clean(project: Any, contract: Dict[str, Any]) -> None:
    """``+0 ~0 -0``: nothing to add, change or remove."""
    with keys.use_environment("prod"):
        project.emit(contract)
    plan = project.plan()
    assert plan.ok, _why(plan)
    changes = _summary(plan)
    assert (changes.get("add", 0), changes.get("change", 0), changes.get("remove", 0)) == (0, 0, 0)


def test_live_a_certified_label_sets_the_tag_on_the_table_and_the_replan_is_clean(
    tofu_project, live_db, sf_connection
):
    contract = _certified(live_db)
    _apply(tofu_project, contract)
    assert _live_tag(sf_connection, live_db) == "certified"
    _assert_replan_clean(tofu_project, contract)


def test_live_a_deprecated_state_changes_the_value_and_the_replan_is_clean(
    tofu_project, live_db, sf_connection
):
    _apply(tofu_project, _certified(live_db))
    assert _live_tag(sf_connection, live_db) == "certified"
    deprecated = _deprecated(live_db)
    _reapply(tofu_project, deprecated)
    assert _live_tag(sf_connection, live_db) == "deprecated"
    _assert_replan_clean(tofu_project, deprecated)


def test_live_removing_the_declaration_removes_the_association(
    tofu_project, live_db, sf_connection
):
    contract = _certified(live_db)
    _apply(tofu_project, contract)
    assert _live_tag(sf_connection, live_db) == "certified"
    bare = copy.deepcopy(contract)
    del bare["exposes"][0]["labels"]
    _reapply(tofu_project, bare)
    assert _live_tag(sf_connection, live_db) is None
    _assert_replan_clean(tofu_project, bare)


def test_live_an_upgrade_from_the_label_tag_moves_the_table_to_the_new_tag(
    tofu_project, live_db, sf_connection, monkeypatch
):
    """A product applied while the label became a tag named ``CERTIFICATION`` moves to
    ``FLUID_CERTIFICATION``: the old tag and its association go, the new one is set, and the plan
    after is clean. (This applies with ``tofu`` directly, so the data-loss gate that the next
    ``fluid apply`` meets is not part of it.)"""
    contract = _certified(live_db)
    with monkeypatch.context() as as_before:
        as_before.setattr(snowflake_tags, "CERTIFICATION_LABEL", "not-the-label")
        _apply(tofu_project, contract)
    assert _live_tag(sf_connection, live_db, "CERTIFICATION") == "certified"
    assert _live_tag(sf_connection, live_db) is None
    _reapply(tofu_project, contract)
    assert _live_tag(sf_connection, live_db, "CERTIFICATION") is None
    assert _live_tag(sf_connection, live_db) == "certified"
    _assert_replan_clean(tofu_project, contract)


def test_live_the_old_tag_stays_with_nothing_assigned_when_it_leaves_the_state_first(
    tofu_project, live_db, sf_connection, monkeypatch
):
    """The way through the data-loss gate that keeps the old tag: ``tofu state rm`` of the old
    ``CERTIFICATION`` tag, then the new module. Its associations go, the tag object stays in
    Snowflake with nothing assigned, and ``FLUID_CERTIFICATION`` is set."""
    contract = _certified(live_db)
    with monkeypatch.context() as as_before:
        as_before.setattr(snowflake_tags, "CERTIFICATION_LABEL", "not-the-label")
        _apply(tofu_project, contract)
        old = snowflake_plugin().emit(copy.deepcopy(contract), [])["snowflake_tag"]
    (old_key,) = [key for key, body in old.items() if body["name"] == "CERTIFICATION"]
    address = f"snowflake_tag.{old_key}"
    assert address in tofu_project.state()
    assert _live_tag(sf_connection, live_db, "CERTIFICATION") == "certified"

    removed = runner.tofu_state_rm(str(tofu_project.workdir), [address], env=tofu_project.env)
    assert removed.ok, removed.stderr or removed.stdout
    _reapply(tofu_project, contract)

    assert _live_tag(sf_connection, live_db, "CERTIFICATION") is None
    assert sf_exists(
        sf_connection, "TAGS", "CERTIFICATION", in_clause=f'IN SCHEMA "{live_db}"."{_SCHEMA}"'
    )
    assert _live_tag(sf_connection, live_db) == "certified"
    _assert_replan_clean(tofu_project, contract)
