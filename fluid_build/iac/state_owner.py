# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whose an OpenTofu state is, when two contract ids lead to one location.

Local state is kept in ``.fluid/iac/<provider>/<safe_ident(id)>/``, and a contract with a
``packaging`` block keys remote state by ``safe_ident(id)`` too (:mod:`.backend`). ``safe_ident``
folds ``.`` and ``-`` into ``_``, so ``orders-v1`` and ``orders_v1`` meet at one location, and on
a disk that ignores case so do ``Orders`` and ``orders``. The second apply then reads the first
contract's resources as its own and removes them.

No key and no folder changes here: that would move the state of every contract whose id holds a
``.`` or a ``-``, nearly all of which share it with nobody. The state itself says whose it is.
Most resources forge creates carry the contract id as written (:mod:`fluid_build.attribution`),
a GCP label folds it but carries the hash of the exact id beside it, and a Snowflake comment
names it on its first line (:mod:`.providers.snowflake_ownership`).

**Only an id that leads to the same location counts** (:meth:`StatePlace.leads_here`). A table
taken over from another product, or kept when a contract was renamed, can go on naming the old
id for good: a Glue table's ``parameters`` and a Snowflake ``comment`` are in the module's
``ignore_changes``. Such an id leads somewhere else, and says nothing about this state.

A record beside a local state holds the id it was first used for (:data:`RECORD_NAME`), for a
state that names nobody (Kafka, or one last applied before the ids were written). Each
environment's state has its own: what one environment's folder is used for says nothing about
another's. The record is the operator's to change, so it wins over what the resources name: that
is the way on for a contract renamed to an id that leads to the same folder.

Helm decides the same way, by an owner written on the object (``meta.helm.sh/release-name``,
``checkOwnership`` in pkg/action/validate.go), and dbt refuses a relation that matches only
without case instead of guessing (``ApproximateMatchError``).

A location the operator spells in ``--state-backend`` is never looked at: it is their choice.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Tuple

from fluid_build.attribution.carriers import carrier_field, cloud_of_resource_type
from fluid_build.attribution.keys import (
    KEY_PRODUCT_HASH,
    KEY_PRODUCT_ID,
    gcp_value,
    product_hash,
    snowflake_tag_name,
)

from .backend import is_shared_default, names_its_key
from .naming import safe_ident

#: The file beside a local state that holds the id of the contract it is used for. An
#: environment's name starts with a letter or a digit, so its folder can never have this name.
RECORD_NAME = ".fluid-contract"

#: An id is one short line; a longer file is not a record.
_MAX_RECORD_BYTES = 1024
_ONE_LINE = re.compile(r"[^\x00-\x1f\x7f]{1,512}")

#: The Snowflake objects whose comment names the one product that made them. A database and a
#: schema carry it too, but products share those, and theirs names whichever came first.
_COMMENTED = frozenset(
    {
        "snowflake_table",
        "snowflake_iceberg_table",
        "snowflake_view",
        "snowflake_task",
        "snowflake_row_access_policy",
    }
)


@dataclass(frozen=True)
class StatePlace:
    """A state location that more than one contract id can lead to."""

    #: The id of the contract this run is for, as written.
    contract_id: str
    #: The id as the location spells it: a folder's name, or the segment of a key.
    segment: str
    #: The contract's folder, for local state; ``None`` for a remote key.
    folder: Optional[Path] = None

    def leads_here(self, other: str) -> bool:
        """Is ``other`` another contract's id that leads to this same location?"""
        if other == self.contract_id:
            return False
        folded = safe_ident(other)
        return folded == self.segment or (
            self.folder is not None
            and folded.casefold() == self.segment.casefold()
            and _ignores_case(self.folder)
        )

    def label_leads_here(self, label: str) -> bool:
        """:meth:`leads_here` for an id known only as a GCP label, which is itself folded. Its
        caller has compared the hash of the exact id, so this is another contract's. The label
        holds no more than 63 characters in lower case, so an id that differs from this one only
        past those, or in case, counts too: a stop with a way on, not a plan against its state."""
        return _label_fold(label) == _label_fold(self.contract_id)


def _label_fold(value: str) -> str:
    return safe_ident(gcp_value(value))


