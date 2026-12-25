# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The addresses of Lake Formation resources name their database and table, and a state that
holds an earlier address keeps its live grant. ``tofu`` is faked here;
``tests/iac/test_iac_lakeformation_keys_moto.py`` runs the real one against moto.
"""

from __future__ import annotations

import copy
import json
import logging
import shlex
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _apply_same_objects as same
from fluid_build.cli._common import CLIError
from fluid_build.iac import build_module, get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.providers.aws_lf_addresses import (
    FILTER,
    PERMISSIONS,
    TAGS,
    LakeFormationNames,
    same_objects,
)
from fluid_build.iac.same_objects import SameObjects
from tests.iac.test_iac_table_adoption_engine import _args, tofu  # noqa: F401 - the fixture

pytestmark = pytest.mark.unit

_LOG = logging.getLogger("test.iac.lakeformation_keys")
READER = "arn:aws:iam::111122223333:role/reader"
WRITER = "arn:aws:iam::111122223333:role/writer"
CID = "gym_passes"
OLD_GRANT = f"{PERMISSIONS}.{CID}_lf_grant_orders_0"
OLD_TAGS = f"{TAGS}.{CID}_lf_tags_orders"
OLD_FILTER = f"{FILTER}.{CID}_lf_filter_orders_open"


def _expose(database: str, table: Optional[str] = "orders") -> Dict[str, Any]:
    governance: Dict[str, Any] = {"grants": [{"principal": READER, "permissions": ["SELECT"]}]}
    location = {"database": database, "bucket": "gym", "path": f"{database}/{table}/"}
    if table is None:
        governance["grants"][0]["permissions"] = ["DESCRIBE"]
    else:
        location["table"] = table
        governance["tags"] = {"team": database}
        governance["rowFilter"] = {"name": "open", "rowExpression": f"site = '{database}'"}
    return {
        "exposeId": f"{database}_{table}",
        "binding": {
            "platform": "aws",
            "format": "parquet",
            "location": location,
            "governance": {"lakeFormation": governance},
        },
        "contract": {"schema": [{"name": "site", "type": "string"}]},
    }


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {"fluidVersion": "0.7.6", "id": "gym.passes", "exposes": list(exposes)}


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    module: Dict[str, Any] = json.loads(build_module(get_iac_plugin("aws"), contract))
    return module


def _tables(module: Dict[str, Any], kind: str) -> Dict[str, str]:
    """``{resource name: the Glue table it is on}`` of the module's resources of ``kind``."""
    found = {}
    for name, body in module["resource"].get(kind, {}).items():
        (block,) = body.get("table") or body.get("table_data") or body["database"]
        reference = block.get("name") if kind != FILTER else block["table_name"]
        found[name] = str(reference).split(".")[1] if "table" in str(reference) else str(reference)
    return found


# ── the names ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", [PERMISSIONS, TAGS, FILTER])
def test_two_databases_with_one_table_name_keep_the_resources_of_both(kind):
    tables = _tables(_module(_contract(_expose("east"), _expose("west"))), kind)

    assert sorted(tables.values()) == [f"{CID}_east_orders", f"{CID}_west_orders"]


@pytest.mark.parametrize("kind", [PERMISSIONS, TAGS, FILTER])
def test_a_name_does_not_depend_on_the_other_exposes(kind):
    alone = _tables(_module(_contract(_expose("east"))), kind)
    beside = _tables(_module(_contract(_expose("west"), _expose("east"))), kind)

    assert alone.items() <= beside.items()


def test_a_grant_on_a_database_and_one_on_a_table_of_its_name_are_two():
    module = _module(_contract(_expose("east"), _expose("orders", None)))

    assert len(module["resource"][PERMISSIONS]) == 2


@pytest.mark.parametrize(
    "one, other",
    [
        (("grant", "a_b", "c", "x"), ("grant", "a", "b_c", "x")),
        (("grant", "a", "", "x"), ("grant", "b", "a", "x")),
        (("grant", "a", "t", "x-y"), ("grant", "a", "t", "x_y")),
        (("filter", "a", "b", "x-y"), ("filter", "a", "b", "x_y")),
        (("rows", "a", "b", "x"), ("filter", "a", "b", "x")),
        (("grant", "a", "t", "x"), ("second_grant", "a", "t", "x")),
        (("grant", "a-b", "t", "x"), ("grant", "a_b", "t", "x")),
    ],
)
def test_two_things_never_share_a_name(one, other):
    names = LakeFormationNames(CID)

    assert names.name(*one) != names.name(*other)
    assert names.name(*one) == LakeFormationNames(CID).name(*one)


def _whole(principal: str, *permissions: str) -> Dict[str, Any]:
    return {"principal": principal, "permissions": list(permissions), "table": [{}]}


def test_the_address_of_a_grant_does_not_say_what_asked_for_it():
    """A role that a Spark job writes with keeps its address when the contract also names it
    in ``grants``, and when that entry goes again."""
    writer = "spark_writer_orders_0"

    def grants(*earlier: str) -> Dict[str, Any]:
        names, resources = LakeFormationNames(CID), {}
        for one in earlier:
            permission = "INSERT" if one == writer else "DESCRIBE"
            names.grant(resources, "east", "orders", _whole(WRITER, permission), earlier=one)
        return resources[PERMISSIONS]

    (alone,), (beside,) = grants(writer), grants("grant_orders_0", writer)
    assert alone == beside == next(iter(grants("grant_orders_0")))
    assert grants("grant_orders_0", writer)[beside]["permissions"] == ["DESCRIBE", "INSERT"]


