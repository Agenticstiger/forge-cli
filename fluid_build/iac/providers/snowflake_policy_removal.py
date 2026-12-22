# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Row access and masking policies a saved Snowflake plan takes off a table that stays.

The module declares a table's row access policy on the table itself
(``snowflake_table.row_access_policy``), so a plan for a contract that declares no row filter
unsets one the table holds, whoever attached it, with state kept or adopted afresh, and a
plan for a contract that declares another one puts that one in its place. A column masking
policy the contract declares is its own resource
(``snowflake_table_column_masking_policy_application``), which a plan destroys when the
contract no longer declares it. A table the plan replaces goes with every policy on it, so a
column masking policy its prior state lists counts too, unless the plan applies one to the same
column of the new table. These are the changes :func:`plan_policy_removals` reports for the
plan review's stop (``cli/_apply_policy_removal.py``), each with its fix: a policy the contract
does not declare is kept by declaring its rule in the contract, and one the contract no longer
declares needs the flag if taking it off is intended.

Not reported: a row access policy of the module's own replaced by its own new one (a changed
filter, or a changed signature, which is a new policy name in ``snowflake_governance``), told
apart by the module's own ``snowflake_row_access_policy`` resources in the prior state and the
planned values, never by a name pattern; a policy that goes with a table or view the plan
destroys (the data-loss gate holds that plan); and, as the module leaves them as they are, a
masking policy set on a column outside the contract on a table that stays (the table's
``column`` block is in ``ignore_changes``) and a tag set outside the contract (each tag forge
sets is an association of its own).

Each line names the policy, the table and the column as Snowflake does, a part that needs
quotes quoted, all of it through :func:`~fluid_build._errors.spell`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Set, Tuple

from fluid_build._errors import spell

#: A Snowflake object name split into its parts, each as Snowflake resolves it: a quoted part
#: as written, an unquoted one in upper case.
Name = Tuple[str, ...]

_MASK_APPLICATION = "snowflake_table_column_masking_policy_application"
_ROW_POLICY = "snowflake_row_access_policy"
#: The resources a table or view is, which a plan that destroys one takes its policies with.
_RELATIONS = frozenset({"snowflake_table", "snowflake_iceberg_table", "snowflake_view"})


def name_parts(text: Any) -> Optional[Name]:
    """``text`` (``"DB"."S1"."T"`` or ``DB.S1.T``) as its parts, or ``None`` when it is not a
    name: a part left open, empty, or followed by anything but a dot."""
    if not isinstance(text, str) or not text.strip():
        return None
    parts: List[str] = []
    rest = text.strip()
    while True:
        if rest.startswith('"'):
            end, part = 1, []
            while True:
                at = rest.find('"', end)
                if at < 0:
                    return None
                part.append(rest[end:at])
                if rest[at + 1 : at + 2] == '"':
                    part.append('"')
                    end = at + 2
                    continue
                rest = rest[at + 1 :]
                break
            parts.append("".join(part))
        else:
            at = rest.find(".")
            word, rest = (rest, "") if at < 0 else (rest[:at], rest[at:])
            if not word.strip() or '"' in word:
                return None
            parts.append(word.strip().upper())
        if not rest:
            return tuple(parts)
        if not rest.startswith("."):
            return None
        rest = rest[1:]


#: A part Snowflake reads the same unquoted, which a line shows as it is.
_PLAIN = re.compile(r"[A-Z_][A-Z0-9_$]*")


def _spelled(text: Any) -> str:
    """``text`` as an error field shows it (:func:`~fluid_build._errors.spell`), a line break
    spelled too, so a name stays on the line that names it."""
    return "\\n".join(spell(str(text), "").split("\n"))


def _part(part: str) -> str:
    return part if _PLAIN.fullmatch(part) else '"' + part.replace('"', '""') + '"'


def _shown(name: Optional[Name], fallback: Any) -> str:
    """A name for a line: its parts joined with dots, a part that needs quotes quoted, all of it
    spelled; the text as given, spelled, when it could not be read as a name."""
    if name is None:
        return _spelled(fallback)
    return _spelled(".".join(_part(part) for part in name))


def _changes(plan: Mapping[str, Any]) -> Iterator[Tuple[str, List[str], Dict[str, Any], Any]]:
    for change in plan.get("resource_changes") or []:
        if not isinstance(change, Mapping) or change.get("mode", "managed") != "managed":
            continue
        body = change.get("change")
        if not isinstance(body, Mapping):
            continue
        actions = [str(action) for action in body.get("actions") or []]
        yield str(change.get("type") or ""), actions, dict(body), change.get("address")


def _object(before: Mapping[str, Any]) -> Optional[Name]:
    """The table a resource's prior state names: its fully qualified name, else its parts."""
    name = name_parts(before.get("fully_qualified_name"))
    if name is not None:
        return name
    parts = [before.get(key) for key in ("database", "schema", "name")]
    if all(isinstance(part, str) and part for part in parts):
        return tuple(str(part) for part in parts)
    return None


