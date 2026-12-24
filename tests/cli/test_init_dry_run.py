# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid init --dry-run`` leaves no trace, and every mode refuses the same product folder."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import pytest

from fluid_build.cli import main

pytestmark = pytest.mark.unit

_MODES = {
    "quickstart": ["--quickstart"],
    "quickstart-snowflake": ["--quickstart", "--provider", "snowflake"],
    "template": ["--template", "customer-360"],
    "code-template": ["--template", "analytics"],
    "blueprint": ["--blueprint", "fluid.starter-gcp"],
    "blank": ["--blank"],
}


@pytest.fixture
def here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The working folder; the home folder is beside it, so both are watched."""
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    (home / ".fluid").mkdir(parents=True)  # every command makes it, whatever it does
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("COLUMNS", "1000")
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)
    return work


def _tree(root: Path) -> Dict[str, object]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("folder", [[], ["--dir", "new/place"], ["--dir", "there"]])
@pytest.mark.parametrize("mode", _MODES)
def test_a_dry_run_leaves_no_trace(mode: str, folder: List[str], here: Path, capfd) -> None:
    (here / "there").mkdir()
    before = _tree(here.parent)

    assert main(["init", "library", *_MODES[mode], *folder, "--dry-run", "--yes"]) == 0

    said = capfd.readouterr().out
    assert "would create" in said and "library/contract.fluid.yaml" in said
    assert ("new/place/library/" in said) is ("new/place" in folder)
    assert _tree(here.parent) == before


def test_a_dry_run_of_ai_mode_asks_nobody(here: Path, capfd, monkeypatch) -> None:
    from fluid_build.cli import forge, forge_ai

    monkeypatch.setattr(forge_ai, "_interactive", lambda _args: True)
    monkeypatch.setattr(
        forge, "run_ai_copilot_mode", lambda *_a, **_k: pytest.fail("AI mode ran"), raising=False
    )
    before = _tree(here.parent)

    assert main(["init", "library", "--yes", "--dry-run"]) == 0

    said = capfd.readouterr().out
    assert "Nothing was asked" in said and "fluid.workspace.yaml" in said
    assert "library/contract.fluid.yaml" in said
    assert main(["init", "library", "--yes", "--dry-run", "--dir", "new"]) == 0
    assert "  new/library/contract.fluid.yaml" in capfd.readouterr().out
    assert _tree(here.parent) == before


def test_a_dry_run_of_ai_mode_stops_where_the_run_stops(here: Path, monkeypatch, capfd) -> None:
    from fluid_build.cli import init
    from fluid_build.llm import providers

    monkeypatch.setattr(init, "_is_ai_configured", lambda: False)
    monkeypatch.setattr("fluid_build._optional.is_available", lambda _name: True)
    monkeypatch.setattr(providers, "ambiguous_keys_message", lambda _env: "keys of two providers")

    assert main(["init", "library", "--yes", "--dry-run"]) == 1
    assert "keys of two providers" in capfd.readouterr().out


def test_a_dry_run_of_ai_mode_with_nobody_there_is_one_of_the_template(here: Path, capfd) -> None:
    before = _tree(here.parent)
    assert main(["init", "library", "--yes", "--dry-run"]) == 0
    assert "library/contract.fluid.yaml" in capfd.readouterr().out
    assert _tree(here.parent) == before

    (here / "library").mkdir()
    (here / "library" / "README.md").write_text("mine", encoding="utf-8")
    assert main(["init", "library", "--yes", "--dry-run"]) == 1


def test_a_dry_run_looks_at_the_folder_it_names(here: Path, monkeypatch) -> None:
    """Not at the working folder, which has a contract."""
    from fluid_build.cli import init

    (here / "contract.fluid.yaml").write_text("name: mine\n", encoding="utf-8")
    asked = []
    monkeypatch.setattr(init, "find_workspace_root", lambda start: asked.append(start) or None)

    main(["init", "library", "--dir", "new", "--dry-run"])

    assert asked and set(asked) == {(here / "new").resolve()}


def test_a_dry_run_of_discover_reads_the_source_and_writes_nothing(here: Path, capfd) -> None:
    pytest.importorskip("duckdb")
    (here / "loans.csv").write_text("loan_id,member\n1,Ada\n", encoding="utf-8")
    before = _tree(here.parent)

    source = f"file://{here / 'loans.csv'}"
    assert main(["init", "--discover", source, "--dir", "out", "--dry-run", "--yes"]) == 0

    said = capfd.readouterr().out
    assert "contract.loans.fluid.yaml  (2 cols)" in said and "would write 1 contract(s)" in said
    assert _tree(here.parent) == before


def test_an_unknown_template_fails_in_a_dry_run_too(here: Path, capfd) -> None:
    assert main(["init", "library", "--template", "no-such", "--dry-run"]) == 1
    assert "no-such" in capfd.readouterr().out


@pytest.mark.parametrize("folder", ["notes.txt/sub", "out/new"])
@pytest.mark.parametrize("what", [["--blank"], ["--discover", "file://loans.csv"]])
def test_a_dry_run_refuses_a_place_the_run_could_not_use(
    what: List[str], folder: str, here: Path, capfd
) -> None:
    pytest.importorskip("duckdb")
    (here / "loans.csv").write_text("loan_id\n1\n", encoding="utf-8")
    (here / "notes.txt").write_text("mine", encoding="utf-8")
    (here.parent / "elsewhere").mkdir()
    (here / "out").symlink_to(here.parent / "elsewhere")
    what = [item.replace("file://", f"file://{here}/") for item in what]
    before = _tree(here.parent)

    code = main(["init", "library", *what, "--dir", folder, "--dry-run", "--yes"])

    # A folder reached through a link is refused by init's own --dir and not by --discover,
    # which follows it, as each does without --dry-run.
    assert (code == 0) is (folder == "out/new" and what[0] == "--discover")
    assert _tree(here.parent) == before


def test_demo_takes_a_fresh_repository_too(here: Path) -> None:
    (here / "shelf" / ".git").mkdir(parents=True)

    assert main(["demo", "shelf", "--no-run"]) == 0
    assert (here / "shelf" / "contract.fluid.yaml").is_file()


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
@pytest.mark.parametrize("mode", _MODES)
def test_every_mode_refuses_a_folder_that_is_not_empty(
    mode: str, dry: List[str], here: Path, capfd
) -> None:
    (here / "library").mkdir()
    (here / "library" / "README.md").write_text("mine", encoding="utf-8")

    assert main(["init", "library", *_MODES[mode], *dry, "--yes"]) == 1

    assert "is not empty" in "".join(capfd.readouterr())
    assert _tree(here / "library") == {"README.md": b"mine"}


@pytest.mark.parametrize("mode", _MODES)
def test_every_mode_takes_a_fresh_repository(mode: str, here: Path) -> None:
    (here / "library" / ".git").mkdir(parents=True)
    (here / "library" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    assert main(["init", "library", *_MODES[mode], "--yes", "--quiet"]) == 0

    assert (here / "library" / "contract.fluid.yaml").is_file()
    assert (here / "library" / ".git" / "HEAD").is_file()


def test_a_dry_run_names_every_file_the_template_writes(here: Path, capfd) -> None:
    assert main(["init", "library", "--template", "customer-360", "--dry-run"]) == 0
    said = {line.strip() for line in capfd.readouterr().out.splitlines()}

    assert main(["init", "library", "--template", "customer-360", "--quiet"]) == 0

    wrote = {
        f"library/{name}" for name, data in _tree(here / "library").items() if data is not None
    }
    assert wrote and wrote <= said