def test_a_column_limit_added_to_a_joined_grant_splits_it_in_order():
    """The grant on the whole table that a view's definer or a Spark job needs is made after
    the first address has revoked it, and revoked before that one makes it again."""
    names, resources = LakeFormationNames(CID), {}
    first = names.name("grant", "east", "orders", WRITER, earlier="grant_orders_0")
    limited = {"principal": WRITER, "table_with_columns": [{"column_names": ["site"]}]}
    resources[PERMISSIONS] = {first: limited}

    second = names.grant(
        resources, "east", "orders", _whole(WRITER, "SELECT"), earlier="view_definer_orders_w"
    )

    assert second != P + first
    assert resources[PERMISSIONS][first] == limited
    assert resources[PERMISSIONS][second[len(P) :]]["depends_on"] == [P + first]


def _granting(*grants: Tuple[str, Sequence[str]], option: Sequence[str] = ()) -> Dict[str, Any]:
    """A contract whose one table has these ``(principal, permissions)`` entries."""
    expose = _expose("east")
    lake = expose["binding"]["governance"]["lakeFormation"]
    lake["grants"] = [{"principal": p, "permissions": list(wanted)} for p, wanted in grants]
    if option:
        lake["grants"][-1]["permissionsWithGrantOption"] = list(option)
    return _contract(expose)


def test_the_address_of_a_grant_does_not_depend_on_its_place_in_the_list():
    def addresses(*principals: str) -> Dict[str, str]:
        module = _module(_granting(*((p, ["SELECT"]) for p in principals)))
        return {body["principal"]: name for name, body in module["resource"][PERMISSIONS].items()}

    three = addresses("a", "b", "c")
    assert addresses("c", "b") == {p: three[p] for p in "bc"}
    assert addresses("new", "a", "b", "c").items() >= three.items()


def test_the_entries_of_one_principal_make_one_grant():
    contract = _granting(
        (READER, ["SELECT"]),
        (WRITER, ["INSERT"]),
        (READER, ["DESCRIBE", "SELECT"]),
        option=["DESCRIBE"],
    )
    module = _module(contract)

    grants = {body["principal"]: body for body in module["resource"][PERMISSIONS].values()}
    assert len(module["resource"][PERMISSIONS]) == 2
    assert grants[READER]["permissions"] == ["SELECT", "DESCRIBE"]
    assert grants[READER]["permissions_with_grant_option"] == ["DESCRIBE"]
    # The first of the two earlier addresses moves; the other needs a command by hand.
    name = next(n for n, b in module["resource"][PERMISSIONS].items() if b["principal"] == READER)
    moved = {block["from"]: block["to"] for block in module["moved"]}
    assert moved[OLD_GRANT] == f"{PERMISSIONS}.{name}"
    second = f"{PERMISSIONS}.{CID}_lf_grant_orders_2"
    assert second not in moved
    (note,) = get_iac_plugin("aws").standalone_module_notices(contract)
    assert f"    tofu state rm {second}" in note.splitlines()


@pytest.mark.parametrize(
    "one, other, kind",
    [
        (("sales-eu", "orders"), ("sales_eu", "orders"), "lakeformation-name-collision"),
        (("a_b", "c"), ("a", "b_c"), "lakeformation-name-collision"),
        (("sales-eu", "orders"), ("sales_eu", "lines"), "lakeformation-name-collision"),
        (("east", "orders"), ("east", "orders"), "lakeformation-shared-table"),
        (("east", "Orders"), ("EAST", "orders"), "lakeformation-shared-table"),
    ],
)
@pytest.mark.parametrize("governed", ["both", "first", "second"])
def test_two_exposes_that_meet_in_the_module_are_refused(one, other, kind, governed):
    exposes = [_expose(*one), _expose(*other)]
    exposes[0]["exposeId"], exposes[1]["exposeId"] = "first", "second"
    if governed != "both":
        del exposes[governed == "first"]["binding"]["governance"]
    contract = _contract(*exposes)

    with pytest.raises(UnsupportedBindingError) as raised:
        get_iac_plugin("aws").emit(contract)

    assert raised.value.kind == kind
    assert "exposes[first]" in str(raised.value) and "exposes[second]" in str(raised.value)
    errors, _warnings = validate_governance(contract)
    assert any(str(raised.value) in error for error in errors)


def test_every_grant_says_that_it_has_no_grant_option():
    limited, filtered = _expose("limited"), _expose("filtered")
    lake = limited["binding"]["governance"]["lakeFormation"]
    lake["grants"][0]["columns"] = ["site"]
    rule = {"principal": READER, "name": "open_sites", "where": "site = 'a'"}
    filtered["policy"] = {"authz": {"rowFilters": [rule]}}
    module = _module(_contract(_expose("east"), _expose("raw", None), limited, filtered))

    bodies = module["resource"][PERMISSIONS].values()
    assert [body["permissions_with_grant_option"] for body in bodies] == [[], [], [], []]
    assert sum("data_cells_filter" in b for b in bodies) == 1
    assert sum("table_with_columns" in b for b in bodies) == 1


def test_names_that_differ_only_in_case_have_two_keys():
    """OpenTofu tells them apart, and Glue has two databases: nothing is lost."""
    contract = _contract(_expose("Sales-EU"), _expose("sales_eu"))

    assert len(_module(contract)["resource"][PERMISSIONS]) == 2


