# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A field that spans lines is redacted before it is indented.

Every printer that writes a label in front of an error field starts each line after a line break
with a margin, so contract text cannot start a line that looks like the next label. The field is
redacted before the margin goes in, so a secret written across a line break (a key in PEM form,
say), or a key and its value on two lines, is masked as one.
"""

from __future__ import annotations

import re

import pytest

from fluid_build._errors import FluidUserError

pytestmark = pytest.mark.unit

#: A registered value that spans a line break, the shape of one line of a PEM key.
SPANNING = "COL_Zq9vLx2mWp\nKt7rBn4sHy_END"  # pragma: allowlist secret
#: The same value with the margin a printer would put after the break already in it.
SPANNING_AT_MARGIN = "COL_Zq9vLx2mWp\n     Kt7rBn4sHy_END"  # pragma: allowlist secret
#: What a reader must never see of the spanning values.
PIECES = ("Zq9vLx2mWp", "Kt7rBn4sHy_END")

#: A key with its value after a blank line: the pattern layer reads it as one value.
KEYWORD = "token=\n \nHunter2value9"  # pragma: allowlist secret
KEYWORD_VALUE = "Hunter2value9"


@pytest.fixture
def registered(monkeypatch):
    """``register_secret``, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    return redactor.register_secret


def _error(**fields):
    base = {"what": "refused", "why": "w", "fix": "f", "doc": "d"}
    base.update(fields)
    return FluidUserError(**base)


def _build_output(capsys, error) -> str:
    from fluid_build.build_runners.base import _print_typed_error

    _print_typed_error(error)
    return capsys.readouterr().out


def _check_row_output(capsys, error) -> str:
    from fluid_build.cli.secrets import _print_check_row

    _print_check_row(
        {
            "ok": False,
            "pointer": "exposes[0]",
            "reference": "env://TOKEN",
            "what": error.what,
            "why": error.why,
            "fix": error.fix,
        }
    )
    return capsys.readouterr().out


#: Each way an error field is written behind a label, as a function of the error and capsys.
PRINTERS = {
    "build output": _build_output,
    "secrets check row": _check_row_output,
    "plain render": lambda capsys, error: error._render_plain(),
    "panel render": lambda capsys, error: error.render(color=False),
    "detail": lambda capsys, error: error.detail(),
}
FIELDS = ("what", "why", "fix")


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("printer", PRINTERS)
@pytest.mark.parametrize("secret", [SPANNING, SPANNING_AT_MARGIN], ids=["plain", "at the margin"])
def test_a_registered_secret_that_spans_lines_is_not_split_by_the_margin(
    registered, capsys, printer, field, secret
):
    registered(secret)
    error = _error(**{field: f"refused: {secret} is not allowed"})

    shown = PRINTERS[printer](capsys, error)

    assert not any(piece in shown for piece in PIECES), shown
    assert "REDACTED" in shown


@pytest.mark.parametrize(
    "registered_as", ["\n", "\r\n"], ids=["registered with LF", "registered with CRLF"]
)
@pytest.mark.parametrize("printer", PRINTERS)
def test_a_registered_secret_is_masked_in_a_field_that_ends_its_lines_with_crlf(
    registered, capsys, printer, registered_as
):
    # The value is registered with the line ending it was read with; the field may use the other.
    registered(SPANNING.replace("\n", registered_as))
    error = _error(why=f"refused: {SPANNING.replace(chr(10), chr(13) + chr(10))} is not allowed")

    shown = PRINTERS[printer](capsys, error)

    assert not any(piece in shown for piece in PIECES), shown


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("printer", PRINTERS)
def test_a_keyword_value_after_a_blank_line_is_not_split_by_the_margin(capsys, printer, field):
    error = _error(**{field: f"refused: {KEYWORD} is not allowed"})

    shown = PRINTERS[printer](capsys, error)

    assert KEYWORD_VALUE not in shown, shown


@pytest.mark.parametrize("printer", PRINTERS)
def test_a_field_with_a_line_break_and_no_secret_keeps_its_text_under_the_margin(capsys, printer):
    error = _error(why="the region is not allowed\nit was read from the contract")

    shown = PRINTERS[printer](capsys, error)

    assert "the region is not allowed" in shown
    assert "it was read from the contract" in shown
    assert "REDACTED" not in shown


@pytest.mark.parametrize("printer", ["build output", "plain render", "detail"])
def test_a_field_cannot_end_in_an_empty_line_or_hold_a_blank_one(capsys, printer):
    # A trailing line break leaves an empty last line with no margin, and a run of line breaks
    # leaves blank lines that set a block apart: text written after the field, or inside it,
    # would sit where a label does.
    error = _error(why="first\n\n\nsecond line\n")

    lines = PRINTERS[printer](capsys, error).splitlines()

    assert not [line for line in lines if not line.strip()], lines  # no blank, no margin only
    (second,) = [line for line in lines if "second line" in line]
    assert second.startswith("    "), second
    assert all("first" not in line or "second" not in line for line in lines)
