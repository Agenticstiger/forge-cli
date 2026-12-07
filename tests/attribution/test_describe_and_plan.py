# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid describe --self`` reports the keys, ``fluid plan`` writes the block, ``--estimate-cost``
says it is unavailable."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pytest

from fluid_build.attribution import carriers, keys
from fluid_build.describe import self_describe

pytestmark = [pytest.mark.unit]

REPO = Path(__file__).resolve().parents[2]
AWS_EXAMPLE = REPO / "examples" / "aws-s3-glue-athena" / "contract.fluid.yaml"


def test_describe_reports_per_provider_which_types_carry_the_keys():
    report = self_describe()["attribution"]
    assert report["keys"] == list(keys.CANONICAL_KEYS)
    assert set(report["providers"]) == set(keys.CLOUDS)
    assert report["providers"]["aws"]["carries"]["aws_s3_bucket"] == "tags"
    assert report["providers"]["gcp"]["carries"]["google_bigquery_table"] == "labels"
    assert "reason" not in json.dumps(report["providers"]["aws"]["carries"])
    assert report["providers"]["aws"]["cannotCarry"]["aws_s3_bucket_policy"]
    assert report["deprecatedKeys"]["gcp"] == [
        "fluid_contract",
        "fluid_contract_id",
        "fluid-contract-id",
    ]
    assert report["schema"].endswith("attribution-1.json")
    json.dumps(report)  # serialisable


def test_every_carrier_type_is_classified_once():
    for cloud in keys.CLOUDS:
        both = set(carriers.CARRIERS[cloud]) & set(carriers.CANNOT_CARRY.get(cloud, {}))
        assert not both, (cloud, both)


def _plan_args(tmp_path: Path, **extra) -> argparse.Namespace:
    base = dict(
        contract=str(AWS_EXAMPLE),
        env="prod",
        out=str(tmp_path / "plan.json"),
        verbose=False,
        validate_actions=False,
        estimate_cost=False,
        check_sovereignty=False,
        provider=None,
        project=None,
        region=None,
    )
    base.update(extra)
    return argparse.Namespace(**base)


def test_plan_json_carries_the_attribution_block_under_the_plan_digest(tmp_path: Path):
    jsonschema = pytest.importorskip("jsonschema")
    from fluid_build.attribution.block import block_schema
    from fluid_build.cli.plan import run

    assert run(_plan_args(tmp_path), logging.getLogger("test")) == 0
    plan = json.loads((tmp_path / "plan.json").read_text())
    block = plan["attribution"]
    jsonschema.validate(block, block_schema())
    assert block["product"]["fluid_env"] == "prod"
    assert block["resources"] and all(not r["missing"] for r in block["resources"])
    # planDigest covers the block: changing it is a tamper.
    from fluid_build.forge.core.plan_digest import PlanBindingError, verify_plan_binding

    verify_plan_binding(plan)
    plan["attribution"]["product"]["fluid_env"] = "dev"
    with pytest.raises(PlanBindingError):
        verify_plan_binding(plan)


def test_estimate_cost_flag_is_hidden_but_accepted_and_says_it_is_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    from fluid_build.cli.plan import register, run

    parser = argparse.ArgumentParser()
    register(parser.add_subparsers())
    help_text = parser._subparsers._group_actions[0].choices["plan"].format_help()
    assert "--estimate-cost" not in help_text
    ns = parser.parse_args(["plan", str(AWS_EXAMPLE), "--estimate-cost"])
    assert ns.estimate_cost is True

    assert run(_plan_args(tmp_path, estimate_cost=True), logging.getLogger("test")) == 0
    assert "Cost estimation is not available" in capsys.readouterr().out
    assert "cost_estimate" not in json.loads((tmp_path / "plan.json").read_text())


