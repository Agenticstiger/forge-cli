# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One table over every redaction layer for the shapes the shared core masks.

The console, the global redactor, its log filter and the four provider loggers run one core
(``secret_redactor._redact_secret_text``); a provider logger adds only its own placeholder
and patterns. So every shape below is masked by all of them, a masked JSON member still
parses, and the texts that hold no secret come out as written.

Every secret is assembled at run time, so no source line holds a literal a secret scanner
would take for a credential.
"""

from __future__ import annotations

import base64
import json
import logging
import time
import timeit
from typing import Any, Callable, Dict

import pytest

from fluid_build import _console
from fluid_build.observability import secret_redactor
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
ZWSP = chr(0x200B)
WORD_JOINER = chr(0x2060)
# What each secret holds, so any part of it that prints shows: no layer may print "Qz7".
SECRET = "Qz7" + "kL9" + "mN2" + "pR4"  # pragma: allowlist secret
TAIL = "Qz7" + "tail"
BASIC = base64.b64encode(("librarian:" + SECRET).encode()).decode()
JWT = (
    base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    + "."
    + base64.urlsafe_b64encode(b'{"sub":"Qz7reader"}').decode().rstrip("=")
    + "."
    + "Qz7" * 8
)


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
TWINS = {
    "snowflake": snowflake_layer,
    "local": local_layer,
    "gcp": gcp_layer,
    "aws": aws_layer,
}

MASKED = {
    "a Foundry client secret": f"PLTR_CLIENT_SECRET={SECRET}",
    "a Foundry token": f"PLTR_TOKEN={SECRET}",
    "a client secret as a JSON member": json.dumps({"client_secret": SECRET}),
    "a JWT": f"token is {JWT} here",
    "a JWT in a bearer header": f"Authorization: Bearer {JWT}",
    "a JWT in a URL query": f"https://garden.example/api?access_token={JWT}&page=2",
    "a token as the only URL userinfo": f"https://{SECRET}{SECRET}@github.com/org/repo.git",
    "an ODBC password": f"Driver={{ODBC}};Server=h;Uid=app;Pwd={SECRET};",
    "an ODBC password in upper case": f"jdbc:databricks://h:443;AuthMech=3;UID=token;PWD={SECRET}",
    "an ODBC password in braces": f"Driver=x;Uid=u;Pwd={{{SECRET};b}}}}{TAIL}}};Server=s",
    "an ODBC password with a space": f"Driver=x;Uid=u;Pwd={SECRET} {TAIL};Server=s",
    "an ODBC password first": f"PWD={SECRET};UID=reader;Server=s",
    "an Oracle login with a port": f"scott/{SECRET}@db.library.example:1521/loans",
    "an Oracle login with two slashes": f"scott/{SECRET}@//db.library.example/loans",
    "an Oracle login with a service": f"scott/{SECRET}@db.library.example/loans",
    "a camelCase access key": json.dumps({"SecretAccessKey": SECRET}),
    "a camelCase session token": json.dumps({"SessionToken": SECRET}),
    "a run-together session token": f"sessiontoken={SECRET}",
    "a Secrets Manager string": f"SecretString={SECRET}",
    "a Secrets Manager document": json.dumps(
        {"SecretString": json.dumps({"username": "reader", "password": SECRET})}
    ),
    "a password flag": f"mysql --password {SECRET} --host h",
    "a client secret flag": f"--client-secret {SECRET}",
    "a quoted password flag": f'--password "{SECRET} {TAIL}"',
    "a short password name": f"pwd={SECRET}",
    "a Basic header": f"Authorization: Basic {BASIC}",
    "a Basic header in a hash": f"Authorization => Basic {BASIC}",
    "a Basic header in a dict": f"headers['Authorization'] = 'Basic {BASIC}'",
    "a Basic header field": f"authorization_header: Basic {BASIC}",
    "a Basic auth setting": f"auth=Basic {BASIC}",
    "a Basic header as a JSON member": json.dumps({"Authorization": f"Basic {BASIC}"}),
    "a login with no scheme and a path": f"app:{SECRET}@db.library.example/lib",
    "a login with no scheme and a port": f"app:{SECRET}@db.library.example:5432",
    "a percent-encoded scheme": f"postgresql%3A%2F%2Fapp:{SECRET}@db.library.example/lib",
    "a percent-encoded colon": f"postgresql%3a//app:{SECRET}@db.library.example/lib",
    "a URL encoded whole": f"postgresql%3A%2F%2Fapp%3A{SECRET}%40db.library.example",
    "a database password with a space": f"postgresql://app:{SECRET} {TAIL}@h/lib",
    "a database password with a question mark": f"postgresql://app:{SECRET}?{TAIL}@h/lib",
    "a database password with a hash": f"mysql+pymysql://app:{SECRET}#{TAIL}@h/lib",
    "a quoted password with a space": f'password="{SECRET} {TAIL}"',
    "a long quoted value": f'azure_sas_token="sv=2024&sig={SECRET}&{"se=x&" * 80}{TAIL}"',
    "a key passphrase": f"SNOWFLAKE_PRIVATE_KEY_PASSPHRASE={SECRET}",
    # a key split by a character that renders as nothing reads as the plain key
    "a zero-width space inside a key": f"pass{ZWSP}word={SECRET}",
    "a word joiner inside a key": f"api{WORD_JOINER}_key={SECRET}",
    "a zero-width space inside a value": f"password={SECRET}{ZWSP}{TAIL}",
    "a camelCase key with a prefix": json.dumps({"accessToken": SECRET, "dbPassword": SECRET}),
    "a camelCase assignment with a prefix": f"dbPassword={SECRET} awsSecretAccessKey={SECRET}",
    "a credential member holding an object": json.dumps({"credentials": {"value": SECRET}}),
    # a value is no word of the name that follows it
    "a bearer token before such a name": f'{{"msg": "Bearer {SECRET} api key: zx81abcd9"}}',
    "a basic sign-in before such a name": f'{{"msg": "Basic {BASIC} secret key: zx81abcd9"}}',
    # names as people write them in a sentence, and servers in an error
    **{
        f"{name}, {how}": form.format(name=name, value=SECRET)
        for name in (
            *("bearer token", "Bearer auth", "basic auth", "Basic authentication"),
            *("API key", "api keys", "API token", "Access key", "Secret key", "Private key"),
            *("AWS secret access key", "Signing key", "Shared access key", "HMAC key"),
            "AWS S3 secret key",
            *("Integration key", "Genie key", "Distortion key"),
        )
        for how, form in {
            "with a colon": "Sent with {name}: {value} today",
            "with a sign": "{name}={value}",
            "in quotes": '{name}: "{value}"',
            "in backticks": "{name}: `{value}`",
            "as a member": '{{"{name}": "{value}"}}',
            "in a list": "{name}: ['{value}']",
            "in a list of two": "{name}: ['a1b2c3d4', '{value}']",
            "as a list member": '{{"{name}": ["{value}"], "id": 1}}',
            "with another quote inside": '{name}: "O\'Brien-{value}"',
            "with an early escaped quote": '{name}: "Zq9\\"{value}"',
            "in an object": '{{"{name}": {{"prod": "{value}"}}}}',
            "in an object in an object": '{{"{name}": {{"prod": {{"value": "{value}"}}}}}}',
            "after an arrow": "'{name}' => '{value}'",
            "in quotes with a word first": '{name}: "Zq abc {value}"',
            "longer than one read": "{name}: Zq9" + "a" * 300 + "{value}",
            "as bytes": "{name}: b'{value}'",
            "with a space in quotes": '{name}: "Zq9 abcd {value} 1234"',
            "with an escaped quote": '{name}: "Zq9abcde\\"{value}"',
            "after another one": "API key: Zx81kL9mN2,{name}: {value}",
            "after a line break in a text": 'text: "a\\n{name}: {value}"',
        }.items()
    },
    "a bearer token with no sign": f"Invalid bearer token {SECRET}{SECRET} was sent",
    "an encrypted key": (
        "-----BEGIN ENCRYPTED PRIVATE KEY-----\n" + SECRET + "\n-----END ENCRYPTED PRIVATE KEY-----"
    ),
}

UNTOUCHED = [
    "PWD=/home/librarian/loans",
    "OLDPWD=/home/librarian",
    "email:reader@library.example",
    "actions/checkout@v4",
    "library/python@sha256:0123456789abcdef",
    "--token $GITHUB_TOKEN",
    "--token --host h",
    "--password <password>",
    "--password-stdin",
    "basic authentication is enabled",
    "Basic setup done",
    "fluid verify-signature bundle.tgz --key cosign.pub",
    "a=1;b=2",
    "Driver={ODBC Driver 18};Server=h;Database=loans",
    "Uid=reader;Pwd=;Database=loans;Encrypt=yes",
    "psql --no-password loans -c 'select 1'",
    "mysql --skip-password loans",
    "tool --max-token 100 --pass 3",
    "maxTokens=100 tokenCount=3",
    "basic auth: disabled",
    "Secret key: <your-secret-key>",
    "The primary key: bed_id_2024, the partition key: planted_on_2024",
    "Account key: garden-beds-2024",
    "The basic idea: use tokens2024 sparingly",
    'basic auth: "disabled"',
    "basic auth: from 1Password",
    "basic auth: HTTP/1.1",
    "Basic auth HTTP/1.1 header",
    '{"basic auth": false}',
    "Signing key: HMAC-SHA256",
    "Signing key: ed25519",
    "Private key: /etc/keys/rsa_key.p8",
    "Private key: <garden key 2024>",
    "Signing key: 2026-12-01",
]
#: The console masks any word after ``API key:``, so these hold for the other layers.
UNTOUCHED_BUT_ON_THE_CONSOLE = [
    "API key: required",
    "Set the API key: ask the garden team",
    "API key: see 1Password",
    "API key: 3 of 4 rotated",
    "API key: ${GARDEN_API_KEY}",
    '{"API key":null,"id":1}',
    "API keys: [1, 2, 3, 4]",
    "Access key: InvalidAccessKeyIdByGardenException",
]


@pytest.mark.parametrize(
    "value",
    [
        "abc123def456",  # pragma: allowlist secret
        "glpat-" + "aB3dE5fG7h" * 2,
        "AKIA" + "Z7Y6X5W4V3U2T1S0",
    ],
)
def test_a_value_is_no_word_of_the_name_after_it(value: str) -> None:
    sign_in = "" if value.startswith(("glpat", "AKIA")) else "Bearer "
    for text in (
        json.dumps({"msg": f"{sign_in}{value} api key: zx81abcd9"}),
        f'"{sign_in}{value} secret key: zx81abcd9"',
    ):
        assert value not in redact_secret_text(text), text


def test_a_bearer_token_keeps_its_name() -> None:
    assert redact_secret_text(f"bearer token: {SECRET}") == f"bearer token: {MASK}"
    assert redact_secret_text(f"Bearer {SECRET}") == f"Bearer {MASK}"
    assert redact_secret_text(f"bearer token: {MASK}") == f"bearer token: {MASK}"


def _logged(template: str, args: Any) -> str:
    record = logging.LogRecord("fluid", 20, __file__, 1, template, args, None)
    SecretRedactingFilter().filter(record)
    return record.getMessage()


@pytest.mark.parametrize("name", ["bearer token", "Bearer auth", "basic auth", "API key"])
def test_the_log_filter_masks_an_argument_after_such_a_name(name: str) -> None:
    assert _logged(f"{name}: %s, %d", (SECRET, 3)) == f"{name}: {MASK}, 3"
    assert _logged(f'{name}="%s"', (SECRET,)) == f'{name}="{MASK}"'
    assert _logged(f"{name}: %(it)s", ({"it": SECRET},)) == f"{name}: {MASK}"
    assert "Qz7" not in _logged(f"{name}: [%s]", (SECRET,))
    assert "Qz7" not in _logged(f"{name}: %s:%s", ("gardener1", SECRET))


def test_a_masked_list_after_such_a_name_keeps_the_text_around_it() -> None:
    assert redact_secret_text(f"API keys: ['{SECRET}'] for 2") == f"API keys: {MASK} for 2"
    masked = redact_secret_text(json.dumps({"API keys": [SECRET, SECRET], "id": 1}))
    assert json.loads(masked) == {"API keys": MASK, "id": 1}


def test_a_text_that_holds_the_inner_name_is_not_changed_by_it() -> None:
    text = "fluid_said_0_api_key and fluid_said_7_api_key"
    assert redact_secret_text(text) == text
    assert redact_secret_text(f"{text}; API key: {SECRET}") == f"{text}; API key: {MASK}"


def test_the_log_filter_keeps_an_argument_that_is_no_value() -> None:
    assert _logged("API key: %s", ("required",)) == "API key: required"
    assert _logged("basic auth: %s", ("disabled",)) == "basic auth: disabled"
    assert _logged("primary key: %s", ("bed_id_2024",)) == "primary key: bed_id_2024"
    assert _logged("API key: %d of %d", (3, 4)) == "API key: 3 of 4"


@pytest.mark.parametrize("layer", sorted(set(LAYERS) - {"console"}))
@pytest.mark.parametrize("text", UNTOUCHED_BUT_ON_THE_CONSOLE)
def test_a_spaced_name_with_no_value_after_it_stays(layer: str, text: str) -> None:
    assert LAYERS[layer](text) == text


def _read(text: str) -> str:
    """``text`` with a twin's placeholder read as the global one."""
    return text.replace("[REDACTED]", MASK)


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("name", sorted(MASKED))
def test_every_layer_masks_the_shape(layer: str, name: str) -> None:
    out = _read(LAYERS[layer](MASKED[name]))
    assert "Qz7" not in out and BASIC not in out, (layer, out)
    assert MASK in out or "<redacted>" in out, (layer, out)


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("text", UNTOUCHED)
def test_every_layer_leaves_a_text_with_no_secret_as_written(layer: str, text: str) -> None:
    assert LAYERS[layer](text) == text


