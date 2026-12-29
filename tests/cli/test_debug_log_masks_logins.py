# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""With ``FLUID_LOG_WIRE=1`` the AWS clients write the bodies they send and get into the debug log:
a login in one is masked, on the terminal and in the file.

``botocore`` itself runs, and an invented answer is handed to it before anything is sent.
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Tuple

import pytest

from fluid_build.cli import _setup_enhanced_logging

botocore_session = pytest.importorskip("botocore.session")

pytestmark = pytest.mark.unit

KEY = "Qz7kL9mN2pR4/tV6+xW8yB1cD3fG5hJ7kL9mN2pR"  # pragma: allowlist secret
TOKEN = "FwoGZXIvYXdzEJr" + "Hs5vX2nB8cF1jD4g/+T6" * 40 + "=="  # pragma: allowlist secret
STATEMENT = "PHNhbWxwOlJlc3BvbnNl" + "aE9rU6yI3oP0lK7jM2wZ" * 600 + "=="  # pragma: allowlist secret
WEB = "gardenWeb" + "bN4mC7xQ1zS8dV5fG2kJ" * 20  # pragma: allowlist secret
PASSWORD = 'Lq02;vT"Kd 83,hs}Zm'  # pragma: allowlist secret
#: Parts of them, so that a value that is masked only up to a sign in it is seen.
PIECES = (KEY[:12], KEY[-12:], TOKEN[20:40], TOKEN[-16:], STATEMENT[20:40], STATEMENT[-16:])
PIECES += (WEB[9:29], "Lq02", "Kd 83", "hs}Zm")


def _sts(operation: str) -> bytes:
    space = "https://sts.amazonaws.com/doc/2011-06-15/"
    return (
        f'<{operation}Response xmlns="{space}">\n  <{operation}Result>\n    <Credentials>\n'
        f"      <AccessKeyId>ASIAGARDENGARDEN1234</AccessKeyId>\n"  # pragma: allowlist secret
        f"      <SecretAccessKey>{KEY}</SecretAccessKey>\n"
        f"      <SessionToken>{TOKEN}</SessionToken>\n"
        f"      <Expiration>2027-01-01T00:00:00Z</Expiration>\n    </Credentials>\n"
        f"  </{operation}Result>\n</{operation}Response>\n"
    ).encode()


def _json(document: Dict[str, Any]) -> bytes:
    return json.dumps(document).encode()


ROLE = {"RoleArn": "arn:aws:iam::123456789012:role/gardener"}
LOGIN = {"username": "gardener", "password": PASSWORD, "host": "db.garden.example"}
SECRET = {"ARN": "arn:x", "Name": "beds", "VersionStages": ["AWSCURRENT"]}
CALLS: Dict[str, Tuple[str, str, Dict[str, Any], bytes]] = {
    "AssumeRole": ("sts", "AssumeRole", {**ROLE, "RoleSessionName": "beds"}, _sts("AssumeRole")),
    "AssumeRoleWithWebIdentity": (
        "sts",
        "AssumeRoleWithWebIdentity",
        {**ROLE, "RoleSessionName": "beds", "WebIdentityToken": WEB},
        _sts("AssumeRoleWithWebIdentity"),
    ),
    "AssumeRoleWithSAML": (
        "sts",
        "AssumeRoleWithSAML",
        {**ROLE, "PrincipalArn": ROLE["RoleArn"], "SAMLAssertion": STATEMENT},
        _sts("AssumeRoleWithSAML"),
    ),
    "GetSessionToken": ("sts", "GetSessionToken", {}, _sts("GetSessionToken")),
    "GetFederationToken": (
        "sts",
        "GetFederationToken",
        {"Name": "gardener"},
        _sts("GetFederationToken"),
    ),
    "a secret that is JSON": (
        "secretsmanager",
        "GetSecretValue",
        {"SecretId": "beds"},  # pragma: allowlist secret
        _json({**SECRET, "SecretString": json.dumps(LOGIN)}),
    ),
    "a secret that is text": (
        "secretsmanager",
        "GetSecretValue",
        {"SecretId": "beds"},  # pragma: allowlist secret
        _json({**SECRET, "SecretString": PASSWORD}),
    ),
    "a secret that is bytes": (
        "secretsmanager",
        "GetSecretValue",
        {"SecretId": "beds"},  # pragma: allowlist secret
        _json({**SECRET, "SecretBinary": KEY + "=" * (-len(KEY) % 4)}),
    ),
    "a secret that is written": (
        "secretsmanager",
        "PutSecretValue",
        {"SecretId": "beds", "SecretString": json.dumps(LOGIN)},
        _json(SECRET),
    ),
    "SSO": (
        "sso",
        "GetRoleCredentials",
        {"roleName": "gardener", "accountId": "123456789012", "accessToken": WEB},
        _json(
            {
                "roleCredentials": {
                    "accessKeyId": "ASIAGARDENGARDEN1234",  # pragma: allowlist secret
                    "secretAccessKey": KEY,
                    "sessionToken": TOKEN,
                    "expiration": 1798761600000,
                }
            }
        ),
    ),
}


class _Raw(io.BytesIO):
    def stream(self, *_args: Any, **_options: Any) -> Iterator[bytes]:
        yield self.read()


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd) -> Iterator[Callable[[], str]]:
    """A debug log with the traffic in it; gives what the terminal and the file hold."""
    monkeypatch.setenv("FLUID_LOG_WIRE", "1")
    # The Snowflake catalog adapter raises this level for the rest of the process, so a test of it
    # before this one would leave nothing of botocore to look at.
    client = logging.getLogger("botocore")
    client_level = client.level
    client.setLevel(logging.NOTSET)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    file = tmp_path / "fluid.log"
    _setup_enhanced_logging("DEBUG", str(file))

    def held() -> str:
        shown, written = capfd.readouterr().err, file.read_text()
        for text in (shown, written):
            assert "Response body" in text  # the traffic is in both
        return shown + written

    yield held
    for handler in list(root.handlers):
        root.removeHandler(handler)
        if handler not in handlers:
            handler.close()
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
    client.setLevel(client_level)


@pytest.mark.parametrize("call", sorted(CALLS))
def test_no_login_of_a_call_is_in_the_debug_log(log: Callable[[], str], call: str) -> None:
    from botocore.awsrequest import AWSResponse

    service, operation, given, body = CALLS[call]
    session = botocore_session.Session()
    session.set_credentials("AKIAGARDENGARDEN1234", KEY, TOKEN)  # pragma: allowlist secret
    client = session.create_client(
        service, region_name="eu-central-1", endpoint_url="http://127.0.0.1:9"
    )
    kind = "text/xml" if service == "sts" else "application/x-amz-json-1.1"

    def answer(request: Any, **_more: Any) -> AWSResponse:
        return AWSResponse(request.url, 200, {"Content-Type": kind}, _Raw(body))

    client.meta.events.register("before-send", answer)
    client._make_api_call(operation, given)

    text = log()
    assert operation in text
    assert [piece for piece in PIECES if piece in text] == []
