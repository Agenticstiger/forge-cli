# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Output that sits next to an already masked sink is masked the same way.

The text an engine stage returns, the failure text of a build runner, the tables of the
marketplace, the recorded git remote, the tables of ``doctor``, a few one-line error echoes, the
Markdown apply report and the handlers of the logging set-up print or return text without a
registered value, a ``password=`` value or a URL password. Exceptions and raw attributes keep
what they were given.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
KEYED_VALUE = "Hunter2value9"  # pragma: allowlist secret
URL = "postgres://svc:Hunter2value9@db.example.net/app"  # pragma: allowlist secret
TEXT = f"saw {HELD} and {KEYED} and {URL}"


@pytest.fixture(autouse=True)
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _absent(text: str) -> None:
    assert HELD not in text, text
    assert KEYED_VALUE not in text, text


# -- a: engine stage results --------------------------------------------------------------


def _fake_stage(body):
    return SimpleNamespace(__name__="fluid_build.cli.fake_stage_for_masking", run=body)


async def _run(stage, **kwargs):
    from fluid_build.engine import _run_sync_stage

    return await _run_sync_stage("fake", stage, argparse.Namespace(), **kwargs)


@pytest.mark.asyncio
async def test_engine_stage_result_text_is_masked_and_json_stays_valid():
    def body(_ns, _log):
        print(TEXT)
        print(TEXT, file=sys.stderr)
        return 0

    result = await _run(_fake_stage(body))

    assert result.stdout == TEXT + "\n"
    _absent(result.stderr)
    assert "saw" in result.stderr

    def json_body(_ns, _log):
        print(json.dumps({"id": "dp-1", "note": f"x {KEYED}", "other": HELD}))
        return 0

    parsed = await _run(_fake_stage(json_body))
    assert json.loads(parsed.stdout)["other"] == HELD
    assert json.loads(parsed.stdout)["id"] == "dp-1"


@pytest.mark.asyncio
async def test_engine_artifact_read_error_text_is_masked():
    failure = RuntimeError(TEXT)

    def readback(_code, _ns):
        raise failure

    result = await _run(_fake_stage(lambda _n, _l: 0), read_artifacts=readback)

    text = result.artifacts["__artifact_read_error__"]
    _absent(text)
    assert text.startswith("RuntimeError: saw")
    assert HELD in str(failure)


@pytest.mark.asyncio
async def test_engine_validate_parse_error_excerpt_is_masked(monkeypatch):
    from fluid_build import engine
    from fluid_build.cli import validate as stage

    def body(_ns, _log):
        print(f"not json {TEXT}")
        return 0

    monkeypatch.setattr(stage, "run", body)

    result = await engine.validate("c.fluid.yaml")

    assert "report_parse_error" in result.artifacts
    _absent(result.artifacts["report_raw_excerpt"])
    _absent(result.artifacts["report_parse_error"])
    assert result.stdout == f"not json {TEXT}\n"


