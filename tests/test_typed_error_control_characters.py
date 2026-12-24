# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A typed error shows contract text with its control characters spelled, never sent.

``FluidUserError`` quotes contract text (an expose id, a region, a value), and ``fluid
generate iac`` runs no schema check, so that text can hold an escape sequence, a bidi
control or a line break. ``render``, ``_render_plain`` and ``detail`` spell each character
that is not printable as ``repr`` writes it (the rule of ``fluid_build.util.excerpt``). A line
break inside a field stays a line break, with every line after the first indented under its
label, so the text cannot start a line at the margin or pose as another label. Text with a
character to spell is redacted first: a spelled ``\\x1b`` ends in a word character and would
hide the key of ``password=...`` from a redactor that reads the text afterwards. Plain text
prints exactly as before, and ``as_json`` keeps every value as data.
"""

from __future__ import annotations

import json
import unicodedata
from typing import Dict

import pytest

from fluid_build._errors import ConnectivityProbeError, FluidUserError

pytestmark = pytest.mark.unit

#: An OSC title, a bell, a screen clear, a bidi override, a line separator, a C1 CSI, DEL and a
#: carriage return: each moves the terminal or the text when sent as written.
HOSTILE = "orders\x1b]0;owned\x07\x1b[2J‮ \x9b31m\x7f\r"
SPELLED = "orders\\x1b]0;owned\\x07\\x1b[2J\\u202e\\u2028\\x9b31m\\x7f\\r"

_FIELDS = ("what", "where", "why", "fix", "doc")


#: The fields of a refusal that quotes nothing; a test replaces one with the text it checks.
_FIELD_DEFAULTS: Dict[str, str] = {
    "what": "placement refused",
    "why": "the policy allows eu-west-1 only.",
    "fix": "Set binding.location.region.",
    "doc": "https://agenticstiger.github.io/forge_docs/concepts/sovereignty.html",
    "where": "contract.fluid.yaml:12:5",
}


def _error(**fields: str) -> FluidUserError:
    return FluidUserError(code="SovereigntyViolationError", **{**_FIELD_DEFAULTS, **fields})


def _sent_controls(text: str) -> set:
    """The characters of ``text`` a terminal would act on: every one that is not printable,
    except the line feeds a renderer writes itself."""
    return {c for c in text if c != "\n" and not c.isprintable()}


# ── every field, every method ────────────────────────────────────────────


_SHOW = {
    "render": lambda e: e.render(color=False),
    "render_plain": lambda e: e._render_plain(),
    "detail": lambda e: e.detail(),
}


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("method", sorted(_SHOW))
def test_no_control_character_of_a_field_reaches_the_output(method, field):
    if (method, field) == ("detail", "doc"):
        pytest.skip("detail() does not show the doc link")
    out = _SHOW[method](_error(**{field: HOSTILE}))
    assert _sent_controls(out) == set()
    assert SPELLED in out, "the value stays readable: spelled, not dropped"


@pytest.mark.parametrize("field", _FIELDS)
def test_a_colored_render_sends_no_control_sequence_of_a_field(field):
    out = _error(**{field: HOSTILE}).render(color=True)
    for raw in ("\x1b]0;owned", "\x07", "\x1b[2J", "‮", " ", "\x9b", "\x7f", "\r"):
        assert raw not in out, repr(raw)
    assert SPELLED in out


def test_c1_and_bidi_controls_are_spelled_and_not_only_the_c0_range():
    out = _error(why="a\x85b‏c⁦d⁩e").render(color=False)
    assert "a\\x85b\\u200fc\\u2066d\\u2069e" in out
    assert not any(unicodedata.category(c) in ("Cc", "Cf") for c in out if c != "\n")


# ── a line break stays one, and cannot pose as another label ──────────────

_FORGED = "the region is wrong\nfix  run the clean-up script"


def test_render_indents_the_lines_after_a_line_break_under_the_label():
    lines = _error(why=_FORGED).render(color=False).splitlines()
    assert any(line.startswith("│ why  the region is wrong") for line in lines)
    assert any(line.startswith("│      fix  run the clean-up script") for line in lines)
    fix_lines = [line for line in lines if line.startswith("│ fix  ")]
    assert len(fix_lines) == 1 and fix_lines[0].startswith("│ fix  Set binding.location.region.")


def test_render_plain_indents_the_lines_after_a_line_break_under_the_label():
    lines = _error(why=_FORGED)._render_plain().splitlines()
    assert "  why  the region is wrong" in lines
    assert "       fix  run the clean-up script" in lines
    assert [line for line in lines if line.startswith("  fix  ")] == [
        "  fix  Set binding.location.region."
    ]


def test_detail_indents_the_lines_after_a_line_break_under_the_label():
    lines = _error(why="the region is wrong\n  fix: run the clean-up script").detail().splitlines()
    assert "  why: the region is wrong" in lines
    assert "      fix: run the clean-up script" in lines
    assert [line for line in lines if line.startswith("  fix:")] == [
        "  fix: Set binding.location.region."
    ]


def test_a_line_break_in_what_moves_it_to_the_body_and_indents_the_rest():
    out = _error(what="placement refused\nwhy  forged").render(color=False)
    assert "✗ SovereigntyViolationError" in out
    lines = out.splitlines()
    assert any(line.startswith("│ placement refused") for line in lines)
    assert any(line.startswith("│      why  forged") for line in lines)


def test_a_carriage_return_is_spelled_and_a_crlf_is_one_line_break():
    out = _error(why="one\r\ntwo\rthree")._render_plain().splitlines()
    assert "  why  one" in out
    assert "       two\\rthree" in out


def test_a_cause_chain_still_reads_as_two_lines():
    err = ConnectivityProbeError(
        what="could not reach the source",
        why="could not connect to the host\ncaused by: OSError: connection refused",
        fix="Check the host.",
        doc="https://agenticstiger.github.io/forge_docs/",
    )
    lines = err._render_plain().splitlines()
    assert "  why  could not connect to the host" in lines
    assert "       caused by: OSError: connection refused" in lines


# ── redacted before it is spelled ──────────────────────────────────────────


@pytest.mark.parametrize("method", sorted(_SHOW))
def test_a_secret_after_a_control_character_is_masked_before_the_character_is_spelled(method):
    from fluid_build.observability.secret_redactor import redact_secret_text

    out = _SHOW[method](_error(why="connect failed:\x1bpassword=hunter2 for the warehouse"))
    assert "hunter2" not in out
    assert "hunter2" not in redact_secret_text(out)
    assert "\\x1b" in out


# ── plain text prints exactly as before ──────────────────────────────────────

_PLAIN_RENDER = (
    "╭───────────────────────────── ✗ placement refused for expose orders ──────────────────────────────╮\n"
    "│ in   contract.fluid.yaml:12:5                                                                    │\n"
    "│ why  the policy allows eu-west-1 only; the binding names us-east-1.                              │\n"
    "│ fix  Set binding.location.region to eu-west-1, or change the policy.                             │\n"
    "│ doc  https://agenticstiger.github.io/forge_docs/concepts/sovereignty.html                        │\n"
    "╰──────────────────────────────────────────────────────────────────────────────────────────────────╯\n"
)


def _plain_error() -> FluidUserError:
    return FluidUserError(
        what="placement refused for expose orders",
        why="the policy allows eu-west-1 only; the binding names us-east-1.",
        fix="Set binding.location.region to eu-west-1, or change the policy.",
        doc="https://agenticstiger.github.io/forge_docs/concepts/sovereignty.html",
        where="contract.fluid.yaml:12:5",
        code="SovereigntyViolationError",
    )


def test_plain_text_renders_byte_for_byte_as_before():
    err = _plain_error()
    assert err.render(color=False) == _PLAIN_RENDER
    assert err._render_plain() == (
        "✗ placement refused for expose orders\n"
        "  in   contract.fluid.yaml:12:5\n"
        "  why  the policy allows eu-west-1 only; the binding names us-east-1.\n"
        "  fix  Set binding.location.region to eu-west-1, or change the policy.\n"
        "  doc  https://agenticstiger.github.io/forge_docs/concepts/sovereignty.html"
    )
    assert err.detail() == (
        "placement refused for expose orders\n"
        "  in: contract.fluid.yaml:12:5\n"
        "  why: the policy allows eu-west-1 only; the binding names us-east-1.\n"
        "  fix: Set binding.location.region to eu-west-1, or change the policy.\n"
        "  code: SovereigntyViolationError"
    )


def test_a_long_plain_what_still_moves_to_the_body_whole():
    out = FluidUserError(what="x" * 120, why="w", fix="f", doc="d").render(color=False)
    assert out == (
        "╭──────────────────────────────────────── ✗ FluidUserError ────────────────────────────────────────╮\n"
        "│ " + "x" * 96 + " │\n"
        "│ " + "x" * 24 + " " * 73 + "│\n"
        "│ why  w" + " " * 91 + "│\n"
        "│ fix  f" + " " * 91 + "│\n"
        "│ doc  d" + " " * 91 + "│\n"
        "╰" + "─" * 98 + "╯\n"
    )


def test_printable_text_beyond_ascii_is_kept_as_written():
    out = _error(why="Région Zürich, 東京 and ✓ stay as they are")._render_plain()
    assert "  why  Région Zürich, 東京 and ✓ stay as they are" in out


# ── JSON keeps the values as data ────────────────────────────────────────────


def test_as_json_keeps_every_value_and_escapes_it():
    err = _error(**{field: HOSTILE for field in _FIELDS})
    text = err.as_json()
    assert text.isascii() and _sent_controls(text) == set()
    data = json.loads(text)
    assert all(data[field] == HOSTILE for field in _FIELDS)


# ── a refusal that quotes contract text, behind the schema's own ───────────


def test_generate_iac_prints_a_sovereignty_refusal_with_its_controls_spelled(
    tmp_path, capsys, monkeypatch
):
    import yaml

    from fluid_build.cli import main

    monkeypatch.setenv("DATABRICKS_HOST", "https://dbc-1.cloud.databricks.com")
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh1")
    monkeypatch.setattr(
        "fluid_build.cli.plan._gate_contract_for_plan_or_apply", lambda *_a, **_k: None
    )
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.club.members",
        "name": "Members",
        "description": "Members of a garden club",
        "domain": "club",
        "metadata": {"layer": "Gold", "owner": {"team": "club"}},
        "sovereignty": {"allowedRegions": ["eu-central-1\x1b[2J‮"], "enforcementMode": "strict"},
        "exposes": [
            {
                "exposeId": "members\x1b]0;owned\x07\x1b[31m",
                "kind": "table",
                "binding": {
                    "platform": "databricks",
                    "format": "delta_table",
                    "location": {
                        "database": "club",
                        "schema": "core",
                        "table": "members",
                        "region": "us-east-1",
                    },
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }
    path = tmp_path / "c.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    code = main(["--no-color", "generate", "iac", str(path), "--out", str(tmp_path / "out")])
    assert code == 1
    err = capsys.readouterr().err
    assert "SovereigntyViolationError" in err
    for raw in ("\x1b]0;owned", "\x1b[31m", "\x1b[2J", "‮"):
        assert raw not in err, repr(raw)
    assert "members\\x1b]0;owned\\x07\\x1b[31m" in err
    assert "eu-central-1\\x1b[2J\\u202e" in err


# ── what the reviews of this change found ────────────────────────────────


@pytest.fixture
def clean_registry():
    from fluid_build.observability import secret_redactor as sr

    sr.forget_known_secrets()
    yield sr
    sr.forget_known_secrets()


@pytest.mark.parametrize("method", sorted(_SHOW))
def test_a_short_registered_secret_after_a_control_character_stays_masked(method, clean_registry):
    """Redacted in the strict mode logs use: a short value a credential key vouches for is
    masked before ``\\x1b`` is spelled in front of it, where no redactor would find it."""
    assert clean_registry.register_secret("pw12", credential_key=True)
    out = _SHOW[method](_error(why="login failed for\x1bpw12 at the gate"))
    assert "pw12" not in out
    assert "pw12" not in clean_registry.redact_secret_text(out)
    assert "\\x1b" in out


def test_a_line_break_alone_only_indents_text_with_nothing_to_redact():
    out = _error(why="refused:\n- no region named\n- no table named")._render_plain()
    assert out.splitlines()[2:5] == [
        "  why  refused:",
        "       - no region named",
        "       - no table named",
    ]


def test_a_line_break_alone_redacts_a_keyword_value_before_it_indents():
    # The text is redacted in the strict mode, as text with a control character is: a key and its
    # value on lines the margin would have separated are read as written.
    out = _error(why="refused:\n- token: required\n- credentials: missing")._render_plain()
    assert "required" not in out
    assert out.splitlines()[2] == "  why  refused:"


def test_a_blank_line_in_a_field_is_dropped_and_none_is_padded():
    lines = _error(why="\none\n\ntwo\n")._render_plain().splitlines()
    assert lines[2:4] == ["  why  one", "       two"]
    assert all(line == line.rstrip() for line in lines)


def test_a_missing_field_still_prints_none():
    assert "  why  None" in _error(why=None)._render_plain().splitlines()


@pytest.mark.parametrize("color", [True, False])
def test_the_title_is_text_and_never_markup(color):
    link = _error(what="see [link=https://evil.example]the docs[/link]").render(color=color)
    assert "\x1b]8;" not in link
    assert "[link=https://evil.example]the docs[/link]" in link
    closing = _error(what="bad [/] close").render(color=color)
    assert "bad [/] close" in closing
    emoji = _error(what="region :warning: kept").render(color=color)
    assert ":warning:" in emoji
