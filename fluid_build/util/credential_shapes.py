# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A credential whose own key does not name it: a second look at what is published.

A parameter of a URL (``?sslpassword=...``), a token that is the user name of one, a header written
as one text (``Cookie: ...``), and a pair or a flag (``["password", ...]``, ``--password ...``) each
name what they hold. :func:`fluid_build.util.masked_values.mask_published` and the standards exports
(``providers/_export_safety``) mask or leave out by their own rules first. What is here reads their
result and does one thing: it puts the mask over a text (:func:`mask_shapes`) or leaves the text out
(:func:`leave_out_shapes`). So nothing they hide can come back.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import unquote

from fluid_build.observability.secret_key_names import (
    ALSO_SECRET_WORDS,
    is_secret_key,
    names_a_credential,
    plain_key,
)

MASK = "***REDACTED***"

#: A scheme whose URL parser skips every slash and backslash after its colon (the WHATWG URL
#: "special" schemes), so ``https:user:password@host`` and ``https:/user:password@host`` read as
#: that URL with two slashes after its scheme. ``file`` is left out: its URLs hold no userinfo.
_SPECIAL_SCHEME = re.compile(r"(?<![A-Za-z0-9+.\-])(?:https?|wss?|ftp):", re.IGNORECASE)
#: A query or fragment parameter of a URL: its name. ``?`` is no part of a name, so each run of
#: letters is read once however many ``?`` a text holds.
_URL_PARAMETER = re.compile(r"[?&;#]([^=&;#?\s]+)=")
#: Parameter names of a signed or session link that the shared name rule does not read as a
#: secret. ``key`` alone is one here, as it is the name of the one parameter a map or API link
#: puts its key in; as a key of a block it names a message key and stays.
_SIGNED_PARAMETERS = frozenset(
    {"key", "sign", "signed", "hmac", "jsessionid", "phpsessid", "sessionid", "otp"}
    | {"subscription-key", "subscription_key", "subscriptionkey"}
)
#: Names that hold a credential as often as a plain word: judged by the value.
_DOUBTFUL_PARAMETERS = frozenset({"session"})
_RANDOM_RUN = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Za-z]*[0-9])(?=[0-9]*[A-Za-z])[A-Za-z0-9]{12,}(?![A-Za-z0-9])"
)
#: What ``key`` holds in a link that opens a page: words of up to 20 characters together, with a
#: capital only at the start of one (``?key=opening-hours``), or the short name of a space or a
#: project in capitals, with a number behind it (``?key=LIB``, ``?key=LIB-123``). An API key has a
#: digit elsewhere in it, mixes capitals in, or is longer.
_PAGE_KEY = re.compile(
    r"(?=.{1,20}\Z)[A-Za-z][a-z]*(?:[_\-][A-Za-z][a-z]*)*|[A-Z]{1,10}(?:-[0-9]{1,6})?"
)
_WHITE_SPACE = re.compile(r"\s")
#: What a sentence puts after a link: not part of the value of its last parameter.
_PROSE_END = ".,;:!?)]}>\"'"
#: A placeholder in a value, with whatever stands in it.
_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}")
_PLAIN_TEMPLATE = re.compile(r"\{\{\s*[A-Za-z_][\w.\-]*\s*\}\}")

#: A header as one text, with the quote or the dash of a list in front.
_HEADER = re.compile(r"[\s'\"\-]*([A-Za-z][A-Za-z0-9_\-]{0,63})\s*:\s*")
#: A key that holds headers of HTTP, and not the titles of a table (``column_headers``).
_HEADERS_KEY = re.compile(
    r"(?!(?:.*[_\-. ])?(?:cell|col|column|csv|display|file|grid|page|report|row|section|sheet|table)s?"
    r"[_\-. ]?headers?\Z).*headers?",
    re.IGNORECASE | re.DOTALL,
)
#: The end of a header that carries a key or a token, and the words before it that say otherwise.
_KEY_HEADER = re.compile(
    r"(?:.*-)?(?!(?:idempotency|partition|routing|sort|surrogate|websocket)-)[a-z0-9]+-(?:key|token)",
    re.IGNORECASE,
)
_ENTRY_NAMES = frozenset({"header", "header_name", "headername", "key", "name"})
_ENTRY_VALUES = frozenset({"header_value", "headervalue", "val", "value", "values"})
_HEADER_FLAGS = frozenset({"-H", "--header"})

