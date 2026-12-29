# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A credential as a SQL statement sets it: its word, then a quoted text, with no ``=`` or ``:``.

``ALTER ROLE x PASSWORD '...'``, ``CREATE USER x IDENTIFIED BY '...'``, ``SECRET_ACCESS_KEY '...'``
and ``CREATE SECRET s (TYPE s3, SECRET '...')``. The redactor's core runs
:func:`mask_sql_credentials` for every layer.

``secret``, ``token`` and ``credentials`` stand before the name of a thing as often (``unexpected
token 'SELECT'``, ``secret 'garden/db' not found``), so alone they count only as an entry of a list
in parentheses. ``identified by`` is English too (``a bed is identified by 'bed_id'``), so in small
letters it counts only in a text that creates or changes a user or grants something. A text in
double quotes after a column's name is its alias, so double quotes count after ``IDENTIFIED BY``
only.
"""

from __future__ import annotations

import functools
import re

#: White space, also as a JSON text or a repr writes a line break and a tab.
_GAP = r"(?: \s | \\{1,2}[nrt] )"
#: The start of a word, also right after a line break written that way.
_START = r"(?: \b | (?<=\\[nrt]) )"
#: Words after which SQL writes the credential.
_WORD = r"""
    (?:[a-z0-9_]{0,64}_)?(?:password|passwd|passphrase)
    | (?:aws_)?secret_access_key | master_symmetric_key
    | (?:account|api|private|secret)_key
    | (?:access|auth|bearer|oauth|refresh|sas|security|session)_token
    | client_secret | connection_string
