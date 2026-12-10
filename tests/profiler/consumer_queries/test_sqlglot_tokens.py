# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every ``TokenType`` member forge names exists in the sqlglot it is installed with.

``pyproject.toml`` takes ``sqlglot>=<floor>`` and the ``sqlglot-floor`` CI job installs exactly the
floor. A member that only newer releases define (the consumer-query check names
``TokenType.NATIONAL_RAW_STRING``) raises ``AttributeError`` on an older one, at the first query
it reads. Run on the floor, this fails when the floor is below the release that added a member.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlglot.tokens import TokenType

pytestmark = pytest.mark.unit

SOURCE = Path(__file__).resolve().parents[3] / "fluid_build"
_MEMBER = re.compile(r"\bTokenType\.([A-Z][A-Z0-9_]+)\b")


def _named() -> dict:
    found: dict = {}
    for path in sorted(SOURCE.rglob("*.py")):
        for match in _MEMBER.finditer(path.read_text(encoding="utf-8")):
            found.setdefault(match.group(1), str(path.relative_to(SOURCE.parent)))
    return found


def test_the_scan_finds_the_members_the_consumer_query_check_names():
    assert "NATIONAL_RAW_STRING" in _named()


def test_every_token_type_forge_names_exists_in_the_installed_sqlglot():
    import sqlglot

    missing = {name: where for name, where in _named().items() if not hasattr(TokenType, name)}
    assert not missing, (
        f"sqlglot {sqlglot.__version__} has no TokenType for {missing}: raise the sqlglot floor "
        "in pyproject.toml to the first release that defines it"
    )