#: A database URL that names its port and then an address: the shared core keeps it. The local
#: logger also reads a password that starts with digits (``:1234/x@host``), so it masks this too.
PORTS_THEN_ADDRESSES = [
    "postgresql://db.library.example:5432/loans as reader@library.example",
    "postgresql://[::1]:5432/loans then mail reader@library.example",
    "Connecting to postgresql://db:default port, contact desk@library.example",
]


@pytest.mark.parametrize("layer", sorted(set(LAYERS) - {"local"}))
@pytest.mark.parametrize("text", PORTS_THEN_ADDRESSES)
def test_a_database_url_and_a_later_address_are_no_password(layer: str, text: str) -> None:
    assert LAYERS[layer](text) == text


#: JSON lines with a credential member: masked, each must still parse.
JSON_LINES = [
    {"distortion_key": SECRET},
    {"password": SECRET},
    {"signing_key": SECRET, "x": 1},
    {"PGPASSWORD": SECRET},
    {"client_secret": SECRET, "client_id": "reader"},
    {"SecretAccessKey": SECRET},
    {"Authorization": f"Basic {BASIC}"},
    {"outer": {"password": SECRET, "port": 5432}},
    {"azure_sas_token": "sv=2024&sig=" + SECRET + "&se=x" * 100},
    {"secret": {"a": SECRET}, "keep": 1},
    {"credentials": [SECRET, {"x": SECRET}], "keep": [1, 2]},
]


