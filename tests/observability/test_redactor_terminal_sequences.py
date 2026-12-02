# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The global redactor and its logging filter mask a secret beside a terminal control sequence.

The cross-layer cases live in ``tests/providers/test_redaction_symmetry_terminal_sequences.py``.
These cover what only the global layer has: the logging filter (a coloured template, a colour
passed as an argument, a traceback) and the public helpers that run one rule each.
"""

from __future__ import annotations

import base64
import json
import logging
import logging.handlers
from collections.abc import Iterator

import pytest

from fluid_build.observability.secret_redactor import (
    forget_known_secrets,
    install_secret_redacting_filter,
    redact_jose_tokens,
    redact_provider_tokens,
    redact_secret_text,
)

pytestmark = [pytest.mark.unit]

_SECRET = "".join(("Lb7", "qWz", "R4m", "Xe2"))
# A GitHub-shaped token, built from parts so no token sits in the source.
_TOKEN = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0" + "K1l2M3n4O5p6Q7r8"


def _b64(document: dict[str, object]) -> str:
    raw = json.dumps(document, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


_JWS = ".".join(
    (_b64({"alg": "HS256", "typ": "JWT"}), _b64({"sub": "member-42"}), "c2lnbmF0dXJlLWJ5dGVz")
)


@pytest.fixture(autouse=True)
def _clean_registry() -> Iterator[None]:
    forget_known_secrets()
    yield
    forget_known_secrets()


_MESSAGE = logging.Formatter("%(message)s")


@pytest.fixture
def logged() -> Iterator[tuple[logging.Logger, list[logging.LogRecord]]]:
    """A logger with the filter ``fluid`` installs, and the records its handler kept."""
    kept = logging.handlers.BufferingHandler(capacity=64)
    logger = logging.Logger("fluid.test.redaction.terminal_sequences", level=logging.DEBUG)
    logger.addHandler(kept)
    install_secret_redacting_filter(logger)
    yield logger, kept.buffer


def _written(records: list[logging.LogRecord]) -> str:
    return "".join(_MESSAGE.format(record) + "\n" for record in records)


class TestTheLoggingFilter:
    def test_a_coloured_template_masks_the_argument_after_its_key(self, logged) -> None:
        logger, records = logged

        logger.warning("\x1b[31mpassword=%s\x1b[0m", _SECRET)

        assert _written(records) == "\x1b[31mpassword=***REDACTED***\x1b[0m\n"

    def test_a_coloured_message_without_arguments_is_masked(self, logged) -> None:
        logger, records = logged

        logger.warning("\x1b[31mpassword=" + _SECRET)

        assert _written(records) == "\x1b[31mpassword=***REDACTED***\n"

    def test_a_key_split_by_a_sequence_in_the_template(self, logged) -> None:
        logger, records = logged

        logger.warning("pass\x1b[0mword: %s", _SECRET)

        assert _SECRET not in _written(records)

    def test_a_colour_passed_as_an_argument_cannot_hide_the_key(self, logged) -> None:
        logger, records = logged

        logger.warning("%spassword=%s%s", "\x1b[31m", _SECRET, "\x1b[0m")

        assert _SECRET not in _written(records)

    def test_a_placeholder_inside_the_template_colour(self, logged) -> None:
        # ``%s`` sits inside the sequence (``ESC [ % s`` reads as one), so only the rendered
        # message shows the key.
        logger, records = logged

        logger.warning("\x1b[%smpassword=%s", "31", _SECRET)

        assert _SECRET not in _written(records)

    def test_a_named_argument_after_a_coloured_key(self, logged) -> None:
        logger, records = logged

        logger.warning("\x1b[1mpassword\x1b[0m=%(value)s", {"value": _SECRET})

        assert _SECRET not in _written(records)

    def test_a_traceback_with_a_coloured_key_is_masked(self, logged) -> None:
        logger, records = logged

        try:
            raise ValueError(f"\x1b[1mpassword\x1b[0m={_SECRET}")
        except ValueError:
            logger.exception("loading the library catalog failed")

        assert _SECRET not in _written(records)
        assert "loading the library catalog failed" in _written(records)

    def test_a_coloured_template_with_nothing_secret_keeps_its_record(self, logged) -> None:
        logger, records = logged

        logger.warning("\x1b[32m%s rows\x1b[0m loaded into %s", 12, "shelf")

        (record,) = records
        assert record.msg == "\x1b[32m%s rows\x1b[0m loaded into %s"
        assert record.args == (12, "shelf")
        assert _written(records) == "\x1b[32m12 rows\x1b[0m loaded into shelf\n"


class TestTheOneRuleHelpers:
    @pytest.mark.parametrize("redact", [redact_provider_tokens, redact_secret_text])
    def test_a_token_shape_split_by_a_sequence_is_masked(self, redact) -> None:
        shown = redact(f"cloned with {_TOKEN[:6]}\x1b[0m{_TOKEN[6:]} ok")

        assert shown == "cloned with ***REDACTED***\x1b[0m***REDACTED*** ok"

    @pytest.mark.parametrize("redact", [redact_jose_tokens, redact_secret_text])
    def test_a_signed_token_split_by_a_sequence_is_masked(self, redact) -> None:
        # The raw text masks only the payload and signature; the header's tail stayed.
        shown = redact(f"sent {_JWS[:12]}\x1b[0m{_JWS[12:]} to the gym")

        assert shown == "sent ***REDACTED***\x1b[0m***REDACTED*** to the gym"

    def test_the_helpers_keep_their_placeholder(self) -> None:
        text = f"{_TOKEN[:6]}\x1b[0m{_TOKEN[6:]}"

        assert (
            redact_provider_tokens(text, placeholder="[REDACTED]") == "[REDACTED]\x1b[0m[REDACTED]"
        )

    def test_a_colour_in_an_object_argument_cannot_hide_the_key(self, logged) -> None:
        logger, records = logged

        class Colour:
            def __str__(self) -> str:
                return "\x1b[0m"

        logger.warning("pass%sword=%s", Colour(), _SECRET)
        logger.warning("%(colour)spassword=%(value)s", {"colour": Colour(), "value": _SECRET})

        assert _SECRET not in _written(records)

    def test_an_object_argument_is_rendered_once_a_pass(self, logged) -> None:
        logger, _ = logged
        calls = []

        class Shelf:
            def __str__(self) -> str:
                calls.append(1)
                return "shelf 4"

        logger.warning("loaded %s", Shelf())

        # Once for the logger's filter and once for the handler's (this handler keeps records and
        # formats none): the check for a sequence makes no extra call.
        assert len(calls) == 2

    def test_a_template_that_is_no_string_is_read_as_its_text(self, logged) -> None:
        logger, records = logged

        class Template:
            def __str__(self) -> str:
                return "\x1b[31mpassword=%s"

        logger.warning(Template(), _SECRET)

        assert _SECRET not in _written(records)
