# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from typing import Any, List, Mapping, Optional, Sequence, Tuple

# The whole-string allowlists in this module end in ``\Z``, not ``$``. Python's
# ``$`` also matches just before a trailing newline, so ``validate_ident`` used
# to return ``"orders\n"`` unchanged, and that newline split any line-based
# file the name was written into (a Java properties file, a log line).
_SAFE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
# Identifier-quote characters for every supported dialect belong in the
# safe set: ``"`` (ANSI / Snowflake), ``[`` ``]`` (T-SQL), and ``` ` ```
# (BigQuery / MySQL). The backtick was the missing one — BigQuery table
# references with a hyphenated project id (`` `my-proj.ds.tbl` ``) MUST
# be backtick-quoted, and the MCP output-port query compiler
# allowlist-checks the driver-built ``table_reference`` as a
# defence-in-depth step, so a backtick-quoted reference would otherwise
# be rejected and the ``query`` tool fails on BigQuery. A backtick can't
# open a statement or a comment, so the ``;`` / ``--`` / ``/* */`` and
# blocked-keyword guards below still hold.
_SAFE_EXPR_CHARS = re.compile(r"^[A-Za-z0-9_\s().,<>=!'+\-*/%|&\"`:\[\]]+\Z")

#: DuckDB functions a caller-supplied statement may not call. The logging functions:
#: ``enable_logging(storage='file')`` with no path makes a DuckDB 1.5.x process abort at
#: exit (SIGABRT), and the logs can hold other queries' text. And the table functions
#: that run a statement given as text (``query``, ``query_table``,
#: ``json_execute_serialized_sql``): a name assembled at run time, such as
#: ``query('SEL' || 'ECT * FROM enable_' || 'logging()')``, never shows in the text a
#: check here reads. Refused as a call, in any case, quoted (``"`` or a backtick, which
#: DuckDB 2.0 reads as an identifier quote) or schema-qualified; a column
#: that only shares a name (``enable_logging``, ``query``) is not a call. And the functions
#: that list the connection's secrets (``duckdb_secrets``, ``which_secret``): the engine's own
#: credentials are set up for the run, and their key id, endpoint and scope are not for a
#: query to read.
DUCKDB_REFUSED_FUNCTIONS = frozenset(
    {
        "disable_logging",
        "duckdb_secrets",
        "enable_logging",
        # a built-in table macro over query_table (DuckDB 1.5 and 2.0): it reads
        # any relation whose name is assembled at run time
        "histogram_values",
        "json_execute_serialized_sql",
        "query",
        "query_table",
        "truncate_duckdb_logs",
        "which_secret",
        "write_log",
    }
)
#: DuckDB's log views and functions read as a relation: refused by name, called or not.
DUCKDB_LOG_RELATIONS = frozenset({"duckdb_log_contexts", "duckdb_logs", "duckdb_logs_parsed"})
DUCKDB_LOGGING_NAMES = DUCKDB_REFUSED_FUNCTIONS | DUCKDB_LOG_RELATIONS

_DUCKDB_REFUSED_RE = re.compile(
    r"(?i)\b(?:" + "|".join(sorted(DUCKDB_LOG_RELATIONS)) + r")\b"
    r"|\b(?:" + "|".join(sorted(DUCKDB_REFUSED_FUNCTIONS)) + r')["`]?\s*\('
)


#: The functions that read the settings or the credentials of a DuckDB connection: a setting can hold a value that
#: was handed to the process (a proxy address with its password in it). Kept apart from
#: :data:`DUCKDB_REFUSED_FUNCTIONS`, whose refusal says "logging": ``current_setting`` is also a
#: Postgres function, with a refusal of its own.
DUCKDB_SETTING_READERS = frozenset({"current_setting", "duckdb_settings", "load_aws_credentials"})

#: The built-in view over ``duckdb_settings()``, refused by name, called or not.
DUCKDB_SETTING_RELATIONS = frozenset({"pg_settings"})

_DUCKDB_SETTING_READER_RE = re.compile(
    r"(?is)\b(?:" + "|".join(sorted(DUCKDB_SETTING_READERS)) + r')["`]?\s*\('
    r"|\b(?:" + "|".join(sorted(DUCKDB_SETTING_RELATIONS)) + r")\b"
)

#: Words that can follow ``AS`` when it names a column: ``SELECT 1 AS show FROM t``.
_AFTER_AN_ALIAS = frozenset(
    {
        "from", "where", "group", "order", "limit", "union", "except", "intersect", "having",
        "window", "qualify", "offset", "fetch", "join", "left", "right", "inner", "full", "cross",
        "natural", "using", "on", "for", "into", "returning",
    }
)  # fmt: skip

_WORD_OR_MARK_RE = re.compile(r"[A-Za-z_][\w$]*|\S")


#: What stands in the text for a string or a quoted name once its content is taken out.
INERT_MARK = "\x01"


