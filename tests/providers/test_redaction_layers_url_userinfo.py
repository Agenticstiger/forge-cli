# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One table over every redaction layer: a password in URL userinfo is masked in all of them.

forge-cli runs six layers that must mask the same shapes: the console sanitiser
(``fluid_build/_console.py``), the global redactor and its log filter
(``observability/secret_redactor.py``) and the provider twins
(``providers/{snowflake,local,gcp,aws}/util/logging.py``). The twins differ in their
placeholder, and the console prints ``<redacted>`` for a ``key=value`` secret, so each
output is read in the global placeholder.

Each row is one text and what every layer must make of it. A row that holds a password is
masked with the scheme, the user and the host kept; a row that holds none is left as
written, because a redactor that hides the host of every URL with an ``@`` in its path
hides what an operator needs to read.

Every URL is assembled at run time, so no source line holds a literal a secret scanner
would take for a credential.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Dict

import pytest

from fluid_build import _console
from fluid_build.observability import secret_redactor
from fluid_build.observability.secret_redactor import SecretRedactingFilter, redact_secret_text
from fluid_build.providers.aws.util import logging as aws_layer
from fluid_build.providers.gcp.util import logging as gcp_layer
from fluid_build.providers.local.util import logging as local_layer
from fluid_build.providers.snowflake.util import logging as snowflake_layer

pytestmark = [pytest.mark.unit]

MASK = "***REDACTED***"
LOAN_DB = "catalog.library.example:5432/loans"


def url(user: str, phrase: str, rest: str = LOAN_DB, scheme: str = "postgresql") -> str:
    """A URL with ``user`` and ``phrase`` as its userinfo, and ``rest`` after the ``@``."""
    return f"{scheme}://{user}:{phrase}@{rest}"  # pragma: allowlist secret


def _through_the_log_filter(text: str) -> str:
    record = logging.LogRecord("fluid", logging.INFO, __file__, 1, text, None, None)
    SecretRedactingFilter().filter(record)
    return str(record.msg)


def _read(text: str) -> str:
    """``text`` with a twin's placeholder read as the global one."""
    return text.replace("[REDACTED]", MASK)


#: Every layer as a function from a text to its masked text.
TEXT_LAYERS: Dict[str, Callable[[str], str]] = {
    "console": _console._redact_str,
    "global": redact_secret_text,
    "log filter": _through_the_log_filter,
    "snowflake": snowflake_layer.redact_string,
    "local": local_layer.redact_string,
    "gcp": gcp_layer.redact_string,
    "aws": aws_layer.redact_string,
}

#: The twins also mask what a dict, a list or an event holds.
TWINS = {
    "snowflake": snowflake_layer,
    "local": local_layer,
    "gcp": gcp_layer,
    "aws": aws_layer,
}

# (text, what every layer makes of it)
MASKED = {
    "a password after a user": (url("librarian", "Qw8-Zx9plain"), url("librarian", MASK)),
    "a password and no user": (
        url("", "Qw8Zx9plain", "cache.garden.example:6379/0", "redis"),
        url("", MASK, "cache.garden.example:6379/0", "redis"),
    ),
    "a password holding an at sign": (url("librarian", "Qw8@Zx9"), url("librarian", MASK)),
    "a password holding two at signs": (
        url("", "p@ss@Qw8Zx9", "cache.garden.example:6379/0", "redis"),
        url("", MASK, "cache.garden.example:6379/0", "redis"),
    ),
    "a password holding a slash": (url("librarian", "Zx9/Qw+k7="), url("librarian", MASK)),
    "a percent-encoded password": (url("librarian", "Qw8%40Zx9"), url("librarian", MASK)),
    "a colon in the password": (url("us", "er:Qw8Zx9"), url("us", MASK)),
    "an IPv6 host": (
        url("librarian", "Qw8Zx9", "[::1]:5432/loans"),
        url("librarian", MASK, "[::1]:5432/loans"),
    ),
    "an at sign in the path": (
        url("u", "Qw8Zx9", "h/a/@b", "https"),
        url("u", MASK, "h/a/@b", "https"),
    ),
    "an at sign in the query": (
        url("u", "Qw8Zx9", "h?to=a@b", "https"),
        url("u", MASK, "h?to=a@b", "https"),
    ),
    "a line of other text": (
        "connect to " + url("librarian", "Zx9/Qw+k7=") + " failed",
        "connect to " + url("librarian", MASK) + " failed",
    ),
    "a signed URL's bare sig parameter": (
        "https://acct.blob.core.windows.net/c/b?sv=2024-01-01&sig=" + "Qw8Zx9" * 4,
        "https://acct.blob.core.windows.net/c/b?sv=2024-01-01&sig=" + MASK,
    ),
    "a jdbc URL after a label": (
        "dsn=" + url("librarian", "Qw8Zx9", scheme="jdbc:postgresql"),
        "dsn=" + url("librarian", MASK, scheme="jdbc:postgresql"),
    ),
}

