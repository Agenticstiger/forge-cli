# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The addresses of a contract's Lake Formation resources, and how a state follows them.

Lake Formation keeps one grant for each principal on each table or database, however many
entries of a contract make it, and a destroy revokes from that one grant. So each has one
resource here, named by its database, table and principal, with every permission the contract
gives (:class:`LakeFormationNames`). In 0.54.0 or earlier a grant was named by its table and
its place in the list: tables of one name in two databases shared an address, and a dropped
entry moved every later grant to another address.

A new address must not cost a live grant. OpenTofu orders a destroy at one address and a
create at another in no way, and a revoke that comes last takes the grant just made:

* the module carries a ``moved`` block for each earlier address that stood for one resource
  (:meth:`LakeFormationNames.moved`);
* that block goes by the place in the list, which may have changed since, and an address
  that stood for several has none. So the engine reads its plan: :func:`same_objects` says,
  from what the state holds there, which address declares the same live object, and the plan
  is made again to follow it (``cli/_apply_same_objects.py``). What cannot be decided stops
  the run.
"""

from __future__ import annotations

import json
import shlex
from collections import Counter
from dataclasses import dataclass
from typing import (
    Any,
    Collection,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    MutableMapping,
    Optional,
    Tuple,
)

from fluid_build.util.excerpt import excerpt, spelled

from ..base import UnsupportedBindingError
from ..naming import safe_ident, short_digest
from ..same_objects import SameObjects

PERMISSIONS = "aws_lakeformation_permissions"
TAGS = "aws_lakeformation_resource_lf_tags"
FILTER = "aws_lakeformation_data_cells_filter"

#: The types :func:`same_objects` compares.
TYPES = frozenset({PERMISSIONS, TAGS, FILTER})

#: ``{kind: resource type}``: the kinds of name :class:`LakeFormationNames` gives.
_KINDS = {
    "grant": PERMISSIONS,
    "filtered_grant": PERMISSIONS,
    "second_grant": PERMISSIONS,
    "tags": TAGS,
    "filter": FILTER,
    "rows": FILTER,
}


class LakeFormationNames:
    """The names of one module's Lake Formation resources on its tables and databases.

    It is the one place that spells them, and it keeps what each was called in 0.54.0 or
    earlier.
    The account and the region are not part of a name: one module has one AWS provider, so
    a database and a table name are all that tells two of its tables apart."""

    def __init__(self, cid: str) -> None:
        self._cid = cid
        self._owners: Dict[str, str] = {}
        #: The address of each principal's own grant on a whole table or database.
        self._whole: Dict[Tuple[str, str, str], str] = {}
        #: ``{earlier address: {address: what it is}}``, in the contract's order.
        self._earlier: Dict[str, Dict[str, str]] = {}

    def name(self, kind: str, database: Any, table: Any, *what: Any, earlier: str = "") -> str:
        """The resource name of ``kind`` on ``database``.``table`` (on the database when
        ``table`` is empty); ``what`` tells two of them on one table apart. It is in the
        digest alone, with the text of all of them before it is folded, so ``a_b.c`` and
        ``a.b_c`` differ. ``earlier`` is what the resource was called in 0.54.0 or
        earlier, after ``<contract>_lf_``."""
        scope = f"table_{kind}_{database}_{table}" if table else f"database_{kind}_{database}"
        text = json.dumps([kind, database, table or None, *what], default=str)
        name = safe_ident(f"{self._cid}_lf_{scope}_{short_digest(text)}")
        address = f"{_KINDS[kind]}.{name}"
        if self._owners.setdefault(address, text) != text:
            raise UnsupportedBindingError(
                "lakeformation-name-collision",
                f"two Lake Formation resources of the contract both get the address {address}.",
                ("Rename one of the two tables, or its database.",),
            )
        if earlier:
            principal = what[0] if _KINDS[kind] == PERMISSIONS else None
            old = f"{_KINDS[kind]}.{safe_ident(f'{self._cid}_lf_{earlier}')}"
            self._earlier.setdefault(old, {})[address] = _label(database, table, principal)
        return name

    def grant(
        self,
        resources: MutableMapping[str, Any],
        database: Any,
        table: Any,
        body: Dict[str, Any],
        *,
        earlier: str,
    ) -> str:
        """Add ``body``, a grant on a whole table or database, and return its address. A
        principal that has one there already keeps one resource, with the permissions of
        both: an entry of the contract, a Spark job that writes the table and a view's
        definer are one grant to Lake Formation, so its address says nothing of them."""
        permissions = resources.setdefault(PERMISSIONS, {})
        principal = str(body["principal"])
        place = (str(database), str(table or ""), principal)
        name = self._whole.get(place)
        if name is None:
            kind, first = "grant", self.name("grant", database, table, principal)
            if first in permissions:
                # Its grant on some columns, which cannot hold these. A column limit that is
                # added splits one resource in two, and one that is dropped joins them: the
                # dependency has the revoke at the first address come before the grant here.
                kind = "second_grant"
                body = {**body, "depends_on": [f"{PERMISSIONS}.{first}"]}
                if body.get("permissions_with_grant_option") and not permissions[first].get(
                    "permissions_with_grant_option"
                ):
                    # The provider reads the first grant through all the principal holds on
                    # the table, this option too: naming none there would replace it each time.
                    permissions[first].pop("permissions_with_grant_option", None)
            name = self.name(kind, database, table, principal, earlier=earlier)
            self._whole[place] = name
            # Written also when there is none, so that it follows the contract.
            body.setdefault("permissions_with_grant_option", [])
            permissions[name] = body
            return f"{PERMISSIONS}.{name}"
        old = f"{PERMISSIONS}.{safe_ident(f'{self._cid}_lf_{earlier}')}"
        label = _label(database, table, principal)
        self._earlier.setdefault(old, {})[f"{PERMISSIONS}.{name}"] = label
        held = permissions[name]
        for setting in ("permissions", "permissions_with_grant_option"):
            both = [*(held.get(setting) or []), *(body.get(setting) or [])]
            if both:
                held[setting] = list(dict.fromkeys(both))
        return f"{PERMISSIONS}.{name}"

    def moved(self, declared: Collection[str] = ()) -> List[Tuple[str, str]]:
        """``(earlier address, address)`` for each earlier address that stood for one
        resource, the first one where several make one resource now. ``declared``, the
        module's own addresses, have none: OpenTofu refuses a move from them."""
        taken = set()
        pairs = []
        for earlier, now in self._earlier.items():
            address, *others = now
            if others or earlier in declared or address in taken:
                continue
            taken.add(address)
            pairs.append((earlier, address))
        return sorted(pairs)

    def by_hand(self, declared: Collection[str] = ()) -> List[str]:
        """What a plain ``tofu apply`` of the module needs before its first plan, one note for
        each earlier address without a ``moved`` block. Every command stands alone on its
        line, with each address quoted for the shell: both hold contract text."""
        moved = dict(self.moved(declared))
        origins = Counter(
            address
            for earlier, now in self._earlier.items()
            if earlier not in declared
            for address in now
        )
        notes = []
        for earlier, now in sorted(self._earlier.items()):
            if earlier in moved or earlier in declared:
                continue
            show = f"    tofu state show {shlex.quote(earlier)}"
            if len(now) > 1:
                # Two addresses cannot move to one. Where another earlier address goes there
                # too, this one leaves the state: the grant it holds is part of that resource.
                ways = "\n".join(
                    f"  if it names {place}:\n    "
                    + (
                        f"tofu state mv {shlex.quote(earlier)} {shlex.quote(address)}"
                        if origins[address] == 1
                        else f"tofu state rm {shlex.quote(earlier)}"
                    )
                    for address, place in sorted(now.items(), key=lambda item: (item[1], item[0]))
                )
                notes.append(
                    "An address of 0.54.0 or earlier stood for more than one resource. fluid apply "
                    "finds out which one the state holds; a plain tofu apply does not. If the "
                    "state has it, look at it, then run the one command for what it names, "
                    f"before you plan (state rm revokes nothing):\n{show}\n{ways}"
                )
            else:
                ((address, place),) = now.items()
                notes.append(
                    "In 0.54.0 or earlier a second address held a grant that is one resource with "
                    f"another now, {excerpt(address)}. fluid apply follows it; a plain tofu "
                    "apply would revoke from the grant. If the state has it and it names "
                    f"{place}, take it out of the state before you plan, which revokes "
                    f"nothing:\n{show}\n"
                    f"    tofu state rm {shlex.quote(earlier)}"
                )
        return notes


