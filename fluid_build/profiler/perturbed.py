# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cell perturbation in a profile: a sensitive sum dominance would withhold, released with noise.

An expose opts in with ``policy.privacy.sensitiveSums: perturb`` and names a grouping with
``policy.privacy.perturbation.groupBy`` (one to eight of its columns). Its sensitive number
columns then have their sum released with keyed noise (:mod:`fluid_build.distortion._cells`)
where the output check would have withheld it for dominance: the cells of that grouping and
their total together, so the figures add up and none of them is the measured one.

This module holds the opt-in, its refusals (all before any record is read) and the release.
The refusals the contract makes alone (no ``contributorKey``, a ``groupBy`` that is not one to
eight declared columns of single values, a sensitive column that a scale, shift or permute rule
also moves, a type that states no scale or one above 38, an invalid base share or secret source)
come from one function, :func:`contract_refusals`, which :func:`prepare` and ``fluid validate``
both call: validate reports every one, and looks up no secret. The output rule leaves room for the
noise of a dominated cell, for either sign, or it is refused before any read (a p-ratio above
about 0.11 does not).
The runner calls :func:`prepare` before it reads anything, keeps what :func:`apply` needs while
it measures each table, and calls :func:`apply` for each table once the table's other
statistics, its periods included, are formed.

**The named grouping.** Every run of an opted-in expose forms the grouping the contract names
from the records: the contributors' totals in each group of the named columns, a group whose
key holds a null as one more cell that is never written. It does so whether or not a declared
grouped mean publishes it. Its units are contributors (the contract's ``contributorKey``). Every
cell is perturbed together with a total that is the exact sum of the released cells, and the
total is what the ungrouped ``sum`` and the ungrouped ``mean/1`` of the column state, in every
profile of the expose. A profile with a bundle and one without it therefore release the same
total from the same records and the same secret, and differencing them gives nothing. A declared
grouped ``mean`` of the column by the one column the contract names is written from the released
cells, each group's mean as the registry spells a mean, from the released sum and never from the
measured one. None of the cells is withheld, so secondary suppression does not run on the
grouping.

**When it does not apply.** The column is not perturbed, and every figure of it that states a
sum is withheld: the ``sum`` metric, the ungrouped mean, every grouped mean (by columns, bins or a
link, every group) and the monthly period means, as a secondary suppression (``D``). Its counts,
and every statistic that states no sum, are written as the checks write them, and the profile
names the column and the reason (never a value). A sum written exactly beside a released run of
the same records and secret would give back, by difference, what the noise hides, so a fallback
never states one. It does so whenever:

- a cell is withheld by the output check as small or as holding two values, a contributor total
  is below zero, or the audit fails (:mod:`fluid_build.distortion._cells`);
- another grouped mean of the column (by a column, the bins of a number, or a link) publishes at
  least one cell, or the monthly periods publish a sum of the column: either would give a cell of
  another grouping beside the released ones;
- a group of the named grouping is held back by the level histogram of its column, or a consumer
  query groups by that column and a group is not published: the sum would give back what the
  histogram withholds;
- a ``sum`` or an ungrouped mean of the column is withheld for a reason other than dominance (a
  binned number's sum, say): only ``O``, ``T``, ``M`` and the complements of a dominated group
  are lifted;
- the column's declared type is not a number, yet it holds numbers, so it states no scale to
  round to.
  A sensitive column whose declared type is a number but states none (a double, a plain
  decimal) is refused before any record is read, since a sum written plainly beside a released
  one would give back what the noise hides; a sensitive column declared as another type that
  holds numbers falls back here.

No draw is made again after one fails.

**Limits.** Profiles of the column from before the opt-in combine with later ones: publish one or
the other, and do not change ``perturbation.groupBy`` between profiles of one source. Every expose
over one binding is held to one treatment, column by column: for each sensitive number column an
opted-in expose perturbs, every expose that declares the column (those a run does not profile too,
and those another run profiles alone) must opt in with the same grouping, contributor key, secret,
base share, scale for that column and sensitive columns that are not numbers, or ``fluid validate``
and the profile refuse the contract before any record is read. That link is made by the binding
the contract names. The source a run reads links exposes only within that run: an expose bound to
a dataset of its own is not linked to another run's file, even when an opted-in expose was read
from it. One contract is held to it, not the world: another contract, or a copy of the records
in another file, that reads the same data without the opt-in is not seen, and publishes the exact
sum.

Bindings are compared by the dataset they name (:mod:`fluid_build._dataset_names`), and a binding
spelled any other way than the folded ones is another binding. What is folded: ``s3``, ``s3a``
and ``s3n``; ``gs`` and ``gcs``; a bucket and a path beside the URL they make; the ``https`` forms
of a Google Cloud, Amazon or Azure object, and Azure's ``abfs``, ``abfss``, ``wasb`` and ``wasbs``;
the case of a scheme, a host and a bucket; a trailing or doubled slash; a table name written beside
an object path; the identifiers of a table as their engine folds them, quoted or not, a dotted
name written as one ``table`` or as the whole location, the default Postgres schema and port, and
a host in any case. A table with no quoted identifier and no BigQuery rule is the same table under
any platform label, whatever its Snowflake account or host, when the parts it names are the same.
The case of a BigQuery name counts. Not folded, and so other bindings: ``hdfs``, MySQL, a percent
encoded name, a quoted name against one under another platform label, a Postgres mapping without a
host against a URL, a host spelled another way (``localhost`` and ``127.0.0.1``), and a Glue
binding with a bucket and a path against an Athena binding with a database and a table.

Two tables whose unquoted parts match are one binding whatever the account, host, port or engine,
and so is a table under a shared object prefix; a contract that holds such bindings apart must opt
in alike.

A reader with a loose prior on a dominant contributor's total can usually tell the sign of its
noise from the figure itself; with the sign known, the largest contributor is bounded to an
interval at least ``p`` times its size wide, the known limit of noise infusion. The total has no
noise of its own: it is the exact sum of cells that each pass the width check.

One output rule per secret and source. Releases of one source under two output rules (another
dominance share, dominance count or p-ratio) with one secret draw their noise apart, and a reader
who sets them side by side can narrow the interval for the largest contributor below ``p`` times
its size. Use one rule for a source and a secret, in a profile as in a library call.

Repeated releases are not free. The largest contributor of a dominated cell is the natural
attacker: it knows its own total and any change it makes to it. The cell's draw is keyed on that
total, so a change of it draws afresh and the change in the figure does not give the cell's noise
factor or its total. Two draws of one cell still narrow the interval the largest contributor's
total is bounded to. A change in another contributor keeps the draw. Renaming a group,
regrouping, or a change of the largest contributor also draws afresh. The review file holds the
distances that give the exact figures back with the release, and stays with the owner. The
engine refuses the new contract fields until its next spec pin.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import (
    Any,
    Dict,
    FrozenSet,
    Hashable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)
from urllib.parse import urlsplit

from fluid_build import _dataset_names as names
from fluid_build import _privacy_opt_in as opt_in
from fluid_build.distortion import _cells
from fluid_build.distortion._keys import (
    DistortionError,
    DistortionKey,
    DistortionSecretMissing,
    SecretSource,
    read_key,
)
from fluid_build.policy._common import iter_exposes, list_at
from fluid_build.profiler import confidentiality, disclosure, holding, references
from fluid_build.profiler import review as review_file
from fluid_build.profiler import sources as source_reader
from fluid_build.util.ref_confinement import format_pointer

__all__ = [
    "DeclaredMean",
    "ExposeOptIn",
    "Outcome",
    "Pending",
    "PerturbationRefused",
    "apply",
    "check_contract",
    "contract_refusals",
    "note_mean",
    "opted_in",
    "pending",
    "prepare",
    "scale_of",
]

_OPT_IN = opt_in.OPT_IN
_privacy = opt_in.privacy
_any_opt_in = opt_in.any_opt_in
_MEMBERS = frozenset({"groupBy", "basePercent", "secretEnv", "secretKeyring"})
_DISTORTING = frozenset({"scale", "shift", "permute"})
#: The most decimal places a perturbed column may state, and the most columns of the grouping.
MOST_SCALE = 38
MOST_GROUP_COLUMNS = 8
_GROUPED_KEYS = ("groupBy", "groupByBins", "groupByLink")
#: The statuses of a figure that dominance withheld, or that is free: the ones a perturbed sum may
#: replace. A complement of a dominated group (``D``) is lifted on the named grouping only.
_LIFTED = frozenset(
    {
        disclosure.FREE,
        disclosure.DOMINANCE_BY_ONE,
        disclosure.DOMINANCE_BY_TWO,
        disclosure.CONCENTRATION,
    }
)


class PerturbationRefused(Exception):
    """A cell perturbation the contract cannot ask for. ``event`` is a stable code."""

    def __init__(self, event: str, message: str):
        super().__init__(message)
        self.event = event


@dataclass(frozen=True)
class ExposeOptIn:
    """One expose that opts in: its key, its noise table, the base share and the columns."""

    key: DistortionKey = field(repr=False)
    table: _cells.NoiseTable = field(repr=False)
    base: Fraction
    #: The sensitive number columns whose sum is perturbed, each with its decimal scale.
    scales: Mapping[str, int]
    #: The columns of the grouping the contract names.
    group_by: Tuple[str, ...] = ()
    #: The sensitive columns whose declared type is not a number: if they hold numbers, every
    #: sum of them is withheld.
    unscaled: FrozenSet[str] = frozenset()


def scale_of(type_name: Any) -> Optional[int]:
    """The decimal scale a column type states: 0 for a whole number type, ``None`` if unstated.

    Read by the one parser the contract's expressions use (:mod:`fluid_build.fluid_sql._types`),
    so a type has the same scale here as there.
    """
    from fluid_build.fluid_sql._types import column_type

    read = column_type(type_name)
    return read.type.scale if read is not None and read.declared_scale else None


def _asks(privacy: Mapping[str, Any], where: str) -> bool:
    """Whether the expose opts in; a value that is not one of the two is refused."""
    stated = privacy.get("sensitiveSums", "suppress")
    if stated not in ("suppress", _OPT_IN):
        raise PerturbationRefused(
            "profile_perturbation_invalid",
            f"{where}.sensitiveSums is suppress or perturb",
        )
    return bool(stated == _OPT_IN)


def opted_in(contract: Mapping[str, Any], expose_ids: Sequence[str]) -> bool:
    """Whether any of *expose_ids* opts in to cell perturbation (a plain read of the contract)."""
    wanted = set(expose_ids)
    return any(
        _privacy(expose).get("sensitiveSums") == _OPT_IN
        for expose in iter_exposes(dict(contract))
        # an exposeId the schema has not vetted may be a list or a document: it names no expose
        if isinstance(expose.get("exposeId"), str) and expose["exposeId"] in wanted
    )


def _base(perturbation: Mapping[str, Any], where: str) -> Fraction:
    raw = perturbation.get("basePercent", 10)
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal)):
        raise PerturbationRefused(
            "profile_perturbation_invalid", f"{where}.basePercent is a number from 10 to 100"
        )
    try:
        return _cells.validate_base(Fraction(str(raw)) / 100)
    except (ValueError, ZeroDivisionError):
        raise PerturbationRefused(
            "profile_perturbation_invalid",
            f"{where}.basePercent is a number from 10 to 100: the base may widen, not narrow",
        ) from None


