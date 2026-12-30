# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a published standards document may carry of a contract's internals.

The ODCS and ODPS exports are made to leave the machine: to a catalog, a release archive,
a consumer. Both carry FLUID blocks that the standard has no field for (ODCS in its
``fluidExtras`` custom property, the Linux Foundation ODPS in ``x-fluid``), and both used to
carry them verbatim, so every build's ``properties.source.connection`` (host, user and
password placeholders) went out with them.

Two rules, applied by both exporters through this one module:

* A build is carried by allow-list (:func:`carried_builds`). It keeps its id, description,
  pattern, engine, outputs and dependencies, the ``kind``, ``mode`` and ``streams`` of its
  source, and the type, schedule and timezone of its trigger. Everything else is left out: the
  connection, SQL, credentials, runtime settings and any key added to the FLUID schema
  later. The bundle still holds the whole build; only the published document is reduced.
* Any other block carried verbatim (a binding, governance, a consumed product) goes through
  :func:`carried`, which leaves out a key that names a secret or where one lives
  (``password``, ``api_key``, ``secretRef``, ``password_env``) or a connection block, and a
  string that holds a ``{{ secret.* }}`` placeholder, a ``{{ env.* }}`` placeholder of a
  credential-shaped variable, URL userinfo (a bare host with a user in it too), a link
  that carries a token, or anything the shared secret redactor would mask.

