# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Error renderers and ``cprint`` arguments mask registered values and ``key=value`` secrets.

``FluidCLIError.format_for_user``, the actionable-error panel and the plain ``cprint`` of a
non-string argument print through the same console masking as a string. The error objects keep
their raw fields.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

import pytest
from rich.console import Console

from fluid_build import _console
from fluid_build.cli.core import FluidCLIError
from fluid_build.cli.errors import ActionableError, format_actionable_error, print_actionable_error

pytestmark = pytest.mark.unit

HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
KEYED_VALUE = "Hunter2value9"  # pragma: allowlist secret
URL = "postgres://svc:Hunter2value9@db.example.net/app"  # pragma: allowlist secret


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _capture() -> tuple[Console, io.StringIO]:
    buffer = io.StringIO()
    return Console(file=buffer, width=200, force_terminal=False, color_system=None), buffer


def _assert_masked(text: str) -> None:
    assert HELD not in text, text
    assert KEYED_VALUE not in text, text
    assert "REDACTED" in text or "redacted" in text, text


# -- FluidCLIError.format_for_user ------------------------------------------------------------


def _cli_error() -> FluidCLIError:
    return FluidCLIError(
        1,
        "demo_failure",
        f"refused {HELD} and {KEYED}",
        context={"target": URL, "note": f"saw {HELD}"},
        suggestions=[f"retry without {KEYED}", f"drop {HELD}"],
        docs_url="https://example.net/docs/errors",
    )


def test_format_for_user_masks_message_context_and_suggestions(held):
    console, buffer = _capture()
    error = _cli_error()

    error.format_for_user(console)

    text = buffer.getvalue()
    _assert_masked(text)
    assert "refused" in text and "retry without" in text and "target" in text
    assert "https://example.net/docs/errors" in text


def test_format_for_user_keeps_the_raw_fields(held):
    console, _ = _capture()
    error = _cli_error()

    error.format_for_user(console)

    assert HELD in error.message
    assert error.context["target"] == URL
    assert HELD in error.suggestions[1]


def test_format_for_user_without_rich_masks(held, monkeypatch):
    from fluid_build.cli import core

    monkeypatch.setattr(core, "RICH_AVAILABLE", False)
    lines: list[str] = []

    class Plain:
        def print(self, *args, **kwargs):
            lines.append(" ".join(str(a) for a in args))

    _cli_error().format_for_user(Plain())

    _assert_masked("\n".join(lines))


def test_format_for_user_clean_text_is_unchanged():
    console, buffer = _capture()
    error = FluidCLIError(
        1,
        "demo_failure",
        "plain message",
        context={"target": "db.example.net"},
        suggestions=["try again"],
    )

    error.format_for_user(console)

    text = buffer.getvalue()
    assert "❌ plain message" in text
    assert "Details: {'target': 'db.example.net'}" in text
    assert "  • try again" in text


HOSTILE = "a\x1b[2Jb [/] :warning: c\x9b2Jd\x07"
SPELLED = "a\\x1b[2Jb [/] :warning: c\\x9b2Jd\\x07"


def _hostile_error() -> FluidCLIError:
    return FluidCLIError(
        1,
        "demo_failure",
        f"message {HOSTILE}",
        context={"target": f"context {HOSTILE}"},
        suggestions=[f"suggestion {HOSTILE}"],
        docs_url=f"https://example.net/{HOSTILE}",
    )


def _assert_spelled(text: str) -> None:
    assert not [c for c in text if c != "\n" and not c.isprintable()], repr(text)
    for part in ("message ", "context ", "suggestion ", "https://example.net/"):
        assert part + SPELLED in text, text


def test_format_for_user_spells_control_characters():
    console, buffer = _capture()
    _hostile_error().format_for_user(console)
    _assert_spelled(buffer.getvalue())


def test_format_for_user_without_rich_spells_them_too(monkeypatch):
    from fluid_build.cli import core

    monkeypatch.setattr(core, "RICH_AVAILABLE", False)
    lines: list[str] = []

    class Plain:
        def print(self, *args, **kwargs):
            lines.append(" ".join(str(a) for a in args))

    _hostile_error().format_for_user(Plain())
    _assert_spelled("\n".join(lines))


def test_a_control_character_before_a_secret_does_not_keep_it_readable():
    console, buffer = _capture()
    FluidCLIError(1, "demo_failure", f"refused\x1b{KEYED}").format_for_user(console)
    _assert_masked(buffer.getvalue())


