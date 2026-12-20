# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A flag, a null word, a short number or a short glob is no secret: the registry never takes one.

A literal in the registry is masked wherever it stands as a whole word, so ``true`` would blank
every boolean of a JSON log record and ``5`` every count. A variable named like a credential
(``CI_PAT=true``, ``X_TOKEN=0``) or a key that names one (``password: false``) can hold such a
value, and the name does not make it a secret. Every path into the registry goes through
``_acceptable_secret``, which refuses these values whatever the key; any other value keeps the
rule it had (a short word under a credential key is still masked as a whole word). The
``key=value`` rules of the text redactor mask the value where it stands and register nothing, so
a harmless value after a credential name is masked there and left alone elsewhere.
"""

from __future__ import annotations

import pytest

from fluid_build.observability import secret_redactor as sr
from fluid_build.observability.secret_redactor import redact_secret_text

pytestmark = pytest.mark.unit

TOKEN = "ghp_" + "Zq8vN2mK4pL7wR1tYx9c"

#: Values that are no secret: a flag, a null word, a number under 6 characters, a short glob.
HARMLESS = [
    "true",
    "false",
    "True",
    "FALSE",
    " Yes ",
    "no",
    "on",
    "OFF",
    "null",
    "None",
    "nil",
    "undefined",
    "5",
    "4",
    "0",
    "-3",
    "0.5",
    "12345",
    "*.py",
    "*",
    "?.sql",
    "p?ss",
    '"true"',
    "'false'",
    '"5"',
]

#: Values that stay registered: a real short or long credential, a number of 6 or more digits.
KEPT = ["hunter2", "minio123", "changeme", "ab", "x", "a1b2c", "123456", "1734567890", TOKEN]


@pytest.fixture()
def clean_registry():
    sr.forget_known_secrets()
    yield
    sr.forget_known_secrets()


@pytest.mark.parametrize("value", HARMLESS)
def test_a_harmless_literal_is_not_registered_under_a_credential_key(
    value: str, clean_registry
) -> None:
    assert sr.register_secret(value, credential_key=True) is False
    assert sr.known_secret_count() == 0


@pytest.mark.parametrize("value", KEPT)
def test_any_other_literal_is_still_registered_under_a_credential_key(
    value: str, clean_registry
) -> None:
    assert sr.register_secret(value, credential_key=True) is True
    assert sr.known_secret_count() == 1


@pytest.mark.parametrize("value", HARMLESS)
def test_the_environment_harvest_skips_a_harmless_literal(value: str, clean_registry) -> None:
    assert sr.register_secrets_from_environ({"FOO_PAT": value, "X_TOKEN": value}) == 0
    assert sr.known_secret_count() == 0
    line = f"ok: {value.strip()} and again {value.strip()}"
    assert redact_secret_text(line) == line


@pytest.mark.parametrize("value", KEPT)
def test_the_environment_harvest_keeps_a_real_credential(value: str, clean_registry) -> None:
    assert sr.register_secrets_from_environ({"GITHUB_PAT": value}) == 1
    assert redact_secret_text(f"seen {value} here") == "seen ***REDACTED*** here"


@pytest.mark.parametrize("value", HARMLESS)
def test_the_contract_walk_skips_a_harmless_literal(value: str) -> None:
    for key in ("password", "pass", "token", "pat", "api_key", "secret"):
        assert sr.collect_secret_values({key: value}) == ()
        assert sr.collect_secret_values({"extensions": {"x": {key: value}}}) == ()
        assert sr.collect_secret_values({key: [value]}) == ()


@pytest.mark.parametrize("value", KEPT)
def test_the_contract_walk_keeps_a_real_credential(value: str) -> None:
    assert sr.collect_secret_values({"password": value}) == (value,)
    assert sr.collect_secret_values({"extensions": {"x": {"token": [value]}}}) == (value,)


def test_a_pass_count_and_a_flag_in_a_contract_leave_the_counts_and_flags_alone() -> None:
    # pragma: allowlist nextline secret
    contract = {"pass": "5", "token": "true", "pat": "false", "api_key": "null"}
    text = "tests passed: 5, ok: true, skipped: false, value: null"
    assert redact_secret_text(text, extra_secrets=sr.collect_secret_values(contract)) == text


@pytest.mark.parametrize("value", HARMLESS)
def test_an_extra_secret_of_one_call_skips_a_harmless_literal(value: str) -> None:
    text = f"count {value.strip()} of {value.strip()}"
    assert redact_secret_text(text, extra_secrets=[value]) == text


def test_an_extra_secret_of_one_call_keeps_a_real_short_one() -> None:
    assert redact_secret_text("pw ab here", extra_secrets=["ab"]) == "pw ***REDACTED*** here"


@pytest.mark.parametrize("value", ["undefined", "None", "NIL"])
def test_a_placeholder_variable_that_holds_a_null_word_is_not_registered(
    value: str, monkeypatch: pytest.MonkeyPatch, clean_registry
) -> None:
    from fluid_build.build_runners.base import _register_placeholder_secrets

    monkeypatch.setenv("PARTNER_API_TOKEN", value)
    _register_placeholder_secrets({"sql": "select '{{ env.PARTNER_API_TOKEN }}'"})
    assert sr.known_secret_count() == 0


def test_a_placeholder_variable_that_holds_a_real_credential_is_registered(
    monkeypatch: pytest.MonkeyPatch, clean_registry
) -> None:
    from fluid_build.build_runners.base import _register_placeholder_secrets

    monkeypatch.setenv("PARTNER_API_TOKEN", TOKEN)
    _register_placeholder_secrets({"sql": "select '{{ env.PARTNER_API_TOKEN }}'"})
    assert sr.known_secret_count() == 1
    assert redact_secret_text(f"a {TOKEN} b") == "a ***REDACTED*** b"


# ── the key=value rules: they mask in place and register nothing ─────────────


@pytest.mark.parametrize(
    ("line", "masked"),
    [
        ("FOO_PAT=true and true", "FOO_PAT=***REDACTED*** and true"),
        ("tests.pass: 5 and 5 passed", "tests.pass: ***REDACTED*** and 5 passed"),
        ("E2E-PASS=4 and 4 jobs", "E2E-PASS=***REDACTED*** and 4 jobs"),
        ("file_pat=*.py then *.py again", "file_pat=***REDACTED*** then *.py again"),
    ],
)
def test_a_harmless_value_after_a_credential_name_is_masked_only_where_it_stands(
    line: str, masked: str, clean_registry
) -> None:
    assert redact_secret_text(line) == masked
    assert sr.known_secret_count() == 0


def test_a_real_token_after_a_credential_name_is_masked_elsewhere_once_it_is_held(
    clean_registry,
) -> None:
    line = f"GITHUB_PAT={TOKEN} then {TOKEN} again"
    assert redact_secret_text(line) == f"GITHUB_PAT=***REDACTED*** then {TOKEN} again"
    assert sr.register_secrets_from_environ({"GITHUB_PAT": TOKEN}) == 1
    assert redact_secret_text(line) == "GITHUB_PAT=***REDACTED*** then ***REDACTED*** again"
