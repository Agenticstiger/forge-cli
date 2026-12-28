# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table forge only maintains: its bucket, database and table are looked up, never managed.

An expose whose ``iceberg.maintenance`` is backend spark with a ``runtime`` other than local is
a table no forge build writes: its own team creates it. :func:`unmanaged` decides, in this one
place, which S3 buckets, Glue databases and Glue tables of the contract are only such exposes'
(one that another expose also uses stays managed). ``aws.py`` then declares none of them,
points every reference at the lookup or the name (:func:`reference`), forgets the old
addresses without destroying (:func:`former_addresses`) and words a missing one
(:func:`explain`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build.providers._iceberg_catalog import is_iceberg_format
from fluid_build.providers.aws.util import warehouse as _warehouse
from fluid_build.util.excerpt import excerpt

from ..base import UnsupportedBindingError
from ..naming import TofuExpr, safe_ident
from ..packaging import ContainerDecision, resolve_packaging
from ..provider_match import is_cloud
from . import aws_layout, aws_table_parameters

_BUCKET_SETTINGS = (
    "aws_s3_bucket_lifecycle_configuration",
    "aws_s3_bucket_server_side_encryption_configuration",
)


@dataclass(frozen=True)
class Unmanaged:
    """What the module looks up and does not manage, by the key of its resource address."""

    buckets: Mapping[str, str] = field(default_factory=dict)
    databases: Mapping[str, str] = field(default_factory=dict)
    #: ``{key: (database, table)}``.
    tables: Mapping[str, Tuple[str, str]] = field(default_factory=dict)
    #: ``{table key: Location}``, where the contract says each table's files are.
    locations: Mapping[str, "Location"] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.buckets or self.databases or self.tables)

    def addresses(self) -> Set[str]:
        """The ``<type>.<key>`` of each bucket, database and table left unmanaged."""
        return {
            *(f"aws_s3_bucket.{key}" for key in self.buckets),
            *(f"aws_glue_catalog_database.{key}" for key in self.databases),
            *(f"aws_glue_catalog_table.{key}" for key in self.tables),
        }


@dataclass(frozen=True)
class Location:
    """Where the contract says a table's files are, without the last slash."""

    #: As a message shows it.
    shown: str
    #: As the inside of a quoted string of the lookup's check.
    spelled: str


def _location(binding: Mapping[str, Any], account_token: str) -> Location:
    """The location ``aws._emit_glue`` would give the table."""
    loc = binding.get("location") or {}
    bucket, path = _warehouse.normalize_location(loc, account_ref=account_token)
    if is_iceberg_format(binding.get("format")):
        path = path.rstrip("/")
    tail = f"/{path}".rstrip("/")
    if not _warehouse.bucket_uses_fallback(loc):
        text = f"s3://{bucket}{tail}"
        return Location(text, aws_table_parameters.quoted(text))
    # The one interpolation is the emitter's own account id, never contract text.
    rest = f"{bucket.replace(account_token, '')}{tail}"
    return Location(
        f"s3://<account>{rest}",
        f"s3://{account_token}{aws_table_parameters.quoted(rest)}",
    )


def _names_runtime(expose: Mapping[str, Any]) -> bool:
    """Does the expose's maintenance run on a runtime of its own, not a build's or local?"""
    iceberg = expose.get("iceberg")
    block = iceberg.get("maintenance") if isinstance(iceberg, Mapping) else None
    if not isinstance(block, Mapping) or block.get("backend", "spark") != "spark":
        return False
    runtime = block.get("runtime")
    return (
        isinstance(runtime, Mapping) and runtime.get("runtime") != "local" and "build" not in block
    )


def _expose_id(expose: Mapping[str, Any]) -> str:
    return str(expose.get("exposeId") or expose.get("id"))


