# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No help or hint example puts a value after a credential variable.

Printed text runs through the console sanitiser, which masks the value after
``NAME_TOKEN=``, ``NAME_KEY=`` and the like. An example that showed one printed as
``FLUID_MCP_AUTH_TOKEN="***REDACTED***"``, and a user who copied it started a server whose
shared token was the public marker. Examples now say what to set a variable to in words, and the
server refuses the marker as a token.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import inspect
import re
from typing import Any, Iterator, List

import pytest

from fluid_build import _console, _mcp_http
from fluid_build.cli import _subcommand_guide
from fluid_build.output_ports.mcp.auth import AuthValidator

pytestmark = pytest.mark.unit

MARKER = "***" + "REDACTED" + "***"

GUIDES = [
    ("fluid_build.cli.auth", "_render_auth_guide"),
    ("fluid_build.cli.context", "_render_context_guide"),
    ("fluid_build.cli.forge_data_model", "_render_data_model_guide"),
    ("fluid_build.cli.mcp.cli", "_render_mcp_guide"),
    ("fluid_build.cli.mcp_output_port", "_render_output_port_guide"),
    ("fluid_build.cli.policy", "_render_policy_guide"),
]


def _unchanged(text: str) -> bool:
    return _console._redact_str(text) == text


@pytest.mark.parametrize("module, function", GUIDES, ids=[f for _m, f in GUIDES])
def test_every_guide_line_survives_the_console_sanitiser(monkeypatch, module, function):
    lines: List[str] = []
    monkeypatch.setattr(_subcommand_guide, "cprint", lambda text="", **_k: lines.append(str(text)))
    assert getattr(importlib.import_module(module), function)() == 0
    assert lines
    changed = [line for line in lines if not _unchanged(line)]
    assert not changed, changed


def _walk(parser: argparse.ArgumentParser) -> Iterator[str]:
    yield from (parser.description or "", parser.epilog or "")
    for action in parser._actions:
        yield action.help if isinstance(action.help, str) else ""
        if isinstance(action, argparse._SubParsersAction):
            for choice in action._choices_actions:
                yield choice.help if isinstance(choice.help, str) else ""
            for sub in action.choices.values():
                yield from _walk(sub)


def test_every_help_description_and_epilog_survives_the_console_sanitiser():
    from fluid_build.cli import build_parser

    texts = [text for text in _walk(build_parser()) if text]
    assert len(texts) > 100
    changed = sorted({text for text in texts if not _unchanged(text)})
    assert not changed, [text[:200] for text in changed]


def _validator(**kwargs: Any) -> AuthValidator:
    return AuthValidator(mode="shared-token", **kwargs)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.1.2.3"])
@pytest.mark.parametrize("token", [None, "short-token-value"], ids=["unset", "short"])
def test_the_bind_refusals_survive_the_console_sanitiser(host, token):
    message = _mcp_http.bind_refusal(
        command="fluid x", host=host, port=8766, validator=_validator(shared_token=token)
    )
    assert message is not None
    assert _unchanged(message), message


def test_the_startup_message_survives_the_console_sanitiser():
    validator = _validator(shared_token="Ab1" * 12)
    message = _mcp_http.startup_message(
        command="fluid x", host="127.0.0.1", port=1, validator=validator, what="these tools"
    )
    assert _unchanged(message), message


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "0.0.0.0"])
def test_the_redaction_marker_is_refused_as_a_token_on_every_host(host):
    message = _mcp_http.bind_refusal(
        command="fluid mcp serve",
        host=host,
        port=8766,
        validator=_validator(shared_token=MARKER),
    )
    assert message is not None
    assert message.startswith("fluid mcp serve: refusing to listen on")
    assert "FLUID_MCP_AUTH_TOKEN" in message and "random" in message
    assert _unchanged(message), message


def test_the_marker_this_refuses_is_the_one_the_redactor_prints():
    from fluid_build.observability import secret_redactor

    assert _mcp_http.REDACTION_MARKER == secret_redactor._REDACTED == MARKER


