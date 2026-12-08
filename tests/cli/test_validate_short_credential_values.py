# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A short credential value in the environment does not blank ordinary words on printed output.

A credential variable's value is masked wherever it stands as a whole word, and a developer
emulator's usual one (``AWS_SECRET_ACCESS_KEY=test``) is a common word: printed lines and the
strings of ``fluid validate --format json|sarif`` would read ``***REDACTED***/contract.fluid.yaml``
for a file under ``test/``, and code scanning could not map the result to its file. These output
paths (the console, and the validate JSON and SARIF strings) mask a
registered value only at 6 characters or more. The log paths and the other printed callers keep
the short ones.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fluid_build import _console
from fluid_build.cli import main
from fluid_build.observability import secret_redactor as sr

pytestmark = pytest.mark.unit

BAD_ID = """
id: "bad id!"
fluidVersion: "0.7.5"
kind: DataProduct
name: loans
metadata: {owner: {team: circulation}}
exposes:
  - exposeId: loans
    kind: table
    binding: {platform: local, format: parquet, location: {path: ./loans}}
    contract: {schema: [{name: id, type: string}]}
"""

#: Each is built at run time so no source line holds a literal a scanner takes for a credential.
SHORT = "te" + "st"
LONG = "Zq" + "7x" * 5


def _contract_under_test_dir(tmp_path: Path, monkeypatch) -> str:
    folder = tmp_path / "test"
    folder.mkdir()
    (folder / "contract.fluid.yaml").write_text(BAD_ID, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return "test/contract.fluid.yaml"


def _uris(document: dict) -> list:
    return [
        loc["physicalLocation"]["artifactLocation"]["uri"]
        for run in document["runs"]
        for result in run["results"]
        for loc in result["locations"]
    ]


def test_a_short_credential_value_leaves_the_sarif_file_path_intact(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SHORT)
    path = _contract_under_test_dir(tmp_path, monkeypatch)

    main(["validate", path, "--offline", "--format", "sarif"])

    out = capsys.readouterr().out
    assert _uris(json.loads(out)) == ["test/contract.fluid.yaml"], out
    assert "REDACTED" not in out.split('"results"', 1)[1].split('"message"', 1)[0]


def test_a_short_credential_value_leaves_a_printed_line_intact(monkeypatch):
    sr.forget_known_secrets()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SHORT)
    sr.register_secrets_from_environ()
    line = "Running the " + SHORT + " stage from " + SHORT + "/contract.fluid.yaml"
    assert _console._redact_str(line) == line
    assert _console._redact_error_str(line) == line


def test_a_short_credential_value_is_still_masked_by_the_log_layer(monkeypatch):
    sr.forget_known_secrets()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SHORT)
    sr.register_secrets_from_environ()
    assert sr.redact_secret_text("key was " + SHORT + " here") == "key was ***REDACTED*** here"


@pytest.mark.parametrize("flags", [("--format", "json"), ("--format", "sarif")])
def test_a_credential_value_of_six_characters_or_more_is_still_masked(
    tmp_path, monkeypatch, capsys, flags
):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", LONG)
    path = _contract_under_test_dir(tmp_path, monkeypatch)
    (tmp_path / "test" / "contract.fluid.yaml").write_text(
        BAD_ID.replace("bad id!", "loans " + LONG), encoding="utf-8"
    )

    main(["validate", path, "--offline", *flags])

    out = capsys.readouterr().out
    assert LONG not in out
    assert "REDACTED" in out
    json.loads(out)


def test_a_credential_value_of_six_characters_is_masked_on_a_printed_line(monkeypatch):
    sr.forget_known_secrets()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", LONG)
    sr.register_secrets_from_environ()
    assert LONG not in _console._redact_str("the key is " + LONG + " today")
    assert LONG not in _console._redact_error_str("the key is " + LONG + " today")


def _registered(monkeypatch, value: str) -> None:
    sr.forget_known_secrets()
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", value)
    sr.register_secrets_from_environ()


def test_a_short_credential_value_stays_in_a_sarif_message(tmp_path, monkeypatch, capsys):
    """A contract with ``kind: test`` names that word in its message; the SARIF keeps it."""
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SHORT)
    folder = tmp_path / "library"
    folder.mkdir()
    (folder / "contract.fluid.yaml").write_text(
        BAD_ID.replace("kind: DataProduct", "kind: " + SHORT), encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    main(["validate", "library/contract.fluid.yaml", "--offline", "--format", "sarif"])

    messages = [
        result["message"]["text"]
        for run in json.loads(capsys.readouterr().out)["runs"]
        for result in run["results"]
    ]
    assert any(SHORT in message for message in messages), messages
    assert not any("REDACTED" in message for message in messages), messages


@pytest.mark.parametrize(
    "value, kept", [(SHORT, True), (LONG, False)], ids=["short", "twelve-characters"]
)
def test_a_printed_error_masks_a_registered_value_only_at_six_characters(
    monkeypatch, capsys, value, kept
):
    """The message, the details and the suggestions of one printed error follow one rule."""
    from fluid_build.cli._common import CLIError, print_cli_error_to_stderr

    _registered(monkeypatch, value)
    error = CLIError(1, "shelf_closed", {"room": "the " + value + " room"})
    error.message = "the " + value + " shelf is closed"
    error.suggestions = ["ask at the " + value + " desk"]

    print_cli_error_to_stderr(error)

    err = capsys.readouterr().err
    for part in ("shelf is closed", "room", "desk"):
        line = next(line for line in err.splitlines() if part in line)
        assert (value in line) is kept, line
        assert ("REDACTED" in line) is not kept, line


def test_the_logging_filter_still_masks_a_short_registered_value(monkeypatch):
    import logging

    _registered(monkeypatch, SHORT)
    record = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, "the " + SHORT + " shelf", None, None
    )
    sr.SecretRedactingFilter().filter(record)
    assert SHORT not in record.getMessage()