#: What the name of a pair is written like. A sentence, a link or an assignment is no name.
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{0,63}")
#: A flag whose value is a credential, by the rule the redactor has for a command in one text: not
#: a switch (``--no-password``), nor a file or a name (``--password-file``).
_FLAG = re.compile(
    r"--?(?!(?:no|skip|max|min|allow|use|with|without|ask|prompt|require|disable|enable|show|hide"
    r"|print|read|reset|rotate|expire|change|check|list)[-_])(?:[a-z0-9]{1,32}[-_]){0,6}"
    r"(?:[a-z0-9]{0,32}password|passwd|passphrase|pass|pin|pwd|secret|token|pat|bearer|apikey|jwt"
    r"|(?:api|access|secret|private|account|signing|hmac|master|encryption|subscription)[-_]key)",
    re.IGNORECASE,
)
#: Names that are ordinary words too (``["pass", "Passed"]``): the value decides.
_ORDINARY_NAMES = frozenset(
    {"auth", "authorization", "bearer", "cookie", "jwt", "pass", "pat", "pin", "sas", "sig"}
    | {"signature", "token"}
)
#: The same for an entry of a block: ``cookies: accept``, ``dsn: library``, a source of ODBC.
_ORDINARY_ENTRIES = _ORDINARY_NAMES | {"cookies", "dsn"}
_CREDENTIAL_NAMES = _ORDINARY_NAMES | {"passphrase", "passwd", "password", "pwd", "secret"}
#: How the name of a credential ends. Another name with such a word in it is judged by its value:
#: ``token_created_at`` and ``secretary``, but ``fs.azure.account.key.<account>.<host>`` too.
_CREDENTIAL_END = re.compile(
    r"(?:.*(?:(?:access|account|api|private|secret)key|connection[_\-. ]?string|credentials?"
    r"|keyfile|passphrase|passwd|passwords?|pwd|secret|token)"
    r"|(?:.*(?:[_\-. ]|(?-i:(?<=[a-z0-9])(?=[A-Z]))))?"
    r"(?:auth|authorization|bearer|cookie|dsn|jwt|key|pass|pat|pin|pw|sas|sig|signature))"
    r"(?:[_\-. ]?(?:\d{1,3}|value))?",
    re.IGNORECASE,
)
#: What stands behind such another name: words and small numbers, or a day.
_ORDINARY_VALUE = re.compile(
    r"[A-Za-z]+(?:[ _\-./](?:[A-Za-z]+\d?|\d{1,4}|v\d{2,4}))*|\d{4}-\d\d-\d\d\S*|[\d.,:%\s\-]+"
)
#: A column behind a name that ends in ``key``: ``["account_key", "account_id"]``.
_COLUMN = re.compile(r"(?:[a-z]+_)+(?:at|code|date|id|key|name|no|nr|pk|ref|sk)", re.IGNORECASE)
#: The path of a file: from the root, the home folder or here, or with the ending of a key file.
_FILE = re.compile(
    r"(?:~|\.{1,2}|[A-Za-z]:)?[/\\][\w.@~ /\\\-]+"
    r"|[\w.@~/\\\-]+\.(?:cer|crt|jks|json|key|p12|p8|pem|pfx|ppk|pub|ya?ml)",
    re.IGNORECASE,
)
#: A key that a cloud keeps, by its name: ``alias/library``, ``projects/p/.../cryptoKeys/k``.
#: Each part stops at the next slash, so a value that repeats a part is read once.
_KEY_OF_A_CLOUD = re.compile(
    r"alias/[\w/\-]+|projects/[^\s/]+/locations/[^\s/]+/keyRings/[^\s/]+"
    r"/cryptoKeys/[^\s/]+(?:/cryptoKeyVersions/\d+)?"
)
#: The hash of a thing: ``schemaSignature: sha256:...`` of a contract.
_DIGEST = re.compile(r"(?:md5|sha\d{1,3}(?:[_\-]\d{3})?):[0-9a-f]+", re.IGNORECASE)
_CONNECTION_NAME = re.compile(
    r".*(?:dsn|conn(?:ection)?[_\-. ]?str(?:ing)?)s?", re.IGNORECASE | re.DOTALL
)
_DIRECTIONS = frozenset({"asc", "desc"})
_ORDINARY_WORDS = re.compile(r"[A-Za-z]+(?:[ _\-][A-Za-z]+)*")
#: Keys of a list whose entries name columns: ``unique_keys: [[token, region]]``.
_NAME_LISTS = frozenset(
    {"by", "column", "columns", "constraint", "constraints", "field", "fields", "index"}
    | {"indexes", "key", "keys", "mapping", "mappings", "order", "ordering", "pairs", "partitions"}
    | {"rename", "renames", "schema", "sort"}
)
_DATA_TYPE = re.compile(
    r"(?:(?:big|small|tiny)?int(?:eger)?\d*|bool(?:ean)?|n?(?:var)?char2?|character(?: varying)?"
    r"|string|str|text|clob|number|numeric|decimal|float\d*|double(?: precision)?|real|date"
    r"|time|datetime\w*|timestamp\w*|json|jsonb|binary|bytes|bytea|blob|variant|uuid|long|short"
    r"|object|array|map|struct)(?:\s*[(<][^)>]*[)>])?(?: (?:not )?null)?",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^@?#\s]+")
#: A variable or a stand-in for the reader of a command: ``$TOKEN``, ``%TOKEN%``, ``<token>``.
_LEFT_TO_FILL_IN = ("$", "%", "<")


#: The user name of a URL, with no password, a filler for one, or one that is masked.
_USER = re.compile(
    r"(?<=://)[A-Za-z0-9_.~%\-]{16,256}(?=(?::(?:x-oauth-basic|x|\*\*\*REDACTED\*\*\*))?@)"
)
_LONG_RUN = re.compile(r"[A-Za-z0-9]{16,}")
#: A placeholder, which is ``\\0`` here, or a few, behind a scheme or the name of a cookie.
_OPEN_PART = re.compile(
    r"(?:[\w.\-]{1,64}=)?(?:(?:apikey|basic|bearer|digest|key|token)\s+)?\0(?:[:.]?\0)*",
    re.IGNORECASE,
)
#: What a cookie says about itself.
_COOKIE_ATTRIBUTE = re.compile(
    r"(?:(?:domain|expires|max-age|path|samesite)=.*|httponly|partitioned|secure|)", re.IGNORECASE
)

Span = Tuple[int, int]


def mask_shapes(value: Any, key: Any = None) -> Any:
    """``value``, masked before, with the mask over each such credential as well; ``value`` itself
    when it holds none. ``key`` is the one it is under."""
    if isinstance(value, str):
        return _mask_text(value, key)
    if isinstance(value, Mapping):
        named = _named_entries(key, value)
        out = {k: _cover(v) if k in named else mask_shapes(v, k) for k, v in value.items()}
        return value if out == value else out
    if isinstance(value, (list, tuple)):
        behind = _flag_values(value)
        items = []
        for place, item in enumerate(value):
            if place in behind:
                items.append(_cover(item))
            elif _is_credential_pair(key, item):
                items.append(type(item)((mask_shapes(item[0]), _cover(item[1]))))
            else:
                items.append(mask_shapes(item, key_at(value, place, key)))
        return value if items == list(value) else type(value)(items)
    return value


def leave_out_shapes(value: Any, dropped: List[int], drop: Any, key: Any = None) -> Any:
    """``value``, reduced before, without each such credential: a text that holds one goes whole, a
    pair and a flag go with their name. ``drop`` stands for nothing left; ``dropped[0]`` counts."""
    if isinstance(value, str):
        if _mask_text(value, key) == value:
            return value
        dropped[0] += 1
        return drop
    if isinstance(value, Mapping):
        named = _named_entries(key, value)
        dropped[0] += len(named)
        kept = {
            k: leave_out_shapes(v, dropped, drop, k) for k, v in value.items() if k not in named
        }
        kept = {k: v for k, v in kept.items() if v is not drop}
        return kept if kept or not value else drop
    if isinstance(value, (list, tuple)):
        gone, count = credential_places(value, key)
        dropped[0] += count
        items = [
            leave_out_shapes(item, dropped, drop, key_at(value, n, key))
            for n, item in enumerate(value)
            if n not in gone
        ]
        items = [item for item in items if item is not drop]
        return type(value)(items) if items or not value else drop
    return value


def _mask_text(text: str, key: Any) -> str:
    """``text`` with the mask over each span: the one place where a text is changed."""
    parts, position = [], 0
    for start, end in sorted(_url_spans(text) + _header_spans(text, key)):
        if end <= position or text[start:end] == MASK:
            continue
        if start >= position:
            parts += [text[position:start], MASK]
        position = end
    return "".join([*parts, text[position:]])


def _cover(value: Any) -> Any:
    """The mask over each value in ``value``, a credential. A placeholder holds none."""
    if isinstance(value, str):
        return value if not value.strip() or _is_left_open(value) else MASK
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return MASK
    if isinstance(value, (list, tuple)):
        return type(value)(_cover(item) for item in value)
    if isinstance(value, Mapping):
        return {
            k: _cover(v) if str(k).lower() in _ENTRY_VALUES else mask_shapes(v, k)
            for k, v in value.items()
        }
    return value


def _name_forms(key: str) -> Set[str]:
    """``key`` as written, percent-decoded, folded to its compatibility form, and in its plain form:
    ``t%6fken`` is ``token``."""
    decoded = unquote(key)
    return {key, decoded, unicodedata.normalize("NFKC", decoded), plain_key(decoded)}


def _url_spans(text: str) -> List[Span]:
    """Where a parameter of a URL holds a credential, or its user name is a token."""
    spans = [
        user.span()
        for user in (_USER.finditer(text) if "://" in text else ())
        if any(_is_a_token(run) for run in _LONG_RUN.findall(user.group()))
    ]
    if not any(mark in text for mark in "?&;#") or not (
        "://" in text or text.startswith("//") or _SPECIAL_SCHEME.search(text) is not None
    ):
        return spans
    found = list(_URL_PARAMETER.finditer(text))
    for index, parameter in enumerate(found):
        start = parameter.end()
        stop = found[index + 1].start() if index + 1 < len(found) else len(text)
        value = _WHITE_SPACE.split(text[start:stop], maxsplit=1)[0].rstrip(_PROSE_END)
        if not _names_a_credential(parameter.group(1), value):
            continue
        end = start + len(value)
        while start < end and text[start] in "'\"":
            start += 1  # a quoted value keeps its quotes
        template = _TEMPLATE.match(text, start)
        if template is not None and _PLAIN_TEMPLATE.fullmatch(template.group()) is None:
            end = max(end, template.end())  # a placeholder with a default in it holds the default
        elif template is not None or start == end or text.startswith(MASK, start):
            continue
        while text[end : end + 1] in ("!", ":"):
            end += 1  # as often a password's last character as a sentence's
        spans.append((start, end))
    return spans


def _is_a_token(run: str) -> bool:
    digits = sum(character.isdigit() for character in run)
    return digits >= 3 and len(run) - digits >= 3


def _names_a_credential(parameter: str, value: str) -> bool:
    forms = {form.lower() for form in _name_forms(parameter)}
    if forms == {"key"} and _PAGE_KEY.fullmatch(value):
        return False
    if not forms.isdisjoint(_SIGNED_PARAMETERS):
        return True
    secret = [form for form in _name_forms(parameter) if is_secret_key(form)]
    if secret:
        # ``AuthMech=3`` of a JDBC link says how one signs in.
        ends = any(_CREDENTIAL_END.fullmatch(form) for form in secret)
        return ends or _ORDINARY_VALUE.fullmatch(value) is None
    return not forms.isdisjoint(_DOUBTFUL_PARAMETERS) and _RANDOM_RUN.search(value) is not None


def _names_a_credential_header(name: str) -> bool:
    """``Cookie``, ``Authorization``, ``Ocp-Apim-Subscription-Key``."""
    return is_secret_key(name) or _KEY_HEADER.fullmatch(name) is not None


def _holds_headers(key: Any) -> bool:
    return isinstance(key, str) and _HEADERS_KEY.fullmatch(key) is not None


def _header_spans(text: str, key: Any) -> List[Span]:
    """Where a header in ``text``, headers written as one text under ``key``, holds a credential. It
    runs on in the lines below that are indented further or name no header."""
    if not _holds_headers(key) or ":" not in text:
        return []
    spans: List[Span] = []
    indent: Optional[int] = None  # of the header whose credential is being read
    position = 0
    for line in text.split("\n"):
        header, own_indent = _HEADER.match(line), len(line) - len(line.lstrip())
        end = position + len(line)
        if indent is not None and line.strip() and (header is None or own_indent > indent):
            spans[-1] = (spans[-1][0], end)
        elif header is not None and _names_a_credential_header(header.group(1)):
            indent = own_indent
            spans.append((position + header.end(), end))
        else:
            indent = None
        position = end + 1
    return [(a, b) for a, b in spans if text[a:b].strip() and not _is_left_open(text[a:b])]


def _is_left_open(credential: str) -> bool:
    """Whether ``credential`` holds placeholders and nothing of its own: ``Bearer {{ env.TOKEN }}``,
    ``sid={{ env.SESSION }}; Path=/``."""
    parts = [part.strip(" \t'\"") for part in _PLAIN_TEMPLATE.sub("\0", credential).split(";")]
    return "\0" in parts[0] and all(
        _OPEN_PART.fullmatch(part) or (place and _COOKIE_ATTRIBUTE.fullmatch(part))
        for place, part in enumerate(parts)
    )


def open_header(text: str) -> Optional[Tuple[str, str]]:
    """The name and the rest of one header that carries a credential, in one text, when its value is
    a placeholder: ``Cookie: sid={{ env.SESSION }}; Path=/``, ``Authorization: Bearer {{ env.TOKEN
    }}``. ``None`` for any other text."""
    header = _HEADER.match(text)
    if header is None or "\n" in text or not _names_a_credential_header(header.group(1)):
        return None
    if not _is_left_open(text[header.end() :]):
        return None
    return header.group(), text[header.end() :]


def _named_entries(key: Any, block: Mapping[Any, Any]) -> Set[Any]:
    """The keys of ``block``, headers under ``key``, that hold a credential: a header's own name, or
    the value of one that is an entry (``{name: Cookie, value: ...}``)."""
    if not _holds_headers(key):
        return set()
    told = {k: k.lower() for k in block if isinstance(k, str)}
    entry = any(
        lowered in _ENTRY_NAMES
        and isinstance(block[k], str)
        and _names_a_credential_header(block[k])
        for k, lowered in told.items()
    )
    return {
        k
        for k, lowered in told.items()
        if _names_a_credential_header(k) or (entry and lowered in _ENTRY_VALUES)
    }


def credential_places(items: Sequence[Any], key: Any) -> Tuple[Set[int], int]:
    """The places in ``items``, a list under ``key``, that are a pair or a flag with its credential,
    and how many credentials that is."""
    behind = _flag_values(items)
    held = behind | {n for n, item in enumerate(items) if _is_credential_pair(key, item)}
    return held | {n - 1 for n in behind}, len(held)


def key_at(items: Sequence[Any], place: int, key: Any) -> Any:
    """The key ``items[place]`` is read under: behind ``-H`` stands a header."""
    before = items[place - 1] if place else None
    return "headers" if isinstance(before, str) and before in _HEADER_FLAGS else key


def _is_credential_pair(key: Any, item: Any) -> bool:
    """Whether ``item``, an entry of the list under ``key``, is a name and its credential:
    ``["password", ...]``. Not a column and its type, two columns, or a word and its label."""
    if not (isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str)):
        return False
    name, value = item
    if _NAME.fullmatch(name) is None or not _is_a_value(value):
        return False
    if _holds_headers(key):
        return _names_a_credential_header(name)
    if not is_secret_key(name):
        return False
    if isinstance(key, str) and _last_word(key) in _NAME_LISTS:
        return False
    if name.lower() in _ORDINARY_NAMES and _is_ordinary(value):
        return False
    return _reads_as_one(name, value, _CREDENTIAL_END.fullmatch(name) is not None)


