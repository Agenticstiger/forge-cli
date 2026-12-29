# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One canonical read of a contract's access grants for the IaC emitters.

**Why this module exists.** The GCP IaC plugin historically read
``contract["metadata"]["policies"]`` to emit BigQuery ``access[]`` entries
and GCS IAM members. That surface is **not in any shipped schema** — every
version from 0.7.1 to 0.7.7 declares ``metadata`` with
``additionalProperties: false`` and no ``policies`` property — so a contract
carrying it fails ``fluid validate``::

    metadata: Additional properties are not allowed ('policies' was unexpected)

``fluid generate iac`` does not run schema validation, so the emit path
worked while the contract was unusable everywhere else. Users could not
express a cross-project grant in a contract that validates.

**The fix.** Read the schema-valid, already-documented ``accessPolicy``
surface (present in every version, also consumed by ``cli/policy_compile.py``
and ``providers/opds/``), and keep reading ``metadata.policies`` as a
deprecated fallback so existing out-of-tree contracts keep emitting.

**A bug this fixes for free.** The legacy reader classified a principal by
``"@" in principal`` — user if it has an ``@``, group otherwise. Group
addresses contain ``@`` too, so *every group was emitted as a BigQuery
``user_by_email`` entry*. ``accessPolicy`` principals carry an explicit
``user:`` / ``group:`` / ``serviceAccount:`` prefix, so the type is declared
rather than guessed.

Snowflake's grants are compiled from the same ``accessPolicy`` by
``providers/snowflake_governance.py``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable, Mapping, Optional, Tuple

from ..providers._access_grants import (
    GrantScope,
    grant_resources,
    has_conditions,
    parse_grant_scope,
)

#: Principal type prefixes the ``accessPolicy`` schema documents.
USER = "user"
GROUP = "group"
SERVICE_ACCOUNT = "serviceAccount"
DOMAIN = "domain"

_KNOWN_PREFIXES = {
    "user": USER,
    "group": GROUP,
    "serviceaccount": SERVICE_ACCOUNT,
    "domain": DOMAIN,
}

#: Suffix that identifies a Google service account when no prefix is given
#: (the legacy ``metadata.policies`` surface carries bare emails).
_SERVICE_ACCOUNT_SUFFIX = ".gserviceaccount.com"


@dataclass(frozen=True)
class AccessGrant:
    """One normalized access grant, provider-agnostic.

    ``principal`` is the bare identity (prefix stripped);
    ``principal_type`` is declared by ``accessPolicy`` and *inferred* only
    for the legacy surface. ``resources`` carries the optional JSONPath
    scoping expressions from ``accessPolicy`` (empty = applies to all
    exposed resources); the legacy surface has no equivalent.
    """

    principal: str
    principal_type: str
    permissions: Tuple[str, ...]
    resources: Tuple[str, ...] = ()
    #: ``resources: []`` as written: a list that names no expose. ``resources`` holds it as
    #: the text ``"[]"`` (:func:`grant_resources`), which a resource written ``"[]"`` holds too;
    #: this tells the two apart for the messages that describe them.
    empty_list: bool = False
    #: The grant has ``conditions`` (:func:`has_conditions`). Nothing here reads them, so an
    #: emitter that writes the grant would give the access without them: it refuses instead.
    conditional: bool = False
    #: A digest of those ``conditions``, ``""`` for none: it tells two of them apart, and never
    #: says what they are. They are free text, and can hold addresses.
    conditions_digest: str = field(default="", repr=False)

    @property
    def scope(self) -> GrantScope:
        """The exposes ``resources`` names (every expose when it is empty).

        Parsed once per distinct ``resources`` (:func:`_scope_of`): an emitter asks it
        for every expose and every container, and of copies of the grant (one per mapped
        identity, per expose) as well.
        """
        return _scope_of(self.resources)

    @property
    def is_service_account(self) -> bool:
        return self.principal_type == SERVICE_ACCOUNT


@lru_cache(maxsize=2048)
def _scope_of(resources: Tuple[str, ...]) -> GrantScope:
    """:func:`parse_grant_scope` of a grant's ``resources``, kept: a scope is immutable."""
    return parse_grant_scope(resources)


