# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``cprint_json`` masks a credential-shaped string without breaking the document."""

from __future__ import annotations

import io
import json
import time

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


def test_a_string_full_of_escaped_quotes_is_masked_in_linear_time():
    # A scan that starts again at each quote it meets, an escaped one inside a string it did not
    # match too, reads the rest of that string every time: quadratic in its length, and a
    # contract value may be as long as its author likes (30,000 quotes took 13 seconds).
    document = json.dumps({"valid": False, "errors": ['"' * 30_000]}, indent=2)

    started = time.perf_counter()
    out = _emit(document)
    elapsed = time.perf_counter() - started

    assert json.loads(out)["errors"] == ['"' * 30_000]
    assert elapsed < 5, elapsed


def test_the_walk_over_the_keys_reads_what_the_expression_it_replaced_read():
    # The first pass was one regular expression over the whole text. It is kept here as the
    # reference that the single walk must agree with, on any document and any spacing.
    import re

    from hypothesis import given, settings
    from hypothesis import strategies as st

    from fluid_build._console import _JSON_STRING_SRC, _mask_credential_values
    from fluid_build.observability.secret_redactor import _REDACTED, is_sensitive_key_name

    pair = re.compile(
        rf"({_JSON_STRING_SRC})(\s*:\s*)({_JSON_STRING_SRC}|-?[0-9][0-9.eE+\-]*|true|false|null)"
    )

    def reference(document: str) -> str:
        def mask(match):
            key, separator, value = match.groups()
            if value != "null" and is_sensitive_key_name(json.loads(key)):
                return f"{key}{separator}{json.dumps(_REDACTED)}"
            return match.group(0)

        return pair.sub(mask, document)

    scalars = st.one_of(
        st.none(), st.booleans(), st.integers(), st.text(max_size=30), st.floats(allow_nan=False)
    )
    keys = st.sampled_from(["password", "name", "token", "api_key", 'a"b', "a\\b", 'x": "y', " "])
    values = st.recursive(
        scalars,
        lambda inner: st.one_of(
            st.lists(inner, max_size=4), st.dictionaries(keys, inner, max_size=4)
        ),
        max_leaves=12,
    )

    @settings(max_examples=300, deadline=None)
    @given(
        values,
        st.sampled_from([None, 1, 2]),
        st.sampled_from([None, (",", ":"), (" , ", " : ")]),
        st.booleans(),
    )
    def check(value, indent, separators, ascii_only):
        document = json.dumps(value, indent=indent, separators=separators, ensure_ascii=ascii_only)
        assert _mask_credential_values(document) == reference(document)

    check()


@pytest.mark.xfail(
    strict=True,
    reason="a key=value value ends at white space, as in every layer, and a string is decoded "
    "before it is masked: its tab, line feed or no-break space is white space, where the "
    "escape (a backslash and a letter) was not",
)
@pytest.mark.parametrize("white_space", ["\t", "\n", " "], ids=["tab", "line feed", "nbsp"])
def test_a_value_that_holds_escaped_white_space_is_masked_whole(white_space):
    document = json.dumps({"product": "loans?pass" + "word=ab" + white_space + "SE" + "CRET"})

    assert "SE" + "CRET" not in _emit(document)


def test_a_credential_key_after_a_string_that_holds_a_quote_and_a_colon_is_masked():
    # The expression the walk replaced lost its place at the closing quote of "a" here, read the
    # next string as a key, and left the value of "password" as it was.
    document = '["a", ": ", 1, {"password": "x"}]'

    parsed = json.loads(_emit(document))

    assert parsed[3]["password"] == "***REDACTED***"


def test_a_document_written_with_its_characters_keeps_them():
    document = json.dumps({"text": "café password=hunter2"}, indent=2, ensure_ascii=False)

    out = _emit(document)

    assert "hunter2" not in out
    assert json.loads(out)["text"].startswith("café ")
    assert "café" in out
