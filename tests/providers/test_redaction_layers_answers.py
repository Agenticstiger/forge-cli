# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every redaction layer masks a credential in the text that a client library sends or receives, and
one that is longer than the rule for a short value reads."""

from __future__ import annotations

import json
from typing import Callable, Dict

import pytest

from fluid_build.observability.secret_redactor import redact_secret_text
from tests._growth_support import assert_linear_growth
from tests.providers.test_redaction_layers_shared_core import LAYERS, SECRET

pytestmark = [pytest.mark.unit]

#: Signs that a rule could take for the end of a value. The parts must not show either.
HARD = [
    f"{SECRET}{sign}Tail8x"
    for sign in (
        '"',
        '",',
        '" ',
        '"}',
        '"]',
        '":',
        ";",
        ",",
        "}",
        "]",
        " ",
        "'",
        "\\",
        '\\"',
        "&",
        "/",
    )
]


def _login(secret: str) -> Dict[str, str]:
    return {"username": "gardener", "password": secret, "host": "db.garden.example"}


def _once(document: object) -> str:
    return json.dumps({"ARN": "arn:x", "Message": json.dumps(document), "VersionStages": ["now"]})


ELEMENTS = {
    "a secret key": "<SecretAccessKey>@</SecretAccessKey>",
    "a session token": "<SessionToken>@</SessionToken>",
    "a password": "<Password>@</Password>",
    "with a prefix": "<sts:SessionToken>@</sts:SessionToken>",
    "a longer name": "<MasterUserPassword>@</MasterUserPassword>",
    "a service's own": "<ServiceCredentialSecret>@</ServiceCredentialSecret>",
    "on lines of its own": "<Password>\n    @\n  </Password>",
    "cut off": "<Answer><SecretAccessKey>@",
    "no end tag": "<Answer><SecretAccessKey>@\n<Account>1</Account>",
}
NESTED: Dict[str, Callable[[str], str]] = {
    "json in json": lambda secret: _once(_login(secret)),
    "its repr": lambda secret: repr(_once(_login(secret)).encode()),
    "the last member": lambda secret: repr(_once({"username": "u", "password": secret}).encode()),
    "json in json in json": lambda secret: json.dumps({"Outer": _once(_login(secret))}),
    "the repr of that": lambda secret: repr(json.dumps({"Outer": _once(_login(secret))}).encode()),
    "under a credential's name": lambda secret: repr(
        json.dumps({"SecretString": json.dumps(_login(secret)), "Name": "beds"}).encode()
    ),
    "with an indent": lambda secret: json.dumps({"Message": json.dumps(_login(secret), indent=2)}),
}


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("shape", ELEMENTS.values(), ids=ELEMENTS)
def test_an_element(layer: str, shape: str) -> None:
    for text in (shape, repr(shape.encode()), f"Response body:\n{shape}\n<Account>1</Account>"):
        shown = LAYERS[layer](text.replace("@", SECRET))
        assert SECRET not in shown and "REDACTED" in shown.upper(), shown


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("shape", sorted(NESTED))
@pytest.mark.parametrize("secret", [SECRET, *HARD])
def test_a_member_inside_a_json_string(layer: str, shape: str, secret: str) -> None:
    shown = LAYERS[layer](NESTED[shape](secret))
    assert SECRET not in shown and "Tail8x" not in shown, shown


LONG = "Hs5vX2nB8cF1jD4g/+T6" * 60 + "=="  # pragma: allowlist secret
LONG_SHAPES = {
    "a header": "host:garden.example\nx-amz-security-token:@\nx-amz-date:20270101T000000Z\n",
    "a header's repr": "{'X-Amz-Security-Token': b'@', 'Host': 'garden.example'}",
    "an environment": "AWS_SESSION_TOKEN=@ AWS_REGION=eu-central-1",
    "a statement": "{'SAMLAssertion': '@', 'Version': '2011-06-15'}",
    "a form that is sent": "Action=AssumeRoleWithSAML&SAMLAssertion=@&Version=2011-06-15",
}


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("shape", sorted(LONG_SHAPES))
@pytest.mark.parametrize("value", [LONG, LONG * 9], ids=["1,200 signs", "10,800 signs"])
def test_a_long_token(layer: str, shape: str, value: str) -> None:
    shown = LAYERS[layer](LONG_SHAPES[shape].replace("@", value))
    assert "nB8cF1jD4g" not in shown and "REDACTED" in shown.upper()


SIGNS = "Hs5v!X2n@B8c#F1j$D4g%/+T6^&*(_)-=|:<>?.~`"  # pragma: allowlist secret


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize(
    "shape",
    ["password=@ port=5432", "access_token: @", "client_secret=@", "PWD=@", "password='@'"]
    + ['{"password": "@", "bed": "roses"}', "a line\nMYSQL_PWD=@\nanother"],
)
@pytest.mark.parametrize("times", [4, 6, 7, 40], ids=lambda times: f"{41 * times} signs")
def test_a_value_of_any_length(layer: str, shape: str, times: int) -> None:
    """The rule for a short value ends at 256 characters."""
    shown = LAYERS[layer](shape.replace("@", "x" + SIGNS * times))
    assert "F1j" not in shown and "D4g" not in shown and "REDACTED" in shown.upper(), shown


def test_a_long_working_directory_stays() -> None:
    text = "PWD=/home/gardener/" + "beds/" * 80
    assert redact_secret_text(text) == text


def test_a_long_value_in_quotes_is_masked_past_an_escaped_one() -> None:
    text = json.dumps({"password": SECRET * 20 + '"Tail8x', "bed": "roses"})
    assert json.loads(redact_secret_text(text)) == {"password": "***REDACTED***", "bed": "roses"}


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("name", ["password", "token", "pwd", "MYSQL_PWD", "secretAccessKey"])
@pytest.mark.parametrize("sign", ["=", ": ", "='"])
@pytest.mark.parametrize("before", ["\n", "\r\n", "\t"])
@pytest.mark.parametrize("written", [repr, json.dumps], ids=["repr", "json"])
def test_a_name_after_an_escaped_line_break(
    layer: str, name: str, sign: str, before: str, written: Callable[[str], str]
) -> None:
    """The output of a program, as ``repr`` or JSON writes it."""
    shown = LAYERS[layer](written(f"host=db.example{before}{name}{sign}{SECRET}"))
    assert SECRET not in shown and "db.example" in shown, shown


FILL = "aB3dE5gH7j" * 24
WHOLE = {
    "a list": '{"token": ["@", "Hunter2x9"], "bed": "roses"}',
    "an object": '{"credentials":{"blob":"@","pin":"Hunter2x9"},"bed":"roses"}',
    "braces": "Driver=x;Password={@;Hunter2x9};Server=y",
    "a value in quotes behind it": 'token=@&password="correct Hunter2x9"',  # pragma: allowlist secret
    "a document in quotes": repr(
        {
            "SecretId": "beds",  # pragma: allowlist secret
            "SecretString": '{"user": "ann", "pin": "Hunter2x9", "password": "aB3dE5gH7j\\"Kd"}',  # pragma: allowlist secret
        }
    ),
    "one under pwd": repr({"pwd": '{"pin": "Hunter2x9", "token": "aB3dE5gH7j\\"Kd"}', "bed": 3}),
    "pwd in one": repr({"token": '{"pin": "Hunter2x9", "pwd": "aB3dE5gH7j\\"Kd"}', "bed": 3}),
    "one in a variable": 'credentials=\'{"pin": "Hunter2x9", "password": "aB3dE5gH7j\\\\"Kd"}\'',  # pragma: allowlist secret
}
KEY_OVER_KEY = [
    "ExpiredRefreshToken: refresh_token: @",
    "MasterUserPassword:\n  password: @\n",
    "credentials:\n  password: @\n",
    "credentials:\\n  password: @\\n",
    "token: secret = @",
    "MasterUserPassword:\n  pwd: @\n",
    "AccessToken: pwd: @; bed=3",
    "RandomPassword: x-amz-security-token: @, bed",
    "credentials: {password: @}",
    "credentials: token: password: @",
    # a password that ends like a name
    "password=@Password: access denied",
    "password: @_secret: refused",
    "token=@-token: expired",
    "password=postgres_password: @",
]


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("text", KEY_OVER_KEY)
def test_a_key_over_another_one(layer: str, text: str) -> None:
    shown = LAYERS[layer](text.replace("@", SECRET))
    assert SECRET not in shown and "REDACTED" in shown.upper(), shown


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("shape", sorted(WHOLE))
def test_a_long_value_does_not_cut_what_another_rule_masks_whole(layer: str, shape: str) -> None:
    shown = LAYERS[layer](WHOLE[shape].replace("@", FILL))
    assert "aB3dE5gH7j" not in shown and "Hunter2x9" not in shown, shown
    if shape in ("a list", "an object"):
        assert json.loads(shown)["bed"] == "roses"


COOKIES = {
    "a line": "HTTP/1.1 200 OK\r\nSet-Cookie: session=@; Path=/; HttpOnly\r\nServer: x",
    "a request": "Cookie: theme=dark; session=@",
    "quotes inside": 'Cookie: a="b c"; session=@',
    "a quoted value": "{'Cookie': 'theme=dark; token=\"x @\"', 'Server': 'x'}",
    "an escaped quote": '{"Set-Cookie": "sid=\\"x @\\"; Path=/", "Server": "x"}',
    "a pair": "return_value=(b'HTTP/1.1', 200, b'OK', [(b'Set-Cookie', b'session=@; Path=/')])",
    "a mapping": "{'Set-Cookie': 'session=@; Path=/', 'Server': 'x'}",
    "a repr": "b'GET / HTTP/1.1\\r\\nCookie: session=@\\r\\nHost: x\\r\\n'",
}


def test_a_stranger_cannot_make_the_rest_of_a_line_vanish() -> None:
    text = "the store refused: REDACTEDRESTOFLINE0 for contract garden.beds"
    assert redact_secret_text(text) == text


@pytest.mark.parametrize("name", ["PASS", "DB_PASS", "GITHUB_PAT"])
def test_a_variable_after_a_written_line_break(name: str) -> None:
    assert SECRET not in redact_secret_text(repr(f"USER=ann\n{name}={SECRET}\nBED=3"))


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("shape", sorted(COOKIES))
def test_a_cookie(layer: str, shape: str) -> None:
    shown = LAYERS[layer](COOKIES[shape].replace("@", SECRET))
    assert SECRET not in shown and "REDACTED" in shown.upper(), shown


def test_a_cookie_among_the_arguments_of_a_record() -> None:
    from fluid_build.observability.secret_redactor import redact_value

    assert redact_value({"Set-Cookie": f"session={SECRET}", "Server": "x"}) == {
        "Set-Cookie": "***REDACTED***",
        "Server": "x",
    }


def test_a_password_in_bytes_is_masked_to_its_end() -> None:
    shown = redact_secret_text("{'password': b'Lq02;vT Kd83', 'bed': b'roses'}")
    assert shown == "{'password': '***REDACTED***', 'bed': b'roses'}"


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize("name", ["SecretString", "password"])
@pytest.mark.parametrize("secret", HARD)
def test_a_text_that_is_no_document(layer: str, name: str, secret: str) -> None:
    body = json.dumps({"ARN": "arn:x", name: secret, "VersionStages": ["now"]})
    for text in (body, repr(body.encode()), repr(json.dumps({name: secret}).encode())):
        shown = LAYERS[layer](text)
        assert SECRET not in shown and "Tail8x" not in shown, shown


@pytest.mark.parametrize("layer", sorted(LAYERS))
@pytest.mark.parametrize(
    "name",
    ["AccessToken", "RefreshToken", "RandomPassword", "adminUserPassword", "RotationToken"]
    + ["UserManagedClientApplicationClientSecret", "MasterUserPassword", "authorizationToken"],
)
def test_a_name_of_several_words(layer: str, name: str) -> None:
    text = repr(json.dumps({"Input": {name: SECRET}, "NextToken": "page-2"}).encode())
    shown = LAYERS[layer](text)
    assert SECRET not in shown and "page-2" in shown, shown


def test_what_stands_before_the_value_stays() -> None:
    """The rest of the line goes with it: masked, more than needed."""
    shown = redact_secret_text(_once(_login(SECRET)) + "\nthe next line")
    assert shown.startswith('{"ARN": "arn:x", "Message": "{\\"username\\": \\"gardener\\", ')
    assert shown.endswith('\\"password\\": ***REDACTED***\nthe next line')


def test_what_stands_around_an_element_stays() -> None:
    text = f"<A><User>ann</User><Password>{SECRET}</Password><Expiration>2027</Expiration></A>"
    assert redact_secret_text(text) == text.replace(SECRET, "***REDACTED***")


@pytest.mark.parametrize("value", [44718899, True, None, ["x"], {"a": 1}])
def test_a_nested_value_of_any_kind(value: object) -> None:
    shown = redact_secret_text(_once({"beds": 3, "password": value}))
    assert shown.endswith('\\"beds\\": 3, \\"password\\": ***REDACTED***')


#: As people and forge write a placeholder, a policy, a page.
OTHER_TEXT = [
    "<NextToken>page-2</NextToken><Credentials><Expiration>2027</Expiration></Credentials>",
    "write your own for <password> and <token>, then run <b>fluid plan</b>",
    "<PasswordLastUsed>2027-01-01</PasswordLastUsed>",
    '<input name="bed" value="roses">',
    "a cookie: the visitor's choice, kept for a day",
    repr("done\npass: true\nfail: 0"),
    "cookie_consent=yes and cookies: 3",
    _once({"username": "gardener", "host": "db.garden.example", "pwd": "/home/gardener"}),
    json.dumps({"policy": json.dumps({"Effect": "Allow", "Action": "sts:AssumeRole"})}),
    json.dumps({"doc": 'say "yes" to \\ and "no"'}),
    r'{"path": "C:\\beds\\", "bed": "roses"}',
]


@pytest.mark.parametrize("text", OTHER_TEXT)
def test_other_text_stays(text: str) -> None:
    assert redact_secret_text(text) == text


def test_a_value_that_ends_in_a_backslash_takes_the_line_with_it() -> None:
    """It reads like a quote in the repr of a body: masked, more than needed."""
    text = json.dumps({"bed": "roses", "password": SECRET + "\\", "host": "x"})
    assert redact_secret_text(text) == '{"bed": "roses", "password": "***REDACTED***"'


HOSTILE: Dict[str, Callable[[int], str]] = {
    "many elements": lambda n: "<Password>" * (400 * n),
    "many elements with a value": lambda n: "<Password>x" * (400 * n),
    "a long tag": lambda n: "<" + "a" * (1_000 * n),
    "many signs": lambda n: "<" * (4_000 * n),
    "spaces after an element": lambda n: ("<Password>" + " " * 60) * (60 * n),
    "many spaces after a quote": lambda n: 'password":"' + ('\\\\"' + " " * 300) * (30 * n),
    "a long word": lambda n: "aB" * (2_000 * n),
    "many nested names": lambda n: r"password\":\"" * (300 * n),
    "many backslashes": lambda n: 'password":"' + "\\" * (2_000 * n) + 'x\\"',
    "many inner quotes": lambda n: 'password":"' + '\\"' * (1_000 * n),
    "many doubled ones": lambda n: 'password":"' + '\\\\"x' * (1_000 * n),
    "many long names": lambda n: "password=" * (400 * n),
    "many short values": lambda n: ("token=" + "a" * 150 + " ") * (20 * n),
    "many cookies": lambda n: "cookie: a=" * (300 * n),
    "a long cookie name": lambda n: "cookie: " + "a" * (1_000 * n),
    "many members": lambda n: r"\"password\":\"x\"," * (300 * n),
}


@pytest.mark.parametrize("shape", sorted(HOSTILE))
def test_the_cost_grows_with_the_text(shape: str) -> None:
    assert_linear_growth(HOSTILE[shape], redact_secret_text, small=1, rounds=3)
