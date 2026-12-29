# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A log is made to be passed on: below ``WARNING`` it holds forge's own lines and no library's."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Callable, Iterator

import pytest

from fluid_build.cli import _setup_enhanced_logging, main
from fluid_build.credentials.protected_env import is_protected_env_key

pytestmark = pytest.mark.unit

#: ``garden.client`` stands for the library that nobody thought of.
LIBRARIES = (
    "garden.client",
    "botocore.parsers",
    "httpcore.http11",
    "mcp.server",
    "LiteLLM",
    "root",
)
LIBRARIES += ("fluidity.client", "sf_core")
OWN = ("fluid", "fluid.cli", "fluid_build.cli.plan", "fluid.engine.plan", "fluid_provider_sdk.base")
NOTICE = "FLUID_LOG_WIRE is set"


@pytest.fixture(autouse=True)
def _logging_as_it_was(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("FLUID_LOG_WIRE", raising=False)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    quiet = [logging.getLogger(name) for name in ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy")]
    levels = [logger.level for logger in quiet]
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
        if handler not in handlers:
            handler.close()
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
    for logger, before in zip(quiet, levels, strict=True):
        logger.setLevel(before)


@pytest.fixture
def held(tmp_path: Path, capfd) -> Callable[..., tuple]:
    """Sets the log up, writes a line at each level, and gives what the terminal and the file hold."""

    def written(name: str, level: str = "DEBUG") -> tuple:
        file = tmp_path / "fluid.log"
        _setup_enhanced_logging(level, str(file))
        logger = logging.getLogger(None if name == "root" else name)
        logger.debug("a body")
        logger.info("a greeting")
        logger.warning("a retry")
        logger.error("a failure")
        return capfd.readouterr().err, file.read_text()

    return written


@pytest.mark.parametrize("level", ["DEBUG", "INFO"])
@pytest.mark.parametrize("name", LIBRARIES)
def test_a_library_is_heard_from_warning_up(held, name: str, level: str) -> None:
    for text in held(name, level):
        assert "a body" not in text and "a greeting" not in text
        assert "a retry" in text and "a failure" in text


@pytest.mark.parametrize("name", OWN)
def test_forges_own_lines_are_all_there(held, name: str) -> None:
    for text in held(name):
        assert "a body" in text and "a greeting" in text and "a retry" in text


@pytest.mark.parametrize("name", LIBRARIES)
def test_the_variable_shows_them_and_says_so(held, monkeypatch, name: str) -> None:
    held(name)  # an earlier run in the same process held them back
    monkeypatch.setenv("FLUID_LOG_WIRE", "1")
    shown, file = held(name)
    assert "a body" in shown and "a body" in file
    assert shown.count(NOTICE) == 1 and "Do not pass it on" in shown


@pytest.mark.parametrize("value", ["", "0", "false", "no"])
def test_another_value_shows_nothing(held, monkeypatch, value: str) -> None:
    monkeypatch.setenv("FLUID_LOG_WIRE", value)
    for text in held("garden.client"):
        assert "a body" not in text and NOTICE not in text


def test_litellm_does_not_print_past_the_filter(monkeypatch, capfd) -> None:
    """Its loggers have a handler of their own."""
    logger, handler = logging.getLogger("LiteLLM"), logging.StreamHandler(sys.stderr)
    _setup_enhanced_logging("DEBUG", None)
    logger.addHandler(handler)
    try:
        logger.debug("a body")
        logger.warning("a retry")
    finally:
        logger.removeHandler(handler)
    text = capfd.readouterr().err
    assert "a body" not in text and "a retry" in text


def test_bundle_to_stdout_holds_them_back_too(tmp_path: Path, monkeypatch, capfd) -> None:
    """It puts a handler of its own on the root logger."""
    import fluid_build.loader as loader

    parse = loader._parse_file

    def chatty(*args: object, **named: object) -> object:
        logging.getLogger("garden.client").info("a greeting")
        logging.getLogger("garden.client").warning("a retry")
        return parse(*args, **named)

    monkeypatch.setattr(loader, "_parse_file", chatty)
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text("id: garden.beds\n")
    main(["--log-level", "DEBUG", "bundle", str(contract), "--out", "-", "--format", "yaml"])
    text = capfd.readouterr().err
    assert "a retry" in text and "a greeting" not in text


def test_a_projects_env_file_cannot_set_the_variable() -> None:
    assert is_protected_env_key("FLUID_LOG_WIRE")


# -- the MCP server ---------------------------------------------------------------------------------


def _call(name: str, arguments: dict) -> None:
    from fluid_build.cli.mcp import _get_mcp_app

    with pytest.raises(Exception):  # noqa: B017 - the SDK's own class, which differs by version
        asyncio.run(_get_mcp_app().call_tool(name, arguments))


def test_a_tool_that_failed_is_one_line_of_forge(monkeypatch, caplog) -> None:
    pytest.importorskip("mcp")
    from fluid_build.cli.mcp import dispatch, policy

    def refuse(*_args: object, **_named: object) -> None:
        raise RuntimeError("no catalog\nat password=Hunter2x9 \x1b[2J")

    monkeypatch.setattr(dispatch, "_call_tool", refuse)
    monkeypatch.setattr(policy, "_current_policy", policy.McpPolicy())
    with caplog.at_level(logging.INFO, logger="fluid_build"):
        _call("source_catalog", {"kind": "adapters"})
    [line] = [r for r in caplog.records if r.getMessage().startswith("mcp_tool_failed")]
    said = line.getMessage()
    assert line.levelno == logging.WARNING and "tool=source_catalog" in said
    assert "no catalog\\nat" in said and "Hunter2x9" not in said
    assert "\n" not in said and "\x1b" not in said


def test_refused_arguments_are_named_without_their_values(caplog) -> None:
    pytest.importorskip("mcp")
    with caplog.at_level(logging.INFO, logger="fluid_build"):
        _call("read_logical_model", {"path": {"beds": "roses"}})
    [line] = [r for r in caplog.records if "mcp_tool_arguments_refused" in r.getMessage()]
    assert line.levelno == logging.INFO
    assert "tool=read_logical_model" in line.getMessage() and "path" in line.getMessage()
    assert "roses" not in line.getMessage() and "beds" not in line.getMessage()


def test_a_failure_inside_a_tool_is_not_called_a_refused_argument(monkeypatch, caplog) -> None:
    pytest.importorskip("mcp")
    from pydantic import BaseModel

    from fluid_build._mcp_compat import is_v2
    from fluid_build.cli.mcp import dispatch, policy

    if not is_v2():
        pytest.skip("SDK 1.x wraps both in the same error")

    class Bed(BaseModel):
        rows: int

    monkeypatch.setattr(dispatch, "_call_tool", lambda *_a, **_k: Bed(rows="many"))
    monkeypatch.setattr(policy, "_current_policy", policy.McpPolicy())
    with caplog.at_level(logging.INFO, logger="fluid_build"):
        _call("source_catalog", {"kind": "adapters"})
    said = [record.getMessage() for record in caplog.records]
    assert any(line.startswith("mcp_tool_failed") for line in said)
    assert not any("arguments_refused" in line for line in said)