@pytest.mark.parametrize("layer", sorted(set(LAYERS) - {"console"}))
@pytest.mark.parametrize("document", JSON_LINES, ids=lambda d: next(iter(d)))
def test_a_masked_json_member_stays_valid_json(layer: str, document: dict) -> None:
    for text in (json.dumps(document), json.dumps(document, indent=2)):
        out = LAYERS[layer](text)
        parsed = json.loads(out)
        assert "Qz7" not in out and BASIC not in out, (layer, out)
        assert set(parsed) == set(document), (layer, out)


@pytest.mark.parametrize("layer", sorted(set(LAYERS) - {"console"}))
def test_a_bare_value_after_a_quoted_key_is_written_as_a_string(layer: str) -> None:
    out = LAYERS[layer]('{"password": 123456789, "port": 5432}')
    assert json.loads(out)["port"] == 5432, (layer, out)
    assert "123456789" not in out, (layer, out)


DICT_LAYERS: Dict[str, Callable[[dict], dict]] = {
    "global": redact_value,
    "snowflake": snowflake_layer.redact_dict,
    "local": local_layer.redact_dict,
    "gcp": gcp_layer.redact_dict,
    "aws": aws_layer.redact_dict,
}


@pytest.mark.parametrize("layer", sorted(DICT_LAYERS))
@pytest.mark.parametrize(
    "key",
    [
        "connectionString",
        "privateKey",
        "SecretString",
        "SecretAccessKey",
        "passwd",
        "pwd",
        "authorization",
        "connection_string",
        "MYSQL_PWD",
        "api" + chr(0x2060) + "_key",
        "pass" + chr(0x200B) + "word",
    ],
)
def test_every_dict_layer_masks_the_key(layer: str, key: str) -> None:
    out = DICT_LAYERS[layer]({key: SECRET, "keep": "reader"})
    assert "Qz7" not in json.dumps(out), (layer, key, out)
    assert out["keep"] == "reader", (layer, key)


