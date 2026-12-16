# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract text in a Dataform SQLX file, as text: never as JavaScript Dataform would run.

Dataform evaluates a SQLX file when a project compiles. The ``config { ... }`` block becomes
JavaScript source in the compiled module, and a ``${ ... }`` in the SQL below it is a
JavaScript expression (inside a ``--`` or ``/* */`` comment it is not, but a line break ends
a ``--`` comment). Every piece of contract text the engine writes into a SQLX file goes
through this module:

- :func:`js_string` writes free text (the dataset, a description) as one JavaScript string
  literal, which JavaScript reads back as the same text;
- :func:`sqlx_name` returns a name (an expose id, a column name, a stage name) as written
  when it can sit in a file path, a ``--`` comment or a column list, and refuses one that
  holds a quote, a backtick, a backslash, a brace, a dollar sign or a control character
  (:class:`UnsafeSqlxName`);
- :func:`sql_identifier` writes a checked column name for the SELECT list and the assertion
  options, which Dataform puts into its queries as written: bare when it is one plain
  identifier (letters, digits and underscores), else in backticks, so a ``;`` or a ``)`` in
  it cannot end the select;
- :func:`js_key` writes a column name as a config key: bare when it is a plain ASCII
  identifier, else as a string literal.

``json.dumps`` is a JavaScript string literal because JSON is a subset of ECMAScript since
ES2019 (https://v8.dev/features/subsume-json). Its default ASCII escapes also keep U+2028 and
U+2029, which older engines read as line ends, out of the file.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: What opens or closes a string, a template, a comment or a ``${ ... }`` in a SQLX file, every
#: control character, and the line separators JavaScript counts as line ends.
_NAME_BREAKERS = re.compile(
    r"""['"`\\${}\x00-\x1f\x7f\x85\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}]"""
)
_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PLAIN_COLUMN = re.compile(r"[^\W\d]\w*")


class UnsafeSqlxName(ValueError):
    """A contract name Dataform would read as JavaScript where the engine writes it."""


def sqlx_name(value: Any, what: str) -> str:
    """``value`` as a name, refused (:class:`UnsafeSqlxName`) when it holds a quote, a
    backtick, a backslash, a brace, a dollar sign or a control character."""
    text = str(value)
    found = _NAME_BREAKERS.search(text)
    if found is None:
        return text
    raise UnsafeSqlxName(
        f"{what} {text!r} cannot be written into a SQLX file, it holds {found.group()!r}: "
        "Dataform runs the config block and ${...} as JavaScript when it compiles, so a name "
        "must hold no quote, backtick, backslash, brace, dollar sign or control character"
    )


def sql_identifier(name: str) -> str:
    """A name, already checked by :func:`sqlx_name`, as an identifier in the SELECT list and the
    assertion options (Dataform puts those into its queries as written): as it is when it is one
    plain identifier, else in backticks. :func:`sqlx_name` refuses a backtick and a backslash, so
    nothing in a name can close the quotes."""
    return name if _PLAIN_COLUMN.fullmatch(name) else f"`{name}`"


def js_string(value: Any) -> str:
    """``value`` as one JavaScript string literal of its text."""
    return json.dumps(str(value))


def js_key(name: str) -> str:
    """``name`` as an object key: bare when it is a plain identifier, else a string literal."""
    return name if _PLAIN_KEY.fullmatch(name) else js_string(name)
