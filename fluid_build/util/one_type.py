# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether the text of a column type reads as ONE data type.

FLUID 0.8.0 takes any text as a column type, so that each platform keeps its own names, and
says that a tool which writes it into a statement reads it as a type first. A type here is a
name (a word, one of the names of several words the warehouses have, or a quoted or dotted
name of a user's own type), its parameters or nested parts in brackets that close, the few
words that go with a name (``with time zone``, ``unsigned``, an interval's units) and ``[]``.
Nothing follows it: no ``;``, no comment, no second column, no clause. A quote closes, and a
backslash never stands before a quote, so a warehouse that reads it as an escape sees the
same text as one that does not. A name in backticks holds only letters, digits, ``_``, ``.``,
``-`` and spaces: most warehouses have no backtick quote, and read what stands between two as
the statement's own text.

The text is never changed. The module imports nothing from ``fluid_build``.
"""

from __future__ import annotations

import re
from typing import List, NamedTuple

#: A body of a quoted text: no control character, its quote doubled, and no backslash before
#: a quote. The alternatives start with different characters, or end the text one quote early.
_BODY = r"(?:[^{q}\\\x00-\x1f\x7f-\x9f]|{q}{q}|\\[^{q}\x00-\x1f\x7f-\x9f])*"
_TOKEN = re.compile(
    r"(?P<space>[ \t\r\n]+)"
    rf"|(?P<string>'{_BODY.format(q=chr(39))}')"
    rf'|(?P<quoted>"{_BODY.format(q=chr(34))}"|`(?:[\w .]|-(?!-))*`)'
    r"|(?P<word>[^\W\d]\w*)"
    r"|(?P<number>\d\w*)"
    r"|(?P<mark>-(?!-)|[()<>\[\],:.=])"
)

#: The names of several words.
_PHRASES = tuple(
    tuple(phrase.split())
    for phrase in (
        "national character large object",
        "national character varying",
        "national char varying",
        "character large object",
        "binary large object",
        "char large object",
        "national character",
        "character varying",
        "double precision",
        "binary varying",
        "nchar varying",
        "char varying",
        "bit varying",
        "national char",
        "long varbinary",
        "long varchar",
    )
)
#: Words that start a clause of a column, never a type.
_CLAUSE_WORDS = frozenset(
    "as check collate comment constraint default generated not null primary references "
    "select unique".split()
)
#: Types whose parts are types (or a length), and types whose parts are fields.
_CONTAINERS = frozenset("array list lowcardinality map multiset nullable range set vector".split())
_RECORDS = frozenset("nested object record row struct tuple union uniontype".split())
_ENUMS = frozenset({"enum", "enum8", "enum16"})
_INTERVAL_UNITS = frozenset(
    "year quarter month week day hour minute second millisecond microsecond nanosecond".split()
)
_MODIFIERS = frozenset({"unsigned", "signed", "zerofill", "array"})
#: A type nests no deeper than this.
_MAX_DEPTH = 32


class NotOneType(ValueError):
    """A text that does not read as one data type."""


class _Token(NamedTuple):
    kind: str
    text: str


_END = _Token("end", "")


def _tokens(text: str) -> List[_Token]:
    found: List[_Token] = []
    at = 0
    while at < len(text):
        match = _TOKEN.match(text, at)
        if match is None:
            raise NotOneType(text)
        at = match.end()
        kind = str(match.lastgroup)
        if kind != "space":
            found.append(_Token(kind, match.group().lower() if kind == "word" else match.group()))
    return found


class _Reader:
    """One pass over the tokens of a text. Every method takes what it reads, or raises."""

    def __init__(self, tokens: List[_Token]) -> None:
        self.tokens = tokens
        self.at = 0

    def peek(self, ahead: int = 0) -> _Token:
        at = self.at + ahead
        return self.tokens[at] if at < len(self.tokens) else _END

    def take(self, text: str = "") -> _Token:
        token = self.peek()
        if token is _END or (text and token.text != text):
            raise NotOneType(text)
        self.at += 1
        return token

    def skip(self, text: str) -> bool:
        """Take the next token when it is ``text``."""
        if self.peek().text != text:
            return False
        self.at += 1
        return True

    def type(self, depth: int = 0) -> None:
        if depth > _MAX_DEPTH:
            raise NotOneType("too deep")
        name = self.name()
        parameters = self.peek().text == "("
        if parameters:
            self.parameters(name, depth)
        elif self.peek().text == "<":
            self.angle(name, depth)
        self.tail(name)
        if not parameters and self.peek().text == "(":  # ``timestamp with time zone (6)``
            self.parameters(name, depth)
        while self.peek().text in _MODIFIERS:
            self.take()
        while self.skip("["):
            if self.peek().kind == "number":
                self.take()
            self.take("]")

    def name(self) -> str:
        token = self.take()
        if token.kind not in ("word", "quoted"):
            raise NotOneType(token.text)
        if self.peek().text == ".":
            while self.skip("."):
                if self.take().kind not in ("word", "quoted"):
                    raise NotOneType(".")
            return ""
        if token.kind == "quoted":
            return ""
        if token.text in _CLAUSE_WORDS:
            raise NotOneType(token.text)
        for phrase in _PHRASES:
            if phrase[0] == token.text and all(
                self.peek(i).text == word for i, word in enumerate(phrase[1:])
            ):
                self.at += len(phrase) - 1
                return " ".join(phrase)
        return token.text

    def tail(self, name: str) -> None:
        if name in ("timestamp", "time") and self.peek().text in ("with", "without"):
            self.take()
            self.skip("local")
            self.take("time")
            self.take("zone")
        elif name == "interval" and self.peek().text in _INTERVAL_UNITS:
            self.unit()
            if self.skip("to"):
                self.unit()

    def unit(self) -> None:
        if self.take().text not in _INTERVAL_UNITS:
            raise NotOneType("unit")
        if self.skip("("):
            self.number()
            self.take(")")

    def number(self) -> None:
        self.skip("-")
        if self.take().kind != "number":
            raise NotOneType("number")

    def parameters(self, name: str, depth: int) -> None:
        self.take("(")
        if self.skip(")"):
            return
        while True:
            if name in _ENUMS:
                self.level()
            elif name in _RECORDS:
                self.field(depth)
            elif name in _CONTAINERS:
                self.part(depth)
            else:
                self.literal()
            if not self.skip(","):
                break
        self.take(")")

    def angle(self, name: str, depth: int) -> None:
        if name not in _CONTAINERS and name not in _RECORDS:
            raise NotOneType("<")
        self.take("<")
        if self.skip(">"):
            return
        while True:
            if self.peek().kind == "number":
                self.take()
            else:
                self.field(depth)
            if not self.skip(","):
                break
        self.take(">")

    def part(self, depth: int) -> None:
        """A part of a container: a type, which may be ``NOT NULL`` (``array(number not null)``
        on Snowflake), or a length (``vector(float, 768)``)."""
        if self.peek().kind == "number":
            self.take()
            return
        self.type(depth + 1)
        if self.skip("not"):
            self.take("null")

    def field(self, depth: int) -> None:
        """A field of a record, with its name or without one, or a part of a container."""
        first, second = self.peek(), self.peek(1)
        if second.text == ":" and first.kind in ("word", "quoted", "number"):
            self.at += 2
        elif (
            first.kind in ("word", "quoted")
            and second.kind in ("word", "quoted")
            and not any(phrase[:2] == (first.text, second.text) for phrase in _PHRASES)
        ):
            self.at += 1
        self.type(depth + 1)
        if self.skip("not"):
            self.take("null")
        if self.skip("comment") and self.take().kind != "string":
            raise NotOneType("comment")

    def literal(self) -> None:
        """A parameter of a scalar type: a length, a text, or one word (``max``, ``point``)."""
        token = self.peek()
        if token.kind in ("string", "word"):
            self.take()
            return
        self.number()
        if self.peek().text in ("byte", "char"):
            self.take()

    def level(self) -> None:
        """A level of an enum: a text, or words as FLUID 0.7 writes them; it may be empty."""
        if self.peek().kind == "string":
            self.take()
            if self.skip("="):
                self.number()
            return
        while self.peek().kind in ("word", "number") or self.peek().text == "-":
            self.take()


def is_one_type(text: object) -> bool:
    """Whether ``text`` reads as one data type."""
    if not isinstance(text, str):
        return False
    try:
        reader = _Reader(_tokens(text))
        reader.type()
    except NotOneType:
        return False
    return reader.peek() is _END


def shortened(text: object) -> str:
    """``text`` as a message may quote it: one line, and not a long one."""
    said = str(text)
    return repr(said) if len(said) <= 60 else repr(said[:60]) + "..."


def read_column_type(text: object, column: str) -> str:
    """``text``, unchanged, when it reads as one data type.

    Raises:
        NotOneType: naming ``column``, for any other text.
    """
    if not is_one_type(text):
        raise NotOneType(
            f"the type of column {shortened(column)} does not read as one data type: "
            f"{shortened(text)}"
        )
    return str(text)
