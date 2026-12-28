# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schema ``PUBLIC``: forge only names it.

Snowflake creates ``PUBLIC`` with every database. Declaring it as a ``snowflake_schema`` makes
the provider alter it (managed access, comment and every schema parameter), which a role without
account privileges cannot do, and the failed resource is left tainted, so the next plan drops
and creates it. So the module declares no schema for the exact name ``PUBLIC``: its objects name
it as text, and a state that holds it forgets it without destroying anything. A lower-case
``public`` is another schema and stays the product's.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from ..._errors import spell
from ..naming import safe_ident
from ..packaging import resolve_packaging
from ..provider_match import is_cloud
from .snowflake_apply_hints import Diagnostic, address_of, managed_type, text_of

PUBLIC = "PUBLIC"
_SCHEMA_TYPE = "snowflake_schema"

#: The id of a schema ``PUBLIC``: a quoted database name, then ``"PUBLIC"``.
_PUBLIC_ID = re.compile(r'"(?:[^"]|"")+"\."PUBLIC"')


def _placed(contract: Mapping[str, Any]) -> Iterator[Tuple[str, str, str, Any]]:
    """``(schema key, database, schema, placement)`` of each Snowflake expose that names a
    database and a schema, by the rules the emitter keys them with."""
    from .snowflake import _placement, _schema_key

    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    packaging = resolve_packaging(contract)
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        if not is_cloud(binding, "snowflake"):
            continue
        location = binding.get("location") or {}
        database, schema = location.get("database"), location.get("schema")
        if database and schema:
            key = _schema_key(cid, database, schema)
            yield key, database, schema, _placement(packaging, exposure)


def _declared(contract: Mapping[str, Any]) -> Set[str]:
    """The keys of the schemas the module declares."""
    return {
        key
        for key, _database, schema, placement in _placed(contract)
        if schema != PUBLIC and not placement.schema_referenced
    }


def owned(contract: Mapping[str, Any]) -> Dict[str, Tuple[str, bool]]:
    """``{schema key: (database, database_referenced)}`` of each ``PUBLIC`` the product has as
    its own (not ``schema: shared``). A key a declared schema also folds to is that schema's."""
    declared = _declared(contract)
    return {
        key: (str(database), placement.database_referenced)
        for key, database, schema, placement in _placed(contract)
        if schema == PUBLIC and not placement.schema_referenced and key not in declared
    }


def removed_addresses(contract: Mapping[str, Any]) -> List[str]:
    """The addresses the module forgets: each ``PUBLIC`` the contract names, owned or shared,
    except one whose address a declared schema holds (OpenTofu refuses the block then)."""
    declared = _declared(contract)
    return sorted(
        {
            f"{_SCHEMA_TYPE}.{key}"
            for key, _database, schema, _placement in _placed(contract)
            if schema == PUBLIC and key not in declared
        }
    )


def _is_public_object(resource: Mapping[str, Any]) -> bool:
    """Whether the state object is a schema ``PUBLIC``: by its name, and by its whole id when it
    has none, which is how the provider stores a schema whose create failed."""
    if resource.get("mode", "managed") != "managed" or resource.get("type") != _SCHEMA_TYPE:
        return False
    values = resource.get("values") or {}
    name = values.get("name")
    if name is not None:
        return name == PUBLIC
    return _PUBLIC_ID.fullmatch(str(values.get("id") or "")) is not None


def forget_in_state(
    module: Dict[str, Any], state: Sequence[Mapping[str, Any]]
) -> List[Dict[str, str]]:
    """Add a ``removed`` block for each ``PUBLIC`` the state holds and the module does not
    declare, whatever its address: the contract may no longer name it. Returns one report per
    block added. It forgets the schema only."""
    declared = (module.get("resource") or {}).get(_SCHEMA_TYPE) or {}
    listed = {block.get("from") for block in module.get("removed") or []}
    reports: List[Dict[str, str]] = []
    for resource in state:
        if not _is_public_object(resource) or resource.get("name") in declared:
            continue
        address = f"{_SCHEMA_TYPE}.{resource.get('name')}"
        if address in listed:
            continue
        listed.add(address)
        module.setdefault("removed", []).append({"from": address, "lifecycle": {"destroy": False}})
        reports.append({"forgotten": address})
    return reports


def forgotten_notices(forgotten: Sequence[str]) -> List[str]:
    """What a run says once when its plan forgets ``PUBLIC``: the only schema the module
    forgets."""
    if not any(str(address).startswith(f"{_SCHEMA_TYPE}.") for address in forgotten):
        return []
    return [
        "  state:       forge lets go of schema PUBLIC, which it now only names: it leaves the "
        "state, and nothing is destroyed"
    ]


def without_in_state(
    contract: Mapping[str, Any],
    addresses: List[str],
    read_state: Callable[[], Sequence[Mapping[str, Any]]],
) -> Tuple[List[str], Tuple[str, ...]]:
    """For the ownership-transition guard: ``addresses`` without any ``PUBLIC`` the state holds,
    and the container types whose absence then says nothing of a former shared pool. A product
    with ``PUBLIC`` has a schema of its own without a resource for it."""
    if resolve_packaging(contract).is_legacy:
        return addresses, ()
    public = {str(r.get("address")) for r in read_state() if _is_public_object(r)}
    named = any(schema == PUBLIC for _key, _database, schema, _placement in _placed(contract))
    known = (_SCHEMA_TYPE,) if public or named else ()
    return [a for a in addresses if a not in public], known


# ---------------------------------------------------------------------------- hints

#: Snowflake's words for a schema that is not there, with the database it names.
_NO_PUBLIC = re.compile(
    r"""(?i:Schema) '(?P<database>"[^"]+"|[^'."]+)\."?PUBLIC"?' (?i:does not exist)"""
)


def missing_public_hint(diagnostic: Diagnostic) -> Optional[str]:
    """The chain entry for a database whose ``PUBLIC`` was dropped."""
    match = _NO_PUBLIC.search(text_of(diagnostic))
    if match is None:
        return None
    database = spell(match.group("database").strip('"'))
    return (
        f"The database {database} has no schema PUBLIC that this role can see. forge only names "
        "PUBLIC, it does not create it: create it in Snowflake "
        f'(CREATE SCHEMA "{database}"."PUBLIC";) and run \'fluid apply\' again, or bind the '
        "expose to a schema with another name."
    )


def shared_tag_hints(
    contract: Optional[Mapping[str, Any]], diagnostics: Sequence[Diagnostic]
) -> List[str]:
    """The ways out when a tag already exists in the ``PUBLIC`` of a shared database, where forge
    imports none: it may be another product's."""
    if not contract or not any(
        managed_type(address_of(d)) == "snowflake_tag" and "already exists" in text_of(d)
        for d in diagnostics
    ):
        return []
    mine = owned(contract)
    # The tags live in the first schema of the product's own by key (``_tag_home``).
    keys = _declared(contract) | set(mine)
    if not keys or not mine.get(min(keys), ("", False))[1]:
        return []
    database = spell(mine[min(keys)][0])
    return [
        f"The tag already exists in schema PUBLIC of the shared database {database}, where "
        "forge takes over no tag: another product may have made it. Set "
        "packaging.containers.schema to shared (the product then has no tags), or bind the "
        "expose to a schema of its own."
    ]
