# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``orchestration.tasks`` entries the Snowflake planner turns into Snowflake tasks.

A Snowflake product's planner reads each ``orchestration.tasks`` entry that has a ``name`` and
``sql`` as a Snowflake task (``sf.task.ensure``), created in the database and schema of the run's
Snowflake settings, and the emitter writes it as a ``snowflake_task``. Three cases used to pass
``fluid validate`` and then do something else than the entry says:

* an entry with ``sql`` and an Airflow ``operator`` (or its successor ``type``): the planner
  made a Snowflake task of it and the Airflow export read it as an operator, two tasks for one
  entry;
* a schedule the emitter did not understand (``1 HOUR``): written through as a cron expression,
  which Snowflake refuses at apply;
* a run with no Snowflake database or schema: the emitter dropped the task, with no message.

:func:`task_findings` refuses the first two at ``fluid validate`` and in the emitter;
:func:`schedule_block` is the one reading of a schedule; :func:`placement_refusal` is the
emitter's refusal of the third. The entry's keys stay as they are: no key is added, and the
task's database and schema still come from the run's settings, not from an expose.
"""

from __future__ import annotations

import functools
import os
import re
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..._errors import spell
from ...util.env_templates import ENV_TEMPLATE_RE
from ..base import UnsupportedBindingError

#: ``<n> MINUTE[S]`` and ``<n> HOUR[S]``, as Snowflake writes an interval schedule.
_INTERVAL_RE = re.compile(r"^\s*(\d{1,9})\s*(MINUTE|HOUR)S?\s*$", re.IGNORECASE)

#: ``<n> SECOND[S]``: Snowflake reads it, but the schedule forge writes is in minutes or a cron
#: expression, so it is refused.
_SECONDS_RE = re.compile(r"^\s*\d{1,9}\s*SECONDS?\s*$", re.IGNORECASE)

#: An optional ``USING CRON`` before a cron expression.
_USING_CRON_RE = re.compile(r"^\s*USING\s+CRON\s+", re.IGNORECASE)

#: The cron field names, in order.
_FIELD_NAMES = ("minute", "hour", "day of month", "month", "day of week")

#: A time zone's shape, for a machine with no time zone database: ``UTC``, ``Europe/Zurich``,
#: ``America/Argentina/Buenos_Aires``, ``Etc/GMT+5``.
_TIME_ZONE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}")

#: The longest interval Snowflake schedules a task at (``SCHEDULE = '11521 MINUTE'`` is
#: refused with error 091440, measured).
MAX_MINUTES = 11520

ACCEPTED_FORMS = (
    "'<n> MINUTE[S]' or '<n> HOUR[S]' (at most 11520 minutes), or a cron expression of five "
    "fields and a time zone, with or without USING CRON ('0 9 * * MON-FRI Europe/Zurich')"
)

_KIND = "snowflake-task"


def _refusal(message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(_KIND, message, tuple(remediation))


@functools.lru_cache(maxsize=1)
def _time_zones() -> frozenset:
    """The IANA time zone names this machine knows, or an empty set when it has none. Read
    once: the list is a walk of the time zone database."""
    try:
        import zoneinfo

        return frozenset(zoneinfo.available_timezones())
    except Exception:  # noqa: BLE001 - no time zone database: the shape is checked instead
        return frozenset()


def _time_zone_problem(name: str) -> Optional[str]:
    """``None`` for a time zone Snowflake reads. Snowflake matches the name exactly as IANA
    spells it (``europe/zurich`` is refused, measured), as :mod:`zoneinfo` does."""
    known = _time_zones()
    shown = repr(name[:40])
    if known:
        if name in known:
            return None
        return f"{shown} is not a time zone name (IANA, spelled as in Europe/Zurich or UTC)"
    if _TIME_ZONE_RE.fullmatch(name):
        return None
    return f"{shown} is not a time zone name"


#: ``<weekday>L``, the last such weekday of the month (``5L``), which Snowflake takes in the day
#: of week (measured) and the Airflow grammar does not.
_LAST_WEEKDAY_RE = re.compile(r"[0-6]L", re.IGNORECASE)

#: The most days each month has (February in a leap year).
_MONTH_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _value(token: str, index: int) -> Optional[int]:
    """A cron field's number or name as its number, else ``None``."""
    from fluid_build.schedulers.airflow.fluid_apply import _CRON_FIELDS

    if token.isdigit():
        return int(token)
    return _CRON_FIELDS[index][3].get(token.lower())


