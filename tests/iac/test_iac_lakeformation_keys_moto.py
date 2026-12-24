# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A state from before Lake Formation addresses named their database, followed with real
OpenTofu against moto: no grant and no tag association is destroyed, whatever the state
holds, and the plan after it is empty.

The module of an earlier release is this one with each resource at its earlier address and no
``moved`` block. The pairs are read from the plan ``tofu show -json`` prints and written with
the engine's own ``cli/_apply_same_objects.py``; ``test_iac_lakeformation_keys.py`` runs the
engine around them with ``tofu`` faked. Data cells filters are left out: moto has no
``CreateDataCellsFilter``.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed;
``iac-tests.yml`` Stage 1 installs both and fails if this file only skipped.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Sequence, Set, Tuple

import pytest

from fluid_build.cli import _apply_same_objects as same
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.same_objects import SameObjects
from tests.iac.test_iac_lakeformation_tags_moto import (  # noqa: F401 - two are fixtures
    _applied,
    _emit,
    _have_moto_server,
    _init,
    _lakeformation,
    _plans_no_change,
    _tofu,
    _write,
    moto_endpoint,
    tofu_env,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.aws,
    pytest.mark.provider,
    pytest.mark.skipif(
        runner.tofu_path() is None or not _have_moto_server(),
        reason="needs `tofu` on PATH + moto server extra (pip install 'moto[glue,server]')",
    ),
]

READER = "arn:aws:iam::123456789012:role/reader"


@pytest.fixture(autouse=True)
def _revoke_answers_as_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    """AWS refuses to revoke what a principal does not hold, and the provider revokes again
    until it hears that. moto accepts each revoke, so no destroy of a grant would end."""
    from moto.lakeformation.exceptions import InvalidInput
    from moto.lakeformation.models import LakeFormationBackend, Permission

    revoke = LakeFormationBackend.revoke_permissions

    def answer(self: Any, **asked: Any) -> None:
        wanted = Permission(asked["principal"], asked["resource"], [], [])
        catalog = self.grants.get(asked["catalog_id"])
        if not any(map(wanted.equal_principal_and_resouce, catalog.permissions if catalog else ())):
            raise InvalidInput("No permissions revoked. Grantee has no permissions on the resource")
        revoke(self, **asked)

    monkeypatch.setattr(LakeFormationBackend, "revoke_permissions", answer)


CID = "gym_passes"
GRANTS, TAGS = "aws_lakeformation_permissions", "aws_lakeformation_resource_lf_tags"
OLD_GRANT, OLD_TAGS = f"{GRANTS}.{CID}_lf_grant_orders_0", f"{TAGS}.{CID}_lf_tags_orders"


def _contract(*databases: str, readers: Sequence[str] = (READER,)) -> Dict[str, Any]:
    def expose(database: str) -> Dict[str, Any]:
        grants = [{"principal": p, "permissions": ["DESCRIBE", "SELECT"]} for p in readers]
        governance = {"grants": grants, "tags": {"team": database}, "bucketPolicy": "none"}
        location = {"database": database, "table": "orders", "bucket": "gym-lake"}
        return {
            "exposeId": database,
            "binding": {
                "platform": "aws",
                "format": "parquet",
                "location": {**location, "path": f"{database}/orders/"},
                "governance": {"lakeFormation": governance},
            },
            "contract": {"schema": [{"name": "site", "type": "string"}]},
        }

    return {
        "fluidVersion": "0.7.6",
        "id": "gym.passes",
        # One definition for every state, so the tags are the same in each module.
        "governance": {"lakeFormation": {"tagDefinitions": {"team": ["east", "west"]}}},
        "packaging": {"containers": {"lfTagVocabulary": "isolated"}},
        "exposes": [expose(database) for database in databases],
    }


def _address(module: Dict[str, Any], kind: str, database: str, principal: str = READER) -> str:
    (name,) = (
        name
        for name, body in module["resource"][kind].items()
        if f"_{database}_orders_" in name and body.get("principal", principal) == principal
    )
    return f"{kind}.{name}"