@pytest.mark.parametrize("governed", [0, 1, 2])
def test_names_that_meet_are_found_among_any_number_of_exposes(governed):
    exposes = [_expose("sales-eu", "raw"), _expose("sales-eu", "lines"), _expose("sales_eu", "x")]
    for index, expose in enumerate(exposes):
        if index != governed:
            del expose["binding"]["governance"]

    for order in (exposes, exposes[::-1], [exposes[1], exposes[2], exposes[0]]):
        with pytest.raises(UnsupportedBindingError) as raised:
            get_iac_plugin("aws").emit(_contract(*order))
        assert raised.value.kind == "lakeformation-name-collision"


@pytest.mark.parametrize("governed", ["both", "first", "second"])
def test_two_exposes_on_one_database_and_no_table_join_their_grants(governed):
    exposes = [_expose("raw", None), _expose("raw", None)]
    exposes[0]["exposeId"], exposes[1]["exposeId"] = "first", "second"
    if governed != "both":
        del exposes[governed == "first"]["binding"]["governance"]
    contract = _contract(*exposes)

    assert len(_module(contract)["resource"][PERMISSIONS]) == 1
    assert not [e for e in validate_governance(contract)[0] if "on one Glue" in e]


def _masked(database: str = "sales", table: str = "orders") -> Dict[str, Any]:
    """An expose whose reader gets a masked view beside the table, ``<table>_masked``."""
    expose = _expose(database, table)
    lake = expose["binding"]["governance"]["lakeFormation"]
    lake.pop("rowFilter", None)
    lake["grants"] = [{"principal": READER, "permissions": ["SELECT"]}]
    lake["maskedViews"] = {
        "definer": WRITER,
        "validationConnection": "views-conn",
    }
    rule = {"principal": READER, "columns": ["site"], "access": "mask", "mask": "nullify"}
    expose["policy"] = {"authz": {"columnRestrictions": [rule]}}
    expose["contract"]["schema"].append({"name": "visits", "type": "integer"})
    return expose


def test_a_definer_named_in_grants_has_one_resource_on_the_table():
    expose = _masked()
    expose["binding"]["governance"]["lakeFormation"]["grants"].append(
        {"principal": WRITER, "permissions": ["INSERT"]}
    )
    grants = _module(_contract(expose))["resource"][PERMISSIONS].values()

    (on_table,) = [g for g in grants if g["principal"] == WRITER and "table" in g]
    assert sorted(on_table["permissions"]) == ["INSERT", "SELECT"]
    assert on_table["permissions_with_grant_option"] == ["SELECT"]


def test_a_definer_whose_entry_limits_columns_leaves_the_option_to_the_whole_grant():
    """Both are read back through all the principal holds on the table."""
    expose = _masked()
    limited = {"principal": WRITER, "permissions": ["SELECT"], "columns": ["site"]}
    expose["binding"]["governance"]["lakeFormation"]["grants"].append(limited)
    grants = _module(_contract(expose))["resource"][PERMISSIONS].values()
    of_definer = [g for g in grants if g["principal"] == WRITER]

    (columns,) = [g for g in of_definer if "table_with_columns" in g]
    (whole,) = [g for g in of_definer if "table" in g]
    assert "permissions_with_grant_option" not in columns
    assert whole["permissions_with_grant_option"] == ["SELECT"]
    assert whole["depends_on"]


@pytest.mark.parametrize("other", [("sales", "orders_masked"), ("sales_orders", "masked")])
@pytest.mark.parametrize("governed", [True, False])
@pytest.mark.parametrize("view_first", [True, False])
def test_a_table_at_the_place_of_a_masked_view_is_refused(other, governed, view_first):
    """The module would hold one of the two, with the grants of both on it."""
    plain = _expose(*other)
    if not governed:
        del plain["binding"]["governance"]
    contract = _contract(*([_masked(), plain] if view_first else [plain, _masked()]))

    with pytest.raises(UnsupportedBindingError) as raised:
        get_iac_plugin("aws").emit(contract)

    assert raised.value.kind in ("lakeformation-shared-table", "lakeformation-name-collision")
    assert any(str(raised.value) in error for error in validate_governance(contract)[0])
    get_iac_plugin("aws").emit(_contract(_masked(), _expose("sales", "lines")))


def test_without_lake_formation_two_such_exposes_are_refused_as_every_pair_is():
    exposes = [_expose("sales-eu"), _expose("sales_eu")]
    for expose in exposes:
        del expose["binding"]["governance"]

    with pytest.raises(UnsupportedBindingError) as raised:
        get_iac_plugin("aws").emit(_contract(*exposes))

    assert raised.value.kind == "aws-name-collision"


# ── the moved blocks ───────────────────────────────────────────────────────


def test_an_earlier_address_of_one_table_moves_to_its_name():
    module = _module(_contract(_expose("east")))
    moved = {block["from"]: block["to"] for block in module["moved"]}
    declared = {f"{kind}.{name}" for kind, named in module["resource"].items() for name in named}

    assert set(moved) == {OLD_GRANT, OLD_TAGS, OLD_FILTER}
    assert set(moved.values()) <= declared
    assert not set(moved) & declared


def test_an_earlier_address_of_two_tables_has_no_moved_block():
    assert "moved" not in _module(_contract(_expose("east"), _expose("west")))


def test_no_moved_block_starts_at_an_address_the_module_declares():
    """What a grant was called in 0.54.0 or earlier can be the name of another resource today."""
    names = LakeFormationNames(CID)
    address = (
        f"{PERMISSIONS}.{names.name('grant', 'east', 'orders', 'x', earlier='grant_orders_0')}"
    )

    assert names.moved() == [(OLD_GRANT, address)]
    assert names.moved({OLD_GRANT}) == [] and names.by_hand({OLD_GRANT}) == []


