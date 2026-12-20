# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Log handlers, access logs and verbose tracebacks print masked text.

A handler that writes to a reader carries the shared redacting filter, so the records of the
loggers it serves are masked at the handler: the bundle stderr handler, the engine capture
handler, and the handlers of the MCP HTTP server. The text of a traceback printed under
``--verbose`` is masked as well. The exception objects and the raw attributes of a record keep
what they were given; only the text that reaches a reader changes.
"""

from __future__ import annotations

import argparse
import io
import logging
import logging.config
import sys

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
URL = "postgres://svc:Hunter2value9@db.example.net/app"  # pragma: allowlist secret


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _absent(text: str) -> None:
    assert HELD not in text, text
    assert "Hunter2value9" not in text, text


def _record(msg, args=(), name="t", exc_info=None):
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args, exc_info)


# --- bundle ``--out -`` stderr handler ---------------------------------------------------


def test_bundle_stdout_mode_masks_the_records_of_the_loader_logger(
    held, tmp_path, monkeypatch, capsys
):
    from fluid_build.cli import bundle

    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text("fluidVersion: '0.7.1'\nkind: DataProduct\nid: demo.sample\n")

    def fake_materialize(*_args, **_kwargs):
        loader = logging.getLogger("fluid.loader")
        loader.warning("loader saw %s and %s and %s", HELD, KEYED, URL)
        loader.warning("marker kept")
        raise FileNotFoundError("stop here")

    monkeypatch.setattr(bundle, "materialize_contract", fake_materialize)
    args = argparse.Namespace(
        contract=str(contract),
        out="-",
        env=None,
        format=None,
        verbose=False,
        quiet=False,
    )

    bundle.run(args, logging.getLogger("fluid.cli"))

    err = capsys.readouterr().err
    _absent(err)
    assert "loader saw" in err
    assert "marker kept" in err


# --- engine capture handler ---------------------------------------------------------------


def test_capture_handler_buffers_masked_text(held):
    from fluid_build.engine import _BufferingHandler

    buffer = io.StringIO()
    handler = _BufferingHandler(buffer)
    handler.handle(_record("note %s and %s", (HELD, KEYED)))
    handler.handle(_record(f"template {HELD} {URL}"))
    handler.handle(_record("plain note"))

    text = buffer.getvalue()
    _absent(text)
    assert "note" in text
    assert "INFO t: plain note\n" in text


def test_capture_handler_buffers_masked_exception_text(held):
    from fluid_build.engine import _BufferingHandler

    buffer = io.StringIO()
    handler = _BufferingHandler(buffer)
    try:
        raise RuntimeError(f"boom {HELD}")
    except RuntimeError:
        handler.handle(_record("failed", exc_info=sys.exc_info()))

    text = buffer.getvalue()
    _absent(text)
    assert "RuntimeError" in text


@pytest.mark.asyncio
async def test_publish_failure_text_is_masked_and_the_error_stays_raw(held, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from fluid_build import engine

    contract = tmp_path / "c.fluid.yaml"
    contract.write_text("apiVersion: fluid.dev/v1\nkind: DataContract\n")
    failure = RuntimeError(f"upstream said {HELD} and {KEYED}")
    monkeypatch.setattr("fluid_build.cli.publish.publish_contract", AsyncMock(side_effect=failure))
    monkeypatch.setattr("fluid_build.config_manager.FluidConfig", MagicMock())

    result = await engine.publish(contract, catalog="dev")

    _absent(result.stderr)
    assert "RuntimeError" in result.stderr
    assert "upstream said" in result.stderr
    assert HELD in str(failure)


# --- the shared filter -------------------------------------------------------------------


def test_filter_masks_the_template_when_arguments_are_present(held):
    from fluid_build.observability.secret_redactor import SecretRedactingFilter

    record = _record(f"{HELD} then %s and {KEYED}", ("kept",))
    SecretRedactingFilter().filter(record)

    text = record.getMessage()
    _absent(text)
    assert "then kept and" in text


def test_filter_keeps_a_clean_record_as_it_was(held):
    from fluid_build.observability.secret_redactor import SecretRedactingFilter

    record = _record("rows %d of %s", (3, "table"))
    SecretRedactingFilter().filter(record)

    assert record.getMessage() == "rows 3 of table"


# --- log_safe extra values ---------------------------------------------------------------


def test_log_safe_masks_values_inside_extra(held):
    from fluid_build.cli.security import ProductionLogger

    seen: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            seen.append(record)

    lg = logging.getLogger("fluid.test.log_safe")
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    handler = _Capture()
    lg.addHandler(handler)
    try:
        ProductionLogger(lg).log_safe(
            "info",
            "done",
            detail=f"saw {HELD} and {KEYED}",
            extra={"note": f"value {HELD}", "nested": {"token": "abc", "url": URL}},
            count=3,
        )
    finally:
        lg.removeHandler(handler)

    (record,) = seen
    shown = repr(record.__dict__)
    _absent(shown)
    assert "abc" not in repr(record.extra)
    assert record.count == 3
    assert "value" in record.extra["note"]


# --- uvicorn log configuration -----------------------------------------------------------


def _scratch_uvicorn_loggers(monkeypatch):
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        monkeypatch.setattr(lg, "handlers", list(lg.handlers))
        monkeypatch.setattr(lg, "level", lg.level)
        monkeypatch.setattr(lg, "propagate", lg.propagate)
        monkeypatch.setattr(lg, "disabled", lg.disabled)


def test_uvicorn_access_log_masks_the_query_string(held, monkeypatch):
    from fluid_build import _mcp_http

    _scratch_uvicorn_loggers(monkeypatch)
    stream = io.StringIO()
    config = _mcp_http.uvicorn_log_config()
    config["handlers"]["access"]["stream"] = stream
    logging.config.dictConfig(config)

    access = logging.getLogger("uvicorn.access")
    access.info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:5000",
        "GET",
        f"/mcp?token=Hunter2value9&key={HELD}&page=2",
        "1.1",
        200,
    )
    access.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", "/health", "1.1", 200)

    text = stream.getvalue()
    _absent(text)
    assert "GET /mcp?" in text
    assert "page=2" in text
    assert '"GET /health HTTP/1.1" 200' in text


def test_uvicorn_error_log_masks_the_message(held, monkeypatch):
    from fluid_build import _mcp_http

    _scratch_uvicorn_loggers(monkeypatch)
    stream = io.StringIO()
    config = _mcp_http.uvicorn_log_config()
    config["handlers"]["default"]["stream"] = stream
    logging.config.dictConfig(config)

    logging.getLogger("uvicorn.error").error("failed for %s with %s", HELD, KEYED)

    text = stream.getvalue()
    _absent(text)
    assert "failed for" in text


def test_uvicorn_config_is_passed_to_the_server(monkeypatch):
    import uvicorn

    from fluid_build import _mcp_http

    captured = {}

    class _Stop(Exception):
        pass

    def fake_config(app, **kwargs):
        captured.update(kwargs)
        raise _Stop

    monkeypatch.setattr(uvicorn, "Config", fake_config)
    monkeypatch.setattr(_mcp_http, "bind_refusal", lambda **_k: None)
    monkeypatch.setattr(_mcp_http, "build_streamable_http_app", lambda *a, **k: object())
    import asyncio

    with pytest.raises(_Stop):
        asyncio.run(
            _mcp_http.serve_streamable_http(
                object(),
                host="127.0.0.1",
                port=0,
                validator=None,
                logger=logging.getLogger("x"),
                command="x",
            )
        )

    assert captured["log_config"]["handlers"]["access"]["filters"]


# --- verbose tracebacks ------------------------------------------------------------------


def _quiet_logger() -> logging.Logger:
    """A logger that holds no output of its own, so only the traceback reaches a stream."""
    lg = logging.getLogger("fluid.test.traceback")
    lg.propagate = False
    if not lg.handlers:
        lg.addHandler(logging.NullHandler())
    return lg


def _broken(*_args, **_kwargs):
    raise RuntimeError(f"broke on {HELD} with {KEYED}")


@pytest.mark.parametrize(
    "module",
    [
        "fluid_build.cli.generate_schedule",
        "fluid_build.cli.export",
        "fluid_build.cli.generate_speed_transformation",
    ],
)
def test_verbose_traceback_prints_masked_text(module, held, tmp_path, monkeypatch, capsys):
    import importlib

    mod = importlib.import_module(module)
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text("id: demo\n")
    monkeypatch.setattr(mod, "load_contract_with_overlay", _broken)
    if hasattr(mod, "_resolve_contract_path"):
        monkeypatch.setattr(mod, "_resolve_contract_path", lambda _a: contract)
    args = argparse.Namespace(
        contract=str(contract), env=None, verbose=True, quiet=True, engine="airflow"
    )

    code = mod.run(args, _quiet_logger())

    captured = capsys.readouterr()
    assert code == 1
    _absent(captured.err)
    _absent(captured.out)
    assert "Traceback" in captured.err
    assert "RuntimeError" in captured.err


def test_publish_verbose_traceback_prints_masked_text(held, monkeypatch, capsys):
    from fluid_build.cli import publish

    monkeypatch.setattr(publish, "run_async", _broken)
    args = argparse.Namespace(verbose=True)

    code = publish.run(args, _quiet_logger())

    captured = capsys.readouterr()
    assert code == 1
    _absent(captured.err)
    _absent(captured.out)
    assert "Traceback" in captured.err
    assert "RuntimeError" in captured.err
