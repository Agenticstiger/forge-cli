# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A whole report with every string masked, before it is printed, written or sent.

A report quotes the contract: a refused value, an id, a declared path. Masking at each
renderer left some of them out (``fluid test`` printed a URL password that ``fluid validate``
masked), so a command masks its report once, here, and every renderer, file and request
reads the masked copy. Numbers, booleans and dates are left as they are, and so is any value
with nothing to mask, which keeps a clean report byte for byte as it was.

:func:`mask_printed` masks as the console masks a printed line, :func:`mask_stored` as a log
record or a stored record is masked, and :func:`mask_emitted` as a stored record is masked except
that a registered value shorter than 6 characters stays: for a report a command writes to stdout or
to the file the operator asked for with ``--out`` or ``--report``, which says no more than the
console of the same run does. What the tool keeps on its own (run records, receipts, the validation
history, the rows of a results table) is :func:`mask_stored`'s.
"""

from __future__ import annotations

import dataclasses
import functools
import re
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

_T = TypeVar("_T")
Mask = Callable[[str], str]

#: Fields that name a thing and are joined on: a results row, a publish request and a docs
#: page match them against the contract. A plain identifier (no ``:``, ``/``, ``@``, ``=`` or
#: space) cannot hold a URL password, so one under these names stays as written: a token
#: pattern would otherwise rewrite a name such as ``BSA_suspicious_activity``.
_IDENTITY_NAMES = frozenset(
    {
        "contract_id",
        "contract_version",
        "dataset",
        "exposeId",
        "expose",
        "expose_id",
        "failed_check_names",
        "id",
        "mapped",
        "name",
        "product_id",
        "product_version",
        "resource",
        "resource_id",
        "resource_name",
        "rule_id",
        "rule_type",
        "rules_mapped",
        "table",
        "table_name",
        "tableReference",
        "version",
    }
)
#: Fields whose entries are ``<kind>:<name>`` (a diff report's ``changes``), read as one name.
_KIND_NAME_FIELDS = frozenset({"added", "removed", "unchanged"})
_KIND_PREFIX = re.compile(r"[a-z_]*:")
_PLAIN_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")
#: The one rule of the redactor that is meant to leave names alone: a Brave Search token is
#: ``BSA`` and 20 more characters, which a name such as ``BSA_suspicious_activity`` is too. A
#: test fails if the redactor no longer has exactly this rule.
_NAME_EXEMPT_RULE = r"\bBSA[A-Za-z0-9_-]{20,}"


@functools.lru_cache(maxsize=1)
def _credential_shapes() -> Tuple["re.Pattern[str]", ...]:
    """The redactor's own patterns for a credential's shape, less the rule for names.

    Read from :mod:`fluid_build.observability.secret_redactor` rather than copied, so a shape
    it learns is a shape a name is checked for; patterns that need a URL or a space around
    them cannot match a plain identifier and do no harm here.
    """
    from fluid_build.observability import secret_redactor as redactor

    return (
        *(p for p in redactor._PROVIDER_KEY_RES if p.pattern != _NAME_EXEMPT_RULE),
        redactor._STRIPE_KEY_RE,
        redactor._GITHUB_TOKEN_RE,
        redactor._FERNET_TOKEN_RE,
        redactor._JWT_ANCHORED_RE,
        redactor._JWT_TWO_SEGMENT_RE,
    )


def _is_plain_name(text: str) -> bool:
    """Whether ``text`` is an identifier that holds neither a URL password nor a credential."""
    return bool(_PLAIN_IDENTIFIER.fullmatch(text)) and not any(
        shape.search(text) for shape in _credential_shapes()
    )


def _keeps_as_written(name: Optional[str], text: str) -> bool:
    """Whether a string under the field ``name`` is a name that reports are joined on."""
    if name in _KIND_NAME_FIELDS:
        prefix = _KIND_PREFIX.match(text)
        return prefix is not None and _is_plain_name(text[prefix.end() :])
    return name in _IDENTITY_NAMES and _is_plain_name(text)


#: Fields that hold an RFC 6901 JSON pointer, where a key that is a URL has its ``/`` written
#: ``~1``: a mask does not read that as a URL, so it masks the keys one by one.
_POINTER_NAMES = frozenset({"pointer"})


def mask_printed(value: _T) -> _T:
    """``value`` with every string masked as the console masks a printed line."""
    from fluid_build._console import _redact_error_str

    return _walk(value, _redact_error_str)  # type: ignore[no-any-return]


def mask_stored(value: _T) -> _T:
    """``value`` with every string masked as a log record is, for a record kept on disk or sent."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    return _walk(value, redact_secret_text)  # type: ignore[no-any-return]