def _source(perturbation: Mapping[str, Any], where: str) -> SecretSource:
    """The secret's place, in the namespace every distortion key is read from.

    A contract may be someone else's and may name any variable, so the name goes through the
    one check the distortion keys use (:class:`SecretSource`) before anything is read. A refusal
    names the field and never the name given or whether anything is set there.
    """
    try:
        return SecretSource(perturbation.get("secretEnv"), perturbation.get("secretKeyring"))
    except DistortionError as exc:
        field = _refused_field(perturbation)
        raise PerturbationRefused(
            "profile_perturbation_invalid", f"{where}{field}: {exc}"
        ) from None


def _refused_field(perturbation: Mapping[str, Any]) -> str:
    """``.secretEnv`` or ``.secretKeyring`` for the one the namespace check refuses, else ``""``."""
    for member, argument in (("secretEnv", "env"), ("secretKeyring", "keyring")):
        if perturbation.get(member) is None:
            continue
        try:
            SecretSource(**{argument: perturbation[member]})
        except DistortionError:
            return f".{member}"
    return ""


def _declared_columns(expose: Mapping[str, Any]) -> List[Tuple[str, Any]]:
    """The expose's declared columns as ``(name, type)``, in the contract's order."""
    return [
        (str(entry["name"]), entry.get("type"))
        for entry in list_at(expose, "contract", "schema")
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
    ]


def _group_by(
    perturbation: Mapping[str, Any], expose: Mapping[str, Any], where: str
) -> Tuple[str, ...]:
    """The columns of the grouping the contract names, each a declared column of the expose."""
    raw = perturbation.get("groupBy")
    if (
        not isinstance(raw, list)
        or not 1 <= len(raw) <= MOST_GROUP_COLUMNS
        or not all(isinstance(each, str) and each for each in raw)
        or len(set(raw)) != len(raw)
    ):
        raise PerturbationRefused(
            "profile_perturbation_invalid",
            f"{where}.groupBy names the columns of the grouping: one to {MOST_GROUP_COLUMNS} "
            "distinct columns of the expose, which sensitiveSums: perturb needs",
        )
    declared = dict(_declared_columns(expose))
    for name in raw:
        if name not in declared:
            raise PerturbationRefused(
                "profile_perturbation_invalid",
                f"{where}.groupBy names {name}, which is not a column the expose declares",
            )
        if _holds_structures(declared[name]):
            raise PerturbationRefused(
                "profile_perturbation_invalid",
                f"{where}.groupBy names {name}, whose type holds arrays or documents rather "
                "than single values, which a grouping is not keyed on",
            )
    return tuple(raw)


