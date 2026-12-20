# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A key that describes a secret keeps a flag, a number, a date or a plain label, and nothing else.

``auth_type: oauth`` and ``pass_rate: 0.95`` say something about a secret and hold none, so an
export keeps them. The key's last word does not make its value safe: a random token, a run of hex,
an encoded credential or a password written under ``token_provider``, ``api_key_source`` or
``password_policy`` is no label, and a published document must not carry it. The same holds for a
command-line flag, a name and value pair and a URL parameter of such a name.
"""

from __future__ import annotations

import datetime
import json
import string
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, List

import pytest

from fluid_build.providers._export_safety import (
    DROP,
    is_plain_value,
    publishable,
    strip_internal,
)
from fluid_build.providers.opds.opds import _DROP, sanitize

pytestmark = pytest.mark.unit

_RANDOM_LOOKING = "Xb03rEMU64yTY6BzUZKC97i4xgciFnq9RBXO2tAG"  # pragma: allowlist secret
_HEX = "5f4dcc3b5aa765d61d8327deb882cf99"  # pragma: allowlist secret
_ENCODED = "dXNlcjpodW50ZXIy"  # pragma: allowlist secret
_PASSWORD = "Hunter2!Summer"  # pragma: allowlist secret
_LEET = "s3cr3tP4ss"  # pragma: allowlist secret

#: A key that describes a secret, with a value that is no label.
_LEAKS = [
    ("token_provider", _RANDOM_LOOKING),
    ("api_key_source", _HEX),
    ("auth_level", _ENCODED),
    ("password_policy", _PASSWORD),
    ("secret_source", _LEET),
    ("authType", _ENCODED),
    ("AUTH_LEVEL", _RANDOM_LOOKING),
    ("pass_rate", _PASSWORD),
    ("token_count_source", _HEX),
    ("secrets_policy", _LEET),
    ("signature_algorithm", _RANDOM_LOOKING),
    ("auth_required", _PASSWORD),
]

#: A key that describes a secret, with a value that is a flag, a number, a date or a label.
_STAYS: List[Any] = [
    ("auth_type", "oauth"),
    ("pass_rate", 0.95),
    ("token_count_source", "billing"),
    ("secrets_policy", "vault"),
    ("token_provider", "auth0"),
    ("api_key_source", "env"),
    ("auth_level", 2),
    ("auth_level", "high"),
    ("password_policy", "rotate-90d"),
    ("password_policy", "AWS Secrets Manager"),
    ("password_min_length", 12),
    ("token_ttl", 3600),
    ("token_ttl", "1h"),
    ("token_ttl", "PT26H"),
    ("token_expiry", datetime.date(2026, 12, 31)),
    ("token_expiry", "2026-12-31"),
    ("auth_required", True),
    ("auth_required", False),
    ("auth_method", None),
    ("signature_algorithm", "HMAC-SHA256"),
    ("token_format", "jwt"),
    ("auth_scheme", "Bearer"),
    ("password_hash_algorithm", "bcrypt"),
    ("secret_rotation_policy", "90d"),
    ("pass_rate", "95%"),
    ("token_expiry", "2026-12-20T10:00:00Z"),
    ("token_ttl", "1h30m"),
    ("token_encryption_algorithm", "A256GCM"),
    ("signature_algorithm", "A128CBC-HS256"),
]


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        0,
        3600,
        -1,
        0.95,
        1e-5,
        Decimal("0.5"),
        None,
        "",
        datetime.date(2026, 12, 31),
        datetime.datetime(2026, 12, 31, 23, 59),
        "oauth",
        "OAuth2",
        "mTLS",
        "OIDC",
        "billing",
        "vault",
        "bearer",
        "api_key",
        "client_secret_basic",
        "private_key_jwt",
        "rotate-90d",
        "aws-secrets-manager",
        "AWS Secrets Manager",
        "HS256",
        "SHA-256",
        "HMAC-SHA256",
        "auth0",
        "1password",
        "90d",
        "24h",
        "PT26H",
        "0.95",
        "95%",
        "-1",
        "v1.2.3",
        "2026-12-31",
        "TLS 1.3",
        "nist-800-63b",
        "x509",
        "ed25519",
        "k8s",
        "argon2id",
        "P30D",
        "PT1H30M",
        "1h30m",
        "72h0m0s",
        "A256GCM",
        "A128CBC-HS256",
        "A256KW",
        "secp256k1",
        "secp256r1",
        "prime256v1",
        "curve25519",
        "X25519",
        "ChaCha20-Poly1305",
        "2026-12-20T10:00:00Z",
        "2026-12-20T10:00:00+00:00",
        "2026-12-20 10:00:00",
        "12:30",
        2**62,
        -(2**62),
        "SHA256withRSA",
        "OAuth2/OIDC",
        "AES/GCM",
        "n/a",
        "100/min",
        "vault/kv/data",
        Decimal("1e5"),
        Decimal("NaN"),
        Decimal("0.25"),
        Fraction(1, 3),
        datetime.timedelta(hours=1),
        datetime.time(1, 2),
        "800-63-3",
        "12/31/2026",
        "HS256 RS256 ES256",
        "sha256-sha384-sha512",
        "oauth2 v1 rs256",
        "v1-v2-v3",
        "1.2.3.4",
        "10.0.0.1",
    ],
)
def test_a_flag_a_number_a_date_and_a_plain_label_are_plain_values(value: Any) -> None:
    assert is_plain_value(value)


@pytest.mark.parametrize(
    "value",
    [
        _RANDOM_LOOKING,
        _HEX,
        _ENCODED,
        _PASSWORD,
        _LEET,
        "p4ssw0rd",  # pragma: allowlist secret
        "adm1n",
        "r00t",
        "d3v",
        "1qaz2wsx",
        "Summer2024",
        "argon2idx",
        "1234-5678-9012-3456",
        "4111 1111 1111 1111",
        "123-45-6789",
        "123456 789012 345678",
        "72-45-0e-26-62-cc-ce-ef",
        "adsw75-jsqc86-buku39-bmgu49",
        "2026-12-20T10:00:00Z extra",
        10**60,
        2**63,
        -(2**63),
        complex(1, 2),
        Decimal(10**30),
        Decimal("1e999999999"),
        Fraction(10**30, 1),
        "1234.5678.9012.3456",
        "123.45.6789",
        "4111.1111.1111.1111",
        "adsw75.jsqc86.buku39.bmgu49",
        "72.45.0e.26.62.cc.ce.ef",
        "555-123-4567",
        "/etc/secret",
        "urn:ietf:params:oauth:token-type:jwt",
        "https://issuer.example/idp",
        ">= 0.95",
        "lib-s3cret-0001",  # pragma: allowlist secret
        "user:hunter3",
        "https://vault.example.com/x",
        "{{ env.TOKEN_PROVIDER }}",
        "${TOKEN_PROVIDER}",
        "a" * 65,
        "deadbeefdeadbeefdeadbeef",
        "aBcDeFgHiJkLmNoPqRsTuVwXyZ",
        "4929123412341234",
        "oauth\n",
        "oauth ",
        " oauth",
        "oauth--basic",
        "-oauth",
        "p\u00e4ssword",
        "oauth\u200b",
        "\uff4fauth",
        b"oauth",
        ["oauth"],
        ("oauth",),
        {"oauth"},
        {"type": "oauth"},
    ],
)
def test_anything_that_can_hold_a_secret_is_no_plain_value(value: Any) -> None:
    assert not is_plain_value(value)


@pytest.mark.parametrize(("key", "value"), _LEAKS)
def test_an_export_leaves_out_what_a_describing_key_holds_when_it_is_no_label(
    key: str, value: str
) -> None:
    dropped = [0]
    kept = strip_internal({"metadata": {key: value, "owner": "circulation"}}, dropped)
    assert kept == {"metadata": {"owner": "circulation"}}
    assert dropped[0] == 1
    assert strip_internal({key: value}, [0]) is DROP


@pytest.mark.parametrize(("key", "value"), _STAYS)
def test_an_export_keeps_what_a_describing_key_holds_when_it_is_plain(key: str, value: Any) -> None:
    node = {"metadata": {key: value, "owner": "circulation"}}
    assert strip_internal(node, [0]) == node


_FULL_WIDTH = {ord(c): ord(c) + 0xFEE0 for c in string.ascii_letters + string.digits}


def _wide(key: str) -> str:
    """``key`` in full-width letters and digits, which a compatibility fold turns back."""
    return key.translate(_FULL_WIDTH)


_ZERO_WIDTH = chr(0x200B)
_ACUTE = chr(0x0301)


@pytest.mark.parametrize(
    "spelling",
    [
        _wide("token_provider"),
        "token%5Fprovider",
        "to" + _ZERO_WIDTH + "ken_provider",
        "token" + _ACUTE + "_provider",
    ],
)
def test_a_describing_key_is_read_in_its_plain_form(spelling: str) -> None:
    assert strip_internal({spelling: _RANDOM_LOOKING, "owner": "circulation"}, [0]) == {
        "owner": "circulation"
    }


@pytest.mark.parametrize(
    "spelling",
    [_wide("token_provider"), "to" + _ZERO_WIDTH + "ken_provider", "token" + _ACUTE + "_provider"],
)
def test_a_describing_key_in_another_spelling_keeps_a_plain_value(spelling: str) -> None:
    assert strip_internal({spelling: "auth0"}, [0]) == {spelling: "auth0"}


@pytest.mark.parametrize(
    ("name", "value", "kept"),
    [
        ("password_policy", _PASSWORD, False),
        ("token_provider", _RANDOM_LOOKING, False),
        ("api_key_source", {"inline": "vault"}, False),
        ("auth_type", "oauth", True),
        ("pass_rate", 0.95, True),
    ],
)
def test_a_custom_property_named_by_a_describing_key_holds_a_plain_value_or_goes(
    name: str, value: Any, kept: bool
) -> None:
    pair = {"property": name, "value": value}
    block = {"customProperties": [pair, {"property": "owner", "value": "circulation"}]}
    left = [{"property": "owner", "value": "circulation"}]
    assert strip_internal(block, [0]) == {"customProperties": [pair, *left] if kept else left}


def test_a_pair_of_a_describing_name_goes_when_any_of_its_values_is_no_label() -> None:
    pair = {"property": "auth_type", "value": "oauth", "default": _PASSWORD}
    owner = {"property": "owner", "value": "circulation"}
    assert strip_internal({"customProperties": [pair, owner]}, [0]) == {"customProperties": [owner]}
    odps_pair = {"name": "auth_type", "value": "oauth", "default": _PASSWORD}
    odps_owner = {"name": "owner", "value": "circulation"}
    assert sanitize({"labels": [odps_pair, odps_owner]}) == {"labels": [odps_owner]}


def _crowded(name: str, value: Any) -> Dict[str, Any]:
    """A block with so many names and values that the pair check reads each name once."""
    names = {k: name for k in ("property", "name", "key", "label", "variable")}
    values = {k: value for k in ("value", "values", "val", "v")}
    return {**names, **values}


def test_a_describing_name_among_many_pairs_takes_every_value_that_is_no_label() -> None:
    assert strip_internal(_crowded("password_policy", _PASSWORD), [0]) is DROP
    assert strip_internal(_crowded("password_policy", "vault"), [0]) == _crowded(
        "password_policy", "vault"
    )


@pytest.mark.parametrize(
    ("url", "keeps"),
    [
        (f"https://garden.example/p?api_key_source={_HEX}", False),
        (f"https://garden.example/p?token_provider={_RANDOM_LOOKING}&page=2", False),
        (f"https://garden.example/p?page=2&auth_level={_ENCODED}", False),
        (f"https://garden.example/p#password_policy={_PASSWORD}", False),
        (f"https://garden.example/p?t%6fken%5Fprovider={_RANDOM_LOOKING}", False),
        ("https://garden.example/p?token_type=Bearer&page=2", True),
        ("https://garden.example/p?auth_type=basic&pass_rate=0.9&token_count_source=billing", True),
        ("https://garden.example/p?token_ttl=3600&token_expiry=2026-12-31", True),
        ("https://garden.example/p?auth_type=&page=2", True),
        ("https://garden.example/p?oauth_signature_method=HMAC-SHA1&page=2", True),
    ],
)
def test_a_link_is_signed_by_a_describing_parameter_that_holds_no_label(
    url: str, keeps: bool
) -> None:
    assert publishable(url) is keeps


# The Linux Foundation ODPS sanitiser.


@pytest.mark.parametrize(("key", "value"), _LEAKS)
def test_the_odps_sanitiser_leaves_out_what_a_describing_key_holds_when_it_is_no_label(
    key: str, value: str
) -> None:
    assert sanitize({key: value, "owner": "circulation"}) == {"owner": "circulation"}
    assert sanitize({key: value}) is _DROP


@pytest.mark.parametrize(("key", "value"), _STAYS)
def test_the_odps_sanitiser_keeps_what_a_describing_key_holds_when_it_is_plain(
    key: str, value: Any
) -> None:
    node = {key: value, "owner": "circulation"}
    assert sanitize(node) == node


def test_a_describing_key_that_holds_an_environment_placeholder_stays() -> None:
    node = {"token_provider": "${TOKEN_PROVIDER}", "auth_level": "{{ env.AUTH_LEVEL }}"}
    assert sanitize(node) == node


@pytest.mark.parametrize(
    ("name", "value", "kept"),
    [
        ("password_policy", _PASSWORD, False),
        ("token_provider", _RANDOM_LOOKING, False),
        ("api_key_source", {"inline": _LEET}, False),
        ("api_key_source", [_LEET], False),
        ("auth_type", "oauth", True),
        ("pass_rate", 0.95, True),
        ("secrets_policy", "vault", True),
    ],
)
def test_a_name_and_value_pair_of_a_describing_name_holds_a_plain_value_or_goes(
    name: str, value: Any, kept: bool
) -> None:
    pair = {"name": name, "value": value}
    owner = {"name": "owner", "value": "circulation"}
    assert sanitize({"labels": [pair, owner]}) == {"labels": [pair, owner] if kept else [owner]}
    assert sanitize({"labels": [pair]}) == ({"labels": [pair]} if kept else _DROP)


@pytest.mark.parametrize(
    ("args", "kept"),
    [
        (["--secret-source", _LEET], False),
        (["--secret-source=" + _LEET], False),
        (["--secret-source:" + _LEET], False),
        (["/secret-source:" + _LEET], False),
        (["--token-provider", _RANDOM_LOOKING], False),
        (["--api-key-source", _HEX], False),
        (["--auth-level", _ENCODED], False),
        (["--password-policy", _PASSWORD], False),
        (["--secret-source", "-" + _LEET], False),
        (["--auth-type", "oauth"], True),
        (["--auth-type=oauth"], True),
        (["--token-ttl", "-1"], True),
        (["--token-ttl", 3600], True),
        (["--pass-rate", "0.95"], True),
        (["--secrets-policy", "vault"], True),
        (["--auth-required"], True),
        (["--auth-required", "--verbose"], True),
        (["--auth-required", "--auth-type=oauth"], True),
        (["--auth-required", "-v"], True),
        (["--auth-required", "/data/in.csv"], True),
        (["--token-enabled", "report"], True),
        (["--token-ttl", "1h30m"], True),
        (["--auth-required=" + _LEET], False),
    ],
)
def test_a_flag_that_describes_a_secret_takes_a_plain_value_or_goes_with_it(
    args: List[Any], kept: bool
) -> None:
    result = sanitize({"args": ["run", *args, "--output", "report"]})
    assert result == {
        "args": ["run", *args, "--output", "report"] if kept else ["run", "--output", "report"]
    }
    assert (_LEET not in json.dumps(result)) or kept


def test_a_command_line_in_one_string_is_read_like_its_arguments() -> None:
    assert (
        sanitize("tool --auth-type oauth --output report")
        == "tool --auth-type oauth --output report"
    )
    assert sanitize(f"tool --secret-source {_LEET} --output report") is _DROP
    assert sanitize(f"tool --secret-source={_LEET}") is _DROP


@pytest.mark.parametrize(
    ("text", "keeps"),
    [
        (f"x=1&token_provider={_RANDOM_LOOKING}", False),
        (f"?api_key_source={_HEX}&page=2", False),
        (f"auth_level={_ENCODED}", False),
        ("x=1&auth_type=basic&pass_rate=0.9", True),
        ("?token_ttl=3600&token_type=Bearer", True),
    ],
)
def test_query_text_with_a_describing_parameter_holds_a_plain_value_or_goes(
    text: str, keeps: bool
) -> None:
    assert sanitize(text) == (text if keeps else _DROP)


# A value is read whole: the word in front of a delimiter does not stand for what follows it.

_DELIMITED = [
    "Zx9;kQ2$mWpL",  # pragma: allowlist secret
    "Zx9&kQ2$mWpL",  # pragma: allowlist secret
    "Abc?Xy9$pL2",  # pragma: allowlist secret
    "Abc#Xy9$pL2qZ",  # pragma: allowlist secret
    "oauth;Zx9$kQ2!mW",  # pragma: allowlist secret
]


@pytest.mark.parametrize("secret", _DELIMITED)
def test_a_credential_that_holds_a_url_delimiter_is_read_whole(secret: str) -> None:
    """The value of a parameter runs up to the next parameter, so the plain word in front of a
    ``;``, ``&``, ``?`` or ``#`` does not stand for the rest."""
    assert not publishable(f"https://garden.example/p?auth_type={secret}")
    assert not publishable(f"https://garden.example/p?page=2&token_provider={secret}&x=1")
    owner = {"owner": "circulation"}
    assert sanitize({"u": f"?auth_type={secret}", **owner}) == owner
    assert sanitize({"u": f"page=2&token_provider={secret}&x=1", **owner}) == owner