@pytest.mark.parametrize("layer", sorted(DICT_LAYERS))
def test_a_dsn_keeps_its_host_and_loses_its_password(layer: str) -> None:
    # A DSN is a URL or a connection string: the value rules mask its password and keep the
    # host, which an operator needs to read.
    for dsn in (
        f"postgresql://librarian:{SECRET}@db.library.example:5432/loans",
        f"Driver=x;Server=db.library.example;Uid=librarian;Pwd={SECRET};",
    ):
        out = json.dumps(DICT_LAYERS[layer]({"dsn": dsn}))
        assert "Qz7" not in out and "db.library.example" in out, (layer, out)


@pytest.mark.parametrize("twin", sorted(TWINS))
def test_every_twin_runs_the_one_core_every_layer_runs(twin: str) -> None:
    # Drift-proofing: a provider logger that carried its own copy of the shared rules could
    # fall behind them. Each one calls the core itself, with its placeholder.
    module = TWINS[twin]
    assert module._redact_secret_text is secret_redactor._redact_secret_text


@pytest.mark.parametrize("twin", sorted(TWINS))
def test_a_shape_added_to_the_core_reaches_every_twin(twin, monkeypatch) -> None:
    seen = []
    original = secret_redactor._redact_secret_text

    def spy(text, **kwargs):
        seen.append(kwargs.get("placeholder"))
        return original(text, **kwargs)

    monkeypatch.setattr(TWINS[twin], "_redact_secret_text", spy)
    TWINS[twin].redact_string("password=" + SECRET)
    assert seen and seen[0] in {"[REDACTED]", MASK}, twin


