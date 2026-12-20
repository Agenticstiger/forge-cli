# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The JSON a command writes is masked as the text of the same command is.

Each emitter masks the whole document once, right before it is written: a registered value, a
``password=`` value and the password of a URL are replaced, the text around them stays, field ids
are kept as written, and a document with nothing to mask is written unchanged.
"""

from __future__ import annotations

import argparse
import json
import logging
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

#: A value the registry masks by what it is, not by the key it follows.
HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
PASSWORD = "Hunter2value9"  # pragma: allowlist secret
TEXT = (
    f"call failed with {HELD} password={PASSWORD} "  # pragma: allowlist secret
    f"at postgres://svc:{PASSWORD}@db.example.net/app"  # pragma: allowlist secret
)
LOG = logging.getLogger("test.json_output_masking")


@pytest.fixture
def held(monkeypatch):
    """``HELD`` registered, with the process-wide registry put back when the test ends."""
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _assert_masked(text: str) -> None:
    assert HELD not in text, text
    assert PASSWORD not in text, text
    assert "call failed with" in text, text


# -- B1: fluid agents list / show --json ---------------------------------------------------


def _agents_root(tmp_path, cost, judge=None):
    run = tmp_path / ".fluid" / "agents" / "20260101-000000-abcdef"
    run.mkdir(parents=True)
    (run / "cost.json").write_text(json.dumps(cost), encoding="utf-8")
    if judge is not None:
        (run / "judge.json").write_text(json.dumps(judge), encoding="utf-8")
    return tmp_path


def test_agents_list_json_masks_the_fields_of_cost_json(held, tmp_path, capsys):
    from fluid_build.cli import agents_cmd

    root = _agents_root(tmp_path, {"provider": TEXT, "model": "m1", "total_usd": 0.5})
    args = argparse.Namespace(root=str(root), since=None, incomplete=False, emit_json=True)

    assert agents_cmd._run_list(args, LOG) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["count"] == 1


def test_agents_show_json_masks_cost_and_judge_fields(held, tmp_path, capsys):
    from fluid_build.cli import agents_cmd

    root = _agents_root(
        tmp_path, {"provider": TEXT, "model": "m1"}, judge={"verdict": TEXT, "score": 3}
    )
    args = argparse.Namespace(root=str(root), run_id="20260101-000000-abcdef", emit_json=True)

    assert agents_cmd._run_show(args, LOG) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    document = json.loads(out)
    assert document["run_id"] == "20260101-000000-abcdef"
    assert document["judge"]["score"] == 3


def test_agents_json_with_nothing_to_mask_is_unchanged(tmp_path, capsys):
    from fluid_build.cli import agents_cmd

    root = _agents_root(tmp_path, {"provider": "acme", "model": "m1", "total_usd": 0.5})
    args = argparse.Namespace(root=str(root), run_id="20260101-000000-abcdef", emit_json=True)
    agents_cmd._run_show(args, LOG)
    out = capsys.readouterr().out
    expected = json.dumps(json.loads(out), indent=2, sort_keys=True, default=str) + "\n"
    assert out == expected
    assert json.loads(out)["cost"] == {"provider": "acme", "model": "m1", "total_usd": 0.5}


# -- B2: fluid stats --json ----------------------------------------------------------------


def test_stats_json_masks_values_and_group_keys(held, tmp_path, capsys):
    from fluid_build.cli import stats

    _agents_root(tmp_path, {"provider": TEXT, "model": f"m={TEXT}", "total_tokens": 5})
    args = argparse.Namespace(root=str(tmp_path), since=None, by="provider", emit_json=True)

    assert stats.run(args, LOG) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    json.loads(out)


def test_stats_json_with_nothing_to_mask_is_unchanged(tmp_path, capsys):
    from fluid_build.cli import stats

    _agents_root(tmp_path, {"provider": "acme", "model": "m1", "total_tokens": 5})
    args = argparse.Namespace(root=str(tmp_path), since=None, by="provider", emit_json=True)
    stats.run(args, LOG)
    out = capsys.readouterr().out
    document = json.loads(out)
    assert out == json.dumps(document, indent=2, sort_keys=True) + "\n"
    assert "acme" in document["groups"]


# -- B3: fluid datamesh-manager list / list-contracts / get-contract, status ---------------


def test_datamesh_list_json_masks_the_reply(held, monkeypatch, capsys):
    from fluid_build.cli import datamesh_manager as dmm

    reply = [{"id": "orders-v1", "description": TEXT}]
    monkeypatch.setattr(dmm, "_make_provider", lambda args: object())
    monkeypatch.setattr(dmm, "_product_list", lambda provider: reply)

    assert dmm._cmd_list(SimpleNamespace(format="json")) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)[0]["id"] == "orders-v1"


def test_datamesh_list_contracts_json_masks_the_reply(held, monkeypatch, capsys):
    from fluid_build.cli import datamesh_manager as dmm

    monkeypatch.setattr(dmm, "_make_provider", lambda args: object())
    monkeypatch.setattr(
        dmm, "_list_contracts", lambda provider: [{"id": "c-1", "description": TEXT}]
    )

    assert dmm._cmd_list_contracts(SimpleNamespace(format="json")) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)[0]["id"] == "c-1"


def test_datamesh_get_contract_masks_the_reply(held, monkeypatch, capsys):
    from fluid_build.cli import datamesh_manager as dmm

    class Provider:
        def _request(self, method, path):
            return {"id": "c-1", "description": TEXT}

    monkeypatch.setattr(dmm, "_make_provider", lambda args: Provider())

    assert dmm._cmd_get_contract(SimpleNamespace(contract_id="c-1")) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["id"] == "c-1"


def test_datamesh_json_with_nothing_to_mask_is_unchanged(monkeypatch, capsys):
    from fluid_build.cli import datamesh_manager as dmm

    reply = [{"id": "Orders-V1", "description": "clean"}]
    monkeypatch.setattr(dmm, "_make_provider", lambda args: object())
    monkeypatch.setattr(dmm, "_product_list", lambda provider: reply)
    dmm._cmd_list(SimpleNamespace(format="json"))
    assert capsys.readouterr().out == json.dumps(reply, indent=2) + "\n"


def test_datamesh_status_json_masks_detail_and_keeps_the_id(held, monkeypatch, tmp_path, capsys):
    from fluid_build.cli import _dmm_status
    from fluid_build.cli import datamesh_manager as dmm

    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text("id: Orders.V1\n", encoding="utf-8")

    class Provider:
        def _require_api_key(self):
            return None

        def list_products(self):
            return []

    def refuse(label, overlay, log):
        raise ValueError(TEXT)

    monkeypatch.setattr(dmm, "_make_provider", lambda args: Provider())
    monkeypatch.setattr(dmm, "load_contract_with_overlay", refuse)
    args = SimpleNamespace(contract=[str(contract)], format="json", strict=False, overlay=None)

    _dmm_status.run_status(args, LOG)

    out = capsys.readouterr().out
    _assert_masked(out)
    row = json.loads(out)["products"][0]
    assert row["status"] == _dmm_status.UNREADABLE
    assert row["detail"]


# -- B4: fluid ai test --json --------------------------------------------------------------


def _ai_args():
    return SimpleNamespace(json=True)


def test_ai_test_json_masks_the_message_of_a_missing_provider(held, monkeypatch, capsys):
    from fluid_build.cli import ai_setup
    from fluid_build.cli._ai_setup_test import run_ai_test

    monkeypatch.setattr(ai_setup, "_resolve_ai_test_config", lambda args: (None, TEXT))

    code, report = run_ai_test(None, _ai_args())

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["error"]["code"] == "ai_test_no_provider"
    assert HELD in report["error"]["message"]  # the returned report keeps what the caller gets


def test_ai_test_json_masks_error_message_and_suggestions(held, monkeypatch, capsys):
    from fluid_build.cli import ai_setup
    from fluid_build.cli._ai_setup_test import run_ai_test
    from fluid_build.llm.providers import CopilotGenerationError

    config = SimpleNamespace(
        provider="ollama", model="m1", redacted_endpoint="http://localhost:11434"
    )

    def refuse(provider, cfg):
        raise CopilotGenerationError("ai_test_failed", TEXT, suggestions=[TEXT])

    monkeypatch.setattr(ai_setup, "_resolve_ai_test_config", lambda args: (config, None))
    monkeypatch.setattr(ai_setup, "_check_ai_test_model_availability", refuse)

    run_ai_test(None, _ai_args())

    out = capsys.readouterr().out
    _assert_masked(out)
    error = json.loads(out)["error"]
    assert error["code"] == "ai_test_failed"
    assert error["suggestions"]


def test_ai_test_json_masks_the_live_call_text(held, monkeypatch, capsys):
    from fluid_build.cli import ai_setup
    from fluid_build.cli._ai_setup_test import run_ai_test

    config = SimpleNamespace(
        provider="ollama", model="m1", redacted_endpoint="http://localhost:11434"
    )
    monkeypatch.setattr(ai_setup, "_resolve_ai_test_config", lambda args: (config, None))
    monkeypatch.setattr(
        ai_setup, "_check_ai_test_model_availability", lambda provider, cfg: ("ok", ["m1"])
    )
    monkeypatch.setattr(
        ai_setup, "_run_ai_smoke_call", lambda provider, cfg: (TEXT, {"total_tokens": 4}, 12)
    )

    code, _report = run_ai_test(None, _ai_args())

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["usage"]["total_tokens"] == 4


# -- B5, B6, B10: fluid runs ... --json -----------------------------------------------------


def test_runs_emit_json_masks_a_report(held, capsys):
    from fluid_build.cli.ops import _cli

    _cli._emit(argparse.Namespace(json=True), {"product_id": "Orders.V1", "note": TEXT})

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["product_id"] == "Orders.V1"


def test_runs_emit_json_with_nothing_to_mask_is_unchanged(capsys):
    from fluid_build.cli.ops import _cli

    payload = {"b": 1, "a": ["x", {"note": "clean"}]}
    _cli._emit(argparse.Namespace(json=True), payload)
    assert capsys.readouterr().out == json.dumps(payload, indent=2, sort_keys=True) + "\n"


def test_verify_release_json_masks_the_problems(held, monkeypatch, capsys):
    from fluid_build.api import release
    from fluid_build.cli.ops import _cli

    result = release.ReleaseVerification("rel", release.NOT_INTACT, problems=(TEXT,))
    monkeypatch.setattr(release, "verify_release", lambda source: result)

    code = _cli._run_verify_release(argparse.Namespace(source="rel", json=True), LOG)

    out = capsys.readouterr().out
    _assert_masked(out)
    assert code == 1
    assert json.loads(out)["status"] == release.NOT_INTACT


def test_runs_logs_json_masks_the_messages(held, monkeypatch, tmp_path, capsys):
    from fluid_build.cli.ops import _cli, logs

    line = SimpleNamespace(timestamp="t1", level="ERROR", component="engine", message=TEXT)
    monkeypatch.setattr(logs, "fetch_logs", lambda *a, **k: [line])
    monkeypatch.setattr(_cli, "_state_root", lambda args: tmp_path)
    args = argparse.Namespace(
        json=True, product_id="p1", component="build", run_id=None, grep=None, limit=10
    )

    assert _cli._run_runs_logs(args, LOG) == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)[0]["level"] == "ERROR"


def test_receipt_record_json_masks_the_receipt(held, monkeypatch, capsys):
    from fluid_build.cli import _release_receipt as receipts
    from fluid_build.cli.ops import _cli

    done = SimpleNamespace(
        uri="receipt://run-a", written=True, receipt={"note": TEXT}, result="PASSED", reason=""
    )
    monkeypatch.setattr(receipts, "record_receipt", lambda *a, **k: done)
    monkeypatch.setattr(_cli, "_actor", lambda args, logger: (True, None))
    args = SimpleNamespace(
        json=True,
        sign_key=None,
        sign=False,
        source="rel",
        report="r.json",
        env="prod",
        target=[],
        check_targets=False,
    )

    _cli._run_receipt_record(args, LOG)

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["uri"] == "receipt://run-a"


def test_receipt_check_json_masks_the_answer(held, monkeypatch, capsys):
    from fluid_build.cli import _release_receipt as receipts
    from fluid_build.cli.ops import _cli

    found = SimpleNamespace(as_dict=lambda: {"reason": TEXT, "source": "rel"}, exit_code=1)
    monkeypatch.setattr(receipts, "check_receipt", lambda *a, **k: found)
    monkeypatch.setattr(_cli, "_signer", lambda args, logger: (True, None))
    args = SimpleNamespace(
        json=True, env="prod", source="rel", require_locked=False, require_locked_days=None
    )

    assert _cli._run_receipt_check(args, LOG) == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["source"] == "rel"


def test_deploy_json_masks_the_answer(held, monkeypatch, capsys):
    from fluid_build.cli import _release_deploy as deploys
    from fluid_build.cli.ops import _cli

    done = SimpleNamespace(as_dict=lambda: {"reason": TEXT, "source": "rel"}, exit_code=1)
    monkeypatch.setattr(deploys, "deploy_release", lambda *a, **k: done)
    monkeypatch.setattr(_cli, "_signer", lambda args, logger: (True, None))
    monkeypatch.setattr(_cli, "_actor", lambda args, logger: (True, None))
    args = SimpleNamespace(
        json=True,
        source="rel",
        env="prod",
        require_receipt=None,
        require_locked=False,
        require_locked_days=None,
        sign=False,
        sign_key=None,
        dry_run=False,
    )

    assert _cli._run_deploy(args, LOG) == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["source"] == "rel"


# -- B7: fluid secrets --json --------------------------------------------------------------


def test_secrets_emit_json_masks_the_result(held, capsys):
    from fluid_build.cli import secrets

    result = {"success": False, "message": TEXT, "name": "Svc.Key"}

    assert secrets._emit(argparse.Namespace(json=True), result) == 1

    out = capsys.readouterr().out
    _assert_masked(out)
    assert json.loads(out)["name"] == "Svc.Key"


def test_secrets_emit_json_with_nothing_to_mask_is_unchanged(capsys):
    from fluid_build.cli import secrets

    result = {"success": True, "message": "stored"}
    secrets._emit(argparse.Namespace(json=True), result)
    assert capsys.readouterr().out == json.dumps(result, indent=2, default=str) + "\n"


# -- B8: fluid marketplace search --format json --------------------------------------------


def test_marketplace_search_json_masks_bundled_and_registry_entries(held, monkeypatch, capsys):
    from fluid_build.cli import marketplace

    bundled = [{"id": "bp-1", "name": "b", "description": TEXT, "source": "bundled"}]

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"items": [{"id": "bp-2", "name": "r", "description": TEXT}], "total": 1}

    monkeypatch.setattr(marketplace, "_bundled_blueprints_matching", lambda args: bundled)
    monkeypatch.setattr(marketplace, "_marketplace_get", lambda *a, **k: Response())
    args = SimpleNamespace(
        format="json",
        query=None,
        category=None,
        tags=None,
        maturity=None,
        state=None,
        limit=10,
        sort="name",
    )

    assert marketplace.search_blueprints(args, LOG, "https://registry.example.net") == 0

    out = capsys.readouterr().out
    _assert_masked(out)
    assert [entry["id"] for entry in json.loads(out)] == ["bp-1", "bp-2"]


# -- B13: fluid market --format json -------------------------------------------------------


def _market_args(output):
    return SimpleNamespace(format="json", output=output)


def test_market_json_output_file_is_masked(held, monkeypatch, tmp_path):
    from fluid_build.cli import market

    document = json.dumps([{"id": "dp-1", "description": TEXT}], indent=2)
    monkeypatch.setattr(market, "format_json_output", lambda products: document)
    monkeypatch.chdir(tmp_path)

    assert market.generate_output([], _market_args("found.json"), None, LOG) == 0

    written = (tmp_path / "found.json").read_text(encoding="utf-8")
    _assert_masked(written)
    assert json.loads(written)[0]["id"] == "dp-1"


def test_market_json_on_stdout_is_masked(held, monkeypatch, capsys):
    from fluid_build.cli import market

    # Short strings: the console wraps a long line, which is not what this test is about.
    document = json.dumps([{"id": "dp-1", "a": f"x {HELD}"}], indent=2)
    monkeypatch.setattr(market, "format_json_output", lambda products: document)

    assert market.generate_output([], _market_args(None), None, LOG) == 0

    out = capsys.readouterr().out
    assert HELD not in out, out
    assert "dp-1" in out


def test_market_json_with_nothing_to_mask_is_written_as_it_was(monkeypatch, tmp_path):
    from fluid_build.cli import market

    document = json.dumps([{"id": "dp-1", "description": "clean"}], indent=2, ensure_ascii=False)
    monkeypatch.setattr(market, "format_json_output", lambda products: document)
    monkeypatch.chdir(tmp_path)

    market.generate_output([], _market_args("found.json"), None, LOG)

    assert (tmp_path / "found.json").read_text(encoding="utf-8").strip() == document