def test_a_token_that_only_contains_the_marker_text_is_not_the_marker():
    token = "Ab1" * 12
    validator = _validator(shared_token=token)
    assert (
        _mcp_http.bind_refusal(command="x", host="127.0.0.1", port=1, validator=validator) is None
    )


#: A credential variable, then ``=`` and a value.
_VALUE_AFTER_CREDENTIAL = re.compile(
    r"\b[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|KEY|CREDENTIALS)=\S"
)

#: Modules that print a hint, an example or a refusal naming a credential variable.
PRINTING_MODULES = [
    "fluid_build._mcp_http",
    "fluid_build.cli._auth_provider_impls",
    "fluid_build.cli.ai_setup",
    "fluid_build.cli.mcp.cli",
    "fluid_build.cli.mcp_output_port",
    "fluid_build.cli.publish",
    "fluid_build.policy.lakekeeper_apply",
    "fluid_build.providers.catalogs.fluid_cc.provider",
]


def _printed_literals(module: str) -> Iterator[str]:
    """The string literals of ``module`` that are not a docstring."""
    tree = ast.parse(inspect.getsource(importlib.import_module(module)))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            yield node.value


@pytest.mark.parametrize("module", PRINTING_MODULES)
def test_no_printed_example_shows_a_value_after_a_credential_variable(module):
    shown = [text for text in _printed_literals(module) if _VALUE_AFTER_CREDENTIAL.search(text)]
    assert not shown, shown


def _startup(validator):
    return _mcp_http.startup_message(
        command="fluid x", host="127.0.0.1", port=1, validator=validator, what="these tools"
    )


def test_the_startup_and_refusal_messages_name_the_bearer_scheme_unmasked():
    on = _startup(_validator(shared_token="Ab1" * 12))
    off = _startup(_validator())
    refusal = _mcp_http.bind_refusal(
        command="fluid x", host="0.0.0.0", port=1, validator=_validator()
    )
    for message in (on, off, refusal):
        assert "scheme Bearer" in message, message
        assert _unchanged(message), message


def test_the_catalog_curl_hints_name_the_bearer_scheme_unmasked():
    for module in (
        "fluid_build.copilot.catalog.datahub",
        "fluid_build.copilot.catalog.datamesh_manager",
    ):
        hints = [t for t in _printed_literals(module) if "curl" in t]
        assert hints, module
        for hint in hints:
            assert "Authorization: Bearer" not in hint, hint
            assert "scheme Bearer" in hint, hint
            assert _unchanged(hint), hint


def test_the_mcp_guide_names_the_bearer_scheme_unmasked(monkeypatch):
    from fluid_build.cli.mcp.cli import _render_mcp_guide

    lines: List[str] = []
    monkeypatch.setattr(_subcommand_guide, "cprint", lambda text="", **_k: lines.append(str(text)))
    assert _render_mcp_guide() == 0
    text = " ".join(" ".join(lines).split())
    assert "scheme Bearer" in text, text
    assert _unchanged(text), text


def test_mcp_serve_help_names_the_bearer_scheme_unmasked():
    from fluid_build.cli import build_parser

    parser = build_parser()
    mcp = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    ).choices["mcp"]
    serve = next(
        action for action in mcp._actions if isinstance(action, argparse._SubParsersAction)
    ).choices["serve"]
    transport = next(a for a in serve._actions if "--transport" in a.option_strings)
    help_text = " ".join(str(transport.help).split())
    assert "scheme Bearer" in help_text, help_text
    assert _unchanged(help_text), help_text
    assert _unchanged(serve.format_help())


def test_the_lakekeeper_refusal_of_a_plain_http_url_survives_the_console_sanitiser():
    from fluid_build.policy.lakekeeper_apply import LakekeeperError, _https

    with pytest.raises(LakekeeperError) as caught:
        _https("http://127.0.0.1:8181", "FLUID_LAKEKEEPER_URL")
    message = " ".join(str(part) for part in caught.value.args)
    assert "clear text" in message
    assert _unchanged(message), message
