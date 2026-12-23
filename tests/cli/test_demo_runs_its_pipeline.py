# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid demo`` runs the pipeline it promises, and fails when the pipeline fails.

The demo called ``fluid apply`` with a hand-written argument object. Every option apply
gained later was missing from it, so the run crashed with "'ApplyArgs' object has no
attribute 'config_override'", and the demo printed "Your data product is ready!" with exit 0.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from fluid_build.cli import build_parser
from fluid_build.cli._common import CLIError

LOG = logging.getLogger("test.demo_pipeline")


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("FLUID_ENV", "FLUID_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FLUID_NONINTERACTIVE", "1")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


def _demo(*flags: str) -> int:
    args = build_parser().parse_args(["demo", *flags])
    return args.func(args, LOG)


def test_the_demo_lands_its_exposes(workdir: Path, capsys: pytest.CaptureFixture) -> None:
    duckdb = pytest.importorskip("duckdb")
    assert _demo() == 0
    landed = sorted((workdir / "fluid-demo" / "output").glob("*.parquet"))
    assert [p.stem for p in landed] == ["customer_360", "high_value_customers"]
    for path in landed:
        rows = duckdb.connect().execute("SELECT count(*) FROM read_parquet(?)", [str(path)])
        assert rows.fetchall()[0][0] > 0, path
    out = capsys.readouterr().out
    assert "Could not auto-run" not in out
    for path in landed:  # and the success panel names each file
        assert f"output/{path.name}" in out
    # Everything the run wrote is in the project, and the caller's folder is as it was.
    assert [p.name for p in workdir.iterdir()] == ["fluid-demo"]
    assert Path.cwd() == workdir


@pytest.mark.parametrize("failure", [3, RuntimeError("the engine stopped")])
def test_a_failed_pipeline_fails_the_demo(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, failure: object
) -> None:
    def apply_run(*_args: object) -> int:
        if isinstance(failure, Exception):
            raise failure
        return int(str(failure))

    monkeypatch.setattr("fluid_build.cli.apply.run", apply_run)
    assert _demo() == (failure if isinstance(failure, int) else 1)
    out = capsys.readouterr().out
    assert "Your data product is ready" not in out
    assert "Demo ready" not in out
    assert "Could not auto-run pipeline" in out
    assert Path.cwd() == workdir


def test_a_typed_error_of_apply_reaches_the_cli(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The CLI prints its cause and fix, and exits with its code: 1 and a bare slug hid both."""

    def refuse(*_args: object) -> int:
        raise CLIError(2, "provider_blocked_by_policy", {"error": "local is blocked"})

    monkeypatch.setattr("fluid_build.cli.apply.run", refuse)
    with pytest.raises(CLIError) as raised:
        _demo()
    assert raised.value.exit_code == 2
    out = capsys.readouterr().out
    assert "Could not auto-run pipeline" in out
    assert "Your data product is ready" not in out
    assert Path.cwd() == workdir


def test_a_name_with_a_space_names_the_folder_it_makes(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr("fluid_build.cli.apply.run", lambda *_a: 1)
    assert _demo("My Demo") == 1
    assert [p.name for p in workdir.iterdir()] == ["my-demo"]
    out = capsys.readouterr().out
    assert "rm -rf my-demo" in out
    assert "My Demo" not in out


def test_no_run_skips_the_pipeline(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fluid_build.cli.apply.run", lambda *_a: pytest.fail("the pipeline ran"))
    assert _demo("--no-run") == 0
    assert not (workdir / "fluid-demo" / "output").exists()
