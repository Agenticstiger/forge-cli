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
    describes_a_secret,
    is_secret_key,
    is_secret_reference_key,
)
from fluid_build.providers._export_safety import DROP, publishable, strip_internal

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