def _split_principal(raw: Any) -> Optional[Tuple[str, str]]:
    """``"group:x@y.com"`` → ``("x@y.com", "group")``.

    An unprefixed value is the legacy shape: infer ``serviceAccount`` from
    the Google SA suffix, otherwise fall back to ``user``. The inference is
    only ever applied to unprefixed input — a declared prefix always wins.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    head, sep, rest = text.partition(":")
    if sep and rest.strip():
        mapped = _KNOWN_PREFIXES.get(head.strip().lower())
        if mapped:
            return rest.strip(), mapped
        # Unknown prefix — keep the value whole rather than truncating it.

    # Unprefixed: reproduce the legacy inference EXACTLY, so contracts on the
    # old surface emit byte-identically. Note the residual weakness this
    # carries — a group address like ``data-team@company.com`` has an ``@``
    # and is therefore inferred ``user``. That mis-classification is the bug
    # ``accessPolicy`` fixes by *declaring* the type; it cannot be fixed by
    # inference, and silently changing it here would rewrite existing users'
    # emitted ACLs. Declare ``group:`` to get a group entry.
    lowered = text.lower()
    if lowered.endswith(_SERVICE_ACCOUNT_SUFFIX):
        return text, SERVICE_ACCOUNT
    if "@" not in text:
        return text, GROUP
    return text, USER


def _normalize_permissions(raw: Any) -> Tuple[str, ...]:
    """Lower-case, de-duplicate, and order-preserve the permission verbs."""
    out: list[str] = []
    for item in raw or ():
        verb = str(item or "").strip().lower()
        if verb and verb not in out:
            out.append(verb)
    return tuple(out)


def _conditions_digest(conditions: Any) -> str:
    """One digest for equal ``conditions``, whatever order their keys are written in.

    A value counts with its type, as YAML also holds dates, sets and keys that are numbers. The
    values are read from a list of open ones, not by recursion: a JSON contract nests as deep as
    it likes, and an emitter that only wants the grant must not stop at that.
    """
    done: dict[int, str] = {}
    opened: set[int] = set()
    waiting = [conditions]
    while waiting:
        value = waiting[-1]
        items = _items_of(value)
        if id(value) not in opened:
            opened.add(id(value))
            inner = [x for item in items or () for x in item if id(x) not in opened]
            if inner:
                waiting.extend(inner)
                continue
        waiting.pop()
        if items is None:
            # In hex an integer has no longest text, which it has in decimal.
            text = format(value, "x") if isinstance(value, int) else str(value)
        else:
            parts = ["=".join(done.get(id(x), "") for x in item) for item in items]
            text = ",".join(parts if isinstance(value, (list, tuple)) else sorted(parts))
        done[id(value)] = hashlib.sha256(
            f"{type(value).__name__}:{text}".encode("utf-8", "surrogatepass")
        ).hexdigest()
    return done[id(conditions)]


def _items_of(value: Any) -> Optional[list[Tuple[Any, ...]]]:
    """What a mapping, a set or a list holds, or ``None`` for a single value."""
    if isinstance(value, Mapping):
        return list(value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return [(item,) for item in value]
    return None


def _from_access_policy(contract: Mapping[str, Any]) -> Tuple[AccessGrant, ...]:
    """The schema-valid surface: ``accessPolicy.grants[]``."""
    policy = contract.get("accessPolicy")
    if not isinstance(policy, Mapping):
        return ()
    grants: list[AccessGrant] = []
    for entry in policy.get("grants") or ():
        if not isinstance(entry, Mapping):
            continue
        split = _split_principal(entry.get("principal"))
        if not split:
            continue
        principal, principal_type = split
        # Read with ``grant_resources``, as policy compile, validate and the gateway read
        # it: a blank entry, a blank string and any value that is not a list of strings are
        # kept, so ``parse_grant_scope`` reports them as unevaluable; dropped, they would
        # read as every expose. A string is one resource.
        raw = entry.get("resources")
        resources = grant_resources(raw)
        conditional = has_conditions(entry)
        grants.append(
            AccessGrant(
                principal=principal,
                principal_type=principal_type,
                permissions=_normalize_permissions(entry.get("permissions")),
                resources=resources,
                empty_list=isinstance(raw, list) and not raw,
                conditional=conditional,
                conditions_digest=(
                    _conditions_digest(entry.get("conditions")) if conditional else ""
                ),
            )
        )
    return tuple(grants)


def grants_from_legacy_policies(policies: Any) -> Tuple[AccessGrant, ...]:
    """Convert the legacy ``{name: {principals, permissions}}`` mapping.

    Two callers need this shape:

    * the deprecated contract surface ``metadata.policies``, and
    * the native planner's **action payloads** (``action["policies"]``),
      which are internal and not schema-governed — they legitimately keep
      this shape, but should still flow through one converter so principal
      typing and de-duplication behave identically everywhere.

    Produces no ``resources`` scoping: the legacy shape never had any.
    """
    if not isinstance(policies, Mapping):
        return ()
    grants: list[AccessGrant] = []
    for config in policies.values():
        if not isinstance(config, Mapping):
            continue
        permissions = _normalize_permissions(config.get("permissions"))
        if not permissions:
            continue
        for raw_principal in config.get("principals") or ():
            split = _split_principal(raw_principal)
            if not split:
                continue
            principal, principal_type = split
            grants.append(
                AccessGrant(
                    principal=principal,
                    principal_type=principal_type,
                    permissions=permissions,
                )
            )
    return tuple(grants)


def _from_legacy_metadata_policies(contract: Mapping[str, Any]) -> Tuple[AccessGrant, ...]:
    """The deprecated contract surface: ``metadata.policies`` (schema-invalid)."""
    return grants_from_legacy_policies((contract.get("metadata") or {}).get("policies"))


def uses_legacy_policy_surface(contract: Mapping[str, Any]) -> bool:
    """True when the contract carries the deprecated ``metadata.policies``."""
    return isinstance((contract.get("metadata") or {}).get("policies"), Mapping)


def access_grants_as_written(contract: Mapping[str, Any]) -> Tuple[AccessGrant, ...]:
    """Every access grant on the contract that has a permission, one for each entry, from both
    surfaces: what :func:`normalize_access_grants` folds."""
    written = _from_access_policy(contract) + _from_legacy_metadata_policies(contract)
    return tuple(grant for grant in written if grant.permissions)


def normalize_access_grants(contract: Mapping[str, Any]) -> Tuple[AccessGrant, ...]:
    """Every access grant on the contract, from whichever surface declares it.

    ``accessPolicy`` (schema-valid) is read first; ``metadata.policies``
    (deprecated, schema-invalid) is appended for back-compat. Both are read
    rather than either/or so a contract mid-migration does not silently drop
    half its grants. Duplicates — same principal, type, and permission set —
    collapse, and order is stable for deterministic emit. A grant with ``conditions`` is no
    duplicate of one without.
    """
    seen: set[Tuple[str, str, Tuple[str, ...], Tuple[str, ...], bool, bool]] = set()
    out: list[AccessGrant] = []
    for grant in access_grants_as_written(contract):
        key = (
            grant.principal,
            grant.principal_type,
            grant.permissions,
            grant.resources,
            grant.empty_list,
            grant.conditional,
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(grant)
    return tuple(out)


def expose_id_of(exposure: Mapping[str, Any]) -> str:
    """The ``exposeId`` that a grant's ``resources`` name an expose by: ``""`` for an expose
    without one, which no resource names (``"None"`` would be a name like any other)."""
    raw = exposure.get("exposeId")
    return "" if raw is None else str(raw)


def uncovered_exposes(scope: GrantScope, expose_ids: Iterable[str]) -> Tuple[str, ...]:
    """The ``expose_ids`` that ``scope`` does not cover, in their order: what
    ``GrantScope.covers`` says of each, without asking it once per expose."""
    if scope.unevaluable:
        return tuple(expose_ids)
    if scope.all_exposes:
        return ()
    return tuple(i for i in expose_ids if i not in scope.expose_ids)


def grants_covering(
    grants: Iterable[AccessGrant], exposure: Mapping[str, Any]
) -> Tuple[AccessGrant, ...]:
    """The grants whose ``resources`` cover ``exposure``, in their order.

    A grant covers an expose by its ``exposeId``: with no ``resources``, or
    ``$.exposes[*]``, it covers every expose; with ``$.exposes[?(@.exposeId=='<id>')]`` it
    covers that one; a scope that cannot be read covers none (``GrantScope.covers``).
    An emitter filters with this *before* it maps a grant's principal and expands its
    roles, so a grant is neither written for an expose it does not name nor refused for
    a principal that expose's binding does not map.
    """
    expose_id = expose_id_of(exposure)
    return tuple(grant for grant in grants if grant.scope.covers(expose_id))


def role_grants(
    grants: Iterable[AccessGrant], role_map: Mapping[str, str]
) -> Tuple[Tuple[str, AccessGrant], ...]:
    """Expand grants to ``(role, grant)`` pairs through a permission→role map.

    Unmapped verbs are skipped. A principal granted two verbs that map to the
    same role yields that role once.
    """
    seen: set[Tuple[str, str, str]] = set()
    out: list[Tuple[str, AccessGrant]] = []
    for grant in grants:
        for permission in grant.permissions:
            role = role_map.get(permission)
            if not role:
                continue
            key = (role, grant.principal, grant.principal_type)
            if key in seen:
                continue
            seen.add(key)
            out.append((role, grant))
    return tuple(out)


__all__ = [
    "AccessGrant",
    "DOMAIN",
    "GROUP",
    "GrantScope",
    "SERVICE_ACCOUNT",
    "USER",
    "expose_id_of",
    "grants_covering",
    "uncovered_exposes",
    "normalize_access_grants",
    "parse_grant_scope",
    "role_grants",
    "uses_legacy_policy_surface",
]
