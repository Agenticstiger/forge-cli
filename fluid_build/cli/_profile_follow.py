# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The report of a private release whose unit follows its child rows.

``fluid profile --privacy-unit U --follow ...`` releases the unit's expose and every table the
unit reaches (:mod:`fluid_build.profiler.dp.follow_release`). The report says what the unit is,
which tables it reaches and with what ``m_T``, which tables it treats as fixed, the budget, each
part's sensitivity, scale and share, and what is not released and why. Only what is public or
part of the release is said: never a count of rows, entities, dropped rows or children, and
never the seed. Only the standard library is imported at module scope.
"""

from __future__ import annotations

from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "columns_text",
    "left_out_words",
    "part_words",
    "query_notes",
    "report",
    "say_not_released",
    "unknown_values_notes",
]

_KIND = {
    "clique": "clique of",
    "levels": "level histogram of",
    "bins": "histogram of",
    "rank": "rank correlation",
    "relationship": "children per parent,",
    "link": "histogram grouped through a link,",
    "pairDays": "days of the date pair",
    "pairOrder": "order of the date pair",
    "nullCount": "null count of",
    "history": "history member",
    "query": "noisy query",
}


def unknown_values_notes(plan: Any, table: Optional[str] = None) -> List[str]:
    """What the histograms of columns that may hold a null and of date pairs count, in words.

    Names columns and pairs only. A column whose ``nullCount/2`` the request lists has it released,
    two noisy cells of a table of their own; without that ask no null count is released, and a
    share of nulls is never stated.
    """
    place = "" if table is None else f" of exposes[{table}]"
    notes: List[str] = []
    nullable = [each.name for each in plan.columns if each.nullable]
    if nullable:
        notes.append(
            f"The histogram of {', '.join(nullable)}{place}, which the contract does not declare "
            "required, counts the column's known values: a record with no value lands in no cell. "
            "It joins no clique"
            + ("." if plan.null_counts else ", and no null count or share of nulls is released.")
        )
    if plan.null_counts:
        notes.append(
            f"The null count of {', '.join(plan.null_counts)}{place} is two cells, the records "
            "where the column holds a value and where it holds none, noised on its own: it joins "
            "no clique, and a share of nulls formed from its two cells is as noisy as they are."
        )
    if getattr(plan, "history", None) is not None:
        notes.append(
            f"The history of {plan.history.table} counts entities and pairs of consecutive "
            "versions of an entity, member by member, on public ladders that are never trimmed to "
            "the records: each member is noised on its own and joins no clique. An entity's "
            "versions follow one row of the parent table; the engine cannot check that, and its "
            "evidence says so. An entity is kept whole or dropped whole under one parent row, and "
            "one with more versions than the cap under it is not described."
        )
    if plan.date_pairs:
        notes.append(
            f"The days and the order of each date pair{place} count the records where both dates "
            "are known, on the whole public ladder of days: "
            + "; ".join(f"{start} to {end}" for start, end in plan.date_pairs)
            + "."
        )
    return notes


def query_notes(plan: Any, drawn: Any = None) -> List[str]:
    """What the noisy queries of a release count, in words; names no query text and no count.

    With the *drawn* release, nothing is said when every query was withheld: none was written.
    """
    queries = getattr(plan, "queries", None)
    if queries is None or not queries.queries:
        return []
    held: AbstractSet[str] = getattr(drawn, "withheld_labels", frozenset())
    if all(each.label in held for each in queries.queries):
        return []
    return [
        "Each noisy query counts the records of its unit in two cells for each group, those the "
        "query does not return and those it does, and the profile states the unit; it is noised "
        "on its own, joins no clique and is made to agree with no other table, and no group is "
        "suppressed. The engine cannot check that a query reads only a record's own unit and "
        "the tables the unit does not reach, nor that an entity's rows lie in one unit; its "
        "evidence says so. For a query by a table's natural entity, an entity is kept whole or "
        "dropped whole under one parent row, and one with more rows than the cap under it is "
        "not described."
    ]


def columns_text(table: Any) -> str:
    """The columns of a released table as a report line names them: a date pair reads start to end."""
    joiner = " to " if table.kind in ("pairDays", "pairOrder") else ", "
    return joiner.join(table.columns)


def part_words(label: str, table: Optional[str] = None) -> str:
    """A release part's label in the words the other items it leaves out are named with.

    ``[<table>/]pair/<days|order>/<start>/<end>`` is a date pair, ``[<table>/]noise/<column>`` a
    column's histogram, ``[<table>/]nullCount/<column>`` a column's null count,
    ``[<table>/]history/<member>[/<column>]`` a member of a table's history, ``query/<name>`` a
    consumer query's rate, and
    ``link/<child>.<column>/by/<parent>.<column>/via/...`` a column grouped through a link; any other
    label is said as it is.
    """
    steps = label.split("/")
    if steps[0] == "link" and len(steps) >= 4 and "." in steps[1]:
        child, column = steps[1].split(".", 1)
        return f"{column} of {child} grouped by {steps[3]}"
    if steps[0] == "query":
        return label
    if steps[0] not in ("noise", "pair", "nullCount", "history") and len(steps) > 1:
        table, steps = steps[0], steps[1:]
    where = f" of {table}" if table else ""
    if steps[0] == "pair" and len(steps) == 4:
        return f"date pair {steps[2]} to {steps[3]}{where}"
    if steps[0] == "noise" and len(steps) == 2:
        return f"{steps[1]}{where}"
    if steps[0] == "nullCount" and len(steps) == 2:
        return f"null count of {steps[1]}{where}"
    if steps[0] == "history" and len(steps) == 2:
        return f"history {steps[1]}{where}"
    if steps[0] == "history" and len(steps) == 3:
        return f"history {steps[1]} of {steps[2]}{where}"
    return label


def say_unread_sources(say: Any, unread: Sequence[Tuple[str, str]]) -> None:
    """Name each ``--source`` the release left alone, and why: the expose, never its location."""
    for expose_id, why in unread:
        say(
            f"Source not read: --source {expose_id} names exposes[{expose_id}], which this "
            f"release does not read ({why}); no record of it was read.",
            soft_wrap=True,
        )


def left_out_words(
    left_out: Sequence[Tuple[str, str]], table: Optional[str] = None
) -> List[Tuple[str, str]]:
    """The parts the cap leaves out, each named once in words (a pair's two parts are one)."""
    found: Dict[Tuple[str, str], None] = {}
    for label, reason in left_out:
        found.setdefault((part_words(label, table), reason), None)
    return list(found)


def say_not_released(say: Any, plan: Any, drawn: Any) -> None:
    """Say what the release does not hold, one line for each reason: the plan's and the cap's."""
    by_reason: Dict[str, List[str]] = {}
    left = left_out_words(drawn.left_out, getattr(plan, "table", None))
    for what, reason in (*plan.not_released, *left, *getattr(drawn, "unanswered", ())):
        by_reason.setdefault(reason, []).append(what)
    for reason, items in by_reason.items():
        say(f"Not released ({reason}): {'; '.join(items)}.", soft_wrap=True)


def _words(plan: Any) -> List[str]:
    """The privacy unit in plain words, and the tables it reaches and treats as fixed."""
    steps = [
        f"{edge.max_children} rows of exposes[{edge.child}] ({', '.join(edge.spec.child_columns)}) "
        f"for each row of exposes[{edge.parent}] ({', '.join(edge.spec.parent_columns)}), "
        f"through {edge.name}"
        for edge in plan.follows.edges
    ]
    reached = ", ".join(f"{each.table} (m = {each.reach})" for each in plan.tables)
    lines = [
        f"Privacy unit: one row of exposes[{plan.unit}] together with the rows that follow it, at "
        f"most " + "; then at most ".join(steps) + ". Which children a parent row keeps is "
        "decided by a keyed priority that reads only that parent's own children, never the "
        "other entities or the order of the records; a child that is dropped takes its "
        "descendants, and a row that follows no kept row is dropped. The stated loss holds for "
        "each such unit.",
        f"Tables the unit reaches, with m, the rows of the table one unit contributes: {reached}.",
    ]
    fixed = [name for name, _ in plan.fixed]
    if fixed:
        lines.append(
            "Tables the unit does not reach, which the guarantee treats as fixed (their rows "
            f"are the same in every neighbouring data set): {', '.join(fixed)}. A statistic "
            "grouped by a column of such a table protects the unit's rows and not that table's."
        )
    else:
        lines.append(
            "The release holds no table the unit does not reach; a table the profile does not "
            "hold is not reached either."
        )
    return lines


def report(
    say: Any,
    plan: Any,
    drawn: Any,
    out: Path,
    record_path: Optional[Path],
    *,
    request: Tuple[str, Optional[bool]],
    rederived: bool,
    unread: Sequence[Tuple[str, str]] = (),
) -> None:
    """Tell the owner what was released, under which loss, and what was left out."""
    from fluid_build.cli.console import warning
    from fluid_build.profiler import document
    from fluid_build.profiler.dp import follow_references, follow_release, release

    format_text = document.format_name(str(drawn.document["_schemaURL"]))
    say(
        f"Released exposes[{plan.unit}] and the tables its unit follows into under differential "
        f"privacy: noisy counts, discrete Gaussian noise, answering the request {request[0]}"
        + (" (its contract digest is this contract's)." if request[1] else "."),
        soft_wrap=True,
    )
    for line in _words(plan):
        say(line, soft_wrap=True)
    say(
        f"The profile names exposes[{plan.unit}] and its follows as its privacy unit (format "
        f"{format_text}, PROFILE-SPEC section 3a); the engine cannot check that the profiler "
        "truncated the tables as stated, nor that noise was drawn, and its evidence says so.",
        soft_wrap=True,
    )
    say_unread_sources(say, unread)
    for text in plan.warnings:
        warning(text)
    total = release.decimal_text(plan.rho)
    ranked = sum(1 for each in drawn.tables if each.kind == "rank")
    measured = f"{len(drawn.tables) - ranked} statistics"
    if ranked:
        measured += f" and {ranked} rank correlation{'s' if ranked != 1 else ''}"
    spent = f"{release.decimal_text(drawn.measurement_rho)} measuring {measured}"
    if drawn.selection_rho:
        spent = f"{release.decimal_text(drawn.selection_rho)} choosing the cliques, " + spent
    say(f"Privacy loss: rho {total} in all (zero-concentrated): {spent}.", soft_wrap=True)
    from fluid_build.cli._profile_release import budget_words

    budget = budget_words(plan)
    if budget is not None:
        say(budget, soft_wrap=True)
    epsilon = release.epsilon_at_delta(plan.rho)
    say(
        f"For information, rho {total} is epsilon {epsilon} at delta {release.DELTA_TEXT} "
        "(epsilon = rho + 2 sqrt(rho ln(1/delta)), Bun and Steinke 2016, rounded up); the "
        "stated loss is rho.",
        soft_wrap=True,
    )
    rests = (
        "The noise is pseudorandom, drawn from HMAC-SHA256 keyed by the recorded seed, so the "
        "guarantee holds as long as HMAC-SHA256 behaves as a pseudorandom function."
    )
    if plan.selects:
        rests += (
            f" Choosing the cliques uses OpenDP's {plan.clique_method.upper()}, which OpenDP "
            "ships behind its contrib flag."
        )
    rests += (
        " The guarantee covers data that meets the contract (required columns hold a value, "
        "values lie in their declared levels and ranges, and each followed parent key names one "
        "row, except that a followed relationship out of a versioned table by its natural entity "
        "repeats its key by design; where the release publishes children per entity of such a "
        "table, or a statistic grouped through a link into it, an entity's versions must follow "
        "one parent row, refused as profile_release_entity_units otherwise); data that does not "
        "is refused, releases nothing, and the refusal is for the data owner (it names a table, "
        "a column and a row): a refusal is not covered by the guarantee."
    )
    say(rests, soft_wrap=True)
    shown = drawn.plan or plan
    for line in follow_references.report_lines(
        shown.references, below=follow_release.references_below_p3(shown, drawn.document)
    ):
        say(line, soft_wrap=True)
    for table in drawn.tables:
        if table.label in drawn.withheld_labels:
            continue  # nothing was written for it: the reason is under Not released
        place = f" ({table.table})" if table.table else ""
        if table.kind == "rank":
            first, second = table.columns
            say(
                f"  {_KIND[table.kind]} {table.definition} of {first} and {second}{place}: noise "
                f"scale {table.scale}, share rho {table.share}, row floor {table.row_floor}, "
                f"sensitivity {table.delta} for one unit",
                soft_wrap=True,
            )
            continue
        what = (
            table.label
            if table.kind in ("relationship", "link", "history", "query")
            else columns_text(table)
        )
        say(
            f"  {_KIND[table.kind]} {what}{place}: noise scale {table.scale}, share rho "
            f"{table.share}, squared L2 sensitivity {table.sensitivity} for one unit",
            soft_wrap=True,
        )
    for each in (drawn.plan or plan).tables:
        for line in unknown_values_notes(each.plan, each.table):
            say(line, soft_wrap=True)
    for line in query_notes(drawn.plan or plan, drawn):
        say(line, soft_wrap=True)
    if plan.selects:
        chosen: Dict[str, Any] = dict(drawn.cliques)
        listed = "; ".join(
            f"{name}: " + ", ".join(", ".join(clique) for clique in found)
            for name, found in chosen.items()
            if found
        )
        origin = (
            "from the release record" if rederived else f"chosen with {plan.clique_method.upper()}"
        )
        say(f"Cliques {origin}: {listed or 'none'}.", soft_wrap=True)
    say_not_released(say, plan, drawn)
    if rederived:
        say("Drawn again from the release record: the profile has the recorded digest.")
    say(f"Wrote {out} (readable by you alone; read it before you share it).", soft_wrap=True)
    if record_path is not None:
        say(f"Wrote the release record {record_path} (readable by you alone).", soft_wrap=True)
        say(
            "Keep the release record inside the data owner's boundary: the noise is drawn from "
            "a seeded randomness source recorded there, and with the record and the profile "
            "the noise can be taken off. Never reuse it for another release.",
            soft_wrap=True,
        )
    say("Pin it in the FLUX Simulation:")
    say(f"  profile: {{digest: {drawn.digest}}}", soft_wrap=True)
