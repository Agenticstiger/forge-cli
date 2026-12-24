# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A key that names an authentication mode keeps a value unregistered only when it is a mode word.

A key whose last word is ``authn``, ``authz``, ``authenticator`` or ``author``, or whose last two
words are ``auth``, ``oauth``, ``authentication`` or ``authorization`` and then ``type``, ``mode``,
``method``, ``scheme`` or ``flow``, holds a mode as a rule (``policy.authn: custom``). A mode is a
word of ordinary text, which an exact-match mask would rewrite wherever its letters appear
(``custom`` inside ``customer``), so the literal registry leaves a known mode word out. Any other
value under such a key is registered and masked, as under every credential key, and so is a value
under a key outside that list (``authority``, ``auth_provider``). Credential-shaped literals are
built from parts so no file holds a whole one.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Set

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build.observability import secret_redactor as sr
from fluid_build.observability.secret_redactor import redact_secret_text

pytestmark = pytest.mark.unit

TOKEN = "Zq8vN2mK" + "4pL7wR1t"
PW = "Pa" + "ss-w0rd-X" + "7731"

#: Keys that held a value the registry left out: each names a mode or a person, or looks like one.
REVIEWED_KEYS = [
    "authn",
    "authz",
    "authenticator",
    "auth_type",
    "authMode",
    "oauth_flow",
    "auth_provider",
    "author",
    "authority",
    "authorizer",
    "authorise",
    "api_authn",
    "github_authz",
    "x_auth_method",
]

#: The words a mode key may hold without the value being registered, as documented.
DOCUMENTED_MODE_WORDS = frozenset(
    {
        # the contract schema's policy.authn
        "api_key",
        "custom",
        "iam",
        "jwt",
        "none",
        "oauth2",
        "oidc",
        # the authenticator values of the Snowflake connector and provider
        "externalbrowser",
        "oauth",
        "oauth_authorization_code",
        "oauth_client_credentials",
        "programmatic_access_token",
        "snowflake",
        "snowflake_jwt",
        "username_password_mfa",
        "workload_identity",
        # plain authentication scheme words
        "basic",
        "bearer",
        "digest",
        "pat",
    }
)


@pytest.fixture()
def clean_registry():
    sr.forget_known_secrets()
    yield
    sr.forget_known_secrets()


# ── the value gate ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", REVIEWED_KEYS)
def test_a_value_that_is_no_mode_word_is_collected_under_each_reviewed_key(key: str) -> None:
    assert sr.collect_secret_values({"extensions": {"partner": {key: TOKEN}}}) == (TOKEN,)
    assert sr.collect_secret_values({key: TOKEN}) == (TOKEN,)
    assert sr.collect_secret_values({"exposes": [{"labels": {key: TOKEN}}]}) == (TOKEN,)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("authn", "custom"),
        ("authn", "none"),
        ("authn", "iam"),
        ("authn", "jwt"),
        ("authn", "oidc"),
        ("authn", "oauth2"),
        ("authn", "api_key"),
        ("authn", "  Custom  "),
        ("AuthN", "JWT"),
        ("authz", "none"),
        ("authenticator", "externalbrowser"),
        ("authenticator", "EXTERNALBROWSER"),
        ("authenticator", "snowflake"),
        ("authenticator", "oauth"),
        ("authenticator", "snowflake_jwt"),
        ("authenticator", "username_password_mfa"),
        ("authenticator", "programmatic_access_token"),
        ("authenticator", "workload_identity"),
        ("authenticator", "oauth_authorization_code"),
        ("authenticator", "oauth_client_credentials"),
        ("snowflake_authenticator", "externalbrowser"),
        ("SNOWFLAKE_AUTHENTICATOR", "externalbrowser"),
        ("auth_type", "basic"),
        ("authType", "bearer"),
        ("auth-mode", "digest"),
        ("auth.method", "none"),
        ("rest.auth.type", "basic"),
        ("oauth_flow", "oauth_authorization_code"),
        ("authentication_type", "basic"),
        ("authorization_scheme", "bearer"),
        ("api_authn", "custom"),
        ("github_authz", "none"),
        ("x_auth_method", "oauth"),
        ("auth_method", "pat"),
    ],
)
def test_a_known_mode_word_stays_out_of_the_registry(key: str, value: str) -> None:
    assert sr.collect_secret_values({key: value}) == ()
    assert sr.collect_secret_values({"policy": {key: value}}) == ()
    assert sr.collect_secret_values({"exposes": [{"policy": {key: value}}]}) == ()