@pytest.mark.parametrize(
    "text",
    [
        "See https://garden.example/p?auth_type=basic for the details.",
        "https://garden.example/p?auth_type=basic&page=2#details",
        "https://garden.example/p?page=2&token_type=Bearer&x=1",
        "See https://garden.example/p?auth_type=basic. Thanks",
        "(https://garden.example/p?auth_type=basic)",
        "<https://garden.example/p?token_type=Bearer>",
        "https://garden.example/p?token_type=Bearer.",
    ],
)
def test_a_link_with_a_plain_describing_parameter_stays(text: str) -> None:
    assert publishable(text)


# A pair is read from every key that reads as its name or its value.


@pytest.mark.parametrize(
    "pair",
    [
        {"name": "auth_type", "value": _PASSWORD, "VALUE": "oauth"},
        {"name": "auth_type", "VALUE": "oauth", "Value": _PASSWORD},
        {"name": "auth_type", "NAME": "owner", "value": _PASSWORD},
        {"label": "auth_type", "name": "owner", "value": _PASSWORD},
        {"name": "db_password", "NAME": "owner", "value": _PASSWORD},
        {"name": "auth_type", "va" + chr(0x200B) + "lue": _PASSWORD, "value": "oauth"},
        {"name": "auth_type", "value": "${AUTH_TYPE}", "default": _PASSWORD},
    ],
)
def test_the_odps_sanitiser_reads_a_pair_from_every_key_that_reads_as_its_name_or_value(
    pair: Dict[str, Any],
) -> None:
    owner = {"name": "owner", "value": "circulation"}
    assert sanitize({"labels": [pair, owner]}) == {"labels": [owner]}


