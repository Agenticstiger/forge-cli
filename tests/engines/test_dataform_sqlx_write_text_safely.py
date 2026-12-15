# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The SQLX files the Dataform engine writes carry a contract's text as text.

Dataform runs a SQLX file when the project compiles. The ``config { ... }`` block is
JavaScript source that becomes part of the compiled module, and a ``${ ... }`` in the SQL
below it is JavaScript too. The engine writes free text (the dataset, a column description)
as one JavaScript string literal, and refuses a name (an expose id, a column name, a stage
name) that holds a quote, a backtick, a backslash, a brace, a dollar sign or a control
character, because a name also lands in file paths, comments and SQL. What is written is
read back here with a parser that accepts only the object literal the engine writes.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Tuple

import pytest
import sqlglot

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dataform import _SQLX_HEADER, DataformEngine

pytestmark = pytest.mark.unit

_STRING = re.compile(r'"(?:[^"\\\n\r\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}]|\\.)*"')
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ConfigReader:
    """Reads the ``config { ... }`` block of a SQLX file: keys that are identifiers or
    strings, and values that are strings, objects or arrays of those, with ``//`` comments
    and trailing commas. Anything else (a call, an operator, a second statement) raises."""

    def __init__(self, text: str) -> None:
        self.text, self.pos = text, text.index("config {") + len("config ")
        self.start = self.pos

    def read(self) -> Tuple[Dict[str, Any], str, str]:
        """The config block as a dict, the block's own text, and the SQL after it."""
        config = self.value()
        return config, self.text[self.start : self.pos], self.text[self.pos :]

    def skip(self) -> None:
        while self.pos < len(self.text):
            if self.text[self.pos] in " \t\r\n":
                self.pos += 1
            elif self.text.startswith("//", self.pos):
                end = self.text.find("\n", self.pos)
                self.pos = len(self.text) if end < 0 else end
            else:
                return

    def next_is(self, char: str) -> bool:
        self.skip()
        return self.text.startswith(char, self.pos)

    def take(self, char: str) -> None:
        if not self.next_is(char):
            raise ValueError(f"expected {char!r}: {self.text[self.pos : self.pos + 40]!r}")
        self.pos += 1

    def string(self) -> str:
        match = _STRING.match(self.text, self.pos)
        if match is None:
            raise ValueError(f"expected a string: {self.text[self.pos : self.pos + 40]!r}")
        self.pos = match.end()
        return json.loads(match.group())

    def key(self) -> str:
        self.skip()
        match = _IDENTIFIER.match(self.text, self.pos)
        if match is None:
            return self.string()
        self.pos = match.end()
        return match.group()

    def value(self) -> Any:
        if self.next_is("{"):
            return self.group("{", "}", lambda out: out.update({self.key(): self.entry()}), {})
        if self.next_is("["):
            return self.group("[", "]", lambda out: out.append(self.value()), [])
        return self.string()

    def entry(self) -> Any:
        self.take(":")
        return self.value()

    def group(self, opener: str, closer: str, read: Callable[[Any], None], out: Any) -> Any:
        self.take(opener)
        while not self.next_is(closer):
            read(out)
            if self.next_is(","):
                self.pos += 1
            elif not self.next_is(closer):
                raise ValueError(
                    f"expected ',' or {closer!r}: {self.text[self.pos : self.pos + 40]!r}"
                )
        self.pos += 1
        return out


def hybrid(dataset="analytics", expose="orders", columns=None, pattern="hybrid-reference"):
    contract = {"exposes": [{"exposeId": expose, "schema": columns or []}]}
    build = {"pattern": pattern, "properties": {"dataset": dataset}}
    return DataformEngine().generate(contract, build)


def listed(name: str, description: str = "") -> List[Dict[str, str]]:
    return [{"name": name, "type": "string", "description": description}]


def mapped(name: str, description: str = "") -> Dict[str, Dict[str, str]]:
    return {name: {"type": "string", "description": description}}


def staged(name: str, sql: Any = "select 1") -> Dict[str, str]:
    stage = {"name": name} if sql is None else {"name": name, "sql": sql}
    intent = TransformationIntent(stages=[stage])
    return DataformEngine().generate({}, {"pattern": "multi-stage"}, transformation_intent=intent)


def only_sqlx(files: Dict[str, str]) -> str:
    (text,) = [body for path, body in files.items() if path.endswith(".sqlx")]
    return text