def _written(contract: Mapping[str, Any]) -> List[Tuple[Mapping[str, Any], Set[str]]]:
    """Each build with the exposes that its ``outputs`` name. ``outputs`` that name none, a dbt
    model for example, say as little as none (``util.contract.build_models_expose``)."""
    known = {_expose_id(one) for one in contract.get("exposes") or [] if isinstance(one, Mapping)}
    found = []
    for build in contract.get("builds") or []:
        if isinstance(build, Mapping):
            outputs = build.get("outputs")
            named = map(str, outputs) if isinstance(outputs, (list, tuple)) else ()
            found.append((build, known.intersection(named)))
    return found


def _maintained_only(contract: Mapping[str, Any], expose: Mapping[str, Any]) -> bool:
    """Is this a table no forge build writes, maintained on a runtime of its own? A build of
    any engine that names the expose as an output keeps it managed, and so does one that
    names no expose, which may write it."""
    if not _names_runtime(expose):
        return False
    expose_id = _expose_id(expose)
    return not any(not named or expose_id in named for _build, named in _written(contract))


def _refuse_two_places(
    first: Optional[Tuple[str, str]],
    there: Optional[Location],
    second: Tuple[Any, Any],
    here: Location,
) -> None:
    """Two exposes of one lookup must mean one table at one place: only one is checked."""
    if first is None or (first == tuple(map(str, second)) and there == here):
        return
    raise UnsupportedBindingError(
        "maintained-table-twice",
        f"two exposes name the maintained Glue tables {excerpt('.'.join(first))} and "
        f"{excerpt('.'.join(map(str, second)))}, which share one lookup but differ in name or "
        "location.",
        ("Name the table in one expose, or give both the same database, table and location.",),
    )


def unmanaged(contract: Mapping[str, Any]) -> Unmanaged:
    """The buckets, databases and tables that only maintained-only AWS exposes use."""
    from fluid_build.streaming.compiler import managed_lane_enabled

    from . import aws as _aws  # imported here: aws imports this module

    if not managed_lane_enabled(contract):
        return Unmanaged()
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    packaging = resolve_packaging(contract)
    theirs: Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]] = ({}, {}, {})
    ours: Tuple[Set[str], Set[str], Set[str]] = (set(), set(), set())
    locations: Dict[str, Location] = {}
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") or {}
        if not is_cloud(binding, "aws"):
            continue
        only = _maintained_only(contract, expose)
        expose_id = expose.get("exposeId") or expose.get("id")
        loc = binding.get("location") or {}
        bucket, database, table = loc.get("bucket"), loc.get("database"), loc.get("table")
        glue = database and _aws._glue_cataloged(binding, binding.get("format") or "parquet")
        # A pool container is declared by no expose, so it keeps no other one managed.
        if bucket:
            key = safe_ident(f"{cid}_{bucket}")
            if only:
                theirs[0][key] = str(bucket)
            elif packaging.decision_for("bucket", expose_id) is not ContainerDecision.REFERENCED:
                ours[0].add(key)
        if glue:
            key = safe_ident(f"{cid}_{database}")
            if only:
                theirs[1][key] = str(database)
            elif packaging.decision_for("database", expose_id) is not ContainerDecision.REFERENCED:
                ours[1].add(key)
        if glue and table:
            key = safe_ident(f"{cid}_{database}_{table}")
            if only:
                here = _location(binding, _aws._CALLER_ACCOUNT_TOKEN)
                _refuse_two_places(theirs[2].get(key), locations.get(key), (database, table), here)
                theirs[2][key] = (str(database), str(table))
                locations[key] = here
            else:
                ours[2].add(key)
    buckets, databases, tables = (
        {key: value for key, value in found.items() if key not in kept}
        for found, kept in zip(theirs, ours, strict=True)
    )
    return Unmanaged(buckets, databases, tables, {key: locations[key] for key in tables})