def _label(database: Any, table: Any, principal: Any) -> str:
    """What a resource is on, and whose grant it is, for a person who looks at the state."""
    place = excerpt(f"{database}.{table}" if table else str(database))
    return place if principal is None else f"{place} and the principal {spelled(str(principal))}"


# ── the saved plan ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Held:
    """One resource of the state, as the plan finds it."""

    kind: str
    values: Mapping[str, Any]
    #: Where the plan has it: its new address, ``None`` when it is destroyed or forgotten.
    now: Optional[str]
    forgotten: bool
    #: The module declares nothing at its address in the state, so it can be moved or
    #: forgotten.
    free: bool


_Declared = Dict[str, Tuple[str, Mapping[str, Any]]]


def same_objects(plan: Mapping[str, Any]) -> SameObjects:
    """What must become of each resource the state holds at an address the module does not
    declare: moved to the address that declares the same live object, forgotten where that
    address has it already, or destroyed when nothing declares it.

    The live object of a grant is its principal and what it is on: the permissions, and the
    columns, are what the grant says. It is judged by what the state holds, never by an
    address. Where that does not settle it, ``uncertain`` names both sides."""
    held, declared = _read(plan)
    free = sorted(address for address, one in held.items() if one.free)
    uncertain: List[str] = []
    followers: Dict[str, List[str]] = {}
    destroyed: List[str] = []
    for address in free:
        claims = _claims(held[address], declared)
        if len(claims) > 1:
            claims = _settled_claim(held[address], claims, held, declared) or claims
        if len(claims) > 1:
            uncertain.append(_unclear(address, held, claims, declared))
        elif claims:
            followers.setdefault(claims[0], []).append(address)
        else:
            destroyed.append(address)
    moved: Dict[str, str] = {}
    forgotten: Dict[str, str] = {}
    for target, addresses in followers.items():
        fates = _fates(target, addresses, held, declared)
        if fates is None:
            uncertain.extend(_unclear(a, held, [target], declared) for a in addresses)
            continue
        lead, rest, gone = fates
        if lead is not None:
            moved[lead] = target
        forgotten.update((address, target) for address in rest)
        destroyed.extend(gone)
    uncertain.extend(_losses(held, declared))
    settled = all(
        held[address].now == moved.get(address)
        and held[address].forgotten == (address in forgotten)
        for address in free
    )
    return SameObjects(moved, forgotten, tuple(sorted(destroyed)), settled, tuple(uncertain))