def _earlier(
    module: Dict[str, Any], database: str, readers: Sequence[str] = (READER,)
) -> Dict[str, Any]:
    """``module`` as an earlier release wrote it: only the last expose's grants and tags,
    ``database``'s, at addresses that name the table alone and a grant's place in the list."""
    out = copy.deepcopy(module)
    out.pop("moved", None)
    bodies = out["resource"]
    grants = {
        f"{CID}_lf_grant_orders_{place}": bodies[GRANTS][
            _address(module, GRANTS, database, reader).split(".", 1)[1]
        ]
        for place, reader in enumerate(readers)
    }
    for body in grants.values():
        if not body["permissions_with_grant_option"]:
            del body["permissions_with_grant_option"]  # an earlier release named only a given one
    tags = bodies[TAGS][_address(module, TAGS, database).split(".", 1)[1]]
    bodies[GRANTS], bodies[TAGS] = grants, {OLD_TAGS.split(".", 1)[1]: tags}
    return out


def _live(endpoint: str) -> Tuple[Set[Tuple[str, Tuple[str, ...]]], Dict[str, List[str]]]:
    """What Lake Formation holds: ``(database, permissions)`` of each grant to the reader on a
    table, and the value of the ``team`` tag of each table that has one."""
    client = _lakeformation(endpoint)
    grants = {
        (entry["Resource"]["Table"]["DatabaseName"], tuple(sorted(entry["Permissions"])))
        for entry in client.list_permissions()["PrincipalResourcePermissions"]
        if entry["Principal"]["DataLakePrincipalIdentifier"] == READER
        and "Table" in entry["Resource"]
    }
    tags = {}
    for database in sorted({database for database, _permissions in grants}):
        # Only tables with a grant: moto has no answer for one it never saw a tag on.
        table = {"Table": {"DatabaseName": database, "Name": "orders"}}
        found = client.get_resource_lf_tags(Resource=table).get("LFTagsOnTable") or []
        if found:
            tags[database] = [value for tag in found for value in tag["TagValues"]]
    return grants, tags


BOTH = (
    {("east", ("DESCRIBE", "SELECT")), ("west", ("DESCRIBE", "SELECT"))},
    {"east": ["east"], "west": ["west"]},
)


def _plan(workdir: Path, env: Dict[str, str]) -> Dict[str, Any]:
    done = _tofu(workdir, env, "plan", "-input=false", "-no-color", "-out=tfplan")
    assert done.returncode == 0, f"tofu plan failed:\n{done.stdout}\n{done.stderr}"
    shown = _tofu(workdir, env, "show", "-json", "tfplan")
    assert shown.returncode == 0, shown.stderr
    plan: Dict[str, Any] = json.loads(shown.stdout)
    return plan


def _fates(plan: Dict[str, Any]) -> Dict[str, List[str]]:
    """``{address: actions}`` of the grants and tag associations."""
    return {
        change["address"]: change["change"]["actions"]
        for change in plan["resource_changes"]
        if change["type"] in (GRANTS, TAGS)
    }


def _follow(workdir: Path, env: Dict[str, str]) -> Tuple[SameObjects, Dict[str, Any]]:
    """The pairs of the first plan, and the plan made again after them, as the engine does."""
    plugin = get_iac_plugin("aws")
    pairs = same.found(plugin, _plan(workdir, env))
    assert same.follow(workdir / "main.tf.json", pairs)
    again = _plan(workdir, env)
    same.check(plugin, again)
    return pairs, again


def _state(workdir: Path, env: Dict[str, str]) -> Set[str]:
    listed = _tofu(workdir, env, "state", "list")
    assert listed.returncode == 0, listed.stderr
    return set(listed.stdout.split())


def test_the_upgrade_of_one_table_moves_its_grant_and_tags(
    tmp_path: Path, moto_endpoint: str, tofu_env: Dict[str, str]  # noqa: F811
) -> None:
    module = _emit(_contract("east"), moto_endpoint)
    grant, tags = (_address(module, kind, "east") for kind in (GRANTS, TAGS))
    _write(_earlier(module, "east"), tmp_path, moto_endpoint)
    _init(tmp_path, tofu_env)
    _applied(tmp_path, tofu_env)
    assert {OLD_GRANT, OLD_TAGS} <= _state(tmp_path, tofu_env)
    held = _live(moto_endpoint)
    assert held == ({("east", ("DESCRIBE", "SELECT"))}, {"east": ["east"]})

    _write(module, tmp_path, moto_endpoint)
    plan = _plan(tmp_path, tofu_env)

    # Moves, and nothing else in the whole plan.
    assert {a for c in plan["resource_changes"] for a in c["change"]["actions"]} == {"no-op"}
    assert sorted(same.moves_in(plan)) == [(OLD_GRANT, grant), (OLD_TAGS, tags)]
    assert not same.found(get_iac_plugin("aws"), plan)
    _applied(tmp_path, tofu_env)
    assert _live(moto_endpoint) == held
    assert not {OLD_GRANT, OLD_TAGS} & _state(tmp_path, tofu_env)
    _plans_no_change(tmp_path, tofu_env)