def without_inert_text(sql: str) -> str:
    """``sql`` with the content of its strings and quoted names replaced by :data:`INERT_MARK` and
    its comments by a space.

    One pass with ``str.find``, so a long run of comment marks or an unterminated string or
    comment costs the length of the text and no more (a pattern for the same job backtracks).
    A ``--`` comment ends at a carriage return or a line feed.
    """
    out: List[str] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "-" and sql.startswith("--", i):
            ends = [e for e in (sql.find("\n", i), sql.find("\r", i)) if e >= 0]
            i = min(ends) if ends else n
            out.append(" ")
        elif c == "/" and sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
        elif c in "'\"`":
            j = i + 1
            while True:
                end = sql.find(c, j)
                if end < 0:
                    j = n
                    break
                if sql.startswith(c, end + 1):  # a doubled quote is a quote in the text
                    j = end + 2
                    continue
                j = end + 1
                break
            i = j
            out.append(INERT_MARK)
        else:
            out.append(c)
            i += 1
    return "".join(out)


def show_opens_a_query(tokens: Sequence[Tuple[bool, str]]) -> bool:
    """Whether the words of an SQL text hold a ``SHOW`` query.

    ``tokens`` is ``(is_a_word, text)`` for each token, comments left out, with a string or a
    quoted name given as ``(False, INERT_MARK)``. ``SHOW`` is a reserved word of DuckDB: on 2.x ``SHOW
    <name>`` is a query that returns a setting's value, wherever a query may stand (after ``;``,
    ``(``, ``UNION``, ``AS``, ``INSERT INTO t``, ``SUMMARIZE`` ...). So every ``show`` is refused
    except one after a dot (``t.show``) and an alias (``AS show`` followed by the end, a mark or
    a word that can follow a column name). The first word of a token is read, as the tokenizer
    may join ``SHOW`` and the name after it into one token when a no-break space lies between.
    """
    for index, (is_word, text) in enumerate(tokens):
        parts = text.split() if is_word else []
        if not parts or parts[0].lower() != "show":
            continue
        if len(parts) > 1:
            return True
        before = tokens[index - 1] if index else (False, ";")
        if not before[0] and before[1] == ".":
            continue
        if before[0] and before[1].lower() == "as":
            after = tokens[index + 1] if index + 1 < len(tokens) else (False, ";")
            if after[0]:
                if after[1].lower() in _AFTER_AN_ALIAS:
                    continue  # ``AS show FROM``: a column name
            elif after[1] != INERT_MARK:
                continue  # ``AS show,`` ``AS show)`` or the end: a column name
        return True
    return False


def names_duckdb_setting_reader(sql: str, *, show: bool = True) -> bool:
    """Whether ``sql`` calls one of :data:`DUCKDB_SETTING_READERS`, names one of
    :data:`DUCKDB_SETTING_RELATIONS` or holds a ``SHOW`` query (:func:`show_opens_a_query`).

    Read from the text alone, with strings, quoted names and comments taken out first. That
    reading knows the quotes of standard SQL and not DuckDB's dollar quotes or ``E'..'`` strings,
    so a text this reads differently from DuckDB is covered by the allowlist of the callers and,
    on a sandboxed connection, by the sandbox's own check of DuckDB's tokens. ``show``
    is False for a text another engine runs, where ``show`` is an ordinary column name.
    """
    if _DUCKDB_SETTING_READER_RE.search(sql) is not None:
        return True
    if not show:
        return False
    bare = without_inert_text(sql)
    return show_opens_a_query(
        [(m[0].isalpha() or m[0] == "_", m) for m in _WORD_OR_MARK_RE.findall(bare)]
    )


def names_refused_duckdb_function(sql: str) -> bool:
    """Whether ``sql`` calls one of :data:`DUCKDB_REFUSED_FUNCTIONS` or names one of
    :data:`DUCKDB_LOG_RELATIONS`."""
    return _DUCKDB_REFUSED_RE.search(sql) is not None