@dataclass(frozen=True)
class _Own:
    """The module's own row access policies: by name in the prior state (``before``) and in
    the planned values (``after``), and whether the plan creates one whose name is not known
    until it is applied."""

    before: FrozenSet[Name]
    after: FrozenSet[Name]
    unnamed_after: bool

    def made(self, policy: Optional[Name]) -> bool:
        return policy is not None and (policy in self.before or policy in self.after)


def _policy_names(section: Any) -> Tuple[Set[Name], bool]:
    """The names of the ``snowflake_row_access_policy`` resources of a ``values``-shaped
    section (``prior_state.values`` or ``planned_values``), child modules too, and whether one
    of them has no name there yet."""
    found: Set[Name] = set()
    unnamed = False
    stack = [section.get("root_module") if isinstance(section, Mapping) else None]
    while stack:
        module = stack.pop()
        if not isinstance(module, Mapping):
            continue
        for resource in module.get("resources") or []:
            if not (isinstance(resource, Mapping) and resource.get("type") == _ROW_POLICY):
                continue
            attributes = resource.get("values") or {}
            name = name_parts(attributes.get("fully_qualified_name")) or _object(attributes)
            if name is None:
                unnamed = True
            else:
                found.add(name)
        stack.extend(module.get("child_modules") or [])
    return found, unnamed


def _own_policies(plan: Mapping[str, Any]) -> _Own:
    prior = plan.get("prior_state")
    before, _ = _policy_names(prior.get("values") if isinstance(prior, Mapping) else None)
    after, unnamed = _policy_names(plan.get("planned_values"))
    for _kind, actions, body, _address in _changes(plan):
        if _kind == _ROW_POLICY and "create" in actions:
            unknown = body.get("after_unknown")
            if isinstance(unknown, Mapping) and unknown.get("fully_qualified_name"):
                unnamed = True
    return _Own(frozenset(before), frozenset(after), unnamed)


def _unknown(value: Any) -> bool:
    """Whether an ``after_unknown`` entry marks anything in it unknown: ``true`` itself, or
    inside a list or an object (``[true]`` for a block whose every value is unknown)."""
    if value is True:
        return True
    if isinstance(value, Mapping):
        return any(_unknown(item) for item in value.values())
    if isinstance(value, list):
        return any(_unknown(item) for item in value)
    return False


def _attached(value: Any) -> List[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, Mapping)]


#: Which case a line is: a policy that is not one of the module's own, and one the module made
#: that the contract no longer declares.
_OUTSIDE = "it is set outside forge"
_DROPPED = "it is no longer declared by the contract"
#: The fix a line names for its case.
_IF_INTENDED = "Pass --allow-policy-removal if that is intended"
_KEEP_ROWS = (
    "Declare its row filter in the contract (policy.authz.rowFilters) to keep it, or pass "
    "--allow-policy-removal to take it off"
)
_KEEP_COLUMN = (
    "Declare its column restriction in the contract (policy.authz.columnRestrictions) to keep "
    "it, or pass --allow-policy-removal to take it off"
)
_REPLACE = "Pass --allow-policy-removal to put the contract's in its place"


class Line(str):
    """A line of the stop: what comes off and its case, then its fix. ``without_fix`` is the
    line with its case and no fix, for a message that says the way on itself (the apply after a
    build, ``cli/_apply_policy_removal.after_build``)."""

    without_fix: str

    def __new__(cls, what: str, case: str, fix: str) -> "Line":
        line = super().__new__(cls, f"{what}: {case}. {fix}")
        line.without_fix = f"{what}: {case}"
        return line


def _row_policy_lines(actions: List[str], body: Mapping[str, Any], own: _Own) -> List[str]:
    """The row access policies a table change takes off: unset, or replaced by another one
    where the two are not both the module's own."""
    before = body.get("before")
    if not isinstance(before, Mapping):
        return []
    held = _attached(before.get("row_access_policy"))
    if not held or ("delete" in actions and "create" not in actions):
        return []  # nothing attached, or the table goes: the data-loss gate holds a destroy
    after = body.get("after") if isinstance(body.get("after"), Mapping) else {}
    unknown = body.get("after_unknown") if isinstance(body.get("after_unknown"), Mapping) else {}
    kept = _attached(after.get("row_access_policy"))
    if not kept and _unknown(unknown.get("row_access_policy")):
        kept = [{}]  # declared, its name known only once applied
    table = f"table {_shown(_object(before), before.get('name'))}"
    lines: List[str] = []
    for entry in held:
        text = entry.get("policy_name")
        policy = name_parts(text)
        names = [name_parts(k.get("policy_name")) for k in kept]
        if policy is not None and policy in names:
            continue  # the same policy stays attached
        shown = f"row access policy {_shown(policy, text)}"
        if not kept:
            case, fix = (_DROPPED, _IF_INTENDED) if own.made(policy) else (_OUTSIDE, _KEEP_ROWS)
            lines.append(Line(f"{shown} comes off {table}", case, fix))
            continue
        theirs = all(
            (name is None and own.unnamed_after) or (name is not None and name in own.after)
            for name in names
        )
        if own.made(policy) and theirs:
            continue  # the module puts its own new policy in place of its own old one
        case, fix = (_DROPPED, _IF_INTENDED) if own.made(policy) else (_OUTSIDE, _REPLACE)
        lines.append(
            Line(f"{shown} on {table} gives way to the one the contract declares", case, fix)
        )
    return lines


