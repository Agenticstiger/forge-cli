# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A variable or key named for a personal access token (``GITHUB_PAT``) reads as a secret's.

``PAT`` is a whole word of such a name, as ``PASS`` and ``PW`` are: the command-line flags
(``--github-pat``) and ``protected_env``'s credential suffixes (``_PAT``) already read it so, while
the name rule and the redactor's ``key=value`` rule did not. So a contract's
``{{ env.GITHUB_PAT }}`` was filled in where a ``{{ env.GITHUB_TOKEN }}`` is left as written, and
``GITHUB_PAT=...`` in output was not masked. A word inside another one (``PATH``, ``PATTERN``,
``SPATIAL``) is not one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from fluid_build.credentials.protected_env import CREDENTIAL_NAME_SUFFIXES
from fluid_build.observability.secret_redactor import (
    collect_secret_values,
    is_sensitive_key_name,
    redact_secret_text,
)
from fluid_build.util.env_templates import SENSITIVE_RENDER, render_contract

pytestmark = pytest.mark.unit

_FLAGGED = ["GITHUB_PAT", "SNOWFLAKE_PAT", "GH_PAT", "AZURE_DEVOPS_EXT_PAT", "PAT", "github-pat"]
_NOT_FLAGGED = ["PATH", "XPATH", "PATTERN", "PATCH", "SPATIAL", "COMPAT", "DISPATCH", "PATIENT_ID"]

#: A neutral value for a variable to hold.
_VALUE = "zq7kx9valueABC123"


@pytest.mark.parametrize("name", _FLAGGED)
def test_a_pat_name_reads_as_a_secrets(name: str) -> None:
    assert is_sensitive_key_name(name)


@pytest.mark.parametrize("name", _NOT_FLAGGED)
def test_a_word_that_holds_pat_inside_it_does_not(name: str) -> None:
    assert not is_sensitive_key_name(name)


def test_the_name_rule_agrees_with_protected_envs_pat_suffix() -> None:
    assert "_PAT" in CREDENTIAL_NAME_SUFFIXES
    assert is_sensitive_key_name("ACME_PAT")


@pytest.mark.parametrize("name", _FLAGGED[:-1])
def test_a_contract_placeholder_for_a_pat_is_left_as_written(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, _VALUE)
    rendered = render_contract({"description": "{{ env.%s }}" % name})
    assert rendered == {"description": "{{ env.%s }}" % name}


