# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid split`` leaves every environment that worked, or changes nothing and says why."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.loader import compose_contract
from tests.fragments.test_split import NAME, digest, files_of, split, write

pytestmark = pytest.mark.unit

ROOT = """\
fluidVersion: 0.7.6
kind: DataProduct
id: library.loans
name: Loans
domain: library
metadata: {layer: Silver, owner: {team: library, email: library@example.com}}
builds:
  - id: loans
    pattern: embedded-logic
    engine: sql
    properties:
      sql: SELECT 1 AS id
exposes:
  - exposeId: loans
    kind: table
    binding: {platform: local, format: csv, location: {path: out/loans.csv}}
    contract:
      schema:
        - {name: id, type: integer}
"""
#: The overlay reads a value out of a part that a split moves to a file of its own.
INTO_A_MOVED_PART = f"""\
exposes:
  - exposeId: loans
    labels: {{$ref: "../{NAME}#/builds/0/properties"}}
"""
RENAMED = "name: Loans of the branch\n"
BROKEN = 'name: {$ref: "../missing.yaml"}\n'


@pytest.fixture
def home(tmp_path: Path) -> Path:
    write(tmp_path / "p" / NAME, ROOT)
    return tmp_path / "p"


def _document(home: Path, env: str) -> Dict[str, Any]:
    return compose_contract(home / NAME, env).document


# ── environments ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "overlay, env",
    [
        ("overlays/dev.yaml", "dev"),
        ("contract.fluid.dev.yaml", "dev"),
        ("dev.yaml", "dev"),
        ("contract.fluid.eu.x.yaml", "eu.x"),
    ],
)
def test_a_split_that_would_break_an_environment_is_taken_back(
    home: Path, capsys: pytest.CaptureFixture[str], overlay: str, env: str
) -> None:
    text = INTO_A_MOVED_PART if "/" in overlay else INTO_A_MOVED_PART.replace("../", "")
    write(home / overlay, text)
    write(home / "overlays" / "prod.yaml", RENAMED)
    before, dev = digest(home), _document(home, env)
    assert dev["exposes"][0]["labels"] == {"sql": "SELECT 1 AS id"}

    code = split(home / NAME)
    assert code == 1
    said = capsys.readouterr().err
    assert f"Split not written: for env {env}" in said and "--parts" in said
    assert digest(home) == before
    assert _document(home, env) == dev


def test_a_file_beside_the_contract_that_is_no_overlay_is_not_mentioned(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(home / "notes.yaml", f"- about {NAME}\n")
    write(home / "values.yaml", "just: [a, file\n")
    code = split(home / NAME)
    assert code == 0
    said = capsys.readouterr().err
    assert "Not checked" not in said


def test_the_part_an_overlay_refers_to_can_stay(home: Path) -> None:
    """What the refusal says to do works."""
    write(home / "overlays" / "dev.yaml", INTO_A_MOVED_PART)
    dev = _document(home, "dev")
    code = split(home / NAME, "--parts", "exposes")
    assert code == 0
    assert _document(home, "dev") == dev


def test_an_environment_that_is_broken_already_is_named_and_does_not_stop_the_split(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(home / "overlays" / "old.yaml", BROKEN)
    write(home / "overlays" / "prod.yaml", RENAMED)
    prod = _document(home, "prod")
    code = split(home / NAME)
    assert code == 0
    said = capsys.readouterr().err
    assert "Not checked for env old" in said and "missing.yaml" in said
    assert "env prod" not in said
    assert _document(home, "prod") == prod


def test_a_dry_run_names_a_broken_environment_too(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(home / "overlays" / "old.yaml", BROKEN)
    before = digest(home)
    code = split(home / NAME, "--dry-run")
    assert code == 0
    assert "Not checked for env old" in capsys.readouterr().err
    assert digest(home) == before


def test_an_environment_of_a_copy_is_checked_where_the_copy_is(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    write(out / NAME, ROOT)
    write(out / "overlays" / "dev.yaml", INTO_A_MOVED_PART)
    before = digest(tmp_path)
    code = split(home / NAME, "--out", out)
    assert code == 1
    assert "for env dev" in capsys.readouterr().err
    assert digest(tmp_path) == before


# ── a text that ends in blanks ──────────────────────────────────────────


@pytest.mark.parametrize("parts", [None, "builds", "sql", "builds,sql"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("header", ["|", "|-", "|+", ">", ">-"])
@pytest.mark.parametrize(
    "tail",
    ["SELECT 1   ", "SELECT 1   \n", "SELECT 1\t\n  \n", "SELECT 1\n           ", "SELECT 1\n\n"],
    ids=["blanks", "then an empty line", "a tab, then blanks", "a line of blanks", "empty lines"],
)
def test_a_text_that_ends_in_blanks_is_split(
    tmp_path: Path, header: str, tail: str, newline: str, parts: Any
) -> None:
    text = ROOT.replace("sql: SELECT 1 AS id\n", f"sql: {header}\n        {tail}\n")
    path = write(tmp_path / NAME, text.replace("\n", newline))
    before = compose_contract(path).document
    code = split(path, *(["--parts", parts] if parts else []))
    assert code == 0
    assert compose_contract(path).document == before


@pytest.mark.parametrize("after", ["      parameters: {mode: full}\n", "    # a comment\n", ""])
def test_what_follows_a_text_that_ends_in_blanks_stays(tmp_path: Path, after: str) -> None:
    text = ROOT.replace("sql: SELECT 1 AS id\n", f"sql: |\n        SELECT 1   \n\n{after}")
    path = write(tmp_path / NAME, text)
    before = compose_contract(path).document
    assert before["builds"][0]["properties"]["sql"] == "SELECT 1   \n"
    code = split(path)
    assert code == 0
    assert compose_contract(path).document == before


# ── refusals, never "unexpected" ────────────────────────────────────────


def test_json_indented_with_tabs_is_split_under_any_suffix(tmp_path: Path) -> None:
    document = yaml.safe_load(ROOT)
    path = write(tmp_path / "loans.contract", json.dumps(document, indent="\t"))
    code = split(path)
    assert code == 0
    root = json.loads(path.read_text(encoding="utf-8"))
    assert "$ref" in root["builds"][0]
    assert compose_contract(path).document == document


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="permission bits do not stop this user",
)
@pytest.mark.parametrize("args", [(), ("--dry-run",)], ids=["real", "dry"])
@pytest.mark.parametrize("folder", ["fragments", "overlays"])
def test_a_folder_that_cannot_be_read_is_a_refusal(
    home: Path, capsys: pytest.CaptureFixture[str], folder: str, args: Any
) -> None:
    locked = home / folder
    locked.mkdir()
    before = files_of(home)
    locked.chmod(0)
    try:
        code = split(home / NAME, *args)
    finally:
        locked.chmod(0o755)
    assert code == 1
    said = capsys.readouterr().err
    assert "Split not written" in said and folder in said
    assert files_of(home) == before


@pytest.mark.parametrize("args", [(), ("--dry-run",)], ids=["real", "dry"])
@pytest.mark.parametrize(
    "file, out",
    [("afile", "afile"), ("afile", "afile/below"), ("out/fragments", "out")],
    ids=["the output", "above the output", "fragments"],
)
def test_a_file_where_a_directory_has_to_be_is_refused_by_the_dry_run_too(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], file: str, out: str, args: Any
) -> None:
    write(tmp_path / file, "x")
    before = digest(tmp_path)
    code = split(home / NAME, "--out", tmp_path / out, *args)
    assert code == 1
    said = capsys.readouterr().err
    assert "is not a directory" in said and Path(file).name in said
    assert digest(tmp_path) == before
