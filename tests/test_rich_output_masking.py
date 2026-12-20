# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Text a command prints through a Rich console is masked, as the plain console masks it.

A table cell, a status line or a one-line error handler quotes a value or the message of an
exception. Each is masked with the redactor the console uses and shown as written: a bracketed
word in it is kept, not read as markup.
"""

from __future__ import annotations

import io
import logging
import types

import pytest
from rich.console import Console

pytestmark = pytest.mark.unit

HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
URL = "postgres://svc:Hunter2value9@db.example.net/app"  # pragma: allowlist secret
PASSWORD = "Hunter2value9"  # pragma: allowlist secret
#: One line carrying all three shapes and a bracketed word that is text, not markup.
MIXED = f"failed [step] with {HELD} and {KEYED} at {URL}"


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _flat(text: str) -> str:
    """``text`` without whitespace, so a line a console wrapped still compares."""
    return "".join(text.split())


def _assert_masked(out: str) -> None:
    assert HELD not in out, out
    assert PASSWORD not in out, out
    assert "REDACTED" in out or "redacted" in out, out


def _quiet_console() -> "tuple[Console, io.StringIO]":
    buffer = io.StringIO()
    return Console(file=buffer, width=400, color_system=None, force_terminal=False), buffer


# --- doctor: the store backend table and the secrets table ---------------------------------


def test_store_backend_table_masks_the_backend_value(held, capsys, monkeypatch):
    from fluid_build.cli import doctor

    monkeypatch.setenv("COLUMNS", "300")
    doctor._print_store_backend_status(
        {"env": f"{URL}?{KEYED}", "class": "(unknown)", "location": "", "status": "ok"}
    )

    out = capsys.readouterr().out
    assert PASSWORD not in out, out
    assert "db.example.net" in out


def test_store_backend_table_masks_the_probe_text(held, capsys, monkeypatch):
    from fluid_build.cli import doctor

    monkeypatch.setenv("COLUMNS", "300")
    doctor._print_store_backend_status({"env": "sqlite", "status": f"refused: {HELD}"})

    assert HELD not in capsys.readouterr().out


def test_store_backend_table_with_nothing_to_mask_is_unchanged(capsys, monkeypatch):
    from fluid_build.cli import doctor

    monkeypatch.setenv("COLUMNS", "300")
    doctor._print_store_backend_status(
        {"env": "sqlite", "class": "SqliteStore", "location": "work", "status": "ready"}
    )

    out = capsys.readouterr().out
    assert "sqlite" in out and "SqliteStore" in out and "ready" in out
    assert "work" in out


def test_secrets_table_masks_the_vault_and_token_text(held, capsys, monkeypatch):
    from fluid_build.cli import doctor

    monkeypatch.setenv("COLUMNS", "300")
    doctor._print_secrets_status(
        {
            "schemes_enabled": ["env"],
            "vault": {
                "configured": True,
                "address": URL,
                "auth_method": "token",
                "error": f"the store answered {HELD}",
                "token_error": f"rejected {KEYED}",
            },
        }
    )

    out = capsys.readouterr().out
    assert HELD not in out, out
    assert PASSWORD not in out, out
    assert "db.example.net" in out


def test_secrets_table_masks_a_status_error(held, capsys, monkeypatch):
    from fluid_build.cli import doctor

    monkeypatch.setenv("COLUMNS", "300")
    doctor._print_secrets_status({"error": f"could not read {HELD}"})

    assert HELD not in capsys.readouterr().out


# --- orchestration: the log methods --------------------------------------------------------


def _engine(console):
    from fluid_build.cli import orchestration

    logger = logging.getLogger("rich_masking.orchestration")
    logger.handlers.clear()
    logger.propagate = False
    records: list = []

    class Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger.addHandler(Collect())
    logger.setLevel(logging.DEBUG)
    engine = object.__new__(orchestration.FluidOrchestrationEngine)
    engine.context = types.SimpleNamespace(console=console, logger=logger)
    return orchestration.FluidOrchestrationEngine, engine, records


@pytest.mark.parametrize(
    "method", ["_log_phase", "_log_success", "_log_info", "_log_warning", "_log_error"]
)
def test_orchestration_console_log_masks_and_keeps_brackets(held, method):
    console, buffer = _quiet_console()
    cls, stub, _records = _engine(console)

    getattr(cls, method)(stub, MIXED)

    out = buffer.getvalue()
    _assert_masked(out)
    assert "[step]" in out
    assert "db.example.net" in out


@pytest.mark.parametrize("method", ["_log_phase", "_log_success", "_log_info"])
def test_orchestration_console_log_of_clean_text_is_unchanged(method):
    console, buffer = _quiet_console()
    cls, stub, _records = _engine(console)

    getattr(cls, method)(stub, "step one done")

    assert "step one done" in buffer.getvalue()


@pytest.mark.parametrize(
    "method", ["_log_phase", "_log_success", "_log_info", "_log_warning", "_log_error"]
)
def test_orchestration_logger_log_masks(held, method):
    cls, stub, records = _engine(None)

    getattr(cls, method)(stub, MIXED)

    assert len(records) == 1
    _assert_masked(records[0])


# --- forge engine: the error lines ---------------------------------------------------------


def _forge(monkeypatch):
    from fluid_build.forge.core import engine

    monkeypatch.setattr(engine, "logger", logging.getLogger("rich_masking.forge"))
    return engine.ForgeEngine(console=Console(file=io.StringIO()), auto_init_registries=False)


def test_forge_run_with_config_masks_the_error(held, capsys, monkeypatch):
    forge = _forge(monkeypatch)

    def refuse():
        raise RuntimeError(MIXED)

    monkeypatch.setattr(forge, "_validate_configuration", refuse)

    assert forge.run_with_config({}) is False

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_forge_pipeline_and_generation_errors_mask(held, capsys, monkeypatch):
    from fluid_build.forge.core import engine

    forge = _forge(monkeypatch)

    def refuse(*_a, **_k):
        raise RuntimeError(MIXED)

    monkeypatch.setattr(forge, "_create_generation_context", refuse)
    assert forge._execute_generation() is False
    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out

    monkeypatch.setattr(engine, "IntPrompt", types.SimpleNamespace(ask=refuse))
    assert forge._configure_pipeline_options() is False
    _assert_masked(capsys.readouterr().out)


def test_forge_validation_lines_mask_each_entry(held, capsys, monkeypatch):
    forge = _forge(monkeypatch)
    forge.project_config.update({"provider": MIXED, "template": "t"})

    assert forge._validate_configuration() is False

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


# --- publish: the results table and the catalog table --------------------------------------


def test_publish_results_table_masks_the_failure_text(held):
    from fluid_build.cli import publish
    from fluid_build.providers.catalogs.base import PublishResult

    console, buffer = _quiet_console()
    result = PublishResult(
        success=False, catalog_id="cat", asset_id="asset", error=MIXED, details={}
    )

    publish.format_results([result], "text", console)

    out = buffer.getvalue()
    _assert_masked(out)
    assert "[step]" in out


def test_publish_results_table_of_a_success_is_unchanged():
    from fluid_build.cli import publish
    from fluid_build.providers.catalogs.base import PublishResult

    console, buffer = _quiet_console()
    result = PublishResult(
        success=True, catalog_id="cat", asset_id="asset", details={"summary": "[2] rows"}
    )

    publish.format_results([result], "text", console)

    assert "[2] rows" in buffer.getvalue()


def test_publish_catalog_list_masks_the_endpoint(held, capsys, monkeypatch, tmp_path):
    import asyncio

    from fluid_build.cli import publish

    class Config:
        def get_catalog_config(self):
            return {"main": {"endpoint": f"{URL}?{KEYED}", "auth": {"type": "token"}}}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "300")
    monkeypatch.setattr(publish, "FluidConfig", Config)
    args = types.SimpleNamespace(list_catalogs=True, env=None, auto_approve_access=False)

    assert asyncio.run(publish.run_async(args, logging.getLogger("rich_masking.publish"))) == 0

    out = capsys.readouterr().out
    assert PASSWORD not in out, out
    assert "db.example.net" in out


# --- marketplace ---------------------------------------------------------------------------


def _http_failure(body: str):
    import httpx

    class Failure(httpx.HTTPError):
        pass

    error = Failure("failed")
    error.response = types.SimpleNamespace(status_code=500, text=body)
    return error


def test_marketplace_error_text_is_masked(held):
    from fluid_build.cli import marketplace

    text = marketplace._format_marketplace_error(_http_failure(MIXED))

    _assert_masked(text)
    assert "HTTP 500" in text
    assert marketplace._format_marketplace_error(RuntimeError(KEYED)).count(PASSWORD) == 0


def test_marketplace_error_text_of_a_timeout_is_unchanged():
    import httpx

    from fluid_build.cli import marketplace

    text = marketplace._format_marketplace_error(httpx.ReadTimeout("slow"))

    assert text.startswith("Marketplace API request timed out after ")


def test_marketplace_info_masks_the_failure_line(held, capsys, monkeypatch):
    from fluid_build.cli import marketplace

    def refuse(*_a, **_k):
        raise _http_failure(MIXED)

    monkeypatch.setattr(marketplace, "_marketplace_get", refuse)
    monkeypatch.setattr(marketplace, "console", Console(width=400))
    args = types.SimpleNamespace(blueprint_id="not-bundled-blueprint", version=None)

    assert marketplace.show_blueprint_info(args, logging.getLogger("rich_masking.mp"), "u") == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_marketplace_command_masks_the_unexpected_error(held, capsys, monkeypatch):
    from fluid_build.cli import marketplace

    def refuse(*_a, **_k):
        raise RuntimeError(MIXED)

    monkeypatch.setattr(marketplace, "get_api_url", refuse)
    monkeypatch.setattr(marketplace, "console", Console(width=400))
    args = types.SimpleNamespace(marketplace_action="info", blueprint_id="x", version=None)

    assert marketplace.run(args, logging.getLogger("rich_masking.mp")) == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_marketplace_fallback_notices_mask_the_address(held, capsys, monkeypatch):
    from fluid_build.cli import marketplace

    class Client:
        url = f"{URL}?{KEYED}"

        def get_marketplace_url(self):
            return None

    monkeypatch.delenv("FLUID_API_URL", raising=False)
    monkeypatch.setattr(marketplace, "get_command_center_client", lambda **_k: Client())
    monkeypatch.setattr(marketplace, "console", Console(width=600))

    try:
        marketplace.get_api_url(logging.getLogger("rich_masking.mp"), required=False)
    except Exception:  # noqa: BLE001 - only the notice printed first is read
        pass

    out = capsys.readouterr().out
    assert PASSWORD not in out, out


# --- one-line handlers ---------------------------------------------------------------------


def test_ide_integration_setup_masks_the_error(held, tmp_path):
    from fluid_build.cli import ide

    console, buffer = _quiet_console()
    blocker = tmp_path / KEYED
    blocker.write_text("x")
    stub = types.SimpleNamespace(console=console, config_dir=blocker)

    assert ide.IDEIntegration.setup_vscode_extension(stub) is False

    out = buffer.getvalue()
    assert PASSWORD not in out, out


def test_ide_shell_completion_masks_the_error(held):
    from fluid_build.cli import ide

    console, buffer = _quiet_console()

    def refuse(_shell):
        raise RuntimeError(MIXED)

    stub = types.SimpleNamespace(console=console, _generate_completion_script=refuse)

    assert ide.IDEIntegration.install_shell_completion(stub, "bash") is False

    out = buffer.getvalue()
    _assert_masked(out)
    assert "[step]" in out


def test_ide_run_masks_the_error(held, capsys, monkeypatch):
    from fluid_build.cli import ide

    def refuse():
        raise RuntimeError(MIXED)

    monkeypatch.setattr(ide, "IDEIntegration", refuse)

    assert ide.run(types.SimpleNamespace(ide_action="setup"), logging.getLogger("x")) == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_ide_completions_and_validation_mask_the_error(held, capsys, tmp_path):
    from fluid_build.cli import ide

    missing = str(tmp_path / KEYED)
    logger = logging.getLogger("x")
    args = types.SimpleNamespace(lsp_action="completions", file=missing, line=1, column=1)

    assert ide.handle_language_server(args, types.SimpleNamespace(), logger) == 1
    assert PASSWORD not in capsys.readouterr().out

    args = types.SimpleNamespace(file=missing)
    assert ide.handle_file_validation(args, types.SimpleNamespace(), logger) == 1
    assert PASSWORD not in capsys.readouterr().out


def test_workspace_initialize_masks_the_error(held):
    from fluid_build.cli import workspace

    class Unopenable:
        def __fspath__(self):
            raise RuntimeError(MIXED)

    console, buffer = _quiet_console()
    stub = types.SimpleNamespace(console=console, db_path=Unopenable())

    assert workspace.WorkspaceManager.initialize_workspace(stub, "n", "d", "o") is False

    out = buffer.getvalue()
    _assert_masked(out)
    assert "[step]" in out


def test_workspace_run_masks_the_error(held, capsys, monkeypatch):
    from fluid_build.cli import workspace

    def refuse():
        raise RuntimeError(MIXED)

    monkeypatch.setattr(workspace, "WorkspaceManager", refuse)

    args = types.SimpleNamespace(workspace_action="info")
    assert workspace.run(args, logging.getLogger("x")) == 1

    _assert_masked(capsys.readouterr().out)


def test_init_pipeline_run_failure_masks_the_error(held, capsys, monkeypatch, tmp_path):
    from fluid_build.cli import apply, init

    def refuse(*_a, **_k):
        raise RuntimeError(MIXED)

    monkeypatch.setattr(apply, "run", refuse)
    monkeypatch.setattr(init, "console", Console(width=400))

    init.run_local_pipeline(tmp_path, logging.getLogger("x"))

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_init_template_copy_failure_masks_the_error(held, capsys, monkeypatch, tmp_path):
    from fluid_build.cli import init

    def refuse(*_a, **_k):
        raise RuntimeError(MIXED)

    monkeypatch.setattr(init, "console", Console(width=400))
    monkeypatch.setattr(init.shutil, "copy2", refuse)

    assert init.copy_template(tmp_path / "out", "customer-360", logging.getLogger("x")) is False

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_demo_failure_masks_the_error(held, capsys, monkeypatch, tmp_path):
    from fluid_build.cli import _init_modes, init

    def refuse(*_a, **_k):
        raise RuntimeError(MIXED)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(init, "console", Console(width=400))
    monkeypatch.setattr(init, "copy_template", refuse)
    args = types.SimpleNamespace(
        name="demo-product", dry_run=False, no_run=True, provider="local", no_dag=True
    )

    assert _init_modes.demo_mode(args, logging.getLogger("x")) == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_import_scan_failure_masks_the_error(held, capsys, monkeypatch, tmp_path):
    from fluid_build.cli import import_cmd

    class Detector:
        def scan(self, *_a, **_k):
            raise RuntimeError(MIXED)

    monkeypatch.setattr(import_cmd, "detect_project_type", lambda _p: Detector())
    monkeypatch.setattr(import_cmd, "console", Console(width=400))
    args = types.SimpleNamespace(
        path=str(tmp_path), source=str(tmp_path), target=str(tmp_path), provider="local", yes=True
    )

    assert import_cmd._run_directory_scan_import(args, logging.getLogger("x")) == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out


def test_auth_status_masks_the_error_message(held, capsys, monkeypatch):
    import asyncio

    from fluid_build.cli import auth

    result = types.SimpleNamespace(status=auth.AuthStatus.ERROR, user_info={}, error_message=MIXED)

    class Manager:
        async def check_auth(self, _provider):
            return result

    monkeypatch.setenv("COLUMNS", "400")
    asyncio.run(auth.handle_status("gcp", Manager(), logging.getLogger("x")))

    out = capsys.readouterr().out
    _assert_masked(out)
    assert "[step]" in out
