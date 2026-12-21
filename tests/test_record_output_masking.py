# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Records that are written once, and the tool results of the IDE server, are masked.

An attestation, an execution report, an execution state file, an artifact receipt, a generated
contract and the messages of the IDE server tools are read by people other than the one who ran
the command, so a registered value, a ``password=`` value and a URL password do not reach them.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
PLAIN_KEYED = "Hunter2value9"  # pragma: allowlist secret
URL_WITH_PASSWORD = "postgres://svc:Hunter2value9@db.example.net/app"  # pragma: allowlist secret


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _no_secret(text: str) -> None:
    assert HELD not in text, text
    assert PLAIN_KEYED not in text, text


def test_attestation_remote_url_drops_userinfo(monkeypatch, tmp_path):
    from fluid_build.cli import _attestation

    remote = "https://svc:Hunter2value9@git.example.net/team/repo.git\n"  # pragma: allowlist secret

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=remote, stderr="")

    monkeypatch.setattr(_attestation.subprocess, "run", fake_run)

    assert _attestation._git_remote_url(tmp_path) == "https://git.example.net/team/repo.git"


def test_attestation_remote_url_keeps_a_clean_url(monkeypatch, tmp_path):
    from fluid_build.cli import _attestation

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="https://git.example.net/team/repo.git\n", stderr=""
        )

    monkeypatch.setattr(_attestation.subprocess, "run", fake_run)

    assert _attestation._git_remote_url(tmp_path) == "https://git.example.net/team/repo.git"


def _execution_context(tmp_path):
    from fluid_build.cli.orchestration import ExecutionContext, ExecutionPlan

    plan = ExecutionPlan(contract_path="contract.fluid.yaml", environment="dev", phases=[])
    return ExecutionContext(
        execution_id="run-1", contract={}, plan=plan, state_file=tmp_path / "state.json"
    )


def _provider_result():
    return {
        "success": False,
        "error": f"connect failed for {URL_WITH_PASSWORD} with {HELD} and {KEYED}",
        "attempts": 2,
    }


def test_apply_json_report_masks_provider_error_text(held, tmp_path):
    from fluid_build.cli._apply_reports import _generate_json_report

    report = tmp_path / "report.json"
    _generate_json_report(_provider_result(), report, _execution_context(tmp_path))

    text = report.read_text(encoding="utf-8")
    _no_secret(text)
    document = json.loads(text)
    assert document["result"]["attempts"] == 2
    assert document["result"]["error"].startswith("connect failed for")
    assert document["execution_id"] == "run-1"


def test_apply_json_report_keeps_clean_text(tmp_path):
    from fluid_build.cli._apply_reports import _generate_json_report

    report = tmp_path / "report.json"
    clean = {"success": True, "error": "no problem", "attempts": 1}
    _generate_json_report(clean, report, _execution_context(tmp_path))

    assert json.loads(report.read_text(encoding="utf-8"))["result"] == clean


def test_orchestrated_state_file_masks_phase_text(held, tmp_path):
    from fluid_build.cli.orchestration import FluidOrchestrationEngine

    context = _execution_context(tmp_path)
    context.plan.contract_path = f"contract.fluid.yaml?{KEYED}"
    engine = FluidOrchestrationEngine(context)

    asyncio.run(engine._save_execution_state())

    text = context.state_file.read_text(encoding="utf-8")
    _no_secret(text)
    assert json.loads(text)["execution_id"] == "run-1"


def test_receipt_inputs_mask_context_and_provenance(held):
    from fluid_build.cli.artifact_receipts import ReceiptBuilder

    builder = ReceiptBuilder(flow="blank")
    builder.set_inputs(
        context=f"load from {URL_WITH_PASSWORD} using {HELD}",
        provenance={"source": f"notes {KEYED}"},
        template="starter",
        blank=True,
    )

    inputs = builder.build_document().inputs
    _no_secret(json.dumps(inputs))
    assert inputs["template"] == "starter"
    assert inputs["blank"] is True
    assert inputs["context"].startswith("load from")


def test_receipt_inputs_keep_clean_text():
    from fluid_build.cli.artifact_receipts import ReceiptBuilder

    builder = ReceiptBuilder(flow="blank")
    builder.set_inputs(context="a plain note", provenance={"source": "docs"})

    assert builder.build_document().inputs == {
        "context": "a plain note",
        "provenance": {"source": "docs"},
    }


