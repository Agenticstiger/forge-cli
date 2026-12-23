# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whose a Snowflake object is that already exists: the marker on its comment.

``tofu import`` records any object whose name the contract uses, and the plan then rewrites
it to the contract. For an object this product made earlier and lost the state of, that is
the way back. For an object another product made, it is a take-over. forge tells the two
apart by the first line of the object's comment, which it writes when it creates a database,
a schema, a table, a view, a task or a row access policy (``FLUID product: <contract id>``)
and reads from the state the look-up imported. An object whose comment names this product is re-attached as before; any
other is taken over only when asked (``--adopt-tables``, :mod:`fluid_build.iac.adoption`).

A table or a view made before the marker has no such line. Its comment holds the contract's
YAML in a fenced block, which names the product on its top-level ``id:`` line; that and
nothing else is read from it. A comment with two such blocks, a block with no top-level id
(or two), or an ``id:`` line outside the block names no product, because text a contract or a
person wrote into a description must not decide whose an object is.

An id the contract's identifier pattern allows and a line holds exactly is written; any other
gets no marker, and its objects need the flag.
"""

from __future__ import annotations

import re
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from fluid_build.iac.adoption import ADOPT_TABLES_FLAG

#: The first line of the comment of an object forge made for a product, before the id.
MARKER_PREFIX = "FLUID product: "

#: An id one line of a comment holds and reads back exactly (the contract's identifier
#: pattern, which allows no space, quote or line end).
_SAFE_ID = re.compile(r"[A-Za-z0-9_.-]+\Z")

#: How a release before the marker opened the contract's record in a comment, and how it ended.
_RECORD_OPEN = re.compile(r"^FLUID contract:\n```yaml\n", re.MULTILINE)
_RECORD_CLOSE = "\n```"

#: A top-level ``id:`` line of the YAML ``yaml.safe_dump`` writes: a top-level key starts its
#: line, and what is nested in the record is indented or follows a ``-``.
_TOP_LEVEL_ID = re.compile(r"^id:[ \t]*(.*?)[ \t]*$", re.MULTILINE)

#: The sections only forge writes into a comment, each at the start of a line.
_FORGE_SECTION = re.compile(r"^FLUID (?:contract|classification):", re.MULTILINE)

#: The containers a contract can declare as referenced instead (``packaging``).
_CONTAINER_KINDS = frozenset({"snowflake_database", "snowflake_schema"})

#: The kinds of object a build can create again, which then has no comment.
_BUILT_KINDS = frozenset({"snowflake_table", "snowflake_view", "snowflake_iceberg_table"})

#: The ``ALTER`` statement that sets the comment of each kind of object the marker is written
#: on, by the prefix of its address in the module.
_KINDS = {
    "snowflake_database": "DATABASE",
    "snowflake_schema": "SCHEMA",
    "snowflake_table": "TABLE",
    "snowflake_iceberg_table": "ICEBERG TABLE",
    "snowflake_view": "VIEW",
    "snowflake_task": "TASK",
    "snowflake_row_access_policy": "ROW ACCESS POLICY",
}


def marker_line(product: Any) -> Optional[str]:
    """The first line of the comment of an object made for ``product``; ``None`` for an id
    that cannot be written on one line and read back exactly."""
    if isinstance(product, str) and _SAFE_ID.match(product):
        return MARKER_PREFIX + product
    return None


def with_marker(comment: str, product: Any) -> str:
    """``comment`` with the marker for ``product`` ahead of it, unchanged when ``product`` has
    no marker."""
    line = marker_line(product)
    if line is None:
        # A product with no marker must not let its description pose as one: the comment then
        # starts with a blank line.
        return "\n" + comment if comment.startswith(MARKER_PREFIX) else comment
    return f"{line}\n\n{comment}" if comment else line


def product_of(comment: Any) -> Optional[str]:
    """The product ``comment`` names: the id after the marker on its first line, else the id of
    the one contract record a release before the marker wrote; ``None`` when it names none."""
    if not isinstance(comment, str) or not comment:
        return None
    first = comment.split("\n", 1)[0]
    if first.startswith(MARKER_PREFIX):
        named = first[len(MARKER_PREFIX) :] or None
        if len(_RECORD_OPEN.findall(comment)) > 1:
            return None
        recorded = _recorded_id(comment)
        # A marker and a record that name different products name none: text in a description
        # can pose as either one, and the two agree in every comment forge wrote.
        return None if recorded is not None and recorded != named else named
    return _recorded_id(comment)


def _recorded_id(comment: str) -> Optional[str]:
    """The top-level id of the contract record in ``comment``, when it holds exactly one record
    that holds exactly one such line."""
    opens = list(_RECORD_OPEN.finditer(comment))
    if len(opens) != 1:
        return None
    start = opens[0].end()
    end = comment.find(_RECORD_CLOSE, start)
    if end < 0:
        return None
    found = _TOP_LEVEL_ID.findall(comment[start:end])
    if len(found) != 1:
        return None
    value = found[0]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value or None


def names_no_product(comment: Any) -> bool:
    """Did forge write ``comment`` without naming a product, or in a way that names none? A
    marker with no id, a contract record that holds no readable top-level id, or sections only
    forge writes with no record (a contract over 50 KB was never recorded)."""
    if not isinstance(comment, str) or not comment or product_of(comment) is not None:
        return False
    return comment.startswith(MARKER_PREFIX) or _FORGE_SECTION.search(comment) is not None


def mark_statement(address: str, quoted_path: str, product: Any) -> Optional[str]:
    """The statement that marks the object at ``address`` (the module's address for it) as
    ``product``'s, ``quoted_path`` being its path as the provider quotes it; ``None`` for a
    kind forge writes no marker on, or an id that has none."""
    line = marker_line(product)
    kind = _KINDS.get(address.split(".", 1)[0])
    if line is None or kind is None:
        return None
    return f"ALTER {kind} {quoted_path} SET COMMENT = '{line}'"


def _around(block: Any) -> str:
    """What a task's statement needs around it: Snowflake changes a task only while the root
    of its graph is suspended."""
    if str(block.to).split(".", 1)[0] != "snowflake_task":
        return ""
    return (
        ". Snowflake changes a task only while the root of its task graph is suspended, so if "
        "that root is started, run ALTER TASK <root> SUSPEND before the statement and ALTER TASK "
        '<root> RESUME after it, with <root> written quoted ("DATABASE"."SCHEMA"."TASK"); <root> is '
        f"{block.table} itself when the task runs after no other (SHOW TASKS lists what each task "
        "runs after), and it may belong to another product"
    )


#: What a replaced object loses, for the review of an adoption the plan would replace.
REPLACE_CONSEQUENCE = "which drops it, what it holds and the grants, tags and policies set on it"

#: The way on when the plan would replace an object the run was asked to take over.
MISMATCH_REMEDIATION = (
    "Make the object and the contract agree on the attribute that forces the replace, named "
    f"above, then run again with {ADOPT_TABLES_FLAG}",
    "If the object is another product's, give the contract's object another name",
    "To leave an object outside forge, remove it from the contract's exposes",
)

#: What the plan shows of an imported object that no contract sets: read from Snowflake, or
#: filled in by the provider.
_NOT_SET_BY_THE_CONTRACT = frozenset({"show_output", "describe_output", "parameters", "id"})


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` when it is a mapping, else an empty one: a plan's change is read, not trusted."""
    return value if isinstance(value, Mapping) else {}


def review_adoption(
    change: Mapping[str, Any], declared: Mapping[str, Any]
) -> Tuple[List[str], List[str]]:
    """``(differences, updates)`` of adopting the object one saved-plan change imports.

    No attribute of an existing object refuses the adoption: forge leaves a table's columns to
    the build that made them (``ignore_changes``), and the flag is the operator's word that the
    object is meant. A plan that replaces it is refused by the caller. ``updates`` names each
    attribute the apply changes in place (a table's or a view's comment among them: it takes
    the marker), so the run says what taking the object over does. ``declared`` is the object's body in the module.
    """
    before = _mapping(change.get("before"))
    after = _mapping(change.get("after"))
    unknown = _mapping(change.get("after_unknown"))
    updates = [
        str(attribute)
        for attribute in sorted(after, key=str)
        if attribute not in _NOT_SET_BY_THE_CONTRACT
        and unknown.get(attribute) is not True
        and before.get(attribute) != after.get(attribute)
    ]
    return [], updates


#: What the provider says of an object that is not there, after ``failed to import <kind> with
#: id <id>: ``, as measured. A database is not here: OpenTofu says it itself, which the engine
#: reads.
_GONE = "object does not exist"
#: What it says when the schema or the database around it is missing too, as measured, by kind.
_GONE_WITH_ITS_PARENT = {
    **dict.fromkeys(
        ("snowflake_schema", "snowflake_table", "snowflake_view", "snowflake_iceberg_table"),
        "[errors.go:22] object does not exist, or operation cannot be performed",
    ),
    **dict.fromkeys(
        ("snowflake_task", "snowflake_row_access_policy"),
        "[errors.go:23] object does not exist or not authorized",
    ),
}


def _go_quoted(text: str) -> str:
    """``text`` as the provider writes an id in its error: between double quotes, a quote or a
    backslash inside written with a backslash before it (Go's ``%q`` for a printable name)."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def import_is_absent(block: Any, output: str) -> bool:
    """Does the output of the ``tofu import`` of ``block`` say that no such object exists, in
    the provider's own words for the kind? Only those exact words, with the id the engine
    imported, count. The provider says the same when the object exists and the applying role
    cannot see it, since it lists only what a role sees (and says "not authorized" with it for a
    task or a row access policy): such an object is then created over, and Snowflake refuses (a
    database, a schema, a table, a task and a row access policy are never created with ``OR
    REPLACE``, a view is replaced only by the role that owns it), so it is neither adopted nor
    replaced."""
    kind = str(block.to).split(".", 1)[0]
    with_its_parent = _GONE_WITH_ITS_PARENT.get(kind)
    if with_its_parent is None:
        return False
    said = f"failed to import {kind} with id {_go_quoted(str(block.id))}: "
    return any(
        re.search(re.escape(said + reason) + r"(?:\r?\n|\Z)", output) is not None
        for reason in (_GONE, with_its_parent)
    )


def _shown(text: Any, limit: int = 80, ascii_only: bool = False) -> str:
    """Text read from an object's comment or a contract, as a message may quote it: with the
    characters that do not print spelled, cut at ``limit``, and, for a name another product's
    marker gives (``ascii_only``), with every other letter than ASCII ones written as its code,
    so that a lookalike letter cannot pass for the one it imitates."""
    from fluid_build._errors import spell

    shown = str(text)
    if ascii_only and not shown.isascii():
        shown = ascii(shown)[1:-1]
    return spell(shown if len(shown) <= limit else shown[: limit - 3] + "...")


def _other_product(named: Any) -> str:
    """The product another object's marker names, as a message may quote it: spelled, and in
    quotes when it is no contract id, so that text in a comment does not read as forge's."""
    shown = _shown(named, ascii_only=True)
    return shown if _SAFE_ID.match(str(named)) else f"'{shown}'"


def review_line(name: Any, other: Optional[str]) -> str:
    """What the run says of an object it takes over: nothing of it is compared with the
    contract, and ``other`` is the product its comment names, when it names another."""
    line = (
        f"{_shown(name, 255)}: the plan imports it without replacing it, and nothing of it is "
        "compared with the contract"
    )
    if other:
        line += f". Its comment names another product: {_other_product(other)}"
    return line


def refusal(
    blocks: Sequence[Any],
    unnamed: Sequence[str],
    contract: Mapping[str, Any],
    owners: Optional[Mapping[str, str]] = None,
) -> Tuple[str, List[str]]:
    """The error and the way on for objects the contract names that exist and that this
    product's marker is not on. ``blocks`` are their import blocks (``to``: the module's
    address, ``table``: the quoted path), ``unnamed`` the names among them whose comment forge
    wrote without naming a product, ``owners`` the product another object's marker names, by
    address."""
    owners = owners or {}
    names = sorted(_shown(block.table, 255) for block in blocks)
    error = (
        f"{len(names)} object(s) the contract names already exist, and this OpenTofu state does "
        f"not manage them: {', '.join(names)}. forge could not find this product's marker in the "
        "comment of any of them, and takes over an existing object only when asked"
    )
    named = [
        f"{_shown(block.table, 255)} is marked for {_other_product(owners[str(block.to)])}"
        for block in sorted(blocks, key=lambda b: str(b.table))
        if str(block.to) in owners
    ]
    if named:
        error += ". " + "; ".join(named)
    if unnamed:
        error += (
            f". forge wrote the comment of {', '.join(_shown(n, 255) for n in sorted(unnamed))} "
            "without naming a single product, so it cannot tell whether they are this product's"
        )
    product = contract.get("id")
    remediation: List[str] = []
    if marker_line(product) is None:
        remediation.append(
            "The contract's id cannot be written as a marker (only letters, digits, underscore, "
            "dot and hyphen can be), so no statement marks these objects: only the flag below "
            "takes them over"
        )
    for block in sorted(blocks, key=lambda b: str(b.table)):
        statement = mark_statement(str(block.to), str(block.table), product)
        if statement:
            other = owners.get(str(block.to))
            whose = f" although its comment names {_other_product(other)}" if other else ""
            remediation.append(
                f"If {_shown(block.table, 255)} is this product's{whose}, mark it once, as a "
                "role that owns it or may change its comment, and run again (the statement "
                f"replaces its comment): {statement}{_around(block)}"
            )
    flag_line = (
        f"To take them over as they are, run again with {ADOPT_TABLES_FLAG}: each is adopted "
        "only if the plan imports it without replacing it, and the apply then changes it to "
        "the contract. A tag the contract declares in a database or a schema taken over goes "
        "with it, and a database or a schema taken over keeps its comment"
    )
    if marker_line(product) is not None:
        flag_line += ": run its statement above to mark it"
    remediation.append("If an object is another product's, give the contract's object another name")
    if any(str(block.to).split(".", 1)[0] in _CONTAINER_KINDS for block in blocks):
        remediation.append(
            "If this product should write into a database or a schema that it does not own, "
            "declare it as referenced: set packaging.containers.database or "
            "packaging.containers.schema to shared, with packaging.pool naming the pool. forge "
            "then uses its name as the contract writes it, and neither creates it nor takes it "
            "over. Give database, schema and warehouse an entry each: one without an entry is "
            "isolated unless packaging.mode is shared, and forge creates an isolated warehouse "
            "that a binding names"
        )
    remediation.append(flag_line)
    state_line = "If a state that manages them was lost or moved, point --state-backend at it"
    if any(str(block.to).split(".", 1)[0] in _BUILT_KINDS for block in blocks):
        state_line += (
            ": a build that creates a table or a view again removes its comment, and the next "
            "apply that has the state writes the marker again"
        )
    remediation += [
        state_line,
        "To leave an object outside forge, remove it from the contract's exposes",
    ]
    return error, remediation
