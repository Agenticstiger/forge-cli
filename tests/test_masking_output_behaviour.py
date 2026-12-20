# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Masked output keeps what the operator's own files and documents need.

A generated contract saved with ``--output`` keeps its references, JSON written to stdout is
a document that parses, the plain-text ``cprint`` accepts ``sep=None`` and ``end=None``, a
recorded git remote drops its credentials by the one shared rule, and the run state and the
deployment record keep a short registered value (an emulator credential) readable while a long
one and a ``key=value`` secret are masked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
SHORT = "test"
KEYED = "password=Hunter2value9"  # pragma: allowlist secret


def _isolate_registry(monkeypatch):
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    return redactor


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    assert _isolate_registry(monkeypatch).register_secret(HELD)


@pytest.fixture
def held_and_short(monkeypatch):
    """``HELD`` and the short emulator value ``SHORT`` registered."""
    redactor = _isolate_registry(monkeypatch)
    assert redactor.register_secret(HELD)
    assert redactor.register_secret(SHORT, credential_key=True)


# -- generated contract: the file keeps its references -----------------------------------

REFERENCES = {
    "dsn": "postgresql://svc:{{ secret.db_pass }}@db.example.net/app",
    "token": "{{ env.API_TOKEN }}",
    "password": "${DB_PASSWORD}",
    "note": "token: expires hourly",
}


def _instantiate(monkeypatch, tmp_path, contract, output):
    from fluid_build.cli import _market_bundled_blueprints as bundled
    from fluid_build.cli import marketplace

    blueprint = {"id": "starter", "name": "Starter", "parameters": []}
    monkeypatch.setattr(bundled, "is_bundled", lambda _id: True)
    monkeypatch.setattr(bundled, "get_bundled_blueprint", lambda _id: blueprint)
    monkeypatch.setattr(bundled, "render_bundled_contract", lambda _bp, _params: contract)
    monkeypatch.chdir(tmp_path)
    args = SimpleNamespace(
        blueprint_id="starter", params="{}", interactive=False, output=output, submit=False
    )
    return marketplace.instantiate_blueprint(args, logging.getLogger("t"), "https://example.net")


def test_instantiate_output_file_keeps_references_and_preview_masks_values(
    held, monkeypatch, tmp_path, capsys
):
    contract = {"id": "starter", **REFERENCES, "held": f"uses {HELD}"}

    assert _instantiate(monkeypatch, tmp_path, contract, "out.json") == 0

    shown = capsys.readouterr()
    assert HELD not in shown.out + shown.err
    written = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    for key, value in REFERENCES.items():
        assert written[key] == value
    assert written["id"] == "starter"


# -- market --format json on stdout ------------------------------------------------------


def test_market_json_on_stdout_parses_and_is_not_wrapped(held, monkeypatch, capsys):
    from fluid_build.cli import market

    long_text = "word " * 60
    document = json.dumps(
        [
            {
                "id": "dp-1",
                "description": f"{KEYED}",
                "other": f"x {HELD}",
                "long": long_text,
            }
        ],
        indent=2,
    )
    monkeypatch.setattr(market, "format_json_output", lambda products: document)

    assert market.generate_output([], SimpleNamespace(format="json", output=None), None, None) == 0

    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed[0]["id"] == "dp-1"
    assert parsed[0]["long"] == long_text
    assert HELD not in out
    assert "Hunter2value9" not in out
    assert any(len(line) > 300 for line in out.splitlines())


# -- cprint sep=None and end=None --------------------------------------------------------


def test_cprint_accepts_none_for_sep_and_end_without_rich(capsys):
    from fluid_build._console import cprint

    with patch("fluid_build._console.console", None):
        cprint("a", "b", sep=None, end=None)

    assert capsys.readouterr().out == "a b\n"


# -- the git remote recorded by an attestation -------------------------------------------


