# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The local logger masks the password of a ``postgresql://`` or ``mysql://`` URL as SQLAlchemy reads it.

The logger used to carry two patterns that hid everything from the scheme to the first ``@`` of such
a URL, so a password that holds a ``/``, a ``?``, a ``#``, a ``[`` or a space, or that is digits
followed by a ``/``, was masked whole. The shared scan reads some of those as a host and a path,
so the logger keeps a password-only pattern after it: the password goes, and the scheme, the
user and the host stay.

Every URL is assembled at run time, so no source line holds a literal a secret scanner would take
for a credential.
"""

from __future__ import annotations

import time

import pytest

from fluid_build.providers.local.util.logging import redact_dict, redact_string

pytestmark = [pytest.mark.unit]

HOST = "db.library.example/loans"


def url(user: str, phrase: str, scheme: str) -> str:
    """A URL with ``user`` and ``phrase`` as its userinfo, and the loans database after the ``@``."""
    return f"{scheme}://{user}:{phrase}@{HOST}"  # pragma: allowlist secret


#: What a password may hold that the shared scan cannot tell from a host, a port or a path.
PHRASES = {
    "digits, then a slash": "123/x9",
    "a slash first": "/abc",
    "a question mark first": "?abc",
    "a hash first": "#abc",
    "a bracket, then a slash": "[x/y",
    "a space": "p ass",
    "a tab": "p\tass",
    "a plain one": "Qw8Zx9",
}

SCHEMES = ["postgresql", "mysql", "POSTGRESQL", "MySQL"]


@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("name", sorted(PHRASES))
def test_the_password_goes_and_the_scheme_the_user_and_the_host_stay(scheme, name):
    out = redact_string(url("usr", PHRASES[name], scheme))
    assert out == f"{scheme}://usr:[REDACTED]@{HOST}"
    assert redact_string(out) == out  # masked once, and again changes nothing


@pytest.mark.parametrize(
    "text",
    ["postgresql://db.library.example:5432/loans", "mysql://usr@dblibrary/loans"],
)
def test_a_url_with_no_password_is_left_as_written(text):
    assert redact_string(text) == text


def test_a_url_of_another_scheme_is_left_to_the_scan():
    # The pattern keeps the schemes of the two it replaces. A "postgres://" URL with no userinfo,
    # and an address later in the line, must not read as a password up to that "@".
    text = "postgres://db.library.example:5432 failed, contact desk@library"
    assert redact_string(text) == text


def test_the_dict_path_masks_it_too():
    out = redact_dict({"uri": url("usr", "123/x9", "postgresql"), "n": 1})
    assert out == {"uri": f"postgresql://usr:[REDACTED]@{HOST}", "n": 1}


@pytest.mark.parametrize(
    "hostile",
    [
        "postgresql://u:" * 6_000,
        "postgresql://u:" * 6_000 + "@",
        "mysql://u:" + "a" * 80_000,
        "postgresql://u:" + "@" * 80_000,
    ],
    ids=["many starts", "many starts and an at sign", "one long run", "a long run of at signs"],
)
def test_a_long_line_of_database_urls_is_read_in_linear_time(hostile):
    started = time.perf_counter()
    redact_string(hostile)
    assert time.perf_counter() - started < 5
