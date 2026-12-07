# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``cprint_json`` masks a credential-shaped string without breaking the document."""

from __future__ import annotations

import io
import json

import pytest

from fluid_build._console import cprint_json

pytestmark = pytest.mark.unit


def _emit(document: str) -> str:
    stream = io.StringIO()
    cprint_json(document, file=stream)
    return stream.getvalue()


@pytest.mark.parametrize(
    "value",
    [
        "password=hunter2",
        'token: "abc def"',
        'api_key=abc"}',  # pragma: allowlist secret
        'secret="abcdef\\"gh" tail',  # pragma: allowlist secret
        "note with password=x\\y and more",  # pragma: allowlist secret
    ],
)
def test_a_credential_shaped_string_is_masked_and_the_document_still_parses(value):
    document = json.dumps({"before": 1, "text": value, "after": [value, 2]}, indent=2)

    out = _emit(document)

    parsed = json.loads(out)  # the closing quotes are still there
    assert parsed["before"] == 1 and parsed["after"][1] == 2
    assert "redacted" in parsed["text"].lower()
    assert "hunter2" not in out


def test_a_document_that_is_not_json_is_still_redacted_as_text():
    out = _emit("name: orders\npassword=hunter2\n")
    assert "hunter2" not in out and "redacted" in out.lower()


def test_a_string_with_nothing_to_mask_is_written_back_as_it_was():
    # ``json.dumps`` escapes each character past ASCII. A string that holds no credential comes
    # back with its escapes, so a consumer that compares bytes sees no change.
    document = json.dumps({"name": "café → stays", "face": "\U0001f600", "n": 1}, indent=2)
    assert "\\u00e9" in document

    assert _emit(document) == document + "\n"


def test_a_masked_string_keeps_the_escapes_of_its_document():
    # The characters of a masked string stay escaped, so an ASCII document stays one and can be
    # written to a stream that cannot encode a character past ASCII.
    document = json.dumps({"text": "café password=hunter2 →"}, indent=2)
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")

    cprint_json(document, file=stream, flush=True)

    out = stream.buffer.getvalue().decode("ascii")
    assert "hunter2" not in out
    text = json.loads(out)["text"]
    assert text.startswith("café ") and text.endswith(" →")


def test_a_document_written_with_its_characters_keeps_them():
    document = json.dumps({"text": "café password=hunter2"}, indent=2, ensure_ascii=False)

    out = _emit(document)

    assert "hunter2" not in out
    assert json.loads(out)["text"].startswith("café ")
    assert "café" in out