#: Texts with no password in them: every layer leaves them alone.
UNTOUCHED = [
    "user@host",
    '{"url":"http://example.com","owner":"/team","email":"a@b"}',
    "scheme://user@host",
    "https://example.com/@alice",
    "https://host:8080/q?to=a@b",
    "http://localhost:8080/users/a@b",
    "docker://registry.library.example:5000/img@sha256:0123abcd",
    "mongodb://h1:27017,h2:27017/loans?owner=desk@library",
    "http://[::1]:8080/a@b",
    "git+https://github.com/org/repo@v1",
]


@pytest.mark.parametrize("layer", sorted(TEXT_LAYERS))
@pytest.mark.parametrize("name", sorted(MASKED))
def test_every_layer_masks_the_password_and_keeps_the_rest(layer, name):
    text, expected = MASKED[name]
    out = _read(TEXT_LAYERS[layer](text))
    assert out == expected, (layer, name)


@pytest.mark.parametrize("layer", sorted(TEXT_LAYERS))
@pytest.mark.parametrize("text", UNTOUCHED)
def test_every_layer_leaves_a_text_with_no_password_alone(layer, text):
    assert TEXT_LAYERS[layer](text) == text


@pytest.mark.parametrize("twin", sorted(TWINS))
@pytest.mark.parametrize("name", sorted(MASKED))
def test_a_twin_masks_what_a_dict_a_list_and_an_event_hold(twin, name):
    text, expected = MASKED[name]
    module = TWINS[twin]
    out = module.redact_dict({"uri": text, "inner": {"uri": text}, "list": [text, {"uri": text}]})
    assert _read(out["uri"]) == expected
    assert _read(out["inner"]["uri"]) == expected
    assert _read(out["list"][0]) == expected
    assert _read(out["list"][1]["uri"]) == expected


@pytest.mark.parametrize("twin", ["local", "gcp"])
def test_a_twin_masks_the_password_in_a_structured_event(twin):
    text, expected = MASKED["a password holding a slash"]
    event = TWINS[twin].format_event("connect", uri=text)
    assert _read(event["uri"]) == expected


def test_the_aws_twin_masks_the_password_in_an_event_line():
    text, _ = MASKED["a password holding a slash"]
    line = aws_layer.format_event("connect", uri=text)
    assert "Zx9" not in line and "Qw+k7=" not in line
    assert "connect" in line and "catalog.library.example" in line


@pytest.mark.parametrize("twin", sorted(TWINS))
def test_every_twin_calls_the_one_scanner_the_global_layer_uses(twin, monkeypatch):
    # Drift-proofing: a twin that carried its own copy of the rule could fall behind it. Each
    # runs the shared core, and the core runs the one scanner.
    calls = []
    scanner = secret_redactor._redact_url_userinfo

    def counting_scanner(text, **kwargs):
        calls.append(text)
        return scanner(text, **kwargs)

    monkeypatch.setattr(secret_redactor, "_redact_url_userinfo", counting_scanner)
    text, expected = MASKED["a password after a user"]
    assert _read(TWINS[twin].redact_string(text)) == expected
    assert calls, twin


@pytest.mark.parametrize("layer", ["console", "global", "log filter", "snowflake"])
def test_a_token_and_a_password_in_one_string_are_both_masked(layer):
    token = "ghp_" + "A" * 36
    text = url("librarian", "Zx9/Qw+k7=", "catalog.library.example:5432/loans?token=" + token)
    out = _read(TEXT_LAYERS[layer](text))
    assert "Zx9" not in out and "Qw+k7=" not in out, layer
    assert token not in out and "AAAAAAAAAA" not in out, layer
    assert "librarian:" in out and "catalog.library.example" in out, layer


def test_the_console_still_prints_its_own_marker_for_a_keyword_secret():
    out = _console._redact_str("token=live-token password:super-secret")
    assert out == "token=<redacted> password:<redacted>"
    both = _console._redact_str(url("u", "p@q") + " token=live-token")
    assert both == url("u", MASK) + " token=<redacted>"


#: A credential in a query, behind a templated port: the "@" in it is no end of a password, so
#: the ``password=`` rule of each layer masks the whole value and none leaves its tail.
QUERY_CREDENTIAL = "https://api.library.example:${PORT}/v1?password=p@ssw0rdXYZ"


@pytest.mark.parametrize("layer", sorted(TEXT_LAYERS))
def test_a_credential_in_a_query_behind_a_templated_port_is_masked_whole(layer):
    out = TEXT_LAYERS[layer](QUERY_CREDENTIAL)
    assert "ssw0rdXYZ" not in out and "p@" not in out, layer
    assert "https://api.library.example:${PORT}/v1?" in out, layer


HOSTILE = {
    "many starts and one trailing at sign": "a://u:" * 15_000 + "@",
    "many masked URLs": "a://u:p/q@h/" * 7_000,
    "one long userinfo": "https://u:" + "a" * 80_000 + "@h",
}


@pytest.mark.parametrize("layer", sorted(TEXT_LAYERS))
@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_every_layer_reads_a_long_hostile_line_in_linear_time(layer, name):
    started = time.perf_counter()
    TEXT_LAYERS[layer](HOSTILE[name])
    assert time.perf_counter() - started < 5, (layer, name)
