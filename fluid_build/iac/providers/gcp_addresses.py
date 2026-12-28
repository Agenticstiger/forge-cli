# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The addresses of a contract's BigQuery tables, row access policies and access members, and how
a state follows them.

A table's address holds the contract and the table (``google_bigquery_table.<contract>_loans``),
a row access policy's the policy's name too. Tables of one name in two datasets, or names that
differ only in ``-`` and ``_``, met at one address, and the last one replaced the others. Such
names now hold the dataset and a digest as well, all of them: which table the address stood for
is a question for the state, not for the contract's order (:class:`BigQueryNames`).

An access member's address holds its dataset, and its table, but not the project. Where two
projects of the contract have a dataset, or a table, of one name, it holds the project too.

So an address changes when a second table of its name joins the contract, and again when it
leaves. BigQuery's table must not pay for that. The engine reads its plan, and
:func:`same_objects` says from what the state holds at an address that the module does not
declare which address declares the same project, dataset and table
(``cli/_apply_same_objects.py``).
"""

from __future__ import annotations

import json
import shlex
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Set, Tuple

from fluid_build.util.excerpt import excerpt

from ..naming import safe_ident, short_digest
from ..same_objects import Declared, Held, SameObjects, read_plan

TABLE = "google_bigquery_table"
ROW_POLICY = "google_bigquery_row_access_policy"
DATASET_MEMBER = "google_bigquery_dataset_iam_member"
TABLE_MEMBER = "google_bigquery_table_iam_member"
#: What a partitioned table names in ``replace_triggered_by``: its address follows the table's.
TRIGGER = "terraform_data"

#: What tells two live objects of a type apart, beside the project.
_KEYS = {
    TABLE: ("dataset_id", "table_id"),
    ROW_POLICY: ("dataset_id", "table_id", "policy_id"),
    DATASET_MEMBER: ("dataset_id", "role", "member"),
    TABLE_MEMBER: ("dataset_id", "table_id", "role", "member"),
}

#: The types whose live object :func:`same_objects` compares.
TYPES = frozenset(_KEYS)

#: ``(project, dataset, table)``, and the policy of a row access policy after them.
_Place = Tuple[str, ...]


def partition_trigger(table_name: str) -> str:
    """The name of the ``terraform_data`` that replaces the table ``table_name``."""
    return safe_ident(f"{table_name}_partitioning")


class _Names:
    """The names of one resource type: short, or with a digest for all that would meet."""

    def __init__(self, cid: str) -> None:
        self._cid = cid
        self._places: Dict[str, List[_Place]] = {}
        self._long: Set[str] = set()

    def add(self, short: str, place: _Place, *, long: bool = False) -> None:
        """``long``: a name with a digest, also when ``short`` meets no other."""
        places = self._places.setdefault(short, [])
        if place not in places:
            places.append(place)
        if long:
            self._long.add(short)

    def _is_short(self, short: str) -> bool:
        return short not in self._long and len(self._objects(short)) < 2

    def _objects(self, short: str) -> List[_Place]:
        """The different live objects at ``short``. An expose that names no project is in the
        one that another expose names for the same dataset and table, unless two are named."""
        places = self._places.get(short, [])
        named: Dict[_Place, Set[str]] = {}
        for project, *rest in places:
            named.setdefault(tuple(rest), set()).update({project} - {""})
        kept = []
        for project, *rest in places:
            projects = named[tuple(rest)]
            only = next(iter(projects)) if len(projects) == 1 else project
            if (only, *rest) not in kept:
                kept.append((only, *rest))
        return kept

    def name(self, short: str, place: _Place) -> str:
        if self._is_short(short):
            return short
        project, *rest = place
        same = [one for one in self._objects(short) if one[1:] == tuple(rest)]
        # The project tells two of them apart only where the dataset and the table do not.
        told = [project, *rest] if len(same) > 1 else rest
        return safe_ident(f"{self._cid}_{'_'.join(rest)}_{short_digest(json.dumps(told))}")

    def shared(self) -> List[Tuple[str, Dict[str, _Place]]]:
        """``(short name, {name: place})`` for each short name that is not used any more."""
        return [
            (short, {self.name(short, place): place for place in self._objects(short)})
            for short in sorted(self._places)
            if not self._is_short(short)
        ]


class BigQueryNames:
    """The names of one module's tables and row access policies.

    Every table is added (:meth:`add_table`) before the first name is asked for. The policies
    are kept as they are emitted, and written by :meth:`write_policies` once all are known."""

    def __init__(self, cid: str) -> None:
        self._cid = cid
        self._tables = _Names(cid)
        self._policies = _Names(cid)
        self._bodies: Dict[Tuple[str, _Place], Dict[str, Any]] = {}
        #: The projects named for each dataset and for each table.
        self._projects: Dict[_Place, Set[str]] = {}
        self._members_met: Set[str] = set()

    def add_table(self, project: Any, dataset: Any, table: Any) -> None:
        self._tables.add(self._short(table), _place(project, dataset, table))
        if project:
            for place in ((str(dataset),), (str(dataset), str(table))):
                self._projects.setdefault(place, set()).add(str(project))

    def in_two_projects(self, *place: Any) -> bool:
        """Whether the contract names a dataset, or a dataset and a table, in two projects. Their
        access members then need the project in their address."""
        return len(self._projects.get(tuple(map(str, place)), ())) > 1

    def member_left(self, address: str) -> None:
        """Keep the address that the members of two such datasets or tables met at."""
        self._members_met.add(address)

    def table(self, project: Any, dataset: Any, table: Any) -> str:
        return self._tables.name(self._short(table), _place(project, dataset, table))

    def _short(self, table: Any) -> str:
        return safe_ident(f"{self._cid}_{table}")

    def add_policy(self, short: str, project: Any, dataset: Any, table: Any, body: Any) -> None:
        """Keep ``body``, a row access policy that was named ``short``. It has a long name when
        its table has: it is recreated with the table at the table's new address, so a plain
        ``tofu apply`` must forget it where it was, as it does the table (:meth:`met`)."""
        place = _place(project, dataset, table, body["policy_id"])
        self._policies.add(
            short, place, long=self.table(project, dataset, table) != self._short(table)
        )
        self._bodies[(short, place)] = body

    def write_policies(self, resources: MutableMapping[str, Any]) -> None:
        for (short, place), body in self._bodies.items():
            name = self._policies.name(short, place)
            resources.setdefault(ROW_POLICY, {})[name] = body

    def met(self) -> List[str]:
        """The earlier addresses that nothing has any more. A plain ``tofu apply``, which does
        not know which object its state holds there, must not destroy it. A member is not in
        :meth:`by_hand`: creating it again at its new address gives the access it has already."""
        return [
            *(
                f"{kind}.{short}"
                for kind, names in ((TABLE, self._tables), (ROW_POLICY, self._policies))
                for short, _now in names.shared()
            ),
            *sorted(self._members_met),
        ]

    def by_hand(self, triggers: Iterable[str]) -> List[str]:
        """What a plain ``tofu apply`` of the module needs to know of the addresses that stood
        for several tables; ``triggers`` are the module's ``terraform_data`` names. The names
        hold contract text, so each command quotes them for the shell."""
        declared = set(triggers)
        notes = []
        for kind, names in ((TABLE, self._tables), (ROW_POLICY, self._policies)):
            for short, now in names.shared():
                old = f"{kind}.{short}"
                ways = []
                for name, place in sorted(now.items(), key=lambda item: item[1]):
                    lines = [f"  if it is {_says(place)}:", f"    {_mv(old, f'{kind}.{name}')}"]
                    trigger = partition_trigger(name)
                    if kind == TABLE and trigger in declared:
                        before = f"{TRIGGER}.{partition_trigger(short)}"
                        lines.append(f"    {_mv(before, f'{TRIGGER}.{trigger}')}")
                    ways.append("\n".join(lines))
                notes.append(
                    f"The address {excerpt(old)} of an earlier module is not used any more: tables "
                    "whose names met there, and their row access policies, have an address of "
                    "their own now. fluid apply finds out which one the state holds. A "
                    "plain tofu apply does not: this module makes it forget that address and "
                    "destroy nothing, and then it cannot create what exists already. If the state "
                    "has that address, look at it, then run what stands under its place before "
                    "you plan:\n"
                    f"    tofu state show {shlex.quote(old)}\n" + "\n".join(ways)
                )
        return notes


def _mv(old: str, new: str) -> str:
    return f"tofu state mv {shlex.quote(old)} {shlex.quote(new)}"


def _place(project: Any, *rest: Any) -> _Place:
    return (str(project or ""), *(str(part) for part in rest))


def _says(place: _Place) -> str:
    return excerpt(".".join(part for part in place if part))


# ── the saved plan ───────────────────────────────────────────────────────


def same_objects(plan: Mapping[str, Any]) -> SameObjects:
    """What must become of each table, row access policy and access member the state holds at an
    address the module does not declare: moved to the address that declares the same one, forgotten where
    that address has it already (an import found it there), or destroyed when none declares it.
    A partitioned table's ``terraform_data`` goes with it: created anew it would replace the
    table."""
    held, declared = read_plan(plan, TYPES | {TRIGGER})
    declared = {address: _in_its_project(one, declared) for address, one in declared.items()}
    moved: Dict[str, str] = {}
    forgotten: Dict[str, str] = {}
    uncertain: List[str] = []
    followers: Dict[str, List[str]] = {}
    for address, one in sorted(held.items()):
        if one.kind == TRIGGER or one.forgotten and not one.free:
            continue
        if not one.free and (one.now is None or _same(one, declared[one.now][1])):
            continue
        claims = [claim for claim in _claims(one, declared) if claim != address]
        if one.free and len(claims) == 1:
            followers.setdefault(claims[0], []).append(address)
        elif claims:  # several declare it, or its own address is another table's now
            uncertain.append(_unclear(address, one, claims))
    for target, addresses in followers.items():
        there = held.get(target)
        projects = {held[a].values.get("project") for a in (*addresses, target) if a in held}
        if len(projects - {None, ""}) > 1:  # the plan leaves the target's project unknown
            uncertain.extend(_unclear(a, held[a], [target]) for a in addresses)
            continue
        if there is None or there.free:
            lead = min(addresses, key=lambda address: (held[address].now != target, address))
            moved[lead] = target
        elif _same(there, declared[target][1]):
            lead = None
        else:
            uncertain.extend(_unclear(a, held[a], [target]) for a in addresses)
            continue
        forgotten.update((address, target) for address in addresses if address != lead)
    moved.update(_triggers({**forgotten, **moved}, held, declared))
    free = sorted(address for address, one in held.items() if one.free)
    settled = all(
        held[address].now == moved.get(address)
        and held[address].forgotten == (address in forgotten)
        for address in free
    )
    left = tuple(address for address in free if address not in moved and address not in forgotten)
    return SameObjects(moved, forgotten, left, settled, tuple(uncertain))


def held_elsewhere(address: str, import_id: str, resources: Iterable[Mapping[str, Any]]) -> bool:
    """Does the state hold the table that ``import_id`` names at another address? An id that
    names no project (``dataset/table``) is that table in whatever project."""
    kind = address.split(".", 1)[0]
    if kind != TABLE:
        return False
    dataset, _slash, table = import_id.partition("/")
    asked = import_id if "/datasets/" in import_id else f"/datasets/{dataset}/tables/{table}"
    for resource in resources:
        if resource.get("type") == kind and resource.get("address") != address:
            held = str((resource.get("values") or {}).get("id") or "")
            if held == asked or (asked.startswith("/") and held.endswith(asked)):
                return True
    return False


def _claims(one: Held, declared: Declared) -> List[str]:
    """The addresses that declare the live object of ``one``: with the same project, when one
    of them says it, as a plan can leave a project unknown."""
    same = {a: after for a, (kind, after) in declared.items() if kind == one.kind}
    same = {a: after for a, after in same.items() if _same(one, after)}
    project = one.values.get("project")
    return sorted(
        [a for a, after in same.items() if project and after.get("project") == project] or same
    )


def _in_its_project(
    one: Tuple[str, Mapping[str, Any]], declared: Declared
) -> Tuple[str, Mapping[str, Any]]:
    """A table's access member of a shared pool names no project, and the plan leaves it unknown:
    it is the one of the table, where the module declares a single one of that name."""
    kind, after = one
    if kind != TABLE_MEMBER or after.get("project"):
        return one
    keys = ("dataset_id", "table_id")
    projects = {
        there.get("project")
        for other, there in declared.values()
        if other == TABLE and all(_part(there, key) == _part(after, key) for key in keys)
    }
    return (kind, {**after, "project": next(iter(projects))}) if len(projects) == 1 else one


def _part(values: Mapping[str, Any], key: str) -> str:
    """One value of an object's key as it compares: the state holds a member's ``table_id`` as
    ``projects/<project>/datasets/<dataset>/tables/<table>``, and IAM knows no case in a member."""
    text = str(values.get(key) or "")
    if key in ("dataset_id", "table_id"):
        return text.rsplit("/", 1)[-1]
    return text.casefold() if key == "member" else text


def _same(one: Held, after: Mapping[str, Any]) -> bool:
    here, there = one.values.get("project"), after.get("project")
    return all(
        _part(one.values, key) and _part(one.values, key) == _part(after, key)
        for key in _KEYS[one.kind]
    ) and (not here or not there or here == there)


def _triggers(
    pairs: Mapping[str, str], held: Mapping[str, Held], declared: Declared
) -> Dict[str, str]:
    """``{address: address}`` for the partition trigger of each table of ``pairs``."""
    out: Dict[str, str] = {}
    for old, new in pairs.items():
        if held[old].kind != TABLE:
            continue
        before, after = (
            f"{TRIGGER}.{partition_trigger(address.split('.', 1)[1])}" for address in (old, new)
        )
        there: Optional[Held] = held.get(after)
        if before in held and held[before].free and after in declared:
            if (there is None or there.free) and after not in out.values():
                out[before] = after
    return out


def _unclear(address: str, one: Held, claims: List[str]) -> str:
    keys = ("project", "dataset_id", "table_id", "policy_id", "role", "member")
    place = tuple(str(one.values.get(key) or "") for key in keys)
    return f"the state holds {excerpt(address)} ({_says(place)}), declared at " + ", ".join(
        excerpt(claim) for claim in claims
    )