def test_a_contract_with_no_lake_formation_has_no_moved_block():
    plain = _expose("east")
    del plain["binding"]["governance"]

    assert "moved" not in _module(_contract(plain))
    assert get_iac_plugin("aws").emit_moved(_contract(plain)) == []


@pytest.mark.parametrize(
    "table",
    ["orders", "or'ders; rm -rf $HOME", 'a" `id` $(id)\nb', "\u00fc\u202egro", "-x --force", "a #"],
)
def test_a_module_applied_by_hand_says_which_state_mv_to_run(table, capfd):
    """The names are contract text. Each command stands alone on its line, printed whole, and
    is read back as a shell reads it."""
    from fluid_build.cli.generate_iac import _say_notices

    contract = _contract(_expose("east", table), _expose("west", table))
    module = _module(contract)
    declared = {f"{kind}.{name}" for kind, named in module["resource"].items() for name in named}

    notices = get_iac_plugin("aws").standalone_module_notices(contract)
    _say_notices(notices, _LOG)

    printed = [x for x in capfd.readouterr().out.splitlines() if x.lstrip().startswith("tofu ")]
    commands = [shlex.split(line) for line in printed]
    moves = [command for command in commands if command[2] == "mv"]
    assert len(notices) == 3 and len(moves) == 6 and len(commands) == 9
    for command in commands:
        assert command[:2] == ["tofu", "state"] and command[2] in ("mv", "show")
    for command in moves:
        assert len(command) == 5 and command[3] not in declared and command[4] in declared
    labels = [line for line in "\n".join(notices).splitlines() if "if it names" in line]
    assert len(labels) == 6 and not any("tofu state" in label for label in labels)


def test_no_command_moves_to_an_address_that_another_one_moves_to():
    """A second address in the way of a ``moved`` block, or of another command, would have its
    grant destroyed. The state forgets that one: its grant is part of the same resource."""
    east, west = _expose("east"), _expose("west")
    east["binding"]["governance"]["lakeFormation"]["grants"] = [
        {"principal": READER, "permissions": ["SELECT"]}
    ]
    west["binding"]["governance"]["lakeFormation"]["grants"] = [
        {"principal": WRITER, "permissions": ["SELECT"]},
        {"principal": WRITER, "permissions": ["INSERT"]},
    ]
    contract = _contract(east, west)
    targets = [block["to"] for block in _module(contract)["moved"]]
    text = "\n".join(get_iac_plugin("aws").standalone_module_notices(contract))
    commands = [shlex.split(x) for x in text.splitlines() if x.startswith("    tofu state ")]

    targets += [command[4] for command in commands if command[2] == "mv"]
    assert len(targets) == len(set(targets))
    after = text.split(f"tofu state show {OLD_GRANT}\n")[1].splitlines()
    assert after[0] == f"  if it names east.orders and the principal {READER}:"
    assert " mv " in after[1]
    assert after[2] == f"  if it names west.orders and the principal {WRITER}:"
    assert after[3] == f"    tofu state rm {OLD_GRANT}"


def test_the_commands_tell_two_principals_on_one_database_apart():
    exposes = [_expose("raw", None), _expose("raw", None)]
    grant = {"principal": WRITER, "permissions": ["CREATE_TABLE"]}
    exposes[1]["binding"]["governance"]["lakeFormation"]["grants"] = [grant]

    (note,) = get_iac_plugin("aws").standalone_module_notices(_contract(*exposes))

    asked = [line for line in note.splitlines() if "if it names" in line]
    assert asked == [f"  if it names raw and the principal {p}:" for p in (READER, WRITER)]


def test_a_module_whose_addresses_stood_for_one_table_needs_no_command():
    assert get_iac_plugin("aws").standalone_module_notices(_contract(_expose("east"))) == []


# ── the pairs in a saved plan ──────────────────────────────────────────────


def _grant(
    database: str,
    permissions: Sequence[str] = ("SELECT",),
    principal: Optional[str] = READER,
    option: Sequence[str] = (),
) -> Dict[str, Any]:
    return {
        "principal": principal,
        "permissions": list(permissions),
        "permissions_with_grant_option": list(option),
        "table": [{"database_name": database, "name": "orders"}],
    }


def _in_state(values: Dict[str, Any]) -> Dict[str, Any]:
    """``values`` as the provider reads them back: more is known."""
    table = {**values["table"][0], "catalog_id": "111122223333", "wildcard": False}
    return {**values, "table": [table], "catalog_resource": False, "id": "123"}


def _tagged(database: str, **tags: str) -> Dict[str, Any]:
    return {
        "table": [{"database_name": database, "name": "orders"}],
        "lf_tag": [{"key": key, "value": value} for key, value in tags.items()],
    }


def _filter(database: str, where: str = "true") -> Dict[str, Any]:
    names = {"database_name": database, "table_name": "orders", "name": "open"}
    return {"table_data": [{**names, "row_filter": [{"filter_expression": where}]}]}


def _change(
    address: str, actions: List[str], before: Any, after: Any, reason: Optional[str] = None
) -> Dict[str, Any]:
    kind = address.split(".")[0]
    entry = {"address": address, "mode": "managed", "type": kind}
    entry["change"] = {"actions": actions, "before": before, "after": after}
    return {**entry, "action_reason": reason} if reason else entry


def _gone(address: str, values: Dict[str, Any], reason: Optional[str] = None) -> Dict[str, Any]:
    return _change(address, ["delete"], values, None, reason or "delete_because_no_resource_config")


def _made(address: str, values: Dict[str, Any]) -> Dict[str, Any]:
    return _change(address, ["create"], None, values)


