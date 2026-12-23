# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The structured masker reads a key name by its last word, and a log template keeps one marker.

A key that names where a credential is kept or how it is obtained (``credential_store``,
``token_url``, ``authentication``) keeps its value, a URL value still has its password masked by
its shape. ``secret_id`` is a credential, ``secret_name`` and ``token_id`` name a thing. A list of
strings under a credential key is masked string by string. A log template whose placeholder
follows ``key=`` prints one marker.
"""

from __future__ import annotations

import logging

import pytest

pytestmark = pytest.mark.unit

HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED_VALUE = "Hunter2value9"  # pragma: allowlist secret
MARKER = "***REDACTED***"


@pytest.fixture(autouse=True)
def held(monkeypatch):
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


# -- 1: descriptor words ------------------------------------------------------------------

DESCRIPTORS = {
    "credential_store": "keychain",
    "authentication": "oidc-device",
    "authority": "login.example.net",
    "token_url": "https://login.example.net/token",
    "token_endpoint": "https://login.example.net/oauth/token",
    "tokenizer": "wordpiece",
    "secret_store": "vault-primary",  # pragma: allowlist secret
    "credential_source": "environment",
    "secret_provider": "vault",  # pragma: allowlist secret
    "password_backend": "keyring",  # pragma: allowlist secret
    "token_method": "post",
    "credential_scheme": "bearer-header",
    "key_uri": "kms://alias/orders",
}


def test_keys_that_name_a_store_or_a_location_keep_their_value():
    from fluid_build.util.masked_values import mask_emitted, mask_printed, mask_stored

    for mask in (mask_emitted, mask_printed, mask_stored):
        assert mask(dict(DESCRIPTORS)) == DESCRIPTORS


def test_doctor_document_keeps_the_credential_store():
    from fluid_build.cli.doctor import _masked_document

    document = {"secrets": {"credential_store": "keychain", "vault": {"token_url": "x"}}}

    assert _masked_document(document) == document


def test_doctor_document_says_what_the_vault_token_may_do():
    from fluid_build.cli.doctor import _masked_document

    vault = {
        "auth_method": "token:VAULT_TOKEN",
        "token_ttl_seconds": 3600,
        "token_policies": ["default", "ci-reader"],
        "token_error": "lookup-self answered HTTP 403",
        "error": "",
    }
    document = {"secrets": {"vault": vault}}

    assert _masked_document(document) == document
    vault["token_error"] = f"refused https://svc:{KEYED_VALUE}@vault.example.net"
    vault["token_policies"] = ["default", f"password={KEYED_VALUE}"]
    shown = _masked_document(document)["secrets"]["vault"]
    assert KEYED_VALUE not in str(shown)
    assert "vault.example.net" in shown["token_error"]
    assert shown["token_policies"][0] == "default"


def test_a_url_under_a_descriptor_key_still_has_its_password_masked():
    from fluid_build.util.masked_values import mask_emitted

    masked = mask_emitted({"token_url": f"https://svc:{KEYED_VALUE}@login.example.net/token"})

    assert KEYED_VALUE not in masked["token_url"]
    assert "login.example.net" in masked["token_url"]


# -- 2: secret_id, descriptors of a credential, lists -------------------------------------


def test_secret_id_is_a_credential_and_a_name_or_an_id_is_not():
    from fluid_build.util.masked_values import mask_emitted

    assert mask_emitted({"secret_id": "approle-value-1", "password_id": "p-1"}) == {
        "secret_id": MARKER,
        "password_id": MARKER,
    }
    kept = {
        "secret_name": "db_pass",  # pragma: allowlist secret
        "token_id": "t-17",
        "api_key_id": "k-3",
        "client_secret_mode": "basic",  # pragma: allowlist secret
        "client_secret_type": "shared",  # pragma: allowlist secret
        "client_secret_kind": "static",  # pragma: allowlist secret
    }
    assert mask_emitted(dict(kept)) == kept


def test_a_list_of_strings_under_a_credential_key_is_masked_string_by_string():
    from fluid_build.util.masked_values import mask_emitted

    masked = mask_emitted({"password": ["x1", "", 7, None], "tokens": ["a1", "b2"]})

    assert masked["password"] == [MARKER, "", 7, None]
    assert masked["tokens"] == [MARKER, MARKER]


def test_a_mapping_under_a_credential_key_is_walked():
    from fluid_build.util.masked_values import mask_emitted

    masked = mask_emitted({"credentials": {"password": "x1", "user": "svc"}})

    assert masked == {"credentials": {"password": MARKER, "user": "svc"}}


# -- 3: the log template ------------------------------------------------------------------


def _printed(template, args):
    from fluid_build.observability.secret_redactor import SecretRedactingFilter

    record = logging.LogRecord("t", logging.INFO, __file__, 1, template, args, None)
    SecretRedactingFilter().filter(record)
    return record.getMessage()


@pytest.mark.parametrize(
    ("template", "args", "expected"),
    [
        ("password=%s", ("x",), f"password={MARKER}"),
        ("token: %s", ("x",), f"token: {MARKER}"),
        ("url=%s&x=%s", ("a", "b"), "url=a&x=b"),
        ("plain prose %s", ("a",), "plain prose a"),
        ("plain %s prose", ("a",), "plain a prose"),
    ],
)
def test_a_template_prints_one_marker(template, args, expected):
    assert _printed(template, args) == expected


def test_a_template_with_a_registered_value_is_still_masked():
    text = _printed(f"saw {HELD} then %s", ("a",))

    assert HELD not in text
    assert text.endswith("then a")