def test_generated_artifacts_carry_the_block_with_the_bundles_environment(tmp_path: Path):
    """``fluid generate artifacts`` writes the block; the bundle it reads carries none."""
    import io
    import tarfile

    from fluid_build.attribution.block import block_schema
    from fluid_build.cli import bundle as bundle_cmd
    from fluid_build.forge.core.artifact_fanout import run_fanout

    jsonschema = pytest.importorskip("jsonschema")
    out = tmp_path / "b.tgz"
    args = argparse.Namespace(contract=str(AWS_EXAMPLE), env="prod", out=str(out), format="tgz")
    assert bundle_cmd.run(args, logging.getLogger("test")) == 0
    with tarfile.open(out, "r:gz") as tar:
        packed = json.load(io.TextIOWrapper(tar.extractfile("MANIFEST.json"), "utf-8"))
    assert "attribution" not in packed

    manifest = run_fanout(
        out,
        tmp_path / "artifacts",
        emit_raw=None,
        manifest_path=None,
        logger=logging.getLogger("test"),
    )
    jsonschema.validate(manifest["attribution"], block_schema())
    assert manifest["attribution"]["product"]["fluid_env"] == "prod"
    assert manifest["attribution"]["resources"]
    for line in manifest["attribution"]["resources"]:
        assert line["missing"] == [], line


def test_apply_names_the_environment_of_its_bundle_however_the_bundle_is_given(tmp_path: Path):
    """The keys apply writes name the environment the approved plan was made for."""
    from fluid_build.cli import bundle as bundle_cmd
    from fluid_build.cli._apply_opentofu_engine import _applied_env

    out = tmp_path / "b.tgz"
    args = argparse.Namespace(contract=str(AWS_EXAMPLE), env="prod", out=str(out), format="tgz")
    assert bundle_cmd.run(args, logging.getLogger("test")) == 0

    beside = argparse.Namespace(env=None, bundle=str(out), contract="plan.json")
    positional = argparse.Namespace(env=None, bundle=None, contract=str(out))
    flagged = argparse.Namespace(env="qa", bundle=str(out), contract=str(out))
    neither = argparse.Namespace(env=None, bundle=None, contract="plan.json")
    assert _applied_env(beside) == "prod"
    assert _applied_env(positional) == "prod"
    assert _applied_env(flagged) == "qa"
    assert _applied_env(neither) is None


def _apply_args(plan: Path, env):
    return argparse.Namespace(contract=str(plan), env=env, bundle=None)


def _load_plan(monkeypatch, tmp_path: Path, planned_env, applied_env):
    from fluid_build.cli import apply as apply_cmd

    plan = tmp_path / "plan.json"
    meta = {"env": planned_env} if planned_env else {}
    plan.write_text(json.dumps({"contract_metadata": meta}), encoding="utf-8")
    monkeypatch.setattr(apply_cmd, "_resolve_bundle_path", lambda *a, **k: None)
    monkeypatch.setattr(apply_cmd, "_verify_plan_digests", lambda *a, **k: None)
    monkeypatch.setattr(apply_cmd, "_check_plan_mode", lambda *a, **k: None)
    with keys.use_environment(None):
        loaded = apply_cmd._load_verified_plan(
            _apply_args(plan, applied_env), None, logging.getLogger("test")
        )
        return loaded, keys.resolve_environment(None)


def test_apply_refuses_an_environment_other_than_the_one_the_plan_was_made_for(
    monkeypatch, tmp_path: Path
):
    """The plan digest covers the plan's environment, so ``--env prod`` cannot ride a dev plan."""
    from fluid_build.cli._common import CLIError

    with pytest.raises(CLIError) as refused:
        _load_plan(monkeypatch, tmp_path, planned_env="dev", applied_env="prod")
    assert refused.value.event == "apply_env_differs_from_plan"
    sentence = refused.value.context["error"]
    assert "'dev'" in sentence and "'prod'" in sentence
    assert refused.value.suggestions[-1] == (
        "Run fluid apply with --env dev, or run fluid plan again with --env prod"
    )


def test_apply_writes_the_plans_environment_when_it_is_given_none_or_the_same(
    monkeypatch, tmp_path: Path
):
    assert _load_plan(monkeypatch, tmp_path, "dev", None)[1] == "dev"
    assert _load_plan(monkeypatch, tmp_path, "dev", "dev")[1] == "dev"