def _kept(address: str, values: Dict[str, Any]) -> Dict[str, Any]:
    return _change(address, ["no-op"], values, values)


def _plan(*changes: Dict[str, Any]) -> Dict[str, Any]:
    return {"resource_changes": list(changes)}


P = f"{PERMISSIONS}."
EAST, WEST = _grant("east"), _grant("west")


def _moved(old: str, new: str, before: Any, after: Any, *actions: str) -> Dict[str, Any]:
    """What the plan shows of a ``moved`` block that worked."""
    return {**_change(new, list(actions) or ["no-op"], before, after), "previous_address": old}


A, B, C = (_grant("east", principal=p) for p in "abc")
MORE = _grant("east", ["DROP", "SELECT"])


@pytest.mark.parametrize(
    "plan, moved, forgotten, destroyed",
    [
        pytest.param(
            _plan(_gone(P + "old", _in_state(WEST)), _made(P + "e", EAST), _made(P + "w", WEST)),
            {P + "old": P + "w"},
            {},
            [],
            id="an address two tables shared, held by the second",
        ),
        pytest.param(
            _plan(_gone(P + "old", _in_state(EAST)), _made(P + "e", EAST), _made(P + "w", WEST)),
            {P + "old": P + "e"},
            {},
            [],
            id="held by the first",
        ),
        pytest.param(
            # [a, b, c] became [b, c] in the step that changes the addresses, so each moved
            # block, which goes by the place, moves the grant of the entry before.
            _plan(
                _moved(P + "old_0", P + "b", _in_state(A), B, "delete", "create"),
                _moved(P + "old_1", P + "c", _in_state(B), C, "delete", "create"),
                _gone(P + "old_2", _in_state(C)),
            ),
            {P + "old_1": P + "b", P + "old_2": P + "c"},
            {},
            [P + "old_0"],
            id="an entry dropped",
        ),
        pytest.param(
            _plan(
                _moved(P + "old_0", P + "c", _in_state(A), C, "delete", "create"),
                _moved(P + "old_1", P + "a", _in_state(B), A, "delete", "create"),
                _made(P + "b", B),
            ),
            {P + "old_0": P + "a", P + "old_1": P + "b"},
            {},
            [],
            id="an entry inserted first",
        ),
        pytest.param(
            _plan(
                _moved(P + "old_0", P + "b", _in_state(A), B, "delete", "create"),
                _moved(P + "old_1", P + "a", _in_state(B), A, "delete", "create"),
            ),
            {P + "old_0": P + "a", P + "old_1": P + "b"},
            {},
            [],
            id="two entries swapped",
        ),
        pytest.param(
            _plan(_gone(P + "old", _in_state(EAST)), _made(P + "e", MORE)),
            {P + "old": P + "e"},
            {},
            [],
            id="another permission: replaced in order at the new address",
        ),
        pytest.param(
            _plan(_gone(P + "old", _in_state(EAST)), _kept(P + "e", _in_state(EAST))),
            {},
            {P + "old": P + "e"},
            [],
            id="the state holds both addresses",
        ),
        pytest.param(
            _plan(_gone(P + "old", _in_state(EAST)), _kept(P + "e", _in_state(MORE))),
            {},
            {P + "old": P + "e"},
            [],
            id="the other address holds more",
        ),
        pytest.param(
            _plan(
                _gone(P + "old", _in_state(MORE)),
                _change(P + "e", ["delete", "create"], _in_state(MORE), EAST),
            ),
            {},
            {P + "old": P + "e"},
            [],
            id="a permission is taken away, and the other address revokes it",
        ),
        pytest.param(
            _plan(_gone(P + "x[0]", _in_state(EAST)), _kept(P + "y[0]", _in_state(EAST))),
            {},
            {P + "x[0]": P + "y[0]"},
            [],
            id="instances",
        ),
        pytest.param(
            _plan(
                _gone(P + "o1", _in_state(EAST)),
                _gone(P + "o2", _in_state(_grant("east", ["INSERT"]))),
                _made(P + "e", _grant("east", ["INSERT", "SELECT"])),
            ),
            {P + "o1": P + "e"},
            {P + "o2": P + "e"},
            [],
            id="two entries of one principal became one",
        ),
        pytest.param(
            # Two entries for a role that forge makes for a Spark job: the second one's address
            # has no moved block, and two addresses declare what it holds.
            _plan(
                _moved(P + "grant_0", P + "f", _in_state(MORE), MORE),
                _gone(P + "grant_1", _in_state(EAST)),
                _moved(P + "writer_0", P + "e", _in_state(MORE), MORE),
            ),
            {P + "grant_0": P + "f", P + "writer_0": P + "e"},
            {P + "grant_1": P + "e"},
            [],
            id="two addresses declare all it holds",
        ),
        pytest.param(
            _plan(
                _gone(P + "o1", _in_state(EAST)),
                _gone(P + "o2", _in_state(_grant("east", ["DROP"]))),
                _made(P + "e", EAST),
            ),
            {P + "o1": P + "e"},
            {},
            [P + "o2"],
            id="one of the two is dropped, and shares nothing",
        ),
        pytest.param(
            _plan(
                _gone(P + "old", _in_state(EAST)),
                _kept(P + "e", _in_state(_grant("East", ["select"]))),
            ),
            {},
            {P + "old": P + "e"},
            [],
            id="names and permissions in another case",
        ),
        pytest.param(
            _plan(_gone(TAGS + ".o", _tagged("east", a="1")), _made(TAGS + ".e", _tagged("east"))),
            {TAGS + ".o": TAGS + ".e"},
            {},
            [],
            id="the tags of one table",
        ),
        pytest.param(
            _plan(
                _gone(TAGS + ".o", _tagged("east", a="1")),
                _kept(TAGS + ".e", _tagged("east", a="2")),
            ),
            {},
            {TAGS + ".o": TAGS + ".e"},
            [],
            id="a tag the other address sets to another value",
        ),
        pytest.param(
            _plan(
                _gone(FILTER + ".o", _filter("east", "a = 1")),
                _change(FILTER + ".e", ["update"], _filter("east"), _filter("east", "a = 2")),
            ),
            {},
            {FILTER + ".o": FILTER + ".e"},
            [],
            id="one filter of one name, whatever it says",
        ),
    ],
)
def test_a_resource_follows_the_live_object_it_holds(plan, moved, forgotten, destroyed):
    found = same_objects(plan)

    assert (found.moved, found.forgotten, list(found.destroyed)) == (moved, forgotten, destroyed)
    assert found and not found.uncertain


