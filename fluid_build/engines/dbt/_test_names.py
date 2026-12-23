# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A name for each dbt test whose own name another test of the project has.

dbt names a generic test ``<test>_<model>_<arguments>`` and writes every run of characters
outside ``[0-9a-zA-Z_]`` in an argument as one ``_``
(``dbt.parser.generic_test_builders.synthesize_generic_test_names``). So ``>= -90`` and ``<= 90``
on one column get one name, and so do ``not_null`` on ``orders.items_id`` and on
``orders_items.id``. The name is also the table of the test's stored failures: with
``store_failures`` on, dbt refuses a project that holds the same one twice.

The first test keeps the name dbt gives it, and each later one gets a ``name:`` of its own. A
name no other test has is never touched, because the stored failures and the run history of a
project are kept under it.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

#: Keys of a test's body dbt takes out before it builds the name (``TestBuilder.CONFIG_ARGS``,
#: and what it reads beside them).
_NOT_IN_NAME = frozenset(
    "alias arguments config database description enabled error_if fail_calc limit meta name "
    "schema severity sql_header store_failures store_failures_as tags warn_if where".split()
)
#: dbt cuts a name of this length or more, and puts a hash of the full name at its end.
_CUT_AT = 64
_UNSAFE = re.compile(r"[^0-9a-zA-Z_]+")


def _split(entry: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """``(test, body, arguments)`` of one entry, its arguments flat or under ``arguments:``."""
    if isinstance(entry, str):
        return entry, {}, {}
    ((test, raw),) = entry.items()
    body = dict(raw or {})
    given = {**body, **(body.get("arguments") or {})}
    return str(test), body, {k: v for k, v in given.items() if k not in _NOT_IN_NAME}


def _parts(value: Any) -> list[Any]:
    if isinstance(value, Mapping):
        return list(value.values())
    return list(value) if isinstance(value, (list, tuple)) else [value]


def dbt_test_name(entry: Any, model: str, column: str | None = None) -> str:
    """The full name dbt gives the test ``entry`` on ``model``, or the ``name:`` it carries."""
    test, body, arguments = _split(entry)
    if "name" in body:
        return str(body["name"])
    if column is not None:
        arguments["column_name"] = column
    texts = [_UNSAFE.sub("_", str(p)) for key in sorted(arguments) for p in _parts(arguments[key])]
    return f"{test.replace('.', '_')}_{model}_{'__'.join(texts)}"


def _compared(name: str) -> str:
    """``name`` as two names are compared: without case, as most warehouses compare a table's.
    A name dbt cuts ends in a hash of the text as written, so there case counts."""
    return name.casefold() if len(name) < _CUT_AT else name


def _own_name(entry: Any, model: str, column: str | None, full: str, taken: set[str]) -> str:
    """A name of at most 63 characters that starts like ``full`` and ends in a hash of the test,
    so it is the same whichever other test has the name ``full``."""
    test, _, arguments = _split(entry)
    what = json.dumps([model, column, test, arguments], sort_keys=True, default=str)
    start = _UNSAFE.sub("_", full)[:54]
    number = 0
    while True:
        seed = f"{what}{number or ''}"
        name = f"{start}_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}"
        if _compared(name) not in taken:
            return name
        number += 1


def _with_name(entry: Any, name: str) -> dict[str, Any]:
    test, body, _ = _split(entry)
    return {test: {"name": name, **body}}


def _target(model: Mapping[str, Any]) -> str:
    """The model as dbt writes it in a test's name: with its version, if it has one."""
    versions = model.get("versions")
    return f"{model['name']}_v{versions[0]['v']}" if versions else str(model["name"])


def _test_lists(
    models: Sequence[dict[str, Any]], tests_key: str
) -> Iterator[tuple[dict[str, Any], str, str | None]]:
    """``(owner, model, column)`` for every model and column that holds tests."""
    for model in models:
        target = _target(model)
        if model.get(tests_key):
            yield model, target, None
        for column in model.get("columns") or []:
            if column.get(tests_key):
                yield column, target, str(column["name"])


def name_clashing_tests(models: Sequence[Mapping[str, Any]], tests_key: str) -> list[Any]:
    """The ``models`` of a ``schema.yml``, ready to dump, with a ``name:`` on each test whose own
    name an earlier test, or a test that carries that name, has. ``models`` is not changed."""
    out = [
        {**m, **({"columns": [dict(c) for c in m["columns"]]} if m.get("columns") else {})}
        for m in models
    ]
    owners = list(_test_lists(out, tests_key))
    every = [
        (entry, _compared(dbt_test_name(entry, model, column)))
        for owner, model, column in owners
        for entry in owner[tests_key]
    ]
    taken = {name for _, name in every}
    used = {name for entry, name in every if "name" in _split(entry)[1]}
    for owner, model, column in owners:
        tests = []
        for entry in owner[tests_key]:
            full = dbt_test_name(entry, model, column)
            if "name" not in _split(entry)[1]:
                if _compared(full) in used:
                    name = _own_name(entry, model, column, full, taken)
                    taken.add(_compared(name))
                    entry = _with_name(entry, name)
                used.add(_compared(full))
            tests.append(entry)
        owner[tests_key] = tests
    return out
