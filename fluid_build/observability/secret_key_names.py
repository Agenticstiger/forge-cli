# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which dictionary keys name a secret, and which name where one lives.

The ODPS export's sanitiser and the one rule for what a published document may carry
(``providers/_export_safety``) read keys by these words. They sit in a leaf of their own, so a
module that only needs the rule does not import the ODPS provider.
"""

from __future__ import annotations

import re
import unicodedata
from typing import List

#: A key names a secret when one of its words is one of these, a word holds one of
#: ``_SECRET_IN_WORD``, or two or three of its words are a sequence below. ``key`` alone (a
#: stream's message key, an object key), ``author`` and ``authentication`` do not.
_SECRET_IN_WORD = ("password", "passwd", "passphrase", "secret", "credential")
_SECRET_WORDS = frozenset(
    {
        "pwd", "pw", "pass", "pat", "token", "apikey", "accesskey", "privatekey", "sas", "auth",
        "authorization", "bearer", "cookie", "jwt", "sig", "signature", "dsn", "keyfile",
        "sharedaccesssignature", "connectionstring", "connstr",
    }
)  # fmt: skip
_SECRET_SEQUENCES = frozenset(
    {
        ("api", "key"), ("access", "key"), ("private", "key"), ("account", "key"),
        ("master", "key"), ("storage", "key"), ("ssh", "key"), ("signing", "key"),
        ("hmac", "key"), ("encryption", "key"), ("routing", "key"), ("integration", "key"),
        ("shared", "access", "key"), ("shared", "access", "signature"),
        ("connection", "string"), ("conn", "str"), ("service", "account", "json"),
        ("service", "account", "key"), ("key", "file"),
    }
)  # fmt: skip
#: A key whose last word is one of these says something about a secret (a flag, a count, a
#: kind, a policy, where it comes from) and holds none: ``auth_required``, ``pass_rate``,
#: ``token_count_source``, ``secrets_policy``, ``signature_required``. It is no secret key,
#: whichever secret word it holds; a value that is a credential is still left out by the rules
#: for values. Words that a secret itself ends in (``value``, ``data``, ``hash``, ``header``,
#: ``string``, ``json``, ``file``) are not here.
_DESCRIBING_WORDS = frozenset(
    {
        # a flag
        "required", "optional", "enabled", "disabled", "allowed", "supported",
        # a count, a size or a time
        "count", "counts", "total", "rate", "ratio", "length", "limit", "max", "min",
        "attempts", "retries", "ttl", "timeout", "expiry",
        # a kind
        "type", "kind", "mode", "method", "scheme", "algorithm", "format", "provider", "level",
        # a policy, or where it comes from
        "policy", "policies", "source", "strategy",
    }
)  # fmt: skip
#: A key whose last word is one of these names where a secret lives (``secretRefs``,
#: ``password_env``, ``secretArn``), not the secret itself: it stays when its value is
#: a reference, and goes when its value is a literal.
_REFERENCE_WORDS = frozenset({"ref", "refs", "name", "names", "env", "arn", "id", "ids", "manager"})


#: The characters that show nothing, so a word of a key can hold one and read the same: format
#: characters (a zero width space, a soft hyphen, a bidi control, a byte order mark) and combining
#: marks (an accent, a variation selector).
_SHOWS_NOTHING = frozenset({"Cf", "Mn", "Me"})


def plain_key(name: str) -> str:
    """``name`` as the rules that read a key by its words read it, for matching only: the key
    itself is never changed. A compatibility form reads as the plain one (a full-width
    ``ｐａｓｓｗｏｒｄ`` is a password), an accent reads as its letter (the text is decomposed, so
    ``o`` and a combining acute accent are two characters and the accent can go), and a format
    character or a combining mark, which shows nothing, is not there (``pas`` and ``sword`` with a
    zero width space between them are ``password``)."""
    if name.isascii():
        return name
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", name)
        if unicodedata.category(c) not in _SHOWS_NOTHING
    )


def _key_words(name: str) -> List[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", plain_key(name))
    return [w for w in re.split(r"[^a-z0-9]+", spaced.lower()) if w]


def _words_name_a_secret(words: List[str]) -> bool:
    if any(part in w for w in words for part in _SECRET_IN_WORD):
        return True
    if any(w in _SECRET_WORDS for w in words):
        return True
    return any(
        tuple(words[i : i + n]) in _SECRET_SEQUENCES
        for n in (2, 3)
        for i in range(len(words) - n + 1)
    )


def is_secret_key(name: str) -> bool:
    """True when the dict key ``name`` names a secret value: not where one lives
    (``secretRef``) and not something about one (``auth_required``, ``pass_rate``)."""
    words = _key_words(name)
    return (
        bool(words)
        and words[-1] not in _REFERENCE_WORDS
        and words[-1] not in _DESCRIBING_WORDS
        and _words_name_a_secret(words)
    )


def describes_a_secret(name: str) -> bool:
    """True when ``name`` holds a secret word but ends in a word that says something about a
    secret (``auth_required``, ``pass_rate``): :func:`is_secret_key` is False for it. Its value is
    a flag, a count or a label, never a block, so a caller that finds a mapping or a list under
    such a key keeps treating the key as a secret's."""
    words = _key_words(name)
    return bool(words) and words[-1] in _DESCRIBING_WORDS and _words_name_a_secret(words)


def is_secret_reference_key(name: str) -> bool:
    """True when ``name`` names where a secret lives (``secretRef``, ``password_env``)."""
    words = _key_words(name)
    return len(words) > 1 and words[-1] in _REFERENCE_WORDS and _words_name_a_secret(words[:-1])


__all__ = ["describes_a_secret", "is_secret_key", "is_secret_reference_key", "plain_key"]