@pytest.mark.parametrize(
    "plan",
    [
        pytest.param(_plan(), id="empty"),
        pytest.param({"resource_changes": [None, {"type": PERMISSIONS}]}, id="not a change"),
        pytest.param(_plan(_gone(P + "old", _in_state(EAST))), id="dropped"),
        pytest.param(_plan(_moved(P + "old", P + "e", _in_state(EAST), EAST)), id="moved already"),
        pytest.param(
            _plan(_moved(P + "old", P + "e", _in_state(EAST), MORE, "delete", "create")),
            id="moved, with another permission",
        ),
        pytest.param(
            # A role forge makes, which the contract also names by its ARN.
            _plan(
                _moved(P + "grant_0", P + "e", _in_state(EAST), EAST),
                _moved(P + "writer_0", P + "f", _in_state(MORE), MORE),
            ),
            id="two addresses declare it, and each has moved to its own",
        ),
        pytest.param(
            _plan(_gone(P + "old", _in_state(EAST)), _made(P + "w", WEST)), id="another table"
        ),
        pytest.param(
            _plan(_gone(P + "a", _in_state(A)), _kept(P + "b", _in_state(B)), _made(P + "c", C)),
            id="one principal dropped, one kept, one new",
        ),
        pytest.param(
            _plan(
                _gone(P + "old", _in_state(EAST)), _made(P + "e", _grant("east", principal=None))
            ),
            id="a principal the plan does not know",
        ),
        pytest.param(
            _plan(_change(P + "e", ["delete", "create"], _in_state(MORE), EAST)),
            id="a permission taken away",
        ),
        pytest.param(
            _plan(
                _gone(P + "old", {**_in_state(EAST), "table": [], "database": [{"name": "east"}]}),
                _made(P + "e", EAST),
            ),
            id="a grant on the database",
        ),
        pytest.param(
            _plan(_gone(FILTER + ".o", _filter("east")), _kept(FILTER + ".e", _filter("west"))),
            id="the filter of another table",
        ),
    ],
)
def test_a_real_change_is_left_as_the_plan_has_it(plan):
    assert not same_objects(plan)


@pytest.mark.parametrize(
    "plan, names",
    [
        pytest.param(
            _plan(_gone(P + "old", _in_state(MORE)), _kept(P + "e", _in_state(EAST))),
            [P + "old", P + "e", "DROP"],
            id="it holds a permission nothing revokes in order",
        ),
        pytest.param(
            _plan(
                _gone(P + "old", _in_state(_grant("east", option=["SELECT"]))),
                _kept(P + "e", _in_state(EAST)),
            ),
            [P + "old", P + "e"],
            id="it holds the grant option",
        ),
        pytest.param(
            # A plan of an earlier release: the place in the list is the address.
            _plan(
                _change(P + "g_0", ["delete", "create"], _in_state(A), B),
                _change(P + "g_1", ["delete", "create"], _in_state(B), C),
                _gone(P + "g_2", _in_state(C)),
            ),
            [P + "g_1", P + "g_0"],
            id="an address that stays declared for another principal",
        ),
        pytest.param(
            _plan(
                _gone(P + "w[0]", _in_state(EAST), "delete_because_count_index"),
                _made(P + "e", EAST),
            ),
            [P + "w[0]", P + "e"],
            id="declared with a count of 0",
        ),
        pytest.param(
            _plan(_gone(P + "old", _in_state(MORE)), _made(P + "e", EAST), _made(P + "f", EAST)),
            [P + "old", P + "e", P + "f"],
            id="two addresses declare it, and neither all it holds",
        ),
    ],
)
def test_what_the_plan_does_not_settle_names_both_sides(plan, names):
    found = same_objects(plan)

    assert found and found.uncertain
    assert all(name in " ".join(found.uncertain) for name in names)
    with pytest.raises(CLIError) as raised:
        same.found(get_iac_plugin("aws"), plan)
    assert raised.value.event == "same_object_destroyed"
    advice = raised.value.context["remediation"]
    assert "stays live" in advice[1] and "tofu state rm" in advice[2]


def test_the_plan_that_follows_a_choice_gets_the_same_answer():
    """Two addresses declare one object that the state holds twice, at neither of them."""
    first = _plan(
        _gone(P + "o1", _in_state(EAST)),
        _gone(P + "o2", _in_state(EAST)),
        _made(P + "e", EAST),
        _made(P + "f", MORE),
    )
    found = same_objects(first)
    assert (found.moved, found.forgotten) == ({P + "o1": P + "e"}, {P + "o2": P + "e"})

    again = _plan(
        _moved(P + "o1", P + "e", _in_state(EAST), EAST),
        _change(P + "o2", ["forget"], _in_state(EAST), None),
        _made(P + "f", MORE),
    )
    assert not same_objects(again) and not same_objects(again).uncertain