def mask_stored_names(text: str) -> str:
    """``text``, names with ``:``, ``#``, ``,`` or a space between them, masked as
    :func:`mask_stored` does unless each of them is a plain name: a table that is called what
    a token looks like (``BSA_suspicious_activity``) stays apart from the next one."""
    if all(_is_plain_name(name) for name in re.split(r"[:#,\s]+", text) if name):
        return text
    return mask_stored(text)


def mask_emitted(value: _T) -> _T:
    """``value`` masked as :func:`mask_stored` does, but a registered credential value shorter than 6
    characters is left: for the output a command emits (stdout, the ``--out`` or ``--report`` file).

    A developer emulator's usual credential (``AWS_SECRET_ACCESS_KEY=test``) is a common word, and
    masking it blanks a path segment, an id or a column in a report the console of the same run
    prints intact. The placeholders and every other rule are :func:`mask_stored`'s.
    """
    from fluid_build.observability.secret_redactor import redact_secret_text

    return _walk(  # type: ignore[no-any-return]
        value, lambda text: redact_secret_text(text, short_values=False)
    )


#: A placeholder names a value and holds none. One with a default in it holds the default.
_PLACEHOLDER = re.compile(r"\{\{\s*(?:env|secrets?)\.[A-Za-z_][A-Za-z0-9_.\-]*\s*\}\}")
#: What stands for a placeholder while the text around it is judged.
_STAND_IN = "fluidplaceholder"
#: The last word of a credential's key that holds the credential itself, whatever type it was
#: written as (``password: 4471``), and not a count or a list of them (``max_tokens``).
_SECRET_WORDS = frozenset(
    {"key", "pass", "passphrase", "passwd", "password", "passwords", "pwd", "secret", "token"}
)
#: The name of a thing in AWS, whole: a secret's own name says ``secret:``, as a credential would.
_ARN = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:[0-9]*:[\w/.*+@-]+(?::[\w/.*+@-]+)*")
#: The last word of a key that names a person or a body, though it begins like ``auth``.
_PARTY_WORDS = frozenset({"author", "authority", "authors"})
#: Keys that hold the value of the block they are in (``password: {value: ...}``).
_VALUE_KEYS = frozenset({"default", "literal", "text", "value"})
#: The same where the member may as well say something else about it: ``password: {raw: ...}``, and
#: ``password: {prod: ..., test: ...}``, one for each place.
_ONE_KEYS = frozenset(
    {"cleartext", "content", "current", "data", "plain", "plaintext", "previous", "primary"}
    | {"raw", "secondary", "dev", "prod", "production", "qa", "staging", "test"}
)
#: The last word of a mapping of several (``passwords: {admin: ...}``), and whether each member is
#: one. A member of the others is one when no ordinary word looks like it: ``tokens: {model: ...}``.
_SEVERAL = {word: True for word in ("passphrases", "passwds", "passwords", "pwds")}
_SEVERAL |= {word: False for word in ("apikeys", "keys", "secrets", "tokens")}
#: What a member of such a mapping is called when it says something about them all.
_ABOUT_ALL = frozenset(
    {
        "alg",
        "algorithm",
        "count",
        "engine",
        "enabled",
        "expiry",
        "field",
        "file",
        "format",
        "length",
        "lifetime",
    }
    | {"limit", "manager", "max", "min", "model", "mount", "name", "namespace", "owner", "path"}
    | {"policy", "prefix", "project", "provider", "ref", "rotation", "scope", "source", "store"}
    | {"ttl", "type", "unit", "url", "vault", "version"}
)
#: An entry that names what its value is: ``{name: DB_PASSWORD, value: ...}``.
_ENTRY_NAMES = frozenset({"key", "name", "variable"})
_ENTRY_VALUES = frozenset({"val", "value", "values"})
#: The key a value found in such a mapping or entry is read under.
_HELD = "secret"
#: What no person, body or provider is called (``author: Zq8vN2mK4pL7wR1t``).
_RANDOM = re.compile(r"(?=\D*\d)(?=[^a-z]*[a-z])(?=[^A-Z]*[A-Z])[A-Za-z0-9_+=-]{12,}")
#: Words in small letters and small numbers, joined: a name as often as a credential.
_WORDS = re.compile(r"[a-z]+(?:[-_ ./](?:[a-z]+|\d{1,3}))*")
#: Where a secret is kept, as an address: ``vault://kv/garden``.
_ADDRESS = re.compile(r"[a-z][a-z0-9+.-]*://[^@?\s]+")