def _values(field: str, index: int) -> Optional[set]:
    """Every number a field names (lists, ranges, steps, ``*``), or ``None`` for a field with
    ``L`` or anything else this does not expand."""
    from fluid_build.schedulers.airflow.fluid_apply import _CRON_FIELDS

    low, high = _CRON_FIELDS[index][1], _CRON_FIELDS[index][2]
    found: set = set()
    for element in field.split(","):
        base, _, step = element.partition("/")
        if base == "*":
            first, last = low, high
        else:
            start, dash, end = base.partition("-")
            first = _value(start, index)
            last = _value(end, index) if dash else (high if step else first)
            if first is None or last is None:
                return None
        found.update(range(first, last + 1, int(step) if step.isdigit() else 1))
    return found


def _cron_field_ok(field: str, index: int) -> bool:
    """One field of a Snowflake cron expression: the five-field grammar the Airflow renderer
    checks (``schedulers/airflow/fluid_apply.py``: ranges, month and weekday names, ``*``, lists,
    ranges, steps, ``L`` in the day of month), less what Snowflake refuses and plus what it
    takes (measured): no ``?``, no ``DAY#n``, no weekday 7, no range that runs backwards
    (``5-1``); ``<weekday>L`` in the day of week."""
    from fluid_build.schedulers.airflow.fluid_apply import _cron_field_ok as airflow_field_ok

    weekday = index == len(_FIELD_NAMES) - 1
    if weekday and _LAST_WEEKDAY_RE.fullmatch(field):
        return True
    if "?" in field or "#" in field or not airflow_field_ok(field, index):
        return False
    for element in field.split(","):
        start, dash, end = element.partition("/")[0].partition("-")
        first, last = _value(start, index), _value(end, index) if dash else None
        if first is not None and last is not None and first > last:
            return False
        if weekday and 7 in (first, last):
            return False
    return True


def _no_day_problem(fields: List[str]) -> Optional[str]:
    """Why the days of month and the months of a cron expression name no date (``31 2``, which
    Snowflake refuses, measured), else ``None``. Judged only when the day of week is ``*``."""
    if fields[4] != "*":
        return None
    days, months = _values(fields[2], 2), _values(fields[3], 3)
    if not days or not months:
        return None
    if min(days) > max(_MONTH_DAYS[month - 1] for month in months):
        return f"day of month {fields[2]!r} is in none of the months {fields[3]!r}"
    return None


