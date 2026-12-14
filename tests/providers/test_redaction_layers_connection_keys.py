# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One table over every redaction layer: an Azure connection string's keys and a Telegram
bot token are masked in all of them.

Same layers and the same placeholder reading as
``test_redaction_layers_url_userinfo.py``. Each text is assembled at run time, so no source
line holds a literal a secret scanner would take for a credential.
"""

from __future__ import annotations

import logging
from typing import Callable, Dict

import pytest

from fluid_build import _console
from fluid_build.observability.secret_redactor import (
    SecretRedactingFilter,
    redact_secret_text,
    redact_value,
)
from fluid_build.providers.aws.util import logging as aws_layer
from fluid_build.providers.gcp.util import logging as gcp_layer
from fluid_build.providers.local.util import logging as local_layer
from fluid_build.providers.snowflake.util import logging as snowflake_layer

pytestmark = [pytest.mark.unit]

MASK = "***REDACTED***"
VALUE = "Zm9v" + "YmFy" * 4 + "=="


def _through_the_log_filter(text: str) -> str:
    record = logging.LogRecord("fluid", logging.INFO, __file__, 1, text, None, None)
    SecretRedactingFilter().filter(record)
    return str(record.msg)


LAYERS: Dict[str, Callable[[str], str]] = {
    "console": _console._redact_str,
    "global": redact_secret_text,
    "log filter": _through_the_log_filter,
    "snowflake": snowflake_layer.redact_string,
    "local": local_layer.redact_string,
    "gcp": gcp_layer.redact_string,
    "aws": aws_layer.redact_string,
}

TEXTS = {
    "azure storage": f"DefaultEndpointsProtocol=https;AccountName=a;AccountKey={VALUE};Suffix=x",
    "service bus key": f"Endpoint=sb://x/;SharedAccessKeyName=n;SharedAccessKey={VALUE}",
    "service bus signature": f"SharedAccessSignature=sr=x&sig={VALUE}",
    "postgres client variable": f"PGPASSWORD={VALUE} psql -h h",
    "mysql client variable": f"export MYSQL_PWD={VALUE}; mysql",
    "telegram": "https://api.telegram.org/bot123456:" + "AbC-dEf" * 6 + "/getMe",
}


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("name", TEXTS)
def test_every_layer_masks_the_shape(layer: str, name: str) -> None:
    out = LAYERS[layer](TEXTS[name]).replace("[REDACTED]", MASK)
    assert VALUE not in out and "AbC-dEf" not in out
    assert MASK in out


DICT_LAYERS: Dict[str, Callable[[dict], dict]] = {
    "global": redact_value,
    "snowflake": snowflake_layer.redact_dict,
    "local": local_layer.redact_dict,
    "gcp": gcp_layer.redact_dict,
    "aws": aws_layer.redact_dict,
}


@pytest.mark.parametrize("layer", DICT_LAYERS)
@pytest.mark.parametrize(
    "key", ["accountKey", "account_key", "SharedAccessKey", "sharedAccessSignature"]
)
def test_every_layer_masks_the_value_of_an_azure_key(layer: str, key: str) -> None:
    out = DICT_LAYERS[layer]({key: VALUE, "name": "x"})
    assert VALUE not in str(out)
    assert out["name"] == "x"


@pytest.mark.parametrize(
    "key", ["accountKey", "account_key", "SharedAccessKey", "sharedAccessSignature"]
)
def test_the_key_name_predicate_knows_an_azure_key(key: str) -> None:
    from fluid_build.observability.secret_redactor import is_sensitive_key_name

    assert is_sensitive_key_name(key)


#: A value that starts with the placeholder is still a value: the whole token is masked.
#: Each row is the same shape with a plain value, to find the layers that mask the shape at all;
#: the AWS layer masks no ``password=`` and the GCP and local layers no ``password: x``, which
#: these rows do not change.
GLUED = {
    "a masked-looking prefix": (f"password={MASK}{VALUE}", f"password={VALUE}"),
    "a masked-looking prefix after a colon": (
        f"password: {MASK}{VALUE}",
        f"password: {VALUE}",
    ),
    "a quoted masked-looking prefix": (f'password="{MASK}{VALUE}"', f'password="{VALUE}"'),
    "an env assignment": (f"PGPASSWORD={MASK}tail-{VALUE}", f"PGPASSWORD={VALUE}"),
}


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize("name", GLUED)
def test_a_value_that_starts_with_the_placeholder_is_masked_to_the_end(
    layer: str, name: str
) -> None:
    glued, plain = GLUED[name]
    if VALUE in LAYERS[layer](plain):
        pytest.skip(f"the {layer} layer does not mask this shape at all")
    assert VALUE not in LAYERS[layer](glued)


@pytest.mark.parametrize("layer", LAYERS)
def test_a_known_value_followed_by_more_characters_is_masked_through_its_token(
    layer: str,
) -> None:
    from fluid_build.observability import secret_redactor

    known = "hunter2"
    try:
        secret_redactor.register_secret(known, credential_key=True)
        if known in LAYERS[layer](f"password={known} next=1"):
            pytest.skip(f"the {layer} layer holds no known values")
        out = LAYERS[layer](f"password={known}extra-{VALUE} next=1")
    finally:
        secret_redactor.forget_known_secrets()
    assert VALUE not in out and "extra" not in out
    assert out.endswith("next=1")


BASIC_CREDENTIAL = "c3ZjOnBhc3N3b3Jk"


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize(
    "header", ["Authorization: Basic ", "authorization=Basic ", 'Authorization: "Basic ']
)
def test_every_layer_masks_the_credential_of_a_basic_authorization_header(
    layer: str, header: str
) -> None:
    out = LAYERS[layer](header + BASIC_CREDENTIAL)
    assert BASIC_CREDENTIAL not in out


@pytest.mark.parametrize("layer", LAYERS)
def test_prose_with_the_word_basic_is_left_alone(layer: str) -> None:
    assert LAYERS[layer]("Basic knowledge of things") == "Basic knowledge of things"


@pytest.mark.parametrize("layer", LAYERS)
@pytest.mark.parametrize(
    "key",
    [
        "MYSQL_PWD=",
        "PGPASSWORD=",
        "account_key=",
        "AccountKey=",
        "SharedAccessKey=",
        "distortion_key=",
    ],
)
def test_a_known_value_with_a_tail_is_masked_whole_after_these_keys(layer: str, key: str) -> None:
    from fluid_build.observability import secret_redactor

    known = "hunter2"
    try:
        secret_redactor.register_secret(known, credential_key=True)
        out = LAYERS[layer](f"{key}{known}tail;next=1")
    finally:
        secret_redactor.forget_known_secrets()
    assert "tail" not in out and known not in out


SPACED_KNOWN = "Xk9 q;Lm2}vR"  # pragma: allowlist secret
SPACED_PARTS = ("Xk9", "q;Lm2", "Lm2}vR", "}vR")


@pytest.mark.parametrize("layer", ["local", "snowflake"])
@pytest.mark.parametrize(
    "key",
    [
        "PGPASSWORD",
        "pgpassword",
        "MYSQL_PWD",
        "AccountKey",
        "account_key",
        "SharedAccessKey",
        "distortion_key",
    ],
)
@pytest.mark.parametrize("tail", ["", "tail"])
def test_a_known_value_with_a_space_and_a_delimiter_is_masked_whole_after_a_key(
    layer: str, key: str, tail: str
) -> None:
    """The literal pass must see the whole registered value, so it runs before the patterns."""
    from fluid_build.observability import secret_redactor

    try:
        secret_redactor.register_secret(SPACED_KNOWN, credential_key=True)
        out = LAYERS[layer](f"running: {key}={SPACED_KNOWN}{tail} psql -h db -U app")
    finally:
        secret_redactor.forget_known_secrets()
    assert not any(part in out for part in SPACED_PARTS), out
    assert "psql -h db -U app" in out


@pytest.mark.parametrize("layer", LAYERS)
def test_a_basic_credential_of_four_characters_is_masked(layer: str) -> None:
    assert "YTpi" not in LAYERS[layer]("Authorization: Basic YTpi")


#: Key words the patterns anchor on: a registered value equal to one must not rewrite the key.
MYSQL_PWD_VALUE = "ab,cd]ef gh"  # pragma: allowlist secret
KEY_WORDS = {
    word: f"{word}=s3cr3tvalue0123456789"
    for word in [
        "pgpassword", "PGPASSWORD", "mysql_pwd", "accountkey", "account_key", "sharedaccesskey",
        "shared_access_key", "sharedaccesssignature", "shared_access_signature", "distortion_key",
        "distortionkey", "api-key", "api_key", "apikey", "secret-key", "secret.key", "client_secret",
        "oauthtoken", "oauth_token", "privatekey", "private_key", "sessiontoken", "session_token",
        "routing-key", "routing_key", "integration-key", "genie-key", "hmac-key", "signing-key",
        "passwd", "password", "secret", "token", "credentials", "passphrase", "authorization",
    ]
}  # fmt: skip
KEY_WORDS["basic"] = "Authorization: Basic s3cr3tvalue0123456789"
KEY_WORDS["bearer"] = "Bearer s3cr3tvalue0123456789"
KEY_WORDS["sig"] = "https://h/x?sv=1&sig=s3cr3tvalue0123456789"
KEY_WORDS["sv=1&sig"] = "https://h/x?sv=1&sig=s3cr3tvalue0123456789"
HOLDING_KNOWN_VALUES = ["console", "global", "log filter", "snowflake", "local"]


@pytest.mark.parametrize("layer", HOLDING_KNOWN_VALUES)
@pytest.mark.parametrize("word", sorted(KEY_WORDS))
def test_a_registered_value_equal_to_a_key_word_does_not_hide_the_key(
    layer: str, word: str
) -> None:
    from fluid_build.observability import secret_redactor

    if "s3cr3tvalue0123456789" in LAYERS[layer](KEY_WORDS[word]):
        pytest.skip(f"the {layer} layer has no pattern for this key word, registered or not")
    try:
        secret_redactor.register_secret(word, credential_key=True)
        out = LAYERS[layer](KEY_WORDS[word])
    finally:
        secret_redactor.forget_known_secrets()
    assert "s3cr3tvalue0123456789" not in out, out


@pytest.mark.parametrize("layer", HOLDING_KNOWN_VALUES)
def test_mysql_pwd_from_the_environment_is_masked_whole_and_pwd_is_not_registered(
    layer: str,
) -> None:
    from fluid_build.observability import secret_redactor

    env = {"MYSQL_PWD": MYSQL_PWD_VALUE, "PWD": "/home/work/dir", "OLDPWD": "/tmp/previous/dir"}
    try:
        secret_redactor.register_secrets_from_environ(env)
        out = LAYERS[layer]("export MYSQL_PWD=ab,cd]ef gh then")
        cwd = LAYERS[layer]("in /home/work/dir from /tmp/previous/dir")
    finally:
        secret_redactor.forget_known_secrets()
    assert not any(part in out for part in ("ab,cd", "cd]ef", "ef gh", " gh")), out
    assert cwd == "in /home/work/dir from /tmp/previous/dir"


SAS_SIGNATURE = "Xk9Lm2vRq8TzY3wN5pJ7hF1cB4dG6sK0aE2uI9oP%3D"  # pragma: allowlist secret


@pytest.mark.parametrize("layer", HOLDING_KNOWN_VALUES)
@pytest.mark.parametrize(
    "registered", ["ss=b&sig", "2020-08-04&ss=b&sig", "sv=1&sig", "abc12345&sig", "sig"]
)
def test_a_registered_value_that_ends_in_a_key_does_not_expose_the_value_after_it(
    layer: str, registered: str
) -> None:
    """A known value followed by ``=`` is a key, so the value after the ``=`` is masked too."""
    from fluid_build.observability import secret_redactor

    prefix = registered.rsplit("&sig", 1)[0] if registered != "sig" else "sv=2020"
    line = f"GET https://acct.blob.core.windows.net/c/f?{prefix}&sig={SAS_SIGNATURE}&se=2026-01-01 done"
    if registered == "abc12345&sig":
        line = line.replace("sv=2020-08-04&ss=b", "abc12345")
    try:
        secret_redactor.register_secret(registered, credential_key=True)
        out = LAYERS[layer](line)
    finally:
        secret_redactor.forget_known_secrets()
    assert SAS_SIGNATURE[:24] not in out, out
    assert "se=2026-01-01" in out and out.endswith("done"), out


@pytest.mark.parametrize("name", ["OLD_PWD", "PREV_PWD", "INIT_PWD", "FILE_PWD", "PWD", "OLDPWD"])
def test_a_variable_that_holds_a_directory_is_not_registered(name: str) -> None:
    from fluid_build.observability import secret_redactor

    path = "/Users/dev/projects/shop/contract.fluid.yaml"
    try:
        secret_redactor.register_secrets_from_environ({name: path})
        out = secret_redactor.redact_secret_text(f"reading {path}")
    finally:
        secret_redactor.forget_known_secrets()
    assert out == f"reading {path}"


@pytest.mark.parametrize("name", ["MYSQL_PWD", "APP_DB_PWD", "DB_PWD"])
def test_a_database_password_variable_is_registered(name: str) -> None:
    from fluid_build.observability import secret_redactor

    try:
        secret_redactor.register_secrets_from_environ({name: "ab,cd]ef gh"})
        out = secret_redactor.redact_secret_text("x ab,cd]ef gh y")
    finally:
        secret_redactor.forget_known_secrets()
    assert "cd]ef" not in out
