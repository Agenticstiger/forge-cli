# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether a column type reads as one data type (``util/one_type.py``).

The generated texts are judged by sqlglot's tokenizers, not by the rule under test: what the
reader accepts, put into ``CREATE TABLE t (c <text>, zz INT)``, stays one column followed by
one column, in every dialect that can read it.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Iterator, List, Optional

import pytest
import sqlglot
from sqlglot.errors import TokenError
from sqlglot.tokens import TokenType

from fluid_build.util.one_type import NotOneType, is_one_type, read_column_type

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PREVIEW_CASES = ROOT / "tests" / "fixtures" / "fluid-0.8.0-preview.1"

TYPES = [
    "string",
    "STRING",
    " bigint ",
    "decimal(18,4)",
    "DECIMAL(18, 4)",
    "numeric(5,-2)",
    "varchar(255)",
    "varchar(max)",
    "VARCHAR2(10 CHAR)",
    "int(11) unsigned zerofill",
    "float(53)",
    "double precision",
    "DOUBLE  PRECISION",
    "character varying(10)",
    "national character varying(5)",
    "bit varying(8)",
    "timestamp",
    "timestamp_ntz(9)",
    "timestamp with time zone",
    "TIMESTAMP(3) WITHOUT TIME ZONE",
    "timestamp with local time zone",
    "time without\ntime zone",
    "interval day to second",
    "interval day(2) to second(6)",
    "vector(768)",
    "VECTOR(FLOAT, 768)",
    "geography(Point, 4326)",
    "datetime64(3, 'UTC')",
    "enum('a','b')",
    "enum('Dr.', '>10000', 'O''Brien', 'a, b')",
    "enum('; drop table t; --', '/*', ')')",
    "enum(IE, United Kingdom, in-review)",
    "enum(a,,b)",
    "Enum8('a' = 1, 'b' = 2)",
    "array",
    "array<string>",
    "array(string)",
    "Array(Nullable(String))",
    "map(varchar, integer)",
    "map<string,array<int>>",
    "array<struct<a:int,b:string>>",
    "STRUCT<a INT64, b STRING>",
    "STRUCT(a INTEGER, b VARCHAR)",
    "struct<`a b`: int not null comment 'x;y'>",
    "struct<double double precision>",
    "struct<INT64, STRING>",
    "range<date>",
    "OBJECT(a VARCHAR, b NUMBER(38,0))",
    "int[]",
    "decimal(18,3)[3][]",
    "string array",
    "mood",
    "public.mood",
    '"My Schema"."my type"',
    "`project.dataset.mood`",
    "décimal",
]

NOT_TYPES = [
    "",
    "   ",
    "int, extra int",
    "int extra",
    "int default 1",
    "string default current_user()",
    "int not null",
    "int primary key",
    "int references t",
    "int check (1)",
    "decimal(18,4) as (1)",
    "default 1",
    "as(1)",
    "not null",
    "foo bar",
    "int identity",
    "varchar collate 'de'",
    "int; drop table t",
    "int -- x",
    "int /* x */",
    "int # x",
    "int(--)",
    "int(1",
    "int 1)",
    "int(1))",
    "varchar(10)) as select (1",
    "varchar(current_user())",
    "int(1)(2)",
    "array<int",
    "decimal<int>",
    "int[",
    "enum('a)",
    "enum('a\\', '); drop table t; --')",
    "enum(a--b)",
    '"my type',
    "`my type",
    "string\x00",
    "string\x1b[2J",
    "double\u00a0precision",
    "int$$",
    "array<struct<a:int>>; drop table t",
    "struct<a:int, b:int default 1>",
    "timestamp with time zone extra",
    "timestamp with time",
    "interval day to",
    "public.",
    "string {{ x }}",
    "`a;b`",
    "`not null]`",
    "public.`a)`",
]

BEHIND = [
    " x",
    " x int",
    " default 1",
    " not null",
    " primary key",
    " unique",
    " check (1)",
    " references t",
    " collate 'x'",
    " comment 'x'",
    " default current_user()",
    " masking policy m",
    ", y int",
    "; drop table t",
    " ;",
    " --c",
    " -- c\n, y int",
    " /* c */",
    " /*",
    " # c",
    ")",
    ")) as select (1",
    " '",
    ' "',
    " `",
    " \\",
    "\x00",
    " = 1",
    "\n x",
    " {{ x }}",
    " $$",
]


def _types(node: Any) -> Iterator[str]:
    """Every ``type`` of a column of every ``contract.schema`` below ``node``."""
    if isinstance(node, list):
        for item in node:
            yield from _types(item)
        return
    if not isinstance(node, dict):
        return
    contract = node.get("contract")
    schema = contract.get("schema") if isinstance(contract, dict) else None
    pending = list(schema) if isinstance(schema, list) else []
    while pending:
        column = pending.pop()
        if not isinstance(column, dict):
            continue
        if isinstance(column.get("type"), str):
            yield column["type"]
        fields = column.get("fields")
        pending.extend(fields if isinstance(fields, list) else [])
        pending.extend(column[key] for key in ("element", "key", "value") if key in column)
    for value in node.values():
        yield from _types(value)