def silent_build_notes(contract: Mapping[str, Any]) -> List[str]:
    """One line per table kept managed only because a build names no expose as its output."""
    from fluid_build.streaming.compiler import managed_lane_enabled

    if not managed_lane_enabled(contract):
        return []
    written = _written(contract)
    silent = [str(build.get("id")) for build, exposes in written if not exposes]
    named = {expose_id for _build, exposes in written for expose_id in exposes}
    notes = []
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") or {}
        expose_id = _expose_id(expose)
        if not silent or expose_id in named or not is_cloud(binding, "aws"):
            continue
        if not _names_runtime(expose):
            continue
        bucket = (binding.get("location") or {}).get("bucket")
        notes.append(
            f"build {', '.join(map(excerpt, silent))} names no expose in its outputs, so forge "
            f"still manages the table of expose {excerpt(expose_id)} and its bucket "
            f"{excerpt(bucket)}: it may write it. Name the exposes that each build writes in its "
            "outputs."
        )
    return notes


def lookups(data: Dict[str, Any], found: Unmanaged, catalog: Mapping[str, Any]) -> None:
    """The data source of each unmanaged bucket and table, so that a missing one stops the
    plan, and so does a table that reads another location than the contract names, or none. A Glue
    database has no data source in ``hashicorp/aws``; its table's lookup needs it. The bucket's
    needs ``s3:ListBucket``. ``catalog`` is what each Glue block names for an emulator."""
    for key, bucket in found.buckets.items():
        data.setdefault("aws_s3_bucket", {}).setdefault(key, {"bucket": bucket})
    for key, (database, table) in found.tables.items():
        data.setdefault("aws_glue_catalog_table", {})[key] = {
            "name": table,
            "database_name": database,
            **catalog,
            "lifecycle": {"postcondition": _reads_there((database, table), found.locations[key])},
        }


#: The words of the lookup's two checks, that :func:`explain` knows them by.
_ELSEWHERE = "reads another location than the contract names"
_NOWHERE = "names no location, and the contract names one"


def _misplaced(table: Tuple[str, str], how: str) -> str:
    return f"Glue table {'.'.join(table)} {how}"


def _reads_there(table: Tuple[str, str], location: Location) -> List[Dict[str, Any]]:
    """The checks of one lookup: a table with no location fails the first alone."""
    # Hadoop's s3a:// and s3n:// name the same place.
    live = (
        'trimsuffix(replace(try(self.storage_descriptor[0].location, ""), "/^s3[an]:/", "s3:"),'
        ' "/")'
    )
    holds = {
        _NOWHERE: f'{live} != ""',
        _ELSEWHERE: f'{live} == "" || {live} == "{location.spelled}"',
    }
    return [
        {
            "condition": TofuExpr(f"${{{condition}}}"),
            "error_message": f"{_misplaced(table, how)} ({location.shown}): orphan removal and "
            "grants would reach other files. Nothing was changed.",
        }
        for how, condition in holds.items()
    ]


def reference(resources: Dict[str, Any], found: Unmanaged) -> None:
    """Take each unmanaged bucket, database and table (with its partition trigger) out of
    ``resources``, and point every reference at the data source, or for a database at its
    name."""
    if not found:
        return
    removed = found.addresses()
    removed |= {f"terraform_data.{aws_layout.partition_trigger(key)}" for key in found.tables}
    for address in removed:
        kind, _, key = address.partition(".")
        blocks = resources.get(kind)
        if blocks is not None:
            blocks.pop(key, None)
            if not blocks:
                del resources[kind]
    looked_up = [f"aws_s3_bucket.{key}." for key in found.buckets]
    looked_up += [f"aws_glue_catalog_table.{key}." for key in found.tables]
    names = {
        f"${{aws_glue_catalog_database.{key}.name}}": name for key, name in found.databases.items()
    }

    def point(value: Any) -> Any:
        if isinstance(value, TofuExpr):
            if value in names:
                return names[value]
            text = str(value)
            for prefix in looked_up:
                text = re.sub(rf"(?<![\w.]){re.escape(prefix)}", f"data.{prefix}", text)
            return TofuExpr(text)
        if isinstance(value, dict):
            out = {key: point(item) for key, item in value.items()}
            if "depends_on" in out:
                out["depends_on"] = [a for a in out["depends_on"] if a not in removed]
                if not out["depends_on"]:
                    del out["depends_on"]
            return out
        if isinstance(value, list):
            return [point(item) for item in value]
        return value

    for kind, blocks in resources.items():
        resources[kind] = {key: point(body) for key, body in blocks.items()}


