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
#: Further words of a key that name a credential, for a reader that would rather take out too much:
#: what an import takes out of the settings of a connector, and what the Command Center is not sent.
ALSO_SECRET_WORDS = frozenset(
    {"cookie", "cookies", "cred", "creds", "otp", "passcode", "pin", "pwds", "sas", "signature"}
)
#: A key whose last word is one of these says something about a secret (a flag, a count, a
#: kind, a policy, where it comes from) and holds none: ``auth_required``, ``pass_rate``,
#: ``token_count_source``, ``secrets_policy``, ``signature_required``. It is no secret key,
#: whichever secret word it holds, so it stays when it holds a flag, a number, a date or a plain
#: label (``providers/_export_safety.is_plain_value``); anything else under it is left out, since
#: the last word says what the value is about and not that it holds no credential. Words that a
#: secret itself ends in (``value``, ``data``, ``hash``, ``header``, ``string``, ``json``,
#: ``file``) are not here.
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
#: The describing words that say a setting is on or off: a command-line flag that ends in one
#: (``--auth-required``) is a switch and takes no value of its own.
_FLAG_WORDS = frozenset({"required", "optional", "enabled", "disabled", "allowed", "supported"})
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


def names_a_credential(name: str) -> bool:
    """:func:`is_secret_key`, and the wider words too: ``passcode``, ``pin_code``, ``access_keys``."""
    words = _key_words(name)
    if not words or words[-1] in _REFERENCE_WORDS | _DESCRIBING_WORDS:
        return False
    one = [*words[:-1], words[-1].removesuffix("s")]
    return any(
        _words_name_a_secret(form) or not ALSO_SECRET_WORDS.isdisjoint(form)
        for form in (words, one)
    )


def describes_a_secret(name: str) -> bool:
    """True when ``name`` holds a secret word but ends in a word that says something about a
    secret (``auth_required``, ``pass_rate``): :func:`is_secret_key` is False for it. Its value is
    a flag, a count or a label, so a caller keeps the entry only when the value is a plain one
    (``providers/_export_safety.is_plain_value``) and treats the key as a secret's otherwise: a
    block, a list, a random token or a password under it is left out."""
    words = _key_words(name)
    return bool(words) and words[-1] in _DESCRIBING_WORDS and _words_name_a_secret(words)


def describes_a_flag(name: str) -> bool:
    """True when ``name`` describes a secret and ends in a word that says a setting is on or off
    (``auth_required``, ``token_enabled``): a command-line flag of that name is a switch."""
    return describes_a_secret(name) and _key_words(name)[-1] in _FLAG_WORDS


def is_secret_reference_key(name: str) -> bool:
    """True when ``name`` names where a secret lives (``secretRef``, ``password_env``)."""
    words = _key_words(name)
    return len(words) > 1 and words[-1] in _REFERENCE_WORDS and _words_name_a_secret(words[:-1])


__all__ = [
    "ALSO_SECRET_WORDS",
    "describes_a_flag",
    "describes_a_secret",
    "is_secret_key",
    "is_secret_reference_key",
    "names_a_credential",
    "plain_key",
]