#: The base names of the types whose values are lists or documents.
_STRUCTURED_TYPES = frozenset(
    "array list set json jsonb object map struct row record variant super".split()
)


def _holds_structures(type_name: Any) -> bool:
    """Whether a declared type holds lists or documents (an array, a map, a document, a struct)."""
    text = str(type_name or "").strip().lower()
    if text.endswith("[]"):
        return True
    cut = min((at for at in (text.find("<"), text.find("(")) if at >= 0), default=len(text))
    return text[:cut].strip() in _STRUCTURED_TYPES


def _scales(
    expose: Mapping[str, Any], sensitive: FrozenSet[str], where: str
) -> Tuple[Dict[str, int], FrozenSet[str]]:
    """The sensitive columns of the expose that hold numbers of a stated scale, by column.

    A scale above the most, or above the stated precision, is refused (a hostile type would
    stall the rounding), and so is a sensitive number type that states no scale (a double, a
    plain decimal): there is no place to round its sum, and a sum written plainly beside a
    released one would give back what the noise hides. The second value is the sensitive columns
    whose declared type is not a number.
    """
    from fluid_build.fluid_sql._types import NUMBER, column_type

    found: Dict[str, int] = {}
    other = set()
    for name, type_name in _declared_columns(expose):
        if name not in sensitive:
            continue
        read = column_type(type_name)
        if read is None:
            problem = _unreadable_decimal(type_name)
            if problem is not None:
                raise PerturbationRefused(
                    "profile_perturbation_invalid", f"{where}: column {name} {problem}"
                )
            other.add(name)
            continue
        if read.type.kind != NUMBER:
            other.add(name)
            continue
        scale = read.type.scale
        if scale is None:
            raise PerturbationRefused(
                "profile_perturbation_invalid",
                f"{where}: column {name} is a sensitive number whose type states no scale, "
                "which a perturbed sum rounds to: give it a decimal scale, or use "
                "sensitiveSums: suppress",
            )
        if scale > MOST_SCALE:
            raise PerturbationRefused(
                "profile_perturbation_invalid", f"{where}: column {name} {_TOO_FINE}"
            )
        found[name] = scale
    return found, frozenset(other)


_TOO_FINE = (
    f"states a scale above {MOST_SCALE} or above its precision, which a perturbed sum does not "
    "round to"
)
_DECIMAL_BASES = frozenset({"decimal", "dec", "numeric", "number", "bignumeric"})


def _unreadable_decimal(type_name: Any) -> Optional[str]:
    """Why a decimal whose parameters the shared parser rejects is refused, else ``None``.

    The parser gives no type to a decimal with a scale above its precision or digits past any
    precision, and such a column is a number all the same: it is refused, not taken for another
    type. A decimal whose parameters are not digits states no scale to round to.
    """
    from fluid_build.util.column_type import split_type_params

    if not isinstance(type_name, str):
        return None
    base, params = split_type_params(" ".join(type_name.strip().lower().split()))
    if base not in _DECIMAL_BASES or params is None:
        return None
    if re.fullmatch(r"\d+\s*(?:,\s*\d+)?", params.strip()):
        return _TOO_FINE
    return "is a sensitive number whose type states no scale to round to"


def _refuse_distorted(privacy: Mapping[str, Any], scales: Mapping[str, int], where: str) -> None:
    rules = privacy.get("masking")
    for rule in rules if isinstance(rules, list) else ():
        if (
            isinstance(rule, Mapping)
            and isinstance(rule.get("strategy"), str)
            and rule["strategy"] in _DISTORTING
            and isinstance(rule.get("column"), str)
            and rule["column"] in scales
        ):
            raise PerturbationRefused(
                "profile_perturbation_scaled_column",
                f"{where}: column {rule['column']} is sensitive and a {rule['strategy']} rule "
                "moves it, so its sum is not also perturbed. Use one or the other for a column.",
            )


def prepare(
    contract: Mapping[str, Any],
    expose_ids: Sequence[str],
    contributor_keys: Mapping[str, Tuple[str, ...]],
    sensitive: Mapping[str, FrozenSet[str]],
    rule: disclosure.DisclosureRule = disclosure.ACRO_DEFAULT,
    sources: Optional[Mapping[str, Tuple[str, Optional[str]]]] = None,
    cwd: Optional[Path] = None,
) -> Dict[str, ExposeOptIn]:
    """The exposes of *expose_ids* that opt in, each with its key, or the refusal.

    *rule* is the output rule the profile applies: one with a dominance share or a p-ratio of 0,
    or that leaves no room for the noise of a dominated cell, is refused for an opt-in. *sources*
    gives each expose's source and table as the profile reads them (a relative path is read
    against *cwd*). Exposes are linked as one source by the binding the contract names, and, within
    this run, by the source the run reads for each. Every expose of the contract over a source
    that an opted-in expose reads, those the run does not profile too, is held to it column by
    column: for each sensitive number column the opted-in expose perturbs, every expose that
    declares the column must opt in and agree on the grouping, the contributor key, the place of
    the secret, the base share, the column's scale and the sensitive columns that are not numbers.
    An expose that does not declare the column writes no sum of it and is not compared, and nor
    is an expose that declares only sensitive columns that are not numbers. An expose that writes
    the column's sum plainly beside a released one would give back what the noise hides.

    Every refusal is of the contract and the environment alone: nothing has been read. The
    secret is read once for each distinct place it is named (the environment variable or the
    keyring entry), however many exposes name it, and named only by where it was looked for.
    """
    wanted = set(expose_ids)
    parsed: Dict[str, Tuple[Tuple[Any, ...], FrozenSet[str], Tuple[Any, Any]]] = {}
    for expose in iter_exposes(dict(contract)):
        expose_id = expose.get("exposeId")
        if not isinstance(expose_id, str) or expose_id not in wanted:
            continue
        opt = _parse(expose, expose_id, contributor_keys, sensitive.get(expose_id), rule)
        if opt is not None:
            parsed[expose_id] = opt
    _agree(contract, wanted, parsed, sources, cwd, rule)
    found: Dict[str, ExposeOptIn] = {}
    keyed: Dict[Tuple[Any, Any], Tuple[DistortionKey, _cells.NoiseTable]] = {}
    for expose_id, (settings, other, place) in parsed.items():
        if place not in keyed:
            try:
                key = read_key(SecretSource(place[0], place[1]))
            except DistortionSecretMissing as exc:
                raise PerturbationRefused("profile_perturbation_secret_missing", str(exc)) from None
            keyed[place] = (key, _cells.NoiseTable(key))
        key, table = keyed[place]
        group_by, base, scales = settings[0], settings[3], dict(settings[4])
        found[expose_id] = ExposeOptIn(key, table, base, scales, group_by, other)
    return found