def looked_up(contract: Mapping[str, Any]) -> Set[str]:
    """The data sources that exist only to look up a maintained table and its bucket. In a
    state they say nothing of who owns the container."""
    found = unmanaged(contract)
    return {
        *(f"data.aws_s3_bucket.{key}" for key in found.buckets),
        *(f"data.aws_glue_catalog_table.{key}" for key in found.tables),
    }


def former_addresses(found: Unmanaged) -> List[str]:
    """Every address an earlier module may hold for what is now unmanaged: the three
    containers, the table's partition trigger, and the bucket's settings and product key.
    Forgetting a setting leaves it on the live bucket."""
    addresses = found.addresses()
    addresses |= {f"terraform_data.{aws_layout.partition_trigger(key)}" for key in found.tables}
    for key in found.buckets:
        addresses |= {f"{kind}.{key}" for kind in _BUCKET_SETTINGS}
        addresses |= {
            f"{kind}.{safe_ident(f'{key}_kms')}" for kind in ("aws_kms_key", "aws_kms_alias")
        }
    return sorted(addresses)


#: What the provider says of a lookup that found nothing, by data source type. An access
#: that is refused says neither.
_NOT_FOUND = {
    "aws_glue_catalog_table": re.compile(r"EntityNotFoundException|couldn't find resource"),
    "aws_s3_bucket": re.compile(r"StatusCode: 404\b|couldn't find resource"),
}


def _errors(output: str) -> List[Tuple[str, str]]:
    """``(address, text)`` of each error of a ``tofu`` run, from its JSON diagnostics
    (``plan -json``) or its printed ones (``import``)."""
    found: List[Tuple[str, str]] = []
    printed: List[str] = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            printed.append(line)
            continue
        diagnostic = event.get("diagnostic") if isinstance(event, dict) else None
        if isinstance(diagnostic, dict) and diagnostic.get("severity") == "error":
            found.append(
                (
                    str(diagnostic.get("address") or ""),
                    f"{diagnostic.get('summary')} {diagnostic.get('detail')}",
                )
            )
    for block in re.split(r"^[\s│]*Error: ", "\n".join(printed), flags=re.MULTILINE)[1:]:
        at = re.search(r"^[\s│]*with ([^\s,]+),", block, flags=re.MULTILINE)
        found.append((at.group(1) if at else "", block))
    return found


def without_lookups(
    contract: Mapping[str, Any], state: Sequence[str], candidates: Sequence[str]
) -> Tuple[List[str], Tuple[str, ...]]:
    """``(state, types)``: the addresses of ``state`` without these lookups, those of an expose
    the contract dropped or moved too, and the container types a state that held any says
    nothing of. Only a maintained table is looked up, so a state without a table's lookup has
    none; one whose bucket ``candidates`` offers for import is left to the guard."""
    mine = looked_up(contract)
    if any(address.startswith("data.aws_glue_catalog_table.") for address in state):
        mine |= {
            address
            for address in state
            if address.startswith("data.aws_glue_catalog_table.")
            or address.startswith("data.aws_s3_bucket.")
            and address.partition(".")[2] not in candidates
        }
    left = [address for address in state if address not in mine]
    return left, () if len(left) == len(state) else ("aws_s3_bucket", "aws_glue_catalog_database")


def _wrong_places(
    errors: List[Tuple[str, str]], found: Unmanaged
) -> Set[Tuple[Tuple[str, str], str]]:
    """The tables of ``found`` whose lookup check failed, each with the words of the check,
    where nothing else failed but lookups that found nothing."""
    wrong: Set[Tuple[Tuple[str, str], str]] = set()
    for address, text in errors:
        said = " ".join(text.split())
        named = [
            (table, how)
            for table in found.tables.values()
            for how in (_NOWHERE, _ELSEWHERE)
            if _misplaced(table, how) in said
        ]
        if named:
            wrong.update(named)
        elif not address.startswith("data.aws_"):
            return set()
    return wrong