@pytest.mark.asyncio
async def test_engine_publish_result_text_is_masked(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, MagicMock

    from fluid_build import engine

    async def publish(**_kwargs):
        print(TEXT)
        print(TEXT, file=sys.stderr)
        return SimpleNamespace(success=True)

    monkeypatch.setattr("fluid_build.cli.publish.publish_contract", AsyncMock(side_effect=publish))
    monkeypatch.setattr("fluid_build.config_manager.FluidConfig", MagicMock())
    contract = tmp_path / "c.fluid.yaml"
    contract.write_text("kind: DataProduct\n")

    result = await engine.publish(contract, catalog="dev")

    assert result.stdout == TEXT + "\n"
    _absent(result.stderr)


# -- b: build runner failure text ---------------------------------------------------------


def test_failed_run_result_masks_the_error_text():
    from fluid_build.build_runners._acquisition_common import failed_run_result

    ctx = SimpleNamespace(run_id="r-1")

    result = failed_run_result(ctx, engine="x", started_at="t", t_start=0.0, err=f"boom {TEXT}")

    _absent(result.error)
    assert result.error.startswith("boom saw")


def test_failed_run_result_keeps_clean_text():
    from fluid_build.build_runners._acquisition_common import failed_run_result

    result = failed_run_result(
        SimpleNamespace(run_id="r-1"), engine="x", started_at="t", t_start=0.0, err="no rows"
    )

    assert result.error == "no rows"


def test_meltano_stderr_excerpt_masks_before_it_cuts():
    from fluid_build.build_runners.meltano import runner

    stderr = "x" * 495 + HELD + " tail"

    excerpt = runner._stderr_excerpt(stderr)

    assert HELD[:4] not in excerpt
    assert len(excerpt) <= 500
    assert runner._stderr_excerpt("short note") == "short note"


# -- c: marketplace tables ----------------------------------------------------------------


@pytest.fixture
def wide(monkeypatch):
    """A marketplace console wide enough that a cell is not cut with an ellipsis."""
    from rich.console import Console

    from fluid_build.cli import marketplace

    monkeypatch.setenv("COLUMNS", "300")
    monkeypatch.setattr(marketplace, "console", Console(width=300))


def _blueprint():
    return {
        "id": "bp-1",
        "name": f"name {TEXT}",
        "category": f"cat {HELD}",
        "version": "1.0",
        "labels": {"maturity": f"m {HELD}", "license": f"l {HELD}"},
        "author": {"name": f"a {HELD}", "organization": f"o {HELD}"},
        "state": f"s {HELD}",
        "description": f"d {TEXT}",
        "tags": [f"t {HELD}", "plain"],
        "spec": {
            "parameters": [
                {
                    "name": f"p {HELD}",
                    "type": f"ty {HELD}",
                    "description": f"pd {KEYED}",
                    "required": True,
                }
            ]
        },
        "contract_template": f"note: {TEXT}\nid: demo\n",
        "source": "bundled",
    }


def test_marketplace_search_table_masks_the_cells(wide, monkeypatch, capsys):
    from fluid_build.cli import marketplace

    monkeypatch.setattr(marketplace, "_bundled_blueprints_matching", lambda args: [_blueprint()])
    args = SimpleNamespace(
        format="table",
        query=None,
        category=None,
        tags=None,
        maturity=None,
        state=None,
        limit=10,
        sort="name",
    )

    assert marketplace.search_blueprints(args, logging.getLogger("t"), None) == 0

    out = capsys.readouterr().out
    _absent(out)
    assert "bp-1" in out and "Blueprint Marketplace" in out


def test_marketplace_info_masks_every_table_and_the_typed_id(wide, monkeypatch, capsys):
    from fluid_build.cli import _market_bundled_blueprints as bundled
    from fluid_build.cli import marketplace

    monkeypatch.setattr(bundled, "is_bundled", lambda _id: True)
    monkeypatch.setattr(bundled, "get_bundled_blueprint", lambda _id: _blueprint())
    args = SimpleNamespace(blueprint_id=f"[bold]x[/bold] {KEYED}", show_template=True, version=None)

    assert marketplace.show_blueprint_info(args, logging.getLogger("t"), "https://example.net") == 0

    out = capsys.readouterr().out
    _absent(out)
    assert "[bold]x[/bold]" in out
    assert "Parameters" in out and "Tags:" in out and "Contract Template" in out


def test_marketplace_instantiate_prints_the_typed_id_as_written(
    wide, monkeypatch, tmp_path, capsys
):
    from fluid_build.cli import _market_bundled_blueprints as bundled
    from fluid_build.cli import marketplace

    monkeypatch.setattr(bundled, "is_bundled", lambda _id: True)
    monkeypatch.setattr(bundled, "get_bundled_blueprint", lambda _id: _blueprint())
    monkeypatch.setattr(bundled, "render_bundled_contract", lambda _bp, _p: {"id": "demo"})
    args = SimpleNamespace(
        blueprint_id=f"[bold]x[/bold] {KEYED}",
        params="{}",
        interactive=False,
        output=None,
        submit=False,
    )

    assert marketplace.instantiate_blueprint(args, logging.getLogger("t"), "https://x.net") == 0

    out = capsys.readouterr().out
    _absent(out)
    assert "[bold]x[/bold]" in out


# -- d: recorded git remote ---------------------------------------------------------------


def test_git_info_repo_drops_userinfo_query_and_fragment(monkeypatch):
    from fluid_build.observability import git

    def fake_run(cmd, **_kwargs):
        remote = "https://svc:Hunter2value9@git.example.net/team/repo.git?token=abc#frag\n"  # pragma: allowlist secret
        out = remote if "remote.origin.url" in cmd else "main\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(git.subprocess, "run", fake_run)

    info = git.get_git_info(Path("."))

    assert info["repo"] == "https://git.example.net/team/repo.git"


def test_git_info_repo_keeps_a_clean_remote(monkeypatch):
    from fluid_build.observability import git

    def fake_run(cmd, **_kwargs):
        out = "git@git.example.net:team/repo.git\n" if "remote.origin.url" in cmd else "main\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(git.subprocess, "run", fake_run)

    assert git.get_git_info(Path("."))["repo"] == "git@git.example.net:team/repo.git"


# -- e: doctor tables ---------------------------------------------------------------------


def test_doctor_env_table_masks_the_value(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "300")
    from fluid_build.cli import doctor

    name = doctor.ENV_KILL_SWITCHES[0][0]
    monkeypatch.setenv(name, f"[red]{KEYED} {HELD}")

    assert doctor._run_env_listing(argparse.Namespace(json=False), logging.getLogger("t")) == 0

    out = capsys.readouterr().out
    _absent(out)
    assert "[red]" in out


def test_doctor_feature_table_masks_the_details(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "300")
    from fluid_build.cli import doctor

    checks = [
        {
            "check": "demo",
            "category": "x",
            "status": "ok",
            "ok": True,
            "details": f"see [extra] {TEXT}",
        }
    ]

    doctor._print_feature_checks(checks, verbose=True)

    out = capsys.readouterr().out
    _absent(out)
    assert "[extra]" in out


# -- f: sibling lines ---------------------------------------------------------------------


def test_odcs_import_cli_error_message_is_masked(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from fluid_build.cli import odcs
    from fluid_build.cli._common import CLIError

    source = tmp_path / "c.odcs.yaml"
    source.write_text("a: 1\n", encoding="utf-8")

    def refuse(self, _path):
        raise CLIError(1, f"outside the folder {TEXT}")

    monkeypatch.setattr(odcs.OdcsProvider, "import_contract", refuse)

    output = CliRunner().invoke(odcs.import_command, [str(source)]).output

    assert "Import failed:" in output
    _absent(output)


def test_mcp_artifact_resource_error_is_masked(monkeypatch):
    from fluid_build._mcp_compat import get_resource_error
    from fluid_build.cli.mcp import artifacts, server

    captured = {}

    class App:
        def resource(self, *_a, **_k):
            def register(function):
                captured["read"] = function
                return function

            return register

    def unknown(_id):
        raise LookupError(f"unknown {TEXT}")

    monkeypatch.setattr(artifacts, "read", unknown)
    server._register_artifact_resource(App())

    with pytest.raises(get_resource_error()) as caught:
        captured["read"]("a-1")

    _absent(str(caught.value))
    assert "unknown" in str(caught.value)


def test_bundle_json_name_clash_message_is_masked(tmp_path, capsys):
    from fluid_build.cli import bundle

    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(
        "fluidVersion: 0.7.1\nkind: DataProduct\nid: example.orders\nname: orders\n"
        f'"{KEYED} {HELD}":\n  1: a\n  "1": b\n',
        encoding="utf-8",
    )
    args = argparse.Namespace(
        contract=str(contract),
        out="-",
        env=None,
        format="json",
        sign=False,
        sign_key=None,
        attest=False,
        verbose=False,
    )

    code = bundle.run(args, logging.getLogger("t"))

    err = capsys.readouterr().err
    assert code == 2 and "cannot write this contract" in err
    _absent(err)


def test_markdown_apply_report_masks_the_contract_path_and_environment(tmp_path):
    from fluid_build.cli._apply_reports import _generate_markdown_report
    from fluid_build.cli.orchestration import ExecutionContext, ExecutionPlan

    plan = ExecutionPlan(
        contract_path=f"contract.fluid.yaml?{KEYED}", environment=f"dev {HELD}", phases=[]
    )
    context = ExecutionContext(
        execution_id="run-1", contract={}, plan=plan, state_file=tmp_path / "s.json"
    )
    report = tmp_path / "report.md"

    _generate_markdown_report({"success": True, "phases": []}, report, context)

    text = report.read_text(encoding="utf-8")
    _absent(text)
    assert "contract.fluid.yaml" in text and "run-1" in text


def test_cli_error_docs_link_is_masked(capsys):
    from fluid_build.cli.core import FluidCLIError
    from fluid_build.cli.errors import ActionableError, format_actionable_error

    docs = f"https://example.net/docs?{KEYED}&k={HELD}"
    buffer = io.StringIO()
    from rich.console import Console

    console = Console(file=buffer, width=300, force_terminal=False, color_system=None)
    FluidCLIError(1, "demo_failure", "refused", docs_url=docs).format_for_user(console)
    _absent(buffer.getvalue())
    assert "Documentation:" in buffer.getvalue()

    error = ActionableError("refused", fix="retry", docs_url=docs)
    _absent(format_actionable_error(error))
    assert "Docs:" in format_actionable_error(error)


def test_actionable_error_panel_masks_the_docs_link():
    from rich.console import Console

    from fluid_build.cli.errors import ActionableError, print_actionable_error

    buffer = io.StringIO()
    console = Console(file=buffer, width=300, force_terminal=False, color_system=None)
    docs = f"https://example.net/docs?{KEYED}&k={HELD}"

    print_actionable_error(ActionableError("refused", fix="retry", docs_url=docs), console=console)

    _absent(buffer.getvalue())
    assert "Docs:" in buffer.getvalue()


# -- g: logging set-up handlers -----------------------------------------------------------


def _handler_text(handler: logging.Handler) -> str:
    """What the handler writes for one record: its file's text, or a stream it is given."""
    record = logging.LogRecord("t", logging.ERROR, __file__, 1, "msg %s", (TEXT,), None)
    if isinstance(handler, logging.FileHandler):
        handler.handle(record)
        handler.flush()
        return Path(handler.baseFilename).read_text(encoding="utf-8")
    buffer = io.StringIO()
    handler.stream = buffer  # type: ignore[attr-defined]
    handler.handle(record)
    return buffer.getvalue()


@pytest.fixture
def restore_logging():
    saved = {name: (list(l.handlers), l.level, list(l.filters)) for name, l in _loggers()}
    yield
    for name, (handlers, level, filters) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.filters[:] = filters


def _loggers():
    return [("", logging.getLogger()), ("fluid.cli", logging.getLogger("fluid.cli"))]


def test_structured_logging_handlers_mask_the_records(tmp_path, restore_logging):
    from fluid_build import structured_logging

    root = structured_logging.configure_structured_logging(
        level="INFO", log_file=str(tmp_path / "run.log"), json_output=True
    )

    assert len(root.handlers) == 2
    for handler in root.handlers:
        text = _handler_text(handler)
        _absent(text)
        assert "saw" in text


def test_cli_logging_handlers_mask_the_records(tmp_path, restore_logging):
    from fluid_build.cli import _logging

    logger = _logging.setup_logging("INFO", str(tmp_path / "cli.log"))

    assert len(logger.handlers) == 2
    for handler in logger.handlers:
        text = _handler_text(handler)
        _absent(text)
        assert "saw" in text