@pytest.mark.parametrize(
    ("remote", "recorded"),
    [
        ("https://u:p@ss@host.example.net/x.git", "https://host.example.net/x.git"),
        ("https://host.example.net/x.git?token=abc", "https://host.example.net/x.git"),
        ("ssh://git@host.example.net/x.git", "ssh://host.example.net/x.git"),
        ("git@host.example.net:org/x.git", "git@host.example.net:org/x.git"),
        ("https://host.example.net/x.git", "https://host.example.net/x.git"),
    ],
)
def test_attestation_remote_url_uses_the_shared_credential_rule(
    monkeypatch, tmp_path, remote, recorded
):
    from fluid_build.cli import _attestation

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=remote + "\n", stderr="")

    monkeypatch.setattr(_attestation.subprocess, "run", fake_run)

    result = _attestation._git_remote_url(tmp_path)

    assert result == recorded
    assert "ss@" not in (result or "") and "abc" not in (result or "")


# -- the run state and the deployment record keep a short registered value ---------------


def _context(tmp_path, contract_path, environment):
    from fluid_build.cli.orchestration import ExecutionContext, ExecutionPlan

    plan = ExecutionPlan(contract_path=contract_path, environment=environment, phases=[])
    return ExecutionContext(
        execution_id="run-1", contract={}, plan=plan, state_file=tmp_path / "state.json"
    )


def test_apply_state_keeps_a_short_registered_value_and_masks_the_rest(held_and_short, tmp_path):
    from fluid_build.cli.orchestration import FluidOrchestrationEngine

    context = _context(tmp_path, f"test/contract.fluid.yaml?{KEYED}&k={HELD}", SHORT)
    asyncio.run(FluidOrchestrationEngine(context)._save_execution_state())

    text = context.state_file.read_text(encoding="utf-8")
    plan = json.loads(text)["plan"]
    assert plan["environment"] == SHORT
    assert plan["contract_path"].startswith("test/contract.fluid.yaml")
    assert HELD not in text
    assert "Hunter2value9" not in text


def test_deployment_result_and_record_keep_a_short_registered_value(held_and_short, tmp_path):
    from fluid_build.forge.core import deployment as dep

    result = dep.DeploymentResult(
        status=dep.DeploymentStatus.FAILED,
        deployment_id="d-1",
        target=dep.DeploymentTarget.LOCAL,
        error=f"failed in test with {KEYED} and {HELD}",
        logs=["deploying to test", f"saw {HELD}"],
    )
    assert result.error.startswith("failed in test with")
    assert result.logs[0] == "deploying to test"
    assert HELD not in result.error + " ".join(result.logs)
    assert "Hunter2value9" not in result.error

    deployer = dep.ProjectDeployer(tmp_path)
    config = dep.DeploymentConfig(target=dep.DeploymentTarget.LOCAL, environment=SHORT)
    deployer._save_deployment_record(result, config)

    text = (deployer.deployment_dir / "d-1.json").read_text(encoding="utf-8")
    record = json.loads(text)
    assert record["config"]["environment"] == SHORT
    assert "failed in test" in record["result"]["error"]
    assert HELD not in text
    assert "Hunter2value9" not in text


# -- the records the tool keeps itself stay strict ---------------------------------------


def test_audit_event_payload_masks_a_short_registered_value(held_and_short, tmp_path, monkeypatch):
    from fluid_build.copilot.store import audit_trail

    monkeypatch.setattr(audit_trail, "_maybe_forward_to_webhook", lambda d: None)
    path = audit_trail.write_audit_event(
        "tool_call", payload={"note": "a test run"}, root=tmp_path, mirror_to_store=False
    )

    assert "test" not in json.loads(path.read_text())["payload"]["note"]


def test_receipt_inputs_mask_a_short_registered_value(held_and_short):
    from fluid_build.cli.artifact_receipts import ReceiptBuilder

    builder = ReceiptBuilder(flow="blank")
    builder.set_inputs(context="a test run")

    assert "test" not in builder.build_document().inputs["context"]


def test_state_migration_tail_masks_a_short_registered_value(held_and_short):
    from fluid_build.iac.state_migration import _tail

    assert "test" not in _tail("a test run")