def is_credential_entry(name: Any, value: Any) -> bool:
    """Whether ``name: value``, an entry of a block, is a credential by the words of its name:
    ``passcode``, ``access_key``, ``sas``. Not a word that ``signature`` or ``pin`` may hold as
    well, the file it is in, a key of a cloud by its name, the hash of a thing, or a connection
    written out, whose login the text rules find."""
    if not (isinstance(name, str) and _is_a_value(value) and names_a_credential(name)):
        return False
    if name.lower() in _ORDINARY_ENTRIES and _is_ordinary(value):
        return False
    if isinstance(value, str) and (
        _is_a_file(value)
        or _KEY_OF_A_CLOUD.fullmatch(value)
        or _DIGEST.fullmatch(value)
        or (_CONNECTION_NAME.fullmatch(name) and re.search(r"[\s=:/]", value))
    ):
        return False
    bare = re.sub(r"[_\-. ]?code\Z", "", name, flags=re.IGNORECASE)  # ``pin_code``
    # ``secrets: [library-reader]`` names them as often, so another plural is judged by the value.
    sure = any(_CREDENTIAL_END.fullmatch(form) for form in (name, bare)) or any(
        _last_word(form) in ALSO_SECRET_WORDS for form in (name, bare, name.removesuffix("s"))
    )
    return _reads_as_one(name, value, sure)


