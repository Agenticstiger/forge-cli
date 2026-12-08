# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--require-locked-days N`` and ``--release-to-require object-lock:N``: N is whole days, and
one parser reads it for both."""

from __future__ import annotations

import pytest

from fluid_build.util.release_record import LOCK_DAYS_MAX, parse_lock_days

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "text, days",
    [
        ("1", 1),
        ("7", 7),
        ("30", 30),
        (" 12 ", 12),
        ("007", 7),
        ("36500", 36500),
        ("0" * 50 + "9", 9),
    ],
)
def test_whole_days_parse(text: str, days: int) -> None:
    assert parse_lock_days(text) == days


@pytest.mark.parametrize(
    "text, problem",
    [
        ("0", "at least 1 day"),
        ("000", "at least 1 day"),
        ("-1", "whole days"),
        ("+7", "whole days"),
        ("7.5", "whole days"),
        ("1e3", "whole days"),
        ("abc", "whole days"),
        ("", "whole days"),
        ("7 days", "whole days"),
        ("30d", "a year is 365"),
        ("2y", "a year is 365"),
        ("٧", "whole days"),  # an Arabic-Indic digit is not a digit here
        (str(LOCK_DAYS_MAX + 1), "at most 36500"),
        ("9" * 40, "at most 36500"),
        ("9" * 5000, "at most 36500"),  # past the interpreter's own limit on digits
    ],
)
def test_anything_else_is_refused_with_the_fix(text: str, problem: str) -> None:
    with pytest.raises(ValueError) as raised:
        parse_lock_days(text)
    assert problem in str(raised.value)


def test_a_refusal_never_echoes_a_control_character_or_a_long_value() -> None:
    with pytest.raises(ValueError) as raised:
        parse_lock_days("7\x1b[31m" + "x" * 500)
    assert "\x1b" not in str(raised.value) and len(str(raised.value)) < 300