def _read(plan: Mapping[str, Any]) -> Tuple[Dict[str, _Held], _Declared]:
    """``({address in the state: what it holds}, {address: what the module declares})``."""
    held: Dict[str, _Held] = {}
    declared: _Declared = {}
    for change in plan.get("resource_changes") or []:
        if not isinstance(change, Mapping) or change.get("type") not in TYPES:
            continue
        detail = change.get("change")
        if not isinstance(detail, Mapping) or change.get("mode", "managed") != "managed":
            continue
        actions = [str(action) for action in detail.get("actions") or []]
        address, kind = str(change.get("address") or ""), str(change["type"])
        before, after = detail.get("before"), detail.get("after")
        leaves = actions in (["delete"], ["forget"])
        if not leaves and isinstance(after, Mapping):
            declared[address] = (kind, after)
        if not isinstance(before, Mapping):
            continue
        origin = str(change.get("previous_address") or address)
        held[origin] = _Held(
            kind=kind,
            values=before,
            now=None if leaves else address,
            forgotten=actions == ["forget"],
            # A ``count`` that became 0 leaves the resource declared: OpenTofu refuses to
            # move or forget it.
            free=(
                change.get("action_reason") in (None, "delete_because_no_resource_config")
                if leaves
                else origin != address
            ),
        )
    return held, declared


def _claims(one: _Held, declared: _Declared) -> List[str]:
    """The addresses that declare the live object of ``one``: those that also name the same
    columns, when there are any."""
    target = _target(one.kind, one.values)
    if target is None:
        return []
    same = [
        address
        for address, (kind, after) in declared.items()
        if kind == one.kind and _target(kind, after) == target
    ]
    exact = [a for a in same if _columns(declared[a][1]) == _columns(one.values)]
    return sorted(exact or same) if len(same) > 1 else same


def _settled_claim(
    one: _Held, claims: List[str], held: Mapping[str, _Held], declared: _Declared
) -> List[str]:
    """The one of several ``claims`` that ``one`` can follow: where the plan has it already,
    else one that declares everything it holds, on the same columns, so that nothing is lost
    and nothing stays that the contract does not give. One that the plan gives a resource
    comes first, so the plan made again to follow this gets the same answer."""
    if one.now in claims:
        return [str(one.now)]
    rights, limit = _rights(one.kind, one.values), _columns(one.values)
    taken = {other.now for other in held.values()}
    safe = [
        claim
        for claim in claims
        if _columns(declared[claim][1]) == limit
        and _within(rights, _rights(one.kind, declared[claim][1]))
    ]
    return sorted(safe, key=lambda claim: (claim not in taken, claim))[:1]


