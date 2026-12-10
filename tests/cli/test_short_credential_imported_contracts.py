# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract written by import or discover keeps ordinary words that equal a short credential value.

The threshold follows who reads the text: a contract the person who ran the command reads and
commits follows the printed rule (a registered value is masked from 6 characters), so
``PGPASSWORD=dev``, a common local default, does not turn every ``dev`` of an environment name or
``device_id`` into the mask. A password inside a URI is masked by position, at any length.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fluid_build.cli import main
from fluid_build.cli.import_workflow._redact import safe_text
from fluid_build.observability import secret_redactor as sr

pytestmark = pytest.mark.unit

#: Built at run time so no source line holds a literal a scanner takes for a credential.
SHORT = "d" + "ev"
LONG = "Zq" + "7x" * 5


def _register(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    sr.forget_known_secrets()
    monkeypatch.setenv("PGPASSWORD", value)
    sr.register_secrets_from_environ()


def test_imported_text_keeps_an_environment_name_and_a_column_that_hold_a_short_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(monkeypatch, SHORT)

    shown = safe_text("deploy to dev, then read device_id from dev_orders")

    assert shown == "deploy to dev, then read device_id from dev_orders"


def test_imported_text_still_masks_a_value_of_six_characters_or_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(monkeypatch, LONG)

    assert LONG not in safe_text(f"connect with {LONG} now")


def test_a_password_in_a_uri_is_masked_by_position_at_any_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(monkeypatch, SHORT)

    shown = safe_text(f"postgres://alice:{SHORT}@db.internal/sales")

    assert f":{SHORT}@" not in shown and "REDACTED" in shown
    assert "db.internal/sales" in shown


def test_discover_keeps_a_stream_and_a_column_named_like_a_short_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / f"{SHORT}.csv").write_text(f"{SHORT},device_id\n1,2\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.chdir(out)
    _register(monkeypatch, SHORT)

    assert main(["init", "--discover", f"file://{data}"]) == 0
    capsys.readouterr()

    text = (out / f"contract.{SHORT}.fluid.yaml").read_text(encoding="utf-8")
    assert "REDACTED" not in text
    assert f"- {SHORT}\n" in text and "device_id" in text
