# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The redactor's wider rules are compiled only for a text that can hold one of their names, and a
text they are spared for reads the same with them."""

from __future__ import annotations

import dataclasses
import json
import random
import re
from re import _parser as re_parser  # type: ignore[attr-defined]
from typing import Any, Dict, List

import pytest

from fluid_build.observability import secret_redactor as redactor

COUNTS = 'plan {"validated": true, "resource_counts": {"s3_buckets": 2, "glue_tables": 1}}'


def _spellings(pattern: Any, *, optional: bool) -> List[str]:
    """What a pattern matches: every branch, one character of each class, each repeat at its least,
    and with ``optional`` also each part that may be missing."""
    found = [""]
    for operator, value in pattern:
        kind = str(operator)
        if kind == "LITERAL":
            here = [chr(value)]
        elif kind in ("IN", "NOT_LITERAL", "ANY"):
            here = ["_"]
        elif kind == "BRANCH":
            here = [text for each in value[1] for text in _spellings(each, optional=optional)]
        elif kind == "SUBPATTERN":
            here = _spellings(value[3], optional=optional)
        elif kind in ("MAX_REPEAT", "MIN_REPEAT"):
            here = [""] if value[0] == 0 else []
            if value[0] or optional:
                here += _spellings(value[2], optional=optional)
        elif kind in ("ASSERT", "ASSERT_NOT", "AT", "GROUPREF", "GROUPREF_EXISTS"):
            here = [""]
        else:
            raise AssertionError(f"a part of a pattern this test does not read: {kind}")
        found = [before + text for before in found for text in here]
    return found


def _names() -> List[str]:
    """Every name of the rules, from their own table and from their own patterns."""
    element = redactor._element_re().pattern
    opening = element[: element.index(r"\s")] + ")"
    return _spellings(re_parser.parse(redactor._WIDER_KEY_WORDS), optional=True) + _spellings(
        re_parser.parse(opening[: opening.rindex(">") + 1] + ")"), optional=True
    )


def _rules() -> Dict[str, "re.Pattern[str]"]:
    wider = redactor._wider_rules()
    rules = {
        field.name: getattr(wider, field.name)
        for field in dataclasses.fields(wider)
        if field.name != "wider"
    }
    for rule in ("_long_value_re", "_element_re", "_nested_member_re", "_cookie_re"):
        rules[rule] = getattr(redactor, rule)()
    return rules


class TestTheWiderRulesNeedAName:
    def test_every_name_holds_a_part(self) -> None:
        names = _names()
        assert len(names) > 90 and "<SAMLResponse>" in names and "refresh_token" in names
        assert [name for name in names if not redactor._can_hold_a_name(name)] == []

    def test_no_rule_matches_without_a_name(self) -> None:
        for title, rule in _rules().items():
            shortest = _spellings(re_parser.parse(rule.pattern), optional=False)
            without = [text for text in shortest if not redactor._can_hold_a_name(text)]
            assert shortest and without == [], title

    def test_a_letter_that_is_not_ascii_goes_to_the_rules(self) -> None:
        # The dotless i, the I with a dot, the long s and the Kelvin sign.
        for letter in "\u0131\u0130\u017f\u212a":
            assert redactor._can_hold_a_name(f"a: {letter}: b")

    def test_a_look_that_fails_goes_to_the_rules(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Broken:
            def search(self, _text: str) -> None:
                raise RuntimeError("no look")

        said = redactor.redact_secret_text("x: adminUserPassword: GardenGate")
        monkeypatch.setattr(redactor, "_PART_OF_A_NAME_RE", Broken())
        assert redactor._can_hold_a_name("rows")
        assert redactor.redact_secret_text("x: adminUserPassword: GardenGate") == said
        assert "GardenGate" not in said

    def test_counts_in_a_log_line_do_not_compile_them(self) -> None:
        assert redactor._wider_sign_re().search(COUNTS)
        redactor._wider_rules.cache_clear()
        assert redactor.redact_secret_text(COUNTS) == COUNTS
        assert redactor._wider_rules.cache_info().misses == 0

    def test_made_up_texts_read_the_same(self, monkeypatch: pytest.MonkeyPatch) -> None:
        chance = random.Random(20261228)
        plain = [
            "s3_buckets",
            "counts",
            "url",
            "rows",
            "monkey",
            "compass",
            "ok",
            "\u0131d",
            "\u212a",
        ]
        names = [*_names(), *plain, "pwd", "Set-Cookie", "\u017fecret", "to\u212aen", "\\npass"]
        signs = [
            ": ",
            "=",
            " => ",
            '": "',
            '": {"',
            '\\": \\"',
            "; ",
            "\\n",
            "\n",
            '"',
            "{",
            "}",
            "<",
            ">",
            "b'",
        ]
        values = [
            "a b",
            "x" * 210,
            "5",
            "p@ss;w",
            "/home/x",
            redactor._REDACTED,
            redactor._REST_OF_THE_LINE,
        ]
        texts = [COUNTS, json.dumps({"garden": {"adminUserPassword": "GardenGate"}})]
        for _ in range(1500):
            words = chance.choice((names, plain))
            texts.append(
                "".join(
                    chance.choice(chance.choice((words, signs, signs, values)))
                    for _ in range(chance.randint(2, 14))
                )
            )
        spared = sum(
            bool(redactor._wider_sign_re().search(text)) and not redactor._can_hold_a_name(text)
            for text in texts
        )
        assert spared > 50
        said = [redactor.redact_secret_text(text) for text in texts]
        monkeypatch.setattr(redactor, "_can_hold_a_name", lambda _text: True)
        assert [redactor.redact_secret_text(text) for text in texts] == said