_OPEN = (TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.LT)
_CLOSE = (TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.GT)
DIALECTS = ("snowflake", "databricks", "bigquery", "postgres", "duckdb", "redshift", "spark")


def _stays_one_column(text: str, dialect: str) -> Optional[bool]:
    """Whether ``text`` is one column's text in a table of two, ``None`` when the dialect's
    tokenizer cannot read it."""
    try:
        tokens = sqlglot.Dialect.get_or_raise(dialect).tokenize(
            f"CREATE TABLE t (c {text}, zz INT)"
        )
    except TokenError:
        return None
    depth, commas, opened = 0, 0, False
    for index, token in enumerate(tokens):
        if token.comments or token.token_type == TokenType.SEMICOLON:
            return False
        if token.token_type in _OPEN:
            depth, opened = depth + 1, True
        elif token.token_type in _CLOSE:
            depth -= 1
        elif token.text == ">>":
            depth -= 2
        elif token.text == "<>":
            continue
        elif token.token_type == TokenType.COMMA and depth == 1:
            commas += 1
        if opened and depth <= 0 and index != len(tokens) - 1:
            return False
    return depth == 0 and commas == 1 and [t.text.lower() for t in tokens[-3:-1]] == ["zz", "int"]


class TestWhatReadsAsOneType:
    @pytest.mark.parametrize("text", TYPES)
    def test_a_type_passes_unchanged(self, text: str) -> None:
        assert read_column_type(text, "c") == text

    @pytest.mark.parametrize("text", NOT_TYPES)
    def test_anything_else_is_refused(self, text: str) -> None:
        with pytest.raises(NotOneType, match="column 'amount' does not read as one data type"):
            read_column_type(text, "amount")

    def test_a_value_that_is_no_text_is_no_type(self) -> None:
        assert not is_one_type(None) and not is_one_type(5) and not is_one_type(["int"])

    def test_a_very_deep_type_is_refused_and_is_no_crash(self) -> None:
        assert not is_one_type("array<" * 5000 + "int" + ">" * 5000)

    def test_a_long_text_is_shortened_in_the_message(self) -> None:
        with pytest.raises(NotOneType) as refused:
            read_column_type("int " + "x" * 10_000, "c")
        assert len(str(refused.value)) < 200

    def test_every_type_of_a_contract_of_this_repository_passes(self) -> None:
        import yaml

        found: set = set()
        for folder in ("examples", "fluid_build"):
            for path in (ROOT / folder).rglob("*"):
                if path.suffix not in (".yaml", ".yml", ".json"):
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                if "exposes" not in text:
                    continue
                try:
                    found.update(_types(list(yaml.safe_load_all(text))))
                except yaml.YAMLError:
                    continue  # a template with placeholders
        assert len(found) > 10
        assert sorted(text for text in found if not is_one_type(text)) == []

    def test_the_cases_of_080_hold_three_texts_that_are_no_type(self) -> None:
        found: set = set()
        for path in PREVIEW_CASES.glob("*.json"):
            for case in json.loads(path.read_text(encoding="utf-8"))["cases"]:
                if case["valid"]:
                    found.update(_types(case["contract"]))
        # The schema takes them, as it takes any text: a misspelling, two words and a statement.
        assert sorted(text for text in found if not is_one_type(text)) == [
            "date-tim",
            "foo bar",
            "string) AS SELECT * FROM customers --",
        ]


class TestGeneratedTexts:
    @pytest.mark.parametrize("behind", BEHIND)
    def test_a_type_with_something_behind_it_is_refused(self, behind: str) -> None:
        assert [base + behind for base in TYPES if is_one_type(base + behind)] == []

    def test_what_is_accepted_stays_one_column_in_every_dialect(self) -> None:
        pieces = [
            *("'", '"', "`", "\\", ";", "--", "/*", "*/", "#", "$", "(", ")", "<", ">"),
            *("[", "]", ",", ":", ".", "=", "-", " ", "\n", "x", "1", "a b", "not null"),
            *("default", "int", "array", "struct", "enum", "varchar", "with time zone"),
        ]
        chance = random.Random(8)
        texts: List[str] = []
        for base in TYPES:
            for piece in pieces:
                texts.extend(base[:at] + piece + base[at:] for at in range(0, len(base) + 1, 2))
        for _ in range(20_000):
            texts.append("".join(chance.choice(pieces) for _ in range(chance.randint(2, 12))))
        accepted = [text for text in texts if is_one_type(text)]
        assert len(texts) > 20_000 and len(accepted) > 1_000 and len(accepted) < len(texts) / 2
        broken = [
            (dialect, text)
            for text in accepted
            for dialect in DIALECTS
            if _stays_one_column(text, dialect) is False
        ]
        assert broken[:10] == []
