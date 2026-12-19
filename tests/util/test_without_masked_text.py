# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A publish sends no string its dry run would print masked.

A dry run prints every request through the shared redactor, which masks a credential this process
holds, ``password: x`` and ``api_key=x`` in prose, and userinfo in a text. ``without_masked_text``
leaves those strings out of a contract before a publish builds anything from it, so the dry run
shows what is sent.
"""

from __future__ import annotations

import copy
from typing import Any, Iterator

import pytest

from fluid_build.util.contract import without_masked_text

pytestmark = pytest.mark.unit

_HELD = "zz-held-secret-4412"  # pragma: allowlist secret
_URL = "https://wiki:zz-desk-pw-4@docs.library.example/x"  # pragma: allowlist secret


@pytest.fixture
def held_secret() -> Iterator[str]:
    from fluid_build.observability import secret_redactor

    assert secret_redactor.register_secret(_HELD)
    yield _HELD
    secret_redactor.forget_known_secrets()


def test_a_key_whose_value_is_masked_loses_the_key() -> None:
    dropped = [0]
    out = without_masked_text(
        {
            "name": "Desk",
            "note": "use password: zz-desk-pw-1",
            "tags": ["a"],
        },  # pragma: allowlist secret
        dropped,
    )

    assert out == {"name": "Desk", "tags": ["a"]}
    assert dropped == [1]


def test_a_list_item_that_is_masked_goes_and_the_others_stay() -> None:
    out = without_masked_text(
        {"tags": ["desk", "api_key=zz-desk-key-2", "loans"]}
    )  # pragma: allowlist secret

    assert out == {"tags": ["desk", "loans"]}


def test_a_block_that_held_nothing_else_goes_with_its_key() -> None:
    out = without_masked_text(
        {
            "id": "x",
            "labels": {"note": "password: zz-desk-pw-3"},  # pragma: allowlist secret
            "links": [{"url": _URL}],
        }
    )

    assert out == {"id": "x"}


def test_a_block_that_was_empty_stays() -> None:
    assert without_masked_text({"id": "x", "labels": {}, "tags": []}) == {
        "id": "x",
        "labels": {},
        "tags": [],
    }


def test_a_credential_the_process_holds_is_masked_wherever_it_stands(held_secret: str) -> None:
    contract = {
        "description": f"Nightly sync with {held_secret}.",
        "exposes": [{"exposeId": "visits", "description": f"Key {held_secret}"}],
    }
    dropped = [0]

    out = without_masked_text(contract, dropped)

    assert out == {"exposes": [{"exposeId": "visits"}]}
    assert dropped == [2]


def test_a_contract_with_nothing_masked_comes_back_equal_and_unchanged() -> None:
    contract: dict[str, Any] = {
        "id": "bronze.library.loans",
        "description": "Books out on loan, per branch. Contact desk@library.example.",
        "tags": ["loans"],
        "exposes": [{"exposeId": "loans", "description": "One row per loan"}],
        "count": 3,
    }
    before = copy.deepcopy(contract)

    out = without_masked_text(contract)

    assert out == before
    assert contract == before
    assert out is not contract