What was left out is logged by section and count, never by key or value: a key can be the
secret itself.
"""

from __future__ import annotations

import copy
import datetime
import decimal
import logging
import numbers
import re
import unicodedata
from collections.abc import Mapping
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, unquote_plus

LOG = logging.getLogger(__name__)

#: Returned by :func:`carried` for a value that is left out.
DROP: Any = object()

#: The keys of a build a published document may carry.
BUILD_KEYS = ("id", "description", "pattern", "engine", "outputs")
#: The keys of ``build.properties.source`` it may carry. ``kind`` and ``mode`` are the two an
#: acquisition source requires, so a build that was valid FLUID stays valid once reduced.
SOURCE_KEYS = ("kind", "mode", "streams")
#: The keys of ``build.execution.trigger`` it may carry: its type and the schedule it runs on
#: (FLUID writes it as ``schedule`` or as ``cron``), with its timezone.
TRIGGER_KEYS = ("type", "schedule", "cron", "timezone")

#: Keys that hold a connection rather than name one: left out with their whole value.
_CONNECTION_KEYS = frozenset(
    {"connection", "connections", "connectionstring", "connstring", "connstr", "conninfo", "dsn"}
)
#: Endings of a longer folded key name that holds a connection (``oracleConnection``,
#: ``connectString``, ``db_dsn``). Such a key may also name one (``validationConnection``: the
#: name of a Glue connection), so it is left out only where its value is no plain name.
_CONNECTION_ENDINGS = (
    "connection",
    "connections",
    "connectionstring",
    "connectstring",
    "connstring",
    "connstr",
    "conninfo",
    "dsn",
)
#: What a plain name is made of: the name of a connection kept elsewhere holds no ``@``, ``/``,
#: ``:``, ``=``, ``;`` or white space.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.\-]*")
#: A connection id as the schema writes it for an alert route (``alerts.routes[].connection``): the
#: id of a scheduler connection, which holds the address, the URL or the key the route needs.
_CONNECTION_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]{0,249}")
#: Twenty or more hex digits, or a UUID: a key, not a name.
_KEY_SHAPED = re.compile(
    r"(?:[0-9a-fA-F]{20,}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{12})"
)
#: The shortest random token of letters and digits read as a key (an id uses separators or words).
_MIN_TOKEN = 24
#: What an id joins its words with: a vendor key that holds one of these is cut into pieces by it.
_ID_SEPARATORS = re.compile(r"[._-]")
#: Where the value of a URL parameter ends if no other parameter starts first.
_WHITE_SPACE = re.compile(r"\s")
#: What a sentence puts after a link: not part of the value of its last parameter.
_PROSE_END = ".,;:!?)]}>\"'"
#: A version, read as one word: up to three digits, a dot and up to three digits again, as often as
#: it goes (``1.2.3``, ``v1.2.3``, ``10.0.0.1``).
_VERSION_RUN = re.compile(r"[A-Za-z]?[0-9]{1,3}(?:\.[0-9]{1,3})*")
#: A plain label is words of ASCII letters and digits, each joined to the next by one ``-``, ``_``,
#: ``.``, ``/`` or space. A word of letters ends in at most three digits (``oauth2``, ``HS256``,
#: ``x509``): a year or a long number glued to a word is a habit of passwords. (One set apart by a
#: separator, ``Summer-2024``, reads as ``RFC-9068`` does and stays.) A word may open with digits
#: (``90d``, ``2fa``, ``1password``) and never holds them inside its letters (``s3cr3t``,
#: ``dXNlcjpodW50ZXIy``): a password or a token that mixes digits into its letters is no label.
#: A ``%`` may end a number (``95%``), and twelve digits in a row are the most a word holds. The
#: standard names that do hold digits otherwise are listed (``k8s``, ``argon2id``, ``A256GCM``,
#: ``secp256k1``, ``poly1305``, ``SHA256withRSA``): a pattern that let a letter follow the digits
#: would pass ``adm1n`` and ``r00t`` too.
_LABEL_WORD = (
    r"(?:(?i:k8s|argon2(?:id|i|d)|blake2[bs]|ed25519|ed448|es256k|poly1305|prime256v1"
    r"|curve25519|x25519|x448|secp(?:256|384|521)[kr]1|a(?:128|192|256)(?:gcm|gcmkw|kw|cbc)"
    r"|sha(?:1|224|256|384|512)with(?:rsa|ecdsa|dsa))"
    r"|[A-Za-z]+[0-9]{0,3}|[0-9]{1,12}[A-Za-z]*%?)"
)
_LABEL = re.compile(_LABEL_WORD + r"(?:[-_. /]" + _LABEL_WORD + r")*")
#: A number written as text: ``3600``, ``-1``, ``0.95``, ``1e-5``.
_NUMBER_TEXT = re.compile(r"[-+]?[0-9]{1,12}(?:\.[0-9]{1,12})?(?:[eE][-+]?[0-9]{1,3})?")
#: A duration written as ISO 8601 (``PT26H``, ``P30D``) or as a run of numbers and units
#: (``1h30m``, ``72h0m0s``).
_DURATION = re.compile(
    r"P(?=[0-9T])(?:[0-9]{1,6}[YMWD])*(?:T(?:[0-9]{1,6}[HMS])+)?"
    r"|(?:[0-9]{1,6}(?:ns|us|ms|s|m|h|d|w))+"
)
#: A date, a moment or a time of day (``2026-12-31``, ``2026-12-31T23:59:59Z``, ``12:30``).
_MOMENT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,9})?)?(?:Z|[-+][0-9]{2}(?::?[0-9]{2})?)?)?"
    r"|[0-9]{2}:[0-9]{2}(?::[0-9]{2})?"
)
#: The largest whole number a count, a size or a time is written as (64 bits).
_MAX_INTEGER = 2**63
#: The longest text read as a label: one names a kind, a source or a policy in a few words.
_MAX_LABEL = 64
#: A name in ``camelCase`` or ``PascalCase``: a word of lower case letters, then each further word
#: starts with a capital that a lower case letter or a digit follows, and a word may end in digits
#: (``awsS3Eu1Prod``, ``pagerDutyEventsV2``); a run of capitals may open it (``SMTPAlerts``). Each
#: capital starts a group, so the groups cannot be cut two ways and matching stays linear.
_CAMEL_NAME = re.compile(
    r"(?:[A-Z]{2,}(?=[A-Z][a-z0-9]))?"
    r"(?:[a-z]+\d*|[A-Z](?=[a-z0-9])[a-z]*\d*)"
    r"(?:[A-Z](?=[a-z0-9])[a-z]*\d*)*"
)
#: In the keys above an entry of :func:`_strip`, the step into an item of a list: a list adds no key
#: of its own, and the alert route rule needs to tell a route (an item) from a mapping under ``routes``.
_ITEM: Any = object()
#: The keys above the ``alerts`` block a route is read at: none (the contract root, an export block
#: written under its own key), or ``customFields`` (where the Linux Foundation ODPS parks the
#: root keys it has no field for).
_ALERTS_ROOTS = ((), ("customfields",))

_SECRET_PLACEHOLDER = re.compile(r"\{\{\s*secret\.", re.IGNORECASE)
#: The authority of a URL up to the ``@`` that ends its userinfo, matched at the end of a ``://``.
_AUTHORITY_AT = re.compile(r"[^/\s?#@]*@")
#: ``user:password@`` right after the ``://`` of a URL, with a password that may hold a ``?`` or a
#: ``#``: pasted without escaping, one ends a URL parser's authority early, but it is still the
#: credential the author put in front of the host. A ``/`` or a backslash ends it: past one the
#: text is a path.
_USER_PASSWORD_AT = re.compile(r"[^/\\\s:@]+:[^/\\\s@]*@")
#: The slashes and backslashes a URL parser skips between a ``://`` and the authority: a URL with
#: three slashes after its scheme reads as the one with two.
_SLASHES = re.compile(r"[/\\]*")
#: The user and the colon after it, right after a ``://`` (white space may follow the ``://``).
#: A colon that white space follows ends a word of prose, not a user, and a bracket opens the
#: address of an IPv6 host (``[::1]:8080``).
_USER_COLON = re.compile(r"\s*([^\s/\\@:?#\[\]]+)\s*:(?!\s)")
#: ``8080`` after a host's colon, then a path, white space, a mark of punctuation or the end: a
#: port, not a password, when a host stands before the colon (:func:`_looks_like_host`).
_PORT = re.compile(r"\d{1,5}(?=[\s/\\?#;,.)\]}>\"']|$)")
#: The longest text read between a URL's colon and the ``@`` after it: past it the ``@`` belongs
#: to prose that follows the URL.
_MAX_PASSWORD = 256
#: Where a URL read in text ends for the checks below.
_URL_END = re.compile(r"[\s?#]")
#: A scheme's colon followed by what a URL parser for a special scheme skips before it reads the
#: authority: three or more slashes, or a run holding a backslash.
_HIDDEN_SCHEME = re.compile(r":(?:/{3}|[/\\]*\\)")
#: A scheme whose URL parser skips every slash and backslash after its colon (the WHATWG URL
#: "special" schemes), so ``https:user:password@host`` and ``https:/user:password@host`` read as
#: that URL with two slashes after its scheme. ``file`` is left out: its URLs hold no userinfo.
_SPECIAL_SCHEME = re.compile(r"(?<![A-Za-z0-9+.\-])(?:https?|wss?|ftp):", re.IGNORECASE)
#: Any scheme followed by one slash and no other (``postgresql:/user:password@host``): a parser
#: of a scheme it does not know reads a path, but the text is a credential in front of a host.
_ONE_SLASH_SCHEME = re.compile(r"(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]*:/(?![/\\])")
#: ``//host``, a reference with no scheme, at the start of a text or after a delimiter: a ``//``
#: after a letter, a digit or a slash is part of a path.
_NETWORK_PATH = re.compile(r"(?<![\w.~%/\\:+\-])[/\\]{2}")
#: What ends an authority: a separator of the path, or the ``@`` that ends its userinfo.
_AUTHORITY_END = re.compile(r"[/\\@]")
#: A query or fragment parameter of a URL: its name. ``?`` is no part of a name, so each run of
#: letters is read once however many ``?`` a text holds.
_URL_PARAMETER = re.compile(r"[?&;#]([^=&;#?\s]+)=")


def _opens_userinfo(token: str, starts: Iterable[int]) -> bool:
    """Whether an authority that starts at one of ``starts`` holds an ``@``.

    An authority runs from its start, past any slashes or backslashes, up to the next one. A
    start inside an authority already read cannot find anything new, so each character is read
    once and the cost stays linear however many starts a text has.
    """
    resume = 0
    for start in starts:
        if start < resume:
            continue
        while start < len(token) and token[start] in "/\\":
            start += 1
        found = _AUTHORITY_END.search(token, start)
        if found is None:
            return False
        if found.group() == "@":
            return True
        resume = found.start()
    return False


def _ends(pattern: "re.Pattern[str]", token: str) -> Iterable[int]:
    """Where each match of ``pattern`` in ``token`` ends, in order."""
    return (match.end() for match in pattern.finditer(token))


def _looks_like_host(name: str) -> bool:
    """Whether ``name``, the word before a colon, is a host: it holds a dot (``api.example.com``,
    ``10.0.0.5``) or is ``localhost``. Any other name is a user, whatever digits follow its
    colon: ``libuser:2024 Qx7@host`` is a password that starts with digits, not a port."""
    return "." in name or name.lower() == "localhost"


def _password_holds_delimiters(text: str, at: int, at_sign: int) -> bool:
    """Whether the text between ``at``, just after a ``://``, and the ``@`` at ``at_sign`` is a
    user and a password that holds white space, a ``/`` or a backslash (``user:pa ss@host``,
    ``user:pa/ss@host``): a user, a colon, a password that is no port and holds no other URL,
    and a host after the ``@``."""
    if at_sign - at > _MAX_PASSWORD:
        return False
    found = _USER_COLON.match(text, at, at_sign)
    if found is None:
        return False
    if _looks_like_host(found.group(1)) and _PORT.match(text, found.end(), at_sign):
        return False
    if text.find("://", found.end(), at_sign) >= 0:
        return False
    return (
        at_sign + 1 < len(text)
        and not text[at_sign + 1].isspace()
        and text[at_sign + 1] not in "/\\?#"
    )


def _url_userinfo(text: str) -> bool:
    """Whether a ``scheme://`` URL anywhere in ``text`` has a user in front of its host.

    Every ``://`` is read, wherever it sits in the text and whatever key holds the text. The
    authority after it (and after any extra slashes, which a URL parser skips) ends at white
    space, ``/``, a backslash, ``?`` or ``#``: what follows a URL after a space is prose, so an
    ``@`` there is no user (``See https://wiki.example.com for details. Mail a@b.example``).
    A password may hold white space, a ``/`` or a backslash, but only where a ``user:`` opens the
    authority: it then runs up to the first ``@`` (:func:`_password_holds_delimiters`). A value
    that is one URL is read without its white space by its callers. Each character is read a
    bounded number of times however many URLs the text holds."""
    at_sign = -1
    start = text.find("://")
    while start >= 0:
        at = _SLASHES.match(text, start + 3).end()
        if at_sign < at:
            at_sign = text.find("@", at)
            if at_sign < 0:
                return False
        if (
            _AUTHORITY_AT.match(text, at)
            or _USER_PASSWORD_AT.match(text, at)
            or _password_holds_delimiters(text, at, at_sign)
        ):
            return True
        start = text.find("://", at)
    return False


def declared_login(url: str) -> Optional[str]:
    """The ``user:password`` in front of the ``@`` of ``url``, a value declared as one URL, as it is
    written, or ``None`` when it has none.

    An ``@`` before the first ``/``, ``?`` or ``#`` ends it, the last one there. Without one, a
    password may hold those marks and white space (:func:`_password_holds_delimiters`): it runs
    to the first ``@`` then, and on over later ones in front of the host. A port is no password
    after a host with a dot in it, and may be read as one after another (``db:5432/a@b``). A
    ``file`` URL holds no login.
    """
    start = url.find("://")
    if start < 0 or url[:start].strip().lower() == "file":
        return None
    at = _SLASHES.match(url, start + 3).end()
    end = url.rfind("@", at, _authority_end(url, at))
    if end < 0:
        first = url.find("@", at)
        if first < 0 or not _password_holds_delimiters(url, at, first):
            return None
        end = url.rfind("@", first, _authority_end(url, first))
    login = url[at:end]
    return login if ":" in login else None


def _authority_end(url: str, start: int) -> int:
    """Where the first ``/``, ``?`` or ``#`` of ``url`` from ``start`` on is, or its end."""
    return min((i for i in (url.find(mark, start) for mark in "/?#") if i >= 0), default=len(url))


def _holds_userinfo(text: str) -> bool:
    """Whether ``text`` holds a URL with a ``user:password@`` part. Every ``scheme://`` in the text
    is a URL, wherever it sits and whatever white space its password holds
    (:func:`_url_userinfo`); a URL parser reads userinfo in more shapes: behind extra
    slashes or a backslash, with one slash or none after a special scheme (``https:user@host``),
    with one slash after any scheme, or with no scheme (``//user@host``); and, after a ``://``,
    a password that holds a ``?`` or a ``#``. One pass over the text, however long its runs of
    letters are: a pattern that starts again at each letter of such a run costs the square of its
    length."""
    if "@" not in text:
        return False
    if _url_userinfo(text):
        return True
    for token in _URL_END.split(text):
        if "@" in token:
            found = _HIDDEN_SCHEME.search(token)
            if found and found.end() <= token.rfind("@"):
                return True
    # A ``?`` or a ``#`` may sit in a password, so these read the text up to a space.
    for token in text.split():
        if "@" in token and (
            _opens_userinfo(token, _ends(_SPECIAL_SCHEME, token))
            or _opens_userinfo(token, _ends(_ONE_SLASH_SCHEME, token))
            or _opens_userinfo(token, _ends(_NETWORK_PATH, token))
        ):
            return True
    return False


#: Parameter names of a signed or session link that the shared name rule does not read as a
#: secret. ``key`` alone is one here, as it is the name of the one parameter a map or API link
#: puts its key in; as a key of a block it names a message key and stays.
_SIGNED_PARAMETERS = frozenset(
    {"key", "sign", "signed", "hmac", "jsessionid", "phpsessid", "sessionid", "otp"}
)


def _looks_like_url(text: str) -> bool:
    """Whether ``text`` holds a URL a parser reads a query from."""
    return "://" in text or text.startswith("//") or _SPECIAL_SCHEME.search(text) is not None


def _signed_url(text: str) -> bool:
    """Whether ``text`` is a URL whose query or fragment carries a credential: a signature, a
    token or a key (``X-Goog-Signature``, ``sig``, ``token``, ``key``), as a signed link does.

    A parameter name is read as a server reads it: percent-escapes decoded (``t%6fken`` is
    ``token``) and compatibility forms folded, as in :func:`_key_is_internal`. A parameter whose
    name only describes a secret (``token_type``) holds a plain value (:func:`is_plain_value`), or
    it carries one.
    """
    if not any(mark in text for mark in "?&;#") or not _looks_like_url(text):
        return False
    from fluid_build.observability.secret_key_names import describes_a_secret, is_secret_key

    found = list(_URL_PARAMETER.finditer(text))
    for index, parameter in enumerate(found):
        forms = name_forms(parameter.group(1))
        if any(form.lower() in _SIGNED_PARAMETERS or is_secret_key(form) for form in forms):
            return True
        if any(describes_a_secret(form) for form in forms):
            # ``token_type=Bearer`` holds a plain value. A value is read up to white space or the
            # next parameter, so a credential that holds a ``;``, ``&``, ``?`` or ``#`` is read
            # whole, not by the plain word in front of the mark.
            stop = found[index + 1].start() if index + 1 < len(found) else len(text)
            raw = _WHITE_SPACE.split(text[parameter.end() : stop], 1)[0].rstrip(_PROSE_END)
            if not is_plain_value(unquote_plus(raw)):
                return True
    return False


def _text_is_internal(text: str) -> bool:
    """Whether ``text`` names or holds a credential and so may not be published.

    A ``{{ env.NAME }}`` placeholder counts when ``NAME`` is credential-shaped, by the rule
    ``fluid publish`` uses to refuse rendering it (``env_templates.render_contract``). Any
    other placeholder (an account id in a grant's principal, a bucket) is configuration a
    published document already shows elsewhere, and stays. A build carries none at all:
    :func:`carried_build` takes no key that can hold one.
    """
    from fluid_build.observability.secret_redactor import (
        is_credential_variable_name,
        redact_secret_text,
    )
    from fluid_build.util.env_templates import placeholder_names

    if _SECRET_PLACEHOLDER.search(text) or _holds_userinfo(text) or _signed_url(text):
        return True
    if any(is_credential_variable_name(name) for name in placeholder_names(text)):
        return True
    # ``known_values=False``: what a document carries must not depend on the secrets this
    # process happened to register (a bucket named like a password in the environment).
    return redact_secret_text(text, known_values=False) != text


#: The few keys of the FLUID schema that sound like a secret and hold none, each with the one
#: shape the schema restricts its value to: a content digest (``schemaSignature``), the NAME of
#: the variable (``secretEnv``) or keyring entry (``secretKeyring``) a masking policy reads its
#: key from. The schema refuses any other variable or entry there, because the environment and
#: the keyring also hold the operator's credentials, so a name of that shape is no credential and
#: dropping it only changes what a re-import runs with. Every other key that names a secret, or
#: where one lives (``secretRef``, ``password_env``), is left out whatever its value.
_NAMES_THAT_ARE_NOT_SECRETS = {
    "schemasignature": re.compile(r"sha256:[0-9a-fA-F]{64}"),
    "secretenv": re.compile(r"FLUID_DISTORTION_[A-Z0-9_]{1,100}"),
    "secretkeyring": re.compile(r"distortion\.[A-Za-z0-9_.:-]{1,117}"),
}


#: What the folded name (lower case, letters and digits only) of a key that holds a host ends in:
#: ``host``, ``database.hostname``, ``bootstrap.servers``, ``contactPoints``. A host never holds
#: an ``@``, so a value with one has a user in front of its host, a user with or without a
#: password, wherever the password's own characters (``/``, ``?``, ``#``) cut the text.
_HOST_ONLY_ENDINGS = (
    "host",
    "hosts",
    "hostname",
    "hostnames",
    "hostip",
    "hostport",
    "hostandport",
    "server",
    "servers",
    "broker",
    "brokers",
    "contactpoints",
    "seeds",
    "fqdn",
)
#: The same for a key that holds an address or a URL: ``url``, ``endpointUrl``, ``uri``,
#: ``address``. A value of one is often a URL with an ``@`` in its path, a ``git@host:path`` or an
#: e-mail address, all of which stay: only an address with no scheme that has a ``:``, a ``/`` or
#: a backslash before its first ``@`` (``user:password@host``, ``user/password@host``) is a user.
_URL_ENDINGS = (
    "url",
    "urls",
    "uri",
    "uris",
    "endpoint",
    "endpoints",
    "address",
    "addresses",
    "addr",
    "authority",
    "netloc",
)
#: A value that is a URL: it starts with a scheme and ``://``.
_URL_VALUE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://")
#: Schemes whose text puts an address after the colon with no authority: ``mailto:reader@host``.
_NO_AUTHORITY_SCHEMES = frozenset({"mailto", "xmpp", "sip", "sips", "acct"})
#: A content digest after the ``@`` of an image reference (``name:1.0@sha256:...``).
_DIGEST_AFTER_AT = re.compile(r"(?:sha256|sha384|sha512):[0-9A-Fa-f]{32,}")


def _folded(key: str) -> str:
    """``key`` as the rules above read it: percent-escapes decoded, compatibility forms folded,
    lower case, letters and digits only."""
    from fluid_build.observability.secret_key_names import plain_key

    return re.sub(r"[^a-z0-9]", "", plain_key(unquote(key)).lower())


def _address_holds_user(text: str) -> bool:
    """Whether ``text``, read as an address, has a user in front of its host: an ``@`` that a
    colon, a slash or a backslash comes before (``user:password@host``). ``git@host:path``, an
    e-mail address and an image reference with a digest (``name:1.0@sha256:...``) have none."""
    at = text.find("@")
    return (
        at > 0
        and any(mark in text[:at] for mark in ":/\\")
        and not _DIGEST_AFTER_AT.match(text, at + 1)
    )


def _entry_holds_user(text: str, host_only: bool) -> bool:
    """Whether the value of a host (``host_only``) or an address or URL entry has a user in it."""
    if "@" not in text or text.partition(":")[0].lower() in _NO_AUTHORITY_SCHEMES:
        return False
    if host_only:
        return True
    if _URL_VALUE.match(text.lstrip()):
        return _holds_userinfo("".join(text.split()))  # a URL, read without its white space
    if "://" in text:
        # Text that holds a URL, which those checks read wherever it sits; what stands in front
        # of its first ``://`` is read as an address (``user:password@host https://...``).
        return _holds_userinfo(text) or _address_holds_user(text.partition("://")[0])
    return not text.startswith(("//", "\\\\")) and _address_holds_user(text)


def holds_host_userinfo(key: Any, value: Any) -> bool:
    """Whether ``value`` sits under a key that names a host, an address or a URL and has a user in
    front of the host: ``user@host`` or ``user:password@host`` where no URL check reads it.

    A key that names a host (``host``, ``servers``, ``contactPoints``) holds no ``@`` at all. A key
    that names an address or a URL (``url``, ``endpoint``, ``address``) holds none before its host
    but a ``git@host:path``, an e-mail address or a URL with an ``@`` in its path stay. A list is
    read item by item; ``mailto:reader@host`` is an address.
    """
    if not isinstance(key, str):
        return False
    folded = _folded(key)
    host_only = folded.endswith(_HOST_ONLY_ENDINGS)
    if not host_only and not folded.endswith(_URL_ENDINGS):
        return False
    items = value if isinstance(value, (list, tuple)) else (value,)
    return any(isinstance(item, str) and _entry_holds_user(item, host_only) for item in items)


def holds_location_userinfo(text: str) -> bool:
    """Whether ``text``, a value of a binding's ``location``, holds an ``@`` other than a leading
    one (a Snowflake stage, ``@stage/path``).

    A location names where data lives (a bucket, a table, a topic, a host) and holds no ``@`` in
    it: one is the end of ``user:password@`` in front of a host, whichever characters the password
    holds. A path or a table with an ``@`` in its name is left out with it: the published document
    names no place, and the bundle still holds the whole contract. A value that starts with
    ``scheme://`` is a URL, which the checks of a URL read: an ``@`` in its query or fragment is
    no userinfo. A space is no part of a URL, so it is read without its spaces: a password that
    holds one is still the credential in front of the host.
    """
    if _URL_VALUE.match(text):
        return _holds_userinfo("".join(text.split()))
    return "@" in text[1:]


def _key_shaped(value: str) -> bool:
    """Whether ``value`` looks like a key, not a name: hex, a UUID, or a random token of letters
    and digits that switches between letters and digits, or between upper and lower case, far
    more often than words do. The rule of the alert route check (``alerts/routes.py``, whose
    ``_key_shaped`` a test holds this one equal to): a long id of words is no token."""
    if _KEY_SHAPED.fullmatch(value):
        return True
    if len(value) < _MIN_TOKEN or not value.isascii() or not value.isalnum():
        return False
    pairs = list(zip(value, value[1:], strict=False))
    digit_switches = sum(1 for a, b in pairs if a.isdigit() != b.isdigit())
    case_switches = sum(
        1 for a, b in pairs if a.isalpha() and b.isalpha() and a.isupper() != b.isupper()
    )
    return digit_switches >= 8 or case_switches >= 0.45 * len(value)


def _random_looking(text: str, words: str = "") -> bool:
    """Whether ``text`` switches between digits and letters, or between upper and lower case,
    like a random token and unlike words. Twelve characters or more.

    A name in camelCase or PascalCase (:data:`_CAMEL_NAME`) switches case at every word, so it is
    not counted: ``msTeamsDataOpsProd`` is a name. ``words`` is ``text`` written the way a name is,
    with a capital at the start of each part a separator cut it into, and is what is read as words
    when given: ``slackOpsEu1_prod`` runs together as ``slackOpsEu1prod``, which is no name, and
    reads as ``slackOpsEu1Prod``, which is. Text of one case is never read as words, since a token
    of lower case letters and digits would pass for them. A random token of mixed case reads as
    such a name by chance, the more often the shorter it is; from 24 characters
    :func:`_key_shaped` rules on it as well.
    """
    if len(text) < 12:
        return False
    if not text.islower() and not text.isupper() and _CAMEL_NAME.fullmatch(words or text):
        return False
    pairs = list(zip(text, text[1:], strict=False))
    switches = sum(
        1
        for a, b in pairs
        if a.isdigit() != b.isdigit()
        or (a.isalpha() and b.isalpha() and a.isupper() != b.isupper())
    )
    return switches >= 0.4 * len(text)


def _reads_as_an_id(value: str) -> bool:
    """Whether ``value``, a plain connection id, reads as the name of a connection and not as a
    key: not key-shaped (:func:`_key_shaped`) whole, and no piece of it between ``.``, ``_`` and
    ``-``, nor all the pieces run together, a key or random-looking. A vendor key that has a prefix
    and separators (``SG.<22>.<43>``, ``key-<hex>``, ``npm_<36>``, ``token_urlsafe``) is cut into
    pieces by them. A short password of words and digits cannot be told from an id by its shape, and
    the alert route check cannot either."""
    if _key_shaped(value):
        return False
    pieces = _ID_SEPARATORS.split(value)
    if any(_key_shaped(piece) or _random_looking(piece) for piece in pieces):
        return False
    joined = "".join(pieces)
    words = pieces[0] + "".join(piece[:1].upper() + piece[1:] for piece in pieces[1:])
    return not (_key_shaped(joined) or _random_looking(joined, words))


def _chains_digit_words(value: str) -> bool:
    """Whether the value runs words that hold digits one after another like a card, an identity
    number or a recovery code does: four or more in a row (``ab12-cd34-ef56-gh78``), or three of
    them with nine digits in the ones made of digits alone (``123-45-6789``). ``-``, ``_``, ``/``,
    space and a dot between words that are no version part the words; a version is one word."""
    words = 0
    digits = 0
    for chunk in re.split(r"[-_ /]", value):
        for word in [chunk] if _VERSION_RUN.fullmatch(chunk) else chunk.split("."):
            if not any(char.isdigit() for char in word):
                words = digits = 0
                continue
            words += 1
            if word.isdigit():
                digits += len(word)
            if words >= 4 or (words >= 3 and digits >= 9):
                return True
    return False


def is_plain_value(value: Any) -> bool:
    """Whether ``value`` is what a key that only describes a secret (``auth_type``, ``pass_rate``,
    ``token_count_source``) may hold in a published document: a flag, a number, a date, nothing, or
    a plain label.

    A label is a few words of letters and digits (``oauth``, ``HS256``, ``rotate-90d``, ``AWS
    Secrets Manager``, ``95%``) that keep their digits at the end of a word and not inside it
    (``s3cr3t``), that do not chain three words of digits (``1234-5678-9012``), and that do not
    read as a key (:func:`_reads_as_an_id`). A number may be written as text (``-1``, ``0.95``), a
    duration as ISO 8601 or as numbers and units (``PT26H``, ``1h30m``), and a date or a moment as
    ISO 8601. A random token, a run of hex, an encoded credential, a password with a symbol in it,
    a URL, a placeholder, a block and a list are not plain: the key's last word says what the value
    is about, not that it holds no credential. A short password of one word and digits
    (``hunter2``) cannot be told from ``oauth2`` by its shape, and neither can a secret of letters
    alone or a number from a count.
    """
    if value is None or isinstance(
        value, (float, datetime.date, datetime.time, datetime.timedelta)
    ):
        return True
    if isinstance(value, decimal.Decimal):
        return not value.is_finite() or value.copy_abs() < _MAX_INTEGER
    if isinstance(
        value, numbers.Rational
    ):  # bool, int, Fraction and the integers of other libraries
        return abs(value.numerator) < _MAX_INTEGER and value.denominator < _MAX_INTEGER
    if isinstance(value, numbers.Real):
        return True
    if not isinstance(value, str):
        return False
    if not value:
        return True
    if len(value) > _MAX_LABEL:
        return False
    if any(form.fullmatch(value) for form in (_NUMBER_TEXT, _DURATION, _MOMENT)):
        return True
    return (
        _LABEL.fullmatch(value) is not None
        and not _chains_digit_words(value)
        and _reads_as_an_id(value)
    )


def _is_route_connection_id(key: str, value: Any, path: Tuple[Any, ...]) -> bool:
    """Whether the entry is the ``connection`` of an alert route and holds a plain connection id:
    the one place the schema says ``connection`` names a connection instead of holding one, so the
    id is kept. The key is the schema's own, ``connection``, and the route is an item of the list
    under ``alerts.routes`` at the root of a block (or under ``customFields``). A block, a URL, a
    host with a port or a path, an address with a user, or a value that reads as a key is not an id,
    and a ``connection`` anywhere else (a build's source, a binding, another ``alerts``) is not a
    route's."""
    if key != "connection" or not isinstance(value, str) or len(path) < 3:
        return False
    if (
        path[-1] is not _ITEM
        or not _is_named(path[-2], "routes")
        or not _is_named(path[-3], "alerts")
    ):
        return False
    roots = tuple(str(k).lower() if isinstance(k, str) else k for k in path[:-3])
    if roots not in _ALERTS_ROOTS:
        return False
    return _CONNECTION_ID.fullmatch(value) is not None and _reads_as_an_id(value)


def _is_connection_name(folded: str, value: Any) -> bool:
    """Whether the key with the folded name ``folded`` holds a connection: one of the exact words
    does whatever it holds, a longer name that ends in one does when its value is a block, a list
    or text that is no plain name."""
    if folded in _CONNECTION_KEYS:
        return True
    if not folded.endswith(_CONNECTION_ENDINGS):
        return False
    if isinstance(value, str):
        return _PLAIN_NAME.fullmatch(value) is None
    return isinstance(value, (Mapping, list, tuple))


def name_forms(key: str) -> Set[str]:
    """``key`` as the rules that read a name by its words read it: as written, percent-decoded,
    folded to its compatibility form, and in its plain form (:func:`plain_key`). A key spelled in
    full-width letters reads as the plain one, so a full-width ``password`` is a password."""
    from fluid_build.observability.secret_key_names import plain_key

    decoded = unquote(key)
    return {key, decoded, unicodedata.normalize("NFKC", decoded), plain_key(decoded)}


def _key_is_internal(key: str, value: Any, path: Tuple[Any, ...] = ()) -> bool:
    """Whether the entry ``key: value``, found under the keys ``path``, names a secret, where one
    lives, or a connection block, or is a host with a user in it (:func:`holds_host_userinfo`).
    A plain ``connection`` id of an alert route is none of these (:func:`_is_route_connection_id`).

    The key-word rules are the ODPS sanitiser's: ``key`` alone (a stream's message key),
    ``authz`` and ``primaryKey`` name no secret, ``api_key`` and ``password`` do. The entries
    of :data:`_NAMES_THAT_ARE_NOT_SECRETS` are the exceptions. A key that only describes a secret
    (``auth_type``) holds a plain value (:func:`is_plain_value`), or the entry is left out.
    """
    from fluid_build.observability.secret_key_names import (
        describes_a_secret,
        is_secret_key,
        is_secret_reference_key,
    )

    if holds_host_userinfo(key, value):
        return True
    names = name_forms(key)  # compatibility forms count as the plain one
    folded = _folded(key)
    connection = _is_connection_name(folded, value) and not _is_route_connection_id(
        key, value, path
    )
    if connection or any(_text_is_internal(name) for name in names):
        return True
    exception = _NAMES_THAT_ARE_NOT_SECRETS.get(folded)
    if exception and isinstance(value, str) and exception.fullmatch(value):
        return False
    if any(describes_a_secret(n) for n in names) and not is_plain_value(value):
        # A key that describes a secret holds a flag, a number, a date or a plain label. Anything
        # else is left out: a random token or a password is no label, and a block or a list may
        # name a secret in a way no rule knows.
        return True
    return any(is_secret_key(name) or is_secret_reference_key(name) for name in names)


#: The folded keys that hold the name, and those that hold the value, of a ``{name, value}`` pair.
#: An ODCS custom property is ``{property: dbPassword, value: ...}``: neither of its keys sounds
#: like a secret, so the pair is read as the entry ``dbPassword: ...`` that every other block is
#: held to.
_PAIR_NAMES = frozenset(
    {"property", "name", "key", "label", "variable", "setting", "option", "attribute", "field"}
    | {"parameter", "param", "parametername", "parameterkey", "optionname", "propertyname"}
)
_PAIR_VALUES = frozenset(
    {"value", "values", "val", "v", "default", "defaultvalue", "parametervalue"}
)
#: The most name-by-value checks a mapping costs. A pair has one name and one value, but many
#: different keys fold to ``name`` (``n_ame``, ``n-ame``), and checking each name against each
#: value would cost the product of the two: past this a name is read once, whatever the values.
_MAX_PAIR_CHECKS = 16


def pair_parts(mapping: Mapping[Any, Any]) -> Tuple[List[str], List[Any]]:
    """The names and the keys of the values of ``mapping``, read as a ``{name, value}`` pair: the
    text of every key that reads as a name key (``name``, ``property``, ``label``) and the keys
    that read as value keys (``value``, ``default``, ``values``). Keys that read the same
    (``value`` and ``VALUE``) are all read, so a harmless one cannot stand for the others."""
    names: List[str] = []
    value_keys: List[Any] = []
    for key, item in mapping.items():
        if not isinstance(key, str):
            continue
        folded = _folded(key)
        if folded in _PAIR_VALUES:
            value_keys.append(key)
        elif folded in _PAIR_NAMES and isinstance(item, str):
            names.append(item)
    return names, value_keys


def _secret_pair_values(mapping: Mapping[Any, Any]) -> List[Any]:
    """The keys that hold the value of ``mapping`` when it is a name and a value and the entry it
    states (``name: value``) is one :func:`_key_is_internal` leaves out: a name that is a secret,
    or a host with a user. Empty when it is not."""
    names, value_keys = pair_parts(mapping)
    if not names or not value_keys:
        return []
    if len(names) * len(value_keys) > _MAX_PAIR_CHECKS:
        # Not one pair: each name is read once. A secret among them takes every value, and so does
        # a name that describes a secret when one of the values is no plain value.
        from fluid_build.observability.secret_key_names import describes_a_secret

        distinct = set(names)
        if any(_key_is_internal(name, "") for name in distinct):
            return value_keys
        describing = any(describes_a_secret(form) for n in distinct for form in name_forms(n))
        if describing and not all(is_plain_value(mapping[key]) for key in value_keys):
            return value_keys
        return []
    if any(_key_is_internal(name, mapping[key]) for name in names for key in value_keys):
        return value_keys
    return []


def is_custom_property(mapping: Mapping[Any, Any]) -> bool:
    """Whether ``mapping`` is a custom property of a standard (ODCS, ODPS): a name, a value and at
    most a description, with no other key."""
    allowed = _PAIR_NAMES | _PAIR_VALUES | {"description"}
    return all(isinstance(key, str) and _folded(key) in allowed for key in mapping)


#: The keys whose mapping holds the ``location`` of a place data lives: a binding, and the legacy
#: ``expects`` and ``exposes`` entries that name a ``location`` of their own.
_LOCATION_OWNERS = ("binding", "expects", "exposes")


def _is_named(key: Any, name: str, plain: bool = False) -> bool:
    """Whether ``key`` is ``name`` in lower case once its compatibility forms are folded. With
    ``plain``, an accent and what shows nothing in it are gone too (:func:`plain_key`): a rule that
    keeps something out of a document reads the key that way, a rule that keeps something in does
    not."""
    if not isinstance(key, str):
        return False
    if plain:
        from fluid_build.observability.secret_key_names import plain_key

        return plain_key(key).lower() == name
    return unicodedata.normalize("NFKC", key).lower() == name


def strip_internal(
    value: Any, dropped: List[int], in_location: bool = False, key: Any = None
) -> Any:
    """``value`` without what may not be published, or :data:`DROP` when nothing is left.

    Adds the number of keys and strings left out to ``dropped[0]``, so a caller that
    reduces several blocks reports them in one :func:`report_left_out` line. ``in_location``
    says ``value`` is, or sits in, the ``location`` of a binding; the ``location`` key of a
    ``binding`` (or at the top of ``value``) sets it, and any other ``location`` (an office) does
    not. ``key`` is the one ``value`` is under, where that says what it holds (``headers``).
    """
    from fluid_build.util.credential_shapes import leave_out_shapes

    kept = _strip(value, dropped, in_location, ())
    return kept if kept is DROP else leave_out_shapes(kept, dropped, DROP, key)


def _strip(value: Any, dropped: List[int], in_location: bool, path: Tuple[Any, ...]) -> Any:
    """``value`` reduced; ``path`` is the keys above it, outermost first (a list adds none)."""
    parent = next((k for k in reversed(path) if k is not _ITEM), None)
    if isinstance(value, str):
        if _text_is_internal(value) or (in_location and holds_location_userinfo(value)):
            dropped[0] += 1
            return DROP
        return value
    if isinstance(value, Mapping):
        secret_values = _secret_pair_values(value)
        if secret_values:
            dropped[0] += 1
            # A custom property without its value is no custom property and goes whole; a
            # definition that holds a name and a value beside other keys keeps them.
            if is_custom_property(value):
                return DROP
        out: Dict[Any, Any] = {}
        for key, item in value.items():
            if key in secret_values:
                continue
            if isinstance(key, str) and _key_is_internal(key, item, path):
                dropped[0] += 1
                continue
            place = in_location or (
                _is_named(key, "location", plain=True)
                and (
                    parent is None
                    or any(_is_named(parent, name, plain=True) for name in _LOCATION_OWNERS)
                )
            )
            kept = _strip(item, dropped, place, path + (key,))
            if kept is not DROP:
                out[key] = kept
        # A block that only held internals goes with its key.
        return out if out or not value else DROP
    if isinstance(value, (list, tuple)):
        items = [_strip(item, dropped, in_location, path + (_ITEM,)) for item in value]
        kept_items = [item for item in items if item is not DROP]
        return kept_items if kept_items or not value else DROP
    return copy.deepcopy(value)


def publishable(text: str) -> bool:
    """Whether ``text`` may be written into a published document: it names or holds no
    credential. A native field (a role, a support channel, an example) is held to the same
    check as what rides in ``fluidExtras``, so the two never disagree about one value."""
    return not _text_is_internal(text)


def report_left_out(where: str, count: int) -> None:
    """Warn how many values ``where`` left out; never which, since a key can be the secret.

    A key a build's allow-list leaves out is not counted: that is the rule, not a finding.
    """
    if count:
        LOG.warning(
            "%s left out %d value(s) that can hold a credential or a connection", where, count
        )


def carried(value: Any, *, where: str) -> Any:
    """``value`` without what may not be published, or :data:`DROP` when nothing is left.

    A caller tests ``is DROP`` before it writes the result into a document: the sentinel is no
    value (it fails ``json.dumps`` and ``yaml.safe_dump``, and a ``default=str`` would turn it
    into text).

    ``where`` names the export in the log line, for example ``"ODCS export (fluidExtras)"``.
    """
    dropped = [0]
    result = strip_internal(value, dropped)
    report_left_out(where, dropped[0])
    return result


def carried_text(text: str, contract: Mapping[str, Any], *, where: str) -> str:
    """``text``, words for people out of ``contract``, or ``""`` when it holds a credential: it goes
    whole. It gets the two looks a table's description gets (``iac/published_texts.py``), which
    know prose: a page with ``?key=opening-hours`` in it stays, that :func:`carried` leaves out of
    a block of settings. What this process knows decides nothing."""
    from fluid_build.util.credential_shapes import mask_shapes
    from fluid_build.util.prose_masking import hosted, mask_prose, own_secrets

    with hosted():
        secrets = own_secrets(contract)
    if mask_shapes(mask_prose(text, secrets)) == text:
        return text
    report_left_out(where, 1)
    return ""


def _string_list(value: Any) -> Optional[List[str]]:
    """``value`` when it is a list of strings, else ``None``."""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def _strings_of(source: Mapping[str, Any], keys: Tuple[str, ...]) -> Dict[str, str]:
    """The entries of ``source`` named by ``keys`` whose value is a string."""
    return {key: source[key] for key in keys if isinstance(source.get(key), str)}


def _carried_source(properties: Any) -> Dict[str, Any]:
    """``properties.source`` as a published document carries it: ``kind``, ``mode``, ``streams``."""
    source = properties.get("source") if isinstance(properties, Mapping) else None
    if not isinstance(source, Mapping):
        return {}
    kept: Dict[str, Any] = _strings_of(source, ("kind", "mode"))
    streams = _string_list(source.get("streams"))
    if streams is not None:
        kept["streams"] = streams
    return {"properties": {"source": kept}} if kept else {}


def _carried_trigger(execution: Any) -> Dict[str, Any]:
    """``execution.trigger`` as a published document carries it: ``TRIGGER_KEYS`` only."""
    trigger = execution.get("trigger") if isinstance(execution, Mapping) else None
    kept = _strings_of(trigger, TRIGGER_KEYS) if isinstance(trigger, Mapping) else {}
    return {"execution": {"trigger": kept}} if kept else {}


def _carried_dependencies(value: Any) -> Optional[List[Any]]:
    """The builds a build waits for: each ``buildId`` with its ``condition``, as FLUID writes
    them (a bare id, as an older contract wrote it, is kept as it is)."""
    if not isinstance(value, list):
        return None
    kept: List[Any] = []
    for item in value:
        if isinstance(item, str):
            kept.append(item)
        elif isinstance(item, Mapping) and isinstance(item.get("buildId"), str):
            kept.append(_strings_of(item, ("buildId", "condition")))
    return kept or None


def carried_build(build: Any, dropped: List[int]) -> Optional[Dict[str, Any]]:
    """The part of one build a published document may carry, or ``None`` for none.

    Counts what the value checks left out into ``dropped[0]``; the keys outside the
    allow-list are not counted, as leaving them out is the rule rather than a finding.
    """
    if not isinstance(build, Mapping):
        return None
    out: Dict[str, Any] = {}
    for key in BUILD_KEYS:
        value = build.get(key)
        if isinstance(value, str) or _string_list(value) is not None:
            out[key] = copy.deepcopy(value)
    dependencies = _carried_dependencies(build.get("dependencies"))
    if dependencies:
        out["dependencies"] = dependencies
    out.update(_carried_source(build.get("properties")))
    out.update(_carried_trigger(build.get("execution")))

    # The allow-list names the keys; the values are still held to the same checks as any
    # carried block (a description can hold a pasted connection string).
    result = strip_internal(out, dropped) if out else DROP
    return result if isinstance(result, dict) and result else None


def carried_builds(builds: Any, dropped: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    """Each build as :func:`carried_build` reduces it, in order; a build with nothing left
    goes. Without ``dropped`` the count is logged here."""
    counter = dropped if dropped is not None else [0]
    if isinstance(builds, Mapping):
        builds = [builds]
    kept = (
        [build for build in (carried_build(item, counter) for item in builds) if build is not None]
        if isinstance(builds, list)
        else []
    )
    if dropped is None:
        report_left_out("Export of a build", counter[0])
    return kept


#: The keys of a server an imported document wrote that hold free text, not a place: the
#: location rule (an ``@`` is the end of a credential) is not applied to their values.
_SERVER_FREE_TEXT = frozenset({"description", "roles", "customProperties", "environment"})


def _clean_server(server: Any, dropped: List[int]) -> Any:
    """One imported server without what may not be published: its places are read as a binding's
    ``location`` is, its free text (a description, a role, a custom property) as any other text."""
    if not isinstance(server, Mapping):
        return strip_internal(server, dropped)
    out: Dict[Any, Any] = {}
    for name, value in server.items():
        if isinstance(name, str) and _key_is_internal(name, value):
            dropped[0] += 1
            continue
        kept = strip_internal(value, dropped, in_location=name not in _SERVER_FREE_TEXT)
        if kept is not DROP:
            out[name] = kept
    return out if out or not server else DROP


def _clean_entry(name: Any, value: Any, dropped: List[int]) -> Any:
    """One entry of a bucket without what may not be published, or :data:`DROP`.

    An entry that is a list keeps each of its items that holds no credential as it was and
    leaves out each item that holds one, whole: a custom property without its value, a
    definition without its URL or a server without its host would be a different thing, not
    the same one with a part missing. So do a pair and a flag with its value.
    """
    from fluid_build.util.credential_shapes import credential_places, key_at

    if not isinstance(value, (list, tuple)):
        return strip_internal(value, dropped, key=name)
    gone, count = credential_places(value, name)
    dropped[0] += count
    kept: List[Any] = []
    for place, item in enumerate(value):
        if place in gone:
            continue
        before = dropped[0]
        cleaned = (
            _clean_server(item, dropped)
            if name == "servers"
            else strip_internal(item, dropped, key=key_at(value, place, name))
        )
        if dropped[0] == before:
            kept.append(cleaned)
    return kept if kept or not value else DROP


def _clean_bucket(bucket: Mapping[Any, Any], dropped: List[int]) -> Mapping[Any, Any]:
    """``bucket`` without what may not be published; ``bucket`` itself when nothing goes."""
    before = dropped[0]
    out: Dict[Any, Any] = {}
    for name, value in bucket.items():
        if isinstance(name, str) and _key_is_internal(name, value):
            dropped[0] += 1
            continue
        kept = _clean_entry(name, value, dropped)
        if kept is not DROP:
            out[name] = kept
    return bucket if dropped[0] == before else out


def _clean_buckets(node: Any, key: str, dropped: List[int]) -> Any:
    """``node`` with every ``key`` bucket below it cleaned; ``node`` itself when none changes."""
    if isinstance(node, Mapping):
        changed = False
        out: Dict[Any, Any] = {}
        for name, value in node.items():
            if name == key and isinstance(value, Mapping):
                cleaned = _clean_bucket(value, dropped)
            else:
                cleaned = _clean_buckets(value, key, dropped)
            changed = changed or cleaned is not value
            out[name] = cleaned
        return out if changed else node
    if isinstance(node, list):
        items = [_clean_buckets(item, key, dropped) for item in node]
        return items if any(a is not b for a, b in zip(items, node, strict=True)) else node
    return node


#: The entries of what an import parks in ``extensions.odcs`` and ``extensions.odps`` that are
#: pass-through buckets themselves, or that an export merges into the contract as plain keys
#: (``metadata_extra`` is the ``tenant`` and the ``dataProduct`` of a document).
_EXTENSION_BUCKETS = frozenset({"metadata", "metadata_extra", "owner_extra", "contract_extra"})
_EXTENSION_NAMESPACES = ("odcs", "odps")


def _clean_expose_entry(entry: Any, dropped: List[int]) -> Any:
    """What an import parked for one expose: its own bucket and the bucket of each column. The
    names of the exposes and of the columns are identifiers and are never read as keys."""
    if not isinstance(entry, Mapping):
        return strip_internal(entry, dropped)
    out: Dict[Any, Any] = {}
    for name, value in entry.items():
        if name == "expose" and isinstance(value, Mapping):
            cleaned: Any = _clean_bucket(value, dropped)
        elif name == "fields" and isinstance(value, Mapping):
            cleaned = {
                column: (
                    _clean_bucket(bucket, dropped)
                    if isinstance(bucket, Mapping)
                    else strip_internal(bucket, dropped)
                )
                for column, bucket in value.items()
            }
        else:
            cleaned = _clean_entry(name, value, dropped)
        if cleaned is not DROP:
            out[name] = cleaned
    return out if out or not entry else DROP


def _clean_namespace(state: Mapping[Any, Any], dropped: List[int]) -> Dict[Any, Any]:
    """The round-trip state one standard's import parked, with each bucket in it cleaned."""
    out: Dict[Any, Any] = {}
    for name, value in state.items():
        if name in _EXTENSION_BUCKETS and isinstance(value, Mapping):
            cleaned: Any = _clean_bucket(value, dropped)
        elif name == "exposes" and isinstance(value, Mapping):
            cleaned = {
                expose: _clean_expose_entry(entry, dropped) for expose, entry in value.items()
            }
            cleaned = {expose: entry for expose, entry in cleaned.items() if entry is not DROP}
        else:
            cleaned = _clean_entry(name, value, dropped)
        if cleaned is not DROP:
            out[name] = cleaned
    return out


def carried_extensions(fluid: Mapping[str, Any], *, where: str) -> Mapping[str, Any]:
    """``fluid`` with the round-trip state an import parked in its root ``extensions``
    (``extensions.odcs``, ``extensions.odps``) reduced to what a published document may carry,
    or ``fluid`` itself when nothing goes.

    An export rehydrates that state into the contract (some of it as plain keys, such as a
    column's ``quality`` or the ``tenant`` of a document) before it reads a pass-through bucket,
    and the Linux Foundation export copies it whole into ``x-fluid``; so it is reduced first, by
    the rules :func:`carried_passthrough` applies to the buckets: an item of a list that holds a
    credential is left out whole and the places of a server are read as a location is.
    """
    extensions = fluid.get("extensions") if isinstance(fluid, Mapping) else None
    if not isinstance(extensions, Mapping):
        return fluid
    dropped = [0]
    cleaned = dict(extensions)
    for namespace in _EXTENSION_NAMESPACES:
        state = extensions.get(namespace)
        if isinstance(state, Mapping):
            cleaned[namespace] = _clean_namespace(state, dropped)
    if not dropped[0]:
        return fluid
    report_left_out(where, dropped[0])
    return {**fluid, "extensions": cleaned}


def carried_items(items: Sequence[Any], *, where: str) -> List[Any]:
    """``items``, a list a document replays as it came (a column's quality checks), without each
    item that holds a credential. An item goes whole: a check without its query, or a custom
    property without its value, would be a different thing. The others are written as they were,
    in the same order."""
    dropped = [0]
    kept = []
    for item in items:
        before = dropped[0]
        strip_internal(item, dropped)
        if dropped[0] == before:
            kept.append(item)
    report_left_out(where, dropped[0])
    return kept


def carried_bucket(bucket: Mapping[Any, Any], *, where: str) -> Mapping[Any, Any]:
    """``bucket``, a mapping a document replays as it came (the structured ``description`` of a
    contract), reduced as a pass-through bucket is: ``bucket`` itself when nothing goes, and an
    empty mapping when nothing is left."""
    dropped = [0]
    cleaned = _clean_bucket(bucket, dropped)
    report_left_out(where, dropped[0])
    return cleaned


def carried_passthrough(fluid: Mapping[str, Any], key: str, *, where: str) -> Mapping[str, Any]:
    """``fluid`` with each ``key`` bucket (``odcs_passthrough`` or ``odps_passthrough``: what an
    import parked on the contract's metadata, exposes, expects and fields) reduced to what a
    published document may carry, or ``fluid`` itself when nothing goes.

    The exporters write a bucket back verbatim, so the round trip of a third party's document
    loses nothing, and so would a credential in it. A value that holds one (a connection string
    in a custom property, userinfo in a URL, a password in a query) is left out by the rules of
    every other block an export carries (:func:`strip_internal`); the places of an imported
    ``servers`` list are read as a binding's ``location`` is, and an item of a list that holds a
    credential is left out whole. A value that holds none is written as it was, in the same
    place and order. What was left out is logged by count, never by key.
    """
    dropped = [0]
    cleaned = _clean_buckets(fluid, key, dropped)
    report_left_out(where, dropped[0])
    return cleaned


__all__ = [
    "BUILD_KEYS",
    "DROP",
    "SOURCE_KEYS",
    "TRIGGER_KEYS",
    "carried",
    "carried_build",
    "carried_bucket",
    "carried_builds",
    "carried_extensions",
    "carried_items",
    "carried_passthrough",
    "carried_text",
    "holds_host_userinfo",
    "holds_location_userinfo",
    "is_custom_property",
    "is_plain_value",
    "name_forms",
    "pair_parts",
    "publishable",
    "report_left_out",
    "strip_internal",
]