@pytest.mark.parametrize("held_by", ["west", "east"])
def test_an_address_two_tables_shared_moves_to_the_one_the_state_names(
    tmp_path: Path, moto_endpoint: str, tofu_env: Dict[str, str], held_by: str  # noqa: F811
) -> None:
    """``west``, the last expose, is what an earlier release deployed for this contract;
    ``east`` is what it deployed before ``west`` was added."""
    module = _emit(_contract("east", "west"), moto_endpoint)
    other = {"west": "east", "east": "west"}[held_by]
    _write(_earlier(module, held_by), tmp_path, moto_endpoint)
    _init(tmp_path, tofu_env)
    _applied(tmp_path, tofu_env)

    _write(module, tmp_path, moto_endpoint)
    pairs, again = _follow(tmp_path, tofu_env)

    assert pairs.moved == {
        OLD_GRANT: _address(module, GRANTS, held_by),
        OLD_TAGS: _address(module, TAGS, held_by),
    }
    assert _fates(again) == {
        _address(module, GRANTS, held_by): ["no-op"],
        _address(module, TAGS, held_by): ["no-op"],
        _address(module, GRANTS, other): ["create"],
        _address(module, TAGS, other): ["create"],
    }
    _applied(tmp_path, tofu_env)
    assert _live(moto_endpoint) == BOTH
    # The next run writes the module again, without this run's moved blocks.
    _write(module, tmp_path, moto_endpoint)
    _plans_no_change(tmp_path, tofu_env)


def test_a_state_with_both_addresses_forgets_the_earlier_ones(
    tmp_path: Path, moto_endpoint: str, tofu_env: Dict[str, str]  # noqa: F811
) -> None:
    module = _emit(_contract("east"), moto_endpoint)
    twice = copy.deepcopy(module)
    del twice["moved"]
    for kind, bodies in _earlier(module, "east")["resource"].items():
        if kind in (GRANTS, TAGS):
            twice["resource"][kind].update(bodies)
    _write(twice, tmp_path, moto_endpoint)
    _init(tmp_path, tofu_env)
    _applied(tmp_path, tofu_env)
    held = _live(moto_endpoint)

    _write(module, tmp_path, moto_endpoint)
    # OpenTofu skips each move, as its new address is taken, and plans the destroy alone.
    assert _fates(_plan(tmp_path, tofu_env))[OLD_GRANT] == ["delete"]
    pairs, again = _follow(tmp_path, tofu_env)

    assert set(pairs.forgotten) == {OLD_GRANT, OLD_TAGS} and not pairs.moved
    assert _fates(again)[OLD_GRANT] == ["forget"]
    assert not [a for a, actions in _fates(again).items() if "delete" in actions]
    _applied(tmp_path, tofu_env)
    assert _live(moto_endpoint) == held
    _write(module, tmp_path, moto_endpoint)
    _plans_no_change(tmp_path, tofu_env)


def _readers(endpoint: str) -> Dict[str, Tuple[str, ...]]:
    """``{principal: its permissions}`` on ``east.orders``."""
    entries = _lakeformation(endpoint).list_permissions()["PrincipalResourcePermissions"]
    return {
        entry["Principal"]["DataLakePrincipalIdentifier"]: tuple(sorted(entry["Permissions"]))
        for entry in entries
        if "Table" in entry["Resource"] and entry["Permissions"]
    }


ONE, TWO, THREE, NEW = (f"arn:aws:iam::123456789012:role/{n}" for n in ("a", "b", "c", "new"))