def test_apply_writes_no_environment_key_when_the_plan_names_none(
    monkeypatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """The reviewed block listed no fluid_env, so ``--env`` alone adds none, and apply says so."""
    assert _load_plan(monkeypatch, tmp_path, None, "prod")[1] is None
    said = capsys.readouterr().out
    assert "--env prod selects the overlay only" in said
    assert "fluid_env" in said
    assert _load_plan(monkeypatch, tmp_path, None, None)[1] is None
    assert capsys.readouterr().out == ""


def test_building_the_block_silences_only_its_own_context(caplog):
    """Another thread's records, errors included, are never dropped while a block is built."""
    import threading

    from fluid_build.attribution import block

    log = logging.getLogger("fluid_build.iac.providers.aws")
    seen = threading.Event()
    done = threading.Event()

    def other():
        seen.wait(5)
        log.error("from another thread")
        done.set()

    worker = threading.Thread(target=other)
    worker.start()
    with caplog.at_level(logging.WARNING):
        block._silence_fluid_loggers()
        token = block._QUIET.set(True)
        try:
            log.warning("from the block build")
            seen.set()
            done.wait(5)
        finally:
            block._QUIET.reset(token)
        log.warning("after the build")
    worker.join()
    messages = [r.getMessage() for r in caplog.records]
    assert "from the block build" not in messages
    assert "from another thread" in messages and "after the build" in messages


GOLDEN = Path(__file__).parent / "golden"


def _golden_text(block) -> str:
    return json.dumps(block, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _compare_to_golden(name: str, block) -> None:
    """Byte for byte. Regenerate with ``FLUID_UPDATE_GOLDEN=1`` and review the diff."""
    import os

    path = GOLDEN / name
    text = _golden_text(block)
    if os.environ.get("FLUID_UPDATE_GOLDEN") == "1":
        path.write_text(text, encoding="utf-8")
    assert path.read_text(encoding="utf-8") == text, (
        f"{name} differs from the committed golden; if the change is intended, rerun with "
        "FLUID_UPDATE_GOLDEN=1 and review the diff"
    )


def test_the_block_in_plan_json_matches_the_committed_golden(tmp_path: Path):
    from fluid_build.cli.plan import run

    assert run(_plan_args(tmp_path), logging.getLogger("test")) == 0
    plan = json.loads((tmp_path / "plan.json").read_text())
    _compare_to_golden("plan_attribution.json", plan["attribution"])


def test_the_block_in_the_artifacts_manifest_matches_the_committed_golden(tmp_path: Path):
    from fluid_build.cli import bundle as bundle_cmd
    from fluid_build.forge.core.artifact_fanout import run_fanout

    out = tmp_path / "b.tgz"
    args = argparse.Namespace(contract=str(AWS_EXAMPLE), env="prod", out=str(out), format="tgz")
    assert bundle_cmd.run(args, logging.getLogger("test")) == 0
    manifest = run_fanout(
        out,
        tmp_path / "artifacts",
        emit_raw=None,
        manifest_path=None,
        logger=logging.getLogger("test"),
    )
    _compare_to_golden("manifest_attribution.json", manifest["attribution"])


def test_the_two_goldens_hold_the_same_block_for_the_same_contract():
    """Plan and artifacts build the block alike; only the actions a plan passes could differ."""
    plan = json.loads((GOLDEN / "plan_attribution.json").read_text(encoding="utf-8"))
    manifest = json.loads((GOLDEN / "manifest_attribution.json").read_text(encoding="utf-8"))
    assert plan == manifest


def test_the_block_builder_and_its_schema_stay_off_the_cold_path():
    """``fluid --help`` loads the registry (``attribution.keys`` and ``carriers``, standard
    library only: the IaC providers the parser already imports use them) but not the block
    builder, and no ``jsonschema``. The module ceiling and the forbidden heavy SDKs are
    ``tests/perf/test_startup_budget.py``."""
    import os
    import subprocess
    import sys

    code = (
        "import sys, fluid_build\n"
        "import fluid_build.cli as c\n"
        "assert fluid_build.__file__.startswith(sys.argv[1]), fluid_build.__file__\n"
        "c.build_parser()\n"
        "bad = [m for m in ('fluid_build.attribution.block', 'jsonschema') if m in sys.modules]\n"
        "print(','.join(bad))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(REPO)],
        capture_output=True,
        text=True,
        check=True,
        cwd=str(REPO),
        env={**os.environ, "PYTHONPATH": str(REPO)},
    ).stdout.strip()
    assert out == ""