#: Postgres functions that read a relation or run a statement given as a string: the
#: XML family returns a whole table, schema, database or query result, ``ts_stat`` and
#: ``ts_rewrite`` run a query given as text (which a statement can put together at run
#: time), ``connectby`` reads a table named in text, and the
#: ``crosstab``, ``dblink`` and ``pgstat`` families run a query or read a relation by
#: name, and the ``pg_stat`` family reports a relation's row counts. The pageinspect
#: functions return raw pages, so raw tuples of every row; ``pgrowlocks`` reports the
#: rows a table has locked; ``pg_prepared_statement`` and ``pg_cursor`` show other
#: requests' statements on the shared connection; ``set_config`` and
#: ``current_setting`` set and read the session every later request on that connection
#: runs in; ``nextval``, ``setval`` and ``currval`` touch a sequence;
#: ``pg_relation_filepath`` names a table's file for the file readers below; the
#: large-object functions read and write server files; and ``pg_cancel_backend``,
#: ``pg_terminate_backend``, ``pg_reload_conf``, ``pg_switch_wal``, ``pg_notify`` and the
#: replication-slot functions reach other sessions and the server.
#: No table node and no column
#: name shows in the text a check here reads, so the engine reads past any column
#: projection or row filter the caller's statement was limited to. Refused as a call,
#: in any case, quoted or schema-qualified, on every dialect; a column that only shares
#: a name is not a call.
POSTGRES_REFUSED_FUNCTIONS = frozenset(
    {
        "connectby",
        "current_setting",
        "currval",
        "cursor_to_xml",
        "cursor_to_xmlschema",
        "lastval",
        "lo_close",
        "lo_creat",
        "lo_create",
        "lo_export",
        "lo_from_bytea",
        "lo_get",
        "lo_import",
        "lo_lseek",
        "lo_lseek64",
        "lo_open",
        "lo_put",
        "lo_tell",
        "lo_tell64",
        "lo_truncate",
        "lo_truncate64",
        "lo_unlink",
        "loread",
        "lowrite",
        "nextval",
        "pg_cancel_backend",
        "pg_cursor",
        "pg_drop_replication_slot",
        "pg_notify",
        "pg_prepared_statement",
        "pg_relation_filepath",
        "pg_reload_conf",
        "pg_replication_slot_advance",
        "pg_switch_wal",
        "pg_terminate_backend",
        "pgrowlocks",
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "query_to_xmlschema",
        "set_config",
        "setval",
        "table_to_xml",
        "table_to_xml_and_xmlschema",
        "table_to_xmlschema",
        "ts_rewrite",
        "ts_stat",
        # pageinspect: raw pages, and the tuples in them
        "brin_metapage_info",
        "brin_page_items",
        "brin_page_type",
        "brin_revmap_data",
        "bt_metap",
        "bt_multi_page_stats",
        "bt_page_items",
        "bt_page_stats",
        "fsm_page_contents",
        "get_raw_page",
        "gin_leafpage_items",
        "gin_metapage_info",
        "gin_page_opaque_info",
        "gist_page_items",
        "gist_page_items_bytea",
        "gist_page_opaque_info",
        "hash_bitmap_info",
        "hash_metapage_info",
        "hash_page_items",
        "hash_page_stats",
        "hash_page_type",
        "heap_page_item_attrs",
        "heap_page_items",
        "heap_tuple_infomask_flags",
        "page_checksum",
        "page_header",
        "tuple_data_split",
    }
)
#: The views over :data:`POSTGRES_REFUSED_FUNCTIONS`' ``pg_cursor`` and
#: ``pg_prepared_statement``: refused by name, called or not, on every dialect.
POSTGRES_REFUSED_RELATIONS = frozenset({"pg_cursors", "pg_prepared_statements"})
#: Families whose every member is refused: ``schema_to_xml*``, ``database_to_xml*``,
#: ``crosstab*`` (tablefunc), ``dblink*``, ``pgstat*`` (pgstattuple) and ``pg_stat*``
#: (the statistics functions, such as ``pg_stat_get_live_tuples``); the server-file
#: readers and writers ``pg_read_*``, ``pg_ls_*`` and ``pg_file_*`` (adminpack), which read
#: a table's own files; ``pg_get_wal*`` (pg_walinspect) and
#: ``pg_logical*`` (logical decoding), which read the changes made to every row;
#: ``pg_create_*`` (replication slots, restore points); ``pg_advisory*`` and
#: ``pg_try_advisory*`` (locks that outlive a request); and ``pg_sleep*``.
POSTGRES_REFUSED_FUNCTION_PREFIXES = (
    "schema_to_xml",
    "database_to_xml",
    "crosstab",
    "dblink",
    "pgstat",
    "pg_stat",
    "pg_read_",
    "pg_ls_",
    "pg_file_",
    "pg_get_wal",
    "pg_logical",
    "pg_create_",
    "pg_advisory",
    "pg_try_advisory",
    "pg_sleep",
)

_POSTGRES_REFUSED_RE = re.compile(
    r"(?i)\b(?:" + "|".join(sorted(POSTGRES_REFUSED_RELATIONS)) + r")\b"
    r"|\b(?:"
    + "|".join(sorted(POSTGRES_REFUSED_FUNCTIONS))
    + "|"
    + "|".join(rf"{prefix}\w*" for prefix in POSTGRES_REFUSED_FUNCTION_PREFIXES)
    + r')["`]?\s*\('
)


#: A name or a string written with Unicode escapes (Postgres and Trino):
#: ``U&"ts!005Fstat" UESCAPE '!'`` is the identifier ``ts_stat``, which no check on the
#: text would find. ``U&`` must touch the quote, so this is every such spelling.
_UNICODE_ESCAPE_RE = re.compile(r"(?i)\bu&[\"']")


def names_refused_postgres_function(sql: str) -> bool:
    """Whether ``sql`` calls one of :data:`POSTGRES_REFUSED_FUNCTIONS` or a member of a
    :data:`POSTGRES_REFUSED_FUNCTION_PREFIXES` family, names one of
    :data:`POSTGRES_REFUSED_RELATIONS`, or writes a name or a string with Unicode
    escapes (``U&"..."``, ``U&'...'``), which can spell any of them."""
    return (
        _POSTGRES_REFUSED_RE.search(sql) is not None or _UNICODE_ESCAPE_RE.search(sql) is not None
    )


_BLOCKED_EXPR_TOKENS = re.compile(
    r"(?i)\b("
    r"alter|call|copy|create|delete|drop|execute|grant|insert|merge|put|remove|"
    r"revoke|select|show|truncate|update|use"
    r")\b"
)