def _fates(
    target: str, addresses: List[str], held: Mapping[str, _Held], declared: _Declared
) -> Optional[Tuple[Optional[str], List[str], List[str]]]:
    """``(moved, forgotten, destroyed)`` of the ``addresses`` whose object ``target`` declares,
    ``None`` when no choice is safe.

    An address is forgotten only when everything it holds, on the same columns, is declared
    at ``target``, or is revoked there because the resource ``target`` has held it: what is
    forgotten stays live. It is destroyed only when it shares nothing with what ``target``
    declares, as a revoke would take that too."""
    kind, after = declared[target]
    wanted = _rights(kind, after)
    there = held.get(target)
    if there is not None and not there.free:
        if _target(kind, there.values) != _target(kind, after):
            return None
        leads: List[Optional[str]] = [None]
    else:
        # The one the plan has there; else the one that says what the module does, which needs
        # no change; else the widest.
        leads = [
            *sorted(
                addresses,
                key=lambda a: (
                    held[a].now != target,
                    _rights(kind, held[a].values) != wanted,
                    -len(_rights(kind, held[a].values)),
                    a,
                ),
            )
        ]
    for lead in leads:
        source = there if lead is None else held[lead]
        # What ``target`` declares, and what it holds now and revokes if it changes.
        ends = [after, *([source.values] if source else [])]
        rest, gone = [], []
        for address in addresses:
            rights = _rights(kind, held[address].values)
            if address == lead:
                continue
            limit = _columns(held[address].values)
            alike = [_rights(kind, values) for values in ends if _columns(values) == limit]
            if alike and _within(rights, frozenset().union(*alike)):
                rest.append(address)
            elif not _overlap(rights, wanted):
                gone.append(address)
            else:
                break
        else:
            return lead, rest, gone
    return None


def _losses(held: Mapping[str, _Held], declared: _Declared) -> List[str]:
    """Each resource the module declares at its address, but as another object or not at all
    any more, whose present object a different address declares: nothing can be moved there."""
    found = []
    for address, one in sorted(held.items()):
        if one.free or one.forgotten:
            continue
        target = _target(one.kind, one.values)
        if one.now is not None and target == _target(one.kind, declared[one.now][1]):
            continue
        claims = [a for a in _claims(one, declared) if a != one.now]
        if claims:
            found.append(_unclear(address, held, claims, declared))
    return found


def _unclear(
    address: str, held: Mapping[str, _Held], claims: Iterable[str], declared: _Declared
) -> str:
    one = held[address]
    others = ", ".join(
        f"{excerpt(claim)} ({_says(one.kind, declared[claim][1])})" for claim in claims
    )
    return (
        f"the state holds {excerpt(address)} ({_says(one.kind, one.values)}), declared at {others}"
    )


def _says(kind: str, values: Mapping[str, Any]) -> str:
    """What a resource is, for a message: names and permissions, no other value."""
    target = _target(kind, values)
    place = " ".join(excerpt(part) for part in (target or ())[1:] if part) or "unknown"
    rights = ", ".join(sorted({excerpt(right) for _, right in _rights(kind, values)}))
    return f"{place}: {rights}" if rights else place


_Target = Tuple[str, ...]


def _target(kind: str, values: Mapping[str, Any]) -> Optional[_Target]:
    """What the live object is, ``None`` when the plan does not know it yet. Glue keeps the
    names of databases and tables in lower case, so they are compared so."""
    if kind == FILTER:
        block = _block(values, "table_data")
        place = _place(block, "database_name", "table_name")
        return ("filter", *place, str(block["name"])) if place and block.get("name") else None
    if kind == TAGS:
        return _table_or_database(values)
    principal = values.get("principal")
    if not principal:
        return None
    rows = _block(values, "data_cells_filter")
    if rows:
        place = _place(rows, "database_name", "table_name")
        if not place or not rows.get("name"):
            return None
        return ("rows", *place, str(rows["name"]), str(principal))
    on = _table_or_database(values)
    return (*on, str(principal)) if on else None


def _table_or_database(values: Mapping[str, Any]) -> Optional[_Target]:
    for name in ("table", "table_with_columns"):
        place = _place(_block(values, name), "database_name", "name")
        if place:
            return ("table", *place)
    place = _place(_block(values, "database"), "name")
    return ("database", *place) if place else None