def _parse(
    expose: Mapping[str, Any],
    expose_id: str,
    contributor_keys: Mapping[str, Tuple[str, ...]],
    sensitive: Optional[FrozenSet[str]],
    rule: Optional[disclosure.DisclosureRule],
) -> Optional[Tuple[Tuple[Any, ...], FrozenSet[str], Tuple[Any, Any]]]:
    """An expose's treatment: its settings, its other sensitive columns and the secret's place.

    ``None`` for an expose that does not opt in. A refusal names where it is in the contract.
    This is every refusal the contract makes alone, in one place for the run and for
    ``fluid validate`` (:func:`contract_refusals`). The output *rule* adds the room check, and
    is left out where there is no rule yet (a contract read on its own).
    """
    privacy = _privacy(expose)
    where = f"exposes[{expose_id}].policy.privacy"
    perturbation = privacy.get("perturbation")
    if not _asks(privacy, where):
        if perturbation is not None:
            raise PerturbationRefused(
                "profile_perturbation_not_opted_in",
                f"{where}.perturbation is set and sensitiveSums is not perturb: set "
                "sensitiveSums to perturb, or remove perturbation",
            )
        return None
    if rule is not None and not _cells.has_room(rule):
        raise PerturbationRefused(
            "profile_perturbation_invalid",
            f"{where}.sensitiveSums is perturb and the output rule leaves no room for its "
            "noise: its dominance share and p-ratio must be above zero and narrow enough "
            "to leave it room, or use sensitiveSums: suppress",
        )
    if perturbation is None:
        perturbation = {}
    if not isinstance(perturbation, Mapping) or set(perturbation) - _MEMBERS:
        raise PerturbationRefused(
            "profile_perturbation_invalid",
            f"{where}.perturbation holds groupBy, basePercent, secretEnv and secretKeyring only",
        )
    if expose_id not in contributor_keys:
        raise PerturbationRefused(
            "profile_perturbation_needs_contributor_key",
            f"{where}.sensitiveSums is perturb and the expose declares no contributorKey: "
            "declare the primary key columns as contributorKey, so that each record is its "
            "own unit",
        )
    group_by = _group_by(perturbation, expose, f"{where}.perturbation")
    base = _base(perturbation, f"{where}.perturbation")
    _source(perturbation, f"{where}.perturbation")
    scales, other = _scales(expose, sensitive or frozenset(), where)
    _refuse_distorted(privacy, scales, where)
    place = (perturbation.get("secretEnv"), perturbation.get("secretKeyring"))
    settings = (
        group_by,
        contributor_keys[expose_id],
        place,
        base,
        tuple(sorted(scales.items())),
        tuple(sorted(other)),
    )
    return settings, other, place


_LOCATION_KEYS = ("path", "uri", "url", "file", "location")


def _file_identity(path: Path) -> Hashable:
    """A file by the device and inode the file system gives it, else by its normal real path."""
    try:
        resolved = os.path.realpath(path)
    except ValueError:
        return ("path", str(path))
    try:
        found = os.stat(resolved)
    except (OSError, ValueError):
        return ("path", resolved)
    return ("inode", found.st_dev, found.st_ino)


def _identity(where: str, table: Optional[str], cwd: Optional[Path]) -> Hashable:
    """What a source is, however it is spelled: the same file or table gives the same value.

    A file is read as the profiler reads it (``~``, a ``file://`` URL, a path against *cwd*) and
    taken by its device and inode, so a link or a spelling in another case is the same file. An
    object store is its store, bucket and key (``s3``, ``s3a`` and ``s3n`` are one store, as are
    ``gs`` and the ``https`` form of a bucket; a table name beside one is not part of it). A
    database is its engine, host (in lower case),
    port (the engine's default if none), database and table (as the engine folds it, in the
    engine's default schema if it names none); the user and the password name no other source.
    A host spelled another way (``localhost`` and ``127.0.0.1``) is not known to be the same.
    A Kafka topic is its name, on any brokers.
    """
    topic = source_reader.topic_of(where)
    if topic is not None:
        return ("topic", topic)
    scheme = source_reader._scheme(where)
    named = (table or "").lower()
    stored = names.object_identity(where)
    if stored is not None:
        return stored
    engine = source_reader.DATABASE_SCHEMES.get(scheme)
    if engine is not None and engine != "sqlite":
        try:
            parts = urlsplit(where)
            port = parts.port
        except ValueError:
            return ("text", where, named)
        return names.database_identity(engine, parts.hostname or "", port, parts.path, table)
    try:
        path = source_reader.local_file(where, cwd=cwd or Path.cwd())
        if path is None:
            return ("text", where, named)
        return ("file", _file_identity(path), named)
    except (OSError, ValueError):
        return ("text", where, named)