def test_format_for_user_keeps_the_lines_of_a_message():
    console, buffer = _capture()
    FluidCLIError(1, "demo_failure", "first\n\tsecond\r\nthird").format_for_user(console)
    assert [line.strip() for line in buffer.getvalue().splitlines()][:2] == ["❌ first", "second"]


# -- ActionableError --------------------------------------------------------------------------


@pytest.mark.parametrize("with_console", [True, False])
def test_an_actionable_error_spells_control_characters(with_console, capsys):
    console, buffer = _capture()
    error = ActionableError(
        f"message {HOSTILE}", fix=f"fix {HOSTILE}", docs_url="https://a.example"
    )
    print_actionable_error(error, console=console if with_console else None)
    text = buffer.getvalue() if with_console else capsys.readouterr().err
    assert "message " + SPELLED in text and "fix " + SPELLED in text
    assert "\x1b" not in text and "\x9b" not in text and "\x07" not in text


def _actionable() -> ActionableError:
    return ActionableError(
        f"cannot use {HELD} with {KEYED}",
        fix=f"remove {KEYED} and {HELD}",
        docs_url="https://example.net/docs/fix",
    )


def test_actionable_plain_text_masks_message_and_fix(held):
    text = format_actionable_error(_actionable())

    _assert_masked(text)
    assert "cannot use" in text and "Fix: remove" in text
    assert "https://example.net/docs/fix" in text


def test_actionable_panel_masks_message_and_fix(held):
    console, buffer = _capture()

    print_actionable_error(_actionable(), console=console)

    text = buffer.getvalue()
    _assert_masked(text)
    assert "cannot use" in text and "Fix:" in text


def test_actionable_plain_stderr_masks(held, capsys):
    print_actionable_error(_actionable(), console=None)

    _assert_masked(capsys.readouterr().err)


def test_actionable_keeps_the_raw_fields(held):
    error = _actionable()

    format_actionable_error(error)

    assert HELD in error.message and HELD in error.fix and HELD in str(error)


def test_actionable_clean_text_is_unchanged():
    error = ActionableError("a clean message", fix="Run the clean step")

    assert format_actionable_error(error) == (
        "❌ ActionableError: a clean message\n   Fix: Run the clean step\n   Code: fluid.error"
    )


# -- cprint arguments -------------------------------------------------------------------------


@pytest.fixture
def printed(monkeypatch):
    console, buffer = _capture()
    monkeypatch.setattr(_console, "console", console)
    return buffer


@pytest.mark.parametrize(
    "make",
    [
        lambda: ValueError(f"bad {HELD} {KEYED}"),
        lambda: {"detail": f"bad {HELD}", "rows": [f"x {KEYED}", 3]},
        lambda: [f"bad {HELD}", {"k": KEYED}],
        lambda: (f"bad {HELD}", KEYED),
        lambda: f"bad {HELD} {KEYED}".encode(),
        lambda: Path(f"/srv/{HELD}/{KEYED}"),
    ],
    ids=["exception", "dict", "list", "tuple", "bytes", "path"],
)
def test_cprint_masks_a_non_string_argument(held, printed, make):
    _console.cprint(make())

    _assert_masked(printed.getvalue())


def test_cprint_masks_end_and_sep(held, printed):
    _console.cprint("a", "b", sep=f" {HELD} ", end=f" {KEYED}\n")

    _assert_masked(printed.getvalue())
    assert "a" in printed.getvalue() and "b" in printed.getvalue()


def test_cprint_masks_end_and_sep_without_a_console(held, monkeypatch):
    monkeypatch.setattr(_console, "console", None)
    stream = io.StringIO()

    _console.cprint("a", "b", sep=f" {HELD} ", end=f" {KEYED}\n", file=stream)

    _assert_masked(stream.getvalue())


def test_cprint_leaves_rich_renderables_alone(printed):
    from rich.table import Table

    table = Table()
    table.add_column("name")
    table.add_row("alpha")

    _console.cprint(table)

    assert "alpha" in printed.getvalue()


def test_cprint_clean_arguments_are_unchanged(printed):
    _console.cprint("a", "b", sep="-", end="!\n")
    _console.cprint({"k": 1})

    assert printed.getvalue() == "a-b!\n{'k': 1}\n"


def test_context_get_masks_a_dict_value(held, printed, monkeypatch):
    from argparse import Namespace

    from fluid_build.cli import context as ctx_module

    monkeypatch.setattr(ctx_module, "_read", lambda: {"section": {"note": f"x {HELD} {KEYED}"}})

    code = ctx_module.run(Namespace(verb="get", key="section"), logging.getLogger("test"))

    assert code == 0
    _assert_masked(printed.getvalue())
