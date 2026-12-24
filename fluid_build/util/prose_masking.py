# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A credential in a sentence for people, or in a label.

The redactor's rules are written for logs, where masking too much costs little. A description or
a label is published, and people wrote it: "password: ask the garden team" holds no password. So
a value the redactor would mask is let through when the whole of it, up to the next space, is
one of these, and nothing else is:

* a word that says there is no value (``required``), or what stands for one (``<your-password>``,
  ``${DB_PASSWORD}``, ``****``);
* a word of letters after which the sentence goes on with another (``ask the``);
* the name of a thing: an ARN, or a text that is as a whole a name of words (a table's name that
  begins like a token does).
"""

from __future__ import annotations

import functools
import os
import re
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, List, Tuple

from fluid_build.observability.spoken_names import (
    END,
    GOES_ON,
    KIND,
    NO_VALUE,
    STANDS_FOR_ONE,
    WORD_THAT_GOES_ON,
    compiled,
    give_spoken_names_back,
    join_spoken_names,
)
from fluid_build.observability.sql_credentials import mask_sql_credentials

from .masked_values import (
    _KEY_WORDS,
    _PLACEHOLDER,
    _RANDOM,
    _STAND_IN,
    REDACTED,
    _is_secret_text,
    _last_word,
    _map_strings,
    _published,
)

#: A text with none of these holds no credential's shape: it is not judged further.
_MAY_HOLD_ONE = re.compile(r"[:=@]|--|\S{16}|(?i:bearer|basic)")
#: ``password: ``, ``token = ``, and ``password=`` before what is no value.
_KEYED = (
    r"(?P<key>[\w\"'`])(?:(?:\s*:\s+|\s+=\s+)" + WORD_THAT_GOES_ON + r"|"
    r"\s*[:=]\s*" + NO_VALUE + r")"
)
#: ``the --password flag``
_FLAG = (
    r"(?<![\w-])--(?=[\w-]+[\"'`]?" + GOES_ON + r"[ \t]+[a-z]{2,15}[ \t]+[a-z]{1,15}" + END + r")"
)
_SCHEME = (
    r"\b(?:[Aa]uthorization\s*:\s*)?(?:[Bb]earer|BEARER|[Bb]asic|BASIC)\s+(?:"
    r"(?:"
    + KIND
    + r"|(?i:schemes?|headers?|access|login|type|jwt)|"
    + STANDS_FOR_ONE
    + r")"
    + END
    + r"|"
    + KIND
    + r"\s*[:=]\s*(?="
    + WORD_THAT_GOES_ON
    + r"|"
    + NO_VALUE
    + r")|[a-z]{2,15}"
    + GOES_ON
    + r")"
)
#: ``bearer token: Zx81...``: the redactor takes the word after ``bearer`` for the value.
_SCHEME_VALUE = (
    r"(?P<head>\b(?i:bearer|basic)\s+"
    + KIND
    + r"(?:\s*[:=]\s*(?!"
    + WORD_THAT_GOES_ON
    + r"|"
    + NO_VALUE
    + r")(?=\S{4})|\s+(?=[\"'`]?[\w.+/=-]{8,512}(?:[\"'`.,;)]|\s|$))"
    r"(?:(?=\S{0,64}\d)|(?=\S{16})(?=\S{0,64}[a-z][A-Z])))[\"'`]?)[^\s\"'`]+"
)
#: ``API key: Zx81...``: the redactor knows the name as one word (``api_key``) only. Not ``account
#: key``, which is a column as often.
_SPACED_KEY = (
    r"(?P<head>\b(?i:api|access|private|secret|signing|secret access) (?i:keys?|token)\s*[:=]\s*(?!"
    + WORD_THAT_GOES_ON
    + r"|"
    + NO_VALUE
    + r"|\d+-[a-z]+\b)[\"'`]?(?=\S{8})(?=\S{0,64}\d))[^\s\"'`]+"
)
#: The mark that ends a bold key, which the redactor takes for the value: ``**Password:** ...``.
_MARKUP = re.compile(r"(?<=[:=])[*_]{1,3}(?=\s)")
_ARN = (
    r"\barn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:[0-9]*:[\w/.*+@-]{1,512}(?::[\w/.*+@-]{1,256}){0,4}"
    + END
)
#: As a whole text: words and small numbers joined by one sign (``sk-garden-readings-daily``).
_NAME = re.compile(r"[A-Za-z]{2,14}(?:[-_](?:[a-z]{2,14}|v?\d{1,4})){2,}")
#: What a value goes on with after the sign a log's value ends at: ``Garden,4471``. The next
#: field of a connection string (``;Port=5432``) is none of it.
_TAIL = re.compile(re.escape(REDACTED) + r"[,;\]}](?![\w .-]+=)[^\s\"']+")
#: Words in small letters, one or several joined: as a secret, no reason to hide them in a text.
_WORDS = re.compile(r"[a-z]+(?:[-_ ][a-z]+)*")
#: The last word of a key that names something about a credential: ``auth_profile``.
_ABOUT = frozenset(
    {"audience", "column", "columns", "header", "issuer", "model", "policy", "profile", "role"}
    | {"schema", "scope", "scopes"}
)
_PASSWORDS = frozenset({"pass", "passphrase", "passwd", "password", "passwords", "pwd"})


def text_secrets(contract: Any) -> Tuple[str, ...]:
    """What is looked for in the texts of ``contract`` to mask it: :func:`own_secrets`, and what
    this process knows, unless a host runs it for one of several callers: what one of them gets
    depends on nothing of another's."""
    from fluid_build.observability import secret_redactor as redactor

    own = own_secrets(contract)
    if _HOSTED:
        return own
    known = {s for s in redactor._known_secrets if len(s) >= 6 and not _WORDS.fullmatch(s)}
    return _longest_first({*own, *known})