def explain(output: str, found: Unmanaged) -> Optional[UnsupportedBindingError]:
    """forge's words for a run whose only errors are lookups of ``found`` that found nothing;
    ``None`` for anything else, which keeps its own text."""
    missing: List[str] = []
    errors = _errors(output)
    wrong = _wrong_places(errors, found)
    if wrong:
        keys = {table: key for key, table in found.tables.items()}
        return UnsupportedBindingError(
            "maintained-table-location",
            " ".join(
                f"{_misplaced(table, how)} ({found.locations[keys[table]].shown}): orphan "
                "removal and grants would reach other files."
                for table, how in sorted(wrong)
            )
            + " Nothing was changed.",
            (
                "Set binding.location (bucket and path) to where the table's files are.",
                "Or have the team that owns the table move it to the location named.",
            ),
        )
    for address, text in errors:
        match = re.fullmatch(r"data\.(aws_glue_catalog_table|aws_s3_bucket)\.(\w+)", address)
        if not match or not _NOT_FOUND[match[1]].search(text):
            return None
        kind, key = match[1], match[2]
        if kind == "aws_s3_bucket" and key in found.buckets:
            missing.append(f"S3 bucket {excerpt(found.buckets[key])}")
        elif kind == "aws_glue_catalog_table" and key in found.tables:
            missing.append(f"Glue table {excerpt('.'.join(found.tables[key]))}")
        else:
            return None
    if not missing:
        return None
    names = ", ".join(sorted(set(missing)))
    return UnsupportedBindingError(
        "maintained-table-missing",
        f"{names} does not exist. Its own team creates it, because no forge build writes it: "
        "forge only maintains it. Nothing was changed.",
        (
            "Have the team that owns the table create it, then run the command again.",
            "Check binding.location (database, table and bucket) and the region.",
        ),
    )


@dataclass(frozen=True)
class UnownedWrite:
    """What the saved plan would write to govern a table that is not this product's."""

    table: str
    #: The product the table's marker names, ``None`` for a table with none.
    owner: Optional[str]
    writes: Tuple[str, ...]


@dataclass(frozen=True)
class _Governed:
    """A maintained table the contract has Lake Formation settings for."""

    database: str
    table: str
    #: The bucket and prefix of its location registration and bucket policy.
    bucket: Optional[str]
    path: str


def _governed(contract: Mapping[str, Any]) -> Dict[str, _Governed]:
    from . import aws as _aws  # imported here: aws imports this module

    found = unmanaged(contract)
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    governed: Dict[str, _Governed] = {}
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") or {}
        loc = binding.get("location") or {}
        database, table = loc.get("database"), loc.get("table")
        key = safe_ident(f"{cid}_{database}_{table}")
        if key not in found.tables or not (binding.get("governance") or {}).get("lakeFormation"):
            continue
        bucket, path = _aws._lf_location(loc, _aws._LEGACY_PLACEMENT)
        # Glue keeps its names in lower case, and a plan may show either.
        governed[key] = _Governed(str(database).lower(), str(table).lower(), bucket, path)
    return governed


def _first(value: Any) -> Mapping[str, Any]:
    block = value[0] if isinstance(value, list) and value else None
    return block if isinstance(block, Mapping) else {}


def _same_bucket(wanted: Optional[str], planned: str, account_token: str) -> bool:
    if wanted is None:
        return False
    pattern = re.escape(wanted).replace(re.escape(account_token), r"[0-9]{12}")
    return re.fullmatch(pattern, planned) is not None


