# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract's authentication mode is not a credential.

``policy.authn`` holds a mode from a fixed list (``custom``, ``none``, ``iam``, ``jwt``, ...).
The redactor's key list has a bare ``auth`` part, which also matches ``authn``, ``authz``,
``author`` and ``authenticator``. A value found under such a key was registered as a secret
literal, and a literal is masked wherever its letters appear, so ``custom`` turned
``customer`` into ``***REDACTED***er`` in a table comment. A key whose LAST word names a mode
(``authn``, ``snowflake_authenticator``, ``auth_type``) keeps a known mode word out of the
registry (the value gate: ``test_auth_mode_value_gate.py``); a key that goes on after the mode
word (``authn_data``, ``authentication_header``, ``okta_authn_cookie``) holds what its last word
names, and a key with a letter outside ASCII is read as written, so both are registered as
before. Credential-shaped literals are built from parts so no file holds a whole one.
"""

from __future__ import annotations

import pytest

from fluid_build.observability import secret_redactor as sr
from fluid_build.observability.secret_redactor import redact_secret_text

pytestmark = pytest.mark.unit

PW = "Pa" + "ss-w0rd-X" + "7731"
PW2 = "Qz" + "ss-w0rd-Y" + "8842"
PW3 = "Rx" + "ss-w0rd-Z" + "9953"
BASIC = "Basic " + "dXNlcjpw" + "YXNzd29yZA=="
BEARER = "Bearer " + "abc123" + "def456ghi"


@pytest.fixture()
def clean_registry():
    sr.forget_known_secrets()
    yield
    sr.forget_known_secrets()


# ── the collector: a mode is not a secret ────────────────────────────────────


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("authn", "custom"),
        ("authn", "none"),
        ("authn", "iam"),
        ("authn", "jwt"),
        ("authN", "custom"),
        ("AuthN", "custom"),
        ("authz", "none"),
        ("authZ", "none"),
        ("authenticator", "externalbrowser"),
        ("snowflake_authenticator", "externalbrowser"),
        ("SNOWFLAKE_AUTHENTICATOR", "externalbrowser"),
        ("auth_type", "basic"),
        ("authType", "basic"),
        ("auth-mode", "digest"),
        ("auth.method", "oauth_client_credentials"),
        ("rest.auth.type", "basic"),
        ("oauth_flow", "oauth_authorization_code"),
        ("authentication_type", "basic"),
        ("authentication.method", "digest"),
        ("authorization_type", "bearer"),
        ("authorizationType", "bearer"),
    ],
)
def test_a_known_mode_word_is_not_collected(key: str, value: str) -> None:
    assert sr.collect_secret_values({key: value}) == ()
    assert sr.collect_secret_values({"policy": {key: value}}) == ()
    assert sr.collect_secret_values({"exposes": [{"policy": {key: value}}]}) == ()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("auth", BASIC),
        ("authorization", BEARER),
        ("Authorization", BEARER),
        ("auth_token", PW),
        ("authToken", PW),
        ("auth_key", PW),
        ("authKey", PW),
        ("authkey", PW),
        ("auth_header", BASIC),
        ("x-auth", PW),
        ("proxy_auth", PW),
        ("basic_auth", PW),
        ("authn_secret", PW),
        ("authz_password", PW),
        ("authenticator_token", PW),
        ("author_password", PW),
        ("oauth_token", PW),
        ("auth_type_secret", PW),
    ],
)
def test_a_credential_under_an_auth_key_is_still_collected(key: str, value: str) -> None:
    assert sr.collect_secret_values({key: value}) == (value,)
    assert sr.collect_secret_values({"exposes": [{"binding": {key: value}}]}) == (value,)


@pytest.mark.parametrize(
    "key",
    [
        # a key that goes on after the mode word holds what its last word names
        "authentication",
        "x-authentication",
        "authentication_header",
        "partner_authentication_header",
        "authn_header",
        "authn_info",
        "authn_data",
        "authn_creds",
        "authn_cred",
        "auth_mode_cred",
        "authn_pin",
        "authn_code",
        "auth_flow_code",
        "authFlowCode",
        "author_privkey",
        "authn_hash",
        "authenticator_creds",
        "authenticator_blob",
        "authenticator_params",
        "authentication_cookie",
        "okta_authn_cookie",
        "authz_context",
        "www_authenticate",
        "authority_key",
        "author_pw",
        "auth_provider_key",
        "oauth_flow_secret",
        "auth_type_session",
        "auth_mode_signature",
        "SNOWFLAKE_AUTHENTICATOR_PASSCODE",
        # a credential word before a trailing mode word that the key list does not know
        "creds_authn",
        "cred_authn",
        "hmac_authn",
        "private_authn",
        "otp_authn",
        "session_authn",
        "cookie_authn",
        "passcode_authenticator",
        "totp_authenticator",
        # an operator namespace is the operator's whatever its last word is
        "FLUID_PII_AUTHOR",
        "FLUID_DISTORTION_AUTHN",
        "fluid-pii-author",
        # a letter outside ASCII, or a camel-case split inside a word: read as written
        "authn_tоken",
        "authn_ｔｏｋｅｎ",
        "authnToKen",
    ],
)
def test_a_key_that_goes_on_after_a_mode_word_is_still_collected(key: str) -> None:
    assert sr.collect_secret_values({key: PW}) == (PW,)
    assert sr.collect_secret_values({"extensions": {"partnerApi": {key: PW}}}) == (PW,)


def test_a_mode_next_to_a_password_leaves_only_the_password(clean_registry) -> None:
    payload = {"policy": {"authn": "custom"}, "builds": [{"properties": {"password": PW}}]}
    assert sr.collect_secret_values(payload) == (PW,)
    assert sr.register_secrets_from_payload(payload) == 1
    assert redact_secret_text("customer " + PW) == "customer ***REDACTED***"


def test_the_key_predicate_still_flags_an_auth_mode_key_where_it_stands() -> None:
    """The broad predicate is unchanged: a value under ``authn`` is still masked in place."""
    assert sr.is_sensitive_key_name("authn")
    assert sr.is_sensitive_key_name("author")
    assert sr.redact_value({"authn": "custom"}) == {"authn": "***REDACTED***"}


@pytest.mark.parametrize(
    ("name", "mode"),
    [
        ("authn", True),
        ("AUTH_MODE", True),
        ("SNOWFLAKE_AUTHENTICATOR", True),
        ("AUTHOR", True),
        ("rest.auth.type", True),
        ("authentication_type", True),
        ("auth", False),
        ("AUTH_TOKEN", False),
        ("authorization", False),
        ("authn_secret", False),
        ("authn_data", False),
        ("AUTHENTICATION_HEADER", False),
        ("OKTA_AUTHN_COOKIE", False),
        ("FLUID_PII_AUTHOR", False),
        ("FLUID_DISTORTION_AUTHN", False),
        ("​FLUID_PII_AUTHOR", False),
        ("creds_authn", False),
        ("API_KEY", False),
        ("region", False),
        ("authority", False),
        ("authorizer", False),
        ("authorise", False),
        ("auth_provider", False),
        ("auth_strategy", False),
        ("auth_kind", False),
    ],
)
def test_is_auth_mode_key_name(name: str, mode: bool) -> None:
    assert sr.is_auth_mode_key_name(name) is mode


# ── the published comment: it keeps its words ────────────────────────────────


def _contract(**extra: object) -> dict:
    contract: dict = {
        "id": "finance.weekly_revenue",
        "description": "Weekly customer revenue mart.",
        "exposes": [
            {
                "exposeId": "weekly_revenue_table",
                "policy": {"authn": "custom"},
                "contract": {"schema": [{"name": "customer_id", "type": "STRING"}]},
            }
        ],
    }
    contract.update(extra)
    return contract


def test_the_table_comment_keeps_its_words_when_the_contract_sets_authn() -> None:
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    comment = _build_horizon_table_comment(_contract())
    assert "REDACTED" not in comment
    assert comment.startswith("Weekly customer revenue mart.")
    assert "name: customer_id" in comment
    assert "authn: custom" in comment


def test_the_table_comment_still_masks_a_real_credential_beside_authn() -> None:
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    comment = _build_horizon_table_comment(
        _contract(
            description="Weekly customer revenue mart, loaded with " + PW + ".",
            builds=[{"id": "seed", "properties": {"password": PW, "user": "SVC_LOADER"}}],
        )
    )
    assert PW not in comment
    assert comment.count("***REDACTED***") >= 2  # the build's password and the description's copy
    assert "customer revenue mart" in comment
    assert "user: SVC_LOADER" in comment
    assert "authn: custom" in comment
    assert "***REDACTED***er" not in comment


def test_the_table_comment_masks_a_credential_under_a_key_that_goes_on_after_a_mode_word() -> None:
    """Open parts of a contract (``extensions``, a build's environment) take any key name."""
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    comment = _build_horizon_table_comment(
        _contract(
            description="Weekly customer revenue mart, loaded with " + PW2 + ".",
            extensions={
                "partnerApi": {"authenticator_creds": PW, "authentication_header": PW2},
            },
            builds=[
                {
                    "id": "seed",
                    "execution": {
                        "runtime": {"environment": {"OKTA_AUTHN_COOKIE": PW3}},
                    },
                }
            ],
        )
    )
    for secret in (PW, PW2, PW3):
        assert secret not in comment
    assert "customer revenue mart" in comment
    assert "authn: custom" in comment


def test_the_comment_of_a_contract_with_every_mode_value_keeps_its_words() -> None:
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    for mode in ("oidc", "oauth2", "api_key", "none", "custom", "iam", "jwt"):
        contract = _contract(description="Nonetheless the customer william reads jwt, iam, none.")
        contract["exposes"][0]["policy"]["authn"] = mode
        comment = _build_horizon_table_comment(contract)
        assert "REDACTED" not in comment, mode
        assert "Nonetheless the customer william reads jwt, iam, none." in comment


# ── the placeholder path: an auth mode variable is not registered ─────────────


def test_a_mode_variable_in_a_build_is_not_registered_and_a_credential_is(
    monkeypatch: pytest.MonkeyPatch, clean_registry
) -> None:
    from fluid_build.build_runners.base import _register_placeholder_secrets

    monkeypatch.setenv("AUTH_MODE", "externalbrowser")
    monkeypatch.setenv("SNOWFLAKE_AUTHENTICATOR", "oauth")
    monkeypatch.setenv("PARTNER_API_TOKEN", PW)
    monkeypatch.setenv("AUTHENTICATION_HEADER", PW2)
    monkeypatch.setenv("OKTA_AUTHN_COOKIE", PW3)
    monkeypatch.setenv("FLUID_PII_AUTHOR", "operator-" + PW)
    names = (
        "AUTH_MODE SNOWFLAKE_AUTHENTICATOR PARTNER_API_TOKEN AUTHENTICATION_HEADER "
        "OKTA_AUTHN_COOKIE FLUID_PII_AUTHOR"
    ).split()
    _register_placeholder_secrets({"sql": " ".join("{{ env.%s }}" % n for n in names)})
    assert sr.known_secret_count() == 4
    line = " ".join(["externalbrowser", "oauth", PW, PW2, PW3, "operator-" + PW])
    assert redact_secret_text(line) == " ".join(
        ["externalbrowser", "oauth"] + ["***REDACTED***"] * 4
    )