"""
#: Words that count inside a list in parentheses.
_LISTED_WORD = r"secret | token | credentials"
_IDENTIFIED = (
    rf"""identified {_GAP}{{1,32}} (?:with {_GAP}{{1,32}} [\w"'`]{{1,64}} {_GAP}{{1,32}})? by"""
)
#: Not the whole of a quoted text that is no value: what stands for one, or a word that says so. Nor
#: the code after a text that ends on such a word (``concat('Your password ', name, '.')``). After a
#: ``+``, which a generated password may start with, only a name that goes on as code does. One
#: that mixes capital and small letters and digits between two signs with no space is taken for a
#: password, and an ``@name`` for code only after a space.
_A_VALUE = r"""
    (?! (?: \{\{[^{}\r\n]{1,256}\}\} | (?-i:\$\{?[A-Z][A-Z0-9_]{0,128}\}?) | <[^<>'"\r\n]{1,64}>
        | %s | %\(\w{1,64}\)s | \*{3,64}
        | required | optional | none | null | hidden | masked | redacted | encrypted | unknown
        | unset ) (?: ['"\\] | \$\$ ) )
    (?! \s{0,8} (?: , \s | , \w{1,64} \s? [,)] | \) (?: \s | $ )
        | \|\| (?: \s | [\w.]{1,64} \s? (?: \|\| | [+;,()] ) )
        | (?! (?-i: \+ (?=[\w.]{0,127}[a-z]) (?=[\w.]{0,127}[A-Z]) (?=[\w.]{0,127}\d) )
              [\w.]{8,128} \+ ['"\\] )
          \+ (?: \s{0,8} [a-z_] | \s{1,8} @[a-z_] ) [\w.]{0,127} (?: \s? \( [^'"()\r\n]{0,64} \) )?
            (?: \s{0,8} \+ \s{0,8} ['"\\] | \s{1,8} (?: from | as | where | then | else | end ) \b
              | (?<=\w) \s{0,8} [,;)] (?: \s | $ ) ) ) )
"""
#: A text in single quotes as SQL writes it (``it''s``), one that ends on a backslash, doubled as
#: it stands in a YAML string, escaped as it stands in a repr, and in PostgreSQL's dollar quotes.
_SINGLE = rf"""
    (?: (?:[en]|u&)? '(?!'[^']) {_A_VALUE}
            (?P<plain> (?:[^'\\\r\n]|\\.|''){{1,2048}} | [^'\r\n]{{1,2048}}\\ ) '(?!')
      | ''(?![\s,;)']) {_A_VALUE} (?P<doubled> (?:[^'\r\n]|''''){{1,2048}} ) ''
      | \\' {_A_VALUE} (?P<escaped> [^'\\\r\n]{{1,2048}} ) \\'
      | \$(?P<tag>\w{{0,32}})\$ {_A_VALUE} (?P<dollars> (?:[^$\r\n]|\$(?!(?P=tag)\$)){{1,2048}} )
            \$(?P=tag)\$ )
"""
#: The same in double quotes, plain or escaped as in a JSON string.
_DOUBLE = rf"""
    (?: " {_A_VALUE} (?P<quoted> (?:[^"\\\r\n]|\\.){{1,2048}} ) "
      | \\" {_A_VALUE} (?P<quoted_escaped> [^"\\\r\n]{{1,2048}} ) \\" )
"""


@functools.lru_cache(maxsize=None)
def _rule(pattern: str) -> "re.Pattern[str]":
    """``pattern`` at its first use. Every command loads this module, and most need none of them."""
    return re.compile(pattern, re.I | re.X)


_SET = rf"{_START} (?: {_WORD} ) {_GAP}{{1,32}} {_SINGLE}"
_IDENTIFIED_BY = rf"{_START} {_IDENTIFIED} {_GAP}{{1,32}} (?: {_SINGLE} | {_DOUBLE} )"
_LISTED = (
    rf"(?<=[(,]) {_GAP}{{0,64}} (?: --[^\r\n]{{0,128}}(?:[\r\n]|\\{{1,2}}[nr]) {_GAP}{{0,64}} )? (?: {_LISTED_WORD} ) {_GAP}{{1,32}} {_SINGLE}"
    rf" (?= {_GAP}{{0,64}} (?: [,)] | -- | /\* ) )"
)
_ABOUT_A_USER = (
    rf"{_START} (?: (?:create|alter|replace) \s{{1,32}} (?:or \s{{1,32}} replace \s{{1,32}})?"
    r" (?:user|role) \b"
    r" | grant \b [^;]{1,256}? \b to \s{1,32} (?!(?:are|is|be|was|were)\b) \S{1,128} "
    rf"{_GAP}{{1,32}} identified )"
)


def _value_of(match: "re.Match[str]") -> str:
    """The name of the group that holds the value."""
    return next(name for name, value in match.groupdict().items() if value and name != "tag")


def mask_sql_credentials(text: str, mark: str) -> str:
    """``text`` with the credential after each such word replaced by ``mark``. A line without a
    quoted text or without one of the words costs one look."""
    if "'" not in text and '"' not in text and "$" not in text:
        return text

    def masked(match: "re.Match[str]") -> str:
        value = _value_of(match)
        before = text[match.start() : match.start(value)]
        return before + mark + text[match.end(value) : match.end()]

    def identified(match: "re.Match[str]") -> str:
        return masked(match) if about_a_user or match.group(0)[:10].isupper() else match.group(0)

    def listed(match: "re.Match[str]") -> str:
        # ``(line 3, token 'SELECT')`` names a word of the statement, ``'from_date'`` a column.
        value = match.group(_value_of(match))
        a_column = "_" in value and "token" in match.group(0)[: -len(value)].lower()
        word = value.replace("_", "").isalpha() and (value.isupper() or a_column)
        told = any(char.isdigit() for char in value) or len(value) >= 8
        return masked(match) if told and not word else match.group(0)

    lowered = text.lower()
    if any(word in lowered for word in ("pass", "_key", "_token", "_secret", "_string")):
        text = _rule(_SET).sub(masked, text)
    if "identified" in lowered:
        about_a_user = _rule(_ABOUT_A_USER).search(text) is not None
        text = _rule(_IDENTIFIED_BY).sub(identified, text)
    if any(word in lowered for word in ("secret", "token", "credentials")):
        text = _rule(_LISTED).sub(listed, text)
    return text


_QUOTED_ARGUMENT = (
    rf"{_START} (?: {_WORD} | {_LISTED_WORD} | {_IDENTIFIED} ) {_GAP}{{1,32}}"
    r" (?: (?:[en]|u&)? (?: \\?['\"] | \$\w{0,32}\$ ) [^'\"\r\n]{0,64} )? %"
)


def sets_an_argument(template: str) -> bool:
    """Whether a log template may set a credential from an argument (``PASSWORD '%s'``), which can
    bring its quotes along (``PASSWORD %r``)."""
    lowered = template.lower()
    words = ("pass", "_key", "token", "secret", "credentials", "connection_string", "identified")
    if not any(word in lowered for word in words):
        return False
    return _rule(_QUOTED_ARGUMENT).search(template) is not None


__all__ = ["mask_sql_credentials", "sets_an_argument"]
