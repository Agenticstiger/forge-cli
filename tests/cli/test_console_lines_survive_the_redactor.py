# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Lines the CLI prints on purpose must not be read as secrets by the console redactor.

``_console._redact_str`` runs the shared redactor, which reads ``credentials: <word>`` as an
assignment and a password in a URL's userinfo as a secret. Two lines of the CLI said something else
once it did: the OpenTofu apply banner printed ``credentials: ***REDACTED***`` (and, with none
found, ``credentials: ***REDACTED*** detected in environment``), and the hint of a database
import printed its example URL with the mask where the placeholder password stood.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from fluid_build._console import _redact_str
from fluid_build.cli._apply_opentofu_engine import _credentials_line
from fluid_build.cli._forge_data_model_jdbc import _run_from_jdbc_source

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "present",
    [["AWS_REGION"], ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"], []],
    ids=["one", "two", "none"],
)
def test_the_credentials_banner_line_survives_the_console_redactor(present):
    line = _credentials_line(present)
    assert _redact_str(line) == line
    assert "REDACTED" not in line
    for name in present:
        assert name in line
    if not present:
        assert "none detected in environment" in line


def test_the_database_import_hint_shows_its_example_and_where_the_password_goes(capsys):
    code = _run_from_jdbc_source(
        SimpleNamespace(source="postgres", uri=None), logging.getLogger("t")
    )
    out = capsys.readouterr().out
    assert code == 2
    assert "postgresql://user:***@host:5432/db" in out
    assert "REDACTED" not in out
    assert "your password in place of" in out