def _binding_source(expose: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The source and table the contract's binding names, when it names a place as text.

    A bucket and a path name the object store URL they make.
    """
    binding = expose.get("binding")
    location = binding.get("location") if isinstance(binding, Mapping) else None
    platform = binding.get("platform") if isinstance(binding, Mapping) else None
    if isinstance(location, str):
        return location, None
    if isinstance(location, Mapping):
        table = location.get("table")
        table = table if isinstance(table, str) else None
        url = names.bucket_url(location, platform)
        if url is not None:
            return url, table
        for key in _LOCATION_KEYS:
            if isinstance(location.get(key), str):
                return location[key], table
    return None, None


def _binding_identities(expose: Mapping[str, Any], cwd: Optional[Path]) -> List[Hashable]:
    """The logical binding of an expose, as every identity the dataset it names has.

    Only the location counts: the format does not make another dataset, and the platform label
    only picks how a table's identifiers fold (a table also has an identity without it, see
    :func:`fluid_build._dataset_names.table_identities`).
    """
    binding = expose.get("binding")
    location = binding.get("location") if isinstance(binding, Mapping) else None
    platform = binding.get("platform") if isinstance(binding, Mapping) else None
    topic = _bound_topic(expose)
    found: List[Hashable] = [] if topic is None else [("topic", topic)]
    where, table = _binding_source(expose)
    if where is not None:
        found.append(_identity(where, table, cwd))
        if isinstance(location, str):
            found.extend(names.text_table_identities(where, platform))
        return found
    tables = names.table_identities(location, platform)
    if tables:
        return [*found, *tables]
    named = location if location is not None else binding
    return [*found, ("binding", _canonical_text(named))]


def _bound_topic(expose: Mapping[str, Any]) -> Optional[str]:
    """The Kafka topic a binding names, as a run names one: without its brokers.

    ``format: kafka_topic`` is Kafka's on any platform; without it, a Google Cloud topic is
    Pub/Sub's. A Kafka topic with no name of its own is named by its expose, and a Confluent one
    by its table first, as forge names each (:mod:`fluid_build.iac.kafka_topics`,
    :mod:`fluid_build.iac.providers.confluent`).
    """
    from fluid_build.iac.provider_match import is_cloud

    binding = expose.get("binding")
    if not isinstance(binding, Mapping):
        return None
    location = binding.get("location")
    location = location if isinstance(location, Mapping) else {}
    confluent = is_cloud(binding, "confluent")
    kafka = confluent or str(binding.get("format") or "").strip().lower() == "kafka_topic"
    topic = location.get("topic")
    if not kafka and names.is_google(binding.get("platform")):
        return None
    if not topic and kafka:
        topic = (location.get("table") if confluent else None) or expose.get("exposeId")
    return str(topic) if topic and isinstance(topic, (str, int)) else None


def _canonical_text(node: Any) -> str:
    """One text for a binding as the contract spells it, whatever its keys and nesting.

    Keys that cannot be sorted as they are (mixed kinds, a schema error) are sorted by their text
    and kind, so the order they are written in never makes two bindings of one.
    """
    try:
        return json.dumps(node, sort_keys=True, default=str)
    except (TypeError, ValueError, RecursionError):
        pass
    try:
        return json.dumps(_ordered(node), default=str)
    except (TypeError, ValueError, RecursionError):
        return type(node).__name__


def _ordered(node: Any) -> Any:
    """*node* with every mapping as a list of ``[key text, value]`` pairs in one order."""
    if isinstance(node, Mapping):
        pairs = sorted(node.items(), key=lambda pair: (str(pair[0]), type(pair[0]).__name__))
        return [[str(key), _ordered(value)] for key, value in pairs]
    if isinstance(node, (list, tuple)):
        return [_ordered(value) for value in node]
    return node


def _read_opt_in(
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    rule: Optional[disclosure.DisclosureRule],
) -> Optional[Tuple[Tuple[Any, ...], FrozenSet[str], Tuple[Any, Any]]]:
    """An expose's treatment as the contract alone gives it, or the refusal it makes.

    Looks up no secret and reads no record. ``None`` for an expose that does not opt in.
    """
    expose_id = str(expose.get("exposeId"))
    try:
        sensitive = confidentiality.sensitive_columns(contract, [expose_id]).get(expose_id)
    except confidentiality.ConfidentialityError:
        sensitive = None
    keys = holding.declared_keys([expose], [expose_id])
    return _parse(expose, expose_id, keys, sensitive, rule)


#: What a declaration of the wrong shape raises where it is read: it is unreadable, not a crash.
_UNREADABLE = (TypeError, AttributeError, ValueError, OverflowError, KeyError)


def contract_refusals(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """Each refusal the contract makes alone, as ``(exposeId, message)``, in the contract's order.

    The refusals :func:`prepare` makes of an expose before it reads a record, bar the secret
    (looked up in the environment) and the room the output rule leaves (the rule is the
    profile's): no ``contributorKey``, a ``groupBy`` that is not one to eight declared scalar
    columns, a sensitive column that a scale, shift or permute rule also moves, a sensitive
    number whose type states no scale or one above the most or above its precision, and a
    ``sensitiveSums``, ``basePercent`` or secret source of an invalid shape. Both call the same
    function, so the two cannot differ. A message names exposes and columns, never a value.
    """
    found: List[Tuple[str, str]] = []
    for expose in iter_exposes(dict(contract)):
        expose_id = expose.get("exposeId")
        if not isinstance(expose_id, str):
            continue
        try:
            _read_opt_in(contract, expose, None)
        except (PerturbationRefused, holding.HoldingRefused) as exc:
            found.append((expose_id, str(exc)))
        except _UNREADABLE:
            found.append(
                (expose_id, f"exposes[{expose_id}].policy.privacy cannot be read as an opt in")
            )
    return found


def _treatment_of(
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    rule: disclosure.DisclosureRule,
) -> Optional[Tuple[Any, ...]]:
    """How an expose the run does not profile treats its sums: ``None`` when it does not opt in.

    An expose that opts in in a way the contract cannot hold is never the treatment of another.
    """
    try:
        found = _read_opt_in(contract, expose, rule)
    except (PerturbationRefused, holding.HoldingRefused, *_UNREADABLE):
        # a declaration that cannot be read as one is not the treatment of any other
        return (object(),)
    return None if found is None else found[0]


def _treatment(
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    wanted: "set[str]",
    parsed: Mapping[str, Tuple[Tuple[Any, ...], FrozenSet[str], Tuple[Any, Any]]],
    rule: disclosure.DisclosureRule,
) -> Optional[Tuple[Any, ...]]:
    """How an expose treats its sums: ``None`` for one that does not opt in."""
    expose_id = str(expose["exposeId"])
    if expose_id in parsed:
        return parsed[expose_id][0]
    return None if expose_id in wanted else _treatment_of(contract, expose, rule)


def _source_groups(
    contract: Mapping[str, Any],
    identities: Any,
) -> List[List[Mapping[str, Any]]]:
    """The exposes of the contract, those that share any identity together (union-find)."""
    exposes = [
        each for each in iter_exposes(dict(contract)) if isinstance(each.get("exposeId"), str)
    ]
    parent = list(range(len(exposes)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    seen: Dict[Hashable, int] = {}
    for index, each in enumerate(exposes):
        for identity in identities(each):
            if identity in seen:
                parent[find(index)] = find(seen[identity])
            else:
                seen[identity] = index
    groups: Dict[int, List[Mapping[str, Any]]] = {}
    for index, each in enumerate(exposes):
        groups.setdefault(find(index), []).append(each)
    return list(groups.values())


def _seen_by(found: Optional[Tuple[Any, ...]], column: str) -> Hashable:
    """What an expose's treatment says of one column: what two exposes of it must share.

    The grouping, the contributor key, the place of the secret, the base share, the column's own
    scale and the sensitive columns that are not numbers. An expose that does not opt in says
    only that, and one whose declaration cannot be read says nothing another could share.
    """
    if found is None:
        return ("plain",)
    if len(found) <= 5:
        return found
    scales = dict(found[4])
    return (*found[:4], scales.get(column), found[5])


def _hold_alike(
    contract: Mapping[str, Any],
    group: Sequence[Mapping[str, Any]],
    treat: Any,
) -> None:
    """Refuse a group of exposes over one source if a perturbed column is treated otherwise.

    Each column is held on its own. For each sensitive number column an opted-in expose
    perturbs, every expose of the group that declares the column must be treated as that expose
    treats it: one that declares the column and opts out, or opts in otherwise, writes a sum of
    it beside a perturbed one. An expose that does not declare the column writes no sum of it,
    and two opted-in exposes with no column in common are not held to each other. The refusal
    names the exposes and the column, no value and no place.
    """
    treated = [(each, treat(each), {name for name, _ in _declared_columns(each)}) for each in group]
    columns = sorted(
        {
            name
            for _, found, _ in treated
            if found is not None and len(found) > 5
            for name, _ in found[4]
        }
    )
    for column in columns:
        members = [(each, found) for each, found, declared in treated if column in declared]
        (first, want), *rest = members
        for other, found in rest:
            if _seen_by(found, column) != _seen_by(want, column):
                raise PerturbationRefused(
                    "profile_perturbation_invalid",
                    f"exposes[{first['exposeId']}] and exposes[{other['exposeId']}] read one "
                    f"source and are not treated alike for {column}: each must opt in with the "
                    "same perturbation.groupBy, contributorKey, place of the secret, "
                    "basePercent, and the same sensitive columns with the same scales",
                )


def check_contract(
    contract: Mapping[str, Any],
    rule: disclosure.DisclosureRule = disclosure.ACRO_DEFAULT,
) -> None:
    """Refuse a contract whose exposes over one binding are not treated alike.

    A property of the contract, read from the bindings it names and nothing else: whichever run
    or extract a figure comes from. For each sensitive number column an opted-in expose
    perturbs, every other expose over the same binding that declares it must opt in with the
    same treatment of it, or it would write the sum exactly beside a perturbed one. Nothing is
    read.
    """
    if not _any_opt_in(contract):
        return
    for group in _source_groups(contract, lambda each: _binding_identities(each, None)):
        _hold_alike(contract, group, lambda each: _treatment_of(contract, each, rule))


def _agree(
    contract: Mapping[str, Any],
    wanted: "set[str]",
    parsed: Mapping[str, Tuple[Tuple[Any, ...], FrozenSet[str], Tuple[Any, Any]]],
    sources: Optional[Mapping[str, Tuple[str, Optional[str]]]],
    cwd: Optional[Path],
    rule: disclosure.DisclosureRule,
) -> None:
    """Refuse an expose of a source that an opted-in expose reads, if it is treated otherwise.

    Two releases of the same records under different groupings, contributors, secrets or base
    shares draw their noise independently, and an expose that opts out or leaves a column
    unperturbed writes its exact sum: the figures of the one set against the figures of the
    other give back what the noise hides. Every expose of the contract is held to it, those the
    run does not profile too. An expose has every identity that applies: its binding, and the
    source the run reads for it; exposes that share any identity are one source. A group the run
    profiles is checked when any expose of it opts in, whether or not that one is profiled.
    """
    if not _any_opt_in(contract):
        return

    def identities(each: Mapping[str, Any]) -> List[Hashable]:
        found = _binding_identities(each, cwd)
        named = None if sources is None else sources.get(str(each["exposeId"]))
        if named is not None:
            found.append(_identity(named[0], named[1], cwd))
        return found

    for group in _source_groups(contract, identities):
        if not any(each["exposeId"] in wanted for each in group):
            continue
        _hold_alike(contract, group, lambda each: _treatment(contract, each, wanted, parsed, rule))


#: The contributor whose key has a null part; every record of it is one unit.
_NULL_KEY = "\x00null"
_ALL_SUMS = "so every sum of the column is withheld"
_LEFT_OUT_UNREAD = f"rows no group holds cannot be read, {_ALL_SUMS}"
_NOT_FORMED = f"the cells of the grouping do not add up to the column's total, {_ALL_SUMS}"
_NO_OWNERS = f"the records do not name their contributors and groups, {_ALL_SUMS}"
_CANNOT_STATE = (
    f"a group of the grouping is withheld for a reason other than dominance, {_ALL_SUMS}"
)
_OTHER_GROUPING = f"another grouped mean of the column publishes a cell, {_ALL_SUMS}"
_PERIODS = f"the monthly periods publish a sum of the column, {_ALL_SUMS}"
_HELD_LEVEL = f"a group of the grouping is held back by the level histogram or a query, {_ALL_SUMS}"
_NOT_LIFTED = f"the sum is withheld for a reason other than dominance, {_ALL_SUMS}"
_NO_SCALE = f"the column's type states no scale, {_ALL_SUMS}"
_UNENCODABLE = f"a contributor's value cannot be encoded, {_ALL_SUMS}"
_NOT_SCALAR = f"a group of the grouping is not a single value, {_ALL_SUMS}"


class DeclaredMean(NamedTuple):
    """A declared mean as measured and written, with what holds its groups back."""

    statistic: Any
    measured: Any
    entry: Dict[str, Any]
    #: The published level histogram of the ``groupBy`` column (the levels it holds back are not
    #: published), or ``None`` when there is none or a query groups by the column.
    shown: Any
    #: Whether a consumer query groups by the statistic's column.
    queried: bool


def note_mean(
    means: Optional[List[DeclaredMean]],
    statistic: Any,
    measured: Any,
    entry: Dict[str, Any],
    shown: Any,
    queried: FrozenSet[str],
) -> None:
    """Add a declared mean to *means*, if a table keeps them, as measured and as written."""
    if means is not None and statistic.kind == "mean":
        means.append(DeclaredMean(statistic, measured, entry, shown, statistic.group_by in queried))


@dataclass
class Pending:
    """What one table keeps for :func:`apply` while the rest of the profile is measured."""

    opt: ExposeOptIn
    expose_id: str
    read: Any
    means: Sequence[DeclaredMean]


def pending(
    opt: Optional[ExposeOptIn], expose_id: str, read: Any, means: Sequence[DeclaredMean]
) -> Optional[Pending]:
    """What a table that opts in keeps for :func:`apply`; ``None`` for one that does not."""
    return None if opt is None else Pending(opt, expose_id, read, tuple(means))


@dataclass(frozen=True)
class Outcome:
    """What a table's release did: the pointers it perturbed, and how far each lies."""

    perturbed: Tuple[Tuple[str, Fraction], ...] = ()


def _text(part: Any) -> str:
    """The canonical text of one key value: the same value gives the same text from any source.

    A number is spelled as the profiler spells a number (no exponent, no trailing zeros), so 1,
    1.0 and Decimal("1.00") are one value.
    """
    if isinstance(part, bool):
        return "true" if part else "false"
    if isinstance(part, (int, float, Decimal, Fraction)):
        try:
            exact = Fraction(str(part)) if isinstance(part, (float, Decimal)) else Fraction(part)
            return references.decimal_text(exact)
        except (ValueError, ZeroDivisionError, OverflowError):
            return str(part)
    if isinstance(part, (dt.datetime, dt.date)):
        return part.isoformat()
    if isinstance(part, (bytes, bytearray)):
        return bytes(part).hex()
    return str(part)


def _parts(key: holding.Key) -> Tuple[str, ...]:
    return (_NULL_KEY,) if key is None else tuple(_text(each) for each in key)


class _Cells:
    """The cells of the named grouping: each a mapping of contributor to its non-zero total."""

    def __init__(self) -> None:
        self.names: List[holding.Key] = []
        self.totals: List[Dict[holding.Key, holding.Exact]] = []

    def add(
        self, name: holding.Key, owners: Sequence[holding.Key], values: Sequence[Fraction]
    ) -> None:
        found = holding.totals_by_contributor(owners, values)
        self.names.append(name)
        self.totals.append({key: total for key, total in found.items() if total != 0})

    def release(
        self, opt: ExposeOptIn, rule: disclosure.DisclosureRule, scale: int
    ) -> _cells.GroupingRelease:
        keyed = []
        for name, totals in zip(self.names, self.totals, strict=True):
            units = [_cells.unit_key(opt.key, _parts(key)) for key in totals]
            identity = json.dumps(_parts(name), separators=(",", ":"))
            keyed.append((_cells.cell_key(units), list(totals.values()), units, identity))
        merged = holding.merge_totals(self.totals)
        whole = [total for total in merged.values() if total != 0]
        return _cells.release_grouping(keyed, opt.table, rule, opt.base, scale, total_units=whole)


def _retally(tally: "Counter[str]", old: str) -> None:
    """A figure that was withheld under *old* is published now."""
    if old == disclosure.FREE:
        return
    tally[old] -= 1
    if tally[old] <= 0:
        del tally[old]
    tally[disclosure.FREE] += 1


def _is_grouped(statistic: Any) -> bool:
    return bool(statistic.group_by is not None or statistic.grouping is not None)


def _names_grouping(each: DeclaredMean, group_by: Tuple[str, ...]) -> bool:
    """Whether a declared mean is by the one column that the contract's grouping names."""
    return (
        len(group_by) == 1
        and each.entry.get("groupBy") == group_by[0]
        and "groupByBins" not in each.entry
        and "groupByLink" not in each.entry
    )


def _publishes_a_cell(entry: Mapping[str, Any]) -> bool:
    return any(each.get("status") == disclosure.FREE for each in entry.get("groups", ()))


def _period_sums(doc: Mapping[str, Any], name: str) -> bool:
    """Whether the table's monthly periods publish a sum of the column."""
    return any(
        statistic.get("of") == name and _publishes_a_cell(statistic)
        for period in doc.get("periods", ())
        for statistic in period.get("statistics", ())
    )


def _ungrouped(doc: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [
        entry
        for entry in doc.get("statistics", [])
        if entry.get("definition") == "mean/1" and not any(key in entry for key in _GROUPED_KEYS)
    ]


def apply(
    pending: Pending,
    table_doc: Dict[str, Any],
    backend: Any,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
) -> Outcome:
    """Release each sensitive column's sum of this table with cell perturbation, in place.

    *pending* holds the table's records and their contributors and every declared mean as
    ``(statistic, measured, written entry)``; *table_doc* is the table as the checks wrote it,
    its periods included. A column that cannot be released so is not perturbed: every sum of it is
    withheld (the rest as the checks wrote it), and it is named in the owners' notes. The counts
    of withheld statistics in *tally* follow what is written.
    """
    opt, owners = pending.opt, pending.read.owners
    columns_doc: Dict[str, Dict[str, Any]] = table_doc["columns"]
    perturbed: List[Tuple[str, Fraction]] = []
    for name in sorted(opt.unscaled):
        doc = columns_doc.get(name)
        if doc is not None and doc.get("domain") == "number" and owners is not None:
            _fall_back(owners, doc, table_doc, name, _NO_SCALE, tally)
    for name in sorted(opt.scales):
        done = _column(opt, pending, table_doc, backend, rule, tally, fractional_bits, name)
        perturbed.extend(done)
    return Outcome(tuple(perturbed))


def _column(
    opt: ExposeOptIn,
    pending: Pending,
    table_doc: Dict[str, Any],
    backend: Any,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
    name: str,
) -> List[Tuple[str, Fraction]]:
    read, expose_id = pending.read, pending.expose_id
    doc = table_doc["columns"].get(name)
    owners = read.owners

    def fall(reason: str) -> List[Tuple[str, Fraction]]:
        return _fall_back(owners, doc, table_doc, name, reason, tally)

    raw = read.values.get(name)
    if doc is None or doc.get("domain") != "number" or owners is None or raw is None:
        return []
    groups = owners.groups
    if groups is None or len(owners.keys) != len(raw) or len(groups) != len(raw):
        return fall(_NO_OWNERS)
    mine = [each for each in pending.means if each.statistic.column == name]
    named = [each for each in mine if _names_grouping(each, opt.group_by)]
    positions = [at for at, value in enumerate(raw) if value is not None]
    exact = [backend.read_value("number", raw[at], column=name, row_index=at) for at in positions]
    cells = _Cells()
    members: Dict[holding.Key, Tuple[List[holding.Key], List[Fraction]]] = {}
    for at, value in zip(positions, exact, strict=True):
        try:
            held_owners, held_values = members.setdefault(groups[at], ([], []))
        except TypeError:  # a group made of a list or a document cannot name a cell
            return fall(_NOT_SCALAR)
        held_owners.append(owners.keys[at])
        held_values.append(value)
    for group, (held_owners, held_values) in members.items():
        cells.add(group, held_owners, held_values)
    measured_total = sum(exact, Fraction(0))
    formed = sum((sum(t.values(), Fraction(0)) for t in cells.totals), Fraction(0))
    if formed != measured_total:
        return fall(_NOT_FORMED)
    matched = _match(named, cells)
    if matched is None:
        return fall(_NOT_FORMED)
    try:
        release = cells.release(opt, rule, opt.scales[name])
    except UnicodeEncodeError:  # a lone surrogate, say, from a document read as text
        return fall(_UNENCODABLE)
    if release.withheld or release.total is None or release.total_audit is None:
        return fall(release.reason)
    refusal = _gates(doc, table_doc, name, mine, named)
    if refusal is not None:
        return fall(refusal)
    failed = _cells.audit(release.cells, release.total_audit, rule, (), opt.table.span)
    if failed is not None:
        return fall(failed)
    by_name = dict(zip(cells.names, release.values, strict=True))
    return _write(
        expose_id, name, table_doc["columns"][name], matched, by_name, release, measured_total,
        len(exact), backend, rule, tally, fractional_bits,
    )  # fmt: skip


def _gates(
    doc: Mapping[str, Any],
    table_doc: Mapping[str, Any],
    name: str,
    mine: Sequence[DeclaredMean],
    named: Sequence[DeclaredMean],
) -> Optional[str]:
    """The reason the column must fall back, from what is written, or ``None``."""
    chosen = {id(each) for each in named}
    for each in mine:
        if id(each) in chosen or not _is_grouped(each.statistic):
            continue
        if _publishes_a_cell(each.entry):
            return _OTHER_GROUPING
    if _period_sums(table_doc, name):
        return _PERIODS
    written = doc.get("metrics", {}).get("sum")
    if written is not None and written.get("status") not in _LIFTED:
        return _NOT_LIFTED
    for entry in _ungrouped(doc):
        if any(each.get("status") not in _LIFTED for each in entry["groups"][:1]):
            return _NOT_LIFTED
    for each in named:
        if each.measured.left_out_unread:
            return _LEFT_OUT_UNREAD
        statuses = [group.get("status") for group in each.entry["groups"]]
        if each.queried and any(status != disclosure.FREE for status in statuses):
            return _HELD_LEVEL
        if each.shown is not None and any(
            group.key not in each.shown.published for group in each.measured.groups
        ):
            return _HELD_LEVEL
    if any(
        group.get("status") not in {*_LIFTED, disclosure.SECONDARY}
        for each in named
        for group in each.entry["groups"]
    ):
        return _CANNOT_STATE
    return None


def _cell_names(cells: _Cells) -> Dict[str, holding.Key]:
    """The cell of each group by the text its key is spelled in (one column, a value)."""
    found: Dict[str, holding.Key] = {}
    for name in cells.names:
        if name is not None and len(name) == 1:
            found.setdefault(_text(name[0]), name)
            found.setdefault(str(name[0]), name)
    return found


def _match(
    named: Sequence[DeclaredMean], cells: _Cells
) -> Optional[List[Tuple[DeclaredMean, List[holding.Key]]]]:
    """Each declared mean by the named column with the cell of each of its groups, or ``None``.

    ``None`` when a group has no cell, or its records are not the cell's.
    """
    names = _cell_names(cells)
    sums = {
        name: sum(total.values(), Fraction(0))
        for name, total in zip(cells.names, cells.totals, strict=True)
    }
    found: List[Tuple[DeclaredMean, List[holding.Key]]] = []
    for each in named:
        keys: List[holding.Key] = []
        for group in each.measured.groups:
            cell = names.get(group.key)
            if cell is None:
                return None
            if sums[cell] != sum((Fraction(value) for value in group.values), Fraction(0)):
                return None
            keys.append(cell)
        found.append((each, keys))
    return found


def _decline(owners: Any, name: str, reason: str) -> List[Tuple[str, Fraction]]:
    owners.decline(f"{name} cell perturbation", reason)
    return []


#: The members of a withheld metric: a published one holds its value besides.
_WITHHELD_METRIC = frozenset({"definition", "status", "sampleSize", "disclosure"})


def _withheld_group(group: Dict[str, Any], tally: "Counter[str]") -> Dict[str, Any]:
    """A published group as withheld whole (the group alone, no count), its tally moved."""
    if group.get("status") != disclosure.FREE:
        return group
    tally[disclosure.FREE] -= 1
    tally[disclosure.SECONDARY] += 1
    return {"group": group.get("group", ""), "status": disclosure.SECONDARY}


def _withhold_sums(
    doc: Dict[str, Any], table_doc: Dict[str, Any], name: str, tally: "Counter[str]"
) -> None:
    """Withhold every figure of the column that states a sum of it, as a secondary suppression.

    These are the ``sum`` metric, every mean of the column (the ungrouped one and every grouped
    one, by columns, bins or a link) and the monthly period means of it. A figure the checks
    already withheld keeps the status they gave it. Counts and every other statistic of the
    column stay as the checks wrote them.
    """
    written = doc.get("metrics", {}).get("sum")
    if written is not None and written.get("status") == disclosure.FREE:
        for member in [each for each in written if each not in _WITHHELD_METRIC]:
            del written[member]
        written["status"] = disclosure.SECONDARY
        tally[disclosure.FREE] -= 1
        tally[disclosure.SECONDARY] += 1
    for entry in doc.get("statistics", ()):
        if entry.get("definition") == "mean/1":
            entry["groups"] = [_withheld_group(each, tally) for each in entry["groups"]]
    for period in table_doc.get("periods", ()):
        for statistic in period.get("statistics", ()):
            if statistic.get("of") == name:
                statistic["groups"] = [_withheld_group(each, tally) for each in statistic["groups"]]


def _fall_back(
    owners: Any,
    doc: Optional[Dict[str, Any]],
    table_doc: Dict[str, Any],
    name: str,
    reason: str,
    tally: "Counter[str]",
) -> List[Tuple[str, Fraction]]:
    """A column that is not perturbed: every sum of it is withheld, and the reason is named.

    The figures the checks wrote for it would differ from a released run's by what the noise
    adds: a run that fell back and a run that released would then give the column's exact total
    beside a perturbed one, and the difference of the two is the very thing the noise hides. So a
    fallback states no sum of the column, whatever made it fall back.
    """
    if doc is not None:
        _withhold_sums(doc, table_doc, name, tally)
    return _decline(owners, name, reason)


def _write(
    expose_id: str,
    name: str,
    doc: Dict[str, Any],
    matched: Sequence[Tuple[DeclaredMean, List[holding.Key]]],
    by_name: Mapping[holding.Key, Any],
    release: _cells.GroupingRelease,
    measured_total: Fraction,
    present: int,
    backend: Any,
    rule: disclosure.DisclosureRule,
    tally: "Counter[str]",
    fractional_bits: int,
) -> List[Tuple[str, Fraction]]:
    """Write the released figures of one column over what the checks wrote, and name them."""
    assert release.total is not None
    released_total = Fraction(release.total)
    grid = backend.encoder(fractional_bits)
    mean = next(each for each in backend.statistics() if each.identifier == "mean/1")

    def on_grid(figure: Fraction) -> str:
        spelled: str = mean.measure("", [grid(figure)])["Sx"]
        return spelled

    found: List[Tuple[str, Fraction]] = []
    base = ("tables", expose_id, "columns", name)
    metric = next((each for each in backend.metrics() if each.name == "sum"), None)
    written = doc.get("metrics", {}).get("sum")
    if metric is not None and written is not None:
        _retally(tally, written["status"])
        written["status"] = disclosure.FREE
        written.update(metric.spell(released_total))
        found.append(
            (
                format_pointer((*base, "metrics", "sum")),
                review_file.relative_distance(released_total, measured_total),
            )
        )
    statistics = doc.get("statistics", [])
    for position, entry in enumerate(statistics):
        if entry.get("definition") != "mean/1" or any(key in entry for key in _GROUPED_KEYS):
            continue
        for each in entry["groups"]:
            _retally(tally, each["status"])
        entry["groups"] = [
            {
                "group": each.get("group", ""),
                "k": disclosure.round_count(present, rule),
                "Sx": on_grid(released_total),
                "status": disclosure.FREE,
            }
            for each in entry["groups"][:1]
        ]
        found.append(
            (
                format_pointer((*base, "statistics", position)),
                review_file.relative_distance(released_total, measured_total),
            )
        )
    for declared, keys in matched:
        entry = declared.entry
        farthest = Fraction(0)
        for at, (group, cell) in enumerate(zip(declared.measured.groups, keys, strict=True)):
            value = Fraction(by_name[cell])
            _retally(tally, entry["groups"][at]["status"])
            published = dict(group.document)
            published["k"] = disclosure.round_count(group.k, rule)
            published["Sx"] = on_grid(value)
            entry["groups"][at] = {**published, "status": disclosure.FREE}
            measured_here = sum((Fraction(each) for each in group.values), Fraction(0))
            farthest = max(farthest, review_file.relative_distance(value, measured_here))
        position = next(at for at, each in enumerate(statistics) if each is entry)
        found.append((format_pointer((*base, "statistics", position)), farthest))
    return found