def place_of(
    contract: Mapping[str, Any],
    *,
    spec: Optional[str],
    backend: Optional[Mapping[str, Any]],
    folder: Path,
) -> Optional[StatePlace]:
    """The location of this run's state, when another contract's id can lead there too.

    ``None``, so nothing is read, for a key the operator spelled, for the location every
    contract without a packaging block shares by design, for a contract with no id, and for a
    key that holds a ``.`` or a ``-`` of the id: no other id folds onto one of those.
    """
    contract_id = contract.get("id")
    if not isinstance(contract_id, str) or not contract_id.strip():
        return None
    if backend is None:
        return StatePlace(contract_id, folder.name, folder)
    if names_its_key(spec) or is_shared_default(backend):
        return None
    segments = _key_path(backend).split("/")
    if len(segments) < 2 or safe_ident(segments[1]) != segments[1]:
        return None
    return StatePlace(contract_id, segments[1])


def _key_path(backend: Mapping[str, Any]) -> str:
    if "s3" in backend:
        return str(backend["s3"].get("key") or "")
    return str((backend.get("gcs") or {}).get("prefix") or "")


def own_key(place: StatePlace, backend: Mapping[str, Any]) -> Dict[str, Any]:
    """``backend`` with a key of this contract's own: its id as written, or, when that is the
    shared spelling itself, the id with its hash."""
    own = place.contract_id
    if safe_ident(own) == own:
        own = f"{own}-{product_hash(own)}"
    kind, name = ("s3", "key") if "s3" in backend else ("gcs", "prefix")
    segments = _key_path(backend).split("/")
    segments[1] = own
    return {kind: {**backend[kind], name: "/".join(segments)}}


# --------------------------------------------------------------------------- the folder on disk


def _ignores_case(folder: Path) -> bool:
    """True when the disk ``folder`` is on ignores case. False while it does not exist: no
    state is there to share."""
    other = folder.name.swapcase()
    if other == folder.name:
        return False
    try:
        return os.path.samefile(folder, folder.with_name(other))
    except OSError:
        return False


def spelled_on_disk(folder: Path) -> Optional[str]:
    """The name ``folder`` has on disk when the disk takes it for the same as ``folder.name``
    and spells it differently (``Prod`` for ``prod``); ``None`` when it is spelled the same, or
    is not there."""
    try:
        names = os.listdir(folder.parent)
        if folder.name in names or not folder.exists():
            return None
        for name in names:
            if name.casefold() == folder.name.casefold() and os.path.samefile(
                folder, folder.with_name(name)
            ):
                return name
    except OSError:
        return None
    return None


def recorded_id(workdir: Path) -> Optional[str]:
    """The id ``workdir``'s record holds; ``None`` for no record, or one that holds no id. The
    file is read only when it is a regular one: a link at the name is not followed."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(workdir / RECORD_NAME, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        data = os.read(descriptor, _MAX_RECORD_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if len(data) > _MAX_RECORD_BYTES:
        return None
    try:
        text = data.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        return None
    return text if _ONE_LINE.fullmatch(text) else None


def record_path(workdir: Path, project: Path) -> Tuple[str, str]:
    """``(the record's absolute path, the project's)``, as :mod:`fluid_build.util.own_files`
    takes them: the workdir below the project as it is named, whatever folder this runs in."""
    root = os.path.realpath(project)
    below = os.path.relpath(os.path.abspath(workdir), os.path.abspath(project))
    return os.path.join(root, below, RECORD_NAME), root


def write_contract_record(contract_id: str, workdir: Path, project: Path) -> None:
    """Record that the state in ``workdir`` is ``contract_id``'s. ``OSError`` when it cannot be
    written; an id that is not one line is not recorded. A link at the name is replaced, one to
    a file beside it included: a checkout can hold one that leads to ``terraform.tfstate``."""
    from fluid_build.util.own_files import write_bytes

    if not _ONE_LINE.fullmatch(contract_id):
        return
    path, root = record_path(workdir, project)
    write_bytes(path, f"{contract_id}\n".encode(), root=root, atomic=True, _follow=False)


# --------------------------------------------------------------------------- what a resource names


@dataclass(frozen=True)
class _Named:
    """The product one resource names."""

    product: str
    #: The hash of the exact id, where the resource carries it.
    digest: str = ""
    #: False for a GCP label, which folds the id.
    exact: bool = True

    @property
    def shown(self) -> str:
        """The product as a message names it. A label can read like this contract's own id."""
        return self.product if self.exact else f"{self.product} (GCP label)"

    def is_for(self, contract_id: str) -> bool:
        if self.digest:
            return self.digest == product_hash(contract_id)
        return self.exact and self.product == contract_id

    def is_twin_of(self, place: StatePlace) -> bool:
        if self.is_for(place.contract_id):
            return False
        if self.exact:
            return place.leads_here(self.product)
        return bool(self.digest) and place.label_leads_here(self.product)