def test_each_item_of_a_list_under_a_mode_key_gets_its_own_verdict() -> None:
    assert sr.collect_secret_values({"authn": ["custom", TOKEN, "none"]}) == (TOKEN,)
    assert sr.collect_secret_values({"policy": {"authn": {"password": PW, "type": "custom"}}}) == (
        PW,
    )


@pytest.mark.parametrize(
    "value", ["custom", " Custom ", "EXTERNALBROWSER", "oauth2", "\tjwt\n", "Snowflake_JWT"]
)
def test_a_known_mode_word_is_one(value: str) -> None:
    assert sr.is_auth_mode_word(value) is True


@pytest.mark.parametrize(
    "value", [TOKEN, "customer", "custom value", "jwt.", "", "   ", None, 5, ["custom"]]
)
def test_anything_else_is_no_mode_word(value: Any) -> None:
    assert sr.is_auth_mode_word(value) is False


def test_the_mode_words_are_the_documented_list() -> None:
    assert sr.AUTH_MODE_WORDS == DOCUMENTED_MODE_WORDS


def _enum_of(node: Any, name: str) -> Set[str]:
    found: Set[str] = set()
    if isinstance(node, dict):
        declared = node.get(name)
        if isinstance(declared, dict) and isinstance(declared.get("enum"), list):
            found.update(str(item) for item in declared["enum"])
        for item in node.values():
            found |= _enum_of(item, name)
    elif isinstance(node, list):
        for item in node:
            found |= _enum_of(item, name)
    return found


def test_the_list_holds_every_policy_authn_value_of_every_bundled_schema() -> None:
    schemas = Path(sr.__file__).resolve().parents[1] / "schemas"
    found: Set[str] = set()
    for path in sorted(schemas.glob("*.json")):
        found |= _enum_of(json.loads(path.read_text(encoding="utf-8")), "authn")
    assert found, "no bundled schema declares policy.authn"
    assert found <= sr.AUTH_MODE_WORDS, sorted(found - sr.AUTH_MODE_WORDS)


# ── the key rule: what a mode key is ─────────────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        "authn",
        "authz",
        "authenticator",
        "author",
        "AUTHOR",
        "snowflake_authenticator",
        "api_authn",
        "github_authz",
        "auth_type",
        "authMode",
        "auth_method",
        "auth_scheme",
        "auth_flow",
        "oauth_flow",
        "oauth_type",
        "authentication_mode",
        "authentication.method",
        "authorization_type",
        "authorizationScheme",
        "x_auth_method",
        "rest.auth.type",
    ],
)
def test_these_keys_name_a_mode(name: str) -> None:
    assert sr.is_auth_mode_key_name(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "authority",
        "authorities",
        "authorizer",
        "authorize",
        "authorized",
        "authorise",
        "authoriser",
        "authorising",
        "authoritative",
        "auth_provider",
        "auth_strategy",
        "auth_kind",
        "oauth_provider",
        "authentication_strategy",
        "authn_type",
        "authz_mode",
        "oauth2_flow",
        "authorisation_type",
        "auth",
        "authorization",
        "authentication",
    ],
)
def test_these_keys_are_registered_whatever_they_hold(name: str) -> None:
    assert sr.is_auth_mode_key_name(name) is False
    assert sr.collect_secret_values({name: TOKEN}) == (TOKEN,)
    assert sr.collect_secret_values({name: "custom"}) == ("custom",)


# ── what the published comment shows ─────────────────────────────────────────


def _contract(**extra: object) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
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


