# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How the redactors read text with terminal control sequences, and how a mask finds its way back.

``_terminal_text`` reads a text as a viewer shows it (ansi-regex's sequences, a lone ESC dropped
and the byte after it kept) and as a terminal shows it (vte's: the byte after ESC is part of the
escape, a C0 control inside a CSI is run). A redactor's output on a reading is turned back into
spans of the reading, then of the text as written, by the placeholders it holds.
"""

from __future__ import annotations

import pytest

from fluid_build.observability import _terminal_text as tt
from fluid_build.observability import secret_redactor
from fluid_build.observability.secret_redactor import (
    _holds_terminal_sequence,
    redact_secret_text,
)
from fluid_build.providers.local.util import logging as local_layer
from fluid_build.providers.snowflake.util import logging as snowflake_layer

pytestmark = [pytest.mark.unit]

_P = "***REDACTED***"


def test_only_esc_the_c1_controls_and_an_invisible_character_open_the_readings() -> None:
    for code in range(0x300):
        # U+00AD, the soft hyphen, is the one character below U+0300 that renders as nothing
        expected = code == 0x1B or 0x80 <= code <= 0x9F or code == 0xAD
        assert _holds_terminal_sequence(f"a{chr(code)}b") is expected, hex(code)


def test_a_text_without_esc_or_c1_takes_the_old_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object) -> str:
        raise AssertionError("read a text that holds no sequence")

    monkeypatch.setattr(tt, "redact_through_readings", refuse)

    assert redact_secret_text("password=hunter2-xyz ok") == "password=***REDACTED*** ok"
    assert redact_secret_text("PATH=/usr/bin\x00PASSWORD=" + "hunter2" + "\x07") == (
        "PATH=/usr/bin\x00PASSWORD=***REDACTED***"
    )


@pytest.mark.parametrize(
    ("text", "viewer", "terminal"),
    [
        ("\x1b[31mred\x1b[0m", "red", "red"),
        ("\x9b31mred", "red", "red"),
        # A C0 control inside a CSI is run by a terminal; a strict CSI ends before it.
        ("\x1b[3\n1mx", "[3\n1mx", "\nx"),
        # A byte out of place: a terminal ignores the CSI up to its final byte.
        ("\x1b[1 2mx", "[1 2mx", "x"),
        ("\x1b[31", "[31", ""),
        ("\x1b]8;;https://garden.example\x07link\x1b]8;;\x1b\\", "link", "link"),
        ("\x1b]0;title", "]0;title", ""),
        ("\x1b]0;title\nnext", "]0;title\nnext", "\nnext"),
        ("\x1b]0;title\x1b[1mbold", "]0;titlebold", "bold"),
        ("\x1bPq#0\x1b\\x", "Pq#0\\x", "x"),
        ("\x1bPASSWORD", "PASSWORD", ""),
        ("pass\x1b(Bword", "pass(Bword", "password"),
        ("\x1bcPASS", "cPASS", "PASS"),
        ("\x1b7x\x1b8", "7x8", "x"),
        ("a\x18b\x1ac\x7fd\x00e\x9cf\x07g", "abcdefg", "abcdefg"),
        ("\x90DCS\x9cx", "x", "x"),
        ("\x9d8;;u\x07x", "x", "x"),
        ("\x1b^pm\x1b\\x\x1b_apc\x1b\\y", "xy", "xy"),
        ("t\tn\nv\x0bf\x0cr\r\x1b[0m", "t\tn\nv\x0bf\x0cr\r", "t\tn\nv\x0bf\x0cr\r"),
    ],
)
def test_a_text_reads_as_a_viewer_and_a_terminal_show_it(
    text: str, viewer: str, terminal: str
) -> None:
    shown = {reader: tt._read(text, reader).text for reader in tt._READERS}

    assert shown[tt._VIEWER_RE] == viewer
    assert shown[tt._TERMINAL_RE] == terminal
    for reading in tt.readings(text):
        assert [text[reading.origin(k)] for k in range(len(reading.text))] == list(reading.text)


def test_equal_text_from_other_characters_is_a_second_reading() -> None:
    # The viewer keeps the letters after two lone ESCs and drops the PM (BEL is payload to it,
    # ST ends it); the terminal eats those letters and ends the PM at BEL, so ``cd`` comes from
    # the PM's tail. Each reading must keep its own map, or one ``cd`` goes unmasked.
    text = "\x1bc\x1bd\x1b^ab\x07cd\x1b\\"

    viewer, terminal, _strip_ansi = tt.readings(text)

    assert viewer.text == terminal.text == "cd"
    assert [viewer.origin(k) for k in range(2)] == [1, 3]
    assert [terminal.origin(k) for k in range(2)] == [9, 10]


def test_a_span_comes_back_as_one_piece_a_run() -> None:
    reading = tt.readings("ab\x1b[0mcd\x1b]8;;u\x07ef")[0]

    assert reading.text == "abcdef"
    assert reading.pieces(1, 5) == [(1, 2), (6, 8), (15, 16)]
    assert reading.pieces(0, 6) == [(0, 2), (6, 8), (15, 17)]
    assert reading.pieces(2, 2) == []


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("\x1bPpassword=x", "password=x"),
        ("PASS\x1b]RWORD", "PASSWORD"),
        ("\x1b]P0a1b2c3x", "x"),
        ("a\x1b7b\x1bXc", "ab\x1bXc"),
        ("\x1b[31mred\x1b]8;;u\x07l\x1bPq\x1b\\e", "redle"),
    ],
)
def test_strip_ansi_reads_as_ansi_regex_removes(text: str, shown: str) -> None:
    assert tt._read(text, tt._STRIP_ANSI_RE).text == shown


def test_each_shown_character_knows_where_it_came_from() -> None:
    # The terminal reading: the line feed run inside the CSI stays, from index 11.
    reading = tt._read("ab\x1b[0mcd\x1b[3\n1mef", tt._TERMINAL_RE)

    assert reading.text == "abcd\nef"
    assert [reading.origin(k) for k in range(len(reading.text))] == [0, 1, 6, 7, 11, 14, 15]
    assert reading.starts == [0, 2, 4, 5] and reading.origins == [0, 6, 11, 14]


def test_the_text_before_a_place_is_read_as_shown() -> None:
    text = "pass\x1b[0mword=%s"
    (reading,) = tt.readings(text)

    assert reading.before(text.index("%"), 64) == "password="
    assert reading.before(text.index("%"), 4) == "ord="
    assert reading.before(text.index("w"), 64) == "pass"
    assert reading.before(text.index("\x1b"), 64) == "pass"
    assert reading.before(0, 64) == ""


class TestMaskedSpans:
    def test_one_way_to_fit(self) -> None:
        before = "a=1 password=hunter2 ok"
        after = f"a=1 password={_P} ok"

        assert tt.masked_spans(before, after, _P) == ([(13, 20)], [(13, 20)])

    def test_an_added_placeholder_is_an_empty_span(self) -> None:
        assert tt.masked_spans("password= ok", f"password={_P} ok", _P) == ([(9, 9)], [(9, 9)])

    def test_the_placeholder_letters_inside_a_value_are_not_kept(self) -> None:
        before = "x=abREDACTEDcd y"

        assert tt.masked_spans(before, f"x={_P} y", _P) == ([(2, 14)], [(2, 14)])

    def test_a_kept_run_that_fits_twice_masks_every_place_it_may_not_be(self) -> None:
        before = "xAAyAAz"

        may, sure = tt.masked_spans(before, f"{_P}AA{_P}", _P)

        assert may == [(0, 7)]
        assert sure == [(0, 1), (6, 7)]

    def test_overlapping_placeholders_fall_back_to_the_changed_region(self) -> None:
        before = "***REDACTEDsecret1"

        may, sure = tt.masked_spans(before, f"***REDACTED{_P}", _P)

        assert may == [(0, len(before))]
        assert sure == []

    def test_an_output_that_does_not_fit_falls_back_to_the_changed_region(self) -> None:
        assert tt.masked_spans("abc", f"xyz{_P}", _P) == ([(0, 3)], [])

    def test_no_change_is_no_span(self) -> None:
        assert tt.masked_spans("same", "same", _P) == ([], [])


class TestRedactThroughReadings:
    @staticmethod
    def _core(text: str) -> str:
        return text.replace("SECRET", "<x>")

    def test_a_secret_split_by_a_sequence_is_masked_piece_by_piece(self) -> None:
        shown = tt.redact_through_readings("S\x1b[0mECRET!", self._core, "<x>")

        assert shown == "<x>\x1b[0m<x>!"

    def test_text_with_no_secret_comes_back_as_it_was(self) -> None:
        text = "\x1b[1mok\x1b[0m \x9b0m"

        assert tt.redact_through_readings(text, self._core, "<x>") == text

    def test_what_the_raw_text_masks_comes_back_as_the_core_wrote_it(self) -> None:
        text = "\x1b[1m SECRET \x1b[0m"

        assert tt.redact_through_readings(text, self._core, "<x>") == "\x1b[1m <x> \x1b[0m"


def test_the_letter_after_a_lone_esc_is_masked_with_the_value() -> None:
    # A viewer reads ``cS3cr3t...`` and a terminal ``S3cr3t...`` (``ESC c`` is one escape): the
    # letter goes with the value, and the ESC stays as written.
    text = "pass\x1b[0mword=\x1bcS3cr3tValue1"

    assert redact_secret_text(text) == f"pass\x1b[0mword=\x1b{_P}"


# Secret-bearing lines for every rule the passes run. Built from parts so no credential-shaped
# literal sits in the source.
_SAMPLES = (
    "password=" + "hunter2" + "-xyz and token: " + "abc" + "123def",
    "Authorization: Bearer " + "abc.def" + "-ghi_jkl",
    "postgres://reader:" + "pw" + "-1234@db.library.example/app",
    "https://" + "ghp" + "_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6@github.com/org/repo",
    "jdbc:oracle:thin:scott/" + "tiger" + "9@db:1521/svc",
    "key " + "sk" + "-" + "abcdefghijklmnopqrstuvwxyz0123" + " and " + "AKIA" + "ABCDEFGHIJKLMNOP",
    'sasl.jaas.config="org.Plain required username=u password=' + "pw" + '-123;"',
    "-----BEGIN " + "PRIVATE KEY-----\nMIIB" + "abc\n-----END " + "PRIVATE KEY-----",
    "id " + ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJ4In0", "c2lnbmF0dXJl")) + " done",
)
_PASSES = (
    ("global", lambda text: secret_redactor._redact_secret_text(text, extra_secrets=()), _P),
    ("snowflake", snowflake_layer._redact_string, "[REDACTED]"),
    ("local", local_layer._redact_string, "[REDACTED]"),
)


@pytest.mark.parametrize(("layer", "core", "placeholder"), _PASSES, ids=[p[0] for p in _PASSES])
@pytest.mark.parametrize("sample", _SAMPLES)
def test_a_pass_only_ever_replaces_spans_with_its_placeholder(
    layer: str, core: object, placeholder: str, sample: str
) -> None:
    """What the span recovery relies on: a pass writes its placeholder and copies the rest.

    A rule that wrote anything else (a partial mask, another marker) would leave the recovery
    to its fallback, which masks the whole changed region.
    """
    assert callable(core)
    masked = core(sample)
    if masked == sample:
        return
    may, sure = tt.masked_spans(sample, masked, placeholder)

    assert may == sure, f"{layer} output does not read as spans replaced by its placeholder"
    rebuilt, at = [], 0
    for start, end in may:
        rebuilt += [sample[at:start], placeholder]
        at = end
    assert "".join(rebuilt) + sample[at:] == masked
