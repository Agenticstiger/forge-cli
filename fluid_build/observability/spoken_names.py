# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The names of a credential as people write them: ``bearer token: ...``, ``API key: ...``.

The redactor's rules know a name as one word (``api_key``). A sentence, and a server's error
message, writes it with a space. :func:`join_spoken_names` writes such a name as one word before the
redactor's rules run, so they read its value as they read any other (quotes, escapes, JSON), and
:func:`give_spoken_names_back` puts the name as written back after them.

A name is joined only when a value follows it: a run with a digit in it, or one that mixes its
letters as a generated key does. What says that there is none (``required``, ``see 1Password``), what
stands for one (``<your-key>``, ``${API_KEY}``), an algorithm, a date and a key's file stay readable.
``account key`` is not in the list: it is a column's name as often.

``util/prose_masking.py``, which judges published texts, shares the parts below for its own rules.
"""

from __future__ import annotations

import functools
import re
from typing import Dict, Tuple

#: The end of a value: what may close a sentence, then a space or the end of the text.
END = r"(?=[\"'`)\].,;!?*_]{0,16}(?:\s|$))"
#: A word after which the sentence goes on with another one in small letters.
GOES_ON = r"(?=[ \t]+[a-z]{1,15}" + END + r")"
WORD_THAT_GOES_ON = (
    r"[\"'`(\[]?(?:[A-Za-z][a-z]{0,14}|[A-Z]{2,5}|(?:AES|RSA|SHA)-\d{1,4}|OAuth2?)[\"'`)\]]?"
    + GOES_ON
)
#: ``<your-password>``
STANDS_FOR_ONE = r"<[a-z]+(?:[ _-][a-z]+)*>"
NO_VALUE = (
    r"(?:(?i:required|optional|none|null|true|false|yes|no|hidden|masked|redacted|encrypted|hashed"
    r"|unknown|unset|n/a)|" + STANDS_FOR_ONE + r"|\$\{[A-Z][A-Z0-9_]*\}|\$[A-Z]+(?:_[A-Z0-9]+)*"
    r"|\*{3,64}|x{4,64}|\.{3}|\d{1,3}|projects/[\w-]{1,128}/secrets/[\w/-]{1,256})" + END
)
KIND = r"(?i:auth|authentication|authorization|tokens?|credentials?)"

# After a line break that a JSON text or a repr writes as ``\n``, too.
_START = r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
_SCHEME_NAME = r"(?i:bearer|basic)\s{1,8}" + KIND
_KEY_NAME = (
    r"(?i:api|access|private|secret|signing|secret[ \t]access|hmac|integration|genie|distortion)"
    r"[ \t]{1,4}(?i:keys?|token)"
)
#: The words before it in a member's name: ``{"AWS secret access key": ...}``. No sign-in's
#: scheme, and a digit only in a short one (``S3``), so that no value is taken for a word.
_WORDS_BEFORE = (
    r"(?:(?<=[\"'])(?:(?!(?i:bearer|basic)\b)(?:(?:[^\W\d]|-){1,32}|[\w-]{1,4})[ \t]){1,3})?"
)
_SIGN = r"[\"'`]?\s{0,8}(?:=>|[:=])\s{0,8}"
#: Before the value itself: a bytes literal, ``SecretStr('...')``.
_WRAPPED = r"(?:[A-Za-z]{1,32}\(|[bru]{1,2}(?=[\"']))?"
_TELLS_OF_NONE = (
    r"(?:(?![\"'`])"
    + WORD_THAT_GOES_ON
    + r"|[\"'`]?(?:"
    + NO_VALUE
    + r"|\$\{|\{\{|\$[A-Z][A-Z0-9_]{0,128}\b|<[\w -]{1,64}>|\d{1,8}-[a-z]{1,16}\b"
    r"|HTTP/\d|\d{4}-\d\d-\d\d"
    r"|(?i:hmac|rsa|ecdsa|ed|aes|sha)[-_]?(?:(?i:sha)[-_]?)?\d{0,5}(?:[-_](?i:gcm|cbc|ctr))?"
    + END
    + r"|[\w.~/-]{1,256}\.(?i:pem|p8|p12|pfx|key|pub|crt|cer|json|ya?ml|txt|env)"
    + END
    + r"))"
)
_GENERATED = (
    r"(?=\S{16})(?=(?:[A-Za-z]{0,16}?[a-z][A-Z]){4})(?![A-Za-z]{1,128}(?:Exception|Error)\b)"
)


def _value(least: int) -> str:
    """What a value of ``least`` characters or more begins with: a quoted text, an object, or a
    run without a space."""

    def quoted(quote: str) -> str:
        inside = rf"(?:[^{quote}\\\r\n]|\\.)"
        return rf"{quote}(?={inside}{{{least}}})(?={inside}{{0,256}}?\d)"

    return (
        rf"(?!{_TELLS_OF_NONE})(?={_WRAPPED}(?:"
        + "|".join(quoted(quote) for quote in "\"'`")
        + r"|\{(?=[^}]{8,1024})(?=[^}]{0,1024}\d)"
        + rf"|(?![\"'`{{])(?=\S{{{least}}})(?=[^\s,;]{{0,256}}\d)|[\"'`]?{_GENERATED}))"
    )


@functools.lru_cache(maxsize=None)
def compiled(pattern: str) -> "re.Pattern[str]":
    """``pattern`` at its first use. Every command loads this module, and most need none of them."""
    return re.compile(pattern)


#: What a layer has masked already. The rule for ``Bearer <value>`` would take the name before it.
_MASKED = r"[\"'`]?(?:\*{3}REDACTED|\[REDACTED|<redacted>)"
_NAMED = (
    _START
    + r"(?:(?P<scheme>"
    + _WORDS_BEFORE
    + _SCHEME_NAME
    + r")(?="
    + _SIGN
    + r"(?:"
    + _MASKED
    + r"|"
    + _value(6)
    + r"))|(?P<key>"
    + _WORDS_BEFORE
    + _KEY_NAME
    + r")(?="
    + _SIGN
    + _value(8)
    + r"))"
)
#: A list of them, which the redactor reads up to its first comma: masked as one.
_LISTED = (
    _START
    + r"(?P<name>"
    + _WORDS_BEFORE
    + r"(?:"
    + _SCHEME_NAME
    + r"|"
    + _KEY_NAME
    + r"))(?P<sign>"
    + _SIGN
    + r")\[(?=[^\[\]]{0,1024}\d)(?=[^\[\]]{0,1024}?[^\s,\[\]]{8})[^\[\]]{8,1024}\]"
)
#: A run longer than the 256 characters that the redactor reads of a value with no quotes.
_LONG = (
    _START
    + r"(?P<name>"
    + _SCHEME_NAME
    + r"|"
    + _KEY_NAME
    + r")(?P<sign>"
    + _SIGN
    + r")(?=[^\s\"'`]{0,256}\d)[^\s\"'`]{200,}"
)
#: ``Invalid bearer token 7f3a...``: with no sign, only what is long and holds letters and digits.
_UNSIGNED = (
    _START
    + r"(?P<name>(?i:bearer)\s{1,8}"
    + KIND
    + r")(?P<gap>\s{1,8}[\"'`]?)(?=[\w.+/=~-]{0,64}\d)(?=[\w.+/=~-]{0,64}[A-Za-z])[\w.+/=~-]{16,}"
)
_JOINED = "fluid_said_{}_api_key"
_JOINED_RE = re.compile(r"fluid_said_(\d{1,9})_api_key")
_JOINED_BEFORE = re.compile(r"fluid_said_(\d{1,6})_api_key")


def join_spoken_names(text: str, mark: str) -> Tuple[str, Dict[int, str]]:
    """``text`` with each such name that a value follows written as one word, and the names by the
    number in that word. Most lines hold none of the words, and for them this is one look at the
    text."""
    lowered = text.lower()
    schemes = "bearer" in lowered or "basic" in lowered
    if not schemes and " key" not in lowered and " token" not in lowered:
        return text, {}
    names: Dict[int, str] = {}
    # Past every number that the text itself, or a caller that joined it first, holds.
    first = max((int(found) + 1 for found in _JOINED_BEFORE.findall(text)), default=0)

    def joined(name: str) -> str:
        number = first + len(names)
        names[number] = name
        return _JOINED.format(number)

    def listed(match: "re.Match[str]") -> str:
        # A member's value stays a string, so a JSON text that parsed still does.
        quote = match["sign"][0] if match["sign"][0] in "\"'" else ""
        return f"{joined(match['name'])}{match['sign']}{quote}{mark}{quote}"

    text = compiled(_LISTED).sub(listed, text)
    text = compiled(_LONG).sub(listed, text)
    text = compiled(_NAMED).sub(lambda match: joined(match["scheme"] or match["key"]), text)
    if schemes:
        text = compiled(_UNSIGNED).sub(
            lambda match: joined(match["name"]) + match["gap"] + mark, text
        )
    return text, names


def give_spoken_names_back(text: str, names: Dict[int, str]) -> str:
    """``text`` with the ``names`` of :func:`join_spoken_names` as they were written."""
    if not names:
        return text

    return _JOINED_RE.sub(lambda match: names.get(int(match[1]), match[0]), text)


_BEFORE_AN_ARGUMENT = (
    r"(?:" + _SCHEME_NAME + r"|" + _KEY_NAME + r")(?:" + _SIGN + r"|\s{1,8})[^%\r\n]{0,64}%"
)


def names_an_argument(template: str) -> bool:
    """Whether a log template holds such a name before a placeholder (``API key: %s``)."""
    lowered = template.lower()
    if not any(word in lowered for word in ("key", "token", "bearer", "basic")):
        return False
    return compiled(_BEFORE_AN_ARGUMENT).search(template) is not None


__all__ = [
    "END",
    "GOES_ON",
    "KIND",
    "NO_VALUE",
    "STANDS_FOR_ONE",
    "WORD_THAT_GOES_ON",
    "compiled",
    "give_spoken_names_back",
    "join_spoken_names",
    "names_an_argument",
]