def _is_a_file(value: str) -> bool:
    """``/run/keys/library.pem``, ``~/.ssh/id_ed25519``: no part of it is a run of letters and
    digits, as a credential with a slash in it is."""
    return _FILE.fullmatch(value) is not None and _RANDOM_RUN.search(value) is None


def _reads_as_one(name: str, value: Any, sure: bool) -> bool:
    """Whether ``value`` reads as the credential ``name`` names; ``sure`` says that the name is one
    of a credential, and not only a name with such a word in it."""
    if not sure and (
        not isinstance(value, str) or len(value) <= 3 or _ORDINARY_VALUE.fullmatch(value)
    ):
        return False
    return not isinstance(value, str) or not (
        _DATA_TYPE.fullmatch(value)
        or _ADDRESS.fullmatch(value)
        or value.lower() in _CREDENTIAL_NAMES  # two columns: ``["password", "token"]``
        or value.lower() in _DIRECTIONS
        or (name.lower().endswith("key") and _COLUMN.fullmatch(value))
        or _letters(value) == _letters(name)  # a label: ``["api_token", "API token"]``
    )


def _flag_values(items: Sequence[Any]) -> Set[int]:
    """The places in ``items``, the arguments of a command, that hold the credential the flag
    before them names: ``["--password", ...]``."""
    return {
        place
        for place, (flag, value) in enumerate(zip(items, items[1:], strict=False), start=1)
        if isinstance(flag, str)
        and _FLAG.fullmatch(flag)
        and _is_a_value(value)
        and not (isinstance(value, str) and value.startswith(("-", *_LEFT_TO_FILL_IN)))
        and not (flag.lower().endswith(("-pass", "-pin")) and _is_ordinary(value))
    }


def _is_a_value(value: Any) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool) and value != ""


def _is_ordinary(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) <= 3 or _ORDINARY_WORDS.fullmatch(value) is not None
    return bool(abs(value) < 1000)


def _letters(text: str) -> str:
    return "".join(filter(str.isalnum, text)).lower()


def _last_word(key: str) -> str:
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", key)
    return words[-1].lower() if words else ""


__all__ = [
    "credential_places",
    "is_credential_entry",
    "key_at",
    "leave_out_shapes",
    "mask_shapes",
    "open_header",
]
