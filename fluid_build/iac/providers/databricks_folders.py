# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Who may change what a Databricks workspace folder holds.

An object in a workspace folder (a Genie space, a SQL alert) inherits every permission set on the
folder ("Objects in a folder inherit all permissions settings of that folder", Databricks access
control docs), and a permission cannot be taken away below the folder that grants it. So a folder
on which every workspace user may edit or manage is no trust boundary for what goes in it.
``/Shared`` is such a folder from the start: it grants the ``users`` group ``CAN_MANAGE``
(measured on a live workspace, 2026-11-12), and every folder in it inherits that.

This reads a folder's access control list as ``GET /api/2.0/permissions/directories/{id}``
answers it and says the broadest level a group of every user holds. Callers word their own
refusals: a Genie apply and ``fluid test --results-alert`` say different things to do.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Tuple

WORKSPACE_STATUS_PATH = "/api/2.0/workspace/get-status"
FOLDER_PERMISSIONS_PATH = "/api/2.0/permissions/directories/{}"
#: The group every workspace user is in, as the Permissions API names it.
ALL_USERS = "users"
#: Every group that holds every user: the workspace's own, and the account's (granted on a
#: workspace object under identity federation).
ALL_USERS_GROUPS = (ALL_USERS, "account users")
#: The folder that grants :data:`ALL_USERS` ``CAN_MANAGE`` directly; every folder under it
#: inherits that.
SHARED_FOLDER = "/Shared"
#: A workspace folder's levels, lowest first (``GET /api/2.0/permissions/directories/{id}/
#: permissionLevels``).
LEVEL_RANK = {"CAN_READ": 1, "CAN_RUN": 2, "CAN_EDIT": 3, "CAN_MANAGE": 4}
#: The levels that let a holder change what the folder holds.
EDIT_LEVELS = frozenset({"CAN_EDIT", "CAN_MANAGE"})


class UnclearPermissions(ValueError):
    """A folder's access control list that does not say plainly what every user holds.

    ``str()`` completes "the permissions on the folder <path> ...", e.g. "came back without an
    access control list"."""


def in_shared(folder: str) -> bool:
    """Whether ``folder``, written without ``/Workspace`` and a trailing ``/``, is
    :data:`SHARED_FOLDER` or a folder in it. Workspace paths are case-sensitive, so
    ``/shared/x`` is another folder, and ``/SharedStuff`` is not in ``/Shared``."""
    return folder == SHARED_FOLDER or folder.startswith(SHARED_FOLDER + "/")


def all_users_level(acl: Any) -> Tuple[str, str]:
    """The group of every user holding the highest level in ``acl``, and that level (``""`` for
    none of them), direct or inherited.

    Any other answer than the measured shape raises :class:`UnclearPermissions`: every folder
    lists at least ``admins`` (measured), so an empty list, an entry without its levels or a level
    this module does not know could hide a grant to every user."""
    entries = acl.get("access_control_list") if isinstance(acl, Mapping) else None
    if not isinstance(entries, list) or not entries:
        raise UnclearPermissions("came back without an access control list")
    best = (ALL_USERS, "")
    for entry in entries:
        group = entry.get("group_name") if isinstance(entry, Mapping) else None
        if group not in ALL_USERS_GROUPS:
            continue
        for level in _held_levels(entry):
            if LEVEL_RANK[level] > LEVEL_RANK.get(best[1], 0):
                best = (str(group), level)
    return best


def _held_levels(entry: Mapping[str, Any]) -> List[str]:
    """The levels a group of every user holds, upper-cased; an entry that does not say them
    plainly raises :class:`UnclearPermissions`."""
    held = entry.get("all_permissions")
    levels = [
        str(item.get("permission_level") or "").upper()
        for item in (held if isinstance(held, list) else ())
        if isinstance(item, Mapping)
    ]
    unknown = [level for level in levels if level not in LEVEL_RANK]
    if not levels or unknown:
        raise UnclearPermissions(
            f"do not say plainly what the {entry.get('group_name')} group holds "
            f"({unknown or held!r})"
        )
    return levels


__all__ = [
    "ALL_USERS",
    "ALL_USERS_GROUPS",
    "EDIT_LEVELS",
    "FOLDER_PERMISSIONS_PATH",
    "LEVEL_RANK",
    "SHARED_FOLDER",
    "UnclearPermissions",
    "WORKSPACE_STATUS_PATH",
    "all_users_level",
    "in_shared",
]
