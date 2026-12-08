# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A password in URL userinfo is masked wherever the URL stands, whatever the password holds.

A URL with a user and a password in its userinfo is the shape every connection string takes. The URL
consumers disagree on what the password may hold: ``urllib`` and the WHATWG parser end
the authority at the first ``/``, ``?`` or ``#`` and split the userinfo at the LAST ``@``
before it; SQLAlchemy reads the password to the FIRST ``@`` and lets it hold a ``/``. A
redactor has to mask what every one of them reads as the password, and leave a URL whose
``@`` sits in its path or query as it is.

These tests pin the scanner both ways, on the scanner itself and through the global
layer. The other layers have their own table in
``tests/providers/test_redaction_layers_url_userinfo.py``.

Every URL is assembled at run time from its parts, so no source line holds a literal a
secret scanner would take for a credential.
"""

from __future__ import annotations

import time

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from fluid_build.observability import secret_redactor
from fluid_build.observability.secret_redactor import redact_secret_text

pytestmark = [pytest.mark.unit]

MASK = "***REDACTED***"
LOAN_DB = "catalog.library.example:5432/loans"


def url(user: str, phrase: str, rest: str = LOAN_DB, scheme: str = "postgresql") -> str:
    """A URL with ``user`` and ``phrase`` as its userinfo, and ``rest`` after the ``@``."""
    return f"{scheme}://{user}:{phrase}@{rest}"  # pragma: allowlist secret


def scan(text: str, placeholder: str = MASK) -> str:
    """The scanner under test, reached at call time."""
    return secret_redactor._redact_url_userinfo(text, placeholder=placeholder)


def assert_masked(user: str, phrase: str, rest: str) -> None:
    """The password in the userinfo of a ``postgresql`` URL is masked and nothing else changes."""
    assert scan(url(user, phrase, rest)) == url(user, MASK, rest)


# (user, phrase held in the userinfo, rest of the URL, scheme)
MASKED = [
    pytest.param("librarian", "Qw8-Zx9plain", LOAN_DB, "postgresql", id="plain"),
    pytest.param("", "Qw8Zx9plain", "cache.garden.example:6379/0", "redis", id="password only"),
    pytest.param("librarian", "Qw8@Zx9", LOAN_DB, "postgresql", id="raw at sign"),
    pytest.param("", "p@ss@Qw8Zx9", "cache.garden.example:6379/0", "redis", id="three at signs"),
    pytest.param("librarian", "Qw8Zx9@", LOAN_DB, "postgresql", id="at sign last"),
    pytest.param("librarian", "@Qw8Zx9", LOAN_DB, "postgresql", id="at sign first"),
    pytest.param("librarian", "Zx9/Qw+k7=", LOAN_DB, "postgresql", id="raw slash"),
    pytest.param("librarian", "Zx9/Qw/k7/", LOAN_DB, "postgresql", id="several raw slashes"),
    pytest.param("librarian", "Zx9/Qw@k7", LOAN_DB, "postgresql", id="slash then at sign"),
    pytest.param("librarian", "Qw8%40Zx9", LOAN_DB, "postgresql", id="percent-encoded at sign"),
    pytest.param("librarian", "Qw8%2FZx9", LOAN_DB, "postgresql", id="percent-encoded slash"),
    pytest.param("us", "er:Qw8Zx9", LOAN_DB, "postgresql", id="colon in the password"),
    pytest.param("desk@library", "Qw8Zx9", "mail.library.example:587", "smtp", id="email user"),
    pytest.param("librarian", "Qw8Zx9", "[::1]:5432/loans", "postgresql", id="IPv6 host"),
    pytest.param("librarian", "Qw8Zx9", "h1:27017,h2:27017/loans", "mongodb", id="host list"),
    pytest.param("librarian", "pä$$wörd", LOAN_DB, "postgresql", id="non-ASCII"),
    pytest.param("librarian", "a!b$c&d'e(f)g*h+i,j;k=l", LOAN_DB, "postgresql", id="sub-delims"),
    pytest.param("librarian", "pa'ss\"w", LOAN_DB, "postgresql", id="quotes"),
    pytest.param("librarian", "a1B2c3" * 50, LOAN_DB, "postgresql", id="300 characters"),
    pytest.param("librarian", "a1B2c3" * 900, LOAN_DB, "postgresql", id="5400 characters"),
    pytest.param("librarian", "Qw8Zx9", LOAN_DB, "jdbc:postgresql", id="jdbc scheme"),
    pytest.param("librarian", "Qw8Zx9", LOAN_DB, "git+ssh", id="scheme with a plus"),
]


@pytest.mark.parametrize("user, phrase, rest, scheme", MASKED)
def test_the_password_is_masked_and_the_rest_kept(user, phrase, rest, scheme):
    text = url(user, phrase, rest, scheme)
    expected = url(user, MASK, rest, scheme)
    assert scan(text) == expected
    assert redact_secret_text(text) == expected
    assert phrase not in redact_secret_text(text)


@pytest.mark.parametrize("user, phrase, rest, scheme", MASKED)
def test_the_password_is_masked_in_a_line_of_other_text(user, phrase, rest, scheme):
    text = url(user, phrase, rest, scheme)
    expected = url(user, MASK, rest, scheme)
    contexts = [
        ("connect to ", " failed after 3 tries"),
        ("dsn=", ""),
        ("'", "' does not match the pattern"),
        ("(", ")."),
        ('{"dsn": "', '", "owner": "desk@library"}'),
        ("first line\n", "\nlast line"),
        # Compact JSON: no space ends the run, and no host holds a quote, so the next value
        # (with an "@" of its own) is not read as the end of the password.
        ('{"dsn":"', '","owner":"desk@library"}'),
    ]
    for before, after in contexts:
        line = before + text + after
        out = scan(line)
        assert out == before + expected + after, line


def test_only_the_password_is_masked_when_the_path_holds_an_at_sign():
    # The authority ends at the first slash: what follows is a path, not a host.
    assert scan(url("u", "p", "h/a/@b", "https")) == (url("u", MASK, "h/a/@b", "https"))
    assert scan(url("u", "p", "h?to=a@b", "https")) == (url("u", MASK, "h?to=a@b", "https"))


def test_two_urls_in_one_run_of_text_are_both_masked():
    text = url("", "p1@x", "h1/0", "redis") + "," + url("", "q1/y", "h2/0", "redis")
    out = scan(text)
    assert out == url("", MASK, "h1/0", "redis") + "," + url("", MASK, "h2/0", "redis")


def test_a_url_inside_a_query_is_masked_and_the_outer_url_kept():
    text = "https://library.example/redirect?next=" + url("u", "Qw8Zx9", "h/x", "https")
    assert scan(text) == ("https://library.example/redirect?next=" + url("u", MASK, "h/x", "https"))


# A text with no password in its userinfo is left exactly as written.
UNTOUCHED = [
    "user@host",
    "desk@library",
    '{"url":"http://example.com","owner":"/team","email":"a@b"}',
    "{'url': 'http://example.com', 'owner': '/team', 'email': 'a@b'}",
    "scheme://user@host",
    "ssh://git@catalog:2222/shelf.git",
    "https://example.com/@alice",
    "https://example.com/a@b",
    "https://host:8080/q?to=a@b",
    "http://localhost:8080/users/a@b",
    "docker://registry.library.example:5000/img@sha256:0123abcd",
    "mongodb://h1:27017,h2:27017/loans?replicaSet=rs0&owner=desk@library",
    "jdbc:postgresql://h1:5432,h2:5432/loans?user=desk@library",
    "http://[::1]:8080/a@b",
    "http://[2001:db8::1]/path:with:colons@later",
    "https://host/path:with:colons@later",
    "git+https://github.com/org/repo@v1",
    "file:///var/lib/loans@2026",
    "s3://bucket/key@v2",
    "https://host:80",
    "https://u:@host",
    "postgres://u:***@db/x",
    "scheme://",
    "://u:p",
    "no url here, only desk@library and a colon: here",
    "",
]


@pytest.mark.parametrize("text", UNTOUCHED)
def test_a_text_with_no_password_in_it_is_left_as_written(text):
    assert scan(text) == text
    assert redact_secret_text(text) == text


def test_the_placeholder_is_the_callers():
    assert scan(url("u", "p@q", "h/x"), "[REDACTED]") == (url("u", "[REDACTED]", "h/x"))


def test_masking_twice_changes_nothing():
    for text in (url("u", "p@q", "h/x"), url("u", "a/b", "h/x"), "a " + url("", "p", "h")):
        once = scan(text)
        assert scan(once) == once


# A "?" or "#" before the "@" makes it an "@" in a query or a fragment. The port of such a URL
# is often a template (``${PORT}``, ``{{port}}``), which is no port to the scan, and the value
# of a ``password=`` in that query may hold an "@": the scan leaves it to the ``key=value`` rule,
# which masks the whole value. Read as a password, it would swallow the key and leave the tail.
QUERY_CREDENTIALS = [
    "https://api.library.example:${PORT}/v1?password=p@ssw0rdXYZ",
    "https://api.library.example:{{port}}/v1?password=k@yXYZ&x=1",
    "https://api.library.example:$PORT/v1#password=k@yXYZ",
    "x://h:x/?password=QZ1@QZ2",
    "x://h:x?password=QZ1@QZ2",
]


@pytest.mark.parametrize("text", QUERY_CREDENTIALS)
def test_an_at_sign_in_a_query_is_left_to_the_key_value_rule(text):
    assert scan(text) == text
    out = redact_secret_text(text)
    assert "password=" + MASK in out
    assert "XYZ" not in out and "QZ2" not in out


def test_a_quote_ends_the_host_so_the_next_value_of_a_document_is_left_alone():
    # Compact JSON has no space to end a run: the "@" of the second field is not the end of the
    # password of the first, and a "/" in a value is not the end of an authority.
    document = '{"dsn":"' + url("", "p", "cache.garden.example:6379", "redis") + '","owner":"x@y"}'
    assert scan(document) == (
        '{"dsn":"' + url("", MASK, "cache.garden.example:6379", "redis") + '","owner":"x@y"}'
    )


# Where no reading can tell a password from a host and a path, the scan keeps the reading of a
# URL. Each of these is a known limit: it leaves part of a password readable, and the test
# fails (strictly) the day the scan masks it, so the limit is dropped on purpose.
KNOWN_LIMITS = {
    "digits only, with a raw slash (read as a port and a path)": (
        url("librarian", "123456/Qw8k7", "catalog.library.example/loans"),
        "Qw8k7",
    ),
    "an at sign, then a slash (read as a host and a path)": (
        url("librarian", "Qw8@Zx9yat/k7", "catalog.library.example/loans"),
        "Zx9yat",
    ),
    "a raw question mark (ends the password)": (
        url("librarian", "Qw8?Zx9yat", "catalog.library.example/loans"),
        "Zx9yat",
    ),
    "a raw hash (ends the password)": (
        url("librarian", "Qw8#Zx9yat", "catalog.library.example/loans"),
        "Zx9yat",
    ),
    "a leading slash (read as an empty port and a path)": (
        url("librarian", "/Qw8k7", "catalog.library.example/loans"),
        "Qw8k7",
    ),
    "a bracket, then a slash (read as an IPv6 host)": (
        url("librarian", "[x/Qw8k7", "catalog.library.example/loans"),
        "Qw8k7",
    ),
    "a quote, then an at sign (the quote ends the host)": (
        url("librarian", "Zq&Y@b'9k", "catalog.library.example/loans"),
        "b'9k",
    ),
}


@pytest.mark.xfail(strict=True, reason="known limit of the scan: see the note above _URL_SCHEME_RE")
@pytest.mark.parametrize("name", sorted(KNOWN_LIMITS))
def test_known_limit_a_password_the_url_readings_cannot_tell_from_a_path(name):
    text, tail = KNOWN_LIMITS[name]
    assert tail not in scan(text)


# --- properties ----------------------------------------------------------------------

_WORD = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", min_size=1
)
_PHRASE_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789%+=._~!$*-:"


@settings(max_examples=300, deadline=None)
@given(
    user=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-", max_size=8),
    phrase=st.text(alphabet=_PHRASE_CHARS + "@", min_size=1, max_size=40),
    host=_WORD,
    port=st.sampled_from(["", ":5432", ":6379"]),
    path=st.sampled_from(["", "/db", "/db?x=a@b", "/a/@b", "?q=1", "#top"]),
)
def test_a_password_holding_at_signs_is_masked_to_the_last_one_of_the_authority(
    user, phrase, host, port, path
):
    assume(phrase not in ("***", MASK))  # an already masked password is left as it is
    assert_masked(user, phrase, host + port + path)


# What a password holding a slash looks like: a head, a delimiter, a tail.
_PHRASE_WITH_A_DELIMITER = st.builds(
    lambda head, delimiter, tail: head + delimiter + tail,
    # Before its first delimiter the userinfo reads as a host and a port when what follows the
    # colon is digits: that is a URL with an at sign in its path, not a password.
    st.text(alphabet=_PHRASE_CHARS, min_size=1, max_size=15).filter(
        lambda head: not head.isdigit()
    ),
    st.just("/"),
    st.text(alphabet=_PHRASE_CHARS + "/", max_size=20),
)


@settings(max_examples=300, deadline=None)
@given(
    user=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-", max_size=8),
    phrase=_PHRASE_WITH_A_DELIMITER,
    host=_WORD,
    port=st.sampled_from(["", ":5432", ":6379"]),
    path=st.sampled_from(["", "/db", "/db?x=a@b", "/a/@b", "?q=1", "#top"]),
)
def test_a_password_holding_a_slash_is_masked_up_to_the_at_sign_that_ends_it(
    user, phrase, host, port, path
):
    assert_masked(user, phrase, host + port + path)


_TOKENS = [
    "a://",
    "http://",
    "x:",
    ":",
    "@",
    "/",
    "?",
    "#",
    "[",
    "]",
    ".",
    " ",
    "\n",
    ",",
    "x",
    "1",
    "80",
    "%40",
    "u",
    "p",
    "***",
]


@settings(max_examples=500, deadline=None)
@given(st.lists(st.sampled_from(_TOKENS), max_size=30).map("".join))
def test_the_scanner_only_ever_replaces_spans_with_the_placeholder(text):
    out = scan(text)
    assert scan(out) == out
    kept = out.replace(MASK, "")
    it = iter(text)
    assert all(ch in it for ch in kept), (text, out)  # a subsequence of the input


# --- long and hostile lines ----------------------------------------------------------

#: Each builds a text of about ``size`` characters.
HOSTILE = {
    "many starts, no at sign": lambda size: "a://u:" * (size // 6),
    "many starts, one trailing at sign": lambda size: "a://u:" * (size // 6) + "@",
    "many host:port starts, one trailing at sign": lambda size: "a://h:80/" * (size // 9) + "@",
    "many host list starts, one trailing at sign": lambda size: "a://h:1,g:2/" * (size // 12) + "@",
    "many masked URLs": lambda size: "a://u:p@h/" * (size // 10),
    "many masked URLs with raw slashes": lambda size: "a://u:p/q@h/" * (size // 12),
    "one long userinfo": lambda size: "https://u:" + "a" * size + "@h",
    "one long run, no at sign": lambda size: "https://u:" + "a" * size,
    "a long run of at signs": lambda size: "https://u:" + "@" * size,
    "a long run of colons": lambda size: "https://" + ":" * size + "@h",
    "a long scheme": lambda size: "a" * size + "://u:p@h",
    "many schemes without a host": lambda size: "a://" * (size // 4) + "@",
    "many non-numeric ports, a query, then an at sign": lambda size: "a://h:x/" * (size // 8)
    + "?q=1@",
    "many non-numeric ports and a raw slash password": lambda size: "a://h:x/y@h/" * (size // 12),
    "many authorities": lambda size: "a://u@" * (size // 6) + ":p@h",
}

#: The scan reads this much in a fraction of a second; the global layer's other patterns need
#: about a second for 600 kB, so it is given a fifth of it.
SCAN_SIZE = 600_000
LAYER_SIZE = 120_000


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_a_long_hostile_line_is_scanned_in_linear_time(name):
    for scan_text, size in ((scan, SCAN_SIZE), (redact_secret_text, LAYER_SIZE)):
        text = HOSTILE[name](size)
        started = time.perf_counter()
        scan_text(text)
        # A fraction of a second today. A quadratic scan of this text takes minutes.
        assert time.perf_counter() - started < 5, name
