# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``lifecycle.expire`` on a Snowflake table: Snowflake deletes the rows older than ``retention``.

A storage lifecycle policy holds a boolean body on one argument; attached to a table on one of
its columns, Snowflake runs it and deletes every row it matches. The module writes the policy
(``snowflake_storage_lifecycle_policy``) and its attachment
(``snowflake_table_storage_lifecycle_policy_attachment``) for a plain table whose expose says
``lifecycle.expire: true``. The policy's first run comes within minutes of the attachment (44 s
and 232 s, measured), then about once a day, on serverless compute that Snowflake bills as
``STORAGE_LIFECYCLE_POLICY_EXECUTION``.

**The age column** is ``binding.location.partitionBy``, one DATE or TIMESTAMP column of the
expose's schema, as on a BigQuery table (``gcp_governance._partition_column``). The policy's
argument has the column's own type: Snowflake refuses another, a DATE policy on a TIMESTAMP_NTZ
column included (003554, measured).

**The period** is ``lifecycle.retention`` in whole days, counted as the S3 rule and BigQuery count
it (``build_runners._retention.parse_iso_duration``): years as 365 days, months as 30, and a part
of a day rounded up, so one field means one thing on every platform (a year can be a day short of
a leap year). On a DATE column the body is ``AGE < DATEADD(day, -N, CURRENT_DATE())``: the rows
dated up to N days back stay. On a TIMESTAMP column it is ``AGE < DATEADD(day, -N,
CURRENT_TIMESTAMP())``: the rows of the last N x 24 hours stay. A row whose age is NULL matches
nothing and is never deleted. The run compares a TIMESTAMP_NTZ column in the account's time zone
(measured), so a DATE boundary can be a day from the one a client in another zone expects. 1 to
999999999 days: the most the shared parser counts (Snowflake's DATEADD takes up to 2147483647,
measured), and a period under a day would delete every row older than now.

**What is deleted** stays readable with ``AT`` and ``BEFORE`` for the table's Time Travel
retention, and can be copied back from there; after that it is gone (measured on a table keeping
1 day). A rebuild cuts that short: ``AT`` and ``BEFORE`` reach back only to the table's last
rebuild (``snowflake_retention``).

**The first attachment** deletes rows minutes after the apply, so ``fluid apply`` refuses it
without ``--allow-data-loss``, as it refuses any change that deletes more (fewer days, another
column); :func:`data_changes` reads the saved plan. An attachment over a column the table is known
not to have deletes nothing, as Snowflake refuses it, and is not gated. Fewer deletions (more days,
or removing ``expire``) are not gated: removing the policy and its attachment deletes no row
(:func:`expiry_definitions`).

**A dbt build** that recreates the table with CREATE OR REPLACE creates it with no policy
(measured), and the module's apply after the build attaches it again: until then nothing is
deleted. That needs no flag when the plan proves the rebuild: the refresh found the attachment gone
and the table's ``created_on`` later than the state held (:func:`_put_back`). A policy someone
detached by hand is a first attachment again, as rows may have been kept on purpose since; when
the table is also made again before the next apply, the plan cannot tell the two apart, and the
policy comes back without the flag.

Refused at ``fluid validate`` and by the emitter (:func:`refusals`): ``expire`` without a
``retention``, a period under a day or over 999999999 days, no age column, an age column that is
not one DATE or TIMESTAMP column of the schema, a view (it holds no rows) and an Iceberg table
(Snowflake runs no storage lifecycle policy on one). Snowflake also refuses a temporary table
(510803), which the module never writes. One table takes one policy (003549): two exposes of one
table must expire it alike.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

#: The provider's resource types.
POLICY_TYPE = "snowflake_storage_lifecycle_policy"
ATTACHMENT_TYPE = "snowflake_table_storage_lifecycle_policy_attachment"
#: The prefix of a policy's name, beside ``FLUID_MASK_`` and ``FLUID_RF_``.
PREFIX = "FLUID_EXPIRY_"
#: The policy's one argument: the age column's value.
ARGUMENT = "AGE"
#: What the policy's and the attachment's resource names add to the table's key.
ADDRESS_MARK = "_expiry"
#: The longest period the module counts: the most days a ``timedelta`` holds, the bound of the
#: shared parser (``parse_iso_duration`` raises ``DurationOutOfRange`` beyond it). Snowflake's
#: DATEADD takes more (2147483647 days, measured), so every period up to this one applies.
MAX_DAYS = 999_999_999
#: The age column's type, as the module types the column (``snowflake._sf_type``, without a
#: precision), and the moment its body counts back from.
_NOW = {
    "DATE": "CURRENT_DATE()",
    "TIMESTAMP_NTZ": "CURRENT_TIMESTAMP()",
    "TIMESTAMP_LTZ": "CURRENT_TIMESTAMP()",
    "TIMESTAMP_TZ": "CURRENT_TIMESTAMP()",
}
_DAY_SECONDS = 86400
#: ``binding.format`` values of an Iceberg table, as the emitter compares them (lower case).
_ICEBERG_FORMATS = ("iceberg", "iceberg_table")