def _instantiate(monkeypatch, tmp_path, contract, output=None):
    from fluid_build.cli import _market_bundled_blueprints as bundled
    from fluid_build.cli import marketplace

    blueprint = {"id": "starter", "name": "Starter", "parameters": []}
    monkeypatch.setattr(bundled, "is_bundled", lambda _id: True)
    monkeypatch.setattr(bundled, "get_bundled_blueprint", lambda _id: blueprint)
    monkeypatch.setattr(bundled, "render_bundled_contract", lambda _bp, _params: contract)
    monkeypatch.chdir(tmp_path)
    args = SimpleNamespace(
        blueprint_id="starter",
        params="{}",
        interactive=False,
        output=output,
        submit=False,
    )
    import logging

    return marketplace.instantiate_blueprint(args, logging.getLogger("test"), "https://example.net")


def test_instantiate_masks_the_printed_contract_and_writes_the_rendered_one(
    held, monkeypatch, tmp_path, capsys
):
    contract = {
        "id": "starter",
        "note": f"reads {URL_WITH_PASSWORD} and {HELD}",
        "settings": KEYED,
        "count": 3,
    }

    assert _instantiate(monkeypatch, tmp_path, contract, output="out.json") == 0

    shown = capsys.readouterr()
    _no_secret(shown.out + shown.err)
    assert "Generated FLUID Contract" in shown.out
    # The file is the operator's contract: it is written as it was rendered.
    written = (tmp_path / "out.json").read_text(encoding="utf-8")
    assert json.loads(written) == contract


def test_instantiate_writes_a_clean_contract_as_it_was(monkeypatch, tmp_path):
    contract = {"id": "starter", "name": "demo", "count": 3}

    assert _instantiate(monkeypatch, tmp_path, contract, output="out.json") == 0

    assert (tmp_path / "out.json").read_text(encoding="utf-8") == json.dumps(contract, indent=2)


class _Report:
    def model_dump(self, **_kwargs):
        return {
            "ok": False,
            "issues": [
                {"code": "invalid_name", "message": f"bad {URL_WITH_PASSWORD} {HELD} {KEYED}"}
            ],
        }


def test_mcp_validate_contract_masks_validator_messages(held, monkeypatch):
    from fluid_build.cli.mcp import dispatch

    class Validator:
        def validate(self, **_kwargs):
            return _Report()

    monkeypatch.setattr(dispatch, "FluidContractValidator", Validator)

    result = dispatch._call_tool("validate_contract", {}, read_only=True)

    _no_secret(json.dumps(result))
    assert result["ok"] is False
    assert result["issues"][0]["code"] == "invalid_name"
    assert result["issues"][0]["message"].startswith("bad ")


def test_mcp_diff_models_masks_message_text(held, monkeypatch):
    from fluid_build.cli import forge_data_model
    from fluid_build.cli.mcp import dispatch

    monkeypatch.setattr(
        forge_data_model,
        "diff_logical_models",
        lambda _old, _new: {"changes": [{"kind": "changed", "detail": f"was {HELD} {KEYED}"}]},
    )

    result = dispatch._call_tool("diff_models", {"old": "a", "new": "b"}, read_only=True)

    _no_secret(json.dumps(result))
    assert result["changes"][0]["kind"] == "changed"


def test_mcp_catalog_refusal_text_is_masked(held):
    from fluid_build.cli.mcp import dispatch

    error = SimpleNamespace(
        message=f"cannot reach {URL_WITH_PASSWORD} as {HELD}", suggestions=[f"set {KEYED}"]
    )

    text = dispatch._catalog_error_text(error)

    _no_secret(text)
    assert text.startswith("cannot reach")
    assert " Next: " in text


def test_mcp_tool_refusal_is_masked_at_the_server_boundary(held, monkeypatch):
    from fluid_build.cli.mcp import dispatch, server

    def refuse(*_args, **_kwargs):
        raise dispatch.McpToolRefusal(f"refused {URL_WITH_PASSWORD} {HELD}")

    monkeypatch.setattr(dispatch, "_call_tool", refuse)
    monkeypatch.setattr(server, "_TOOLS_OFF_LOOP", False)
    monkeypatch.setattr("fluid_build.cli.mcp.policy.check_tool_permission", lambda *_a, **_k: None)
    monkeypatch.setattr(
        server,
        "_policy",
        lambda: SimpleNamespace(
            read_only=True, allow_inline_credentials=False, allow_metadata_service=False
        ),
    )

    with pytest.raises(Exception) as caught:
        asyncio.run(server._dispatch_sync_tool("source_catalog", {}))

    _no_secret(str(caught.value))
    assert "refused" in str(caught.value)