@pytest.mark.parametrize(
    "pair",
    [
        {"name": "auth_type", "VALUE": "oauth"},
        {"name": "auth_type", "value": "${AUTH_TYPE}"},
        {"name": "db_password", "value": "${DB_PASSWORD}"},
    ],
)
def test_the_odps_sanitiser_keeps_a_pair_that_holds_a_label_or_a_placeholder(
    pair: Dict[str, Any],
) -> None:
    owner = {"name": "owner", "value": "circulation"}
    assert sanitize({"labels": [pair, owner]}) == {"labels": [pair, owner]}


@pytest.mark.parametrize(
    "text",
    [
        "sv=1?sig=ab12",
        "a=1?apikey=xyz",
        "a=1?bearer=xyz",
        "x=y?sas=ab12",
        "a=1?cookie=xyz",
        "a=1?jwt=xyz",
        "auth_type=oauth?token=xyz",
    ],
)
def test_a_secret_parameter_after_a_question_mark_is_still_read(text: str) -> None:
    """The parameters of a query text start after a ``?`` as well as after a ``&``, so a first
    parameter does not hide the second."""
    assert sanitize({"u": text, "owner": "circulation"}) == {"owner": "circulation"}


def test_a_switch_that_describes_a_secret_does_not_take_the_next_argument() -> None:
    args = ["tool", "--auth-required", "/data/in.csv", "--auth-type", _ENCODED, "--output", "x"]
    assert sanitize({"args": args}) == {
        "args": ["tool", "--auth-required", "/data/in.csv", "--output", "x"]
    }


