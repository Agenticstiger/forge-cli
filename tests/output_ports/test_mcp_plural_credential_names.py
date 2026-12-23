# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A key that names credentials in the plural reads ``<omitted>`` like the singular, in what the
output-port MCP server shows a model. Amounts and keys of a table keep their values."""

from __future__ import annotations

from typing import Any

import pytest

from fluid_build.output_ports.mcp._model_view import _CREDENTIAL_NOUNS, _model_facing

pytestmark = pytest.mark.unit

VALUE = "placeholder-value"
#: A credential noun, and the word before it where the noun alone names something else.
_PREFIX = {"key": "api"}
NOUNS = sorted(noun for noun in _CREDENTIAL_NOUNS if not noun.endswith("s"))


def _spellings(noun: str) -> list[str]:
    """``noun`` in the plural as contracts write it."""
    words = [w for w in (_PREFIX.get(noun, "service"), f"{noun}s") if w]
    snake, kebab = "_".join(words), "-".join(words)
    camel = words[0] + words[1].capitalize()
    pascal = "".join(w.capitalize() for w in words)
    capitals = f"{snake[:-1].upper()}s"
    return [snake, snake.upper(), capitals, kebab, kebab.upper(), camel, pascal]


def _shown(key: str, value: Any) -> Any:
    """What a model reads for ``value`` under ``key``, which is the same at any depth."""
    document = {key: value, "builds": [{"properties": {key: value}}]}
    shown = _model_facing(document)
    assert shown["builds"][0]["properties"][key] == shown[key]
    return shown[key]


@pytest.mark.parametrize(
    "value",
    [
        VALUE,
        [VALUE],
        {"admin": VALUE},
        {"prod": {"value": [VALUE]}},
        [{"name": "a", "value": VALUE}],
    ],
    ids=["text", "list", "mapping", "nested", "list-of-mappings"],
)
@pytest.mark.parametrize("noun", NOUNS)
def test_a_plural_reads_like_the_singular(noun: str, value: Any) -> None:
    for key in _spellings(noun):
        assert _shown(key, value) == "<omitted>", key
        singular = key[:-1]
        assert _shown(singular, value) == "<omitted>", singular


@pytest.mark.parametrize("key", ["passwords", "secrets", "credentials", "tokens", "apikeys"])
def test_the_plural_alone_is_a_name_too(key: str) -> None:
    for spelled in (key, key.upper(), key.capitalize(), f" {key} "):
        assert _shown(spelled, {"admin": VALUE}) == "<omitted>", spelled


@pytest.mark.parametrize(
    "key",
    ["passwords", "PASSWORDs", "api_keys", "API_KEYs", "passphrases"]
    + ["accessTokens", "refresh_tokens", "API-TOKENS", "sessionTokens"],
)
def test_a_number_under_such_a_name_is_omitted(key: str) -> None:
    assert _shown(key, 12345678) == "<omitted>"
    assert _shown(key, {"admin": 12345678}) == "<omitted>"
    assert _shown(key, {VALUE: None}) == "<omitted>"


@pytest.mark.parametrize(
    "key",
    [
        "tokens",
        "maxTokens",
        "max_tokens",
        "input_tokens",
        "outputTokens",
        "promptTokens",
        "MAX_TOKENS",
    ],
)
@pytest.mark.parametrize("value", [4096, 0.5, {"perDay": 50000, "perRequest": None}, [1, 2]])
def test_an_amount_of_tokens_keeps_its_value(key: str, value: Any) -> None:
    assert _shown(key, value) == value


@pytest.mark.parametrize("key", ["maxTokens", "max_tokens", "total_tokens", "promptTokens"])
@pytest.mark.parametrize("value", [{"limit": 4096, "period": "day"}, {"agg": "sum"}])
def test_an_amount_that_is_described_keeps_its_value(key: str, value: Any) -> None:
    assert _shown(key, value) == value


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("tokenBudget", 9),
        ("token_budgets", {"day": 9}),
        ("maxTokensPerDay", 50000),
        ("maxTokensPerRequest", 4096),
        ("token_count", 7),
        ("tokenCounts", [7, 8]),
        ("secret_names", ["store/loans"]),
    ],
)
def test_a_budget_a_count_and_a_name_keep_their_values(key: str, value: Any) -> None:
    assert _shown(key, value) == value


@pytest.mark.parametrize(
    "key",
    ["keys", "primaryKeys", "primary_keys", "foreignKeys", "partition_keys", "clusterKeys"]
    + ["uniqueKeys", "sortKeys", "joinKeys", "passes", "compass"],
)
@pytest.mark.parametrize("value", [["loan_id"], {"loans": "loan_id"}, "loan_id"])
def test_the_keys_of_a_table_keep_their_values(key: str, value: Any) -> None:
    assert _shown(key, value) == value


@pytest.mark.parametrize("value", [True, False, None, ""])
def test_a_flag_a_null_and_an_empty_text_are_kept(value: Any) -> None:
    assert _shown("passwords", value) == value