@dataclass(frozen=True)
class Expiry:
    """What the module writes for one table: the policy on its age column."""

    label: str
    database: str
    schema: str
    table: str
    #: The column as the table names it (``snowflake_bindings.snowflake_column_name``).
    column: str
    #: DATE, TIMESTAMP_NTZ, TIMESTAMP_LTZ or TIMESTAMP_TZ.
    column_type: str
    days: int
    #: ``lifecycle.retention`` as the contract writes it.
    period: str

    @property
    def body(self) -> str:
        return f"{ARGUMENT} < DATEADD(day, -{self.days}, {_NOW[self.column_type]})"

    @property
    def policy_name(self) -> str:
        """``FLUID_EXPIRY_<TABLE>_<COLUMN>_<hash8>``, the hash of the table, the column and its
        type: another column or type is a new policy, created before the old one is dropped (an
        attached policy cannot be replaced or dropped, 003531), as the masking and row filter
        policies are named (``snowflake_governance._policy_name``). The days are in the body,
        which Snowflake changes in place (``ALTER STORAGE LIFECYCLE POLICY ... SET BODY``)."""
        from .snowflake_governance import _policy_name

        return _policy_name(
            PREFIX, self.table, self.column, f"{self.table}.{self.column}.{self.column_type}"
        )

    @property
    def kept(self) -> str:
        """What the policy keeps, in words."""
        if self.column_type == "DATE":
            return f"the rows whose {self.column} is within {self.days} days of today"
        kept = f"the rows whose {self.column} is within the last {self.days} x 24 hours"
        if self.column_type == "TIMESTAMP_NTZ":
            # Snowflake's run reads a time with no zone in the account's (measured).
            return kept + " (a time with no zone, read in the account's time zone)"
        return kept


def expires(exposure: Any) -> bool:
    """Whether ``exposure`` says ``lifecycle.expire: true``."""
    lifecycle = exposure.get("lifecycle") if isinstance(exposure, Mapping) else None
    return isinstance(lifecycle, Mapping) and lifecycle.get("expire") is True


def _is_iceberg(fmt: Any) -> bool:
    return isinstance(fmt, str) and fmt.lower() in _ICEBERG_FORMATS


def _days(period: Any) -> Optional[int]:
    """``period`` in whole days, rounded up; more than :data:`MAX_DAYS` for a period longer
    than the parser counts, and ``None`` when it is no ISO 8601 duration."""
    # Function-local, as aws_storage does: the build runner package stays off the IaC path.
    from fluid_build.build_runners._retention import DurationOutOfRange, parse_iso_duration

    try:
        span = parse_iso_duration(str(period))
    except DurationOutOfRange:
        return MAX_DAYS + 1
    except ValueError:
        return None
    return math.ceil(span.total_seconds() / _DAY_SECONDS)