def _named(resource_type: str, body: Mapping[str, Any]) -> Optional[_Named]:
    """The product ``body``, a resource's attributes, names; ``None`` when it names none."""
    cloud = cloud_of_resource_type(resource_type)
    if cloud is None:
        return None
    if resource_type == "snowflake_tag_association":
        tag = str(body.get("tag_id") or "").rsplit(".", 1)[-1].strip('"')
        return _tagged(tag, snowflake_tag_name(KEY_PRODUCT_ID), body)
    if resource_type == "databricks_entity_tag_assignment":
        return _tagged(body.get("tag_key"), KEY_PRODUCT_ID, body)
    if resource_type in _COMMENTED:
        from .providers.snowflake_ownership import product_of

        product = product_of(body.get("comment"))
        return _Named(product) if product else None
    values = body.get(carrier_field(cloud, resource_type) or "")
    if not isinstance(values, Mapping) or not isinstance(values.get(KEY_PRODUCT_ID), str):
        return None
    if not values[KEY_PRODUCT_ID]:
        return None
    digest = values.get(KEY_PRODUCT_HASH)
    return _Named(
        values[KEY_PRODUCT_ID], digest if isinstance(digest, str) else "", exact=cloud != "gcp"
    )


def _tagged(key: Any, wanted: str, body: Mapping[str, Any]) -> Optional[_Named]:
    value = body.get("tag_value")
    return _Named(value) if key == wanted and isinstance(value, str) and value else None


@dataclass
class Owners:
    """The contracts the resources of one state name, of those that lead to its location."""

    #: Does a resource name the contract this run is for?
    this: bool = False
    #: How many resources name each other contract, by its id (its label on GCP).
    others: Dict[str, int] = field(default_factory=dict)


def owners(place: StatePlace, resources: Iterable[Mapping[str, Any]]) -> Owners:
    """Whose ``resources`` are, as ``tofu state pull`` lists them. No attribute but the ids is
    kept: a state can hold secrets."""
    found = Owners()
    for resource_type, body in _managed_bodies(resources):
        named = _named(resource_type, body)
        if named is None:
            continue
        if named.is_for(place.contract_id):
            found.this = True
        elif named.is_twin_of(place):
            found.others[named.shown] = found.others.get(named.shown, 0) + 1
    return found


def _managed_bodies(
    resources: Iterable[Mapping[str, Any]],
) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    for resource in resources:
        if resource.get("mode") != "managed":
            continue
        for instance in resource.get("instances") or ():
            body = instance.get("attributes") if isinstance(instance, Mapping) else None
            if isinstance(body, Mapping):
                yield str(resource.get("type") or ""), body


class Removed(NamedTuple):
    """A resource a saved plan deletes or replaces that this contract cannot call its own."""

    address: str
    #: The other contract it names, as a message shows it; ``""`` when it names neither.
    other: str
    #: Replaced, not only deleted: this contract declares it too.
    replaced: bool


def removed_of_others(place: StatePlace, shown: Mapping[str, Any]) -> List[Removed]:
    """What a saved plan (``tofu show -json``) deletes or replaces that names another contract
    leading to this location, or neither, such as a grant. In a state that holds both, nobody
    can tell whose that is; the caller leaves it out of any other."""
    found = []
    for change in shown.get("resource_changes") or []:
        detail = change.get("change") if isinstance(change, Mapping) else None
        if not isinstance(detail, Mapping) or change.get("mode", "managed") != "managed":
            continue
        actions = detail.get("actions") or []
        if "delete" not in actions:
            continue
        before = detail.get("before")
        body = before if isinstance(before, Mapping) else {}
        named = _named(str(change.get("type") or ""), body)
        twin = named is not None and named.is_twin_of(place)
        if twin or named is None or not named.is_for(place.contract_id):
            other = named.shown if named is not None and twin else ""
            found.append(Removed(str(change.get("address") or ""), other, "create" in actions))
    return found


def planned_from(shown: Mapping[str, Any]) -> Optional[List[Mapping[str, Any]]]:
    """The state a saved plan was made from, refreshed, in the shape :func:`owners` reads;
    ``None`` when the plan does not hold it."""
    prior = shown.get("prior_state")
    values = prior.get("values") if isinstance(prior, Mapping) else None
    root = values.get("root_module") if isinstance(values, Mapping) else None
    if not isinstance(root, Mapping):
        return None
    return [
        {**resource, "instances": [{"attributes": resource.get("values")}]}
        for resource in root.get("resources") or []
        if isinstance(resource, Mapping)
    ]