def _column_masks(body: Mapping[str, Any]) -> Iterator[Tuple[str, Any]]:
    """``(column, masking policy)`` for each column of a table's prior state that holds one."""
    before = body.get("before")
    for column in (before.get("column") if isinstance(before, Mapping) else None) or []:
        if not isinstance(column, Mapping):
            continue
        for entry in _attached(column.get("masking_policy")):
            if entry.get("policy_name"):
                yield str(column.get("name") or ""), entry.get("policy_name")


def _mask_lines(plan: Mapping[str, Any], gone: Set[Name]) -> List[str]:
    """Column masks the plan takes off a table that stays, where the plan leaves no mask
    application on the same table and column: an application it destroys and does not make
    again, and a mask a table the plan replaces held, which goes with the old table. An
    application the plan replaces is the contract's own restriction moved (its column is part
    of its address), so it stays, whatever table name it now reads; one the plan forgets
    applies nothing. A replaced table's mask that one of the module's applications put there
    is that application's to report, once."""
    removed: List[Tuple[Name, str, Any, bool]] = []
    replaced_tables: List[Tuple[Name, Mapping[str, Any]]] = []
    applied: Set[Tuple[Name, str]] = set()
    attached: Set[Tuple[Name, str]] = set()  # where the module's applications put a mask
    for kind, actions, body, _address in _changes(plan):
        before = body.get("before") if isinstance(body.get("before"), Mapping) else {}
        if kind != _MASK_APPLICATION:
            table = _object(before) if before else None
            if kind.startswith("snowflake_") and {"delete", "create"} <= set(actions) and table:
                replaced_tables.append((table, body))
            continue
        after = body.get("after") if isinstance(body.get("after"), Mapping) else {}
        unknown = (
            body.get("after_unknown") if isinstance(body.get("after_unknown"), Mapping) else {}
        )
        old = name_parts(before.get("table"))
        column = str(before.get("column") or after.get("column") or "")
        if old is not None and actions != ["forget"]:  # a forgotten one is the module's no more
            attached.add((old, column))
        if actions in (["delete"], ["forget"]):
            if actions == ["delete"] and old is not None and old not in gone:
                removed.append((old, column, before.get("masking_policy"), True))
            continue
        new = name_parts(after.get("table"))
        if new is None and unknown.get("table"):
            new = old  # the same table resource, made again
        if new is not None:
            applied.add((new, str(after.get("column") or column)))
        if old is not None:
            applied.add((old, column))  # made again: the same restriction on the same column
    for table, body in replaced_tables:
        for column, policy in _column_masks(body):
            if (table, column) not in attached:
                removed.append((table, column, policy, False))
    lines = []
    for table, column, policy, ours in removed:
        if (table, column) in applied:
            continue
        case, fix = (_DROPPED, _IF_INTENDED) if ours else (_OUTSIDE, _KEEP_COLUMN)
        what = (
            f"masking policy {_shown(name_parts(policy), policy)} comes off column "
            f"{_spelled(column)} of table {_shown(table, None)}"
        )
        lines.append(Line(what, case, fix))
    return lines


def plan_policy_removals(plan: Mapping[str, Any], contract: Mapping[str, Any]) -> List[str]:
    """The row access and masking policies ``plan`` (``tofu show -json``) takes off a table
    that stays, one line each. The contract's governance is in the plan already, as the
    module declares it, so ``contract`` adds nothing the plan does not say."""
    del contract
    gone: Set[Name] = set()
    for kind, actions, body, _address in _changes(plan):
        if kind in _RELATIONS and "delete" in actions and "create" not in actions:
            before = body.get("before")
            name = _object(before) if isinstance(before, Mapping) else None
            if name is not None:
                gone.add(name)
    own = _own_policies(plan)
    lines: List[str] = []
    for kind, actions, body, _address in _changes(plan):
        if kind.startswith("snowflake_"):
            lines.extend(_row_policy_lines(actions, body, own))
    return lines + _mask_lines(plan, gone)