def own_secrets(contract: Any) -> Tuple[str, ...]:
    """What may decide a refusal or a warning: the values ``contract`` holds under a credential's
    key, and those of this run's environment, unless a host runs it for one of several callers
    (:func:`hosted`). Not a word any text may hold: a developer's ``password: postgres`` or
    ``routingKey: garden-beds`` would hide the word, and refuse the label ``postgresql``."""
    held: List[str] = [] if _HOSTED else _of_the_environment()

    def keep(key: Any, text: str) -> str:
        name = _without_ordinary_words(key, text)
        if not _PLACEHOLDER.search(text) and _is_secret_text(name, text) and _tells(name, text):
            held.append(text)
        return text

    _map_strings(contract, keep)
    return _longest_first(held)


#: How many calls of a host are running (``engine.py``).
_HOSTED: List[None] = []


@contextmanager
def hosted() -> Iterator[None]:
    """While a host runs a call for one of its callers: the environment is the host's, and decides
    nothing about the caller's contract."""
    _HOSTED.append(None)
    try:
        yield
    finally:
        _HOSTED.pop()


def _of_the_environment() -> List[str]:
    from fluid_build.observability import secret_redactor as redactor

    return [
        value
        for name, value in os.environ.items()
        if name.upper().endswith(redactor._SECRET_ENV_SUFFIXES)
        and len(value) >= 6
        and redactor._acceptable_secret(value, credential_key=True) is not None
        and not _WORDS.fullmatch(value)
    ]


def _longest_first(secrets: Iterable[str]) -> Tuple[str, ...]:
    return tuple(sorted(set(secrets), key=lambda s: (-len(s), s)))


#: Words of a label's name that are ordinary as well, beside the redactor's ``ORDINARY_WORDS``.
_ORDINARY_IN_A_LABEL = frozenset(
    {"authoring", "authorship", "authoritative", "credentialed", "secretariat"}
    | {"tokenization", "tokenizing", "tokenisation", "tokenised"}
)


def _without_ordinary_words(key: Any, text: str) -> Any:
    """``key`` less its ordinary words: what is left of ``db_author_password`` is still a
    password's name, and nothing of ``author_team`` is a credential's. The name stays whole when
    a key is among what is left (``tokenization_key``), or when ``text`` is nothing anyone says."""
    from fluid_build.observability.secret_redactor import ORDINARY_WORDS

    words = _KEY_WORDS.findall(key) if isinstance(key, str) else []
    rest = [w for w in words if w.lower() not in ORDINARY_WORDS | _ORDINARY_IN_A_LABEL]
    a_key = not {w.lower() for w in rest}.isdisjoint({"key", "keys"})
    if len(rest) == len(words) or a_key or _RANDOM.fullmatch(text):
        return key
    return "_".join(rest)


