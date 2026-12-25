# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""May a policy or a view of a Snowflake preview answer differently from the source's?

Comparing the two texts does not show it in two cases, so :func:`why_held_back` reads a policy's
body and :func:`why_view_held_back` a view's text.

It reads a table of the preview. A row access policy, a mask or a view can look names up in a
mapping table. A schema clone copies that table with the schema, and a name written without its
database then means the copy (measured: one-part and two-part names, in row access policies, masks
and views, secure ones too, whatever schema the session uses; a name with the source's database
still means the source's table). An entry removed on the source after the clone, or after its
``--at`` time, would go on counting in the preview. Every view reads tables, so what counts there
is whether its text also asks who is reading; one that names every table with the source's
database reads the source alone.

It asks for something the copy lacks or has another of (:data:`_DIFFER`): a tag set on the
source's column since, the name of the database, a role of the source database.

Everything fails closed: a text sqlglot does not read holds SELECT back, a table a policy names
counts as one of the preview unless it names a database that is no preview, and a call counts
unless its name, written without a schema and without quotes, is one of :data:`_FUNCTIONS`.
sqlglot alone cannot tell, as it knows other dialects' functions too. A function of a user never
has such a name: Snowflake lets nobody create one named like its own
(https://docs.snowflake.com/en/developer-guide/udf-stored-procedure-naming-conventions#choosing-a-name-for-a-procedure-or-udf).
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, List, NamedTuple, Optional

from fluid_build import preview_env as pe

UNREADABLE = "is one forge cannot read"

#: Snowflake functions that answer from their arguments or the session, so in the preview as on
#: the source (https://docs.snowflake.com/en/sql-reference/functions-all). One that is missing
#: here only holds SELECT back.
_FUNCTIONS = frozenset("""
    ABS ACOS ACOSH ADD_MONTHS AGGREGATION_CONSTRAINT ANY_VALUE APPROXIMATE_JACCARD_INDEX
    APPROXIMATE_SIMILARITY APPROX_COUNT_DISTINCT APPROX_PERCENTILE APPROX_PERCENTILE_ACCUMULATE
    APPROX_PERCENTILE_COMBINE APPROX_PERCENTILE_ESTIMATE APPROX_TOP_K APPROX_TOP_K_ACCUMULATE
    APPROX_TOP_K_COMBINE APPROX_TOP_K_ESTIMATE ARRAYS_OVERLAP ARRAYS_TO_OBJECT ARRAYS_ZIP ARRAY_AGG
    ARRAY_APPEND ARRAY_CAT ARRAY_COMPACT ARRAY_CONSTRUCT ARRAY_CONSTRUCT_COMPACT ARRAY_CONTAINS
    ARRAY_DISTINCT ARRAY_EXCEPT ARRAY_FLATTEN ARRAY_GENERATE_RANGE ARRAY_INSERT ARRAY_INTERSECTION
    ARRAY_MAX ARRAY_MIN ARRAY_POSITION ARRAY_PREPEND ARRAY_REMOVE ARRAY_REMOVE_AT ARRAY_REPEAT
    ARRAY_REVERSE ARRAY_SIZE ARRAY_SLICE ARRAY_SORT ARRAY_SUM ARRAY_TO_STRING ARRAY_UNION_AGG
    ARRAY_UNIQUE_AGG ASCII ASIN ASINH AS_ARRAY AS_BINARY AS_BOOLEAN AS_CHAR AS_DATE AS_DECIMAL
    AS_DOUBLE AS_INTEGER AS_NUMBER AS_OBJECT AS_REAL AS_TIME AS_TIMESTAMP_LTZ AS_TIMESTAMP_NTZ
    AS_TIMESTAMP_TZ AS_VARCHAR ATAN ATAN2 ATANH AVG BASE64_DECODE_BINARY BASE64_DECODE_STRING
    BASE64_ENCODE BITAND BITAND_AGG BITMAP_ABSOLUTE_POSITION BITMAP_AND BITMAP_AND_AGG
    BITMAP_BIT_POSITION BITMAP_BUCKET_NUMBER BITMAP_CONSTRUCT_AGG BITMAP_COUNT BITMAP_OR
    BITMAP_OR_AGG BITMAP_TO_ARRAY BITNOT BITOR BITOR_AGG BITSHIFTLEFT BITSHIFTRIGHT BITXOR
    BITXOR_AGG BIT_LENGTH BOOLAND BOOLAND_AGG BOOLNOT BOOLOR BOOLOR_AGG BOOLXOR BOOLXOR_AGG CAST
    CBRT CEIL CHAR CHARINDEX CHECK_JSON CHECK_XML CHR COALESCE COLLATE COLLATION COMPRESS CONCAT
    CONCAT_WS CONDITIONAL_CHANGE_EVENT CONDITIONAL_TRUE_EVENT CONTAINS CONVERT_TIMEZONE CORR COS
    COSH COT COUNT COUNT_IF COVAR_POP COVAR_SAMP CUME_DIST CURRENT_ACCOUNT CURRENT_ACCOUNT_NAME
    CURRENT_AVAILABLE_ROLES CURRENT_CLIENT CURRENT_DATE CURRENT_IP_ADDRESS
    CURRENT_ORGANIZATION_NAME CURRENT_REGION CURRENT_ROLE CURRENT_ROLE_TYPE CURRENT_SECONDARY_ROLES
    CURRENT_SESSION CURRENT_TIME CURRENT_TIMESTAMP CURRENT_USER CURRENT_WAREHOUSE DATE DATEADD
    DATEDIFF DATE_FROM_PARTS DATE_PART DATE_TRUNC DAY DAYNAME DAYOFMONTH DAYOFWEEK DAYOFWEEKISO
    DAYOFYEAR DECODE DECOMPRESS_BINARY DECOMPRESS_STRING DECRYPT DECRYPT_RAW DEGREES DENSE_RANK
    DIV0 DIV0NULL EDITDISTANCE ENCRYPT ENCRYPT_RAW ENDSWITH EQUAL_NULL EXP EXTRACT FACTORIAL FILTER
    FIRST_VALUE FLATTEN FLOOR GENERATOR GET GETBIT GETDATE GET_IGNORE_CASE GET_PATH GREATEST
    GREATEST_IGNORE_NULLS GROUPING GROUPING_ID H3_CELL_TO_BOUNDARY H3_CELL_TO_PARENT
    H3_CELL_TO_POINT H3_LATLNG_TO_CELL H3_LATLNG_TO_CELL_STRING H3_POINT_TO_CELL
    H3_POINT_TO_CELL_STRING HASH HASH_AGG HAVERSINE HEX_DECODE_BINARY HEX_DECODE_STRING HEX_ENCODE
    HLL HLL_ACCUMULATE HLL_COMBINE HLL_ESTIMATE HLL_EXPORT HLL_IMPORT HOUR IFF IFNULL ILIKE INITCAP
    INSERT INTERPOLATE_BFILL INTERPOLATE_FFILL INTERPOLATE_LINEAR INVOKER_SHARE IS_ARRAY IS_BINARY
    IS_BOOLEAN IS_CHAR IS_DATE IS_DATE_VALUE IS_DECIMAL IS_DOUBLE IS_INTEGER IS_NULL_VALUE
    IS_OBJECT IS_REAL IS_ROLE_IN_SESSION IS_TIME IS_TIMESTAMP_LTZ IS_TIMESTAMP_NTZ IS_TIMESTAMP_TZ
    IS_VARCHAR JAROWINKLER_SIMILARITY JOIN_CONSTRAINT JSON_EXTRACT_PATH_TEXT KURTOSIS LAG LAST_DAY
    LAST_VALUE LEAD LEAST LEAST_IGNORE_NULLS LEFT LEN LENGTH LIKE LISTAGG LN LOCALTIME
    LOCALTIMESTAMP LOG LOWER LPAD LTRIM MAP_CAT MAP_CONTAINS_KEY MAP_DELETE MAP_ENTRIES MAP_INSERT
    MAP_KEYS MAP_PICK MAP_SIZE MAX MAX_BY MD5 MD5_BINARY MD5_HEX MD5_NUMBER_LOWER64
    MD5_NUMBER_UPPER64 MEDIAN MIN MINHASH MINHASH_COMBINE MINUTE MIN_BY MOD MODE MONTH MONTHNAME
    MONTHS_BETWEEN NEXT_DAY NORMAL NO_AGGREGATION_CONSTRAINT NO_JOIN_CONSTRAINT NO_PRIVACY_POLICY
    NTH_VALUE NTILE NULLIF NULLIFZERO NVL NVL2 OBJECT_AGG OBJECT_CONSTRUCT
    OBJECT_CONSTRUCT_KEEP_NULL OBJECT_DELETE OBJECT_INSERT OBJECT_KEYS OBJECT_PICK OCTET_LENGTH
    PARSE_IP PARSE_JSON PARSE_URL PARSE_XML PERCENTILE_CONT PERCENTILE_DISC PERCENT_RANK PI
    POSITION POW POWER PREVIOUS_DAY PROJECTION_CONSTRAINT QUARTER RADIANS RANDOM RANDSTR RANK
    RATIO_TO_REPORT REDUCE REGEXP REGEXP_COUNT REGEXP_EXTRACT_ALL REGEXP_INSTR REGEXP_LIKE
    REGEXP_REPLACE REGEXP_SUBSTR REGEXP_SUBSTR_ALL REGR_AVGX REGR_AVGY REGR_COUNT REGR_INTERCEPT
    REGR_R2 REGR_SLOPE REGR_SXX REGR_SXY REGR_SYY REGR_VALX REGR_VALY REPEAT REPLACE REVERSE RIGHT
    RLIKE ROUND ROW_NUMBER RPAD RTRIM RTRIMMED_LENGTH SECOND SEQ1 SEQ2 SEQ4 SEQ8 SHA1 SHA1_BINARY
    SHA1_HEX SHA2 SHA2_BINARY SHA2_HEX SIGN SIN SINH SKEW SOUNDEX SOUNDEX_P123 SPACE SPLIT
    SPLIT_PART SPLIT_TO_TABLE SQRT SQUARE STARTSWITH STDDEV STDDEV_POP STDDEV_SAMP STRIP_NULL_VALUE
    STRTOK STRTOK_SPLIT_TO_TABLE STRTOK_TO_ARRAY ST_AREA ST_ASBINARY ST_ASEWKB ST_ASEWKT
    ST_ASGEOJSON ST_ASTEXT ST_ASWKB ST_ASWKT ST_AZIMUTH ST_BUFFER ST_CENTROID ST_COLLECT
    ST_CONTAINS ST_COVEREDBY ST_COVERS ST_DIFFERENCE ST_DIMENSION ST_DISJOINT ST_DISTANCE
    ST_DWITHIN ST_ENDPOINT ST_ENVELOPE ST_GEOGFROMGEOHASH ST_GEOGPOINTFROMGEOHASH
    ST_GEOGRAPHYFROMWKB ST_GEOGRAPHYFROMWKT ST_GEOHASH ST_GEOMETRYFROMWKB ST_GEOMETRYFROMWKT
    ST_GEOMPOINT ST_INTERSECTION ST_INTERSECTION_AGG ST_INTERSECTS ST_ISVALID ST_LENGTH
    ST_MAKEGEOMPOINT ST_MAKELINE ST_MAKEPOINT ST_MAKEPOLYGON ST_NPOINTS ST_NUMPOINTS ST_PERIMETER
    ST_POINT ST_POINTN ST_POLYGON ST_SETSRID ST_SIMPLIFY ST_SRID ST_STARTPOINT ST_SYMDIFFERENCE
    ST_TRANSFORM ST_UNION ST_UNION_AGG ST_WITHIN ST_X ST_XMAX ST_XMIN ST_Y ST_YMAX ST_YMIN SUBSTR
    SUBSTRING SUM SYSDATE SYSTIMESTAMP TAN TANH TIME TIMEADD TIMEDIFF TIMESTAMPADD TIMESTAMPDIFF
    TIMESTAMP_FROM_PARTS TIME_FROM_PARTS TIME_SLICE TO_ARRAY TO_BINARY TO_BOOLEAN TO_CHAR TO_DATE
    TO_DECFLOAT TO_DECIMAL TO_DOUBLE TO_GEOGRAPHY TO_GEOMETRY TO_JSON TO_NUMBER TO_NUMERIC
    TO_OBJECT TO_TIME TO_TIMESTAMP TO_TIMESTAMP_LTZ TO_TIMESTAMP_NTZ TO_TIMESTAMP_TZ TO_UUID
    TO_VARCHAR TO_VARIANT TO_XML TRANSFORM TRANSLATE TRIM TRUNC TRUNCATE TRY_BASE64_DECODE_BINARY
    TRY_BASE64_DECODE_STRING TRY_CAST TRY_DECRYPT TRY_DECRYPT_RAW TRY_HEX_DECODE_BINARY
    TRY_HEX_DECODE_STRING TRY_PARSE_JSON TRY_TO_BINARY TRY_TO_BOOLEAN TRY_TO_DATE TRY_TO_DECFLOAT
    TRY_TO_DECIMAL TRY_TO_DOUBLE TRY_TO_GEOGRAPHY TRY_TO_GEOMETRY TRY_TO_NUMBER TRY_TO_NUMERIC
    TRY_TO_TIME TRY_TO_TIMESTAMP TRY_TO_TIMESTAMP_LTZ TRY_TO_TIMESTAMP_NTZ TRY_TO_TIMESTAMP_TZ
    TRY_TO_UUID TYPEOF UNICODE UNIFORM UPPER UUIDV7 UUID_STRING VARIANCE VARIANCE_POP VARIANCE_SAMP
    VAR_POP VAR_SAMP VECTOR_AVG VECTOR_COSINE_SIMILARITY VECTOR_INNER_PRODUCT VECTOR_L1_DISTANCE
    VECTOR_L2_DISTANCE VECTOR_MAX VECTOR_MIN VECTOR_SUM WEEK WEEKISO WEEKOFYEAR WIDTH_BUCKET XMLGET
    YEAR YEAROFWEEK YEAROFWEEKISO ZEROIFNULL ZIPF
    """.split())

#: Words whose answer hangs on the database a table is in, or on what its copy lacks: a tag set on
#: a source table or column after the clone, the database's name, a role of the source database
#: (a schema clone has none), the budget a privacy policy counts down, the next of a sequence, the
#: owner of the view a policy is read through (a clone keeps the owner of its time).
_DIFFER = frozenset("""
    CURRENT_DATABASE CURRENT_SCHEMA CURRENT_SCHEMAS CURRENT_STATEMENT INVOKER_ROLE
    IS_DATABASE_ROLE_IN_SESSION IS_GRANTED_TO_INVOKER_ROLE NEXTVAL PRIVACY_BUDGET SYSTEM$GET_TAG
    SYSTEM$GET_TAG_ON_CURRENT_COLUMN SYSTEM$GET_TAG_ON_CURRENT_TABLE
    """.split())

#: Words a view asks who is reading with. A policy is made to ask that; what it compares the
#: answer with is read there.
_WHO = frozenset("""
    CURRENT_ACCOUNT CURRENT_ACCOUNT_NAME CURRENT_AVAILABLE_ROLES CURRENT_CLIENT CURRENT_IP_ADDRESS
    CURRENT_ORGANIZATION_NAME CURRENT_ORGANIZATION_USER CURRENT_ROLE CURRENT_ROLE_TYPE
    CURRENT_SECONDARY_ROLES CURRENT_SESSION CURRENT_USER CURRENT_WAREHOUSE GETVARIABLE INVOKER_ROLE
    INVOKER_SHARE IS_APPLICATION_ROLE_IN_SESSION IS_DATABASE_ROLE_IN_SESSION
    IS_GRANTED_TO_INVOKER_ROLE IS_ROLE_IN_SESSION SYS_CONTEXT
    """.split())

#: Words Snowflake reserves, so none names a function: they may stand before a parenthesis.
_RESERVED = frozenset("""
    ALL AND ANY AS BETWEEN BY CASE DISTINCT ELSE EXISTS FROM GROUP HAVING ILIKE IN INTERSECT IS
    JOIN LATERAL LIKE MINUS NOT ON OR QUALIFY SAMPLE SELECT SOME TABLE TABLESAMPLE THEN UNION
    USING VALUES WHEN WHERE
    """.split())

#: Words of the grammar that are not reserved: sqlglot reads one of them as a call, or as a column
#: with aliases, wherever it is not in its place, and both are refused (:func:`_unknown_call`,
#: :func:`_why_unknown`).
_GRAMMAR = frozenset("""
    CUBE EXCEPT EXCLUDE LIMIT MATCH_CONDITION OVER PIVOT RENAME ROLLUP UNPIVOT
    """.split())

#: Types that take a length: harmless after ``::`` and after the ``AS`` of a cast.
_TYPES = frozenset("""
    ARRAY BINARY CHAR CHARACTER DEC DECIMAL MAP NCHAR NUMBER NUMERIC NVARCHAR OBJECT STRING TEXT TIME
    TIMESTAMP TIMESTAMP_LTZ TIMESTAMP_NTZ TIMESTAMP_TZ VARBINARY VARCHAR VECTOR
    """.split())

#: What ``TABLE(...)`` may call.
_TABLE_FUNCTIONS = frozenset({"FLATTEN", "GENERATOR", "SPLIT_TO_TABLE", "STRTOK_SPLIT_TO_TABLE"})

_WORD = re.compile(r"[^\W\d][\w$]*")
#: Characters one reader takes for the end of a line, and so of a comment, and another does not.
_LINE_ENDS = re.compile("[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


class _Text(NamedTuple):
    query: Any
    tokens: List[Any]


def _read(text: str) -> Optional[_Text]:
    """``text``, one query, as a tree and as tokens, or ``None`` when sqlglot cannot read it."""
    if _LINE_ENDS.search(text):
        return None
    try:
        import sqlglot
        from sqlglot import exp

        statements = sqlglot.parse(text, read="snowflake")
        if len(statements) != 1 or not isinstance(statements[0], exp.Query):
            return None
        return _Text(statements[0], sqlglot.tokenize(text, read="snowflake"))
    except Exception:  # noqa: BLE001 - whatever stops the reading, nobody knows what it reads
        return None


def _unknown_call(text: _Text) -> Optional[str]:
    """The first name called in ``text`` that is not a Snowflake function forge knows."""
    from sqlglot import TokenType, exp

    for node in text.query.find_all(exp.Anonymous):
        if node.name.upper() not in _FUNCTIONS:
            return str(node.name)
    # ``FROM t (a, b)`` and ``WITH c (a, b) AS`` name columns: as many of a name are no call.
    named = Counter(a.name for a in text.query.find_all(exp.TableAlias) if a.columns)
    for at, (called, following) in enumerate(zip(text.tokens, text.tokens[1:], strict=False)):
        if following.token_type is not TokenType.L_PAREN:
            continue
        name, before = str(called.text), text.tokens[at - 1] if at else None
        quoted = called.token_type is TokenType.IDENTIFIER
        if called.token_type is TokenType.STRING or not (quoted or _WORD.fullmatch(name)):
            continue
        if named[name] > 0:
            named[name] -= 1
            continue
        if quoted or (before is not None and before.token_type is TokenType.DOT):
            return name
        upper = name.upper()
        cast = before is not None and before.token_type in (TokenType.DCOLON, TokenType.ALIAS)
        if upper == "TABLE":
            inner = text.tokens[at + 2] if at + 2 < len(text.tokens) else None
            if inner is None or str(inner.text).upper() not in _TABLE_FUNCTIONS:
                return name
        elif upper not in _FUNCTIONS | _RESERVED | _GRAMMAR and not (cast and upper in _TYPES):
            return name
    return None


def _word_of(text: _Text, words: "frozenset[str]") -> Optional[str]:
    """The first of ``words`` in ``text``, called or not, outside a string."""
    from sqlglot import TokenType

    for token in text.tokens:
        if token.token_type is not TokenType.STRING and str(token.text).upper() in words:
            return str(token.text)
    return None


def _sources_are_known(query: Any) -> bool:
    """Whether everything ``query`` selects from is a table, a query, listed values or a call:
    ``TABLE('MAP')``, ``TABLE(MAP)`` and ``TABLE($T)`` name a table without one in the tree."""
    from sqlglot import exp

    plain = (exp.Table, exp.Subquery, exp.Values)
    called = (exp.TableFromRows, exp.Lateral)
    return (
        all(isinstance(n.this, (*plain, *called)) for n in query.find_all(exp.From, exp.Join))
        and all(isinstance(n.this, (exp.Func, exp.Subquery)) for n in query.find_all(*called))
        and all(isinstance(t.this, exp.Identifier) for t in query.find_all(exp.Table))
    )


def _database(table: Any) -> str:
    """The database ``table`` names, as Snowflake reads it, or ``""``."""
    named = table.args.get("catalog")
    if named is None:
        return ""
    return str(named.name) if named.args.get("quoted") else str(named.name).upper()


def _is_named_above(table: Any) -> bool:
    """Whether ``table`` is a name a ``WITH`` around it gives to a query. The query of a name does
    not see that name, nor a later one: there it is a table, as in ``WITH T AS (SELECT * FROM T)``.
    """
    from sqlglot import exp

    def spelled(identifier: Any) -> str:
        text = str(identifier.name)
        return text if identifier.args.get("quoted") else text.upper()

    if len(table.parts) != 1:
        return False
    inside, above = table, table.parent
    while above is not None:
        # What a WITH names is seen by the query it stands in, and by the names after it.
        clause = above if isinstance(above, exp.With) else None
        if clause is None and isinstance(above, exp.Query) and not isinstance(inside, exp.With):
            clause = next((c for c in above.iter_expressions() if isinstance(c, exp.With)), None)
        for named in clause.expressions if clause is not None else ():
            if named is inside:
                break
            alias = named.args.get("alias")
            if alias is not None and spelled(alias.this) == spelled(table.this):
                return True
        inside, above = above, above.parent
    return False


def _name_in_preview(query: Any) -> Optional[str]:
    """The first table ``query`` names without a database, or in a preview, or ``None``."""
    from sqlglot import exp

    for table in query.find_all(exp.Table):
        if _is_named_above(table):
            continue
        database = _database(table)
        if not database or pe.parse_preview_database_name(database) is not None:
            return ".".join(part.name for part in table.parts)
    return None


def _why_unknown(text: _Text) -> Optional[str]:
    """What a policy and a view are both held back for, or ``None``."""
    from sqlglot import exp

    if text.query.find(exp.Aliases) is not None:
        return UNREADABLE
    differs = _word_of(text, _DIFFER)
    if differs is not None:
        return f"calls {differs}, whose answer can differ in the preview"
    called = _unknown_call(text)
    if called is not None:
        return f"calls {called}, which forge does not know as a Snowflake function"
    return None if _sources_are_known(text.query) else UNREADABLE


def why_held_back(body: str) -> Optional[str]:
    """Why a policy with this ``body`` may answer differently in the preview, to follow the
    policy's name in a sentence, or ``None`` when it cannot. A body that cannot be read is never
    repeated: it may hold a value the policy compares with."""
    # A body is one expression, so it is read as the one column of a query.
    text = _read(f"SELECT {body}") if body.strip() else None
    if text is None:
        return UNREADABLE
    reason = _why_unknown(text)
    if reason is not None:
        return reason
    name = _name_in_preview(text.query)
    return None if name is None else f"looks up {name} in the preview"


def query_of_view(text: str) -> Optional[str]:
    """What follows ``AS`` in the ``CREATE ... VIEW`` statement ``SHOW VIEWS`` gives, or ``None``
    for a text that is not one: it is empty for a role that may not see it."""
    try:
        import sqlglot
        from sqlglot import TokenType

        tokens = sqlglot.tokenize(text, read="snowflake")
    except Exception:  # noqa: BLE001 - a text nobody can cut into words is not read either
        return None
    if not tokens or str(tokens[0].text).upper() != "CREATE":
        return None
    depth = 0
    for token, following in zip(tokens, tokens[1:], strict=False):
        if token.token_type is TokenType.L_PAREN:
            depth += 1
        elif token.token_type is TokenType.R_PAREN:
            depth -= 1
        elif token.token_type is TokenType.ALIAS and depth == 0:
            return text[following.start :].strip()
    return None


def why_view_held_back(text: str) -> Optional[str]:
    """Why a view with this ``text`` may show its reader something else in the preview, to follow
    "its text" in a sentence, or ``None`` when it cannot. The rows of its tables are the copy's;
    what must not differ is which of them a reader is shown."""
    from sqlglot import exp

    query = query_of_view(text)
    read = _read(query) if query else None
    if read is None:
        return UNREADABLE
    reason = _why_unknown(read)
    if reason is not None:
        return reason
    asks, name = _word_of(read, _WHO), _name_in_preview(read.query)
    if asks is not None and name is not None:
        return f"asks who is reading ({asks}) and reads {name} in the preview"
    if any(t.db.upper() == "INFORMATION_SCHEMA" for t in read.query.find_all(exp.Table)):
        return "reads INFORMATION_SCHEMA, whose answer can differ in the preview"
    return None


#: What GET_DDL writes in place of a policy or a tag the role may not see: ``#UNKNOWN_POLICY``,
#: ``#UNKNOWN_TAG='#UNKNOWN_VALUE'``
#: (https://docs.snowflake.com/en/sql-reference/functions/get_ddl#usage-notes), in lower case
#: where it was measured. Any other word that starts like them counts too.
_HIDDEN = "#unknown_"


def why_hidden(ddl: str) -> Optional[str]:
    """Why the ``GET_DDL`` of a table or view leaves its policies open, or ``None``."""
    if not ddl.strip():
        return "its definition, or that of its source, cannot be read by the running role"
    if _HIDDEN in ddl.lower():
        return "it or its source carries a policy or a tag the running role may not see"
    return None


def container_hides(ddl: str, kind: str) -> bool:
    """Whether the ``GET_DDL`` of a schema or database (``kind``) hides a tag set on it, or says
    nothing. It holds every object inside as well, so only the statements that make or alter the
    container itself count: without one it is not known what the container carries."""
    statements = re.finditer(
        rf"\b(?:alter|create(?:\s+or\s+replace)?(?:\s+transient)?)\s+{kind}\b"
        r"(?:(?!^\s*(?:alter|create)\b).)*",  # up to the next statement
        ddl,
        re.IGNORECASE | re.DOTALL | re.MULTILINE,
    )
    own = [s.group().lower() for s in statements]
    return not own or any(_HIDDEN in s for s in own)