def test_the_foundry_credentials_are_registered_from_the_environment_and_their_ids_are_not():
    secret_redactor.forget_known_secrets()
    try:
        environment = {
            "PLTR_CLIENT_SECRET": SECRET + "cs",
            "PLTR_TOKEN": SECRET + "tk",
            "PLTR_CLIENT_ID": "reader-client-id-1",
            "PLTR_HOSTNAME": "garden.example.com",
        }
        secret_redactor.register_secrets_from_environ(environment)
        line = " ".join(environment.values())
        out = redact_secret_text(line)
        assert SECRET not in out
        assert "reader-client-id-1" in out and "garden.example.com" in out
        for layer in ("snowflake", "local", "gcp", "aws"):
            assert SECRET not in LAYERS[layer](line), layer
    finally:
        secret_redactor.forget_known_secrets()


#: Each text at the length its number gives: 16 is the long one, 1 a sixteenth of it.
HOSTILE: Dict[str, Callable[[int], str]] = {
    "many connection string attributes": lambda n: ";Pwd=" * (1_250 * n),
    "many password flags": lambda n: "--password " * (1_250 * n),
    "many logins with no scheme": lambda n: "a:b@" * (1_250 * n),
    "many Oracle logins": lambda n: "a/b@" * (1_250 * n),
    "an unclosed quoted value": lambda n: 'password="' + "a" * (5_000 * n),
    "a long Basic value": lambda n: "Basic " + "A" * (5_000 * n),
    "a long database password": lambda n: "postgresql://u:"  # pragma: allowlist secret
    + "a " * (1_250 * n),
    "many encoded schemes": lambda n: "a%3A%2F%2F" * (625 * n) + "@",
    "many braces": lambda n: "Pwd={" + "a" * (5_000 * n),
    "many quoted words": lambda n: '"a b c d ' * (700 * n) + " key",
    "a spaced key name and a very long run": lambda n: ("API key: 1" + "a" * 250) * (20 * n),
    "a spaced key name and many stars": lambda n: "API key: " + "*" * (5_000 * n) + "x",
    "a spaced key name and a long path": lambda n: "API key: projects/a/secrets/"
    + "_" * (5_000 * n)
    + "%",
    "many spaced key names with a value": lambda n: "API key: a1b2c3d4e5 " * (500 * n),
    "many open lists": lambda n: "API key: [1 " * (500 * n),
    "a value that mixes its letters": lambda n: "API key: " + "aB" * (2_500 * n),
    "many bearer names": lambda n: "bearer token " * (1_250 * n),
    "a bearer name and a long run of spaces": lambda n: "bearer token" + " " * (5_000 * n) + ":",
    "many spaced key names": lambda n: "secret access key " * (900 * n),
    "a spaced key name and a long run of spaces": lambda n: "API key" + " " * (5_000 * n) + ":",
    "a spaced key name and a long value": lambda n: "API key: " + "a" * (5_000 * n) + "1",
    "a key and a long run of spaces": lambda n: "password=" + " " * (5_000 * n) + "x",
    "a short key and a long run of spaces": lambda n: "pwd=" + " " * (5_000 * n) + "x",
    "many open members": lambda n: '{"secret": [' * (625 * n),
    "many unclosed braced values": lambda n: "Pwd={" * (2_500 * n),
    "many unclosed braced values after a semicolon": lambda n: ";Pwd={" * (2_500 * n),
    "unclosed braced values and a terminal sequence": lambda n: "Pwd={" * (2_500 * n) + "\x1b]0;x",
    "many short keys and spaces": lambda n: "x pwd=  " * (1_600 * n),
    "many short keys with one space": lambda n: "pwd= " * (2_500 * n),
    "many encoded schemes and an encoded at sign": lambda n: "%3A%2F%2F" * (1_375 * n) + "%40",
    "many camelCase keys": lambda n: "SecretAccessKey = " * (700 * n),
}


