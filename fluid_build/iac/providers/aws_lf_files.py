# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Who may read a Lake Formation table's files straight from S3, by the contract.

An ``Allow`` in the bucket policy (``aws._lf_bucket_policy``) lets its principal read the
objects past Lake Formation: past its excluded columns, its masks and its row filters. So a
reader that the contract withholds something from gets none, in whatever account it is. On a
location registered with Lake Formation it needs none: an engine reads there with credentials
that Lake Formation vends, and Lake Formation gives those for direct file access only to a
caller that reads every column and row (AWS Lake Formation developer guide, "Accessing Amazon
S3 locations").

The second half reads a saved plan: taking such a statement away loses no data, and taking a
``Deny`` away opens the bucket. The data-loss gate has to tell the two apart, which the kind of
the resource does not (:func:`removed_reader_policies`, :func:`lost_denies`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ...providers.aws.util.warehouse import normalize_location
from ..column_access import WithheldColumns, lf_grant_reads, lf_withheld
from ..principals import (
    AWS,
    HOLDS,
    MEMBER,
    aws_principal_key,
    aws_principal_relation,
    principal_map,
    resolve_principal,
)
from ..row_access import row_filters_for

_POLICY = "aws_s3_bucket_policy"
#: What a statement for a reader allows (``aws._emit_lf_bucket_policy``), in lower case.
_READER_ACTIONS = frozenset({"s3:getobject", "s3:listbucket", "s3:getbucketlocation"})


@dataclass(frozen=True)
class GovernedFiles:
    """The files of one expose's table, and whom the contract keeps a part of the table from,
    granted there or not: what a statement on them must not open."""

    expose: str
    bucket: str
    #: Where the table's files are (:func:`table_path`), ``""`` for the whole bucket.
    path: str
    #: Grantees that read a part of the table: excluded columns, a list of columns, a filter.
    in_part: Tuple[str, ...] = ()
    #: Grantees with no right to read rows, ``DESCRIBE`` alone for example.
    without_rows: Tuple[str, ...] = ()
    #: Whom ``rowFilters`` name.
    filtered: Tuple[str, ...] = ()
    #: What ``columnRestrictions`` keep, from whom.
    columns: WithheldColumns = WithheldColumns({}, {}, {})
    #: The :func:`~fluid_build.iac.principals.aws_principal_key` of each grantee of the whole table.
    whole: FrozenSet[str] = frozenset()

    @property
    def restricted(self) -> Tuple[str, ...]:
        """Everyone the contract names with less than the whole table."""
        denied = [identity for identity, _columns in self.columns.withheld.values()]
        listed = (*self.in_part, *self.without_rows, *self.filtered, *denied)
        return tuple({aws_principal_key(one): one for one in reversed(listed)}.values())[::-1]

    def kept_from(self, principal: str) -> Optional[str]:
        """The restricted identity that ``principal`` is, holds as a whole account, or belongs
        to: an account that is denied, filtered or granted a part keeps its roles out as well,
        but for one that the same table grants the whole of itself. ``None`` for a principal that
        nothing is kept from."""
        key = aws_principal_key(principal)
        for one in (*self.in_part, *self.without_rows, *self.filtered):
            if aws_principal_key(one) == key:
                return one
        if key in self.columns.withheld:
            return self.columns.withheld[key][0]
        for one in (*self.in_part, *self.filtered):
            relation = aws_principal_relation(principal, one)
            member = relation == MEMBER and (one in self.filtered or key not in self.whole)
            if relation == HOLDS or member:
                return one
        withheld = {c for _identity, columns in self.columns.withheld.values() for c in columns}
        for relation in (HOLDS, MEMBER):
            for identity in self.columns.reached_through(principal, withheld, relation):
                return identity
        return None

    def not_on_the_list(self, principal: str) -> bool:
        """Whether an allow list of a column leaves ``principal`` out."""
        key = aws_principal_key(principal)
        return any(key not in listed for listed in self.columns.allowed.values())

    def meets(self, bucket: str, path: str) -> bool:
        """Whether a table at ``bucket``/``path`` shares files with this one. No bucket is the
        ``<account>-fluid-data`` one, which another expose may name in full."""
        names = {self.bucket, bucket}
        same = len(names) == 1 or ("" in names and max(names).endswith("-fluid-data"))
        return same and _share_files(self.path, path)


def table_path(loc: Mapping[str, Any]) -> Optional[str]:
    """Where the table's files are in their bucket, as the Glue table has it
    (``normalize_location``): without ``location.path`` it is ``<database>/<table>/`` and not the
    whole bucket. ``None`` for a location that names no table: a grant on a database lets
    nobody read rows, and has no files."""
    if not loc.get("table"):
        return None
    return normalize_location(loc, account_ref="")[1]


def object_patterns(path: str) -> Tuple[str, ...]:
    """What a statement names, after the bucket, to reach the files at ``path`` and no others:
    ``loans`` is the folder and a single file of that name, and not ``loans_archive/``."""
    if not path:
        return ("/*",)
    if _fixed(path) != path:
        return (f"/{path}*",)
    if path.endswith("/"):  # one slash: Iceberg keeps a location without any
        return (f"/{folder(path)}*",)
    return (f"/{path}/*", f"/{path}")


def _share_files(one: str, other: str) -> bool:
    """Whether two places meet: the same folder, or one inside the other. A wildcard in one of
    them reaches by its text, up to the wildcard."""
    first, second = files_begin(one), files_begin(other)
    return first.startswith(second) or second.startswith(first)


def files_begin(path: str) -> str:
    """The text with which the name of every file at ``path`` begins."""
    return _fixed(path) if _fixed(path) != path else folder(path)


def folder(path: str) -> str:
    """``path`` with one slash at its end, ``""`` for the whole bucket."""
    bare = path.rstrip("/")
    return f"{bare}/" if bare else ""


def _fixed(path: str) -> str:
    return path.split("*", 1)[0].split("?", 1)[0]


def governed_files(
    place: Tuple[str, str, str],
    exposure: Mapping[str, Any],
    binding: Mapping[str, Any],
    index: int,
    exclusions: Optional[Mapping[int, Sequence[str]]],
    row_filters: Mapping[int, Any],
) -> GovernedFiles:
    """The :class:`GovernedFiles` of an expose whose policy the emitter accepts. ``place`` is its
    id, its bucket and its :func:`table_path`; ``exclusions`` and ``row_filters`` are what the emitter writes on each
    grant (``aws.lf_governance``). A grantee is judged over all of its grants together. Grants on
    a database keep nothing from anybody: the emitter refuses a restriction without a table, and
    a right to describe the database says nothing of the tables in it. The binding's own
    ``rowFilter`` is for all reads of the table, so it makes every reader one of a part."""
    if not (binding.get("location") or {}).get("table"):
        return GovernedFiles(*place)
    in_part: Dict[str, str] = {}
    without_rows: Dict[str, str] = {}
    whole: Set[str] = set()
    lake = (binding.get("governance") or {}).get("lakeFormation") or {}
    for_all = _keeps_a_part(lake.get("rowFilter"))
    for i, grant in enumerate(lake.get("grants") or []):
        if not isinstance(grant, Mapping) or not isinstance(grant.get("principal"), str):
            continue
        key = aws_principal_key(grant["principal"])
        by_hand = grant.get("excludedColumns") or grant.get("columns")
        if not lf_grant_reads(grant):
            without_rows.setdefault(key, grant["principal"])
        elif for_all or by_hand or i in (exclusions or {}) or i in row_filters:
            in_part.setdefault(key, grant["principal"])
        else:
            whole.add(key)
    mapping = principal_map(binding)
    filtered = [
        identity
        for flt in row_filters_for(exposure, index)
        for identity in resolve_principal(
            flt.principal, mapping, platform=AWS, where="policy.authz.rowFilters"
        )
    ]
    return GovernedFiles(
        *place,
        in_part=tuple(one for key, one in in_part.items() if key not in whole),
        without_rows=tuple(
            one for key, one in without_rows.items() if key not in whole and key not in in_part
        ),
        filtered=tuple(dict.fromkeys(filtered)),
        columns=lf_withheld(exposure, binding, index),
        whole=frozenset(whole),
    )


def _keeps_a_part(row_filter: Any) -> bool:
    """Whether ``governance.lakeFormation.rowFilter`` leaves out a row or a column. The
    expression ``ALL`` lets every row through (the contract schema)."""
    if not isinstance(row_filter, Mapping):
        return False
    every_row = str(row_filter.get("rowExpression") or "").strip().upper() == "ALL"
    columns = row_filter.get("columnNames") or row_filter.get("excludedColumnNames")
    return not every_row or bool(columns)


def opened_by(
    principal: str, bucket: str, path: str, files: Iterable[GovernedFiles]
) -> Optional[Tuple[GovernedFiles, str]]:
    """The files that a statement on ``bucket``/``path`` for ``principal`` would open past a
    restriction, and the identity it is kept from."""
    for one in files:
        if one.meets(bucket, path):
            kept = one.kept_from(principal)
            if kept is None and one.not_on_the_list(principal):
                kept = principal
            if kept is not None:
                return one, kept
    return None


# ── a saved plan ─────────────────────────────────────────────────────────


def _policy_changes(plan: Mapping[str, Any]) -> Iterable[Tuple[str, List[str], Any, Any]]:
    """``(address, actions, policy before, policy after)`` of each planned bucket policy."""
    for change in plan.get("resource_changes") or []:
        if not isinstance(change, Mapping) or change.get("type") != _POLICY:
            continue
        detail = change.get("change")
        if not isinstance(detail, Mapping):
            continue
        before, after = detail.get("before") or {}, detail.get("after") or {}
        actions = [str(action) for action in detail.get("actions") or []]
        yield str(change.get("address") or ""), actions, before.get("policy"), after.get("policy")


def policy_statements(text: Any) -> Optional[List[Mapping[str, Any]]]:
    """The statements of a policy document, ``None`` when it cannot be read."""
    try:
        document = json.loads(text) if isinstance(text, str) else text
        listed = document["Statement"]
    except (KeyError, TypeError, ValueError):
        return None
    listed = [listed] if isinstance(listed, Mapping) else listed
    if not isinstance(listed, list) or not all(isinstance(one, Mapping) for one in listed):
        return None
    return listed


def _names(value: Any) -> Set[str]:
    return {str(one).lower() for one in ([value] if isinstance(value, str) else value or ())}


def _lets_someone_read(statement: Mapping[str, Any]) -> bool:
    """An ``Allow`` of nothing but reads, with no exception (``NotAction`` and its like)."""
    actions = _names(statement.get("Action"))
    return (
        statement.get("Effect") == "Allow"
        and bool(actions)
        and actions <= _READER_ACTIONS
        and not {"NotAction", "NotPrincipal", "NotResource"} & set(statement)
    )


def removed_reader_policies(plan: Mapping[str, Any]) -> List[str]:
    """The addresses of the bucket policies the plan destroys that do nothing but let someone
    read: their removal takes access away and loses no data. One that holds another statement,
    a ``Deny`` above all, or that cannot be read is not among them."""
    found: List[str] = []
    for address, actions, before, _after in _policy_changes(plan):
        statements = policy_statements(before)
        if actions == ["delete"] and statements and all(map(_lets_someone_read, statements)):
            found.append(address)
    return found


def lost_denies(plan: Mapping[str, Any]) -> List[str]:
    """One line for each bucket policy the plan rewrites or destroys with a ``Deny`` in it that
    is not in the next one: forge writes none, so a person or another tool added it, to refuse
    unencrypted requests for example, and the bucket is open to them afterwards.

    ``bucketPolicy: none`` alone does not keep it: the policy is in the state, so the next
    apply would destroy it. It has to leave the state first. What forge wrote into it for a
    restricted reader stays on the bucket then, and an expose with another mode on the bucket
    would write a policy over it."""
    lines: List[str] = []
    for address, actions, before, after in _policy_changes(plan):
        if not {"update", "create", "delete"} & set(actions):
            continue
        kept = [_canonical(one) for one in policy_statements(after) or ()]
        lost = [
            str(one.get("Sid") or "without a Sid")
            for one in policy_statements(before) or ()
            if one.get("Effect") == "Deny" and _canonical(one) not in kept
        ]
        if lost:
            lines.append(
                f"the bucket policy {address} loses the Deny statement(s) {', '.join(lost)}, "
                "which forge did not write: what they refuse is allowed afterwards. To keep "
                "them, manage the policy outside forge: first take it out of the state with "
                f"\"tofu state rm '{address}'\", run in the directory of the generated module, which "
                "leaves it on the bucket. Then, before the next apply, set "
                "governance.lakeFormation.bucketPolicy: none on every expose whose files are in "
                "that bucket, and take the FluidLfBucketList and FluidLfBucketGet statements of "
                "readers the contract restricts out of the policy by hand"
            )
    return lines


def _canonical(statement: Mapping[str, Any]) -> str:
    """A statement as one text, however its lists are ordered or a single value is written."""

    def flat(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(key): flat(one) for key, one in value.items()}
        if isinstance(value, (list, tuple)):
            items: List[Any] = sorted((flat(one) for one in value), key=str)
            return items[0] if len(items) == 1 else items
        return value

    body: Dict[str, Any] = {key: flat(one) for key, one in statement.items() if key != "Sid"}
    return json.dumps(body, sort_keys=True, default=str)


__all__ = [
    "GovernedFiles",
    "files_begin",
    "folder",
    "governed_files",
    "lost_denies",
    "object_patterns",
    "opened_by",
    "policy_statements",
    "removed_reader_policies",
    "table_path",
]
