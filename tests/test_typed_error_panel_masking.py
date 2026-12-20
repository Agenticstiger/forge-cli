# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A value the process holds as a secret is masked in the error panel.

``FluidUserError.render`` returns the panel the command line writes to stderr, and the check of
``fluid import --check`` writes it too. Each field is masked with the redactor the console uses
before the panel lays it out, so a caller that writes the text as it is needs no redaction of
its own, and a field the panel wraps over rows or pads is masked as one value.
"""

from __future__ import annotations

import pytest

from fluid_build._errors import FluidUserError

pytestmark = pytest.mark.unit

#: A value of a kind the registry masks by what it is, not by the key it follows.
HELD = "COL_Zq9vLx2mWp_held_value"
FIELDS = ("what", "why", "fix", "doc", "where")


@pytest.fixture
def held_values(monkeypatch):
    """``register_secret``, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    return redactor.register_secret


@pytest.fixture
def held(held_values):
    """``HELD`` registered."""
    assert held_values(HELD)


def _error(field: str, **fields) -> FluidUserError:
    base = {"what": "refused", "why": "w", "fix": "f", "doc": "d"}
    base[field] = f"the value {HELD} was refused"
    base.update(fields)
    return FluidUserError(**base)


@pytest.mark.parametrize("color", [True, False], ids=["panel", "plain"])
@pytest.mark.parametrize("field", FIELDS)
def test_the_rendered_panel_masks_a_held_value_in_a_field(held, field, color):
    shown = _error(field).render(color=color)

    assert HELD not in shown, shown
    assert "REDACTED" in shown


def test_a_field_without_a_held_value_renders_unchanged(held):
    error = FluidUserError(
        what="refused", why="the region is not allowed", fix="Pick one.", doc="d"
    )

    shown = error.render(color=False)

    assert "the region is not allowed" in shown and "Pick one." in shown
    assert "REDACTED" not in shown


@pytest.mark.parametrize("field", FIELDS)
def test_the_command_line_writes_a_masked_panel_to_stderr(held, monkeypatch, capsys, field):
    from fluid_build.cli import ProductionCLI, main

    def refuse(*_args, **_kwargs):
        raise _error(field)

    monkeypatch.setattr(ProductionCLI, "_execute_command", refuse)

    assert main(["--no-color", "validate", "contract.fluid.yaml"]) == 1

    captured = capsys.readouterr()
    assert HELD not in captured.err + captured.out, captured.err
    assert "REDACTED" in captured.err


@pytest.mark.parametrize("field", FIELDS)
def test_the_drift_report_masks_a_held_value_in_the_refusal_it_writes(held, field):
    from fluid_build.cli.import_workflow import _drift

    text, to_stderr = _drift.render_error(_error(field), "text", color=False)

    assert to_stderr
    assert HELD not in text, text
    assert "REDACTED" in text


#: A held value longer than a row of the panel, and one with a space in it that the panel may wrap
#: between its words.
LONG = "COL_" + "Zq9vLx2mWp" * 12
SPACED = "sp ace secret value zz"


@pytest.mark.parametrize("color", [True, False], ids=["panel", "plain"])
@pytest.mark.parametrize("value", [LONG, SPACED], ids=["longer than a row", "with spaces"])
def test_a_held_value_that_the_panel_would_wrap_is_masked_as_one_value(held_values, value, color):
    held_values(value)
    error = FluidUserError(what="refused", why=f"{'x' * 70} {value} was refused", fix="f", doc="d")

    shown = error.render(color=color)

    assert value not in shown
    assert not any(piece in shown for piece in value.split() if len(piece) > 8), shown
    assert "REDACTED" in shown


@pytest.mark.parametrize("color", [True, False], ids=["panel", "plain"])
def test_a_key_value_secret_that_the_panel_would_wrap_loses_its_tail(color):
    tail = "Ab3dE" * 26
    error = FluidUserError(what="refused", why=f"bad password={tail} here", fix="f", doc="d")

    shown = error.render(color=color)

    assert "3dEAb3dE" not in shown, shown


@pytest.mark.parametrize(
    "ending", ["set password=", "the token:", "use api_key=", "sent Authorization: Bearer"]
)
def test_a_field_that_ends_with_a_key_leaves_the_border_of_the_panel_alone(ending):
    # A key with nothing after it is masked as the field is, before it is laid out; the padding of
    # the row, which separates the key from the right border, is never read as its value, so
    # every row keeps the width of the panel.
    error = FluidUserError(
        what="refused", why=ending, fix="Rotate the credential and retry.", doc="d"
    )

    rows = error.render(color=False).splitlines()

    assert {len(row) for row in rows} == {100}, [len(row) for row in rows]
    assert all(row.endswith(("│", "╮", "╯")) for row in rows), rows


@pytest.mark.parametrize("field", FIELDS)
def test_the_plain_fallback_masks_a_held_value_in_a_field(held, field):
    shown = _error(field)._render_plain()

    assert HELD not in shown, shown
    assert "REDACTED" in shown