def _concerned(
    kind: str,
    after: Any,
    governed: Mapping[str, _Governed],
    declared: Set[Tuple[str, str]],
) -> List[str]:
    """The keys of the ``governed`` tables a planned Lake Formation resource or bucket policy
    reaches. One whose target cannot be told reaches them all. ``declared`` are the tables the
    module declares as this product's own."""
    from . import aws as _aws

    every = list(governed)
    if not isinstance(after, Mapping):
        return every
    token = _aws._CALLER_ACCOUNT_TOKEN
    if kind == "aws_s3_bucket_policy":
        bucket = after.get("bucket")
        if not bucket:
            return every
        return [k for k, t in governed.items() if _same_bucket(t.bucket, str(bucket), token)]
    if kind == "aws_lakeformation_resource":
        arn = str(after.get("arn") or "")
        if not arn:
            return every
        place = arn.partition(":::")[2]
        bucket, _, path = place.partition("/")
        return [
            k
            for k, t in governed.items()
            if _same_bucket(t.bucket, bucket, token) and path.rstrip("/") == t.path.rstrip("/")
        ]
    targets = []
    for block, name in (
        ("table", "name"),
        ("table_with_columns", "name"),
        ("data_cells_filter", "table_name"),
        ("table_data", "table_name"),
        ("database", None),
    ):
        first = _first(after.get(block))
        if first:
            database = first.get("name" if name is None else "database_name")
            table = first.get(name) if name else None
            targets.append((str(database or "").lower(), str(table).lower() if table else None))
    if not targets:
        return every
    reached: List[str] = []
    for database, table in targets:
        if not database:
            return every
        exact = [k for k, t in governed.items() if (t.database, t.table) == (database, table)]
        if exact:
            reached += exact
        elif (database, str(table)) not in declared:
            # The database, or a view in it that reads its tables.
            reached += [k for k, t in governed.items() if t.database == database]
    return reached


def _unread() -> UnsupportedBindingError:
    return UnsupportedBindingError(
        "maintained-table-owner-unread",
        "the saved plan does not show whose the table forge only maintains is, so what would "
        "govern it cannot be checked; nothing was changed.",
        ("Re-run the command: its plan is made again from the table as it is then.",),
    )


def unowned_writes(
    contract: Mapping[str, Any],
    read_plan: Callable[[], Any],
    owns: Callable[[Mapping[str, Any]], bool],
    owner: Callable[[Mapping[str, Any]], Optional[str]],
) -> List[UnownedWrite]:
    """Each maintained table that is not this product's (``owns``, of the values the plan's
    prior state holds of its lookup) and that the saved plan would start or change to govern.

    A plan that changes no Lake Formation resource and no bucket policy of such a table passes,
    as does a contract that governs none, whose plan is not read."""
    governed = _governed(contract)
    if not governed:
        return []
    plan = read_plan()
    if not isinstance(plan, Mapping):
        raise _unread()
    changes = [c for c in plan.get("resource_changes") or [] if isinstance(c, Mapping)]
    declared = {
        (str(after.get("database_name")).lower(), str(after.get("name")).lower())
        for c in changes
        if c.get("type") == "aws_glue_catalog_table" and c.get("mode", "managed") == "managed"
        for after in [(c.get("change") or {}).get("after") or {}]
        if after.get("table_type") != "VIRTUAL_VIEW"
    }
    writes: Dict[str, List[str]] = {}
    for change in changes:
        kind = str(change.get("type") or "")
        detail = change.get("change") or {}
        if not {"create", "update"} & set(detail.get("actions") or []):
            continue
        if kind != "aws_s3_bucket_policy" and not kind.startswith("aws_lakeformation_"):
            continue
        # The account's tag definitions and settings are no table's.
        if kind in ("aws_lakeformation_lf_tag", "aws_lakeformation_data_lake_settings"):
            continue
        for key in dict.fromkeys(_concerned(kind, detail.get("after"), governed, declared)):
            writes.setdefault(key, []).append(str(change.get("address") or ""))
    if not writes:
        return []
    root = ((plan.get("prior_state") or {}).get("values") or {}).get("root_module") or {}
    looked_up = {
        str(r.get("address")): r.get("values")
        for r in root.get("resources") or []
        if isinstance(r, Mapping) and r.get("mode") == "data"
    }
    found: List[UnownedWrite] = []
    for key, addresses in sorted(writes.items()):
        values = looked_up.get(f"data.aws_glue_catalog_table.{key}")
        if not isinstance(values, Mapping):
            raise _unread()
        if not owns(values):
            table = f"{governed[key].database}.{governed[key].table}"
            found.append(UnownedWrite(table, owner(values), tuple(sorted(addresses))))
    return found