def _tells(key: Any, text: str) -> bool:
    """Whether ``text`` under ``key`` is told from an ordinary word."""
    if _last_word(key) in _ABOUT:
        return False
    if _names_a_way(key):
        # ``authentication: SASL_SSL`` is a way to sign in, unless it is nothing anyone says.
        return (
            re.fullmatch(r"(?=\D*\d)(?=[^a-z]*[a-z])(?=[^A-Z]*[A-Z])[\w+=-]{12,}", text) is not None
        )
    if _WORDS.fullmatch(text):
        return _last_word(key) in _PASSWORDS and len(text) > 10
    # ``Zq9!x``: short, and of more than one kind of character.
    kinds = sum(bool(re.search(kind, text)) for kind in (r"[a-z]", r"[A-Z]", r"\d", r"[^\w\s]"))
    return len(text) >= 6 or (len(text) >= 4 and kinds > 1)


def _names_a_way(key: Any) -> bool:
    from fluid_build.observability.secret_redactor import is_auth_mode_key_name

    return _last_word(key) in ("auth", "authentication", "authorization") or (
        isinstance(key, str) and is_auth_mode_key_name(key)
    )


@functools.lru_cache(maxsize=256)
def _literal(secret: str) -> "re.Pattern[str]":
    """``secret`` as it stands in a text or a URL; a short one only as a whole word."""
    from fluid_build.observability.secret_redactor import _url_spellings

    spelled = "|".join(re.escape(s) for s in (secret, *_url_spellings(secret)))
    return re.compile(rf"(?<!\w)(?:{spelled})(?!\w)" if len(secret) < 6 else spelled)


def mask_prose(text: str, secrets: Tuple[str, ...] = ()) -> str:
    """``text`` with each credential in it masked, one of ``secrets`` (:func:`text_secrets`)
    included; ``text`` itself when it holds none."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    def literal(value: str) -> str:
        for secret in secrets:
            value = _literal(secret).sub(REDACTED, value)
        return value

    def after_a_name(value: str) -> str:
        for named in (_SCHEME_VALUE, _SPACED_KEY):
            value = compiled(named).sub(lambda match: match["head"] + REDACTED, value)
        return value

    def mask(value: str) -> str:
        # The redactor's own reading of such a name first: it knows lists and quotes.
        value, names = join_spoken_names(literal(value), REDACTED)
        value = redact_secret_text(after_a_name(value), known_values=False)
        # Again for a value longer than the redactor reads.
        return _TAIL.sub(REDACTED, after_a_name(give_spoken_names_back(value, names)))

    plain = _MARKUP.sub("", text)
    named = compiled(_SCHEME_VALUE).search(plain) or compiled(_SPACED_KEY).search(plain)
    # ``PASSWORD '...'`` holds none of the signs the check below looks for.
    named = named or mask_sql_credentials(plain, REDACTED) != plain
    if literal(plain) == plain and not named:
        if not _MAY_HOLD_ONE.search(plain) or _NAME.fullmatch(plain):
            return text
        judged = _set_aside(_PLACEHOLDER.sub(_STAND_IN, plain))
        if mask(judged) == judged:
            return text
    shown = str(_published(plain, mask(_PLACEHOLDER.sub(_STAND_IN, plain)), mask, None))
    return text if shown == plain else shown


def is_credential_label(key: Any, text: str) -> bool:
    """Whether a label is a credential by its ``key`` alone, whatever ``text`` looks like. Not by
    the word ``pass``, which is a ticket or a run as often (``season_pass: gold``)."""
    value = text.strip()
    key = _without_ordinary_words(key, value)
    if not value or re.fullmatch(NO_VALUE, value) or _PLACEHOLDER.search(value):
        return False
    if not _WORDS.fullmatch(value) and _is_secret_text(key, value) and _tells(key, value):
        return True
    if _last_word(key) not in _PASSWORDS - {"pass"}:
        return False
    # ``rotate_password: quarterly`` speaks of one.
    return str(key).lower() in _PASSWORDS or not _WORDS.fullmatch(value)


def _set_aside(text: str) -> str:
    """``text`` less the values that are none, each taken out whole and with nothing in its place."""
    text = compiled(_SCHEME).sub("", compiled(_ARN).sub("", text))
    return compiled(_FLAG).sub("", compiled(_KEYED).sub(lambda match: match["key"], text))


__all__ = ["hosted", "is_credential_label", "mask_prose", "own_secrets", "text_secrets"]