def test_a_reader_that_needs_the_value_still_gets_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sign-in field rendered for the engine that connects (``SENSITIVE_RENDER``), as a
    ``{{ env.SNOWFLAKE_PASSWORD }}`` one is."""
    monkeypatch.setenv("SNOWFLAKE_PAT", _VALUE)
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", _VALUE)
    fields = {"pat": "{{ env.SNOWFLAKE_PAT }}", "password": "{{ env.SNOWFLAKE_PASSWORD }}"}
    rendered = render_contract(fields, sensitive=SENSITIVE_RENDER)
    assert rendered == {"pat": _VALUE, "password": _VALUE}


@pytest.mark.parametrize(
    "text",
    [
        f"GITHUB_PAT={_VALUE}",
        f"export SNOWFLAKE_PAT={_VALUE} done",
        f'{{"github_pat": "{_VALUE}"}}',
        f"githubPat={_VALUE}",
        f"x_pat: {_VALUE}",
    ],
)
def test_a_pat_assignment_in_output_is_masked(text: str) -> None:
    assert _VALUE not in redact_secret_text(text)


@pytest.mark.parametrize(
    "text", ["PATH=/usr/bin:/bin", "PATTERN=abc", "XPATH=/a/b", "SPATIAL=on", "COMPAT=1"]
)
def test_an_assignment_to_a_word_with_pat_inside_is_left_as_written(text: str) -> None:
    assert redact_secret_text(text) == text


# --- the key=value rule reads the same words as the name rule ---------------------------------


@pytest.mark.parametrize(
    "text",
    [
        f"DB_PASS={_VALUE}",
        f"X_PW={_VALUE}",
        f"X_SALT={_VALUE}",
        f'{{"db_pass": "{_VALUE}"}}',
        f'{{"x_pw": "{_VALUE}"}}',
        f'{{"x_salt": "{_VALUE}"}}',
        f"dbPass={_VALUE}",
        f"xPw={_VALUE}",
        f"xSalt={_VALUE}",
        f"DB-PASS={_VALUE}",
        f"spring.datasource.pass={_VALUE}",
    ],
)
def test_an_assignment_to_a_short_credential_word_is_masked(text: str) -> None:
    assert _VALUE not in redact_secret_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "BYPASS=on",
        "COMPASS=north",
        "DISPATCH=fast",
        "PASSED_ROWS=4",
        "SALTY=yes",
        # A short word alone is ordinary text, not a credential's name.
        "Done. PASS=5 WARN=0 ERROR=0 SKIP=0 TOTAL=5",
        "pass: true",
        "the receipt does not pass: its digest differs",
    ],
)
def test_an_assignment_to_a_word_with_a_credential_word_inside_is_left_as_written(
    text: str,
) -> None:
    assert redact_secret_text(text) == text


def test_every_whole_word_of_the_name_rule_is_masked_as_an_assignment() -> None:
    """The two rules read one vocabulary: a word the name rule reads as a credential's is
    masked in ``NAME=value`` output too."""
    from fluid_build.observability.secret_redactor import _SENSITIVE_KEY_WORDS

    for word in sorted(_SENSITIVE_KEY_WORDS):
        name = f"ACME_{word.upper()}"
        assert is_sensitive_key_name(name), name
        assert _VALUE not in redact_secret_text(f"{name}={_VALUE}"), name


def test_the_other_word_lists_read_pat_too() -> None:
    """The export and import filters and the Snowflake log filter keep their own word lists."""
    from fluid_build.cli.import_workflow import _redact
    from fluid_build.observability.secret_key_names import is_secret_key
    from fluid_build.providers.snowflake.util.logging import SENSITIVE_KEYS

    assert is_secret_key("github_pat") and is_secret_key("pat")
    assert not is_secret_key("path") and not is_secret_key("pattern")
    assert "pat" in _redact._SECRET_WORDS
    assert "pat" in SENSITIVE_KEYS


# --- the literals that are masked wherever they appear ----------------------------------------


@pytest.mark.parametrize(
    "key", ["pat", "github_pat", "authn_pat", "pat_authn", "auth_pat", "pat_auth_mode"]
)
def test_a_pat_key_holds_a_secret_with_or_without_an_authentication_word(key: str) -> None:
    """A key that only names an authentication mode (``authn``) is left out of the literals that
    are masked wherever they appear. A key that also names a personal access token is not."""
    assert collect_secret_values({"connection": {key: _VALUE}}) == (_VALUE,)


def test_the_mode_beside_a_pat_is_not_a_secret_and_the_token_is() -> None:
    """``pat`` as the value of a mode key is a method's name, and a word like ``path`` would be
    masked wherever it appears if it were taken for a secret."""
    payload = {
        "policy": {"authn": "custom"},
        "connection": {"auth_method": "pat", "pat": _VALUE},
    }
    assert collect_secret_values(payload) == (_VALUE,)


# --- the process's own environment ------------------------------------------------------------


@pytest.fixture()
def clean_registry():
    """Isolate the process-wide registry of known values around a test."""
    from fluid_build.observability.secret_redactor import forget_known_secrets

    forget_known_secrets()
    yield
    forget_known_secrets()


@pytest.mark.parametrize(
    "name", ["GITHUB_PAT", "SNOWFLAKE_PAT", "AZURE_DEVOPS_EXT_PAT", "github_pat"]
)
def test_a_pat_in_the_process_environment_is_registered_and_masked(
    name: str, clean_registry: None
) -> None:
    from fluid_build.observability.secret_redactor import register_secrets_from_environ

    assert register_secrets_from_environ({name: _VALUE}) == 1
    assert _VALUE not in redact_secret_text(f"signing in with {_VALUE} failed")


@pytest.mark.parametrize(
    "name", ["PATH", "GITHUB_PATH", "CLASSPATH", "PYTHONPATH", "PAT_MODE", "COMPAT"]
)
def test_a_variable_without_the_pat_suffix_is_not_registered(
    name: str, clean_registry: None
) -> None:
    from fluid_build.observability.secret_redactor import register_secrets_from_environ

    value = "/usr/local/bin:/usr/bin"
    assert register_secrets_from_environ({name: value}) == 0
    assert redact_secret_text(f"searching {value} now") == f"searching {value} now"


@pytest.mark.parametrize(("name", "masked"), [("GITHUB_PAT", True), ("GITHUB_PATH", False)])
def test_the_cli_registers_the_environment_at_start_and_masks_a_pat_in_its_output(
    name: str,
    masked: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clean_registry: None,
) -> None:
    """``fluid diff`` prints a column's name, so a column named like the variable's value shows
    whether the value was registered when the command started."""
    from fluid_build.cli import main

    for file, column_type in (("a.fluid.yaml", "string"), ("b.fluid.yaml", "integer")):
        contract = {
            "id": "library.loans",
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "name": "loans",
            "metadata": {"owner": {"team": "circulation"}},
            "exposes": [
                {
                    "exposeId": "loans",
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "csv",
                        "location": {"path": "./loans.csv"},
                    },
                    "contract": {"schema": [{"name": _VALUE, "type": column_type}]},
                }
            ],
        }
        (tmp_path / file).write_text(yaml.safe_dump(contract), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(name, _VALUE)

    main(["diff", "b.fluid.yaml", "--baseline", "a.fluid.yaml", "--out", "o.json"])

    shown = capsys.readouterr()
    written = (tmp_path / "o.json").read_text(encoding="utf-8")
    assert (_VALUE not in shown.out + shown.err) is masked
    assert (_VALUE not in written) is masked