@pytest.mark.parametrize(
    "pair",
    [
        {"property": "auth_type", "value": _PASSWORD},
        {"property": "db_password", "value": _PASSWORD},
        {"name": "auth_type", "defaultValue": _PASSWORD},
        {"name": "token_type", "values": _PASSWORD},
        {"name": "display", "key": "token_type", "value": _PASSWORD},
        {"parameter_name": "token_type", "parameter_value": _PASSWORD},
        {"field": "auth_type", "v": _PASSWORD},
        {"name": "t%6fken_type", "value": _PASSWORD},
    ],
)
def test_the_odps_sanitiser_reads_the_pairs_the_shared_filter_reads(pair: Dict[str, Any]) -> None:
    owner = {"name": "owner", "value": "circulation"}
    assert sanitize({"labels": [pair, owner]}) == {"labels": [owner]}
    assert strip_internal({"labels": [pair, owner]}, [0]) == {"labels": [owner]}


@pytest.mark.parametrize(
    "pair",
    [
        {"property": "auth_type", "value": "oauth"},
        {"field": "owner", "value": "circulation"},
        {"parameter_name": "token_type", "parameter_value": "bearer"},
    ],
)
def test_a_pair_of_a_plain_label_stays_whatever_its_key_names(pair: Dict[str, Any]) -> None:
    node = {"labels": [pair, {"name": "owner", "value": "circulation"}]}
    assert sanitize(node) == node
    assert strip_internal(node, [0]) == node