def test_a_grant_on_columns_is_the_principals_grant_on_the_table():
    """Other columns replace it in order, at one address."""

    def on(*columns: str) -> Dict[str, Any]:
        block = {"database_name": "east", "name": "orders", "column_names": list(columns)}
        return {**_grant("east"), "table": [], "table_with_columns": [block]}

    for now in (on("Zip", "amount"), on("zip"), EAST):
        found = same_objects(_plan(_gone(P + "o", on("amount", "zip")), _made(P + "e", now)))
        assert found.moved == {P + "o": P + "e"}
    # Held at both addresses: it is forgotten only on the same columns. Forgotten, a column
    # the contract no longer grants would stay readable.
    kept = [_gone(P + "o", on("amount", "zip")), _kept(P + "e", on("Zip", "amount"))]
    assert same_objects(_plan(*kept)).forgotten == {P + "o": P + "e"}
    for now in (on("zip"), on("amount", "zip", "site"), EAST):
        found = same_objects(_plan(_gone(P + "o", on("amount", "zip")), _kept(P + "e", now)))
        assert found.uncertain and not found.forgotten
    # Where the principal has a second grant, the one with the same columns.
    both = _plan(
        _gone(P + "o", on("amount", "zip")),
        _made(P + "e", on("Zip", "amount")),
        _made(P + "s", EAST),
    )
    assert same_objects(both).moved == {P + "o": P + "e"}


def test_the_blocks_name_a_resource_once_and_no_instance_to_remove(tmp_path):
    module = tmp_path / "main.tf.json"
    static = [
        {"from": P + "x", "to": P + "y"},
        {"from": P + "p", "to": P + "q"},
        {"from": P + "k", "to": P + "l"},
    ]
    module.write_text(json.dumps({"moved": static}), encoding="utf-8")

    same.follow(module, SameObjects({P + "o": P + "q"}, {P + "x[0]": P + "y[0]"}, (), False))

    written = json.loads(module.read_text(encoding="utf-8"))
    assert written["moved"] == [{"from": P + "k", "to": P + "l"}, {"from": P + "o", "to": P + "q"}]
    assert written["removed"] == [{"from": P + "x", "lifecycle": {"destroy": False}}]


# ── the engine ─────────────────────────────────────────────────────────────


@pytest.fixture
def live(tofu, monkeypatch):  # noqa: F811
    """A faked ``tofu`` whose plan events agree with the saved plan it shows."""
    runner = engine.runner
    plan_as_the_fixture = runner.tofu_plan
    names = {"delete": "delete", "create": "create", "no-op": "move"}

    def events(shown: Any) -> List[Dict[str, Any]]:
        out = []
        for change in (shown or {}).get("resource_changes") or []:
            actions = change["change"]["actions"]
            resource = {"addr": change["address"], "resource_type": change["type"]}
            detail = {"resource": resource, "action": names.get(actions[0], actions[0])}
            if change.get("previous_address"):
                detail["previous_resource"] = {"addr": change["previous_address"]}
            out.append({"type": "planned_change", "change": detail})
        return out

    def tofu_plan(workdir, **over):
        shown = tofu["events_of"][min(len(tofu["plans"]), len(tofu["events_of"]) - 1)]
        tofu["summary"] = runner.saved_plan_changes(shown)
        planned = plan_as_the_fixture(workdir, **over)
        return runner.TofuResult("plan", 0, "", "", events=[*planned.events, *events(shown)])

    monkeypatch.setattr(runner, "tofu_plan", tofu_plan)
    monkeypatch.setattr(engine, "_planned_destroys", lambda *a, **k: [])
    return tofu


def _answers(tofu_calls: Dict[str, Any], *plans: Any, unreadable: bool = False) -> None:
    tofu_calls["events_of"] = list(plans)
    tofu_calls["shown"] = [None] if unreadable else list(plans) + [plans[-1]] * 3


TWO = _contract(_expose("east"), _expose("west"))


def _new(contract: Dict[str, Any], database: str) -> str:
    (name,) = (n for n in _module(contract)["resource"][PERMISSIONS] if f"_{database}_orders_" in n)
    return P + name


SHARED = _plan(
    _gone(OLD_GRANT, _in_state(WEST)),
    _made(_new(TWO, "east"), EAST),
    _made(_new(TWO, "west"), WEST),
)
FOLLOWED = _plan(
    _made(_new(TWO, "east"), EAST),
    {**_kept(_new(TWO, "west"), _in_state(WEST)), "previous_address": OLD_GRANT},
)


def _apply(tmp_path: Path, contract: Dict[str, Any], **over: Any) -> int:
    args = _args(tmp_path, contract=copy.deepcopy(contract), **over)
    return engine.apply_via_opentofu(args, _LOG)


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_plan_is_made_again_with_the_live_grant_moved(live, tmp_path, capfd, dry_run):
    _answers(live, SHARED, FOLLOWED)

    assert _apply(tmp_path, TWO, dry_run=dry_run) == 0

    first, again = live["plans"]
    assert "moved" not in first
    assert again["moved"] == [{"from": OLD_GRANT, "to": _new(TWO, "west")}]
    assert "removed" not in again
    assert live["apply"] == (0 if dry_run else 1)
    out = " ".join(capfd.readouterr().out.split())
    assert "1 resource(s) have a new address in the state" in out
    assert f"{OLD_GRANT} -> {_new(TWO, 'west')}" in out


