# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An invisible format character outside a string never reaches the checks on names.

DuckDB reads U+200B, U+2060 and U+FEFF as white space but keeps them at the start of the next
token, so a name read from its tokens no longer matches what it spells. The sandbox finds them
from DuckDB's own tokens, so every form of string it reads (``'..'``, ``E'..'``, ``$$..$$`` and
``$tag$..$tag$``) is told from the code around it without a second model of the quoting.
"""

from __future__ import annotations

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    _holds_format_character,
    secure_duckdb_connect,
)

CHARACTERS = ["​", "⁠", "﻿"]

HIDDEN = [
    "SELECT $$'$$ FROM {c}load_aws_credentials(); "
    "SELECT {c}current_setting('s3_secret_access_key') FROM (SELECT $$'$$)",
    "SELECT $t$'$t$ FROM {c}duckdb_secrets(); "
    "SELECT {c}current_setting('x') FROM (SELECT $t$'$t$)",
    "SELECT E'\\'' FROM {c}load_aws_credentials(); "
    "SELECT {c}current_setting('x') FROM (SELECT E'\\'')",
    "SELECT '$$' AS a; SELECT * FROM {c}duckdb_secrets()",
    "SELECT $$a$$, {c}current_setting('x')",
    "SELECT 1 AS a /* c */ ; {c}SHOW http_proxy",
    "SELECT {c}current_setting('s3_secret_access_key')",
    "SELECT * FROM {c}which_secret('s3://b/k', 's3')",
]

INSIDE_TEXT = [
    "SELECT $${c}$$ AS a",
    "SELECT $t${c}$t$ AS a",
    "SELECT E'a{c}b' AS a",
    "SELECT $$'{c}'$$ AS a",
    "SELECT '{c}' AS a",
    "SELECT 1 AS a -- {c}\n",
    "SELECT 1 AS a /* {c} $$ */",
    'SELECT 1 AS "a{c}b"',
]


@pytest.mark.parametrize("character", CHARACTERS)
@pytest.mark.parametrize("template", HIDDEN)
def test_a_format_character_beside_any_form_of_string_is_found_and_refused(
    character: str, template: str
) -> None:
    sql = template.format(c=character)
    assert _holds_format_character(sql)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        with pytest.raises(DuckDBSandboxError, match="invisible Unicode format character"):
            query_relation(con, sql)
    finally:
        con.close()


@pytest.mark.parametrize("character", CHARACTERS)
@pytest.mark.parametrize("template", INSIDE_TEXT)
def test_a_format_character_inside_any_form_of_string_or_a_comment_is_allowed(
    character: str, template: str
) -> None:
    sql = template.format(c=character)
    assert not _holds_format_character(sql)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert len(query_relation(con, sql).fetchall()) == 1
    finally:
        con.close()


def test_text_that_does_not_tokenize_is_judged_by_any_format_character_it_holds() -> None:
    text = "SELECT 'unterminated \u200b"
    try:
        duckdb.tokenize(text)
    except Exception:  # noqa: BLE001 - this DuckDB cannot read it: any such character counts
        assert _holds_format_character(text)
        assert not _holds_format_character("SELECT 'unterminated")
    else:
        # A DuckDB that reads an unterminated string as a string leaves it to the parser, which
        # refuses it; the check only has to answer.
        assert isinstance(_holds_format_character(text), bool)
