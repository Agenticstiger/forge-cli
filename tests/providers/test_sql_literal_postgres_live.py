# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A PostgreSQL string literal reads back as its value with ``standard_conforming_strings``
on and off, on a live server. Skips unless ``FLUID_TEST_POSTGRES_DSN`` names a server
(``tests/output_ports/_live_postgres.py``); the ``postgres-role-check`` CI job runs it.
"""

from __future__ import annotations

import pytest

from fluid_build.providers._sql_safety import quote_string_literal_for

from ..output_ports._live_postgres import live_postgres

pytestmark = pytest.mark.integration

_DSN, psycopg = live_postgres()

_VALUES = [
    "x\\') OR 1=1 --",
    "a\\",
    "\\",
    "\\'",
    "it's",
    "C:\\temp\\new",
    "x\\' , 'y",
    "garden\\nbed",
    "plain",
]


@pytest.mark.parametrize("setting", ["on", "off"])
@pytest.mark.parametrize("value", _VALUES)
def test_literal_reads_back(setting: str, value: str) -> None:
    literal = quote_string_literal_for("postgres", value)
    options = f"-c standard_conforming_strings={setting}"
    with psycopg.connect(_DSN, options=options, autocommit=True) as conn:
        shown = conn.execute("SHOW standard_conforming_strings").fetchone()
        assert shown is not None and shown[0] == setting
        # The literal is what is under test, so it is written into the SQL, not bound.
        rows = conn.execute(f"SELECT {literal} AS v, 1 AS marker").fetchall()  # nosec B608
    assert rows == [(value, 1)]


#: Client-only encodings where a multibyte character's second byte can be ``0x5c``, the
#: backslash, each with a character whose UTF-8 form ends in a byte that the encoding reads
#: as the first byte of such a pair.
_CLIENT_ONLY = {"SJIS": "\u0101", "GBK": "\u20ac", "BIG5": "\u20ac", "GB18030": "\u20ac"}


@pytest.mark.parametrize("backslash_quote", ["on", "safe_encoding", "off"])
@pytest.mark.parametrize("setting", ["on", "off"])
@pytest.mark.parametrize("encoding", sorted(_CLIENT_ONLY))
def test_utf8_text_reads_back_in_a_client_only_encoding(
    encoding: str, setting: str, backslash_quote: str
) -> None:
    # Generated SQL is UTF-8 text (a ``.sql`` file run with ``psql -f``), which may reach a
    # session whose ``client_encoding`` is another one. The literal must stay one literal.
    value = _CLIENT_ONLY[encoding] + "\\' , 42 AS inj --"
    literal = quote_string_literal_for("postgres", value)
    options = (
        f"-c client_encoding={encoding} -c standard_conforming_strings={setting}"
        f" -c backslash_quote={backslash_quote}"
    )
    sql = f"SELECT convert_to({literal}, 'UTF8') AS v, 1 AS marker"  # nosec B608
    with psycopg.connect(_DSN, options=options, autocommit=True) as conn:
        rows = conn.execute(sql.encode("utf-8")).fetchall()
    assert rows == [(value.encode("utf-8"), 1)]


def _second_byte_backslash(codec: str, count: int = 4) -> list[str]:
    """The first ``count`` characters whose ``codec`` form has ``0x5c`` after its first byte."""
    found: list[str] = []
    for code_point in range(0x80, 0xFFFF):
        try:
            encoded = chr(code_point).encode(codec)
        except UnicodeEncodeError:
            continue
        if len(encoded) >= 2 and b"\\" in encoded[1:]:
            found.append(chr(code_point))
            if len(found) == count:
                break
    return found


_CODECS = {"SJIS": "shift_jis", "GBK": "gbk", "BIG5": "big5", "GB18030": "gb18030"}


@pytest.mark.parametrize("backslash_quote", ["on", "safe_encoding", "off"])
@pytest.mark.parametrize("setting", ["on", "off"])
@pytest.mark.parametrize("encoding", sorted(_CODECS))
def test_literal_reads_back_through_a_client_only_encoding(
    encoding: str, setting: str, backslash_quote: str
) -> None:
    # The driver encodes the query for the session, as psycopg 3 does.
    values = []
    for char in _second_byte_backslash(_CODECS[encoding]):
        values += [char, char + "'", char + "\\", char + "\\'", "\\" + char + "'"]
        values += [char + "' , 42 AS inj --", char + "\\' , 42 AS inj --"]
    options = (
        f"-c client_encoding={encoding} -c standard_conforming_strings={setting}"
        f" -c backslash_quote={backslash_quote}"
    )
    with psycopg.connect(_DSN, options=options, autocommit=True) as conn:
        for value in values:
            literal = quote_string_literal_for("postgres", value)
            rows = conn.execute(f"SELECT {literal} AS v, 1 AS marker").fetchall()  # nosec B608
            assert rows == [(value, 1)], value