def schedule_block(raw: Any) -> Dict[str, Any]:
    """The ``snowflake_task.schedule`` block for a task's ``schedule``: ``{"minutes": n}`` for
    ``<n> MINUTE[S]`` or ``<n> HOUR[S]`` (n hours is n * 60 minutes), ``{"using_cron": "<five
    fields> <time zone>"}`` for a cron expression (the provider writes ``USING CRON`` itself).

    A :class:`ValueError` saying why for anything else: Snowflake would refuse it at apply, or
    (``<n> SECONDS``) it is in neither form forge writes, minutes or a cron expression.
    """
    if not isinstance(raw, str):
        raise ValueError(f"it is not text ({type(raw).__name__})")
    text = raw.strip()
    if _SECONDS_RE.fullmatch(text):
        raise ValueError(
            f"{text!r} is a schedule in seconds, which the task schedule forge writes (minutes or "
            "a cron expression) cannot hold"
        )
    interval = _INTERVAL_RE.fullmatch(text)
    if interval:
        count, unit = int(interval.group(1)), interval.group(2).upper()
        minutes = count * 60 if unit == "HOUR" else count
        if not 1 <= minutes <= MAX_MINUTES:
            raise ValueError(f"{text!r} is {minutes} minutes; Snowflake takes 1 to {MAX_MINUTES}")
        return {"minutes": minutes}
    expression = _USING_CRON_RE.sub("", text, count=1)
    parts = expression.split()
    if len(parts) != 6:
        raise ValueError(
            f"{text[:80]!r} is not '<n> MINUTE[S]', '<n> HOUR[S]' or a cron expression of five "
            "fields and a time zone"
        )
    *fields, zone = parts
    for index, field in enumerate(fields):
        if not _cron_field_ok(field, index):
            raise ValueError(
                f"{field[:20]!r} is not a valid {_FIELD_NAMES[index]} field for Snowflake "
                "(values in range, names, *, lists, ranges and steps; L in the day of month, "
                "<weekday>L in the day of week)"
            )
    problem = _no_day_problem(fields) or _time_zone_problem(zone)
    if problem:
        raise ValueError(problem)
    if _LAST_WEEKDAY_RE.fullmatch(fields[4]):
        fields[4] = fields[4].upper()  # written as measured: ``5L``
    return {"using_cron": " ".join([*fields, zone])}


def _runs_on_snowflake(contract: Mapping[str, Any]) -> bool:
    """The planner that reads ``orchestration.tasks`` is Snowflake's: the contract's provider
    resolves to Snowflake, read in the order ``fluid apply`` reads it (the first expose that
    names a platform, else a top-level binding, else a build's runtime platform, else
    ``FLUID_PROVIDER``)."""
    from ..provider_match import canonical_cloud

    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        platform = binding.get("platform") if isinstance(binding, Mapping) else None
        if platform:
            return canonical_cloud(platform) == "snowflake"
    top = contract.get("binding")
    if isinstance(top, Mapping) and top.get("platform"):
        return canonical_cloud(top.get("platform")) == "snowflake"
    for build in contract.get("builds") or []:
        execution = build.get("execution") if isinstance(build, Mapping) else None
        runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
        platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
        if platform:
            return canonical_cloud(platform) == "snowflake"
    return canonical_cloud(os.environ.get("FLUID_PROVIDER") or "") == "snowflake"


def task_label(name: Any) -> str:
    """``orchestration.tasks[<name>]``, as a message names an entry. The name is contract text,
    shown as typed errors show it (:func:`fluid_build._errors.spell`): redacted, and each
    character a terminal would not show as written spelled. A line break is spelled too
    (``\\n``), so the label stays on the line of the message that names it."""
    return "orchestration.tasks[" + "\\n".join(spell(name, "").split("\n")) + "]"


