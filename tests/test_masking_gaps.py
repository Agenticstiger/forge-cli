# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The structured masker, the log template mask and the access-log filter cover their edges.

A string under a credential-named key is masked by the key, a log template is masked between its
placeholders, an access-log query is read by its decoded parameter names, a status report keeps a
declared id only when it is a plain identifier, a registered value is masked before an error body
is cut, and a namedtuple in a log context keeps its type.
"""

from __future__ import annotations

import collections
import json
import logging
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
PLAIN = "plainvalue123"  # pragma: allowlist secret
KEYED_VALUE = "Hunter2value9"  # pragma: allowlist secret
MARKER = "***REDACTED***"


@pytest.fixture(autouse=True)
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


# -- 1: a string under a credential-named key ---------------------------------------------


def _maskers():
    from fluid_build.util.masked_values import mask_emitted, mask_printed, mask_stored

    return [mask_printed, mask_stored, mask_emitted]


@pytest.mark.parametrize("index", [0, 1, 2], ids=["printed", "stored", "emitted"])
def test_a_string_under_a_credential_key_is_masked_by_the_key(index):
    mask = _maskers()[index]

    masked = mask({"password": PLAIN, "api_key": PLAIN, "note": "plain note"})

    assert PLAIN not in json.dumps(masked)
    assert masked["note"] == "plain note"
    assert masked["password"] != PLAIN and masked["api_key"] != PLAIN


def test_values_that_are_not_strings_under_a_credential_key_are_kept():
    from fluid_build.util.masked_values import mask_emitted

    document = {
        "password_required": True,
        "token_count": 3,
        "token": None,
        "secret": "",
        "auth_mode": "oidc",
        "author": "A. Writer",
        "id": "plain-id",
    }

    assert mask_emitted(document) == document


def test_a_mapping_or_list_under_a_credential_key_is_walked():
    from fluid_build.util.masked_values import mask_emitted

    masked = mask_emitted(
        {"credentials": [{"password": PLAIN, "user": "svc"}], "secrets": {"api_key": PLAIN}}
    )

    text = json.dumps(masked)
    assert PLAIN not in text
    assert masked["credentials"][0]["user"] == "svc"


def test_a_key_that_names_a_thing_keeps_its_value():
    from fluid_build.util.masked_values import mask_emitted

    document = {
        "key": "raw/orders/part-0001.parquet",
        "keyspace": "orders",
        "description": "plain note",
        "token_type": "bearer",
        "secret_name": "db_pass",  # pragma: allowlist secret
        "authKind": "shared-token",
        "password_file": "/run/secrets/db",
    }

    assert mask_emitted(document) == document


@pytest.mark.parametrize("key", ["secret", "client_secret", "apiKey", "private_key", "token"])
def test_a_key_that_names_a_credential_masks_its_value(key):
    from fluid_build.util.masked_values import mask_emitted

    assert mask_emitted({key: PLAIN}) == {key: MARKER}


# -- 2: a log template mask keeps the placeholders ----------------------------------------


def _record(msg, args):
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, None)


def test_a_template_with_a_consumed_placeholder_is_masked_between_the_placeholders():
    from fluid_build.observability.secret_redactor import SecretRedactingFilter

    first = _record(f"token=%s and {HELD}", ("kept",))
    second = _record(f"password=%s url=https://u:{KEYED_VALUE}@h.example.net/x", ("kept",))
    for record in (first, second):
        SecretRedactingFilter().filter(record)

    assert HELD not in first.getMessage()
    assert KEYED_VALUE not in second.getMessage()
    assert "and" in first.getMessage() and "url=" in second.getMessage()
    assert "%s" in first.msg and "%s" in second.msg


def test_a_clean_template_is_unchanged_by_the_filter():
    from fluid_build.observability.secret_redactor import SecretRedactingFilter

    record = _record("rows %d of %s (%%)", (3, "orders"))
    SecretRedactingFilter().filter(record)

    assert record.getMessage() == "rows 3 of orders (%)"
    assert record.msg == "rows %d of %s (%%)"


# -- 3: the access-log filter -------------------------------------------------------------


def _access(path, *, args=None):
    from fluid_build._mcp_http import _AccessPathFilter

    record = _record(
        '%s - "%s %s HTTP/%s" %d',
        args if args is not None else ("127.0.0.1:5000", "GET", path, "1.1", 200),
    )
    _AccessPathFilter().filter(record)
    return record.getMessage()


@pytest.mark.parametrize(
    "query",
    [
        f"access%5Ftoken={PLAIN}&page=2",
        f"api%2Dkey={PLAIN}&page=2",
        f"page=1&Access%5FToken={PLAIN}&limit=5",
    ],
    ids=["underscore", "dash", "mixed"],
)
def test_access_log_reads_percent_encoded_parameter_names(query):
    text = _access(f"/mcp?{query}")

    assert PLAIN not in text
    assert "/mcp?" in text
    assert "limit=5" in text or "page=2" in text


def test_access_log_masks_a_value_that_holds_an_unencoded_ampersand():
    text = _access("/mcp?api_key=abc&def&page=2")

    assert "def" not in text
    assert "page=2" in text


def test_access_log_masks_a_registered_value_that_holds_an_ampersand(monkeypatch):
    from fluid_build.observability import secret_redactor as redactor

    held_amp = "held&value_k7Qx2m"
    assert redactor.register_secret(held_amp)

    text = _access(f"/mcp?q={held_amp}&page=2")

    assert "value_k7Qx2m" not in text
    assert "page=2" in text


class _Path:
    def __str__(self) -> str:
        return f"/mcp?token={PLAIN} {HELD}"


@pytest.mark.parametrize(
    ("template", "args"),
    [
        ("%s %s via %s", ("127.0.0.1", f"GET /mcp?token={PLAIN}", HELD)[:2]),
        ('%s - "%s %s HTTP/%s" %d', ("127.0.0.1", "GET", _Path(), "1.1", 200)),
    ],
    ids=["short tuple", "non-text path"],
)
def test_access_log_masks_the_rendered_message_for_another_args_shape(template, args):
    from fluid_build._mcp_http import _AccessPathFilter

    record = _record(template.replace("%s via %s", f"%s via {HELD}"), args)
    _AccessPathFilter().filter(record)

    text = record.getMessage()
    assert HELD not in text and PLAIN not in text
    assert not record.args


def test_access_log_masks_a_mapping_of_args():
    from fluid_build._mcp_http import _AccessPathFilter

    record = _record("GET %(path)s", ({"path": f"/mcp?note={HELD}"},))
    _AccessPathFilter().filter(record)

    assert HELD not in record.getMessage()


def test_access_log_keeps_a_clean_line():
    assert _access("/health") == '127.0.0.1:5000 - "GET /health HTTP/1.1" 200'
    assert _access("/mcp?page=2") == '127.0.0.1:5000 - "GET /mcp?page=2 HTTP/1.1" 200'


# -- 4: the declared id in a status report ------------------------------------------------


def test_status_json_masks_a_declared_id_that_holds_a_registered_value(tmp_path, capsys):
    from fluid_build.observability.secret_redactor import register_secret
    from tests.cli.test_dmm_status import ReadOnlyProvider, _contract, _run

    # Ids are written in lower case by the report.
    lowered = "held_value_zz9q"  # pragma: allowlist secret
    assert register_secret(lowered)
    _contract(tmp_path, f"acme.orders:{lowered}", "first.fluid.yaml")
    _contract(tmp_path, "acme.orders", "second.fluid.yaml")

    _, out, _ = _run([str(tmp_path), "--format", "json"], ReadOnlyProvider([]), capsys)

    assert lowered not in out
    assert "acme.orders" in {row["product_id"] for row in json.loads(out)["products"]}


# -- 5: an error body is masked before it is cut ------------------------------------------


def test_marketplace_error_body_is_masked_before_it_is_cut():
    from fluid_build.cli import marketplace

    body = "x" * 195 + HELD + " tail"
    exc = SimpleNamespace(response=SimpleNamespace(status_code=500, text=body))

    text = marketplace._format_marketplace_error(exc)

    assert "held_" not in text
    assert text.startswith("Marketplace API returned HTTP 500")


def test_marketplace_error_body_clean_text_is_cut_as_before():
    from fluid_build.cli import marketplace

    exc = SimpleNamespace(response=SimpleNamespace(status_code=404, text="y" * 300))

    assert marketplace._format_marketplace_error(exc).endswith("y" * 200)


# -- 6: a namedtuple in a log context -----------------------------------------------------


def test_log_context_keeps_a_namedtuple_a_namedtuple():
    from fluid_build.cli.security import ProductionLogger

    Point = collections.namedtuple("Point", ["name", "note"])
    logger = ProductionLogger(logging.getLogger("t"))

    cleaned = logger._sanitize_value(Point("orders", f"saw {HELD}"))

    assert isinstance(cleaned, Point)
    assert cleaned.name == "orders"
    assert HELD not in cleaned.note
    assert logger._sanitize_value(("a", "b")) == ("a", "b")
    assert logger._sanitize_value(["a", HELD]) == ["a", MARKER]
