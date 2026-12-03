# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A terminal control sequence next to or inside a secret never stops a layer from masking it.

A coloured key (``\\x1b[31mPASSWORD=``) has the sequence's final ``m`` glued to the key, so the
word boundary the patterns need is gone; an 8-bit CSI (``\\x9b31m``) does the same; and a key
split by a sequence (``pass\\x1b[0mword=``) is no key to a pattern at all. A terminal, a pager or
a log viewer shows each of them as the plain key and its value. Every layer (the global redactor,
the Snowflake twin and the local provider's logger) must therefore mask what the plain text
shows, and leave the sequences around a secret as they were.
"""

from __future__ import annotations

import re
import string
import timeit
from collections.abc import Callable, Iterator

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from fluid_build.observability.secret_redactor import (
    forget_known_secrets,
    redact_known_values,
    redact_secret_text,
    register_secret,
)
from fluid_build.providers.local.util.logging import redact_string as redact_local
from fluid_build.providers.snowflake.util.logging import redact_string as redact_snowflake

pytestmark = [pytest.mark.unit]

# Built from parts, so no credential-shaped literal sits in the source.
_SECRET = "".join(("Lb7", "qWz", "R4m", "Xe2"))
_HELD = "".join(("Ga7", "rDn", "Sh3", "d9q"))
_LAYERS: dict[str, Callable[[str], str]] = {
    "global": redact_secret_text,
    "snowflake": redact_snowflake,
    "local": redact_local,
}
_TWINS = ("global", "snowflake")

# The two ways a reader sees text with sequences in it, written independently of the code under
# test. A terminal acts on every sequence, a two-byte escape (``ESC c``) included; a viewer that
# only drops what it knows reads the byte after a lone ESC as text.
_CSI = r"(?:\x1b\[|\x9b)[\x20-\x3f]*[\x40-\x7e]"
_STRING = r"(?:\x1b[\]^_]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
_CONTROL = r"[\x00-\x08\x0e-\x1f\x7f-\x9f]"
_TERMINAL = re.compile(
    "|".join(
        (_CSI, r"\x1b[PX][^\x1b\x9c]*\x1b\\", _STRING, r"\x1b[\x20-\x2f]+[\x30-\x7e]")
        + (r"\x1b[\x30-\x7e]", _CONTROL)
    )
)
_VIEWER = re.compile("|".join((_CSI, _STRING, _CONTROL)))


def _shown_by_a_terminal(text: str) -> str:
    return _TERMINAL.sub("", text)


def _shown_by_a_viewer(text: str) -> str:
    return _VIEWER.sub("", text)


def _assert_hidden(secret: str, shown: str, *, window: int = 0) -> None:
    """No reading of ``shown`` holds ``secret``, nor, with ``window``, any run of that many of
    its characters (a tail left after a cut is a leak too)."""
    runs = {secret[i : i + window] for i in range(len(secret) - window + 1)} if window else set()
    for reading in (shown, _shown_by_a_terminal(shown), _shown_by_a_viewer(shown)):
        assert secret not in reading
        assert not [run for run in runs if run in reading], reading


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    """The exact-value registry is process-wide; keep every test here hermetic."""
    forget_known_secrets()
    yield
    forget_known_secrets()


# (id, the text with sequences, the plain text a reader sees). ``{s}`` is the secret, ``{a}`` and
# ``{b}`` its two halves.
_CASES = [
    ("a colour glued to the key", "\x1b[31mPASSWORD={s}", "PASSWORD={s}"),
    ("an 8-bit CSI glued to the key", "\x9b31mpassword={s}", "password={s}"),
    ("a key split by a colour", "pass\x1b[0mword={s}", "password={s}"),
    ("a coloured key and a colon", "\x1b[1mpassword\x1b[0m: {s}", "password: {s}"),
    ("a key split by an 8-bit CSI", "pass\x9b0mword={s}", "password={s}"),
    ("a key split by a charset escape", "pass\x1b(Bword={s}", "password={s}"),
    ("a key split by a device control string", "pass\x1bPq#0\x1b\\word={s}", "password={s}"),
    (
        "a key split by a hyperlink",
        "pass\x1b]8;;https://garden.example/\x07word={s}",
        "password={s}",
    ),
    ("an unterminated title before the key", "\x1b]0;build\x1b[31mpassword={s}", "password={s}"),
    ("a reset escape glued to the key", "\x1bcPASSWORD={s}", "PASSWORD={s}"),
    ("a bare ESC before the key", "\x1bPASSWORD={s}", "PASSWORD={s}"),
    # strip-ansi eats the letter after a bare ESC: these read ``password=`` there.
    ("a bare ESC and a letter before the key", "\x1bPpassword={s}", "password={s}"),
    ("a palette reset inside the key", "PASS\x1b]RWORD={s}", "PASSWORD={s}"),
    ("lone controls inside a coloured key", "\x1b[1mpa\x07ss\x7fword={s}", "password={s}"),
    ("a hyperlink inside the value", "password={a}\x1b]8;;\x07{b}", "password={s}"),
    ("a colour inside the value", "password={a}\x1b[0m{b} ok", "password={s} ok"),
    ("a coloured JSON key", '{{"password"\x1b[0m: "{s}"}}', '{{"password": "{s}"}}'),
    ("a coloured bearer", "Authorization: Bearer\x1b[0m {s}", "Authorization: Bearer {s}"),
    (
        "a colour inside a URL password",
        "postgres://reader:{a}\x1b[0m{b}@db.library.example/app",
        "postgres://reader:{s}@db.library.example/app",
    ),
    (
        "a hyperlink holding a password",
        "\x1b]8;;https://reader:{s}@library.example/\x1b\\catalog\x1b]8;;\x1b\\",
        "https://reader:{s}@library.example/",
    ),
]


def _fill(template: str) -> str:
    return template.format(s=_SECRET, a=_SECRET[:5], b=_SECRET[5:])


@pytest.mark.parametrize("layer", sorted(_LAYERS))
@pytest.mark.parametrize(("raw", "plain"), [c[1:] for c in _CASES], ids=[c[0] for c in _CASES])
def test_a_sequence_never_hides_a_secret_the_plain_text_shows(
    layer: str, raw: str, plain: str
) -> None:
    redact = _LAYERS[layer]
    if layer not in _TWINS and _SECRET in redact(_fill(plain)):
        pytest.skip(f"the {layer} layer does not mask the plain form either")

    assert _SECRET not in redact(_fill(plain))
    _assert_hidden(_SECRET, redact(_fill(raw)), window=4)


@pytest.mark.parametrize("layer", sorted(_LAYERS))
def test_text_with_sequences_and_no_secret_is_left_as_it_was(layer: str) -> None:
    text = (
        "\x1b[31mERROR\x1b[0m shelf 4 is full \x9b0m see "
        "\x1b]8;;https://library.example/help\x07help\x1b]8;;\x07 \x1bc\x1b(B done\x07"
    )

    assert _LAYERS[layer](text) == text


@pytest.mark.parametrize(
    ("layer", "placeholder"), [("global", "***REDACTED***"), ("snowflake", "[REDACTED]")]
)
def test_a_line_the_raw_text_already_masks_comes_out_as_before(
    layer: str, placeholder: str
) -> None:
    text = f"\x1b[31mERROR\x1b[0m password={_SECRET} for the gym"

    assert _LAYERS[layer](text) == f"\x1b[31mERROR\x1b[0m password={placeholder} for the gym"


@pytest.mark.parametrize(
    ("layer", "placeholder"), [("global", "***REDACTED***"), ("snowflake", "[REDACTED]")]
)
def test_every_sequence_stays_and_each_piece_of_a_split_secret_is_masked(
    layer: str, placeholder: str
) -> None:
    text = f"\x1b[1mpassword\x1b[0m={_SECRET[:5]}\x1b[0m{_SECRET[5:]}\x1b[0m done"

    shown = f"\x1b[1mpassword\x1b[0m={placeholder}\x1b[0m{placeholder}\x1b[0m done"
    assert _LAYERS[layer](text) == shown


@pytest.mark.parametrize(
    ("layer", "placeholder"), [("global", "***REDACTED***"), ("snowflake", "[REDACTED]")]
)
def test_a_value_holding_the_mask_text_is_masked_whole(layer: str, placeholder: str) -> None:
    # The mask's own letters inside the value must not be read as text the layer kept.
    text = f"pass\x1b[0mword=ab{placeholder}cd9"

    assert _LAYERS[layer](text) == f"pass\x1b[0mword={placeholder}"


@pytest.mark.parametrize(
    ("layer", "placeholder"),
    [("global", "***REDACTED***"), ("snowflake", "[REDACTED]"), ("local", "[REDACTED]")],
)
def test_a_held_value_split_by_a_sequence_is_masked(layer: str, placeholder: str) -> None:
    register_secret(_HELD, credential_key=True)
    text = f"connecting with {_HELD[:5]}\x1b[0m{_HELD[5:]} to the garden"

    assert _LAYERS[layer](text) == (
        f"connecting with {placeholder}\x1b[0m{placeholder} to the garden"
    )


def test_the_exact_value_layer_masks_a_held_value_split_by_a_sequence() -> None:
    register_secret(_HELD, credential_key=True)
    text = f"connecting with {_HELD[:5]}\x1b[0m{_HELD[5:]}"

    assert redact_known_values(text) == "connecting with ***REDACTED***\x1b[0m***REDACTED***"
    assert redact_known_values(text, placeholder="[REDACTED]") == (
        "connecting with [REDACTED]\x1b[0m[REDACTED]"
    )


def test_a_value_passed_for_one_call_is_masked_through_a_sequence() -> None:
    # A generator is read once; every reading of the text must still see the value.
    text = f"retrying {_HELD[:5]}\x1b[0m{_HELD[5:]} later"

    shown = redact_secret_text(text, extra_secrets=(value for value in [_HELD]))

    assert shown == "retrying ***REDACTED***\x1b[0m***REDACTED*** later"


@pytest.mark.parametrize("text", ["plain text", "\x1b[1mcoloured\x1b[0m text"])
def test_no_values_for_one_call_is_no_error(text: str) -> None:
    # ``None`` was accepted before the values were read into a tuple; a redactor never raises.
    assert redact_secret_text(text, extra_secrets=None) == text  # type: ignore[arg-type]
    assert redact_known_values(text, extra=None) == text  # type: ignore[arg-type]


@pytest.mark.parametrize("sequence", ["\x1b[0m", "\x1bP", "\x1b]R", "\x1b7", "\x9b1m"])
@pytest.mark.parametrize("layer", sorted(_LAYERS))
def test_a_held_value_split_by_any_sequence_a_reader_drops_is_masked(
    layer: str, sequence: str
) -> None:
    register_secret(_HELD, credential_key=True)

    _assert_hidden(_HELD, _LAYERS[layer](f"run {_HELD[:5]}{sequence}{_HELD[5:]} ok"), window=4)


def test_two_held_values_keep_the_sequence_between_them() -> None:
    register_secret(_HELD, credential_key=True)

    for layer, placeholder in (("global", "***REDACTED***"), ("snowflake", "[REDACTED]")):
        redact = _LAYERS[layer]
        assert redact(f"{_HELD}\x1b[0m{_HELD}") == f"{placeholder}\x1b[0m{placeholder}"
        assert redact(f"a {_HELD}\x1b[31m{_HELD} b") == (f"a {placeholder}\x1b[31m{placeholder} b")
        # A stray ESC before a value the text as written already masks stays where it was.
        assert redact(f"a \x1b{_HELD} b") == f"a \x1b{placeholder} b"


@pytest.mark.parametrize(
    "text",
    [
        "\x1b[0mok password=abc123 Bearer abc.def.ghi-123\t",
        "\x1b[31mERROR\x1b[0m token: abc123def456 then\tpassword=xyz789uvw\n",
        "\x1b[1m-----BEGIN " + "PRIVATE KEY-----\nMIIabc\n-----END " + "PRIVATE KEY-----\x1b[0m\n",
    ],
)
def test_what_every_reading_masks_as_written_comes_out_as_before(text: str) -> None:
    # The kept runs fit these outputs more than one way (a space inside the bearer value, a
    # line break inside the key block); with nothing new in any reading, nothing moves.
    from fluid_build.observability import secret_redactor
    from fluid_build.providers.local.util import logging as local_layer
    from fluid_build.providers.snowflake.util import logging as snowflake_layer

    assert redact_secret_text(text) == secret_redactor._redact_secret_text(text, extra_secrets=())
    assert redact_snowflake(text) == snowflake_layer._redact_string(text)
    assert redact_local(text) == local_layer._redact_string(text)


_SEQUENCES = (
    "\x1b[31m",
    "\x1b[0m",
    "\x9b1m",
    "\x1b(B",
    "\x1b]8;;https://garden.example/\x07",
    "\x1b]0;t\x1b\\",
    "\x1bPq\x1b\\",
    "\x1bc",
    "\x1b7",
    "\x1bP",
    "\x1b]R",
)
_KEYS = ("password", "PASSWORD", "token", "secret", "api_key", "client_secret", "passphrase")


@pytest.mark.parametrize("layer", _TWINS)
@settings(max_examples=150, deadline=None)
@given(
    key=st.sampled_from(_KEYS),
    sep=st.sampled_from(("=", ": ", " = ")),
    value=st.text(alphabet=string.ascii_letters + string.digits, min_size=8, max_size=24),
    inserts=st.lists(
        st.tuples(st.integers(min_value=0, max_value=10_000), st.sampled_from(_SEQUENCES)),
        max_size=4,
    ),
)
def test_sequences_anywhere_in_an_assignment_never_show_its_value(
    layer: str, key: str, sep: str, value: str, inserts: list[tuple[int, str]]
) -> None:
    plain = f"{key}{sep}{value}"
    assume(value not in f"{key}{sep}***REDACTED***[REDACTED]" + "".join(_SEQUENCES))
    pieces = list(plain)
    for at, sequence in sorted(inserts, key=lambda item: item[0], reverse=True):
        where = at % (len(plain) + 1)
        pieces.insert(where, sequence)

    _assert_hidden(value, _LAYERS[layer]("".join(pieces)))


@pytest.mark.parametrize("layer", sorted(_LAYERS))
@pytest.mark.parametrize(
    "evil",
    [
        "\x1b[" * 25_000,
        "\x1b]" + "a" * 50_000,
        "\x9b" * 50_000,
        "\x1bc" * 25_000,
        "\x1b(" * 25_000,
        "a\x1b[0m" * 10_000,
        ("pass\x1b[0mword=" + "x" * 9 + " ") * 2_500,
    ],
    ids=["csi-starts", "open-osc", "c1-csi", "two-byte", "nf-starts", "split-run", "many-keys"],
)
def test_every_reading_stays_linear(layer: str, evil: str) -> None:
    elapsed = timeit.timeit(lambda: _LAYERS[layer](evil), number=1)

    assert elapsed < 2.0, f"possible ReDoS regression: {elapsed:.2f}s"
