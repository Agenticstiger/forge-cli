# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A credential that a URL's parameter, a header or a pair names is in no published record and in
no export, and what only looks like one stays in both."""

from __future__ import annotations

import copy
import time
from typing import Any, Dict

import pytest

from fluid_build.providers._export_safety import DROP, carried
from fluid_build.providers.odcs.mappers import metadata as odcs_metadata
from fluid_build.providers.odps_standard.mappers import product as odps_product
from fluid_build.util.credential_shapes import is_credential_entry, mask_shapes
from fluid_build.util.masked_values import REDACTED, mask_published
from tests._growth_support import assert_linear_growth

pytestmark = pytest.mark.unit

_WORD = "gardenia"
_HEX = "a1b2c3d4e5f60718293a4b5c6d7e8f90"  # pragma: allowlist secret (invented)
_LINK = "https://library.example/loans?page=1&"

HELD = {
    **{
        f"parameter {name}": {"link": f"{_LINK}{name}={_WORD}"}
        for name in (
            "sslpassword",
            "sslkeypassword",
            "trustStorePassword",
            "pass",
            "jwt",
            "sig",
        )
        + (
            "signature",
            "X-Amz-Signature",
            "X-Goog-Signature",
            "sign",
            "auth",
            "subscription-key",
        )
        + ("token",)
    },
    "a parameter that goes on behind its name": {"link": f"{_LINK}auth_data={_WORD}9Zq=="},
    "a parameter in the middle": {"link": f"{_LINK}sslpassword={_WORD}&size=2"},
    "a key with a digit in it": {"link": f"{_LINK}key={_WORD}2"},
    "a key with capitals in it": {"link": f"{_LINK}key=gaRdenia{_WORD}"},
    "a long key": {"link": f"{_LINK}key={_WORD}-{_WORD}-{_WORD}"},
    "a random session": {"link": f"{_LINK}session={_HEX}"},
    "a parameter of a JDBC URL": {
        "link": f"jdbc:sqlserver://db.library.example:1433;user=reader;trustStorePassword={_WORD}"
    },
    "a token with a filler": {
        "link": f"https://{_HEX}:x-oauth-basic@git.library.example/loans"  # pragma: allowlist secret
    },
    "a value in quotes": {"link": f"{_LINK}token='{_WORD}'"},
    "a cookie": {"headers": [f"Cookie: session={_WORD}"]},
    "a cookie to set": {"headers": [f"Set-Cookie: sid={_WORD}; Path=/"]},
    "a cookie in a mapping": {"headers": {"Cookie": f"theme={_WORD}"}},
    "a subscription key": {"requestHeaders": [f"Ocp-Apim-Subscription-Key: {_WORD}"]},
    "a subscription key in a mapping": {"headers": {"Ocp-Apim-Subscription-Key": _WORD}},
    "a scheme of its own": {"headers": [f"Authorization: ApiKey {_WORD}"]},
    "one header": {"header": f"Cookie: {_WORD}"},
    "a header as an entry": {"httpHeaders": [{"name": "X-Functions-Key", "value": _WORD}]},
    "a cookie as an entry": {"headers": [{"name": "Set-Cookie", "value": f"sid={_WORD}; Path=/"}]},
    "a header as a pair": {"headers": [["Ocp-Apim-Subscription-Key", _WORD]]},
    "a header in a block of text": {"headers": f"Accept: text/plain\nCookie: {_WORD}\nX-A: 1"},
    "a header folded over two lines": {
        "headers": f"Authorization: Bearer\n  {_WORD}{_HEX}\nAccept: text/plain"
    },
    "a cookie folded over two lines": {"headers": f"Cookie: theme=dark;\n  sid={_WORD}"},
    "a header of a key that holds a credential": {
        "auth_header": f"Authorization: Bearer {_HEX}\nX-Passcode: {_WORD}"
    },
    "a private key in a header": {
        "headers": "Cookie: a=1\nX-Cert: -----BEGIN PRIVATE KEY-----\n"  # pragma: allowlist secret
        f"MIIB{_WORD}\n-----END PRIVATE KEY-----"
    },
    "a password of two lines in a header": {
        "password": f"{_WORD} one\n{_WORD} two",
        "headers": f"Cookie: a=1\nX-A: {_WORD} one\n{_WORD} two",
    },
    "several in a mapping of headers": {"headers": {"passwords": {"admin": _WORD}}},
    "several further down": {"request_headers": {"passwords": {"prod": {"admin": _WORD}}}},
    "a pair whose name goes on behind the key": {
        "spark_conf": [["fs.azure.account.key.library.dfs.core.example", f"{_WORD}9Zq=="]]
    },
    **{
        f"a pair named {name}": {"options": [[name, _WORD]]}
        for name in (
            "accesskey",
            "secretkey",
            "privatekey",
            "db_pw",
            "dsn",
            "connection_string",
        )
    },
    "a pair named by where it is used": {"options": [["password_prod", f"{_WORD}9Zq"]]},
    "a header behind a flag under a password": {
        "password": ["-H", f"Cookie: a=1\nX-Passcode: {_WORD}"]
    },
    "a pair with a number at its name": {"options": [["password2", _WORD], ["user", "reader"]]},
    "a held link with a token in it": {
        "webhook_secret": f"https://{_HEX}:x-oauth-basic@h.example/hooks/{_WORD}",  # pragma: allowlist secret
        "description": f"use https://{_HEX}:x-oauth-basic@h.example/hooks/{_WORD} here",  # pragma: allowlist secret
    },
    "a header behind a flag": {"args": ["curl", "-H", f"Cookie: sid={_WORD}", "--silent"]},
    "a link before its title": {"links": [[f"{_LINK}token={_WORD}", "Loans"]]},
    "an assignment before another": {"options": [[f"password={_WORD}", "sslmode=require"]]},
    "a default in a placeholder": {
        "link": f"{_LINK}sslpassword={{{{ env.LIBRARY_PW | default('{_WORD}') }}}}&size=2"
    },
    "a password with a mark at its end": {"link": f"{_LINK}sslpassword={_WORD}!"},
    "a password that a parameter ends in": {
        "password": f"{_WORD} {_HEX}",
        "link": f"jdbc:sqlserver://db.library.example;trustStorePassword={_WORD} {_HEX}",
    },
    "a pair": {"options": [["user", "reader"], ["password", _WORD]]},
    "a weak password in a pair": {"connection_properties": [["password", f"my-secret-{_WORD}"]]},
    "a default in a pair": {
        "options": [["password", f"{{{{ env.LIBRARY_PW | default('{_WORD}') }}}}"]]
    },
    "a pin behind a flag": {"args": ["load", "--pin", 44712345]},
    "a pair as a tuple": {"options": [("api_token", _WORD)]},
    "a number in a pair": {"options": [["password", 44712345]]},
    "a flag": {"args": ["load", "--password", _WORD, "--size", "2"]},
}

STAYS = [
    {"link": f"{_LINK}sort_by=name&size=2"},
    {"link": f"{_LINK}session=spring"},
    {"link": "jdbc:databricks://library.example:443;AuthMech=3;Auth_Flow=1;UID=token;PWD="},
    {"link": "jdbc:mysql://library.example/loans?passwordCharacterEncoding=UTF-8"},
    {"link": "https://reader@library.example/loans"},
    {"headers": ["Accept: application/json", "X-Library: north"]},
    {"notes": ["Cookie: a small cake", "Set-Cookie: a recipe"]},
    {"unique_keys": [["token", "region"]]},
    {"columns": [["password", "string"], ["token", "varchar(20)"]]},
    {"rows": [["password", "string"], ["password", "token"]]},
    {"pii": ["password", "email"]},
    {"args": ["load", "--verbose", "all", "--token-required", "no"]},
    {"args": ["psql", "--no-password", "library"]},
    {"args": ["login", "--password-stdin", "registry.example"]},
    {"args": ["load", "--password-file", "/run/files/db", "--token", "$TOKEN"]},
    {"args": ["test", "--pass", "2"]},
    {"links": [["How to get a token", "https://library.example/tokens"]]},
    {"links": [["token", "https://library.example/tokens"]]},
    {"statuses": [["pass", "Passed"], ["fail", "Failed"]]},
    {"thresholds": [["pass", 0.95], ["warn", 0.8]]},
    {"sort": [["token", "desc"], ["loan_id", "asc"]]},
    {"mapping": [["cookie", "visitor_id"], ["token", "visitor"]]},
    {"ddl": [["password", "nvarchar(50)"], ["signature", "text not null"]]},
    {"exposes": [{"profile": {"pairs": [["auth_amount", "settled"], ["auth_token", "fee"]]}}]},
    {"ordering": [["password_changed_at", "desc"], ["token_created_at", "desc"]]},
    {"on": [["account_key", "account_id"]]},
    {
        "options": [
            ["token_created_at", "2026-12-24T10:00:00Z"],
            ["auth_date", "2026-12-24"],
        ]
    },
    {
        "options": [
            ["api_token", "desc"],
            ["auth_version", "v2"],
            ["token_ttl_hours", 1200],
        ]
    },
    {"rename": [["signature_date", "signed_on"], ["api_token", "visitor_ref"]]},
    {"terms": [["secretary", "desk_lead"], ["cookie_consent", "consent_given"]]},
    {"labels": [["password_hash", "Password hash"], ["api_token", "API token"]]},
    {"labels": [["pass", "\u00b9"], ["token", "\u2460"]]},
    {"column_headers": [["token", "Visitor token"], ["cookie", "Visitor"]]},
    {"tableHeaders": ["Cookie: taken by a visitor"]},
    {"headers": {"partition_key": "branch", "Idempotency-Key": "loan-42"}},
    {"options": {"header": "a: b"}},
    {"link": f"{_LINK}session=autumn-2026-north"},
    {"description": "The terms are at https://library.example/page?key=loans."},
    {"link": f"{_LINK}key=opening-hours&size=2"},
    {"link": f"{_LINK}key=LIB&size=2"},
    {"link": f"{_LINK}key=LIB-123"},
]


def _exported(value: Dict[str, Any]) -> Any:
    kept = carried(copy.deepcopy(value), where="test")
    return {} if kept is DROP else kept


@pytest.mark.parametrize("name", HELD)
def test_it_is_masked_in_a_record_and_left_out_of_an_export(name: str) -> None:
    masked = str(mask_published(HELD[name]))
    assert REDACTED in masked
    for text in (masked, str(_exported(HELD[name]))):
        assert _WORD not in text and _HEX not in text and "44712345" not in text


def test_the_rest_of_the_value_stays_in_a_record() -> None:
    assert mask_published(HELD["a parameter in the middle"]) == {
        "link": f"{_LINK}sslpassword={REDACTED}&size=2"
    }
    assert mask_published(HELD["a pair"]) == {
        "options": [["user", "reader"], ["password", REDACTED]]
    }
    assert mask_published(HELD["a flag"])["args"] == [
        "load",
        "--password",
        REDACTED,
        "--size",
        "2",
    ]
    assert mask_published(HELD["a cookie"]) == {"headers": [f"Cookie: {REDACTED}"]}
    assert mask_published(HELD["a header in a block of text"]) == {
        "headers": f"Accept: text/plain\nCookie: {REDACTED}\nX-A: 1"
    }
    assert mask_published(HELD["a link before its title"]) == {
        "links": [[f"{_LINK}token={REDACTED}", "Loans"]]
    }


def test_the_rest_of_the_list_stays_in_an_export() -> None:
    assert _exported(HELD["a pair"]) == {"options": [["user", "reader"]]}
    assert _exported(HELD["a flag"]) == {"args": ["load", "--size", "2"]}


@pytest.mark.parametrize("value", STAYS, ids=str)
def test_what_only_looks_like_one_stays(value: Dict[str, Any]) -> None:
    assert mask_published(value) is value


# An export leaves out more than a record: a user in a link, any ``key=`` and any ``auth`` in one.
@pytest.mark.parametrize(
    "value",
    [
        v
        for v in STAYS
        if not any(t in str(v) for t in ("reader@", "jdbc:"))
        and "?key=" not in f"{v}".replace("&", "?")
    ],
    ids=str,
)
def test_it_stays_in_an_export_too(value: Dict[str, Any]) -> None:
    assert _exported(value) == value


def test_a_placeholder_stays_in_a_record() -> None:
    value = {
        "link": f"{_LINK}sslpassword={{{{ env.LIBRARY_PW }}}}&size=2",
        "headers": [
            "Cookie: {{ env.COOKIE }}",
            "Cookie: sid={{ env.SESSION }}",
            "Set-Cookie: sid={{ env.SESSION }}; Path=/; HttpOnly",
            "Authorization: Bearer {{ env.TOKEN }}",
        ],
        "note": "Authorization: Bearer {{ env.TOKEN }}",
        "options": [["password", "{{ env.LIBRARY_PW }}"]],
        "args": ["--password", "{{ env.LIBRARY_PW }}"],
    }
    assert mask_published(value) == value


def test_a_held_value_beside_a_placeholder_goes() -> None:
    cookie = f"Cookie: sid={{{{ env.SESSION }}}}; Path=/{_WORD}9"
    assert _WORD not in str(mask_published({"password": f"{_WORD}9", "headers": cookie}))


def test_a_literal_beside_a_placeholder_goes() -> None:
    for text in (f"sid={_WORD}; b={{{{ env.B }}}}", f"{{{{ env.B }}}}; {_WORD}"):
        assert mask_published({"headers": [f"Cookie: {text}"]}) == {
            "headers": [f"Cookie: {REDACTED}"]
        }


def test_the_second_look_only_puts_the_mask_over_text() -> None:
    """Whatever it is given: what is left of a text stands in the text, in the same order."""

    def compare(before: Any, after: Any) -> None:
        if isinstance(before, dict):
            assert list(before) == list(after)
            for key in before:
                compare(before[key], after[key])
        elif isinstance(before, (list, tuple)):
            assert len(before) == len(after)
            for one, other in zip(before, after, strict=True):
                compare(one, other)
        elif before != after:
            position = 0
            for part in after.split(REDACTED):
                position = str(before).index(part, position) + len(part)

    for value in [*HELD.values(), *STAYS]:
        compare(value, mask_shapes(value))


def test_a_large_number_in_a_pair_raises_nothing() -> None:
    assert mask_published({"options": [["token", 10**400]]}) == {"options": [["token", REDACTED]]}


def test_a_masked_record_is_masked_once() -> None:
    for value in HELD.values():
        masked = mask_published(value)
        assert mask_published(masked) == masked


def test_long_texts_are_read_in_linear_time() -> None:
    started = time.monotonic()
    for text in (
        "https://" + "a" * 100_000,
        "https://h/?" + "a=" * 50_000,
        "://" + "a1:" * 30_000,
    ):
        mask_shapes({"link": text, "headers": [text]})
    mask_shapes({"args": ["--password"] * 10_000, "options": [["password", "1" * 100_000]]})
    mask_published({"headers": {f"X-Library-{n}": "north" for n in range(8_000)}})
    mask_published({"headers": "Cookie: a=1\n" + "  b=2\n" * 8_000})
    mask_shapes({"options": [["token_created_at", "a" + " v1" * 5_000 + "!"]]})
    assert time.monotonic() - started < 20


def test_the_name_of_a_key_of_a_cloud_is_read_in_linear_time() -> None:
    assert_linear_growth(
        lambda size: "projects/p/locations/" + "/cryptoKeys/k" * size + " ",
        lambda text: is_credential_entry("encryption_key", text),
        small=500,
    )


@pytest.mark.parametrize("mapper", [odcs_metadata, odps_product], ids=["odcs", "odps"])
def test_a_credential_of_the_contract_is_found_in_its_description(
    mapper: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "The desk signs in with plumorchard4471."
    connection = {"password": "plumorchard4471"}  # pragma: allowlist secret (invented)
    assert mapper._description_object({"description": text, "builds": [connection]}, {}, {}) is None
    # What only the environment holds decides nothing: the document is the same on every machine.
    monkeypatch.setenv("LIBRARY_PASSWORD", "plumorchard4471")
    assert mapper._description_object({"description": text}, {}, {}) == {"purpose": text}


# -- the description of a product in the standards exports ------------------------------------


@pytest.mark.parametrize("mapper", [odcs_metadata, odps_product], ids=["odcs", "odps"])
@pytest.mark.parametrize("place", ["root", "metadata"])
def test_a_text_that_holds_a_credential_goes_whole_and_an_ordinary_link_stays(
    mapper: Any, place: str, caplog: pytest.LogCaptureFixture
) -> None:
    def described(description: Any) -> Any:
        held = {"description": description}
        fluid, metadata = (held, {}) if place == "root" else ({}, held)
        return mapper._description_object(fluid, metadata, {})

    link = f"See {_LINK}subscription-key={_WORD}"
    with caplog.at_level("INFO"):
        assert described(link) is None
    assert "eft out" in caplog.text and _WORD not in caplog.text
    assert described({"purpose": link, "usage": "Ask the desk"}) == {"usage": "Ask the desk"}

    for plain in (
        "Loans of the library.",
        f"See {_LINK}size=2",
        "See https://library.example/loans?key=opening-hours for the times.",
        "The space https://wiki.library.example/view?key=LIB, the task ?key=LIB-123.",
        "https://maps.library.example/?q=north+house&zoom=12, or #section=loans&view=print",
        "jdbc:hive2://db.library.example:10000/raw;AuthMech=3;ssl=true",
    ):
        assert described(plain) == {"purpose": plain}
    assert described("") is None


@pytest.mark.parametrize(
    "held",
    ["LIB7Q", "LIB-12-3", "LIB_1", "7LIB", "LIBRARYLOANS", "LIB-1234567", "libRary", "LIB-a1"],
)
def test_what_no_short_name_in_capitals_is_written_like_is_masked(held: str) -> None:
    value = {"link": f"{_LINK}key={held}&size=2"}
    assert mask_published(value) == {"link": f"{_LINK}key={REDACTED}&size=2"}


@pytest.mark.parametrize("mapper", [odcs_metadata, odps_product], ids=["odcs", "odps"])
@pytest.mark.parametrize(
    ("entry", "left"),
    [
        ({"headers": {"X-Functions-Key": _WORD, "Accept": "text/csv"}}, {"Accept": "text/csv"}),
        ({"headers": {"X-Functions-Key": _WORD}}, None),
        ({"headers": f"X-Functions-Key: {_WORD}"}, None),
        ({"headers": ["Accept: text/csv", f"X-Functions-Key: {_WORD}"]}, ["Accept: text/csv"]),
        ({"headers": [{"name": "X-Functions-Key", "value": _WORD}]}, None),
        (
            {"headers": [["X-Functions-Key", _WORD], ["Accept", "text/csv"]]},
            [["Accept", "text/csv"]],
        ),
        ({"args": ["load", "--password", _WORD, "--size", "2"]}, ["load", "--size", "2"]),
        ({"args": ["load", "-H", f"X-Functions-Key: {_WORD}"]}, ["load", "-H"]),
        ({"options": [["password", _WORD], ["region", "north"]]}, [["region", "north"]]),
    ],
    ids=str,
)
def test_an_entry_of_a_structured_description_is_read_under_its_name(
    mapper: Any, entry: Dict[str, Any], left: Any, caplog: pytest.LogCaptureFixture
) -> None:
    given = {"description": {"purpose": "Loans", **entry}}
    before = copy.deepcopy(given)
    with caplog.at_level("INFO"):
        found = mapper._description_object(given, {}, {})
    (name,) = entry
    assert found == {"purpose": "Loans", **({} if left is None else {name: left})}
    assert "eft out 1 value" in caplog.text and _WORD not in caplog.text
    assert given == before


@pytest.mark.parametrize("mapper", [odcs_metadata, odps_product], ids=["odcs", "odps"])
def test_ordinary_entries_of_a_structured_description_stay(mapper: Any) -> None:
    described = {
        "purpose": "Loans",
        "headers": {"Accept": "text/csv", "Idempotency-Key": "loan-42"},
        "args": ["--region", "north", "--no-password", "--password-file", "/run/entry"],
        "options": [["pass", "Passed"], ["region", "north"]],
        "columns": [["token", "string"]],
        "unique_keys": [["token", "region"]],
        "steps": ["Count", ["the", "loans"], {"by": "branch"}],
    }
    assert mapper._description_object({"description": described}, {}, {}) == described