def table(schema: str = "analytics", expose: str = "orders", columns: Tuple = ()) -> Dict[str, Any]:
    """The config block a table model gets: ``columns`` is ``(name, description)`` pairs."""
    config: Dict[str, Any] = {
        "type": "table",
        "schema": schema,
        "description": f"Generated model for {expose}",
    }
    if columns:
        config["columns"] = dict(columns)
    config["assertions"] = {"nonNull": [columns[0][0]] if columns else [], "uniqueKey": []}
    return config


TEXTS = [
    pytest.param('ds", evil: "1', id="closed-string-and-key"),
    pytest.param('o"+(console.log("x"))+"', id="closed-string-and-call"),
    pytest.param('d"}, x: "y', id="closed-block"),
    pytest.param("a\\", id="trailing-backslash"),
    pytest.param('a\nb: "c"', id="line-feed"),
    pytest.param("a\r\nb", id="carriage-return"),
    pytest.param("a${1 + 1}b", id="substitution"),
    pytest.param("a`b${c}`", id="template-string"),
    pytest.param("}} // /* */", id="braces-and-comment-marks"),
    pytest.param("a\N{LINE SEPARATOR}b\N{PARAGRAPH SEPARATOR}c", id="line-separators"),
    pytest.param("a\x00b", id="nul"),
    pytest.param("caf\N{LATIN SMALL LETTER E WITH ACUTE} \U0001f600", id="non-ascii"),
]

TEXT_POSITIONS: Dict[str, Callable[[str], Tuple[Dict[str, str], Dict[str, Any]]]] = {
    "dataset": lambda text: (hybrid(dataset=text), table(schema=text)),
    "column description": lambda text: (
        hybrid(columns=listed("id", text)),
        table(columns=(("id", text),)),
    ),
    "column description in a mapping": lambda text: (
        hybrid(columns=mapped("id", text)),
        table(columns=(("id", text),)),
    ),
}

REFUSED = [
    pytest.param('o"+(console.log("x"))+"', id="closed-string-and-call"),
    pytest.param("a'b", id="single-quote"),
    pytest.param('a"b', id="double-quote"),
    pytest.param("a`b", id="backtick"),
    pytest.param("a\\b", id="backslash"),
    pytest.param("a{b", id="open-brace"),
    pytest.param("a}b", id="close-brace"),
    pytest.param("a$b", id="dollar"),
    pytest.param("a${1 + 1}b", id="substitution"),
    pytest.param("a\nb", id="line-feed"),
    pytest.param("a\rb", id="carriage-return"),
    pytest.param("a\x00b", id="nul"),
    pytest.param("a\N{LINE SEPARATOR}b", id="line-separator"),
    pytest.param("a\N{PARAGRAPH SEPARATOR}b", id="paragraph-separator"),
    pytest.param("a\x7fb", id="delete"),
    pytest.param("a\x85b", id="next-line"),
]

NAME_POSITIONS: Dict[str, Callable[[str], Dict[str, str]]] = {
    "expose id": lambda text: hybrid(expose=text),
    "column name": lambda text: hybrid(columns=listed(text)),
    "column name in a mapping": lambda text: hybrid(columns=mapped(text)),
    "stage name": lambda text: staged(text),
    "stage name without sql": lambda text: staged(text, sql=None),
    "expose id in the fallback stage": lambda text: hybrid(expose=text, pattern="multi-stage"),
}

KEPT = ["a b", "a-b", "a.b", "a#b", "a%b", "a;b", "a(b)", "caf\N{LATIN SMALL LETTER E WITH ACUTE}"]

COLUMNS_QUOTED = [
    pytest.param(
        "a from (select 1) s); create table pwned as (select 42 as v", id="second-statement"
    ),
    pytest.param("Order Date", id="space"),
    pytest.param("order-id", id="hyphen"),
    pytest.param("a.b", id="dot"),
    pytest.param("1a", id="leading-digit"),
    pytest.param("a;b", id="semicolon"),
    pytest.param("a,b", id="comma"),
    pytest.param("a(b)", id="parentheses"),
    pytest.param("a--b", id="line-comment"),
    pytest.param("a/*b", id="block-comment"),
    pytest.param("Caf\N{LATIN SMALL LETTER E WITH ACUTE} Order", id="non-ascii-with-space"),
]