@pytest.mark.parametrize("key", REVIEWED_KEYS)
def test_the_table_comment_masks_the_value_under_each_reviewed_key(key: str) -> None:
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    comment = _build_horizon_table_comment(_contract(extensions={"partner": {key: TOKEN}}))
    assert TOKEN not in comment
    assert "***REDACTED***" in comment
    assert "Weekly customer revenue mart." in comment
    assert "authn: custom" in comment
    assert "***REDACTED***er" not in comment


def test_the_table_comment_keeps_a_mode_word_readable_beside_a_masked_value() -> None:
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    comment = _build_horizon_table_comment(
        _contract(
            extensions={
                "partner": {"authenticator": "externalbrowser", "authn": "custom", "author": TOKEN}
            }
        )
    )
    assert "authenticator: externalbrowser" in comment
    assert "authn: custom" in comment
    assert TOKEN not in comment


_SMOKE = Path(__file__).resolve().parents[2] / "examples" / "snowflake" / "smoke"


@pytest.fixture()
def smoke_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The variables the smoke example names, set to neutral values; the run in ``tmp_path``."""
    text = (_SMOKE / "contract.fluid.yaml").read_text(encoding="utf-8")
    for name in set(re.findall(r"\{\{\s*env\.([A-Z0-9_]+)\s*\}\}", text)):
        monkeypatch.setenv(name, f"SHELF_{name}"[:60])
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "shelforg-shelfacct")
    monkeypatch.delenv("FLUID_ENV", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_generate_iac_masks_the_value_under_every_reviewed_key_and_keeps_the_mode(
    smoke_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = yaml.safe_load((_SMOKE / "contract.fluid.yaml").read_text(encoding="utf-8"))
    contract["description"] = "Weekly customer revenue mart."
    contract["fluidVersion"] = "0.7.7"  # has ``extensions``, as 0.7.3 and later do
    contract["extensions"] = {"partner": {key: TOKEN for key in REVIEWED_KEYS}}
    for expose in contract["exposes"]:
        expose.setdefault("policy", {})["authn"] = "custom"
    path = smoke_env / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    out = smoke_env / "iac"
    rc = cli_mod.main(["generate", "iac", str(path), "--provider", "snowflake", "--out", str(out)])
    captured = capsys.readouterr()
    assert rc == 0, captured.out[-3000:] + captured.err[-3000:]
    module = (out / "main.tf.json").read_text(encoding="utf-8")
    assert TOKEN not in module
    assert module.count("***REDACTED***") >= len(REVIEWED_KEYS)
    assert "Weekly customer revenue mart." in module
    assert "***REDACTED***er" not in module
    assert TOKEN not in captured.out + captured.err


# ── the placeholder path: the same gate on a variable's value ────────────────


@pytest.mark.parametrize(
    ("name", "value", "registered"),
    [
        ("AUTH_MODE", TOKEN, True),
        ("AUTH_MODE", "oauth", False),
        ("AUTH_MODE", "  OAuth  ", False),
        ("SNOWFLAKE_AUTHENTICATOR", "externalbrowser", False),
        ("SNOWFLAKE_AUTHENTICATOR", TOKEN, True),
        ("AUTHN", "custom", False),
        ("AUTHN", TOKEN, True),
        ("AUTHOR", "Dana Lee Kim", True),
        ("AUTH_TYPE", "basic", False),
        # not a mode name: registered whatever it holds, as before
        ("AUTH_PROVIDER", "custom", True),
        ("AUTHORITY", "custom", True),
    ],
)
def test_a_mode_variable_is_registered_unless_it_holds_a_mode_word(
    name: str,
    value: str,
    registered: bool,
    monkeypatch: pytest.MonkeyPatch,
    clean_registry,
) -> None:
    from fluid_build.build_runners.base import _register_placeholder_secrets

    monkeypatch.setenv(name, value)
    _register_placeholder_secrets({"sql": "select '{{ env.%s }}'" % name})
    assert (sr.known_secret_count() == 1) is registered
    shown = redact_secret_text(f"a {value} b")
    assert (shown == "a ***REDACTED*** b") is registered
