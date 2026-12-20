# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A key that describes a secret is no secret: ``auth_type``, ``pass_rate``, ``token_count``.

The words ``auth``, ``pass``, ``token``, ``sig``, ``cookie``, ``sas`` and ``jwt`` name a
secret when a key holds one. A key whose last word is a flag, a count, a kind or a policy
(``required``, ``type``, ``rate``, ``count``, ``policy``, ``source``) says something about a
secret and holds none, so an export keeps it: ``auth_required: true`` is a setting of the
product, ``token_count_source: audit`` a label. Every key that names a secret itself, and
every key that ends in a word of a secret (``token_value``, ``password_hash``), is still one.
"""

from __future__ import annotations

from typing import Any

import pytest

from fluid_build.observability.secret_key_names import (
    describes_a_flag,
    describes_a_secret,
    is_secret_key,
    is_secret_reference_key,
)
from fluid_build.providers._export_safety import DROP, publishable, strip_internal
from fluid_build.providers.opds.opds import sanitize

pytestmark = pytest.mark.unit

#: Ordinary labels, flags and counts that carry a secret word.
_PLAIN_LABELS = [
    "auth_type",
    "pass_rate",
    "token_count_source",
    "auth_required",
    "secrets_policy",
    "signature_required",
    "authType",
    "passRate",
    "tokenCount",
    "AUTH_REQUIRED",
    "cookie_policy",
    "jwt_algorithm",
    "sas_enabled",
    "api_key_required",
    "password_min_length",
    "token_ttl",
    "token_expiry",
    "sig_count",
    "secret_type",
    "credentials_source",
    "password_policy",
    "auth_provider",
    "auth_method",
    "private_key_type",
    "token_max",
    "pass_total",
]

#: Keys that name a secret, whatever their value.
_SECRETS = [
    "password",
    "PGPASSWORD",
    "db_password",
    "passwd",
    "passphrase",
    "pwd",
    "pw",
    "pass",
    "token",
    "accessToken",
    "access_token",
    "sas_token",
    "bearer",
    "auth",
    "authorization",
    "Authorization",
    "authToken",
    "cookie",
    "jwt",
    "sig",
    "signature",
    "sas",
    "client_secret",
    "secret",
    "credentials",
    "api_key",
    "apiKey",
    "private_key",
    "access_key",
    "connection_string",
    "dsn",
    "service_account_json",
    "key_file",
    "keyfile",
    # a key that ends in a word of a secret is one
    "token_value",
    "password_hash",
    "password_data",
    "auth_header",
    "secret_key",
    "cookie_value",
    "jwt_secret",
    "sig_value",
]


@pytest.mark.parametrize("name", _PLAIN_LABELS)
def test_a_key_that_describes_a_secret_is_no_secret(name: str) -> None:
    assert not is_secret_key(name)
    assert not is_secret_reference_key(name)


@pytest.mark.parametrize("name", _SECRETS)
def test_a_key_that_names_a_secret_is_one(name: str) -> None:
    assert is_secret_key(name)


@pytest.mark.parametrize(
    "name", ["secretRef", "secretRefs", "password_env", "secretArn", "token_name", "api_key_id"]
)
def test_the_keys_that_say_where_a_secret_lives_are_unchanged(name: str) -> None:
    assert not is_secret_key(name)
    assert is_secret_reference_key(name)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("auth_type", "basic"),
        ("pass_rate", 0.98),
        ("token_count_source", "audit"),
        ("auth_required", True),
        ("secrets_policy", "rotate-90d"),
        ("signature_required", False),
        ("token_ttl", 3600),
    ],
)
def test_an_export_keeps_a_label_flag_or_count(name: str, value: Any) -> None:
    kept = strip_internal({"metadata": {name: value, "owner": "circulation"}}, [0])
    assert kept == {"metadata": {name: value, "owner": "circulation"}}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("password", "Zq9PwTok"),
        ("token", "Zq9PwTok"),
        ("auth", "Zq9PwTok"),
        ("sig", "Zq9PwTok"),
        ("cookie", "sid=Zq9PwTok"),
        ("token_value", "Zq9PwTok"),
        ("password_hash", "$2b$12$" + "abcdefghijklmnopqrstuv"),
    ],
)
def test_an_export_still_drops_a_secret(name: str, value: str) -> None:
    dropped = [0]
    kept = strip_internal({"metadata": {name: value, "owner": "circulation"}}, dropped)
    assert kept == {"metadata": {"owner": "circulation"}}
    assert dropped[0] == 1


def test_a_label_that_holds_a_secret_shape_still_goes() -> None:
    """The value rules apply under a kept key: a credential written as a label is no label."""
    token = "ghp_" + "qrst" * 9
    dropped = [0]
    kept = strip_internal({"metadata": {"auth_type": token, "owner": "circulation"}}, dropped)
    assert kept == {"metadata": {"owner": "circulation"}}
    assert dropped[0] == 1
    assert strip_internal({"auth_type": token}, [0]) is DROP


@pytest.mark.parametrize("name", ["auth_type", "pass_rate", "token_count_source", "auth_required"])
@pytest.mark.parametrize(
    "value", [{"creds": "u:" + "p", "user": "u"}, {"name": "okta"}, ["basic", "oauth"], [], {}]
)
def test_a_block_or_list_under_a_key_that_describes_a_secret_is_left_out_whole(
    name: str, value: Any
) -> None:
    """A flag, a count or a label is a scalar. What sits in a block under such a key may name a
    secret in a way no rule knows, so the block goes, as it did before."""
    dropped = [0]
    kept = strip_internal({"metadata": {name: value, "owner": "circulation"}}, dropped)
    assert kept == {"metadata": {"owner": "circulation"}}
    assert dropped[0] == 1


def test_a_block_under_a_key_that_describes_a_secret_loses_what_names_a_secret_too() -> None:
    kept = strip_internal({"auth_provider": {"password": "Zq9PwTok"}, "owner": "circulation"}, [0])
    assert kept == {"owner": "circulation"}


@pytest.mark.parametrize(
    ("name", "describes"),
    [
        ("auth_type", True),
        ("pass_rate", True),
        ("authType", True),
        ("password", False),
        ("token_value", False),
        ("secretRef", False),
        ("password_env", False),
        ("author_type", False),
        ("tokenizer", False),
        ("type", False),
        ("", False),
    ],
)
def test_describes_a_secret_is_a_secret_word_and_a_describing_last_word(
    name: str, describes: bool
) -> None:
    assert describes_a_secret(name) is describes
    if describes:
        assert not is_secret_key(name)


@pytest.mark.parametrize(
    ("url", "keeps"),
    [
        ("https://h.example/p?auth_type=basic&pass_rate=0.9&token_count_source=audit", True),
        ("https://h.example/p?token_type=Bearer&page=2", True),
        ("https://h.example/p?token=Zq9PwTok", False),
        ("https://h.example/p?access_token_type=x&sig=Zq9PwTok", False),
        (
            "https://h.example/p?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=" + "ab12" * 8,
            False,
        ),
        (
            "https://h.example/p?oauth_signature_method=HMAC-SHA1&oauth_signature=" + "ab12" * 7,
            False,
        ),
    ],
)
def test_a_link_is_signed_by_its_signature_not_by_a_label_beside_it(url: str, keeps: bool) -> None:
    assert publishable(url) is keeps


def _fullwidth(text: str) -> str:
    """``text`` with its ASCII letters, digits and underscores in the full-width forms that a
    compatibility fold (NFKC) turns back into them."""
    return "".join(
        chr(ord(c) + 0xFEE0) if c.isascii() and (c.isalnum() or c == "_") else c for c in text
    )


@pytest.mark.parametrize(
    "name", [*_PLAIN_LABELS, *_SECRETS, "secretRef", "password_env", "secretArn", "host", "name"]
)
def test_a_key_in_full_width_letters_is_read_as_the_plain_key(name: str) -> None:
    wide = _fullwidth(name)
    assert wide != name or not name.isalnum()
    assert is_secret_key(wide) is is_secret_key(name)
    assert is_secret_reference_key(wide) is is_secret_reference_key(name)
    assert describes_a_secret(wide) is describes_a_secret(name)


#: Entries of a block, whatever way the key is spelled: a block, a secret, a reference, a label.
_ENTRIES = [
    ("connection", {"host": "db.library.example", "port": 5432}),
    ("password", "Zq9PwTokX"),
    ("api_key", "Zq9PwTokX"),
    ("secretRef", "vault://kv/path#field"),
    ("auth_type", "basic"),
    ("auth_type", {"kind": "basic"}),
    ("pass_rate", 0.97),
    ("auth_required", True),
    ("token_count_source", "audit"),
    ("description", "Books out on loan"),
    ("owner", "circulation"),
]


def _export_keeps(key: str, value: Any) -> bool:
    out = strip_internal({"block": {key: value, "name": "loans"}}, [0])
    return isinstance(out, dict) and key in out.get("block", {})


def _sanitiser_keeps(key: str, value: Any) -> bool:
    out = sanitize({key: value, "name": "loans"})
    return isinstance(out, dict) and key in out


@pytest.mark.parametrize(("key", "value"), _ENTRIES)
def test_an_export_treats_a_key_in_full_width_letters_as_the_plain_key(
    key: str, value: Any
) -> None:
    assert _export_keeps(_fullwidth(key), value) is _export_keeps(key, value)


@pytest.mark.parametrize(("key", "value"), _ENTRIES)
def test_the_odps_sanitiser_treats_a_key_in_full_width_letters_as_the_plain_key(
    key: str, value: Any
) -> None:
    assert _sanitiser_keeps(_fullwidth(key), value) is _sanitiser_keeps(key, value)


def test_a_connection_block_under_a_full_width_key_is_left_out() -> None:
    block = {"host": "db.library.example", "port": 5432}
    assert not _export_keeps(_fullwidth("connection"), block)
    assert not _export_keeps("Connection", block)
    assert _export_keeps("description", "Books out on loan")


_PAIRS = [
    {"name": "DB_PASSWORD", "value": "Zq9PwTokX"},
    {_fullwidth("name"): "DB_PASSWORD", _fullwidth("value"): "Zq9PwTokX"},
    {"name": _fullwidth("DB_PASSWORD"), "value": "Zq9PwTokX"},
    {_fullwidth("Name"): _fullwidth("DB_PASSWORD"), _fullwidth("Value"): "Zq9PwTokX"},
]


@pytest.mark.parametrize("pair", _PAIRS)
def test_a_name_and_value_pair_that_names_a_secret_goes_however_it_is_spelled(
    pair: dict,
) -> None:
    assert "Zq9PwTokX" not in repr(strip_internal({"props": [dict(pair)]}, [0]))
    assert "Zq9PwTokX" not in repr(sanitize({"props": [dict(pair)]}))


#: Characters that show nothing when a reader sees a key: they can sit inside a word of it.
_SHOWS_NOTHING = {
    "zero width space": "\u200b",
    "zero width joiner": "\u200d",
    "word joiner": "\u2060",
    "soft hyphen": "\u00ad",
    "byte order mark": "\ufeff",
    "right to left override": "\u202e",
    "combining acute accent": "\u0301",
    "combining enclosing circle": "\u20dd",
    "variation selector": "\ufe0f",
}
_NAMES_TO_HIDE = ["password", "api_key", "client_secret", "accessToken", "auth_type", "secretRef"]


def _hiding(name: str, char: str) -> str:
    middle = len(name) // 2
    return name[:middle] + char + name[middle:]


@pytest.mark.parametrize("char", list(_SHOWS_NOTHING.values()), ids=list(_SHOWS_NOTHING))
@pytest.mark.parametrize("name", _NAMES_TO_HIDE)
def test_a_key_with_a_character_that_shows_nothing_inside_it_is_read_as_the_plain_key(
    name: str, char: str
) -> None:
    hidden = _hiding(name, char)
    assert hidden != name
    assert is_secret_key(hidden) is is_secret_key(name)
    assert is_secret_reference_key(hidden) is is_secret_reference_key(name)
    assert describes_a_secret(hidden) is describes_a_secret(name)


@pytest.mark.parametrize("char", list(_SHOWS_NOTHING.values()), ids=list(_SHOWS_NOTHING))
@pytest.mark.parametrize(("key", "value"), _ENTRIES)
def test_an_export_reads_a_key_with_a_character_that_shows_nothing_as_the_plain_key(
    key: str, value: Any, char: str
) -> None:
    hidden = _hiding(key, char)
    assert _export_keeps(hidden, value) is _export_keeps(key, value)
    assert _sanitiser_keeps(hidden, value) is _sanitiser_keeps(key, value)


@pytest.mark.parametrize(
    "pair",
    [
        {"na\u200bme": "DB_PASSWORD", "va\u200blue": "Zq9PwTokX"},
        {"name": "DB_PASS\u200bWORD", "value": "Zq9PwTokX"},
        {"name": "DB_PASSWO\u0301RD", "value": "Zq9PwTokX"},
        {"nam\u0301e": "DB_PASSWORD", "valu\u0301e": "Zq9PwTokX"},
    ],
)
def test_a_name_and_value_pair_that_names_a_secret_goes_whatever_it_holds_that_shows_nothing(
    pair: dict,
) -> None:
    assert "Zq9PwTokX" not in repr(strip_internal({"props": [dict(pair)]}, [0]))
    assert "Zq9PwTokX" not in repr(sanitize({"props": [dict(pair)]}))


#: Ordinary keys that are not ASCII: read for matching in a plain form, written as they were.
_ORDINARY_KEYS = [
    "caf\u00e9_total",
    "gr\u00f6\u00dfe",
    "na\u00efve_label",
    "se\u00f1al_count",
    "\u9867\u5ba2\u540d",
    "\u91d1\u984d",
    "\u0627\u0633\u0645",
    "\u0928\u093e\u092e",
]


@pytest.mark.parametrize("key", _ORDINARY_KEYS)
def test_an_ordinary_key_that_is_not_ascii_keeps_its_spelling(key: str) -> None:
    block = {key: "Books out on loan", "name": "loans"}
    assert strip_internal({"block": dict(block)}, [0]) == {"block": block}
    assert sanitize(dict(block)) == block
    assert not is_secret_key(key)
    assert not is_secret_reference_key(key)


_USER_AND_PASSWORD = "svc:Zq9PwTokX@dbhost/loans"  # pragma: allowlist secret


@pytest.mark.parametrize("char", list(_SHOWS_NOTHING.values()), ids=list(_SHOWS_NOTHING))
@pytest.mark.parametrize("owner", ["binding", "expects", "exposes"])
def test_a_location_is_read_as_one_whatever_its_key_holds_that_shows_nothing(
    owner: str, char: str
) -> None:
    plain = {owner: {"location": _USER_AND_PASSWORD}}
    assert "Zq9PwTokX" not in repr(strip_internal(plain, [0]))
    hidden_key = {owner: {_hiding("location", char): _USER_AND_PASSWORD}}
    assert "Zq9PwTokX" not in repr(strip_internal(hidden_key, [0]))
    hidden_owner = {_hiding(owner, char): {"location": _USER_AND_PASSWORD}}
    assert "Zq9PwTokX" not in repr(strip_internal(hidden_owner, [0]))


@pytest.mark.parametrize("char", list(_SHOWS_NOTHING.values()), ids=list(_SHOWS_NOTHING))
def test_a_signed_link_is_told_by_a_parameter_name_that_holds_what_shows_nothing(
    char: str,
) -> None:
    name = _hiding("X-Amz-Signature", char)
    assert not publishable(f"https://h.example/p?{name}=" + "ab12" * 8)
    assert publishable(f"https://h.example/p?{_hiding('page', char)}=2")


@pytest.mark.parametrize(
    ("name", "flag"),
    [
        ("auth_required", True),
        ("token_enabled", True),
        ("tls-auth-enabled", True),
        ("AUTH_OPTIONAL", True),
        ("auth_type", False),
        ("token_ttl", False),
        ("password", False),
        ("required", False),
        ("", False),
    ],
)
def test_describes_a_flag_is_a_secret_word_and_a_flag_word(name: str, flag: bool) -> None:
    """A command-line flag that says a setting is on or off takes no value of its own."""
    assert describes_a_flag(name) is flag
    if flag:
        assert describes_a_secret(name)