def _declared_columns(exposure: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    from .. import column_types

    return {
        c["name"]: c
        for c in column_types.schema_of(exposure)
        if isinstance(c, Mapping) and isinstance(c.get("name"), str)
    }


def _column_type(column: Mapping[str, Any]) -> str:
    """The column's type as the module types it, without a precision (``TIMESTAMP_NTZ(3)`` is
    ``TIMESTAMP_NTZ``)."""
    from .snowflake import _sf_type

    return _sf_type(column.get("type")).split("(", 1)[0].strip().upper()


def _spelled(declared: Mapping[str, Any], name: str) -> str:
    for declared_name in declared:
        if declared_name.casefold() == name.casefold():
            return f" (the schema spells it {declared_name!r})"
    return ""


def _kind_refusal(where: str, fmt: Any) -> Optional[Tuple[str, str]]:
    """The refusal of an expose the module writes no plain table for: a view or an Iceberg
    table."""
    if fmt == "snowflake_view":
        return (
            f"{where} is true on a view. A view holds no rows of its own, so a storage "
            "lifecycle policy would delete nothing.",
            "Remove expire, or set it on the table the view reads.",
        )
    if _is_iceberg(fmt):
        return (
            f"{where} is true on an Iceberg table. Snowflake runs a storage lifecycle "
            "policy on a plain table only, so nothing would be deleted.",
            "Remove expire, or bind the expose to a plain Snowflake table.",
        )
    return None


def _period(label: str, where: str, period: Any) -> Tuple[Optional[int], Optional[Tuple[str, str]]]:
    """``lifecycle.retention`` in days, or the refusal that says why it cannot be used."""
    if period is None or period == "":
        return None, (
            f"{where} is true and {label}.lifecycle.retention is not set, so there is no "
            "age to delete rows at.",
            "Set lifecycle.retention, for example P30D, or remove expire.",
        )
    days = _days(period)
    if days is None:
        return None, (
            f"{label}.lifecycle.retention is not an ISO 8601 duration.",
            "Write the period as an ISO 8601 duration, for example P30D, P12W or P7Y.",
        )
    if days < 1:
        return None, (
            f"{label}.lifecycle.retention is {period!r}, under a day: the policy would "
            "delete every row older than now.",
            "Set a period of at least P1D, or remove expire.",
        )
    if days > MAX_DAYS:
        return None, (
            f"{label}.lifecycle.retention is {period!r}, longer than the {MAX_DAYS} "
            "days the module counts a storage lifecycle policy's period in.",
            f"Set a period of at most {MAX_DAYS} days, or remove expire.",
        )
    return days, None


_AGE_FIX = (
    "Name one DATE or TIMESTAMP column of the schema, for example partitionBy: [RETURNED_ON]."
)


def _age_column(
    label: str, where: str, exposure: Mapping[str, Any], named: Any
) -> Tuple[Optional[Mapping[str, Any]], Optional[Tuple[str, str]]]:
    """The declared column ``binding.location.partitionBy`` names, or the refusal that says why
    it cannot be the age of a row."""
    field = f"{label}.binding.location.partitionBy"
    if not named:
        return None, (
            f"{where} is true and {field} names no column, so the policy has no age to read.",
            _AGE_FIX,
        )
    if not (isinstance(named, (list, tuple)) and len(named) == 1 and isinstance(named[0], str)):
        return None, (
            f"{field} is {named!r}; a storage lifecycle policy reads the age of a row from one "
            "column, named in a list of one.",
            _AGE_FIX,
        )
    declared = _declared_columns(exposure)
    column = declared.get(named[0])
    if column is None:
        return None, (
            f"{field} names {named[0]!r}, which is not a column of the expose's "
            f"schema{_spelled(declared, named[0])}.",
            _AGE_FIX,
        )
    if _column_type(column) not in _NOW:
        return None, (
            f"{field} names {named[0]!r}, a {_column_type(column)} column. A storage lifecycle "
            "policy reads the age of a row from a DATE or TIMESTAMP column.",
            _AGE_FIX,
        )
    return column, None


def _expiry_or_refusals(
    label: str, exposure: Mapping[str, Any], fmt: Any
) -> Tuple[Optional[Expiry], List[Tuple[str, str]]]:
    """The expose's :class:`Expiry`, or the ``(message, remediation)`` refusals that stop it."""
    from ...policy._common import mapping_at

    where = f"{label}.lifecycle.expire"
    refused = _kind_refusal(where, fmt)
    if refused is not None:
        return None, [refused]
    period = mapping_at(exposure, "lifecycle").get("retention")
    location = mapping_at(exposure, "binding", "location")
    days, bad_period = _period(label, where, period)
    column, bad_column = _age_column(label, where, exposure, location.get("partitionBy"))
    found = [problem for problem in (bad_period, bad_column) if problem is not None]
    names = _names(location)
    if found or column is None or days is None or names is None:
        # No database, schema or table: the bindings check refuses the expose.
        return None, found
    from .snowflake_bindings import snowflake_column_name

    database, schema, table = names
    return (
        Expiry(
            label=label,
            database=database,
            schema=schema,
            table=table,
            column=snowflake_column_name(str(column["name"])),
            column_type=_column_type(column),
            days=days,
            period=str(period),
        ),
        [],
    )


def _names(location: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    database, schema = location.get("database"), location.get("schema")
    table = location.get("table") or location.get("view")
    if not (database and schema and table):
        return None
    return str(database), str(schema), str(table)


def _bound_exposes(
    contract: Mapping[str, Any],
) -> Iterator[Tuple[str, Mapping[str, Any], Mapping[str, Any]]]:
    """``(label, exposure, binding)`` of each expose bound to Snowflake, labelled as
    ``snowflake_bindings`` labels them."""
    from ..provider_match import is_cloud

    exposes = contract.get("exposes")
    for index, exposure in enumerate(exposes if isinstance(exposes, list) else []):
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding")
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        expose_id = exposure.get("exposeId") or exposure.get("id")
        yield f"exposes[{index if expose_id is None else expose_id}]", exposure, binding


def _snowflake_exposes(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """``(label, exposure)`` of each expose bound to Snowflake that says ``expire: true``."""
    for label, exposure, _binding in _bound_exposes(contract):
        if expires(exposure):
            yield label, exposure


def _format(binding: Mapping[str, Any]) -> Any:
    raw = binding.get("format")
    return raw.lower() if isinstance(raw, str) and raw.lower() in _ICEBERG_FORMATS else raw


def refusals(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(message, remediation)`` for each reason a Snowflake expose's ``expire`` cannot be
    applied, and for two exposes of one table that expire it differently (a table takes one
    policy, 003549)."""
    found: List[Tuple[str, str]] = []
    seen: Dict[Tuple[str, ...], Tuple[str, Expiry]] = {}
    for label, exposure in _snowflake_exposes(contract):
        expiry, problems = _expiry_or_refusals(label, exposure, _format(exposure["binding"]))
        found.extend(problems)
        if expiry is None:
            continue
        key = tuple(p.upper() for p in (expiry.database, expiry.schema, expiry.table))
        other = seen.get(key)
        if other is None:
            seen[key] = (label, expiry)
        elif (other[1].column, other[1].column_type, other[1].days) != (
            expiry.column,
            expiry.column_type,
            expiry.days,
        ):
            found.append(
                (
                    f"{other[0]} and {label} both expire {expiry.database}.{expiry.schema}."
                    f"{expiry.table}, by different columns or periods. Snowflake attaches one "
                    "storage lifecycle policy to a table.",
                    "Expire the table the same way in both exposes.",
                )
            )
    found.extend(_kept_by_another(contract, {key: label for key, (label, _) in seen.items()}))
    return found


def _kept_by_another(
    contract: Mapping[str, Any], expiring: Mapping[Tuple[str, ...], str]
) -> List[Tuple[str, str]]:
    """A plain table one expose expires and another, of the same table, does not: the one
    policy on the table would delete the rows the second keeps."""
    found: List[Tuple[str, str]] = []
    for label, names in _keeping(contract):
        key = tuple(p.upper() for p in names)
        if key not in expiring:
            continue
        found.append(
            (
                f"{expiring[key]} expires {'.'.join(names)} and {label}, another expose of that "
                "table, does not. Snowflake attaches one storage lifecycle policy to a table, so "
                f"it would delete the rows {label} keeps.",
                "Expire the table the same way in both exposes, or in neither.",
            )
        )
    return found


def _keeping(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Tuple[str, str, str]]]:
    """``(label, (database, schema, table))`` of each expose bound to a plain Snowflake table
    that does not say ``expire: true``."""
    for label, exposure, binding in _bound_exposes(contract):
        location = binding.get("location")
        names = _names(location) if isinstance(location, Mapping) else None
        if expires(exposure) or names is None:
            continue
        if _format(binding) in (None, "", "snowflake_table"):
            yield label, names


def expiries(contract: Mapping[str, Any]) -> List[Expiry]:
    """Each table the module expires, once: the exposes :func:`refusals` accepts. A table two
    exposes expire differently, or one expires and another keeps, has none."""
    return [alike[0] for alike in _by_table(contract)]


def _by_table(contract: Mapping[str, Any]) -> List[List[Expiry]]:
    """The expiries of each table the module expires, one for each expose that declares it."""
    by_table: Dict[Tuple[str, ...], List[Expiry]] = {}
    for label, exposure in _snowflake_exposes(contract):
        expiry, problems = _expiry_or_refusals(label, exposure, _format(exposure["binding"]))
        if expiry is None or problems:
            continue
        key = tuple(p.upper() for p in (expiry.database, expiry.schema, expiry.table))
        by_table.setdefault(key, []).append(expiry)
    kept = {tuple(p.upper() for p in names) for _, names in _keeping(contract)}
    return [
        found
        for key, found in by_table.items()
        if len({(e.column, e.column_type, e.days) for e in found}) == 1 and key not in kept
    ]


def _table_key(cid: str, expiry: Expiry) -> str:
    """The name the module gives the table's resource."""
    from ..naming import safe_ident

    return safe_ident(f"{cid}_{expiry.database}_{expiry.schema}_{expiry.table}")


def age_columns(
    contract: Mapping[str, Any], cid: str
) -> Iterator[Tuple[str, str, Expiry, List[str]]]:
    """What each expiry's attachment reads (``snowflake_new_columns``): the attachment's address,
    its table's, the expiry, and every place in the contract that names its age column."""
    for alike in _by_table(contract):
        key = _table_key(cid, alike[0])
        places = [f"{expiry.label} binding.location.partitionBy" for expiry in alike]
        yield f"{ATTACHMENT_TYPE}.{key}{ADDRESS_MARK}", f"snowflake_table.{key}", alike[0], places


def emit_expiry(resources: Dict[str, Any], contract: Mapping[str, Any], cid: str) -> None:
    """Write each expiring table's storage lifecycle policy and its attachment, beside the table
    the module writes for it (``snowflake_table.<cid>_<database>_<schema>_<table>``), in the
    table's database and schema, as the table names them."""
    from ..naming import tofu_ref
    from .snowflake_quality import _writes_relation

    tables = resources.get("snowflake_table") or {}
    for expiry in expiries(contract):
        key = _table_key(cid, expiry)
        body = tables.get(key)
        if not isinstance(body, Mapping) or not _writes_relation(resources, body, expiry):
            continue
        # The policy's address carries its name's hash: another column or type is a policy at
        # a new address, created, then the attachment moved to it, then the old one dropped.
        # At one address it would be a replacement, and without create_before_destroy OpenTofu
        # drops the old policy before it moves the attachment: both fail, since Snowflake
        # drops no attached policy (003531, measured).
        policy = f"{key}{ADDRESS_MARK}_{expiry.policy_name.rsplit('_', 1)[-1].lower()}"
        resources.setdefault(POLICY_TYPE, {})[policy] = {
            "database": body["database"],
            "schema": body["schema"],
            "name": expiry.policy_name,
            "argument": [{"name": ARGUMENT, "type": expiry.column_type}],
            "body": expiry.body,
            "lifecycle": {"create_before_destroy": True},
        }
        resources.setdefault(ATTACHMENT_TYPE, {})[f"{key}{ADDRESS_MARK}"] = {
            "table_name": tofu_ref(f"snowflake_table.{key}.fully_qualified_name"),
            "table_type": "TABLE",
            "storage_lifecycle_policy_name": tofu_ref(
                f"{POLICY_TYPE}.{policy}.fully_qualified_name"
            ),
            "on": [expiry.column],
        }


def declares_expiry(contract: Mapping[str, Any]) -> bool:
    """Whether a Snowflake expose of ``contract`` says ``expire: true``."""
    return any(True for _ in _snowflake_exposes(contract))


def notices(contract: Mapping[str, Any]) -> List[str]:
    """What each expiry deletes, when and at what cost, one line per table."""
    return [
        f"{expiry.label} expires {expiry.database}.{expiry.schema}.{expiry.table} after "
        f"{expiry.days} days ({expiry.period}): a storage lifecycle policy keeps {expiry.kept} "
        "and deletes the others, on its first run within minutes of the apply and about once a "
        "day after that, on serverless compute Snowflake bills as "
        "STORAGE_LIFECYCLE_POLICY_EXECUTION. A row whose "
        f"{expiry.column} is NULL is never deleted. For the table's Time Travel retention, AT "
        "and BEFORE still read a deleted row, back to the table's last rebuild, and it can be "
        "copied back; after that it is gone. "
        "A clone of the table does not carry the policy, so it keeps the rows the table deletes."
        for expiry in expiries(contract)
    ]


#: What Snowflake says when it refuses a policy or its attachment (measured), each its code and
#: its sentence, both matched, so that neither alone gives a hint.
_ONE_PER_TABLE = re.compile(
    r"\b003549\b.*?Object (\S+) already has a STORAGE_LIFECYCLE_POLICY", re.IGNORECASE | re.DOTALL
)
_TYPE_MISMATCH = re.compile(
    r"\b003554\b.*?Column '([^']*)' data type '([^']*)' does not match with Storage lifecycle "
    r"policy data type '([^']*)'",
    re.IGNORECASE | re.DOTALL,
)
_TEMPORARY = re.compile(
    r"\b510803\b.*?Storage lifecycle policy is not supported for temporary tables",
    re.IGNORECASE | re.DOTALL,
)
_IN_USE = re.compile(
    r"\b003531\b.*?cannot be dropped/replaced as it is associated with one or more entities",
    re.IGNORECASE | re.DOTALL,
)
_NO_PRIVILEGE = re.compile(r"\b003001\b.*?Insufficient privileges", re.IGNORECASE | re.DOTALL)


def failure_hint(diagnostic: Mapping[str, str]) -> Optional[str]:
    """The apply-failure chain entry (``snowflake_apply_hints``) for a storage lifecycle policy
    or its attachment that Snowflake refused: the way on for one diagnostic of either resource
    type, else ``None``. The resource types scope it, so 003531, which a row access policy in
    use gives too, reaches this entry only for a storage lifecycle policy."""
    from fluid_build._errors import spell

    from .snowflake_apply_hints import address_of, managed_type, text_of

    address, text = address_of(diagnostic), text_of(diagnostic)
    if managed_type(address) not in (POLICY_TYPE, ATTACHMENT_TYPE):
        return None
    shown = spell(address, indent="    ")
    found = _ONE_PER_TABLE.search(text)
    if found:
        table = spell(found.group(1), indent="    ")
        return (
            f"{table} already has a storage lifecycle policy the module did not attach (one "
            "attached outside fluid, or by another product), and Snowflake attaches one to a "
            f"table. Detach it with ALTER TABLE {table} DROP STORAGE LIFECYCLE POLICY, as a role "
            "that owns the table, then run fluid apply again; or remove lifecycle.expire."
        )
    found = _TYPE_MISMATCH.search(text)
    if found:
        column, actual, declared = (spell(g, indent="    ") for g in found.groups())
        return (
            f"The column {column} is {actual} and the storage lifecycle policy reads a "
            f"{declared}: the build made the column another type than the contract declares. "
            f"Make the build create {column} as the contract declares it and run it, or declare "
            "the type the build makes. Then run fluid apply --allow-data-loss, as the table has no "
            "policy now."
        )
    if _TEMPORARY.search(text):
        return (
            f"{shown}: Snowflake runs no storage lifecycle policy on a temporary table. Make the "
            "build create a permanent or transient table, then run fluid apply again."
        )
    if _IN_USE.search(text):
        return (
            f"{shown}: Snowflake cannot drop or replace a storage lifecycle policy while a table "
            "uses it. Detach it from that table (ALTER TABLE ... DROP STORAGE LIFECYCLE POLICY), "
            "then run fluid apply again."
        )
    if _NO_PRIVILEGE.search(text):
        return (
            f"{shown}: the role fluid apply runs as needs CREATE STORAGE LIFECYCLE POLICY on the "
            "schema to create the policy, and OWNERSHIP of the table (or the account's APPLY "
            "STORAGE LIFECYCLE POLICY) to attach it. Grant them, then run fluid apply again."
        )
    return None


#: The attachment's attributes that say what it deletes by, and on which table.
_ATTACHED = ("table_name", "table_type", "storage_lifecycle_policy_name", "on")
#: The body the module writes (:attr:`Expiry.body`), its blanks as one space.
_BODY = re.compile(
    r"AGE < DATEADD\(day, -(\d+), (CURRENT_DATE|CURRENT_TIMESTAMP)\(\)\)", re.IGNORECASE
)


def _actions(change: Mapping[str, Any]) -> List[str]:
    from ...policy._common import list_at

    return [str(action) for action in list_at(change, "change", "actions")]


def _side(change: Mapping[str, Any], side: str) -> Mapping[str, Any]:
    from ...policy._common import mapping_at

    return mapping_at(change, "change", side)


def _unknown(change: Mapping[str, Any], key: str) -> bool:
    """Whether the plan cannot show ``key`` (or a part of it) yet: a ``true`` leaf in
    ``after_unknown``. A known list prints as ``[false]`` there, which is known."""
    from ..drift import unknown_paths

    return bool(unknown_paths(_side(change, "after_unknown").get(key)))


def _named(change: Mapping[str, Any]) -> str:
    """What a line names the attachment by: its table, else its address."""
    from fluid_build._errors import spell

    for side in ("after", "before"):
        table = _side(change, side).get("table_name")
        if isinstance(table, str) and table:
            return spell(table, indent="    ")
    return spell(str(change.get("address") or "a storage lifecycle policy attachment"))


def _table_address(change: Mapping[str, Any]) -> Optional[str]:
    """The module's address of the table an attachment is for, from the attachment's own."""
    key = str(change.get("address")).partition(".")[2]
    return f"snowflake_table.{key[: -len(ADDRESS_MARK)]}" if key.endswith(ADDRESS_MARK) else None


#: A time as ``SHOW TABLES`` gives ``created_on``: always with its zone, which a name may follow.
_TIME = re.compile(
    r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.(\d{1,9}))? ?(Z|[+-]\d\d:?\d\d)(?: \S+)?"
)


def _created(side: Mapping[str, Any]) -> Optional[datetime]:
    """When the table was created, from its ``show_output``; ``None`` when that does not say."""
    shown = side.get("show_output")
    row = shown[0] if isinstance(shown, list) and len(shown) == 1 else None
    found = _TIME.fullmatch(str(row.get("created_on"))) if isinstance(row, Mapping) else None
    if found is None:
        return None
    day, time, part, zone = found.groups()
    zone = "+00:00" if zone == "Z" else f"{zone[:3]}:{zone[-2:]}"
    try:
        return datetime.fromisoformat(f"{day}T{time}.{(part or '0')[:6]:0<6}{zone}")
    except ValueError:
        return None


def _made_again(drift: Optional[Mapping[str, Any]]) -> bool:
    """Whether the refresh found the table created later than the state held: something made it
    again. The times are compared, not their texts, which change with the session's time zone.
    A table drifts for less (its rows, its size), so its drift alone proves nothing."""
    if drift is None:
        return False
    before, after = _created(_side(drift, "before")), _created(_side(drift, "after"))
    return before is not None and after is not None and before < after


def _was_there(change: Mapping[str, Any], drift: Optional[Mapping[str, Any]]) -> bool:
    """Whether the attachment the plan creates is the one the refresh found gone: a
    ``resource_drift`` delete of the same address, with the same table, policy and columns, none
    of them unknown."""
    if drift is None or _actions(drift) != ["delete"]:
        return False
    before, after = _side(drift, "before"), _side(change, "after")
    return all(not _unknown(change, key) and before.get(key) == after.get(key) for key in _ATTACHED)


def _put_back(change: Mapping[str, Any], drifted: Mapping[str, Mapping[str, Any]]) -> bool:
    """Whether the plan puts back the attachment a rebuild of the table dropped: it was there
    (:func:`_was_there`) and the table was made again since (:func:`_made_again`). Without the
    second, someone may have detached the policy to keep rows."""
    table = _table_address(change)
    return _was_there(change, drifted.get(str(change.get("address")))) and _made_again(
        drifted.get(table) if table else None
    )


def _changed_line(change: Mapping[str, Any], table: str) -> Optional[str]:
    """What an attachment the plan updates or replaces deletes that it did not, else ``None``.
    The columns come first: another column is a new policy, whose name the plan cannot show."""
    before, after = _side(change, "before"), _side(change, "after")
    if not _unknown(change, "on") and before.get("on") != after.get("on"):
        return (
            f"{table}: the storage lifecycle policy deletes by "
            f"{', '.join(map(str, after.get('on') or []))} instead of "
            f"{', '.join(map(str, before.get('on') or []))}"
        )
    if any(_unknown(change, key) for key in _ATTACHED):
        return (
            f"{table}: its storage lifecycle policy attachment changes in a way the plan cannot "
            "show, so a deletion cannot be ruled out"
        )
    old, new = (side.get("storage_lifecycle_policy_name") for side in (before, after))
    if old != new:
        return f"{table}: another storage lifecycle policy is attached ({new} instead of {old})"
    if any(before.get(key) != after.get(key) for key in _ATTACHED):
        return f"{table}: its storage lifecycle policy is attached to another table"
    return None


def _attachment_line(
    change: Mapping[str, Any], drifted: Mapping[str, Mapping[str, Any]]
) -> Optional[str]:
    """What one attachment the plan creates, updates or replaces starts deleting, else ``None``:
    a create puts back what a rebuild dropped only when the plan proves it (:func:`_put_back`)."""
    actions = _actions(change)
    if actions == ["create"]:
        if _put_back(change, drifted):
            return None
        line = (
            f"{_named(change)}: a storage lifecycle policy is attached, and it starts deleting "
            "the rows it matches on its first run, minutes after the apply"
        )
        if _was_there(change, drifted.get(str(change.get("address")))):
            line += (
                " (the table had it at the last apply: someone detached it, or the table was "
                "made again in a way the plan does not show)"
            )
        return line
    if actions == ["update"] or (len(actions) == 2 and set(actions) == {"delete", "create"}):
        return _changed_line(change, _named(change))
    return None


def _refused_by_snowflake(
    change: Mapping[str, Any], changes: Mapping[str, Mapping[str, Any]]
) -> bool:
    """Whether the table of an attachment the plan creates or updates is known to have none of
    the columns it names, in any case: Snowflake then refuses the attachment, so it deletes no
    row. Anything the plan does not show answers no. A run with such an attachment that goes on
    puts masks and row filters back on, which the data-loss gate must not hold up; any other is
    stopped before the gate (``snowflake_new_columns``)."""
    from .snowflake_new_columns import _lacks

    if _unknown(change, "on") or _unknown(change, "table_name"):
        return False
    table = changes.get(_table_address(change) or "")
    if table is None or _unknown(table, "column"):
        return False
    named = _side(change, "after").get("on")
    if not isinstance(named, list) or not named:
        return False
    return all(isinstance(c, str) and _lacks(table["change"], c) for c in named)


def _policy_line(change: Mapping[str, Any]) -> Optional[str]:
    from fluid_build._errors import spell

    actions = _actions(change)
    before, after = _side(change, "before"), _side(change, "after")
    name = spell(str(after.get("name") or before.get("name") or change.get("address")))
    if len(actions) == 2 and set(actions) == {"delete", "create"}:
        return f"the storage lifecycle policy {name} is replaced, so a deletion cannot be ruled out"
    if actions != ["update"]:
        return None
    if _unknown(change, "body"):
        return f"the storage lifecycle policy {name} gets a body the plan cannot show"
    old, new = _counted(before.get("body")), _counted(after.get("body"))
    if old is None or new is None:
        if " ".join(str(before.get("body")).split()) == " ".join(str(after.get("body")).split()):
            return None
        return (
            f"the storage lifecycle policy {name} gets a body the module does not write, so a "
            "deletion cannot be ruled out"
        )
    if new[1] != old[1]:
        return f"the storage lifecycle policy {name} counts its age another way"
    if new[0] < old[0]:
        return (
            f"the storage lifecycle policy {name} deletes after {new[0]} days instead of {old[0]}"
        )
    return None


def _counted(body: Any) -> Optional[Tuple[int, str]]:
    """``(days, CURRENT_DATE or CURRENT_TIMESTAMP)`` of a body the module writes, else ``None``."""
    found = _BODY.fullmatch(" ".join(str(body or "").split()))
    return (int(found.group(1)), found.group(2).upper()) if found else None


def data_changes(plan: Mapping[str, Any]) -> List[str]:
    """What a saved plan's storage lifecycle policies and attachments start deleting, one line
    each, for the data-loss gate (``SnowflakeIacPlugin.plan_data_changes``): an attachment the
    plan creates, unless it puts back the one a rebuild dropped (:func:`_put_back`); an
    attachment that reads another column or another policy; a policy that deletes after fewer
    days, counts its age another way, gets a body the module does not write, or is replaced.
    An attachment over a column its table is known not to have gives none
    (:func:`_refused_by_snowflake`), but see :func:`changes_refused_now`.
    More days, or removing a policy or its attachment, delete nothing and give no line."""
    return [line for line, refused in _found(plan) if not refused]


def changes_refused_now(plan: Mapping[str, Any]) -> List[str]:
    """The attachments :func:`data_changes` leaves out as Snowflake refuses them while their
    table lacks the column. They count for a plan applied later than it was made: a build may
    have added the column since, and OpenTofu's own check of a stale plan does not see that."""
    return [
        f"{line}; its table did not have the column when the plan was made and may have it by "
        "now, so run fluid apply on the contract, which plans again"
        for line, refused in _found(plan)
        if refused
    ]


def _by_address(entries: Any, *kinds: str) -> Dict[str, Mapping[str, Any]]:
    """The entries of a list in the plan that hold a change, by their address: those of the
    resource types ``kinds``, or all."""
    return {
        str(entry.get("address")): entry
        for entry in entries or []
        if isinstance(entry, Mapping)
        and isinstance(entry.get("change"), Mapping)
        and (not kinds or entry.get("type") in kinds)
    }


def _line_of(
    change: Mapping[str, Any],
    drifted: Mapping[str, Mapping[str, Any]],
    changes: Mapping[str, Mapping[str, Any]],
) -> Tuple[Optional[str], bool]:
    """What one planned change starts deleting, if anything, and whether Snowflake refuses it."""
    if change.get("type") == ATTACHMENT_TYPE:
        line = _attachment_line(change, drifted)
        return line, bool(line) and _refused_by_snowflake(change, changes)
    return (_policy_line(change) if change.get("type") == POLICY_TYPE else None), False


def _found(plan: Mapping[str, Any]) -> Iterator[Tuple[str, bool]]:
    """``(line, refused)`` for each change that deletes rows, and whether Snowflake refuses it
    as the plan shows the table (:func:`_refused_by_snowflake`)."""
    drifted = _by_address(plan.get("resource_drift"), ATTACHMENT_TYPE, "snowflake_table")
    changes = _by_address(plan.get("resource_changes"))
    for change in plan.get("resource_changes") or []:
        if isinstance(change, Mapping):
            line, refused = _line_of(change, drifted, changes)
            if line:
                yield line, refused


def expiry_definitions(removals: List[Tuple[str, str]]) -> List[str]:
    """The removals of a policy or its attachment, which delete no row: the data-loss gate does
    not count them (``SnowflakeIacPlugin.retired_definitions``)."""
    return [address for address, kind in removals if kind in (POLICY_TYPE, ATTACHMENT_TYPE)]


__all__ = [
    "ADDRESS_MARK",
    "ARGUMENT",
    "ATTACHMENT_TYPE",
    "Expiry",
    "MAX_DAYS",
    "POLICY_TYPE",
    "PREFIX",
    "age_columns",
    "changes_refused_now",
    "data_changes",
    "declares_expiry",
    "emit_expiry",
    "expires",
    "expiries",
    "expiry_definitions",
    "failure_hint",
    "notices",
    "refusals",
]
