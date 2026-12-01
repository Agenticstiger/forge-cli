# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Reading who may change what a workspace folder holds: the check a Genie space's folder and a
``fluid test`` alert's folder share."""

from __future__ import annotations

import pytest

from fluid_build.iac.providers import databricks_folders as folders

_ADMINS = {"group_name": "admins", "all_permissions": [{"permission_level": "CAN_MANAGE"}]}


def _group(name, *levels, inherited=True):
    return {
        "group_name": name,
        "all_permissions": [{"permission_level": lvl, "inherited": inherited} for lvl in levels],
    }


def _acl(*entries):
    return {"access_control_list": [_ADMINS, *entries]}


@pytest.mark.parametrize(
    "folder, shared",
    [
        ("/Shared", True),
        ("/Shared/fluid", True),
        ("/Shared/fluid/garden alerts", True),
        ("/SharedStuff", False),
        ("/SharedStuff/x", False),
        ("/Users/ci@example.org/Shared", False),
        ("/shared/x", False),
        ("/", False),
        ("", False),
    ],
)
def test_the_shared_folder_and_only_it_and_its_folders_count(folder, shared):
    assert folders.in_shared(folder) is shared


def test_no_group_of_every_user_holds_no_level():
    owner = {"user_name": "ci@example.org", "all_permissions": [{"permission_level": "CAN_MANAGE"}]}
    assert folders.all_users_level(_acl(owner)) == ("users", "")


def test_a_user_named_like_the_group_is_not_the_group():
    named = {"user_name": "users", "all_permissions": [{"permission_level": "CAN_MANAGE"}]}
    assert folders.all_users_level(_acl(named)) == ("users", "")


@pytest.mark.parametrize(
    "entries, expected",
    [
        ((_group("users", "CAN_READ"),), ("users", "CAN_READ")),
        ((_group("users", "CAN_RUN", "CAN_EDIT"),), ("users", "CAN_EDIT")),
        ((_group("account users", "CAN_MANAGE"),), ("account users", "CAN_MANAGE")),
        (
            (_group("users", "CAN_READ"), _group("account users", "CAN_EDIT")),
            ("account users", "CAN_EDIT"),
        ),
        (
            (_group("users", "CAN_MANAGE"), _group("account users", "CAN_RUN")),
            ("users", "CAN_MANAGE"),
        ),
        ((_group("users", "can_manage", inherited=False),), ("users", "CAN_MANAGE")),
    ],
)
def test_the_highest_level_either_group_of_every_user_holds_wins(entries, expected):
    assert folders.all_users_level(_acl(*entries)) == expected


@pytest.mark.parametrize(
    "acl",
    [
        None,
        [],
        {},
        {"access_control_list": []},
        {"access_control_list": None},
        _acl({"group_name": "users"}),
        _acl({"group_name": "users", "all_permissions": None}),
        _acl({"group_name": "users", "all_permissions": []}),
        _acl({"group_name": "users", "all_permissions": ["x"]}),
        _acl(_group("users", "CAN_OWN")),
        _acl(_group("account users", "CAN_READ", "CAN_SOMETHING")),
    ],
)
def test_an_answer_of_another_shape_is_unclear_not_open(acl):
    """Every folder lists admins at least (measured): an answer that says less could hide a
    grant to every user, so it is never read as "no grant"."""
    with pytest.raises(folders.UnclearPermissions):
        folders.all_users_level(acl)


def test_the_unclear_reason_names_the_group_and_what_it_said():
    with pytest.raises(folders.UnclearPermissions) as exc:
        folders.all_users_level(_acl(_group("users", "CAN_OWN")))
    assert str(exc.value) == "do not say plainly what the users group holds (['CAN_OWN'])"
    with pytest.raises(folders.UnclearPermissions) as exc:
        folders.all_users_level({"access_control_list": []})
    assert str(exc.value) == "came back without an access control list"


def test_edit_levels_are_the_ones_that_change_what_the_folder_holds():
    assert folders.EDIT_LEVELS == frozenset({"CAN_EDIT", "CAN_MANAGE"})
    assert set(folders.LEVEL_RANK) == {"CAN_READ", "CAN_RUN", "CAN_EDIT", "CAN_MANAGE"}
