# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The tokenize hook refuses a key that only a project ``.env`` holds, and keeps its old fallback
when no key is configured anywhere.

A project ``.env`` cannot set ``FLUID_PII_TOKENIZATION_KEY`` (``credentials/protected_env.py``). A
hook that then fell back to a random key gave exit 0 and tokens that changed on every run, for a
project that had set the key to get stable ones.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from fluid_build.build_runners.hooks import tokenize_pii
from fluid_build.credentials import dotenv_store

pytestmark = pytest.mark.unit

KEY = "FLUID_PII_TOKENIZATION_KEY"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setattr(dotenv_store, "_IGNORED_FROM_PROJECT", {})


def test_a_key_the_project_file_set_and_forge_ignored_is_refused_with_the_fix() -> None:
    dotenv_store._IGNORED_FROM_PROJECT[KEY] = "project.env"
    with pytest.raises(ValueError) as raised:
        tokenize_pii._resolve_default_key()
    message = str(raised.value)
    assert "project.env" in message and "shell, CI or the secrets file" in message


def test_the_operators_own_key_is_used_whatever_the_project_file_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dotenv_store._IGNORED_FROM_PROJECT[KEY] = "project.env"
    monkeypatch.setenv(KEY, "an-operator-key-of-some-length")
    assert tokenize_pii._resolve_default_key() == b"an-operator-key-of-some-length"


def test_no_key_anywhere_keeps_the_ephemeral_fallback_and_its_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        first = tokenize_pii._resolve_default_key()
        second = tokenize_pii._resolve_default_key()
    assert len(first) == 32 and first != second
    assert "ephemeral random key" in caplog.text


def test_the_dotenv_loader_records_what_it_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: a project ``.env`` that sets the key is ignored, and the hook then refuses."""
    (tmp_path / ".env").write_text(f"{KEY}=a-project-key-of-some-length\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    loaded = dotenv_store.DotEnvCredentialStore(project_root=tmp_path).load()
    assert KEY not in loaded
    assert dotenv_store.ignored_from_project(KEY) == ".env"
    with pytest.raises(ValueError):
        tokenize_pii._resolve_default_key()