def test_a_state_with_both_addresses_forgets_the_earlier_one(live, tmp_path, capfd):
    one = _contract(_expose("east"))
    now = _new(one, "east")
    both = _plan(_gone(OLD_GRANT, _in_state(EAST)), _kept(now, _in_state(EAST)))
    _answers(live, both, _plan(_kept(now, _in_state(EAST))))

    assert _apply(tmp_path, one) == 0

    first, again = live["plans"]
    assert {"from": OLD_GRANT, "to": now} in first["moved"]
    assert OLD_GRANT not in [block["from"] for block in again["moved"]]
    assert again["removed"] == [{"from": OLD_GRANT, "lifecycle": {"destroy": False}}]
    assert f"forgets {OLD_GRANT}, nothing destroyed" in " ".join(capfd.readouterr().out.split())


def test_a_plan_with_nothing_to_follow_is_made_once(live, tmp_path):
    _answers(live, FOLLOWED)

    assert _apply(tmp_path, TWO) == 0
    assert len(live["plans"]) == 1


def test_a_real_change_of_a_grant_goes_through(live, tmp_path):
    one = _contract(_expose("east"))
    held = _in_state(_grant("east", ["DROP", "SELECT"]))
    shown = _plan(_change(_new(one, "east"), ["delete", "create"], held, EAST))
    _answers(live, {**shown, "prior_state": {"values": {"root_module": {}}}})

    assert _apply(tmp_path, one) == 0
    assert len(live["plans"]) == 1 and live["apply"] == 1


def test_a_plan_made_again_that_still_destroys_it_is_refused(live, tmp_path):
    _answers(live, SHARED, SHARED)

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, TWO)

    assert raised.value.event == "same_object_destroyed"
    assert OLD_GRANT in raised.value.context["error"]
    assert live["apply"] == 0


def test_a_plan_that_removes_a_grant_and_cannot_be_read_is_refused(live, tmp_path):
    _answers(live, SHARED, unreadable=True)

    with pytest.raises(CLIError) as raised:
        _apply(tmp_path, TWO)

    assert raised.value.event == "same_object_destroyed"
    assert live["apply"] == 0


def test_the_saved_plan_is_the_one_made_again(live, tmp_path):
    _answers(live, SHARED, FOLLOWED)
    contract = copy.deepcopy(TWO)

    args = _args(tmp_path, contract=contract)
    engine.plan_with_opentofu(args, _LOG, contract, str(tmp_path / "plan.json"))

    assert live["plans"][-1]["moved"] == [{"from": OLD_GRANT, "to": _new(TWO, "west")}]


@pytest.mark.parametrize("shown, refused", [(SHARED, True), (FOLLOWED, False)])
def test_a_saved_plan_that_destroys_a_live_grant_is_refused(
    live, tmp_path, monkeypatch, shown, refused
):
    """One an earlier release made: ``fluid apply plan.json`` makes no plan of its own."""

    class Reviewed(Exception):
        pass

    def reviewed(*_a: Any, **_k: Any) -> Tuple[Any, Any]:
        raise Reviewed

    live["shown"] = shown
    for name in ("_refuse_another_target", "_refuse_stale_before_hooks", "_record_planned"):
        monkeypatch.setattr(engine, name, lambda *a, **k: None)
    monkeypatch.setattr(engine, "_review_plan", reviewed)
    eng = SimpleNamespace(
        plugin=get_iac_plugin("aws"),
        provider="aws",
        contract=copy.deepcopy(TWO),
        workdir=str(tmp_path),
        env={},
        target=SimpleNamespace(place=None),
        actions=(),
    )
    record = {"planFile": "plan.tfplan", "sha256": "sha256:0"}
    args = _args(tmp_path, contract=copy.deepcopy(TWO), dry_run=True)

    with pytest.raises(CLIError if refused else Reviewed) as raised:
        engine._apply_bound_plan(eng, args, _LOG, record, b"saved", applied_state=None)

    if refused:
        assert raised.value.event == "same_object_destroyed"


def test_a_diff_plans_as_the_apply_does_and_leaves_the_module(live, tmp_path, monkeypatch):
    from fluid_build.cli import _diff_state

    _answers(live, FOLLOWED)
    assert _apply(tmp_path, TWO) == 0
    path = next((tmp_path / ".fluid").rglob("main.tf.json"))
    path.with_name("terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    left = path.read_bytes()
    seen: List[Dict[str, Any]] = []

    def detailed(_workdir, *, out_file, env=None):
        seen.append(json.loads(path.read_text(encoding="utf-8")))
        path.with_name(out_file).write_bytes(b"saved plan")
        return engine.runner.TofuResult("plan-detailed", 2, "", "")

    monkeypatch.setattr(engine.runner, "tofu_plan_detailed", detailed)
    held = {"address": OLD_GRANT, "mode": "managed", "type": PERMISSIONS}
    prior = {"prior_state": {"values": {"root_module": {"resources": [held]}}}}
    live["shown"] = [{**prior, **SHARED}, {**prior, **FOLLOWED}]

    args = _args(tmp_path, contract=copy.deepcopy(TWO))
    report = _diff_state.check_state_drift(copy.deepcopy(TWO), args, _LOG)

    assert report.checked, report.detail
    assert seen[1]["moved"] == [{"from": OLD_GRANT, "to": _new(TWO, "west")}]
    assert not report.has_drift
    assert path.read_bytes() == left


def test_a_provider_without_the_capability_has_no_pairs():
    assert not same.found(object(), SHARED)
    assert not same.found(get_iac_plugin("gcp"), SHARED)
    assert not same.may_find(get_iac_plugin("gcp"), [(OLD_GRANT, PERMISSIONS)])