def mask_published(value: _T) -> _T:
    """``value``, a contract, masked for a place others can read (a catalog entry, a table comment).

    As :func:`mask_stored`, and each value the contract holds under a credential's key is masked
    wherever else it stands. A placeholder stays, and so does the text around one unless that holds
    a credential itself. A key that says where a secret is kept, or which mode of authentication
    is used, keeps its value. ``value`` itself is returned when there is nothing to mask.

    A credential that a URL's parameter, a header or a pair names is masked in what this leaves
    (:mod:`fluid_build.util.credential_shapes`)."""
    from fluid_build.util.credential_shapes import mask_shapes

    judged = _map_strings(value, lambda _key, text: _PLACEHOLDER.sub(_STAND_IN, text))
    secrets = contract_secrets(judged)

    @functools.lru_cache(maxsize=None)  # for this call: a contract repeats most of its texts
    def mask(text: str) -> str:
        return mask_record_text(text, secrets)

    masked = _published(value, _walk(judged, mask), mask, None)
    return mask_shapes(value if masked == value else masked)  # type: ignore[no-any-return]


def mask_record_text(text: str, secrets: Tuple[str, ...]) -> str:
    """``text`` of a published record with its credentials masked: the contract's own ``secrets``,
    and one this process knows only from 6 characters on. ``AWS_SECRET_ACCESS_KEY=test`` of an
    emulator is a word of ordinary text, and masking it would write another record on each
    machine."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    return redact_secret_text(text, extra_secrets=secrets, short_values=False)


def contract_secrets(contract: Any) -> Tuple[str, ...]:
    """The values ``contract`` holds under a credential's key, less its placeholders."""
    from fluid_build.observability.secret_redactor import collect_secret_values

    held: List[str] = []

    def keep(key: Optional[str], text: str) -> str:
        judged = _PLACEHOLDER.sub(_STAND_IN, text)
        if _is_secret_text(key, judged):
            held.append(judged)
        return text

    _map_strings(contract, keep)
    return collect_secret_values({"password": held})


