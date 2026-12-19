# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The text of a contract's ``description``.

Since FLUID 0.7.6 a description may be the object ``{purpose, usage, limitations, ...}``. A
catalog shows text, so the object is its ``purpose``: the object's other members are metadata of
their own (``authoritativeDefinitions``, ``customProperties``) and may hold a credential.
"""

from __future__ import annotations

from typing import Any

import pytest

from fluid_build.util.contract import description_text

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "description, text",
    [
        ("Books out on loan", "Books out on loan"),
        ({"purpose": "Books out on loan", "usage": "weekly"}, "Books out on loan"),
        ({"usage": "weekly"}, ""),
        ({"purpose": ["not", "text"]}, ""),
        (None, ""),
        ("", ""),
        (12, "12"),
    ],
)
def test_a_description_is_read_as_the_text_it_states(description: Any, text: str) -> None:
    assert description_text(description) == text


def test_the_other_members_of_a_description_object_are_not_text() -> None:
    description = {
        "purpose": "Books out on loan",
        "customProperties": [{"property": "warehouse", "value": "kept-out"}],
    }

    assert "kept-out" not in description_text(description)