def _fastest(read: Callable[[str], str], text: str, repeat: int = 3) -> float:
    """The least processor time of ``repeat`` readings of ``text``. Time spent waiting for a
    processor on a busy machine is not counted, and ``timeit`` turns the cycle collector off for
    each reading: a full collection costs what the whole test process holds, not what the reading
    did."""
    return min(timeit.repeat(lambda: read(text), timer=time.process_time, repeat=repeat, number=1))


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_every_layer_reads_a_long_hostile_line_in_linear_time(layer: str, name: str) -> None:
    # The ratio and its bound are those of the test of ``UNCLOSED`` below, which says why.
    small = _fastest(LAYERS[layer], HOSTILE[name](1))
    large = _fastest(LAYERS[layer], HOSTILE[name](16), repeat=1)
    assert large < 0.2 or large < 64 * small, (layer, name, round(small, 4), round(large, 3))


#: The start of a shape that a pattern reads on to its closing mark, repeated with no closing
#: mark anywhere in the text. A pattern that reads from each one to the end of the text before it
#: gives up takes time that grows with the square of the text's length.
UNCLOSED = {
    "private key blocks": "-----BEGIN PRIVATE KEY-----",  # pragma: allowlist secret
    "RSA key blocks, one a line": "-----BEGIN RSA PRIVATE KEY-----\n",  # pragma: allowlist secret
    "private key blocks with a body": "-----BEGIN ENCRYPTED PRIVATE KEY-----MIIE ",
    "quoted values": 'password="',
    "quoted flag values": '--password "',
    "braced values": "Pwd={",
    "open members": '{"secret": [',
    "URL logins": "https://a:b",
    "terminal titles": "\x1b]0;",
}


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("name", sorted(UNCLOSED))
def test_every_layer_reads_repeated_unclosed_shapes_in_linear_time(layer: str, name: str) -> None:
    # Sixteen times the text takes about sixteen times as long when each opening is read once,
    # and 256 times as long when each is read to the end of the text. The bound, 64, is four
    # times the one and a quarter of the other: room for a busy runner on one side, and a
    # quadratic reading still fails on the other. The check is that ratio, not a time limit, so
    # a slow machine does not fail it; a reading that is fast outright passes whatever the ratio,
    # since a ratio of very short times is mostly noise.
    unit = UNCLOSED[name]
    count = 5_000 // len(unit)
    small = _fastest(LAYERS[layer], unit * count)
    large = _fastest(LAYERS[layer], unit * (16 * count))
    assert large < 0.2 or large < 64 * small, (layer, name, round(small, 4), round(large, 3))


def test_every_unicode_format_character_is_read_as_nothing() -> None:
    import unicodedata

    pattern = secret_redactor._INVISIBLE_RE
    missed = [
        hex(code)
        for code in range(0x110000)
        if unicodedata.category(chr(code)) == "Cf" and not pattern.fullmatch(chr(code))
    ]
    assert not missed


def test_an_error_text_is_cleaned_before_it_is_redacted() -> None:
    from fluid_build.build_runners._acquisition_common import _sanitize_error_text

    # what prints is what the patterns read: a control character inside the key or the value
    # is gone before either is looked at
    for text in (
        f"pass\x0cword={SECRET}",
        f"password={SECRET}\x0c{TAIL}",
        f"pass\x0bword={SECRET}",
    ):
        out = _sanitize_error_text(text)
        assert "Qz7" not in out and "password=" in out, out