@pytest.mark.parametrize("key", ["%61uth_type", "t%6fken_provider", "%70assword"])
def test_a_percent_escaped_key_is_read_in_both_modules(key: str) -> None:
    node = {key: _PASSWORD, "owner": "circulation"}
    assert sanitize(node) == {"owner": "circulation"}
    assert strip_internal(node, [0]) == {"owner": "circulation"}


@pytest.mark.parametrize(
    "text",
    [
        "https://garden.example/p?auth_type=basic.",
        "See https://garden.example/p?auth_type=basic. Thanks",
        "x=1&auth_type=basic.",
        "?token_type=Bearer)",
    ],
)
def test_a_sentence_that_ends_on_a_plain_describing_parameter_is_kept_by_the_sanitiser(
    text: str,
) -> None:
    result = sanitize({"d": text, "owner": "circulation"})
    assert result["owner"] == "circulation"
    assert "d" in result


def test_a_credential_before_the_end_of_a_sentence_is_still_read() -> None:
    assert not publishable(f"See https://garden.example/p?auth_type={_PASSWORD}. Thanks")
    assert sanitize({"d": f"x=1&auth_type={_PASSWORD}.", "owner": "circulation"}) == {
        "owner": "circulation"
    }


@pytest.mark.parametrize(
    ("rule", "kept"),
    [
        (
            {"field": "password", "rule": "not_null", "value": 1},
            {"field": "password", "rule": "not_null"},
        ),
        (
            {"field": "auth_type", "rule": "one_of", "value": "oauth"},
            {"field": "auth_type", "rule": "one_of", "value": "oauth"},
        ),
    ],
)
def test_a_definition_that_holds_a_pair_beside_other_keys_loses_only_its_values(
    rule: Dict[str, Any], kept: Dict[str, Any]
) -> None:
    """Like the shared filter: a custom property goes whole, a rule that names a secret column keeps
    its other keys and loses the value."""
    assert sanitize({"quality": [rule]}) == {"quality": [kept]}
    assert strip_internal({"quality": [rule]}, [0]) == {"quality": [kept]}
