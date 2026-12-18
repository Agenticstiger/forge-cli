# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``exposes[].policy.authz`` readers and writers ↔ ODCS ``roles``.

ODCS lists who may access a contract's data in ``roles``: ``{role, access}`` entries, where
``role`` names the IAM role or principal. A FLUID expose names its readers and writers in
``policy.authz``; each becomes one entry, ``access: read`` or ``access: write``, in the
order the contract lists them.

``roles`` is one list for the whole document. When every plain entry it publishes is a grant
the contract states (``policy.authz``), the export says so (``fluidExtras.nativeFromFluid``
lists ``roles``), and the import of a document with one schema object reads each plain entry
(``role`` and ``access: read|write`` and nothing else) back into that expose's
``policy.authz`` and notes it did. Any other document is not FLUID's statement of who may
read: a third party's ``roles``, or its roles republished beside a grant of the contract,
stay in the pass-through, inert, as they always did, so importing one never grants anything.

The export reconciles the document's own list with the contract only for a contract the
import noted it read the roles into: a plain entry the contract no longer grants goes, a
grant it adds is appended, and every other entry stays where it was. With several exposes
each entry's ``description`` names the expose it grants, and nothing is read back: which
object an imported entry grants is not said.

Runs after ``schema`` on import, which builds the exposes it reads.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any, Dict, List

from fluid_build.providers._export_safety import publishable

from .base import ExportCtx, ImportCtx, get_metadata_passthrough, metadata_passthrough
from .extras import native_from_fluid

_ACCESS = (("readers", "read"), ("writers", "write"))

#: The pass-through key that notes the import read the document's plain roles into ``authz``.
ROLES_IN_AUTHZ = "roles_in_authz"


def _is_plain(entry: Any) -> bool:
    return (
        isinstance(entry, Mapping)
        and set(entry) == {"role", "access"}
        and isinstance(entry["role"], str)
        and entry["access"] in ("read", "write")
    )


# ----- ODCS → FLUID --------------------------------------------------------


def _roles_are_grants(ctx: ImportCtx) -> bool:
    """Whether the document says its plain roles are grants FLUID wrote."""
    return "roles" in native_from_fluid(ctx.odcs, ctx.options)


def to_fluid(ctx: ImportCtx) -> None:
    roles = ctx.odcs.get("roles")
    schema = ctx.odcs.get("schema")
    exposes = ctx.fluid.get("exposes")
    if not isinstance(roles, list) or not isinstance(exposes, list):
        return
    if not (isinstance(schema, list) and len(schema) == 1 and len(exposes) == 1):
        return
    expose = exposes[0]
    if not isinstance(expose, dict) or not _roles_are_grants(ctx):
        return
    authz: Dict[str, List[str]] = {}
    for key, access in _ACCESS:
        principals = list(
            dict.fromkeys(e["role"] for e in roles if _is_plain(e) and e["access"] == access)
        )
        if principals:
            authz[key] = principals
    if authz:
        policy = expose.setdefault("policy", {})
        if isinstance(policy, dict):
            policy.setdefault("authz", {}).update(authz)
            metadata_passthrough(ctx.fluid)[ROLES_IN_AUTHZ] = True


# ----- FLUID → ODCS --------------------------------------------------------


def _granted(fluid: Mapping[str, Any], several: bool) -> List[Dict[str, str]]:
    """Each expose's readers and writers as ODCS role entries, without repeats."""
    entries: List[Dict[str, str]] = []
    for expose in fluid.get("exposes") or []:
        if not isinstance(expose, Mapping):
            continue
        policy = expose.get("policy")
        authz = policy.get("authz") if isinstance(policy, Mapping) else None
        if not isinstance(authz, Mapping):
            continue
        expose_id = expose.get("exposeId") or expose.get("id")
        for key, access in _ACCESS:
            principals = authz.get(key)
            for principal in principals if isinstance(principals, list) else []:
                if not isinstance(principal, str) or not principal or not publishable(principal):
                    continue
                entry = {"role": principal, "access": access}
                if several and expose_id:
                    entry["description"] = f"{access.capitalize()} access to {expose_id}"
                if entry not in entries:
                    entries.append(entry)
    return entries


def to_odcs(ctx: ExportCtx) -> None:
    # Counted on the contract, not on the schema objects: an expose without columns writes
    # no schema object, and would otherwise turn one expose's grants into "several".
    exposes = [e for e in ctx.fluid.get("exposes") or [] if isinstance(e, Mapping)]
    single = len(exposes) == 1
    granted = _granted(ctx.fluid, several=not single)
    existing = ctx.odcs.get("roles")
    roles: List[Any] = copy.deepcopy(existing) if isinstance(existing, list) else []
    if get_metadata_passthrough(ctx.fluid).get(ROLES_IN_AUTHZ):
        # The import read every plain entry into the grants, so those grants are the record
        # for them: a revoked grant must not stay published.
        roles = [entry for entry in roles if not _is_plain(entry) or entry in granted]
    roles.extend(entry for entry in granted if entry not in roles)
    plain = [entry for entry in roles if _is_plain(entry)]
    if plain and all(entry in granted for entry in plain):
        ctx.options.setdefault("native_from_fluid", set()).add("roles")
    # An imported document's own list is published even when it is (or is now) empty.
    if roles or isinstance(existing, list):
        ctx.odcs["roles"] = roles