def _entries(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """``(label, entry)`` for each ``orchestration.tasks`` mapping."""
    orchestration = contract.get("orchestration")
    tasks = orchestration.get("tasks") if isinstance(orchestration, Mapping) else None
    for index, entry in enumerate(tasks if isinstance(tasks, list) else []):
        if isinstance(entry, Mapping):
            name = entry.get("name")
            yield task_label(index if not name else name), entry


def _kind(value: Any) -> str:
    """What a value is, as a message says it: ``empty`` for null, else its type."""
    return "empty" if value is None else f"a {type(value).__name__}"


def _shape_findings(contract: Mapping[str, Any]) -> List[UnsupportedBindingError]:
    """An ``orchestration`` that is not a mapping, ``orchestration.tasks`` that is not a list, and
    a task entry that is not a mapping: the Snowflake planner stops on each, and the run then
    plans none of the product's tasks, views or streams."""
    if "orchestration" not in contract:
        return []
    orchestration = contract.get("orchestration")
    if not isinstance(orchestration, Mapping):
        return [
            _refusal(
                f"orchestration is {_kind(orchestration)}, not a mapping, so the "
                "Snowflake planner cannot read it.",
                "Write orchestration as a mapping, or remove it.",
            )
        ]
    if "tasks" not in orchestration:
        return []
    tasks = orchestration.get("tasks")
    if not isinstance(tasks, list):
        return [
            _refusal(
                f"orchestration.tasks is {_kind(tasks)}, not a list, so the Snowflake "
                "planner cannot read it.",
                "Write orchestration.tasks as a list of entries, or remove it.",
            )
        ]
    return [
        _refusal(
            f"orchestration.tasks[{index}] is {_kind(entry)}, not a mapping, so the "
            "Snowflake planner cannot read the task list.",
            "Write each entry as a mapping (name, sql, schedule), or remove it.",
        )
        for index, entry in enumerate(tasks)
        if not isinstance(entry, Mapping)
    ]


def task_findings(
    contract: Mapping[str, Any], *, on_snowflake: Optional[bool] = None
) -> List[UnsupportedBindingError]:
    """The refusals for the ``orchestration.tasks`` of a Snowflake product: a shape the planner
    cannot read (:func:`_shape_findings`); ``sql`` with no ``name``, which the planner skips;
    ``sql`` beside an Airflow ``operator`` or ``type``; and a schedule :func:`schedule_block`
    does not read. ``[]`` for a product on another platform, whose tasks the Snowflake planner
    never reads. ``on_snowflake=True`` is the emitter's: the Snowflake plugin was chosen.

    ``fluid validate`` reads the contract as written, so a schedule that still holds a
    ``{{ env.NAME }}`` is left to the emitter, which reads it filled in and refuses one that is
    wrong or was not filled in."""
    if not (_runs_on_snowflake(contract) if on_snowflake is None else on_snowflake):
        return []
    refusals = _shape_findings(contract)
    for label, entry in _entries(contract):
        if entry.get("sql") in (None, ""):
            continue
        if not entry.get("name"):
            refusals.append(
                _refusal(
                    f"{label} has sql but no name, so no Snowflake task is made of it.",
                    "Give the entry a name, or remove it.",
                )
            )
            continue
        operator = next((k for k in ("operator", "type") if entry.get(k) not in (None, "")), None)
        if operator:
            refusals.append(
                _refusal(
                    f"{label} has sql and an Airflow {operator}: the Snowflake planner makes a "
                    f"Snowflake task of its sql, and the Airflow export reads the {operator}, "
                    "so one entry would be two tasks.",
                    f"Keep sql (a Snowflake task) or the {operator} (an Airflow task), not both; "
                    "split the entry in two to have both.",
                )
            )
            continue
        schedule = entry.get("schedule")
        if schedule in (None, ""):
            continue
        held = isinstance(schedule, str) and ENV_TEMPLATE_RE.search(schedule)
        if on_snowflake is None and held:
            continue
        try:
            schedule_block(schedule)
        except ValueError as exc:
            refusals.append(
                _refusal(
                    f"{label}.schedule: {exc}. A Snowflake task here is scheduled by "
                    f"{ACCEPTED_FORMS}.",
                    "Write the schedule in one of those forms.",
                )
            )
    return refusals


def placement_refusal(action: Mapping[str, Any]) -> Optional[UnsupportedBindingError]:
    """The refusal of a planned Snowflake task with no database or schema to be created in, or
    ``None``. The planner takes both from the run's Snowflake settings; with either unset the
    task used to be left out of the module without a word."""
    if action.get("database") and action.get("schema"):
        return None
    missing = " and ".join(
        word
        for word, key in (("database", "database"), ("schema", "schema"))
        if not action.get(key)
    )
    return _refusal(
        f"{task_label(action.get('name'))} has no {missing} to be created in: a "
        "Snowflake task is created in the database and schema of the run's Snowflake settings, "
        f"and the {missing} {'is' if ' and ' not in missing else 'are'} not set.",
        "Set the run's Snowflake database and schema (SNOWFLAKE_DATABASE and SNOWFLAKE_SCHEMA, "
        "or the connection profile), or remove the entry.",
    )


__all__ = [
    "ACCEPTED_FORMS",
    "MAX_MINUTES",
    "placement_refusal",
    "schedule_block",
    "task_findings",
]