def validate_ident(name: str) -> str:
    """Validate a SQL identifier to prevent injection and return it unchanged."""
    if not isinstance(name, str) or not _SAFE_IDENT.match(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def quote_string_literal(value: str, *, backslash_escapes: bool = True) -> str:
    """Quote a SQL string literal so no input can break out of it.

    Doubling the embedded single quotes is only sufficient on dialects whose
    string literals are *standard-conforming* — i.e. where ``\\`` is an
    ordinary character. Snowflake, MySQL, BigQuery and Redshift instead treat
    ``\\`` as an escape character inside ``'...'``, so a value ending in a
    backslash defeats the doubling: ``\\'`` is consumed as an *escaped* quote
    and the doubled partner **terminates the literal**, handing the caller's
    remaining text to the SQL parser.

    Concretely, on Snowflake ``quote_string_literal("X\\\\') AND 1=0 --")``
    used to emit ``'X\\'') AND 1=0 --'``, which the server parses as the
    literal ``X'`` followed by live SQL. That is a break-out, not a quoted
    value.

    ``backslash_escapes`` therefore defaults to ``True`` — the fail-closed
    setting, correct for every dialect that honours backslash escapes and
    merely redundant nowhere it matters. Callers targeting a
    standard-conforming dialect (DuckDB, PostgreSQL, Trino/Athena) MUST pass
    ``backslash_escapes=False``: doubling backslashes there would corrupt the
    *value* (a Windows path or a secret would gain extra backslashes) without
    buying any safety, because ``\\`` cannot escape a quote in the first place.
    """
    if not isinstance(value, str):
        raise ValueError(f"Invalid SQL string literal: {value!r}")
    escaped = value.replace("\\", "\\\\") if backslash_escapes else value
    return "'" + escaped.replace("'", "''") + "'"


# Dialects that take a quote inside ``'...'`` only as ``\'``. Spark SQL
# (Databricks) reads ``'it''s'`` as the adjacent literals ``'it'`` and ``'s'``
# and joins them into ``its`` (checked on a SQL warehouse); BigQuery rejects
# it. Both honour backslash escapes, so ``\\`` is doubled first.
_BACKSLASH_QUOTE_DIALECTS = frozenset({"bigquery", "databricks", "spark"})

# Dialects whose ``spark.sql()`` replaces ``${...}`` in a statement's text, literals
# included, before it parses it (``spark.sql.variable.substitute``, on by default), and
# whose grammar joins adjacent string literals in an expression (``constant: stringLit+``,
# checked on a SQL warehouse, see above). BigQuery does neither.
_VARIABLE_SUBSTITUTION_DIALECTS = frozenset({"databricks", "spark"})

# Dialects whose plain ``'...'`` literal reads ``\\`` as an escape or not depending on
# a server setting. PostgreSQL does when an operator sets ``standard_conforming_strings``
# off (allowed up to PostgreSQL 18), so a value holding a backslash is written as an
# ``E'...'`` string instead, which reads escapes on every setting. psycopg 3 quotes a
# literal the same way.
_ESCAPE_STRING_DIALECTS = frozenset({"postgres", "postgresql"})


def _ascii_escape_body(body: str) -> str:
    """Write every non-ASCII character of an ``E'...'`` body as ``\\uXXXX``, or as
    ``\\UXXXXXXXX`` above U+FFFF, so the literal is pure ASCII.

    SQL text may reach a session in another encoding than it was written in (a UTF-8
    ``.sql`` file run where ``client_encoding`` is SJIS, GBK, BIG5 or GB18030). There a
    byte of a non-ASCII character can pair with the backslash after it, and the escape
    meant for that backslash takes the quote instead. With no byte above 0x7f nothing
    can pair. PostgreSQL 13 and later convert the code point to the server encoding;
    older servers refuse one above U+007F unless the server encoding is UTF8, and a
    SQL_ASCII server refuses it on every version.

    A surrogate code point is refused: a pair would read back as the one character it
    encodes in UTF-16, not as the value.
    """
    if body.isascii():
        return body
    if any(0xD800 <= ord(char) <= 0xDFFF for char in body):
        raise ValueError("Invalid SQL string literal: it holds a surrogate code point")
    return "".join(
        (
            char
            if char.isascii()
            else (f"\\u{ord(char):04X}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08X}")
        )
        for char in body
    )


def quote_string_literal_for(dialect: str | None, value: str, *, single_token: bool = False) -> str:
    """Quote ``value`` as a string literal of ``dialect`` that reads back as ``value``.

    :func:`quote_string_literal` for every dialect that doubles a quote, and
    ``'...\\'...'`` for the ones in :data:`_BACKSLASH_QUOTE_DIALECTS`: with
    every backslash doubled before the quotes are escaped, no value can end
    the literal early on either. On PostgreSQL a value holding a backslash is
    ``E'...'`` with backslashes and quotes doubled, so it reads back whatever
    ``standard_conforming_strings`` says; any other value keeps ``'...'``.

    Spark SQL's lexer (Databricks) pairs a backslash with the character after it
    in both settings of ``spark.sql.parser.escapedStringLiterals``, so the lexer
    ends no literal early there either. With that setting on, Spark skips the
    unescaping, and a value holding a backslash or a quote reads back with its
    escapes kept.

    Before its lexer runs, ``spark.sql()`` replaces ``${var}``, ``${env:X}``,
    ``${system:x}`` and ``${spark:x}`` anywhere in the text while
    ``spark.sql.variable.substitute`` is on, its default. So on Spark and Databricks a
    ``${`` in the value is written across two adjacent literals, ``'$' '{...'``, which
    Spark reads as one constant (``stringLit+``) and no substitution matches. That form
    is for an expression only. Where the grammar takes one literal (a typed literal such
    as ``DATE '...'``, ``COMMENT``, ``TBLPROPERTIES``, ``OPTIONS``), pass
    ``single_token=True``, or use :func:`spark_single_literal`: a value holding ``${`` is
    refused there. Other dialects ignore ``single_token``.
    """
    if not isinstance(value, str):
        raise ValueError(f"Invalid SQL string literal: {value!r}")
    key = (dialect or "").strip().lower()
    if key in _BACKSLASH_QUOTE_DIALECTS:
        body = value.replace("\\", "\\\\").replace("'", "\\'")
        if key in _VARIABLE_SUBSTITUTION_DIALECTS and "${" in body:
            if single_token:
                raise ValueError(
                    "Invalid SQL string literal: it holds '${', which Spark replaces with a "
                    "variable, setting or environment value before it reads the statement. "
                    "Write it without '${' (for example '$ {')."
                )
            # The quote closes the literal: the character before it is the ``$``, never
            # an escaping backslash. The space keeps ``$`` and ``{`` apart in the text.
            body = body.replace("${", "$' '{")
        return "'" + body + "'"
    if key in _ESCAPE_STRING_DIALECTS and "\\" in value:
        return "E'" + _ascii_escape_body(value.replace("\\", "\\\\").replace("'", "''")) + "'"
    return quote_string_literal(value, backslash_escapes=dialect_uses_backslash_escapes(dialect))


def spark_single_literal(value: str) -> str:
    """A Spark SQL (Databricks) string literal for a place that takes exactly one, such as
    ``COMMENT '...'`` or a ``TBLPROPERTIES`` value: :func:`quote_string_literal_for` with
    ``single_token=True``, so a value holding ``${`` is refused instead of split."""
    return quote_string_literal_for("spark", value, single_token=True)


#: Dialects whose quoted identifiers are ``"..."`` with ``""`` for a quote inside. Athena's
#: queries run on Trino, which quotes this way (its DDL, run on Hive, takes backticks).
_DOUBLE_QUOTE_IDENT_DIALECTS = frozenset(
    {"ansi", "athena", "duckdb", "postgres", "postgresql", "snowflake", "trino"}
)
#: Dialects whose quoted identifiers are ```...``` with a doubled backtick inside (Spark SQL).
_DOUBLED_BACKTICK_IDENT_DIALECTS = frozenset({"databricks", "spark"})


def quote_identifier_for(dialect: str | None, name: str) -> str:
    """Quote ``name`` as an identifier of ``dialect`` that reads back as exactly ``name``.

    For the FLUID SQL/1 renderer, whose names are arbitrary contract column names
    (``Net Amount``, ``order``): :func:`validate_ident` refuses those, and quoting is
    what makes them safe. Every quote inside is doubled, so no name can end the
    identifier early. A name with a control character is refused, and so is a
    dialect whose identifier quoting this module does not know yet (fail closed). On Spark
    and Databricks a name holding ``${`` is refused too (variable substitution reads it).
    """
    if not isinstance(name, str) or not name:
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    if _CONTROL_CHARS.search(name):
        raise ValueError(f"Invalid SQL identifier {name!r}: control characters are not permitted")
    key = (dialect or "").strip().lower()
    if key in _DOUBLE_QUOTE_IDENT_DIALECTS:
        return '"' + name.replace('"', '""') + '"'
    if key in _DOUBLED_BACKTICK_IDENT_DIALECTS:
        if "${" in name:
            # ``spark.sql()`` replaces ``${env:X}``, ``${system:x}`` and ``${spark:x}`` anywhere
            # in the text, a backticked identifier included, and an unresolved-column error
            # quotes the result. There is no spelling of ``${`` inside an identifier that
            # escapes it, so the name is refused (and never repeated).
            raise ValueError(
                "Invalid SQL identifier: it holds '${', which Spark replaces with a variable, "
                "setting or environment value before it reads the statement"
            )
        return "`" + name.replace("`", "``") + "`"
    if key == "bigquery":
        # BigQuery reads escape sequences inside a quoted identifier, as inside a string
        # literal: the backslash is doubled first, then the backtick escaped.
        return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"
    raise ValueError(f"no identifier quoting for SQL dialect {dialect!r}")


def quote_ansi_string_literal(value: str) -> str:
    """Quote a SQL string literal for a *standard-conforming* dialect.

    DuckDB, PostgreSQL, SQLite and Trino/Athena treat ``\\`` as an ordinary
    character inside ``'...'``, so doubling the single quotes is already
    break-out-proof there — and doubling the backslashes on top (what
    :func:`quote_string_literal` does by default) would corrupt the *value*:
    a Windows path or a secret would silently gain extra backslashes.

    Thin, greppable sibling of :func:`quote_string_literal` so a DuckDB emitter
    declares its dialect once at the import line instead of repeating
    ``backslash_escapes=False`` at every call site. SQL a PostgreSQL server reads
    goes through :func:`quote_string_literal_for` instead: its plain literal reads
    ``\\`` as an escape when ``standard_conforming_strings`` is off. Emitters for
    Snowflake / BigQuery / MySQL / Redshift must keep using
    :func:`quote_string_literal`.
    """
    return quote_string_literal(value, backslash_escapes=False)


# Dialect hints used by :func:`dialect_uses_backslash_escapes`. Only the
# *standard-conforming* side is enumerated: an unknown dialect falls through to
# ``True`` (escape the backslash) so a new backend fails closed.
_STANDARD_CONFORMING_DIALECTS = frozenset(
    {
        "ansi",
        "athena",
        "duckdb",
        "postgres",
        "postgresql",
        "presto",
        "sqlite",
        "trino",
    }
)


def dialect_uses_backslash_escapes(dialect: str | None) -> bool:
    """Return whether ``dialect`` treats ``\\`` as an escape inside ``'...'``.

    Feed the result to :func:`quote_string_literal`'s ``backslash_escapes``
    for call sites that already carry a dialect hint (e.g. the quality
    engine). Unknown / missing dialects return ``True`` — the fail-closed
    answer.
    """
    if not dialect:
        return True
    return dialect.strip().lower() not in _STANDARD_CONFORMING_DIALECTS


# ---------------------------------------------------------------------------
# SQL type-parameter payload allowlisting (DDL type-string injection hardening)
# ---------------------------------------------------------------------------
#
# A parameterised type-suffix payload — the text inside ``(...)`` such as
# ``"18,4"`` or ``"100"`` — reaches ``CREATE TABLE`` / ``CREATE PROCEDURE``
# DDL. ``validate_sql_type_param_payload`` (below) allowlists it to digits +
# at most one comma so a contract cannot smuggle DDL through a type parameter
# (identifiers/literals are already routed through ``validate_ident`` /
# ``quote_string_literal``).
_SQL_TYPE_PARAM_PAYLOAD = re.compile(r"^[0-9]+(\s*,\s*[0-9]+)?\Z")

# A *whole* column-type token (not just the ``(...)`` payload) such as
# ``INT`` / ``VARCHAR(255)`` / ``NUMBER(18,4)`` / ``TIMESTAMP_NTZ`` /
# ``TIMESTAMP WITHOUT TIME ZONE``. ``validate_ident`` rejects parens and
# spaces, so a parameterised / multi-word type needs this conservative
# allowlist instead: letters, digits, underscores, spaces, parens, commas
# and apostrophes (a few dialects spell types like ``INTERVAL 'day'``). The
# set deliberately excludes ``;`` ``"`` ``-`` ``*`` ``/`` ``=`` so a type
# token cannot carry a statement terminator, an identifier-quote, or a
# comment sequence into the surrounding ``CREATE TABLE`` DDL.
_SQL_TYPE_NAME = re.compile(r"^[A-Za-z0-9_ ()',]+\Z")


class SqlTypeError(ValueError):
    """Raised when a SQL type name or language fails its allowlist.

    Subclasses :class:`ValueError` so existing ``except ValueError`` handlers
    around the SQL-safety helpers continue to catch it.
    """


def validate_sql_type_name(type_name: str) -> str:
    """Validate a whole SQL column-type token and return it unchanged.

    For DDL emitters that interpolate a contract-supplied column ``type``
    (e.g. ``VARCHAR(255)``) directly into ``CREATE TABLE`` SQL. ``validate_ident``
    is too strict for parameterised / multi-word types (it forbids parens and
    spaces), so this applies the conservative type allowlist
    ``^[A-Za-z0-9_ ()',]+\\Z`` and additionally fails closed on comment
    sequences (``--`` / ``/*`` / ``*/``) — defence-in-depth mirroring
    :func:`validate_sql_expression_allowlist`. Raises :class:`SqlTypeError`
    (a ``ValueError`` subclass) on anything outside the allowlist so callers
    that already catch ``ValueError`` keep working.
    """
    if not isinstance(type_name, str):
        raise SqlTypeError(f"Invalid SQL type name: {type_name!r}")
    candidate = type_name.strip()
    if not candidate:
        raise SqlTypeError("Invalid SQL type name: empty")
    if any(token in candidate for token in ("--", "/*", "*/")):
        raise SqlTypeError(f"Invalid SQL type name: {type_name!r}")
    if not _SQL_TYPE_NAME.match(candidate):
        raise SqlTypeError(f"Invalid SQL type name: {type_name!r}")
    return candidate


def validate_sql_type_param_payload(payload: str) -> str:
    """Validate a bare parameterised-suffix payload (the text inside ``(...)``).

    For callers that have already split the ``(...)`` from a type string and
    hold only the inner text — e.g. ``"18,4"`` or ``"100"``. Returns the
    payload unchanged; raises :class:`SqlTypeError` on anything that is not
    ``N`` or ``N,N`` (digits + at most one comma).
    """
    if not isinstance(payload, str) or not _SQL_TYPE_PARAM_PAYLOAD.match(payload.strip()):
        raise SqlTypeError(f"Invalid SQL type parameter: {payload!r}")
    return payload


# Control characters have no place in a connection value. That is every
# character of Unicode category Cc: C0, DEL and C1 (U+0080..U+009F, whose
# U+0085 NEXT LINE is a line break to str.splitlines()). libpq's conninfo
# parser ends an unquoted value at any C isspace() character (PostgreSQL
# src/interfaces/libpq/fe-connect.c, conninfo_parse) and libpq_escape quotes
# only a value with a space or a quote, so a tab or a newline would start a
# second keyword; and a scanner's connect error quotes the DSN, so an ESC or a
# newline would reach a terminal or split a log line.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DSN_FIELDS = ("host", "user", "password", "database")


def reject_control_chars(value: Any, field_name: str) -> None:
    """Raise ``ValueError`` if ``value`` carries a control character (Unicode Cc)."""
    if value is not None and _CONTROL_CHARS.search(str(value)):
        raise ValueError(
            f"Invalid {field_name} in database connection: control characters are not permitted."
        )


def libpq_escape(value: Any) -> str:
    """Escape one libpq DSN value (postgres; mysql uses :func:`mysql_dsn_value`).

    Strings with whitespace or single quotes are wrapped in single
    quotes with internal quotes / backslashes doubled (libpq syntax).
    Plain alphanumerics pass through unchanged. The result is then
    wrapped in :func:`quote_string_literal` at the SQL boundary, so
    two layers of quoting compose correctly: libpq sees one level,
    SQL sees the other. Callers MUST still wrap the full DSN with
    :func:`quote_string_literal` at the SQL boundary.

    Used by:

    * The duckdb acquisition runner when building its postgres ``ATTACH``
      DSN.
    * The JDBC attach builder (``cli/discover/_jdbc_introspect.py``) for
      postgres.
    """
    s = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{s}'" if (" " in s or "'" in s) else s


def build_libpq_dsn(
    connection: Mapping[str, Any],
    *,
    database_key: str = "dbname",
) -> str:
    """Construct a libpq-style DSN ``key=value`` whitespace-separated string.

    The postgres path uses ``database_key="dbname"`` (libpq convention).
    The mysql path (``database_key="database"``) must not use this
    function: DuckDB's mysql extension does not read libpq syntax, so
    :func:`build_mysql_dsn` builds that DSN.

    Empty / missing fields are omitted (no ``user=`` for an empty
    user). The returned DSN is SQL-literal-safe once the caller wraps
    it with :func:`quote_string_literal`. ``port`` must be ASCII digits
    and a value with a control character is refused, both with
    ``ValueError`` at build time; other values route through
    :func:`libpq_escape`.
    """
    for key in _DSN_FIELDS:
        reject_control_chars(connection.get(key), key)
    parts = []
    if connection.get("host"):
        parts.append(f"host={libpq_escape(connection['host'])}")
    if connection.get("port") not in (None, ""):
        port_str = str(connection["port"])
        # str.isdigit() alone also accepts fullwidth, Arabic-Indic, superscript
        # and other Unicode digits; a port is ASCII 0-9 only.
        if not (port_str.isascii() and port_str.isdigit()):
            raise ValueError(f"connection.port must be numeric, got {port_str!r}")
        parts.append(f"port={port_str}")
    if connection.get("user"):
        parts.append(f"user={libpq_escape(connection['user'])}")
    if connection.get("password"):
        parts.append(f"password={libpq_escape(connection['password'])}")
    if connection.get("database"):
        parts.append(f"{database_key}={libpq_escape(connection['database'])}")
    return " ".join(parts)


def mysql_dsn_value(value: Any) -> str:
    """Quote one value for DuckDB's mysql_scanner DSN.

    That DSN is not libpq syntax: an unquoted value is taken literally up to
    the next space, single quotes mean nothing, and inside double quotes only
    ``\\\\`` and ``\\"`` are escapes. Every value is therefore double-quoted
    with backslash escaped first, then the double quote, so it reaches the
    server exactly and cannot add a second keyword (``socket=``, ``ssl_key=``).
    A ``?`` cannot be carried at all: :func:`build_mysql_dsn` refuses it.
    """
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def build_mysql_dsn(connection: Mapping[str, Any], *, database_key: str = "database") -> str:
    """The mysql counterpart of :func:`build_libpq_dsn`, in mysql_scanner syntax.

    Every value goes through :func:`mysql_dsn_value`. mysql_scanner first
    runs every attach string through a URI parser that splits on ``?``
    whatever the quoting and reads what follows as URI options (``socket``,
    ``ssl-key``, ...), so a value carrying ``?`` is refused. So is a host
    with a ``/``: ``name://...`` makes MariaDB Connector/C load a client
    plugin of that name, and the scanner reads a path as a host name, not a
    socket. ``port`` must be ASCII digits, and a value with a control
    character is refused. Callers MUST still wrap the full DSN with
    :func:`quote_string_literal` at the SQL boundary.
    """
    for key in _DSN_FIELDS:
        reject_control_chars(connection.get(key), key)
    for key in _DSN_FIELDS:
        if "?" in str(connection.get(key) or ""):
            raise ValueError(
                f"Invalid {key} in mysql source: '?' cannot be passed through "
                "DuckDB's mysql extension."
            )
    host = connection.get("host")
    if host and "/" in str(host):
        raise ValueError("Invalid host in mysql source: '/' is not permitted in a mysql host.")
    parts = []
    if host:
        parts.append(f"host={mysql_dsn_value(host)}")
    if connection.get("port") not in (None, ""):
        port = str(connection["port"])
        # str.isdigit() alone also accepts fullwidth, Arabic-Indic, superscript
        # and other Unicode digits; a port is ASCII 0-9 only.
        if not (port.isascii() and port.isdigit()):
            raise ValueError(f"connection.port must be numeric, got {port!r}")
        parts.append(f"port={port}")
    for key, name in (("user", "user"), ("password", "password"), ("database", database_key)):
        if connection.get(key):
            parts.append(f"{name}={mysql_dsn_value(connection[key])}")
    return " ".join(parts)


#: What a connection URL reads in a host or a database name as more than the
#: name: ``?`` starts the connection properties (pgjdbc reads ``host=`` there,
#: after the URL's own host), ``;`` starts SQL Server's, ``&`` and ``#`` delimit
#: them, and ``@`` and ``\`` end a part in other parsers. A host may not hold a
#: ``/`` either, which ends it, nor whitespace; it may hold a ``\``, which names a
#: SQL Server instance (``host\SQLEXPRESS``).
_URL_NAME_SYNTAX = "?#;&@\\"


def reject_url_syntax(connection: Mapping[str, Any], *, where: str) -> None:
    """Raise ``ValueError`` when ``host``, ``port`` or ``database`` would not stay in its URL part.

    For the runners that build a connection URL from these fields, or hand them
    to a connector that does: the Kafka Connect JDBC source builds
    ``jdbc:<protocol>://host:port/database`` itself, and Debezium builds the
    same URL from ``database.hostname``, ``database.port`` and
    ``database.dbname``. A field that holds URL syntax would move the
    connection, so it is refused before the URL is built. ``port`` must be
    ASCII digits. The message names the field and never its value.
    """
    for key, name in (("host", "host name"), ("database", "database name")):
        value = connection.get(key)
        shown = None if value is None else _url_syntax_in(str(value), host=key == "host")
        if shown is not None:
            raise ValueError(
                f"Invalid {key} for {where}: {shown} is not permitted, because the "
                f"connection URL would read it as more than a {name}."
            )
    port = connection.get("port")
    if port not in (None, ""):
        text = str(port)
        if not (text.isascii() and text.isdigit()):
            raise ValueError(f"Invalid port for {where}: connection.port must be a port number.")


def _url_syntax_in(text: str, *, host: bool) -> Optional[str]:
    """The first character of ``text`` a URL would read as more than a name, described."""
    refused = _URL_NAME_SYNTAX.replace("\\", "/") if host else _URL_NAME_SYNTAX
    for char in text:
        if _CONTROL_CHARS.match(char):
            return "a control character"
        if host and char.isspace():
            return "whitespace"
        if char in refused:
            return repr(char)
    return None


def mask_dsn_password(text: str, password: Optional[str]) -> str:
    """Replace every quoted form of ``password`` in a driver message with ``***``.

    The postgres and mysql scanners quote the DSN they were given in a connect
    error, so the raw value, its libpq and mysql DSN forms and their SQL-literal
    forms are all masked. The JDBC introspection and the duckdb build runner's
    mysql ``ATTACH`` share it.
    """
    if not password:
        return text
    forms = {
        password,
        libpq_escape(password),
        mysql_dsn_value(password),
        mysql_dsn_value(password)[1:-1],
    }
    forms |= {form.replace("'", "''") for form in forms}
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "***")
    return text


def validate_sql_expression_allowlist(expr: str) -> str:
    """Allow only a narrow SQL-expression subset suitable for RLS conditions."""
    if not isinstance(expr, str):
        raise ValueError(f"Invalid SQL expression: {expr!r}")

    candidate = expr.strip()
    if not candidate:
        raise ValueError("Invalid SQL expression: empty")

    if any(token in candidate for token in (";", "--", "/*", "*/")):
        raise ValueError(f"Invalid SQL expression: {expr!r}")

    if not _SAFE_EXPR_CHARS.match(candidate):
        raise ValueError(f"Invalid SQL expression: {expr!r}")

    if _BLOCKED_EXPR_TOKENS.search(candidate):
        raise ValueError(f"Invalid SQL expression: {expr!r}")
    if names_refused_duckdb_function(candidate) or names_refused_postgres_function(candidate):
        raise ValueError(f"Invalid SQL expression: {expr!r}")

    return candidate