@pytest.mark.parametrize(
    "now",
    [(TWO, THREE), (NEW, ONE, TWO, THREE), (THREE, TWO, ONE), (ONE, THREE)],
    ids=["first-dropped", "inserted-first", "swapped", "middle-dropped"],
)
@pytest.mark.parametrize("upgrade", [True, False], ids=["in-the-upgrade", "after-it"])
def test_a_changed_list_touches_only_the_principals_that_changed(
    tmp_path: Path,
    moto_endpoint: str,  # noqa: F811
    tofu_env: Dict[str, str],  # noqa: F811
    now: Tuple[str, ...],
    upgrade: bool,
) -> None:
    """No plan destroys, replaces or creates the grant of a principal that both lists hold."""
    before = (ONE, TWO, THREE)
    first = _emit(_contract("east", readers=before), moto_endpoint)
    _write(_earlier(first, "east", before) if upgrade else first, tmp_path, moto_endpoint)
    _init(tmp_path, tofu_env)
    _applied(tmp_path, tofu_env)
    assert set(_readers(moto_endpoint)) == set(before)

    module = _emit(_contract("east", readers=now), moto_endpoint)
    _write(module, tmp_path, moto_endpoint)
    plugin = get_iac_plugin("aws")
    plan = _plan(tmp_path, tofu_env)
    if same.follow(tmp_path / "main.tf.json", same.found(plugin, plan)):
        plan = _plan(tmp_path, tofu_env)
    same.check(plugin, plan)

    touched = {
        (change["change"].get("before") or change["change"]["after"])["principal"]: change[
            "change"
        ]["actions"]
        for change in plan["resource_changes"]
        if change["type"] == GRANTS and change["change"]["actions"] != ["no-op"]
    }
    wanted = {**{p: ["delete"] for p in before if p not in now}}
    wanted.update({p: ["create"] for p in now if p not in before})
    assert touched == wanted
    _applied(tmp_path, tofu_env)
    assert _readers(moto_endpoint) == {p: ("DESCRIBE", "SELECT") for p in now}
    _write(module, tmp_path, moto_endpoint)
    _plans_no_change(tmp_path, tofu_env)


def test_a_changed_permission_is_replaced_at_one_address(
    tmp_path: Path, moto_endpoint: str, tofu_env: Dict[str, str]  # noqa: F811
) -> None:
    """In the provider a grant is replaced: its revoke comes before its grant, never after."""
    module = _emit(_contract("east"), moto_endpoint)
    _write(_earlier(module, "east"), tmp_path, moto_endpoint)
    _init(tmp_path, tofu_env)
    _applied(tmp_path, tofu_env)
    contract = _contract("east")
    lake = contract["exposes"][0]["binding"]["governance"]["lakeFormation"]
    lake["grants"][0]["permissions"] = ["SELECT", "INSERT"]

    module = _emit(contract, moto_endpoint)
    _write(module, tmp_path, moto_endpoint)
    plan = _plan(tmp_path, tofu_env)

    same.check(get_iac_plugin("aws"), plan)
    assert _fates(plan)[_address(module, GRANTS, "east")] == ["delete", "create"]
    _applied(tmp_path, tofu_env)
    assert _readers(moto_endpoint) == {READER: ("INSERT", "SELECT")}
    _plans_no_change(tmp_path, tofu_env)


def test_a_grant_option_the_contract_takes_away_is_revoked(
    tmp_path: Path, moto_endpoint: str, tofu_env: Dict[str, str]  # noqa: F811
) -> None:
    """Two entries of one principal make one grant; the one with the option then goes. The
    provider keeps an option its resource does not name, so the module names it always."""

    def options() -> List[str]:
        entries = _lakeformation(moto_endpoint).list_permissions()["PrincipalResourcePermissions"]
        return sorted(
            option
            for entry in entries
            if entry["Principal"]["DataLakePrincipalIdentifier"] == READER
            for option in entry.get("PermissionsWithGrantOption") or []
        )

    contract = _contract("east")
    grants = contract["exposes"][0]["binding"]["governance"]["lakeFormation"]["grants"]
    grants.append({**grants[0], "permissionsWithGrantOption": ["SELECT"]})
    module = _emit(contract, moto_endpoint)
    _write(module, tmp_path, moto_endpoint)
    _init(tmp_path, tofu_env)
    _applied(tmp_path, tofu_env)
    assert options() == ["SELECT"]
    _plans_no_change(tmp_path, tofu_env)

    grants.pop()
    _write(_emit(contract, moto_endpoint), tmp_path, moto_endpoint)
    plan = _plan(tmp_path, tofu_env)

    same.check(get_iac_plugin("aws"), plan)
    assert _fates(plan)[_address(module, GRANTS, "east")] == ["delete", "create"]
    _applied(tmp_path, tofu_env)
    assert options() == []
    assert _readers(moto_endpoint) == {READER: ("DESCRIBE", "SELECT")}
    _plans_no_change(tmp_path, tofu_env)
