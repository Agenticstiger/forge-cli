# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Free text that names a mode key follows the value gate.

The text ``NAME=value`` rules do not read a mode key such as ``AUTH_TYPE``. What masks
``AUTH_TYPE='<value>'`` in a description, a log line or a table comment is the registry: the
value is held as a literal because a contract holds it under a mode key (``auth_type: <value>``)
or because a build names it as ``{{ env.AUTH_TYPE }}``. A known mode word stays visible
(``AUTH_TYPE='basic'``) and any other value is masked, whichever way the text spells the key.
Credential-shaped literals are built from parts so no file holds a whole one.
"""

from __future__ import annotations

import pytest

from fluid_build.observability import secret_redactor as sr
from fluid_build.observability.secret_redactor import redact_secret_text

pytestmark = pytest.mark.unit

TOKEN = "Zq8vN2mK" + "4pL7wR1t"

#: Mode keys, as a contract spells them and as free text spells them.
KEYS = [
    "authn",
    "authz",
    "authenticator",
    "auth_type",
    "authMode",
    "oauth_flow",
    "author",
    "api_authn",
    "github_authz",
    "x_auth_method",
]


@pytest.fixture()
def clean_registry():
    sr.forget_known_secrets()
    yield
    sr.forget_known_secrets()


def _contract(key: str, value: str) -> dict:
    return {
        "id": "library.loans",
        "description": f"Loader settings: {key.upper()}='{value}', set as {key}: {value}.",
        "extensions": {"partner": {key: value}},
        "exposes": [{"exposeId": "loans"}],
    }


@pytest.mark.parametrize("key", KEYS)
def test_a_value_that_is_no_mode_word_is_masked_in_free_text_beside_its_key(key: str) -> None:
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    comment = _build_horizon_table_comment(_contract(key, TOKEN))
    assert TOKEN not in comment
    first = comment.splitlines()[0]
    assert f"{key.upper()}='***REDACTED***'" in first
    assert f"set as {key}: ***REDACTED***." in first


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("mode", ["basic", "custom", "externalbrowser"])
def test_a_mode_word_stays_visible_in_free_text_beside_its_key(key: str, mode: str) -> None:
    from fluid_build.iac.providers.snowflake import _build_horizon_table_comment

    comment = _build_horizon_table_comment(_contract(key, mode))
    first = comment.splitlines()[0]
    assert f"{key.upper()}='{mode}'" in first
    assert f"set as {key}: {mode}." in first
    assert "REDACTED" not in first


@pytest.mark.parametrize(
    "name",
    ["AUTH_TYPE", "AUTH_MODE", "AUTH_METHOD", "SNOWFLAKE_AUTHENTICATOR", "AUTHN", "AUTHZ"],
)
def test_a_build_variable_that_names_a_mode_masks_the_free_text_unless_it_holds_a_mode_word(
    name: str, monkeypatch: pytest.MonkeyPatch, clean_registry
) -> None:
    from fluid_build.build_runners.base import _register_placeholder_secrets

    monkeypatch.setenv(name, TOKEN)
    _register_placeholder_secrets({"sql": "select '{{ env.%s }}'" % name})
    text = f"{name}='{TOKEN}' then {TOKEN}"
    assert redact_secret_text(text) == f"{name}='***REDACTED***' then ***REDACTED***"

    sr.forget_known_secrets()
    monkeypatch.setenv(name, "oauth")
    _register_placeholder_secrets({"sql": "select '{{ env.%s }}'" % name})
    text = f"{name}='oauth' then oauth"
    assert redact_secret_text(text) == text