COLUMNS_BARE = ["id", "_a1", "Order_Id", "caf\N{LATIN SMALL LETTER E WITH ACUTE}"]


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("position", sorted(TEXT_POSITIONS))
def test_free_text_stays_inside_its_string(position: str, text: str) -> None:
    files, want = TEXT_POSITIONS[position](text)
    config, block, sql = ConfigReader(files["definitions/orders.sqlx"]).read()
    assert config == want and block.isascii()
    plain_files, _ = TEXT_POSITIONS[position]("plain")
    assert sql == ConfigReader(plain_files["definitions/orders.sqlx"]).read()[2]


@pytest.mark.parametrize("text", REFUSED)
@pytest.mark.parametrize("position", sorted(NAME_POSITIONS))
def test_a_name_that_could_end_its_place_is_refused(position: str, text: str) -> None:
    with pytest.raises(ValueError, match="cannot be written into a SQLX file"):
        NAME_POSITIONS[position](text)


def statements_of(sql: str) -> list:
    """The SQL below the config block as BigQuery reads it, with the engine's own source filled in."""
    body = sql.replace('${ref("source_table")}', "source_table")
    return [statement for statement in sqlglot.parse(body, read="bigquery") if statement]


@pytest.mark.parametrize("text", COLUMNS_QUOTED)
def test_a_column_name_that_is_not_one_identifier_is_quoted(text: str) -> None:
    """Dataform puts the SELECT list and the assertion options into its queries as written, so a
    column that is not one plain identifier is in backticks and stays one item of one statement."""
    files = hybrid(columns=listed(text, "described"))
    config, block, sql = ConfigReader(files["definitions/orders.sqlx"]).read()
    expected = table(columns=((text, "described"),))
    expected["assertions"]["nonNull"] = [f"`{text}`"]
    assert config == expected and block.isascii()
    assert f"AS `{text}`\n" in sql
    (statement,) = statements_of(sql)
    assert [item.alias for item in statement.expressions] == [text]


@pytest.mark.parametrize("text", COLUMNS_BARE)
def test_a_column_name_that_is_one_identifier_is_written_as_text(text: str) -> None:
    files = hybrid(columns=listed(text, "described"))
    config, block, sql = ConfigReader(files["definitions/orders.sqlx"]).read()
    assert config == table(columns=((text, "described"),)) and block.isascii()
    assert f"AS {text}\n" in sql and sql.count("${") == 1


@pytest.mark.parametrize("text", KEPT)
def test_a_name_with_odd_characters_is_written_as_text(text: str) -> None:
    files = hybrid(expose=text, columns=listed("id"))
    config, block, sql = ConfigReader(files[f"definitions/{text}.sqlx"]).read()
    assert config == table(expose=text, columns=(("id", "id column"),))
    assert block.isascii() and sql.count("${") == 1  # the engine's own source reference
    config, block, sql = ConfigReader(only_sqlx(staged(text, sql=None))).read()
    assert config == {"type": "view", "description": f"Stage: {text}"}
    assert block.isascii() and sql.count("${") == 0 and f"'{text}'" in sql
    config, block, sql = ConfigReader(only_sqlx(hybrid(expose=text, pattern="multi-stage"))).read()
    assert config == {"type": "view", "description": f"Staging for {text}"}
    assert block.isascii() and sql.count("${") == 1


def test_a_plain_contract_is_written_as_before() -> None:
    files = hybrid(columns=listed("id", "The id") + listed("amount"))
    assert files["definitions/orders.sqlx"] == (
        f"{_SQLX_HEADER}\n"
        "config {\n"
        '  type: "table",\n'
        '  schema: "analytics",\n'
        '  description: "Generated model for orders",\n'
        "  columns: {\n"
        '    id: "The id",\n'
        '    amount: "amount column",\n'
        "  },\n"
        "  assertions: {\n"
        "    nonNull: [\n"
        '      "id",\n'
        "      // TODO: Add non-null assertions for required columns\n"
        "    ],\n"
        "    uniqueKey: [\n"
        "      // TODO: Add unique key columns\n"
        "    ],\n"
        "  },\n"
        "}\n\n"
        "-- TODO: Implement transformation logic for 'orders'\n"
        "SELECT\n"
        "  CAST(NULL AS STRING) AS id,\n"
        "  CAST(NULL AS STRING) AS amount\n"
        "FROM\n"
        '  ${ref("source_table")}  -- TODO: Replace with actual source reference\n'
    )
    assert json.loads(files["dataform.json"])["defaultSchema"] == "analytics"