def _place(block: Mapping[str, Any], *keys: str) -> Optional[Tuple[str, ...]]:
    found = [block.get(key) for key in keys]
    return tuple(str(value).lower() for value in found) if all(found) else None


def _columns(values: Mapping[str, Any]) -> str:
    """The columns a grant is limited to, as text that is equal for equal limits."""
    block = _block(values, "table_with_columns")
    names = {
        key: sorted(str(column).lower() for column in block.get(key) or [])
        for key in ("column_names", "excluded_column_names")
    }
    return json.dumps(names, sort_keys=True)


_Rights = FrozenSet[Tuple[str, str]]


def _rights(kind: str, values: Mapping[str, Any]) -> _Rights:
    """What a destroy of the resource takes from its live object: permissions, with and
    without the grant option, or tag keys. Nothing is left of a filter to compare: it is
    its name."""
    if kind == PERMISSIONS:
        return frozenset(
            (setting, str(name).upper())
            for setting in ("permissions", "permissions_with_grant_option")
            for name in values.get(setting) or []
        )
    if kind == TAGS:
        tags = values.get("lf_tag") or []
        return frozenset(("tag", str(t.get("key"))) for t in tags if isinstance(t, Mapping))
    return frozenset()


#: Permissions that stand for every other one.
_EVERY = frozenset({"ALL", "SUPER"})


def _within(some: _Rights, whole: _Rights) -> bool:
    every = {setting for setting, name in whole if name in _EVERY}
    return all(right in whole or right[0] in every for right in some)


def _overlap(one: _Rights, other: _Rights) -> bool:
    if not one or not other:
        return False
    return bool(one & other) or any(name in _EVERY for _, name in one | other)


def _block(values: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    blocks = values.get(name)
    first = blocks[0] if isinstance(blocks, list) and blocks else None
    return first if isinstance(first, Mapping) else {}


# ── what one contract may declare ────────────────────────────────────────


_Place = Tuple[str, str, str, bool]


def refuse_shared_places(places: Iterable[_Place], cid: str) -> None:
    """Refuse two exposes on one Glue table, and two names that fold to one key of the
    module, when either has Lake Formation governance: the module holds one table for both.
    ``places`` are ``(expose, database, table, governed)``, the table ``""`` for a database,
    and one for each masked view, which is a Glue table too. Two exposes on one database and
    no table are fine: it is one resource, and each principal's grants on it are joined.

    Raises:
        UnsupportedBindingError: naming both exposes."""
    glue: Dict[str, List[_Place]] = {}
    tables: Dict[str, List[_Place]] = {}
    databases: Dict[str, List[_Place]] = {}
    for one in places:
        expose, database, table, governed = one
        # Glue keeps names in lower case; the module's keys keep the case they are written in.
        wanted = [(glue, json.dumps([database.lower(), table.lower()]))]
        if table:
            wanted.append((tables, safe_ident(f"{cid}_{database}_{table}")))
        wanted.append((databases, safe_ident(f"{cid}_{database}")))
        for keys, key in wanted:
            for other in keys.setdefault(key, []):
                same_database = other[1].lower() == database.lower()
                if (
                    not (governed or other[3])
                    or (keys is databases and same_database)
                    or (not table and other[1] == database)
                ):
                    continue
                _refuse_pair(other, one, same_database and other[2].lower() == table.lower())
            keys[key].append(one)


def _refuse_pair(one: _Place, other: _Place, same: bool) -> None:
    def said(place: _Place) -> str:
        on = f"{place[1]}.{place[2]}" if place[2] else place[1]
        return f"exposes[{excerpt(place[0])}] ({excerpt(on)})"

    if same:
        raise UnsupportedBindingError(
            "lakeformation-shared-table",
            f"{said(one)} and {said(other)} are on one Glue "
            f"{'table' if one[2] else 'database'}, and governance.lakeFormation is on one of "
            "them or both. The module holds one of the two.",
            (
                "Declare the table, its grants, tags and filters in one expose.",
                "If one of the two is a masked view, which is named after its table with "
                "_masked, rename the other table.",
            ),
        )
    raise UnsupportedBindingError(
        "lakeformation-name-collision",
        f"{said(one)} and {said(other)} fold to one key of the module, where every character "
        "but a letter, a digit and _ is written as _, and governance.lakeFormation is on one "
        "of them or both. The module holds one of the two.",
        ("Rename a database or a table so that the two differ in letters or digits.",),
    )