def _map_strings(value: Any, change: Callable[[Optional[str], str], str], key: Any = None) -> Any:
    """``value`` with ``change(key, text)`` for each string; the keys stay as they are."""
    if isinstance(value, str):
        return change(key if isinstance(key, str) else None, value)
    if isinstance(value, dict):
        return {
            name: _map_strings(item, change, _key_of(key, name, value))
            for name, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return type(value)(_map_strings(item, change, key) for item in value)
    return value


def _key_of(key: Optional[str], name: Any, block: Any) -> Optional[str]:
    """The key ``block[name]`` is read under, ``block`` being under ``key``: its own name, unless
    the key above it (``passwords: {admin: ...}``) or the name beside it (``{key: DB_PASSWORD,
    value: ...}``) says that it is a credential."""
    own, item = name if isinstance(name, str) else None, block[name]
    if own is not None and own.lower() in _ENTRY_VALUES and _says_credential(block, item):
        return _HELD
    if _holds_secret(key):
        if own in _VALUE_KEYS or (
            _last_word(key) not in _SEVERAL and own in _ONE_KEYS and _may_be_held(item)
        ):
            return _HELD
        if _last_word(key) not in _SEVERAL:
            return _HELD if _is_random(own, item) else own
    if own is None or not _is_several(key):
        return own
    every = _SEVERAL[_last_word(key)]
    if own.lower() in _ABOUT_ALL and isinstance(item, (str, int, float)):
        # ``passwords: {source: ..., target: ...}`` holds two, whatever ``source`` says elsewhere.
        told = every and not isinstance(item, (int, float)) and not _is_word(item)
        return _HELD if _is_random(own, item) or (told and _may_be_held(item)) else own
    if own.lower() in _ABOUT_ALL or _is_credential_key(own) or _is_reference(own):
        return own
    if isinstance(item, (dict, list, tuple)):
        return key  # ``passwords: {prod: {admin: ...}}``
    if isinstance(item, (int, float)):
        return _HELD if every else own  # a number among tokens counts them
    return _HELD if _may_be_held(item) and (every or not _is_word(item)) else own


def _says_credential(block: Any, item: Any) -> bool:
    """Whether an entry says that its value, ``item``, is a credential."""
    for other, called in block.items():
        if not (isinstance(other, str) and other.lower() in _ENTRY_NAMES):
            continue
        if isinstance(called, str) and (
            _holds_secret(called)
            or _is_several(called)
            or (_is_random(None, item) and _is_held_back(called))
        ):
            # ``{key: token, value: event_date}`` names a column as often.
            column = other.lower() == "key" and called.lower() in ("key", "secret", "token")
            if not (column and _is_word(item)):
                return True
    return False


def _is_held_back(called: str) -> bool:
    """Whether ``called`` is the name of a variable that holds a credential, as such an entry
    writes one: ``{name: FLUID_ENCRYPTION_KEY, value: ...}``. Not ``SECRET_NAME``. A name
    such as ``S3_KEY`` is one as well, so only a value that looks random is masked by it."""
    from fluid_build.observability.secret_redactor import is_credential_variable_name

    written_so = re.fullmatch(r"[A-Z][A-Z0-9_]*", called) is not None
    return written_so and not _names_a_thing(called) and is_credential_variable_name(called)


def _is_several(key: Optional[str]) -> bool:
    """Whether ``key`` names several credentials: ``passwords``, ``api_keys``."""
    return _last_word(key) in _SEVERAL and (
        _is_credential_key(key) or _is_credential_key(str(key)[:-1])
    )


def _is_reference(own: str) -> bool:
    """``secretRef``, ``valueFrom``: what is under it says where the credential is."""
    return _last_word(own) in ("from", "ref", "refs")


def _is_random(own: Any, item: Any) -> bool:
    """Whether ``item`` is nothing anyone calls a thing, and ``own`` does not say that it is a name."""
    if not isinstance(item, str) or _RANDOM.fullmatch(item) is None:
        return False
    if not isinstance(own, str):
        return True
    return not _names_a_thing(own) and own.lower() not in ("id", "key", "name", "path")


def _is_word(item: Any) -> bool:
    return isinstance(item, str) and _WORDS.fullmatch(item) is not None


def _may_be_held(item: Any) -> bool:
    """Whether ``item`` in a mapping of credentials can be one: no flag, short number or address."""
    from fluid_build.observability.secret_redactor import collect_secret_values

    if not isinstance(item, str):
        return True
    if _ADDRESS.fullmatch(item) or _ARN.fullmatch(item):
        return False
    long_number = item.isdigit() and len(item) >= 4
    return "{{" in item or long_number or bool(collect_secret_values({"password": item}))


def _is_secret_text(key: Optional[str], text: str) -> bool:
    """Whether ``text`` is a credential for its ``key``, and so one wherever else it stands."""
    from fluid_build.observability import secret_redactor as redactor

    if text == _STAND_IN or _refers(key, text):
        return False
    if _last_word(key) in _PARTY_WORDS | {"provider"} and _RANDOM.fullmatch(text):
        return redactor._is_sensitive_key(key)
    if redactor.is_auth_mode_key_name(key or ""):
        return _last_word(key) not in _PARTY_WORDS and not redactor.is_auth_mode_word(text)
    # Not under a bare ``key``, which holds an identifier as often.
    return redactor._is_secret_holding_key(key) and (
        _is_credential_field(key, text) or _last_word(key) == "authentication"
    )


def _refers(key: Optional[str], text: str) -> bool:
    """Whether ``text`` under ``key`` says where a secret is kept (``secretKeyring``,
    ``maskKeySecretArn``) or how one signs in (``auth: none``)."""
    from fluid_build.observability.secret_redactor import is_auth_mode_word

    last = _last_word(key)
    return (
        last == "keyring"
        or _ARN.fullmatch(text) is not None
        or (last in ("auth", "authentication") and is_auth_mode_word(text.removeprefix("msk-")))
    )


def _published(value: Any, masked: Any, mask: Mask, key: Optional[str]) -> Any:
    """``value`` with what ``masked`` hides of it, its placeholders and references kept."""
    if isinstance(value, dict) and isinstance(masked, dict):
        # Masking keeps the entries and their order, and may change a key.
        out = {}
        for (name, item), (shown, hidden) in zip(value.items(), masked.items(), strict=True):
            out[shown] = _published(item, hidden, mask, _key_of(key, name, value))
        return out
    if isinstance(value, (list, tuple)) and isinstance(masked, (list, tuple)):
        return type(value)(_published(v, m, mask, key) for v, m in zip(value, masked, strict=True))
    if not isinstance(value, str):
        # A count under such a key (``first_pass: 1``) is shorter than a password or a PIN.
        number = isinstance(value, (int, float)) and abs(value) >= 1000
        return REDACTED if number and _holds_secret(key) else masked
    if value.strip() and _holds_secret(key):
        masked = REDACTED
    parts = _PLACEHOLDER.split(value)
    if len(parts) > 1 and not _holds_secret(key):
        from fluid_build.util.credential_shapes import open_header

        # A log hides all behind ``Cookie:`` or ``Authorization:``. Here the name of the cookie or
        # the scheme stays beside a placeholder, so what stands behind the header's name is judged
        # by itself.
        header = open_header(value)
        if header is not None:
            parts = _PLACEHOLDER.split(header[1])
            rest = mask(_PLACEHOLDER.sub(_STAND_IN, header[1]))
            if _in_order(parts, rest) and _in_order(parts, mask(header[1])):
                return value
            return masked if _STAND_IN not in str(masked) else REDACTED
    # Judged with the stand-in and as it is: next to a word, ``password=`` is not read as a key.
    if len(parts) > 1 and _in_order(parts, str(masked)) and _in_order(parts, mask(value)):
        return value  # only a placeholder was hidden, or nothing
    if len(parts) == 1 and _refers(key, value):
        return value if _ARN.fullmatch(value) else mask(value)
    return REDACTED if _STAND_IN in str(masked) else masked


def _last_word(key: Any) -> str:
    return _last_word_of(key) if isinstance(key, str) else ""


@functools.lru_cache(maxsize=4096)
def _last_word_of(key: str) -> str:
    words = _KEY_WORDS.findall(key)
    return words[-1].lower() if words else ""


def _holds_secret(key: Any) -> bool:
    return _last_word(key) in _SECRET_WORDS and _is_credential_key(key)


def _in_order(parts: List[str], text: str) -> bool:
    """Whether every one of ``parts`` still stands in ``text``, one after the other."""
    position = 0
    for part in parts:
        found = text.find(part.strip(), position)
        if found < 0:
            return False
        position = found + len(part.strip())
    return True


def mask_stored_bytes(data: bytes) -> bytes:
    """``data`` (a UTF-8 report) masked as a stored record is, for a file forge keeps or publishes.

    A report a command wrote for the operator (:func:`mask_emitted`) keeps a registered value shorter
    than 6 characters; the copy that goes into a release or a write-once receipt is the tool's own
    to keep, so a value masked at any length. A JSON document is masked string by string
    (:func:`mask_stored`) and written again only when something changed: a ``key=value`` mask over
    the whole text would take a closing quote and the document would no longer parse. Other text
    (an HTML report) is masked as one text. Bytes that are not UTF-8 are returned as they were.
    """
    import json

    from fluid_build.observability.secret_redactor import redact_secret_text

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    try:
        document = json.loads(text)
    except ValueError:
        masked_text = redact_secret_text(text)
        return data if masked_text == text else masked_text.encode("utf-8")
    masked = mask_stored(document)
    if masked == document:
        return data
    tail = "\n" if text.endswith("\n") else ""
    return (json.dumps(masked, indent=2, ensure_ascii=False, default=str) + tail).encode("utf-8")


def mask_url_passwords(value: _T) -> _T:
    """``value`` with only the password of a URL masked, in every string and key.

    For text people read as prose (a published catalog): a description that says "the auth
    token: expires hourly" is not rewritten the way a log record is, and a URL that holds a
    password is.
    """
    from fluid_build.observability.secret_redactor import _redact_url_userinfo

    return _walk(value, _redact_url_userinfo)  # type: ignore[no-any-return]


def mask_name(value: str) -> str:
    """An id or a name for a printed line: as written when it is a plain identifier, else masked."""
    from fluid_build._console import _redact_error_str

    return _walk(value, _redact_error_str, "name")  # type: ignore[no-any-return]


def mask_pointer(pointer: str) -> str:
    """The RFC 6901 ``pointer`` of a finding, for a printed line, with each key masked.

    A key the contract holds can be a URL with a password; in a pointer its ``/`` is ``~1``,
    which the console mask does not take for one. A pointer with nothing to mask is returned
    as it was.
    """
    from fluid_build._console import _redact_error_str

    return _mask_pointer(pointer, _redact_error_str)


def _mask_pointer(pointer: str, mask: Mask) -> str:
    keys = []
    for token in pointer.split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        # A plain identifier holds no URL password, and a token pattern would rewrite a name
        # such as ``BSA_suspicious_activity`` that reports are joined on.
        masked = key if _is_plain_name(key) else mask(key)
        keys.append(token if masked == key else masked.replace("~", "~0").replace("/", "~1"))
    return "/".join(keys)


def _walk(value: Any, mask: Mask, name: Optional[str] = None) -> Any:
    """``value`` masked; ``name`` is the field or key it sits under, when it has one."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        # The characters it holds: ``str()`` of a ``(str, Enum)`` member is its name.
        text = str.__str__(value)
        if _keeps_as_written(name, text):
            return value
        masked = _mask_pointer(text, mask) if name in _POINTER_NAMES else mask(text)
        return value if masked == text else masked
    if isinstance(value, dict):
        return _walk_mapping(value, mask)
    if isinstance(value, (list, set, frozenset)):
        return type(value)(_walk(item, mask, name) for item in value)
    if isinstance(value, tuple):
        items = [_walk(item, mask, name) for item in value]
        return value._make(items) if hasattr(value, "_make") else tuple(items)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(
            value,
            **{
                field.name: _walk(getattr(value, field.name), mask, field.name)
                for field in dataclasses.fields(value)
                if field.init
            },
        )
    # Any other object (a date, an enum, a decimal) stays, unless its own text holds a secret.
    text = str(value)
    masked = mask(text)
    return value if masked == text else masked


def _walk_mapping(value: Dict[Any, Any], mask: Mask) -> Dict[Any, Any]:
    from fluid_build.observability.secret_redactor import is_password_entry

    out: Dict[Any, Any] = {}
    # The next suffix to try for each masked key, so many keys that mask alike cost linear
    # time rather than a search from " (2)" each.
    next_suffix: Dict[Any, int] = {}
    for key, item in value.items():
        # A key that is a plain identifier is a name a reader joins on (a report keyed by
        # expose id), as a value under an id field is.
        shown = key if isinstance(key, str) and _is_plain_name(key) else _walk(key, mask)
        # Two keys that differ only in what is masked stay two entries.
        if shown in out:
            base, count = shown, next_suffix.get(shown, 2)
            while f"{base} ({count})" in out:
                count += 1
            shown, next_suffix[base] = f"{base} ({count})", count + 1
        if _is_credential_field(key, item):
            out[shown] = REDACTED
            continue
        if isinstance(item, (list, tuple)) and (
            _is_credential_key(key) or is_password_entry(key, item)
        ):
            # A list of strings under a credential key holds credentials: each string is masked,
            # the other items are walked as they are elsewhere.
            items = [
                REDACTED if _is_credential_field(key, entry) else _walk(entry, mask, key)
                for entry in item
            ]
            out[shown] = items if isinstance(item, list) else tuple(items)
            continue
        out[shown] = _walk(item, mask, key if isinstance(key, str) else None)
    return out


#: What a string under a credential-named key is replaced with: the redactor's own placeholder.
REDACTED = "***REDACTED***"


def _is_credential_value(value: Any) -> bool:
    """Whether ``value`` is a non-empty string."""
    return isinstance(value, str) and bool(value)


def _is_credential_field(key: Any, value: Any) -> bool:
    """Whether ``value`` is a non-empty string under a key that names a credential.

    The key is read as the redactor reads one (``redact_value`` masks by key), less the names
    of an authentication mode or a person (``auth_mode``, ``author``). A number, a boolean, an
    empty string and a mapping or a list (which is walked) are not, and neither is a field that
    names a thing reports are joined on.
    """
    from fluid_build.observability.secret_redactor import is_password_entry

    return _is_credential_value(value) and (
        _is_credential_key(key) or is_password_entry(key, value)
    )


def _is_credential_key(key: Any) -> bool:
    """Whether ``key`` names a credential rather than a thing, a mode or a location."""
    # A mapping stands where a name is expected in some documents, and no cache takes one.
    return isinstance(key, str) and _is_credential_name(key)


@functools.lru_cache(maxsize=4096)
def _is_credential_name(key: str) -> bool:
    if key in _IDENTITY_NAMES or key in _KIND_NAME_FIELDS or key in _POINTER_NAMES:
        return False
    from fluid_build.observability import secret_redactor as redactor

    return (
        redactor._is_sensitive_key(key)
        and not redactor.is_auth_mode_key_name(key)
        and not _names_a_thing(key)
    )


#: The last word of a key that says what its value is: a kind, a mode, a name, a reference, an
#: identifier or a location (``authKind``, ``token_type``, ``secret_name``, ``password_file``).
_DESCRIPTOR_WORDS = frozenset(
    {
        "kind",
        "type",
        "mode",
        "name",
        "names",
        "ref",
        "refs",
        "id",
        "ids",
        "path",
        "file",
        "env",
        "var",
        # Where a credential is kept or how it is obtained. A URL value under such a key still
        # has its password masked by its shape.
        "store",
        "url",
        "uri",
        "endpoint",
        "source",
        "provider",
        "backend",
        "method",
        "scheme",
    }
)
#: Whole keys that name a mode or a party, not a credential.
_DESCRIPTOR_KEYS = frozenset({"authentication", "authority", "tokenizer"})
#: A last word ``id`` names a thing, except after one of these (``secret_id`` is a credential).
_CREDENTIAL_ID_PREFIXES = frozenset({"secret", "password", "passwd"})
_KEY_WORDS = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


def _names_a_thing(key: str) -> bool:
    """Whether ``key`` is the bare word ``key`` (an object key, a map key) or ends in a word
    that says its value names or locates something rather than being a credential."""
    if key.lower() == "key":
        return True
    if key.lower() in _DESCRIPTOR_KEYS:
        return True
    words = _KEY_WORDS.findall(key)
    if len(words) < 2:
        return False
    last = words[-1].lower()
    if last == "id" and words[-2].lower() in _CREDENTIAL_ID_PREFIXES:
        return False
    return last in _DESCRIPTOR_WORDS
